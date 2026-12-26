"""
ideas_dashboard.py
==================
Flask Blueprint for the horror stage-1 dashboard: the /ideas page (generate
premises in a background thread, review the batch, pick / discard, history) and
the blueprint review on horror job pages (Prompt 2, run in the background).

Endpoints:
    GET  /ideas                       — page (latest batch + history, ?status= filter)
    POST /api/ideas/generate          — start a background run, returns immediately
    GET  /api/ideas/status            — running / done / failed (+ error_type, message)
    POST /api/ideas/<id>/pick         — pick (JSON {replace: bool}); one pick per batch.
                                        Creates the job and starts its blueprint.
    POST /api/ideas/<id>/discard      — mark discarded
    POST /api/ideas/<id>/restore      — back to pitched
    GET  /api/blueprint/<job>/status  — blueprint run state for a job
    POST /api/blueprint/<job>/regenerate — run Prompt 2 again (JSON {notes})
    POST /api/blueprint/<job>/approve — save title/thumbnail picks + opening, approve,
                                        then start Prompt 3 (writing) in the background
    GET  /api/script/<job>/status     — write run state for a job
    POST /api/script/<job>/regenerate — rewrite all (JSON {notes}) or one beat ({notes, beat})
    POST /api/script/<job>/approve    — save beat edits, rewrite narration.txt, approve

Input:  Browser requests
Output: HTML page + JSON responses
Logs:   logs/ideas_dashboard.log
"""

# 1. Standard library
import json
import threading
import time
from pathlib import Path
from typing import Optional

# 2. Third-party libraries
from flask import Blueprint, jsonify, render_template, request, session

# 3. Local modules
from database import get_channels, get_job
from modules import blueprint_engine, idea_engine, write_engine
from utils.config_loader import load_channel_config
from utils.logger import setup_logger
from mix_dashboard import mix_context
from render_dashboard import render_context
from visuals_dashboard import visuals_context
from voice_dashboard import VOICE_STAGE_STATUSES, voice_context

logger = setup_logger('ideas_dashboard')

ideas_bp = Blueprint('ideas', __name__)

# ---------------------------------------------------------------------------
# Background generation state (one run at a time — it uses the subscription)
# ---------------------------------------------------------------------------

_ideas_lock = threading.Lock()
_ideas_state: dict = {
    'status': 'idle',        # idle | running | done | failed
    'channel': None,
    'started_at': None,
    'finished_at': None,
    'run_id': None,
    'error': None,
    'error_type': None,
    'message': None,
    'kept': None,
    'rejected': None,
    'warnings': [],
}


def error_message(error_type: Optional[str], error: Optional[str], timeout: int = 600) -> str:
    """
    Turn a generation failure into a message for the owner.

    Args:
        error_type: error_type from idea_engine / claude_headless.
        error: Raw error text.
        timeout: Configured headless timeout in seconds.

    Returns:
        str: Human readable message.
    """
    text = (error or '').lower()
    if error_type == 'usage_limit':
        return 'Subscription limit hit — try again after your Claude usage limit resets.'
    if error_type == 'timeout':
        return f'Claude did not answer within {timeout}s, so the run was stopped. Try again.'
    if error_type == 'not_installed':
        return 'The claude command was not found. Install Claude Code or set headless.claude_bin.'
    if 'authenticat' in text or 'oauth' in text or 'log in' in text or 'login' in text:
        return 'Claude Code is not logged in. Run "claude auth login" in a terminal, then try again.'
    if error_type == 'setup':
        return f'Could not start the run: {error}'
    if error_type == 'no_structured_output':
        return 'Claude answered without the structured ideas. Try again.'
    return f'Generation failed ({error_type or "unknown"}): {error or "no details"}'


def get_state() -> dict:
    """
    Snapshot of the generation state with elapsed seconds.

    Returns:
        dict: Copy of _ideas_state plus 'elapsed'.
    """
    with _ideas_lock:
        st = dict(_ideas_state)
    if st['started_at']:
        end = st['finished_at'] or time.time()
        st['elapsed'] = round(end - st['started_at'], 1)
    else:
        st['elapsed'] = 0
    return st


