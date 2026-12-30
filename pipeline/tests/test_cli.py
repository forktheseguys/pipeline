import json
import os
from unittest.mock import patch
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import pipeline
from backend import FakeBackend
from support import use_settings
from common import load_json,atomic_json,ValidationError

class CLI(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.repo=Path(self.tmp.name)
        subprocess.run(['git','init','-q',str(self.repo)],check=True)
        for k,v in [('user.name','Test'),('user.email','test@example.invalid')]:
            subprocess.run(['git','-C',str(self.repo),'config',k,v],check=True)
        (self.repo/'seed').write_text('seed')
        subprocess.run(['git','-C',str(self.repo),'add','seed'],check=True)
        subprocess.run(['git','-C',str(self.repo),'commit','-qm','seed'],check=True)
        use_settings(self)
        self.backend=FakeBackend()
    def tearDown(self): self.tmp.cleanup()
    def prepared(self):
        result=pipeline.request(self.repo,'tiny task',self.backend,launch=False)
        rd=Path(result['path']); (rd/'spec.md').write_text('Make x')
        atomic_json(rd/'tasks.json',{'tasks':[{'id':'one','goal':'x','acceptance':'x exists','dependencies':[],
            'expected_files':['x'],'lint':['true'],'tests':['true'],'check':['true']}],'integration_checks':[['true']]})
        return rd
    def test_new_fallback_after_planning_requires_fresh_approval(self):
        rd = self.prepared()
        path = pipeline.SETTINGS
        settings = load_json(path)
        settings['fallbacks'] = {'review': settings['roles']['build']}
        atomic_json(path, settings)
        with self.assertRaisesRegex(ValidationError, 'fallbacks changed'):
            pipeline.go(self.repo, rd.name, self.backend)
        self.assertFalse((rd / 'approval.json').exists())

    def test_request_parent_set_and_unset(self):
        for parent in ('invoker', None):
            with self.subTest(parent=parent), patch.dict(os.environ, {}, clear=True):
                if parent:
                    os.environ['PIPELINE_PARENT_THREAD'] = parent
                result = pipeline.request(self.repo, 'task', self.backend)
                state = load_json(Path(result['path'])/'state.json')
                self.assertEqual(state['parent_thread_id'], parent)
                self.assertEqual(self.backend.calls[-1][-1], parent)
                self.assertEqual(self.backend.calls[-1][1], 'clarify')
                self.assertTrue(self.backend.calls[-1][-2].startswith('Clarification · '))

    def test_request_does_not_execute_without_go(self):
        rd=self.prepared(); self.assertEqual(load_json(rd/'state.json')['status'],'clarifying')
        self.assertFalse((rd/'approval.json').exists())
    def test_go_freezes_and_binds(self):
        rd=self.prepared(); result=pipeline.go(self.repo,rd.name,self.backend)
        self.assertEqual(result['status'],'running'); self.assertTrue((rd/'runtime/controller.py').exists())
        self.assertTrue(load_json(rd/'approval.json')['hash'])
        with self.assertRaises(ValidationError):pipeline.go(self.repo,rd.name,self.backend)
    def test_run_path_escape_rejected(self):
        with self.assertRaises(ValidationError): pipeline.get_run(self.repo,'../../../tmp')
    def test_permission_stall_reconciles_only_after_confirmed_stop(self):
        rd = self.prepared()
        state = load_json(rd/'state.json')
        task = dict(id='one', status='blocked', quarantined=True,
                    reason='permission_stall', thread_id='worker')
        state.update(status='quarantined', tasks=[task])
        atomic_json(rd/'state.json', state)
        with patch.object(self.backend, 'stop', side_effect=[False, True, True]):
            result = pipeline.stop(self.repo, rd.name, self.backend)
            self.assertEqual(result['unconfirmed'], ['worker'])
            self.assertTrue(load_json(rd/'state.json')['tasks'][0]['quarantined'])
            with patch('checks.processes_stopped', return_value=False):
                pipeline.stop(self.repo, rd.name, self.backend)
            self.assertTrue(load_json(rd/'state.json')['tasks'][0]['quarantined'])
            result = pipeline.stop(self.repo, rd.name, self.backend)
        self.assertEqual(result['status'], 'stopped')
        self.assertEqual(load_json(rd/'state.json')['tasks'][0],
                         dict(task, quarantined=False))

    def test_stop_preserves_other_quarantine_reasons(self):
        rd = self.prepared()
        state = load_json(rd/'state.json')
        task = dict(id='one', status='blocked', quarantined=True,
                    reason='cleanup_failed', thread_id='worker')
        state.update(status='quarantined', tasks=[task])
        atomic_json(rd/'state.json', state)
        with patch.object(self.backend, 'stop', return_value=True):
            pipeline.stop(self.repo, rd.name, self.backend)
        self.assertEqual(load_json(rd/'state.json')['tasks'], [task])

    def test_stop_confirms(self):
        rd=self.prepared(); self.assertEqual(pipeline.stop(self.repo,rd.name,self.backend)['status'],'stopped')

if __name__=='__main__':unittest.main()

class ApprovalAndQuarantine(CLI):
    def test_change_during_stop_requires_reapproval(self):
        rd=self.prepared(); state=load_json(rd/'state.json');state['clarify_thread_id']='clarifier';atomic_json(rd/'state.json',state)
        def stopping(tid):
            (rd/'spec.md').write_text('changed during stop');return True
        self.backend.stop=stopping
        with self.assertRaises(ValidationError):pipeline.go(self.repo,rd.name,self.backend)
        self.assertFalse((rd/'approval.json').exists())
    def test_unresolved_intent_survives_stop_and_blocks_new_run(self):
        rd=self.prepared(); state=load_json(rd/'state.json');state.update(status='quarantined',tasks=[{'id':'one','spawn_intent':{'role':'build'},'thread_id':None,'quarantined':True}]);atomic_json(rd/'state.json',state)
        result=pipeline.stop(self.repo,rd.name,self.backend)
        self.assertEqual(result['status'],'quarantined'); self.assertTrue(result['unconfirmed'])
        other=self.prepared()
        with self.assertRaises(ValidationError):pipeline.go(self.repo,other.name,self.backend)

class CheckQuarantine(CLI):
    def test_unknown_check_process_survives_stop_and_admission(self):
        rd=self.prepared();state=load_json(rd/'state.json');state['status']='quarantined';atomic_json(rd/'state.json',state)
        atomic_json(rd/'checks/unknown.process.json',{'state':'unknown','controller_owned':True})
        result=pipeline.stop(self.repo,rd.name,self.backend)
        self.assertEqual(result['status'],'quarantined')
        self.assertIn('unresolved:check-processes',result['unconfirmed'])
        other=self.prepared()
        with self.assertRaises(ValidationError):pipeline.go(self.repo,other.name,self.backend)
        # Even old metadata incorrectly marked stopped cannot bypass durable records.
        state['status']='stopped';atomic_json(rd/'state.json',state)
        with self.assertRaises(ValidationError):pipeline.go(self.repo,other.name,self.backend)

class CleanProject(unittest.TestCase):
    @patch.dict(os.environ, {'PIPELINE_PARENT_THREAD':'main'})
    def test_clean_project_uses_shared_code_and_own_state(self):
        with tempfile.TemporaryDirectory(prefix='pipe line ') as tmp:
            repo = Path(tmp).resolve()
            def git(*args):
                return subprocess.check_output(['git','-C',str(repo),*args],text=True).strip()
            git('init','-q')
            git('-c','user.name=Test','-c','user.email=test@example.invalid',
                'commit','--allow-empty','-qm','seed')
            backend = FakeBackend()
            rd = Path(pipeline.request(repo,'hello',backend)['path'])
            state = load_json(rd/'state.json')
            self.assertEqual(state['project_id'],'roam')
            self.assertEqual(state['parent_thread_id'],'main')
            self.assertEqual(rd.parent,repo/'.pipeline/runs')
            prompt = (rd/'clarify-prompt.md').read_text()
            for filename in ('SKILL.md','README.md','settings.json'):
                path = rd/'clarification'/filename
                self.assertIn(str(path),prompt)
                self.assertTrue(path.is_file())
            self.assertEqual((rd/'clarification/SKILL.md').read_bytes(),
                             (pipeline.SKILLS/'pipeline-clarify/SKILL.md').read_bytes())
            self.assertNotIn(str(pipeline.SKILLS),prompt)
            self.assertIn('in plain language', prompt)
            self.assertNotIn('Invite the user to approve', prompt)
            self.assertIn('independent replay', prompt)
            self.assertNotIn('/pipeline go', prompt)
            self.assertEqual(git('status','--porcelain'),'')
            atomic_json(repo/'.pipeline/project.json', {'project_id':'another'})
            with self.assertRaisesRegex(ValidationError, 'another app'): pipeline.settings_for(repo)
