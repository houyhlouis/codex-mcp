# 安装细节

[English](installation.md) | 简体中文 · [返回 README](../README.zh-CN.md)

大多数人只需按 [README](../README.zh-CN.md#安装) 中的分步指南安装。本页介绍其他选项。

<!-- release-status:start -->
- 本检出目录包含版本 `0.6.0` 的带日期源码快照（定稿于 `2026-12-30`），GitHub 发布仍待完成。
- 最新 GitHub 发布版为 [`v0.5.0`](https://github.com/houyhlouis/codex-mcp/releases/tag/v0.5.0)，发布于 `2026-12-27`，提交为 `b8c5ae97be146649605d107f898bb7dc01de24ae`。
- `2026-12-30` 查询 PyPI 时，`codex-local-mcp` 项目 JSON 以及 `0.6.0` 和 `0.5.0` 两个版本接口均返回 HTTP `404`，未核验到任何软件包发布。
- `0.6.0` 的 CI 须在精确提交上通过，并包含经人工审阅的 CLI 金丝雀结果。
- 源码定稿时，`0.6.0` 的受控模型路由尚无定论，未运行付费研究。
- 源码定稿时，`0.6.0` 的本地 TDQS 未认证，静态检查本身不构成评分。
- 源码定稿时，`0.6.0` 的 Glama TDQS 仍未验证，评级 `A`（`≥3.8`）且无任何工具为 `C` 或更低的目标尚未达成。`@houyhlouis` 应在发布时、`24/48/72` 小时后以及此后每周检查，未达标时在 `2` 个工作日内启动整改审阅。后续证据请查阅独立的发布记录。
<!-- release-status:end -->

停留在 `v0.5.0` 的用户请使用 `git clone --branch v0.5.0 https://github.com/houyhlouis/codex-mcp.git` 获取代码，[`v0.5.0` 中文 README](https://github.com/houyhlouis/codex-mcp/blob/v0.5.0/README.zh-CN.md) 仅用于参考该版本的专用命令，发布状态请以所链接的发布页为准，因为该标签内的 README 可能包含过时的标签与示例。版本 `0.5.0` 使用带 `kind: "models"` 的 `codex_options`。

- [服务器如何启动](#服务器如何启动)
- [MCP 客户端配置](#mcp-客户端配置)
- [以 Python 包安装（可选）](#以-python-包安装可选)
- [使用配置文件](#使用配置文件)
- [Windows 说明](#windows-说明)
- [手动运行 broker](#手动运行-broker)
- [验证安装](#验证安装)
- [已验证的范围](#已验证的范围)
- [备份与清理](#备份与清理)
- [更新](#更新)
- [卸载](#卸载)

## 服务器如何启动

MCP 客户端启动 `server.py serve`，并通过 stdin/stdout 与之通信。服务器会立即校验配置。只要配置有效，即使尚未安装 Codex，客户端也能在 `full` 和 `core` 两种工具集配置下先调用旧版 `initialize` 或 MCP 2026-07-28 的 `server/discover`，再用 `tools/list` 列出工具。

首次处理需要 **broker** 的请求时，服务器必须先找到可信的 Codex 可执行文件。随后 `serve` 会连接到正在运行的 broker，或启动一个新的 broker。broker 会启动 `codex app-server` 并保持其运行。未登录时也能调用 `codex_status` 查看状态。请在让 Codex 运行模型前登录。

| 命令 | 用途 |
|---|---|
| `server.py serve` | 供客户端配置使用的 MCP 服务器。接受可选的 `--tool-profile`（默认 `full`，或 `core`），以及仅适用于 `0.6.0` 的 `--task-mode`（默认 `auto`，或 `acknowledgment`，在 `v0.5.0` 上不可用） |
| `server.py status` | 必要时启动 broker，并显示 Codex 版本和登录状态 |
| `server.py start` | 必要时启动 broker，并输出其进程 ID |
| `server.py stop` | 停止 broker，并等待它完全退出 |
| `server.py review REQUEST_ID` | 在交互式终端中回答审批或问题 |
| `server.py doctor` | 检查安装情况。如果 Codex 可用，还会在隔离环境中检查其版本。检查不调用模型，默认不启动 broker。见[故障排除](troubleshooting.zh-CN.md#先运行-doctor) |
| `server.py backup` | 保存一份状态数据库副本，见[备份与清理](#备份与清理) |
| `server.py prune` | 先显示计划，再从状态数据库中删除旧数据 |
| `server.py incident-export` | 为问题报告导出某个任务的结构（不含内容），见[报告问题](troubleshooting.zh-CN.md#报告问题) |
| `server.py worktree` | 在终端中准备、检查、交付或删除 Git 工作树，与 [`codex_worktrees`](tools.zh-CN.md#git-工作树) 使用同一个辅助程序。请在主检出目录中没有 Codex 任务运行时使用 |
| `server.py call TOOL --args JSON` | 直接调用单个工具用于诊断。接受可选的 `--tool-profile`（默认 `full`，或 `core`） |
| `server.py --version` | 显示版本 |

`--config` 等全局选项要写在命令**之前**，例如 `server.py --config /path/config.toml serve`。

## MCP 客户端配置

所有地方都请使用绝对路径，因为 MCP 客户端会在它自己的工作目录中启动服务器。

### Claude Code

```bash
# macOS / Linux，在 codex-mcp 文件夹中执行
claude mcp add --transport stdio --scope user codex -- python3 "$PWD/server.py" serve
```

```powershell
# Windows PowerShell，在 codex-mcp 文件夹中执行
claude mcp add --transport stdio --scope user codex -- py -3 "$PWD\server.py" serve
```

| 范围 | 含义 |
|---|---|
| `--scope user` | 在你所有的项目中可用 |
| `--scope local`（默认） | 只在当前项目中、只对你可用 |
| `--scope project` | 写入项目的 `.mcp.json`，与协作者共享。只有每个人的服务器都在相同路径时才适用 |

用 `claude mcp list` 或在 Claude Code 中输入 `/mcp` 检查。用 `claude mcp remove codex --scope user` 删除。

### Claude Desktop

打开 **Settings → Developer → Edit Config**，这会打开 `claude_desktop_config.json`（macOS 位于 `~/Library/Application Support/Claude/`，Windows 位于 `%APPDATA%\Claude\`）。添加服务器后重启 Claude Desktop：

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

Windows 上请使用以下配置。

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

### 其他 MCP 客户端

只要客户端能启动 **stdio** 服务器，并且使用下面列出的某个 MCP 版本，就可以使用。配置以下参数。

- **命令** `python3`（Windows `py`）
- **参数** `/absolute/path/to/codex-mcp/server.py serve`（Windows `-3 C:\path\to\codex-mcp\server.py serve`）

**支持的 MCP 版本**包括 2024-11-05、2025-03-26、2025-06-18、2025-11-25 和 2026-07-28。在 2026-07-28 版本上只支持 stdio 传输，并可使用可选的 Tasks 扩展。在默认的 `--task-mode auto` 下，符合条件的调用可能返回 Tasks 句柄并使部分客户端自动等待终态输出，因此当调用方代理需要亲自回答 `ask_parent` 时，请使用 `python3 server.py serve --task-mode acknowledgment`（仅影响新受理的调用，已有 Tasks 句柄仍可继续使用）。`--task-mode` 参数仅适用于 `0.6.0`，在 `v0.5.0` 上不可用。详见[工具参考](tools.zh-CN.md#mcp-2026-07-28-与-tasks)。

只有支持*表单交互*（form elicitation，MCP 2025-06-18 或更新版本）的客户端才能显示**审批提示框**。使用其他客户端时，请在终端运行 `python3 server.py review REQUEST_ID` 来批准请求，其余功能不受影响。

桥接服务不会通告实验性的 `requiredHumanApproval`。对于[托管的 `humanCommand` 检查点](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/app-server/README.md#managed-human-command-checkpoints)，请使用支持该功能的原生客户端。详见[审批](security.zh-CN.md#审批)。

**已测试的范围**见[已验证的范围](#已验证的范围)。

### 工具集配置

`server.py serve` 和 `server.py call` 接受可选参数 `--tool-profile {full,core}`（以 Python 包安装后为 `codex-local-mcp serve --tool-profile ...` 和 `codex-local-mcp call --tool-profile ...`）。传入无效值会在命令行被拒绝（退出码 2）。其他命令（`review`、`doctor`、`status`、`stop` 等）不接受 `--tool-profile`。

- `full` 在现有和新配置中保持默认，提供面向常规编程、控制与运维工作流的 `29` 个工具。
- `core` 为可选配置，提供 `16` 个工具（包含全部 `codex_options` 类型和 `codex_status` 的 `health`/`limits`，并将 `codex_list` 限制为 `source: "bridge"`）。目前尚未通过将 `core` 推荐为默认值的正式实测对比，探索性的首步操作试点记录见[开发指南](development.zh-CN.md#2026-12-25-第-6-阶段有序接口对比)。

`v0.4-full`（`34` 个工具）和 `v0.4-core`（`17` 个工具）公开启动选项及旧版工具拼写仅存在于标记的 `v0.5.x` 检出中，并已在 `0.6.0` 退役。标准的 `full` 和 `core` 客户端对需要操作标识的变更操作使用 `operation_id`（`codex_projects` 的选择和创建无需操作标识），对审批流程使用 `pending_request_id`，并在工具输入上拒绝 `request_id`（返回 `invalid_arguments`）。完整工具清单与拒绝调用说明见[工具集配置](tools.zh-CN.md#工具集配置)，`0.4` → `0.5` → `0.6` 映射与离线允许列表预览辅助脚本（`python scripts/migration_preview.py --check` 和 `--config PATH`）见[迁移对照表](tools.zh-CN.md#迁移固定的-040-允许列表)。

如需在客户端配置中指定工具集，请在 `args` 中紧跟 `"serve"` 添加 `"--tool-profile"` 和目标配置名，其余参数保持不变（包括 Windows 的 `"-3"` 或 WSL 的 `"python3"`）。在 Claude Code 中可运行以下命令。

```bash
claude mcp add --transport stdio --scope user codex -- python3 "$PWD/server.py" serve --tool-profile core
```

工具集配置在每个连接期间固定不变，也不会写入共享 broker 设置。它不是安全边界，只要其他设置相同，使用不同工具集的前端会共享同一个 broker 并看到相同的任务。切换配置时，请修改客户端命令，让客户端重启 MCP 服务器，重新连接并再次调用 `tools/list` 刷新缓存的 schema，同时更新引用旧契约的生成客户端、提示词或允许列表。

已有的 broker 回执、操作键预留、原始绑定内的待处理表单以及任务句柄继续保留在存储结构 `11` 上并保持各自生命周期，不迁移用户同意状态，也不自动重放。过期或未核验的表单须经全新的人工审核。

## 以 Python 包安装（可选）

直接在文件夹中运行 `server.py` 无需安装。如果你希望在 `PATH` 中有一个命令，可以从下载的文件夹安装这个包：

```bash
cd codex-mcp
python3 -m pip install .
codex-local-mcp --version
```

然后在客户端配置中使用 `codex-local-mcp serve`，例如 `claude mcp add --transport stdio --scope user codex -- codex-local-mcp serve`。如果你的 Linux 发行版禁止全局 `pip`，请使用 `pipx install .` 或虚拟环境。更新源码后需要再运行一次 `pip install .`。

这三个名称彼此不同。仓库叫 `codex-mcp`，Python 包和它的命令叫 `codex-local-mcp`，Python 模块叫 `codex_local_mcp`。`2026-12-29` 查询 PyPI 上 `codex-local-mcp` 的项目 JSON 端点和 `0.5.0` 版本 JSON 端点均返回 HTTP `404`，这与 GitHub 发布相互独立，因此安装指南使用 GitHub 源码。请始终从文件夹安装。

## 使用配置文件

配置文件是可选的，只在需要修改默认值（例如 Codex 路径、并发上限）时才创建，见[配置](configuration.zh-CN.md)。在客户端命令中传入：

```bash
claude mcp add --transport stdio --scope user codex -- python3 "$PWD/server.py" --config /absolute/path/config.toml serve
```

运行 `status`、`stop` 和 `review` 时也要使用同一个 `--config`。

## Windows 说明

- 如果 `python` 不在 `PATH` 中，请使用 `py` 启动器（`py -3`）。
- 如果 `codex` 是通过 npm 安装的，桥接服务会自动在 `codex.cmd` 启动脚本背后找到原生的 `codex.exe`。如果找不到，请在配置文件中把 `codex_binary` 设为 `codex.exe` 的完整路径。
- 旧版 **unelevated** Windows 沙箱无法落实禁止读取的规则。桥接服务会拒绝使用它并返回 `native_protocol_incompatible`。请在 Codex 中选择能正常运行的原生 MXC/elevated 沙箱。见 OpenAI 的 [Windows 沙箱指南](https://learn.chatgpt.com/docs/windows/windows-sandbox)。
- 通信使用只有你的 Windows 账户才能打开的私有命名管道，不使用网络端口。
- 状态保存在 `%LOCALAPPDATA%\CodexMCP`。不需要 WSL。

### WSL

Codex MCP 要么完全运行在 Windows 上，要么完全运行在 WSL 内。服务器、Python、Codex CLI 和项目目录必须位于同一个环境中，因为沙箱和路径检查都属于 Codex 所运行的那个系统。

- **全部在 WSL 中，客户端也在 WSL 中**（例如从 WSL 终端启动的 Claude Code）：按照 Linux 的说明操作。
- **全部在 WSL 中，但客户端在 Windows 上**（例如 Claude Desktop）：让客户端通过 `wsl.exe` 启动服务器：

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

  现成的配置文件见 [examples/mcp.wsl.json](../examples/mcp.wsl.json)。项目目录要使用 Linux 路径，例如 `/home/me/projects/demo`。项目应放在 Linux 文件系统中，不要放在 `/mnt/c` 下，那里的文件权限行为不同。`server.py review`、`status`、`stop` 和 `doctor` 也要在 WSL 内运行。
- **不要混用。** Windows 上的服务器不能使用安装在 WSL 中的 Codex，反过来也不行。如果 `doctor` 在你的终端里通过，而客户端却失败，请检查客户端是在哪个环境中启动服务器的。

以上 WSL 用法是根据服务器的工作方式推导出来的，维护者没有实际试过。

## 手动运行 broker

有些 MCP 宿主程序（例如 Windows 上的 Python SDK v2 客户端）采用的子进程监管机制会在前端退出时终止所有子进程，后台 broker 也会随之被结束。如果每次关闭客户端任务都会停止，请先在客户端外部使用相同的 Codex 主目录和配置独立启动一个持久的共享 broker，然后再连接客户端。

```bash
python server.py --config FILE start
```

如果使用默认设置，可省略 `--config FILE`。之后 MCP 服务器会连接到这个共享 broker，无需采用任何不安全的进程绕过方案。

## 验证安装

`--version` 对已发布的 [`v0.5.0`](https://github.com/houyhlouis/codex-mcp/releases/tag/v0.5.0) 输出 `codex-local-mcp 0.5.0`，对已检出的 `0.6.0` 提交输出 `codex-local-mcp 0.6.0`。

macOS / Linux

```bash
python3 server.py --version
python3 server.py status        # "signed_in": true，codex_version 为 0.167.0 或更新
```

Windows（PowerShell）

```powershell
py -3 server.py --version
py -3 server.py status
```

请只运行与你检出版本匹配的那一条模型列表检查。`v0.5.0` 和 `0.6.0` 均使用带 `kind: "models"` 的 `codex_options`。

**已发布的 `v0.5.0`（macOS / Linux）**

```bash
python3 server.py call codex_options --args '{"kind": "models", "limit": 3}'
```

**版本 `0.6.0` 标准 `full`（macOS / Linux）**

```bash
python3 server.py call codex_options --args '{"kind": "models", "limit": 3}'
```

在 Windows PowerShell 上，请通过 stdin 传入 JSON，以便在旧版本中保留引号。

**已发布的 `v0.5.0`（Windows PowerShell）**

```powershell
'{"kind": "models", "limit": 3}' | py -3 server.py call codex_options --args -
```

**版本 `0.6.0` 标准 `full`（Windows PowerShell）**

```powershell
'{"kind": "models", "limit": 3}' | py -3 server.py call codex_options --args -
```

普通的 `codex_start` 调用成功后，`server.py call` 会直接打印包含顶层 `id` 的纯任务记录 JSON 对象。MCP `2025-06-18` 及更新版本返回 `result.structuredContent.id`，仅返回文本的旧版本需将 `result.content[0].text` 解析为 JSON 后读取其 `id`。后续调用请将该值作为 `task_id` 传入，切勿使用裸 `result.id` 或 JSON-RPC 的 `id`。启用 MCP `2026-07-28` Tasks 扩展时，`taskId` 是供 `tasks/get` 使用的不透明句柄，不是 `task_id`。

以上命令都不会调用模型。离线测试套件不需要登录 Codex，见[开发文档](development.zh-CN.md)。

要在不启动 broker 的情况下检查安装，请运行 `python3 server.py doctor`。它可能会向已在运行的 broker 查询健康状况和登录状态。见[故障排除](troubleshooting.zh-CN.md#先运行-doctor)。

`status` 输出中的 `compatibility` 字段会标明经过测试的版本（`0.167.0` 和 `0.180.0`）。未列出的中间版本、更新版本和符合条件的预发布版本，即使通过了[协议检查](development.zh-CN.md#可选的兼容性检查)，在运行时仍会标为 `untested`。`2026-12-29` 经独立核对 GitHub 发布页、npm 与 PyPI，最新稳定版 Codex CLI 为 `0.180.0`（下限 `0.167.0` 不变），最新稳定版 MCP Python SDK 为 `2.4.1`。另请注意，[上游文档](https://learn.chatgpt.com/docs/mcp-server)已明确说明移除第一方 `codex mcp-server` 命令，且 App Server 命令仍属实验性质，不支持生产工作负载。本桥接服务继续使用直连 stdio App Server 协议，不回退到已移除命令。

## 已验证的范围

“能用”可以有不同的含义，所以下面每一行都说明了它是怎样验证的。

| 级别 | 含义 |
|---|---|
| **协议** | 自动对照 MCP 规范或 Codex 生成的 Schema 检查消息。原生 stdio 冒烟测试还会使用临时配置启动真实的 CLI，全程不使用账号 |
| **平台** | 离线测试套件在该操作系统和 Python 版本上运行过 |
| **真实运行** | 用真实的 Codex 账户运行过 |
| **客户端** | 通过该客户端的真实界面使用过 |

| 组合 | 验证级别 | 说明 |
|---|---|---|
| MCP 2024-11-05、2025-03-26、2025-06-18、2025-11-25 | 协议 | 通过 stdio 测试。隔离的 `mcp==1.26.0`（`scripts/sdk_check.py`）已在 Linux Python 3.11.18 和 3.14.4 上使用模拟 Codex 覆盖 `full` 和 `core` 配置的 `2025-11-25` 握手、调用和表单。`scripts/check_mcp_schemas.py` 对照固定的上游 Schema 检查了 13 条旧版记录帧 |
| MCP 2026-07-28（含 Tasks） | 协议 | `scripts/check_mcp_schemas.py` 对照 3 份按提交和哈希固定的官方 JSON Schema 校验了 32 条新版核心与 Tasks 记录帧。CI 在全部三个操作系统的 Python `3.11` 和 `3.14` 独立虚拟环境中分别运行 `mcp==1.26.0` 和 `mcp==1.30.0` 的 `scripts/sdk_check.py` 以及 `mcp==2.4.1` 的 `scripts/sdk_check_v2.py`（配合仅用于测试的 `scripts/sdk_tasks.py`）（未对未运行提交声明托管 CI 通过）。真实 Codex CLI `0.180.0` MCP 客户端经桥接 stdio 对接独立回环提供方（无真实账户推理）覆盖了十条流程（八条自动流程含目标网络拒绝、两条确认流程、一次忽略关闭和一次显式取消，零次意外取消），其中无表单场景仅刻意移除了客户端能力。另外，[`tests.mcp_client_probe`](development.zh-CN.md#可选的-codex-mcp-客户端探测) 已在 Linux Python `3.11` 和 `3.14` 上针对合成回环 HTTP MCP 服务器（非本桥接服务）测试了 Codex `0.180.0`。终端用户界面与真实账户仍未测试 |
| Codex CLI 0.167.0 | 协议、真实运行 | 保留了 0.167.0 的历史真实运行记录。服务器消息会对照 Codex 生成的 schema 验证。更旧的版本会被拒绝，未列出的中间版本、更新版本和符合条件的预发布版本会标记为 `untested` |
| Codex CLI 0.180.0 | 协议 | 已在无真实账号的隔离环境中完成真实启动、配置、权限配置、分叉和审核方检查。尚未针对 0.180.0 运行真实模型提供方测试 |
| Linux，Python 3.11 和 3.14 | 平台、真实运行 | 真实运行测试使用 ChatGPT 登录 |
| Windows 和 macOS，Python 3.11 和 3.14 | 平台 | 每次推送后由 CI 运行。0.2.3 在两个系统上都通过了 |
| Linux 上的 Claude Code | 客户端 | 曾配合 v0.1.1 长时间使用：启动任务、后续指令、回答 Codex 的问题、*Approve for me*、重启后恢复。它的审批提示框没有使用过 |
| Claude Desktop 及其他客户端 | 未验证 | 它们使用相同的协议，预计可以正常工作 |
| WSL | 未验证 | 见 [WSL](#wsl) |
| 使用 API 密钥登录 | 未验证 | |

这些检查覆盖特定的消息和流程。客户端如何显示提示框或处理长时间的等待，需要另行测试。带日期的测试结果和跳过真实环境测试的版本见[验证状态](development.zh-CN.md#验证状态)。

[Glama schema](https://glama.ai/mcp/servers/houyhlouis/codex-mcp/schema) 上针对 `v0.5.0`（`29` 个工具的 `full` 目录）的历史记录于 `2026-12-28` 评为 `B 3.0`（此前 `v0.4.0` 为 `B 3.2`），未独立证实所检查的 Git SHA。README 中的注册表徽章不代表当前检出提交的 CI 状态。

## 备份与清理

状态目录会随着每个任务增长，其中的内容不会被自动删除。有两个命令可以用来管理它。主代理无法使用这两个命令，需要你自己在终端里运行。

### 备份

```bash
python3 server.py backup
```

如果 broker 使用了配置文件，请用 `python3 server.py --config FILE backup` 指定同一份配置文件，备份 `state_dir` 所指定目录中的数据库。

这会在状态目录中写入一份数据库副本，文件名为 `state.sqlite3.backup-<number>.bak`，检查副本后输出其路径。broker 运行时也可以执行，不会影响正在进行的任务。

如果要把副本写到别处，加上 `--destination /absolute/path/file.bak`。目标目录必须只有你的账户可以访问，并且不能位于项目目录内。已存在的文件不会被覆盖。这样生成的备份会一直保留，直到你自己删除。备份里有你的提示词和 Codex 的输出，请像保护状态目录一样保护它。恢复备份会丢失备份之后产生的变更。

### 清理旧数据

清理分两步进行，这样在删除任何内容之前，你可以先看到将要删除什么。

1. 停止 broker，然后生成清理计划：

   ```bash
   python3 server.py stop
   python3 server.py prune --older-than 30d
   ```

   计划会列出将删除多少数据、有多少数据受保护及其原因，并给出一个计划 ID。此时还没有任何改动。`--older-than` 支持 `s`、`m`、`h`、`d`、`w`；不带单位的数字表示天数。加上 `--max-bytes N`，则只删除必要的旧数据，使保存的数据降到 `N` 字节以下。

2. 执行计划：

   ```bash
   python3 server.py prune --apply --plan-id PLAN_ID
   ```

   执行前会重新检查数据。如果生成计划之后有任何变化，或者计划已超过一小时，就会被拒绝，需要重新生成。最多可以同时保留 32 个计划，旧的计划会自动清除。加上 `--compact` 可以在之后压缩数据库文件；不加的话，释放的空间会留给新数据使用。

broker 运行时 `prune` 会拒绝执行，它也绝不会自己去停止 broker。两个命令都支持 `--json`。

**会被删除的内容**包括旧事件、已完成操作保存的结果、已关闭的问题和审批、回合结果及其产物、已结束任务的委派约定、已过期的 MCP 任务记录，以及从未发送给 Codex 的图片。

**绝不会被删除的内容：**

- 属于仍在运行、等待或排队的任务的任何内容，以及有未处理问题或审批的任务的任何内容；
- 项目占用记录或结果未知的操作仍然依赖的任何内容；
- 任务和项目列表本身；
- 已发送给 Codex 的图片，因为 Codex 自己的历史记录可能仍在引用它们；
- 操作键已被使用的记录。结果被删除后，这个键仍然保持锁定，因此重复调用绝不会让工作执行两次；
- `~/.codex` 中 Codex 自己的历史记录，以及你项目中的所有文件。

清理之后，旧的事件游标或旧的操作键会得到明确的错误（`cursor_expired`、`operation_expired`），而不是错误的数据。见[工具参考](tools.zh-CN.md#错误代码)。空闲的已恢复任务仅在终态回合账本匹配且其他全部保留保护均已解除后，才符合操作者 `prune` 的清理条件，不可变结果在重启后仍保持固定。

**刚从 0.1.x 升级后**，计划可能会提示有些任务尚未重新检查，并保护所有数据。这时启动一次服务器（`python3 server.py start`），稍等片刻让它向 Codex 核对旧任务，然后停止它，再重新生成计划。

#### 私有备份、清理预览与恢复演练

使用原有兼容二进制文件和原有 `--config FILE` 执行以下非破坏性演练。请限制目录与文件权限（macOS/Linux 上目录设为 `0700`、文件设为 `0600`），绝不覆盖已有备份，并把未加密的 SQLite 备份视为敏感数据加以保护。

```bash
python3 server.py --config FILE backup --json
python3 server.py --config FILE stop
python3 server.py --config FILE prune --older-than 30d --json
```

1. 确认备份 JSON 报告的 `integrity_check` 为 `ok`，并完好保留原始备份。
2. 停止旧版 broker 后，审阅离线的 `prune --older-than 30d --json` 预览。演练期间不要应用清理，也不要执行任何破坏性命令。
3. 将备份副本作为 `state.sqlite3` 放入全新的私有临时状态目录，并准备一份仅指向该临时状态目录的独立受信任配置文件。
4. 使用与原安装匹配的原有二进制文件运行 `python3 server.py --config COPY_CONFIG doctor --json`（不要加 `--start-broker`），在该一次性副本上核验数据库完整性（含受保护状态），切勿用新版本打开在线旧数据库。仅 `0.6.0` 及更新版本提供 `facts.database.retention_blockers`，请勿要求 `0.5.0` 或更早版本返回该字段。

切勿在克隆数据库上启动工作、重放操作效果或执行 `prune`。本演练仅涵盖 SQLite，已附加图片、原生历史与项目文件均独立存放，复制后的数据库中的图片路径仍可能指向原始文件。

## 更新

从 [`v0.5.0`](https://github.com/houyhlouis/codex-mcp/releases/tag/v0.5.0)（发布于 `2026-12-27`，提交 `b8c5ae97be146649605d107f898bb7dc01de24ae`）升级到已审核的 `0.6.0` 检出时，请按以下步骤操作（`v0.4.0` 用户须先排空旧会话并经由标记的 `v0.5.0` 检出迁移）。

1. 先准备一份独立的已审核 `0.6.0` 检出或源码副本，并在其中运行离线预览（`0.5.0` 和 `0.4.0` 不包含该脚本），执行 `python scripts/migration_preview.py --config PATH`（预览 JSON 如 `{"version":"0.5.0","profile":"core","allowlist":["codex_send"]}`，支持 `0.4.0` `full`/`core` 或 `0.5.0` `full`/`core`/`v0.4-full`/`v0.4-core`，运行 `python scripts/migration_preview.py --check` 可校验 `scripts/migration-v0.6.0.json`）。该脚本仅读取独立的 JSON 允许列表，不修改在线状态、不应用任何修改、不授予任何权限，并会标记需要显式重新授权或可靠的按选择器限制的宽泛映射。暂停新任务受理并处理活跃审核或记录其待处理请求 ID，随后回到原始安装目录并使用其原有配置保存经核验的[私有备份](#备份与清理)，使用 Git 时先运行 `git status`，再在替换文件前停止旧版 broker。继续保持存储结构版本 11，不迁移用户同意状态，也不存在静默授权或降级。下方示例适用于原始安装目录的默认配置，使用自定义配置文件时请在 `backup` 和 `stop` 之前均加上相同的原有 `--config FILE`。

   ```bash
   cd codex-mcp
   python3 server.py backup --destination /private/path/state-v0.5.0.bak
   python3 server.py stop
   git status
   ```

   `--destination` 应指向项目目录外的私有文件夹，省略时备份会写入状态目录。Windows 上请使用 `py -3`。

2. 停止旧版 broker 后再更新文件夹，避免旧进程加载新版文件。`stop` 会结束正在运行的回合，但回合启动的命令仍可能继续运行。被 `stop` 打断的任务会一直占用项目，直到你对它调用 `codex_resume`（见[仍在运行的命令](troubleshooting.zh-CN.md#仍在运行的命令)）。

   - **工作区干净的普通分支克隆。** 运行 `git pull --ff-only`。
   - **分离的发布标签克隆（例如 `--branch v0.5.0`）。** 简单的 `git pull` 无法推进分离的标签。请先运行 `git fetch --tags`，在保护好任何未提交改动后将 `TAG_OR_REVIEWED_SHA` 替换为目标标签或已审核提交 SHA，再运行 `git checkout --detach TAG_OR_REVIEWED_SHA`。如有本地改动，请在独立目录中重新克隆，避免丢失工作。
   - **新建克隆以试用已审核的 `0.6.0` 提交。** 运行 `git clone https://github.com/houyhlouis/codex-mcp.git`，进入文件夹并在保护好任何未提交改动后将 `REVIEWED_COMMIT_SHA` 替换为已审核的提交 SHA，再运行 `git checkout --detach REVIEWED_COMMIT_SHA`。
   - **ZIP 安装。** 用所选[发布](https://github.com/houyhlouis/codex-mcp/releases)的压缩包替换原文件夹。

3. 确认更新后的版本（`0.6.0` 检出为 `codex-local-mcp 0.6.0`，停留在 `v0.5.0` 时为 `codex-local-mcp 0.5.0`）。

   ```bash
   python3 server.py --version
   ```

   ```powershell
   py -3 server.py --version
   ```

4. 重启 MCP 客户端，重新连接并刷新 `tools/list`，让缓存或带类型的工具、生成的客户端、提示词和允许列表加载最新 schema。继续操作前先用 `codex_get` 和 `codex_history` 检查在途或结果不确定的工作。如果跳过 `stop`，工具调用会报错 *"A broker started by a different version or configuration is still running"*，直到你停止旧版 broker 后才能继续。

标准的 `full`（`29` 个工具）和 `core`（`16` 个工具）客户端对需要操作标识的变更操作使用 `operation_id`（`codex_projects` 的选择和创建无需操作标识），对审批流程使用 `pending_request_id`。已退役的 `v0.4-full` 和 `v0.4-core` 公开启动选项仅存在于标记的 `v0.5.x` 检出中，`0.6.0` 会拒绝它们。不要把工具集配置写入共享 broker 设置。详见[迁移对照表](tools.zh-CN.md#迁移固定的-040-允许列表)。

升级前 `0.4` broker 保留的原始原生子代理游标必须重新开始发现，当前调用方使用单一的 `nextCursor` 到 `cursor` 序列，并保持 `limit`、父任务和归档筛选条件不变。回滚时须使用与原始备份匹配的旧版二进制文件和原配置恢复经校验的原始备份。切勿假设旧版读取器可以打开新版状态，恢复旧备份会丢失备份之后产生的变更。活动句柄可能过期，过期或未核验的表单须经全新的人工审核，变更操作绝不会自动重放。

将历史 `v0.4-full` `codex_sessions` 导入（`action: "import"`）迁移至 `codex_import` 时，即使仅涉及选择器变更，也必须就新增可用的访问权限和审核方选择执行显式作用域审阅。旧版 `v0.4` 客户端的带键重试须保持相同的逻辑操作、标识以及全部适用参数，仅移除已知会被忽略的旧兄弟分支默认值（例如 `codex_queue` `action: "add"` 上的 `limit` `50`），并按文档完成提示与分页字段重命名。切勿重试已变更或结果不确定的工作，务必先检查状态。

在 `0.5.0` 的 `full` 和 `core` 上，`codex_options` `kind: "models"` 仅接受 `cursor` 和 `limit`，而 `0.6.0` 还允许在该选择器上传入 `task_id` 以查看已保存任务所用的不同提供方。离线预览会针对整名授权和仅限 `models` 的选择器同时标记此作用域，要求审阅并重新授权。若要保留此前获批的仅限 broker 默认提供方的限制，请省略 `task_id` 并在客户端强制执行该限制，因为仅靠工具名或选择器已无法限制它。批准此前允许的默认项不会授予新的提供方访问权限，也不会自动应用或授予任何权限。

如果从 `0.3.0` 或更早版本升级，也请在启动新版 broker 前缩小范围过宽的[工具链路径](configuration.zh-CN.md#工具链路径)。

## 卸载

1. `python3 server.py stop`
2. 从客户端中删除该服务器（`claude mcp remove codex --scope user`，或从 JSON 配置中删除）。
3. 如果以包的形式安装过：`python3 -m pip uninstall codex-local-mcp`。
4. 删除 `codex-mcp` 文件夹。
5. 如需删除状态文件夹（其中有任务历史、提示词和输出）：macOS/Linux 为 `~/.local/state/codex-mcp`（或 `$XDG_STATE_HOME/codex-mcp`），Windows 为 `%LOCALAPPDATA%\CodexMCP`。

Codex 自己的对话历史（位于 `~/.codex`）由 Codex 管理，不会被删除。
