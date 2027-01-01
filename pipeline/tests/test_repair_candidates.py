"""Synthetic replay of candidate preservation; no providers or live projects."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import checks
import candidates


class Replay(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name).resolve() / 'repo'
        self.repo.mkdir()
        self.git('init', '-q')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.invalid')
        (self.repo / 'answer.txt').write_text('seed\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'B')
        self.base = self.git('rev-parse', 'HEAD').strip()
        self.rd = Path(self.tmp.name).resolve() / 'run'
        self.work = checks.create_worktree(self.repo, self.rd, 'a', 1, self.base)
        self.task = dict(id='a', goal='Write answer', acceptance='K1 preserve header and K2 return 42',
                         expected_files=['answer.txt'], dependencies=[], spec_digest='a' * 64,
                         lint=['python3', '-c', 'pass'], tests=['python3', '-c', 'pass'],
                         check=['python3', '-c', 'pass'])
        self.commit('answer.txt', 'header\n41\n')
        self.stop = self.rd / 'stop.json'
        self.stop.write_text(json.dumps(dict(thread='worker-1', worker='terminated',
                                             subprocesses='terminated', worktree=str(self.work))))

    def git(self, *args, cwd=None):
        return checks._git(cwd or self.repo, *args).stdout

    def commit(self, name, content):
        (self.work / name).write_text(content)
        self.git('add', name, cwd=self.work)
        self.git('commit', '-qm', 'candidate', cwd=self.work)

    def binding(self):
        candidate = self.git('rev-parse', 'HEAD', cwd=self.work).strip()
        return dict(task=copy.deepcopy(self.task), origin='original-a', run='run', attempt=1,
                    base=self.base, candidate=candidate, head=candidate,
                    tree=self.git('rev-parse', candidate + '^{tree}').strip(),
                    diff_digest=candidates.diff_digest(self.repo, self.base, candidate),
                    contract_digest=candidates.contract_digest(self.task),
                    worktree=str(self.work), owner=checks._owned(self.repo, self.work, self.rd, self.base),
                    thread='worker-1', stop='stop.json')

    def test_private_seed(self):
        binding = self.binding()
        receipt = candidates.preserve(self.repo, self.rd, binding)
        self.assertTrue(receipt['ref'].startswith('refs/pipeline/rejected/'))
        self.assertEqual(receipt, candidates.preserve(self.repo, self.rd, binding))
        hook = self.rd / 'hooks-fixture'
        hook.mkdir()
        marker = self.rd / 'hook-ran'
        script = hook / 'post-checkout'
        script.write_text('#!/bin/sh\ntouch "' + str(marker) + '"\n')
        script.chmod(0o755)
        checks.cleanup_worktree(self.repo, self.work, self.rd, self.base)
        self.git('config', 'core.hooksPath', str(hook))
        task = dict(self.task, repair_strategy={'approach': 'new'}, extra_builds=1)
        work = candidates.seed(self.repo, self.rd, receipt, task, self.base)
        self.assertEqual(self.git('rev-parse', 'HEAD', cwd=work).strip(), self.base)
        self.assertEqual(self.git('write-tree', cwd=work).strip(), binding['tree'])
        self.assertEqual((work / 'answer.txt').read_bytes(), b'header\n41\n')
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)
        (work / 'answer.txt').write_text('header\n42\n')
        self.git('add', 'answer.txt', cwd=work)
        self.git('commit', '-qm', 'D', cwd=work)
        self.assertEqual(self.git('rev-parse', 'HEAD^', cwd=work).strip(), self.base)
        self.assertNotIn(binding['candidate'], self.git('rev-list', 'HEAD', cwd=work))
        print(json.dumps({'case': 'private_seed', 'base': self.base,
                          'candidate': binding['candidate'], 'tree': binding['tree'],
                          'repair': self.git('rev-parse', 'HEAD', cwd=work).strip(),
                          'ref': receipt['ref'], 'diff_digest': binding['diff_digest']}))
        second = candidates.seed(self.repo, self.rd, receipt, task, self.base)
        self.assertNotEqual(second, work)
        self.assertFalse(marker.exists())

    def test_scope_and_integrity(self):
        good = self.binding()
        receipt = candidates.preserve(self.repo, self.rd, good)
        for field in ('base', 'tree', 'candidate', 'contract_digest'):
            with self.subTest(field=field):
                bad = copy.deepcopy(receipt)
                bad['binding'][field] = '0' * len(good[field])
                with self.assertRaises(ValueError):
                    candidates.seed(self.repo, self.rd, bad, self.task, self.base)
        for field, value in [('acceptance', 'weakened'), ('expected_files', ['*']), ('spec_digest', 'b'*64)]:
            with self.subTest(contract=field):
                task = dict(self.task, **{field: value})
                with self.assertRaises(ValueError):
                    candidates.seed(self.repo, self.rd, receipt, task, self.base)
        with self.assertRaises(ValueError):
            candidates.seed(self.repo, self.rd, receipt, self.task, good['candidate'])
        (self.work / 'answer.txt').write_text('dirty')
        with self.assertRaises(ValueError):
            candidates.seed(self.repo, self.rd, receipt, self.task, self.base)
        self.git('reset', '--hard', good['candidate'], cwd=self.work)
        self.commit('outside.txt', 'outside\n')
        self.git('rm', 'outside.txt', cwd=self.work)
        self.git('commit', '-qm', 'revert outside', cwd=self.work)
        with self.assertRaises(ValueError):
            candidates.preserve(self.repo, self.rd, self.binding())
        self.git('reset', '--hard', good['candidate'], cwd=self.work)
        self.git('replace', good['candidate'], self.base)
        with self.assertRaisesRegex(ValueError, 'Replacement'):
            candidates.seed(self.repo, self.rd, receipt, self.task, self.base)
        self.git('replace', '-d', good['candidate'])
        self.git('checkout', '--orphan', 'unrelated', cwd=self.work)
        self.git('commit', '-qm', 'unrelated', cwd=self.work)
        with self.assertRaisesRegex(ValueError, 'not a descendant'):
            candidates.preserve(self.repo, self.rd, self.binding())
        self.git('checkout', '--detach', good['candidate'], cwd=self.work)
        report = self.rd / 'report.json'
        report.write_text(json.dumps({'commit': self.base}))
        with self.assertRaisesRegex(ValueError, 'Report revision'):
            candidates.preserve(self.repo, self.rd, dict(good, report='report.json'))
        owner = checks._record_path(self.rd, self.work)
        owner_data = owner.read_text()
        owner.write_text('{}')
        with self.assertRaises(ValueError):
            candidates.seed(self.repo, self.rd, receipt, self.task, self.base)
        owner.write_text(owner_data)
        for name in ['../outside', '.git/config', '.pipeline-artifacts/output', 'answer?.txt']:
            with self.subTest(path=name), self.assertRaises(ValueError):
                candidates.contract_digest(dict(self.task, expected_files=[name]))
        path = self.rd / receipt['receipt']
        data = path.read_text()
        path.unlink()
        target = self.rd / 'redirect.json'
        target.write_text(data)
        path.symlink_to(target)
        with self.assertRaises(ValueError):
            candidates.seed(self.repo, self.rd, receipt, self.task, self.base)
        path.unlink()
        path.write_text(data)
        self.git('symbolic-ref', receipt['ref'], 'refs/heads/unrelated')
        with self.assertRaisesRegex(ValueError, 'Symbolic'):
            candidates.seed(self.repo, self.rd, receipt, self.task, self.base)
        self.git('symbolic-ref', '--delete', receipt['ref'])
        self.git('update-ref', receipt['ref'], self.base)
        with self.assertRaises(ValueError):
            candidates.seed(self.repo, self.rd, receipt, self.task, self.base)

    def test_open_scope_keeps_real_names_and_refuses_reserved_ones(self):
        self.task['expected_files'] = ['*']
        self.commit('[slug].txt', 'a route\n')
        receipt = candidates.preserve(self.repo, self.rd, self.binding())
        work = candidates.seed(self.repo, self.rd, receipt, self.task, self.base)
        self.assertEqual((work / '[slug].txt').read_text(), 'a route\n')
        with self.assertRaises(ValueError):
            candidates.contract_digest(dict(self.task, expected_files=['*', 'answer.txt']))
        (self.work / '.claude').mkdir()
        (self.work / '.claude/settings.local.json').write_text('{}')
        self.git('add', '-f', '.claude/settings.local.json', cwd=self.work)
        self.git('commit', '-qm', 'reserved', cwd=self.work)
        with self.assertRaisesRegex(ValueError, 'Reserved'):
            candidates.preserve(self.repo, self.rd, self.binding())

    def test_deletions_renames_binary_and_merges(self):
        self.git('reset', '--hard', self.base, cwd=self.work)
        self.git('mv', 'answer.txt', 'renamed.txt', cwd=self.work)
        self.git('commit', '-qm', 'rename', cwd=self.work)
        with self.assertRaisesRegex(ValueError, 'scope'):
            candidates.preserve(self.repo, self.rd, self.binding())
        self.task['expected_files'] = ['answer.txt', 'renamed.txt']
        (self.work / 'renamed.txt').write_bytes(b'header\x00\xff\n')
        self.git('add', '.', cwd=self.work)
        self.git('commit', '-qm', 'binary', cwd=self.work)
        b = self.binding()
        receipt = candidates.preserve(self.repo, self.rd, b)
        seeded = candidates.seed(self.repo, self.rd, receipt, self.task, self.base)
        self.assertFalse((seeded / 'answer.txt').exists())
        self.assertEqual((seeded / 'renamed.txt').read_bytes(), b'header\x00\xff\n')
        self.assertEqual(self.git('write-tree', cwd=seeded).strip(), b['tree'])
        self.git('checkout', '-b', 'side', self.base, cwd=self.work)
        self.commit('answer.txt', 'side\n')
        side = self.git('rev-parse', 'HEAD', cwd=self.work).strip()
        self.git('checkout', '--detach', b['candidate'], cwd=self.work)
        self.git('merge', '--no-ff', '-s', 'ours', '-m', 'merge', side, cwd=self.work)
        with self.assertRaises(ValueError):
            candidates.preserve(self.repo, self.rd, self.binding())

    def test_interrupted_ref(self):
        binding = self.binding()
        real = candidates._create_ref
        with mock.patch.object(candidates, '_create_ref', side_effect=RuntimeError('before')):
            with self.assertRaises(RuntimeError):
                candidates.preserve(self.repo, self.rd, binding)
        def after(*args):
            real(*args)
            raise RuntimeError('after')
        with mock.patch.object(candidates, '_create_ref', side_effect=after):
            with self.assertRaises(RuntimeError):
                candidates.preserve(self.repo, self.rd, binding)
        receipt = candidates.preserve(self.repo, self.rd, binding)
        self.assertEqual(receipt, candidates.preserve(self.repo, self.rd, binding))
        self.assertEqual(len(list((self.rd / 'attempts').rglob('candidate-receipt.json'))), 1)
        receipt_path = self.rd / receipt['receipt']
        saved = receipt_path.read_text()
        receipt_path.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'Conflicting preservation receipt'):
            candidates.preserve(self.repo, self.rd, binding)
        receipt_path.write_text(saved)
        intent_path = receipt_path.with_name('candidate-intent.json')
        intent = intent_path.read_text()
        intent_path.unlink()
        with self.assertRaisesRegex(ValueError, 'Unexpected ref'):
            candidates.preserve(self.repo, self.rd, binding)
        intent_path.write_text(intent)
        self.stop.write_text('{}')
        with self.assertRaises(ValueError):
            candidates.preserve(self.repo, self.rd, binding)
        self.assertEqual(self.git('rev-parse', receipt['ref']).strip(), binding['candidate'])


if __name__ == '__main__':
    unittest.main()
