# -*- coding: utf-8 -*-
"""Test loading a P1 save into a running isolated session (not cold --agent-start)."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(r"E:\Hans_Files\auto-heros3")
PY = str(ROOT / ".venv" / "Scripts" / "python.exe")
SAVES = Path(os.environ["USERPROFILE"]) / "Documents" / "My Games" / "vcmi" / "Saves"


def parse(res):
    text = "".join(getattr(c, "text", "") for c in res.content)
    try:
        return json.loads(text)
    except Exception:
        return {"raw": text}


async def main(save_name: str) -> int:
    tag = "loadgame-" + save_name.replace("/", "-")
    base = ROOT / "var" / "field_eval" / "loadtests" / tag
    state, mem = base / "state", base / "memory"
    for d in (state, mem):
        d.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT / "var/field_eval/p1-20261113-2227/trial-01/broker/state/saves.json",
                    state / "saves.json")
    # copy the save file into the current save subdir expected by load_game
    sub = "field-loadtest"
    (SAVES / sub).mkdir(parents=True, exist_ok=True)
    src = SAVES / "field-p1-trial01" / f"{save_name}.vsgm1"
    shutil.copyfile(src, SAVES / sub / f"{save_name}.vsgm1")
    env = dict(os.environ)
    env.update({"AUTO_HEROS3_STATE_DIR": str(state), "AUTO_HEROS3_MEMORY_ROOT": str(mem),
                "AUTO_HEROS3_SAVE_SUBDIR": sub, "PYTHONIOENCODING": "utf-8"})
    params = StdioServerParameters(command=PY, args=["-X", "utf8", str(ROOT / "tools/mcp_server_v2.py")],
                                   env=env, cwd=str(ROOT))
    out = {}
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            start = parse(await asyncio.wait_for(s.call_tool("session_start", {"map_name": "Maps/Elbow Room"}), 90))
            out["start"] = {k: start.get(k) for k in ("ok", "day", "session", "resumed")}
            lease = parse(await asyncio.wait_for(s.call_tool("lease_acquire", {"force": True, "reason": "loadtest"}), 20))
            out["lease"] = lease.get("ok")
            try:
                load = parse(await asyncio.wait_for(s.call_tool("load_game", {"name": save_name}), 60))
            except Exception as exc:
                load = {"error": f"{type(exc).__name__}: {exc}"}
            out["load"] = load
            try:
                st = parse(await asyncio.wait_for(s.call_tool("game_status", {}), 20))
                out["status"] = {k: st.get(k) for k in ("ok", "day", "status", "error")}
                brief = parse(await asyncio.wait_for(s.call_tool("game_brief", {"limit": 16}), 20))
                out["heroes"] = [h.get("name") for h in brief.get("heroes", [])]
            except Exception as exc:
                out["status_error"] = repr(exc)
            try:
                out["stop"] = parse(await asyncio.wait_for(s.call_tool("session_stop", {}), 30)).get("ok")
            except Exception as exc:
                out["stop_error"] = repr(exc)
    (ROOT / "var/field_eval/loadtests" / f"{tag}.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False)[:1200])
    return 0 if out.get("status", {}).get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "p1-d07-end")))
