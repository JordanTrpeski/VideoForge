"""
render_dashboard.py
===================
Flask Blueprint for stage 5 on horror job pages: look panel, previews, final render and its review.

Endpoints:
    GET  /api/render/<job>/status         — running / done / failed, with progress and time left
    POST /api/render/<job>/look           — {preset?, tweaks?}
    POST /api/render/<job>/identity       — {key, value, scope: video|channel|reset}; 423 if locked
    POST /api/render/<job>/shot/<id>      — {brightness, motion, speed, transition, transition_s}
    POST /api/render/<job>/stills         — render the preview stills
    POST /api/render/<job>/clip           — {start_s} render a preview clip
    POST /api/render/<job>/start          — {encoder: fast|best} render the final video
    POST /api/render/<job>/approve|back   — render_approved / back to the look panel
    GET  /api/render/<job>/still/<n>.jpg, /clip.mp4, /video.mp4

Input:  Browser requests
Output: JSON responses + pictures and videos
Logs:   logs/render_dashboard.log
"""

# 1. Standard library
import io
import threading
import time
from pathlib import Path
from typing import Callable, Optional

# 2. Third-party libraries
from flask import Blueprint, abort, jsonify, request, send_file

# 3. Local modules
from database import get_job
from modules import render_engine as re5, storyboard_engine as se
from modules.visual_plan_engine import MOTIONS
from utils.config_loader import load_channel_config
from utils.logger import setup_logger

logger = setup_logger('render_dashboard')

render_bp = Blueprint('render', __name__)

STATUSES = (se.STATUS_APPROVED, re5.STATUS_RENDERING, *se.LATER)
_FAILED = {'stills': 'The preview stills could not be made.', 'clip': 'The preview clip could not be made.',
           'final': 'The video could not be rendered.'}
_lock = threading.Lock()
_states: dict = {}   # job_id -> _IDLE + values
_IDLE = {'status': 'idle', 'kind': None, 'started_at': None, 'finished_at': None, 'error': None, 'message': None,
         'stage': None, 'stage_at': None, 'done': 0, 'total': 0}


def get_render_state(job_id: str) -> dict:
    """
    Run state for a job, with elapsed seconds and an estimate of the time left ('interrupted' if the
    DB says rendering but no thread is running here).

    Args:
        job_id: Job id.

    Returns:
        dict: {status: idle|running|done|failed|interrupted, kind: stills|clip|final, elapsed, eta,
        stage, done, total, ...}
    """
    with _lock:
        st = dict(_states.get(job_id) or _IDLE)
    if st['status'] != 'running' and (get_job(job_id) or {}).get('status') == re5.STATUS_RENDERING:
        st.update(status='interrupted', kind='final', error=None,
                  message='The render was interrupted (the dashboard restarted). Start it again, or go back to the look panel.')
    st['elapsed'] = round((st['finished_at'] or time.time()) - st['started_at'], 1) if st['started_at'] else 0
    st['eta'] = None
    if st['status'] == 'running' and st['total'] and st['done']:
        st['eta'] = round((time.time() - st['stage_at']) / st['done'] * (st['total'] - st['done']))
    return st


def _run_thread(job_id: str, kind: str, work: Callable[[re5.ProgressFn], dict]) -> None:
    """Background worker for previews and renders."""
    def progress(stage: str, done: int, total: int) -> None:
        with _lock:
            st = _states[job_id]
            if stage != st['stage']:
                st['stage_at'] = time.time()
            st.update(stage=stage, done=done, total=total)
    try:
        res = work(progress)
    except Exception as e:
        logger.error(f'[JOB {job_id}] Render thread crashed: {e}', exc_info=True)
        res = {'success': False, 'error': str(e)}
    with _lock:
        st = _states[job_id]
        st['finished_at'] = time.time()
        if res['success']:
            st['status'] = 'done'
        else:
            st.update(status='failed', error=res.get('error'), message=_FAILED[kind])
    logger.info(f"[JOB {job_id}] Render thread ({kind}) finished: {'done' if res['success'] else 'failed'}")


