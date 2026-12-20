# -*- coding: utf-8 -*-
"""Batch long test: several complete battle-only arena matches back-to-back.

Each battle is one isolated ``tools/battle_round_livecheck.py`` run (fresh MCP server + rolled
battle + ``battle_round`` loop + optional recording), so a crashed/stuck battle cannot leak into the
next one.  The runner aggregates wall time, battle time, MCP calls, interrupts, crash files and the
recording validation of every match.

Examples::

    python tools/battle_longtest.py --battles 4 --record          # ~10-30 min total
    python tools/battle_longtest.py --battles 6 --grind-army random --scale 2
    python tools/battle_longtest.py --battles 2 --no-record       # faster, no mp4

Default seeds are deterministic (``--seed-base + index * 97``); the randomized grind preset gives a
different army/hero/skill/artifact roll every battle.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIVECHECK = ROOT / 'tools' / 'battle_round_livecheck.py'
CLIENT_EXE = ROOT / 'vendor' / 'vcmi-src' / 'build' / 'bin' / 'VCMI_client.exe'


def _crash_files() -> dict[str, float]:
    return {path.name: path.stat().st_mtime
            for path in (CLIENT_EXE.parent).glob('VCMI_client.exe_crashinfo*')}


def _client_pids() -> list[int]:
    try:
        import psutil
    except ImportError:  # pragma: no cover - psutil is a project dependency
        return []
    pids = []
    for proc in psutil.process_iter(['pid', 'name']):
        name = (proc.info.get('name') or '').lower()
        if name == 'vcmi_client.exe':
            pids.append(proc.info['pid'])
    return pids


def _wait_no_client(timeout: float = 90.0) -> list[int]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        pids = _client_pids()
        if not pids:
            return []
        time.sleep(2.0)
    return _client_pids()


def _settlement_fresh(payload: dict) -> bool:
    """True when the payload carries a valid battle settlement published after the run started.

    P2-1 (2026-12-03): a state_error interrupt leaves no enemies in the last battle payload, and
    the old "ended = no enemies" test counted it as a completed battle.  A run is only complete
    when the bridge published a *new* settlement (``ts`` after the run's start).
    """
    result = payload.get('state_battle_result') or {}
    start_ms = payload.get('started_ts_ms')
    ts = result.get('ts')
    return (result.get('valid') is True
            and not isinstance(ts, bool)
            and isinstance(ts, (int, float))
            and isinstance(start_ms, (int, float))
            and ts >= start_ms)


def _run_battle(seed: int, args: argparse.Namespace) -> dict:
    cmd = [sys.executable, '-X', 'utf8', str(LIVECHECK),
           '--seed', str(seed), '--grind', '--grind-army', args.grind_army,
           '--scale', str(args.scale), '--rounds', str(args.rounds),
           '--max-calls', str(args.max_calls), '--max-seconds', str(args.max_seconds)]
    if args.display_index is not None:
        cmd.extend(['--display-index', str(args.display_index)])
    if args.record:
        cmd.append('--record')
    crash_before = _crash_files()
    t0 = time.time()
    try:
        proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                              encoding='utf-8', errors='replace', timeout=args.battle_timeout)
        exit_code, stdout, stderr = proc.returncode, proc.stdout or '', proc.stderr or ''
    except subprocess.TimeoutExpired as exc:
        exit_code = 'timeout'
        stdout = exc.stdout or ''
        stderr = exc.stderr or ''
    wall = round(time.time() - t0, 1)
    evidence = None
    for line in reversed(stdout.splitlines()):
        if line.startswith('EVIDENCE '):
            evidence = line[len('EVIDENCE '):].strip()
            break
    crash_after = _crash_files()
    new_crashes = sorted(set(crash_after) - set(crash_before)) + sorted(
        name for name, mtime in crash_after.items()
        if name in crash_before and mtime != crash_before[name])
    result: dict = {'seed': seed, 'exit': exit_code, 'wall_seconds': wall,
                    'evidence': evidence, 'new_crash_files': new_crashes,
                    'stdout_tail': stdout.strip().splitlines()[-3:],
                    'stderr_tail': [line for line in stderr.strip().splitlines()[-3:] if line]}
    payload: dict = {}
    if evidence:
        result_path = Path(evidence) / 'result.json'
        try:
            payload = json.loads(result_path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            payload = {}
    calls = payload.get('calls') or []
    interrupts = [c.get('reason') for c in calls if c.get('status') == 'interrupted']
    # P2-1: "ended" cannot mean "no enemies in the last payload" - a state_error interrupt also
    # has no enemies.  The battle is only complete when the bridge published a valid settlement
    # after this run started.
    settled_result = payload.get('state_battle_result') or {}
    settled = _settlement_fresh(payload)
    result.update({
        'calls': len(calls),
        'battle_seconds': payload.get('battle_seconds'),
        'battle_wall_seconds': payload.get('wall_seconds'),
        'interrupts': interrupts,
        'completed_calls': sum(1 for c in calls if c.get('ok')),
        'orders': sum(int(c.get('orders') or 0) for c in calls),
        'rounds_played': sum(int(c.get('rounds_played') or 0) for c in calls),
        'started': (payload.get('start') or {}).get('ok') is True,
        'settled': settled,
        'battle_result': ({k: settled_result.get(k) for k in
                           ('outcome', 'we_won', 'result_name', 'ts')} if settled else None),
        'ended': bool(calls) and not calls[-1].get('enemies') and settled,
        'final_status': payload.get('final_status'),
        'grind_army': payload.get('grind_army'),
        'recording': None,
    })
    if args.record:
        validation = payload.get('recording_validation') or {}
        result['recording'] = {
            'ok': bool(validation.get('ok')),
            'files': validation.get('file_count'),
            'bytes': sum(f.get('bytes', 0) for f in validation.get('files') or []),
            'durations': [f.get('duration') for f in validation.get('files') or []],
            'decode_error_lines': sum((f.get('decode') or {}).get('error_lines', 0)
                                      for f in validation.get('files') or []),
            'problems': validation.get('problems') or [],
        }
    leftovers = _wait_no_client(args.client_wait_seconds)
    result['client_leftover'] = leftovers
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='Batch long test: N complete arena battles')
    ap.add_argument('--battles', type=int, default=4,
                    help='number of complete battles to run (default 4, ~10-30 min total)')
    ap.add_argument('--seed-base', type=int, default=20261119)
    ap.add_argument('--rounds', type=int, default=5, help='battle_round rounds per MCP call')
    ap.add_argument('--scale', type=int, default=2, help='stack amount multiplier for the roll')
    ap.add_argument('--grind-army', choices=('random', 'mix', 'tankmix', 'diamond'), default='random',
                    help='long-battle army preset (random = default, different every seed)')
    ap.add_argument('--display-index', type=int,
                    help='active SDL display index (omit for off-screen placement)')
    ap.add_argument('--max-calls', type=int, default=60)
    ap.add_argument('--max-seconds', type=float, default=900.0,
                    help='wall-clock budget of the battle loop inside each battle')
    ap.add_argument('--battle-timeout', type=float, default=2400.0,
                    help='hard subprocess timeout per battle')
    ap.add_argument('--client-wait-seconds', type=float, default=90.0,
                    help='wait for the VCMI client to exit before the next battle')
    ap.add_argument('--record', dest='record', action='store_true', default=True)
    ap.add_argument('--no-record', dest='record', action='store_false')
    ap.add_argument('--out', type=Path, default=None)
    args = ap.parse_args(argv)

    stamp = time.strftime('%Y%m%d-%H%M%S')
    out = Path(args.out) if args.out else ROOT / 'var' / 'runs' / f'battle-longtest-{stamp}'
    if not out.is_absolute():
        out = ROOT / out
    out.mkdir(parents=True, exist_ok=True)
    batch: dict = {'started': time.strftime('%Y-%m-%d %H:%M:%S'), 'args': vars(args),
                   'battles': [], 'ok': False}
    t0 = time.time()
    print(f'batch long test: {args.battles} battles, grind={args.grind_army}, '
          f'scale={args.scale}, record={args.record}')
    for index in range(args.battles):
        seed = args.seed_base + index * 97
        print(f'\n===== battle {index + 1}/{args.battles} seed={seed} =====')
        result = _run_battle(seed, args)
        batch['battles'].append(result)
        print(json.dumps({k: result.get(k) for k in
                          ('seed', 'exit', 'started', 'settled', 'ended', 'calls',
                           'battle_seconds', 'wall_seconds', 'interrupts',
                           'new_crash_files', 'client_leftover')},
                         ensure_ascii=False))
        if result.get('recording'):
            print(json.dumps({'recording': result['recording']}, ensure_ascii=False))
        if result.get('exit') not in (0,):
            print('  tail:', result.get('stdout_tail'), result.get('stderr_tail'))
        if result.get('client_leftover'):
            print('  WARNING: VCMI client still running:', result['client_leftover'])
        (out / 'report.json').write_text(json.dumps(batch, ensure_ascii=False, indent=1, default=str),
                                         encoding='utf-8')
    batch['wall_seconds'] = round(time.time() - t0, 1)
    battles = batch['battles']
    batch['battles_ok'] = sum(1 for item in battles if item.get('exit') == 0
                              and item.get('ended') and not item.get('new_crash_files')
                              and not item.get('client_leftover'))
    batch['battle_seconds_total'] = round(sum(float(item.get('battle_seconds') or 0)
                                              for item in battles), 1)
    if args.record:
        batch['recordings_ok'] = sum(1 for item in battles
                                     if (item.get('recording') or {}).get('ok'))
        batch['recorded_seconds_total'] = round(sum(
            float(duration) for item in battles
            for duration in (item.get('recording') or {}).get('durations') or []
            if duration is not None), 1)
        batch['recorded_bytes_total'] = sum((item.get('recording') or {}).get('bytes', 0)
                                            for item in battles)
    # P2-1: a recorded battle is only OK when its mp4/manifest evidence validated too.
    batch['ok'] = (batch['battles_ok'] == len(battles)
                    and (not args.record or batch.get('recordings_ok') == len(battles)))
    batch['finished'] = time.strftime('%Y-%m-%d %H:%M:%S')
    (out / 'report.json').write_text(json.dumps(batch, ensure_ascii=False, indent=1, default=str),
                                     encoding='utf-8')
    summary = [f"batch long test {batch['started']} -> {batch['finished']}",
               f"battles: {batch['battles_ok']}/{len(battles)} ok; "
               f"wall={batch['wall_seconds']}s; battle_total={batch['battle_seconds_total']}s"]
    for item in battles:
        summary.append(
            f"  seed={item['seed']} exit={item['exit']} started={item.get('started')} "
            f"settled={item.get('settled')} ended={item.get('ended')} "
            f"outcome={(item.get('battle_result') or {}).get('outcome')} "
            f"calls={item.get('calls')} battle={item.get('battle_seconds')}s "
            f"interrupts={item.get('interrupts')} crashes={item.get('new_crash_files')}")
        if item.get('recording'):
            rec = item['recording']
            summary.append(f"      recording ok={rec.get('ok')} files={rec.get('files')} "
                           f"bytes={rec.get('bytes')} durations={rec.get('durations')} "
                           f"decode_errors={rec.get('decode_error_lines')}")
    (out / 'SUMMARY.md').write_text('\n'.join(summary) + '\n', encoding='utf-8')
    print('\n' + '\n'.join(summary))
    print(f"\nEVIDENCE {out}")
    return 0 if batch['ok'] else 3


if __name__ == '__main__':
    raise SystemExit(main())
