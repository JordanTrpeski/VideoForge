"""
render_engine.py
================
Stage 5 — render the approved storyboard and mix of a horror job into the final video.

Input:  job id with an approved storyboard, look settings
Output: output/videos/<job>.mp4             — final video (H.264 + AAC)
        output/videos/<job>_render.json     — settings used, encoder, duration, size, render time
        output/videos/<job>_look.json       — look settings of this video
        output/videos/<job>_stills/         — preview stills + stills.json
        output/videos/<job>_preview_*.mp4   — preview clip, <job>_preview.json describes it
Logs:   logs/render_engine.log

Job statuses:
    visuals_approved -> rendering -> render_review -> render_approved
    On failure the job returns to visuals_approved with error_module/error_message set —
    never 'failed'. There is no captions stage.

How it works: build_timeline turns the storyboard and the look into whole frames. The video is cut
where transitions begin, so every segment can be rendered on its own, several at a time, and joined
without encoding again. Stills and preview clips are ranges of the same timeline and go through the
same filters (range_command), so they look like the final video.

CLI:
    python -m modules.render_engine stills --job 012 [--preset sodium]
    python -m modules.render_engine run --job 012 [--preset sodium] [--encoder fast|best]
    python -m modules.render_engine show --job 012
"""

# 1. Standard library
import argparse
import functools
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

# 2. Third-party libraries
import soundfile as sf
from dotenv import load_dotenv
from PIL import Image, ImageFilter, ImageOps, ImageStat

load_dotenv()

sys.path.insert(0, str(Path(__file__).parent.parent))

# 3. Local modules
from database import get_job, update_job_field, update_job_status
from modules import ambient_engine, mix_engine, storyboard_engine as se
from modules.ffmpeg_renderer import _ffmpeg_bin, _ffprobe_bin
from modules.mix_engine import _load_json, _save_json
from modules.narration_engine import _replace, _run_ffmpeg, mmss
from modules.visual_plan_engine import MOTIONS
from utils.config_loader import load_channel_config
from utils.logger import setup_logger

logger = setup_logger('render_engine')

STATUS_RENDERING = se.RENDERING
STATUS_REVIEW, STATUS_APPROVED = se.LATER
# Statuses a render may start from (rendering = an interrupted run).
STARTABLE = (se.STATUS_APPROVED, STATUS_RENDERING)

TRANSITIONS = ('crossfade', 'cut', 'dip_to_black')
_XFADE = {'crossfade': 'fade', 'dip_to_black': 'fadeblack'}
TWEAKS = ('brightness', 'contrast', 'saturation', 'temperature', 'flicker')
SHOT_KEYS = ('brightness', 'motion', 'speed', 'transition', 'transition_s')
CHANNELS_DIR = Path('channels')
OUTRO_ID = 'outro'
_BT709 = 'setparams=range=tv:colorspace=bt709:color_primaries=bt709:color_trc=bt709'
_TO_YUV = f'scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,{_BT709}'
_LOW_PRIORITY = getattr(subprocess, 'BELOW_NORMAL_PRIORITY_CLASS', 0)   # keeps the computer usable
_look_lock = threading.RLock()

ProgressFn = Callable[[str, int, int], None]


# ─── Paths and saved data ──────────────────────────────────────────────────────

def video_paths(job_id: str, config: dict) -> dict:
    """
    Paths of a job's video files.

    Args:
        job_id: Job id.
        config: Merged channel config.

    Returns:
        dict: {'mp4', 'json', 'look', 'stills', 'preview'}
    """
    base = Path(config['render']['output_dir'])
    return {'mp4': base / f'{job_id}.mp4', 'json': base / f'{job_id}_render.json', 'look': base / f'{job_id}_look.json',
            'stills': base / f'{job_id}_stills', 'preview': base / f'{job_id}_preview.json'}


def load_render(job_id: str, config: dict) -> Optional[dict]:
    """
    Load the details of the last final render, whether or not it still fits the storyboard.

    Args:
        job_id: Job id.
        config: Merged channel config.

    Returns:
        dict | None: Contents of <job>_render.json, None if the video itself is gone.
    """
    data = _load_json(video_paths(job_id, config)['json'])
    return data if data and Path(data['file']).exists() else None


def fits_storyboard(render: Optional[dict], board: Optional[dict]) -> bool:
    """
    Whether a render was made from the current storyboard and mix.

    Args:
        render: Contents of <job>_render.json.
        board: Current storyboard.

    Returns:
        bool: False if either is missing or the storyboard changed since.
    """
    return bool(render and board and render['source'] == _source(board))


def _source(board: dict) -> dict:
    """What identifies the storyboard and mix a render was made from."""
    return {k: board.get(k) for k in ('version', 'updated_at', 'mix_created_at')}


# ─── Look settings ─────────────────────────────────────────────────────────────

def _number(value: object, key: str, config: dict) -> float:
    """Check a number against render.limits, else ValueError."""
    low, high = config['render']['limits'][key]
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"'{key}' must be a number") from None
    if not low <= number <= high:   # also refuses nan
        raise ValueError(f"'{key}' must be between {low} and {high}")
    return int(number) if number.is_integer() else round(number, 4)


def _identity_value(key: str, value: object, config: dict) -> object:
    """Check one channel-locked setting, else ValueError."""
    if key not in config['render']['identity']:
        raise ValueError(f'Unknown setting: {key}')
    if key == 'letterbox':
        if not isinstance(value, bool):
            raise ValueError('Letterbox is on or off')
        return value
    if key == 'transition_type':
        if value not in TRANSITIONS:
            raise ValueError('Unknown transition')
        return value
    return _number(value, key, config)


def load_look(job_id: str, board: dict, config: dict) -> dict:
    """
    Look of a video: its own settings on top of the channel's.

    Args:
        job_id: Job id.
        board: Storyboard; its preset_suggestion is used until the owner picks a preset.
        config: Merged channel config.

    Returns:
        dict: {preset, tweaks, identity (complete), overrides (identity keys set for this video
        only), shots: {shot id: overrides}}
    """
    rc = config['render']
    saved = _load_json(video_paths(job_id, config)['look']) or {}
    preset = next((p for p in (saved.get('preset'), board.get('preset_suggestion')) if p in rc['presets']), rc['default_preset'])
    overrides = {k: v for k, v in (saved.get('identity') or {}).items() if k in rc['identity']}
    # Shot ids are reused by a new plan, so shot settings only count for the storyboard they were made for.
    shots = (saved.get('shots') or {}) if saved.get('board_version') == board['version'] else {}
    return {'preset': preset, 'tweaks': {**rc['tweaks'], **(saved.get('tweaks') or {})},
            'identity': {**rc['identity'], **overrides}, 'overrides': overrides, 'shots': shots}


def _save_look(job_id: str, look: dict, board: dict, config: dict) -> None:
    """Write <job>_look.json (only what differs from the channel is kept for identity settings)."""
    _save_json(video_paths(job_id, config)['look'], {
        'preset': look['preset'], 'tweaks': look['tweaks'], 'identity': look['overrides'], 'shots': look['shots'],
        'board_version': board['version'], 'saved_at': datetime.now().isoformat(timespec='seconds')})


def _open_look(job_id: str, config: dict) -> tuple[dict, dict]:
    """(look, storyboard) if the look may be changed now, else ValueError."""
    if (get_job(job_id) or {}).get('status') != se.STATUS_APPROVED:
        raise ValueError('The look of this video is not open for changes')
    return (load_look(job_id, board := current_board(job_id, config), config), board)


def current_board(job_id: str, config: dict) -> dict:
    """
    Approved storyboard that fits the current mix.

    Args:
        job_id: Job id.
        config: Merged channel config.

    Returns:
        dict: Storyboard.

    Raises:
        ValueError: If there is none.
    """
    board = se.load_storyboard(job_id, config)
    if not board or not board.get('approved'):
        raise ValueError('Approve the storyboard first')
    if not se.fits_mix(board, job_id, config):
        raise ValueError('The mix changed after this storyboard was made')
    return board


