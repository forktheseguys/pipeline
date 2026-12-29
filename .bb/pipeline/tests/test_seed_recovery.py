"""Public path regressions for a rejected candidate staged on the accepted base."""
from test_repair_replay import Flow, unittest, Path, load_json, atomic_json, pipeline, controller, patch
import repair_policy


class SeedRecovery(Flow, unittest.TestCase):
    def failed_seed(self, change=None, legacy=False):
        rd = self.running()
        task, commit = self.finish_build(rd)
        atomic_json(Path(task['review_worktree'])/'.pipeline-artifacts/replays.json',
                    [{'input':41,'expected':42}])
        self.reject(rd, task, commit)
        task = self.tick(rd)['tasks'][0]
        self.assertEqual(task['repair_seed']['binding']['candidate'], commit)
        instructions = load_json(next(Path(task['worktree']).glob('.pipeline-artifacts/inputs-*/instructions.json')))
        self.assertEqual(load_json(instructions['replay_data_path']), [{'input':41,'expected':42}])
        if change:
            change(Path(task['worktree']))
        self.report(task, 'failed', self.base, 'missing replay')
        self.backend.finish(task['thread_id'])
        if legacy:
            with patch.object(controller._Tick, 'preserve_candidate',
                              side_effect=ValueError('Worker checkout is dirty')):
                return rd, self.tick(rd)
        return rd, self.tick(rd)

    def test_unchanged_seed_stops_without_another_build(self):
        rd, state = self.failed_seed()
        self.assertEqual(state['tasks'][0]['status'], 'blocked')
        self.assertFalse(state['tasks'][0].get('quarantined'))
        self.assertIn('missing replay', state['tasks'][0]['reason'])
        self.assertEqual(len(self.receipts(rd)), 1)
        self.assertEqual(len([c for c in self.backend.calls if c[0]=='spawn' and c[1]=='build']), 2)

    def test_modified_seed_quarantines(self):
        _, state = self.failed_seed(lambda tree: (tree/'answer.txt').write_text('changed'))
        self.assertEqual(state['status'], 'quarantined')

    def test_reconcile_requires_exact_seed_and_idle_worker(self):
        rd, state = self.failed_seed(legacy=True)
        self.assertEqual(state['status'], 'quarantined')
        task = state['tasks'][0]
        before = (rd/'state.json').read_bytes()
        def verify(apply=False):
            return pipeline.reconcile_seed(self.repo, rd.name, self.backend, apply=apply)
        self.assertEqual(verify()['status'], 'verified')
        with patch.object(self.backend,'inspect',return_value={'active':True}):
            with self.assertRaises(ValueError): verify(True)
        tree = Path(task['worktree'])
        (tree/'unexpected').write_text('new')
        with self.assertRaises(ValueError): verify(True)
        (tree/'unexpected').unlink()
        self.assertEqual(before, (rd/'state.json').read_bytes())
        self.assertEqual(verify(True)['status'], 'blocked')
        self.assertTrue(tree.exists())
        self.assertEqual(load_json(rd/'state.json')['spawns'], state['spawns'])
        self.assertEqual(len(self.receipts(rd)), 1)


class Routing(unittest.TestCase):
    def test_only_named_unknown_waits_for_same_origin_successor(self):
        item = dict(criterion='wire',check='tick',path='main.py',location='run',
                    input='1',expected='1',actual='missing',outcome='unknown')
        key = repair_policy.fingerprint(item)
        plan = dict(origins={'a':['a'],'b':['a']}, finding_owners={key:'b'})
        tasks = [dict(id='b',status='pending',dependencies=['a'])]
        def check(task):
            return repair_policy.checkpoint_matrix([dict(cases=[item],independent=True)],
                                                    task, tasks, plan)['outstanding']
        self.assertEqual(check('a'), [])
        self.assertEqual(check('b'), [key])
        plan['origins']['b'] = ['b']
        self.assertEqual(check('a'), [key])
        plan['origins']['b'] = ['a']
        item['outcome'] = 'failed'
        self.assertEqual(check('a'), [key])


class SplitCheckpoint(Flow, unittest.TestCase):
    def test_followup_uses_accepted_base_instead_of_rejected_sibling(self):
        self.blocked(self.rd)
        rd = Path(pipeline.request(self.repo, 'split', self.backend, launch=False)['path'])
        (rd/'spec.md').write_text('Two checkpoints')
        original = dict(self.manifest['tasks'][0],expected_files=['answer.txt','second.txt'])
        atomic_json(rd/'tasks.json',dict(self.manifest,tasks=[original]))
        pipeline.go(self.repo,rd.name,self.backend)
        self.blocked(rd)
        proposal = self.repo/'split.json'
        tasks = [dict(original,id='left',expected_files=['answer.txt']),
                 dict(original,id='right',expected_files=['second.txt'],dependencies=['left'])]
        atomic_json(proposal,dict(self.manifest,tasks=tasks))
        target = self.successor(rd,proposal=proposal)
        plan = load_json(target/'state.json')['settings']['recovery_plan']
        self.assertNotIn('finding_owners', plan)
        task, commit = self.finish_build(target)
        self.reject(target,task,commit)
        task, fixed = self.finish_build(target,42)
        self.report(task,'accepted',fixed)
        self.backend.finish(task['thread_id'])
        state = self.tick(target)
        self.assertEqual(state['tasks'][0]['status'],'accepted')
        next_task = state['tasks'][1]
        self.assertEqual(next_task['status'],'building',next_task.get('reason'))
        self.assertNotIn('repair_seed',next_task)
        self.assertEqual(self.git(Path(next_task['worktree']),'rev-parse','HEAD'),fixed)

    def test_one_remaining_build_cannot_fund_two_checkpoints(self):
        import resume
        import history
        original = dict(self.manifest['tasks'][0],expected_files=['answer.txt','second.txt'])
        proposal = dict(self.manifest,tasks=[
            dict(original,id='left',expected_files=['answer.txt']),
            dict(original,id='right',expected_files=['second.txt'],dependencies=['left'])])
        projection = dict(issues=[],origins={'a':['a']},consumed_strategies={},
            records=[dict(phase='launch',role='build',source_run=self.rd.name,
                          origin='a',thread_id=tid) for tid in ('one','two')])
        state = load_json(self.rd/'state.json')
        with patch.object(history,'replay',return_value=projection):
            with self.assertRaisesRegex(ValueError, 'insufficient shared builds'):
                resume.recovery_plan(self.repo,self.rd,state,dict(tasks=[original]),
                                     proposal,state['settings'],True)
