import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import validate_boundaries, ValidationError


class BoundariesTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        self.write('types.ts', 'export type Kind = "a" | "b";\n')
        self.write('index.ts', 'export { Kind as Choice } from "./types";\n')
        self.write('map.ts', 'import type { Choice } from "./index";\nexport const labels: Record<Choice, string> = {a: "A", b: "B"};\n')
        self.git('init', '-q')
        self.git('add', '.')
        # Synthetic checkpoint in an isolated fixture; no project commit is made.
        tree = self.git('write-tree')
        self.sha = self.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit-tree', tree, '-m', 'fixture')
        self.manifest = {'tasks': [self.task('union', ['types.ts'], 'Extend Kind with c'), self.task('mapping', ['map.ts'], 'Update labels')], 'integration_checks': [['true']]}

    def write(self, name, text):
        (self.repo / name).write_text(text)

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.repo), *args], text=True).strip()

    def task(self, name, files, goal):
        return dict(id=name, expected_files=files, goal=goal, acceptance='Checks pass', dependencies=[], lint=['true'], tests=['true'], check=['true'])

    def test_parallel_and_later_rejected(self):
        for deps in ([], ['union']):
            self.manifest['tasks'][1]['dependencies'] = deps
            with self.assertRaisesRegex(ValidationError, 'atomic task'):
                validate_boundaries(self.repo, self.manifest, self.sha)

    def test_atomic_and_compatible_parallel(self):
        self.manifest['tasks'][0]['expected_files'].append('map.ts')
        self.assertIs(validate_boundaries(self.repo, self.manifest, self.sha), self.manifest)
        self.manifest['tasks'][0]['expected_files'].remove('map.ts')
        self.manifest['tasks'][0]['goal'] = 'Document Kind'
        validate_boundaries(self.repo, self.manifest, self.sha)

    def test_missing_owner_and_already_accepted_provider(self):
        self.manifest['tasks'].pop()
        with self.assertRaisesRegex(ValidationError, 'no declared owner'):
            validate_boundaries(self.repo, self.manifest, self.sha)
        validate_boundaries(self.repo, self.manifest, self.sha, {'union'})

    def test_checkpoint_not_worktree(self):
        self.write('map.ts', '')
        with self.assertRaises(ValidationError):
            validate_boundaries(self.repo, self.manifest, self.sha)

    def test_schema_inferred_union(self):
        self.write('types.ts', 'const kindSchema = z.enum(["a","b"]); export type Kind = z.infer<typeof kindSchema>;')
        self.git('add', '.')
        sha = self.git('-c', 'user.name=Fixture', '-c', 'user.email=a@example.invalid', 'commit-tree', self.git('write-tree'), '-m', 'schema')
        self.manifest['tasks'][0]['goal'] = 'Add c to kindSchema'
        with self.assertRaisesRegex(ValidationError, 'map.ts'):
            validate_boundaries(self.repo, self.manifest, sha)

    def test_actual_tsc(self):
        tsc = os.environ.get('TSC_PATH') or shutil.which('tsc')
        if not tsc or not Path(tsc).exists():
            self.skipTest('Set TSC_PATH to run the real TypeScript compiler fixture')
        def check():
            return subprocess.run(['node', tsc, '--noEmit', '--strict', 'map.ts'], cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(check().returncode, 0)
        self.write('types.ts', 'export type Kind = "a" | "b" | "c";\n')
        broken = check()
        self.assertNotEqual(broken.returncode, 0)
        self.assertIn("Property 'c' is missing", broken.stdout)
        self.write('map.ts', 'import type { Choice } from "./index";\nexport const labels: Record<Choice, string> = {a: "A", b: "B", c: "C"};\n')
        self.assertEqual(check().returncode, 0)
