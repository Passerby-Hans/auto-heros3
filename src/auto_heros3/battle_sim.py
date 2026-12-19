# -*- coding: utf-8 -*-
"""Random battle-only arena for VCMI.

The VCMI lobby "battle only" mode turns a ``BattleOnlyModeStartInfo`` JSON into a one-off map and
starts the single battle it describes (see ``doc/reports/BATTLE_ONLY_HARNESS_20261115.md``).  This
module rolls such a scenario from the installed game config:

* terrain (only terrains that have battlefield graphics),
* two heroes (any faction),
* 7 distinct creature stacks per side (level-weighted counts, roughly balanced by a tier score),
* primary skills, secondary skills (``tactics`` excluded by default: its deployment phase needs the
  MCP ``battle_start`` click, which the auto-player cannot deliver),
* combat spells + spellbook, war machines, optional artifacts (backpack slots only),
* optional town siege or a mirrored field battle with identical slots,
* optional long-battle preset (``grind``: tanky units, defence 30, expert Armorer) and stack
  amount scaling (``scale``) to stretch one battle to several minutes for long-run/recording tests.

The rolled scenario is exactly the JSON the MCP tool expects::

    session_start(map_name='BattleOnly', battle_only=<scenario>, player_color='red')

Everything is read from ``vendor/vcmi-src/build/bin/config``; no game data is modified.

CLI: ``tools/battle_sim.py`` (roll / show / auto).  ``auto`` drives the same bridge the MCP uses
so a rolled battle can be exercised without an agent in the loop.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import math
import random
import re
import shutil
import tempfile
import time
from functools import lru_cache
from pathlib import Path

from auto_heros3.paths import repo_root

ROOT = repo_root()
CONFIG_DIR = ROOT / 'vendor' / 'vcmi-src' / 'build' / 'bin' / 'config'
DEFAULT_OUT_DIR = ROOT / 'var' / 'runs' / 'arena'
SIDES = ('attacker', 'defender')

# Terrains that may host a land battle (water/rock battlefields are naval/rock specials).
LAND_TERRAINS = ('dirt', 'sand', 'grass', 'snow', 'swamp', 'rough', 'subterra', 'lava')
# Upper bound of units per stack by creature level (level 1 = huge stacks, level 7 = few).
MAX_COUNT_BY_LEVEL = {1: 30, 2: 24, 3: 18, 4: 14, 5: 10, 6: 8, 7: 6}
# Secondary skills whose deployment phase would need the MCP-only `battle_start` click.
DEPLOYMENT_SKILLS = frozenset({'tactics'})
BACKPACK_SLOTS = tuple(range(19, 43))   # ArtifactPosition::BACKPACK_START.. + 24 slots
ARTIFACT_SKIP_INDEX = 7                 # spellbook/scroll/grail/war machines (indices 0..6)

# Long ("grind") battle preset: tanky, low-damage creatures keep the HP/damage ratio high, and
# attack 0 / defence 30 (the engine caps defence damage reduction at ~70%) plus expert Armorer
# stretch one battle to tens of rounds instead of the usual 1-2 minutes.  Keys not present in the
# installed config are skipped; the pool falls back to the normal creature list if < 7 remain.
GRIND_CREATURES = ('zombie', 'walkingDead', 'mummyLord', 'stoneGolem', 'ironGolem',
                   'goldGolem', 'diamondGolem', 'dendroidGuard', 'dendroidSoldier',
                   'gorgon', 'hydra', 'chaosHydra')
GRIND_PRIM = [0, 30, 0, 0]      # attack / defence / spell power / knowledge
GRIND_SKILLS = [{'skill': 'core:armorer', 'masteryLevel': 'expert'}] + [{}] * 7
# Extra harmless secondary skills the randomized grind preset may pick (no tactics: deployment
# needs the MCP battle_start click).
GRIND_EXTRA_SKILLS = ('leadership', 'luck', 'resistance', 'firstAid')
# Named grind compositions (mirror armies).  'random' (default) draws 7 distinct tanky creatures
# per side with random counts / skills / primaries; 'mix' = seven distinct tanky creatures;
# 'tankmix' ≈ 4x diamond golem + 3x hydra; 'diamond' = seven diamond golem stacks (longest).
GRIND_ARMIES = {
    'random': None,
    'mix': None,
    'tankmix': ['diamondGolem'] * 4 + ['hydra'] * 3,
    'diamond': ['diamondGolem'] * 7,
}


def validate_scenario(scenario: dict | None) -> None:
    """Check the BattleOnly lobby structure without restricting mod-provided identifiers."""
    slots = scenario.get('slots') if isinstance(scenario, dict) else None
    if not isinstance(slots, list) or len(slots) != 2:
        raise ValueError('battle_only.slots must contain the attacker and defender')
    town = scenario.get('selectedTown')
    if town is not None and not isinstance(town, str):
        raise ValueError('selectedTown must be a town identifier')
    for index, slot in enumerate(slots):
        field = f'slots[{index}]'
        if not isinstance(slot, dict):
            raise ValueError(f'{field} must be an object')
        hero = slot.get('selectedHero')
        town_guard = index == 1 and town and town.strip() and hero in (None, '')
        if not town_guard and (not isinstance(hero, str) or not hero.strip()):
            raise ValueError(f'{field}.selectedHero must be a hero identifier')
        army = slot.get('selectedArmy')
        if not isinstance(army, list) or not 1 <= len(army) <= 7:
            raise ValueError(f'{field}.selectedArmy must contain 1 to 7 slots')
        occupied = False
        for position, stack in enumerate(army):
            path = f'{field}.selectedArmy[{position}]'
            if not isinstance(stack, dict):
                raise ValueError(f'{path} must be an object')
            unit, amount = stack.get('type'), stack.get('amount')
            # Native lobby exports can include unoccupied slots with a placeholder count.
            if unit in (None, '') and amount in (None, -1, 0, 1):
                continue
            if not isinstance(unit, str) or not unit.strip():
                raise ValueError(f'{path}.type must be a creature identifier')
            if type(amount) is not int or not 1 <= amount <= 2_147_483_647:
                raise ValueError(f'{path}.amount must be a positive integer in the engine range')
            occupied = True
        if not occupied:
            raise ValueError(f'{field}.selectedArmy needs at least one occupied stack')
        skills = slot.get('secSkillLevel', [])
        if (not isinstance(skills, list) or len(skills) > 8
                or any(not isinstance(entry, dict) for entry in skills)):
            raise ValueError(f'{field}.secSkillLevel must contain up to 8 skill objects')
        artifacts = slot.get('artifacts', {})
        if not isinstance(artifacts, dict) or any(
                type(pos) is not int or pos < 0 for pos in artifacts.values()):
            raise ValueError(f'{field}.artifacts must map artifact IDs to non-negative positions')
        if len(set(artifacts.values())) != len(artifacts):
            raise ValueError(f'{field}.artifacts contains duplicate positions')
        # VCMI inserts into a growing backpack. Skipped positions can crash putArtifact.
        first = BACKPACK_SLOTS[0]
        backpack = sorted(pos for pos in artifacts.values() if pos >= first)
        if backpack != list(range(first, first + len(backpack))):
            raise ValueError(f'{field}.artifacts backpack positions must be consecutive from {first}')


# --------------------------------------------------------------------------- config catalogs
def load_lenient_json(path: Path) -> dict:
    """Read VCMI's JSON dialect (whole-line ``//`` comments, ``/* */`` blocks, trailing commas)."""
    text = path.read_text(encoding='utf-8-sig')
    out: list[str] = []
    i = 0
    n = len(text)
    in_str = False
    esc = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == '\\':
                esc = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == '/' and i + 1 < n and text[i + 1] == '/':
            while i < n and text[i] != '\n':
                i += 1
            continue
        if ch == '/' and i + 1 < n and text[i + 1] == '*':
            i += 2
            while i + 1 < n and not (text[i] == '*' and text[i + 1] == '/'):
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    cleaned = re.sub(r',(\s*[}\]])', r'\1', ''.join(out))
    return json.loads(cleaned)


