# Configuration

English | [简体中文](configuration.zh-CN.md) · [Back to README](../README.md)

**No configuration file is needed.** Projects are chosen by the main agent at run time with `codex_projects` or a `workdir` argument. There is no list of allowed workspaces to maintain.

Create a settings file only to change one of the defaults below.

## Settings

| Setting | Default | Description |
|---|---|---|
| `codex_binary` | `"codex"` (looked up on `PATH`) | The Codex program: a plain command name or an absolute path. See [How Codex is found](#how-codex-is-found) |
| `state_dir` | `~/.local/state/codex-mcp` (macOS/Linux, or `$XDG_STATE_HOME/codex-mcp`); `%LOCALAPPDATA%\CodexMCP` (Windows) | Private folder for the broker's database, log and socket. Must be an absolute path of its own, not your home folder. On macOS/Linux the full socket path must fit in 100 bytes. Use one per Codex home; see [Codex home and state folders](#codex-home-and-state-folders) |
| `max_tasks` | `4` | How many independent task families may run at the same time (1–32) |
| `toolchain_paths` | `[]` | Extra **read-only** access to specific tool files or directories by absolute path. Minimal system runtimes and the exact Codex executable are already readable. See [Toolchain paths](#toolchain-paths) |
| `approval_relay` | `false` | If `true`, the main agent may *approve* requests on your behalf. Leave it off unless you fully trust the main agent. Not needed for *Approve for me* |
| `sandbox_process_check` | `true` | Linux only. Before a project is freed or newly taken, the server looks for leftover Codex sandbox processes in it and keeps the project reserved while any exist. See [Leftover processes on Linux](tools.md#leftover-processes-on-linux). Has no effect on macOS and Windows |
| `worktrees` | `false` | Turns on [`codex_worktrees`](tools.md#worktrees), which prepares Git worktrees next to a repository |
| `worktree_root` | not set | Where new worktrees go instead of `REPO.worktrees/`. An absolute folder of its own, owned by you and private (`chmod 700`), not your home folder |
| `[budget]` | no limits | Default [budget](tools.md#family-usage-and-budgets) for every new task family: `max_turns`, `max_children`, `max_active_seconds`, `max_tokens`, `max_output_bytes`. Existing families keep theirs |
| `allow_external_tools` | `false` | If `true`, Codex tasks may use the external MCP servers and plugins already configured in your Codex setup. These run outside the project sandbox |

Example (see [config.example.toml](../config.example.toml)):

```toml
# ~/.config/codex-mcp/config.toml
codex_binary = "/usr/local/bin/codex"
max_tasks = 2
toolchain_paths = ["/opt/toolchains/node-22"]
worktrees = true

[budget]
max_turns = 50
max_active_seconds = 7200
```

On Windows, use TOML single-quoted strings so that backslashes need no escaping:

```toml
codex_binary = 'C:\Tools\codex\codex.exe'
```

Paths may start with `~`. Environment variables such as `$HOME` or `%USERPROFILE%` are **not** expanded.

## How Codex is found

`codex_binary` can be written in two ways:

- **A plain command name**, such as `codex` (the default). The server looks for it in the folders listed in `PATH`, but only in entries that are absolute paths. Empty entries and relative entries such as `.` or `bin` are skipped on every platform. So a file named `codex` in whatever folder your MCP client starts in is never picked up. On macOS and Linux the file must also be executable.
- **An absolute path**, such as `/usr/local/bin/codex` or `~/tools/codex/codex`. Use this if your MCP client does not see the same `PATH` as your terminal.

A relative path such as `./bin/codex` or `bin/codex` is rejected:

```text
codex_binary='./bin/codex' is a relative path; the broker runs from a different working directory. Set codex_binary to an absolute path
```

The broker is a separate background process with its own working directory, so a relative path would point somewhere else there. Write the full path instead.

If Codex is not found and some `PATH` entries were skipped, the error ends with `Empty or relative PATH entries were ignored`. Either add Codex's folder to `PATH` as an absolute path, or set `codex_binary` to the full path.

**Upgrading from 0.1.1:** that version used relative `PATH` entries on macOS and Linux and accepted a relative `codex_binary`. If you relied on either, set `codex_binary` to the absolute path of your Codex program.

## Toolchain paths

Grant only the file or directory a tool needs, such as `/opt/toolchains/node-22`. Each entry must name an existing directory or a regular file with a single hard link. Use an absolute path without `..`, symlinks, junctions or other reparse points. The bridge checks each entry when it loads the settings and again when it builds the sandbox profiles.

The [project boundaries](security.md#project-boundary-and-sandbox) also apply to these grants. A dedicated folder under your home or `CODEX_HOME` can qualify. Granting your whole home or the directory containing `CODEX_HOME/auth.json` would expose credentials and is refused.

When upgrading, stop the old broker with the same `--config` before replacing files. Remove or narrow rejected entries before starting the new server. For shutdown and local maintenance only, `stop`, `backup`, `prune` and `incident-export` can discard grants accepted under the old rules. Those grants never reach the new sandbox.

## Using the file

Pass `--config` **before** the command, everywhere you run the server:

```bash
python3 server.py --config ~/.config/codex-mcp/config.toml serve      # in the MCP client configuration
python3 server.py --config ~/.config/codex-mcp/config.toml status
python3 server.py --config ~/.config/codex-mcp/config.toml stop
```

After changing the file, run `stop` and restart your MCP client. A running broker refuses clients that use a different configuration.

## Codex home and state folders

When the configuration is loaded, the server fixes the effective Codex home and includes it in the broker's identity. The effective home is the `CODEX_HOME` environment variable, or `~/.codex` when `CODEX_HOME` is unset or empty. `~` is expanded, a relative path is taken from the folder the MCP client starts in, and symbolic links are resolved. On Windows, letter case does not matter. Different spellings of the same folder therefore count as the same home. Both the broker and the Codex process it starts use this captured home. The check that refuses a project folder containing Codex's `auth.json` uses the same home.

One broker serves one state folder. A client whose effective home differs from the running broker's is refused before any tool runs with `broker_identity_mismatch` (`retryable: false`, `uncertain: false`):

```text
The running broker uses a different Codex home (CODEX_HOME). Stop it with `python server.py stop` (add the same --config option if you use one), then retry. Use separate state directories (state_dir) to run different Codex homes at the same time.
```

Any other difference in version or settings (and any mismatch against a broker from 0.2.3 or older) keeps the generic message: ``A broker started by a different version or configuration is still running for this state directory. Stop it with `python server.py stop` (add the same --config option if you use one), then retry``. Ordinary tool errors never contain the home paths. `server.py stop` and the broker's health report still work across a mismatch.

- **Two Codex homes at the same time:** use two settings files with different absolute `state_dir` values, and start each MCP client with its own `--config`.
- **Switching one state folder to another home:** run `python3 server.py --config FILE stop` (or `python3 server.py stop` without a settings file), then reconnect from the other home. Tasks saved in that state folder keep pointing to conversations in the old home, which Codex in the new home cannot resume. Prefer one state folder per Codex home.

Changing the signed-in account inside the same home is not detected, because the home folder is the same. `CODEX_PROFILE` is not part of the identity: the bridge uses its own permission profiles and never passes `--profile`.

## Rules for the settings file

- It must be owned by you and not writable by other users. On macOS/Linux, run `chmod 600 config.toml`.
- Keep it outside any project folder that you give to Codex. Codex is denied access to the settings file and the state folder.
- Unknown keys are rejected, so typos are reported instead of silently ignored.

## Upgrading from early development versions

The old `[workspace_roots]` section has been removed. Delete it from your settings file, then run `stop`. Use `workdir` or `project_id` instead of the old `root` and relative `path` arguments. Existing tasks are migrated automatically and their directories are checked again before use.
