# Security model

English | [简体中文](security.zh-CN.md) · [Back to README](../README.md)

Codex MCP is a **local, single-user** integration. It assumes the main agent, the broker and Codex all run under your own operating-system account. It protects against accidental misuse, prompt or argument injection, the wrong directory being used, and remote callers. It does **not** protect against a malicious program already running under your account. Such a program can read your files anyway.

## Local communication only

- The MCP client talks to `server.py serve` over stdin/stdout.
- `serve` talks to the broker over a **Unix socket** (macOS/Linux) or a **named pipe** (Windows). There is no TCP/HTTP listener.
- Unix sockets are mode `0600` in a `0700` folder, and the peer's user ID is checked. Windows pipes have an explicit DACL for your account and SYSTEM, reject remote clients, and check that the peer process belongs to your account and is not restricted.
- Before any tool runs, the broker checks that the client matches its identity, which includes the effective Codex home (`CODEX_HOME`, or `~/.codex` when unset or empty) alongside the server version and settings.
- The broker accepts only nine internal routes (`ping`, `health`, `tool`, `review`, `mcp_tasks`, `stop`, `v04_subagents`, `native_discovery`, and `v04_plans`). There is no raw Codex protocol passthrough, no shell tool, and no unsupported grant.
  - `ping` returns the broker PID and configuration identity, `stop` requests shutdown, and `health` returns a read-only snapshot of versions and settings for `doctor` (never task content or credentials).
  - `tool` dispatches the selected profile's registered operations. `full` exposes `29` tools, `core` exposes `16` tools (restricting `codex_list` to `source: "bridge"` and hiding `codex_plans`), `v0.4-full` retains `34` tools, and `v0.4-core` retains `17` tools.
  - `review` handles local CLI and MCP elicitation replies after human interaction. It requires `review_revision` to confirm the live request matches the displayed revision and proposal hash (for command and permission approvals). The route itself grants no reviewer authority and is not a security boundary against the same OS account.
  - `mcp_tasks` handles MCP `2026-07-28` Tasks.
  - `v04_subagents` serves legacy `v0.4-*` `codex_subagents` snapshots only.
  - `native_discovery` serves canonical `full` passive native listing only (internal `codex_sessions` with `action: "list"`).
  - `v04_plans` is a private legacy adapter for `v0.4-full` `codex_plans` with `action: "submit"` only. Legacy `inspect`, `list`, and `cancel` remain on `tool`, and `v0.4-full` rejects `validate` and rejects `settings` on `action: "start"` nodes for new submissions.
- Frontend profile selection and allowlisting (including `--tool-profile core`) are **not a security boundary**. They run in the MCP frontend, separate from the broker, and only filter what one connection lists (including restricting `codex_list` to `source: "bridge"`). All `29` current tools stay available through a `full` frontend and the command line (`server.py call --tool-profile ...`). Behind the frontend, the broker holds and dispatches shared operation identities.

## Project boundary and sandbox

