"""Accounting assertions use actual public go/tick and fake provider calls."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
sys.path[:0]=[str(Path(__file__).resolve().parent),str(Path(__file__).resolve().parents[1])]
import test_repair_continuation as continuation
import controller
import pipeline
import history
from common import load_json, atomic_json


class Replay(unittest.TestCase):
    setUp=continuation.Replay.setUp
    blocked=continuation.Replay.blocked
    prepare=continuation.Replay.prepare
    strategy=continuation.Replay.strategy

    def running(self,count=0):
        self.blocked(count)
        target=self.prepare(self.strategy() if count>=3 else None)
        pipeline.go(self.repo,target.name,self.backend)
        return target

    def test_launch_replay(self):
        target=self.running()
        controller.tick(target,self.backend)
        state=load_json(target/'state.json')
        self.assertEqual(len([c for c in self.backend.calls if c[0]=='spawn']),1)
        self.assertEqual(history.replay(self.repo,target)['confirmed_builds'],1)
        controller.tick(target,self.backend)
        self.assertEqual(len([c for c in self.backend.calls if c[0]=='spawn']),1)
        state=load_json(target/'state.json'); state['tasks'][0]['integration_intent']=True
        atomic_json(target/'state.json',state)
        controller.tick(target,self.backend)
        self.assertEqual(load_json(target/'state.json')['status'],'quarantined')
        self.assertEqual(len([c for c in self.backend.calls if c[0]=='spawn']),1)

    def test_stop_and_extend(self):
        target=self.running(13)
        controller.tick(target,self.backend)
        projection=history.replay(self.repo,target)
        self.assertFalse(projection['issues'],projection['issues'])
        self.assertEqual(projection['confirmed_builds'],14)
        tick=controller._Tick(target,self.backend,load_json(target/'state.json')['started_at'])
        task=tick.tasks[0]
        self.assertFalse(tick.recovery_gate(task))
        self.assertEqual(task['next_action'],'stop')
        self.assertEqual(tick.s['recovery_diagnostics']['decisions']['a'][0]['remaining'],0)

    def test_diagnostics(self):
        target=self.running()
        with patch.object(controller.checks,'preflight',side_effect=ValueError('preflight')):
            with patch.object(controller._Tick,'finalize'):
                controller.tick(target,self.backend)
        self.assertEqual(history.replay(self.repo,target)['confirmed_builds'],0)
        self.assertFalse([c for c in self.backend.calls if c[0]=='spawn'])
        state=load_json(target/'state.json'); state['tasks'][0].update(status='pending',attempt=2)
        atomic_json(target/'state.json',state)
        with patch.object(controller._Tick,'finalize'):
            controller.tick(target,self.backend)
        state=load_json(target/'state.json')
        self.assertEqual(state['tasks'][0]['next_action'],'quarantine')
        self.assertIsNone(state['recovery_diagnostics']['overall']['spawns']['value'])

    def test_confirmed_review_acceptance_and_summary(self):
        with patch.dict('os.environ',PIPELINE_PARENT_THREAD='thr_new'):
            target=self.running()
        state=controller.tick(target,self.backend)
        task=state['tasks'][0]; tree=Path(task['worktree'])
        (tree/'answer.txt').write_text('header\n42\n')
        pipeline.git(tree,'add','answer.txt'); pipeline.git(tree,'commit','-qm','answer')
        commit=pipeline.git(tree,'rev-parse','HEAD')
        atomic_json(task['report_path'],dict(status='done',files=['answer.txt'],
                    check_result='header passed',problem='',commit=commit))
        self.backend.finish(task['thread_id'])
        state=controller.tick(target,self.backend)
        task=state['tasks'][0]
        self.assertEqual(task['status'],'reviewing',task.get('reason'))
        atomic_json(task['report_path'],dict(status='accepted',files=['answer.txt'],
                    check_result='header passed',problem='',commit=commit))
        self.backend.finish(task['thread_id'])
        state=controller.tick(target,self.backend)
        self.assertEqual(state['tasks'][0]['status'],'accepted',state['tasks'][0].get('reason'))
        self.assertEqual(pipeline.git(self.repo,'rev-parse',state['integration_branch']),commit)
        d=state['recovery_diagnostics']['overall']
        self.assertEqual((d['confirmed_builds'],d['reviews'],d['accepted']),(1,1,1))
        self.assertEqual(d['spawns']['value'],3,history.replay(self.repo,target)['issues'])
        self.assertEqual([c[1] for c in self.backend.calls if c[0]=='spawn'],['build','review','summary'])
        self.assertEqual([c[-1] for c in self.backend.calls if c[0]=='spawn'],['thr_new']*3)

    def test_ambiguous_spawn_never_relaunched(self):
        target=self.running()
        with patch.object(self.backend,'spawn',side_effect=RuntimeError('unknown effect')):
            state=controller.tick(target,self.backend)
        self.assertEqual(state['status'],'quarantined')
        self.assertEqual(state['recovery_diagnostics']['overall']['confirmed_builds'],0)
        with patch.object(self.backend,'spawn') as spawn:
            controller.tick(target,self.backend)
        spawn.assert_not_called()

    def test_capacity_reserves_review_and_summary(self):
        target=self.running()
        for spawns,allowed in ((27,True),(28,False)):
            tick=controller._Tick(target,self.backend,load_json(target/'state.json')['started_at'])
            tick.s['spawns']=spawns
            self.assertEqual(tick.recovery_gate(tick.tasks[0]),allowed)

    def test_repeated_independent_findings_gate(self):
        target=self.running()
        state=load_json(target/'state.json'); plan=state['settings']['recovery_plan']
        for n in (1,2):
            base=dict(version=1,root_run=plan['root_run'],origin='a',source_run=target.name,
                      task='a',role='review',ordinal=n,thread_id='review-'+str(n))
            history.append(target,dict(base,phase='launch'))
            history.append(target,dict(base,phase='result',outcome='rejected',observation={
                'independent':True,'cases':[dict(criterion='K2',check='answer',path='answer.txt',
                    location='value',input='',expected='42',actual='41',outcome='failed')]}))
        tick=controller._Tick(target,self.backend,state['started_at'])
        self.assertFalse(tick.recovery_gate(tick.tasks[0]))
        self.assertEqual(tick.tasks[0]['next_action'],'change_strategy')
        self.assertTrue(tick.s['recovery_diagnostics']['decisions']['a'][0]['audit']['complete'])

    def test_existing_time_boundaries_on_opted_in_run(self):
        for boundary in ('lease','attempt','inactivity','deadline'):
            with self.subTest(boundary=boundary):
                if boundary != 'lease': self.setUp()
                target=self.running(); state=controller.tick(target,self.backend)
                task=state['tasks'][0]; limit=60*state['settings']['limits']['attempt_max_minutes']; now=state['started_at']+limit+200
                task.update(heartbeat=now,attempt_started_at=now,last_activity=now)
                if boundary=='lease':
                    task['heartbeat']=now-121
                    self.backend.threads[task['thread_id']]['model']=None  # A confirmed worker would go on.
                if boundary=='attempt': task['attempt_started_at']=now-limit
                if boundary=='inactivity':
                    task['last_activity']=now-600
                    # Preserve a stable watchdog observation across ticks.
                    import watchdog
                    from types import SimpleNamespace
                    watchdog.observe(SimpleNamespace(now=now-600,limits=state['settings']['limits'],
                        backend=self.backend,save=lambda:None),task,{})
                if boundary=='deadline': state['deadline']=now
                atomic_json(target/'state.json',state)
                state=controller.tick(target,self.backend,now=now)
                self.assertEqual(len([c for c in self.backend.calls if c[0]=='spawn' and c[1]=='build']),1)
                self.assertEqual(state['tasks'][0]['status'],'blocked')

    def test_active_history_tamper_blocks_integration(self):
        target=self.running(); state=controller.tick(target,self.backend)
        worker=state['tasks'][0]['thread_id']
        with (target/'recovery.jsonl').open('a') as stream: stream.write('{damaged')
        self.backend.finish(worker)
        with patch.object(controller.checks,'integrate') as integrate:
            state=controller.tick(target,self.backend)
        integrate.assert_not_called()
        self.assertEqual(state['status'],'quarantined')
        self.assertEqual(len([c for c in self.backend.calls if c[0]=='spawn']),1)
