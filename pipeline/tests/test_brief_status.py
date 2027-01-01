import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pipeline import brief_status


class BriefStatus(unittest.TestCase):
    def test_multiple_paths_preserve_attempt_and_terminal_reasons(self):
        def blocked(key, *deps):
            return dict(id=key, dependencies=list(deps), status='blocked',
                        reason='dependency_blocked' if deps else 'capacity exhausted')

        state = dict(run_id='r', status='blocked', base_commit='base', spawns=3,
                     settings={'limits': {'max_spawns': 4}},
                     tasks=[blocked('join', 'left', 'right'), blocked('left', 'a'),
                            blocked('right', 'a', 'b'), blocked('a'), blocked('b'),
                            dict(id='done', status='accepted')])
        event = dict(run_id='r', event='attempt_result', task='a', role='review',
                     attempt=1, outcome='failed', reason='stale_lease')
        with tempfile.TemporaryDirectory() as tmp:
            rd = Path(tmp)
            (rd/'events.jsonl').write_text(json.dumps(event)+'\n'+json.dumps(
                dict(event, run_id='other', reason='wrong'))+'\n{')
            view = brief_status(state, rd)
        self.assertEqual((view['accepted_tasks'], view['total_tasks']), (1, 6))
        self.assertEqual(view['remaining_run_spawns'], 1)
        a, b = view['blockers']
        self.assertEqual(a['dependents'], ['join', 'left', 'right'])
        self.assertEqual(b['dependents'], ['join', 'right'])
        self.assertEqual(a['last_failed_attempt']['reason'], 'stale_lease')
        self.assertEqual(a['reason'], 'capacity exhausted')
        self.assertNotIn('last_failed_attempt', b)

    def test_open_advisories_of_the_whole_lineage(self):
        def note(criterion, outcome):
            return dict(criterion=criterion, check='c', path='p', location='l', input='i', expected='e',
                        actual=criterion + ' ' + outcome, outcome=outcome)

        def put(rd, task, attempt, *cases):
            path = rd/'attempts'/task/str(attempt)/'findings.json'
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({'version': 1, 'cases': cases}))

        state = dict(run_id='new', status='completed', base_commit='base',
                     tasks=[dict(id='a', status='accepted'), dict(id='b', status='blocked', dependencies=[])])
        with tempfile.TemporaryDirectory() as tmp:
            old, new = Path(tmp)/'old', Path(tmp)/'new'
            put(old, 'a', 1, note('kept', 'advisory'), note('settled', 'advisory'), note('defect', 'failed'))
            put(new, 'a', 1, note('settled', 'passed'), note('defect', 'advisory'))
            put(new, 'b', 1, note('unfinished', 'advisory'))
            (new/'resume.json').write_text(json.dumps({'source_run_id': 'old'}))
            found = brief_status(state, new)['advisories']
            self.assertEqual(sorted((n['task'], n['actual']) for n in found),
                             [('a', 'defect advisory'), ('a', 'kept advisory')])
            self.assertNotIn('advisories', brief_status(dict(state, status='running'), new))
            (new/'attempts/a/1/findings.json').write_text('{')
            self.assertIn('unreadable', brief_status(state, new)['advisories'][0])

    def test_stop_with_no_tasks_is_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            view = brief_status(dict(run_id='r', status='stopped'), Path(tmp))
        self.assertEqual(view['status'], 'stopped')
        self.assertIsNone(view['remaining_run_spawns'])
        self.assertEqual(view['final_checks'], {})