def _run_ideas_thread(channel: str, overrides: dict, seed: str) -> None:
    """
    Background worker: run idea_engine.generate_ideas and record the outcome.

    Args:
        channel: Channel slug.
        overrides: Frame pins from the form.
        seed: Owner's free-text seed.

    Returns:
        None
    """
    try:
        res = idea_engine.generate_ideas(channel, overrides=overrides, owner_seed=seed)
    except Exception as e:
        logger.error(f"Idea generation thread crashed: {e}", exc_info=True)
        res = {'success': False, 'error_type': 'crash', 'error': str(e)}

    timeout = 600
    try:
        timeout = int(load_channel_config(channel).get('headless', {}).get('timeout_seconds', 600))
    except Exception:
        pass

    with _ideas_lock:
        _ideas_state['finished_at'] = time.time()
        _ideas_state['run_id'] = res.get('run_id')
        if res.get('success'):
            _ideas_state.update(status='done', kept=res['kept'], rejected=res['rejected'],
                                warnings=res.get('warnings') or [], message=None)
        else:
            _ideas_state.update(status='failed', error=res.get('error'),
                                error_type=res.get('error_type'),
                                message=error_message(res.get('error_type'), res.get('error'), timeout))
    logger.info(f"Idea generation finished for {channel}: "
                f"{'done' if res.get('success') else 'failed (' + str(res.get('error_type')) + ')'}")


# ---------------------------------------------------------------------------
# Channel resolution
# ---------------------------------------------------------------------------

def ideas_channels() -> list[dict]:
    """
    Registered channels whose config has an 'ideation' section.

    Returns:
        list[dict]: Channel rows.
    """
    out = []
    for ch in get_channels(active_only=True):
        cfg_path = Path('channels') / ch['id'] / 'config.json'
        try:
            if 'ideation' in json.loads(cfg_path.read_text(encoding='utf-8')):
                out.append(ch)
        except (OSError, json.JSONDecodeError):
            continue
    return out


def resolve_channel() -> tuple[Optional[dict], Optional[str]]:
    """
    Pick the channel for the ideas page from the navbar selection.

    Returns:
        tuple: (channel row or None, note to show when falling back)
    """
    chans = ideas_channels()
    if not chans:
        return None, None
    selected = session.get('selected_channel', 'all')
    for ch in chans:
        if ch['id'] == selected:
            return ch, None
    if selected == 'all':
        return chans[0], f"Showing {chans[0]['name']} — the only channel set up for ideas."
    return chans[0], (f"The selected channel has no idea engine. Showing {chans[0]['name']} instead.")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@ideas_bp.route('/ideas')
def ideas_page():
    """Render the ideas page for the selected channel."""
    idea_engine.ensure_premises_table()
    channel, note = resolve_channel()
    if not channel:
        return render_template('ideas.html', active='ideas', channel=None, note=None)

    config = load_channel_config(channel['id'])
    options = idea_engine.frame_options(config['ideation'])

    all_rows = [idea_engine.expand_premise(r) for r in idea_engine.get_premises(channel['id'])]
    titles = {r['id']: r.get('working_title') for r in all_rows}

    latest_run = all_rows[0]['run_id'] if all_rows else None
    batch = [r for r in all_rows if r['run_id'] == latest_run]
    batch.sort(key=lambda r: (r['status'] == idea_engine.STATUS_REJECTED,
                              r.get('rank') if r.get('rank') is not None else 99,
                              -(r.get('self_score') or 0)))
    frame = batch[0]['frame'] if batch else {}

    status_filter = request.args.get('status', '')
    history = [r for r in all_rows if not status_filter or r['status'] == status_filter]
    counts = {s: sum(1 for r in all_rows if r['status'] == s) for s in idea_engine.ALL_STATUSES}

    return render_template(
        'ideas.html',
        active='ideas',
        channel=channel,
        note=note,
        options=options,
        frame_keys=idea_engine.FRAME_KEYS,
        frame=frame,
        batch=batch,
        latest_run=latest_run,
        history=history,
        all_rows=all_rows,
        titles=titles,
        counts=counts,
        status_filter=status_filter,
        statuses=idea_engine.ALL_STATUSES,
        ideas_per_run=config['ideation']['ideas_per_run'],
    )


