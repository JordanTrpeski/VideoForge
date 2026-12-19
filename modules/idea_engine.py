"""
idea_engine.py
==============
Stage 1 / Prompt 1 — horror premise ideation via Claude Code headless (`claude -p`).

Randomness comes from code: roll_frame() locks a setting, threat type, era, tone
and POV device (avoiding recently used settings/threats) plus narrator
suggestions. Claude pitches N premises inside that frame. Every idea is stored
in the `premises` table; ideas too similar (local Jaccard check, no Claude call)
to past premises or to earlier ideas in the same batch are marked
`rejected_similar`.

Input:  channel slug (config from channels/<slug>/config.json → ideation, headless)
Output: rows in the `premises` table; result dict {"success": bool, ...}
Logs:   logs/idea_engine.log

CLI:
    python -m modules.idea_engine generate --channel horror
    python -m modules.idea_engine list --channel horror
    python -m modules.idea_engine pick --id N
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
from database import get_connection
from utils.claude_headless import run_prompt
from utils.config_loader import load_channel_config
from utils.logger import setup_logger

logger = setup_logger('idea_engine')

PLACEHOLDERS = (
    'setting', 'threat_type', 'era', 'tone', 'pov_device',
    'narrator_suggestions', 'ending_types', 'banned_cliches',
    'previous_premises', 'ideas_per_run',
)

STATUS_PITCHED = 'pitched'
STATUS_PICKED = 'picked'
STATUS_REJECTED = 'rejected_similar'

# Fields whose words feed the similarity check.
SIMILARITY_FIELDS = ('logline', 'first_wrong_thing', 'threat_logic', 'ending_sketch')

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


# ─── Database ──────────────────────────────────────────────────────────────────

def ensure_premises_table() -> None:
    """
    Create the premises table if it does not exist.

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
        conn.execute("CREATE INDEX IF NOT EXISTS idx_premises_channel ON premises(channel_id, id)")
        conn.commit()
    finally:
        conn.close()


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


def get_premises(channel_id: str, include_rejected: bool = True, limit: Optional[int] = None) -> list[dict]:
    """
    Return stored premises for a channel, newest first.

    Args:
        channel_id: Channel slug.
        include_rejected: Include rows with status rejected_similar.
        limit: Optional row limit.

    Returns:
        list[dict]: Premise rows as dicts.
    """
    sql = "SELECT * FROM premises WHERE channel_id = ?"
    params: list = [channel_id]
    if not include_rejected:
        sql += " AND status != ?"
        params.append(STATUS_REJECTED)
    sql += " ORDER BY id DESC"
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    conn = get_connection()
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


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
                                  logline, self_score, status, similar_to_id, similarity_score)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (channel_id, run_id, json.dumps(frame, ensure_ascii=False),
              json.dumps(idea, ensure_ascii=False), idea.get('working_title'),
              idea.get('logline'), idea.get('self_score'), status,
              similar_to_id, similarity_score))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def pick_premise(premise_id: int) -> dict:
    """
    Mark a premise as picked.

    Args:
        premise_id: premises.id

    Returns:
        dict: {"success": True, "premise": row} or {"success": False, "error": ...}
    """
    ensure_premises_table()
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM premises WHERE id = ?", (premise_id,)).fetchone()
        if not row:
            return {'success': False, 'error': f'No premise with id {premise_id}'}
        conn.execute("UPDATE premises SET status = ? WHERE id = ?", (STATUS_PICKED, premise_id))
        conn.commit()
        row = dict(row)
    finally:
        conn.close()
    if row['status'] == STATUS_REJECTED:
        logger.warning(f"Premise {premise_id} was rejected_similar (score {row['similarity_score']}) — picked anyway")
    logger.info(f"Premise {premise_id} picked: {row['working_title']}")
    row['status'] = STATUS_PICKED
    return {'success': True, 'premise': row}


# ─── Frame rolling ─────────────────────────────────────────────────────────────

def _era_value(era) -> str:
    """Return the display string of an era entry (plain string or {value, weight})."""
    return era['value'] if isinstance(era, dict) else str(era)


def roll_frame(ideation: dict, recent_frames: list[dict], rng: Optional[random.Random] = None) -> dict:
    """
    Randomly lock a story frame, avoiding recently used settings and threat types.

    Args:
        ideation: config['ideation'] section.
        recent_frames: Frames of recent runs, newest first.
        rng: Optional random generator (for tests).

    Returns:
        dict: setting, threat_type, era, tone, pov_device, narrator_suggestions (list).
    """
    rng = rng or random.SystemRandom()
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
    return {
        'setting': rng.choice(setting_pool),
        'threat_type': rng.choice(threat_pool),
        'era': era,
        'tone': rng.choice(ideation['tones']),
        'pov_device': rng.choice(ideation['pov_devices']),
        'narrator_suggestions': rng.sample(ideation['narrator_roles'], n_narr),
    }


# ─── Prompt building ───────────────────────────────────────────────────────────

def build_prompt(template: str, frame: dict, ideation: dict, previous: list[dict]) -> str:
    """
    Fill the ideas prompt template. Raises if any known placeholder is left unfilled.

    Args:
        template: Contents of ideas_prompt.txt.
        frame: Output of roll_frame().
        ideation: config['ideation'] section.
        previous: Past premise rows (newest first) to list as do-not-echo.

    Returns:
        str: Fully filled prompt.

    Raises:
        ValueError: If a placeholder remains in the output.
    """
    if previous:
        prev_text = '\n'.join(f"- {p['working_title']}: {p['logline']}" for p in previous)
    else:
        prev_text = '(none yet — this is the first batch)'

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
    }
    prompt = template
    for key, val in values.items():
        prompt = prompt.replace('{' + key + '}', val)

    leftover = [k for k in PLACEHOLDERS if '{' + k + '}' in prompt]
    if leftover:
        raise ValueError(f"Unfilled placeholders in ideas prompt: {leftover}")
    return prompt


