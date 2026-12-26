"""
storyboard_engine.py
====================
Stage 4 — build, edit and approve the storyboard of a mixed horror job. Nothing is rendered here;
stage 5 renders from storyboard.json.

Input:  job id with an approved mix
Output: output/visuals/<job>/storyboard.json     — shots with media, files and credits, artifacts,
                                                   black screens, all with times on the mix
        output/visuals/<job>/storyboard_vN.json  — earlier versions
        output/visuals/<job>/media/              — chosen photos and videos at full size
        output/visuals/<job>/artifacts/          — artifact PNGs
        output/visuals/<job>/plan.json           — last plan, so a failed search can be tried again
Logs:   logs/storyboard_engine.log

Job statuses:
    mix_approved -> visual_planning -> fetching -> storyboard_review -> visuals_approved
    On failure the job returns to the status it had before, with error_module/error_message
    set — never 'failed'.

Shot status: 'ok' (media chosen), 'missing' (nothing found, render falls back to black),
'black' (the owner wants black here).

CLI:
    python -m modules.storyboard_engine run --job 012 [--notes "..."] [--reuse-plan]
    python -m modules.storyboard_engine show --job 012
"""

# 1. Standard library
import argparse
import json
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

# 2. Third-party libraries
from dotenv import load_dotenv

load_dotenv()

sys.path.insert(0, str(Path(__file__).parent.parent))

# 3. Local modules
from database import get_job, update_job_status
from modules import artifact_engine, mix_engine, narration_engine, stock_engine, visual_plan_engine as vp
from modules.mix_engine import _load_json, _save_json
from modules.stock_engine import StockError
from utils.config_loader import load_channel_config
from utils.logger import setup_logger

logger = setup_logger('storyboard_engine')

STATUS_PLANNING = 'visual_planning'
STATUS_FETCHING = 'fetching'
STATUS_REVIEW = 'storyboard_review'
STATUS_APPROVED = 'visuals_approved'
RUNNING = (STATUS_PLANNING, STATUS_FETCHING)
# Statuses of stage 5 (render_engine). The storyboard stays approved in them and can be opened again.
RENDERING = 'rendering'
LATER = ('render_review', 'render_approved')
# Statuses a run may start from (planning/fetching = an interrupted run).
STARTABLE = (mix_engine.STATUS_APPROVED, *RUNNING, STATUS_REVIEW, STATUS_APPROVED)

SHOT_OK, SHOT_MISSING, SHOT_BLACK = 'ok', 'missing', 'black'
PHRASE_MAX_CHARS = 100
_locks: dict = {}
_locks_guard = threading.Lock()


def _job_lock(job_id: str) -> threading.RLock:
    """Lock for changes to one job's storyboard."""
    with _locks_guard:
        return _locks.setdefault(job_id, threading.RLock())


# ─── Loading and saving ────────────────────────────────────────────────────────

def job_dir(job_id: str, config: dict) -> Path:
    """
    Folder of a job's visuals.

    Args:
        job_id: Job id.
        config: Merged channel config.

    Returns:
        Path: output/visuals/<job>
    """
    return Path(config['visuals']['output_dir']) / job_id


def load_storyboard(job_id: str, config: dict) -> Optional[dict]:
    """
    Load the current storyboard, whether or not it still fits the mix.

    Args:
        job_id: Job id.
        config: Merged channel config.

    Returns:
        dict | None: Contents of storyboard.json.
    """
    return _load_json(job_dir(job_id, config) / 'storyboard.json')


def fits_mix(board: Optional[dict], job_id: str, config: dict) -> bool:
    """
    Whether the storyboard was timed to the current mix.

    Args:
        board: Storyboard.
        job_id: Job id.
        config: Merged channel config.

    Returns:
        bool: False if there is no storyboard, no mix, or the mix was built again since.
    """
    mix = mix_engine.load_mix(job_id, config)
    return bool(board and mix and board.get('mix_created_at') == mix['created_at'])