@ideas_bp.route('/api/ideas/generate', methods=['POST'])
def api_ideas_generate():
    """Start a background generation run. Returns 202 immediately, 409 if one is running."""
    body = request.get_json(silent=True) or {}
    channel = body.get('channel') or ''
    valid = {c['id'] for c in ideas_channels()}
    if channel not in valid:
        return jsonify({'success': False, 'error': f'Channel {channel!r} has no idea engine'}), 400

    overrides = {k: body.get(k) for k in idea_engine.FRAME_KEYS if body.get(k)}
    try:
        overrides = idea_engine.clean_overrides(load_channel_config(channel)['ideation'], overrides)
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    seed = str(body.get('seed') or '').strip()[:idea_engine.OWNER_SEED_MAX_CHARS]

    with _ideas_lock:
        if _ideas_state['status'] == 'running':
            return jsonify({'success': False, 'error': 'A generation run is already in progress'}), 409
        _ideas_state.update(status='running', channel=channel, started_at=time.time(),
                            finished_at=None, run_id=None, error=None, error_type=None,
                            message=None, kept=None, rejected=None, warnings=[])

    logger.info(f"Idea generation started from dashboard — channel: {channel}, "
                f"pins: {sorted(overrides)}, seed: {'yes' if seed else 'no'}")
    threading.Thread(target=_run_ideas_thread, args=(channel, overrides, seed), daemon=True).start()
    return jsonify({'success': True, 'status': 'running'}), 202


@ideas_bp.route('/api/ideas/status')
def api_ideas_status():
    """Return the current generation state."""
    return jsonify(get_state())


@ideas_bp.route('/api/ideas/<int:premise_id>/pick', methods=['POST'])
def api_ideas_pick(premise_id: int):
    """
    Pick a premise: create its job, start the blueprint in the background and
    return the job page to go to. With {replace: true} the batch's current pick
    is unpicked and its job archived.
    """
    body = request.get_json(silent=True) or {}
    res = idea_engine.pick_premise(premise_id, replace=bool(body.get('replace')))
    if not res['success']:
        code = 409 if res.get('error_type') == 'already_picked' else 404
        return jsonify({k: v for k, v in res.items() if k != 'premise'}), code
    job_id = res['job_id']
    job = get_job(job_id) or {}
    started = False
    if job.get('status') == idea_engine.JOB_STATUS_PICKED:
        started = start_blueprint(job_id)
    return jsonify({'success': True, 'job_id': job_id, 'blueprint_started': started,
                    'unpicked_id': res.get('unpicked_id'), 'archived_job_id': res.get('archived_job_id'),
                    'redirect': f'/jobs/{job_id}'}), 200


@ideas_bp.route('/api/ideas/<int:premise_id>/discard', methods=['POST'])
def api_ideas_discard(premise_id: int):
    """Mark a premise as discarded."""
    res = idea_engine.set_premise_status(premise_id, idea_engine.STATUS_DISCARDED)
    return jsonify({k: v for k, v in res.items() if k != 'premise'}), (200 if res['success'] else 404)


@ideas_bp.route('/api/ideas/<int:premise_id>/restore', methods=['POST'])
def api_ideas_restore(premise_id: int):
    """Put a discarded or picked premise back to pitched."""
    res = idea_engine.set_premise_status(premise_id, idea_engine.STATUS_PITCHED)
    return jsonify({k: v for k, v in res.items() if k != 'premise'}), (200 if res['success'] else 404)


# ---------------------------------------------------------------------------
# Blueprint (Prompt 2) — background runs per job
# ---------------------------------------------------------------------------

_bp_lock = threading.Lock()
_bp_states: dict = {}   # job_id -> {status, started_at, finished_at, error, error_type, message, version}


def get_blueprint_state(job_id: str) -> dict:
    """
    Blueprint run state for a job, with elapsed seconds.

    A job left in 'blueprinting' with no thread running here (for example after a
    dashboard restart) is reported as 'interrupted' so it can be regenerated.

    Args:
        job_id: Job id.

    Returns:
        dict: {status: idle|running|done|failed|interrupted, elapsed, error_type, message, ...}
    """
    with _bp_lock:
        st = dict(_bp_states.get(job_id) or {'status': 'idle', 'started_at': None, 'finished_at': None,
                                             'error': None, 'error_type': None, 'message': None})
    if st['status'] != 'running':
        job = get_job(job_id) or {}
        if job.get('status') == blueprint_engine.STATUS_BLUEPRINTING:
            st['status'] = 'interrupted'
            st['message'] = 'The blueprint run was interrupted (the dashboard restarted). Regenerate to try again.'
    if st.get('started_at'):
        st['elapsed'] = round((st.get('finished_at') or time.time()) - st['started_at'], 1)
    else:
        st['elapsed'] = 0
    return st


