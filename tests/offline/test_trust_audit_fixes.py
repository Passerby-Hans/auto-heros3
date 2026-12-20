# -*- coding: utf-8 -*-
"""Regression suite for the 2026-12-03 status-audit fixes (P1-1..P2-2).

Covers, with the audit's failure-injection shapes:
  A1 config restore single ownership: session_stop (fresh agent) restores once, the started
     agent's atexit callback must not overwrite a user edit made after the stop; both
     settings.json and battle-only persistentStorage.json; MCP-restart and legacy file recovery.
  B  P1-2 lost state is never reported as completed; stale battle_result is not the current
     outcome, while a fresh in-call settlement is still surfaced.
  C  P1-3 a UNKNOWN battle_move/defend stops the round, records the move and marks it unresolved.
  D  P2-1 livecheck/batch: failed start, zero calls, stale settlement and broken/missing
     recording (probe error, non-zero decode with empty stderr, missing audio, missing manifest,
     an extra clip absent from the manifest, segment without bytes/sha256, a same-name clip in
     another directory) fail; a normal (lost) battle with valid recording passes only when the
     last battle_round call delivered the same outcome as the settlement; --out JSON serializes a
     Path.
  E  P2-2 a checkpoint marked as a dirty development build is rejected by the default path and
     only loads under an explicit AUTO_HEROS3_NATIVE_DEV=1 with dev evidence markers.
  F  P1-4 apply.py inserts the 20 s battle-start grace on a clean tree, repairs an
     includes-only/duplicated tree, and is byte-identical on the second application.
  G  2026-12-03 review: live clean-up ownership.  A fresh-map run never deletes a pre-existing
     Saves slot dir; an explicit --save copies into a new slot and removes only this run's
     files; a media process without this batch's exact identity is foreign and never killed.
  A9-A16  cross-process config restore (second process consumes, first atexit must not write),
     paused overlapping restorers preserving a later edit, and truncated backup envelopes
     (including a prefix such as b'{"schema":') refused without consuming the file.
  B8-B19  a settlement stamped before the call is not this call's outcome; a battle finished
     between calls is reported once per state dir; empty/partial state JSON is not a game-over
     snapshot; the real client terminal shape (in_game/ts/battle_result only) is accepted for
     both the last-order and inter-call paths.

Run: python -X utf8 tools/run_offline_suite.py --suite test_trust_audit_fixes.py
Exit code 0 only when every check passes.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import warnings
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import mcp_server_v2 as M  # noqa: E402
import vcmi_agent as A  # noqa: E402
import battle_longtest as batch  # noqa: E402
import battle_round_livecheck as runner  # noqa: E402
import run_live_audit as live_audit  # noqa: E402
from test_action_contract import Env, bridge_ok  # noqa: E402
import test_battle_round_fallback as fixture  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    'native_recording_e2e_live', ROOT / 'tests/live/test_native_recording_e2e.py')
native_e2e = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(native_e2e)

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, condition, detail: str = '') -> None:
    RESULTS.append((name, bool(condition), detail))
    print(('PASS ' if condition else 'FAIL ') + name + (f'  ({detail})' if detail else ''))


def now_ms() -> int:
    return int(time.time() * 1000)


# --------------------------------------------------------------------------- A: config restore
def _new_agent(state_dir: Path, battle_only: dict | None = None) -> A.VcmiAgent:
    return A.VcmiAgent(str(state_dir), log=False, battle_only=battle_only)


def test_battle_only_launch_guards() -> None:
    army = [{'type': 'mod:unit', 'amount': 1}, {}, {'amount': -1}]
    attacker = {'selectedHero': 'mod:hero', 'selectedArmy': army}
    guard = {'selectedArmy': army}
    siege = {'slots': [attacker, guard], 'selectedTown': 'core:castle'}
    with Env() as env, patch.object(M, 'VcmiAgent') as ctor:
        assert M._dir() == env.root / 'state'
        old = M._dir() / 'battle_only.json'
        old.write_bytes(b'previous')
        invalid = [None, {}, {'slots': [attacker]}, {'slots': [attacker, None]},
                   {'slots': [attacker, guard]}]
        for bad_army in ([], [{}], army * 3, [None], [{'amount': 2}],
                         [{'type': 'mod:unit', 'amount': True}]):
            invalid.append(dict(siege, slots=[attacker, {'selectedArmy': bad_army}]))
        with patch.object(M, '_archive_segment_before_start') as archive:
            replies = [M.session_start('BattleOnly', battle_only=value) for value in invalid]
        check('BattleOnly refuses missing or malformed armies before changing any run',
              all(r.get('status') == 'rejected' and r.get('sent') is False for r in replies)
              and not ctor.called and not archive.called and old.read_bytes() == b'previous')

        client = ctor.return_value
        client.start.return_value = True
        client.wait_in_game.side_effect = TimeoutError('no live battle')
        client.stop.return_value = {'killed': True}
        result = M.session_start('BattleOnly', battle_only=siege)
        check('BattleOnly accepts a modded attacker and a town guard without a hero, '
              'then stops the client on a failed wait',
              not result.get('ok') and 'no live battle' in result.get('error', '')
              and result.get('client_stopped') and client.stop.call_count == 1, str(result))
        client.stop.side_effect = RuntimeError('cannot restore settings')
        result = M.session_start('BattleOnly', battle_only=siege)
        check('A cleanup error preserves the original launch failure',
              not result.get('ok') and 'no live battle' in result.get('error', '')
              and 'cannot restore settings' in result.get('cleanup_error', ''))
        client.stop.reset_mock()
        client.start.side_effect = RuntimeError('client already in use')
        result = M.session_start('BattleOnly', battle_only=siege)
        check('A refused launch never stops the pre-existing client',
              not result.get('ok') and not client.stop.called)

        pending = env.root / 'pending'
        for name in ('BattleOnly', 'Maps/BattleOnly'):
            direct = A.VcmiAgent(pending, map_name=name, log=False)
            with patch.object(direct, 'contract_status', side_effect=AssertionError):
                try:
                    direct.start()
                except ValueError:
                    check(f'Direct {name} refuses a missing setup before any write',
                          not pending.exists())
                else:
                    check(f'Direct {name} refuses a missing setup', False)


def test_offscreen_window_ownership() -> None:
    import auto_heros3.runtime as runtime

    with tempfile.TemporaryDirectory() as tmp:
        agent = _new_agent(Path(tmp))
        agent.hwnd = 42
        other_window = SimpleNamespace(window_process_id=lambda _: 999)
        with patch.object(runtime, 'vcmi_shot', other_window, create=True), \
                patch('ctypes.WinDLL', create=True) as windows_api:
            try:
                agent._place_window(321)
            except A.BridgeError:
                check('Initial placement rejects a recycled HWND before touching the desktop',
                      not windows_api.called)
            else:
                check('Initial placement rejects a recycled HWND', False)

        for alive, pid in [(False, 321), (True, 999), (True, 321)]:
            agent = _new_agent(Path(tmp))
            agent.hwnd = 42
            session = SimpleNamespace(client_pid=321, alive=lambda: alive)
            windows = SimpleNamespace(window_process_id=lambda hwnd: pid)
            with patch.object(runtime, 'vcmi_shot', windows, create=True), \
                    patch.object(agent, 'window_is_offscreen', return_value=False), \
                    patch.object(agent, '_place_offscreen') as move, \
                    patch.object(agent._stop_watch, 'wait',
                                 side_effect=lambda _: agent._stop_watch.set()) as wait:
                agent._offscreen_watchdog(session)
            if alive and pid == session.client_pid:
                check('Watchdog keeps only the live client off-screen',
                      move.call_count == 1 and move.call_args.args == (321,) and wait.called)
            else:
                check(f'Watchdog exits immediately on lost ownership (alive={alive}, pid={pid})',
                      not move.called and not wait.called)


def test_config_restore_ownership() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        state_dir = root / 'state'
        settings = root / 'settings.json'
        persistent = root / 'persistentStorage.json'
        original_settings = (b'{"general": {"music": 0, "sound": 0}, '
                             b'"video": {"displayIndex": 2, "fullscreen": true}}\n')
        original_persistent = b'{"keep": 1}\n'
        settings.write_bytes(original_settings)
        persistent.write_bytes(original_persistent)
        saved = (A.VCMI_SETTINGS, A.VCMI_PERSISTENT)
        A.VCMI_SETTINGS, A.VCMI_PERSISTENT = settings, persistent
        try:
            # 1) the started object patches both files and registers atexit
            started = _new_agent(state_dir, battle_only={'slots': []})
            started._patch_video_settings()
            started._patch_battle_settings()
            video = json.loads(settings.read_bytes())['video']
            check('Off-screen launch ignores an absent desktop display and fullscreen preference',
                  video['displayIndex'] == 0 and video['fullscreen'] is False)
            check('A1 patched settings are a temporary change',
                  settings.read_bytes() != original_settings
                  and persistent.read_bytes() != original_persistent)
            check('A2 backup files are single-encode envelopes',
                  b'a3-config-backup/1' in started._settings_backup_file.read_bytes()
                  and b'a3-config-backup/1' in started._battle_backup_file.read_bytes())

            # 2) session_stop builds a FRESH agent (old behaviour) and restores from disk
            stop_agent = _new_agent(state_dir)
            stop_agent._restore_video_settings()
            stop_agent._restore_battle_settings()
            check('A3 fresh session_stop object restores the exact original bytes',
                  settings.read_bytes() == original_settings
                  and persistent.read_bytes() == original_persistent)
            check('A4 restore consumed the on-disk backups',
                  not started._settings_backup_file.exists()
                  and not started._battle_backup_file.exists())

            # 3) the user edits the config after the stop; the old object's atexit callback runs
            user_settings = b'{"general": {"music": 90, "sound": 40}}\n'
            user_persistent = b'{"keep": 2}\n'
            settings.write_bytes(user_settings)
            persistent.write_bytes(user_persistent)
            with contextlib.redirect_stdout(io.StringIO()):
                started._restore_video_settings()
                started._restore_battle_settings()
            check('A5 atexit restore after session_stop never overwrites later user edits',
                  settings.read_bytes() == user_settings
                  and persistent.read_bytes() == user_persistent)

            # 4) MCP-restart recovery: a fresh process only has the on-disk backup
            restarted = _new_agent(state_dir)
            restarted._patch_video_settings()
            restart_agent = _new_agent(state_dir)
            restart_agent._restore_video_settings()
            check('A6 a new process still restores a crashed session backup once',
                  settings.read_bytes() == user_settings)
            restart_agent._restore_video_settings()
            check('A7 a consumed backup can never be replayed', settings.read_bytes() == user_settings)

            # 5) legacy raw-byte backup written by the previous build is still recovered once
            legacy = _new_agent(state_dir)
            legacy._patch_video_settings()
            legacy._settings_backup_file.write_bytes(b'{"legacy": true}\n')
            legacy_agent = _new_agent(state_dir)
            legacy_agent._restore_video_settings()
            check('A8 legacy raw backup file is consumed exactly once',
                  settings.read_bytes() == b'{"legacy": true}\n')
        finally:
            A.VCMI_SETTINGS, A.VCMI_PERSISTENT = saved


_CROSS_PROCESS_RESTORE = r'''
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[2])
import auto_heros3.runtime.vcmi_agent as agent
root = Path(sys.argv[1])
agent.VCMI_SETTINGS = root / 'settings.json'
agent.VCMI_PERSISTENT = root / 'persistentStorage.json'
stopper = agent.VcmiAgent(root / 'state', log=False)
stopper._restore_video_settings()
stopper._restore_battle_settings()
'''


def _consume_backups_in_second_process(root: Path) -> None:
    subprocess.run([sys.executable, '-X', 'utf8', '-c', _CROSS_PROCESS_RESTORE,
                    str(root), str(ROOT / 'src')], check=True, capture_output=True, timeout=120)


OVERLAP_WORKER = r'''
import sys, time
from contextlib import contextmanager
from pathlib import Path
sys.path.insert(0, sys.argv[2])
import auto_heros3.runtime.vcmi_agent as agent
work, kind = Path(sys.argv[1]), sys.argv[3]
original_guard = agent.recording_lock_guard

@contextmanager
def pause_before_guard(path, **kwargs):
    (work / 'ready').touch()
    limit = time.monotonic() + 15
    while not (work / 'release').exists():
        if time.monotonic() >= limit:
            raise TimeoutError('restore worker not released')
        time.sleep(0.01)
    with original_guard(path, **kwargs):
        yield

agent.recording_lock_guard = pause_before_guard
agent.VCMI_SETTINGS = work / 'settings.json'
agent.VCMI_PERSISTENT = work / 'persistentStorage.json'
worker = agent.VcmiAgent(work, log=False)
(worker._restore_video_settings if kind == 'settings' else worker._restore_battle_settings)()
'''


def test_overlapping_restore_keeps_newer_edit() -> None:
    for kind, filename, setting in [('settings', 'settings.json', 'VCMI_SETTINGS'),
                                    ('battle', 'persistentStorage.json', 'VCMI_PERSISTENT')]:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            cfg = work / filename
            agent = _new_agent(work)
            backup = agent._settings_backup_file if kind == 'settings' else agent._battle_backup_file
            cfg.write_bytes(b'{"patched":true}')
            A._write_backup_file(backup, kind, 'old', b'{"original":1}')
            with patch.object(A, setting, cfg), subprocess.Popen(
                    [sys.executable, '-X', 'utf8', '-c', OVERLAP_WORKER, str(work),
                     str(ROOT / 'src'), kind]) as child:
                try:
                    deadline = time.monotonic() + 15
                    while not (work / 'ready').exists():
                        if child.poll() is not None or time.monotonic() > deadline:
                            raise RuntimeError('restore worker did not reach the guard')
                        time.sleep(0.01)
                    A._restore_config(cfg, backup, kind, 'old')
                    check(f'A15 {kind} restores the original and consumes the backup',
                          cfg.read_bytes() == b'{"original":1}' and not backup.exists())
                    cfg.write_bytes(b'{"user":90}')
                    A._write_backup_file(backup, kind, 'next', cfg.read_bytes())
                finally:
                    (work / 'release').touch()
                child.wait(timeout=15)
            check(f'A16 {kind} late restore preserves both the user edit and next backup',
                  child.returncode == 0 and cfg.read_bytes() == b'{"user":90}'
                  and A._read_backup_file(backup, kind).token == 'next')


def test_restore_crash_boundary() -> None:
    # Process termination after replace, before cleanup: a later retry must not replay it.
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        cfg = work / 'settings.json'
        backup = _new_agent(work)._settings_backup_file
        cfg.write_bytes(b'{"patched":true}')
        A._write_backup_file(backup, 'settings', 'first', b'{"original":1}')
        replace = os.replace

        def interrupt_after_commit(source, dest):
            replace(source, dest)
            if dest == cfg:
                raise OSError('simulated exit after commit')
        with patch.object(os, 'replace', side_effect=interrupt_after_commit):
            try:
                A._restore_config(cfg, backup, 'settings', 'first')
            except OSError:
                pass
        check('A17 configuration restore was committed before simulated exit',
              backup.exists() and cfg.read_bytes() == b'{"original":1}')
        cfg.write_bytes(b'{"user":90}')
        A._restore_config(cfg, backup, 'settings', None)
        check('A18 recovery after commit only cleans the journal',
              cfg.read_bytes() == b'{"user":90}' and not backup.exists())

        A._write_backup_file(backup, 'settings', 'second', b'{"original":2}')

        def interrupt_before_commit(source, dest):
            if dest == cfg:
                raise OSError('simulated exit before commit')
            replace(source, dest)
        with patch.object(os, 'replace', side_effect=interrupt_before_commit):
            try:
                A._restore_config(cfg, backup, 'settings', 'second')
            except OSError:
                pass
        check('A19 a failed replacement leaves the user file intact and recovery pending',
              backup.exists() and cfg.read_bytes() == b'{"user":90}')
        A._restore_config(cfg, backup, 'settings', None)
        check('A20 a restart completes the pending replacement once',
              cfg.read_bytes() == b'{"original":2}' and not backup.exists())

def test_target_locked_through_commit_and_cleanup() -> None:
    probe = """import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from auto_heros3.recording.lock_guard import recording_lock_guard, RecordingLockBusy
