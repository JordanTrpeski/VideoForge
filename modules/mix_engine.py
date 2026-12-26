"""
mix_engine.py
=============
Stage 3 — mix an approved narration with an ambient track from the library.

Input:  job id of a horror job with an approved narration, mix settings
        (track, volume, ducking, fades, lead-in, tail)
Output: output/audio/<job>_mix.wav / .mp3        — the final audio
        output/audio/<job>_mix.json              — settings, track + licence, loudness, duration
        output/audio/<job>_mix_settings.json     — last settings used, for "Back to editing"
Logs:   logs/mix_engine.log

Job statuses:
    voice_approved -> mixing -> mix_review -> mix_approved
    On failure the job returns to the status it had before, with
    error_module/error_message set — never 'failed'.

The narration files are only read, never changed.

CLI:
    python -m modules.mix_engine run --job 012 [--track slug | --no-ambient]
    python -m modules.mix_engine show --job 012
"""

# 1. Standard library
import argparse
import json
import math
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

# 2. Third-party libraries
import soundfile as sf
from dotenv import load_dotenv

load_dotenv()

sys.path.insert(0, str(Path(__file__).parent.parent))

# 3. Local modules
from database import get_job, update_job_status
from modules import ambient_engine, narration_engine
from modules.narration_engine import _replace, _run_ffmpeg, mmss
from utils.config_loader import load_channel_config
from utils.logger import setup_logger

logger = setup_logger('mix_engine')

STATUS_MIXING = 'mixing'
STATUS_REVIEW = 'mix_review'
STATUS_APPROVED = 'mix_approved'
# Statuses a mix may start from (mixing = an interrupted run).
STARTABLE = (narration_engine.STATUS_APPROVED, STATUS_MIXING, STATUS_REVIEW, STATUS_APPROVED)
# Later statuses from which the mix may be opened again. The storyboard then has to be fitted to the new mix.
REOPENABLE = (STATUS_REVIEW, STATUS_APPROVED, 'storyboard_review', 'visuals_approved',
              'render_review', 'render_approved')

SETTING_KEYS = ('ambient_volume_db', 'duck_db', 'fade_in_s', 'fade_out_s', 'lead_in_s', 'tail_s')


# ─── Paths and saved data ──────────────────────────────────────────────────────

def mix_paths(job_id: str, config: dict) -> dict:
    """
    Paths of a job's mix files.

    Args:
        job_id: Job id.
        config: Merged channel config.

    Returns:
        dict: {'wav', 'mp3', 'json', 'settings'}
    """
    base = Path(config['voice']['output_dir'])
    return {'wav': base / f'{job_id}_mix.wav', 'mp3': base / f'{job_id}_mix.mp3',
            'json': base / f'{job_id}_mix.json', 'settings': base / f'{job_id}_mix_settings.json'}


def _load_json(path: Path) -> Optional[dict]:
    """Read a JSON object, or None if it is missing or damaged."""
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _save_json(path: Path, data: dict) -> None:
    """Write JSON through a temp file, so it is never half written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding='utf-8')
    _replace(tmp, path)


def _narration(job_id: str, config: dict) -> Path:
    """Path of the job's levelled narration WAV."""
    return narration_engine.audio_paths(job_id, config['voice']['output_dir'])['wav']


def load_mix(job_id: str, config: dict) -> Optional[dict]:
    """
    Load the finished mix, if it still belongs to the current narration.

    Args:
        job_id: Job id.
        config: Merged channel config.

    Returns:
        dict | None: Contents of <job>_mix.json.
    """
    paths, narration = mix_paths(job_id, config), _narration(job_id, config)
    data = _load_json(paths['json'])
    if not data or not paths['wav'].exists() or not narration.exists():
        return None
    return data if data.get('narration_stamp') == narration.stat().st_mtime_ns else None


# ─── Settings ──────────────────────────────────────────────────────────────────

