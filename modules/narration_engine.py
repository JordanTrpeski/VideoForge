"""
narration_engine.py
===================
Stage 2 — turn an APPROVED horror script into narration audio, one file per beat,
using the local Kokoro voice from modules/voice_engine.py.

Input:  job id of a horror job with an approved script, voice settings
        (voice, speed, paragraph pause, beat pause)
Output: output/audio/<job>/beat_NN.wav   — clean, un-levelled voice, one per beat
        output/audio/<job>_narration.wav — all beats joined, levelled (voice only)
        output/audio/<job>_narration.mp3 — same, for playback
        output/audio/<job>_voice.json    — settings, per-beat timings, checks
        output/audio/<job>_v1/ ...       — earlier versions, kept on regenerate-all
Logs:   logs/narration_engine.log

Job statuses:
    script_approved -> voicing -> voice_review -> voice_approved
    On failure the job returns to the status it had before, with
    error_module/error_message set — never 'failed'.

The narration contains the voice only. Music and ducking belong to the later audio
mix stage, which can use start_seconds/duration_seconds per beat from voice.json.

CLI:
    python -m modules.narration_engine run --job 012 [--voice am_michael] [--speed 1.0]
    python -m modules.narration_engine beat --job 012 --beat 4 [--speed 0.95]
    python -m modules.narration_engine show --job 012
"""

# 1. Standard library
import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

# 2. Third-party libraries
import numpy as np
import soundfile as sf
from dotenv import load_dotenv

load_dotenv()

sys.path.insert(0, str(Path(__file__).parent.parent))

# 3. Local modules
from database import get_job, update_job_field, update_job_status
from modules import blueprint_engine, voice_engine, write_engine
from modules.ffmpeg_renderer import _ffmpeg_bin
from utils.config_loader import load_channel_config
from utils.logger import setup_logger
from utils.usage_tracker import track

logger = setup_logger('narration_engine')

STATUS_VOICING = 'voicing'
STATUS_REVIEW = 'voice_review'
STATUS_APPROVED = 'voice_approved'
# Statuses a voice run may start from (voicing = an interrupted run).
# Re-voicing after the mix sends the job back to voice_review, so it must be mixed again.
STARTABLE = (write_engine.STATUS_APPROVED, STATUS_VOICING, STATUS_REVIEW, STATUS_APPROVED,
             'mix_review', 'mix_approved', 'storyboard_review', 'visuals_approved', 'render_review', 'render_approved')

SAMPLE_RATE = voice_engine.KOKORO_SAMPLE_RATE
_ACCENTS = {'a': 'American', 'b': 'British', 'e': 'Spanish', 'f': 'French', 'h': 'Hindi',
            'i': 'Italian', 'j': 'Japanese', 'p': 'Portuguese', 'z': 'Chinese'}

ProgressFn = Callable[[int, int], None]


# ─── Paths and loading ─────────────────────────────────────────────────────────

def audio_paths(job_id: str, output_dir: str) -> dict:
    """
    All output paths for a job's narration.

    Args:
        job_id: Job id.
        output_dir: Audio directory (voice.output_dir).

    Returns:
        dict: {beats (dir), wav, mp3, json, preview} as Path objects.
    """
    base = Path(output_dir)
    return {'beats': base / job_id, 'wav': base / f'{job_id}_narration.wav',
            'mp3': base / f'{job_id}_narration.mp3', 'json': base / f'{job_id}_voice.json',
            'preview': base / 'previews' / f'{job_id}.wav'}


def beat_file(index: int) -> str:
    """File name of a beat's audio, e.g. beat_04.wav."""
    return f'beat_{index:02d}.wav'


def load_voice_data(job_id: str, output_dir: str) -> Optional[dict]:
    """
    Load <job>_voice.json.

    Args:
        job_id: Job id.
        output_dir: Audio directory.

    Returns:
        dict | None: Saved voice data, or None if missing/unreadable.
    """
    path = audio_paths(job_id, output_dir)['json']
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as e:
        logger.error(f"[JOB {job_id}] Could not read {path}: {e}", exc_info=True)
        return None


