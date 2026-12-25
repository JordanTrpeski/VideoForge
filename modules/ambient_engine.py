"""
ambient_engine.py
=================
Stage 3 — the ambient library: import a local audio file, cut a selection, apply fades,
level it, and store it with its licence details.

Input:  an uploaded audio file (mp3/wav/ogg/flac), a selection and the licence details
Output: assets/music/<slug>.wav   — the levelled clip
        assets/music/<slug>.json  — sidecar: name, source, licence, attribution, original
                                    file name, cut points, duration, created_at, last_used_at
        output/ambient_uploads/   — uploads waiting to be cut (removed on save)
Logs:   logs/ambient_engine.log

Local files only: nothing here downloads audio.
"""

# 1. Standard library
import json
import math
import re
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from datetime import datetime
from pathlib import Path
from typing import BinaryIO, Optional

# 2. Third-party libraries
import numpy as np
from dotenv import load_dotenv

load_dotenv()

sys.path.insert(0, str(Path(__file__).parent.parent))

# 3. Local modules
from modules.ffmpeg_renderer import _ffmpeg_bin
from modules.narration_engine import _replace, _run_ffmpeg
from utils.logger import setup_logger

logger = setup_logger('ambient_engine')

REQUIRED_FIELDS = ('name', 'source', 'licence')
_PEAK_RATE = 8000        # decode rate used for the waveform only
_PEAK_BLOCK = 80         # 10 ms of samples at _PEAK_RATE
_library_lock = threading.Lock()


# ─── Paths ─────────────────────────────────────────────────────────────────────

def clip_paths(slug: str, config: dict) -> Optional[dict]:
    """
    Paths of a library clip.

    Args:
        slug: Clip slug.
        config: Merged channel config.

    Returns:
        dict | None: {'wav', 'json'}, or None if the slug is not a safe name.
    """
    if not re.fullmatch(r'[a-z0-9]+(-[a-z0-9]+)*', slug or ''):
        return None
    base = Path(config['ambient']['library_dir'])
    return {'wav': base / f'{slug}.wav', 'json': base / f'{slug}.json'}


def make_slug(name: str) -> str:
    """Turn a display name into a file-safe slug ('ambient' if nothing usable is left)."""
    ascii_name = unicodedata.normalize('NFKD', name).encode('ascii', 'ignore').decode()
    return re.sub(r'[^a-z0-9]+', '-', ascii_name.lower()).strip('-')[:60].strip('-') or 'ambient'


# ─── Reading audio ─────────────────────────────────────────────────────────────

def analyse(source: Path, points: int) -> dict:
    """
    Decode a file with ffmpeg and measure its exact duration and waveform peaks.

    Args:
        source: Audio file.
        points: Number of peaks to return (fewer for very short files).

    Returns:
        dict: {duration_seconds, peaks: [0..1]}

    Raises:
        RuntimeError: If the file holds no readable audio.
    """
    cmd = [_ffmpeg_bin(), '-v', 'error', '-nostdin', '-i', str(source), '-map', '0:a:0',
           '-ac', '1', '-ar', str(_PEAK_RATE), '-f', 's16le', '-']
    blocks, total, rest = [], 0, b''
    with tempfile.TemporaryFile() as err:
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err) as proc:
            while chunk := proc.stdout.read(1 << 20):
                chunk = rest + chunk
                usable = len(chunk) - len(chunk) % (_PEAK_BLOCK * 2)
                rest = chunk[usable:]
                data = np.abs(np.frombuffer(chunk[:usable], dtype='<i2').astype(np.int32))
                blocks.append(data.reshape(-1, _PEAK_BLOCK).max(axis=1))
                total += len(data)
        err.seek(0)
        detail = err.read().decode('utf-8', 'replace').strip()
    total += len(rest) // 2
    if proc.returncode or not blocks or not sum(len(b) for b in blocks):
        raise RuntimeError(f'No readable audio in this file{": " + detail[-300:] if detail else ""}')
    fine = np.concatenate(blocks)
    edges = np.linspace(0, len(fine), min(points, len(fine)) + 1).astype(int)[:-1]
    peaks = np.maximum.reduceat(fine, edges) / 32768
    return {'duration_seconds': round(total / _PEAK_RATE, 3), 'peaks': [round(float(p), 3) for p in peaks]}


def measure_loudness(source: Path, filters: str = 'anull') -> dict:
    """
    Measure integrated loudness and true peak after a filter chain.

    Args:
        source: Audio file.
        filters: ffmpeg filter chain applied before measuring.

    Returns:
        dict: {'lufs': float, 'true_peak_db': float} (-inf for silence)
    """
    text = _run_ffmpeg(['-i', str(source), '-map', '0:a:0', '-af',
                        f'{filters},loudnorm=print_format=json', '-f', 'null', '-'])
    stats = json.loads(text[text.rindex('{'):text.rindex('}') + 1])
    return {'lufs': float(stats['input_i']), 'true_peak_db': float(stats['input_tp'])}


