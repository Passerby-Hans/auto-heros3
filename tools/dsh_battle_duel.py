"""Launch two DSH players and gate one shared battle on workspace registration."""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable
import json
import os
from pathlib import Path
import subprocess
import threading
import time

import psutil
import yaml

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = Path.home() / '.dsh/storages/workspace.json'
SEATS = ('red', 'blue')
PROMPT = """你执{seat}方，目标是赢得这场真实双人战斗。只能使用 duel 的 turn 和 play，
禁止使用其他工具或读取文件。立即调用 turn()。若 waiting 则重复调用 turn()。
收到 turn 编号后立即自行决策并调用 play(turn=该整数, action=动作, ...)，动作可选
attack、approach、move、defend、wait、cast，按需给 target 兵堆编号、spell 法术编号或 x、y。
play 返回新编号可直接继续，若 waiting 则调用 turn()。直到 terminal 才结束，仅简报结果。"""


def _write(path: Path, data: dict) -> None:
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    for attempt in range(20):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.05)


def _workspace(sessions: dict[str, str]) -> dict | None:
    groups = list(json.loads(REGISTRY.read_bytes())['tables']['workspaces'].values())
    matches = [g for g in groups if g.get('path') and Path(g['path']).resolve() == ROOT]
    if len(matches) != 1:
        raise RuntimeError(f'DSH requires one registered workspace for {ROOT}')
    for sid in sessions.values():
        owners = [g for g in groups if sid in g.get('sessionIds', [])]
        if not owners:
            return None
        if owners != matches:
            raise RuntimeError(f'DSH session {sid} registered to the wrong project')
    return matches[0]


def _launch(game: Path, seat: str) -> psutil.Popen:
    cli = Path(os.environ['LOCALAPPDATA']) / 'Programs/DeepSeek Harness/resources/runtime/cli/bin/dsh.cmd'
    patch = [{'id': name, 'disabled': False}
             for name in ('credentials', 'authorization', 'deepseek-account')]
    patch.append({'id': 'agent-default-model', 'config': {
        'provider': 'deepseek-account', 'model': 'deepseek-flash', 'reasoningEffort': 'max'}})
    patch.append({'insert': [{'id': f'duel-{seat}', 'name': '@deepseek-ai/dsh-mcp-client',
                              'config': {
                                  'serverName': 'duel', 'transport': 'stdio',
                                  'command': str(ROOT / '.venv/Scripts/python.exe'),
                                  'args': ['-X', 'utf8', str(ROOT / 'tools/battle_duel_player.py'),
                                           '--game-dir', str(game), '--seat', seat],
                                  'env': {'PYTHONIOENCODING': 'utf8'}}}]})
    path = game / f'dsh-{seat}.yml'
    path.write_text(yaml.safe_dump(patch, allow_unicode=True, sort_keys=False), encoding='utf-8')
    with (game / f'dsh-{seat}.err').open('wb') as err:
        return psutil.Popen([str(cli), 'headless', '--patch', str(path), '--json',
                             '--permission-mode', 'workspace-write', '-'],
                            cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=err, creationflags=subprocess.CREATE_NO_WINDOW)


def _stop(proc: psutil.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        owned = [proc, *proc.children(recursive=True)]
    except psutil.NoSuchProcess:
        return
    for child in reversed(owned):
        try:
            child.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(owned, timeout=5)


def run_players(game_dir: Path, play_game: Callable[[], dict]) -> int:
    """Return zero only for a verified game and two clean CLI exits."""
    game = game_dir.resolve()
    abort, terminal = game / 'abort.json', game / 'terminal.json'
    if any(path.exists() for path in (abort, terminal, game / 'groups.json')):
        raise ValueError('DSH duel requires a fresh game directory')
    _workspace({})
    sessions: dict[str, str] = {}
    processes = {}
    readers = []
    lock = threading.Lock()

    def fail(reason: str) -> None:
        with lock:
            if not abort.exists():
                _write(abort, {'reason': reason, 'ts': time.time()})

    def watch(seat: str, proc: psutil.Popen) -> None:
        counts, tools = Counter(), Counter()
        progress = game / f'dsh-{seat}.json'
        try:
            with proc.stdin:
                proc.stdin.write(PROMPT.format(seat=seat).encode('utf-8'))
            with proc.stdout:
                for line in proc.stdout:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    kind = event.get('type')
                    if kind not in ('session', 'status', 'tool_call', 'tool_result', 'error', 'final'):
                        continue
                    counts[kind] += 1
                    if kind == 'session':
                        sid = event['sessionId']
                        if not sid or sessions.setdefault(seat, sid) != sid:
                            raise RuntimeError(f'{seat} DSH session ID changed')
                    if kind == 'tool_call':
                        tool = event.get('name') or event.get('toolName') or (event.get('call') or {}).get('name')
                        tools[tool or 'unknown'] += 1
                    _write(progress, {'seat': seat, 'session': sessions.get(seat), 'pid': proc.pid,
                                      'counts': counts, 'tools': tools, 'event': kind, 'ts': time.time()})
            code = proc.wait()
            if not terminal.exists():
                fail(f'{seat} DSH exited before settlement (code {code})')
            _write(progress, {'seat': seat, 'session': sessions.get(seat), 'exit': code,
                              'counts': counts, 'tools': tools, 'ts': time.time()})
        except Exception as exc:
            fail(f'{seat} DSH monitor failed: {exc}')

    try:
        for seat in SEATS:
            proc = processes[seat] = _launch(game, seat)
            reader = threading.Thread(target=watch, args=(seat, proc), daemon=True)
            reader.start()
            readers.append(reader)
        deadline = time.monotonic() + 120
        while not abort.exists():
            if len(sessions) == 2:
                if len(set(sessions.values())) != 2:
                    raise RuntimeError('DSH returned duplicate session IDs')
                try:
                    group = _workspace(sessions)
                except (OSError, ValueError, KeyError):
                    group = None  # registry can be in the middle of a write
                if group is not None:
                    _write(game / 'groups.json', {'project': group['title'], 'root': str(ROOT),
                                                  'sessions': sessions, 'verified_at': time.time()})
                    break
            if time.monotonic() >= deadline:
                fail('DSH registration timed out; check the desktop workspace plugin')
                break
            time.sleep(0.4)
        if abort.exists():
            return 3
        result = play_game()
        if not terminal.exists():
            fail('game returned without a terminal receipt')
            return 3
        deadline = time.monotonic() + 90
        for reader in readers:
            reader.join(max(0, deadline - time.monotonic()))
        ok = (result.get('ok') is True and not abort.exists()
              and all(not reader.is_alive() for reader in readers)
              and all(proc.poll() == 0 for proc in processes.values()))
        return 0 if ok else 3
    except BaseException as exc:
        fail(f'DSH duel interrupted: {exc}')
        raise
    finally:
        for proc in processes.values():
            _stop(proc)
        for reader in readers:
            reader.join(timeout=2)
