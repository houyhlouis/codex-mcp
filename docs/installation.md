# Installation details

English | [简体中文](installation.zh-CN.md) · [Back to README](../README.md)

The [README](../README.md#installation) has the step-by-step installation guide for most people. This page covers the other options.

<!-- release-status:start -->
- This checkout holds the dated source snapshot for version `0.6.0`, finalized on `2026-12-30`, with GitHub publication pending.
- The latest GitHub release is [`v0.5.0`](https://github.com/houyhlouis/codex-mcp/releases/tag/v0.5.0), published `2026-12-27` at `b8c5ae97be146649605d107f898bb7dc01de24ae`.
- On `2026-12-30`, PyPI returned HTTP `404` for `codex-local-mcp` project JSON and both `0.6.0` and `0.5.0` version endpoints, so no package publication is verified.
- CI for `0.6.0` must pass on the exact commit, including a reviewed manual CLI canary.
- At source freeze, controlled model routing for `0.6.0` was inconclusive. No paid study had run.
- At source freeze, local TDQS for `0.6.0` was not certified, and linting alone does not establish a score.
- At source freeze, Glama TDQS for `0.6.0` was unverified, with the objective of grade `A` at `≥3.8` and no tool graded `C` or worse still open. `@houyhlouis` should check at publication, after `24/48/72` hours, and weekly thereafter, starting a corrective review within `2` business days of any miss. Check separate release records for subsequent evidence.
<!-- release-status:end -->

Users staying on `v0.5.0` should clone with `git clone --branch v0.5.0 https://github.com/houyhlouis/codex-mcp.git`, use the [`v0.5.0` README](https://github.com/houyhlouis/codex-mcp/blob/v0.5.0/README.md) for version-specific commands only, and trust the linked release page for publication status because that tagged README can carry stale labels and examples. Version `0.5.0` uses `codex_options` with `kind: "models"`.

- [How the server is started](#how-the-server-is-started)
- [MCP client configurations](#mcp-client-configurations)
- [Installing as a Python package (optional)](#installing-as-a-python-package-optional)
- [Using a configuration file](#using-a-configuration-file)
- [Windows notes](#windows-notes)
- [Running the broker yourself](#running-the-broker-yourself)
- [Verifying an installation](#verifying-an-installation)
- [What has been verified](#what-has-been-verified)
- [Backing up and cleaning up](#backing-up-and-cleaning-up)
- [Updating](#updating)
- [Uninstalling](#uninstalling)

## How the server is started

Your MCP client launches `server.py serve` and talks to it over stdin/stdout. The server validates settings immediately. With valid settings, `full` and `core` support legacy `initialize` or MCP 2026-07-28 `server/discover`, followed by `tools/list`, without Codex installed.

The first request that needs the **broker** must find a trusted Codex executable. Then `serve` connects to the existing broker or starts one. The broker launches `codex app-server` and keeps it running. You can check `codex_status` while signed out. Sign in before asking Codex to run a model.

| Command | Purpose |
|---|---|
| `server.py serve` | The MCP server for client configuration. Accepts optional `--tool-profile` (`full` default, or `core`), plus `--task-mode` (`auto` default, or `acknowledgment`) on `0.6.0` only (unavailable on `v0.5.0`). |
| `server.py status` | Start the broker if needed and show Codex version and sign-in status. |
| `server.py start` | Start the broker if needed and print its process ID. |
| `server.py stop` | Stop the broker and wait until it has exited. |
| `server.py review REQUEST_ID` | Answer an approval or question in an interactive terminal. |
| `server.py doctor` | Check the installation, including an isolated version check when Codex is available. Uses no model and starts no broker by default. See [troubleshooting](troubleshooting.md#run-the-doctor-first). |
| `server.py backup` | Save a copy of the state database. See [backing up and cleaning up](#backing-up-and-cleaning-up). |
| `server.py prune` | Remove old data from the state database, after showing a plan. |
| `server.py incident-export` | Write the structure of a task, without its content, for a bug report. See [reporting a problem](troubleshooting.md#reporting-a-problem). |
| `server.py worktree` | Prepare, inspect, hand off, or remove a Git worktree from a terminal, using the same helper as [`codex_worktrees`](tools.md#worktrees). Use it while no Codex task works in the main checkout. |
| `server.py call TOOL --args JSON` | Call one tool directly for diagnosis. Accepts optional `--tool-profile` (`full` default, or `core`). |
| `server.py --version` | Print the version. |

Global options such as `--config` go **before** the command, for example `server.py --config /path/config.toml serve`.

## MCP client configurations

Use absolute paths everywhere. MCP clients start servers from their own working directory.

### Claude Code

```bash
# macOS / Linux, run inside the codex-mcp folder
claude mcp add --transport stdio --scope user codex -- python3 "$PWD/server.py" serve
```

```powershell
# Windows PowerShell, run inside the codex-mcp folder
claude mcp add --transport stdio --scope user codex -- py -3 "$PWD\server.py" serve
```

| Scope | Meaning |
|---|---|
| `--scope user` | Available in all your projects |
| `--scope local` (default) | Only in the current project, only for you |
| `--scope project` | Written to the project's `.mcp.json` and shared with collaborators. Only use it if everyone has the server at the same path. |

Check with `claude mcp list` or `/mcp` inside Claude Code. Remove with `claude mcp remove codex --scope user`.

### Claude Desktop

Open **Settings → Developer → Edit Config**. This opens `claude_desktop_config.json`, which is in `~/Library/Application Support/Claude/` on macOS and `%APPDATA%\Claude\` on Windows. Add the server and restart Claude Desktop:

```json
{
  "mcpServers": {
    "codex": {
      "command": "python3",
      "args": ["/Users/me/tools/codex-mcp/server.py", "serve"]
    }
  }
}
```

On Windows:

```json
{
  "mcpServers": {
    "codex": {
      "command": "py",
      "args": ["-3", "C:\\Tools\\codex-mcp\\server.py", "serve"]
    }
  }
}
```

### Other MCP clients

A client works if it can start a **stdio** server and speaks one of the MCP versions listed below. Configure these entries.

- **Command** `python3` (Windows `py`)
- **Arguments** `/absolute/path/to/codex-mcp/server.py serve` (Windows `-3 C:\path\to\codex-mcp\server.py serve`)

**Supported MCP versions** are 2024-11-05, 2025-03-26, 2025-06-18, 2025-11-25, and 2026-07-28. On 2026-07-28 only the stdio transport is supported, and the optional Tasks extension is available. Under the default `--task-mode auto`, eligible calls may return a Tasks handle that causes some clients to wait for terminal output, so use `python3 server.py serve --task-mode acknowledgment` for interactive delegation when the calling agent must answer `ask_parent` itself (new admissions only, existing Tasks handles still work). The `--task-mode` flag applies to `0.6.0` only and is unavailable on `v0.5.0`. See the [tool reference](tools.md#mcp-2026-07-28-and-tasks).

**Approval prompts** appear inside the client only if it supports *form elicitation* (MCP 2025-06-18 or newer). With any other client, approve requests in a terminal with `python3 server.py review REQUEST_ID`. Everything else works the same.

The bridge does not advertise experimental `requiredHumanApproval`. For [managed `humanCommand` checkpoints](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/app-server/README.md#managed-human-command-checkpoints), use a supporting native client. See [approvals](security.md#approvals).

**What has been tested** is listed under [What has been verified](#what-has-been-verified).

### Tool profiles

`server.py serve` and `server.py call` accept an optional `--tool-profile {full,core}` flag (with the installed package, `codex-local-mcp serve --tool-profile ...` and `codex-local-mcp call --tool-profile ...`). Invalid values are refused on the command line with exit code 2. Other commands (`review`, `doctor`, `status`, `stop`, …) do not take `--tool-profile`.

- `full` stays the default with `29` tools for general coding, control and operator workflows.
- `core` is optional with `16` tools (including all `codex_options` kinds and `codex_status` `health`/`limits`, with `codex_list` restricted to `source: "bridge"`). Formal measured comparison has not passed for recommending `core` as default, though exploratory first-action pilots are recorded in [development](development.md#2026-12-25-stage-6-ordered-interface-comparisons).

The `v0.4-full` (`34` tools) and `v0.4-core` (`17` tools) public launch options and legacy tool spellings existed only in tagged `v0.5.x` checkouts and are retired at `0.6.0`. Canonical `full` and `core` clients use `operation_id` on keyed mutations (`codex_projects` selection and creation take no key) and `pending_request_id` on approval flows, and reject `request_id` on tool inputs with `invalid_arguments`. See [Tool profiles](tools.md#tool-profiles) for full tool lists and refusal details, and see the [migration crosswalk](tools.md#migrating-pinned-040-allowlists) for the `0.4` → `0.5` → `0.6` mapping and offline allowlist preview helper (`python scripts/migration_preview.py --check` and `--config PATH`).

To select a profile in a client configuration, add `"--tool-profile"` and the profile name right after `"serve"` in `args` and leave the rest of the entry unchanged (including `"-3"` on Windows or `"python3"` for WSL). For Claude Code:

```bash
claude mcp add --transport stdio --scope user codex -- python3 "$PWD/server.py" serve --tool-profile core
```

The profile is fixed for each connection and stays out of shared broker settings. It is not a security boundary, so frontends with different profiles and the same settings share one broker and see the same tasks. To switch profiles, update the client command, let the client restart the MCP server, reconnect, and call `tools/list` again so cached schemas refresh. Update any generated clients, prompts or allowlists that reference the previous contract.

Existing broker receipts, key reservations, pending forms within their original binding, and task handles keep their own lifetimes on storage layout `11`, with no consent migration and no automatic replay. Expired or unverified forms require fresh human review.

## Installing as a Python package (optional)

Running `server.py` from the folder needs no installation. If you prefer a command on your `PATH`, install the package from the downloaded folder:

```bash
cd codex-mcp
python3 -m pip install .
codex-local-mcp --version
```

Then use `codex-local-mcp serve` in your client configuration, for example `claude mcp add --transport stdio --scope user codex -- codex-local-mcp serve`. On Linux distributions that block system-wide `pip`, use `pipx install .` or a virtual environment. After updating the source, run `pip install .` again.

The three names are distinct. The repository is `codex-mcp`, the package and its command are `codex-local-mcp`, and the Python module is `codex_local_mcp`. On `2026-12-29`, the PyPI project JSON endpoint and `0.5.0` version JSON endpoint for `codex-local-mcp` each returned HTTP `404`, separate from the GitHub release, so installation guidance uses the GitHub source. Always install from the folder.

## Using a configuration file

A configuration file is optional. Create one only to change the defaults, for example the Codex path or the concurrency limit. See [configuration](configuration.md). Pass it in the client command:

```bash
claude mcp add --transport stdio --scope user codex -- python3 "$PWD/server.py" --config /absolute/path/config.toml serve
```

Use the same `--config` for `status`, `stop` and `review`.

## Windows notes

- Use the `py` launcher (`py -3`) if `python` is not on `PATH`.
- If `codex` was installed with npm, the bridge automatically finds the native `codex.exe` behind the `codex.cmd` launcher. If that fails, set `codex_binary` to the full path of `codex.exe` in a configuration file.
- The legacy **unelevated** Windows sandbox cannot enforce denied reads. The bridge refuses it with `native_protocol_incompatible`. Select a working native MXC/elevated sandbox in Codex. See OpenAI's [Windows sandbox guide](https://learn.chatgpt.com/docs/windows/windows-sandbox).
- Communication uses a private named pipe that only your Windows account can open. No network port is used.
- State is stored in `%LOCALAPPDATA%\CodexMCP`. WSL is not required.

### WSL

Codex MCP runs either completely on Windows or completely inside WSL. The server, Python, the Codex CLI and the project folder must be in the same environment, because the sandbox and the path checks belong to the system that Codex runs on.

- **Everything in WSL, and the client too** (for example Claude Code started from a WSL shell): follow the Linux instructions.
- **Everything in WSL, but the client on Windows** (for example Claude Desktop): let the client start the server through `wsl.exe`:

  ```json
  {
    "mcpServers": {
      "codex": {
        "command": "wsl.exe",
        "args": ["python3", "/home/me/tools/codex-mcp/server.py", "serve"]
      }
    }
  }
  ```

  A ready-made file is [examples/mcp.wsl.json](../examples/mcp.wsl.json). Give project folders as Linux paths, such as `/home/me/projects/demo`. Keep projects in the Linux file system rather than under `/mnt/c`, where file permissions work differently. Run `server.py review`, `status`, `stop` and `doctor` inside WSL as well.
- **Do not mix the two.** A server on Windows cannot use a Codex that is installed in WSL, and the other way round. If `doctor` passes in your terminal but the client fails, check in which environment the client starts the server.

The WSL setups follow from how the server works. They have not been tried by the maintainers.

## Running the broker yourself

Some MCP hosts (such as the Windows Python SDK v2 client) use subprocess supervision that can kill every child process, including the background broker, when a frontend exits. If tasks stop whenever you close the client, start a durable shared broker independently outside the client with the same Codex home and settings before connecting:

```bash
python server.py --config FILE start
```

Omit `--config FILE` if you use default settings. The MCP server then connects to that shared broker instead of starting its own, without requiring any insecure process workarounds.

## Verifying an installation

`--version` prints `codex-local-mcp 0.5.0` for released [`v0.5.0`](https://github.com/houyhlouis/codex-mcp/releases/tag/v0.5.0), or `codex-local-mcp 0.6.0` for a checked-out reviewed `0.6.0` commit.

macOS / Linux

```bash
python3 server.py --version
python3 server.py status        # "signed_in": true, codex_version 0.167.0+
```

Windows (PowerShell)

```powershell
py -3 server.py --version
py -3 server.py status
```

Run only the single matching model-list check for your checked-out version. Both `v0.5.0` and `0.6.0` use `codex_options` with `kind: "models"`.

**Released `v0.5.0` (macOS / Linux)**

```bash
python3 server.py call codex_options --args '{"kind": "models", "limit": 3}'
```

**Version `0.6.0` canonical `full` (macOS / Linux)**

```bash
python3 server.py call codex_options --args '{"kind": "models", "limit": 3}'
```

On Windows PowerShell, pass the JSON over stdin to preserve quoting on older versions.

**Released `v0.5.0` (Windows PowerShell)**

```powershell
'{"kind": "models", "limit": 3}' | py -3 server.py call codex_options --args -
```

**Version `0.6.0` canonical `full` (Windows PowerShell)**

```powershell
'{"kind": "models", "limit": 3}' | py -3 server.py call codex_options --args -
```

For an ordinary successful `codex_start`, `server.py call` prints the plain task record JSON object with top-level `id`. MCP `2025-06-18` and newer return `result.structuredContent.id`, while earlier text-only revisions require parsing `result.content[0].text` as JSON and reading its `id`. Pass that value as `task_id` on later calls, and never use raw `result.id` or the JSON-RPC `id`. With MCP `2026-07-28` Tasks augmentation, `taskId` is an opaque handle for `tasks/get` and is not `task_id`.

None of these runs a model. To run the offline test suite, which needs no Codex sign-in, see [development](development.md).

To check the installation without starting a broker, run `python3 server.py doctor`. It may query a running broker for health and sign-in status. See [troubleshooting](troubleshooting.md#run-the-doctor-first).

The `compatibility` field in `status` identifies the tested versions (`0.167.0` and `0.180.0`). Intermediate unlisted versions, newer versions and eligible prereleases stay `untested` at runtime even if they pass the [protocol checks](development.md#optional-compatibility-checks). Rechecked on `2026-12-29` across GitHub releases, npm, and PyPI, the latest stable Codex CLI is `0.180.0` (floor `0.167.0` unchanged) and the latest stable MCP Python SDK is `2.4.1`. Note that [upstream documentation](https://learn.chatgpt.com/docs/mcp-server) marks the first-party `codex mcp-server` command as removed and states that the App Server command is experimental and unsupported for production workloads. This bridge keeps the direct stdio App Server protocol with no fallback to the removed command.

## What has been verified

"Works" can mean different things, so each line below says how it was checked.

| Level | Meaning |
|---|---|
| **Protocol** | Automated checks compare messages with the MCP specification or generated Codex schemas. The native stdio smoke check also starts a real CLI with temporary settings and no account |
| **Platform** | The offline test suite ran on that operating system and Python version |
| **Live** | Run against a real Codex account |
| **Client** | Used through the real user interface of that client |

| Combination | Checked at level | Notes |
|---|---|---|
| MCP 2024-11-05, 2025-03-26, 2025-06-18, 2025-11-25 | Protocol | Tested over stdio. Isolated `mcp==1.26.0` (`scripts/sdk_check.py`) exercises `2025-11-25` handshake, calls and forms on both `full` and `core` profiles with fake Codex on Linux Python 3.11.18 and 3.14.4. `scripts/check_mcp_schemas.py` checks 13 legacy recorded frames against pinned upstream schemas |
| MCP 2026-07-28 with Tasks | Protocol | `scripts/check_mcp_schemas.py` validates 32 modern core/Tasks recorded frames against 3 commit- and hash-pinned official JSON Schemas. CI runs `scripts/sdk_check.py` with `mcp==1.26.0` and separately with `mcp==1.30.0`, plus `scripts/sdk_check_v2.py` with `mcp==2.4.1` (with test-only `scripts/sdk_tasks.py`), in separate virtual environments on Python `3.11` and `3.14` across all three operating systems (no hosted pass is claimed for unrun commits). The real Codex CLI `0.180.0` MCP consumer over bridge stdio exercises ten flows (eight automatic including destination network denial, two acknowledgment, one dismissal, and one explicit cancellation with zero unexpected) against a separate loopback provider with no live account inference, where the no-form scenario only deliberately removes client capability. Separately, [`tests.mcp_client_probe`](development.md#optional-codex-mcp-client-probe) exercised Codex `0.180.0` against a synthetic loopback HTTP MCP server (not this bridge) on Linux Python `3.11` and `3.14`. End-user UI and live account remain untested |
| Codex CLI 0.167.0 | Protocol, Live | Historical live checks ran on 0.167.0. Messages are validated against generated Codex schemas. Older versions are refused. Unlisted intermediate versions, newer ones and eligible prereleases are reported as `untested` |
| Codex CLI 0.180.0 | Protocol | Isolated real startup, configuration, profile, fork and reviewer checks with no real account. No live provider testing has been run for 0.180.0 |
| Linux, Python 3.11 and 3.14 | Platform, Live | Live tests used a ChatGPT sign-in |
| Windows and macOS, Python 3.11 and 3.14 | Platform | Run by CI on every push. 0.2.3 passed on both |
| Claude Code on Linux | Client | Used with v0.1.1 for long sessions: starting tasks, follow-ups, answering Codex's questions, *Approve for me*, resuming after a restart. Its approval prompt has not been used |
| Claude Desktop and other clients | not verified | Expected to work, because they use the same protocol |
| WSL | not verified | See [WSL](#wsl) |
| Sign-in with an API key | not verified | |

These checks cover specific messages and flows. How a client displays a prompt or handles a long wait needs separate testing. See [validation status](development.md#validation-status) for dated results, including which releases skipped live tests.

Historical [Glama schema](https://glama.ai/mcp/servers/houyhlouis/codex-mcp/schema) record for `v0.5.0` (`29`-tool `full` catalog) reported grade `B 3.0` on `2026-12-28` (prior `v0.4.0` was `B 3.2`) without independently attesting the inspected Git SHA. The registry badge in the README is not evidence of CI on the checked-out commit.

## Backing up and cleaning up

The state folder grows with every task, and nothing in it is removed automatically. Two commands let you manage it. Neither is available to the main agent; you run them yourself in a terminal.

### Backup

```bash
python3 server.py backup
```

If your broker uses a settings file, run `python3 server.py --config FILE backup` with that same file to back up the database in the configured `state_dir`.

This writes a copy of the database into the state folder, named `state.sqlite3.backup-<number>.bak`, checks the copy and prints its path. It works while the broker is running and does not disturb active tasks.

To write the copy somewhere else, add `--destination /absolute/path/file.bak`. The folder must be private to your account and must not be inside a project. An existing file is never overwritten. Backups made this way are kept until you delete them. They contain your prompts and Codex's output, so treat them like the state folder. Restoring a backup loses any changes recorded after that backup was created.

### Cleaning up old data

Cleaning up takes two steps, so that you see what would be removed before anything is removed.

1. Stop the broker, then ask for a plan:

   ```bash
   python3 server.py stop
   python3 server.py prune --older-than 30d
   ```

   The plan lists how much would be removed, how much is protected and why, and a plan ID. Nothing has changed yet. `--older-than` accepts `s`, `m`, `h`, `d` and `w`; a number without a unit means days. Add `--max-bytes N` to remove only as much old data as is needed to get the stored data below `N` bytes.

2. Apply the plan:

   ```bash
   python3 server.py prune --apply --plan-id PLAN_ID
   ```

   The data is checked again first. If anything changed since the plan was made, or the plan is older than one hour, it is refused and you make a new one. Up to 32 plans can wait at the same time; old ones are removed by themselves. Add `--compact` to shrink the database file afterwards; without it, the freed space is reused by new data.

`prune` refuses to run while a broker is running and never stops one itself. Both commands accept `--json`.

**What is removed:** old events, saved results of finished operations, closed questions and approvals, turn results and their artifacts, delegation contracts of finished tasks, records of expired MCP tasks, and attached images that were never sent to Codex.

**What is never removed:**

- anything that belongs to a task that is still running, waiting or queued, or to a task with an open question or approval;
- anything a project reservation or an operation with an unknown outcome still depends on;
- the list of tasks and projects itself;
- images that were sent to Codex, because Codex's own history may still refer to them;
- the record that an operation key was used. A key whose result was removed stays blocked, so that repeating the call can never run the work twice;
- Codex's own history in `~/.codex`, and every file in your projects.

After a cleanup, an old event cursor or an old operation key gets a clear error (`cursor_expired`, `operation_expired`) instead of wrong data. See the [tool reference](tools.md#error-codes). Idle recovered tasks become eligible for operator `prune` only once the terminal turn ledger matches and all other retention protections clear, while immutable results stay pinned across restarts.

**Right after an update from 0.1.x,** the plan may say that some tasks have not been re-checked since the upgrade, and protect everything. Start the server once (`python3 server.py start`), wait a moment while it checks the old tasks with Codex, stop it, and make a new plan.

#### Private backup, prune preview, and restore drill

Run this non-destructive drill with the original compatible binary and original `--config FILE`. Restrict folder and file permissions (`0700` for folders, `0600` for files on macOS/Linux), never overwrite existing backups, and treat the unencrypted SQLite backup as sensitive.

```bash
python3 server.py --config FILE backup --json
python3 server.py --config FILE stop
python3 server.py --config FILE prune --older-than 30d --json
```

1. Confirm the backup JSON reports `integrity_check` equal to `ok` and keep the original backup intact.
2. Review the offline `prune --older-than 30d --json` preview after stopping the old broker. Do not apply cleanup or run destructive commands during this drill.
3. Copy the backup as `state.sqlite3` into a fresh private disposable state directory, and prepare a separate trusted config pointing only to that disposable state directory.
4. Run `python3 server.py --config COPY_CONFIG doctor --json` with the original matching binary and without `--start-broker`. Verify database integrity on the disposable copy, including protected state, and never open the live old database with the new version. Only `0.6.0` and later provide `facts.database.retention_blockers`, so do not require that field from `0.5.0` or older.

Never launch work, replay effects, or run `prune` on a cloned database. This covers SQLite only, while attached images, native history, and project files remain separate, and copied database image paths may still reference originals.

## Updating

Before updating from [`v0.5.0`](https://github.com/houyhlouis/codex-mcp/releases/tag/v0.5.0) (published `2026-12-27` at `b8c5ae97be146649605d107f898bb7dc01de24ae`) to a reviewed `0.6.0` checkout, follow these steps (operators on `v0.4.0` must drain old sessions and migrate through a tagged `v0.5.0` checkout first).

1. Stage a separate reviewed `0.6.0` checkout or source copy and run the offline preview there (the utility did not exist in `0.5.0` or `0.4.0`) with `python scripts/migration_preview.py --config PATH` (input JSON such as `{"version":"0.5.0","profile":"core","allowlist":["codex_send"]}`, accepting `0.4.0` `full`/`core` or `0.5.0` `full`/`core`/`v0.4-full`/`v0.4-core`, and run `python scripts/migration_preview.py --check` to verify `scripts/migration-v0.6.0.json`). The helper consumes the separate JSON inventory, does not modify live state, applies nothing, grants nothing, and flags broader mappings requiring explicit reauthorization or reliable per-selector limits. Pause new admissions and resolve active reviews or record their pending IDs, then return to the original installation and its original configuration for an isolated verified [private backup](#backing-up-and-cleaning-up), check `git status` if you use Git, and stop the old broker before replacing files. Storage layout 11 stays intact, with no consent migration, silent grant, or downgrade. The example below uses default configuration from the original installation, and custom-config users must put the same original `--config FILE` before both `backup` and `stop`.

   ```bash
   cd codex-mcp
   python3 server.py backup --destination /private/path/state-v0.5.0.bak
   python3 server.py stop
   git status
   ```

   Use an isolated private folder outside any project for `--destination`, or omit `--destination` to write inside the state folder. On Windows, use `py -3`.

2. Update the folder after stopping the broker, so the old broker never loads new code. `stop` ends running turns, while commands started by those turns can continue running. A task interrupted by `stop` keeps its project reserved until you call `codex_resume` for it (see [Commands that keep running](troubleshooting.md#commands-that-keep-running)).

   - **Ordinary branch clone with a clean working tree.** Run `git pull --ff-only`.
   - **Detached release-tag clone (such as `--branch v0.5.0`).** A simple `git pull` does not advance a detached tag. Run `git fetch --tags`, then replace `TAG_OR_REVIEWED_SHA` with the target tag or reviewed commit SHA and run `git checkout --detach TAG_OR_REVIEWED_SHA` only after protecting any uncommitted work. If you have local edits, clone into a separate folder instead of discarding them.
   - **New clone for a reviewed `0.6.0` commit.** Run `git clone https://github.com/houyhlouis/codex-mcp.git`, enter the folder, replace `REVIEWED_COMMIT_SHA` with the reviewed commit SHA after protecting any uncommitted work, and run `git checkout --detach REVIEWED_COMMIT_SHA`.
   - **ZIP installation.** Replace the folder with the archive for your chosen [release](https://github.com/houyhlouis/codex-mcp/releases).

3. Check the updated version (`codex-local-mcp 0.6.0` for the `0.6.0` checkout, or `codex-local-mcp 0.5.0` when staying on `v0.5.0`).

   ```bash
   python3 server.py --version
   ```

   ```powershell
   py -3 server.py --version
   ```

4. Restart your MCP client, reconnect, and refresh `tools/list` so cached or typed tools, generated clients, prompts, and allowlists load the current schemas. Inspect any in-flight or uncertain work with `codex_get` and `codex_history` before proceeding. If you skip `stop`, tool calls fail with *"A broker started by a different version or configuration is still running"* until you stop the old broker.

Canonical `full` (`29` tools) and `core` (`16` tools) clients use `operation_id` on keyed mutations (`codex_projects` selection and creation take no key) and `pending_request_id` on approval flows. Retired `v0.4-full` and `v0.4-core` public launch options existed in tagged `v0.5.x` checkouts only and are rejected at `0.6.0`. Keep profiles out of shared broker settings. See the [migration crosswalk](tools.md#migrating-pinned-040-allowlists).

A raw native child cursor kept from a pre-upgrade `0.4` broker must restart discovery, and current callers use a single `nextCursor` to `cursor` sequence keeping `limit`, parent, and archive filters scoped. To roll back, restore the original verified backup with the matching original binary and configuration. Never assume older readers can open newer state, and restoring an older backup loses changes made after that backup. Active handles can expire, expired or unverified forms require fresh human review, and mutations are never replayed automatically.

Migrating historical `v0.4-full` `codex_sessions` import (`action: "import"`) to `codex_import` requires explicit scope review for newly available access and reviewer selection, even when selector-only. An old `v0.4` client keyed retry keeps the same logical operation, ID, and all applicable arguments, removes only known ignored old sibling defaults (for example `codex_queue` `action: "add"` with `limit` `50`), and applies documented prompt and pagination renaming. Never retry changed or uncertain work, and inspect first.

On `0.5.0` `full` and `core`, `codex_options` with `kind: "models"` accepted only `cursor` and `limit`, whereas `0.6.0` also permits `task_id` on that selector to inspect a saved task's different provider. The offline preview flags this scope for review and reauthorization both for a whole-name grant and for a `models`-only selector. Carry forward an approved restriction to the broker default only by omitting `task_id` and enforcing that restriction at the client, because a tool name or selector alone no longer enforces it. Approval of previously allowed defaults grants no new provider access, and nothing is applied or granted automatically.

If you are upgrading from `0.3.0` or earlier, also narrow any overly broad [toolchain paths](configuration.md#toolchain-paths) before starting the updated broker.

## Uninstalling

1. `python3 server.py stop`
2. Remove the server from your client (`claude mcp remove codex --scope user`, or delete it from the JSON configuration).
3. If you installed the package: `python3 -m pip uninstall codex-local-mcp`.
4. Delete the `codex-mcp` folder.
5. Optionally delete the state folder, which holds task history, prompts and output: `~/.local/state/codex-mcp` (or `$XDG_STATE_HOME/codex-mcp`) on macOS/Linux, `%LOCALAPPDATA%\CodexMCP` on Windows.

Codex's own conversation history (in `~/.codex`) is managed by Codex and is not removed.
