# Usage guide

English | [简体中文](usage.zh-CN.md) · [Back to README](../README.md)

This guide explains how a main agent (for example Claude Code) works with Codex through this server. You normally just talk to your main agent in plain language, and it calls the tools for you. The JSON snippets show what happens underneath. Replace the `TASK`, `TURN` and `PENDING_ID` placeholders with real IDs.

- [The basic loop](#the-basic-loop)
- [Questions and approvals](#questions-and-approvals)
- [Follow-ups, steering and interrupting](#follow-ups-steering-and-interrupting)
- [Native subagents](#native-subagents)
- [Settings: model, plan mode, reviewer, access](#settings-model-plan-mode-reviewer-access)
- [Context files, images and skills](#context-files-images-and-skills)
- [Review, fork, queue and other controls](#review-fork-queue-and-other-controls)
- [After a restart or disconnect](#after-a-restart-or-disconnect)
- [A complete walk-through](#a-complete-walk-through)
- [Tips for good results](#tips-for-good-results)

## The basic loop

1. **Choose a project.** The main agent picks an absolute directory. `codex_projects` can create it and returns a `project_id`:

   ```json
   {"action": "create", "path": "/Users/me/projects/demo"}
   ```

   Selecting or creating the same path again returns the same `project_id`, so `codex_projects` takes no `operation_id`. An existing directory can also be passed directly as `workdir`. The home directory itself, filesystem roots and the server's private folders are refused.

2. **Start a task.** `codex_start` returns a task record immediately, while Codex works in the background.

   ```json
   {"project_id": "PROJECT_ID", "prompt": "Fix the failing parser tests and run them.", "operation_id": "fix-parser-1"}
   ```

   For an ordinary successful `codex_start`, read `id` from that task record and pass it as `task_id` on later calls. `server.py call` prints the plain JSON object with top-level `id`. MCP `2025-06-18` and newer return `result.structuredContent.id`, while earlier text-only revisions require parsing `result.content[0].text` as JSON and reading `id`. Do not use raw `result.id` or JSON-RPC `id`. With MCP `2026-07-28` Tasks augmentation, `taskId` is an opaque handle for `tasks/get` and is distinct from `task_id`.

   On MCP `2026-07-28`, the default `--task-mode auto` may return a Tasks handle on eligible turn-starting calls, and some clients automatically wait for terminal output, holding the caller. For interactive delegation where the waiting agent must answer `ask_parent` itself, start the server with `python3 server.py serve --task-mode acknowledgment`. That option affects new admissions only, returns the ordinary bridge record with `id`, and leaves existing Tasks handles working.

   `operation_id` is a unique key that you choose for this action. If the reply is lost, repeat the call with the same key and the same arguments when safe to get the saved result without starting a second task. A key is tied to its arguments, so using it again with different arguments is an error. If the first attempt failed, or its outcome is unknown, inspect the original before acting instead of trying again. [Which calls need an `operation_id`](#which-calls-need-an-operation_id) lists the tools that take a key and the legacy `request_id` migration rule.

3. **Follow progress.** Call `codex_events` with the last cursor (start at `0`). `wait_seconds` (up to 25) makes the call wait for new events:

   ```json
   {"task_id": "TASK", "after": 0, "wait_seconds": 25}
   ```

   Process the page, save the returned `cursor`, and call again. If `has_more` is true, fetch the next page right away. Every page also lists `pending_requests`. When a supported canonical bridge page includes optional `next_reads` (entries with `tool`, `arguments`, and `unit` in `cursor`, `records`, `sequence`, `characters`, `bytes`, or `outcome`), remember that a returned entry does not itself authorize a call or make every continuation passive. For example, `codex_subagents` with `refresh: true` may adopt or resume children, `codex_worktrees` with `action: "inspect"` may reconcile local state, and `codex_evidence` with `view: "result"` can trigger budget accounting, while passive proposal reading still grants nothing. Keep the original scope, effect, and authorization, never continue an effect the caller did not authorize, and run only exact returned arguments after checking them without changing opaque tokens, offsets, pinned `turn_id` or `result_id`, page scope, or defaults. Keep each continuation independent, and stop without guessing or writing blindly when `continuation_warning` appears.

   ```json
   {"next_reads": [{"tool": "codex_events", "arguments": {"task_id": "TASK", "include_descendants": true, "limit": 100, "requests_limit": 50, "after": 12, "view": "default"}, "unit": "sequence"}]}
   ```

   For `codex_events` with `view: "outcome"`, omit `after`, `event_seq`, and `event_offset` entirely even when zero and reuse per-task tokens in `cursors`, while journal fragments retain `event_seq` and `event_offset`.

   To save context while waiting, add `"view": "compact"`. The [compact view](tools.md#compact-view) omits event bodies but keeps the status and a page of pending requests. [Page through requests](tools.md#progress-and-history) independently of events. While `pending_requests_has_more` is true, pass `pending_requests_next_cursor` as `requests_cursor` on the next call. Verified running native MCP tool calls may also surface an optional, broker-sanitized `progress_message` on `codex_get`, `codex_events`, and working MCP `tasks/get` `statusMessage` (and legacy `codex_events` `progressToken` polls), kept separate from outcomes, wait states, and live approvals.

4. **Answer requests.** See [Questions and approvals](#questions-and-approvals).

5. **Read the result.** When the status is `completed` (or `failed` / `interrupted`), `codex_get` returns the summary, changed files, commands with exit codes, plan and token usage.

   For a report, call `codex_evidence` with explicit `"view": "result"`. It returns one record for the turn keeping what Codex *said* apart from the commands and file changes it *reported*, and lists missing evidence. Use `"view": "artifact"` for captured data bytes (paged in bytes, max `262,144`) and `"view": "diff"` for the latest reported native turn diff (with `diff_turn_id`, not an independent Git audit). Without `turn_id` or `result_id`, `view: "result"` reads the latest turn. A pinned `result_id` resumes the same revision even after another turn, and if `turn_id` is also supplied, both must match. Record paging uses up to `200` records per page. Continue using `codex_get` for task state, workspace claims, permission records and recovery. See [turn results](tools.md#turn-results-and-artifacts).

Each task is one persistent Codex conversation. Use the same `task_id` for related follow-up work.

**When a call fails,** handle both `isError: true` tool results and JSON-RPC errors. Look for `"ok": false` and an `error` with a stable `code` in the tool result or in JSON-RPC error `data` when present. `retryable` is independent of `code` and `uncertain`. Definite pre-dispatch rejection and explicit native refusal with no partial effects set `uncertain: false` (an identical retry retains the known failure without running more work). After uncertain or partial effects (`uncertain: true`), inspect and reconcile task state before deciding whether a new `operation_id` is needed. See [results and errors](tools.md#results-and-errors).

## Questions and approvals

Pending requests appear in `codex_events`, `codex_get` and `codex_requests`. Each has a `kind`:

| Kind | What Codex wants | Who may answer |
|---|---|---|
| `parent_question` | Context or a decision from the main agent (`ask_parent`) | The main agent |
| `command_approval` | Permission to run a command outside its sandbox | A human; the main agent may only deny |
| `file_approval` | Permission to apply a patch | A human; the main agent may only deny |
| `permissions` | Extra permissions, such as network access, for this turn | A human; the main agent may only grant nothing |
| `user_input` | Answers to questions meant for the user | A human |
| `elicitation` | A form from an external MCP tool | A human; the main agent may decline |

To inspect a pending request passively, call `codex_requests` with `view: "details"` and `pending_request_id`. To ask a human in a trusted client, call `codex_prompt_human` with `pending_request_id`. To answer, deny or relay an authorized decision under existing live checks, call `codex_respond` with `pending_request_id`. Canonical verified pending summaries expose passive `detail_tool` and `detail_arguments` alongside `response_tool` (`codex_respond`) and a kind-matched `response_template` with deliberately invalid blank placeholders that never grant acceptance or authority (and `detail_arguments` is omitted on the final `details` page). None of these three accepts `operation_id`, which is reserved for keyed state-changing tools. Current `full` and `core` profiles accept only `pending_request_id` and refuse `request_id` with `invalid_arguments` (legacy `request_id` input and `v0.4-*` profiles were for `v0.5.x` only and are retired at `0.6.0`). See [the two meanings of `request_id`](tools.md#two-kinds-of-request_id) and the [migration crosswalk](tools.md#migrating-pinned-040-allowlists).

**Answering a parent question** (`codex_respond`):

```json
{"pending_request_id": "PENDING_ID", "response": {"text": "Use the existing parser interface and run its unit tests."}}
```

When `codex_plans` `action: "inspect"` exposes `handoff_from` on a live `ask_parent` question, look up each listed node ID in `nodes`, follow its pinned `result_ref` (`codex_evidence` `view: "result"`), and send only approved same-project excerpts with `codex_respond`. `handoff_from` never grants authority or supplies an answer, is never stored in `submit` or `cancel` receipts, and is withheld after stale scopes, account switches, restarts, `handoff: false`, pending approvals, or incomplete evidence. Never answer with missing context, assume child MCP access, or disclose cross-project data. See [Plans](tools.md#plans).

**Getting a human decision.** Default to passive inspection with `codex_requests` (`view: "details"` and `pending_request_id`), which never prompts or escalates even when `offset` is omitted and the client supports forms. Only when a human decision is needed, call `codex_prompt_human` with `pending_request_id` (no caller-supplied answer or authorization). Never represent caller text as human consent. If the client supports MCP form prompts, you see the request and choose. Nothing is approved if you dismiss the prompt or it times out, and the agent can still deny the request with `codex_respond`. If the client has no prompt support, the request stays pending and you can answer it in a terminal with the command below.

```bash
python3 server.py review PENDING_ID
```

**Denying** is always allowed without a human:

```json
{"pending_request_id": "PENDING_ID", "response": {"decision": "decline"}}
```

Some commands offer only `accept` and `cancel`. Then use `cancel` to deny. For a `permissions` request, `{"permissions": {}, "scope": "turn"}` grants nothing.

**Reviewer choice and Approve for me.** `approval_mode` set to `"inherit"` leaves reviewer choice to native Codex, including automatic review where eligible. Do not treat `inherit` as a guaranteed human reviewer. For human-supervised inspection, explicitly pass `"access": "read"` and `"approval_mode": "ask"`. Start the task with `"approval_mode": "approve_for_me"`, or switch with `codex_settings`, to select Codex's own automatic reviewer explicitly. It can approve or deny while the sandbox and project boundary stay in place. This is separate from the `approval_relay` setting, which you do not need to enable.

Silence never means approval. Requests expire when the turn ends, when the Codex connection restarts, when the thread reports `thread/closed` or `notLoaded`, or when missing or conflicting settings invalidate live trust. Expired approvals cannot be re-sent. Re-verify the session (`codex_resume` is the explicit recovery path) and let Codex ask again.

**File approvals are tied to the patch you saw.** Each pending file approval carries a `proposal_hash`. The prompt and the terminal review send it back automatically. If Codex changes the patch while you are deciding, your answer is rejected and the request stays open, so that you can review the new patch. A main agent that is allowed to approve (`approval_relay`) must pass the same `proposal_hash` to `codex_respond`.

**File changes with hidden values need you.** If a patch contains something that looks like a credential, the server hides it in the copy shown for review and marks the request with a warning. Only a person can accept such a patch, in the client's prompt or the terminal. The main agent cannot, even with `approval_relay` enabled, because nobody can review what is hidden except you.

**Unsupported or sensitive forms.** Ordinary `user_input` and `elicitation` forms with credential or payment cues, unsupported schemas, or URL-mode acceptance are refused. The bridge can keep a sanitized pending placeholder with a warning, and safe `decline`/`cancel` stays available for `elicitation` (and denial for approvals and permissions). Never submit credentials or payment details through the bridge. See [tools](tools.md#response-formats-for-codex_respond).

**Every decision leaves a receipt** that records who decided and for which patch. See [tools](tools.md#what-a-request-would-allow-and-who-decided).

**Large requests are shortened in lists.** A big patch appears as a summary with a preview. Call `codex_requests` with `view: "details"` and `pending_request_id` to read the full content in pages without prompting (`offset` defaults to `0` even when omitted and forms are supported, preserving `detail_total_chars`, `detail_sha256`, `offset` and `limit` in documented units). See [Large requests](tools.md#large-requests).

## Follow-ups, steering and interrupting

- **Follow-up** after a turn has finished, optionally with a different model:

  ```json
  {"task_id": "TASK", "prompt": "Now add a --json flag and update the tests.", "operation_id": "follow-1"}
  ```

- **Steer** a running turn. Use the current `turn_id` from `codex_get`:

  ```json
  {"task_id": "TASK", "prompt": "Skip the docs for now; focus on the failing test.", "mode": "steer", "expected_turn_id": "TURN", "operation_id": "steer-1"}
  ```

- **Delegate** through the parent conversation with `mode: "delegate"` (optional `contract`, and `expected_turn_id` only when steering an active parent turn). It rejects `model`, `effort`, `output_schema`, `images`, `context_files` and `skills`. See [Native subagents](#native-subagents).

- **Interrupt** with `codex_interrupt` (`task_id`, `expected_turn_id`, `operation_id`). The task becomes `interrupting`, then `interrupted` once Codex confirms. For a broad "stop everything" request, confirm which active turn, background terminals, future queued work, plan, and goal (`codex_terminals`, `codex_queue`, `codex_plans`, and `codex_goal`, all `full` only) are in scope, because interrupting one active turn does not cancel them all or revert files and never authorizes blanket termination.

Only one independent task may be active in a directory (or a directory nested inside it) at a time. For parallel work, use separate directories, for example separate Git worktrees.

## Native subagents

Ask the parent task to delegate using `codex_send` with `mode: "delegate"`. Codex decides whether to spawn its own subagents, so child creation is not guaranteed:

```json
{"task_id": "TASK", "mode": "delegate", "prompt": "Use one subagent to inspect the parser and another to inspect its tests. Report findings before editing.", "operation_id": "delegate-1"}
```

Supply `expected_turn_id` if and only if steering an active parent turn. Unlike `follow_up` (idle only) and `steer` (active only), `mode: "delegate"` starts a turn when idle or steers when active, accepts an optional `contract`, and refuses `model`, `effort`, `output_schema`, `images`, `context_files` and `skills`.

For work with a clear hand-over, add a typed `contract` (up to 32 KiB, optional `ttl_seconds` from 60 seconds to 7 days):

```json
{"task_id": "TASK", "mode": "delegate", "prompt": "Review the parser changes.", "operation_id": "delegate-review-1", "contract": {"version": 1, "id": "parser-review", "goal": "Find defects in the parser changes", "deliverables": ["A list of defects with file and line"], "verification": ["Each defect has a failing test or a reproduction"], "ttl_seconds": 3600}}
```

- `codex_subagents` confirms existing verified children, each with its own `task_id`. Pass `nextCursor` back as `cursor` unchanged (or follow `next_steps` unchanged) until `nextCursor` is `null` (`next_steps` is `[]`), even if an intermediate page is empty, keeping `task_id`, `refresh`, and `archived` stable across pages. Canonical `codex_subagents` neither accepts nor returns numeric scan offsets. With `refresh: true` (default), pages during native sync can be empty (`discovery_complete: false`) while children are verified and joined or resumed, then transition to cached summaries (`discovery_complete: true`). With `refresh: false`, cached summaries are read directly. Inspect a child via `codex_get`.
- Polling the parent's events includes the children's events and requests (`include_descendants` defaults to true).
- Only `codex_events` accepts `include_descendants` (`false` with `task_id` scopes default, compact or outcome events and pending requests to that task). Standalone `codex_requests` has no `include_descendants` parameter and keeps family scope. Exact outcomes may still report changes to family claims or usage, and an incompatible `requests_cursor` requires restarting without it.
- `family_status` stays `active` while any child is still working. A finished parent turn does not mean every child is done.
- If a child has `can_accept_direct_input: false`, send instructions through the parent using `codex_send` with `mode: "delegate"`.
- A delegation `contract` states the goal, deliverables, verification steps and optional deadline as guidance only and grants no authority. Codex can in turn attach options to a question, and the main agent answers by choosing one. See [structured questions and delegation contracts](tools.md#structured-questions-and-delegation-contracts).
- If cancelling a child's approval leaves the parent waiting, interrupt the parent's turn, wait for `interrupted`, then send a follow-up that explains what to do instead.
- On MCP 2026-07-28 Tasks, the parent polls `tasks/get` while each child keeps ownership and authority. Completed polls return bounded terminal output at `result.structuredContent.summary`, and retries of the initiating call return their own original acknowledgement. After a partial `tasks/update` failure, call `tasks/get` and inspect `codex_requests` and `codex_events` before acting. See [MCP 2026-07-28 and Tasks](tools.md#mcp-2026-07-28-and-tasks).

## Settings: model, plan mode, reviewer, access

`codex_options` with `kind: "models"` lists the visible models, with their reasoning efforts, service tiers and defaults (visibility does not prove account entitlement). Use only combinations it lists. `codex_settings` reads or changes a task's settings:

```json
{"task_id": "TASK", "scope": "next", "collaboration_mode": "plan", "operation_id": "plan-1"}
```

| Scope | Effect |
|---|---|
| `get` | Read the current settings (no `operation_id` needed) |
| `next` | Applies to future turns: `model`, `effort`, `approval_mode`, `collaboration_mode`, `service_tier`, `access` |
| `current` | Applies to the running turn only (needs `expected_turn_id`): `model`, `effort`, `approval_mode`, `service_tier` |

Plan mode (`collaboration_mode: "plan"`) makes Codex propose a plan without implementing it. Switch back to `default` to implement. `access` is `read` or `write` within the same project. `codex_settings` cannot select `inherit` (only `codex_start` and `codex_import` accept it). `service_tier: "default"` clears a previously chosen tier.

On `running`, `waiting`, or `interrupting` tasks, `permission_view.effective.verified` reflects session trust while `effective.turn_verified` confirms current-turn model, effort, service tier, and reviewer proof. If `effective.turn_verified` is `false`, `effective.thread_defaults` lists fields known only as thread defaults, even on a verified thread. A lost settings acknowledgement, changed account, or rejoined turn without fresh proof can block steering or current updates with `scope_unverified`. Never infer reviewer authority or active tier from thread defaults, and never blindly retry an uncertain write. After reverifying the owner and task, inspect with `codex_get` and, only when expressly authorized on the `full` profile (`codex_settings` is `full`-only, and `scope: "current"` rejects `interrupting` turns with `stale_turn`), apply a corrective update with live `expected_turn_id`, a fresh `operation_id`, and explicit `model`, `service_tier` (`"default"` clears it), and `approval_mode` (explicit `approval_mode` alone suffices when only reviewer proof is missing). There is no silent fallback. On `core`, wait for completion or seek authorized interruption, and reconnect to `full` only if permitted. See [permission view fields](tools.md#what-a-request-would-allow-and-who-decided).

```json
{"task_id": "TASK", "scope": "current", "expected_turn_id": "TURN", "model": "MODEL", "service_tier": "default", "approval_mode": "ask", "operation_id": "settings-current-1"}
```

## Context files, images and skills

`codex_start`, `codex_send` (`follow_up` and `steer`, not `delegate`) and `codex_queue` accept extra input. Paths are relative to the project:

```json
{"task_id": "TASK", "prompt": "Use the spec and screenshot to propose a fix.", "context_files": ["docs/spec.md"], "images": ["screenshots/bug.png"], "operation_id": "context-1"}
```

- `context_files`: up to 20 UTF-8 text files, at most 256 KiB (262,144 bytes) each and 512 KiB (524,288 bytes) in total, measured in bytes on disk (including any leading UTF-8 byte-order mark). A file that is not valid UTF-8 is refused before anything happens with `invalid_arguments` (`Context file "notes/bad.txt" is not valid UTF-8 text`, with the path you gave); nothing is sent to Codex, no task is created and no workspace is reserved. Fix the file and send the call again with a new `operation_id`.
- `images`: up to 10 PNG, JPEG, WebP or GIF files, 20 MiB each. They are copied to private storage before Codex reads them.
- `skills`: up to 10 exact enabled names from `codex_options` (`kind: "skills"` with `task_id`, `project_id` or an existing absolute `workdir`, never paths, usable before starting a task or registering a directory, and rechecked at use).
- `output_schema` (start/send only): a JSON Schema for Codex's final answer.

Symbolic links are not followed.

## Review, fork, queue and other controls

| Goal | Tool and key arguments |
|---|---|
| Code review | `codex_review` with `target`: `uncommittedChanges`, `baseBranch` (+ `branch`), `commit` (+ `commit`) or `custom` (+ `instructions`) |
| Branch a conversation | `codex_fork` (optional `name`, `last_turn_id`). History only; no Git worktree is created |
| Queue follow-ups | `codex_queue` with `action`: `list`, `add`, `update`, `delete`, `reorder`, `start`. An idle task may run an added entry immediately |
| See the diff | `codex_evidence` with `view: "diff"` (the diff Codex reported for the latest turn, with `diff_turn_id`, not an independent Git audit) |
| Shrink history | `codex_compact` (uses model quota) |
| Rename / archive / restore | `codex_organize` (`full` only) with required `action` (`rename` with `name` 1–200 chars, `archive`, or `restore`), `task_id` and fresh `operation_id`. Keeps identities and transcripts, never deletes history, and is distinct from `codex_fork` |
| Undo conversation turns | `codex_revert` with `before_turn_id` and `confirm_history_only: true`. **Files are not reverted** |
| Delete permanently | `codex_delete` with `confirm_thread_id` set to the task's `thread_id` |
| Background processes | `codex_terminals` (`list`, `terminate`, `clean`) |
| Persistent goal | `codex_goal`. Change it only when the user explicitly asks (`user_requested: true`) |
| Discover native sessions | `codex_list` (`source: "native"`, `full` only, passive, no `view`) with exactly one `workdir` or `project_id`, optional boolean `archived` (`false`), `limit` (`1–200`, default `50`) and `cursor`. Returns `source: "native"`, `sessions` (`id` and `thread_id` match the same native root id) and `next_cursor`. Pass `next_cursor` back as `cursor` unchanged for the same query until `null`, even if an intermediate page is empty, and follow restart guidance if project, connection or scope changes. Default `source: "bridge"` lists registered tasks (`tasks[].id` is a bridge `task_id`, `next_cursor`, `view` `default` or `compact`). Native discovery never registers an owner or project, imports, sends prompts, resumes or starts work |
| Import a native session | `codex_import` (`full` only) with exact project selector (`workdir` or `project_id`), stopped native root `thread_id`, `confirm_stopped: true`, fresh `operation_id`, and optional `access`, `approval_mode` and `archived`. Preserves exact-directory ownership checks and old-key replay |
| Account limits | `codex_status` with `view: "limits"` (optional account-level allowance, independent of `view: "health"` and pending request paging, task and family usage stay on `codex_get`, no billing changes) |

See the [tool reference](tools.md) for all arguments.

For `codex_queue` `action: "start"` without `queued_id`, the bridge checks and pins the native head and matches the same budget reservation even after reorder. If the head cannot be verified, refresh `list` and select an explicit `queued_id` after confirming intent. A crash before the goal writer is armed releases the orphaned goal slot. Never assume it is safe to replay a goal or queue action after a lost reply, and check state and receipts first.

For a passive-safe import with `codex_import` (`full` profile only), first confirm that the conversation is stopped in all other Codex clients, then pass explicit `access: "read"` and `approval_mode: "ask"` (omitting them defaults to `write` and `inherit` for new imports, or preserves current preferences for an existing matching inactive import, and explicit assertions must match):

```json
{"project_id":"PROJECT_ID","thread_id":"THREAD_ID","confirm_stopped":true,"access":"read","approval_mode":"ask","operation_id":"OPERATION_ID"}
```

`access` and `approval_mode` do not apply to `codex_list` `source: "native"`, and saved operation keys distinguish omission from explicit values. The `core` profile does not authorize discovery or import of native sessions.

### Which calls need an `operation_id`

Keyed state-changing calls take an `operation_id`: a unique key that you choose so a repeated call is recognized instead of running twice. `codex_projects` selection and creation are deterministic and keyless.

| Tool | Needs an `operation_id` |
|---|---|
| `codex_start`, `codex_send` (all modes including `delegate`), `codex_resume`, `codex_interrupt`, `codex_fork`, `codex_organize`, `codex_delete`, `codex_compact`, `codex_revert`, `codex_review`, `codex_import` | Always |
| `codex_settings` | When `scope` is `next` or `current` |
| `codex_plans` (`full` only) | For `submit` and `cancel` (`validate` is keyless) |
| `codex_worktrees` (`full` only) | For `create` and `cleanup` |
| `codex_queue`, `codex_terminals` | For every `action` except `list` |
| `codex_goal` | For `set` and `clear` |
| `codex_requests` (`view: "details"`), `codex_prompt_human`, `codex_respond` | Use `pending_request_id` (the `id` of the pending request, never an operation key) |
| `codex_projects`, `codex_list` (`source: "bridge"` or `"native"`) and the tools that only read | Never |

Current `full` and `core` profiles accept only `operation_id` (keyed state changes) or `pending_request_id` (`codex_requests` `view: "details"`, `codex_prompt_human` and `codex_respond`) and refuse `request_id` with `invalid_arguments`. Legacy `v0.4-full` and `v0.4-core` launch options and tool spellings were for `v0.5.x` only and are retired at `0.6.0` (see the [migration crosswalk](tools.md#migrating-pinned-040-allowlists)). The `core` profile does not authorize native session discovery, import or conversation organization, which require explicit handoff to `full`. After uncertain delivery, inspect the original operation or request before acting instead of replaying blindly. Reuse an `operation_id` only with unchanged arguments when safe. Expired keys remain reserved.

## After a restart or disconnect

- **The MCP client disconnected or restarted.** Nothing is lost: the broker keeps running. Continue polling `codex_events` from your saved cursor.
- **The broker or Codex restarted, a thread reported `thread/closed` or `notLoaded`, or settings were missing or conflicting.** Affected live approvals expire and cannot be re-sent. The bridge requires re-verification before further writes (reopening can happen automatically, and `codex_resume` is the explicit recovery path). Inspect `codex_history`, let Codex re-issue any needed approval, then send a follow-up if more work is needed. Nothing is replayed automatically.
- **Check surviving host processes before resuming.** After an interrupted or restarted session, both profiles can consult `process_state` in `codex_get` and `view: "reconciliation"` if available. On Linux, the OS scan covers Codex sandbox processes only and carries a timestamp, so an unavailable, stale, or even zero count cannot prove everything stopped. `codex_terminals` (`full` only) covers native background terminals only. When uncertain, check the OS directly or request operator verification, keep workspace claims in place, and never terminate processes automatically. Then run `codex_resume`, inspect `codex_history`, and decide without automatic retry. See [Leftover processes on Linux](tools.md#leftover-processes-on-linux) and [After a restart or an update](tools.md#after-a-restart-or-an-update).
- **An observed account update or login completed.** Live authority, pending forms, and affected discovery, subagent, and history cursors are invalidated while claims stay held through uncertainty (except `success: false` logins and reviewed same-owner `workspaceRoutingReady` on supporting builds). Observed account changes during waits or scheduled plan work also trigger scope rechecks, so you may need to verify blocked or revoked tasks with explicit `codex_resume` and a fresh `operation_id` (which rechecks scoped root membership when supported). Restart native listing without `cursor`, and use `codex_subagents` `refresh: false` if you only need cached descendants. Unobserved switches are not detected, and `currentAccountOnly` does not guarantee identity or isolate all shared local history.
- **A status is `uncertain`.** The acknowledgement for an action was lost. Check `codex_get` and `codex_history` before trying again. Do not repeat the work blindly.
- **What exactly happened?** The result of `codex_resume` contains a [reconciliation report](tools.md#the-reconciliation-report): what was requested, what Codex acknowledged, what was restored from its history, and what is still unknown, with the safe next steps.
- **Exact-turn recovery for missed bound turns.** `codex_resume` and `codex_get` (`view: "reconciliation"`) include `reconciliation.execution_recovery` with `checked` and `unresolved` counts, per-turn outcomes, `source`, and `next_steps`. If turn A was missed after turn B started or completed, never infer A from B. A nonterminal `tasks/get` for unresolved A exposes `_meta["codex-local-mcp/recovery"]` and `statusMessage`. Inspect `codex_history` (`kind: "turns"` following `nextCursor`) and then that turn's `items_read`, and run another `codex_resume` with a fresh `operation_id` to advance bounded recovery without automatic resubmission. Without verified final text, the recovered terminal Tasks result carries an empty `summary`, `summary_status: "unavailable"`, `evidence_complete: false`, the `summary_may_be_stale` gap, and a scoped `codex_history` items next step. Immutable results stay pinned across restarts.
- **A project is still busy after its turn finished.** When a turn ends, the server asks Codex whether anything can still run in the project, and frees the project as soon as nothing can. If it stays busy, something really is pending: a queued instruction, an active goal, background terminals, or an action whose outcome is unknown. The refusal message and `workspace_claims` in `codex_get` name it. On Linux the server also looks for commands that Codex has lost track of, and names their process IDs. If work was running when the broker was stopped, the project stays reserved until you call `codex_resume` for that task, because commands from before the restart may still be running. Pause or clear the goal, empty the queue or stop the terminals; `codex_resume` checks again at once. See [Why a project stays busy](tools.md#why-a-project-stays-busy).
- **Some progress text is missing.** Under a flood of output the server skips streamed text and marks the place with a `bridge/event_gap` event. Final results and approvals are never skipped. `codex_history` reads saved Codex history, subject to `16 KiB` listing previews, redaction, omissions, and build capabilities, so complete output is not guaranteed.
- **Results may be incomplete after a restart.** `codex_get` then shows `evidence_complete: false`, with the reason in `evidence_gaps`. Page through `codex_history` to see what Codex saved.

## A complete walk-through

This example follows one task from start to hand-over, including a question, an approval and a restart in the middle. The JSON blocks are the arguments of the tool calls that the main agent makes.

**1. Start.** The user asks for a change in an existing project and wants to decide approvals personally:

```json
{"workdir": "/Users/me/projects/shop", "prompt": "Add input validation to the checkout form and run the tests.", "approval_mode": "ask", "operation_id": "checkout-start-1"}
```

`codex_start` returns at once with status `running` and a task record containing `id` (passed as `task_id` on later calls). On MCP `2025-06-18` and newer read `result.structuredContent.id`, on earlier text-only revisions parse `result.content[0].text` as JSON and read `id`, and on `server.py call` read top-level `id`. Do not use raw `result.id`, JSON-RPC `id`, or Tasks `taskId`. Because default `--task-mode auto` may return a Tasks handle and some clients automatically wait for terminal output before returning control, use `python3 server.py serve --task-mode acknowledgment` when the caller must receive `id` immediately to answer `ask_parent` in step 3. That setting changes new admissions only, and existing Tasks handles still work.

**2. Wait.** The main agent polls with the compact view, which costs little context:

```json
{"task_id": "TASK", "after": 0, "wait_seconds": 25, "view": "compact"}
```

It saves the returned `cursor` and passes it as `after` in the next call.

With several tasks running at once, one call can watch them all; see [watching several tasks](tools.md#watching-several-tasks). Canonical `codex_list`, `codex_subagents` and global `codex_events` `view: "outcome"` no longer accept or return numeric scan offsets (`next_cursor` to `cursor`, `nextCursor` to `cursor`, and `tasks_next_cursor` to `tasks_cursor`). Keep per-task `cursors`, `requests_cursor` and `after` independent. Non-scan offsets (such as journal fragment `event_offset`, `codex_get` `subagents_offset`/`claims_offset`/`permissions` `offset`, `codex_projects` `offset`, `codex_evidence` record/byte `offset`, `codex_requests` `view: "details"` `offset`, `codex_worktrees` `inspect` `offset`, and `codex_plans` `list` `offset`) remain available. For large repeated sweeps, enumerate `codex_list` with `view: "compact"` and `limit` at most `50`, skip empty `codex_list` pages (never send `task_ids: []`), then poll explicit `task_ids` batches with only the matching saved `cursors` from a local map (never send a huge map over stdio, do not pass `tasks_cursor` with explicit `task_ids`, merge only delivered cursors, deduplicate pending request IDs across windows because ancestors and descendants can overlap, and reset `requests_cursor` for each batch).

**3. Codex asks the main agent a question.** A page lists a pending request with `"kind": "parent_question"`. The main agent knows the answer and replies itself:

```json
{"pending_request_id": "PENDING_ID", "response": {"text": "Validate on the server as well. The tests are run with npm test."}}
```

**4. Codex asks for an approval.** Later a request with `"kind": "command_approval"` appears, because `npm install` needs the network. The main agent must not decide this. It shows the request to the user:

```json
{"pending_request_id": "PENDING_ID"}
```

With `codex_prompt_human`, a client supporting form prompts shows the command so the user can accept or decline. If the result reports `"status": "pending"`, either the client could not show a prompt or the user dismissed or cancelled it, so review it in a terminal below.

```bash
python3 server.py review PENDING_ID
```

If the user says no in the chat, the main agent may send the denial itself:

```json
{"pending_request_id": "PENDING_ID", "response": {"decision": "decline"}}
```

**5. The computer restarts.** The next poll after the restart shows the status `needs_resume`. The approval from step 4 has expired, and nothing is repeated automatically. The main agent reloads the conversation and looks at what Codex saved:

```json
{"task_id": "TASK", "operation_id": "checkout-resume-1"}
```

```json
{"task_id": "TASK", "kind": "turns", "limit": 5}
```

The first call is `codex_resume`, the second `codex_history`. To drill into a turn row, reuse its returned `items_read`, `read`, `after`, `images[].read`, or `metadata.next` argument objects verbatim, or pass `kind: "items"` with the row's native `id` as `turn_id` (`logical_turn_id` is the inclusive history-only revert root, never trigger a mutation automatically). Pass each opaque `nextCursor` back as `cursor` under the same `task_id`, `kind`, and `turn_id` without forging or transferring tokens across tasks or sessions, and restart without `cursor` after scope changes. Treat `metadata: null` as a cue to call `items_read`, treat a complete empty page as valid, follow `nextCursor` without assuming a fixed chunk length (explicit JSON recovery pages begin at up to `1,048,576` Unicode characters and image chunks at up to `1,048,576` decoded bytes, shrinking to fit, while `16 KiB` stays the ordinary listing budget), and inspect the source item in Codex if deferred output is missing. `codex_history` returns visible content only (no raw reasoning, hidden or unshown moderated fields, credentials, unrelated absolute paths, structured MCP results, tool arguments, or unsupported or sensitive images), while normal source and project-scoped paths stay usable. Review omitted or sensitive items in native Codex when needed. See [Progress and history](tools.md#progress-and-history) for `source` values, build differences (`0.167.0` and `0.180.0`), and redaction limits. The history shows that the turn was interrupted before the tests ran, so the main agent sends a follow-up in the same conversation:

```json
{"task_id": "TASK", "prompt": "The machine restarted. Check the state of your changes, then finish and run the tests.", "operation_id": "checkout-continue-1"}
```

**6. Hand over.** When the status is `completed`, the main agent calls `codex_evidence` with explicit `view: "result"` to read the turn evidence:

```json
{"task_id": "TASK", "view": "result"}
```

It reports to the user what Codex *said* it did, which commands and file changes were *reported*, and anything listed under `evidence_completeness.gaps`. If the turn had ended as `failed` or `interrupted`, it would say that instead of calling the work done.

What to remember from this example:

- Choose a fresh `operation_id` for each new keyed action (`checkout-start-1`, `checkout-resume-1`, ...). In steps 3 and 4, pass the ID of the pending request as `pending_request_id`. Current `full` and `core` profiles reject `request_id` as an input field.
- The main agent answers questions addressed to it, and only the user approves.
- After a restart, check surviving host processes (keeping claims in place and never terminating automatically), then run `codex_resume`, inspect `codex_history`, and decide without automatic retry. Never send the original prompt again blindly.

## Tips for good results

- Give Codex a concrete goal, the expected result and how to test it.
- Never put passwords, tokens or keys in prompts or answers.
- Report results honestly: an `interrupted` or `failed` turn is not a success. Check the command exit codes in `codex_get`.
- Copy [examples/CLAUDE.md](../examples/CLAUDE.md) into your project so the main agent follows these rules.