def list_versions(job_id: str, config: dict) -> list[Path]:
    """
    Earlier storyboards, oldest first.

    Args:
        job_id: Job id.
        config: Merged channel config.

    Returns:
        list[Path]: storyboard_v1.json, _v2 ... that exist.
    """
    found = [(int(m.group(1)), p) for p in job_dir(job_id, config).glob('storyboard_v*.json')
             if (m := re.fullmatch(r'storyboard_v(\d+)\.json', p.name))]
    return [p for _, p in sorted(found)]


def _save(board: dict, config: dict) -> None:
    """Refresh the credits and write storyboard.json."""
    credits: dict = {}
    for s in board['shots']:
        if s['status'] == SHOT_OK:
            entry = credits.setdefault(s['media']['key'], {
                'key': s['media']['key'], **{k: s['media'][k] for k in stock_engine.CREDIT_KEYS}, 'shots': []})
            entry['shots'].append(s['id'])
    board['credits'] = list(credits.values())
    board['updated_at'] = datetime.now().isoformat(timespec='seconds')
    _save_json(job_dir(board['job_id'], config) / 'storyboard.json', board)


def _use(shot: dict, candidate: dict, path: Path) -> None:
    """Make a candidate the shot's media."""
    shot.update(status=SHOT_OK, chosen=candidate['key'],
                media={**{k: candidate[k] for k in ('key', 'media', 'width', 'height', 'duration_s', 'title',
                                                    *stock_engine.CREDIT_KEYS)}, 'file': path.as_posix()})


# ─── Building ──────────────────────────────────────────────────────────────────

def _fetch_shots(job_id: str, shots: list[dict], provider: stock_engine.ImageProvider, config: dict,
                 progress: Callable[[str, int, int], None]) -> list[str]:
    """
    Search, choose and download the media of all shots.

    Args:
        job_id: Job id.
        shots: Planned shots, changed in place.
        provider: Image source.
        config: Merged channel config.
        progress: Called with (stage, done, total).

    Returns:
        list[str]: Warnings.

    Raises:
        StockError: If the source cannot be used at all.
    """
    warnings, done, lock = [], [0], threading.Lock()

    def step(stage: str) -> None:
        with lock:
            done[0] += 1
            progress(stage, done[0], len(shots))

    def search(shot: dict) -> None:
        found, query = stock_engine.search_with_backups(provider, shot['query'], shot['backup_queries'], shot['media_pref'],
                                                        shot['duration_s'])
        shot.update(candidates=found, used_query=query, status=SHOT_MISSING, chosen=None, media=None)
        step('Searching pictures')

    workers = config['visuals']['stock']['parallel_downloads']
    progress('Searching pictures', 0, len(shots))
    with ThreadPoolExecutor(workers) as pool:
        list(pool.map(search, shots))

    # Choosing happens one by one, so two shots do not pick the same media.
    uses = {key: u['count'] for key, u in stock_engine.usage(except_job=job_id).items()}
    for shot in shots:
        shot['order'] = stock_engine.best_first(shot['candidates'], uses)
        if shot['order']:
            key = shot['order'][0]['key']
            uses[key] = uses.get(key, 0) + 1

    folder = job_dir(job_id, config) / 'media'
    done[0] = 0
    progress('Downloading', 0, len(shots))

    def download(shot: dict) -> None:
        for candidate in shot.pop('order')[:3]:   # a file that is gone gives way to the next candidate
            try:
                _use(shot, candidate, stock_engine.fetch_full(provider, candidate, folder))
                break
            except StockError as e:
                logger.warning(f"[JOB {job_id}] Shot {shot['id']}: {e}")
        step('Downloading')

    with ThreadPoolExecutor(workers) as pool:
        list(pool.map(download, shots))
    if shots and all(s['status'] == SHOT_MISSING for s in shots):
        raise StockError('No picture could be found or downloaded for any shot')
    progress('Loading previews', 0, 0)
    stock_engine.fetch_previews(provider, [c for s in shots for c in s['candidates']])
    for s in shots:
        if s['status'] == SHOT_MISSING:
            warnings.append(f"Shot {s['beat_index']}.{s['shot_index']} has no picture ('{s['query']}')")
    return warnings


