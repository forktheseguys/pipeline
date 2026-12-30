import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from common import *

class Contracts(unittest.TestCase):
    def manifest(self):
        return {'tasks':[{'id':'one','goal':'add value','acceptance':'value is 42','dependencies':[],
                'expected_files':['answer.txt'],'lint':['true'],'tests':['true'],'check':['true']}],
                'integration_checks':[['true']]}
    def test_dependency_cycle(self):
        m=self.manifest(); m['tasks'][0]['dependencies']=['one']
        with self.assertRaises(ValidationError):validate_manifest(m)
    def test_path_escape(self):
        for path in ['../x','/tmp/x','.git/config','a//b','foo*']:
            m=self.manifest(); m['tasks'][0]['expected_files']=[path]
            with self.assertRaises(ValidationError):validate_manifest(m)
    def test_command_is_argv(self):
        m=self.manifest(); m['tasks'][0]['check']='echo yes'
        with self.assertRaises(ValidationError):validate_manifest(m)
    def test_report_limit_and_commit_binding(self):
        r={'status':'accepted','files':['x'],'check_result':'pass','problem':'none','commit':'a'*40}
        validate_report(r,'review','a'*40)
        with self.assertRaises(ValidationError):validate_report(r,'review','b'*40)
        r['problem']='word '*81
        with self.assertRaises(ValidationError):validate_report(r,'review')
    def test_approval_invalidates(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d); (p/'spec.md').write_text('v1'); atomic_json(p/'tasks.json',self.manifest())
            before=approval_hash(p,{})
            (p/'spec.md').write_text('v2'); self.assertNotEqual(before,approval_hash(p,{}))
    def test_lock_excludes_and_releases(self):
        with tempfile.TemporaryDirectory() as d:
            with lock(Path(d)/'lock'):
                with self.assertRaises(ValidationError):
                    with lock(Path(d)/'lock'): pass
            with lock(Path(d)/'lock'): pass
    def test_hard_caps(self):
        s=dict(load_json(Path(__file__).resolve().parents[1]/'settings.json'),project_id='p')
        validate_settings(s); s['limits']['max_attempts']=4
        with self.assertRaises(ValidationError):validate_settings(s)

if __name__=='__main__':unittest.main()
