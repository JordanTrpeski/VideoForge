"""
test_scheduler.py
=================
Offline tests for the on/off switches of the scheduled jobs. No scheduler thread is started and
no job runs; database and logs live in the temp folder set up by test_idea_engine.

Input:  none
Output: unittest results
Logs:   a temp folder (VIDEOFORGE_LOG_DIR) — never the real logs/

Run:
    venv312\\Scripts\\python.exe -m unittest tests.test_scheduler -v
"""

# 1. Standard library
import json
import unittest
from pathlib import Path
from unittest import mock

# 2. Local modules (test_idea_engine sets up the isolated environment on import)
import tests.test_idea_engine  # noqa: F401
import scheduler
from database import init_db

FREE = {'nightly_usage_rollup', 'scheduled_uploads_check'}


class SchedulerTests(unittest.TestCase):
    """Which jobs get registered."""

    def _registered(self, config: dict) -> set:
        """Ids of the jobs start_scheduler registers with a config."""
        channels = [{'id': c, 'name': c} for c in ('engineering_brief', 'horror', 'brand_new')]
        with mock.patch.object(scheduler, '_scheduler', None), mock.patch.object(scheduler, '_load_config', return_value=config), \
                mock.patch('database.get_channels', return_value=channels), \
                mock.patch.object(scheduler.BackgroundScheduler, 'start'):
            made = scheduler.start_scheduler()
            self.assertEqual(str(made.timezone), 'Europe/Ljubljana')
            return {j.id for j in made.get_jobs()}

    def setUp(self) -> None:
        """The config that is in the project."""
        init_db()
        self.config = json.loads(Path('config.json').read_text(encoding='utf-8'))

    def test_only_free_jobs_by_default(self) -> None:
        """The legacy jobs, every weekly batch and channels that are not listed are off."""
        self.assertEqual(self._registered(self.config), FREE)

    def test_switches(self) -> None:
        """Each job follows its own switch; without the section nothing is scheduled."""
        jobs = self.config['scheduler']['jobs']
        for job_id in jobs:
            with self.subTest(job_id):
                only = {**self.config, 'scheduler': {'jobs': {j: {'enabled': j == job_id} for j in jobs}}}
                self.assertEqual(self._registered(only), {job_id})
        del self.config['scheduler']
        self.assertEqual(self._registered(self.config), set())


if __name__ == '__main__':
    unittest.main()
