"""Deterministic recovery decisions without launching workers."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import controller


class RecoveryTests(unittest.TestCase):
    def failure(self, reason, metadata=None, fallback=None, stopped=True, terminal=False, attempt=1):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        c = object.__new__(controller._Tick)
        c.rd = Path(tmp.name)
        c.repo = c.rd
        c.now = 100
        c.settings = {'fallbacks': {'build': fallback} if fallback else {}}
        c.limits = {'max_attempts': 3}
        c.stop = Mock(return_value=stopped)
        c.save = Mock()
        c.emit = Mock()
        t = dict(id='a', attempt=attempt, status='building', lifecycle=metadata or {})
        with patch.object(controller.watchdog, 'checkpoint', return_value='bounded checkpoint'):
            c.fail(t, reason, terminal=terminal)
        return t

    def test_context_and_stall_retry(self):
        for reason in ('context_exhausted', 'permission_stall'):
            t = self.failure(reason)
            self.assertEqual(t['status'], 'pending')
            self.assertEqual(t['feedback']['untrusted_checkpoint'], 'bounded checkpoint')

    def test_rate_backoff(self):
        for attempt, delay in ((1, 120), (2, 240)):
            t = self.failure('provider_limit', {'limit_kind': 'rate'}, attempt=attempt)
            self.assertEqual(t['retry_not_before'], 100 + delay)
            self.assertEqual(t['status'], 'pending')
        t = self.failure('provider_limit', {'limit_kind': 'rate', 'retry_after_seconds': 900})
        self.assertEqual(t['retry_not_before'], 1000)

    def test_quota_requires_frozen_fallback(self):
        self.assertEqual(self.failure('provider_limit', {'limit_kind': 'quota'})['status'], 'blocked')
        fallback = dict(provider='approved', model='alternate', reasoning='high')
        t = self.failure('provider_limit', {'limit_kind': 'quota'}, fallback)
        self.assertEqual(t['selected_roles']['build'], fallback)
        self.assertEqual(t['status'], 'pending')

    def test_terminal_and_stop_gates(self):
        for kwargs in ({'terminal': True}, {'stopped': False}, {'attempt': 3}):
            self.assertEqual(self.failure('context_exhausted', **kwargs)['status'], 'blocked')
        self.assertTrue(self.failure('context_exhausted', stopped=False)['quarantined'])
        self.assertEqual(self.failure('permission denied context_exhausted')['status'], 'blocked')


import test_controller as fixtures
from common import atomic_json


class RecoveryTicks(unittest.TestCase):
    setUp = fixtures.ControllerTests.setUp
    init = fixtures.ControllerTests.init
    tick = fixtures.ControllerTests.tick
    state = fixtures.ControllerTests.state

    def test_quota_fallback_waits_and_stops_if_also_exhausted(self):
        self.settings['fallbacks'] = {'build': dict(provider='fake', model='alternate', reasoning='high')}
        self.init(['a'])
        t = self.tick()['tasks'][0]
        self.b.threads[t['thread_id']].update(failure_class='provider_limit', limit_kind='quota',
                                              retry_after_seconds=300)
        state = self.tick(2)
        self.assertEqual(state['tasks'][0]['status'], 'pending')
        events = [json.loads(line) for line in (self.rd / 'events.jsonl').read_text().splitlines()]
        attempts = [e['model'] for e in events if e['event'] == 'attempt_result']
        self.assertEqual(attempts, ['build-model'])
        self.assertEqual(self.tick(301)['spawns'], 1)
        t = self.tick(303)['tasks'][0]
        self.assertEqual(self.b.threads[t['thread_id']]['model'], 'alternate')
        self.b.threads[t['thread_id']].update(failure_class='provider_limit', limit_kind='quota')
        self.assertEqual(self.tick(304)['tasks'][0]['status'], 'blocked')

    def test_context_handoff_bounded_and_settings_guarded(self):
        t = self.tick()['tasks'][0]
        Path(t['report_path']).with_name('progress.txt').write_text('remaining step')
        self.b.threads[t['thread_id']].update(failure_class='context_exhausted')
        state = self.tick(2)
        second = state['tasks'][0]
        self.assertNotEqual(second['thread_id'], t['thread_id'])
        prompt = [c[3] for c in self.b.calls if c[0] == 'spawn'][-1]
        self.assertIn('remaining step', Path(prompt).read_text())
        second['selected_roles']['build']['model'] = 'unapproved'
        atomic_json(self.rd / 'state.json', state)
        self.assertEqual(self.tick(3)['status'], 'blocked')
