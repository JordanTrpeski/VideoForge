"""
write_engine.py
===============
Stage 1 / Prompt 3 — write the full horror narration from an APPROVED blueprint
via Claude Code headless (`claude -p`, model/effort/timeout from headless.prompts.write).

Input:  job id of a horror job whose blueprint is approved (blueprint_approved),
        optional owner notes, optionally one beat index to rewrite on its own
Output: output/scripts/<job_id>_script.json (beats + checks; previous versions kept
        as <job_id>_script_v1.json, _v2 ...) and <job_id>_narration.txt (beats
        joined with blank lines); job status script_review
Logs:   logs/write_engine.log

Job statuses:
    blueprint_approved → writing → script_review → script_approved
    On failure the job returns to the status it had before (blueprint_approved or
    script_review) with error_module/error_message set — never 'failed'.

Checks (warnings, never hard failures): beat count, opening_text and final_line
verbatim, per-beat words vs budget (±write.beat_budget_tolerance), total vs target
(±write.total_tolerance), estimated duration, banned clichés, digits, "..." count.

CLI:
    python -m modules.write_engine run --job 012 [--notes "..."] [--beat 4]
    python -m modules.write_engine show --job 012
"""

# 1. Standard library
import argparse
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

# 2. Third-party libraries
from dotenv import load_dotenv

load_dotenv()

sys.path.insert(0, str(Path(__file__).parent.parent))

# 3. Local modules
from database import get_job, update_job_status
from modules import blueprint_engine
from modules.blueprint_engine import count_words, word_target
from utils.claude_headless import run_prompt
from utils.config_loader import load_channel_config
from utils.logger import setup_logger

logger = setup_logger('write_engine')

STATUS_WRITING = 'writing'
STATUS_REVIEW = 'script_review'
STATUS_APPROVED = 'script_approved'
# Statuses whose script text may be edited and re-approved. Editing after voicing sends the
# job back to script_approved; the narration then flags the beats that need re-voicing.
EDITABLE = (STATUS_REVIEW, STATUS_APPROVED, 'voice_review', 'voice_approved', 'mix_review', 'mix_approved',
            'storyboard_review', 'visuals_approved', 'render_review', 'render_approved')
# Statuses a write run may start from.
STARTABLE = (blueprint_engine.STATUS_APPROVED, STATUS_REVIEW, STATUS_APPROVED, STATUS_WRITING)

PLACEHOLDERS = (
    'title', 'narrator_json', 'threat_bible_json', 'reveal_schedule_text',
    'planted_details_text', 'ending_json', 'owner_notes', 'beat_tolerance_pct', 'word_min',
    'word_max', 'word_target', 'target_wpm', 'beats_json', 'opening_text', 'final_line',
    'banned_cliches', 'max_ellipses', 'task_block',
)
_PLACEHOLDER_RE = re.compile(r'\{([a-z_]+)\}')

OWNER_NOTES_MAX_CHARS = 2000
_QUOTES = str.maketrans({'\u2018': "'", '\u2019': "'", '\u201c': '"', '\u201d': '"'})


# ─── Paths and loading ─────────────────────────────────────────────────────────

def script_path(job_id: str, output_dir: str = 'output/scripts') -> Path:
    """
    Path of the current script JSON for a job.

    Args:
        job_id: Job id.
        output_dir: Directory for scripts.

    Returns:
        Path: <output_dir>/<job_id>_script.json
    """
    return Path(output_dir) / f'{job_id}_script.json'


def narration_path(job_id: str, output_dir: str = 'output/scripts') -> Path:
    """
    Path of the plain narration text for a job.

    Args:
        job_id: Job id.
        output_dir: Directory for scripts.

    Returns:
        Path: <output_dir>/<job_id>_narration.txt
    """
    return Path(output_dir) / f'{job_id}_narration.txt'