def run_storyboard(job_id: str, owner_notes: str = '', reuse_plan: bool = False, config: Optional[dict] = None,
                   progress: Optional[Callable[[str, int, int], None]] = None) -> dict:
    """
    Plan the visuals, fetch the media, draw the artifacts and save the storyboard.

    The previous storyboard stays in place until the new one is complete, then becomes a version.

    Args:
        job_id: Job id with an approved mix.
        owner_notes: Optional notes for the plan.
        reuse_plan: Use the saved plan of a run that failed while fetching.
        config: Optional merged channel config.
        progress: Optional callback (stage, done, total).

    Returns:
        dict: {"success": True, "output_path", "version", "warnings", ...counts} or
              {"success": False, "error_type", "error"}
    """
    started = time.monotonic()
    progress = progress or (lambda stage, done, total: None)
    job = get_job(job_id)
    if not job or job.get('mode') != 'horror':
        return {'success': False, 'error_type': 'setup', 'error': f'Job {job_id} is not a horror job'}
    if job['status'] not in STARTABLE:
        return {'success': False, 'error_type': 'setup', 'error': 'Approve the mix first'}
    config = config or load_channel_config(job.get('channel_id') or 'horror')
    folder = job_dir(job_id, config)
    previous = job['status']
    if previous in RUNNING:
        previous = STATUS_REVIEW if fits_mix(load_storyboard(job_id, config), job_id, config) else mix_engine.STATUS_APPROVED

    def fail(error_type: str, error: str) -> dict:
        if (get_job(job_id) or {}).get('status') != 'archived':
            update_job_status(job_id, previous, error_module='storyboard_engine', error_message=error)
        return {'success': False, 'error_type': error_type, 'error': error}

    logger.info(f"[JOB {job_id}] Storyboard started — topic: '{job['topic']}'")
    plan = _load_json(folder / 'plan.json') if reuse_plan else None
    if plan and not fits_mix(plan, job_id, config):
        plan = None
    if not plan:
        update_job_status(job_id, STATUS_PLANNING)
        progress('Planning', 0, 0)
        res = vp.make_plan(job_id, config, owner_notes)
        if not res['success']:
            return fail(res['error_type'], res['error'])
        plan = res['plan']

    try:
        _save_json(folder / 'plan.json', plan)
        if (get_job(job_id) or {}).get('status') != 'archived':
            update_job_status(job_id, STATUS_FETCHING)
        provider = stock_engine.get_provider(config)
        shots = plan['shots']
        warnings = plan['warnings'] + _fetch_shots(job_id, shots, provider, config, progress)
        with _job_lock(job_id):
            version = len(list_versions(job_id, config)) + (2 if (folder / 'storyboard.json').exists() else 1)
            progress('Drawing artifacts', 0, 0)
            artifacts = []
            for a in plan['artifacts']:
                target = folder / 'artifacts' / f"v{version}_{a['id']}.png"
                drawn = artifact_engine.render_artifact(a['template'], a['fields'], target, config, job_id)
                if drawn['success']:
                    artifacts.append({**a, 'fields': drawn['fields'], 'file': drawn['output_path']})
                else:
                    warnings.append(f"Artifact in beat {a['beat_index']} left out: {drawn['error']}")
            board = {
                'job_id': job_id, 'version': version, 'created_at': datetime.now().isoformat(timespec='seconds'),
                **{k: plan.get(k) for k in ('model', 'effort', 'total_cost_usd', 'session_id', 'owner_notes',
                                            'mix_created_at', 'total_duration_seconds', 'preset_suggestion')},
                'width': config['visuals']['width'], 'height': config['visuals']['height'],
                'beats': plan['beats'], 'shots': shots, 'artifacts': artifacts, 'black_screens': plan['black_screens'],
                'warnings': warnings, 'approved': None,
                'source': {'provider': provider.name, 'requests_used': provider.requests_used,
                           'requests_left': provider.requests_left},
            }
            if (folder / 'storyboard.json').exists():
                kept = folder / f'storyboard_v{version - 1}.json'
                narration_engine._replace(folder / 'storyboard.json', kept)
                logger.info(f'[JOB {job_id}] Previous storyboard kept as {kept}')
            _save(board, config)
    except Exception as e:
        logger.error(f'[JOB {job_id}] Storyboard failed: {e}', exc_info=True)
        return fail('stock' if isinstance(e, StockError) else 'error', str(e))

    (folder / 'plan.json').unlink(missing_ok=True)
    if (get_job(job_id) or {}).get('status') != 'archived':
        update_job_status(job_id, STATUS_REVIEW)
    missing = [s['id'] for s in shots if s['status'] == SHOT_MISSING]
    logger.info(f'[JOB {job_id}] Storyboard v{version} complete in {time.monotonic() - started:.1f}s — {len(shots)} shots '
                f'({len(missing)} missing), {len(artifacts)} artifacts, {len(board["black_screens"])} black screens, '
                f'{provider.requests_used} searches')
    return {'success': True, 'output_path': (folder / 'storyboard.json').as_posix(), 'version': version,
            'shots': len(shots), 'missing': missing, 'artifacts': len(artifacts),
            'black_screens': len(board['black_screens']), 'requests_used': provider.requests_used, 'warnings': warnings}


