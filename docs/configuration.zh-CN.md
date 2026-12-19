# 配置

[English](configuration.md) | 简体中文 · [返回 README](../README.zh-CN.md)

**不需要任何配置文件。** 项目由主代理在运行时通过 `codex_projects` 或 `workdir` 参数选择，不需要维护允许使用的工作区列表。

只有在需要修改以下默认值时，才需要创建配置文件。

## 设置项

| 设置 | 默认值 | 说明 |
|---|---|---|
| `codex_binary` | `"codex"`（在 `PATH` 中查找） | Codex 程序：可以写单独的命令名，也可以写绝对路径。见[如何查找 Codex](#如何查找-codex) |
| `state_dir` | `~/.local/state/codex-mcp`（macOS/Linux，或 `$XDG_STATE_HOME/codex-mcp`）；`%LOCALAPPDATA%\CodexMCP`（Windows） | broker 的数据库、日志和套接字所在的私有文件夹。必须是专用的绝对路径，不能是主目录。在 macOS/Linux 上，完整套接字路径不能超过 100 字节。每个 Codex 主目录请使用各自的文件夹，见[Codex 主目录与状态文件夹](#codex-主目录与状态文件夹) |
| `max_tasks` | `4` | 同时运行的独立任务组数量（1–32） |
| `toolchain_paths` | `[]` | 用绝对路径指定额外允许**只读**访问的工具文件或目录。沙箱默认允许读取必要的系统运行时文件和 Codex 可执行文件本身。见[工具链路径](#工具链路径) |
| `approval_relay` | `false` | 设为 `true` 时，主代理可以代你*批准*请求。除非你完全信任主代理，否则请保持关闭。*Approve for me* 不需要它 |
| `sandbox_process_check` | `true` | 仅 Linux。在释放项目或让新任务使用项目之前，服务器会查找该项目中残留的 Codex 沙箱进程。只要还有这样的进程，项目就保持占用。见 [Linux 上的残留进程](tools.zh-CN.md#linux-上的残留进程)。在 macOS 和 Windows 上不起作用 |
| `worktrees` | `false` | 启用 [`codex_worktrees`](tools.zh-CN.md#git-工作树)，在仓库旁边准备 Git 工作树 |
| `worktree_root` | 未设置 | 新工作树的存放位置，代替默认的 `REPO.worktrees/`。请用绝对路径指定属于你本人的专用私有目录（`chmod 700`），不能使用主目录 |
| `[budget]` | 不限制 | 每个新任务组的默认[预算](tools.zh-CN.md#任务组用量与预算)包括 `max_turns`、`max_children`、`max_active_seconds`、`max_tokens` 和 `max_output_bytes`。已有任务组保留各自的预算 |
| `allow_external_tools` | `false` | 设为 `true` 时，Codex 任务可以使用你 Codex 配置中已有的外部 MCP 服务器和插件。它们运行在项目沙箱之外 |

示例（另见 [config.example.toml](../config.example.toml)）：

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

在 Windows 上请使用 TOML 单引号字符串，这样反斜杠无需转义：

```toml
codex_binary = 'C:\Tools\codex\codex.exe'
```

路径可以以 `~` 开头，但 `$HOME`、`%USERPROFILE%` 等环境变量**不会**被展开。

## 如何查找 Codex

`codex_binary` 有两种写法：

- **单独的命令名**，例如 `codex`（默认值）。服务器会在 `PATH` 列出的文件夹中查找，但只查找写成绝对路径的条目。空条目以及 `.`、`bin` 这样的相对条目在所有平台上都会被跳过。所以即使 MCP 客户端启动时所在的文件夹里恰好有一个名为 `codex` 的文件，它也不会被使用。在 macOS 和 Linux 上，该文件还必须有可执行权限。
- **绝对路径**，例如 `/usr/local/bin/codex` 或 `~/tools/codex/codex`。如果 MCP 客户端看到的 `PATH` 与终端不同，请使用这种写法。

`./bin/codex`、`bin/codex` 这样的相对路径会被拒绝：

```text
codex_binary='./bin/codex' is a relative path; the broker runs from a different working directory. Set codex_binary to an absolute path
```

broker 是一个独立的后台进程，有自己的工作目录，相对路径在那里会指向别的位置。请改写为完整路径。

如果找不到 Codex，并且有 `PATH` 条目被跳过，错误信息会以 `Empty or relative PATH entries were ignored` 结尾。这时可以把 Codex 所在的文件夹以绝对路径加入 `PATH`，或者把 `codex_binary` 设为完整路径。

**从 0.1.1 升级时**，请注意这个旧版本在 macOS 和 Linux 上会使用 `PATH` 中的相对条目，也接受相对路径形式的 `codex_binary`。如果你依赖其中任何一种，请把 `codex_binary` 设为 Codex 程序的绝对路径。

## 工具链路径

只授予工具所需文件或目录的读取权限，例如 `/opt/toolchains/node-22`。每个条目必须指向已存在的目录，或只有一个硬链接的普通文件。请使用绝对路径，路径中不得包含 `..`、符号链接、目录联接点或其他重解析点。桥接服务在加载配置时会检查每个条目，生成沙箱权限配置时还会再次检查。

这些授权也受[项目边界](security.zh-CN.md#项目边界与沙箱)限制。你的主目录或 `CODEX_HOME` 下的专用子目录也可以符合要求。如果允许读取整个主目录或包含 `CODEX_HOME/auth.json` 的目录，就会暴露凭据，因此桥接服务会拒绝此类授权。

升级时，请在替换文件前用相同的 `--config` 参数停止旧版 broker。启动新版服务器前，请移除被拒绝的条目或缩小其授权范围。仅在停机和本地维护时，`stop`、`backup`、`prune` 和 `incident-export` 可以忽略按旧规则允许、现已失效的授权。新版沙箱绝不会获得这些权限。

## 使用配置文件

在所有运行服务器的地方，都要把 `--config` 写在命令**之前**：

```bash
python3 server.py --config ~/.config/codex-mcp/config.toml serve      # 写在 MCP 客户端配置中
python3 server.py --config ~/.config/codex-mcp/config.toml status
python3 server.py --config ~/.config/codex-mcp/config.toml stop
```

修改配置文件后，运行 `stop` 并重启 MCP 客户端。正在运行的 broker 会拒绝使用不同配置的客户端。

## Codex 主目录与状态文件夹

加载配置时，服务器会固定实际生效的 Codex 主目录，并把它纳入 broker 的身份标识。主目录由环境变量 `CODEX_HOME` 指定，默认值 `~/.codex` 在 `CODEX_HOME` 未设置或为空时生效。路径中的 `~` 会被展开，相对路径按 MCP 客户端启动时所在的文件夹解析，符号链接也会被解析。在 Windows 上不区分字母大小写。因此，指向同一文件夹的不同写法都算同一个主目录。broker 及其启动的 Codex 进程都使用这个固定的主目录。拒绝包含 Codex `auth.json` 的项目文件夹时，检查的也是同一个主目录。

一个 broker 只服务一个状态文件夹。如果客户端实际生效的主目录与正在运行的 broker 不同，在任何工具运行前就会以 `broker_identity_mismatch`（`retryable: false`，`uncertain: false`）拒绝：

```text
The running broker uses a different Codex home (CODEX_HOME). Stop it with `python server.py stop` (add the same --config option if you use one), then retry. Use separate state directories (state_dir) to run different Codex homes at the same time.
```

其他身份差异（版本或其他设置不同），以及与 0.2.3 或更早版本的 broker 不一致时，仍保持通用提示：``A broker started by a different version or configuration is still running for this state directory. Stop it with `python server.py stop` (add the same --config option if you use one), then retry``。普通工具错误绝不会包含主目录路径；`server.py stop` 和 broker 的健康报告在主目录不一致时仍可正常使用。

- **同时使用两个 Codex 主目录：** 使用两个具有不同绝对 `state_dir` 的配置文件，并用各自的 `--config` 启动每个 MCP 客户端。
- **把一个状态文件夹切换到另一个主目录：** 先运行 `python3 server.py --config FILE stop`（未使用配置文件时运行 `python3 server.py stop`），再从另一个主目录重新连接。保存在该状态文件夹中的任务仍指向旧主目录里的对话，新主目录中的 Codex 无法恢复它们，因此建议每个 Codex 主目录单独使用一个状态文件夹。

在同一个主目录内更换登录账号不会被检测到，因为主目录相同，身份标识也相同。`CODEX_PROFILE` 不属于身份标识：桥接服务使用自己的权限配置，从不传递 `--profile`。

## 配置文件的要求

- 文件必须属于你本人，且其他用户不可写。在 macOS/Linux 上运行 `chmod 600 config.toml`。
- 不要把它放在交给 Codex 的任何项目文件夹中。Codex 无法访问配置文件和状态文件夹。
- 未知的设置项会被拒绝，因此拼写错误会被报告出来，而不是被默默忽略。

## 从早期开发版本升级

旧的 `[workspace_roots]` 段已被移除。请从配置文件中删除它，然后运行 `stop`。用 `workdir` 或 `project_id` 代替旧的 `root` 和相对 `path` 参数。已有任务会自动迁移，使用前会重新检查其目录。