@lru_cache(maxsize=1)
def catalog() -> dict:
    """Monster/hero/skill/spell/artifact/terrain/town inventory of the installed VCMI."""
    creatures: dict[str, dict] = {}
    for path in sorted((CONFIG_DIR / 'creatures').glob('*.json')):
        data = load_lenient_json(path)
        for key, val in data.items():
            if not isinstance(val, dict) or 'index' not in val or 'level' not in val:
                continue
            level = int(val['level'])
            if 1 <= level <= 7:
                creatures[key] = {'key': key, 'faction': val.get('faction', path.stem),
                                  'level': level}

    heroes: dict[str, dict] = {}
    for path in sorted((CONFIG_DIR / 'heroes').glob('*.json')):
        data = load_lenient_json(path)
        for key, val in data.items():
            if isinstance(val, dict) and 'index' in val and 'class' in val:
                heroes[key] = {'key': key, 'faction': path.stem, 'class': val.get('class')}

    skills: list[str] = []
    data = load_lenient_json(CONFIG_DIR / 'skills.json')
    for key, val in data.items():
        if isinstance(val, dict) and 'index' in val and 'basic' in val:
            skills.append(key)

    spells: dict[int, dict] = {}
    for name in ('offensive', 'timed', 'other'):
        data = load_lenient_json(CONFIG_DIR / 'spells' / f'{name}.json')
        for key, val in data.items():
            if not isinstance(val, dict) or 'index' not in val:
                continue
            target = val.get('targetType')
            levels = val.get('levels') or {}
            has_battle = any(isinstance(lv, dict) and ('battleEffects' in lv or 'effects' in lv)
                             for lv in levels.values())
            if target not in ('CREATURE', 'LOCATION') or not has_battle:
                continue
            flags = val.get('flags') or {}
            spells[int(val['index'])] = {
                'key': key, 'index': int(val['index']), 'target': target,
                'damage': bool(flags.get('damage')),
                'beneficial': bool(flags.get('positive')) and not flags.get('damage'),
            }

    artifacts: list[dict] = []
    data = load_lenient_json(CONFIG_DIR / 'artifacts.json')
    for key, val in data.items():
        if not isinstance(val, dict) or 'index' not in val:
            continue
        if 'HERO' not in (val.get('type') or []) or 'warMachine' in val:
            continue
        if int(val['index']) < ARTIFACT_SKIP_INDEX:
            continue
        artifacts.append({'key': key, 'index': int(val['index'])})

    terrains = [key for key, val in load_lenient_json(CONFIG_DIR / 'terrains.json').items()
                if isinstance(val, dict) and val.get('battleFields') and key in LAND_TERRAINS]

    towns: list[str] = []
    for path in sorted((CONFIG_DIR / 'factions').glob('*.json')):
        data = load_lenient_json(path)
        for key, val in data.items():
            # The neutral faction has no town. The random placeholder has index -1.
            if (isinstance(val, dict) and isinstance(val.get('town'), dict)
                    and isinstance(val.get('index'), int) and val['index'] >= 0):
                towns.append(key)

    return {
        'creatures': list(creatures.values()),
        'heroes': list(heroes.values()),
        'skills': skills,
        'spells': list(spells.values()),
        'artifacts': artifacts,
        'terrains': terrains,
        'towns': towns,
    }