def list_versions(job_id: str, output_dir: str) -> list[Path]:
    """
    Folders holding earlier narration versions, oldest first.

    Args:
        job_id: Job id.
        output_dir: Audio directory.

    Returns:
        list[Path]: <job>_v1, <job>_v2 ... that exist.
    """
    found = []
    for p in Path(output_dir).glob(f'{job_id}_v*'):
        m = re.fullmatch(re.escape(job_id) + r'_v(\d+)', p.name)
        if m and p.is_dir():
            found.append((int(m.group(1)), p))
    return [p for _, p in sorted(found)]


# ─── Voices and settings ───────────────────────────────────────────────────────

def voice_catalogue(config: dict) -> dict:
    """
    Voices for the dropdown: configured favourites first, then every other Kokoro voice.

    Args:
        config: Merged channel config.

    Returns:
        dict: {'favourites': [{id, label}], 'others': [{group, voices: [{id, label}]}]}
    """
    names = {'f': 'female', 'm': 'male'}
    favs = [{'id': f['id'], 'label': f"{f['label']} ({names.get(f['gender'], f['gender'])})"}
            for f in config['voice'].get('favourites', [])]
    fav_ids = {f['id'] for f in favs}
    groups: dict = {}
    for v in voice_engine.KOKORO_VOICES:
        if v not in fav_ids:
            label = f"{v.split('_', 1)[1].title()} ({names[v[1]]})"
            groups.setdefault(_ACCENTS[v[0]], []).append({'id': v, 'label': label})
    return {'favourites': favs, 'others': [{'group': g, 'voices': vs} for g, vs in groups.items()]}


def narrator_gender(narrator: dict) -> Optional[str]:
    """
    The narrator's gender: the blueprint field, or inferred from the narrator text when
    only one gender's words appear in it (older blueprints have no gender field).

    Args:
        narrator: Blueprint narrator dict.

    Returns:
        str | None: 'm', 'f', or None if unknown.
    """
    field = narrator.get('gender')
    if field in ('male', 'female'):
        return field[0]
    if field:
        return None
    text = ' '.join([str(narrator.get('job') or '')] + [str(v) for v in narrator.get('voice_notes') or []]).lower()
    male = re.search(r"\b(he|him|his|himself|man|father|husband|son|brother)\b", text)
    female = re.search(r"\b(she|her|hers|herself|woman|mother|wife|daughter|sister)\b", text)
    if bool(male) == bool(female):
        return None
    return 'm' if male else 'f'


def suggest_voice(narrator: dict, config: dict) -> str:
    """
    Favourite voice to pre-select: the first one matching the narrator's gender,
    otherwise the first favourite.

    Args:
        narrator: Blueprint narrator dict.
        config: Merged channel config.

    Returns:
        str: Kokoro voice id.
    """
    favs = config['voice']['favourites']
    gender = narrator_gender(narrator or {})
    return next((f['id'] for f in favs if f['gender'] == gender), favs[0]['id'])


def clean_settings(raw: dict, config: dict, default_voice: str) -> dict:
    """
    Validate voice settings and fill in config defaults.

    Args:
        raw: {voice, speed, pause_paragraph_seconds, pause_beat_seconds}, all optional.
        config: Merged channel config.
        default_voice: Voice id used when raw has none.

    Returns:
        dict: Complete settings.

    Raises:
        ValueError: If a value is unknown or outside the configured range.
    """
    vc = config['voice']

    def number(key: str, default: float, low: float, high: float) -> float:
        value = raw.get(key)
        try:
            n = float(default if value in (None, '') else value)
        except (TypeError, ValueError):
            raise ValueError(f"{key.replace('_', ' ')} must be a number")
        if not low <= n <= high:
            raise ValueError(f"{key.replace('_', ' ')} must be between {low:g} and {high:g}")
        return round(n, 3)

    voice = raw.get('voice') or default_voice
    if voice not in voice_engine.KOKORO_VOICES:
        raise ValueError(f"Unknown voice '{voice}'")
    return {
        'provider': 'kokoro',
        'voice': voice,
        'speed': number('speed', vc['default_speed'], vc['speed_min'], vc['speed_max']),
        'pause_paragraph_seconds': number('pause_paragraph_seconds', vc['pause_paragraph_seconds'],
                                          0, vc['pause_paragraph_max_seconds']),
        'pause_beat_seconds': number('pause_beat_seconds', vc['pause_beat_seconds'],
                                     0, vc['pause_beat_max_seconds']),
    }


