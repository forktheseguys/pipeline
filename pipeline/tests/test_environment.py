"""Local real-process isolation regressions; optional installed Vite fixture."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import checks
import environment
from environment import check_env, git_env


class MemoryTests(unittest.TestCase):
    def test_reads_the_systems_verdict(self):
        for answer, short in (('1\n', False), ('2\n', True), ('4\n', True), ('', False)):
            with self.subTest(answer=answer), patch('environment.sys.platform', 'darwin'), \
                    patch('environment.subprocess.run', return_value=Mock(stdout=answer)):
                self.assertEqual(environment.memory_short(), short)

    def test_unknown_or_another_system_never_holds(self):
        with patch('environment.sys.platform', 'darwin'), patch('environment.subprocess.run', side_effect=OSError):
            self.assertFalse(environment.memory_short())
        with patch('environment.sys.platform', 'linux'):
            self.assertFalse(environment.memory_short())


class EnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git('init', '-q')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.git('config', 'user.name', 'Fixture')
        (self.repo / '.gitignore').write_text('node_modules/\ndist/\n')
        (self.repo / 'seed').write_text('base')
        self.git('add', '.')
        self.git('commit', '-qm', 'fixture')
        self.base = self.git('rev-parse', 'HEAD').strip()
        self.run = self.root / 'run'
        self.work = checks.create_worktree(self.repo, self.run, 'env', 1, self.base)

    def git(self, *args, cwd=None, env=None):
        return subprocess.check_output(['git', '-C', str(cwd or self.repo), *args],
                                       env=git_env() if env is None else env, text=True, stderr=subprocess.STDOUT)

    def contamination(self):
        return {'GIT_DIR': str(self.repo / '.git'), 'GIT_WORK_TREE': str(self.repo),
                'GIT_INDEX_FILE': str(self.root / 'wrong-index'),
                'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'core.bare',
                'GIT_CONFIG_VALUE_0': 'true', 'GIT_CONFIG_PARAMETERS': "'core.bare=true'",
                'NODE_ENV': 'production', 'TMPDIR': '/nonexistent/host/tmp',
                'NPM_CONFIG_CACHE': '/nonexistent/host/cache', 'npm_config_omit': 'dev',
                'PROJECT_SETTING': 'keep-me'}

    def test_git_api_does_not_mutate_source_and_preserves_auth(self):
        source = dict(self.contamination(), GIT_SSH_COMMAND='ssh project', GIT_ASKPASS='helper')
        env = git_env(source)
        self.assertIn('GIT_DIR', source)
        self.assertNotIn('GIT_DIR', env)
        self.assertFalse(any(k.startswith('GIT_CONFIG') for k in env))
        self.assertEqual(env['GIT_SSH_COMMAND'], 'ssh project')
        self.assertEqual(env['GIT_ASKPASS'], 'helper')

    def test_git_calls_ignore_host_repository_and_config(self):
        with patch.dict(os.environ, self.contamination()):
            self.assertEqual(checks._git(self.work, 'rev-parse', '--show-toplevel').stdout.strip(), str(self.work))
            other = checks.create_worktree(self.repo, self.run, 'other', 1, self.base)
            self.assertEqual(checks._revision(other, 'HEAD'), self.base)
            self.assertTrue(checks._clean(other))
        self.assertFalse((self.root / 'wrong-index').exists())

    def probe(self):
        return [sys.executable, '-c', '''import os,tempfile,pathlib,subprocess
root=pathlib.Path.cwd()
assert os.environ['NODE_ENV']=='test'
assert os.environ['PROJECT_SETTING']=='keep-me'
assert not any(k.startswith('GIT_CONFIG') for k in os.environ)
assert 'GIT_DIR' not in os.environ
assert 'NPM_CONFIG_CACHE' not in os.environ
assert 'npm_config_omit' not in os.environ
assert pathlib.Path(tempfile.gettempdir()).is_relative_to(root)
for key in ('TMPDIR','TMP','TEMP','XDG_CACHE_HOME','npm_config_cache','PYTHONPYCACHEPREFIX','NODE_COMPILE_CACHE'):
 p=pathlib.Path(os.environ[key]); assert p.is_relative_to(root); (p/'probe').write_text('ok')
with tempfile.TemporaryDirectory() as d:
 subprocess.run(['git','init','-q',d],check=True)
 assert (pathlib.Path(d)/'.git/config').exists()
print('isolated environment verified')''']

    def test_all_commanded_checks_and_explicit_override(self):
        with patch.dict(os.environ, self.contamination()):
            result = checks.run_checks(self.work, [self.probe()] * 3 + [
                ['env', 'NODE_ENV=production', sys.executable, '-c',
                 'import os; assert os.environ["NODE_ENV"]=="production"']], self.run / 'logs', 120)
        self.assertTrue(result['passed'], result)
        self.assertEqual(len(result['results']), 4)
        # Only worktree support/config may change, never nested git-init contamination.
        self.assertNotIn(b'bare = true', (self.repo / '.git/config').read_bytes())
        self.assertTrue(checks._clean(self.work))
        self.assertFalse((self.root / 'wrong-index').exists())
        self.assertFalse((self.repo / '.pipeline-artifacts/environment').exists())

    def test_hooks_use_same_policy(self):
        task = {'expected_files': ['seed'], 'lint': self.probe(), 'tests': self.probe(), 'check': self.probe()}
        checks.install_hooks(self.work, task, {}, self.run)
        (self.work / 'seed').write_text('changed')
        self.git('add', 'seed', cwd=self.work)
        env = git_env(dict(os.environ, **self.contamination()))
        self.git('commit', '-qm', 'check hook', cwd=self.work, env=env)
        config = json.loads((self.work / '.claude/settings.local.json').read_text())
        import shlex
        command = shlex.split(config['hooks']['PostToolUse'][0]['hooks'][0]['command'])
        result = subprocess.run(command, cwd=self.work, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        logs = list((self.work / '.pipeline-artifacts/checks/hooks').glob('*.log'))
        self.assertEqual(len(logs), 3)

    def test_worktrees_have_distinct_caches_and_reject_symlink_scratch(self):
        second = checks.create_worktree(self.repo, self.run, 'second', 1, self.base)
        self.assertNotEqual(check_env(self.work)['TMPDIR'], check_env(second)['TMPDIR'])
        third = checks.create_worktree(self.repo, self.run, 'third', 1, self.base)
        (third / '.pipeline-artifacts').symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'symlink'):
            check_env(third)

    def test_tracked_dependency_symlink_is_never_rewritten(self):
        target = self.root / 'dependencies'
        target.mkdir()
        (self.work / 'node_modules').symlink_to(target, target_is_directory=True)
        self.git('add', '-f', 'node_modules', cwd=self.work)
        self.git('commit', '-qm', 'tracked symlink', cwd=self.work)
        with self.assertRaisesRegex(ValueError, 'untracked Git dependency'):
            checks.run_checks(self.work, [], self.run / 'logs', 60)
        self.assertTrue((self.work / 'node_modules').is_symlink())

    def test_setup_command_symlink_gets_local_cache_view(self):
        target = self.root / 'dependencies'
        target.mkdir()
        (target / 'package').mkdir()
        (target / '.vite-temp').mkdir()
        (target / '.vitest-cache').mkdir()
        commands = [
            [sys.executable, '-c', f'from pathlib import Path; Path("node_modules").symlink_to({str(target)!r}, target_is_directory=True)'],
            [sys.executable, '-c', 'from pathlib import Path; p=Path("node_modules"); assert not p.is_symlink(); assert (p/"package").is_symlink(); assert not (p/".vitest-cache").exists(); (p/".vite-temp").mkdir(); (p/".vite-temp/config").write_text("local")'],
        ]
        result = checks.run_checks(self.work, commands, self.run / 'logs', 60)
        self.assertTrue(result['passed'], result)
        self.assertEqual(list((target / '.vite-temp').iterdir()), [])

    @unittest.skipUnless(os.environ.get('PIPELINE_VITE_FIXTURE'), 'Set PIPELINE_VITE_FIXTURE to installed Vite/Vitest package directory')
    def test_real_vite_vitest_symlinked_dependencies(self):
        fixture = Path(os.environ['PIPELINE_VITE_FIXTURE']).resolve()
        modules = fixture / 'node_modules'
        self.assertTrue((modules / 'vite').is_dir())
        # Track the external installation inventory: no cache writes may escape.
        before = {str(p.relative_to(modules)): (p.stat().st_size, p.stat().st_mtime_ns)
                  for p in modules.rglob('*') if p.is_file()}
        files = {
            'package.json': json.dumps({'type': 'module', 'scripts': {'test': 'vitest run', 'build': 'vite build'}}),
            'vite.config.ts': "import {defineConfig} from 'vite'; export default defineConfig({test:{maxWorkers:1,minWorkers:1}});\n",
            'env.test.js': "import {test,expect} from 'vitest'; test('test environment',()=>expect(process.env.NODE_ENV).toBe('test'));\n",
            'index.html': '<script type="module" src="/main.js"></script>',
            'main.js': 'document.body.textContent = "fixture";\n',
        }
        for name, content in files.items():
            (self.work / name).write_text(content)
        self.git('add', '.', cwd=self.work)
        self.git('commit', '-qm', 'vite fixture', cwd=self.work)
        (self.work / 'node_modules').symlink_to(modules, target_is_directory=True)
        with patch.dict(os.environ, self.contamination()):
            result = checks.run_checks(self.work, [['npm', 'test'], ['env', 'NODE_ENV=production', 'npm', 'run', 'build']], self.run / 'vite-logs', 60)
        evidence = os.environ.get('PIPELINE_ENV_EVIDENCE')
        if evidence:
            dest = Path(evidence); dest.mkdir(parents=True, exist_ok=True)
            (dest / 'result.json').write_text(json.dumps(result, indent=2))
            for i, row in enumerate(result['results']):
                shutil.copyfile(row['log'], dest / f'{i}.log')
        self.assertTrue(result['passed'], result)
        self.assertFalse((self.work / 'node_modules').is_symlink())
        self.assertTrue((self.work / 'node_modules/.vite-temp').is_dir())
        self.assertTrue((self.work / 'dist/index.html').exists())
        self.assertEqual(before, {str(p.relative_to(modules)): (p.stat().st_size, p.stat().st_mtime_ns)
                                  for p in modules.rglob('*') if p.is_file()})


if __name__ == '__main__':
    unittest.main()
