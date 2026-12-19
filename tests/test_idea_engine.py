"""
test_idea_engine.py
===================
Offline tests for utils/claude_headless.py, modules/idea_engine.py and the
/ideas dashboard blueprint, using a fake `claude` executable placed first on
PATH (no real Claude call is made) and an isolated temporary database.

Input:  none
Output: unittest results
Logs:   logs/idea_engine.log, logs/claude_headless.log, logs/ideas_dashboard.log

Run:
    venv312\\Scripts\\python.exe -m unittest tests.test_idea_engine -v
"""

# 1. Standard library
import json
import os
import random
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

# Isolated database + fake claude dir, set BEFORE importing database.
_TMP = tempfile.mkdtemp(prefix='vf_idea_test_')
os.environ['VIDEOFORGE_DB_PATH'] = str(Path(_TMP) / 'test.db')
os.environ['ANTHROPIC_API_KEY'] = 'sk-ant-test-should-be-stripped'
os.environ['ANTHROPIC_AUTH_TOKEN'] = 'token-should-be-stripped'
_FAKE_DIR = Path(_TMP) / 'bin'
_DUMP_DIR = Path(_TMP) / 'dump'
_FAKE_DIR.mkdir()
_DUMP_DIR.mkdir()

_FAKE_PY = textwrap.dedent(r'''
    import json, os, sys, time
    dump = os.environ["FAKE_DUMP_DIR"]
    prompt = sys.stdin.buffer.read().decode("utf-8")
    args = sys.argv[1:]
    open(os.path.join(dump, "prompt.txt"), "w", encoding="utf-8").write(prompt)
    json.dump({"argv": args, "env_keys": sorted(os.environ.keys()), "cwd": os.getcwd()},
              open(os.path.join(dump, "call.json"), "w", encoding="utf-8"))
    schema = json.loads(args[args.index("--json-schema") + 1])
    time.sleep(float(os.environ.get("FAKE_SLEEP", "0")))
    mode = os.environ.get("FAKE_MODE", "ok")
    if mode == "limit":
        env = {"type": "result", "subtype": "success", "is_error": True,
               "result": "Claude AI usage limit reached|1766160000. Your limit resets 5pm.",
               "session_id": "s-limit"}
    elif mode == "nostruct":
        env = {"type": "result", "subtype": "success", "is_error": False, "result": "hi",
               "session_id": "s-ns"}
    elif "beats" in schema["properties"]:
        # Blueprint (Prompt 2). FAKE_BP_BUDGET = word_budget per beat (10 beats).
        per = int(os.environ.get("FAKE_BP_BUDGET", "150"))
        opening = " ".join(["The"] + ["dryer"] * 84) + "."
        bp = {
            "title_options": ["The Dryer That Counts Back", "Unit Six Runs Past Close", "Nobody Empties Unit Six"],
            "thumbnail_text_options": ["IT KEPT RUNNING", "DON'T OPEN SIX", "PAST CLOSING"],
            "promise": "A night attendant learns why one dryer never stops.",
            "narrator": {"name": "Dale", "age": 41, "job": "night attendant",
                         "voice_notes": ["counts things out loud", "understates fear"]},
            "threat_bible": {"what_it_is": "Something in unit six.", "rules_or_behaviour": ["Runs past cutoff"],
                             "never_explained": ["Who loaded it"]},
            "reveal_schedule": [{"beat_index": 2, "what_is_revealed": "It runs unplugged"},
                                {"beat_index": 7, "what_is_revealed": "It is counting down"}],
            "planted_details": [{"detail": "a red sock", "planted_at_beat": 1, "pays_off_at_beat": 9},
                                {"detail": "the coin jar", "planted_at_beat": 3, "pays_off_at_beat": 10}],
            "opening_text": opening,
            "beats": [{"index": i + 1, "label": f"Beat {i + 1}", "start_second": i * 60, "purpose": "p",
                       "summary": f"Summary of beat {i + 1}.", "tension": min(10, i + 1), "word_budget": per}
                      for i in range(10)],
            "ending": {"type": "bleak", "what_happens": "It stops.", "final_line": "It stopped at zero."},
            "content_flags": [],
        }
        env = {"type": "result", "subtype": "success", "is_error": False, "result": "",
               "structured_output": bp, "total_cost_usd": 0.5, "duration_ms": 9000, "session_id": "s-bp"}
    else:
        n = schema["properties"]["ideas"]["minItems"]
        endings = schema["properties"]["ideas"]["items"]["properties"]["ending_type"]["enum"]
        topics = [
            ("frozen gauge", "pressure gauge reads backwards whenever the radio crackles static voices"),
            ("frozen gauge", "pressure gauge reads backwards whenever the radio crackles static voices"),
            ("library", "returned books arrive annotated handwriting matching librarian dead grandmother"),
            ("ferry", "ferry manifest lists passenger count one higher than seats aboard nightly"),
            ("orchard", "apple trees bloom winter overnight fruit contains teeth wrapped seeds"),
            ("bakery", "sourdough starter whispers recipes yeast colony demands feeding names"),
            ("observatory", "telescope shows constellation rearranged spelling surname astronomer"),
            ("tailor", "suits altered fit customers grown taller after funerals"),
            ("glacier", "ice core samples contain modern wristwatch still ticking"),
            ("kiln", "pottery fired emerges glazed fingerprints potter never touched"),
        ]
        ideas = []
        # FAKE_VARY=1: add per-call words so a new run is not a copy of the last one
        # (ideas 0 and 1 share theirs, so they stay near-duplicates of each other).
        base = "".join(chr(97 + c % 26) for c in os.urandom(6)) if os.environ.get("FAKE_VARY") == "1" else ""
        for i in range(n):
            t = topics[i % len(topics)]
            if base:
                salt = " ".join(f"q{base}{chr(97 + (0 if i == 1 else i))}{chr(97 + k)}" for k in range(20))
                t = (t[0], t[1] + " " + salt)
            ideas.append({
                "working_title": f"Title {i} {t[0]}", "logline": t[1],
                "narrator": f"Narrator {i}", "first_wrong_thing": t[1],
                "why_they_cannot_leave": "storm", "core_threat": t[1][:60], "threat_logic": t[1],
                "escalation": ["a", "b", "c"], "ending_type": endings[i % len(endings)],
                "ending_sketch": t[1], "opening_line": "It began quietly.",
                "why_fresh": "fresh", "rank": n - i})
        env = {"type": "result", "subtype": "success", "is_error": False, "result": "",
               "structured_output": {"ideas": ideas}, "total_cost_usd": 0.0123,
               "duration_ms": 4321, "session_id": "s-ok"}
    print(json.dumps(env))
''')
(_FAKE_DIR / 'fake_claude.py').write_text(_FAKE_PY, encoding='utf-8')
(_FAKE_DIR / 'claude.cmd').write_text(
    f'@"{sys.executable}" "%~dp0fake_claude.py" %*\r\n', encoding='utf-8')
