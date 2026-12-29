"""Local Git + fake backend only; no live bb or project access."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pipeline
import resume
import controller
from backend import FakeBackend
from common import atomic_json, load_json, ValidationError, lock, approval_hash


class Resume(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name).resolve()
        self.git('init', '-q')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('commit', '--allow-empty', '-qm', 'base')
        settings = load_json(pipeline.HERE/'settings.json')
        for key in ('state_root', 'control_project_id', 'control_environment_id'):
            settings.pop(key, None)
        atomic_json(self.repo/'.bb/pipeline/settings.json', settings)
        self.backend = FakeBackend()
        self.rd = Path(pipeline.request(self.repo, 'test resume', self.backend, launch=False)['path'])
        (self.rd/'spec.md').write_text('Two tasks')
        tasks = [dict(id=name, goal=name, acceptance=name, dependencies=deps,
                      expected_files=[name], lint=['true'], tests=['true'], check=['true'])
                 for name, deps in [('one', []), ('two', ['one'])]]
        atomic_json(self.rd/'tasks.json', dict(tasks=tasks, integration_checks=[['true']]))
        pipeline.go(self.repo, self.rd.name, self.backend)
        self.state = load_json(self.rd/'state.json')
        (self.repo/'one').write_text('accepted')
        self.git('add', 'one'); self.git('commit', '-qm', 'accepted one')
        self.commit = self.git('rev-parse', 'HEAD')
        self.git('branch', self.state['integration_branch'], self.commit)
        self.state['tasks'][0].update(status='accepted', attempt=1, commit=self.commit)
        self.state['tasks'][1].update(status='blocked', attempt=3, reason='dependency_blocked')
        self.state.update(status='blocked', spawns=30)
        self.save()
        atomic_json(self.rd/'validated/one-1-review.json', dict(status='accepted', files=['one'],
                    check_result='passed', problem='', commit=self.commit))

    def git(self, *args):
        return pipeline.git(self.repo, *args)

    def save(self):
        atomic_json(self.rd/'state.json', self.state)

    def prepare(self):
        return resume.prepare(self.repo, self.rd.name, self.backend)

    def test_linked_resume_preserves_original_and_renews_only_after_go(self):
        before = (self.rd/'state.json').read_bytes()
        frozen = (self.rd/'runtime/controller.py').read_bytes()
        result = self.prepare(); target = Path(result['path'])
        self.assertTrue(result['approval_required'])
        self.assertEqual(self.prepare()['run_id'], result['run_id'])
        self.assertEqual((self.rd/'state.json').read_bytes(), before)
        self.assertEqual((self.rd/'runtime/controller.py').read_bytes(), frozen)
        self.assertFalse((target/'approval.json').exists())
        self.assertFalse(any(c[0] == 'spawn' for c in self.backend.calls))
        with patch.dict('os.environ', BB_THREAD_ID='thr_fork'):
            pipeline.go(self.repo, target.name, self.backend)
        state = load_json(target/'state.json')
        self.assertEqual(state['parent_thread_id'], 'thr_fork')
        self.assertEqual((self.rd/'state.json').read_bytes(), before)
        self.assertEqual(state['base_commit'], self.commit)
        self.assertEqual(state['spawns'], 0)
        self.assertEqual(state['tasks'][0]['status'], 'accepted')
        self.assertEqual(state['tasks'][1]['status'], 'pending')
        self.assertEqual(state['tasks'][1]['attempt'], 0)
        self.assertEqual(state['tasks'][1]['previous_attempts'], 3)
        self.assertEqual(state['tasks'][1]['dependencies'], ['one'])
        self.assertGreater(state['deadline'], state['started_at'])
        self.assertTrue((target/'runtime/resume.py').exists())
        self.assertTrue(controller._Tick(target, self.backend, state['started_at']).approved())

    def test_interrupted_execution_stops_worker_then_schedules_only_remaining(self):
        self.backend.threads['worker'] = {'status': 'active', 'active': True}
        self.state.update(status='running')
        self.state['tasks'][1].update(status='building', thread_id='worker')
        self.save()
        result = self.prepare(); target = Path(result['path'])
        self.assertIn(('stop', 'worker'), self.backend.calls)
        self.assertEqual(load_json(self.rd/'state.json')['status'], 'stopped')
        pipeline.go(self.repo, target.name, self.backend)
        started = []
        def start(tick, task):
            started.append(task['id']); task['status'] = 'building'
        with patch.object(controller._Tick, 'start', start):
            controller.tick(target, self.backend)
        self.assertEqual(started, ['two'])
        # A frozen old controller sees stopped and cannot start duplicate work.
        with patch.object(controller._Tick, 'start') as start_old:
            controller.tick(self.rd, self.backend)
        start_old.assert_not_called()

    def test_unknown_intents_quarantine_and_processes_fail_closed(self):
        for field in ('spawn_intent', 'integration_intent', 'quarantined'):
            with self.subTest(field=field):
                self.state['tasks'][1][field] = True; self.save()
                with self.assertRaises(ValidationError): self.prepare()
                del self.state['tasks'][1][field]
        self.save()
        atomic_json(self.rd/'checks/check.process.json', {'state': 'unknown'})
        with self.assertRaises(ValidationError): self.prepare()

    def test_uncertain_stop_does_not_create_continuation(self):
        self.state['tasks'][1]['thread_id'] = 'worker'; self.save()
        self.backend.uncertain_stops.add('worker')
        with self.assertRaises(ValidationError): self.prepare()
        self.assertEqual(len(list(self.rd.parent.glob('resume-*'))), 0)

    def test_concurrent_controllers_and_other_runs_block(self):
        with lock(self.repo/'.pipeline/project.lock'):
            with self.assertRaises(ValidationError): self.prepare()
        with lock(self.rd/'control.lock'):
            with self.assertRaises(ValidationError): self.prepare()
        other = self.rd.parent/'other'
        atomic_json(other/'state.json', {'status': 'running'})
        with self.assertRaises(ValidationError): self.prepare()

    def test_missing_or_wrong_review_rejected(self):
        path = self.rd/'validated/one-1-review.json'
        report = load_json(path); report['commit'] = self.state['base_commit']
        atomic_json(path, report)
        with self.assertRaises(ValidationError): self.prepare()
        path.unlink()
        with self.assertRaises(OSError): self.prepare()

    def test_unaccepted_branch_tip_rejected(self):
        self.git('commit', '--allow-empty', '-qm', 'unreviewed')
        self.git('update-ref', 'refs/heads/' + self.state['integration_branch'], self.git('rev-parse', 'HEAD'))
        with self.assertRaises(ValidationError): self.prepare()

    def test_source_scope_change_and_checkpoint_change_before_go_rejected(self):
        result = self.prepare()
        self.git('update-ref', 'refs/heads/' + self.state['integration_branch'], self.state['base_commit'])
        with self.assertRaises((ValidationError, RuntimeError)):
            pipeline.go(self.repo, result['run_id'], self.backend)
        self.git('update-ref', 'refs/heads/' + self.state['integration_branch'], self.commit)
        (self.rd/'spec.md').write_text('changed')
        with self.assertRaises(ValidationError): self.prepare()

    def test_new_limits_require_new_proposal(self):
        old = self.prepare()
        path = self.repo/'.bb/pipeline/settings.json'; settings = load_json(path)
        settings['limits']['max_spawns'] = 12; atomic_json(path, settings)
        with self.assertRaises(ValidationError): pipeline.go(self.repo, old['run_id'], self.backend)
        new = self.prepare()
        self.assertNotEqual(old['run_id'], new['run_id'])
        self.assertEqual(new['renewed_limits']['max_spawns'], 12)
        pipeline.go(self.repo, new['run_id'], self.backend)

    def test_crash_before_state_publication_is_recoverable(self):
        real = resume.atomic_json
        def fail(path, value):
            if Path(path).name == 'state.json' and Path(path).parent != self.rd:
                raise OSError('simulated interrupted write')
            real(path, value)
        with patch.object(resume, 'atomic_json', side_effect=fail):
            with self.assertRaises(OSError): self.prepare()
        result = self.prepare()
        self.assertEqual(load_json(Path(result['path'])/'state.json')['status'], 'clarifying')
        self.assertEqual(len(list(self.rd.parent.glob('resume-*'))), 1)

    def test_all_accepted_retry_and_chained_continuation(self):
        self.state['tasks'][1].update(status='accepted', attempt=1, commit=self.commit)
        self.save()
        atomic_json(self.rd/'validated/two-1-review.json', load_json(self.rd/'validated/one-1-review.json'))
        result = self.prepare(); pipeline.go(self.repo, result['run_id'], self.backend)
        target = Path(result['path']); state = load_json(target/'state.json')
        self.assertFalse(self.git('branch', '--list', state['integration_branch']))
        with patch.object(controller._Tick, 'finalize'):
            controller.tick(target, self.backend)
        state = load_json(target/'state.json')
        self.assertEqual(self.git('rev-parse', state['integration_branch']), self.commit)
        state['status'] = 'blocked'; atomic_json(target/'state.json', state)
        self.assertTrue(resume.prepare(self.repo, target.name, self.backend)['approval_required'])

    def test_crash_during_external_stop_quarantines_old_frozen_run(self):
        self.state['tasks'][1].update(thread_id='worker', status='building')
        self.state['status'] = 'running'; self.save()
        self.backend.threads['worker'] = {'active': True, 'status': 'active'}
        with patch.object(self.backend, 'stop', side_effect=OSError('simulated crash')):
            with self.assertRaises(OSError): self.prepare()
        durable = load_json(self.rd/'state.json')
        self.assertEqual(durable['status'], 'quarantined')
        self.assertEqual(durable['stop_unconfirmed'], ['worker'])
        with self.assertRaises(ValidationError): self.prepare()
        self.assertEqual(pipeline.stop(self.repo, self.rd.name, self.backend)['status'], 'stopped')
        self.assertTrue(self.prepare()['approval_required'])

    def test_no_accepted_work_uses_original_base(self):
        self.state['tasks'][0].update(status='failed', commit=None)
        self.git('branch', '-D', self.state['integration_branch'])
        self.save()
        result = self.prepare()
        self.assertEqual(result['checkpoint'], self.state['base_commit'])
        self.assertEqual(result['accepted_tasks'], [])

    def test_continuation_scope_edit_requires_new_request(self):
        result = self.prepare()
        (Path(result['path'])/'spec.md').write_text('unreviewed new scope')
        with self.assertRaises(ValidationError):
            pipeline.go(self.repo, result['run_id'], self.backend)

    def test_interrupted_approval_can_retry_without_duplicate_branch(self):
        result = self.prepare()
        with patch.object(pipeline.shutil, 'copytree', side_effect=OSError('interrupted freeze')):
            with self.assertRaises(OSError):
                pipeline.go(self.repo, result['run_id'], self.backend)
        self.assertEqual(load_json(Path(result['path'])/'state.json')['status'], 'clarifying')
        pipeline.go(self.repo, result['run_id'], self.backend)
        self.assertEqual(load_json(Path(result['path'])/'state.json')['status'], 'running')

    def test_verified_automatic_merge_and_tampered_merge_tree(self):
        manifest = load_json(self.rd/'tasks.json')
        manifest['tasks'][1]['dependencies'] = []
        self.state['tasks'][1]['dependencies'] = []
        atomic_json(self.rd/'tasks.json', manifest)
        approved = approval_hash(self.rd, self.state['settings'])
        self.state['approval_hash'] = approved
        atomic_json(self.rd/'approval.json', {'hash': approved})
        self.git('checkout', '--detach', self.state['base_commit'])
        (self.repo/'two').write_text('accepted two')
        self.git('add', 'two'); self.git('commit', '-qm', 'accepted two')
        second = self.git('rev-parse', 'HEAD')
        self.git('merge', '--no-edit', self.commit)
        merged = self.git('rev-parse', 'HEAD')
        self.git('update-ref', 'refs/heads/' + self.state['integration_branch'], merged)
        self.state['tasks'][1].update(status='accepted', attempt=1, commit=second)
        self.save()
        report = load_json(self.rd/'validated/one-1-review.json'); report['commit'] = second
        atomic_json(self.rd/'validated/two-1-review.json', report)
        self.assertEqual(self.prepare()['checkpoint'], merged)
        (self.repo/'unreviewed').write_text('extra content in merge tree')
        self.git('add', 'unreviewed'); self.git('commit', '--amend', '--no-edit')
        self.git('update-ref', 'refs/heads/' + self.state['integration_branch'], self.git('rev-parse', 'HEAD'))
        with self.assertRaises(ValidationError): self.prepare()

    def test_approval_is_git_read_only_and_first_tick_checks_branch(self):
        proposal = self.prepare()
        target = Path(proposal['path'])
        pipeline.go(self.repo, target.name, self.backend)
        branch = load_json(target/'state.json')['integration_branch']
        self.assertFalse(self.git('branch', '--list', branch))
        self.git('branch', branch, self.state['base_commit'])
        state = controller.tick(target, self.backend)
        self.assertEqual(state['status'], 'blocked')
        self.assertEqual(state['spawns'], 0)
        self.assertEqual(self.git('rev-parse', branch), self.state['base_commit'])

    def test_reused_clarifier_is_never_stopped(self):
        self.state['clarify_thread_id'] = 'other'
        self.backend.threads['other'] = {'active': True, 'status': 'active'}
        self.save()
        with self.assertRaises(ValidationError):
            self.prepare()
        self.assertNotIn(('stop', 'other'), self.backend.calls)

    def test_cli_routes_to_current_resume(self):
        with patch('resume.prepare', return_value={'status': 'clarifying'}) as prepare:
            self.assertEqual(pipeline.main(['--repo', str(self.repo), 'resume', self.rd.name]), 0)
        prepare.assert_called_once_with(self.repo, self.rd.name)


if __name__ == '__main__':
    unittest.main()