# ─── Text preparation ──────────────────────────────────────────────────────────

def split_paragraphs(text: str) -> list[str]:
    """Split on blank lines; single line breaks inside a paragraph become spaces."""
    return [' '.join(p.split()) for p in re.split(r'\n\s*\n', text or '') if p.strip()]


def apply_pronunciations(text: str, pronunciations: dict) -> str:
    """
    Replace whole words with their respelling, in one pass, ignoring case.
    Only ever used on the text sent to the voice — never on the saved script.

    Args:
        text: Text about to be spoken.
        pronunciations: {word: replacement spelling}.

    Returns:
        str: Text for the voice.
    """
    table = {str(k).lower(): str(v) for k, v in (pronunciations or {}).items() if str(k).strip()}
    if not table:
        return text
    words = '|'.join(re.escape(k) for k in sorted(table, key=len, reverse=True))
    return re.sub(rf'(?<!\w)({words})(?!\w)', lambda m: table[m.group(1).lower()], text, flags=re.IGNORECASE)


def text_hash(text: str) -> str:
    """Short fingerprint of a beat's text, to spot script edits made after voicing."""
    return hashlib.sha256('\n\n'.join(split_paragraphs(text)).encode('utf-8')).hexdigest()[:16]


# ─── Audio ─────────────────────────────────────────────────────────────────────

def trim_silence(audio: np.ndarray, threshold_db: float, pad_ms: float) -> np.ndarray:
    """
    Cut the silence Kokoro leaves at both ends, so the configured pauses are exact.

    Args:
        audio: Mono float samples.
        threshold_db: Level below which sound counts as silence.
        pad_ms: Milliseconds kept around the speech.

    Returns:
        np.ndarray: Trimmed samples (unchanged if everything is below the threshold).
    """
    loud = np.flatnonzero(np.abs(audio) > 10 ** (threshold_db / 20))
    if not len(loud):
        return audio
    pad = int(SAMPLE_RATE * pad_ms / 1000)
    return audio[max(0, loud[0] - pad):loud[-1] + pad + 1]


def join_with_silence(parts: list[np.ndarray], seconds: float) -> np.ndarray:
    """
    Join audio parts with the same silence between each (none before or after).

    Args:
        parts: Mono float sample arrays.
        seconds: Silence between parts.

    Returns:
        np.ndarray: Joined samples.
    """
    gap = np.zeros(int(round(seconds * SAMPLE_RATE)), dtype=np.float32)
    out = []
    for i, part in enumerate(parts):
        if i:
            out.append(gap)
        out.append(part)
    return np.concatenate(out)


def voice_text(text: str, settings: dict, config: dict) -> tuple[np.ndarray, int]:
    """
    Voice a text paragraph by paragraph with the configured pauses between them.

    Args:
        text: Script text (one beat, or one paragraph for a preview).
        settings: Cleaned voice settings.
        config: Merged channel config.

    Returns:
        tuple: (mono float samples, number of characters spoken)
    """
    vc = config['voice']
    lang = 'b' if settings['voice'].startswith('b') else 'a'
    parts, chars = [], 0
    for paragraph in split_paragraphs(text):
        spoken = apply_pronunciations(paragraph, vc.get('pronunciations') or {})
        audio = voice_engine.kokoro_synthesize(spoken, settings['voice'], settings['speed'], lang)
        parts.append(trim_silence(audio, float(vc['trim_silence_db']), float(vc['trim_pad_ms'])))
        chars += len(spoken)
    if not parts:
        raise ValueError('There is no text to voice')
    return join_with_silence(parts, settings['pause_paragraph_seconds']), chars


