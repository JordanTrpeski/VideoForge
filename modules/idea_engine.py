"""
idea_engine.py
==============
Stage 1 / Prompt 1 — horror premise ideation via Claude Code headless (`claude -p`).

Randomness comes from code: roll_frame() locks a setting, threat type, era, tone
and POV device (avoiding recently used settings/threats, unless the owner
overrides them) plus narrator suggestions. Claude pitches N premises inside that
frame, each with a distinct core threat, a distinct ending type and a unique rank.
Every idea is stored in the `premises` table; ideas too similar (local Jaccard
check, no Claude call) to past premises or to earlier ideas in the same batch
are marked `rejected_similar`.

Input:  channel slug (config from channels/<slug>/config.json → ideation, headless),
        optional frame overrides and a free-text owner seed
Output: rows in the `premises` table; result dict {"success": bool, ...}
Logs:   logs/idea_engine.log

Statuses: pitched → picked | discarded ; rejected_similar (set by the filter)

Picking a premise creates a horror job (status premise_picked) and stores its id
in premises.job_id. Re-picking another idea in the same batch, unpicking or
discarding a picked idea archives that job.

CLI:
    python -m modules.idea_engine generate --channel horror [--seed "..."] [--setting "..."]
    python -m modules.idea_engine list --channel horror [--all]
    python -m modules.idea_engine pick --id N [--replace]   (also creates the job)
    python -m modules.idea_engine discard --id N
"""

# 1. Standard library
import argparse
import json
import random
import re
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

# 2. Third-party libraries
from dotenv import load_dotenv

load_dotenv()

sys.path.insert(0, str(Path(__file__).parent.parent))

# 3. Local modules
from database import (create_channel, create_job, get_channel, get_connection,
                      get_job, get_next_job_id, update_job_status)
from utils.claude_headless import run_prompt
from utils.config_loader import load_channel_config
from utils.logger import setup_logger

logger = setup_logger('idea_engine')

PLACEHOLDERS = (
    'setting', 'threat_type', 'era', 'tone', 'pov_device',
    'narrator_suggestions', 'ending_types', 'banned_cliches',
    'previous_premises', 'ideas_per_run', 'owner_seed',
)

FRAME_KEYS = ('setting', 'threat_type', 'era', 'tone', 'pov_device')

STATUS_PITCHED = 'pitched'
STATUS_PICKED = 'picked'
STATUS_DISCARDED = 'discarded'
STATUS_REJECTED = 'rejected_similar'
ALL_STATUSES = (STATUS_PITCHED, STATUS_PICKED, STATUS_DISCARDED, STATUS_REJECTED)

OWNER_SEED_MAX_CHARS = 600

# Horror job statuses before the script stage. Only jobs still in one of these
# are archived when their premise is unpicked; none of them is 'queued', so the
# batch runner never takes them.
JOB_STATUS_PICKED = 'premise_picked'
HORROR_EARLY_JOB_STATUSES = ('premise_picked', 'blueprinting', 'blueprint_review', 'blueprint_approved',
                             'writing', 'script_review', 'script_approved',
                             'voicing', 'voice_review', 'voice_approved',
                             'mixing', 'mix_review', 'mix_approved',
                             'visual_planning', 'fetching', 'storyboard_review', 'visuals_approved',
                             'rendering', 'render_review', 'render_approved')

# Fields whose words feed the similarity check ('mechanism' = old rows before core_threat).
SIMILARITY_FIELDS = ('logline', 'core_threat', 'mechanism', 'first_wrong_thing',
                     'threat_logic', 'ending_sketch')

STOPWORDS = frozenset("""
a about above after again against all also am an and any are aren't as at be because been before
being below between both but by can can't cannot could couldn't did didn't do does doesn't doing
don't down during each even ever every few for from further get gets getting got had hadn't has
hasn't have haven't having he he'd he'll he's her here here's hers herself him himself his how
how's i i'd i'll i'm i've if in into is isn't it it's its itself just keep keeps kept let let's
like make makes me more most much must mustn't my myself never no nor not now of off on once one
only or other ought our ours ourselves out over own really same she she'd she'll she's should
shouldn't so some something still such than that that's the their theirs them themselves then
there there's these they they'd they'll they're they've this those through to too under until up
upon us very was wasn't we we'd we'll we're we've were weren't what what's when when's where
where's whether which while who who's whom whose why why's will with without won't would wouldn't
yet you you'd you'll you're you've your yours yourself yourselves
narrator narrator's someone everyone anyone thing things way back new old first last start starts
begins begin realises realizes realize realise finds find found tries try trying become becomes
""".split())

