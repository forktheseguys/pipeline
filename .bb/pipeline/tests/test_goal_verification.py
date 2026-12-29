"""Exercise combined-goal repairs on disposable real Git repositories."""
import sys
import unittest
import test_controller as fixtures
from common import approval_hash, atomic_json, load_json, validate_manifest, ValidationError


class GoalTests(unittest.TestCase):
    setUp = fixtures.ControllerTests.setUp
    init = fixtures.ControllerTests.init
    tick = fixtures.ControllerTests.tick
    state = fixtures.ControllerTests.state
    report = fixtures.ControllerTests.report
    finish_build = fixtures.ControllerTests.finish_build

    def test_goal_requires_every_dependency(self):
        self.init(['a', 'goal-verification'])
        manifest = load_json(self.rd / 'tasks.json')
        with self.assertRaisesRegex(ValidationError, 'every other task'):
            validate_manifest(manifest)
        manifest['tasks'][1]['dependencies'] = ['a']
        validate_manifest(manifest)

    def test_missing_outcome_retries_before_acceptance(self):
        self.init(['goal-verification'])
        manifest = load_json(self.rd / 'tasks.json')
        manifest['integration_checks'] = [[sys.executable, '-c',
            "from pathlib import Path; assert Path('goal-verification').exists(), 'missing outcome'"]]
        atomic_json(self.rd / 'tasks.json', manifest)
        digest = approval_hash(self.rd, self.settings)
        atomic_json(self.rd / 'approval.json', {'hash': digest})
        state = self.state()
        state.update(integration_checks=manifest['integration_checks'], approval_hash=digest)
        atomic_json(self.rd / 'state.json', state)
        task = self.tick()['tasks'][0]
        self.report(task)
        self.b.finish(task['thread_id'])
        state = self.tick(2)
        task = state['tasks'][0]
        self.assertEqual(task['attempt'], 2)
        self.assertIn('missing outcome', task['feedback']['problem'])
        self.assertEqual(task['base_commit'], self.base)
        self.finish_build(task)
        task = self.tick(3)['tasks'][0]
        self.assertEqual(task['status'], 'reviewing')
        self.report(task, 'review')
        self.b.finish(task['thread_id'])
        state = self.tick(4)
        self.assertEqual(state['tasks'][0]['status'], 'accepted')
        self.assertTrue(state['final_checks']['passed'])