def _run_ffmpeg(args: list[str]) -> str:
    """Run ffmpeg and return its stderr; raises RuntimeError on failure."""
    res = subprocess.run([_ffmpeg_bin(), '-hide_banner', '-nostats', '-y', *args],
                         capture_output=True, text=True, encoding='utf-8', errors='replace')
    if res.returncode:
        raise RuntimeError(f'ffmpeg failed: {res.stderr[-400:].strip()}')
    return res.stderr


def level_audio(source: Path, target: Path, config: dict) -> dict:
    """
    Level a WAV to the configured loudness (two-pass ffmpeg loudnorm).

    Args:
        source: Input WAV.
        target: Output WAV.
        config: Merged channel config.

    Returns:
        dict: {target_lufs, input_lufs, output_lufs, output_true_peak_db}
    """
    vc = config['voice']
    base = f"loudnorm=I={vc['loudness_lufs']}:TP={vc['loudness_true_peak_db']}:LRA={vc['loudness_range']}"

    def stats(stderr: str) -> dict:
        return json.loads(stderr[stderr.rindex('{'):stderr.rindex('}') + 1])

    m = stats(_run_ffmpeg(['-i', str(source), '-af', f'{base}:print_format=json', '-f', 'null', '-']))
    if 'inf' in m['input_i']:
        raise RuntimeError('The narration is silent, so it cannot be levelled')
    measured = (f":measured_I={m['input_i']}:measured_TP={m['input_tp']}:measured_LRA={m['input_lra']}"
                f":measured_thresh={m['input_thresh']}:offset={m['target_offset']}:linear=true")
    out = stats(_run_ffmpeg(['-i', str(source), '-af', f'{base}{measured}:print_format=json',
                             '-ar', str(vc['output_sample_rate']), '-ac', '1', '-c:a', 'pcm_s16le', str(target)]))
    return {'target_lufs': vc['loudness_lufs'], 'input_lufs': float(m['input_i']),
            'output_lufs': float(out['output_i']), 'output_true_peak_db': float(out['output_tp'])}


def duration_warnings(seconds: float, config: dict) -> list[str]:
    """
    Warn when the narration is too short for mid-roll ads or too long.

    Args:
        seconds: Total narration duration.
        config: Merged channel config.

    Returns:
        list[str]: Zero or one warning.
    """
    low, high = config['voice']['min_duration_warning_seconds'], config['voice']['max_duration_warning_seconds']
    if seconds < low:
        return [f'Narration is {mmss(seconds)}, under {mmss(low)} — YouTube will not place mid-roll ads']
    if seconds > high:
        return [f'Narration is {mmss(seconds)}, over {mmss(high)} — longer than planned for this channel']
    return []


def mmss(seconds: float) -> str:
    """Format seconds as m:ss (rounded down, so 7:59.9 is not shown as 8:00)."""
    return f'{int(seconds) // 60}:{int(seconds) % 60:02d}'


def _replace(source: Path, target: Path) -> None:
    """Move a file into place, retrying briefly if Windows has the target open."""
    target.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(6):
        try:
            source.replace(target)
            return
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.5)


# ─── Building the narration ────────────────────────────────────────────────────

def _join(work: Path, beat_paths: list[Path], beats: list[dict], pause: float, config: dict) -> dict:
    """
    Join beat files into work/narration.wav + .mp3 and fill in each beat's timing.

    Args:
        work: Working directory for the new files.
        beat_paths: Beat WAVs in order.
        beats: Beat records, updated in place with duration_seconds / start_seconds.
        pause: Silence between beats in seconds.
        config: Merged channel config.

    Returns:
        dict: {total_duration_seconds, loudness}
    """
    parts, position = [], 0.0
    for path, beat in zip(beat_paths, beats):
        audio, _ = sf.read(str(path), dtype='float32')
        beat['duration_seconds'] = round(len(audio) / SAMPLE_RATE, 2)
        beat['start_seconds'] = round(position, 2)
        position += len(audio) / SAMPLE_RATE + pause
        parts.append(audio)
    joined = work / 'joined.wav'
    sf.write(str(joined), join_with_silence(parts, pause), SAMPLE_RATE, subtype='PCM_16')
    loudness = level_audio(joined, work / 'narration.wav', config)
    _run_ffmpeg(['-i', str(work / 'narration.wav'), '-c:a', 'libmp3lame',
                 '-b:a', str(config['voice']['mp3_bitrate']), str(work / 'narration.mp3')])
    return {'total_duration_seconds': round(sf.info(str(work / 'narration.wav')).duration, 2),
            'loudness': loudness}


