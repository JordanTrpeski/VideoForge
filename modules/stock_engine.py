"""
stock_engine.py
===============
Stage 4 — find background pictures and clips for the storyboard.

Input:  search queries, wanted media type and shot length
Output: candidate dicts, preview files in the shared cache, the chosen file at full size, and
        rows in the media_usage table
Logs:   logs/stock_engine.log

Everything except PexelsProvider works with any source. To add one (for example local SDXL),
subclass ImageProvider, add it to PROVIDERS and set visuals.stock.provider.

Candidate: {key, media, width, height, duration_s, title, photographer, photographer_url,
            page_url, licence, image_url, clip_url, full_url}. The key is
            "<provider>:<photo|video>:<id>", e.g. "pexels:photo:123".
"""

# 1. Standard library
import hashlib
import json
import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

# 2. Third-party libraries
import requests
from dotenv import load_dotenv

load_dotenv()

# 3. Local modules
from database import get_connection
from utils.logger import setup_logger

logger = setup_logger('stock_engine')

CREDIT_KEYS = ('photographer', 'photographer_url', 'page_url', 'licence')
_KEY_RE = re.compile(r'^[a-z0-9]+:(photo|video):[A-Za-z0-9_-]+$')
_search_locks: dict = {}
_search_guard = threading.Lock()


class StockError(RuntimeError):
    """The image source cannot be used right now (key, network, limit)."""


# ─── Providers ─────────────────────────────────────────────────────────────────

class ImageProvider:
    """What the storyboard needs from an image source."""

    name = ''

    def __init__(self, config: dict) -> None:
        """
        Args:
            config: Merged channel config.
        """
        self.visuals = config['visuals']
        self.config = config['visuals']['stock']
        self.requests_used = 0               # real searches, not cached ones
        self.requests_left: Optional[int] = None

    def search(self, query: str, media: str, page: int) -> list[dict]:
        """
        One page of results in the source's own order.

        Args:
            query: Search words.
            media: 'photo' or 'video'.
            page: Page number from 1.

        Returns:
            list[dict]: Candidates.
        """
        raise NotImplementedError

    def fetch(self, candidate: dict, kind: str, target: Path) -> None:
        """
        Write a candidate's file.

        Args:
            candidate: Candidate dict.
            kind: 'image' (small still), 'clip' (small video) or 'full'.
            target: File to write.
        """
        raise NotImplementedError


