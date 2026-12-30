"""Check the shipped order, without calling providers or starting workers."""
from datetime import datetime
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pipeline
from backend import PROVIDERS, RoamBackend


class SharedRouting(unittest.TestCase):
    def test_dates_and_offered_models_for_every_role(self):
        settings = pipeline.settings_for('/nowhere')
        settings['full_access_workers'] = True
        offered = {name: {'models': [t['model'] for t in settings['model_tiers'] if t['provider'] == key]}
                   for key, name in PROVIDERS.items()}
        backend = RoamBackend('/unused')
        with patch.object(backend, '_ask', return_value=offered), patch('model_tiers.datetime', wraps=datetime) as clock:
            def check(instant, expected):
                clock.now.return_value = datetime.fromisoformat(instant)
                for role, base in settings['roles'].items():
                    choice = backend.select_role(settings, role)
                    self.assertEqual(choice['model'], expected)
                    self.assertEqual(choice['reasoning'], base['reasoning'])

            wednesday, thursday = '2026-12-23T23:59:59+01:00', '2026-12-24T00:00:00+01:00'
            check(wednesday, 'claude-opus-5-6')
            offered['Anthropic']['models'].remove('claude-opus-5-6')
            check(wednesday, 'gpt-6.3-astra')
            check(thursday, 'claude-fable-5-2')
            offered['Anthropic']['models'].clear()
            check(thursday, 'gpt-6.3-astra')
            offered['OpenAI Codex']['models'].clear()
            with self.assertRaises(ValueError):
                backend.select_role(settings, 'build')