try:
    with recording_lock_guard(Path(sys.argv[2])):
        sys.exit(1)
except RecordingLockBusy:
    sys.exit(0)
"""
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        cfg = work / 'settings.json'
        backup = _new_agent(work)._settings_backup_file
        cfg.write_bytes(b'{"patched":true}')
        A._write_backup_file(backup, 'settings', 'owner', b'{"original":1}')
        replace, unlink = os.replace, Path.unlink
        def check_contender(phase):
            result = subprocess.run([sys.executable, '-c', probe, str(ROOT / 'src'), str(cfg)],
                                    capture_output=True, timeout=10)
            check('A21 second process is excluded during ' + phase, result.returncode == 0)
        def check_replace(src, dst):
            if dst == cfg:
                check_contender('target replacement')
            return replace(src, dst)
        def check_unlink(path, *args, **kwargs):
            if path == backup:
                check_contender('backup consumption')
            return unlink(path, *args, **kwargs)
        with patch.object(os, 'replace', check_replace), patch.object(Path, 'unlink', check_unlink):
            A._restore_config(cfg, backup, 'settings', 'owner')
        check('A22 target committed and backup consumed with the same guard',
              cfg.read_bytes() == b'{"original":1}' and not backup.exists())



def test_cross_process_restore_and_corrupt_backup() -> None:
    """Review 2026-12-03: a second process consumes the backup, then the first process exits."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        state_dir = root / 'state'
        settings = root / 'settings.json'
        persistent = root / 'persistentStorage.json'
        original_settings = b'{"general": {"music": 0, "sound": 0}}\n'
        original_persistent = b'{"keep": 1}\n'
        settings.write_bytes(original_settings)
        persistent.write_bytes(original_persistent)
        saved = (A.VCMI_SETTINGS, A.VCMI_PERSISTENT)
        A.VCMI_SETTINGS, A.VCMI_PERSISTENT = settings, persistent
        try:
            starter = _new_agent(state_dir, battle_only={'slots': []})
            starter._patch_video_settings()
            starter._patch_battle_settings()
            _consume_backups_in_second_process(root)      # separate interpreter restores once
            check('A9 a second process restores the original configuration',
                  settings.read_bytes() == original_settings
                  and persistent.read_bytes() == original_persistent)
            user_settings = b'{"general": {"music": 90, "sound": 40}}\n'
            user_persistent = b'{"keep": 2}\n'
            settings.write_bytes(user_settings)
            persistent.write_bytes(user_persistent)
            with contextlib.redirect_stdout(io.StringIO()):
                starter._restore_video_settings()
                starter._restore_battle_settings()
            check('A10 the first process atexit cannot overwrite the post-restore user edit',
                  settings.read_bytes() == user_settings
                  and persistent.read_bytes() == user_persistent,
                  f'settings={settings.read_bytes()[:80]!r} '
                  f'persistent={persistent.read_bytes()[:80]!r}')
        finally:
            A.VCMI_SETTINGS, A.VCMI_PERSISTENT = saved

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        settings = root / 'settings.json'
        persistent = root / 'persistentStorage.json'
        valid_settings = b'{"user": 90}\n'
        valid_persistent = b'{"battle": 1}\n'
        settings.write_bytes(valid_settings)
        persistent.write_bytes(valid_persistent)
        saved = (A.VCMI_SETTINGS, A.VCMI_PERSISTENT)
        A.VCMI_SETTINGS, A.VCMI_PERSISTENT = settings, persistent
        try:
            settings_agent = _new_agent(root / 'state-settings')
            settings_agent.dir.mkdir(parents=True, exist_ok=True)
            truncated = b'{"schema":"a3-config-backup/1","kind":'
            settings_agent._settings_backup_file.write_bytes(truncated)
            with contextlib.redirect_stdout(io.StringIO()):
                settings_agent._restore_video_settings()
            check('A11 a truncated backup envelope never overwrites valid settings',
                  settings.read_bytes() == valid_settings, settings.read_bytes()[:80])
            check('A12 a truncated backup file is kept instead of being consumed',
                  settings_agent._settings_backup_file.exists())
            battle_agent = _new_agent(root / 'state-battle', battle_only={'slots': []})
            battle_agent.dir.mkdir(parents=True, exist_ok=True)
            battle_agent._battle_backup_file.write_bytes(truncated)
            with contextlib.redirect_stdout(io.StringIO()):
                battle_agent._restore_battle_settings()
            check('A13 a truncated persistentStorage backup never overwrites valid storage',
                  persistent.read_bytes() == valid_persistent, persistent.read_bytes()[:80])
            # Round-3 review: the truncation point can be before the schema marker text
            # (b'{"schema":'); a prefix-only legacy check used to write this over valid storage.
            battle_agent2 = _new_agent(root / 'state-battle2', battle_only={'slots': []})
            battle_agent2.dir.mkdir(parents=True, exist_ok=True)
            battle_agent2._battle_backup_file.write_bytes(b'{"schema":')
            with contextlib.redirect_stdout(io.StringIO()):
                battle_agent2._restore_battle_settings()
            check('A14 a prefix-only truncated persistentStorage backup is rejected',
                  persistent.read_bytes() == valid_persistent
                  and battle_agent2._battle_backup_file.exists(),
                  persistent.read_bytes()[:80])
        finally:
            A.VCMI_SETTINGS, A.VCMI_PERSISTENT = saved