# ─── Uploads ───────────────────────────────────────────────────────────────────

def load_upload(upload_id: str, config: dict) -> Optional[dict]:
    """
    Load a waiting upload.

    Args:
        upload_id: Id returned by save_upload.
        config: Merged channel config.

    Returns:
        dict | None: Upload record with 'path', or None if unknown.
    """
    if not re.fullmatch(r'[0-9a-f]{32}', upload_id or ''):
        return None
    base = Path(config['ambient']['upload_dir'])
    try:
        record = json.loads((base / f'{upload_id}.json').read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return None
    record['path'] = base / record['file']
    return record if record['path'].exists() else None


def _purge_uploads(config: dict) -> None:
    """Remove uploads that were never saved and are older than upload_keep_hours."""
    base = Path(config['ambient']['upload_dir'])
    cutoff = time.time() - config['ambient']['upload_keep_hours'] * 3600
    for path in base.glob('*'):
        if re.fullmatch(r'[0-9a-f]{32}\.\w+', path.name) and path.stat().st_mtime < cutoff:
            try:
                path.unlink()
            except OSError as e:
                logger.warning(f"Could not remove old upload {path.name}: {e}")


def save_upload(stream: BinaryIO, original_name: str, config: dict) -> dict:
    """
    Store an uploaded file and compute its duration and waveform.

    Args:
        stream: The uploaded data.
        original_name: File name on the owner's computer.
        config: Merged channel config.

    Returns:
        dict: {success, upload_id, original_name, duration_seconds, peaks} or {success, error}
    """
    ac = config['ambient']
    name = re.split(r'[\\/]', original_name or '')[-1]
    ext = Path(name).suffix.lower().lstrip('.')
    if ext not in ac['formats']:
        return {'success': False, 'error': f"Use one of these file types: {', '.join(ac['formats'])}"}
    base = Path(ac['upload_dir'])
    base.mkdir(parents=True, exist_ok=True)
    _purge_uploads(config)
    upload_id = uuid.uuid4().hex
    path = base / f'{upload_id}.{ext}'
    start = time.time()
    try:
        with open(path, 'wb') as f:
            while chunk := stream.read(1 << 20):
                f.write(chunk)
        info = analyse(path, ac['waveform_points'])
        if info['duration_seconds'] < ac['min_clip_seconds']:
            raise RuntimeError(f"The file is shorter than {ac['min_clip_seconds']} seconds")
        record = {'file': path.name, 'original_name': name, **info}
        (base / f'{upload_id}.json').write_text(json.dumps(record), encoding='utf-8')
    except Exception as e:
        logger.error(f"Import failed for {name}: {e}", exc_info=True)
        path.unlink(missing_ok=True)
        return {'success': False, 'error': str(e)}
    logger.info(f"File created: {path} ({path.stat().st_size / 1e6:.1f} MB) — {name}, "
                f"{info['duration_seconds']}s, analysed in {time.time() - start:.1f}s")
    return {'success': True, 'upload_id': upload_id, 'original_name': name, **info}


# ─── Saving a clip ─────────────────────────────────────────────────────────────

def clean_metadata(raw: dict) -> dict:
    """
    Validate the licence details of a clip.

    Args:
        raw: name, source, licence, attribution, attribution_required.

    Returns:
        dict: Cleaned values.

    Raises:
        ValueError: If a required field is empty, or attribution is required but missing.
    """
    out = {k: ' '.join(str(raw.get(k) or '').split()) for k in REQUIRED_FIELDS}
    missing = [k for k in REQUIRED_FIELDS if not out[k]]
    if missing:
        raise ValueError(f"Fill in: {', '.join(missing)}")
    out['attribution'] = str(raw.get('attribution') or '').strip()
    out['attribution_required'] = raw.get('attribution_required') is True
    if out['attribution_required'] and not out['attribution']:
        raise ValueError('Attribution is required for this track, so fill in the attribution text')
    return out


def clean_selection(raw: dict, duration: float, config: dict) -> dict:
    """
    Validate the cut points and fades.

    Args:
        raw: start_seconds, end_seconds, fade_in_seconds, fade_out_seconds.
        duration: Length of the uploaded file.
        config: Merged channel config.

    Returns:
        dict: The four values as floats.

    Raises:
        ValueError: If a value is not a number or does not fit the file.
    """
    out = {}
    for key in ('start_seconds', 'end_seconds', 'fade_in_seconds', 'fade_out_seconds'):
        try:
            out[key] = round(float(raw.get(key)), 3)
        except (TypeError, ValueError):
            out[key] = math.nan
        if not math.isfinite(out[key]) or out[key] < 0:
            raise ValueError(f"{key.replace('_', ' ')} must be a number, 0 or more")
    out['end_seconds'] = min(out['end_seconds'], duration) if out['end_seconds'] < duration + 0.1 else out['end_seconds']
    length = out['end_seconds'] - out['start_seconds']
    if out['end_seconds'] > duration:
        raise ValueError(f'The selection ends after the file does ({duration:.1f}s)')
    if length < config['ambient']['min_clip_seconds']:
        raise ValueError(f"Select at least {config['ambient']['min_clip_seconds']} seconds")
    if out['fade_in_seconds'] + out['fade_out_seconds'] > length:
        raise ValueError('The fades are longer than the selection')
    return out


def _render_clip(source: Path, target: Path, sel: dict, config: dict) -> dict:
    """
    Cut, fade and level a selection with one constant gain (a limiter only catches peaks).

    Args:
        source: Uploaded file.
        target: Output WAV.
        sel: Result of clean_selection.
        config: Merged channel config.

    Returns:
        dict: {target_lufs, input_lufs, output_lufs, output_true_peak_db}
    """
    ac = config['ambient']
    length = sel['end_seconds'] - sel['start_seconds']
    chain = [f"atrim=start={sel['start_seconds']}:end={sel['end_seconds']}", 'asetpts=PTS-STARTPTS']
    if sel['fade_in_seconds']:
        chain.append(f"afade=t=in:d={sel['fade_in_seconds']}")
    if sel['fade_out_seconds']:
        chain.append(f"afade=t=out:st={length - sel['fade_out_seconds']:.3f}:d={sel['fade_out_seconds']}")
    before = measure_loudness(source, ','.join(chain))
    if not math.isfinite(before['lufs']):
        raise RuntimeError('The selection is silent, so it cannot be levelled')
    gain = ac['loudness_lufs'] - before['lufs']
    chain.append(f'volume={gain:.3f}dB')
    if before['true_peak_db'] + gain > ac['true_peak_db']:
        chain.append(f"alimiter=limit={10 ** (ac['true_peak_db'] / 20):.4f}:level=0:latency=1")
    _run_ffmpeg(['-i', str(source), '-map', '0:a:0', '-map_metadata', '-1', '-af', ','.join(chain),
                 '-ar', str(ac['output_sample_rate']), '-ac', '2', '-c:a', 'pcm_s16le', str(target)])
    after = measure_loudness(target)
    return {'target_lufs': ac['loudness_lufs'], 'input_lufs': round(before['lufs'], 2),
            'output_lufs': round(after['lufs'], 2), 'output_true_peak_db': round(after['true_peak_db'], 2)}


def _write_sidecar(path: Path, data: dict) -> None:
    """Write a sidecar JSON through a temp file, so it is never half written."""
    tmp = path.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding='utf-8')
    _replace(tmp, path)