# ─── Editing ───────────────────────────────────────────────────────────────────

def _open_for_edit(job_id: str, config: dict) -> dict:
    """Load the storyboard if it may be edited now, else raise ValueError."""
    if (get_job(job_id) or {}).get('status') != STATUS_REVIEW:
        raise ValueError('This storyboard is not open for editing')
    board = load_storyboard(job_id, config)
    if not fits_mix(board, job_id, config):
        raise ValueError('The mix changed after this storyboard was made')
    return board


def _find(items: list[dict], item_id: str, what: str) -> dict:
    """Item with an id, else ValueError."""
    found = next((i for i in items if i['id'] == item_id), None)
    if not found:
        raise ValueError(f'{what} {item_id} does not exist')
    return found


def edit_shot(job_id: str, shot_id: str, action: str, body: dict, config: dict) -> dict:
    """
    Change one shot.

    Args:
        job_id: Job id in storyboard_review.
        shot_id: e.g. 'b3s2'.
        action: 'select' (body.key), 'more', 'search' (body.phrase, body.media), 'motion'
                (body.motion) or 'black'.
        body: Values for the action.
        config: Merged channel config.

    Returns:
        dict: The saved storyboard.

    Raises:
        ValueError: On a bad request.
        StockError: If the image source cannot be used.
    """
    with _job_lock(job_id):
        board = _open_for_edit(job_id, config)
        shot = _find(board['shots'], shot_id, 'Shot')
        if action == 'motion':
            if body.get('motion') not in vp.MOTIONS:
                raise ValueError('Unknown motion')
            shot['motion'] = body['motion']
        elif action == 'black':
            shot.update(status=SHOT_BLACK, chosen=None, media=None)
        elif action == 'select':
            candidate = next((c for c in shot['candidates'] if c['key'] == body.get('key')), None)
            if not candidate:
                raise ValueError('That picture is not a candidate for this shot')
            provider = stock_engine.get_provider(config)
            _use(shot, candidate, stock_engine.fetch_full(provider, candidate, job_dir(job_id, config) / 'media'))
        elif action in ('more', 'search'):
            provider = stock_engine.get_provider(config)
            if action == 'search':
                query = ' '.join(str(body.get('phrase') or '').split())
                if not query or len(query) > PHRASE_MAX_CHARS:
                    raise ValueError(f'Type a search phrase of up to {PHRASE_MAX_CHARS} characters')
                media = body.get('media') or 'any'
                if media not in vp.MEDIA_PREFS:
                    raise ValueError('Choose photo, video or any')
                found = stock_engine.find_candidates(provider, query, media, shot['duration_s'])
                kept = [c for c in shot['candidates'] if c['key'] == shot['chosen'] and c['key'] not in {f['key'] for f in found}]
            else:
                query, media = shot.get('used_query') or shot['query'], shot.get('used_media') or shot['media_pref']
                kept = shot['candidates']
                found = stock_engine.find_candidates(provider, query, media, shot['duration_s'], {c['key'] for c in kept})
            if not found:
                raise ValueError(f"No {'more ' if action == 'more' else ''}usable pictures for '{query}'")
            stock_engine.fetch_previews(provider, found)
            shot.update(candidates=found + kept if action == 'search' else kept + found, used_query=query, used_media=media)
            board['source']['requests_used'] += provider.requests_used
            if provider.requests_left is not None:
                board['source']['requests_left'] = provider.requests_left
        else:
            raise ValueError(f'Unknown action: {action}')
        _save(board, config)
        logger.info(f'[JOB {job_id}] Shot {shot_id}: {action}')
        return board


