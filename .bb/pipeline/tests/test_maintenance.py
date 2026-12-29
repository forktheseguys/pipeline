import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import metrics
import knowledge


class MetricsTests(unittest.TestCase):
    def test_empty_denominators(self):
        data = metrics.compute([])
        self.assertIsNone(data['first_attempt_acceptance_rate'])
        self.assertIsNone(data['attempts_per_accepted_task'])
        self.assertIsNone(data['spawns_per_accepted_task'])
        self.assertIsNone(data['terminal_blocked_rate'])
        self.assertEqual(data['counts']['completed_tasks'], 0)

    def test_completed_cohorts_and_roles(self):
        def event(kind, task, **fields):
            return dict(event=kind, run_id='r', task=task, **fields)
        events = [
            event('spawn_result', 'a', role='build', model='builder', outcome='started'),
            event('attempt_result', 'a', attempt=1, role='build', model='builder', outcome='accepted'),
            event('task_result', 'a', attempt=1, outcome='accepted'),
            event('attempt_result', 'b', attempt=1, role='build', model='builder', outcome='failed'),
            event('attempt_result', 'b', attempt=2, role='build', model='builder', outcome='accepted'),
            event('task_result', 'b', attempt=2, outcome='accepted'),
            event('attempt_result', 'c', attempt=1, role='build', model='other', outcome='blocked'),
            event('task_result', 'c', attempt=1, outcome='blocked'),
            event('spawn_result', 'pending', role='build', model='builder', outcome='started'),
            event('attempt_result', 'pending', attempt=1, role='build', model='builder', outcome='failed'),
            event('review_result', 'a', role='review', model='reviewer', outcome='accepted'),
            event('spawn_result', None, role='summary', model='summary', outcome='started'),
        ]
        data = metrics.compute(events)
        self.assertEqual(data['counts']['pending_tasks'], 1)
        self.assertEqual(data['first_attempt_acceptance_rate'], 1 / 3)
        self.assertEqual(data['attempts_per_accepted_task'], 2)
        self.assertEqual(data['spawns_per_accepted_task'], 1)
        self.assertEqual(data['terminal_blocked_rate'], 1 / 3)
        self.assertEqual(data['by_role']['build']['builder']['counts']['accepted'], 2)
        self.assertEqual(data['by_role']['review']['reviewer']['counts']['accepted'], 1)
        self.assertNotIn('reviewer', data['by_role']['build'])

    def test_runs_are_distinct_and_duplicate_results_not_counted(self):
        events = [dict(event='task_result', run_id=r, task='same', attempt=1, outcome=o)
                  for r, o in [('r1', 'accepted'), ('r2', 'blocked')]]
        data = metrics.compute(events + events)
        self.assertEqual(data['counts']['completed_tasks'], 2)
        self.assertEqual(data['counts']['accepted_tasks'], 1)

    def test_daily_output_and_bad_lines(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            run = root / '.pipeline/runs/r'
            run.mkdir(parents=True)
            (run / 'events.jsonl').write_text('{bad json}\n' + json.dumps(dict(event='task_result', task='a', outcome='accepted', attempt=1)) + '\n')
            data = metrics.daily(root)
            self.assertEqual(data['counts']['accepted_tasks'], 1)
            self.assertEqual(len(data['input_errors']), 1)
            self.assertEqual(json.loads((root / '.pipeline/metrics.json').read_text()), data)


class KnowledgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        self.git('init', '-q')
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('config', 'user.name', 'Test')

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), *args], check=True, text=True, capture_output=True).stdout.strip()

    def commit(self):
        self.git('add', '.')
        self.git('commit', '-qm', 'fixture')

    def test_empty_repository(self):
        self.assertFalse(knowledge.refresh(self.repo))

    def test_unchanged_generated_only_and_source_changes(self):
        (self.repo / 'app.py').write_text('print(1)\n')
        (self.repo / 'README.md').write_text('Run `python3 -m unittest discover` to test.\n')
        self.commit()
        self.assertTrue(knowledge.refresh(self.repo))
        output = self.repo / 'docs/pipeline/knowledge.md'
        before = output.read_bytes()
        stamp = output.stat().st_mtime_ns
        self.assertIn(b'python3 -m unittest discover', before)
        self.assertFalse(knowledge.refresh(self.repo))
        self.assertEqual(stamp, output.stat().st_mtime_ns)
        self.commit()
        (self.repo / 'dist').mkdir()
        (self.repo / 'dist/generated.js').write_text('generated')
        self.commit()
        self.assertFalse(knowledge.refresh(self.repo))
        self.assertEqual(before, output.read_bytes())
        (self.repo / 'app.py').write_text('print(2)\n')
        self.commit()
        self.assertTrue(knowledge.refresh(self.repo))
        self.assertNotEqual(before, output.read_bytes())

    def test_line_cap_and_accepted_changes(self):
        for number in range(250):
            (self.repo / f'source{number}.py').write_text('pass\n')
        self.commit()
        run = self.repo / '.pipeline/runs/r'
        run.mkdir(parents=True)
        (run / 'events.jsonl').write_text(json.dumps(dict(event='task_result', outcome='accepted', task='tiny', commit='abc')) + '\n')
        self.assertTrue(knowledge.refresh(self.repo))
        text = (self.repo / 'docs/pipeline/knowledge.md').read_text()
        self.assertLessEqual(len(text.splitlines()), 199)
        self.assertIn('tiny', text)
        self.assertIn('omitted', text)


if __name__ == '__main__':
    unittest.main()

class PerModelKPIs(unittest.TestCase):
    def test_all_rates_per_builder_and_summary_not_pending(self):
        events = [
            {'event':'spawn_result','run_id':'r','task':'a','role':'build','model':'builder','attempt':1,'outcome':'started'},
            {'event':'spawn_result','run_id':'r','task':'a','role':'review','model':'reviewer','attempt':1,'outcome':'started'},
            {'event':'attempt_result','run_id':'r','task':'a','role':'build','model':'builder','attempt':1,'outcome':'accepted'},
            {'event':'task_result','run_id':'r','task':'a','role':'build','model':'builder','attempt':1,'outcome':'accepted'},
            {'event':'spawn_result','run_id':'r','task':'pipeline-summary','role':'summary','model':'strong','attempt':1,'outcome':'started'},
        ]
        from metrics import compute
        result=compute(events)
        self.assertEqual(result['counts']['pending_tasks'],0)
        self.assertEqual(result['spawns_per_accepted_task'],3)
        model=result['by_model']['builder']
        self.assertEqual(model['first_attempt_acceptance_rate'],1)
        self.assertEqual(model['attempts_per_accepted_task'],1)
        self.assertEqual(model['spawns_per_accepted_task'],2)
        self.assertEqual(model['terminal_blocked_rate'],0)