os.environ['PATH'] = str(_FAKE_DIR) + os.pathsep + os.environ['PATH']
os.environ['FAKE_DUMP_DIR'] = str(_DUMP_DIR)

# 3. Local modules (after env setup)
from database import create_job, get_all_jobs, get_job, init_db  # noqa: E402
from modules import blueprint_engine, idea_engine  # noqa: E402
from utils import claude_headless  # noqa: E402
from utils.config_loader import load_channel_config  # noqa: E402
import ideas_dashboard  # noqa: E402

_SCRIPTS_DIR = Path(_TMP) / 'scripts'


def _test_config(slug: str) -> dict:
    """Real channel config, but blueprints are written to the temp dir."""
    cfg = load_channel_config(slug)
    if 'blueprint' in cfg:
        cfg['blueprint']['output_dir'] = str(_SCRIPTS_DIR)
    return cfg


# Keep test blueprints out of the real output/scripts.
blueprint_engine.load_channel_config = _test_config
ideas_dashboard.load_channel_config = _test_config


def _prompt() -> str:
    """Return the prompt the fake claude last received."""
    return (_DUMP_DIR / 'prompt.txt').read_text(encoding='utf-8')


class IdeaEngineTests(unittest.TestCase):
    """Fake-claude tests for the horror ideation engine."""

    @classmethod
    def setUpClass(cls) -> None:
        """Create the schema in the temp database."""
        init_db()

    def setUp(self) -> None:
        """Reset fake mode and load config."""
        os.environ['FAKE_MODE'] = 'ok'
        os.environ['FAKE_SLEEP'] = '0'
        os.environ['FAKE_VARY'] = '0'
        self.config = load_channel_config('horror')

    def test_placeholders_filled_and_env_stripped(self) -> None:
        """Every placeholder is filled; API key / auth token absent from child env; temp cwd."""
        res = idea_engine.generate_ideas('horror', self.config, rng=random.Random(1))
        self.assertTrue(res['success'], res)
        prompt = _prompt()
        for key in idea_engine.PLACEHOLDERS:
            self.assertNotIn('{' + key + '}', prompt)
        self.assertIn(res['frame']['setting'], prompt)
        self.assertNotIn("OWNER'S SEED", prompt, 'no seed line when no seed is given')
        call = json.loads((_DUMP_DIR / 'call.json').read_text(encoding='utf-8'))
        self.assertNotIn('ANTHROPIC_API_KEY', call['env_keys'])
        self.assertNotIn('ANTHROPIC_AUTH_TOKEN', call['env_keys'])
        self.assertIn('ANTHROPIC_API_KEY', os.environ)  # parent env untouched
        self.assertNotEqual(Path(call['cwd']).resolve(), ROOT)
        self.assertFalse(Path(call['cwd']).exists(), 'temp cwd should be cleaned up')
        argv = call['argv']
        for flag in ('--no-session-persistence', '--tools', '--json-schema', '--effort'):
            self.assertIn(flag, argv)
        self.assertNotIn('--bare', argv)
        self.assertEqual(argv[argv.index('--model') + 1], 'sonnet')
        self.assertEqual(argv[argv.index('--tools') + 1], '')
        schema = json.loads(argv[argv.index('--json-schema') + 1])
        item = schema['properties']['ideas']['items']['properties']
        self.assertIn('core_threat', item)
        self.assertNotIn('mechanism', item)
        self.assertNotIn('pattern', item['core_threat'])
        self.assertNotIn('self_score', item)
        self.assertEqual(item['rank']['maximum'], self.config['ideation']['ideas_per_run'])

    def test_schema_arg_has_no_cmd_metacharacters(self) -> None:
        """The --json-schema argument contains no cmd.exe metacharacters but round-trips exactly."""
        obj = {'a': '-> <b> & c | d ^ 50% !', 'n': [1, 2]}
        text = claude_headless._cmd_safe_json(obj)
        for ch in '<>&|^%!':
            self.assertNotIn(ch, text)
        self.assertEqual(json.loads(text), obj)

    def test_overrides_and_seed(self) -> None:
        """Pinned frame slots are used and the owner's seed goes into the prompt."""
        ide = self.config['ideation']
        pins = {'setting': ide['settings'][3], 'tone': ide['tones'][1], 'era': 'random'}
        res = idea_engine.generate_ideas('horror', self.config, rng=random.Random(5),
                                         overrides=pins, owner_seed='a lighthouse keeper who {setting} lies')
        self.assertTrue(res['success'], res)
        self.assertEqual(res['frame']['setting'], ide['settings'][3])
        self.assertEqual(res['frame']['tone'], ide['tones'][1])
        self.assertEqual(res['frame']['overridden'], ['setting', 'tone'])
        prompt = _prompt()
        self.assertIn("OWNER'S SEED — build every idea around this: a lighthouse keeper who {setting} lies", prompt)
        with self.assertRaises(ValueError):
            idea_engine.clean_overrides(ide, {'setting': 'not a configured setting'})

    def test_near_duplicates_rejected(self) -> None:
        """Title 1 duplicates Title 0 → rejected_similar; a second identical run rejects everything."""
        res = idea_engine.generate_ideas('horror', self.config, rng=random.Random(2))
        self.assertTrue(res['success'], res)
        by_title = {i['working_title']: i for i in res['ideas']}
        # Ideas are stored best rank first, so Title 1 (rank 7) is stored before Title 0 (rank 8).
        a, b = by_title['Title 0 frozen gauge'], by_title['Title 1 frozen gauge']
        self.assertEqual(sorted([a['status'], b['status']]), ['pitched', 'rejected_similar'])
        rejected = a if a['status'] == 'rejected_similar' else b
        kept = b if rejected is a else a
        self.assertEqual(rejected['similar_to_id'], kept['id'])
        res2 = idea_engine.generate_ideas('horror', self.config, rng=random.Random(3))
        self.assertEqual(res2['kept'], 0, 'identical ideas from an earlier run must all be rejected')

    def test_ranks_repaired_and_duplicate_endings_warned(self) -> None:
        """Non-unique ranks are renumbered 1..N; repeated ending types produce a warning."""
        ideas = [{'rank': 2, 'ending_type': 'x'}, {'rank': 2, 'ending_type': 'x'}, {'rank': 1, 'ending_type': 'y'}]
        warnings = idea_engine.check_batch(ideas)
        self.assertEqual(sorted(i['rank'] for i in ideas), [1, 2, 3])
        self.assertEqual(ideas[2]['rank'], 1)
        self.assertTrue(any('renumbered' in w for w in warnings))
        self.assertTrue(any('Ending types used more than once' in w for w in warnings))
        twelve = 'signing proof of service with wrong name -> you become the served man'
        self.assertEqual(idea_engine.count_words(twelve), 12)
        good = [{'rank': 1, 'ending_type': 'a', 'core_threat': twelve}, {'rank': 2, 'ending_type': 'b'}]
        self.assertEqual(idea_engine.check_batch(good), [])

    def test_pick_one_per_batch_and_discarded_feed_history(self) -> None:
        """Picking a second idea needs replace=True; discarded ideas still reach {previous_premises}."""
        os.environ['FAKE_VARY'] = '1'
        res = idea_engine.generate_ideas('horror', self.config, rng=random.Random(4))
        kept = [i for i in res['ideas'] if i['status'] == 'pitched']
        first, second, third = kept[0]['id'], kept[1]['id'], kept[2]['id']
        self.assertTrue(idea_engine.pick_premise(first)['success'])
        blocked = idea_engine.pick_premise(second)
        self.assertFalse(blocked['success'])
        self.assertEqual(blocked['error_type'], 'already_picked')
        self.assertEqual(blocked['picked_id'], first)
        swapped = idea_engine.pick_premise(second, replace=True)
        self.assertTrue(swapped['success'])
        self.assertEqual(swapped['unpicked_id'], first)
        self.assertEqual(idea_engine.get_premise(first)['status'], 'pitched')
        self.assertEqual(idea_engine.get_premise(second)['status'], 'picked')

        self.assertTrue(idea_engine.set_premise_status(third, 'discarded')['success'])
        title = idea_engine.get_premise(third)['working_title']
        idea_engine.generate_ideas('horror', self.config, rng=random.Random(6))
        self.assertIn(f"- {title}:", _prompt())

    def test_ending_count_guard(self) -> None:
        """A run is refused when there are fewer ending types than ideas per run."""
        cfg = json.loads(json.dumps(self.config))
        cfg['ideation']['ending_types'] = cfg['ideation']['ending_types'][:3]
        res = idea_engine.generate_ideas('horror', cfg)
        self.assertFalse(res['success'])
        self.assertEqual(res['error_type'], 'setup')

    def test_jaccard_ignores_frame_words(self) -> None:
        """Words from the locked frame do not count toward similarity."""
        frame = {'setting': 'lighthouse island', 'threat_type': 'signal', 'era': 'present day',
                 'tone': 'dread', 'pov_device': 'logs'}
        a = {'logline': 'lighthouse island signal dread keeper'}
        b = {'logline': 'lighthouse island signal dread ferryman'}
        ign = idea_engine.frame_words(frame)
        self.assertEqual(idea_engine.jaccard(idea_engine.idea_words(a, ign),
                                             idea_engine.idea_words(b, ign)), 0.0)

    def test_usage_limit(self) -> None:
        """A usage-limit envelope maps to error_type usage_limit."""
        os.environ['FAKE_MODE'] = 'limit'
        res = claude_headless.run_prompt('x', {'type': 'object'}, 'sonnet', 'medium', 'test')
        self.assertFalse(res['success'])
        self.assertEqual(res['error_type'], 'usage_limit')

    def test_no_structured_output(self) -> None:
        """Envelope without structured_output maps to no_structured_output."""
        os.environ['FAKE_MODE'] = 'nostruct'
        res = claude_headless.run_prompt('x', {'type': 'object'}, 'sonnet', 'medium', 'test')
        self.assertEqual(res['error_type'], 'no_structured_output')

    def test_not_installed(self) -> None:
        """Missing binary maps to not_installed."""
        res = claude_headless.run_prompt('x', {}, 'sonnet', 'medium', 'test',
                                         claude_bin='definitely-not-claude-xyz')
        self.assertEqual(res['error_type'], 'not_installed')

    def test_roll_frame_avoids_recent(self) -> None:
        """Settings from the last len//2 runs and threats from the last 3 runs are avoided."""
        ide = self.config['ideation']
        half = len(ide['settings']) // 2
        recent = [{'setting': s, 'threat_type': t}
                  for s, t in zip(ide['settings'][:half], ide['threat_types'][:3] + ide['threat_types'][:half])]
        rng = random.Random(7)
        for _ in range(200):
            f = idea_engine.roll_frame(ide, recent, rng)
            self.assertNotIn(f['setting'], ide['settings'][:half])
            self.assertNotIn(f['threat_type'], ide['threat_types'][:3])
            self.assertEqual(len(f['narrator_suggestions']), 5)