def _timed(board: dict, body: dict, beat_index: int, limits: dict, own_id: Optional[str]) -> dict:
    """Check the timing the owner typed; it must fit the beat and not clash with another overlay."""
    beat = next((b for b in board['beats'] if b['index'] == beat_index), None)
    if not beat:
        raise ValueError(f'Beat {beat_index} does not exist')
    try:
        offset, seconds = float(body.get('offset_s')), float(body.get('duration_s'))
    except (TypeError, ValueError):
        raise ValueError('Type the start and the length in seconds') from None
    if not limits['min_seconds'] <= seconds <= limits['max_seconds']:
        raise ValueError(f"The length must be {limits['min_seconds']} to {limits['max_seconds']} seconds")
    if not (offset >= 0 and offset + seconds <= beat['duration'] + 0.005):
        raise ValueError(f"It must start and end inside beat {beat_index}, which is {beat['duration']:.1f} seconds long")
    timed = vp.time_overlay({'offset_s': offset, 'duration_s': seconds}, beat, limits)
    clash = vp.overlap(timed, [o for o in board['artifacts'] + board['black_screens'] if o['id'] != own_id])
    if clash:
        what = 'an artifact' if 'template' in clash else 'a black screen'
        raise ValueError(f"It overlaps {what} at {clash['offset_s']:g}–{clash['offset_s'] + clash['duration_s']:g}s of this beat")
    return timed


def edit_artifact(job_id: str, artifact_id: str, body: dict, config: dict) -> dict:
    """
    Save an artifact's fields and timing and draw it again.

    Args:
        job_id: Job id in storyboard_review.
        artifact_id: e.g. 'a2'.
        body: {fields, offset_s, duration_s}
        config: Merged channel config.

    Returns:
        dict: The saved storyboard.

    Raises:
        ValueError: On a bad value; the old artifact stays.
    """
    with _job_lock(job_id):
        board = _open_for_edit(job_id, config)
        artifact = _find(board['artifacts'], artifact_id, 'Artifact')
        timed = _timed(board, body, artifact['beat_index'], config['visuals']['artifacts'], artifact_id)
        drawn = artifact_engine.render_artifact(artifact['template'], body.get('fields'), Path(artifact['file']), config, job_id)
        if not drawn['success']:
            raise ValueError(drawn['error'])
        artifact.update(timed, fields=drawn['fields'])
        _save(board, config)
        return board


def edit_black(job_id: str, black_id: Optional[str], body: dict, config: dict) -> dict:
    """
    Add, change or remove a black screen.

    Args:
        job_id: Job id in storyboard_review.
        black_id: Existing id, or None to add one.
        body: {beat_index, offset_s, duration_s}, or {remove: true}
        config: Merged channel config.

    Returns:
        dict: The saved storyboard.

    Raises:
        ValueError: On a bad value.
    """
    limits = config['visuals']['black_screens']
    with _job_lock(job_id):
        board = _open_for_edit(job_id, config)
        blacks = board['black_screens']
        current = _find(blacks, black_id, 'Black screen') if black_id else None
        if current and body.get('remove'):
            blacks.remove(current)
        elif current:
            current.update(_timed(board, body, current['beat_index'], limits, black_id))
        else:
            if len(blacks) >= limits['max_total']:
                raise ValueError(f"There are already {limits['max_total']} black screens")
            try:
                beat_index = int(body.get('beat_index'))
            except (TypeError, ValueError):
                raise ValueError('Choose a beat') from None
            number = max([int(b['id'][1:]) for b in blacks] + [0]) + 1
            blacks.append({'id': f'k{number}', **_timed(board, body, beat_index, limits, None)})
        blacks.sort(key=lambda b: b['start'])
        _save(board, config)
        return board


