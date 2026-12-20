# -*- coding: utf-8 -*-
"""Standard MCP server (official Python SDK v2) for LLM takeover of VCMI.

First principle: **no LLM command -> the game does not move.**  Nothing here runs a driver,
auto-plays, auto-answers dialogs or auto-fights.  Tools only observe, execute one requested
action, report decision points, and keep the runtime alive.

Layout (B0.2): the implementation lives in ``src/auto_heros3/mcp/server.py``; the canonical
entry stays ``tools/mcp_server_v2.py`` (a module-alias shim), so the DSH MCP registration and
all historical commands are unchanged.

Run (stdio):      python -X utf8 tools/mcp_server_v2.py
Self test:        python -X utf8 tools/mcp_server_v2.py --selftest

Tools:
  session_start(map, dir) -> start the owned client (explicit business action)
  session_stop()          -> stop only the owned client, report leftovers
  game_status()           -> session/day/status/offscreen
  game_observe()          -> player-visible digest (heroes/towns/objects/query/battle)
  game_act(action)        -> ONE action (whitelist), returns status/seq/evidence/decision point
  game_events()           -> persisted decision points (battle/query/game-over/level-up)
  battle_round(target)    -> lead ONE battle round (refuses auto-answer by default)
  save_game()/load_game() -> save slots, verified against file/state before/after observation
  lease_acquire()/release()-> single-writer lease with an in-memory token (restart => re-acquire)

Honest result contract (S0 / D-007):
  status   completed | submitted | rejected | unknown | interrupted
  ok       True ONLY when status == 'completed' (the post-condition was observed)
  accepted True when the engine bridge replied OK to the command; it is NOT a claim that the
           action took effect (averifier can still reject/keep it submitted)
  A bridge REJECTED/ERR reply and a bridge UNKNOWN/timeout are terminal: the post-condition
  verifier can never upgrade them to completed.
"""
from __future__ import annotations

import argparse
import base64
import functools
import hashlib
import json
import os
import re
import shutil
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

# B0.2: resolve the repository root by marker instead of a fragile parents[N] hop.  This file
# moved from tools/ to src/auto_heros3/mcp/, so parents[1] would silently point at src/auto_heros3.
# The bootstrap also keeps the legacy bare-module imports working: vcmi_agent/fog_path/vcmi_shot
# still live in tools/ and are imported by bare name below.
_HERE = Path(__file__).resolve()
for _candidate in (_HERE, *_HERE.parents):
    if ((_candidate / 'tools' / 'mcp_server_v2.py').is_file()
            and (_candidate / 'platform' / 'vcmi-patch' / 'apply.py').is_file()):
        _REPO = _candidate
        break
else:  # pragma: no cover - a broken checkout must fail loudly, never guess a directory
    raise RuntimeError(f'cannot locate the auto-heros3 repository root above {_HERE}')
for _path in (str(_REPO), str(_REPO / 'tools'), str(_REPO / 'src')):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from auto_heros3.paths import repo_root  # noqa: E402

ROOT = repo_root(_HERE)
if ROOT != _REPO:  # pragma: no cover - a layout/resolver disagreement must fail loudly
    raise RuntimeError(f'repository root disagreement: bootstrap={_REPO} paths={ROOT}')

from auto_heros3.paths import runtime_paths_from_env  # noqa: E402
from auto_heros3.runtime.context import RuntimeContext  # noqa: E402
from auto_heros3.recording.lock_guard import recording_lock_guard  # noqa: E402

# B0.4c: single owner for the mutable runtime state (lease token / mutation gate / events lock /
# recorder process handle / writable paths).  The historical module attributes are served by the
# _ServerModule bridge at the bottom of this file, so fixtures patch the state that is read.
_RUNTIME = RuntimeContext(paths=runtime_paths_from_env(ROOT))
# Wall timestamp of the last battle outcome written to the overlay (dedupe across calls).
_LAST_BATTLE_RESULT_TS: int | None = None
# Admission is separate from each native run's stop lock. It covers the long
# prepare/connect/start interval before a recorder handle can be published.
_RECORDING_ADMISSION_LOCK = threading.Lock()
_RECORDING_PREPARING: dict | None = None


def _recording_start_admission(function):
    @functools.wraps(function)
    def guarded(*args, **kwargs):
        global _RECORDING_PREPARING
        if not _RECORDING_ADMISSION_LOCK.acquire(blocking=False):
            return {'ok': False, 'error': 'recording_start_in_progress' if _RECORDING_PREPARING
                    else 'recording_stop_in_progress', 'retryable': True}
        token = uuid.uuid4().hex
        _RECORDING_PREPARING = {'token': token, 'mcp_pid': os.getpid()}
        try:
            return function(*args, **kwargs)
        finally:
            # Unexpected preparation errors must not strand this attempt's
            # persistent lock. Never release a live or pre-existing run's lock.
            try:
                owner = json.loads(_recording_lock_path().read_text(encoding='utf-8'))
                if (isinstance(owner, dict) and owner.get('preparing_token') == token
                        and _active_recording_info() is None):
                    _release_recording_lock()
            except (OSError, ValueError):
                pass
            finally:
                _RECORDING_PREPARING = None
                _RECORDING_ADMISSION_LOCK.release()
    return guarded


# ---------------------------------------------------------------- runtime paths (B0.4c)
# Writable state paths are resolved once from the TEST-ONLY AUTO_HEROS3_* overrides by
# auto_heros3.paths.runtime_paths_from_env() and owned by the RuntimeContext (_RUNTIME.paths).
# MCP Python SDK v2 renamed FastMCP to MCPServer; keep a v1 fallback for older installs.
try:  # pragma: no cover - depends on the installed SDK
    from mcp.server.mcpserver import MCPServer
    mcp = MCPServer('auto-heros3')
    try:
        from mcp.server.mcpserver import Image  # type: ignore
    except Exception:
        Image = None  # type: ignore
except Exception:  # pragma: no cover
    from mcp.server.fastmcp import FastMCP
    mcp = FastMCP('auto-heros3')
    try:
        from mcp.server.fastmcp import Image  # type: ignore
    except Exception:
        Image = None  # type: ignore

from auto_heros3.battle_sim import validate_scenario  # noqa: E402
from vcmi_agent import VcmiAgent  # noqa: E402
# action -> (bridge command, ordered argument names).  B0.3: the table lives in
# auto_heros3.domain.action_specs and is re-exported here for call sites and tests.
from auto_heros3.domain.action_specs import ACTION_SPECS, ACTIONS  # noqa: E402
_OVERLAY_MAX = 600
# N5: the on-video panel must keep the model's reasoning.  A plain "last N lines" trim evicted
# thoughts almost immediately (they are the most frequent line kind), so the panel keeps the last
# _OVERLAY_THOUGHT_KEEP reasoning lines plus the most recent other lines; the complete feed is
# additionally appended to overlay_history.jsonl (rotated once at 4 MB).
_OVERLAY_THOUGHT_KEEP = 120
_OVERLAY_TRIM_BYTES = 512 * 1024
_OVERLAY_HISTORY_MAX_BYTES = 4 * 1024 * 1024
def _recordings_root() -> Path:
    """Recorder output root: env override for isolated live tests, else follow (patched) ROOT."""
    override = _RUNTIME.paths.recordings_override
    return override if override is not None else ROOT / 'var' / 'recordings'


def _safe_save_name(name: str) -> str:
    return ''.join(ch for ch in (name or '') if ch.isalnum() or ch in '-_.')[:48]


def _saves_meta_path() -> Path:
    return _dir() / 'saves.json'


def _load_saves_meta() -> dict:
    try:
        data = json.loads(_saves_meta_path().read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _dir() -> Path:
    _RUNTIME.paths.state_dir.mkdir(parents=True, exist_ok=True)
    return _RUNTIME.paths.state_dir


def _agent() -> VcmiAgent:
    a = VcmiAgent(str(_dir()), log=False)
    a.session = a._load_session()
    try:
        import vcmi_shot
        wins = vcmi_shot.find_window_for_pid(a.session.client_pid) if a.session and a.session.alive() else []
        if wins:
            a.hwnd = wins[0][0]
    except Exception:
        pass
    return a


LEASE_TTL = 600.0        # seconds; every accepted action renews the lease
# The lease token is owned by _RUNTIME.lease_token (RuntimeContext) and mirrored to
# <dir>/lease.json.  A server restart loses the in-memory token, so a stale lease file can never
# be used by a new process - it must call lease_acquire() again.


def _lease_record(token: str) -> dict:
    return {'owner': 'llm', 'token': token, 'expires_at': time.time() + LEASE_TTL}


def _require_lease() -> None:
    if not _RUNTIME.lease_token:
        raise RuntimeError('no lease: call lease_acquire first '
                           '(lease tokens do not survive a server restart)')
    path = _dir() / 'lease.json'
    try:
        lease = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raise RuntimeError('no lease: call lease_acquire first')
    if not isinstance(lease, dict) or lease.get('owner') != 'llm':
        raise RuntimeError('lease not held by this session')
    if lease.get('token') != _RUNTIME.lease_token:
        raise RuntimeError('lease token mismatch: call lease_acquire again')
    try:
        expired = float(lease.get('expires_at') or 0) < time.time()
    except (TypeError, ValueError):
        expired = True
    if expired:
        raise RuntimeError('lease expired: call lease_acquire again')
    # renew on every accepted action so long play sessions do not lose control mid-turn
    try:
        path.write_text(json.dumps(_lease_record(_RUNTIME.lease_token)), encoding='utf-8')
    except OSError:
        pass


# ---------------------------------------------------------------- unresolved prior actions (R2)
# A mutating action whose outcome could not be observed (bridge timeout, unreadable after-state)
# must not be bypassed by a new request_id / helper.  The marker blocks every further mutating
# action until the caller has inspected the game and explicitly closed it with
# resolve_unresolved(); that tool records the observation and never turns unknown into success.
def _unresolved_path() -> Path:
    return _dir() / 'unresolved.json'


def _load_unresolved() -> dict | None:
    try:
        data = json.loads(_unresolved_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _set_unresolved(entry: dict) -> None:
    _atomic_write_json(_unresolved_path(), entry)


def _unresolved_error(request: str | None = None) -> dict | None:
    """Error dict when a previous mutating action is still unresolved, else None."""
    unresolved = _load_unresolved()
    if unresolved is None:
        return None
    same_request = bool(request) and request == unresolved.get('request_id')
    return {'ok': False, 'sent': False,
            'error': 'request_pending' if same_request else 'unresolved_prior_action',
            'request_id': request,
            'unresolved': {key: unresolved.get(key) for key in
                           ('action', 'args', 'action_id', 'request_id', 'seq', 'status',
                            'evidence', 'ts') if key in unresolved},
            'hint': ('inspect the game (game_observe/game_action_status), then close it with '
                     'resolve_unresolved(action_id=<id>, observed=<what you saw>) before any '
                     'new action')}


# --------------------------------------------------- D-014 mutation serialization / UI gate
# The client can issue tool calls concurrently (observed in the third batch: five `recruit` calls
# in one reply -> an open CGarrisonDialogQuery went stale and VCMI_client crashed).  A mutating
# tool therefore owns a single process-wide slot from BEFORE it reads the pre-state until its
# verified result is produced.  A second mutating call is refused with error=in_flight instead of
# being queued: queueing would silently replay a command seconds later against a changed game.
# Same-thread re-entry is allowed because composite tools (move_near -> game_act) call the inner
# action themselves.  The lease remains the cross-process single-writer guard; this gate covers
# concurrent calls inside one MCP process.


def _mutation_owner_snapshot() -> dict | None:
    """Read-only view of the mutation currently in flight (None when the slot is free)."""
    owner = _RUNTIME.mutation_owner
    if not owner:
        return None
    snapshot = dict(owner)
    started = snapshot.get('started_at')
    if isinstance(started, (int, float)):
        snapshot['age_s'] = round(max(0.0, time.time() - started), 2)
    return snapshot


def _in_flight_error(tool: str) -> dict:
    return {'ok': False, 'sent': False, 'error': 'in_flight', 'tool': tool,
            'in_flight': _mutation_owner_snapshot(),
            'hint': ('another mutating MCP call is still running; wait for it to finish, then '
                     're-observe (game_observe/game_brief) before issuing the next action '
                     '(D-014: mutating calls must never be sent concurrently)')}


@contextmanager
def _mutation_slot(tool: str):
    """Own the single mutation slot for `tool`; yields an in_flight error dict when it is taken."""
    depth = int(getattr(_RUNTIME.mutation_local, 'depth', 0) or 0)
    if depth:
        _RUNTIME.mutation_local.depth = depth + 1
        try:
            yield None
        finally:
            _RUNTIME.mutation_local.depth -= 1
        return
    if not _RUNTIME.mutation_lock.acquire(blocking=False):
        yield _in_flight_error(tool)
        return
    _RUNTIME.mutation_local.depth = 1
    _RUNTIME.mutation_owner = {'tool': tool, 'pid': os.getpid(),
                       'thread': threading.current_thread().name,
                       'started_at': time.time()}
    try:
        yield None
    finally:
        _RUNTIME.mutation_owner = None
        _RUNTIME.mutation_local.depth = 0
        _RUNTIME.mutation_lock.release()


def _serialized_mutation(tool: str):
    """Decorator: run a mutating MCP tool only when no other mutation is in flight (D-014)."""
    def decorate(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            with _mutation_slot(tool) as busy:
                if busy is not None:
                    # The refused concurrent call is evidence too: record it, then never run it.
                    try:
                        _ledger({'action': tool, 'status': 'rejected', 'accepted': False,
                                 'error': 'in_flight',
                                 'evidence': 'in_flight: another mutating call is still running',
                                 'detail': (busy.get('in_flight') or {}).get('tool')})
                    except Exception:  # noqa: BLE001 - the gate must never raise
                        pass
                    return busy
                return func(*args, **kwargs)
        return wrapper
    return decorate


# D-014 ①b: while the engine has a pending query (town/dialog/level-up/battle prompt), a new
# mutating command is refused instead of racing the open dialog.  Only the two query-resolution
# actions pass; everything else must wait until the player has answered/closed it and re-observed.
_QUERY_EXEMPT_ACTIONS = frozenset({'answer', 'close_window'})


def _ledger(entry: dict) -> None:
    """Append-only action ledger (audit + idempotency for S4).

    R6: every entry carries the logical run/branch/epoch it belongs to, so a ledger read months
    later can tell a fresh game from a load in the same session.
    """
    import datetime
    entry = dict(entry)
    entry["ts"] = datetime.datetime.now().isoformat(timespec="seconds")
    entry.setdefault("source", "llm")
    try:
        run = _run_identity()
        entry.setdefault("run_id", run.get("run_id"))
        entry.setdefault("branch_id", run.get("branch_id"))
        entry.setdefault("epoch", run.get("epoch"))
    except Exception:  # noqa: BLE001 - the ledger must never break an action
        pass
    try:
        with open(_dir() / "actions.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _overlay(kind: str, text: str, ts: str | None = None) -> None:
    """Append one line to the recorder feed (<dir>/overlay.jsonl).

    The standalone overlay recorder renders these lines into the widened 16:9 panel, so a
    video of a run shows the model's reasoning and each operation next to the game frame.

    Trimming (N5) keeps the last _OVERLAY_THOUGHT_KEEP `thought` lines plus the newest other
    lines up to _OVERLAY_MAX total; the complete feed also goes to overlay_history.jsonl so the
    reasoning history can be recovered even after the live panel moved on.
    """
    import datetime
    if not text:
        return
    entry = {'ts': ts or datetime.datetime.now().strftime('%H:%M:%S'),
             'kind': kind, 'text': str(text)[:500]}
    line = json.dumps(entry, ensure_ascii=False)
    path = _dir() / 'overlay.jsonl'
    history = _dir() / 'overlay_history.jsonl'
    try:
        if path.exists() and path.stat().st_size > _OVERLAY_TRIM_BYTES:
            entries = []
            for raw in path.read_text(encoding='utf-8').splitlines():
                try:
                    item = json.loads(raw)
                    if isinstance(item, dict):
                        entries.append(item)
                except ValueError:
                    continue
            thoughts = [item for item in entries if item.get('kind') == 'thought']
            others = [item for item in entries if item.get('kind') != 'thought']
            keep_thoughts = thoughts[-_OVERLAY_THOUGHT_KEEP:]
            # Reserve one slot for the line that is appended right after the trim, so the panel
            # ends up at _OVERLAY_MAX lines, not _OVERLAY_MAX + 1.
            keep_others = others[-(max(0, _OVERLAY_MAX - len(keep_thoughts) - 1)):]
            # Preserve original order: a thought and an action on the same line should still
            # render in the order they happened.
            keep_ids = {id(item) for item in keep_thoughts + keep_others}
            kept = [item for item in entries if id(item) in keep_ids]
            path.write_text('\n'.join(json.dumps(item, ensure_ascii=False)
                                     for item in kept) + '\n', encoding='utf-8')
        with path.open('a', encoding='utf-8') as f:
            f.write(line + '\n')
    except OSError:
        pass
    try:
        if history.exists() and history.stat().st_size > _OVERLAY_HISTORY_MAX_BYTES:
            rotated = _dir() / 'overlay_history.1.jsonl'
            try:
                if rotated.exists():
                    rotated.unlink()
                history.replace(rotated)
            except OSError:
                pass
        with history.open('a', encoding='utf-8') as f:
            f.write(line + '\n')
    except OSError:
        pass


# ---------------------------------------------------------------- observation projections
# B0.3: the pure projection helpers live in auto_heros3.observation.digest and are re-exported
# here for the existing call sites (game_observe/game_brief) and for the offline suites that
# read M._digest / M._hero_digest / the projection caps.  The caps are re-exported (not copied)
# so the folded table in the digest module stays the single source of truth.
from auto_heros3.observation.digest import (  # noqa: E402
    _BATTLE_OBS_FIELDS, _BRIEF_ARTIFACTS_MAX, _BRIEF_SPELLS_MAX, _HERO_ARTIFACTS_MAX,
    _HERO_OBS_FIELDS, _HERO_SKILLS_MAX, _HERO_SPELLS_MAX, _RECENT_INFO_MAX,
    _RECENT_INFO_TEXT_MAX, _STACK_OBS_FIELDS, _digest, _hero_brief, _hero_digest,
    _optional_fields, _recent_info, _stack_digest, _town_brief, _town_digest, _truncate,
)


# --------------------------------------------------------- decision events (persisted)
# Decision points are persisted to <dir>/events.jsonl with monotonic ids, so they survive context
# compaction and server restarts.  <dir>/events_cursor.json remembers which ids the client has
# already read; game_events() returns the last 20 events plus everything unread.  There is no
# in-memory battle edge any more: transitions are diffed against <dir>/events_state.json.
_EVENT_MAX_ENTRIES = 500


def _json_load(path: Path, default):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default
    return data if isinstance(data, type(default)) else default


def _atomic_write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + '.tmp')
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True), encoding='utf-8')
        os.replace(tmp, path)
    except OSError:
        pass


def _write_durable_json(path: Path, data) -> None:
    """Publish ownership or delivery evidence, propagating every I/O error.

    Callers own rollback: a failed write is never evidence that a spawned host
    exited. Use a unique sibling so cleanup removes only this attempt's file.
    """
    path = Path(path)
    tmp = path.with_name(path.name + '.tmp-' + uuid.uuid4().hex)
    created = False
    try:
        with tmp.open('xb') as handle:
            created = True
            handle.write(json.dumps(data, ensure_ascii=False, sort_keys=True).encode('utf-8'))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if created:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


_recording_write_json = _write_durable_json


@contextmanager
def _file_lock(name: str, timeout: float = 10.0):
    """Cross-process writer lock (O_EXCL lock file) for read-modify-replace sections.

    The atomic file replace only prevents half-written files; without a lock two processes can
    still lose an update (read old revision -> both write).  Stale locks older than 10 s are
    reclaimed so a crashed writer cannot block the game forever.
    """
    lock_path = _dir() / f'.lock_{name}'
    fd = None
    deadline = time.time() + timeout
    while fd is None:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, str(os.getpid()).encode('ascii'))
            except OSError:
                pass
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > 10:
                    lock_path.unlink()
                    continue
            except OSError:
                pass
            if time.time() >= deadline:
                raise RuntimeError(f'file lock {name} is busy')
            time.sleep(0.05)
    try:
        yield
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            lock_path.unlink()
        except OSError:
            pass


def _events_state_path() -> Path:
    return _dir() / 'events_state.json'


def _events_path() -> Path:
    return _dir() / 'events.jsonl'


def _events_cursor_path() -> Path:
    return _dir() / 'events_cursor.json'


def _event_state_default() -> dict:
    return {'next_id': 1, 'battle_active': False, 'query_sig': None,
            'game_status': None, 'levels': {}}


def _query_sig(query) -> str | None:
    if not query:
        return None
    try:
        return json.dumps(query, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(query)


def _append_events(events: list) -> None:
    if not events:
        return
    path = _events_path()
    try:
        with path.open('a', encoding='utf-8') as handle:
            for event in events:
                handle.write(json.dumps(event, ensure_ascii=False) + '\n')
        if path.stat().st_size > 512 * 1024:
            lines = path.read_text(encoding='utf-8').splitlines()[-_EVENT_MAX_ENTRIES:]
            path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    except OSError:
        pass


def _record_events(st: dict) -> list:
    """Diff *st* against the persisted decision state and append the new transitions."""
    if not st:
        return []
    stamp = time.strftime('%Y-%m-%d %H:%M:%S')
    with _RUNTIME.events_lock, _file_lock('events_state'):
        state = _json_load(_events_state_path(), _event_state_default())
        try:
            state['next_id'] = int(state.get('next_id') or 1)
        except (TypeError, ValueError):
            state['next_id'] = 1
        new: list = []

        def add(kind: str, detail: dict) -> None:
            event = {'id': int(state['next_id']), 'ts': stamp, 'type': kind,
                     'day': (st.get('date') or {}).get('day')}
            event.update(detail)
            state['next_id'] = int(state['next_id']) + 1
            new.append(event)

        battle = st.get('battle') or {}
        battle_now = bool(battle.get('active'))
        if battle_now and not state.get('battle_active'):
            add('battle_started', {'my_side': battle.get('my_side'),
                                   'active_stack': battle.get('active_stack'),
                                   'stacks': len(battle.get('stacks') or [])})
        if state.get('battle_active') and not battle_now:
            add('battle_ended', {'status': st.get('status')})
        state['battle_active'] = battle_now
        sig = _query_sig(st.get('query'))
        if sig is not None and sig != state.get('query_sig'):
            add('query_opened', {'query': st.get('query')})
        state['query_sig'] = sig
        game_status = st.get('status')
        if game_status in ('WINNER', 'LOSER') and state.get('game_status') != game_status:
            add('game_over', {'status': game_status})
            _overlay('terminal', '终局：' + ('胜利' if game_status == 'WINNER' else '失败')
                     + f'（引擎判定 {game_status}）')
        state['game_status'] = game_status
        levels = state.get('levels') if isinstance(state.get('levels'), dict) else {}
        for hero in st.get('heroes') or []:
            level = hero.get('level') if isinstance(hero, dict) else None
            idx = hero.get('index') if isinstance(hero, dict) else None
            if isinstance(level, (int, float)) and not isinstance(level, bool) and idx is not None:
                old = levels.get(str(idx))
                if isinstance(old, (int, float)) and level > old:
                    add('level_up', {'hero': idx, 'level': level})
                levels[str(idx)] = level
        state['levels'] = levels
        _atomic_write_json(_events_state_path(), state)
        _append_events(new)
        return new


def _read_events() -> list:
    try:
        lines = _events_path().read_text(encoding='utf-8').splitlines()
    except OSError:
        return []
    events = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and 'id' in event and 'type' in event:
            events.append(event)
    return events


def _read_event_cursor() -> int:
    data = _json_load(_events_cursor_path(), {'last_id': 0})
    try:
        return int(data.get('last_id') or 0)
    except (TypeError, ValueError):
        return 0


def _write_event_cursor(last_id: int) -> None:
    _atomic_write_json(_events_cursor_path(),
                       {'last_id': int(last_id),
                        'updated_at': time.strftime('%Y-%m-%d %H:%M:%S')})


def _current_decisions(st: dict) -> list:
    """Stateless decision points visible in the current observation (same shape as before)."""
    points: list = []
    if not st:
        return points
    if st.get('query'):
        points.append({'type': 'query_opened', 'query': st.get('query')})
    battle = st.get('battle') or {}
    if battle.get('active'):
        points.append({'type': 'battle_started', 'my_side': battle.get('my_side'),
                       'active_stack': battle.get('active_stack'),
                       'stacks': battle.get('stacks')})
    if battle.get('active_stack') == -1:
        points.append({'type': 'deployment', 'active_stack': -1})
    if st.get('status') in ('WINNER', 'LOSER'):
        points.append({'type': 'game_over', 'status': st.get('status')})
    return points


def _decision_bundle(st: dict) -> list:
    """Persist transitions and merge them with the stateless points (deduplicated by type).

    Current stateless points win over the persisted transition events because they carry the
    full battle detail (stacks/active_stack) that the battle tools need; transitions add the
    events that are only visible as a history (battle_ended, level_up).
    """
    transitions = _record_events(st)
    points: list = []
    seen: set = set()
    for point in _current_decisions(st):
        if point.get('type') not in seen:
            points.append(point)
            seen.add(point.get('type'))
    for event in transitions:
        if event.get('type') not in seen:
            points.append(event)
            seen.add(event.get('type'))
    return points


@mcp.tool()
def lease_acquire(force: bool = False, reason: str | None = None) -> dict:
    """Take the single-writer lease (LLM owns the game while it holds this).

    A valid lease held by another writer is NOT overwritten: pass force=True (and optionally a
    short reason) for an explicit, ledger-recorded takeover after the holder is known to be gone.
    Expired leases are re-acquirable without force.
    """
    path = _dir() / 'lease.json'
    try:
        existing = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        existing = None
    if isinstance(existing, dict) and existing.get('owner') == 'llm':
        try:
            expires = float(existing.get('expires_at') or 0)
        except (TypeError, ValueError):
            expires = 0.0
        other_writer_holds = expires > time.time() and existing.get('token') != _RUNTIME.lease_token
        if other_writer_holds and not force:
            return {'ok': False, 'error': 'lease_held',
                    'lease': {key: existing.get(key) for key in ('owner', 'expires_at')},
                    'hint': 'a valid lease is held by another writer; wait for expiry or call '
                            'lease_acquire(force=True, reason=...) explicitly (ledger-recorded)'}
    new_token = uuid.uuid4().hex
    _RUNTIME.lease_token = new_token
    lease = _lease_record(new_token)
    _atomic_write_json(path, lease)
    if force and isinstance(existing, dict) and existing.get('token') != new_token:
        _ledger({'action': 'lease_acquire', 'source': 'llm-takeover',
                 'detail': {'reason': (reason or '')[:200],
                            'previous_expires_at': existing.get('expires_at')}})
    return {'ok': True, 'lease': lease,
            'took_over': bool(force and isinstance(existing, dict))}


@mcp.tool()
def lease_release() -> dict:
    """Release the lease so a maintenance process may take over (no auto-play is started).

    Only the writer that currently holds the lease may release it: a stale owner cannot delete
    a newer writer's lease file.
    """
    path = _dir() / 'lease.json'
    try:
        existing = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        existing = None
    if isinstance(existing, dict) and existing.get('owner') == 'llm':
        if not _RUNTIME.lease_token or existing.get('token') != _RUNTIME.lease_token:
            return {'ok': False, 'error': 'lease_not_held',
                    'detail': 'the lease file belongs to another writer; it cannot be '
                              'released by this session'}
    _RUNTIME.lease_token = None
    try:
        path.unlink()
    except OSError:
        pass
    return {'ok': True}


# Evidence-chain files: the per-run linkage between engine segments, timeline epochs, restore
# receipts and recording clips.  A brand-new game must NOT inherit them (ISSUE-01: the WIN run's
# first recording segment pointed parent/restore_ref into the previous run because these files
# survived _rotate_run).  _rotate_run archives them per run and resets them; a resume/replay
# within one run never rotates, so its parent chain and restore_ref stay intact.
_RECORDING_SEGMENTS_FILE = 'recording_segments.jsonl'
_CHAIN_FILES = ('segments.jsonl', 'epochs.jsonl', 'restores.jsonl', 'restore.json',
                _RECORDING_SEGMENTS_FILE)
_RUN_EVIDENCE_FILES = ('actions.jsonl', 'results.log', 'events.jsonl', 'events_cursor.json',
                       'events_state.json', 'commands.txt', 'state.json', 'state_epoch.json',
                       'start_options.txt', 'start_options_applied.txt', 'start_config.json',
                       'overlay.jsonl', 'overlay_history.jsonl', 'overlay.jsonl.prev',
                       'overlay_history.1.jsonl', 'town_info.json', 'army_info.json',
                       'battle_actions.json', 'saves.json', 'unresolved.json',
                       'last_battle_round.json', 'battle_settlement.json', 'recording.json', 'recording.lock',
                       'action_index.json', 'run.json', 'epochs.jsonl', 'segments.jsonl',
                       'restore.json', 'restores.jsonl', 'lease.json', 'ui_tree.json',
                       'terminal.json', 'pause.json', 'prep_summary.json', 'cheat.txt',
                       _RECORDING_SEGMENTS_FILE)


def _archive_run(old_run: dict) -> dict | None:
    """R6: copy the previous run's raw evidence under <dir>/archive/<run_id>/ before rotating.

    session_start used to reset run.json / actions.jsonl / events in place, so the old raw
    evidence of an earlier game in the same state dir was lost.  This only copies (never moves)
    so the active directory is untouched for the caller that rotates it.
    """
    import shutil
    run_id = str((old_run or {}).get('run_id') or '')
    if not run_id or run_id == 'new':
        return None
    try:
        target = _dir() / 'archive' / run_id
        target.mkdir(parents=True, exist_ok=True)
        copied = []
        for name in _RUN_EVIDENCE_FILES:
            src = _dir() / name
            if not src.exists():
                continue
            try:
                shutil.copy2(src, target / name)
                copied.append(name)
            except OSError:
                continue
        entry = {'run_id': run_id, 'branch_id': (old_run or {}).get('branch_id'),
                 'epoch': (old_run or {}).get('epoch'), 'archived_at':
                 time.strftime('%Y-%m-%d %H:%M:%S'), 'files': copied}
        with (target.parent / 'index.jsonl').open('a', encoding='utf-8') as f:
            f.write(json.dumps(entry, ensure_ascii=False) + '\n')
        return entry
    except OSError:
        return None


def _next_chain_archive_dir(run_id: str) -> Path:
    """Unique `archive/<run_id>/chain-<n>/` dir (never reuses an earlier chain archive)."""
    base = _dir() / 'archive' / (run_id or 'unidentified')
    number = 1
    while (base / f'chain-{number}').exists():
        number += 1
    return base / f'chain-{number}'


def _archive_chain_files(old_run: dict) -> dict | None:
    """Archive the previous run's identity-chain files before a new game resets them (ISSUE-01).

    Copies (never moves) segments.jsonl / epochs.jsonl / restores.jsonl / restore.json /
    recording_segments.jsonl to `archive/<old_run>/chain-<n>/` with a per-file sha256 manifest and
    an `archive/index.jsonl` entry (`kind=chain_reset`).  Returns None when no chain file exists.
    The caller deletes the active copies only after this returns, so old evidence is never lost.
    """
    import shutil
    run_id = str((old_run or {}).get('run_id') or '') or 'unidentified'
    present = [name for name in _CHAIN_FILES if (_dir() / name).is_file()]
    if not present:
        return None
    try:
        target = _next_chain_archive_dir(run_id)
        target.mkdir(parents=True, exist_ok=False)
    except OSError:
        return None
    archived_at = time.strftime('%Y-%m-%d %H:%M:%S')
    manifest: dict = {'kind': 'chain_reset', 'reason': 'rotate:new_game',
                      'run_id': run_id, 'branch_id': (old_run or {}).get('branch_id'),
                      'epoch': (old_run or {}).get('epoch'), 'archived_at': archived_at,
                      'dir': str(target), 'files': []}
    for name in present:
        source = _dir() / name
        try:
            info = source.stat()
            shutil.copy2(source, target / name)
            manifest['files'].append({'name': name, 'bytes': info.st_size,
                                      'mtime_iso': time.strftime(
                                          '%Y-%m-%d %H:%M:%S',
                                          time.localtime(info.st_mtime)),
                                      'sha256': _file_sha256(source),
                                      'run_id': run_id})
        except OSError:
            continue
    if not manifest['files']:
        return None
    try:
        (target / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                              encoding='utf-8')
        index_entry = {'kind': 'chain_reset', 'run_id': run_id,
                       'branch_id': manifest.get('branch_id'), 'epoch': manifest.get('epoch'),
                       'archived_at': archived_at, 'dir': str(target),
                       'files': [entry['name'] for entry in manifest['files']]}
        with (target.parent.parent / 'index.jsonl').open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(index_entry, ensure_ascii=False) + '\n')
    except OSError:
        pass
    return manifest


def _chain_archive_summary(manifest: dict | None) -> dict | None:
    """Compact chain-reset record for run.json / session_start (no per-file duplication)."""
    if not manifest:
        return None
    return {'kind': manifest.get('kind'), 'reason': manifest.get('reason'),
            'dir': manifest.get('dir'), 'archived_at': manifest.get('archived_at'),
            'run_id': manifest.get('run_id'), 'branch_id': manifest.get('branch_id'),
            'epoch': manifest.get('epoch'),
            'files': [{'name': entry.get('name'), 'bytes': entry.get('bytes'),
                       'sha256': entry.get('sha256')}
                      for entry in manifest.get('files') or []]}


def _bump_epoch(source: str, detail: dict | None = None,
                parent: dict | None = None) -> dict:
    """R6: a load (or another timeline change) starts a new logical epoch + branch.

    Every record carries its parent (branch/epoch/watermark) so the identity chain can be walked
    from epochs.jsonl even after the active run.json moves on.
    """
    data = _run_identity()
    watermark = _ledger_watermark().get('actions_count')
    parent = dict(parent or {})
    parent.setdefault('parent_run_id', data.get('run_id'))
    parent.setdefault('parent_branch_id', data.get('branch_id'))
    parent.setdefault('parent_epoch', data.get('epoch'))
    parent.setdefault('parent_watermark', watermark)
    epoch = int(data.get('epoch') or 0) + 1
    started = time.time()
    data.update({'epoch': epoch, 'epoch_started_at': started,
                 'branch_id': f'{source}-{epoch}', 'epoch_source': source,
                 'epoch_updated_at': time.strftime('%Y-%m-%d %H:%M:%S')})
    data.update(parent)
    try:
        (_dir() / 'run.json').write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                         encoding='utf-8')
        record = {'epoch': epoch, 'source': source, 'at': time.strftime('%Y-%m-%d %H:%M:%S'),
                  'started_at': started, 'run_id': data.get('run_id'),
                  'branch_id': data.get('branch_id')}
        record.update(parent)
        if detail:
            record['detail'] = detail
        with (_dir() / 'epochs.jsonl').open('a', encoding='utf-8') as f:
            f.write(json.dumps(record, ensure_ascii=False) + '\n')
    except OSError:
        pass
    return data


def _reset_chain_files(archived: dict | None) -> dict:
    """Remove the active chain files, but NEVER delete data that was not archived.

    `archived` is the manifest returned by _archive_chain_files (None when there was nothing to
    archive or the copy failed).  When an archive exists the active copies are deleted; when the
    copy failed an existing file is renamed to `<name>.stale-<stamp>` so the new run still starts
    with a clean chain while the old evidence stays on disk for manual recovery.
    """
    removed: list[str] = []
    kept: list[str] = []
    stamp = time.strftime('%Y%m%d-%H%M%S')
    for name in _CHAIN_FILES:
        path = _dir() / name
        if not path.is_file():
            continue
        if archived is not None:
            try:
                path.unlink()
                removed.append(name)
            except OSError:
                kept.append(name)
        else:
            try:
                path.replace(path.with_name(f'{name}.stale-{stamp}'))
                kept.append(f'{name}.stale-{stamp}')
            except OSError:
                kept.append(name)
    return {'removed': removed, 'kept': kept}


def _rotate_run(archive: bool = True) -> dict:
    """New logical game: archive the old evidence, new run_id + reset request index/events.

    Internal helper (not an MCP tool): only session_start() rotates a run.  `archive=False` is
    used by session_start after it already captured a `archive/<run>/segment-<n>/` manifest
    BEFORE the launcher cleared the active files (N1 ordering); calling with the default keeps
    the legacy behaviour used by direct callers/tests.

    R8/ISSUE-01: the identity-chain files (segments.jsonl, epochs.jsonl, restores.jsonl,
    restore.json, recording_segments.jsonl) are per-run evidence, not append-only global history.
    They are archived under `archive/<old_run>/chain-<n>/` (copy + sha256 manifest, never lost)
    and then reset, so the new run's first recording segment has parent=None / restore_ref=None
    instead of pointing into a previous run.  A resume/replay within the same run never rotates,
    so its parent chain and restore_ref remain intact.
    """
    try:
        old = _run_identity()
    except Exception:  # noqa: BLE001 - a corrupt run.json must not block a new game
        old = {}
    if archive:
        _archive_run(old)
    chain_archive = _archive_chain_files(old)
    data = {'schema_version': 1, 'run_id': time.strftime('%Y%m%d-%H%M%S'),
            'branch_id': 'main', 'created_at': time.strftime('%Y-%m-%d %H:%M:%S'),
            'epoch': 0, 'epoch_started_at': time.time(), 'segments': 0}
    summary = _chain_archive_summary(chain_archive)
    try:
        # Do not delete the old overlay feed: recording_start rotates it per clip and the
        # archiver copied it already.  Reset only what the new run must not inherit.
        for name in ('actions.jsonl', 'events.jsonl', 'events_cursor.json', 'events_state.json',
                     'unresolved.json', 'saves.json', 'last_battle_round.json', 'battle_settlement.json',
                     'terminal.json', 'pause.json'):
            try:
                (_dir() / name).unlink()
            except OSError:
                pass
        # The chain files were copied by _archive_chain_files above (or by the pre-start segment
        # archive in the session_start path): remove the active copies so the new run starts with
        # a clean parent/restore chain.  Unarchived data is renamed, never deleted.
        chain_reset = _reset_chain_files(chain_archive)
        if summary:
            summary['reset'] = chain_reset
            data['chain_reset'] = summary
        _atomic_write_json(_action_index_path(), {})
        (_dir() / 'run.json').write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                         encoding='utf-8')
    except OSError:
        pass
    return data


# ---------------------------------------------------------------- H3 advanced start options
# The bridge reads <dir>/start_options.txt moments after --agent-start pushes the map into the
# local lobby, then applies difficulty / human player / starting town / hero / bonus / timers
# through the same lobby API the H3 "advanced options" screen uses.  Names (factions, heroes,
# difficulty levels) are resolved here against the mod config that ships with the client.
_CONFIG_DIR = ROOT / 'vendor' / 'vcmi-src' / 'build' / 'bin' / 'config'
_DIFFICULTY_NAMES = {'easy': 0, 'pawn': 0, 'normal': 1, 'knight': 1, 'hard': 2, 'rook': 2,
                     'expert': 3, 'queen': 3, 'impossible': 4, 'king': 4}
_PLAYER_COLORS = ['red', 'blue', 'tan', 'green', 'orange', 'purple', 'teal', 'pink']
_START_BONUSES = {'random': -1, 'artifact': 0, 'gold': 1, 'resource': 2}
_OPTION_KEYS = ('difficulty', 'player', 'town', 'hero', 'bonus', 'turn_time', 'battle_time', 'unit_time')


def _as_int(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text and (text.lstrip('-').isdigit()):
            return int(text)
    return None


def _load_json_relaxed(path) -> dict:
    """Parse a VCMI mod-config JSON file: it may contain // comments and trailing commas."""
    text = Path(path).read_text(encoding='utf-8-sig')
    text = re.sub(r'//[^\n]*', '', text)
    text = re.sub(r',(\s*[}\]])', r'\1', text)
    return json.loads(text)


def _config_choices(subdir: str, extra_files: tuple = ()) -> dict:
    """identifier -> numeric id, read from the client's mod config (heroes/factions JSON)."""
    out: dict = {}
    if not _CONFIG_DIR.exists():
        return out
    for path in sorted((_CONFIG_DIR / subdir).glob('*.json')) + [Path(p) for p in extra_files]:
        if not path.exists():
            continue
        try:
            data = _load_json_relaxed(path)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        # hero/faction files either map identifier->{index:...} or hold the entries directly
        candidates = list(data.items())
        for key, value in candidates:
            if isinstance(value, dict) and isinstance(value.get('index'), int):
                out.setdefault(str(key).lower(), int(value['index']))
    return out


def _faction_name_id(value):
    if value is None:
        return None
    direct = _as_int(value)
    if direct is not None:
        return direct
    name = str(value).strip().lower()
    if name == 'random':
        return -1
    table = _config_choices('factions')
    if name in table:
        return table[name]
    aliases = {'academy': 'tower', 'wizard': 'tower', 'dungeon': 'dungeon', 'castel': 'castle'}
    name = aliases.get(name, name)
    return table.get(name)


def _hero_name_id(value):
    if value is None:
        return None
    direct = _as_int(value)
    if direct is not None:
        return direct
    name = str(value).strip().lower()
    if name == 'random':
        return -1
    table = _config_choices('heroes')
    return table.get(name)


def _difficulty_id(value):
    if value is None:
        return None
    direct = _as_int(value)
    if direct is not None:
        return direct if 0 <= direct <= 4 else None
    return _DIFFICULTY_NAMES.get(str(value).strip().lower())


def _player_color_id(value):
    if value is None:
        return None
    direct = _as_int(value)
    if direct is not None:
        return direct if 0 <= direct <= 7 else None
    name = str(value).strip().lower()
    if name in _PLAYER_COLORS:
        return _PLAYER_COLORS.index(name)
    return None


def _bonus_id(value):
    if value is None:
        return None
    direct = _as_int(value)
    if direct is not None:
        return direct if -1 <= direct <= 2 else None
    return _START_BONUSES.get(str(value).strip().lower())


def _build_start_options(options: dict) -> tuple[dict, dict[str, str], list[str]]:
    """Resolve the user-facing advanced options into the numeric lines read by the bridge."""
    resolved: dict = {}
    lines: dict[str, str] = {}
    errors: list[str] = []
    resolvers = {
        'difficulty': ('difficulty', _difficulty_id),
        'player': ('player', _player_color_id),
        'town': ('town', _faction_name_id),
        'hero': ('hero', _hero_name_id),
        'bonus': ('bonus', _bonus_id),
        'turn_time': ('turn_time', _as_int),
        'battle_time': ('battle_time', _as_int),
        'unit_time': ('unit_time', _as_int),
    }
    source = {'difficulty': options.get('difficulty'), 'player': options.get('player_color'),
              'town': options.get('starting_town'), 'hero': options.get('starting_hero'),
              'bonus': options.get('starting_bonus'), 'turn_time': options.get('turn_time_seconds'),
              'battle_time': options.get('battle_time_seconds'), 'unit_time': options.get('unit_time_seconds')}
    for user_key, raw in source.items():
        if raw is None:
            continue
        line_key, resolver = resolvers[user_key]
        value = resolver(raw)
        if value is None:
            errors.append(f'{line_key}={raw!r} is not a valid value')
            continue
        if value < 0 and line_key in ('turn_time', 'battle_time', 'unit_time'):
            errors.append(f'{line_key} must be >= 0 seconds (0 = unlimited)')
            continue
        lines[line_key] = str(value)
        resolved[line_key] = value
    if 'turn_time' in lines and int(lines['turn_time']) == 0:
        # 0 explicitly means unlimited; the bridge maps -1/0 to "not limited"
        lines['turn_time'] = '0'
    return resolved, lines, errors


def _write_start_options(lines: dict[str, str]) -> Path:
    path = _dir() / 'start_options.txt'
    body = ''.join(f'{key}={lines[key]}\n' for key in _OPTION_KEYS if key in lines)
    path.write_text(body, encoding='utf-8')
    return path


def _clear_start_options() -> None:
    for name in ('start_options.txt', 'start_options_applied.txt'):
        try:
            (_dir() / name).unlink()
        except OSError:
            pass


def _read_start_option_results() -> list[str]:
    """Return the bridge's start_option lines (loaded / applied / effective) from results.log."""
    out: list[str] = []
    try:
        lines = (_dir() / 'results.log').read_text(encoding='utf-8', errors='replace').splitlines()
    except OSError:
        return out
    for line in lines[-200:]:
        text = line.strip()
        if 'start_option' in text:
            out.append(text)
    return out[-12:]


# ---------------------------------------------------------------- N1 restore / archive / W0
# A segment is one engine execution.  The session/restore transaction order is:
#   resolve target -> check sidecar+file identity -> archive the outgoing segment BEFORE the
#   launcher clears anything -> start -> prove the loaded target (day+fingerprint) -> only then
#   commit a new run/epoch/branch + restore receipt.  A failed proof never commits identity.
CLIENT_LOG_PATH = ROOT / 'var' / 'logs' / 'vcmi' / 'VCMI_Client_log.txt'
MAP_FILE_DIRS = [Path.home() / 'Documents' / 'My Games' / 'vcmi' / 'Maps',
                 Path.home() / 'Documents' / 'My Games' / 'vcmi' / 'maps',
                 ROOT / 'vendor' / 'vcmi-src' / 'build' / 'bin' / 'Maps']
_RESTORE_WAIT_SECONDS = 60.0
_RESTORE_POLL_SECONDS = 1.0

# Every active file that must be captured before a new engine segment may overwrite it.
_ARCHIVE_FILES = ('actions.jsonl', 'results.log', 'events.jsonl', 'events_cursor.json',
                  'events_state.json', 'commands.txt', 'state.json', 'state_epoch.json',
                  'start_options.txt', 'start_options_applied.txt', 'start_config.json',
                  'battle_only.json', 'battle_casualties.json',
                  'overlay.jsonl', 'overlay_history.jsonl', 'overlay.jsonl.prev',
                  'overlay_history.1.jsonl', 'saves.json', 'run.json', 'epochs.jsonl',
                  'recording.json', 'recording.lock', 'unresolved.json', 'action_index.json',
                  'last_battle_round.json', 'battle_settlement.json', 'battle_actions.json', 'town_info.json',
                  'army_info.json', 'ui_tree.json', 'segments.jsonl', 'lease.json',
                  'terminal.json', 'pause.json', 'prep_summary.json', 'restore.json', 'restores.jsonl',
                  'cheat.txt', _RECORDING_SEGMENTS_FILE)


def _file_sha256(path: Path) -> str | None:
    """Full-file sha256 (streamed so a large save cannot be read into memory); None on error."""
    digest = hashlib.sha256()
    try:
        with open(path, 'rb') as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b''):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _write_run_identity(data: dict) -> None:
    try:
        (_dir() / 'run.json').write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                         encoding='utf-8')
    except OSError:
        pass


def _next_segment_archive_dir(run_id: str) -> Path:
    base = _dir() / 'archive' / (run_id or 'unidentified')
    number = 1
    while (base / f'segment-{number}').exists():
        number += 1
    return base / f'segment-{number}'


def _archive_segment_before_start(reason: str) -> dict | None:
    """Copy the ACTIVE run's raw evidence to a unique `archive/<run>/segment-<n>/` dir.

    Must be called BEFORE VcmiAgent.start() (it truncates results.log/commands.txt and rewrites
    state_epoch.json) and before _write_start_options() overwrites start_options.txt, otherwise
    the archive would only contain the cleared files.  Never overwrites an older segment.
    """
    run = _run_identity()
    present = [name for name in _ARCHIVE_FILES if (_dir() / name).is_file()]
    if not present:
        return None
    try:
        target = _next_segment_archive_dir(str(run.get('run_id') or ''))
        target.mkdir(parents=True, exist_ok=False)
    except OSError:
        return None
    archived_at = time.strftime('%Y-%m-%d %H:%M:%S')
    manifest: dict = {'segment_id': f"{run.get('run_id')}/{target.name}",
                      'run_id': run.get('run_id'), 'branch_id': run.get('branch_id'),
                      'epoch': run.get('epoch'), 'archived_at': archived_at,
                      'reason': reason, 'captured_before_start': True, 'files': []}
    for name in present:
        source = _dir() / name
        try:
            info = source.stat()
            shutil.copy2(source, target / name)
            manifest['files'].append({
                'name': name, 'source': str(source), 'bytes': info.st_size,
                'mtime': info.st_mtime,
                'mtime_iso': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(info.st_mtime)),
                'sha256': _file_sha256(source), 'archived_at': archived_at,
                'reason': reason, 'run_id': run.get('run_id'),
                'branch_id': run.get('branch_id'), 'epoch': run.get('epoch')})
        except OSError:
            continue
    try:
        (target / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                              encoding='utf-8')
        index_entry = {'segment_id': manifest['segment_id'], 'run_id': run.get('run_id'),
                       'branch_id': run.get('branch_id'), 'epoch': run.get('epoch'),
                       'reason': reason, 'captured_before_start': True,
                       'archived_at': archived_at, 'dir': str(target),
                       'files': [entry['name'] for entry in manifest['files']]}
        with (target.parent.parent / 'index.jsonl').open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(index_entry, ensure_ascii=False) + '\n')
    except OSError:
        pass
    return manifest


def _archive_summary(archive: dict | None) -> dict | None:
    if not archive:
        return None
    return {'segment_id': archive.get('segment_id'), 'run_id': archive.get('run_id'),
            'branch_id': archive.get('branch_id'), 'epoch': archive.get('epoch'),
            'captured_before_start': archive.get('captured_before_start'),
            'files': [entry.get('name') for entry in archive.get('files') or []]}


def _ledger_watermark() -> dict:
    """Stable replay watermark: number of ledger lines + the last action id in this run."""
    count = 0
    last_action_id = None
    try:
        with open(_dir() / 'actions.jsonl', encoding='utf-8') as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                count += 1
                try:
                    entry = json.loads(text)
                except ValueError:
                    continue
                if isinstance(entry, dict) and entry.get('action_id'):
                    last_action_id = entry['action_id']
    except OSError:
        pass
    run = _run_identity()
    return {'actions_count': count, 'last_action_id': last_action_id,
            'run_id': run.get('run_id'), 'branch_id': run.get('branch_id'),
            'epoch': run.get('epoch')}


def _current_revision() -> int | None:
    """CURRENT.md front-matter revision for the active run/branch (None when absent)."""
    try:
        meta, _body = _parse_front_matter(_memory_path('game', 'current').read_text(
            encoding='utf-8'))
        value = _as_int(meta.get('revision'))
        return value
    except (OSError, ValueError, TypeError):
        return None


def _state_file_snapshot() -> dict:
    """Raw state.json fields BEFORE a start (the file is stale evidence, not a live read)."""
    try:
        data = json.loads((_dir() / 'state.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {'session_id': data.get('session_id'), 'ts_wall': data.get('ts_wall'),
            'day': (data.get('date') or {}).get('day'), 'in_game': data.get('in_game')}


def _resolve_save_target(target: str) -> dict | None:
    """'Saves/<subdir>/<name>' (or an absolute *.vsgm1 path) -> {slot, subdir, safe, path}."""
    text = (target or '').strip()
    if not text:
        return None
    if text.lower().endswith('.vsgm1'):
        without_suffix = text[:-len('.vsgm1')]
    else:
        without_suffix = text
    if text.startswith('Saves/'):
        parts = [part for part in without_suffix.split('/') if part][1:]
        if not parts:
            return None
        name = parts[-1]
        subdir = parts[0] if len(parts) > 1 else _RUNTIME.paths.save_subdir
        safe = _safe_save_name(name)
        if not safe or not re.fullmatch(r'[A-Za-z0-9_-]+', subdir):
            return None
        return {'slot': f'Saves/{subdir}/{safe}', 'subdir': subdir, 'name': safe,
                'safe': safe, 'path': _RUNTIME.paths.saves_dir / subdir / f'{safe}.vsgm1'}
    if text.lower().endswith('.vsgm1'):
        path = Path(text)
        safe = _safe_save_name(path.stem)
        if not safe:
            return None
        return {'slot': str(path), 'subdir': path.parent.name, 'name': safe,
                'safe': safe, 'path': path}
    return None


def _find_save_sidecar(safe: str, target_path: Path) -> dict | None:
    """Save metadata + the sidecar file it came from: current saves.json first, then archives."""
    current = _load_saves_meta().get(safe)
    if isinstance(current, dict):
        return {'meta': current, 'path': _saves_meta_path()}
    candidates: list[Path] = []
    try:
        for path in (_dir() / 'archive').rglob('saves.json'):
            if path.is_file():
                candidates.append(path)
    except OSError:
        candidates = []
    candidates.sort(key=lambda item: item.stat().st_mtime if item.exists() else 0.0, reverse=True)
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        meta = data.get(safe)
        if isinstance(meta, dict):
            return {'meta': meta, 'path': path}
    return None


def _engine_identity(agent, st: dict) -> dict:
    """Engine/build identity for restore receipts (load_game and session_start resume).

    The live agent instance normally carries the pinned contract, but the load_game path uses the
    lightweight `_agent()` helper whose instance may have no contract loaded: fall back to the
    owned session notes (client_sha256/contract_match) and, as a last read-only step, to
    contract_status().  Missing values are null with an explicit reason, never an exception.
    """
    session = getattr(agent, 'session', None)
    contract = dict(getattr(agent, 'contract', None) or {})
    session_file: dict = {}
    try:
        data = json.loads((_dir() / 'session.json').read_text(encoding='utf-8'))
        session_file = data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        session_file = {}
    exe_sha256 = contract.get('actual_sha256')
    session_match: bool | None = None
    for note in session_file.get('notes') or []:
        if not isinstance(note, str):
            continue
        # vcmi_agent writes ONE note string with several space-separated key=value tokens.
        for token in note.split():
            if '=' not in token:
                continue
            key, _sep, value = token.partition('=')
            key, value = key.strip(), value.strip()
            if key == 'client_sha256' and not exe_sha256:
                exe_sha256 = value
            elif key == 'contract_match':
                session_match = value == 'True'
    if not exe_sha256:
        status_fn = getattr(agent, 'contract_status', None)
        if callable(status_fn):
            try:
                fallback = status_fn() or {}
                exe_sha256 = fallback.get('actual_sha256') or exe_sha256
                if 'match' not in contract:
                    contract['match'] = fallback.get('match')
            except Exception:  # noqa: BLE001 - identity must never block a restore
                pass
    protocol = st.get('protocol')
    if protocol is None:
        try:
            protocol = json.loads((_dir() / 'state.json').read_text(
                encoding='utf-8')).get('protocol')
        except (OSError, ValueError):
            protocol = None
    client_pid = getattr(session, 'client_pid', None)
    if client_pid is None:
        client_pid = session_file.get('client_pid')
    session_id = getattr(session, 'session_id', None)
    if session_id is None:
        session_id = session_file.get('session_id')
    engine = {'session_id': session_id, 'client_pid': client_pid,
              'protocol': protocol, 'exe_sha256': exe_sha256,
              'exe_sha256_match': bool(contract.get('match')) if 'match' in contract
              else bool(session_match),
              'engine_started_at': getattr(session, 'created_at', None)}
    if session_id is None or client_pid is None:
        engine['reason'] = 'no owned client session observable'
    if exe_sha256 is None:
        engine['exe_sha256_reason'] = ('client exe hash not observable '
                                       '(contract and session note missing)')
    return engine


def _prove_restore_target(agent, st: dict, meta: dict) -> tuple[dict, dict | None]:
    """Wait for the post-load state and compare it to the TARGET sidecar (not 'it changed')."""
    expected_day = _as_int(meta.get('day'))
    target_fp = meta.get('fingerprint') if isinstance(meta.get('fingerprint'), dict) else None
    deadline = time.time() + _RESTORE_WAIT_SECONDS
    observed = st if isinstance(st, dict) else {}
    while time.time() < deadline:
        day = (observed.get('date') or {}).get('day')
        if observed.get('in_game') and (expected_day is None or day == expected_day):
            break
        time.sleep(_RESTORE_POLL_SECONDS)
        try:
            observed = agent.state(timeout=10)
        except Exception:
            observed = {}
    day = (observed.get('date') or {}).get('day')
    after_fp = _state_fingerprint(observed)
    problems: list[str] = []
    if not observed.get('in_game'):
        problems.append('state is not in_game after the restore')
    if expected_day is not None and day != expected_day:
        problems.append(f'observed day {day} != sidecar day {expected_day}')
    if target_fp is not None and after_fp != target_fp:
        different = sorted(key for key in set(target_fp) | set(after_fp or {})
                           if target_fp.get(key) != (after_fp or {}).get(key))
        problems.append(f'observed fingerprint != sidecar fingerprint (fields: {different})')
    precision = ('full_sha256' if meta.get('sha256')
                 else 'head_only' if meta.get('sha256_head') else 'unknown')
    if not meta:
        target_proof = 'sidecar_missing'
    elif target_fp is not None:
        target_proof = 'fingerprint_match' if not any(
            'fingerprint' in problem for problem in problems) else 'fingerprint_mismatch'
    else:
        target_proof = 'day_only'
    proof = {'target_proof': target_proof, 'expected_day': expected_day, 'observed_day': day,
             'expected_fingerprint': target_fp, 'observed_fingerprint': after_fp,
             'in_game': bool(observed.get('in_game')), 'identity_precision': precision,
             'problems': problems}
    conflict = None
    if problems:
        conflict = {'kind': 'restore_conflict', 'continuity': 'target_proof_failed',
                    'problems': problems, 'proof': proof}
    return proof, conflict


def _write_restore_receipt(receipt: dict) -> dict:
    path, history = _dir() / 'restore.json', _dir() / 'restores.jsonl'
    receipt = dict(receipt)
    receipt.setdefault('at', time.strftime('%Y-%m-%d %H:%M:%S'))
    try:
        _atomic_write_json(path, receipt)
        with history.open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(receipt, ensure_ascii=False) + '\n')
    except OSError:
        pass
    return receipt


def _next_segment_id() -> str:
    run = _run_identity()
    return f"{run.get('run_id')}/segment-{int(run.get('segments') or 0) + 1}"


def _record_segment(segment: dict) -> dict:
    """Append one engine-execution segment and point run.json at it."""
    segment = dict(segment)
    segment.setdefault('segment_id', _next_segment_id())
    segment.setdefault('recorded_at', time.strftime('%Y-%m-%d %H:%M:%S'))
    # Identity is stamped on every segment line too, so a mixed legacy file can still be audited
    # per run (5B/ISSUE-01: a new game resets segments.jsonl to the current run only).
    run = _run_identity()
    segment.setdefault('run_id', run.get('run_id'))
    segment.setdefault('branch_id', run.get('branch_id'))
    segment.setdefault('epoch', run.get('epoch'))
    try:
        with (_dir() / 'segments.jsonl').open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(segment, ensure_ascii=False) + '\n')
    except OSError:
        pass
    run['segments'] = int(run.get('segments') or 0) + 1
    run['current_segment'] = segment['segment_id']
    _write_run_identity(run)
    return segment


def _append_epoch_record(record: dict) -> None:
    try:
        with (_dir() / 'epochs.jsonl').open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + '\n')
    except OSError:
        pass


def _commit_restore_identity(meta: dict, proof: dict, sidecar: dict | None,
                             save_target: dict, actual_sha: str | None, engine: dict,
                             before_state: dict, stale_run: dict) -> dict:
    """B3/B4/B5: classify continuity from the sidecar/watermark and commit a new identity.

    Only called after _prove_restore_target() found no conflict, so the previous identity is
    replaced exactly once, after the loaded target has been proven.
    """
    current_wm = _ledger_watermark()
    target_run = meta.get('run_id')
    target_branch = meta.get('branch_id')
    target_epoch = _as_int(meta.get('epoch'))
    target_wm = _as_int(meta.get('actions_count'))
    current_count = int(current_wm.get('actions_count') or 0)
    rollback = False
    reason = None
    if sidecar is None or not target_run:
        continuity = 'unverified'
        reason = 'sidecar_missing' if sidecar is None else 'sidecar_without_run_identity'
    elif target_run != stale_run.get('run_id'):
        continuity = 'cross_run_adopted'
    elif target_wm is not None and target_wm < current_count:
        continuity = 'replay'
        rollback = True
    else:
        continuity = 'resumed'
    if continuity in ('unverified', 'cross_run_adopted'):
        data = {'schema_version': 1, 'run_id': time.strftime('%Y%m%d-%H%M%S'),
                'branch_id': 'main', 'created_at': time.strftime('%Y-%m-%d %H:%M:%S'),
                'epoch': 0, 'epoch_started_at': time.time(), 'segments': 0,
                'restore_slot': save_target['slot']}
        if continuity == 'cross_run_adopted':
            data.update({'parent_run_id': target_run, 'parent_branch_id': target_branch,
                         'parent_epoch': target_epoch, 'parent_watermark': target_wm,
                         'previous_active_run_id': stale_run.get('run_id')})
        else:
            data.update({'previous_active_run_id': stale_run.get('run_id'),
                         'restore_reason': reason})
        _write_run_identity(data)
        epoch_record = {'epoch': data.get('epoch'), 'source': f'restore-{continuity}',
                        'at': time.strftime('%Y-%m-%d %H:%M:%S'),
                        'started_at': data.get('epoch_started_at'),
                        'run_id': data.get('run_id'), 'branch_id': data.get('branch_id'),
                        'parent_run_id': data.get('parent_run_id'),
                        'parent_branch_id': data.get('parent_branch_id'),
                        'parent_epoch': data.get('parent_epoch'),
                        'parent_watermark': data.get('parent_watermark'),
                        'restore_slot': save_target['slot'], 'restore_reason': reason}
        parent_record = {key: data.get(key) for key in
                         ('parent_run_id', 'parent_branch_id', 'parent_epoch', 'parent_watermark')}
    else:
        epoch = int(stale_run.get('epoch') or 0) + 1
        branch_prefix = 'resume' if continuity == 'resumed' else 'replay'
        branch = f'{branch_prefix}-{epoch}'
        data = dict(stale_run)
        data.update({'epoch': epoch, 'epoch_started_at': time.time(), 'branch_id': branch,
                     'epoch_source': 'restore',
                     'epoch_updated_at': time.strftime('%Y-%m-%d %H:%M:%S'),
                     'parent_branch_id': stale_run.get('branch_id'),
                     'parent_epoch': stale_run.get('epoch'),
                     'parent_watermark': current_wm.get('actions_count'),
                     'parent_last_action_id': current_wm.get('last_action_id'),
                     'restore_slot': save_target['slot'], 'rollback': rollback})
        _write_run_identity(data)
        parent_record = {'parent_run_id': stale_run.get('run_id'),
                         'parent_branch_id': stale_run.get('branch_id'),
                         'parent_epoch': stale_run.get('epoch'),
                         'parent_watermark': current_wm.get('actions_count'),
                         'parent_last_action_id': current_wm.get('last_action_id')}
        epoch_record = {'epoch': epoch, 'source': 'restore',
                        'at': time.strftime('%Y-%m-%d %H:%M:%S'),
                        'started_at': data.get('epoch_started_at'),
                        'run_id': data.get('run_id'), 'branch_id': branch,
                        'parent_run_id': parent_record['parent_run_id'],
                        'parent_branch_id': parent_record['parent_branch_id'],
                        'parent_epoch': parent_record['parent_epoch'],
                        'parent_watermark': parent_record['parent_watermark'],
                        'restore_slot': save_target['slot'], 'rollback': rollback}
    _append_epoch_record(epoch_record)
    segment = _record_segment({
        'started_at': time.time(), 'client_pid': engine.get('client_pid'),
        'session_id': engine.get('session_id'), 'load_target': save_target['slot'],
        'parent': parent_record, 'actions_watermark_before': current_count,
        'memory_branch': data.get('branch_id'), 'kind': 'restore',
        'continuity': continuity, 'rollback': rollback})
    file_path = save_target['path']
    try:
        file_size = file_path.stat().st_size
    except OSError:
        file_size = None
    receipt = _write_restore_receipt({
        'kind': 'session_start_resume', 'slot': save_target['slot'],
        'file': str(file_path), 'file_bytes': file_size, 'file_sha256': actual_sha,
        'sidecar_path': str(sidecar['path']) if sidecar else None,
        'sidecar_sha256': _file_sha256(sidecar['path']) if sidecar else None,
        'target': {'run_id': target_run, 'branch_id': target_branch, 'epoch': target_epoch,
                   'actions_count': target_wm,
                   'last_action_id': meta.get('last_action_id'),
                   'current_revision': meta.get('current_revision'),
                   'day': meta.get('day'), 'fingerprint': meta.get('fingerprint'),
                   'map': (meta.get('start_config') or {}).get('map'),
                   'config_match': (meta.get('start_config') or {}).get('config_match')},
        'engine': engine, 'before_state': before_state, 'observed': proof,
        'committed': {'run_id': data.get('run_id'), 'branch_id': data.get('branch_id'),
                      'epoch': data.get('epoch')},
        'parent': parent_record, 'continuity': continuity, 'rollback': rollback,
        'target_proof': proof.get('target_proof'),
        'identity_precision': proof.get('identity_precision'),
        'reason': reason, 'segment_id': segment.get('segment_id')})
    return {'identity': data, 'receipt': receipt, 'segment': segment,
            'continuity': continuity, 'rollback': rollback}


# ---------------------------------------------------------------- W0 start-config identity
def _parse_effective_lines(lines: list[str]) -> dict:
    """Parse the bridge's 'OK start_options_effective k=v ...' line into a numeric dict."""
    effective: dict = {}
    for line in lines:
        if 'start_options_effective' not in line:
            continue
        for token in line.split():
            if '=' not in token:
                continue
            key, _sep, value = token.partition('=')
            key = key.strip()
            if key not in _OPTION_KEYS:
                continue
            number = _as_int(value)
            effective[key] = number if number is not None else value
    return effective


def _read_story_lines() -> list[str]:
    """Visible scenario/INFO lines from results.log near the start (no hidden content)."""
    out: list[str] = []
    try:
        lines = (_dir() / 'results.log').read_text(
            encoding='utf-8', errors='replace').splitlines()
    except OSError:
        return out
    for line in lines:
        text = line.strip()
        if 'start_option' in text:
            continue
        low = text.lower()
        if ' info ' not in f' {low} ':
            continue
        if any(word in low for word in ('scenario', 'map', 'story', 'hero', 'town')):
            out.append(text)
    return out[:20]


def _read_client_log_head() -> dict:
    """First VCMI build/mod lines from the client log (only recorded, nothing parsed)."""
    try:
        lines = CLIENT_LOG_PATH.read_text(
            encoding='utf-8', errors='replace').splitlines()[:400]
    except OSError:
        return {'path': str(CLIENT_LOG_PATH), 'found': False, 'lines': [],
                'reason': 'client log not readable'}
    picked: list[str] = []
    for line in lines:
        text = line.strip()
        low = text.lower()
        if not text:
            continue
        if 'vcmi' in low and ('version' in low or 'v0.' in low or 'client' in low):
            picked.append(text)
        elif 'loading mod' in low or 'mods loaded' in low or 'loaded mod' in low:
            picked.append(text)
    return {'path': str(CLIENT_LOG_PATH), 'found': True, 'lines': picked[:30]}


def _map_file_identity(map_name: str) -> dict:
    """Resolve Maps/<name> to a local .h3m and hash the whole file (never settings.lastMap)."""
    name = (map_name or '').strip()
    if name.startswith('Maps/'):
        name = name[len('Maps/'):]
    name = name.strip()
    if not name:
        return {'path': None, 'sha256': None, 'bytes': None, 'mtime': None,
                'reason': 'empty map name'}
    candidates: list[Path] = [directory / f'{name}.h3m' for directory in MAP_FILE_DIRS]
    try:
        mods = ROOT / 'vendor' / 'vcmi-src' / 'build' / 'bin' / 'Mods'
        candidates.extend(sorted(mods.glob(f'*/maps/{name}.h3m')))
    except OSError:
        pass
    for path in candidates:
        if not path.is_file():
            continue
        info = path.stat()
        return {'path': str(path), 'bytes': info.st_size, 'mtime': info.st_mtime,
                'mtime_iso': time.strftime('%Y-%m-%d %H:%M:%S',
                                           time.localtime(info.st_mtime)),
                'sha256': _file_sha256(path), 'source': 'local_map_file'}
    return {'path': None, 'sha256': None, 'bytes': None, 'mtime': None,
            'reason': 'no local .h3m file found for this map name (not using settings.lastMap)',
            'attempted': [str(path) for path in candidates[:8]]}


# W0 semantic equivalences between the requested option and the engine's effective line.
# The bridge applies client-side "random" ids (hero/town = -1) and the effective lobby line reports
# the engine-chosen value -2 (engine random/keep-default id).  That is the SAME request, not a
# mismatch; it is recorded as a semantic_equivalence note so config_match stays true.
_RANDOM_REQUEST_IDS = {'hero': (-1,), 'bonus': (-1,), 'town': (-1,)}
_RANDOM_EFFECTIVE_IDS = {'hero': (-2,), 'bonus': (-2,), 'town': (-2,)}
_TIME_EFFECTIVE_KEYS = {'turn_time': 'turn_time_ms', 'battle_time': 'battle_time_ms',
                        'unit_time': 'unit_time_ms'}


def _effective_value(effective: dict, effective_key: str):
    """Value of one effective option; the bridge logs timers as <key>_ms."""
    if effective_key in effective:
        return effective.get(effective_key)
    ms_key = _TIME_EFFECTIVE_KEYS.get(effective_key)
    if ms_key and ms_key in effective:
        try:
            return int(effective.get(ms_key)) // 1000
        except (TypeError, ValueError):
            return effective.get(ms_key)
    return None


def _compare_start_config(requested: dict, resolved: dict, effective: dict,
                          map_identity: dict) -> tuple[bool | None, list[str]]:
    """Compare explicit requested values with the bridge's effective line (W0 gate)."""
    notes: list[str] = []
    mismatches: list[str] = []
    compared = 0
    mapping = {'difficulty': 'difficulty', 'player_color': 'player', 'starting_town': 'town',
               'starting_hero': 'hero', 'starting_bonus': 'bonus',
               'turn_time_seconds': 'turn_time', 'battle_time_seconds': 'battle_time',
               'unit_time_seconds': 'unit_time'}
    for requested_key, effective_key in mapping.items():
        if requested.get(requested_key) is None:
            continue
        actual = _effective_value(effective, effective_key)
        if actual is None:
            notes.append(f'{effective_key}: not reported by the bridge (cannot confirm)')
            continue
        compared += 1
        expected = resolved.get(effective_key)
        if expected is None or actual == expected:
            continue
        # W0 semantic equivalence: requested random(-1) vs engine effective -2 (random id).
        if (expected in _RANDOM_REQUEST_IDS.get(effective_key, ())
                and actual in _RANDOM_EFFECTIVE_IDS.get(effective_key, ())):
            notes.append(f'{effective_key}: requested random({expected}) -> effective {actual} '
                         f'(engine random id) [semantic_equivalence]')
            continue
        mismatch = f'{effective_key}: requested {expected} but effective {actual}'
        mismatches.append(mismatch)
        notes.append(mismatch)
    if map_identity.get('path') is None:
        notes.append('map: local map file not found (identity unverified)')
    if compared == 0:
        return None, notes or ['no explicit option could be compared with the bridge effective line']
    return not mismatches, notes


def _collect_start_config(explicit: dict, resolved: dict, lines: dict, agent,
                          st: dict) -> dict:
    """D: write <state>/start_config.json with requested/resolved/effective/map identity."""
    applied = _read_start_option_results()
    effective = _parse_effective_lines(applied)
    map_identity = _map_file_identity(explicit.get('map_name') or '')
    requested = {key: value for key, value in explicit.items()
                 if key == 'map_name' or value is not None}
    config_match, notes = _compare_start_config(requested, resolved, effective, map_identity)
    config = {'requested': requested,
              'requested_recorded_at': time.strftime('%Y-%m-%d %H:%M:%S'),
              'resolved': resolved or None,
              'start_option_lines': applied or None,
              'effective': effective or None,
              'story_lines': _read_story_lines(),
              'client': _read_client_log_head(),
              'map': map_identity,
              'config_match': config_match, 'match_notes': notes,
              'engine': _engine_identity(agent, st)}
    try:
        _atomic_write_json(_dir() / 'start_config.json', config)
    except OSError:
        pass
    return config


@mcp.tool()
@_serialized_mutation('session_start')
def session_start(map_name: str = 'Maps/Arrogance',
                  difficulty: str | int | None = None,
                  player_color: str | int | None = None,
                  starting_town: str | int | None = None,
                  starting_hero: str | int | None = None,
                  starting_bonus: str | int | None = None,
                  turn_time_seconds: int | None = None,
                  battle_time_seconds: int | None = None,
                  unit_time_seconds: int | None = None,
                  display_index: int | None = None,
                  battle_only: dict | None = None) -> dict:
    """Start the owned VCMI client (explicit business action; tool discovery never does this).

    map_name: a scenario ("Maps/Arrogance", bare names get the Maps/ prefix) or a saved slot
    ("Saves/agent/day3" / a *.vsgm1 path), in which case the client resumes that save.

    Optional H3 "advanced options" for a NEW scenario (ignored when resuming a save):
      difficulty: 0..4 or easy/pawn, normal/knight, hard/rook, expert/queen, impossible/king
      player_color: which slot is the human player (red/blue/tan/green/orange/purple/teal/pink or 0..7)
      starting_town: faction of the starting town (castle/tower/rampart/..., numer id, or "random")
      starting_hero: hero identifier from config/heroes (e.g. "sylvia"), numeric id, or "random"
      starting_bonus: random | artifact | gold | resource
      turn_time_seconds / battle_time_seconds / unit_time_seconds: H3 turn timers (0 = unlimited)
    display_index: omit for off-screen placement. An explicit index selects an already active
      SDL display and disables the off-screen watchdog. VCMI settings are patched before launch
      and restored on session_stop. This option never enables a Windows display.
    battle_only: VCMI 纯战斗（Battle Only）测试模式。传入与大厅"纯战斗"页相同的
      BattleOnlyModeStartInfo JSON（selectedTerrain / selectedTown / slots 里每个英雄的
      selectedHero、selectedArmy(7 格，{"type":"core:gorgon","amount":10})、primSkillLevel、
      secSkillLevel、spells、spellBook、warMachines），客户端即时生成一次性地图并直接开战；
      战斗结束后服务端自动关闭（单场战斗专用）。传了该参数时 map_name 被强制为 "BattleOnly"，
      player_color 可选 red（默认，进攻）或 blue（防守），不改变 slots 顺序。
      普通开局选项 difficulty/starting_* 不适用。省略 selectedTown 表示
      FactionID::ANY（两个英雄在野外直接对战，无城镇攻城）。
    Only options the map allows are applied; the client logs what actually became effective.
    A NEW scenario also rotates the logical run: the outgoing run's identity-chain files
    (segments/epochs/restores/recording_segments) are archived under archive/<old_run>/chain-<n>/
    and reset, so this run's first recording segment starts with parent=None/restore_ref=None
    (RESUMING a save keeps the chain - the restore receipt is the parent evidence).
    """
    target = (map_name or '').strip()
    battle_side = None
    if battle_only is not None or target in ('BattleOnly', 'Maps/BattleOnly'):
        # VCMI battle-only test mode: the client generates a throw-away map from this JSON and
        # starts the single battle it describes (server shuts down when the battle is over).
        target = 'BattleOnly'
        try:
            validate_scenario(battle_only)
        except ValueError as exc:
            return {'ok': False, 'sent': False, 'status': 'rejected', 'error': str(exc)}
        battle_side = 0 if player_color is None else _player_color_id(player_color)
        if isinstance(player_color, bool) or battle_side not in (0, 1):
            return {'ok': False, 'sent': False, 'status': 'rejected',
                    'error': 'BattleOnly requires red (attacker) or blue (defender)'}
    elif target.startswith('Saves/') or target.lower().endswith('.vsgm1'):
        pass  # reopen an existing save
    elif not target.startswith('Maps/'):
        target = 'Maps/' + target
    resumed = target.startswith('Saves/') or target.lower().endswith('.vsgm1')
    explicit = {'map_name': target, 'difficulty': difficulty, 'player_color': player_color,
                'starting_town': starting_town, 'starting_hero': starting_hero,
                'starting_bonus': starting_bonus, 'turn_time_seconds': turn_time_seconds,
                'battle_time_seconds': battle_time_seconds,
                'unit_time_seconds': unit_time_seconds}
    if battle_only is not None:
        explicit['battle_only'] = battle_only
    save_target: dict | None = None
    save_meta: dict | None = None
    sidecar: dict | None = None
    actual_sha: str | None = None
    if resumed:
        # B1/B2: resolve the target BEFORE any side effect and check file-vs-sidecar identity.
        save_target = _resolve_save_target(target)
        if save_target is None:
            return {'ok': False, 'sent': False, 'status': 'rejected',
                    'error': 'invalid save target; expected Saves/<subdir>/<name>'}
        target_path = save_target['path']
        if not target_path.exists():
            return {'ok': False, 'sent': False, 'status': 'rejected',
                    'error': f'save file not found: {target_path}',
                    'slot': save_target['slot'], 'file': str(target_path)}
        actual_sha = _file_sha256(target_path)
        sidecar = _find_save_sidecar(save_target['safe'], target_path)
        save_meta = dict(sidecar['meta']) if sidecar else None
        if save_meta and save_meta.get('sha256') and actual_sha != save_meta.get('sha256'):
            return {'ok': False, 'sent': False, 'status': 'restore_conflict',
                    'continuity': 'file_hash_mismatch', 'slot': save_target['slot'],
                    'file': str(target_path), 'file_sha256': actual_sha,
                    'sidecar_sha256': save_meta.get('sha256'),
                    'error': 'save file sha256 does not match its sidecar; the client was NOT '
                             'started and no identity was committed'}
    # A: archive the outgoing segment BEFORE start() truncates evidence and before
    # _write_start_options() overwrites the old option file.
    before_state = _state_file_snapshot()
    outgoing_run = _run_identity()
    archive = _archive_segment_before_start(
        'session_start:resume' if resumed else 'session_start:new_game')
    _clear_start_options()
    resolved: dict = {}
    errors: list[str] = []
    option_lines: dict = {}
    if battle_only is not None:
        _atomic_write_json(_dir() / 'battle_only.json', battle_only)
        resolved = {'player': battle_side}
        _write_start_options({'player': str(battle_side)})
    elif not resumed:
        resolved, option_lines, errors = _build_start_options({
            'difficulty': difficulty, 'player_color': player_color,
            'starting_town': starting_town, 'starting_hero': starting_hero,
            'starting_bonus': starting_bonus, 'turn_time_seconds': turn_time_seconds,
            'battle_time_seconds': battle_time_seconds, 'unit_time_seconds': unit_time_seconds,
        })
        if errors:
            # W0: an invalid advanced option must never fall back to defaults silently: the
            # whole point of the option file is that the requested setup is the one that runs.
            return {'ok': False, 'sent': False,
                    'error': 'invalid start options; the client was not started',
                    'option_errors': errors, 'start_options': resolved or None,
                    'archive': _archive_summary(archive)}
        if option_lines:
            _write_start_options(option_lines)
    a = VcmiAgent(str(_dir()), target, log=False, display_index=display_index,
                  battle_only=battle_only)
    started = False
    try:
        started = a.start()
        if not started:
            return {'ok': False, 'error': 'client did not start',
                    'option_errors': errors or None, 'archive': _archive_summary(archive)}
        st = a.wait_in_game(240)
        if battle_side is not None and st.get('player') != battle_side:
            raise RuntimeError(f"BattleOnly expected player {battle_side}, got {st.get('player')}")
        contract = dict(a.contract or {})
        engine = _engine_identity(a, st)
        if resumed and save_target is not None:
            # B4: prove the restored state equals the TARGET (day + fingerprint), then commit.
            proof, conflict = _prove_restore_target(a, st, save_meta or {})
            if conflict is not None:
                try:
                    a.stop()
                except Exception:  # pragma: no cover - best effort ownership cleanup
                    pass
                receipt = _write_restore_receipt({
                    'kind': 'session_start_resume', 'slot': save_target['slot'],
                    'file': str(save_target['path']), 'file_sha256': actual_sha,
                    'sidecar_path': str(sidecar['path']) if sidecar else None,
                    'sidecar_sha256': _file_sha256(sidecar['path']) if sidecar else None,
                    'target': {'run_id': (save_meta or {}).get('run_id'),
                               'branch_id': (save_meta or {}).get('branch_id'),
                               'epoch': (save_meta or {}).get('epoch'),
                               'day': (save_meta or {}).get('day'),
                               'fingerprint': (save_meta or {}).get('fingerprint')},
                    'engine': engine, 'before_state': before_state, 'observed': proof,
                    'committed': None, 'continuity': 'target_proof_failed',
                    'target_proof': proof.get('target_proof'),
                    'identity_precision': proof.get('identity_precision'),
                    'client_stopped': True, 'problems': conflict['problems']})
                return {'ok': False, 'status': 'restore_conflict',
                        'continuity': 'target_proof_failed', 'restore': receipt,
                        'problems': conflict['problems'], 'client_stopped': True,
                        'error': 'restored state does not match the save sidecar; identity NOT '
                                 'committed and the owned client was stopped'}
            commit = _commit_restore_identity(save_meta or {}, proof, sidecar, save_target,
                                              actual_sha, engine, before_state, outgoing_run)
            run = commit['identity']
            return {'ok': True,
                    'session': a.session.session_id if a.session else None,
                    'client_pid': a.session.client_pid if a.session else None,
                    'day': (st.get('date') or {}).get('day'),
                    'run_id': run.get('run_id'), 'branch_id': run.get('branch_id'),
                    'epoch': run.get('epoch'), 'resumed': True,
                    'restore': commit['receipt'], 'segment': commit['segment'],
                    'archive': _archive_summary(archive),
                    'offscreen': a.window_is_offscreen(),
                    'contract': {
                        'exe_sha256_match': bool(contract.get('match')),
                        'protocol_ok': bool(contract.get('protocol_ok')),
                        'built_from_commit': contract.get('built_from_commit'),
                        'repo_head': contract.get('repo_head'),
                        'client_source_matches_head': contract.get('source_matches_head'),
                    }}
        # A3: a brand-new scenario rotates the run AFTER the pre-start archive; the rotation must
        # not archive a second time (archive=False).  E8/ISSUE-01: the rotation also archives and
        # resets the identity-chain files, so this run's first clip has parent=None/restore_ref=None.
        run = _rotate_run(archive=False)
        chain_reset = run.get('chain_reset')
        segment = _record_segment({
            'started_at': time.time(), 'client_pid': engine.get('client_pid'),
            'session_id': engine.get('session_id'), 'load_target': None, 'parent': None,
            'actions_watermark_before': _ledger_watermark().get('actions_count'),
            'memory_branch': run.get('branch_id'), 'kind': 'new_game'})
        config = _collect_start_config(explicit, resolved, option_lines, a, st)
        applied = config.get('start_option_lines') or []
        run = _run_identity()
        return {'ok': True, 'session': a.session.session_id if a.session else None,
                'client_pid': a.session.client_pid if a.session else None,
                'day': (st.get('date') or {}).get('day'),
                'run_id': run.get('run_id'), 'branch_id': run.get('branch_id'),
                'epoch': run.get('epoch'), 'resumed': False,
                **({'battle_side': st['player']} if battle_side is not None else {}),
                'offscreen': a.window_is_offscreen(),
                'start_options': resolved or None,
                'start_options_applied': applied or None,
                'option_errors': errors or None,
                'config': config, 'segment': segment,
                'archive': _archive_summary(archive),
                'chain_reset': chain_reset,
                'contract': {
                    'exe_sha256_match': bool(contract.get('match')),
                    'protocol_ok': bool(contract.get('protocol_ok')),
                    'built_from_commit': contract.get('built_from_commit'),
                    'repo_head': contract.get('repo_head'),
                    'client_source_matches_head': contract.get('source_matches_head'),
                }}
    except Exception as exc:
        failure = {'ok': False, 'error': f'{type(exc).__name__}: {exc}',
                   'option_errors': errors or None, 'archive': _archive_summary(archive)}
        # A successful spawn may still fail during observation or identity setup.
        # Only this call's newly launched client belongs to this cleanup path.
        if started:
            try:
                failure['cleanup'] = a.stop()
                failure['client_stopped'] = bool(failure['cleanup'].get('killed'))
            except Exception as cleanup_error:
                failure['cleanup_error'] = str(cleanup_error)
        return failure


@mcp.tool()
@_serialized_mutation('session_stop')
def session_stop() -> dict:
    """Stop only the client owned by this session and report leftovers."""
    return {'ok': True, 'result': _agent().stop()}


def _state_or_error() -> tuple[dict | None, str | None]:
    """Read the current state; return (state, None) or (None, error) instead of raising.

    Read-only tools must answer even when no game is running (the MCP client then gets a
    structured error instead of a protocol-level tool failure).
    """
    try:
        return _agent().state(timeout=10), None
    except Exception as exc:                 # no session / stale / bridge gone
        return None, f'{type(exc).__name__}: {exc}'


def _terminal_path() -> Path:
    return _dir() / 'terminal.json'


def _read_terminal() -> dict | None:
    try:
        data = json.loads(_terminal_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _pause_path() -> Path:
    return _dir() / 'pause.json'


def _read_pause() -> dict | None:
    try:
        data = json.loads(_pause_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


@mcp.tool()
def game_status() -> dict:
    a = _agent()
    st, error = _state_or_error()
    terminal = _read_terminal()
    pause = _read_pause()
    if error:
        # A resigned/finished run has no live session; still return the recorded terminal state
        # so the caller can report the ending instead of misreading it as "no session".
        return {'ok': False, 'error': error, 'terminal': terminal, 'pause': pause,
                'session': a.session.session_id if a.session else None}
    contract = a.contract or a.contract_status()
    return {'ok': True, 'day': (st.get('date') or {}).get('day'), 'status': st.get('status'),
            'session': a.session.session_id if a.session else None,
            'offscreen': a.window_is_offscreen(), 'rect': a._window_rect(),
            'terminal': terminal, 'pause': pause,
            'contract': {'match': contract.get('match'),
                         'client_sha256': contract.get('actual_sha256'),
                         'pinned_at': contract.get('built_from_commit'),
                         'protocol': st.get('protocol')}}


@mcp.tool()
@_serialized_mutation('game_resign')
def game_resign(reason: str) -> dict:
    """Terminate the game as a deliberate **surrender** and report the terminal state.

    The model may choose surrender when its own judgment says the loss/disadvantage is too
    large and the remaining turns are likely garbage time (for example after losing most of the
    army, several towns, or the last practical recovery route).  It is a deliberate
    ``status=resigned`` ending, not a WIN and not the engine's LOSER result.  This is separate
    from ``game_pause`` (still playable, but time budget too long) and ``game_blocked``
    (engine/MCP/recorder failure).  The action is recorded in ``terminal.json`` and as a
    ``terminal`` line in overlay.jsonl; the active recording is finalized and the owned VCMI
    session is stopped.

    Returns the terminal record, the recording summary (when one was active) and the session
    stop result, so the caller can report a clean ending.
    """
    cleaned = (reason or '').strip()
    if len(cleaned) < 4:
        return {'ok': False, 'error': 'reason_too_short',
                'hint': 'state why the loss/disadvantage is too large (at least 4 characters)'}
    try:
        _require_lease()
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}
    st, state_error = _state_or_error()
    day = (st.get('date') or {}).get('day') if st else None
    identity = _evidence_identity()
    day = day if day is not None else identity.get('day')
    terminal = {
        'schema_version': 1,
        'status': 'resigned',
        'kind': 'surrender',
        'reason': cleaned,
        'day': day,
        'run_id': identity.get('run_id'),
        'branch_id': identity.get('branch_id'),
        'epoch': identity.get('epoch'),
        'session_id': identity.get('session_id'),
        'at': time.time(),
        'at_local': time.strftime('%Y-%m-%d %H:%M:%S'),
        'state_error': state_error,
    }
    _atomic_write_json(_terminal_path(), terminal)
    _overlay('terminal', f'终局：投降 — {cleaned}')
    _overlay('event', '游戏终止：主动投降（劣势过大/垃圾时间）')
    # Give the 1 Hz panel source a chance to show the terminal line in the last frames.
    time.sleep(1.2)
    recording = None
    try:
        if _RUNTIME.recorder.get('client') is not None or _RUNTIME.recorder.get('backend') == 'libobs':
            recording = recording_stop()
        else:
            record = _read_recording_state()
            if record:
                recording = recording_stop()
    except Exception as exc:  # noqa: BLE001
        recording = {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}
    session = None
    try:
        session = _agent().stop()
    except Exception as exc:  # noqa: BLE001
        session = {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}
    terminal['recording_dir'] = (recording or {}).get('dir')
    terminal['recording_ok'] = bool((recording or {}).get('ok'))
    terminal['session_stopped'] = bool(isinstance(session, dict) and session.get('ok', True))
    _atomic_write_json(_terminal_path(), terminal)
    return {'ok': True, 'status': 'resigned', 'terminal': terminal,
            'recording': recording, 'session': session,
            'report': f'终局：投降（day {day}）— {cleaned}'}


def _stop_active_recording() -> dict | None:
    """Best-effort finalize of the active recording; never raises to the caller."""
    try:
        if _RUNTIME.recorder.get('client') is not None or _RUNTIME.recorder.get('backend') == 'libobs':
            return recording_stop()
        record = _read_recording_state()
        if record:
            return recording_stop()
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}
    return None


@mcp.tool()
@_serialized_mutation('game_pause')
def game_pause(reason: str) -> dict:
    """Pause a still-playable run when the time budget is too long; the user decides next.

    This is **not** a terminal state and **not** a surrender.  Use it for ordinary losses,
    temporary disadvantage, a plan that can still recover and recruit, or when finishing would
    take too long.  The game is saved (best effort), the recording is finalized, and the VCMI
    session is deliberately left running so the user can say continue/stop.  If the save fails
    (for example in the middle of a battle), the session is still left running and the report
    says ``save_ok=false``.
    """
    cleaned = (reason or '').strip()
    if len(cleaned) < 4:
        return {'ok': False, 'error': 'reason_too_short',
                'hint': 'state why you want to pause/let the user decide'}
    try:
        _require_lease()
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}
    st, state_error = _state_or_error()
    day = (st.get('date') or {}).get('day') if st else None
    identity = _evidence_identity()
    day = day if day is not None else identity.get('day')
    slot = time.strftime('pause-%Y%m%d-%H%M%S')
    save = None
    try:
        save = save_game(slot)
    except Exception as exc:  # noqa: BLE001
        save = {'ok': False, 'status': 'unknown',
                'error': f'{type(exc).__name__}: {exc}'}
    save_ok = bool((save or {}).get('ok'))
    pause = {
        'schema_version': 1,
        'status': 'paused',
        'kind': 'pause',
        'reason': cleaned,
        'day': day,
        'run_id': identity.get('run_id'),
        'branch_id': identity.get('branch_id'),
        'epoch': identity.get('epoch'),
        'session_id': identity.get('session_id'),
        'at': time.time(),
        'at_local': time.strftime('%Y-%m-%d %H:%M:%S'),
        'state_error': state_error,
        'save_slot': slot,
        'save_ok': save_ok,
        'save': save,
    }
    _atomic_write_json(_pause_path(), pause)
    _overlay('pause', f'暂停：{cleaned}' + (f'（已存档 {slot}）' if save_ok else '（存档失败，会话保留）'))
    _overlay('event', '游戏暂停：等待用户决定继续/终止')
    time.sleep(1.0)
    recording = _stop_active_recording()
    pause['recording_dir'] = (recording or {}).get('dir')
    pause['recording_ok'] = bool((recording or {}).get('ok'))
    _atomic_write_json(_pause_path(), pause)
    return {'ok': True, 'status': 'paused', 'pause': pause,
            'save': save, 'save_ok': save_ok, 'recording': recording,
            'session': None,
            'hint': ('game_paused session_left_running; ask the user to continue or terminate'
                     if not save_ok else
                     f'game_paused save={slot}; ask the user to continue or terminate')}


@mcp.tool()
@_serialized_mutation('game_blocked')
def game_blocked(reason: str, recoverable: bool = True,
                 resume_slot: str | None = None) -> dict:
    """Report an objective game/MCP/recorder block and distinguish recoverable vs not.

    A **recoverable** block is an execution failure with a saved state / automatic recovery
    path (for example a recorder crash that the watchdog restarted, or a known save slot).
    An **unrecoverable** block has no save and no legal continuation.  This is not a voluntary
    surrender (``game_resign``) and not an ordinary ``game_pause``.  The recording is finalized
    and the session is stopped after writing ``terminal.json`` so the block cannot be mistaken
    for a normal playable turn.
    """
    cleaned = (reason or '').strip()
    if len(cleaned) < 4:
        return {'ok': False, 'error': 'reason_too_short',
                'hint': 'state the concrete engine/MCP/recorder failure'}
    try:
        _require_lease()
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}
    st, state_error = _state_or_error()
    day = (st.get('date') or {}).get('day') if st else None
    identity = _evidence_identity()
    day = day if day is not None else identity.get('day')
    blocking = 'recoverable' if recoverable else 'unrecoverable'
    terminal = {
        'schema_version': 1,
        'status': 'blocked',
        'kind': 'blocked',
        'blocking': blocking,
        'recoverable': bool(recoverable),
        'resume_slot': resume_slot,
        'reason': cleaned,
        'day': day,
        'run_id': identity.get('run_id'),
        'branch_id': identity.get('branch_id'),
        'epoch': identity.get('epoch'),
        'session_id': identity.get('session_id'),
        'at': time.time(),
        'at_local': time.strftime('%Y-%m-%d %H:%M:%S'),
        'state_error': state_error,
    }
    _atomic_write_json(_terminal_path(), terminal)
    _overlay('terminal', f'阻塞·{"可恢复" if recoverable else "不可恢复"}：{cleaned}'
             + (f'（存档 {resume_slot}）' if resume_slot else ''))
    _overlay('event', f'游戏阻塞：{blocking}')
    time.sleep(1.0)
    recording = _stop_active_recording()
    session = None
    try:
        session = _agent().stop()
    except Exception as exc:  # noqa: BLE001
        session = {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}
    terminal['recording_dir'] = (recording or {}).get('dir')
    terminal['recording_ok'] = bool((recording or {}).get('ok'))
    terminal['session_stopped'] = bool(isinstance(session, dict) and session.get('ok', True))
    _atomic_write_json(_terminal_path(), terminal)
    return {'ok': True, 'status': blocking, 'terminal': terminal,
            'recording': recording, 'session': session,
            'hint': ('recoverable: keep the save slot and start a new session from it'
                     if recoverable else 'unrecoverable: no save/continuation; report blocked')}


@mcp.tool()
def game_observe() -> dict:
    """Player-visible digest only; reading state never changes the game.

    `state.recent_info` carries the newest Info-window lines the bridge recorded in
    state.json ("info": week events, artifact/treasure messages, building visits, ...).  The
    normal UI shows those dialogs to the player, so they are player-visible observations, not
    hidden information; they are capped/deduped so the digest stays readable.
    """
    st, error = _state_or_error()
    if error:
        return {'ok': False, 'error': error}
    return {'ok': True, 'state': _digest(st), 'decisions': _decision_bundle(st)}


@mcp.tool()
def game_events() -> dict:
    """Pending decision points, persisted with monotonic ids.

    Returns the last 20 events from <dir>/events.jsonl plus everything unread since
    <dir>/events_cursor.json (the cursor is advanced by this call).  `decisions` keeps the old
    shape (list of {type: ...}) and includes the current stateless points (query_opened /
    battle_started / deployment / game_over) so a caller that polls it still sees pending
    decisions while unread stays empty.
    """
    st, error = _state_or_error()
    if error:
        return {'ok': False, 'error': error}
    transitions = _record_events(st)
    events = _read_events()
    cursor = _read_event_cursor()
    unread = [event for event in events if int(event.get('id') or 0) > cursor]
    if events:
        try:
            _write_event_cursor(int(events[-1].get('id') or cursor))
        except (TypeError, ValueError):
            pass
    decisions: list = []
    seen: set = set()
    for point in _current_decisions(st):
        if point.get('type') not in seen:
            decisions.append(point)
            seen.add(point.get('type'))
    for event in transitions:
        if event.get('type') not in seen:
            decisions.append(event)
            seen.add(event.get('type'))
    return {'ok': True, 'events': events[-20:], 'unread': unread,
            'decisions': decisions, 'cursor': cursor}


# T31/P-A recovery surface.  `pending_action` below only surfaces a *recent unresolved*
# mutation; after a context compaction the player may have lost track of the last *completed*
# request as well, and re-sending it would duplicate a build/recruit/move.  These helpers expose
# the tail of the append-only ledger (newest first) so the brief carries "last request + current
# state" without injecting the whole ledger.
def _ledger_age(entry: dict) -> float | None:
    import datetime
    try:
        stamp = datetime.datetime.strptime(str(entry.get('ts')), '%Y-%m-%dT%H:%M:%S')
    except (TypeError, ValueError):
        return None
    return max(0.0, time.time() - stamp.timestamp())


def _action_summary(entry: dict) -> dict:
    """One compact, JSON-safe recovery row for a ledger entry (never raises)."""
    item: dict = {'action': entry.get('action'),
                  'action_id': entry.get('action_id'),
                  'status': entry.get('status'),
                  'seq': entry.get('seq'),
                  'ts': entry.get('ts')}
    if entry.get('request_id'):
        item['request_id'] = entry['request_id']
    evidence = entry.get('evidence')
    if evidence:
        item['evidence'] = _truncate(str(evidence), _ACTION_EVIDENCE_MAX)
    args = entry.get('args')
    if args:
        try:
            text = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
        except (TypeError, ValueError):
            text = str(args)
        item['args'] = _truncate(text, _ACTION_ARGS_MAX)
    age = _ledger_age(entry)
    if age is not None:
        item['age_s'] = round(age, 1)
    return item


# Action-history caps: these belong to the ledger summaries, not to the observation digest, so
# they stay in this module (B0.3 moved only the pure projection helpers out).
_ACTION_TAIL_MAX = 5
_ACTION_EVIDENCE_MAX = 200
_ACTION_ARGS_MAX = 200


def _recent_actions(limit: int = _ACTION_TAIL_MAX) -> list:
    """Newest-first summaries of the last real actions in this run (game_note skipped)."""
    try:
        lines = (_dir() / 'actions.jsonl').read_text(encoding='utf-8').splitlines()
    except OSError:
        return []
    items: list = []
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get('action') == 'game_note':
            continue
        items.append(_action_summary(entry))
        if len(items) >= limit:
            break
    return items


@mcp.tool()
def game_brief(hero: int | None = None, radius: int | None = None, limit: int = 16,
               kinds: str | None = None) -> dict:
    """Compact digest for routine turns (much fewer tokens than game_observe).

    Optional W4 filters:
      hero:   hero index used as the distance origin (default 0)
      radius: only objects whose map distance from that hero is <= radius (0..64)
      limit:  max objects (1..64)
      kinds:  comma list matched against an object's kind or type ("monster,hero,town", ...)
    Positions keep all three coordinates (x,y,z). Visible enemy heroes/towns are listed in
    `enemies`; `observed` carries the state timestamp/age so the caller knows how fresh the
    observation is. This tool only reads state.json - it never sends a bridge command.

    Recovery surface (after a context compaction, read this before sending anything):
      recent_info:    newest player-visible Info-window lines (week events, treasure/artifact
                      messages, building visits ...), capped at 8, consecutive repeats collapsed
      making_turn:    state.json making_turn flag (None when the bridge omits it)
      last_action:    newest ledger entry summary (action/action_id/request_id/status/seq/ts/
                      evidence/args, age_s) - completed actions included, game_note excluded
      recent_actions: up to 5 such summaries, newest first (last_action == recent_actions[0])
      pending_action: unchanged narrow view - only a *recent* submitted/unknown mutation
    Do not re-send an action that already appears here with status completed/submitted; retry
    only with its original request_id, and use a new request_id for new work.

    Hero-screen observations (T33/P-B; every listed fact is visible in the normal hero window):
      mana_max / spellbook / luck / morale / specialty (scalars)
      skills:        [{'id','level','name'}] secondary skills
      spells:        known spells [{'id','name','cost','can_cast','adventure'}] (T35 cost/
                     usability; spell_count carries the true total)
      artifacts:     worn+backpack artifact names (artifact_count carries the true total)
    When a battle is active, battle_round and hero_mana are included as well.
    Battle spells are cast with battle_cast_spell (the battle_actions tool lists the legal ones);
    adventure spells with cast_spell.
    """
    if hero is not None and (isinstance(hero, bool) or not isinstance(hero, int)
                             or not 0 <= hero <= 15):
        return {'ok': False, 'error': 'hero must be an integer in 0..15'}
    if radius is not None and (isinstance(radius, bool) or not isinstance(radius, int)
                               or not 0 <= radius <= 64):
        return {'ok': False, 'error': 'radius must be an integer in 0..64'}
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 64:
        return {'ok': False, 'error': 'limit must be an integer in 1..64'}
    kind_filter: set = set()
    if kinds is not None:
        if not isinstance(kinds, str) or not kinds.strip():
            return {'ok': False, 'error': 'kinds must be a comma-separated string'}
        kind_filter = {part.strip().lower() for part in kinds.split(',') if part.strip()}
        if not kind_filter:
            return {'ok': False, 'error': 'kinds must not be empty'}
    st, error = _state_or_error()
    if error:
        return {'ok': False, 'error': error}
    s = _digest(st)
    res = s.get('resources') or {}
    heroes = s.get('heroes') or []
    origin_index = hero if hero is not None else 0
    origin = next((h for h in heroes if h.get('i') == origin_index), heroes[0] if heroes else {})
    origin_pos = list(origin.get('pos') or [0, 0, 0])
    player = st.get('player')
    out = {
        'ok': True,
        'day': s.get('day'),
        'status': s.get('status'),
        'gold': res.get('gold'),
        'wood': res.get('wood'),
        'ore': res.get('ore'),
        'observed': {'ts_wall': st.get('ts_wall'), 'age_s': None},
        'heroes': [_hero_brief(h) for h in heroes],
        'towns': [_town_brief(t) for t in s.get('towns') or []],
        'battle': s.get('battle_active'),
        'decisions': [d.get('type') for d in _decision_bundle(st)],
        'players': player,
        'making_turn': st.get('making_turn'),
        'recent_info': s.get('recent_info') or [],
        'enemies': [],
        'objects': [],
    }
    battle_detail = s.get('battle') or {}
    if s.get('battle_active'):
        # T33/P-B: round counter + our hero's battle mana (UI-visible in the battle screen).
        out['battle_round'] = battle_detail.get('round')
        out['hero_mana'] = battle_detail.get('hero_mana')
    try:
        ts = float(st.get('ts_wall') or 0)
        if ts > 0:
            out['observed']['age_s'] = round(max(0.0, time.time() - ts / 1000.0), 1)
    except (TypeError, ValueError):
        pass
    heroes_pos_list = [list(h.get('pos') or [0, 0, 0])[:3] for h in heroes]
    for o in s.get('objects') or []:
        v = list(o.get('pos') or o.get('visitable') or [0, 0, 0])
        while len(v) < 3:
            v.append(0)
        kind = o.get('kind')
        otype = o.get('type')
        dist = abs(int(v[0]) - int(origin_pos[0])) + abs(int(v[1]) - int(origin_pos[1]))
        if (kind in ('hero', 'town') and player is not None
                and o.get('owner') is not None and o.get('owner') != player):
            enemy = {'kind': kind, 'name': o.get('name'),
                     'owner': o.get('owner'), 'pos': v[:3], 'dist': dist}
            # T40/C11: enemies are moved-to, not merely located.  Pass the engine's canonical
            # interaction tile through when the client provides it, so callers do not have to
            # move onto the anchor `pos` (which may be non-visitable and fails with no_path).
            if isinstance(o.get('tile'), list) and o.get('tile'):
                enemy['tile'] = list(o['tile'])[:3]
            out['enemies'].append(enemy)
        if kind_filter and kind not in kind_filter and otype not in kind_filter:
            continue
        if radius is not None and dist > radius:
            continue
        entry = {'id': o['id'], 'kind': kind, 'type': otype, 'name': o.get('name'),
                 'pos': v[:3], 'dist': dist,
                 'dz': int(v[2]) - int(origin_pos[2])}
        # T40/C11: canonical interaction tile (compact), when the client provides it.
        if isinstance(o.get('tile'), list) and o.get('tile'):
            entry['tile'] = list(o['tile'])[:3]
        if o.get('owner') is not None:
            entry['owner'] = o['owner']
        if o.get('hover'):
            entry['hover'] = o['hover']
        out['objects'].append(entry)
    out['enemies'].sort(key=lambda e: e['dist'])
    out['enemies'] = out['enemies'][:8]
    out['objects'].sort(key=lambda e: e['dist'])
    out['object_count'] = len(out['objects'])
    out['objects'] = out['objects'][:limit]
    if (st.get('query') or {}):
        out['query'] = st['query']
    # Session identity + memory index: the player can resume after context compaction by
    # reading CURRENT.md; the brief only advertises revision/size, never injects the full text.
    out['identity'] = _run_identity()
    out['memory'] = _memory_index()
    # pending_action: only surface a *recent* unresolved mutation; old submitted entries from
    # previous actions (e.g. a deployment step that was resolved by battle_start) are noise.
    try:
        import datetime
        lines = (_dir() / 'actions.jsonl').read_text(encoding='utf-8').splitlines()
        for line in reversed(lines):
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get('action') == 'game_note':
                continue
            age = None
            try:
                stamp = datetime.datetime.strptime(str(entry.get('ts')), '%Y-%m-%dT%H:%M:%S')
                age = time.time() - stamp.timestamp()
            except (TypeError, ValueError):
                age = None
            if (entry.get('status') in ('submitted', 'unknown')
                    and age is not None and age <= 600):
                out['pending_action'] = {'action_id': entry.get('action_id'),
                                         'action': entry.get('action'),
                                         'status': entry.get('status'),
                                         'age_s': round(age, 1),
                                         'evidence': entry.get('evidence')}
            break
    except (OSError, ValueError, IndexError):
        pass
    # Broader recovery tail (completed actions included).  pending_action above stays the narrow
    # unresolved-only signal; this lets the player reconstruct "last request / current state" and
    # prove that a re-send would be a duplicate.
    tail = _recent_actions()
    out['recent_actions'] = tail
    out['last_action'] = tail[0] if tail else None
    return out



# ------------------------------------------------------------------ session / memory
# Two memory tiers (see doc/SESSION_MEMORY_PLAN_20261024.md):
#   player     -> doc/player/PLAYER.md               (how to play, read/write discipline)
#   long_term  -> doc/player/long_term/<topic>.md    (transferable experience, keyed by topic)
#   game       -> doc/player/games/<run>/branches/<branch>/CURRENT.md (this run's working notes)
# The program only validates/stores/indexes; the player writes the content and sources.
# AUTO_HEROS3_MEMORY_ROOT is a test-isolation override (formal runs do not set it); it must be
# resolved before _ensure_memory_defaults() runs at the bottom of this import.
SAFE_KEY = re.compile(r'^[a-z0-9][a-z0-9_\-]{0,47}$')


def _run_identity() -> dict:
    """run_id / branch_id / epoch: one logical game (not one process).  Created lazily, persisted.

    R6: epoch increments on a load (or another timeline break) and the branch name follows it, so
    memory written before a load is not silently reused as if it described the loaded timeline.
    """
    path = _dir() / 'run.json'
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(data, dict) and data.get('run_id'):
            if not isinstance(data.get('epoch'), int):
                data['epoch'] = 0
            if not isinstance(data.get('epoch_started_at'), (int, float)):
                data['epoch_started_at'] = time.time()
            return data
    except (OSError, ValueError):
        pass
    data = {'schema_version': 1, 'run_id': time.strftime('%Y%m%d-%H%M%S'),
            'branch_id': 'main', 'created_at': time.strftime('%Y-%m-%d %H:%M:%S'),
            'epoch': 0, 'epoch_started_at': time.time()}
    try:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    except OSError:
        pass
    return data


def _memory_path(scope: str, key: str | None) -> Path:
    run = _run_identity()
    if scope == 'player':
        return _RUNTIME.paths.memory_root / 'PLAYER.md'
    if scope == 'long_term':
        name = key or 'index'
        if not SAFE_KEY.match(name):
            raise ValueError('invalid long_term key (use [a-z0-9_-])')
        return _RUNTIME.paths.memory_root / 'long_term' / f'{name}.md'
    if scope == 'game':
        base = _RUNTIME.paths.memory_root / 'games' / run['run_id'] / 'branches' / run['branch_id']
        if key in (None, '', 'current'):
            return base / 'CURRENT.md'
        if key.startswith('battle:'):
            name = key.split(':', 1)[1]
            if not SAFE_KEY.match(name):
                raise ValueError('invalid battle key (use [a-z0-9_-])')
            return base / 'battles' / f'{name}.md'
        raise ValueError('invalid game key (use current or battle:<name>)')
    raise ValueError('invalid scope (player|game|long_term)')


def _parse_front_matter(text: str) -> tuple[dict, str]:
    meta: dict = {}
    body = text
    if text.startswith('---\n'):
        end = text.find('\n---\n', 4)
        if end > 0:
            body = text[end + 5:]
            for line in text[4:end].splitlines():
                if ':' in line:
                    name, value = line.split(':', 1)
                    meta[name.strip()] = value.strip()
    return meta, body


def _render_doc(meta: dict, body: str) -> str:
    header = '\n'.join(f'{name}: {value}' for name, value in meta.items())
    return f'---\n{header}\n---\n\n{body.rstrip()}\n'


def _ensure_memory_defaults() -> None:
    """Create missing PLAYER.md / long_term INDEX.md from the versioned templates.

    The real notes live in the git-ignored doc/player tree; the templates are committed under
    platform/memory_templates/ so a fresh checkout still gets the read/write discipline text.
    """
    templates = ROOT / 'platform' / 'memory_templates'
    pairs = [(templates / 'PLAYER.md', _RUNTIME.paths.memory_root / 'PLAYER.md'),
             (templates / 'long_term_INDEX.md', _RUNTIME.paths.memory_root / 'long_term' / 'INDEX.md')]
    for source, target in pairs:
        if target.exists() or not source.exists():
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        except OSError:
            pass


_ensure_memory_defaults()


def _memory_index() -> dict:
    """Lightweight index for game_brief: CURRENT revision + long-term topics."""
    run = _run_identity()
    index: dict = {'run_id': run['run_id'], 'branch_id': run['branch_id']}
    try:
        current = _memory_path('game', 'current')
        if current.exists():
            meta, _ = _parse_front_matter(current.read_text(encoding='utf-8'))
            index['current'] = {'revision': meta.get('revision'),
                                'updated_at': meta.get('updated_at'),
                                'observed_day': meta.get('observed_day')}
    except (OSError, ValueError):
        pass
    topics = []
    try:
        for path in sorted((_RUNTIME.paths.memory_root / 'long_term').glob('*.md')):
            if path.stem != 'INDEX':
                topics.append(path.stem)
    except OSError:
        pass
    index['long_term_topics'] = topics
    return index


@mcp.tool()
def memory_read(scope: str, key: str | None = None) -> dict:
    """Read one memory document with revision metadata.

    scope: player (PLAYER.md) | game (CURRENT.md or battle:<name>) | long_term (<topic>).
    Returns body + revision; a missing document is reported as exists=false, not an error.
    """
    try:
        path = _memory_path(scope, key)
    except ValueError as exc:
        return {'ok': False, 'error': str(exc)}
    rel = str(path.relative_to(ROOT))
    if not path.exists():
        return {'ok': True, 'exists': False, 'scope': scope, 'key': key, 'path': rel,
                'revision': 0, 'body': ''}
    text = path.read_text(encoding='utf-8')
    meta, body = _parse_front_matter(text)
    return {'ok': True, 'exists': True, 'scope': scope, 'key': key, 'path': rel,
            'revision': int(meta.get('revision') or 0),
            'updated_at': meta.get('updated_at'), 'observed_day': meta.get('observed_day'),
            'sources': meta.get('source_refs'), 'body': body,
            'bytes': len(text.encode('utf-8'))}


@mcp.tool()
def memory_write(scope: str, key: str | None, body: str,
                 expected_revision: int | None = None,
                 sources: list[str] | None = None,
                 observed_day: int | None = None) -> dict:
    """Write a memory document atomically (front-matter revision managed by the program).

    expected_revision returns revision_conflict instead of silently overwriting.  The previous
    version is kept as <file>.bak<timestamp>; the write is temp-file + atomic replace.
    """
    try:
        path = _memory_path(scope, key)
    except ValueError as exc:
        return {'ok': False, 'error': str(exc)}
    if not isinstance(body, str) or not body.strip():
        return {'ok': False, 'error': 'empty body'}
    if len(body) > 20000:
        return {'ok': False, 'error': 'body too large (max 20000 chars)'}
    run = _run_identity()
    lock_name = 'memory_' + hashlib.md5(str(path).encode('utf-8')).hexdigest()[:12]
    with _file_lock(lock_name):
        # check-and-replace is one transaction for cooperating processes; the atomic file
        # replace below only guarantees that readers never see a half-written document.
        path.parent.mkdir(parents=True, exist_ok=True)
        current = 0
        if path.exists():
            meta_old, _ = _parse_front_matter(path.read_text(encoding='utf-8'))
            current = int(meta_old.get('revision') or 0)
            if expected_revision is not None and int(expected_revision) != current:
                return {'ok': False, 'error': 'revision_conflict', 'revision': current,
                        'path': str(path.relative_to(ROOT))}
            try:
                shutil.copy2(path, path.with_suffix(
                    path.suffix + '.bak' + time.strftime('%Y%m%d-%H%M%S')))
            except OSError:
                pass
        elif expected_revision is not None and int(expected_revision) != 0:
            # A new document is revision 1: a caller that expected an existing revision is
            # looking at a different document than the one on disk.
            return {'ok': False, 'error': 'revision_conflict', 'revision': 0,
                    'path': str(path.relative_to(ROOT))}
        meta = {
            'schema_version': 1, 'scope': scope, 'run_id': run['run_id'],
            'branch_id': run['branch_id'], 'revision': current + 1,
            'updated_at': time.strftime('%Y-%m-%d %H:%M:%S'),
            'observed_day': observed_day if observed_day is not None else '',
            'source_refs': '[' + ', '.join(sources or []) + ']',
        }
        tmp = path.with_suffix(path.suffix + '.tmp')
        try:
            tmp.write_text(_render_doc(meta, body), encoding='utf-8')
            os.replace(tmp, path)
        except OSError as exc:
            return {'ok': False, 'error': f'write failed: {exc}'}
    _overlay('event', f'memory {scope}/{key or "current"} rev={current + 1}')
    return {'ok': True, 'path': str(path.relative_to(ROOT)), 'revision': current + 1,
            'bytes': path.stat().st_size}


# ---------------------------------------------------------------- action validation
# Args are typed/range-checked BEFORE any lease/state/bridge access.  Anything spliced into the
# bridge command line (which is space-delimited) must not contain whitespace or control chars,
# otherwise it could inject extra tokens/commands.
_CONTROL_CHARS = frozenset(chr(code) for code in list(range(32)) + [127])
_STR_ENUMS = {'src': ('town', 'hero'), 'dst': ('town', 'hero'),
              'mode': ('auto', 'melee', 'shot')}
_INT_ARGS = {
    'hero': (0, 15), 'town': (0, 15), 'id': (0, 999), 'level': (1, 7),
    'amount': (1, 9999), 'index': (0, 15), 'stack': (0, 999),
    'target': (0, 999), 'creature': (0, 9999), 'spell': (0, 9999),
    'mode': (0, 10), 'trade_mode': (0, 10), 'sell': (0, 6), 'buy': (0, 6),
    'src_index': (0, 15), 'dst_index': (0, 15), 'src_slot': (0, 6), 'dst_slot': (0, 6),
    'slot': (0, 6), 'slot_a': (0, 6), 'slot_b': (0, 6),
    'x': (0, 4095), 'y': (0, 4095), 'z': (0, 8),
}
_INT_OVERRIDES = {('battle_move', 'x'): (0, 32), ('battle_move', 'y'): (0, 32),
                  ('battle_cast_spell', 'x'): (0, 32), ('battle_cast_spell', 'y'): (0, 32)}
# Optional extra tokens appended to the bridge command line after the required arguments.
_OPTIONAL_ARGS = {'recruit': ('creature',), 'battle_attack': ('mode',),
                  'cast_spell': ('x', 'y', 'z'),
                  'battle_cast_spell': ('stack', 'x', 'y')}
_STR_ENUMS = {'src': ('town', 'hero'), 'dst': ('town', 'hero'),
              'owner': ('town', 'hero'),
              'mode': ('auto', 'melee', 'shot')}
_RESOURCE_NAMES = ('wood', 'mercury', 'ore', 'sulfur', 'crystal', 'gems', 'gold')
_SAFE_TOKEN = re.compile(r'^[A-Za-z0-9_.\-]{1,32}$')


def _clean_text(value: str) -> bool:
    return all(char not in _CONTROL_CHARS and not char.isspace() for char in value)


def _int_arg(action: str, name: str, value) -> tuple[int | None, str | None]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, f'argument {name!r} must be an integer, got {type(value).__name__}'
    if isinstance(value, float):
        if not value.is_integer():
            return None, f'argument {name!r} must be an integer, got {value!r}'
        value = int(value)
    low, high = _INT_OVERRIDES.get((action, name), _INT_ARGS.get(name, (0, 2 ** 31 - 1)))
    if not low <= value <= high:
        return None, f'argument {name!r} out of range [{low}, {high}]: {value}'
    return int(value), None


def _validate_action(action: str, args: dict) -> str | None:
    """Validate + normalise args in place.  Returns an error string or None."""
    if not isinstance(args, dict):
        return 'args must be a JSON object'
    _, names = ACTION_SPECS[action]
    optional = _OPTIONAL_ARGS.get(action, ())
    allowed = set(names) | set(optional)
    if len(args) > 16:
        return 'too many args (max 16)'
    missing = [name for name in names if name not in args]
    if missing:
        return f'missing args for {action}: {missing}'
    for name, value in args.items():
        if isinstance(value, str):
            if not _clean_text(value):
                return (f'argument {name!r} contains whitespace/control characters; '
                        f'the bridge command line is space-delimited')
            if len(value) > 64:
                return f'argument {name!r} is too long (max 64 chars)'
        elif isinstance(value, bool) or isinstance(value, (int, float)) or value is None:
            if isinstance(value, float) and not (float('-inf') < value < float('inf')):
                return f'argument {name!r} is not a finite number'
        else:
            return f'argument {name!r} has unsupported type {type(value).__name__}'
    unexpected = [name for name in args if name not in allowed]
    if unexpected:
        return f'unexpected args for {action}: {unexpected} (allowed: {sorted(allowed)})'
    # T35: spell target shapes.  A target is all-or-nothing and its kind is unambiguous.
    if action == 'cast_spell':
        present = [name for name in ('x', 'y', 'z') if name in args]
        if present and len(present) != 3:
            return ('cast_spell target needs all of x,y,z (or omit all three for a no-target '
                    'spell)')
    if action == 'battle_cast_spell':
        has_unit = 'stack' in args
        has_hex = 'x' in args or 'y' in args
        if has_unit and has_hex:
            return ('battle_cast_spell: give either stack (unit target) or x/y (hex target), '
                    'not both')
        if has_hex and not ('x' in args and 'y' in args):
            return 'battle_cast_spell: a hex target needs both x and y'
    ordered = list(names) + [name for name in optional if name in args]
    for name in ordered:
        value = args[name]
        if name in _STR_ENUMS:
            if value not in _STR_ENUMS[name]:
                return f"argument {name!r} must be one of {list(_STR_ENUMS[name])}"
            continue
        if action == 'answer' and name == 'value' and isinstance(value, str):
            if not _SAFE_TOKEN.match(value):
                return "argument 'value' must be a small integer or a safe token"
            continue
        parsed, error = _int_arg(action, name, value)
        if error:
            return error
        args[name] = parsed
    return None


def _bridge_line(action: str, args: dict) -> str:
    """Build the single-line bridge command: required args first, optional args last."""
    if action == 'battle_cast_spell':
        # battle_cast_spell <spellId> [unit <stackId> | hex <x> <y>]
        tokens = [str(args['spell'])]
        if 'stack' in args:
            tokens += ['unit', str(args['stack'])]
        elif 'x' in args:
            tokens += ['hex', str(args['x']), str(args['y'])]
        return 'battle_cast_spell ' + ' '.join(tokens)
    bridge_cmd, names = ACTION_SPECS[action]
    tokens = [str(args[name]) for name in names]
    tokens.extend(str(args[name]) for name in _OPTIONAL_ARGS.get(action, ()) if name in args)
    return bridge_cmd if not tokens else bridge_cmd + ' ' + ' '.join(tokens)


# ---------------------------------------------------------------- post-condition verifiers
# Diff-based (before/after), object-level: "the bridge said OK" is NOT evidence.  Every verifier
# returns one of completed / submitted / rejected / unknown.
_VERIFIED_ACTIONS = {'build', 'recruit', 'recruit_hero', 'move', 'move_hero', 'transfer',
                     'merge',
                     'end_turn', 'answer', 'battle_attack', 'battle_approach', 'battle_defend',
                     'battle_wait', 'battle_move', 'confirm_deployment',
                     'split', 'upgrade', 'market_trade',
                     'cast_spell', 'battle_cast_spell', 'buy_spellbook'}
_BATTLE_ACTIONS = {'battle_attack', 'battle_approach', 'battle_defend', 'battle_wait',
                   'battle_move', 'confirm_deployment'}


def _indexed(items, index):
    for item in items or []:
        if not isinstance(item, dict):
            continue
        try:
            if int(item.get('index', -10 ** 9)) == int(index):
                return item
        except (TypeError, ValueError):
            continue
    if isinstance(index, int) and 0 <= index < len(items or []):
        return items[index]
    return None


def _hero_entry(st: dict, index):
    return _indexed(st.get('heroes'), index)


def _town_entry(st: dict, index):
    return _indexed(st.get('towns'), index)


def _container(st: dict, kind: str, index):
    if kind == 'hero':
        return _hero_entry(st, index)
    if kind == 'town':
        return _town_entry(st, index)
    return None


def _army_entries(container) -> list:
    if not isinstance(container, dict):
        return []
    for key in ('army', 'garrison'):
        value = container.get(key)
        if isinstance(value, list):
            return [entry for entry in value if isinstance(entry, dict)]
    return []


def _army_slot(container, slot) -> dict | None:
    """One army slot entry (slot/creature/count) by slot number."""
    try:
        wanted = int(slot)
    except (TypeError, ValueError):
        return None
    for entry in _army_entries(container):
        try:
            if int(entry.get('slot', -1)) == wanted:
                return entry
        except (TypeError, ValueError):
            continue
    return None


def _count_total(entries) -> int:
    total = 0
    for entry in entries or []:
        try:
            total += int(entry.get('count') or 0)
        except (TypeError, ValueError):
            continue
    return total


def _creature_count(state: dict, town: dict | None, creature) -> int:
    """How many of one creature the town garrison + all visible hero armies hold."""
    try:
        wanted = int(creature)
    except (TypeError, ValueError):
        return 0
    containers = [town] + list((state or {}).get('heroes') or [])
    total = 0
    for container in containers:
        for entry in _army_entries(container):
            try:
                if int(entry.get('creature')) == wanted:
                    total += int(entry.get('count') or 0)
            except (TypeError, ValueError):
                continue
    return total


def _dwelling_available(town, level):
    if not isinstance(town, dict):
        return None
    for dwelling in town.get('dwellings') or []:
        if not isinstance(dwelling, dict):
            continue
        try:
            if int(dwelling.get('level')) != int(level):
                continue
        except (TypeError, ValueError):
            continue
        available = dwelling.get('available')
        if isinstance(available, bool) or not isinstance(available, (int, float)):
            return available
        return int(available)
    return None


def _battle_signature(battle: dict):
    """Active stack + per-stack (id, side, count, hex); None when no battle is active."""
    if not battle or not battle.get('active'):
        return None
    stacks = []
    for stack in battle.get('stacks') or []:
        if not isinstance(stack, dict):
            continue
        hex_pos = stack.get('hex')
        if isinstance(hex_pos, list):
            hex_pos = tuple(hex_pos)
        stacks.append((stack.get('id'), stack.get('side'), stack.get('count'), hex_pos))
    return (battle.get('active_stack'),
            tuple(sorted(stacks, key=lambda stack: str(stack))))


def _battle_stack(battle: dict, stack_id) -> dict | None:
    """Find one stack in a battle view by its unit id."""
    try:
        wanted = int(stack_id)
    except (TypeError, ValueError):
        return None
    for stack in (battle or {}).get('stacks') or []:
        if not isinstance(stack, dict):
            continue
        try:
            if int(stack.get('id', -1)) == wanted:
                return stack
        except (TypeError, ValueError):
            continue
    return None


def _state_fingerprint(st: dict):
    """Small identity fingerprint used to prove that load_game() changed the observed state."""
    if not st:
        return None
    return {
        'day': (st.get('date') or {}).get('day'),
        'gold': (st.get('resources') or {}).get('gold'),
        'heroes': sorted(str(hero.get('name')) for hero in st.get('heroes') or []
                         if isinstance(hero, dict)),
        'towns_built': [len(town.get('built') or []) for town in st.get('towns') or []
                        if isinstance(town, dict)],
        'in_game': bool(st.get('in_game')),
    }


def _state_ts(st: dict) -> float | None:
    """state.json ts_wall (milliseconds) as epoch seconds, or None when absent."""
    value = (st or {}).get('ts_wall')
    if isinstance(value, (int, float)):
        value = float(value)
        return value / 1000.0 if value > 10_000_000_000 else value
    return None


def _verify_end_turn(before: dict, after: dict) -> tuple[str, str]:
    date_before = before.get('date') or {}
    date_after = after.get('date') or {}
    keys = [key for key in ('month', 'week', 'day')
            if date_before.get(key) is not None and date_after.get(key) is not None]
    if keys:
        old = tuple(date_before.get(key) for key in keys)
        new = tuple(date_after.get(key) for key in keys)
        if new > old:
            return 'completed', f'date advanced {old}->{new}'
        if new != old:
            return 'submitted', f'date changed but not forward: {old}->{new}'
        return 'submitted', 'date unchanged (turn may still be settling)'
    day_before = date_before.get('day')
    day_after = date_after.get('day')
    if day_before is not None and day_after is not None and day_after > day_before:
        return 'completed', f'day {day_before}->{day_after}'
    return 'submitted', f'day {day_before}->{day_after}'


def _tile3(value) -> tuple:
    """Normalise a position/visitable list to a 3D tile tuple (missing z defaults to 0)."""
    items = list(value or [])
    while len(items) < 3:
        items.append(0)
    return tuple(items[:3])


def _town_position(state: dict, town_index: int):
    """Town interaction tile: `tile` (T40 canonical), else `visitable`, else pos."""
    towns = state.get('towns') or []
    if not isinstance(town_index, int) or town_index < 0 or town_index >= len(towns):
        return None
    town = towns[town_index]
    town_id = town.get('id')
    town_name = town.get('name')
    for obj in state.get('objects') or []:
        if not isinstance(obj, dict) or obj.get('kind') != 'town':
            continue
        if (town_id is not None and obj.get('id') == town_id) or \
                (town_id is None and town_name is not None and obj.get('name') == town_name):
            return _tile3(obj.get('tile') or obj.get('visitable') or obj.get('pos'))
    return None


def _hero_position(state: dict, hero_index: int):
    """Hero interaction tile: the tile the visit/path system uses.

    T40 adds the canonical names: `tile` is the interaction tile (== visitable) and `anchor` is
    the sprite anchor (== pos).  Old clients only send pos/visitable, so both are accepted.
    The hero's `pos` is the sprite anchor and can differ from the interaction tile by the hero
    visitable offset (live short game: hero anchor (34,33) with visitable (32,33), town visitable
    (32,33)).  Visiting/town comparisons therefore use the interaction tile on both sides.
    """
    heroes = state.get('heroes') or []
    if not isinstance(hero_index, int) or hero_index < 0 or hero_index >= len(heroes):
        return None
    hero = heroes[hero_index]
    return _tile3(hero.get('tile') or hero.get('visitable') or hero.get('pos'))


def _precondition_error(cmd: str, args: dict, before: dict) -> str | None:
    """Reject actions whose preconditions are visibly unmet, BEFORE sending anything.

    Prevents pointless bridge commands (and 6 s of verification) when the after-state could
    never show the effect, e.g. transfer town garrison -> hero while the hero is not in town.
    """
    if cmd == 'end_turn':
        battle = before.get('battle') or {}
        if battle.get('active'):
            active = battle.get('active_stack')
            phase = 'deployment phase' if active == -1 else f'active stack {active}'
            return (f'a battle is still active ({phase}): finish the battle before end_turn; '
                    f'use battle_round/battle_actions (nothing was sent)')
        return None
    if cmd == 'cast_spell':
        hero = _hero_entry(before, args.get('hero'))
        if hero is None:
            return f'hero {args.get("hero")} is not observable in the current state'
        spells = hero.get('spells')
        spell_id = int(args['spell'])
        if isinstance(spells, list):
            known = {int(sp.get('id')) for sp in spells
                     if isinstance(sp, dict) and sp.get('id') is not None}
            if known and spell_id not in known:
                return (f'spell {spell_id} is not in hero {args["hero"]}\'s spellbook '
                        f'(known: {sorted(known)})')
            for spell in spells:
                if not isinstance(spell, dict) or int(spell.get('id') or -1) != spell_id:
                    continue
                cost = spell.get('cost')
                mana = hero.get('mana')
                if isinstance(cost, int) and isinstance(mana, int) and mana < cost:
                    return (f'not enough mana for spell {spell_id}: costs {cost}, '
                            f'hero {args["hero"]} has {mana}')
        return None
    if cmd == 'battle_cast_spell':
        battle = before.get('battle') or {}
        if not battle.get('active'):
            return 'no active battle: battle_cast_spell only works inside a battle'
        if battle.get('active_stack') == -1:
            return 'deployment phase: call battle_start() before casting battle spells'
        if 'stack' in args and _battle_stack(battle, args['stack']) is None:
            return f'target stack {args["stack"]} is not visible in the battle state'
        return None
    if cmd == 'buy_spellbook':
        hero = _hero_entry(before, args.get('hero'))
        town = _town_entry(before, args.get('town'))
        if hero is None:
            return f'hero {args.get("hero")} is not observable in the current state'
        if town is None:
            return f'town {args.get("town")} is not observable in the current state'
        if hero.get('spellbook') is True:
            return f'hero {args.get("hero")} already has a spellbook'
        gold = (before.get('resources') or {}).get('gold')
        if isinstance(gold, (int, float)) and gold < 500:
            return f'not enough gold to buy a spellbook: need 500, have {gold}'
        built = town.get('built')
        if isinstance(built, list) and built and 0 not in {int(x) for x in built
                                                          if isinstance(x, (int, float))}:
            return (f'town {args.get("town")} has no Mage Guild I (building 0): '
                    f'buy a spellbook in a town with a mage guild')
        return None
    if cmd == 'recruit_hero':
        # 5D-4 root cause (live WIN run day1/day14, short game day1): the bridge answers OK for
        # recruit_hero because it only submits the async HireHero request, while the server's
        # HeroPoolProcessor::hireHero refuses a town hire when the town has a visiting hero
        # ("There is visiting hero - no place!") - resulting in OK + no gold spent + no new hero.
        # The state exposes both facts, so reject before sending instead of accepting a no-op.
        # (Older/partial fixtures without a town entry keep the legacy path: no precondition.)
        town = _town_entry(before, args.get('town'))
        if town is not None:
            available = town.get('available_heroes')
            if isinstance(available, list) and not available:
                return (f'town {args.get("town")} offers no hero to hire '
                        f'(tavern not built or the hero pool is empty); nothing to send')
            visiting = town.get('hero_visiting')
            if not isinstance(visiting, bool):
                town_pos = _town_position(before, args.get('town'))
                visiting = bool(town_pos) and any(
                    _hero_position(before, hero.get('index')) == town_pos
                    for hero in before.get('heroes') or [] if isinstance(hero, dict))
            if visiting:
                return (f'town {args.get("town")} has a visiting hero: the server refuses a '
                        f'tavern hire while the town is occupied ("There is visiting hero - '
                        f'no place!"). Move the hero off the town tile first, then retry '
                        f'recruit_hero.')
        return None
    if cmd not in ('transfer', 'merge'):
        return None
    src, dst = args.get('src'), args.get('dst')
    if not (isinstance(src, str) and isinstance(dst, str)):
        return None
    town_idx = hero_idx = None
    if src == 'town' and dst == 'hero':
        town_idx, hero_idx = args.get('src_index'), args.get('dst_index')
    elif src == 'hero' and dst == 'town':
        town_idx, hero_idx = args.get('dst_index'), args.get('src_index')
    else:
        return None
    town_pos = _town_position(before, town_idx)
    hero_pos = _hero_position(before, hero_idx)
    if town_pos is None or hero_pos is None:
        return None
    if town_pos != hero_pos:
        return (f'hero {hero_idx} is not visiting town {town_idx} '
                f'(hero at {hero_pos}, town at {town_pos}): move the hero onto the town tile '
                f'first, then transfer')
    return None


def _slot_snapshot(container, slot: int) -> dict:
    """One army slot as {slot, creature, count, empty} (an absent stack = empty)."""
    entry = _army_slot(container, slot)
    if entry is None:
        return {'slot': slot, 'creature': None, 'count': 0, 'empty': True}
    try:
        count = int(entry.get('count') or 0)
    except (TypeError, ValueError):
        count = 0
    return {'slot': slot, 'creature': entry.get('creature'), 'count': count,
            'empty': False}


def _slot_text(snapshot: dict) -> str:
    if snapshot.get('empty'):
        return 'empty'
    return f"creature={snapshot.get('creature')} count={snapshot.get('count')}"


def _slots_match(first: dict, second: dict) -> bool:
    """Exact slot equality, including the empty-slot case (creature/count compared)."""
    return (first.get('creature') == second.get('creature')
            and int(first.get('count') or 0) == int(second.get('count') or 0))


def _transferred_count(src_before: dict, src_after: dict,
                       dst_before: dict, dst_after: dict) -> int | None:
    """Move count for a single-stack transfer between the requested slots, or None.

    Accepted shapes (bridge `swapCreatures` on the requested slots):
      * dst was empty  -> after.dst == before.src (whole stack, source slot now empty/absent)
      * dst same type  -> after.dst == before.dst + moved and after.src == before.src - moved
    Different creature types can only be proven by the exact swap shape.
    """
    src_creature = src_before.get('creature')
    if src_creature is None:
        return None
    moved = int(src_before.get('count') or 0) - int(src_after.get('count') or 0)
    if moved <= 0:
        return None
    if src_after.get('creature') is not None and src_after.get('creature') != src_creature:
        return None
    dst_creature = dst_before.get('creature')
    if dst_creature is None:
        if dst_after.get('creature') != src_creature:
            return None
        if int(dst_after.get('count') or 0) != moved:
            return None
        return moved
    if dst_creature != src_creature or dst_after.get('creature') != src_creature:
        return None
    if int(dst_after.get('count') or 0) != int(dst_before.get('count') or 0) + moved:
        return None
    return moved


def _verify_effect(action: str, args: dict, before: dict, after: dict) -> tuple[str, str]:
    """Object-level before/after DIFF verifier (S0 / D-007: submitted != completed).

    completed - the target post-condition is visible in the after-state
    submitted - bridge accepted, no observable change (yet); never fabricated as completed
    rejected  - the after-state clearly lacks the requested effect
    unknown   - the observation needed for verification is missing
    """
    if action not in _VERIFIED_ACTIONS:
        return 'submitted', 'bridge accepted; no post-condition verifier for this action'
    if not before:
        return 'unknown', 'before-state observation missing'
    if not after:
        return 'unknown', 'after-state observation missing'
    try:
        if action == 'build':
            town_before = _town_entry(before, args['town'])
            town_after = _town_entry(after, args['town'])
            if town_before is None or town_after is None:
                return 'unknown', f"town {args['town']} not observable in both observations"
            building = int(args['id'])
            built_before = {int(item) for item in town_before.get('built') or []}
            built_after = {int(item) for item in town_after.get('built') or []}
            if building in built_after and building not in built_before:
                return 'completed', f'town {args["town"]}: building {building} appeared'
            if building in built_after:
                return ('submitted',
                        f'town {args["town"]}: building {building} was already present before '
                        f'the action (cannot attribute it to this command)')
            return 'rejected', f'town {args["town"]}: building {building} absent after the action'
        if action == 'buy_spellbook':
            hero_before = _hero_entry(before, args.get('hero'))
            hero_after = _hero_entry(after, args.get('hero'))
            if hero_before is None or hero_after is None:
                return 'unknown', f'hero {args.get("hero")} not observable in both observations'
            if hero_before.get('spellbook') is True:
                return 'rejected', f'hero {args.get("hero")} already had a spellbook before the action'
            if hero_after.get('spellbook') is True:
                def _spell_ids(hero):
                    return {int(sp.get('id')) for sp in hero.get('spells') or []
                            if isinstance(sp, dict) and sp.get('id') is not None}
                gained = sorted(_spell_ids(hero_after) - _spell_ids(hero_before))
                gold_before = (before.get('resources') or {}).get('gold')
                gold_after = (after.get('resources') or {}).get('gold')
                gold_text = (f'gold {gold_before}->{gold_after}'
                             if isinstance(gold_before, (int, float))
                             and isinstance(gold_after, (int, float)) else 'gold unknown')
                return ('completed',
                        f'spellbook acquired; spells {len(_spell_ids(hero_before))}'
                        f'->{len(_spell_ids(hero_after))}'
                        + (f' gained={gained}' if gained else '') + f'; {gold_text}')
            gold_before = (before.get('resources') or {}).get('gold')
            gold_after = (after.get('resources') or {}).get('gold')
            if (isinstance(gold_before, (int, float)) and isinstance(gold_after, (int, float))
                    and gold_after < gold_before):
                return ('submitted', f'gold spent {gold_before}->{gold_after} but the spellbook '
                        f'is not observable yet (do not retry: the purchase may already be paid)')
            return ('rejected', f'hero {args.get("hero")} has no spellbook after the action '
                    f'and no gold was spent')
        if action == 'recruit_hero':
            # A hero hire must show either a new hero in the list or the hire payment.  Merely
            # accepting the command is not completion (live: OK reply while nothing happened).
            def _hero_names(snapshot: dict) -> set:
                return {str(hero.get('name')) for hero in snapshot.get('heroes') or []
                        if isinstance(hero, dict) and hero.get('name')}
            hired = sorted(_hero_names(after) - _hero_names(before))
            if hired:
                return 'completed', f'new hero observed: {", ".join(hired)}'
            gold_before = (before.get('resources') or {}).get('gold')
            gold_after = (after.get('resources') or {}).get('gold')
            spent = (gold_before - gold_after
                     if isinstance(gold_before, (int, float))
                     and isinstance(gold_after, (int, float)) else 0)
            if spent > 0:
                return ('submitted',
                        f'gold spent {gold_before}->{gold_after} but the new hero is not '
                        f'observable yet (do not retry: a hire may already be paid)')
            return ('submitted',
                    f'bridge accepted; no new hero and no gold change observed '
                    f'(town {args.get("town")} index {args.get("index")})')
        if action == 'recruit':
            town_before = _town_entry(before, args['town'])
            town_after = _town_entry(after, args['town'])
            if town_before is None or town_after is None:
                return 'unknown', f"town {args['town']} not observable in both observations"
            level = int(args['level'])
            requested = args.get('creature')
            if requested is not None:
                count_before = _creature_count(before, town_before, requested)
                count_after = _creature_count(after, town_after, requested)
                if count_after > count_before:
                    return ('completed',
                            f'creature {requested}: {count_before}->{count_after} '
                            f'(+{count_after - count_before})')
                available_before = _dwelling_available(town_before, level)
                available_after = _dwelling_available(town_after, level)
                if (available_before is not None and available_after is not None
                        and available_after < available_before):
                    return ('completed',
                            f'creature {requested}: dwelling level {level} available '
                            f'{available_before}->{available_after}')
                return ('submitted',
                        f'creature {requested}: {count_before}->{count_after} yet')
            available_before = _dwelling_available(town_before, level)
            available_after = _dwelling_available(town_after, level)
            if (available_before is not None and available_after is not None
                    and available_after < available_before):
                return ('completed',
                        f'dwelling level {level} available {available_before}->{available_after}')
            garrison_before = _count_total(_army_entries(town_before))
            garrison_after = _count_total(_army_entries(town_after))
            if garrison_after > garrison_before:
                return 'completed', f'garrison count {garrison_before}->{garrison_after}'
            heroes_before = sum(_count_total(_army_entries(hero))
                                for hero in before.get('heroes') or [])
            heroes_after = sum(_count_total(_army_entries(hero))
                               for hero in after.get('heroes') or [])
            if heroes_after > heroes_before:
                return 'completed', f'hero army count {heroes_before}->{heroes_after}'
            return 'submitted', f'dwelling level {level} / army counts unchanged yet'
        if action in ('move', 'move_hero'):
            hero_index = args['hero']
            before_hero = _hero_entry(before, hero_index)
            hero = _hero_entry(after, hero_index)
            if hero is None:
                return 'unknown', f'hero {hero_index} missing from the after-state'
            target = [int(args['x']), int(args['y']), int(args.get('z') or 0)]
            # The bridge/UI move target is the *interaction tile* (hero::visitablePos, exposed as
            # `visitable` by old clients and as the canonical `tile` by T40 clients); the sprite
            # anchor (`pos`, canonical `anchor`) is offset by the hero's visitable offset, so
            # arrive checks must use the tile and report the anchor as extra evidence.
            position = list((hero.get('tile') or hero.get('visitable')
                             or hero.get('pos') or [0, 0, 0]))
            while len(position) < 3:
                position.append(0)
            previous = list(((before_hero or {}).get('tile')
                             or (before_hero or {}).get('visitable')
                             or (before_hero or {}).get('pos') or [0, 0, 0]))
            while len(previous) < 3:
                previous.append(0)
            anchor = list(hero.get('anchor') or hero.get('pos') or [])[:3] or None
            if position[:3] == target[:3]:
                return ('completed',
                        f'hero {hero_index} tile {previous[:3]}->{position[:3]}'
                        f'{f" (anchor {anchor})" if anchor else ""}')
            return ('submitted',
                    f'hero {hero_index} tile {position[:3]}, target {target[:3]} '
                    f'(before {previous[:3]})')
        if action in ('transfer', 'merge'):
            source_before = _container(before, args['src'], args['src_index'])
            source_after = _container(after, args['src'], args['src_index'])
            dest_before = _container(before, args['dst'], args['dst_index'])
            dest_after = _container(after, args['dst'], args['dst_index'])
            if None in (source_before, source_after, dest_before, dest_after):
                return 'unknown', 'transfer endpoints not observable in both observations'
            try:
                src_slot = int(args['src_slot'])
                dst_slot = int(args['dst_slot'])
            except (TypeError, ValueError):
                return 'unknown', 'transfer slot arguments are unreadable'
            src_b = _slot_snapshot(source_before, src_slot)
            src_a = _slot_snapshot(source_after, src_slot)
            dst_b = _slot_snapshot(dest_before, dst_slot)
            dst_a = _slot_snapshot(dest_after, dst_slot)
            src_old_total = _count_total(_army_entries(source_before))
            src_new_total = _count_total(_army_entries(source_after))
            dst_old_total = _count_total(_army_entries(dest_before))
            dst_new_total = _count_total(_army_entries(dest_after))
            conserved = (src_old_total + dst_old_total) == (src_new_total + dst_new_total)
            detail = (f'{args["src"]}#{args["src_index"]}[{src_slot}] '
                      f'{_slot_text(src_b)}->{_slot_text(src_a)}; '
                      f'{args["dst"]}#{args["dst_index"]}[{dst_slot}] '
                      f'{_slot_text(dst_b)}->{_slot_text(dst_a)}; '
                      f'totals {src_old_total}+{dst_old_total}->'
                      f'{src_new_total}+{dst_new_total}')
            if action == 'transfer':
                # The bridge uses CCallback::swapCreatures on the requested slots: completed means
                # the two slots exactly exchanged, or the source stack moved into the requested dst
                # slot (dst empty) / merged into the same creature there.  Only counts were checked
                # before (a wrong creature/slot or an unrelated change could pass).
                swapped = (_slots_match(src_a, dst_b) and _slots_match(dst_a, src_b)
                           and _slots_match(src_b, src_b))
                if swapped and conserved:
                    return 'completed', f'{detail}; proof=slot_swap'
                moved = _transferred_count(src_b, src_a, dst_b, dst_a)
                if moved is not None and conserved:
                    return 'completed', f'{detail}; proof=single_slot_move moved={moved}'
                if (conserved and src_new_total < src_old_total
                        and dst_new_total > dst_old_total
                        and int(src_a.get('count') or 0) == 0
                        and int(dst_a.get('count') or 0) == 0):
                    # Legacy totals-only fixtures: the requested destination slot is not observable
                    # after the transfer (both requested slots read as empty), so only container
                    # totals can be checked.  Clearly labelled; never claims slot-level proof.
                    return ('completed', f'{detail}; proof=container_totals_legacy '
                            '(requested slots not observable after the transfer)')
                return 'submitted', detail
            # merge (same creature only; the source stack becomes empty/absent)
            try:
                src_creature_before = int(src_b['creature'])
                src_creature_after = (int(src_a['creature'])
                                      if src_a.get('creature') is not None else None)
                dst_creature_before = int(dst_b['creature'])
                dst_creature_after = (int(dst_a['creature'])
                                      if dst_a.get('creature') is not None else None)
                src_count_before = int(src_b.get('count') or 0)
                dst_count_before = int(dst_b.get('count') or 0)
                dst_count_after = int(dst_a.get('count') or 0)
            except (TypeError, ValueError, KeyError):
                return 'unknown', f'merge slot contents unreadable ({detail})'
            if (conserved and src_creature_before == dst_creature_before
                    and dst_creature_after == src_creature_before
                    and src_creature_after is None
                    and dst_count_after == src_count_before + dst_count_before):
                return 'completed', f'{detail}; proof=same_creature_merge'
            if not conserved:
                return 'submitted', f'{detail}; army totals not conserved'
            return 'submitted', detail
        if action == 'split':
            container_before = _container(before, args['owner'], args['index'])
            container_after = _container(after, args['owner'], args['index'])
            if container_before is None or container_after is None:
                return 'unknown', 'army not observable in both observations'
            slot = args['slot']
            source_before = _army_slot(container_before, slot)
            if source_before is None:
                return 'unknown', f'slot {slot} not observable before the split'
            source_after = _army_slot(container_after, slot)
            try:
                wanted = int(args['amount'])
                before_count = int(source_before.get('count') or 0)
                creature = int(source_before.get('creature') or -1)
            except (TypeError, ValueError):
                return 'unknown', 'split source stack is unreadable'
            if source_after is None:
                return 'rejected', f'slot {slot} disappeared after the split'
            try:
                after_count = int(source_after.get('count') or 0)
            except (TypeError, ValueError):
                return 'unknown', 'split source count is unreadable'
            before_slots = set()
            for old in _army_entries(container_before):
                try:
                    before_slots.add(int(old.get('slot', -1)))
                except (TypeError, ValueError):
                    continue
            new_slot = None
            for entry in _army_entries(container_after):
                try:
                    slot_no = int(entry.get('slot', -1))
                    entry_creature = int(entry.get('creature', -1))
                    entry_count = int(entry.get('count') or 0)
                except (TypeError, ValueError):
                    continue
                if slot_no not in before_slots and entry_creature == creature \
                        and entry_count == wanted:
                    new_slot = entry
                    break
            total_before = _count_total(_army_entries(container_before))
            total_after = _count_total(_army_entries(container_after))
            try:
                source_creature = int(source_after.get('creature') or -1)
            except (TypeError, ValueError):
                source_creature = -1
            if (source_creature == creature and before_count - after_count == wanted
                    and new_slot is not None and total_before == total_after):
                return ('completed',
                        f'slot {slot}: {before_count}->{after_count}, new slot '
                        f'{new_slot.get("slot")} has {wanted} (total {total_after})')
            return ('submitted',
                    f'slot {slot}: {before_count}->{after_count}, new slot={new_slot}')
        if action == 'upgrade':
            container_before = _container(before, args['owner'], args['index'])
            container_after = _container(after, args['owner'], args['index'])
            if container_before is None or container_after is None:
                return 'unknown', 'army not observable in both observations'
            slot = args['slot']
            source_before = _army_slot(container_before, slot)
            if source_before is None:
                return 'unknown', f'slot {slot} not observable before the upgrade'
            source_after = _army_slot(container_after, slot)
            if source_after is None:
                return ('rejected', f'slot {slot} disappeared after the upgrade')
            try:
                wanted = int(args['creature'])
                old_creature = int(source_before.get('creature') or -1)
                old_count = int(source_before.get('count') or 0)
                new_creature = int(source_after.get('creature') or -1)
                new_count = int(source_after.get('count') or 0)
            except (TypeError, ValueError):
                return 'unknown', 'upgrade stack is unreadable'
            if new_creature == wanted and new_count == old_count:
                return ('completed',
                        f'slot {slot}: creature {old_creature}->{new_creature}, '
                        f'count kept at {old_count}')
            return ('submitted',
                    f'slot {slot} still creature {new_creature} count {new_count} '
                    f'(wanted {wanted}, before {old_creature}x{old_count})')
        if action == 'market_trade':
            before_res = before.get('resources') or {}
            after_res = after.get('resources') or {}
            try:
                sell = _RESOURCE_NAMES[int(args['sell'])]
                buy = _RESOURCE_NAMES[int(args['buy'])]
                amount = int(args['amount'])
                sell_before = int(before_res.get(sell) or 0)
                sell_after = int(after_res.get(sell) or 0)
                buy_before = int(before_res.get(buy) or 0)
                buy_after = int(after_res.get(buy) or 0)
            except (KeyError, IndexError, TypeError, ValueError):
                return 'unknown', 'trade resources are unreadable'
            if sell_after <= sell_before - amount and buy_after > buy_before:
                return ('completed',
                        f'{sell} {sell_before}->{sell_after}, {buy} {buy_before}->{buy_after}')
            if sell_after == sell_before and buy_after == buy_before:
                return 'submitted', 'resource counts unchanged yet'
            return ('submitted',
                    f'partial change: {sell} {sell_before}->{sell_after}, '
                    f'{buy} {buy_before}->{buy_after}')
        if action == 'end_turn':
            return _verify_end_turn(before, after)
        if action == 'answer':
            query_before = before.get('query')
            query_after = after.get('query')
            if not query_after:
                return 'completed', 'query cleared'
            if _query_sig(query_after) != _query_sig(query_before):
                return 'completed', 'query changed'
            return 'submitted', 'query still pending'
        if action == 'battle_attack':
            battle_before = before.get('battle') or {}
            battle_after = after.get('battle') or {}
            if not battle_before.get('active'):
                return 'unknown', 'no battle observed before the attack'
            target_id = args['stack']
            target_before = _battle_stack(battle_before, target_id)
            if target_before is None:
                return 'unknown', f'target stack {target_id} not observed before the attack'
            if not battle_after.get('active'):
                return 'completed', 'battle ended after the attack'
            target_after = _battle_stack(battle_after, target_id)
            if target_after is None:
                return 'completed', f'target stack {target_id} is gone'
            try:
                before_count = int(target_before.get('count') or 0)
                after_count = int(target_after.get('count') or 0)
            except (TypeError, ValueError):
                return 'unknown', f'target stack {target_id} count is unreadable'
            if after_count < before_count:
                return ('completed',
                        f'target {target_id} count {before_count}->{after_count}')
            if battle_before.get('active_stack') != battle_after.get('active_stack'):
                # The action resolved (turn advanced) but the target lost no visible unit.  This
                # can be a non-killing hit, so it is honest "submitted" - never "completed".
                return ('submitted',
                        f'target {target_id} count unchanged ({after_count}); attack resolved '
                        f'but no kill was observed (damage may not have killed a unit)')
            return 'submitted', f'no observable effect on target {target_id} yet'
        if action == 'battle_approach':
            battle_before = before.get('battle') or {}
            battle_after = after.get('battle') or {}
            if not battle_before.get('active'):
                return 'unknown', 'no battle observed before the approach'
            unit_id = battle_before.get('active_stack')
            unit_before = _battle_stack(battle_before, unit_id)
            if unit_before is None:
                return 'unknown', f'active stack {unit_id} not observed before the approach'
            if not battle_after.get('active'):
                return 'submitted', 'battle is no longer active after the approach'
            unit_after = _battle_stack(battle_after, unit_id)
            if unit_after is None:
                return 'unknown', f'active stack {unit_id} missing from the after-state'
            hex_before = list(unit_before.get('hex') or [])
            hex_after = list(unit_after.get('hex') or [])
            if hex_before != hex_after:
                return ('completed', f'stack {unit_id} moved {hex_before}->{hex_after}')
            return 'submitted', f'stack {unit_id} has not moved yet'
        if action == 'cast_spell':
            hero_index = args['hero']
            hero_before = _hero_entry(before, hero_index)
            hero_after = _hero_entry(after, hero_index)
            if hero_before is None or hero_after is None:
                return 'unknown', f'hero {hero_index} not observable in both observations'
            mana_before = hero_before.get('mana')
            mana_after = hero_after.get('mana')
            if (isinstance(mana_before, int) and isinstance(mana_after, int)
                    and mana_after < mana_before):
                return ('completed',
                        f'hero {hero_index} mana {mana_before}->{mana_after} '
                        f'(spell {args["spell"]} consumed)')
            if _query_sig(after.get('query')) != _query_sig(before.get('query')):
                return ('completed',
                        f'spell {args["spell"]} opened a query (answer it with game_events/'
                        f'answer)')
            if ((after.get('battle') or {}).get('active')
                    and not (before.get('battle') or {}).get('active')):
                return 'completed', 'a battle started after the spell'
            return ('submitted',
                    f'spell {args["spell"]} accepted; hero mana unchanged yet '
                    f'({mana_before}->{mana_after})')
        if action == 'battle_cast_spell':
            battle_before = before.get('battle') or {}
            battle_after = after.get('battle') or {}
            if not battle_before.get('active'):
                return 'unknown', 'no battle observed before the spell'
            if not battle_after.get('active'):
                return 'completed', 'battle ended after the spell'
            mana_before = battle_before.get('hero_mana')
            mana_after = battle_after.get('hero_mana')
            if (isinstance(mana_before, int) and isinstance(mana_after, int)
                    and mana_after < mana_before):
                return ('completed',
                        f'hero mana {mana_before}->{mana_after} after spell '
                        f'{args["spell"]}')
            casts_before = battle_before.get('cast_spells')
            casts_after = battle_after.get('cast_spells')
            if (isinstance(casts_before, int) and isinstance(casts_after, int)
                    and casts_after > casts_before):
                return ('completed',
                        f'cast_spells {casts_before}->{casts_after} after spell '
                        f'{args["spell"]}')
            if 'stack' in args:
                target_before = _battle_stack(battle_before, args['stack'])
                target_after = _battle_stack(battle_after, args['stack'])
                if target_before is not None and target_after is None:
                    return ('completed',
                            f'target stack {args["stack"]} is gone after the spell')
                if target_before is not None and target_after is not None:
                    try:
                        count_before = int(target_before.get('count') or 0)
                        count_after = int(target_after.get('count') or 0)
                    except (TypeError, ValueError):
                        count_before = count_after = None
                    if (count_before is not None and count_after is not None
                            and count_after < count_before):
                        return ('completed',
                                f'target {args["stack"]} count {count_before}->{count_after}')
            signature_before = _battle_signature(battle_before)
            signature_after = _battle_signature(battle_after)
            if (signature_before is not None and signature_after is not None
                    and signature_before != signature_after):
                return 'completed', 'battle state changed after the spell'
            return 'submitted', 'spell accepted; no observable effect yet'
        if action in _BATTLE_ACTIONS:
            battle_before = before.get('battle') or {}
            battle_after = after.get('battle') or {}
            if battle_before.get('active') and not battle_after.get('active'):
                return 'completed', 'battle ended'
            signature_before = _battle_signature(battle_before)
            signature_after = _battle_signature(battle_after)
            if (signature_before is not None and signature_after is not None
                    and signature_before != signature_after):
                return ('completed',
                        'battle state changed (active stack / stack count / hex)')
            if battle_after.get('active'):
                return 'submitted', 'battle active but no observable change yet'
            return 'submitted', 'no battle observed after the action'
        return 'submitted', 'no post-condition verifier for this action'
    except (KeyError, TypeError, ValueError) as exc:
        return 'unknown', f'verifier error: {exc}'


def _action_index_path() -> Path:
    return _dir() / 'action_index.json'


def _load_action_index() -> dict:
    try:
        data = json.loads(_action_index_path().read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


_INDEX_LOCK = threading.Lock()


def _bridge_fields(res) -> tuple[bool, bool]:
    """(accepted, unknown_or_timeout) from a bridge CommandResult-like object."""
    status = str(getattr(res, 'status', '') or '').upper()
    line = str(getattr(res, 'line', '') or '')
    rejected = status == 'REJECTED' or ' ERR ' in f' {line} '
    unknown = status in ('UNKNOWN', 'NOT_SENT')
    return (status == 'COMPLETED' and not rejected), unknown


def _bridge_evidence(res) -> str:
    line = str(getattr(res, 'line', '') or '')
    detail = str(getattr(res, 'detail', '') or '')
    return (line or detail or 'no bridge reply')[:200]


def _bridge_rejected(res) -> bool:
    status = str(getattr(res, 'status', '') or '').upper()
    line = str(getattr(res, 'line', '') or '')
    return status == 'REJECTED' or ' ERR ' in f' {line} '


_RECONCILE_WAIT_S = 5.0        # grace time for a late bridge reply after a crash
_RECONCILE_POLL_S = 0.5
_STALE_PENDING_S = 600.0       # other-process reservation older than this is a recovery candidate


def _pending_age(previous: dict) -> float | None:
    ts = previous.get('ts')
    return (time.time() - float(ts)) if isinstance(ts, (int, float)) else None


def _parse_result_line(line: str) -> tuple[str, str]:
    body = line
    if line.startswith('seq='):
        parts = line.split(' ', 1)
        body = parts[1] if len(parts) > 1 else ''
    for kind in ('OK', 'ERR', 'QUERY', 'INFO', 'AUTO'):
        if body.startswith(kind):
            return kind, body
    return 'OTHER', body


def _reconcile_pending(previous: dict, request: str,
                       wait_s: float | None = None) -> dict:
    """Try to resolve a pending reservation WITHOUT sending any command.

    Crash-window semantics: we can never *prove* that a command was not executed, so this
    only reports what the bridge evidence actually shows:
      rejected  - the recorded seq has an ERR reply after the recorded results offset
      submitted - the recorded seq has an OK/QUERY reply (accepted, effect not verified)
      needs_reconciliation - no trustworthy reply: the command may or may not have executed
    Session/epoch changes invalidate the seq space, so such reservations are never resolved
    from late replies.
    """
    wait = _RECONCILE_WAIT_S if wait_s is None else wait_s
    expected_seq = previous.get('expected_seq')
    offset = previous.get('results_offset')
    try:
        agent = _agent()
        identity = agent.bridge_identity()
    except Exception as exc:
        return {'status': 'needs_reconciliation', 'reason': f'bridge unavailable: {exc}'}
    recorded_session = previous.get('session_id')
    current_session = identity.get('session_id')
    if recorded_session and current_session and recorded_session != current_session:
        return {'status': 'needs_reconciliation',
                'reason': 'bridge session changed since the reservation (restart/new game)'}
    recorded_epoch = previous.get('epoch_started_at')
    current_epoch = identity.get('epoch_started_at')
    if (isinstance(recorded_epoch, (int, float)) and isinstance(current_epoch, (int, float))
            and float(recorded_epoch) < float(current_epoch) - 1.0):
        return {'status': 'needs_reconciliation',
                'reason': 'engine generation changed since the reservation'}
    if not isinstance(expected_seq, int) or not isinstance(offset, int):
        return {'status': 'needs_reconciliation',
                'reason': 'reservation has no recorded bridge seq/results offset'}
    prefix = f'seq={expected_seq} '
    deadline = time.time() + wait
    while True:
        try:
            lines = agent.results()[max(0, offset):]
        except Exception:
            lines = []
        for line in lines:
            if not line.startswith(prefix):
                continue
            kind, _body = _parse_result_line(line)
            if kind == 'ERR':
                return {'status': 'rejected', 'seq': expected_seq,
                        'evidence': f'recovered bridge reply: {line[:160]}'}
            return {'status': 'submitted', 'seq': expected_seq,
                    'evidence': f'recovered bridge reply, effect not verified: {line[:160]}'}
        if time.time() >= deadline:
            break
        time.sleep(_RECONCILE_POLL_S)
    return {'status': 'needs_reconciliation', 'seq': expected_seq,
            'reason': 'no reply for the recorded seq after the recorded offset: the command may '
                      'not have been read, or its reply was lost; not resending'}


def _recovered_result(previous: dict, request: str, verdict: dict) -> dict:
    return {'ok': False, 'accepted': verdict.get('status') == 'submitted',
            'status': verdict.get('status'), 'evidence': verdict.get('evidence'),
            'request_id': request, 'action_id': previous.get('action_id'),
            'seq': verdict.get('seq'), 'recovered': True,
            'detail': 'recovered from a pending reservation; no new command was sent'}


def _pending_decision(previous: dict, request: str) -> tuple[dict | None, dict | None]:
    """(resolved result, error) for an existing pending reservation; sends nothing."""
    age = _pending_age(previous)
    pid = previous.get('pid')
    same_process = pid is None or pid == os.getpid()
    if same_process and (age is None or age < _STALE_PENDING_S):
        return None, {'ok': False, 'error': 'request_pending', 'request_id': request,
                      'detail': 'a command with this request_id is still in flight'}
    verdict = _reconcile_pending(previous, request)
    if verdict.get('status') in ('submitted', 'rejected'):
        return _recovered_result(previous, request, verdict), None
    return None, {'ok': False, 'error': 'needs_reconciliation', 'request_id': request,
                  'verdict': verdict,
                  'detail': 'crash window: the previous command may have executed. No command '
                            'was resent. Inspect the game state, then use a NEW request_id.'}


def _request_epoch_problem(previous, request: str | None) -> dict | None:
    """C4: a request id belongs to one engine epoch/timeline; never reuse it across a load.

    Legacy entries written before epochs were recorded (no 'epoch' key) keep the old dedupe
    semantics so old evidence stays queryable; entries written from now on are epoch-bound.
    """
    if not isinstance(previous, dict):
        return None
    stored_epoch = previous.get('epoch')
    if stored_epoch is None:
        return None
    run = _run_identity()
    stored_run = previous.get('run_id')
    if stored_epoch == run.get('epoch') and (not stored_run or stored_run == run.get('run_id')):
        return None
    return {'ok': False, 'error': 'request_epoch_mismatch', 'request_id': request,
            'request_epoch': stored_epoch, 'current_epoch': run.get('epoch'),
            'request_run_id': stored_run, 'current_run_id': run.get('run_id'),
            'hint': 'this request_id belongs to an older epoch/timeline; its completed result '
                    'is not reused and the action is not replayed. Query it with '
                    'game_action_status(action_id) and send new work with a new request_id.'}


def _index_check(request: str | None, arg_key: str):
    """(deduplicated result, error dict, needs_reservation) for a request_id."""
    if not request:
        return None, None, False
    with _INDEX_LOCK, _file_lock('action_index'):
        previous = _load_action_index().get(request)
    if not previous:
        return None, None, True
    epoch_problem = _request_epoch_problem(previous, request)
    if epoch_problem is not None:
        return None, epoch_problem, False
    if not isinstance(previous, dict) or previous.get('key') != arg_key:
        return None, {'ok': False, 'error': 'request_id reused with different args',
                      'request_id': request}, False
    if previous.get('state') != 'pending':
        return dict(previous.get('result') or {}, deduplicated=True), None, False
    resolved, error = _pending_decision(previous, request)
    if resolved is not None:
        _index_resolve(request, arg_key, resolved)
    return resolved, error, False


def _index_reserve(request: str | None, arg_key: str,
                   meta: dict | None = None) -> dict | None:
    """Reserve the request id as pending BEFORE submitting; re-check under the lock."""
    if not request:
        return None
    with _INDEX_LOCK, _file_lock('action_index'):
        index = _load_action_index()
        previous = index.get(request)
        if isinstance(previous, dict):
            epoch_problem = _request_epoch_problem(previous, request)
            if epoch_problem is not None:
                return epoch_problem
            if previous.get('key') != arg_key:
                return {'ok': False, 'error': 'request_id reused with different args',
                        'request_id': request}
            if previous.get('state') != 'pending':
                return dict(previous.get('result') or {}, deduplicated=True)
    if isinstance(previous, dict):
        # Crash recovery may poll the bridge for a few seconds: keep it outside the lock.
        resolved, error = _pending_decision(previous, request)
        if resolved is not None:
            _index_resolve(request, arg_key, resolved)
            return resolved
        if error is not None:
            return error
    run = _run_identity()
    entry: dict = {'key': arg_key, 'state': 'pending', 'ts': time.time(),
                   'pid': os.getpid(), 'epoch': run.get('epoch'),
                   'run_id': run.get('run_id'), 'branch_id': run.get('branch_id')}
    if isinstance(meta, dict):
        entry.update(meta)
    with _INDEX_LOCK, _file_lock('action_index'):
        index = _load_action_index()
        current = index.get(request)
        if isinstance(current, dict) and current.get('state') != 'pending':
            return dict(current.get('result') or {}, deduplicated=True)
        index[request] = entry
        _atomic_write_json(_action_index_path(), index)
    return None


def _index_resolve(request: str | None, arg_key: str, result: dict) -> None:
    if not request:
        return
    with _INDEX_LOCK, _file_lock('action_index'):
        index = _load_action_index()
        entry = index.get(request) if isinstance(index.get(request), dict) else {}
        entry.update({'key': arg_key, 'state': 'done', 'result': result,
                      'ts': time.time(), 'pid': os.getpid()})
        index[request] = entry
        _atomic_write_json(_action_index_path(), index)


def _index_finish(request: str | None, arg_key: str, result: dict) -> None:
    _index_resolve(request, arg_key, result)


@mcp.tool()
def game_reconcile(request_id: str) -> dict:
    """Resolve a pending request from a crashed MCP process WITHOUT sending any command.

    Returns resolved=true with the recovered bridge evidence when a recorded seq has a reply;
    otherwise returns error=needs_reconciliation — the command may have executed, so it is
    never retried automatically and never reported as success or failure.
    """
    request = (request_id or '').strip()
    if not request:
        return {'ok': False, 'error': 'request_id required'}
    with _INDEX_LOCK, _file_lock('action_index'):
        entry = _load_action_index().get(request)
    if not isinstance(entry, dict):
        return {'ok': False, 'error': 'unknown_request_id', 'request_id': request}
    if entry.get('state') != 'pending':
        return {'ok': True, 'resolved': True, 'deduplicated': True,
                'result': entry.get('result'), 'request_id': request}
    age = _pending_age(entry)
    if (entry.get('pid') in (None, os.getpid())) and (age is None or age < _STALE_PENDING_S):
        return {'ok': False, 'error': 'request_pending', 'request_id': request,
                'detail': 'this process is still executing the request'}
    verdict = _reconcile_pending(entry, request)
    if verdict.get('status') in ('submitted', 'rejected'):
        result = _recovered_result(entry, request, verdict)
        _index_resolve(request, entry.get('key'), result)
        return {'ok': True, 'resolved': True, 'verdict': verdict, 'result': result,
                'request_id': request}
    return {'ok': False, 'resolved': False, 'error': 'needs_reconciliation',
            'verdict': verdict, 'request_id': request}


@mcp.tool()
def game_action_status(action_id: str) -> dict:
    """Look up one action by action_id (from game_act) in the append-only ledger."""
    target = (action_id or '').strip()
    if not target:
        return {'ok': False, 'error': 'action_id required'}
    try:
        lines = (_dir() / 'actions.jsonl').read_text(encoding='utf-8').splitlines()
    except OSError:
        return {'ok': False, 'error': 'no ledger'}
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get('action_id') == target:
            return {'ok': True, 'action': entry}
    return {'ok': False, 'error': 'action not found', 'action_id': target}


@mcp.tool()
def resolve_unresolved(action_id: str, observed: str) -> dict:
    """Close an UNKNOWN action after inspecting the game state (R2).

    A mutating action whose outcome could not be observed blocks every further action.  This
    tool does NOT turn unknown into success: it requires a fresh readable game state, records
    the caller's observation in the ledger and the overlay, and only then removes the block.
    Inspect the game first (game_observe / game_action_status) and describe what you actually
    saw, e.g. "hero still at [12,34]; day unchanged; army count 18".
    """
    unresolved = _load_unresolved()
    if unresolved is None:
        return {'ok': False, 'error': 'no_unresolved_action'}
    target = (action_id or '').strip()
    expected = str(unresolved.get('action_id') or '')
    if not target or target != expected:
        return {'ok': False, 'error': 'action_id_mismatch',
                'unresolved_action_id': expected,
                'unresolved_action': unresolved.get('action')}
    text = observed.strip() if isinstance(observed, str) else ''
    if (not text or len(text) > 300 or any(char in text for char in '\r\n')
            or any(char in text for char in _CONTROL_CHARS)):
        return {'ok': False,
                'error': 'observed must be a short single-line description of the inspected state'}
    try:
        _require_lease()
    except RuntimeError as exc:
        return {'ok': False, 'error': str(exc)}
    try:
        st = _agent().state(timeout=10)
    except Exception as exc:
        return {'ok': False, 'error': f'cannot observe the game state: {exc}'}
    run = _run_identity()
    previous = _load_unresolved()
    try:
        _unresolved_path().unlink()
    except OSError:
        pass
    _ledger({'action': 'resolve_unresolved', 'args': {'action_id': target},
             'observed': text, 'resolved_action': previous.get('action'),
             'resolved_evidence': previous.get('evidence'), 'status': 'unknown',
             'source': 'llm', 'run_id': run['run_id'], 'branch_id': run['branch_id'],
             'day': (st.get('date') or {}).get('day'), 'in_game': st.get('in_game')})
    _overlay('event', f'未决动作已收尾 {target}: {text}')
    return {'ok': True, 'resolved': True, 'action_id': target,
            'resolved_action': previous.get('action'), 'observed': text,
            'day': (st.get('date') or {}).get('day')}


_ACTION_RETRIES = 4
_ACTION_RETRY_SLEEP = 0.7
# Town/building data reaches state.json through a 2 s "heavy" refresh after the server has
# already applied the command and the client has applied the package: give build-like actions
# and multi-tile hero movement (the client animates tile by tile, so the final position can land
# seconds later) a longer verification window so a slow refresh is not reported as "rejected".
_SLOW_VERIFY_ACTIONS = {'build', 'recruit', 'recruit_hero', 'transfer', 'merge', 'end_turn',
                        'move', 'move_hero', 'cast_spell', 'battle_cast_spell',
                        'buy_spellbook'}
_SLOW_RETRIES = 10
_SLOW_RETRY_SLEEP = 0.6
# recruit_hero goes through the tavern UI: the hire packet can be lost while the town screen is
# still closing (live 2026-10-25: OK reply, no gold spent, no hero).  After a failed verification
# the action is retried once, but only when neither a payment nor a new hero was observed - a paid
# hire must never be duplicated.
_RECRUIT_HERO_RETRY_WAIT = 8.0
_RECRUIT_HERO_RETRY_SLEEP = 0.5


# ---------------------------------------------------------------- UI post-conditions (T40/C11)
# `open_hero` has no state.json diff to verify: its effect is a *client window*.  The bridge
# ui_tree dump is the player-visible widget tree, so it is a valid observation for the honest
# status contract.  The helper only reads: it sends ui_tree (bridge read-only op) and parses
# <state-dir>/ui_tree.json.  It never closes the window - the caller decides (the 1080p demo needs
# the hero screen to stay on screen; `close_window` pops it via the bridge safe list).
#
# T42/F1 (audit 2026-10-27): a stale dump must never be accepted as a fresh observation.  The
# old code ignored the ui_tree reply and returned whatever ui_tree.json happened to be on disk,
# so an UNKNOWN/REJECTED query (or a query that never refreshed the file) could still report
# `open_hero -> completed` from a CHeroWindow left in an older dump.  The observation is now
# bound to THIS query: reply status is checked first, and the file signature (mtime_ns/size/
# sha256) must change after the query before it is trusted.
_UI_TREE_REFRESH_WAIT = 2.0
_UI_TREE_REFRESH_SLEEP = 0.1


def _ui_tree_signature(path: Path):
    """(mtime_ns, size, full sha256) for UI-dump freshness, or None when the file is absent.

    B0.5 reliability: this used to share the name `_file_signature` with the save-file helper
    below; the later (64 KiB head-hash dict) definition silently shadowed it.  UI dumps are
    normally small, but a large dump could keep a head hash while changing later content, so
    this helper hashes the WHOLE file and is explicitly named.
    """
    try:
        stat = path.stat()
    except OSError:
        return None
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        digest = ''
    return (stat.st_mtime_ns, stat.st_size, digest)


def _ui_tree_window_classes() -> tuple[list[str], str]:
    """Window root classes from a *fresh* bridge ui_tree dump, or ([], error text).

    T42/F1: the observation is only trusted when (a) the bridge query itself succeeded and
    (b) the ui_tree.json file was refreshed by that query.  Otherwise the caller keeps the
    action at `unknown` - an old file can never upgrade the result to `completed`.
    """
    path = _dir() / 'ui_tree.json'
    before = _ui_tree_signature(path)
    try:
        res = _agent().execute('ui_tree', verify=None, result_timeout=10)
    except Exception as exc:  # noqa: BLE001 - report, never crash the action
        return [], f'ui_tree failed: {type(exc).__name__}: {exc}'
    status = str(getattr(res, 'status', '') or 'UNKNOWN').upper()
    line = str(getattr(res, 'line', '') or '')[:200]
    if status in ('UNKNOWN', 'NOT_SENT'):
        return [], f'ui_tree outcome {status} (no fresh observation): {line or "no reply"}'
    if status == 'REJECTED':
        return [], f'ui_tree rejected by the bridge: {line or "no bridge line"}'
    after = _ui_tree_signature(path)
    deadline = time.time() + _UI_TREE_REFRESH_WAIT
    while after == before and time.time() < deadline:
        time.sleep(_UI_TREE_REFRESH_SLEEP)
        after = _ui_tree_signature(path)
    if after is None:
        return [], f'ui_tree file missing after a {status} query ({path.name})'
    if after == before:
        return [], ('ui_tree file was not refreshed by this query (stale observation); '
                    'refusing to accept it')
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        return [], f'ui_tree unreadable: {exc}'
    classes: list[str] = []
    for window in data.get('windows') or []:
        root = (window or {}).get('root') or {}
        cls = str(root.get('cls') or '')
        if cls:
            classes.append(cls)
    return classes, ''


def _verify_open_window(action: str, wanted: str) -> tuple[str, str]:
    """Verify a client-side window through a fresh ui_tree dump; leave it open."""
    classes, error = _ui_tree_window_classes()
    if error:
        return 'unknown', f'{action} accepted but the window observation failed: {error}'
    matches = [cls for cls in classes if wanted in cls]
    if matches:
        return ('completed',
                f'{wanted} opened (window={matches[0]}); window left open - close it '
                f'with game_act("close_window") before sending other actions')
    return ('rejected',
            f'bridge accepted but the ui_tree shows no {wanted} (windows={classes or "[]"})')


def _verify_open_hero() -> tuple[str, str]:
    """Verify CHeroWindow in the widget tree; leave it open (demo-friendly)."""
    return _verify_open_window('open_hero', 'CHeroWindow')


@mcp.tool()
@_serialized_mutation('game_act')
def game_act(action: str, args: dict | None = None, request_id: str | None = None,
             thought: str | None = None) -> dict:
    """Execute exactly ONE whitelisted action.

    Honest status contract (S0 / D-007) - a bridge OK reply only proves *submission*:
      completed - the post-condition was observed in the after-state; ok=True
      submitted - bridge accepted, effect not observable (yet); ok=False
      rejected  - bridge rejected it OR the after-state clearly lacks the effect; ok=False
      unknown   - no reply/timeout, missing observations or verifier error; ok=False
    `accepted` is the bridge reply flag and is deliberately separate from `ok`.
    A bridge REJECTED/ERR reply and a bridge UNKNOWN/timeout are terminal - the verifier can
    never upgrade them to completed.
    request_id is idempotent: an in-flight id returns error=request_pending, a finished id
    returns the stored result with deduplicated=true (different args are rejected).
    Invalid/typed args are rejected before any lease/state/bridge access (`sent: false`).

    D-014 gates (mutating calls must be serial):
      error='in_flight'    - another mutating MCP call is still running; wait, then re-observe.
                             Never send mutating actions concurrently (a live batch crashed the
                             client this way).
      error='query_pending' - a UI query is open; only `answer`/`close_window` are accepted.
                             Answer it, re-observe (query must be null), then send the action.

    thought: 2-5 sentences of detailed Chinese reasoning for the recording's large "思考" panel
    *before* the action runs: current situation, objective, risk, why this action, expected next
    step. Pass it on every non-trivial action - the panel only ever shows lines written to
    <state-dir>/overlay.jsonl, so reasoning not passed here is not recorded.

    recruit-specific: args are town/level/amount plus an optional `creature` (CreatureID; the
    default is that level's base creature). The bridge reports the creature, the requested and
    the actually bought amount (clamped to available/affordable) and dest=hero|town. A command
    without a fresh before-state is NOT sent; status is 'unknown' with sent=False.

    recruit_hero: hires a hero from a town's tavern (args town/index).  The bridge now pre-checks
    the server's own hire conditions and refuses deterministically with
    ERR recruit_hero_refused <reason> (visiting_hero / no_tavern / enemy_town / not_enough_gold /
    hero_cap_on_map / hero_cap_total) instead of the old misleading OK; the hire itself is still
    asynchronous, so verification is a state diff (new hero and/or gold spent).

    open_hero: opens the real hero screen for hero index `hero` (CHeroWindow).  The verifier reads
    the bridge ui_tree and requires a CHeroWindow; the window is left open on purpose so it can be
    photographed/recorded.  Close it with game_act("close_window") before sending other actions.

    hero exchange (T41): the server only allows transfer/merge between two armies while the
    CGarrisonDialogQuery for that exact pair is active (two heroes meet on the map - move one hero
    onto the other with move_hero) or while both heroes visit the same town.  open_hero_exchange
    (hero1, hero2) opens the real CExchangeWindow for the same-town case and is verified through
    ui_tree; the map-meeting window opens by itself.  transfer/merge now refuse deterministically
    with ERR exchange_not_allowed when the server would silently drop the packet.  Close the
    exchange window with close_window: the bridge closes it and answers the pending query exactly
    like its OK button (otherwise end_turn would be swallowed by the open query).

    spell learning (all documented routes):
      - move the hero onto/into a town with a Mage Guild: the server automatically calls
        giveSpells() and learns the guild's available spells (requires a spellbook and enough
        Wisdom).  open_town(town) / open_mage_guild(town) show the real windows and are verified
        through ui_tree; close with close_window.
      - buy_spellbook(town, hero): buys the 500g spellbook for a hero visiting that town's Mage
        Guild; the same server request also learns all currently available guild spells.  The
        verifier requires spellbook=true and (when observable) the gold debit / new spell IDs.
      - Shrines, Pyramid, Scholar, Pandora's Box, Seer's Hut and map Events are visited with
        move_hero and any query is answered with answer(value); the engine grants the spell
        subject to the spellbook/Wisdom requirements.  Eagle Eye, the Scholar secondary skill and
        equipment (Spell Scroll/Tomes/Spellbinder's Hat) are engine-driven, not extra actions.

    battle-specific: battle_attack takes a stack id plus an optional `mode` (auto|melee|shot);
    it performs a walk-and-attack or a legal shot and NEVER silently becomes a move - use
    battle_approach(target) for an explicit move towards the target. battle_actions() lists the
    legal targets/attack-from hexes/shots before you choose.

    magic (T35):
      cast_spell(hero, spell[, x,y,z]) - adventure-map spell.  Omit x/y/z for no-target spells
        (View Air/Earth, ...); pass all three for a ranged target (Dimension Door, ...).  The
        bridge validates spellbook/mana/target with the engine and reports the problem name;
        success requires a visible mana drop (or a query it opened).
      battle_cast_spell(spell[, stack=<unitId> | x,y]) - battle spell for our fighting hero.
        battle_actions() lists each known battle spell with cost/target_kind/can_cast; unit
        targets use `stack`, hex targets x/y, no-target spells omit both.  Success requires a
        visible drop of hero_mana / rise of cast_spells / a battle effect.
      The bridge never exposes cheat spells: learning spells is a test-only env-gated channel.
    """
    args = args if isinstance(args, dict) else ({} if args is None else args)
    cmd = (action or '').strip() if isinstance(action, str) else str(action or '')
    if cmd not in ACTIONS:
        return {'ok': False, 'error': f'unsupported action {cmd!r}', 'allowed': sorted(ACTIONS)}
    validation_error = _validate_action(cmd, args)
    if validation_error:
        return {'ok': False, 'error': validation_error, 'action': cmd, 'sent': False,
                'expected_args': list(ACTION_SPECS[cmd][1])}
    thought_text = (thought or '').strip() if isinstance(thought, str) else ''
    if len(thought_text) > 500:
        thought_text = thought_text[:500]
    if thought_text:
        _overlay('thought', thought_text)
    bridge_cmd, arg_names = ACTION_SPECS[cmd]
    if request_id is not None and not isinstance(request_id, str):
        return {'ok': False, 'error': 'request_id must be a string', 'sent': False}
    request = (request_id or '').strip() or None
    if request and (len(request) > 128 or not _clean_text(request)):
        return {'ok': False, 'error': 'invalid request_id', 'sent': False}
    arg_key = json.dumps({'action': cmd, 'args': args}, sort_keys=True, ensure_ascii=False,
                         default=str)
    deduplicated, request_error, _ = _index_check(request, arg_key)
    if deduplicated is not None:
        return deduplicated
    if request_error is not None:
        return request_error
    try:
        _require_lease()
    except RuntimeError as exc:
        return {'ok': False, 'error': str(exc), 'sent': False}
    unresolved_error = _unresolved_error(request)
    if unresolved_error is not None:
        return unresolved_error
    action_id = uuid.uuid4().hex[:12]
    run = _run_identity()
    # Reservation metadata for crash recovery: the seq this command will take, the results.log
    # offset before submission, and the bridge generation. A later reconcile can then match
    # *this* reply only (never a stale one from an older session) or report uncertainty.
    recovery_meta: dict = {'action': cmd, 'args': args, 'action_id': action_id}
    try:
        early = _agent()
        identity = early.bridge_identity()
        recovery_meta.update({'expected_seq': early.peek_next_seq(),
                              'results_offset': len(early.results()),
                              'session_id': identity.get('session_id'),
                              'epoch_started_at': identity.get('epoch_started_at')})
    except Exception:
        pass
    reservation = _index_reserve(request, arg_key, recovery_meta)
    if reservation is not None:
        return reservation
    seq = None
    bridge_status = 'NOT_SENT'
    detail = 'not sent'
    line_text = ''
    accepted = False
    status = 'unknown'
    evidence = 'not sent'
    before: dict = {}
    st: dict = {}
    retry_seq = None
    # R1 (GPT6 B0.7.1 review): `bridge_status=NOT_SENT`/seq=None are initial defaults and do
    # NOT prove the command was never submitted.  Track the submission attempt separately; an
    # exception after execute() may have appended commands.txt already, so it must be reported
    # as "submission unknown" (sent=None) and must create the unresolved-action gate.
    submission_attempted = False
    submission_returned = False
    have_res_sent = False
    res_sent = None
    try:
        agent = _agent()
        try:
            before = agent.state(timeout=10)
        except Exception as exc:
            before = {}
            evidence = f'no before-state observation ({type(exc).__name__})'
        if not before:
            # D-007 / W1: a command whose precondition cannot be observed must not be sent at
            # all.  Sending it could change the game while the caller cannot even verify it.
            result = {'ok': False, 'accepted': False, 'action_id': action_id,
                      'request_id': request, 'seq': None, 'bridge_status': 'NOT_SENT',
                      'status': 'unknown', 'evidence': evidence,
                      'detail': 'not sent: no fresh before-state observation',
                      'decisions': [], 'battle': None, 'sent': False}
            _ledger({'action': cmd, 'args': args, 'seq': None, 'bridge_status': 'NOT_SENT',
                     'status': 'unknown', 'accepted': False, 'evidence': evidence,
                     'action_id': action_id, 'request_id': request,
                     'run_id': run['run_id'], 'branch_id': run['branch_id'],
                     'detail': result['detail']})
            if request:
                _index_finish(request, arg_key, result)
            _overlay('action', f'{cmd} -> not_sent (no before-state)')
            return result
        # D-014 ①b: an open engine query owns the UI.  Sending a new mutating command now races
        # the dialog (the third-batch crash) and would be rejected/queued server-side anyway, so
        # refuse it before it reaches the bridge.  answer/close_window are the resolution paths.
        query = before.get('query')
        if query and cmd not in _QUERY_EXEMPT_ACTIONS:
            query_kind = (query.get('type') if isinstance(query, dict) else None) or 'unknown'
            blocked = (f'a UI query is open (type={query_kind}); resolve it first with '
                       f'game_act("answer", ...) or close_window, then re-observe before {cmd}')
            result = {'ok': False, 'accepted': False, 'action_id': action_id,
                      'request_id': request, 'seq': None, 'bridge_status': 'NOT_SENT',
                      'status': 'rejected', 'evidence': blocked, 'detail': blocked,
                      'error': 'query_pending', 'query': query, 'sent': False,
                      'decisions': ['query_opened'], 'battle': None}
            _ledger({'action': cmd, 'args': args, 'seq': None, 'bridge_status': 'NOT_SENT',
                     'status': 'rejected', 'accepted': False, 'evidence': blocked,
                     'action_id': action_id, 'request_id': request,
                     'run_id': run['run_id'], 'branch_id': run['branch_id'],
                     'error': 'query_pending', 'detail': blocked})
            if request:
                _index_finish(request, arg_key, result)
            _overlay('action', f'{cmd} -> rejected (query_pending)')
            return result
        # Preconditions: do not send a command whose visible precondition is unmet (it could
        # not produce the target effect and would only burn the verification window).
        precondition = _precondition_error(cmd, args, before) if before else None
        if precondition:
            result = {'ok': False, 'accepted': False, 'action_id': action_id,
                      'request_id': request, 'seq': None, 'bridge_status': 'NOT_SENT',
                      'status': 'rejected', 'evidence': precondition, 'detail': precondition,
                      'decisions': [], 'battle': None, 'sent': False}
            _ledger({'action': cmd, 'args': args, 'seq': None, 'bridge_status': 'NOT_SENT',
                     'status': 'rejected', 'accepted': False, 'evidence': precondition,
                     'action_id': action_id, 'request_id': request,
                     'run_id': run['run_id'], 'branch_id': run['branch_id'],
                     'detail': precondition})
            if request:
                _index_finish(request, arg_key, result)
            _overlay('action', f"{cmd} -> rejected (precondition)")
            return result
        submission_attempted = True
        line = _bridge_line(cmd, args)
        res = agent.execute(line, verify=None, result_timeout=15)
        submission_returned = True
        have_res_sent = hasattr(res, 'sent')
        res_sent = getattr(res, 'sent', None)
        seq = getattr(res, 'seq', None)
        bridge_status = str(getattr(res, 'status', '') or 'UNKNOWN')
        detail = str(getattr(res, 'detail', '') or getattr(res, 'line', '') or '')[:300]
        line_text = str(getattr(res, 'line', '') or '')
        accepted, bridge_unknown = _bridge_fields(res)
        if _bridge_rejected(res):
            status, evidence = 'rejected', f'bridge rejected: {line_text or bridge_status}'
        elif bridge_unknown:
            status, evidence = 'unknown', f'bridge outcome {bridge_status}: {detail or line_text}'
        else:
            try:
                st = agent.state(timeout=10)
            except Exception as exc:
                st = {}
                evidence = evidence or f'no after-state observation ({type(exc).__name__})'
            if not before:
                status = 'unknown'
                evidence = evidence or 'before-state observation missing'
            elif not st:
                status = 'unknown'
                evidence = evidence or 'after-state observation missing'
            else:
                status, evidence = _verify_effect(cmd, args, before, st)
                # The bridge refreshes town/objects JSON on a 2 s "heavy" tick, so a verdict
                # based on those views can be stale in *both* directions for a moment:
                #   submitted -> completed once the effect lands;
                #   rejected  -> completed/rejected once the view is fresh (observation-based
                #                rejection only; a bridge REJECTED/ERR stays terminal above).
                # Never retry a bridge rejection and never turn rejection into success without
                # an explicit fresh observation.
                # This branch only runs when the bridge did NOT reject/unknown the command
                # (those two handled above are terminal), so observation-based rejected may be
                # a stale 2 s heavy view and deserves the retry window.
                bridge_rejected = False
                slow = cmd in _SLOW_VERIFY_ACTIONS
                max_attempts = _SLOW_RETRIES if slow else _ACTION_RETRIES
                retry_sleep = _SLOW_RETRY_SLEEP if slow else _ACTION_RETRY_SLEEP
                attempts = 0
                observations = 1          # the after-state read above is one observation
                while status in ('submitted', 'rejected') and attempts < max_attempts:
                    attempts += 1
                    if retry_sleep:
                        time.sleep(retry_sleep)
                    try:
                        st = agent.state(timeout=10)
                    except Exception:
                        # The client can still be settling right after a start/turn change;
                        # a missing observation must not freeze an earlier "rejected" verdict.
                        time.sleep(0.3)
                        continue
                    observations += 1
                    next_status, next_evidence = _verify_effect(cmd, args, before, st)
                    if next_status == 'completed':
                        status, evidence = next_status, next_evidence
                        break
                    if next_status == 'unknown':
                        status, evidence = next_status, next_evidence
                        break
                    if next_status == 'rejected' and bridge_rejected:
                        break
                    evidence = next_evidence
                    status = next_status
                if status == 'rejected' and observations == 0:
                    status = 'unknown'
                    evidence = 'verification observation unavailable after the action'
                    st = {}
    except Exception as exc:
        status = 'unknown'
        evidence = f'{type(exc).__name__}: {exc}'
    if cmd in ('open_hero', 'open_town', 'open_mage_guild', 'open_hero_exchange') \
            and status == 'submitted':
        # UI post-conditions have no state.json diff: verify the real client window through a
        # read-only ui_tree dump.  The window is deliberately left open (for inspection and the
        # recording); closing is the caller's job (`close_window`).  A bridge REJECTED/ERR reply
        # is terminal and stays untouched above.
        wanted = {'open_hero': 'CHeroWindow', 'open_town': 'CCastleInterface',
                  'open_mage_guild': 'CMageGuildScreen',
                  'open_hero_exchange': 'CExchangeWindow'}[cmd]
        status, evidence = _verify_open_window(cmd, wanted)
    if cmd == 'recruit_hero' and status == 'submitted':
        # Tavern UI automation is timing sensitive: the hire packet may be lost while the town
        # screen is still closing.  Retry once, but only when neither payment nor a new hero was
        # observed (never duplicate a hire that may already have been paid).
        def _hero_names(snapshot: dict) -> set:
            return {str(hero.get('name')) for hero in (snapshot or {}).get('heroes') or []
                    if isinstance(hero, dict) and hero.get('name')}

        def _gold_of(snapshot: dict):
            value = ((snapshot or {}).get('resources') or {}).get('gold')
            return int(value) if isinstance(value, (int, float)) else None

        gold_before = _gold_of(before)
        gold_now = _gold_of(st)
        hired = bool(_hero_names(st) - _hero_names(before))
        paid = (gold_before is not None and gold_now is not None and gold_now < gold_before)
        if not hired and not paid:
            town_idx = args.get('town', 0)
            hero_idx = args.get('index', 0)
            try:
                retry = agent.execute(f'recruit_hero {town_idx} {hero_idx}', verify=None,
                                      result_timeout=15)
                retry_seq = getattr(retry, 'seq', None)
                deadline = time.time() + _RECRUIT_HERO_RETRY_WAIT
                st = {}
                while time.time() < deadline:
                    try:
                        st = agent.state(timeout=10)
                    except Exception:
                        st = {}
                    hired = bool(_hero_names(st) - _hero_names(before))
                    gold_now = _gold_of(st)
                    paid = (gold_before is not None and gold_now is not None
                            and gold_now < gold_before)
                    if hired or paid:
                        break
                    time.sleep(_RECRUIT_HERO_RETRY_SLEEP)
                if hired:
                    status = 'completed'
                    evidence = f'new hero observed after retry (seq={retry_seq})'
                elif paid:
                    status = 'submitted'
                    evidence = (f'gold spent after retry ({gold_before}->{gold_now}) but the new '
                                f'hero is not observable yet (seq={retry_seq})')
                else:
                    status = 'submitted'
                    evidence = ('recruit_hero accepted twice but neither a new hero nor a gold '
                                'change was observed (tavern UI may need a manual confirmation)')
            except Exception as exc:  # noqa: BLE001 - report, never crash the action
                evidence = f'{evidence} | retry failed: {type(exc).__name__}: {exc}'
    if cmd == 'confirm_deployment' and status != 'completed':
        battle_now = ((st or {}).get('battle') or {})
        if battle_now.get('active') and battle_now.get('active_stack') == -1:
            evidence = (f'{evidence} | deployment still waiting: use battle_start() '
                        f'(clicks the battle-window start button)')
    decisions: list[str] = []
    try:
        if st:
            decisions = list(dict.fromkeys(
                str(point.get('type')) for point in _decision_bundle(st) if point.get('type')))
    except Exception:
        decisions = []
    battle = (st.get('battle') or {}) if st else {}
    summary = None
    if battle.get('active'):
        stacks = [stack for stack in battle.get('stacks') or [] if isinstance(stack, dict)]
        mine = battle.get('my_side')

        def _stack_count(stack: dict) -> int:
            try:
                return int(stack.get('count') or 0)
            except (TypeError, ValueError):
                return 0

        summary = {'active': battle.get('active_stack'), 'my_side': mine,
                   'ours': sum(_stack_count(stack) for stack in stacks
                               if stack.get('side') == mine),
                   'enemies': [{'id': stack.get('id'), 'count': stack.get('count'),
                                'hex': stack.get('hex')}
                               for stack in stacks if stack.get('side') != mine]}
    # N1 (GPT6 B0.7.2 review): "execute returned" alone is not proof of submission.  The
    # driver explicitly classifies NOT_SENT (known pre-write failure) as sent=False and an
    # open-but-write-failed submit as sent=None.  Keep three states; only fall back to the
    # bridge status when the result has no explicit classification.
    if submission_returned:
        if have_res_sent and (isinstance(res_sent, bool) or res_sent is None):
            sent_value = res_sent
        elif bridge_status == 'NOT_SENT' and seq in (0, None):
            sent_value = False
        else:
            sent_value = True
    elif submission_attempted:
        sent_value = None
    else:
        sent_value = False
    if status == 'unknown' and sent_value is not False and (
            submission_attempted or seq is not None
            or bridge_status not in ('NOT_SENT', '', None)):
        # The command may have reached the engine but its outcome is not observable.  Block
        # further mutations until the caller inspects the game and closes this explicitly.
        _set_unresolved({'action': cmd, 'args': args, 'action_id': action_id,
                         'request_id': request, 'seq': seq, 'status': status,
                         'evidence': evidence, 'bridge_status': bridge_status,
                         'submission_attempted': submission_attempted,
                         'submission_returned': submission_returned,
                         'sent': sent_value,
                         'ts': time.time(), 'run_id': run['run_id'],
                         'branch_id': run['branch_id']})
        _overlay('event', f'未决动作 {cmd}（unknown）：后续动作已阻塞，需 resolve_unresolved')
    result = {'ok': status == 'completed', 'accepted': bool(accepted),
              'action_id': action_id, 'request_id': request, 'seq': seq,
              'retry_seq': retry_seq,
              'bridge_status': bridge_status, 'status': status, 'evidence': evidence,
              'detail': detail, 'bridge_line': line_text[:300],
              'decisions': decisions, 'battle': summary, 'sent': sent_value}
    _ledger({'action': cmd, 'args': args, 'seq': seq, 'retry_seq': retry_seq,
             'bridge_status': bridge_status,
             'status': status, 'accepted': bool(accepted), 'evidence': evidence,
             'sent': sent_value,
             'action_id': action_id, 'request_id': request, 'run_id': run['run_id'],
             'branch_id': run['branch_id'], 'detail': detail})
    if request:
        _index_finish(request, arg_key, result)
    _overlay('action', f"{cmd} {json.dumps(args, ensure_ascii=False)} -> {status}")
    for kind in decisions:
        if kind in ('battle_started', 'battle_ended', 'query_opened', 'game_over',
                    'level_up', 'town_screen_opened'):
            _overlay('event', kind)
    if battle.get('active') and summary:
        enemy = ', '.join(f"{item['count']}@{item['hex']}" for item in summary['enemies'])
        _overlay('result', f"战斗 seq={seq} 我方 {summary['ours']} vs {enemy}")
    return result


def _battle_result(st: dict | None) -> dict | None:
    """Validated battle outcome published by the bridge (winner / result / casualties)."""
    result = ((st or {}).get('battle_result') or {})
    if not isinstance(result, dict) or not result.get('valid'):
        return None
    return result


def _battle_summary(st: dict) -> dict | None:
    battle = (st.get('battle') or {}) if st else {}
    if not battle.get('active'):
        return None
    stacks = [stack for stack in battle.get('stacks') or [] if isinstance(stack, dict)]
    mine = battle.get('my_side')

    def _count(stack: dict) -> int:
        try:
            return int(stack.get('count') or 0)
        except (TypeError, ValueError):
            return 0

    return {'active': battle.get('active_stack'), 'my_side': mine,
            'ours': sum(_count(stack) for stack in stacks if stack.get('side') == mine),
            'enemies': [{'id': stack.get('id'), 'count': stack.get('count'),
                         'hex': stack.get('hex')}
                        for stack in stacks if stack.get('side') != mine]}


def _order_status(res) -> tuple[str, str]:
    """Map one bridge order reply to (completed/safe status, evidence)."""
    if _bridge_rejected(res):
        line = str(getattr(res, 'line', '') or '')
        if 'not_my_turn' in line:
            return 'rejected', 'not_my_turn'
        return 'rejected', f'bridge rejected: {line or getattr(res, "status", "")}'[:200]
    if str(getattr(res, 'status', '') or '').upper() in ('UNKNOWN', 'NOT_SENT'):
        return 'unknown', f'bridge outcome {getattr(res, "status", "UNKNOWN")}'
    return 'submitted', 'bridge accepted'


_BATTLE_ROUND_DEADLINE = 22.0
_BATTLE_ROUND_WAIT = 18.0   # max wait for the enemy AI to finish a round


def _battle_round_record(round_id: str, target, orders: list, status: str, unknown: int,
                         interrupted, run: dict) -> None:
    """R7: one durable record per battle_round call plus a per-order ledger trail."""
    record = {'round_id': round_id, 'target': target, 'status': status,
              'unknown': unknown, 'orders': orders, 'interrupted': interrupted,
              'run_id': run.get('run_id'), 'branch_id': run.get('branch_id'),
              'epoch': run.get('epoch'), 'ts': time.strftime('%Y-%m-%d %H:%M:%S')}
    try:
        _atomic_write_json(_dir() / 'last_battle_round.json', record)
    except Exception:  # noqa: BLE001 - evidence must not break the battle loop
        pass
    _ledger({'action': 'battle_round', 'args': {'target': target}, 'round_id': round_id,
             'status': status, 'unknown': unknown, 'orders': orders,
             'interrupted': interrupted, 'evidence': f'{len(orders)} order(s), {unknown} unknown',
             'run_id': run.get('run_id'), 'branch_id': run.get('branch_id'),
             'epoch': run.get('epoch')})


def _enemy_hex(enemies: list, target_id: int):
    """Map position of one enemy stack from the battle view (None when unknown)."""
    for enemy in enemies or []:
        if not isinstance(enemy, dict):
            continue
        if enemy.get('id') == target_id:
            hex_pos = enemy.get('hex')
            if isinstance(hex_pos, (list, tuple)) and len(hex_pos) >= 2:
                try:
                    return int(hex_pos[0]), int(hex_pos[1])
                except (TypeError, ValueError):
                    return None
    return None


def _best_move_hex(move_hexes, target_hex):
    """Closest reachable hex to `target_hex` (ties resolved deterministically)."""
    if not target_hex:
        return None
    best, best_dist = None, None
    for entry in move_hexes or []:
        if not isinstance(entry, (list, tuple)) or len(entry) < 2:
            continue
        try:
            hx, hy = int(entry[0]), int(entry[1])
        except (TypeError, ValueError):
            continue
        dist = (hx - target_hex[0]) ** 2 + (hy - target_hex[1]) ** 2
        if best_dist is None or dist < best_dist or (dist == best_dist and (hx, hy) < best):
            best, best_dist = (hx, hy), dist
    return best


def _claim_battle_settlement(st: dict | None, agent, run: dict,
                             call_floor_ms: int | None) -> dict | None:
    """Deliver the latest result once for this engine and branch, regardless of polling delay."""
    result = _battle_result(st)
    if not result or result.get('valid') is not True:
        return None
    ts = result.get('ts')
    if type(ts) is not int or ts <= 0 or ts > time.time() * 1000 + 50:
        return None

    session = getattr(agent, 'session', None)
    sid = getattr(session, 'session_id', '')
    observed_sid = st.get('session_id')
    if sid and observed_sid and sid != observed_sid:
        return None
    sid = sid or observed_sid or ''
    engine = _json_load(_dir() / 'state_epoch.json', {})
    floors = [int(start * 1000) for start in (engine.get('started_at'),
              getattr(session, 'client_create_time', None)) if type(start) in (float, int)]
    if isinstance(sid, str) and re.fullmatch(r's[0-9]{1,16}', sid):
        floors.append(int(sid[1:]))  # AgentBridge sessionId is the engine's wall clock at start.
    # A load advances the timeline even if the client PID and session id stay the same.
    # A lazily created run.json can postdate the engine, so prefer its proven start above.
    if run.get('epoch') or not floors:
        floors.append(int(run['epoch_started_at'] * 1000))
    if ts < max(floors):
        return None

    scope = {'run_id': run['run_id'], 'branch_id': run.get('branch_id'),
             'epoch': run.get('epoch'), 'session_id': sid}
    path = _dir() / 'battle_settlement.json'
    with recording_lock_guard(path, wait=True):
        previous = _json_load(path, {})
        if (previous.get('scope') == scope and type(previous.get('ts')) is int
                and ts <= previous['ts']):
            return None
        # An older result retained during a later battle is superseded for subsequent polls.
        _write_durable_json(path, {'scope': scope, 'ts': ts})
    if call_floor_ms is not None and ts < call_floor_ms:
        return None
    return result


def _battle_finished_error(exc: BaseException) -> bool:
    """True only for the bridge's explicit normal end-of-battle state (``in_game=false``).

    ``StaleStateError`` covers several unrelated conditions (unreadable state.json, an
    expired snapshot, a session mismatch, a dead client).  Treating every one of them as
    "battle ended" turned a lost observation into a reported completion - the audit's
    ``StaleStateError('state.json unreadable')`` injection came back as
    ``ok=true, completed=1`` with a fabricated ``in_game=false`` evidence line.  Only the
    normal end message qualifies as a finished battle; everything else stays an unknown
    observation.
    """
    return 'in_game=false' in str(exc).lower()


def _read_battle_actions(agent) -> dict:
    """Run the read-only battle_actions command and parse the bridge's legal-action dump."""
    try:
        result = agent.execute('battle_actions', verify=None, result_timeout=10)
    except Exception:  # noqa: BLE001 - a missing dump only disables the fallback
        return {}
    if _bridge_rejected(result):
        return {}
    if str(getattr(result, 'status', '') or '').upper() in ('UNKNOWN', 'NOT_SENT'):
        return {}
    try:
        return json.loads((_dir() / 'battle_actions.json').read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return {}


@mcp.tool()
@_serialized_mutation('battle_round')
def battle_round(target: int | None = None, allow_auto_answer: bool = False,
                 allow_auto_enter: bool = False, allow_retarget: bool = False,
                 allow_move: bool = True, allow_defend: bool = True,
                 rounds: int = 1, thought: str | None = None,
                 require_reachable: bool = False) -> dict:
    """Let the model lead battle rounds: it picks `target`; the tool issues the matching order for
    every friendly stack that still has to act, and finishes the whole round without stopping on
    unreachable stacks.

    Fallbacks (all opt-out): when the chosen target cannot be attacked, the stack is sent to the
    reachable hex closest to that target (`allow_move`); when no move is available (war machines
    such as the ballista / ammo cart / first aid tent) the stack defends (`allow_defend`).  These
    are moves toward the SAME target - never a silent retarget.  With `allow_retarget=True` the
    tool first reads the bridge's legal-action dump and attacks a legal target directly (no blind
    rejected attacks), which is the explicit retarget opt-in.

    Transient bridge races (`not_my_turn` while the after-state is still catching up) are retried a
    few times instead of ending the round.

    `rounds` (1..10) plays that many consecutive friendly rounds in one call; the tool waits for
    the enemy AI between rounds and stops early on any interrupt/deadline.

    For an LLM-driven battle where thoughts/reactions matter, pass **rounds=1**: one call acts
    until the enemy takes over, so the caller sees the enemy's turn (including area spells and
    casualties) before deciding the next action.  Larger values batch several rounds inside one
    call; enemy actions in the middle then cannot be reacted to until the call returns (this is
    why a rounds=5 call once ended in a silent defeat).

    require_reachable=True checks every acting stack against a fresh engine query. If the
    requested focus is unavailable, return control with the alternatives before issuing an
    attack, move or defend. The caller can explicitly choose a new target or an approach.

    Safety defaults are unchanged: it does NOT answer a query, does NOT auto-enter deployment and
    does NOT silently retarget; reaching such a decision point stops with status='interrupted'.
    ok is True only when at least one order was VERIFIED and no order ended up unknown.

    thought: 2-5 sentences of detailed Chinese reasoning for the recording's large "思考" panel
    *before* the round runs.  Like game_act(thought=...), it is written to <state>/overlay.jsonl;
    the scripted batch harness cannot produce real LLM reasoning, so a scripted long test shows an
    empty 思考 panel unless the agent passes thought= on every call (or uses game_note).
    """
    if isinstance(target, bool) or (target is not None and not isinstance(target, int)):
        return {'ok': False, 'error': 'target must be an integer stack id', 'sent': False}
    if isinstance(rounds, bool) or not isinstance(rounds, int) or not 1 <= rounds <= 10:
        return {'ok': False, 'error': 'rounds must be an integer between 1 and 10', 'sent': False}
    try:
        _require_lease()
    except RuntimeError as exc:
        return {'ok': False, 'error': str(exc)}
    unresolved_error = _unresolved_error()
    if unresolved_error is not None:
        return {'ok': False, 'error': unresolved_error['error'], 'sent': False,
                'unresolved': unresolved_error.get('unresolved'),
                'hint': unresolved_error.get('hint')}
    agent = _agent()
    run = _run_identity()
    thought_text = (thought or '').strip() if isinstance(thought, str) else ''
    if len(thought_text) > 500:
        thought_text = thought_text[:500]
    if thought_text:
        _overlay('thought', thought_text)
    round_guard = uuid.uuid4().hex[:12]
    call_started_ms = time.time() * 1000.0
    acted: set = set()
    orders: list = []
    completed = 0
    unknown = 0
    landed_count = 0
    moves = 0
    defends = 0
    transient_retries = 0
    interrupted = None
    battle_over = False
    saw_active_battle = False
    closing_on_entry = False
    ended_state = None
    rounds_played = 0
    # Only used for agent-driven calls (thought provided): if a single battle_round(rounds=N)
    # call swallows a large portion of our army (e.g. an enemy area spell between our turns),
    # stop and hand control back so the caller can write a reaction instead of silently
    # continuing for the remaining rounds.  Scripted calls without a thought are unchanged.
    baseline_ours = None
    deadline = time.time() + min(_BATTLE_ROUND_DEADLINE * rounds, 120.0)
    stall_since = None

    def _awaiting_settlement(battle):
        # VCMI removes dead stacks before closing the battle UI. During that interval
        # active_stack can even be -1 (normally deployment). Stop issuing orders, but
        # leave the outcome entirely to _claim_battle_settlement below.
        stacks = battle.get('stacks')
        # The last hit may have happened between calls. Keep round-zero deployment
        # handling intact until a combat round or an actual order has been observed.
        if not isinstance(stacks, list) or (not orders and not battle.get('round')):
            return False
        return not {0, 1}.issubset(stack.get('side') for stack in stacks
                                   if isinstance(stack, dict))

    def _verify_landed(result, before_signature):
        """Poll the after-state briefly; report completed only when the battle really changed.

        Returns (result, status, evidence, ended).  ``ended`` is True only for the explicit
        normal ``in_game=false`` end, so the caller can still collect this battle's settlement
        even when the loop exits before it observes the finished state itself.
        """
        after_lost = False
        after_state = {}
        for attempt in range(4):
            try:
                after_state = agent.state(timeout=10)
            except Exception as exc:  # noqa: BLE001
                if _battle_finished_error(exc):
                    # The last order ended the battle; the state file is replaced by the
                    # explicit in_game=false snapshot by design.
                    return result, 'completed', 'battle ended (state in_game=false)', True
                after_state = {}
                after_lost = True
                break
            # An empty/partial JSON object is a lost observation, not a battle-state change
            # (review 2026-12-03: {} was read as a completed order with no settlement).
            if not isinstance(after_state, dict) or not after_state or 'battle' not in after_state:
                after_lost = True
                break
            after_battle = (after_state.get('battle') or {}) if after_state else {}
            after_signature = _battle_signature(after_battle)
            if before_signature is not None and after_signature != before_signature:
                return (result, 'completed',
                        'battle state changed (active stack / stack count / hex)', False)
            if attempt < 3:
                time.sleep(0.3)
        if after_lost:
            # The order may or may not have landed; never report a completion that was not seen.
            return result, 'unknown', 'after-state observation failed; battle outcome unknown', False
        return result, 'submitted', 'bridge accepted; no observable battle change yet', False

    while rounds_played < rounds and interrupted is None and not battle_over:
        round_done = False
        stall_since = None
        while time.time() < deadline:
            try:
                st = agent.state(timeout=10)
            except Exception as exc:  # noqa: BLE001
                if _battle_finished_error(exc):
                    battle_over = True
                    break
                interrupted = {'reason': 'state_error',
                               'error': f'{type(exc).__name__}: {exc}'}
                break
            battle = st.get('battle') or {}
            closing = _awaiting_settlement(battle)
            if not saw_active_battle and battle.get('active') and closing:
                # BattleOnly has a single settlement. The UI may still be closing
                # when the caller first polls after the opponent's final attack.
                closing_on_entry = getattr(getattr(agent, 'session', None), 'map_name', None) == 'BattleOnly'
            if battle.get('active'):
                saw_active_battle = True
            if not battle.get('active') or closing:
                ended_state = st
                battle_over = True
                break
            if thought_text:
                stacks_now = [stack for stack in battle.get('stacks') or []
                              if isinstance(stack, dict)]
                ours_now = sum(int(stack.get('count') or 0) for stack in stacks_now
                               if stack.get('side') == battle.get('my_side'))
                if baseline_ours is None:
                    baseline_ours = ours_now
                elif baseline_ours and ours_now <= baseline_ours * 0.65:
                    interrupted = {'reason': 'heavy_loss', 'ours_before': baseline_ours,
                                   'ours_after': ours_now,
                                   'detail': '我方在本次调用内损失超过 35%，返回控制以便反应'}
                    _overlay('event', f'⚠ 我方 {baseline_ours} → {ours_now}（重损，返回控制）')
                    break
            if st.get('query'):
                if not allow_auto_answer:
                    interrupted = {'reason': 'query_opened', 'query': st.get('query')}
                    break
                agent.execute('answer 0', verify=None, result_timeout=10)
                time.sleep(0.4)
                continue
            if battle.get('active_stack') == -1:
                if not allow_auto_enter:
                    interrupted = {'reason': 'deployment'}
                    break
                agent.execute('key return', verify=None, result_timeout=10)
                time.sleep(0.6)
                continue
            mine = battle.get('my_side')
            active_id = battle.get('active_stack')
            stacks = [stack for stack in battle.get('stacks') or [] if isinstance(stack, dict)]
            active = [stack for stack in stacks if stack.get('id') == active_id]
            if not active or active[0].get('side') != mine:
                round_done = True
                break
            if active_id in acted:
                # The stack already acted but is still active (animation / closing window).
                if stall_since is None:
                    stall_since = time.time()
                elif time.time() - stall_since > 1.5:
                    # The order already landed but the active stack did not advance within the
                    # grace window (slow animation).  End this round gracefully instead of
                    # reporting an execution error; the caller can re-observe the battle.
                    round_done = True
                    break
                time.sleep(0.2)
                continue
            stall_since = None
            enemies = [stack for stack in stacks if stack.get('side') != mine]
            if not enemies:
                round_done = True
                break
            usable = [enemy.get('id') for enemy in enemies]
            if target in usable:
                chosen = target
            elif allow_retarget and not require_reachable:
                chosen = max(enemies, key=lambda stack: int(stack.get('count') or 0)).get('id')
            else:
                interrupted = {'reason': 'retarget_required', 'target': target,
                               'enemy_ids': usable}
                break
            before_signature = _battle_signature(battle)
            action = 'attack'
            result = None
            order_status, order_evidence = 'rejected', 'no_action_attempted'
            landed = False
            hex_used = None
            actions: dict = {}
            # Retarget opt-in: read the legal-action dump first so a legal target is attacked
            # directly (one read-only query) instead of sending N blind rejected attacks.
            chosen_attack = chosen
            legal_targets = []
            if require_reachable or allow_retarget:
                if require_reachable:
                    try:
                        with _battle_actions_transaction():
                            actions = _battle_actions_query(agent)
                    except RuntimeError as exc:
                        interrupted = {'reason': 'actions_unavailable', 'error': str(exc)}
                        break
                    if not actions.get('ok'):
                        interrupted = {'reason': 'actions_unavailable', 'detail': actions}
                        break
                    if not actions.get('mine') or actions.get('active') != active_id:
                        interrupted = {'reason': 'actor_changed', 'stack': active_id}
                        break
                else:
                    actions = _read_battle_actions(agent)
                for entry in actions.get('targets') or []:
                    if not isinstance(entry, dict):
                        continue
                    if entry.get('can_melee') or entry.get('walk') or entry.get('can_shoot'):
                        legal_targets.append(entry)
                preferred = next((entry for entry in legal_targets
                                  if entry.get('id') == chosen), None)
                if preferred is not None:
                    chosen_attack = chosen
                elif require_reachable:
                    interrupted = {'reason': 'focus_unreachable', 'stack': active_id,
                                   'target': chosen, 'reachable': [entry['id'] for entry in legal_targets]}
                    break
                elif legal_targets:
                    chosen_attack = max(legal_targets,
                                        key=lambda entry: int(entry.get('count') or 0)).get('id')
                else:
                    chosen_attack = None
            if chosen_attack is not None:
                try:
                    result = agent.execute(f'battle_attack {chosen_attack}', verify=None,
                                           result_timeout=10)
                except Exception as exc:  # noqa: BLE001
                    interrupted = {'reason': 'bridge_error',
                                   'error': f'{type(exc).__name__}: {exc}'}
                    break
                order_status, order_evidence = _order_status(result)
                landed = order_status in ('submitted', 'completed')
                if landed:
                    chosen = chosen_attack
            if not landed and order_status == 'rejected' and order_evidence == 'not_my_turn':
                # Transient state race: the bridge still thought another stack was active.
                transient_retries += 1
                if transient_retries > 4:
                    interrupted = {'reason': 'not_my_turn', 'stack': active_id}
                    break
                time.sleep(0.4)
                continue
            if not require_reachable and not landed and order_status == 'rejected' and allow_move:
                if not actions:
                    actions = _read_battle_actions(agent)
                best = _best_move_hex(actions.get('move_hexes'), _enemy_hex(enemies, chosen))
                if best is not None:
                    try:
                        move_result = agent.execute(f'battle_move {best[0]} {best[1]}',
                                                    verify=None, result_timeout=10)
                    except Exception as exc:  # noqa: BLE001
                        interrupted = {'reason': 'bridge_error',
                                       'error': f'{type(exc).__name__}: {exc}'}
                        break
                    move_status, move_evidence = _order_status(move_result)
                    if move_status in ('submitted', 'completed'):
                        result, order_status, order_evidence = (move_result, move_status,
                                                                move_evidence)
                        action, landed, hex_used = 'move', True, best
                    elif move_status == 'unknown':
                        # The move may already have executed.  Record the MOVE as unknown and
                        # hand control back: appending a defend order here would hide a command
                        # that may have landed and the round would look clean (P1-3).
                        result, order_status, order_evidence = (move_result, 'unknown',
                                                                move_evidence)
                        action, landed, hex_used = 'move', False, best
                    elif move_status == 'rejected' and move_evidence == 'not_my_turn':
                        transient_retries += 1
                        if transient_retries > 4:
                            interrupted = {'reason': 'not_my_turn', 'stack': active_id}
                            break
                        time.sleep(0.4)
                        continue
            if not require_reachable and not landed and order_status == 'rejected' and allow_defend:
                # War machines (ballista / ammo cart / first aid tent) cannot attack or move on
                # their own turn; defending is the legal pass and lets the round continue.
                try:
                    defend_result = agent.execute('battle_defend', verify=None,
                                                  result_timeout=10)
                except Exception as exc:  # noqa: BLE001
                    interrupted = {'reason': 'bridge_error',
                                   'error': f'{type(exc).__name__}: {exc}'}
                    break
                defend_status, defend_evidence = _order_status(defend_result)
                if defend_status in ('submitted', 'completed'):
                    result, order_status, order_evidence = (defend_result, defend_status,
                                                            defend_evidence)
                    action, landed = 'defend', True
                elif defend_status == 'unknown':
                    # Same rule as the move fallback: never continue past an indeterminate order.
                    result, order_status, order_evidence = (defend_result, 'unknown',
                                                            defend_evidence)
                    action, landed = 'defend', False
                elif defend_status == 'rejected' and defend_evidence == 'not_my_turn':
                    transient_retries += 1
                    if transient_retries > 4:
                        interrupted = {'reason': 'not_my_turn', 'stack': active_id}
                        break
                    time.sleep(0.4)
                    continue
            bridge_accepted = landed
            if landed:
                result, order_status, order_evidence, ended_now = _verify_landed(
                    result, before_signature)
                if ended_now:
                    battle_over = True
                # The verifier may downgrade an accepted order to unknown (unreadable/stale
                # after-state).  Bookkeeping must follow the verified status: the old code kept
                # `landed=True`, so the order was counted as accepted while the `unknown`
                # counter stayed 0 and `ok` could still be true (audit P1-2).
                landed = order_status in ('submitted', 'completed')
            rejected_interrupt = None
            if not landed:
                rejected_interrupt = {
                    'reason': ('attack_not_legal' if 'cannot_' in order_evidence
                               else 'order_rejected'),
                    'stack': active_id, 'target': chosen, 'detail': order_evidence,
                    'hint': ('call battle_actions() for legal targets/moves, then use '
                             'battle_approach/battle_move/battle_wait/battle_defend explicitly'),
                }
            ledger_action = {'attack': 'battle_attack', 'move': 'battle_move',
                             'defend': 'battle_defend'}[action]
            order_record = {'stack': active_id, 'action': action, 'target': chosen,
                            'status': order_status,
                            'seq': getattr(result, 'seq', None) if result is not None else None,
                            'evidence': order_evidence,
                            'line': str(getattr(result, 'line', '') or '')[:120]}
            if hex_used is not None:
                order_record['hex'] = list(hex_used)
            orders.append(order_record)
            _ledger({'action': ledger_action,
                     'args': {'stack': active_id, 'target': chosen, 'round_id': round_guard},
                     'seq': order_record['seq'], 'accepted': bool(bridge_accepted),
                     'status': order_status, 'evidence': order_evidence,
                     'run_id': run['run_id'], 'branch_id': run['branch_id'],
                     'epoch': run.get('epoch')})
            if landed:
                acted.add(active_id)
                transient_retries = 0
                if order_status == 'completed':
                    completed += 1
                landed_count += 1
                if action == 'move':
                    moves += 1
                elif action == 'defend':
                    defends += 1
            elif order_status == 'unknown':
                unknown += 1
            if order_status == 'unknown':
                interrupted = {'reason': 'order_unknown', 'stack': active_id,
                               'target': chosen, 'seq': order_record['seq'],
                               'round_id': round_guard, 'order_action': action}
                unresolved_entry = {'action': 'battle_round', 'args': {'target': target},
                                    'action_id': round_guard, 'request_id': None,
                                    'seq': order_record['seq'], 'status': 'unknown',
                                    'evidence': order_evidence, 'ts': time.time(),
                                    'run_id': run['run_id'], 'branch_id': run['branch_id'],
                                    'stack': active_id, 'order_action': action,
                                    'order_target': chosen}
                if hex_used is not None:
                    unresolved_entry['order_hex'] = list(hex_used)
                _set_unresolved(unresolved_entry)
                _overlay('event', '未决战斗命令（unknown）：后续动作已阻塞，需 resolve_unresolved')
            _overlay('action', f'{ledger_action} {chosen} -> {order_status}')
            if thought_text:
                # 2026-11-24: the recording panel used to show the reasoning only once per
                # battle_round() call (up to 5 rounds), which looked frozen.  Re-emit the
                # LLM's thought with a compact step marker after every issued order so the
                # 思考 panel visibly advances step by step.
                _overlay('thought', f'{thought_text}  ·  第{len(orders)}步 {active_id} {action}')
            if battle_over:
                # The last verified order finished the battle; collect this battle's settlement
                # in the epilogue instead of issuing more orders.
                break
            if interrupted is not None:
                break
            if rejected_interrupt is not None:
                interrupted = rejected_interrupt
                break
            time.sleep(0.2)
        if interrupted is not None or battle_over:
            break
        if not round_done and not acted:
            # Nothing was acted in this inner pass (e.g. the battle ended in between).
            break
        rounds_played += 1
        if rounds_played >= rounds:
            break
        # Wait for the next friendly round (the enemy AI still has to act).
        acted = set()
        next_ready = False
        wait_deadline = min(deadline, time.time() + _BATTLE_ROUND_WAIT)
        while time.time() < wait_deadline:
            try:
                st = agent.state(timeout=10)
            except Exception as exc:  # noqa: BLE001
                if _battle_finished_error(exc):
                    # The battle ended while waiting for the next friendly round.
                    battle_over = True
                    break
                interrupted = {'reason': 'state_error', 'error': 'state lost while waiting'}
                break
            battle = st.get('battle') or {}
            if battle.get('active'):
                saw_active_battle = True
            if not battle.get('active') or _awaiting_settlement(battle):
                ended_state = st
                battle_over = True
                break
            if st.get('query'):
                if not allow_auto_answer:
                    interrupted = {'reason': 'query_opened', 'query': st.get('query')}
                    break
                agent.execute('answer 0', verify=None, result_timeout=10)
                time.sleep(0.4)
                continue
            if battle.get('active_stack') == -1:
                interrupted = {'reason': 'deployment'}
                break
            active_id = battle.get('active_stack')
            mine = battle.get('my_side')
            stacks = [stack for stack in battle.get('stacks') or [] if isinstance(stack, dict)]
            active = [stack for stack in stacks if stack.get('id') == active_id]
            if active and active[0].get('side') == mine:
                next_ready = True
                break
            time.sleep(0.3)
        if interrupted is not None or battle_over:
            break
        if not next_ready:
            interrupted = {'reason': 'next_round_timeout'}
            break
    # In a single-round call the enemy can land the final blow after the handoff.
    # Include this last observation in the same freshness and deduplication path.
    try:
        st = agent.state(timeout=1 if battle_over else 10)
        final_battle = st.get('battle')
        if (saw_active_battle and interrupted is None and isinstance(final_battle, dict)
                and (final_battle.get('active') is False or _awaiting_settlement(final_battle))):
            battle_over = True
            if not _battle_result(ended_state):
                ended_state = st
        if st:
            _record_events(st)
    except Exception as exc:  # noqa: BLE001
        if interrupted is None and _battle_finished_error(exc):
            battle_over = True
        st = {}
    battle_outcome = None
    if battle_over:
        # An adventure battle can end with a perfectly valid in-game snapshot. A battle-only
        # client instead publishes its settlement in raw_state after its callback disappears.
        attempts = 12 if saw_active_battle else 1
        for attempt in range(attempts):
            raw = ended_state if attempt == 0 else None
            if not _battle_result(raw):
                try:
                    raw = agent.raw_state(timeout=1.0)
                except Exception:  # noqa: BLE001 - unreadable settlement is not a victory/defeat
                    raw = None
            battle_outcome = _claim_battle_settlement(
                raw, agent, run, int(call_started_ms) if saw_active_battle and not closing_on_entry else None)
            if battle_outcome or attempt + 1 == attempts:
                break
            time.sleep(0.2)
    result = {'ok': completed > 0 and unknown == 0 and interrupted is None, 'orders': orders,
              'accepted_orders': landed_count,
              'completed': completed, 'unknown': unknown, 'moves': moves, 'defends': defends,
              'transient_retries': transient_retries,
              'rounds_played': rounds_played,
              'thought': thought_text or None,
              'battle': None if battle_outcome else _battle_summary(st)}
    if battle_outcome:
        result['battle_result'] = battle_outcome
        result['outcome'] = battle_outcome.get('outcome')
        # Overlay the outcome once per battle (the panel footer and result list show it).
        global _LAST_BATTLE_RESULT_TS
        ts = battle_outcome.get('ts')
        if ts != _LAST_BATTLE_RESULT_TS:
            _LAST_BATTLE_RESULT_TS = ts
            won = bool(battle_outcome.get('we_won'))
            label = '胜利' if won else ('平局' if battle_outcome.get('outcome') == 'draw' else '失败')
            _overlay('result', f"战斗结果：{label}（winner={battle_outcome.get('winner')}, "
                               f"my_side={battle_outcome.get('my_side')}, "
                               f"result={battle_outcome.get('result_name')}, "
                               f"损失 att={battle_outcome.get('attacker_losses')} "
                               f"def={battle_outcome.get('defender_losses')}）")
            _overlay('game_over', f"战斗结束：{label}")
    if interrupted is not None:
        result.update({'status': 'interrupted', 'reason': interrupted.get('reason'),
                       'interrupt': interrupted, 'ok': False})
        if interrupted.get('reason') == 'heavy_loss':
            result['loss_alert'] = {'ours_before': interrupted.get('ours_before'),
                                    'ours_after': interrupted.get('ours_after')}
    else:
        result['status'] = ('completed' if result['ok'] else
                            ('unknown' if unknown else
                             ('submitted' if landed_count else 'idle')))
    if battle_outcome and not orders and interrupted is None:
        result.update(status='completed', settlement_only=True,
                      settled_between_calls=(not saw_active_battle or
                                             battle_outcome['ts'] < int(call_started_ms)))
    _battle_round_record(round_guard, target, orders, result.get('status'), unknown,
                         interrupted, run)
    return result


def _battle_cache_stamp(path: Path):
    """mtime/size identity of the bridge's battle_actions cache (None when absent)."""
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


_BATTLE_ACTIONS_LOCK = threading.Lock()


@contextmanager
def _battle_actions_transaction():
    """Serialize the shared battle_actions cache across threads AND server processes.

    The lease only limits mutating writers; a second read-only process can still query the same
    state dir and overwrite the bridge's single cache file.  The O_EXCL file lock covers that
    cross-process boundary for the whole query transaction.  The holder/expiry semantics come
    from `_file_lock` (10 s stale reclaim, 30 s waiter budget here).
    """
    _dir().mkdir(parents=True, exist_ok=True)
    with _BATTLE_ACTIONS_LOCK:
        with _file_lock('battle_actions', timeout=30):
            yield


def _battle_actions_query(agent, preview_spell: int | None = None) -> dict:
    """One complete battle_actions query under `_BATTLE_ACTIONS_LOCK` (F5)."""
    path = _dir() / 'battle_actions.json'
    before = _battle_cache_stamp(path)
    try:
        command = 'battle_actions' if preview_spell is None else f'battle_actions {preview_spell}'
        res = agent.execute(command, verify=None, result_timeout=10)
    except Exception as exc:
        return {'ok': False, 'error': f'battle_actions failed: {exc}'}
    line = str(getattr(res, 'line', '') or '')
    detail = str(getattr(res, 'detail', '') or '')
    bridge_status = str(getattr(res, 'status', '') or '').upper() or 'UNKNOWN'
    # A bridge REJECTED/UNKNOWN reply is terminal: never fall through to a (possibly stale)
    # cache file.  This is the round0/deployment case (bridge refuses with no_active_stack and
    # writes nothing) as well as any timed-out query.
    if _bridge_rejected(res):
        deployment = 'no_active_stack' in line.lower() or 'no active stack' in line.lower()
        return {
            'ok': False,
            'error': ('no active stack (deployment phase or no stack to act)' if deployment
                      else f'bridge rejected: {line[:200]}'),
            'status': 'deployment' if deployment else 'rejected',
            'bridge_status': bridge_status,
            'bridge_line': (line or detail)[:300],
        }
    if bridge_status in ('UNKNOWN', 'NOT_SENT'):
        return {'ok': False, 'error': f'battle_actions outcome {bridge_status}',
                'status': bridge_status.lower(), 'bridge_status': bridge_status,
                'bridge_line': (line or detail)[:300]}
    after = _battle_cache_stamp(path)
    # The cache is a side effect of THIS command: if it did not change, the payload belongs to
    # an older query/round and must never be reported as the current legal-action dump.
    if after is None:
        return {'ok': False, 'error': 'battle_actions.json unreadable after bridge reply',
                'status': 'missing', 'bridge_status': bridge_status,
                'bridge_line': (line or detail)[:300]}
    if before == after:
        return {'ok': False,
                'error': 'battle_actions.json was not refreshed by this query (stale cache)',
                'status': 'stale_cache', 'bridge_status': bridge_status,
                'bridge_line': (line or detail)[:300]}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        return {'ok': False, 'error': f'battle_actions.json unreadable: {exc}',
                'status': 'unreadable', 'bridge_status': bridge_status,
                'bridge_line': (line or detail)[:300]}
    if not isinstance(data, dict):
        return {'ok': False, 'error': 'battle_actions.json has unexpected shape',
                'status': 'invalid', 'bridge_status': bridge_status}
    data['ok'] = True
    data['bridge_status'] = bridge_status
    return data


@mcp.tool()
def battle_strategy() -> str:
    """Reusable battle decision and post-battle reflection prompt for DSH players."""
    return (ROOT / 'agent' / 'battle_strategy.md').read_text(encoding='utf-8')


@mcp.tool()
def battle_spell_preview(spell: int, x: int | None = None, y: int | None = None) -> dict:
    """Preview a held spell with live engine rules. Unit options list eligibility/receptivity.
    Area options give representative centers, affected enemy and friendly IDs (including empty
    centers). Supply x and y to check a specific center. Coverage is not guaranteed damage.
    """
    if type(spell) is not int or spell < 0:
        return {'ok': False, 'error': 'invalid spell id'}
    if (x is None) != (y is None) or (x is not None and (type(x) is not int or type(y) is not int)):
        return {'ok': False, 'error': 'provide both integer coordinates or neither'}
    actions = _live_battle_actions(spell)
    if not actions.get('ok'):
        return actions
    item = next((s for s in actions.get('spells', []) if s['id'] == spell), None)
    if not item or not item.get('can_cast') or 'options' not in item:
        return {'ok': False, 'error': (item or {}).get('reason') or 'preview_unavailable',
                'active': actions.get('active')}
    enemy_ids = {target['id'] for target in actions['targets']}
    options = []
    seen = set()
    selected = None
    for row in item['options']:
        affected = set(row['affected'])
        option = {k: v for k, v in row.items() if k != 'affected'}
        option['enemies'] = sorted(affected & enemy_ids)
        option['allies'] = sorted(affected - enemy_ids)
        if x is not None and option['hex'] == [x, y]:
            selected = option
        key = frozenset(affected)
        if item['target_kind'] != 'hex' or key not in seen:
            options.append(option)
            seen.add(key)
    return {'ok': True, 'spell': spell, 'active': actions['active'],
            'kind': item['target_kind'], 'options': options, 'selected_hex': selected}


@mcp.tool()
def battle_actions() -> dict:
    """Report the currently legal battle options for the active stack (read-only).

    Returns the active stack (id/creature/count/hex/shots/counterattacks), legal move
    destinations, every enemy target with `can_melee` / `walk` / `attack_from` / `can_shoot`,
    and the visible turn order (current + next round).  Read-only: it never flushes a pending
    UI transaction.  Use it to choose between battle_attack (attack), battle_approach
    (explicit move towards), battle_move, battle_wait and battle_defend.

    T35 hero magic: `hero` gives our fighting hero's mana/mana_max/spellbook/can_cast/reason/
    casts_used and `spells` lists every known battle spell with engine-provided cost, can_cast
    and target_kind ('none' | 'unit' | 'hex'); cast one with battle_cast_spell(spell=...,
    stack=<unit> for target_kind 'unit', x/y for target_kind 'hex', omitted for 'none').
    battle_spell_preview can report target-specific immunity and area coverage.
    """
    return _live_battle_actions()


def _live_battle_actions(preview_spell: int | None = None) -> dict:
    st, error = _state_or_error()
    if error:
        return {'ok': False, 'error': error}
    if not (st.get('battle') or {}).get('active'):
        return {'ok': False, 'error': 'no active battle'}
    agent = _agent()
    # F5/R3 (GPT6): the bridge cache is a single shared file.  Serialize the WHOLE query
    # (reply + cache freshness + read) across threads and server processes; a read-only second
    # process (no lease) must not replace the cache between this query's reply and its read.
    try:
        with _battle_actions_transaction():
            return _battle_actions_query(agent, preview_spell)
    except RuntimeError as exc:
        return {'ok': False, 'status': 'lock_busy',
                'error': f'battle_actions shared cache lock unavailable: {exc}',
                'hint': 'another process is querying battle_actions; retry after it finishes'}


@mcp.tool()
def path_preview(hero: int, x: int, y: int, z: int = 0) -> dict:
    """Read-only path preview for one map tile (bridge `probe`; no movement is sent).

    Returns reachable / turns / movement cost / path length and whether the engine path uses a
    teleport (subterranean gate etc.) or a boat embark.  The pathfinder only knows tiles the
    player has discovered, so this is a player-view preview.  This tool never sends a mutating
    command: it does not require the lease and never creates a pending action.
    """
    if not all(isinstance(value, int) and not isinstance(value, bool)
               for value in (hero, x, y, z)):
        return {'ok': False, 'error': 'hero/x/y/z must be integers'}
    if not 0 <= hero <= 15 or not 0 <= x <= 4095 or not 0 <= y <= 4095 or not 0 <= z <= 8:
        return {'ok': False, 'error': 'argument out of range (hero 0..15, x/y 0..4095, z 0..8)'}
    st, error = _state_or_error()
    if error:
        return {'ok': False, 'error': error}
    agent = _agent()
    try:
        res = agent.execute(f'probe {hero} {x} {y} {z}', verify=None, result_timeout=15)
    except Exception as exc:
        return {'ok': False, 'error': f'probe failed: {exc}'}
    line = str(getattr(res, 'line', '') or '')
    if _bridge_rejected(res):
        return {'ok': False, 'error': f'bridge rejected: {line[:200]}'}
    if str(getattr(res, 'status', '') or '').upper() in ('UNKNOWN', 'NOT_SENT'):
        return {'ok': False, 'error': f'probe outcome {getattr(res, "status", "UNKNOWN")}'}
    point = next((tok for tok in line.split() if tok.startswith(f'{x},{y},{z}=')), None)
    if point is None:
        return {'ok': False, 'error': 'probe reply does not contain the target tile',
                'bridge_line': line[:300]}
    reachable = point.split('=', 1)[1].startswith('1')
    fields = {key: int(value) for key, value in re.findall(r'(turns|cost|len|teleport|embark)=(-?\d+)', line)}
    return {'ok': True, 'hero': hero, 'target': [x, y, z], 'reachable': reachable,
            'turns': fields.get('turns') if reachable else None,
            'cost': fields.get('cost') if reachable else None,
            'path_len': fields.get('len') if reachable else None,
            'teleport': bool(fields.get('teleport', 0)),
            'embark': bool(fields.get('embark', 0)),
            'bridge_line': line[:300]}


@mcp.tool()
@_serialized_mutation('move_near')
def move_near(hero: int, x: int, y: int, z: int = 0, radius: int = 1) -> dict:
    """Move the hero to the target tile, trying nearby tiles when the exact one is unreachable.

    The pinned bridge sometimes answers `ERR no_path` for a perfectly reasonable adjacent tile
    (terrain/town footprint), so this convenience tool issues ONE bridge command per candidate
    (exact target first, then the surrounding ring) and stops at the first accepted move.
    It is an explicit composite: every attempt goes through the normal single-action path and
    is visible in the ledger; the budget is radius 0..2.
    """
    if not isinstance(radius, int) or not 0 <= radius <= 2:
        return {'ok': False, 'error': 'radius must be an integer in 0..2', 'sent': False}
    if not all(isinstance(value, int) for value in (hero, x, y, z)):
        return {'ok': False, 'error': 'hero/x/y/z must be integers', 'sent': False}
    unresolved_error = _unresolved_error()
    if unresolved_error is not None:
        return {'ok': False, 'status': 'blocked', 'error': unresolved_error['error'],
                'unresolved': unresolved_error.get('unresolved'),
                'hint': unresolved_error.get('hint'), 'attempts': []}
    candidates = [(x, y)]
    for ring in range(1, radius + 1):
        ring_offsets = []
        for dx in range(-ring, ring + 1):
            for dy in range(-ring, ring + 1):
                if max(abs(dx), abs(dy)) != ring:
                    continue
                ring_offsets.append((dx, dy))
        ring_offsets.sort(key=lambda d: (abs(d[0]) + abs(d[1]), abs(d[0]), d[1]))
        candidates.extend((x + dx, y + dy) for dx, dy in ring_offsets)
    attempts: list[dict] = []
    for cx, cy in candidates:
        result = game_act('move_hero', {'hero': hero, 'x': cx, 'y': cy, 'z': z})
        status = result.get('status')
        attempts.append({'target': [cx, cy], 'status': status,
                         'evidence': str(result.get('evidence'))[:120],
                         'action_id': result.get('action_id')})
        if status in ('completed', 'submitted'):
            return {'ok': True, 'status': status, 'target': [cx, cy],
                    'action_id': result.get('action_id'), 'attempts': attempts}
        if status == 'unknown':
            # An unobserved move must not fall through to the next candidate.
            return {'ok': False, 'status': 'unknown',
                    'error': 'move outcome unknown; no further candidates were tried',
                    'action_id': result.get('action_id'), 'attempts': attempts}
        if result.get('error') in ('request_pending', 'needs_reconciliation',
                                   'unresolved_prior_action'):
            return {'ok': False, 'status': 'blocked', 'error': result.get('error'),
                    'attempts': attempts}
    return {'ok': False, 'status': 'rejected', 'error': 'no reachable candidate tile',
            'attempts': attempts}


# ---------------------------------------------------------------- explore operation contract (B0.7)
# The explorer is a long-running composite (probe + move + optional end_turn).  The old tool
# only had step/turn budgets and could not be cancelled or given an overall wall-clock limit;
# an UNKNOWN action could only be discovered after the whole call returned.  This contract gives
# each invocation a durable identity + status file and makes the loop stop before its next
# action on (a) an explicit cancel request, (b) the overall deadline, or (c) an UNKNOWN action.
# It never retries an UNKNOWN action and reports the actions already sent for reconciliation.
_EXPLORE_DEFAULT_BUDGET_S = 180.0
_EXPLORE_MAX_BUDGET_S = 3600.0
_EXPLORE_OP_ID_RE = re.compile(r'[A-Za-z0-9_-]{1,64}')

# B0.7.1 (GPT6 F1/F3): the operation record is a transactional read-modify-write store, not a
# best-effort side file.  A process-wide RLock serializes MCP worker threads; the cross-process
# _file_lock covers a second server reading the same state dir.  Persist failures are explicit:
# callers must not report a completed/durable operation when the critical write failed.
_EXPLORE_OPS_THREAD_LOCK = threading.RLock()
_EXPLORE_DISPATCH_LOCK = threading.RLock()


class _ExplorePersistError(RuntimeError):
    """A critical operation-record write failed (never swallowed)."""


@contextmanager
def _explore_transaction():
    _dir().mkdir(parents=True, exist_ok=True)
    with _EXPLORE_OPS_THREAD_LOCK:
        with _file_lock('explore_operations', timeout=5):
            yield


def _explore_ops_dir() -> Path:
    return _dir() / 'explore_operations'


def _explore_op_path(operation_id: str) -> Path:
    return _explore_ops_dir() / f'{operation_id}.json'


def _explore_op_read(operation_id: str) -> dict | None:
    try:
        data = json.loads(_explore_op_path(operation_id).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _explore_sync_views(operation: dict) -> None:
    """Derive sent/refused/in-flight views from the per-attempt records.

    F4 (GPT6): a NOT_SENT precondition refusal is an attempt, not a submission.  Keep `sent`,
    `bridge_status`, `request_id` and `seq` on every attempt so a recovery consumer can tell
    "tried to call" from "may have been submitted".

    R2 (GPT6 B0.7.1 review): pre-B0.7.1 records have only `sent_actions` and no `attempts`.
    Treat a missing `attempts` field as a legacy record, migrate each entry conservatively with
    `sent=None`/`legacy_unknown` (never assume it was sent), keep the original list in
    `legacy_sent_actions`, and do not clear it when a cancel rewrites the record.
    """
    raw_attempts = operation.get('attempts')
    if raw_attempts is None:
        legacy = [dict(item) for item in (operation.get('sent_actions') or [])
                  if isinstance(item, dict)]
        attempts = []
        for item in legacy:
            migrated = dict(item)
            migrated.setdefault('sent', None)
            migrated.setdefault('status', 'legacy_unknown')
            migrated['legacy'] = True
            attempts.append(migrated)
        operation['attempts'] = attempts
        operation['legacy_sent_actions'] = legacy
        operation['legacy_format'] = True
    else:
        attempts = [item for item in raw_attempts if isinstance(item, dict)]
        operation['attempts'] = attempts
    operation['refused_actions'] = [item for item in attempts if item.get('sent') is False]
    operation['inflight_actions'] = [item for item in attempts if item.get('sent') is None]
    if operation.get('legacy_format'):
        # Preserve the historical list verbatim; its entries are unknown-submission, not proven
        # sent.  New code reads attempts/inflight_actions for recovery.
        operation['sent_actions'] = list(operation.get('legacy_sent_actions') or [])
    else:
        operation['sent_actions'] = [item for item in attempts if item.get('sent') is True]


def _explore_op_write_locked(operation: dict) -> None:
    """Write one operation record while the caller holds `_explore_transaction()`.

    Merges a concurrently requested cancel (one-way flag) and uses an explicit temp file +
    os.replace.  Unlike the best-effort `_atomic_write_json`, this raises `_ExplorePersistError`.
    """
    current = _explore_op_read(str(operation['operation_id'])) or {}
    if current.get('cancel_requested'):
        operation['cancel_requested'] = True
    _explore_sync_views(operation)
    operation['updated_at'] = round(time.time(), 3)
    path = _explore_op_path(str(operation['operation_id']))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    try:
        tmp.write_text(json.dumps(operation, ensure_ascii=False, sort_keys=True), encoding='utf-8')
        os.replace(tmp, path)
    except OSError as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise _ExplorePersistError(f'operation record persist failed: {exc}') from exc


def _explore_op_write(operation: dict) -> None:
    with _explore_transaction():
        _explore_op_write_locked(operation)


def _explore_begin_attempt(operation: dict, action: str, tile, request_id: str) -> dict:
    """Persist an attempt (with its request_id) BEFORE the bridge command is sent."""
    attempt = {'action': action, 'tile': list(tile) if tile else None,
               'request_id': request_id, 'status': 'sending', 'sent': None,
               'action_id': None, 'seq': None, 'bridge_status': None,
               'evidence': None, 'ts': round(time.time(), 3)}
    operation.setdefault('attempts', []).append(attempt)
    operation['steps_done'] = int(operation.get('steps_done') or 0) + (1 if action != 'probe' else 0)
    if action == 'move_hero':
        operation['moves'] = int(operation.get('moves') or 0) + 1
    _explore_op_write(operation)
    return attempt


def _explore_finish_attempt(operation: dict, request_id: str, outcome: dict) -> None:
    outcome = dict(outcome or {})
    for attempt in operation.get('attempts') or []:
        if attempt.get('request_id') != request_id:
            continue
        sent = outcome.get('sent')
        if 'sent' in outcome:
            # An explicit None means "submitted/unknown": never infer not-sent from the
            # initial DEFAULT NOT_SENT/seq=None fields (R1).
            sent = sent if isinstance(sent, bool) else None
        else:
            bridge_status = str(outcome.get('bridge_status') or '').upper()
            status = str(outcome.get('status') or '')
            if bridge_status == 'NOT_SENT' or (outcome.get('seq') is None
                                               and status in ('rejected', 'unknown')):
                sent = False
            elif status in ('completed', 'submitted') or outcome.get('seq') is not None:
                sent = True
            else:
                sent = None
        attempt.update({
            'status': outcome.get('status'),
            'sent': sent,
            'action_id': outcome.get('action_id'),
            'seq': outcome.get('seq'),
            'bridge_status': outcome.get('bridge_status'),
            'evidence': str(outcome.get('evidence') or outcome.get('error') or '')[:400],
            'finished_at': round(time.time(), 3),
        })
        break
    _explore_op_write(operation)


def _explore_latest_running() -> dict | None:
    try:
        paths = sorted(_explore_ops_dir().glob('*.json'),
                       key=lambda item: item.stat().st_mtime_ns, reverse=True)
    except OSError:
        return None
    for path in paths:
        try:
            operation = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if (isinstance(operation, dict)
                and operation.get('status') in ('running', 'cancel_requested')):
            return operation
    return None


class _ExploreStopped(Exception):
    """Internal stop signal for deadline / cancel / an UNKNOWN action (never swallowed)."""

    def __init__(self, status: str, message: str = ''):
        super().__init__(message or status)
        self.status = status


@mcp.tool()
@_serialized_mutation('explore_toward')
def explore_toward(hero: int, x: int, y: int, z: int = 0, max_steps: int = 8,
                   max_turns: int = 0, map_w: int | None = None,
                   map_h: int | None = None, operation_id: str | None = None,
                   time_budget_s: float | None = None) -> dict:
    """Fallback shroud-border BFS explorer: walk the black shroud, step by step, toward a target.

    Why it exists: the client pathfinder (the very same call that draws the hover arrows) treats
    every tile that was never revealed as BLOCKED - `PathfinderUtil::evaluateAccessibility`
    returns BLOCKED when `fogOfWarMap[pos] == 0`.  Therefore `reachable=false` from probe /
    path_preview does NOT prove that a far target is unreachable: it can simply be behind the
    black shroud.  The only way to open the shroud is to put the hero next to it: each step lets
    the hero's sight (`getSightRadius`) reveal the ring around it, the border moves, repeat.

    Brute force by design - use it only when normal progress is stuck (PLAYER.md):
      * probe the WHOLE level in one read-only command (1296 tiles ~0.1 s) -> complete
        reachable set;
      * if the target became reachable: issue ONE normal move_hero and return status=direct;
      * else pick the UNVISITED border tile (reachable tile touching a non-reachable one)
        closest to (x,y,z), step on it, re-probe (this is the "step on the shroud edge" loop);
      * the visited border set survives end-of-turn, so a new day does not replay the tour.

    Every movement goes through the normal `move_hero` action (own ledger row, own request_id);
    probes are read-only.  A battle or an open query stops the search (status=battle / refused).

    Returns status: direct (target reachable, one move issued) / reached / battle / stuck
    (border exhausted: walls/void or another walkable component) / need_turn (movement spent;
    pass max_turns>0 to end turns automatically) / max_steps.

    B0.7 operation contract: pass `operation_id` (or let the tool generate one) and
    `time_budget_s` (default 180 s, max 3600).  The operation is persisted under
    <state>/explore_operations/<id>.json with status running -> completed/stopped/cancelled/
    timed_out/error and the exact `sent_actions`.  `explore_cancel(operation_id)` sets a cancel
    request; the loop checks it before every probe/move/end_turn and stops before the next
    action.  At the overall deadline it stops the same way.  An UNKNOWN move stops the loop
    immediately (status=unknown_action) and is NEVER retried; reconcile the recorded
    action_ids with game_action_status before sending anything else.

    map_w/map_h: optional scenario size (e.g. 36 for Key to Victory) - the explorer only ever
    probes tiles inside the map box, because the engine indexes the fog map without bounds
    checks.  Without them the box is inferred from the observed coordinates (smaller, still safe).
    """
    if not all(isinstance(value, int) and not isinstance(value, bool)
               for value in (hero, x, y, z)):
        return {'ok': False, 'error': 'hero/x/y/z must be integers'}
    if not 0 <= hero <= 15 or not 0 <= x <= 4095 or not 0 <= y <= 4095 or not 0 <= z <= 8:
        return {'ok': False, 'error': 'argument out of range (hero 0..15, x/y 0..4095, z 0..8)'}
    if not isinstance(max_steps, int) or isinstance(max_steps, bool) or not 1 <= max_steps <= 40:
        return {'ok': False, 'error': 'max_steps must be an integer in 1..40'}
    if not isinstance(max_turns, int) or isinstance(max_turns, bool) or not 0 <= max_turns <= 10:
        return {'ok': False, 'error': 'max_turns must be an integer in 0..10'}
    if (map_w is None) != (map_h is None):
        return {'ok': False, 'error': 'pass map_w and map_h together (or neither)'}
    if map_w is not None and (not isinstance(map_w, int) or not isinstance(map_h, int)
                              or map_w < 1 or map_h < 1):
        return {'ok': False, 'error': 'map_w/map_h must be positive integers'}
    if operation_id is None:
        op_id = f'explore-{uuid.uuid4().hex[:12]}'
    elif not isinstance(operation_id, str) or not _EXPLORE_OP_ID_RE.fullmatch(operation_id):
        return {'ok': False,
                'error': 'operation_id must match [A-Za-z0-9_-]{1,64}'}
    else:
        op_id = operation_id
    if time_budget_s is None:
        budget = _EXPLORE_DEFAULT_BUDGET_S
    elif (isinstance(time_budget_s, bool) or not isinstance(time_budget_s, (int, float))
          or not 0.01 <= float(time_budget_s) <= _EXPLORE_MAX_BUDGET_S):
        return {'ok': False,
                'error': f'time_budget_s must be a number in 0.01..{_EXPLORE_MAX_BUDGET_S:.0f}'}
    else:
        budget = float(time_budget_s)
    existing = _explore_op_read(op_id)
    if existing is not None:
        if (existing.get('status') in ('running', 'cancel_requested')
                and float(existing.get('deadline') or 0) > time.time()):
            return {'ok': False, 'status': 'operation_in_progress', 'operation_id': op_id,
                    'operation': existing,
                    'hint': 'this operation is still running; cancel it first or observe it'}
        return {'ok': False, 'status': 'operation_id_exists', 'operation_id': op_id,
                'operation': existing,
                'hint': 'operation ids are durable; use a new id (no silent resume/retry)'}
    unresolved_error = _unresolved_error()
    if unresolved_error is not None:
        return {'ok': False, 'status': 'blocked', 'error': unresolved_error['error'],
                'unresolved': unresolved_error.get('unresolved'),
                'hint': unresolved_error.get('hint')}
    state, error = _state_or_error()
    if error:
        return {'ok': False, 'error': error}
    if (state.get('battle') or {}).get('active'):
        return {'ok': False, 'status': 'battle', 'error': 'a battle is active'}
    if state.get('query'):
        return {'ok': False, 'status': 'query_pending',
                'error': 'a UI query is open; answer it before exploring'}
    import fog_path as fp
    try:
        bounds = (fp.bounds_from_map(map_w, map_h) if map_w is not None
                  else fp.observed_bounds(state))
    except ValueError as exc:
        return {'ok': False, 'error': f'bad map size: {exc}'}
    agent = _agent()
    started = time.time()
    operation = {
        'operation_id': op_id, 'status': 'running', 'started_at': round(started, 3),
        'deadline': round(started + budget, 3), 'time_budget_s': budget,
        'hero': hero, 'target': [x, y, z], 'max_steps': max_steps, 'max_turns': max_turns,
        'attempts': [], 'sent_actions': [], 'refused_actions': [], 'inflight_actions': [],
        'steps_done': 0, 'moves': 0,
        'cancel_requested': False, 'result_status': None, 'error': None,
    }
    try:
        with _explore_transaction():
            if _explore_op_read(op_id) is not None:
                # Another process/thread created the same id between the early check and now.
                return {'ok': False, 'status': 'operation_id_exists', 'operation_id': op_id,
                        'hint': 'operation ids are durable; use a new id'}
            _explore_op_write_locked(operation)
    except _ExplorePersistError as exc:
        # F3 (GPT6): a failed critical create must not start a game action, and must not be
        # reported as a completed/durable operation.
        return {'ok': False, 'status': 'operation_persist_error', 'operation_id': op_id,
                'error': str(exc), 'sent': False,
                'hint': 'operation record could not be persisted; no game action was sent'}

    def check_stop() -> None:
        live = _explore_op_read(op_id) or {}
        if live.get('cancel_requested'):
            raise _ExploreStopped('cancelled', 'cancel requested by explore_cancel')
        if time.time() >= operation['deadline']:
            raise _ExploreStopped('timed_out',
                                  f'overall wall-clock budget {budget:g}s exceeded')

    def remaining() -> float:
        return max(0.0, operation['deadline'] - time.time())

    def dispatch(action: str, tile, send):
        """Send one game action under the dispatch lock, with a pre-recorded attempt.

        The lock makes cancel/terminal updates transactional against an in-flight action:
        cancel waits for the action to finish, then returns; after it returns no further action
        can start.  The attempt (with request_id) is persisted BEFORE the bridge command, so a
        crash between submission and receipt leaves a durable association.
        """
        with _EXPLORE_DISPATCH_LOCK:
            check_stop()
            request_id = f'explore-{action.replace("_", "-")}-{uuid.uuid4().hex[:12]}'
            _explore_begin_attempt(operation, action, tile, request_id)
            try:
                outcome = send(request_id)
            except BaseException:
                try:
                    _explore_finish_attempt(operation, request_id, {
                        'status': 'exception', 'sent': None,
                        'evidence': 'exception before a reply (attempt may be in flight)'})
                except _ExplorePersistError:
                    pass
                raise
            outcome = dict(outcome or {})
            outcome.setdefault('request_id', request_id)
            _explore_finish_attempt(operation, request_id, outcome)
            if str(outcome.get('status') or '') == 'unknown':
                raise _ExploreStopped('unknown_action',
                                      f'{action} outcome UNKNOWN; stopping without retrying')
            return outcome

    def probe(tiles):
        check_stop()
        timeout = max(0.5, min(60.0, remaining() or 0.5))
        try:
            result = agent.execute(fp.probe_command(hero, tiles), verify=None,
                                   result_timeout=timeout)
        except Exception:
            if time.time() >= operation['deadline']:
                raise _ExploreStopped('timed_out',
                                      f'overall wall-clock budget {budget:g}s exceeded')
            raise
        check_stop()
        body = str(getattr(result, 'line', '') or '')
        if 'OK probe' not in body:
            raise RuntimeError(f'probe failed: {body[:200]}')
        return fp.parse_probe_reply(body)

    def move(tile):
        def send(request_id):
            return game_act('move_hero', {'hero': hero, 'x': int(tile[0]),
                                          'y': int(tile[1]), 'z': int(tile[2])},
                            request_id=request_id,
                            thought=f'探索黑幕边缘：踩上 ({tile[0]},{tile[1]}) 打开视野')
        outcome = dispatch('move_hero', tile, send)
        status = str(outcome.get('status') or '')
        return {'ok': status in ('completed', 'submitted'), 'status': status,
                'action_id': outcome.get('action_id'), 'error': outcome.get('error'),
                'evidence': outcome.get('evidence')}

    def observe():
        fresh, observe_error = _state_or_error()
        return fresh if (fresh and not observe_error) else {}

    def end_turn():
        def send(request_id):
            return game_act('end_turn', {}, request_id=request_id,
                            thought='探索黑幕边缘：移动力用尽，结束回合后继续沿黑幕走')
        outcome = dispatch('end_turn', None, send)
        status = str(outcome.get('status') or '')
        return {'ok': status in ('completed', 'submitted'), 'status': status,
                'action_id': outcome.get('action_id'), 'error': outcome.get('error')}

    def finalize(status: str, result_status: str | None = None, error: str | None = None
                 ) -> tuple[str, str | None]:
        """Persist the terminal state atomically against cancel/finalization, if possible."""
        with _EXPLORE_DISPATCH_LOCK:
            with _explore_transaction():
                current = _explore_op_read(op_id) or {}
                if current.get('cancel_requested') and status in ('completed', 'stopped'):
                    status = 'cancelled'
                    result_status = result_status or 'cancelled'
                    error = error or 'cancel requested during finalization'
                operation.update(status=status, result_status=result_status,
                                 error=error, elapsed_s=round(time.time() - started, 2))
                _explore_op_write_locked(operation)
                return status, result_status

    explorer = fp.FogExplorer(probe=probe, move=move, observe=observe, hero=hero,
                              target=(x, y, z), bounds=bounds, max_steps=max_steps,
                              end_turn=end_turn if max_turns else None,
                              max_turns=max_turns)
    def persist_failure(exc: Exception, attempted_status: str) -> dict:
        # If begin_attempt failed before the bridge call, the newest attempt never left the
        # process; mark it not-sent so the recovery consumer does not treat it as submitted.
        for attempt in operation.get('attempts') or []:
            if attempt.get('status') == 'sending' and attempt.get('sent') is None:
                attempt['status'] = 'not_sent_persist_error'
                attempt['sent'] = False
        operation.update(status='persist_error', result_status=attempted_status,
                         error=str(exc), elapsed_s=round(time.time() - started, 2))
        _explore_sync_views(operation)
        return {'ok': False, 'status': 'persist_error', 'operation_id': op_id,
                'operation_status': 'persist_error', 'attempted_status': attempted_status,
                'error': str(exc), 'persisted': False,
                'elapsed_s': operation['elapsed_s'],
                'attempts': operation.get('attempts') or [],
                'sent_actions': operation.get('sent_actions') or [],
                'refused_actions': operation.get('refused_actions') or [],
                'inflight_actions': operation.get('inflight_actions') or [],
                'hint': ('operation record could not be persisted; reconcile attempts with '
                         'game_action_status and do not retry automatically')}

    try:
        result = explorer.run(max_moves=max_steps, max_turns=max_turns)
    except _ExploreStopped as stop:
        try:
            final_status, _ = finalize(stop.status, stop.status, str(stop))
        except _ExplorePersistError as exc:
            return persist_failure(exc, stop.status)
        _ledger({'action': 'explore_toward', 'status': final_status, 'accepted': False,
                 'hero': hero, 'target': [x, y, z], 'operation_id': op_id,
                 'result_status': stop.status, 'attempts': operation.get('attempts') or [],
                 'sent_actions': operation.get('sent_actions') or [],
                 'elapsed_s': operation['elapsed_s'], 'error': str(stop)})
        return {'ok': False, 'status': stop.status, 'operation_id': op_id,
                'operation_status': final_status, 'error': str(stop),
                'elapsed_s': operation['elapsed_s'],
                'attempts': operation.get('attempts') or [],
                'sent_actions': operation.get('sent_actions') or [],
                'refused_actions': operation.get('refused_actions') or [],
                'inflight_actions': operation.get('inflight_actions') or [],
                'hint': ('stopped before the next action; reconcile sent_actions with '
                         'game_action_status; never auto-retry an UNKNOWN action')}
    except _ExplorePersistError as exc:
        return persist_failure(exc, 'running')
    except Exception as exc:  # noqa: BLE001 - bridge/probe errors must be a typed result
        try:
            final_status, _ = finalize('error', 'error', str(exc))
        except _ExplorePersistError as persist_exc:
            return persist_failure(persist_exc, 'error')
        return {'ok': False, 'status': 'error', 'operation_id': op_id,
                'operation_status': final_status, 'error': f'explore_toward failed: {exc}',
                'elapsed_s': operation['elapsed_s'],
                'attempts': operation.get('attempts') or [],
                'sent_actions': operation.get('sent_actions') or [],
                'refused_actions': operation.get('refused_actions') or [],
                'inflight_actions': operation.get('inflight_actions') or []}
    trace = result.get('trace') or []
    stats = result.get('stats') or {}
    moves = len([entry for entry in trace if entry.get('kind') in ('frontier', 'direct')])
    try:
        final_status, _ = finalize('completed' if result.get('ok') else 'stopped',
                                   result.get('status'))
    except _ExplorePersistError as exc:
        return persist_failure(exc, result.get('status') or 'unknown')
    _ledger({'action': 'explore_toward',
             'status': 'completed' if final_status == 'completed' else 'submitted',
             'accepted': final_status == 'completed',
             'hero': hero, 'target': [x, y, z], 'operation_id': op_id,
             'result_status': result.get('status'), 'moves': moves,
             'turns': result.get('turns'), 'bounds': list(bounds),
             'attempts': operation.get('attempts') or [],
             'sent_actions': operation.get('sent_actions') or [],
             'evidence': (f"hero {result.get('hero_tile')} status={result.get('status')} "
                          f"region={stats.get('region_reachable')} "
                          f"revealed={stats.get('revealed_tiles')} moves={moves}")})
    return {'ok': bool(result.get('ok')) and final_status == 'completed',
            'status': result.get('status'), 'operation_id': op_id,
            'operation_status': final_status,
            'elapsed_s': operation['elapsed_s'],
            'attempts': operation.get('attempts') or [],
            'sent_actions': operation.get('sent_actions') or [],
            'refused_actions': operation.get('refused_actions') or [],
            'inflight_actions': operation.get('inflight_actions') or [],
            'hero': hero, 'hero_tile': result.get('hero_tile'), 'target': [x, y, z],
            'map_bounds': list(bounds), 'moves': moves, 'turns': result.get('turns'),
            'stats': stats, 'trace': trace[-8:], 'query': result.get('query'),
            'hint': result.get('hint'), 'reason': result.get('reason')}


@mcp.tool()
def explore_cancel(operation_id: str | None = None) -> dict:
    """Request cancellation of a running `explore_toward` operation.

    This is a control-plane tool (NOT a mutating game action and NOT serialized): it writes a
    cancel_requested flag into <state>/explore_operations/<id>.json.  The running explorer checks
    the flag before every probe/move/end_turn and stops before its next action; it does not send
    new actions and never retries an UNKNOWN one.  Omit operation_id to cancel the newest
    running/cancel_requested operation.
    """
    if operation_id is not None and (not isinstance(operation_id, str)
                                     or not _EXPLORE_OP_ID_RE.fullmatch(operation_id)):
        return {'ok': False, 'error': 'operation_id must match [A-Za-z0-9_-]{1,64}'}
    target = operation_id or ''
    try:
        with _EXPLORE_DISPATCH_LOCK:
            with _explore_transaction():
                operation = _explore_op_read(target) if target else _explore_latest_running()
                if operation is None:
                    return {'ok': False, 'error': 'no_running_operation',
                            'operation_id': target or None}
                status = str(operation.get('status') or '')
                op_id = str(operation.get('operation_id') or target)
                if status not in ('running', 'cancel_requested'):
                    _explore_sync_views(operation)
                    return {'ok': False, 'error': 'operation_not_running',
                            'operation_id': op_id, 'status': status,
                            'sent_actions': operation.get('sent_actions') or [],
                            'refused_actions': operation.get('refused_actions') or [],
                            'inflight_actions': operation.get('inflight_actions') or []}
                operation['cancel_requested'] = True
                operation['status'] = 'cancel_requested'
                _explore_op_write_locked(operation)
                _explore_sync_views(operation)
    except _ExplorePersistError as exc:
        # F3: a cancel that could not be persisted is NOT a successful cancel; the explorer
        # cannot see it, so report the write failure explicitly.
        return {'ok': False, 'error': 'operation_persist_error',
                'operation_id': target or None, 'detail': str(exc),
                'note': 'cancel flag may not have been persisted; do not assume it took effect'}
    return {'ok': True, 'operation_id': op_id, 'status': 'cancel_requested',
            'sent_actions': operation.get('sent_actions') or [],
            'refused_actions': operation.get('refused_actions') or [],
            'inflight_actions': operation.get('inflight_actions') or [],
            'note': ('the running explorer stops before its next action; an already in-flight '
                     'action may complete (cancel waits for it), and UNKNOWN actions are never '
                     'retried; reconcile via game_action_status')}


_BATTLE_ASSESS_DISCLAIMER = (
    '仅可见数量比例，不含英雄/法术/地形/兵种能力，不得作为接战许可或安全证明'
    '（only visible count ratio; no hero stats/spells/terrain/abilities - '
    'NOT a permission to engage and NOT a safety proof）')


def _battle_assessment(st: dict) -> dict:
    """Post-contact counts summary from player-visible battle state.

    This only works once a battle has started (there is no adventure-map pre-battle evaluation):
    it projects the stacks the battle screen shows.  It deliberately does NOT try to score hidden
    information; the risk label is a coarse count heuristic and must not be read as permission to
    engage.
    """
    battle = (st or {}).get('battle') or {}
    stacks = [stack for stack in battle.get('stacks') or [] if isinstance(stack, dict)]
    mine = battle.get('my_side')

    def _count(stack: dict) -> int:
        try:
            return int(stack.get('count') or 0)
        except (TypeError, ValueError):
            return 0

    def _entry(stack: dict) -> dict:
        return {'id': stack.get('id'), 'creature': stack.get('creature'),
                'count': stack.get('count'), 'hex': stack.get('hex')}

    ours = [stack for stack in stacks if stack.get('side') == mine]
    enemies = [stack for stack in stacks if stack.get('side') != mine]
    our_units = sum(_count(stack) for stack in ours)
    enemy_units = sum(_count(stack) for stack in enemies)
    ratio = round(enemy_units / our_units, 2) if our_units else None
    if ratio is None:
        risk = 'unknown'
    elif ratio <= 0.8:
        risk = 'advantage'
    elif ratio <= 1.1:
        risk = 'even'
    elif ratio <= 1.5:
        risk = 'risky'
    else:
        risk = 'bad'
    return {'ours': {'stacks': len(ours), 'units': our_units, 'detail': [_entry(s) for s in ours]},
            'enemies': {'stacks': len(enemies), 'units': enemy_units,
                        'detail': [_entry(s) for s in enemies]},
            'ratio_enemy_to_ours': ratio, 'risk': risk,
            'disclaimer': _BATTLE_ASSESS_DISCLAIMER,
            'note': ('post-contact visible counts only; hero stats, spells, terrain and creature '
                     'abilities are not scored - never a permission to engage')}


def _overlay_battle_assessment(assessment: dict) -> None:
    ours, enemies = assessment.get('ours') or {}, assessment.get('enemies') or {}
    # The old label was '战前评估'; keep the token recognizable for archive readers while the
    # explicit semantics is now post-contact counts (not a pre-battle assessment/permission).
    _overlay('event',
             f"入战后数量摘要（非战力评估，不再称战前评估）: 我方 "
             f"{ours.get('stacks')}队/{ours.get('units')}只 vs "
             f"敌方 {enemies.get('stacks')}队/{enemies.get('units')}只 -> "
             f"{assessment.get('risk')}（仅可见数量，不含英雄/法术/地形，不作为接战许可）")


@mcp.tool()
def battle_assess() -> dict:
    """Post-contact visible-stack counts summary (read-only; no lease needed).

    ONLY valid after a battle has started: state.json exposes stacks only while the battle
    screen is active.  This is NOT a pre-battle risk assessment.  The returned `risk` label is a
    coarse count ratio kept for compatibility; `disclaimer` states explicitly that it is not a
    permission to engage and not a safety proof.
    """
    st, error = _state_or_error()
    if error:
        return {'ok': False, 'error': error}
    battle = st.get('battle') or {}
    if not battle.get('active'):
        return {'ok': False,
                'error': 'battle_assess only works after a battle has started; it is not a '
                         'pre-battle risk assessment',
                'status': 'no_active_battle'}
    assessment = _battle_assessment(st)
    _overlay_battle_assessment(assessment)
    return {'ok': True, **assessment,
            'active_stack': battle.get('active_stack'),
            'deployment_waiting': battle.get('active_stack') == -1,
            'reading_hint': '这是入战后数量摘要，不是战前评估；数量占优也不构成接战许可。'
                            '英雄属性/法术/地形/远程单位仍需自行判断。'}


@mcp.tool()
@_serialized_mutation('battle_start')
def battle_start() -> dict:
    """Start a battle that is waiting in the deployment phase (clicks the on-screen button).

    The pinned client ignores synthetic 'key return' in this phase, so the deployment overlay's
    wide bottom button is clicked instead (position read from the bridge ui_tree, with the fixed
    client layout as a fallback).  Never used while the battle is already running.
    """
    st, error = _state_or_error()
    if error:
        return {'ok': False, 'error': error}
    try:
        _require_lease()
    except RuntimeError as exc:
        return {'ok': False, 'error': str(exc), 'sent': False}
    unresolved_error = _unresolved_error()
    if unresolved_error is not None:
        return {'ok': False, 'error': unresolved_error['error'], 'sent': False,
                'unresolved': unresolved_error.get('unresolved'),
                'hint': unresolved_error.get('hint')}
    battle = st.get('battle') or {}
    if not battle.get('active'):
        return {'ok': False, 'status': 'no_battle', 'error': 'no active battle'}
    assessment = _battle_assessment(st)
    _overlay_battle_assessment(assessment)
    if battle.get('active_stack') != -1:
        return {'ok': True, 'status': 'running',
                'active_stack': battle.get('active_stack'),
                'assessment': assessment,
                'evidence': 'battle already past the deployment phase'}
    agent = _agent()
    attempts: list[dict] = []
    try:
        agent.execute('ui_tree', verify=None, result_timeout=10)
    except Exception:
        pass
    button = _battle_start_button()
    positions = ([button] if button else []) + [(601, 683), (395, 683)]
    for pos in positions:
        res = agent.execute(f'click {pos[0]} {pos[1]}', verify=None, result_timeout=10)
        attempts.append({'pos': list(pos), 'line': str(getattr(res, 'line', ''))[:80]})
        time.sleep(0.4)
        try:
            st2 = agent.state(timeout=10)
        except Exception:
            st2 = {}
        battle2 = st2.get('battle') or {}
        if battle2.get('active') and battle2.get('active_stack') != -1:
            return {'ok': True, 'status': 'completed',
                    'active_stack': battle2.get('active_stack'),
                    'assessment': assessment,
                    'evidence': f'deployment started via click {pos}', 'attempts': attempts}
    for _ in range(2):                     # fallback for clients where Return works
        agent.execute('key return', verify=None, result_timeout=10)
        time.sleep(0.3)
    try:
        st3 = agent.state(timeout=10)
    except Exception:
        st3 = {}
    battle3 = st3.get('battle') or {}
    if battle3.get('active') and battle3.get('active_stack') != -1:
        return {'ok': True, 'status': 'completed',
                'active_stack': battle3.get('active_stack'),
                'assessment': assessment,
                'evidence': 'deployment started via key return', 'attempts': attempts}
    return {'ok': False, 'status': 'needs_reconciliation',
            'error': 'battle still in the deployment phase after click/key attempts',
            'attempts': attempts}


@mcp.tool()
def town_info(town: int = 0) -> dict:
    """Read-only town decision dump for building/build-order choices (town_info.json).

    Returns, for every building of the town type: id/name, `built`, engine `state` code+name
    (allowed / already_present / no_resources / prerequires / missing_base / cant_build_today /
    town_not_owned / ...), cost, cost_total, affordable, missing_resources, requirements_satisfied,
    the requirement tree (all/any/none of building ids), missing_requirement_candidates, mode and
    upgrade_of. Also returns the market: available modes and sell->buy `give`/`receive` quotes.
    Read-only: it never flushes a pending UI transaction.
    """
    if isinstance(town, bool) or not isinstance(town, int) or not 0 <= town <= 15:
        return {'ok': False, 'error': 'town must be an integer in 0..15', 'sent': False}
    st, error = _state_or_error()
    if error:
        return {'ok': False, 'error': error}
    agent = _agent()
    try:
        agent.execute(f'town_info {town}', verify=None, result_timeout=10)
    except Exception as exc:
        return {'ok': False, 'error': f'town_info failed: {exc}'}
    path = _dir() / 'town_info.json'
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        return {'ok': False, 'error': f'town_info.json unreadable: {exc}'}
    if not isinstance(data, dict):
        return {'ok': False, 'error': 'town_info.json has unexpected shape'}
    data['ok'] = True
    return data


@mcp.tool()
def army_info(owner: str = 'hero', index: int = 0) -> dict:
    """Read-only army dump with upgrade options (army_info.json).

    For every slot of the hero/town army: slot, creature, count, `upgradable`, and the
    engine-provided upgrade list with per-unit costs (from CGameInfoCallback::fillUpgradeInfo).
    Read-only: it never flushes a pending UI transaction.
    """
    if owner not in ('hero', 'town'):
        return {'ok': False, 'error': "owner must be 'hero' or 'town'", 'sent': False}
    if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index <= 15:
        return {'ok': False, 'error': 'index must be an integer in 0..15', 'sent': False}
    st, error = _state_or_error()
    if error:
        return {'ok': False, 'error': error}
    agent = _agent()
    try:
        agent.execute(f'army_info {owner} {index}', verify=None, result_timeout=10)
    except Exception as exc:
        return {'ok': False, 'error': f'army_info failed: {exc}'}
    path = _dir() / 'army_info.json'
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        return {'ok': False, 'error': f'army_info.json unreadable: {exc}'}
    if not isinstance(data, dict):
        return {'ok': False, 'error': 'army_info.json has unexpected shape'}
    data['ok'] = True
    return data


@mcp.tool()
def ui_tree() -> dict:
    """Dump the client widget tree (windows + buttons) for client-side dialogs.

    Some interactions (shipyard, quests, battle dialogs) are client windows, not server
    queries, so they never appear in state['query'].  This reads the bridge ui_tree dump and
    returns each window with its buttons; combine with the `click` action to answer them.

    Read-only: it never flushes a pending recruitment BUY and never closes town/puzzle windows.
    """
    st, error = _state_or_error()
    if error:
        return {'ok': False, 'error': error}
    agent = _agent()
    try:
        agent.execute('ui_tree', verify=None, result_timeout=10)
    except Exception as exc:
        return {'ok': False, 'error': f'ui_tree failed: {exc}'}
    path = _dir() / 'ui_tree.json'
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        return {'ok': False, 'error': f'ui_tree unreadable: {exc}'}

    def collect(node, buttons: list) -> None:
        cls = str(node.get('cls') or '')
        if cls.endswith('CButton'):
            buttons.append({'cls': cls, 'x': node.get('x'), 'y': node.get('y'),
                            'w': node.get('w'), 'h': node.get('h')})
        for child in node.get('children') or []:
            if isinstance(child, dict):
                collect(child, buttons)

    windows = []
    for window in data.get('windows') or []:
        root = window.get('root') or {}
        buttons: list = []
        collect(root, buttons)
        windows.append({'cls': root.get('cls'), 'x': root.get('x'), 'y': root.get('y'),
                        'w': root.get('w'), 'h': root.get('h'), 'buttons': buttons})
    return {'ok': True, 'windows': windows}


def _battle_start_button() -> tuple[int, int] | None:
    """Read the bridge ui_tree dump and pick the battle window's wide bottom button."""
    path = _dir() / 'ui_tree.json'
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    best: tuple[int, int] | None = None

    def walk(node) -> None:
        nonlocal best
        if not isinstance(node, dict):
            return
        cls = str(node.get('cls') or '')
        x, y, w, h = (node.get(key) for key in ('x', 'y', 'w', 'h'))
        if (cls.endswith('CButton') and isinstance(x, int) and isinstance(y, int)
                and isinstance(w, int) and w >= 100 and y >= 600):
            height = h if isinstance(h, int) and h > 0 else 36
            centre = (x + w // 2, y + height // 2)
            if best is None or centre[0] > best[0]:
                best = centre
        for child in node.get('children') or []:
            walk(child)

    for window in data.get('windows') or []:
        root = window.get('root') or {}
        if 'Battle' in str(root.get('cls') or ''):
            walk(root)
    return best


@mcp.tool()
def game_screenshot(path: str | None = None) -> object:
    """Screenshot of the off-screen game window (image content when supported by the SDK).

    path: explicit output path (recommended for evidence: use var/runs/<run>/shots/...).
    Default: var/shots/current.png - deliberately an untracked path.  The old default
    var/shots/mcp_v2.png is a git-tracked file: a routine capture used to overwrite it and dirty
    the worktree (D-014 ④), so it must never be the implicit target again.

    AV.1a: the capture is bound to the CURRENT session client PID/HWND and writes a
    `<path>.json` freshness sidecar (capture wall/monotonic time, hwnd, pid, window title/rect,
    source size, candidates).  If a live current window cannot be established, this returns an
    explicit stale/failed result instead of an old image.
    """
    target = Path(path) if path else (ROOT / 'var' / 'shots' / 'current.png')
    agent = _agent()
    captured: dict | None = None
    try:
        if hasattr(agent, 'capture_screenshot'):
            captured = agent.capture_screenshot(target)
            saved = Path(captured['path'])
        else:  # legacy/fake agents in offline fixtures
            saved = agent.shot(target)
    except Exception as exc:  # noqa: BLE001 - report freshness/capture failure explicitly
        text = f'{type(exc).__name__}: {exc}'
        status = 'stale' if 'stale' in text.lower() or 'no live window' in text.lower() else 'capture_failed'
        return {'ok': False, 'status': status, 'error': text, 'path': str(target)}
    if Image is not None:
        try:
            return Image(path=str(saved))
        except Exception:
            pass
    result = {'ok': True, 'path': str(saved), 'bytes': saved.stat().st_size}
    if captured and captured.get('meta'):
        result['capture'] = captured['meta']
        if captured.get('sidecar'):
            result['sidecar'] = captured['sidecar']
    return result


# ------------------------------------------------------------------ recording sidecars (§5.2 / T8)
# The recorder process (tools/vcmi_overlay_recorder.py) writes video.mp4 + meta.json + health.jsonl
# + health_summary.json.  The MCP side binds the logical evidence: <out>/identity.json at start and
# <out>/segment.json at stop, appending one line to <state>/recording_segments.jsonl per clip.
# _RECORDING_SEGMENTS_FILE is declared with the other evidence-chain constants near the top.
_HEALTH_SUMMARY_FILE = 'health_summary.json'


def _read_json_file(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _read_health_summary(out: Path) -> dict:
    """T8 health_summary.json, or an explicit unavailable record (never raises)."""
    path = Path(out) / _HEALTH_SUMMARY_FILE
    summary = _read_json_file(path)
    if summary is None:
        return {'available': False, 'path': str(path),
                'reason': 'health_summary.json missing or unreadable'}
    return {'available': True, 'path': str(path), **summary}


def _video_record(out: Path, meta: dict) -> dict:
    """video.mp4 identity for the segment: path/bytes/full sha256 + the recorder meta fields."""
    video_path = Path(str(meta.get('video') or (Path(out) / 'video.mp4')))
    exists = video_path.exists()
    video_bytes = None
    if exists:
        try:
            video_bytes = video_path.stat().st_size
        except OSError:
            video_bytes = None
    record = {'path': str(video_path), 'exists': exists,
              'bytes': video_bytes,
              'sha256': _file_sha256(video_path) if exists else None,
              'meta': {key: meta.get(key) for key in
                       ('ok', 'frames', 'fps_target', 'fps_actual', 'height', 'canvas', 'crf',
                        'elapsed', 'missed_slots', 'duplicated_frames', 'cache_removed')
                       if meta.get(key) is not None}}
    return record


def _actions_window(started_at, stopped_at) -> dict:
    """Ledger entries inside this recording window (count + first/last ts + action names)."""
    import datetime
    low = float(started_at) - 5.0 if isinstance(started_at, (int, float)) else None
    high = float(stopped_at) + 5.0 if isinstance(stopped_at, (int, float)) else None
    entries: list[dict] = []
    try:
        lines = (_dir() / 'actions.jsonl').read_text(
            encoding='utf-8', errors='replace').splitlines()
    except OSError:
        lines = []
    for line in lines:
        text = line.strip()
        if not text:
            continue
        try:
            entry = json.loads(text)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        try:
            stamp = datetime.datetime.strptime(str(entry.get('ts')), '%Y-%m-%dT%H:%M:%S')
            when = stamp.timestamp()
        except (TypeError, ValueError):
            continue
        if low is not None and when < low:
            continue
        if high is not None and when > high:
            continue
        entries.append(entry)
    return {'count': len(entries),
            'first_ts': entries[0].get('ts') if entries else None,
            'last_ts': entries[-1].get('ts') if entries else None,
            'actions': [entry.get('action') for entry in entries][:200],
            'window_start': low, 'window_stop': high}


def _latest_restore_ref() -> dict | None:
    """The newest restore.json receipt (N1) as the segment's restore reference, if any.

    ISSUE-01: a restore receipt written by a previous run must never be attached to the current
    run's clip.  The active file is reset by _rotate_run(), and this second guard also ignores a
    receipt whose committed run_id differs from the current run (legacy dirs / crash leftover).
    """
    data = _read_json_file(_dir() / 'restore.json')
    if not data:
        return None
    committed = data.get('committed') if isinstance(data.get('committed'), dict) else {}
    owner_run = committed.get('run_id') or data.get('run_id')
    current_run = _run_identity().get('run_id')
    if owner_run and current_run and str(owner_run) != str(current_run):
        return None
    return {key: data.get(key) for key in
            ('kind', 'slot', 'save_name', 'file', 'file_sha256', 'continuity', 'target_proof',
             'rollback', 'committed', 'at') if data.get(key) is not None}


def _last_recording_segment() -> dict | None:
    """Newest appended recording segment belonging to the ACTIVE run (ISSUE-01).

    A clip from another run must not become the parent of this run's first clip, so lines whose
    run_id differs from run.json are skipped even if an older state dir still mixes them.
    """
    path = _dir() / _RECORDING_SEGMENTS_FILE
    try:
        lines = [line for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]
    except OSError:
        return None
    current_run = _run_identity().get('run_id')
    for line in reversed(lines):
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        owner = data.get('run_id')
        if owner and current_run and str(owner) != str(current_run):
            continue
        return data
    return None


def _recording_identity_extra(identity: dict) -> dict:
    """Client/build/contract facts for identity.json (read-only files, never a game command)."""
    extra: dict = {'protocol': None, 'exe_sha256': identity.get('client_sha256'),
                   'contract_built_from_commit': None,
                   'contract_exe_sha256_match': None, 'offscreen': None}
    state_raw = _read_json_file(_dir() / 'state.json') or {}
    extra['protocol'] = state_raw.get('protocol')
    session = _read_json_file(_dir() / 'session.json') or {}
    for note in session.get('notes') or []:
        if not isinstance(note, str):
            continue
        # window_rect=(l, t, r, b) contains spaces, so parse it as one expression first.
        rect = re.search(r'window_rect=\(([^)]*)\)', note)
        if rect and extra.get('window_rect') is None:
            extra['window_rect'] = rect.group(1).strip()
        for token in note.split():
            if '=' not in token:
                continue
            key, _sep, value = token.partition('=')
            key, value = key.strip(), value.strip()
            if key == 'contract_match':
                extra['contract_exe_sha256_match'] = value == 'True'
            elif key == 'pinned_at':
                extra['contract_built_from_commit'] = value
            elif key == 'offscreen':
                extra['offscreen'] = value
    if extra.get('offscreen') is None:
        try:
            extra['offscreen'] = bool(_agent().window_is_offscreen())
        except Exception:  # noqa: BLE001 - identity must never block a recording
            pass
    return extra


def finalize_recording_segment(out, identity: dict | None = None, started_at=None,
                               meta: dict | None = None, recovered: bool = False) -> dict:
    """Write <out>/segment.json and append <state>/recording_segments.jsonl (never raises).

    `out` is the recorder output directory.  Missing health/video/restore files are represented as
    null + reason; the segment still records the identity/run/branch/epoch and the parent chain.
    """
    import datetime
    out = Path(out)
    meta = meta if isinstance(meta, dict) else {}
    identity = dict(identity or {})
    stopped_at = time.time()
    run = _run_identity()
    health = _read_health_summary(out)
    parent = _last_recording_segment()
    segment = {
        'kind': 'recording_segment',
        'segment_id': identity.get('segment_id') or out.name,
        'identity': identity,
        'started_at': started_at,
        'stopped_at': stopped_at,
        'stopped_at_iso': datetime.datetime.now().isoformat(timespec='seconds'),
        'recovered': bool(recovered),
        'video': _video_record(out, meta),
        'health': health,
        'actions_window': _actions_window(started_at, stopped_at),
        'restore_ref': _latest_restore_ref(),
        'parent_segment': (parent or {}).get('segment_id'),
        'parent': ({key: parent.get(key) for key in
                    ('segment_id', 'run_id', 'branch_id', 'epoch')} if parent else None),
        'run_id': run.get('run_id'), 'branch_id': run.get('branch_id'),
        'epoch': run.get('epoch'),
        'identity_file': str(out / 'identity.json'),
    }
    try:
        _atomic_write_json(out / 'segment.json', segment)
    except OSError:
        pass
    try:
        with (_dir() / _RECORDING_SEGMENTS_FILE).open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(segment, ensure_ascii=False) + '\n')
    except OSError:
        pass
    return segment


def _recording_state_path() -> Path:
    return _dir() / 'recording.json'


def _recording_lock_path() -> Path:
    return _dir() / 'recording.lock'


def _evidence_identity() -> dict:
    """R9: identity stamped on evidence: logical run/branch/epoch, owned client and this MCP."""
    identity: dict = {'mcp_pid': os.getpid()}
    try:
        sess = json.loads((_dir() / 'session.json').read_text(encoding='utf-8'))
        if isinstance(sess, dict):
            identity['client_pid'] = sess.get('client_pid')
            identity['session_id'] = sess.get('session_id')
            identity['window_rect'] = sess.get('window_rect')
            identity['client_sha256'] = None
            for note in sess.get('notes') or []:
                if isinstance(note, str) and note.startswith('client_sha256='):
                    identity['client_sha256'] = note.split('=', 1)[1].split()[0]
    except (OSError, ValueError):
        pass
    run = _run_identity()
    identity.update({'run_id': run.get('run_id'), 'branch_id': run.get('branch_id'),
                     'epoch': run.get('epoch'), 'epoch_started_at': run.get('epoch_started_at')})
    return identity


def _acquire_recording_lock(identity: dict) -> dict:
    """R9: atomic singleton lock so two MCP processes can never start two recorders."""
    from auto_heros3.recording.lock_guard import RecordingLockBusy, recording_lock_guard
    try:
        with recording_lock_guard(_recording_lock_path()):
            return _acquire_recording_lock_guarded(identity)
    except RecordingLockBusy:
        return {'ok': False, 'error': 'recording_lock_busy', 'retryable': True}


def _acquire_recording_lock_guarded(identity: dict) -> dict:
    path = _recording_lock_path()
    for _ in range(3):
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                owner = dict(identity, mcp_pid=os.getpid())
                if _RECORDING_PREPARING is not None:
                    owner['preparing_token'] = _RECORDING_PREPARING['token']
                os.write(fd, json.dumps(owner, ensure_ascii=False).encode('utf-8'))
            finally:
                os.close(fd)
            return {'ok': True, 'path': str(path)}
        except FileExistsError:
            try:
                current = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                # Another process may have created the lock but not finished
                # writing its identity. An unreadable lock is not a dead owner.
                return {'ok': False, 'error': 'recording_lock_busy', 'retryable': True}
            if not isinstance(current, dict) or not (current.get('pid') or current.get('mcp_pid')):
                return {'ok': False, 'error': 'recording_lock_busy', 'retryable': True}
            owner_pid = (current or {}).get('pid') or (current or {}).get('mcp_pid')
            if current.get('native_pid') and _pid_alive(current['native_pid']):
                return {'ok': False, 'error': 'recording_active', 'lock_owner': current,
                        'reason': 'pending_native_owner_alive'}
            if _pid_alive(owner_pid) and int(owner_pid) != os.getpid():
                return {'ok': False, 'error': 'recording_active', 'lock_owner': current}
            if owner_pid and int(owner_pid) == os.getpid():
                if (_RECORDING_PREPARING is not None and
                        current.get('preparing_token') == _RECORDING_PREPARING['token']):
                    return {'ok': False, 'error': 'recording_start_in_progress',
                            'lock_owner': current, 'retryable': True}
                rec = _RUNTIME.recorder
                proc = rec.get('proc')
                if rec.get('client') is not None or rec.get('active') or (
                        proc is not None and proc.poll() is None):
                    return {'ok': False, 'error': 'recording_active',
                            'lock_owner': current, 'reason': 'same_process_handle_alive'}
            try:
                path.unlink()
            except OSError:
                pass
        except OSError as exc:
            return {'ok': False, 'error': f'recording_lock_failed: {exc}'}
    return {'ok': False, 'error': 'recording_lock_busy'}


def _release_recording_lock() -> bool:
    from auto_heros3.recording.lock_guard import RecordingLockBusy, recording_lock_guard
    try:
        with recording_lock_guard(_recording_lock_path()):
            return _release_recording_lock_guarded()
    except RecordingLockBusy:
        return False


def _release_recording_lock_guarded(*, allow_dead_owner: bool = False) -> bool:
    path = _recording_lock_path()
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            return False
        owner = int((data or {}).get('mcp_pid') or 0)
        if owner == os.getpid() or (allow_dead_owner and owner and not _pid_alive(owner)
                                   and not _pid_alive(data.get('native_pid'))):
            path.unlink()
            return True
    except (OSError, ValueError, TypeError):
        pass
    return False


def _bind_recording_native_owner(rec: dict) -> None:
    """Make the native PID discoverable before any subsequent publication I/O."""
    from auto_heros3.recording.lock_guard import recording_lock_guard
    with recording_lock_guard(_recording_lock_path()):
        owner = json.loads(_recording_lock_path().read_text(encoding='utf-8'))
        if owner.get('mcp_pid') != os.getpid():
            raise RuntimeError('recording_lock_owner_changed')
        native_pid = rec.get('native_pid') or getattr(rec.get('proc'), 'pid', None)
        native_created = None
        if native_pid:
            try:
                import psutil
                native_created = psutil.Process(int(native_pid)).create_time()
            except Exception:  # noqa: BLE001 - identity metadata must not break the recording
                native_created = None
        owner.update(native_pid=native_pid, native_create_time=native_created,
                     dir=str(rec['dir']), recording_run_id=rec['recording_run_id'])
        _recording_write_json(_recording_lock_path(), owner)


def _read_recording_state() -> dict:
    try:
        data = json.loads(_recording_state_path().read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _pid_alive(pid) -> bool:
    try:
        import psutil
        return bool(pid) and psutil.pid_exists(int(pid))
    except Exception:
        return False


def _obs_recorder_exe() -> Path:
    env = os.environ.get('AUTO_HEROS3_OBS_RECORDER_EXE')
    if env:
        return Path(env)
    base = ROOT / 'platform' / 'obs-recorder' / 'build-media' / 'bin'
    return base / 'auto-heros3-recorder.exe'


def _size_cap_mb(max_segment_gb: float) -> int:
    """Conservative MiB threshold so keyframe-aligned mp4_output stays under the GB cap."""
    if not max_segment_gb or max_segment_gb <= 0:
        return 0
    return max(1, int(float(max_segment_gb) * 1_000_000_000 / (1024 * 1024) * 0.98))


def _libobs_start_client(out: Path, *, client_pid: int, audio_raw: Path,
                         audio_framed: Path | None = None,
                         audio_framed_live: bool = False,
                         audio_framed_transport: str = 'file',
                         audio_sdl_sha256: str = '',
                         pending_owner: dict | None = None,
                         max_time_sec: int, max_size_mb: int = 0,
                         overlay_path: Path | None = None) -> tuple[object, dict]:
    """Create/connect/prepare/start one native recorder process for a run."""
    from auto_heros3.recording.obs_backend import ObsRecorder
    from auto_heros3.recording.native_artifacts import NativeArtifactsError, load_native_artifacts
    if audio_framed_transport not in ('file', 'shared_memory'):
        raise NativeArtifactsError('audio_framed_transport_invalid', str(audio_framed_transport))
    if audio_framed_transport == 'shared_memory' and (
            not audio_framed or not audio_framed_live or int(client_pid) <= 0 or audio_raw):
        raise NativeArtifactsError('audio_framed_transport_invalid',
                                   'shared_memory requires live framed identity and an owned capture PID')
    artifacts = load_native_artifacts(ROOT)
    if _obs_recorder_exe().resolve() != artifacts['recorder_exe']:
        raise NativeArtifactsError('native_recorder_override_mismatch', str(_obs_recorder_exe()))
    if audio_sdl_sha256 and audio_sdl_sha256 != artifacts['private_sdl_sha256']:
        raise NativeArtifactsError('native_session_sdl_mismatch',
                                   'session uses a different SDL checkpoint; restart the session')
    # Persist exactly which verified bytes this run was about to launch. These
    # hashes describe build identity, not a successful media acceptance result.
    _recording_write_json(Path(out) / 'native-artifacts.json', {
        'source_commit': artifacts['source_commit'],
        'checkpoint_path': str(artifacts['checkpoint_path']),
        'checkpoint_sha256': artifacts['checkpoint_sha256'],
        'artifacts': artifacts['artifacts'],
        # P2-2: an explicit development session stays distinguishable from release evidence.
        'dev_build': bool(artifacts.get('dev_build')),
        'release_evidence': bool(artifacts.get('release_evidence', not artifacts.get('dev_build'))),
    })
    client = ObsRecorder(artifacts['recorder_exe'], obs_dir=artifacts['obs_dir'],
                         outputs_module=artifacts['outputs_module'],
                         on_spawn=(lambda owner: _libobs_register_pending_owner(
                             owner, pending_owner, capture_identity=False)) if pending_owner is not None else None,
                         log_path=Path(out) / 'server.log')
    try:
        if pending_owner is not None:
            _libobs_register_pending_owner(client, pending_owner)
        client.connect()
        if pending_owner is not None:
            _libobs_register_pending_owner(client, pending_owner)
        prep = client.prepare(Path(out), window_pid=int(client_pid),
                              audio_raw=Path(audio_raw) if audio_raw else None,
                              audio_framed=Path(audio_framed) if audio_framed else None,
                              audio_framed_live=bool(audio_framed_live),
                              audio_framed_transport=audio_framed_transport,
                              max_time_sec=int(max_time_sec), max_size_mb=int(max_size_mb),
                              overlay_path=overlay_path, duration_ms=0)
        if not prep.get('ok'):
            raise RuntimeError(f"prepare failed: {prep.get('error')}")
        if (audio_framed_transport == 'shared_memory'
                and prep.get('audio_framed_transport') != 'shared_memory'):
            raise NativeArtifactsError('native_audio_transport_unconfirmed',
                                       'native prepare did not confirm shared_memory; refusing file fallback')
        start = client.start_recording()
        if not start.get('ok'):
            raise RuntimeError(f"start failed: {start.get('error')}")
        return client, prep
    except Exception:
        if pending_owner is not None:
            # connect may have spawned before it failed. Preserve that owner
            # before returning the exception to the run-level rollback path.
            try:
                _libobs_register_pending_owner(client, pending_owner)
            except Exception as ownership_exc:
                pending_owner['ownership_error'] = f'{type(ownership_exc).__name__}: {ownership_exc}'
            raise
        try:
            client.close(force=True)
        except Exception:
            pass
        raise


def _libobs_mark_run_failed(out: Path, reason: str) -> None:
    try:
        from auto_heros3.recording.recording_manifest import RecordingManifest
        m = RecordingManifest.load(Path(out) / 's4b')
        state = m.data.get('state')
        if state in ('complete', 'partial', 'failed'):
            return
        m.transition_run('failed', reason=reason)
    except Exception:
        pass


def _libobs_run_snapshot(out: Path, manifest_state: str | None = None) -> dict:
    files = []
    for p in sorted(Path(out).rglob('*.mp4')):
        files.append({'name': p.name, 'path': str(p), 'bytes': p.stat().st_size})
    return {'dir': str(out), 'manifest': str(Path(out) / 's4b' / 'manifest.json'),
            'manifest_state': manifest_state, 'files': files}


def _libobs_write_fault_snapshot(path: Path, data: dict) -> None:
    """Durable fault evidence; unlike the compatibility writer, never swallow I/O failure."""
    tmp = path.with_name(path.name + '.tmp')
    try:
        with tmp.open('xb') as handle:
            handle.write(json.dumps(data, ensure_ascii=False, sort_keys=True).encode('utf-8'))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _libobs_snapshot_watchdog_fault(rec: dict, reason, *, native_status: dict | None = None,
                                   status_exception: dict | None = None) -> dict:
    """Save observations BEFORE closing this host, without inventing a last-moment status."""
    fault_id = uuid.uuid4().hex
    out = Path(rec['dir'])
    path = out / f'watchdog-fault-{fault_id}.json'
    artifact_path = out / 'native-artifacts.json'
    artifact_error = None
    try:
        artifacts = json.loads(artifact_path.read_text(encoding='utf-8'))
        if not isinstance(artifacts, dict):
            raise ValueError('native artifacts is not an object')
    except (OSError, ValueError) as exc:
        artifacts = None
        artifact_error = f'{type(exc).__name__}: {exc}'
    observed_at = time.time()
    document = {
        'schema': 'a3-watchdog-fault/1', 'fault_id': fault_id,
        'recording_run_id': rec.get('recording_run_id'), 'dir': str(out),
        'reason': reason, 'observed_at': observed_at, 'monotonic_ns': time.monotonic_ns(),
        'observation_point': 'before_native_process_cleanup',
        'identity': rec.get('identity'), 'native_pid': rec.get('native_pid'),
        'native_identity': rec.get('native_identity'), 'config': rec.get('config'),
        'native_status': native_status,
        'last_status_observation': rec.get('last_native_status'),
        'status_exception': status_exception, 'last_health': rec.get('last_health'),
        'artifact_manifest': {'path': str(artifact_path), 'data': artifacts, 'error': artifact_error},
    }
    reference = {'fault_id': fault_id, 'path': str(path), 'saved': False,
                 'recording_run_id': rec.get('recording_run_id'), 'reason': reason,
                 'observed_at': observed_at, 'error': None}
    try:
        _libobs_write_fault_snapshot(path, document)
        reference['saved'] = True
    except Exception as exc:  # diagnostic failure must not prevent bounded owner cleanup
        reference['error'] = f'{type(exc).__name__}: {exc}'
        # Retain the observation in state/result if this output directory is
        # unwritable. saved=false remains explicit even if another write works.
        reference['unsaved_snapshot'] = document
    rec.setdefault('watchdog_faults', []).append(reference)
    return reference


def _libobs_watchdog(rec: dict) -> None:
    stop_event = rec.get('watchdog_stop')
    if stop_event is None:
        return
    last_health = 0.0
    while not stop_event.wait(0.75):
        if rec.get('stop_requested') or rec.get('restarting'):
            continue
        client = rec.get('client')
        proc = rec.get('proc')
        if client is None:
            continue
        if proc is not None and proc.poll() is not None:
            _libobs_restart_after_death(rec, proc.returncode)
            continue
        if proc is None and not client.alive():
            _libobs_restart_after_death(rec, None)
            continue
        # PID liveness is not recording health.  Ask the native host whether the
        # output is still active; a live process with a stopped encoder/disk-full
        # output must not be reported as recording.
        now = time.monotonic()
        if now - last_health >= 2.0:
            last_health = now
            try:
                native = client.status(timeout=3.0)
            except Exception as exc:  # noqa: BLE001
                rec['last_health'] = {'ok': False, 'error': f'{type(exc).__name__}: {exc}',
                                      'at': time.time()}
                if not rec.get('stop_requested'):
                    _libobs_restart_after_death(rec, 'status_failed', force=True,
                        status_exception={'type': type(exc).__name__, 'message': str(exc)})
                continue
            rec['last_native_status'] = {'recording_run_id': rec.get('recording_run_id'),
                                         'observed_at': time.time(),
                                         'monotonic_ns': time.monotonic_ns(), 'response': native}
            framed = native.get('framed_audio') or {}
            framed_bad = bool(framed.get('enabled')) and (
                not framed.get('opened') or framed.get('error_code') or
                not framed.get('packet_integrity_ok', False) or
                not framed.get('stream_integrity_ok', False) or
                not framed.get('timeline_ok', False) or
                int(framed.get('submitted_gaps') or 0) != 0)
            rec['last_health'] = {'ok': True, 'active': bool(native.get('active')),
                                  'state': native.get('state'),
                                  'framed_error': framed.get('error_code') if framed_bad else '',
                                  'at': time.time()}
            if not native.get('active') and not rec.get('stop_requested'):
                _libobs_restart_after_death(rec, 'native_output_inactive', force=True,
                                           native_status=native)
            elif framed_bad and not rec.get('stop_requested'):
                _libobs_restart_after_death(rec, 'framed_audio_failed', force=True,
                                           native_status=native)


def _libobs_restart_after_death(rec: dict, returncode, *, force: bool = False,
                               native_status: dict | None = None,
                               status_exception: dict | None = None) -> None:
    lock = rec.get('restart_lock')
    if lock is None:
        return
    with lock:
        if rec.get('stop_requested') or not rec.get('config'):
            rec['restarting'] = False
            return
        rec['restarting'] = True
        proc = rec.get('proc')
        client = rec.get('client')
        if proc is not None and proc.poll() is None and not force:
            rec['restarting'] = False
            return
        if proc is None and client is not None and client.alive() and not force:
            rec['restarting'] = False
            return
        old_out = Path(rec.get('dir') or '')
        old_run_id = rec.get('recording_run_id')
        fault = _libobs_snapshot_watchdog_fault(rec, returncode, native_status=native_status,
                                               status_exception=status_exception)
        try:
            old_client = rec.get('client')
            if old_client is not None:
                old_client.close(force=True)
            if not _libobs_owned_process_exited(rec):
                raise RuntimeError('previous native process exit unconfirmed')
        except Exception as exc:
            rec['restarting'] = False
            _libobs_abort_start(rec, f'restart_cleanup_failed: {type(exc).__name__}: {exc}',
                                restart_owned=True, failure_code='native_restart_failed')
            return
        _libobs_mark_run_failed(old_out, f'native_recorder_died rc={returncode}')
        old_snap = _libobs_run_snapshot(old_out, 'failed')
        old_snap['recording_run_id'] = old_run_id
        old_snap['watchdog_fault'] = fault
        rec.setdefault('runs', []).append(old_snap)
        cfg = dict(rec.get('config') or {})
        # Deterministic race-injection hook for tests: pause after closing the
        # old owner but before creating the replacement.
        try:
            delay = float(os.environ.get('AUTO_HEROS3_TEST_RESTART_DELAY_S', '0'))
        except ValueError:
            delay = 0.0
        if delay > 0:
            deadline = time.time() + delay
            while time.time() < deadline and not rec.get('stop_requested'):
                time.sleep(0.05)
            if rec.get('stop_requested'):
                rec.update({'client': None, 'proc': None, 'active': False,
                            'restarting': False})
                return
        n = int(rec.get('restart_count') or 0) + 1
        new_out = old_out.parent / f'{old_out.name}-r{n}'
        new_out.mkdir(parents=True, exist_ok=True)
        from auto_heros3.recording.recording_manifest import RecordingManifest
        new_run_id = f'{old_run_id or "obs"}-r{n}'
        new_client = None
        rec['_starting_client_registered'] = False
        try:
            m = RecordingManifest.create(
                new_out / 's4b', recording_run_id=new_run_id,
                owner_token=f'mcp-{os.getpid()}-{new_run_id}', backend='libobs',
                game_identity=rec.get('identity') or {},
                metadata={'restart_of': old_run_id, 'restart_count': n})
            rec.update(dir=new_out, manifest=new_out / 's4b' / 'manifest.json',
                       recording_run_id=new_run_id)
            client, prep = _libobs_start_client(
                new_out, client_pid=int(cfg['client_pid']),
                audio_raw=Path(cfg['audio_raw']) if cfg.get('audio_raw') and not cfg.get('audio_framed') else None,
                audio_framed=Path(cfg['audio_framed']) if cfg.get('audio_framed') else None,
                audio_framed_live=bool(cfg.get('audio_framed_live')),
                audio_framed_transport=cfg['audio_framed_transport'],
                audio_sdl_sha256=cfg.get('audio_sdl_sha256', ''),
                pending_owner=rec,
                max_time_sec=int(cfg['max_time_sec']), max_size_mb=int(cfg.get('max_size_mb') or 0),
                overlay_path=Path(cfg['overlay_path']) if cfg.get('overlay_path') else None)
            new_client = client
            rec.update({'client': client, 'proc': client.proc, 'native_pid': client.pid, 'dir': new_out,
                        'manifest': new_out / 's4b' / 'manifest.json',
                        'recording_run_id': new_run_id, 'active': True})
            _libobs_capture_process_owner(rec)
            _bind_recording_native_owner(rec)
            m.transition_run('recording')
        except Exception as exc:  # noqa: BLE001
            if new_client is not None or rec.get('_starting_client_registered'):
                rec['restarting'] = False
                _libobs_abort_start(rec, f'restart_failed: {type(exc).__name__}: {exc}',
                                    restart_owned=True)
                return
            _libobs_mark_run_failed(new_out, f'restart_failed: {type(exc).__name__}: {exc}')
            rec.update({'client': None, 'proc': None, 'active': False, 'restarting': False,
                        'recording_failed': f'restart_failed: {type(exc).__name__}: {exc}',
                        'last_error': str(exc), 'dir': new_out,
                        'manifest': str(new_out / 's4b' / 'manifest.json')})
            try:
                stop_event = rec.get('watchdog_stop')
                if stop_event is not None:
                    stop_event.set()
            except Exception:
                pass
            _release_recording_lock()
            _overlay('event', f'libobs 录制重启失败: {exc}')
            return
        rec.update({'client': client, 'proc': client.proc, 'dir': new_out,
                    'manifest': new_out / 's4b' / 'manifest.json',
                    'recording_run_id': new_run_id, 'restarting': False,
                    'restart_count': n, 'active': True,
                    'config': cfg, 'last_restart': {
                        'from': old_run_id, 'to': new_run_id,
                        'native_returncode': returncode, 'time': time.time(),
                        'fault_id': fault['fault_id'], 'fault_path': fault['path'],
                        'fault_saved': fault['saved'], 'fault_error': fault['error']}})
        # Old observations belong to the old host; its immutable fault record
        # keeps them. Do not label them as the replacement's last status.
        rec.pop('last_native_status', None)
        try:
            rec.setdefault('runs', []).append(_libobs_run_snapshot(
                new_out, 'recording') | {'recording_run_id': new_run_id})
            _libobs_publish_state(rec)
            _overlay('event', f'libobs 录制器退出 rc={returncode}，已重启 r{n} 继续录制')
        except Exception as exc:
            _libobs_abort_start(rec, f'restart_publish_failed: {type(exc).__name__}: {exc}',
                                restart_owned=True)


def _active_recording_info() -> dict | None:
    """Cross-backend singleton check used before any start.

    A live in-memory handle wins; otherwise a recording.json whose native PID is alive
    belongs to another MCP (or to a recorder left by us) and must not be duplicated.
    """
    rec = _RUNTIME.recorder
    proc = rec.get('proc')
    if rec.get('client') is not None or rec.get('active'):
        return {'backend': rec.get('backend') or 'legacy', 'dir': rec.get('dir'),
                'pid': getattr(proc, 'pid', None), 'source': 'runtime'}
    if proc is not None and proc.poll() is None:
        return {'backend': rec.get('backend') or 'legacy', 'dir': rec.get('dir'),
                'pid': getattr(proc, 'pid', None), 'source': 'process'}
    record = _read_recording_state()
    if record.get('dir') and _pid_alive(record.get('pid')):
        return {'backend': record.get('backend') or 'unknown', 'dir': record.get('dir'),
                'pid': record.get('pid'), 'source': 'recording.json'}
    return None


def _select_native_audio_source(audio_framed: str = '', audio_framed_live: bool = False,
                                audio_framed_transport: str = '',
                                *, identity: dict | None = None) -> dict:
    """Select from the running session, never from leftover files or current env."""
    from auto_heros3.recording.native_artifacts import NativeArtifactsError
    if audio_framed_transport not in ('', 'file', 'shared_memory'):
        raise NativeArtifactsError('audio_framed_transport_invalid', str(audio_framed_transport))
    if audio_framed:
        # Explicit replay/live fixture diagnostics are a conscious source
        # override, not an automatic fallback for a broken session source.
        path = Path(audio_framed)
        if not path.is_absolute():
            path = _dir() / path
        if not path.is_file():
            raise NativeArtifactsError('audio_framed_missing', str(path))
        transport = audio_framed_transport or 'file'
        if transport == 'shared_memory' and not audio_framed_live:
            raise NativeArtifactsError('audio_framed_transport_invalid', 'shared_memory is live-only')
        return {'audio_raw': None, 'audio_framed': path,
                'audio_framed_live': bool(audio_framed_live),
                'audio_framed_transport': transport,
                'audio_route': 'explicit_framed', 'audio_sdl_sha256': ''}
    try:
        agent = _agent()
        session = agent.session or agent._load_session()
    except Exception as exc:
        raise NativeArtifactsError('native_audio_session_unavailable',
                                   f'{type(exc).__name__}: {exc}') from exc
    if session is None:
        raise NativeArtifactsError('native_audio_session_missing', 'start a new session')
    try:
        session_alive = session.alive()
    except Exception as exc:
        raise NativeArtifactsError('native_audio_session_unavailable',
                                   f'cannot verify owned client: {type(exc).__name__}: {exc}') from exc
    if not session_alive:
        raise NativeArtifactsError('native_audio_session_dead',
                                   'owned client PID/create-time/executable no longer match; start a new session')
    if identity and (session.client_pid != identity.get('client_pid')
                     or session.session_id != identity.get('session_id')):
        raise NativeArtifactsError('native_audio_session_mismatch',
                                   'audio session and owned client identity differ')
    driver = getattr(session, 'audio_driver', '')
    explicit = getattr(session, 'audio_driver_explicit', False)
    if driver != 'a3capture' and not (driver == 'disk' and explicit is True):
        raise NativeArtifactsError('native_audio_driver_mismatch',
                                   f'current session driver={driver!r}; restart with a3capture; '
                                   'raw compatibility requires explicitly selected disk')
    capture_file = getattr(session, 'audio_capture_file', '')
    if not capture_file:
        raise NativeArtifactsError('native_session_audio_path_missing', 'restart the session')
    path = Path(capture_file)
    if not path.is_absolute() or not path.is_file():
        raise NativeArtifactsError('native_session_audio_missing', str(path))
    if driver == 'a3capture':
        if audio_framed_transport not in ('', 'shared_memory'):
            raise NativeArtifactsError('native_audio_transport_mismatch',
                                       'session_a3capture requires shared_memory; file is diagnostic-only')
        if not Path(str(path) + '.ready').is_file():
            raise NativeArtifactsError('native_audio_not_ready', str(path) + '.ready')
        sdl_sha = getattr(session, 'audio_sdl_sha256', '')
        if not re.fullmatch(r'[0-9a-f]{64}', sdl_sha):
            raise NativeArtifactsError('native_session_audio_identity_missing', 'restart the session')
        return {'audio_raw': None, 'audio_framed': path, 'audio_framed_live': True,
                'audio_framed_transport': 'shared_memory',
                'audio_route': 'session_a3capture', 'audio_sdl_sha256': sdl_sha}
    if audio_framed_transport not in ('', 'file'):
        raise NativeArtifactsError('native_audio_transport_mismatch', 'disk compatibility has no framed transport')
    return {'audio_raw': path, 'audio_framed': None, 'audio_framed_live': False,
            'audio_framed_transport': 'file',
            'audio_route': 'explicit_session_disk', 'audio_sdl_sha256': ''}


def _libobs_register_pending_owner(client, rec: dict, *, capture_identity: bool = True) -> None:
    pid = client.pid
    if (rec.get('client') is not client or
            (pid is not None and pid != rec.get('native_pid')) or
            (client.proc is not None and client.proc is not rec.get('proc'))):
        rec.update(proc=None, native_pid=None)
        rec.pop('native_process', None)
        rec.pop('native_identity', None)
    rec.update(client=client, active=True, _starting_client_registered=True)
    if client.proc is not None:
        rec['proc'] = client.proc
    elif not rec.get('native_pid'):
        rec['proc'] = None
    if pid is not None:
        rec['native_pid'] = pid
    if getattr(client, 'native_identity', None):
        rec['native_identity'] = dict(client.native_identity)
    _RUNTIME.recorder = rec
    if rec.get('native_pid'):
        # PID publication must precede identity probing and IPC connect waits.
        # A WMI launch reports its PID before create-time/exe can be queried.
        _bind_recording_native_owner(rec)
        if capture_identity or not getattr(client, 'wmi_launched', False) or rec.get('native_identity'):
            _libobs_capture_process_owner(rec)


def _libobs_capture_process_owner(rec: dict) -> None:
    """WMI has no Popen handle; retain a PID-reuse-aware owner before cleanup."""
    previous = rec.get('native_process')
    if previous is not None and previous.pid == rec.get('native_pid'):
        return
    rec.pop('native_process', None)
    if rec.get('proc') is None:
        import psutil
        identity = rec.get('native_identity')
        if getattr(rec['client'], 'wmi_launched', False) and not identity:
            raise RuntimeError('native_process_identity_unavailable')
        owner = psutil.Process(int(rec['native_pid']))
        created = owner.create_time()  # psutil terminate/kill reject PID reuse
        if identity and (identity.get('pid') != owner.pid or identity.get('create_time') != created):
            raise RuntimeError('native_process_identity_changed')
        if Path(owner.exe()).resolve() != Path(rec['client'].exe).resolve():
            raise RuntimeError('native_process_executable_mismatch')
        rec['native_process'] = owner


def _libobs_publish_state(rec: dict) -> None:
    """Persist an already-owned native handle, including failed-start cleanup."""
    _recording_write_json(_recording_state_path(), {
        'pid': rec.get('native_pid') or getattr(rec.get('proc'), 'pid', None), 'dir': str(rec['dir']),
        'started': rec['started'], 'backend': 'libobs', 'identity': rec['identity'],
        'client_pid': rec['config']['client_pid'], 'run_id': rec['identity'].get('run_id'),
        'recording_run_id': rec['recording_run_id'], 'manifest': str(rec['manifest']),
        'config': rec['config'], 'restart_count': rec.get('restart_count', 0),
        'last_restart': rec.get('last_restart'),
        'watchdog_faults': list(rec.get('watchdog_faults') or []),
        'runs': rec.get('runs', []), 'start_cleanup_pending': bool(rec.get('start_cleanup_pending')),
        'recording_failed': rec.get('recording_failed'),
        'native_identity': rec.get('native_identity'),
    })


def _libobs_owned_process_exited(rec: dict) -> bool:
    proc = rec.get('proc') or rec.get('native_process')
    if proc is not None:
        return proc.poll() is not None if hasattr(proc, 'poll') else not proc.is_running()
    import psutil
    if not rec.get('native_pid') or not psutil.pid_exists(int(rec['native_pid'])):
        return True
    identity = rec.get('native_identity')
    if identity:
        owner = psutil.Process(int(identity['pid']))
        return owner.create_time() != identity['create_time']
    return False


def _libobs_abort_start(rec: dict, reason: str, *, restart_owned: bool = False,
                        failure_code: str | None = None) -> dict:
    """Rollback a launched but unpublished recording without abandoning its PID.

    A failed close is not proof of exit. Keep the run active and its persistent
    lock until a later stop can confirm termination, even if evidence I/O fails.
    """
    failure_code = failure_code or rec.get('cleanup_failure_code') or 'native_start_failed'
    pending_code = failure_code.removesuffix('_failed') + '_cleanup_pending'
    rec.update(stop_requested=True, recording_failed=reason, start_cleanup_pending=True,
               cleanup_failure_code=failure_code)
    event = rec.get('watchdog_stop')
    if event is not None:
        event.set()
    errors = []
    restart_lock = rec.get('restart_lock')
    acquired = False
    if restart_lock is not None and not restart_owned:
        acquired = restart_lock.acquire(timeout=5.0)
        if not acquired:
            return {'ok': False, 'backend': 'libobs', 'partial': True,
                    'error': pending_code, 'detail': reason,
                    'dir': str(rec['dir']), 'retryable': True,
                    'process_exit_confirmed': False, 'cleanup_errors': ['restart_lock_timeout']}
    client = rec.get('client')
    proc = rec.get('proc') or rec.get('native_process')

    try:
        if client is not None:
            client.close(force=True)
    except Exception as exc:
        errors.append(f'close: {type(exc).__name__}: {exc}')
    exited = False
    try:
        exited = _libobs_owned_process_exited(rec)
    except Exception as exc:
        errors.append(f'poll: {type(exc).__name__}: {exc}')
    if not exited and proc is not None:
        # close() can discard its own process reference even when terminate
        # failed. This run retains the original owner handle for bounded retry.
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception as exc:
            errors.append(f'terminate: {type(exc).__name__}: {exc}')
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception as kill_exc:
                errors.append(f'kill: {type(kill_exc).__name__}: {kill_exc}')
        try:
            exited = _libobs_owned_process_exited(rec)
        except Exception:
            exited = False
    if acquired:
        restart_lock.release()
    out = Path(rec['dir'])
    _libobs_mark_run_failed(out, reason)
    result = {'ok': False, 'backend': 'libobs', 'partial': True, 'dir': str(out),
              'error': failure_code if exited else pending_code,
              'detail': reason, 'retryable': not exited, 'cleanup_errors': errors,
              'pid': rec.get('native_pid') or getattr(proc, 'pid', None), 'process_exit_confirmed': exited,
              'recording_run_id': rec.get('recording_run_id'),
              'audio_framed_transport': (rec.get('config') or {}).get('audio_framed_transport'),
              'runs': list(rec.get('runs') or []), 'restart_count': rec.get('restart_count', 0),
              'last_restart': rec.get('last_restart'),
              'watchdog_faults': list(rec.get('watchdog_faults') or [])}
    if exited:
        try:
            state = _read_recording_state()
            if state.get('dir') == str(out):
                _recording_state_path().unlink(missing_ok=True)
        except OSError as exc:
            errors.append(f'state cleanup: {exc}')
        _release_recording_lock()
        rec.update(client=None, proc=None, active=False, backend=None,
                   start_cleanup_pending=False, last_stop_result=result,
                   last_stop_token=rec.get('run_token'))
    else:
        rec['active'] = True
        try:
            _libobs_publish_state(rec)
        except Exception as exc:
            errors.append(f'pending state: {type(exc).__name__}: {exc}')
    try:
        _atomic_write_json(out / 'obs-result.json', result)
    except Exception as exc:
        errors.append(f'failure evidence: {type(exc).__name__}: {exc}')
    return result


def _recording_start_libobs(fps: int, height: int, crf: int,
                            rollover_seconds: float, max_segment_gb: float = 1.5,
                            audio_framed: str = "", audio_framed_live: bool = False,
                            audio_framed_transport: str = '') -> dict:
    """Start the current native libobs IPC recorder with verified session audio."""
    if int(fps) != 60 or int(height) != 1080 or float(crf) != 10.0:
        return {'ok': False, 'error': 'unsupported_native_recording_parameters',
                'fps': int(fps), 'height': int(height), 'crf': float(crf),
                'supported': {'fps': 60, 'height': 1080, 'crf': 10}}
    exe = _obs_recorder_exe()
    if not exe.exists():
        return {'ok': False, 'error': 'obs_recorder_missing', 'path': str(exe)}
    identity = _evidence_identity()
    client_pid = identity.get('client_pid')
    if not client_pid:
        return {'ok': False, 'error': 'no_owned_client', 'identity': identity}
    from auto_heros3.recording.native_artifacts import NativeArtifactsError
    try:
        audio = _select_native_audio_source(audio_framed, audio_framed_live,
                                            audio_framed_transport, identity=identity)
    except NativeArtifactsError as exc:
        return {'ok': False, 'error': exc.code, 'detail': exc.detail, 'identity': identity}
    audio_raw, framed_path = audio['audio_raw'], audio['audio_framed']
    audio_framed_live = audio['audio_framed_live']
    lock = _acquire_recording_lock(identity)
    if not lock.get('ok'):
        return {'ok': False, 'error': lock.get('error'), 'owner': lock.get('lock_owner')}
    stamp = time.strftime('%Y%m%d-%H%M%S')
    out = _recordings_root() / f'obs-{stamp}'
    out.mkdir(parents=True, exist_ok=True)
    # 每次 libobs 录制都使用新的侧栏输入，避免把上一局/上一段的 LLM 行带进画面。
    overlay_path = _dir() / 'overlay.jsonl'
    if overlay_path.exists() and overlay_path.stat().st_size > 0:
        try:
            overlay_path.replace(_dir() / 'overlay.jsonl.prev')
        except OSError:
            pass
    if not overlay_path.exists():
        overlay_path.write_text('', encoding='utf-8')
    _overlay('event', '录制开始：libobs 4:3 游戏 + 中文状态栏')
    recording_run_id = f'obs-{stamp}-{os.getpid()}'
    manifest_dir = out / 's4b'
    try:
        from auto_heros3.recording.recording_manifest import RecordingManifest
        run_manifest = RecordingManifest.create(
            manifest_dir, recording_run_id=recording_run_id,
            owner_token=f'mcp-{os.getpid()}-{stamp}', backend='libobs',
            clock_origin_ns=time.time_ns(),
            game_identity=identity, metadata={'rollover_seconds': rollover_seconds})
    except Exception as exc:  # noqa: BLE001
        _release_recording_lock()
        return {'ok': False, 'error': f'manifest_create: {type(exc).__name__}: {exc}'}
    config = {'fps': int(fps), 'height': int(height), 'crf': int(crf),
              'rollover_seconds': float(rollover_seconds) if rollover_seconds else 0.0,
              'client_pid': int(client_pid), 'audio_raw': str(audio_raw) if audio_raw else '',
              'audio_framed': str(framed_path) if framed_path else '',
              'audio_framed_live': bool(audio_framed_live),
              'audio_framed_transport': audio['audio_framed_transport'],
              'audio_route': audio['audio_route'], 'audio_sdl_sha256': audio['audio_sdl_sha256'],
              'max_time_sec': int(rollover_seconds) if rollover_seconds else 900,
              'max_size_mb': _size_cap_mb(max_segment_gb),
              'max_segment_gb': float(max_segment_gb),
              'overlay_path': str(overlay_path)}
    # A run owns its dictionary and locks for its entire lifetime. Old stop
    # waiters/watchdogs must never observe a later run through clear()/update().
    rec = {'proc': None, 'dir': out, 'started': time.time(),
                'backend': 'libobs', 'client': None,
                'manifest': manifest_dir / 'manifest.json',
                'recording_run_id': recording_run_id,
                'config': config, 'identity': identity, 'active': True,
                'restart_count': 0, 'stop_requested': False,
                'watchdog_stop': threading.Event(), 'restart_lock': threading.Lock(),
                'stop_lock': threading.Lock(), 'last_stop_result': None,
                'last_stop_token': None, 'run_token': uuid.uuid4().hex,
                'runs': []}
    try:
        client, prep = _libobs_start_client(
            out, client_pid=int(client_pid), audio_raw=audio_raw,
            audio_framed=framed_path, audio_framed_live=bool(audio_framed_live),
            audio_framed_transport=audio['audio_framed_transport'],
            audio_sdl_sha256=audio['audio_sdl_sha256'],
            pending_owner=rec,
            max_time_sec=config['max_time_sec'], max_size_mb=config['max_size_mb'],
            overlay_path=overlay_path)
        # Own the returned process BEFORE any fallible manifest/evidence write.
        # Admission remains held until either full publication or safe rollback.
        rec.update(proc=client.proc, client=client, native_pid=client.pid)
        _RUNTIME.recorder = rec
        _libobs_capture_process_owner(rec)
        _bind_recording_native_owner(rec)
        run_manifest.transition_run('recording')
        identity.update({'recording_started_at': time.time(), 'backend': 'libobs',
                         'recording_run_id': recording_run_id,
                         'segment_id': f"{identity.get('run_id')}/obs-{stamp}",
                         'output_dir': str(out), 'obs_pid': client.pid,
                         'rollover_seconds': float(rollover_seconds) if rollover_seconds else 0.0})
        _recording_write_json(out / 'identity.json', identity)
        rec['runs'] = [_libobs_run_snapshot(out, 'recording') |
                       {'recording_run_id': recording_run_id}]
        _libobs_publish_state(rec)
        watchdog = threading.Thread(target=_libobs_watchdog, args=(rec,), daemon=True,
                                    name='obs-recorder-watchdog')
        rec['watchdog'] = watchdog
        watchdog.start()
        _overlay('event', f'libobs 录制开始 {fps}fps/{height}p')
    except Exception as exc:  # noqa: BLE001
        reason = f'{type(exc).__name__}: {exc}'
        if rec.get('client') is not None:
            return _libobs_abort_start(rec, reason)
        _libobs_mark_run_failed(out, reason)
        _release_recording_lock()
        return {'ok': False, 'error': reason, 'dir': str(out)}
    return {'ok': True, 'backend': 'libobs', 'dir': str(out),
            'pid': client.pid,
            'client_pid': client_pid, 'session_id': prep.get('session_id'),
            'window': prep.get('window'), 'audio_raw': str(audio_raw) if audio_raw else '',
            'audio_framed': str(framed_path) if framed_path else '',
            'audio_framed_live': bool(audio_framed_live), 'audio_route': audio['audio_route'],
            'audio_framed_transport': audio['audio_framed_transport'],
            'rollover_seconds': float(rollover_seconds) if rollover_seconds else 0.0,
            'max_segment_gb': float(max_segment_gb),
            'max_size_mb': _size_cap_mb(max_segment_gb),
            'recording_run_id': recording_run_id,
            'manifest': str(manifest_dir / 'manifest.json'),
            'identity': identity, 'segments': [], 'restart_count': 0}


def _libobs_recover_state(record: dict) -> dict:
    """Report a native run left by a previous MCP process; never pretend it is a live stop."""
    try:
        lock = json.loads(_recording_lock_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        lock = {}
    owner = (lock or {}).get('mcp_pid')
    if (owner and int(owner) != os.getpid() and _pid_alive(owner) and
            _pid_alive(record.get('pid'))):
        return {'ok': False, 'backend': 'libobs', 'error': 'recording_owned_by_other',
                'dir': record.get('dir'), 'lock_owner': lock,
                'hint': 'another MCP owns this live recorder; do not delete its recovery state'}
    out = Path(record.get('dir') or '')
    if not out.exists():
        _release_recording_lock()
        return {'ok': False, 'backend': 'libobs', 'error': 'recording_dir_missing',
                'dir': str(out), 'partial': True}
    native_result = None
    candidates = [out / 'obs-result.json', out / 'manifest.json']
    candidates += [p for p in out.rglob('manifest.json') if p.parent.name != 's4b']
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                native_result = {'path': str(path), 'data': data}
                break
        except (OSError, ValueError):
            continue
    python_manifest = None
    manifest_state = None
    try:
        pm_path = out / 's4b' / 'manifest.json'
        pm = json.loads(pm_path.read_text(encoding='utf-8'))
        if isinstance(pm, dict):
            python_manifest = {'path': str(pm_path), 'state': pm.get('state'),
                               'recording_run_id': pm.get('recording_run_id'),
                               'segments': [
                                   {'segment_id': x.get('segment_id'), 'index': x.get('index'),
                                    'state': x.get('state'), 'path': x.get('path'),
                                    'bytes': x.get('bytes')}
                                   for x in pm.get('segments') or []]}
            manifest_state = pm.get('state')
    except (OSError, ValueError):
        pass
    # Serialize stale recovery with every claimant. A new owner must not have
    # its state/lock removed by recovery that began from the previous run.
    from auto_heros3.recording.lock_guard import RecordingLockBusy, recording_lock_guard
    lock_cleaned = False
    try:
        with recording_lock_guard(_recording_lock_path()):
            current = _read_recording_state()
            if current and (current.get('dir') != record.get('dir') or current.get('pid') != record.get('pid')):
                return {'ok': False, 'backend': 'libobs', 'error': 'recording_run_changed', 'retryable': True}
            if _pid_alive(record.get('pid')):
                return {'ok': False, 'backend': 'libobs', 'partial': True,
                        'error': 'native_recovery_pending', 'retryable': True, 'dir': str(out)}
            try:
                lock = json.loads(_recording_lock_path().read_text(encoding='utf-8'))
            except FileNotFoundError:
                lock = {}
            owner = lock.get('mcp_pid')
            if owner and owner != os.getpid() and _pid_alive(owner):
                return {'ok': False, 'error': 'recording_owned_by_other', 'lock_owner': lock}
            _recording_state_path().unlink(missing_ok=True)
            lock_cleaned = _release_recording_lock_guarded(allow_dead_owner=True)
    except RecordingLockBusy:
        return {'ok': False, 'backend': 'libobs', 'error': 'recording_lock_busy', 'retryable': True}
    except (OSError, ValueError):
        pass
    _RUNTIME.recorder.update({'proc': None, 'dir': None, 'backend': None, 'client': None})
    return {'ok': False, 'backend': 'libobs', 'recovered': True, 'partial': True,
            'dir': str(out), 'native_result': native_result,
            'python_manifest': (python_manifest or {}).get('path'),
            'manifest_state': manifest_state,
            'python_manifest_summary': python_manifest,
            'audio_framed_transport': (record.get('config') or {}).get('audio_framed_transport'),
            'restart_count': record.get('restart_count', 0),
            'last_restart': record.get('last_restart'),
            'watchdog_faults': record.get('watchdog_faults') or [],
            'lock_cleaned': lock_cleaned,
            'error': 'native_recovery_requires_validation',
            'note': 'previous MCP lost the IPC client; files were not reattached or re-run'}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def _probe_native_media(path: Path) -> dict:
    """Validate the sealed MP4 with ffprobe instead of trusting its existence."""
    import subprocess
    ffprobe = shutil.which('ffprobe')
    if not ffprobe:
        return {'ok': False, 'error': 'ffprobe_missing'}
    try:
        proc = subprocess.run(
            [ffprobe, '-v', 'error', '-show_entries',
             'format=duration,size:stream=codec_type,codec_name,width,height,avg_frame_rate,duration,start_time',
             '-of', 'json', str(path)],
            capture_output=True, text=True, timeout=20)
    except Exception as exc:  # noqa: BLE001
        return {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}
    if proc.returncode != 0:
        return {'ok': False, 'error': (proc.stderr or f'ffprobe rc={proc.returncode}')[-500:]}
    try:
        data = json.loads(proc.stdout or '{}')
    except ValueError as exc:
        return {'ok': False, 'error': f'bad ffprobe json: {exc}'}
    streams = data.get('streams') or []
    video = next((s for s in streams if s.get('codec_type') == 'video'), None)
    audio = next((s for s in streams if s.get('codec_type') == 'audio'), None)
    fmt = data.get('format') or {}
    try:
        duration = float(fmt.get('duration') or 0)
        size = int(fmt.get('size') or 0)
    except (TypeError, ValueError):
        duration, size = 0.0, 0
    return {'ok': bool(video and audio and duration > 0 and size > 0),
            'has_video': bool(video), 'has_audio': bool(audio),
            'video_codec': (video or {}).get('codec_name'),
            'audio_codec': (audio or {}).get('codec_name'),
            'width': (video or {}).get('width'), 'height': (video or {}).get('height'),
            'fps': (video or {}).get('avg_frame_rate'), 'duration_s': duration,
            'video_duration_s': float((video or {}).get('duration') or 0),
            'audio_duration_s': float((audio or {}).get('duration') or 0),
            'bytes': size, 'error': None}


def _recording_stop_libobs(rec: dict | None = None) -> dict:
    rec = _RUNTIME.recorder if rec is None else rec
    if rec.get('start_cleanup_pending'):
        return _libobs_abort_start(rec, rec.get('recording_failed') or 'failed start cleanup retry')
    rec['stop_requested'] = True
    stop_event = rec.get('watchdog_stop')
    if stop_event is not None:
        stop_event.set()
    watchdog = rec.get('watchdog')
    if watchdog is not None:
        try:
            watchdog.join(timeout=3.0)
        except Exception:
            pass
    restart_lock = rec.get('restart_lock')
    if restart_lock is not None:
        if not restart_lock.acquire(timeout=5.0):
            return {'ok': False, 'backend': 'libobs', 'partial': True,
                    'error': 'restart_lock_timeout', 'retryable': True,
                    'dir': str(rec.get('dir') or '')}
    # The watchdog may have restarted while this stop was waiting; only now is the
    # current client/output pair stable.  Never operate on the pre-lock snapshot.
    client = rec.get('client')
    out = rec.get('dir')
    runs = list(rec.get('runs') or [])
    if client is not None and not out:
        _release_recording_lock()
        if restart_lock is not None and restart_lock.locked():
            try:
                restart_lock.release()
            except RuntimeError:
                pass
        return {'ok': False, 'backend': 'libobs', 'partial': True,
                'error': 'recording_output_dir_missing', 'retryable': True}
    if client is None:
        if out:
            _libobs_mark_run_failed(Path(out), 'native_stop_without_client')
            runs.append(_libobs_run_snapshot(Path(out), 'failed') |
                        {'recording_run_id': rec.get('recording_run_id')})
        try:
            _recording_state_path().unlink()
        except OSError:
            pass
        _release_recording_lock()
        if restart_lock is not None and restart_lock.locked():
            try:
                restart_lock.release()
            except RuntimeError:
                pass
        result = {'ok': False, 'backend': 'libobs', 'partial': True,
                  'dir': str(out) if out else None,
                  'error': rec.get('recording_failed') or 'obs_client_missing',
                  'runs': runs,
                  'audio_framed_transport': (rec.get('config') or {}).get('audio_framed_transport'),
                  'restart_count': int(rec.get('restart_count') or 0),
                  'last_restart': rec.get('last_restart'),
                  'watchdog_faults': list(rec.get('watchdog_faults') or [])}
        if out:
            try:
                _atomic_write_json(Path(out) / 'obs-result.json', result)
            except OSError:
                pass
        rec.update({'proc': None, 'dir': None, 'backend': None, 'client': None,
                    'active': False})
        return result
    try:
        status = client.status()
        stop = client.stop()
        client.shutdown()
        client.close()
    except Exception as exc:  # noqa: BLE001
        return _libobs_abort_start(rec, f'native_stop_failed: {type(exc).__name__}: {exc}',
                                   restart_owned=True, failure_code='native_stop_failed')
    finally:
        if restart_lock is not None and restart_lock.locked():
            try:
                restart_lock.release()
            except RuntimeError:
                pass
    files = stop.get('files') or []
    manifest_path = Path(out) / 's4b' / 'manifest.json'
    manifest_summary = {}
    cap_gb = float((rec.get('config') or {}).get('max_segment_gb') or 0)
    cap_bytes = int(cap_gb * 1_000_000_000) if cap_gb > 0 else 0

    def _resolve_file(item, base_dir: Path) -> dict:
        d = dict(item) if isinstance(item, dict) else {'name': Path(str(item)).name}
        name = d.get('name') or Path(str(d.get('path', ''))).name
        path = Path(d.get('path') or (Path(base_dir) / str(name)))
        if not path.exists() and name:
            found = list(Path(base_dir).rglob(str(name)))
            if found:
                path = found[0]
        d['name'] = name
        d['path'] = str(path)
        d['bytes'] = (path.stat().st_size if path.is_file() else
                      int(d.get('size_bytes') or d.get('bytes') or 0))
        return d

    current_files = [_resolve_file(x, Path(out)) for x in files]
    oversized = [f for f in current_files if cap_bytes and int(f.get('bytes') or 0) > cap_bytes]
    validation_errors: list[dict] = []
    segment_states: list[str] = []
    manifest_complete = False
    try:
        from auto_heros3.recording.recording_manifest import RecordingManifest
        m = RecordingManifest.load(Path(out) / 's4b')
        m.transition_run('stopping', reason='native stop returned')
        m.transition_run('finalizing', reason='segments sealed by native recorder')
        for idx, item in enumerate(current_files):
            path = Path(item['path'])
            seg_id = f'{m.data.get("recording_run_id")}/seg-{idx:03d}'
            m.add_segment(seg_id, index=idx, staging_path=str(path))
            if not path.exists() or path.stat().st_size <= 0:
                m.transition_segment(seg_id, 'sealed', path=str(path), bytes=0)
                m.transition_segment(seg_id, 'failed', reason='missing_or_empty_file')
                item['state'] = 'failed'
                validation_errors.append({'index': idx, 'path': str(path),
                                          'error': 'missing_or_empty_file'})
                segment_states.append('failed')
                continue
            size = path.stat().st_size
            m.transition_segment(seg_id, 'sealed', path=str(path), bytes=size)
            m.transition_segment(seg_id, 'validating')
            probe = _probe_native_media(path)
            item['validation'] = probe
            if cap_bytes and size > cap_bytes:
                m.transition_segment(seg_id, 'partial', reason='size_cap_exceeded',
                                     path=str(path), bytes=size, validation=probe)
                item['state'] = 'partial'
                segment_states.append('partial')
                validation_errors.append({'index': idx, 'path': str(path),
                                          'error': 'size_cap_exceeded', 'bytes': size,
                                          'cap_bytes': cap_bytes})
                continue
            if not stop.get('checks_ok'):
                m.transition_segment(seg_id, 'partial', reason='native_checks_failed',
                                     path=str(path), bytes=size, validation=probe)
                item['state'] = 'partial'
                segment_states.append('partial')
                validation_errors.append({'index': idx, 'path': str(path),
                                          'error': 'native_checks_failed'})
                continue
            if not probe.get('ok'):
                m.transition_segment(seg_id, 'failed', reason='ffprobe_validation_failed',
                                     path=str(path), bytes=size, validation=probe)
                item['state'] = 'failed'
                segment_states.append('failed')
                validation_errors.append({'index': idx, 'path': str(path),
                                          'error': probe.get('error') or 'ffprobe_failed'})
                continue
            sha = _sha256_file(path)
            item['sha256'] = sha
            item['audio'] = {'codec': probe.get('audio_codec'),
                             'duration_s': probe.get('audio_duration_s')}
            item['continuity'] = {'native_checks_ok': True}
            m.transition_segment(seg_id, 'validated', path=str(path), bytes=size, sha256=sha,
                                 validation=probe,
                                 audio=item['audio'],
                                 continuity=item['continuity'])
            m.transition_segment(seg_id, 'complete', path=str(path), bytes=size, sha256=sha)
            item['state'] = 'complete'
            segment_states.append('complete')
        all_complete = bool(segment_states) and all(x == 'complete' for x in segment_states)
        manifest_complete = (bool(current_files) and all_complete and
                             bool(stop.get('checks_ok')) and not oversized and not validation_errors)
        m.transition_run('complete' if manifest_complete else 'partial',
                         reason='native_checks_ok=%s media_validated=%s oversized=%d errors=%d' % (
                             bool(stop.get('checks_ok')), all_complete, len(oversized),
                             len(validation_errors)))
        manifest_summary = m.summary()
    except Exception as exc:  # noqa: BLE001
        manifest_summary = {'state': 'manifest_error', 'error': f'{type(exc).__name__}: {exc}'}

    def _norm_file(item, base_dir: Path) -> dict:
        d = _resolve_file(item, base_dir)
        return d

    # Merge by path, with the newest/current validation taking precedence over
    # an earlier unvalidated watchdog snapshot.
    merged = {}
    for run in runs:
        base = Path(run.get('dir') or out)
        for item in run.get('files') or []:
            norm = dict(_norm_file(item, base))
            key = norm.get('path') or norm.get('name')
            if not key:
                continue
            norm.setdefault('state', 'unvalidated')
            norm['run_dir'] = str(base)
            norm['run_state'] = run.get('manifest_state')
            merged[key] = norm
    for item in current_files:
        norm = dict(item)
        key = norm.get('path') or norm.get('name')
        if not key:
            continue
        norm.setdefault('state', 'unvalidated')
        norm['run_dir'] = str(out)
        norm['run_state'] = 'current'
        merged[key] = norm
    all_files = list(merged.values())
    runs.append({'dir': str(out), 'manifest': str(manifest_path),
                 'manifest_state': manifest_summary.get('state'),
                 'recording_run_id': manifest_summary.get('recording_run_id'),
                 'checks_ok': stop.get('checks_ok'), 'files': current_files})
    partial_runs = [r for r in runs
                    if r.get('manifest_state') in ('failed', 'partial', 'manifest_error')]
    # A recorder death that was already recovered by the watchdog intentionally
    # leaves the old run failed.  It is superseded evidence, not a failure of the
    # current run.
    superseded_failed_runs = [
        r for r in partial_runs
        if int(rec.get('restart_count') or 0) > 0
        and Path(r.get('dir') or '') != Path(out)
    ]
    effective_partial_runs = [r for r in partial_runs if r not in superseded_failed_runs]
    all_oversized = [f for f in all_files if cap_bytes and int(f.get('bytes') or 0) > cap_bytes]
    audio_muxed = bool(current_files) and all(
        bool((f.get('validation') or {}).get('has_audio')) for f in current_files)
    checks_ok = (bool(stop.get('checks_ok')) and manifest_complete and
                 not validation_errors and not all_oversized and not effective_partial_runs)
    result = {'ok': checks_ok, 'backend': 'libobs',
              'dir': str(out), 'checks_ok': checks_ok,
              'native_checks_ok': stop.get('checks_ok'),
              'files': all_files, 'current_files': current_files,
              'selftest': stop.get('selftest'),
              'manifest': stop.get('manifest'), 'status': status, 'native': stop,
              'segments': all_files, 'runs': runs, 'partial_runs': partial_runs,
              'superseded_failed_runs': superseded_failed_runs,
              'audio_muxed': audio_muxed, 'recovered': False,
              'validation_errors': validation_errors,
              'segment_states': segment_states,
              'restart_count': int(rec.get('restart_count') or 0),
              'audio_framed_transport': (rec.get('config') or {}).get('audio_framed_transport'),
              'last_restart': rec.get('last_restart'),
              'watchdog_faults': list(rec.get('watchdog_faults') or []),
              'max_segment_gb': cap_gb, 'max_size_mb': (rec.get('config') or {}).get('max_size_mb'),
              'size_cap_bytes': cap_bytes, 'size_cap_exceeded': all_oversized,
              'recording_run_id': manifest_summary.get('recording_run_id'),
              'tail': None,
              'python_manifest': str(manifest_path) if manifest_path.exists() else None,
              'manifest_state': manifest_summary.get('state'),
              'manifest_summary': manifest_summary}
    # Keep the libobs path in the same identity chain as legacy segments; previously it
    # returned without writing segment.json/recording_segments.jsonl.
    identity = rec.get('identity') or {}
    segment = {
        'segment_id': rec.get('recording_run_id'),
        'kind': 'libobs', 'run_id': identity.get('run_id'),
        'branch_id': identity.get('branch_id'), 'epoch': identity.get('epoch'),
        'recording_run_id': rec.get('recording_run_id'),
        'started_at': rec.get('started'), 'stopped_at': time.time(),
        'stopped_at_iso': time.strftime('%Y-%m-%d %H:%M:%S'),
        'parent_segment': rec.get('parent_segment'),
        'files': current_files, 'checks_ok': checks_ok,
        'native_checks_ok': stop.get('checks_ok'), 'audio_muxed': audio_muxed,
        'manifest': str(manifest_path), 'manifest_state': manifest_summary.get('state'),
        'validation_errors': validation_errors,
    }
    try:
        _atomic_write_json(Path(out) / 'segment.json', segment)
    except OSError:
        pass
    try:
        with (_dir() / _RECORDING_SEGMENTS_FILE).open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(segment, ensure_ascii=False) + '\n')
    except OSError:
        pass
    try:
        st_path = stop.get('selftest')
        if st_path and Path(st_path).exists():
            st_doc = json.loads(Path(st_path).read_text(encoding='utf-8'))
            result['tail'] = (st_doc.get('media') or {}).get('tail')
    except (OSError, ValueError):
        result['tail'] = None
    result['segment'] = segment
    try:
        _recording_state_path().unlink()
    except OSError:
        pass
    try:
        _atomic_write_json(Path(out) / 'obs-result.json', result)
    except OSError:
        pass
    _release_recording_lock()
    # Publish idle only after releasing this run's persistent state/lock, so a
    # new start cannot have its files removed by this old stop's cleanup.
    rec.update({'proc': None, 'dir': None, 'backend': None, 'client': None,
                'active': False, 'watchdog_stop': None,
                'watchdog': None, 'restart_lock': None, 'last_health': None})
    return result


@mcp.tool()
@_recording_start_admission
def recording_start(fps: int = 60, height: int = 1080, crf: int = 10,
                    rollover_seconds: float = 0.0,
                    backend: str = 'libobs',
                    max_segment_gb: float = 1.5,
                    audio_framed: str = "",
                    audio_framed_live: bool = False,
                    audio_framed_transport: str = '') -> dict:
    """Passive overlay recording: 16:9 canvas (game 4:3 + reasoning/action panel).

    Runs in a separate process, so reloading this MCP server never interrupts a recording.
    It only captures frames and never issues game commands.

    fps: target frame rate (default 60).  height: canvas height, 768 (1366x768) or
    1080 (1920x1080). crf controls legacy x264 quality; 0 is lossless.
    Native uses fixed 8 Mbps CBR and accepts only the compatibility defaults
    fps=60, height=1080, crf=10; native crf=10 is not a near-lossless CRF claim.
    Frames are streamed straight into the encoder - no intermediate files to clean up.
    backend='libobs' is the native default. Fully off-screen WGC capture may freeze
    the game while the overlay continues updating. For remote off-screen recording
    set AUTO_HEROS3_AUDIO_DRIVER=disk and AUTO_HEROS3_LEGACY_GDI_BITMAP=dib in
    the MCP environment before session_start, then use backend='legacy'.
    Live session a3capture uses shared_memory; the framed file identifies its capture.
    An explicit audio_framed diagnostic defaults to file transport. There is no
    automatic fallback from shared_memory to file when the live transport fails.
    """
    if backend not in ('legacy', 'libobs'):
        return {'ok': False, 'error': 'invalid_backend', 'backend': backend}
    active = _active_recording_info()
    if active is not None:
        return {'ok': False, 'error': 'recording_active', 'backend': active.get('backend'),
                'active': active,
                'hint': 'stop the existing recorder before starting another one'}
    if backend == 'libobs':
        return _recording_start_libobs(int(fps), int(height), int(crf), float(rollover_seconds),
                                           float(max_segment_gb), audio_framed, audio_framed_live,
                                           audio_framed_transport)
    # Selecting the old video backend cannot change a running SDL driver. An
    # old raw file is not evidence that this a3capture session produces disk PCM.
    try:
        session_audio = json.loads((_dir() / 'session.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        session_audio = {}
    if isinstance(session_audio, dict) and session_audio.get('audio_driver') == 'a3capture':
        return {'ok': False, 'error': 'legacy_audio_driver_mismatch',
                'hint': 'set AUTO_HEROS3_AUDIO_DRIVER=disk and restart the session '
                        'before using backend=legacy'}
    if _RUNTIME.recorder.get('client') is not None:
        return {'ok': False, 'error': 'recording_active', 'backend': 'libobs'}
    import subprocess
    # Singleton: the recorder writes frames into one encoder, so a second instance corrupts the
    # clip (seen in practice: two recorders -> 0-byte video).  The state file survives an MCP
    # restart, so a recorder started by a previous process is recognised too.
    proc = _RUNTIME.recorder.get('proc')
    record = _read_recording_state()
    active_dir = None
    if proc is not None and proc.poll() is None:
        active_dir = _RUNTIME.recorder.get('dir')
    elif record.get('dir') and _pid_alive(record.get('pid')):
        active_dir = record.get('dir')
    if active_dir is not None:
        return {'ok': False, 'error': 'recording_active', 'dir': str(active_dir),
                'hint': 'call recording_stop to finalize the existing clip first'}
    if record:
        try:
            _recording_state_path().unlink()   # stale record of a dead recorder
        except OSError:
            pass
    identity = _evidence_identity()
    lock = _acquire_recording_lock(identity)
    if not lock.get('ok'):
        return {'ok': False, 'error': lock.get('error'),
                'owner': lock.get('lock_owner')}
    stamp = time.strftime('%Y%m%d-%H%M%S')
    out = _recordings_root() / f'overlay-{stamp}'
    out.mkdir(parents=True, exist_ok=True)
    stop_file = out / 'STOP'
    if stop_file.exists():
        stop_file.unlink()
    overlay_path = _dir() / 'overlay.jsonl'
    if overlay_path.exists() and overlay_path.stat().st_size > 0:
        # each clip gets its own panel feed: stale lines from an earlier run must not show up
        try:
            overlay_path.replace(_dir() / 'overlay.jsonl.prev')
        except OSError:
            pass
    if not overlay_path.exists():
        overlay_path.write_text('', encoding='utf-8')
    _overlay('event', f'录制开始 {fps}fps/{height}p')
    # AV.1c preflight: explicitly tell the caller when game mute/volume would yield silence.
    # Do not silently encode a video-only clip without a visible warning.
    try:
        from auto_heros3.recording.audio_capture import game_volume_settings
        music, sound = game_volume_settings()
    except Exception:
        music, sound = None, None
    raw_sink = _dir() / 'game-audio.raw'
    audio_expected = raw_sink.exists()
    audio_warning = None
    if music == 0 or sound == 0:
        audio_warning = f'game music/sound is music={music}/sound={sound}; recording will be silent'
    elif not audio_expected:
        audio_warning = ('SDL disk audio sink game-audio.raw not found; recording will be '
                         'video-only unless the game was launched with the disk sink')
    log = (out / 'recorder.log').open('w', encoding='utf-8')
    cmd = [sys.executable, '-X', 'utf8', str(ROOT / 'tools' / 'vcmi_overlay_recorder.py'),
           '--dir', str(_dir()), '--out', str(out), '--fps', str(int(fps)),
           '--height', str(int(height)), '--crf', str(int(crf))]
    if rollover_seconds and rollover_seconds > 0:
        cmd += ['--rollover-seconds', str(float(rollover_seconds))]
    proc = subprocess.Popen(cmd, cwd=str(ROOT),
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                            stdout=log, stderr=subprocess.STDOUT)
    started_at = time.time()
    _RUNTIME.recorder = {'proc': proc, 'dir': out, 'started': started_at}
    canvas_w = round(int(height) * 16 / 9)
    if canvas_w % 2:
        canvas_w += 1
    canvas = f'{canvas_w}x{int(height)}'
    # N1/F §5.2: identity.json binds this clip to the logical run/segment and the engine identity;
    # the recorder process writes health.jsonl/health_summary.json into the same <out> dir.
    identity.update({'recording_started_at': started_at,
                     'segment_id': f"{identity.get('run_id')}/rec-{stamp}",
                     'canvas': canvas, 'fps': int(fps), 'height': int(height),
                     'crf': int(crf), 'recorder_pid': proc.pid,
                     'audio_expected': audio_expected,
                     'audio_warning': audio_warning,
                     'audio_settings': {'music': music, 'sound': sound},
                     'audio_sink': 'sdl-disk',
                     'rollover_seconds': float(rollover_seconds) if rollover_seconds else 0.0,
                     'output_dir': str(out)})
    identity.update(_recording_identity_extra(identity))
    for key in ('client_pid', 'window_rect', 'exe_sha256', 'protocol',
                'contract_built_from_commit', 'contract_exe_sha256_match', 'offscreen'):
        identity.setdefault(key, None)
    _atomic_write_json(out / 'identity.json', identity)
    _atomic_write_json(_recording_state_path(),
                       {'pid': proc.pid, 'dir': str(out), 'started': started_at,
                        'fps': int(fps), 'height': int(height), 'crf': int(crf),
                        'audio_expected': audio_expected,
                        'audio_warning': audio_warning,
                        'audio_settings': {'music': music, 'sound': sound},
                        'rollover_seconds': float(rollover_seconds) if rollover_seconds else 0.0,
                        'identity': identity, 'run_id': identity.get('run_id'),
                        'branch_id': identity.get('branch_id'),
                        'epoch': identity.get('epoch'),
                        'segment_id': identity.get('segment_id'),
                        'client_pid': identity.get('client_pid'),
                        'mcp_pid': identity.get('mcp_pid'),
                        'identity_file': str(out / 'identity.json')})
    return {'ok': True, 'dir': str(out), 'pid': proc.pid, 'fps': int(fps),
            'canvas': canvas, 'crf': int(crf),
            'audio_expected': audio_expected, 'audio_warning': audio_warning,
            'audio_settings': {'music': music, 'sound': sound},
            'rollover_seconds': float(rollover_seconds) if rollover_seconds else 0.0,
            'identity': identity, 'run_id': identity.get('run_id'),
            'branch_id': identity.get('branch_id'), 'epoch': identity.get('epoch'),
            'segment_id': identity.get('segment_id'),
            'identity_file': str(out / 'identity.json')}


@mcp.tool()
def recording_stop() -> dict:
    """Stop the overlay recorder, wait for the mp4 encode, and report the clip.

    Recovery: if this MCP process lost its in-memory handle (server restart) but a recorder
    state file exists, the recorder is stopped through its STOP file / process identity instead
    of failing, so a long recording is never orphaned.
    """
    if not _RECORDING_ADMISSION_LOCK.acquire(blocking=False):
        return {'ok': False, 'error': 'recording_start_in_progress' if _RECORDING_PREPARING
                else 'recording_stop_in_progress', 'retryable': True}
    rec = _RUNTIME.recorder
    native_run = (rec.get('client') is not None or rec.get('backend') == 'libobs' or
                  (rec.get('run_token') is not None and rec.get('stop_lock') is not None))
    if native_run:
        # Native cleanup is bound to this captured run and already serializes
        # with its own stop_lock. Let concurrent callers join that same result.
        _RECORDING_ADMISSION_LOCK.release()
        return _recording_stop_admitted(rec)
    try:
        # Legacy cleanup still mutates shared state. Keep starts excluded until
        # its persistent files and final evidence have all been handled.
        return _recording_stop_admitted(rec)
    finally:
        _RECORDING_ADMISSION_LOCK.release()


def _recording_stop_admitted(rec: dict) -> dict:
    # The native run marker survives teardown until the next start. A caller
    # arriving between cleanup and cache publication must still join stop_lock.
    native_run = rec.get('run_token') is not None and rec.get('stop_lock') is not None
    if rec.get('client') is not None or rec.get('backend') == 'libobs' or native_run:
        lock = rec.get('stop_lock')
        token = rec.get('run_token')
        if lock is not None:
            # Blocking serialization: the second request wakes only after the
            # first has stored its terminal result.
            if not lock.acquire(timeout=30.0):
                return {'ok': False, 'backend': 'libobs', 'error': 'stop_in_progress',
                        'retryable': True}
            try:
                # The first owner may already have completed while this request
                # was waiting.  Never run teardown a second time on a closed client.
                if rec.get('run_token') != token:
                    return {'ok': False, 'backend': 'libobs', 'error': 'not_recording'}
                if (rec.get('last_stop_token') == token and
                        rec.get('last_stop_result') is not None):
                    return rec['last_stop_result']
                if _RUNTIME.recorder is not rec:
                    return {'ok': False, 'backend': 'libobs', 'error': 'recording_run_changed'}
                result = _recording_stop_libobs(rec)
                if (not result.get('retryable') and rec.get('run_token') == token):
                    rec['last_stop_result'] = result
                    rec['last_stop_token'] = token
                return result
            finally:
                lock.release()
        return _recording_stop_libobs(rec)
    record = _read_recording_state()
    if record.get('backend') == 'libobs':
        return _libobs_recover_state(record)
    proc = _RUNTIME.recorder.get('proc')
    record = _read_recording_state()
    recovered = proc is None
    out: Path | None = None
    if proc is not None and _RUNTIME.recorder.get('dir'):
        out = Path(_RUNTIME.recorder['dir'])
    elif record.get('dir'):
        out = Path(record['dir'])
    if out is None:
        _release_recording_lock()
        return {'ok': False, 'error': 'not recording'}
    if not out.exists():
        _RUNTIME.recorder.update({'proc': None, 'dir': None})
        try:
            _recording_state_path().unlink()
        except OSError:
            pass
        _release_recording_lock()
        return {'ok': False, 'error': 'recording_dir_missing', 'dir': str(out)}
    _overlay('event', '录制结束')
    (out / 'STOP').write_text('stop', encoding='utf-8')
    if proc is not None:
        try:
            proc.wait(timeout=300)
        except Exception:
            proc.kill()
    else:
        deadline = time.time() + 180
        while time.time() < deadline and not (out / 'meta.json').exists():
            time.sleep(0.5)
        if not (out / 'meta.json').exists() and _pid_alive(record.get('pid')):
            pid = int(record['pid'])
            # Never kill a process we cannot prove is our recorder (a stale/wrong pid must not
            # take down an unrelated process, and certainly not this MCP server itself).
            try:
                import psutil
                if pid != os.getpid():
                    process = psutil.Process(pid)
                    cmdline = ' '.join(process.cmdline() or [])
                    if 'vcmi_overlay_recorder' in cmdline:
                        for child in process.children(recursive=True):
                            child.kill()
                        process.kill()
            except Exception:
                pass
    meta = {}
    try:
        meta = json.loads((out / 'meta.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        pass
    partial_manifest = None
    if not meta:
        try:
            partial_manifest = json.loads((out / 'manifest.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            partial_manifest = None
    if partial_manifest is not None:
        # A crashed recorder may leave a sealed-but-unfinalized segment set.  List it as partial;
        # never invent a successful video/meta or reuse it as a fresh recording.
        _RUNTIME.recorder.update({'proc': None, 'dir': None})
        try:
            _recording_state_path().unlink()
        except OSError:
            pass
        _release_recording_lock()
        return {'ok': False, 'partial': True, 'error': 'recorder_meta_missing',
                'dir': str(out), 'manifest': str(out / 'manifest.json'),
                'segments': partial_manifest.get('segments') or [],
                'manifest_status': partial_manifest.get('status')}
    started_at = record.get('started') or _RUNTIME.recorder.get('started')
    _RUNTIME.recorder.update({'proc': None, 'dir': None})
    try:
        _recording_state_path().unlink()
    except OSError:
        pass
    _release_recording_lock()
    # F §5.2: bind identity + video sha256 + health summary + actions window + restore/parent chain.
    segment = finalize_recording_segment(out, identity=record.get('identity') or {},
                                         started_at=started_at, meta=meta,
                                         recovered=recovered)
    return {'ok': bool(meta.get('ok')), 'frames': meta.get('frames'),
            'fps_target': meta.get('fps_target'), 'fps_actual': meta.get('fps_actual'),
            'canvas': meta.get('canvas'), 'bytes': meta.get('bytes'),
            'cache_removed': meta.get('cache_removed'), 'video': meta.get('video'),
            'capture_backend': meta.get('capture_backend'),
            'source_duplicates': meta.get('source_duplicates'),
            'wgc_error': meta.get('wgc_error'), 'wgc_errors': meta.get('wgc_errors'),
            'audio_muxed': meta.get('audio_muxed'), 'audio_error': meta.get('audio_error'),
            'audio': meta.get('audio'),
            'rollover_seconds': meta.get('rollover_seconds', 0),
            'segments': meta.get('segments') or [],
            'segment_list': meta.get('segment_list'),
            'manifest': meta.get('manifest'),
            'size_limit_exceeded': bool(meta.get('size_limit_exceeded')),
            'dir': str(out), 'elapsed': meta.get('elapsed'), 'recovered': recovered,
            'identity': record.get('identity') or {}, 'run_id': record.get('run_id'),
            'branch_id': record.get('branch_id'), 'epoch': record.get('epoch'),
            'segment': segment, 'health': segment.get('health'),
            'segment_file': str(out / 'segment.json'),
            'recording_segments_file': str(_dir() / _RECORDING_SEGMENTS_FILE)}


@mcp.tool()
def recording_status() -> dict:
    """Report the recorder state (works after an MCP restart via <dir>/recording.json)."""
    proc = _RUNTIME.recorder.get('proc')
    in_memory = proc is not None and proc.poll() is None
    record = _read_recording_state()
    alive = in_memory or _pid_alive(record.get('pid'))
    native_health = None
    if in_memory and _RUNTIME.recorder.get('backend') == 'libobs':
        client = _RUNTIME.recorder.get('client')
        if client is not None:
            try:
                native_health = client.status(timeout=3.0)
                alive = bool(native_health.get('active'))
            except Exception as exc:  # noqa: BLE001
                native_health = {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}
                alive = False
    out = _RUNTIME.recorder.get('dir') if in_memory else record.get('dir')
    current = _evidence_identity()
    bound = record.get('identity') or {}
    lock = {}
    try:
        lock = json.loads(_recording_lock_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        lock = {}
    last_segment = _last_recording_segment()
    return {'ok': True, 'recording': bool(alive), 'dir': str(out) if out else None,
            'pid': record.get('pid') if not in_memory else getattr(proc, 'pid', None),
            'started': record.get('started'), 'fps': record.get('fps'),
            'height': record.get('height'), 'state_file': str(_recording_state_path()),
            'run_id': bound.get('run_id'), 'branch_id': bound.get('branch_id'),
            'epoch': bound.get('epoch'), 'client_pid': bound.get('client_pid'),
            'mcp_pid': bound.get('mcp_pid'), 'identity': bound,
            'segment_id': bound.get('segment_id'),
            'identity_file': str(Path(out) / 'identity.json') if out else None,
            'has_identity_file': bool(out and (Path(out) / 'identity.json').exists()),
            'segment_file': str(Path(out) / 'segment.json') if out else None,
            'health_available': bool(out and (Path(out) / _HEALTH_SUMMARY_FILE).exists()),
            'health': (_read_health_summary(Path(out))
                       if out and (Path(out) / _HEALTH_SUMMARY_FILE).exists() else None),
            'last_segment': ({key: last_segment.get(key) for key in
                              ('segment_id', 'run_id', 'branch_id', 'epoch', 'stopped_at_iso',
                               'parent_segment', 'health')} if last_segment else None),
            'recording_segments_file': str(_dir() / _RECORDING_SEGMENTS_FILE),
            'matches_current_run': bool(bound) and bound.get('run_id') == current.get('run_id')
            and bound.get('branch_id') == current.get('branch_id'),
            'native_health': native_health,
            'audio_framed_transport': (_RUNTIME.recorder.get('config') or
                                       record.get('config') or {}).get('audio_framed_transport'),
            'last_health': _RUNTIME.recorder.get('last_health'),
            'restart_count': int(_RUNTIME.recorder.get('restart_count') or record.get('restart_count') or 0),
            'last_restart': _RUNTIME.recorder.get('last_restart') or record.get('last_restart'),
            'watchdog_faults': _RUNTIME.recorder.get('watchdog_faults') or record.get('watchdog_faults') or [],
            'lock_owner': lock or None,
            'lock_alive': _pid_alive((lock or {}).get('mcp_pid')) if lock else False}


@mcp.tool()
def game_note(text: str, kind: str = 'thought') -> dict:
    """Add a line to the on-video panel: the model's reasoning ('thought') or a note.

    kind: thought | action | result | event.  Recorded runs use this to show *why* each
    operation was chosen next to the game frame.
    """
    kind = kind if kind in ('thought', 'action', 'result', 'event') else 'thought'
    _overlay(kind, text)
    _ledger({'action': 'game_note', 'args': {'kind': kind, 'text': text}, 'seq': None,
             'status': 'OK', 'detail': kind})
    return {'ok': True, 'kind': kind, 'recording': bool(_RUNTIME.recorder['proc'])}


@mcp.tool()
@_serialized_mutation('debug_resources')
def debug_resources(amounts: dict) -> dict:
    """DEBUG ONLY: set resource amounts through the engine-side debug cheat hook.

    Requires the client to have been started by this agent (the launcher exports
    AUTO_HEROS3_CHEAT_FILE).  Every use is recorded in the action ledger with
    source=debug-cheat, and such runs must not be presented as fair-play evidence.
    """
    allowed = ('wood', 'mercury', 'ore', 'sulfur', 'crystal', 'gems', 'gold')
    target = {}
    for name, value in (amounts or {}).items():
        if name not in allowed:
            return {'ok': False, 'error': f'unknown resource {name!r}', 'allowed': allowed}
        target[name] = int(value)
    if not target:
        return {'ok': False, 'error': 'no resources requested'}
    try:
        _require_lease()
    except RuntimeError as exc:
        return {'ok': False, 'error': str(exc)}
    path = _dir() / 'cheat.txt'
    path.write_text('\n'.join(f'{k} {v}' for k, v in target.items()) + '\n', encoding='utf-8')
    deadline = time.time() + 5.0
    last = {}
    while time.time() < deadline:
        try:
            last = _agent().state(timeout=10).get('resources') or {}
        except Exception:
            last = {}
        if all(last.get(k) == v for k, v in target.items()):
            _ledger({'action': 'debug_resources', 'args': target, 'seq': None,
                     'status': 'COMPLETED', 'detail': 'applied via engine debug hook',
                     'source': 'debug-cheat'})
            return {'ok': True, 'debug': True, 'resources': last}
        time.sleep(0.2)
    return {'ok': False, 'error': 'debug hook not applied (is the client started by this agent?)',
            'last': last}


# ---------------------------------------------------------------- save / load verification
# save_game: the file must be observably NEW/CHANGED after the command, and saving must not move
# the game day.  load_game: the day must match the stored metadata and the observed state must
# change (or the slot was written moments ago, in which case no visible diff is expected).
_SAVE_HASH_BYTES = 64 * 1024
_SAVE_WAIT_SECONDS = 20.0
_SAVE_POLL_SECONDS = 0.2
# D-014 ③: the engine writes the save in place, so right after the bridge reply the file can be
# briefly 0 bytes (live WIN run: formal-d11 first save reported "changed (None -> 0 bytes)" and was
# accepted as completed; the re-save produced the real 186,055-byte file).  A completed save
# therefore requires size > 0 AND the signature (size/mtime_ns/head hash) to stay unchanged for
# this short window, so a half-written file can never be reported as completed.
_SAVE_STABLE_SECONDS = 0.6
_LOAD_WAIT_SECONDS = 40.0
_LOAD_POLL_SECONDS = 0.5
_LOAD_FRESH_SECONDS = 120.0


def _save_path(safe: str) -> Path:
    return _RUNTIME.paths.saves_dir / _RUNTIME.paths.save_subdir / f'{safe}.vsgm1'


def _save_file_signature(path: Path) -> dict | None:
    """(exists, size, mtime_ns, sha256 of the first 64 KiB) for engine save files.

    B0.5 reliability: explicitly separate from :func:`_ui_tree_signature` (full-file).  Save
    files are large and the engine writes them in place, so the stability poll only needs a
    cheap (size/mtime/head) identity; the canonical full hash is computed separately.
    """
    try:
        info = path.stat()
    except OSError:
        return None
    signature = {'exists': True, 'size': info.st_size, 'mtime_ns': info.st_mtime_ns}
    try:
        with open(path, 'rb') as handle:
            head = handle.read(_SAVE_HASH_BYTES)
        signature['sha256_head'] = hashlib.sha256(head).hexdigest()
        signature['hashed_bytes'] = len(head)
    except OSError:
        signature['sha256_head'] = None
        signature['hashed_bytes'] = 0
    return signature


def _signature_changed(before: dict | None, after: dict | None) -> bool:
    if not after:
        return False
    if before is None:
        return True
    return (before.get('size') != after.get('size')
            or before.get('sha256_head') != after.get('sha256_head')
            or before.get('mtime_ns') != after.get('mtime_ns'))


def _same_save_signature(first: dict | None, second: dict | None) -> bool:
    """Two observations of the same complete file (size + mtime + head hash all equal)."""
    if not first or not second:
        return False
    return (first.get('exists') == second.get('exists')
            and first.get('size') == second.get('size')
            and first.get('mtime_ns') == second.get('mtime_ns')
            and first.get('sha256_head') == second.get('sha256_head'))


def _await_save_file(path: Path, before: dict | None,
                     wait: float | None = None) -> dict:
    """Poll a save file until it is non-empty AND its signature stayed stable (D-014 ③).

    Returns {ready, signature, changed, waited_s, empty_observed, reason}.  `ready` is only True
    for a file with size > 0 whose size/mtime/head-hash were identical for _SAVE_STABLE_SECONDS;
    a 0-byte or still-growing file therefore stays `ready=False` and the caller must not report
    `completed` (it reports submitted/unknown + this reason instead).
    """
    timeout = _SAVE_WAIT_SECONDS if wait is None else float(wait)
    started = time.time()
    deadline = started + timeout
    stable_seconds = max(0.0, float(_SAVE_STABLE_SECONDS))
    poll = max(0.01, float(_SAVE_POLL_SECONDS))
    signature = _save_file_signature(path)
    previous: dict | None = None
    stable_since: float | None = None
    empty_observed = bool(signature and int(signature.get('size') or 0) <= 0)
    while True:
        now = time.time()
        if signature and int(signature.get('size') or 0) > 0:
            if _same_save_signature(previous, signature):
                if stable_since is None:
                    stable_since = now
                if now - stable_since >= stable_seconds:
                    return {'ready': True, 'signature': signature,
                            'changed': _signature_changed(before, signature),
                            'waited_s': round(now - started, 2),
                            'stable_s': round(now - stable_since, 2),
                            'empty_observed': empty_observed, 'reason': None}
            else:
                stable_since = now
        else:
            stable_since = None
        previous = signature
        if now >= deadline:
            break
        time.sleep(min(poll, max(0.0, deadline - now)))
        signature = _save_file_signature(path)
        if signature and int(signature.get('size') or 0) <= 0:
            empty_observed = True
    waited = round(time.time() - started, 2)
    if not signature or not signature.get('exists'):
        reason = f'save file missing after {waited}s'
    elif int(signature.get('size') or 0) <= 0:
        reason = (f'save file is still 0 bytes after {waited}s (the engine may still be writing); '
                  f're-observe before saving again')
    else:
        reason = (f'save file did not become stable within {waited}s '
                  f'(size/mtime/hash kept changing)')
    return {'ready': False, 'signature': signature,
            'changed': _signature_changed(before, signature),
            'waited_s': waited, 'stable_s': 0.0,
            'empty_observed': empty_observed, 'reason': reason}


def _start_config_summary() -> dict | None:
    """Map/config identity captured for the active run (None when no start_config.json)."""
    try:
        data = json.loads((_dir() / 'start_config.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return {'requested': data.get('requested'), 'effective': data.get('effective'),
            'map': data.get('map'), 'config_match': data.get('config_match')}


def _saved_recently(saved_at, window: float | None = None) -> bool:
    if not saved_at:
        return False
    try:
        stamp = time.mktime(time.strptime(str(saved_at), '%Y-%m-%d %H:%M:%S'))
    except (TypeError, ValueError, OverflowError):
        return False
    limit = _LOAD_FRESH_SECONDS if window is None else window
    return abs(time.time() - stamp) <= limit


@mcp.tool()
@_serialized_mutation('save_game')
def save_game(name: str) -> dict:
    """Save the running game to Saves/agent/<name> and verify the save file really changed.

    ok=True only when the bridge accepted the command AND a non-empty save file was observed with
    a signature (size/mtime/head hash) that stayed stable for a short window AND the observed day
    is unchanged by saving.  Otherwise status is submitted/rejected/unknown with an explicit
    `reason` (a seq/bridge OK alone is never reported as completed).  A transient 0-byte file -
    the engine writes the save in place - can therefore never be accepted (D-014 ③).
    Metadata (day, heroes, sizes) is kept in <state-dir>/saves.json so load_game can verify that
    the restored state matches.
    """
    safe = _safe_save_name(name)
    if not safe:
        return {'ok': False, 'status': 'rejected', 'error': 'invalid save name'}
    try:
        _require_lease()
    except RuntimeError as exc:
        return {'ok': False, 'status': 'unknown', 'error': str(exc)}
    unresolved_error = _unresolved_error()
    if unresolved_error is not None:
        return {'ok': False, 'status': 'unknown', 'error': unresolved_error['error'],
                'unresolved': unresolved_error.get('unresolved'),
                'hint': unresolved_error.get('hint')}
    slot = f'Saves/{_RUNTIME.paths.save_subdir}/{safe}'
    path = _save_path(safe)
    status = 'unknown'
    evidence = 'not sent'
    seq = None
    bridge_status = 'NOT_SENT'
    accepted = False
    day_after = None
    after_file: dict | None = None
    save_reason: str | None = None
    save_settle: dict | None = None
    st: dict = {}
    try:
        before_file = _save_file_signature(path)
        agent = _agent()
        try:
            before_state = agent.state(timeout=10)
        except Exception:
            before_state = {}
        res = agent.execute(f'save_game {slot}', verify=None, result_timeout=30)
        seq = getattr(res, 'seq', None)
        bridge_status = str(getattr(res, 'status', '') or 'UNKNOWN')
        accepted, bridge_unknown = _bridge_fields(res)
        day_before = (before_state.get('date') or {}).get('day')
        if _bridge_rejected(res):
            status, evidence = 'rejected', f'bridge rejected: {_bridge_evidence(res)}'
        elif bridge_unknown:
            status, evidence = 'unknown', f'bridge outcome {bridge_status}: {_bridge_evidence(res)}'
        else:
            # D-014 ③: do not accept a 0-byte / still-growing file.  Poll until non-empty AND
            # stable, then read the after-state.  A file that never settles stays submitted.
            save_settle = _await_save_file(path, before_file)
            after_file = save_settle.get('signature')
            try:
                st = agent.state(timeout=10)
            except Exception:
                st = {}
            day_after = (st.get('date') or {}).get('day')
            file_ok = bool(after_file and int(after_file.get('size') or 0) > 0)
            changed = bool(save_settle.get('changed'))
            day_ok = (day_before is not None and day_after is not None
                      and day_before == day_after)
            if save_settle.get('ready') and file_ok and changed and day_ok:
                status = 'completed'
                evidence = (f'save file verified non-empty and stable '
                            f'({(before_file or {}).get("size") if before_file else None} -> '
                            f'{after_file.get("size")} bytes, settled '
                            f'{save_settle.get("waited_s")}s), day {day_after} unchanged')
            else:
                status = 'submitted'
                reasons = []
                if not save_settle.get('ready'):
                    save_reason = str(save_settle.get('reason') or 'save file not verified')
                    reasons.append(save_reason)
                elif not file_ok:
                    save_reason = 'save file is 0 bytes; not a usable checkpoint'
                    reasons.append(save_reason)
                elif not changed:
                    save_reason = 'save file not changed'
                    reasons.append(save_reason)
                if not day_ok:
                    reasons.append(f'day mismatch before={day_before} after={day_after}')
                evidence = ('bridge accepted but '
                            + ', '.join(reasons or ['verification incomplete']))
    except Exception as exc:
        status, evidence = 'unknown', f'{type(exc).__name__}: {exc}'
        save_reason = save_reason or f'{type(exc).__name__}: {exc}'
    if status == 'completed' and after_file:
        run = _run_identity()
        watermark = _ledger_watermark()
        session = getattr(agent, 'session', None)
        meta = {'slot': slot, 'file': str(path), 'bytes': after_file.get('size'),
                'sha256': _file_sha256(path),
                'sha256_head': after_file.get('sha256_head'), 'day': day_after,
                'heroes': [hero.get('name') for hero in st.get('heroes') or []],
                'resources': st.get('resources'),
                'fingerprint': _state_fingerprint(st),
                # N1 checkpoint watermark: the load target is bound to the reviewed state, not
                # just to 'some file with the same name'.
                'actions_count': watermark.get('actions_count'),
                'last_action_id': watermark.get('last_action_id'),
                'current_revision': _current_revision(),
                'segment_id': run.get('current_segment'),
                'session_id': getattr(session, 'session_id', None),
                'start_config': _start_config_summary(),
                'run_id': run.get('run_id'), 'branch_id': run.get('branch_id'),
                'epoch': run.get('epoch'), 'epoch_started_at': run.get('epoch_started_at'),
                'saved_at': time.strftime('%Y-%m-%d %H:%M:%S')}
        saves = _load_saves_meta()
        saves[safe] = meta
        try:
            _saves_meta_path().write_text(json.dumps(saves, ensure_ascii=False, indent=2),
                                          encoding='utf-8')
        except OSError:
            pass
        _overlay('event', f'已存档 {safe}（第 {day_after} 天，run {run.get("run_id")}'
                          f'/{run.get("branch_id")} epoch {run.get("epoch")}）')
    run = _run_identity()
    _ledger({'action': 'save_game', 'args': {'name': safe}, 'seq': seq,
             'bridge_status': bridge_status, 'accepted': bool(accepted), 'status': status,
             'evidence': evidence, 'detail': slot, 'run_id': run.get('run_id'),
             'branch_id': run.get('branch_id'), 'epoch': run.get('epoch'),
             **({'reason': save_reason} if save_reason else {})})
    result = {'ok': status == 'completed', 'accepted': bool(accepted), 'status': status,
              'name': safe, 'slot': slot, 'file': str(path), 'day': day_after,
              'bytes': after_file.get('size') if after_file else None,
              'run_id': run.get('run_id'), 'branch_id': run.get('branch_id'),
              'epoch': run.get('epoch'),
              'evidence': evidence, 'seq': seq, 'bridge_status': bridge_status}
    if save_reason:
        result['reason'] = save_reason
    if save_settle is not None:
        result['file_verified'] = bool(save_settle.get('ready'))
        result['settle'] = {'waited_s': save_settle.get('waited_s'),
                            'stable_s': save_settle.get('stable_s'),
                            'empty_observed': save_settle.get('empty_observed'),
                            'changed': bool(save_settle.get('changed'))}
    return result


@mcp.tool()
@_serialized_mutation('load_game')
def load_game(name: str) -> dict:
    """Quick-load a saved slot into the running client and verify the restored state.

    ok=True only when the bridge accepted AND the observed day matches the stored metadata (when
    present) AND the before/after state fingerprint actually changed.  A same-day reload that
    produces no observable change cannot be proven and stays 'unknown' - it is never reported as
    completed just because the slot was saved recently (R5).
    A missing save file is rejected without sending anything to the bridge.
    Use session_start('Saves/agent/<name>') instead when the client is not running yet.
    """
    safe = _safe_save_name(name)
    if not safe:
        return {'ok': False, 'status': 'rejected', 'error': 'invalid save name'}
    meta = _load_saves_meta().get(safe) or {}
    slot = meta.get('slot') or f'Saves/{_RUNTIME.paths.save_subdir}/{safe}'
    path = _save_path(safe)
    if not path.exists():
        return {'ok': False, 'accepted': False, 'status': 'rejected', 'name': safe,
                'slot': slot, 'file': str(path), 'error': 'save file not found'}
    try:
        _require_lease()
    except RuntimeError as exc:
        return {'ok': False, 'status': 'unknown', 'error': str(exc)}
    unresolved_error = _unresolved_error()
    if unresolved_error is not None:
        return {'ok': False, 'status': 'unknown', 'error': unresolved_error['error'],
                'unresolved': unresolved_error.get('unresolved'),
                'hint': unresolved_error.get('hint')}
    expected_day = meta.get('day')
    target_fp = meta.get('fingerprint') if isinstance(meta.get('fingerprint'), dict) else None
    actual_sha = _file_sha256(path)
    if meta.get('sha256') and actual_sha != meta.get('sha256'):
        return {'ok': False, 'accepted': False, 'status': 'rejected', 'name': safe,
                'slot': slot, 'file': str(path), 'sent': False,
                'file_sha256': actual_sha, 'expected_sha256': meta.get('sha256'),
                'error': 'save file sha256 changed since the checkpoint was recorded; load was '
                         'not sent and the run identity is unchanged'}
    stale_run = _run_identity()
    sent_at = time.time()
    status = 'unknown'
    evidence = 'not sent'
    seq = None
    bridge_status = 'NOT_SENT'
    accepted = False
    day = None
    st: dict = {}
    before_fp = None
    before_ts = None
    after_fp = None
    fresh_ok = False
    bumped: dict | None = None
    receipt: dict | None = None
    try:
        agent = _agent()
        try:
            before_state = agent.state(timeout=10)
            before_fp = _state_fingerprint(before_state)
            before_ts = _state_ts(before_state)
        except Exception:
            before_fp = None
        sent_at = time.time()
        res = agent.execute(f'load_game {slot}', verify=None, result_timeout=30)
        seq = getattr(res, 'seq', None)
        bridge_status = str(getattr(res, 'status', '') or 'UNKNOWN')
        accepted, bridge_unknown = _bridge_fields(res)
        if _bridge_rejected(res):
            status, evidence = 'rejected', f'bridge rejected: {_bridge_evidence(res)}'
        elif bridge_unknown:
            status, evidence = 'unknown', f'bridge outcome {bridge_status}: {_bridge_evidence(res)}'
        else:
            # R6 load barrier: a state written BEFORE the load command cannot be used as proof.
            deadline = time.time() + _LOAD_WAIT_SECONDS
            while time.time() < deadline:
                try:
                    st = agent.state(timeout=10)
                except Exception:
                    st = {}
                day = (st.get('date') or {}).get('day')
                ts = _state_ts(st)
                # Missing ts_wall (old state.json / offline fixtures) cannot prove the barrier,
                # but the target comparison below still applies; real bridge states have ts_wall.
                fresh_ok = ts is None or ts >= sent_at - 0.5
                if st.get('in_game') and (expected_day is None or day == expected_day) and fresh_ok:
                    break
                time.sleep(_LOAD_POLL_SECONDS)
            after_fp = _state_fingerprint(st)
            day_ok = expected_day is None or day == expected_day
            fingerprint_changed = (before_fp is not None and after_fp is not None
                                   and before_fp != after_fp)
            if target_fp is not None:
                # C2: the loaded state must EQUAL the checkpoint target, not merely differ from
                # whatever was on screen before.  A same-day unrelated change stays unknown.
                fingerprint_ok = after_fp == target_fp
                target_proof = 'fingerprint_match' if fingerprint_ok else 'fingerprint_mismatch'
            else:
                # Legacy meta (written before full target fingerprints existed): cannot prove the
                # target.  Keep the historical completion rule but label the weaker proof.
                fingerprint_ok = fingerprint_changed
                target_proof = 'legacy_change_only'
            fresh_save = _saved_recently(meta.get('saved_at'))
            if day_ok and fingerprint_ok and fresh_ok:
                status = 'completed'
                watermark = _ledger_watermark().get('actions_count')
                parent = {'parent_run_id': stale_run.get('run_id'),
                          'parent_branch_id': stale_run.get('branch_id'),
                          'parent_epoch': stale_run.get('epoch'),
                          'parent_watermark': watermark,
                          'parent_last_action_id': _ledger_watermark().get('last_action_id')}
                bumped = _bump_epoch('load', {'save': safe, 'day': day,
                                              'saved_run_id': meta.get('run_id'),
                                              'saved_branch_id': meta.get('branch_id'),
                                              'saved_epoch': meta.get('epoch'),
                                              'target_proof': target_proof},
                                     parent=parent)
                engine = _engine_identity(agent, st)
                try:
                    file_size = path.stat().st_size
                except OSError:
                    file_size = None
                receipt = _write_restore_receipt({
                    'kind': 'load_game', 'slot': slot, 'save_name': safe,
                    'file': str(path), 'file_bytes': file_size, 'file_sha256': actual_sha,
                    'sidecar_path': str(_saves_meta_path()),
                    'sidecar_sha256': _file_sha256(_saves_meta_path()),
                    'target': {'run_id': meta.get('run_id'),
                               'branch_id': meta.get('branch_id'),
                               'epoch': meta.get('epoch'),
                               'actions_count': meta.get('actions_count'),
                               'last_action_id': meta.get('last_action_id'),
                               'current_revision': meta.get('current_revision'),
                               'day': expected_day, 'fingerprint': target_fp},
                    'engine': engine,
                    'before_state': {'fingerprint': before_fp, 'ts_wall': before_ts},
                    'observed': {'day': day, 'fingerprint': after_fp,
                                 'in_game': st.get('in_game'), 'ts_wall': st.get('ts_wall')},
                    'committed': {'run_id': bumped.get('run_id'),
                                  'branch_id': bumped.get('branch_id'),
                                  'epoch': bumped.get('epoch')},
                    'parent': parent, 'target_proof': target_proof,
                    'identity_precision': ('full_sha256' if meta.get('sha256')
                                           else 'head_only' if meta.get('sha256_head')
                                           else 'unknown')})
                fresh_note = ('state snapshot newer than the load command'
                              if _state_ts(st) is not None
                              else 'state snapshot carries no timestamp (barrier not provable)')
                evidence = (f'day {day} matches; target proof {target_proof}; '
                            f'{fresh_note}; new epoch {bumped.get("epoch")} '
                            f'branch {bumped.get("branch_id")}')
            else:
                reasons = []
                if not day_ok:
                    reasons.append(f'day {day} != expected {expected_day}')
                if target_fp is not None and not fingerprint_ok:
                    different = sorted(key for key in set(target_fp) | set(after_fp or {})
                                       if target_fp.get(key) != (after_fp or {}).get(key))
                    reasons.append(f'post-load fingerprint != target fingerprint '
                                   f'(fields: {different})')
                elif target_fp is None and not fingerprint_ok:
                    reason = 'no observable state change after load'
                    if fresh_save:
                        reason += (' (the slot was saved recently, but that does not prove '
                                   'a load)')
                    reasons.append(reason)
                if not fresh_ok:
                    reasons.append('no state snapshot newer than the load command (barrier)')
                status = 'unknown'
                evidence = 'bridge accepted but ' + ', '.join(reasons)
    except Exception as exc:
        status, evidence = 'unknown', f'{type(exc).__name__}: {exc}'
    run = bumped or _run_identity()
    _ledger({'action': 'load_game', 'args': {'name': safe}, 'seq': seq,
             'bridge_status': bridge_status, 'accepted': bool(accepted), 'status': status,
             'evidence': evidence, 'detail': slot, 'run_id': run.get('run_id'),
             'branch_id': run.get('branch_id'), 'epoch': run.get('epoch')})
    _overlay('event', f'已读档 {safe}（第 {day} 天，新 epoch {run.get("epoch")}）'
             if status == 'completed' else f'读档 {safe} 结果 {status}')
    return {'ok': status == 'completed', 'accepted': bool(accepted), 'status': status,
            'name': safe, 'slot': slot, 'day': day, 'expected_day': expected_day,
            'heroes': [hero.get('name') for hero in st.get('heroes') or []],
            'run_id': run.get('run_id'), 'branch_id': run.get('branch_id'),
            'epoch': run.get('epoch'),
            'saved_run_id': meta.get('run_id'), 'saved_branch_id': meta.get('branch_id'),
            'saved_epoch': meta.get('epoch'), 'restore': receipt,
            'evidence': evidence, 'seq': seq, 'bridge_status': bridge_status}


@mcp.tool()
def list_saves() -> dict:
    """List save slots written by save_game (plus the raw files on disk)."""
    meta = _load_saves_meta()
    disk = sorted(str(p.relative_to(_RUNTIME.paths.saves_dir)) for p in _RUNTIME.paths.saves_dir.glob(f'{_RUNTIME.paths.save_subdir}/*.vsgm1')) \
        if _RUNTIME.paths.saves_dir.exists() else []
    return {'ok': True, 'saves': meta, 'files': disk}


def selftest() -> int:
    print('tools:', sorted(ACTIONS | {'session_start', 'session_stop', 'game_status',
                                      'game_observe', 'game_events', 'game_act',
                                      'game_action_status', 'battle_round', 'battle_actions',
                                      'battle_assess', 'battle_start',
                                      'town_info', 'army_info', 'path_preview',
                                      'game_screenshot', 'recording_start', 'recording_stop',
                                      'debug_resources', 'save_game', 'load_game', 'list_saves',
                                      'lease_acquire', 'lease_release', 'memory_read',
                                      'memory_write', 'resolve_unresolved'}))
    print('lease:', lease_acquire())
    print('lease_release:', lease_release())
    return 0


# ---------------------------------------------------------------- runtime state ownership (B0.4c)
# GPT6 review guidance: exactly one owner for lease token, mutation gate, events lock, recorder
# process handle and writable paths.  These names are intentionally NOT module globals any more:
# attribute access on this module (including the historical test fixtures) is served from
# _RUNTIME, so there is only one mutable copy in the process.  The tools/ shim aliases the module
# object, so `M._lease_token = ...` / `M._recorder.update(...)` in the offline suites keep
# patching the state the implementation actually reads.
import types as _types

_CONTEXT_BRIDGE = {
    'STATE_DIR': ('paths', 'state_dir'),
    'SAVES_DIR': ('paths', 'saves_dir'),
    'SAVE_SUBDIR': ('paths', 'save_subdir'),
    'MEMORY_ROOT': ('paths', 'memory_root'),
    'RECORDINGS_DIR': ('recording', None),
    '_RECORDINGS_ENV': ('recording_env', None),
    '_lease_token': ('ctx', 'lease_token'),
    '_MUTATION_LOCK': ('ctx', 'mutation_lock'),
    '_MUTATION_OWNER': ('ctx', 'mutation_owner'),
    '_MUTATION_LOCAL': ('ctx', 'mutation_local'),
    '_EVENTS_LOCK': ('ctx', 'events_lock'),
    '_recorder': ('ctx', 'recorder'),
}


# mock.patch.object compatibility: the standard library treats an attribute that is absent from
# vars(M) as "created by the patch" and calls delattr() on exit instead of restoring the old
# value.  The bridge therefore keeps a small undo stack per bridged name: every bridge write
# records the previous owner value, and a delete restores it.  Standard unittest.mock.patch /
# patch.object round-trips keep working without reintroducing a second mutable copy (GPT6 B0.4c
# review, P2 compatibility regression).
_BRIDGE_UNDO: dict[str, list] = {}


class _ServerModule(_types.ModuleType):
    """Serve the historical state attribute names from the single RuntimeContext owner."""

    @staticmethod
    def _read(name):
        kind, field_name = _CONTEXT_BRIDGE[name]
        if kind == 'recording':
            override = _RUNTIME.paths.recordings_override
            return override if override is not None else ROOT / 'var' / 'recordings'
        if kind == 'recording_env':
            override = _RUNTIME.paths.recordings_override
            return str(override) if override is not None else None
        obj = _RUNTIME.paths if kind == 'paths' else _RUNTIME
        return getattr(obj, field_name)

    @staticmethod
    def _snapshot(name):
        """Owner-backed value to restore later (recording names snapshot the override itself)."""
        kind, field_name = _CONTEXT_BRIDGE[name]
        if kind in ('recording', 'recording_env'):
            return _RUNTIME.paths.recordings_override
        obj = _RUNTIME.paths if kind == 'paths' else _RUNTIME
        return getattr(obj, field_name)

    @staticmethod
    def _write(name, value):
        kind, field_name = _CONTEXT_BRIDGE[name]
        if kind == 'recording':
            _RUNTIME.paths.recordings_override = Path(value) if value else None
            return
        if kind == 'recording_env':
            _RUNTIME.paths.recordings_override = Path(str(value)) if value else None
            return
        obj = _RUNTIME.paths if kind == 'paths' else _RUNTIME
        setattr(obj, field_name, value)

    @staticmethod
    def _restore(name, previous):
        kind, _field = _CONTEXT_BRIDGE[name]
        if kind in ('recording', 'recording_env'):
            _RUNTIME.paths.recordings_override = previous
            return
        _ServerModule._write(name, previous)

    def __getattr__(self, name):
        if name not in _CONTEXT_BRIDGE:
            raise AttributeError(f'module {self.__name__!r} has no attribute {name!r}')
        return self._read(name)

    def __setattr__(self, name, value):
        if name not in _CONTEXT_BRIDGE:
            super().__setattr__(name, value)
            return
        _BRIDGE_UNDO.setdefault(name, []).append(self._snapshot(name))
        self._write(name, value)

    def __delattr__(self, name):
        if name not in _CONTEXT_BRIDGE:
            super().__delattr__(name)
            return
        undo = _BRIDGE_UNDO.get(name) or []
        if not undo:
            raise AttributeError(f'cannot delete bridged attribute {name!r} (no previous value)')
        self._restore(name, undo.pop())


sys.modules[__name__].__class__ = _ServerModule


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: ``--selftest`` or the stdio MCP server.

    Called by the ``tools/mcp_server_v2.py`` shim (both for ``--selftest`` and as the
    long-running stdio server), so the historical command line is unchanged.
    """
    # Mixed-DPI host: set per-monitor-v2 BEFORE vcmi_shot is imported for screenshots, otherwise
    # the MCP process reports a virtualized 1536x1152 client on a 96-DPI VDD while WGC/recorder
    # use physical 1024x768 pixels. The recorder child does the same in overlay_recorder.
    from auto_heros3.recording.dpi import enable_per_monitor_v2
    enable_per_monitor_v2()
    ap = argparse.ArgumentParser()
    ap.add_argument('--selftest', action='store_true')
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    mcp.run()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