def save_clip(upload_id: str, raw: dict, config: dict) -> dict:
    """
    Cut the selection from an upload and add it to the library.

    Args:
        upload_id: Id returned by save_upload.
        raw: Selection, fades and licence details from the browser.
        config: Merged channel config.

    Returns:
        dict: {success, slug, output_path, clip} or {success, error}
    """
    upload = load_upload(upload_id, config)
    if not upload:
        return {'success': False, 'error': 'The uploaded file is no longer there — choose it again'}
    start = time.time()
    try:
        meta = clean_metadata(raw)
        sel = clean_selection(raw, upload['duration_seconds'], config)
        library = Path(config['ambient']['library_dir'])
        library.mkdir(parents=True, exist_ok=True)
        logger.info(f"Saving ambient clip '{meta['name']}' — {sel} from {upload['original_name']}")
        with tempfile.TemporaryDirectory(dir=config['ambient']['upload_dir'], prefix='cut_') as work:
            wav = Path(work) / 'clip.wav'
            loudness = _render_clip(upload['path'], wav, sel, config)
            info = analyse(wav, config['ambient']['waveform_points'])
            clip = {**meta, 'original_file': upload['original_name'], **sel,
                    'duration_seconds': info['duration_seconds'], 'loudness': loudness, 'peaks': info['peaks'],
                    'created_at': datetime.now().isoformat(timespec='seconds'), 'last_used_at': None}
            with _library_lock:
                base = slug = make_slug(meta['name'])
                n = 2
                while any(p.exists() for p in clip_paths(slug, config).values()):
                    slug, n = f'{base}-{n}', n + 1
                paths = clip_paths(slug, config)
                clip = {'slug': slug, **clip}
                _replace(wav, paths['wav'])
                _write_sidecar(paths['json'], clip)
    except ValueError as e:
        logger.warning(f"Ambient clip from {upload['original_name']} not saved: {e}")
        return {'success': False, 'error': str(e)}
    except Exception as e:
        logger.error(f"Could not save ambient clip: {e}", exc_info=True)
        return {'success': False, 'error': str(e)}
    for path in (upload['path'], upload['path'].with_suffix('.json')):
        try:
            path.unlink(missing_ok=True)
        except OSError as e:   # still open in the browser; _purge_uploads removes it later
            logger.warning(f"Upload {path.name} left for later clean-up: {e}")
    logger.info(f"File created: {paths['wav']} ({paths['wav'].stat().st_size / 1e6:.1f} MB) — "
                f"{clip['duration_seconds']}s, {loudness['output_lufs']} LUFS, {time.time() - start:.1f}s")
    return {'success': True, 'slug': slug, 'output_path': str(paths['wav']), 'clip': clip}