def _run_blueprint_thread(job_id: str, notes: str) -> None:
    """
    Background worker for blueprint_engine.run_blueprint.

    Args:
        job_id: Job id.
        notes: Owner notes ('' for the first run).

    Returns:
        None
    """
    try:
        res = blueprint_engine.run_blueprint(job_id, owner_notes=notes)
    except Exception as e:
        logger.error(f"[JOB {job_id}] Blueprint thread crashed: {e}", exc_info=True)
        res = {'success': False, 'error_type': 'crash', 'error': str(e)}
    timeout = 600
    try:
        job = get_job(job_id) or {}
        timeout = int(load_channel_config(job.get('channel_id') or 'horror')
                      .get('headless', {}).get('timeout_seconds', 600))
    except Exception:
        pass
    with _bp_lock:
        st = _bp_states[job_id]
        st['finished_at'] = time.time()
        if res.get('success'):
            st.update(status='done', version=res.get('version'), message=None)
        else:
            st.update(status='failed', error=res.get('error'), error_type=res.get('error_type'),
                      message=error_message(res.get('error_type'), res.get('error'), timeout))
    logger.info(f"[JOB {job_id}] Blueprint thread finished: "
                f"{'done' if res.get('success') else 'failed (' + str(res.get('error_type')) + ')'}")


def start_blueprint(job_id: str, notes: str = '') -> bool:
    """
    Start a blueprint run for a job in the background unless one is already running.

    Args:
        job_id: Job id.
        notes: Owner notes for a regeneration.

    Returns:
        bool: True if a run was started.
    """
    with _bp_lock:
        if (_bp_states.get(job_id) or {}).get('status') == 'running':
            return False
        _bp_states[job_id] = {'status': 'running', 'started_at': time.time(), 'finished_at': None,
                              'error': None, 'error_type': None, 'message': None, 'version': None}
    logger.info(f"[JOB {job_id}] Blueprint run started from dashboard — notes: {'yes' if notes else 'no'}")
    threading.Thread(target=_run_blueprint_thread, args=(job_id, notes), daemon=True).start()
    return True


def blueprint_context(job: dict, view: Optional[str] = None) -> dict:
    """
    Everything the job page needs to render the horror blueprint section.

    Args:
        job: Job row.
        view: 'blueprint' to show the (read-only) blueprint once the job is in the
              script stage; otherwise the script review is shown then.

    Returns:
        dict: wrapper, bp, stats, warnings, versions, premise, state, approved, config
              limits, script_stage, readonly, script (script review context), voice
              (narration context, from script_approved onward).
    """
    config = load_channel_config(job.get('channel_id') or 'horror')
    out_dir = config.get('blueprint', {}).get('output_dir', 'output/scripts')
    wrapper = blueprint_engine.load_blueprint(job['id'], out_dir)
    bp = (wrapper or {}).get('blueprint') or {}
    beats = bp.get('beats') or []
    marks: dict = {}
    for r in bp.get('reveal_schedule') or []:
        marks.setdefault(r.get('beat_index'), []).append(('reveal', r.get('what_is_revealed')))
    for n, d in enumerate(bp.get('planted_details') or [], 1):
        marks.setdefault(d.get('planted_at_beat'), []).append(('plant', f"#{n} {d.get('detail')}"))
        marks.setdefault(d.get('pays_off_at_beat'), []).append(('payoff', f"#{n} {d.get('detail')}"))
    return {
        'wrapper': wrapper,
        'bp': bp,
        'beats': beats,
        'beat_marks': marks,
        'stats': (wrapper or {}).get('stats') or {},
        'warnings': (wrapper or {}).get('warnings') or [],
        'approved': (wrapper or {}).get('approved'),
        'versions': [p.name for p in blueprint_engine.list_versions(job['id'], out_dir)],
        'premise': blueprint_engine.get_premise_for_job(job['id']),
        'state': get_blueprint_state(job['id']),
        'length_seconds': int(config['channel']['target_length_seconds']),
        'word_target': blueprint_engine.word_target(config),
        'script_stage': job.get('status') in SCRIPT_STAGE_STATUSES,
        'view': 'blueprint' if view == 'blueprint' else 'script',
        'readonly': job.get('status') in SCRIPT_STAGE_STATUSES,
        'script': script_context(job, config) if job.get('status') in SCRIPT_STAGE_STATUSES else None,
        'voice': voice_context(job, config),
        'mix': mix_context(job, config),
        'visuals': visuals_context(job, config),
        'render': render_context(job, config),
    }


