# -*- coding: utf-8 -*-
"""Live check for battle_round auto-fallback + multi-round play (fresh MCP server over stdio).

Spawns an isolated MCP server (temporary state/saves dirs), starts a rolled battle-only game on
the virtual display, then leads the battle only through ``battle_round(..., rounds=N)`` calls and
records how many MCP calls were needed.

With ``--record`` it also starts the overlay recorder before the first battle action and stops it
after the battle ends, then validates the produced mp4 (size / duration / full decode) and the
recorder manifest — that is the "battle-only + VDD + recording_start/stop" integration smoke.

Usage::

    python tools/battle_round_livecheck.py --seed 2 --rounds 3 --display-index 2
    python tools/battle_round_livecheck.py --seed 5 --rounds 3 --display-index 2 --record
"""
from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from auto_heros3 import battle_sim as bs  # noqa: E402


def _payload(result) -> dict:
    """Normalise one MCP CallToolResult into the tool's dict payload."""
    structured = getattr(result, 'structuredContent', None)
    if isinstance(structured, dict):
        if set(structured) == {'result'} and isinstance(structured['result'], dict):
            return structured['result']
        return structured
    for item in getattr(result, 'content', []) or []:
        text = getattr(item, 'text', None)
        if not text:
            continue
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            continue
        return data if isinstance(data, dict) else {'result': data}
    return {}


def _enemy_ids(payload: dict) -> list[int]:
    battle = payload.get('battle') or {}
    return [int(e['id']) for e in battle.get('enemies') or [] if isinstance(e, dict)]


def _mp4_files(root: Path) -> list[Path]:
    if not root.exists():
        return []
    return sorted(path for path in root.rglob('*.mp4') if path.is_file())


def _ffprobe(path: Path) -> dict:
    try:
        out = subprocess.run(
            ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
             '-show_entries', 'stream=codec_name,width,height,nb_frames,duration:format=duration',
             '-of', 'json', str(path)],
            capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:  # noqa: BLE001
        return {'error': f'{type(exc).__name__}: {exc}'}
    if out.returncode != 0:
        return {'error': (out.stderr or '').strip()[:300]}
    try:
        data = json.loads(out.stdout or '{}')
    except json.JSONDecodeError:
        return {'error': 'ffprobe output is not JSON'}
    stream = (data.get('streams') or [{}])[0]
    return {'codec': stream.get('codec_name'), 'width': stream.get('width'),
            'height': stream.get('height'), 'frames': stream.get('nb_frames'),
            'duration': stream.get('duration') or (data.get('format') or {}).get('duration')}


def _decode_errors(path: Path) -> dict:
    """Full decode with ffmpeg; returns the error-line count and a short tail."""
    try:
        out = subprocess.run(
            ['ffmpeg', '-v', 'error', '-i', str(path), '-f', 'null', '-'],
            capture_output=True, text=True, timeout=900)
    except (OSError, subprocess.SubprocessError) as exc:  # noqa: BLE001
        return {'error': f'{type(exc).__name__}: {exc}'}
    errors = [line for line in (out.stderr or '').splitlines() if line.strip()]
    return {'exit': out.returncode, 'error_lines': len(errors),
            'error_sample': errors[:5]}


def _validate_recording(ev: Path) -> dict:
    files = _mp4_files(ev)
    validation: dict = {'files': []}
    for path in files:
        entry = {'path': str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path),
                 'bytes': path.stat().st_size}
        entry.update(_ffprobe(path))
        entry['decode'] = _decode_errors(path)
        validation['files'].append(entry)
    validation['file_count'] = len(files)
    validation['ok'] = bool(files) and all(
        entry.get('bytes', 0) > 0 and entry.get('decode', {}).get('error_lines', 1) == 0
        for entry in validation['files'])
    return validation


def _manifest_files(root: Path) -> list[str]:
    if not root.exists():
        return []
    return sorted(str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)
                  for path in root.rglob('*.json') if path.is_file())


