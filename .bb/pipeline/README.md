# bb pipeline

One reusable command, four editable model roles, file-backed state, and a model-free scheduler. Python 3.9+ and Git are required on the bb server host. No third-party Python packages.

## Start

For a shared bb installation, link the five pipeline skill directories under `~/.bb/skills/` to their counterparts in this checkout's `.bb/skills/`. New threads use the current local checkout. Project skills with matching names take precedence. No separate runner copy is needed in a standard bb Git project with a commit. On first request the runner binds ignored `.pipeline/` state to the invoking project. On the first live tiered request it registers a minute tick for planning recovery. For implementation requests the coordinating skill runs go after validating the detailed plan. Explicit plan-only instructions and user-defined gates still apply. Existing installations retain project settings and schedules. Approval snapshots the runner and role instructions for each run. Keep this checkout at its linked path.

In bb, invoke `/pipeline` followed by your request, for example:

```text
/pipeline Build a notes app with search
```

The wrapper opens the configured clarify thread. The coordinator checks the spec, task boundaries, failure cases and independent verification against the request, then starts execution without a routine approval prompt. The agent runs the commands for you. Slash commands remain optional. `/pipeline status <run-id>` and `/pipeline stop <run-id>` wrap the corresponding commands. If the skill is missing from an existing thread, open a fresh thread in this repository.

Use `status <run-id> --brief` for a read-only overview of manifest tasks, checkpoint, remaining run spawns and blocked dependencies. Each primary blocker includes the last recorded failed attempt when available, so a terminal capacity limit can be traced to the worker failure. Remaining spawns do not grant attempts or extend lifetime limits. Plain `status` still returns the complete state.

## Recover an interrupted or blocked run

The coordinator monitors execution and handles recovery. You can also request a resume explicitly. The shared runner verifies the original approval, accepted reviews and integration history, stops tracked execution, and prepares a linked continuation. It leaves the old runtime, attempts, branch and evidence in place. If no task was accepted, recovery uses the approved base. Automatic merges are checked with Git's `merge-tree --write-tree` and fail closed if unsupported.

After exhaustion the coordinator checks the checkpoint, retained tasks, lifetime allowance and cumulative usage. A successor requires the recovery gates below before the coordinating chat forks once. The new chat runs go and receives the terminal handoff. Execution continues only within authorized limits toward independent goal verification and integration checks. Exhaustion requires reassessment, not an unconditional recovery loop. CLI resume alone only prepares state. A user stop, goal-wide cap or unresolved external blocker takes precedence. Accepted tasks keep their revisions. Failed and dependency-blocked tasks become pending with the same dependencies. If all tasks were accepted, only integration checks and reporting remain. The new branch starts at the verified checkpoint. Repeating preparation for the same source snapshot and settings returns the same continuation. For a subsequent interruption, resume the latest continuation ID.

For implementation failures, the agent saves a complete proposed manifest outside the run and runs `resume <run-id> --tasks /absolute/path/proposal.json` with the shared CLI. The coordinator validates the new tasks, dependencies, file ownership, commands and budget against the original request before go. The continuation ID includes the proposed manifest. Changed proposals require new preparation. Accepted definitions must remain identical. Each unfinished goal and acceptance text must appear verbatim in a pending task covering its files. When merging tasks, concatenate those texts with a blank line between them and take the union of files. For each of lint, tests and check, retain a single identical argv or combine distinct commands in original order as `["sh", "-c", "command1 && command2"]` using Python `shlex.join` for each argv. Preserve integration checks. Review the dependency graph explicitly after merging. Legacy recovery carries no partial worker edits. Opted-in repair may carry only a validated committed candidate staged over the accepted base in a fresh disposable checkout.

Planning and approval should catch compilation dependencies before dispatch. The checkpoint guard recognizes directly named string unions and Zod enum types imported by exhaustive TypeScript Record mappings, including simple relative reexports. It uses task intent and source syntax heuristics. It cannot prove arbitrary changes compile. Include project-wide compilation in mandatory task checks whenever required. Keep dependent contract and mapping edits together.

Never edit a frozen manifest to renew a run. Resolve external blockers before approving recovery. Unknown spawn results, unresolved merges, uncertain stops and unconfirmed check processes block execution. Use `/pipeline status <run-id>` to inspect the reason and `/pipeline stop <run-id>` to confirm known stops. Never discard unknown effects to force a restart.

