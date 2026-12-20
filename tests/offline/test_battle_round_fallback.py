# -*- coding: utf-8 -*-
"""Offline tests for battle_round auto-fallback + multi-round play (2026-11-18).

Covered:
  F1  helpers: _enemy_hex / _best_move_hex (closest hex, deterministic tie-break, empty)
  F2  unreachable target -> battle_actions -> battle_move towards the same target (no interrupt)
  F3  war-machine stack (no legal attack, no move) -> battle_defend pass (no interrupt)
  F4  strict mode (allow_move=False, allow_defend=False) keeps the old attack_not_legal interrupt
  F5  rounds=2 plays two friendly rounds in ONE call (waits for the enemy turn in between)
  F6  every fallback order is recorded with its action ('move'/'defend') in the result

Run: python -X utf8 tools/run_offline_suite.py --suite test_battle_round_fallback.py
Exit code 0 only when every check passes.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import mcp_server_v2 as M  # noqa: E402
from test_action_contract import Env, bridge_err, bridge_ok  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, condition, detail: str = '') -> None:
    RESULTS.append((name, bool(condition), detail))
    print(('PASS ' if condition else 'FAIL ') + name + (f'  ({detail})' if detail else ''))


class BattleSim:
    """Tiny battle state machine: 2 friendly stacks (1, 2) vs enemy stack (3).

    `moves[stack_id]` is the legal move_hexes list; `legal[stack_id]` the enemy ids that stack can
    attack.  Enemy turns advance after `enemy_polls` state() reads; the next friendly round then
    starts with stack 1 and round+1.
    """

    def __init__(self, *, moves: dict, legal: dict, enemy_count: int = 10,
                 enemy_hex=(14, 5), enemy_polls: int = 3):
        self.moves = {int(k): [list(h) for h in v] for k, v in moves.items()}
        self.legal = {int(k): set(v) for k, v in legal.items()}
        self.enemy = 3
        self.enemy_count = enemy_count
        self.enemy_hex = list(enemy_hex)
        self.enemy_polls = enemy_polls
        self.polls = 0
        self.round = 1
        self.active = 1
        self.hexes = {1: [1, 1], 2: [1, 2]}
        self.defended: set = set()
        self.sent: list[str] = []
        self.state_calls = 0

    # -- state ---------------------------------------------------------------
    def _battle(self) -> dict:
        return {'active': True, 'active_stack': self.active, 'my_side': 0, 'round': self.round,
                'stacks': [
                    {'id': 1, 'side': 0, 'creature': 10, 'count': 10,
                     'hex': list(self.hexes[1])},
                    {'id': 2, 'side': 0, 'creature': 11, 'count': 10,
                     'hex': list(self.hexes[2])},
                    {'id': 3, 'side': 1, 'creature': 20, 'count': self.enemy_count,
                     'hex': list(self.enemy_hex)},
                ]}

    def state(self, timeout: float = 10.0) -> dict:
        self.state_calls += 1
        if self.active == self.enemy:
            self.polls += 1
            if self.polls >= self.enemy_polls:
                self.polls = 0
                self.round += 1
                self.active = 1
        return {'in_game': True, 'query': None, 'battle': self._battle()}

    # -- bridge --------------------------------------------------------------
    def _next_friendly(self) -> None:
        if self.active == 1:
            self.active = 2
        elif self.active == 2:
            self.active = self.enemy
            self.polls = 0

    def _actions_payload(self) -> dict:
        targets = [{'id': self.enemy, 'creature': 20, 'count': self.enemy_count,
                    'hex': list(self.enemy_hex), 'adjacent': False,
                    'can_melee': self.enemy in self.legal.get(self.active, set()),
                    'walk': False, 'attack_from': [None, None],
                    'can_shoot': False}]
        return {'active': self.active, 'mine': self.active in (1, 2),
                'actor': {'id': self.active, 'creature': 10, 'count': 10,
                          'hex': list(self.hexes.get(self.active, [0, 0])),
                          'shots': 0, 'counterattacks': 1},
                'move_hexes': self.moves.get(self.active, []),
                'targets': targets, 'turn_order': [1, 2, 3]}

    def execute(self, line: str, verify=None, result_timeout: float = 20.0):
        self.sent.append(line)
        if line == 'battle_actions':
            (M.STATE_DIR / 'battle_actions.json').write_text(
                json.dumps(self._actions_payload()), encoding='utf-8')
            return bridge_ok(len(self.sent), 'battle_actions')
        if line.startswith('battle_attack '):
            target = int(line.split()[1])
            if self.active in (1, 2) and target in self.legal.get(self.active, set()):
                self.enemy_count -= 1
                self._next_friendly()
                return bridge_ok(len(self.sent), line)
            return bridge_err(len(self.sent),
                              f'cannot_attack target={target} can_melee=0 walk=0 can_shoot=0')
        if line.startswith('battle_move '):
            _, x, y = line.split()
            if self.moves.get(self.active):
                self.hexes[self.active] = [int(x), int(y)]
                self._next_friendly()
                return bridge_ok(len(self.sent), line)
            return bridge_err(len(self.sent), 'cannot_move')
        if line == 'battle_defend':
            self.defended.add(self.active)
            self._next_friendly()
            return bridge_ok(len(self.sent), line)
        return bridge_ok(len(self.sent), line)


# ------------------------------------------------------------------ helpers
def test_helpers() -> None:
    check('F1a _best_move_hex picks the reachable hex closest to the target',
          M._best_move_hex([[1, 1], [3, 3], [5, 5]], (5, 4)) == (5, 5),
          str(M._best_move_hex([[1, 1], [3, 3], [5, 5]], (5, 4))))
    check('F1b _best_move_hex is deterministic on ties',
          M._best_move_hex([[2, 2], [2, 2], [1, 3]], (2, 1)) == (2, 2),
          str(M._best_move_hex([[2, 2], [2, 2], [1, 3]], (2, 1))))
    check('F1c _best_move_hex returns None without legal hexes',
          M._best_move_hex([], (2, 1)) is None and M._best_move_hex([[1, 1]], None) is None)
    check('F1d _enemy_hex maps the enemy id to its hex and tolerates missing ids',
          M._enemy_hex([{'id': 3, 'hex': [14, 5]}], 3) == (14, 5)
          and M._enemy_hex([{'id': 3, 'hex': [14, 5]}], 9) is None)


# ------------------------------------------------------------------ fallbacks
def test_move_fallback() -> None:
    sim = BattleSim(moves={1: [[3, 3], [5, 5]], 2: []}, legal={1: set(), 2: {3}})
    with Env() as env:
        env.agent(sim)
        res = M.battle_round(target=3, allow_move=True, allow_defend=True,
                             thought='第一轮测试思考')
        check('F2a unreachable target does not interrupt the round',
              res.get('status') == 'completed' and res.get('interrupt') is None,
              str(res.get('status')) + ' ' + str(res.get('reason')))
        check('F2b the refused stack moves to the closest hex towards the target',
              'battle_move 5 5' in sim.sent, f'sent={sim.sent}')
        actions = [order.get('action') for order in res.get('orders') or []]
        check('F2c orders record move then attack', actions == ['move', 'attack'],
              f'actions={actions}')
        check('F2d the result counts the fallback move',
              res.get('moves') == 1 and res.get('accepted_orders') == 2,
              f"moves={res.get('moves')} accepted={res.get('accepted_orders')}")
        move_order = next(o for o in res['orders'] if o.get('action') == 'move')
        check('F2e the move order carries the chosen hex and the same target',
              move_order.get('hex') == [5, 5] and move_order.get('target') == 3, str(move_order))
        overlay = (M.STATE_DIR / 'overlay.jsonl').read_text(encoding='utf-8')
        check('F2f thought= is written to the video overlay (LLM 思考 panel)',
              '第一轮测试思考' in overlay and res.get('thought') == '第一轮测试思考',
              overlay[-160:])
        check('F2g the reasoning is re-emitted per order (per-step panel refresh)',
              '第1步' in overlay and '第2步' in overlay, overlay[-220:])


def test_defend_fallback() -> None:
    sim = BattleSim(moves={1: [], 2: []}, legal={1: set(), 2: {3}})
    with Env() as env:
        env.agent(sim)
        res = M.battle_round(target=3, allow_move=True, allow_defend=True)
        check('F3a a war-machine stack (no attack, no move) defends instead of interrupting',
              res.get('status') == 'completed' and sim.sent[:3] ==
              ['battle_attack 3', 'battle_actions', 'battle_defend'],
              f'sent={sim.sent}')
        check('F3b the defend fallback is counted and recorded',
              res.get('defends') == 1
              and [o.get('action') for o in res.get('orders') or []] == ['defend', 'attack'],
              f"defends={res.get('defends')} orders={res.get('orders')}")


def test_strict_mode() -> None:
    sim = BattleSim(moves={1: [[3, 3], [5, 5]], 2: []}, legal={1: set(), 2: {3}})
    with Env() as env:
        env.agent(sim)
        res = M.battle_round(target=3, allow_move=False, allow_defend=False)
        check('F4a strict mode keeps the old attack_not_legal interrupt',
              res.get('status') == 'interrupted'
              and (res.get('interrupt') or {}).get('reason') == 'attack_not_legal',
              str(res)[:200])
        check('F4b strict mode sends only the refused attack',
              sim.sent == ['battle_attack 3'], f'sent={sim.sent}')


def test_multi_round() -> None:
    sim = BattleSim(moves={1: [[5, 5]], 2: []}, legal={1: set(), 2: {3}})
    with Env() as env:
        env.agent(sim)
        res = M.battle_round(target=3, allow_move=True, allow_defend=True, rounds=2)
        check('F5a rounds=2 plays two friendly rounds in one call',
              res.get('rounds_played') == 2 and res.get('interrupt') is None,
              f"rounds_played={res.get('rounds_played')} reason={res.get('reason')}")
        # round 1: move + attack; round 2: attack stack 1 (now legal) + attack stack 2 -> enemy turn
        check('F5b the second round is played after the enemy turn',
              sim.sent.count('battle_attack 3') >= 3, f'sent={sim.sent}')
        check('F5c multi-round orders are recorded in one result',
              len(res.get('orders') or []) >= 3, f"orders={len(res.get('orders') or [])}")


def test_battle_result_payload() -> None:
    check('F6a missing battle_result is rejected', M._battle_result({}) is None)
    check('F6b invalid battle_result is rejected',
          M._battle_result({'battle_result': {'valid': False}}) is None)
    outcome = M._battle_result({'battle_result': {
        'valid': True, 'outcome': 'defeat', 'we_won': False, 'winner': 1,
        'my_side': 0, 'result': 0, 'result_name': 'NORMAL',
        'attacker_losses': 65, 'defender_losses': 23, 'ts': 1}})
    check('F6c a valid defeat result is surfaced',
          bool(outcome) and outcome.get('outcome') == 'defeat'
          and outcome.get('we_won') is False, str(outcome))


def test_each_actor_checks_reachability() -> None:
    sim = BattleSim(moves={1: [], 2: [[5, 5]]}, legal={1: {3}, 2: set()})
    with Env() as env:
        env.agent(sim)
        result = M.battle_round(target=3, require_reachable=True)
        check('F7 same focus is rechecked for the next actor',
              result.get('interrupt', {}).get('reason') == 'focus_unreachable'
              and sim.sent.count('battle_attack 3') == 1
              and sim.sent.count('battle_actions') == 2
              and not any(order.startswith(('battle_move', 'battle_defend')) for order in sim.sent))


def main() -> int:
    test_helpers()
    test_move_fallback()
    test_defend_fallback()
    test_battle_result_payload()
    test_strict_mode()
    test_each_actor_checks_reachability()
    test_multi_round()
    failed = [item for item in RESULTS if not item[1]]
    print(f'\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
