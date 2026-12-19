"""Two cooperating local player processes, one owner of the VCMI BattleOnly bridge.

Each seat gets its own view and submits a single order for an engine activation.
Only the coordinator runs the game or reads the full bridge directory.
"""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import time
import uuid

from auto_heros3 import battle_sim as bs

SEATS = ('red', 'blue')


def publish(path: Path, data: dict) -> None:
    """Atomic handoff even when an MCP poll briefly holds the old file on Windows."""
    tmp = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
    for attempt in range(30):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == 29:
                raise
            time.sleep(.02)


def read(path: Path) -> dict:
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}


def observation(game: Path, seat: str, timeout: float = 25) -> dict:
    """Long poll one seat. Never return the opponent's action list or spellbook."""
    deadline = time.monotonic() + timeout
    while True:
        end = read(game / 'terminal.json')
        if end:
            return {'terminal': end.get(seat) or {'error': end.get('error', 'match stopped')}}
        aborted = read(game / 'abort.json')
        if aborted:
            return {'terminal': {'error': aborted.get('reason')}}
        view = read(game / seat / 'turn.json')
        if view:
            return view
        if time.monotonic() >= deadline:
            return {'waiting': True, 'seat': seat}
        time.sleep(.25)


def submit(game: Path, seat: str, order: dict) -> dict:
    """Queue once. A lost acknowledgement must never cause an automatic replay."""
    folder = game / seat
    view = read(folder / 'turn.json')
    if not view or order.get('turn') != view['turn']:
        return {'error': 'stale turn', **observation(game, seat, 0)}
    if (folder / 'request.json').exists():
        return {'error': 'order already pending', 'waiting': True}
    token = uuid.uuid4().hex
    publish(folder / 'request.json', dict(order, token=token))
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        ack = read(folder / 'ack.json')
        if ack.get('token') == token:
            return {'order': ack['result'], **observation(game, seat, 12)}
        if (game / 'terminal.json').exists() or (game / 'abort.json').exists():
            return observation(game, seat, 0)
        time.sleep(.15)
    return {'waiting': True, 'error': 'receipt pending, poll turn()'}


def make_command(order: dict, view: dict) -> str:
    """Translate only battle commands. The caller cannot supply a seat or a raw line."""
    def number(key: str, limit: int = 2**31) -> int:
        n = order.get(key)
        if type(n) is not int or not 0 <= n < limit:
            raise ValueError(f'invalid {key}')
        return n

    if number('turn') != view['turn']:
        raise ValueError('stale turn')
    action = order.get('action')
    if action in ('wait', 'defend'):
        return f'battle_{action}'
    if action == 'move':
        return f"battle_move {number('x', 17)} {number('y', 11)}"
    if action in ('attack', 'approach'):
        return f"battle_{action} {number('target')}" + (' auto' if action == 'attack' else '')
    if action == 'cast':
        spell = number('spell')
        info = next((s for s in view['spells'] if spell == s['id']), None)
        if not info or not info['can_cast']:
            raise ValueError('spell unavailable')
        cmd = f'battle_cast_spell {spell}'
        if info['target_kind'] == 'unit':
            return f"{cmd} unit {number('target')}"
        if info['target_kind'] == 'hex':
            return f"{cmd} hex {number('x', 17)} {number('y', 11)}"
        if info['target_kind'] == 'none':
            return cmd
    raise ValueError('unsupported order')


def active_turn(state: dict) -> tuple[int, int, int] | None:
    b = state.get('battle') or {}
    seat, turn, stack = b.get('my_side'), b.get('activation'), b.get('active_stack')
    if (not b.get('active') or not b.get('ready') or not b.get('round')
            or type(turn) is not int or turn <= 0 or type(seat) is not int
            or seat not in (0, 1) or state.get('player') != seat):
        return None
    if any(s['id'] == stack and s['side'] == seat and s['count'] > 0 for s in b['stacks']):
        return seat, turn, stack
    return None


def player_view(battle: dict, actions: dict) -> dict:
    side = battle['my_side']
    stacks = [{k: row[k] for k in ('id', 'side', 'creature_name', 'count', 'hex',
                                   'waited', 'defending', 'shots') if k in row}
              for row in battle['stacks'] if row.get('count', 0) > 0]
    targets = [{k: row[k] for k in ('id', 'can_melee', 'can_shoot') if k in row}
               for row in actions['targets']]
    return {'seat': SEATS[side], 'my_side': side, 'turn': battle['activation'],
            'round': battle['round'], 'active': actions['active'], 'stacks': stacks,
            'targets': targets, 'hero': actions.get('hero'), 'spells': actions.get('spells', []),
            'move_hexes': actions.get('move_hexes', []),
            'turn_order': (actions.get('turn_order') or [])[:10]}


def project_result(receipt: dict, ledger: dict, since_ms: int) -> dict:
    # The original receipt belongs to the final active human, potentially either color.
    side = receipt.get('my_side')
    facts = bs.settlement_summary(receipt, ledger, since_ms=since_ms, side=side)
    rival = {'victory': 'defeat', 'defeat': 'victory', 'draw': 'draw'}[facts['outcome']]
    return {SEATS[side]: facts, SEATS[1-side]: {
        'outcome': rival, 'own_loss': facts['enemy_loss'], 'enemy_loss': facts['own_loss'],
        'own_loss_value': facts['enemy_loss_value'], 'enemy_loss_value': facts['own_loss_value']}}