class IdeasDashboardTests(unittest.TestCase):
    """Flask tests for the /ideas page and its background generation endpoints."""

    @classmethod
    def setUpClass(cls) -> None:
        """Import the app (after env setup) and register the horror channel."""
        init_db()
        idea_engine.ensure_premises_table()
        idea_engine.register_channel('horror', load_channel_config('horror'))
        import app as app_module
        cls.client = app_module.app.test_client()

    def setUp(self) -> None:
        """Reset fake mode."""
        os.environ['FAKE_MODE'] = 'ok'
        os.environ['FAKE_SLEEP'] = '0'
        os.environ['FAKE_VARY'] = '0'

    def _wait(self, timeout: float = 60) -> dict:
        """Poll /api/ideas/status until it leaves 'running'."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            st = self.client.get('/api/ideas/status').get_json()
            if st['status'] != 'running':
                return st
            time.sleep(0.3)
        self.fail('generation did not finish')

    def test_background_run_and_page(self) -> None:
        """Generate returns 202 at once, status reports running then done, page shows the batch."""
        os.environ['FAKE_SLEEP'] = '2'
        os.environ['FAKE_VARY'] = '1'
        t0 = time.time()
        r = self.client.post('/api/ideas/generate', json={'channel': 'horror', 'setting': 'random',
                                                          'seed': 'test seed'})
        self.assertEqual(r.status_code, 202)
        self.assertLess(time.time() - t0, 1.5, 'generate must return immediately')
        st = self.client.get('/api/ideas/status').get_json()
        self.assertEqual(st['status'], 'running')
        self.assertEqual(self.client.post('/api/ideas/generate', json={'channel': 'horror'}).status_code, 409)
        st = self._wait()
        self.assertEqual(st['status'], 'done', st)
        self.assertIsNotNone(st['run_id'])

        page = self.client.get('/ideas')
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn(st['run_id'], html)
        self.assertIn('Title 0 frozen gauge', html)
        self.assertIn('similar to', html)
        self.assertIn('test seed', html)
        self.assertIn('href="/ideas"', html)  # nav link

        rows = idea_engine.get_premises('horror', run_id=st['run_id'])
        kept = [p for p in rows if p['status'] == 'pitched']
        r1 = self.client.post(f"/api/ideas/{kept[0]['id']}/pick", json={})
        self.assertEqual(r1.status_code, 200)
        r2 = self.client.post(f"/api/ideas/{kept[1]['id']}/pick", json={})
        self.assertEqual(r2.status_code, 409)
        self.assertEqual(r2.get_json()['picked_id'], kept[0]['id'])
        r3 = self.client.post(f"/api/ideas/{kept[1]['id']}/pick", json={'replace': True})
        self.assertEqual(r3.status_code, 200)
        self.assertEqual(self.client.post(f"/api/ideas/{kept[2]['id']}/discard").status_code, 200)
        self.assertEqual(idea_engine.get_premise(kept[2]['id'])['status'], 'discarded')
        filtered = self.client.get('/ideas?status=discarded').get_data(as_text=True)
        self.assertIn(kept[2]['working_title'], filtered)

    def test_usage_limit_message(self) -> None:
        """A usage-limit run ends as failed with error_type usage_limit and the subscription message."""
        os.environ['FAKE_MODE'] = 'limit'
        r = self.client.post('/api/ideas/generate', json={'channel': 'horror'})
        self.assertEqual(r.status_code, 202)
        st = self._wait()
        self.assertEqual(st['status'], 'failed')
        self.assertEqual(st['error_type'], 'usage_limit')
        self.assertIn('Subscription limit hit', st['message'])

    def tearDown(self) -> None:
        """Let blueprint threads started by picks finish."""
        _wait_blueprints()

    def test_bad_override_rejected(self) -> None:
        """An override that is not a configured option is refused with 400."""
        r = self.client.post('/api/ideas/generate', json={'channel': 'horror', 'tone': 'made up'})
        self.assertEqual(r.status_code, 400)



def _wait_blueprints(timeout: float = 60) -> None:
    """Wait until no blueprint thread is running in the dashboard."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        with ideas_dashboard._bp_lock:
            busy = any(st.get('status') == 'running' for st in ideas_dashboard._bp_states.values())
        if not busy:
            return
        time.sleep(0.2)
    raise AssertionError('blueprint threads did not finish')


