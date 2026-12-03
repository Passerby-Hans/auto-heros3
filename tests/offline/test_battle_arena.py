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

Run: python -X utf8 tools/run_offline_suite.py --suite test_battle_arena.py
Exit code 0 only when every check passes.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
sys.path.insert(0, str(ROOT))

from auto_heros3 import battle_sim as bs  # noqa: E402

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
    check('R8b siege selects a core town and drops the enemy artifacts',
          str(siege['scenario'].get('selectedTown', '')).startswith('core:')
          and siege['scenario']['slots'][1]['artifacts'] == {},
          str(siege['scenario'].get('selectedTown')))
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

def main() -> int:
    test_catalog()
    test_default_roll()
    test_artifact_slots()
    test_scale()
    test_grind()
    test_random_grind()
    test_magic_preset()
    test_validation()
    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f'\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed')
    if failed:
        print('FAILED:', ', '.join(failed))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