_WORD_RE = re.compile(r"[a-z][a-z']+")
_PLACEHOLDER_RE = re.compile(r'\{([a-z_]+)\}')


# ─── Database ──────────────────────────────────────────────────────────────────

def ensure_premises_table() -> None:
    """
    Create the premises table if it does not exist, and add columns added later.

    Returns:
        None
    """
    conn = get_connection()
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS premises (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id       TEXT NOT NULL,
                run_id           TEXT NOT NULL,
                created_at       TEXT DEFAULT (datetime('now')),
                frame_json       TEXT,
                idea_json        TEXT,
                working_title    TEXT,
                logline          TEXT,
                self_score       REAL,
                status           TEXT DEFAULT 'pitched',
                similar_to_id    INTEGER,
                similarity_score REAL,
                job_id           TEXT
            )
        """)
        cols = {r['name'] for r in conn.execute("PRAGMA table_info(premises)").fetchall()}
        if 'rank' not in cols:
            conn.execute("ALTER TABLE premises ADD COLUMN rank INTEGER")
            logger.info("premises: added rank column")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_premises_channel ON premises(channel_id, id)")
        conn.commit()
    finally:
        conn.close()


def register_channel(channel_id: str, config: dict) -> bool:
    """
    Register the channel in the channels table (so it shows in the dashboard switcher).

    Uses database.create_channel; a no-op if the channel already exists.

    Args:
        channel_id: Channel slug.
        config: Merged channel config.

    Returns:
        bool: True if the channel was newly created.
    """
    if get_channel(channel_id):
        return False
    ch = config.get('channel', {})
    return create_channel(
        slug=channel_id,
        name=ch.get('name') or channel_id,
        handle_yt=ch.get('handle', ''),
        niche=ch.get('niche', ''),
        fmt='single_narrator',
    )


def get_recent_frames(channel_id: str, limit: int) -> list[dict]:
    """
    Return the frames of the most recent runs, newest first.

    Args:
        channel_id: Channel slug.
        limit: Maximum number of runs.

    Returns:
        list[dict]: Frame dicts (one per run).
    """
    if limit <= 0:
        return []
    conn = get_connection()
    try:
        rows = conn.execute("""
            SELECT run_id, frame_json, MAX(id) AS last_id
            FROM premises WHERE channel_id = ?
            GROUP BY run_id ORDER BY last_id DESC LIMIT ?
        """, (channel_id, limit)).fetchall()
    finally:
        conn.close()
    frames = []
    for r in rows:
        try:
            frames.append(json.loads(r['frame_json'] or '{}'))
        except json.JSONDecodeError:
            continue
    return frames


def get_premises(channel_id: str, statuses: Optional[tuple] = None,
                 limit: Optional[int] = None, run_id: Optional[str] = None) -> list[dict]:
    """
    Return stored premises for a channel, newest first.

    Args:
        channel_id: Channel slug.
        statuses: Only these statuses (None = all).
        limit: Optional row limit.
        run_id: Only this generation run.

    Returns:
        list[dict]: Premise rows as dicts.
    """
    sql = "SELECT * FROM premises WHERE channel_id = ?"
    params: list = [channel_id]
    if statuses:
        sql += f" AND status IN ({','.join('?' * len(statuses))})"
        params.extend(statuses)
    if run_id:
        sql += " AND run_id = ?"
        params.append(run_id)
    sql += " ORDER BY id DESC"
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def get_premise(premise_id: int) -> Optional[dict]:
    """
    Fetch one premise row.

    Args:
        premise_id: premises.id

    Returns:
        dict | None: Row as dict, or None.
    """
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM premises WHERE id = ?", (premise_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_latest_run_id(channel_id: str) -> Optional[str]:
    """
    Return the run_id of the most recent batch for a channel.

    Args:
        channel_id: Channel slug.

    Returns:
        str | None: run_id or None if no premises exist.
    """
    conn = get_connection()
    try:
        row = conn.execute("SELECT run_id FROM premises WHERE channel_id = ? ORDER BY id DESC LIMIT 1",
                           (channel_id,)).fetchone()
        return row['run_id'] if row else None
    finally:
        conn.close()


def expand_premise(row: dict) -> dict:
    """
    Merge a premise row with its parsed idea_json and frame_json for display.

    Args:
        row: premises row dict.

    Returns:
        dict: Row fields plus idea fields at top level and 'frame' (dict).
    """
    try:
        idea = json.loads(row.get('idea_json') or '{}')
    except json.JSONDecodeError:
        idea = {}
    try:
        frame = json.loads(row.get('frame_json') or '{}')
    except json.JSONDecodeError:
        frame = {}
    out = {**idea, **{k: v for k, v in row.items() if k not in ('idea_json', 'frame_json')}}
    out['frame'] = frame
    out['escalation'] = idea.get('escalation') or []
    # Rows from before the rename stored the same thing as 'mechanism'.
    out['core_threat'] = idea.get('core_threat') or idea.get('mechanism')
    return out


def _create_job_for_premise(row: dict) -> str:
    """
    Create the horror job for a picked premise and link it on the premise row.

    The job is inserted directly as 'premise_picked' (never 'queued'), so the
    batch runner cannot take it.

    Args:
        row: premises row dict.

    Returns:
        str: New job id.
    """
    job_id = get_next_job_id()
    create_job(job_id, topic=row['working_title'], bucket='horror', mode='horror',
               source='premise', channel_id=row['channel_id'], status=JOB_STATUS_PICKED)
    conn = get_connection()
    try:
        conn.execute("UPDATE premises SET job_id = ? WHERE id = ?", (job_id, row['id']))
        conn.commit()
    finally:
        conn.close()
    logger.info(f"[JOB {job_id}] Created from premise {row['id']}: {row['working_title']}")
    return job_id


def _archive_premise_job(row: dict, reason: str) -> Optional[str]:
    """
    Archive the job linked to a premise, if it has not moved past the blueprint stage.

    Args:
        row: premises row dict.
        reason: Why it is archived (stored as the job's error_message for history).

    Returns:
        str | None: The archived job id, or None.
    """
    job_id = row.get('job_id')
    if not job_id:
        return None
    job = get_job(job_id)
    if not job or job.get('status') not in HORROR_EARLY_JOB_STATUSES:
        return None
    update_job_status(job_id, 'archived', error_module='idea_engine', error_message=reason)
    logger.info(f"[JOB {job_id}] Archived — {reason}")
    return job_id


def insert_premise(channel_id: str, run_id: str, frame: dict, idea: dict,
                   status: str, similar_to_id: Optional[int], similarity_score: Optional[float]) -> int:
    """
    Insert one premise row.

    Args:
        channel_id: Channel slug.
        run_id: Generation run id.
        frame: Locked frame used for the run.
        idea: Idea dict as returned by Claude.
        status: pitched or rejected_similar.
        similar_to_id: Id of the most similar premise, if any.
        similarity_score: Jaccard score against that premise.

    Returns:
        int: New row id.
    """
    conn = get_connection()
    try:
        cur = conn.execute("""
            INSERT INTO premises (channel_id, run_id, frame_json, idea_json, working_title,
                                  logline, self_score, rank, status, similar_to_id, similarity_score)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (channel_id, run_id, json.dumps(frame, ensure_ascii=False),
              json.dumps(idea, ensure_ascii=False), idea.get('working_title'),
              idea.get('logline'), None, idea.get('rank'), status,
              similar_to_id, similarity_score))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def set_premise_status(premise_id: int, status: str) -> dict:
    """
    Set a premise's status (pitched, discarded, ...). Use pick_premise() to pick.

    Args:
        premise_id: premises.id
        status: One of ALL_STATUSES.

    Returns:
        dict: {"success": True, "premise": row} or {"success": False, "error": ...}
    """
    if status not in ALL_STATUSES:
        return {'success': False, 'error': f'Unknown status {status}'}
    ensure_premises_table()
    row = get_premise(premise_id)
    if not row:
        return {'success': False, 'error': f'No premise with id {premise_id}'}
    conn = get_connection()
    try:
        conn.execute("UPDATE premises SET status = ? WHERE id = ?", (status, premise_id))
        conn.commit()
    finally:
        conn.close()
    logger.info(f"Premise {premise_id} {row['status']} -> {status}: {row['working_title']}")
    archived = None
    if row['status'] == STATUS_PICKED and status != STATUS_PICKED:
        archived = _archive_premise_job(row, f"premise {premise_id} set to {status}")
    row['status'] = status
    return {'success': True, 'premise': row, 'archived_job_id': archived}