class PexelsProvider(ImageProvider):
    """Free photos and videos from pexels.com."""

    name = 'pexels'
    _URLS = {'photo': 'https://api.pexels.com/v1/search', 'video': 'https://api.pexels.com/videos/search'}

    def __init__(self, config: dict) -> None:
        super().__init__(config)
        self._key = (os.getenv('PEXELS_API_KEY') or '').strip()
        self._lock = threading.Lock()

    def _get(self, url: str, **kwargs) -> requests.Response:
        """GET with retries on network trouble and server errors."""
        tries = self.config['max_retries']
        for attempt in range(tries):
            wait = self.config['backoff_seconds'] * 2 ** attempt
            try:
                res = requests.get(url, timeout=self.config['timeout_seconds'], **kwargs)
                if res.status_code < 500:
                    return res
                problem = f'HTTP {res.status_code}'
            except requests.RequestException as e:
                problem = type(e).__name__
            if attempt < tries - 1:
                logger.warning(f'Pexels: {problem} — trying again in {wait}s')
                time.sleep(wait)
        raise StockError(f'Pexels could not be reached ({problem})')

    def search(self, query: str, media: str, page: int) -> list[dict]:
        """See ImageProvider.search."""
        if not self._key:
            raise StockError('PEXELS_API_KEY is not set in .env')
        started = time.monotonic()
        logger.info(f"Calling Pexels — {media} search '{query}', page {page}")
        res = self._get(self._URLS[media], headers={'Authorization': self._key}, params={
            'query': query, 'orientation': 'landscape', 'page': page, 'per_page': self.config['results_per_request']})
        with self._lock:
            self.requests_used += 1
            left = res.headers.get('X-Ratelimit-Remaining')
            if left and left.isdigit():
                self.requests_left = min(int(left), self.requests_left if self.requests_left is not None else int(left))
        if res.status_code in (401, 403):
            raise StockError('Pexels refused PEXELS_API_KEY — check it in .env')
        if res.status_code == 429:
            raise StockError('The Pexels request limit is used up — try again later')
        if res.status_code != 200:
            raise StockError(f'Pexels search failed (HTTP {res.status_code})')
        items = res.json().get('photos' if media == 'photo' else 'videos') or []
        found = [c for c in (self._photo(i) if media == 'photo' else self._video(i) for i in items) if c]
        logger.info(f'Pexels answered in {time.monotonic() - started:.2f}s — {len(found)} results')
        return found

    @staticmethod
    def _photo(item: dict) -> dict:
        """Candidate from a Pexels photo."""
        return {'key': f"pexels:photo:{item['id']}", 'media': 'photo', 'width': item['width'], 'height': item['height'],
                'duration_s': None, 'title': item.get('alt') or '', 'photographer': item.get('photographer') or '',
                'photographer_url': item.get('photographer_url') or '', 'page_url': item.get('url') or '',
                'licence': 'Pexels', 'image_url': item['src']['medium'], 'clip_url': None,
                'full_url': item['src']['original']}

    def _video(self, item: dict) -> Optional[dict]:
        """Candidate from a Pexels video: the smallest file that is big enough, else the biggest."""
        files = sorted((f for f in item.get('video_files') or []
                        if f.get('file_type') == 'video/mp4' and f.get('width') and f.get('height')),
                       key=lambda f: f['width'] * f['height'])
        if not files:
            return None
        full = next((f for f in files if f['width'] >= self.config['min_width'] and f['height'] >= 1080), files[-1])
        user = item.get('user') or {}
        slug = (item.get('url') or '').rstrip('/').rsplit('/', 1)[-1]
        return {'key': f"pexels:video:{item['id']}", 'media': 'video', 'width': full['width'], 'height': full['height'],
                'duration_s': item.get('duration'), 'title': re.sub(r'-?\d+$', '', slug).replace('-', ' '),
                'photographer': user.get('name') or '', 'photographer_url': user.get('url') or '',
                'page_url': item.get('url') or '', 'licence': 'Pexels', 'image_url': item['image'],
                'clip_url': files[0]['link'], 'full_url': full['link']}

    def fetch(self, candidate: dict, kind: str, target: Path) -> None:
        """See ImageProvider.fetch."""
        url = candidate[f'{kind}_url']
        res = self._get(url, stream=True)
        if res.status_code != 200:
            raise StockError(f"Pexels has no file for {candidate['key']} (HTTP {res.status_code})")
        size = 0
        with open(target, 'wb') as f:
            try:
                for chunk in res.iter_content(1 << 18):
                    f.write(chunk)
                    size += len(chunk)
            except requests.RequestException as e:
                raise StockError(f"The download of {candidate['key']} broke off ({type(e).__name__})") from e
        expected = res.headers.get('Content-Length')
        if not size or (expected and expected.isdigit() and not res.headers.get('Content-Encoding')
                        and int(expected) != size):
            raise StockError(f"The download of {candidate['key']} is incomplete")


PROVIDERS = {'pexels': PexelsProvider}


def get_provider(config: dict) -> ImageProvider:
    """
    The configured image source.

    Args:
        config: Merged channel config.

    Returns:
        ImageProvider: New instance, with its own request counter.
    """
    name = config['visuals']['stock']['provider']
    if name not in PROVIDERS:
        raise StockError(f'Unknown image source in config: {name}')
    return PROVIDERS[name](config)


# ─── Searching ─────────────────────────────────────────────────────────────────

def cached_search(provider: ImageProvider, query: str, media: str, page: int) -> list[dict]:
    """
    Search through the disk cache, so the same search is only sent once.

    Args:
        provider: Image source.
        query: Search words.
        media: 'photo' or 'video'.
        page: Page number from 1.

    Returns:
        list[dict]: Candidates.
    """
    sc = provider.config
    text = ' '.join(query.lower().split())
    name = hashlib.sha1(f"{provider.name}|{media}|{text}|{page}|{sc['results_per_request']}|{sc['min_width']}".encode()).hexdigest()
    path = Path(sc['cache_dir']) / 'search' / f'{name}.json'
    with _search_guard:
        lock = _search_locks.setdefault(name, threading.Lock())
    with lock:   # shots with the same query wait for one search instead of sending it again
        try:
            if time.time() - path.stat().st_mtime < sc['cache_days'] * 86400:
                return json.loads(path.read_text(encoding='utf-8'))['results']
        except (OSError, ValueError, KeyError):
            pass
        results = provider.search(text, media, page)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps({'query': text, 'media': media, 'page': page, 'results': results}), encoding='utf-8')
        tmp.replace(path)
    return results


