import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pipeline

BRIDGE = Path(__file__).resolve().parents[1]/'roam_bridge.js'
# Runs the bridge against fake Roam tools: argv is the bridge, its args and the workers; prints the calls and the result.
HARNESS = '''
const [bridge, args, agents] = process.argv.slice(1);
const { readFileSync, writeFileSync } = require("node:fs");
const { spawnSync } = require("node:child_process");
const workers = JSON.parse(agents), calls = [];
const name = (verb) => "pi__subagents__tools__" + verb;
const tools = {
	bash: async ({ command }) => { const r = spawnSync("sh", ["-c", command], { encoding: "utf8" }); return { output: r.stdout, exitCode: r.status }; },
	write: async ({ path, content }) => writeFileSync(path, content),
	pi__providers__model_provider__models: async () => [],
	[name("list")]: async (a) => ({ agents: workers.filter((w) => a.archived || !w.archived) }),
	[name("update")]: async (a) => { calls.push(["update", a]); return {}; },
	[name("stop")]: async (a) => { calls.push(["stop", a]); workers.find((w) => w.name === a.name).archived = true; return {}; },
};
const F = Object.getPrototypeOf(async function () {}).constructor;
new F("tools", "args", readFileSync(bridge, "utf8"))(tools, JSON.parse(args)).then((result) => console.log(JSON.stringify({ calls, result })));
'''


class WorkerRetirementTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve()

    def run_state(self, run_id, status, tasks=(), **fields):
        rd = self.repo/'.pipeline/runs'/run_id; rd.mkdir(parents=True)
        (rd/'state.json').write_text(json.dumps(dict(fields, run_id=run_id, status=status, tasks=list(tasks))))
        return str(rd)

    def held(self):
        value = pipeline.held_workers(self.repo)
        return set(value['names']), value['folders']

    def test_only_current_workers_of_a_live_run_are_held(self):
        self.run_state('live', 'running', [dict(id='a', status='reviewing', thread_id='review'),
            dict(id='b', status='accepted', thread_id='old')], clarify_thread_id='planner')
        self.run_state('plan', 'clarifying', clarify_thread_id='planning')
        self.run_state('sum', 'summarizing', summary=dict(status='running', thread_id='summary'))
        for status in ('completed', 'blocked', 'failed', 'stopped'):
            self.run_state(status, status, [dict(id='a', status='blocked', thread_id=status+'-worker')])
        self.assertEqual(self.held(), ({'review', 'planning', 'summary'}, []))

    def test_unresolved_or_unreadable_runs_hold_everything(self):
        task = dict(id='a', status='blocked', thread_id='w')
        folders = [self.run_state('intent', 'running', [dict(task, spawn_intent={'role': 'build'})]),
                   self.run_state('quarantine', 'blocked', [dict(task, quarantined=True)]),
                   self.run_state('stop', 'quarantined', [task], stop_unconfirmed=['w'])]
        torn = Path(self.run_state('torn', 'running')); (torn/'state.json').write_text('{')
        names, held = self.held()
        self.assertEqual(sorted(held), sorted(folders + [str(torn)]))
        self.assertIn('w', names)

    @unittest.skipUnless(shutil.which('node'), 'needs node')
    def test_bridge_clears_the_folder_then_archives_settled_workers(self):
        done = self.run_state('done', 'completed')
        stuck = self.run_state('stuck', 'quarantined')
        self.run_state('live', 'running', [dict(id='a', status='building', thread_id='pipeline-build-live')])
        def worker(name, folder, state='idle', archived=False):
            return dict(name=name, state=state, archived=archived, location={'folder': folder})
        workers = [worker('pipeline-build-done', done+'/worktrees/a'),
                   worker('pipeline-build-gone', str(self.repo/'.pipeline/runs/deleted/worktrees/a')),
                   worker('pipeline-build-live', str(self.repo/'.pipeline/runs/live/worktrees/a')),
                   worker('pipeline-build-stuck', stuck+'/worktrees/a'),
                   worker('pipeline-build-busy', done+'/worktrees/b', 'working'),
                   worker('pipeline-build-other', '/elsewhere/.pipeline/runs/x/worktrees/a'),
                   worker('pipeline-build-nested', str(self.repo/'.worktrees/x/.pipeline/runs/y/worktrees/a')),
                   worker('pipeline-clarify-done', str(self.repo)),
                   worker('pipeline-review-archived', done+'/worktrees/a', archived=True),
                   worker('pipeline-review-cleared', str(self.repo), archived=True),  # Shows the main agent's folder.
                   worker('reviewer', done+'/worktrees/a')]
        args = dict(runner=str(BRIDGE.parent/'pipeline.py'), repo=str(self.repo), bridge=str(self.repo/'bridge'), retire=True)
        out = subprocess.run(['node', '-e', HARNESS, str(BRIDGE), json.dumps(args), json.dumps(workers)],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        value = json.loads(out.stdout)
        retired = ['pipeline-build-done', 'pipeline-build-gone', 'pipeline-clarify-done', 'pipeline-review-archived']
        self.assertEqual(value['calls'], [call for name in retired for call in
            (['update', dict(name=name, location=None)], ['stop', dict(name=name, archive=True)])])
        self.assertEqual(value['result'], dict(retired=retired))


if __name__ == '__main__': unittest.main()
