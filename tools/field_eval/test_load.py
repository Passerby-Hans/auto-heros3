# -*- coding: utf-8 -*-
"""One-shot isolated save-load probe (engineering)."""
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


def parse(res):
    text = "".join(getattr(c, "text", "") for c in res.content)
    try:
        return json.loads(text)
    except Exception:
        return {"raw": text}


async def run(save: str, tag: str) -> dict:
    base = ROOT / "var" / "field_eval" / "loadtests" / tag
    state = base / "state"
    mem = base / "memory"
    state.mkdir(parents=True, exist_ok=True)
    mem.mkdir(parents=True, exist_ok=True)
    if "p1-trial01" in save:
        side = ROOT / "var/field_eval/p1-20261113-2227/trial-01/broker/state/saves.json"
    elif "p2-trial01" in save:
        side = ROOT / "var/field_eval/p2-20261113-2315/trial-01/broker/state/saves.json"
    else:
        side = ROOT / "var/field_eval/p1-20261113-2227/trial-01/broker/state/saves.json"
    shutil.copyfile(side, state / "saves.json")
    env = dict(os.environ)
    env.update({
        "AUTO_HEROS3_STATE_DIR": str(state),
        "AUTO_HEROS3_MEMORY_ROOT": str(mem),
        "AUTO_HEROS3_SAVE_SUBDIR": "field-loadtest",
        "PYTHONIOENCODING": "utf-8",
    })
    params = StdioServerParameters(
        command=PY, args=["-X", "utf8", str(ROOT / "tools" / "mcp_server_v2.py")],
        env=env, cwd=str(ROOT))
    t0 = time.time()
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await asyncio.wait_for(s.call_tool("session_start", {"map_name": save}), 120)
            start = parse(res)
            status = parse(await asyncio.wait_for(s.call_tool("game_status", {}), 20))
            brief = None
            if status.get("ok"):
                brief = parse(await asyncio.wait_for(s.call_tool("game_brief", {"limit": 16}), 20))
            try:
                stop = parse(await asyncio.wait_for(s.call_tool("session_stop", {}), 30))
            except Exception as exc:
                stop = {"error": repr(exc)}
            return {"tag": tag, "save": save, "elapsed_s": round(time.time() - t0, 1),
                    "start": start, "status": status,
                    "brief": (brief or {}).get("state") if isinstance((brief or {}).get("state"), dict) else brief,
                    "stop": stop}


def main() -> int:
    save = sys.argv[1] if len(sys.argv) > 1 else "Saves/field-p1-trial01/p1-d01-start"
    tag = sys.argv[2] if len(sys.argv) > 2 else "one"
    try:
        out = asyncio.run(run(save, tag))
    except Exception as exc:
        out = {"tag": tag, "save": save, "error": f"{type(exc).__name__}: {exc}"}
    path = ROOT / "var" / "field_eval" / "loadtests" / f"{tag}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: out.get(k) for k in ("tag", "save", "error", "elapsed_s")},
                     ensure_ascii=False))
    if out.get("start"):
        print("START", json.dumps({k: out["start"].get(k) for k in ("ok", "day", "resumed", "session")},
                                  ensure_ascii=False))
        print("STATUS", json.dumps({k: out.get("status", {}).get(k) for k in ("ok", "status", "day", "error")},
                                   ensure_ascii=False))
    return 0 if out.get("status", {}).get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
