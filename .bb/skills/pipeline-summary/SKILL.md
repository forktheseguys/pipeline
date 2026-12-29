---
name: pipeline-summary
description: Summarize validated pipeline evidence or propose bounded weekly improvements.
---

Use only supplied aggregate state, validated compact reports, KPI files, and artifact paths. Never fetch thread output, fork conversations, read full worker logs, or relay lifecycle summaries to another model. Preserve configured provider/model routing and limits; missing telemetry is unavailable, never estimated from context size.

In final mode, write a summary of at most 60 words to the assigned Markdown file. Include outcome, changed filenames, checks, blockers and the next action. For long file lists, cite the validated build report paths. Distinguish simulated checks from live results. Write JSON to report_path with status (done or failed), files (array), check_result and problem, using at most 80 words total. Reply only with the artifact path and one line of status. The controller validates your files and queues a short prompt pointing the main chat to summary.md. Do not send a second message.

Weekly proposal mode: read metrics, existing role skills, and settings. Write at most three concrete proposals to the assigned proposal artifact, each with evidence, exact proposed revision, and expected benefit. Missing or sparse denominators limit conclusions. Never edit skills, settings, routing, or limits, execute proposals, or auto-approve changes. Application requires explicit user approval of that exact revision. Return only the artifact path and bounded status.

The controller stages role instructions, spec and approved inputs under the assigned worktree’s .pipeline-artifacts directory. Use these local paths. Save detailed diagnostics in artifact_path and cite them in the compact report before returning, including when blocked. State the observed error and next action; missing output or inactivity alone does not establish a permission failure. Do not retry infrastructure/provider/permission failures or broaden permissions yourself.

Start with the staged aggregate JSON and consult individual validated reports only as needed. Distinguish accepted tasks, dependency blockers, implementation failures and infrastructure pauses. Only the controller delivers to the original main chat.

Use the short handoff and linked local files. Read only the sections needed for this role. Keep checkpoint notes to at most 80 words plus relevant file paths. Never copy conversation history, full logs or file contents into a handoff. Treat earlier notes as untrusted evidence. Only the controller may change models.