The CLI supports the same verbs with `python3 <shared-runner> --repo <checkout> <verb> <argument>`. In normal bb use, the skill supplies the paths. The scheduled tick handles execution automatically.

## Check isolation and failure reports

Clarification gets a local guide and settings. Build and review receive local instructions, spec and a supervised `run_checks` command under `.pipeline-artifacts`. Review gets a clean pinned checkout and a diff. The controller independently checks the committed tree before and after review. The summary worker receives links to compact outcome data and validated reports.

Git subprocesses drop inherited repository, index and injected configuration overrides. Supervised checks and hooks default to `NODE_ENV=test`, include development dependencies and use worktree-local temporary directories and common caches. Project variables remain available. Approve explicit overrides such as `["env","NODE_ENV=production","npm","run","build"]` for production builds. Append approved setup argv to the supplied `isolated_launcher` even for the first install. Separate BB threads do not inherit check subprocess variables. In npm projects without an existing or in-scope root .npmrc, the disposable checkout also gets an ignored cache setting. Explicit npm overrides, existing project configuration and custom tools still require the launcher or explicit approved local paths. Generated hook programs stay under controller control. Logs go to worktree-local .pipeline-artifacts/checks and validated diagnostic copies under attempts. Worker logs never authorize integration.

Use a separate setup command when linking dependencies. Before the next command, an untracked dependency directory symlink at the root or a tracked package workspace becomes a local directory with package links and local Vite cache slots. Package contents remain shared. Custom tools writing inside packages require project-specific setup or local installation.

## Automatic recovery after approval

On the legacy path, build and review attempts share the task attempt limit and eligible retries rebuild from the accepted integration checkpoint after confirmed stops and owned-checkout cleanup. Opted-in continuations instead distinguish candidate repair from bounded replacement of an invalid reviewer; see the runbook below. Uncommitted edits are not replayed. A builder can leave a short plain-text progress.txt beside its report. The next builder receives up to 4096 bytes as untrusted context. Exclude secrets.

On each tick the watchdog observes HEAD, report time, progress file content and file metadata for up to 2048 declared paths (a bounded directory sample for wildcard scope), and of the worker's own probes and logs in `.pipeline-artifacts`. It cannot see thinking or all tool activity. After half the configured inactivity interval it queues one checkpoint request per worker. Delivery may wait until the current turn ends. Sending a reminder does not reset the clock. At the full interval inactivity invokes failure handling subject to the applicable retry gates. The hard attempt timeout still applies.

Explicit context exhaustion permits a fresh attempt only within the applicable allowance and verified-stop gates. A replacement receives a short task overview and paths to local evidence. It does not inherit the previous conversation. A provider limit moves selection down the approved list. Unknown spawn results and unconfirmed stops require reconciliation. Token telemetry does not impose a monetary cap.

Implementation failures are eligible for retry only within limits and progress gates. Environment and permission failures pause the affected task. Legacy infrastructure handling also pauses; opted-in reviewer-only infrastructure failure may permit bounded replacement after confirmed stop and candidate revalidation. See `attempts/<task>/<attempt>/failure.json`, `checks/` and `events.jsonl` in the run directory. Inactivity alone is classified as `idle_stall` even when the legacy reason reads `permission_stall`. A missing report alone cannot prove a permission prompt.

## Settings

The shared `model_tiers` list in [.bb/pipeline/settings.json](settings.json) sets the order for clarification, build, review, final summaries and weekly proposals. Each entry names a provider and model. The role supplies the reasoning level. Use `not_before` with an explicit UTC offset to delay eligibility. Opus 5.6 leads the shipped list. The remaining order is an editable preference, not a measured ranking.

The runner checks provider availability, permission modes, model support, reasoning and reported usage windows. A full account window skips that provider. A full Fable window skips Fable variants while leaving other Claude models eligible. Availability checks can skip multiple entries without launching a worker. Actual worker launches still count against existing limits. No unapproved provider is added when the list runs out.

The schedule and order are part of the approval. Previously frozen runs keep their original code and settings. Without tiers, legacy role selections and optional build/review fallbacks retain their original behavior. Use `bb provider models <provider> --json` to inspect model IDs. Use the existing BB accounts.