def find_candidates(provider: ImageProvider, query: str, media_pref: str, shot_seconds: float,
                    skip: Optional[set] = None) -> list[dict]:
    """
    The best usable candidates for one query: landscape and wide enough, highest score first.
    With 'any', photos and videos take turns in the search rank.

    Args:
        provider: Image source.
        query: Search words.
        media_pref: 'photo', 'video' or 'any'.
        shot_seconds: Length of the shot.
        skip: Media keys to leave out (already shown).

    Returns:
        list[dict]: Up to candidates_per_shot candidates, each with 'query' and 'score'.
    """
    sc, seen, out = provider.config, set(skip or ()), []
    types = ['photo', 'video'] if media_pref == 'any' else [media_pref]
    finished: set = set()
    for page in range(1, sc['max_pages'] + 1):
        lists = []
        for media in types:
            results = [] if media in finished else cached_search(provider, query, media, page)
            if not results:
                finished.add(media)
            lists.append(results)
        for n in range(max(map(len, lists))):
            for results in lists:
                c = results[n] if n < len(results) else None
                if c and c['key'] not in seen and c['width'] >= sc['min_width'] and c['width'] > c['height']:
                    seen.add(c['key'])
                    out.append({**c, 'query': query})
        if len(out) >= sc['candidates_per_shot'] or len(finished) == len(types):
            break
    out = [{**c, 'score': score(c, n / len(out), shot_seconds, provider.visuals)} for n, c in enumerate(out)]
    return sorted(out, key=lambda c: -c['score'])[:sc['candidates_per_shot']]


def search_with_backups(provider: ImageProvider, query: str, backups: list[str], media_pref: str,
                        shot_seconds: float) -> tuple[list[dict], Optional[str]]:
    """
    Try the main query, then the backups, until one finds something usable.

    Args:
        provider: Image source.
        query: Main query.
        backups: Backup queries in order.
        media_pref: 'photo', 'video' or 'any'.
        shot_seconds: Length of the shot.

    Returns:
        tuple: (candidates, query that found them), or ([], None).
    """
    for q in [query, *backups]:
        found = find_candidates(provider, q, media_pref, shot_seconds)
        if found:
            return found, q
        logger.warning(f"Nothing usable for '{q}'")
    return [], None


# ─── Choosing ──────────────────────────────────────────────────────────────────

def score(candidate: dict, position: float, shot_seconds: float, visuals: dict) -> float:
    """
    Rate a candidate from 0 to 1: search rank, shape and resolution, and for videos the length.

    Args:
        candidate: Candidate dict.
        position: Place in the search results, 0 (first) to 1 (last).
        shot_seconds: Length of the shot.
        visuals: config['visuals'].

    Returns:
        float: Higher is better.
    """
    weights = visuals['stock']['score_weights']
    shape = abs(math.log(candidate['width'] / candidate['height'] / (visuals['width'] / visuals['height'])))
    fit = max(0.0, 1 - shape / 0.7) * min(1.0, candidate['height'] / visuals['height'])
    length = 1.0 if candidate['media'] == 'photo' else min(1.0, (candidate['duration_s'] or 0) / shot_seconds) ** 2
    return weights['rank'] * (1 - position) + weights['fit'] * fit + weights['length'] * length


def best_first(candidates: list[dict], uses: dict) -> list[dict]:
    """
    Order candidates for the automatic pick: least-used media first, then the best score.

    Args:
        candidates: Result of find_candidates.
        uses: media key -> number of uses (other jobs and this storyboard together).

    Returns:
        list[dict]: Same candidates, best first.
    """
    return sorted(candidates, key=lambda c: (uses.get(c['key'], 0), -c['score']))


# ─── Files ─────────────────────────────────────────────────────────────────────

def _fetch_to(provider: ImageProvider, candidate: dict, kind: str, target: Path) -> Path:
    """Download through a temp file; a finished file is not downloaded again."""
    if target.exists():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f'{target.name}.{threading.get_ident()}.tmp')
    try:
        provider.fetch(candidate, kind, tmp)
        try:
            tmp.replace(target)
        except PermissionError:      # another thread finished the same file and it is being read
            if not target.exists():
                raise
    finally:
        tmp.unlink(missing_ok=True)
    return target


