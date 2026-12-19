"""
test_idea_engine.py
===================
Offline tests for utils/claude_headless.py and modules/idea_engine.py using a
fake `claude` executable placed first on PATH (no real Claude call is made).

Input:  none
Output: unittest results
Logs:   logs/idea_engine.log, logs/claude_headless.log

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
    import json, os, sys
    dump = os.environ["FAKE_DUMP_DIR"]
    prompt = sys.stdin.buffer.read().decode("utf-8")
    args = sys.argv[1:]
    open(os.path.join(dump, "prompt.txt"), "w", encoding="utf-8").write(prompt)
    json.dump({"argv": args, "env_keys": sorted(os.environ.keys()), "cwd": os.getcwd()},
              open(os.path.join(dump, "call.json"), "w", encoding="utf-8"))
    schema = json.loads(args[args.index("--json-schema") + 1])
    mode = os.environ.get("FAKE_MODE", "ok")
    if mode == "limit":
        env = {"type": "result", "subtype": "success", "is_error": True,
               "result": "Claude AI usage limit reached|1766160000. Your limit resets 5pm.",
               "session_id": "s-limit"}
    elif mode == "nostruct":
        env = {"type": "result", "subtype": "success", "is_error": False, "result": "hi",
               "session_id": "s-ns"}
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
        for i in range(n):
            t = topics[i % len(topics)]
            ideas.append({
                "working_title": f"Title {i} {t[0]}", "logline": t[1],
                "narrator": f"Narrator {i}", "first_wrong_thing": t[1],
                "why_they_cannot_leave": "storm", "threat_logic": t[1],
                "escalation": ["a", "b", "c"], "ending_type": endings[i % len(endings)],
                "ending_sketch": t[1], "opening_line": "It began quietly.",
                "why_fresh": "fresh", "self_score": (i % 10) + 1})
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
from modules import idea_engine  # noqa: E402
from utils import claude_headless  # noqa: E402
from utils.config_loader import load_channel_config  # noqa: E402


class IdeaEngineTests(unittest.TestCase):
    """Fake-claude tests for the horror ideation stage."""

    def setUp(self) -> None:
        """Reset fake mode and load config."""
        os.environ['FAKE_MODE'] = 'ok'
        self.config = load_channel_config('horror')

    def test_placeholders_filled_and_env_stripped(self) -> None:
        """Every placeholder is filled; API key / auth token absent from child env; temp cwd."""
        res = idea_engine.generate_ideas('horror', self.config, rng=random.Random(1))
        self.assertTrue(res['success'], res)
        prompt = (_DUMP_DIR / 'prompt.txt').read_text(encoding='utf-8')
        for key in idea_engine.PLACEHOLDERS:
            self.assertNotIn('{' + key + '}', prompt)
        self.assertIn(res['frame']['setting'], prompt)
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

    def test_near_duplicates_rejected(self) -> None:
        """Idea 1 duplicates idea 0 → rejected_similar; a second identical run rejects everything."""
        res = idea_engine.generate_ideas('horror', self.config, rng=random.Random(2))
        self.assertTrue(res['success'], res)
        by_title = {i['working_title']: i for i in res['ideas']}
        dup = by_title['Title 1 frozen gauge']
        self.assertEqual(dup['status'], 'rejected_similar')
        self.assertEqual(dup['similar_to_id'], by_title['Title 0 frozen gauge']['id'])
        res2 = idea_engine.generate_ideas('horror', self.config, rng=random.Random(3))
        self.assertEqual(res2['kept'], 0, 'identical ideas from an earlier run must all be rejected')

    def test_jaccard_ignores_frame_words(self) -> None:
        """Words from the locked frame do not count toward similarity."""
        frame = {'setting': 'lighthouse island', 'threat_type': 'signal', 'era': 'present day',
                 'tone': 'dread', 'pov_device': 'logs'}
        a = {'logline': 'lighthouse island signal dread keeper', 'first_wrong_thing': '',
             'threat_logic': '', 'ending_sketch': ''}
        b = {'logline': 'lighthouse island signal dread ferryman', 'first_wrong_thing': '',
             'threat_logic': '', 'ending_sketch': ''}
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


if __name__ == '__main__':
    unittest.main(verbosity=2)