async def run(seed: int, rounds: int, max_calls: int, display_index: int,
              record: bool, grind: bool, grind_army: str, scale: int,
              max_seconds: float, scenario_path: str | None = None) -> dict:
    from mcp import StdioServerParameters
    from mcp.client.session import ClientSession
    from mcp.client.stdio import stdio_client

    stamp = time.strftime('%Y%m%d-%H%M%S')
    tag = f'battle-round-livecheck-{stamp}-seed{seed}'
    if grind:
        tag += f'-grind-{grind_army}'
    if record:
        tag += '-rec'
    ev = ROOT / 'var' / 'runs' / tag
    ev.mkdir(parents=True, exist_ok=True)
    roll = bs.roll_scenario(seed, grind=grind, grind_army=grind_army, scale=scale)
    scenario = roll['scenario']
    if scenario_path:
        scenario = json.loads(pathlib.Path(scenario_path).read_text(encoding='utf-8'))
        roll = {'scenario': scenario, 'meta': {'source': scenario_path}}
    (ev / 'scenario.json').write_text(json.dumps(scenario, ensure_ascii=False, indent=1),
                                      encoding='utf-8')
    (ev / 'meta.json').write_text(json.dumps(roll['meta'], ensure_ascii=False, indent=1),
                                  encoding='utf-8')
    try:
        (ev / 'summary.txt').write_text(bs.format_summary(roll) + '\n', encoding='utf-8')
    except Exception:  # noqa: BLE001 - custom scenario has no roll meta
        (ev / 'summary.txt').write_text(str(scenario_path or ''), encoding='utf-8')
    rec_dir = ev / 'rec'
    rec_dir.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix='battle-round-livecheck-')
    env = dict(os.environ)
    if record:
        # The first battle turn must not start before the native recorder is ready; otherwise
        # a faster enemy acts and the clip begins with dead units.  The bridge/server hook is
        # inert unless this env is set.
        env.setdefault('AUTO_HEROS3_BATTLE_START_GRACE_MS', '12000')
    env.update({
        'PYTHONIOENCODING': 'utf8',
        'AUTO_HEROS3_STATE_DIR': str(Path(tmp) / 'state'),
        'AUTO_HEROS3_SAVES_DIR': str(Path(tmp) / 'saves'),
        'AUTO_HEROS3_RECORDINGS_DIR': str(rec_dir),
        'AUTO_HEROS3_MEMORY_ROOT': str(Path(tmp) / 'player'),
    })
    params = StdioServerParameters(command=sys.executable,
                                   args=['-X', 'utf8', str(ROOT / 'tools' / 'mcp_server_v2.py')],
                                   env=env, cwd=str(ROOT))
    record_data: dict = {'seed': seed, 'rounds_param': rounds, 'calls': [],
                         'display_index': display_index, 'grind': grind,
                         'grind_army': grind_army if grind else None, 'scale': scale,
                         'record': record}
    t0 = time.time()

    async def call(name: str, args: dict | None = None, timeout: float = 180) -> dict:
        return _payload(await asyncio.wait_for(session.call_tool(name, args or {}), timeout))

    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await asyncio.wait_for(session.initialize(), 120)
            lease = _payload(await asyncio.wait_for(session.call_tool('lease_acquire', {}), 30))
            record_data['lease'] = {k: lease.get(k) for k in ('ok', 'error')}
            record_data['start'] = await call('session_start', {
                'map_name': 'BattleOnly', 'battle_only': scenario,
                'display_index': display_index}, 180)
            record_data['start'] = {k: record_data['start'].get(k) for k in
                                    ('ok', 'session', 'day', 'offscreen', 'error')}
            if record:
                record_data['recording_start'] = await call('recording_start', {
                    'fps': 60, 'height': 1080, 'crf': 10}, 180)
                # The native recorder needs a few seconds to open the window, negotiate the
                # capture source and start the encoder.  Issuing the first battle orders during
                # that window produced clips that began after the opening moves (user report:
                # "开始就是移动过的").  Wait until the recorder reports active, then keep a
                # visible pre-roll so the first frame shows the initial formation.
                recording_active = False
                for _ in range(60):
                    try:
                        st = await call('recording_status', {}, 30)
                    except Exception:  # noqa: BLE001
                        st = {}
                    inner = st.get('status') if isinstance(st.get('status'), dict) else st
                    recording_active = bool(inner.get('active'))
                    if recording_active:
                        break
                    await asyncio.sleep(0.5)
                record_data['recording_active_before_orders'] = recording_active
                await asyncio.sleep(6.0)
                record_data['recording_status_after_start'] = await call('recording_status', {},
                                                                         60)
            target = None
            for _ in range(60):
                try:
                    ba = await call('battle_actions', {}, 30)
                except Exception:  # noqa: BLE001
                    ba = {}
                if ba.get('ok'):
                    ids = [int(t['id']) for t in ba.get('targets') or [] if isinstance(t, dict)]
                    if ids:
                        target = max(ids)
                        break
                await asyncio.sleep(0.5)
            record_data['target'] = target
            for call_no in range(1, max_calls + 1):
                if target is None:
                    break
                if time.time() - t0 > max_seconds:
                    record_data['stopped'] = 'max_seconds'
                    break
                args = {'target': target, 'allow_retarget': True, 'allow_move': True,
                        'allow_defend': True, 'allow_auto_enter': True, 'rounds': rounds,
                        'thought': (f'第{call_no}次调用测试思考：先观察敌方剩余数量与站位，'
                                    f'再让本回合的部队行动；如果战斗在此结束，必须记录胜负。')}
                res = await call('battle_round', args, 240)
                raw_orders = res.get('orders') or []
                entry = {'call': call_no, 'ok': res.get('ok'), 'status': res.get('status'),
                         'reason': res.get('reason'),
                         'orders': len(raw_orders),
                         'completed': res.get('completed'), 'moves': res.get('moves'),
                         'defends': res.get('defends'),
                         'transient_retries': res.get('transient_retries'),
                         'rounds_played': res.get('rounds_played'),
                         'enemies': _enemy_ids(res),
                         'outcome': res.get('outcome'),
                         'battle_result': res.get('battle_result'),
                         'interrupt': res.get('interrupt'),
                         'orders_detail': [{'stack': o.get('stack'), 'action': o.get('action'),
                                            'status': o.get('status'),
                                            'evidence': str(o.get('evidence'))[:100]}
                                           for o in raw_orders][:16]}
                record_data['calls'].append(entry)
                print(json.dumps(entry, ensure_ascii=False))
                # rounds=1 returns while the enemy AI is still acting (and a heavy-loss
                # interrupt returns mid-round).  Without a short wait the next call sees the
                # enemy active and reports idle over and over, so the battle never advances.
                await asyncio.sleep(2.0 if entry['status'] == 'idle' or
                                    entry['reason'] == 'heavy_loss' else 0.5)
                enemies = entry['enemies']
                if not enemies:
                    break
                target = max(enemies)
                if entry['status'] == 'interrupted' and entry['reason'] in (
                        'order_unknown', 'query_opened', 'deployment', 'not_my_turn'):
                    break
            record_data['calls_total'] = len(record_data['calls'])
            record_data['battle_seconds'] = round(time.time() - t0, 1)
            try:
                final_state = json.loads((Path(tmp) / 'state' / 'state.json').read_text(
                    encoding='utf-8'))
                record_data['state_battle_result'] = final_state.get('battle_result')
            except (OSError, json.JSONDecodeError):
                record_data['state_battle_result'] = None
            try:
                overlay = (Path(tmp) / 'state' / 'overlay.jsonl').read_text(encoding='utf-8')
                record_data['overlay_thought_lines'] = sum(
                    1 for line in overlay.splitlines() if '\"kind\": \"thought\"' in line)
                record_data['overlay_step_thoughts'] = sum(
                    1 for line in overlay.splitlines() if '第' in line and '步' in line)
            except OSError:
                record_data['overlay_thought_lines'] = 0
                record_data['overlay_step_thoughts'] = 0
            try:
                record_data['final_status'] = await call('game_status', {}, 30)
                record_data['final_status'] = {k: record_data['final_status'].get(k) for k in
                                               ('ok', 'day', 'status', 'error')}
            except Exception:  # noqa: BLE001
                record_data['final_status'] = None
            if record:
                try:
                    record_data['recording_stop'] = await call('recording_stop', {}, 600)
                except Exception as exc:  # noqa: BLE001
                    record_data['recording_stop'] = {'error': f'{type(exc).__name__}: {exc}'}
                try:
                    record_data['recording_status_after_stop'] = await call('recording_status',
                                                                            {}, 60)
                except Exception:  # noqa: BLE001
                    record_data['recording_status_after_stop'] = None
                record_data['recording_validation'] = _validate_recording(ev)
                record_data['recording_manifest'] = _manifest_files(rec_dir)
            try:
                await asyncio.wait_for(session.call_tool('session_stop', {}), 120)
            except Exception:  # noqa: BLE001
                pass
    record_data['wall_seconds'] = round(time.time() - t0, 1)
    (ev / 'result.json').write_text(json.dumps(record_data, ensure_ascii=False, indent=1),
                                    encoding='utf-8')
    print('EVIDENCE', ev)
    return record_data