# ─── Approving, reopening, refitting ───────────────────────────────────────────

def approve_storyboard(job_id: str, config: Optional[dict] = None) -> dict:
    """
    Approve the storyboard and save which media it uses. Missing shots are allowed.

    Args:
        job_id: Job id in storyboard_review.
        config: Optional merged channel config.

    Returns:
        dict: {"success": True, "output_path"} or {"success": False, "error"}
    """
    config = config or load_channel_config((get_job(job_id) or {}).get('channel_id') or 'horror')
    with _job_lock(job_id):
        try:
            board = _open_for_edit(job_id, config)
            for a in board['artifacts']:
                if not Path(a['file']).exists():
                    raise ValueError(f"The picture of artifact {a['id']} is missing — open it and save it again")
            provider = stock_engine.get_provider(config)
            shown = [s for s in board['shots'] if s['status'] == SHOT_OK]
            for s in shown:      # normally all there already
                candidate = next((c for c in s['candidates'] if c['key'] == s['chosen']), None)
                if not Path(s['media']['file']).exists():
                    if not candidate:
                        raise ValueError(f"The file of shot {s['beat_index']}.{s['shot_index']} is missing — choose another picture")
                    stock_engine.fetch_full(provider, candidate, job_dir(job_id, config) / 'media')
            stock_engine.record_usage(job_id, [(s['chosen'], s['beat_index'], s['shot_index']) for s in shown])
        except (ValueError, StockError, OSError) as e:
            logger.error(f'[JOB {job_id}] Storyboard not approved: {e}', exc_info=True)
            return {'success': False, 'error': str(e)}
        board['approved'] = {'approved_at': datetime.now().isoformat(timespec='seconds')}
        _save(board, config)
        update_job_status(job_id, STATUS_APPROVED)
    logger.info(f"[JOB {job_id}] Storyboard v{board['version']} approved — {len(shown)} of {len(board['shots'])} shots with media")
    return {'success': True, 'output_path': (job_dir(job_id, config) / 'storyboard.json').as_posix()}


def reopen_storyboard(job_id: str, config: Optional[dict] = None) -> dict:
    """
    Open the saved storyboard for editing: after approval, or after the mix was built again.
    In the second case its times are fitted to the new mix; pictures and artifacts are kept.

    Args:
        job_id: Job id in visuals_approved (or later) or mix_approved.
        config: Optional merged channel config.

    Returns:
        dict: {"success": True, "warnings"} or {"success": False, "error"}
    """
    job = get_job(job_id)
    if not job or job['status'] not in (STATUS_APPROVED, mix_engine.STATUS_APPROVED, *LATER):
        return {'success': False, 'error': f'Job {job_id} has no storyboard to open'}
    config = config or load_channel_config(job.get('channel_id') or 'horror')
    warnings: list[str] = []
    with _job_lock(job_id):
        board = load_storyboard(job_id, config)
        if not board:
            return {'success': False, 'error': 'There is no saved storyboard'}
        if not fits_mix(board, job_id, config):
            if not can_refit(board, job_id, config):
                return {'success': False, 'error': 'The narration changed — plan the visuals again'}
            warnings = _refit(board, job_id, config)
        board['approved'] = None
        _save(board, config)
        update_job_status(job_id, STATUS_REVIEW)
    logger.info(f'[JOB {job_id}] Storyboard open for editing')
    return {'success': True, 'warnings': warnings}