# --------------------------------------------------------------------------- B: battle state trust
class _LostAfterOrder(fixture.BattleSim):
    """Bridge accepted the order, then every state read fails as an unreadable snapshot."""

    def state(self, timeout: float = 10.0) -> dict:
        if self.sent:
            raise A.StaleStateError('state.json unreadable')
        return super().state(timeout)

    def raw_state(self, timeout: float = 1.0):
        return None


class _AdventureWithOldResult(fixture.BattleSim):
    """Adventure map (no active battle) that still carries a previous battle_result."""

    def state(self, timeout: float = 10.0) -> dict:
        return {'in_game': True, 'query': None, 'battle': {'active': False},
                'battle_result': {'valid': True, 'outcome': 'victory', 'we_won': True,
                                  'winner': 0, 'my_side': 0, 'result': 0,
                                  'result_name': 'NORMAL', 'ts': 1000}}

    raw_state = state


class _BattleEndsOnOrder(fixture.BattleSim):
    """The first attack ends the battle; the explicit in_game=false settlement follows."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.finished_at: int | None = None

    def state(self, timeout: float = 10.0) -> dict:
        if self.finished_at is not None:
            raise A.StaleStateError('in_game=false')
        return super().state(timeout)

    def execute(self, line, verify=None, result_timeout=20.0):
        result = super().execute(line, verify=verify, result_timeout=result_timeout)
        if line.startswith('battle_attack '):
            self.finished_at = now_ms()
        return result

    def raw_state(self, timeout: float = 1.0):
        if self.finished_at is None:
            return None
        return {'in_game': False,
                'battle_result': {'valid': True, 'outcome': 'defeat', 'we_won': False,
                                  'winner': 1, 'my_side': 0, 'result': 0,
                                  'result_name': 'NORMAL', 'attacker_losses': 10,
                                  'defender_losses': 3, 'ts': self.finished_at}}


def _battle_round(sim, **kwargs):
    """Run battle_round in an isolated Env; also returns the on-disk unresolved marker."""
    with Env() as env:
        (M._dir() / 'state_epoch.json').write_text(json.dumps({'started_at': time.time() - 60}))
        env.agent(sim)
        with patch('time.sleep', lambda *_a, **_k: None):
            res = M.battle_round(**kwargs)
        return res, M._load_unresolved()


def test_lost_state_is_unknown() -> None:
    sim = _LostAfterOrder(moves={}, legal={1: {3}})
    res, unresolved = _battle_round(sim, target=3)
    check('B1 unreadable after-state is unknown, not completed',
          res.get('status') == 'interrupted'
          and (res.get('interrupt') or {}).get('reason') == 'order_unknown'
          and res.get('ok') is False and res.get('completed') == 0
          and res.get('unknown') == 1, str(res)[:300])
    orders = res.get('orders') or []
    check('B2 no fabricated in_game=false evidence',
          bool(orders) and 'in_game=false' not in str(orders[0].get('evidence')),
          str(orders)[:200])
    check('B3 the indeterminate order is persisted as unresolved',
          (unresolved or {}).get('status') == 'unknown', str(unresolved)[:200])


def test_stale_settlement_not_reported() -> None:
    sim = _AdventureWithOldResult(moves={}, legal={1: {3}})
    res, _unresolved = _battle_round(sim, target=3)
    check('B4 adventure state with only an old battle_result stays idle',
          res.get('status') == 'idle' and res.get('ok') is False, str(res)[:240])
    check('B5 the old settlement is not surfaced as the current outcome',
          'outcome' not in res and 'battle_result' not in res, str(res)[:240])


def test_fresh_settlement_is_surfaced() -> None:
    sim = _BattleEndsOnOrder(moves={}, legal={1: {3}}, enemy_count=1)
    res, _unresolved = _battle_round(sim, target=3)
    check('B6 a settlement published in this call is surfaced',
          res.get('outcome') == 'defeat' and res.get('battle_result', {}).get('valid') is True,
          str({k: res.get(k) for k in ('status', 'completed', 'outcome')}))
    check('B7 the finishing order is counted completed', res.get('completed') == 1,
          str(res.get('orders'))[:200])


class _RetainedOldVictory(_BattleEndsOnOrder):
    """Battle active, but state still carries a victory stamped just before this call."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.old = {'valid': True, 'outcome': 'victory', 'we_won': True, 'winner': 0,
                    'my_side': 0, 'result': 0, 'result_name': 'NORMAL',
                    'ts': now_ms() - 900}

    def state(self, timeout: float = 10.0) -> dict:
        return {**super().state(timeout), 'battle_result': dict(self.old)}

    def raw_state(self, timeout: float = 1.0):
        if self.finished_at is None:
            return None
        return {'in_game': False, 'battle_result': dict(self.old)}