def start_run(job_id: str, kind: str, work: Callable[[re5.ProgressFn], dict]) -> bool:
    """
    Start a preview or render in the background unless one is already running for the job.

    Args:
        job_id: Job id.
        kind: 'stills', 'clip' or 'final'.
        work: Called with the progress callback; returns a result dict.

    Returns:
        bool: True if a run was started.
    """
    with _lock:
        if (_states.get(job_id) or {}).get('status') == 'running':
            return False
        now = time.time()
        _states[job_id] = dict(_IDLE, status='running', kind=kind, started_at=now, stage_at=now, stage='Starting')
    logger.info(f'[JOB {job_id}] Render ({kind}) started from dashboard')
    threading.Thread(target=_run_thread, args=(job_id, kind, work), daemon=True).start()
    return True


def _look_payload(job_id: str, board: dict, config: dict) -> dict:
    """Look settings, and whether the previews were made with them."""
    look, paths = re5.load_look(job_id, board, config), re5.video_paths(job_id, config)
    stills, clip = re5._load_json(paths['stills'] / 'stills.json'), re5._load_json(paths['preview'])
    source = re5._source(board)

    def old(p: dict) -> bool:
        return p['look'] != look or p['source'] != source

    if stills:
        stills = {'created_at': stills['created_at'], 'old': old(stills), 'items': [
            {**s, 'url': f"/api/render/{job_id}/still/{s['n']}.jpg?v={stills['created_at']}"} for s in stills['stills']]}
    if clip:
        clip = {**{k: clip[k] for k in ('created_at', 'start_s', 'seconds', 'encoder', 'note')}, 'old': old(clip),
                'url': f"/api/render/{job_id}/clip.mp4?v={clip['created_at']}"} if Path(clip['file']).exists() else None
    return {'look': look, 'stills': stills, 'clip': clip}


def render_context(job: dict, config: dict) -> Optional[dict]:
    """
    Everything the job page needs for the look panel and the render review.

    Args:
        job: Job row.
        config: Merged channel config.

    Returns:
        dict | None: Context, or None before the storyboard is approved.
    """
    if job.get('status') not in STATUSES:
        return None
    board = se.load_storyboard(job['id'], config)
    if not se.fits_mix(board, job['id'], config):
        return None      # the storyboard section says what to do
    rc, render = config['render'], re5.load_render(job['id'], config)
    return {
        'state': get_render_state(job['id']),
        'editing': job['status'] == se.STATUS_APPROVED,
        'review': job['status'] in se.LATER,
        'approved': job['status'] == re5.STATUS_APPROVED,
        'render': render if job['status'] in se.LATER and re5.fits_storyboard(render, board) else None,
        'last_render': render,
        'data': _look_payload(job['id'], board, config),
        'suggested': board.get('preset_suggestion'),
        'config': {k: rc[k] for k in ('presets', 'limits', 'encoders', 'identity', 'preview', 'tweaks')},
        'choices': {'motions': MOTIONS, 'transitions': re5.TRANSITIONS},
        'beats': [{k: b[k] for k in ('index', 'label', 'start')} for b in board['beats']],
        'total_seconds': board['total_duration_seconds'],
    }


def _load(job_id: str) -> tuple[Optional[dict], Optional[dict]]:
    """Return (job, config) for a horror job, or (None, None)."""
    job = get_job(job_id)
    if not job or job.get('mode') != 'horror':
        return None, None
    return job, load_channel_config(job.get('channel_id') or 'horror')


def _check_job(job_id: str) -> Optional[tuple]:
    """Return an error response if the video of the job cannot be changed now, else None."""
    job, _ = _load(job_id)
    if not job:
        return jsonify({'success': False, 'error': f'Job {job_id} is not a horror job'}), 404
    if job['status'] not in STATUSES:
        return jsonify({'success': False, 'error': 'Approve the storyboard first'}), 400
    if get_render_state(job_id)['status'] == 'running':
        return jsonify({'success': False, 'error': 'A preview or render is already running'}), 409
    return None


@render_bp.route('/api/render/<job_id>/status')
def api_render_status(job_id: str):
    """Return the run state for a job."""
    return jsonify(get_render_state(job_id))


