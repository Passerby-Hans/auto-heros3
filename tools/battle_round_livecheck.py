# -*- coding: utf-8 -*-
"""Live check for battle_round auto-fallback + multi-round play (fresh MCP server over stdio).

Spawns an isolated MCP server (temporary state/saves dirs), starts a rolled battle-only game
off-screen by default, then leads the battle through ``battle_round(..., rounds=N)`` calls and
records how many MCP calls were needed.

With ``--record`` it also starts the overlay recorder before the first battle action and stops it
after the battle ends, then validates the produced mp4 (size / duration / full decode / game motion) and the
recorder manifest. An explicit display index selects an already active SDL display.

Usage::

    python tools/battle_round_livecheck.py --seed 2 --rounds 3
    python tools/battle_round_livecheck.py --seed 2 --mirror --side defender
    python tools/battle_round_livecheck.py --seed 5 --rounds 3 --record
    python tools/battle_round_livecheck.py --seed 2 --record --recording-backend legacy --display-index default
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import AsyncExitStack, contextmanager
from datetime import datetime
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import psutil
if __package__:
    from .run_live_audit import media_processes
else:
    from run_live_audit import media_processes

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
    """Probe both streams: a recording must have real video AND audio, not just a file."""
    try:
        out = subprocess.run(
            ['ffprobe', '-v', 'error',
             '-show_entries',
             'stream=codec_type,codec_name,width,height,nb_frames,duration:format=duration',
             '-of', 'json', str(path)],
            capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:  # noqa: BLE001
        return {'error': f'{type(exc).__name__}: {exc}'}
    if out.returncode != 0:
        return {'error': (out.stderr or out.stdout or '').strip()[:300] or
                f'ffprobe exit {out.returncode}'}
    try:
        data = json.loads(out.stdout or '{}')
    except json.JSONDecodeError:
        return {'error': 'ffprobe output is not JSON'}
    streams = data.get('streams') or []
    video = next((s for s in streams if s.get('codec_type') == 'video'), None)
    audio = next((s for s in streams if s.get('codec_type') == 'audio'), None)
    return {'video': video, 'audio': audio,
            'duration': (data.get('format') or {}).get('duration')
            or (video or {}).get('duration')}


def _decode_errors(path: Path) -> dict:
    """Full decode with ffmpeg; returns the exit code and error-line count/tail."""
    try:
        out = subprocess.run(
            ['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-i', str(path),
             '-map', '0:v:0', '-map', '0:a:0?', '-f', 'null', '-'],
            capture_output=True, text=True, timeout=900)
    except (OSError, subprocess.SubprocessError) as exc:  # noqa: BLE001
        return {'error': f'{type(exc).__name__}: {exc}'}
    errors = [line for line in (out.stderr or '').splitlines() if line.strip()]
    return {'exit': out.returncode, 'error_lines': len(errors),
            'error_sample': errors[:5]}


def _game_motion(path: Path, duration: float) -> dict:
    """Sparse seeks into a battle clip, ignoring the independently animated sidebar."""
    if not math.isfinite(duration) or duration <= 0:
        return {'status': 'error', 'error': 'invalid duration'}
    if duration < 20:
        # A short segment can contain only the recorder warm-up or the settlement screen.
        return {'status': 'too_short', 'samples': 0}
    previous = None
    peak = 0
    for index in range(1, 9):
        # Seek before opening the input. Avoid startup/closing frames and a second full decode.
        try:
            out = subprocess.run(
                ['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-threads', '2',
                 '-ss', f'{duration * index / 9:.3f}', '-i', str(path), '-map', '0:v:0',
                 '-vf', 'scale=192:108:flags=area,format=gray', '-frames:v', '1',
                 '-f', 'rawvideo', 'pipe:1'], capture_output=True, timeout=20)
        except (OSError, subprocess.SubprocessError) as exc:
            return {'status': 'error', 'error': str(exc)}
        if out.returncode or len(out.stdout) != 192 * 108:
            detail = out.stderr.decode('utf-8', errors='replace').strip()[:200]
            return {'status': 'error', 'error': f'sample {index}: {detail or "missing frame"}'}
        # The game occupies 144 columns. Leave a margin for resampling at the panel edge.
        game = b''.join(out.stdout[y:y + 140] for y in range(0, 192 * 108, 192))
        if previous is not None:
            # Ignore codec jitter and isolated outliers in the downsampled luminance.
            peak = max(peak, sum(abs(a - b) >= 12 for a, b in zip(previous, game)))
        previous = game
    return {'status': 'changed' if peak >= 16 else 'frozen',
            'samples': 8, 'max_changed_pixels': peak}


def _sha256_file(path: Path) -> str:
    import hashlib
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _file_issues(path: Path, entry: dict) -> list[str]:
    """Everything that makes one mp4 unusable as recording evidence."""
    problems: list[str] = []
    if entry.get('bytes', 0) <= 0:
        problems.append('empty file')
    probe = entry
    if probe.get('error'):
        problems.append(f'probe failed: {probe["error"]}')
        return problems
    video = probe.get('video') or {}
    audio = probe.get('audio') or {}
    if not video.get('codec_name'):
        problems.append('no video stream')
    else:
        try:
            if int(video.get('width') or 0) <= 0 or int(video.get('height') or 0) <= 0:
                problems.append('video width/height missing')
        except (TypeError, ValueError):
            problems.append('video width/height invalid')
    if not audio.get('codec_name'):
        problems.append('no audio stream')
    try:
        duration = float(probe.get('duration') or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        problems.append('duration missing/zero')
    decode = entry.get('decode') or {}
    if decode.get('error'):
        problems.append(f'decode failed: {decode["error"]}')
    elif decode.get('exit') != 0:
        problems.append(f'decode exit {decode.get("exit")}')
    elif decode.get('error_lines', 1) != 0:
        problems.append(f'decode reported {decode.get("error_lines")} error line(s)')
    return problems


def _validate_manifests(ev: Path, entries: list[dict]) -> list[dict]:
    """Match every mp4 against a recorder manifest (state complete + segment hash/bytes).

    P2-1 review: one passing manifest must not hide an extra mp4.  Each segment must also carry
    its own byte count and full SHA-256; a manifest may not omit those fields.  Matching uses the
    canonical path, not the basename: two evidence directories may legally contain different
    clip-000.mp4 files and one manifest entry must not cover both (round-3 review).
    """
    by_path = {entry['key']: entry for entry in entries}
    manifests: list[dict] = []
    for path in sorted(ev.rglob('manifest.json')):
        relative = str(path.relative_to(ev))
        record: dict = {'path': relative, 'problems': [], 'listed': []}
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError) as exc:
            record['problems'].append(f'manifest unreadable: {exc}')
            manifests.append(record)
            continue
        if not isinstance(data, dict) or data.get('kind') != 'recording_run':
            # Other manifests in the run directory (e.g. the recorder's own s3a-ipc clip
            # manifest) are not the run/segment manifest this evidence check needs; ignore them
            # instead of reporting their schema as a problem.
            continue
        record.update({'state': data.get('state'),
                       'segments': len(data.get('segments') or [])})
        if data.get('schema_version') != 1:
            record['problems'].append('unexpected recording manifest schema')
        if data.get('state') != 'complete':
            record['problems'].append(f'manifest state={data.get("state")!r}, expected complete')
        segments = data.get('segments') or []
        if not segments:
            record['problems'].append('manifest has no segments')
        seen_segment_paths: set[str] = set()
        for segment in segments:
            if not isinstance(segment, dict):
                record['problems'].append('invalid segment record')
                continue
            segment_path = segment.get('path')
            if not segment_path:
                record['problems'].append('segment has no path')
                continue
            candidate = Path(str(segment_path))
            if not candidate.is_absolute():
                candidate = path.parent / candidate
            key = str(candidate.resolve())
            try:
                label = str(candidate.resolve().relative_to(ev.resolve()))
            except ValueError:
                label = str(segment_path)
            if key in seen_segment_paths:
                record['problems'].append(f'segment {label} is listed twice')
            seen_segment_paths.add(key)
            matched = by_path.get(key)
            if matched is None:
                record['problems'].append(f'segment {label} has no matching mp4')
                continue
            if segment.get('state') not in ('complete', 'validated'):
                record['problems'].append(
                    f'segment {label} state={segment.get("state")!r}, expected complete')
            declared_bytes = segment.get('bytes')
            if not isinstance(declared_bytes, int) or isinstance(declared_bytes, bool) \
                    or declared_bytes <= 0:
                record['problems'].append(f'segment {label} has no positive bytes field')
            elif declared_bytes != matched['bytes']:
                record['problems'].append(f'segment {label} byte count mismatch')
            declared_sha = segment.get('sha256')
            if not (isinstance(declared_sha, str)
                    and re.fullmatch(r'[0-9a-f]{64}', declared_sha)):
                record['problems'].append(f'segment {label} has no valid sha256 field')
            elif declared_sha != matched.get('sha256'):
                record['problems'].append(f'segment {label} sha256 mismatch')
            matched['manifest'] = relative
            record['listed'].append(key)
        manifests.append(record)
    return manifests


def _validate_legacy_segments(ev: Path, entries: list[dict]) -> list[dict]:
    by_path = {entry['key']: entry for entry in entries}
    records = []
    for path in sorted(ev.rglob('segment.json')):
        record = {'path': str(path.relative_to(ev)), 'listed': [], 'problems': []}
        records.append(record)
        try:
            segment = json.loads(path.read_bytes())
            video = segment['video']
            expected = (path.parent / 'video.mp4').resolve()
            if segment['kind'] != 'recording_segment' or Path(video['path']).resolve() != expected:
                raise ValueError('segment must declare its own video.mp4')
            entry = by_path[str(expected)]
            if entry['bytes'] != video['bytes'] or entry['sha256'] != video['sha256']:
                raise ValueError('declared video size or SHA-256 mismatch')
            meta = json.loads(path.with_name('meta.json').read_bytes())
            if video['meta']['ok'] is not True or meta['audio_muxed'] is not True:
                raise ValueError('legacy encoder or audio mux did not complete')
            record['listed'].append(entry['key'])
        except (OSError, ValueError, TypeError, KeyError) as exc:
            record['problems'].append(f'invalid legacy segment: {exc}')
    return records


def _validate_recording(ev: Path, backend: str = 'libobs') -> dict:
    files = _mp4_files(ev)
    if backend == 'legacy':
        # The single-segment disk-audio mux retains this intermediate next to the final MP4.
        files = [p for p in files if not (p.name == 'video-video-only.mp4'
                 and p.with_name('segment.json').is_file() and p.with_name('video.mp4').is_file())]
    validation: dict = {'backend': backend, 'files': [], 'manifests': [], 'problems': []}
    for path in files:
        entry = {'path': str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path),
                 'key': str(path.resolve()), 'bytes': path.stat().st_size}
        entry.update(_ffprobe(path))
        entry['decode'] = _decode_errors(path)
        entry['sha256'] = _sha256_file(path)
        entry['problems'] = _file_issues(path, entry)
        if not entry['problems']:
            motion = entry['game_motion'] = _game_motion(path, float(entry['duration']))
            if motion['status'] == 'frozen':
                entry['problems'].append('game area appears frozen across sampled frames')
            elif motion['status'] == 'error':
                entry['problems'].append(f'game frame sampling failed: {motion["error"]}')
        validation['files'].append(entry)
    validate = _validate_legacy_segments if backend == 'legacy' else _validate_manifests
    validation['manifests'] = validate(ev, validation['files'])
    validation['file_count'] = len(files)
    if not files:
        validation['problems'].append('no mp4 produced')
    for entry in validation['files']:
        validation['problems'].extend(
            f'{entry["path"]}: {problem}' for problem in entry['problems'])
    ok_manifests = [m for m in validation['manifests'] if not m.get('problems')]
    for manifest in validation['manifests']:
        validation['problems'].extend(
            f'{manifest["path"]}: {problem}'
            for problem in manifest.get('problems') or [])
    if not validation['manifests']:
        validation['problems'].append('no recorder manifest')
    elif not ok_manifests:
        validation['problems'].append('no complete, segment-matching recorder manifest')
    # Every produced mp4 must be declared by a complete, segment-valid recorder manifest.
    # Reviewer reproduction: a second decodable clip left out of the manifest still passed.
    declared: set[str] = set()
    for manifest in ok_manifests:
        declared.update(manifest.get('listed') or [])
    undeclared = [entry['path'] for entry in validation['files']
                  if entry['key'] not in declared]
    if undeclared:
        validation['problems'].append(
            f'mp4 not declared by a complete recording manifest: {undeclared}')
    validation['ok'] = (bool(files) and not validation['problems']
                        and all(not entry['problems'] for entry in validation['files']))
    return validation


def _manifest_files(root: Path) -> list[str]:
    if not root.exists():
        return []
    return sorted(str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)
                  for path in root.rglob('*.json') if path.is_file())


def _post_process_check(ev: Path, stdio_processes: list) -> dict:
    """Read-only snapshot after the transport exits, including legacy Python recorders."""
    check = {'checked_at': datetime.now().astimezone().isoformat(timespec='milliseconds'),
             'remaining_media_processes': [], 'remaining_stdio_pids': [], 'errors': []}
    try:
        remaining = media_processes()
        check['remaining_media_processes'] = remaining
        check['remaining_stdio_pids'] = [p.pid for p in stdio_processes if p.is_running()]
        for proc in psutil.process_iter(['pid', 'name']):
            name = (proc.info['name'] or '').lower()
            if name not in ('python.exe', 'pythonw.exe', 'ffmpeg.exe'):
                continue
            try:
                argv = proc.cmdline()
                if name == 'ffmpeg.exe':
                    relevant = any(Path(arg).is_relative_to(ev) for arg in argv)
                else:
                    relevant = '--dir' in argv and '--out' in argv and any(
                        Path(arg).name.lower() in ('vcmi_overlay_recorder.py', 'overlay_recorder.py')
                        or arg == 'auto_heros3.recording.overlay_recorder' for arg in argv)
                if relevant:
                    remaining.append({'pid': proc.pid, 'name': name, 'created': proc.create_time()})
            except psutil.NoSuchProcess:
                continue
            except psutil.AccessDenied:
                check['errors'].append(f'cannot inspect {name} pid {proc.pid}')
    except Exception as exc:
        check['errors'].append(f'{type(exc).__name__}: {exc}')
    check['ok'] = not (check['remaining_media_processes'] or check['remaining_stdio_pids']
                       or check['errors'])
    return check


@contextmanager
def _save_after_stdio(ev: Path, data: dict, started: float):
    stdio_processes = []
    try:
        yield stdio_processes
    except BaseException as exc:
        data['run_error'] = f'{type(exc).__name__}: {exc}'
        raise
    finally:
        data['process_check'] = _post_process_check(ev, stdio_processes)
        data['wall_seconds'] = round(time.time() - started, 1)
        result = ev / 'result.json'
        pending = result.with_suffix('.tmp')
        pending.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
        pending.replace(result)
        print('EVIDENCE', ev, flush=True)


def _recording_options(env: dict, display_index: int | None, backend: str | None) -> str:
    """Choose the capture path before launching the client and binding its audio sink."""
    # Fully off-screen WGC can repeat its first image while the overlay keeps updating.
    selected = backend or ('legacy' if display_index is None else 'libobs')
    if selected == 'legacy':
        env['AUTO_HEROS3_AUDIO_DRIVER'] = 'disk'
        env.setdefault('AUTO_HEROS3_LEGACY_GDI_BITMAP', 'dib')
    return selected


def _recording_state(reply: dict | None) -> bool | None:
    """Distinguish a confirmed stop from an unreadable or failed status request."""
    if not reply or reply.get('ok') is not True:
        return None
    status = reply.get('recording')
    return status if type(status) is bool else None


async def run(seed: int, rounds: int, max_calls: int, display_index: int | None,
              record: bool, grind: bool, grind_army: str, scale: int,
              max_seconds: float, scenario_path: str | None = None,
              recording_backend: str | None = None, side: str = 'attacker',
              mirror: bool = False) -> dict:
    from mcp import StdioServerParameters
    from mcp.client.session import ClientSession
    from mcp.client.stdio import stdio_client

    player = bs.SIDES.index(side)
    if scenario_path is not None:
        if mirror:
            raise ValueError('--scenario and --mirror are mutually exclusive')
        scenario = json.loads(Path(scenario_path).read_text(encoding='utf-8-sig'))
        meta = {'source': str(scenario_path)}
        summary = str(scenario_path)
    else:
        roll = bs.roll_scenario(seed, grind=grind, grind_army=grind_army, scale=scale,
                                mirror=mirror)
        scenario, meta = roll['scenario'], roll['meta']
        summary = bs.format_summary(roll)
    bs.validate_scenario(scenario)
    meta = dict(meta, scenario_sha256=bs.scenario_digest(scenario))

    stamp = time.strftime('%Y%m%d-%H%M%S')
    tag = f'battle-round-livecheck-{stamp}-seed{seed}'
    if grind:
        tag += f'-grind-{grind_army}'
    if record:
        tag += '-rec'
    ev = ROOT / 'var' / 'runs' / tag
    try:
        ev.mkdir(parents=True)
    except FileExistsError:
        ev = Path(tempfile.mkdtemp(prefix=tag + '-', dir=ev.parent))
    (ev / 'scenario.json').write_text(json.dumps(scenario, ensure_ascii=False, indent=1),
                                      encoding='utf-8')
    (ev / 'meta.json').write_text(json.dumps(meta, ensure_ascii=False, indent=1),
                                  encoding='utf-8')
    (ev / 'summary.txt').write_text(summary + '\n', encoding='utf-8')
    rec_dir = ev / 'rec'
    rec_dir.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix='battle-round-livecheck-')
    env = dict(os.environ)
    if record:
        # The first battle turn must not start before the native recorder is ready; otherwise
        # a faster enemy acts and the clip begins with dead units.  The bridge/server hook is
        # inert unless this env is set.
        env.setdefault('AUTO_HEROS3_BATTLE_START_GRACE_MS', '12000')
        recording_backend = _recording_options(env, display_index, recording_backend)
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
    record_data: dict = {'schema_version': 3, 'seed': seed, 'rounds_param': rounds, 'calls': [],
                         'side': side, 'mirror': mirror,
                         'scenario_sha256': meta['scenario_sha256'],
                         'display_index': display_index, 'grind': grind,
                         'grind_army': grind_army if grind else None, 'scale': scale,
                         'record': record, 'recording_backend': recording_backend if record else None,
                         'state_dir': env['AUTO_HEROS3_STATE_DIR']}
    t0 = time.time()
    # A settlement reported at the end is only "new" when the bridge published it after this
    # run started; a stale battle_result left in the isolated state dir cannot pass.
    record_data['started_ts_ms'] = int(t0 * 1000)

    async def call(name: str, args: dict | None = None, timeout: float = 180) -> dict:
        return _payload(await asyncio.wait_for(session.call_tool(name, args or {}), timeout))

    async def stop_session() -> None:
        try:
            record_data['session_stop'] = await call('session_stop', {}, 120)
        except Exception as exc:
            record_data['session_stop'] = {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}

    async def stop_recording() -> None:
        # Registered before the start RPC in case its reply is lost. Each run owns
        # an isolated state directory. An explicit rejection acquired no recorder.
        if record_data.get('recording_start', {}).get('ok') is False:
            return
        try:
            record_data['recording_stop'] = await call('recording_stop', {}, 600)
        except Exception as exc:
            record_data['recording_stop'] = {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}
        try:
            record_data['recording_status_after_stop'] = await call('recording_status', {}, 60)
        except Exception:
            record_data['recording_status_after_stop'] = None

    with _save_after_stdio(ev, record_data, t0) as stdio_processes:
        parent = psutil.Process()
        preexisting = set(parent.children())
        async with AsyncExitStack() as stack:
            streams = await stack.enter_async_context(stdio_client(params))
            session = await stack.enter_async_context(ClientSession(*streams))
            launchers = [p for p in parent.children() if p not in preexisting]
            stdio_processes.extend(launchers)
            await asyncio.wait_for(session.initialize(), 120)
            stack.push_async_callback(stop_session)
            # Windows venv executables can launch a second Python process. Only follow the
            # transport we opened, even if a different child spawns its own worker meanwhile.
            for launcher in launchers:
                try:
                    stdio_processes.extend(launcher.children(recursive=True))
                except psutil.NoSuchProcess:
                    pass
            lease = _payload(await asyncio.wait_for(session.call_tool('lease_acquire', {}), 30))
            record_data['lease'] = {k: lease.get(k) for k in ('ok', 'error')}
            session_args = {'map_name': 'BattleOnly', 'battle_only': scenario,
                            'player_color': ('red', 'blue')[player]}
            if display_index is not None:
                session_args['display_index'] = display_index
            record_data['start'] = await call('session_start', session_args, 180)
            record_data['start'] = {k: record_data['start'].get(k) for k in
                                    ('ok', 'session', 'day', 'offscreen', 'battle_side', 'error')}
            # session_start reports the player from the first live state, not the requested slot.
            observed = record_data['start']['battle_side']
            started = record_data['start']['ok'] is True
            if not started or type(observed) is not int or observed != player:
                # P2-1: a failed start must fail FAST.  Continuing into recording_start /
                # battle_actions / recording_stop used to burn the 600 s stop timeout and several
                # poll loops before reporting zero calls (observed 680 s wall on 2026-12-03).
                record_data.update({'aborted': 'side_mismatch' if started else 'session_start_failed',
                                    'calls_total': 0,
                                    'battle_seconds': 0.0, 'state_battle_result': None,
                                    'final_status': None, 'target': None})
                return record_data
            if record:
                record_args = {'fps': 60, 'height': 1080, 'crf': 10}
                if recording_backend:
                    record_args['backend'] = recording_backend
                # Exit stacks unwind in reverse, so stop encoding before closing VCMI.
                stack.push_async_callback(stop_recording)
                record_data['recording_start'] = await call('recording_start', record_args, 180)
                if record_data['recording_start'].get('ok') is not True:
                    record_data['aborted'] = 'recording_start_failed'
                    return record_data
                # The native recorder needs a few seconds to open the window, negotiate the
                # capture source and start the encoder.  Issuing the first battle orders during
                # that window produced clips that began after the opening moves (user report:
                # "开始就是移动过的").  Wait until the recorder reports active, then keep a
                # visible pre-roll so the first frame shows the initial formation.
                record_data['recording_active_before_orders'] = False
                deadline = time.monotonic() + 30
                for _ in range(60):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        record_data['aborted'] = 'recording_not_ready'
                        return record_data
                    st = await call('recording_status', {}, remaining)
                    if _recording_state(st) is True:
                        break
                    await asyncio.sleep(0.5)
                else:
                    record_data['aborted'] = 'recording_not_ready'
                    return record_data
                await asyncio.sleep(6.0)
                status = await call('recording_status', {}, 60)
                record_data['recording_status_after_start'] = status
                if _recording_state(status) is not True:
                    record_data['aborted'] = 'recording_lost_before_orders'
                    return record_data
                record_data['recording_active_before_orders'] = True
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
            state_dir = Path(record_data['state_dir'])
            record_data['state_battle_result'] = None
            try:
                final_state = json.loads((state_dir / 'state.json').read_text(encoding='utf-8'))
                result = final_state.get('battle_result') if isinstance(final_state, dict) else None
                if not isinstance(result, dict):
                    raise ValueError('missing battle_result')
                record_data['state_battle_result'] = result
                ledger = json.loads((state_dir / 'battle_casualties.json').read_text(encoding='utf-8'))
                record_data['battle_casualties'] = ledger
                record_data['settlement_summary'] = bs.settlement_summary(
                    result, ledger, since_ms=record_data['started_ts_ms'], side=player)
            except (OSError, ValueError) as exc:
                record_data['settlement_error'] = str(exc)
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
        # The full decode can be slow. Release the game and its disk audio sink first.
        if record:
            record_data['recording_validation'] = _validate_recording(ev, recording_backend or 'libobs')
            record_data['recording_manifest'] = _manifest_files(rec_dir)
    return record_data


def main() -> int:
    ap = argparse.ArgumentParser(description='live battle_round fallback/multi-round + recording check')
    ap.add_argument('--seed', type=int, default=2)
    ap.add_argument('--rounds', type=int, default=3)
    ap.add_argument('--max-calls', type=int, default=20)
    ap.add_argument('--max-seconds', type=float, default=1500.0,
                    help='wall-clock budget for the battle loop (recording safety)')
    ap.add_argument('--display-index', type=lambda s: None if s == 'default' else int(s),
                    help='active SDL display index (omit or use default for off-screen placement)')
    ap.add_argument('--recording-backend', choices=('libobs', 'legacy'),
                    help='default: legacy for off-screen capture, libobs on an active display')
    ap.add_argument('--record', action='store_true', help='also exercise recording_start/stop')
    ap.add_argument('--grind', action='store_true', help='roll the long-battle preset')
    ap.add_argument('--grind-army', choices=sorted(bs.GRIND_ARMIES), default='random')
    ap.add_argument('--scale', type=int, default=1)
    ap.add_argument('--side', choices=bs.SIDES, default='attacker', help='human-controlled side')
    setup = ap.add_mutually_exclusive_group()
    setup.add_argument('--scenario', help='explicit battle-only StartInfo JSON')
    setup.add_argument('--mirror', action='store_true', help='copy the rolled attacker to both slots')
    args = ap.parse_args()
    record_data = asyncio.run(run(args.seed, args.rounds, args.max_calls, args.display_index,
                                  args.record, args.grind, args.grind_army, args.scale,
                                  args.max_seconds, args.scenario, args.recording_backend,
                                  side=args.side, mirror=args.mirror))
    calls = record_data.get('calls') or []
    start = record_data.get('start') or {}
    started = start.get('ok') is True
    # P2-1 (2026-12-03): a zero-call / failed-start run used to exit 0 because `ended` was
    # defined as "not calls or no enemies".  A normal loss must pass; a failed start, no new
    # settlement, or missing recording must fail.
    settled_result = record_data.get('state_battle_result') or {}
    start_ms = record_data.get('started_ts_ms')
    result_ts = settled_result.get('ts')
    settled = (settled_result.get('valid') is True
               and not isinstance(result_ts, bool)
               and isinstance(result_ts, (int, float))
               and isinstance(start_ms, (int, float))
               and result_ts >= start_ms)
    ended = bool(calls) and not calls[-1].get('enemies')
    unknown_interrupt = any(c.get('reason') == 'order_unknown' for c in calls)
    # P2 round-3 review: the disk settlement alone is not proof that the MCP delivered the
    # result to its caller.  The last battle_round call must return the same outcome as the
    # settlement file; a state_error/interrupted last call with no outcome must fail even if a
    # valid defeat sits on disk.
    mcp_outcomes = [c.get('outcome') for c in calls if c.get('outcome')]
    last_call_outcome = calls[-1].get('outcome') if calls else None
    settlement_outcome = settled_result.get('outcome')
    mcp_result = calls[-1].get('battle_result') if calls else None
    expected_fields = {'ts': int, 'winner': int, 'my_side': int, 'result': int,
                       'result_name': str, 'we_won': bool, 'attacker_losses': int,
                       'defender_losses': int, 'outcome': str, 'valid': bool}
    if not calls:
        mcp_settlement_error = 'no battle_round call'
    elif last_call_outcome not in ('victory', 'defeat', 'draw'):
        mcp_settlement_error = 'last call delivered no recognized outcome'
    elif last_call_outcome != settlement_outcome or not isinstance(mcp_result, dict):
        mcp_settlement_error = 'last call and disk settlement disagree or evidence is missing'
    else:
        mismatches = [key for key, field_type in expected_fields.items()
                      if type(settled_result.get(key)) is not field_type
                      or type(mcp_result.get(key)) is not field_type
                      or mcp_result[key] != settled_result[key]]
        mcp_settlement_error = ('settlement fields missing or different: ' + ', '.join(mismatches)
                                if mismatches else None)
    outcome_match = mcp_settlement_error is None
    recording_ok = True
    recording_validation = record_data.get('recording_validation') or {}
    recording_problems = list(recording_validation.get('problems') or [])
    if args.record:
        if record_data.get('schema_version', 1) >= 3:
            if (record_data.get('recording_start') or {}).get('ok') is not True:
                recording_problems.append('recording start not confirmed')
            if (record_data.get('recording_active_before_orders') is not True or
                    _recording_state(record_data.get('recording_status_after_start')) is not True):
                recording_problems.append('recorder not active before orders')
            if (record_data.get('recording_stop') or {}).get('ok') is not True:
                recording_problems.append('recording stop not confirmed')
            if _recording_state(record_data.get('recording_status_after_stop')) is not False:
                recording_problems.append('recorder not confirmed inactive after stop')
        recording_ok = recording_validation.get('ok') is True and not recording_problems
    # Keep the historical battle verdict reproducible for archived v1 evidence.
    cleanup_ok = True
    if record_data.get('schema_version', 1) >= 2 or 'process_check' in record_data:
        cleanup_ok = ((record_data.get('process_check') or {}).get('ok') is True
                      and (record_data.get('session_stop') or {}).get('ok') is True)
    # v3 captures the first actual player and checks the per-creature ledger against the result.
    player = bs.SIDES.index(args.side)
    side_match = settled_result.get('my_side') == player
    casualties_ok = True
    if record_data.get('schema_version', 1) >= 3:
        side_match = side_match and type(start.get('battle_side')) is int and start['battle_side'] == player
        casualties_ok = bool(record_data.get('settlement_summary')) and not record_data.get('settlement_error')
    ok = (started and bool(calls) and ended and settled and not unknown_interrupt
          and outcome_match and side_match and casualties_ok and recording_ok and cleanup_ok)
    verdict = {'ok': ok, 'started': started, 'calls': len(calls), 'ended': ended,
               'settled': settled, 'unknown_interrupt': unknown_interrupt,
               'mcp_outcomes': mcp_outcomes,
               'last_call_outcome': last_call_outcome,
               'settlement_outcome': settlement_outcome,
               'side_match': side_match, 'casualties_ok': casualties_ok,
               'settlement_error': record_data.get('settlement_error'),
               'outcome_match': outcome_match,
               'mcp_settlement_error': mcp_settlement_error,
               'cleanup_ok': cleanup_ok,
               'recording_ok': recording_ok,
               'recording_problems': recording_problems}
    if not ok:
        print('VERDICT ' + json.dumps(verdict, ensure_ascii=False))
    return 0 if ok else 3


if __name__ == '__main__':
    raise SystemExit(main())
