"""Public continuation and review lifecycle with disposable Git and fake workers."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[1])]
from test_repair_replay import Flow
from common import load_json, atomic_json
import controller, pipeline, resume, history


class Verification(Flow, unittest.TestCase):
    def interrupted(self):
        path = self.repo / '.bb/pipeline/settings.json'
        settings = load_json(path)
        settings['limits']['max_attempts'] = 1
        atomic_json(path, settings)
        rd = self.running()
        task = self.tick(rd)['tasks'][0]
        tree = Path(task['worktree'])
        (tree/'answer.txt').write_text('header\n42\n')
        self.git(tree, 'commit', '-qam', 'candidate')
        commit = self.git(tree, 'rev-parse', 'HEAD')
        self.report(task, 'done', commit)
        self.backend.finish(task['thread_id'])

        def interrupted(tree, commands, folder, *args, **kwargs):
            record = folder/'child.process.json'
            atomic_json(record, dict(state='terminated', controller_owned=True, command=commands[0],
                                     returncode=-9, parent_died=True))
            return dict(passed=False, results=[dict(command=commands[0], passed=False,
                        process_record=str(record), returncode=-9)])
        with patch.object(controller.checks, 'run_checks', side_effect=interrupted):
            state = self.tick(rd)
        self.finish_summary(rd, state)
        return rd, commit

    def prepare_review(self, source):
        return Path(resume.prepare(self.repo, source.name, self.backend, incremental_repair=True,
                                   verify_only=['a','Test fresh reopen'])['path'])

    def test_exact_pin_without_build(self):
        source, commit = self.interrupted()
        rd = self.prepare_review(source)
        pipeline.go(self.repo, rd.name, self.backend)
        state = self.tick(rd)
        t = state['tasks'][0]
        self.assertEqual(t['status'], 'reviewing', t.get('reason'))
        self.assertIsNone(t['worktree'])
        self.assertEqual(t['commit'], commit)
        self.assertEqual(state['settings']['limits']['check_timeout_seconds'], 600)
        self.assertEqual(state['spawns'], 1)
        self.assertIn('Test fresh reopen', (rd/'prompts/a-1-review.md').read_text())
        self.report(t, 'accepted', commit)
        self.backend.finish(t['thread_id'])
        state = self.tick(rd)
        self.assertEqual(state['tasks'][0]['status'], 'accepted', state['tasks'][0].get('reason'))
        self.assertEqual(self.git(self.repo, 'rev-parse', state['integration_branch']), commit)
        projection = history.replay(self.repo, rd)
        self.assertEqual(projection['issues'], [])
        self.assertEqual(projection['confirmed_builds'], 1)

    def test_tampered_process_blocks_go(self):
        source, _ = self.interrupted()
        rd = self.prepare_review(source)
        p = source/'checks/a-1-pre-review/child.process.json'
        atomic_json(p, dict(load_json(p), parent_died=False))
        with self.assertRaises(ValueError):
            pipeline.go(self.repo, rd.name, self.backend)

    def test_rejection_never_builds(self):
        source, commit = self.interrupted()
        rd = self.prepare_review(source)
        pipeline.go(self.repo, rd.name, self.backend)
        t = self.tick(rd)['tasks'][0]
        state = self.reject(rd, t, commit)
        self.assertEqual(state['tasks'][0]['status'], 'blocked')
        self.assertEqual(self.git(self.repo, 'rev-parse', state['integration_branch']), self.base)
        self.assertNotIn('"role": "build"', (rd/'events.jsonl').read_text())

    def test_failed_checks_cannot_launch_review_or_build(self):
        source, _ = self.interrupted()
        rd = self.prepare_review(source)
        pipeline.go(self.repo, rd.name, self.backend)
        with patch.object(controller.checks, 'run_checks', return_value=dict(passed=False, results=[])):
            state = self.tick(rd)
        self.assertEqual(state['tasks'][0]['status'], 'blocked')
        self.assertFalse(state['tasks'][0]['check_evidence']['passed'])
        self.assertNotIn('"role": "review"', (rd/'events.jsonl').read_text())
        self.assertNotIn('"role": "build"', (rd/'events.jsonl').read_text())

    def test_rejected_review_is_ineligible(self):
        rd = self.running(budget=3)
        task, commit = self.finish_build(rd)
        self.finish_summary(rd, self.reject(rd, task, commit))
        with self.assertRaises(ValueError):
            self.prepare_review(rd)
