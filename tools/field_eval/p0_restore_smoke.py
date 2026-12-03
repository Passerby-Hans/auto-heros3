# -*- coding: utf-8 -*-
"""P0 restore smoke: start a new isolated game, save, stop, restore in a second
isolated MCP server/state/memory environment, compare visible state and hashes.

This is engineering-only (orchestrator); it does not play a trial.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(r"E:\Hans_Files\auto-heros3")
PY = str(ROOT / ".venv" / "Scripts" / "python.exe")
BATCH = ROOT / "var" / "field_eval" / "p0"
SAVES_ROOT = Path(os.environ["USERPROFILE"]) / "Documents" / "My Games" / "vcmi" / "Saves"
MAP = "Maps/Elbow Room"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def env_for(tag: str, save_subdir: str) -> dict:
    state = BATCH / tag / "state"
    memory = BATCH / tag / "memory"
    rec = BATCH / tag / "recordings"
    for d in (state, memory, rec):
        d.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update({
        "AUTO_HEROS3_STATE_DIR": str(state),
        "AUTO_HEROS3_MEMORY_ROOT": str(memory),
        "AUTO_HEROS3_SAVE_SUBDIR": save_subdir,
        "AUTO_HEROS3_RECORDINGS_DIR": str(rec),
        "PYTHONIOENCODING": "utf-8",
    })
    return env


def server_params(env: dict) -> StdioServerParameters:
    return StdioServerParameters(
        command=PY, args=["-X", "utf8", str(ROOT / "tools" / "mcp_server_v2.py")],
        env=env, cwd=str(ROOT))


async def call(session: ClientSession, name: str, args: dict | None = None,
               log: list | None = None) -> dict:
    t0 = time.time()
    res = await session.call_tool(name, args or {})
    dt = round(time.time() - t0, 3)
    text = ""
    for c in res.content:
        if getattr(c, "text", None):
            text += c.text
    try:
        data = json.loads(text)
    except Exception:
        data = {"raw": text}
    if log is not None:
        log.append({"tool": name, "args": args, "seconds": dt, "result": data})
    return data


def snapshot(data: dict) -> dict:
    """Shrink observations to comparable visible fields."""
    if not isinstance(data, dict):
        return {"raw": data}
    if isinstance(data.get("state"), dict):
        data = data["state"]
    keep = {}
    for k in ("day", "week", "month", "date", "resources", "heroes", "towns",
              "objects", "enemies", "making_turn", "in_game", "player"):
        if k in data:
            keep[k] = data[k]
    return keep


async def run_a(log: list) -> dict:
    env = env_for("a", "field-p0-a")
    async with stdio_client(server_params(env)) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            t0 = time.time()
            start = await call(s, "session_start", {
                "map_name": MAP, "difficulty": "easy", "player_color": "red",
                "starting_town": "random", "starting_hero": "random",
                "starting_bonus": "random"}, log)
            lease = await call(s, "lease_acquire", {"force": True, "reason": "P0 restore smoke: previous writer/server is gone"}, log)
            status = await call(s, "game_status", {}, log)
            brief = await call(s, "game_brief", {"limit": 64}, log)
            obs = await call(s, "game_observe", {}, log)
            saved = await call(s, "save_game", {"name": "p0-a-01"}, log)
            released = await call(s, "lease_release", {}, log)
            # locate the written save and sidecar metadata
            await asyncio.sleep(1)
            save_path = Path(saved["file"]) if saved.get("file") else None
            if not save_path or not save_path.exists():
                cand = sorted(SAVES_ROOT.glob("field-p0-a/*.vsgm1"))
                save_path = cand[-1] if cand else None
            save_hash = sha256_file(save_path) if save_path else None
            state_files = {}
            for p in (BATCH / "a" / "state").rglob("*"):
                if p.is_file() and p.suffix in (".json", ".jsonl"):
                    state_files[str(p.relative_to(BATCH / "a"))] = {
                        "bytes": p.stat().st_size, "sha256": sha256_file(p)}
            stopped = await call(s, "session_stop", {}, log)
            return {
                "tag": "a", "start": start, "status": status, "brief": brief,
                "observe": obs, "saved": saved, "lease": lease, "released": released,
                "save_path": str(save_path) if save_path else None,
                "save_sha256": save_hash, "state_files": state_files,
                "stopped": stopped, "elapsed_s": round(time.time() - t0, 1),
            }


async def run_b(source: dict, log: list) -> dict:
    env = env_for("b", "field-p0-b")
    save_rel = source.get("saved", {}).get("slot") or "Saves/field-p0-a/p0-a-01"
    # Copy the source sidecar metadata into this isolated state dir, if present.
    src_meta = BATCH / "a" / "state" / "saves.json"
    dst_meta = BATCH / "b" / "state" / "saves.json"
    if src_meta.exists():
        dst_meta.write_bytes(src_meta.read_bytes())
    async with stdio_client(server_params(env)) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            t0 = time.time()
            start = await call(s, "session_start", {"map_name": save_rel}, log)
            status = await call(s, "game_status", {}, log)
            brief = await call(s, "game_brief", {"limit": 64}, log)
            obs = await call(s, "game_observe", {}, log)
            stopped = await call(s, "session_stop", {}, log)
            return {"tag": "b", "start": start, "status": status, "brief": brief,
                    "observe": obs, "stopped": stopped,
                    "elapsed_s": round(time.time() - t0, 1)}


def compare(a: dict, b: dict) -> dict:
    sa = snapshot(a.get("brief") or {})
    sb = snapshot(b.get("brief") or {})
    # robust simple equality for scalar/list fields, ignoring volatile timestamps/ages
    def clean(x):
        if isinstance(x, dict):
            return {k: clean(v) for k, v in x.items()
                    if k not in ("observed_at", "age_s", "timestamp", "ts", "last_action",
                                 "recent_actions", "pending_action")}
        if isinstance(x, list):
            return [clean(v) for v in x]
        return x
    ca, cb = clean(sa), clean(sb)
    diffs = []
    for k in sorted(set(ca) | set(cb)):
        if ca.get(k) != cb.get(k):
            diffs.append(k)
    return {"equal": not diffs, "differing_fields": diffs,
            "a_keys": sorted(ca), "b_keys": sorted(cb)}


def main() -> int:
    BATCH.mkdir(parents=True, exist_ok=True)
    alog: list = []
    blog: list = []
    t0 = time.time()
    print(f"[{time.strftime('%H:%M:%S')}] starting A ...", flush=True)
    a = asyncio.run(run_a(alog))
    print(f"[{time.strftime('%H:%M:%S')}] A done in {a['elapsed_s']}s; save={a['save_path']}", flush=True)
    print(json.dumps({"start": a["start"], "save": a["saved"]}, ensure_ascii=False)[:1500], flush=True)
    if not a.get("save_path"):
        print("ABORT: no save file found", flush=True)
        (BATCH / "p0_report.json").write_text(json.dumps(
            {"ok": False, "reason": "no_save_file", "a": a}, ensure_ascii=False, indent=1),
            encoding="utf-8")
        return 2
    print(f"[{time.strftime('%H:%M:%S')}] starting B (restore) ...", flush=True)
    b = asyncio.run(run_b(a, blog))
    print(f"[{time.strftime('%H:%M:%S')}] B done in {b['elapsed_s']}s", flush=True)
    cmp = compare(a, b)
    report = {
        "ok": cmp["equal"] and bool(a.get("save_sha256")),
        "map": MAP,
        "a": a, "b": b, "compare": cmp,
        "source_save_sha256_still": sha256_file(Path(a["save_path"]))
        if a.get("save_path") and Path(a["save_path"]).exists() else None,
        "logs": {"a": alog, "b": blog},
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_s": round(time.time() - t0, 1),
    }
    (BATCH / "p0_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1),
                                          encoding="utf-8")
    print(json.dumps({"ok": report["ok"], "compare": cmp,
                      "save_sha": a.get("save_sha256"),
                      "source_sha_after": report["source_save_sha256_still"]},
                     ensure_ascii=False, indent=1), flush=True)
    return 0 if report["ok"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
