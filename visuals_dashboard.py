"""
visuals_dashboard.py
====================
Flask Blueprint for stage 4 on horror job pages: background storyboard runs and the storyboard
review.

Endpoints:
    GET  /api/visuals/<job>/status            — running / done / failed, with progress
    POST /api/visuals/<job>/start             — plan and fetch (JSON {notes, reuse_plan})
    POST /api/visuals/<job>/open              — back to editing / keep the storyboard after a new mix
    POST /api/visuals/<job>/approve           — mark visuals_approved and save the media usage
    POST /api/visuals/<job>/shot/<id>         — {action: select|more|search|motion|black, ...}
    POST /api/visuals/<job>/artifact/<id>     — {fields, offset_s, duration_s}
    POST /api/visuals/<job>/black[/<id>]      — add / change / {remove: true}
    GET  /api/visuals/<job>/artifact/<id>.png — artifact picture
    GET  /api/visuals/<job>/preview           — candidate preview (?key=...&kind=image|clip)

Input:  Browser requests
Output: JSON responses + pictures
Logs:   logs/visuals_dashboard.log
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
from modules import artifact_engine, stock_engine, storyboard_engine as se, visual_plan_engine
from utils.config_loader import load_channel_config
from utils.logger import setup_logger

logger = setup_logger('visuals_dashboard')

visuals_bp = Blueprint('visuals', __name__)

_lock = threading.Lock()
_states: dict = {}   # job_id -> {status, started_at, finished_at, error, error_type, message, stage, done, total}
_IDLE = {'status': 'idle', 'started_at': None, 'finished_at': None, 'error': None, 'error_type': None,
         'message': None, 'stage': None, 'done': 0, 'total': 0}


def get_visuals_state(job_id: str) -> dict:
    """
    Storyboard run state for a job, with elapsed seconds ('interrupted' if the DB says a run is
    going on but no thread is running here).

    Args:
        job_id: Job id.

    Returns:
        dict: {status: idle|running|done|failed|interrupted, elapsed, stage, done, total, ...}
    """
    with _lock:
        st = dict(_states.get(job_id) or _IDLE)
    if st['status'] != 'running' and (get_job(job_id) or {}).get('status') in se.RUNNING:
        st.update(status='interrupted', error=None,
                  message='The storyboard run was interrupted (the dashboard restarted). Start it again.')
    st['elapsed'] = round((st['finished_at'] or time.time()) - st['started_at'], 1) if st['started_at'] else 0
    return st


def _run_thread(job_id: str, notes: str, reuse_plan: bool) -> None:
    """Background worker for storyboard_engine.run_storyboard."""
    from ideas_dashboard import error_message   # ideas_dashboard imports this module

    def progress(stage: str, done: int, total: int) -> None:
        with _lock:
            _states[job_id].update(stage=stage, done=done, total=total)
    try:
        res = se.run_storyboard(job_id, notes, reuse_plan, progress=progress)
    except Exception as e:
        logger.error(f'[JOB {job_id}] Storyboard thread crashed: {e}', exc_info=True)
        res = {'success': False, 'error_type': 'error', 'error': str(e)}
    with _lock:
        st = _states[job_id]
        st['finished_at'] = time.time()
        if res['success']:
            st['status'] = 'done'
        else:
            kind = res.get('error_type')
            st.update(status='failed', error=res.get('error'), error_type=kind,
                      message='The pictures could not be fetched.' if kind == 'stock'
                      else 'The storyboard could not be built.' if kind in ('error', 'bad_output')
                      else error_message(kind, res.get('error')))
    logger.info(f"[JOB {job_id}] Storyboard thread finished: {'done' if res['success'] else 'failed'}")


def start_visuals(job_id: str, notes: str = '', reuse_plan: bool = False) -> bool:
    """
    Start a storyboard run in the background unless one is already running for the job.

    Args:
        job_id: Job id.
        notes: Owner notes for the plan.
        reuse_plan: Use the saved plan of a failed run.

    Returns:
        bool: True if a run was started.
    """
    with _lock:
        if (_states.get(job_id) or {}).get('status') == 'running':
            return False
        _states[job_id] = dict(_IDLE, status='running', started_at=time.time(), stage='Planning')
    logger.info(f'[JOB {job_id}] Storyboard started from dashboard')
    threading.Thread(target=_run_thread, args=(job_id, notes, reuse_plan), daemon=True).start()
    return True


def _payload(board: dict, config: dict) -> dict:
    """Storyboard for the browser, with picture versions so a redrawn artifact is loaded again."""
    data = se.view(board)
    data['artifacts'] = [{**a, 'stamp': Path(a['file']).stat().st_mtime_ns if Path(a['file']).exists() else 0}
                         for a in data['artifacts']]
    return data


def visuals_context(job: dict, config: dict) -> Optional[dict]:
    """
    Everything the job page needs for the storyboard.

    Args:
        job: Job row.
        config: Merged channel config.

    Returns:
        dict | None: Context, or None before the mix is approved.
    """
    later = (se.RENDERING, *se.LATER)
    if job.get('status') not in (*se.STARTABLE, *later):
        return None
    vc, board = config['visuals'], se.load_storyboard(job['id'], config)
    fits = se.fits_mix(board, job['id'], config)
    plan = se._load_json(se.job_dir(job['id'], config) / 'plan.json')
    review = job['status'] in (se.STATUS_REVIEW, se.STATUS_APPROVED, *later)
    return {
        'state': get_visuals_state(job['id']),
        'review': review and fits,
        'outdated': review and not fits,
        'approved': job['status'] in (se.STATUS_APPROVED, *later),
        'data': _payload(board, config) if review and fits else None,
        'saved_version': board['version'] if board and not review and se.can_refit(board, job['id'], config) else None,
        'plan_ready': se.fits_mix(plan, job['id'], config),
        'versions': [p.name for p in se.list_versions(job['id'], config)],
        'templates': artifact_engine.TEMPLATES,
        'motions': visual_plan_engine.MOTIONS,
        'limits': {'artifact': vc['artifacts'], 'black': vc['black_screens']},
    }


def _load(job_id: str) -> tuple[Optional[dict], Optional[dict]]:
    """Return (job, config) for a horror job, or (None, None)."""
    job = get_job(job_id)
    if not job or job.get('mode') != 'horror':
        return None, None
    return job, load_channel_config(job.get('channel_id') or 'horror')


def _check_job(job_id: str, allowed: tuple = se.STARTABLE) -> Optional[tuple]:
    """Return an error response if the visuals of the job cannot be changed now, else None."""
    job, _ = _load(job_id)
    if not job:
        return jsonify({'success': False, 'error': f'Job {job_id} is not a horror job'}), 404
    if job['status'] == se.RENDERING:
        return jsonify({'success': False, 'error': 'The video is being rendered — wait until it is done'}), 409
    if job['status'] not in allowed:
        return jsonify({'success': False, 'error': 'Open the storyboard for editing first' if job['status'] in se.LATER
                        else 'Approve the mix first'}), 400
    if get_visuals_state(job_id)['status'] == 'running':
        return jsonify({'success': False, 'error': 'A storyboard run is already in progress'}), 409
    return None


@visuals_bp.route('/api/visuals/<job_id>/status')
def api_visuals_status(job_id: str):
    """Return the storyboard run state for a job."""
    return jsonify(get_visuals_state(job_id))


@visuals_bp.route('/api/visuals/<job_id>/start', methods=['POST'])
def api_visuals_start(job_id: str):
    """Plan and fetch in the background."""
    bad = _check_job(job_id)
    if bad:
        return bad
    body = request.get_json(silent=True) or {}
    if not start_visuals(job_id, str(body.get('notes') or '').strip(), bool(body.get('reuse_plan'))):
        return jsonify({'success': False, 'error': 'A storyboard run is already in progress'}), 409
    return jsonify({'success': True, 'status': 'running'}), 202


@visuals_bp.route('/api/visuals/<job_id>/<any(open, approve):what>', methods=['POST'])
def api_visuals_open_approve(job_id: str, what: str):
    """Open the storyboard for editing, or approve it."""
    bad = _check_job(job_id, (*se.STARTABLE, *se.LATER))
    if bad:
        return bad
    res = se.reopen_storyboard(job_id) if what == 'open' else se.approve_storyboard(job_id)
    return jsonify(res), (200 if res['success'] else 400)


def _edit(job_id: str, change: Callable[[dict, dict], dict]):
    """Run an edit and answer with the new storyboard or the reason it was refused."""
    bad = _check_job(job_id)
    if bad:
        return bad
    config, body = _load(job_id)[1], request.get_json(silent=True) or {}
    try:
        board = change(body, config)
    except (ValueError, stock_engine.StockError, OSError) as e:
        logger.warning(f'[JOB {job_id}] Storyboard edit refused: {e}')
        return jsonify({'success': False, 'error': str(e)}), 502 if isinstance(e, stock_engine.StockError) else 400
    return jsonify({'success': True, 'storyboard': _payload(board, config)})


@visuals_bp.route('/api/visuals/<job_id>/shot/<shot_id>', methods=['POST'])
def api_visuals_shot(job_id: str, shot_id: str):
    """Change one shot."""
    return _edit(job_id, lambda body, config: se.edit_shot(job_id, shot_id, str(body.get('action')), body, config))


@visuals_bp.route('/api/visuals/<job_id>/artifact/<artifact_id>', methods=['POST'])
def api_visuals_artifact(job_id: str, artifact_id: str):
    """Save an artifact and draw it again."""
    return _edit(job_id, lambda body, config: se.edit_artifact(job_id, artifact_id, body, config))


@visuals_bp.route('/api/visuals/<job_id>/black', methods=['POST'])
@visuals_bp.route('/api/visuals/<job_id>/black/<black_id>', methods=['POST'])
def api_visuals_black(job_id: str, black_id: Optional[str] = None):
    """Add, change or remove a black screen."""
    return _edit(job_id, lambda body, config: se.edit_black(job_id, black_id, body, config))


@visuals_bp.route('/api/visuals/<job_id>/artifact/<artifact_id>.png')
def api_visuals_artifact_png(job_id: str, artifact_id: str):
    """Serve an artifact (read into memory, so the file is never locked on Windows)."""
    job, config = _load(job_id)
    board = se.load_storyboard(job_id, config) if job else None
    artifact = next((a for a in (board or {}).get('artifacts', []) if a['id'] == artifact_id), None)
    if not artifact or not Path(artifact['file']).exists():
        abort(404)
    return send_file(io.BytesIO(Path(artifact['file']).read_bytes()), mimetype='image/png')


@visuals_bp.route('/api/visuals/<job_id>/preview')
def api_visuals_preview(job_id: str):
    """Serve the preview of a candidate of this job; fetched once, then from the cache."""
    job, config = _load(job_id)
    key, kind = request.args.get('key', ''), request.args.get('kind', 'image')
    board = se.load_storyboard(job_id, config) if job else None
    candidate = next((c for s in (board or {}).get('shots', []) for c in s['candidates'] if c['key'] == key), None)
    if not candidate or kind not in ('image', 'clip') or not candidate.get(f'{kind}_url'):
        abort(404)
    try:
        path = stock_engine.preview(stock_engine.get_provider(config), candidate, kind)
    except (stock_engine.StockError, OSError) as e:
        logger.warning(f'[JOB {job_id}] No preview for {key}: {e}')
        abort(502)
    return send_file(path.resolve(), mimetype='image/jpeg' if kind == 'image' else 'video/mp4',
                     conditional=True, max_age=86400)