def list_versions(job_id: str, output_dir: str = 'output/scripts') -> list[Path]:
    """
    Earlier script versions for a job, oldest first.

    Args:
        job_id: Job id.
        output_dir: Directory for scripts.

    Returns:
        list[Path]: <job_id>_script_v1.json, _v2 ... that exist.
    """
    found = []
    for p in Path(output_dir).glob(f'{job_id}_script_v*.json'):
        m = re.search(r'_v(\d+)\.json$', p.name)
        if m:
            found.append((int(m.group(1)), p))
    return [p for _, p in sorted(found)]


def load_script(job_id: str, output_dir: str = 'output/scripts') -> Optional[dict]:
    """
    Load the current script file for a job.

    Args:
        job_id: Job id.
        output_dir: Directory for scripts.

    Returns:
        dict | None: The saved wrapper {job_id, version, beats, checks, ...} or None.
    """
    path = script_path(job_id, output_dir)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as e:
        logger.error(f"[JOB {job_id}] Could not read {path}: {e}", exc_info=True)
        return None


def _output_dir(config: dict) -> str:
    """Script output directory from config (write section, else blueprint section)."""
    return (config.get('write', {}).get('output_dir')
            or config.get('blueprint', {}).get('output_dir', 'output/scripts'))


# ─── Prompt building ───────────────────────────────────────────────────────────

def _bullet_list(items: list[str]) -> str:
    """Format strings as '- ' lines, or '(none)'."""
    return '\n'.join(f'- {i}' for i in items) or '(none)'


def full_task_block(n_beats: int) -> str:
    """
    Task instructions for writing the whole story.

    Args:
        n_beats: Number of blueprint beats.

    Returns:
        str: Text for the {task_block} placeholder.
    """
    return (f"\n== YOUR TASK ==\nWrite all {n_beats} beats. Return one entry per beat, indexes 1 to "
            f"{n_beats}, in order, each with only that beat's narration text.\n")


def beat_task_block(beat: dict, current_beats: list[dict]) -> str:
    """
    Task instructions for rewriting a single beat with the full script as context.

    Args:
        beat: The blueprint beat to rewrite.
        current_beats: Current script beats [{index, text}] for context.

    Returns:
        str: Text for the {task_block} placeholder.
    """
    script = '\n\n'.join(f"[BEAT {b['index']}]\n{b['text']}" for b in current_beats)
    n = beat['index']
    return (f"\n== YOUR TASK — REWRITE ONLY BEAT {n} ==\n"
            f"The full current script is below for context. Rewrite ONLY beat {n} "
            f"(\"{beat.get('label', '')}\"), keeping its word budget of {beat.get('word_budget')} words "
            f"(±the tolerance above). It must still connect smoothly to the end of beat {n - 1} and the "
            f"start of beat {n + 1}, which will NOT change — do not move their content into this beat "
            f"or repeat it. The fixed opening and final line rules still apply if this is the first or "
            f"last beat. Return exactly one entry: index {n} with the new text.\n\n"
            f"CURRENT SCRIPT:\n<<<\n{script}\n>>>\n")