def pick_premise(premise_id: int, replace: bool = False, make_job: bool = True) -> dict:
    """
    Mark a premise as picked and create its job. Only one premise per batch may be picked.

    Args:
        premise_id: premises.id
        replace: If another premise in the same batch is picked, unpick it
                 (back to 'pitched') and archive its job. If False, refuse instead.
        make_job: Create a horror job (status premise_picked) for the pick.

    Returns:
        dict: {"success": True, "premise": row, "job_id": str|None,
               "unpicked_id": int|None, "archived_job_id": str|None} or
              {"success": False, "error", "error_type": "already_picked"|"not_found",
               "picked_id", "picked_title"}
    """
    ensure_premises_table()
    row = get_premise(premise_id)
    if not row:
        return {'success': False, 'error_type': 'not_found', 'error': f'No premise with id {premise_id}'}

    others = [p for p in get_premises(row['channel_id'], statuses=(STATUS_PICKED,), run_id=row['run_id'])
              if p['id'] != premise_id]
    if others and not replace:
        o = others[0]
        return {'success': False, 'error_type': 'already_picked',
                'error': f"#{o['id']} {o['working_title']} is already picked in this batch",
                'picked_id': o['id'], 'picked_title': o['working_title']}

    conn = get_connection()
    try:
        for o in others:
            conn.execute("UPDATE premises SET status = ? WHERE id = ?", (STATUS_PITCHED, o['id']))
            logger.info(f"Premise {o['id']} unpicked (replaced by {premise_id})")
        conn.execute("UPDATE premises SET status = ? WHERE id = ?", (STATUS_PICKED, premise_id))
        conn.commit()
    finally:
        conn.close()
    archived = None
    for o in others:
        archived = _archive_premise_job(o, f"replaced by premise {premise_id}") or archived
    if row['status'] == STATUS_REJECTED:
        logger.warning(f"Premise {premise_id} was rejected_similar (score {row['similarity_score']}) — picked anyway")
    logger.info(f"Premise {premise_id} picked: {row['working_title']}")
    row['status'] = STATUS_PICKED

    # Reuse a still-live job if this premise was picked before; otherwise create one.
    job_id = None
    if make_job:
        existing = get_job(row['job_id']) if row.get('job_id') else None
        if existing and existing.get('status') in HORROR_EARLY_JOB_STATUSES:
            job_id = row['job_id']
        else:
            job_id = _create_job_for_premise(row)
        row['job_id'] = job_id
    return {'success': True, 'premise': row, 'job_id': job_id,
            'unpicked_id': others[0]['id'] if others else None, 'archived_job_id': archived}