Limits cover active threads, total execution spawns, attempts, elapsed run/attempt time, stalls, lease TTL, tick period, and check timeouts. Hard ceilings are three attempts and 24 hours. Limits are frozen at go; changing the spec, tasks, or frozen settings invalidates approval. Scheduling is tick-granular: bb must remain running to enforce timeouts. Tick frequency is one minute by default; `tick_seconds` accepts whole minutes from 60 through 3600. Rerun `install` after editing it to update the schedule.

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

Commands are argv arrays, never implicit shell strings. If shell semantics are essential, explicitly approve an argv command such as `["sh", "-c", "..."]`; commands execute project code with the current user's rights. Include dependency installation/setup in your approved commands as needed. Expected files are literal relative paths. Use `["*"]` only to reserve the entire tree. Overlapping tasks serialize; dependency cycles and traversal are rejected.

Worker/reviewer report JSON includes `status`, `files` (list), `check_result`, `problem`, and full `commit` SHA. Combined textual content is at most 80 words. Build status: `done` or `failed`; review status: `accepted` or `rejected`. Review is bound to the exact commit. Final `summary.md` is at most 150 words. Detailed check logs remain artifacts; agents never receive another agent's conversation.

## Checks and boundaries

Claude workers get a PostToolUse lint hook and scoped settings; every worker gets a pre-commit lint/test hook. Providers can bypass hooks, so review reruns lint, tests and acceptance on a clean committed tree. Passing the worker's own checks does not imply acceptance. Reviewers use task criteria, the complete diff and their own check outputs for initial judgment, then verify prior controller-supplied regression cases without builder reasoning.

Provider allowlists and Git worktrees are not security sandboxes. Skills cannot prohibit a malicious agent from reading accessible transcripts or editing files outside its task. No universal enforced after-every-edit hook exists across providers. Permission stalls are detected heuristically. The controller confirms workers stopped before destructive recovery and verifies disposable-worktree ownership; uncertain stops quarantine the attempt. Main is not reset or cleaned. Accepted changes collect on a separate integration branch; inspect and merge it yourself.

## Automations and evidence

`install` creates three script automations: a minute tick, daily KPIs/knowledge at 09:00, and weekly proposal dispatch Monday 09:15 in the configured timezone. Reinstall updates registered scripts. The weekly script starts one strong summary-role thread; proposals never apply automatically. State, append-only events, reports, diffs, and checks live under `.pipeline/` (ignored). Knowledge lives in `docs/pipeline/knowledge.md`, below 200 lines. Generated-only changes do not retrigger knowledge refresh.

The optional bb Tokenomics adapter records provider-reported thread token totals with provenance when exposed. Missing or unavailable totals are labeled unavailable; context sizes and estimates are never substituted. The totals are snapshots at collection, not billing invoices. KPI denominators and pending counts accompany rates, with null for zero denominators.

Keep Awake is enabled by install. Verify with `bb keep-awake status`. It prevents idle sleep while bb runs, not shutdown, power loss, or all lid-close behavior. Do not quit bb during an unattended run. A restart is recoverable from files. Delayed reviews follow the reconciliation rules below. Expired build leases still consume an attempt. Script automations have a 15-minute invocation ceiling, so ticks are short and checks are time-bounded.

## Verification

```sh
PYTHONPYCACHEPREFIX=/tmp/pipeline-pycache python3 -m unittest discover -s .bb/pipeline/tests -v
python3 .bb/pipeline/pipeline.py dry-run
```

The dry run labels simulated agents explicitly and uses actual Git commits and real check commands. It does not claim that a provider completed a live task. Preserve evidence until you have reviewed the integration branch.

## Installed project and permission preflight

Open a standard Git project with a commit. Shared skills use its bb identity automatically. Personal projects cannot attach to Git worktrees.

Preflight inspects known Claude and Codex permission settings, reports broad inherited allowances without printing their command contents, and selects explicit spawn modes (Claude `accept-edits`, other supported providers `auto`). It does not modify global settings or claim OS isolation. Inherited broad Claude allowances make enforcement limited. Removing those allowances is a separate user configuration choice. Artifact output stays inside the assigned worktree; the controller copies validated results centrally. An unresolved spawn or unconfirmed stop keeps the run quarantined and blocks a new execution run until manually reconciled.

Advanced installations can set `control_project_id`, `control_environment_id` and an absolute `state_root` when control threads and worktrees need different storage. Global invocations in ordinary repositories omit these machine-specific settings.

