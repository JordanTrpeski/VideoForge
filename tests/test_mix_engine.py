"""
test_mix_engine.py
==================
Offline tests for stage 3: modules/mix_engine.py and mix_dashboard.py. ffmpeg is really used,
on short generated tones. Database, logs, library and audio live in the temp folder set up by
test_idea_engine.

The narration is a 1000 Hz tone and the ambient a 200 Hz tone, so both can be measured
separately inside the finished mix.

Input:  none
Output: unittest results
Logs:   a temp folder (VIDEOFORGE_LOG_DIR) — never the real logs/

Run:
    venv312\\Scripts\\python.exe -m unittest tests.test_mix_engine -v
"""

# 1. Standard library
import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

# 2. Third-party libraries
import numpy as np
import soundfile as sf

# 3. Local modules (test_idea_engine sets up the isolated environment on import)
import tests.test_idea_engine as base
import mix_dashboard
import voice_dashboard
from database import get_connection, get_job, init_db, update_job_status
from modules import ambient_engine as ae, idea_engine, mix_engine as me, narration_engine as ne

for module in (me, ne, mix_dashboard, voice_dashboard):
    module.load_channel_config = base._test_config

RATE = 48000
SPEECH = [(0, 4), (7, 10)]   # seconds with narration; silence in between and until 12
NARRATION_SECONDS = 12


def _tone(freq: float, seconds: float, level: float = 0.2) -> np.ndarray:
    """A sine tone."""
    return level * np.sin(2 * np.pi * freq * np.arange(int(seconds * RATE)) / RATE)


def _level(audio: np.ndarray, freq: float, start: float, end: float) -> float:
    """Level in dB of one frequency between two times."""
    part = audio[int(start * RATE):int(end * RATE)]
    t = np.arange(len(part)) / RATE
    return 20 * np.log10(2 * abs(np.mean(part * np.exp(-2j * np.pi * freq * t))) + 1e-9)


