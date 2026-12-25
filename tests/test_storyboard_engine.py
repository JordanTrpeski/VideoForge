"""
test_storyboard_engine.py
=========================
Offline tests for stage 4: visual_plan_engine, stock_engine, artifact_engine, storyboard_engine and
visuals_dashboard. Claude and Pexels are replaced by fakes; nothing goes to the network. Database,
logs and output live in the temp folder set up by test_idea_engine.

Input:  none
Output: unittest results
Logs:   a temp folder (VIDEOFORGE_LOG_DIR) — never the real logs/

Run:
    venv312\\Scripts\\python.exe -m unittest tests.test_storyboard_engine -v
"""

# 1. Standard library
import io
import json
import os
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

# 2. Third-party libraries
import numpy as np
import requests
import soundfile as sf
from PIL import Image

# 3. Local modules (test_idea_engine sets up the isolated environment on import)
import tests.test_idea_engine as base
import mix_dashboard
import visuals_dashboard
import voice_dashboard
from database import get_connection, get_job, init_db, update_job_status
from modules import artifact_engine as ae, idea_engine, mix_engine, narration_engine as ne
from modules import stock_engine, storyboard_engine as se, visual_plan_engine as vp
from utils import claude_headless


def _config(slug: str = 'horror') -> dict:
    """Test config with the storyboard files in the temp folder too."""
    config = base._test_config(slug)
    out = Path(base._TMP) / 'visuals'
    config['visuals']['output_dir'] = out.as_posix()
    config['visuals']['stock'].update(cache_dir=(out / '_cache').as_posix(), backoff_seconds=0)
    return config


for module in (base.ideas_dashboard, se, mix_engine, ne, mix_dashboard, visuals_dashboard, voice_dashboard):
    module.load_channel_config = _config

JPEG = io.BytesIO()
Image.new('RGB', (64, 36), (40, 60, 80)).save(JPEG, 'JPEG')
RECORD = {'window_title': 'Payroll', 'heading': 'Record', 'status': '',
          'rows': [{'label': 'Name', 'value': 'DALE'}, {'label': 'Years', 'value': '11'}]}


class FakePexels:
    """Stands in for requests.get. Queries with 'nothing' find nothing, 'small' finds only small photos."""

    def __init__(self) -> None:
        self.searches: list[tuple] = []
        self.down = False
        self.status = 200

    def __call__(self, url: str, **kwargs) -> requests.Response:
        res = requests.Response()
        res.status_code = 200
        if 'api.pexels.com' not in url:
            if self.down:
                raise requests.ConnectionError('offline')
            res.raw = io.BytesIO(JPEG.getvalue())
            return res
        p = kwargs['params']
        media = 'video' if '/videos/' in url else 'photo'
        self.searches.append((media, p['query'], p['page']))
        res.status_code = self.status
        res.headers['X-Ratelimit-Remaining'] = str(1000 - len(self.searches))
        n = 0 if 'nothing' in p['query'] or p['page'] > 2 else p['per_page']
        first = (abs(hash(p['query'])) % 10_000) * 1000 + p['page'] * 100
        if 'same' in p['query']:
            first = p['page'] * 100
        width = 1200 if 'small' in p['query'] else 4000
        if media == 'photo':
            data = {'photos': [{'id': first + i, 'width': width, 'height': width * 9 // 16, 'alt': 'x', 'url': 'https://p/x',
                                'photographer': 'Ann', 'photographer_url': 'https://p/ann',
                                'src': {'medium': 'https://img/m.jpg', 'original': f'https://img/{first + i}.jpeg'}}
                               for i in range(n)]}
        else:
            data = {'videos': [{'id': first + i, 'duration': 5 + i, 'url': 'https://p/video/a-dark-road-1/', 'image': 'https://img/v.jpg',
                                'user': {'name': 'Bo', 'url': 'https://p/bo'}, 'video_files': [
                                    {'file_type': 'video/mp4', 'width': w, 'height': t, 'link': f'https://vid/{w}.mp4'}
                                    for w, t in ((3840, 2160), (640, 360), (1920, 1080))]} for i in range(n)]}
        res._content = json.dumps(data).encode()
        return res


