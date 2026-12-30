import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import watchdog


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.tree = self.root / 'tree'
        self.tree.mkdir()
        self.task = dict(worktree=str(self.tree), report_path=str(self.root / 'report.json'), thread_id='worker')
        self.c = SimpleNamespace(now=0, limits={'permission_stall_minutes': 2}, save=Mock(), backend=SimpleNamespace(tell=Mock()))

    def test_activity_and_nudge(self):
        watchdog.observe(self.c, self.task, {})
        self.c.now = 60
        watchdog.observe(self.c, self.task, {})
        self.c.backend.tell.assert_called_once()
        self.c.save.assert_called_once()
        self.assertEqual(self.task['last_activity'], 0)
        self.c.now = 100
        watchdog.observe(self.c, self.task, {})
        self.c.backend.tell.assert_called_once()
        (self.tree / 'uncommitted').write_text('change')
        watchdog.observe(self.c, self.task, {})
        self.assertEqual(self.task['last_activity'], 100)

    def test_probe_files_beside_the_report_are_activity(self):
        # A reviewer changes no approved file: its probes and logs are all there is to see.
        art = self.tree / '.pipeline-artifacts'
        (art / 'probe').mkdir(parents=True); (art / 'environment/tmp').mkdir(parents=True)
        self.task.update(report_path=str(art / 'report.json'), expected_files=['src/a.ts'])
        watchdog.observe(self.c, self.task, {})
        self.c.now = 50
        (art / 'probe/render.mjs').write_text('probe')
        watchdog.observe(self.c, self.task, {})
        self.assertEqual(self.task['last_activity'], 50)
        self.c.now = 90
        (art / 'environment/tmp/cache').write_text('noise')
        watchdog.observe(self.c, self.task, {})
        self.assertEqual(self.task['last_activity'], 50)

    def test_progress_and_safe_checkpoint(self):
        watchdog.observe(self.c, self.task, {})
        self.c.now = 10
        (self.root / 'progress.txt').write_text('working\x00\x1b\u202e')
        watchdog.observe(self.c, self.task, {})
        self.assertEqual(self.task['last_activity'], 10)
        self.assertEqual(watchdog.checkpoint(self.task), 'working')
        (self.root / 'progress.txt').unlink()
        (self.root / 'progress.txt').symlink_to(self.tree / 'secret')
        (self.tree / 'secret').write_text('secret')
        self.assertEqual(watchdog.checkpoint(self.task), '')

    def test_isolation_and_finished_permission(self):
        (self.tree / 'linked').symlink_to(self.root / 'outside')
        watchdog.observe(self.c, self.task, {})
        (self.root / 'outside').write_text('outside change')
        self.c.now = 70
        watchdog.observe(self.c, self.task, {'active': False})
        self.assertEqual(self.task['last_activity'], 0)
        watchdog.observe(self.c, self.task, {'failure_class': 'permission'})
        self.c.backend.tell.assert_not_called()

    def test_failed_delivery_guard_persisted_first(self):
        watchdog.observe(self.c, self.task, {})
        self.c.now = 60
        def fail(*args):
            self.c.save.assert_called_once()
            self.assertTrue(self.task['watchdog']['nudged'])
            raise RuntimeError('uncertain delivery')
        self.c.backend.tell.side_effect = fail
        watchdog.observe(self.c, self.task, {})
        watchdog.observe(self.c, self.task, {})
        self.c.backend.tell.assert_called_once()

    def test_artifact_churn_is_not_activity(self):
        self.task['expected_files'] = ['*']
        watchdog.observe(self.c, self.task, {})
        self.c.now = 30
        artifacts = self.tree / '.pipeline-artifacts'
        artifacts.mkdir()
        (artifacts / 'check.log').write_text('generated')
        watchdog.observe(self.c, self.task, {})
        self.assertEqual(self.task['last_activity'], 0)
