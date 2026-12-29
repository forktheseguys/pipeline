import test_resume
import unittest
from common import atomic_json, load_json, ValidationError
from pathlib import Path
import pipeline
import resume


class Correction(unittest.TestCase):
    setUp = test_resume.Resume.setUp
    git = test_resume.Resume.git
    save = test_resume.Resume.save
    prepare = test_resume.Resume.prepare

    def test_corrected_blocked_and_second_resume(self):
        manifest = load_json(self.rd/'tasks.json')
        manifest['tasks'][1]['goal'] += '\n\ncorrected'
        (self.rd/'runtime/checks.py').write_text('# old runtime')
        path = self.repo/'replacement.json'
        atomic_json(path, manifest)
        result = resume.prepare(self.repo, self.rd.name, self.backend, tasks=path)
        target = Path(result['path'])
        self.assertFalse((target/'approval.json').exists())
        pipeline.go(self.repo, target.name, self.backend)
        state = load_json(target/'state.json')
        self.assertEqual(state['tasks'][0]['commit'], self.commit)
        self.assertEqual((self.rd/'runtime/checks.py').read_text(), '# old runtime')
        for module in ('checks.py', 'controller.py', 'boundaries.py'):
            self.assertEqual((target/'runtime'/module).read_bytes(), (pipeline.HERE/module).read_bytes())
        self.assertEqual(state['tasks'][1]['goal'], 'two\n\ncorrected')
        self.git('branch', state['integration_branch'], self.commit)
        state['status'] = 'blocked'
        atomic_json(target/'state.json', state)
        again = resume.prepare(self.repo, target.name, self.backend)
        pipeline.go(self.repo, again['run_id'], self.backend)
        self.assertEqual(load_json(Path(again['path'])/'state.json')['tasks'][0]['commit'], self.commit)

    def test_correction_rejects_lost_obligation(self):
        manifest = load_json(self.rd/'tasks.json')
        manifest['tasks'].pop()
        with self.assertRaises(ValidationError):
            resume.correction(load_json(self.rd/'tasks.json'), manifest, self.state)

    def test_rejects_embedded_obligation(self):
        manifest = load_json(self.rd/'tasks.json')
        manifest['tasks'][1]['goal'] = 'do not implement two'
        with self.assertRaises(ValidationError):
            resume.correction(load_json(self.rd/'tasks.json'), manifest, self.state)

    def test_merge_unfinished_obligations(self):
        import copy
        original = load_json(self.rd/'tasks.json')
        extra = copy.deepcopy(original['tasks'][1])
        extra.update(id='three', check=['echo','three'], goal='third goal', acceptance='third acceptance', expected_files=['three'])
        original['tasks'].append(extra)
        merged = copy.deepcopy(original)
        merged['tasks'].pop()
        merged['tasks'][1].update(check=['sh','-c','true && echo three'], goal='two\n\nthird goal', acceptance='two\n\nthird acceptance', expected_files=['two', 'three'])
        self.assertEqual(resume.correction(original, merged, self.state), merged)

    def test_corrected_manifest_tamper(self):
        result = self.prepare()
        target = Path(result['path'])
        manifest = load_json(target/'tasks.json')
        manifest['tasks'][1]['goal'] += ' changed after prepare'
        atomic_json(target/'tasks.json', manifest)
        with self.assertRaises(ValidationError):
            pipeline.go(self.repo, target.name, self.backend)
