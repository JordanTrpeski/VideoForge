"""
test_render_engine.py
=====================
Offline tests for stage 5: render_engine and render_dashboard. ffmpeg is real, but the videos are
tiny (320x180) and made from generated pictures and tones. Database, logs, output and the channel
config that gets written live in the temp folder set up by test_idea_engine.

Input:  none
Output: unittest results
Logs:   a temp folder (VIDEOFORGE_LOG_DIR) — never the real logs/

Run:
    venv312\\Scripts\\python.exe -m unittest tests.test_render_engine -v
"""

# 1. Standard library
import json
import shutil
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

# 2. Third-party libraries
import numpy as np
import soundfile as sf
from PIL import Image

# 3. Local modules (test_idea_engine sets up the isolated environment on import)
import tests.test_idea_engine as base
import tests.test_storyboard_engine as sb
import render_dashboard
from database import get_connection, get_job, init_db, update_job_status
from modules import mix_engine, narration_engine as ne
from modules import idea_engine, render_engine as r5, storyboard_engine as se, visual_plan_engine as vp

CHANNELS = Path(base._TMP) / 'channels'
SIZE = (320, 180)


def _config(slug: str = 'horror') -> dict:
    """Test config: temp folders, a quick encoder, and the channel look from the temp channel file."""
    config = sb._config(slug)
    config['render']['output_dir'] = (Path(base._TMP) / 'videos').as_posix()
    config['render']['encoders']['best']['args'] = ['-preset', 'ultrafast', '-crf', '30']
    config['render']['preview'].update(height=90, clip_seconds=5)
    config.setdefault('_channel', {})['slug'] = 'horror'
    saved = json.loads((CHANNELS / 'horror' / 'config.json').read_text(encoding='utf-8'))
    config['render']['identity'] = {**saved['render']['identity'], 'outro_seconds': 3, 'grain': 0}
    return config


def _frame(video: str, seconds: float) -> np.ndarray:
    """One frame of a video as greyscale numbers."""
    raw = subprocess.run([r5._ffmpeg_bin(), '-v', 'error', '-ss', f'{seconds:.4f}', '-i', video, '-frames:v', '1', '-pix_fmt', 'gray',
                          '-f', 'rawvideo', '-'], capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.uint8).astype(int)


