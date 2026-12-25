# Architecture

English | [简体中文](architecture.zh-CN.md) · [Back to README](../README.md)

## Components

```text
MCP client (e.g. Claude Code)
    │  MCP JSON-RPC over stdin/stdout
    ▼
server.py serve            ── mcp.py, tools.py: handshake, tool schemas, validation, human prompts
    │  one JSON request per connection over a private Unix socket / Windows named pipe
    ▼
background broker          ── broker.py: lifecycle, locking, local IPC
    │                         service.py, extensions.py: tasks, approvals, subagents, controls
    │                         store.py: SQLite tasks, requests, operation keys, event journal
    │  JSON-RPC over the child's stdin/stdout
    ▼
codex app-server           ── backend.py: launches Codex, sends requests, dispatches events in order
    │  native sign-in, sandbox, approvals, tools
    ▼
your project / OpenAI model service
```

| Module | Responsibility |
|---|---|
| [`cli.py`](../codex_local_mcp/cli.py) | Command-line entry point (`serve`, `start`, `stop`, `status`, `doctor`, `backup`, `prune`, `incident-export`, `review`, `call`) |
| [`diagnostics.py`](../codex_local_mcp/diagnostics.py) | Installation checks, including the CLI version and any running broker's health. Only `doctor --start-broker` requests broker startup |
| [`probe_environment.py`](../codex_local_mcp/probe_environment.py) | Temporary homes and an allowlisted environment for account-free CLI checks |
| [`mcp.py`](../codex_local_mcp/mcp.py) | MCP stdio server, protocol negotiation, progress notifications, form elicitation (the form itself is built in `mcp_presentation.py`, shared call handling in `mcp_call.py`) |
| [`mcp_output.py`](../codex_local_mcp/mcp_output.py) | Bounded FIFO stdio output writer (`StdioOutput`) with one blocking writer thread (`mcp-stdout`), response and error-frame reserves, stall watchdog, and EOF drain grace |
| [`mcp_modern.py`](../codex_local_mcp/mcp_modern.py), [`protocol_tasks.py`](../codex_local_mcp/protocol_tasks.py) | The separate adapter for MCP 2026-07-28: per-request capabilities, review forms and the Tasks extension |
| [`execution_results.py`](../codex_local_mcp/execution_results.py) | Reads bounded terminal projections for completed MCP Tasks from immutable `turn_results` evidence while verifying operation receipts and acknowledged turns |
| [`task_dependencies.py`](../codex_local_mcp/task_dependencies.py) | Tracks live in-memory native dependencies (`turn.rootTurnId`, `collabAgentToolCall` `wait` and `spawnAgent`) and verifies scope hashes for descendant blockers on Tasks handles |
| [`forms.py`](../codex_local_mcp/forms.py) | Single non-credential form policy for `user_input` and `elicitation` across native intake and all review routes (closed scalar schemas, size and choice limits, sensitive-term detection, URL-mode positive refusal) |
| [`approvals.py`](../codex_local_mcp/approvals.py) | Native approval intake, file proposal tracking and revision updates, path and permission validation, and one-shot delivery extracted from `service.py` |
| [`mcp_presentation.py`](../codex_local_mcp/mcp_presentation.py) | Server instructions and human-review notice, form and schema shared by both MCP adapters and `review` |
| [`profiles.py`](../codex_local_mcp/profiles.py) | Static frontend tool profiles (`full` and `core`). The broker always serves all 34 tools |
| [`operation_contracts.py`](../codex_local_mcp/operation_contracts.py) | Stable operation families, choices, effects, defaults, and examples driving the published tool contracts |
| [`operation_arguments.py`](../codex_local_mcp/operation_arguments.py) | Normalizes MCP and broker inputs to internal `request_id` decoding for fingerprints and plan-node bindings, restores legacy defaults only for historical fingerprint comparison, and checks the selected public contract |
| [`trusted_inputs.py`](../codex_local_mcp/trusted_inputs.py) | Schema subset validation for server-owned definitions only. External native forms stay restricted |
| [`catalog_guidance.py`](../codex_local_mcp/catalog_guidance.py), [`catalog_routes.py`](../codex_local_mcp/catalog_routes.py) | Generate profile-appropriate references and routing guidance without rewriting arbitrary native payloads |
| [`result_contracts.py`](../codex_local_mcp/result_contracts.py) | Wire and expanded output projections retaining required `result_version`, `ok`, and recoverable error fields |
| [`tools.py`](../codex_local_mcp/tools.py) | Normalization, broker dispatch, legacy replay, error annotation, and the dispatch allowlist for all 34 tools |
| [`results.py`](../codex_local_mcp/results.py) | Result envelopes (`result_version`, `ok`), size accounting, truncation, compact `tools/list` framing only, and response size limits (unrelated result budgets stay unchanged) |
| [`broker.py`](../codex_local_mcp/broker.py) | Starting, finding and stopping the broker; the private IPC transport |
| [`service.py`](../codex_local_mcp/service.py) | Broker facade owning live maps, background jobs, and task/control coordination across extracted domain modules |
| [`event_processor.py`](../codex_local_mcp/event_processor.py) | Ordered consumption of inbound native messages and disconnects on the broker event loop (malformed input, logical turn projection, progress gaps, disconnect cleanup), separate from read-side query and replay in `queries.py` |
| [`sessions.py`](../codex_local_mcp/sessions.py) | Native thread and session identity checks, `Scope` matching, per-thread `SessionTrust` invalidation fence, and reviewer mode mapping for one Codex connection |
| [`native_sessions.py`](../codex_local_mcp/native_sessions.py) | Passive native session discovery (`thread/list` without registering projects or starting work) and explicit stopped-root import validation and registration |
| [`operations.py`](../codex_local_mcp/operations.py) | Durable operation admission, execution, replay, failure settlement, cleanup, and `WorkspaceBusy` errors |
| [`operation_context.py`](../codex_local_mcp/operation_context.py) | In-memory operation delivery states (`before_write`, `native_refusal`, `acknowledged`, `unknown`, `partial_effect`) and child-write fencing |
| [`lifecycle.py`](../codex_local_mcp/lifecycle.py) | Task states and turn transitions. The only place that changes a task's status |
| [`extensions.py`](../codex_local_mcp/extensions.py) | Settings, subagents, fork/review/queue/goal and other native controls |
| [`backend.py`](../codex_local_mcp/backend.py) | The Codex app-server process, its permission profiles and the bounded event queue |
| [`contract.py`](../codex_local_mcp/contract.py) | Supported Codex and MCP versions, and which Codex methods are required or optional |
| [`store.py`](../codex_local_mcp/store.py) | SQLite persistence, schema versions and upgrades |
| [`projects.py`](../codex_local_mcp/projects.py) | Project identity from folder paths, stored project records and managed-worktree availability checks |
| [`authority.py`](../codex_local_mcp/authority.py) | Explains what a request would allow, and holds the one rule for who may accept it |
| [`decisions.py`](../codex_local_mcp/decisions.py), [`guidance_retention.py`](../codex_local_mcp/guidance_retention.py) | Structured questions and delegation contracts, and how long their records are kept |
| [`reconciliation.py`](../codex_local_mcp/reconciliation.py) | The report on what was requested, what happened and what is unknown after an interruption |
| [`outcomes.py`](../codex_local_mcp/outcomes.py), [`supervision.py`](../codex_local_mcp/supervision.py) | The outcome view for watching several tasks (with global `tasks_cursor` keyset paging, per-task outcome cursors, forward-carried cursors, and scoped pending-request continuations), and the small indexed tables behind it and behind decision receipts |
| [`pagination.py`](../codex_local_mcp/pagination.py) | Stateless HMAC-signed `page:` continuations (`Continuation`, `TaskScan`) bound to database identity, retention epoch, sort order, and scope, plus shared `outcome:` token signing and verification |
| [`queries.py`](../codex_local_mcp/queries.py) | Synchronous task listing (`list_tasks`, with a single-page project descriptor and path-identity verification cache capped at 200 projects), pending-request paging (`request_page`), and journal event waits (`events`) |
| [`children.py`](../codex_local_mcp/children.py) | Single-cursor `codex_subagents` sync (`discover`, `page`, `summaries`) fetching at most one native `thread/list` page per call without holding a transaction or family lock across native I/O, cycle detection during discovery, and watermarked delivery of cached descendants |
| [`evidence.py`](../codex_local_mcp/evidence.py) | Turn results: what Codex reported for a turn, with sources, and the artifacts that hold large content |
| [`evidence_pages.py`](../codex_local_mcp/evidence_pages.py) | Disposable layout-11 `evidence_offsets` index storing sparse, digest-verified UTF-8 byte offsets and terminal prefix pointers for large immutable `turn_results` JSON |
| [`artifact_cache.py`](../codex_local_mcp/artifact_cache.py) | Process-local, bounded LRU cache (at most 128 artifacts and 64 MiB) of fully checked artifact bytes, used by `evidence.py` |
| [`incidents.py`](../codex_local_mcp/incidents.py) | `incident-export`: the structure of a task without its content |
| [`retention.py`](../codex_local_mcp/retention.py) | The operator's `backup` and `prune` commands: plans, protected data, removal |
| [`processes.py`](../codex_local_mcp/processes.py) | What is remembered about work that was running when contact with Codex was lost, and the scan of an old journal for unfinished commands |
| [`plans.py`](../codex_local_mcp/plans.py), [`execution_plans.py`](../codex_local_mcp/execution_plans.py) | Plans: checking a plan and deciding which steps may run (no side effects), and storing and starting the steps through the normal operations |
| [`resources.py`](../codex_local_mcp/resources.py) | Family usage accounting and budgets: counters, admission reservations, cooperative stops (including bounded retry state for unsent budget interrupts) |
| [`worktrees.py`](../codex_local_mcp/worktrees.py), [`managed_worktrees.py`](../codex_local_mcp/managed_worktrees.py) | The restricted Git helper that prepares, hands off and removes worktrees, and its connection to projects, reservations and artifacts |
| [`procscan.py`](../codex_local_mcp/procscan.py), [`workspace_processes.py`](../codex_local_mcp/workspace_processes.py) | Linux only: finds leftover Codex sandbox processes of a project by reading `/proc`, and holds the project while any exist. Never signals a process |
| [`security.py`](../codex_local_mcp/security.py) | Path checks, private files and folders, redaction |
| [`config.py`](../codex_local_mcp/config.py) | Settings validation, deferred executable lookup for `serve` and broker identity |
| [`platforms.py`](../codex_local_mcp/platforms.py), [`windows.py`](../codex_local_mcp/windows.py) | OS-specific locking, process, stdio and Win32 named-pipe/ACL code |

