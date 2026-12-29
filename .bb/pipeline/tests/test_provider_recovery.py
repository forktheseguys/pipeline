import copy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend import BBBackend
from common import validate_settings, load_json, digest, ValidationError

class ProviderRecoveryTests(unittest.TestCase):
    def inspect(self, code, **failure):
        payload = {'thread': {'status': 'error', 'runtime': {'failure': dict(code=code, **failure)}}}
        with patch.object(BBBackend, '_call', return_value=payload):
            return BBBackend().inspect('t')

    def test_metadata(self):
        self.assertEqual(self.inspect('context_length_exceeded')['failure_class'], 'context_exhausted')
        self.assertEqual(self.inspect('quota_exceeded')['limit_kind'], 'quota')
        self.assertEqual(self.inspect('provider_limit')['limit_kind'], 'unknown')
        result = self.inspect('rate_limit', retry_after_seconds=125)
        self.assertEqual((result['limit_kind'], result['retry_after_seconds']), ('rate', 125))
        for delay in (True, -1, 0, '12', float('inf'), float('nan')):
            self.assertNotIn('retry_after_seconds', self.inspect('rate_limit', retry_after_seconds=delay))
        self.assertEqual(self.inspect('permission_denied', message='rate limit context exhausted')['failure_class'], 'permission')

    def test_permission_priority(self):
        with patch.object(BBBackend, '_call', return_value={'thread': {'status': 'waiting_for_permission', 'errorCode': 'rate_limit'}}):
            self.assertEqual(BBBackend().inspect('t')['failure_class'], 'permission')

    def test_validation_and_binding(self):
        settings = load_json(Path(__file__).resolve().parents[1] / 'settings.json')
        original = digest(settings)
        selection = copy.deepcopy(settings['roles']['build'])
        settings['fallbacks'] = {'build': selection}
        validate_settings(settings)
        self.assertNotEqual(original, digest(settings))
        for bad in (None, [], {'summary': selection}, {'build': [selection]}, {'build': dict(selection, extra=True)}, {'review': {}}):
            settings['fallbacks'] = bad
            with self.assertRaises(ValidationError): validate_settings(settings)

    def test_fallback_catalog_and_permissions(self):
        selection = {'provider': 'codex', 'model': 'm', 'reasoning': 'high'}
        settings = {'project_id': 'p', 'roles': {r: selection for r in ('clarify','build','review','summary')}, 'fallbacks': {'build': dict(selection, provider='alternate')}}
        def call(*args):
            if args == ('provider','list'):
                return [{'id': p, 'available': True, 'capabilities': {'permissionModes': ['auto']}} for p in ('codex','alternate')]
            return [{'id':'m', 'supportedReasoningEfforts':['high']}]
        with patch.object(BBBackend, '_call', side_effect=call):
            BBBackend().validate_roles(settings)
            settings['fallbacks']['build']['model'] = 'missing'
            with self.assertRaises(ValueError): BBBackend().validate_roles(settings)
            settings['fallbacks']['build']['provider'] = 'unavailable'
            with self.assertRaises(ValueError): BBBackend().validate_roles(settings)
