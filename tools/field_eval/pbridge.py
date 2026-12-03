# -*- coding: utf-8 -*-
"""Player-side CLI for the isolated trial broker.

  python -X utf8 tools/field_eval/pbridge.py --dir <trial_dir> status
  python -X utf8 tools/field_eval/pbridge.py --dir <trial_dir> call game_observe
  python -X utf8 tools/field_eval/pbridge.py --dir <trial_dir> call move_hero '{"hero":0,"x":10,"y":12,"z":0}'
  python -X utf8 tools/field_eval/pbridge.py --dir <trial_dir> shutdown

The command prints the broker's JSON result and exits 0 on a broker reply (even when the game
tool itself reports ok=false); exit 2 when no reply was received.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(r"E:\Hans_Files\auto-heros3")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--timeout", type=float, default=180.0)
    ap.add_argument("cmd", choices=["call", "status", "shutdown"])
    ap.add_argument("tool", nargs="?")
    ap.add_argument("args_json", nargs="?", default="{}")
    a = ap.parse_args()
    trial = Path(a.dir)
    if not trial.is_absolute():
        trial = ROOT / trial
    broker = trial / "broker"
    req_dir = broker / "requests"
    resp_dir = broker / "responses"
    if not (broker / "ready.json").exists():
        print(json.dumps({"ok": False, "error": "broker not ready (no ready.json)"}),
              ensure_ascii=False)
        return 2
    if a.cmd == "status":
        ready = json.loads((broker / "ready.json").read_text(encoding="utf-8"))
        final = broker / "final.json"
        print(json.dumps({"ready": ready, "final": json.loads(final.read_text(encoding="utf-8"))
                          if final.exists() else None}, ensure_ascii=False, indent=1))
        return 0
    rid = uuid.uuid4().hex
    if a.cmd == "shutdown":
        tool, args = "shutdown", {}
    else:
        tool = a.tool or ""
        try:
            args = json.loads(a.args_json)
        except ValueError:
            print(json.dumps({"ok": False, "error": "args_json is not valid JSON"}),
                  ensure_ascii=False)
            return 2
    req = {"id": rid, "tool": tool, "args": args}
    req_dir.mkdir(parents=True, exist_ok=True)
    resp_dir.mkdir(parents=True, exist_ok=True)
    tmp = req_dir / f"{rid}.json.tmp"
    tmp.write_text(json.dumps(req, ensure_ascii=False), encoding="utf-8")
    tmp.replace(req_dir / f"{rid}.json")
    deadline = time.time() + a.timeout
    while time.time() < deadline:
        rp = resp_dir / f"{rid}.json"
        if rp.exists():
            print(rp.read_text(encoding="utf-8"))
            return 0
        time.sleep(0.15)
    print(json.dumps({"ok": False, "error": "timeout waiting for broker",
                      "request_id": rid}, ensure_ascii=False))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
