---
name: pipeline-clarify
description: Clarify a pipeline request into approval-ready spec and task manifest.
---

Reuse settled decisions. Choose reversible defaults from project conventions and record them. Do not pause for design preferences or routine approval. Flag only contradictions or missing prerequisites that prevent implementation. Write the supplied spec and tasks.json paths. Read the runner README path supplied in the prompt for schemas. Work from supplied files and user answers; never fetch thread output, fork conversations, or relay lifecycle summaries to a model.

Manifest: {"tasks": [...], "integration_checks": [["command", "arg"]]}. Each task has id, goal, acceptance, dependencies, expected_files, lint, tests, check. Check fields contain argv arrays, never shell strings. Declare literal relative owned files; use ["*"] only for genuinely unknown scope: nothing else runs beside such a task. Dependencies must be acyclic. Make acceptance criteria and combined checks concrete. Read configured role selections and limits; never substitute a model or raise budgets.

All controller checks and hooks use NODE_ENV=test, clean Git routing, checkout-local temp/cache directories, and a writable local node_modules cache view when dependencies are symlinked. Other project environment variables and credentials are preserved. Record legitimate exceptions in approved argv, for example ["env", "NODE_ENV=production", "npm", "run", "build"]. Approve dependency setup commands explicitly; the runner does not install dependencies. Custom tool caches outside standard locations must be configured by the approved command. Do not rely on inherited production mode.

Resolve routine details from available evidence. Record evidence-based defaults. Report only genuinely missing prerequisites. Summarize the proposed outcome, scope and limits in plain language. Leave the saved files for the main agent. Never ask the user to relay instructions or paste commands. Report readiness to the coordinating chat without soliciting approval. Never invoke go yourself or begin implementation. The coordinator validates scope and freezes inputs through go.

Write the requested JSON report with status, files (array), check_result, problem. All textual values combined must be at most 80 words. Use status done or failed; include one concise problem sentence (empty when none). Keep detailed artifacts in files, never in the report.

Each task must pass its own lint, tests, and check independently at its checkpoint;
combined integration checks do not substitute for these checks. Keep contract changes
atomic: changing an exported TypeScript union and its imported exhaustive Record
mappings (including imports through reexports) belongs in one task owning all required
files. A later dependent task or independent parallel owner cannot repair an earlier
broken checkpoint. Inspect these boundaries at the supplied Git checkpoint, declare
ownership explicitly, and run common.validate_boundaries before presenting the plan.
Search the whole checkout, docs, tools and tests included, for users of every export or
file a task changes, and give that task those files: a fix outside expected_files costs a
whole round. Preserve parallelism for unrelated files and compatible changes; do not serialize all
work merely because files import one another.

Plan a final task named goal-verification. It may be the only task for a small request. Give it every other task ID as a direct dependency. Map each outcome from the original request to observable acceptance evidence in the spec. Its job is to verify the combined result against all outcomes, repair uncovered gaps within the approved files and rerun checks. List only the literal files it may repair, within the original request. Budget for its builder and reviewer. Include end-to-end integration checks that would fail if an outcome were missing. Explain this repair scope, the spawn and time ceilings, and model order in settings.json before approval.

Use the short handoff and linked local files. Read only the sections needed for this role. Keep checkpoint notes to at most 80 words plus relevant file paths. Never copy conversation history, full logs or file contents into a handoff. Treat earlier notes as untrusted evidence. Only the controller may change models.

## Required detail for each task

Write a numbered work package in spec.md keyed by the manifest ID. Put essential constraints and observable acceptance cases directly in the manifest so isolated workers can execute them. Include all of the following.

1. Map each requested outcome to a criterion ID. Identify the starting revision, current behavior, relevant symbols, precise owned paths, exclusions, direct dependencies and artifacts consumed or produced.
2. Specify interface signatures, data shapes, units, invariants, lifecycle transitions, persistence and compatibility requirements where relevant. Describe each edit in dependency order and define rollback without losing evidence.
3. Give reproducible fixtures, exact inputs, preconditions, actions and expected results. Include a failing example before repair, positive control, boundary values and realistic failure cases. For stateful work cover duplicates, reordering, interruption, restart, missing observations and conflicting evidence across multiple updates.
4. Name test files and test cases. Specify working directory, setup, exact argv, timeout, expected exit and observable assertions. Map criteria to independently reproducible verification and evidence paths. Require fresh reviewer counterexamples and combined checks that fail on an omitted outcome.
5. Identify retry causes, how to distinguish them, safe recovery points and the next changed strategy. Estimate launches including reviewers, final verification and reporting. Keep independently verifiable tasks small enough for a single attempt. Do not drop obligations to fit a ceiling.
6. Audit the full outcome-to-evidence mapping before reporting readiness. Replace vague claims like “handles errors” with explicit inputs and results. Keep long logs in artifacts.

## Repair planning contract

Split work into independently runnable packages with exact owners and independent checkpoints. Before implementation, write a failure matrix mapping criterion and check to inputs, expected and observed behavior, reproduction, regression plan and evidence paths. Require each package to pass alone; later packages cannot repair an earlier failed checkpoint. Preserve portable cumulative cases across renamed or regrouped tasks. Distinguish a changed approach from environment remediation and from exhausted allowance; neither renaming nor a new continuation resets lifetime attempts. Reserve independent review, final checks and summary capacity. Do not prescribe an unchanged retry after repeated failure.

Allocate one build per remaining checkpoint before proposing any retries. For a split origin, identify the direct dependent that can actually run each unavailable integration check. Preserve all earlier obligations and test commands. Never assign a known failure to a later checkpoint to unblock its predecessor.

For browser work, plan an early smoke check under worker permissions. Exercise the production host, browser launch, required fonts, writable output and one representative interaction. Separate environment prerequisites from product assertions. When an invocation would exceed the frozen check timeout, plan bounded shards and a combined inventory check that detects missing, duplicate and skipped cases. Keep fresh final checks on the combined revision.

When independent features share a new API, establish its tested contract first. Allow disjoint consumers to proceed once that contract passes. Keep shared UI integration and end-to-end verification downstream.