def clean_settings(raw: dict, config: dict) -> dict:
    """
    Validate mix settings; missing values come from config['mix'].

    Args:
        raw: Settings from the browser or a file. 'track' is a slug, or '' for no ambient.
        config: Merged channel config.

    Returns:
        dict: track plus every key in SETTING_KEYS.

    Raises:
        ValueError: On a value outside its limits, or a track that is not in the library.
    """
    mc = config['mix']
    out = {'track': str(raw.get('track') or '')}
    if out['track'] and not ambient_engine.load_clip(out['track'], config):
        raise ValueError('That ambient track is not in the library any more — choose another')
    for key in SETTING_KEYS:
        low, high = mc['limits'][key]
        value = raw.get(key)
        try:
            value = float(mc[key] if value in (None, '') else value)
        except (TypeError, ValueError):
            value = math.nan
        if not low <= value <= high:
            raise ValueError(f"{key.replace('_', ' ')} must be between {low} and {high}")
        out[key] = round(value, 2)
    return out


def default_settings(job_id: str, config: dict) -> dict:
    """
    Settings to show in the panel: the job's saved ones, else the config defaults with the
    least recently used track.

    Args:
        job_id: Job id.
        config: Merged channel config.

    Returns:
        dict: Same shape as clean_settings.
    """
    clips = ambient_engine.list_clips(config)['clips']
    pick = ambient_engine.least_recently_used(clips)
    saved = _load_json(mix_paths(job_id, config)['settings'])
    if saved:
        if saved.get('track') and saved['track'] not in [c['slug'] for c in clips]:
            saved['track'] = pick
        try:
            return clean_settings(saved, config)
        except ValueError as e:
            logger.warning(f"[JOB {job_id}] Saved mix settings ignored: {e}")
    return clean_settings({'track': pick}, config)


# ─── Building the mix ──────────────────────────────────────────────────────────

def loop_plan(clip: dict, config: dict) -> dict:
    """
    Which part of a track repeats when it has to loop.

    The fades made at import are left out, otherwise the sound would dip at every repeat
    (the mix has its own fade-in and fade-out). Very short tracks loop whole.

    Args:
        clip: Library sidecar.
        config: Merged channel config.

    Returns:
        dict: {start, length, crossfade} in seconds. Repeats are (length - crossfade) apart.
    """
    want = config['mix']['loop_crossfade_s']
    start = clip.get('fade_in_seconds') or 0
    length = clip['duration_seconds'] - start - (clip.get('fade_out_seconds') or 0)
    if length < max(2 * want, 1):
        start, length = 0, clip['duration_seconds']
    return {'start': start, 'length': round(length, 3), 'crossfade': min(want, round(length / 2, 3))}


def loop_ambient(wav: Path, plan: dict, seconds: float, work: Path) -> Path:
    """
    Repeat part of a track with equal-power crossfades until it covers `seconds`.

    Each pass crossfades the bed with itself, so its length doubles and even a very short
    track needs only a few passes.

    Args:
        wav: Library WAV.
        plan: Result of loop_plan.
        seconds: Length to cover.
        work: Folder for temporary files.

    Returns:
        Path: Looped WAV, at least `seconds` long.
    """
    bed = work / 'loop_0.wav'
    _run_ffmpeg(['-i', str(wav), '-af', f"atrim=start={plan['start']}:duration={plan['length']},asetpts=PTS-STARTPTS",
                 '-c:a', 'pcm_f32le', str(bed)])
    n = 0
    while sf.info(str(bed)).duration < seconds:
        n += 1
        out = work / f'loop_{n}.wav'
        join = f"acrossfade=d={plan['crossfade']}:c1=qsin:c2=qsin" if plan['crossfade'] else 'concat=n=2:v=0:a=1'
        _run_ffmpeg(['-i', str(bed), '-i', str(bed), '-filter_complex', f'[0:a][1:a]{join}[o]',
                     '-map', '[o]', '-c:a', 'pcm_f32le', str(out)])
        bed.unlink()
        bed = out
    return bed


