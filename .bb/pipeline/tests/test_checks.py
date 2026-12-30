import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import checks


class ChecksTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git('init', '-q')
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('config', 'user.name', 'Test')
        (self.repo / 'a.txt').write_text('base\n')
        (self.repo / '.gitignore').write_text('build/\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'base')
        self.base = self.git('rev-parse', 'HEAD').strip()
        self.run = self.root / 'run'

    def git(self, *args, cwd=None):
        return subprocess.check_output(['git', '-C', str(cwd or self.repo), *args], text=True, stderr=subprocess.STDOUT)

    def work(self, task='task', attempt=1):
        return checks.create_worktree(self.repo, self.run, task, attempt, self.base)

    def wait(self, done, seconds=60):
        until = time.monotonic() + seconds
        while not done():
            self.assertLess(time.monotonic(), until, 'Condition never became true')
            time.sleep(.02)

    def commit(self, work, name='a.txt', content='changed\n'):
        (work / name).write_text(content)
        self.git('add', name, cwd=work)
        self.git('commit', '-qm', 'change', cwd=work)
        return self.git('rev-parse', 'HEAD', cwd=work).strip()

    def test_parent_death_stops_writer_and_records_termination(self):
        ready, late = self.root / 'ready', self.root / 'late'
        command = [sys.executable, '-c',
                   f'from pathlib import Path; import time; Path({str(ready)!r}).touch(); '
                   f'time.sleep(20); Path({str(late)!r}).touch()']
        logs = self.run / 'checks' / 'orphan'
        code = (f'import sys; from pathlib import Path; sys.path.insert(0,{str(Path(checks.__file__).parent)!r}); '
                f'import checks; checks._execute(Path({str(self.root)!r}), [{command!r}], '
                f'Path({str(logs)!r}), 60)')
        parent = subprocess.Popen([sys.executable, '-c', code])
        try:
            self.wait(ready.exists)
            parent.kill(); parent.wait(timeout=60)
            self.wait(lambda: checks.processes_stopped(self.run))
            self.assertFalse(late.exists())
            record = json.loads(next(logs.glob('*.process.json')).read_text())
            self.assertTrue(record['parent_died'])
        finally:
            if parent.poll() is None:
                parent.kill(); parent.wait()

    def test_success_cannot_leave_background_writer(self):
        command = [sys.executable, '-c', 'import subprocess; print(subprocess.Popen(["sleep", "300"]).pid)']
        result = checks._execute(self.root, [command], self.run / 'checks', 60)
        self.assertTrue(result['passed'], result)
        writer = int(Path(result['results'][0]['log']).read_text())
        def gone():
            try: os.kill(writer, 0)
            except ProcessLookupError: return True
        self.wait(gone, 30)

    def test_total_batch_budget_and_fail_fast(self):
        command = [sys.executable, '-c', 'import time; time.sleep(.4)']
        result = checks._execute(self.root, [command] * 50, self.run / 'checks', 1)
        self.assertFalse(result['passed'])
        self.assertLess(len(result['results']), 4)  # Three already take longer than the batch may.
        result = checks._execute(self.root, [[sys.executable, '-c', 'exit(4)'], command], self.run / 'checks', 60)
        self.assertEqual(len(result['results']), 1)

    def test_lost_group_anchor_fails_closed(self):
        command = [sys.executable, '-c', 'import os,signal; os.kill(os.getppid(),signal.SIGKILL)']
        result = checks._execute(self.root, [command], self.run / 'checks', 60)
        self.assertFalse(result['passed'])
        self.assertFalse(checks.processes_stopped(self.run))
        record = json.loads(Path(result['results'][0]['process_record']).read_text())
        self.assertEqual(record['state'], 'unknown')

    def test_unknown_process_identity_blocks_cleanup(self):
        work = self.work()
        checks._atomic(self.run / 'checks' / 'unknown.process.json',
                       {'worktree': str(work), 'state': 'running', 'pid': 1})
        with self.assertRaisesRegex(ValueError, 'Unconfirmed'):
            checks.cleanup_worktree(self.repo, work, self.run, self.base)
        self.assertTrue(work.exists())

    def test_local_artifacts_ignored_but_cannot_be_committed(self):
        work = self.work()
        artifacts = checks.install_artifact_access(work, self.run, [])
        (artifacts / 'report.json').write_text('{}')
        self.assertEqual(self.git('status', '--porcelain', cwd=work), '')
        self.git('add', '-f', '.pipeline-artifacts/report.json', cwd=work)
        self.git('commit', '-qm', 'bad artifact', cwd=work)
        with self.assertRaisesRegex(ValueError, 'must not be tracked'):
            checks.pin_commit(work, self.base, ['*'])

    def test_isolation_scope_and_review(self):
        work = self.work()
        commit = self.commit(work)
        self.assertEqual(checks.pin_commit(work, self.base, ['a.txt']), commit)
        review = checks.prepare_review(self.repo, self.run, 'task', 1, commit)
        self.assertEqual(self.git('rev-parse', 'HEAD', cwd=review).strip(), commit)
        self.assertEqual((self.repo / 'a.txt').read_text(), 'base\n')
        result = checks.run_checks(review, [[sys.executable, '-c', 'print("ok")']], self.run / 'logs', 60)
        self.assertTrue(result['passed'])
        self.assertTrue(Path(result['results'][0]['log']).is_file())

    def test_scope_and_dirty_tree_rejected(self):
        work = self.work()
        self.commit(work, 'other.txt')
        with self.assertRaises(ValueError):
            checks.pin_commit(work, self.base, ['a.txt'])
        (work / 'loose').write_text('x')
        with self.assertRaises(ValueError):
            checks.pin_commit(work, self.base, ['*'])

    def test_checks_fail_timeout_and_mutation(self):
        work = self.work()
        # Only the timeout case should race the one-second deadline. Check
        # that the mutation actually ran even on a busy test host.
        for code, timeout in [('raise SystemExit(4)', 60), ('import time; time.sleep(60)', 1),
                              ('open("a.txt","w").write("dirty")', 60)]:
            result = checks.run_checks(work, [[sys.executable, '-c', code]], self.run / 'logs', timeout)
            self.assertFalse(result['passed'])
            self.assertEqual(result['results'][0]['timed_out'], timeout == 1)
        self.assertEqual((work/'a.txt').read_text(), 'dirty')
        self.assertFalse(checks.run_checks(work, [], self.run / 'logs', 1)['passed'])

    def test_ignored_artifacts_allowed(self):
        work = self.work()
        result = checks.run_checks(work, [[sys.executable, '-c', 'import os; os.mkdir("build"); open("build/x","w").write("x")']], self.run / 'logs', 60)
        self.assertTrue(result['passed'])
        self.assertEqual(checks.pin_commit(work, self.base, ['a.txt']), self.base)

    def test_hook_nested_git_init_leaves_shared_config_alone(self):
        work = self.work()
        fixture = self.root / 'fixture'
        fixture.mkdir()
        ok = [sys.executable, '-c', 'pass']
        task = {'expected_files': ['a.txt'], 'lint': ok, 'check': ok,
                'tests': ['git', '-C', str(fixture), 'init', '-q']}
        checks.install_hooks(work, task, {}, self.run)
        config = self.repo / '.git' / 'config'
        before = config.read_bytes()
        self.commit(work)
        self.assertEqual(config.read_bytes(), before)
        self.assertTrue((fixture / '.git' / 'config').is_file())
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)

    def test_hook_failure_and_claude_configuration(self):
        work = self.work()
        task = {'expected_files': ['a.txt'], 'lint': [sys.executable, '-c', 'raise SystemExit(7)'], 'tests': [sys.executable, '-c', 'pass'], 'check': [sys.executable, '-c', 'pass']}
        checks.install_hooks(work, task, {'limits': {'check_timeout_seconds': 60}}, self.run)
        (work / 'a.txt').write_text('changed')
        self.git('add', 'a.txt', cwd=work)
        result = subprocess.run(['git', '-C', str(work), 'commit', '-qm', 'blocked'], capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.git('rev-parse', 'HEAD', cwd=work).strip(), self.base)
        hooks = Path(self.git('config', '--get', 'core.hooksPath', cwd=work).strip())
        self.assertFalse(hooks.is_relative_to(work))
        settings = json.loads((work / '.claude/settings.local.json').read_text())
        self.assertIn('PostToolUse', settings['hooks'])
        self.assertIn('Edit(/a.txt)', settings['permissions']['allow'])
        self.assertNotIn('.claude/settings.local.json', self.git('status', '--porcelain', cwd=work))

    def test_cleanup_refuses_unowned_and_main(self):
        work = self.work()
        for target in (self.repo, work):
            with self.assertRaises(ValueError):
                checks.cleanup_worktree(self.repo, target, self.root / 'wrong-run', self.base)
        with self.assertRaises(ValueError):
            checks.cleanup_worktree(self.repo, work, self.run, 'HEAD')
        checks.cleanup_worktree(self.repo, work, self.run, self.base)
        self.assertFalse(work.exists())
        self.assertTrue((self.repo / 'a.txt').exists())

    def test_integration_conflict_leaves_main_unchanged(self):
        first = self.commit(self.work('one'), content='one\n')
        second = self.commit(self.work('two'), content='two\n')
        branch = 'pipeline/test'
        self.git('branch', branch, self.base)
        self.assertTrue(checks.integrate(self.repo, self.run, branch, first)['passed'])
        result = checks.integrate(self.repo, self.run, branch, second)
        self.assertFalse(result['passed'])
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)
        self.assertEqual(self.git('rev-parse', branch).strip(), first)

    def test_successful_hook_does_not_stage_provider_settings(self):
        work = self.work()
        ok = [sys.executable, '-c', 'pass']
        task = {'expected_files': ['a.txt'], 'lint': ok, 'tests': ok, 'check': ok}
        checks.install_hooks(work, task, {'limits': {'check_timeout_seconds': 60}}, self.run)
        self.assertEqual(self.git('status', '--porcelain', cwd=work), '')
        (work / 'a.txt').write_text('accepted')
        self.git('add', '.', cwd=work)
        self.git('commit', '-qm', 'accepted', cwd=work)
        self.assertEqual(self.git('ls-files', '.claude/settings.local.json', cwd=work), '')
        checks.pin_commit(work, self.base, ['a.txt'])
        result = subprocess.run(['git', '-C', str(self.repo), 'config', '--get', 'core.hooksPath'], capture_output=True)
        self.assertNotEqual(result.returncode, 0)

    def test_review_reuse_refuses_dirty_tree(self):
        review = checks.prepare_review(self.repo, self.run, 'task', 1, self.base)
        (review / 'a.txt').write_text('dirty')
        with self.assertRaises(ValueError):
            checks.prepare_review(self.repo, self.run, 'task', 1, self.base)
        self.assertEqual((review / 'a.txt').read_text(), 'dirty')

    def test_rename_checks_both_paths_and_missing_command_evidence(self):
        work = self.work()
        self.git('mv', 'a.txt', 'b.txt', cwd=work)
        self.git('commit', '-qm', 'rename', cwd=work)
        with self.assertRaises(ValueError):
            checks.pin_commit(work, self.base, ['b.txt'])
        checks.pin_commit(work, self.base, ['a.txt', 'b.txt'])
        result = checks.run_checks(work, [['/nonexistent/pipeline-command']], self.run / 'logs', 60)
        self.assertFalse(result['passed'])
        self.assertTrue(result['results'][0]['error'])

    def test_integration_repeat_and_cleanup_preserve_branch(self):
        commit = self.commit(self.work())
        branch = 'pipeline/repeat'
        self.git('branch', branch, self.base)
        first = checks.integrate(self.repo, self.run, branch, commit)
        second = checks.integrate(self.repo, self.run, branch, commit)
        self.assertEqual(first['commit'], second['commit'])
        checks.cleanup_worktree(self.repo, Path(first['worktree']), self.run, self.base)
        self.assertEqual(self.git('rev-parse', branch).strip(), commit)

    def test_path_and_command_validation(self):
        with self.assertRaises(ValueError):
            self.work('../escape')
        work = self.work()
        for scope in (['../a'], ['a*'], ['*', 'a.txt'], ['/a']):
            with self.assertRaises(ValueError):
                checks.pin_commit(work, self.base, scope)
        with self.assertRaises(ValueError):
            checks.run_checks(work, ['echo unsafe'], self.run / 'logs', 1)


if __name__ == '__main__':
    unittest.main()
