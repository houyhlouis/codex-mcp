# Tool reference

English | [简体中文](tools.zh-CN.md) · [Back to README](../README.md) · [Usage guide](usage.md)

<!-- release-status:start -->
- This checkout holds the dated source snapshot for version `0.6.0`, finalized on `2026-12-30`, with GitHub publication pending.
- The latest GitHub release is [`v0.5.0`](https://github.com/houyhlouis/codex-mcp/releases/tag/v0.5.0), published `2026-12-27` at `b8c5ae97be146649605d107f898bb7dc01de24ae`.
- On `2026-12-30`, PyPI returned HTTP `404` for `codex-local-mcp` project JSON and both `0.6.0` and `0.5.0` version endpoints, so no package publication is verified.
- CI for `0.6.0` must pass on the exact commit, including a reviewed manual CLI canary.
- At source freeze, controlled model routing for `0.6.0` was inconclusive. No paid study had run.
- At source freeze, local TDQS for `0.6.0` was not certified, and linting alone does not establish a score.
- At source freeze, Glama TDQS for `0.6.0` was unverified, with the objective of grade `A` at `≥3.8` and no tool graded `C` or worse still open. `@houyhlouis` should check at publication, after `24/48/72` hours, and weekly thereafter, starting a corrective review within `2` business days of any miss. Check separate release records for subsequent evidence.
<!-- release-status:end -->

The default `full` profile exposes `29` tools. The optional `core` profile exposes `16` overlapping tools with a narrower `codex_list` (`source: "bridge"` only). See [Tool profiles](#tool-profiles). All arguments are JSON objects, and unknown fields are rejected. JSON Schema accepts integral floats such as `1.0` for integer fields, whereas bridge arguments and plan integer fields require actual JSON integer syntax such as `1` instead of `1.0` or `true`. Use decimal integer tokens for paging limits, priority, and other integer fields, because versioned operation fingerprints can depend on exact JSON types. Results are returned as JSON text. On MCP 2025-06-18 and newer they are also returned as `structuredContent`, and each tool publishes an output schema. Failures have a stable `code`. See [Results and errors](#results-and-errors).

There is deliberately no tool for arbitrary shell commands, file reads, configuration changes, login/logout, tokens or raw Codex protocol calls.

- [Two kinds of `request_id`](#two-kinds-of-request_id)
- [Results and errors](#results-and-errors)
- [Tool profiles](#tool-profiles)
- [Projects, status and models](#projects-status-and-models)
- [Tasks](#tasks)
- [Progress and history](#progress-and-history)
- [Questions and approvals](#questions-and-approvals)
- [Settings and subagents](#settings-and-subagents)
- [Conversation controls](#conversation-controls)
- [Rich input](#rich-input)
- [Task states](#task-states)
- [Response formats for `codex_respond`](#response-formats-for-codex_respond)
- [MCP 2026-07-28 and Tasks](#mcp-2026-07-28-and-tasks)
- [Limits](#limits)
- [Calling tools from the command line](#calling-tools-from-the-command-line)

## Two kinds of `request_id`

New clients should use only the two canonical identity fields. `tools/list` advertises only the applicable canonical input spelling for each tool.

| Canonical input | Role | Used by |
|---|---|---|
| `operation_id` | Caller-chosen duplicate-protection key for a keyed state-changing action | Keyed state-changing actions (`codex_projects` `select` and `create` are deterministic and keyless) |
| `pending_request_id` | Server-issued handle for one live question or approval | `codex_requests` (`view: "details"`), `codex_prompt_human`, `codex_respond` |

Current `0.6.0` `full` and `core` profiles reject `request_id` on tool inputs with `invalid_arguments` (`Use operation_id instead of request_id`, `Use pending_request_id instead of request_id`, or `arguments: unknown field` on keyless tools). Input `request_id` existed in `v0.4.0` and `v0.5.x` legacy migration profiles (`--tool-profile v0.4-full` and `--tool-profile v0.4-core`) only and is refused on canonical `0.6.0` (see [Migrating pinned 0.4.0 allowlists](#migrating-pinned-040-allowlists)). Responses preserve actual returned keys, including `pending_request_id` or `operation_id` and `request_id_kind` (`"operation"` or `"pending_request"`).

Keep these six identifiers distinct:

| Identifier | Scope and meaning |
|---|---|
| MCP `taskId` | MCP 2026-07-28 Tasks handle representing one turn |
| bridge `task_id` | Handle for a persistent Codex conversation inside this bridge (returned as a task record's `id` field) |
| `thread_id` | Codex's own native conversation ID |
| `turn_id` | One round of work inside a conversation |
| `operation_id` | Caller-chosen duplicate-protection key for one keyed state-changing action |
| `pending_request_id` | Server-issued handle for one pending question or approval |

For an ordinary successful `codex_start` reply, pass the returned task record's `id` field as `task_id` on later calls. `server.py call` prints that object with top-level `id`. MCP revisions from `2025-06-18` onward expose `result.structuredContent.id`, while earlier text-only revisions require parsing `result.content[0].text` as JSON and reading `id`. Never use raw `result.id` or the JSON-RPC `id`, and keep the MCP Tasks `taskId` handle distinct.

**Replay, checks, and recovery.** Repeating a call with the same `operation_id` and identical arguments returns the saved response and never dispatches again. The same key with different arguments is rejected. Receipt lookup runs before stricter new static checks when a key already exists in stored `operations` or `operation_tombstones`, so existing receipts, conflicts, uncertainty records, and expired-key tombstones are still returned. A definite pre-dispatch rejection sets `uncertain: false`. An explicit native refusal with no partial effects also sets `uncertain: false` and retains its known failure on an identical retry. After uncertain or partial effects (`uncertain: true`), inspect `codex_get`, `codex_events`, and `codex_history` before acting. Never replay blindly. Reuse an `operation_id` only with unchanged arguments when safe. Expired keys remain reserved, and new work needs a new `operation_id`.

Among multi-action tools, `codex_settings`, `codex_queue`, `codex_terminals`, `codex_goal`, `codex_worktrees`, and `codex_plans` require `operation_id` only for their keyed state-changing actions, and `full`-only `codex_import` always requires `operation_id`. `codex_projects` `select` and `create` are deterministic and take no key for any action. Current selector contracts validate each action strictly and reject arguments that belong to another action with a message such as `codex_queue action=delete: argument prompt does not apply`. Earlier saved receipts keep historical fingerprint matching for replay.

A new call refused during argument validation is not recorded under its `operation_id`, so that key stays unused and the corrected call may use it. A key already recorded by an earlier call still returns its stored result, conflict, or refusal.

## Results and errors

Every successful result has two extra fields, `"ok": true` and `"result_version": 1`. All other fields are the same as in earlier versions.

`ok` describes the tool call, not Codex's work. Reading a task whose turn failed is a successful call: `ok` is `true` and the task's `status` is `failed`.

A failed call returns `isError: true` with this content:

```json
{
  "result_version": 1,
  "ok": false,
  "error": {
    "code": "stale_turn",
    "message": "...",
    "retryable": false,
    "uncertain": false,
    "next_steps": ["Refresh codex_get before controlling the current turn"],
    "ids": {"task_id": "TASK", "expected_turn_id": "TURN"}
  }
}
```

| Field | Meaning |
|---|---|
| `code` | A stable name for the kind of failure. Decide what to do from the code, not from the message |
| `message` | A description for people. Its wording can change between versions |
| `retryable` | `true` only when repeating the same call is safe and may succeed. `retryable` is independent of `code` and `uncertain` |
| `uncertain` | `true` when the outcome is uncertain or partial effects may have occurred. Definite pre-dispatch rejection and explicit native refusal with no partial effects set `uncertain: false`. Repeating the same `operation_id` returns the stored response without dispatching again, so inspect and reconcile before deciding whether a new `operation_id` is needed |
| `next_steps` | Short suggestions for what to do next |
| `ids` | The IDs from your call that the error is about |

Some errors add fields, for example `native_code` when Codex itself refused the request. On MCP `2025-11-25` and `2026-07-28`, known `tools/call` value errors return a structured `isError: true` tool result, while older revisions keep JSON-RPC `-32602` with that payload in `data` for frontend value validation. Unknown or hidden tools, malformed requests, invalid issued review state and capability exchanges (such as missing Tasks capability `-32021`) remain JSON-RPC protocol errors. `tasks/*` request failures also return JSON-RPC errors, whereas a completed task result may itself contain `isError: true`. In a mixed rollout, handle both `isError: true` tool results and JSON-RPC error `data`.

### Error codes

**Problems with the call**

| Code | Meaning | What to do |
|---|---|---|
| `invalid_arguments` | An argument is missing, unknown, out of range, or does not belong to the chosen action | Correct the call |
| `tool_not_in_profile` | The tool exists, but this server was started with a profile that hides it (returned as JSON-RPC error `-32602` before anything is sent to the broker or Codex) | Restart the MCP server with `--tool-profile full` (or without `--tool-profile`), reconnect the client and refresh its cached tools |
| `invalid_response` | The answer sent with `codex_respond` does not fit the request | See [response formats](#response-formats-for-codex_respond) |
| `not_found` | Unknown task, pending request or project | Refresh with `codex_list`, `codex_requests` or `codex_projects` |
| `operation_conflict` | The operation key was already used with different arguments | Use a new key for new work |
| `user_request_required` | A goal was changed without `user_requested: true` | Change goals only when the user asked for it |
| `mcp_version_unsupported` | A request named an MCP version the server does not support (MCP 2026-07-28 only) | Choose a version listed by `server/discover` |
| `mcp_capability_required` | A request needs a capability the client did not declare, such as Tasks or forms (MCP 2026-07-28 only) | Declare the capability on that request, or use the ordinary tools |
| `unsupported_task_operation` | A Tasks method other than get, update and cancel | Use one of the three |
| `result_too_large` | The requested page does not fit in one result | Ask for a smaller page |
| `frontend_overloaded` | The MCP frontend refused the request before dispatch (JSON-RPC `-32050`, `retryable: true`, `uncertain: false`) because connection limits or the output queue were full | Read pending replies or cancel excess polls, then repeat the identical keyed call if applicable. See [Frontend flow control](#frontend-flow-control) |
| `artifact_not_found` | Unknown artifact, or it belongs to another task | Read the references again with `view: "result"` |
| `artifact_too_large` | The content is larger than 32 MiB and was not captured | Nothing to retry; the record says so |

**The task is not ready for this action**

| Code | Meaning | What to do |
|---|---|---|
| `state_conflict` | The task's current state does not allow the action | Read the task with `codex_get` |
| `stale_turn` | `expected_turn_id` is no longer the running turn | Refresh with `codex_get` |
| `stale_request` | The pending request was already answered, has expired, or is being answered | Refresh with `codex_requests` |
| `stale_proposal` | `proposal_hash` is missing or does not match the current file changes | Review the current request and send its hash |
| `decision_mismatch` | A structured answer does not match the question, the offered options or the referenced evidence | Read the request again and use its `id`, `context_hash` and options |
| `decision_expired` | The deadline of a structured question or delegation contract has passed | Answer in plain text, or start a new delegation with a new key |
| `human_review_required` | Only a person may approve this request | Use `codex_prompt_human` or `server.py review` |
| `person_review_required` | A file change with hidden values can be accepted by a person only, also when `approval_relay` is enabled | Use `codex_prompt_human` or `server.py review`, and read the warning |
| `workspace_busy` | Another task still reserves the project, or `max_tasks` is reached | See [Why a project stays busy](#why-a-project-stays-busy) |
| `workspace_read_unavailable` | The server could not check what is still running in the project, so the reservation was kept | Call `codex_resume`; use a tested Codex version |
| `scope_unverified` | The server could not confirm that the conversation belongs to this project, or active-turn settings provenance is unconfirmed | Inspect the verified task with `codex_get` first, check `effective.turn_verified` for running activity, call `codex_resume` and `codex_history` when scope is unverified, and follow the corrective guidance under [Settings and subagents](#settings-and-subagents) without retrying blindly or assuming authority |
| `artifact_version_mismatch` | The file or stored content no longer matches the reference | Read the current result; do not use old content |

**Old data was cleaned up**

| Code | Meaning | What to do |
|---|---|---|
| `cursor_expired` | The cursor points into events or requests that were removed | Continue from `resume_after`. For pending requests, start again without a cursor |
| `operation_expired` | The saved result of this operation key was removed. The key stays blocked and is never run again | Inspect the task; use a new key for new work |
| `result_expired` | The record of this turn was removed | Use `codex_history`. Do not treat the missing record as complete |

**The outcome is unknown** (`uncertain` is `true`)

| Code | Meaning | What to do |
|---|---|---|
| `operation_uncertain` | An earlier attempt with this key may or may not have taken effect | Inspect with `codex_get` and `codex_events`, then use a new key if work is still needed |
| `native_timeout` | Sending a message to Codex or waiting for its reply exceeded the 30-second limit (`uncertain: false` if nothing was sent yet; otherwise `uncertain: true`), or the broker's reply did not arrive in time (always `uncertain: true`) | See [Timeouts talking to Codex](#timeouts-talking-to-codex) and [Timeouts talking to the broker](#timeouts-talking-to-the-broker). Read-only tools stay retryable |
| `transport_unavailable` | The connection to the broker or to Codex was lost, or a broker request timed out before it was sent (`uncertain: false`, `retryable: true` when nothing reached the broker) | Reconnect; inspect the task before retrying if `uncertain: true`, then `codex_resume` if Codex disconnected. See [Timeouts talking to the broker](#timeouts-talking-to-the-broker) |
| `native_protocol_incompatible` | Codex sent a message this version cannot handle safely, or a reply without the expected shape (for example to `thread/read` during `codex_resume`). The task's folder stays held until a later check succeeds | Check `codex_status` and `codex_history`, then retry `codex_resume` with a new `operation_id` |
| `internal_error` | An unexpected failure inside the server | Inspect the task before repeating anything; look at `broker.log` |

**Codex refused or lacks a feature**

| Code | Meaning | What to do |
|---|---|---|
| `native_rejected` | Codex refused the request. `native_code` has its error number | Read the message and the task |
| `optional_native_capability_unavailable` | The installed Codex does not offer this feature | Use another control, or update Codex |

**Installation and stored data**

| Code | Meaning | What to do |
|---|---|---|
| `broker_identity_mismatch` | The running broker was started by a different version, with different settings, or with a different effective Codex home (`CODEX_HOME`) (`retryable: false`, `uncertain: false`, refused before any tool runs) | Run `server.py stop` with the same `--config`, then retry; use a separate `state_dir` per Codex home (see [configuration](configuration.md#codex-home-and-state-folders)) |
| `broker_identity_unchecked` | The running broker is too old to say how it was started | Stop it with the version that started it |
| `state_newer_schema` | The database was written by a newer version | Use the newer version. Nothing was changed |
| `state_migration_failed` | The database could not be upgraded. The old data is intact | Keep the state folder and its backup, and report the problem |
| `state_invalid` | Stored data failed a consistency check | Keep the state folder; see [troubleshooting](troubleshooting.md) |
| `duplicate_thread_id` | Two saved tasks claim the same Codex conversation | Keep the state folder and report the problem |
| `incident_preview_mismatch` | `incident-export` was asked to write a file, but the data changed after the preview or the confirmation is missing | Preview again and confirm the new `preview_id` |
| `maintenance_busy` | `prune` was started while a broker is running | Stop the broker with the same `--config`, then retry |
| `prune_plan_limit` | Too many cleanup plans are waiting (32 plans or 16 MiB) | Apply a plan, or wait an hour until old plans expire |
| `backup_destination_exists` | The file given to `backup --destination` already exists | Choose a new file name. The existing file was not touched |
| `prune_plan_invalid` | The cleanup plan is unknown, older than one hour, already applied, or the data has changed since | Make a new plan |
| `maintenance_failed` | Cleanup failed. `applied` says whether anything was removed | Keep the state folder and make a new plan |
| `bridge_error` | Any other refusal | Read the message |

#### Timeouts talking to Codex

Every request to Codex has one 30-second limit that covers waiting to send, sending, and waiting for the answer. Answers to Codex's own requests (for example approval decisions) and other messages also have a 30-second limit for sending. There is no separate setting or tool argument. All three cases return `native_timeout`:

| When the limit is reached | Message | What it means |
|---|---|---|
| Before anything was sent | `Codex native message timed out before it was sent` | Nothing reached Codex. `retryable: true`, `uncertain: false`, `next_steps: ["Refresh task or request state before retrying"]`. An approval answer that could not be sent stays `pending`; answer it again (authority and `proposal_hash` are checked again) |
| While sending | `Codex native write timed out. The outcome is uncertain.` | Codex may or may not have received it (`uncertain: true`). The server closes its connection to Codex and recovers as after a disconnect: tasks that were running need `codex_resume`. This affects all tasks that use that connection, and the action is never repeated automatically. An approval answer in this state expires, and `codex_get` with `view: "permissions"` shows `decision_receipts[].delivery: "uncertain"` |
| After sending, waiting for the answer | `Codex {method} response timed out; action outcome may be uncertain. Do not blindly retry` (with the method name filled in) | Unchanged from 0.2.3. `uncertain: true`, `next_steps: ["Inspect codex_get and codex_history; do not blindly retry"]`. The connection stays open, other requests continue, and a late answer is ignored |

Read-only tools stay retryable as before. When the connection fails or changes while sending or waiting, the existing `transport_unavailable` errors apply (for example `Codex connection failed during native write` or `Codex connection changed during native write`).

#### Timeouts talking to the broker

On macOS and Linux, the MCP frontend talks to the broker over a private Unix socket (Windows uses named pipes and is unchanged). One deadline covers connecting, sending the request and waiting for the reply: 90 seconds for tool calls and 2 seconds for the internal `ping`. Closing a connection waits at most 1 second, then the connection is cut. On the broker side, reading a request has a 10-second limit, delivering the response has a 5-second limit, and closing has a 1-second limit, so a client that stops reading its response cannot block `stop` or shutdown.

Work the broker has already accepted keeps running when the client gives up waiting. Repeating the same call with the same `operation_id` returns the stored result instead of running it twice.

| When the limit is reached | Error code and message | What it means |
|---|---|---|
| Before the request was sent | `transport_unavailable`: `Broker request timed out before it was sent` | Nothing reached the broker. `retryable: true`, `uncertain: false`, `next_steps: ["Reconnect and retry the same request"]` |
| Waiting for the broker's reply | `native_timeout`: `Timed out waiting for the broker reply. Inspect task state before retrying.` | The request may have run (`uncertain: true`). `retryable` is `false` for tools that change something and `true` for read-only tools. Inspect the task (`codex_get`, `codex_events`) before repeating, or repeat with the same `operation_id` to get the stored result |
| Broker disconnected or reply cut off | `transport_unavailable`: `Broker disconnected; reconnect and inspect task state before retrying` | Covers both a lost connection and a reply that was cut off before it was complete |

For human review through an MCP form (`codex_prompt_human` with `pending_request_id`), if the broker's reply is lost after the human's decision was submitted, the call fails with the uncertain broker timeout above. `Review timed out; no approval was sent` is returned only when the human did not answer the form within 300 seconds (nothing was sent). On MCP 2026-07-28 task handles, a broker reply timeout carries the error code `native_timeout` (the JSON-RPC error code stays `-32603`).

Pre-dispatch startup or connect timeouts set `uncertain: false` and `retryable: true` (or `retryable: false` on broker access errors) and can be retried after reconnecting. Dispatched uncertain writes and answers are not safely replayable without checking state first. A lost `codex_prompt_human` or `codex_respond` `tools/call` reply includes `pending_request_id` so callers can check whether that prompt remains pending. A lost `tasks/update` reply instead carries `mcp_task_id`.

#### Frontend flow control

Each stdio connection enforces fixed admission and output bounds so queued polls or slow client reads cannot block urgent input, cancellation, interruption, or recovery:

- **Active requests per connection:** `12` in-flight total. At most `8` can be ordinary requests, and ordinary plus review or list requests (`codex_prompt_human` without `inputResponses`, `codex_requests`) are capped at `10`, leaving `2` slots reserved for urgent actions (`tasks/update`, `tasks/cancel`, `codex_respond`, `codex_interrupt`, `codex_resume`, `codex_prompt_human` with `inputResponses`, and `codex_plans` with `action: "cancel"`).
- **Pre-dispatch overload (`frontend_overloaded`):** When admission limits are reached or ordinary requests hit a full output queue, the frontend refuses the request before dispatching it with JSON-RPC `-32050` (`MCP frontend is busy. This request was not dispatched.`), `retryable: true`, and `uncertain: false`. Read pending replies or cancel excess polls (`notifications/cancelled`), then repeat the identical keyed call if applicable.
- **Post-dispatch disconnect:** Losing the stdio connection after dispatch is different from `frontend_overloaded`. Inspect task state and events (`codex_get`, `codex_events`, `codex_history`) and the original operation before deciding next steps. Never start a new execution solely because a connection closed.
- **Ordered writer and output bounds:** One blocking writer thread (`mcp-stdout`), isolated from the event loop, writes response frames in FIFO order. The response queue holds up to `12` frames and `64 MiB` serialized bytes, including the frame currently being written. A separate reserve holds up to `256` small protocol or error frames (`2 MiB` combined). Exhausting that rejection reserve closes the session.
- **Stall and EOF timers:** Output that makes no write progress for `5` seconds aborts the session, and closing allows a `1`-second EOF drain grace period. Neither timer is a per-call deadline or a delivery assurance.

To avoid saturation, keep client stdout drained, cancel superseded polls, avoid holding many concurrent ordinary calls or waiting human-review forms on one connection, and prefer `view: "compact"` or `view: "outcome"` when monitoring multiple tasks.

#### Conflicting arguments refused early

The bridge refuses these conflicting or incomplete argument combinations before admission, new native work, or recording new receipts. For keyed actions, receipt lookup runs before stricter new static checks when a key already exists in stored `operations` or `operation_tombstones`, so existing receipts, conflicts, uncertainty records, and expired-key tombstones are still served.

| Combination | Code | Message |
|---|---|---|
| `codex_start`, `codex_list` (`source: "native"`) or `codex_import` with both or neither of `workdir` and `project_id` | `invalid_arguments` | `Supply exactly one existing workdir or selected project_id` |
| `codex_import` without `confirm_stopped: true` | `invalid_arguments` | `Confirm that this conversation is stopped in other Codex clients before importing it` |
| `codex_send` `mode: "steer"` without `expected_turn_id` | `stale_turn` | `Steering requires the current active expected_turn_id` |
| `codex_send` `mode: "steer"` with `model`, `effort` or `output_schema` (including `{}`) | `state_conflict` | `Change model/effort on a follow-up turn, not during steering` |
| `codex_send` `mode: "follow_up"` with `expected_turn_id` | `invalid_arguments` | `codex_send mode=follow_up: argument expected_turn_id does not apply` |
| `codex_send` `mode: "delegate"` with `model`, `effort`, `output_schema`, `images`, `context_files` or `skills` | `invalid_arguments` | `codex_send mode=delegate: argument <field> does not apply` |
| `request_id` on `full` or `core` tool inputs | `invalid_arguments` | `Use operation_id instead of request_id` / `Use pending_request_id instead of request_id` / `arguments: unknown field` |
| `codex_events` `view: "outcome"` with `after`, `event_seq` or `event_offset` (even when `0`) | `invalid_arguments` | `For codex_events view=outcome omit after, event_seq and event_offset, even when zero. Reuse per-task tokens in cursors.` (with `details.omit_fields`) |
| `codex_events` `view: "outcome"` with both `task_id` and `task_ids` | `invalid_arguments` | `Use task_id or between 1 and 50 task_ids for outcome observation` |
| `codex_events` `view: "outcome"` with `tasks_offset` | `invalid_arguments` | `arguments: unknown field tasks_offset` |
| `codex_events` `view: "outcome"` with `cursors` for a task that is not selected | `invalid_arguments` | `Outcome cursors must name only the selected task_ids` |
| `codex_list` with `offset` | `invalid_arguments` | `arguments: unknown field offset` |
| `codex_subagents` with `offset` | `invalid_arguments` | `arguments: unknown field offset` |
| `codex_evidence` without `view` | `invalid_arguments` | `codex_evidence: argument view is required` |
| `codex_evidence` `view: "result"` with `limit` above 200 or `view: "artifact"` with `limit` above 262144 | `invalid_arguments` | `arguments.limit: number outside bounds` |
| `codex_evidence` `view: "artifact"` without `artifact_id` | `invalid_arguments` | `codex_evidence view=artifact: argument artifact_id is required` |
| `codex_evidence` `view: "diff"` with `offset` | `invalid_arguments` | `codex_evidence view=diff: argument offset does not apply` |
| `codex_get` `view: "permissions"` with `limit` above 200 | `invalid_arguments` | `Permission receipt limit must be between 1 and 200` |
| `codex_review` target `baseBranch`, `commit` or `custom` without `branch`, `commit` or `instructions` | `invalid_arguments` | `Base branch is required` / `Commit is required` / `Review instructions are required` |
| `codex_review` new `operation_id` with fields from another `target` | `invalid_arguments` | `codex_review target=<target>: argument <field> does not apply` |
| `codex_queue` `action: "reorder"` with an empty `ordered_ids` or repeated ids | `invalid_arguments` | `Provide a nonempty list of unique ordered_ids` |

Because the refusal happens during argument validation, a new call is not recorded under its `operation_id`, and the corrected call may reuse that key. Canonical public schemas publish branch-only defaults and reject explicit sibling fields even when equal to a default. A key already recorded by an earlier call still returns its stored result, conflict, or refusal. When a call has more than one problem, one of these argument errors may be reported before a later error such as a missing task.

## Tool profiles

`serve` and `call` accept an optional `--tool-profile {full,core}` option (`python3 server.py [--config FILE] serve [--tool-profile {full,core}]` or `python3 server.py [--config FILE] call [--tool-profile {full,core}] TOOL --args JSON`, and `codex-local-mcp` when installed as a package). The default is `full`. An invalid value is refused by the command line with exit code 2. Other commands (`review`, `doctor`, `status`, `stop`, …) do not take `--tool-profile`.

Version `0.6.0` applies a low-migration surface decision because no qualified model evidence justified changing routes. The complete `29`-tool `full` default and `16`-tool optional `core` profile remain, retaining `v0.5.0` canonical operation names, selectors, and defaults (including `follow_up` and `refresh`). Proposed `29`/`17` splits and renames are development experiments only, with no separate wait tool in production, no separate acquisition consolidation, and no broader grant. Public `--tool-profile v0.4-full` and `--tool-profile v0.4-core` launch options (on `serve` and `call`) and legacy tool spellings were for `v0.5.x` only and are retired at `0.6.0`. Canonical public inputs use `operation_id` for keyed state-changing actions and `pending_request_id` for live requests, rejecting legacy `request_id`. Stored receipts, history, tombstones, pins, tasks, queued entries, and partial reviews remain intact on storage layout `11`, with no automatic replay and no consent migration. Expired or unverified forms require fresh human review.

`full` stays the default for every existing and new configuration. The `core` profile is **optional and not yet recommended as default**, because formal measured comparison has not passed (exploratory first-action pilots are recorded in [development](development.md#2026-12-25-stage-6-ordered-interface-comparisons)).

To configure a client with `core`, add `"--tool-profile", "core"` right after `"serve"` in the `args` list and keep the rest of the entry unchanged (for example `"-3"` on Windows and `"python3"` for WSL). For Claude Code, run `claude mcp add --transport stdio --scope user codex -- python3 "$PWD/server.py" serve --tool-profile core`. Without the option, or with `--tool-profile full`, the server exposes the `29` default tools.

- **`full` (default)** lists all `29` tools.
- **`core`** lists `16` tools in order, including all `codex_options` kinds (`models`, `skills`, `capabilities`) and `codex_status` `health`/`limits`. One shared name differs in `core` because `codex_list` accepts `source: "bridge"` only (`source: "native"` requires `full`).
  `codex_status`, `codex_projects`, `codex_options`, `codex_start`, `codex_list`, `codex_get`, `codex_events`, `codex_send`, `codex_resume`, `codex_interrupt`, `codex_history`, `codex_requests`, `codex_respond`, `codex_prompt_human`, `codex_subagents`, `codex_evidence`.
- **Only in `full` (`13` full-only tools)**
  `codex_plans`, `codex_worktrees`, `codex_settings`, `codex_fork`, `codex_organize`, `codex_delete`, `codex_compact`, `codex_revert`, `codex_queue`, `codex_review`, `codex_terminals`, `codex_goal`, `codex_import`.

### Migrating pinned 0.4.0 allowlists

Public `--tool-profile v0.4-full` (`34` tools) and `--tool-profile v0.4-core` (`17` tools) launch options and legacy tool spellings existed only in tagged `v0.5.x` checkouts (`v0.5.0` at `b8c5ae97be146649605d107f898bb7dc01de24ae`). They are retired at `0.6.0` and rejected by the current checkout. Operators on `v0.4.0` (`55498873463dc6eb97123da183c8c443ac9b612a`) must drain old sessions and migrate through `v0.5.x` before upgrading to `0.6.0`.

| `0.4.0` route and scope | `0.5.x` transitional / canonical route | `0.6.0` canonical route and scope |
|---|---|---|
| `codex_delegate` (`full`, `core`) | `v0.4-full`/`v0.4-core` only, or canonical `codex_send` (`mode: "delegate"`) | `codex_send` with `mode: "delegate"` (`full`, `core`) |
| `codex_usage` (`full`) | `v0.4-full` only, or canonical `codex_status` (`view: "limits"`) | `codex_status` with `view: "limits"` (`full`, `core`) |
| `codex_models` (`full`, `core`) | `v0.4-full`/`v0.4-core` only, or canonical `codex_options` (`kind: "models"`) | `codex_options` with `kind: "models"` (`full`, `core`) |
| `codex_skills` (`full`) | `v0.4-full` only, or canonical `codex_options` (`kind: "skills"`) | `codex_options` with `kind: "skills"` (one of `task_id`, `project_id`, or `workdir`) (`full`, `core`) |
| `codex_capabilities` (`full`) | `v0.4-full` only, or canonical `codex_options` (`kind: "capabilities"`) | `codex_options` with `kind: "capabilities"` (`task_id`) (`full`, `core`) |
| `codex_sessions` (`action: "list"`) (`full`) | `v0.4-full` only, or canonical `codex_list` (`source: "native"`) | `codex_list` with `source: "native"` (`full` only) |
| `codex_sessions` (`action: "import"`) (`full`) | `v0.4-full` only, or canonical `codex_import` | `codex_import` (`confirm_stopped: true`, `operation_id`) (`full` only) |
| `codex_get` (`view: "result"` or `"artifact"`) (`full`, `core`) | `v0.4-full`/`v0.4-core` only, or canonical `codex_evidence` | `codex_evidence` with `view: "result"` or `"artifact"` (`full`, `core`) |
| `codex_diff` (`full`, `core`) | `v0.4-full`/`v0.4-core` only, or canonical `codex_evidence` (`view: "diff"`) | `codex_evidence` with `view: "diff"` (no `offset`) (`full`, `core`) |
| `codex_review_request` (`mode: "details"`, or any `offset` incl. `0`) (`full`, `core`) | `v0.4-full`/`v0.4-core` only, or canonical `codex_requests` (`view: "details"`) | `codex_requests` with `view: "details"` and `pending_request_id` (passive even when `offset` is omitted) (`full`, `core`) |
| `codex_review_request` (`mode: "prompt"` without `offset`, or both omitted) (`full`, `core`) | `v0.4-full`/`v0.4-core` only, or canonical `codex_prompt_human` | `codex_prompt_human` with `pending_request_id` only (`full`, `core`) |
| `codex_rename` (`full`) | `v0.4-full` only, or canonical `codex_organize` (`action: "rename"`) | `codex_organize` with `action: "rename"` and `name` (`full` only) |
| `codex_archive` (`action: "archive"` or omitted) (`full`) | `v0.4-full` only, or canonical `codex_organize` (`action: "archive"`) | `codex_organize` with required `action: "archive"` (`full` only) |
| `codex_archive` (`action: "unarchive"`) (`full`) | `v0.4-full` only, or canonical `codex_organize` (`action: "restore"`) | `codex_organize` with required `action: "restore"` (`full` only) |
| `codex_status` (no `view`) (`full`, `core`) | `v0.4-full`/`v0.4-core`, or canonical default `view: "health"` | `codex_status` with default `view: "health"` (`full`, `core`) |
| `codex_requests` (no `view`) (`full`, `core`) | `v0.4-full`/`v0.4-core`, or canonical default `view: "list"` | `codex_requests` with default `view: "list"` (`full`, `core`) |
| `codex_list` (`offset`, `next_offset`, no `source`) (`full`, `core`) | `v0.4-full`/`v0.4-core` numeric scan, or canonical `source: "bridge"` + `cursor` | `codex_list` with default `source: "bridge"` and `cursor` / `next_cursor` (`full`, `core`) |
| `codex_subagents` (two-phase `refresh: true` + `cursor`, then `refresh: false` + `offset`) (`full`, `core`) | `v0.4-full`/`v0.4-core` two-phase scan, or canonical single `cursor` | `codex_subagents` single `cursor` / `nextCursor` sequence (`full`, `core`) |
| `codex_events` global `view: "outcome"` (`tasks_offset`, `tasks_next_offset`) (`full`, `core`) | `v0.4-full`/`v0.4-core` numeric offset, or canonical `tasks_cursor` | `codex_events` global `view: "outcome"` (`tasks_cursor`, `tasks_next_cursor`) (`full`, `core`) |

The crosswalk above covers every renamed, consolidated, split, or repaged route from `0.4.0` through `0.5.x` to `0.6.0`. All remaining `v0.4.0` tool names stayed unchanged across `0.5.x` and `0.6.0`, accounting for all `34` historical `v0.4.0` tools.

- **Shared retained names (`full` and `core`).** Projects and task lifecycle use `codex_projects`, `codex_start`, `codex_resume`, and `codex_interrupt`. History and request replies use `codex_history` and `codex_respond`.
- **`full`-only retained names.** Plans, worktrees, and settings use `codex_plans`, `codex_worktrees`, and `codex_settings`. Conversation controls use `codex_fork`, `codex_delete`, `codex_compact`, and `codex_revert`. Queues, reviews, terminals, and goals use `codex_queue`, `codex_review`, `codex_terminals`, and `codex_goal`.
- **Canonical selector additions.** Historical `v0.4.0` descriptors had no `view` on `codex_status` or `codex_requests`, no `source` on `codex_list`, and no `mode: "delegate"` on `codex_send`.
- **Compatible non-scan offsets.** `event_offset`, `subagents_offset`, `claims_offset`, `permissions` `offset`, `codex_projects` `offset`, `codex_evidence` `offset`, `codex_requests` `details` `offset`, `codex_worktrees` `inspect` `offset`, and `codex_plans` `list` `offset` remain available.
- **Offline allowlist preview ([`scripts/migration_preview.py`](../scripts/migration_preview.py)).** Run `python scripts/migration_preview.py --check` to verify [`scripts/migration-v0.6.0.json`](../scripts/migration-v0.6.0.json), which confirms `0.4.0` coverage of `71` `full` and `31` `core` choices, `0.5.0` coverage of `71` `full` and `33` `core` choices, and an empty `grants` array (`[]`). Run `python scripts/migration_preview.py --config PATH` with preview JSON (accepting `0.4.0` `full`/`core` or `0.5.0` `full`/`core`/`v0.4-full`/`v0.4-core`). Input `{"version":"0.5.0","profile":"core","allowlist":["codex_send"]}` maps all three unchanged send selectors, so `requires_reauthorization` is `false`. A narrow entry such as `{"name":"codex_send","selector":{"mode":"steer"}}` sets `requires_reauthorization` to `true` and lists sibling selectors in `additional_selectors_by_name`, so a client that cannot enforce a selector requires stricter explicit reauthorization before allowing the broader tool name. The script reads only local files, prints JSON, edits no client, starts no broker, executes no call, requires operator review (`requires_review` is `true`), and grants nothing (`grants` stays `[]`). Copying broader permissions or prior consent is forbidden because consolidated names can expose actions the original grant never covered and single-use review decisions bind only to the exact live request and proposal shown. An identical retry matching a retained receipt in `operations` still returns that saved receipt or conflict without replay (matching historical fingerprints, with `request_id` accepted only on archived `0.4` spellings), whereas a tombstone in `operation_tombstones` rejects retries as `operation_expired` without replay rather than running work again.
- **Expanded `codex_options` `kind: "models"` scope (`0.5.0` → `0.6.0`, `full` and `core`).** In `0.5.0`, `codex_options` with `kind: "models"` on `full` and `core` accepted only `cursor` and `limit`, whereas `0.6.0` also permits `task_id` on that selector to inspect a saved task's different provider. The offline preview now flags this scope for review and reauthorization both for a whole-name grant and for a `models`-only selector. To carry forward an approved restriction to the broker default only, omit `task_id` and enforce that restriction at the client, because a tool name or selector alone no longer enforces it. Approval of previously allowed defaults grants no new provider access, and the preview makes no automatic changes or grants.
- **Historical `v0.5.x`-only commands.** Commands passing `--tool-profile v0.4-full` or `--tool-profile v0.4-core` work only inside a tagged `v0.5.0` checkout (`b8c5ae97be146649605d107f898bb7dc01de24ae`). The current `0.6.0` checkout rejects both options.

**Irreversible effects, non-migratable state, and rollback.**

- There is no consent migration. Expired or unverified forms require fresh human review, and single-use approval and elicitation forms never replay.
- Migrating historical `v0.4-full` `codex_sessions` import (`action: "import"`) to `codex_import` requires explicit scope review for newly available access and reviewer selection, even when the migration appears selector-only.
- An old `v0.4` client keyed retry keeps the same logical operation, ID, and all applicable arguments, removes only known ignored old sibling defaults (for example `codex_queue` `action: "add"` with `limit` `50`), and applies documented prompt and pagination renaming. Never retry changed or uncertain work, and inspect first.
- Existing receipts, history, tombstones, pins, tasks, queued entries, and partial reviews remain on storage layout `11`, and stored `operations` and `operation_tombstones` preserve historical fingerprint matching for exact retries. Uncertain deliveries never replay automatically.
- Rollback restores the original verified backup with the matching original binary and configuration. Never assume older readers can open newer state, and restoring a backup loses changes written after that backup.

**Operator upgrade checklist (`0.5.x` → `0.6.0`, and `0.4.0` → `0.5.x` → `0.6.0`).**

1. Stage a separate reviewed `0.6.0` checkout or source copy and run `python scripts/migration_preview.py --config PATH` there (the utility did not exist in `0.5.0` or `0.4.0`) against the separate JSON inventory without modifying live state, then pause new admissions. `--check` verifies only the supplied release manifest, never the operator inventory.
2. Resolve active reviews or record their pending IDs before stopping.
3. Return to the original installation and its original configuration, save a private verified backup (`python3 server.py --config FILE backup --json`, verifying `integrity_check` is `ok`), and stop the original broker with its original `--config` before replacing files.
4. On `0.4.0`, drain old sessions and migrate through a tagged `v0.5.0` checkout before upgrading to `0.6.0`.
5. Replace files with `0.6.0`, restart clients using canonical `--tool-profile full` or `--tool-profile core` only, and refresh the cached tool list.
6. Inspect pending work, workspace claims, and receipts, and reconcile uncertain delivery with `codex_get` and `codex_history` before issuing any new `operation_id`.

Profiles are fixed per connection. Moving between `core` and `full` requires explicit permission to restart the MCP server with the chosen `--tool-profile`, reconnect the client, and refresh cached tool schemas before calling new names.

**Server instructions.** The instructions sent when the client connects (`initialize` and `server/discover`) match the profile, and `0.6.0` keeps startup instructions shorter by moving branch-only details into tool descriptions, nested field guidance, and these guides. `core` sends shorter text that does not name hidden tools. For unavailable work, it leaves the requested operation pending, provides a `full`-profile handoff, and explains how to restart the MCP server with `--tool-profile full` (or without `--tool-profile`), reconnect the client, and refresh cached schemas, while shared `core` tool descriptors give no hidden tool calls. On a `core` connection, server-owned failure guidance (`budget_exceeded`, `worktree_plan_mismatch`, `worktree_interrupted`, and broker-tagged `recovery_profile: "full"`) and `reconciliation.next_steps` on `codex_get` and `codex_resume` redirect `full`-only actions (including `codex_resume` for an archived task requiring `codex_organize` `action: "restore"`) into a `full` handoff with restart instructions, leaving arbitrary native data, evidence, and error text untouched. Both profiles keep the same safety rules, requiring clients to never infer approval from silence or a timeout, reuse `operation_id` only for an identical retry when safe, and after a restart use `codex_resume` and read `codex_history` before sending more work.

**Calling a hidden tool.** Calling one of the `13` full-only tools (or `codex_list` with `source: "native"`) on a `core` server is refused **before anything is sent to the broker or Codex**, with JSON-RPC error code `-32602` (the same code as for an unknown tool name). The error data carries `error.code` `tool_not_in_profile`, `retryable: false`, `uncertain: false` and `next_steps` `["Restart the MCP server with --tool-profile full (or without --tool-profile) and reconnect the client."]`. Example messages:

```text
Tool codex_queue is not available in the core tool profile. Restart the MCP server with --tool-profile full (or without --tool-profile) and reconnect the client.
```

```text
Native discovery needs the full tool profile. Restart the MCP server with --tool-profile full (or without --tool-profile) and reconnect the client.
```

The server never substitutes another tool. A tool name that is unknown in `full` too still returns `Unknown tool`.

**Fixed per connection, and not a security boundary.** Profiles are filters, not independent authority. The profile cannot be switched while connected. Update the client configuration, let the client restart the MCP server, reconnect, and refresh the client's cached tool list. The profile is not stored in the settings file and does not change the broker identity. Behind that boundary, the broker stores and dispatches original stable identities, so a `core` frontend and a `full` frontend with the same settings share one broker and see the same tasks.

**Catalog size and delivery (`29` `full` and `16` `core` tools, UTF-8 bytes, `2026-12-29` same-name repair checkpoint vs historical `v0.5.0`)**

`tools/list` returns one deterministic compact JSON page before login. Byte counts below cover each compact `tools/list` result before the JSON-RPC envelope (modern `2026-07-28` columns include response metadata). To preserve dependencies, improve effect and branch guidance, and add scope-safe `next_reads`, single-page limits were raised from `40,000` (text-only) and `54,000` (modern) to `45,056` and `61,440`, keeping at least `400` modern reserve bytes (`404` bytes spare on `full`). Detailed measurements and comparison runs are archived in [development](development.md#2026-12-29-060-same-name-repair-checkpoint).

| MCP revision | `0.6.0` `full` / `core` | Historical `v0.5.0` `full` / `core` | Delta (`full` / `core`) | Single-page limit |
|---|---:|---:|---:|---:|
| `2024-11-05, 2025-03-26` | 42,414 / 21,869 | 36,928 / 19,256 | +5,486 / +2,613 | 45,056 |
| `2025-06-18, 2025-11-25` | 60,887 / 33,784 | 53,414 / 29,564 | +7,473 / +4,220 | 61,440 |
| `2026-07-28` | 61,036 / 33,933 | 53,563 / 29,713 | +7,473 / +4,220 | 61,440 |

Server instructions are measured separately at `2,529` UTF-8 bytes for `full` and `2,074` for `core` (down from historical `v0.5.0` `6,093` and `4,446`). In historical `v0.5.x`, the now-retired `v0.4-full` and `v0.4-core` profile descriptors remained byte-identical to `v0.4.0`. Top-level input descriptions cover `187/187` fields in `full` and `100/100` in `core`, with `full` nested descriptions covering `23` plan, `16` delegation, and `5` budget fields. Visible `readOnlyHint` appears on every tool and `destructiveHint` on writers, with closed-world hints for local-only tools and conservative default `false` idempotent and open-world `true` otherwise. Hints never grant authority.

Local `tiktoken` `0.12.0` (`o200k_base`) counts of Codex `0.180.0` projected tool arrays plus separate instructions rose from `7,565` to `7,848` (`+283`, `7,253` + `595`) on `full` and from `4,348` to `4,428` (`+80`, `3,946` + `482`) on `core`, with no provider or billing measurement. In `101` paired same-host samples on Linux Python `3.11.18`, modern `full` moved from `481,313` to `456,510` peak allocation bytes and `3.630 / 5.081` to `3.499 / 5.443` ms (p50/p95), while smaller `core` moved from `383,290` to `374,714` bytes and `3.725 / 4.690` to `4.474 / 5.748` ms (both peaks lower, `full` median lower, both p95s slightly higher, all ten within planned margins), so no optimization claim is made. Reference TDQS `0.1.0` lint found no hard flags or errors, lowered missing annotation warnings from `20/8` to `0/0`, and kept `4/2` potential overlap warnings.

Historical [Glama schema](https://glama.ai/mcp/servers/houyhlouis/codex-mcp/schema) record for `v0.5.0` (`29`-tool `full` catalog) scored `B 3.0` on `2026-12-28` against prior `v0.4.0` `B 3.2`, without independently attesting the inspected Git SHA. No `0.6.0` TDQS result is inferred.

## Projects, status and models

| Tool | Required | Optional (default) | Returns |
|---|---|---|---|
| `codex_status` | none | `view` (`health` or `limits`, default `health`), `requests_cursor`, `requests_limit` (50, 1–200, `health` only) | With `view: "health"` (default), returns Codex version, sign-in type (no credentials), schema version, pending request summaries (up to `requests_limit` per page) and event cursor, independently of the optional rate-limit read. With `view: "limits"`, reads optional account-level rate limits and remaining allowance (read-only, no billing changes, rejects `requests_cursor` and `requests_limit`). Can start the local broker and Codex if needed |
| `codex_projects` | `path` for `select`/`create` | `action` (`list`), `offset` (0), `limit` (100) | Previously selected projects, or the selected/created project with its `project_id` |
| `codex_options` | `kind` (`models`, `skills` or `capabilities`), plus `task_id` for `capabilities`, and exactly one of `task_id`, `project_id` or existing absolute `workdir` for `skills` | `cursor` and `limit` (100, `1–200`, `models` only), `force_reload` (`false`, `skills` only) | `kind: "models"` returns a model catalog page (model IDs, efforts, service tiers, defaults and `nextCursor`, visibility does not prove account entitlement). `kind: "capabilities"` returns collaboration modes, permission profiles, compatibility/availability, task-specific settings and whether a child accepts direct input (`can_accept_direct_input`, if `false`, use `codex_send` with `mode: "delegate"` on the child's parent). `kind: "skills"` discovers skills before starting any task or registering a directory, returning native data plus `kind`, `enabled_skills` (unique exact names), `scope` (`{workdir, task_id?, project_id?}`) and `force_reload` |

To read broker health and page pending requests, use `view: "health"` (default), which returns `bridge_version` (this broker package), `codex_version` (the native CLI), and `state_schema_version`. To continue pending requests returned by `codex_status`, call `codex_requests` with `pending_requests_next_cursor` as `cursor` (without `task_id`). To read optional account-level rate limits, pass `view: "limits"` without `requests_cursor` or `requests_limit`. Both views can start a native connection, yet they defer claim reconciliation to explicit recovery or active operations. Task and family usage stay on `codex_get` (`usage` and `family_usage`), distinct from local family budgets (`codex_settings` `budget`) and account limits. No billing changes occur.

```json
{"view": "health", "requests_limit": 50}
```

```json
{"view": "limits"}
```

To inspect available models or project skills before starting work, call `codex_options` with an explicit `kind`. Scoped `kind: "skills"` discovery works on both current `full` and `core` profiles before starting a task or registering a directory and starts no work.

```json
{"kind": "skills", "workdir": "/Users/me/projects/demo"}
```

After checking the returned options and obtaining authorization, start the task as a separate `codex_start` call with `access: "read"`, `approval_mode: "ask"` and a fresh `operation_id` (passing exact enabled names, never paths, via `skills`). Listing never starts work implicitly, and the server rechecks selected skills when used.

```json
{"workdir": "/Users/me/projects/demo", "prompt": "Inspect the failing tests and report findings.", "access": "read", "approval_mode": "ask", "skills": ["SKILL_NAME"], "operation_id": "preflight-start-1"}
```

**Skill scoping and large discovery results.** `codex_options` `kind: "skills"` checks exactly one `task_id`, `project_id` or existing absolute `workdir` against project, credential and private-path boundaries without registering a directory. At use, the server fetches a fresh catalog for that scope and re-verifies owner, backend generation and skill file identities (never trusting a prior preflight alone). Disabled, ambiguous, blank, non-printable, overlong or redacted skill names and paths are excluded. Native and global enabled skills keep working through metadata checks without granting new sandbox file read roots. For large `codex_options` responses, the server shortens only `description` strings over `256` characters on `models` and `skills` (`truncated: true`, `truncated_fields` up to `100`, `truncated_fields_more` and `original_bytes`). When complete selectable data, `capabilities` or a cursor still cannot fit within the `8 MiB` response budget, the call fails with `result_too_large` and safe next steps. For `kind: "models"` pagination, a missing or `null` `nextCursor` ends the scan. Malformed rows or an invalid, unsafe, repeated or oversized cursor fail before use, and the scan should be restarted without a cursor.

**Provider-scoped model discovery and input compatibility.** `codex_options` `kind: "models"` may accept an existing `task_id` to inspect that task's saved verified provider, and without `task_id` it queries the broker default (no user-supplied provider is accepted). Model discovery and admission check `config/read` (requiring `model_provider` to be present, where `null` means `"openai"`), `configRequirements/read` (sent with native params `null` on both reviewed pins `0.167.0` and `0.180.0`, enforcing `allowLocal`, `modelProvider`, `allowedModelProviders`, `allowedApprovalsReviewers`, `autoReview.requiredOnModels`, `allowedApprovalPolicies`, `allowedSandboxModes`, and `allowedPermissionProfiles`), and `model/list`. Older Codex CLI `0.167.0` ignores `modelProvider` on `model/list`, so a conflicting non-default provider fails visibly with no fallback. When paging task-scoped model listings, repeat the identical `task_id`, scope, settings, and verified broker-local cursor (`models:` token held in the broker process, not in a browser, bounded to `128` entries, `2 MiB`, and a `300`-second TTL) on every page, and restart without a cursor on expiry or after account, provider, or configuration changes. A retained service tier must remain valid after changing models, and corrective settings for an unsupported tier apply only on verified idle work. No real service-tier entitlement was measured, and a synthetic provider may return `null`. Existing current-turn restrictions survive rejoin even after different next defaults are configured. Explicit text-only models reject image input before staging or work and conflict with pending queued images, while models omitting modalities use the legacy text and image assumption. Visibility does not guarantee authorization or access. Stable CLI `0.180.0` was checked as latest on `2026-12-29` with no live model calls.

### Compatibility information

`codex_status` and `codex_options` (`kind: "capabilities"`) also report how well the installed Codex is known to work with this server:

| Field | Meaning |
|---|---|
| `compatibility` | `version`, `status` and `reason`, plus `required_human_approval` set to `"disabled"` (the bridge does not advertise experimental `requiredHumanApproval`), `optional_methods_missing`, `optional_method_guidance`, `optional_fields_missing`, `optional_field_guidance` and `unavailable_optional_fields`. Known missing lists apply only to exact reviewed pins (`0.167.0` and `0.180.0`), separate from connection-scoped runtime refusals (`unavailable_optional_methods` and `unavailable_optional_fields`). `status` is `tested` for a version in `tested_codex_versions`, and `untested` for intermediate unlisted versions, newer versions and eligible prereleases. An untested version still runs, because the permission checks are verified for every conversation in any case |
| `minimum_codex_version`, `tested_codex_versions` | Currently `0.167.0` and `["0.167.0", "0.180.0"]` (`0.180.0` has isolated real checks with no real account and no live provider test). Intermediate unlisted versions, newer versions and eligible prereleases remain `untested` at runtime |
| `supported_mcp_revisions` | The MCP versions the server speaks |
| `unavailable_optional_methods` | Optional Codex features that this Codex has refused during the current connection. The server does not call them again until Codex is restarted |
| `os_process_check` | The [check for leftover processes](#leftover-processes-on-linux): `enabled`, `available` and a `reason` (`ok`, `not_linux`, `proc_unreadable` or `disabled`) |
| `ingress_backlog` | Events from Codex that are waiting to be stored: `events`, `bytes`, `oldest_age_seconds`, `dropped_events` |

Under `compatibility`, `optional_methods_missing` and `optional_fields_missing` report known gaps inferred only for exact reviewed builds (`REVIEWED_METHOD_LIMITS` and `REVIEWED_FIELD_LIMITS`), with actionable steps in `optional_method_guidance` and `optional_field_guidance`. Connection-scoped runtime refusals appear separately under `unavailable_optional_methods` and `compatibility.unavailable_optional_fields` and reset on reconnect. The bridge contract covers `12` required and `32` optional client methods (including required `configRequirements/read` with native params `null` at both reviewed pins). Codex `0.167.0` supports `12` required and `30` optional methods (`43/45` representative request samples, because the null-only `configRequirements/read` read has no standalone request-params object) with only `thread/images/read` and `thread/metadata/list` as reviewed missing optional methods, and `15` reviewed missing fields (`account/updated.reason`, `configRequirements/read.requirements.allowLocal`, `configRequirements/read.requirements.allowedModelProviders`, `model/list.modelProvider`, `thread/items/list.data.*.outputDeferred`, `thread/items/list.deferImages`, `thread/items/list.deferOutput`, `thread/items/read.data.*.outputDeferred`, `thread/items/read.deferImages`, `thread/items/read.deferOutput`, `thread/list.currentAccountOnly`, `thread/list.includedThreadIds`, `thread/settings/updated.threadSettings.environments`, `thread/turns/list.data.*.metadata`, and `thread/turns/list.deferImages`). Codex `0.180.0` supports all `12` required and `32` optional methods (`45/45` representative request samples) with no reviewed missing methods or fields. Both pins support scoped `thread/items/read`, `thread/items/list` `cursor.itemId` anchors, notification opt-outs (`capabilities.optOutNotificationMethods`), and `item/mcpToolCall/progress`. Upgrade to `0.180.0` and run `server.py stop` (with the same `--config` if used) to gain the optional methods and fields absent on `0.167.0`. Configuration-specific limitations remain visible, and project or account checks must never be circumvented.

If a tool needs an optional Codex feature that the installed Codex does not have, it fails with `optional_native_capability_unavailable: METHOD is unavailable in VERSION`, followed by what to do next. Nothing is left half-started. Use another control, or install a tested Codex version and run `server.py stop`.

The protocol checker report adds `checks.optional_fields_missing`, `checks.optional_field_guidance`, `checks.response_contracts` and `checks.unexercised_shapes`. See [optional compatibility checks](development.md#optional-compatibility-checks).

`codex_projects` with `list` shows registered projects (paged with `offset` and `limit`). Both `select` and `create` are deterministic, require an absolute `path`, and take no operation key. `select` registers an existing directory, while `create` makes an ordinary directory if it is missing and also accepts an existing folder. It does not clone repositories, run `git init`, or install dependencies. Worktrees are made with [`codex_worktrees`](#worktrees). A model listed in the catalog may still be unavailable to your account, and the turn reports that failure.

- `codex_projects {"action":"list"}`
- `codex_projects {"action":"select","path":"/work/repo"}`
- `codex_projects {"action":"create","path":"/work/new"}`

## Tasks

| Tool | Required | Optional (default) | What it does |
|---|---|---|---|
| `codex_start` | `prompt`, `operation_id`, and exactly one of `workdir` or `project_id` | `model`, `effort`, `access` (`read` or `write`, default `write`), `approval_mode` (`inherit`), `collaboration_mode` (`default`), `service_tier`, `name`, [rich input](#rich-input) | Creates a persistent conversation with `read` or `write` project access and starts the first turn. Returns immediately |
| `codex_send` | `task_id`, `prompt`, `operation_id` | `mode` (`follow_up`, `steer` or `delegate`, default `follow_up`), `expected_turn_id`, `contract`, `model`, `effort`, [rich input](#rich-input) | `follow_up` starts a turn on an idle task and refuses `expected_turn_id` and `contract`. `steer` adds input to the running turn, requires `expected_turn_id`, and refuses `model`, `effort`, `output_schema` (including `{}`) and `contract`. `delegate` asks the parent to spawn or control native subagents (optional `expected_turn_id` only when steering an active turn, optional `contract`), and refuses `model`, `effort`, `output_schema`, `images`, `context_files` and `skills` |
| `codex_interrupt` | `task_id`, `expected_turn_id`, `operation_id` | none | Asks Codex to stop the turn. Poll until the status is `interrupted` |
| `codex_resume` | `task_id`, `operation_id` | none | Reloads a saved conversation after a restart. Never replays a prompt |
| `codex_list` | Exactly one of `workdir` or `project_id` when `source: "native"` | `source` (`bridge` default, or `native` on `full` only), `view` (`default` or `compact`, `bridge` only), `archived` (`false`, `native` only), `cursor`, `limit` (`50`, `1–200`) | With `source: "bridge"` (default), lists registered tasks newest first (`source: "bridge"`, `tasks[].id` is a bridge `task_id`, `next_cursor`). With `source: "native"` (`full` only), passively lists native root sessions without registering an owner or project (`source: "native"`, `sessions[].id` and `sessions[].thread_id` match the same native root id, `next_cursor`) |
| `codex_get` | `task_id` | `view` (`default`, `compact`, `reconciliation` or `permissions`), `offset`, `limit`, `requests_cursor`, `requests_limit` (50), `subagents_offset` (0), `subagents_limit` (50), `claims_offset` (0), `claims_limit` (100) | Task snapshots (`default` and `compact`), inbox/claims/subagents paging, `reconciliation` report and `permissions` receipts. For turn results, artifacts and the latest native diff, use `codex_evidence` |
| `codex_evidence` | `task_id`, `view` (`result`, `artifact` or `diff`), plus `artifact_id` for `artifact` | `turn_id` (`result`), `result_id` (`result`), `offset`, `limit` (`result` default 50 max 200 records, `artifact` default 65536 max 262144 bytes) | Reads turn results/commands/changed items (`view: "result"`), captured or live-file byte slices (`view: "artifact"`), and the latest reported native turn diff and files (`view: "diff"`, with `diff_turn_id`). Follow returned profile-aware links instead of guessing an operation |

`summary` is the latest agent message written by Codex and can be an interim message while work is running. After a disconnect, `codex_resume` sets `summary` to the latest agent message of the turn in the order of Codex's saved history (using the server's journal copy when it holds richer text for that same message). Reading Codex's history during recovery stays within the existing 5-second limit: the first 100 items of the turn in order, plus up to two pages of 100 items from the newest end for longer turns. A command's exit code 0 does not by itself prove that all requested tests passed; read the output and the final report.

On MCP `2026-07-28`, the default `--task-mode auto` may return a Tasks handle on eligible turn-starting calls, and some clients wait for terminal output before returning control. Use `python3 server.py serve --task-mode acknowledgment` for interactive delegation when the calling agent must receive the ordinary bridge record with `id` and answer `ask_parent` itself. That option affects new admissions only, and existing Tasks handles still work. See [MCP 2026-07-28 and Tasks](#mcp-2026-07-28-and-tasks).

**`codex_list` paging.** Canonical `codex_list` uses `next_cursor` as `cursor` and neither accepts nor returns numeric scan offsets. Pass `next_cursor` back as `cursor` unchanged for the same query until it is `null`, even if an intermediate page is empty. If the project, connection or scope changes, follow the restart guidance. For `source: "bridge"`, each signed `page:` scan token (up to 2,048 characters) binds to the database identity, retention epoch, `rowid-desc` order, and `view`. For `source: "native"` (`full` only), pass the opaque native continuation back unchanged for the same query. Changing `view`, advancing the retention epoch during maintenance (`VACUUM`), or sending an invalid token fails with `cursor_expired`. New tasks inserted above the watermark do not shift active pages, deletions leave tombstones so positions remain stable, and project and protected-path access is rechecked on every page. Non-scan offsets (`event_offset`, `codex_get` `subagents_offset`, `claims_offset` and `permissions` `offset`, `codex_projects` `offset`, `codex_evidence` record/byte `offset`, `codex_requests` `view: "details"` `offset`, `codex_worktrees` `inspect` `offset`, and `codex_plans` `list` `offset`) remain available.

**Steering (`codex_send` with `mode: "steer"`).** Pass the running turn's ID as `expected_turn_id`. Without it, the call fails with `stale_turn` (`Steering requires the current active expected_turn_id`). For new calls, `mode: "steer"` refuses `model`, `effort`, and `output_schema` (including `{}`) with `state_conflict` (`Change model/effort on a follow-up turn, not during steering`), and `mode: "follow_up"` refuses `expected_turn_id` with `invalid_arguments` (`codex_send mode=follow_up: argument expected_turn_id does not apply`). Already stored outcomes keep the historical matching path, recognizing earlier ignored fields including `{}` on `steer` and redundant `expected_turn_id` on `follow_up`.

**Delegation (`codex_send` with `mode: "delegate"`).** Asks the parent task to spawn or control its own native subagents (the parent decides whether to spawn them, so child creation is not guaranteed). Confirm existing children with `codex_subagents`. Supply `expected_turn_id` if and only if steering an active parent turn, and attach an optional typed `contract` as guidance only. Unlike `follow_up` and `steer`, `mode: "delegate"` refuses `model`, `effort`, `output_schema`, `images`, `context_files` and `skills`.

**`codex_get` views and paging.** `default` and `compact` read the task snapshot (see [Compact view](#compact-view)). `permissions` returns `decision_receipts`, `permission_view` and `receipts_next_offset` (`offset` and `limit` count records, default 50, at most 200). `reconciliation` reads the [recovery report](#the-reconciliation-report). Pending requests, children and project reservations have their own paging controls, `requests_cursor` / `requests_limit`, `subagents_offset` / `subagents_limit` and `claims_offset` / `claims_limit`, continued with `pending_requests_next_cursor`, `subagents_next_offset` and `workspace_claims_next_offset`. Turn results, artifacts and the latest native diff live on `codex_evidence`.

### Fields in a task record

| Field | Meaning |
|---|---|
| `turn_id`, `turn_status` | The latest turn and its state in Codex: `inProgress`, `completed`, `failed`, `interrupted`, or `null` if no turn is known |
| `summary`, `files`, `commands`, `plan`, `diff`, `error` | Results of the current turn only. They are cleared when a new turn begins |
| `diff_turn_id` | The turn that the stored diff belongs to |
| `active_settings` | Settings changed for the running turn only, with the `turn_id` they apply to. Empty again on the next turn |
| `usage`, `usage_scope` | Token usage. `usage_scope` is `"cumulative"`: the numbers cover the whole conversation, not one turn |
| `evidence_complete`, `evidence_gaps` | `false` with a list of reasons, such as `["recovery"]` or `["command_limit"]`, when the files, commands or diff may be incomplete, for example after a restart |
| `workspace_reserved`, `workspace_claims` | Whether this task family still reserves its project, and why. See [Why a project stays busy](#why-a-project-stays-busy) |
| `background_observation` | What Codex last reported about the task's background terminals: whether any were `active`, and a short preview of their commands with secrets removed |
| `process_state` | Present when work was running at the moment the server lost contact with Codex. See [After a restart or an update](#after-a-restart-or-an-update). On Linux it also carries `os_process_check`, the latest count of [leftover processes](#leftover-processes-on-linux), and can then appear without any warning |
| `process_scan` | For a task taken over from an older database: whether its last turn was checked for unfinished commands (`complete`) and how many were found (`unfinished`). A scan that could not finish keeps the project reserved |
| `revision` | A counter that increases every time the record changes |

### Turn results and artifacts

`codex_evidence` requires an explicit `view` (`result`, `artifact` or `diff`). Omitting `view` fails with `invalid_arguments` (`codex_evidence: argument view is required`). With `view: "result"`, it returns what is known about one turn as a single record, with the source of each item. Use it for a final report to keep facts grounded in recorded evidence.

```json
{"task_id": "TASK", "view": "result"}
```

Without `turn_id` or `result_id`, the latest turn is used. A pinned `result_id` resumes the same revision even after another turn, and if `turn_id` is also supplied, both must match. The record is returned in `result`:

| Field | Meaning |
|---|---|
| `result_id`, `revision`, `sha256` | Identify this version of the record. A new version is made only when the evidence has changed |
| `turn_id`, `status` | The turn and its state |
| `agent_claims` | What Codex said it did. A claim is not proof |
| `observed_commands` | The commands Codex reported, with their exit codes |
| `reported_changes` | The file changes Codex reported |
| `artifacts` | References to large content and to changed files |
| `limitations` | Notes on what the record cannot show |
| `evidence_completeness` | `complete`, and the `gaps` when something is missing |
| `counts`, `next_offset` | Totals, and where the next page starts |

Each observed item has a `source` with the sequence number of the journal event it was taken from. The lists are paged together with `offset` and `limit`, which count **records** (50 by default, 200 at most). Bind continuations to `task_id`, `turn_id` and the returned `result_id` with the next `offset` to stay on the same revision. Never assume complete evidence always exists.

A successful `view: "result"` read, including a pinned historical `result_id` or `turn_id` read, never starts a new turn, but it can schedule a [family soft-budget check](#family-usage-and-budgets) and returns `family_usage` and `budget_stop` alongside `result`. If a soft budget is active and crossed, running turns across the whole family (not only the turn being read) can receive cooperative interrupts. Check `family_usage`, `budget`, and `budget_stop` in `codex_get` before assuming family work is still running or finished. Artifact paging (`view: "artifact"`) does not itself schedule this result-view check.

**Terminal summaries and immutability.** Interim progress or commentary messages are never treated as final answers. A live completion whose items hold only interim commentary with no final answer, as well as a missed completion without verified final text, can yield `summary_status: "unavailable"`, an empty `summary`, the `summary_may_be_stale` gap, `evidence_complete: false`, and scoped `codex_history` guidance. A missing summary does not mean the action failed, so read `status` and the scoped native history separately. Published terminal records and their `terminal_preview` stay immutable once saved.

**Artifacts (`view: "artifact"`).** Content larger than 16 KiB is not put into the record. The record holds a reference instead with `artifact_id`, `kind`, `sha256`, `size_bytes` and, for a file, its relative `path`. Read the content with an explicit `view`:

```json
{"task_id": "TASK", "view": "artifact", "artifact_id": "ARTIFACT", "offset": 0}
```

The result has an `artifact` object with `data` (base64), `sha256`, `size_bytes` and `next_offset`. Call again with `offset` set to `next_offset` until it is `null`. Here `offset` and `limit` count **bytes** (65,536 by default, 262,144 at most). Reassemble decoded bytes from all pages and verify SHA-256 before decoding text or JSON. Without `artifact_id`, the call fails with `invalid_arguments` (`codex_evidence view=artifact: argument artifact_id is required`). An out-of-bounds `limit` on `view: "result"` (above 200) or `view: "artifact"` (above 262,144) returns `invalid_arguments` (`arguments.limit: number outside bounds`).

**Latest native diff (`view: "diff"`).** Pass explicit `view: "diff"` to read the diff and reported files for the latest native turn only, tagged with `diff_turn_id` and returned with `view: "diff"`:

```json
{"task_id": "TASK", "view": "diff"}
```

This is not an independent Git diff or audit, and a diff from an earlier turn is never shown as the current one. For older reported changes, read pinned turn results via `view: "result"` with `turn_id`. Use `codex_history` for the native transcript and `codex_events` for live changes. Supplying `offset` with `view: "diff"` fails with `invalid_arguments` (`codex_evidence view=diff: argument offset does not apply`).

Follow returned profile-aware links instead of guessing an operation.

For a `captured` artifact, the first read checks the full size and SHA-256 once and later pages come from that checked copy in the broker's memory, so reading a large artifact page by page is fast. Live files (`live_file`) are still re-read and checked on every page, and reading an artifact of another task or one removed by task deletion or cleanup still fails with `artifact_not_found` (`Artifact is not retained for this task`).

| Kind | Meaning |
|---|---|
| `captured` | Bytes saved when the turn finished. They never change |
| `live_file` | A changed file that is read from the project and checked on every page when you ask for it. If the file has changed since the turn, the call fails with `artifact_version_mismatch` and returns nothing, so you never get different content under the same reference |

- Only files that Codex reported changing in that task can become artifacts. There is no argument for a file path.
- Text is redacted like every other result (valid UTF-8 text, and JSON text field by field). Content that is not valid UTF-8 (such as an image or another binary file) is stored and returned byte for byte without redaction, with `content_redacted` set to `false`. `content_redacted` tells you when text was redacted, and `sha256` is the hash of the bytes you receive.
- One artifact holds at most 32 MiB. Larger content is marked `content_omitted: true`, and the record is marked incomplete.
- For a turn that finished before the update to 0.2.0, the record is built the first time you ask for it. It is marked incomplete with the gap `historical_evidence`, and no file content is captured for it.
- After old data has been [cleaned up](installation.md#backing-up-and-cleaning-up), a result can be gone. The call then fails with `result_expired`.

### The reconciliation report

After a restart, a lost reply or an `uncertain` status, the question is always the same: what was asked for, what really happened, and what is unknown? `codex_resume` now answers it. Its result has a `reconciliation` report, and `codex_get` with `view: "reconciliation"` returns the last saved report again without contacting Codex.

```json
{"task_id": "TASK", "view": "reconciliation"}
```

| Field | Meaning |
|---|---|
| `native` | What Codex itself reported when it was last asked: the state of the conversation, the latest turn, the goal, the queue and background terminals. `background_terminals` is `null` and `background_terminals_checked` is `false` when the terminals could not be checked, for example for commands started before a restart. `current_backend_background_terminals` counts only what the Codex process running now has started |
| `operations` | The recent calls that changed something, at most 20. Each has `requested`, an `acknowledgement` (`acknowledged`, `pending`, `unknown`, `rejected` or `failed`) and `effect_observed`. When an effect was observed, `effect_source` says where: `native_queue` (the instruction is in Codex's queue) or `turn_record` (the call is linked to a turn that Codex reported; `effect_turn_status` gives that turn's status) |
| `os_process_check` | On Linux: how many [leftover processes](#leftover-processes-on-linux) the server sees in the project right now (`processes_total`, up to ten `pids`). `next_steps` then has an entry with `action: "stop_processes"` |
| `rebuilt` | What `codex_resume` filled in again from Codex's history, such as the list of commands |
| `projection_sources` | Where each restored part came from: the server's own journal or Codex's history. `projection_sources.summary` (also `reconciliation.projection_sources.summary`) reports `source` (`journal` or `native_history`), `event_seq` and `turn_id` (plus `method` for journal entries) |
| `unknown` | What could not be established, for example `operation_acknowledgement_unknown`, `journal_native_disagreement`, `native_projection_incomplete` (command and file lists may be incomplete, even when the final answer is confirmed), or `summary_may_be_stale` (recovery could not confirm that `summary` is the latest message, for example because Codex's history could not be read or a long turn's history could not be read completely) |
| `next_steps` | What is safe to do now, each as a ready-made tool call with a reason |
| `report_stale` | `true` when the task has changed since the report was made. Call `codex_resume` for a fresh one |

Read it this way:

- An acknowledgement means that Codex accepted the call. It does not mean that the work was done; `acknowledgement_proves_completion` is always `false`.
- Nothing is ever repeated for you. `automatic_retry` and `replay_permitted` are always `false`. If an operation is `unknown`, check the task and send new work with a new operation key.
- `effect_observed: false` means that no link between the call and a result could be established. It does not mean that nothing happened.
- When the journal and Codex's history disagree, both are kept and the disagreement is listed under `unknown`. A missing diff is not invented.
- Very large stored arguments or results are left out of the report (`requested_omitted`, `cached_result_omitted`), and `unknown` then contains `operation_record_budget`.

**Exact-turn execution recovery (`reconciliation.execution_recovery`).** `codex_resume` and `codex_get` (`view: "reconciliation"`) include `reconciliation.execution_recovery` with `checked`, `unresolved`, `history_has_more`, per-turn outcomes, `source` (`native_history`), and `next_steps`. When a bound turn A was missed after turn B started or completed, never infer A from B. Each explicit pass checks up to 5 pages of 100 headers (re-reading a page to verify error text also draws from that budget), and any saved checkpoint stays private inside the broker rather than becoming a public cursor. A previously seen turn can stay unresolved while scanning continues, because duplicate identity or lineage ambiguity cannot be ruled out across scans. `history_has_more` indicates that another explicit pass can continue, `history_window_incomplete` means the bounded window ended before settlement or error verification finished, and `ambiguous_turn` means duplicate identity, hidden data, head mismatch, or lineage ambiguity blocked safe settlement. Recovery never replays the original action. A nonterminal `tasks/get` for unresolved A exposes `_meta["codex-local-mcp/recovery"]` and `statusMessage`. Inspect exact scoped `codex_history` (`kind: "turns"`, following `nextCursor`, then that turn's `items_read`), and run another verified `codex_resume` with a fresh `operation_id` to advance recovery or restart from the newest page after an owner, connection, head, authority, or retention-epoch change. When A settles but a newer active B is not visible in saved history, or when a bound terminal head has insufficient or ambiguous history, `codex_resume` may still return `state_conflict` with `execution_recovery` details and keep existing workspace claims until the head is verified. Other independently verified older turns may settle after a complete scan. A live completion containing only interim commentary with no final answer, as well as a missed completion without verified final text, can yield an empty `summary`, `summary_status: "unavailable"`, `evidence_complete: false`, the `summary_may_be_stale` gap, and scoped `codex_history` items guidance without implying that the action failed. Published terminal records stay immutable across restarts, and idle recovered tasks become eligible for operator `prune` only once the terminal turn ledger matches and all other retention protections clear.

## Progress and history

| Tool | Required | Optional (default) | Returns |
|---|---|---|---|
| `codex_events` | none | `task_id`, `after` (0), `limit` (100), `wait_seconds` (0, max 25), `view` (`default`, `compact` or `outcome`), `task_ids`, `cursors`, `tasks_cursor`, `include_descendants` (true), `requests_cursor`, `requests_limit` (50), `event_seq`, `event_offset` | Journal events after the cursor, the next `cursor`, `has_more`, and the current pending requests |
| `codex_history` | `task_id` | `kind` (`turns` or `items`, default `turns`), `cursor`, `limit` (50), `turn_id` | Codex's persisted history across both profiles (`full` and `core`) with the same input names and an opaque scoped `cursor`. `kind: "turns"` lists turn summaries and rejects `turn_id`. `kind: "items"` reads items for a selected native `turn_id` (or reuses `items_read`), subject to `16 KiB` listing previews, redaction, omissions, and build capabilities |

For the latest native turn diff and reported files, use `codex_evidence` with `view: "diff"` (including `diff_turn_id`).

**Saved history workflow (`codex_history`).** Available under both profiles (`full` and `core`) with the same input names and a new opaque scoped `cursor`. Start by listing turn summaries without a cursor.

```json
{"task_id": "TASK", "kind": "turns", "limit": 5}
```

Reuse each visible owned turn row's returned `items_read` argument object verbatim, or call `codex_history` with `kind: "items"` and the row's native `id` as `turn_id` (manual `turn_id` selection uses a bounded search of 5 header pages of 100). Hidden turns can return only `id` and `limitation`. Visible turn rows keep native `id`, preserve optional native `rootTurnId` when present, and add a computed `logical_turn_id` (the inclusive history-only revert root). Keep explicit revert previewed through turn rows and never automatically invoke a mutation. Inherited turns omit `items_read` because item details live on the original task. For active step evidence, keep polling `codex_events` and `codex_get`, and nothing is replayed automatically.

Apply returned `items_read`, `read`, `after`, `images[].read`, and `metadata.next` argument objects verbatim to `codex_history`, and pass each opaque `nextCursor` back as `cursor` under the same `task_id`, `kind`, and `turn_id` until `nextCursor` is `null`. Never forge tokens or transfer cursors across tasks or sessions. Restart `codex_history` without `cursor` after any scope, connection, or build change.

| `source` | What it returns and limitations |
|---|---|
| `turns` | Persisted turn summaries. Hidden turns return only `id` and `limitation`, while visible rows add computed `logical_turn_id` (distinct from optional native `rootTurnId`). Visible owned rows include `itemsView: "summary"`, `items_read`, and `metadata` (or `metadata: null` with a limitation requiring `items_read`) |
| `items` | Saved items for one turn (or across turns when `turn_id` is omitted, where deferred output is not requested), including `read`, optional `after`, and `images[].read` when targeted reads are supported |
| `item` | One targeted item from `thread/items/read`, returned inline within `16 KiB` or as redacted JSON character chunks |
| `image` | One saved PNG, JPEG, WebP, or GIF image (up to `8 MiB`) returned as base64 chunks with `mime_type`, `offset_unit: "bytes"`, `total_bytes`, `sha256`, `index`, and `next_offset` |
| `metadata` | Paged metadata rows from `thread/metadata/list` (`limit` up to `128`), truncating oversized rows back to `type` plus `items_read` |
| `local` | Last observed turn boundary only (`id`, `logical_turn_id`, and `status` from `turn_id` and `turn_status`, with `nextCursor: null`) when `kind: "turns"` has no `cursor` and the task is quarantined or `thread/read` fails compatibility checks. Call `codex_resume` to verify native history |

When a turn row sets `metadata: null`, saved metadata is unavailable and callers must read original items through `items_read`. A complete empty page (`data: []` with `nextCursor: null`, or metadata `complete: true` with `data: []`) can be final. When a `metadata.next` continuation encounters unavailable metadata or `unavailableTurnIds` for the turn, `codex_history` falls back to `source: "items"` from the start of that turn with a `limitation` note and never sends a metadata cursor to original-item reads.

Codex `0.167.0` supports bounded targeted item reads (`thread/items/read`) and item anchors (`cursor.itemId`). Codex `0.180.0` adds image retrieval (`thread/images/read`), metadata (`thread/metadata/list` and `data.*.metadata`), and optional deferrals (`deferImages`, `deferOutput`, and `outputDeferred`) with fallback to inline data when an optional presentation flag is rejected or unavailable. Older builds and inline responses return item data directly. Deferred output is never guaranteed even when methods are supported, and missing or unreturned deferred output fails with `state_conflict` asking you to inspect the source item in Codex.

Keep MCP `2026-07-28` Tasks distinct from native history. An MCP task handle represents one turn polled via `tasks/get` with a bounded terminal summary, while `codex_history` passively reads persisted Codex conversation history across turns, items, images, and metadata.

Explicit JSON recovery pages (`source: "item"`, `format: "json"`, `offset_unit: "characters"`) begin at up to `1,048,576` Unicode characters and may shrink to fit the response budget. Image recovery pages (`source: "image"`, `format: "base64"`, `offset_unit: "bytes"`) carry up to `1,048,576` decoded bytes per chunk and may shrink to fit. Do not assume a fixed chunk length, and follow `nextCursor` until `null`. For chunked text, concatenate `chunk` strings in order before parsing JSON and check `sha256` over the UTF-8 bytes (alongside `total_chars` and `total_bytes`). For chunked images, base64-decode each `chunk` before joining the decoded bytes, then verify `total_bytes`, the stable `sha256` digest, and matching `id`, `turnId`, and `index`. `16 KiB` stays the ordinary per-record listing budget.

Normal listing responses enforce a `16 KiB` budget per record and mark shortened previews with `truncated: true`, `original_bytes`, and `truncated_fields` while keeping routing fields and signed tokens whole (oversized turn-level errors become `Inspect this oversized error in Codex.`, and links alone exceeding the budget fail with `result_too_large`). Saved history returns visible content only. Raw private reasoning (including reasoning tags, encrypted or chain-of-thought markers, and private key headers), hidden, private, internal, or unshown moderated records and fields, credentials, credential-bearing or signed URIs, non-HTTP(S) `url` fields, unsupported item types, arbitrary MCP structured data, tool arguments, and structured `webSearch` `results` are omitted or masked as `[REDACTED]`. Unrelated absolute paths and `..` paths are masked as `[PATH]`, while `/dev/null`, relative paths without `..`, and project-scoped paths remain usable. `mcpToolCall` and `dynamicToolCall` expose visible text only, `collabAgentToolCall` limits `agentsStates` to registered receivers in the same session, project, and task family (up to `32` receivers), and HMAC-SHA256 stamps bind entries (including hidden fields) without exposing plain hashes of hidden fields. Each item returns at most `32` images, hidden `imageRef` entries are dropped, and images up to `8 MiB` whose bytes match recognizable private or credential patterns fail with `state_conflict` without modifying bytes. Where omitted, structured, or sensitive data is needed, inspect the item directly in native Codex. Excluded or private data is never promised, and unavailable, malformed, or changed records fail explicitly without guessing.

**Turns inside a turn.** Codex runs an inline code review as a turn inside the turn that asked for it. The task, its results and artifacts, plan steps and budgets always use the outer turn, so a review counts as one turn and finishes when the outer turn finishes. In `codex_history`, each turn keeps Codex's own `id` and `rootTurnId` and adds `logical_turn_id`: the outer turn's ID when that turn belongs to the same task, otherwise the turn's own `id`. Pass `logical_turn_id` to `codex_revert`.

A subagent's turns also name the parent's turn as their `rootTurnId`. That turn belongs to another conversation, so the subagent's turns count and finish on their own. In one rare case the server cannot tell which turn is the review: a review inside a subagent, where the chain of turns leads back to the parent. The task then stays busy and its project stays reserved, and calls are refused with `Inline review turn identity is unresolved; use codex_resume, then codex_history`. Call `codex_resume`, then read `codex_history`. The server never guesses, and it does not use a timer.

How to use event cursors:

- `after` is exclusive. Process a page before saving its `cursor`. Fetch again immediately while `has_more` is true.
- A cursor from a task-filtered call is not valid for unfiltered calls, and vice versa.
- If old events were [cleaned up](installation.md#backing-up-and-cleaning-up) and your cursor points into the removed range, you first get the events that still exist before it and then the error `cursor_expired`. Its `resume_after` is the cursor to continue from.
- Events include Codex's messages, completed items, command output, file changes, plans, usage, automatic-review results and `bridge/*` lifecycle events. Raw private reasoning is never included.
- Pending requests are part of every page, so missed notifications cannot hide them. At most `requests_limit` are included. If `pending_requests_has_more` is true, call again with `requests_cursor` set to `pending_requests_next_cursor`. Only `codex_events` takes `include_descendants` (`false` with `task_id` for exact scope), and standalone `codex_requests` retains family behavior. Changing `include_descendants` invalidates both embedded `requests_cursor` and returned outcome `cursors` (raising `cursor_expired`), so restart without incompatible cursors.
- If Codex produces output faster than it can be stored, some streamed text and output deltas are skipped, and a `bridge/event_gap` event says how many (`dropped_events`). Approvals, completed items and final results are never skipped. `codex_history` reads Codex's saved history, which can still truncate records at `16 KiB`, redact or omit excluded data, or lack unpersisted output.
- A `bridge/protocol_error` event means that Codex sent a message this version does not understand. The affected task becomes `needs_resume`; call `codex_resume` and check `codex_history` before continuing. An event from a failed recovery check (with `"scope": "task"` and a `recovery` hint such as `Inspect codex_history and retry codex_resume with a new operation_id`) does not change the task's status and keeps every workspace claim unchanged; inspect `codex_history` and retry `codex_resume` with a new `operation_id`.
- An event that is too large for one page arrives in pieces. The page then contains `fragment`, `fragment_complete: false`, `event_seq` and `next_event_offset`. Keep `after` and `event_seq` the same and pass the returned `next_event_offset` as the argument `event_offset`, until `fragment_complete` is `true`. Only then use the new `cursor`. A positive `event_offset` requires a positive `event_seq`.

**Runtime tool progress and notification suppression.** While a verified native `mcpToolCall` item is running in an active turn, Codex may send `item/mcpToolCall/progress` notices. The broker exposes an optional transient `progress_message` in memory only, bound to the verified `thread_id`, `turn_id`, `itemId`, live trust, and account epoch. It never enters the event journal, never acts as a receipt, and never proves completion or approval.

Live `progress_message` appears on ordinary `codex_get` reads (when no operation is running), single-task `codex_events` (`default`, `compact`, and waking `wait_seconds` polls), delivered `codex_events` `view: "outcome"` rows (folding only the live display string into the outcome cursor fingerprint), and working MCP `2026-07-28` `tasks/get` `statusMessage` when thread, turn, and generation match. On legacy stdio `codex_events` calls supplying `_meta.progressToken`, `notifications/progress` tracks that single poll call (`0` before RPC and `1` on return, copying `progress_message` only for one explicit task with no pending requests and no `budget_stop`). Up to `256` items are tracked per turn, completing the latest item reveals the most recent still-running item, completed IDs stay retired for the turn, and turn errors, disconnects, restarts, or trust/epoch revocation clear the display.

Raw tool status text is never echoed or journaled. Only ASCII printable inputs up to `64` characters matching recognized short phases (`checking inputs`, `processing`, `preparing`, `waiting`, `running`), percentages (`0%` to `100%`), or step counts (`N/M`, `N of M`, `step N/M`, `step N of M` with `0 <= N <= M`, `M > 0`, up to four digits) render as bridge-owned text (`MCP tool is <phase>`, `MCP tool reports <N>%`, or `MCP tool reports <N> of <M>`). Everything else falls back to `MCP tool is running`. Keep progress distinct from outcomes (`codex_evidence`), wait states (`waiting` or `input_required`), and live approvals (`codex_requests`, `codex_prompt_human`, `codex_respond`).

During native `initialize`, the bridge requests `capabilities.optOutNotificationMethods` with `item/reasoning/textDelta` and `thread/realtime/outputAudio/delta` only when supported on that binary (retrying once without that field if explicitly refused), rather than assuming every version accepts it. Incoming `item/reasoning/textDelta`, `thread/realtime/outputAudio/delta`, and `codex/event/*` notifications are also dropped locally before adoption, quarantine, or journaling, and transient notices (including `item/mcpToolCall/progress`) are evicted first under buffer backpressure. Lifecycle, approval, proposal, accounting (`thread/tokenUsage/updated`), and public status events remain enabled, and neither `requiredHumanApproval` nor mandatory grant rules are expanded.

### Compact view

`codex_get`, `codex_list` and `codex_events` accept `view: "compact"`. It returns the same facts without the large parts, so routine polling uses much less of the main agent's context.

| Tool | Left out | Added instead |
|---|---|---|
| `codex_get`, `codex_list` | `summary`, `files`, `commands`, `plan`, `diff`, `error`, `usage` | `counts` (the number of `files`, `commands` and `plan` steps), `has_diff`, `has_error` |
| `codex_events` | The body of each event (`data`) | `data_omitted: true`, and `content_bytes` with the size of the stored body |

Status, turn IDs, evidence flags, pending requests, subagents and project reservations are still included. To read what was left out, repeat the call without `view`. Compact `codex_events` cannot be combined with `event_seq` or `event_offset`.

A good pattern is to poll with `view: "compact"` and to read the full record once, when the turn has finished.

### Watching several tasks

`codex_events` with `view: "outcome"` reports what has *changed* for up to 50 tasks in one call, instead of replaying every event. Use it when the main agent supervises several tasks, or when it only needs to know when to look.

```json
{"view": "outcome", "task_ids": ["TASK"], "wait_seconds": 25}
```

The result returns a coalesced state for `task_ids` in `outcomes` (status, turn, counts, whether there is a diff or an error, and whether the evidence is complete), the current `pending_requests`, and opaque `cursors`. Pass `cursors` back unchanged on the next call, separately from the detailed replay with `after`. The call then returns as soon as one of the tasks changes, or after `wait_seconds`:

```json
{"view": "outcome", "task_ids": ["TASK"], "cursors": {"TASK": "CURSOR_FROM_THE_LAST_RESULT"}, "wait_seconds": 25}
```

- Start without `cursors`. The first result describes the current state.
- Without `task_id` and `task_ids`, accessible tasks are reported newest first, up to 50 per page (pages can be shorter than the limit or size-bounded under 2 MiB). Canonical global `codex_events` `view: "outcome"` uses `tasks_next_cursor` as `tasks_cursor` (up to 2,048 characters) until `null` and neither accepts nor returns numeric `tasks_offset` or `tasks_next_offset`. Keep `tasks_cursor` separate from per-task `cursors`, pending-request continuation (`requests_cursor` set to `pending_requests_next_cursor`), and detailed journal or fragment replay (`after`, `event_seq`, `event_offset`, where journal fragment `event_offset` remains available). Accumulate returned per-task `cursors` by task ID across all pages for the next sweep (the final page alone omits earlier tasks). Normally later windows echo saved cursors forward without acknowledging changes. When a global scan receives more than `512` cursor entries, a key longer than `2,048` characters, or a reply that would exceed the `2 MiB` budget, it sets `cursors_partial: true` with `cursor_guidance` and returns only the cursors for tasks delivered on that page. Global `tasks_cursor` is a signed `page:` token bound to the database identity, retention epoch, `rowid-desc` order, and `include_descendants` scope. Passing it with explicit `task_id`/`task_ids`, changing scope, or advancing the retention epoch during maintenance fails with `cursor_expired`. Inserts newer than the watermark do not shift active global pages, deletions leave tombstones, and project and protected-path access is rechecked on every page for both tasks and pending requests. Only global discovery filters inaccessible projects, while explicit `task_id` or `task_ids` calls still fail. In outcome mode, `pending_requests_next_cursor` is likewise bound to database identity, retention epoch, request epoch, task scope, and `include_descendants`. Exact outcomes (`include_descendants: false`) may still report changes to family claims or usage.
- **Large repeated sweeps (1 MiB stdio frame limit).** At scales such as `10,000` tasks, never submit one huge `cursors` map over stdio. Keep a local by-task cursor map and merge only delivered cursors by task ID, leaving previously saved entries untouched even when a response returns empty `outcomes`. For repeatable sweeps, enumerate `codex_list` with `view: "compact"` and `limit` at most `50`, advancing `next_cursor` as `cursor`, and skip empty `codex_list` pages (never send `task_ids: []`). For each non-empty window, call `codex_events` with `view: "outcome"`, explicit `task_ids`, and only the applicable saved `cursors` for those IDs (never pass a global `tasks_cursor` with explicit `task_ids`). Within each batch, advance `requests_cursor` whenever `pending_requests_has_more` is `true`, retain the last non-null `pending_requests_next_cursor` while draining additional changes, deduplicate pending requests by ID within and across windows (ancestor and descendant tasks can overlap), end the batch when `has_more` is `false` even if pending requests remain unresolved, and reset `requests_cursor` for each new batch.
- `result_ref` in an entry is the ready-made `codex_evidence` (`view: "result"`) call that returns the [turn result](#turn-results-and-artifacts). Follow the returned profile-aware link instead of guessing an operation.
- `suggested_wait_seconds` tells you how long to wait before the next call: 0 while a request is pending, 1 while a task is running, otherwise 5.
- Streamed text and command output do not count as a change. They are still available through the normal event replay, which keeps its own numeric `after` cursor (and journal fragments keep `event_seq` and `event_offset`). In `view: "outcome"`, omit `after`, `event_seq`, and `event_offset` entirely even when zero.
- **Bridge continuation projection (`next_reads`).** Certain completed canonical pages may include an optional `next_reads` array of `{tool, arguments, unit}` entries (`unit` is `cursor`, `records`, `sequence`, `characters`, `bytes`, or `outcome`). Discovery declares that compact `next_reads` property (required `tool`, `arguments`, and `unit`) on paging tools, some mutation snapshots may also return checked links, and all links pass full targeted type, target, scope, and selector validation before emission. A returned entry does not itself authorize a call or make every continuation passive (`codex_subagents` `refresh: true` may adopt or resume children, `codex_worktrees` `action: "inspect"` may reconcile local state, and `codex_evidence` `view: "result"` can trigger budget accounting), while passive proposal reading still grants nothing. Keep the original scope, effect, and authorization, never continue an effect the caller did not authorize, check and run only exact returned arguments without editing opaque tokens, offsets, pinned `turn_id` or `result_id`, page scope, or defaults, and keep independent continuations separate (`codex_events` `view: "outcome"` omits `next_reads` when `cursors_partial: true`). When `continuation_warning` appears on an incomplete page (including old stored task snapshots missing a consumed cursor), make no empty guesses and perform no blind or unsafe retry.
- A cursor also covers the project reservations of the task's family. When a claim of the task or of a related task is added, changed or released, the next call returns at once.
- An outcome cursor belongs to one task, one `include_descendants` scope and one database. After a [cleanup](installation.md#backing-up-and-cleaning-up), on another task or after changing `include_descendants`, the call fails with `cursor_expired`. Restart without incompatible outcome cursors or `requests_cursor`.

## Questions and approvals

| Tool | Required | Optional (default) | What it does |
|---|---|---|---|
| `codex_requests` | none (for `view: "list"`), `pending_request_id` (for `view: "details"`) | `view` (`list` or `details`, default `list`), `task_id`, `cursor`, `limit` (50 for `list`, 65536 max 262144 for `details`), `offset` (default `0` for `details`) | Without `view` (or `view: "list"`), lists pending questions and approvals including subagents (`requests`, `next_cursor`, `has_more`, `total`) with ready-made `detail_tool` and `detail_arguments` links (`view: "details"` and `pending_request_id`). With `view: "details"` and `pending_request_id`, reads a full pending proposal passively even with forms enabled or `offset` omitted. See [Large requests](#large-requests) |
| `codex_prompt_human` | `pending_request_id` | none | Asks a human in a trusted client to decide an existing pending request. Takes no interactive answer, `offset`, caller `mode` or authority fields. Without client form support, leaves the request `pending` for `server.py review PENDING_ID` or denial via `codex_respond` |
| `codex_respond` | `pending_request_id`, `response` | `proposal_hash` | Sends a validated answer to a pending guidance or review request. `response` must match the request kind, and no answer form grants authority. See [response formats](#response-formats-for-codex_respond). `proposal_hash` is needed only to accept a file approval |

In `codex_requests` (`view: "details"`), `codex_prompt_human` and `codex_respond`, pass the pending request's ID from `codex_requests`, `codex_events`, or `codex_status` as `pending_request_id`. Current `0.6.0` `full` and `core` profiles reject `request_id` as an input field (see [Migrating pinned 0.4.0 allowlists](#migrating-pinned-040-allowlists)). Each pending request also carries `pending_request_id` (the same value as `id`), `content_redacted` and `redaction_count`. `content_redacted: true` means that the server replaced something that looked like a credential with `[REDACTED]` before showing the request, and `redaction_count` says how many values were replaced. Persisted values and the request that Codex acts on are not rewritten.

### What a request would allow, and who decided

Every pending request carries a `permission_summary`, and its full form (through `codex_requests` with `view: "details"`) a `permission_view`. They state in normalized form what the request asks for:

| Field | Meaning |
|---|---|
| `sources`, `destinations`, `filesystem` | The paths involved, each with the path as requested, the resolved path (`normalized`) and `in_project` |
| `network` | Whether network access is requested, and for which host: `scope` is `none`, `all_hosts` or `specified_host` |
| `scope` | How long the permission would last. Only single requests and single turns exist; `session_grant` is always `false` |
| `requested_cwd`, `cwd` | For a command: the folder it asked to run in, and that folder resolved (`null` if it cannot be resolved) |
| `scope_verified`, `unknown` | Whether the server could confirm the conversation's project, and anything it could not interpret. A command folder that cannot be resolved or lies outside the project is listed as `command_cwd_unresolved` or `command_cwd_outside_project`, and `scope_verified` is then `false` |

This is an explanation. It grants nothing, and Codex still enforces its own rules.

`codex_get` with `view: "permissions"` returns `decision_receipts`, `permission_view` and `receipts_next_offset` (`offset` and `limit` count records: default 50, at most 200). Directly under `permission_view`, it separates three views of the task's settings alongside `current_turn_overrides` (applied only when `turn_id` matches the active turn):

| Field under `permission_view` | Meaning |
|---|---|
| `requested` | Values explicitly requested for the task (`requested_source` reports `recorded_input` or `stored_projection`). `approval_mode` may be `inherit` and optional fields may be `null` |
| `inherited` | Effective values filled in for fields left `null` or `approval_mode` set to `inherit` (`inherited_from_task_id` names the parent task for subagents) |
| `effective` | Active or enforced values for `access`, `approval_mode`, `model`, `effort`, `collaboration_mode`, and `service_tier`, plus `approvals_reviewer`, `permission_profile`, `approval_policy`, and `cwd` |
| `effective.verified` | `true` only while the project exists, the thread holds live trust on the current Codex connection and invalidation revision, the task is loaded and neither deleted, archived nor quarantined, and the recognized reviewer matches `approval_mode` |
| `effective.turn_verified` | Present only while status is `running`, `waiting`, or `interrupting`. `true` only when `effective.verified` is `true` and the active turn has proved model, effort, service tier, and reviewer evidence |
| `effective.thread_defaults` | Present only while status is `running`, `waiting`, or `interrupting` and `effective.turn_verified` is `false`. Lists fields known only as thread defaults (`approval_mode` and `approvals_reviewer`, plus `model`, `effort`, and `service_tier` when the active turn model scope is also unproved) |

`unknown` and `scope_verified` appear only on a pending proposal's separate permission view (for example through `codex_requests` with `view: "details"`), not on `codex_get` with `view: "permissions"`. On a pending proposal, an unverified thread adds `native_thread_unverified` to `unknown` and sets `scope_verified` to `false`. An unknown native reviewer value (anything other than `user`, `auto_review`, or legacy `guardian_subagent`) or a wrong native thread, session, parent, root, or fork identity has no authority and cannot be trusted.

```json
{"task_id": "TASK", "view": "permissions"}
```

A receipt is written for every answer to a request. It records the request, the hash of the proposal that was decided on, the decision, the time, and `decision_source`:

| `decision_source` | Who decided |
|---|---|
| `host_elicitation` | A person, in the client's prompt |
| `local_terminal` | A person, with `server.py review` |
| `operator_relay` | The main agent, because `approval_relay` is enabled |
| `main_agent_denial` | The main agent denied the request |
| `main_agent` | The main agent answered a question addressed to it |
| `codex_reviewer` | Codex's own reviewer (*Approve for me*) |
| `human` | A person, through a client that does not say which way |

A receipt contains no answer text and no file content. It applies to that one request and cannot be reused. `delivery` is `sent` when the answer was written to Codex, which is not proof that Codex applied it. `codex_respond` returns the receipt of its own call.

**File changes with hidden values.** When something in a patch looked like a credential, the copy shown for review has `[REDACTED]` in its place, and the request is marked with `content_redacted`, `person_review_required: true` and a `review_warning`. Such a patch can be accepted only by a person, in the client's prompt or with `server.py review`. Both show the warning and the number of hidden values. The main agent cannot accept it, even with `approval_relay` enabled; the call fails with `person_review_required`. It can still deny it.

Positive approvals need the human prompt, the terminal (`server.py review PENDING_ID`) or the operator setting `approval_relay = true`. Denials and answers to `parent_question` can always be sent by the main agent. The bridge does not advertise experimental `requiredHumanApproval`. Managed `humanCommand` checkpoints require a supporting native client and cannot use automatic review, `approval_relay`, saved grants or ordinary forms. For command approvals involving network destinations, `review_warning` appears on passive details and summaries, matching the human form and terminal notice, preserving the requested host and protocol without inventing a port. Prewrite network approvals bind the exact displayed destination at send. A single decision may release several queued connections to that destination, never acts as a session grant, never treats a missing command or showing a prompt as consent, grants nothing on denial, and requires a reviewed human decision or explicitly enabled `approval_relay` where applicable. See [approvals](security.md#approvals).

### Large requests

A small request is returned in full. A request larger than 4 KiB, such as a big patch, is returned as a summary: its ID, kind, sizes, a 512-character `preview`, `details_truncated: true` and, for file approvals, `proposal_revision` and `proposal_hash`.

`codex_requests` with `view: "details"` reads an existing pending approval proposal passively, `codex_prompt_human` requests a human decision in a trusted client, and `codex_review` starts a separate native code review.

- **Read details passively (`codex_requests` `view: "details"`).** Call `codex_requests {"view":"details","pending_request_id":"R"}`. `offset` defaults to `0`, and this route never prompts even when `offset` is omitted and the client supports forms. A `details` call cannot answer a prompt. Pages return up to `limit` characters (default 65,536, max 262,144) with `detail`, `next_offset`, `detail_total_chars`, `detail_sha256`, and `detail_complete`. Follow `next_offset` to `null`, join `detail` pieces in order, and verify `detail_total_chars` and UTF-8 SHA-256 against `detail_sha256`. `detail_complete` is `true` only when one page holds the whole request, so never wait for it on longer ones. Pending task summaries expose ready-made `detail_tool` and `detail_arguments` links (`view: "details"` and `pending_request_id`), and canonical `details` omits `detail_arguments` on the final page when `next_offset` is `null` so it never disguises a restart as a continuation. For verified pending summaries on canonical profiles, the bridge also adds `response_tool` (`codex_respond`) and a kind-matched `response_template` with deliberately invalid blank placeholders (`{"text": ""}` for `parent_question`, `{"decision": null}` for approvals with a `proposal_hash` placeholder on `file_approval`, `{"permissions": "<requested subset or {}>", "scope": "turn"}` for `permissions`, `{"answers": {"<each question ID>": {"answers": []}}}` for `user_input`, and `{"action": null, "content": {}}` for `elicitation`). Those templates never grant acceptance or authority and never copy live proposal or form values, and an explicitly unverified permission scope (`scope_verified` `false`) suppresses `response_tool` and `response_template` while passive `detail_tool` and `detail_arguments` remain accessible. Legacy client references stay explicitly passive, matching previous values and exposing additive safe `detail_arguments` when available.
- **Human review (`codex_prompt_human`).** Call `codex_prompt_human {"pending_request_id":"R"}`. It accepts no interactive answer, `offset`, caller `mode` or authority fields. Only `2025-06-18` and `2025-11-25` legacy clients with form support show an `elicitation/create` form, while earlier clients leave `pending`. MCP `2026-07-28` clients with form support receive `resultType` `"input_required"` with issued state. Approvals require a human decision or `approval_relay`, with no bypass or replay. Without form support, the request stays `pending` for `server.py review PENDING_ID` or denial via `codex_respond`.

The human prompt and the terminal review always load and verify the complete request first. If that check fails during a human review, acceptance is refused with `invalid_response` (`Request detail integrity check failed; acceptance is disabled`). If the request is too large to show in the client's prompt, the prompt offers no way to accept, and the request must be reviewed in a terminal.

## Settings and subagents

| Tool | Required | Optional (default) | What it does |
|---|---|---|---|
| `codex_settings` | `task_id`, plus `operation_id` for changes | `scope` (`get`, `next`, `current`), `expected_turn_id`, `model`, `effort`, `approval_mode` (`ask`/`approve_for_me`), `collaboration_mode` (`default`/`plan`), `service_tier`, `access` (`read`/`write`), `budget` | Reads or changes settings (`model`, `effort` and `service_tier` come from `codex_options` `kind: "models"`). `current` applies to the running turn only (needs `expected_turn_id`) and cannot change access, collaboration mode or budget; `next` applies to future turns. Existing pending approvals keep their reviewer. `budget` sets the [family budget](#family-usage-and-budgets) (root task, `scope: "next"`) and applies at once |
| `codex_send` (`mode: "delegate"`) | `task_id`, `prompt`, `operation_id` | `expected_turn_id` (only when steering an active parent turn, refused with `stale_turn` if that turn has ended), `contract` (guidance only, no authority, optional `ttl_seconds` from `60` to `604800`) | Asks the parent to spawn or control its native subagents. The parent decides whether to use them, so child creation is not guaranteed. Confirm existing children with `codex_subagents`. Rejects `model`, `effort`, `output_schema`, `images`, `context_files` and `skills`. See [structured questions and delegation contracts](#structured-questions-and-delegation-contracts) |
| `codex_subagents` | `task_id` | `cursor` (leave out on the first call), `limit` (50, 1–200), `refresh` (true), `archived` (false) | Discovers and lists verified native descendants of the parent task. Returns `subagents`, `nextCursor`, `next_steps`, `refresh`, `discovery_complete`, and `note` |

**Paging `codex_subagents`** uses one opaque cursor until `nextCursor` is `null` (or follow `next_steps` unchanged until it is `[]`). Keep `task_id`, `refresh`, and `archived` identical across continuation calls.

- **Single continuation flow.** Canonical `codex_subagents` starts without `cursor`, passes each returned `nextCursor` back as `cursor` unchanged until `null` (even when an intermediate page is empty), and neither accepts nor returns numeric scan offsets. `codex_get` `subagents_offset` remains available for child summary paging inside a task snapshot.
- **Native sync (`refresh: true`, default).** Each call fetches at most one native `thread/list` page. When `archived` is `false`, unverified or unloaded children on that page are verified and can be joined or resumed under the adoption lock. While native discovery pages remain, `discovery_complete` is `false` and `subagents` can be empty with a non-null `nextCursor`. Once native discovery finishes, the bridge records a local watermark and switches automatically to delivering cached summaries (`discovery_complete: true`) under the same cursor flow.
- **Cached reads (`refresh: false`).** Skips native `thread/list` discovery and pages cached verified descendants directly with `discovery_complete: true`.
- **Scope, restart, and cycle rules.** Each signed `page:` token binds to the database identity, retention epoch, `id-asc` order, parent scope (`id`, `thread_id`, `session_id`, `parent_task_id`, `root_task_id`, `project_id`, `project`, `archived`), `refresh`, and `archived`. During native discovery, it also binds the live Codex connection, backend generation, and broker-local `account_epoch`, sends `currentAccountOnly: true` on `0.180.0` and newer without broadening a refused filter, and detects repeated native cursors. Family safety scans omit `currentAccountOnly` and `includedThreadIds` so they still see all active descendants. Changing scope, switching accounts, restarting Codex, hitting a native cursor cycle, or advancing the retention epoch fails with `cursor_expired`.
- **Short pages and size limits.** Delivery pages stay under about 6 MiB, so a page can return fewer than `limit` children when records are large. If a single child's metadata exceeds the page budget, the call fails with `result_too_large`.
- **Pre-upgrade `0.4` cursors.** A raw native child cursor kept from a pre-upgrade `0.4` broker must restart discovery. Current callers use a single `nextCursor` to `cursor` sequence and keep `limit`, parent (`task_id`) and archive (`archived`) filters scoped.
- **Archived children and capability gaps.** `archived: true` lists previously verified archived children without adopting unverified archived native threads. If the installed Codex lacks native subagent listing (`optional_native_capability_unavailable`), `next_steps` suggests restarting with `refresh=false` and no cursor for cached descendants only.

Each child has `can_accept_direct_input`. When it is `false`, send instructions through that child's parent (`parent_task_id`) using `codex_send` with `mode: "delegate"`. Parent `codex_events` and `codex_requests` also show the children's requests. `codex_get` pages child summaries separately with `subagents_offset`, `subagents_limit` and `subagents_next_offset`.

`approval_mode` values: `inherit` (on `codex_start` and `codex_import`, leaving reviewer choice to native Codex including automatic review where eligible, and on `0.180.0` eligible write sessions can use automatic decisions per the [upstream release](https://github.com/openai/codex/releases/tag/rust-v0.180.0), never a guaranteed human reviewer), `ask` (human reviewer `user`), `approve_for_me` (Codex's automatic reviewer `auto_review` or legacy `guardian_subagent`). For sensitive or human-supervised inspection, explicitly pass `access: "read"` and `approval_mode: "ask"`. `codex_settings` refuses `inherit` with `invalid_arguments`, so choose `ask` or `approve_for_me` there. Service tiers must be offered by the chosen model, and `default` clears a tier.

**Unverified active-turn settings.** On `running`, `waiting`, or `interrupting` tasks, `permission_view.effective.verified` reflects session trust only, while `effective.turn_verified` indicates whether the active turn also has proved model, effort, service tier, and reviewer evidence. When `effective.turn_verified` is `false`, `effective.thread_defaults` lists the fields known only as thread defaults even on a verified thread. A lost settings acknowledgement, a changed account, or a rejoined turn without fresh proof can block steering or current updates with `scope_unverified`. Never infer reviewer authority or the active tier from thread defaults, and never blindly retry an uncertain write. After owner and task are reverified, inspect with `codex_get` and, only when expressly authorized on the `full` profile (`codex_settings` is `full`-only), send a corrective update against a `running` or `waiting` turn (never promise changes against an `interrupting` turn, which fails with `stale_turn`) using `scope: "current"`, live `expected_turn_id`, a fresh `operation_id`, and explicit `model`, `service_tier` (`"default"` clears it), and `approval_mode`. When only reviewer proof is missing (`thread_defaults` lists only `approval_mode` and `approvals_reviewer`), explicit `approval_mode` suffices. There is no silent fallback. On `core`, wait for completion or seek authorized interruption, and reconnect to `full` only if permitted.

```json
{"task_id": "TASK", "scope": "current", "expected_turn_id": "TURN", "model": "MODEL", "service_tier": "default", "approval_mode": "ask", "operation_id": "settings-current-1"}
```

### Structured questions and delegation contracts

A question from Codex and a delegation to a subagent are normally plain text. Both can carry an optional structure, so that the two sides agree on exactly what is being decided or delivered. It is the same structure in both directions:

| Field | Meaning |
|---|---|
| `version`, `id` | Always `1`, and a short label chosen by the author (letters, digits, `.`, `:`, `_`, `-`) |
| `goal` | What is to be decided or achieved |
| `constraints`, `deliverables`, `verification` | Short lists of text: limits to respect, what to hand over, how it will be checked |
| `options` | For a question: the choices, each with an `id` and a `label` |
| `evidence` | References to [turn results or artifacts](#turn-results-and-artifacts) of the same task family: `task_id`, `turn_id`, `result_id`, `sha256` and optionally `artifact_id`. An artifact must be one of that result's own artifacts. Content is never copied in |
| `ttl_seconds` | Optional lifetime, `60` to `604800` seconds (7 days). The server calculates the deadline and reports it as `expires_at`. Contract guidance confers no authority |

The server adds where the structure belongs (task, turn, request) and a `context_hash`, and stores it. The whole structure is limited to 32 KiB.

**A delegation with a contract** uses `contract` on `codex_send` with `mode: "delegate"`:

```json
{"task_id": "TASK", "mode": "delegate", "prompt": "Review the parser changes.", "operation_id": "delegate-review-1", "contract": {"version": 1, "id": "parser-review", "goal": "Find defects in the parser changes", "deliverables": ["A list of defects with file and line"], "verification": ["Each defect has a failing test or a reproduction"], "ttl_seconds": 3600}}
```

The task record then shows `delegation_contract` with its `delivery` state (`acknowledged` with the turn it was sent to, `rejected`, `uncertain`, ...). If the contract has expired before it could be sent, the call fails with `decision_expired` and nothing is sent. A contract that expires later does not stop work that is already running; it is only reported as expired. A contract belongs to the subagent it was sent to. Other subagents that Codex starts on its own, and that the server adopts later, have none.

**A question with options.** When Codex attaches a structure to a question, the pending request has a `decision_summary` (its `id`, `context_hash`, a preview of the goal, `expired` and `typed_response_allowed`). The full structure is in `decision_envelope` of the complete request. The main agent can answer in plain text as before, or choose an option:

```json
{"pending_request_id": "PENDING_ID", "response": {"text": "Use option B; it keeps the public API.", "decision": {"version": 1, "id": "ID_FROM_THE_REQUEST", "context_hash": "HASH_FROM_THE_REQUEST", "option_id": "b"}}}
```

- `id` and `context_hash` must be the ones from the request, and `option_id` one of the offered options; `rationale` is optional. Otherwise the answer is refused with `decision_mismatch` and the question stays open.
- After the deadline, choosing an option is refused with `decision_expired`, so that a decision is never applied late. A plain-text answer is still possible, for example to tell Codex that the decision window has passed.
- This structure is guidance only. It can be used on questions to the main agent and on delegations, never on approvals, permissions or questions for the user, and it grants nothing.

### Family usage and budgets

Every task family (a root task and its subagents) has a `family_usage` record. It is in `codex_get`, in the turn result and the reconciliation report, and in short form in the [outcome view](#watching-several-tasks). The existing `usage` field, Codex's own token counter for one conversation, is unchanged.

| Field | Meaning |
|---|---|
| `turns` | Turns started through this server, including queued instructions once Codex has taken them, delegations and goal activations |
| `native_turns` | Turns Codex started on its own, for example to continue an active goal |
| `active_seconds` | Time during which a turn was running, summed over the family. `null` when it is not known; `known_active_seconds` then has the part that is known |
| `tokens` | `input`, `output` and `total`, summed from Codex's own usage reports. For a fork or an imported session only the usage after the fork or import counts |
| `output_bytes` | What the server stores for the family: event journal and captured artifacts. A cleanup reduces it |
| `children`, `reserved_turns`, `reserved_children` | Subagents, and slots held for work that has been admitted but not yet confirmed |
| `complete`, `gaps` | `false`, with the reasons, when a figure is not fully known |

The reasons in `gaps` say what is missing, for example `not_counted_before_upgrade` (usage from before this version), `active_time_unknown` (after a restart), `tokens_not_reported`, `usage_delayed`, `inherited_token_baseline_unknown` (a fork whose starting point is not known yet), `queued_turn_unconfirmed` (a queued turn slot remains unresolved) or `queued_turn_attribution_inferred` (queued entries disappeared and the bridge conservatively charged observed work toward the hard turn cap, so the split between `turns` and `native_turns` remains uncertain even after restart). Optional client IDs do not prove whether a turn originated from the bridge or natively, and no automatic replay runs. Before starting further work, inspect `family_usage` in `codex_get` and verify saved turns with `codex_history` (`kind: "turns"`, then `items_read` as needed). Usage is never estimated in money.

**A budget** limits a family. Set it on the root task:

```json
{"task_id": "TASK", "scope": "next", "operation_id": "budget-1", "budget": {"max_turns": 20, "max_active_seconds": 3600, "max_tokens": 2000000}}
```

A budget sets lifetime caps for the family and applies at once. `{}` removes the budget, and `scope: "get"` shows it. The settings file can give every new family a default budget (see [configuration](configuration.md)), which is also how a family gets a budget for its very first turn.

| Field | Kind | What happens |
|---|---|---|
| `max_turns` | Hard | A turn beyond the limit is refused before anything is sent to Codex |
| `max_children` | Hard | A delegation beyond the limit is refused. Subagents that Codex creates on its own cannot be prevented; they are counted and reported |
| `max_active_seconds` | Soft | Checked by a timer while a turn runs |
| `max_tokens` | Soft | Checked when Codex reports usage |
| `max_output_bytes` | Soft | Checked as output arrives |

All are positive integers and optional. Without a budget there is no limit.

**When a hard limit is reached**, the call fails with `budget_exceeded`, naming the limit and the observed value:

```text
Family budget max_turns reached: observed 1, limit 1. Use codex_settings on the root task to raise the limit or set budget={} to clear it
```

**When a soft limit is crossed**, the server records a `budget_stop` on the task and interrupts the family's running turns:

```text
Cooperative budget stop; may overshoot. Commands already executed are not rolled back
```

If an interrupt could definitely not be sent (for example `Codex native message timed out before it was sent`, or Codex was disconnected before the write), the server retries it after 1, 2 and 4 seconds, for at most 4 attempts in total (the delays are fixed; there is no new setting or tool argument). Each retry happens only if the same task, turn and Codex connection are still current and the stop is still active. An interrupt whose delivery or answer is uncertain is never sent again automatically. A turn that changed in the meantime is not interrupted by the old attempt (the new turn is still covered by the normal budget checks). After a broker restart, an attempt that was being sent becomes `unknown` and a pending retry becomes `skipped`; nothing is retried across a restart.

`budget_stop` (in `codex_get`, and in `codex_get` with `view: "reconciliation"` under `reconciliation.budget_stop`) includes `stop_id` (an ID of this stop) and `interrupt` (`{state, task_id, turn_id, attempts}` for the most relevant interrupt attempt of the stop, or `null`):

| `interrupt.state` | Meaning |
|---|---|
| `requested` | The interrupt is being sent |
| `unsent` | The interrupt could not be sent; a retry is pending |
| `acknowledged` | Codex accepted the interrupt (whether the turn really stopped is shown by the task status) |
| `failed` | All 4 attempts could not be sent |
| `unknown` | Delivery or answer is uncertain |
| `skipped` | The turn, the connection or the stop changed before the attempt |

For `failed`, `unknown` and `skipped`, `interrupt.next_steps` names the exact manual steps, for example `codex_get task_id=T1` and `codex_interrupt task_id=T1 expected_turn_id=U1`. Call `codex_interrupt` with a new `operation_id`. Each state change is also recorded in `codex_events` as a `bridge/budget_interrupt` event with `state`, `task_id`, `turn_id`, `attempts` and `budget_stop_id`.

Unlike the hard admission caps (`max_turns` and `max_children`), soft conditions trigger when `max_active_seconds` reaches its limit (`>=`), when reliable `tokens.total` exceeds `max_tokens` (`>`), or when `output_bytes.total` exceeds `max_output_bytes` (`>`). While `gaps` records unreliable token data (`usage_*`, `tokens_*`, `token_*`, or `inherited_token_baseline_unknown`) or total tokens are unavailable, the `max_tokens` soft check is skipped. Because a soft limit is checked at certain points (including after a successful `codex_evidence` `view: "result"` read, though not `view: "artifact"` paging), the family can go beyond it before the stop takes effect. Output that arrives in one large piece, for example, is counted only once it has arrived. Nothing that was done is undone. After a stop, new work in the family is refused with `budget_exceeded`. Everything needed to look and recover still works: reading, `codex_resume`, interrupting, answering or denying pending requests, stopping background terminals, archiving, deleting, and changing the budget. Raising or removing the limit lifts the stop.

Turns that Codex starts by itself to continue an active goal are not admitted by the server, so a hard turn limit cannot prevent them; they appear in `native_turns`, and the soft limits still apply. Starting a goal on an idle conversation counts as a turn. A native goal's own token budget (`codex_goal`) is reported in `native_goal_budgets` and is never changed by the server.

## Conversation controls

Keyed actions below need `task_id` (or `workdir`/`project_id` for `codex_import`) and `operation_id`. Most require the task family to be idle.

| Tool | Extra arguments | What it does |
|---|---|---|
| `codex_review` | `target` (`uncommittedChanges` by default, which needs no extra target argument; `baseBranch` + `branch`; `commit` + `commit`; `custom` + `instructions`) | Starts a native code-review turn. Inspect pending approval requests with `codex_requests` (`view: "details"`), prompt a human with `codex_prompt_human`, or answer/deny with `codex_respond`. Code review and human review are separate tools |
| `codex_fork` | `name`, `last_turn_id` (optional) | Copies the conversation history into a new task. Does not start work |
| `codex_organize` | `action` (`rename`, `archive` or `restore`, required on every call), `name` (1–200 characters, `rename` only) | `full` profile only (`core` requires explicit handoff). `rename` updates the display name while keeping thread and task identities (distinct from `codex_fork`). `archive` and `restore` keep idle-family and project checks, keep transcripts and identities, and never delete history. Restore an archived task before following recovery guidance, with no automatic replay |
| `codex_delete` | `confirm_thread_id` (must equal the task's `thread_id`; for a task that [never reached Codex](#a-task-that-never-reached-codex), its task ID) | Permanently deletes the native conversation and subagents. The bridge's audit records remain. Also removes a task whose conversation [no longer exists in Codex](#a-task-whose-conversation-is-gone) |
| `codex_compact` | none | Compacts the conversation history. May use model quota |
| `codex_revert` | `before_turn_id` (a `logical_turn_id` from `codex_history`), `confirm_history_only: true` | Removes the selected logical root turn itself and every later turn from native conversation history. Only allowed with an idle task family and explicit confirmation. Leaves files and local bridge audit records untouched. Preview the boundary with `codex_history` first and use `codex_fork` if you want to preserve the current history. With `confirm_history_only: false`, fails with `invalid_arguments`: `Confirm that this removes conversation history, not filesystem changes` |
| `codex_queue` | `action` (`list`, `add`, `update`, `delete`, `reorder`, `start`), `prompt`, `queued_id`, `ordered_ids`, `cursor`, `limit`, [rich input](#rich-input) | Manages Codex's native queued instructions (`list` needs no `operation_id`). An added entry may run immediately. `start` uses the conversation's settings. `update` needs `prompt` as well as `queued_id` (otherwise `invalid_arguments`: `codex_queue action=update: argument prompt is required`) |
| `codex_terminals` | `action` (`list`, `terminate`, `clean`), `process_id`, `cursor`, `limit` | Lists or stops the task's background processes: `terminate` stops one `process_id`, and `clean` stops all of that task's background processes. No shell execution or stdin input. `list` needs no `operation_id` |
| `codex_goal` | `action` (`get`, `set`, `clear`), `objective`, `status`, `token_budget`, `user_requested` | Native persistent goal: `get` reads it (no `operation_id` needed), `set` takes `objective`, `status` or `token_budget`, and `clear` removes it. An active goal can keep Codex working and consume usage. `token_budget` is the native goal's own budget, separate from the [family budget](#family-usage-and-budgets) set with `codex_settings`. Neither is a cap on total cost. `set` and `clear` need an explicit human instruction, `user_requested: true` and `operation_id` (otherwise `user_request_required`: `Goal mutations require an explicit user request; do not infer one from a coding task`) |
| `codex_import` | `workdir` or `project_id`, `thread_id`, `confirm_stopped: true`, fresh `operation_id`, optional `access`, `approval_mode`, `archived` | `full` profile only. Explicitly imports a stopped native Codex root conversation (CLI, VS Code extension, `codex exec`, or app-server client) started in the exact project directory. Passive discovery lives on `codex_list` (`source: "native"`, `full` only). See details below |

**Queue start and goal reservation recovery.** Exact bridge-initiated starts match a verified pending submission and charge each observed start's own budget reservation once, preserving the exact receipt with no blind retry. On `codex_queue` (`full` only) with `action: "start"`, the first verified queue observation during resume (including after a restart) anchors the implicit head or explicit `queued_id`. Model and input validation includes queued images, and unknown or unsupported queued input types cannot be assumed safe and fail with `state_conflict`. After model validation, the bridge rechecks the full selected entry even if the same ID remains, and any observed queue, account, or task change vetoes the stale start at the writer. Because native `thread/queue/start` accepts only the thread ID and queued submission ID with no revision condition, concurrent external edits after the final read with no observed change cannot be excluded atomically, so avoid competing clients or rearranging the queue during `start`. After a conflict, inspect the queue `list`, `codex_history`, and the prior operation, then use a freshly verified `queued_id` with a new `operation_id` only for a newly authorized action, never replaying blindly or silently taking the next entry. Native starts recovered without a matching bridge acknowledgment are tracked separately, and optional client IDs do not prove origin. When queued entries disappear, a persisted `family_usage.gaps` value of `queued_turn_attribution_inferred` means the bridge conservatively charged observed work toward the hard turn cap and the split between `turns` and `native_turns` remains uncertain even after restart, while `queued_turn_unconfirmed` means a slot remains unresolved with no automatic replay. A crash before the goal writer is armed releases the orphaned goal slot. Before starting further work or retrying after a lost reply, inspect `family_usage` and receipts with `codex_get` and check saved turns with `codex_history`, and do not assume all unknown writes free their reservations.

Explicit `codex_organize` examples (`full` profile only, each requiring `action`, `task_id` and a fresh `operation_id`):

- `codex_organize {"task_id":"T","action":"rename","name":"Parser fix","operation_id":"org-1"}`
- `codex_organize {"task_id":"T","action":"archive","operation_id":"org-2"}`
- `codex_organize {"task_id":"T","action":"restore","operation_id":"org-3"}`

Only `action: "rename"` accepts `name`. A fresh `restore` on a conversation that is not archived and a fresh `archive` on an already archived conversation are refused with `state_conflict` before any new native work. Check the recorded state with `codex_get` before deciding. Because saved receipt lookup runs before this check, retrying with the original `operation_id` and identical arguments still recovers the stored acknowledgement. If the prior outcome was uncertain, inspect recovery and events first. Conversation organization keeps exact `name`, idle-family checks and history retention, staying distinct from `codex_fork`, `codex_revert` and `codex_delete`. Canonical `codex_organize` always requires `action`, and `core` requires explicit handoff to `full`.

The four explicit target forms for `codex_review` each use a fresh `operation_id` and only the matching target selector field.

- `codex_review {"task_id":"T","operation_id":"rev-1","target":"uncommittedChanges"}`
- `codex_review {"task_id":"T","operation_id":"rev-2","target":"baseBranch","branch":"main"}`
- `codex_review {"task_id":"T","operation_id":"rev-3","target":"commit","commit":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}`
- `codex_review {"task_id":"T","operation_id":"rev-4","target":"custom","instructions":"Focus on error handling"}`

`codex_review` defaults `target` to `uncommittedChanges` with no extra fields, requires `branch` for `baseBranch`, `commit` for `commit`, and `instructions` for `custom`, and maps to native inline `review/start`. Receipt lookup runs first, and new `operation_id` keys with mismatched target fields reject before admission or new native work. Existing receipts, exact alias-linked operation keys, uncertainty records, and expired-key tombstones stay intact. Normal legacy receipts replay on identical arguments, conflict on changed arguments, and stay blocked once expired. The commit example below submits native `review/start` with `delivery` `"inline"` and `target` `{"type": "commit", "sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}`.

```json
{"task_id": "TASK", "operation_id": "OPERATION_ID", "target": "commit", "commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}
```

**Discovering and importing native sessions (`codex_list` `source: "native"` and `codex_import`).** Both require the `full` profile and exactly one of `workdir` or `project_id`, plus a boolean `archived` selector (`false` by default). The `core` profile does not authorize native session discovery or import.

- **Passive discovery (`codex_list` `source: "native"`).** Requires `workdir` or `project_id` and accepts optional `archived` (`false`), `limit` (`1–200`, default `50`) and `cursor`, with no `view`. Lists durable root conversations without registering an owner or project, importing, sending prompts, resuming, loading threads or starting work. Results are filtered to the exact canonical project `cwd`, `source` in `cli`, `vscode`, `exec`, or `appServer`, no parent or attached thread, `ephemeral: false`, and matching `archived` state. The response sets `source: "native"` and returns `sessions` and `next_cursor`, where `sessions[].id` and `sessions[].thread_id` refer to the same native root id. Pass `next_cursor` back as `cursor` unchanged for the same query until `null`, even if an intermediate page is empty. If the project, connection or scope changes, follow the restart guidance.
- **Import requirements (`codex_import`).** Requires one project selector (`workdir` or `project_id`), a stopped native root `thread_id`, `confirm_stopped: true` confirming the conversation is stopped in all other Codex clients (with `confirm_stopped: false`, it fails with `invalid_arguments`: `Confirm that this conversation is stopped in other Codex clients before importing it`), and a fresh `operation_id`. Optional `access` (`read` or `write`), `approval_mode` (`inherit`, `ask`, or `approve_for_me`) and `archived` (`false`) are supported on `codex_import` only. For a new import, omitted values default to `write` and `inherit`. Saved operation keys distinguish omitted values from explicit values. For human-supervised inspection, explicitly confirm the conversation is stopped in other clients and pass `access: "read"` with `approval_mode: "ask"`:

  ```json
  {"project_id":"PROJECT_ID","thread_id":"THREAD_ID","confirm_stopped":true,"access":"read","approval_mode":"ask","operation_id":"OPERATION_ID"}
  ```

  The thread must pass root identity checks, exact canonical `cwd`, `canAcceptDirectInput` not `false`, status `idle` or `notLoaded`, and a resolved latest turn (terminal or none). For new imports, model and effort are validated against the catalog. Non-archived imports also verify no active or unverified goal, an empty queue, and (when `idle`) no background terminals.
- **Archived histories.** Archived conversations are eligible for discovery and import with `archived: true`. Native archives reject goal and queue reads, so archived imports skip those checks and stay unloaded with `status: "archived"`.
- **Existing registrations and ownership.** Importing a root thread already registered in the exact selected project with matching archive state, inactive status (`archived` when `archived: true`, otherwise `idle` or terminal), no queue reservation or uncertainty, and no quarantine returns the existing task with `already_registered: true`. Omitting `access` or `approval_mode` preserves the registered task's current preference, while any explicitly supplied value must match (otherwise rejected). Conflicting project, non-root ownership, active or mismatched archive state, or quarantine fail with `scope_unverified` or `state_conflict`. A newly registered import returns `already_registered: false` (unloaded if archived, otherwise resumed while stopped). If the resume after registration fails or is uncertain, the task can remain registered. Inspect and recover with `codex_get` and `codex_resume` instead of recreating it.
- **Account scoping and older history limits.** On Codex `0.180.0` and newer, native listing, import lookup, and explicitly requested `codex_subagents` `refresh: true` send `currentAccountOnly: true` (with `includedThreadIds` on targeted lookups) and never broaden a refused filter. This is a native visibility filter rather than proof of account identity or isolation of all shared local history. Older `0.167.0` omits those filters, retains project, lineage, and ownership checks, and scans up to 100 `thread/list` pages of 100 rather than substituting a direct ID read. Family safety scans always omit account filters so they still see all descendants. Observed `account/updated` or successful `account/login/completed` notifications (excluding `success: false` and reviewed same-owner `workspaceRoutingReady` on supporting builds) invalidate live session authority, pending forms, and affected cursors while holding workspace claims through uncertainty and storing no raw account secrets. Unattended or unobserved account switches are not covered. Restart native listing without `cursor` after a switch. Blocked or revoked owners require explicit `codex_resume` with a new `operation_id`, which rechecks scoped root membership when supported before rejoining.

## Worktrees

To let two tasks work on the same repository at the same time, each needs its own folder. A Git worktree is such a folder: a second checkout of the same repository on its own branch. `codex_worktrees` prepares one, registers it as a project, and turns the result of a task into a patch you can review. It never merges, pushes, deletes unsaved work or forces anything.

All actions except `inspect` are off by default. `inspect` stays available when the setting is off; other actions fail with `worktrees_disabled` (`Managed worktree actions require worktrees = true in the settings file; inspect remains available`). Turn them on with `worktrees = true` in the [settings file](configuration.md) and restart the broker. Git 2.36 or newer is needed.

| `action` | Arguments | What it does |
|---|---|---|
| `plan` | `repo` (absolute path) or `project_id`; `name` (1–64 letters, digits, `.`, `_` or `-`; not starting with `.` or `-`, without `..`, not ending with `.` or `.lock`); `base` (`HEAD`) | Shows what would be created: folder, branch `codex/NAME`, base commit, shared Git directory, and a `plan_id`. Changes nothing |
| `create` | the same as `plan`, plus `plan_id` and `operation_id` | Creates the worktree if nothing has changed since the plan, and returns its `project_id` |
| `inspect` | `project_id` or `path`; `offset` (0), `limit` (50) | State of the worktree: branch, head, unsaved changes, the tasks using it, unfinished operations |
| `handoff` | `task_id` of a task in the worktree whose turn has finished | Stores the changes since the base as a patch artifact and returns a reference to it |
| `cleanup` | `project_id`, `operation_id`; `keep_branch` (false) | Removes the managed worktree folder and its branch (set `keep_branch: true` to keep the branch) |

The folder is created next to the repository, as `REPO.worktrees/NAME`, unless `worktree_root` names another place. The new project is used like any other: `codex_start` with its `project_id`. Two worktrees of the same repository are different projects and can run at the same time.

**Codex cannot use Git inside a worktree.** A worktree keeps its Git data in the main repository's `.git` folder, which is outside the worktree's project and therefore outside Codex's sandbox. Codex can edit files and run tests, but `git status`, `git diff`, `git log`, `git add` and `git commit` fail there with "not a git repository". Codex offers no way to give one task read-only access to that folder, and the server does not widen the sandbox. The deliverable is the patch from `handoff`; `plan` and `inspect` list the shared folder under `shared_resources` with `task_access: "not_granted"`.

**The handoff patch** contains every change since the base, including new files that Git does not ignore (so add a `.gitignore` for build output). It is limited to 1 MiB and stored as an artifact of the task's latest turn. Read it with `codex_evidence`, `view: "artifact"`, and the returned `artifact_id` (follow the returned profile-aware link instead of guessing an operation). The content comes base64-encoded. The worktree and its index are not changed by a handoff.

**While a task works in the main checkout**, `create`, `handoff` and `cleanup` are refused, and `inspect` reports the worktree's changes as unknown:

```text
Worktree changes need the main checkout to be idle. Blocking tasks: TASK_ID.
```

This is a safety rule. The server's own Git runs outside the sandbox, and a task in the main checkout can change the repository's Git configuration. To make sure the server never runs a command that such a task has slipped into that configuration, it waits until no task works there. On Linux, leftover sandbox processes in the main checkout count as work too.

**The server's Git is restricted.** It ignores your system and personal Git configuration, disables hooks and the file-system monitor, and always names the worktree's Git directory itself. Repositories that would make Git run commands or read data from elsewhere are refused with a plain message, and you prepare the worktree by hand instead: filters (including Git LFS), included or conditional configuration, sparse checkouts, partial clones, object alternates, and settings that run programs. Symbolic links in the target folder or its parents are refused too.

**Cleanup removes nothing that could be unsaved work.** It is refused while a task uses the worktree, when files are changed, new or ignored, when Git index flags could hide changes, and when files exist inside submodules. If the branch has commits that are not in the base, cleanup removes the folder only with `keep_branch: true`, and the branch stays. If `create` or `cleanup` was interrupted, the folder stays reserved, also across restarts, until `inspect` has shown what is there.

**From a terminal**, the same helper is available as `python3 server.py worktree plan|create|inspect|handoff|cleanup` (see `--help`). It shares its lock with the server, but it cannot see the server's tasks: use it only while no Codex task works in the main checkout.

## Plans

A plan lets the main agent describe a few steps and their order once, for example "analyse two approaches in two worktrees, then implement one, then review it". `codex_plans` is available in canonical `full` only (`core` hides it). Moving from `core` to `full` requires explicit authorization, restart, and reconnect with `--tool-profile full`. Historical receipt lookup still runs first. The server starts each step after its dependencies succeed, within normal limits, and never retries on its own, merges, deploys, or decides for the main agent.

| `action` | Arguments | What it does |
|---|---|---|
| `validate` | `spec` (keyless, rejects `operation_id`) | Checks the graph and resolves each `start` scope without creating a task, granting permissions, registering a project, reserving a workspace, scheduling work, or calling Codex |
| `submit` | `spec`, `operation_id` | Checks and stores the plan, registers resolved start projects, and can start real paid Codex work immediately through normal task admission |
| `inspect` | `plan_id` | State of every step, what blocks it, and what to do next |
| `list` | `offset` (0), `limit` (20) | Plans, newest first |
| `cancel` | `plan_id`, `operation_id` | Stops new steps from starting and asks running steps to interrupt. Running steps can still be finishing when `cancel` returns |

A plan (`spec`) requires `version: 1`, a `name` (up to 64 characters), and 1 to 16 `nodes`, plus optional `max_parallel` (1 to 4, default 2) and optional `needs_resolution` (omitted or echoing computed unordered node ID pairs). The total canonical spec is limited to 65,536 UTF-8 bytes measured as compact JSON including escaping.

Preview first with keyless `validate` and explicit read-only human-reviewed `settings` on `action: "start"` nodes.

```json
{"action": "validate", "spec": {"version": 1, "name": "inspect-parser", "nodes": [
  {"id": "a", "action": "start", "target": {"project_id": "PROJECT_ID"}, "prompt": "Inspect the parser and report findings.", "settings": {"access": "read", "approval_mode": "ask"}},
  {"id": "review", "action": "review", "after": ["a"], "target": {"node": "a"}}
]}}
```

Only after explicit authorization, submit the identical `spec` with a fresh `operation_id`. Every `submit` can begin paid Codex work immediately under normal budget, scope, identity, and approval rules.

```json
{"action": "submit", "operation_id": "plan-inspect-1", "spec": {"version": 1, "name": "inspect-parser", "nodes": [
  {"id": "a", "action": "start", "target": {"project_id": "PROJECT_ID"}, "prompt": "Inspect the parser and report findings.", "settings": {"access": "read", "approval_mode": "ask"}},
  {"id": "review", "action": "review", "after": ["a"], "target": {"node": "a"}}
]}}
```

Multi-start plans run independent branches in separate worktrees or projects before a dependent review step.

```json
{"action": "submit", "operation_id": "plan-1", "spec": {"version": 1, "name": "parser-fix", "max_parallel": 2, "nodes": [
  {"id": "a", "action": "start", "target": {"project_id": "WORKTREE_A"}, "prompt": "Fix the parser bug with approach A and add tests."},
  {"id": "b", "action": "start", "target": {"project_id": "WORKTREE_B"}, "prompt": "Fix the parser bug with approach B and add tests."},
  {"id": "review", "action": "review", "target": {"node": "a"}, "after": ["a", "b"], "prompt": "Review approach A in this worktree. If you need authorized context from the controller, call ask_parent."}
]}}
```

**What `validate` returns.** The response includes `action: "validate"`, `plan_id` (SHA-256 of the canonical spec), `existing` (`true` if that exact canonical plan is already stored, while a pruned plan ID fails with `operation_expired`), `max_parallel`, `nodes`, and `conflicts`. Each entry in `nodes` lists `id`, `action`, `after`, `start_node` (originating `start` node), `scope` (resolved `project_id` and `workdir`), and `settings` (the intended or requested settings merged with start defaults `access: "write"`, `approval_mode: "inherit"`, `collaboration_mode: "default"`, and `null` for unset `model`, `effort`, and `service_tier`). `validate` executes no step, creates no reservation, and verifies no actual access or availability until `start` runs.

**Scope checks and drift.** Admission resolves each start project without redirecting if a project changes (`invalid_target`). Through admission, dispatch, and native writes, the server rechecks the accepted project path, `project_id`, `task_id`, `thread_id`, `native_cwd`, and live session binding. If the project or conversation changes before execution, admission or pre-write checks reject the step with `scope_unverified`.

**Live contention.** `validate` reports active `workspace_busy` and `max_tasks` conditions in `conflicts` with `nodes` and a generic `message` without revealing another project's identifiers, paths, or errors. Those conditions leave the plan valid.

**Start node `settings`.** Place optional `settings` as an object directly on a node with `action: "start"` (there is no nested `start` object). `settings` requires `minProperties: 1`, rejects unknown fields, and is rejected on `send` and `review` nodes. The six typed fields are `access` (`"read"` or `"write"`), `approval_mode` (`"inherit"`, `"ask"`, or `"approve_for_me"`), `collaboration_mode` (`"default"` or `"plan"`), and nonblank printable strings `model`, `effort`, and `service_tier` (1 to 128 characters). Omitted fields stay absent from the saved canonical spec and default at execution (`write`, `inherit`, `default`, with unset model choices deferred). Explicit `settings` change the canonical spec and its `plan_id`. Omitted specs keep their historical `plan_id` and replay behavior. Scope, project registration, actual access, and model, effort, and tier availability are checked again when each node runs.

| Node field | Meaning |
|---|---|
| `id` | Required. A short name using letters, digits, `.`, `_`, or `-`, up to 32 characters |
| `action` | Required. `start` (a new task), `send` (a follow-up), or `review` (a code review) |
| `target` | Required. For `start`, `{"project_id": ...}` or an absolute `{"workdir": ...}`. For `send` and `review`, `{"node": ID}`, naming a direct or transitive `start` ancestor reached through `after` |
| `prompt` | Required and nonempty for new `start` and `send` nodes (only `review` may omit `prompt` or pass an empty string, while stored older empty prompts remain readable only for identity checks), up to 16,384 UTF-8 bytes (not characters, so `6,000` Chinese characters can occupy `18,000` bytes and exceed the limit). Stored until execution, so prompts and `settings` must exclude anything that looks like a password, token, or key |
| `settings` | Optional on `start` nodes only (`access`, `approval_mode`, `collaboration_mode`, `model`, `effort`, `service_tier`). Rejected on `send` and `review` |
| `after` | Optional list of direct dependency `id` values that must succeed first. Only direct dependencies feed `handoff` references |
| `priority` | Integer `-10` to `10` (default `0`). Higher starts first. Waiting steps gain priority so none is starved |
| `on_failure` | `stop` (default) skips later `pending` and `ready` steps with reason `plan_stopped` after a failure, including a synchronous pre-dispatch failure. `continue` skips only dependent steps |
| `handoff` | `true` (default) adds a bounded reference block (`2,048` bytes, up to `64` artifacts per direct dependency) for same-workspace direct dependencies only (task, result, and artifact IDs, never content). Generated handoff text never authorizes execution by itself. Cross-project references are withheld (`References from other projects are withheld.`). Native Codex uses `ask_parent` for authorized excerpts and must never be told to call MCP directly or read across projects |

**Graph validation and contention.** Semantic graph validation failures return `invalid_arguments` with `details.plan_error` (`invalid_plan`, `cycle`, `unknown_dependency`, `duplicate_id`, `same_workspace_parallel`, `too_large`, or `invalid_target`). Some front-end argument checks return `invalid_arguments` without `details.plan_error`. Unordered steps cannot use the same or overlapping resolved workspaces (including mixed `project_id` and `workdir` references), so fix the graph by adding a dependency in `after` or assigning separate projects or worktrees from [`codex_worktrees`](#worktrees). Live `workspace_busy` and `max_tasks` conditions appear in `validate`'s `conflicts` array and keep waiting steps in `ready` on `submit` without failing the plan or occupying a parallel slot.

**A step succeeds** when its turn has finished in Codex, its subagents have finished successfully and no request is waiting for an answer. Codex accepting the request is not enough. A step fails when its turn fails or is interrupted, when its family's [budget](#family-usage-and-budgets) stops it, or when admission or scope checks fail before dispatch (for example `invalid_target` or `scope_unverified`).

**Synchronous pre-dispatch failures.** If a step fails synchronously before dispatch begins, the scheduler stops launching from the current decision batch and recomputes skips and dispatches first. When that node uses `on_failure: "stop"`, later `pending` and `ready` steps are skipped with reason `plan_stopped`.

**Normal admission rules.** Every step runs under project reservations, the leftover-process check, budgets, and `max_tasks`. A step waiting on a busy folder or full capacity stays `ready` and tries again on the next change without counting as a failure. Questions and approvals from a step's task come to the main agent as for any task, and the plan waits for them.

**When an outcome is unknown**, for example after a lost reply or a restart while a step was running, the step becomes `uncertain`. It keeps its slot, later steps wait, and nothing is started again for it. `inspect` names the task. Call `codex_resume` for that task so the plan can continue once the outcome is known.

**Turn ownership.** A step counts as started only when the server knows which Codex turn belongs to it, either from the turn ID Codex returned or from a turn that began after the server sent the step's request. Turns that existed before, in that task or another task of its family, never count. Neither does a new turn of a task whose [goal](#settings-and-subagents) or queue could have started it on its own. If the reply with the turn ID was lost in such a case, the step stays `uncertain` because the server does not assume the latest turn is the step's.

**Ending a plan that stays blocked.** Sometimes `codex_resume` cannot settle a step because the server never learned which turn belonged to it. Read the task's history yourself, stop the task family, then `cancel` the plan and delete the step's task with `codex_delete`. The step then ends as `cancelled` with the reason `task_deleted`, and the plan can finish. This does not record the step as successful.

Step reasons you may see in `inspect`.

| Reason | Meaning |
|---|---|
| `cancelled_before_dispatch` | The plan was cancelled before the step was sent |
| `cancelled_before_execution` | The step was being sent when the plan was cancelled, and the records show that nothing ran |
| `plan_stopped` | A step with `on_failure: "stop"` failed (including synchronously before dispatch) and stopped further launches |
| `task_deleted` | The step's task was deleted after the plan was cancelled, so its outcome stays unknown |
| `not_started` | The step's task [never reached Codex](#a-task-that-never-reached-codex) |

**Inspecting `handoff_from` on `ask_parent` requests.** `codex_plans` `action: "inspect"` may attach `handoff_from` inside `nodes[].pending_requests[]` as an array of eligible direct dependency node IDs on an exact live `parent_question` generated via `ask_parent` for that node's active turn. `handoff_from` is guidance only, never grants authorization, never supplies an answer, and is never persisted into `submit` or `cancel` receipts (both omit guidance). To answer, look up each listed node ID in `nodes`, follow its pinned `result_ref` tool and arguments (`codex_evidence` with `view: "result"`), review the evidence for permitted same-project context, and call `codex_respond` with `pending_request_id` and `response.text` containing approved excerpts only. Never answer when context is missing, bypass an approval, assume a child has MCP access, or disclose cross-project information. `handoff_from` is withheld after stale scopes, an observed account switch, loss of in-memory verification, a broker restart, plan completion, `cancel_requested`, `handoff: false`, pending approvals (or any non-`ask_parent` request), or incomplete, missing, expired, or empty dependency evidence (no nonzero `agent_claims`, `observed_commands`, `reported_changes`, `artifacts`, or `terminal_preview.summary`). `inspect` reads evidence strictly in read-only mode, never populates or repairs a missing or damaged evidence index, and may withhold `handoff_from` for an unindexed large result (larger than `16 KiB`). Preserved receipts and plan body identity stay intact, and no work starts automatically.

**Account changes during waits or scheduled work.** Observed `account/updated` or successful `account/login/completed` notifications (excluding `success: false` and reviewed same-owner `workspaceRoutingReady` on supporting builds) invalidate live session authority, pending forms, and affected cursors, drop stale queued notifications, and refuse stale incoming requests with `-32601` while holding claims through uncertainty. Scope checks run again during waits and scheduled plan work, and you may need to verify blocked tasks explicitly with `codex_resume` and a fresh `operation_id`.

**Results.** `inspect` shows for every step its `status` (`pending`, `ready`, `dispatching`, `running`, `succeeded`, `failed`, `uncertain`, `cancelled`, `skipped`), the `task_id` and `turn_id`, a `result_ref`, the reason it waits or was skipped, its pending requests, and `next_steps`. The plan's `outcome` is `running`, `blocked`, `succeeded`, `failed` or `cancelled`. A step's task shows `plan_id` and `plan_node_id`.

**Same-key replay.** Submitting the exact same canonical plan again returns the stored plan instead of creating a second copy. Standard `operation_id` replay rules apply to the `submit` call itself. Once cleanup removes a finished plan, that identity cannot run again, so assign a different `name` to run it as a new plan.

## Rich input

Accepted by `codex_start`, `codex_send` (`follow_up` and `steer`, not `delegate`) and `codex_queue` (`add`/`update`):

| Field | Meaning and limits |
|---|---|
| `context_files` | Up to 20 project-relative UTF-8 text files whose contents are added to the prompt as context; at most 262,144 bytes (256 KiB) each and 524,288 bytes (512 KiB) in total, both inclusive, measured in bytes on disk (a leading UTF-8 byte-order mark counts toward the limits and is kept). Exceeding the total fails with `invalid_arguments` (`Combined context files exceed 512 KiB`). A file that is not valid UTF-8 is refused before anything happens with `invalid_arguments` (`Context file "notes/bad.txt" is not valid UTF-8 text`, with the given project-relative path; file content is never shown; `retryable: false`, `uncertain: false`): nothing is sent to Codex, no task is created, no workspace is reserved and task status is unchanged. Because context-file checks run inside `codex_start`, `codex_send`, and `codex_queue` (`add`/`update`) after admission reserves `operation_id`, these refusals are recorded under `operation_id` and the corrected call needs a new key (unlike pre-admission schema and argument validation failures, which leave `operation_id` unused). `codex_send` with `mode: "delegate"` rejects `context_files`, `images`, `skills`, and `output_schema` |
| `images` | Up to 10 project-relative paths with extension `.png`, `.jpg`, `.jpeg`, `.webp` or `.gif` (any letter case), 20 MiB each. Not URLs or image data. Copied to private storage before Codex reads them |
| `skills` | Up to 10 exact enabled skill names from `codex_options` (`kind: "skills"`, never paths). Each name must identify one enabled skill and is rechecked at use |
| `output_schema` | A JSON Schema for the final answer (`codex_start` and follow-up `codex_send` only. New `mode: "steer"` and `mode: "delegate"` calls refuse `output_schema`, including `{}`) |

Paths must stay inside the project. Symbolic links are refused.

## Task states

| Status | Meaning |
|---|---|
| `starting` | An action is waiting for Codex's acknowledgement |
| `queued` | A queued instruction is waiting to run |
| `running` | A turn is active |
| `waiting` | A question or approval needs an answer |
| `interrupting` | Interrupt requested; waiting for confirmation |
| `completed` | The latest turn finished successfully |
| `failed` | Task creation or the latest turn failed; see `error` and events |
| `interrupted` | Codex confirmed the interruption |
| `needs_resume` | The connection to Codex was lost; call `codex_resume` |
| `uncertain` | An acknowledgement was lost; inspect before retrying |
| `idle` | Loaded, with no active turn |
| `archived` | Restore with `codex_organize` (`action: "restore"`, `full` only) before following recovery guidance |
| `deleted` | Native history was deleted; audit records remain |

`family_status` is `active` while the task or any known subagent is active, queued or awaiting recovery.

### Why a project stays busy

A project is reserved while any task in it still has work that could change files. That can be the case after a turn has finished. `codex_get` lists the reasons in `workspace_claims`:

| Claim `kind` | Held while | Released when |
|---|---|---|
| `turn` | A turn is starting or running | The turn ends, or `codex_resume` confirms from Codex's history that it ended |
| `queue` | A queued instruction is waiting, or an add may have gone through | Codex's queue is empty and nothing was started from it |
| `goal` | A native goal is active | The goal is paused, blocked, complete or cleared |
| `uncertain` | The acknowledgement for an action was lost | `codex_resume` has checked what Codex actually did |
| `background` | Background terminals or unresolved subagents exist, or (on Linux) [leftover processes](#leftover-processes-on-linux) were found | They are gone |

You normally do not have to do anything about claims. When a turn ends, the server asks Codex whether anything can still run in the project (queue, goal, background terminals, subagents) and releases every claim that Codex confirms is finished. While claims remain, it checks again every few seconds. A broker with no open claims makes no such calls.

While a claim is held, a second independent task in the same folder, or in a folder inside or around it, is refused. If a check is still running, the call first waits up to 5 seconds for it. A refusal names what blocks the project:

```text
Another task is active in this project. Use a separate project/worktree or finish it first. Blocking workspace claims: task TASK_ID [background=active]. Inspect codex_get for workspace_claims. For task TASK_ID, use codex_terminals to list, then terminate each process_id or clean. Use codex_resume with a new operation_id to re-check native state.
```

The message names the tool that clears each kind of claim: `codex_terminals` for `background`, `codex_goal` for `goal` (change a goal only when the user asks) and `codex_queue` for `queue`. Once the cause is gone, the project is freed without further action.

Claims are stored in the database, so they survive a broker restart. A claim is released only when Codex confirms there is nothing left to run, never after a timeout or on a guess. If the installed Codex lacks the optional feature needed for a check, the claim stays.

### Leftover processes on Linux

Codex runs every command inside a sandbox process. With Codex 0.167.0 on Linux such a process can keep running, and keep writing in the project, after Codex has reported the command as terminated, after the broker was stopped, or when a command detached itself with `nohup ... &`. Codex no longer lists it then.

On Linux the server therefore looks at the process list itself before it frees a project. It looks only for Codex's sandbox processes that belong to your user and whose command line names the project folder, a folder inside it or a folder around it. It never stops a process.

- **While such processes exist, the project stays reserved.** `workspace_claims` shows a `background` claim with `source: "os_process_scan"`, up to ten `pids` and `processes_total`. The refusal says, for example:

  ```text
  1 Codex sandbox process is still running in this project (PID 1234). Codex no longer tracks them. Stop them with kill PID; the project is then freed automatically.
  ```

- **Once they are gone, the project is free without any further call.** The server looks again every 5 seconds at first and less often while nothing changes, at most every 5 minutes. A blocked `codex_start` and `codex_resume` look again at once, so you do not have to wait after stopping a process.
- **A new, independent task is refused even if no task holds the folder**, for example when the processes were started with the Codex CLI or are left over from an older version. The message then ends with "No task accounts for them."
- **Follow-ups in the same conversation are never blocked by this check.** The processes may be that conversation's own, such as a development server it started. A forked or imported conversation counts as new until it has run work in the folder through this server.
- **The restart warning is separate.** `processes_unverified` still needs an explicit `codex_resume`, whatever this check finds.

The check is best effort. It recognises Codex's sandbox by the name of its process, as tested with Codex 0.167.0, and it cannot see a process that left the sandbox. Folder names are compared as written and, if needed, after following symbolic links.

If the process list cannot be read, the server cannot tell, and it keeps the project reserved rather than guess. The claim then has `reason: "process_check_unavailable"` and says so:

```text
The process list could not be read; workspace ownership is kept. Run doctor; set sandbox_process_check = false to turn the check off.
```

Processes that were found before the list became unreadable still count; such a claim has `partial: true`, and its `processes_total` may be too low.

Every count the server reports (`os_process_check` in `process_state` and in the reconciliation report) carries `checked_at`, the time of the scan. When Codex has started or stopped something since then, the count is shown as `reason: "not_checked"` with `processes_total: null`, so an old zero is never presented as current. On macOS and Windows the check does not exist, and nothing in this section applies.

To turn it off, set `sandbox_process_check = false` in the [settings file](configuration.md) and restart the broker. Holds that came from this check are then dropped. You may want that if you often use the Codex CLI yourself in a folder the server also works in, because the CLI's commands hold the folder in the same way.

### After a restart or an update

When the broker stops, crashes or is updated, the Codex process it started ends too, and the new one knows nothing about commands the old one started. The server therefore treats two cases differently. A `thread/closed` event, a `notLoaded` status update, or missing or conflicting settings also clear live trust and expire affected live approvals. The bridge requires re-verification before further writes (reopening can happen automatically, and `codex_resume` is the explicit recovery path). Expired approvals cannot be re-sent.

**Nothing was running.** The task had finished, with no running turn and no background terminal on record. The server then re-checks the task's claims on its own. It only reads what Codex has stored about the conversation: its state, its latest turn, its goal and its queue. It does not load, resume or start anything. If the latest turn has ended and no goal or queued instruction is active, the project is free. This is the normal case after an update from 0.1.x: old, finished tasks need no action.

**Something was running.** The task had a running turn or a background terminal when contact was lost. Those commands may have survived the old Codex process and may still write in the project. Nobody can check that from here, so the project stays reserved with the reason `processes_unverified`, and the task record gets a `process_state`:

| Field | Meaning |
|---|---|
| `previous_backend_unverified` | `true`: commands from before the restart could not be checked |
| `acknowledged` | `false` until `codex_resume` has been called for this task |
| `acknowledged_turn_status`, `acknowledged_event_seq` | Set by that call: how the latest turn had ended, and the position in the task's event history it covers. Anything older does not raise the warning again; a new turn or a new background command does |
| `commands_preview`, `commands_truncated` | Up to five commands that were known to be running, shortened and with secrets removed, and whether there were more |

Look at your system's process list, stop what is left, then call `codex_resume` for that task. Only that explicit call clears the claim. Afterwards the task is `idle`, and `turn_status` shows how the cut-off turn ended, usually `interrupted`. The call records that you have looked (`acknowledged: true`); it is not proof that the processes are gone, and the [reconciliation report](#the-reconciliation-report) keeps `processes_unverified` under `unknown` until the next turn starts. A subagent with such a record keeps its whole family reserved until it is resumed itself. If the task is archived, restore it first (`codex_organize` with `action: "restore"`, `full` only), or delete it. The refusal names the task and both ways. The `core` profile requires explicit handoff to `full`.

On Linux, `process_state.os_process_check` shows how many leftover processes the server can see in the project, which helps you decide. Zero there is a good sign, not proof: the server sees only Codex's own sandbox processes.

A claim that stays after the re-check carries one of these reasons:

| `reason` | Meaning | What to do |
|---|---|---|
| `processes_unverified` | Commands from before the restart may still be running | Check the process list, then `codex_resume` |
| `conversation_not_loaded` | The latest stored turn did not end | Call `codex_resume` and inspect `codex_history` before sending more work |
| `stored_state_unavailable` | Codex refused or failed to read the stored conversation, and workspace ownership was retained | Inspect `codex_get` and `codex_history`, then retry `codex_resume` with a new `operation_id`. See [A task whose conversation is gone](#a-task-whose-conversation-is-gone) |
| `native_state_unavailable` | The conversation was read, but its goal, queue or terminals were not | Inspect `codex_history`, then retry `codex_resume` with a new `operation_id` |
| `native_state_changed` | The conversation became active while it was being checked | Nothing; the next check decides |

The same applies to subagents stored with the conversation: as long as one of them is not proven inactive, the whole family stays reserved. A check that keeps failing for the same reason is repeated less and less often, from every 5 seconds up to every 5 minutes, and writes nothing while the result does not change. `codex_resume` checks again at once.

### A task that never reached Codex

If the server stops after a task was created but before Codex opened its conversation, the task has no `thread_id` and stays `needs_resume`. Because the server stores the conversation ID before it asks Codex to start any turn, a task without one cannot have run anything. `codex_resume` then ends it without contacting Codex:

| Field | Value |
|---|---|
| `status` | `failed` |
| `native_conversation` | `not_started` |
| `message` | `Codex never started this task; nothing ran.` |

Its project is freed at the same time. To delete such a task, pass its task ID as `confirm_thread_id`; there is no conversation to delete in Codex. For every other task, `codex_delete` still needs the real `thread_id`.

`codex_resume` does not do this while the task's start is still in progress; it then answers `No Codex thread was created for this task` and changes nothing. Wait for the start to finish and check the task again.

If Codex received the request just before the server stopped, an empty conversation without any turns may remain in Codex's own history. The server neither uses nor deletes it.

### A task whose conversation is gone

A failed read or resume does not prove that a conversation is gone. When Codex refuses to read or resume a saved conversation, the server preserves existing workspace claims and returns a redacted `native_rejected` error with a numeric `native_code` when available. Transport failures and lost acknowledgements can return other error codes or uncertain delivery. Inspect `codex_get` and `codex_history` first, then deliberately retry `codex_resume` with a new `operation_id` if recovery is still needed. Nothing is deleted automatically.

```text
Codex could not resume this conversation. Inspect its history before retrying
```

Reconciliation and history reads follow the same recovery flow (`Stored conversation could not be read` when an existing claim stays held, or `Codex could not read the requested conversation history`). Older stored claims without a saved native error code report `state_conflict` with the same inspection and resume steps. Failed inspection alone never justifies deletion.

`codex_delete` with `confirm_thread_id` set to the task's `thread_id` serves two distinct cases. Deleting an existing conversation is permanent and requires explicit owner intent with `confirm_thread_id`. Locally retiring a task whose native history appears missing or unreadable requires both independent user confirmation and the server's two-pass absence checks, which verify twice that the conversation is absent from Codex's loaded list and that reading it fails without a protocol, capability or non-numeric error. If Codex still has a loaded conversation that the server cannot assign to a task, deletion is refused and nothing changes. Try again later. The result shows what happened.

| Field | Meaning |
|---|---|
| `native_conversation` | `"deleted"`: Codex deleted the conversation. `"unavailable"`: there was nothing to delete in Codex |
| `native_conversations_unavailable` | How many conversations of the family were unavailable |
| `processes_unverified`, `process_states` | `true`, with the affected tasks and their `process_state`, when work was running before a restart. Check for leftover processes yourself |

In the `"unavailable"` case the server deletes nothing in Codex. If the conversation does still exist there, for example because it was only unreadable for a moment, it stays in Codex's own history. That is why both checks are made twice, once at the start and once immediately before the task is removed.

When Codex itself reports that a conversation was deleted, the task is marked deleted and stops reserving its project in one step. If the restart warning was still open at that moment, it stays on the task's audit record as `process_state.deletion_outcome: "native_deleted_unacknowledged"`. Calling `codex_delete` for that task afterwards records that you have seen it.

The audit records of the task remain until a [cleanup](installation.md#backing-up-and-cleaning-up) removes them.

## Response formats for `codex_respond`

**`parent_question`**

```json
{"pending_request_id": "PENDING_ID", "response": {"text": "Use the existing parser interface."}}
```

If the question came with options, `response` can also carry a `decision` object. Structured `response.decision` objects apply only to `ask_parent` questions, require nonblank `response.text`, never grant authority, and cannot be used as approval answers. Do not mix different kinds of answer in one `response` object, such as combining a command approval with `text` or combining `text` with `permissions`. See [structured questions](#structured-questions-and-delegation-contracts).

**`command_approval` and `file_approval`.** One of `accept`, `decline` or `cancel`, and only if Codex offered it in `availableDecisions`. If `decline` is not offered, use `cancel` to deny (this may interrupt the turn). Session-wide approvals and rule changes are not supported. File approvals are refused if the patch would touch anything outside the project.

```json
{"pending_request_id": "PENDING_ID", "response": {"decision": "accept"}}
```

Accepting a **file approval** also needs `proposal_hash`, copied from the pending request. It identifies the exact patch that was reviewed. If Codex has changed the patch since then, the answer is rejected with `File approval proposal is stale or unknown. Read the current proposal and review its proposal_hash.`, and the request stays pending. Fetch the current passive details again with `codex_requests` (`view: "details"` and `pending_request_id`) before a new review. `decline` and `cancel` need no hash. The human prompt and the terminal review send the hash for you.

```json
{"pending_request_id": "PENDING_ID", "response": {"decision": "accept"}, "proposal_hash": "HASH_FROM_THE_REQUEST"}
```

Every path in the patch must be inside the project: the changed file, the destination of a rename, and a requested `grantRoot`. Symbolic links are resolved first. A patch in a shape that the server does not recognise cannot be accepted.

**`user_input`.** Answer every question ID. Unsupported, secret, or sensitive ordinary questions (including credential or payment terms and `isSecret: true`) are refused. The bridge can keep a sanitized pending placeholder with a warning so the block stays visible without retaining prompt content. Never submit credentials or payment details through the bridge. Direct people to native Codex or the provider's authentication or payment workflow.

```json
{"pending_request_id": "PENDING_ID", "response": {"answers": {"choice": {"answers": ["Use the current schema."]}}}}
```

**`permissions`.** Grant a subset of what was requested, for this turn only. `{}` grants nothing. Any answer that grants nothing, such as `{"network": {"enabled": false}}`, counts as a denial and needs no human. Filesystem paths must be inside the project (relative paths are relative to the project); glob and special paths are refused.

```json
{"pending_request_id": "PENDING_ID", "response": {"permissions": {"network": {"enabled": true}}, "scope": "turn"}}
```

**`elicitation`** (forms from external MCP tools):

```json
{"pending_request_id": "PENDING_ID", "response": {"action": "accept", "content": {"choice": "yes"}}}
```

`decline` and `cancel` send no content (`{"action": "decline", "content": null}` or `{"action": "cancel", "content": null}`). Only closed scalar `form` and `openai/form` schemas within bridge limits (up to 128 fields, 256 unique choices, and 256 KiB) are supported. Positive acceptance for URL-mode requests through the bridge is unsupported. Unsupported, secret, sensitive, or changed ordinary forms (including credential or payment terms, credential URLs, and nested or open schemas) are refused. The bridge can keep a sanitized pending placeholder with a warning and safe `decline` or `cancel` paths. Never submit credentials or payment details through the bridge. Direct people to native Codex or the provider's authentication or payment workflow.

A thread-scoped `elicitation` request with no native `turnId` stays pending across same-turn and delayed progress until the active turn changes or ends. A response, a native resolution, expiry or a disconnect closes it. Supported requests keep their original native parameters, proposal hash, single-use human authority, and decision receipts. For unsupported or sensitive requests, only the sanitized pending placeholder is exposed, with no original credential-bearing prompt, URL, or proposal hash for acceptance.

## MCP 2026-07-28 and Tasks

A client using MCP `2026-07-28` gets the same tool set for its selected profile (`29` tools on `full`, and `16` tools on `core` with `codex_list` restricted to `source: "bridge"`). Clients on earlier MCP revisions keep their existing handshake and transport flow while still receiving the tool catalog selected by `--tool-profile`. Three things work differently on `2026-07-28`.

**No handshake.** Every request names its protocol version and the client's capabilities. `server/discover` is answered without starting the broker or Codex. Only the stdio transport is supported.

**Approval prompts.** A modern `codex_prompt_human` request returns `input_required` with a form only for a supported proposal with form capability, and otherwise stays `pending`. Continuations must pass the issued `requestState`, their single input key and the matching `pending_request_id`. Expired or unverified legacy forms require fresh human review. A `details` call cannot answer a prompt. Forms are single-use with no replay, expire in 5 minutes, and bind to the shown proposal, revision, and changes. A confirmed sent review near the 5-minute expiry returns its stored receipt instead of appearing failed when expired, while uncertain delivery stays `uncertain: true` and must never be retried blindly. Denial via `codex_respond` remains available.

**Tasks (optional).** If the client declares the Tasks extension on a call that starts a turn under the default `--task-mode auto`, the result may contain an MCP task with its own `taskId`. The calls that can do this are `codex_start`, a follow-up `codex_send`, `codex_review`, `codex_compact`, and `codex_send` with `mode: "delegate"` on an idle task. Some clients automatically wait for terminal output on a Tasks handle, holding the caller. For interactive delegation where the waiting agent must itself answer `ask_parent`, launch `python3 server.py serve --task-mode acknowledgment`. That option affects new admissions only, returns the ordinary bridge record with `id`, and leaves existing Tasks handles working. The `taskId` stands for that one turn. It is distinct from the bridge `id` and `task_id` of the Codex conversation.

| `tasks/get` state | What to inspect | Next action |
|---|---|---|
| `working` | `statusMessage`, `_meta["codex-local-mcp/pendingRequests"]`, or `_meta["codex-local-mcp/recovery"]` when present (`inputRequests` is omitted, never empty) | Keep polling while active or waiting on passive blockers (no issued actionable key, such as `parent_question`, turnless `elicitation`, answers already in progress, unverified live scope, or clients without form support). For `parent_question`, call `codex_respond` with the server-issued `pending_request_id` and `response.text` (no human form, no consent transfer). For other passive or external review, inspect `codex_requests` (`view: "details"` and `pending_request_id`) or run `server.py review PENDING_ID`. When `_meta["codex-local-mcp/recovery"]` appears for an unresolved bound turn, inspect `codex_history` (`kind: "turns"` then `items_read`) and run another `codex_resume` with a fresh `operation_id` |
| `input_required` | One or more issued actionable keys in `inputRequests`, plus `_meta["codex-local-mcp/pendingRequests"]` (at most 32 visible entries total, including passive entries) | Review issued forms with a person and send `tasks/update` only for issued keys. Mixed child blockers retain each child's own scope and owner. For `parent_question`, call `codex_respond` with the exact owner's `pending_request_id` and `response.text` |
| `completed` (`result.isError` is `false`) | `result.structuredContent.summary`, `native_execution`, `result_id`, `result_revision`, `summary_artifact_id` (when retained), `artifacts` (up to 32), `evidence_complete`, `evidence_gaps`, `summary_truncated`, `artifacts_truncated` | Use `task_id` from `result.structuredContent.native_execution.task_id` (or `id`). Fetch `summary_artifact_id` via `codex_evidence` `view: "artifact"` when present, and follow `result.structuredContent.next_steps[0]` (the returned profile-aware link) to page with `codex_evidence` `view: "result"` |
| `completed` (`result.isError` is `true`) | `result.structuredContent.ok: false`, error code `native_rejected`, and redacted `result.structuredContent.native_error` (4,096-byte cap) | Report the failure and inspect history on the bound `task_id` and `turn_id` |
| `cancelled` | Terminal status only (no `result` payload) | Report the interruption and inspect the conversation if needed |

- **Result fields and paging.** `result.structuredContent.summary` is bounded (16 KiB after redaction and JSON escaping). `evidence_complete` and `evidence_gaps` report capture quality, while `summary_truncated` and `artifacts_truncated` report presentation limits. When `summary_truncated` is `true` and the full answer was retained, `result.structuredContent.summary_artifact_id` names that captured answer. Fetch it on the original `task_id` (from `result.structuredContent.native_execution.task_id` or `result.structuredContent.id`) with `codex_evidence` `view: "artifact"`, concatenate the decoded bytes from all pages and verify SHA-256 before decoding UTF-8 JSON, and read its `text` field. When a summary artifact is retained or extra artifact references are omitted, `result.structuredContent.next_steps[0]` pins `codex_evidence` `view: "result"` with `task_id`, `turn_id`, and `result_id` for stable record paging (follow the returned profile-aware link instead of guessing an operation). When the full answer was not retained, `summary_artifact_id` is absent, `evidence_complete` is `false`, and `evidence_gaps` includes `summary_unavailable`. Paging cannot reconstruct missing data. Read any other artifact bytes by byte offset on that `task_id` with `codex_evidence` `view: "artifact"` and `artifact_id`. Results for `codex_send` with `mode: "delegate"` retain that original turn's delegation contract and recompute time-based expiry at read time, never later task state.
- **Poll vs. retry.** Polling `tasks/get` returns the bounded terminal result of the original turn across follow-ups and broker restarts. Retrying a task-augmented `tools/call` reuses the original task handle while it is retained. Ordinary operation retries with the same `operation_id` return their stored acknowledgement. Keep MCP `taskId` distinct from bridge `id` and `task_id`.
- **Failures and expiry.** A finished MCP task stays finished. A follow-up turn gets a new `taskId`. A completed MCP task returns `result_expired` if its result expired under operator retention policy, or `not_found` if the original receipt is no longer retained. A live completion containing only interim commentary with no final answer, as well as a missed completion without verified final text, can yield an empty `summary`, `summary_status: "unavailable"`, `evidence_complete: false`, the `summary_may_be_stale` gap, and a scoped `codex_history` items next step. A missing summary does not mean the action failed. Published terminal records stay immutable across restarts, and idle recovered tasks become eligible for operator `prune` only once the terminal turn ledger matches and all other retention protections clear.
- **Related descendant blockers.** Only verified related work can appear on the parent's `tasks/get` view. Ancestry alone grants no visibility or authority, and mixed child blockers retain each child's own scope and owner. Scope filtering runs before the 32-entry total cap (including passive entries). Passive blockers (no actionable issued key, including `parent_question`, turnless `elicitation`, answers already in progress, unverified live scope, or clients without form capability) stay `working` with `statusMessage` and `_meta["codex-local-mcp/pendingRequests"]` and omit `inputRequests`. `input_required` appears only when one or more actionable form keys are issued. A denial-only form can appear only when forms are supported, and external inspection stays available via `codex_requests` or passive review. Only a verified current owner can issue a form, and `tasks/update` applies only to issued keys. Thread-scoped `elicitation` requests without a `turnId` stay pending for `codex_prompt_human` or `server.py review PENDING_ID`.
- **Mixed `tasks/update` and partial delivery.** Use `tasks/update` only for issued keys. Tasks updates may skip safely identified obsolete keys (already consumed, superseded, resolved requests, unknown 32-hex keys, or form keys whose deadline had already passed at receipt) when another live key is valid, letting valid live responses go through. A changed proposal or revision must be polled again. Malformed unknown keys on `accept`, or wholly stale batches with no live keys left (including expired-only batches or an `accept` with no live keys), fail with `stale_request`. Active inputs still require current identity, authority, expiry, and one-shot checks. A confirmed sent review near the 5-minute expiry returns its stored receipt instead of appearing failed after expiry. Inline `codex_prompt_human` continuations require their exact single issued key. If a batch fails after dispatching at least one answer, it returns `uncertain: true` and `retryable: false` with `mcp_task_id` and `task_id`. Call `tasks/get` and inspect `codex_requests` and `codex_events` instead of resending the batch.
- **Cancellation.** `tasks/cancel` interrupts the turn like `codex_interrupt`, and its acknowledgement does not mean the turn has stopped. Keep polling `tasks/get` to confirm actual completion, keeping returned status and results distinct from stored outcomes. Internally, the broker tracks private stored flags (`operation_rejected` and `operation_refused`, not exposed on public task errors) to decide whether a retry is allowed. After a known unsent pre-write failure (`uncertain: false`) with `state_conflict`, `stale_turn`, `scope_unverified` (including after an observed account switch), or retryable `transport_unavailable` or `native_timeout`, inspect and reverify the original task, thread, and live `inProgress` turn, then explicitly repeat `tasks/cancel` on the original handle only if still intended. The bridge checks that binding and trust snapshot again at the native writer lock. For an already terminal task, `tasks/cancel` acknowledges without sending another interrupt. Get the final status from `tasks/get`. Repeating a requested cancellation must never send a second interrupt after accepted, uncertain, or explicitly native-refused work (a native refusal is final even when `uncertain` is `false`). `tasks/cancel` never retries automatically, never interrupts a later or replacement turn, never sends a duplicate native write on concurrent retries, and never replays a possibly delivered interrupt. Ordinary keyed `codex_interrupt` calls keep a refused `operation_id` bound to its stored error until you supply a new `operation_id`. Cooperative [budget stops](#family-usage-and-budgets) run their own bounded retries for unsent interrupts.
- **Retention.** The server remembers up to 1,024 MCP tasks (up to 128 input history entries per task within 64 KiB) and forgets a finished one 24 hours later. The Codex conversation is not affected.

Not supported on this version: the HTTP transport, other Tasks methods, subscriptions, resources, prompts, sampling and URL forms.

This support follows the published specification and pinned schemas. Official MCP Python SDK `2.4.1` exercised the bridge using a test-side Tasks extension and fake native backend, while CI runs `scripts/sdk_check.py` with `mcp==1.26.0` and separately with `mcp==1.30.0` plus `scripts/sdk_check_v2.py` with `mcp==2.4.1` in separate virtual environments on Python `3.11` and `3.14` across all three operating systems (no hosted pass is claimed for unrun commits). The real Codex CLI `0.180.0` MCP consumer over bridge stdio now exercises ten flows (eight automatic including destination network denial, two acknowledgment, one dismissal, and one explicit cancellation with zero unexpected) against a separate loopback provider with no live account inference, where the no-form scenario only deliberately removes client capability. The earlier HTTP loopback probe (`tests.mcp_client_probe`) remains separate coverage. End-user UI and live-account use remain untested, and no CI coverage is guaranteed here. For hosts whose subprocess supervision can kill a broker when a frontend exits (such as the Windows Python SDK v2 client), start a durable shared broker outside the client first. See [running the broker yourself](installation.md#running-the-broker-yourself) and [validation status](development.md#validation-status).

## Limits

| Limit | Value |
|---|---|
| Prompt length | 100,000 characters |
| Page size | 1–200 records |
| Poll wait | 0–25 seconds |
| Event page size | about 1 MiB (a larger event is returned in pieces of 65,536 characters) |
| Turn result page | 2 MiB |
| Outcome page | 2 MiB, at most 50 tasks, 16 KiB per task |
| Content kept inside a turn result | 16 KiB. Larger content becomes an artifact |
| Artifact | 32 MiB. Read in pieces of 65,536 bytes by default, 262,144 at most |
| Tool result | 8 MiB. Longer lists are paged, and oversized fields are shortened and marked `truncated` |
| Pending request shown in full | Up to 4 KiB. Larger requests appear as a summary with a 512-character preview |
| Request detail page | 65,536 characters by default, 262,144 at most |
| MCP input frame | 1 MiB |
| Frontend active requests per connection | 12 total (at most 8 ordinary, at most 10 ordinary plus prompt/list, 2 reserved for urgent) |
| Frontend stdio output queue | 12 response frames / 64 MiB serialized bytes (incl. active write), separate 256 error frames / 2 MiB reserve |
| Frontend stalled output / EOF drain grace | 5 seconds without progress / 1 second grace (neither is a per-call deadline or delivery assurance) |
| Codex frame / broker response | 16 MiB / 32 MiB |
| Concurrent independent task families | `max_tasks` (default 4) |

## Calling tools from the command line

The CLI uses the same validation and allowlist. This is useful for diagnosis:

```bash
python3 server.py call codex_events --args '{"task_id": "TASK", "after": 0, "wait_seconds": 25}'
```

`--args -` reads the JSON from stdin, which keeps it out of the process list. `call` also accepts `--tool-profile {full,core}` (default `full`).
