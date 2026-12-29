"""Controller hardening regressions: fake providers and isolated real Git fixtures."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch
import test_controller as fixtures
import controller
from backend import BBBackend
from common import atomic_json


class HardeningTests(unittest.TestCase):
    setUp = fixtures.ControllerTests.setUp
    init = fixtures.ControllerTests.init
    tick = fixtures.ControllerTests.tick
    state = fixtures.ControllerTests.state
    report = fixtures.ControllerTests.report
    finish_build = fixtures.ControllerTests.finish_build

    def test_build_inputs_are_local_regular_files(self):
        task = self.tick()['tasks'][0]
        prompt = Path(next(c[3] for c in self.b.calls if c[0] == 'spawn'))
        self.assertTrue(prompt.is_relative_to(Path(task['worktree'])))
        self.assertEqual((prompt.parent / 'spec.md').read_text(), 'approved spec')
        self.assertTrue((prompt.parent / 'SKILL.md').is_file())
        self.assertNotIn(str(self.rd / 'spec.md'), prompt.read_text())

    def test_review_diff_and_summary_inputs_are_local(self):
        task = self.tick()['tasks'][0]; self.finish_build(task)
        task = self.tick(2)['tasks'][0]
        prompt = Path([c[3] for c in self.b.calls if c[0] == 'spawn'][-1])
        self.assertIn('+a', (prompt.parent / 'changes.diff').read_text())
        self.assertEqual((self.rd / 'diffs/a-1.diff').read_text(), (prompt.parent / 'changes.diff').read_text())
        self.report(task, 'review'); self.b.finish(task['thread_id'])
        self.tick(3)
        prompt = Path([c[3] for c in self.b.calls if c[0] == 'spawn'][-1])
        aggregate = json.loads((prompt.parent / 'aggregate.json').read_text())
        self.assertEqual(aggregate['tasks'][0]['status'], 'accepted')
        self.assertNotIn('settings', aggregate)
        self.assertTrue((prompt.parent / 'validated/a-1-build.json').is_file())

    def test_worker_permission_failure_preserved_and_paused(self):
        task = self.tick()['tasks'][0]
        log = Path(task['worktree']) / '.pipeline-artifacts/diagnostic.log'
        log.write_text('EPERM creating node_modules/.vite-temp cache')
        self.report(task, status='failed')
        report = json.loads(Path(task['report_path']).read_text())
        report['problem'] = 'EPERM creating .vite-temp; make cache writable'
        atomic_json(task['report_path'], report)
        self.b.finish(task['thread_id'])
        state = self.tick(2); task = state['tasks'][0]
        self.assertEqual(task['attempt'], 1)
        self.assertEqual(task['failure_class'], 'permission')
        self.assertEqual(task['status'], 'blocked')
        self.assertIn('make cache writable', task['feedback']['problem'])
        self.assertTrue(Path(task['feedback']['report_path']).is_file())
        self.assertIn('EPERM', (self.rd / 'attempts/a/1/worktree/diagnostic.log').read_text())

    def test_missing_reviewer_report_not_permission(self):
        task = self.tick()['tasks'][0]; self.finish_build(task)
        task = self.tick(2)['tasks'][0]; self.b.finish(task['thread_id'])
        task = self.tick(3)['tasks'][0]
        self.assertEqual(task['feedback']['failure_class'], 'report_contract')
        self.assertFalse(task['permission_confirmed'])

    def test_idle_heuristic_unconfirmed_and_retried(self):
        self.init(['a'], permission_stall_minutes=1)
        self.tick(); self.tick(2)
        task = self.tick(63)['tasks'][0]
        self.assertEqual(task['failure_class'], 'idle_stall')
        self.assertFalse(task['permission_confirmed'])
        self.assertEqual(task['attempt'], 2)
        self.assertEqual(task['status'], 'building')

    def test_terminal_crash_gap_delivers_once(self):
        state = self.state(); state.update(status='blocked', parent_thread_id='original', reason='infrastructure_failure')
        atomic_json(self.rd / 'state.json', state)
        self.tick(); self.tick(2)
        calls = [c for c in self.b.calls if c[0] == 'tell']
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], 'original')

    def test_preflight_failure_reports_once(self):
        state = self.state(); state['parent_thread_id'] = 'original'
        atomic_json(self.rd / 'state.json', state)
        with patch.object(self.b, 'validate_roles', side_effect=RuntimeError('provider unavailable')):
            state = self.tick()
        self.assertEqual(state['status'], 'blocked')
        self.assertEqual(state['spawns'], 0)
        self.tick(2)
        self.assertEqual(len([c for c in self.b.calls if c[0] == 'tell']), 1)

    def test_metadata_provider_limit_pauses(self):
        task = self.tick()['tasks'][0]
        self.b.threads[task['thread_id']].update(failure_class='provider_limit', error='rate limit reached')
        state = self.tick(2)
        self.assertEqual(state['tasks'][0]['attempt'], 1)
        self.assertEqual(state['tasks'][0]['failure_class'], 'provider_limit')

    @patch.object(BBBackend, '_call')
    def test_backend_explicit_permission_metadata(self, call):
        call.return_value = {'thread': {'status': 'waiting_for_permission', 'permissionRequired': True}}
        result = BBBackend().inspect('thread')
        self.assertEqual(result['failure_class'], 'permission')
        self.assertTrue(result['active'])
        call.assert_called_once_with('thread', 'show', 'thread')

    def test_chat_combined_failure_gets_clean_summary_tree(self):
        task = self.tick()['tasks'][0]
        self.finish_build(task)
        task = self.tick(2)['tasks'][0]
        self.report(task, 'review')
        self.b.finish(task['thread_id'])
        state = self.state()
        state['parent_thread_id'] = 'original'
        atomic_json(self.rd/'state.json', state)
        original = controller._Tick.checked
        def fail_final(current, tree, commit, task_id, commands):
            if task_id == 'integration':
                (tree/'dirty').write_text('unexpected')
                raise ValueError('integration check failed')
            return original(current, tree, commit, task_id, commands)
        with patch.object(controller._Tick, 'checked', fail_final):
            state = self.tick(3)
        self.assertEqual(state['final_outcome'], 'blocked')
        self.assertEqual(state['status'], 'summarizing')
        self.assertFalse((Path(state['summary']['report_path']).parents[1]/'dirty').exists())

    def test_scheduler_recovers_only_new_unsent_handoffs(self):
        import pipeline
        current = controller._Tick(self.rd, self.b, 1)
        current.s.update(status='blocked', parent_thread_id='original')
        current.save()
        target = self.repo/'.pipeline/runs/run'
        target.parent.mkdir(parents=True)
        target.symlink_to(self.rd, target_is_directory=True)
        with patch.object(pipeline.subprocess, 'run') as run:
            run.return_value.returncode = 0
            pipeline.tick_all(self.repo)
            run.assert_called_once()
            current.handoff()
            pipeline.tick_all(self.repo)
            run.assert_called_once()
        self.assertEqual(len([c for c in self.b.calls if c[0] == 'tell']), 1)

    @patch.object(BBBackend, '_call')
    def test_runtime_limit_metadata_excludes_unrelated_fields(self, call):
        call.return_value = {'thread': {'status': 'error', 'runtime': {
            'failure': {'code': 'quota_exceeded', 'message': 'Quota exceeded', 'details': 'private'}}}}
        result = BBBackend().inspect('thread')
        self.assertEqual(result['failure_class'], 'provider_limit')
        self.assertNotIn('private', str(result))