def build_prompt(template: str, wrapper: dict, config: dict, owner_notes: str = '',
                 task_block: str = '') -> str:
    """
    Fill the write prompt in a single pass (values are never re-scanned).

    Args:
        template: Contents of write_prompt.txt.
        wrapper: Saved blueprint wrapper with an 'approved' block.
        config: Merged channel config.
        owner_notes: Optional notes for a regeneration.
        task_block: Whole-story or single-beat task text.

    Returns:
        str: Filled prompt.

    Raises:
        ValueError: If the template uses an unknown placeholder or misses one.
    """
    bp, approved = wrapper['blueprint'], wrapper['approved']
    cfg = config['write']
    target = word_target(config)
    tol = float(cfg['total_tolerance'])
    beats = [{k: b.get(k) for k in ('index', 'label', 'start_second', 'purpose', 'summary',
                                    'tension', 'word_budget')} for b in bp.get('beats') or []]
    reveals = [f"beat {r.get('beat_index')}: {r.get('what_is_revealed')}" for r in bp.get('reveal_schedule') or []]
    plants = [f"{d.get('detail')} — planted at beat {d.get('planted_at_beat')}, pays off at beat "
              f"{d.get('pays_off_at_beat')}" for d in bp.get('planted_details') or []]
    notes = (owner_notes or '').strip()[:OWNER_NOTES_MAX_CHARS]
    notes_text = (f"\nOWNER'S NOTES FOR THIS VERSION — follow these notes over anything else "
                  f"(except the fixed text):\n{notes}\n") if notes else ''

    values = {
        'title': approved.get('title') or '',
        'narrator_json': json.dumps(bp.get('narrator') or {}, indent=2, ensure_ascii=False),
        'threat_bible_json': json.dumps(bp.get('threat_bible') or {}, indent=2, ensure_ascii=False),
        'reveal_schedule_text': _bullet_list(reveals),
        'planted_details_text': _bullet_list(plants),
        'ending_json': json.dumps(bp.get('ending') or {}, indent=2, ensure_ascii=False),
        'owner_notes': notes_text,
        'beat_tolerance_pct': f"{float(cfg['beat_budget_tolerance']) * 100:g}",
        'word_min': f'{int(target * (1 - tol)):,}',
        'word_max': f'{int(target * (1 + tol)):,}',
        'word_target': f'{target:,}',
        'target_wpm': str(config['voice']['target_wpm']),
        'beats_json': json.dumps(beats, indent=2, ensure_ascii=False),
        'opening_text': approved.get('opening_text') or '',
        'final_line': (bp.get('ending') or {}).get('final_line') or '',
        'banned_cliches': '; '.join(config['ideation']['banned_cliches']),
        'max_ellipses': str(cfg['max_ellipses']),
        'task_block': task_block or full_task_block(len(beats)),
    }
    used = set(_PLACEHOLDER_RE.findall(template))
    unknown = used - set(values)
    missing = set(PLACEHOLDERS) - used
    if unknown:
        raise ValueError(f"Unknown placeholders in write prompt: {sorted(unknown)}")
    if missing:
        raise ValueError(f"Write prompt is missing placeholders: {sorted(missing)}")
    return _PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], template)


def build_schema(base_schema: dict, n_beats: int, only_index: Optional[int] = None) -> dict:
    """
    Specialise the write schema: exact beat count, or one specific beat.

    Args:
        base_schema: Contents of write_schema.json.
        n_beats: Number of blueprint beats.
        only_index: Beat index for a single-beat rewrite.

    Returns:
        dict: Schema for claude --json-schema.
    """
    schema = json.loads(json.dumps(base_schema))
    beats = schema['properties']['beats']
    if only_index is None:
        beats['minItems'] = beats['maxItems'] = n_beats
        beats['items']['properties']['index']['maximum'] = n_beats
    else:
        beats['minItems'] = beats['maxItems'] = 1
        beats['items']['properties']['index']['enum'] = [only_index]
    return schema


# ─── Checks ────────────────────────────────────────────────────────────────────

def _norm(text: str) -> str:
    """Normalise curly quotes and whitespace for verbatim comparisons."""
    return ' '.join(str(text or '').translate(_QUOTES).split())


def cliche_phrases(config: dict) -> list[str]:
    """
    Searchable phrases from ideation.banned_cliches: the quoted part if quoted,
    otherwise the entry without any parenthetical.

    Args:
        config: Merged channel config.

    Returns:
        list[str]: Lower-case phrases.
    """
    out = []
    for c in config['ideation']['banned_cliches']:
        m = re.search(r'"([^"]+)"', c)
        phrase = m.group(1) if m else re.sub(r'\s*\(.*?\)', '', c)
        if phrase.strip():
            out.append(phrase.strip().lower().translate(_QUOTES))
    return out