def _keep_version(job_id: str, output_dir: str, data: dict) -> Path:
    """Copy the current narration into the next free <job>_vN folder."""
    paths = audio_paths(job_id, output_dir)
    versions = list_versions(job_id, output_dir)
    n = int(versions[-1].name.rsplit('_v', 1)[1]) + 1 if versions else 1
    target = Path(output_dir) / f'{job_id}_v{n}'
    target.mkdir(parents=True)
    copies = [(paths['beats'] / b['file'], b['file']) for b in data['beats']]
    copies += [(paths['wav'], 'narration.wav'), (paths['mp3'], 'narration.mp3'), (paths['json'], 'voice.json')]
    for source, name in copies:
        if source.exists():
            shutil.copy2(source, target / name)
        else:
            logger.warning(f"[JOB {job_id}] {source} is missing, so it is not in {target}")
    logger.info(f"[JOB {job_id}] Previous narration kept in {target}")
    return target


def stale_beats(data: Optional[dict], script: Optional[dict]) -> list[int]:
    """
    Beats whose script text changed after they were voiced.

    Args:
        data: Voice data (or None).
        script: Script wrapper (or None).

    Returns:
        list[int]: Beat indexes that need re-voicing.
    """
    if not data or not script:
        return []
    voiced = {b['index']: b.get('text_hash') for b in data['beats']}
    return [b['index'] for b in script['beats'] if voiced.get(b['index']) != text_hash(b['text'])]


def _load_inputs(job_id: str, config: Optional[dict]) -> tuple[dict, dict, dict]:
    """
    Load job, config and approved script, or raise ValueError with the reason.

    Args:
        job_id: Job id.
        config: Optional merged channel config.

    Returns:
        tuple: (job, config, script wrapper)
    """
    job = get_job(job_id)
    if not job:
        raise ValueError(f'Job {job_id} not found')
    if job.get('mode') != 'horror':
        raise ValueError(f'Job {job_id} is not a horror job')
    if job['status'] not in STARTABLE:
        raise ValueError(f"Job {job_id} is '{job['status']}' — approve the script first")
    config = config or load_channel_config(job.get('channel_id') or 'horror')
    if config['voice'].get('provider') != 'kokoro':
        raise ValueError(f"voice.provider '{config['voice'].get('provider')}' is not supported here — use 'kokoro'")
    script = write_engine.load_script(job_id, config['write']['output_dir'])
    if not script or not script.get('approved'):
        raise ValueError('The script is not approved yet')
    return job, config, script


def default_settings(job_id: str, config: dict, data: Optional[dict] = None) -> dict:
    """
    Settings to start from: the current narration's, else defaults with the suggested voice.

    Args:
        job_id: Job id.
        config: Merged channel config.
        data: Voice data of the current narration, if any.

    Returns:
        dict: Complete settings.
    """
    if data:
        return dict(data['settings'])
    wrapper = blueprint_engine.load_blueprint(job_id, config['blueprint']['output_dir']) or {}
    narrator = (wrapper.get('blueprint') or {}).get('narrator') or {}
    return clean_settings({}, config, suggest_voice(narrator, config))


def _track(job: dict, label: str, chars: int, config: dict) -> None:
    """Record characters spoken in the usage table (Kokoro costs nothing)."""
    try:
        track('kokoro', f'tts:{label}', units=chars, channel_id=job.get('channel_id'),
              job_id=job['id'], config=config)
    except Exception as e:
        logger.debug(f"[JOB {job['id']}] usage tracking skipped: {e}")


