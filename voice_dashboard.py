"""
voice_dashboard.py
==================
Flask Blueprint for stage 2 on horror job pages: voice settings, preview, background
narration runs, the voice review and the audio files behind the page's players.

Endpoints:
    GET  /api/voice/<job>/status        — running / done / failed (+ progress, message)
    POST /api/voice/<job>/preview       — voice the first paragraph, returns its URL
    POST /api/voice/<job>/generate      — voice everything in the background (JSON settings)
    POST /api/voice/<job>/beat          — re-voice one beat (JSON {beat, speed}) and re-join
    POST /api/voice/<job>/approve       — mark voice_approved
    GET  /api/voice/<job>/audio/<name>  — narration.mp3 / narration.wav / beat_NN.wav / preview.wav

Input:  Browser requests
Output: JSON responses + audio
Logs:   logs/voice_dashboard.log
"""

# 1. Standard library
import io
import re
import threading
import time
from pathlib import Path
from typing import Optional

# 2. Third-party libraries
from flask import Blueprint, abort, jsonify, request, send_file

# 3. Local modules
from database import get_job
from modules import narration_engine, write_engine
from utils.config_loader import load_channel_config
from utils.logger import setup_logger

logger = setup_logger('voice_dashboard')

voice_bp = Blueprint('voice', __name__)

_LATER_RUNS = {'mixing': 'The mix', 'visual_planning': 'The storyboard', 'fetching': 'The storyboard',
               'rendering': 'The video'}
VOICE_STAGE_STATUSES = (*narration_engine.STARTABLE, *_LATER_RUNS)   # script_approved onward
_VOICE_DONE = (narration_engine.STATUS_APPROVED, 'mix_review', 'mix_approved', 'storyboard_review',
               'visuals_approved', 'render_review', 'render_approved', *_LATER_RUNS)

_voice_lock = threading.Lock()
_voice_states: dict = {}   # job_id -> {status, started_at, finished_at, error, message, beat, done, total}
_IDLE = {'status': 'idle', 'started_at': None, 'finished_at': None, 'error': None,
         'message': None, 'beat': None, 'done': 0, 'total': 0}


def get_voice_state(job_id: str) -> dict:
    """
    Voice run state for a job, with elapsed seconds ('interrupted' if the DB says
    voicing but no thread is running here).

    Args:
        job_id: Job id.

    Returns:
        dict: {status: idle|running|done|failed|interrupted, elapsed, done, total, beat, message, ...}
    """
    with _voice_lock:
        st = dict(_voice_states.get(job_id) or _IDLE)
    if st['status'] != 'running' and (get_job(job_id) or {}).get('status') == narration_engine.STATUS_VOICING:
        st['status'] = 'interrupted'
        st['message'] = 'The voice run was interrupted (the dashboard restarted). Generate again.'
    st['elapsed'] = (round((st['finished_at'] or time.time()) - st['started_at'], 1)
                     if st['started_at'] else 0)
    return st


def _run_voice_thread(job_id: str, settings: dict, beat: Optional[int]) -> None:
    """
    Background worker for narration_engine.run_narration.

    Args:
        job_id: Job id.
        settings: Raw settings from the browser.
        beat: Beat index to re-voice, or None for everything.

    Returns:
        None
    """
    def progress(done: int, total: int) -> None:
        with _voice_lock:
            _voice_states[job_id].update(done=done, total=total)

    try:
        res = narration_engine.run_narration(job_id, settings, beat_index=beat, progress=progress)
    except Exception as e:
        logger.error(f"[JOB {job_id}] Voice thread crashed: {e}", exc_info=True)
        res = {'success': False, 'error': str(e)}
    with _voice_lock:
        st = _voice_states[job_id]
        st['finished_at'] = time.time()
        if res['success']:
            st['status'] = 'done'
        else:
            st.update(status='failed', error=res.get('error'), message='The narration could not be generated.')
    logger.info(f"[JOB {job_id}] Voice thread finished: {'done' if res['success'] else 'failed'}")


def start_voice(job_id: str, settings: dict, beat: Optional[int] = None) -> bool:
    """
    Start a voice run in the background unless one is already running for the job.

    Args:
        job_id: Job id.
        settings: Raw settings from the browser.
        beat: Beat index to re-voice, or None for everything.

    Returns:
        bool: True if a run was started.
    """
    with _voice_lock:
        if (_voice_states.get(job_id) or {}).get('status') == 'running':
            return False
        _voice_states[job_id] = dict(_IDLE, status='running', started_at=time.time(), beat=beat)
    logger.info(f"[JOB {job_id}] Voice run started from dashboard — {'beat ' + str(beat) if beat else 'all beats'}")
    threading.Thread(target=_run_voice_thread, args=(job_id, settings, beat), daemon=True).start()
    return True


