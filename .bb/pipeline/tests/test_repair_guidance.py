"""D1/D2 documentation contract; never executes the runbook or live BB."""
import json
from pathlib import Path
import re
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
ROOT = Path(__file__).resolve().parents[2]
FILES = {
    'planner': ROOT / 'skills/pipeline-clarify/SKILL.md',
    'builder': ROOT / 'skills/pipeline-build/SKILL.md',
    'reviewer': ROOT / 'skills/pipeline-review/SKILL.md',
    'coordinator': ROOT / 'skills/pipeline/SKILL.md',
    'readme': ROOT / 'pipeline/README.md',
}
ROLE = {
    'planner': ('independently runnable packages', 'failure matrix', 'exact owners',
                'inputs, expected and observed', 'independent checkpoints'),
    'builder': ('before edits', 'inputs, expected and observed', 'verify the seed',
                'reproduce each defect', 'portable regression cases',
                'after the second rejection', 'all unresolved failures'),
    'reviewer': ('cumulative diff', 'independent counterexamples',
                 'all reproducible findings', 'findings_path',
                 'criterion', 'check', 'path', 'location', 'input', 'expected',
                 'actual', 'outcome', 'failed, passed or unknown'),
    'coordinator': ('failure matrix', 'independent checkpoints', '80 words'),
    'readme': ('failure matrix', 'independent checkpoints', '80 words'),
}
RUNBOOK = (
    'RUNNER resume <latest-id> --incremental-repair --tasks <absolute-proposal.json>',
    'RUNNER go <new-id>', '--no-incremental-repair', 'new coordinator',
    'three lifetime implementation attempts including the initial build',
    'same failure twice', 'two repairs without fewer blockers',
    'fresh continuation approval', 'unknown', 'confirmed stops',
    'separate parent archive', 'reviewer replacement', 'quarantine',
    'BB_THREAD_ID', 'execution parent', 'planner lifecycle',
    'build, review and summary', 'handoff', 'headless',
    'ordinary request', 'thr_old', 'thr_new', 'thr_next',
)
FORBIDDEN = (
    'Each retry starts a fresh builder', 'A review failure also restarts the build.',
    'No partial worker edits are carried forward.',
    'Repeat recovery on each subsequent exhaustion.',
    'name the first concrete gap in problem for the next attempt.',
    'because a fresh retry starts at the accepted revision',
)


def missing(text, required):
    return [phrase for phrase in required if phrase not in text]


class Replay(unittest.TestCase):
    def assert_contract(self, text, required):
        self.assertEqual(missing(text, required), [])
        # Single-condition mutations prove each requirement is enforced.
        for phrase in required:
            with self.subTest(removed=phrase):
                self.assertIn(phrase, missing(text.replace(phrase, ''), required))

    def test_role_contracts(self):
        for role, required in ROLE.items():
            with self.subTest(role=role):
                text = FILES[role].read_text()
                self.assert_contract(text, required)
                for stale in FORBIDDEN:
                    self.assertNotIn(stale, text)
        for role in ('planner', 'builder', 'reviewer'):
            text = FILES[role].read_text()
            self.assertIn('80 words', text)
            self.assertIn('Never', text)
            self.assertIn('conversation', text)
            self.assertIn('argv', text)

    def test_retry_runbook(self):
        for role in ('readme', 'coordinator'):
            with self.subTest(role=role):
                text = FILES[role].read_text()
                self.assert_contract(text, RUNBOOK)
                for stale in FORBIDDEN:
                    self.assertNotIn(stale, text)
                examples = [json.loads(block) for block in
                            re.findall(r'```json\n(.*?)\n```', text, re.S)]
                strategies = [obj['repair_strategy']['a'] for obj in examples
                              if 'repair_strategy' in obj]
                self.assertEqual(len(strategies), 1)
                strategy = strategies[0]
                self.assertEqual(strategy['approach'],
                                 'Preserve parser and isolate numeric conversion')
                self.assertEqual(strategy['regressions'], ['K2'])
                self.assertIs(type(strategy['extra_builds']), int)
                self.assertEqual(strategy['extra_builds'], 1)
                self.assertEqual(strategy['start'], 'candidate')
                # Explicit fork regression expectations; no runtime claim.
                for expectation in (
                    'thr_old → thr_new', 'thr_new → thr_next',
                    'never inspect or stop the new coordinator as a clarifier',
                    'ordinary request → clarifier → workers remains unchanged',
                    'omit --parent-thread when no parent is available',
                ):
                    self.assertIn(expectation, text)


if __name__ == '__main__':
    unittest.main()