def preview(job_id: str, raw_settings: dict, config: Optional[dict] = None) -> dict:
    """
    Voice only the first paragraph of the script with the given settings.

    Args:
        job_id: Job id with an approved script.
        raw_settings: Settings from the panel.
        config: Optional merged channel config.

    Returns:
        dict: {"success": True, "output_path", "duration_seconds"} or {"success": False, "error"}
    """
    started = time.monotonic()
    try:
        job, config, script = _load_inputs(job_id, config)
        out_dir = config['voice']['output_dir']
        settings = clean_settings(raw_settings, config, default_settings(job_id, config)['voice'])
        first = split_paragraphs(script['beats'][0]['text'])[0]
        audio, chars = voice_text(first, settings, config)
        target = audio_paths(job_id, out_dir)['preview']
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            sf.write(str(Path(tmp) / 'raw.wav'), audio, SAMPLE_RATE, subtype='PCM_16')
            level_audio(Path(tmp) / 'raw.wav', Path(tmp) / 'preview.wav', config)
            _replace(Path(tmp) / 'preview.wav', target)
        _track(job, 'preview', chars, config)
    except Exception as e:
        logger.error(f"[JOB {job_id}] Preview failed: {e}", exc_info=True)
        return {'success': False, 'error': str(e)}
    duration = round(len(audio) / SAMPLE_RATE, 2)
    logger.info(f"[JOB {job_id}] Preview ({settings['voice']}, speed {settings['speed']}) — "
                f"{duration}s of audio in {time.monotonic() - started:.1f}s: {target}")
    return {'success': True, 'output_path': str(target), 'duration_seconds': duration}


