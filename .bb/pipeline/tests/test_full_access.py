from pathlib import Path
import os, sys, unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pipeline, backend, permissions

class FullAccess(unittest.TestCase):
    def test_only_explicit_checkout(self):
        root = Path.cwd().resolve()
        with patch.object(pipeline, '_base_settings', side_effect=lambda repo: dict(full_access_workers=True)), patch.dict(os.environ, BB_PIPELINE_FULL_ACCESS_ROOT=str(root)):
            self.assertTrue(pipeline.settings_for(root)['full_access_workers'])
            self.assertNotIn('full_access_workers', pipeline.settings_for(root.parent))

    def test_all_roles_and_tiers(self):
        for provider, default in [('codex','auto'), ('claude-code','accept-edits')]:
            choice = dict(provider=provider, model='m', reasoning='high')
            for enabled, expected in [(False,default),(True,'full')]:
                roles = dict.fromkeys(('clarify','build','review','summary'),choice)
                s = dict(project_id='p', roles=roles, model_tiers=[choice], full_access_workers=enabled)
                report = permissions.inspect_permissions(Path.cwd(), s)
                self.assertEqual(report['tier_permission_modes'][provider],expected)
                for role in roles:
                    self.assertEqual(report['explicit_spawn_modes'][role],expected)
                    b = backend.BBBackend()
                    with patch.object(b,'_call',return_value={'id':'t'}) as call:
                        b.spawn(role,s,'work','prompt','title')
                        args = call.call_args.args
                        self.assertEqual(args[args.index('--permission-mode')+1],expected)
