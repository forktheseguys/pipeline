import json
from dataclasses import replace
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import atomic_json, load_json, ValidationError
from decisions import Owner, Relay, stage, next_prompt, reference, approval_request, NotSent


class RelayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.now = 10
        self.owner = Owner('build', 'export', 1, 'child', 'hash', 'running', 100, str(self.root))
        self.files = stage(self.root, 'build', 1)
        self.request = dict(version=1, key='format', kind='clarification', scope='task',
                            question='Which date format?', impact='Export waits.',
                            choices=[dict(id='iso', label='ISO'), dict(id='local', label='Local')])
        atomic_json(self.files['request'], self.request)
        self.calls = []
        self.reply = dict(other='private $(literal)')

    def relay(self, run='one', parent='main'):
        rd = self.root / run
        rd.mkdir(exist_ok=True)
        return Relay(rd, dict(run_id=run, parent_thread_id=parent), lambda: self.now)

    def tell(self, target, text):
        self.calls.append((target, text))

    def crash(self, target, text):
        self.tell(target, text)
        raise SystemExit

    def queued(self):
        ref = self.relay().collect(self.owner)
        self.assertEqual('queued', self.relay().notify(self.owner, ref, self.tell))
        return ref

    def test_restart_replay_ack_and_redaction(self):
        o = self.owner
        ref = self.queued()
        self.assertEqual(ref, self.relay().collect(o))
        self.relay().notify(o, ref, self.tell)
        self.assertTrue(self.relay().answer(o, ref, 'main', self.reply))
        self.assertFalse(self.relay().answer(o, ref, 'main', self.reply))
        self.assertEqual('saved', self.relay().status()['decisions'][0]['delivery'])
        for _ in range(2):
            self.assertEqual('queued', self.relay().route(o, ref, self.tell))
        self.assertEqual(ref, self.relay().collect(o))
        self.assertEqual(['main', 'child'], [t for t, _ in self.calls])
        receipt = load_json(self.files['answer'])
        self.assertEqual(self.reply, receipt.pop('reply'))
        atomic_json(self.files['ack'], dict(receipt, revision=3))
        with self.assertRaises(ValidationError):
            self.relay().collect(o)
        atomic_json(self.files['ack'], receipt)
        for _ in range(2):
            self.assertIsNone(self.relay().collect(o))
        relay = self.relay()
        self.assertEqual('resumed', relay.status()['decisions'][0]['state'])
        self.assertNotIn('private', json.dumps([relay.status(), relay.data['events'], self.calls]))
        atomic_json(self.files['request'], dict(self.request, key='second'))
        self.assertEqual(2, self.relay().collect(o)[2])

    def test_crash_reconciliation_both_legs(self):
        o = self.owner
        ref = self.relay().collect(o)
        with self.assertRaises(SystemExit):
            self.relay().notify(o, ref, self.crash)
        self.assertEqual('uncertain', self.relay().notify(o, ref, self.tell))
        with self.assertRaises(ValidationError):
            self.relay().reconcile(o, ref, 'wrong', 'queued')
        self.relay().reconcile(o, ref, 'main', 'queued')
        self.relay().answer(o, ref, 'main', dict(option='iso'))
        with self.assertRaises(SystemExit):
            self.relay().route(o, ref, self.crash)
        self.assertEqual('uncertain', self.relay().route(o, ref, self.tell))
        self.assertEqual(2, len(self.calls))
        self.relay().reconcile(o, ref, 'main', 'queued')
        self.relay().finish(o, ref)
        self.assertFalse(self.relay().waiting(o))

    def test_failure_and_missing_parent(self):
        def refused(*args):
            raise NotSent()
        o = self.owner
        missing = self.relay('missing', None)
        self.assertEqual('undeliverable', missing.notify(o, missing.collect(o), self.tell))
        ref = self.relay().collect(o)
        self.assertEqual('failed', self.relay().notify(o, ref, refused))
        self.assertEqual('failed', self.relay().notify(o, ref, self.tell))
        self.assertFalse(self.calls)
        with self.assertRaises(ValidationError):
            self.relay().reconcile(o, ref, 'main', 'queued')
        self.relay().reconcile(o, ref, 'main', 'absent')
        self.queued()
        self.relay().answer(o, ref, 'main', self.reply)
        self.assertEqual('failed', self.relay().route(o, ref, refused))
        with self.assertRaises(ValidationError):
            self.relay().reconcile(o, ref, 'main', 'queued')
        self.relay().reconcile(o, ref, 'main', 'absent')
        self.assertEqual('queued', self.relay().route(o, ref, self.tell))

    def test_bad_records_and_conflict(self):
        for bad in [dict(extra=1), dict(version=True), dict(key='../x'), dict(impact='x\n'),
                    dict(scope='run'), dict(kind='approval'), dict(question='x'*321),
                    dict(choices=[dict(id='a', label='A')]*2),
                    dict(choices=[dict(id='approve', label='OK'), self.request['choices'][0]])]:
            atomic_json(self.files['request'], dict(self.request, **bad))
            with self.assertRaises(ValidationError):
                self.relay().collect(self.owner)
            self.assertTrue(self.relay().status()['issues'])
        for data in ['[]', '{"a":1,"a":2}', '{', ' '*8193]:
            self.files['request'].write_text(data)
            with self.assertRaises(ValidationError):
                self.relay().collect(self.owner)
        atomic_json(self.files['request'], self.request)
        ref = self.queued()
        atomic_json(self.files['request'], dict(self.request, question='Changed?'))
        with self.assertRaises(ValidationError):
            self.relay().collect(self.owner)
        with self.assertRaises(ValidationError):
            self.relay().answer(self.owner, ref, 'main', self.reply)

    def test_changed_before_answer_and_one_time_approval(self):
        ref = self.queued()
        atomic_json(self.files['request'], dict(self.request, version=True))
        with self.assertRaises(ValidationError):
            self.relay().answer(self.owner, ref, 'main', self.reply)
        self.relay().invalidate()
        gate = Owner('controller', 'plan', 1, None, 'digest', 'planning', 50)
        req = approval_request('review', 'Approve?', 'Plan waits.')
        ref = self.relay().gate(gate, req)
        reply = dict(option='approve')
        with self.assertRaises(ValidationError):
            self.relay().answer(gate, ref, 'main', reply)
        self.relay().notify(gate, ref, self.tell)
        self.assertTrue(self.relay().answer(gate, ref, 'main', reply))
        self.assertFalse(self.relay().answer(gate, ref, 'main', reply))
        with self.assertRaises(ValidationError):
            self.relay().route(gate, ref, self.tell)
        self.relay().finish(gate, ref)
        self.assertFalse(self.relay().answer(gate, ref, 'main', reply))

    def test_unsafe_inbox_and_answer(self):
        ref = self.queued()
        self.relay().answer(self.owner, ref, 'main', self.reply)
        outside = self.root / 'outside'
        outside.write_text('safe')
        self.files['answer'].symlink_to(outside)
        self.assertEqual('failed', self.relay().route(self.owner, ref, self.tell))
        self.assertEqual('safe', outside.read_text())
        folder = self.files['request'].parent
        moved = folder.rename(self.root / 'moved')
        folder.symlink_to(moved)
        with self.assertRaises(ValidationError):
            self.relay().collect(self.owner)

    def test_stale_and_conflicting_replies(self):
        o = self.owner
        ref = self.queued()
        for bad in [dict(generation='new'), dict(thread='other'), dict(attempt=2),
                    dict(phase='stopped'), dict(eligible=False), dict(task='another')]:
            with self.assertRaises(ValidationError):
                self.relay().answer(replace(o, **bad), ref, 'main', self.reply)
        for bad in [dict(option='approve'), dict(other=' '), dict(other='x'*641),
                    dict(other='yes', option='iso'), dict(option='ISO')]:
            with self.assertRaises(ValidationError):
                self.relay().answer(o, ref, 'main', bad)
        for wrong in [('two', ref[1], 1), ('one', ref[1], True), ('one', ref[1], 2)]:
            with self.assertRaises(ValidationError):
                self.relay().answer(o, wrong, 'main', self.reply)
        with self.assertRaises(ValidationError):
            self.relay().answer(o, ref, 'wrong', self.reply)
        self.relay().answer(o, ref, 'main', self.reply)
        with self.assertRaises(ValidationError):
            self.relay().answer(o, ref, 'main', dict(option='iso'))
        self.relay().invalidate(o)
        with self.assertRaises(ValidationError):
            self.relay().answer(o, ref, 'main', self.reply)
        with self.assertRaises(ValidationError):
            self.relay().collect(replace(o, thread='replacement'))

    def test_cross_run_priority_and_expiry(self):
        first = self.relay().collect(self.owner)
        self.now += 1
        gate = Owner('controller', 'plan', 1, None, 'digest', 'planning', 50)
        req = approval_request('review', 'Approve?', 'Plan waits.')
        second = self.relay('two').gate(gate, req)

        def select():
            rows = sum((self.relay(run).status()['decisions'] for run in ('one', 'two')), [])
            return next_prompt(rows, 'main')

        self.assertEqual(second, reference(select()))
        self.relay('two').notify(gate, second, self.tell)
        self.assertIsNone(select())
        with self.assertRaises(ValidationError):
            self.relay('two').answer(replace(gate, generation='edit'), second, 'main', dict(option='approve'))
        self.relay('two').answer(gate, second, 'main', dict(option='hold'))
        self.assertEqual(first, reference(select()))
        self.relay('two').finish(gate, second, declined=True)
        self.queued()
        self.now = 100
        with self.assertRaises(ValidationError):
            self.relay().answer(self.owner, first, 'main', self.reply)
        self.relay().expire()
        self.assertEqual('expired', self.relay().status()['decisions'][0]['state'])

    def test_readiness(self):
        relay = self.relay()
        planner = replace(self.owner, role='clarify', root=str(relay.rd))
        files = stage(relay.rd, 'clarify', 1)
        self.assertFalse(relay.ready(planner, 'combined'))
        atomic_json(files['ready'], dict(version=1, generation='hash', digest='combined'))
        self.assertFalse(relay.ready(planner, 'edited'))
        self.assertTrue(relay.ready(planner, 'combined'))
        atomic_json(files['request'], self.request)
        self.assertFalse(relay.ready(planner, 'combined'))

    def test_ineligible_invalidation_releases_slot_and_issue(self):
        ref = self.queued()
        self.relay('two').collect(self.owner)
        self.files['request'].write_text('{')
        with self.assertRaises(ValidationError):
            self.relay().collect(self.owner)
        stopped = replace(self.owner, eligible=False)
        self.relay().invalidate(stopped)
        status = self.relay().status()
        self.assertFalse(status['issues'])
        self.assertEqual('superseded', status['decisions'][0]['state'])
        rows = status['decisions'] + self.relay('two').status()['decisions']
        self.assertEqual('two', next_prompt(rows, 'main')['run'])
        with self.assertRaises(ValidationError):
            self.relay().answer(self.owner, ref, 'main', self.reply)

    def test_conflicting_replay_does_not_consume_ack(self):
        ref = self.queued()
        self.relay().answer(self.owner, ref, 'main', self.reply)
        self.relay().route(self.owner, ref, self.tell)
        receipt = load_json(self.files['answer'])
        receipt.pop('reply')
        atomic_json(self.files['ack'], receipt)
        atomic_json(self.files['request'], dict(self.request, question='Changed?'))
        with self.assertRaises(ValidationError):
            self.relay().collect(self.owner)
        self.assertEqual([ref], self.relay().waiting(self.owner))

    def test_failed_write_cannot_be_confirmed_as_send(self):
        ref = self.queued()
        o = self.owner
        self.relay().answer(o, ref, 'main', self.reply)
        self.files['answer'].mkdir()
        self.assertEqual('failed', self.relay().route(o, ref, self.tell))
        with self.assertRaises(ValidationError):
            self.relay().reconcile(o, ref, 'main', 'queued')
        with self.assertRaises(ValidationError):
            self.relay().finish(o, ref)
        self.assertEqual(['main'], [target for target, _ in self.calls])
        self.files['answer'].rmdir()
        self.relay().reconcile(o, ref, 'main', 'absent')
        self.assertEqual('queued', self.relay().route(o, ref, self.tell))
        self.assertEqual(['main', 'child'], [target for target, _ in self.calls])
