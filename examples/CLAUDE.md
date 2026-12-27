# Using the Codex subagent

Use the `codex` MCP server for coding tasks that benefit from a persistent Codex conversation. These instructions target the canonical `full` (`29` tools) and `core` (`16` tools) profiles.

## Starting work

- Pick or create the project folder with keyless `codex_projects`. Save the returned `projects[].id` (or `id` and `project_id` from `select` and `create`) and pass it as `project_id` to `codex_start` (or pass an absolute `workdir`).
- Give Codex a concrete goal, the expected result, relevant constraints, and how to test it. Exclude passwords, tokens, and keys.
- Use only visible model, effort, and tier combinations listed by `codex_options` (`kind: "models"`). Visibility does not prove account entitlement. Discover enabled skill names with `codex_options` (`kind: "skills"` with `task_id`, `project_id`, or an existing absolute `workdir`, never paths) before starting work.
- For sensitive inspection, pass `access: "read"` and `approval_mode: "ask"` on `codex_start`. Do not treat the default `inherit` as a guaranteed human reviewer, and do not assume automatic reviewer safety.
- Use a new, unique `operation_id` for each keyed state-changing call (`codex_projects` selection and creation take no key). Reuse one only with unchanged arguments after a lost reply when safe. On uncertain delivery, inspect the original before acting, keep expired keys reserved, and never start new work automatically on an uncertain receipt.
- For an ordinary successful `codex_start`, the returned task record contains `id`. On MCP `2025-06-18` and newer, read `result.structuredContent.id` on the successful JSON-RPC reply. On earlier text-only revisions, parse `result.content[0].text` as JSON and read its `id`. `server.py call` prints that plain object with top-level `id`. Pass that value as `task_id` on later calls, and never use raw `result.id` or the JSON-RPC `id`.
- With MCP `2026-07-28` Tasks augmentation, `taskId` is an opaque handle for `tasks/get` and is distinct from bridge `task_id`. Use `tasks[].id` from `codex_list` (`source: "bridge"`) for already registered tasks, and keep native `sessions[].thread_id`, current `turn_id`, and `expected_turn_id` distinct.
- In `codex_requests` (`view: "details"`), `codex_prompt_human`, and `codex_respond`, pass the server-issued `pending_request_id` from the inbox. Canonical `full` and `core` profiles reject `request_id` as an input field.

## While Codex works

- Poll `codex_events` with the last processed `cursor` as `after` and `wait_seconds` up to 25. Fetch again immediately while `has_more` is true. Handle every pending request in each page, advancing `requests_cursor` with `pending_requests_next_cursor` independently of `after`.
- To watch several tasks, call `codex_events` with `"view": "outcome"` and explicit `task_ids` (up to 50), passing back only the applicable saved `cursors` by task ID. For global scans, pass `tasks_next_cursor` as `tasks_cursor` until it is `null`, keeping `tasks_cursor`, per-task `cursors`, and `requests_cursor` independent.
- While waiting, poll `codex_events` with `"view": "compact"` to save context. Use `codex_get` (`view: "compact"` for supervision, or default for task state, `workspace_claims`, permission records, and `reconciliation`). Do not rely on `codex_get` for the full turn output. Read the finished result with `codex_evidence` using `"view": "result"`.
- Answer `parent_question` requests (`ask_parent`) yourself with `codex_respond`, passing `pending_request_id` and `response.text`. This provides parent guidance only and never approves permissions or commands. Only when `decision_summary.typed_response_allowed` is true, `decision_summary.expired` is false, and `decision_envelope.options` offers choices may you add `response.decision` alongside `response.text` with mandatory `version: 1`, matching `id`, matching `context_hash`, and an offered `option_id` (optional `rationale`). Do not include `decision` when absent or expired.
- Inspect pending proposals passively with `codex_requests` (`view: "details"` and `pending_request_id`). It never prompts or escalates even when `offset` is omitted. Only when a human decision is needed, call `codex_prompt_human` with `pending_request_id` (no caller-supplied answer or authorization). If the client cannot show a prompt, leave the request pending and ask the human to run `python3 server.py review PENDING_ID`. Never approve silently, invent consent, or treat caller text as human consent. You may deny a request with `codex_respond`. A request marked `person_review_required` can only be accepted by a person.
- Steering (`codex_send` `mode: "steer"`) and interrupting (`codex_interrupt`) need the current `expected_turn_id`. Never supply `expected_turn_id` on `mode: "follow_up"`, and never pass `model`, `effort`, or `output_schema` (even `{}`) on `steer`. After interrupting, wait for the `interrupted` status.
- Do not run two independent tasks in the same or overlapping folders. Use separate worktrees for parallel work. If a project is reported busy after its turn ended, inspect `workspace_claims` in `codex_get`.

## Finishing

- Report the actual status, changed files, commands with their exit codes, test results, failures, and remaining work. An `interrupted` or `failed` turn is not a success.
- Base the report on `codex_evidence` with explicit `"view": "result"`. Use `"view": "artifact"` for captured data bytes and `"view": "diff"` for the latest reported native turn diff (not an independent Git audit). Without `turn_id` or `result_id`, `view: "result"` reads the latest turn. A pinned `result_id` resumes the same revision across turns, and if `turn_id` is also given, both must match. If `evidence_completeness.complete` is false, state what is missing.
- Continue using `codex_get` for task state, `workspace_claims`, permission records, and `reconciliation`.
- Check `family_status` and subagent statuses before treating delegated work as done.