def check_script(beats: list[dict], wrapper: dict, config: dict,
                 returned_count: Optional[int] = None) -> tuple[list[str], dict]:
    """
    Check a written script against the approved blueprint.

    Args:
        beats: Script beats [{index, label, word_budget, text}] in blueprint order.
        wrapper: Approved blueprint wrapper.
        config: Merged channel config.
        returned_count: How many beats Claude returned (None = same as len(beats)).

    Returns:
        tuple: (warnings list, stats dict with total_words, word_target, total_diff_pct,
                total_ok, est_seconds, per_beat, opening_ok, final_ok, digits, ellipses, cliches)
    """
    cfg = config['write']
    bp, approved = wrapper['blueprint'], wrapper.get('approved') or {}
    bp_beats = bp.get('beats') or []
    beat_tol, total_tol = float(cfg['beat_budget_tolerance']), float(cfg['total_tolerance'])
    target = word_target(config)
    wpm = float(config['voice']['target_wpm'])
    warnings: list[str] = []

    got = len(beats) if returned_count is None else returned_count
    if got != len(bp_beats):
        warnings.append(f"Claude returned {got} beats; the blueprint has {len(bp_beats)}")
    empty = [b['index'] for b in beats if not str(b.get('text') or '').strip()]
    if empty:
        warnings.append(f"Beat{'s' if len(empty) > 1 else ''} {', '.join(map(str, empty))} "
                        f"{'have' if len(empty) > 1 else 'has'} no text")

    opening = approved.get('opening_text') or bp.get('opening_text') or ''
    final = (bp.get('ending') or {}).get('final_line') or ''
    first = beats[0]['text'] if beats else ''
    last = beats[-1]['text'] if beats else ''
    opening_ok = bool(opening) and _norm(first).startswith(_norm(opening))
    final_ok = bool(final) and _norm(last).rstrip('"\'').endswith(_norm(final).rstrip('"\''))
    if not opening_ok:
        warnings.append("Beat 1 does not start with the approved opening text word for word")
    if not final_ok:
        warnings.append("The story does not end with the blueprint's final line word for word")

    per_beat = []
    for b in beats:
        words, budget = count_words(b.get('text')), int(b.get('word_budget') or 0)
        diff = (words - budget) / budget if budget else 0.0
        ok = abs(diff) <= beat_tol
        per_beat.append({'index': b['index'], 'words': words, 'budget': budget,
                         'diff_pct': round(diff * 100, 1), 'ok': ok})
        if not ok:
            warnings.append(f"Beat {b['index']} is {words} words vs a budget of {budget} "
                            f"({diff:+.0%}, allowed ±{beat_tol:.0%})")

    total = sum(p['words'] for p in per_beat)
    tdiff = (total - target) / target if target else 0.0
    total_ok = abs(tdiff) <= total_tol
    if not total_ok:
        warnings.append(f"Story is {total:,} words, {tdiff:+.1%} from the {target:,}-word target "
                        f"(allowed ±{total_tol:.0%})")

    digits = []
    for b in beats:
        for m in re.finditer(r'\d[\d,.:]*', b.get('text') or ''):
            digits.append(f"beat {b['index']}: {m.group(0)}")
    if digits:
        warnings.append(f"Digits left in the text (spell them out for TTS): {', '.join(digits[:8])}"
                        f"{' …' if len(digits) > 8 else ''}")

    full = '\n\n'.join(b.get('text') or '' for b in beats)
    ellipses = full.count('...') + full.count('\u2026')
    if ellipses > int(cfg['max_ellipses']):
        warnings.append(f'"..." used {ellipses} times (max {cfg["max_ellipses"]})')

    low = full.lower().translate(_QUOTES)
    cliches = [c for c in cliche_phrases(config) if c in low]
    if cliches:
        warnings.append(f"Banned cliché{'s' if len(cliches) > 1 else ''} used: {', '.join(cliches)}")

    stats = {'total_words': total, 'word_target': target, 'total_diff_pct': round(tdiff * 100, 1),
             'total_ok': total_ok, 'est_seconds': int(round(total / wpm * 60)) if wpm else 0,
             'per_beat': per_beat, 'opening_ok': opening_ok, 'final_ok': final_ok,
             'digits': digits, 'ellipses': ellipses, 'cliches': cliches}
    return warnings, stats


# ─── Saving ────────────────────────────────────────────────────────────────────