# ─── Library ───────────────────────────────────────────────────────────────────

def load_clip(slug: str, config: dict) -> Optional[dict]:
    """
    Load one library clip.

    Args:
        slug: Clip slug.
        config: Merged channel config.

    Returns:
        dict | None: Sidecar contents, or None if the audio or a valid sidecar is missing.
    """
    paths = clip_paths(slug, config)
    if not paths or not paths['wav'].exists():
        return None
    try:
        clip = json.loads(paths['json'].read_text(encoding='utf-8'))
        if any(not clip.get(k) for k in (*REQUIRED_FIELDS, 'duration_seconds')):
            return None
    except (OSError, AttributeError, json.JSONDecodeError):
        return None
    return {**clip, 'slug': slug}


def list_clips(config: dict) -> dict:
    """
    List the library.

    Args:
        config: Merged channel config.

    Returns:
        dict: {'clips': newest first, 'ignored': WAV names without a valid sidecar}
    """
    clips, ignored = [], []
    for wav in sorted(Path(config['ambient']['library_dir']).glob('*.wav')):
        clip = load_clip(wav.stem, config)
        clips.append(clip) if clip else ignored.append(wav.name)
    clips.sort(key=lambda c: c.get('created_at') or '', reverse=True)
    return {'clips': clips, 'ignored': ignored}


def least_recently_used(clips: list[dict]) -> str:
    """
    Suggest the next track: never-used ones first (oldest import first), then the one whose
    last use is longest ago.

    Args:
        clips: Clips from list_clips.

    Returns:
        str: Slug, or '' if the library is empty.
    """
    if not clips:
        return ''
    return min(clips, key=lambda c: (c.get('last_used_at') or '', c.get('created_at') or '', c['slug']))['slug']


def mark_used(slug: str, when: str, config: dict) -> None:
    """
    Store when a track was last used in an approved mix. A deleted track is skipped.

    Args:
        slug: Clip slug.
        when: ISO timestamp.
        config: Merged channel config.

    Returns:
        None
    """
    with _library_lock:
        clip = load_clip(slug, config)
        if not clip:
            logger.warning(f"Ambient clip {slug} is not in the library any more — last use not saved")
            return
        clip['last_used_at'] = when
        _write_sidecar(clip_paths(slug, config)['json'], clip)


def update_clip(slug: str, raw: dict, config: dict) -> dict:
    """
    Edit a clip's licence details. The slug and audio stay the same.

    Args:
        slug: Clip slug.
        raw: New name, source, licence, attribution, attribution_required.
        config: Merged channel config.

    Returns:
        dict: {success, clip} or {success, error}
    """
    with _library_lock:
        clip = load_clip(slug, config)
        if not clip:
            return {'success': False, 'error': 'That track is not in the library'}
        try:
            clip.update(clean_metadata(raw))
            _write_sidecar(clip_paths(slug, config)['json'], clip)
        except (ValueError, OSError) as e:
            return {'success': False, 'error': str(e)}
    logger.info(f"Ambient clip {slug} updated")
    return {'success': True, 'clip': clip}


def delete_clip(slug: str, config: dict) -> dict:
    """
    Permanently delete a clip (audio first, so a failure leaves it intact).

    Args:
        slug: Clip slug.
        config: Merged channel config.

    Returns:
        dict: {success} or {success, error}
    """
    with _library_lock:
        if not load_clip(slug, config):
            return {'success': False, 'error': 'That track is not in the library'}
        paths = clip_paths(slug, config)
        for attempt in range(6):
            try:
                paths['wav'].unlink()
                break
            except PermissionError:
                if attempt == 5:
                    return {'success': False, 'error': 'The track is still playing somewhere. Stop it and try again.'}
                time.sleep(0.5)
        paths['json'].unlink(missing_ok=True)
    logger.info(f"Ambient clip {slug} deleted")
    return {'success': True}
