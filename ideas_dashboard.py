"""
ideas_dashboard.py
==================
Flask Blueprint for the /ideas page: generate horror premises in a background
thread, review the latest batch, pick / discard ideas, browse history.

Endpoints:
    GET  /ideas                       — page (latest batch + history, ?status= filter)
    POST /api/ideas/generate          — start a background run, returns immediately
    GET  /api/ideas/status            — running / done / failed (+ error_type, message)
    POST /api/ideas/<id>/pick         — pick (JSON {replace: bool}); one pick per batch
    POST /api/ideas/<id>/discard      — mark discarded
    POST /api/ideas/<id>/restore      — back to pitched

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
from database import get_channels
from modules import idea_engine
from utils.config_loader import load_channel_config
from utils.logger import setup_logger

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
    """Pick a premise. With {replace: true} the batch's current pick is unpicked."""
    body = request.get_json(silent=True) or {}
    res = idea_engine.pick_premise(premise_id, replace=bool(body.get('replace')))
    code = 200 if res['success'] else (409 if res.get('error_type') == 'already_picked' else 404)
    return jsonify({k: v for k, v in res.items() if k != 'premise'}), code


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