# ─── Frame rolling ─────────────────────────────────────────────────────────────

def _era_value(era) -> str:
    """Return the display string of an era entry (plain string or {value, weight})."""
    return era['value'] if isinstance(era, dict) else str(era)


def frame_options(ideation: dict) -> dict:
    """
    Allowed values for each frame slot (for UI dropdowns and override validation).

    Args:
        ideation: config['ideation'] section.

    Returns:
        dict: {setting: [...], threat_type: [...], era: [...], tone: [...], pov_device: [...]}
    """
    return {
        'setting': list(ideation['settings']),
        'threat_type': list(ideation['threat_types']),
        'era': [_era_value(e) for e in ideation['eras']],
        'tone': list(ideation['tones']),
        'pov_device': list(ideation['pov_devices']),
    }


def clean_overrides(ideation: dict, overrides: Optional[dict]) -> dict:
    """
    Keep only overrides whose value is one of the configured options ('random'/blank dropped).

    Args:
        ideation: config['ideation'] section.
        overrides: Raw {slot: value} dict from the UI or CLI.

    Returns:
        dict: Valid overrides only.

    Raises:
        ValueError: If a value is not one of the configured options.
    """
    if not overrides:
        return {}
    opts = frame_options(ideation)
    clean = {}
    for key, val in overrides.items():
        if key not in FRAME_KEYS or not val or str(val).lower() == 'random':
            continue
        if val not in opts[key]:
            raise ValueError(f"Override {key}={val!r} is not one of the configured options")
        clean[key] = val
    return clean


def roll_frame(ideation: dict, recent_frames: list[dict], rng: Optional[random.Random] = None,
               overrides: Optional[dict] = None) -> dict:
    """
    Randomly lock a story frame, avoiding recently used settings and threat types.

    Args:
        ideation: config['ideation'] section.
        recent_frames: Frames of recent runs, newest first.
        rng: Optional random generator (for tests).
        overrides: Validated {slot: value} pins from clean_overrides().

    Returns:
        dict: setting, threat_type, era, tone, pov_device, narrator_suggestions (list),
              overridden (list of slots the owner pinned).
    """
    rng = rng or random.SystemRandom()
    overrides = overrides or {}
    settings = list(ideation['settings'])
    threats = list(ideation['threat_types'])

    avoid_settings_n = len(settings) // 2
    avoid_threats_n = int(ideation.get('recent_threat_types_to_avoid', 3))
    recent_settings = {f.get('setting') for f in recent_frames[:avoid_settings_n]}
    recent_threats = {f.get('threat_type') for f in recent_frames[:avoid_threats_n]}

    setting_pool = [s for s in settings if s not in recent_settings] or settings
    threat_pool = [t for t in threats if t not in recent_threats] or threats

    eras = ideation['eras']
    weights = [e.get('weight', 1) if isinstance(e, dict) else 1 for e in eras]
    era = _era_value(rng.choices(eras, weights=weights, k=1)[0])

    n_narr = min(int(ideation.get('narrator_suggestions_per_run', 5)), len(ideation['narrator_roles']))
    frame = {
        'setting': rng.choice(setting_pool),
        'threat_type': rng.choice(threat_pool),
        'era': era,
        'tone': rng.choice(ideation['tones']),
        'pov_device': rng.choice(ideation['pov_devices']),
        'narrator_suggestions': rng.sample(ideation['narrator_roles'], n_narr),
    }
    frame.update(overrides)
    frame['overridden'] = sorted(overrides)
    return frame