Each task is bound to one project directory chosen by the main agent. Choosing a directory grants Codex access to it. Project directories and extra [toolchain paths](configuration.md#toolchain-paths) share these restrictions.

- Use absolute local paths without `..`, symbolic links, Windows junctions or other reparse points. UNC and device paths are refused.
- Your home directory and its ancestors, including the filesystem root, are off limits.
- The broker's state directory, `~/.ssh` and `~/.aws` are protected, including everything inside them and every directory containing them.
- The operator's settings file and `auth.json` in the effective `CODEX_HOME` are protected, including their enclosing directories.

Checks cover both the protected paths and their resolved targets. A dedicated subfolder under your home or `CODEX_HOME` can qualify if it avoids these boundaries. On macOS, the server recognises the root-owned `/tmp`, `/var` and `/etc` aliases only when they point to their standard locations under `/private`. It checks the canonical path and grants no additional reads for the alias.

Every Codex conversation uses a **named Codex permission profile** created for this server.

- The project is the only workspace root, with `read` or `write` access.
- Commands can read minimal system runtime paths, the exact Codex executable and any `toolchain_paths` that pass validation again at launch.
- The server's state folder and settings file are explicitly denied.
- Network access for commands is off unless an approval allows it.

Before sending any work, the server checks that Codex confirmed this profile, the exact native thread and session identity, the working directory, the single local environment and its workspace root, the `on-request` approval policy, and a recognized, permitted approval reviewer. If anything differs, or if an unknown reviewer or wrong native identity is reported, it refuses to start or trust the session. It never falls back to full access or disables the sandbox.

A restart, `thread/closed`, `notLoaded`, or missing or conflicting settings (including partial `thread/settings/updated` snapshots that omit `environments`) drop live trust for the affected thread and require fresh verification (`codex_resume`). Affected live approvals expire when trust is invalidated, and a pending decision must not be resent.

Observed `account/updated` or successful `account/login/completed` notifications (excluding `success: false` and reviewed same-owner `workspaceRoutingReady` on supporting builds such as `0.180.0`) advance a broker-local `account_epoch` without storing raw account secrets, drop live session authority, expire pending requests and forms, invalidate affected history, subagent, and discovery cursors, and hold workspace claims through uncertainty (quarantining active, pending, or claimed tasks). Incoming requests delivered from a stale account or connection generation are rejected with `-32601` (`Native account changed before request delivery. No permission granted`), stale notifications are dropped, and `account/*` methods are never attributed to a thread (unsupported `account/*` requests return `-32601`). Observed account changes during waits or scheduled plan work trigger scope rechecks, and users may have to verify affected tasks with `codex_resume`. Unattended or unobserved account switches are outside this guarantee. On `0.180.0` and newer, native listing, import lookup, and explicit `codex_subagents` `refresh: true` send `currentAccountOnly: true` (plus `includedThreadIds` on targeted lookups) and never broaden a refused filter, while treating `currentAccountOnly` as a visibility filter rather than identity proof or isolation of all shared local history. Family safety scans omit those filters so they still see all descendants. Blocked or revoked owners require explicit `codex_resume`, which rechecks scoped root membership when supported before rejoining.

Independent tasks cannot work in overlapping directories at the same time. Codex's own subagents are adopted only after the server checks that their parent chain leads to an owned task and their directory is inside the parent's project.

The sandbox limits Codex's tool commands, not the Codex process itself. Codex still needs its credentials and network access to reach the model service. External MCP servers and plugins configured in Codex are **disabled** for bridge tasks unless you set `allow_external_tools = true`. They do not obey the project sandbox.

On Linux the server reads the process list (`/proc`) of your own user account to find Codex sandbox processes that are still running in a project. It reads only the name of the process, the two folder arguments of Codex's sandbox and the start time. It does not store command lines or environments, and it never signals a process. Set `sandbox_process_check = false` to turn this off.

### Worktrees

Only `inspect` works on `codex_worktrees` without `worktrees = true`; every other action is off by default. The server itself runs Git outside Codex's sandbox to inspect, create, hand off and remove worktrees. It therefore treats the repository as data that a task may have changed:

- Git runs without a shell, with your system and personal Git configuration ignored, hooks and the file-system monitor disabled, and the worktree's Git directory named explicitly instead of read from the `.git` file in the worktree.
- Repositories whose configuration could make Git run a program or read data from elsewhere are refused: filters, included or conditional configuration, program settings, object alternates, sparse checkouts and partial clones. The configuration is checked again right before each Git call.
- While any task works in the main checkout (which can change the repository's configuration), the server does not run Git on its worktrees.
- Folders are created only where you expect them, never through a symbolic link, and a worktree is removed only when it holds nothing that could be unsaved work. The server never merges, pushes or forces.

Tasks in a worktree get no access to the repository's shared Git folder, so they cannot change another worktree's branches or the repository's configuration.

### Budgets

Budgets only limit what the server admits and stop work cooperatively. They do not change your Codex plan, buy anything or show costs, and a stop does not undo commands that already ran.

## Approvals

Codex enforces its policies; the server only routes the requests. A *positive* answer to an approval, a user question or an external form requires one of these:

1. a human answering the client's form prompt (`codex_prompt_human` with `pending_request_id`, no caller-supplied answer or authorization), or
2. a human using the terminal command `server.py review REQUEST_ID`, or
3. the operator setting `approval_relay = true`, which delegates this trust to the main agent.

Passive inspection through `codex_requests` with `view: "details"` and `pending_request_id` never prompts and never escalates to human review, even when `offset` is omitted and the client supports forms. Caller text never counts as human consent. During `0.5.x` migration, explicit `--tool-profile v0.4-full` and `--tool-profile v0.4-core` retain `codex_review_request`, where `mode: "details"` or any `offset` (including `0`) reads passively, `mode: "prompt"` forbids `offset`, and omitting both keeps the legacy interactive path.

The main agent can always deny, and can always answer `ask_parent` questions, which provide context rather than permission. On `codex_plans` `action: "inspect"`, `handoff_from` only names eligible direct same-project completed dependency nodes for an exact live `ask_parent` question, grants no authority, is never persisted in `submit` or `cancel` receipts, and is withheld after stale scopes, account switches, lost in-memory verification, broker restarts, `handoff: false`, pending approvals, or incomplete evidence. `approval_mode` set to `inherit` leaves reviewer choice to native Codex, including automatic review where eligible (`auto_review` or legacy `guardian_subagent`). On Codex `0.180.0`, inherited review can use automatic decisions on eligible write sessions ([upstream release](https://github.com/openai/codex/releases/tag/rust-v0.180.0)). Do not treat `inherit` as a guaranteed human reviewer. For sensitive or human-supervised inspection, explicitly set `access` to `read` and `approval_mode` to `ask`. *Approve for me* (`approve_for_me`) uses Codex's own automatic reviewer and never fabricates an approval.

Further restrictions:

- Only one-shot approvals are supported. There are no session-wide approvals, rule changes or persistent network rules.
- Command approvals for network destinations carry a notice in `review_warning` on passive details and summaries, matching the human form and terminal notice. Prewrite network approvals bind the exact displayed destination at send. The notice preserves the requested host and protocol and avoids inventing a port. A single decision may release several queued connections to that destination, yet it is never a session grant, never treats a missing command or showing a prompt as consent, and grants nothing on denial. Only a reviewed human decision or explicitly enabled `approval_relay` (where applicable) may approve.
- The bridge does not advertise experimental `requiredHumanApproval`. A [managed `humanCommand` checkpoint](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/app-server/README.md#managed-human-command-checkpoints) requires a capable trusted native client and a fresh human decision for each callback. Automatic review, `approval_relay`, saved grants and ordinary form approvals cannot substitute. Ordinary callbacks with an older omitted `kind` remain ordinary even when a valid callback ID is present. Users must use a supporting native client for that step.
- A file approval is accepted only if every path it affects is inside the project: the changed file, the destination of a rename, and any requested root. Symbolic links are resolved before the check. A patch in an unknown shape cannot be accepted.
- A file approval is bound to the exact patch that was shown, through a hash. If Codex changes the patch before the answer is sent, the answer is rejected and the request stays open for a new review. The check is repeated at the moment the answer is written to Codex.
- A file change in which the server hid a value that looked like a credential can be accepted by a person only, in the client's prompt or the terminal review, which both show the warning. `approval_relay` does not cover this case. The reason is simple: the reviewer cannot see what is hidden, and only the person can know whether that is acceptable.
- Every answer leaves a decision receipt that says through which channel it came (client prompt, terminal, relay, the main agent's denial, or Codex's own reviewer). The channel is set by the server's own adapter, not by anything the main agent can write. A receipt holds no answer text and no file content, and it is not a permission for later requests.
- An answer that grants nothing counts as a denial, whatever its exact form.
- Permission grants must be a subset of the request, apply to the current turn only, and stay inside the project.
- Requests expire when the turn ends, when Codex restarts, when the thread reports `thread/closed` or `notLoaded`, or when missing or conflicting settings invalidate the thread's live trust. A pending decision must not be resent after invalidation. Re-verify the session with `codex_resume` and let Codex ask again. Dismissing a prompt, a timeout or a missing UI never approves anything.
- One non-credential form policy covers `user_input` and `elicitation` across every review route. Heuristic detection catches recognized fields and inputs, though it cannot identify every secret. Unsupported, secret, sensitive, or changed ordinary forms (including URL-mode positive acceptance) are refused, keeping at most a sanitized pending placeholder with a warning and safe `decline`/`cancel` paths for `elicitation` (and denial for approvals and permissions). Users must never paste credentials or payment details into ordinary forms. Direct people to native Codex or the provider workflow.
- On MCP 2026-07-28 the same rules apply. Issued forms require declared form support, expire in 5 minutes, and are single-use. Tool arguments can never carry a human answer. The `python3 server.py serve --task-mode acknowledgment` option changes admission only (returning the ordinary bridge record with `id`, leaving existing Tasks handles working, and transferring no consent). Passive blockers (no issued actionable key, such as `parent_question`, turnless `elicitation`, answers in progress, unverified scopes, or clients without form capability) stay `working` with omitted `inputRequests`, while `input_required` appears only with one or more issued actionable form keys. Mixed child blockers retain each child's scope and owner, and `tasks/update` applies only to issued keys. `parent_question` uses `codex_respond` with the server-issued `pending_request_id` and `response.text` without a human form or consent transfer. Active `tasks/update` inputs keep current identity, authority, expiry, and one-shot checks (obsolete keys may be skipped only on Tasks updates, never on inline reviews). A confirmed sent review near the 5-minute expiry returns its stored receipt instead of appearing failed when expired, while partial or uncertain delivery stays `uncertain: true` for inspection without blind retry. Modern `codex_prompt_human` continuations stay separately bound to `requestState`, their single key and `pending_request_id` (and `codex_review_request` keeps its original `mode` binding on `--tool-profile v0.4-full` and `--tool-profile v0.4-core`). Cancelling an MCP task interrupts the turn and approves nothing.

## Credentials

The server never opens Codex's authentication files, exports tokens, or logs in or out. `codex_status` reports only whether you are signed in and the sign-in type. Do not put passwords, tokens or keys in prompts or answers.

The version, schema and [stdio compatibility checks](development.md#optional-compatibility-checks) run with fresh temporary homes and an allowlisted environment. They need no account and start no model turn. The broker's normal Codex process still uses your configured home and sign-in. By default `doctor` may ask a running broker about sign-in status.

## Stored data

The state folder holds a SQLite database with task records and an event journal (prompts, Codex messages, command output and diffs), copies of images you attached, and `broker.log`. When a turn finishes, the content of the files it changed can also be saved there, so that a [turn result](tools.md#turn-results-and-artifacts) can show it later.

- Common secret patterns (API keys, bearer tokens, JWTs, `password=` and similar) and sensitive field names are redacted before storage and before results are returned. Pattern-based redaction cannot catch every secret.
- Codex's raw private reasoning is never stored.
- Saved history (`codex_history`) exposes visible content only. It omits hidden, private, internal, or unshown moderated records and fields, raw reasoning markers, credentials, credential-bearing or signed URIs, non-HTTP(S) `url` fields, tool arguments, arbitrary MCP structured results, and structured `webSearch` `results`. Lexical path masking hides unrelated absolute paths and `..` segments as `[PATH]` while leaving `/dev/null`, relative paths without `..`, and project-scoped paths usable. `collabAgentToolCall` exposes `agentsStates` only for registered receivers in the same session, project, and task family. Images matching recognizable private or credential byte patterns are rejected without modifying bytes, and HMAC-SHA256 stamps bind entries (including hidden fields) without publishing plain hashes of hidden fields. Inspect omitted or sensitive items in native Codex where necessary.
- Transient `item/mcpToolCall/progress` notifications are never journaled or echoed verbatim. Only bridge-rendered short phases, percentages, counts, or a generic fallback appear in memory while the verified native item runs, and `item/reasoning/textDelta` and `thread/realtime/outputAudio/delta` are suppressed via `capabilities.optOutNotificationMethods` when supported (and dropped locally), leaving lifecycle, approval, accounting, and public status events intact with no `requiredHumanApproval` or grant expansion.
- Answers to questions are not journaled by the server, although Codex may include them in its own history.
- The database has a schema version. Before an update changes its layout, the server saves a private backup next to it (`state.sqlite3.pre-v*.bak`; the newest three are kept). A database written by a newer version is refused and left unchanged.
- File content is read only for files that Codex reported changing, inside the task's project. Pattern-based redaction works on text only: valid UTF-8 text is redacted like everything else, and JSON text is redacted field by field. Content that is not valid UTF-8 (such as an image or another binary file) is stored and returned byte for byte without redaction, with `content_redacted` set to `false`. A reference to a changed file is refused when the file no longer matches what the turn produced. The hash of the unredacted file stays inside the database and is never shown.
- Captured artifacts are checked in full (size and SHA-256) on their first read and kept only in the broker's process memory, never on disk (at most 128 artifacts and 64 MiB in total, least recently used dropped first, emptied when the broker stops or restarts). Stored content that is already damaged fails on its first read with `artifact_version_mismatch` (`Captured artifact failed its integrity check`), and live files (`live_file`) are still re-read and checked on every page. If stored database bytes or a journal event's content is damaged in place after its checked copy is kept in memory, the broker keeps serving the checked original bytes — never the damaged ones — until that copy leaves memory or the broker restarts, when the next read fails with `artifact_version_mismatch`.
- Nothing is encrypted. Apart from old upgrade backups, nothing is deleted automatically. Treat the state folder, its backups and Codex's own history in `~/.codex` as sensitive.
- `server.py incident-export` writes the structure of a task for a bug report. It leaves out all content (prompts, output, paths, commands) rather than trying to find secrets in it, shows a preview first, and writes only what you confirmed.
- You decide what is kept. `server.py backup` makes a checked copy, also while the broker is running. `server.py prune` removes old data, but only after it has shown a plan, and never data that a running task, an open approval or an unresolved operation still needs. Idle recovered tasks become eligible for operator `prune` only once the terminal turn ledger matches and all other retention protections clear, while immutable results stay pinned across restarts and unknown writes do not automatically free their reservations. The main agent cannot run either command. See [backing up and cleaning up](installation.md#backing-up-and-cleaning-up). Do not copy or delete the database files by hand while the broker is running.

## Reporting vulnerabilities

See [SECURITY.md](../SECURITY.md).