@ideas_bp.route('/api/blueprint/<job_id>/status')
def api_blueprint_status(job_id: str):
    """Return the blueprint run state for a job."""
    return jsonify(get_blueprint_state(job_id))


@ideas_bp.route('/api/blueprint/<job_id>/regenerate', methods=['POST'])
def api_blueprint_regenerate(job_id: str):
    """Run Prompt 2 again for a job with optional owner notes. 409 if one is running."""
    job = get_job(job_id)
    if not job or job.get('mode') != 'horror':
        return jsonify({'success': False, 'error': f'Job {job_id} is not a horror job'}), 404
    if job.get('status') == 'archived':
        return jsonify({'success': False, 'error': 'This job is archived'}), 400
    notes = str((request.get_json(silent=True) or {}).get('notes') or '').strip()
    if not start_blueprint(job_id, notes):
        return jsonify({'success': False, 'error': 'A blueprint run is already in progress'}), 409
    return jsonify({'success': True, 'status': 'running'}), 202


@ideas_bp.route('/api/blueprint/<job_id>/approve', methods=['POST'])
def api_blueprint_approve(job_id: str):
    """Save the chosen title / thumbnail text and edited opening; mark blueprint_approved."""
    body = request.get_json(silent=True) or {}
    try:
        ti, hi = int(body.get('title_index')), int(body.get('thumbnail_index'))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Pick a title and a thumbnail text'}), 400
    if get_blueprint_state(job_id)['status'] == 'running':
        return jsonify({'success': False, 'error': 'Wait for the blueprint run to finish'}), 409
    res = blueprint_engine.approve_blueprint(job_id, ti, hi, str(body.get('opening_text') or ''))
    if not res['success']:
        return jsonify(res), 400
    res['write_started'] = start_write(job_id)
    return jsonify(res), 200


# ---------------------------------------------------------------------------
# Prompt 3 — writing the narration (background, one run per job)
# ---------------------------------------------------------------------------

_write_lock = threading.Lock()
_write_states: dict = {}   # job_id -> {status, started_at, finished_at, error, error_type, message, version, beat}

SCRIPT_STAGE_STATUSES = (blueprint_engine.STATUS_APPROVED, write_engine.STATUS_WRITING,
                         write_engine.STATUS_REVIEW, *VOICE_STAGE_STATUSES)


def get_write_state(job_id: str) -> dict:
    """
    Write run state for a job, with elapsed seconds ('interrupted' if the DB says
    writing but no thread is running here).

    Args:
        job_id: Job id.

    Returns:
        dict: {status: idle|running|done|failed|interrupted, elapsed, beat, error_type, message, ...}
    """
    with _write_lock:
        st = dict(_write_states.get(job_id) or {'status': 'idle', 'started_at': None, 'finished_at': None,
                                                'error': None, 'error_type': None, 'message': None,
                                                'beat': None})
    if st['status'] != 'running':
        job = get_job(job_id) or {}
        if job.get('status') == write_engine.STATUS_WRITING:
            st['status'] = 'interrupted'
            st['message'] = 'The writing run was interrupted (the dashboard restarted). Regenerate to try again.'
    if st.get('started_at'):
        st['elapsed'] = round((st.get('finished_at') or time.time()) - st['started_at'], 1)
    else:
        st['elapsed'] = 0
    return st


def _run_write_thread(job_id: str, notes: str, beat: Optional[int]) -> None:
    """
    Background worker for write_engine.run_write.

    Args:
        job_id: Job id.
        notes: Owner notes ('' for none).
        beat: Beat index for a single-beat rewrite, or None.

    Returns:
        None
    """
    try:
        res = write_engine.run_write(job_id, owner_notes=notes, beat_index=beat)
    except Exception as e:
        logger.error(f"[JOB {job_id}] Write thread crashed: {e}", exc_info=True)
        res = {'success': False, 'error_type': 'crash', 'error': str(e)}
    timeout = 900
    try:
        cfg = load_channel_config((get_job(job_id) or {}).get('channel_id') or 'horror')
        timeout = int(cfg['headless']['prompts']['write'].get('timeout_seconds')
                      or cfg['headless'].get('timeout_seconds', 600))
    except Exception:
        pass
    with _write_lock:
        st = _write_states[job_id]
        st['finished_at'] = time.time()
        if res.get('success'):
            st.update(status='done', version=res.get('version'), message=None)
        else:
            st.update(status='failed', error=res.get('error'), error_type=res.get('error_type'),
                      message=error_message(res.get('error_type'), res.get('error'), timeout))
    logger.info(f"[JOB {job_id}] Write thread finished: "
                f"{'done' if res.get('success') else 'failed (' + str(res.get('error_type')) + ')'}")


