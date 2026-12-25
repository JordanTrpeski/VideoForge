"""
test_narration_engine.py
========================
Offline tests for stage 2: modules/narration_engine.py and voice_dashboard.py. Kokoro is
replaced by a fake that returns a tone (so no model is loaded); ffmpeg is really used.
Database, logs, scripts and audio all live in the temp folder set up by test_idea_engine.

Input:  none
Output: unittest results
Logs:   a temp folder (VIDEOFORGE_LOG_DIR) — never the real logs/

Run:
    venv312\\Scripts\\python.exe -m unittest tests.test_narration_engine -v
"""

# 1. Standard library
import json
import os
import re
import threading
import time
import unittest
from pathlib import Path

# 2. Third-party libraries
import numpy as np
import soundfile as sf

# 3. Local modules (test_idea_engine sets up the isolated environment on import)
import tests.test_idea_engine as base
import voice_dashboard
from database import get_job, init_db, update_job_status
from modules import idea_engine, narration_engine as ne, voice_engine, write_engine

RATE = ne.SAMPLE_RATE
AUDIO = Path(base._TMP) / 'audio'
SECONDS_PER_WORD = 0.02
EDGE_SILENCE = 0.3

ne.load_channel_config = base._test_config
voice_dashboard.load_channel_config = base._test_config

calls: list[dict] = []
fake = {'fail_on_call': None, 'gate': None}


def fake_kokoro(text: str, voice: str, speed: float = 1.0, lang_code: str = 'a') -> np.ndarray:
    """A tone whose length follows the word count and speed, with silent edges like Kokoro's."""
    calls.append({'text': text, 'voice': voice, 'speed': speed, 'lang': lang_code})
    if fake['gate']:
        fake['gate'].wait(20)
    if fake['fail_on_call'] == len(calls):
        raise RuntimeError('fake Kokoro failure')
    t = np.arange(int(len(text.split()) * SECONDS_PER_WORD / speed * RATE)) / RATE
    edge = np.zeros(int(EDGE_SILENCE * RATE), dtype=np.float32)
    return np.concatenate([edge, (0.2 * np.sin(2 * np.pi * 220 * t)).astype(np.float32), edge])


voice_engine.kokoro_synthesize = fake_kokoro


def _wait_voice(timeout: float = 60) -> None:
    """Wait until no voice thread is running."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        with voice_dashboard._voice_lock:
            if not any(s['status'] == 'running' for s in voice_dashboard._voice_states.values()):
                return
        time.sleep(0.05)
    raise AssertionError('voice thread did not finish')


class NarrationUnitTests(unittest.TestCase):
    """Pure helpers: pronunciations, pauses, trimming, warnings, voice suggestion."""

    def setUp(self) -> None:
        """Load the config."""
        self.config = base._test_config('horror')

    def test_pronunciations_whole_words_single_pass(self) -> None:
        """Whole words only, any case, possessives work, replacements are never re-replaced."""
        table = {'Merritt': 'Merrit', 'cat': 'dog', 'dog': 'bird'}
        self.assertEqual(ne.apply_pronunciations("Mr. Merritt's cat, MERRITT, Merrittville", table),
                         "Mr. Merrit's dog, Merrit, Merrittville")
        self.assertEqual(ne.apply_pronunciations('same', {}), 'same')

    def test_pause_insertion_is_exact(self) -> None:
        """Joined length = parts + one pause between each, and the gap is silent."""
        part = np.full(RATE, 0.5, dtype=np.float32)
        out = ne.join_with_silence([part, part, part], 0.5)
        self.assertEqual(len(out), 3 * RATE + 2 * RATE // 2)
        self.assertFalse(out[RATE:RATE + RATE // 2].any())
        self.assertTrue(out[RATE + RATE // 2] == 0.5)
        self.assertEqual(len(ne.join_with_silence([part, part], 0)), 2 * RATE)

    def test_kokoro_edges_do_not_stretch_the_pause(self) -> None:
        """Silence at the ends of each paragraph is trimmed, so the slider value is what you hear."""
        settings = ne.clean_settings({'pause_paragraph_seconds': 0.8}, self.config, 'am_michael')
        audio, _ = ne.voice_text('one two three four five\n\none two three four five', settings, self.config)
        loud = np.flatnonzero(np.abs(audio) > 0.01)
        gap = np.diff(loud).max() / RATE
        self.assertAlmostEqual(gap, 0.8 + 2 * self.config['voice']['trim_pad_ms'] / 1000, delta=0.01)

    def test_duration_warnings(self) -> None:
        """Under 8:00 and over 15:00 warn; the limits themselves do not."""
        self.assertIn('mid-roll', ne.duration_warnings(479.9, self.config)[0])
        self.assertIn('7:59', ne.duration_warnings(479.9, self.config)[0])
        self.assertEqual(ne.duration_warnings(480, self.config), [])
        self.assertEqual(ne.duration_warnings(900, self.config), [])
        self.assertIn('over 15:00', ne.duration_warnings(901, self.config)[0])

    def test_voice_suggestion(self) -> None:
        """Gender field wins; old blueprints are inferred only when obvious; else first favourite."""
        def pick(**narrator):
            return ne.suggest_voice(narrator, self.config)
        self.assertEqual(pick(gender='male'), 'am_michael')
        self.assertEqual(pick(gender='female'), 'af_heart')
        self.assertEqual(pick(gender='unspecified', voice_notes=['he mumbles']), 'af_heart')
        self.assertEqual(pick(job='driver', voice_notes=["short sentences when he's scared"]), 'am_michael')
        self.assertEqual(ne.narrator_gender({'job': 'nurse', 'voice_notes': ['she counts aloud']}), 'f')
        self.assertIsNone(ne.narrator_gender({'job': 'nurse', 'voice_notes': ['quotes her boss when he shouts']}))
        self.assertEqual(pick(job='night clerk', voice_notes=['counts']), 'af_heart')

    def test_settings_validation_and_catalogue(self) -> None:
        """Out-of-range or unknown values are refused; favourites are not repeated in the list."""
        for bad in ({'speed': 1.5}, {'speed': 'fast'}, {'speed': 'nan'}, {'voice': 'nope'},
                    {'pause_beat_seconds': -1}):
            with self.assertRaises(ValueError, msg=bad):
                ne.clean_settings(bad, self.config, 'af_heart')
        cat = ne.voice_catalogue(self.config)
        favs = [v['id'] for v in cat['favourites']]
        others = [v['id'] for g in cat['others'] for v in g['voices']]
        self.assertEqual(favs[0], 'af_heart')
        self.assertFalse(set(favs) & set(others))
        self.assertEqual(sorted(favs + others), sorted(voice_engine.KOKORO_VOICES))

    def test_new_blueprints_must_state_gender(self) -> None:
        """The blueprint schema requires the narrator's gender."""
        schema = json.loads(Path('prompts/horror/blueprint_schema.json').read_text(encoding='utf-8'))
        narrator = schema['properties']['narrator']
        self.assertIn('gender', narrator['required'])
        self.assertEqual(narrator['properties']['gender']['enum'], ['male', 'female', 'unspecified'])