def can_refit(board: Optional[dict], job_id: str, config: dict) -> bool:
    """
    Whether a saved storyboard can be fitted to the current mix: the beats must have the same text.

    Args:
        board: Storyboard.
        job_id: Job id.
        config: Merged channel config.

    Returns:
        bool: True if reopen_storyboard would keep it.
    """
    mix = mix_engine.load_mix(job_id, config)
    voice = narration_engine.load_voice_data(job_id, config['voice']['output_dir'])
    if not board or not mix or not voice:
        return False
    return [(b['index'], b.get('text_hash')) for b in board['beats']] == \
           [(b['index'], b.get('text_hash')) for b in voice['beats']]


def _refit(board: dict, job_id: str, config: dict) -> list[str]:
    """Move a storyboard's shots and overlays onto the current mix. Returns warnings."""
    vc = config['visuals']
    mix = mix_engine.load_mix(job_id, config)
    beats = vp.beat_times(narration_engine.load_voice_data(job_id, config['voice']['output_dir']), mix)
    old = {b['index']: b for b in board['beats']}
    shots = []
    for beat in beats:
        shots += vp.fit_shots([s for s in board['shots'] if s['beat_index'] == beat['index']], beat, vc['min_shot_seconds'])
        # Overlays stay on the same words, also when the lead-in before them changed.
        shift = beat['speech_offset'] - old[beat['index']]['speech_offset']
        for o in board['artifacts'] + board['black_screens']:
            if o['beat_index'] == beat['index']:
                o['offset_s'] += shift
    artifacts, w1 = vp.place_overlays(board['artifacts'], beats, vc['artifacts'], [], 'Artifact')
    blacks, w2 = vp.place_overlays(board['black_screens'], beats, vc['black_screens'], artifacts, 'Black screen')
    board.update(beats=beats, shots=shots, artifacts=artifacts, black_screens=blacks, mix_created_at=mix['created_at'],
                 total_duration_seconds=beats[-1]['end'], warnings=board['warnings'] + w1 + w2)
    logger.info(f'[JOB {job_id}] Storyboard fitted to the new mix')
    return w1 + w2


# ─── View ──────────────────────────────────────────────────────────────────────

def view(board: dict) -> dict:
    """
    Storyboard for the review page: candidates know where else they are used.

    Args:
        board: Storyboard.

    Returns:
        dict: Copy; every candidate has 'used' {count, jobs} for other jobs and 'here' (shots of
        this storyboard, e.g. ['2.1']). Download addresses are left out.
    """
    uses, here = stock_engine.usage(except_job=board['job_id']), {}
    for s in board['shots']:
        if s['chosen']:
            here.setdefault(s['chosen'], []).append(f"{s['beat_index']}.{s['shot_index']}")
    out = dict(board)
    out['shots'] = [{**s, 'candidates': [
        {**{k: v for k, v in c.items() if not k.endswith('_url') or k in stock_engine.CREDIT_KEYS},
         'used': uses.get(c['key'], {'count': 0, 'jobs': []}), 'here': here.get(c['key'], [])}
        for c in s['candidates']]} for s in board['shots']]
    return out


# ─── CLI ───────────────────────────────────────────────────────────────────────

def main(argv: Optional[list[str]] = None) -> int:
    """
    Command line entry point.

    Args:
        argv: Arguments, or None for sys.argv.

    Returns:
        int: Exit code.
    """
    parser = argparse.ArgumentParser(description='Build the storyboard of a mixed horror job')
    sub = parser.add_subparsers(dest='command', required=True)
    run = sub.add_parser('run', help='plan the visuals and fetch the media')
    run.add_argument('--job', required=True)
    run.add_argument('--notes', default='')
    run.add_argument('--reuse-plan', action='store_true', help='use the plan of a run that failed while fetching')
    sub.add_parser('show', help='print the storyboard').add_argument('--job', required=True)
    args = parser.parse_args(argv)
    if args.command == 'show':
        config = load_channel_config((get_job(args.job) or {}).get('channel_id') or 'horror')
        print(json.dumps(load_storyboard(args.job, config), indent=2))
        return 0
    res = run_storyboard(args.job, args.notes, args.reuse_plan)
    print(json.dumps(res, indent=2))
    return 0 if res['success'] else 1


if __name__ == '__main__':
    sys.exit(main())