def file_name(key: str) -> str:
    """
    File name (without extension) for a media key.

    Args:
        key: Media key.

    Returns:
        str: e.g. 'pexels_photo_123'.

    Raises:
        ValueError: If the key is malformed.
    """
    if not _KEY_RE.match(key):
        raise ValueError(f'Not a media key: {key}')
    return key.replace(':', '_')


def preview(provider: ImageProvider, candidate: dict, kind: str) -> Path:
    """
    Small preview file from the shared cache, downloaded on first use.

    Args:
        provider: Image source.
        candidate: Candidate dict.
        kind: 'image' or 'clip'.

    Returns:
        Path: The file.
    """
    base = Path(provider.config['cache_dir']) / 'previews' / file_name(candidate['key'])
    return _fetch_to(provider, candidate, kind, base.with_suffix('.jpg' if kind == 'image' else '.mp4'))


def fetch_previews(provider: ImageProvider, candidates: list[dict]) -> None:
    """
    Download preview stills in parallel. One that fails is fetched again when the page asks for it.
    Preview clips are only downloaded when a video is hovered.

    Args:
        provider: Image source.
        candidates: Candidates.
    """
    def one(c: dict) -> None:
        try:
            preview(provider, c, 'image')
        except (StockError, OSError) as e:
            logger.warning(f"No preview for {c['key']}: {e}")
    with ThreadPoolExecutor(provider.config['parallel_downloads']) as pool:
        list(pool.map(one, {c['key']: c for c in candidates}.values()))


def fetch_full(provider: ImageProvider, candidate: dict, folder: Path) -> Path:
    """
    Download the chosen media at full size.

    Args:
        provider: Image source.
        candidate: Candidate dict.
        folder: Media folder of the job.

    Returns:
        Path: The file.
    """
    ext = '.mp4'
    if candidate['media'] == 'photo':
        ext = Path(candidate['full_url'].split('?')[0]).suffix.lower()
        ext = ext if ext in ('.jpg', '.jpeg', '.png', '.webp') else '.jpg'
    target = folder / f"{file_name(candidate['key'])}{ext}"
    if not target.exists():
        _fetch_to(provider, candidate, 'full', target)
        logger.info(f'File created: {target} ({target.stat().st_size / 1_048_576:.1f} MB)')
    return target


# ─── Usage ─────────────────────────────────────────────────────────────────────

def ensure_media_usage_table() -> None:
    """Create the media_usage table if needed."""
    conn = get_connection()
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS media_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT, media_key TEXT NOT NULL, job_id TEXT NOT NULL REFERENCES jobs(id),
            beat_index INTEGER NOT NULL, shot_index INTEGER NOT NULL, used_at TEXT DEFAULT (datetime('now')))""")
        conn.execute('CREATE INDEX IF NOT EXISTS idx_media_usage_key ON media_usage(media_key)')
        conn.commit()
    finally:
        conn.close()


def record_usage(job_id: str, shots: list[tuple[str, int, int]]) -> None:
    """
    Save which media a job uses, replacing what was saved for it before.

    Args:
        job_id: Job id.
        shots: (media key, beat index, shot index)
    """
    ensure_media_usage_table()
    conn = get_connection()
    try:
        conn.execute('DELETE FROM media_usage WHERE job_id = ?', (job_id,))
        conn.executemany('INSERT INTO media_usage (media_key, job_id, beat_index, shot_index) VALUES (?, ?, ?, ?)',
                         [(key, job_id, beat, shot) for key, beat, shot in shots])
        conn.commit()
    finally:
        conn.close()
    logger.info(f'[JOB {job_id}] Media usage saved — {len(shots)} shots')


def usage(except_job: str = '') -> dict:
    """
    How often every media key was used in approved videos.

    Args:
        except_job: Job to leave out (the one being edited).

    Returns:
        dict: media key -> {'count': uses, 'jobs': [job ids]}
    """
    ensure_media_usage_table()
    conn = get_connection()
    try:
        rows = conn.execute('SELECT media_key, job_id, COUNT(*) AS n FROM media_usage WHERE job_id != ? '
                            'GROUP BY media_key, job_id ORDER BY job_id', (except_job,)).fetchall()
    finally:
        conn.close()
    out: dict = {}
    for r in rows:
        entry = out.setdefault(r['media_key'], {'count': 0, 'jobs': []})
        entry['count'] += r['n']
        entry['jobs'].append(r['job_id'])
    return out
