# Codex MCP

English | [简体中文](README.zh-CN.md)

[![houyhlouis/codex-mcp MCP server](https://glama.ai/mcp/servers/houyhlouis/codex-mcp/badges/score.svg)](https://glama.ai/mcp/servers/houyhlouis/codex-mcp)
[![Tests](https://github.com/houyhlouis/codex-mcp/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/houyhlouis/codex-mcp/actions/workflows/tests.yml)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](#requirements)
[![MIT License](https://img.shields.io/badge/License-MIT-green)](LICENSE)

![Windows](https://img.shields.io/badge/Windows-supported-0078D4)
![macOS](https://img.shields.io/badge/macOS-supported-000000?logo=apple&logoColor=white)
![Linux](https://img.shields.io/badge/Linux-supported-FCC624?logo=linux&logoColor=black)

**Let Claude Code (or another compatible MCP client) hand coding work to your local OpenAI Codex CLI, and keep a two-way conversation with it.**

Codex MCP is a small local MCP server (`29` tools in default `full`, `16` core tools in optional `core`, with `codex_list` `source: "native"` available in `full` only). It turns the Codex CLI on your computer into a persistent coding subagent for your main AI agent.

- **Persistent conversations.** Start a task, send follow-ups, steer or interrupt it, and resume it after a restart.
- **Two-way communication.** Codex can ask the main agent questions (`ask_parent`), and the main agent answers them.
- **Safe approvals.** Nothing is approved silently. Choose `ask` for human review, or `approve_for_me` for Codex's automatic reviewer. The default `inherit` leaves reviewer choice to native Codex, including automatic review where eligible.
- **Project-scoped sandbox.** Codex's commands can change files only in the task's project folder, and they have no network access unless you approve it. Outside the project they can read only what programs need to run. See [security](docs/security.md#project-boundary-and-sandbox).
- **Native Codex features.** Subagents, plan mode, code review, forks, queues, history and more.
- **Parallel work and limits.** Optional Git worktrees give parallel tasks their own checkout and hand back a reviewable patch; small plans start dependent steps in order; family budgets cap turns, time, tokens and stored output.
- **No extra dependencies.** Uses only the Python standard library. Works on Windows, macOS and Linux, using local pipes and sockets only (never a network port).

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

With valid settings, clients can discover and list tools in any supported profile (`full`, `core`, `v0.4-full` or `v0.4-core`) before you install Codex. Calls that use the broker need a working Codex CLI. Sign in to run a model.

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

This guide covers the [unreleased 0.5.0 candidate](CHANGELOG.md). The latest GitHub release is `v0.4.0`, published on 2026-12-20 at `55498873463dc6eb97123da183c8c443ac9b612a`. Check your copy with `python3 server.py --version`.

Get the code from the [codex-mcp repository](https://github.com/houyhlouis/codex-mcp) and keep the folder in a permanent location (for example `~/tools/codex-mcp` or `C:\Tools\codex-mcp`), because your MCP client runs the server from there. The repository is public, so you don't need a GitHub account.

- **Git:**

  ```bash
  git clone https://github.com/houyhlouis/codex-mcp.git
  cd codex-mcp
  ```

- **GitHub Desktop:** Choose **File → Clone repository**, open the **URL** tab, enter `https://github.com/houyhlouis/codex-mcp`, choose a local path, and click **Clone**.
- **ZIP:** On the [latest release](https://github.com/houyhlouis/codex-mcp/releases/latest) page, download **Source code (zip)** and extract it. Rename the extracted folder to `codex-mcp`.

Nothing needs to be installed after downloading: the server runs straight from this folder. If you would rather have a `codex-local-mcp` command, see [installing as a Python package](docs/installation.md#installing-as-a-python-package-optional).

### Step 4: Check that it works

Run these commands in the `codex-mcp` folder.

macOS / Linux:

```bash
python3 server.py --version     # codex-local-mcp 0.5.0
python3 server.py status
```

Windows (PowerShell):

```powershell
py -3 server.py --version       # codex-local-mcp 0.5.0
py -3 server.py status
```

`status` starts the background broker and Codex, then prints JSON that should include `"signed_in": true`. It does not run a model or use any quota. The broker keeps running in the background and is started again automatically when it is needed.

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

**Claude Desktop and other clients.** Add this to the client's MCP configuration file (for Claude Desktop: **Settings → Developer → Edit Config**), then restart the client:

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

On Windows use `"command": "py"` and `"args": ["-3", "C:\\Tools\\codex-mcp\\server.py", "serve"]`. Ready-made files: [examples/mcp.json](examples/mcp.json) and [examples/mcp.windows.json](examples/mcp.windows.json).

By default, the server uses the `full` profile. The optional `core` profile exposes a smaller workflow set. Explicit `--tool-profile v0.4-full` and `--tool-profile v0.4-core` profiles retain the released `v0.4.0` contract during migration. See [tool profiles](docs/installation.md#tool-profiles).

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

Behind the scenes, the main agent selects a project with `codex_projects`, can preflight visible models (`kind: "models"`) and enabled project skills (`kind: "skills"` with `workdir`, `project_id` or `task_id`) via `codex_options` without starting work, starts work with `codex_start`, and polls `codex_events` until the turn finishes. It answers Codex's questions with `codex_respond`, checks state, workspace claims, permissions and recovery with `codex_get`, and reads turn evidence (`view: "result"`), artifact bytes (`view: "artifact"`) and the latest reported diff (`view: "diff"`) with `codex_evidence`. On canonical `full` only, `codex_plans` supports keyless `action: "validate"` previews with optional `settings` directly on `action: "start"` nodes (such as `access: "read"` and `approval_mode: "ask"`). Only submit after explicit authorization, because `submit` can start paid work immediately. Plan handoffs stay limited to same-project bounded references, and Codex uses `ask_parent` for authorized excerpts. Moving from `core` to `full` requires explicit authorization, restart, and reconnect with `--tool-profile full`. On `v0.4-core`, switch to `--tool-profile v0.4-full` for legacy plan actions, or explicitly choose `--tool-profile full` to use `validate` or start-node `settings`. `v0.4-full` rejects `validate` and rejects `settings` on `action: "start"` nodes for new submissions. See the [usage guide](docs/usage.md) and [plans](docs/tools.md#plans) for the full workflow and examples.

For global `codex_events` polling with `view: "outcome"`, pass `tasks_next_cursor` as `tasks_cursor` until it is `null`. Keep `tasks_cursor`, per-task `cursors`, and inbox `requests_cursor` independent. For large repeated sweeps, page `codex_list` with `view: "compact"` and `limit` up to `50` (`next_cursor` as `cursor`), skip empty pages, then call `codex_events` with `view: "outcome"` and explicit `task_ids` for each window. Send only the saved `cursors` that apply to those IDs and merge returned values by task ID. See [Watching several tasks](docs/tools.md#watching-several-tasks). For one task, pass `task_id` with `include_descendants: false`. Handle both `isError: true` tool results and JSON-RPC errors, and inspect state before retrying uncertain calls.

Canonical `full` and `core` clients use `operation_id` for keyed state-changing calls (`codex_projects` selection and creation take no key) and `pending_request_id` from the inbox for `codex_requests` (`view: "details"`), `codex_prompt_human` and `codex_respond`. On current `full` and `core`, `request_id` is rejected on tool inputs and accepted only on `--tool-profile v0.4-full` and `--tool-profile v0.4-core`. Reuse an `operation_id` only for an identical retry when safe, and inspect uncertain deliveries before acting. See [Two kinds of `request_id`](docs/tools.md#two-kinds-of-request_id) in the [tools reference](docs/tools.md).

## Approvals

Codex asks for approval before actions outside its sandbox, such as running a command that needs network access. You choose who decides for each task with `approval_mode`:

| Mode | Who decides |
|---|---|
| `inherit` (default) | Native Codex chooses the reviewer according to your Codex configuration, including automatic review where eligible. On Codex `0.180.0`, this can use automatic decisions on eligible write sessions ([upstream release](https://github.com/openai/codex/releases/tag/rust-v0.180.0)). Do not treat `inherit` as a guaranteed human reviewer. |
| `ask` | You. The request is shown as a prompt in your MCP client, or you review it in a terminal. |
| `approve_for_me` | Codex's built-in automatic reviewer. It can approve or deny while the sandbox stays on. |

For sensitive inspection, set `approval_mode` to `"ask"` explicitly and `access` to `"read"`. The bridge does not advertise experimental `requiredHumanApproval`. Use a supporting native client for [managed `humanCommand` checkpoints](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/app-server/README.md#managed-human-command-checkpoints). See [approvals](docs/security.md#approvals).

To inspect a pending approval proposal passively, call `codex_requests` with `view: "details"` and `pending_request_id` (`offset` defaults to `0`, and it never prompts even when no `offset` is supplied and the client supports forms). To ask a human in a trusted client, call `codex_prompt_human` with `pending_request_id` (no caller-supplied answer or authorization). `codex_respond` handles parent guidance, denials, typed answers and authorized responses under existing live checks. `codex_review` starts a separate code review. During `0.5.x` migration, explicit `--tool-profile v0.4-full` and `--tool-profile v0.4-core` retain `codex_review_request`, where `mode: "details"` or any `offset` (including `0`) reads passively, `mode: "prompt"` forbids `offset`, and omitting both keeps the legacy interactive path.

The main agent can always *deny* a request, but it cannot *approve* one on your behalf unless you explicitly enable `approval_relay` in the [configuration](docs/configuration.md). If your client cannot show prompts, review the request in a terminal with the command below.

```bash
python3 server.py review REQUEST_ID
```

## Updating and uninstalling

**Update** when no task is working. First check the old version with `python3 server.py --version` and keep a [private backup](docs/installation.md#backing-up-and-cleaning-up). If you use a settings file, stop the old broker with `python3 server.py --config FILE stop` using that same file.

```bash
cd codex-mcp
python3 server.py stop
git pull
```

For a ZIP installation, stop the broker first, then replace the folder with the **Source code (zip)** for your chosen [release](https://github.com/houyhlouis/codex-mcp/releases). On Windows, use `py -3 server.py stop`.

When moving from `v0.4.0` to the unreleased `0.5.0` candidate, save an isolated private backup and stop the old broker with its original settings (`--config FILE` if configured) before replacing files. This `0.5.0` candidate keeps storage layout 11 with a disposable evidence index. After updating, **restart your MCP client**, reconnect and refresh `tools/list`, and inspect any in-flight or uncertain work with `codex_get` and `codex_history` before proceeding. Canonical `full` and `core` clients use `operation_id` and `pending_request_id`. Clients that still rely on `v0.4.0` names, allowlists or `request_id` inputs can pass `--tool-profile v0.4-full` or `--tool-profile v0.4-core` to `serve` or `call` throughout `0.5.x`. Keep profiles out of shared broker settings. Restoring an older backup loses changes made after that backup. Active handles can expire, and mutations are never replayed automatically.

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

The MCP server that your client starts is a thin adapter. A background *broker* owns the Codex connection, stores tasks and events in a private SQLite database, and keeps running when the client disconnects. A reconnecting client can catch up from where it left off. See [architecture](docs/architecture.md) and [security](docs/security.md).

The sandbox applies to the commands Codex runs, not to Codex itself: the Codex process still uses your sign-in and the network to reach the model. [Security](docs/security.md#project-boundary-and-sandbox) lists exactly what commands can read and change.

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
python3 -m unittest discover -v
```

The offline suite uses a simulated Codex process and uses no model quota. [CI](https://github.com/houyhlouis/codex-mcp/actions/workflows/tests.yml) runs it on Windows, macOS and Linux with Python 3.11 and 3.14 after every push, and also checks the native protocol against the tested Codex version. See [docs/development.md](docs/development.md) and [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE)
