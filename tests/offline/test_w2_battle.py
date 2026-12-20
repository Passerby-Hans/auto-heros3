# -*- coding: utf-8 -*-
"""Offline regression tests for the W2 battle batch (no game, no client, no network).

Covered:
  V1  battle_attack validation: optional mode auto|melee|shot; bad mode rejected before send
  V2  battle_approach is a separate explicit action (line = battle_approach <target>)
  Z1  attack verifier: target killed/count drop -> completed; battle ended -> completed;
      no kill but turn advanced -> submitted (never a fabricated completed)
  Z2  approach verifier: active stack hex changed -> completed
  R1  battle_round: a bridge REFUSAL (cannot_attack) interrupts the round, no silent approach,
      no retry loop
  R2  the last stack can disappear before the result window opens; only a fresh, matching
      settlement may close the round, including after a single-round handoff
  A1  battle_actions() returns the read-only legal-action dump
  S1  source guards: the bridge uses engine legality queries (battleCanAttackUnit /
      battleCanAttackHex / battleCanShoot), has no silent move inside battle_attack, and
      battle_actions is registered as a read-only command
Run: python -X utf8 tools/test_w2_battle.py
Exit code 0 only when every check passes.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import mcp_server_v2 as M  # noqa: E402
from vcmi_agent import StaleStateError  # noqa: E402
from test_action_contract import (  # noqa: E402
    Env, FakeAgent, bridge_err, bridge_ok, bridge_unknown, state,
)

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, condition, detail: str = '') -> None:
    RESULTS.append((name, bool(condition), detail))
    print(('PASS ' if condition else 'FAIL ') + name + (f'  ({detail})' if detail else ''))


def battle_state(active_stack=1, our_count=10, enemy_count=10, our_hex=(1, 1),
                 enemy_hex=(2, 2), active=True, our_side=0) -> dict:
    return state(battle={
        'active': active, 'active_stack': active_stack, 'my_side': our_side,
        'stacks': [
            {'id': 1, 'side': our_side, 'creature': 10, 'count': our_count,
             'hex': list(our_hex)},
            {'id': 2, 'side': 1 - our_side, 'creature': 20, 'count': enemy_count,
             'hex': list(enemy_hex)},
        ],
    })


# ------------------------------------------------------------------ V: validation / command lines
def test_validation_and_lines() -> None:
    with Env() as env:
        fake = env.agent(FakeAgent([battle_state(), battle_state(enemy_count=7)]))
        res = M.game_act('battle_attack', {'stack': 2, 'mode': 'shot'})
        check('V1a explicit shot mode reaches the bridge',
              fake.sent == ['battle_attack 2 shot'] and res.get('status') == 'completed',
              f'sent={fake.sent} status={res.get("status")}')
        check('V1a2 the bridge reply is exposed as evidence (walk/shot/from)',
              'battle_attack 2 shot' in str(res.get('bridge_line') or ''),
              str(res.get('bridge_line')))
    with Env() as env:
        fake = env.agent(FakeAgent([battle_state()]))
        res = M.game_act('battle_attack', {'stack': 2, 'mode': 'nuke'})
        check('V1b invalid attack mode rejected before send',
              res.get('ok') is False and 'must be one of' in str(res.get('error'))
              and fake.sent == [], str(res.get('error')))
    with Env() as env:
        fake = env.agent(FakeAgent([battle_state()]))
        res = M.game_act('battle_attack', {'stack': 2, 'mode': 'auto', 'extra': 1})
        check('V1c unexpected attack argument rejected', res.get('ok') is False
              and fake.sent == [], str(res.get('error')))
    with Env() as env:
        fake = env.agent(FakeAgent([battle_state(), battle_state(active_stack=3,
                                                                 our_hex=(2, 1))]))
        res = M.game_act('battle_approach', {'target': 2})
        check('V2a battle_approach is a separate explicit command',
              fake.sent == ['battle_approach 2'] and res.get('status') == 'completed',
              f'sent={fake.sent} status={res.get("status")}')
    with Env() as env:
        fake = env.agent(FakeAgent([battle_state()]))
        res = M.game_act('battle_approach', {})
        check('V2b battle_approach requires a target',
              res.get('ok') is False and 'missing args' in str(res.get('error'))
              and fake.sent == [], str(res.get('error')))


# ------------------------------------------------------------------ Z: verifiers
def test_attack_verifier() -> None:
    with Env() as env:
        env.agent(FakeAgent([battle_state(enemy_count=10), battle_state(enemy_count=7)]))
        res = M.game_act('battle_attack', {'stack': 2})
        check('Z1a kill/count drop -> completed',
              res.get('status') == 'completed'
              and '10->7' in str(res.get('evidence')), str(res.get('evidence')))
    with Env() as env:
        env.agent(FakeAgent([battle_state(), battle_state(active_stack=3)]))
        res = M.game_act('battle_attack', {'stack': 2})
        check('Z1b non-killing hit -> submitted, never completed',
              res.get('status') == 'submitted' and res.get('ok') is False
              and 'no kill' in str(res.get('evidence')), str(res.get('evidence')))
    with Env() as env:
        env.agent(FakeAgent([battle_state(), battle_state(active=False)]))
        res = M.game_act('battle_attack', {'stack': 2})
        check('Z1c battle ended -> completed',
              res.get('status') == 'completed', str(res.get('evidence')))
    with Env() as env:
        after = battle_state()
        after['battle']['stacks'] = [after['battle']['stacks'][0]]
        env.agent(FakeAgent([battle_state(), after]))
        res = M.game_act('battle_attack', {'stack': 2})
        check('Z1d target removed -> completed',
              res.get('status') == 'completed' and 'gone' in str(res.get('evidence')),
              str(res.get('evidence')))
    with Env() as env:
        env.agent(FakeAgent([battle_state(), battle_state()]))
        res = M.game_act('battle_attack', {'stack': 2})
        check('Z1e no observable change -> submitted (retry path, not completed)',
              res.get('status') == 'submitted', str(res.get('status')))


def test_approach_verifier() -> None:
    with Env() as env:
        env.agent(FakeAgent([battle_state(active_stack=1, our_hex=(1, 1)),
                             battle_state(active_stack=3, our_hex=(2, 1))]))
        res = M.game_act('battle_approach', {'target': 2})
        check('Z2a moved stack -> completed',
              res.get('status') == 'completed' and 'moved' in str(res.get('evidence')),
              str(res.get('evidence')))
    with Env() as env:
        env.agent(FakeAgent([battle_state(active_stack=1), battle_state(active_stack=3)]))
        res = M.game_act('battle_approach', {'target': 2})
        check('Z2b not moved yet -> submitted',
              res.get('status') == 'submitted', str(res.get('status')))


# ------------------------------------------------------------------ R: battle_round refusal
def test_battle_round_refusal() -> None:
    with Env() as env:
        fake = env.agent(FakeAgent([battle_state()],
                                   results=[bridge_err(1, 'cannot_attack target=2 '
                                                          'can_melee=0 walk=0 can_shoot=0')]))
        # strict mode: no auto move/defend fallback (2026-11-18 default changed, see
        # test_battle_round_fallback.py for the new fallback contract)
        res = M.battle_round(target=2, allow_move=False, allow_defend=False)
        check('R1a refused attack interrupts the round',
              res.get('status') == 'interrupted'
              and (res.get('interrupt') or {}).get('reason') == 'attack_not_legal',
              str(res)[:240])
        check('R1b refused attack is not retried and no approach is sent',
              fake.sent == ['battle_attack 2'], f'sent={fake.sent}')
        check('R1c interrupt lists a legal-action hint',
              'battle_actions' in str((res.get('interrupt') or {}).get('hint')),
              str((res.get('interrupt') or {}).get('hint')))


def test_battle_round_settlement_window() -> None:
    # The battle UI is still active but the final enemy is no longer in battleGetStacks().
    closing = battle_state(active_stack=-1)
    closing['battle']['stacks'].pop()
    ended = StaleStateError('in_game=false')
    for phase in ('last_stack', 'enemy_handoff', 'between_rounds', 'adventure'):
        with Env() as env, patch('time.sleep', lambda _: None):
            win = phase != 'enemy_handoff'
            receipt = {'valid': True, 'outcome': 'victory' if win else 'defeat',
                       'my_side': 0, 'winner': 0 if win else 1, 'we_won': win}
            terminal = {'in_game': False, 'ts': 23, 'battle_result': receipt}
            after = closing if phase == 'last_stack' else battle_state(active_stack=2)
            last = dict(state(), battle_result=receipt) if phase == 'adventure' else ended
            transition = closing if phase in ('last_stack', 'between_rounds') else last
            frames = [battle_state(), after, after, transition, last]
            fake = env.agent(FakeAgent(frames, on_execute=lambda _: receipt.update(
                ts=int(time.time() * 1000))))
            raw = iter([closing, terminal])
            fake.raw_state = lambda timeout: None if phase == 'adventure' else next(raw, terminal)
            first = M.battle_round(target=2, allow_auto_enter=True,
                                   rounds=2 if phase == 'between_rounds' else 1)
            second = M.battle_round(target=2)
            check(f'R2 {phase}: final receipt survives the transition and is delivered once',
                  first.get('battle_result') == receipt and first.get('completed') == 1
                  and first.get('battle') is None and not second.get('battle_result')
                  and fake.sent == ['battle_attack 2'], str(first)[:180])

    with Env() as env, patch('time.sleep', lambda _: None):
        late = battle_state(active_stack=-1)
        late['battle'].update(round=3, my_side=-1)
        late['battle']['stacks'].pop(0)
        fake = env.agent(FakeAgent([late, ended]))
        fake.raw_state = lambda timeout: {
            'in_game': False, 'ts': 35, 'battle_result': {
                'valid': True, 'outcome': 'defeat', 'winner': 1, 'my_side': 0,
                'we_won': False, 'ts': int(time.time() * 1000)}}
        res = M.battle_round(target=2, allow_auto_enter=True)
        check('R2 last friendly stack lost between calls is not a new deployment',
              res.get('settlement_only') and res.get('outcome') == 'defeat'
              and not fake.sent, str(res)[:160])

    for mode in ('BattleOnly', 'Maps/Arrogance'):
        with Env() as env, patch('time.sleep', lambda _: None):
            late = battle_state(active_stack=-1)
            late['battle'].update(round=3)
            late['battle']['stacks'].pop(0)
            receipt = {'valid': True, 'outcome': 'defeat', 'winner': 1, 'my_side': 0,
                       'we_won': False, 'ts': int(time.time() * 1000) - 300}
            late['battle_result'] = receipt
            fake = env.agent(FakeAgent([late, ended]))
            fake.session = SimpleNamespace(session_id='current', map_name=mode,
                                           client_create_time=time.time() - 60)
            fake.raw_state = lambda timeout: {'in_game': False, 'battle_result': receipt}
            first = M.battle_round(target=2)
            second = M.battle_round(target=2)
            expected = mode == 'BattleOnly'
            check(f'R2 {mode}: only one-shot battles may accept a prior receipt in the closing UI',
                  bool(first.get('settled_between_calls')) == expected
                  and first.get('battle_result') == (receipt if expected else None)
                  and not second.get('battle_result') and not fake.sent)

    for kind in ('missing', 'previous_battle', 'other_session'):
        with Env() as env, patch('time.sleep', lambda _: None):
            (M._dir() / 'state_epoch.json').write_text(json.dumps({'started_at': time.time() - 60}))
            stale = {'valid': True, 'outcome': 'victory', 'ts': int(time.time() * 1000) - 1000}
            raw = {'in_game': False, 'ts': 23}
            if kind != 'missing':
                raw['battle_result'] = stale
            if kind == 'other_session':
                raw['session_id'] = 'foreign'
            fake = env.agent(FakeAgent([battle_state(), closing],
                                       on_execute=lambda _: stale.update(ts=int(time.time() * 1000))
                                       if kind == 'other_session' else None))
            fake.session = SimpleNamespace(session_id='current')
            fake.raw_state = lambda timeout: raw
            res = M.battle_round(target=2, allow_auto_enter=True)
            check(f'R2 {kind}: an empty enemy list alone cannot establish victory',
                  'battle_result' not in res and 'outcome' not in res
                  and fake.sent == ['battle_attack 2'], str(res)[:180])


# ------------------------------------------------------------------ A: battle_actions tool
def test_battle_actions_tool() -> None:
    payload = {'active': 1, 'mine': True,
               'actor': {'id': 1, 'creature': 10, 'count': 10, 'hex': [1, 1],
                         'shots': 0, 'counterattacks': 1},
               'move_hexes': [[1, 1], [2, 1]],
               'targets': [{'id': 2, 'creature': 20, 'count': 10, 'hex': [2, 2],
                            'adjacent': False, 'can_melee': True, 'walk': True,
                            'attack_from': [2, 1], 'can_shoot': False}],
               'turn_order': [1, 2]}
    with Env() as env:
        def on_execute(_line: str) -> None:
            state_dir = env.root / 'state'
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / 'battle_actions.json').write_text(
                json.dumps(payload), encoding='utf-8')
        env.agent(FakeAgent([battle_state()], on_execute=on_execute))
        res = M.battle_actions()
        check('A1a battle_actions returns the bridge dump',
              res.get('ok') is True and res.get('targets') == payload['targets'],
              str(res)[:160])
        check('A1b legal attack-from hex is reported',
              (res.get('targets') or [{}])[0].get('attack_from') == [2, 1],
              str(res.get('targets')))
        check('A1c the refreshed cache is reported as a successful query', res.get('ok') is True
              and res.get('bridge_status') == 'COMPLETED', str(res.get('bridge_status')))
        check('A1d the cache path is not misreported as stale on a normal refresh',
              res.get('status') != 'stale_cache', str(res.get('status')))
    # A stale cache must never be returned when the bridge rejects or times out the query, and a
    # COMPLETED reply that did not rewrite the cache must be rejected as stale.
    old_payload = {'active': 99, 'targets': [{'id': 99, 'creature': 99, 'count': 99,
                                              'hex': [9, 9]}], 'round': 99}
    with Env() as env:
        state_dir = env.root / 'state'
        state_dir.mkdir(parents=True, exist_ok=True)
        cache = state_dir / 'battle_actions.json'
        cache.write_text(json.dumps(old_payload), encoding='utf-8')
        env.agent(FakeAgent([battle_state()], results=[bridge_err(1, 'no_active_stack')]))
        res = M.battle_actions()
        check('A2a rejected/deployment round never falls back to the old cache',
              res.get('ok') is False and res.get('status') == 'deployment'
              and 'no active stack' in str(res.get('error')),
              str(res)[:200])
        check('A2b rejected/deployment reply does not leak old targets',
              'OLD' not in str(res) and res.get('targets') is None,
              str(res.get('targets')))
    with Env() as env:
        state_dir = env.root / 'state'
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / 'battle_actions.json').write_text(json.dumps(old_payload), encoding='utf-8')
        env.agent(FakeAgent([battle_state()], results=[bridge_unknown(1)]))
        res = M.battle_actions()
        check('A2c UNKNOWN bridge reply never falls back to the old cache',
              res.get('ok') is False and res.get('status') == 'unknown'
              and res.get('targets') is None, str(res)[:200])
    with Env() as env:
        state_dir = env.root / 'state'
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / 'battle_actions.json').write_text(json.dumps(old_payload), encoding='utf-8')
        env.agent(FakeAgent([battle_state()]))  # bridge says COMPLETED but writes nothing
        res = M.battle_actions()
        check('A2d COMPLETED without a refreshed cache is rejected as stale',
              res.get('ok') is False and res.get('status') == 'stale_cache'
              and res.get('targets') is None, str(res)[:200])
    with Env() as env:
        env.agent(FakeAgent([battle_state()]))  # no cache file at all
        res = M.battle_actions()
        check('A2e missing cache after a COMPLETED reply is an explicit error',
              res.get('ok') is False and res.get('status') == 'missing'
              and 'unreadable' in str(res.get('error')), str(res)[:200])
    with Env() as env:
        env.agent(FakeAgent([state()]))
        res = M.battle_actions()
        check('A1e no battle -> explicit error', res.get('ok') is False
              and 'no active battle' in str(res.get('error')), str(res.get('error')))


# ------------------------------------------------------------------ S: bridge source guards
def test_end_turn_battle_gate() -> None:
    """A battle (incl. the round0 deployment phase) must reject end_turn BEFORE sending."""
    with Env() as env:
        fake = env.agent(FakeAgent([battle_state()]))
        res = M.game_act('end_turn', {})
        evidence = str(res.get('evidence') or res.get('detail') or '')
        check('A3a end_turn during a battle is rejected without a bridge command',
              res.get('ok') is False and res.get('status') == 'rejected'
              and res.get('sent') is False and fake.sent == [],
              f"status={res.get('status')} sent={fake.sent}")
        check('A3b the battle gate names the battle and points at the battle tools',
              'battle is still active' in evidence and 'battle_round' in evidence,
              evidence[:200])
    with Env() as env:
        fake = env.agent(FakeAgent([battle_state(active_stack=-1)]))
        res = M.game_act('end_turn', {})
        evidence = str(res.get('evidence') or res.get('detail') or '')
        check('A3c the deployment phase (active_stack=-1) is covered by the same gate',
              res.get('ok') is False and res.get('sent') is False and fake.sent == []
              and 'deployment phase' in evidence, evidence[:200])


def test_bridge_source_guards() -> None:
    text = (ROOT / 'platform' / 'vcmi-patch' / 'client' / 'AgentBridge.cpp').read_text(
        encoding='utf-8')
    start = text.index('void doBattleAttack(')
    end = text.index('void doBattleApproach(')
    attack_body = text[start:end]
    check('S1a attack uses engine legality queries',
          'battleCanAttackUnit' in text and 'battleCanAttackHex' in text
          and 'battleCanShoot(ctx.active, targetHex)' in text,
          'battleCanAttackUnit/Hex + battleCanShoot')
    check('S1b walk-and-attack uses engine attack-from hex',
          'makeMeleeAttack(ctx.active, target->getPosition(),' in text
          and 'legality.attackFrom' in attack_body,
          'makeMeleeAttack(..., attackFrom)')
    check('S1c attack never silently moves',
          'makeMove' not in attack_body and 'cannot_attack' in attack_body,
          'no makeMove inside doBattleAttack')
    check('S1d explicit approach command exists',
          'void doBattleApproach(' in text and 'makeMove(ctx.active, best)' in text,
          'doBattleApproach')
    check('S1e battle_move validates destination',
          'ERR illegal_move' in text and 'toWhichHexMove(available, ctx.active, dest)' in text,
          'illegal_move check')
    check('S1f battle_actions is a read-only command',
          'op == "battle_actions"' in text.split('const bool readOnly =', 1)[1].split(';', 1)[0]
          and 'doBattleActions(previewSpell);' in text.split('else if (op == "battle_actions")', 1)[1].split('else if', 1)[0],
          'readOnly + dispatch')
    check('S1g battle observation exposes ammo/counterattacks/stance',
          '\\"shots\\":{\\"available\\":' in text
          and '\\"counterattacks\\":{\\"available\\":' in text
          and '\\"waited\\":' in text and '\\"defending\\":' in text,
          'shots/counterattacks/defending/waited')


def main() -> int:
    test_validation_and_lines()
    test_attack_verifier()
    test_approach_verifier()
    test_battle_round_refusal()
    test_battle_round_settlement_window()
    test_battle_actions_tool()
    test_end_turn_battle_gate()
    test_bridge_source_guards()
    failed = [item for item in RESULTS if not item[1]]
    print(f'\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
