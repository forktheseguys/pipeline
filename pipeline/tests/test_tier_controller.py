"""Approved tier descent with isolated temporary repositories and fake workers."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import test_controller as fixtures
from common import atomic_json


class TierController(unittest.TestCase):
    setUp = fixtures.ControllerTests.setUp
    init = fixtures.ControllerTests.init
    tick = fixtures.ControllerTests.tick
    report = fixtures.ControllerTests.report
    finish_build = fixtures.ControllerTests.finish_build

    def begin(self, **limits):
        self.settings['model_tiers'] = [dict(provider='first', model='one'),
                                        dict(provider='second', model='two')]
        self.init(['a'], **limits)
        return self.tick()['tasks'][0]

    def limit(self, task, kind='unavailable'):
        self.b.threads[task['thread_id']].update(failure_class='provider_limit', limit_kind=kind,
                                                retry_after_seconds=9999)

    def test_build_descent_and_exhaustion(self):
        task = self.begin()
        prompt = Path(self.b.calls[-1][3])
        self.assertNotIn('Write a', prompt.read_text())
        self.assertIn('Write a', (prompt.parent / 'instructions.json').read_text())
        self.limit(task)
        retry = self.tick(2)['tasks'][0]
        self.assertEqual(retry['tier_after']['build']['model'], 'one')
        self.assertEqual(self.b.threads[retry['thread_id']]['model'], 'two')
        self.limit(retry, 'rate')
        state = self.tick(3)
        self.assertEqual(state['tasks'][0]['status'], 'blocked')
        events = [json.loads(line) for line in (self.rd / 'events.jsonl').read_text().splitlines()]
        self.assertEqual([e['model'] for e in events if e['event'] == 'attempt_result'], ['one', 'two'])

    def test_review_cursor_survives_rebuild(self):
        self.finish_build(self.begin())
        review = self.tick(2)['tasks'][0]
        self.limit(review)
        build = self.tick(3)['tasks'][0]
        self.assertEqual(build['selected_roles']['build']['model'], 'one')
        self.finish_build(build)
        review = self.tick(4)['tasks'][0]
        self.assertEqual(self.b.threads[review['thread_id']]['model'], 'two')

    def summary(self, **limits):
        self.finish_build(self.begin(**limits))
        review = self.tick(2)['tasks'][0]
        self.report(review, 'review')
        self.b.finish(review['thread_id'])
        summary = self.tick(3)['summary']
        self.limit(summary)
        return summary

    def test_summary_isolated_and_frozen(self):
        first = self.summary()
        state = self.tick(4)
        second = state['summary']
        self.assertNotEqual(Path(first['report_path']).parent, Path(second['report_path']).parent)
        self.assertEqual(self.b.threads[second['thread_id']]['model'], 'two')
        second['selected_roles']['summary']['model'] = 'unapproved'
        atomic_json(self.rd / 'state.json', state)
        self.assertEqual(self.tick(5)['reason'], 'approval_invalidated')

    def test_summary_budget(self):
        self.summary(max_spawns=3)
        state = self.tick(4)
        self.assertEqual(state['spawns'], 3)
        self.assertTrue(state['summary']['deterministic'])

    def test_summary_stop_uncertain(self):
        first = self.summary()
        self.b.uncertain_stops.add(first['thread_id'])
        self.assertEqual(self.tick(4)['status'], 'quarantined')
        self.assertEqual(len(self.b.threads), 3)

    def test_bad_selection_never_spawned(self):
        with patch.object(self.b, 'select_role', return_value=dict(model='unapproved')):
            self.assertEqual(self.begin()['status'], 'blocked')
        self.assertFalse(self.b.threads)

    def test_summary_retry_limits_and_ambiguous_spawn(self):
        for case in ('attempt', 'deadline', 'ambiguous'):
            with self.subTest(case=case):
                self.b = fixtures.FakeBackend()
                self.settings['model_tiers'] = [dict(provider='first', model='one'),
                                                dict(provider='second', model='two')]
                self.init(['a'], max_attempts=1 if case == 'attempt' else 3)
                state = fixtures.ControllerTests.state(self)
                state['tasks'][0]['status'] = 'accepted'
                state.update(status='summarizing', final_outcome='completed', spawns=1,
                             summary=dict(id='pipeline-summary', attempt=1, status='running',
                                          thread_id='prior', commit=self.base,
                                          selected_roles={'summary': dict(provider='first', model='one',
                                                                          reasoning='high')}))
                atomic_json(self.rd / 'state.json', state)
                self.b.threads['prior'] = {}
                self.limit(state['summary'])
                self.b.spawn_error = RuntimeError('uncertain')
                result = self.tick(86400 if case == 'deadline' else 4)
                self.assertEqual(result['spawns'], 2 if case == 'ambiguous' else 1)
                if case == 'ambiguous':
                    self.assertTrue(result['summary']['quarantined'])
                    self.assertEqual(self.tick(5)['status'], 'quarantined')
                    self.assertEqual(len([c for c in self.b.calls if c[0] == 'spawn']), 1)

    def test_long_checkpoint_stays_in_file(self):
        task = self.begin()
        text = 'Done with checks. ' * 100 + 'PRIVATE_TAIL'
        Path(task['report_path']).with_name('progress.txt').write_text(text)
        self.limit(task)
        self.tick(2)
        prompt = Path(self.b.calls[-1][3])
        self.assertIn('Done with checks.', prompt.read_text())
        self.assertLess(len(prompt.read_text()), 1500)
        instructions = (prompt.parent / 'instructions.json').read_text()
        self.assertNotIn('PRIVATE_TAIL', prompt.read_text() + instructions)
        checkpoint = Path(json.loads(instructions)['feedback']['checkpoint_path'])
        self.assertEqual(checkpoint.parent, prompt.parent)
        self.assertEqual(checkpoint.read_text(), text)