def _change(job_id: str, change: Callable[[dict, dict], dict]):
    """Run a look change and answer with the new look, or the reason it was refused."""
    bad = _check_job(job_id)
    if bad:
        return bad
    config, body = _load(job_id)[1], request.get_json(silent=True) or {}
    try:
        change(body, config)
    except PermissionError as e:
        return jsonify({'success': False, 'locked': True, 'error': e.args[-1]}), 423
    except (ValueError, OSError) as e:
        logger.warning(f'[JOB {job_id}] Look change refused: {e}')
        return jsonify({'success': False, 'error': str(e)}), 400
    config = _load(job_id)[1]     # read again: the channel default may have changed
    return jsonify({'success': True, 'identity': config['render']['identity'],
                    **_look_payload(job_id, se.load_storyboard(job_id, config), config)})


@render_bp.route('/api/render/<job_id>/look', methods=['POST'])
def api_render_look(job_id: str):
    """Save the preset and sliders."""
    return _change(job_id, lambda body, config: re5.set_grade(job_id, body, config))


@render_bp.route('/api/render/<job_id>/identity', methods=['POST'])
def api_render_identity(job_id: str):
    """Change a channel-locked setting; without a scope the answer is 423 (locked)."""
    return _change(job_id, lambda body, config: re5.set_identity(job_id, str(body.get('key')), body.get('value'), body.get('scope'), config))


@render_bp.route('/api/render/<job_id>/shot/<shot_id>', methods=['POST'])
def api_render_shot(job_id: str, shot_id: str):
    """Save the overrides of one shot."""
    return _change(job_id, lambda body, config: re5.set_shot(job_id, shot_id, body, config))


@render_bp.route('/api/render/<job_id>/<any(stills, clip, start):what>', methods=['POST'])
def api_render_start(job_id: str, what: str):
    """Start a preview or the final render in the background."""
    bad = _check_job(job_id)
    if bad:
        return bad
    job, config = _load(job_id)
    if job['status'] not in re5.STARTABLE:
        return jsonify({'success': False, 'error': 'Go back to the look panel first'}), 400
    body = request.get_json(silent=True) or {}
    if what == 'stills':
        started = start_run(job_id, 'stills', lambda p: re5.render_stills(job_id, progress=p))
    elif what == 'clip':
        try:
            start_s = float(body.get('start_s'))
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': 'Choose where the clip starts'}), 400
        started = start_run(job_id, 'clip', lambda p: re5.render_clip(job_id, start_s, progress=p))
    else:
        encoder = str(body.get('encoder') or 'fast')
        if encoder not in config['render']['encoders']:
            return jsonify({'success': False, 'error': 'Unknown encoder'}), 400
        started = start_run(job_id, 'final', lambda p: re5.run_render(job_id, encoder, progress=p))
    if not started:
        return jsonify({'success': False, 'error': 'A preview or render is already running'}), 409
    return jsonify({'success': True, 'status': 'running'}), 202


@render_bp.route('/api/render/<job_id>/<any(approve, back):what>', methods=['POST'])
def api_render_approve_back(job_id: str, what: str):
    """Approve the video, or go back to the look panel."""
    bad = _check_job(job_id)
    if bad:
        return bad
    res = re5.approve_render(job_id) if what == 'approve' else re5.reopen_look(job_id)
    return jsonify(res), (200 if res['success'] else 400)


@render_bp.route('/api/render/<job_id>/still/<int:n>.jpg')
def api_render_still(job_id: str, n: int):
    """Serve a preview still (read into memory, so the file is never locked on Windows)."""
    job, config = _load(job_id)
    path = re5.video_paths(job_id, config)['stills'] / f'still_{n}.jpg' if job else None
    if not path or not path.exists():
        abort(404)
    return send_file(io.BytesIO(path.read_bytes()), mimetype='image/jpeg')


@render_bp.route('/api/render/<job_id>/<any(clip, video):what>.mp4')
def api_render_video(job_id: str, what: str):
    """Serve the preview clip or the final video."""
    job, config = _load(job_id)
    data = None
    if job:
        data = re5._load_json(re5.video_paths(job_id, config)['preview']) if what == 'clip' else re5.load_render(job_id, config)
    if not data or not Path(data['file']).exists():
        abort(404)
    return send_file(Path(data['file']).resolve(), mimetype='video/mp4', conditional=True)
