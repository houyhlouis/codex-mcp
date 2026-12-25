# Using the Codex subagent

Use the `codex` MCP server for coding tasks that benefit from a persistent Codex conversation.

## Starting work

- Pick or create the project folder with `codex_projects`, then call `codex_start` with its `project_id` (or an absolute `workdir`).
- Give Codex a concrete goal, the expected result, relevant constraints and how to test it. Never include passwords, tokens or keys.
- Use only visible model/effort/tier combinations listed by `codex_options` (`kind: "models"`, visibility does not prove account entitlement). Discover enabled skill names with `codex_options` (`kind: "skills"` with `task_id`, `project_id` or an existing absolute `workdir`, never paths) before starting work.
- Use a new, unique `operation_id` for each keyed state-changing call (`codex_projects` selection and creation take no key). Reuse one only with unchanged arguments after a lost reply when safe. On uncertain delivery, inspect the original before acting, and keep expired keys reserved. In `codex_requests` (`view: "details"`), `codex_prompt_human` and `codex_respond`, pass the pending request ID as `pending_request_id`. Current `full` and `core` profiles reject `request_id` as an input field.
- Save the returned `task_id`, and use it again for related follow-ups.

## While Codex works

- Poll `codex_events` with the last processed `cursor` and `wait_seconds` up to 25. Fetch again immediately while `has_more` is true. Handle every pending request in each page.
- To watch several tasks, call `codex_events` once with `"view": "outcome"` and `task_ids`, and pass the returned `cursors` back in the next call.
- While you only wait, poll with `"view": "compact"` to save context. Read the full result once with `codex_get` when the turn has finished.
- Answer `parent_question` requests (`ask_parent`) yourself with `codex_respond` and `{"text": "..."}`. If the request has a `decision_summary` with options, add `"decision"` with its `id`, `context_hash` and your `option_id`.
- Inspect pending proposals passively with `codex_requests` (`view: "details"`, `pending_request_id`), without prompting or escalating even when `offset` is omitted. Only when a human decision is needed, call `codex_prompt_human` with `pending_request_id` (no caller-supplied answer or authorization). If the client cannot show a prompt, leave the request pending and ask the human to run `python3 server.py review PENDING_ID`. Never invent consent or treat caller text as human consent. You may deny a request yourself with `codex_respond`. A request marked `person_review_required` can only be accepted by the human.
- Steering and interrupting need the current `turn_id`. After interrupting, wait for the `interrupted` status.
- Do not run two independent tasks in the same or overlapping folders. Use separate worktrees for parallel work. If a project is reported busy after its turn ended, `codex_get` shows the reason in `workspace_claims`.

## Finishing

- Report the actual status, changed files, commands with their exit codes, test results, failures and remaining work. An `interrupted` or `failed` turn is not a success.
- Base the report on `codex_evidence` with explicit `"view": "result"` (use `"view": "artifact"` for captured data bytes and `"view": "diff"` for the latest reported diff). Continue using `codex_get` for state, workspace claims, permission records and recovery. Without `turn_id` or `result_id`, `view: "result"` reads the latest turn. A pinned `result_id` resumes the same revision across turns, and if `turn_id` is also given, both must match. If `evidence_completeness.complete` is false, say what is missing.
- Check `family_status` and subagent statuses before treating delegated work as done.

## Native features

- *Approve for me*: `approval_mode: "approve_for_me"` on `codex_start` or `codex_settings`. It uses Codex's own reviewer; respect its denials.
- Subagents: ask the parent with `codex_send` (`mode: "delegate"`, optional `contract`, and `expected_turn_id` only when steering an active turn), then confirm children with `codex_subagents`. If a child has `can_accept_direct_input: false`, instruct its parent with `codex_send` `mode: "delegate"`.
- Plan mode, model changes, forks, code review, compaction and queues are available as tools. A queued message may run immediately; check the state before editing or re-adding it.
- Set or change persistent goals (`codex_goal`) only when the user explicitly asks. On the `full` profile only, discover native CLI sessions passively with `codex_list` (`source: "native"`) and import with `codex_import` only after the user confirms the session is stopped elsewhere (neither `core` profile authorizes native discovery or import).

## Recovery

- If a reply is lost, inspect the original state first when delivery is uncertain, and reuse the same `operation_id` only with unchanged arguments when safe.
- A failed call returns `ok: false` and an `error`. Act on `error.code`. If `error.uncertain` is true, the action may already have happened: inspect the task with `codex_get` before doing anything else. Repeat a call unchanged only if `error.retryable` is true.
- If a task is `needs_resume` or `uncertain`, call `codex_resume`, inspect `codex_history`, and only then decide on new work. The result of `codex_resume` has a `reconciliation` report: read its `unknown` and `next_steps`. An acknowledged operation is not proof that the work was done.
- If a refusal or `process_state` says that commands from before a restart may still be running, tell the user and ask them to check the process list. Call `codex_resume` for that task only after they have answered. If a task's conversation no longer exists in Codex, tell the user before you remove the task with `codex_delete`.
- For parallel work on one repository, use `codex_worktrees` (when enabled) to give each task its own worktree, and return the result with `handoff`. Codex cannot run Git inside a worktree; do not ask it to commit there. Never remove a worktree the user has not reviewed.
- Respect `budget_exceeded` and `budget_stop`. Change a family budget only when the user asks.
- Use `codex_plans` only for a few clearly ordered steps the user has agreed to. Check `inspect` regularly; answer the steps' questions and approvals as for any task, and resolve an `uncertain` step with `codex_resume` before anything else. If it stays `uncertain`, read the task's history, stop the task, then cancel the plan and delete that task with `codex_delete`; never assume the step succeeded.
- If `codex_get` shows `evidence_complete: false`, the listed files and commands may be incomplete. Read `codex_history` before reporting results.
