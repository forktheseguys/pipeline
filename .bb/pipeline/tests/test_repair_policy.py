import copy
from pathlib import Path
import sys
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import repair_policy as policy


def case(criterion='K2', outcome='failed', **kw):
    return dict(criterion=criterion, check='check-answer', path='answer.txt', location='value',
                input='header\n41', expected='42', actual='41', outcome=outcome, **kw)


def obs(*cases, **kw):
    return dict(dict(cases=list(cases), independent=True), **kw)


class Replay(unittest.TestCase):
    def test_regression_matrix(self):
        a = case()
        b = dict(a, path='/tmp/job/answer.txt', location='value:99', timestamp=999, label='new')
        self.assertEqual(policy.fingerprint(a), policy.fingerprint(b))
        self.assertNotEqual(policy.fingerprint(a), policy.fingerprint(case('K1')))
        self.assertNotEqual(policy.fingerprint(a), policy.fingerprint(dict(a, check='other')))
        m = policy.matrix([obs(case('K1'), a), obs(b), obs(), obs(a)])
        self.assertEqual(len(m['cases']), 2)
        self.assertEqual(len(m['outstanding']), 2)
        conflict = policy.matrix([obs(a, case(outcome='passed'))])
        self.assertEqual(len(conflict['outstanding']), 1)
        m = policy.matrix([obs(a), obs(case(outcome='passed'), independent=False)])
        self.assertEqual(len(m['outstanding']), 1)

    def test_advisory_never_hides_a_defect(self):
        note = case(outcome='advisory')
        m = policy.matrix([obs(case()), obs(note)])
        self.assertEqual((m['cases'][0]['status'], m['outstanding']), ('advisory', []))
        for batches in ([obs(case(), note)], [obs(note), obs(case())], [obs(note), obs(case(outcome='unknown'))],
                        [obs(case()), obs(note, independent=False)]):
            self.assertEqual(len(policy.matrix(batches)['outstanding']), 1)
        self.assertEqual(policy.matrix([obs(note), obs(case(outcome='passed'))])['cases'][0]['status'], 'passed')

    def test_progress_gate(self):
        p = dict(confirmed_builds=1, observations=[obs(case())], cause='defect')
        d = policy.decide(p, {})
        self.assertEqual(d['action'], 'repair')
        self.assertTrue(d['audit']['reproduce'])
        p.update(confirmed_builds=2, observations=[obs(case()), obs(case())])
        self.assertEqual(policy.decide(p,{})['action'], 'change_strategy')
        self.assertTrue(policy.decide(p,{})['audit']['complete'])
        p['observations'] = [obs(case('K1'),case()), obs(case('K1','passed'),case())]
        self.assertEqual(policy.decide(p,{})['action'], 'repair')
        p['observations'].append(obs(case(),case('K3')))
        self.assertEqual(policy.decide(p,{})['action'], 'change_strategy')
        p['strategy'] = {'approved':True, 'changed':True, 'id':'s2', 'previous_id':'s1', 'after_observation':3}
        self.assertEqual(policy.decide(p,{})['action'], 'repair')
        p['strategy']['id'] = 's1'
        self.assertEqual(policy.decide(p,{})['action'], 'change_strategy')

    def test_limits_and_causes(self):
        p = dict(confirmed_builds=2, cause='defect')
        self.assertEqual(policy.decide(p,{})['remaining'], 1)
        self.assertEqual(policy.decide(p,{'max_attempts':2})['action'], 'stop')
        p['confirmed_builds'] = 3
        self.assertEqual(policy.decide(p,{})['remaining'], 0)
        self.assertEqual(policy.decide(p,{})['action'], 'stop')
        p['confirmed_builds'] = 1
        for cause, action in [('invalid_review','replace_review'), ('permission','pause'), ('environment','pause'),
                              ('context_loss','reuse'), ('unsuitable','rebuild'), ('scope_conflict','clarify'),
                              ('uncertain','quarantine')]:
            p.update(cause=cause, candidate_verified=True, rebuild_authorized=True)
            self.assertEqual(policy.decide(p,{})['action'], action)
        p.update(cause='defect', spawns=27)
        self.assertEqual(policy.decide(p,{'max_spawns':30})['action'], 'repair')
        p['spawns'] = 28
        self.assertEqual(policy.decide(p,{'max_spawns':30})['action'], 'stop')
        p.update(cause='invalid_review', spawns=0, review_slots=3)
        self.assertEqual(policy.decide(p,{})['action'], 'stop')
        p.update(cause='provider_retry', review_slots=0)
        self.assertEqual(policy.decide(p,{})['action'], 'pause')
