"""Fresh reviewer slots retain the pin and never relaunch a builder."""
from pathlib import Path
import sys
import unittest
sys.path[:0]=[str(Path(__file__).resolve().parent),str(Path(__file__).resolve().parents[1])]
import test_repair_replay as replay
from test_repair_replay import Flow
import history


class Replay(Flow, unittest.TestCase):
    def test_replace_only(self):
        rd=self.running(); task,commit=self.finish_build(rd,42)
        old_tree=task['review_worktree']
        # A wrong-SHA rejection is an invalid report, not a defect finding.
        self.report(task,'rejected',self.base,'K2 expected 42 got 41')
        self.backend.finish(task['thread_id']); state=self.tick(rd); task=state['tasks'][0]
        self.assertEqual(task['status'],'reviewing',task.get('reason'))
        self.assertNotEqual(task['review_worktree'],old_tree)
        self.assertEqual(task['commit'],commit)
        self.report(task,'accepted',commit); self.backend.finish(task['thread_id'])
        state=self.finish_summary(rd,self.tick(rd))
        self.assertEqual(state['status'],'completed',state.get('reason'))
        d=history.diagnostics(history.replay(self.repo,rd))['overall']
        self.assertEqual((d['confirmed_builds'],d['reviews'],d['replacements']),(1,2,1))
        self.assertTrue((rd/'attempts/a/1/failure.json').is_file())

    def test_rejection_control(self):
        rd=self.running(); task,commit=self.finish_build(rd)
        self.backend.threads[task['thread_id']].update(active=False,failure_class='permission',error='permission required')
        state=self.tick(rd)
        self.assertEqual(state['tasks'][0]['status'],'blocked')
        self.assertEqual(len([c for c in self.backend.calls if c[0]=='spawn' and c[1]!='summary']),2)
        self.assertEqual(self.git(self.repo,'rev-parse',state['integration_branch']),self.base)

    def test_replacement_ceiling(self):
        replay.Replay.replay_reviewer_slot_ceiling(self)
