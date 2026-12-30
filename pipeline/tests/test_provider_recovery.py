import copy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend import RoamBackend
from common import validate_settings, load_json, digest, ValidationError

class ProviderRecoveryTests(unittest.TestCase):
    def test_validation_and_binding(self):
        settings = dict(load_json(Path(__file__).resolve().parents[1] / 'settings.json'), project_id='p')
        original = digest(settings)
        selection = copy.deepcopy(settings['roles']['build'])
        settings['fallbacks'] = {'build': selection}
        validate_settings(settings)
        self.assertNotEqual(original, digest(settings))
        for bad in (None, [], {'summary': selection}, {'build': [selection]}, {'build': dict(selection, extra=True)}, {'review': {}}):
            settings['fallbacks'] = bad
            with self.assertRaises(ValidationError): validate_settings(settings)

    def test_fallbacks_must_be_available(self):
        selection = {'provider': 'codex', 'model': 'm', 'reasoning': 'high'}
        settings = {'project_id': 'p', 'full_access_workers': True, 'roles': {r: selection for r in ('clarify','build','review','summary')},
                    'fallbacks': {'build': dict(selection, provider='claude-code')}}
        backend = RoamBackend('/unused')
        with patch.object(backend, '_ask', return_value={'OpenAI Codex': {'models': ['m']}, 'Anthropic': {'models': ['m']}}):
            backend.validate_roles(settings)
            settings['fallbacks']['build']['model'] = 'missing'
            with self.assertRaises(ValueError): backend.validate_roles(settings)
            settings['fallbacks']['build'].update(model='m', provider='elsewhere')
            with self.assertRaises(ValueError): backend.validate_roles(settings)
