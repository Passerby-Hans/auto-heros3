# -*- coding: utf-8 -*-
"""Offline contract tests for the spell-learning actions added in 2026-11-14.

Covers:
  A  open_town / open_mage_guild / buy_spellbook specs + bridge lines
  B  UI window verifiers (fresh ui_tree; missing window -> rejected)
  C  buy_spellbook precondition (already book / not enough gold / no mage guild)
  D  buy_spellbook state verifier (book+spells+gold -> completed; paid but no book -> submitted;
     no effect -> rejected)
No game/client/bridge process is touched.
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
import test_action_contract as T  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, condition, detail: str = '') -> None:
    RESULTS.append((name, bool(condition), detail))
    print(('PASS ' if condition else 'FAIL ') + name + (f'  ({detail})' if detail else ''))


def write_ui_tree(root: Path, classes: list) -> None:
    path = root / 'state' / 'ui_tree.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    windows = [{'root': {'cls': cls, 'x': 0, 'y': 0, 'w': 800, 'h': 600, 'children': []}}
               for cls in classes]
    path.write_text(json.dumps({'windows': windows}), encoding='utf-8')


def town(built=None) -> dict:
    return {'index': 0, 'name': 'Home', 'built': list(built or [0, 7]),
            'garrison': [], 'dwellings': [], 'build_options': []}


def hero(book=False, spells=None) -> dict:
    h = T.make_hero(0, (4, 5), [])
    h.update({'spellbook': book, 'spells': list(spells or [])})
    return h


def state(gold=1000, h=None, town_built=None) -> dict:
    return T.state(gold=gold, heroes=[h or hero()], towns=[town(town_built)])


# ------------------------------------------------------------------ A: specs
def test_specs() -> None:
    check('SL-A1 open_town spec', M.ACTION_SPECS.get('open_town') == ('open_town', ('town',)))
    check('SL-A2 open_mage_guild spec',
          M.ACTION_SPECS.get('open_mage_guild') == ('open_mage_guild', ('town',)))
    check('SL-A3 buy_spellbook spec',
          M.ACTION_SPECS.get('buy_spellbook') == ('buy_spellbook', ('town', 'hero')))
    check('SL-A4 bridge lines',
          M._bridge_line('open_town', {'town': 2}) == 'open_town 2'
          and M._bridge_line('open_mage_guild', {'town': 3}) == 'open_mage_guild 3'
          and M._bridge_line('buy_spellbook', {'town': 0, 'hero': 1})
          == 'buy_spellbook 0 1')


def test_validation() -> None:
    with T.Env() as env:
        fake = env.agent(T.FakeAgent([state()]))
        res = M.game_act('buy_spellbook', {'town': 0})
        check('SL-B1 missing hero rejected before bridge',
              res.get('ok') is False and res.get('sent') is False
              and 'missing args' in str(res.get('error')), str(res.get('error')))
        check('SL-B2 nothing sent', fake.sent == [] and fake.state_calls == 0, str(fake.sent))


# ------------------------------------------------------------------ C: UI verifiers
def test_ui_windows() -> None:
    st = state()
    with T.Env() as env:
        fake = env.agent(T.FakeAgent(
            [st, st],
            results=[T.bridge_ok(1, 'open_town 0 name=Home'),
                     T.bridge_ok(2, 'ui_tree windows=2')],
            on_execute=lambda line: write_ui_tree(
                env.root, ['class AdventureMapInterface', 'class CCastleInterface'])
            if line == 'ui_tree' else None))
        res = M.game_act('open_town', {'town': 0})
        check('SL-C1 open_town verifies CCastleInterface -> completed',
              res.get('status') == 'completed' and 'CCastleInterface' in str(res.get('evidence')),
              str(res)[:240])
        check('SL-C2 open_town sends command + one ui_tree, leaves window open',
              fake.sent == ['open_town 0', 'ui_tree'], str(fake.sent))

    with T.Env() as env:
        env.agent(T.FakeAgent(
            [st, st],
            results=[T.bridge_ok(1, 'open_mage_guild 0 name=Home'),
                     T.bridge_ok(2, 'ui_tree windows=2')],
            on_execute=lambda line: write_ui_tree(
                env.root, ['class CCastleInterface', 'class CMageGuildScreen'])
            if line == 'ui_tree' else None))
        res = M.game_act('open_mage_guild', {'town': 0})
        check('SL-C3 open_mage_guild verifies CMageGuildScreen -> completed',
              res.get('status') == 'completed' and 'CMageGuildScreen' in str(res.get('evidence')),
              str(res)[:240])

    with T.Env() as env:
        env.agent(T.FakeAgent(
            [st, st],
            results=[T.bridge_ok(1, 'open_town 0 name=Home'),
                     T.bridge_ok(2, 'ui_tree windows=1')],
            on_execute=lambda line: write_ui_tree(env.root, ['class AdventureMapInterface'])
            if line == 'ui_tree' else None))
        res = M.game_act('open_town', {'town': 0})
        check('SL-C4 no town window -> rejected (not fabricated)',
              res.get('status') == 'rejected' and 'no CCastleInterface' in str(res.get('evidence')),
              str(res)[:240])


# ------------------------------------------------------------------ D: buy verifier/preconditions
def test_buy() -> None:
    before = state(gold=1000, h=hero(False, []), town_built=[0, 7])
    after = state(gold=500, h=hero(True, [{'id': 15, 'name': 'Magic Arrow'}]),
                  town_built=[0, 7])
    with T.Env() as env:
        fake = env.agent(T.FakeAgent([before, after],
                                     results=[T.bridge_ok(1, 'buy_spellbook town=0 hero=0')]))
        res = M.game_act('buy_spellbook', {'town': 0, 'hero': 0})
        check('SL-D1 buy_spellbook completed on book+spell+gold',
              res.get('status') == 'completed' and res.get('ok') is True
              and 'spellbook acquired' in str(res.get('evidence'))
              and 'gold 1000->500' in str(res.get('evidence')), str(res)[:300])
        check('SL-D2 sent exactly the bridge command', fake.sent == ['buy_spellbook 0 0'],
              str(fake.sent))

    with T.Env() as env:
        env.agent(T.FakeAgent([before, state(gold=500, h=hero(False, []))],
                              results=[T.bridge_ok(1, 'buy_spellbook town=0 hero=0')]))
        res = M.game_act('buy_spellbook', {'town': 0, 'hero': 0})
        check('SL-D3 paid but book not observable -> submitted (no retry)',
              res.get('status') == 'submitted' and 'not observable' in str(res.get('evidence')),
              str(res)[:260])

    with T.Env() as env:
        env.agent(T.FakeAgent([before, before],
                              results=[T.bridge_ok(1, 'buy_spellbook town=0 hero=0')]))
        res = M.game_act('buy_spellbook', {'town': 0, 'hero': 0})
        check('SL-D4 no book/no payment -> rejected',
              res.get('status') == 'rejected', str(res)[:260])

    # Preconditions: already has book / not enough gold / no mage guild.
    with T.Env() as env:
        fake = env.agent(T.FakeAgent([state(gold=1000, h=hero(True, []))]))
        res = M.game_act('buy_spellbook', {'town': 0, 'hero': 0})
        check('SL-D5 already has book rejected before send',
              res.get('status') == 'rejected' and fake.sent == [] and fake.state_calls >= 1,
              str(res.get('error')))

    with T.Env() as env:
        fake = env.agent(T.FakeAgent([state(gold=400, h=hero(False, []))]))
        res = M.game_act('buy_spellbook', {'town': 0, 'hero': 0})
        check('SL-D6 not enough gold rejected before send',
              res.get('status') == 'rejected' and fake.sent == []
              and 'not enough gold' in str(res.get('evidence')), str(res.get('evidence')))

    with T.Env() as env:
        fake = env.agent(T.FakeAgent([state(town_built=[7], h=hero(False, []))]))
        res = M.game_act('buy_spellbook', {'town': 0, 'hero': 0})
        check('SL-D7 no Mage Guild I rejected before send',
              res.get('status') == 'rejected' and fake.sent == []
              and 'Mage Guild' in str(res.get('evidence')), str(res.get('evidence')))

    with T.Env() as env:
        env.agent(T.FakeAgent([before],
                              results=[T.bridge_err(1, 'hero_not_visiting_town')]))
        res = M.game_act('buy_spellbook', {'town': 0, 'hero': 0})
        check('SL-D8 bridge ERR stays rejected',
              res.get('status') == 'rejected' and 'hero_not_visiting_town' in str(res.get('evidence')),
              str(res)[:260])


def main() -> int:
    test_specs()
    test_validation()
    test_ui_windows()
    test_buy()
    failed = [item for item in RESULTS if not item[1]]
    print(f'\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed')
    return 0 if not failed else 1


if __name__ == '__main__':
    raise SystemExit(main())