def _duck_filter(duck_db: float, config: dict) -> str:
    """
    Sidechain filter that lowers the bed by about duck_db while the voice is speaking.

    The key is boosted and limited to a steady level first, so every spoken word sits
    the same distance above the threshold and the reduction matches duck_db.
    """
    dc = config['mix']['ducking']
    threshold = 10 ** ((dc['key_level_db'] - duck_db / (1 - 1 / dc['ratio'])) / 20)
    return (f"sidechaincompress=threshold={threshold:.6f}:ratio={dc['ratio']}:attack={dc['attack_ms']}"
            f":release={dc['release_ms']}:knee=1:detection=rms")


def render_mix(narration: Path, clip: Optional[dict], settings: dict, target: Path, work: Path, config: dict) -> float:
    """
    Build the un-levelled mix: lead-in + narration + tail, with the ambient bed under it.

    Args:
        narration: Narration WAV.
        clip: Library sidecar, or None for narration only.
        settings: Result of clean_settings.
        target: Output WAV (stereo float).
        work: Folder for temporary files.
        config: Merged channel config.

    Returns:
        float: Total length in seconds.

    Raises:
        ValueError: If the fades are longer than the mix.
    """
    rate = config['mix']['output_sample_rate']
    total = round(settings['lead_in_s'] + sf.info(str(narration)).duration + settings['tail_s'], 3)
    voice = (f"[0:a]aresample={rate},pan=stereo|c0=c0|c1=c0,adelay={round(settings['lead_in_s'] * 1000)}:all=1,"
             f"apad=whole_dur={total},atrim=end={total}")
    args = ['-i', str(narration)]
    if clip is None:
        graph = f'{voice}[o]'
    else:
        fade_in, fade_out = settings['fade_in_s'], settings['fade_out_s']
        if fade_in + fade_out > total:
            raise ValueError('The ambient fades are longer than the whole mix')
        source = ambient_engine.clip_paths(clip['slug'], config)['wav']
        if clip['duration_seconds'] < total:
            source = loop_ambient(source, loop_plan(clip, config), total, work)
        args += ['-i', str(source)]
        bed = f"[1:a]aresample={rate},atrim=end={total},volume={settings['ambient_volume_db']}dB"
        if fade_in:
            bed += f',afade=t=in:d={fade_in}'
        if fade_out:
            bed += f',afade=t=out:st={total - fade_out:.3f}:d={fade_out}'
        if settings['duck_db']:
            dc = config['mix']['ducking']
            graph = (f"{voice},asplit[v][k0];[k0]volume={dc['key_boost_db']}dB,"
                     f"alimiter=limit={dc['key_limit']}:attack=1:release=50:level=0[k];"
                     f"{bed}[b];[b][k]{_duck_filter(settings['duck_db'], config)}[d];")
        else:
            graph = f'{voice}[v];{bed}[d];'
        graph += f'[v][d]amix=inputs=2:normalize=0:duration=first,atrim=end={total}[o]'
    _run_ffmpeg([*args, '-filter_complex', graph, '-map', '[o]', '-ar', str(rate), '-c:a', 'pcm_f32le', str(target)])
    return total