## Native features and profiles

- *Approve for me* sets `approval_mode: "approve_for_me"` on `codex_start` or `codex_settings`. It uses Codex's own reviewer while the sandbox stays on, without guaranteeing automatic reviewer safety. Respect its denials.
- For subagents, ask the parent with `codex_send` (`mode: "delegate"`, optional `contract`, and `expected_turn_id` only when steering an active turn), then confirm children with `codex_subagents` (follow `cursor=nextCursor` until `null`). If a child has `can_accept_direct_input: false`, instruct its parent with `codex_send` `mode: "delegate"`.
- Supported `full`-only controls include `codex_plans`, `codex_worktrees`, `codex_settings`, `codex_fork`, `codex_organize` (`rename`, `archive`, `restore`), `codex_delete`, `codex_compact`, `codex_revert`, `codex_queue`, `codex_review`, `codex_terminals`, `codex_goal`, `codex_list` (`source: "native"`), and `codex_import`. On `core`, ask for explicit authorization to restart with `--tool-profile full` before calling hidden tools.
- A queued message may run immediately. Check state before editing or re-adding it.
- Set or change persistent goals (`codex_goal`) only when the user explicitly asks.
- On `full` only, discover native CLI sessions passively with `codex_list` (`source: "native"`), which returns `sessions[].thread_id`. Import with `codex_import` only after the user confirms the session is stopped elsewhere. Neither `core` profile authorizes native discovery or import.
- For `codex_history` continuations, reuse returned `items_read`, `read`, `after`, `images[].read`, and `metadata.next` argument objects verbatim and pass `nextCursor` as `cursor` within the same `task_id`, `kind`, and `turn_id` until `null`. Restart without `cursor` after any scope, connection, or build change.
- Legacy `--tool-profile` options remain supported through `0.5.x` with `v0.4.0` tool names, `request_id` inputs, and numeric scan offsets (`codex_list` `offset`, `codex_subagents` `refresh` with `offset`, and global `codex_events` `tasks_offset`). `v0.4-full` retains `34` tools. `v0.4-core` retains `17` tools. Do not send legacy names or `request_id` to canonical `full` or `core` connections.

## Plans and safe handoff

- Use `codex_plans` (`full` only) for a few clearly ordered steps the user has agreed to.
- Preview first with keyless `action: "validate"`. Place optional `settings` directly on `action: "start"` nodes (such as `{"access": "read", "approval_mode": "ask"}`).
- Call `action: "submit"` with a fresh `operation_id` only after explicit authorization, because `submit` can start paid work immediately.
- Check `action: "inspect"` regularly and handle each step's questions and approvals like any task.
- When `inspect` attaches `handoff_from` to a live `ask_parent` question, treat it as guidance only. Look up each listed node's pinned `result_ref` (`codex_evidence` `view: "result"`, or legacy `codex_get` `view: "result"` on `v0.4-full`), verify same-project scope, and pass only authorized excerpts in `codex_respond` `response.text`. Never disclose cross-project data or assume a child has MCP access.
- Hold an `uncertain` step and inspect `codex_get`, `codex_history`, `reconciliation`, outstanding processes, and known claims before acting. Do not assume the step succeeded, never replay an uncertain mutation, and never automatically delete an uncertain step or run `codex_resume`, cancel, or interrupt. Require explicit user instruction before any disruptive intervention (including `codex_delete`).

## Recovery

- If a reply is lost or delivery is uncertain, inspect the original state (`codex_get`, `codex_events`, and `codex_history`) before acting. Reuse the same `operation_id` only with unchanged arguments when safe, and never start new work automatically on an uncertain receipt.
- A failed call returns `ok: false` and an `error` object (or JSON-RPC error `data` on older MCP versions). Act on `error.code`. If `error.uncertain` is true, inspect the task with `codex_get` before doing anything else. Repeat a call unchanged only if `error.retryable` is true.
- If a task is `needs_resume` or `uncertain`, hold and inspect `codex_get`, `codex_history`, `reconciliation.unknown`, `reconciliation.next_steps`, outstanding processes, and known claims before deciding on new work. Do not assume `codex_resume` resolves uncertainty, and require explicit user instruction before running `codex_resume`, cancel, interrupt, or delete. An acknowledged operation does not prove the work finished.
- If a refusal or `process_state` says commands from before a restart may still be running, tell the user and ask them to check the process list before any `codex_resume`. Never treat silence, a notification, or inspection alone as authorization. Permanent deletion of existing history with `codex_delete` requires explicit owner intent and `confirm_thread_id` matching the task's `thread_id`. Local retirement for missing or unreadable history requires both independent human confirmation and the server's two-pass absence checks.
- For parallel work on one repository, use `codex_worktrees` (when enabled with `worktrees = true`) to give each task its own checkout and return the result with `handoff`. Codex cannot run Git inside a worktree. Never remove a worktree the user has not reviewed.
- Respect `budget_exceeded` and `budget_stop`. Change a family budget only when the user asks.
- If `codex_get` shows `evidence_complete: false`, the listed files and commands may be incomplete. Read `codex_history` before reporting results.