def build_schema(base_schema: dict, ideation: dict) -> dict:
    """
    Specialise the ideas schema for this run: exact item count and allowed ending types.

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
    ideas['items']['properties']['ending_type'] = {
        'type': 'string', 'enum': list(ideation['ending_types']),
    }
    return schema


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
    parts = [frame.get(k, '') for k in ('setting', 'threat_type', 'era', 'tone', 'pov_device')]
    return tokenize(' '.join(parts))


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
                   rng: Optional[random.Random] = None) -> dict:
    """
    Roll a frame, ask Claude (headless) for premises, filter near-duplicates, store all.

    Args:
        channel_id: Channel slug, e.g. 'horror'.
        config: Optional pre-loaded merged config (loads channel config if None).
        rng: Optional random generator (for tests).

    Returns:
        dict: {"success": True, "run_id", "frame", "ideas": [rows], "kept", "rejected",
               "total_cost_usd", "duration_seconds"} or {"success": False, "error", "error_type"}
    """
    started = time.monotonic()
    run_id = f"{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:4]}"
    logger.info(f"[RUN {run_id}] Idea generation started — channel: {channel_id}")

    try:
        config = config or load_channel_config(channel_id)
        ideation = config['ideation']
        headless = config['headless']
        prompt_cfg = headless['prompts']['ideas']
        ensure_premises_table()

        recent = get_recent_frames(channel_id, max(len(ideation['settings']) // 2,
                                                   int(ideation.get('recent_threat_types_to_avoid', 3))))
        frame = roll_frame(ideation, recent, rng)
        logger.info(f"[RUN {run_id}] Frame: {json.dumps(frame, ensure_ascii=False)}")

        previous = get_premises(channel_id, include_rejected=False,
                                limit=int(ideation['history_in_prompt']))
        prompt = build_prompt(_load_text(ideation['prompt_file']), frame, ideation, previous)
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
    if len(ideas) != int(ideation['ideas_per_run']):
        logger.warning(f"[RUN {run_id}] Expected {ideation['ideas_per_run']} ideas, got {len(ideas)}")
    for i, idea in enumerate(ideas, 1):
        if len(str(idea.get('logline', '')).split()) > 40:
            logger.warning(f"[RUN {run_id}] Idea {i} logline over 40 words")
        if len(str(idea.get('opening_line', '')).split()) > 20:
            logger.warning(f"[RUN {run_id}] Idea {i} opening_line over 20 words")

    # Similarity: against ALL past premises (any status) and earlier ideas in this batch.
    ignore = frame_words(frame)
    threshold = float(ideation['similarity_reject_threshold'])
    candidates: list[tuple[int, set[str]]] = []
    for p in get_premises(channel_id, include_rejected=True):
        try:
            candidates.append((p['id'], idea_words(json.loads(p['idea_json'] or '{}'), ignore)))
        except json.JSONDecodeError:
            continue

    stored = []
    for idea in ideas:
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
    for k in ('setting', 'threat_type', 'era', 'tone', 'pov_device'):
        print(f"  {k:<12} {frame[k]}")
    print(f"  {'narrators':<12} {', '.join(frame['narrator_suggestions'])}")

    ideas = sorted(res['ideas'], key=lambda i: (i['status'] != STATUS_PITCHED, -int(i.get('self_score') or 0)))
    print(f"\n=== IDEAS — run {res['run_id']} — {res['kept']} kept, {res['rejected']} rejected "
          f"— {res.get('model')}/{res.get('effort')}, {res.get('duration_seconds')}s ===")
    for i in ideas:
        flag = ''
        if i['status'] == STATUS_REJECTED:
            flag = f"  [REJECTED similar {i['similarity_score']:.2f} to #{i['similar_to_id']}]"
        print(f"\n#{i['id']}  [{i.get('self_score')}/10]  {i.get('working_title')}{flag}")
        print(f"   Narrator:  {i.get('narrator')}")
        print(f"   Logline:   {i.get('logline')}")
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
    l = sub.add_parser('list', help='List stored premises')
    l.add_argument('--channel', required=True)
    l.add_argument('--all', action='store_true', help='Include rejected_similar')
    l.add_argument('--limit', type=int, default=50)
    p = sub.add_parser('pick', help='Mark a premise as picked')
    p.add_argument('--id', type=int, required=True)
    args = parser.parse_args(argv)

    if args.cmd == 'generate':
        res = generate_ideas(args.channel)
        if not res['success']:
            print(f"\nFAILED ({res.get('error_type')}): {res.get('error')}")
            return 1
        _print_generate(res)
        return 0

    if args.cmd == 'list':
        ensure_premises_table()
        rows = get_premises(args.channel, include_rejected=args.all, limit=args.limit)
        if not rows:
            print('No premises yet.')
        for r in rows:
            extra = f"  ~{r['similarity_score']} to #{r['similar_to_id']}" if r['status'] == STATUS_REJECTED else ''
            print(f"#{r['id']:<5} {r['status']:<17} [{r['self_score']}/10] {r['working_title']}{extra}")
            print(f"       {r['logline']}")
        return 0

    if args.cmd == 'pick':
        res = pick_premise(args.id)
        if not res['success']:
            print(res['error'])
            return 1
        print(f"Picked #{args.id}: {res['premise']['working_title']}")
        return 0
    return 1


if __name__ == '__main__':
    sys.exit(main())
