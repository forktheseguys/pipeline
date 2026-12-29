from pathlib import Path
import json,sys,tempfile,unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from permissions import inspect_permissions
from common import ValidationError

class Permissions(unittest.TestCase):
    def test_broad_claude_allow_reported_without_exposing_commands(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);(p/'.claude').mkdir();(p/'.claude/settings.json').write_text(json.dumps({'permissions':{'allow':['Bash(*)']}}))
            result=inspect_permissions(p,{'roles':{'build':{'provider':'claude-code'}}},home=p)
            self.assertEqual(result['readiness'],'limited')
            self.assertTrue(result['inherited_broad_permissions'])
    def test_explicit_modes_reported(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d); result=inspect_permissions(p,{'roles':{'build':{'provider':'codex'},'review':{'provider':'claude-code'}}},home=p)
            self.assertEqual(result['explicit_spawn_modes'],{'build':'auto','review':'accept-edits'})
            self.assertTrue(result['unsupported'])

class AbsolutePermissions(unittest.TestCase):
    def test_absolute_wildcard_and_unrestricted_codex_reported(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d);(p/'.claude').mkdir();(p/'.codex').mkdir()
            (p/'.claude/settings.json').write_text(json.dumps({'permissions':{'allow':['Edit(//**)']}}))
            (p/'.codex/config.toml').write_text('sandbox_mode="danger-full-access"\napproval_policy="never"\n')
            result=inspect_permissions(p,{'roles':{'build':{'provider':'codex'}}},home=p)
            self.assertEqual(result['readiness'],'limited')
            self.assertIn(str(p/'.claude/settings.json'),result['inherited_broad_permissions'])
            self.assertIn(str(p/'.codex/config.toml'),result['inherited_broad_permissions'])
