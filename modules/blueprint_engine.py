"""
blueprint_engine.py
===================
Stage 1 / Prompt 2 — turn a picked horror premise into a beat-by-beat blueprint
via Claude Code headless (`claude -p`, model/effort from headless.prompts.blueprint).

Input:  job id of a horror job created by picking a premise (premises.job_id),
        optional owner notes for regenerations
Output: output/scripts/<job_id>_blueprint.json (previous versions kept as
        <job_id>_blueprint_v1.json, _v2 ...); job status blueprint_review
Logs:   logs/blueprint_engine.log

Job statuses:
    premise_picked → blueprinting → blueprint_review → blueprint_approved
    On failure the job returns to the status it had before (premise_picked or
    blueprint_review) with error_module/error_message set — never 'failed',
    because 'failed' offers the engineering pipeline's retry button.

CLI:
    python -m modules.blueprint_engine run --job 012 [--notes "..."]
    python -m modules.blueprint_engine show --job 012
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
from database import get_connection, get_job, update_job_status
from modules.idea_engine import expand_premise, FRAME_KEYS
from utils.claude_headless import run_prompt
from utils.config_loader import load_channel_config
from utils.logger import setup_logger

logger = setup_logger('blueprint_engine')

STATUS_BLUEPRINTING = 'blueprinting'
STATUS_REVIEW = 'blueprint_review'
STATUS_APPROVED = 'blueprint_approved'

PLACEHOLDERS = (
    'target_length_seconds', 'target_minutes', 'target_wpm', 'word_target', 'word_min',
    'word_max', 'premise_json', 'frame_text', 'owner_notes', 'beats_min', 'beats_max',
    'title_max_chars', 'thumbnail_max_words', 'opening_words_min', 'opening_words_max',
    'banned_cliches',
)
_PLACEHOLDER_RE = re.compile(r'\{([a-z_]+)\}')

# Idea fields passed to the prompt (bookkeeping like rank/status is left out).
PREMISE_FIELDS = ('working_title', 'logline', 'narrator', 'first_wrong_thing',
                  'why_they_cannot_leave', 'core_threat', 'threat_logic', 'escalation',
                  'ending_type', 'ending_sketch', 'opening_line', 'why_fresh')

OWNER_NOTES_MAX_CHARS = 2000


# ─── Paths and loading ─────────────────────────────────────────────────────────

def blueprint_path(job_id: str, output_dir: str = 'output/scripts') -> Path:
    """
    Path of the current blueprint for a job.

    Args:
        job_id: Job id.
        output_dir: Directory for scripts.

    Returns:
        Path: <output_dir>/<job_id>_blueprint.json
    """
    return Path(output_dir) / f'{job_id}_blueprint.json'


def list_versions(job_id: str, output_dir: str = 'output/scripts') -> list[Path]:
    """
    Earlier blueprint versions for a job, oldest first.

    Args:
        job_id: Job id.
        output_dir: Directory for scripts.

    Returns:
        list[Path]: <job_id>_blueprint_v1.json, _v2 ... that exist.
    """
    found = []
    for p in Path(output_dir).glob(f'{job_id}_blueprint_v*.json'):
        m = re.search(r'_v(\d+)\.json$', p.name)
        if m:
            found.append((int(m.group(1)), p))
    return [p for _, p in sorted(found)]


def load_blueprint(job_id: str, output_dir: str = 'output/scripts') -> Optional[dict]:
    """
    Load the current blueprint file for a job.

    Args:
        job_id: Job id.
        output_dir: Directory for scripts.

    Returns:
        dict | None: The saved wrapper {job_id, version, blueprint, warnings, ...} or None.
    """
    path = blueprint_path(job_id, output_dir)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as e:
        logger.error(f"[JOB {job_id}] Could not read {path}: {e}", exc_info=True)
        return None


def get_premise_for_job(job_id: str) -> Optional[dict]:
    """
    Find the premise row linked to a job (premises.job_id).

    Args:
        job_id: Job id.

    Returns:
        dict | None: Expanded premise (idea fields + frame), or None.
    """
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM premises WHERE job_id = ? ORDER BY id DESC LIMIT 1",
                           (job_id,)).fetchone()
    finally:
        conn.close()
    return expand_premise(dict(row)) if row else None


# ─── Prompt building ───────────────────────────────────────────────────────────

def word_target(config: dict) -> int:
    """
    Narration word target: target_length_seconds / 60 * target_wpm.

    Args:
        config: Merged channel config.

    Returns:
        int: Word target (1,500 for 600 s at 150 wpm).
    """
    seconds = float(config['channel']['target_length_seconds'])
    wpm = float(config['voice']['target_wpm'])
    return int(round(seconds / 60 * wpm))


def build_prompt(template: str, premise: dict, config: dict, owner_notes: str = '') -> str:
    """
    Fill the blueprint prompt in a single pass (values are never re-scanned).

    Args:
        template: Contents of blueprint_prompt.txt.
        premise: Expanded premise (idea fields + 'frame').
        config: Merged channel config.
        owner_notes: Optional notes for a regeneration.

    Returns:
        str: Filled prompt.

    Raises:
        ValueError: If the template uses an unknown placeholder or misses one.
    """
    bp = config['blueprint']
    target = word_target(config)
    tol = float(bp['word_budget_tolerance'])
    seconds = int(config['channel']['target_length_seconds'])
    idea = {k: premise.get(k) for k in PREMISE_FIELDS if premise.get(k) not in (None, '', [])}
    frame = premise.get('frame') or {}
    frame_lines = [f"- {k.replace('_', ' ')}: {frame[k]}" for k in FRAME_KEYS if frame.get(k)]
    if frame.get('owner_seed'):
        frame_lines.append(f"- owner's seed: {frame['owner_seed']}")

    notes = (owner_notes or '').strip()[:OWNER_NOTES_MAX_CHARS]
    notes_text = (f"\nOWNER'S NOTES FOR THIS VERSION — a previous blueprint was rejected; "
                  f"follow these notes over anything else:\n{notes}\n") if notes else ''

    values = {
        'target_length_seconds': str(seconds),
        'target_minutes': f'{seconds / 60:g}',
        'target_wpm': str(config['voice']['target_wpm']),
        'word_target': f'{target:,}',
        'word_min': f'{int(target * (1 - tol)):,}',
        'word_max': f'{int(target * (1 + tol)):,}',
        'premise_json': json.dumps(idea, indent=2, ensure_ascii=False),
        'frame_text': '\n'.join(frame_lines) or '(none)',
        'owner_notes': notes_text,
        'beats_min': str(bp['beats_min']),
        'beats_max': str(bp['beats_max']),
        'title_max_chars': str(bp['title_max_chars']),
        'thumbnail_max_words': str(bp['thumbnail_max_words']),
        'opening_words_min': str(bp['opening_words_min']),
        'opening_words_max': str(bp['opening_words_max']),
        'banned_cliches': '; '.join(config['ideation']['banned_cliches']),
    }
    used = set(_PLACEHOLDER_RE.findall(template))
    unknown = used - set(values)
    missing = set(PLACEHOLDERS) - used
    if unknown:
        raise ValueError(f"Unknown placeholders in blueprint prompt: {sorted(unknown)}")
    if missing:
        raise ValueError(f"Blueprint prompt is missing placeholders: {sorted(missing)}")
    return _PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], template)


def build_schema(base_schema: dict, config: dict) -> dict:
    """
    Specialise the blueprint schema with the configured limits.

    Args:
        base_schema: Contents of blueprint_schema.json.
        config: Merged channel config.

    Returns:
        dict: Schema for claude --json-schema.
    """
    bp = config['blueprint']
    schema = json.loads(json.dumps(base_schema))
    props = schema['properties']
    props['beats']['minItems'] = int(bp['beats_min'])
    props['beats']['maxItems'] = int(bp['beats_max'])
    props['title_options']['items']['maxLength'] = int(bp['title_max_chars'])
    props['beats']['items']['properties']['start_second']['maximum'] = int(config['channel']['target_length_seconds'])
    if bp.get('threat_rules_max'):
        props['threat_bible']['properties']['rules_or_behaviour']['maxItems'] = int(bp['threat_rules_max'])
    return schema


# ─── Validation ────────────────────────────────────────────────────────────────

def count_words(text) -> int:
    """Count words that contain a letter or digit."""
    return sum(1 for w in str(text or '').split() if any(c.isalnum() for c in w))


def validate_blueprint(bp: dict, config: dict) -> tuple[list[str], dict]:
    """
    Check rules the schema cannot express.

    Args:
        bp: Blueprint as returned by Claude.
        config: Merged channel config.

    Returns:
        tuple: (warnings list, stats dict with word_target, budget_total, budget_diff_pct,
                budget_ok, opening_words)
    """
    cfg = config['blueprint']
    seconds = int(config['channel']['target_length_seconds'])
    target = word_target(config)
    tol = float(cfg['word_budget_tolerance'])
    warnings: list[str] = []
    beats = bp.get('beats') or []

    total = sum(int(b.get('word_budget') or 0) for b in beats)
    diff = (total - target) / target if target else 0.0
    budget_ok = abs(diff) <= tol
    if not budget_ok:
        warnings.append(f"Word budgets sum to {total:,}, {diff:+.1%} from the {target:,}-word target "
                        f"(allowed ±{tol:.0%})")

    indices = [b.get('index') for b in beats]
    if indices != list(range(1, len(beats) + 1)):
        warnings.append(f"Beat indices are not 1..{len(beats)} in order: {indices}")
    starts = [b.get('start_second', 0) for b in beats]
    if beats and starts[0] != 0:
        warnings.append(f"Beat 1 starts at {starts[0]}s, not 0s")
    if any(b <= a for a, b in zip(starts, starts[1:])):
        warnings.append("Beat start times do not always increase")
    if beats and starts[-1] < seconds - int(cfg['ending_window_seconds']):
        warnings.append(f"Final beat starts at {starts[-1]}s — the ending should land in the last "
                        f"~{cfg['ending_window_seconds']}s")

    valid = set(indices)
    for r in bp.get('reveal_schedule') or []:
        if r.get('beat_index') not in valid:
            warnings.append(f"Reveal points at beat {r.get('beat_index')}, which does not exist")
    for d in bp.get('planted_details') or []:
        p, q = d.get('planted_at_beat'), d.get('pays_off_at_beat')
        if p not in valid or q not in valid:
            warnings.append(f"Planted detail '{d.get('detail', '')[:40]}' points at a missing beat ({p} -> {q})")
        elif p >= q:
            warnings.append(f"Planted detail '{d.get('detail', '')[:40]}' pays off at beat {q}, "
                            f"not after it is planted (beat {p})")

    rules = (bp.get('threat_bible') or {}).get('rules_or_behaviour') or []
    if cfg.get('threat_rules_max') and len(rules) > int(cfg['threat_rules_max']):
        warnings.append(f"Threat has {len(rules)} rules (max {cfg['threat_rules_max']} — keep it followable by ear)")

    bait = [w.lower() for w in cfg.get('clickbait_words', [])]
    for t in bp.get('title_options') or []:
        if len(t) > int(cfg['title_max_chars']):
            warnings.append(f"Title over {cfg['title_max_chars']} chars: {t}")
        if any(w in t.lower() for w in bait):
            warnings.append(f"Title uses a clickbait word: {t}")
        caps = [w for w in re.findall(r"[A-Za-z']+", t) if len(w) > 1]
        if len(caps) >= 3 and all(w.isupper() for w in caps):
            warnings.append(f"Title is in ALL CAPS: {t}")
    for t in bp.get('thumbnail_text_options') or []:
        if count_words(t) > int(cfg['thumbnail_max_words']):
            warnings.append(f"Thumbnail text over {cfg['thumbnail_max_words']} words: {t}")

    opening_words = count_words(bp.get('opening_text'))
    if not int(cfg['opening_words_min']) <= opening_words <= int(cfg['opening_words_max']):
        warnings.append(f"Opening text is {opening_words} words (asked for "
                        f"{cfg['opening_words_min']}–{cfg['opening_words_max']})")

    stats = {'word_target': target, 'budget_total': total, 'budget_diff_pct': round(diff * 100, 1),
             'budget_ok': budget_ok, 'opening_words': opening_words}
    return warnings, stats


# ─── Saving ────────────────────────────────────────────────────────────────────

def _rotate_current(job_id: str, output_dir: str) -> Optional[Path]:
    """
    Move the current blueprint to the next free _vN name before a new one is written.

    Args:
        job_id: Job id.
        output_dir: Directory for scripts.

    Returns:
        Path | None: Where the old blueprint now lives, or None if there was none.
    """
    current = blueprint_path(job_id, output_dir)
    if not current.exists():
        return None
    versions = list_versions(job_id, output_dir)
    n = (int(re.search(r'_v(\d+)\.json$', versions[-1].name).group(1)) + 1) if versions else 1
    target = Path(output_dir) / f'{job_id}_blueprint_v{n}.json'
    current.replace(target)
    logger.info(f"[JOB {job_id}] Previous blueprint kept as {target}")
    return target


def _write_json(path: Path, data: dict) -> None:
    """Write JSON atomically (temp file then replace)."""
    tmp = path.with_suffix('.json.tmp')
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding='utf-8')
    tmp.replace(path)


# ─── Main run ──────────────────────────────────────────────────────────────────

def run_blueprint(job_id: str, owner_notes: str = '', config: Optional[dict] = None) -> dict:
    """
    Generate (or regenerate) the blueprint for a horror job.

    Args:
        job_id: Job id created by picking a premise.
        owner_notes: Optional notes for a regeneration (passed into the prompt).
        config: Optional merged channel config (loaded from the job's channel if None).

    Returns:
        dict: {"success": True, "output_path", "version", "warnings", "stats",
               "total_cost_usd", "duration_seconds"} or
              {"success": False, "error_type", "error"}
    """
    started = time.monotonic()
    job = get_job(job_id)
    if not job:
        return {'success': False, 'error_type': 'not_found', 'error': f'Job {job_id} not found'}
    if job.get('mode') != 'horror':
        return {'success': False, 'error_type': 'setup', 'error': f'Job {job_id} is not a horror job'}
    # Status to return to if this run fails. A job stuck in 'blueprinting' (interrupted
    # run) goes back to review if a blueprint already exists, otherwise to premise_picked.
    previous_status = job['status']
    if previous_status == STATUS_BLUEPRINTING:
        out_dir = (config or {}).get('blueprint', {}).get('output_dir', 'output/scripts')
        previous_status = STATUS_REVIEW if blueprint_path(job_id, out_dir).exists() else 'premise_picked'
    if previous_status == 'archived':
        return {'success': False, 'error_type': 'setup', 'error': f'Job {job_id} is archived'}
    logger.info(f"[JOB {job_id}] Blueprint started — topic: '{job['topic']}', "
                f"notes: {'yes' if owner_notes.strip() else 'no'}")

    try:
        config = config or load_channel_config(job.get('channel_id') or 'horror')
        prompt_cfg = config['headless']['prompts']['blueprint']
        bp_cfg = config['blueprint']
        premise = get_premise_for_job(job_id)
        if not premise:
            raise ValueError(f'No premise is linked to job {job_id}')
        prompt = build_prompt(Path(bp_cfg['prompt_file']).read_text(encoding='utf-8'),
                              premise, config, owner_notes)
        schema = build_schema(json.loads(Path(bp_cfg['schema_file']).read_text(encoding='utf-8')), config)
    except Exception as e:
        logger.error(f"[JOB {job_id}] Blueprint setup failed: {e}", exc_info=True)
        update_job_status(job_id, previous_status, error_module='blueprint_engine', error_message=str(e))
        return {'success': False, 'error_type': 'setup', 'error': str(e)}

    update_job_status(job_id, STATUS_BLUEPRINTING)
    result = run_prompt(
        prompt=prompt,
        schema=schema,
        model=prompt_cfg['model'],
        effort=prompt_cfg['effort'],
        label=f'blueprint job {job_id}',
        claude_bin=config['headless'].get('claude_bin', 'claude'),
        timeout=int(config['headless'].get('timeout_seconds', 600)),
    )

    # The premise may have been unpicked while Claude was working.
    current = get_job(job_id) or {}
    archived = current.get('status') == 'archived'

    if not result['success']:
        if not archived:
            update_job_status(job_id, previous_status, error_module='blueprint_engine',
                              error_message=f"{result.get('error_type')}: {result.get('error')}")
        return {'success': False, 'error_type': result.get('error_type'), 'error': result.get('error')}

    bp = result['data']
    warnings, stats = validate_blueprint(bp, config)
    for w in warnings:
        logger.warning(f"[JOB {job_id}] {w}")

    out_dir = bp_cfg.get('output_dir', 'output/scripts')
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    _rotate_current(job_id, out_dir)
    version = len(list_versions(job_id, out_dir)) + 1
    wrapper = {
        'job_id': job_id,
        'premise_id': premise['id'],
        'version': version,
        'created_at': datetime.now().isoformat(timespec='seconds'),
        'model': result.get('model'),
        'effort': result.get('effort'),
        'total_cost_usd': result.get('total_cost_usd'),
        'duration_seconds': result.get('duration_seconds'),
        'session_id': result.get('session_id'),
        'owner_notes': owner_notes.strip()[:OWNER_NOTES_MAX_CHARS] or None,
        'word_target': stats['word_target'],
        'stats': stats,
        'warnings': warnings,
        'approved': None,
        'blueprint': bp,
    }
    path = blueprint_path(job_id, out_dir)
    _write_json(path, wrapper)
    size_mb = path.stat().st_size / 1_048_576
    logger.info(f"[JOB {job_id}] Blueprint v{version} saved: {path} ({size_mb:.3f} MB)")

    if archived:
        logger.info(f"[JOB {job_id}] Job was archived during generation — status left as archived")
    else:
        update_job_status(job_id, STATUS_REVIEW)
    logger.info(f"[JOB {job_id}] Blueprint complete in {time.monotonic() - started:.1f}s — "
                f"{len(bp.get('beats') or [])} beats, budgets {stats['budget_total']:,}/{stats['word_target']:,} words")
    return {'success': True, 'output_path': str(path), 'version': version, 'warnings': warnings,
            'stats': stats, 'total_cost_usd': result.get('total_cost_usd'),
            'duration_seconds': result.get('duration_seconds')}


def approve_blueprint(job_id: str, title_index: int, thumbnail_index: int,
                      opening_text: str, config: Optional[dict] = None) -> dict:
    """
    Save the owner's picks into the blueprint file and mark the job blueprint_approved.

    Args:
        job_id: Job id.
        title_index: Index into title_options.
        thumbnail_index: Index into thumbnail_text_options.
        opening_text: Opening text as edited by the owner.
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
    out_dir = config['blueprint'].get('output_dir', 'output/scripts')
    wrapper = load_blueprint(job_id, out_dir)
    if not wrapper:
        return {'success': False, 'error': 'No blueprint file for this job'}
    bp = wrapper['blueprint']
    titles, thumbs = bp.get('title_options') or [], bp.get('thumbnail_text_options') or []
    if not (0 <= title_index < len(titles)) or not (0 <= thumbnail_index < len(thumbs)):
        return {'success': False, 'error': 'Title or thumbnail choice is out of range'}
    opening = (opening_text or '').strip()
    if not opening:
        return {'success': False, 'error': 'Opening text cannot be empty'}

    wrapper['approved'] = {
        'title': titles[title_index],
        'title_index': title_index,
        'thumbnail_text': thumbs[thumbnail_index],
        'thumbnail_index': thumbnail_index,
        'opening_text': opening,
        'opening_edited': opening != (bp.get('opening_text') or '').strip(),
        'approved_at': datetime.now().isoformat(timespec='seconds'),
    }
    path = blueprint_path(job_id, out_dir)
    _write_json(path, wrapper)
    update_job_status(job_id, STATUS_APPROVED)
    logger.info(f"[JOB {job_id}] Blueprint v{wrapper.get('version')} approved — title: {titles[title_index]}")
    return {'success': True, 'output_path': str(path)}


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
    parser = argparse.ArgumentParser(prog='python -m modules.blueprint_engine')
    sub = parser.add_subparsers(dest='cmd', required=True)
    r = sub.add_parser('run', help='Generate or regenerate the blueprint for a job')
    r.add_argument('--job', required=True)
    r.add_argument('--notes', default='', help='Owner notes for a regeneration')
    s = sub.add_parser('show', help='Print the current blueprint JSON')
    s.add_argument('--job', required=True)
    args = parser.parse_args(argv)

    if args.cmd == 'run':
        res = run_blueprint(args.job, owner_notes=args.notes)
        if not res['success']:
            print(f"FAILED ({res.get('error_type')}): {res.get('error')}")
            return 1
        print(f"Blueprint v{res['version']} saved to {res['output_path']}")
        for w in res['warnings']:
            print(f"  ! {w}")
        return 0
    if args.cmd == 'show':
        data = load_blueprint(args.job)
        print(json.dumps(data, indent=2, ensure_ascii=False) if data else 'No blueprint.')
        return 0 if data else 1
    return 1


if __name__ == '__main__':
    sys.exit(main())
