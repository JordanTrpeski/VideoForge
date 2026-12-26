"""
visual_plan_engine.py
=====================
Stage 4 — plan the pictures of a mixed horror job with Claude Code headless: background shots
to search for, story artifacts and black moments, all timed to the final mix.

Input:  job id with an approved mix (script, blueprint, <job>_voice.json, <job>_mix.json)
Output: plan dict: beats, shots, artifacts and black screens with absolute times on the mix.
        storyboard_engine turns it into output/visuals/<job>/storyboard.json
Logs:   logs/visual_plan_engine.log

Claude's durations are only a guide: the shots of a beat are always scaled so that together
they fill the beat exactly, and the beats together cover the whole mix.
"""

# 1. Standard library
import json
import re
from pathlib import Path
from typing import Optional

# 2. Third-party libraries
# (none)

# 3. Local modules
from modules import artifact_engine, blueprint_engine, mix_engine, narration_engine, write_engine
from utils.claude_headless import run_prompt
from utils.logger import setup_logger

logger = setup_logger('visual_plan_engine')

PLACEHOLDERS = (
    'title', 'setting', 'era', 'narrator_json', 'reveal_schedule_text', 'planted_details_text', 'owner_notes',
    'total_seconds', 'beats_text', 'shots_min', 'shots_max', 'target_shot_seconds', 'artifacts_min',
    'artifacts_max', 'artifact_seconds_min', 'black_max', 'black_seconds_min', 'black_seconds_max', 'n_beats',
    'presets_text',
)
_PLACEHOLDER_RE = re.compile(r'\{([a-z_]+)\}')
MOTIONS = ('zoom_in', 'zoom_out', 'pan_left', 'pan_right', 'static')
MEDIA_PREFS = ('photo', 'video', 'any')
OWNER_NOTES_MAX_CHARS = 2000


# ─── Inputs and timing ─────────────────────────────────────────────────────────

def load_inputs(job_id: str, config: dict) -> dict:
    """
    Load everything the plan is based on.

    Args:
        job_id: Job id.
        config: Merged channel config.

    Returns:
        dict: {script, blueprint, premise, voice, mix}

    Raises:
        ValueError: If something is missing or the mix no longer fits the narration.
    """
    mix = mix_engine.load_mix(job_id, config)
    if not mix:
        raise ValueError('The mix is missing or older than the narration — lock and approve the mix again')
    voice = narration_engine.load_voice_data(job_id, config['voice']['output_dir'])
    script = write_engine.load_script(job_id, config['write']['output_dir'])
    blueprint = blueprint_engine.load_blueprint(job_id, config['blueprint']['output_dir'])
    if not voice or not voice.get('beats') or not script or not blueprint:
        raise ValueError('The narration data, script or blueprint of this job is missing')
    return {'mix': mix, 'voice': voice, 'script': script, 'blueprint': blueprint,
            'premise': blueprint_engine.get_premise_for_job(job_id) or {}}


def beat_times(voice: dict, mix: dict) -> list[dict]:
    """
    Where every beat sits on the mix timeline. Beats touch each other: the first one starts at 0
    (with the lead-in), each lasts until the next one is spoken, the last one includes the tail.

    Args:
        voice: Contents of <job>_voice.json.
        mix: Contents of <job>_mix.json.

    Returns:
        list[dict]: {index, label, start, end, duration, speech_offset, speech_seconds, text_hash}
    """
    lead, total = mix['narration_start_seconds'], mix['total_duration_seconds']
    spoken = [round(lead + b['start_seconds'], 3) for b in voice['beats']]
    starts = [0.0, *spoken[1:]]
    out = []
    for n, b in enumerate(voice['beats']):
        end = starts[n + 1] if n + 1 < len(starts) else round(total, 3)
        out.append({'index': b['index'], 'label': b.get('label') or '', 'start': starts[n], 'end': end,
                    'duration': round(end - starts[n], 3), 'speech_offset': round(spoken[n] - starts[n], 3),
                    'speech_seconds': b['duration_seconds'], 'text_hash': b.get('text_hash')})
    return out


