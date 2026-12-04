# -*- coding: utf-8 -*-
"""Standalone overlay recorder: game frame + LLM reasoning/action panel on one 16:9 canvas.

Design notes
------------
* Runs as its own process (spawned by the MCP server) so reloading the MCP server never
  interrupts a recording.
* Frames are streamed as raw RGB straight into a single ffmpeg/x264 encoder.  There are no
  intermediate JPEG/PNG files: no double compression (quality), no multi-GB frame cache, and
  nothing to clean up after the encode.  Legacy frame dirs from older runs are removed too.
* Canvas geometry is configurable: --height 768 -> 1366x768 (game 1024x768 + 342px panel),
  --height 1080 -> 1920x1080 (game 1440x1080 + 480px panel).  1080p upscales the 4:3 game
  frame with cubic interpolation; the panel is rendered at native resolution.
* Target frame rate defaults to 60.  If capture/compose occasionally misses a slot, the same
  frame is duplicated to keep wall-clock duration exact (and meta.json reports the shortfall).

Panel content comes from <state-dir>/overlay.jsonl, one JSON object per line:
    {"ts": "23:41:02", "kind": "thought"|"action"|"result"|"event", "text": "..."}
The MCP server appends action results automatically; the model adds thoughts with game_note.
A structured optional line {"kind": "goal"|"title", "text": "..."} sets the header
"当前目标" band (the newest such line wins).  Feeds written by older MCP versions simply lack
it and the band shows a dim placeholder - the protocol stays backward compatible.

The panel is split into four fixed regions so a 1080p clip reads well: header (title + current
goal + 局面 line), 思考 (wrapped thoughts, newest kept), 行动 (actions/results), 事件 (events).
Fonts/margins/line heights scale with the canvas height; every entry is CJK-wrapped and the
oldest lines are trimmed first when a section overflows, so the newest reasoning is on camera.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import ctypes
import ctypes.wintypes as wt
import datetime
from dataclasses import asdict
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

# B0.4b: this module lives in src/auto_heros3/recording/ now; resolve the repository root by
# marker instead of a fragile parents[N] hop, keep the legacy bare import (vcmi_shot) working
# through sys.path, and stay runnable as its own process (the MCP server spawns it).
_HERE = Path(__file__).resolve()
for _candidate in (_HERE, *_HERE.parents):
    if ((_candidate / 'tools' / 'vcmi_overlay_recorder.py').is_file()
            and (_candidate / 'platform' / 'vcmi-patch' / 'apply.py').is_file()):
        _REPO = _candidate
        break
else:  # pragma: no cover - a broken checkout must fail loudly, never guess a directory
    raise RuntimeError(f'cannot locate the auto-heros3 repository root above {_HERE}')
for _path in (str(_REPO), str(_REPO / 'tools'), str(_REPO / 'src')):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from auto_heros3.paths import repo_root  # noqa: E402

ROOT = repo_root(_HERE)
if ROOT != _REPO:  # pragma: no cover - a layout/resolver disagreement must fail loudly
    raise RuntimeError(f'repository root disagreement: bootstrap={_REPO} paths={ROOT}')

from auto_heros3.recording.dpi import enable_per_monitor_v2  # noqa: E402
# Must run before vcmi_shot is imported: vcmi_shot itself calls the legacy system-DPI-aware
# API at import, which virtualizes a 96-DPI VDD window on a 150%-DPI host.
_DPI_PER_MONITOR_V2 = enable_per_monitor_v2()
import vcmi_shot  # noqa: E402
from auto_heros3.recording.wgc_source import (  # noqa: E402
    WgcFrameSource, WgcUnavailable, binding_available)
from auto_heros3.recording.audio_capture import (  # noqa: E402
    AudioCaptureSession, DiskAudioSink, AudioUnavailable, binding_available as audio_binding_available)
from PIL import Image, ImageDraw, ImageFont, ImageStat  # noqa: E402

BG = (13, 17, 24)
FG = (226, 232, 240)
FG_DIM = (148, 163, 184)
ACCENT = (96, 165, 250)
OK = (74, 222, 128)
ERR = (248, 113, 113)
WARN = (251, 191, 36)
THOUGHT = (196, 181, 253)

# --- recording health sampling (revised execution plan 2025-10-25 §5.2) ----------------------
# The 2026-10-25 WIN clip kept a live overlay panel while the game area went black for minutes
# after the window was minimised.  Recording therefore samples both areas and writes evidence:
#   <out>/health.jsonl         one JSON object per ~0.5 s (game_luma/panel_luma/hwnd/game_area)
#   <out>/health_summary.json  aggregated black-frame statistics at stop
# Luma is computed on a tiny thumbnail on a sampling cadence (0.5 s), not per frame on the full
# image, so the 60 fps capture loop stays cheap (measured well below 2 ms per computed sample).
HEALTH_INTERVAL = 0.5             # seconds between health samples
HEALTH_BLACK_THRESHOLD = 12.0     # game-area mean luma below this = black frame
HEALTH_MIN_BLACK_SECONDS = 2.0    # only runs at least this long count as black_intervals
HEALTH_PANEL_ACTIVE_LUMA = 12.0   # panel-area mean luma at/above this = panel has content
HEALTH_THUMB = (48, 36)           # thumbnail used for the average (sampling, not full-frame mean)
HEALTH_REQUIRED_SUMMARY_FIELDS = (
    'ok', 'samples', 'game_area_rect', 'first_frame_black', 'last_frame_black',
    'black_ratio', 'longest_black_seconds', 'black_intervals', 'panel_active_during_black',
    'window_lost_samples', 'note')

FONT_CANDIDATES = (
    r'C:\Windows\Fonts\msyh.ttc',
    r'C:\Windows\Fonts\msyhbd.ttc',
    r'C:\Windows\Fonts\simhei.ttf',
    r'C:\Windows\Fonts\deng.ttf',
)
# Bold face first for titles/section labels; falls back to the regular faces above.
FONT_BOLD_CANDIDATES = (
    r'C:\Windows\Fonts\msyhbd.ttc',
    r'C:\Windows\Fonts\msyh.ttc',
    r'C:\Windows\Fonts\simhei.ttf',
    r'C:\Windows\Fonts\deng.ttf',
)


def load_font(size: int, bold: bool = False):
    for path in (FONT_BOLD_CANDIDATES if bold else FONT_CANDIDATES):
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return ImageFont.load_default()


def wrap(text: str, font, width: int, draw: ImageDraw.ImageDraw) -> list[str]:
    """CJK-friendly greedy wrap (per character; ASCII words stay together)."""
    lines: list[str] = []
    current = ''
    tokens: list[str] = []
    word = ''
    for ch in text:
        if ch.isascii() and not ch.isspace():
            word += ch
            continue
        if word:
            tokens.append(word)
            word = ''
        tokens.append(ch)
    if word:
        tokens.append(word)
    for token in tokens:
        candidate = current + token
        if draw.textlength(candidate, font=font) <= width or not current:
            current = candidate
            continue
        lines.append(current.rstrip())
        current = '' if token == '\n' else token
        if token == '\n':
            continue
    if current.strip():
        lines.append(current.rstrip())
    return lines


class Feed:
    """overlay.jsonl tailer with 0.25 s mtime-based refresh."""

    def __init__(self, path: Path):
        self.path = path
        self.mtime = -1.0
        self.entries: list[dict] = []
        # Thoughts are tracked separately from the rolling action buffer: a long run writes
        # hundreds of action lines, and pruning to the last N entries used to drop every thought
        # written early on - the panel then showed an empty "思考" area in the late game.
        self.thoughts: list[dict] = []
        self.actions: list[dict] = []
        self.events: list[dict] = []
        self.goal = ''

    def refresh(self) -> None:
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            return
        if mtime == self.mtime:
            return
        self.mtime = mtime
        entries = []
        try:
            with self.path.open('r', encoding='utf-8') as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(item, dict) and item.get('text'):
                        entries.append(item)
        except OSError:
            return
        self.thoughts = [e for e in entries if e.get('kind') == 'thought'][-8:]
        # Optional structured goal/title line -> header band; newest one wins.
        goals = [e for e in entries if e.get('kind') in ('goal', 'title')]
        self.goal = str(goals[-1].get('text', '')).strip()[:220] if goals else ''
        self.actions = [e for e in entries if e.get('kind') in ('action', 'result')][-40:]
        known = ('thought', 'goal', 'title', 'action', 'result')
        self.events = [e for e in entries
                       if e.get('kind') == 'event' or e.get('kind') not in known][-16:]
        self.entries = entries[-400:]


def ts_age_seconds(ts: str):
    """Seconds since an 'HH:MM:SS' overlay timestamp (None when it cannot be parsed)."""
    try:
        hh, mm, ss = (int(part) for part in str(ts).split(':'))
    except (TypeError, ValueError):
        return None
    now = datetime.datetime.now()
    then = now.replace(hour=hh, minute=mm, second=ss, microsecond=0)
    delta = (now - then).total_seconds()
    if delta < -60:      # timestamp written just before midnight
        delta += 86400.0
    return max(0.0, delta)


def read_state_line(state_dir: Path) -> str:
    try:
        st = json.loads((state_dir / 'state.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return ''
    date = st.get('date') or {}
    res = st.get('resources') or {}
    parts = []
    if date:
        parts.append(f"第 {date.get('week', '?')} 周 第 {date.get('day', '?')} 天")
    if res:
        parts.append(f"金 {res.get('gold', '?')}")
        parts.append(f"木/矿 {res.get('wood', '?')}/{res.get('ore', '?')}")
    if st.get('making_turn'):
        parts.append('我方回合')
    battle = st.get('battle') or {}
    if battle.get('active'):
        parts.append('⚔ 战斗中')
    return '   '.join(parts)


class Panel:
    """Renders the right-hand information column at native canvas resolution.

    Fixed regions: header (title, current-goal band, 局面 line), 思考, 行动, 事件, footer.
    Geometry scales with the canvas height so 768p and 1080p share one design; long entries are
    CJK-wrapped and the oldest lines are trimmed first on overflow, so the newest reasoning is
    always on camera.
    """

    def __init__(self, width: int, height: int, state_dir: Path):
        scale = height / 768.0
        self.scale = scale
        self.width = width
        self.height = height
        for name, size in (('font_title', 23), ('font_section', 15), ('font_body', 16),
                           ('font_small', 12)):
            setattr(self, name, load_font(max(9, int(size * scale + 0.5)),
                                          bold=name in ('font_title', 'font_section')))
        self.font_sub = self.font_section          # backward-compatible alias
        self.pad = max(10, int(18 * scale + 0.5))
        self.gap = max(2, int(5 * scale + 0.5))
        self.line_body = max(14, int(22 * scale + 0.5))
        self.line_action = max(13, int(20 * scale + 0.5))
        self.line_event = max(12, int(18 * scale + 0.5))
        self.line_small = max(11, int(17 * scale + 0.5))
        self.line_section = max(15, int(22 * scale + 0.5))
        self.title_h = max(18, int(29 * scale + 0.5))
        self.footer_h = max(16, int(28 * scale + 0.5))
        self.feed = Feed(state_dir / 'overlay.jsonl')
        self.state_dir = state_dir
        self.state_line = ''
        self.last_state_read = 0.0
        self.image = Image.new('RGB', (width, height), BG)

    @staticmethod
    def _result_color(text: str):
        if any(key in text for key in ('ERR', 'REJECTED', 'rejected', '失败')):
            return ERR
        if any(key in text for key in ('OK', 'COMPLETED', 'completed', 'submitted', 'SUBMITTED')):
            return OK
        return FG

    @staticmethod
    def _action_color(text: str):
        """Action lines written by the MCP carry the outcome inline: '<name> <args> -> status'."""
        if '-> rejected' in text or 'REJECTED' in text or 'ERR' in text:
            return ERR
        if '-> unknown' in text:
            return WARN
        if '-> completed' in text or 'COMPLETED' in text:
            return OK
        if '-> submitted' in text or 'submitted' in text:
            return FG
        return ACCENT

    def render(self, elapsed: float, frames: int) -> Image.Image:
        now = time.time()
        if now - self.last_state_read > 1.0:
            self.state_line = read_state_line(self.state_dir)
            self.last_state_read = now
        self.feed.refresh()
        img = Image.new('RGB', (self.width, self.height), BG)
        draw = ImageDraw.Draw(img)
        s = self.scale
        x0 = self.pad
        width = self.width - 2 * self.pad
        y = self.pad

        # ---- header: title, current-goal band, 局面 line --------------------------
        draw.text((x0, y), 'auto-heros3', font=self.font_title, fill=ACCENT)
        y += self.title_h
        draw.text((x0, y), 'LLM 实况：思考与行动', font=self.font_small, fill=FG_DIM)
        y += self.line_small + self.gap

        band_pad = max(4, int(8 * s + 0.5))
        goal = self.feed.goal
        goal_text = goal or '（未设置；game_note(kind="goal") 可设定演示目标）'
        goal_lines = wrap(goal_text, self.font_body, width - 2 * band_pad, draw)[:2]
        band_h = band_pad * 2 + self.line_small + len(goal_lines) * self.line_body
        draw.rounded_rectangle((x0, y, x0 + width - 1, y + band_h - 1),
                               radius=max(3, int(6 * s + 0.5)), fill=(20, 27, 40),
                               outline=(45, 55, 72), width=1)
        draw.text((x0 + band_pad, y + band_pad), '当前目标', font=self.font_small, fill=ACCENT)
        gy = y + band_pad + self.line_small
        for line in goal_lines:
            draw.text((x0 + band_pad, gy), line, font=self.font_body,
                      fill=FG if goal else FG_DIM)
            gy += self.line_body
        y += band_h + self.gap
        draw.text((x0, y), self.state_line or '读取局面…', font=self.font_small, fill=FG_DIM)
        y += self.line_small + self.gap
        draw.line((x0, y, x0 + width, y), fill=(45, 55, 72))
        y += self.gap

        footer_y = self.height - self.footer_h
        avail = max(self.line_body * 3, footer_y - y - self.gap * 2)
        stamp_w = round(draw.textlength('00:00:00', font=self.font_small)) + max(3, int(5 * s))
        prefix_w = max(8, int(12 * s + 0.5))
        text_w = width - stamp_w - prefix_w

        def collect(entries, font, prefix_for, color_for):
            """One group of rendered rows per entry (keeps entries atomic when trimming)."""
            groups = []
            for entry in entries:
                text = str(entry.get('text', '') or '')
                wrapped = wrap(text, font, text_w, draw) or ['']
                stamp = str(entry.get('ts', ''))
                prefix = prefix_for(entry)
                groups.append([{'stamp': stamp if index == 0 else '',
                                'prefix': prefix if index == 0 else '',
                                'entry_ts': stamp, 'entry_prefix': prefix,
                                'text': item, 'color': color_for(entry)}
                               for index, item in enumerate(wrapped)])
            return groups

        def draw_section(label, color, region_h, groups, font, line_h, empty_hint, last):
            nonlocal y
            draw.text((x0, y), label, font=self.font_section, fill=color)
            content_y = y + self.line_section
            content_h = region_h - self.line_section
            keep = max(1, content_h // line_h)
            flat = []
            if groups:
                # Drop the oldest *whole* entries until the newest ones fit, so a visible
                # section normally starts at a timestamp instead of mid-sentence.  Only when the
                # newest single entry alone is taller than the region is it trimmed from its top.
                flat = [row for group in groups for row in group]
                start = 0
                while start < len(groups) - 1 and len(flat) > keep:
                    start += 1
                    flat = [row for group in groups[start:] for row in group]
                if len(flat) > keep:
                    flat = flat[-keep:]
                if flat and not flat[0]['stamp']:
                    flat[0]['stamp'] = flat[0]['entry_ts']
                if flat and not flat[0]['prefix']:
                    flat[0]['prefix'] = flat[0]['entry_prefix']
            if not flat:
                if empty_hint:
                    draw.text((x0, content_y), empty_hint, font=self.font_small, fill=FG_DIM)
            else:
                for row in flat:
                    if row['stamp']:
                        draw.text((x0, content_y), row['stamp'], font=self.font_small,
                                  fill=FG_DIM)
                    if row['prefix']:
                        draw.text((x0 + stamp_w, content_y), row['prefix'], font=font,
                                  fill=row['color'])
                    draw.text((x0 + stamp_w + prefix_w, content_y), row['text'], font=font,
                              fill=row['color'])
                    content_y += line_h
            y += region_h
            if not last:
                draw.line((x0, y - self.gap, x0 + width, y - self.gap), fill=(38, 46, 60))

        thought_groups = collect(self.feed.thoughts, self.font_body,
                                 lambda entry: '', lambda entry: THOUGHT)
        if self.feed.thoughts:
            # make staleness visible instead of silently keeping an old thought on screen
            age = ts_age_seconds(self.feed.thoughts[-1].get('ts', ''))
            if age is not None and age > 120:
                thought_groups.append([{'stamp': '', 'prefix': '', 'entry_ts': '',
                                        'entry_prefix': '',
                                        'text': f'（思考 {int(age)} 秒未更新）',
                                        'color': WARN}])
        action_groups = collect(
            self.feed.actions, self.font_body,
            lambda entry: '> ' if entry.get('kind') == 'action' else '· ',
            lambda entry: (self._action_color(str(entry.get('text', '')))
                           if entry.get('kind') == 'action'
                           else self._result_color(str(entry.get('text', '')))))
        event_groups = collect(self.feed.events, self.font_small,
                               lambda entry: '• ',
                               lambda entry: WARN if entry.get('kind') == 'event' else FG_DIM)

        region_thought = int(avail * 0.50)
        region_action = int(avail * 0.30)
        region_event = max(self.line_event * 2, avail - region_thought - region_action)
        draw_section('思考', THOUGHT, region_thought, thought_groups, self.font_body,
                     self.line_body, '（等待 LLM 指令…）', last=False)
        draw_section('行动', ACCENT, region_action, action_groups, self.font_body,
                     self.line_action, '（暂无动作）', last=False)
        draw_section('事件', WARN, region_event, event_groups, self.font_small,
                     self.line_event, '（暂无事件）', last=True)

        draw.line((x0, footer_y, x0 + width, footer_y), fill=(45, 55, 72))
        draw.text((x0, footer_y + max(2, int(4 * s + 0.5))),
                  f'录制 {int(elapsed // 60):02d}:{int(elapsed % 60):02d}   {frames} 帧',
                  font=self.font_small, fill=FG_DIM)
        self.image = img
        return img


def encode_done(video: Path) -> bool:
    return video.exists() and video.stat().st_size > 0


def _atomic_write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    tmp.replace(path)


def _append_jsonl(path: Path, data: dict) -> None:
    with path.open('a', encoding='utf-8') as f:
        f.write(json.dumps(data, ensure_ascii=False) + '\n')


def parse_segment_list(path: Path, base: Path) -> list[tuple[float, float, Path]]:
    """Parse ffmpeg segment-list CSV: start,end,filename."""
    out: list[tuple[float, float, Path]] = []
    if not path.exists():
        return out
    for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
        parts = line.split(',')
        if len(parts) < 3:
            continue
        try:
            if parts[0].strip().lower().endswith(('.mp4', '.ts', '.mkv', '.mov')):
                name = parts[0].strip()
                start, end = float(parts[1]), float(parts[2])
            else:
                start, end = float(parts[0]), float(parts[1])
                name = ','.join(parts[2:]).strip()
        except ValueError:
            continue
        p = Path(name)
        if not p.is_absolute():
            p = base / p
        out.append((start, end, p))
    return out


# ---------------------------------------------------------------- recording health (pure parts)
def region_luma(img: Image.Image, box: tuple[int, int, int, int] | None = None,
                thumb: tuple[int, int] = HEALTH_THUMB) -> float | None:
    """Average luma (0-255) of an image region, computed on a tiny thumbnail.

    Sampling-based by design: a 48x36 NEAREST thumbnail is enough to tell a black game area from
    a normal frame, and PIL's resize/ImageStat run in C.  Never raises: None means "cannot judge".
    """
    try:
        region = img.crop(box) if box is not None else img
        if region.width <= 0 or region.height <= 0:
            return None
        small = region.resize(thumb, Image.NEAREST).convert('L')
        return round(float(ImageStat.Stat(small).mean[0]), 1)
    except Exception:
        return None


def _black_runs(samples: list[dict], threshold: float) -> list[list[float]]:
    """Consecutive black-sample runs as [first_t, last_t, sample_count] (invalid sample breaks run)."""
    runs: list[list[float]] = []
    current: list[float] | None = None
    for sample in samples:
        t = sample.get('t')
        luma = sample.get('game_luma')
        numeric = isinstance(t, (int, float)) and isinstance(luma, (int, float))
        if numeric and luma < threshold:
            if current is None:
                current = [float(t), float(t), 1.0]
            else:
                current[1] = float(t)
                current[2] += 1.0
        elif current is not None:
            runs.append(current)
            current = None
    if current is not None:
        runs.append(current)
    return runs


def summarize_health(samples: list[dict],
                     black_threshold: float = HEALTH_BLACK_THRESHOLD,
                     min_black_seconds: float = HEALTH_MIN_BLACK_SECONDS,
                     extra_notes: list[str] | None = None) -> dict:
    """Aggregate health samples into the health_summary.json contract (pure function).

    `ok` = the sampler produced usable data and the window was not lost after the first sampled
    frame.  It does NOT mean the game area was healthy: black-screen findings are expressed by
    first/last_frame_black, black_ratio, longest_black_seconds and black_intervals.
    `black_ratio` denominator = samples with a numeric game_luma.  `black_intervals` are the
    first/last *sampled* times of a run, so the true black span can be up to one interval longer.
    """
    rows = [s for s in samples if isinstance(s, dict)]
    total = len(rows)
    valid = [s for s in rows if isinstance(s.get('game_luma'), (int, float))]
    lost = [s for s in rows if s.get('error')]
    first_valid = next((i for i, s in enumerate(rows)
                        if isinstance(s.get('game_luma'), (int, float))), None)
    lost_after_first = (sum(1 for s in rows[first_valid:] if s.get('error'))
                        if first_valid is not None else len(lost))
    black = [s for s in valid if s['game_luma'] < black_threshold]
    runs = _black_runs(rows, black_threshold)
    intervals = [[round(run[0], 1), round(run[1], 1)] for run in runs
                 if (run[1] - run[0]) >= min_black_seconds]
    longest = max((run[1] - run[0] for run in runs), default=0.0)
    panel_values = [s['panel_luma'] for s in black
                    if isinstance(s.get('panel_luma'), (int, float))]
    panel_active: bool | None = None
    if panel_values:
        panel_active = sum(1 for value in panel_values
                           if value >= HEALTH_PANEL_ACTIVE_LUMA) * 2 > len(panel_values)
    first_black: bool | None = None
    last_black: bool | None = None
    if valid:
        first_black = valid[0]['game_luma'] < black_threshold
        last_black = valid[-1]['game_luma'] < black_threshold
    game_area: list[int] | None = None
    for sample in rows:
        area = sample.get('game_area')
        if isinstance(area, (list, tuple)) and len(area) == 4:
            game_area = [int(value) for value in area]
            break
    black_ratio: float | None = None
    if valid:
        black_ratio = round(len(black) / len(valid), 4)
    note_parts = [f'黑屏判据 game_luma<{black_threshold:g}；计入 black_intervals 需连续>='
                  f'{min_black_seconds:g}s；samples={total}, valid_game={len(valid)}, '
                  f'window_lost={len(lost)}；ok 只表示采样有效且首帧后窗口未丢失，'
                  '不代表游戏区正常。']
    if extra_notes:
        note_parts = [str(item) for item in extra_notes if item] + note_parts
    if intervals:
        black_total = sum(end - start for start, end in intervals)
        note_parts.append(f'检测到游戏区持续黑区间 {len(intervals)} 段，共 {black_total:.1f}s'
                          '（区间为采样首末时间，实际可能多至多一个采样间隔）；'
                          '可能是窗口最小化/遮挡，未经独立验证，不据此判定原因。')
    if panel_active and black:
        note_parts.append('黑样本期间 panel_luma 仍有内容，overlay 面板可能在继续更新（仅亮度证据）。')
    if lost:
        note_parts.append(f'窗口丢失/采样失败 {len(lost)} 次（见 health.jsonl 的 error 字段）。')
    return {'ok': bool(first_valid is not None and lost_after_first == 0),
            'samples': total,
            'game_area_rect': game_area,
            'first_frame_black': first_black,
            'last_frame_black': last_black,
            'black_ratio': black_ratio,
            'longest_black_seconds': round(longest, 1),
            'black_intervals': intervals,
            'panel_active_during_black': panel_active,
            'window_lost_samples': len(lost),
            'note': ' '.join(note_parts)}


class HealthRecorder:
    """Best-effort luma sampler: appends health.jsonl while recording, writes the summary on close.

    All file/IO errors are swallowed: health evidence is important but must never kill a clip.
    """

    def __init__(self, out_dir: Path, interval: float = HEALTH_INTERVAL,
                 black_threshold: float = HEALTH_BLACK_THRESHOLD,
                 min_black_seconds: float = HEALTH_MIN_BLACK_SECONDS):
        self.out_dir = Path(out_dir)
        self.path = self.out_dir / 'health.jsonl'
        self.summary_path = self.out_dir / 'health_summary.json'
        self.interval = float(interval)
        self.black_threshold = float(black_threshold)
        self.min_black_seconds = float(min_black_seconds)
        self.samples: list[dict] = []
        self._notes: list[str] = []
        self._handle = None
        self._last_elapsed: float | None = None
        self._pending = 0
        try:
            self.out_dir.mkdir(parents=True, exist_ok=True)
            self._handle = self.path.open('a', encoding='utf-8')
        except OSError:
            self._handle = None

    def add_note(self, text: str) -> None:
        """Add a human-readable note (first-frame window/game-area check) to the summary."""
        if text:
            self._notes.append(str(text))

    def due(self, elapsed: float) -> bool:
        return self._last_elapsed is None or elapsed - self._last_elapsed >= self.interval

    def _record(self, sample: dict) -> None:
        self.samples.append(sample)
        self._last_elapsed = float(sample['t'])
        self._pending += 1
        if self._handle is None:
            return
        try:
            self._handle.write(json.dumps(sample, ensure_ascii=False) + '\n')
            if self._pending >= 10:
                self._handle.flush()
                self._pending = 0
        except (OSError, ValueError):
            pass

    def sample_frame(self, elapsed: float, game_img: Image.Image, panel_img: Image.Image,
                     hwnd, game_area) -> bool:
        """Sample one grab (throttled by `interval`); returns True when a sample was written."""
        if not self.due(elapsed):
            return False
        game_luma = region_luma(game_img)
        panel_luma = region_luma(panel_img)
        sample = {'t': round(float(elapsed), 1), 'game_luma': game_luma,
                  'panel_luma': panel_luma,
                  'hwnd': int(hwnd) if hwnd else None,
                  'game_area': [int(v) for v in game_area] if game_area else None}
        if game_luma is None:
            sample['error'] = 'luma_failed'
        self._record(sample)
        return True

    def sample_lost(self, elapsed: float, reason: str = 'window_lost') -> bool:
        """Record a sample for a missing window / failed grab (null luma + error reason)."""
        if not self.due(elapsed):
            return False
        self._record({'t': round(float(elapsed), 1), 'game_luma': None, 'panel_luma': None,
                      'hwnd': None, 'game_area': None, 'error': str(reason)})
        return True

    def close(self) -> dict:
        if self._handle is not None:
            try:
                self._handle.flush()
            except OSError:
                pass
            try:
                self._handle.close()
            except OSError:
                pass
            self._handle = None
        summary = summarize_health(self.samples, self.black_threshold, self.min_black_seconds,
                                   extra_notes=self._notes)
        try:
            self.summary_path.write_text(json.dumps(summary, ensure_ascii=False), encoding='utf-8')
        except OSError:
            pass
        return summary


def _window_alive(hwnd: int) -> bool:
    try:
        return bool(vcmi_shot.user32.IsWindow(hwnd)) and bool(vcmi_shot.user32.IsWindowVisible(hwnd))
    except Exception:
        return False


def _window_on_screen(hwnd: int) -> bool:
    """True when the window intersects the virtual desktop.

    The legacy product parks VCMI completely outside the desktop.  WGC can return a private
    surface there, but it may stop updating (observed as a static frame and a huge
    source_duplicates count), so ``auto`` keeps PrintWindow for a fully off-screen window and
    uses WGC only for on-screen/VDD placements.
    """
    try:
        wr = wt.RECT()
        if not vcmi_shot.user32.GetWindowRect(hwnd, ctypes.byref(wr)):
            return False
        vx = vcmi_shot.user32.GetSystemMetrics(76)
        vy = vcmi_shot.user32.GetSystemMetrics(77)
        vw = vcmi_shot.user32.GetSystemMetrics(78)
        vh = vcmi_shot.user32.GetSystemMetrics(79)
        return (wr.right > vx and wr.left < vx + vw
                and wr.bottom > vy and wr.top < vy + vh)
    except Exception:
        return False


class _PrefetchedGdi:
    """Overlap one slow PrintWindow with composition/encoding. All GDI objects stay on one thread."""

    def __init__(self, capture, fps):
        self.capture = capture
        self.interval = 1.0 / fps
        self.worker = None
        self.hwnd = None
        self.pending = None
        self.delivered = self.prefetched = self.stale = self.discarded_at_close = 0
        self.max_age_ms = 0.0

    def _read(self, hwnd):
        start = time.perf_counter()
        image = self.capture.grab(hwnd)
        end = time.perf_counter()
        return image, end - start, end

    def grab(self, hwnd):
        if self.hwnd != hwnd:
            self.close()
            self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='legacy-gdi')
            self.hwnd = hwnd
        future, self.pending = self.pending, None
        if future is not None:
            image, duration, ready = future.result()
            if time.perf_counter() - ready > self.interval:
                self.stale += 1
                future = None
            else:
                self.prefetched += 1
        if future is None:
            image, duration, ready = self.worker.submit(self._read, hwnd).result()
        self.delivered += 1
        self.max_age_ms = max(self.max_age_ms, (time.perf_counter() - ready) * 1000)
        # At low target rates speculative captures would age during the recorder's CFR sleep.
        if duration >= self.interval:
            self.pending = self.worker.submit(self._read, hwnd)
        return image

    def close(self):
        if self.worker is None:
            return
        try:
            if self.pending is not None and not self.pending.cancel():
                try:
                    self.pending.result()
                    self.discarded_at_close += 1
                except Exception:
                    # GdiCapture recorded the error and released the surface on its owning thread.
                    pass
            self.worker.submit(self.capture.close).result()
        finally:
            self.worker.shutdown(wait=True)
            self.worker = self.hwnd = self.pending = None

    def report(self):
        stats = self.capture.report()
        stats['prefetch'] = {'delivered': self.delivered, 'prefetched_used': self.prefetched,
                             'discarded_stale': self.stale, 'discarded_at_close': self.discarded_at_close,
                             'max_delivery_age_ms': round(self.max_age_ms, 3)}
        return stats


def main() -> int:
    import cv2
    import numpy as np

    ap = argparse.ArgumentParser()
    ap.add_argument('--dir', required=True, help='bridge state dir (state.json / overlay.jsonl)')
    ap.add_argument('--out', required=True, help='output directory for the video')
    ap.add_argument('--fps', type=int, default=60)
    ap.add_argument('--height', type=int, default=1080, help='canvas height: 768 or 1080 (default 1080)')
    ap.add_argument('--capture', choices=('auto', 'wgc', 'gdi'), default='auto',
                    help='game frame source: auto prefers WGC (Windows Graphics Capture) '
                         'and falls back to PrintWindow; gdi forces the legacy path')
    ap.add_argument('--gdi-bitmap', choices=('compatible', 'dib'),
                    default=os.environ.get('AUTO_HEROS3_LEGACY_GDI_BITMAP', 'compatible'),
                    help='compatible bitmap (default), or reusable DIB with one-frame prefetch '
                         'when capture exceeds the frame interval')
    ap.add_argument('--audio', choices=('auto', 'off', 'required'), default='auto',
                    help='game audio: auto/required capture; off disables it')
    ap.add_argument('--audio-source', choices=('disk', 'loopback'), default='disk',
                    help='disk = VCMI SDL disk sink (no physical playback); loopback = '
                         'per-process WASAPI + endpoint mute (legacy)')
    ap.add_argument('--crf', type=int, default=10, help='x264 CRF; 0 = lossless')
    ap.add_argument('--preset', default='veryfast')
    ap.add_argument('--rollover-seconds', type=float, default=0.0,
                    help='if >0, write time-based video segments (post-muxed with audio); '
                         '0 keeps one video.mp4')
    ap.add_argument('--rollover-max-bytes', type=int, default=1_500_000_000,
                    help='maximum published segment size in decimal bytes; 0 disables the check')
    ap.add_argument('--keep-frames', action='store_true',
                    help='legacy: keep JPEG frames (off by default; streaming only)')
    ap.add_argument('--stop-file', default=None)
    ap.add_argument('--health-interval', type=float, default=HEALTH_INTERVAL,
                    help='seconds between health samples (game/panel luma, see health_summary.json)')
    ap.add_argument('--health-black-threshold', type=float, default=HEALTH_BLACK_THRESHOLD,
                    help='game-area mean luma below this counts as a black frame')
    ap.add_argument('--health-min-black', type=float, default=HEALTH_MIN_BLACK_SECONDS,
                    help='minimum consecutive black seconds counted in black_intervals')
    args = ap.parse_args()
    gdi = vcmi_shot.GdiCapture(args.gdi_bitmap)
    if args.gdi_bitmap == 'dib':
        gdi = _PrefetchedGdi(gdi, args.fps)

    state_dir = Path(args.dir)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    stop_file = Path(args.stop_file) if args.stop_file else out / 'STOP'
    video = out / 'video.mp4'
    height = args.height
    total_w = round(height * 16 / 9)
    if total_w % 2:              # yuv420p needs even dimensions for the raw stream
        total_w += 1
    game_w = round(height * 4 / 3)
    game_w -= game_w % 2
    panel_w = total_w - game_w

    ffmpeg = shutil.which('ffmpeg') or r'C:\Users\Hans\AppData\Local\Microsoft\WinGet\Links\ffmpeg.exe'
    if not Path(ffmpeg).exists():
        (out / 'meta.json').write_text(json.dumps({'ok': False, 'error': 'ffmpeg not found'}))
        return 2
    cmd = [ffmpeg, '-y', '-hide_banner', '-loglevel', 'error',
           '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-s', f'{total_w}x{height}',
           '-r', str(args.fps), '-i', '-',
           '-c:v', 'libx264', '-preset', args.preset, '-crf', str(args.crf),
           '-pix_fmt', 'yuv420p']
    rollover = args.rollover_seconds > 0
    segment_dir = out / 'segments'
    segment_list_file = out / 'segments.csv'
    segment_files: list[Path] = []
    manifest_file = out / 'manifest.json'
    journal_file = out / 'journal.jsonl'
    manifest: dict = {'schema_version': 1, 'kind': 'rollover',
                      'status': 'recording',
                      'rollover_seconds': args.rollover_seconds if rollover else 0,
                      'max_segment_bytes': args.rollover_max_bytes,
                      'segments': [], 'started': time.time()}
    if rollover:
        segment_dir.mkdir(parents=True, exist_ok=True)
        try:
            segment_list_file.unlink()
        except OSError:
            pass
        keyframe_expr = f'expr:gte(t,n_forced*{args.rollover_seconds:g})'
        keyint = max(1, int(round(args.rollover_seconds * args.fps)))
        # ffmpeg's segment muxer only cuts on keyframes.  With a keyframe at every target
        # interval, using half that interval as the segment threshold yields one target-sized
        # group per output (without break_non_keyframes gaps).
        segment_time = max(0.5, args.rollover_seconds / 2.0)
        cmd += ['-force_key_frames', keyframe_expr, '-sc_threshold', '0',
                '-x264-params', f'keyint={keyint}:min-keyint={keyint}:scenecut=0',
                '-g', str(keyint),
                '-f', 'segment', '-segment_time', f'{segment_time:g}',
                '-reset_timestamps', '1', '-segment_format', 'mp4',
                '-segment_list', str(segment_list_file), '-segment_list_type', 'csv',
                str(segment_dir / 'part-%05d.mp4')]
        video = segment_dir / 'part-00000.mp4'
        _atomic_write_json(manifest_file, manifest)
        _append_jsonl(journal_file, {'event': 'recording_started',
                                     'rollover_seconds': args.rollover_seconds,
                                     'max_segment_bytes': args.rollover_max_bytes})
    else:
        cmd += ['-movflags', '+faststart', str(video)]
    encoder_log_path = out / 'encoder.log'
    encoder_log = encoder_log_path.open('w', encoding='utf-8')
    encoder = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                               stderr=encoder_log)
    panel = Panel(panel_w, height, state_dir)
    # The encoder consumes packed RGB. Resize directly into its game region and keep the
    # panel in place between updates. A synchronous write finishes before we reuse the buffer.
    canvas = np.empty((height, total_w, 3), dtype=np.uint8)
    game_region = canvas[:, :game_w]
    data = memoryview(canvas).cast('B')
    panel_image = panel.render(0.0, 0)
    canvas[:, game_w:] = np.asarray(panel_image)

    health = HealthRecorder(out, interval=args.health_interval,
                            black_threshold=args.health_black_threshold,
                            min_black_seconds=args.health_min_black)
    started = time.time()
    capture_started = time.perf_counter()
    stage_timing = {name: {'calls': 0, 'total_ms': 0.0, 'max_ms': 0.0}
                    for name in ('capture', 'panel', 'compose', 'write', 'padding_write')}

    def finish_stage(name: str, since: float) -> None:
        ms = (time.perf_counter() - since) * 1000
        row = stage_timing[name]
        row['calls'] += 1
        row['total_ms'] += ms
        row['max_ms'] = max(row['max_ms'], ms)

    frames = 0
    duplicated = 0
    hwnd = None
    panel_age = 0.0
    missed = 0
    first_frame = True
    wgc: WgcFrameSource | None = None
    last_game: Image.Image | None = None
    last_serial = 0
    source_duplicates = 0
    capture_backend = 'gdi'
    wgc_error = None
    source_errors: list[str] = []
    audio: AudioCaptureSession | None = None
    audio_session: AudioCaptureSession | None = None
    audio_meta = None
    audio_error: str | None = None
    audio_tried = False
    try:
        while not stop_file.exists():
            if hwnd is None:
                if wgc is not None:
                    wgc.close()
                    wgc = None
                if audio is not None:
                    audio.stop()
                    audio = None
                wins = vcmi_shot.find_window()
                hwnd = wins[0][0] if wins else None
                if hwnd is None:
                    # health: a window was expected here; record the missing sample (throttled)
                    health.sample_lost(time.time() - started, 'window_missing')
                    time.sleep(0.2)
                    continue
            if audio is None and not audio_tried and args.audio != 'off' and _window_alive(int(hwnd)):
                audio_tried = True
                try:
                    if args.audio_source == 'disk':
                        audio = DiskAudioSink(Path(args.dir), out, log=print)
                    else:
                        if not audio_binding_available():
                            raise AudioUnavailable('process-audio-capture is not installed')
                        audio = AudioCaptureSession(int(hwnd), out / 'audio.wav',
                                                   log=print)
                    audio_meta = audio.start()
                    audio_session = audio
                except Exception as exc:  # noqa: BLE001
                    audio_error = f'{type(exc).__name__}: {exc}'
                    audio = None
                    if args.audio == 'required':
                        raise
            if wgc is None and args.capture in ('auto', 'wgc') and _window_alive(int(hwnd)):
                if args.capture == 'auto' and not _window_on_screen(int(hwnd)):
                    capture_backend = 'gdi'
                    if not getattr(args, '_offscreen_note', False):
                        health.add_note('window is fully off-screen; auto keeps GDI/PrintWindow')
                        args._offscreen_note = True
                elif not binding_available():
                    if args.capture == 'wgc':
                        raise WgcUnavailable('windows-capture is not installed')
                else:
                    try:
                        cw, ch, _, _ = vcmi_shot.client_geometry(hwnd)
                        candidate = WgcFrameSource(hwnd, (cw, ch))
                        candidate.start()
                        wgc = candidate
                        gdi.close()
                        capture_backend = 'wgc'
                        health.add_note(f'WGC capture active ({cw}x{ch} client)')
                    except Exception as exc:  # noqa: BLE001
                        wgc_error = f'{type(exc).__name__}: {exc}'
                        if args.capture == 'wgc':
                            raise
                        capture_backend = 'gdi'
                        health.add_note(f'WGC unavailable, falling back to GDI: {wgc_error}')
            grab_start = time.perf_counter()
            if wgc is not None:
                item = wgc.latest()
                if item is not None and item.serial != last_serial:
                    last_serial = item.serial
                    last_game = item.image
                    game = item.image
                elif last_game is not None:
                    game = last_game
                    source_duplicates += 1
                else:
                    health.sample_lost(time.time() - started, 'wgc_warmup')
                    time.sleep(0.01)
                    continue
                if not _window_alive(int(hwnd)):
                    health.sample_lost(time.time() - started, 'window_lost')
                    wgc.close()
                    wgc = None
                    hwnd = None
                    continue
            else:
                try:
                    game = gdi.grab(hwnd)
                    last_game = game
                except Exception:
                    gdi.close()
                    hwnd = None
                    health.sample_lost(time.time() - started, 'grab_error')
                    time.sleep(0.2)
                    continue

            finish_stage('capture', grab_start)
            now = time.time()
            if now - panel_age > 0.25:
                panel_start = time.perf_counter()
                panel_image = panel.render(now - started, frames)
                panel_age = now
                canvas[:, game_w:] = np.asarray(panel_image)
                finish_stage('panel', panel_start)
            # health: first-frame window/game-area check, then game/panel luma on a fixed cadence
            if first_frame:
                if game.size != (game_w, height):
                    health.add_note(f'game frame {game.size[0]}x{game.size[1]} scaled to '
                                    f'{game_w}x{height}')
                else:
                    health.add_note(f'first frame {game.size[0]}x{game.size[1]} matches canvas '
                                    'game area')
                first_frame = False
            health.sample_frame(now - started, game, panel_image, hwnd,
                                (0, 0, game_w, height))
            compose_start = time.perf_counter()
            rgb = np.asarray(game)
            if game.size == (game_w, height):
                game_region[:] = rgb
            else:
                cv2.resize(rgb, (game_w, height), dst=game_region, interpolation=cv2.INTER_CUBIC)
            finish_stage('compose', compose_start)
            write_start = time.perf_counter()
            try:
                encoder.stdin.write(data)
            except (BrokenPipeError, ValueError):
                break
            finish_stage('write', write_start)
            frames += 1
            target = capture_started + frames / args.fps
            now = time.perf_counter()
            if now < target:
                time.sleep(target - now)
            else:
                behind = (now - target) * args.fps
                missed += 1
                for _ in range(min(4, int(behind))):
                    write_start = time.perf_counter()
                    try:
                        encoder.stdin.write(data)
                    except (BrokenPipeError, ValueError):
                        break
                    finish_stage('padding_write', write_start)
                    frames += 1
                    duplicated += 1
    finally:
        capture_elapsed = time.perf_counter() - capture_started
        gdi.close()
        # Health evidence is emitted first: it must survive even if the encoder shutdown raises.
        if audio is not None:
            try:
                if isinstance(audio, DiskAudioSink):
                    audio_meta = audio.stop(started)
                else:
                    audio_meta = audio.stop()
            except Exception as exc:  # noqa: BLE001
                audio_error = f'audio stop: {type(exc).__name__}: {exc}'
            audio = None
        if wgc is not None:
            try:
                source_errors = wgc.errors()
                wgc.close()
            except Exception:
                pass
            wgc = None
        try:
            health.close()
        except Exception:
            pass
        try:
            encoder.stdin.close()
        except Exception:
            pass
        encoder_rc = encoder.wait(timeout=300)
        elapsed = time.time() - started
        try:
            encoder_log.close()
        except Exception:
            pass
        encoder_error = None
        if encoder_rc != 0:
            try:
                tail = encoder_log_path.read_text(encoding='utf-8', errors='replace')[-1200:]
            except OSError:
                tail = ''
            encoder_error = f'encoder rc={encoder_rc}: {tail.strip()}'
        # Mix the captured game audio under the already encoded CFR video.  In rollover mode each
        # time segment gets its own raw-PCM slice; keep video-only segments if muxing fails.
        audio_muxed = False
        segments_meta: list[dict] = []
        size_limit_exceeded = False
        if rollover:
            infos = parse_segment_list(segment_list_file, segment_dir)
            for idx, (seg_start, seg_end, seg_path) in enumerate(infos):
                seg_audio_ok = False
                seg_audio_error = None
                if audio_meta is not None and audio_meta.captured and audio_session is not None:
                    av = seg_path.with_name(seg_path.stem + '.av.mp4')
                    try:
                        sm = audio_session.mux_segment_into(seg_path, av, started,
                                                            seg_start, seg_end)
                        seg_audio_error = sm.mix_error
                    except Exception as exc:  # noqa: BLE001
                        seg_audio_error = f'{type(exc).__name__}: {exc}'
                    if seg_audio_error is None and av.exists():
                        try:
                            video_only = seg_path.with_name(seg_path.stem + '-video-only.mp4')
                            seg_path.replace(video_only)
                            av.replace(seg_path)
                            seg_audio_ok = True
                        except OSError as exc:
                            seg_audio_error = f'replace: {exc}'
                            try:
                                av.unlink()
                            except OSError:
                                pass
                    else:
                        try:
                            av.unlink()
                        except OSError:
                            pass
                segments_meta.append({
                    'index': idx, 'start_s': round(seg_start, 3), 'end_s': round(seg_end, 3),
                    'duration_s': round(seg_end - seg_start, 3),
                    'video': str(seg_path), 'audio_muxed': seg_audio_ok,
                    'audio_error': seg_audio_error,
                    'bytes': seg_path.stat().st_size if seg_path.exists() else 0,
                    'size_exceeded': bool(seg_path.exists() and args.rollover_max_bytes > 0
                                          and seg_path.stat().st_size > args.rollover_max_bytes)})
                manifest['segments'] = segments_meta
                _atomic_write_json(manifest_file, manifest)
                _append_jsonl(journal_file, {'event': 'segment_sealed', 'index': idx,
                                             'start_s': round(seg_start, 3),
                                             'end_s': round(seg_end, 3),
                                             'bytes': segments_meta[-1]['bytes'],
                                             'audio_muxed': seg_audio_ok})
            video = infos[0][2] if infos else video
            video_ok = bool(infos) and encoder_rc == 0 and all(
                encode_done(Path(s['video'])) for s in segments_meta)
            size_limit_exceeded = any(s.get('size_exceeded') for s in segments_meta)
            if size_limit_exceeded:
                video_ok = False
            audio_muxed = bool(segments_meta) and all(s['audio_muxed'] for s in segments_meta)
            if args.audio != 'off' and audio_meta is not None and not audio_muxed:
                # Audio was expected: video-only segments must not be reported as an overall PASS.
                video_ok = False
            if not audio_muxed and args.audio != 'off':
                audio_error = next((s['audio_error'] for s in segments_meta
                                    if s['audio_error']), 'segment audio not muxed')
        elif audio_meta is not None and audio_meta.captured and audio_session is not None:
            av = out / 'video.av.mp4'
            try:
                audio_meta = audio_session.mux_into(video, av, started)
            except Exception as exc:  # noqa: BLE001
                audio_meta.mix_error = f'{type(exc).__name__}: {exc}'
            if audio_meta.mix_error is None and av.exists():
                try:
                    video_only = out / 'video-video-only.mp4'
                    video.replace(video_only)
                    av.replace(video)
                    audio_muxed = True
                except OSError as exc:
                    audio_meta.mix_error = f'replace: {exc}'
                    try:
                        av.unlink()
                    except OSError:
                        pass
            else:
                try:
                    av.unlink()
                except OSError:
                    pass
        # The stream is the only artifact: drop legacy frame caches and the STOP marker.
        removed = 0
        if not args.keep_frames:
            for cache in (out / 'frames',):
                if cache.is_dir():
                    removed += len(list(cache.glob('*')))
                    shutil.rmtree(cache, ignore_errors=True)
        try:
            stop_file.unlink()
        except OSError:
            pass
        if rollover:
            manifest['status'] = 'complete' if video_ok else 'partial'
            manifest['finished'] = time.time()
            manifest['segments'] = segments_meta
            _atomic_write_json(manifest_file, manifest)
            _append_jsonl(journal_file, {'event': 'recording_finished',
                                         'status': manifest['status'],
                                         'segments': len(segments_meta)})
        if not rollover:
            video_ok = encode_done(video) and encoder_rc == 0
        meta = {'ok': video_ok, 'encoder_returncode': encoder_rc,
                'encoder_error': encoder_error, 'encoder_log': str(encoder_log_path),
                'rollover_seconds': args.rollover_seconds if rollover else 0,
                'segments': segments_meta,
                'segment_list': str(segment_list_file) if rollover else None,
                'manifest': str(manifest_file) if rollover else None,
                'size_limit_exceeded': bool(size_limit_exceeded),
                'frames': frames, 'fps_target': args.fps,
                'fps_actual': round(frames / elapsed, 2) if elapsed else 0,
                'capture_frames': frames - duplicated,
                'capture_loop_seconds': round(capture_elapsed, 4),
                'capture_fps': round((frames - duplicated) / capture_elapsed, 2) if capture_elapsed else 0,
                'stage_timing': {name: {key: round(value, 3) for key, value in row.items()}
                                 for name, row in stage_timing.items()},
                'gdi_timing': gdi.report(),
                'height': height, 'canvas': f'{total_w}x{height}', 'crf': args.crf,
                'missed_slots': missed, 'duplicated_frames': duplicated,
                'source_duplicates': source_duplicates,
                'capture_backend': capture_backend, 'capture_mode': args.capture,
                'wgc_error': wgc_error, 'wgc_errors': source_errors,
                'dpi_per_monitor_v2': bool(_DPI_PER_MONITOR_V2),
                'audio_source': args.audio_source,
                'audio_muxed': audio_muxed,
                'audio_error': audio_error if audio_meta is None else (audio_meta.mix_error or audio_meta.error),
                'audio': asdict(audio_meta) if audio_meta is not None else None,
                'video': str(video) if video_ok else None,
                'bytes': video.stat().st_size if video.exists() else 0,
                'elapsed': round(elapsed, 1), 'cache_removed': removed,
                'health_file': str(out / 'health.jsonl')}
        _atomic_write_json(out / 'meta.json', meta)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