def _rotate_current(job_id: str, output_dir: str) -> Optional[Path]:
    """
    Move the current script to the next free _vN name before a new one is written.

    Args:
        job_id: Job id.
        output_dir: Directory for scripts.

    Returns:
        Path | None: Where the old script now lives, or None if there was none.
    """
    current = script_path(job_id, output_dir)
    if not current.exists():
        return None
    versions = list_versions(job_id, output_dir)
    n = (int(re.search(r'_v(\d+)\.json$', versions[-1].name).group(1)) + 1) if versions else 1
    target = Path(output_dir) / f'{job_id}_script_v{n}.json'
    current.replace(target)
    logger.info(f"[JOB {job_id}] Previous script kept as {target}")
    return target


def _write_files(job_id: str, output_dir: str, wrapper: dict) -> Path:
    """
    Write <job>_script.json and <job>_narration.txt (atomically).

    Args:
        job_id: Job id.
        output_dir: Directory for scripts.
        wrapper: Script wrapper to save.

    Returns:
        Path: The script JSON path.
    """
    path = script_path(job_id, output_dir)
    tmp = path.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(wrapper, indent=2, ensure_ascii=False), encoding='utf-8')
    tmp.replace(path)
    narr = narration_path(job_id, output_dir)
    text = '\n\n'.join((b.get('text') or '').strip() for b in wrapper['beats']) + '\n'
    tmp = narr.with_suffix('.txt.tmp')
    tmp.write_text(text, encoding='utf-8')
    tmp.replace(narr)
    logger.info(f"[JOB {job_id}] Saved {path} ({path.stat().st_size / 1_048_576:.3f} MB) and {narr} "
                f"({narr.stat().st_size / 1_048_576:.3f} MB)")
    return path


# ─── Main run ──────────────────────────────────────────────────────────────────

def _approved_blueprint(job_id: str, config: dict) -> dict:
    """Load the approved blueprint wrapper or raise ValueError."""
    wrapper = blueprint_engine.load_blueprint(job_id, config['blueprint'].get('output_dir', 'output/scripts'))
    if not wrapper:
        raise ValueError(f'Job {job_id} has no blueprint')
    if not wrapper.get('approved'):
        raise ValueError(f'The blueprint for job {job_id} is not approved yet')
    return wrapper


