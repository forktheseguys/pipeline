"""Real Git/check integration with deterministic, explicitly completed fake threads."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import controller
from backend import FakeBackend
from common import atomic_json, load_json, approval_hash


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        memory = patch('environment.memory_short', return_value=False)  # Never this machine's own.
        self.memory_short = memory.start(); self.addCleanup(memory.stop)
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'repo'; self.repo.mkdir()
        git(self.repo, 'init'); git(self.repo, 'config', 'user.name', 'Test'); git(self.repo, 'config', 'user.email', 'test@example.test')
        (self.repo / 'seed').write_text('seed\n'); git(self.repo, 'add', '.'); git(self.repo, 'commit', '-m', 'base')
        self.base = git(self.repo, 'rev-parse', 'HEAD')
        self.rd = self.root / 'run'; self.rd.mkdir()
        self.b = FakeBackend()
        self.settings = {'project_id':'p','roles':{r:{'provider':'fake','model':r+'-model','reasoning':'high'} for r in ('clarify','build','review','summary')},
                         'limits':{'parallel':3,'max_spawns':30,'max_attempts':3,'run_hours':24,'attempt_max_minutes':30,'permission_stall_minutes':10,'lease_ttl_ticks':2,'tick_seconds':60,'check_timeout_seconds':120}}
        self.init(['a'])

    def init(self, names, scopes=None, **limits):
        self.settings['limits'].update(limits)
        cmd = [sys.executable, '-c', 'pass']
        tasks = [dict(id=n, goal='Write '+n, acceptance='Checks pass', dependencies=[], expected_files=(scopes or {}).get(n,[n]), lint=cmd, tests=cmd, check=cmd) for n in names]
        manifest = {'tasks':tasks, 'integration_checks':[cmd]}
        atomic_json(self.rd / 'tasks.json', manifest)
        (self.rd / 'spec.md').write_text('approved spec')
        digest = approval_hash(self.rd, self.settings)
        atomic_json(self.rd / 'approval.json', {'hash':digest})
        state = dict(version=1,run_id='r',repo=str(self.repo),project_id='p',status='running',created_at=0,started_at=0,deadline=86400,base_commit=self.base,integration_branch='pipeline/r',settings=self.settings,spawns=0,summary=None,approval_hash=digest,integration_checks=[cmd],tasks=[dict(t,status='pending',attempt=0,thread_id=None,worktree=None,base_commit=None,commit=None,heartbeat=None,attempt_started_at=None,report_path=None,reason=None) for t in tasks])
        atomic_json(self.rd / 'state.json', state)

    def tick(self, now=1): return controller.tick(self.rd, self.b, now)
    def state(self): return load_json(self.rd / 'state.json')
    def report(self, task, role='build', status=None):
        obj={'status':status or ('done' if role=='build' else 'accepted'), 'files':task['expected_files'], 'check_result':'pass','problem':'','commit':task.get('commit') or git(Path(task['worktree']), 'rev-parse','HEAD')}
        atomic_json(task['report_path'],obj)

    def finish_build(self, task):
        tree = Path(task['worktree'])
        name = task['expected_files'][0]
        if name == '*': name='unknown'
        (tree / name).parent.mkdir(parents=True,exist_ok=True)
        (tree / name).write_text(task['id']+'\n')
        git(tree, 'add', name); git(tree, 'commit', '-m', task['id'])
        self.report(task); self.b.finish(task['thread_id'])

    def test_permission_preflight_does_not_consume_build_attempt(self):
        from unittest.mock import patch
        with patch('checks.prepare_worker', side_effect=PermissionError('cache EPERM')):
            state = self.tick()
        task = state['tasks'][0]
        self.assertEqual(task['attempt'], 0)
        self.assertEqual(task['status'], 'blocked')
        self.assertIn('cache EPERM', task['reason'])
        self.assertIsNone(task.get('thread_id'))

    def test_parent_for_all_worker_roles_set_and_unset(self):
        for parent in ('clarifier', None):
            with self.subTest(parent=parent):
                self.init(['a'])
                self.b = FakeBackend()
                state = self.state()
                if parent:
                    state['clarify_thread_id'] = parent
                atomic_json(self.rd/'state.json', state)
                current = controller._Tick(self.rd, self.b, 1)
                for role in ('build', 'review', 'summary'):
                    task = dict(current.tasks[0], attempt=1)
                    self.assertTrue(current.spawn(task, role, self.repo))
                    self.assertEqual(self.b.calls[-1][1], role)
                    self.assertEqual(self.b.calls[-1][-1], parent)
                    self.assertTrue(self.b.calls[-1][-2].startswith(role.title() + ' · '))

    def test_long_own_checks_refresh_reviewer_and_other_leases(self):
        self.init(['a', 'b'], tick_seconds=1, lease_ttl_ticks=2)
        tasks = self.tick()['tasks']; self.finish_build(tasks[0])
        original = controller.checks.run_checks
        def slow(*args, **kwargs):
            time.sleep(2.3)
            return original(*args, **kwargs)
        with patch.object(controller.checks, 'run_checks', side_effect=slow):
            state = self.tick(2)
        self.assertEqual(state['tasks'][0]['status'], 'reviewing')
        self.assertGreater(state['tasks'][0]['heartbeat'], 4)
        state = self.tick(state['tasks'][0]['heartbeat'] + .1)
        self.assertEqual([t['attempt'] for t in state['tasks']], [1, 1])
        self.assertTrue(all('stale_lease' not in str(t.get('feedback')) for t in state['tasks']))

    def test_deadline_crossed_in_check_prevents_review_spawn(self):
        task = self.tick()['tasks'][0]; self.finish_build(task)
        state = self.state(); state['deadline'] = 2.2; atomic_json(self.rd / 'state.json', state)
        def slow(*args, **kwargs):
            time.sleep(.3)
            return {'passed': True, 'results': []}
        with patch.object(controller.checks, 'run_checks', side_effect=slow):
            state = self.tick(2)
        self.assertEqual(state['reason'], 'run_deadline')
        self.assertFalse(any(c[0] == 'spawn' and c[1] == 'review' for c in self.b.calls))

    def test_unknown_checks_quarantine_before_stale_cleanup(self):
        task = self.tick()['tasks'][0]
        atomic_json(self.rd / 'checks' / 'orphan.process.json',
                    {'state': 'intent', 'worktree': task['worktree']})
        state = self.tick(122)
        self.assertEqual(state['status'], 'quarantined')
        self.assertTrue(Path(task['worktree']).exists())
        self.assertEqual(state['spawns'], 1)

    def test_tick_budget_yields_without_new_spawn(self):
        current = controller._Tick(self.rd, self.b, 1)
        current.tick_deadline = time.monotonic()
        with self.assertRaises(controller.TickBudget):
            current.run()
        self.assertEqual(self.state()['spawns'], 0)

    def test_overlap_serializes_disjoint_runs(self):
        self.init(['a','b','c'], {'a':['shared'],'b':['shared'],'c':['other']})
        s=self.tick()
        self.assertEqual([t['status'] for t in s['tasks']], ['building','pending','building'])
        self.assertEqual(s['spawns'],2)
        self.assertEqual(self.tick(2)['spawns'],2)

    def test_unknown_scope_exclusive(self):
        self.init(['a','b'], {'a':['*']})
        self.assertEqual([t['status'] for t in self.tick()['tasks']], ['building','pending'])

    def test_budget_reserves_review_and_summary(self):
        self.init(['a','b'],max_spawns=3)
        s=self.tick()
        self.assertEqual(s['spawns'],1)
        self.assertEqual(s['tasks'][1]['reason'],'spawn_budget')

    def test_deadline_stops_before_cleanup(self):
        t=self.tick()['tasks'][0]
        s=self.tick(86400)
        self.assertEqual(s['status'],'blocked')
        self.assertFalse(Path(t['worktree']).exists())
        self.assertIn(('stop',t['thread_id']),self.b.calls)

    def test_paused_watch_keeps_working_builder(self):
        old=self.tick()['tasks'][0]
        s=self.tick(old['heartbeat'] + 400); new=s['tasks'][0]
        self.assertEqual((new['thread_id'],new['attempt'],s['spawns']),(old['thread_id'],1,1))
        self.assertNotIn(('stop',old['thread_id']),self.b.calls)
        self.assertEqual(new['lease_reconciliation']['status'],'active')

    def test_paused_watch_takes_finished_build(self):
        old=self.tick()['tasks'][0]; self.finish_build(old)
        new=self.tick(old['heartbeat'] + 400)['tasks'][0]
        self.assertEqual((new['status'],new['attempt']),('reviewing',1))

    def test_paused_watch_keeps_attempt_limit(self):
        old=self.tick()['tasks'][0]
        new=self.tick(old['heartbeat'] + 1900)['tasks'][0]
        self.assertEqual(new['attempt'],2)
        self.assertIn(('stop',old['thread_id']),self.b.calls)

    def test_short_memory_holds_all_but_one_builder(self):
        self.init(['a','b'])
        self.memory_short.return_value = True
        s=self.tick()
        self.assertEqual([t['status'] for t in s['tasks']],['building','pending'])
        self.assertTrue(s['memory_hold'])
        self.memory_short.return_value = False
        s=self.tick(2)
        self.assertEqual([t['status'] for t in s['tasks']],['building','building'])
        self.assertFalse(s['memory_hold'])

    def test_stale_lease_retries_fresh(self):
        old=self.tick()['tasks'][0]
        self.b.threads[old['thread_id']]['model']=None  # Roam cannot say it is the same worker.
        s=self.tick(old['heartbeat'] + 121); new=s['tasks'][0]
        self.assertEqual(new['attempt'],2)
        self.assertNotEqual(new['thread_id'],old['thread_id'])
        self.assertFalse(Path(old['worktree']).exists())
        prompt=Path(next(c[3] for c in reversed(self.b.calls) if c[0]=='spawn')).read_text()
        self.assertIn('stale_lease',prompt)
        self.assertIn('feedback',prompt)

    def test_uncertain_stop_quarantines_without_cleanup(self):
        t=self.tick()['tasks'][0]; self.b.uncertain_stops.add(t['thread_id'])
        self.b.threads[t['thread_id']]['model']=None
        s=self.tick(t['heartbeat'] + 121)
        self.assertEqual(s['status'],'quarantined')
        self.assertTrue(Path(t['worktree']).exists())
        self.assertEqual(self.tick(123)['spawns'],1)

    def test_missing_report_retries_and_exhausts(self):
        for now in (1,2,3):
            s=self.tick(now); self.b.finish(s['tasks'][0]['thread_id'])
        s=self.tick(4)
        self.assertEqual(s['tasks'][0]['status'],'blocked')
        self.assertEqual(s['tasks'][0]['attempt'],3)

    def test_ambiguous_spawn_never_repeated(self):
        self.b.spawn_error=TimeoutError('unknown result')
        s=self.tick(); self.assertEqual(s['status'],'quarantined')
        self.assertEqual(self.tick(2)['spawns'],1)
        self.assertTrue(Path(s['tasks'][0]['worktree']).exists())

    def test_approval_invalidated_stops_worker(self):
        t=self.tick()['tasks'][0]
        (self.rd / 'spec.md').write_text('changed')
        s=self.tick(2)
        self.assertEqual(s['reason'],'approval_invalidated')
        self.assertFalse(Path(t['worktree']).exists())

    def test_complete_real_git_checks_summary_and_repeated_ticks(self):
        t=self.tick()['tasks'][0]; self.finish_build(t)
        t=self.tick(2)['tasks'][0]
        self.assertEqual(t['status'],'reviewing')
        self.report(t,'review'); self.b.finish(t['thread_id'])
        s=self.tick(3)
        self.assertEqual(s['tasks'][0]['status'],'accepted')
        self.assertTrue(s['final_checks']['passed'])
        self.assertEqual(git(self.repo,'rev-parse','HEAD'),self.base)
        self.assertEqual(s['spawns'],3)
        atomic_json(self.rd/'state.json', dict(s, parent_thread_id='thr_main', clarify_thread_id='thr_child'))
        summary=s['summary']
        atomic_json(summary['report_path'],{'status':'done','files':[],'check_result':'pass','problem':''})
        Path(summary['summary_path']).write_text('Completed. All checks passed.')
        self.b.finish(summary['thread_id'])
        self.assertEqual(self.tick(4)['status'],'completed')
        self.assertEqual(self.tick(5)['spawns'],3)
        calls = [c for c in self.b.calls if c[0] == 'tell']
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], 'thr_main')
        self.assertIn('summary.md', calls[0][2])
        for phrase in ('goal and actual result', '✅', '⚠️', 'accepted checkpoint', 'committed locally',
                       'question tool', 'Do nothing', 'Push branch', 'Wait for explicit approval',
                       'Never ask the user to relay commands'):
            self.assertIn(phrase, calls[0][2])
        self.assertNotIn('All checks passed', calls[0][2])
        self.assertEqual((self.rd/'summary.md').read_text(), 'Completed. All checks passed.')
        events=[json.loads(line) for line in (self.rd/'events.jsonl').read_text().splitlines()]
        self.assertEqual(next(e for e in events if e['event']=='attempt_result')['model'],'build-model')

    def test_summary_over_word_limit_falls_back(self):
        t=self.tick()['tasks'][0]; self.finish_build(t)
        t=self.tick(2)['tasks'][0]; self.report(t,'review'); self.b.finish(t['thread_id'])
        summary=self.tick(3)['summary']
        atomic_json(summary['report_path'],{'status':'done','files':[],'check_result':'pass','problem':''})
        Path(summary['summary_path']).write_text('word '*151)
        self.b.finish(summary['thread_id'])
        s=self.tick(4)
        self.assertTrue(s['summary']['deterministic'])
        self.assertEqual(s['summary']['status'],'failed')
        self.assertIn('150',s['summary']['reason'])
        self.assertFalse(any(c[0] == 'tell' for c in self.b.calls))

    def test_failed_delivery_does_not_retry_or_change_outcome(self):
        atomic_json(self.rd/'state.json', dict(self.state(), parent_thread_id='thr_main'))
        with patch.object(self.b, 'tell', side_effect=RuntimeError('timeout')) as tell:
            result = self.tick(90000)
            self.tick(90001)
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['handoff']['status'], 'unconfirmed')
        tell.assert_called_once()
        self.assertIn('summary.md', tell.call_args.args[1])
        self.assertIn('fork', tell.call_args.args[1])
        self.assertIn('exhausted', tell.call_args.args[1])
        self.assertNotIn('Push branch', tell.call_args.args[1])
        self.assertIn('Controller fallback', (self.rd/'summary.md').read_text())

    def test_wrong_commit_and_mutating_checks_fail_closed(self):
        t=self.tick()['tasks'][0]; self.finish_build(t)
        r=load_json(t['report_path']); r['commit']=self.base; atomic_json(t['report_path'],r)
        s=self.tick(2)
        self.assertEqual(s['tasks'][0]['attempt'],2)
        self.assertIn('mismatch',s['tasks'][0]['feedback']['problem'])

    def test_lock_excludes_other_tick(self):
        from common import lock
        with lock(self.rd/'control.lock'):
            with self.assertRaises(ValueError): self.tick()

    def test_committed_tree_check_mutation_blocks_review(self):
        manifest=load_json(self.rd/'tasks.json')
        manifest['tasks'][0]['check']=[sys.executable,'-c',"open('seed','w').write('mutation')"]
        atomic_json(self.rd/'tasks.json',manifest)
        s=self.state(); s['tasks'][0]['check']=manifest['tasks'][0]['check']
        s['approval_hash']=approval_hash(self.rd,self.settings)
        atomic_json(self.rd/'approval.json',{'hash':s['approval_hash']}); atomic_json(self.rd/'state.json',s)
        t=self.tick()['tasks'][0]; self.finish_build(t)
        s=self.tick(2)
        self.assertEqual(s['tasks'][0]['attempt'],2)
        self.assertIn('authoritative checks failed',s['tasks'][0]['feedback']['problem'])
        self.assertFalse(any(c[0]=='spawn' and c[1]=='review' for c in self.b.calls))

    def test_builder_is_told_why_checks_stopped(self):
        cut = {'passed': False, 'results': [{'passed': False, 'timed_out': True, 'error': None}]}
        spent = {'passed': False, 'results': [], 'reason': 'check budget exhausted'}
        task = self.tick()['tasks'][0]
        for now, (result, told) in enumerate([(cut, 'command timed out'), (spent, 'check budget exhausted')], 2):
            with self.subTest(told):
                self.finish_build(task)
                with patch.object(controller.checks, 'run_checks', return_value=result):
                    task = self.tick(now)['tasks'][0]
                self.assertEqual(task['feedback']['problem'], 'authoritative checks failed or modified checkout: ' + told)
                self.assertEqual(task['feedback']['failure_class'], 'implementation')

    def test_review_rejection_feedback_and_new_attempt(self):
        t=self.tick()['tasks'][0]; self.finish_build(t)
        t=self.tick(2)['tasks'][0]; self.report(t,'review','rejected')
        r=load_json(t['report_path']); r['problem']='Missing required behavior'; atomic_json(t['report_path'],r)
        self.b.finish(t['thread_id']); s=self.tick(3)
        self.assertEqual(s['tasks'][0]['attempt'],2)
        prompt=Path(next(c[3] for c in reversed(self.b.calls) if c[0]=='spawn')).read_text()
        self.assertIn('Missing required behavior',prompt)

    def test_attempt_timeout_with_valid_lease(self):
        self.init(['a'],attempt_max_minutes=1)
        self.tick()
        s=self.tick(62)
        self.assertEqual(s['tasks'][0]['attempt'],2)
        self.assertEqual(s['tasks'][0]['feedback']['problem'],'attempt_timeout')

    def test_permission_stall_heuristic(self):
        self.init(['a'],permission_stall_minutes=1)
        self.tick(); self.tick(2)
        s=self.tick(63)
        self.assertEqual(s['tasks'][0]['feedback']['problem'],'permission_stall')

    def test_crash_after_spawn_intent_quarantines(self):
        t=self.tick()['tasks'][0]
        s=self.state(); s['tasks'][0]['spawn_intent']={'role':'build','at':1}; s['tasks'][0]['thread_id']=None
        atomic_json(self.rd/'state.json',s)
        s=self.tick(2)
        self.assertEqual(s['status'],'quarantined')
        self.assertEqual(s['spawns'],1)
        self.assertTrue(Path(t['worktree']).exists())

    def test_dependency_blocks_after_terminal_failure(self):
        self.init(['a','b'],max_attempts=1)
        manifest=load_json(self.rd/'tasks.json'); manifest['tasks'][1]['dependencies']=['a']; atomic_json(self.rd/'tasks.json',manifest)
        s=self.state(); s['tasks'][1]['dependencies']=['a']; s['approval_hash']=approval_hash(self.rd,self.settings)
        atomic_json(self.rd/'approval.json',{'hash':s['approval_hash']}); atomic_json(self.rd/'state.json',s)
        t=self.tick()['tasks'][0]; self.b.finish(t['thread_id']); s=self.tick(2)
        self.assertEqual(s['tasks'][1]['reason'],'dependency_blocked')
        self.assertEqual(s['tasks'][1]['attempt'],0)

    def test_final_combined_check_failure_prevents_completed(self):
        manifest=load_json(self.rd/'tasks.json'); manifest['integration_checks']=[[sys.executable,'-c','raise SystemExit(4)']]
        atomic_json(self.rd/'tasks.json',manifest)
        s=self.state(); s['integration_checks']=manifest['integration_checks']; s['approval_hash']=approval_hash(self.rd,self.settings)
        atomic_json(self.rd/'approval.json',{'hash':s['approval_hash']}); atomic_json(self.rd/'state.json',s)
        t=self.tick()['tasks'][0]; self.finish_build(t)
        t=self.tick(2)['tasks'][0]; self.report(t,'review'); self.b.finish(t['thread_id'])
        s=self.tick(3)
        self.assertEqual(s['status'],'blocked'); self.assertFalse(s['final_checks']['passed'])
