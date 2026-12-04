# -*- coding: utf-8 -*-
"""Run the 11 whitelisted LIVE suites sequentially with isolated evidence and logs.

Not part of the offline suite: every game test starts a real VCMI client / native recorder.
The tests are intentionally run one at a time because they share the display, the VCMI
Settings/config files and the single owned-client rule.

Ownership rules (review 2026-12-03, cleanup risk):
* The batch refuses to start while a game/media process already exists.
* The only media processes it will ever terminate are processes whose exact (pid, create-time)
  identity it recorded as a descendant of the test it started, or that the suite's isolated
  ``state/session.json`` / ``state/recording.json`` / ``state/recording.lock`` names.
* A media process that cannot be attributed (for example a game the user starts while the batch
  is running, or a launcher re-parenting race) is reported as a conflict and is never killed by
  name or start-time heuristics.  It does not stop a running suite by itself; if it is still
  present after that suite, the batch stops and reports the conflict.

Usage:
    .venv\\Scripts\\python.exe -X utf8 tools\\run_live_audit.py [--only name ...]

Writes <root>/var/live-audit-<stamp>/summary.json, one .log per suite and a SUMMARY.md.
Exit code 0 only when every selected suite exited 0.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = ROOT / '.venv' / 'Scripts' / 'python.exe'
HOME_SAVES = Path.home() / 'Documents' / 'My Games' / 'vcmi' / 'Saves'
GAME_PROCS = ('vcmi_client.exe', 'vcmi_server.exe', 'auto-heros3-recorder.exe')

PASS_RE = re.compile(r'(\d+)/(\d+) checks passed')


def psutil_mod():
    import psutil
    return psutil


def media_processes() -> list[dict]:
    """Snapshot of game/media processes currently running (read-only)."""
    ps = psutil_mod()
    rows = []
    for proc in ps.process_iter(['pid', 'name', 'create_time']):
        name = (proc.info.get('name') or '').lower()
        if name not in GAME_PROCS:
            continue
        try:
            created = float(proc.info.get('create_time') or 0)
        except (TypeError, ValueError):
            created = 0.0
        rows.append({'pid': int(proc.info['pid']), 'name': name, 'created': created})
    return rows


def _same_creation_time(actual, expected) -> bool:
    # Both timestamps come from psutil on this host and round-trip exactly through JSON.
    return (type(actual) in (int, float) and type(expected) in (int, float)
            and actual == expected and 0 < actual < float('inf'))


def attribute_media(rows: list[dict], owned: dict[int, float]) -> dict:
    """Classify media rows by exact (pid, create_time) identity recorded for this run.

    Pure function so the ownership policy is testable without touching real processes.
    ``owned`` maps pid -> create_time captured while the process was a descendant of the
    test we started.  A reused pid with a different create time is NOT ours.
    """
    owned_rows: list[dict] = []
    foreign: list[dict] = []
    for row in rows:
        expected = owned.get(int(row.get('pid') or 0))
        same = _same_creation_time(row.get('created'), expected)
        (owned_rows if same else foreign).append(row)
    return {'owned': owned_rows, 'foreign': foreign}


def _descendant_media(test_pid: int) -> list[dict]:
    """Media processes currently below ``test_pid`` in the process tree (identity records)."""
    ps = psutil_mod()
    try:
        root = ps.Process(test_pid)
        children = root.children(recursive=True)
    except ps.Error:
        return []
    found = []
    for child in children:
        try:
            name = (child.name() or '').lower()
            if name in GAME_PROCS:
                found.append({'pid': int(child.pid), 'name': name,
                              'created': float(child.create_time())})
        except ps.Error:
            continue
    return found


def record_owned(owned: dict[int, float], test_pid: int) -> list[dict]:
    """Record media descendants of our own test process; never guesses from a name alone."""
    discovered = _descendant_media(test_pid)
    for row in discovered:
        owned.setdefault(row['pid'], row['created'])
    return discovered


def _state_owned(owned: dict[int, float], state_roots: list[str],
                 rows: list[dict], started: float) -> None:
    """Attribute pid records written by the test's isolated MCP state as this run's own.

    The process tree is the primary ownership evidence.  A native recorder can be started in a
    way that detaches it from the visible parent chain (or the test launcher exits first), so the
    test's own ``state/session.json`` / ``state/recording.json`` pid is used as a second,
    authoritative identity check: only pids named by this suite's isolated state files, and only
    when their create time is inside this suite's window, are adopted.
    """
    known = {int(row['pid']): row for row in rows}

    def _adopt(pid, expected_created) -> None:
        if not isinstance(pid, int) or isinstance(pid, bool):
            return
        row = known.get(pid)
        if row is None or not _same_creation_time(row.get('created'), expected_created):
            return
        if float(row.get('created') or 0) < float(started) - 10.0:
            return
        owned.setdefault(pid, row['created'])

    for root in state_roots or []:
        base = Path(root)
        if not base.exists():
            continue
        for path in base.rglob('*.json'):
            if path.name not in ('session.json', 'recording.json'):
                continue
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            # The state file records the pid AND its creation time.  Adopting the currently
            # owning pid's create time would make a reused pid look like our process; only an
            # exact identity match is accepted (round-3 review).
            if path.name == 'session.json':
                _adopt(data.get('client_pid'), data.get('client_create_time'))
            else:
                # The native backend persists its verified process identity as a nested pair.
                native = data.get('native_identity')
                if isinstance(native, dict) and native.get('pid') == data.get('pid'):
                    _adopt(native.get('pid'), native.get('create_time'))
                for pid_key, time_key in (('pid', 'create_time'),
                                          ('native_pid', 'native_create_time'),
                                          ('recorder_pid', 'recorder_create_time')):
                    if pid_key in data:
                        _adopt(data.get(pid_key), data.get(time_key))
        # The native recorder lock (JSON despite its .lock suffix) names native_pid before the
        # recorder writes its own recording.json; it is written by this suite's MCP only.
        for lock in base.rglob('recording.lock'):
            try:
                data = json.loads(lock.read_text(encoding='utf-8'))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(data, dict):
                _adopt(data.get('native_pid'), data.get('native_create_time'))
                _adopt(data.get('client_pid'), data.get('client_create_time'))


def refresh_owned(owned: dict[int, float], test_pid: int,
                  state_roots: list[str], started: float) -> list[dict]:
    record_owned(owned, test_pid)
    rows = media_processes()
    _state_owned(owned, state_roots, rows, started)
    return rows


def reap_owned(owned: dict[int, float], log: list[str]) -> list[dict]:
    """Terminate only processes whose exact identity this batch recorded as its own."""
    ps = psutil_mod()
    reaped = []
    for pid, created in list(owned.items()):
        try:
            proc = ps.Process(pid)
        except ps.Error:
            owned.pop(pid, None)
            continue
        try:
            if not _same_creation_time(proc.create_time(), created):
                log.append(f'pid {pid} now has a different create-time; not killing it')
                owned.pop(pid, None)
                continue
            proc.kill()
            log.append(f'killed owned media process pid={pid}')
            reaped.append({'pid': pid})
            owned.pop(pid, None)
        except ps.Error as exc:
            log.append(f'cannot kill owned media pid={pid}: {exc}')
            owned.pop(pid, None)
    return reaped


def wait_or_reap(owned, log: list[str], timeout: float = 0.0) -> None:
    """Backwards-compatible name kept for external review probes.

    Only an explicit ownership map may authorize a kill.  An old ``batch_start`` float (the
    previous heuristic from the 2026-12-03 review) never kills anything, so a game the user
    launched during the batch can never be selected by process name/start time.
    """
    if isinstance(owned, dict):
        reap_owned(owned, log)
        return
    log.append('wait_or_reap: ignored non-ownership argument; no name/time-based kill')


def base_env() -> dict[str, str]:
    """Clean env: no inherited AUTO_HEROS3_*/A3_*/SDL overrides (offline runner does the same)."""
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(('AUTO_HEROS3_', 'A3_', 'A3CAPTURE_', 'SDL_AUDIO'))}
    env['PYTHONIOENCODING'] = 'utf8'
    return env


def game_env(test_root: Path, *, save_prefix: str, root_kind: str,
             audio_driver: str | None = None) -> dict[str, str]:
    """Isolated in-process MCP paths for the env-gated game suites."""
    allowed = ROOT / 'var' / ('test_n0' if root_kind == 'n0' else 'test_n1')
    # test_root is <batch_root>/<suite>; keep the per-run batch stamp in the work path so a
    # stale lease.json from an earlier run (< LEASE_TTL old) can never block this run.
    work = allowed / test_root.parent.name / test_root.name
    env = base_env()
    env.update({
        'AUTO_HEROS3_LIVE_TEST': '1',
        'AUTO_HEROS3_STATE_DIR': str(work / 'state'),
        'AUTO_HEROS3_SAVES_DIR': str(HOME_SAVES),
        'AUTO_HEROS3_SAVE_SUBDIR': f'{save_prefix}_{test_root.name[-8:]}',
        'AUTO_HEROS3_MEMORY_ROOT': str(work / 'memory'),
        'AUTO_HEROS3_RECORDINGS_DIR': str(work / 'recordings'),
    })
    if audio_driver:
        env['AUTO_HEROS3_AUDIO_DRIVER'] = audio_driver
    return env


def native_env() -> dict[str, str]:
    return base_env()


def specs(stamp: str, batch_root: Path, save_fixture: Path | None = None) -> list[dict]:
    """(name, argv, env, timeout, state_roots) in execution order."""
    def g(name: str, argv: list[Path | str], env, timeout: float,
          state_roots: list[Path] | None = None) -> dict:
        return {'name': name, 'argv': [str(item) for item in argv], 'env': env,
                'timeout': timeout, 'state_roots': [str(p) for p in (state_roots or [])]}

    save_args = ['--save', str(save_fixture)] if save_fixture is not None else []

    tests = []
    tests.append(g(
        'test_native_audio_delivery',
        [PY, '-X', 'utf8', ROOT / 'tests/live/test_native_audio_delivery.py',
         batch_root / 'out-native-audio-delivery', '--decode', '--seconds', '8', '--split', '3'],
        native_env(), 420))
    tests.append(g(
        'test_native_live_continuity',
        [PY, '-X', 'utf8', ROOT / 'tests/live/test_native_live_continuity.py',
         batch_root / 'out-native-live-continuity', '--execute', '--seconds', '30', '--split', '6'],
        native_env(), 900))
    for name, prefix, root_kind, timeout in (
            ('test_t39_live_artifacts', 'agent_n1_t39', 'n1', 900),
            ('test_session_memory', 'agent_n0', 'n0', 900),
            ('test_t40_live_regression', 'agent_n1_t40', 'n1', 900),
            ('test_t35_live_magic', 'agent_n1_t35', 'n1', 1200),
            ('test_t42_live_two_stage', 'agent_n1_t42', 'n1', 1200),
            ('test_p6_live_hero_fields', 'agent_n1_p6', 'n1', 1200),
            ('test_n1_live_restore', 'agent_n1_restore', 'n1', 1200)):
        # These three suites assert the legacy T8/T9 recording sidecars
        # (segment/health/identity/segment.json/video.mp4); the native default returns a
        # different result shape, so they exercise the documented manual legacy fallback.
        legacy_recorder = name in ('test_t35_live_magic', 'test_p6_live_hero_fields',
                                   'test_n1_live_restore')
        work_state = (ROOT / 'var' / ('test_n0' if root_kind == 'n0' else 'test_n1')
                      / batch_root.name / name / 'state')
        tests.append(g(
            name,
            [PY, '-X', 'utf8', ROOT / 'tests/live' / f'{name}.py'],
            game_env(batch_root / name, save_prefix=prefix, root_kind=root_kind,
                     audio_driver='disk' if legacy_recorder else None),
            timeout, [work_state]))
    tests.append(g(
        'test_native_recording_e2e',
        [PY, '-X', 'utf8', ROOT / 'tests/live/test_native_recording_e2e.py',
         batch_root / 'out-native-recording-e2e', '--execute', '--default-path',
         '--seconds', '30', '--display-index', '2', *save_args],
        native_env(), 1800, [batch_root / 'out-native-recording-e2e']))
    tests.append(g(
        'test_native_default_lifecycle',
        [PY, '-X', 'utf8', ROOT / 'tests/live/test_native_default_lifecycle.py',
         batch_root / 'out-native-default-lifecycle', '--execute', '--seconds', '5',
         '--display-index', '2', *save_args],
        native_env(), 2400, [batch_root / 'out-native-default-lifecycle']))
    return tests


def _run_suite(item: dict, log_path: Path, owned: dict[int, float],
               foreign: list[dict]) -> tuple[dict, str | None]:
    """Run one suite while watching only our own descendant media processes."""
    name = item['name']
    started = time.time()
    record: dict = {'suite': name, 'argv': item['argv'], 'started': started,
                    'timeout': item['timeout'], 'exit': None, 'seconds': None,
                    'passed': None, 'total': None, 'output_tail': [],
                    'owned_media_pids': [], 'foreign_media_processes': []}
    sink: list[str] = []

    def _reader(stream) -> None:
        try:
            for line in stream:
                sink.append(line)
        except (OSError, ValueError):
            pass

    print(f'===== {name} =====', flush=True)
    known_before = set(owned)
    proc = subprocess.Popen(item['argv'], cwd=str(ROOT), env=item['env'],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding='utf-8', errors='replace')
    reader = threading.Thread(target=_reader, args=(proc.stdout,), daemon=True)
    reader.start()
    deadline = started + float(item['timeout'])
    state_roots = item.get('state_roots') or []
    timed_out = False
    abort_reason = None
    foreign[:] = []
    try:
        while True:
            rows = refresh_owned(owned, proc.pid, state_roots, started)
            classified = attribute_media(rows, owned)
            if classified['foreign']:
                # A media process we cannot prove is ours is NEVER killed and does not stop the
                # suite by itself: a race with launcher/reparenting can make our own client
                # briefly unattached, and a user-opened game must be left alone.  Only a
                # conflict still present after the suite is reported as an abort.
                foreign[:] = classified['foreign']
            if proc.poll() is not None:
                break
            if time.time() > deadline:
                timed_out = True
                try:
                    proc.kill()
                except OSError:
                    pass
                break
            time.sleep(0.4)
    finally:
        try:
            proc.wait(timeout=120)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            proc.wait(timeout=120)
        reader.join(timeout=15)
    output = ''.join(sink)
    if timed_out:
        record['exit'] = 'timeout'
        reap_owned(owned, sink)
    else:
        record['exit'] = proc.returncode
    log_path.write_text(output, encoding='utf-8')
    record['seconds'] = round(time.time() - started, 1)
    match = PASS_RE.search(output)
    if match:
        record['passed'], record['total'] = int(match.group(1)), int(match.group(2))
    record['output_tail'] = [line for line in output.strip().splitlines()[-6:]]
    # Any media process left after the suite must be either ours (clean up) or foreign (report).
    classify_log: list[str] = []
    rows = refresh_owned(owned, proc.pid, state_roots, started)
    record['owned_media_pids'] = sorted(set(owned) - known_before)
    classified = attribute_media(rows, owned)
    if classified['owned']:
        reap_owned(owned, classify_log)
        rows = refresh_owned(owned, proc.pid, state_roots, started)
        classified = attribute_media(rows, owned)
    if classified['foreign']:
        foreign[:] = classified['foreign']
        abort_reason = (f'foreign media process after {name}: {classified["foreign"]}; '
                        f'not killing it, aborting batch')
    else:
        foreign[:] = []
    if classify_log:
        record['cleanup'] = classify_log
    record['foreign_media_processes'] = list(foreign)
    ok = record['exit'] == 0 and (record['total'] is None
                                  or record['passed'] == record['total'])
    record['ok'] = ok
    print(json.dumps({k: record.get(k) for k in
                      ('suite', 'exit', 'ok', 'passed', 'total', 'seconds')},
                     ensure_ascii=False), flush=True)
    return record, abort_reason


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--only', action='append', default=[], help='run only these suite names')
    ap.add_argument('--save-fixture', type=Path, default=None,
                    help='current-client .vsgm1 passed to the two native game tests')
    args = ap.parse_args(argv)
    stamp = time.strftime('%Y%m%d-%H%M%S')
    batch_root = ROOT / 'var' / f'live-audit-{stamp}'
    batch_root.mkdir(parents=True, exist_ok=False)
    batch_start = time.time()
    selected = specs(stamp, batch_root, args.save_fixture)
    if args.only:
        wanted = set(args.only)
        selected = [item for item in selected if item['name'] in wanted]
        missing = wanted - {item['name'] for item in selected}
        if missing:
            raise SystemExit(f'unknown live suites: {sorted(missing)}')
    summary: dict = {'stamp': stamp, 'started': time.strftime('%Y-%m-%d %H:%M:%S'),
                     'batch_root': str(batch_root), 'suites': [], 'ok': False,
                     'aborted': None, 'foreign_media_processes': []}
    pre = media_processes()
    if pre:
        raise SystemExit(f'refusing to start: game/media processes already running: {pre}')
    if not PY.exists():
        raise SystemExit(f'venv python missing: {PY}')

    owned: dict[int, float] = {}
    foreign: list[dict] = []
    aborted = None
    for item in selected:
        if aborted:
            break
        rows = media_processes()
        if rows:
            classified = attribute_media(rows, owned)
            if classified['owned']:
                reap_owned(owned, [])
                rows = media_processes()
                classified = attribute_media(rows, owned)
            if classified['foreign']:
                foreign[:] = classified['foreign']
                aborted = (f'foreign media process before {item["name"]}: '
                           f'{classified["foreign"]}; not killing it')
                break
        record, abort_reason = _run_suite(item, batch_root / f'{item["name"]}.log',
                                          owned, foreign)
        summary['suites'].append(record)
        (batch_root / 'summary.json').write_text(
            json.dumps(summary, ensure_ascii=False, indent=1), encoding='utf-8')
        if abort_reason:
            aborted = abort_reason
            break

    summary['aborted'] = aborted
    summary['foreign_media_processes'] = list(foreign)
    summary['remaining_media_processes'] = media_processes()
    summary['finished'] = time.strftime('%Y-%m-%d %H:%M:%S')
    summary['wall_seconds'] = round(time.time() - batch_start, 1)
    summary['ok'] = (not aborted and not summary['remaining_media_processes']
                     and all(item.get('ok') for item in summary['suites']))
    (batch_root / 'summary.json').write_text(
        json.dumps(summary, ensure_ascii=False, indent=1), encoding='utf-8')
    lines = [f"live audit {summary['started']} -> {summary['finished']}", '']
    for item in summary['suites']:
        shown = (f"{item['passed']}/{item['total']}" if item['total'] is not None
                 else 'NO RESULT')
        lines.append(f"{item['suite']:35s} exit={item['exit']!s:8s} {shown:12s} "
                     f"{item['seconds']}s -> {'PASS' if item.get('ok') else 'FAIL'}")
        if not item.get('ok'):
            lines.extend(f'    | {line}' for line in item['output_tail'])
    if aborted:
        lines.append(f'ABORTED: {aborted}')
    if summary['foreign_media_processes']:
        lines.append(f'FOREIGN MEDIA PROCESSES (not killed): '
                     f"{summary['foreign_media_processes']}")
    if summary['remaining_media_processes']:
        lines.append(f"LEFTOVER PROCESSES: {summary['remaining_media_processes']}")
    (batch_root / 'SUMMARY.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    print('\n'.join(lines), flush=True)
    print(f'EVIDENCE {batch_root}', flush=True)
    return 0 if summary['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())
