"""Folders in a build report: tolerated now, and the old quarantine can be reconciled."""
from test_repair_replay import Flow, unittest, Path, load_json, atomic_json, pipeline, controller, patch
import candidates
import resume


class ReportedPaths(unittest.TestCase):
    def test_only_approved_files_and_their_folders(self):
        expected = ['src/ui/a/a.ts', 'src/ui/a/a.css', 'README.md']
        for files in (['src/ui/a/a.ts'], ['src/ui/a/'], ['src/ui/a'], ['src/ui/', 'README.md'], ['src/ui/*/'],
                      ['README.md', '14 more seeded unchanged'], ['.pipeline-artifacts/reproduction.json'], ['src/ui/{a,b}/a.ts']):
            candidates._check_reported(files, expected)
        for files in (None, [], 'src/ui/a/', ['/'], ['src/ui/b/'], ['src/u'], ['../src/ui/a/'], ['src//'],
                      ['/src/ui/a/'], ['.pipeline-artifacts/../tools/x.ts'], ['src/ui/a/b.ts'], ['tools/x.ts', '3 more'], [3]):
            with self.subTest(files=files), self.assertRaises(ValueError):
                candidates._check_reported(files, expected)


class ReportQuarantine(Flow, unittest.TestCase):
    def setUp(self):
        super().setUp()
        # Three independent files: a listed folders, b is in review, c never starts.
        self.blocked(self.rd)
        settings = self.repo/'.bb/pipeline/settings.json'
        atomic_json(settings, dict(load_json(settings), limits=dict(load_json(settings)['limits'], parallel=2)))
        source = Path(pipeline.request(self.repo, 'three', self.backend, launch=False)['path'])
        (source/'spec.md').write_text('Three files')
        one = self.manifest['tasks'][0]
        tasks = [dict(one, id=i, goal='Write answer '+i, acceptance='Header in '+i, expected_files=['src/%s/answer.txt' % i], check=['python3', '-c', 'pass']) for i in 'abc']
        atomic_json(source/'tasks.json', dict(self.manifest, tasks=tasks))
        pipeline.go(self.repo, source.name, self.backend)
        state = load_json(source/'state.json'); state['status'] = 'blocked'
        for t in state['tasks']: t['status'] = 'blocked'
        atomic_json(source/'state.json', state)
        self.run_dir = self.successor(source)

    def build(self, task, folders):
        tree = Path(task['worktree']); name = task['expected_files'][0]
        (tree/name).parent.mkdir(parents=True); (tree/name).write_text('header\n41\n')
        self.git(tree, 'add', name); self.git(tree, 'commit', '-qm', task['id'])
        atomic_json(task['report_path'], dict(status='done', commit=self.git(tree, 'rev-parse', 'HEAD'),
                    files=[str(Path(name).parent)+'/' if folders else name], check_result='passed', problem=''))
        self.backend.finish(task['thread_id'])

    def reviewing(self):
        state = self.tick(self.run_dir)
        a, b, c = state['tasks']
        self.assertEqual([t['status'] for t in state['tasks']], ['building', 'building', 'pending'],
                         [t.get('reason') for t in state['tasks']])
        self.build(a, True); self.build(b, False)
        state = self.tick(self.run_dir)
        self.assertEqual([t['status'] for t in state['tasks'][:2]], ['reviewing', 'reviewing'],
                         [t.get('reason') for t in state['tasks']])
        return state

    def reject_a(self, state):
        a = state['tasks'][0]
        atomic_json(a['report_path'], dict(status='rejected', commit=a['commit'], files=a['expected_files'],
                    check_result='x', problem='expected 42 got 41'))
        self.backend.finish(a['thread_id'])

    def quarantined(self):
        self.reject_a(self.reviewing())
        old = ValueError('Scope requires literal relative file paths')
        with patch.object(controller._Tick, 'preserve_candidate', side_effect=old), \
             patch.object(controller, 'NEVER_LAUNCHED', ('status',)):
            self.tick(self.run_dir)
            state = self.tick(self.run_dir)
        self.assertEqual(state['status'], 'quarantined')
        self.assertEqual([bool(t.get('quarantined')) for t in state['tasks']], [True]*3)
        return state

    def reconcile(self, apply=False):
        return pipeline.reconcile_report(self.repo, self.run_dir.name, self.backend, apply=apply)

    def test_folder_report_no_longer_quarantines(self):
        self.reject_a(self.reviewing())
        state = self.tick(self.run_dir)
        self.assertNotEqual(state['status'], 'quarantined', state.get('reason'))
        self.assertFalse(state['tasks'][0].get('quarantined'))
        self.assertEqual(len(self.receipts(self.run_dir)), 1)

    def test_unlaunched_task_is_not_quarantined_with_the_run(self):
        self.reject_a(self.reviewing())
        with patch.object(controller._Tick, 'preserve_candidate', side_effect=ValueError('other')):
            self.tick(self.run_dir); state = self.tick(self.run_dir)
        self.assertEqual(state['status'], 'quarantined')
        self.assertTrue(state['tasks'][1]['quarantined'])
        self.assertEqual((state['tasks'][2]['status'], state['tasks'][2].get('quarantined')), ('pending', None))
        with self.assertRaises(ValueError): self.reconcile(True)

    def test_reconcile_preserves_candidates_and_allows_resume(self):
        state = self.quarantined()
        self.assertEqual(pipeline.stop(self.repo, self.run_dir.name, self.backend)['unconfirmed'], ['unresolved:c'])
        before = (self.run_dir/'state.json').read_bytes()
        with self.assertRaises(ValueError): resume.prepare(self.repo, self.run_dir.name, self.backend)
        self.assertEqual(self.reconcile()['never_launched'], ['c'])
        self.assertEqual(before, (self.run_dir/'state.json').read_bytes())
        spawned = len([c for c in self.backend.calls if c[0] == 'spawn'])
        self.assertEqual(self.reconcile(True)['status'], 'blocked')
        self.assertEqual(spawned, len([c for c in self.backend.calls if c[0] == 'spawn']))
        self.assertEqual({load_json(p)['binding']['candidate'] for p in self.receipts(self.run_dir)},
                         {t['commit'] for t in state['tasks'][:2]})
        self.assertEqual(load_json(self.run_dir/'state.json')['spawns'], state['spawns'])
        proposal = self.repo/'next.json'
        plan = {i: dict(approach='Repair the preserved candidate directly now', regressions=['expected 42 got 41'],
                        start='candidate', extra_builds=1) for i in 'ab'}
        atomic_json(proposal, dict(load_json(self.run_dir/'tasks.json'), repair_strategy=plan))
        target = self.successor(self.run_dir, proposal=proposal)
        nxt = self.tick(target)['tasks']
        self.assertEqual([t['status'] for t in nxt[:2]], ['building', 'building'], [t.get('reason') for t in nxt])
        for old, new in zip(state['tasks'], nxt[:2]):
            self.assertEqual(new['repair_seed']['binding']['candidate'], old['commit'])

    def test_uncertain_effects_stay_quarantined(self):
        state = self.quarantined()
        path = self.run_dir/'state.json'
        original = path.read_bytes()
        with patch.object(self.backend, 'inspect', return_value={'active': True}):
            with self.assertRaises(ValueError): self.reconcile(True)
        stray = Path(state['tasks'][1]['worktree'])/'stray'
        stray.write_text('new')
        with self.assertRaises(ValueError): self.reconcile(True)
        stray.unlink()
        def edit(change):
            s = load_json(path); change(s); atomic_json(path, s)
            with self.assertRaises(ValueError): self.reconcile(True)
            path.write_bytes(original)
        edit(lambda s: s['tasks'][1].update(spawn_intent={'role': 'review'}))
        edit(lambda s: s['tasks'][1].update(reason='unconfirmed reviewer stop'))
        edit(lambda s: s.update(stop_unconfirmed=['unresolved:check-processes']))
        edit(lambda s: s['tasks'][1].update(commit=self.base))
        edit(lambda s: s['tasks'][1].update(attempt=0, thread_id=None, worktree=None, review_worktree=None, commit=None))
        self.assertEqual(self.reconcile()['status'], 'verified')


if __name__ == '__main__':
    unittest.main()