def run_write(job_id: str, owner_notes: str = '', beat_index: Optional[int] = None,
              config: Optional[dict] = None) -> dict:
    """
    Write (or rewrite) the narration for a horror job, or rewrite a single beat.

    Args:
        job_id: Job id with an approved blueprint.
        owner_notes: Optional notes passed into the prompt.
        beat_index: If set, rewrite only this beat (the rest of the script is kept as is).
        config: Optional merged channel config (loaded from the job's channel if None).

    Returns:
        dict: {"success": True, "output_path", "narration_path", "version", "warnings",
               "stats", "total_cost_usd", "duration_seconds"} or
              {"success": False, "error_type", "error"}
    """
    started = time.monotonic()
    job = get_job(job_id)
    if not job:
        return {'success': False, 'error_type': 'not_found', 'error': f'Job {job_id} not found'}
    if job.get('mode') != 'horror':
        return {'success': False, 'error_type': 'setup', 'error': f'Job {job_id} is not a horror job'}
    if job['status'] not in STARTABLE:
        return {'success': False, 'error_type': 'setup',
                'error': f"Job {job_id} is '{job['status']}' — approve the blueprint first"}
    config = config or load_channel_config(job.get('channel_id') or 'horror')
    out_dir = _output_dir(config)
    # Status to return to on failure; an interrupted run goes back to whatever exists.
    previous_status = job['status']
    if previous_status == STATUS_WRITING:
        previous_status = STATUS_REVIEW if script_path(job_id, out_dir).exists() else blueprint_engine.STATUS_APPROVED
    what = f'beat {beat_index}' if beat_index else 'full script'
    logger.info(f"[JOB {job_id}] Write started ({what}) — topic: '{job['topic']}', "
                f"notes: {'yes' if owner_notes.strip() else 'no'}")

    try:
        prompt_cfg = config['headless']['prompts']['write']
        wrapper = _approved_blueprint(job_id, config)
        bp_beats = wrapper['blueprint'].get('beats') or []
        current = None
        if beat_index is not None:
            current = load_script(job_id, out_dir)
            if not current:
                raise ValueError('There is no script yet — write the whole story first')
            target_beat = next((b for b in bp_beats if b.get('index') == beat_index), None)
            if not target_beat:
                raise ValueError(f'Beat {beat_index} is not in the blueprint')
            task = beat_task_block(target_beat, current['beats'])
        else:
            task = full_task_block(len(bp_beats))
        prompt = build_prompt(Path(config['write']['prompt_file']).read_text(encoding='utf-8'),
                              wrapper, config, owner_notes, task)
        schema = build_schema(json.loads(Path(config['write']['schema_file']).read_text(encoding='utf-8')),
                              len(bp_beats), beat_index)
    except Exception as e:
        logger.error(f"[JOB {job_id}] Write setup failed: {e}", exc_info=True)
        update_job_status(job_id, previous_status, error_module='write_engine', error_message=str(e))
        return {'success': False, 'error_type': 'setup', 'error': str(e)}

    update_job_status(job_id, STATUS_WRITING)
    result = run_prompt(
        prompt=prompt,
        schema=schema,
        model=prompt_cfg['model'],
        effort=prompt_cfg['effort'],
        label=f'write job {job_id} ({what})',
        claude_bin=config['headless'].get('claude_bin', 'claude'),
        timeout=int(prompt_cfg.get('timeout_seconds') or config['headless'].get('timeout_seconds', 600)),
    )

    archived = (get_job(job_id) or {}).get('status') == 'archived'
    if not result['success']:
        if not archived:
            update_job_status(job_id, previous_status, error_module='write_engine',
                              error_message=f"{result.get('error_type')}: {result.get('error')}")
        return {'success': False, 'error_type': result.get('error_type'), 'error': result.get('error')}

    returned = result['data'].get('beats') or []
    by_index = {b.get('index'): str(b.get('text') or '').strip() for b in returned}
    if beat_index is None:
        texts = {b['index']: by_index.get(b['index'], '') for b in bp_beats}
        returned_count = len(returned)
    else:
        texts = {b['index']: b['text'] for b in current['beats']}
        texts[beat_index] = by_index.get(beat_index) or texts.get(beat_index, '')
        returned_count = None
    beats = [{'index': b['index'], 'label': b.get('label'), 'word_budget': b.get('word_budget'),
              'text': texts.get(b['index'], '')} for b in bp_beats]
    warnings, stats = check_script(beats, wrapper, config, returned_count)
    for w in warnings:
        logger.warning(f"[JOB {job_id}] {w}")

    Path(out_dir).mkdir(parents=True, exist_ok=True)
    _rotate_current(job_id, out_dir)
    version = len(list_versions(job_id, out_dir)) + 1
    out = {
        'job_id': job_id,
        'blueprint_version': wrapper.get('version'),
        'title': wrapper['approved'].get('title'),
        'version': version,
        'created_at': datetime.now().isoformat(timespec='seconds'),
        'model': result.get('model'),
        'effort': result.get('effort'),
        'total_cost_usd': result.get('total_cost_usd'),
        'duration_seconds': result.get('duration_seconds'),
        'session_id': result.get('session_id'),
        'owner_notes': owner_notes.strip()[:OWNER_NOTES_MAX_CHARS] or None,
        'regenerated_beat': beat_index,
        'beats': beats,
        'checks': {'warnings': warnings, 'stats': stats},
        'approved': None,
    }
    path = _write_files(job_id, out_dir, out)

    if archived:
        logger.info(f"[JOB {job_id}] Job was archived during writing — status left as archived")
    else:
        update_job_status(job_id, STATUS_REVIEW)
    logger.info(f"[JOB {job_id}] Write complete ({what}) in {time.monotonic() - started:.1f}s — "
                f"v{version}, {stats['total_words']:,}/{stats['word_target']:,} words, "
                f"~{stats['est_seconds']}s, {len(warnings)} warning(s)")
    return {'success': True, 'output_path': str(path),
            'narration_path': str(narration_path(job_id, out_dir)), 'version': version,
            'warnings': warnings, 'stats': stats, 'total_cost_usd': result.get('total_cost_usd'),
            'duration_seconds': result.get('duration_seconds')}