## Lifecycle

- The MCP client starts `server.py serve`. After validating settings, the frontend handles legacy `initialize`, modern `server/discover` and each profile's `tools/list` locally. Discovery requires neither a Codex installation nor a running broker.
- Before the first broker request, the frontend resolves the configured executable and checks access. It reuses that path for the broker identity and subsequent requests. It connects to an existing broker or starts one under a startup lock so two clients cannot start competing brokers. The broker runs detached, so it survives the client.
- The broker starts `codex app-server` on demand. One app-server hosts all conversations.
- `server.py stop` asks the broker to shut down and waits until the process has exited. On shutdown, the broker stops Codex.
- The broker records a fingerprint of the server version, settings and canonical effective Codex home (`CODEX_HOME`, or `~/.codex` when unset or empty), and runs `codex app-server` with that captured home. A client with a different fingerprint is refused before any tool runs, while `server.py stop` and the health report remain reachable.
- The tool profile (`--tool-profile full` or `core`, default `full`) is a frontend option fixed per connection and is not part of the broker's identity, so frontends with different profiles and the same settings share one broker.

## A conversation, step by step

```mermaid
sequenceDiagram
    participant Main as Main agent
    participant Bridge as Broker
    participant Codex as Codex
    Main->>Bridge: codex_start(prompt)
    Bridge->>Codex: thread/start + turn/start
    Bridge-->>Main: task_id
    Codex->>Bridge: ask_parent(question)
    Note over Bridge: store the pending request
    Main->>Bridge: codex_events(task_id, cursor)
    Bridge-->>Main: events + pending request
    Main->>Bridge: codex_respond(pending_request_id, text)
    Bridge-->>Codex: result of the original tool call
    Codex->>Bridge: progress, changes, final message
    Main->>Bridge: codex_get(task_id)
    Bridge-->>Main: status, summary, files, commands
```

