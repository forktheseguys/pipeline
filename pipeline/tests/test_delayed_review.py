"""Delayed review reconciliation and blocked finalization regressions."""
import unittest
import test_controller as fixture
from test_controller import controller
from unittest.mock import patch


class DelayedReviewTests(unittest.TestCase):
    setUp = fixture.ControllerTests.setUp
    init = fixture.ControllerTests.init
    tick = fixture.ControllerTests.tick
    state = fixture.ControllerTests.state
    report = fixture.ControllerTests.report
    finish_build = fixture.ControllerTests.finish_build

    def reviewer(self):
        task = self.tick()['tasks'][0]
        self.finish_build(task)
        return self.tick(2)['tasks'][0]

    def test_delayed_active_no_duplicate(self):
        task = self.reviewer()
        state = self.tick(150)
        self.assertEqual(state['tasks'][0]['thread_id'], task['thread_id'])
        self.assertEqual(state['spawns'], 2)
        self.assertIn('lease_reconciliation', state['tasks'][0])
        self.assertEqual(self.tick(151)['spawns'], 2)

    def test_delayed_completed_validates_report(self):
        task = self.reviewer()
        self.report(task, 'review')
        self.b.finish(task['thread_id'])
        self.assertEqual(self.tick(150)['tasks'][0]['status'], 'accepted')

    def test_ambiguous_review_holds_without_stopping_or_replacing(self):
        task = self.reviewer()
        original = self.b.threads[task['thread_id']]
        for change in (dict(model=None), dict(status='unknown'), dict(thread_id='different')):
            with self.subTest(change=change):
                self.b.threads[task['thread_id']] = dict(original, **change)
                current = controller._Tick(self.rd, self.b, 150)
                candidate = dict(task)
                before = len(self.b.calls)
                current.reconcile(candidate)
                self.assertTrue(candidate['quarantined'])
                self.assertEqual([c[0] for c in self.b.calls[before:]], ['inspect'])

    def test_inspection_failure_does_not_replace_reviewer(self):
        self.reviewer()
        with patch.object(self.b, 'inspect', side_effect=RuntimeError('offline')):
            state = self.tick(150)
        self.assertEqual(state['status'], 'quarantined')
        self.assertEqual(state['spawns'], 2)
        self.assertIn('offline', state['tasks'][0]['reason'])

    def test_delayed_completion_after_deadline_is_not_accepted(self):
        task = self.reviewer()
        self.report(task, 'review')
        self.b.finish(task['thread_id'])
        current = controller._Tick(self.rd, self.b, 1900)
        with patch.object(current, 'fail') as fail:
            current.reconcile(current.tasks[0])
        fail.assert_called_once_with(current.tasks[0], 'attempt_timeout')

    def test_blocked_headless_pending_suite(self):
        self.tick()
        current = controller._Tick(self.rd, self.b, 2)
        current.tasks[0].update(status='blocked', reason='primary blocker')
        with patch.object(current, 'checked', side_effect=AssertionError), patch.object(current, 'spawn', side_effect=AssertionError):
            current.finalize()
        self.assertIsNone(current.s['final_checks']['passed'])
        self.assertTrue(current.s['checkpoint_verification']['passed'])
        self.assertIn('primary blocker', (self.rd/'summary.md').read_text())
