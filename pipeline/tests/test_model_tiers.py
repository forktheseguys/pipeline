import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend import RoamBackend, FakeBackend
from model_tiers import candidates, validate_tiers


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.tiers = [{'provider': 'claude-code', 'model': 'claude-fable-5-2'},
                      {'provider': 'claude-code', 'model': 'sonnet'},
                      {'provider': 'codex', 'model': 'astra'}]
        self.settings = {'project_id': 'p', 'full_access_workers': True, 'model_tiers': self.tiers,
                         'roles': {role: dict(self.tiers[-1], reasoning=effort)
                                   for role, effort in [('clarify', 'high'), ('build', 'medium'),
                                                        ('review', 'high'), ('summary', 'low')]}}
        self.offered = {'Anthropic': {'models': ['claude-fable-5-2', 'sonnet']}, 'OpenAI Codex': {'models': ['astra']}}
        self.backend = RoamBackend('/unused')
        self.backend._ask = Mock(side_effect=lambda op: self.offered)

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
        self.backend._ask.assert_not_called()

    def test_a_model_that_is_not_offered_is_skipped(self):
        self.offered['Anthropic']['models'].remove('claude-fable-5-2')
        self.backend.validate_roles(self.settings)
        self.assertEqual(self.choose()['model'], 'sonnet')
        del self.offered['Anthropic']  # Signed out.
        self.assertEqual(self.choose('summary')['model'], 'astra')
        self.offered.clear()
        with self.assertRaisesRegex(ValueError, 'clarify: no available approved'):
            self.backend.validate_roles(self.settings, roles=('clarify',))

    def test_nothing_is_available_without_an_answer_or_the_opt_in(self):
        self.settings['full_access_workers'] = False
        with self.assertRaises(ValueError): self.choose()
        self.settings['full_access_workers'] = True
        self.backend._ask.side_effect = RuntimeError('no answer')
        with self.assertRaises(ValueError): self.choose()

    def test_unknown_reasoning_is_refused(self):
        self.settings['roles']['summary']['reasoning'] = 'extreme'
        self.backend.validate_roles(self.settings, roles=('clarify',))
        with self.assertRaisesRegex(ValueError, 'summary'): self.backend.validate_roles(self.settings)