def set_grade(job_id: str, body: dict, config: dict) -> dict:
    """
    Save the preset and/or the sliders of this video.

    Args:
        job_id: Job id in visuals_approved.
        body: {preset?, tweaks?: {brightness, contrast, saturation, temperature, flicker}}
        config: Merged channel config.

    Returns:
        dict: The new look.

    Raises:
        ValueError: On a bad value.
    """
    with _look_lock:
        look, board = _open_look(job_id, config)
        if 'preset' in body:
            if body['preset'] not in config['render']['presets']:
                raise ValueError('Unknown preset')
            look['preset'] = body['preset']
        for key, value in (body.get('tweaks') or {}).items():
            if key not in TWEAKS:
                raise ValueError(f'Unknown setting: {key}')
            look['tweaks'][key] = _number(value, key, config)
        _save_look(job_id, look, board, config)
        return look


def set_identity(job_id: str, key: str, value: object, scope: Optional[str], config: dict) -> dict:
    """
    Change a channel-locked setting. The owner has to say how far the change goes.

    Args:
        job_id: Job id in visuals_approved.
        key: Key of render.identity.
        value: New value (ignored for 'reset').
        scope: 'video' (this video only), 'channel' (write the channel default) or 'reset'
               (back to the channel default). None is refused, unless this video already has its
               own value for the key.
        config: Merged channel config; its default is updated for 'channel'.

    Returns:
        dict: The new look.

    Raises:
        PermissionError: If the setting is locked and no scope was given.
        ValueError: On a bad value.
    """
    with _look_lock:
        look, board = _open_look(job_id, config)
        if key not in config['render']['identity']:
            raise ValueError(f'Unknown setting: {key}')
        if scope == 'reset':
            look['overrides'].pop(key, None)
        else:
            value = _identity_value(key, value, config)
            if scope is None and key not in look['overrides']:
                raise PermissionError(f"'{key}' is part of the channel's look. Change it for this video only, or for the channel?")
            if scope == 'channel':
                set_channel_default(key, value, config)
                config['render']['identity'][key] = value
                look['overrides'].pop(key, None)
            elif scope in ('video', None):
                look['overrides'][key] = value
            else:
                raise ValueError('Choose this video or the channel')
        _save_look(job_id, look, board, config)
        logger.info(f'[JOB {job_id}] Look: {key} = {value if scope != "reset" else "channel default"} ({scope or "video"})')
        return load_look(job_id, board, config)


def set_channel_default(key: str, value: object, config: dict) -> None:
    """
    Write one render.identity value to the channel's config.json, leaving the rest of the file as it is.

    Args:
        key: Key of render.identity.
        value: Checked value.
        config: Merged channel config (for the channel's folder name).

    Raises:
        ValueError: If the setting cannot be found in the file.
    """
    path = CHANNELS_DIR / config['_channel']['slug'] / 'config.json'
    with open(path, encoding='utf-8', newline='') as f:
        text = f.read()
    expected = json.loads(text)
    if key not in (expected.get('render') or {}).get('identity', {}):
        raise ValueError(f"'{key}' is not in {path.as_posix()}")
    expected['render']['identity'][key] = value
    start = text.index('"identity"', text.index('"render"'))
    end = text.index('}', start)
    block = re.sub(rf'("{key}"\s*:\s*)("[^"]*"|[^,\s}}]+)', lambda m: m.group(1) + json.dumps(value), text[start:end], count=1)
    text = text[:start] + block + text[end:]
    if json.loads(text) != expected:
        raise ValueError(f'{path.as_posix()} could not be updated safely — change it by hand')
    tmp = path.with_suffix('.json.tmp')
    with open(tmp, 'w', encoding='utf-8', newline='') as f:
        f.write(text)
    _replace(tmp, path)
    logger.info(f'Channel default changed: render.identity.{key} = {value} in {path.as_posix()}')


def set_shot(job_id: str, shot_id: str, body: dict, config: dict) -> dict:
    """
    Save the overrides of one shot. Empty values go back to the storyboard and the video's look.

    Args:
        job_id: Job id in visuals_approved.
        shot_id: e.g. 'b3s2'.
        body: {brightness, motion, speed, transition, transition_s}
        config: Merged channel config.

    Returns:
        dict: The new look.

    Raises:
        ValueError: On a bad value.
    """
    with _look_lock:
        look, board = _open_look(job_id, config)
        if not any(s['id'] == shot_id for s in board['shots']):
            raise ValueError(f'Shot {shot_id} does not exist')
        own = {}
        for key in SHOT_KEYS:
            value = body.get(key)
            if value in (None, ''):
                continue
            if key in ('motion', 'transition'):
                if value not in (MOTIONS if key == 'motion' else TRANSITIONS):
                    raise ValueError(f'Unknown {key}')
                own[key] = value
            else:
                own[key] = _number(value, key, config)
        if own.get('brightness') == 0:
            del own['brightness']
        if own.get('speed') == 1:
            del own['speed']
        look['shots'].pop(shot_id, None)
        if own:
            look['shots'][shot_id] = own
        _save_look(job_id, look, board, config)
        return look


# ─── Timeline in frames ────────────────────────────────────────────────────────