class _EmptyAfterOrder(fixture.BattleSim):
    """After the order the bridge writes an empty JSON object (no battle/ts evidence)."""

    def state(self, timeout: float = 10.0) -> dict:
        if self.sent:
            return {}
        return super().state(timeout)

    def raw_state(self, timeout: float = 1.0):
        return {}


def test_pre_call_settlement_not_current() -> None:
    old_ts = now_ms() - 900
    sim = _RetainedOldVictory(moves={}, legal={1: {3}}, enemy_count=1)
    sim.old['ts'] = old_ts
    res, _unresolved = _battle_round(sim, target=3)
    check('B8 a victory stamped before this call is not reported as its outcome',
          res.get('outcome') is None
          and (res.get('battle_result') or {}).get('ts') != old_ts,
          str({k: res.get(k) for k in ('status', 'outcome', 'battle_result')})[:300])


def test_battle_ended_between_calls() -> None:
    sim = _BattleEndsOnOrder(moves={}, legal={1: {3}}, enemy_count=1)
    sim.finished_at = now_ms() - 500
    res, _unresolved = _battle_round(sim, target=3)
    check('B9 a battle finished between two calls reports its settlement',
          res.get('outcome') == 'defeat'
          and (res.get('battle_result') or {}).get('ts') == sim.finished_at
          and res.get('settled_between_calls') is True,
          str({k: res.get(k) for k in ('status', 'outcome')})[:240])
    # A second call in the SAME state directory must not repeat the same settlement.
    sim2 = _BattleEndsOnOrder(moves={}, legal={1: {3}}, enemy_count=1)
    sim2.finished_at = now_ms() - 500
    with Env() as env:
        (M._dir() / 'state_epoch.json').write_text(json.dumps({'started_at': time.time() - 60}))
        env.agent(sim2)
        with patch('time.sleep', lambda *_a, **_k: None):
            M.battle_round(target=3)
            res2 = M.battle_round(target=3)
    check('B10 the inter-call settlement is surfaced only once per state directory',
          res2.get('outcome') is None and not res2.get('settled_between_calls'),
          str({k: res2.get(k) for k in ('status', 'outcome')})[:240])


def test_delayed_settlement_on_both_maps() -> None:
    for adventure in (True, False):
        with Env() as env:
            sim = _BattleEndsOnOrder(moves={}, legal={1: {3}})
            sim.finished_at = now_ms() - 12000
            env.agent(sim)
            terminal = sim.raw_state()
            if adventure:
                sim.state = lambda timeout=10: {**terminal, 'in_game': True, 'battle': {'active': False}}
            (M._dir() / 'state_epoch.json').write_text(json.dumps({'started_at': time.time() - 60}))
            with patch('time.sleep', lambda *_: None):
                first = M.battle_round(target=3)
                second = M.battle_round(target=3)
                marker = json.loads((M._dir() / 'battle_settlement.json').read_bytes())
                run = M._run_identity()
                run.update(epoch=1, epoch_started_at=time.time())
                (M._dir() / 'run.json').write_text(json.dumps(run))
                after_load = M.battle_round(target=3)
            check(f'B20 12-second delayed settlement delivered once (adventure={adventure})',
                  first.get('outcome') == 'defeat' and first.get('settlement_only') is True
                  and not second.get('outcome') and marker['ts'] == sim.finished_at)
            check(f'B21 previous epoch settlement refused after load (adventure={adventure})',
                  not after_load.get('outcome'))


def test_empty_state_is_not_game_over() -> None:
    class _AliveSession:
        session_id = 'test-session'

        @staticmethod
        def alive() -> bool:
            return True

    with tempfile.TemporaryDirectory() as tmp:
        agent = _new_agent(Path(tmp))
        agent.session = _AliveSession()
        err_empty = agent._validate_state({})
        err_partial = agent._validate_state({'in_game': False})
        err_valid_end = agent._validate_state({'in_game': False, 'protocol': 2,
                                               'ts_wall': now_ms()})
        check('B11 an empty JSON object is not accepted as a game-over snapshot',
              err_empty is not None and 'in_game=false' not in str(err_empty), str(err_empty))
        check('B12 a partial in_game=false object is not a valid ended snapshot',
              err_partial is not None and str(err_partial) != 'in_game=false', str(err_partial))
        check('B13 an explicit ended-game snapshot is still recognized',
              err_valid_end == 'in_game=false', str(err_valid_end))
        sim = _EmptyAfterOrder(moves={}, legal={1: {3}})
        res, unresolved = _battle_round(sim, target=3)
        check('B15 an empty after-state leaves the order unknown (not completed)',
              res.get('status') == 'interrupted' and res.get('unknown') == 1
              and res.get('completed') == 0 and res.get('ok') is False
              and (res.get('interrupt') or {}).get('reason') == 'order_unknown',
              str(res)[:300])
        check('B16 the empty-state order stays blocked for reconciliation',
              (unresolved or {}).get('status') == 'unknown', str(unresolved)[:200])


def _real_terminal_snapshot() -> dict:
    """Exact shape written by the patched client at the end of a battle (no protocol/ts_wall)."""
    return {'in_game': False, 'ts': 183904883,
            'battle_result': {'valid': True, 'winner': 1, 'result': 0,
                              'result_name': 'NORMAL', 'my_side': 0, 'we_won': False,
                              'outcome': 'defeat', 'attacker_losses': 71,
                              'defender_losses': 26, 'ts': now_ms()}}


class _RealTerminalAfterOrder(_BattleEndsOnOrder):
    """The fake bridge's post-battle state is the real terminal snapshot on disk."""

    def __init__(self, actual, snapshot: dict, **kwargs):
        super().__init__(**kwargs)
        self.actual = actual
        self.snapshot = snapshot

    def state(self, timeout: float = 10.0) -> dict:
        if self.finished_at is not None:
            return self.actual.state(timeout=min(timeout, 0.2))
        return super().state(timeout)

    def raw_state(self, timeout: float = 1.0):
        if self.finished_at is None:
            return None
        snapshot = json.loads(json.dumps(self.snapshot))
        snapshot['battle_result']['ts'] = self.finished_at
        return snapshot


def test_real_client_terminal_snapshot() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        snapshot = _real_terminal_snapshot()
        (work / 'state.json').write_text(json.dumps(snapshot), encoding='utf-8')
        actual = _new_agent(work)
        actual.session = SimpleNamespace(alive=lambda: True, session_id='review')
        err = actual._validate_state(json.loads((work / 'state.json').read_text()))
        check('B17 the real client terminal snapshot is accepted',
              err == 'in_game=false', str(err))

        post = _RealTerminalAfterOrder(actual, snapshot, moves={}, legal={1: {3}},
                                       enemy_count=1)
        res, _unresolved = _battle_round(post, target=3)
        check('B18 last-order path returns the real defeat',
              res.get('outcome') == 'defeat' and res.get('battle_result', {}).get('ts')
              == post.finished_at,
              str({k: res.get(k) for k in ('status', 'outcome')})[:260])

        (work / 'state.json').write_text(json.dumps(snapshot), encoding='utf-8')
        intercall = _RealTerminalAfterOrder(actual, snapshot, moves={}, legal={1: {3}},
                                            enemy_count=1)
        intercall.finished_at = now_ms() - 500
        res2, _ = _battle_round(intercall, target=3)
        check('B19 inter-call path returns the real defeat',
              res2.get('outcome') == 'defeat'
              and res2.get('settled_between_calls') is True,
              str({k: res2.get(k) for k in ('status', 'outcome')})[:260])