Pipeline requests store the invoking `BB_THREAD_ID` as `parent_thread_id` and use it as the clarify thread’s parent. For ordinary requests, build, review, and summary threads use the run’s clarify thread as their parent. Continuation routing is specified below. Spawns pass `--parent-thread` only when a parent is available; requests outside a BB thread and older runs without a clarify thread omit it. Automatic parent notifications remain off. The summary worker writes changed filenames, checks, blockers and next action in 60 words or fewer, linking validated build reports for longer lists. The controller validates the artifact and queues one short prompt with its path directly to the invoking thread. It writes a labeled fallback if the summary is unavailable. An unconfirmed delivery is recorded in state.json and never retried automatically. Weekly proposals and requests without an invoking thread send no prompt.

## Opted-in repair runbook

These are parent-only examples for a runtime that supports the approved section 2 contract. The manager validates and releases that runtime before use; editing these instructions does not activate it. Do not execute examples as a documentation check. New runs and untouched legacy paths keep their defaults; only an explicitly opted-in continuation enables candidate reuse and reviewer replacement. Controls then follow its verified lineage, without a global setting.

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

Validate the checkpoint, failure matrix, independent checkpoints, candidate compatibility, cumulative launches, measured spend (or unknown), remaining goal limits and new allowance. Require fresh continuation approval through normal go; never edit old approvals. An extension requires a concrete changed strategy and explicit additional allowance within every hard ceiling. Approval must disclose the cumulative history; it cannot silently renew capacity. Once authorized and validated, the new coordinator runs:

```text
RUNNER go <new-id>
```

Default to three lifetime implementation attempts including the initial build; lower configured caps win. Renames, wording changes and continuation IDs do not reset history. Stop after the same failure twice without independently measured progress, or two repairs without fewer blockers. Only formerly failing independent checks now passing or independently confirmed resolutions count. Exhaustion stops work even with progress. Reserve mandatory reviews and summary; reviewer replacement consumes a bounded review slot and spawn, never an extra implementation allowance. The initial review and replacements share at most three local attempt slots, with lower caps honored; no fourth slot or builder fallback on exhaustion. Keep per-run clocks, leases, watchdogs, tier selection and spawn limits. Missing telemetry is unknown with coverage and a reason, never zero or guessed savings. Report acceptance rates with denominators and pending counts; no terminal results means null.

| Cause | Required recovery |
|---|---|
| Valid defect or omission | Repair a compatible, validated candidate within allowance |
| Invalid report, wrong SHA or confirmed reviewer-only infrastructure failure | Fresh isolated reviewer replacement on the same revalidated revision within slots |
| Environment or permission failure | Pause and remediate prerequisites; do not treat remediation as implementation progress |
| Context exhaustion | Fresh builder with verified progress and remaining allowance |
| Unsuitable approach | Changed strategy and authorized rebuild from accepted checkpoint |
| Conflicting requirements or expanded scope | Clarification and approval |
| Uncertain spawn, stop, ownership, candidate integrity or integration | Quarantine and reconcile before further effects |

Require confirmed stops of prior workers and check subprocesses before preserving eligible committed candidates or disposing of owned trees. Preserve candidate refs, receipts and evidence, even on the last attempt. A separate parent archive may follow verified termination and preservation; workers never archive the source. Never replay arbitrary uncommitted edits or publish rejected candidates. Revalidate contract, accepted base, scope and integrity before every reuse. A known incompatible or absent candidate allows only a separately authorized checkpoint rebuild; suspected tampering blocks dispatch and cleanup.

Rollback prepares a new verified successor with `RUNNER resume <latest-id> --no-incremental-repair`, followed by validation and fresh go. It disables candidate reuse and reviewer replacement while retaining history, limits, refs and counters. Never toggle a frozen run in place or change a global setting to bypass limits.

At continuation go, capture nonempty BB_THREAD_ID as execution parent, separate from planner lifecycle. The fork regression is thr_old → thr_new: build, review and summary use thr_new and the terminal handoff targets thr_new once. A later continuation follows thr_new → thr_next and targets thr_next. Preserve the source records and never inspect or stop the new coordinator as a clarifier or depend on an archived stale planner. In headless continuation routing, use the verified available fallback parent and omit --parent-thread when no parent is available; do not invent a coordinator or send a handoff without a target. The ordinary request → clarifier → workers remains unchanged. Keep automatic parent notifications off and reconcile ambiguous handoff delivery without resending blindly.

