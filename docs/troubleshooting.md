# Troubleshooting

English | [简体中文](troubleshooting.zh-CN.md) · [Back to README](../README.md)

Run the commands from the `codex-mcp` folder. On Windows, use `py -3` instead of `python3`. If you use a settings file, add `--config /path/config.toml` before the command.

## First checks

```bash
python3 --version              # 3.11 or newer
codex --version                # 0.167.0 or newer
codex login status             # signed in
python3 server.py --version
python3 server.py status       # starts the broker; should show "signed_in": true
```

`codex doctor` checks the Codex installation itself. The broker's private log is `broker.log` in the state folder: `~/.local/state/codex-mcp/` on macOS/Linux, `%LOCALAPPDATA%\CodexMCP\` on Windows.

## Run the doctor first

```bash
python3 server.py doctor
```

`doctor` gives a one-line verdict, suggested fixes for problems and warnings, the checks that passed and the paths and settings it found. It uses no model. By default it can run `codex --version` in a private temporary home and query an existing broker for health and sign-in status. It starts no broker unless you request it.

It reports:

- the versions of the server, Python and Codex, and whether your Codex version is a tested one;
- which Codex program is used and how it was found;
- the settings file, the state folder and the effective Codex home (`CODEX_HOME`), and whether the state folder is private;
- whether local sockets (named pipes on Windows) work in this environment;
- whether a broker is running, and whether it was started by a different version, with different settings or with a different Codex home;
- the state database: its version, its size, a quick integrity check (allowed 2 seconds plus 1 second per full 64 MiB, at most 60 seconds), whether its tables match its version, and the backups found next to it.

