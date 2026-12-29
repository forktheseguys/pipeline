import json
import shutil
import subprocess
import sys
from pathlib import Path
import test_checks
import unittest
import checks
from environment import check_env


class IsolationTests(unittest.TestCase):
    setUp = test_checks.ChecksTests.setUp
    git = test_checks.ChecksTests.git
    commit = test_checks.ChecksTests.commit
    work = test_checks.ChecksTests.work

    def test_local_hook_real_commit(self):
        tree = self.work()
        command = [sys.executable, '-c', 'pass']
        checks.install_hooks(tree, {'expected_files':['a.txt'], 'lint':command, 'tests':command, 'check':command}, {}, self.run)
        self.commit(tree)
        logs = list((tree / '.pipeline-artifacts/checks/hooks').glob('*.process.json'))
        self.assertTrue(logs)
        dest = self.run / 'archive'
        checks.collect_checks(tree, dest, [command])
        self.assertEqual(len(list(dest.rglob('*.log'))), 2)
        logs[0].unlink()
        logs[0].symlink_to(self.repo / 'a.txt')
        with self.assertRaises(ValueError):
            checks.collect_checks(tree, dest, [command])
        self.assertFalse((self.run / 'checks').exists())

    def test_log_symlink_refused_before_hook_commands(self):
        tree = self.work()
        command = [sys.executable, '-c', 'pass']
        checks.install_hooks(tree, dict(expected_files=['a.txt'], lint=command, tests=command, check=command), {}, self.run)
        outside = self.root / 'outside'
        outside.mkdir()
        (tree / '.pipeline-artifacts/checks').symlink_to(outside, target_is_directory=True)
        with self.assertRaises(subprocess.CalledProcessError):
            self.commit(tree)
        self.assertEqual(list(outside.iterdir()), [])

    def test_cache_symlink_attack(self):
        tree = self.work()
        root = tree / '.pipeline-artifacts'
        root.mkdir()
        (root / 'environment').symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError):
            check_env(tree)

    def test_real_npm_launcher(self):
        if not shutil.which('npm'):
            self.skipTest('npm unavailable')
        tree = self.work()
        (tree / 'package.json').write_text('{"name":"isolation-test","version":"1.0.0"}')
        checks.install_artifact_access(tree, self.run)
        checks.prepare_worker(tree, self.run, ['a.txt'])
        cache = subprocess.check_output(['npm', 'config', 'get', 'cache'], cwd=tree, text=True).strip()
        self.assertTrue(Path(cache).is_relative_to(tree))
        launcher = [sys.executable, checks.__file__, '--launch', str(tree), 'npm']
        subprocess.run(launcher + ['install', '--package-lock-only', '--ignore-scripts', '--no-audit', '--no-fund'], check=True, capture_output=True)
        subprocess.run(launcher + ['ci', '--ignore-scripts', '--no-audit', '--no-fund'], check=True, capture_output=True)
        result = subprocess.check_output(launcher + ['config', 'get', 'cache'], text=True).strip()
        self.assertTrue(Path(result).is_relative_to(tree))
