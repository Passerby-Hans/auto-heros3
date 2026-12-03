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
* optional town siege,
* optional long-battle preset (``grind``: tanky units, defence 30, expert Armorer) and stack
  amount scaling (``scale``) to stretch one battle to several minutes for long-run/recording tests.

The rolled scenario is exactly the JSON the MCP tool expects::

    session_start(map_name='BattleOnly', battle_only=<scenario>)

Everything is read from ``vendor/vcmi-src/build/bin/config``; no game data is modified.

CLI: ``tools/battle_sim.py`` (roll / show / auto).  ``auto`` drives the same bridge the MCP uses
so a rolled battle can be exercised without an agent in the loop.
"""
from __future__ import annotations

import json
import random
import re
import shutil
import time
from functools import lru_cache
from pathlib import Path

from auto_heros3.paths import repo_root

ROOT = repo_root()
CONFIG_DIR = ROOT / 'vendor' / 'vcmi-src' / 'build' / 'bin' / 'config'
DEFAULT_STATE_DIR = ROOT / 'var' / 'agent_mcp_v2'
DEFAULT_OUT_DIR = ROOT / 'var' / 'runs' / 'arena'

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
            if isinstance(val, dict) and 'index' in val and ('town' in val or 'nativeTerrain' in val):
                towns.append(key)
    if not towns:
        towns = ['castle', 'tower', 'rampart', 'inferno', 'necropolis', 'dungeon',
                 'stronghold', 'fortress', 'conflux']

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


def _grind_side(rng: random.Random, pool: list[dict], scale: int) -> tuple[list[dict], float]:
    """Seven distinct tanky stacks with randomized counts (level-tier balanced score)."""
    picks = rng.sample(pool, 7)
    stacks = []
    score = 0.0
    for creature in picks:
        level = creature['level']
        count = rng.randint(1, MAX_COUNT_BY_LEVEL[level]) * max(1, int(scale))
        stacks.append({'type': f'core:{creature["key"]}', 'amount': count,
                       'level': level, 'faction': creature['faction']})
        score += (level ** 1.6) * count
    return stacks, score


def _grind_random_sides(rng: random.Random, pool: list[dict],
                        scale: int) -> tuple[list[dict], list[dict], float]:
    """Two *different* randomized tanky armies, re-rolled until the tier-score ratio is playable."""
    ours, our_score = _grind_side(rng, pool, scale)
    theirs, their_score = _grind_side(rng, pool, scale)
    for _ in range(200):
        ratio = our_score / max(their_score, 1e-9)
        if 0.7 <= ratio <= 1.45:
            break
        if ratio > 1.45:
            theirs, their_score = _grind_side(rng, pool, scale)
        else:
            ours, our_score = _grind_side(rng, pool, scale)
    if {stack['type'] for stack in ours} == {stack['type'] for stack in theirs}:
        theirs, their_score = _grind_side(rng, pool, scale)
    return ours, theirs, our_score / max(their_score, 1e-9)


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


def _balance(rng: random.Random, creatures: list[dict],
             scale: int = 1) -> tuple[list[dict], list[dict], float]:
    """Generate both armies and re-roll until their tier scores are within a playable band."""
    ours, our_score = _army(rng, creatures, scale)
    theirs, their_score = _army(rng, creatures, scale)
    for _ in range(200):
        ratio = our_score / max(their_score, 1e-9)
        if 0.7 <= ratio <= 1.45:
            break
        if ratio > 1.45:      # we are too strong -> strengthen the enemy
            theirs, their_score = _army(rng, creatures, scale)
        else:                 # we are too weak -> strengthen us
            ours, our_score = _army(rng, creatures, scale)
    return ours, theirs, our_score / max(their_score, 1e-9)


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
                  grind_army: str = 'random', magic: bool = True) -> dict:
    """Roll one battle scenario.  Returns ``{'scenario': <MCP JSON>, 'meta': {...}}``.

    ``scale`` multiplies both armies' stack amounts (bigger number battles, same tier balance).
    ``grind`` builds a deliberately long battle: tanky low-damage creatures, attack 0 / defence 30
    on both heroes, expert Armorer, no spells / war machines / artifacts, so one battle runs for
    tens of rounds instead of ~1-2 minutes.  ``scale`` also makes fixed healing effects negligible.
    ``magic`` (default ON - Heroes III is a magic game) overrides the hero build with casters:
    expert Wisdom/Intelligence/Sorcery, spellbook and 8 varied combat spells, so the LLM can cast
    once per round for many rounds.  It can be combined with ``grind`` (tanky armies + casters).
    """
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
        if len(keys) >= 7:
            pool = [by_key[key] for key in keys]
    terrain = rng.choice(cat['terrains'])
    hero_ours, hero_theirs = rng.sample(heroes, 2)
    if grind and grind_army == 'random':
        ours, theirs, ratio = _grind_random_sides(rng, pool, scale)
    elif named:
        mirrored = [_stack_for_key(key, scale) for key in named]
        if any(stack is None for stack in mirrored):
            # a config without the requested creature: fall back to the mixed pool
            ours, theirs, ratio = _balance(rng, pool, scale)
        else:
            ours = [dict(stack) for stack in mirrored]
            theirs = [dict(stack) for stack in mirrored]
            ratio = 1.0
    else:
        ours, theirs, ratio = _balance(rng, pool, scale)

    scenario: dict = {'selectedTerrain': f'core:{terrain}'}
    if siege:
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
    return {'scenario': scenario, 'meta': meta}

def format_summary(roll: dict) -> str:
    """Human-readable Chinese summary of a rolled battle."""
    meta = roll['meta']
    flags = []
    if meta.get('grind'):
        flags.append('长局 grind'
                     + (f"({meta['grind_army']})" if meta.get('grind_army') else ''))
    if meta.get('magic'):
        flags.append('魔法英雄')
    if int(meta.get('scale') or 1) > 1:
        flags.append(f"规模 x{meta['scale']}")
    extra = (' | ' + ' | '.join(flags)) if flags else ''
    lines = [f"seed={meta['seed']} | {meta['terrain']} | "
             f"{'攻城战（有城镇）' if meta['siege'] else '野外战（无城镇）'} | "
             f"实力比 ours/theirs≈{meta['balance_ratio']}{extra}"]
    for label, slot in zip(('我方 RED', '敌方 BLUE'), meta['slots']):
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


# --------------------------------------------------------------------------- auto player
def _crash_files() -> dict[str, float]:
    """Crash dumps/flags written by the VCMI crash handler, keyed by name -> mtime."""
    return {p.name: p.stat().st_mtime
            for p in (ROOT / 'vendor' / 'vcmi-src' / 'build' / 'bin').glob(
                'VCMI_client.exe_crashinfo*')}


def auto_play(seed: int, roll: dict | None = None, *, max_seconds: float = 300.0,
              state_dir: Path | str = DEFAULT_STATE_DIR,
              out_dir: Path | str = DEFAULT_OUT_DIR,
              display_index: int | None = None,
              scale: int = 1, grind: bool = False, grind_army: str = 'random',
              magic: bool = True) -> dict:
    """Launch one rolled battle through the bridge and play it with a simple policy.

    ``display_index`` selects the SDL display for the client window (the virtual display when it is
    available; use ``tools/display_probe.py`` to find its index).  ``None`` keeps the legacy
    off-screen placement.

    Returns a result dict (also written to ``<out_dir>/<stamp>-seed<seed>/summary.json`` together
    with the scenario, bridge results and client log).  Used to smoke-test random rolls; the agent
    plays through the MCP tools instead (``session_start(battle_only=<scenario>)``).
    """
    from auto_heros3.runtime.vcmi_agent import VcmiAgent

    if roll is None:
        roll = roll_scenario(seed, scale=scale, grind=grind, grind_army=grind_army,
                             magic=magic)
    scenario, meta = roll['scenario'], roll['meta']
    state_dir = Path(state_dir).resolve()
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / 'battle_only.json').write_text(
        json.dumps(scenario, ensure_ascii=False, indent=1), encoding='utf-8')

    stamp = time.strftime('%Y%m%d-%H%M%S')
    tag = f'{stamp}-seed{seed}'
    if grind:
        tag += f'-grind-{grind_army}'
    if magic:
        tag += '-magic'
    if int(scale or 1) > 1:
        tag += f'-x{scale}'
    ev = Path(out_dir).resolve() / tag
    ev.mkdir(parents=True, exist_ok=True)
    (ev / 'scenario.json').write_text(json.dumps(scenario, ensure_ascii=False, indent=1),
                                      encoding='utf-8')
    (ev / 'meta.json').write_text(json.dumps(meta, ensure_ascii=False, indent=1),
                                  encoding='utf-8')
    (ev / 'summary.txt').write_text(format_summary(roll) + '\n', encoding='utf-8')

    agent = VcmiAgent(str(state_dir), 'BattleOnly', log=False, battle_only=scenario,
                      display_index=display_index)
    crash_before = _crash_files()
    result = {'seed': seed, 'evidence': str(ev), 'started': time.strftime('%H:%M:%S')}
    try:
        t0 = time.time()
        result['start_ok'] = bool(agent.start())
        if not result['start_ok']:
            result['end_reason'] = 'start_failed'
            return result
        try:
            agent.wait_in_game(120)
        except Exception as exc:  # noqa: BLE001 - recorded, not fatal
            result['start_warning'] = type(exc).__name__
        result.update(_battle_loop(agent, state_dir, max_seconds))
        result['battle_seconds'] = round(time.time() - t0, 1)
        time.sleep(3.0)
        for name in ('results.log', 'start_config.json'):
            try:
                shutil.copy2(state_dir / name, ev / name)
            except OSError:
                pass
        try:
            shutil.copy2(ROOT / 'var' / 'logs' / 'vcmi' / 'VCMI_Client_log.txt',
                         ev / 'client-log.txt')
        except OSError:
            pass
        log = (ev / 'client-log.txt').read_text(encoding='utf-8', errors='replace')
        res = (ev / 'results.log').read_text(encoding='utf-8', errors='replace')
        result['log_player_ends_game'] = 'PlayerEndsGame' in log
        result['log_connection_closed'] = 'Closed connection' in log
        result['log_guard_no_interface'] = 'no client battle interface' in log
        result['log_crash_handler'] = 'Crashhandler' in log or 'Disaster happened' in log
        result['log_result_auto_ok'] = 'AUTO battle_result_ok' in res
        crash_after = _crash_files()
        result['new_crash_files'] = sorted(set(crash_after) - set(crash_before))
        result['crash_mtime_changed'] = sorted(
            name for name, mtime in crash_after.items()
            if name in crash_before and mtime != crash_before[name])
    finally:
        stop = agent.stop()
        result['stop'] = {'killed': stop.get('killed'), 'leftover': stop.get('leftover')}
        (ev / 'summary.json').write_text(json.dumps(result, ensure_ascii=False, indent=1),
                                         encoding='utf-8')
    return result


def _battle_loop(agent, state_dir: Path, max_seconds: float) -> dict:
    result = {'actions': 0, 'casts': 0, 'end_reason': 'timeout', 'last_battle': None,
              'last_totals': None}
    t0 = time.time()
    while time.time() - t0 < max_seconds:
        try:
            st = agent.state(5)
        except Exception as exc:  # noqa: BLE001 - the session is gone once the battle ended
            result['end_reason'] = f'state_error:{type(exc).__name__}'
            return result
        battle = st.get('battle')
        if not battle:
            deadline = time.time() + 15
            while time.time() < deadline:
                try:
                    st2 = agent.state(5)
                except Exception:  # noqa: BLE001
                    result['end_reason'] = 'battle_ended'
                    return result
                if st2.get('in_game') is False:
                    result['end_reason'] = 'battle_ended'
                    return result
                time.sleep(0.8)
            result['end_reason'] = 'no_battle'
            return result
        stacks = battle.get('stacks') or []
        my_side = battle.get('my_side', 0)
        actor = next((s for s in stacks if s.get('id') == battle.get('active_stack')), None)
        result['last_battle'] = {k: battle.get(k) for k in ('round', 'active_stack')}
        result['last_totals'] = {
            'ours': sum(s['count'] for s in stacks if s.get('side') == my_side),
            'theirs': sum(s['count'] for s in stacks if s.get('side') != my_side),
        }
        if battle.get('round') == 0 or (actor and actor.get('side') != my_side):
            time.sleep(0.6)
            continue
        rr = agent.execute('battle_actions', verify=None, result_timeout=15)
        if rr.status != 'COMPLETED':
            time.sleep(0.6)
            continue
        try:
            ba = json.loads((state_dir / 'battle_actions.json').read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            time.sleep(0.6)
            continue
        targets = ba.get('targets') or []
        my_stack = next((s.get('id') for s in stacks if s.get('side') == my_side), None)
        hero = ba.get('hero') or {}
        if hero.get('can_cast') and targets and _try_cast(agent, ba, targets, my_stack, result):
            continue
        acted = False
        for target in targets:
            if target.get('can_melee') or target.get('walk') or target.get('can_shoot'):
                agent.execute(f"battle_attack {target['id']} auto", verify=None,
                              result_timeout=15)
                result['actions'] += 1
                acted = True
                break
        if not acted and targets:
            enemy_hex = targets[0].get('hex')
            best, best_dist = None, None
            for hx, hy in ba.get('move_hexes') or []:
                dist = (hx - enemy_hex[0]) ** 2 + (hy - enemy_hex[1]) ** 2
                if best_dist is None or dist < best_dist:
                    best_dist, best = dist, (hx, hy)
            if best:
                agent.execute(f'battle_move {best[0]} {best[1]}', verify=None, result_timeout=15)
                result['actions'] += 1
                acted = True
        if not acted:
            agent.execute('battle_wait', verify=None, result_timeout=15)
            result['actions'] += 1
        time.sleep(0.5)
    result['end_reason'] = 'time_limit'
    return result


def _try_cast(agent, battle_actions: dict, targets: list[dict], my_stack, result: dict) -> bool:
    """Cast one affordable spell when the RNG-ish policy decides to; returns True when cast."""
    import random as _random
    spells = [s for s in battle_actions.get('spells') or [] if s.get('can_cast')]
    if not spells:
        return False
    spell = spells[0]
    info = spell_by_index(int(spell['id']))
    beneficial = bool(info and info['beneficial'])
    if beneficial:
        if my_stack is None:
            return False
        cmd = f'battle_cast_spell {spell["id"]} unit {my_stack}'
    elif spell.get('target_kind') == 'unit':
        cmd = f'battle_cast_spell {spell["id"]} unit {targets[0]["id"]}'
    elif spell.get('target_kind') == 'hex':
        hexpos = targets[0].get('hex')
        if not hexpos:
            return False
        cmd = f'battle_cast_spell {spell["id"]} hex {hexpos[0]} {hexpos[1]}'
    else:
        cmd = f'battle_cast_spell {spell["id"]}'
    rr = agent.execute(cmd, verify=None, result_timeout=15)
    if rr.status != 'COMPLETED':
        return False
    result['casts'] += 1
    result['actions'] += 1
    return True
