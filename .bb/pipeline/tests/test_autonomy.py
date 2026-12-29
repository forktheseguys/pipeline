"""Bounded coordinator recovery with disposable Git and FakeBackend."""
import test_repair_continuation as continuation
from test_repair_continuation import pipeline, load_json, ValidationError, patch
from functools import partial
import unittest


class Autonomy(unittest.TestCase):
    base_setup = continuation.Replay.setUp
    blocked = continuation.Replay.blocked
    prepare = continuation.Replay.prepare
    strategy = continuation.Replay.strategy

    def setUp(self):
        with patch.object(pipeline, 'request', partial(pipeline.request, autonomous=True)):
            self.base_setup()
        self.strategy_data = self.strategy()
        del self.strategy_data['extra_builds']

    def test_batch_and_deadline(self):
        self.blocked(14)
        target = self.prepare(self.strategy_data)
        state = load_json(target/'state.json')
        self.assertEqual(state['settings']['recovery_plan']['grants'][0]['extra_builds'],3)
        pipeline.go(self.repo,target.name,self.backend)
        self.assertEqual(load_json(target/'state.json')['deadline'],
                         load_json(self.rd/'state.json')['settings']['autonomy']['until'])

    def test_final_partial_batch_and_explicit_overflow(self):
        self.blocked(29)
        data = dict(self.strategy_data, extra_builds=2)
        with self.assertRaisesRegex(ValidationError,'lifetime build limit'):
            self.prepare(data)
        target = self.prepare(self.strategy_data)
        plan = load_json(target/'state.json')['settings']['recovery_plan']
        self.assertEqual(plan['grants'][0]['extra_builds'],1)

    def test_exhaustion_stops_automatic_batches(self):
        self.blocked(30)
        with self.assertRaises(ValidationError):
            self.prepare(self.strategy_data)

    def test_expired_before_go(self):
        self.blocked(3)
        target = self.prepare(self.strategy_data)
        with patch('time.time',return_value=load_json(target/'state.json')['settings']['autonomy']['until']):
            with self.assertRaisesRegex(ValidationError,'deadline'):
                pipeline.go(self.repo,target.name,self.backend)