# --------------------------------------------------------------------------- C: UNKNOWN orders
class _MoveUnknown(fixture.BattleSim):
    def execute(self, line, verify=None, result_timeout=20.0):
        if line.startswith('battle_move '):
            self.sent.append(line)
            return SimpleNamespace(status='UNKNOWN', line='', detail='no reply',
                                   seq=len(self.sent), sent=None)
        return super().execute(line, verify=verify, result_timeout=result_timeout)


class _DefendUnknown(_MoveUnknown):
    def execute(self, line, verify=None, result_timeout=20.0):
        if line == 'battle_defend':
            self.sent.append(line)
            return SimpleNamespace(status='UNKNOWN', line='', detail='no reply',
                                   seq=len(self.sent), sent=None)
        return super().execute(line, verify=verify, result_timeout=result_timeout)


def test_unknown_move_stops_round() -> None:
    sim = _MoveUnknown(moves={1: [[4, 5]]}, legal={1: set(), 2: {3}})
    res, unresolved = _battle_round(sim, target=3)
    check('C1 UNKNOWN move does not append a defend order',
          'battle_defend' not in sim.sent, f'sent={sim.sent}')
    check('C2 the move itself is recorded as unknown (not hidden by a later order)',
          bool(res.get('orders')) and res['orders'][-1].get('action') == 'move'
          and res['orders'][-1].get('status') == 'unknown', str(res.get('orders'))[:240])
    check('C3 the round is interrupted as unknown and blocked for reconcile',
          res.get('status') == 'interrupted'
          and (res.get('interrupt') or {}).get('reason') == 'order_unknown'
          and res.get('unknown') == 1 and res.get('ok') is False, str(res)[:300])
    check('C4 unresolved entry keeps the move action/hex',
          (unresolved or {}).get('order_action') == 'move'
          and (unresolved or {}).get('order_hex') == [4, 5], str(unresolved)[:240])


def test_unknown_defend_stops_round() -> None:
    sim = _DefendUnknown(moves={1: []}, legal={1: set()})
    res, _unresolved = _battle_round(sim, target=3)
    check('C5 UNKNOWN defend stops the round honestly',
          'battle_defend' in sim.sent and res.get('unknown') == 1
          and res.get('status') == 'interrupted'
          and (res.get('interrupt') or {}).get('reason') == 'order_unknown'
          and (res.get('orders') or [{}])[-1].get('action') == 'defend',
          str(res)[:300])


# --------------------------------------------------------------------------- D: livecheck/batch
def test_recording_validation() -> None:
    def make_tree(tmp: Path, *, with_manifest: bool = True,
                  manifest_state: str = 'complete') -> tuple[Path, bytes]:
        ev = tmp / 'ev'
        ev.mkdir()
        clip = ev / 'clip.mp4'
        payload = b'fake-mp4-bytes'
        clip.write_bytes(payload)
        if with_manifest:
            manifest_dir = ev / 's4b'
            manifest_dir.mkdir()
            (manifest_dir / 'manifest.json').write_text(json.dumps({
                'schema_version': 1, 'kind': 'recording_run', 'state': manifest_state,
                'segments': [{'segment_id': 's1', 'state': 'complete',
                              'path': str(clip), 'bytes': len(payload),
                              'sha256': hashlib.sha256(payload).hexdigest()}]}),
                encoding='utf-8')
        return ev, payload

    probe_ok = {'video': {'codec_type': 'video', 'codec_name': 'h264',
                          'width': 1920, 'height': 1080},
                'audio': {'codec_type': 'audio', 'codec_name': 'aac'},
                'duration': '12.5'}
    decode_ok = {'exit': 0, 'error_lines': 0, 'error_sample': []}
    with tempfile.TemporaryDirectory() as tmp:
        ev, _ = make_tree(Path(tmp))
        # The recorder also writes its own s3a-ipc clip manifest; it is not the run/segment
        # manifest and must be ignored rather than reported as a schema problem.
        (ev / 'manifest.json').write_text(json.dumps({
            'tool': 'obs-media-selftest', 'schema': 's3a-ipc-manifest/1', 'status': 'pass'}),
            encoding='utf-8')
        with patch.object(runner, '_ffprobe', return_value=dict(probe_ok)), \
                patch.object(runner, '_decode_errors', return_value=dict(decode_ok)):
            good = runner._validate_recording(ev)
        check('D1 a video+audio clip with matching complete manifest validates',
              good['ok'] is True and not good['problems'], str(good.get('problems'))[:240])

        with patch.object(runner, '_ffprobe', return_value={'error': 'probe failed'}), \
                patch.object(runner, '_decode_errors',
                             return_value={'exit': 1, 'error_lines': 0}):
            bad = runner._validate_recording(ev)
        check('D2 probe error + non-zero decode with empty stderr fails',
              bad['ok'] is False, str(bad.get('problems'))[:240])

    with tempfile.TemporaryDirectory() as tmp:
        ev, _ = make_tree(Path(tmp))
        with patch.object(runner, '_ffprobe',
                          return_value={**probe_ok, 'audio': None}), \
                patch.object(runner, '_decode_errors', return_value=dict(decode_ok)):
            no_audio = runner._validate_recording(ev)
        check('D3 a clip without an audio stream fails', no_audio['ok'] is False,
              str(no_audio.get('problems'))[:240])

    with tempfile.TemporaryDirectory() as tmp:
        ev, _ = make_tree(Path(tmp), with_manifest=False)
        with patch.object(runner, '_ffprobe', return_value=dict(probe_ok)), \
                patch.object(runner, '_decode_errors', return_value=dict(decode_ok)):
            no_manifest = runner._validate_recording(ev)
        check('D4 a clip without a recorder manifest fails', no_manifest['ok'] is False,
              str(no_manifest.get('problems'))[:240])

    with tempfile.TemporaryDirectory() as tmp:
        ev, _ = make_tree(Path(tmp), manifest_state='recording')
        with patch.object(runner, '_ffprobe', return_value=dict(probe_ok)), \
                patch.object(runner, '_decode_errors', return_value=dict(decode_ok)):
            incomplete = runner._validate_recording(ev)
        check('D5 an incomplete manifest fails', incomplete['ok'] is False,
              str(incomplete.get('problems'))[:240])

    with tempfile.TemporaryDirectory() as tmp, \
            patch.object(runner, '_ffprobe', return_value=probe_ok), \
            patch.object(runner, '_decode_errors', return_value=decode_ok):
        ev = Path(tmp)
        final = ev / 'video.mp4'
        final.write_bytes(b'final')
        (ev / 'video-video-only.mp4').write_bytes(b'intermediate')
        segment = {'kind': 'recording_segment', 'video': {'meta': {'ok': True},
                   'path': str(final), 'bytes': 5, 'sha256': hashlib.sha256(b'final').hexdigest()}}
        (ev / 'segment.json').write_text(json.dumps(segment))
        (ev / 'meta.json').write_text(json.dumps({'audio_muxed': True}))
        check('legacy accepts its sealed muxed file and video-only intermediate',
              runner._validate_recording(ev, 'legacy')['ok'])
        final.write_bytes(b'other')
        check('legacy rejects a same-size substituted video',
              not runner._validate_recording(ev, 'legacy')['ok'])
        final.write_bytes(b'final')
        (ev / 'extra.mp4').write_bytes(b'other')
        check('legacy rejects unlisted output', not runner._validate_recording(ev, 'legacy')['ok'])


def _livecheck_main(record_data: dict, argv: list[str]) -> int:
    with patch.object(runner, 'run', new=AsyncMock(return_value=record_data)), \
            patch.object(sys, 'argv', ['livecheck', *argv]):
        return runner.main()


def test_display_selection() -> None:
    # Exercise both CLIs together without starting a subprocess or touching a display.
    for options, expected in [([], None), (['--display-index', '0'], 0)]:
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()), \
                patch.object(batch.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1)) as child, \
                patch.object(batch, '_wait_no_client', return_value=[]):
            batch.main(['--battles', '1', '--out', tmp, *options])
            command = child.call_args.args[0]
            with patch.object(sys, 'argv', command[command.index(str(batch.LIVECHECK)):]), \
                    patch.object(runner, 'run', new=AsyncMock(return_value={})) as launch:
                runner.main()
            check(f'batch and livecheck select display {expected!r}', launch.await_args.args[3] == expected)

    suites = live_audit.specs('offline', ROOT / 'var' / 'offline')
    check('live audit leaves display selection to the session default',
          all('--display-index' not in item['argv'] for item in suites))