def _raw_plan(n_beats: int, shots: int = 3, query: str = 'empty road night') -> dict:
    """An answer as Claude would give it (its durations do not add up on purpose)."""
    return {'beats': [{'index': i, 'shots': [
        {'duration_s': 7 + 3 * k, 'query': f'{query} {i} {k}', 'backup_queries': [f'backup {i} {k}', 'dark room'],
         'media_pref': ('any', 'photo', 'video')[k % 3], 'motion': 'zoom_in'} for k in range(shots)]}
        for i in range(1, n_beats + 1)],
        'artifacts': [{'template': 'record', 'beat_index': i, 'offset_s': 2, 'duration_s': 6, 'fields': RECORD} for i in (1, 2, 3)],
        'black_screens': [{'beat_index': 3, 'offset_s': 15, 'duration_s': 2}]}


class StoryboardTests(unittest.TestCase):
    """Timing, search, usage, artifacts, versions, status flow and the dashboard."""

    _next = 700

    @classmethod
    def setUpClass(cls) -> None:
        """Schema and Flask client."""
        init_db()
        idea_engine.ensure_premises_table()
        import app as app_module
        cls.client = app_module.app.test_client()

    def setUp(self) -> None:
        """A horror job with an approved mix of four beats, a fake Claude and a fake Pexels."""
        self.config = _config()
        self.assertTrue(Path(self.config['voice']['output_dir']).is_relative_to(Path(base._TMP)))
        self.pexels, self.raw = FakePexels(), _raw_plan(4)
        self.claude = mock.Mock(side_effect=lambda **k: {
            'success': True, 'data': self.raw, 'model': 'sonnet', 'effort': 'medium', 'total_cost_usd': 0.1,
            'duration_seconds': 1, 'session_id': 's'})
        for patch in (mock.patch.object(stock_engine.requests, 'get', self.pexels), mock.patch.object(vp, 'run_prompt', self.claude),
                      mock.patch.dict(os.environ, {'PEXELS_API_KEY': 'test-key'})):
            patch.start()
            self.addCleanup(patch.stop)
        conn = get_connection()
        stock_engine.ensure_media_usage_table()
        conn.execute('DELETE FROM media_usage')
        conn.commit()
        conn.close()
        self.job = self._new_job()

    def _new_job(self) -> str:
        """Create a job with all the files stage 4 reads."""
        StoryboardTests._next += 1
        job = f'sb{self._next}'
        conn = get_connection()
        conn.execute("INSERT INTO jobs (id, topic, status, mode, channel_id) VALUES (?, 'Storyboard test', 'mix_approved', "
                     "'horror', 'horror')", (job,))
        conn.commit()
        conn.close()
        scripts = Path(self.config['write']['output_dir'])
        scripts.mkdir(parents=True, exist_ok=True)
        texts = ['He was here. The lamp hummed.\n\nI counted twice.'] * 4
        (scripts / f'{job}_script.json').write_text(json.dumps({'title': 'T', 'version': 1, 'checks': {}, 'beats': [
            {'index': i, 'label': f'Beat {i}', 'word_budget': 9, 'text': t} for i, t in enumerate(texts, 1)]}), encoding='utf-8')
        (scripts / f'{job}_blueprint.json').write_text(json.dumps({'version': 1, 'approved': {'title': 'T'}, 'blueprint': {
            'narrator': {'name': 'Reg'}, 'beats': []}}), encoding='utf-8')
        starts, lengths = [0, 41.2, 72.75, 110.1], [40, 30.35, 36.15, 47.9]
        audio = ne.audio_paths(job, self.config['voice']['output_dir'])
        audio['wav'].parent.mkdir(parents=True, exist_ok=True)
        sf.write(audio['wav'], np.zeros(800), 8000)
        audio['mp3'].write_bytes(b'stand-in')
        (audio['wav'].parent / f'{job}_voice.json').write_text(json.dumps({
            'version': 1, 'total_duration_seconds': 158, 'loudness': {'output_lufs': -16, 'target_lufs': -16}, 'warnings': [],
            'settings': {'provider': 'kokoro', 'voice': 'am_michael', 'speed': 1.0, 'pause_paragraph_seconds': 0.5,
                         'pause_beat_seconds': 1.2}, 'beats': [
                {'index': i + 1, 'label': f'Beat {i + 1}', 'file': 'x.wav', 'speed': 1.0, 'paragraphs': 2, 'start_seconds': s, 'duration_seconds': d,
                 'text_hash': ne.text_hash(texts[i])} for i, (s, d) in enumerate(zip(starts, lengths))]}), encoding='utf-8')
        self._write_mix(job, 2.0, '2026-01-01T00:00:00')
        return job

    def _write_mix(self, job: str, lead: float, created: str) -> None:
        """Write a finished mix with a lead-in and a 5 s tail."""
        paths = mix_engine.mix_paths(job, self.config)
        narration = ne.audio_paths(job, self.config['voice']['output_dir'])['wav']
        for key in ('wav', 'mp3'):
            paths[key].write_bytes(b'stand-in')
        paths['json'].write_text(json.dumps({
            'created_at': created, 'narration_start_seconds': lead, 'total_duration_seconds': lead + 158 + 5, 'track': None,
            'settings': {'ambient_volume_db': -20, 'duck_db': 6}, 'files': {'mix_wav': 'x'},
            'loudness': {'output_lufs': -14, 'target_lufs': -14, 'output_true_peak_db': -2},
            'narration_stamp': narration.stat().st_mtime_ns}), encoding='utf-8')

    def _run(self, job: str = '', **kwargs) -> dict:
        """Build a storyboard and return the saved file."""
        job = job or self.job
        res = se.run_storyboard(job, config=self.config, **kwargs)
        self.assertTrue(res['success'], res)
        return se.load_storyboard(job, self.config)

    def _post(self, path: str, body: dict = None) -> tuple:
        """POST to the visuals API; returns (status, json)."""
        res = self.client.post(f'/api/visuals/{self.job}/{path}', json=body or {})
        return res.status_code, res.get_json()

    def _assert_covers(self, board: dict, total: float) -> None:
        """The shots follow each other without gaps or overlaps from 0 to the end of the mix."""
        shots = board['shots']
        self.assertEqual(shots[0]['start'], 0)
        self.assertEqual(shots[-1]['end'], total)
        for a, b in zip(shots, shots[1:]):
            self.assertEqual(a['end'], b['start'])
        for beat in board['beats']:
            mine = [s for s in shots if s['beat_index'] == beat['index']]
            self.assertEqual((mine[0]['start'], mine[-1]['end']), (beat['start'], beat['end']))
            self.assertTrue(all(s['duration_s'] >= self.config['visuals']['min_shot_seconds'] for s in mine))

    def test_shots_cover_the_mix(self) -> None:
        """Whatever durations Claude gives, the shots fill the mix; the beats include lead-in and tail."""
        for durations in ([1, 1], [500, 0.1, 0.1, 0.1], [None], [9, 9, 9]):
            with self.subTest(durations):
                for b in self.raw['beats']:
                    b['shots'] = [{**b['shots'][0], 'duration_s': d} for d in durations]
                self._assert_covers(vp.normalise_plan(self.raw, vp.beat_times(*self._timing()), self.config), 165)
        beats = vp.beat_times(*self._timing())
        self.assertEqual([b['start'] for b in beats], [0, 43.2, 74.75, 112.1])
        self.assertEqual(beats[0]['speech_offset'], 2)
        sentences = vp.sentence_times('One two. Three four.\n\nFive six.', {'speech_offset': 2, 'speech_seconds': 6.5}, 0.5)
        self.assertEqual(sentences, [(2.0, 'One two.'), (4.0, 'Three four.'), (6.5, 'Five six.')])
        self.raw['beats'].pop()
        with self.assertRaises(ValueError):
            vp.normalise_plan(self.raw, beats, self.config)

    def _timing(self) -> tuple:
        """(voice, mix) of the job."""
        return (ne.load_voice_data(self.job, self.config['voice']['output_dir']), mix_engine.load_mix(self.job, self.config))

    def test_overlays_never_clash(self) -> None:
        """Overlapping artifacts are moved or left out; short ones are lengthened; all stay in their beat."""
        self.raw['artifacts'] = [{'template': 'record', 'beat_index': b, 'offset_s': o, 'duration_s': d, 'fields': RECORD}
                                 for b, o, d in ((1, 5, 6), (1, 6, 6), (2, 29, 2), (3, 0, 20), (3, 5, 20), (9, 0, 5))]
        self.raw['black_screens'] = [{'beat_index': 1, 'offset_s': 7, 'duration_s': 9}]
        plan = vp.normalise_plan(self.raw, vp.beat_times(*self._timing()), self.config)
        self.assertEqual([a['beat_index'] for a in plan['artifacts']], [1, 1, 2, 3])
        self.assertEqual(len([w for w in plan['warnings'] if 'left out' in w]), 2)
        self.assertEqual(plan['black_screens'][0]['duration_s'], 4)
        items = plan['artifacts'] + plan['black_screens']
        for n, item in enumerate(items):
            beat = plan['beats'][item['beat_index'] - 1]
            self.assertTrue(beat['start'] <= item['start'] and item['end'] <= beat['end'] + 0.001)
            self.assertIsNone(vp.overlap(item, items[:n] + items[n + 1:]))
        self.assertTrue(all(a['duration_s'] >= 5 for a in plan['artifacts']))

    def test_prompt_and_schema(self) -> None:
        """The prompt carries times and notes; the schema has one branch per template."""
        self._run(owner_notes='more fog')
        sent = self.claude.call_args.kwargs
        for text in ('165.0 seconds long', '[2.0] He was here.', 'more fog', 'BEAT 4', 'Reg'):
            self.assertIn(text, sent['prompt'])
        self.assertEqual((sent['model'], sent['effort']), ('sonnet', 'medium'))
        branches = sent['schema']['properties']['artifacts']['items']['anyOf']
        self.assertEqual([b['properties']['template']['enum'][0] for b in branches], list(ae.TEMPLATES))
        self.assertEqual(sent['schema']['properties']['beats']['minItems'], 4)
        command = subprocess.list2cmdline([claude_headless._cmd_safe_json(sent['schema'])])
        self.assertLess(len(command), 7500, 'must fit on a Windows command line with the other arguments')

    def test_run_saves_everything(self) -> None:
        """A run ends in review with media files, credits and artifacts; the same search is sent once."""
        board = self._run()
        self.assertEqual(get_job(self.job)['status'], 'storyboard_review')
        self._assert_covers(board, 165)
        for s in board['shots']:
            self.assertEqual(s['status'], 'ok')
            self.assertTrue(Path(s['media']['file']).exists())
            self.assertLessEqual(len(s['candidates']), 8)
            self.assertEqual(s['media']['licence'], 'Pexels')
            self.assertTrue(s['media']['photographer'] and s['media']['photographer_url'] and s['media']['page_url'])
        video = next(s for s in board['shots'] if s['media_pref'] == 'video')
        self.assertEqual((video['media']['width'], video['media']['height']), (1920, 1080), 'smallest file that is big enough')
        self.assertGreaterEqual(video['media']['duration_s'], video['duration_s'] - 1, 'long enough beats a better rank')
        self.assertEqual({c['media'] for c in board['shots'][0]['candidates']}, {'photo', 'video'})
        self.assertEqual(sum(len(c['shots']) for c in board['credits']), 12)
        self.assertEqual(len(self.pexels.searches), board['source']['requests_used'])
        before = len(self.pexels.searches)
        self._run()
        self.assertEqual(len(self.pexels.searches), before, 'the second run uses the search cache')

    def test_backup_and_missing(self) -> None:
        """Backups are tried in order; too small pictures do not count; nothing at all means 'missing'."""
        shots = self.raw['beats'][0]['shots']
        for s in shots:
            s['media_pref'] = 'photo'
        shots[0].update(query='nothing here', backup_queries=['small thing', 'good backup'])
        shots[1].update(query='nothing one', backup_queries=['nothing two', 'nothing three'])
        board = self._run()
        self.assertEqual((board['shots'][0]['status'], board['shots'][0]['used_query']), ('ok', 'good backup'))
        lost = board['shots'][1]
        self.assertEqual((lost['status'], lost['chosen'], lost['candidates']), ('missing', None, []))
        self.assertTrue(any('1.2' in w for w in board['warnings']))
        asked = [q for _, q, _ in self.pexels.searches]
        self.assertLess(asked.index('nothing here'), asked.index('small thing'))
        self.assertIn(b'Missing', self.client.get(f'/jobs/{self.job}').data)
        status, data = self._post('shot/b1s2', {'action': 'search', 'phrase': 'my own phrase', 'media': 'photo'})
        self.assertEqual(status, 200)
        key = data['storyboard']['shots'][1]['candidates'][0]['key']
        self.assertEqual(self._post('shot/b1s2', {'action': 'select', 'key': key})[0], 200)
        self.assertEqual(se.load_storyboard(self.job, self.config)['shots'][1]['status'], 'ok')

    def test_usage_and_least_used_first(self) -> None:
        """Approval counts uses; the next job sees them and picks unused media first."""
        for b in self.raw['beats']:
            for s in b['shots']:
                s.update(query='same road', media_pref='photo')
        first = self._run()
        chosen = [s['chosen'] for s in first['shots']]
        self.assertEqual(len(set(chosen)), 8, 'all eight candidates are used before one repeats')
        self.assertEqual(stock_engine.usage(), {}, 'only approval counts as use')
        self.assertTrue(se.approve_storyboard(self.job, self.config)['success'])
        self.assertEqual(get_job(self.job)['status'], 'visuals_approved')
        uses = stock_engine.usage()
        self.assertEqual(sum(u['count'] for u in uses.values()), 12)
        twice = next(k for k, u in uses.items() if u['count'] == 2)

        conn = get_connection()
        conn.execute("INSERT INTO media_usage (media_key, job_id, beat_index, shot_index) VALUES (?, 'zz9', 1, 1)", (twice,))
        conn.commit()
        conn.close()
        second = self._new_job()
        board = self._run(second)
        self.assertEqual(uses[board['shots'][0]['chosen']]['count'], 1, 'the least used one comes first')
        shown = {c['key']: c['used'] for c in se.view(board)['shots'][0]['candidates']}
        self.assertEqual(shown[twice], {'count': 3, 'jobs': [self.job, 'zz9']})
        self.assertEqual(stock_engine.usage(except_job=self.job)[twice]['jobs'], ['zz9'])

        self.assertTrue(se.reopen_storyboard(self.job, self.config)['success'])
        se.edit_shot(self.job, 'b1s1', 'black', {}, self.config)
        self.assertTrue(se.approve_storyboard(self.job, self.config)['success'])
        self.assertEqual(sum(u['count'] for u in stock_engine.usage().values()), 12, 'approved again: replaced, not added')

    def test_artifact_templates(self) -> None:
        """Every template draws a transparent 1920x1080 card with a margin, also with the longest text allowed."""
        def full(spec: dict, share: float):
            if spec['kind'] == 'choice':
                return spec['options'][-1]
            if spec['kind'] == 'rows':
                return [{c['key']: full(c, share) for c in spec['columns']} for _ in range(max(spec['min'], int(spec['max'] * share)))]
            return ('Mildewed whispers WADE home ' * 9)[:max(3, int(spec['max'] * share))].strip()
        for name, spec in ae.TEMPLATES.items():
            for share in (0.1, 1):
                with self.subTest(template=name, share=share):
                    target = Path(base._TMP) / 'art' / f'{name}.png'
                    fields = {f['key']: full(f, share) for f in spec['fields']}
                    res = ae.render_artifact(name, fields, target, self.config)
                    self.assertTrue(res['success'], res)
                    with Image.open(target) as im:
                        self.assertEqual((im.mode, im.size), ('RGBA', (1920, 1080)))
                        alpha = np.asarray(im.getchannel('A'))
                    self.assertEqual(alpha[540, 960], 255)
                    solid = np.argwhere(alpha > 200)
                    self.assertGreater(solid[:, 0].min(), 40)
                    self.assertLess(solid[:, 0].max(), 1040)
                    self.assertEqual(alpha[5, 5], 0)
        with self.assertRaises(ValueError):
            ae.clean_fields('record', {**RECORD, 'heading': 'x' * 99})
        self.assertLessEqual(len(ae.clean_fields('record', {**RECORD, 'heading': 'word ' * 30}, trim=True)['heading']), 40)
        for name in ae.FONT_FILES.values():
            folder = (Path(self.config['visuals']['artifacts']['fonts_dir']) / name).parent
            self.assertTrue(list(folder.glob('OFL.txt')) + list(folder.glob('LICENSE.txt')), f'{folder} has no licence')

    def test_regenerate_keeps_versions(self) -> None:
        """A new plan becomes the storyboard, the old one a version with its own artifact files."""
        first = self._run()
        self.raw = _raw_plan(4, shots=2, query='other place')
        second = self._run(owner_notes='fewer shots')
        self.assertEqual((second['version'], len(second['shots']), second['owner_notes']), (2, 8, 'fewer shots'))
        self.assertEqual([p.name for p in se.list_versions(self.job, self.config)], ['storyboard_v1.json'])
        kept = json.loads(se.list_versions(self.job, self.config)[0].read_text(encoding='utf-8'))
        self.assertEqual(kept['shots'], first['shots'])
        self.assertTrue(all(Path(a['file']).exists() for a in kept['artifacts'] + second['artifacts']))
        self.assertFalse({a['file'] for a in kept['artifacts']} & {a['file'] for a in second['artifacts']})

    def test_failures_restore_status(self) -> None:
        """Claude or Pexels failing keeps the old storyboard; the plan of a failed fetch can be used again."""
        self.claude.side_effect = lambda **k: {'success': False, 'error_type': 'usage_limit', 'error': 'limit'}
        self.assertFalse(se.run_storyboard(self.job, config=self.config)['success'])
        job = get_job(self.job)
        self.assertEqual((job['status'], job['error_module'], job['error_message']), ('mix_approved', 'storyboard_engine', 'limit'))
        self.claude.side_effect = lambda **k: {'success': True, 'data': self.raw, 'model': 'sonnet'}
        for b in self.raw['beats']:
            for s in b['shots']:
                s['query'] += ' uncached'
        self.pexels.status = 429
        res = se.run_storyboard(self.job, config=self.config)
        self.assertEqual((res['success'], res['error_type']), (False, 'stock'))
        self.assertIn('limit', res['error'])
        self.assertEqual(get_job(self.job)['status'], 'mix_approved')
        self.assertIn(b'Fetch pictures again', self.client.get(f'/jobs/{self.job}').data)
        self.pexels.status, calls = 200, self.claude.call_count
        self._run(reuse_plan=True)
        self.assertEqual(self.claude.call_count, calls, 'the saved plan was used')
        self.raw = _raw_plan(4, query='brand new')
        self.pexels.down = True
        self.assertFalse(se.run_storyboard(self.job, config=self.config)['success'])
        self.assertEqual(get_job(self.job)['status'], 'storyboard_review')
        self.assertEqual(se.load_storyboard(self.job, self.config)['version'], 1)

    def test_new_mix_keeps_storyboard(self) -> None:
        """After a new mix the storyboard is fitted to the new times; a new narration needs a new plan."""
        old = self._run()
        self.assertTrue(mix_engine.reopen_mix(self.job)['success'])
        self.assertEqual(get_job(self.job)['status'], 'voice_approved')
        self._write_mix(self.job, 6.0, '2026-02-02T00:00:00')
        update_job_status(self.job, 'mix_approved')
        self.assertIn(b'Keep storyboard v1', self.client.get(f'/jobs/{self.job}').data)
        self.assertEqual(self._post('open')[0], 200)
        board = se.load_storyboard(self.job, self.config)
        self._assert_covers(board, 169)
        self.assertEqual([s['chosen'] for s in board['shots']], [s['chosen'] for s in old['shots']])
        for a, b in zip(old['artifacts'], board['artifacts']):
            self.assertAlmostEqual(b['start'] - a['start'], 4, places=2, msg='artifacts stay on the same words')
        self._write_mix(self.job, 2.0, '2026-03-03T00:00:00')
        voice = Path(self.config['voice']['output_dir']) / f'{self.job}_voice.json'
        voice.write_text(voice.read_text(encoding='utf-8').replace(ne.text_hash('He was here. The lamp hummed.\n\nI counted twice.'), 'new'), encoding='utf-8')
        update_job_status(self.job, 'mix_approved')
        self.assertEqual(self._post('open')[0], 400)

    def test_dashboard_flow(self) -> None:
        """Build in the background, edit shots, artifacts and black screens, approve, reopen."""
        self.assertIn(b'Build storyboard', self.client.get(f'/jobs/{self.job}').data)
        self.assertEqual(self._post('start')[0], 202)
        deadline = time.time() + 30
        while visuals_dashboard.get_visuals_state(self.job)['status'] == 'running' and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.client.get(f'/api/visuals/{self.job}/status').get_json()['status'], 'done')
        page = self.client.get(f'/jobs/{self.job}').data
        for text in (b'Approve storyboard', b'Regenerate plan', b'Audio mix'):
            self.assertIn(text, page)
        self.assertNotIn(b'test-key', page)
        self.assertNotIn(b'full_url', page)

        shot = se.load_storyboard(self.job, self.config)['shots'][0]
        self.assertEqual(self._post('shot/b1s1', {'action': 'more'})[0], 200)
        grown = se.load_storyboard(self.job, self.config)['shots'][0]['candidates']
        self.assertEqual((len(grown), len({c['key'] for c in grown})), (16, 16))
        self.assertEqual(self._post('shot/b1s1', {'action': 'motion', 'motion': 'pan_left'})[0], 200)
        self.assertEqual(self._post('shot/b1s1', {'action': 'motion', 'motion': 'spin'})[0], 400)
        self.assertEqual(self._post('shot/b1s1', {'action': 'select', 'key': 'pexels:photo:1'})[0], 400)
        self.assertEqual(self._post('shot/b1s1', {'action': 'black'})[0], 200)
        self.assertEqual(self._post('shot/b1s1', {'action': 'select', 'key': grown[9]['key']})[0], 200)
        now = se.load_storyboard(self.job, self.config)['shots'][0]
        self.assertEqual((now['chosen'], now['motion'], now['start'], now['end']),
                         (grown[9]['key'], 'pan_left', shot['start'], shot['end']))
        preview = f'/api/visuals/{self.job}/preview?key='
        self.assertEqual(self.client.get(preview + grown[0]['key']).status_code, 200)
        self.assertEqual(self.client.get(preview + 'pexels:photo:1').status_code, 404)

        png = f'/api/visuals/{self.job}/artifact/a1.png'
        before = self.client.get(png).data
        edit = {'fields': {**RECORD, 'heading': 'Changed'}, 'offset_s': 8, 'duration_s': 7}
        self.assertEqual(self._post('artifact/a1', edit)[0], 200)
        self.assertNotEqual(self.client.get(png).data, before)
        self.assertEqual(self._post('artifact/a1', {**edit, 'fields': {**RECORD, 'heading': ''}})[0], 400)
        self.assertEqual(self._post('artifact/a1', {**edit, 'offset_s': 40})[0], 400)
        self.assertEqual(se.load_storyboard(self.job, self.config)['artifacts'][0]['end'], 15)

        self.assertIn('overlaps', self._post('black', {'beat_index': 1, 'offset_s': 9, 'duration_s': 2})[1]['error'])
        self.assertEqual(self._post('black', {'beat_index': 1, 'offset_s': 20, 'duration_s': 9})[0], 400)
        self.assertEqual(self._post('black', {'beat_index': 1, 'offset_s': 20, 'duration_s': 2})[0], 200)
        blacks = se.load_storyboard(self.job, self.config)['black_screens']
        self.assertEqual([b['start'] for b in blacks], [20, 89.75])
        self.assertEqual(self._post(f"black/{blacks[0]['id']}", {'offset_s': 21, 'duration_s': 1})[0], 200)
        self.assertEqual(self._post(f"black/{blacks[1]['id']}", {'remove': True})[0], 200)
        self.assertEqual([b['start'] for b in se.load_storyboard(self.job, self.config)['black_screens']], [21])

        self.assertEqual(self._post('approve')[0], 200)
        self.assertEqual(self._post('shot/b1s1', {'action': 'black'})[0], 400)
        self.assertIn(b'Back to editing', self.client.get(f'/jobs/{self.job}').data)
        self.assertEqual(self._post('open')[0], 200)
        self.assertEqual(get_job(self.job)['status'], 'storyboard_review')

    def test_interrupted_and_blocked(self) -> None:
        """An interrupted run can be started again; voice and mix are locked while a run is going on."""
        for status in ('visual_planning', 'fetching'):
            update_job_status(self.job, status)
            self.assertEqual(visuals_dashboard.get_visuals_state(self.job)['status'], 'interrupted')
            self.assertEqual(self.client.get(f'/jobs/{self.job}').status_code, 200)
            self.assertEqual(self.client.post(f'/api/voice/{self.job}/generate', json={}).status_code, 409)
            self.assertEqual(self.client.post(f'/api/mix/{self.job}/edit').status_code, 409)
        self._run()
        update_job_status(self.job, 'voice_approved')
        self.assertFalse(se.run_storyboard(self.job, config=self.config)['success'])
        self.assertEqual(self._post('start')[0], 400)
        with mock.patch.dict(os.environ, {'PEXELS_API_KEY': ''}):
            with self.assertRaises(stock_engine.StockError):
                stock_engine.get_provider(self.config).search('x', 'photo', 1)


if __name__ == '__main__':
    unittest.main()