| Option | What it adds |
|---|---|
| `--json` | Machine-readable output |
| `--start-broker` | Allows `doctor` to connect to or start the broker and Codex for a status check. Startup can create the state folder |
| `--schema` | Requires a working Codex CLI. Checks the generated method list. A source checkout with `jsonschema` installed adds wire validation. Otherwise look for `schema_wire_unchecked`. The [stdio smoke check](development.md#optional-compatibility-checks) runs separately |

In the JSON report, `facts.probes.start_broker` and `facts.probes.schema` record the options you requested. `facts.probes.attempted` lists which of `version`, `start_broker` and `schema` the doctor actually tried. The findings give the outcomes. For instance, with no executable, the list stays empty even if you requested both options.

The exit code is 0 when everything is fine, 1 when there are warnings and 2 when there are errors. If you use a settings file, pass it as in your MCP client configuration: `python3 server.py --config /path/config.toml doctor`.

Run `doctor` in the same environment as your MCP client. A check that passes in your terminal can fail inside a restricted container, and the other way round.

When the relevant settings and broker details are available, `--json` shows the effective Codex home in these fields.

```text
facts.environment_identity.codex_home    # the client's Codex home
facts.fingerprint_inputs.codex_home      # the home in the client's identity
facts.broker.codex_home                  # the running broker's Codex home
```

When only the home differs, `doctor` reports the error `broker_identity_mismatch` and says `The differences are CODEX_HOME.`, while keeping the warning `broker_environment_mismatch`. For a broker older than 0.2.4, it names the missing `support for checking CODEX_HOME`.

For a checked layout `11` database, `doctor --json` includes `facts.database.retention_blockers.<category>.{count,oldest_age_seconds}`, where `oldest_age_seconds` is `null` when a category is empty or unavailable (including `workspace_claims`, which lack stored timestamps, and `untracked_legacy_images` when unsafe to inspect, where `count` is also `null`). Plain `doctor` displays nonempty groups. Common categories include `nonterminal_task_families`, `pending_requests`, `unresolved_operations`, `workspace_claims`, `active_executions`, `active_reviews`, `retained_executions`, `dependency_plans`, `delegation_contracts`, `retained_results`, and image references (`native_image_history`, `pending_image_cleanup`, and `untracked_legacy_images`). Categories may overlap and indicate sources of retention protection rather than estimated free bytes. For non-destructive backup verification and restore checks, see the [private backup, prune preview, and restore drill](installation.md#private-backup-prune-preview-and-restore-drill).

If the database integrity check still does not finish in time, `doctor` reports the warning `database_check_timeout` (`Doctor did not finish checking the SIZE database at PATH within N s.`, where `SIZE` is written like `413.0 MiB`). Its advice is: `A healthy large database can take longer to check. Use backup for a consistent copy. To shrink the file, stop the background server, review a prune plan, and apply it with --compact.` With `--json`, `facts.database.check_seconds_allowed` records the time limit in seconds and `facts.database.check_seconds_used` records how long the check took (in seconds, rounded to milliseconds).

When `doctor` cannot check the database for another reason, it reports `database_unchecked` with advice for that cause:

| Message | Severity | What to do |
|---|---|---|
| `The database at PATH is busy.` / `The database at PATH is locked.` | warning | The background server may be writing to the database. Run `doctor` again when it is idle, or stop it with `server.py stop` first. |
| `The database at PATH could not be opened.` | warning | Check that the database still exists and run `doctor` as the account that owns the state folder. |
| `The database at PATH could not be read with this account's access.` / `The database at PATH could not be checked through a read-only connection.` | warning | Run `doctor` as the account that owns the state folder. Check that this account can read the database and that the file is private. |
| `Access to the database at PATH could not be verified.` | error | Same access check as above (also reported for OS permission errors while opening the database). |
| `The database at PATH has a write log but no shared-memory file. This check did not create one.` | info | Leave the write log in place. Run `doctor` again after the background server next opens the database. |

## Common problems

| Symptom | Cause and fix |
|---|---|
| `Codex executable not found` | `config_ok` with `binary_missing` means the settings are valid but the client's `PATH` lacks Codex or the configured executable has moved. Empty and relative entries such as `.` are skipped. Install Codex or correct the absolute `codex_binary` path in your [settings file](configuration.md). |
| `config_invalid` | Check the settings file and its permissions. Malformed TOML stops discovery. The doctor does not guess a fallback executable or run it. |
| `codex_binary=... is a relative path` | Write the absolute path of the Codex program in `codex_binary`. See [How Codex is found](configuration.md#how-codex-is-found). |
| `Codex 0.167.0 or newer is required` | Run `codex update`, then `python3 server.py stop`. |
| `Codex version check failed` / `Codex version check timed out` | A nonzero `--version` exit blocks startup (`transport_unavailable`, `uncertain: false`). A 10-second `--version` timeout kills the process, waits up to 5 seconds for exit cleanup, and preserves `native_timeout`. Never trust a CLI version printed on stdout by a failed or timed-out check. Verify that the configured executable runs `--version` cleanly before restarting. |
| `optional_native_capability_unavailable: ...` | The installed Codex lacks an optional feature that this tool needs. For `codex_history`, unsupported deferred options fall back to inline items when available, while unavailable deferred image reads require inspecting the image in Codex. Use another control, or install a tested Codex version and run `python3 server.py stop`. |
| `Tool … is not available in the core tool profile. …` | This MCP server was started with `--tool-profile core`, which exposes `16` tools and hides `13` full-only tools (plus `source: "native"` on `codex_list`, which reports `Native discovery needs the full tool profile.`). Calls are refused before anything reaches the broker or Codex (`tool_not_in_profile`, JSON-RPC `-32602`, `retryable: false`, `uncertain: false`). Update your client configuration to use `--tool-profile full` (or remove `--tool-profile`), restart the MCP server, reconnect the client and refresh its cached tools. See [Tool profiles](tools.md#tool-profiles). |
| `Codex event ingress budget exceeded` | Codex produced events faster than they could be stored, so the connection to Codex was reset to stay within memory limits. Call `codex_resume`, then read `codex_history` (subject to `16 KiB` listing previews, redaction, omissions, and build capabilities rather than guaranteeing every streamed byte). |
| `Task has a native protocol error` | Codex sent a message this version does not understand. Call `codex_resume` and check `codex_history`. If it happens again, check `compatibility` in `server.py status` (`untested` covers intermediate unlisted versions, newer versions and eligible prereleases). |
| `native_protocol_incompatible: thread/read in <Codex version>: <reason>. Inspect codex_status and codex_history before resuming` | Codex answered `thread/read` (during `codex_resume` or an automatic check after a reconnect or at startup) with a reply that did not have the expected shape (`retryable: false` for the same `operation_id`, `uncertain: true`). The reason names the missing or invalid field (`result must contain a thread object`, `thread.status must be an object`, `thread.status.type must be a string`, `thread.id must be a nonempty string`, or `thread.cwd must be a nonempty path string without a NUL character`). Nothing was released, no turn was marked finished, no prompt or command was replayed, and the task's status did not change. The task's folder stays held (a failed `codex_resume` adds an `uncertain` claim with reason `operation_outcome`, and `codex_get` with `view: "reconciliation"` lists `resume_failed:native_protocol_incompatible` in `reconciliation.unknown` with `reconciliation.rebuilt: false`; automatic checks record a `bridge/protocol_error` event with `"scope": "task"` and try again later) until a later well-formed reply verifies the thread (either `codex_resume`, or a later automatic check for an idle task; a running turn keeps its own claim). Check `codex_status` (Codex version and `compatibility`) and `codex_history`, then retry `codex_resume` with a new `operation_id`. If it keeps happening, the installed Codex probably sends replies this version does not understand: install a tested Codex version (`0.167.0` or `0.180.0`) or run `python3 scripts/check_protocol.py` (see [Optional compatibility checks](development.md#optional-compatibility-checks)). |
| `Native thread scope is unverified; resume before ...` | The conversation has not been checked against Codex since the last restart or reconnect. Call `codex_resume` for the task, then repeat the action. A pending approval stays pending in the meantime, and you can still deny it. |
| `Resume the original active turn before retrying cancellation` | An explicit `tasks/cancel` retry lost live trust or no longer matched the original `inProgress` task, thread, and turn at the native writer lock (`scope_unverified`). The broker tracks private stored flags (`operation_rejected` and `operation_refused`, not visible on public task errors). After a known unsent pre-write failure (`uncertain: false`, including `scope_unverified` from an account switch), inspect and reverify the original task, thread, and live turn with `codex_resume`, then explicitly repeat `tasks/cancel` on the original handle only if still intended. For an already terminal task, `tasks/cancel` acknowledges without sending another interrupt. Get the final status from `tasks/get`. Accepted, uncertain, or explicitly native-refused work never sends a second interrupt (even when `uncertain` is `false`). Poll `tasks/get` to confirm actual completion. Ordinary `codex_interrupt` keeps a refused `operation_id` until you supply a new one. See [MCP 2026-07-28 and Tasks](tools.md#mcp-2026-07-28-and-tasks). |
| `Codex connection changed ...; resume before retrying` | Codex restarted while the action was on its way. Call `codex_resume`, check `codex_get`, then decide whether to repeat it. |
| `Codex native message timed out before it was sent` | Waiting to send to Codex reached the 30-second limit before anything was written (`retryable: true`, `uncertain: false`). Refresh the task or request state before retrying. A pending approval answer that hit this timeout stays `pending`; answer it again. |
| `Codex native write timed out. The outcome is uncertain.` | Sending to Codex timed out after 30 seconds while writing (`uncertain: true`). The server closed its connection to Codex and recovers as after a disconnect: running tasks need `codex_resume`, and an approval answer in flight has expired (`codex_get` with `view: "permissions"` shows `decision_receipts[].delivery: "uncertain"`). Call `codex_resume` and inspect `codex_get` and `codex_history` before repeating anything. |
| `Broker request timed out before it was sent` | macOS and Linux. Connecting to or sending a request to the broker hit the deadline (90 seconds for tool calls, 2 seconds for internal `ping`) before anything reached the broker (`transport_unavailable`, `retryable: true`, `uncertain: false`). Reconnect and retry the same request. See [Timeouts talking to the broker](tools.md#timeouts-talking-to-the-broker). |
| `Timed out waiting for the broker reply. Inspect task state before retrying.` | macOS and Linux. Waiting for the broker's reply hit the 90-second deadline (`native_timeout`, `uncertain: true`; `retryable: false` for tools that change something, `true` for read-only tools). Work the broker accepted keeps running. Inspect the task with `codex_get` and `codex_events`, or repeat the call with the same `operation_id` to retrieve the stored result. Also returned if the broker reply is lost after submitting a human decision in `codex_prompt_human` (or `codex_review_request` on `--tool-profile v0.4-full` and `--tool-profile v0.4-core`). See [Timeouts talking to the broker](tools.md#timeouts-talking-to-the-broker). |
| `MCP frontend is busy. This request was not dispatched.` | `frontend_overloaded` (JSON-RPC `-32050`, `retryable: true`, `uncertain: false` only on this definite pre-dispatch refusal). The stdio connection hit its in-flight limit (`12` total, `8` ordinary, `10` ordinary plus prompt/list, reserving `2` for urgent input/cancel/interrupt/recovery) or a full output queue (`12` frames / `64 MiB`). Read pending replies or cancel excess polls, then repeat the identical keyed call if applicable. A lost connection after dispatch is different: inspect task/events and the original operation before acting, and never start a new execution solely because a connection closed. See [Frontend flow control](tools.md#frontend-flow-control). |
| `Context file "…" is not valid UTF-8 text` | A file passed in `context_files` is not valid UTF-8 (`invalid_arguments`, `retryable: false`, `uncertain: false`). The call was refused before anything ran: nothing was sent to Codex, no task was created and no workspace was reserved. Fix or remove the file, then send the call again with a new `operation_id` (repeating the old key returns the same refusal). |
| `Drive-relative approval paths are not supported` | A patch or permission request used a Windows path such as `C:folder\file`. Deny it; Codex should use a path inside the project. |
| `codex` is missing or failed in `/mcp` / the client's server list | Run the exact command from your client configuration in a terminal (with `status` instead of `serve`) and read the error. Check that the path to `server.py` is absolute. |
| `A broker started by a different version or configuration is still running` | You updated the code or changed settings (a broker from 0.2.3 or older also returns this message for any mismatch). Run `python3 server.py stop` (with the same `--config`, if any) and retry. |
| ``The running broker uses a different Codex home (CODEX_HOME). Stop it with `python server.py stop` (add the same --config option if you use one), then retry. Use separate state directories (state_dir) to run different Codex homes at the same time.`` | The client's effective `CODEX_HOME` differs from the running broker's. Run `python3 server.py stop` (with the same `--config`, if any) and retry, or give each Codex home its own `state_dir`; see [Codex home and state folders](configuration.md#codex-home-and-state-folders). |
| `Broker failed to start` / `did not become ready` | Read `broker.log` in the state folder. Some locked-down containers forbid Unix sockets. |
| `Work directory ... missing` / `must be an absolute path` | Pass an absolute path, or let the main agent create the folder with `codex_projects` (`action: "create"`). |
| `Project directory must exclude the home directory and filesystem roots` | Pick a dedicated subfolder. Your home and its ancestors cannot be projects. |
| `Project directory overlaps private state or credential storage` or `Project directory overlaps the operator configuration or Codex credentials` | Choose a folder outside the [protected paths](security.md#project-boundary-and-sandbox) that also contains none of them. Resolved targets count too. |
| `State database schema version ... is newer than supported version ...` | The state folder was last used by a newer codex-mcp. Update the code to that version, or point `state_dir` to another folder. The database was not changed. |
| `State database migration failed; previous state was preserved` | The upgrade was undone. Keep the state folder and the `state.sqlite3.pre-v*.bak` backup in it, and report the problem. |
| `Another task is active in this project` | Only one independent task may work in a folder at a time. Wait, interrupt the active task, or use a separate folder or worktree. The message names the blocking task and reason after `Blocking workspace claims:`, for example `[goal=active]` or `[background=active]`. Pause or clear the goal (only on explicit user request), empty the queue, or stop the background terminals, then call `codex_resume` for that task. A project is freed automatically once Codex confirms nothing can still run in it. See [Why a project stays busy](tools.md#why-a-project-stays-busy). |
| `Commands started before the restart may still be running in this project` | Work was running when the broker stopped or crashed, and Codex can no longer see those commands. Follow [Commands that keep running](#commands-that-keep-running), then call `codex_resume` for the task that is named. |
| `N Codex sandbox processes are still running in this project (PID ...)` | Linux only. Commands that Codex no longer lists are still running in the folder. Stop them with `kill PID`; the project is then freed without another call. If the message ends with "No task accounts for them", they were started outside this server, for example with the Codex CLI; wait until they end or stop them, then retry with a new `operation_id`. See [Leftover processes on Linux](tools.md#leftover-processes-on-linux). |
| `Task ... is archived.` / `This conversation is archived. For archived task ...` | An archived task still reserves its project. On `state_conflict`, canonical `full` reports `Task <id> is archived. Check for surviving processes before continuing.`. On `workspace_busy` or `workspace_read_unavailable` with archived blocking claims, it reports `Workspace retained. Inspect codex_get workspace_claims and check for surviving processes.` (adding `Native activity could not be verified. Install a tested Codex version and restart.` and dropping the obsolete generic `codex_resume` retry step for `workspace_read_unavailable`, and adding `Outcome uncertain. Inspect the task and its events before any new action.` when `uncertain` is `true`). Responses include `recovery_profile` (`full` or `v0.4-full`). On `full`, check and stop surviving processes, restore with `codex_organize` (`action: "restore"`, new `operation_id`), then call `codex_resume` (new `operation_id`). Use `codex_delete` with `confirm_thread_id` (verified via `codex_get` when absent from the error) only for explicit permanent deletion of an idle family. On `core` and `v0.4-core`, leave the archived task pending and follow the restart handoff to `--tool-profile full` or `--tool-profile v0.4-full`. Legacy `v0.4-full` retains `codex_archive` (`action: "unarchive"`). Rendering this guidance never modifies claim ownership. |
| `Task-family reconciliation did not settle within 5 seconds` | `codex_delete` waited for the server's own checks of that task family, for example right after a start, and they did not finish in time. Nothing was deleted. Look at `codex_get`, then retry with a new `operation_id`. |
| `send and review nodes must name an earlier start node as target` | In a [plan](tools.md#plans), a `send` or `review` step uses the conversation of an earlier `start` step: write `"target": {"node": "ID"}` and list that step in `after`. |
| `A plan stores its prompts until they run; remove the value that looks like a password, token or key ...` | Take the secret out of the named step's prompt. Plans keep their prompts in the state database until the step runs. |
| `This plan was removed by cleanup and cannot run again under the same identity` | Change the plan's `name` and submit it again; it then runs as a new plan. |
| A plan step stays `uncertain` | Its outcome is unknown, for example after a restart. Call `codex_resume` for the task that `inspect` names; the plan continues afterwards. If the step still stays `uncertain`, the server could not tell which turn was the step's; see [Ending a plan that stays blocked](tools.md#plans). |
| `Stored dependency plan operation identity is inconsistent; inspect state before running more work` | The stored record of a plan step does not match the step. Nothing more is started for it. Run `doctor`, read the plan with `inspect` and the task with `codex_history`, then cancel the plan. |
| `This task never reached Codex; pass confirm_thread_id equal to the task id to delete it` | The task has no Codex conversation. Pass the task ID as `confirm_thread_id`. See [A task that never reached Codex](tools.md#a-task-that-never-reached-codex). |
| `No Codex thread was created for this task` | The task's start is still in progress, or its records do not prove that nothing ran. Wait until the start has finished, check the task with `codex_get` and call `codex_resume` again. If the message stays, run `doctor` and [report it](#reporting-a-problem) with an incident export. |
| `Native turn identity is incomplete; workspace ownership was retained` and other messages ending in `workspace ownership was retained` | After a restart, the server could not prove from Codex's history or from its own records that the task's last turn ended, so the project stays reserved. Read `codex_history`, then call `codex_resume` again. |
| `Inline review turn identity is unresolved; use codex_resume, then codex_history` or `Inline review turn identity is ambiguous across threads; ...` | The server cannot prove which turn is an inline review, usually a review inside a subagent. The task stays busy so that nothing is guessed. Call `codex_resume`, then read `codex_history`. See "Turns inside a turn" under `codex_history` in [Tools](tools.md). |
| `Revert requires a root turn id; use logical_turn_id from codex_history` | The ID belongs to a turn inside another turn, such as an inline review. Preview turn rows in `codex_history` and use that entry's `logical_turn_id` (the inclusive history-only revert root) only for an explicit revert. |
| `History scope changed during this read` / `Native item anchor was not exclusive` / `Native item anchor changed` / `Turn is absent or outside the bounded search. Page codex_history turns and use items_read.` | The saved-history cursor no longer matches the task, connection, build, or anchor, or a manual `turn_id` lay outside the bounded header search. Restart `codex_history` without `cursor` and follow returned `items_read`, `read`, `after`, `images[].read`, and `metadata.next` verbatim. Never forge tokens or transfer cursors across tasks or sessions. |
| `Deferred output was not saved or returned. Inspect the source item in Codex.` / `Deferred image reads are unavailable. Inspect this image in Codex.` / `source: "local"` | Deferred output is optional and not guaranteed even when methods are supported. Inspect the source item in Codex when deferred output or images are unavailable or exceed `8 MiB`, call `items_read` when `metadata` is `null` or falls back, and call `codex_resume` after `source: "local"` to verify native history. |
| `Turn was not found in bounded native history; inspect codex_history before reverting` | The server looked through the most recent 500 turns and did not find this one. Check the ID in `codex_history`. |
| `Git changed during version verification; retry after the installation finishes.` | The Git program was replaced while the server checked its version, usually because Git is being updated. Wait until the update has finished and retry. |
| `Family budget ... reached: observed ..., limit ...` | The task family's [budget](tools.md#family-usage-and-budgets) is used up, or a soft limit stopped it. Raise or remove the limit with `codex_settings` on the root task (`scope: "next"`, `budget`), then retry with a new `operation_id`. |
| `Cooperative budget stop; may overshoot` | A soft budget limit was crossed and the server asked Codex to interrupt the running turn (retrying after 1, 2 and 4 seconds, up to 4 attempts, if sending definitely failed). Read `budget_stop` and `family_usage` in `codex_get`. If the stop could not interrupt the turn (`budget_stop.interrupt.state` is `failed`, `unknown` or `skipped`), follow `budget_stop.interrupt.next_steps` (for example `codex_get` and `codex_interrupt` with a new `operation_id`). Nothing was undone. |
| `expected_turn_id requires an active matching turn; omit it for an idle delegation` | `codex_send` with `mode: "delegate"` (or `codex_delegate` on explicit `--tool-profile v0.4-full` and `--tool-profile v0.4-core`) received a turn that has already ended. Leave out `expected_turn_id` when the parent is idle. |
| `Managed worktree actions require worktrees = true in the settings file; inspect remains available` | `inspect` stays available while `worktrees` is disabled. `plan`, `create`, `handoff`, and `cleanup` require `worktrees = true` in the settings file and a broker restart. |
| `Worktree changes need the main checkout to be idle` | A task works in the repository's main checkout. Wait until it has finished, then retry with a new `operation_id`. See [Worktrees](tools.md#worktrees). |
| `... prepare this worktree manually instead` | The repository uses a Git feature that could make the server's Git run a program or read data from elsewhere (filters such as Git LFS, included configuration, sparse checkout and others). Create the worktree yourself with `git worktree add` and select it as a project. |
| `The worktree has unsaved or ignored files ...; nothing was removed` | Save or move the changes in the worktree first. Use `handoff` to keep them as a patch. |
| `The worktree has commits outside its base; use keep_branch=True ...` | Cleanup with `keep_branch: true` removes the folder and keeps the branch with its commits. |
| `The process list could not be read; workspace ownership is kept` | Linux only. The server could not read `/proc` and therefore cannot tell whether a leftover process is still running. Run `python3 server.py doctor`, which says why. If `/proc` cannot be made readable, set `sandbox_process_check = false` and restart the broker. |
| `Workspace changed during the process check` | The project's reservations changed three times while the server was looking for leftover processes. Look at `codex_get`, then retry with a new `operation_id`. |
| `Stored conversation could not be read` / `Codex could not resume this conversation. Inspect its history before retrying` / `Codex could not read the requested conversation history` | Codex refused to read or resume the conversation. The server preserves existing workspace claims and reports a redacted `native_rejected` error with a numeric `native_code` when available (or `state_conflict` for older stored claims), while transport failures or lost acknowledgements can return other error codes or uncertain delivery. Inspect `codex_get` and `codex_history`, then deliberately retry `codex_resume` with a new `operation_id` if recovery is still needed. Nothing is deleted automatically, and failed inspection alone never justifies deletion. `codex_delete` permanently deletes an existing conversation with explicit owner intent and `confirm_thread_id`, while locally retiring missing or unreadable history requires independent user confirmation and the server's two-pass absence checks. See [A task whose conversation is gone](tools.md#a-task-whose-conversation-is-gone). |
| `File approval proposal is stale or unknown` | Codex changed the patch after it was shown. Review the request again. |
| `Concurrent task limit reached` | Finish or interrupt a task, or raise `max_tasks`. |
| `Configuration must be owned by this user...` | Run `chmod 600` on the settings file (macOS/Linux). On Windows, make sure only your account can modify it. |
| `State directory must be owned by this user with mode 0700` | `chmod 700` the state folder, or choose a new `state_dir`. |
| `state_dir is too long for a Unix socket path` | Choose a shorter `state_dir`. |
| `The legacy unelevated Windows sandbox cannot enforce denied reads` | This startup refusal is `native_protocol_incompatible` with `uncertain: false`. Select a working [native MXC/elevated sandbox](installation.md#windows-notes) in Codex. An actual startup disconnect reports `transport_unavailable`. |
| `unelevated restricted-token sandbox cannot enforce split filesystem read restrictions` | On Windows hosts with no sandbox choice set, native Codex can select legacy unelevated mode. This error during session startup or while loading project instructions means Codex refused a scope it cannot enforce. Explicit legacy selection can also be refused by the bridge. Configure a supported, working MXC or administrator-configured elevated sandbox according to native Codex requirements (see the [Windows sandbox documentation](https://learn.chatgpt.com/docs/windows/windows-sandbox)), keep the same restrictions, and restart the broker with its original bridge settings. |
| A tool inside Codex is "not found" or `doctor` reports `toolchain_unreadable` | Check that the tool exists and is readable. Grant only its real file or dedicated folder in [`toolchain_paths`](configuration.md#toolchain-paths). Stop the broker and restart the client after changing settings. |
| `Model is not in the visible Codex catalog` / `Unsupported reasoning effort` | Call `codex_options` with `kind: "models"` and use a listed combination (`v0.4-full` and `v0.4-core` retain `codex_models`). |
| `Previous operation with this operation_id is uncertain` | That key was already used and failed or was interrupted. Inspect the task and the original operation before acting, then use a new `operation_id` if new work is needed. Current `full` and `core` profiles reject `request_id` as an input field. Only explicit `--tool-profile v0.4-full` and `--tool-profile v0.4-core` accept legacy `request_id` matching `operation_id`. |
| `Resume could not commit a consistent native recovery snapshot` | The task changed while `codex_resume` was reading its state from Codex, three times in a row. Nothing was acknowledged or released. Look at `codex_get`, then call `codex_resume` again with a new `operation_id`. |
| The same refusal comes back although the cause is gone | A new call refused during argument validation before admission is not saved under its `operation_id`, so the corrected call can reuse that key. A call refused after admission begins (for example `workspace_busy`, `budget_exceeded`, or a pre-write service error such as an invalid UTF-8 context file) is saved under its `operation_id`, and repeating that key returns the same error. For a refusal saved after admission begins, send the corrected call again with a new `operation_id`. |
| `operation_id was already used with different arguments` | Use a new, unique `operation_id` for each new keyed action. Reuse an existing key only with unchanged arguments when safe. Current `full` and `core` profiles reject `request_id` as an input field. On explicit `--tool-profile v0.4-full` and `--tool-profile v0.4-core`, sending `operation_id` and legacy `request_id` together requires both values to match. |
| `Operation key has expired` | The saved result of that call was removed by `prune`. The key stays reserved on purpose. Inspect the task and use a new `operation_id` for new work. |
| `Event cursor has expired` | The events at your cursor were removed by `prune`. Continue from `resume_after` in the error. |
| `Pruning requires a stopped broker` | Run `python3 server.py stop` (with the same `--config`), then `prune` again. |
| The state folder has become large | See [backing up and cleaning up](installation.md#backing-up-and-cleaning-up). Nothing is removed automatically. |

## A task is waiting

A `waiting` task needs an answer.

1. List pending requests with `codex_requests` (default `view: "list"`), or read `pending_requests` from `codex_get`. Inspect a full proposal passively with `codex_requests`, `view: "details"` and `pending_request_id` (never prompts, even when `offset` is omitted and forms are supported).
2. For a `parent_question`, the main agent answers with `codex_respond`, `pending_request_id`, and `{"text": "..."}`.
3. For approvals and user questions needing a human decision, call `codex_prompt_human` with `pending_request_id` (no caller-supplied answer or authorization). Never treat caller text as human consent. If your client cannot show a prompt, the request stays pending and you can run `python3 server.py review PENDING_ID` in a terminal. Current `full` and `core` profiles reject `request_id` as an input field. Explicit `--tool-profile v0.4-full` and `--tool-profile v0.4-core` retain `codex_review_request` (`mode: "details"` or any `offset` including `0` is passive, `mode: "prompt"` forbids `offset`, and omitting both keeps the legacy interactive path) and `request_id`.
4. Requests expire when Codex restarts. If an answer is rejected as expired, call `codex_resume` and let Codex ask again.

If cancelling a subagent's approval leaves its parent waiting, interrupt the parent's turn, wait for `interrupted`, and send a follow-up that explains what to do instead.

## Tasks stop when the client closes

Some MCP hosts kill all child processes on exit, which also kills the broker. Start the broker from a normal terminal with `python3 server.py start` before opening the client.

## Recovering after a crash or restart

- Active tasks become `needs_resume`. Call `codex_resume`, read `codex_history`, then send a follow-up. Nothing is replayed automatically.
- Keep reading `codex_events` from your last saved cursor; committed events are never lost.
- An `uncertain` status means an action's acknowledgement was lost. Check `codex_get` and `codex_history` before repeating anything.
- If a queued message "is no longer pending", Codex has probably already started it. Check the task instead of adding it again.
- A task that had finished before the restart needs nothing; its project is free again within seconds. A task that was working keeps its project reserved until you call `codex_resume` for it. Read the next section first.
- When a bound turn A was missed after turn B started or completed, never infer A from B. Check `reconciliation.execution_recovery` on `codex_resume` or `codex_get` (`view: "reconciliation"`), and check `_meta["codex-local-mcp/recovery"]` and `statusMessage` on a nonterminal `tasks/get` for unresolved A. Inspect `codex_history` (`kind: "turns"`, following `nextCursor`) and then that turn's `items_read`, and run another `codex_resume` with a fresh `operation_id` to advance bounded recovery without automatic resubmission. When A settles but a newer active B is not visible in saved history, `codex_resume` may still return `state_conflict` and keep the workspace reserved until B is verified. Without verified final text, the recovered terminal Tasks result carries an empty `summary`, `summary_status: "unavailable"`, `evidence_complete: false`, the `summary_may_be_stale` gap, and a scoped `codex_history` items next step, while immutable results stay pinned across restarts.
- After a lost reply on a goal or queue action, inspect state and receipts instead of replaying blindly, and do not assume all unknown writes free their reservations. A crash before the goal writer is armed releases the orphaned goal slot. For queue `start` without `queued_id`, the bridge checks and pins the native head and matches the same budget reservation even after reorder. A changed, ambiguous, or empty head fails safely with `state_conflict`, so refresh the queue `list` and pass an explicit still-pending `queued_id` with a fresh `operation_id` if still intended.

## Commands that keep running

The server knows about running commands only what Codex tells it. Three situations can leave a command running in a project although no task shows it:

- The broker was stopped, or crashed, while a turn or a background terminal was running. Stopping the broker does not stop those commands.
- A command detached itself from Codex, for example with `nohup ... &`.
- On Linux with Codex 0.167.0, a background terminal can keep running after Codex has reported it as terminated. This was measured with `codex_terminals` `terminate` and `clean`; it is a problem in Codex, not in this server.

**On Linux the server looks for such leftovers itself.** It keeps the project reserved while it finds any, names their PIDs in the refusal and in `codex_get`, and frees the project once they are gone. `python3 server.py doctor` lists them too. On macOS and Windows, and for a process that has left Codex's sandbox, you have to look yourself.

To look for leftovers and stop them:

```bash
pgrep -af codex-linux-sandbox        # Linux: sandboxed commands started by Codex, with their project folder
ps -eo pid,etime,args | grep /path/to/project
kill PID
```

On macOS use `ps` in the same way. On Windows use Task Manager or `Get-Process`. On Linux, the process to stop is the `codex-linux-sandbox` one whose command line names your project; the commands inside it end with it. Then call `codex_resume` for the task, if the server asked for it with the restart warning. For leftovers found by the Linux check no call is needed.

To avoid the situation, check `codex_list` for running tasks and `codex_terminals` for background terminals before you run `server.py stop`.

## Reporting a problem

Include the output of `python3 server.py --version`, `codex --version`, your operating system, the tool call that failed and the (redacted) error message. Say whether the offline tests (`python3 -m unittest discover`) pass. Do not upload the state folder, `~/.codex` or full conversation history; they can contain private code and prompts. For security issues, see [SECURITY.md](../SECURITY.md).

### Sharing what happened without sharing your content

If the problem is about how a task behaved (a task that got stuck, an answer that was lost, a wrong state), you can attach the *structure* of the task without its content:

```bash
python3 server.py incident-export --task-id TASK_ID
```

This prints a preview and writes nothing. The preview has the sequence of events and requests of the task. Every text, path, command and output is replaced by a placeholder such as `{"$omitted": {"type": "string", "length": 412}}`, and every ID by a neutral reference such as `ref-0003`. Read it. If you are happy to share it, repeat the command with the `preview_id` that it printed:

```bash
python3 server.py incident-export --task-id TASK_ID --output incident.json --confirm-preview PREVIEW_ID
```

The file is written only if the data is still the same as in the preview. The command does not start the broker or Codex, sends nothing anywhere and never overwrites a file. It also does not upgrade the database: right after an update, start the server once (`python3 server.py status`) before you export.

| Option | Meaning |
|---|---|
| `--task-id` | The task. Can be given up to 8 times |
| `--after`, `--limit` | Which events to include: those after a cursor (default 0), 200 by default and 1,000 at most |
| `--json` | Print JSON |
| `--output`, `--confirm-preview` | Write the file, after you have seen the preview |

**Request limit and export budgets.** The export contains at most 1,000 requests in total across the selected tasks (events have their own limit, `--limit`, 1,000 at most). When there are more requests, it keeps pending requests first, followed by requests that the selected events refer to. Next come requests of the same turns as the selected events, and then the newest of the rest. When requests were left out, the preview and the file say `"partial": true` and `"omitted_requests": N` (`omitted_requests` is absent when nothing was left out). The plain-text preview says, for example, `1000 requests included (1 omitted)`. The `preview_id` changes when the omitted count changes, so `--confirm-preview` still writes exactly what you saw.

Requests can also be left out to fit the export budget (30,000 structural nodes, nesting depth 24, or 2 MiB), starting from the lowest priority. Those dropped requests are counted in `omitted_requests` as well (with `"partial": true`), even when there were fewer than 1,000 requests. Only when the export still does not fit even without any requests does it fail with `result_too_large`. The message starts with `Incident structure exceeds the export budget` (too many structural nodes or too deep) or `Incident exceeds the 2 MiB export budget` (too many bytes), followed by `. Preview one task with --limit 1 or select a different event window with --after. If that still exceeds the budget, report the bridge version and this error`. If stored data cannot form a valid incident (which should not happen), it fails with `state_invalid`: `Stored data could not form a structural incident. <details>. Run server.py doctor with the same configuration and report the bridge version and this error`. Long request histories no longer fail with `Unsupported or malformed structural incident fixture`.

A maintainer can replay such a file against the simulated Codex and turn it into a test; see [development](development.md#incident-fixtures).