# ─── Prompt building ───────────────────────────────────────────────────────────

def build_prompt(template: str, frame: dict, ideation: dict, previous: list[dict],
                 owner_seed: str = '') -> str:
    """
    Fill the ideas prompt template in a single pass (values are never re-scanned,
    so a seed containing "{setting}" cannot inject anything).

    Args:
        template: Contents of ideas_prompt.txt.
        frame: Output of roll_frame().
        ideation: config['ideation'] section.
        previous: Past premise rows (newest first) to list as do-not-echo.
        owner_seed: Optional free-text constraint from the owner.

    Returns:
        str: Fully filled prompt.

    Raises:
        ValueError: If the template uses an unknown placeholder or misses a required one.
    """
    if previous:
        prev_text = '\n'.join(f"- {p['working_title']}: {p['logline']}" for p in previous)
    else:
        prev_text = '(none yet — this is the first batch)'

    seed = (owner_seed or '').strip()[:OWNER_SEED_MAX_CHARS]
    seed_text = f"\nOWNER'S SEED — build every idea around this: {seed}\n" if seed else ''

    values = {
        'setting': frame['setting'],
        'threat_type': frame['threat_type'],
        'era': frame['era'],
        'tone': frame['tone'],
        'pov_device': frame['pov_device'],
        'narrator_suggestions': ', '.join(frame['narrator_suggestions']),
        'ending_types': '; '.join(f'"{e}"' for e in ideation['ending_types']),
        'banned_cliches': '; '.join(ideation['banned_cliches']),
        'previous_premises': prev_text,
        'ideas_per_run': str(ideation['ideas_per_run']),
        'owner_seed': seed_text,
    }
    used = set(_PLACEHOLDER_RE.findall(template))
    unknown = used - set(values)
    missing = set(PLACEHOLDERS) - used
    if unknown:
        raise ValueError(f"Unknown placeholders in ideas prompt: {sorted(unknown)}")
    if missing:
        raise ValueError(f"Ideas prompt is missing placeholders: {sorted(missing)}")
    return _PLACEHOLDER_RE.sub(lambda m: values[m.group(1)], template)


def build_schema(base_schema: dict, ideation: dict) -> dict:
    """
    Specialise the ideas schema for this run: exact item count, rank range, allowed endings.

    Args:
        base_schema: Contents of ideas_schema.json.
        ideation: config['ideation'] section.

    Returns:
        dict: Schema to pass to claude --json-schema.
    """
    schema = json.loads(json.dumps(base_schema))
    n = int(ideation['ideas_per_run'])
    ideas = schema['properties']['ideas']
    ideas['minItems'] = n
    ideas['maxItems'] = n
    props = ideas['items']['properties']
    props['ending_type'] = {'type': 'string', 'enum': list(ideation['ending_types'])}
    props['rank']['maximum'] = n
    return schema


def count_words(text) -> int:
    """
    Count words that contain a letter or digit (so "->" and "—" are not words).

    Args:
        text: Any text.

    Returns:
        int: Word count.
    """
    return sum(1 for w in str(text or '').split() if any(c.isalnum() for c in w))


