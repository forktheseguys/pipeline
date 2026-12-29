"""Exercise the same local command a live reviewer receives."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import checks
import controller
import knowledge
import pipeline
import test_environment as fixtures


class AgentChecks(unittest.TestCase):
    setUp = fixtures.EnvironmentTests.setUp
    git = fixtures.EnvironmentTests.git
    contamination = fixtures.EnvironmentTests.contamination

    def test_shared_runner_ignores_foreign_git_context(self):
        with patch.dict(os.environ, self.contamination()):
            for git in (pipeline.git, controller._git, knowledge._git):
                result = git(self.work, 'rev-parse', '--show-toplevel')
                if isinstance(result, bytes):
                    result = result.decode().strip()
                self.assertEqual(result, str(self.work))

    def test_local_agent_batch_isolates_nested_workspace(self):
        app = self.work / 'app'
        app.mkdir()
        (app / 'package.json').write_text('{}')
        self.git('add', 'app', cwd=self.work)
        self.git('commit', '-qm', 'workspace', cwd=self.work)
        external = self.root / 'installed'
        external.mkdir()
        (app / 'node_modules').symlink_to(external, target_is_directory=True)
        artifacts = checks.install_artifact_access(self.work, self.run, [])
        inputs = artifacts / 'inputs'
        inputs.mkdir()
        command = ['python3', '-c', 'import os, pathlib; assert os.environ["NODE_ENV"]=="test"; pathlib.Path("app/node_modules/.vite-temp").mkdir()']
        argv = checks.stage_check_command(self.work, inputs, [command], 15)
        result = subprocess.check_output(argv, cwd=self.work, text=True,
                                         env=dict(os.environ, **self.contamination()))
        self.assertTrue(json.loads(result)['passed'])
        self.assertTrue((app/'node_modules/.vite-temp').is_dir())
        self.assertEqual(list(external.iterdir()), [])
        self.assertFalse(self.git('status', '--porcelain', cwd=self.work))