def main() -> int:
    ap = argparse.ArgumentParser(description='live battle_round fallback/multi-round + recording check')
    ap.add_argument('--seed', type=int, default=2)
    ap.add_argument('--rounds', type=int, default=3)
    ap.add_argument('--max-calls', type=int, default=20)
    ap.add_argument('--max-seconds', type=float, default=1500.0,
                    help='wall-clock budget for the battle loop (recording safety)')
    ap.add_argument('--display-index', type=int, default=2)
    ap.add_argument('--record', action='store_true', help='also exercise recording_start/stop')
    ap.add_argument('--grind', action='store_true', help='roll the long-battle preset')
    ap.add_argument('--grind-army', choices=sorted(bs.GRIND_ARMIES), default='random')
    ap.add_argument('--scale', type=int, default=1)
    ap.add_argument('--scenario', default=None, help='explicit battle-only StartInfo JSON')
    args = ap.parse_args()
    record_data = asyncio.run(run(args.seed, args.rounds, args.max_calls, args.display_index,
                                  args.record, args.grind, args.grind_army, args.scale,
                                  args.max_seconds, args.scenario))
    calls = record_data.get('calls') or []
    ended = not calls or not calls[-1].get('enemies')
    recording_ok = (not args.record) or bool(
        (record_data.get('recording_validation') or {}).get('ok'))
    ok = ended and recording_ok and not any(c.get('reason') == 'order_unknown' for c in calls)
    return 0 if ok else 3


if __name__ == '__main__':
    raise SystemExit(main())
