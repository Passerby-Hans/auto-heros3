# -*- coding: utf-8 -*-
"""Offline checks for the random battle arena roller (no game, no client, no network).

Covered:
  R1  catalog loads the installed content (creatures/heroes/spells/artifacts/terrains)
  R2  a default roll has 2 slots x 7 distinct stacks and a land terrain
  R3  balance ratio stays in the playable band and the same seed is deterministic
  R4  artifacts only ever use consecutive backpack slots from 19 (the putArtifact crash rule)
  R5  --scale multiplies every stack amount exactly
  R6  --grind: tanky preset (prim 0/30/0/0, armorer expert, no spells/war machines/artifacts)
  R7  --grind-army diamond/tankmix produce the mirrored compositions and ratio 1.0
  R8  unknown grind_army is rejected; siege sets selectedTown and drops enemy artifacts
  R9  --scale is validated (0/negative counts as 1); format_summary flags long battles
  Duel  hotseat activation, seat-specific handoff, orders and casualty projections

Run: python -X utf8 tools/run_offline_suite.py --suite test_battle_arena.py
Exit code 0 only when every check passes.
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT))

from auto_heros3 import battle_duel as duel, battle_sim as bs  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, condition, detail: str = '') -> None:
    RESULTS.append((name, bool(condition), detail))
    print(('PASS ' if condition else 'FAIL ') + name + (f'  ({detail})' if detail else ''))


def _slots(roll: dict) -> list[dict]:
    return roll['scenario']['slots']


def test_catalog() -> None:
    cat = bs.catalog()
    check('R1a catalog loads creatures/heroes/spells/artifacts',
          len(cat['creatures']) >= 100 and len(cat['heroes']) >= 100
          and len(cat['spells']) >= 30 and len(cat['artifacts']) >= 50,
          f"creatures={len(cat['creatures'])} heroes={len(cat['heroes'])} "
          f"spells={len(cat['spells'])} artifacts={len(cat['artifacts'])}")
    check('R1b only land terrains with battlefield graphics are offered',
          set(cat['terrains']) <= set(bs.LAND_TERRAINS) and len(cat['terrains']) >= 6,
          str(cat['terrains']))


def test_default_roll() -> None:
    roll = bs.roll_scenario(11)
    slots = _slots(roll)
    check('R2a a default roll has two slots with seven stacks each',
          len(slots) == 2
          and all(len(slot['selectedArmy']) == 7 for slot in slots),
          f'slots={len(slots)}')
    check('R2b the seven stacks are distinct creatures',
          all(len({stack['type'] for stack in slot['selectedArmy']}) == 7 for slot in slots),
          'duplicate creature in an army')
    check('R2c terrain is a core land terrain',
          roll['scenario']['selectedTerrain'] in {f'core:{t}' for t in bs.LAND_TERRAINS},
          roll['scenario']['selectedTerrain'])
    ratio = roll['meta']['balance_ratio']
    check('R3a balance ratio stays inside the playable band', 0.7 <= ratio <= 1.45, str(ratio))
    again = bs.roll_scenario(11)
    check('R3b the same seed reproduces the same scenario',
          json.dumps(again['scenario'], sort_keys=True)
          == json.dumps(roll['scenario'], sort_keys=True), 'seed not deterministic')


def test_mirror_roll() -> None:
    original = bs.roll_scenario(51)
    mirrored = bs.roll_scenario(51, mirror=True)
    left, right = _slots(mirrored)
    check('Mirror preserves the seeded attacker, copies every field and retains terrain',
          left == right == _slots(original)[0]
          and mirrored['scenario']['selectedTerrain'] == original['scenario']['selectedTerrain'],
          str(left['selectedHero']))
    check('Mirror summary describes identical sides and equal strength',
          mirrored['meta']['slots'][0] == mirrored['meta']['slots'][1]
          and mirrored['meta']['balance_ratio'] == 1.0 and '双方镜像' in bs.format_summary(mirrored),
          str(mirrored['meta']['balance_ratio']))
    right['selectedArmy'][0]['amount'] += 1
    check('Changing one mirror army leaves the other independent',
          left == _slots(original)[0], str(left['selectedArmy'][0]))
    try:
        bs.roll_scenario(51, mirror=True, siege=True)
    except ValueError as exc:
        check('Mirror rejects asymmetric town sieges', 'field' in str(exc), str(exc))
    else:
        check('Mirror rejects asymmetric town sieges', False, 'accepted siege')


def test_artifact_slots() -> None:
    bad = []
    for seed in range(1, 40):
        for slot in _slots(bs.roll_scenario(seed)):
            positions = sorted(slot['artifacts'].values())
            if positions and positions != list(range(19, 19 + len(positions))):
                bad.append((seed, positions))
    check('R4a artifact backpack slots are consecutive from 19 (putArtifact safety rule)',
          not bad, str(bad[:3]))


def test_scale() -> None:
    base = bs.roll_scenario(12)
    scaled = bs.roll_scenario(12, scale=3)
    mismatches = []
    for slot_a, slot_b in zip(_slots(base), _slots(scaled)):
        for stack_a, stack_b in zip(slot_a['selectedArmy'], slot_b['selectedArmy']):
            if stack_b['amount'] != stack_a['amount'] * 3:
                mismatches.append((stack_a, stack_b))
    check('R5a scale multiplies every stack amount exactly', not mismatches, str(mismatches[:2]))
    zero = bs.roll_scenario(12, scale=0)
    check('R5b scale below 1 is clamped to 1 (never zero-sized stacks)',
          all(stack['amount'] >= 1 for slot in _slots(zero) for stack in slot['selectedArmy']),
          'zero amount found')


def test_grind() -> None:
    roll = bs.roll_scenario(3, grind=True, grind_army='mix', magic=False)
    meta = roll['meta']
    slots = _slots(roll)
    check('R6a grind marks the meta and uses prim 0/30/0/0 on both heroes',
          meta['grind'] is True and meta['grind_army'] == 'mix'
          and all(slot['primSkillLevel'] == [0, 30, 0, 0] for slot in slots),
          str([slot['primSkillLevel'] for slot in slots]))
    check('R6b grind gives expert Armorer and no spells/war machines/artifacts',
          all(slot['secSkillLevel'][0] == {'skill': 'core:armorer', 'masteryLevel': 'expert'}
              and slot['spells'] == [] and slot['spellBook'] is False
              and slot['warMachines'] is False and slot['artifacts'] == {}
              for slot in slots), str([slot['spells'] for slot in slots]))
    check('R6c grind armies stay within the tier-balance band', 0.7 <= meta['balance_ratio'] <= 1.45,
          str(meta['balance_ratio']))

    diamond = bs.roll_scenario(4, grind=True, grind_army='diamond', magic=False)
    types = [stack['type'] for slot in _slots(diamond) for stack in slot['selectedArmy']]
    check('R7a diamond grind is a mirrored 7x diamond golem army',
          types == ['core:diamondGolem'] * 14 and diamond['meta']['balance_ratio'] == 1.0,
          str(sorted(set(types))))
    amounts = [stack['amount'] for stack in _slots(diamond)[0]['selectedArmy']]
    check('R7b diamond grind uses the level-6 count upper bound times scale',
          amounts == [bs.MAX_COUNT_BY_LEVEL[6]] * 7, str(amounts))

    tankmix = bs.roll_scenario(4, grind=True, grind_army='tankmix', magic=False)
    types = [stack['type'].split(':', 1)[1] for slot in _slots(tankmix) for stack in slot['selectedArmy']]
    check('R7c tankmix grind is 4x diamondGolem + 3x hydra on both sides',
          types == ['diamondGolem'] * 4 + ['hydra'] * 3
          + ['diamondGolem'] * 4 + ['hydra'] * 3, str(types))


def test_validation() -> None:
    try:
        bs.roll_scenario(6, grind=True, grind_army='nope', magic=False)
    except ValueError as exc:
        check('R8a unknown grind army is rejected', 'grind_army' in str(exc), str(exc))
    else:
        check('R8a unknown grind army is rejected', False, 'no ValueError')
    siege = bs.roll_scenario(7, siege=True)
    towns = set(bs.catalog()['towns'])
    check('R8b siege selects a core town and drops the enemy artifacts',
          not towns.intersection({'neutral', 'random'})
          and siege['scenario']['selectedTown'] in {f'core:{town}' for town in towns}
          and siege['scenario']['slots'][1]['artifacts'] == {},
          str(siege['scenario'].get('selectedTown')))
    with patch.dict(bs.catalog(), towns=[]):
        try:
            bs.roll_scenario(7, siege=True)
        except ValueError as exc:
            check('R8c siege requires an installed town', 'town' in str(exc), str(exc))
        else:
            check('R8c siege requires an installed town', False, 'accepted a missing town')
    summary = bs.format_summary(bs.roll_scenario(3, grind=True, grind_army='diamond', scale=2, magic=False))
    check('R9a summary flags the grind composition and scale',
          '长局 grind(diamond)' in summary and '规模 x2' in summary, summary.splitlines()[0])


def test_random_grind() -> None:
    roll = bs.roll_scenario(41, grind=True, magic=False)
    meta = roll['meta']
    check('R10a grind defaults to the randomized preset',
          meta['grind'] is True and meta['grind_army'] == 'random', str(meta.get('grind_army')))
    slots = _slots(roll)
    types = [[stack['type'] for stack in slot['selectedArmy']] for slot in slots]
    check('R10b each randomized side has seven distinct creatures',
          all(len(set(side)) == 7 for side in types), str([len(set(side)) for side in types]))
    check('R10c the two randomized armies are not the same set',
          set(types[0]) != set(types[1]), str([sorted(set(side)) for side in types])[:160])
    check('R10d randomized primaries stay in the long-battle band',
          all(0 <= slot['primSkillLevel'][0] <= 2
              and 24 <= slot['primSkillLevel'][1] <= 30 for slot in slots),
          str([slot['primSkillLevel'] for slot in slots]))
    check('R10e both randomized heroes still carry Armorer',
          all(any(entry.get('skill') == 'core:armorer' for entry in slot['secSkillLevel'])
              for slot in slots),
          str([slot['secSkillLevel'] for slot in slots])[:160])
    again = bs.roll_scenario(41, grind=True, magic=False)
    check('R10f the randomized preset is deterministic per seed',
          json.dumps(again['scenario'], sort_keys=True)
          == json.dumps(roll['scenario'], sort_keys=True), 'random grind not reproducible')
    signatures = set()
    for seed in (41, 42, 43, 44, 45):
        sample = bs.roll_scenario(seed, grind=True, magic=False)
        signatures.add(tuple(sorted(stack['type'] for slot in _slots(sample)
                                    for stack in slot['selectedArmy'])))
    check('R10g different seeds produce different randomized armies', len(signatures) >= 4,
          f'{len(signatures)} distinct')

    # These seeds used to redraw the opposing army once without checking the new score.
    levels = {f"core:{c['key']}": c['level'] for c in bs.catalog()['creatures']}
    for seed in (1015, 1162, 2729, 3325, 4596):
        sample = bs.roll_scenario(seed, grind=True)
        armies = [slot['selectedArmy'] for slot in _slots(sample)]
        scores = [sum(levels[s['type']] ** 1.6 * s['amount'] for s in army) for army in armies]
        ratio = scores[0] / scores[1]
        check(f'R10h redraw keeps distinct balanced armies for seed {seed}',
              len({s['type'] for army in armies for s in army}) > 7
              and 0.7 <= ratio <= 1.45 and round(ratio, 3) == sample['meta']['balance_ratio'],
              str(ratio))


def test_magic_preset() -> None:
    default_roll = bs.roll_scenario(51)
    check('R11g magic heroes are the DEFAULT for every arena roll',
          default_roll['meta'].get('magic') is True
          and all(slot['spellBook'] is True for slot in _slots(default_roll)),
          str(default_roll['meta'].get('magic')))
    no_magic = bs.roll_scenario(51, magic=False)
    check('R11h magic can be disabled explicitly (legacy preset)',
          no_magic['meta'].get('magic') is False, str(no_magic['meta'].get('magic')))
    roll = bs.roll_scenario(51)
    meta = roll['meta']
    slots = _slots(roll)
    check('R11a magic marks the meta and gives both heroes a spellbook',
          meta.get('magic') is True and all(slot['spellBook'] is True for slot in slots),
          str([slot['spellBook'] for slot in slots]))
    check('R11b magic heroes know at least 8 combat spells',
          all(len(slot['spells']) >= 8 for slot in slots),
          str([len(slot['spells']) for slot in slots]))
    skill_keys = [[entry.get('skill', '').split(':', 1)[-1] for entry in slot['secSkillLevel']]
                  for slot in slots]
    check('R11c magic heroes carry expert Wisdom/Intelligence/Sorcery',
          all({'wisdom', 'intelligence', 'sorcery'} <= set(keys) for keys in skill_keys),
          str(skill_keys))
    check('R11d magic primaries give 100+ mana and real spell power',
          all(slot['primSkillLevel'][3] >= 12 and slot['primSkillLevel'][2] >= 10
              for slot in slots),
          str([slot['primSkillLevel'] for slot in slots]))
    again = bs.roll_scenario(51, magic=True)
    check('R11e the magic preset is deterministic per seed',
          json.dumps(again['scenario'], sort_keys=True)
          == json.dumps(roll['scenario'], sort_keys=True), 'magic roll not reproducible')
    grind_magic = bs.roll_scenario(52, magic=True, grind=True)
    check('R11f magic can combine with grind (tanky armies + casters)',
          grind_magic['meta'].get('magic') is True
          and grind_magic['meta'].get('grind') is True
          and all(len(slot['selectedArmy']) == 7 for slot in _slots(grind_magic)),
          str([len(slot['selectedArmy']) for slot in _slots(grind_magic)]))

def test_verified_settlement() -> None:
    result = dict(valid=True, winner=0, my_side=1, outcome='defeat', we_won=False,
                  attacker_losses=3, defender_losses=6, ts=1000)
    ledger = dict(ts=1000, attacker=[dict(count=3, ai_value=70)],
                  defender=[dict(count=4, ai_value=21), dict(count=2, ai_value=23)])
    summary = bs.settlement_summary(result, ledger, since_ms=900, side=1)
    check('Defender totals reflect the controlled side and count times unit value',
          summary == dict(outcome='defeat', own_loss=6, own_loss_value=130,
                          enemy_loss=3, enemy_loss_value=210), str(summary))
    future = int(time.time() * 1000) + 60_000
    for label, changes, entries in [
            ('future result', {'ts': future}, dict(ledger, ts=future)),
            ('old result', {'ts': 899}, dict(ledger, ts=899)),
            ('wrong side', {'my_side': 0}, ledger),
            ('wrong winner', {'winner': 1}, ledger),
            ('missing rows', {}, dict(ledger, defender=[])),
            ('old ledger', {}, dict(ledger, ts=999)),
            ('negative loss', {}, dict(ledger, attacker=[dict(count=-1, ai_value=10)]))]:
        try:
            bs.settlement_summary(dict(result, **changes), entries, since_ms=900, side=1)
        except ValueError:
            check('Reject ' + label, True)
        else:
            check('Reject ' + label, False)


def test_unsafe_backpacks() -> None:
    scenario = bs.roll_scenario(2)['scenario']
    for slots in ({'a': 26}, {'a': 19, 'b': 19}, {'a': 19, 'b': 21}):
        scenario['slots'][0]['artifacts'] = slots
        try:
            bs.validate_scenario(scenario)
        except ValueError as exc:
            check(f'Unsafe backpack {slots} rejected before launch', 'artifacts' in str(exc))
        else:
            check(f'Unsafe backpack {slots} rejected before launch', False)
    scenario['slots'][0]['artifacts'] = {'a': 0, 'b': 20, 'c': 19}
    bs.validate_scenario(scenario)


def test_cast_receipt() -> None:
    actor = {'id': 0, 'side': 0}
    battle = {'active': True, 'my_side': 0, 'round': 1, 'active_stack': 0,
              'stacks': [actor], 'hero_mana': 40, 'cast_spells': 0}
    options = {'mine': True, 'active': 0, 'hero': {'can_cast': True},
               'spells': [{'id': 15, 'target_kind': 'unit', 'can_cast': True}],
               'targets': [{'id': 5, 'can_shoot': True}]}
    receipt = dict(valid=True, ts=1000, winner=0, my_side=0, outcome='victory',
                   we_won=True, attacker_losses=0, defender_losses=0)
    with tempfile.TemporaryDirectory() as tmp, patch.object(bs.time, 'sleep'):
        state = Path(tmp)
        (state / 'battle_actions.json').write_text(json.dumps(options))
        (state / 'battle_casualties.json').write_text('{"ts":1000,"attacker":[],"defender":[]}')
        for changed in (False, True):
            agent = Mock()
            agent.execute.return_value.status = 'COMPLETED'
            after = dict(battle, hero_mana=36) if changed else battle
            # The same actor may remain active throughout an attack animation.
            agent.state.side_effect = [{'battle': battle}, {'battle': after}, {'battle': after},
                                       {'battle_result': receipt}]
            result = {}
            bs._battle_loop(agent, state, 10, result, since_ms=900, seat=0)
            commands = [call.args[0].split()[0] for call in agent.execute.call_args_list]
            check(f'Spell submission once per round, observed mana change {changed}',
                  result['cast_submissions'] == 1 and result['casts'] == int(changed)
                  and commands == ['battle_actions', 'battle_cast_spell',
                                   'battle_actions', 'battle_attack'], str(commands))
        agent = Mock()
        agent.state.side_effect = [{'battle': battle}, {'battle_result': receipt}]
        agent.execute.side_effect = [Mock(status='COMPLETED'), Mock(status='REJECTED',
                                     line='seq=2 ERR not_my_turn')]
        options['hero']['can_cast'] = False
        (state / 'battle_actions.json').write_text(json.dumps(options))
        result = {}
        bs._battle_loop(agent, state, 10, result, since_ms=900, seat=0)
        check('Turn handover triggers observation without blind defense',
              result['end_reason'] == 'settled' and result['actions'] == 0
              and agent.execute.call_count == 2)


def test_auto_isolation() -> None:
    from auto_heros3.runtime.vcmi_agent import StaleStateError

    with tempfile.TemporaryDirectory() as tmp, \
            patch('auto_heros3.runtime.vcmi_agent.VcmiAgent') as cls, \
            patch.object(bs, '_crash_files', return_value={}), patch.object(bs.time, 'sleep'):
        agent = cls.return_value
        agent.start.return_value = True
        agent.wait_in_game.return_value = {'player': 1}
        agent.window_is_offscreen.return_value = True
        agent.stop.return_value = {'killed': True, 'leftover': []}
        agent.state.side_effect = StaleStateError('could not read state')
        agent.raw_state.return_value = {'in_game': False}
        incomplete = bs.auto_play(out_dir=tmp, side='defender', mirror=True)
        first = Path(incomplete['evidence'])
        check('A stale snapshot without a receipt fails even after launch',
              not incomplete['ok'] and 'StaleStateError' in incomplete.get('error', '')
              and agent.stop.call_count == 1)
        check('A generated seed can replay the exact isolated mirror scenario',
              bs.load_roll(first / 'scenario.json')['scenario']
              == bs.roll_scenario(incomplete['seed'], mirror=True)['scenario']
              and (first / 'state' / 'start_options.txt').read_text() == 'player=1\n')

        def final_snapshot():
            ts = int(time.time() * 1000)
            path = Path(cls.call_args.args[0]) / 'battle_casualties.json'
            path.write_text(json.dumps(dict(ts=ts, attacker=[], defender=[dict(count=5, ai_value=7)])))
            return {'in_game': False, 'battle_result': dict(valid=True, winner=0, my_side=1,
                    outcome='defeat', we_won=False, attacker_losses=0, defender_losses=5, ts=ts)}

        agent.state.side_effect = [{}, {'battle': {'active': True, 'my_side': -1}},
                                   StaleStateError('ended')]
        agent.raw_state.side_effect = final_snapshot
        finished = bs.auto_play(incomplete['seed'], out_dir=tmp, side='defender', mirror=True)
        check('Last stack disappears then a verified defeat is a finished smoke test',
              finished['ok'] and finished['own_loss_value'] == 35
              and finished['evidence'] != str(first) and agent.stop.call_count == 2)
        agent.start.side_effect = RuntimeError('client busy')
        busy = bs.auto_play(2, out_dir=tmp)
        check('Never stop a client we failed to start',
              not busy['ok'] and agent.stop.call_count == 2)
        edited = bs.load_roll(first / 'scenario.json')['scenario']
        edited['slots'][1]['selectedArmy'][0]['amount'] += 1
        (first / 'scenario.json').write_text(json.dumps(edited))
        check('Editing an archived army discards stale mirror labels',
              not bs.load_roll(first / 'scenario.json')['meta'].get('mirror'))


def test_duel_handoff() -> None:
    battle = dict(active=True, ready=True, round=1, my_side=1, activation=9, active_stack=7,
                  stacks=[dict(id=0, side=0, count=3), dict(id=7, side=1, count=6)])
    check('Duel reactivation changes the turn even for the same stack',
          duel.active_turn(dict(player=1, battle=battle)) == (1, 9, 7)
          and duel.active_turn(dict(player=1, battle=dict(battle, activation=10))) == (1, 10, 7))
    check('Duel rejects a player or stack belonging to the previous seat',
          duel.active_turn(dict(player=0, battle=battle)) is None
          and duel.active_turn(dict(player=1, battle=dict(battle, active_stack=0))) is None)
    check('Duel waits through animations, deployment and missing activations',
          all(duel.active_turn(dict(player=1, battle=dict(battle, **change))) is None
              for change in (dict(ready=False), dict(round=0), dict(activation=0))))
    options = dict(active=7, mine=True, targets=[dict(id=0, can_melee=True)],
                   hero=dict(mana=42), spells=[dict(id=15, target_kind='unit', can_cast=True)])
    with tempfile.TemporaryDirectory() as tmp:
        game = Path(tmp)
        for seat in duel.SEATS:
            (game / seat).mkdir()
        folder = game / 'blue'
        view = duel.player_view(battle, options)
        duel.publish(folder / 'turn.json', view)
        check('Duel only shows the acting seat its targets, hero and spells',
              duel.observation(game, 'blue', 0) == view and view['seat'] == 'blue'
              and view['targets'] == options['targets'] and view['spells'] == options['spells']
              and view['hero'] == options['hero']
              and duel.observation(game, 'red', 0) == {'waiting': True, 'seat': 'red'})
        request = folder / 'request.json'
        stale = duel.submit(game, 'blue', dict(turn=8, action='defend'))
        check('Duel stale submission never queues an order',
              stale.get('error') == 'stale turn' and not request.exists())
        pending = dict(turn=9, action='attack', target=0, token='original')
        duel.publish(request, pending)
        reply = duel.submit(game, 'blue', dict(turn=9, action='defend'))
        check('Duel keeps the pending order intact',
              reply.get('error') == 'order already pending' and duel.read(request) == pending)


def test_duel_commands() -> None:
    view = dict(turn=3, spells=[dict(id=15, target_kind='unit', can_cast=True),
                                dict(id=20, target_kind='hex', can_cast=True),
                                dict(id=26, target_kind='none', can_cast=True),
                                dict(id=18, target_kind='unit', can_cast=False)])

    def rejected(**order) -> bool:
        try:
            duel.make_command(dict({'turn': 3}, **order), view)
        except ValueError:
            return True
        return False

    check('Duel rejects late orders even when the stack remains active',
          rejected(turn=2, action='attack', target=0))
    check('Duel only accepts bounded numeric parameters and supported actions',
          rejected(action='battle_result_ok') and rejected(action='defend\nbattle_wait')
          and rejected(action='attack', target=True) and rejected(action='move', x=17, y=0))
    check('Duel casts follow the spellbook target kind',
          duel.make_command(dict(turn=3, action='cast', spell=15, target=0), view)
          == 'battle_cast_spell 15 unit 0'
          and duel.make_command(dict(turn=3, action='cast', spell=20, x=16, y=10), view)
          == 'battle_cast_spell 20 hex 16 10'
          and duel.make_command(dict(turn=3, action='cast', spell=26), view)
          == 'battle_cast_spell 26')
    check('Duel rejects unavailable spells and malformed targets',
          rejected(action='cast', spell=18, target=0) and rejected(action='cast', spell=99)
          and rejected(action='cast', spell=15, x=2, y=3)
          and rejected(action='cast', spell=20, x=2, y=11))


def test_duel_settlement() -> None:
    receipt = dict(valid=True, winner=0, my_side=1, outcome='defeat', we_won=False,
                   attacker_losses=3, defender_losses=6, ts=1000)
    ledger = dict(ts=1000, attacker=[dict(count=3, ai_value=70)],
                  defender=[dict(count=4, ai_value=21), dict(count=2, ai_value=23)])
    result = duel.project_result(receipt, ledger, since_ms=900)
    check('Duel winner is independent of which player acted last',
          result['blue']['outcome'] == 'defeat' and result['red']['outcome'] == 'victory'
          and result == duel.project_result(dict(receipt, my_side=0, outcome='victory',
                                                 we_won=True), ledger, since_ms=900))
    check('Duel exchanges both casualty counts and creature values between seats',
          result['red'] == dict(outcome='victory', own_loss=3, own_loss_value=210,
                                enemy_loss=6, enemy_loss_value=130)
          and result['blue'] == dict(outcome='defeat', own_loss=6, own_loss_value=130,
                                    enemy_loss=3, enemy_loss_value=210))


def main() -> int:
    test_catalog()
    test_default_roll()
    test_mirror_roll()
    test_artifact_slots()
    test_scale()
    test_grind()
    test_random_grind()
    test_magic_preset()
    test_validation()
    test_verified_settlement()
    test_unsafe_backpacks()
    test_cast_receipt()
    test_auto_isolation()
    test_duel_handoff()
    test_duel_commands()
    test_duel_settlement()
    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f'\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed')
    if failed:
        print('FAILED:', ', '.join(failed))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