def start_write(job_id: str, notes: str = '', beat: Optional[int] = None) -> bool:
    """
    Start a write run (whole story or one beat) in the background unless one is running.

    Args:
        job_id: Job id.
        notes: Owner notes.
        beat: Beat index for a single-beat rewrite, or None for the whole story.

    Returns:
        bool: True if a run was started.
    """
    with _write_lock:
        if (_write_states.get(job_id) or {}).get('status') == 'running':
            return False
        _write_states[job_id] = {'status': 'running', 'started_at': time.time(), 'finished_at': None,
                                 'error': None, 'error_type': None, 'message': None, 'version': None,
                                 'beat': beat}
    logger.info(f"[JOB {job_id}] Write run started from dashboard — "
                f"{'beat ' + str(beat) if beat else 'full script'}, notes: {'yes' if notes else 'no'}")
    threading.Thread(target=_run_write_thread, args=(job_id, notes, beat), daemon=True).start()
    return True


def script_context(job: dict, config: dict) -> dict:
    """
    Everything the job page needs to render the script review.

    Args:
        job: Job row.
        config: Merged channel config.

    Returns:
        dict: wrapper, beats, stats, warnings, versions, state, est duration, approved.
    """
    out_dir = write_engine._output_dir(config)
    data = write_engine.load_script(job['id'], out_dir)
    checks = (data or {}).get('checks') or {}
    stats = checks.get('stats') or {}
    per = {p['index']: p for p in stats.get('per_beat') or []}
    beats = [dict(b, check=per.get(b['index'], {})) for b in (data or {}).get('beats') or []]
    return {
        'wrapper': data,
        'beats': beats,
        'stats': stats,
        'warnings': checks.get('warnings') or [],
        'approved': (data or {}).get('approved'),
        'versions': [p.name for p in write_engine.list_versions(job['id'], out_dir)],
        'state': get_write_state(job['id']),
        'beat_tolerance': float(config['write']['beat_budget_tolerance']),
        'target_wpm': int(config['voice']['target_wpm']),
    }


@ideas_bp.route('/api/script/<job_id>/status')
def api_script_status(job_id: str):
    """Return the write run state for a job."""
    return jsonify(get_write_state(job_id))


@ideas_bp.route('/api/script/<job_id>/regenerate', methods=['POST'])
def api_script_regenerate(job_id: str):
    """Rewrite the whole script, or one beat ({beat: n}), with optional notes. 409 if running."""
    job = get_job(job_id)
    if not job or job.get('mode') != 'horror':
        return jsonify({'success': False, 'error': f'Job {job_id} is not a horror job'}), 404
    if job.get('status') not in write_engine.STARTABLE:
        return jsonify({'success': False, 'error': 'Approve the blueprint first'}), 400
    body = request.get_json(silent=True) or {}
    notes = str(body.get('notes') or '').strip()
    beat = body.get('beat')
    try:
        beat = int(beat) if beat not in (None, '') else None
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Bad beat number'}), 400
    if beat is not None and job.get('status') not in (write_engine.STATUS_REVIEW, write_engine.STATUS_APPROVED):
        return jsonify({'success': False, 'error': 'Write the whole script before rewriting one beat'}), 400
    if get_blueprint_state(job_id)['status'] == 'running' or not start_write(job_id, notes, beat):
        return jsonify({'success': False, 'error': 'A run is already in progress for this job'}), 409
    return jsonify({'success': True, 'status': 'running'}), 202


@ideas_bp.route('/api/script/<job_id>/approve', methods=['POST'])
def api_script_approve(job_id: str):
    """Save beat edits ({beats: [{index, text}]}), rewrite narration.txt, mark script_approved."""
    if get_write_state(job_id)['status'] == 'running':
        return jsonify({'success': False, 'error': 'Wait for the writing run to finish'}), 409
    body = request.get_json(silent=True) or {}
    res = write_engine.approve_script(job_id, body.get('beats') or [])
    return jsonify(res), (200 if res['success'] else 400)