def level_mix(source: Path, target: Path, config: dict) -> dict:
    """
    Bring the mix to the final loudness with one constant gain (loudnorm in linear mode).

    If peaks would go over the ceiling they are limited first. Otherwise loudnorm would
    switch to its dynamic mode, which rides the level and would undo the fades and ducking.

    Args:
        source: Un-levelled mix.
        target: Output WAV.
        config: Merged channel config.

    Returns:
        dict: {target_lufs, input_lufs, output_lufs, output_true_peak_db, mode}

    Raises:
        RuntimeError: If the mix is silent.
    """
    mc = config['mix']
    goal, ceiling = mc['final_loudness_lufs'], mc['true_peak_db']

    def stats(filters: str, *output: str) -> dict:
        text = _run_ffmpeg(['-i', str(source), '-af', filters, *(output or ('-f', 'null', '-'))])
        return json.loads(text[text.rindex('{'):text.rindex('}') + 1])

    first = m = stats('loudnorm=print_format=json')
    if 'inf' in m['input_i']:
        raise RuntimeError('The mix is silent, so it cannot be levelled')
    limiter = ''
    for _ in range(3):   # limiting lowers the loudness a little, so measure again
        room = ceiling - (goal - float(m['input_i']))
        if float(m['input_tp']) <= room:
            break
        limiter = f'alimiter=limit={10 ** ((room - 0.5) / 20):.5f}:level=0:latency=1,'
        m = stats(f'{limiter}loudnorm=print_format=json')
    lra = min(max(float(m['input_lra']) + 1, 11), 50)
    out = stats(f"{limiter}loudnorm=I={goal}:TP={ceiling}:LRA={lra:.1f}:measured_I={m['input_i']}"
                f":measured_TP={m['input_tp']}:measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}"
                f":linear=true:print_format=json",
                '-ar', str(mc['output_sample_rate']), '-ac', '2', '-c:a', 'pcm_s16le', str(target))
    final = ambient_engine.measure_loudness(target)   # measure the file itself, not loudnorm's own estimate
    if out['normalization_type'] != 'linear':
        logger.warning(f"loudnorm used {out['normalization_type']} mode — the ducking may sound different")
    return {'target_lufs': goal, 'input_lufs': float(first['input_i']), 'output_lufs': round(final['lufs'], 2),
            'output_true_peak_db': round(final['true_peak_db'], 2), 'mode': out['normalization_type']}


def run_mix(job_id: str, raw_settings: Optional[dict] = None, config: Optional[dict] = None) -> dict:
    """
    Lock the mix: save the settings and build the final audio.

    Files are built in a temporary folder and moved into place only on success.

    Args:
        job_id: Job id with an approved narration.
        raw_settings: Mix settings, or None for the saved/default ones.
        config: Optional merged channel config.

    Returns:
        dict: {"success": True, "output_path", "mix"} or {"success": False, "error"}
    """
    started = time.monotonic()
    job = get_job(job_id)
    if not job or job.get('mode') != 'horror':
        return {'success': False, 'error': f'Job {job_id} is not a horror job'}
    if job['status'] not in STARTABLE:
        return {'success': False, 'error': 'Approve the narration first'}
    config = config or load_channel_config(job.get('channel_id') or 'horror')
    paths, narration = mix_paths(job_id, config), _narration(job_id, config)
    try:
        if not narration.exists():
            raise ValueError('The narration file is missing — generate it again')
        settings = clean_settings(raw_settings, config) if raw_settings is not None else default_settings(job_id, config)
        _save_json(paths['settings'], settings)
    except (ValueError, OSError) as e:
        logger.error(f"[JOB {job_id}] Mix setup failed: {e}", exc_info=True)
        return {'success': False, 'error': str(e)}

    previous = job['status']
    if previous == STATUS_MIXING:
        previous = STATUS_REVIEW if load_mix(job_id, config) else narration_engine.STATUS_APPROVED
    logger.info(f"[JOB {job_id}] Mix started — topic: '{job['topic']}', {settings}")
    update_job_status(job_id, STATUS_MIXING)
    try:
        clip = ambient_engine.load_clip(settings['track'], config) if settings['track'] else None
        stamp = narration.stat().st_mtime_ns
        with tempfile.TemporaryDirectory(dir=paths['wav'].parent, prefix=f'{job_id}_mix_') as tmp:
            work = Path(tmp)
            render_mix(narration, clip, settings, work / 'raw.wav', work, config)
            loudness = level_mix(work / 'raw.wav', work / 'mix.wav', config)
            _run_ffmpeg(['-i', str(work / 'mix.wav'), '-c:a', 'libmp3lame', '-b:a', config['mix']['mp3_bitrate'],
                         str(work / 'mix.mp3')])
            length = round(sf.info(str(work / 'mix.wav')).duration, 2)
            data = {
                'job_id': job_id, 'created_at': datetime.now().isoformat(timespec='seconds'), 'settings': settings,
                'track': {k: clip.get(k) for k in ('slug', 'name', 'source', 'licence', 'attribution',
                                                   'attribution_required', 'original_file')} if clip else None,
                'loudness': loudness, 'total_duration_seconds': length,
                'narration_start_seconds': settings['lead_in_s'], 'narration_stamp': stamp,
                'files': {'mix_wav': str(paths['wav']), 'mix_mp3': str(paths['mp3'])}, 'approved': None,
            }
            _replace(work / 'mix.wav', paths['wav'])
            _replace(work / 'mix.mp3', paths['mp3'])
            _save_json(paths['json'], data)
    except Exception as e:
        logger.error(f"[JOB {job_id}] Mix failed: {e}", exc_info=True)
        if (get_job(job_id) or {}).get('status') != 'archived':
            update_job_status(job_id, previous, error_module='mix_engine', error_message=str(e))
        return {'success': False, 'error': str(e)}

    if (get_job(job_id) or {}).get('status') != 'archived':
        update_job_status(job_id, STATUS_REVIEW)
    for p in (paths['wav'], paths['mp3']):
        logger.info(f"[JOB {job_id}] File created: {p} ({p.stat().st_size / 1_048_576:.1f} MB)")
    logger.info(f"[JOB {job_id}] Mix complete in {time.monotonic() - started:.1f}s — {mmss(length)}, "
                f"{loudness['output_lufs']} LUFS, track: {clip['name'] if clip else 'none'}")
    return {'success': True, 'output_path': str(paths['wav']), 'mix': data}


