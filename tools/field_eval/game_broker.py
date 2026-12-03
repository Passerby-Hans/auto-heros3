# -*- coding: utf-8 -*-
"""Minimal file-queue broker for isolated player trials.

One broker owns one isolated game MCP server (state/memory/save subdir from env), starts a
game from config, then serves a strict tool allowlist to a player through request/response
JSON files. The player never talks to the MCP server directly.

Usage:
  python -X utf8 tools/field_eval/game_broker.py --dir var/field_eval/<batch>/trials/<id>
Config file (trial_dir/broker/config.json):
  {"map_name": "Maps/Elbow Room", "save": null, "difficulty": "easy",
   "player_color": "red", "starting_town": "random", "starting_hero": "random",
   "starting_bonus": "random", "record": true}
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
import traceback
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(r"E:\Hans_Files\auto-heros3")
PY = str(ROOT / ".venv" / "Scripts" / "python.exe")

DENY = {
    "debug_resources", "session_start", "session_stop", "load_game",
    "recording_start", "recording_status", "recording_stop",
    "memory_read", "memory_write", "lease_acquire", "lease_release",
    "game_reconcile", "resolve_unresolved",
}


def now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


async def call(session: ClientSession, tool: str, args: dict | None = None) -> dict:
    t0 = time.time()
    res = await session.call_tool(tool, args or {})
    text = "".join(getattr(c, "text", "") for c in res.content)
    try:
        data = json.loads(text)
    except Exception:
        data = {"raw": text}
    return {"tool": tool, "args": args or {}, "seconds": round(time.time() - t0, 3),
            "result": data, "at": now()}


def server_env(trial: Path, save_subdir: str) -> dict:
    env = dict(os.environ)
    env.update({
        "AUTO_HEROS3_STATE_DIR": str(trial / "broker" / "state"),
        "AUTO_HEROS3_MEMORY_ROOT": str(trial / "broker" / "memory"),
        "AUTO_HEROS3_SAVE_SUBDIR": save_subdir,
        "AUTO_HEROS3_RECORDINGS_DIR": str(trial / "broker" / "recordings"),
        "PYTHONIOENCODING": "utf-8",
    })
    return env


async def main_async(trial: Path) -> int:
    broker = trial / "broker"
    for d in (broker / "requests", broker / "responses"):
        d.mkdir(parents=True, exist_ok=True)
    cfg = json.loads((broker / "config.json").read_text(encoding="utf-8"))
    log_path = broker / "calls.jsonl"
    calls = []

    def log(entry: dict) -> None:
        calls.append(entry)
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    env = server_env(trial, cfg.get("save_subdir") or f"field-{trial.name}")
    params = StdioServerParameters(
        command=PY, args=["-X", "utf8", str(ROOT / "tools" / "mcp_server_v2.py")],
        env=env, cwd=str(ROOT))
    started = time.time()
    try:
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as session:
                await session.initialize()
                target = cfg.get("save") or cfg.get("map_name") or "Maps/Elbow Room"
                start_args = {"map_name": target}
                for k in ("difficulty", "player_color", "starting_town",
                          "starting_hero", "starting_bonus", "display_index"):
                    if cfg.get(k) is not None:
                        start_args[k] = cfg[k]
                start = await call(session, "session_start", start_args)
                log(start)
                lease = await call(session, "lease_acquire",
                                   {"force": True, "reason": "isolated field trial broker"})
                log(lease)
                rec = None
                if cfg.get("record", True):
                    rec = await call(session, "recording_start", {})
                    log(rec)
                write_json(broker / "ready.json", {
                    "ok": bool(start.get("result", {}).get("ok")) and bool(
                        lease.get("result", {}).get("ok")),
                    "trial": trial.name, "started_at": now(), "config": cfg,
                    "start": start.get("result"), "lease": lease.get("result"),
                    "recording": (rec or {}).get("result"),
                    "server_pid": os.getpid(),
                    "elapsed_s": round(time.time() - started, 1),
                })
                stop = False
                while not stop:
                    reqs = sorted((broker / "requests").glob("*.json"))
                    if not reqs:
                        await asyncio.sleep(0.15)
                        continue
                    for path in reqs:
                        try:
                            req = json.loads(path.read_text(encoding="utf-8"))
                        except Exception:
                            path.unlink(missing_ok=True)
                            continue
                        rid = req.get("id") or path.stem
                        tool = str(req.get("tool") or "")
                        args = req.get("args") or {}
                        if tool == "shutdown":
                            stop = True
                            resp = {"id": rid, "ok": True, "result": {"shutdown": True}}
                        elif tool in DENY or not tool:
                            resp = {"id": rid, "ok": False,
                                    "error": f"tool not allowed: {tool}"}
                        else:
                            try:
                                entry = await call(session, tool, args)
                                log(entry)
                                resp = {"id": rid, "ok": True, "seconds": entry["seconds"],
                                        "result": entry["result"]}
                            except Exception as exc:
                                resp = {"id": rid, "ok": False,
                                        "error": f"{type(exc).__name__}: {exc}"}
                                log({"tool": tool, "args": args, "error": resp["error"],
                                     "at": now()})
                        write_json(broker / "responses" / f"{rid}.json", resp)
                        path.unlink(missing_ok=True)
                # graceful shutdown
                final = {}
                try:
                    if rec:
                        final["recording_stop"] = (await call(session, "recording_stop")).get("result")
                    final["lease_release"] = (await call(session, "lease_release")).get("result")
                    final["session_stop"] = (await call(session, "session_stop")).get("result")
                except Exception as exc:
                    final["shutdown_error"] = f"{type(exc).__name__}: {exc}"
                log({"tool": "shutdown", "result": final, "at": now()})
                write_json(broker / "final.json", {"ok": True, "at": now(), "result": final,
                                                   "calls": len(calls)})
                return 0
    except Exception as exc:
        write_json(broker / "final.json", {
            "ok": False, "at": now(), "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc()})
        raise


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    a = ap.parse_args()
    trial = Path(a.dir)
    if not trial.is_absolute():
        trial = ROOT / trial
    trial.mkdir(parents=True, exist_ok=True)
    return asyncio.run(main_async(trial))


if __name__ == "__main__":
    raise SystemExit(main())