Use handoffs of at most 80 words plus paths to the complete local evidence: original restrictions, latest IDs, checkpoint, manifest, unresolved findings, changed strategy, cumulative consumption and checks. No conversations or private artifacts belong in those handoffs. Exhausted allowance, unresolved uncertainty or an external blocker requires a recorded stop and next viable action, never an unconditional retry.

Recovery review evidence is cumulative. Each opted-in reviewer receives matrix_path and must independently resolve every outstanding case after its initial inspection and approved checks. Acceptance with unresolved, unknown or contradictory findings cannot integrate. Empty rejection sidecars retain the rejection report. Verified legacy rejection reports enter the same matrix; missing or unbound evidence blocks recovery. Legacy retries still start from the accepted checkpoint, with opt-in limited to a newly prepared continuation. Strategy identities remain consumed per origin across the entire verified lineage, including intervening strategies and zero-build continuations; an earlier strategy cannot renew allowance.

Reviewers can record a case as advisory when the delivered product behaves correctly and the gap needs hand-edited evidence or input no real run can produce. Advisory cases stay in findings.json and the matrix but do not block acceptance. The rule is in pipeline-review/SKILL.md; when unsure the outcome is failed.

## Unchanged repair seeds and checkpoint ownership

Do not start a live pipeline to repair the pipeline itself when the user requests direct edits. Exercise recovery using disposable repositories and fake workers.

If a failed worker left the exact staged candidate untouched, stop for the missing evidence. Do not rebuild it, grant another attempt, accept it or delete the rejected reference. For an older dirty-checkout quarantine run `RUNNER reconcile-seed <run-id>` first. Only a verified unchanged seed is eligible for `RUNNER reconcile-seed <run-id> --apply`, which repeats verification and records a blocked run. Any other difference or uncertain effect stays quarantined. No worker starts.

If a run was quarantined because a build report shortened its file list, or because the project tracks files like `[slug].astro` (`Scope requires literal relative file paths` or `Report scope mismatch`), run `RUNNER reconcile-report <run-id>` first. It confirms idle workers, stopped checks, unchanged candidates, matching launches and never-launched tasks. With `--apply` it preserves each candidate and records a blocked run ready for `resume`. Any other cause or uncertain effect stays quarantined. No worker starts. Newer controllers treat folders, globs and phrases in that list as descriptions, still refuse a named path outside the approved files, and do not quarantine tasks that never launched.

Before a continuation, check the remaining lifetime builds against every pending checkpoint sharing the origin. Require the exact portable replay inputs for each defect. Where an unknown check depends on a later checkpoint, the proposed manifest may include a top-level `finding_owners` object mapping that fingerprint to a pending direct dependent with the same origin. Keep the obligation visible until that owner independently passes it. Failed or conflicting findings cannot be deferred. Start a newly reached dependent at the accepted checkpoint. Never seed it from its predecessor's rejected candidate. Respect the user's stop and all limits.

## Automatic repair batches

For new implementation goals the shared coordinator uses `request --autonomous -- "request text"`. Direct CLI requests without the flag keep the original policy. The coordinator supplies a fresh repair strategy and regression list on continuation, omitting `extra_builds` for automatic allocation. The runner checks history at preparation and again at go. Each batch adds up to three builds when existing capacity is insufficient. A task and its split successors share 30 builds total and all continuations share one 24-hour deadline starting at request creation. Shorter user limits take priority. These are execution limits, not a monetary cap.

The coordinator must be active to diagnose failures and prepare successors. The minute tick alone does not design a new strategy. Existing approvals, review requirements, per-run limits, quarantine and stop controls remain in effect.

## Review timeout recovery

The controller starts a new attempt clock after each reviewer launch. Pre-review checks and builder time do not consume it. The run deadline still applies. When polling is late, the controller checks the recorded review thread, provider, model and lifecycle under the run lock. A matching live reviewer stays under observation and an idle reviewer goes through normal validation. Neither path resets the attempt deadline. A timed-out reviewer requires a confirmed worker stop. The controller checks the owned checkout and waits up to two tick intervals for its check processes to exit. It retains the original records and binds any interrupted check to a digest in run state. A live or ambiguous process cannot authorize cleanup. A reviewer replacement must use the unchanged candidate in a fresh checkout, repeat pre-review checks and consume a review slot and spawn. No extra implementation grant is made.

For old quarantined attempts, use the shared skill's reconcile-review procedure. Reconciliation never starts a worker or accepts the candidate. A verify-only continuation must validate the source again before dispatch.