def check_batch(ideas: list[dict]) -> list[str]:
    """
    Enforce batch-level rules JSON schema cannot express. Ranks are repaired in place
    into a unique 1..N ordering; other problems are returned as warnings.

    Args:
        ideas: Ideas returned by Claude (mutated: 'rank' normalised).

    Returns:
        list[str]: Human-readable warnings (empty if the batch follows every rule).
    """
    warnings = []
    ranks = [i.get('rank') for i in ideas]
    if sorted(r for r in ranks if isinstance(r, int)) != list(range(1, len(ideas) + 1)):
        warnings.append(f"Ranks were not a unique 1..{len(ideas)} ordering ({ranks}) — renumbered")
        order = sorted(range(len(ideas)), key=lambda k: (ideas[k].get('rank') or 999, k))
        for new_rank, k in enumerate(order, 1):
            ideas[k]['rank'] = new_rank

    endings = [i.get('ending_type') for i in ideas]
    dup_endings = sorted({e for e in endings if endings.count(e) > 1})
    if dup_endings:
        warnings.append(f"Ending types used more than once: {dup_endings}")

    for n, idea in enumerate(ideas, 1):
        if count_words(idea.get('logline', '')) > 40:
            warnings.append(f"Idea {n} logline is over 40 words")
        if count_words(idea.get('opening_line', '')) > 20:
            warnings.append(f"Idea {n} opening_line is over 20 words")
        if count_words(idea.get('core_threat', '')) > 12:
            warnings.append(f"Idea {n} core_threat is over 12 words")
    return warnings


# ─── Similarity ────────────────────────────────────────────────────────────────

def _stem(word: str) -> str:
    """Very light stemming so 'mirrors'/'mirror' and 'lights'/'light' match."""
    word = word.strip("'")
    if word.endswith("'s"):
        word = word[:-2]
    if len(word) > 4 and word.endswith('ies'):
        return word[:-3] + 'y'
    if len(word) > 3 and word.endswith('s') and not word.endswith('ss'):
        return word[:-1]
    return word


def tokenize(text: str) -> set[str]:
    """
    Lowercase content words of a text, minus stopwords, lightly stemmed.

    Args:
        text: Any text.

    Returns:
        set[str]: Content-word set.
    """
    words = set()
    for w in _WORD_RE.findall((text or '').lower()):
        if w in STOPWORDS:
            continue
        s = _stem(w)
        if len(s) >= 3 and s not in STOPWORDS:
            words.add(s)
    return words


def frame_words(frame: dict) -> set[str]:
    """
    Content words of the locked frame (setting/threat/era/tone/pov), excluded from similarity.

    Args:
        frame: Locked frame dict.

    Returns:
        set[str]: Words to ignore.
    """
    return tokenize(' '.join(str(frame.get(k, '')) for k in FRAME_KEYS))


def idea_words(idea: dict, ignore: set[str]) -> set[str]:
    """
    Similarity token set for one idea.

    Args:
        idea: Idea dict.
        ignore: Words to drop (the frame words).

    Returns:
        set[str]: Content-word set.
    """
    text = ' '.join(str(idea.get(f, '')) for f in SIMILARITY_FIELDS)
    return tokenize(text) - ignore


def jaccard(a: set[str], b: set[str]) -> float:
    """
    Jaccard similarity of two sets.

    Args:
        a: First set.
        b: Second set.

    Returns:
        float: |a ∩ b| / |a ∪ b|, 0.0 if both empty.
    """
    union = a | b
    return len(a & b) / len(union) if union else 0.0


def most_similar(words: set[str], candidates: list[tuple[int, set[str]]]) -> tuple[Optional[int], float]:
    """
    Find the candidate with the highest Jaccard score.

    Args:
        words: Token set of the new idea.
        candidates: (premise_id, token_set) pairs.

    Returns:
        tuple: (best_id or None, best_score)
    """
    best_id, best = None, 0.0
    for cid, cwords in candidates:
        score = jaccard(words, cwords)
        if score > best:
            best_id, best = cid, score
    return best_id, best


# ─── Main run ──────────────────────────────────────────────────────────────────

def _load_text(path: str) -> str:
    """Read a UTF-8 text file."""
    return Path(path).read_text(encoding='utf-8')