class NarrationRunTests(unittest.TestCase):
    """Whole runs on a job that went through the (fake) stage 1 pipeline."""

    _seed = 100

    @classmethod
    def setUpClass(cls) -> None:
        """Schema, channel and Flask client."""
        init_db()
        idea_engine.ensure_premises_table()
        idea_engine.register_channel('horror', base._test_config('horror'))
        import app as app_module
        cls.client = app_module.app.test_client()

    def setUp(self) -> None:
        """A fresh job with an approved script; beat 2 has two paragraphs and the name Merritt."""
        os.environ.update(FAKE_MODE='ok', FAKE_SLEEP='0', FAKE_BP_BUDGET='150', FAKE_WRITE_WORDS='150',
                          FAKE_WRITE_DIGITS='0', FAKE_WRITE_NO_FINAL='0')
        fake.update(fail_on_call=None, gate=None)
        NarrationRunTests._seed += 1
        self.job = base._approved_job(self._seed)
        self.assertTrue(write_engine.run_write(self.job)['success'])
        self.assertTrue(write_engine.approve_script(
            self.job, [{'index': 2, 'text': 'Dale Merritt was here.\n\nMerritt left.'}])['success'])
        self.config = base._test_config('horror')
        self.paths = ne.audio_paths(self.job, str(AUDIO))
        calls.clear()

    def tearDown(self) -> None:
        """Release and wait for background threads."""
        if fake['gate']:
            fake['gate'].set()
        _wait_voice()

    def _data(self) -> dict:
        """Current voice.json."""
        return ne.load_voice_data(self.job, str(AUDIO))

    def _beats(self) -> dict:
        """Bytes of every beat file."""
        return {p.name: p.read_bytes() for p in self.paths['beats'].glob('*.wav')}

    def test_full_run_files_timings_and_pronunciation(self) -> None:
        """All files appear, timings add up, loudness is on target, the saved script is untouched."""
        script_file = base._SCRIPTS_DIR / f'{self.job}_script.json'
        before = script_file.read_bytes()
        res = ne.run_narration(self.job, {})
        self.assertTrue(res['success'], res)
        self.assertEqual(get_job(self.job)['status'], 'voice_review')
        self.assertEqual(get_job(self.job)['audio_path'], str(self.paths['wav']))

        spoken = ' '.join(c['text'] for c in calls)
        self.assertIn('Dale Merrit was here.', spoken)
        self.assertNotIn('Merritt', spoken)
        self.assertEqual(script_file.read_bytes(), before)
        self.assertIn('Merritt', (base._SCRIPTS_DIR / f'{self.job}_narration.txt').read_text(encoding='utf-8'))

        data = self._data()
        self.assertEqual({c['voice'] for c in calls}, {'am_michael'}, 'male narrator → first male favourite')
        self.assertEqual(len(self._beats()), 10)
        self.assertEqual(data['beats'][1]['paragraphs'], 2)
        expected = sum(b['duration_seconds'] for b in data['beats']) + 9 * 1.2
        self.assertAlmostEqual(data['total_duration_seconds'], expected, delta=0.1)
        self.assertAlmostEqual(data['beats'][1]['start_seconds'], data['beats'][0]['duration_seconds'] + 1.2, delta=0.02)
        self.assertAlmostEqual(data['loudness']['output_lufs'], -16, delta=0.7)
        info = sf.info(str(self.paths['wav']))
        self.assertEqual((info.samplerate, info.channels), (48000, 1))
        self.assertGreater(self.paths['mp3'].stat().st_size, 1000)
        self.assertIn('mid-roll', data['warnings'][0])
        self.assertFalse(list(AUDIO.glob(f'{self.job}_tmp_*')), 'working folder is removed')

    def test_revoice_only_replaces_that_beat(self) -> None:
        """Re-voicing beat 4 slower changes only beat_04.wav, keeps the voice, and re-joins."""
        self.assertTrue(ne.run_narration(self.job, {'voice': 'bm_george', 'pause_beat_seconds': 2})['success'])
        self.assertEqual({c['lang'] for c in calls}, {'b'}, 'British voice uses British pronunciation rules')
        beats, data, wav = self._beats(), self._data(), self.paths['wav'].read_bytes()
        calls.clear()
        res = ne.run_narration(self.job, {'speed': 0.8, 'voice': 'af_heart'}, beat_index=4)
        self.assertTrue(res['success'], res)
        self.assertEqual([(c['voice'], c['speed']) for c in calls], [('bm_george', 0.8)])
        after, new = self._beats(), self._data()
        self.assertEqual([n for n in beats if beats[n] != after[n]], ['beat_04.wav'])
        self.assertNotEqual(self.paths['wav'].read_bytes(), wav)
        self.assertEqual(new['settings'], data['settings'])
        self.assertEqual(new['beats'][3]['speed'], 0.8)
        grown = new['beats'][3]['duration_seconds'] - data['beats'][3]['duration_seconds']
        self.assertGreater(grown, 0.5)
        self.assertAlmostEqual(new['total_duration_seconds'] - data['total_duration_seconds'], grown, delta=0.05)
        self.assertEqual(new['beats'][2]['start_seconds'], data['beats'][2]['start_seconds'])
        self.assertAlmostEqual(new['beats'][4]['start_seconds'] - data['beats'][4]['start_seconds'], grown, delta=0.03)
        self.assertEqual(ne.list_versions(self.job, str(AUDIO)), [])

    def test_regenerate_all_keeps_previous_version(self) -> None:
        """Regenerating with other settings keeps the old narration, beats and JSON in <job>_v1."""
        ne.run_narration(self.job, {})
        beats, wav = self._beats(), self.paths['wav'].read_bytes()
        res = ne.run_narration(self.job, {'voice': 'am_onyx', 'speed': 0.9})
        self.assertEqual(res['version'], 2)
        old = AUDIO / f'{self.job}_v1'
        self.assertEqual((old / 'narration.wav').read_bytes(), wav)
        self.assertEqual({p.name: p.read_bytes() for p in old.glob('beat_*.wav')}, beats)
        self.assertEqual(json.loads((old / 'voice.json').read_text('utf-8'))['settings']['voice'], 'am_michael')
        self.assertEqual(self._data()['settings']['voice'], 'am_onyx')

    def test_failure_keeps_everything_and_returns_status(self) -> None:
        """A run that fails half-way changes no file and restores the previous status."""
        fake['fail_on_call'] = 3
        self.assertFalse(ne.run_narration(self.job, {})['success'])
        self.assertEqual(get_job(self.job)['status'], 'script_approved')
        self.assertIsNone(self._data())
        fake['fail_on_call'] = None
        ne.run_narration(self.job, {})
        beats, wav = self._beats(), self.paths['wav'].read_bytes()
        fake['fail_on_call'] = len(calls) + 5
        self.assertFalse(ne.run_narration(self.job, {'speed': 0.8})['success'])
        job = get_job(self.job)
        self.assertEqual((job['status'], job['error_module']), ('voice_review', 'narration_engine'))
        self.assertIn('fake Kokoro failure', job['error_message'])
        self.assertEqual((self._beats(), self.paths['wav'].read_bytes()), (beats, wav))
        self.assertEqual(ne.list_versions(self.job, str(AUDIO)), [])

    def test_script_edit_after_voicing_blocks_approval(self) -> None:
        """Editing beat 5 flags it; approval is refused until it is re-voiced."""
        ne.run_narration(self.job, {})
        r = self.client.post(f'/api/script/{self.job}/approve', json={'beats': [{'index': 5, 'text': 'New words here.'}]})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(get_job(self.job)['status'], 'script_approved')
        self.assertIn('Re-voice beat 5 before approving', self.client.get(f'/jobs/{self.job}').get_data(as_text=True))
        update_job_status(self.job, 'voice_review')
        res = ne.approve_narration(self.job)
        self.assertFalse(res['success'])
        self.assertIn('re-voice beat 5', res['error'])
        self.assertTrue(ne.run_narration(self.job, {}, beat_index=5)['success'])
        self.assertTrue(ne.approve_narration(self.job)['success'])
        self.assertEqual(get_job(self.job)['status'], 'voice_approved')

    def test_needs_approved_script(self) -> None:
        """No voice panel and no voicing before the script is approved."""
        update_job_status(self.job, 'script_review')
        self.assertFalse(ne.run_narration(self.job, {})['success'])
        self.assertEqual(get_job(self.job)['status'], 'script_review')
        self.assertEqual(self.client.post(f'/api/voice/{self.job}/generate', json={}).status_code, 400)
        self.assertNotIn('Voice settings', self.client.get(f'/jobs/{self.job}').get_data(as_text=True))

    def test_dashboard_flow(self) -> None:
        """Panel → preview → background run with progress → players → re-voice → approve."""
        url = f'/api/voice/{self.job}'
        page = self.client.get(f'/jobs/{self.job}').get_data(as_text=True)
        self.assertIn('Generate narration', page)
        self.assertRegex(page, r'<option value="am_michael" selected>Michael \(male\)')

        r = self.client.post(f'{url}/preview', json={'voice': 'af_bella', 'speed': '1.1'})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(len(calls), 1, 'preview voices one paragraph')
        self.assertEqual((calls[0]['voice'], calls[0]['speed']), ('af_bella', 1.1))
        self.assertEqual(self.client.get(r.get_json()['url']).mimetype, 'audio/wav')
        self.assertEqual(get_job(self.job)['status'], 'script_approved')
        self.assertEqual(self.client.post(f'{url}/preview', json={'speed': 9}).status_code, 400)

        fake['gate'] = threading.Event()
        self.assertEqual(self.client.post(f'{url}/generate', json={'voice': 'am_michael'}).status_code, 202)
        self.assertEqual(self.client.get(f'{url}/status').get_json()['status'], 'running')
        self.assertEqual(self.client.post(f'{url}/generate', json={}).status_code, 409)
        fake['gate'].set()
        _wait_voice()
        st = self.client.get(f'{url}/status').get_json()
        self.assertEqual((st['status'], st['done'], st['total']), ('done', 10, 10))

        page = self.client.get(f'/jobs/{self.job}').get_data(as_text=True)
        self.assertIn('Approve narration', page)
        self.assertEqual(len(re.findall(r'audio/beat_\d\d\.wav', page)), 10)
        self.assertIn('mid-roll', page)
        self.assertIn('Save script edits', page)
        self.assertNotIn('Regenerate whole script', page)
        part = self.client.get(f'{url}/audio/narration.mp3', headers={'Range': 'bytes=0-99'})
        self.assertEqual((part.status_code, len(part.data)), (206, 100), 'players can seek')
        for bad in ('voice.json', 'beat_99.wav', '..%2f..%2fconfig.json'):
            self.assertEqual(self.client.get(f'{url}/audio/{bad}').status_code, 404)

        self.assertEqual(self.client.post(f'{url}/beat', json={'beat': 3, 'speed': '0.9'}).status_code, 202)
        _wait_voice()
        self.assertEqual(self._data()['beats'][2]['speed'], 0.9)
        self.assertEqual(self.client.post(f'{url}/approve').status_code, 200)
        self.assertEqual(get_job(self.job)['status'], 'voice_approved')

    def test_interrupted_run_is_reported(self) -> None:
        """'voicing' with no thread (dashboard restarted) can be started again."""
        update_job_status(self.job, 'voicing')
        self.assertEqual(self.client.get(f'/api/voice/{self.job}/status').get_json()['status'], 'interrupted')
        self.assertTrue(ne.run_narration(self.job, {})['success'])
        self.assertEqual(get_job(self.job)['status'], 'voice_review')


if __name__ == '__main__':
    unittest.main()