class RenderTests(unittest.TestCase):
    """Timeline, filters, channel lock, rendering, fallback, cleanup and the dashboard."""

    _next = 800

    @classmethod
    def setUpClass(cls) -> None:
        """Schema, Flask client and the source pictures, video and tone."""
        init_db()
        idea_engine.ensure_premises_table()
        (CHANNELS / 'horror').mkdir(parents=True, exist_ok=True)
        cls.media = Path(base._TMP) / 'render_media'
        cls.media.mkdir(exist_ok=True)
        ramp = np.tile(np.linspace(0, 255, 640, dtype=np.uint8), (426, 1))
        Image.fromarray(ramp).convert('RGB').save(cls.media / 'ramp.jpg')
        Image.new('RGB', (640, 426), (230, 230, 230)).save(cls.media / 'bright.jpg')
        Image.new('RGB', (640, 426), (30, 30, 30)).save(cls.media / 'dark.jpg')
        paper = Image.new('RGBA', SIZE, (0, 0, 0, 0))
        paper.paste((255, 255, 255, 255), (120, 60, 200, 120))
        paper.save(cls.media / 'paper.png')
        subprocess.run([r5._ffmpeg_bin(), '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=s=640x360:r=25:d=3', '-pix_fmt', 'yuv420p',
                        str(cls.media / 'clip.mp4')], check=True)
        import app as app_module
        cls.client = app_module.app.test_client()

    def setUp(self) -> None:
        """A horror job with an approved storyboard of 18 seconds, and a fresh copy of the channel config."""
        shutil.copy('channels/horror/config.json', CHANNELS / 'horror' / 'config.json')
        for target, name, value in ((r5, 'CHANNELS_DIR', CHANNELS), (r5, 'load_channel_config', _config),
                                    (render_dashboard, 'load_channel_config', _config),
                                    (base.ideas_dashboard, 'load_channel_config', _config)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.config = _config()
        self.assertTrue(Path(self.config['render']['output_dir']).is_relative_to(Path(base._TMP).as_posix()))
        RenderTests._next += 1
        self.job = f'rd{self._next}'
        conn = get_connection()
        conn.execute("INSERT INTO jobs (id, topic, status, mode, channel_id) VALUES (?, 'Render test', 'visuals_approved', 'horror', "
                     "'horror')", (self.job,))
        conn.commit()
        conn.close()
        self._write_mix()
        self.board = self._write_board()

    def _write_mix(self) -> None:
        """An 18 second tone as the approved mix."""
        audio = ne.audio_paths(self.job, self.config['voice']['output_dir'])
        audio['wav'].parent.mkdir(parents=True, exist_ok=True)
        sf.write(audio['wav'], np.zeros(800), 8000)
        audio['mp3'].write_bytes(b'stand-in')
        paths = mix_engine.mix_paths(self.job, self.config)
        tone = 0.2 * np.sin(np.arange(18 * 48000) * 2 * np.pi * 220 / 48000)
        sf.write(paths['wav'], np.column_stack([tone, tone]), 48000)
        paths['mp3'].write_bytes(b'stand-in')
        paths['json'].write_text(json.dumps({
            'created_at': 'm1', 'narration_start_seconds': 0, 'total_duration_seconds': 18, 'track': None,
            'settings': {'ambient_volume_db': -20, 'duck_db': 6, 'fade_out_s': 6}, 'files': {'mix_wav': str(paths['wav'])},
            'loudness': {'output_lufs': -14, 'input_lufs': -14, 'target_lufs': -14, 'output_true_peak_db': -2},
            'narration_stamp': audio['wav'].stat().st_mtime_ns}), encoding='utf-8')

    def _write_board(self) -> dict:
        """Two beats: photo, video | photo, black shot, photo — an artifact and a black screen at the end of beat 1."""
        def shot(sid: str, beat: int, start: float, end: float, file: str, motion: str) -> dict:
            media = {'key': f'k:{sid}', 'media': 'video' if file.endswith('mp4') else 'photo', 'file': (self.media / file).as_posix(),
                     'duration_s': 3, 'width': 640, 'height': 426, 'photographer': 'A', 'photographer_url': '', 'page_url': '', 'licence': 'Pexels'} if file else None
            return {'id': sid, 'beat_index': beat, 'shot_index': int(sid[-1]), 'start': start, 'end': end, 'duration_s': end - start,
                    'status': 'ok' if file else 'black', 'media': media, 'chosen': media and media['key'], 'candidates': [], 'motion': motion,
                    'query': 'q', 'media_pref': 'any'}
        board = {
            'job_id': self.job, 'version': 1, 'created_at': '2026-01-01T00:00:00', 'updated_at': 'u1', 'mix_created_at': 'm1',
            'total_duration_seconds': 18, 'width': SIZE[0], 'height': SIZE[1], 'model': 'sonnet', 'effort': 'medium', 'warnings': [],
            'preset_suggestion': 'vhs', 'source': {'provider': 'pexels', 'requests_used': 0, 'requests_left': 1},
            'approved': {'approved_at': 'x'}, 'credits': [],
            'beats': [{'index': 1, 'label': 'One', 'start': 0, 'end': 8, 'duration': 8}, {'index': 2, 'label': 'Two', 'start': 8, 'end': 18, 'duration': 10}],
            'shots': [shot('b1s1', 1, 0, 4, 'bright.jpg', 'zoom_in'), shot('b1s2', 1, 4, 8, 'clip.mp4', 'static'),
                      shot('b2s1', 2, 8, 12, 'ramp.jpg', 'pan_left'), shot('b2s2', 2, 12, 14, '', 'static'),
                      shot('b2s3', 2, 14, 18, 'dark.jpg', 'zoom_out')],
            'artifacts': [{'id': 'a1', 'template': 'record', 'beat_index': 1, 'offset_s': 1, 'duration_s': 2.5, 'start': 1, 'end': 3.5,
                           'file': (self.media / 'paper.png').as_posix(), 'fields': {}}],
            'black_screens': [{'id': 'k1', 'beat_index': 1, 'offset_s': 6.5, 'duration_s': 1, 'start': 6.5, 'end': 7.5}]}
        self._save_board(board)
        return board

    def _save_board(self, board: dict) -> None:
        """Write storyboard.json."""
        mix_engine._save_json(se.job_dir(self.job, self.config) / 'storyboard.json', board)

    def _look(self) -> dict:
        """Current look."""
        return r5.load_look(self.job, self.board, self.config)

    def _timeline(self, **identity) -> dict:
        """Timeline with some identity settings replaced."""
        look = self._look()
        look['identity'].update(identity)
        return r5.build_timeline(self.board, look, self.config)

    def _post(self, path: str, body: dict = None) -> tuple:
        """POST to the render API; returns (status, json)."""
        res = self.client.post(f'/api/render/{self.job}/{path}', json=body or {})
        return res.status_code, res.get_json()

    def _wait(self) -> dict:
        """Wait for a background run."""
        for _ in range(600):
            st = self.client.get(f'/api/render/{self.job}/status').get_json()
            if st['status'] != 'running':
                return st
            time.sleep(0.1)
        self.fail('the run did not finish')

    def _leftovers(self) -> list:
        """Temporary folders of this job."""
        return list(Path(self.config['render']['output_dir']).glob(f'{self.job}_tmp_*'))

    # ── Filters ──

    def test_every_preset_renders(self) -> None:
        """The filter chain of every preset works in ffmpeg, with letterbox and all effects on, and they differ."""
        look, means = self._look(), {}
        look['identity'].update(letterbox=True, grain=8, vignette=0.5)
        look['tweaks'].update(brightness=20, contrast=-10, saturation=15, temperature=5, flicker=100)
        timeline = r5.build_timeline(self.board, look, self.config)
        work = Path(base._TMP) / 'presets'
        work.mkdir(exist_ok=True)
        for preset in self.config['render']['presets']:
            with self.subTest(preset):
                look['preset'] = preset
                # b2s1, the start of the crossfade into b1s2 (video), and the artifact
                pieces = [r5.split_range(timeline, f, f + 1)[0] for f in (300, 118, 60)]
                r5._render_pieces(timeline, pieces, look, SIZE, lambda n: ['-update', '1', str(work / f'{preset}{n}.png')],
                                  r5._ffmpeg_bin(), work, self.config, lambda *a: None, 'x')
                picture = np.asarray(Image.open(work / f'{preset}0.png').convert('RGB')).astype(int)
                self.assertEqual(picture.shape, (180, 320, 3))
                bar = r5._bar(*SIZE, self.config)
                self.assertGreater(bar, 15)
                self.assertLess(picture[:bar - 1].max(), 6, 'letterbox')
                means[preset] = picture[bar + 1:-bar - 1].mean(axis=(0, 1))
        self.assertGreater(means['sodium'][0] - means['sodium'][2], 15, 'sodium is warm')
        self.assertGreater(means['cold_night'][2], means['cold_night'][0], 'cold night is blue')
        self.assertLess(np.ptp(means['bleached']), np.ptp(means['sodium']), 'bleached has little colour')
        self.assertEqual(len({tuple(m.round(1)) for m in means.values()}), 4)

    def test_brightness_match(self) -> None:
        """Bright pictures get darker, dark ones lighter, within limits; it can be switched off."""
        bright, dark = (r5.measure_luma(str(self.media / f)) for f in ('bright.jpg', 'dark.jpg'))
        self.assertAlmostEqual(bright, 230, delta=2)
        self.assertAlmostEqual(dark, 30, delta=2)
        self.assertAlmostEqual(r5.measure_luma(str(self.media / 'clip.mp4')), 125, delta=40)
        self.assertLess(r5.match_gain(bright, self.config), 0.6)
        self.assertGreater(r5.match_gain(dark, self.config), 1.3)
        self.assertEqual(r5.match_gain(1, self.config), self.config['render']['match_gain'][1])
        self.config['render']['auto_brightness_match'] = False
        self.assertEqual(r5.match_gain(230, self.config), 1.0)

    # ── Timeline ──

    def test_transitions_and_black(self) -> None:
        """Crossfades are centred on the change; next to black there are only hard cuts, hidden by the black."""
        t = self._timeline(transition_s=0.8, beat_transition_s=1.2)
        shots = {s['id']: s for s in t['shots']}
        self.assertEqual((t['mix_frames'], t['total_frames']), (540, 630))
        self.assertEqual((shots['b1s2']['v0'], shots['b1s2']['fade_in'], shots['b1s1']['v1']), (108, 24, 132))
        # The change at 8.0 s is half a second after the black screen (6.5-7.5), so it moves to its end.
        self.assertEqual((shots['b2s1']['f0'], shots['b2s1']['transition'], shots['b1s2']['v1']), (225, 'cut', 225))
        for sid in ('b2s2', 'b2s3'):
            self.assertEqual((shots[sid]['transition'], shots[sid]['fade_in']), ('cut', 0), 'into and out of a black shot')
        self.assertEqual((shots['outro']['f0'], shots['outro']['fade_in'], shots['outro']['v0']), (540, 36, 522), 'beat length')
        self.board['black_screens'] = []
        t = self._timeline(transition_type='dip_to_black')
        self.assertEqual((t['shots'][2]['transition'], t['shots'][2]['fade_in']), ('dip_to_black', 36))
        self.assertTrue(all(s['transition'] == 'cut' for s in self._timeline(transition_type='cut')['shots']))
        self.assertEqual(self._timeline(outro_seconds=0)['total_frames'], 540)
        for seconds in (0.1, 3):       # never longer than the shots around it; never overlapping
            shots = self._timeline(transition_s=seconds, beat_transition_s=seconds)['shots']
            for a, b in zip(shots, shots[1:]):
                self.assertLessEqual(a['v0'] + a['fade_in'], b['v0'])

    def test_ranges_cover_everything(self) -> None:
        """The pieces follow each other without gaps, also for a part of the video."""
        t = self._timeline()
        for first, end in ((0, t['total_frames']), (100, 301), (59, 60)):
            pieces = r5.split_range(t, first, end)
            self.assertEqual((pieces[0][1], pieces[-1][2]), (first, end))
            for a, b in zip(pieces, pieces[1:]):
                self.assertEqual(a[2], b[1])
        frames = r5.still_frames(t, 6)
        self.assertEqual((len(frames), frames), (6, sorted(frames)))
        self.assertTrue(any(30 <= f < 105 for f in frames), 'one still shows the artifact')
        self.assertFalse(any(195 <= f < 225 for f in frames), 'none is black')

    def test_exact_frames_in_every_ffmpeg(self) -> None:
        """Each piece has exactly its frames, in every ffmpeg on this computer (the GPU may need an older one)."""
        self.board['shots'][3].update(status='ok', media={**self.board['shots'][1]['media'], 'key': 'k:loop'})
        self.board['black_screens'] = []
        look, timeline = self._look(), self._timeline(transition_type='dip_to_black')
        pieces = r5.split_range(timeline, 0, timeline['total_frames'])
        for i, ffmpeg in enumerate(r5._ffmpeg_candidates()):
            with self.subTest(ffmpeg):
                work = Path(base._TMP) / f'exact{i}'
                work.mkdir(exist_ok=True)
                enc = {'codec': 'libx264', 'args': ['-preset', 'ultrafast']}
                r5._render_pieces(timeline, pieces, look, SIZE, lambda n: r5._segment_output(enc, work / f'{n}.mp4', 30), ffmpeg, work,
                                  self.config, lambda *a: None, 'x')
                files = [work / f'{n}.mp4' for n in range(len(pieces))]
                self.assertEqual([r5._count_frames(f) for f in files], [end - first for _, first, end in pieces])
                r5.check_segments(files, pieces, timeline)
                with self.assertRaisesRegex(RuntimeError, 'b1s2 has'):
                    r5.check_segments([files[0], files[0], *files[2:]], pieces, timeline)

    def _many_shots(self, count: int, length: float) -> float:
        """Replace the storyboard's shots by many of a fractional length; returns the length of the sound."""
        model = self.board['shots'][:3]
        self.board['shots'] = [{**model[i % 3], 'id': f'b{i // 4 + 1}s{i % 4 + 1}', 'beat_index': i // 4 + 1, 'shot_index': i % 4 + 1,
                                'start': round(i * length, 3), 'end': round((i + 1) * length, 3)} for i in range(count)]
        self.board.update(artifacts=[], black_screens=[], total_duration_seconds=round(count * length, 3))
        return self.board['total_duration_seconds']

    def test_many_fractional_shots(self) -> None:
        """Rounding does not add up: total frames == round(audio * fps), and every change is at its own time."""
        for count, length in ((37, 15.1689), (100, 7.0167), (250, 2.349), (60, 1.0499)):
            for kind in r5.TRANSITIONS:
                for outro in (0, 2.51):
                    with self.subTest(count=count, length=length, kind=kind, outro=outro):
                        audio = self._many_shots(count, length) + outro
                        t = self._timeline(transition_type=kind, outro_seconds=outro)
                        self.assertEqual(t['total_frames'], int(audio * 30 + 0.5))
                        self.assertEqual(sum(end - first for _, first, end in r5.split_range(t, 0, t['total_frames'])), t['total_frames'])
                        for made, shot in zip(t['shots'], self.board['shots']):
                            self.assertLessEqual(abs(made['f0'] - shot['start'] * 30), 0.5001)

    def test_many_shots_rendered(self) -> None:
        """The same with real files: 24 fractional shots, photos and videos with crossfades, in every ffmpeg."""
        audio = self._many_shots(24, 0.749) + 1.01
        look, timeline = self._look(), self._timeline(transition_s=0.3, beat_transition_s=0.4, outro_seconds=1.01)
        self.assertTrue(any(s['fade_in'] for s in timeline['shots']))
        pieces, enc = r5.split_range(timeline, 0, timeline['total_frames']), {'codec': 'libx264', 'args': ['-preset', 'ultrafast']}
        for i, ffmpeg in enumerate(r5._ffmpeg_candidates()):
            with self.subTest(ffmpeg):
                work = Path(base._TMP) / f'many{i}'
                work.mkdir(exist_ok=True)
                files = [work / f'{n}.mp4' for n in range(len(pieces))]
                r5._render_pieces(timeline, pieces, look, SIZE, lambda n: r5._segment_output(enc, files[n], 30), ffmpeg, work, self.config,
                                  lambda *a: None, 'x')
                r5.check_segments(files, pieces, timeline)
                self.assertEqual(sum(map(r5._count_frames, files)), int(audio * 30 + 0.5))

    # ── Look ──

    def test_channel_lock(self) -> None:
        """A locked setting needs a choice; 'video' keeps the channel file, 'channel' changes one value in it."""
        file = CHANNELS / 'horror' / 'config.json'
        before = file.read_bytes()
        status, data = self._post('identity', {'key': 'vignette', 'value': 0.8})
        self.assertEqual((status, data['locked']), (423, True))
        self.assertNotIn('vignette', self._look()['overrides'])

        status, data = self._post('identity', {'key': 'vignette', 'value': 0.8, 'scope': 'video'})
        self.assertEqual((status, data['look']['identity']['vignette'], data['look']['overrides']), (200, 0.8, {'vignette': 0.8}))
        self.assertEqual(file.read_bytes(), before)
        self.assertEqual(self._post('identity', {'key': 'vignette', 'value': 0.7})[0], 200, 'already unlocked for this video')

        for key, value in (('vignette', 0.6), ('transition_type', 'dip_to_black'), ('letterbox', True), ('outro_seconds', 20)):
            status, data = self._post('identity', {'key': key, 'value': value, 'scope': 'channel'})
            self.assertEqual((status, key in data['look']['overrides']), (200, False))
            self.assertEqual(json.loads(file.read_text(encoding='utf-8'))['render']['identity'][key], value)
        old, new = before.splitlines(), file.read_bytes().splitlines()
        self.assertEqual(len(old), len(new))
        self.assertEqual(sum(a != b for a, b in zip(old, new)), 4, 'nothing else in the file changed')
        self.assertEqual(self._look()['identity']['vignette'], self.config['render']['identity']['vignette'])

        self._post('identity', {'key': 'grain', 'value': 3, 'scope': 'video'})
        self.assertEqual(self._post('identity', {'key': 'grain', 'scope': 'reset'})[1]['look']['overrides'], {})
        for key, value in (('vignette', 9), ('vignette', 'x'), ('transition_type', 'star_wipe'), ('letterbox', 1), ('nope', 1)):
            self.assertEqual(self._post('identity', {'key': key, 'value': value, 'scope': 'channel'})[0], 400)

    def test_look_and_shot_settings(self) -> None:
        """Preset, sliders and shot settings are saved, checked and used."""
        self.assertEqual(self._look()['preset'], 'vhs', 'suggested by the visual plan')
        self.board['preset_suggestion'] = None
        self.assertEqual(self._look()['preset'], self.config['render']['default_preset'], 'default')
        self.assertEqual(self._post('look', {'preset': 'sodium', 'tweaks': {'contrast': 10}})[0], 200)
        self.assertEqual((self._look()['preset'], self._look()['tweaks']['contrast']), ('sodium', 10))
        for bad in ({'preset': 'x'}, {'tweaks': {'contrast': 99}}, {'tweaks': {'nope': 1}}, {'tweaks': {'contrast': float('nan')}}):
            self.assertEqual(self._post('look', bad)[0], 400)

        own = {'brightness': 50, 'motion': 'pan_right', 'speed': 2, 'transition': 'dip_to_black', 'transition_s': 0.5}
        status, data = self._post('shot/b1s2', own)
        self.assertEqual((status, data['look']['shots']), (200, {'b1s2': own}))
        shot = self._timeline()['shots'][1]
        self.assertEqual((shot['motion'], shot['speed'], shot['transition'], shot['fade_in']), ('pan_right', 2, 'dip_to_black', 15))
        plain = r5._prepare_shot({**shot, 'brightness': 0}, SIZE, self.media, self.config)['gain']
        self.assertAlmostEqual(r5._prepare_shot(shot, SIZE, self.media, self.config)['gain'], 2 * plain)
        look = self._look()
        self.assertAlmostEqual(r5._travel(shot, look, self.config, 30) / r5._travel({**shot, 'speed': 1}, look, self.config, 30), 2)
        for sid, bad in (('b9s9', {}), ('b1s2', {'motion': 'spin'}), ('b1s2', {'speed': 99}), ('b1s2', {'transition': 'x'})):
            self.assertEqual(self._post(f'shot/{sid}', bad)[0], 400)
        self.board['version'] = 2
        self.assertEqual(self._look()['shots'], {}, 'a new plan starts without shot settings')
        self.board['version'] = 1
        self.assertEqual(self._post('shot/b1s2', {'brightness': 0, 'speed': 1})[1]['look']['shots'], {})

    # ── Encoders ──

    def test_encoder_fallback(self) -> None:
        """NVENC is tried in every ffmpeg; without it the CPU is used and the note says so."""
        with mock.patch.object(r5, '_ffmpeg_candidates', return_value=['new', 'old']):
            with mock.patch.object(r5, '_encoder_problem', side_effect=lambda f, c: 'driver too old' if f == 'new' and 'nvenc' in c else None):
                enc = r5.pick_encoder('fast', self.config)
                self.assertEqual((enc['codec'], enc['ffmpeg'], enc['note']), ('h264_nvenc', 'old', None))
            with mock.patch.object(r5, '_encoder_problem', side_effect=lambda f, c: 'driver too old' if 'nvenc' in c else None):
                enc = r5.pick_encoder('fast', self.config)
                self.assertEqual((enc['name'], enc['codec'], enc['ffmpeg']), ('best', 'libx264', 'new'))
                self.assertIn('driver too old', enc['note'])
                self.assertEqual(enc['args'][-4:], ['-maxrate', '8M', '-bufsize', '16M'])
                self.assertIn('Best (CPU) was used', enc['note'])
            with mock.patch.object(r5, '_encoder_problem', return_value='broken'), self.assertRaises(RuntimeError):
                r5.pick_encoder('fast', self.config)
        self.assertIsNotNone(r5._encoder_problem(r5._ffmpeg_bin(), 'no_such_encoder'))

    # ── Rendering ──

    def test_final_render(self) -> None:
        """The video has the length of mix + outro, black where it must be, and nothing temporary stays."""
        seen = []
        res = r5.run_render(self.job, 'best', self.config, lambda *a: seen.append(a))
        self.assertTrue(res['success'], res)
        self.assertEqual(get_job(self.job)['status'], 'render_review')
        data, file = res['render'], res['output_path']
        self.assertEqual(Path(file).name, f'{self.job}.mp4')
        self.assertEqual((data['duration']['frames'], data['duration']['expected_s']), (630, 21))
        self.assertLess(data['duration']['drift_s'], 0.1)
        self.assertEqual(data['settings']['preset'], 'vhs')
        self.assertEqual(json.loads(Path(self.config['render']['output_dir'], f'{self.job}_render.json').read_text('utf-8')), data)
        self.assertIn(('Rendering', 630, 630), seen)
        self.assertEqual(self._leftovers(), [])

        def level(frame: int) -> float:
            return _frame(file, (frame + 0.5) / 30 - 1 / 30).mean() if frame else 0
        black, off = 17, 5
        for first, end in ((195, 225), (360, 420)):         # black screen, black shot: hard edges
            self.assertGreater(level(first - 1), black + off)
            self.assertLess(level(first + 1), black + 1)
            self.assertLess(level(end - 1), black + 1)
            self.assertGreater(level(end + 1), black + off)
        paper = [_frame(file, s).reshape(180, 320)[85:95, 155:165].mean() for s in (0.5, 2.2)]
        self.assertGreater(paper[1], paper[0] + 40, 'the artifact is on screen')
        self.assertLess(_frame(file, 20).mean(), _frame(file, 16).mean(), 'dark outro')
        sound = subprocess.run([r5._ffmpeg_bin(), '-v', 'error', '-i', file, '-ac', '1', '-ar', '8000', '-f', 's16le', '-'], capture_output=True).stdout
        sound = np.abs(np.frombuffer(sound, np.int16).astype(int))
        self.assertGreater(sound[17 * 8000:int(17.9 * 8000)].max(), 4000)
        self.assertLess(sound[int(18.2 * 8000):].max(), 100, 'no track: silent outro')

        self.assertEqual(self._post('approve')[0], 200)
        self.assertEqual((get_job(self.job)['status'], get_job(self.job)['final_video_path']), ('render_approved', file))

    def test_outro_continues_ambient(self) -> None:
        """With a track, the ambient carries on through the end of the mix and fades out over the outro."""
        rate, seconds = 48000, 18
        tone = 0.1 * np.sin(np.arange(40 * rate) * 2 * np.pi * 220 / rate)
        track = Path(base._TMP) / 'tone.wav'
        sf.write(track, np.column_stack([tone, tone]), rate)
        gain = 10 ** (-20 / 20)
        fade = np.clip((seconds * rate - np.arange(seconds * rate)) / (6 * rate), 0, 1)
        paths = mix_engine.mix_paths(self.job, self.config)
        sf.write(paths['wav'], np.column_stack([tone[:seconds * rate] * gain * fade] * 2), rate, subtype='PCM_24')
        mix = json.loads(paths['json'].read_text('utf-8')) | {'track': {'slug': 't'}}
        paths['json'].write_text(json.dumps(mix), encoding='utf-8')
        with mock.patch.object(r5.ambient_engine, 'load_clip', return_value={'slug': 't', 'duration_seconds': 40}), \
                mock.patch.object(r5.ambient_engine, 'clip_paths', return_value={'wav': track}):
            out = r5.build_audio(self.job, 21, Path(base._TMP), self.config)
        data, _ = sf.read(out)
        self.assertEqual(len(data), 21 * rate)
        peak = [np.abs(data[int(s * rate):int((s + 0.2) * rate)]).max() for s in (5, 13, 16, 17.8, 19.4, 20.7)]
        for p in peak[:4]:
            self.assertAlmostEqual(p, 0.01, delta=0.0006, msg='steady until the end of the mix')
        self.assertAlmostEqual(peak[4], 0.005, delta=0.0008)
        self.assertLess(peak[5], 0.0015)

    def test_duration_drift_fails(self) -> None:
        """A video that does not match the mix is refused; the old video and the status stay."""
        old = r5.video_paths(self.job, self.config)['mp4']
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_bytes(b'old video')
        join = r5._join_segments
        with mock.patch.object(r5, '_join_segments', side_effect=lambda files, *a: join(files[:-1], *a)):
            res = r5.run_render(self.job, 'best', self.config)
        self.assertFalse(res['success'])
        self.assertIn('does not match the mix', res['error'])
        job = get_job(self.job)
        self.assertEqual((job['status'], job['error_module']), ('visuals_approved', 'render_engine'))
        self.assertEqual(old.read_bytes(), b'old video')
        self.assertEqual(self._leftovers(), [])

    def test_failures_and_cleanup(self) -> None:
        """A missing picture or a failing ffmpeg ends in visuals_approved; leftovers of a crash are removed."""
        crashed = Path(self.config['render']['output_dir']) / f'{self.job}_tmp_old'
        crashed.mkdir(parents=True, exist_ok=True)
        (crashed / 'seg_000.mp4').write_bytes(b'x')
        self.config['render']['encoders']['best']['args'] = ['-crf', 'nonsense']
        res = r5.run_render(self.job, 'best', self.config)
        self.assertFalse(res['success'])
        self.assertIn('ffmpeg failed', res['error'])
        self.assertEqual((get_job(self.job)['status'], self._leftovers()), ('visuals_approved', []))
        self.board['shots'][0]['media']['file'] = 'gone.jpg'
        self._save_board(self.board)
        res = r5.run_render(self.job, 'best', self.config)
        self.assertIn('b1s1 is missing', res['error'])
        self.board['approved'] = None
        self._save_board(self.board)
        self.assertIn('Approve the storyboard', r5.run_render(self.job, 'best', self.config)['error'])

    # ── Dashboard ──

    def test_dashboard_flow(self) -> None:
        """Previews, final render, review, back to the look panel with the settings kept."""
        page = self.client.get(f'/jobs/{self.job}').data.decode()
        for text in ('Channel look', 'Render 6 stills', 'suggested by the visual plan', 'Best (CPU)'):
            self.assertIn(text, page)
        self.assertEqual(self._post('stills')[0], 202)
        self.assertEqual(self._wait()['status'], 'done')
        self.assertEqual(self.client.get(f'/api/render/{self.job}/still/6.jpg').status_code, 200)
        self.assertEqual(self.client.get(f'/api/render/{self.job}/still/7.jpg').status_code, 404)
        self.assertEqual(get_job(self.job)['status'], 'visuals_approved', 'previews do not change the status')
        self.assertFalse(self._post('look', {'tweaks': {'flicker': 20}})[1]['stills']['old'])
        self.assertTrue(self._post('look', {'preset': 'sodium'})[1]['stills']['old'])

        with mock.patch.object(r5, '_encoder_problem', side_effect=lambda f, c: 'no GPU' if 'nvenc' in c else None):
            self.assertEqual(self._post('clip', {'start_s': 'x'})[0], 400)
            self.assertEqual(self._post('clip', {'start_s': 3})[0], 202)
            self.assertEqual(self._wait()['status'], 'done')
            clip = self._post('look', {})[1]['clip']
            self.assertEqual((clip['start_s'], clip['encoder']), (3, 'Best (CPU)'))
            self.assertIn('no GPU', clip['note'])
            self.assertAlmostEqual(clip['seconds'], 5, delta=0.1)
            self.assertEqual(self.client.get(clip['url']).status_code, 200)

            self.assertEqual(self._post('start', {'encoder': 'nope'})[0], 400)
            self.assertEqual(self._post('start', {'encoder': 'fast'})[0], 202)
            self.assertEqual(self._post('look', {'preset': 'vhs'})[0], 409)
            self.assertEqual(self._wait()['status'], 'done')
        page = self.client.get(f'/jobs/{self.job}').data.decode()
        for text in ('Approve video', 'no GPU', 'Back to look panel', '0:21 (21.0'):
            self.assertIn(text, page)
        self.assertEqual(self.client.get(f'/api/render/{self.job}/video.mp4', headers={'Range': 'bytes=0-99'}).status_code, 206)
        self.assertEqual(self._post('stills')[0], 400)
        self.assertEqual(self._post('back')[0], 200)
        self.assertEqual((get_job(self.job)['status'], self._look()['preset']), ('visuals_approved', 'sodium'))
        self.assertIn(b'The last render', self.client.get(f'/jobs/{self.job}').data)

    def test_status_wiring(self) -> None:
        """While rendering nothing else may change; later the earlier stages can be opened again."""
        update_job_status(self.job, 'rendering')
        self.assertEqual(self.client.get(f'/api/render/{self.job}/status').get_json()['status'], 'interrupted')
        self.assertIn(b'was interrupted', self.client.get(f'/jobs/{self.job}').data)
        for path in ('visuals/{}/open', 'mix/{}/reopen', 'visuals/{}/shot/b1s1'):
            res = self.client.post('/api/' + path.format(self.job), json={})
            self.assertIn(res.status_code, (404, 409), path)
        self.assertEqual(self._post('back')[0], 200)
        for status in ('render_review', 'render_approved'):
            update_job_status(self.job, status)
            self.assertEqual(self.client.get(f'/jobs/{self.job}').status_code, 200)
            self.assertEqual(self.client.post(f'/api/visuals/{self.job}/start', json={}).status_code, 400)
            self.assertFalse(r5.approve_render(self.job, self.config)['success'], 'no video')
            self.assertEqual(self.client.post(f'/api/visuals/{self.job}/open', json={}).status_code, 200)
            self.assertEqual(get_job(self.job)['status'], 'storyboard_review')
            self.assertIn(status, mix_engine.REOPENABLE)
        self.assertEqual(self._post('stills')[0], 400)

    def test_no_captions_for_horror(self) -> None:
        """The Shorts pipeline, which burns in captions, is never started for a horror job."""
        import app as app_module
        with mock.patch.object(app_module.threading, 'Thread') as thread:
            self.client.post(f'/jobs/{self.job}/retry')
        thread.assert_not_called()
        self.assertEqual(get_job(self.job)['status'], 'visuals_approved')

    def test_preset_suggestion(self) -> None:
        """The plan may name one of the presets; anything else is ignored."""
        schema = vp.build_schema(json.loads(Path(self.config['visuals']['schema_file']).read_text('utf-8')), 4, self.config)
        self.assertEqual(schema['properties']['preset_suggestion']['enum'], list(self.config['render']['presets']))
        beats = [{'index': 1, 'label': '', 'start': 0, 'end': 40, 'duration': 40}]
        raw = {**sb._raw_plan(1), 'artifacts': [], 'black_screens': []}
        for given, kept in (('sodium', 'sodium'), ('neon', None), (None, None)):
            self.assertEqual(vp.normalise_plan({**raw, 'preset_suggestion': given}, beats, self.config)['preset_suggestion'], kept)


if __name__ == '__main__':
    unittest.main()
