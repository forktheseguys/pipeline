"""Timeout recovery in disposable checkouts only."""
import os
import time
from pathlib import Path
import unittest
from unittest.mock import patch
from test_repair_replay import Flow, pipeline, controller, atomic_json, load_json
import checks, verification, resume


class ReviewTimeout(Flow, unittest.TestCase):
    def interrupted(self):
        rd = self.running()
        task, sha = self.finish_build(rd,42)
        self.assertEqual(task['attempt_started_at'],task['last_activity'])
        record = Path(task['review_worktree'])/'.pipeline-artifacts/checks/001-test.process.json'
        atomic_json(record,dict(state='running',controller_owned=False,worktree=task['review_worktree'],
                                command=task['tests'],pid=2000000001,pgid=2000000001,supervisor_pid=2000000002))
        state = load_json(rd/'state.json')
        state['tasks'][0]['attempt_started_at'] -= state['settings']['limits']['attempt_max_minutes']*60 + 100
        atomic_json(rd/'state.json',state)
        return rd, record, sha

    def test_dead_group_replaces_only_reviewer(self):
        rd, record, sha = self.interrupted()
        state = self.tick(rd)
        task = state['tasks'][0]
        self.assertEqual(task['status'],'reviewing',task.get('reason'))
        self.assertEqual(task['commit'],sha)
        self.assertEqual(task['attempt'],2)
        self.assertEqual(task['attempt_started_at'],task['last_activity'])
        self.assertEqual(load_json(record)['state'],'running')
        self.assertTrue(checks.processes_stopped(rd))
        self.assertEqual(self.tick(rd)['tasks'][0]['attempt'],2)

    def test_early_notes_do_not_lock_the_run(self):
        rd, record, sha = self.interrupted()
        atomic_json(record.parents[1]/'findings.json',{'version':1,'cases':[]})
        state = self.tick(rd); task = state['tasks'][0]
        self.assertEqual((state['status'],task['status'],task['attempt'],task['commit']),('running','reviewing',2,sha))

    def verdict(self, status, written):
        rd, record, sha = self.interrupted()
        task = load_json(rd/'state.json')['tasks'][0]
        self.report(task,status,sha)
        at = task['attempt_started_at'] + written
        os.utime(task['report_path'],(at,at))
        return self.tick(rd), sha

    def test_verdict_written_in_time_counts(self):
        state, sha = self.verdict('accepted',60)
        self.assertEqual((state['tasks'][0]['status'],state['tasks'][0]['attempt']),('accepted',1))

    def test_rejection_written_in_time_goes_to_repair(self):
        state, sha = self.verdict('rejected',60); task = state['tasks'][0]
        self.assertEqual(state['status'],'running',task.get('reason'))
        self.assertFalse(task.get('quarantined'))
        self.assertIn('review_reported_failure',str(task.get('feedback')))

    def test_late_verdict_is_reviewed_afresh(self):
        limit = 60*load_json(pipeline.SETTINGS)['limits']['attempt_max_minutes']
        state, sha = self.verdict('accepted',limit+50); task = state['tasks'][0]
        self.assertEqual((state['status'],task['status'],task['attempt']),('running','reviewing',2))

    def test_legacy_recovery(self):
        rd, record, sha = self.interrupted()
        with patch.object(checks,'interrupted_review_process',return_value=False):
            with patch.object(controller._Tick,'replace_reviewer',side_effect=AssertionError):
                # Exercise the original failure path bypassing reviewer replacement.
                tick = controller._Tick(rd,self.backend,time.time())
                tick.fail(tick.tasks[0],'attempt_timeout',terminal=True)
        state = load_json(rd/'state.json')
        state['status']='quarantined'
        atomic_json(rd/'state.json',state)
        before = (rd/'state.json').read_bytes()
        def verify(apply=False):
            return verification.reconcile_review(self.repo,rd.name,self.backend,apply=apply)
        with patch.object(checks,'interrupted_review_process',return_value=False):
            with self.assertRaises(ValueError): verify(True)
        self.assertEqual(verify()['status'],'verified')
        self.assertEqual(before,(rd/'state.json').read_bytes())
        self.assertEqual(verify(True)['status'],'blocked')
        target = Path(resume.prepare(self.repo,rd.name,self.backend,incremental_repair=True,
                                     verify_only=['a','Check the answer'])['path'])
        pipeline.go(self.repo,target.name,self.backend)
        state = self.tick(target)
        self.assertEqual(state['tasks'][0]['status'],'reviewing')
        self.assertEqual(state['tasks'][0]['commit'],sha)
        self.assertEqual(state['spawns'],1)
        atomic_json(record,dict(load_json(record),pid=os.getpid()))
        self.assertFalse(checks.processes_stopped(rd))

    def test_live_or_ambiguous_pid_blocks(self):
        r=dict(state='running',controller_owned=False,supervisor_pid=os.getpid(),pid=42,pgid=42)
        self.assertFalse(checks.interrupted_review_process(r))
        self.assertFalse(checks.interrupted_review_process(dict(r,pid=-1)))
        with patch('os.kill',side_effect=ProcessLookupError), patch('os.killpg',return_value=None):
            self.assertFalse(checks.interrupted_review_process(r))

    def test_wait_for_cleanup_across_ticks_without_second_stop(self):
        rd, record, sha = self.interrupted()
        with patch.object(checks,'interrupted_review_process',return_value=False):
            waiting = self.tick(rd)
            self.assertEqual(waiting['status'],'running')
            self.assertIn('review_drain',waiting['tasks'][0])
            self.assertEqual(waiting['spawns'],2)
        with patch.object(self.backend,'stop',side_effect=AssertionError):
            resumed = self.tick(rd)
        task = resumed['tasks'][0]
        self.assertNotIn('review_drain',task)
        self.assertEqual((task['status'],task['commit'],resumed['spawns']),('reviewing',sha,3))

    def test_unconfirmed_cleanup_has_a_deadline(self):
        rd, record, sha = self.interrupted()
        with patch.object(checks,'interrupted_review_process',return_value=False):
            waiting = self.tick(rd)
            end = waiting['tasks'][0]['review_drain']['until']
            state = controller.tick(rd,self.backend,now=end+1)
        self.assertEqual(state['status'],'quarantined')
        self.assertEqual(state['spawns'],2)

    def test_rejected_verification_supplies_latest_seed_and_replays(self):
        rd, record, sha = self.interrupted()
        tick = controller._Tick(rd,self.backend,time.time())
        with patch.object(checks,'interrupted_review_process',return_value=False):
            tick.fail(tick.tasks[0],'attempt_timeout',terminal=True)
        state = load_json(rd/'state.json')
        state['status']='quarantined'
        atomic_json(rd/'state.json',state)
        verification.reconcile_review(self.repo,rd.name,self.backend,apply=True)
        target = Path(resume.prepare(self.repo,rd.name,self.backend,incremental_repair=True,
                                     verify_only=['a','Check the answer'])['path'])
        pipeline.go(self.repo,target.name,self.backend)
        reviewer = self.tick(target)['tasks'][0]
        replay = [{'input':'42','expected':'43'}]
        atomic_json(Path(reviewer['review_worktree'])/'.pipeline-artifacts/replays.json',replay)
        self.finish_summary(target,self.reject(target,reviewer,sha))
        self.assertFalse((rd/'attempts/a/1/candidate-receipt.json').exists())
        successor = self.successor(target)
        next_task = self.tick(successor)['tasks'][0]
        self.assertEqual(next_task['status'],'building',next_task.get('reason'))
        self.assertEqual(next_task['repair_seed']['binding']['candidate'],sha)
        tree = Path(next_task['worktree'])
        self.assertEqual(self.git(tree,'write-tree'),self.git(tree,'rev-parse',sha+'^{tree}'))
        self.assertEqual(load_json(next(tree.glob('.pipeline-artifacts/inputs-*/replays.json'))),replay)
        atomic_json(target/'attempts/a/1/failure.json',{})
        with self.assertRaises((ValueError, KeyError)):
            controller._Tick(successor,self.backend,time.time()).candidate_receipt(next_task)