def sentence_times(text: str, beat: dict, paragraph_pause: float) -> list[tuple[float, str]]:
    """
    Estimate when each sentence of a beat starts, from its position in words.

    Args:
        text: Narration text of the beat.
        beat: Result row of beat_times.
        paragraph_pause: Silence between paragraphs in seconds.

    Returns:
        list[tuple]: (seconds from the start of the beat, sentence)
    """
    paragraphs = narration_engine.split_paragraphs(text)
    words = max(len(text.split()), 1)
    per_word = max(beat['speech_seconds'] - paragraph_pause * (len(paragraphs) - 1), 0) / words
    now, out = beat['speech_offset'], []
    for p in paragraphs:
        for sentence in re.split(r'(?<=[.!?])\s+', p.strip()):
            out.append((round(now, 1), sentence))
            now += len(sentence.split()) * per_word
        now += paragraph_pause
    return out


# ─── Prompt ────────────────────────────────────────────────────────────────────

def build_prompt(template: str, inputs: dict, beats: list[dict], config: dict, owner_notes: str = '') -> str:
    """
    Fill the visual plan prompt in a single pass.

    Args:
        template: Contents of visual_plan_prompt.txt.
        inputs: Result of load_inputs.
        beats: Result of beat_times.
        config: Merged channel config.
        owner_notes: Optional notes for a regeneration.

    Returns:
        str: Filled prompt.

    Raises:
        ValueError: If the template uses an unknown placeholder or misses one.
    """
    vc, bp = config['visuals'], inputs['blueprint']['blueprint']
    frame = inputs['premise'].get('frame') or {}
    texts = {b['index']: b['text'] for b in inputs['script']['beats']}
    pause = inputs['voice']['settings']['pause_paragraph_seconds']
    blocks = []
    for b in beats:
        lines = '\n'.join(f'[{t:.1f}] {s}' for t, s in sentence_times(texts.get(b['index'], ''), b, pause))
        blocks.append(f"BEAT {b['index']} — \"{b['label']}\" — length {b['duration']:.1f} seconds\n{lines}")
    notes = (owner_notes or '').strip()[:OWNER_NOTES_MAX_CHARS]

    def bullets(items: list[str]) -> str:
        return '\n'.join(f'- {i}' for i in items) or '(none)'

    ac, bc = vc['artifacts'], vc['black_screens']
    values = {
        'title': (inputs['blueprint'].get('approved') or {}).get('title') or inputs['script'].get('title') or '',
        'setting': frame.get('setting') or '(see the narration)',
        'era': str(frame.get('era') or '(see the narration)'),
        'narrator_json': json.dumps(bp.get('narrator') or {}, indent=2, ensure_ascii=False),
        'reveal_schedule_text': bullets([f"beat {r.get('beat_index')}: {r.get('what_is_revealed')}"
                                         for r in bp.get('reveal_schedule') or []]),
        'planted_details_text': bullets([f"{d.get('detail')} — planted at beat {d.get('planted_at_beat')}, pays off "
                                         f"at beat {d.get('pays_off_at_beat')}" for d in bp.get('planted_details') or []]),
        'owner_notes': (f"\nOWNER'S NOTES FOR THIS VERSION — follow these over anything else:\n{notes}\n" if notes else ''),
        'total_seconds': f"{beats[-1]['end']:.1f}",
        'beats_text': '\n\n'.join(blocks),
        'shots_min': str(vc['shots_per_beat_min']), 'shots_max': str(vc['shots_per_beat_max']),
        'target_shot_seconds': str(vc['target_shot_seconds']),
        'artifacts_min': str(ac['min_total']), 'artifacts_max': str(ac['max_total']),
        'artifact_seconds_min': str(ac['min_seconds']),
        'black_max': str(bc['max_total']), 'black_seconds_min': str(bc['min_seconds']),
        'black_seconds_max': str(bc['max_seconds']), 'n_beats': str(len(beats)),
        'presets_text': '\n'.join(f"  {name}: {p['when']}" for name, p in config['render']['presets'].items()),
    }
    used = set(_PLACEHOLDER_RE.findall(template))
    if used - set(values):
        raise ValueError(f'Unknown placeholders in the visual plan prompt: {sorted(used - set(values))}')
    if set(PLACEHOLDERS) - used:
        raise ValueError(f'The visual plan prompt is missing placeholders: {sorted(set(PLACEHOLDERS) - used)}')
    return _PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], template)


