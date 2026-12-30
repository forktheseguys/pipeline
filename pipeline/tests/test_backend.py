import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pipeline
from backend import FakeBackend, RoamBackend, default_backend
from common import ValidationError

SETTINGS = {'project_id': 'roam', 'full_access_workers': True,
            'roles': {'build': {'provider': 'codex', 'model': 'm', 'reasoning': 'high'}}}


class RoamBackendTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name); self.seen = []; self.answers = {}
        self.backend = RoamBackend(self.dir, timeout=60)
        self.live = True; self.addCleanup(setattr, self, 'live', False)

    def serve(self, **answers):
        def loop():
            while self.live:
                for path in self.dir.glob('req-*.json'):
                    request = json.loads(path.read_text()); path.unlink(); self.seen.append(request)
                    (self.dir/f"res-{request['id']}.json").write_text(json.dumps(answers[request['op']]))
                time.sleep(0.01)
        threading.Thread(target=loop, daemon=True).start()

    def test_spawn_passes_the_chosen_model_and_folder(self):
        self.serve(spawn={'value': {'name': 'worker'}})
        prompt = self.dir/'prompt.md'; prompt.write_text('do it')
        self.assertEqual(self.backend.spawn('build', SETTINGS, '/w', prompt, 'title'), 'worker')
        sent = self.seen[0]
        self.assertEqual((sent['provider'], sent['model'], sent['thinking'], sent['folder'], sent['task']),
                         ('OpenAI Codex', 'm', 'high', '/w', 'do it'))

    def test_full_access_needs_the_existing_opt_in(self):
        with self.assertRaisesRegex(RuntimeError, 'opted in'):
            self.backend.spawn('build', dict(SETTINGS, full_access_workers=False), '/w', '/p', 't')
        self.serve(models={'value': {'OpenAI Codex': {'models': ['m']}}})
        self.backend.validate_roles(SETTINGS)
        with self.assertRaises(ValueError): self.backend.validate_roles(dict(SETTINGS, full_access_workers=False))

    def test_lifecycle_and_failures(self):
        cases = [('working', '', True, None), ('idle', '', False, None), ('stopped', '', False, None),
                 ('surprise', '', True, None), ('failed', 'Failed: error. 429 rate limit', False, 'provider_limit'),
                 ('failed', 'context window exceeded', False, 'context_exhausted'), ('failed', 'service unavailable', False, 'infrastructure')]
        for state, text, active, failure in cases:
            with self.subTest(state), patch.object(self.backend, '_ask', return_value={
                    'name': 'w', 'state': state, 'text': text, 'model': {'provider': 'Anthropic', 'model': 'c'}}):
                info = self.backend.inspect('w')
                self.assertEqual((info['active'], info['failure_class'], info['provider'], info['model']),
                                 (active, failure, 'claude-code', 'c'))

    def test_stop_waits_until_the_worker_is_seen_stopped(self):
        # Roam ends a busy tool call a moment after it accepts the stop.
        for states, confirmed in ((['working', 'working', 'stopped'], True), (['working'], False)):
            seen = iter(states)
            last = states[-1]
            def ask(op, **_):
                return {} if op == 'stop' else {'name': 'w', 'state': next(seen, last), 'model': None}
            with self.subTest(states), patch.object(self.backend, '_ask', side_effect=ask) as asked:
                self.backend.stop_wait, self.backend.stop_poll = 30 if confirmed else 0.3, 0.01
                self.assertIs(self.backend.stop('w'), confirmed)
                self.assertEqual([c.args[0] for c in asked.call_args_list].count('stop'), 1)

    def test_refusal_and_missing_bridge_are_told_apart(self):
        self.backend.timeout = 0.3
        with self.assertRaisesRegex(RuntimeError, 'was not started'): self.backend.tell('main', 'hi')
        def take():
            while not (found := list(self.dir.glob('req-*'))): time.sleep(0.01)
            found[0].unlink()
        self.backend.timeout = 3; threading.Thread(target=take, daemon=True).start()
        with self.assertRaisesRegex(RuntimeError, 'unknown'): self.backend.tell('main', 'hi')
        self.backend.timeout = 60; self.serve(stop={'error': 'gone'}, show={'error': 'gone'})
        self.assertFalse(self.backend.stop('w'))

    def test_a_failed_worker_says_which_limit_it_hit(self):
        for text, kind in (('Model "abc" is unavailable', 'unavailable'), ('Quota exceeded', 'quota'),
                           ('rate limit reached', 'rate'), ('usage limit', 'unknown')):
            with self.subTest(text), patch.object(self.backend, '_ask', return_value={'name': 'w', 'state': 'failed', 'text': text}):
                info = self.backend.inspect('w')
                self.assertEqual((info['failure_class'], info['limit_kind']), ('provider_limit', kind))

    def test_stop_looks_at_a_worker_that_refused_the_stop(self):
        def ask(op, **_):
            if op == 'stop': raise RuntimeError('already ended')
            return {'name': 'w', 'state': 'idle'}
        with patch.object(self.backend, '_ask', side_effect=ask):
            self.assertTrue(self.backend.stop('w'))

    def test_only_the_bridge_starts_workers_and_only_in_our_checkouts(self):
        with patch.dict(os.environ, clear=True):
            with self.assertRaisesRegex(RuntimeError, 'roam_bridge.js'): default_backend()
            os.environ['PIPELINE_ROAM_BRIDGE'] = str(self.dir)
            self.assertIsInstance(default_backend(), RoamBackend)
            self.assertEqual(pipeline.settings_for(self.dir)['project_id'], 'roam')
            (self.dir/'.pipeline').mkdir(); (self.dir/'.pipeline/project.json').write_text('{"project_id":"proj_x"}')
            with self.assertRaises(ValidationError): pipeline.settings_for(self.dir)

    def test_full_access_is_for_the_named_checkout_only(self):
        with tempfile.TemporaryDirectory() as other, patch.dict(os.environ, PIPELINE_FULL_ACCESS_ROOT=str(self.dir.resolve())):
            self.assertTrue(pipeline.settings_for(self.dir)['full_access_workers'])
            self.assertNotIn('full_access_workers', pipeline.settings_for(other))
            # A settings file cannot opt in.
            shipped = json.loads(pipeline.SETTINGS.read_text())
            (self.dir/'settings.json').write_text(json.dumps(dict(shipped, full_access_workers=True)))
            with patch.object(pipeline, 'SETTINGS', self.dir/'settings.json'):
                self.assertNotIn('full_access_workers', pipeline.settings_for(other))

    def test_fake(self):
        fake = FakeBackend(); tid = fake.spawn('build', SETTINGS, '/w', '/p', 'a')
        self.assertTrue(fake.inspect(tid)['active'])
        fake.uncertain_stops.add(tid)
        self.assertFalse(fake.stop(tid))
        fake.uncertain_stops.clear()
        self.assertTrue(fake.stop(tid))


if __name__ == '__main__': unittest.main()