def _play(agent, game: Path, report: dict, deadline: float) -> dict:
    from auto_heros3.runtime.vcmi_agent import StaleStateError

    state = game / 'state'
    last = 0
    view = {}
    previous_seat = None
    while time.monotonic() < deadline:
        abort = read(game / 'abort.json')
        if abort:
            raise RuntimeError(abort['reason'])
        try:
            snap = agent.state(2)
        except StaleStateError:
            snap = agent.raw_state() or {}
            if snap.get('in_game') is not False or not snap.get('battle_result'):
                raise
        receipt = snap.get('battle_result')
        if receipt:
            ledger = read(state / 'battle_casualties.json')
            result = project_result(receipt, ledger, report['started_ms'])
            report.update(result=result, battle_result=receipt, casualties=ledger)
            return result
        current = active_turn(snap)
        if not current or current[1] <= last:
            time.sleep(.2)
            continue
        index, turn, stack = current
        seat = SEATS[index]
        folder = game / seat
        prefix = f'duel {index} {turn} {stack} '
        if view.get('turn') != turn:
            if previous_seat is not None:
                publish(game / previous_seat / 'turn.json', {})
            status = agent.execute(prefix + 'battle_actions', result_timeout=10)
            if status.status == 'REJECTED':
                time.sleep(.2)
                continue
            if status.status != 'COMPLETED':
                raise RuntimeError(f'battle_actions: {status.status}')
            actions = read(state / 'battle_actions.json')
            if actions.get('active') != stack or not actions.get('mine'):
                raise ValueError('engine and player callback disagree')
            view = player_view(snap['battle'], actions)
            publish(folder / 'turn.json', view)
            previous_seat = seat
            with (game / 'turns.jsonl').open('a', encoding='utf-8') as output:
                output.write(json.dumps(dict(view, ts=time.time()), ensure_ascii=False) + '\n')
        request = read(folder / 'request.json')
        if not request:
            time.sleep(.25)
            continue
        command = None
        try:
            command = make_command(request, view)
        except ValueError as exc:
            ack = {'submitted': False, 'error': str(exc)}
        else:
            status = agent.execute(prefix + command, result_timeout=15)
            if status.status not in ('COMPLETED', 'REJECTED'):
                raise RuntimeError(f'{command}: {status.status}, stopping without retry')
            ack = {'submitted': status.status == 'COMPLETED', 'bridge': status.line}
            if ack['submitted']:
                last = turn
                report['submissions'][seat] += 1
                publish(folder / 'turn.json', {})
            elif 'duel_turn_changed' in status.line:
                publish(folder / 'turn.json', {})
                view = {}
        with (game / 'orders.jsonl').open('a', encoding='utf-8') as output:
            output.write(json.dumps(dict(ts=time.time(), seat=seat, turn=turn, stack=stack,
                                         round=snap['battle']['round'], order=command, **ack)) + '\n')
        (folder / 'request.json').unlink()
        publish(folder / 'ack.json', {'token': request['token'], 'result': ack})
    raise TimeoutError('duel time limit reached without an engine receipt')


def play_game(game: Path, roll: dict, max_seconds: float) -> dict:
    """One owner controls lifecycle. A timeout, agent exit or lost receipt is never a win."""
    from auto_heros3.recording.dpi import enable_per_monitor_v2
    from auto_heros3.runtime.vcmi_agent import VcmiAgent

    enable_per_monitor_v2()
    state = game / 'state'
    state.mkdir()
    scenario = roll['scenario']
    publish(state / 'battle_only.json', scenario)
    (state / 'start_options.txt').write_text('hotseat=1\n', encoding='utf-8')
    log = bs.ROOT / 'var' / 'logs' / 'vcmi' / 'VCMI_Client_log.txt'
    report = {'ok': False, 'started_ms': int(time.time()*1000),
              'submissions': {s: 0 for s in SEATS}, 'scenario_sha256': bs.scenario_digest(scenario)}
    started = False
    try:
        agent = VcmiAgent(str(state), 'BattleOnly', battle_only=scenario, log=False)
        started = agent.start()
        if not started:
            raise RuntimeError('VCMI did not start')
        agent.wait_in_game(90)
        report.update(offscreen=agent.window_is_offscreen(), pid=agent.session.client_pid)
        if not report['offscreen']:
            raise RuntimeError('client no longer off-screen')
        # Reject a single-human game before either seat can act.
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            lines = log.read_text(encoding='utf-8', errors='replace').splitlines()
            debug = next((line for line in reversed(lines) if '[battle-debug]' in line), '')
            if debug:
                break
            time.sleep(.5)
        report['engine_seats'] = debug
        if not all(key in debug for key in ('att=1 def=1', 'autoFight=0', 'humLeft=1 humRight=1')):
            raise RuntimeError('VCMI did not confirm two human seats')
        print('Both human seats confirmed, no auto-fight.', flush=True)
        terminal = _play(agent, game, report, time.monotonic() + max_seconds)
        publish(game / 'terminal.json', terminal)
    except Exception as exc:
        report['error'] = f'{type(exc).__name__}: {exc}'
    finally:
        if not (game / 'terminal.json').exists():
            publish(game / 'terminal.json', {'error': report.get('error', 'interrupted')})
        if started:
            try:
                report['stop'] = agent.stop()
            except Exception as exc:
                report['cleanup_error'] = str(exc)
            if log.is_file():
                shutil.copy2(log, game / 'client.log')
        stop = report.get('stop', {})
        report['ok'] = bool('result' in report and stop.get('killed') and not stop.get('leftover'))
        report['finished_ms'] = int(time.time()*1000)
        publish(game / 'summary.json', report)
        print(json.dumps(report, ensure_ascii=False), flush=True)
    return report
