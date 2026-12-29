import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pipeline
from backend import FakeBackend
from common import atomic_json, load_json, ValidationError


class TierCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve()
        local = load_json(pipeline.HERE/'settings.json')
        for k in ('state_root', 'control_project_id', 'control_environment_id', 'model_tiers'):
            local.pop(k, None)
        atomic_json(self.repo/'.bb/pipeline/settings.json', local)
        atomic_json(self.repo/'.pipeline/metrics.json', {})
        self.tiers = [dict(provider='codex', model=m) for m in ('first', 'second')]
        self.shared = self.repo/'shared'
        atomic_json(self.shared/'settings.json', dict(local, model_tiers=self.tiers))
        (self.shared/'README.md').write_text('guide')
        for p in (patch.object(pipeline, 'HERE', self.shared),
                  patch.object(pipeline, 'git', return_value=str(self.repo))):
            p.start()
            self.addCleanup(p.stop)
        self.backend = FakeBackend()

    def request(self):
        result = pipeline.request(self.repo, 'private task text', self.backend)
        self.rd = Path(result['path'])
        self.path = self.rd/'state.json'

    def limit_thread(self, tid):
        self.backend.finish(tid, 'error')
        self.backend.threads[tid]['failure_class'] = 'provider_limit'

    def poll(self):
        pipeline.poll_clarification(self.repo, self.rd, self.backend)

    def test_guide_freeze_and_descent(self):
        self.request()
        self.assertEqual(load_json(self.rd/'clarification/settings.json')['model_tiers'], self.tiers)
        self.assertNotIn('private task text', (self.rd/'clarify-prompt.md').read_text())
        self.limit_thread('fake-1')
        self.poll()
        self.assertEqual(self.backend.threads['fake-2']['model'], 'second')
        self.assertIn('"model": "second"', (self.rd/'events.jsonl').read_text())
        self.limit_thread('fake-2')
        self.poll()
        self.poll()
        self.assertEqual(len(self.backend.threads), 2)
        self.assertTrue(load_json(self.path)['clarify_exhausted'])
        shared = load_json(self.shared/'settings.json')
        shared['model_tiers'].reverse()
        atomic_json(self.shared/'settings.json', shared)
        with patch.object(pipeline, 'validate_manifest'):
            atomic_json(self.rd/'tasks.json', {})
            with self.assertRaisesRegex(ValidationError, 'model tiers'):
                pipeline.go(self.repo, self.rd.name, self.backend)
        self.assertFalse((self.rd/'approval.json').exists())

    def test_unknown_spawn_is_never_retried(self):
        self.request()
        self.limit_thread('fake-1')
        self.backend.spawn_error = RuntimeError('unknown')
        with self.assertRaises(RuntimeError):
            self.poll()
        self.poll()
        self.assertEqual(load_json(self.path)['status'], 'quarantined')
        self.assertEqual(sum(c[0]=='spawn' for c in self.backend.calls), 2)

    def test_active_and_reused_threads(self):
        self.request()
        self.limit_thread('fake-1')
        self.backend.threads['fake-1']['active'] = True
        self.poll()
        self.backend.threads['fake-1']['active'] = False
        atomic_json(self.path, dict(load_json(self.path), resume={'source_run_id':'source'}))
        self.poll()
        pipeline.stop(self.repo, self.rd.name, self.backend)
        self.assertEqual(len(self.backend.threads), 1)
        self.assertNotIn(('stop','fake-1'), self.backend.calls)

    def test_weekly_descent(self):
        record = pipeline.weekly(self.repo, self.backend)
        self.limit_thread(record['thread_id'])
        pipeline.reap_weekly(self.repo, self.backend)
        current = pipeline.weekly(self.repo, self.backend)
        self.assertEqual(self.backend.threads[current['thread_id']]['model'], 'second')
        self.limit_thread(current['thread_id'])
        pipeline.reap_weekly(self.repo, self.backend)
        self.assertEqual(pipeline.weekly(self.repo, self.backend)['status'], 'failed')
        self.assertEqual(len(self.backend.threads), 2)

    def test_attempt_limit(self):
        self.request()
        state = load_json(self.path)
        state['settings']['limits']['max_attempts'] = 1
        atomic_json(self.path, state)
        self.limit_thread('fake-1')
        self.poll()
        self.assertEqual(len(self.backend.threads), 1)

    def test_planner_recovery_registration_and_compact_notes(self):
        from backend import BBBackend
        backend = BBBackend()
        with patch.object(pipeline, 'install') as install, \
                patch.object(backend, 'validate_roles'), \
                patch.object(backend, 'select_role', return_value=dict(self.tiers[0], reasoning='high')), \
                patch.object(backend, 'spawn', return_value='first-planner'):
            pipeline.request(self.repo, 'prepare only', backend, launch=False)
            install.assert_not_called()
            result = pipeline.request(self.repo, 'large request ' * 5000, backend)
            install.assert_called_once_with(self.repo, tick_only=True)
        prompt = (Path(result['path']) / 'clarify-prompt.md').read_text()
        self.assertIn('planning.md', prompt)
        self.assertIn('request.md', prompt)
        self.assertNotIn('large request', prompt)
        self.assertLess(len(prompt), 2000)

    def test_unresolved_planner_cannot_be_approved(self):
        self.request()
        state = load_json(self.path)
        state.pop('clarify_thread_id')
        atomic_json(self.path, dict(state, clarify_spawn_intent=True))
        with self.assertRaisesRegex(ValidationError, 'unresolved planner'):
            pipeline.go(self.repo, self.rd.name, self.backend)
        self.assertFalse((self.rd / 'approval.json').exists())

    def test_timeout_does_not_stop_mismatched_weekly_thread(self):
        record = pipeline.weekly(self.repo, self.backend)
        tid = record['thread_id']
        self.backend.threads[tid]['model'] = 'another'
        path = next((self.repo / '.pipeline/weekly').glob('*.json'))
        atomic_json(path, dict(record, started_at=0))
        pipeline.reap_weekly(self.repo, self.backend)
        self.assertEqual(load_json(path)['status'], 'quarantined')
        self.assertNotIn(('stop', tid), self.backend.calls)
