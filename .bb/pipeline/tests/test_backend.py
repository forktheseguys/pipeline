import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend import BBBackend, FakeBackend

SETTINGS = {'project_id': 'p', 'roles': {r: {'provider': 'codex', 'model': 'm', 'reasoning': 'high'} for r in ('clarify','build','review','summary')}}

class BackendTests(unittest.TestCase):
    @patch('backend.subprocess.run')
    def test_explicit_fresh_spawn(self, run):
        run.return_value.returncode = 0
        run.return_value.stdout = json.dumps({'thread': {'id': 't'}})
        self.assertEqual(BBBackend().spawn('build', SETTINGS, Path('/tmp/w'), Path('/tmp/p'), 'title'), 't')
        args = run.call_args.args[0]
        for flag in ('--provider', '--model', '--reasoning-level', '--environment', '--prompt-file'):
            self.assertIn(flag, args)
        self.assertNotIn('--parent-thread', args)
        self.assertNotIn('--parent-self', args)
        self.assertNotIn('--source-thread', args)
        self.assertEqual(args[args.index('--permission-mode')+1], 'auto')
        self.assertEqual(args[args.index('--parent-notifications')+1], 'off')

    @patch('backend.subprocess.run')
    def test_catalog_validation(self, run):
        from types import SimpleNamespace
        def result(args, **kwargs):
            payload = ([{'id':'codex','available':True,'capabilities':{'permissionModes':['auto']}}]
                       if 'list' in args else [{'id':'m','supportedReasoningEfforts':[{'reasoningEffort':'high'}]}])
            return SimpleNamespace(returncode=0,stdout=json.dumps(payload),stderr='')
        run.side_effect=result
        BBBackend().validate_roles(SETTINGS)
        run.side_effect=lambda *a,**k: SimpleNamespace(returncode=0,stdout='[]',stderr='')
        with self.assertRaises(ValueError): BBBackend().validate_roles(SETTINGS)

    @patch('backend.subprocess.run')
    def test_stop_requires_no_background_or_queued_work(self, run):
        run.return_value.returncode = 0
        run.return_value.stdout = json.dumps({'thread': {'status':'idle','activeBackgroundAgentCount':1,'queuedMessageCount':0}})
        self.assertFalse(BBBackend().stop('t'))
        run.return_value.returncode = 0
        run.return_value.stdout = json.dumps({'thread': {'status':'idle','activeBackgroundAgentCount':0,'queuedMessageCount':0}})
        self.assertTrue(BBBackend().stop('t'))
        self.assertTrue(all('output' not in c.args[0] for c in run.call_args_list))

    def test_fake(self):
        b=FakeBackend(); tid=b.spawn('build', SETTINGS, Path('/tmp'), Path('/tmp/p'), 'a')
        self.assertTrue(b.inspect(tid)['active'])
        b.uncertain_stops.add(tid)
        self.assertFalse(b.stop(tid))
        b.uncertain_stops.clear()
        self.assertTrue(b.stop(tid))

class ParentSpawnTests(unittest.TestCase):
    @patch('backend.BBBackend._call', return_value={'id': 'child'})
    def test_queue_report_path(self, call):
        BBBackend().tell('thr_main', 'Read summary.md')
        call.assert_called_once_with('thread', 'tell', 'thr_main', 'Read summary.md', '--mode', 'queue')

    @patch('backend.BBBackend._call', return_value={'id': 'child'})
    def test_explicit_parent(self, call):
        BBBackend().spawn('build', SETTINGS, '/w', '/p', 'title', parent_thread='parent')
        args = call.call_args.args
        self.assertEqual(args[args.index('--parent-thread') + 1], 'parent')
        self.assertEqual(args[args.index('--parent-notifications') + 1], 'off')
        self.assertNotIn('--parent-self', args)