def spell_by_index(index: int) -> dict | None:
    for spell in catalog()['spells']:
        if spell['index'] == index:
            return spell
    return None


# --------------------------------------------------------------------------- randomizer
def _army(rng: random.Random, creatures: list[dict], scale: int = 1) -> tuple[list[dict], float]:
    picks = rng.sample(creatures, 7)
    scale = max(1, int(scale))
    stacks = []
    score = 0.0
    for creature in picks:
        level = creature['level']
        count = rng.randint(1, MAX_COUNT_BY_LEVEL[level]) * scale
        stacks.append({'type': f'core:{creature["key"]}', 'amount': count,
                       'level': level, 'faction': creature['faction']})
        score += (level ** 1.6) * count
    return stacks, score


def _stack_for_key(key: str, scale: int = 1) -> dict | None:
    by_key = {creature['key']: creature for creature in catalog()['creatures']}
    creature = by_key.get(key)
    if creature is None:
        return None
    level = creature['level']
    return {'type': f'core:{key}', 'amount': MAX_COUNT_BY_LEVEL[level] * max(1, int(scale)),
            'level': level, 'faction': creature['faction']}


def _grind_hero(rng: random.Random, extra_skills: list[str]) -> tuple[list[int], list[dict]]:
    """Randomized long-battle hero: defence 24-30, attack 0-2, armorer + 0-2 harmless skills."""
    prim = [rng.randint(0, 2), rng.randint(24, 30), rng.randint(0, 3), rng.randint(0, 3)]
    skills = [{'skill': 'core:armorer',
               'masteryLevel': rng.choice(['advanced', 'expert'])}]
    for key in rng.sample(extra_skills, min(len(extra_skills), rng.choice([0, 1, 1, 2]))):
        skills.append({'skill': f'core:{key}',
                       'masteryLevel': rng.choice(['basic', 'advanced', 'expert'])})
    skills = skills + [{}] * (8 - len(skills))
    rng.shuffle(skills)
    return prim, skills


MAGIC_SKILLS = ('wisdom', 'intelligence', 'sorcery')
MAGIC_EXTRA_SKILLS = ('armorer', 'leadership', 'luck', 'resistance')


def _magic_hero(rng: random.Random) -> tuple[list[int], list[dict]]:
    """Caster build: high spell power / knowledge, expert Wisdom + Intelligence + Sorcery."""
    prim = [rng.randint(0, 3), rng.randint(14, 24), rng.randint(10, 18), rng.randint(12, 20)]
    skills = [{'skill': f'core:{key}', 'masteryLevel': 'expert'} for key in MAGIC_SKILLS]
    extras = [key for key in MAGIC_EXTRA_SKILLS if key in set(catalog()['skills'])]
    for key in rng.sample(extras, min(len(extras), rng.choice([0, 1, 1, 2]))):
        skills.append({'skill': f'core:{key}',
                       'masteryLevel': rng.choice(['basic', 'advanced', 'expert'])})
    skills = skills + [{}] * (8 - len(skills))
    rng.shuffle(skills)
    return prim, skills