def test_post_stdio_scan() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ev = Path(tmp)
        worker = SimpleNamespace(pid=321, info={'name': 'python.exe'},
                                 cmdline=lambda: ['python', str(ROOT/'tools/vcmi_overlay_recorder.py'),
                                                  '--dir', str(ev/'state'), '--out', str(ev/'rec')],
                                 create_time=lambda: 123.5)
        with patch.object(runner, 'media_processes', return_value=[]), \
                patch.object(runner.psutil, 'process_iter', return_value=[worker]):
            result = runner._post_process_check(ev, [])
        check('post-exit scan identifies a surviving legacy worker',
              not result['ok'] and result['remaining_media_processes'][0]['pid'] == worker.pid)
        data = {}
        with patch.object(runner, 'media_processes', side_effect=OSError('scan unavailable')):
            try:
                with runner._save_after_stdio(ev, data, time.time()):
                    raise ValueError('transport failed')
            except ValueError:
                pass
        saved = json.loads((ev/'result.json').read_bytes())
        check('a transport exception still saves a timestamped failed scan',
              'transport failed' in saved['run_error'] and saved['process_check']['checked_at']
              and not saved['process_check']['ok'] and saved['process_check']['errors'])


def test_livecheck_verdicts() -> None:
    started_ms = now_ms()
    call = {'ok': True, 'enemies': [], 'status': 'completed', 'reason': None,
            'outcome': 'defeat'}
    fresh_result = _real_terminal_snapshot()['battle_result']
    call['battle_result'] = dict(fresh_result)
    base = {'start': {'ok': True}, 'calls': [call], 'started_ts_ms': started_ms,
            'state_battle_result': fresh_result, 'recording_validation': {'ok': True}}
    check('D6 a failed start with zero calls exits non-zero',
          _livecheck_main({'start': {'ok': False}, 'calls': []}, []) != 0)
    check('D7 zero calls (no battle evidence) exits non-zero',
          _livecheck_main({**base, 'calls': []}, []) != 0)
    check('D8 no new settlement exits non-zero',
          _livecheck_main({**base, 'state_battle_result': None}, []) != 0)
    check('D9 a stale settlement (older than the run) exits non-zero',
          _livecheck_main({**base, 'state_battle_result': {'valid': True, 'ts': 1000}}, []) != 0)
    check('D10 a normal lost battle with a fresh settlement exits zero',
          _livecheck_main(base, []) == 0)
    check('D11 --record without validated recording exits non-zero',
          _livecheck_main({**base, 'recording_validation': {'ok': False}}, ['--record']) != 0)
    check('D12 --record with validated recording exits zero',
          _livecheck_main(base, ['--record']) == 0)
    current = {**base, 'schema_version': 2, 'session_stop': {'ok': True}}
    check('a new run requires a process snapshot', _livecheck_main(current, []) != 0)
    check('a new run with a leftover fails even with a valid battle and recording',
          _livecheck_main({**current, 'process_check': {'ok': False}}, ['--record']) != 0)
    check('a stopped session with a clean snapshot passes',
          _livecheck_main({**current, 'process_check': {'ok': True}}, ['--record']) == 0)
    check('a stop RPC error is retained even with a clean snapshot',
          _livecheck_main({**current, 'session_stop': {'ok': False},
                           'process_check': {'ok': True}}, ['--record']) != 0)
    failed_mcp = {'ok': False, 'enemies': [], 'status': 'interrupted',
                  'reason': 'state_error', 'outcome': None, 'battle_result': None}
    check('D21 a disk defeat with a last state_error/no MCP outcome exits non-zero',
          _livecheck_main({**base, 'calls': [failed_mcp]}, []) != 0)
    wrong_outcome = {**call, 'outcome': 'victory'}
    check('D22 an MCP outcome that disagrees with the settlement exits non-zero',
          _livecheck_main({**base, 'calls': [wrong_outcome]}, []) != 0)

    for field in ('ts', 'attacker_losses', 'winner'):
        wrong_battle = {**call, 'battle_result': {**fresh_result, field: fresh_result[field] + 1}}
        check(f'D25 same outcome from a different settlement fails ({field})',
              _livecheck_main({**base, 'calls': [wrong_battle]}, []) != 0)
    incomplete = {**call, 'battle_result': {'ts': fresh_result['ts'], 'outcome': 'defeat'}}
    check('D26 incomplete MCP settlement fails',
          _livecheck_main({**base, 'calls': [incomplete]}, []) != 0)


def test_batch_out_and_settlement() -> None:
    settled = {'valid': True, 'outcome': 'defeat', 'ts': now_ms()}
    good_payload = {'state_battle_result': settled, 'started_ts_ms': now_ms() - 5000}
    check('D13 batch accepts a valid fresh settlement', batch._settlement_fresh(good_payload) is True)
    check('D14 batch rejects a stale settlement',
          batch._settlement_fresh({**good_payload, 'state_battle_result': {'valid': True,
                                                                           'ts': 1}}) is False)
    check('D15 batch rejects a missing/invalid settlement',
          batch._settlement_fresh({**good_payload, 'state_battle_result': None}) is False
          and batch._settlement_fresh({**good_payload,
                                       'state_battle_result': {'valid': False,
                                                               'ts': now_ms()}}) is False)
    with tempfile.TemporaryDirectory() as tmp:
        fake = {'seed': 1, 'exit': 0, 'started': True, 'settled': True, 'ended': True,
                'recording': None, 'calls': 2, 'battle_seconds': 1.0}
        with patch.object(batch, '_run_battle', return_value=fake), \
                patch.object(batch, '_wait_no_client', return_value=[]), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = batch.main(['--battles', '1', '--no-record', '--out', tmp])
        report_path = Path(tmp) / 'report.json'
        report = json.loads(report_path.read_text(encoding='utf-8'))
        check('D16 --out (a Path) serializes for the batch report', rc == 0 and
              isinstance(report.get('args', {}).get('out'), str), str(report.get('args'))[:200])

        fake_recorded = {**fake, 'recording': {'ok': False}}
        with patch.object(batch, '_run_battle', return_value=fake_recorded), \
                patch.object(batch, '_wait_no_client', return_value=[]), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = batch.main(['--battles', '1', '--record', '--out', tmp])
        check('D17 batch fails when a recorded battle has no validated recording', rc != 0)


