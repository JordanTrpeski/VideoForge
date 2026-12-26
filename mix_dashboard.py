"""
mix_dashboard.py
================
Flask Blueprint for stage 3 on horror job pages: the live mix panel, background mix runs and
the mix review.

Endpoints:
    GET  /api/mix/<job>/status            — running / done / failed
    GET  /api/mix/<job>/peaks             — narration waveform
    GET  /api/mix/<job>/ambient/<slug>    — ambient audio for the live preview
    POST /api/mix/<job>/lock              — save settings and build the mix (JSON settings)
    POST /api/mix/<job>/approve           — mark mix_approved
    POST /api/mix/<job>/edit              — back to editing
    GET  /api/mix/<job>/audio/<name>      — mix.mp3 / mix.wav

Input:  Browser requests
Output: JSON responses + audio
Logs:   logs/mix_dashboard.log
"""

# 1. Standard library
import io
import threading
import time
from pathlib import Path
from typing import Optional

# 2. Third-party libraries
import soundfile as sf
from flask import Blueprint, abort, jsonify, request, send_file

# 3. Local modules
from database import get_job
from modules import ambient_engine, mix_engine, narration_engine
from utils.config_loader import load_channel_config
from utils.logger import setup_logger

logger = setup_logger('mix_dashboard')

mix_bp = Blueprint('mix', __name__)

_VISUALS_RUNNING = ('visual_planning', 'fetching', 'rendering')
MIX_STAGE_STATUSES = tuple(dict.fromkeys((*mix_engine.STARTABLE, *mix_engine.REOPENABLE, *_VISUALS_RUNNING)))
_MIX_DONE = (mix_engine.STATUS_APPROVED, *_VISUALS_RUNNING, 'storyboard_review', 'visuals_approved', 'render_review',
             'render_approved')

_mix_lock = threading.Lock()
_mix_states: dict = {}   # job_id -> {status, started_at, finished_at, error, message}
_IDLE = {'status': 'idle', 'started_at': None, 'finished_at': None, 'error': None, 'message': None}


def get_mix_state(job_id: str) -> dict:
    """
    Mix run state for a job, with elapsed seconds ('interrupted' if the DB says mixing but
    no thread is running here).

    Args:
        job_id: Job id.

    Returns:
        dict: {status: idle|running|done|failed|interrupted, elapsed, error, message, ...}
    """
    with _mix_lock:
        st = dict(_mix_states.get(job_id) or _IDLE)
    if st['status'] != 'running' and (get_job(job_id) or {}).get('status') == mix_engine.STATUS_MIXING:
        st.update(status='interrupted', message='The mix was interrupted (the dashboard restarted). Lock it again.')
    st['elapsed'] = round((st['finished_at'] or time.time()) - st['started_at'], 1) if st['started_at'] else 0
    return st


def _run_mix_thread(job_id: str, settings: dict) -> None:
    """Background worker for mix_engine.run_mix."""
    try:
        res = mix_engine.run_mix(job_id, settings)
    except Exception as e:
        logger.error(f"[JOB {job_id}] Mix thread crashed: {e}", exc_info=True)
        res = {'success': False, 'error': str(e)}
    with _mix_lock:
        st = _mix_states[job_id]
        st['finished_at'] = time.time()
        if res['success']:
            st['status'] = 'done'
        else:
            st.update(status='failed', error=res.get('error'), message='The mix could not be built.')
    logger.info(f"[JOB {job_id}] Mix thread finished: {'done' if res['success'] else 'failed'}")


def start_mix(job_id: str, settings: dict) -> bool:
    """
    Start a mix in the background unless one is already running for the job.

    Args:
        job_id: Job id.
        settings: Raw settings from the browser.

    Returns:
        bool: True if a run was started.
    """
    with _mix_lock:
        if (_mix_states.get(job_id) or {}).get('status') == 'running':
            return False
        _mix_states[job_id] = dict(_IDLE, status='running', started_at=time.time())
    logger.info(f"[JOB {job_id}] Mix started from dashboard")
    threading.Thread(target=_run_mix_thread, args=(job_id, settings), daemon=True).start()
    return True


def mix_context(job: dict, config: dict) -> Optional[dict]:
    """
    Everything the job page needs for the mix panel and review.

    Args:
        job: Job row.
        config: Merged channel config.

    Returns:
        dict | None: Context, or None before the narration is approved.
    """
    if job.get('status') not in MIX_STAGE_STATUSES:
        return None
    paths = mix_engine.mix_paths(job['id'], config)
    narration = narration_engine.audio_paths(job['id'], config['voice']['output_dir'])
    if not narration['wav'].exists() or not narration['mp3'].exists():
        return None
    clips = ambient_engine.list_clips(config)['clips']
    review = job['status'] == mix_engine.STATUS_REVIEW or job['status'] in _MIX_DONE
    return {
        'state': get_mix_state(job['id']),
        'config': config['mix'],
        'settings': mix_engine.default_settings(job['id'], config),
        'clips': [{k: c.get(k) for k in ('slug', 'name', 'source', 'licence', 'attribution', 'attribution_required',
                                         'duration_seconds', 'fade_in_seconds', 'fade_out_seconds', 'last_used_at',
                                         'peaks')} | {'loop': mix_engine.loop_plan(c, config)} for c in clips],
        'suggested': ambient_engine.least_recently_used(clips),
        'data': mix_engine.load_mix(job['id'], config) if review else None,
        'review': review,
        'approved': job['status'] in _MIX_DONE,
        'stamp': paths['mp3'].stat().st_mtime_ns if paths['mp3'].exists() else 0,
        'narration_stamp': narration['mp3'].stat().st_mtime_ns,
        'narration_seconds': sf.info(str(narration['wav'])).duration,
        'beats': [{k: b[k] for k in ('index', 'label', 'start_seconds')} for b in
                  (narration_engine.load_voice_data(job['id'], config['voice']['output_dir']) or {}).get('beats', [])],
    }


