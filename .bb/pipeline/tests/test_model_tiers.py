import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend import BBBackend, FakeBackend
from model_tiers import candidates, validate_tiers


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.tiers = [{'provider': 'claude-code', 'model': 'claude-fable-5-2'},
                      {'provider': 'claude-code', 'model': 'sonnet'},
                      {'provider': 'codex', 'model': 'astra'}]
        self.settings = {'project_id': 'p', 'model_tiers': self.tiers,
                         'roles': {role: dict(self.tiers[-1], reasoning=effort)
                                   for role, effort in [('clarify', 'high'), ('build', 'medium'),
                                                        ('review', 'high'), ('summary', 'low')]}}
        self.providers = [{'id': name, 'available': True, 'capabilities': {'permissionModes': [mode]}}
                          for name, mode in [('claude-code', 'accept-edits'), ('codex', 'auto')]]
        self.windows = []
        self.catalog = [dict(id=t['model'], supportedReasoningEfforts=['high', 'medium', 'low'])
                        for t in self.tiers]
        self.backend = BBBackend()
        self.backend._call = Mock(side_effect=self.call)

    def call(self, *args):
        if args == ('provider', 'list'):
            return self.providers
        if args == ('settings', 'usage'):
            return {'claude-code': {'windows': self.windows, 'accountEmail': 'private'}}
        self.assertEqual(args[:2], ('provider', 'models'))
        if '--selected-model' in args:
            return [dict(id=args[-1], supportedReasoningEfforts=[{'reasoningEffort': 'high'}])]
        return self.catalog

    def choose(self, role='clarify', after=None):
        return self.backend.select_role(self.settings, role, after)

    def test_validation(self):
        validate_tiers({})
        for invalid in [[], None, {}, [1], [{}], [dict(self.tiers[0], provider=' ')],
                        self.tiers * 2, [dict(self.tiers[0], reasoning='high')],
                        [dict(self.tiers[0], not_before='2030-01-01T00:00:00')]]:
            with self.assertRaises(ValueError):
                validate_tiers({'model_tiers': invalid})

    def test_order_and_approval(self):
        self.tiers[0]['not_before'] = '2999-01-01T00:00:00+02:00'
        for role, base in self.settings['roles'].items():
            approved = candidates(self.settings, role)
            self.assertEqual(approved, [dict(t, reasoning=base['reasoning'])
                                        for t in [dict(provider='claude-code', model='claude-fable-5-2'),
                                                  *self.tiers[1:]]])
            for backend in [FakeBackend(), self.backend]:
                self.assertEqual(backend.select_role(self.settings, role), approved[1])
                self.assertEqual(backend.select_role(self.settings, role, approved[1]), approved[2])
                for prior in (approved[2], {'model': 'unknown'}):
                    with self.assertRaises(ValueError):
                        backend.select_role(self.settings, role, prior)

    def test_legacy(self):
        del self.settings['model_tiers']
        self.assertEqual(self.choose(), self.settings['roles']['clarify'])
        self.backend._call.assert_not_called()

    def test_windows(self):
        self.windows.extend([dict(usedPercent=100, resetsAt='2000-01-01T00:00:00Z'),
                             dict(usedPercent=99)])
        self.assertEqual(self.choose()['model'], 'claude-fable-5-2')
        self.windows.append(dict(usedPercent=100, model='fable', resetsAt='2999-01-01T00:00:00Z'))
        self.assertEqual(self.choose()['model'], 'sonnet')
        self.windows.append(dict(usedPercent=100))
        self.assertEqual(self.choose()['model'], 'astra')

    def test_preflight(self):
        self.catalog.pop(0)
        self.catalog[0]['supportedReasoningEfforts'] = ['low']
        self.backend.validate_roles(self.settings)
        self.assertEqual(self.choose()['model'], 'astra')
        self.providers[0]['capabilities']['permissionModes'] = ['auto']
        self.assertEqual(self.choose('summary')['model'], 'astra')
        self.providers.pop()
        with self.assertRaisesRegex(ValueError, 'no available approved'):
            self.backend.validate_roles(self.settings)

    def test_catalog_failure(self):
        def read(*args):
            if args[:3] == ('provider', 'models', 'claude-code'):
                raise RuntimeError('catalog unavailable')
            return self.call(*args)
        self.backend._call.side_effect = read
        self.assertEqual(self.choose()['model'], 'astra')

    def test_reasoning_discovery(self):
        self.catalog[0]['supportedReasoningEfforts'] = []
        self.assertEqual(self.choose()['model'], 'claude-fable-5-2')
        self.assertEqual(self.choose('summary')['model'], 'sonnet')

    def test_unavailable(self):
        for error, code in [('Model "abc" is unavailable', None), ('', 'model_not_found')]:
            self.backend._call = Mock(return_value={'thread': dict(status='error', error=error,
                                                                   errorCode=code)})
            info = self.backend.inspect('t')
            self.assertEqual((info['failure_class'], info['limit_kind']), ('provider_limit', 'unavailable'))
        self.backend._call = Mock(return_value={'thread': dict(status='error', error='service unavailable')})
        self.assertEqual(self.backend.inspect('t')['failure_class'], 'infrastructure')

    def test_role_specific_availability(self):
        for entry in self.catalog:
            entry['supportedReasoningEfforts'] = ['low']
        self.backend.validate_roles(self.settings, roles=('summary',))
        with self.assertRaisesRegex(ValueError, 'clarify'):
            self.backend.validate_roles(self.settings, roles=('clarify',))

    def test_signed_out_provider_is_skipped(self):
        def read(*args):
            if args == ('settings', 'usage'):
                return {'claude-code': {'status': 'unauthenticated'}}
            return self.call(*args)
        self.backend._call.side_effect = read
        self.assertEqual(self.choose()['model'], 'astra')