def voice_context(job: dict, config: dict) -> Optional[dict]:
    """
    Everything the job page needs for the voice panel and review.

    Args:
        job: Job row.
        config: Merged channel config.

    Returns:
        dict | None: Context, or None before the script is approved.
    """
    if job.get('status') not in VOICE_STAGE_STATUSES:
        return None
    vc = config['voice']
    out_dir = vc['output_dir']
    data = narration_engine.load_voice_data(job['id'], out_dir)
    paths = narration_engine.audio_paths(job['id'], out_dir)
    script = write_engine.load_script(job['id'], config['write']['output_dir'])

    def stamp(path: Path) -> int:
        return path.stat().st_mtime_ns if path.exists() else 0   # new URL whenever the file changes

    return {
        'stage': job['status'] != write_engine.STATUS_APPROVED,
        'data': data,
        'settings': narration_engine.default_settings(job['id'], config, data),
        'catalogue': narration_engine.voice_catalogue(config),
        'limits': vc,
        'state': get_voice_state(job['id']),
        'warnings': (data or {}).get('warnings') or [],
        'approved': (data or {}).get('approved') if job['status'] in _VOICE_DONE else None,
        'stale': narration_engine.stale_beats(data, script),
        'versions': [p.name for p in narration_engine.list_versions(job['id'], out_dir)],
        'narration_stamp': stamp(paths['mp3']),
        'beat_stamps': {b['index']: stamp(paths['beats'] / b['file']) for b in (data or {}).get('beats') or []},
        'can_approve': job['status'] in (narration_engine.STATUS_REVIEW, narration_engine.STATUS_APPROVED),
    }


def _check_job(job_id: str) -> Optional[tuple]:
    """Return an error response if the job cannot be voiced now, else None."""
    job = get_job(job_id)
    if not job or job.get('mode') != 'horror':
        return jsonify({'success': False, 'error': f'Job {job_id} is not a horror job'}), 404
    if job['status'] not in VOICE_STAGE_STATUSES:
        return jsonify({'success': False, 'error': 'Approve the script first'}), 400
    if job['status'] in _LATER_RUNS:
        return jsonify({'success': False, 'error': f"{_LATER_RUNS[job['status']]} is being built — wait until it is done"}), 409
    if get_voice_state(job_id)['status'] == 'running':
        return jsonify({'success': False, 'error': 'A voice run is already in progress'}), 409
    return None


@voice_bp.route('/api/voice/<job_id>/status')
def api_voice_status(job_id: str):
    """Return the voice run state for a job."""
    return jsonify(get_voice_state(job_id))


@voice_bp.route('/api/voice/<job_id>/preview', methods=['POST'])
def api_voice_preview(job_id: str):
    """Voice the first paragraph with the posted settings and return its URL."""
    bad = _check_job(job_id)
    if bad:
        return bad
    res = narration_engine.preview(job_id, request.get_json(silent=True) or {})
    if not res['success']:
        return jsonify(res), 400
    return jsonify({'success': True, 'duration_seconds': res['duration_seconds'],
                    'url': f'/api/voice/{job_id}/audio/preview.wav?v={time.time_ns()}'})


@voice_bp.route('/api/voice/<job_id>/generate', methods=['POST'])
def api_voice_generate(job_id: str):
    """Voice the whole script in the background. 409 if a run is in progress."""
    bad = _check_job(job_id)
    if bad:
        return bad
    if not start_voice(job_id, request.get_json(silent=True) or {}):
        return jsonify({'success': False, 'error': 'A voice run is already in progress'}), 409
    return jsonify({'success': True, 'status': 'running'}), 202


@voice_bp.route('/api/voice/<job_id>/beat', methods=['POST'])
def api_voice_beat(job_id: str):
    """Re-voice one beat (optional speed) in the background and re-join the narration."""
    bad = _check_job(job_id)
    if bad:
        return bad
    body = request.get_json(silent=True) or {}
    try:
        beat = int(body.get('beat'))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Bad beat number'}), 400
    if not start_voice(job_id, {'speed': body.get('speed')}, beat):
        return jsonify({'success': False, 'error': 'A voice run is already in progress'}), 409
    return jsonify({'success': True, 'status': 'running'}), 202


@voice_bp.route('/api/voice/<job_id>/approve', methods=['POST'])
def api_voice_approve(job_id: str):
    """Mark the narration voice_approved."""
    bad = _check_job(job_id)
    if bad:
        return bad
    res = narration_engine.approve_narration(job_id)
    return jsonify(res), (200 if res['success'] else 400)


@voice_bp.route('/api/voice/<job_id>/audio/<name>')
def api_voice_audio(job_id: str, name: str):
    """
    Serve a job's audio. The file is read into memory first, so a paused player never
    keeps it open (Windows would then refuse to replace it on the next run).
    """
    job = get_job(job_id)
    if not job or job.get('mode') != 'horror':
        abort(404)
    out_dir = load_channel_config(job.get('channel_id') or 'horror')['voice']['output_dir']
    paths = narration_engine.audio_paths(job_id, out_dir)
    path = {'narration.mp3': paths['mp3'], 'narration.wav': paths['wav'], 'preview.wav': paths['preview']}.get(name)
    if path is None and re.fullmatch(r'beat_\d{2,3}\.wav', name):
        path = paths['beats'] / name
    if path is None or not path.exists():
        abort(404)
    return send_file(io.BytesIO(path.read_bytes()), conditional=True, download_name=f'{job_id}_{name}',
                     mimetype='audio/mpeg' if name.endswith('.mp3') else 'audio/wav')
