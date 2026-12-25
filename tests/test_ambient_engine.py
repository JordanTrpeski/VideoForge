"""
test_ambient_engine.py
======================
Offline tests for the ambient library: modules/ambient_engine.py and ambient_dashboard.py.
ffmpeg is really used, on short generated tones. Library, uploads and logs live in the temp
folder set up by test_idea_engine.

Input:  none
Output: unittest results
Logs:   a temp folder (VIDEOFORGE_LOG_DIR) — never the real logs/

Run:
    venv312\\Scripts\\python.exe -m unittest tests.test_ambient_engine -v
"""

# 1. Standard library
import io
import json
import os
import shutil
import time
import unittest
from pathlib import Path

# 2. Third-party libraries
import numpy as np
import soundfile as sf

# 3. Local modules (test_idea_engine sets up the isolated environment on import)
import tests.test_idea_engine as base
import ambient_dashboard
from modules import ambient_engine as ae

ambient_dashboard.load_channel_config = base._test_config

RATE = 48000
META = {'name': 'Low Hum', 'source': 'YouTube Audio Library', 'licence': 'CC0 / public domain'}


def _source(seconds: float = 20, split: float = 10, kind: str = 'WAV') -> io.BytesIO:
    """A stereo file: 200 Hz until `split`, then 1000 Hz, so a cut can be recognised."""
    t = np.arange(int(seconds * RATE)) / RATE
    tone = 0.02 * np.sin(2 * np.pi * np.where(t < split, 200, 1000) * t)
    buf = io.BytesIO()
    sf.write(buf, np.column_stack([tone, tone]), RATE, format=kind)
    buf.seek(0)
    return buf


def _rms(audio: np.ndarray) -> float:
    """RMS level of a block."""
    return float(np.sqrt((audio ** 2).mean()))