def approve_mix(job_id: str, config: Optional[dict] = None) -> dict:
    """
    Approve the mix and mark its track as used.

    Args:
        job_id: Job id in mix_review.
        config: Optional merged channel config.

    Returns:
        dict: {"success": True, "output_path"} or {"success": False, "error"}
    """
    job = get_job(job_id)
    if not job or job['status'] != STATUS_REVIEW:
        return {'success': False, 'error': f'Job {job_id} has no mix waiting for approval'}
    config = config or load_channel_config(job.get('channel_id') or 'horror')
    data = load_mix(job_id, config)
    if not data:
        return {'success': False, 'error': 'The narration changed after this mix — lock the mix again'}
    now = datetime.now().isoformat(timespec='seconds')
    data['approved'] = {'approved_at': now}
    _save_json(mix_paths(job_id, config)['json'], data)
    if data['track']:
        ambient_engine.mark_used(data['track']['slug'], now, config)
    update_job_status(job_id, STATUS_APPROVED)
    logger.info(f"[JOB {job_id}] Mix approved — {mmss(data['total_duration_seconds'])}")
    return {'success': True, 'output_path': data['files']['mix_wav']}


def reopen_mix(job_id: str) -> dict:
    """
    Back to editing: the settings and the last mix files stay where they are.

    Args:
        job_id: Job id in mix_review or later.

    Returns:
        dict: {"success": True} or {"success": False, "error"}
    """
    job = get_job(job_id)
    if not job or job['status'] not in REOPENABLE:
        return {'success': False, 'error': f'Job {job_id} has no mix to edit'}
    update_job_status(job_id, narration_engine.STATUS_APPROVED)
    logger.info(f"[JOB {job_id}] Mix back to editing")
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
    parser = argparse.ArgumentParser(description='Mix an approved horror narration with an ambient track')
    sub = parser.add_subparsers(dest='command', required=True)
    run = sub.add_parser('run', help='build the final mix')
    run.add_argument('--job', required=True)
    group = run.add_mutually_exclusive_group()
    group.add_argument('--track', help='library slug (default: saved or least recently used)')
    group.add_argument('--no-ambient', action='store_true')
    sub.add_parser('show', help='show the current mix').add_argument('--job', required=True)
    args = parser.parse_args(argv)

    config = load_channel_config((get_job(args.job) or {}).get('channel_id') or 'horror')
    if args.command == 'show':
        print(json.dumps(load_mix(args.job, config), indent=2, ensure_ascii=False))
        return 0
    settings = default_settings(args.job, config)
    if args.no_ambient or args.track:
        settings['track'] = args.track or ''
    res = run_mix(args.job, settings, config)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res['success'] else 1


if __name__ == '__main__':
    sys.exit(main())