def generate_ideas(channel_id: str, config: Optional[dict] = None,
                   rng: Optional[random.Random] = None,
                   overrides: Optional[dict] = None, owner_seed: str = '') -> dict:
    """
    Roll a frame, ask Claude (headless) for premises, filter near-duplicates, store all.

    Args:
        channel_id: Channel slug, e.g. 'horror'.
        config: Optional pre-loaded merged config (loads channel config if None).
        rng: Optional random generator (for tests).
        overrides: Optional {slot: value} frame pins (setting, threat_type, era, tone, pov_device).
        owner_seed: Optional free-text constraint added to the prompt.

    Returns:
        dict: {"success": True, "run_id", "frame", "ideas": [rows], "kept", "rejected",
               "warnings", "total_cost_usd", "duration_seconds"} or
              {"success": False, "error", "error_type"}
    """
    started = time.monotonic()
    run_id = f"{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:4]}"
    logger.info(f"[RUN {run_id}] Idea generation started — channel: {channel_id}")

    try:
        config = config or load_channel_config(channel_id)
        ideation = config['ideation']
        headless = config['headless']
        prompt_cfg = headless['prompts']['ideas']
        n = int(ideation['ideas_per_run'])
        if n > len(ideation['ending_types']):
            raise ValueError(f"ideas_per_run ({n}) is larger than the number of ending_types "
                             f"({len(ideation['ending_types'])}) — every idea needs a different ending")
        ensure_premises_table()
        register_channel(channel_id, config)

        pins = clean_overrides(ideation, overrides)
        recent = get_recent_frames(channel_id, max(len(ideation['settings']) // 2,
                                                   int(ideation.get('recent_threat_types_to_avoid', 3))))
        frame = roll_frame(ideation, recent, rng, pins)
        seed = (owner_seed or '').strip()[:OWNER_SEED_MAX_CHARS]
        if seed:
            frame['owner_seed'] = seed
        logger.info(f"[RUN {run_id}] Frame: {json.dumps(frame, ensure_ascii=False)}")

        # Every past premise (picked, discarded and rejected included) so nothing is re-pitched.
        previous = get_premises(channel_id, limit=int(ideation['history_in_prompt']))
        prompt = build_prompt(_load_text(ideation['prompt_file']), frame, ideation, previous, seed)
        schema = build_schema(json.loads(_load_text(ideation['schema_file'])), ideation)
    except Exception as e:
        logger.error(f"[RUN {run_id}] Setup failed: {e}", exc_info=True)
        return {'success': False, 'error_type': 'setup', 'error': str(e)}

    result = run_prompt(
        prompt=prompt,
        schema=schema,
        model=prompt_cfg['model'],
        effort=prompt_cfg['effort'],
        label=f'ideas {run_id}',
        claude_bin=headless.get('claude_bin', 'claude'),
        timeout=int(headless.get('timeout_seconds', 600)),
    )
    if not result['success']:
        return {'success': False, 'error_type': result.get('error_type'),
                'error': result.get('error'), 'frame': frame, 'run_id': run_id}

    ideas = (result['data'] or {}).get('ideas') or []
    if len(ideas) != n:
        logger.warning(f"[RUN {run_id}] Expected {n} ideas, got {len(ideas)}")
    warnings = check_batch(ideas)
    for w in warnings:
        logger.warning(f"[RUN {run_id}] {w}")

    # Similarity: against ALL past premises (any status) and earlier ideas in this batch.
    ignore = frame_words(frame)
    threshold = float(ideation['similarity_reject_threshold'])
    candidates: list[tuple[int, set[str]]] = []
    for p in get_premises(channel_id):
        try:
            candidates.append((p['id'], idea_words(json.loads(p['idea_json'] or '{}'), ignore)))
        except json.JSONDecodeError:
            continue

    stored = []
    for idea in sorted(ideas, key=lambda i: i.get('rank') or 999):
        words = idea_words(idea, ignore)
        sim_id, sim = most_similar(words, candidates)
        status = STATUS_REJECTED if sim_id is not None and sim >= threshold else STATUS_PITCHED
        new_id = insert_premise(channel_id, run_id, frame, idea, status,
                                sim_id, round(sim, 3) if sim_id is not None else None)
        candidates.append((new_id, words))
        if status == STATUS_REJECTED:
            logger.info(f"[RUN {run_id}] Premise {new_id} rejected_similar ({sim:.2f} vs #{sim_id}): {idea.get('working_title')}")
        stored.append({'id': new_id, 'status': status, 'similar_to_id': sim_id,
                       'similarity_score': round(sim, 3), **idea})

    kept = sum(1 for s in stored if s['status'] == STATUS_PITCHED)
    elapsed = time.monotonic() - started
    logger.info(f"[RUN {run_id}] Idea generation complete in {elapsed:.1f}s — "
                f"{kept} kept, {len(stored) - kept} rejected_similar")
    return {
        'success': True,
        'run_id': run_id,
        'frame': frame,
        'ideas': stored,
        'kept': kept,
        'rejected': len(stored) - kept,
        'warnings': warnings,
        'total_cost_usd': result.get('total_cost_usd'),
        'duration_seconds': result.get('duration_seconds'),
        'model': result.get('model'),
        'effort': result.get('effort'),
    }


# ─── CLI ───────────────────────────────────────────────────────────────────────