class AmbientTests(unittest.TestCase):
    """Import, cut, fades, levelling, sidecar fields, editing and deleting."""

    def setUp(self) -> None:
        """Start with an empty library."""
        self.config = base._test_config('horror')
        for key in ('library_dir', 'upload_dir'):
            path = Path(self.config['ambient'][key])
            self.assertTrue(path.is_relative_to(Path(base._TMP)))
            shutil.rmtree(path, ignore_errors=True)
        import app as app_module
        self.client = app_module.app.test_client()

    def _save(self, **changes) -> dict:
        """Upload the test tone and save a selection of it."""
        up = ae.save_upload(_source(), 'C:\\Users\\me\\My hum.wav', self.config)
        self.assertTrue(up['success'], up)
        raw = {**META, 'start_seconds': 10, 'end_seconds': 18, 'fade_in_seconds': 2, 'fade_out_seconds': 3, **changes}
        return ae.save_clip(up['upload_id'], raw, self.config)

    def test_cut_fades_and_level(self) -> None:
        """The right part is cut, both fades are applied and the clip lands on the target loudness."""
        res = self._save()
        self.assertTrue(res['success'], res)
        audio, rate = sf.read(res['output_path'])
        self.assertEqual((rate, audio.shape), (RATE, (8 * RATE, 2)))
        mono = audio[:, 0]
        crossings = np.count_nonzero(np.diff(mono[3 * RATE:4 * RATE] >= 0))
        self.assertAlmostEqual(crossings, 2000, delta=5, msg='the 1000 Hz half must be the part that was cut')
        middle = _rms(mono[3 * RATE:4 * RATE])
        self.assertLess(_rms(mono[:RATE // 20]), middle * 0.05)
        self.assertLess(_rms(mono[-RATE // 20:]), middle * 0.05)
        self.assertAlmostEqual(_rms(mono[int(0.95 * RATE):int(1.05 * RATE)]) / middle, 0.5, delta=0.03)
        self.assertAlmostEqual(_rms(mono[int(6.45 * RATE):int(6.55 * RATE)]) / middle, 0.5, delta=0.03)
        self.assertAlmostEqual(ae.measure_loudness(Path(res['output_path']))['lufs'], -20, delta=0.3)

    def test_sidecar_contents_and_cleanup(self) -> None:
        """The sidecar holds every field, the upload is removed, and equal names get their own slug."""
        first, second = self._save(), self._save()
        self.assertEqual((first['slug'], second['slug']), ('low-hum', 'low-hum-2'))
        data = json.loads((Path(self.config['ambient']['library_dir']) / 'low-hum.json').read_text(encoding='utf-8'))
        for key, value in {**META, 'attribution': '', 'attribution_required': False, 'original_file': 'My hum.wav',
                           'start_seconds': 10, 'end_seconds': 18, 'duration_seconds': 8, 'last_used_at': None}.items():
            self.assertEqual(data[key], value, key)
        self.assertTrue(data['created_at'])
        self.assertEqual(list(Path(self.config['ambient']['upload_dir']).glob('*')), [])

    def test_required_fields(self) -> None:
        """Name, source and licence are required, and so is attribution text when it is flagged."""
        for bad in ({'name': ' '}, {'source': ''}, {'licence': None}, {'attribution_required': True}):
            res = self._save(**bad)
            self.assertFalse(res['success'], bad)
        self.assertEqual(ae.list_clips(self.config)['clips'], [])
        self.assertTrue(self._save(attribution_required=True, attribution='Hum by A. Person')['success'])

    def test_bad_selections(self) -> None:
        """Selections and fades that do not fit are refused."""
        for bad in ({'end_seconds': 25}, {'start_seconds': 17}, {'start_seconds': -1}, {'end_seconds': 'nan'},
                    {'fade_in_seconds': 6}, {'fade_out_seconds': ''}):
            self.assertFalse(self._save(**bad)['success'], bad)

    def test_peaky_clip_reaches_target_without_clipping(self) -> None:
        """Loud peaks are limited instead of clipping or holding the level down."""
        rng = np.random.default_rng(1)
        audio = rng.normal(scale=0.02, size=(12 * RATE, 2))
        audio[::RATE] = 0.9
        buf = io.BytesIO()
        sf.write(buf, audio, RATE, format='WAV')
        buf.seek(0)
        up = ae.save_upload(buf, 'peaky.wav', self.config)
        res = ae.save_clip(up['upload_id'], {**META, 'start_seconds': 0, 'end_seconds': 12, 'fade_in_seconds': 0,
                                             'fade_out_seconds': 0}, self.config)
        self.assertTrue(res['success'], res)
        loud = res['clip']['loudness']
        self.assertAlmostEqual(loud['output_lufs'], -20, delta=1)
        self.assertLess(loud['output_true_peak_db'], 0)

    def test_uploads_formats_and_garbage(self) -> None:
        """All four formats are read; other types and broken files are refused and removed."""
        for ext, kind in (('mp3', 'MP3'), ('ogg', 'OGG'), ('flac', 'FLAC')):
            up = ae.save_upload(_source(6, kind=kind), f'a.{ext}', self.config)
            self.assertTrue(up['success'], up)
            self.assertAlmostEqual(up['duration_seconds'], 6, delta=0.1)
            self.assertAlmostEqual(max(up['peaks']), 0.02, delta=0.01)
        before = len(list(Path(self.config['ambient']['upload_dir']).glob('*')))
        self.assertFalse(ae.save_upload(_source(6), 'a.m4a', self.config)['success'])
        self.assertFalse(ae.save_upload(io.BytesIO(b'not audio' * 500), 'a.mp3', self.config)['success'])
        self.assertEqual(len(list(Path(self.config['ambient']['upload_dir']).glob('*'))), before)

    def test_old_uploads_are_purged(self) -> None:
        """An abandoned upload is removed by a later import; other files are left alone."""
        old = ae.save_upload(_source(6), 'old.wav', self.config)
        folder = Path(self.config['ambient']['upload_dir'])
        (folder / 'notes.txt').write_text('keep')
        for path in folder.glob('*'):
            os.utime(path, (time.time() - 1e6,) * 2)
        ae.save_upload(_source(6), 'new.wav', self.config)
        self.assertIsNone(ae.load_upload(old['upload_id'], self.config))
        self.assertTrue((folder / 'notes.txt').exists())

    def test_page_and_api(self) -> None:
        """Upload, save, play, edit and delete through the dashboard."""
        self.assertIn(b'No tracks yet', self.client.get('/ambient').data)
        up = self.client.post('/api/ambient/upload', data={'file': (_source(), 'hum.wav')}).get_json()
        self.assertTrue(up['success'], up)
        part = self.client.get(f"/api/ambient/upload/{up['upload_id']}/audio", headers={'Range': 'bytes=0-99'})
        self.assertEqual((part.status_code, len(part.data)), (206, 100))
        part.close()
        body = {**META, 'start_seconds': 0, 'end_seconds': 8, 'fade_in_seconds': 1, 'fade_out_seconds': 1}
        res = self.client.post(f"/api/ambient/upload/{up['upload_id']}/save", json=body)
        self.assertEqual((res.status_code, res.get_json()['slug']), (200, 'low-hum'))
        audio = self.client.get('/api/ambient/low-hum/audio')
        self.assertEqual(audio.status_code, 200)
        audio.close()

        self.assertEqual(self.client.post('/api/ambient/low-hum/edit', json={**META, 'name': ''}).status_code, 400)
        self.assertEqual(self.client.post('/api/ambient/low-hum/edit', json={
            **META, 'name': '<b>Hum</b>', 'attribution_required': True, 'attribution': 'By me'}).status_code, 200)
        page = self.client.get('/ambient').data
        self.assertIn(b'&lt;b&gt;Hum&lt;/b&gt;', page)
        self.assertIn(b'attribution required', page)

        self.assertEqual(self.client.post('/api/ambient/..%5Cx/delete').status_code, 400)
        self.assertEqual(self.client.post('/api/ambient/low-hum/delete').status_code, 200)
        self.assertEqual(list(Path(self.config['ambient']['library_dir']).glob('*')), [])

    def test_audio_without_sidecar_is_not_offered(self) -> None:
        """A WAV whose licence details are missing is listed as unusable."""
        self._save()
        (Path(self.config['ambient']['library_dir']) / 'low-hum.json').write_text('{"name": "x"}')
        self.assertEqual(ae.list_clips(self.config), {'clips': [], 'ignored': ['low-hum.wav']})


if __name__ == '__main__':
    unittest.main()
