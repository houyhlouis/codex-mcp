# Codex MCP

English | [简体中文](README.zh-CN.md)

[![houyhlouis/codex-mcp MCP server](https://glama.ai/mcp/servers/houyhlouis/codex-mcp/badges/score.svg)](https://glama.ai/mcp/servers/houyhlouis/codex-mcp)
[![Tests](https://github.com/houyhlouis/codex-mcp/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/houyhlouis/codex-mcp/actions/workflows/tests.yml)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](#requirements)
[![MIT License](https://img.shields.io/badge/License-MIT-green)](https://github.com/houyhlouis/codex-mcp/blob/main/LICENSE)

![Windows](https://img.shields.io/badge/Windows-supported-0078D4)
![macOS](https://img.shields.io/badge/macOS-supported-000000?logo=apple&logoColor=white)
![Linux](https://img.shields.io/badge/Linux-supported-FCC624?logo=linux&logoColor=black)

**Let Claude Code (or another compatible MCP client) hand coding work to your local OpenAI Codex CLI, and keep a two-way conversation with it.**

Codex MCP is a small local MCP server. The default `full` profile exposes `29` tools, and the optional `core` profile exposes `16` core tools (`codex_list` `source: "native"` is available in `full` only). Version `0.6.0` retains `v0.5.0` canonical operation names, selectors, and defaults (including `follow_up` and `refresh`) and retires the `v0.5.x`-only `v0.4-full` (`34` tools) and `v0.4-core` (`17` tools) public launch options and legacy tool spellings. It turns the Codex CLI on your computer into a persistent coding subagent for your main AI agent.

- **Persistent conversations.** Start a task, send follow-ups, steer or interrupt it, and resume it after a restart.
- **Two-way communication.** Codex can ask the main agent questions (`ask_parent`), and the main agent answers them.
- **Explicit approvals.** No approval is inferred from silence or a timeout. Choose `ask` for human review, or `approve_for_me` for Codex's automatic reviewer. The default `inherit` leaves reviewer choice to native Codex, including automatic review where eligible. Automatic reviewer safety is not guaranteed.
- **Allowlisted Codex sandbox.** Each conversation uses a named Codex permission profile with the project as the sole workspace root (`read` or `write`), minimal system runtime paths, the exact Codex executable, and validated `toolchain_paths`. The server state folder and settings file are denied, command network access stays off unless approved, and external Codex MCP servers and plugins stay disabled unless `allow_external_tools = true`. The Codex process itself still uses your credentials and network access to reach the model service. See [security](docs/security.md#project-boundary-and-sandbox).
- **Native Codex features.** Subagents, plan mode, code review, forks, queues, history, and more.
- **Parallel work and limits.** Optional Git worktrees give parallel tasks their own checkout and hand back a reviewable patch. Small plans start dependent steps in order. Family budgets cap turns, time, tokens, and stored output.
- **No extra dependencies.** Uses only the Python standard library. Works on Windows, macOS, and Linux, using local pipes and sockets only (never a network port).

## Contents

- [Requirements](#requirements)
- [Installation](#installation)
- [Your first task](#your-first-task)
- [Approvals](#approvals)
- [Updating and uninstalling](#updating-and-uninstalling)
- [Troubleshooting](#troubleshooting)
- [How it works](#how-it-works)
- [Documentation](#documentation)
- [Development](#development)

## Requirements

| You need | Version | Check with |
|---|---|---|
| Python | 3.11 or newer | `python3 --version` (Windows: `py -3 --version`) |
| OpenAI Codex CLI | 0.167.0 or newer | `codex --version` |
| A Codex sign-in | ChatGPT account or API key | `codex login status` |
| An MCP client | Claude Code, Claude Desktop, or [another stdio client](docs/installation.md#other-mcp-clients) | |

With valid settings, clients can discover and list tools in either supported profile (`full` or `core`) before you install Codex. Calls that use the broker need a working Codex CLI. Sign in to run a model.

Codex's own sandbox must work on your computer. The bridge never turns it off. On Windows, use a supported [native MXC/elevated sandbox](docs/installation.md#windows-notes). The bridge refuses the legacy `unelevated` mode.

## Installation

The steps below use Claude Code. For other clients, see [Step 5](#step-5-connect-your-mcp-client) and [docs/installation.md](docs/installation.md).

### Step 1: Install Python

- **Windows:** Install Python 3.11+ from [python.org](https://www.python.org/downloads/). In the installer, tick **Add python.exe to PATH**. This also installs the `py` launcher used below.
- **macOS:** `brew install python`, or use the installer from python.org.
- **Linux:** Use your distribution's package, for example `sudo apt install python3`.

### Step 2: Install and sign in to Codex

```bash
npm install -g @openai/codex
codex login
```

Any official installation method works. See [OpenAI's Codex CLI guide](https://developers.openai.com/codex/cli). Then check:

```bash
codex --version
codex login status
```

The version must be **0.167.0 or newer**. Run `codex update` to upgrade an older installation.

### Step 3: Download Codex MCP

<!-- release-status:start -->
- This checkout holds the dated source snapshot for version `0.6.0`, finalized on `2026-12-30`, with GitHub publication pending.
- The latest GitHub release is [`v0.5.0`](https://github.com/houyhlouis/codex-mcp/releases/tag/v0.5.0), published `2026-12-27` at `b8c5ae97be146649605d107f898bb7dc01de24ae`.
- On `2026-12-30`, PyPI returned HTTP `404` for `codex-local-mcp` project JSON and both `0.6.0` and `0.5.0` version endpoints, so no package publication is verified.
- CI for `0.6.0` must pass on the exact commit, including a reviewed manual CLI canary.
- At source freeze, controlled model routing for `0.6.0` was inconclusive. No paid study had run.
- At source freeze, local TDQS for `0.6.0` was not certified, and linting alone does not establish a score.
- At source freeze, Glama TDQS for `0.6.0` was unverified, with the objective of grade `A` at `≥3.8` and no tool graded `C` or worse still open. `@houyhlouis` should check at publication, after `24/48/72` hours, and weekly thereafter, starting a corrective review within `2` business days of any miss. Check separate release records for subsequent evidence.
<!-- release-status:end -->

See the [changelog](CHANGELOG.md) for version notes, and download source directly from GitHub below.

Keep the folder in a permanent location (such as `~/tools/codex-mcp` or `C:\Tools\codex-mcp`), because your MCP client runs the server from there. The repository is public, so no GitHub account is needed.

1. **Staying on released `v0.5.0`.** Download **Source code (zip)** from the [`v0.5.0` release page](https://github.com/houyhlouis/codex-mcp/releases/tag/v0.5.0) and rename the extracted folder to `codex-mcp`, or clone the release tag directly. Use the [`v0.5.0` README](https://github.com/houyhlouis/codex-mcp/blob/v0.5.0/README.md) for version-specific commands only, and trust the linked release page for publication status because that tagged README can carry stale labels and examples. Version `0.5.0` uses `codex_options` with `kind: "models"`.

   ```bash
   git clone --branch v0.5.0 https://github.com/houyhlouis/codex-mcp.git
   cd codex-mcp
   ```

   A clone created with `--branch v0.5.0` sits on a detached tag and does not update with a simple `git pull`. See [Updating and uninstalling](#updating-and-uninstalling) before upgrading.

   With GitHub Desktop, cloning the default branch alone does not pin released `v0.5.0`. Use the release ZIP directly, or after choosing **File → Clone repository**, opening the **URL** tab, entering `https://github.com/houyhlouis/codex-mcp`, choosing a local path, and clicking **Clone**, open a terminal in that clean checkout and pin the tag before checking `--version`.

   ```bash
   git fetch --tags
   git checkout --detach v0.5.0
   ```

2. **Testing `0.6.0` from a reviewed commit.** Clone the repository, replace `REVIEWED_COMMIT_SHA` with the reviewed commit SHA after protecting any uncommitted work, and verify the reported version in Step 4.

   ```bash
   git clone https://github.com/houyhlouis/codex-mcp.git
   cd codex-mcp
   git checkout --detach REVIEWED_COMMIT_SHA
   ```

Nothing needs to be installed after downloading. The server runs straight from this folder. If you want a `codex-local-mcp` command, see [installing as a Python package](docs/installation.md#installing-as-a-python-package-optional).

### Step 4: Check that it works

Run these commands inside the `codex-mcp` folder. `--version` prints `codex-local-mcp 0.5.0` for released `v0.5.0`, or `codex-local-mcp 0.6.0` for a checked-out `0.6.0` commit.

macOS / Linux:

```bash
python3 server.py --version
python3 server.py status
```

Windows (PowerShell):

```powershell
py -3 server.py --version
py -3 server.py status
```

`status` starts the background broker and Codex, then prints JSON that should include `"signed_in": true`. It does not run a model or use any quota. The broker keeps running in the background and is started again automatically when needed.

### Step 5: Connect your MCP client

**Claude Code.** Run this inside the `codex-mcp` folder.

macOS / Linux:

```bash
claude mcp add --transport stdio --scope user codex -- python3 "$PWD/server.py" serve
```

Windows (PowerShell):

```powershell
claude mcp add --transport stdio --scope user codex -- py -3 "$PWD\server.py" serve
```

`--scope user` makes the server available in all your projects. Leave it out to add it to the current project only. Check the connection with `claude mcp list`, or type `/mcp` inside Claude Code. `codex` should show as connected.

**Claude Desktop and other clients.** Add this entry to the client's MCP configuration file, then restart the client. In Claude Desktop, open **Settings → Developer → Edit Config**.

```json
{
  "mcpServers": {
    "codex": {
      "command": "python3",
      "args": ["/absolute/path/to/codex-mcp/server.py", "serve"]
    }
  }
}
```

On Windows use `"command": "py"` and `"args": ["-3", "C:\\Tools\\codex-mcp\\server.py", "serve"]`. Ready-made examples are in [examples/mcp.json](examples/mcp.json) and [examples/mcp.windows.json](examples/mcp.windows.json).

The server defaults to the `full` profile (`29` tools). The optional `core` profile exposes `16` core tools. The `v0.4-full` (`34` tools) and `v0.4-core` (`17` tools) public launch options existed in `v0.5.x` only and are retired at `0.6.0`. See [tool profiles](docs/installation.md#tool-profiles) and the [migration crosswalk](docs/tools.md#migrating-pinned-040-allowlists).

### Step 6 (optional): Teach your agent the workflow

Copy [examples/CLAUDE.md](examples/CLAUDE.md) into your project's `CLAUDE.md` (or your agent's instructions file). It explains how to poll for progress, answer questions and treat approvals.

No configuration file is needed. Optional settings, such as a custom Codex path or concurrency limit, are described in [docs/configuration.md](docs/configuration.md).

## Your first task

Ask your main agent in plain language:

```text
Use Codex in this project to find out why the tests fail and fix them.
Keep me updated and answer any questions it asks.
```

```text
Create a new project folder ~/projects/todo-cli and ask Codex to build a small
command-line to-do app with tests. Use "Approve for me" for this task.
```

```text
Continue the same Codex conversation: add a --json flag and run the tests again.
```

### Basic task flow and IDs

1. **Select a project.** Call keyless `codex_projects` and use the returned `projects[].id` (or `id` and `project_id` from `select` and `create`).
2. **Preflight options (optional).** Call `codex_options` to list visible models (`kind: "models"`) and enabled project skills (`kind: "skills"` with `workdir`, `project_id`, or `task_id`). Preflight starts no work.
3. **Start the task.** Call `codex_start` with a fresh `operation_id`. For sensitive inspection, pass `access: "read"` and `approval_mode: "ask"`. For an ordinary successful call, the returned task record contains `id`. On MCP `2025-06-18` and newer, read `result.structuredContent.id` on the successful JSON-RPC reply. On earlier text-only revisions, parse `result.content[0].text` as JSON and read its `id`. `server.py call` prints that plain object with top-level `id`. Pass that value as `task_id` on later calls, and never use raw `result.id` or the JSON-RPC `id`.
4. **Keep IDs distinct.** Use `tasks[].id` from `codex_list` (`source: "bridge"`) for already registered tasks. Keep native `sessions[].thread_id`, current `turn_id`, and `expected_turn_id` distinct. With MCP `2026-07-28` Tasks augmentation, `taskId` is an opaque handle for `tasks/get` and is not `task_id`. Under default `--task-mode auto`, eligible calls may return a Tasks handle that holds clients waiting for terminal output, so launch `python3 server.py serve --task-mode acknowledgment` when the waiting agent must receive `id` immediately and answer `ask_parent` itself (new admissions only, existing Tasks handles still work). The `--task-mode` flag applies to `0.6.0` only and is unavailable on `v0.5.0`.
5. **Follow progress and read evidence.** Poll `codex_events` until the turn ends. Use `codex_get` for state, `workspace_claims`, permission records, and `reconciliation`. Read turn results (`view: "result"`), artifact bytes (`view: "artifact"`), and the latest reported native diff (`view: "diff"`) with `codex_evidence`. When a page returns optional `next_reads`, remember that the entry neither grants authorization nor makes every continuation passive (`codex_subagents` `refresh: true` may adopt or resume, and `codex_evidence` `view: "result"` can trigger budget accounting). Check the original scope, effect, and authorization first, run only the exact returned arguments without editing tokens, offsets, or pins, and stop on `continuation_warning` without guessing or writing blindly.
6. **Handle pending requests.** Use the server-issued `pending_request_id` from the inbox for `codex_requests` (`view: "details"`), `codex_prompt_human`, and `codex_respond`. Canonical `full` and `core` profiles reject `request_id` on tool inputs (legacy `request_id` input belonged to `v0.5.x` and earlier). Verified pending summaries may add `response_tool` and a kind-matched `response_template` with deliberately invalid blank placeholders that never grant acceptance or authority.

Reuse an `operation_id` only for an identical retry when safe. On uncertain delivery, inspect `codex_get` and `codex_history` before acting, and never start new work automatically. Handle both `isError: true` tool results and JSON-RPC errors. Never send fields from sibling branches, even when equal to a default. See [Two kinds of `request_id`](docs/tools.md#two-kinds-of-request_id) and the [usage guide](docs/usage.md).

### Watching several tasks

- For one task, call `codex_events` with `task_id` and `include_descendants: false`.
- For global `codex_events` polling with `view: "outcome"`, pass `tasks_next_cursor` as `tasks_cursor` until it is `null`. Keep `tasks_cursor`, per-task `cursors`, and inbox `requests_cursor` independent, and omit `after`, `event_seq`, and `event_offset` entirely even when zero.
- For large repeated sweeps, page `codex_list` with `view: "compact"` and `limit` up to `50` (`next_cursor` as `cursor`), skip empty pages, then call `codex_events` with `view: "outcome"` and explicit `task_ids` for each window. Send only saved `cursors` matching those IDs and merge returned values by task ID. See [Watching several tasks](docs/tools.md#watching-several-tasks).

### Plans (canonical `full` only)

On canonical `full`, `codex_plans` supports keyless `action: "validate"` previews with optional `settings` placed directly on `action: "start"` nodes (such as `access: "read"` and `approval_mode: "ask"`). Only call `submit` after explicit authorization, because `submit` can start paid work immediately. Plan prompt limits (`16,384` bytes) and compact JSON spec limits (`65,536` bytes) count UTF-8 bytes including JSON escaping, so `6,000` Chinese characters can occupy `18,000` bytes and exceed the prompt limit. Plan handoffs stay limited to same-project bounded references, and Codex uses `ask_parent` for authorized excerpts.

Switching from `core` to `full` requires explicit authorization, restart, and reconnect with `--tool-profile full`. See [plans](docs/tools.md#plans).

## Approvals

Codex asks for approval before actions outside its sandbox, such as running a command that needs network access. You choose who decides for each task with `approval_mode`:

| Mode | Who decides |
|---|---|
| `inherit` (default) | Native Codex chooses the reviewer according to your Codex configuration, including automatic review where eligible. On Codex `0.180.0`, this can use automatic decisions on eligible write sessions ([upstream release](https://github.com/openai/codex/releases/tag/rust-v0.180.0)). Do not treat `inherit` as a guaranteed human reviewer. |
| `ask` | You. The request is shown as a prompt in your MCP client, or you review it in a terminal. |
| `approve_for_me` | Codex's built-in automatic reviewer. It can approve or deny while the sandbox stays on, without guaranteeing reviewer safety. |

For sensitive inspection, explicitly set `approval_mode` to `"ask"` and `access` to `"read"`. The bridge does not advertise experimental `requiredHumanApproval`. Use a supporting native client for [managed `humanCommand` checkpoints](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/app-server/README.md#managed-human-command-checkpoints). See [approvals](docs/security.md#approvals).

- **Passive inspection.** Call `codex_requests` with `view: "details"` and `pending_request_id`. `offset` defaults to `0`, and it never prompts even when `offset` is omitted and the client supports forms.
- **Human prompt.** Call `codex_prompt_human` with `pending_request_id` (no caller-supplied answer or authorization) in a trusted client.
- **Direct response.** Call `codex_respond` with `pending_request_id` for parent guidance, denials, typed answers, and authorized responses under live checks.
- **Code review.** Call `codex_review` (`full` only) to start a separate code review turn.
- **Migration.** The `v0.4-full` and `v0.4-core` public launch options and legacy `codex_review_request` spelling were for `v0.5.x` only and are retired at `0.6.0`. See the [migration crosswalk](docs/tools.md#migrating-pinned-040-allowlists).

The main agent can always *deny* a request, but it cannot *approve* one on your behalf unless you explicitly enable `approval_relay` in the [configuration](docs/configuration.md). If your client cannot show prompts, review the request in a terminal with the command below.

```bash
python3 server.py review REQUEST_ID
```

## Updating and uninstalling

**Update** when no task is working. First check the old version with `python3 server.py --version` and keep a [private backup](docs/installation.md#backing-up-and-cleaning-up). If you use a settings file, stop the old broker with `python3 server.py --config FILE stop` using that same file. On Windows, use `py -3 server.py stop`.

Check `git status` first so local edits stay safe, then update according to how you downloaded the folder.

```bash
cd codex-mcp
python3 server.py stop
git status
```

- **Ordinary branch clone with a clean working tree.** Run `git pull --ff-only`.
- **Detached release-tag clone (such as `--branch v0.5.0`).** A simple `git pull` does not advance a detached tag. Run `git fetch --tags`, then replace `TAG_OR_REVIEWED_SHA` with the target tag or reviewed commit SHA and run `git checkout --detach TAG_OR_REVIEWED_SHA` only after protecting any uncommitted work. If you have local changes, clone into a separate folder instead of discarding them.
- **ZIP installation.** Stop the broker first, then replace the folder with the **Source code (zip)** for your chosen [release](https://github.com/houyhlouis/codex-mcp/releases).

When moving from `v0.5.0` to `0.6.0`, follow these steps (operators on `v0.4.0` must drain old sessions and migrate through a tagged `v0.5.0` checkout first).

1. Stage a separate reviewed `0.6.0` checkout or source copy and run the preview there (the utility did not exist in `0.5.0` or `0.4.0`) using `python scripts/migration_preview.py --config PATH` (input JSON such as `{"version":"0.5.0","profile":"core","allowlist":["codex_send"]}`, accepting `0.4.0` `full`/`core` or `0.5.0` `full`/`core`/`v0.4-full`/`v0.4-core`, and run `python scripts/migration_preview.py --check` to verify `scripts/migration-v0.6.0.json`). The helper consumes the separate JSON inventory, does not modify live state, applies nothing, grants nothing, and flags broader mappings requiring explicit reauthorization or reliable per-selector limits. Pause new admissions, and resolve active reviews or record their pending IDs.
2. Return to the original installation and its original configuration (`--config FILE` if configured), save an isolated verified [private backup](docs/installation.md#backing-up-and-cleaning-up), and stop the old broker before replacing files. Storage layout 11 with a disposable evidence index remains in use, with no consent migration, silent grant, or downgrade.
3. Replace the folder with your reviewed `0.6.0` checkout or archive, then **restart your MCP client** with canonical `--tool-profile full` (`29` tools) or `--tool-profile core` (`16` tools), reconnect, and refresh cached `tools/list`. Retired `v0.4-full` and `v0.4-core` launch options are rejected at `0.6.0`.
4. Inspect pending work, workspace claims, and receipts, and reconcile uncertain delivery with `codex_get` and `codex_history` before issuing any new `operation_id`. Mutations are never replayed automatically, and expired or unverified forms require fresh human review. Keep profiles out of shared broker settings. See the [migration crosswalk](docs/tools.md#migrating-pinned-040-allowlists).

To roll back, restore the original verified backup with the matching original binary and configuration. Never assume older readers can open newer state, and restoring a backup loses changes made after that backup.

If you are coming from `0.3.0` or earlier, also narrow any overly broad [toolchain paths](docs/configuration.md#toolchain-paths) before starting the updated broker.

The broker identity includes the version. Stopping it first prevents it from loading new files and avoids a version mismatch when you reconnect. A task interrupted by the stop keeps its project reserved until you call `codex_resume` for it.

**Uninstall:**

1. `python3 server.py stop`
2. `claude mcp remove codex --scope user` (or remove the entry from your client's configuration)
3. Delete the `codex-mcp` folder.
4. Optionally delete the saved task history: `~/.local/state/codex-mcp` on macOS/Linux, `%LOCALAPPDATA%\CodexMCP` on Windows.

## Troubleshooting

| Problem | What to do |
|---|---|
| Anything unclear | Run `python3 server.py doctor`. It can check the CLI version in a temporary home and query a running broker. By default it starts no broker and uses no model. See [troubleshooting](docs/troubleshooting.md#run-the-doctor-first). |
| `Codex executable not found` | If `doctor` reports `config_ok` and `binary_missing`, check your client's `PATH` or update `codex_binary` to the full path in your [config file](docs/configuration.md). Malformed TOML gives `config_invalid`. |
| `codex` does not appear in `/mcp` | Check the path in your client's configuration and run the same command by hand, for example `python3 /path/to/server.py status`. |
| A broker from a different version, configuration or Codex home (`CODEX_HOME`) is running | Run `python3 server.py stop` (with the same `--config` if you use one), then retry. Use one state folder (`state_dir`) per Codex home. |
| A task is stuck in `waiting` | It is waiting for an answer or approval. Ask the main agent to list pending requests, or run `server.py review REQUEST_ID`. |
| A conversation cannot be read or resumed | Native refusals preserve existing workspace claims and report a redacted `native_rejected` error with a numeric `native_code` when available, while transport failures or lost acknowledgements can return other error codes or uncertain delivery. Inspect `codex_get` and `codex_history`, then deliberately retry `codex_resume` with a new `operation_id` if recovery is still needed. Failed inspection alone never justifies deletion, and `codex_delete` is permanent with explicit intent and `confirm_thread_id`. See [docs/troubleshooting.md](docs/troubleshooting.md#common-problems). |
| Something else | See [docs/troubleshooting.md](docs/troubleshooting.md). The private log is `broker.log` in the state folder. |

## How it works

```mermaid
flowchart LR
    A[Main agent<br/>e.g. Claude Code] <-->|MCP over stdio| B[server.py serve]
    B <-->|private local socket / pipe| C[Background broker]
    C <-->|app-server protocol| D[Codex CLI]
    D --> E[Your project]
```

The MCP server that your client starts is a thin adapter. A background *broker* owns the Codex connection, stores tasks and events in a private SQLite database, and keeps running when the client disconnects. A reconnecting client can read retained events within retention limits (pruned ranges return `cursor_expired`, and `bridge/event_gap` records skipped streamed deltas under backpressure). Uncertain mutations are never replayed automatically and require inspecting `codex_get` and `codex_history`. See [architecture](docs/architecture.md) and [security](docs/security.md).

The sandbox allowlist applies to the commands Codex runs, not to Codex itself. The Codex process still uses your sign-in and the network to reach the model. [Security](docs/security.md#project-boundary-and-sandbox) lists what commands can read, change, and reach.

## Documentation

Browse these guides in English or Simplified Chinese on the [GitHub Wiki](https://github.com/houyhlouis/codex-mcp/wiki).

| Guide | What it covers |
|---|---|
| [Installation details](docs/installation.md) | Other MCP clients, package install, Windows notes, running the broker manually |
| [Usage guide](docs/usage.md) | The task workflow, approvals, subagents, plan mode, forks, queues, recovery |
| [Tool reference](docs/tools.md) | Tool arguments, task states and response formats |
| [Configuration](docs/configuration.md) | Optional settings file |
| [Troubleshooting](docs/troubleshooting.md) | Common errors and how to fix them |
| [Security](docs/security.md) | Trust model, sandbox, approvals and stored data |
| [Architecture](docs/architecture.md) | Components, message flow and delivery guarantees |
| [Limitations](docs/limitations.md) | What is intentionally not supported, and workarounds |
| [Development](docs/development.md) | Tests, CI, live checks and release packaging |
| [Changelog](CHANGELOG.md) | Release notes |

## Development

```bash
python3 scripts/run_tests.py
```

The offline suite uses a simulated Codex process and uses no model quota. `python3 -m unittest discover -v` remains available as an optional manual unit run. [CI](https://github.com/houyhlouis/codex-mcp/actions/workflows/tests.yml) runs `python3 scripts/run_tests.py` on Windows, macOS and Linux with Python 3.11 and 3.14 after every push, and also checks the native protocol against the pinned Codex versions (`0.167.0` and `0.180.0`). See [docs/development.md](docs/development.md) and [CONTRIBUTING.md](CONTRIBUTING.md).

Historical [Glama schema](https://glama.ai/mcp/servers/houyhlouis/codex-mcp/schema) record for `v0.5.0` (`29`-tool `full` catalog) reported grade `B 3.0` on `2026-12-28` (prior `v0.4.0` was `B 3.2`) without independently attesting the inspected Git SHA. The registry badge at the top of this page is not evidence of CI on the checked-out commit.

## License

[MIT](https://github.com/houyhlouis/codex-mcp/blob/main/LICENSE)