def _load(job_id: str) -> tuple[Optional[dict], Optional[dict]]:
    """Return (job, config) for a horror job, or (None, None)."""
    job = get_job(job_id)
    if not job or job.get('mode') != 'horror':
        return None, None
    return job, load_channel_config(job.get('channel_id') or 'horror')


def _check_job(job_id: str) -> Optional[tuple]:
    """Return an error response if the job cannot be mixed now, else None."""
    job, _ = _load(job_id)
    if not job:
        return jsonify({'success': False, 'error': f'Job {job_id} is not a horror job'}), 404
    if job['status'] in _VISUALS_RUNNING:
        return jsonify({'success': False, 'error': 'The storyboard or the video is being built — wait until it is done'}), 409
    if job['status'] not in MIX_STAGE_STATUSES:
        return jsonify({'success': False, 'error': 'Approve the narration first'}), 400
    if get_mix_state(job_id)['status'] == 'running':
        return jsonify({'success': False, 'error': 'A mix is already being built'}), 409
    return None


@mix_bp.route('/api/mix/<job_id>/status')
def api_mix_status(job_id: str):
    """Return the mix run state for a job."""
    return jsonify(get_mix_state(job_id))


@mix_bp.route('/api/mix/<job_id>/peaks')
def api_mix_peaks(job_id: str):
    """Return the narration's waveform peaks."""
    job, config = _load(job_id)
    if not job:
        abort(404)
    wav = narration_engine.audio_paths(job_id, config['voice']['output_dir'])['wav']
    if not wav.exists():
        abort(404)
    return jsonify(ambient_engine.analyse(wav, config['ambient']['waveform_points']))


@mix_bp.route('/api/mix/<job_id>/ambient/<slug>')
def api_mix_ambient(job_id: str, slug: str):
    """
    Serve a track for the live preview. A track longer than the longest possible mix is cut to
    that length, because the browser has to hold the decoded audio in memory.
    """
    job, config = _load(job_id)
    if not job or not ambient_engine.load_clip(slug, config):
        abort(404)
    path = ambient_engine.clip_paths(slug, config)['wav']
    narration = narration_engine.audio_paths(job_id, config['voice']['output_dir'])['wav']
    if not narration.exists():
        abort(404)
    limits = config['mix']['limits']
    longest = sf.info(str(narration)).duration + limits['lead_in_s'][1] + limits['tail_s'][1]
    info = sf.info(str(path))
    if info.duration <= longest:
        return send_file(io.BytesIO(path.read_bytes()), mimetype='audio/wav')
    audio, rate = sf.read(str(path), frames=int(longest * info.samplerate), dtype='int16')
    out = io.BytesIO()
    sf.write(out, audio, rate, format='WAV', subtype='PCM_16')
    out.seek(0)
    return send_file(out, mimetype='audio/wav')


@mix_bp.route('/api/mix/<job_id>/lock', methods=['POST'])
def api_mix_lock(job_id: str):
    """Save the settings and build the final mix in the background."""
    bad = _check_job(job_id)
    if bad:
        return bad
    raw = request.get_json(silent=True) or {}
    try:
        mix_engine.clean_settings(raw, _load(job_id)[1])
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    if not start_mix(job_id, raw):
        return jsonify({'success': False, 'error': 'A mix is already being built'}), 409
    return jsonify({'success': True, 'status': 'running'}), 202


@mix_bp.route('/api/mix/<job_id>/approve', methods=['POST'])
def api_mix_approve(job_id: str):
    """Mark the mix approved."""
    bad = _check_job(job_id)
    if bad:
        return bad
    res = mix_engine.approve_mix(job_id)
    return jsonify(res), (200 if res['success'] else 400)


@mix_bp.route('/api/mix/<job_id>/edit', methods=['POST'])
def api_mix_edit(job_id: str):
    """Go back to editing the mix."""
    bad = _check_job(job_id)
    if bad:
        return bad
    res = mix_engine.reopen_mix(job_id)
    return jsonify(res), (200 if res['success'] else 400)


@mix_bp.route('/api/mix/<job_id>/audio/<name>')
def api_mix_audio(job_id: str, name: str):
    """Serve the finished mix (read into memory, so a player never locks the file on Windows)."""
    job, config = _load(job_id)
    if not job or name not in ('mix.mp3', 'mix.wav'):
        abort(404)
    path: Path = mix_engine.mix_paths(job_id, config)[name[4:]]
    if not path.exists():
        abort(404)
    return send_file(io.BytesIO(path.read_bytes()), conditional=True, download_name=f'{job_id}_{name}',
                     mimetype='audio/mpeg' if name.endswith('.mp3') else 'audio/wav')
