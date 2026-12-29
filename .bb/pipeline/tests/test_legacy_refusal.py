"""Synthetic replay only: no controller, Git operations, providers or workers."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import history
from common import ValidationError


class LegacyRefusal(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.rd = self.repo / '.pipeline/runs/legacy'
        self.rd.mkdir(parents=True)
        self.definition = dict(id='a', goal='Goal', acceptance='K1', expected_files=['a'])
        self.state = dict(run_id='legacy', status='stopped', stop_unconfirmed=[],
                          spawns=4, settings={}, summary=None, tasks=[dict(
                              id='a', attempt=2, status='blocked', thread_id=None,
                              spawn_intent=None, quarantined=False,
                              rejected_spawn={'role':'review', 'at':8},
                              reason=history._PARENT_REFUSAL)])
        self.events = []
        for attempt, role, tid in [(1, 'build', 'b1'), (1, 'review', 'r1'), (2, 'build', 'b2')]:
            self.add('spawn_intent', role=role, attempt=attempt, thread_id=None, outcome='pending')
            self.add('spawn_result', role=role, attempt=attempt, thread_id=tid, outcome='started')
        self.add('spawn_intent', role='review', attempt=2, thread_id=None, outcome='pending')
        self.add('spawn_result', role='review', attempt=2, thread_id=None, outcome='blocked',
                 reason=history._PARENT_REFUSAL)
        self.add('review_spawn_reconciled', outcome='parent_rejected')
        self.add('run_stopped', outcome='stopped', unconfirmed=[])
        del self.events[-1]['task']

    def add(self, event, **kw):
        self.events.append(dict(event=event, run_id='legacy', task='a',
                                timestamp=len(self.events)+1, **kw))

    def replay(self, suffix=''):
        path = self.rd / 'events.jsonl'
        path.write_text(''.join(json.dumps(e)+'\n' for e in self.events)+suffix)
        before = path.read_bytes()
        with patch('resume.verify', return_value=(self.state, {'tasks':[self.definition]}, '', {})):
            result = history.replay(self.repo, self.rd)
        self.assertEqual(path.read_bytes(), before)
        return result

    def test_exact_refusal_is_counted_without_inventing_launch(self):
        original = copy.deepcopy(self.state)
        p = self.replay()
        self.assertFalse(p['quarantined'], p['issues'])
        self.assertEqual(p['partial'], [])
        self.assertEqual(self.state, original)
        d = history.diagnostics(p)['overall']
        self.assertEqual(d['spawns'], dict(value=4, lower_bound=4, reason=None))
        self.assertEqual((d['confirmed_builds'], d['reviews']), (2, 1))
        rows = [r for r in p['records'] if r['phase']=='refusal']
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]['thread_id'])
        self.assertEqual(rows[0]['lifetime_attempt'], 2)
        self.assertEqual([r['lifetime_attempt'] for r in p['records']
                          if r['phase']=='launch' and r['role']=='build'], [1, 2])
        self.assertEqual(p, self.replay())

    def test_multitask_clearance_read_only(self):
        state, events = self.state, self.events
        state['tasks'].append(dict(id='previous', status='accepted', thread_id=None))
        before = copy.deepcopy((state, events))
        self.assertEqual(history._legacy_refusals(state, events, [], state['run_id']), {7})
        for field in ('summary', 'thread_id', 'spawn_intent', 'quarantined'):
            with self.subTest(missing=field):
                changed = copy.deepcopy(state)
                if field == 'summary':
                    del changed[field]
                elif field == 'thread_id':
                    for task in changed['tasks']:
                        del task[field]
                else:
                    task = next(t for t in changed['tasks'] if t['id']=='a')
                    del task[field]
                self.assertEqual(history._legacy_refusals(changed, events, [], changed['run_id']), set())
        self.assertEqual((state, events), before)

    def test_lifetime_accounting_across_continuation(self):
        self.replay()  # Write only the synthetic legacy log.
        (self.rd/'spec.md').write_text('Synthetic spec')
        child = self.rd.parent/'child'
        child.mkdir()
        link = dict(source_run_id='legacy', source_fingerprint='verified')
        (child/'resume.json').write_text(json.dumps(link))
        state = dict(run_id='child', status='blocked', settings={}, spawns=1,
                     resume=link, tasks=[dict(id='a', attempt=1, status='blocked')])
        rows = [dict(event='spawn_intent', task='a', role='build', attempt=1,
                     thread_id=None, outcome='pending'),
                dict(event='spawn_result', task='a', role='build', attempt=1,
                     thread_id='b3', outcome='started')]
        (child/'events.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in rows))
        def verify(repo, directory):
            return (state if directory.name == 'child' else self.state,
                    {'tasks':[self.definition]}, '', {})
        with patch('resume.verify', side_effect=verify), patch('resume._fingerprint', return_value='verified'):
            p = history.replay(self.repo, child)
        self.assertFalse(p['quarantined'], p['issues'])
        d = history.diagnostics(p)['overall']
        self.assertEqual((d['confirmed_builds'], d['spawns']['value']), (3, 5))
        launch = next(r for r in p['records'] if r['source_run']=='child' and r['phase']=='launch')
        self.assertEqual(launch['lifetime_attempt'], 3)

    def test_missing_and_duplicate_evidence(self):
        original = copy.deepcopy(self.events)
        for index in (6, 7, 8, 9):
            for duplicate in (False, True):
                with self.subTest(index=index, duplicate=duplicate):
                    self.events = copy.deepcopy(original)
                    if duplicate:
                        self.events.insert(index, copy.deepcopy(self.events[index]))
                    else:
                        self.events.pop(index)
                    self.assertTrue(self.replay()['quarantined'])

    def test_conflicting_or_malformed_event_fields(self):
        original = copy.deepcopy(self.events)
        cases = [(7, 'reason', history._PARENT_REFUSAL+' extra'),
                 (7, 'reason', 'HTTP 400: Parent thread is invalid'),
                 (7, 'reason', history._PARENT_REFUSAL.replace('400', '500')),
                 (7, 'thread_id', 'maybe'), (7, 'outcome', 'started'),
                 (7, 'attempt', True), (7, 'attempt', '2'), (7, 'role', 'build'),
                 (7, 'task', 'other'), (7, 'run_id', 'foreign'),
                 (6, 'attempt', 1), (6, 'outcome', 'started'), (6, 'thread_id', 'maybe'),
                 (6, 'recovery_ordinal', 3), (8, 'task', 'other'),
                 (8, 'outcome', 'unknown'), (8, 'attempt', 2),
                 (9, 'unconfirmed', ['worker']), (9, 'unconfirmed', None),
                 (9, 'outcome', 'quarantined'), (8, 'timestamp', 2),
                 (8, 'timestamp', float('nan')), (9, 'timestamp', '10'),
                 (2, 'thread_id', 'b1')]
        for index, key, value in cases:
            with self.subTest(index=index, key=key, value=value):
                self.events = copy.deepcopy(original)
                self.events[index][key] = value
                self.assertTrue(self.replay()['quarantined'])

    def test_outstanding_and_malformed_state(self):
        original = copy.deepcopy(self.state)
        cases = [('status', 'running'), ('stop_unconfirmed', ['worker']),
                 ('stop_unconfirmed', None), ('spawns', 3), ('spawns', True),
                 ('clarify_spawn_intent', {'at':1}), ('integration_intent', True),
                 ('stop_intent', {'thread':'worker'}), ('active_workers', ['worker']),
                 ('summary', {'status':'running', 'thread_id':'summary'}),
                 ('summary', 'malformed')]
        for key, value in cases:
            with self.subTest(key=key):
                self.state = copy.deepcopy(original)
                self.state[key] = value
                self.assertTrue(self.replay()['quarantined'])
        for key, value in [('thread_id', 'worker'), ('spawn_intent', {'role':'review'}),
                           ('integration_intent', True), ('quarantined', True),
                           ('stop_intent', True), ('status', 'reviewing'),
                           ('rejected_spawn', {'role':'review', 'at':7}),
                           ('reason', 'different')]:
            with self.subTest(task_field=key):
                self.state = copy.deepcopy(original)
                self.state['tasks'][0][key] = value
                self.assertTrue(self.replay()['quarantined'])

    def test_review_explicit_clearance_required(self):
        original = copy.deepcopy(self.state)
        for target, key in [('run', 'summary'), ('task', 'thread_id'),
                            ('task', 'spawn_intent'), ('task', 'quarantined')]:
            with self.subTest(missing=key):
                self.state = copy.deepcopy(original)
                record = self.state if target == 'run' else self.state['tasks'][0]
                del record[key]
                self.assertTrue(self.replay()['quarantined'])
        for key, values in [('thread_id', [False, '', [], {}]),
                            ('spawn_intent', [False, [], {}, 0, '']),
                            ('quarantined', [None, [], {}, 0, ''])]:
            for value in values:
                with self.subTest(key=key, malformed=value):
                    self.state = copy.deepcopy(original)
                    self.state['tasks'][0][key] = value
                    self.assertTrue(self.replay()['quarantined'])
        for summary in ['malformed', [], False, {}, 0]:
            with self.subTest(summary=summary):
                self.state = copy.deepcopy(original)
                self.state['summary'] = summary
                self.assertTrue(self.replay()['quarantined'])

    def test_review_cross_phase_worker_identity(self):
        original = copy.deepcopy(self.events)
        for index in (0, 2, 4):
            with self.subTest(intent=index):
                self.events = copy.deepcopy(original)
                self.events[index]['thread_id'] = 'foreign'
                self.assertTrue(self.replay()['quarantined'])
        for event in ('attempt_result', 'review_result', 'usage_result', 'task_result'):
            with self.subTest(result=event):
                self.events = copy.deepcopy(original)
                self.events.insert(4, dict(event=event, run_id='legacy', task='a',
                                          role='review', attempt=1, thread_id='foreign',
                                          outcome='failed', timestamp=4))
                self.assertTrue(self.replay()['quarantined'])
        # A matching failed result is valid evidence, not a blanket result ban.
        self.events = copy.deepcopy(original)
        self.events.insert(4, dict(event='attempt_result', run_id='legacy', task='a',
                                  role='review', attempt=1, thread_id='r1',
                                  outcome='failed', timestamp=4))
        self.assertFalse(self.replay()['quarantined'])

    def test_review_unknown_operational_tasks(self):
        original = copy.deepcopy(self.events)
        for event in ('spawn_intent', 'spawn_result', 'attempt_result', 'review_result',
                      'task_result', 'usage_result', 'stop_intent', 'integration_intent'):
            with self.subTest(event=event):
                self.events = copy.deepcopy(original)
                self.events.insert(-1, dict(event=event, run_id='legacy', task='unknown',
                                           role='build', attempt=3, thread_id=None,
                                           outcome='pending', timestamp=9))
                self.assertTrue(self.replay()['quarantined'])

    def test_review_earlier_evidence_integrity(self):
        original = copy.deepcopy(self.events)
        for index in range(6):
            for value in (float('nan'), float('inf'), None, False, '1'):
                with self.subTest(index=index, timestamp=value):
                    self.events = copy.deepcopy(original)
                    self.events[index]['timestamp'] = value
                    self.assertTrue(self.replay()['quarantined'])
            with self.subTest(duplicate=index):
                self.events = copy.deepcopy(original)
                self.events.insert(index, copy.deepcopy(self.events[index]))
                self.assertTrue(self.replay()['quarantined'])
        self.events = copy.deepcopy(original)
        self.events[0], self.events[1] = self.events[1], self.events[0]
        self.assertTrue(self.replay()['quarantined'])

    def test_ambiguous_launch_and_durable_conflict(self):
        self.events.insert(8, dict(self.events[7], outcome='started', thread_id='unknown'))
        self.assertTrue(self.replay()['quarantined'])
        self.events.pop(8)
        row = dict(version=1, root_run='legacy', source_run='legacy', origin='a',
                   task='a', role='review', ordinal=2, phase='launch', thread_id='unknown')
        (self.rd/'recovery.jsonl').write_text(json.dumps(row)+'\n')
        self.assertTrue(self.replay()['quarantined'])

    def test_mixed_journal_cannot_clear_legacy_refusal(self):
        for phase in ('intent', 'failure', 'result'):
            with self.subTest(phase=phase):
                row = dict(version=1, root_run='legacy', source_run='legacy', origin='a',
                           task='a', role='review', ordinal=1, phase=phase, thread_id='foreign')
                (self.rd/'recovery.jsonl').write_text(json.dumps(row)+chr(10))
                self.assertTrue(self.replay()['quarantined'])

    def test_damaged_log_and_later_events(self):
        for suffix in ('{', '{}', '[]\n', '{bad}\n', '{"event":"x","event":"y"}\n'):
            with self.subTest(suffix=suffix):
                self.assertTrue(self.replay(suffix)['quarantined'])
        self.add('approved', outcome='running')
        self.assertTrue(self.replay()['quarantined'])

    def test_other_gates_remain_closed(self):
        self.state['tasks'][0]['attempt'] = 3
        self.assertTrue(self.replay()['quarantined'])
        self.state['tasks'][0]['attempt'] = 2
        self.events.insert(0, dict(event='spawn_intent', run_id='legacy', task='a',
                                  role='build', attempt=3, thread_id=None, outcome='pending'))
        self.assertTrue(self.replay()['quarantined'])
        self.events.pop(0)
        self.events.insert(0, dict(event='review_result', run_id='legacy', task='a',
                                  role='review', attempt=1, thread_id='r1', outcome='rejected'))
        self.assertTrue(self.replay()['quarantined'])
        with patch('resume.verify', side_effect=ValidationError('snapshot changed')):
            self.assertTrue(history.replay(self.repo, self.rd)['quarantined'])


if __name__ == '__main__':
    unittest.main()