def _print_generate(res: dict) -> None:
    """Pretty-print a generate_ideas() result to stdout."""
    frame = res['frame']
    print('\n=== FRAME ===')
    for k in FRAME_KEYS:
        pin = '  (pinned)' if k in frame.get('overridden', []) else ''
        print(f"  {k:<12} {frame[k]}{pin}")
    print(f"  {'narrators':<12} {', '.join(frame['narrator_suggestions'])}")
    if frame.get('owner_seed'):
        print(f"  {'seed':<12} {frame['owner_seed']}")

    ideas = sorted(res['ideas'], key=lambda i: (i['status'] != STATUS_PITCHED, i.get('rank') or 999))
    print(f"\n=== IDEAS — run {res['run_id']} — {res['kept']} kept, {res['rejected']} rejected "
          f"— {res.get('model')}/{res.get('effort')}, {res.get('duration_seconds')}s ===")
    for w in res.get('warnings') or []:
        print(f"  ! {w}")
    for i in ideas:
        flag = ''
        if i['status'] == STATUS_REJECTED:
            flag = f"  [REJECTED similar {i['similarity_score']:.2f} to #{i['similar_to_id']}]"
        print(f"\n#{i['id']}  [rank {i.get('rank')}]  {i.get('working_title')}{flag}")
        print(f"   Narrator:  {i.get('narrator')}")
        print(f"   Logline:   {i.get('logline')}")
        print(f"   Threat:    {i.get('core_threat') or i.get('mechanism')}")
        print(f"   Wrong:     {i.get('first_wrong_thing')}")
        print(f"   Stuck:     {i.get('why_they_cannot_leave')}")
        print(f"   Logic:     {i.get('threat_logic')}")
        for n, step in enumerate(i.get('escalation') or [], 1):
            print(f"   Esc {n}:     {step}")
        print(f"   Ending:    ({i.get('ending_type')}) {i.get('ending_sketch')}")
        print(f"   Opening:   \"{i.get('opening_line')}\"")
        print(f"   Fresh:     {i.get('why_fresh')}")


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

    parser = argparse.ArgumentParser(prog='python -m modules.idea_engine')
    sub = parser.add_subparsers(dest='cmd', required=True)
    g = sub.add_parser('generate', help='Roll a frame and pitch new premises')
    g.add_argument('--channel', required=True)
    g.add_argument('--seed', default='', help="Owner's seed: extra constraint for every idea")
    for k in FRAME_KEYS:
        g.add_argument(f"--{k.replace('_', '-')}", dest=k, default=None,
                       help=f'Pin the {k} (must match a configured option)')
    l = sub.add_parser('list', help='List stored premises')
    l.add_argument('--channel', required=True)
    l.add_argument('--all', action='store_true', help='Include rejected_similar and discarded')
    l.add_argument('--limit', type=int, default=50)
    p = sub.add_parser('pick', help='Mark a premise as picked')
    p.add_argument('--id', type=int, required=True)
    p.add_argument('--replace', action='store_true', help='Unpick the batch\'s current pick')
    d = sub.add_parser('discard', help='Mark a premise as discarded')
    d.add_argument('--id', type=int, required=True)
    args = parser.parse_args(argv)

    if args.cmd == 'generate':
        overrides = {k: getattr(args, k) for k in FRAME_KEYS if getattr(args, k)}
        res = generate_ideas(args.channel, overrides=overrides, owner_seed=args.seed)
        if not res['success']:
            print(f"\nFAILED ({res.get('error_type')}): {res.get('error')}")
            return 1
        _print_generate(res)
        return 0

    if args.cmd == 'list':
        ensure_premises_table()
        statuses = None if args.all else (STATUS_PITCHED, STATUS_PICKED)
        rows = get_premises(args.channel, statuses=statuses, limit=args.limit)
        if not rows:
            print('No premises yet.')
        for r in rows:
            extra = f"  ~{r['similarity_score']} to #{r['similar_to_id']}" if r['status'] == STATUS_REJECTED else ''
            score = f"rank {r['rank']}" if r.get('rank') is not None else f"{r['self_score']}/10"
            print(f"#{r['id']:<5} {r['status']:<17} [{score}] {r['working_title']}{extra}")
            print(f"       {r['logline']}")
        return 0

    if args.cmd == 'pick':
        res = pick_premise(args.id, replace=args.replace)
        if not res['success']:
            hint = ' (use --replace to swap)' if res.get('error_type') == 'already_picked' else ''
            print(res['error'] + hint)
            return 1
        print(f"Picked #{args.id}: {res['premise']['working_title']} — job {res['job_id']}")
        return 0

    if args.cmd == 'discard':
        res = set_premise_status(args.id, STATUS_DISCARDED)
        print(f"Discarded #{args.id}: {res['premise']['working_title']}" if res['success'] else res['error'])
        return 0 if res['success'] else 1
    return 1


if __name__ == '__main__':
    sys.exit(main())
