# Pipeline reference

One reusable command, four editable model roles and file-backed state. The workers are Pi Roam subagents. Python 3.9+ and Git are required on the machine Pi runs on. No third-party Python packages.

## Start

Install the skill as the [front page](../README.md#install) says. It needs a Git project with a commit; no copy of the runner goes into the project. The first request creates an ignored `.pipeline/` directory in the checkout for the run state. For implementation requests the coordinating agent runs go after validating the detailed plan. Explicit plan-only instructions and user-defined gates still apply. Approval snapshots the runner and role instructions for each run, so an update never changes a run under way.

```text
/pipeline Build a notes app with search
```

The skill starts a planner. The coordinator checks the spec, task boundaries, failure cases and independent verification against the request, then starts execution without a routine approval prompt. The agent runs the commands for you.

[`roam_bridge.js`](roam_bridge.js) runs in the session's Code Mode. It calls the CLI, starts and stops the subagents the controller asks for, and ticks while it watches a run. Nothing moves without a watch. Read-only commands such as `status` also work from a shell; anything that starts, stops or inspects a worker needs the bridge.

Use `status <run-id> --brief` for a read-only overview of manifest tasks, checkpoint, remaining run spawns and blocked dependencies. Each primary blocker includes the last recorded failed attempt when available, so a terminal capacity limit can be traced to the worker failure. Remaining spawns do not grant attempts or extend lifetime limits. Plain `status` still returns the complete state.

## Recover an interrupted or blocked run

The coordinator monitors execution and handles recovery. You can also request a resume explicitly. The shared runner verifies the original approval, accepted reviews and integration history, stops tracked execution, and prepares a linked continuation. It leaves the old runtime, attempts, branch and evidence in place. If no task was accepted, recovery uses the approved base. Automatic merges are checked with Git's `merge-tree --write-tree` and fail closed if unsupported.

After exhaustion the coordinator checks the checkpoint, retained tasks, lifetime allowance and cumulative usage. A successor requires the recovery gates below. The coordinating chat runs go for it and receives the terminal handoff. Execution continues only within authorized limits toward independent goal verification and integration checks. Exhaustion requires reassessment, not an unconditional recovery loop. CLI resume alone only prepares state. A user stop, goal-wide cap or unresolved external blocker takes precedence. Accepted tasks keep their revisions. Failed and dependency-blocked tasks become pending with the same dependencies. If all tasks were accepted, only integration checks and reporting remain. The new branch starts at the verified checkpoint. Repeating preparation for the same source snapshot and settings returns the same continuation. For a subsequent interruption, resume the latest continuation ID.

For implementation failures, the agent saves a complete proposed manifest outside the run and runs `resume <run-id> --tasks /absolute/path/proposal.json`. The coordinator validates the new tasks, dependencies, file ownership, commands and budget against the original request before go. The continuation ID includes the proposed manifest. Changed proposals require new preparation. Accepted definitions must remain identical. Each unfinished goal and acceptance text must appear verbatim in a pending task covering its files. When merging tasks, concatenate those texts with a blank line between them and take the union of files. For each of lint, tests and check, retain a single identical argv or combine distinct commands in original order as `["sh", "-c", "command1 && command2"]` using Python `shlex.join` for each argv. Preserve integration checks. Review the dependency graph explicitly after merging. Legacy recovery carries no partial worker edits. Opted-in repair may carry only a validated committed candidate staged over the accepted base in a fresh disposable checkout.

Planning and approval should catch compilation dependencies before dispatch. The checkpoint guard recognizes directly named string unions and Zod enum types imported by exhaustive TypeScript Record mappings, including simple relative reexports. It uses task intent and source syntax heuristics. It cannot prove arbitrary changes compile. Include project-wide compilation in mandatory task checks whenever required. Keep dependent contract and mapping edits together.

Never edit a frozen manifest to renew a run. Resolve external blockers before approving recovery. Unknown spawn results, unresolved merges, uncertain stops and unconfirmed check processes block execution. Use `/pipeline status <run-id>` to inspect the reason and `/pipeline stop <run-id>` to confirm known stops. Never discard unknown effects to force a restart.

The CLI supports the same verbs with `python3 <runner> --repo <checkout> <verb> <argument>`. The skill supplies the paths.

## Check isolation and failure reports

Clarification gets a local guide and settings. Build and review receive local instructions, spec and a supervised `run_checks` command under `.pipeline-artifacts`. Review gets a clean pinned checkout and a diff. The controller independently checks the committed tree before and after review. The summary worker receives links to compact outcome data and validated reports.

Git subprocesses drop inherited repository, index and injected configuration overrides. Supervised checks and hooks default to `NODE_ENV=test`, include development dependencies and use worktree-local temporary directories and common caches. Project variables remain available. Approve explicit overrides such as `["env","NODE_ENV=production","npm","run","build"]` for production builds. Append approved setup argv to the supplied `isolated_launcher` even for the first install. Workers do not inherit check subprocess variables. In npm projects without an existing or in-scope root .npmrc, the disposable checkout also gets an ignored cache setting. Explicit npm overrides, existing project configuration and custom tools still require the launcher or explicit approved local paths. Generated hook programs stay under controller control. Logs go to worktree-local .pipeline-artifacts/checks and validated diagnostic copies under attempts. Worker logs never authorize integration.

Use a separate setup command when linking dependencies. Before the next command, an untracked dependency directory symlink at the root or a tracked package workspace becomes a local directory with package links and local Vite cache slots. Package contents remain shared. Custom tools writing inside packages require project-specific setup or local installation.

## Automatic recovery after approval

On the legacy path, build and review attempts share the task attempt limit and eligible retries rebuild from the accepted integration checkpoint after confirmed stops and owned-checkout cleanup. Opted-in continuations instead distinguish candidate repair from bounded replacement of an invalid reviewer; see the runbook below. Uncommitted edits are not replayed. A builder can leave a short plain-text progress.txt beside its report. The next builder receives up to 4096 bytes as untrusted context. Exclude secrets.

On each tick the watchdog observes HEAD, report time, progress file content and file metadata for up to 2048 declared paths (a bounded directory sample for wildcard scope), and of the worker's own probes and logs in `.pipeline-artifacts`. It cannot see thinking or all tool activity. After half the configured inactivity interval it queues one checkpoint request per worker. Delivery may wait until the current turn ends. Sending a reminder does not reset the clock. At the full interval inactivity invokes failure handling subject to the applicable retry gates. The hard attempt timeout still applies.

Explicit context exhaustion permits a fresh attempt only within the applicable allowance and verified-stop gates. A replacement receives a short task overview and paths to local evidence. It does not inherit the previous conversation. A provider limit moves selection down the approved list. Unknown spawn results and unconfirmed stops require reconciliation. No monetary cap is imposed.

Implementation failures are eligible for retry only within limits and progress gates. Environment and permission failures pause the affected task. Legacy infrastructure handling also pauses; opted-in reviewer-only infrastructure failure may permit bounded replacement after confirmed stop and candidate revalidation. See `attempts/<task>/<attempt>/failure.json`, `checks/` and `events.jsonl` in the run directory. Inactivity alone is classified as `idle_stall` even when the legacy reason reads `permission_stall`. A missing report alone cannot prove a permission prompt.

## Settings

The `model_tiers` list in [settings.json](settings.json) sets the order for clarification, build, review and final summaries. Each entry names a provider, `claude-code` for Anthropic or `codex` for OpenAI Codex, and a model. The role supplies the reasoning level. Use `not_before` with an explicit UTC offset to delay eligibility. Opus 5.6 leads the shipped list. The remaining order is an editable preference, not a measured ranking.

The runner skips entries Pi does not offer, without launching a worker. Pi reports no usage windows, so an exhausted plan shows when a worker fails; the selection then moves down the list. Actual worker launches still count against existing limits. No unapproved provider is added when the list runs out.

The order is part of the approval. Previously frozen runs keep their original code and settings. Without `model_tiers`, each role uses its own model and optional `fallbacks` for build and review.

Limits cover active workers, total execution spawns, attempts, elapsed run/attempt time, stalls, lease TTL, tick period, and check timeouts. Hard ceilings are three attempts and 24 hours. Limits are frozen at go; changing the spec, tasks, or frozen settings invalidates approval. Timeouts are enforced at ticks, so a watch must be running. `tick_seconds` accepts whole minutes from 60 through 3600. While macOS reports memory pressure, a run with a worker active starts no further builder; `status --brief` then shows `memory_hold: true`.

## Task contract

New plans should include a final `goal-verification` task with every other task as a direct dependency. Use the same task shape and explicitly authorize its repair files and checks. The controller runs integration checks on its candidate before review so missing outcomes can be repaired within the ordinary retry budget. The reviewer evaluates the combined result against the spec. If tasks are blocked, the controller verifies the checkpoint, marks the suite pending and writes a local summary without launching a reporting worker. Once all tasks are accepted, the controller repeats integration checks at finalization. A failure at that last stage blocks publication of a successful outcome. Older manifests without this task retain their existing final checks. The controller never adds unapproved tasks or expands file scope.

`tasks.json` is an object, not a bare list:

```json
{
  "tasks": [{
    "id": "answer",
    "goal": "Create answer.txt containing 42",
    "acceptance": "answer.txt contains exactly 42 followed by a newline",
    "dependencies": [],
    "expected_files": ["answer.txt"],
    "lint": ["python3", "-c", "from pathlib import Path; assert Path('answer.txt').read_text().endswith(chr(10))"],
    "tests": ["python3", "-c", "from pathlib import Path; assert Path('answer.txt').read_text().strip() == '42'"],
    "check": ["python3", "-c", "from pathlib import Path; assert Path('answer.txt').read_bytes() == b'42\\n'"]
  }],
  "integration_checks": [["python3", "-c", "from pathlib import Path; assert Path('answer.txt').read_text().strip() == '42'"]]
}
```

Commands are argv arrays, never implicit shell strings. If shell semantics are essential, explicitly approve an argv command such as `["sh", "-c", "..."]`; commands execute project code with the current user's rights. Include dependency installation/setup in your approved commands as needed. Expected files are literal relative paths. Use `["*"]` only to reserve the entire tree; no other task runs beside it. Its rejected commit is kept for repair like any other. Overlapping tasks serialize; dependency cycles and traversal are rejected.

Worker/reviewer report JSON includes `status`, `files` (list), `check_result`, `problem`, and full `commit` SHA. Combined textual content is at most 80 words. Build status: `done` or `failed`; review status: `accepted` or `rejected`. Review is bound to the exact commit. Final `summary.md` is at most 150 words. Detailed check logs remain artifacts; agents never receive another agent's conversation.

## Checks and boundaries

Every worker gets a pre-commit lint/test hook. A worker can bypass hooks, so review reruns lint, tests and acceptance on a clean committed tree. Passing the worker's own checks does not imply acceptance. Reviewers use task criteria, the complete diff and their own check outputs for initial judgment, then verify prior controller-supplied regression cases without builder reasoning.

Workers have a full shell: Pi's subagents have no edit-only mode, and no worker starts until the coordinator opts the checkout in. Git worktrees are not security sandboxes. Skills cannot prohibit a malicious agent from editing files outside its task. Stalls are detected heuristically. The controller confirms workers stopped before destructive recovery and verifies disposable-worktree ownership; uncertain stops quarantine the attempt. Main is not reset or cleaned. Accepted changes collect on a separate integration branch; inspect and merge it yourself.

## Evidence

State, append-only events, reports, diffs, and checks live under `.pipeline/` (ignored). Keep Pi open and the computer awake during a run. A restart is recoverable from files. Delayed reviews follow the reconciliation rules below. After a pause in the watch a builder Roam confirms as the same worker goes on, within its attempt time; one it cannot confirm is replaced and consumes an attempt.

## Verification

```sh
PYTHONPYCACHEPREFIX=/tmp/pipeline-pycache python3 -m unittest discover -s pipeline/tests -v
python3 pipeline/pipeline.py dry-run
```

The dry run labels simulated agents explicitly and uses actual Git commits and real check commands. It does not claim that a provider completed a live task. Preserve evidence until you have reviewed the integration branch.

## Workers and handoff

The controller writes a worker's prompt and inputs into its own worktree and copies validated results centrally. An unresolved spawn or unconfirmed stop keeps the run quarantined and blocks a new execution run until reconciled.

The summary worker writes changed filenames, checks, blockers and next action in 60 words or fewer, linking validated build reports for longer lists. The controller validates the artifact and queues one short prompt with its path to the coordinating agent. It writes a labeled fallback if the summary is unavailable. An unconfirmed delivery is recorded in state.json and never retried automatically.

The run state calls a worker's name `thread_id` and the coordinating agent `parent_thread_id`. A checkout whose `.pipeline/project.json` names anything but `roam` holds another app's runs and is refused; use a separate clone.

## Opted-in repair runbook

Do not execute these examples as a documentation check. New runs and untouched legacy paths keep their defaults; only an explicitly opted-in continuation enables candidate reuse and reviewer replacement. Controls then follow its verified lineage, without a global setting.

Prepare from the latest verified source, with a complete manifest outside the frozen run:

```text
RUNNER resume <latest-id> --incremental-repair --tasks <absolute-proposal.json>
```

The proposal may add this top-level field alongside its complete tasks and integration_checks (this fragment alone is not a manifest):

```json
{
  "repair_strategy": {
    "a": {
      "approach": "Preserve parser and isolate numeric conversion",
      "regressions": ["K2"],
      "extra_builds": 1,
      "start": "candidate"
    }
  }
}
```

Key strategies by pending task ID. Require a substantive changed approach or revised decomposition, referenced outstanding cases, and explicit non-boolean integer extra_builds in 0..min(3,max_attempts). start is candidate or checkpoint. Preserve verbatim obligations, exact accepted definitions, dependencies, file unions and ordered commands including integration checks. Reject wider scope, weakened checks, ambiguous mappings, stale or repeated strategies and copied grants. A grant is consumed once per origin. Source, proposal, settings and evidence are frozen into preparation identity and revalidated at go; a stale sibling cannot execute after another successor starts.

Validate the checkpoint, failure matrix, independent checkpoints, candidate compatibility, cumulative launches, remaining goal limits and new allowance. Require fresh continuation approval through normal go; never edit old approvals. An extension requires a concrete changed strategy and explicit additional allowance within every hard ceiling. Approval must disclose the cumulative history; it cannot silently renew capacity. Once authorized and validated, run:

```text
RUNNER go <new-id>
```

Default to three lifetime implementation attempts including the initial build; lower configured caps win. Renames, wording changes and continuation IDs do not reset history. Stop after the same failure twice without independently measured progress, or two repairs without fewer blockers. Only formerly failing independent checks now passing or independently confirmed resolutions count. Exhaustion stops work even with progress. Reserve mandatory reviews and summary; reviewer replacement consumes a bounded review slot and spawn, never an extra implementation allowance. The initial review and replacements share at most three local attempt slots, with lower caps honored; no fourth slot or builder fallback on exhaustion. Keep per-run clocks, leases, watchdogs, tier selection and spawn limits. Token usage is unknown in Roam, never zero or guessed savings. Report acceptance rates with denominators and pending counts; no terminal results means null.

| Cause | Required recovery |
|---|---|
| Valid defect or omission | Repair a compatible, validated candidate within allowance |
| Invalid report, wrong SHA or confirmed reviewer-only infrastructure failure | Fresh isolated reviewer replacement on the same revalidated revision within slots |
| Environment or permission failure | Pause and remediate prerequisites; do not treat remediation as implementation progress |
| Context exhaustion | Fresh builder with verified progress and remaining allowance |
| Unsuitable approach | Changed strategy and authorized rebuild from accepted checkpoint |
| Conflicting requirements or expanded scope | Clarification and approval |
| Uncertain spawn, stop, ownership, candidate integrity or integration | Quarantine and reconcile before further effects |

Require confirmed stops of prior workers and check subprocesses before preserving eligible committed candidates or disposing of owned trees. Preserve candidate refs, receipts and evidence, even on the last attempt. Never replay arbitrary uncommitted edits or publish rejected candidates. Revalidate contract, accepted base, scope and integrity before every reuse. A known incompatible or absent candidate allows only a separately authorized checkpoint rebuild; suspected tampering blocks dispatch and cleanup.

Rollback prepares a new verified successor with `RUNNER resume <latest-id> --no-incremental-repair`, followed by validation and fresh go. It disables candidate reuse and reviewer replacement while retaining history, limits, refs and counters. Never toggle a frozen run in place or change a global setting to bypass limits.

Keep notes about a recovery to at most 80 words plus paths to the complete local evidence: original restrictions, latest IDs, checkpoint, manifest, unresolved findings, changed strategy, attempts used and checks. No conversations or private artifacts belong in them. Exhausted allowance, unresolved uncertainty or an external blocker requires a recorded stop and next viable action, never an unconditional retry.

Recovery review evidence is cumulative. Each opted-in reviewer receives matrix_path and must independently resolve every outstanding case after its initial inspection and approved checks. Acceptance with unresolved, unknown or contradictory findings cannot integrate. Empty rejection sidecars retain the rejection report. Verified legacy rejection reports enter the same matrix; missing or unbound evidence blocks recovery. Legacy retries still start from the accepted checkpoint, with opt-in limited to a newly prepared continuation. Strategy identities remain consumed per origin across the entire verified lineage, including intervening strategies and zero-build continuations; an earlier strategy cannot renew allowance.

Reviewers can record a case as advisory when it is real but should not cost another round: a test missing for behavior that is right, a rare defect that does no lasting harm, or a gap only hand-edited evidence can show. Security, data loss, privacy and accessibility always block. Advisory cases stay in findings.json and the matrix and do not block acceptance. `status --brief` of a finished run lists those still open across its whole lineage as `advisories`, for the coordinator to report. The rule is in pipeline-review/SKILL.md; when unsure the outcome is failed.

A review after a repair also gets repair_diff_path, the diff from the rejected candidate to the new commit, and concentrates on it and on the outstanding cases.

## Unchanged repair seeds and checkpoint ownership

Do not start a live pipeline to repair the pipeline itself when the user requests direct edits. Exercise recovery using disposable repositories and fake workers.

If a failed worker left the exact staged candidate untouched, stop for the missing evidence. Do not rebuild it, grant another attempt, accept it or delete the rejected reference. For an older dirty-checkout quarantine run `RUNNER reconcile-seed <run-id>` first. Only a verified unchanged seed is eligible for `RUNNER reconcile-seed <run-id> --apply`, which repeats verification and records a blocked run. Any other difference or uncertain effect stays quarantined. No worker starts.

If a run was quarantined over the file list in a build report, or because the project tracks files like `[slug].astro` (`Scope requires literal relative file paths` or `Report scope mismatch`), run `RUNNER reconcile-report <run-id>` first. It confirms idle workers, stopped checks, unchanged candidates, matching launches and never-launched tasks. With `--apply` it preserves each candidate and records a blocked run ready for `resume`. Any other cause or uncertain effect stays quarantined. No worker starts. Newer controllers treat that list as a description and check every commit against the approved files in Git instead. They do not quarantine tasks that never launched.

Before a continuation, check the remaining lifetime builds against every pending checkpoint sharing the origin. Require the exact portable replay inputs for each defect. Where an unknown check depends on a later checkpoint, the proposed manifest may include a top-level `finding_owners` object mapping that fingerprint to a pending direct dependent with the same origin. Keep the obligation visible until that owner independently passes it. Failed or conflicting findings cannot be deferred. Start a newly reached dependent at the accepted checkpoint. Never seed it from its predecessor's rejected candidate. Respect the user's stop and all limits.

## Automatic repair batches

For new implementation goals the coordinator uses `request --autonomous -- "request text"`. Direct CLI requests without the flag keep the original policy. The coordinator supplies a fresh repair strategy and regression list on continuation, omitting `extra_builds` for automatic allocation. The runner checks history at preparation and again at go. Each batch adds up to three builds when existing capacity is insufficient. A task and its split successors share 30 builds total and all continuations share one 24-hour deadline starting at request creation. Shorter user limits take priority. These are execution limits, not a monetary cap.

The coordinator must be active to diagnose failures and prepare successors. A tick alone does not design a new strategy. Existing approvals, review requirements, per-run limits, quarantine and stop controls remain in effect.

## Review timeout recovery

The controller starts a new attempt clock after each reviewer launch. Pre-review checks and builder time do not consume it. The run deadline still applies. When polling is late, the controller checks the recorded reviewer, provider, model and lifecycle under the run lock. A matching live reviewer stays under observation and an idle reviewer goes through normal validation. Neither path resets the attempt deadline. A timed-out reviewer requires a confirmed worker stop. A report it finished within its time is then validated as usual; notes without a report, or a late report, count for nothing and a fresh reviewer takes over. The controller checks the owned checkout and waits up to two tick intervals for its check processes to exit. It retains the original records and binds any interrupted check to a digest in run state. A live or ambiguous process cannot authorize cleanup. A reviewer replacement must use the unchanged candidate in a fresh checkout, repeat pre-review checks and consume a review slot and spawn. No extra implementation grant is made.

For old quarantined attempts, use the skill's reconcile-review procedure. Reconciliation never starts a worker or accepts the candidate. A verify-only continuation must validate the source again before dispatch.