`thread/start` registers `ask_parent` as a dynamic tool, adds short subagent instructions, and selects the restricted permission profile. When Codex calls `ask_parent` or asks for an approval, the broker keeps Codex's original request ID and gives the MCP client its own pending-request ID. The answer becomes the result of that exact call, so Codex continues within the same turn.

The server never calls the main agent's model itself. The main agent has to poll `codex_events` (or use `wait_seconds`) to see progress. Progress notifications and form prompts are used when the client supports them, but nothing depends on them.

## IDs and delivery guarantees

| ID | Meaning |
|---|---|
| `task_id` | The bridge's handle for a conversation (including verified subagents and imported sessions) |
| `thread_id` | Codex's own conversation ID |
| `turn_id` | One round of work within a conversation |
| `operation_id` | Duplicate-protection key for a keyed state-changing action (`codex_projects` is keyless). Older `request_id` inputs are still accepted where applicable |
| `pending_request_id` | Handle for one live question or approval in `codex_respond` and `codex_review_request`. Older `request_id` inputs are still accepted where applicable |
| event `cursor` | Exclusive position in this broker's event journal |
| history `cursor` | Opaque page token from Codex's history APIs (not an event cursor) |

- Task state and received events are committed to SQLite together.
- New `tools/list` input schemas publish only `operation_id` for keyed state-changing actions and `pending_request_id` for `codex_respond` and `codex_review_request`. `codex_projects` selection and creation remain keyless. Older `request_id` inputs are still accepted where applicable for the matching role, and supplying both names together requires equal values.
- A repeated operation key with unchanged arguments returns the saved acknowledgement. After uncertain delivery, inspect the original operation or request before acting. Reuse an `operation_id` only with unchanged arguments when safe. Expired keys remain reserved. An operation whose outcome is unknown is marked `uncertain` and never replayed automatically.
- After a client reconnect, replay events from the saved cursor; nothing is lost.
- After a broker or Codex restart, active tasks become `needs_resume` and pending requests expire. `codex_resume` reloads the conversation and reconciles its latest turn from Codex's history. Events that Codex streamed but the broker never received cannot be reconstructed; Codex's persisted history can be paged with `codex_history`.
- Reading Codex's output and processing events are separate tasks. Handling a subagent event can therefore query Codex without blocking responses.
- `pagination.py` issues stateless signed `page:` cursors bound to database identity, retention epoch (advanced before maintenance `VACUUM`), order, and exact query scope. Deletions leave tombstones, inserts newer than a scan watermark do not shift active pages, and project/path access is rechecked on every page. Legacy numeric offsets remain available only to enter a scan without a cursor.
- Changes to a task go through `lifecycle.py` and update single fields of the newest record. A slow call to Codex can therefore never write an old copy of a task over newer events. Results such as the diff carry the ID of the turn they belong to.
- A project is reserved through *workspace claims* stored in the database, not through the task status alone. A queued instruction or an active goal therefore keeps the project reserved between turns and across restarts. When a turn ends, the broker checks Codex by itself and releases the claims that Codex confirms are finished. See [Why a project stays busy](tools.md#why-a-project-stays-busy).
- `operation_context.py` tracks delivery evidence (`before_write`, `native_refusal`, `acknowledged`, `unknown`, `partial_effect`) independently of error code and retry policy, and fences child writes after rejection. An unsupported queue add or pre-send budget refusal restores the prior reservation and claim only if still current, a native error reply records `native_refusal` (sent, not eligible for blind resubmission), uncertain or partial delivery holds the reservation, and acknowledgement records acceptance before refresh. An operation receipt can remain `uncertain` even after reservation restoration.
- `sessions.py` enforces live authority through `SessionTrust`, established only by a verified `start`, `resume`, or `fork`. On ingress, the reader fences invalidations synchronously on the broker event loop before the ordered event worker can await child discovery, without taking a family or writer lock or awaiting another native message. `thread/settings/updated` (when settings are missing or fail `Scope.matches`, including missing `environments`), `thread/closed`, and `thread/status/changed` with `notLoaded` or an invalid status invalidate only that thread by advancing its revision sequence. Invalidation removes the live `Scope`, unloads the task, bumps `protocol_epochs`, drops cached `native_observations` and `file_proposals` for that thread, optionally quarantines the task, and expires affected live approvals. `incoming` holds only non-droppable entries bounded by the event queue budget, and disconnect `reset()` clears `live`, `revisions`, `incoming`, and loaded tasks. `write_guard` snapshots `(generation, sequence)` before thread-scoped mutations, and a later resume never makes an earlier write valid again.
- `native_sessions.py` scopes each call to one authorized project directory with `register=False` during discovery. Only `_register` writes the project and task registry inside one SQLite transaction, with no `await` between the final ownership recheck and registration.
- `operations.py` holds `admission_lock` only for short reservation and cleanup transactions and never across native I/O or a family lock. `submit` checks `operation_tombstones`, stored `operations` rows, shutdown state, and `admissions` before reserving a new key in one transaction, with no suspension before registering the worker task. Each control runs under its per-family lock (bypassed by `codex_interrupt` and `codex_worktrees`), and `_acknowledge` or `_failure` commits the receipt and `resources.finish` together in one transaction. Cleanup in `finally` reacquires `admission_lock` to delete the `admissions` row and pop `project_operations[key]` unless `managed_worktrees.retained(key)` retains it. `FamilyLocks` tracks active holders and queued waiters in a `Counter` (`_users`) before suspending on `asyncio.Lock`, because `Lock.locked()` can be `False` during handoff to a queued waiter. On normal exit, error, or cancellation, its `finally` block decrements `_users[lock]` and removes the entry from `_users` and the dict only when zero users remain and the stored lock matches, preventing per-operation or idle-family registry growth.
- `lifecycle.py` separates observed turn identity from known progress, avoiding redundant task decodes. Claim reconciliation freezes a `ClaimObservation`, classifies it purely in `reconciliation.py` and applies updates synchronously only while revisions match.
- `tools.py` reads shared contract definitions from `operation_contracts.py` (stable operation families, choices, effects, defaults, and examples) and `trusted_inputs.py` (server-owned schemas only), publishes only `operation_id` and `pending_request_id` in new schemas while still accepting older `request_id` inputs where applicable, and keeps `codex_projects` selection and creation keyless. `catalog_guidance.py` and `catalog_routes.py` generate profile-appropriate guidance without rewriting arbitrary native payloads, and `result_contracts.py` defines output projections retaining `result_version`, `ok`, and recoverable error fields.
- `operation_arguments.py` normalizes MCP and broker inputs into the internal `request_id` spelling so stored fingerprints and plan-node bindings remain independent of published field names. It drops literal defaults copied from other branches (including legacy `confirm_stopped: false` and `user_requested: false`) before computing the fingerprint, and keeps permissive wire decoding until the broker checks `operations` and `operation_tombstones`. For an existing keyed entry in `operations` or `operation_tombstones`, receipt lookup takes precedence over stricter closed-schema failures from `operation_arguments.check`, preserving existing receipts, conflicts, uncertainty records, and expired-key tombstones. `legacy_operation_arguments` restores legacy and contract defaults solely to compare historical fingerprints during replay, never for execution.
- Starting work takes a short global lock, only to check the limits and record the operation key. Calls to Codex then run under one lock per task family. Interrupts and answers bypass that lock, so a slow call for one project does not delay stopping another.
- On macOS and Linux, each frontend-to-broker Unix socket request shares one deadline across connecting, sending and waiting for the reply (90 seconds for tool calls, 2 seconds for internal `ping`), with at most 1 second to close. The broker allows 10 seconds to read a request, 5 seconds to deliver its response and 1 second to close, so a stalled client cannot block `stop` or shutdown.
- `mcp.py` and `mcp_output.py` bound each stdio connection to `12` in-flight requests (`8` ordinary max, `10` ordinary plus review/list max, `2` urgent slots reserved for input, cancel, interrupt, and recovery). One ordered blocking writer thread (`mcp-stdout`) isolated from the event loop holds at most `12` response frames and `64 MiB` serialized bytes (including the active write), plus a separate reserve of `256` small protocol or error frames up to `2 MiB` combined (exhausting that reserve closes the session). Stalled output aborts after `5` seconds without progress, and closing gives a `1`-second EOF drain grace period (neither is a per-call deadline or delivery assurance). Pre-dispatch overload returns `frontend_overloaded` (JSON-RPC `-32050`, `retryable: true`, `uncertain: false`). A lost connection after dispatch requires inspecting task/events and the original operation rather than starting new work.
- Outbound messages to Codex are bounded by a 30-second limit covering waiting to send, sending and (for requests) waiting for the reply. A timeout before anything is written is retryable, whereas a timeout while writing closes the shared Codex connection and triggers recovery so one stuck write cannot block other task families.
- When a cooperative soft-limit budget stop fails before its interrupt is sent to Codex, the broker retries after 1, 2 and 4 seconds (up to 4 attempts in total) while the same task, turn, Codex connection and active stop remain current; uncertain interrupts are reported in `budget_stop.interrupt` and never repeated automatically.
- Events from Codex wait in a bounded queue (1,024 events or 4 MiB). When it is full, only streamed progress deltas are dropped, and a `bridge/event_gap` marker is journaled. If the protected events alone would exceed the limit, the broker disconnects from Codex and the active tasks become `needs_resume`. `AppServer._dispatch_events` yields with `await asyncio.sleep(0)` after `16` consecutive queued events (`EVENT_DISPATCH_BATCH`) or `10 ms` (`EVENT_DISPATCH_SECONDS`) when more events remain queued, so the reader task can deliver RPC replies even under a continuous backlog of ready callbacks.
- A message from Codex that this version does not understand is contained to its own task where that is safe. A malformed request is rejected and grants nothing.
- Every tool result stays under 8 MiB. Long lists are paged and large requests are summarised, with the full content available on request.
- The database carries a schema version. An upgrade runs in one transaction after a backup has been made; if it fails, the previous state is kept.
- Each task and pending request is stored as one JSON record. The fields that are looked up often (Codex's conversation ID, parent and root task, status, project) are also stored in indexed columns, and both are written in the same transaction. Finding the task that an event belongs to is therefore one index lookup, however long the history is. A conversation ID can belong to only one task; the database enforces this.
- Large output is stored once. An artifact that holds output from the journal is a reference to the journal event; only file content, which is not in the journal, is stored separately. A read checks a captured artifact's full size and SHA-256 once per broker run and serves later pages from the checked copy in memory (except journal artifacts from nested turns, which are rebuilt and checked on each read), while every read checks task ownership and source-event identity and live files are re-read and checked on every page. A journal event cannot be cleaned up while an artifact still refers to it.
- Cleaning up is never automatic. `prune` works on a stopped broker, from a plan that is checked again before it is applied. A removed operation result leaves a small marker behind, so its key can never run the work a second time, and a cursor into removed events gets an explicit error.
- Every answer to a request leaves a decision receipt: which request, which proposal hash, which decision, when, and through which channel. The channel is set by the trusted adapter (client prompt or terminal), never by tool arguments. A receipt is a record, not a reusable permission.
- `approvals.py` commits intake and proposal updates synchronously with the affected request `revision` and `proposal_revision`. No SQLite transaction crosses an `await`, and approval paths never acquire admission or family locks. Delivery claims `pending` to `answering` before yielding, then rechecks live trust, proposal hash, request revision, execution binding, `scope_hash`, and form hash/expiry under the native writer lock inside `before_send` and `check_write`. It stores the decision receipt before sending and commits `answered` and the journal event after.
- `event_processor.py` applies ordered native messages and disconnects on the broker event loop, separate from read-side task listing, request paging, and journal replay in `queries.py`. `backend.py` (`AppServer`) owns the reader, event queue, and worker, `sessions.py` (`SessionTrust`) fences and revokes authority at ingress, `approvals.py` owns request intake and proposal binding, `lifecycle.py` owns turn revisions, claims, and request expiry, `resources.py` tracks usage, and `service.py` stays the facade owning live maps and background jobs. Event dispatch checks the captured generation and session revision before using a request or proposal, rechecks ownership after child discovery (adoption holds its own lock), and acquires no admission or family lock so events can precede or follow a control acknowledgement. Child discovery, queue reads, and deletion scans run outside SQLite transactions, while each notification commits its logical turn, journal entry, and projections together. Completion also serves late acknowledgements and clears only matching review and proposal state. A progress gap marks evidence incomplete, a protocol error revokes and quarantines the affected task's session, and disconnect clears session and live state and expires `pending` and `answering` requests before waking observers.
- `execution_results.py` pins the first non-`inProgress` revision from `turn_results` for the acknowledged turn (capturing once if missing for older bridges) while verifying the operation receipt and `acknowledged_turn` snapshot. Active handles protect their bound turn from pruning until expired under operator retention policy.
- `evidence_pages.py` stores sparse, digest-verified UTF-8 byte offsets for immutable `turn_results` rows larger than 16 KiB in the disposable `evidence_offsets` table (layout 11 stays unchanged), reading requested slices via SQLite incremental blob I/O. The original JSON, canonical hash, array order, result ID, retention, and expiry stay authoritative. Database triggers invalidate affected entries on `INSERT`, `DELETE`, and `UPDATE`, including during rollback to `v0.4.0`, and a missing or damaged index triggers a one-time verified rebuild (including historical unindexed rows).
- `protocol_tasks.py` enforces CAS `revision` checks and terminal immutability on execution metadata (up to 1,024 records, 64 KiB each, 128 input history entries, 24-hour terminal retention). Terminal writes compact only live-input fields (`item_id`, `form_hash`, `expires_at`, `deny_only`) when needed to stay within 64 KiB, and namespace maintenance runs inside a transaction.
- `task_dependencies.py` updates in-memory turn lifetimes synchronously after turn projection commits. Each scope check reconstructs the full live path (`task_id`, `thread_id`, `turn_id`, `session_id`, `verified_generation`, and trust revision) and hashes it into `scope_hash`.
- `forms.py` omits unsupported or sensitive prompts before inbox projection, event journaling, or `raw_requests` can retain them. `approvals.py` stores only redacted scope metadata and a warning marker.
- Watching tasks does not read history. Each change to a task, request or reservation advances a per-task counter in the same transaction, and the outcome view compares counters.
- Errors carry a stable code from one table in `security.py` (`BridgeError.CODES`). The broker sends the code to the MCP adapter together with the message, so the adapter never has to interpret message text.

## Native subagents

`codex_delegate` asks the parent conversation to use Codex's own subagent tools. When a new child appears (through an event or `codex_subagents`), the broker checks that its parent chain reaches a task it owns and that its directory is inside the parent's project. It then resumes the child with the same permission profile and verifies Codex's acknowledgement. The child gets its own `task_id`, and its events and requests are tagged with parent and root IDs. After a backend restart, known children are checked and subscribed again.

## Why the Codex app-server

The app-server protocol is the only Codex interface with typed, two-way approvals and questions, persistent threads, history paging and native subagent metadata. Alternatives were evaluated:

| Alternative | Why it was not used |
|---|---|
| `codex exec --json` / `exec resume` | Good for batch jobs, but has no interactive approval channel |
| Official Codex SDKs | Viable. The TypeScript SDK wraps `codex exec`; using the protocol directly avoids a second runtime and keeps request routing explicit |
| Sharing the user's existing app-server daemon | Would take ownership of a daemon the user may rely on and expose its wider thread list |
| Driving the terminal UI | Screen scraping and synthetic keystrokes lose typed request IDs and decisions |
| The old `codex mcp-server` | Removed from current Codex versions |

Request and response shapes are checked against the schema generated by the installed Codex (`scripts/check_protocol.py`). The messages that the bridge really sends are recorded by the tests and checked the same way. CI runs this check with the tested Codex on every push and pull request and before publishing, records a SHA-256 hash of the generated schema bundle, and runs it weekly with the newest Codex without blocking.

## Historical compatibility and retirement policy

- Receipt fingerprints, retained operation keys, and tombstones have a longer lifetime than discovery aliases. Preserve single-outcome replays for old retries, conflict errors when arguments change, uncertain-outcome inspection, and expiry semantics including rollback.
- Retain SQLite migrations and all five supported MCP negotiation paths (`2024-11-05`, `2025-03-26`, `2025-06-18`, `2025-11-25`, and `2026-07-28`) until a deliberate compatibility-window change is backed by tests with historical installations, allowlists, upgrade and restore checks, and a documented migration.
- Normalize native `guardian_subagent` to `auto_review` at ingress in `sessions.py`.
- Keep Linux process and orphan verification (`procscan.py`, `workspace_processes.py`) and Windows transports (`windows.py`, `platforms.py`) until equivalent protection is demonstrated.
- Presentation-only aliases and unused implementation details may retire separately once references and intentional re-exports are checked.
- No fixed retirement date is set for these compatibility paths.
