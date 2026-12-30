"""Projects that track files like src/pages/[slug].astro: a rejected candidate is preserved, not quarantined."""
from test_repair_replay import Flow, unittest, Path, load_json, atomic_json, pipeline, controller, patch
import resume

ROUTES = ['src/pages/[slug].astro', 'src/pages/[...page].astro', 'docs/what?.md']


class BracketNames(Flow, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.blocked(self.rd)
        for name in ROUTES:
            (self.repo/name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo/name).write_text('route\n')
        self.git(self.repo, 'add', *[':(literal)'+n for n in ROUTES]); self.git(self.repo, 'commit', '-qm', 'routes')
        source = Path(pipeline.request(self.repo, 'chain', self.backend, launch=False)['path'])
        (source/'spec.md').write_text('Two files')
        one = self.manifest['tasks'][0]
        tasks = [dict(one, id=i, goal='Write answer '+i, acceptance='Header in '+i, dependencies=deps,
                      expected_files=['src/%s/answer.txt' % i], check=['python3', '-c', 'pass'])
                 for i, deps in (('a', []), ('b', ['a']))]
        atomic_json(source/'tasks.json', dict(self.manifest, tasks=tasks))
        pipeline.go(self.repo, source.name, self.backend)
        state = load_json(source/'state.json'); state['status'] = 'blocked'
        for t in state['tasks']: t['status'] = 'blocked'
        atomic_json(source/'state.json', state)
        self.run_dir = self.successor(source)

    def reject(self):
        a = self.tick(self.run_dir)['tasks'][0]
        self.assertEqual(a['status'], 'building', a.get('reason'))
        tree = Path(a['worktree']); name = a['expected_files'][0]
        (tree/name).parent.mkdir(parents=True); (tree/name).write_text('header\n41\n')
        self.git(tree, 'add', name); self.git(tree, 'commit', '-qm', 'a')
        atomic_json(a['report_path'], dict(status='done', commit=self.git(tree, 'rev-parse', 'HEAD'),
                    files=[name], check_result='passed', problem=''))
        self.backend.finish(a['thread_id'])
        a = self.tick(self.run_dir)['tasks'][0]
        self.assertEqual(a['status'], 'reviewing', a.get('reason'))
        atomic_json(a['report_path'], dict(status='rejected', commit=a['commit'], files=[name],
                    check_result='x', problem='expected 42 got 41'))
        self.backend.finish(a['thread_id'])
        return a

    def test_rejection_preserves_the_candidate(self):
        a = self.reject()
        state = self.tick(self.run_dir)
        self.assertNotEqual(state['status'], 'quarantined', state['tasks'][0].get('reason'))
        self.assertFalse(state['tasks'][0].get('quarantined'))
        self.assertEqual([load_json(p)['binding']['candidate'] for p in self.receipts(self.run_dir)], [a['commit']])

    def test_old_quarantine_of_the_only_task_is_reconciled(self):
        a = self.reject()
        old = ValueError('Scope requires literal relative file paths')
        with patch.object(controller._Tick, 'preserve_candidate', side_effect=old):
            self.tick(self.run_dir); state = self.tick(self.run_dir)
        self.assertEqual((state['status'], state['reason']),
                         ('quarantined', 'unconfirmed worker; recovery requires reconciliation'))
        self.assertEqual([(t['status'], bool(t.get('quarantined'))) for t in state['tasks']], [('blocked', True), ('blocked', False)])
        with patch.object(self.backend, 'inspect', return_value={'active': True}), self.assertRaises(ValueError):
            pipeline.reconcile_report(self.repo, self.run_dir.name, self.backend, apply=True)
        done = pipeline.reconcile_report(self.repo, self.run_dir.name, self.backend, apply=True)
        self.assertEqual((done['status'], done['candidates']), ('blocked', {'a': a['commit']}))
        self.assertEqual(len(self.receipts(self.run_dir)), 1)
        proposal = self.repo/'next.json'
        atomic_json(proposal, dict(load_json(self.run_dir/'tasks.json'), repair_strategy={'a': dict(
            approach='Repair the preserved candidate directly now', regressions=['expected 42 got 41'], start='candidate', extra_builds=1)}))
        nxt = self.tick(self.successor(self.run_dir, proposal=proposal))['tasks'][0]
        self.assertEqual((nxt['status'], nxt['repair_seed']['binding']['candidate']), ('building', a['commit']))


if __name__ == '__main__':
    unittest.main()