def test_recording_manifest_coverage() -> None:
    """Review 2026-12-03: every produced clip must be declared with its own bytes+sha256."""
    probe_ok = {'video': {'codec_type': 'video', 'codec_name': 'h264',
                          'width': 1920, 'height': 1080},
                'audio': {'codec_type': 'audio', 'codec_name': 'aac'},
                'duration': '2.0'}
    decode_ok = {'exit': 0, 'error_lines': 0, 'error_sample': []}

    def write_manifest(ev: Path, segments: list[dict]) -> None:
        (ev / 'manifest.json').write_text(json.dumps({
            'schema_version': 1, 'kind': 'recording_run', 'state': 'complete',
            'segments': segments}, ensure_ascii=False), encoding='utf-8')

    with tempfile.TemporaryDirectory() as tmp:
        ev = Path(tmp)
        clip0 = ev / 'clip-000.mp4'
        clip1 = ev / 'clip-001.mp4'
        clip0.write_bytes(b'clip-zero-bytes')
        clip1.write_bytes(b'clip-one-bytes')

        def segment(path: Path, *, fields: bool = True) -> dict:
            payload = path.read_bytes()
            segment_data = {'path': str(path), 'state': 'complete'}
            if fields:
                segment_data.update(bytes=len(payload),
                                    sha256=hashlib.sha256(payload).hexdigest())
            return segment_data

        # 1) two decodable clips, manifest only lists the first -> must fail
        write_manifest(ev, [segment(clip0)])
        with patch.object(runner, '_ffprobe', return_value=dict(probe_ok)), \
                patch.object(runner, '_decode_errors', return_value=dict(decode_ok)):
            unlisted = runner._validate_recording(ev)
        check('D18 an mp4 absent from the recording manifest fails validation',
              unlisted['ok'] is False
              and any('not declared' in problem for problem in unlisted['problems']),
              str(unlisted.get('problems'))[:240])

        # 2) single clip whose manifest segment omits bytes and sha256 -> must fail
        clip1.unlink()
        write_manifest(ev, [segment(clip0, fields=False)])
        with patch.object(runner, '_ffprobe', return_value=dict(probe_ok)), \
                patch.object(runner, '_decode_errors', return_value=dict(decode_ok)):
            missing_fields = runner._validate_recording(ev)
        check('D19 a manifest segment without bytes/sha256 fails validation',
              missing_fields['ok'] is False
              and any('bytes' in problem or 'sha256' in problem
                      for problem in missing_fields['problems']),
              str(missing_fields.get('problems'))[:240])

        # 3) every clip declared with full fields -> passes
        clip1.write_bytes(b'clip-one-bytes')
        write_manifest(ev, [segment(clip0), segment(clip1)])
        with patch.object(runner, '_ffprobe', return_value=dict(probe_ok)), \
                patch.object(runner, '_decode_errors', return_value=dict(decode_ok)):
            complete = runner._validate_recording(ev)
        check('D20 all produced clips declared with bytes+sha256 passes',
              complete['ok'] is True and not complete['problems'],
              str(complete.get('problems'))[:240])

    # Same basename in two evidence directories: one manifest entry must not cover both.
    with tempfile.TemporaryDirectory() as tmp:
        ev = Path(tmp)
        clips = {}
        for folder in ('A', 'B'):
            clip = ev / folder / 'clip-000.mp4'
            clip.parent.mkdir()
            clip.write_bytes(f'{folder}-bytes'.encode())
            clips[folder] = clip

        def full_segment(path: Path) -> dict:
            payload = path.read_bytes()
            return {'path': str(path), 'state': 'complete', 'bytes': len(payload),
                    'sha256': hashlib.sha256(payload).hexdigest()}

        (ev / 'B' / 'manifest.json').write_text(json.dumps({
            'schema_version': 1, 'kind': 'recording_run', 'state': 'complete',
            'segments': [full_segment(clips['B'])]}), encoding='utf-8')
        with patch.object(runner, '_ffprobe', return_value=dict(probe_ok)), \
                patch.object(runner, '_decode_errors', return_value=dict(decode_ok)):
            shadowed = runner._validate_recording(ev)
        check('D23 a same-name clip in another directory is not covered by basename',
              shadowed['ok'] is False
              and any('not declared' in problem for problem in shadowed['problems']),
              str(shadowed.get('problems'))[:260])

        (ev / 'A' / 'manifest.json').write_text(json.dumps({
            'schema_version': 1, 'kind': 'recording_run', 'state': 'complete',
            'segments': [full_segment(clips['A'])]}), encoding='utf-8')
        with patch.object(runner, '_ffprobe', return_value=dict(probe_ok)), \
                patch.object(runner, '_decode_errors', return_value=dict(decode_ok)):
            both = runner._validate_recording(ev)
        check('D24 both same-name clips are valid when each has its own manifest entry',
              both['ok'] is True and not both['problems'],
              str(both.get('problems'))[:260])


# --------------------------------------------------------------------------- E: native dev build
def test_ocr_dependency() -> None:
    """The OCR dependency must declare a Python range that includes the project runtime."""
    import importlib.metadata as metadata

    from packaging.specifiers import SpecifierSet
    from packaging.version import Version

    meta = metadata.metadata('rapidocr')
    requires = (meta.get('Requires-Python') or '').strip()
    py_version = Version(sys.version.split()[0])
    check('E4 rapidocr requires-python covers this interpreter',
          bool(requires) and py_version in SpecifierSet(requires),
          f'python={py_version} rapidocr Requires-Python={requires!r}')
    try:
        metadata.version('rapidocr-onnxruntime')
        retired_installed = True
    except metadata.PackageNotFoundError:
        retired_installed = False
    from rapidocr import RapidOCR  # noqa: F401 - import only, no model init
    check('E5 rapidocr 3.x imports and the retired rapidocr-onnxruntime is gone',
          callable(RapidOCR) and not retired_installed,
          f'retired_installed={retired_installed}')
    from agent.h3.vision import _rows

    class _FakeOutput:
        boxes = [[[10.0, 20.0], [50.0, 20.0], [50.0, 40.0], [10.0, 40.0]]]
        txts = ('hello',)
        scores = (0.97,)

    check('E6 vision._rows normalises the RapidOCROutput shape',
          _rows(_FakeOutput()) == [('hello', 10, 20, 0.97)],
          str(_rows(_FakeOutput())))


def test_native_dev_build_gate() -> None:
    from test_native_promotion import Fixture
    from auto_heros3.recording.native_artifacts import NativeArtifactsError

    with tempfile.TemporaryDirectory() as tmp:
        clean = Fixture(Path(tmp))
        clean_result = clean.load()
        check('E1 a clean checkpoint reports release evidence',
              clean_result.get('dev_build') is False
              and clean_result.get('release_evidence') is True)

    with tempfile.TemporaryDirectory() as tmp:
        dirty = Fixture(Path(tmp))
        dirty.checkpoint.update(validation='not_run_dev_dirty_build', source_dirty=True)
        dirty.persist()
        try:
            dirty.load()
        except NativeArtifactsError as exc:
            check('E2 a dirty development checkpoint is rejected by default',
                  exc.code == 'native_checkpoint_dev_build', exc.code)
        else:
            check('E2 a dirty development checkpoint is rejected by default', False, 'accepted')
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter('always')
            with patch.dict('os.environ', {'AUTO_HEROS3_NATIVE_DEV': '1'}):
                dev_result = dirty.load()
        check('E3 only the explicit dev switch loads the dirty build',
              dev_result.get('dev_build') is True
              and dev_result.get('release_evidence') is False
              and any('development mode' in str(item.message) for item in caught),
              str([str(item.message) for item in caught])[:200])


# --------------------------------------------------------------------------- F: apply.py
BATTLE_PROCESSOR_STUB = '''#include "BattleProcessor.h"

void BattleProcessor::startBattle()
{
\tflowProcessor->onBattleStarted(*battle);
}
'''

GAME_HANDLER_CPP_STUB = '''#include "StdInc.h"
#include "CGameHandler.h"

void CGameHandler::start(bool resume)
{
}

void CGameHandler::tick(int millisecondsPassed)
{
\tturnTimerHandler->update(millisecondsPassed);
}
'''

GAME_HANDLER_H_STUB = '''class CGameHandler
{
public:
\tvoid start(bool resume);
\tvoid tick(int millisecondsPassed);
};
'''

ARTIFACT_INCLUDE = '#include "../lib/entities/artifact/CArtHandler.h"\n'
GRACE_ANCHOR = '\tflowProcessor->onBattleStarted(*battle);'


def _load_apply_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        'apply_temporary', ROOT / 'platform' / 'vcmi-patch' / 'apply.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_upstream_tree(root: Path) -> None:
    (root / 'server' / 'battles').mkdir(parents=True)
    (root / 'server').mkdir(parents=True, exist_ok=True)
    (root / 'client').mkdir(parents=True, exist_ok=True)   # copy_bridge_sources target
    (root / 'server' / 'battles' / 'BattleProcessor.cpp').write_text(
        BATTLE_PROCESSOR_STUB, encoding='utf-8')
    (root / 'server' / 'CGameHandler.cpp').write_text(
        GAME_HANDLER_CPP_STUB, encoding='utf-8')
    (root / 'server' / 'CGameHandler.h').write_text(GAME_HANDLER_H_STUB, encoding='utf-8')


def _run_apply(patcher) -> str:
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        rc = patcher.main()
    check('F0 apply.py exits 0', rc == 0, str(rc))
    return output.getvalue()


def _snapshot(root: Path) -> dict[str, str]:
    return {path.relative_to(root).as_posix(): path.read_text(encoding='utf-8')
            for path in sorted(root.rglob('*')) if path.is_file()}