def _fresh_batch(rng_seed: int) -> list[dict]:
    """Generate a batch with per-call variation and return its kept premises."""
    os.environ['FAKE_VARY'] = '1'
    res = idea_engine.generate_ideas('horror', _test_config('horror'), rng=random.Random(rng_seed))
    assert res['success'], res
    return [i for i in res['ideas'] if i['status'] == 'pitched']


class BlueprintTests(unittest.TestCase):
    """Pick → job, Prompt 2 blueprint, versions, approval, and scheduler isolation."""

    @classmethod
    def setUpClass(cls) -> None:
        """Schema, channel and Flask client."""
        init_db()
        idea_engine.ensure_premises_table()
        idea_engine.register_channel('horror', load_channel_config('horror'))
        import app as app_module
        cls.client = app_module.app.test_client()

    def setUp(self) -> None:
        """Reset fake mode."""
        os.environ.update(FAKE_MODE='ok', FAKE_SLEEP='0', FAKE_VARY='0', FAKE_BP_BUDGET='150')

    def tearDown(self) -> None:
        """Let background blueprint threads finish before the next test changes the fake."""
        _wait_blueprints()

    def test_pick_creates_job_and_repick_archives(self) -> None:
        """Pick creates a premise_picked horror job; re-picking archives it and makes a new one."""
        kept = _fresh_batch(11)
        a, b = kept[0]['id'], kept[1]['id']
        res = idea_engine.pick_premise(a)
        job = get_job(res['job_id'])
        self.assertEqual((job['status'], job['mode'], job['bucket'], job['channel_id'], job['topic']),
                         ('premise_picked', 'horror', 'horror', 'horror', kept[0]['working_title']))
        self.assertEqual(idea_engine.get_premise(a)['job_id'], res['job_id'])
        self.assertNotIn(res['job_id'], [j['id'] for j in get_all_jobs(status_filter='queued')])

        res2 = idea_engine.pick_premise(b, replace=True)
        self.assertEqual(res2['archived_job_id'], res['job_id'])
        self.assertEqual(get_job(res['job_id'])['status'], 'archived')
        self.assertEqual(get_job(res2['job_id'])['status'], 'premise_picked')
        self.assertNotEqual(res['job_id'], res2['job_id'])

        idea_engine.set_premise_status(b, 'discarded')
        self.assertEqual(get_job(res2['job_id'])['status'], 'archived', 'discarding a pick archives its job')

    def test_word_budget_validation(self) -> None:
        """Budgets within ±5% pass; outside produce a warning."""
        cfg = _test_config('horror')
        target = blueprint_engine.word_target(cfg)
        self.assertEqual(target, 1500)
        beats = [{'index': i + 1, 'start_second': i * 60, 'word_budget': 150} for i in range(10)]
        bp = {'beats': beats, 'title_options': [], 'thumbnail_text_options': [],
              'opening_text': ' '.join(['word'] * 90), 'planted_details': [], 'reveal_schedule': []}
        warnings, stats = blueprint_engine.validate_blueprint(bp, cfg)
        self.assertTrue(stats['budget_ok'])
        self.assertEqual(warnings, [])
        for b in beats:
            b['word_budget'] = 170          # 1,700 = +13.3%
        warnings, stats = blueprint_engine.validate_blueprint(bp, cfg)
        self.assertFalse(stats['budget_ok'])
        self.assertTrue(any('Word budgets sum to 1,700' in w for w in warnings), warnings)
        bp['title_options'] = ['SHOCKING thing at the laundromat', 'THE DRYER NEVER STOPS']
        bp['planted_details'] = [{'detail': 'x', 'planted_at_beat': 5, 'pays_off_at_beat': 2}]
        warnings, _ = blueprint_engine.validate_blueprint(bp, cfg)
        self.assertTrue(any('clickbait' in w for w in warnings))
        self.assertTrue(any('ALL CAPS' in w for w in warnings))
        self.assertTrue(any('not after it is planted' in w for w in warnings))

    def test_run_regenerate_keeps_versions_and_approve(self) -> None:
        """Blueprint v1 → regenerate with notes → v1 kept as _v1.json, current is v2; approve saves picks."""
        kept = _fresh_batch(12)
        job_id = idea_engine.pick_premise(kept[0]['id'])['job_id']
        r1 = blueprint_engine.run_blueprint(job_id)
        self.assertTrue(r1['success'], r1)
        self.assertEqual((r1['version'], get_job(job_id)['status']), (1, 'blueprint_review'))
        prompt = _prompt()
        self.assertIn(kept[0]['working_title'], prompt)
        self.assertIn('1,500 words', prompt)
        self.assertNotIn("OWNER'S NOTES", prompt)
        for key in blueprint_engine.PLACEHOLDERS:
            self.assertNotIn('{' + key + '}', prompt)

        os.environ['FAKE_BP_BUDGET'] = '200'          # 2,000 words → off target
        r2 = blueprint_engine.run_blueprint(job_id, owner_notes='Make the narrator older.')
        self.assertEqual(r2['version'], 2)
        self.assertIn("OWNER'S NOTES", _prompt())
        self.assertIn('Make the narrator older.', _prompt())
        self.assertTrue((_SCRIPTS_DIR / f'{job_id}_blueprint_v1.json').exists())
        self.assertEqual(json.loads((_SCRIPTS_DIR / f'{job_id}_blueprint_v1.json').read_text('utf-8'))['version'], 1)
        current = blueprint_engine.load_blueprint(job_id, str(_SCRIPTS_DIR))
        self.assertEqual(current['version'], 2)
        self.assertFalse(current['stats']['budget_ok'])
        self.assertTrue(current['warnings'])

        page = self.client.get(f'/jobs/{job_id}').get_data(as_text=True)
        self.assertIn('A night attendant learns why one dryer never stops.', page)
        self.assertIn('2,000 / 1,500 words', page)
        self.assertIn('Word budgets sum to 2,000', page)
        self.assertIn(f'{job_id}_blueprint_v1.json', page)
        self.assertNotIn('External model escalation', page)

        r = self.client.post(f'/api/blueprint/{job_id}/approve',
                             json={'title_index': 1, 'thumbnail_index': 2, 'opening_text': 'Edited opening.'})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(get_job(job_id)['status'], 'blueprint_approved')
        approved = blueprint_engine.load_blueprint(job_id, str(_SCRIPTS_DIR))['approved']
        self.assertEqual((approved['title'], approved['thumbnail_text'], approved['opening_text'], approved['opening_edited']),
                         ('Unit Six Runs Past Close', 'PAST CLOSING', 'Edited opening.', True))

    def test_pick_via_api_starts_blueprint_in_background(self) -> None:
        """Pick endpoint returns at once with the job page; the blueprint finishes in the background."""
        kept = _fresh_batch(13)
        os.environ['FAKE_SLEEP'] = '2'
        t0 = time.time()
        r = self.client.post(f"/api/ideas/{kept[0]['id']}/pick", json={})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertLess(time.time() - t0, 1.5)
        data = r.get_json()
        self.assertTrue(data['blueprint_started'])
        self.assertEqual(data['redirect'], f"/jobs/{data['job_id']}")
        st = self.client.get(f"/api/blueprint/{data['job_id']}/status").get_json()
        self.assertEqual(st['status'], 'running')
        self.assertIn('Writing the blueprint', self.client.get(data['redirect']).get_data(as_text=True))
        _wait_blueprints()
        self.assertEqual(self.client.get(f"/api/blueprint/{data['job_id']}/status").get_json()['status'], 'done')
        self.assertEqual(get_job(data['job_id'])['status'], 'blueprint_review')

    def test_blueprint_usage_limit(self) -> None:
        """A usage-limit blueprint run shows the subscription message and the job is not 'failed'."""
        kept = _fresh_batch(14)
        job_id = idea_engine.pick_premise(kept[0]['id'])['job_id']
        os.environ['FAKE_MODE'] = 'limit'
        self.assertEqual(self.client.post(f'/api/blueprint/{job_id}/regenerate', json={}).status_code, 202)
        _wait_blueprints()
        st = self.client.get(f'/api/blueprint/{job_id}/status').get_json()
        self.assertEqual((st['status'], st['error_type']), ('failed', 'usage_limit'))
        self.assertIn('Subscription limit hit', st['message'])
        job = get_job(job_id)
        self.assertEqual(job['status'], 'premise_picked')
        self.assertEqual(job['error_module'], 'blueprint_engine')
        self.assertIn('Subscription limit hit', self.client.get(f'/jobs/{job_id}').get_data(as_text=True))

    def test_batch_runner_and_scheduler_ignore_horror_statuses(self) -> None:
        """run_batch only runs 'queued' jobs; scheduled uploads only take 'scheduled_upload'."""
        import scheduler
        from database import get_next_job_id, get_scheduled_upload_jobs
        horror_ids = []
        for status in idea_engine.HORROR_EARLY_JOB_STATUSES:
            jid = get_next_job_id()
            create_job(jid, f'horror {status}', bucket='horror', mode='horror',
                       channel_id='horror', status=status)
            horror_ids.append(jid)
        control = get_next_job_id()
        create_job(control, 'engineering control job', channel_id='engineering_brief')

        ran = []
        original = scheduler.run_pipeline_sync
        scheduler.run_pipeline_sync = lambda job_id, config: ran.append(job_id) or True
        try:
            scheduler.run_batch(count=100)
            scheduler.run_batch(count=100, channel_id='horror')
        finally:
            scheduler.run_pipeline_sync = original
        self.assertIn(control, ran, 'control: queued jobs are picked up')
        for jid in horror_ids:
            self.assertNotIn(jid, ran)
        self.assertFalse(set(horror_ids) & {j['id'] for j in get_scheduled_upload_jobs()})

        listing = self.client.get('/jobs').get_data(as_text=True)
        for status, colour in (('premise_picked', 'purple'), ('blueprinting', 'blue'),
                               ('blueprint_review', 'amber'), ('blueprint_approved', 'green')):
            self.assertIn(f'<span class="badge badge-{colour}">{status}</span>', listing)


if __name__ == '__main__':
    unittest.main(verbosity=2)
