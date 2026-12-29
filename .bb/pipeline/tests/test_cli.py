import json
import os
from unittest.mock import patch
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import pipeline
from backend import FakeBackend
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
        (self.repo/'.bb/pipeline').mkdir(parents=True)
        fixture_settings=load_json(pipeline.HERE/'settings.json')
        for key in ('state_root','control_project_id','control_environment_id'): fixture_settings.pop(key,None)
        atomic_json(self.repo/'.bb/pipeline/settings.json',fixture_settings)
        self.backend=FakeBackend()
    def tearDown(self): self.tmp.cleanup()
    def prepared(self):
        result=pipeline.request(self.repo,'tiny task',self.backend,launch=False)
        rd=Path(result['path']); (rd/'spec.md').write_text('Make x')
        atomic_json(rd/'tasks.json',{'tasks':[{'id':'one','goal':'x','acceptance':'x exists','dependencies':[],
            'expected_files':['x'],'lint':['true'],'tests':['true'],'check':['true']}],'integration_checks':[['true']]})
        return rd
    def test_shared_roles_and_legacy_fable_before_approval(self):
        path = self.repo/'.bb/pipeline/settings.json'
        settings = load_json(path)
        for role in ('clarify', 'summary'):
            settings['roles'][role]['model'] = 'claude-fable-5-1'
        settings['roles']['review']['model'] = 'claude-haiku-5-5'
        atomic_json(path, settings)
        resolved = pipeline.settings_for(self.repo)['roles']
        self.assertEqual(resolved['clarify']['model'], 'claude-sonnet-5-5')
        self.assertEqual(resolved['review']['model'], 'claude-opus-5-5')
        self.assertEqual(resolved['summary']['model'], 'claude-haiku-5-5')
        self.assertEqual(resolved['build'], settings['roles']['build'])
        self.assertEqual(load_json(path), settings)

    def test_new_fallback_after_planning_requires_fresh_approval(self):
        rd = self.prepared()
        path = self.repo / '.bb/pipeline/settings.json'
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
                    os.environ['BB_THREAD_ID'] = parent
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
    def test_definitive_parent_rejection_only(self):
        rd = self.prepared()
        state = load_json(rd/'state.json')
        reason = 'ambiguous_spawn: bb command failed: Error: Failed to create thread: HTTP 400: Parent thread is invalid'
        task = dict(id='one',attempt=2,status='blocked',quarantined=True,thread_id=None,
                    reason=reason,spawn_intent=dict(role='review',at=100))
        state.update(status='quarantined',tasks=[task],approval_hash='approved',project_id='p',clarify_thread_id='a')
        atomic_json(rd/'state.json',state)
        parent = [dict(id='a',projectId='p',archivedAt=90000)]
        child = dict(parentThreadId='a',createdAt=1,title='build')
        self.assertFalse(pipeline.rejected_review(rd,state,task,self.backend))
        for kind in ('spawn_intent','spawn_result'):
            with (rd/'events.jsonl').open('a') as f:
                print(json.dumps(dict(event=kind,task='one',attempt=2,role='review',timestamp=100,
                                      run_id=rd.name,outcome='blocked',reason=reason)),file=f)
        self.assertFalse(pipeline.rejected_review(rd,state,dict(task,reason='timeout'),self.backend))
        for children in ([],[child]*200,[dict(child,createdAt=99000)],
                         [dict(child,title=f'Review · one · {rd.name} · 2')]):
            with patch.object(self.backend,'_call',create=True,side_effect=[parent,children]):
                self.assertEqual(pipeline.stop(self.repo,rd.name,self.backend)['status'],'quarantined')
        with patch.object(self.backend,'_call',create=True,side_effect=[parent,[child]]):
            with patch('checks.processes_stopped',return_value=False):
                self.assertEqual(pipeline.stop(self.repo,rd.name,self.backend)['status'],'quarantined')
        self.assertTrue(load_json(rd/'state.json')['tasks'][0]['spawn_intent'])
        with patch.object(self.backend,'_call',create=True,side_effect=[parent,[child]]):
            self.assertEqual(pipeline.stop(self.repo,rd.name,self.backend)['status'],'stopped')
        saved = load_json(rd/'state.json')['tasks'][0]
        self.assertFalse(saved['quarantined'])
        self.assertEqual(saved['rejected_spawn'],task['spawn_intent'])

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

class StateLocation(unittest.TestCase):
    def test_external_state_migration_and_resolution(self):
        with tempfile.TemporaryDirectory() as d:
            repo=Path(d)/'repo';old=repo/'.pipeline/runs/one';old.mkdir(parents=True);(old/'state.json').write_text('{}')
            target=Path(d)/'external'
            pipeline.ensure_state_root(repo,{'state_root':str(target)})
            self.assertTrue((repo/'.pipeline/runs').is_symlink())
            self.assertEqual(pipeline.get_run(repo,'one'),(target/'runs/one').resolve())
            self.assertTrue((target/'runs/one/state.json').exists())
            pipeline.ensure_state_root(repo,{'state_root':str(target)})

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

class GlobalSkill(unittest.TestCase):
    @patch.dict(os.environ, {'BB_PROJECT_ID':'proj_demo','BB_THREAD_ID':'thr_demo'})
    def test_clean_project_uses_shared_code_and_own_state(self):
        with tempfile.TemporaryDirectory(prefix='bb global ') as tmp:
            repo = Path(tmp).resolve()
            def git(*args):
                return subprocess.check_output(['git','-C',str(repo),*args],text=True).strip()
            git('init','-q')
            git('-c','user.name=Test','-c','user.email=test@example.invalid',
                'commit','--allow-empty','-qm','seed')
            backend = FakeBackend()
            rd = Path(pipeline.request(repo,'hello',backend)['path'])
            state = load_json(rd/'state.json')
            self.assertEqual(state['project_id'],'proj_demo')
            self.assertEqual(state['parent_thread_id'],'thr_demo')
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
            self.assertFalse((repo/'.bb').exists())
            self.assertEqual(git('status','--porcelain'),'')
            with patch.dict(os.environ, {'BB_PROJECT_ID':'proj_wrong'}):
                with self.assertRaises(ValidationError): pipeline.settings_for(repo)
            with patch('pipeline.command',return_value='{"id":"auto_test"}') as command:
                for _ in range(2): pipeline.install(repo,tick_only=True)
                command.assert_called_once()
                self.assertIn('proj_demo',command.call_args.args[0])
            self.assertIn(str(pipeline.HERE/'pipeline.py'),(repo/'.pipeline/tick-automation.py').read_text())
            self.assertEqual(git('status','--porcelain'),'')
