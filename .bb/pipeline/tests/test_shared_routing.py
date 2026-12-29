"""Check the real shared order, without calling providers or starting workers."""
from datetime import datetime
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pipeline
from backend import BBBackend
from common import load_json, validate_settings


class SharedRouting(unittest.TestCase):
    def test_calendar_and_subscription_windows_for_every_role(self):
        settings = validate_settings(load_json(pipeline.HERE / 'settings.json'))
        backend = BBBackend()
        windows = {'claude-code': {'windows': []}, 'codex': {'windows': []}}

        def metadata(*args):
            if args == ('settings', 'usage'):
                return windows
            if args == ('provider', 'list'):
                return [dict(id=p, available=True, capabilities={'permissionModes': ['auto', 'accept-edits']})
                        for p in windows]
            self.assertEqual(args[:2], ('provider', 'models'))
            return [dict(id=t['model'], supportedReasoningEfforts=['low', 'medium', 'high'])
                    for t in settings['model_tiers'] if t['provider'] == args[2]]

        with patch.object(backend, '_call', side_effect=metadata), patch('model_tiers.datetime', wraps=datetime) as clock:
            def check(instant, expected):
                clock.now.return_value = datetime.fromisoformat(instant)
                for role, base in settings['roles'].items():
                    choice = backend.select_role(settings, role)
                    self.assertEqual(choice['model'], expected)
                    self.assertEqual(choice['reasoning'], base['reasoning'])

            check('2026-12-23T23:59:59+01:00', 'claude-opus-5-6')
            # Without the leader, dates and usage windows decide the rest.
            self.assertEqual(settings['model_tiers'].pop(0)['model'], 'claude-opus-5-6')
            check('2026-12-23T23:59:59+01:00', 'gpt-6.3-astra')
            thursday = '2026-12-24T00:00:00+01:00'
            check(thursday, 'claude-fable-5-2')
            windows['claude-code']['windows'] = [dict(usedPercent=100, model='fable')]
            check(thursday, 'gpt-6.3-astra')
            windows['codex']['windows'] = [dict(usedPercent=100)]
            check(thursday, 'claude-opus-5-5')
            windows['claude-code']['windows'] = [dict(usedPercent=100)]
            with self.assertRaises(ValueError):
                backend.select_role(settings, 'build')