def build_schema(base_schema: dict, n_beats: int, config: dict) -> dict:
    """
    Specialise the plan schema: exact beat count, limits from config, artifact fields per template.

    Args:
        base_schema: Contents of visual_plan_schema.json.
        n_beats: Number of beats.
        config: Merged channel config.

    Returns:
        dict: Schema for claude --json-schema.
    """
    vc, schema = config['visuals'], json.loads(json.dumps(base_schema))
    ac, bc, props = vc['artifacts'], vc['black_screens'], schema['properties']
    props['preset_suggestion']['enum'] = list(config['render']['presets'])
    props['beats'].update(minItems=n_beats, maxItems=n_beats)
    props['beats']['items']['properties']['shots'].update(minItems=vc['shots_per_beat_min'],
                                                          maxItems=vc['shots_per_beat_max'])
    timing = {'beat_index': {'type': 'integer', 'minimum': 1, 'maximum': n_beats},
              'offset_s': {'type': 'number', 'minimum': 0},
              'duration_s': {'type': 'number', 'minimum': ac['min_seconds'], 'maximum': ac['max_seconds']}}
    props['artifacts'] = {
        'type': 'array', 'minItems': ac['min_total'], 'maxItems': ac['max_total'],
        'items': {'anyOf': [{
            'type': 'object', 'additionalProperties': False,
            'required': ['template', *timing, 'fields'],
            'properties': {'template': {'type': 'string', 'enum': [name]}, **timing,
                           'fields': artifact_engine.fields_schema(name)},
        } for name in artifact_engine.TEMPLATES]}}
    props['black_screens']['maxItems'] = bc['max_total']
    black = props['black_screens']['items']['properties']
    black['beat_index']['maximum'] = n_beats
    black['duration_s'].update(minimum=bc['min_seconds'], maximum=bc['max_seconds'])
    return schema


# ─── Fitting the plan to the mix ───────────────────────────────────────────────