def run_narration(job_id: str, raw_settings: Optional[dict] = None, beat_index: Optional[int] = None,
                  config: Optional[dict] = None, progress: Optional[ProgressFn] = None) -> dict:
    """
    Voice the whole approved script, or re-voice one beat and re-join.

    New files are built in a temporary folder and only moved into place once everything
    has succeeded, so a failed run leaves the current narration untouched.

    Args:
        job_id: Job id with an approved script.
        raw_settings: Voice settings. For a single beat only 'speed' is used; its voice and
            pauses always come from the current narration so the story keeps one voice.
        beat_index: Re-voice only this beat, or None for everything.
        config: Optional merged channel config.
        progress: Optional callback(done, total) after each beat.

    Returns:
        dict: {"success": True, "output_path", "total_duration_seconds", "beats", "warnings",
               "version", "duration_seconds"} or {"success": False, "error_type", "error"}
    """
    started = time.monotonic()
    raw = raw_settings or {}
    try:
        job, config, script = _load_inputs(job_id, config)
        out_dir = config['voice']['output_dir']
        paths = audio_paths(job_id, out_dir)
        data = load_voice_data(job_id, out_dir)
        if beat_index is None:
            settings = clean_settings(raw, config, default_settings(job_id, config)['voice'])
            todo = script['beats']
        else:
            if not data:
                raise ValueError('There is no narration yet — generate all of it first')
            if [b['index'] for b in data['beats']] != [b['index'] for b in script['beats']]:
                raise ValueError('The script has different beats now — regenerate the whole narration')
            old = next((b for b in data['beats'] if b['index'] == beat_index), None)
            if not old:
                raise ValueError(f'Beat {beat_index} is not in the script')
            speed = raw.get('speed') if raw.get('speed') not in (None, '') else old['speed']
            settings = clean_settings({**data['settings'], 'speed': speed}, config, data['settings']['voice'])
            todo = [b for b in script['beats'] if b['index'] == beat_index]
    except Exception as e:
        logger.error(f"[JOB {job_id}] Narration setup failed: {e}", exc_info=True)
        return {'success': False, 'error_type': 'setup', 'error': str(e)}

    # Status to return to on failure; an interrupted run goes back to whatever exists.
    previous_status = job['status']
    if previous_status == STATUS_VOICING:
        previous_status = STATUS_REVIEW if data else write_engine.STATUS_APPROVED
    what = f'beat {beat_index}' if beat_index is not None else f'{len(todo)} beats'
    logger.info(f"[JOB {job_id}] Narration started ({what}) — topic: '{job['topic']}', "
                f"voice: {settings['voice']}, speed: {settings['speed']}")
    update_job_status(job_id, STATUS_VOICING)

    try:
        _, unavailable = voice_engine._resolve_tts_fn('kokoro', config, job_id)
        if unavailable:
            raise RuntimeError(unavailable['error'])
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=out_dir, prefix=f'{job_id}_tmp_') as tmp:
            work = Path(tmp)
            fresh = {}
            for n, beat in enumerate(todo, 1):
                t0 = time.monotonic()
                logger.info(f"[JOB {job_id}] Kokoro — beat {beat['index']}, voice: {settings['voice']}, "
                            f"speed: {settings['speed']}, chars: {len(beat['text'])}")
                audio, chars = voice_text(beat['text'], settings, config)
                sf.write(str(work / beat_file(beat['index'])), audio, SAMPLE_RATE, subtype='PCM_16')
                logger.info(f"[JOB {job_id}] Beat {beat['index']} voiced — {len(audio) / SAMPLE_RATE:.1f}s "
                            f"of audio in {time.monotonic() - t0:.1f}s")
                _track(job, f"beat{beat['index']}", chars, config)
                fresh[beat['index']] = {
                    'index': beat['index'], 'label': beat.get('label'), 'file': beat_file(beat['index']),
                    'speed': settings['speed'], 'paragraphs': len(split_paragraphs(beat['text'])),
                    'text_hash': text_hash(beat['text']),
                    'voiced_at': datetime.now().isoformat(timespec='seconds')}
                if progress:
                    progress(n, len(todo))

            if beat_index is None:
                beats, narration_settings = list(fresh.values()), settings
            else:
                beats = [fresh.get(b['index'], dict(b)) for b in data['beats']]
                narration_settings = data['settings']
            beat_paths = [(work if b['index'] in fresh else paths['beats']) / b['file'] for b in beats]
            joined = _join(work, beat_paths, beats, narration_settings['pause_beat_seconds'], config)

            if data and beat_index is None:
                _keep_version(job_id, out_dir, data)
            version = len(list_versions(job_id, out_dir)) + 1
            total = joined['total_duration_seconds']
            out = {
                'job_id': job_id,
                'version': version,
                'script_version': script.get('version'),
                'created_at': datetime.now().isoformat(timespec='seconds'),
                'generation_seconds': round(time.monotonic() - started, 1),
                'settings': narration_settings,
                'pronunciations': config['voice'].get('pronunciations') or {},
                'total_duration_seconds': total,
                'loudness': joined['loudness'],
                'beats': beats,
                'files': {'narration_wav': str(paths['wav']), 'narration_mp3': str(paths['mp3']),
                          'beats_dir': str(paths['beats'])},
                'warnings': duration_warnings(total, config),
                'approved': None,
            }
            (work / 'voice.json').write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding='utf-8')
            for index in fresh:
                _replace(work / beat_file(index), paths['beats'] / beat_file(index))
            _replace(work / 'narration.wav', paths['wav'])
            _replace(work / 'narration.mp3', paths['mp3'])
            _replace(work / 'voice.json', paths['json'])
            if beat_index is None:
                keep = {b['file'] for b in beats}
                for extra in paths['beats'].glob('beat_*.wav'):   # beats a longer old script had
                    if extra.name not in keep:
                        extra.unlink()
    except Exception as e:
        logger.error(f"[JOB {job_id}] Narration failed: {e}", exc_info=True)
        if (get_job(job_id) or {}).get('status') != 'archived':
            update_job_status(job_id, previous_status, error_module='narration_engine', error_message=str(e))
        return {'success': False, 'error_type': 'voice', 'error': str(e)}

    update_job_field(job_id, 'audio_path', str(paths['wav']))
    update_job_field(job_id, 'duration_seconds', total)
    if (get_job(job_id) or {}).get('status') == 'archived':
        logger.info(f"[JOB {job_id}] Job was archived during voicing — status left as archived")
    else:
        update_job_status(job_id, STATUS_REVIEW)
    for w in out['warnings']:
        logger.warning(f"[JOB {job_id}] {w}")
    for p in (paths['wav'], paths['mp3']):
        logger.info(f"[JOB {job_id}] File created: {p} ({p.stat().st_size / 1_048_576:.1f} MB)")
    elapsed = round(time.monotonic() - started, 1)
    logger.info(f"[JOB {job_id}] Narration complete ({what}) in {elapsed}s — v{version}, {mmss(total)}, "
                f"{joined['loudness']['output_lufs']} LUFS")
    return {'success': True, 'output_path': str(paths['wav']), 'total_duration_seconds': total,
            'beats': beats, 'warnings': out['warnings'], 'version': version, 'duration_seconds': elapsed}


