#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Random battle-only arena CLI.

Examples::

    python tools/battle_sim.py catalog
    python tools/battle_sim.py roll --seed 42
    python tools/battle_sim.py roll --seed 42 --siege --allow-tactics
    python tools/battle_sim.py auto --seed 42 --mirror --side defender

``roll`` prints a readable summary and writes the scenario JSON; the agent then plays it through
the MCP::

    session_start(map_name='BattleOnly', battle_only=<scenario JSON>)

Use ``player_color='blue'`` for the defending side. Requires the patched VCMI client.
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
import math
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
                            grind_army=args.grind_army, magic=args.magic, mirror=args.mirror)
    bs.validate_scenario(roll['scenario'])
    suffix = '-mirror' if args.mirror else ''
    out = args.out or (ROOT / 'var' / 'sim' / f'battle-{seed}{suffix}.json')
    roll['meta']['scenario_sha256'] = bs.scenario_digest(roll['scenario'])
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
    print(f'auto:     python tools/battle_sim.py auto --file "{out}"')
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    print(bs.format_summary(bs.load_roll(ROOT / args.file)))
    return 0


def cmd_auto(args: argparse.Namespace) -> int:
    if args.file and (args.mirror or args.scale != 1 or args.grind
                      or args.grind_army != 'random' or not args.magic):
        raise ValueError('--file replays the exact setup and cannot use generation options')
    roll = bs.load_roll(ROOT / args.file) if args.file else None
    result = bs.auto_play(args.seed, roll=roll, max_seconds=args.max_seconds,
                          display_index=args.display_index, scale=args.scale,
                          grind=args.grind, grind_army=args.grind_army, magic=args.magic,
                          side=args.side, mirror=args.mirror)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0 if result.get('ok') is True else 3


def cmd_duel(args: argparse.Namespace) -> int:
    from auto_heros3 import battle_duel as duel

    if not math.isfinite(args.max_seconds) or args.max_seconds <= 0:
        raise ValueError('--max-seconds must be positive and finite')
    if args.file:
        if args.stacks != 7 or args.mirror:
            raise ValueError('--file cannot be combined with --mirror or --stacks')
        roll = bs.load_roll(ROOT / args.file)
    else:
        seed = args.seed if args.seed is not None else random.SystemRandom().randrange(1, 1_000_000)
        roll = bs.roll_scenario(seed, mirror=args.mirror)
        if args.stacks < 7:
            for slot, meta in zip(roll['scenario']['slots'], roll['meta']['slots']):
                slot['selectedArmy'][args.stacks:] = [
                    {'type': '', 'amount': 1} for _ in range(7 - args.stacks)]
                meta['army'] = meta['army'][:args.stacks]
            roll['meta']['stacks'] = args.stacks
            roll['meta']['balance_ratio'] = 1.0 if args.mirror else None
    scenario = roll['scenario']
    bs.validate_scenario(scenario)
    if scenario.get('selectedTown') or any(
            skill.get('skill') == 'core:tactics' for slot in scenario['slots']
            for skill in slot.get('secSkillLevel', [])):
        raise ValueError('experimental duel supports field battles without tactics deployment')
    if args.game_dir:
        game = (ROOT / args.game_dir).resolve()
        game.mkdir(parents=True, exist_ok=False)
    else:
        bs.DEFAULT_OUT_DIR.mkdir(parents=True, exist_ok=True)
        game = Path(tempfile.mkdtemp(dir=bs.DEFAULT_OUT_DIR, prefix='duel-'))
    for seat in duel.SEATS:
        (game / seat).mkdir()
    duel.publish(game / 'scenario.json', scenario)
    duel.publish(game / 'meta.json', dict(roll['meta'], scenario_sha256=bs.scenario_digest(scenario)))
    print(f'EVIDENCE {game}', flush=True)

    def run():
        return duel.play_game(game, roll, args.max_seconds)

    if args.dsh:
        from dsh_battle_duel import run_players
        return run_players(game, run)
    for seat in duel.SEATS:
        print(f'python tools/battle_duel_player.py --game-dir "{game}" --seat {seat}', flush=True)
    return 0 if run()['ok'] else 3


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='VCMI battle-only random arena')
    sub = parser.add_subparsers(dest='cmd', required=True)

    sub.add_parser('catalog', help='print the detected content catalog')

    roll = sub.add_parser('roll', help='roll a random battle scenario')
    roll.add_argument('--seed', type=int, default=None)
    roll.add_argument('--allow-tactics', action='store_true',
                      help='allow the tactics secondary skill (needs MCP battle_start deployment)')
    roll.add_argument('--no-artifacts', action='store_true')
    field = roll.add_mutually_exclusive_group()
    field.add_argument('--siege', action='store_true', help='roll a town siege instead of a field battle')
    field.add_argument('--mirror', action='store_true',
                       help='copy the seeded attacker hero, spellbook, equipment and army to both sides')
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
    setup = auto.add_mutually_exclusive_group()
    setup.add_argument('--seed', type=int)
    setup.add_argument('--file', type=Path)
    auto.add_argument('--side', choices=bs.SIDES, default='attacker')
    auto.add_argument('--mirror', action='store_true', help='mirror both armies when rolling')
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
                      help='active SDL display index from tools/display_probe.py (omit for off-screen placement)')

    duel = sub.add_parser('duel', help='experimental two-player offline BattleOnly, no recording')
    setup = duel.add_mutually_exclusive_group()
    setup.add_argument('--seed', type=int)
    setup.add_argument('--file', type=Path)
    duel.add_argument('--mirror', action='store_true')
    duel.add_argument('--stacks', type=int, choices=range(1, 8), default=7)
    duel.add_argument('--game-dir', type=Path, help='new game directory, must not already exist')
    duel.add_argument('--max-seconds', type=float, default=1800)
    duel.add_argument('--dsh', action='store_true', help='launch two DSH headless players')

    args = parser.parse_args(argv)
    handler = {'catalog': cmd_catalog, 'roll': cmd_roll, 'show': cmd_show,
               'auto': cmd_auto, 'duel': cmd_duel}[args.cmd]
    try:
        if getattr(args, 'scale', 1) < 1:
            raise ValueError('--scale must be positive')
        return handler(args)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    raise SystemExit(main())