def _magic_spells(rng: random.Random, count: int = 8) -> list[str]:
    """A varied combat spellbook with guaranteed damage spells (ids as ``core:<key>``)."""
    pool = catalog()['spells']
    damage = [spell for spell in pool if spell.get('damage')]
    others = [spell for spell in pool if not spell.get('damage')]
    chosen = rng.sample(damage, min(len(damage), max(3, count // 2)))
    remaining = count - len(chosen)
    if remaining > 0:
        chosen += rng.sample(others, min(len(others), remaining))
    rng.shuffle(chosen)
    return [f'core:{spell["key"]}' for spell in chosen]


def _extra_grind_skills() -> list[str]:
    available = set(catalog()['skills'])
    return [key for key in GRIND_EXTRA_SKILLS if key in available]


def _army_json(stacks: list[dict]) -> list[dict]:
    return [{'type': s['type'], 'amount': s['amount']} for s in stacks]


def _balance(rng: random.Random, creatures: list[dict], scale: int = 1, *,
             distinct_armies: bool = False) -> tuple[list[dict], list[dict], float]:
    """Check the tier score and optional composition constraint after every draw."""
    ours, our_score = _army(rng, creatures, scale)
    theirs, their_score = _army(rng, creatures, scale)
    for _ in range(200):
        ratio = our_score / their_score
        if 0.7 <= ratio <= 1.45:
            if not distinct_armies or {s['type'] for s in ours} != {s['type'] for s in theirs}:
                return ours, theirs, ratio
        if ratio < 0.7:
            ours, our_score = _army(rng, creatures, scale)
        else:
            theirs, their_score = _army(rng, creatures, scale)
    raise ValueError('Unable to generate balanced armies after 200 attempts')


def _skills(rng: random.Random, allow_tactics: bool) -> list[dict]:
    pool = [s for s in catalog()['skills']
            if allow_tactics or s not in DEPLOYMENT_SKILLS]
    count = rng.choice([0, 0, 1, 1, 2, 2, 3, 4])
    entries = [{} for _ in range(8)]
    for i, key in enumerate(rng.sample(pool, count)):
        entries[i] = {'skill': f'core:{key}',
                      'masteryLevel': rng.choice(['basic', 'advanced', 'expert'])}
    return entries


def _spells(rng: random.Random) -> tuple[bool, list[str]]:
    pool = catalog()['spells']
    count = rng.choice([0, 1, 1, 2, 2, 3, 3, 4, 5])
    if count == 0:
        return rng.random() < 0.25, []
    chosen = rng.sample(pool, min(count, len(pool)))
    if not any(s['damage'] for s in chosen) and rng.random() < 0.7:
        damage_spells = [s for s in pool if s['damage']]
        chosen[rng.randrange(len(chosen))] = rng.choice(damage_spells)
    return True, [f'core:{s["key"]}' for s in chosen]


def _artifacts(rng: random.Random) -> dict:
    """Roll 0-3 backpack artifacts.

    The battle-only tab calls ``CArtifactSet::putArtifact(slot, ...)`` for every entry in its
    ``std::map<ArtifactPosition, ArtifactID>`` (ascending position order).  ``putArtifact`` inserts
    a backpack artifact at ``backpack.begin() + (slot - BACKPACK_START)``, so the slots must be
    *consecutive from 19*: arbitrary positions (e.g. 26/40/42) index past the end and crash the
    client while it builds the map (verified 2026-11-17: ACCESS_VIOLATION in
    CArtifactSet::putArtifact via BattleOnlyModeTab::startBattle).  Use 19, 20, 21, ...
    """
    if rng.random() < 0.35:
        return {}
    count = rng.choice([1, 1, 2, 2, 3])
    picks = rng.sample(catalog()['artifacts'], count)
    return {f'core:{a["key"]}': slot for a, slot in zip(picks, BACKPACK_SLOTS[:count])}


def _slot(rng: random.Random, hero: dict, stacks: list[dict], skills: list[dict],
          spellbook: bool, spells: list[str], war_machines: bool, artifacts: dict,
          prim: list[int] | None = None) -> dict:
    return {
        'selectedHero': f'core:{hero["key"]}',
        'selectedArmy': _army_json(stacks),
        'primSkillLevel': list(prim) if prim is not None else
                          [rng.randint(0, 4) for _ in range(4)],
        'secSkillLevel': skills,
        'spells': spells,
        'warMachines': war_machines,
        'spellBook': spellbook,
        'artifacts': artifacts,
    }


def roll_scenario(seed: int, *, allow_tactics: bool = False,
                  with_artifacts: bool = True, siege: bool = False,
                  scale: int = 1, grind: bool = False,
                  grind_army: str = 'random', magic: bool = True, mirror: bool = False) -> dict:
    """Roll one battle scenario.  Returns ``{'scenario': <MCP JSON>, 'meta': {...}}``.

    ``scale`` multiplies both armies' stack amounts (bigger number battles, same tier balance).
    ``grind`` builds a deliberately long battle: tanky low-damage creatures, attack 0 / defence 30
    on both heroes, expert Armorer, no spells / war machines / artifacts, so one battle runs for
    tens of rounds instead of ~1-2 minutes.  ``scale`` also makes fixed healing effects negligible.
    ``magic`` (default ON - Heroes III is a magic game) overrides the hero build with casters:
    expert Wisdom/Intelligence/Sorcery, spellbook and 8 varied combat spells, so the LLM can cast
    once per round for many rounds.  It can be combined with ``grind`` (tanky armies + casters).
    In a mirrored field battle, both players use the ordinary seed's attacker configuration.
    """
    if mirror and siege:
        raise ValueError('Mirror battles require an open field; a town gives the defender fortifications.')
    scale = max(1, int(scale))
    grind_army = str(grind_army or 'random')
    if grind_army not in GRIND_ARMIES:
        raise ValueError(f'unknown grind_army {grind_army!r}; choose from '
                         f'{sorted(GRIND_ARMIES)}')
    rng = random.Random(seed)
    cat = catalog()
    creatures, heroes = cat['creatures'], cat['heroes']
    named = GRIND_ARMIES[grind_army] if grind else None
    pool = creatures
    if grind:
        by_key = {creature['key']: creature for creature in creatures}
        keys = [key for key in GRIND_CREATURES if key in by_key]
        # Two different sets of seven creatures require a pool of at least eight.
        minimum = 8 if grind_army == 'random' else 7
        if len(keys) >= minimum:
            pool = [by_key[key] for key in keys]
    terrain = rng.choice(cat['terrains'])
    hero_ours, hero_theirs = rng.sample(heroes, 2)
    if named:
        mirrored = [_stack_for_key(key, scale) for key in named]
        if any(stack is None for stack in mirrored):
            # a config without the requested creature: fall back to the mixed pool
            ours, theirs, ratio = _balance(rng, pool, scale)
        else:
            ours = [dict(stack) for stack in mirrored]
            theirs = [dict(stack) for stack in mirrored]
            ratio = 1.0
    else:
        ours, theirs, ratio = _balance(rng, pool, scale, distinct_armies=grind and grind_army == 'random')

    scenario: dict = {'selectedTerrain': f'core:{terrain}'}
    if siege:
        if not cat['towns']:
            raise ValueError('Siege battles require an installed faction with a town')
        scenario['selectedTown'] = f'core:{rng.choice(cat["towns"])}'
    scenario['slots'] = []
    meta_slots = []
    for index, (hero, stacks) in enumerate(((hero_ours, ours), (hero_theirs, theirs))):
        if magic:
            prim, skills = _magic_hero(rng)
            spellbook = True
            spells = _magic_spells(rng, 8)
            war_machines = False
            artifacts = _artifacts(rng) if with_artifacts else {}
        elif grind:
            spellbook, spells = False, []
            if grind_army == 'random':
                prim, skills = _grind_hero(rng, _extra_grind_skills())
                war_machines = rng.random() < 0.25
                artifacts = _artifacts(rng) if with_artifacts else {}
            else:
                war_machines = False
                artifacts = {}
                skills = [dict(entry) for entry in GRIND_SKILLS]
                prim = list(GRIND_PRIM)
        else:
            spellbook, spells = _spells(rng)
            war_machines = rng.random() < 0.2
            artifacts = _artifacts(rng) if with_artifacts else {}
            skills = _skills(rng, allow_tactics)
            prim = None
        slot = _slot(rng, hero, stacks, skills, spellbook, spells, war_machines, artifacts,
                     prim=prim)
        if index == 1 and siege:
            # In the battle-only map a set selectedTown + hero slot 1 = town siege against hero 1.
            slot['artifacts'] = {}
        scenario['slots'].append(slot)
        meta_slots.append({
            'hero': f'core:{hero["key"]}',
            'faction': hero['faction'],
            'army': [f'{s["amount"]}x core:{s["type"].split(":", 1)[1]} (L{s["level"]}, {s["faction"]})'
                     for s in stacks],
            'prim': slot['primSkillLevel'],
            'skills': [f'{e["skill"].split(":", 1)[1]}:{e["masteryLevel"]}'
                       for e in slot['secSkillLevel'] if e],
            'spells': [s.split(':', 1)[1] for s in slot['spells']],
            'spellbook': slot['spellBook'],
            'warMachines': slot['warMachines'],
            'artifacts': {k.split(':', 1)[1]: v for k, v in slot['artifacts'].items()},
        })

    meta = {
        'seed': seed,
        'terrain': f'core:{terrain}',
        'siege': siege,
        'balance_ratio': round(ratio, 3),
        'allow_tactics': allow_tactics,
        'with_artifacts': with_artifacts,
        'scale': scale,
        'grind': grind,
        'grind_army': grind_army if grind else None,
        'magic': magic,
        'slots': meta_slots,
    }
    if mirror:
        scenario['slots'][1] = deepcopy(scenario['slots'][0])
        meta_slots[1] = deepcopy(meta_slots[0])
        meta.update(mirror=True, balance_ratio=1.0)
    return {'scenario': scenario, 'meta': meta}


def scenario_digest(scenario: dict) -> str:
    canonical = json.dumps(scenario, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(canonical.encode()).hexdigest()


def load_roll(path: Path) -> dict:
    """Treat the actual scenario as authoritative, including for archived runs."""
    scenario = json.loads(path.read_text(encoding='utf-8-sig'))
    validate_scenario(scenario)
    sidecar = path.with_suffix('.meta.json')
    if path.name == 'scenario.json' and not sidecar.exists():
        sidecar = path.with_name('meta.json')
    digest = scenario_digest(scenario)
    meta = {'source': str(path), 'scenario_sha256': digest}
    if sidecar.is_file():
        saved = json.loads(sidecar.read_text(encoding='utf-8-sig'))
        if isinstance(saved, dict):
            if saved.get('scenario_sha256') == digest:
                meta = saved
            elif 'scenario_sha256' not in saved and type(saved.get('seed')) is int:
                # Old sidecars lack a digest. Only reuse labels for a reproducible match.
                opts = {k: saved[k] for k in ('allow_tactics', 'with_artifacts', 'siege',
                        'scale', 'grind', 'grind_army', 'magic', 'mirror') if saved.get(k) is not None}
                generated = roll_scenario(saved['seed'], **opts)
                if generated['scenario'] == scenario:
                    meta = dict(generated['meta'], scenario_sha256=digest)
    return {'scenario': scenario, 'meta': meta}


def format_summary(roll: dict) -> str:
    """Human-readable Chinese summary of a rolled battle."""
    meta = roll['meta']
    if not meta.get('slots'):
        return json.dumps(roll['scenario'], ensure_ascii=False, indent=1)
    flags = []
    if meta.get('grind'):
        flags.append('长局 grind'
                     + (f"({meta['grind_army']})" if meta.get('grind_army') else ''))
    if meta.get('mirror'):
        flags.append('双方镜像')
    if meta.get('magic'):
        flags.append('魔法英雄')
    if int(meta.get('scale') or 1) > 1:
        flags.append(f"规模 x{meta['scale']}")
    extra = (' | ' + ' | '.join(flags)) if flags else ''
    lines = [f"seed={meta['seed']} | {meta['terrain']} | "
             f"{'攻城战（有城镇）' if meta['siege'] else '野外战（无城镇）'} | "
             f"实力比 攻/守≈{meta['balance_ratio']}{extra}"]
    for label, slot in zip(('进攻方 RED', '防守方 BLUE'), meta['slots']):
        lines.append(f"{label}: {slot['hero']}（{slot['faction']}）prim={slot['prim']}")
        lines.append(f"  部队: {', '.join(slot['army'])}")
        if slot['skills']:
            lines.append(f"  副技能: {', '.join(slot['skills'])}")
        if slot['spells']:
            lines.append(f"  法术: {', '.join(slot['spells'])}"
                         f"{'' if slot['spellbook'] else '（无魔法书）'}")
        if slot['warMachines']:
            lines.append('  战争机器: 有')
        if slot['artifacts']:
            lines.append('  神器: ' + ', '.join(f'{k}@{v}' for k, v in slot['artifacts'].items()))
    return '\n'.join(lines)


def settlement_summary(result: dict, ledger: dict, *, since_ms: int, side: int) -> dict:
    """Accept only one consistent engine result and its matching casualty ledger."""
    if not isinstance(result, dict) or result.get('valid') is not True:
        raise ValueError('missing battle result')
    ts = result.get('ts')
    if type(ts) is not int or ts <= 0 or ts < since_ms or ts > time.time() * 1000 + 50:
        raise ValueError('stale battle result')
    if (type(side) is not int or side not in (0, 1) or type(result.get('my_side')) is not int
            or result['my_side'] != side):
        raise ValueError('battle result belongs to the wrong side')
    winner = result.get('winner')
    if type(winner) is not int or winner not in (-1, 0, 1, 2):
        raise ValueError('invalid winner')
    outcome = ('draw' if winner in (-1, 2) else 'victory' if winner == side else 'defeat')
    if result.get('outcome') != outcome or result.get('we_won') is not (winner == side):
        raise ValueError('inconsistent battle outcome')
    if not isinstance(ledger, dict) or type(ledger.get('ts')) is not int or ledger['ts'] != ts:
        raise ValueError('missing or stale battle casualties')
    summary = {'outcome': outcome}
    for index, key in enumerate(SIDES):
        losses = ledger.get(key)
        if not isinstance(losses, list):
            raise ValueError(f'missing {key} casualties')
        count = value = 0
        for row in losses:
            if not isinstance(row, dict) or any(type(row.get(k)) is not int or row[k] < 0
                                                for k in ('count', 'ai_value')):
                raise ValueError(f'invalid {key} casualty row')
            count += row['count']
            value += row['count'] * row['ai_value']
        if type(result.get(key + '_losses')) is not int or count != result[key + '_losses']:
            raise ValueError(f'{key} loss count mismatch')
        label = 'own' if index == side else 'enemy'
        summary[label + '_loss'] = count
        summary[label + '_loss_value'] = value
    return summary


# --------------------------------------------------------------------------- auto player
def _crash_files() -> dict[str, float]:
    """Crash dumps/flags written by the VCMI crash handler, keyed by name -> mtime."""
    return {p.name: p.stat().st_mtime
            for p in (ROOT / 'vendor' / 'vcmi-src' / 'build' / 'bin').glob(
                'VCMI_client.exe_crashinfo*')}


def auto_play(seed: int | None = None, roll: dict | None = None, *, max_seconds: float = 300.0,
              state_dir: Path | str | None = None, out_dir: Path | str = DEFAULT_OUT_DIR,
              display_index: int | None = None, side: str = 'attacker', mirror: bool = False,
              scale: int = 1, grind: bool = False, grind_army: str = 'random',
              magic: bool = True) -> dict:
    """Run one isolated bridge smoke test. Only verified settlements are successful."""
    from auto_heros3.runtime.vcmi_agent import VcmiAgent

    seat = SIDES.index(side)
    if not math.isfinite(max_seconds) or max_seconds <= 0:
        raise ValueError('max_seconds must be positive and finite')
    if roll is None:
        if seed is None:
            seed = random.SystemRandom().randrange(1, 1_000_000)
        roll = roll_scenario(seed, scale=scale, grind=grind, grind_army=grind_army,
                             magic=magic, mirror=mirror)
    scenario = roll['scenario']
    validate_scenario(scenario)
    meta = dict(roll['meta'], scenario_sha256=scenario_digest(scenario))
    seed = meta.get('seed')
    if any(skill and skill.get('skill') == 'core:tactics' for skill in
           scenario['slots'][seat].get('secSkillLevel', [])):
        raise ValueError('tactics deployment requires MCP battle_start()')
    output = Path(out_dir).resolve()
    output.mkdir(parents=True, exist_ok=True)
    label = f'seed{seed}' if type(seed) is int else 'custom'
    tag = time.strftime('%Y%m%d-%H%M%S') + f'-{label}-{side}-'
    ev = Path(tempfile.mkdtemp(dir=output, prefix=tag))
    state = Path(state_dir).resolve() if state_dir is not None else ev / 'state'
    state.mkdir(parents=True, exist_ok=True)
    if (state / 'session.json').exists():
        raise ValueError(f'refusing to replace an existing session in {state}')
    for path, data in ((ev / 'scenario.json', scenario), (ev / 'meta.json', meta),
                       (state / 'battle_only.json', scenario)):
        path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
    (state / 'start_options.txt').write_text(f'player={seat}\n', encoding='utf-8')
    (ev / 'summary.txt').write_text(format_summary(roll) + '\n', encoding='utf-8')
    crash_before = _crash_files()
    result = {'ok': False, 'seed': seed, 'side': side, 'evidence': str(ev),
              'start_ok': False, 'started': time.strftime('%H:%M:%S'), 'end_reason': 'start_failed'}
    t0 = time.monotonic()
    since_ms = int(time.time() * 1000)
    try:
        agent = VcmiAgent(str(state), 'BattleOnly', log=False, battle_only=scenario,
                          display_index=display_index)
        result['start_ok'] = bool(agent.start())
        if result['start_ok']:
            st = agent.wait_in_game(120)
            result.update(player=st.get('player'), offscreen=agent.window_is_offscreen())
            if st.get('player') != seat:
                raise ValueError(f"expected player {seat}, got {st.get('player')}")
            _battle_loop(agent, state, max_seconds, result, since_ms=since_ms, seat=seat)
    except Exception as exc:
        result.update(end_reason='error', error=f'{type(exc).__name__}: {exc}')
    finally:
        result['battle_seconds'] = round(time.monotonic() - t0, 1)
        if result['start_ok']:
            try:
                result['stop'] = agent.stop()
            except Exception as exc:
                result['cleanup_error'] = str(exc)
        for name in ('results.log', 'battle_casualties.json', 'start_config.json'):
            if (state / name).is_file() and state != ev:
                shutil.copy2(state / name, ev / name)
        log = ROOT / 'var' / 'logs' / 'vcmi' / 'VCMI_Client_log.txt'
        if result['start_ok'] and log.is_file():
            shutil.copy2(log, ev / 'client-log.txt')
        crash_after = _crash_files()
        result['new_crash_files'] = sorted(name for name, mtime in crash_after.items()
                                           if crash_before.get(name) != mtime)
        stop = result.get('stop', {})
        result['ok'] = (result['end_reason'] == 'settled' and stop.get('killed') is True
                        and not stop.get('leftover') and not result['new_crash_files'])
        (ev / 'summary.json').write_text(json.dumps(result, ensure_ascii=False, indent=1),
                                         encoding='utf-8')
    return result


def _battle_loop(agent, state: Path, seconds: float, result: dict, *, since_ms: int, seat: int):
    from auto_heros3.runtime.vcmi_agent import StaleStateError

    result.update(actions=0, casts=0, cast_submissions=0, end_reason='time_limit')
    last_cast_round = None
    pending_cast = None
    pending_order = None
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            st = agent.state(min(2.0, deadline - time.monotonic()))
        except StaleStateError:
            # The bridge keeps the final receipt in state.json after in_game becomes false.
            st = agent.raw_state()
            if (not st or st.get('in_game') is not False or not st.get('battle_result')
                    or st.get('protocol', 2) != 2
                    or (st.get('session_id') and st['session_id'] != agent.session.session_id)):
                raise
        receipt = st.get('battle_result')
        if receipt:
            result['battle_result'] = receipt
            ledger = json.loads((state / 'battle_casualties.json').read_text(encoding='utf-8'))
            result.update(settlement_summary(receipt, ledger, since_ms=since_ms, side=seat))
            result['end_reason'] = 'settled'
            return
        battle = st.get('battle') or {}
        if pending_cast:
            if (battle.get('hero_mana', math.inf) < pending_cast.get('hero_mana', 0)
                    or battle.get('cast_spells', 0) > pending_cast.get('cast_spells', 0)):
                result['casts'] += 1
                pending_cast = None
            elif battle.get('round') != last_cast_round:
                pending_cast = None
        # The bridge infers the side from surviving stacks. With no own stacks
        # left it can briefly report -1 before the settlement is published.
        if not battle.get('active') or battle.get('my_side') in (None, -1):
            time.sleep(0.2)
            continue
        if battle.get('my_side') != seat:
            raise ValueError('unexpected battle side')
        active = battle.get('active_stack')
        stacks = battle.get('stacks') or []
        if pending_order is not None:
            # The bridge acknowledges before animation and handover. A morale bonus
            # can give the same unit another turn, but never replay an unchanged frame.
            previous, sent_at = pending_order
            if (previous['round'] == battle.get('round')
                    and previous['active_stack'] == active
                    and (time.monotonic() - sent_at < 2 or previous['stacks'] == stacks)):
                time.sleep(0.15)
                continue
            pending_order = None
        actor = next((s for s in stacks if s.get('id') == active), None)
        result['last_battle'] = {'round': battle.get('round'), 'active_stack': active}
        if not actor or actor.get('side') != seat or not battle.get('round'):
            time.sleep(0.25)
            continue
        query = agent.execute('battle_actions', verify=None, result_timeout=10)
        if query.status != 'COMPLETED':
            time.sleep(0.25)
            continue
        ba = json.loads((state / 'battle_actions.json').read_text(encoding='utf-8'))
        if not ba.get('mine') or ba.get('active') != active:
            time.sleep(0.2)
            continue
        targets = ba.get('targets') or []
        if (targets and (ba.get('hero') or {}).get('can_cast')
                and battle['round'] != last_cast_round):
            last_cast_round = battle['round']
            if _try_cast(agent, ba, targets, active, result):
                pending_cast = battle
                time.sleep(0.4)
                continue
        cmd = _stack_order(ba, targets)
        action = agent.execute(cmd, verify=None, result_timeout=15)
        if action.status == 'REJECTED':
            if any(reason in action.line for reason in
                   ('not_my_turn', 'no_active_stack', 'no_battle')):
                time.sleep(0.25)
                continue
            if cmd != 'battle_defend':
                # Never apply a fallback order to a new actor.
                fresh = agent.raw_state() or {}
                if fresh.get('battle') != battle:
                    continue
                cmd = 'battle_defend'
                action = agent.execute(cmd, verify=None, result_timeout=15)
        if action.status != 'COMPLETED':
            raise RuntimeError(f'{cmd}: {action.status} {action.line}')
        pending_order = (battle, time.monotonic())
        result['actions'] += 1
        time.sleep(0.5)


def _stack_order(ba: dict, targets: list[dict]) -> str:
    for target in targets:
        if target.get('can_melee') or target.get('walk') or target.get('can_shoot'):
            return f"battle_attack {target['id']} auto"
    moves = ba.get('move_hexes') or []
    if targets and moves and targets[0].get('hex'):
        x, y = targets[0]['hex']
        best = min(moves, key=lambda pos: (pos[0] - x) ** 2 + (pos[1] - y) ** 2)
        if best != (ba.get('actor') or {}).get('hex'):
            return f'battle_move {best[0]} {best[1]}'
    return 'battle_defend'


def _try_cast(agent, battle_actions: dict, targets: list[dict], my_stack, result: dict) -> bool:
    """Attempt one affordable spell without retrying ambiguous submissions."""
    spells = [s for s in battle_actions.get('spells') or [] if s.get('can_cast')]
    if not spells:
        return False
    spell = spells[0]
    info = spell_by_index(int(spell['id']))
    beneficial = bool(info and info['beneficial'])
    if spell.get('target_kind') == 'unit':
        target = my_stack if beneficial else targets[0]['id']
        cmd = f'battle_cast_spell {spell["id"]} unit {target}'
    elif spell.get('target_kind') == 'hex':
        hexpos = targets[0].get('hex')
        if not hexpos:
            return False
        cmd = f'battle_cast_spell {spell["id"]} hex {hexpos[0]} {hexpos[1]}'
    else:
        cmd = f'battle_cast_spell {spell["id"]}'
    rr = agent.execute(cmd, verify=None, result_timeout=15)
    if rr.status == 'UNKNOWN':
        raise RuntimeError(f'{cmd}: unknown submission status')
    if rr.status != 'COMPLETED':
        return False
    result['cast_submissions'] += 1
    result['actions'] += 1
    return True