def fit_shots(shots: list[dict], beat: dict, shortest: float) -> list[dict]:
    """
    Give the shots of one beat start and end times that fill the beat exactly.

    Args:
        shots: Shots with a 'duration_s' (used as proportions).
        beat: Result row of beat_times.
        shortest: No shot becomes shorter than this, if the beat allows it.

    Returns:
        list[dict]: Copies with start, end and duration_s; the last shots are dropped if the
        beat is too short for all of them.
    """
    shots = shots[:max(1, int(beat['duration'] // shortest))]
    length, count = beat['duration'], len(shots)
    weights = [max(float(s.get('duration_s') or 0), 0.01) for s in shots]
    parts = [w / sum(weights) for w in weights]
    seconds = [p * length for p in parts]
    if min(seconds) < shortest <= length / count:
        seconds = [shortest + (length - count * shortest) * p for p in parts]
    out, now = [], beat['start']
    for n, s in enumerate(shots):
        end = beat['end'] if n == count - 1 else round(now + seconds[n], 3)
        out.append({**s, 'beat_index': beat['index'], 'shot_index': n + 1, 'start': now, 'end': end,
                    'duration_s': round(end - now, 3)})
        now = end
    return out


def time_overlay(item: dict, beat: dict, limits: dict) -> Optional[dict]:
    """
    Put an artifact or black screen inside its beat.

    Args:
        item: Dict with offset_s and duration_s.
        beat: Result row of beat_times.
        limits: Config section with min_seconds and max_seconds.

    Returns:
        dict | None: Copy with legal offset_s, duration_s, start and end; None if the beat is too short.
    """
    if beat['duration'] < limits['min_seconds']:
        return None
    seconds = round(min(max(float(item['duration_s']), limits['min_seconds']), limits['max_seconds'], beat['duration']), 3)
    offset = round(min(max(float(item['offset_s']), 0), beat['duration'] - seconds), 3)
    return {**item, 'beat_index': beat['index'], 'offset_s': offset, 'duration_s': seconds,
            'start': round(beat['start'] + offset, 3), 'end': round(beat['start'] + offset + seconds, 3)}


def overlap(item: dict, others: list[dict]) -> Optional[dict]:
    """
    First item that is on screen at the same time.

    Args:
        item: Dict with start and end.
        others: Dicts with start and end.

    Returns:
        dict | None: The clashing item.
    """
    return next((o for o in others if item['start'] < o['end'] - 0.005 and o['start'] < item['end'] - 0.005), None)


def place_overlays(items: list[dict], beats: list[dict], limits: dict, taken: list[dict],
                   what: str) -> tuple[list[dict], list[str]]:
    """
    Fit artifacts or black screens into their beats without overlaps. A clash moves the later
    one behind the earlier one; if there is no room for that it is left out.

    Args:
        items: Dicts with beat_index, offset_s, duration_s.
        beats: Result of beat_times.
        limits: Config section with min_seconds, max_seconds and max_total.
        taken: Items already placed.
        what: Name for warnings.

    Returns:
        tuple: (placed items in time order, warnings)
    """
    by_index, placed, warnings = {b['index']: b for b in beats}, [], []
    fitted = []
    for item in items:
        beat = by_index.get(item.get('beat_index'))
        done = time_overlay(item, beat, limits) if beat else None
        if done:
            fitted.append(done)
        else:
            warnings.append(f"{what} for beat {item.get('beat_index')} left out: it does not fit the beat")
    for item in sorted(fitted, key=lambda i: i['start']):
        beat = by_index[item['beat_index']]
        clash = overlap(item, taken + placed)
        while clash and clash['end'] + item['duration_s'] <= beat['end'] + 0.005:
            item = time_overlay({**item, 'offset_s': clash['end'] - beat['start'] + 0.01}, beat, limits)
            again = overlap(item, taken + placed)
            if again is clash:
                break
            clash = again
        if clash:
            warnings.append(f"{what} in beat {item['beat_index']} left out: no free time for it")
        elif len(placed) >= limits['max_total']:
            warnings.append(f"{what} in beat {item['beat_index']} left out: only {limits['max_total']} are allowed")
        else:
            placed.append(item)
    return placed, warnings


def normalise_plan(raw: dict, beats: list[dict], config: dict) -> dict:
    """
    Turn Claude's answer into a plan that covers the whole mix.

    Args:
        raw: Structured output of the plan prompt.
        beats: Result of beat_times.
        config: Merged channel config.

    Returns:
        dict: {beats, shots, artifacts, black_screens, preset_suggestion, warnings}

    Raises:
        ValueError: If a beat has no usable shots.
    """
    vc, warnings, shots = config['visuals'], [], []
    planned = {b.get('index'): b.get('shots') or [] for b in raw.get('beats') or []}
    for beat in beats:
        usable = []
        for s in planned.get(beat['index'], [])[:vc['shots_per_beat_max']]:
            query = ' '.join(str(s.get('query') or '').split())
            if query:
                backups = [' '.join(str(q).split()) for q in s.get('backup_queries') or [] if str(q).strip()]
                usable.append({'duration_s': s.get('duration_s'), 'query': query, 'backup_queries': backups[:2],
                               'media_pref': s.get('media_pref') if s.get('media_pref') in MEDIA_PREFS else 'any',
                               'motion': s.get('motion') if s.get('motion') in MOTIONS else 'zoom_in'})
        if not usable:
            raise ValueError(f"Claude planned no shots for beat {beat['index']} — try again")
        shots += [{'id': f"b{s['beat_index']}s{s['shot_index']}", **s}
                  for s in fit_shots(usable, beat, vc['min_shot_seconds'])]

    artifacts = []
    for a in raw.get('artifacts') or []:
        try:
            artifacts.append({k: a.get(k) for k in ('template', 'beat_index', 'offset_s', 'duration_s')} |
                             {'fields': artifact_engine.clean_fields(a.get('template'), a.get('fields'), trim=True)})
        except ValueError as e:
            warnings.append(f"Artifact in beat {a.get('beat_index')} left out: {e}")
    artifacts, problems = place_overlays(artifacts, beats, vc['artifacts'], [], 'Artifact')
    blacks, more = place_overlays(raw.get('black_screens') or [], beats, vc['black_screens'], artifacts, 'Black screen')
    warnings += problems + more
    if len(artifacts) < vc['artifacts']['min_total']:
        warnings.append(f"Only {len(artifacts)} artifacts (wanted at least {vc['artifacts']['min_total']})")
    preset = raw.get('preset_suggestion')
    return {'beats': beats, 'shots': shots, 'warnings': warnings,
            'preset_suggestion': preset if preset in config['render']['presets'] else None,
            'artifacts': [{'id': f'a{n}', **a} for n, a in enumerate(artifacts, 1)],
            'black_screens': [{'id': f'k{n}', **{k: b[k] for k in ('beat_index', 'offset_s', 'duration_s', 'start', 'end')}}
                              for n, b in enumerate(blacks, 1)]}


def make_plan(job_id: str, config: dict, owner_notes: str = '') -> dict:
    """
    Ask Claude for the visual plan of a job.

    Args:
        job_id: Job id with an approved mix.
        config: Merged channel config.
        owner_notes: Optional notes for a regeneration.

    Returns:
        dict: {"success": True, "plan"} or {"success": False, "error_type", "error"}
    """
    vc = config['visuals']
    try:
        inputs = load_inputs(job_id, config)
        beats = beat_times(inputs['voice'], inputs['mix'])
        prompt = build_prompt(Path(vc['prompt_file']).read_text(encoding='utf-8'), inputs, beats, config, owner_notes)
        schema = build_schema(json.loads(Path(vc['schema_file']).read_text(encoding='utf-8')), len(beats), config)
    except (ValueError, OSError, KeyError) as e:
        logger.error(f'[JOB {job_id}] Visual plan setup failed: {e}', exc_info=True)
        return {'success': False, 'error_type': 'setup', 'error': str(e)}

    prompt_cfg = config['headless']['prompts']['visuals']
    logger.info(f"[JOB {job_id}] Planning visuals — {len(beats)} beats, {beats[-1]['end']}s, "
                f"notes: {'yes' if owner_notes.strip() else 'no'}")
    result = run_prompt(
        prompt=prompt, schema=schema, model=prompt_cfg['model'], effort=prompt_cfg['effort'],
        label=f'visuals job {job_id}', claude_bin=config['headless'].get('claude_bin', 'claude'),
        timeout=int(prompt_cfg.get('timeout_seconds') or config['headless'].get('timeout_seconds', 600)))
    if not result['success']:
        return {'success': False, 'error_type': result.get('error_type'), 'error': result.get('error')}
    try:
        plan = normalise_plan(result['data'], beats, config)
    except (ValueError, TypeError) as e:
        logger.error(f'[JOB {job_id}] The visual plan cannot be used: {e}', exc_info=True)
        return {'success': False, 'error_type': 'bad_output', 'error': str(e)}
    for w in plan['warnings']:
        logger.warning(f'[JOB {job_id}] {w}')
    plan.update({k: result.get(k) for k in ('model', 'effort', 'total_cost_usd', 'duration_seconds', 'session_id')},
                owner_notes=owner_notes.strip()[:OWNER_NOTES_MAX_CHARS] or None,
                mix_created_at=inputs['mix']['created_at'], total_duration_seconds=beats[-1]['end'])
    logger.info(f"[JOB {job_id}] Visual plan ready in {result.get('duration_seconds')}s — {len(plan['shots'])} shots, "
                f"{len(plan['artifacts'])} artifacts, {len(plan['black_screens'])} black screens")
    return {'success': True, 'plan': plan}