def approve_narration(job_id: str, config: Optional[dict] = None) -> dict:
    """
    Mark the narration approved. Refused while any beat no longer matches the script.

    Args:
        job_id: Job id in voice_review.
        config: Optional merged channel config.

    Returns:
        dict: {"success": True, "output_path"} or {"success": False, "error"}
    """
    job = get_job(job_id)
    if not job or job.get('mode') != 'horror':
        return {'success': False, 'error': f'Job {job_id} is not a horror job'}
    if job['status'] not in (STATUS_REVIEW, STATUS_APPROVED):
        return {'success': False, 'error': f"Job {job_id} is '{job['status']}', not ready for approval"}
    config = config or load_channel_config(job.get('channel_id') or 'horror')
    out_dir = config['voice']['output_dir']
    data = load_voice_data(job_id, out_dir)
    paths = audio_paths(job_id, out_dir)
    if not data or not paths['wav'].exists():
        return {'success': False, 'error': 'No narration file for this job'}
    stale = stale_beats(data, write_engine.load_script(job_id, config['write']['output_dir']))
    if stale:
        return {'success': False, 'error': f"The script changed after voicing — re-voice beat "
                                           f"{', '.join(map(str, stale))} first"}
    data['approved'] = {'approved_at': datetime.now().isoformat(timespec='seconds')}
    tmp = paths['json'].with_suffix('.json.tmp')
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding='utf-8')
    _replace(tmp, paths['json'])
    update_job_status(job_id, STATUS_APPROVED)
    logger.info(f"[JOB {job_id}] Narration v{data['version']} approved — {mmss(data['total_duration_seconds'])}")
    return {'success': True, 'output_path': str(paths['wav'])}


# ─── CLI ───────────────────────────────────────────────────────────────────────

def main(argv: Optional[list[str]] = None) -> int:
    """
    CLI entry point.

    Args:
        argv: Argument list (defaults to sys.argv[1:]).

    Returns:
        int: Process exit code.
    """
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    parser = argparse.ArgumentParser(prog='python -m modules.narration_engine')
    sub = parser.add_subparsers(dest='cmd', required=True)
    r = sub.add_parser('run', help='Voice the whole approved script')
    r.add_argument('--job', required=True)
    r.add_argument('--voice', default=None)
    r.add_argument('--speed', type=float, default=None)
    b = sub.add_parser('beat', help='Re-voice one beat and re-join')
    b.add_argument('--job', required=True)
    b.add_argument('--beat', type=int, required=True)
    b.add_argument('--speed', type=float, default=None)
    s = sub.add_parser('show', help='Print the voice JSON')
    s.add_argument('--job', required=True)
    args = parser.parse_args(argv)

    if args.cmd == 'show':
        job = get_job(args.job) or {}
        out_dir = load_channel_config(job.get('channel_id') or 'horror')['voice']['output_dir']
        data = load_voice_data(args.job, out_dir)
        print(json.dumps(data, indent=2, ensure_ascii=False) if data else 'No narration.')
        return 0 if data else 1
    if args.cmd == 'run':
        res = run_narration(args.job, {'voice': args.voice, 'speed': args.speed})
    else:
        res = run_narration(args.job, {'speed': args.speed}, beat_index=args.beat)
    if not res['success']:
        print(f"FAILED ({res['error_type']}): {res['error']}")
        return 1
    print(f"Narration v{res['version']}: {mmss(res['total_duration_seconds'])} — {res['output_path']}")
    for beat in res['beats']:
        print(f"  {beat['index']:>2}  {mmss(beat['start_seconds']):>5}  {beat['duration_seconds']:6.1f}s  {beat['label']}")
    for w in res['warnings']:
        print(f'  ! {w}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
