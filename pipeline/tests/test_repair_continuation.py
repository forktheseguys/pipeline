"""Opt-in continuation replay using disposable Git and FakeBackend only."""
from pathlib import Path
import sys
import copy
import unittest
from unittest.mock import patch
sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1])]
import test_repair_history
import resume
import pipeline
import controller
import history
from common import load_json, atomic_json, ValidationError, event


class Replay(unittest.TestCase):
    setUp = test_repair_history.Replay.setUp

    def blocked(self, count=0):
        state = load_json(self.rd/'state.json')
        state.update(status='blocked', spawns=count)
        state['tasks'][0].update(status='blocked', attempt=count)
        for n in range(1,count+1):
            event(self.rd,event='spawn_result',task='a',role='build',attempt=n,
                  thread_id='legacy-'+str(n),outcome='started')
        atomic_json(self.rd/'state.json',state)

    def prepare(self, strategy=None, enabled=True):
        tasks = None
        if strategy:
            proposal = load_json(self.rd/'tasks.json')
            proposal['repair_strategy'] = {'a': strategy}
            tasks = self.repo/'proposal.json'; atomic_json(tasks,proposal)
        return Path(resume.prepare(self.repo,self.rd.name,self.backend,tasks=tasks,
                                  incremental_repair=enabled)['path'])

    def strategy(self, **kw):
        return dict(approach='Preserve parser and isolate numeric conversion',
                    regressions=['K2'],extra_builds=1,start='checkpoint',**kw)

    def test_strategy_and_scope(self):
        self.blocked(13)
        with self.assertRaises(ValidationError): self.prepare()
        for extra in (True,-1,4,0):
            strategy=self.strategy(); strategy['extra_builds']=extra
            with self.assertRaises(ValidationError): self.prepare(strategy)
        target=self.prepare(self.strategy())
        plan=load_json(target/'state.json')['settings']['recovery_plan']
        self.assertEqual(plan['grants'][0]['baseline'],13)
        self.assertEqual(plan['grants'][0]['extra_builds'],1)
        pipeline.go(self.repo,target.name,self.backend)
        tick=controller._Tick(target,self.backend,load_json(target/'state.json')['started_at'])
        self.assertTrue(tick.recovery_gate(tick.tasks[0]))
        self.assertEqual(tick.s['recovery_diagnostics']['decisions']['a'][0]['remaining'],1)
        old=load_json(self.rd/'tasks.json'); state=load_json(self.rd/'state.json')
        for key,value in [('expected_files',['outside']),('check',['false']),('acceptance','changed')]:
            proposal=copy.deepcopy(old); proposal['tasks'][0][key]=value
            with self.assertRaises(ValidationError): resume.correction(old,proposal,state)
        proposal=copy.deepcopy(old); proposal['tasks'][0]['id']='renamed'
        self.assertEqual(resume.correction(old,proposal,state),proposal)
        old['tasks'][0]['expected_files']=['answer.txt','second.txt']
        proposal=copy.deepcopy(old)
        proposal['tasks']=[dict(old['tasks'][0],id='left',expected_files=['answer.txt']),
                           dict(old['tasks'][0],id='right',expected_files=['second.txt'])]
        self.assertEqual(resume.correction(old,proposal,state),proposal)
        self.assertEqual(history._mapping(old['tasks'],proposal['tasks'],{'a':['a']}),
                         {'left':['a'],'right':['a']})

    def test_freeze_and_rollback(self):
        self.blocked()
        target=self.prepare()
        self.assertEqual(target,self.prepare())
        changed=self.prepare(self.strategy())
        self.assertNotEqual(target,changed)
        (target/'spec.md').write_text('tamper')
        with self.assertRaises(ValidationError): pipeline.go(self.repo,target.name,self.backend)
        pipeline.go(self.repo,changed.name,self.backend)
        state=load_json(changed/'state.json'); state['status']='blocked'; atomic_json(changed/'state.json',state)
        (target/'spec.md').write_text((self.rd/'spec.md').read_text())
        with self.assertRaises(ValidationError): pipeline.go(self.repo,target.name,self.backend)
        rollback=Path(resume.prepare(self.repo,changed.name,self.backend,incremental_repair=False)['path'])
        plan=load_json(rollback/'state.json')['settings']['recovery_plan']
        self.assertFalse(plan['enabled']); self.assertEqual(len(plan['grants']),1)

    def test_coordinator(self):
        self.blocked()
        state=load_json(self.rd/'state.json'); state['parent_thread_id']='thr_old'
        atomic_json(self.rd/'state.json',state)
        target=self.prepare()
        with patch.dict('os.environ',PIPELINE_PARENT_THREAD='thr_new'):
            pipeline.go(self.repo,target.name,self.backend)
        controller.tick(target,self.backend)
        calls=[c for c in self.backend.calls if c[0]=='spawn']
        self.assertEqual(len(calls),1)
        self.assertEqual(calls[0][-1],'thr_new')
        state=load_json(target/'state.json')
        self.assertIsNone(state['clarify_thread_id'])
        tick=controller._Tick(target,self.backend,state['started_at'])
        tick.s['status']='blocked'; tick.handoff(); tick.handoff()
        self.assertEqual(len([c for c in self.backend.calls if c[0]=='tell' and c[1]=='thr_new']),1)
        self.assertFalse(any(c[:2]==('inspect','thr_new') for c in self.backend.calls))

    def test_cli_and_default(self):
        self.blocked()
        with patch('resume.prepare',return_value={}) as prepare:
            self.assertEqual(pipeline.main(['--repo',str(self.repo),'resume',self.rd.name,
                    '--incremental-repair','--tasks','proposal.json']),0)
        prepare.assert_called_once_with(self.repo,self.rd.name,tasks=Path('proposal.json'),incremental_repair=True)
        target=Path(resume.prepare(self.repo,self.rd.name,self.backend)['path'])
        self.assertNotIn('recovery_plan',load_json(target/'state.json')['settings'])
        with patch.dict('os.environ',PIPELINE_PARENT_THREAD=''):
            pipeline.go(self.repo,target.name,self.backend)
        self.assertEqual(load_json(target/'state.json')['execution_parent_thread_id'],
                         load_json(self.rd/'state.json').get('parent_thread_id'))

    def test_source_evidence_changed_before_go(self):
        self.blocked()
        target=self.prepare()
        event(self.rd,event='spawn_result',task='a',role='build',attempt=1,
              thread_id='late-observation',outcome='started')
        with self.assertRaises(ValidationError): pipeline.go(self.repo,target.name,self.backend)
        self.assertFalse([c for c in self.backend.calls if c[0]=='spawn'])