def build_timeline(board: dict, look: dict, config: dict) -> dict:
    """
    Turn storyboard and look into whole frames.

    Every boundary is rounded once from its absolute time, so rounding never adds up over the shots.

    A transition is centred on the shot change. A change next to a black screen is hidden behind
    the black, so the picture never flashes up for a moment, and the cut in and out of black is hard.

    Args:
        board: Storyboard.
        look: Result of load_look.
        config: Merged channel config.

    Returns:
        dict: {fps, total_frames, mix_frames, shots, artifacts, blacks}. Every shot has f0/f1 (its
        own time), v0/v1 (time on screen including transitions), fade_in (frames shared with the
        previous shot) and transition. The outro is the last shot.
    """
    rc, ident = config['render'], look['identity']
    fps = rc['fps']

    def frames(seconds: float) -> int:
        return int(seconds * fps + 0.5)

    mix_frames = frames(board['total_duration_seconds'])
    outro = frames(board['total_duration_seconds'] + ident['outro_seconds']) - mix_frames
    blacks = [{'f0': frames(b['start']), 'f1': frames(b['end'])} for b in board['black_screens']]
    shots = []
    for s in board['shots']:
        own, media = look['shots'].get(s['id'], {}), s['media'] if s['status'] == se.SHOT_OK else None
        shots.append({
            'id': s['id'], 'beat': s['beat_index'], 'kind': media['media'] if media else 'black',
            'file': media['file'] if media else None, 'media_s': (media or {}).get('duration_s'),
            'f0': frames(s['start']), 'f1': frames(s['end']), 'motion': own.get('motion', s['motion']),
            'speed': own.get('speed', 1), 'brightness': own.get('brightness', 0),
            'transition': own.get('transition', ident['transition_type']), 'transition_s': own.get('transition_s')})
    shots[-1]['f1'] = mix_frames
    if outro:
        last = next((s for s in reversed(shots) if s['kind'] != 'black'), shots[-1])
        shots.append({**last, 'id': OUTRO_ID, 'beat': None, 'kind': 'outro' if last['kind'] != 'black' else 'black',
                      'source_kind': last['kind'], 'f0': mix_frames, 'f1': mix_frames + outro, 'motion': 'static', 'speed': 1,
                      'transition': ident['transition_type'], 'transition_s': None})

    snap = frames(rc['black_snap_s'])
    shots[0].update(v0=0, fade_in=0, transition='cut')
    for prev, shot in zip(shots, shots[1:]):
        at = shot['f0']
        near = next((k for k in blacks if k['f0'] - snap <= at <= k['f1'] + snap), None)
        if near and shot['id'] != OUTRO_ID:
            at = min(max(at, near['f0']), near['f1'])
            prev['f1'] = shot['f0'] = at
        seconds = shot['transition_s'] or ident['transition_s' if prev['beat'] == shot['beat'] else 'beat_transition_s']
        length = min(frames(seconds), int(0.9 * min(prev['f1'] - prev['f0'], shot['f1'] - shot['f0'])))
        touches_black = any(at - length // 2 < k['f1'] and k['f0'] < at - length // 2 + length for k in blacks)
        if shot['transition'] == 'cut' or length < 2 or near or touches_black or 'black' in (prev['kind'], shot['kind']):
            shot.update(transition='cut', fade_in=0, v0=at)
        else:
            shot.update(fade_in=length, v0=at - length // 2)
        prev['v1'] = shot['v0'] + shot['fade_in']
    shots[-1]['v1'] = shots[-1]['f1']
    return {'fps': fps, 'total_frames': shots[-1]['f1'], 'mix_frames': mix_frames, 'shots': shots, 'blacks': blacks,
            'artifacts': [{'id': a['id'], 'file': a['file'], 'f0': frames(a['start']), 'f1': frames(a['end'])}
                          for a in board['artifacts']]}


def split_range(timeline: dict, first: int, end: int) -> list[tuple[int, int, int]]:
    """
    Cut a range of frames where the transitions begin, so every piece shows at most two shots.

    Args:
        timeline: Result of build_timeline.
        first: First frame.
        end: Frame after the last one.

    Returns:
        list[tuple]: (index of the shot, first frame, end frame)
    """
    shots, out = timeline['shots'], []
    for n, s in enumerate(shots):
        a = max(first, s['v0'])
        b = min(end, shots[n + 1]['v0'] if n + 1 < len(shots) else timeline['total_frames'])
        if a < b:
            out.append((n, a, b))
    return out


# ─── Brightness and grade ──────────────────────────────────────────────────────

@functools.lru_cache(maxsize=512)
def _luma(file: str, stamp: int) -> float:
    """Average brightness (0-255) of the 16:9 middle of a photo, or of a few frames of a video."""
    if Path(file).suffix.lower() in ('.mp4', '.mov', '.webm'):
        res = subprocess.run([_ffmpeg_bin(), '-v', 'error', '-t', '20', '-i', file, '-an', '-vf',
                              'fps=1/3,scale=64:36:force_original_aspect_ratio=increase:out_range=pc,crop=64:36,format=gray',
                              '-f', 'rawvideo', '-'], capture_output=True)
        if res.returncode or not res.stdout:
            raise RuntimeError(f'{file} cannot be read: {res.stderr.decode(errors="replace")[-200:]}')
        return sum(res.stdout) / len(res.stdout)
    with Image.open(file) as im:
        im.draft('L', (480, 270))
        return ImageStat.Stat(ImageOps.fit(im.convert('L'), (320, 180))).mean[0]


def measure_luma(file: str) -> float:
    """
    Average brightness of a picture or video; measured once per file.

    Args:
        file: Path.

    Returns:
        float: 0 (black) to 255 (white).
    """
    return _luma(file, Path(file).stat().st_mtime_ns)


def match_gain(luma: float, config: dict) -> float:
    """
    Gain that moves a shot's average brightness toward the target.

    Args:
        luma: Result of measure_luma.
        config: Merged channel config.

    Returns:
        float: 1.0 if auto_brightness_match is off.
    """
    rc = config['render']
    if not rc['auto_brightness_match']:
        return 1.0
    low, high = rc['match_gain']
    return min(max((rc['target_luma'] / max(luma, 1)) ** rc['match_strength'], low), high)


def grade_filters(look: dict, gain: float, config: dict) -> str:
    """
    Colour filters of one shot: brightness first, then the preset with this video's tweaks.

    Args:
        look: Result of load_look.
        gain: Brightness factor from match_gain and the shot's own setting.
        config: Merged channel config.

    Returns:
        str: ffmpeg filters that take RGB (gbrp) and give bt709 yuv420p.
    """
    p, t = config['render']['presets'][look['preset']], look['tweaks']
    gain *= p['exposure'] * 2 ** (t['brightness'] / 50)
    channel, value = ('imax', 1 / gain) if gain >= 1 else ('omax', gain)
    kelvin = min(max(p['temperature'] * 2 ** (-t['temperature'] / 50), 1500), 20000)   # a warmer slider means a lower number
    parts = ['colorlevels=' + ':'.join(f'{c}{channel}={value:.4f}' for c in 'rgb'),
             f'colortemperature=temperature={kelvin:.0f}:pl=1']
    if p.get('balance'):
        parts.append('colorbalance=' + ':'.join(f'{k}={v}' for k, v in p['balance'].items()))
    if p.get('curves'):
        parts.append('curves=' + ':'.join(f"{k}='{v}'" for k, v in p['curves'].items()))
    parts += [_TO_YUV, f"eq=contrast={p['contrast'] * (1 + t['contrast'] / 100):.4f}"
                       f":saturation={p['saturation'] * (1 + t['saturation'] / 100):.4f}"]
    return ','.join(parts)


def finish_filters(look: dict, first: int, count: int, timeline: dict, height: int, width: int, config: dict) -> str:
    """
    Filters on the finished picture: tape effects, vignette, flicker, grain, letterbox, black screens.

    Args:
        look: Result of load_look.
        first: First frame of the range, so flicker and black screens continue across segments.
        count: Number of frames.
        timeline: Result of build_timeline.
        height: Picture height; sizes in pixels are meant for 1080 and scaled to it.
        width: Picture width.
        config: Merged channel config.

    Returns:
        str: ffmpeg filters.
    """
    ident, scale = look['identity'], height / 1080
    fx, parts = config['render']['presets'][look['preset']].get('effects') or {}, []
    if fx.get('soften'):
        parts.append(f"gblur=sigma={fx['soften'] * scale:.2f}:planes=1")
    if fx.get('colour_bleed'):
        size = fx['colour_bleed'] * scale
        parts.append(f'gblur=sigma={size:.2f}:planes=6,chromashift=cbh={round(size * 0.6)}:crh={round(size * 0.9)}')
    if ident['vignette']:
        parts.append(f"vignette=angle={ident['vignette'] * 1.2:.3f}")
    if look['tweaks']['flicker']:
        t, amount = f"(t+{first / timeline['fps']:.4f})", look['tweaks']['flicker'] / 100
        # Slow breathing all the time, plus short nervous bursts now and then. Only ever darker.
        parts.append(f"eq=eval=frame:gamma='1-{0.16 * amount:.4f}*(1+sin(1.7*{t})*sin(2.9*{t}+1))"
                     f"-{0.3 * amount:.4f}*gt(sin(0.41*{t})*sin(0.23*{t}+2)\\,0.8)*abs(sin(31*{t}))'")
    if ident['grain']:
        parts.append(f"noise=c0_seed={first + 1}:c0_strength={round(ident['grain'])}:c0_flags=t")
    if fx.get('scanlines'):
        parts.append(f"drawgrid=x=-10:w=iw+20:h={max(2, round(4 * scale))}:t={max(1, round(2 * scale))}:c=black@{fx['scanlines']}")
    if ident['letterbox']:
        bar = _bar(width, height, config)
        parts.append(f'drawbox=y=0:h={bar}:t=fill:c=black,drawbox=y=ih-{bar}:h={bar}:t=fill:c=black')
    for k in timeline['blacks']:
        a, b = max(k['f0'] - first, 0), min(k['f1'] - first, count)
        if a < b:
            parts.append(f"drawbox=t=fill:c=black:enable='between(n,{a},{b - 1})'")
    return ','.join(parts + ['format=yuv420p', _BT709])


def _bar(width: int, height: int, config: dict) -> int:
    """Height of one letterbox bar."""
    return max(0, round((height - width / config['render']['letterbox_ratio']) / 2))


# ─── Filter graph of a range ───────────────────────────────────────────────────

def _move(motion: str, travel: float, offset: int, length: int) -> str:
    """Slow camera move. perspective works with parts of a pixel, so the movement has no steps."""
    if motion == 'static' or travel <= 0:
        return ''
    p = f'((on+{offset})/{max(length, 1)})'
    zoom = {'zoom_in': f'(1+{travel:.5f}*{p})', 'zoom_out': f'(1+{travel:.5f}*(1-{p}))'}.get(motion, f'{1 + travel:.5f}')
    # Where the window sits sideways, in parts of the free space: -1 = far left, 1 = far right.
    side = {'pan_left': f'(1-2*{p})', 'pan_right': f'(2*{p}-1)'}.get(motion, '0')
    middle = f'(W/2+{side}*W/2*(1-1/{zoom}))'
    left, right = f'{middle}-W/2/{zoom}', f'{middle}+W/2/{zoom}'
    top, bottom = f'H/2-H/2/{zoom}', f'H/2+H/2/{zoom}'
    corners = (left, top, right, top, left, bottom, right, bottom)
    names = ('x0', 'y0', 'x1', 'y1', 'x2', 'y2', 'x3', 'y3')
    return 'perspective=' + ':'.join(f"{n}='{c}'" for n, c in zip(names, corners)) + ':interpolation=cubic:eval=frame'


def _travel(shot: dict, look: dict, config: dict, fps: int) -> float:
    """How far a shot zooms or pans, as a part of the picture."""
    mc = config['render']['motion']
    rate = mc['pan_per_10s'] if shot['motion'].startswith('pan') else mc['zoom_per_10s']
    seconds = (shot['v1'] - shot['v0']) / fps
    return min(rate * seconds / 10 * look['identity']['motion_intensity'] * shot['speed'], mc['max_travel'])


def _shot_layer(shot: dict, offset: int, count: int, index: int, prepared: dict, look: dict, size: tuple[int, int],
                config: dict) -> tuple[list[str], str]:
    """
    Input arguments and filters for `count` frames of one shot, starting `offset` frames after it
    comes on screen.
    """
    (w, h), fps = size, config['render']['fps']
    # The cut comes last: the fps filter of some ffmpeg versions drops the last frame it is given.
    end = f'setpts=PTS-STARTPTS,settb=1/{fps},fps={fps},trim=end_frame={count}'
    if shot['kind'] == 'black':
        return ['-f', 'lavfi', '-i', f'color=c=black:s={w}x{h}:r={fps}'], f'[{index}:v]format=yuv420p,{_BT709},{end}'
    ready = prepared[shot['id']]
    grade = grade_filters(look, ready['gain'], config)
    move = _move(shot['motion'], _travel(shot, look, config, fps), offset, shot['v1'] - shot['v0'])
    fit = f'scale={w}:{h}:flags=bicubic,setsar=1'
    if shot['kind'] == 'video':
        start, need = offset / fps, count / fps
        length = ready['seconds']
        loop = start + need > length
        args = ['-stream_loop', '-1', '-i', shot['file']] if loop else ['-ss', f'{start:.4f}', '-i', shot['file']]
        chain = [f'fps={fps}', *([f'trim=start_frame={offset}', 'setpts=PTS-STARTPTS'] if loop else []),
                 'tpad=stop_mode=clone:stop_duration=1',
                 f'scale={w}:{h}:force_original_aspect_ratio=increase:flags=bicubic,crop={w}:{h},setsar=1',
                 'scale=in_color_matrix=bt709', 'format=gbrp', grade, move, end]
    else:
        # A photo is graded once and then repeated, which is much faster than grading every frame.
        args = ['-framerate', str(fps), '-i', ready['file']]
        chain = ['format=gbrp', grade, '' if move else fit, 'loop=loop=-1:size=1', move, fit if move else '', end]
    return args, f'[{index}:v]' + ','.join(c for c in chain if c)


def _artifact_layers(artifact: dict, first: int, end: int, index: int, look: dict, size: tuple[int, int],
                     config: dict) -> tuple[list[str], list[str], str]:
    """Input arguments, filter chains and overlay filters for the part of an artifact inside a range."""
    (w, h), fps, ident = size, config['render']['fps'], look['identity']
    a, b, length = max(first, artifact['f0']), min(end, artifact['f1']), artifact['f1'] - artifact['f0']
    offset, count, fade = a - artifact['f0'], b - a, min(int(ident['artifact_fade_s'] * fps + 0.5), length // 3)
    # The fades run on the artifact's own clock; afterwards the layer is moved to its place in the range.
    clock = f'trim=end_frame={count},setpts=PTS-STARTPTS+{offset}/{fps}/TB'
    fades = (f',fade=t=in:st=0:d={fade / fps:.4f}:alpha=1,fade=t=out:st={(length - fade) / fps:.4f}:d={fade / fps:.4f}:alpha=1'
             if fade else '')
    place = f',setpts=PTS+({a - first}-{offset})/{fps}/TB'
    inner = h - 2 * _bar(w, h, config) if ident['letterbox'] else h
    fit = f'scale={w}:{h}:flags=bicubic:out_color_matrix=bt709:out_range=tv,format=yuva420p' if inner == h else \
        f'scale=-2:{inner}:flags=bicubic:out_color_matrix=bt709:out_range=tv,format=yuva420p,pad={w}:{h}:-1:-1:color=black@0'
    move = _move('zoom_in', ident['artifact_push_in'], offset, length)
    chains = [
        f"color=c=black@{ident['artifact_bg_dim']}:s={w}x{h}:r={fps},format=yuva420p,{clock}{fades}{place}[dim{index}]",
        f"[{index}:v]{fit},loop=loop=-1:size=1{',' + move if move else ''},{clock}{fades}{place}[art{index}]"]
    return (['-framerate', str(fps), '-i', artifact['file']], chains,
            f'[dim{index}]overlay=eof_action=pass,format=yuv420p[mid{index}];[mid{index}][art{index}]overlay=eof_action=pass')


def range_command(timeline: dict, piece: tuple[int, int, int], prepared: dict, look: dict, size: tuple[int, int],
                  config: dict) -> tuple[list[str], str]:
    """
    Inputs and filter graph that show one piece of the timeline.

    Args:
        timeline: Result of build_timeline.
        piece: One row of split_range.
        prepared: Result of prepare_media.
        look: Result of load_look.
        size: (width, height).
        config: Merged channel config.

    Returns:
        tuple: (ffmpeg input arguments, filter graph whose output is [out] with exactly
        end - first frames)
    """
    n, first, end = piece
    shot, fps = timeline['shots'][n], timeline['fps']
    in_fade = first < shot['v0'] + shot['fade_in']
    start = shot['v0'] if in_fade else first      # a transition can only be drawn from its beginning
    args, chain = _shot_layer(shot, start - shot['v0'], end - start, 0, prepared, look, size, config)
    graph, inputs = [f'{chain}[b]'], 1
    if in_fade:
        before = timeline['shots'][n - 1]
        more, chain = _shot_layer(before, start - before['v0'], shot['fade_in'], 1, prepared, look, size, config)
        args, inputs = args + more, 2
        skip = f',trim=start_frame={first - start},setpts=PTS-STARTPTS' if first > start else ''
        graph += [f'{chain}[a]', f"[a][b]xfade=transition={_XFADE[shot['transition']]}:duration={shot['fade_in'] / fps:.4f}:offset=0{skip}[p]"]
    else:
        graph.append('[b]null[p]')
    current = '[p]'
    for a in timeline['artifacts']:
        if a['f0'] < end and first < a['f1']:
            more, chains, overlay = _artifact_layers(a, first, end, inputs, look, size, config)
            args, graph = args + more, graph + chains + [f'{current}{overlay}[o{inputs}]']
            current, inputs = f'[o{inputs}]', inputs + 1
    # The ending is held for as long as needed (-frames:v stops it), so the picture never ends before the sound.
    hold = ',tpad=stop_mode=clone:stop=-1' if end == timeline['total_frames'] else ''
    graph.append(f'{current}{finish_filters(look, first, end - first, timeline, size[1], size[0], config)}{hold}[out]')
    return args, ';'.join(graph)


# ─── Preparing the media ───────────────────────────────────────────────────────

def _probe_seconds(file: str) -> float:
    """Length of a video's picture stream."""
    res = subprocess.run([_ffprobe_bin(), '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=duration:format=duration',
                          '-of', 'json', file], capture_output=True, text=True)
    data = json.loads(res.stdout or '{}')
    seconds = (data.get('streams') or [{}])[0].get('duration') or (data.get('format') or {}).get('duration')
    if not seconds:
        raise RuntimeError(f'{file} cannot be read')
    return float(seconds)


def _prepare_shot(shot: dict, size: tuple[int, int], work: Path, config: dict) -> dict:
    """Scale a photo to the canvas, or look up a video's length; measure the brightness."""
    if not Path(shot['file']).exists():
        raise ValueError(f"The picture of shot {shot['id']} is missing: {shot['file']}")
    rc = config['render']
    gain = match_gain(measure_luma(shot['file']), config) * 2 ** (shot['brightness'] / 50)
    if shot['kind'] == 'video':
        return {'gain': gain, 'seconds': _probe_seconds(shot['file'])}
    source = shot['file']
    if shot['kind'] == 'outro' and shot['source_kind'] == 'video':
        source = str(work / 'outro_frame.png')
        _run_ffmpeg(['-ss', f"{_probe_seconds(shot['file']) / 2:.2f}", '-i', shot['file'], '-frames:v', '1', '-vf',
                     'scale=in_color_matrix=bt709', source])
    grow = rc['photo_upscale'] if shot['kind'] == 'photo' else 1
    canvas = tuple(round(v * grow / 2) * 2 for v in size)
    target = work / f"{shot['id']}.png"
    with Image.open(source) as im:
        im.draft('RGB', (canvas[0] * 2, canvas[1] * 2))
        im = ImageOps.fit(ImageOps.exif_transpose(im).convert('RGB'), canvas, Image.LANCZOS)
        if shot['kind'] == 'outro':
            # Dark and soft, so end screens stay readable on it.
            im = im.filter(ImageFilter.GaussianBlur(rc['outro']['blur_px'] * size[1] / 1080))
            gain *= rc['outro']['brightness']
        im.save(target, compress_level=1)
    return {'gain': gain, 'file': target.as_posix()}


def prepare_media(timeline: dict, pieces: list[tuple[int, int, int]], size: tuple[int, int], work: Path, config: dict) -> dict:
    """
    Get the pictures of all shots in some pieces ready.

    Args:
        timeline: Result of build_timeline.
        pieces: Result of split_range.
        size: (width, height).
        work: Folder for temporary files.
        config: Merged channel config.

    Returns:
        dict: {shot id: {gain, file | seconds}}

    Raises:
        ValueError: If a picture is missing.
    """
    shots, needed = timeline['shots'], set()
    for n, first, _ in pieces:
        needed.add(n)
        if first < shots[n]['v0'] + shots[n]['fade_in']:
            needed.add(n - 1)
    wanted = [shots[n] for n in sorted(needed) if shots[n]['kind'] != 'black']
    with ThreadPoolExecutor(config['render']['parallel_segments']) as pool:
        return dict(zip([s['id'] for s in wanted], pool.map(lambda s: _prepare_shot(s, size, work, config), wanted)))


# ─── Encoders ──────────────────────────────────────────────────────────────────

def _ffmpeg_candidates() -> list[str]:
    """ffmpeg programs to try: the installed one, then the one that comes with imageio-ffmpeg."""
    found = [_ffmpeg_bin()]
    try:
        import imageio_ffmpeg
        found.append(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception as e:
        logger.debug(f'No bundled ffmpeg: {e}')
    return found


@functools.lru_cache(maxsize=16)
def _encoder_problem(ffmpeg: str, codec: str) -> Optional[str]:
    """Encode a few frames to see whether an encoder works here. None = it works."""
    res = subprocess.run([ffmpeg, '-hide_banner', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=gray:s=640x360:r=30',
                          '-frames:v', '3', '-c:v', codec, '-f', 'null', '-'], capture_output=True, text=True, errors='replace')
    return None if res.returncode == 0 else (res.stderr.strip().splitlines() or ['it does not start'])[0].split('] ')[-1]


def pick_encoder(name: str, config: dict) -> dict:
    """
    Find an ffmpeg that can run the wanted encoder; fall back to the CPU if there is none.

    Newer ffmpeg versions need a newer NVIDIA driver, so an older bundled one can still work.

    Args:
        name: Key of render.encoders ('fast' or 'best').
        config: Merged channel config.

    Returns:
        dict: {name, label, codec, args, ffmpeg, note} — note says why another encoder is used.

    Raises:
        ValueError: On an unknown name.
        RuntimeError: If no encoder works.
    """
    encoders, note = config['render']['encoders'], None
    if name not in encoders:
        raise ValueError(f'Unknown encoder: {name}')
    while True:
        enc, problem = encoders[name], None
        for ffmpeg in _ffmpeg_candidates():
            problem = _encoder_problem(ffmpeg, enc['codec'])
            if problem is None:
                # Constant quality with a ceiling: easy pictures stay smaller, grain cannot blow the file up.
                cap = config['render']['max_video_mbps']
                args = [*enc['args'], '-maxrate', f'{cap}M', '-bufsize', f'{cap * 2}M']
                return {'name': name, 'label': enc['label'], 'codec': enc['codec'], 'args': args, 'ffmpeg': ffmpeg, 'note': note}
        if not enc.get('fallback'):
            raise RuntimeError(f"{enc['label']} does not work here: {problem}")
        note = f"{enc['label']} is not available ({problem}), so {encoders[enc['fallback']]['label']} was used"
        logger.warning(note)
        name = enc['fallback']


# ─── Running ffmpeg ────────────────────────────────────────────────────────────

class _Runner:
    """Runs several ffmpeg processes, adds up their progress and stops all of them if one fails."""

    def __init__(self, total: int, progress: Callable[[int, int], None]) -> None:
        self.total, self.progress = total, progress
        self.done: dict = {}
        self.running: set = set()
        self.failed = False
        self.lock = threading.Lock()

    def run(self, key: object, cmd: list[str]) -> None:
        """Run one command; raises RuntimeError on failure."""
        with self.lock:
            if self.failed:
                raise RuntimeError('Stopped because another part failed')
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                    text=True, encoding='utf-8', errors='replace', creationflags=_LOW_PRIORITY)
            self.running.add(proc)
        errors: list[str] = []
        reader = threading.Thread(target=lambda: errors.extend(proc.stderr), daemon=True)
        reader.start()
        for line in proc.stdout:
            if line.startswith('frame='):
                with self.lock:
                    self.done[key] = int(line[6:].strip() or 0)
                    self.progress(min(sum(self.done.values()), self.total), self.total)
        code = proc.wait()
        reader.join()
        with self.lock:
            self.running.discard(proc)
            if code and not self.failed:
                self.failed = True
                for other in self.running:
                    other.kill()
                raise RuntimeError(f"ffmpeg failed: {''.join(errors)[-600:].strip()}")
        if code:
            raise RuntimeError('Stopped because another part failed')


def _render_pieces(timeline: dict, pieces: list, look: dict, size: tuple[int, int], output: Callable[[int], list[str]],
                   ffmpeg: str, work: Path, config: dict, progress: ProgressFn, stage: str) -> dict:
    """
    Render pieces of the timeline at the same time.

    Args:
        timeline: Result of build_timeline.
        pieces: Result of split_range.
        look: Result of load_look.
        size: (width, height).
        output: Gives the output arguments of piece n.
        ffmpeg: Program to use.
        work: Folder for temporary files.
        config: Merged channel config.
        progress: Called with (stage, frames done, frames in all).
        stage: Name for the progress.

    Returns:
        dict: Result of prepare_media.
    """
    progress('Preparing pictures', 0, 0)
    prepared = prepare_media(timeline, pieces, size, work, config)
    runner = _Runner(sum(b - a for _, a, b in pieces), lambda done, total: progress(stage, done, total))
    progress(stage, 0, runner.total)

    def one(n: int) -> None:
        args, graph = range_command(timeline, pieces[n], prepared, look, size, config)
        count = pieces[n][2] - pieces[n][1]
        cmd = [ffmpeg, '-hide_banner', '-v', 'error', '-nostats', '-progress', 'pipe:1', '-y', *args,
               '-filter_complex', graph, '-map', '[out]', '-an', '-frames:v', str(count), *output(n)]
        logger.debug(f'FFMPEG: {subprocess.list2cmdline(cmd)}')
        runner.run(n, cmd)

    with ThreadPoolExecutor(config['render']['parallel_segments']) as pool:
        jobs = [pool.submit(one, n) for n in range(len(pieces))]
    errors = [e for j in jobs if (e := j.exception())]
    if errors:
        raise next((e for e in errors if 'another part' not in str(e)), errors[0])
    return prepared


# ─── Sound ─────────────────────────────────────────────────────────────────────

def build_audio(job_id: str, seconds: float, work: Path, config: dict) -> Path:
    """
    The approved mix, made longer for the outro.

    In the mix the ambient track fades out at the end. With an outro it plays on instead and fades
    out over the outro: a second copy fades in exactly while the first one fades out. Without a
    track the outro is silent.

    Args:
        job_id: Job id.
        seconds: Length of the whole video.
        work: Folder for temporary files.
        config: Merged channel config.

    Returns:
        Path: WAV of exactly that length.
    """
    mix, source = mix_engine.load_mix(job_id, config), mix_engine.mix_paths(job_id, config)['wav']
    length, out, st = sf.info(str(source)).duration, work / 'audio.wav', mix['settings']
    clip = ambient_engine.load_clip(mix['track']['slug'], config) if mix.get('track') else None
    if seconds - length < 0.05 or not clip:
        _run_ffmpeg(['-i', str(source), '-af', f'apad=whole_dur={seconds:.4f},atrim=end={seconds:.4f}', '-c:a', 'pcm_s16le', str(out)])
        return out
    rate = config['mix']['output_sample_rate']
    bed = ambient_engine.clip_paths(clip['slug'], config)['wav']
    if clip['duration_seconds'] < seconds:
        bed = mix_engine.loop_ambient(bed, mix_engine.loop_plan(clip, config), seconds, work)
    # The mix was brought to its final loudness with one gain, so the extra ambient gets the same one.
    level = st['ambient_volume_db'] + mix['loudness']['output_lufs'] - mix['loudness']['input_lufs']
    join = st['fade_out_s']
    start = length - join
    tail = (f'[1:a]aresample={rate},atrim=start={start:.4f}:end={seconds:.4f},asetpts=PTS-STARTPTS,volume={level:.3f}dB'
            + (f',afade=t=in:d={join}' if join else '')
            + f',afade=t=out:st={join:.4f}:d={seconds - length:.4f},adelay={round(start * 1000)}:all=1')
    _run_ffmpeg(['-i', str(source), '-i', str(bed), '-filter_complex',
                 f'[0:a]apad=whole_dur={seconds:.4f}[m];{tail}[t];[m][t]amix=inputs=2:normalize=0:duration=first,atrim=end={seconds:.4f}[o]',
                 '-map', '[o]', '-ar', str(rate), '-c:a', 'pcm_s16le', str(out)])
    return out


def _count_frames(file: Path) -> int:
    """Number of pictures in a video file."""
    res = subprocess.run([_ffprobe_bin(), '-v', 'error', '-select_streams', 'v:0', '-count_packets', '-show_entries',
                          'stream=nb_read_packets', '-of', 'json', str(file)], capture_output=True, text=True)
    return int((json.loads(res.stdout or '{}').get('streams') or [{}])[0].get('nb_read_packets') or 0)


def check_segments(files: list[Path], pieces: list[tuple[int, int, int]], timeline: dict) -> None:
    """
    Make sure every segment has exactly its frames, so no shot can shift the ones after it.

    Args:
        files: Encoded segments.
        pieces: Result of split_range, in the same order.
        timeline: Result of build_timeline.

    Raises:
        RuntimeError: Naming the shots whose segments are wrong.
    """
    wrong = [f"{timeline['shots'][n]['id']} has {got} of {end - first} frames"
             for file, (n, first, end) in zip(files, pieces) if (got := _count_frames(file)) != end - first]
    if wrong:
        raise RuntimeError('The picture would drift from the sound: ' + ', '.join(wrong))


def _join_segments(files: list[Path], audio: Path, audio_start: float, seconds: float, target: Path, work: Path, config: dict) -> None:
    """Join encoded segments without encoding them again and add the sound."""
    listing = work / 'segments.txt'
    listing.write_text(''.join(f"file '{f.name}'\n" for f in files), encoding='utf-8')
    _run_ffmpeg(['-f', 'concat', '-safe', '0', '-i', str(listing), '-ss', f'{audio_start:.4f}', '-t', f'{seconds:.4f}', '-i', str(audio),
                 '-map', '0:v', '-map', '1:a', '-c:v', 'copy', '-c:a', 'aac', '-b:a', config['render']['audio_bitrate'],
                 '-movflags', '+faststart', str(target)])


def check_duration(file: Path, expected_s: float, config: dict) -> dict:
    """
    Compare the picture, the sound and the whole file with the length they must have.

    Args:
        file: Finished MP4.
        expected_s: Mix + outro.
        config: Merged channel config.

    Returns:
        dict: {expected_s, video_s, audio_s, file_s, drift_s, frames}

    Raises:
        RuntimeError: If one of them is off by more than render.max_drift_s.
    """
    res = subprocess.run([_ffprobe_bin(), '-v', 'error', '-count_packets', '-show_entries',
                          'stream=codec_type,duration,nb_read_packets:format=duration', '-of', 'json', str(file)],
                         capture_output=True, text=True)
    data = json.loads(res.stdout or '{}')
    streams = {s['codec_type']: s for s in data.get('streams', [])}
    if not {'video', 'audio'} <= set(streams):
        raise RuntimeError('The finished file has no picture or no sound')
    found = {'video_s': float(streams['video']['duration']), 'audio_s': float(streams['audio']['duration']),
             'file_s': float(data['format']['duration'])}
    drift = max(abs(v - expected_s) for v in found.values())
    limit = config['render']['max_drift_s']
    if drift > limit:
        raise RuntimeError(f"The video does not match the mix: expected {expected_s:.2f}s, got picture {found['video_s']:.2f}s, "
                           f"sound {found['audio_s']:.2f}s, file {found['file_s']:.2f}s (at most {limit}s off is allowed)")
    return {'expected_s': round(expected_s, 3), **{k: round(v, 3) for k, v in found.items()}, 'drift_s': round(drift, 3),
            'frames': int(streams['video']['nb_read_packets'])}


# ─── Previews ──────────────────────────────────────────────────────────────────

def _work_dir(job_id: str, config: dict) -> tempfile.TemporaryDirectory:
    """Temporary folder next to the output, after clearing what an interrupted run of this job left."""
    base = Path(config['render']['output_dir'])
    base.mkdir(parents=True, exist_ok=True)
    for old in base.glob(f'{job_id}_tmp_*'):
        shutil.rmtree(old, ignore_errors=True)
    return tempfile.TemporaryDirectory(dir=base, prefix=f'{job_id}_tmp_', ignore_cleanup_errors=True)


def _setup(job_id: str, config: Optional[dict], preset: Optional[str]) -> tuple[dict, dict, dict, dict]:
    """(config, board, look, timeline) for a job whose storyboard is approved, else ValueError."""
    job = get_job(job_id)
    if not job or job.get('mode') != 'horror':
        raise ValueError(f'Job {job_id} is not a horror job')
    if job['status'] not in STARTABLE:
        raise ValueError('Approve the storyboard first' if job['status'] not in se.LATER else 'Go back to the look panel first')
    config = config or load_channel_config(job.get('channel_id') or 'horror')
    board = current_board(job_id, config)
    look = load_look(job_id, board, config)
    if preset:
        if preset not in config['render']['presets']:
            raise ValueError(f'Unknown preset: {preset}')
        look['preset'] = preset
        _save_look(job_id, look, board, config)
    return config, board, look, build_timeline(board, look, config)


def still_frames(timeline: dict, count: int) -> list[int]:
    """
    Frames for the preview stills: one from every equal part of the video, never a black screen, and
    one of them on an artifact so that its look can be judged too.

    Args:
        timeline: Result of build_timeline.
        count: Number of stills.

    Returns:
        list[int]: Frame numbers in order.
    """
    end = timeline['mix_frames']
    out = [int((n + 0.5) * end / count) for n in range(count)]
    for n, f in enumerate(out):
        black = next((k for k in timeline['blacks'] if k['f0'] <= f < k['f1']), None)
        if black:
            out[n] = min(black['f1'] + timeline['fps'] * 2, end - 1)
    if timeline['artifacts'] and not any(a['f0'] <= f < a['f1'] for a in timeline['artifacts'] for f in out):
        middle, n = min(((a['f0'] + a['f1']) // 2, n) for a in timeline['artifacts'] for n in range(count)
                        if n * end / count <= (a['f0'] + a['f1']) // 2 < (n + 1) * end / count)
        out[n] = middle
    return out


def render_stills(job_id: str, config: Optional[dict] = None, progress: Optional[ProgressFn] = None,
                  preset: Optional[str] = None) -> dict:
    """
    Render single frames spread across the video with the filters of the final render.

    Args:
        job_id: Job id with an approved storyboard.
        config: Optional merged channel config.
        progress: Optional callback (stage, done, total).
        preset: Optional preset to switch this video to first.

    Returns:
        dict: {"success": True, "output_path", "stills"} or {"success": False, "error"}
    """
    started = time.monotonic()
    try:
        config, board, look, timeline = _setup(job_id, config, preset)
        folder = video_paths(job_id, config)['stills']
        logger.info(f"[JOB {job_id}] Preview stills started — preset: {look['preset']}")
        frames = still_frames(timeline, config['render']['preview']['stills'])
        pieces = [split_range(timeline, f, f + 1)[0] for f in frames]
        with _work_dir(job_id, config) as tmp:
            work = Path(tmp)
            _render_pieces(timeline, pieces, look, (board['width'], board['height']),
                           lambda n: ['-q:v', '2', '-update', '1', str(work / f'still_{n + 1}.jpg')], _ffmpeg_bin(), work, config,
                           progress or (lambda *a: None), 'Rendering stills')
            stills = []
            for n, (f, piece) in enumerate(zip(frames, pieces), 1):
                _replace(work / f'still_{n}.jpg', folder / f'still_{n}.jpg')
                stills.append({'n': n, 'time_s': round(f / timeline['fps'], 2), 'shot': timeline['shots'][piece[0]]['id']})
            _save_json(folder / 'stills.json', {'created_at': datetime.now().isoformat(timespec='seconds'), 'look': look,
                                                'source': _source(board), 'stills': stills})
    except Exception as e:
        logger.error(f'[JOB {job_id}] Preview stills failed: {e}', exc_info=True)
        return {'success': False, 'error': str(e)}
    logger.info(f'[JOB {job_id}] {len(stills)} preview stills in {time.monotonic() - started:.1f}s: {folder.as_posix()}')
    return {'success': True, 'output_path': folder.as_posix(), 'stills': stills}


def render_clip(job_id: str, start_s: float, config: Optional[dict] = None, progress: Optional[ProgressFn] = None) -> dict:
    """
    Render a short part of the video in low resolution, with sound.

    Args:
        job_id: Job id with an approved storyboard.
        start_s: Where it starts, in seconds.
        config: Optional merged channel config.
        progress: Optional callback (stage, done, total).

    Returns:
        dict: {"success": True, "output_path", "clip"} or {"success": False, "error"}
    """
    began = time.monotonic()
    try:
        config, board, look, timeline = _setup(job_id, config, None)
        pc, fps, paths = config['render']['preview'], timeline['fps'], video_paths(job_id, config)
        length = min(int(pc['clip_seconds'] * fps), timeline['total_frames'])
        first = min(max(int(float(start_s) * fps + 0.5), 0), timeline['total_frames'] - length)
        size = (round(board['width'] * pc['height'] / board['height'] / 2) * 2, pc['height'])
        encoder = pick_encoder(pc['encoder'], config)
        logger.info(f"[JOB {job_id}] Preview clip started — {mmss(first / fps)}, {encoder['label']}")
        pieces = split_range(timeline, first, first + length)
        with _work_dir(job_id, config) as tmp:
            work = Path(tmp)
            _render_pieces(timeline, pieces, look, size, lambda n: _segment_output(encoder, work / f'seg_{n:03d}.mp4', fps),
                           encoder['ffmpeg'], work, config, progress or (lambda *a: None), 'Rendering the clip')
            audio = build_audio(job_id, timeline['total_frames'] / fps, work, config) \
                if first + length > timeline['mix_frames'] - fps * 21 else mix_engine.mix_paths(job_id, config)['wav']
            _join_segments([work / f'seg_{n:03d}.mp4' for n in range(len(pieces))], audio, first / fps, length / fps,
                           work / 'clip.mp4', work, config)
            check = check_duration(work / 'clip.mp4', length / fps, config)
            # A new name every time: the browser may still have the old clip open.
            target = paths['mp4'].with_name(f"{job_id}_preview_{datetime.now():%H%M%S%f}.mp4")
            _replace(work / 'clip.mp4', target)
        for old in target.parent.glob(f'{job_id}_preview_*.mp4'):
            if old != target:
                try:
                    old.unlink()
                except OSError:
                    logger.debug(f'{old} is still open, removed next time')
        clip = {'created_at': datetime.now().isoformat(timespec='seconds'), 'file': target.as_posix(), 'start_s': round(first / fps, 2),
                'seconds': check['file_s'], 'encoder': encoder['label'], 'note': encoder['note'], 'look': look, 'source': _source(board)}
        _save_json(paths['preview'], clip)
    except Exception as e:
        logger.error(f'[JOB {job_id}] Preview clip failed: {e}', exc_info=True)
        return {'success': False, 'error': str(e)}
    logger.info(f'[JOB {job_id}] Preview clip in {time.monotonic() - began:.1f}s: {target.as_posix()}')
    return {'success': True, 'output_path': target.as_posix(), 'clip': clip}


# ─── Final render ──────────────────────────────────────────────────────────────

def _segment_output(encoder: dict, file: Path, fps: int) -> list[str]:
    """Output arguments of one segment; all segments must be alike, so that they can be joined."""
    return ['-c:v', encoder['codec'], *encoder['args'], '-pix_fmt', 'yuv420p', '-r', str(fps), '-colorspace', 'bt709',
            '-color_primaries', 'bt709', '-color_trc', 'bt709', '-color_range', 'tv', '-video_track_timescale', str(fps * 512), str(file)]


def run_render(job_id: str, encoder_name: str = 'fast', config: Optional[dict] = None, progress: Optional[ProgressFn] = None,
               preset: Optional[str] = None) -> dict:
    """
    Render the final video.

    Everything is built in a temporary folder and moved into place only after the duration check.

    Args:
        job_id: Job id in visuals_approved.
        encoder_name: Key of render.encoders.
        config: Optional merged channel config.
        progress: Optional callback (stage, frames done, frames in all).
        preset: Optional preset to switch this video to first.

    Returns:
        dict: {"success": True, "output_path", "render"} or {"success": False, "error"}
    """
    started, progress = time.monotonic(), progress or (lambda *a: None)
    try:
        config, board, look, timeline = _setup(job_id, config, preset)
        encoder = pick_encoder(encoder_name, config)
    except (ValueError, RuntimeError) as e:
        logger.error(f'[JOB {job_id}] Render not started: {e}')
        if (get_job(job_id) or {}).get('status') == STATUS_RENDERING:   # an interrupted run that cannot be repeated
            update_job_status(job_id, se.STATUS_APPROVED, error_module='render_engine', error_message=str(e))
        return {'success': False, 'error': str(e)}
    fps, total, paths = timeline['fps'], timeline['total_frames'], video_paths(job_id, config)
    logger.info(f"[JOB {job_id}] Render started — topic: '{get_job(job_id)['topic']}', {mmss(total / fps)}, {total} frames, "
                f"preset: {look['preset']}, encoder: {encoder['label']}")
    update_job_status(job_id, STATUS_RENDERING)
    try:
        with _work_dir(job_id, config) as tmp:
            work, pieces = Path(tmp), split_range(timeline, 0, total)
            _render_pieces(timeline, pieces, look, (board['width'], board['height']),
                           lambda n: _segment_output(encoder, work / f'seg_{n:03d}.mp4', fps), encoder['ffmpeg'], work, config,
                           progress, 'Rendering')
            files = [work / f'seg_{n:03d}.mp4' for n in range(len(pieces))]
            check_segments(files, pieces, timeline)
            progress('Adding the sound', 0, 0)
            audio = build_audio(job_id, total / fps, work, config)
            _join_segments(files, audio, 0, total / fps, work / 'final.mp4', work, config)
            expected = board['total_duration_seconds'] + look['identity']['outro_seconds']
            check = check_duration(work / 'final.mp4', expected, config)
            target = paths['mp4']
            try:
                _replace(work / 'final.mp4', target)
            except PermissionError:      # the old video is open in a player: do not lose the new one
                target = target.with_name(f'{job_id}_{datetime.now():%Y%m%d_%H%M%S}.mp4')
                _replace(work / 'final.mp4', target)
                logger.warning(f"[JOB {job_id}] {paths['mp4']} is open in another program, saved as {target}")
        data = {
            'job_id': job_id, 'created_at': datetime.now().isoformat(timespec='seconds'), 'file': target.as_posix(),
            'settings': look, 'preset': config['render']['presets'][look['preset']], 'source': _source(board),
            'width': board['width'], 'height': board['height'], 'fps': fps, 'duration': check, 'segments': len(pieces),
            'size_bytes': target.stat().st_size, 'render_seconds': round(time.monotonic() - started, 1),
            'encoder': {**{k: encoder[k] for k in ('name', 'label', 'codec', 'args', 'note')}, 'requested': encoder_name},
            'approved': None,
        }
        _save_json(paths['json'], data)
    except Exception as e:
        logger.error(f'[JOB {job_id}] Render failed: {e}', exc_info=True)
        if (get_job(job_id) or {}).get('status') != 'archived':
            update_job_status(job_id, se.STATUS_APPROVED, error_module='render_engine', error_message=str(e))
        return {'success': False, 'error': str(e)}
    if (get_job(job_id) or {}).get('status') != 'archived':
        update_job_status(job_id, STATUS_REVIEW)
    logger.info(f"[JOB {job_id}] File created: {target.as_posix()} ({data['size_bytes'] / 1_048_576:.1f} MB)")
    logger.info(f"[JOB {job_id}] Render complete in {data['render_seconds']}s — {check['file_s']}s long, {check['drift_s']}s off, "
                f"{encoder['label']}")
    return {'success': True, 'output_path': target.as_posix(), 'render': data}


def approve_render(job_id: str, config: Optional[dict] = None) -> dict:
    """
    Approve the final video.

    Args:
        job_id: Job id in render_review.
        config: Optional merged channel config.

    Returns:
        dict: {"success": True, "output_path"} or {"success": False, "error"}
    """
    job = get_job(job_id)
    if not job or job['status'] != STATUS_REVIEW:
        return {'success': False, 'error': f'Job {job_id} has no video waiting for approval'}
    config = config or load_channel_config(job.get('channel_id') or 'horror')
    data = load_render(job_id, config)
    if not fits_storyboard(data, se.load_storyboard(job_id, config)):
        return {'success': False, 'error': 'The video is missing or older than the storyboard — render it again'}
    data['approved'] = {'approved_at': datetime.now().isoformat(timespec='seconds')}
    _save_json(video_paths(job_id, config)['json'], data)
    update_job_field(job_id, 'final_video_path', data['file'])
    update_job_status(job_id, STATUS_APPROVED)
    logger.info(f"[JOB {job_id}] Video approved — {data['file']}")
    return {'success': True, 'output_path': data['file']}


def reopen_look(job_id: str) -> dict:
    """
    Back to the look panel. The settings and the rendered video stay.

    Args:
        job_id: Job id in render_review, render_approved, or rendering after an interruption.

    Returns:
        dict: {"success": True} or {"success": False, "error"}
    """
    job = get_job(job_id)
    if not job or job['status'] not in (STATUS_RENDERING, *se.LATER):
        return {'success': False, 'error': f'Job {job_id} has no video to go back from'}
    update_job_status(job_id, se.STATUS_APPROVED)
    logger.info(f'[JOB {job_id}] Back to the look panel')
    return {'success': True}


# ─── CLI ───────────────────────────────────────────────────────────────────────

def main(argv: Optional[list[str]] = None) -> int:
    """
    Command line entry point.

    Args:
        argv: Arguments, or None for sys.argv.

    Returns:
        int: Exit code.
    """
    parser = argparse.ArgumentParser(description='Render the final video of a horror job')
    sub = parser.add_subparsers(dest='command', required=True)
    for name, text in (('run', 'render the final video'), ('stills', 'render the preview stills'), ('show', 'print the last render')):
        cmd = sub.add_parser(name, help=text)
        cmd.add_argument('--job', required=True)
        if name != 'show':
            cmd.add_argument('--preset')
        if name == 'run':
            cmd.add_argument('--encoder', default='fast', choices=('fast', 'best'))
    args = parser.parse_args(argv)
    last = [0.0]

    def progress(stage: str, done: int, total: int) -> None:
        if time.monotonic() - last[0] > 15:
            last[0] = time.monotonic()
            print(f'{stage} {done}/{total}' if total else stage, flush=True)

    if args.command == 'show':
        res = load_render(args.job, load_channel_config((get_job(args.job) or {}).get('channel_id') or 'horror'))
    elif args.command == 'stills':
        res = render_stills(args.job, progress=progress, preset=args.preset)
    else:
        res = run_render(args.job, args.encoder, progress=progress, preset=args.preset)
    print(json.dumps(res, indent=2))
    return 0 if res and res.get('success', True) else 1


if __name__ == '__main__':
    sys.exit(main())
