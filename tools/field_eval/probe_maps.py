# -*- coding: utf-8 -*-
"""Probe map save/load stability quickly (engineering, no gameplay)."""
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


async def call(s, name, args=None):
    return parse(await asyncio.wait_for(s.call_tool(name, args or {}), 120))


async def run(map_name: str, tag: str) -> dict:
    base = ROOT / "var" / "field_eval" / "mapprobe" / tag
    sub = f"field-probe-{tag}"[:40].replace("/", "-")
    state = base / "a" / "state"
    mem = base / "a" / "memory"
    for d in (state, mem):
        d.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update({"AUTO_HEROS3_STATE_DIR": str(state), "AUTO_HEROS3_MEMORY_ROOT": str(mem),
                "AUTO_HEROS3_SAVE_SUBDIR": sub, "PYTHONIOENCODING": "utf-8"})
    params = StdioServerParameters(command=PY, args=["-X", "utf8", str(ROOT / "tools/mcp_server_v2.py")],
                                   env=env, cwd=str(ROOT))
    out = {"map": map_name, "tag": tag}
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            start = await call(s, "session_start", {
                "map_name": map_name, "difficulty": "easy", "player_color": "red",
                "starting_town": "random", "starting_hero": "random", "starting_bonus": "random"})
            out["start"] = {k: start.get(k) for k in ("ok", "day", "session", "error")}
            if not start.get("ok"):
                return out
            lease = await call(s, "lease_acquire", {"force": True, "reason": "map probe"})
            out["lease"] = lease.get("ok")
            save = await call(s, "save_game", {"name": "probe-d01"})
            out["save"] = {k: save.get(k) for k in ("ok", "file", "slot", "bytes", "error")}
            await call(s, "lease_release")
            await call(s, "session_stop")
    if not out.get("save", {}).get("file"):
        return out
    src = Path(out["save"]["file"])
    out["sha256"] = __import__("hashlib").sha256(src.read_bytes()).hexdigest()
    # restore in a fresh state
    state2 = base / "b" / "state"
    mem2 = base / "b" / "memory"
    for d in (state2, mem2):
        d.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(base / "a" / "state" / "saves.json", state2 / "saves.json")
    env2 = dict(os.environ)
    env2.update({"AUTO_HEROS3_STATE_DIR": str(state2), "AUTO_HEROS3_MEMORY_ROOT": str(mem2),
                 "AUTO_HEROS3_SAVE_SUBDIR": "field-probe-restore", "PYTHONIOENCODING": "utf-8"})
    params2 = StdioServerParameters(command=PY, args=["-X", "utf8", str(ROOT / "tools/mcp_server_v2.py")],
                                    env=env2, cwd=str(ROOT))
    try:
        async with stdio_client(params2) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                res = await call(s, "session_start", {"map_name": out["save"]["slot"]})
                out["restore"] = {k: res.get(k) for k in ("ok", "day", "resumed", "error")}
                st = await call(s, "game_status")
                out["status"] = {k: st.get(k) for k in ("ok", "day", "status", "error")}
                br = await call(s, "game_brief", {"limit": 4})
                out["heroes"] = [h.get("name") for h in br.get("heroes", [])]
                await call(s, "session_stop")
    except Exception as exc:
        out["restore_error"] = f"{type(exc).__name__}: {exc}"
    return out


async def amain():
    maps = sys.argv[1:] or ["Maps/A Warm and Familiar Place", "Maps/Chasing a Dream"]
    results = []
    for i, m in enumerate(maps):
        tag = f"m{i}"
        try:
            res = await run(m, tag)
        except Exception as exc:
            res = {"map": m, "tag": tag, "error": f"{type(exc).__name__}: {exc}"}
        results.append(res)
        print(json.dumps({k: res.get(k) for k in ("map", "tag", "error", "start", "save", "restore", "status", "heroes")},
                         ensure_ascii=False))
    path = ROOT / "var" / "field_eval" / "mapprobe" / "results.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(amain())
