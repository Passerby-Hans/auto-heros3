#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Random battle-only arena CLI.

Examples::

    python tools/battle_sim.py catalog
    python tools/battle_sim.py roll --seed 42
    python tools/battle_sim.py roll --seed 42 --siege --allow-tactics
    python tools/battle_sim.py auto --seed 42          # bridge-driven smoke test

``roll`` prints a readable summary and writes the scenario JSON; the agent then plays it through
the MCP::

    session_start(map_name='BattleOnly', battle_only=<scenario JSON>)

Requires the patched client + battle-only tactical switch (see
``doc/reports/BATTLE_ONLY_HARNESS_20261115.md``).
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from auto_heros3 import battle_sim as bs  # noqa: E402


def cmd_catalog(_: argparse.Namespace) -> int:
    cat = bs.catalog()
    print(f"creatures={len(cat['creatures'])} heroes={len(cat['heroes'])} "
          f"skills={len(cat['skills'])} combat_spells={len(cat['spells'])} "
          f"artifacts={len(cat['artifacts'])} towns={len(cat['towns'])}")
    print('terrains:', ', '.join(cat['terrains']))
    by_level: dict[int, int] = {}
    for c in cat['creatures']:
        by_level[c['level']] = by_level.get(c['level'], 0) + 1
    print('creatures by level:', dict(sorted(by_level.items())))
    print('spell sample:', ', '.join(s['key'] for s in cat['spells'][:12]))
    return 0


def cmd_roll(args: argparse.Namespace) -> int:
    seed = args.seed if args.seed is not None else random.SystemRandom().randrange(1, 1_000_000)
    roll = bs.roll_scenario(seed, allow_tactics=args.allow_tactics,
                            with_artifacts=not args.no_artifacts, siege=args.siege,
                            scale=args.scale, grind=args.grind,
                            grind_army=args.grind_army, magic=args.magic)
    out = args.out or (ROOT / 'var' / 'sim' / f'battle-{seed}.json')
    out = Path(out)
    if not out.is_absolute():
        out = ROOT / out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(roll['scenario'], ensure_ascii=False, indent=1), encoding='utf-8')
    meta_path = out.with_suffix('.meta.json')
    meta_path.write_text(json.dumps(roll['meta'], ensure_ascii=False, indent=1), encoding='utf-8')
    summary = bs.format_summary(roll)
    (out.with_suffix('.summary.txt')).write_text(summary + '\n', encoding='utf-8')
    print(summary)
    print(f'\nscenario: {out}\nmeta:     {meta_path}')
    print('MCP:      session_start(map_name="BattleOnly", battle_only=<scenario JSON>)')
    print('VDD:      python tools/display_probe.py  # find the virtual display SDL index, then')
    print('          pass display_index=<idx> to session_start / auto (None = legacy off-screen)')
    print(f'auto:     python tools/battle_sim.py auto --seed {seed} --display-index 2')
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    path = Path(args.file)
    if not path.is_absolute():
        path = ROOT / path
    scenario = json.loads(path.read_text(encoding='utf-8'))
    meta_path = path.with_suffix('.meta.json')
    if meta_path.is_file():
        meta = json.loads(meta_path.read_text(encoding='utf-8'))
        print(bs.format_summary({'scenario': scenario, 'meta': meta}))
    else:
        print(json.dumps(scenario, ensure_ascii=False, indent=1))
    return 0


def cmd_auto(args: argparse.Namespace) -> int:
    roll = None
    if args.file:
        path = Path(args.file)
        if not path.is_absolute():
            path = ROOT / path
        scenario = json.loads(path.read_text(encoding='utf-8'))
        meta_path = path.with_suffix('.meta.json')
        meta = json.loads(meta_path.read_text(encoding='utf-8')) if meta_path.is_file() else {
            'seed': args.seed or 0, 'terrain': scenario.get('selectedTerrain'),
            'siege': bool(scenario.get('selectedTown')), 'balance_ratio': None,
            'allow_tactics': False, 'with_artifacts': True, 'slots': [],
        }
        if args.seed is None:
            args.seed = int(meta.get('seed') or 0)
        roll = {'scenario': scenario, 'meta': meta}
    result = bs.auto_play(args.seed, roll=roll, max_seconds=args.max_seconds,
                          display_index=args.display_index, scale=args.scale,
                          grind=args.grind, grind_army=args.grind_army, magic=args.magic)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    ended = (result.get('log_player_ends_game') or result.get('end_reason') == 'battle_ended'
             or str(result.get('end_reason', '')).startswith('state_error:StaleStateError'))
    ok = ended and not result.get('log_crash_handler') and not result.get('new_crash_files')
    return 0 if ok else 3


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='VCMI battle-only random arena')
    sub = parser.add_subparsers(dest='cmd', required=True)

    sub.add_parser('catalog', help='print the detected content catalog')

    roll = sub.add_parser('roll', help='roll a random battle scenario')
    roll.add_argument('--seed', type=int, default=None)
    roll.add_argument('--allow-tactics', action='store_true',
                      help='allow the tactics secondary skill (needs MCP battle_start deployment)')
    roll.add_argument('--no-artifacts', action='store_true')
    roll.add_argument('--siege', action='store_true', help='roll a town siege instead of a field battle')
    roll.add_argument('--scale', type=int, default=1,
                      help='multiply both armies (bigger number battles, same balance)')
    roll.add_argument('--grind', action='store_true',
                      help='long battle preset: tanky units, attack 0 / defence 30, expert Armorer')
    roll.add_argument('--grind-army', choices=sorted(bs.GRIND_ARMIES), default='random',
                      help='grind composition: random (default), mix, tankmix, diamond (longest)')
    roll.add_argument('--no-magic', dest='magic', action='store_false', default=True,
                      help='disable the default caster heroes (older non-magic preset)')
    roll.add_argument('--magic', dest='magic', action='store_true',
                      help='deprecated: caster heroes are the default now')
    roll.add_argument('--out', type=Path, default=None)

    show = sub.add_parser('show', help='print a rolled scenario')
    show.add_argument('file', type=Path)

    auto = sub.add_parser('auto', help='launch the battle and auto-play it via the bridge')
    auto.add_argument('--seed', type=int, default=None)
    auto.add_argument('--file', type=Path, default=None)
    auto.add_argument('--max-seconds', type=float, default=300.0)
    auto.add_argument('--scale', type=int, default=1,
                      help='multiply both armies when rolling from --seed')
    auto.add_argument('--grind', action='store_true',
                      help='long battle preset when rolling from --seed')
    auto.add_argument('--grind-army', choices=sorted(bs.GRIND_ARMIES), default='random',
                      help='grind composition when rolling from --seed')
    auto.add_argument('--no-magic', dest='magic', action='store_false', default=True,
                      help='disable the default caster heroes when rolling from --seed')
    auto.add_argument('--magic', dest='magic', action='store_true',
                      help='deprecated: caster heroes are the default now')
    auto.add_argument('--display-index', type=int, default=None,
                      help='SDL display index for the game window (virtual display; '
                           'see tools/display_probe.py); omit for legacy off-screen')

    args = parser.parse_args(argv)
    handler = {'catalog': cmd_catalog, 'roll': cmd_roll, 'show': cmd_show, 'auto': cmd_auto}[args.cmd]
    return handler(args)


if __name__ == '__main__':
    raise SystemExit(main())