def approve_script(job_id: str, edits: list[dict], config: Optional[dict] = None) -> dict:
    """
    Save the owner's edits, re-run the checks, rewrite narration.txt and mark script_approved.

    Args:
        job_id: Job id.
        edits: [{index, text}] — beat texts as edited in the dashboard.
        config: Optional merged channel config.

    Returns:
        dict: {"success": True, "output_path", "warnings"} or {"success": False, "error"}
    """
    job = get_job(job_id)
    if not job or job.get('mode') != 'horror':
        return {'success': False, 'error': f'Job {job_id} is not a horror job'}
    if job['status'] not in EDITABLE:
        return {'success': False, 'error': f"Job {job_id} is '{job['status']}', not ready for approval"}
    config = config or load_channel_config(job.get('channel_id') or 'horror')
    out_dir = _output_dir(config)
    data = load_script(job_id, out_dir)
    if not data:
        return {'success': False, 'error': 'No script file for this job'}
    try:
        wrapper = _approved_blueprint(job_id, config)
    except ValueError as e:
        return {'success': False, 'error': str(e)}

    new = {}
    for e in edits or []:
        try:
            new[int(e['index'])] = str(e.get('text') or '').replace('\r\n', '\n').strip()
        except (KeyError, TypeError, ValueError):
            return {'success': False, 'error': 'Bad beat edit'}
    changed = []
    for b in data['beats']:
        if b['index'] in new and new[b['index']] != (b.get('text') or '').strip():
            if not new[b['index']]:
                return {'success': False, 'error': f"Beat {b['index']} cannot be empty"}
            b['text'] = new[b['index']]
            changed.append(b['index'])
    warnings, stats = check_script(data['beats'], wrapper, config)
    data['checks'] = {'warnings': warnings, 'stats': stats}
    prev_edited = (data.get('approved') or {}).get('edited_beats') or []
    data['approved'] = {'approved_at': datetime.now().isoformat(timespec='seconds'),
                        'edited_beats': sorted(set(prev_edited) | set(changed))}
    path = _write_files(job_id, out_dir, data)
    update_job_status(job_id, STATUS_APPROVED)
    logger.info(f"[JOB {job_id}] Script v{data.get('version')} approved — {stats['total_words']:,} words, "
                f"edited beats: {changed or 'none'}")
    return {'success': True, 'output_path': str(path), 'warnings': warnings}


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
    parser = argparse.ArgumentParser(prog='python -m modules.write_engine')
    sub = parser.add_subparsers(dest='cmd', required=True)
    r = sub.add_parser('run', help='Write the narration (or one beat) for a job')
    r.add_argument('--job', required=True)
    r.add_argument('--notes', default='', help='Owner notes')
    r.add_argument('--beat', type=int, default=None, help='Rewrite only this beat')
    s = sub.add_parser('show', help='Print the current script JSON')
    s.add_argument('--job', required=True)
    args = parser.parse_args(argv)

    if args.cmd == 'run':
        res = run_write(args.job, owner_notes=args.notes, beat_index=args.beat)
        if not res['success']:
            print(f"FAILED ({res.get('error_type')}): {res.get('error')}")
            return 1
        print(f"Script v{res['version']} saved to {res['output_path']} "
              f"({res['stats']['total_words']:,} words, ~{res['stats']['est_seconds']}s)")
        for w in res['warnings']:
            print(f"  ! {w}")
        return 0
    if args.cmd == 'show':
        data = load_script(args.job)
        print(json.dumps(data, indent=2, ensure_ascii=False) if data else 'No script.')
        return 0 if data else 1
    return 1


if __name__ == '__main__':
    sys.exit(main())