class MixTests(unittest.TestCase):
    """Looping, timing, ducking, loudness, settings, status flow and the dashboard."""

    _next = 900

    @classmethod
    def setUpClass(cls) -> None:
        """Schema and Flask client."""
        init_db()
        idea_engine.ensure_premises_table()
        import app as app_module
        cls.client = app_module.app.test_client()

    def setUp(self) -> None:
        """A horror job with an approved narration, and an empty library."""
        self.config = base._test_config('horror')
        self.library = Path(self.config['ambient']['library_dir'])
        self.assertTrue(self.library.is_relative_to(Path(base._TMP)))
        shutil.rmtree(self.library, ignore_errors=True)
        self.library.mkdir(parents=True)
        MixTests._next += 1
        self.job = f'mix{self._next}'
        conn = get_connection()
        conn.execute("INSERT INTO jobs (id, topic, status, mode, channel_id) VALUES (?, 'Mix test', 'voice_approved', "
                     "'horror', 'horror')", (self.job,))
        conn.commit()
        conn.close()
        self.audio = ne.audio_paths(self.job, self.config['voice']['output_dir'])
        self.audio['wav'].parent.mkdir(parents=True, exist_ok=True)
        voice = np.zeros(NARRATION_SECONDS * RATE)
        for a, b in SPEECH:
            voice[a * RATE:b * RATE] = _tone(1000, b - a)
        sf.write(self.audio['wav'], voice, RATE)
        self.audio['mp3'].write_bytes(b'stand-in')
        self.paths = me.mix_paths(self.job, self.config)

    def _clip(self, slug: str, seconds: float = 40, freq: float = 200, **extra) -> dict:
        """Put a track straight into the library."""
        sf.write(self.library / f'{slug}.wav', np.column_stack([_tone(freq, seconds, 0.1)] * 2), RATE)
        clip = {'slug': slug, 'name': slug.title(), 'source': 'Own recording', 'licence': 'CC BY 4.0',
                'attribution': 'By Someone', 'attribution_required': True, 'duration_seconds': seconds,
                'fade_in_seconds': 0, 'fade_out_seconds': 0, 'created_at': '2026-01-01T00:00:00',
                'last_used_at': None, 'peaks': [0.1], **extra}
        (self.library / f'{slug}.json').write_text(json.dumps(clip), encoding='utf-8')
        return clip

    def _render(self, clip, **changes) -> np.ndarray:
        """Render an un-levelled mix and return its left channel."""
        settings = me.clean_settings({'track': clip['slug'] if clip else '', **changes}, self.config)
        with tempfile.TemporaryDirectory(dir=base._TMP) as tmp:
            me.render_mix(self.audio['wav'], clip, settings, Path(tmp) / 'raw.wav', Path(tmp), self.config)
            audio, _ = sf.read(Path(tmp) / 'raw.wav')
        return audio[:, 0]

    def test_lead_in_tail_and_fades(self) -> None:
        """Speech starts after the lead-in, the length is exact, and the ambient fades at both ends."""
        out = self._render(self._clip('long'), lead_in_s=2, tail_s=5, fade_in_s=2, fade_out_s=4, duck_db=0,
                           ambient_volume_db=0)
        self.assertEqual(len(out), (2 + NARRATION_SECONDS + 5) * RATE)
        self.assertLess(_level(out, 1000, 0, 1.95), -60)
        self.assertAlmostEqual(_level(out, 1000, 2.05, 3), -14, delta=0.3)
        full = _level(out, 200, 7, 8)
        self.assertAlmostEqual(full, -20, delta=0.3)
        self.assertAlmostEqual(_level(out, 200, 0.95, 1.05) - full, -6, delta=0.7)
        self.assertAlmostEqual(_level(out, 200, 16.95, 17.05) - full, -6, delta=0.7)
        self.assertLess(_level(out, 200, 18.95, 19), full - 30)

    def test_loop_covers_total_without_dips(self) -> None:
        """A short track with import fades loops to the exact length and never drops out."""
        rng = np.random.default_rng(1)
        clip = self._clip('short', 9, fade_in_seconds=1, fade_out_seconds=1)
        noise = rng.normal(scale=0.05, size=(9 * RATE, 2))
        noise[:RATE] *= np.linspace(0, 1, RATE)[:, None]
        noise[-RATE:] *= np.linspace(1, 0, RATE)[:, None]
        sf.write(self.library / 'short.wav', noise, RATE)
        self.assertEqual(me.loop_plan(clip, self.config), {'start': 1, 'length': 7, 'crossfade': 2})
        sf.write(self.audio['wav'], np.zeros(NARRATION_SECONDS * RATE) + 1e-6, RATE)
        out = self._render(clip, lead_in_s=5, tail_s=20, fade_in_s=0, fade_out_s=0, duck_db=0, ambient_volume_db=0)
        self.assertEqual(len(out), 37 * RATE)
        levels = [20 * np.log10(out[i:i + RATE // 2].std()) for i in range(0, len(out), RATE // 2)]
        self.assertLess(max(levels) - min(levels), 2, levels)

    def test_loop_lengths(self) -> None:
        """Repeats are (length - crossfade) apart, and tiny tracks still work."""
        clip = self._clip('tiny', 5, fade_in_seconds=2.4, fade_out_seconds=2.4)
        plan = me.loop_plan(clip, self.config)
        self.assertEqual(plan, {'start': 0, 'length': 5, 'crossfade': 2})
        with tempfile.TemporaryDirectory(dir=base._TMP) as tmp:
            bed = me.loop_ambient(self.library / 'tiny.wav', plan, 30, Path(tmp))
            # 16 copies: 16 * 5 - 15 * 2 = 50; 8 copies would be 26
            self.assertAlmostEqual(sf.info(str(bed)).duration, 50, delta=0.01)

    def test_ducking_follows_the_narration(self) -> None:
        """The ambient drops by about duck_db under speech and recovers in the pause."""
        clip = self._clip('long')
        for duck in (6, 12):
            out = self._render(clip, lead_in_s=2, duck_db=duck, ambient_volume_db=-10, fade_in_s=0, fade_out_s=0)
            before, speech, pause = (_level(out, 200, a, b) for a, b in ((0.5, 1.5), (4, 5.5), (8, 8.9)))
            self.assertAlmostEqual(before, -30, delta=0.3)
            self.assertAlmostEqual(speech - before, -duck, delta=2)
            self.assertAlmostEqual(pause, before, delta=1)

    def test_run_levels_and_records_licence(self) -> None:
        """A run reaches the target loudness and records settings, track and licence."""
        self._clip('hum')
        before = self.audio['wav'].read_bytes()
        res = me.run_mix(self.job, {'track': 'hum', 'tail_s': 3}, self.config)
        self.assertTrue(res['success'], res)
        self.assertEqual(get_job(self.job)['status'], 'mix_review')
        data = json.loads(self.paths['json'].read_text(encoding='utf-8'))
        self.assertEqual((data['track']['source'], data['track']['licence'], data['track']['attribution'],
                          data['settings']['tail_s']), ('Own recording', 'CC BY 4.0', 'By Someone', 3))
        self.assertAlmostEqual(data['total_duration_seconds'], 17, delta=0.02)
        self.assertAlmostEqual(ae.measure_loudness(self.paths['wav'])['lufs'], -14, delta=0.3)
        self.assertEqual(data['loudness']['mode'], 'linear')
        self.assertTrue(self.paths['mp3'].stat().st_size > 1000)
        self.assertEqual(self.audio['wav'].read_bytes(), before, 'the narration must stay untouched')
        self.assertEqual(list(self.paths['wav'].parent.glob(f'{self.job}_mix_*/')), [])

    def test_peaks_are_limited_not_pumped(self) -> None:
        """When peaks leave no room the level stays constant (linear) and under the ceiling."""
        rng = np.random.default_rng(2)
        audio = rng.normal(scale=0.03, size=NARRATION_SECONDS * RATE)
        audio[::RATE // 2] = 0.95
        sf.write(self.audio['wav'], audio, RATE)
        res = me.run_mix(self.job, {'track': ''}, self.config)
        self.assertTrue(res['success'], res)
        loud = res['mix']['loudness']
        self.assertEqual(loud['mode'], 'linear')
        self.assertAlmostEqual(loud['output_lufs'], -14, delta=0.5)
        self.assertLess(loud['output_true_peak_db'], -1)

    def test_empty_library_path(self) -> None:
        """No tracks: the page explains it and the mix is narration with silence around it."""
        self.assertEqual(me.default_settings(self.job, self.config)['track'], '')
        self.assertIn(b'The ambient library is empty', self.client.get(f'/jobs/{self.job}').data)
        res = me.run_mix(self.job, None, self.config)
        self.assertTrue(res['success'], res)
        self.assertIsNone(res['mix']['track'])
        self.assertAlmostEqual(res['mix']['loudness']['output_lufs'], -14, delta=0.3)
        audio, _ = sf.read(self.paths['wav'])
        self.assertEqual(len(audio), (2 + NARRATION_SECONDS + 5) * RATE)
        self.assertLess(np.abs(audio[:int(1.9 * RATE)]).max(), 0.001)
        self.assertLess(np.abs(audio[-int(4.9 * RATE):]).max(), 0.001)

    def test_least_recently_used(self) -> None:
        """Never-used tracks come first, then the one used longest ago; approval marks the track."""
        self._clip('a', last_used_at='2026-03-01T00:00:00')
        self._clip('b', last_used_at='2026-02-01T00:00:00')
        self.assertEqual(me.default_settings(self.job, self.config)['track'], 'b')
        self._clip('c')
        self.assertEqual(me.default_settings(self.job, self.config)['track'], 'c')
        self.assertTrue(me.run_mix(self.job, None, self.config)['success'])
        self.assertIsNone(ae.load_clip('c', self.config)['last_used_at'], 'only approval counts as use')
        self.assertTrue(me.approve_mix(self.job, self.config)['success'])
        self.assertEqual(get_job(self.job)['status'], 'mix_approved')
        self.assertTrue(ae.load_clip('c', self.config)['last_used_at'])
        self.assertEqual(ae.least_recently_used(ae.list_clips(self.config)['clips']), 'b')

    def test_settings_saved_and_validated(self) -> None:
        """Settings survive 'Back to editing'; bad ones are refused; a deleted track falls back."""
        self._clip('hum')
        self._clip('wind', created_at='2026-02-01T00:00:00')
        for bad in ({'duck_db': 99}, {'tail_s': 'x'}, {'lead_in_s': 'nan'}, {'track': 'nope'}, {'track': '../x'}):
            with self.assertRaises(ValueError, msg=bad):
                me.clean_settings(bad, self.config)
        wanted = {'track': 'wind', 'ambient_volume_db': -17, 'duck_db': 9, 'fade_in_s': 1.5, 'fade_out_s': 3,
                  'lead_in_s': 1, 'tail_s': 4}
        self.assertTrue(me.run_mix(self.job, wanted, self.config)['success'])
        self.assertTrue(me.reopen_mix(self.job)['success'])
        self.assertEqual(get_job(self.job)['status'], 'voice_approved')
        self.assertEqual(me.default_settings(self.job, self.config), wanted)
        ae.delete_clip('wind', self.config)
        self.assertEqual(me.default_settings(self.job, self.config), {**wanted, 'track': 'hum'})

    def test_failure_and_changed_narration(self) -> None:
        """A failed run restores the status and the old mix; a re-voiced narration needs a new mix."""
        self.assertTrue(me.run_mix(self.job, {}, self.config)['success'])
        old = self.paths['wav'].read_bytes()
        with mock.patch.object(me, 'level_mix', side_effect=RuntimeError('boom')):
            self.assertFalse(me.run_mix(self.job, {}, self.config)['success'])
        job = get_job(self.job)
        self.assertEqual((job['status'], job['error_module'], job['error_message']), ('mix_review', 'mix_engine', 'boom'))
        self.assertEqual(self.paths['wav'].read_bytes(), old)
        time.sleep(0.05)
        self.audio['wav'].write_bytes(self.audio['wav'].read_bytes())
        self.assertFalse(me.approve_mix(self.job, self.config)['success'])
        self.assertIn(b'lock the mix again', self.client.get(f'/jobs/{self.job}').data)

    def test_dashboard_flow(self) -> None:
        """Panel, preview audio, lock in the background, review, edit, approve."""
        self._clip('hum', 60)
        page = self.client.get(f'/jobs/{self.job}').data
        self.assertIn(b'Lock mix', page)
        self.assertIn(b'suggested, least recently used', page)
        self.assertEqual(len(self.client.get(f'/api/mix/{self.job}/peaks').get_json()['peaks']), 1200)
        res = self.client.get(f'/api/mix/{self.job}/ambient/hum')
        with open(Path(base._TMP) / 'served.wav', 'wb') as f:
            f.write(res.data)
        self.assertEqual(sf.info(f.name).duration, NARRATION_SECONDS + 10 + 20, 'cut to the longest possible mix')

        self.assertEqual(self.client.post(f'/api/mix/{self.job}/lock', json={'duck_db': 99}).status_code, 400)
        self.assertEqual(get_job(self.job)['status'], 'voice_approved')
        self.assertEqual(self.client.post(f'/api/mix/{self.job}/lock', json={'track': 'hum'}).status_code, 202)
        self.assertEqual(self.client.post(f'/api/mix/{self.job}/lock', json={'track': 'hum'}).status_code, 409)
        deadline = time.time() + 40
        while mix_dashboard.get_mix_state(self.job)['status'] == 'running' and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.client.get(f'/api/mix/{self.job}/status').get_json()['status'], 'done')
        page = self.client.get(f'/jobs/{self.job}').data
        for text in (b'Approve mix', b'Back to editing', b'LUFS', b'By Someone', b'attribution required'):
            self.assertIn(text, page)
        self.assertEqual(self.client.get(f'/api/mix/{self.job}/audio/mix.mp3').status_code, 200)
        self.assertEqual(self.client.get(f'/api/mix/{self.job}/audio/mix.json').status_code, 404)
        self.assertEqual(self.client.post(f'/api/mix/{self.job}/edit').status_code, 200)
        self.assertIn(b'Lock mix', self.client.get(f'/jobs/{self.job}').data)
        self.assertEqual(self.client.post(f'/api/mix/{self.job}/approve').status_code, 400)

    def test_interrupted_and_blocked(self) -> None:
        """An interrupted mix can be locked again; voicing is refused while a mix is being built."""
        update_job_status(self.job, 'mixing')
        self.assertEqual(mix_dashboard.get_mix_state(self.job)['status'], 'interrupted')
        self.assertEqual(self.client.get(f'/jobs/{self.job}').status_code, 200)
        self.assertEqual(self.client.post(f'/api/voice/{self.job}/generate', json={}).status_code, 409)
        self.assertTrue(me.run_mix(self.job, {}, self.config)['success'])
        update_job_status(self.job, 'script_approved')
        self.assertFalse(me.run_mix(self.job, {}, self.config)['success'])


if __name__ == '__main__':
    unittest.main()