def test_apply_clean_tree_grace() -> None:
    patcher = _load_apply_module()
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp)
        _make_upstream_tree(tree)
        patcher.TARGET = tree
        first_log = _run_apply(patcher)
        battle = (tree / 'server' / 'battles' / 'BattleProcessor.cpp').read_text(encoding='utf-8')
        handler = (tree / 'server' / 'CGameHandler.cpp').read_text(encoding='utf-8')
        check('F1 clean tree gets exactly one grace block on the first apply',
              battle.count('A3_BATTLE_START_GRACE_V2') == 1, first_log[-400:])
        anchor_at = battle.find(GRACE_ANCHOR)
        check('F2 the grace block sits immediately before onBattleStarted',
              anchor_at > 0 and battle[:anchor_at].rstrip().endswith(
                  'std::this_thread::sleep_for(std::chrono::milliseconds(graceMs));'))
        check('F3 grace includes and 20000 ms default are present once',
              battle.count('#include <chrono>') == 1
              and battle.count('#include <cstdlib>') == 1
              and battle.count('#include <thread>') == 1
              and 'battleOnly ? 20000 : 0' in battle
              and 'AUTO_HEROS3_BATTLE_START_GRACE_MS' in battle)
        check('F4 clean tree keeps a single debug-cheat tick + artifact include',
              handler.count('void CGameHandler::tick(int millisecondsPassed)') == 1
              and handler.count('void CGameHandler::processDebugCheatFile()') == 1
              and handler.count(ARTIFACT_INCLUDE) == 1)
        first = _snapshot(tree)
        second_log = _run_apply(patcher)
        second = _snapshot(tree)
        check('F5 the second application is byte-identical and warning-free',
              first == second and 'WARN' not in second_log, second_log[-400:])


def test_apply_repairs_damaged_tree() -> None:
    patcher = _load_apply_module()
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp)
        _make_upstream_tree(tree)
        # Simulate an old patcher: includes inserted but no grace block, and duplicated artifact
        # includes from the prefix-match bug.
        battle_path = tree / 'server' / 'battles' / 'BattleProcessor.cpp'
        battle = battle_path.read_text(encoding='utf-8').replace(
            '#include "BattleProcessor.h"',
            '#include "BattleProcessor.h"\n\n#include <chrono>\n#include <cstdlib>\n#include <thread>')
        battle_path.write_text(battle, encoding='utf-8')
        handler_path = tree / 'server' / 'CGameHandler.cpp'
        handler = handler_path.read_text(encoding='utf-8')
        handler = handler.replace('#include "CGameHandler.h"\n',
                                  '#include "CGameHandler.h"\n' + ARTIFACT_INCLUDE * 3)
        handler_path.write_text(handler, encoding='utf-8')
        patcher.TARGET = tree
        log = _run_apply(patcher)
        battle = battle_path.read_text(encoding='utf-8')
        handler = handler_path.read_text(encoding='utf-8')
        check('F6 an includes-only tree is repaired with one grace block',
              battle.count('A3_BATTLE_START_GRACE_V2') == 1
              and battle.count('#include <chrono>') == 1
              and battle.find(GRACE_ANCHOR) > 0, log[-400:])
        check('F7 duplicated artifact includes are normalised to one',
              handler.count(ARTIFACT_INCLUDE) == 1, log[-300:])
        check('F8 repairs produce a single tick implementation',
              handler.count('void CGameHandler::tick(int millisecondsPassed)') == 1)
        before = _snapshot(tree)
        second_log = _run_apply(patcher)
        check('F9 a repaired tree is idempotent on the next run',
              _snapshot(tree) == before and 'WARN' not in second_log, second_log[-300:])


# --------------------------------------------------------------------------- main
# --------------------------------------------------------------------------- G: live cleanup ownership
def test_live_save_slot_ownership() -> None:
    """Review 2026-12-03: default fresh-map runs must never delete a real save directory."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        original_root = native_e2e.SAVE_ROOT
        original_run = native_e2e._RUN_SAVE_SUBDIR
        native_e2e.SAVE_ROOT = root
        native_e2e._reset_save_slot_state()
        try:
            slot = native_e2e.save_slot_dir()
            slot.mkdir(parents=True)
            marker = slot / 'unrelated.vsgm1'
            marker.write_bytes(b'user-save')
            target, _evidence = native_e2e.select_map(root, None)
            result = native_e2e.cleanup_save_slot()
            check('G1 a fresh-map run never deletes a pre-existing save slot directory',
                  target == 'Maps/Arrogance' and marker.exists()
                  and result.get('created_by_run') is False and not result.get('removed'),
                  str(result)[:240])

            native_e2e._reset_save_slot_state()
            slot = native_e2e.save_slot_dir()
            slot.mkdir(parents=True)
            marker = slot / 'unrelated.vsgm1'
            marker.write_bytes(b'user-save')
            fixture = root / 'fixture.vsgm1'
            fixture.write_bytes(b'fixture-save')
            target, evidence = native_e2e.select_map(root, fixture)
            resolved = native_e2e.save_slot_dir()
            check('G2a an explicit save uses a new slot when the base directory exists',
                  target.startswith('Saves/') and resolved != slot and marker.exists(),
                  f'{resolved} vs {slot}')
            check('G2b the copied save lives in the new slot',
                  resolved.exists()
                  and Path(evidence['copy']).is_relative_to(resolved))
            cleanup = native_e2e.cleanup_save_slot()
            check('G2c cleanup removes only this run\'s slot and keeps the unrelated save',
                  cleanup.get('created_by_run') is True and not resolved.exists()
                  and marker.exists(), str(cleanup)[:260])
        finally:
            native_e2e.SAVE_ROOT = original_root
            native_e2e._RUN_SAVE_SUBDIR = original_run
            native_e2e._SAVE_SLOT_CREATED = False
            native_e2e._SAVE_SLOT_FILES.clear()


def test_live_process_ownership() -> None:
    external = [{'pid': 100, 'name': 'vcmi_client.exe', 'created': 1001.0}]
    classified = live_audit.attribute_media(external, {})
    check('G3 a media process this batch did not spawn is foreign, never owned',
          classified['foreign'] == external and not classified['owned'], str(classified))
    owned = live_audit.attribute_media(external, {100: 1001.0})
    check('G4 an exact pid+create-time identity is recognized as owned',
          owned['owned'] == external and not owned['foreign'], str(owned))
    reused = live_audit.attribute_media(external, {100: 9000.0})
    check('G5 a reused pid with another create time stays foreign',
          not reused['owned'] and reused['foreign'], str(reused))

    # A state file names a pid but also its create time; a reused pid must never be adopted.
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        session = work / 'session.json'
        session.write_text(json.dumps({'session_id': 's1', 'client_pid': 123,
                                       'client_create_time': 1001.0}), encoding='utf-8')
        reused_row = [{'pid': 123, 'name': 'vcmi_client.exe', 'created': 1040.0}]
        adopted: dict = {}
        live_audit._state_owned(adopted, [str(work)], reused_row, 1000.0)
        check('G6 a reused pid is not adopted from a session create-time mismatch',
              not adopted, str(adopted))
        live_audit._state_owned(adopted, [str(work)],
                                [{'pid': 123, 'name': 'vcmi_client.exe', 'created': 1001.0}],
                                1000.0)
        check('G7 a matching session create time is adopted',
              adopted == {123: 1001.0}, str(adopted))

        near = [{'pid': 123, 'name': 'vcmi_client.exe', 'created': 1001.5}]
        rejected = {}
        live_audit._state_owned(rejected, [str(work)], near, 1000.0)
        check('G8 sub-second PID reuse is foreign in both ownership paths',
              not rejected and live_audit.attribute_media(near, adopted)['foreign'] == near)
        with patch.object(live_audit, 'psutil_mod') as get_ps:
            proc = get_ps.return_value.Process.return_value
            proc.create_time.return_value = 1001.5
            live_audit.reap_owned(adopted, [])
            check('G9 reaping rechecks exact process identity', not proc.kill.called)


def main() -> int:
    test_battle_only_launch_guards()
    test_offscreen_window_ownership()
    test_config_restore_ownership()
    test_cross_process_restore_and_corrupt_backup()
    test_overlapping_restore_keeps_newer_edit()
    test_restore_crash_boundary()
    test_target_locked_through_commit_and_cleanup()
    test_lost_state_is_unknown()
    test_stale_settlement_not_reported()
    test_fresh_settlement_is_surfaced()
    test_pre_call_settlement_not_current()
    test_battle_ended_between_calls()
    test_delayed_settlement_on_both_maps()
    test_empty_state_is_not_game_over()
    test_real_client_terminal_snapshot()
    test_unknown_move_stops_round()
    test_unknown_defend_stops_round()
    test_recording_validation()
    test_recording_manifest_coverage()
    test_display_selection()
    test_livecheck_verdicts()
    test_post_stdio_scan()
    test_batch_out_and_settlement()
    test_ocr_dependency()
    test_native_dev_build_gate()
    test_live_save_slot_ownership()
    test_live_process_ownership()
    test_apply_clean_tree_grace()
    test_apply_repairs_damaged_tree()
    failed = [item for item in RESULTS if not item[1]]
    print(f'\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
