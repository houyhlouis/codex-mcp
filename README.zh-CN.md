# Codex MCP

[English](README.md) | 简体中文

[![houyhlouis/codex-mcp MCP 服务器](https://glama.ai/mcp/servers/houyhlouis/codex-mcp/badges/score.svg)](https://glama.ai/mcp/servers/houyhlouis/codex-mcp)
[![测试](https://github.com/houyhlouis/codex-mcp/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/houyhlouis/codex-mcp/actions/workflows/tests.yml)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](#环境要求)
[![MIT 许可证](https://img.shields.io/badge/License-MIT-green)](https://github.com/houyhlouis/codex-mcp/blob/main/LICENSE)

![支持 Windows](https://img.shields.io/badge/Windows-supported-0078D4)
![支持 macOS](https://img.shields.io/badge/macOS-supported-000000?logo=apple&logoColor=white)
![支持 Linux](https://img.shields.io/badge/Linux-supported-FCC624?logo=linux&logoColor=black)

**让 Claude Code（或其他兼容的 MCP 客户端）把编程工作交给本机的 OpenAI Codex CLI，并与它保持双向对话。**

Codex MCP 是一个轻量的本地 MCP 服务器。默认 `full` 提供 `29` 个工具，可选 `core` 提供 `16` 个核心工具（`codex_list` 的 `source: "native"` 仅在 `full` 中提供）。版本 `0.6.0` 保留 `v0.5.0` 的标准操作名称、选择器与默认值（含 `follow_up` 和 `refresh`），并退役仅适用于 `v0.5.x` 的公开 `v0.4-full`（`34` 个工具）与 `v0.4-core`（`17` 个工具）启动选项及旧版工具拼写。借助它，主代理可以把你电脑上的 Codex CLI 当作能持续对话的编程子代理来使用。

- 在**持久会话**中启动任务、发送后续指令、中途引导或中断，重启后还能恢复会话。
- Codex 与主代理可以**双向沟通**。Codex 通过 `ask_parent` 向主代理提问，主代理负责回答。
- **显式审批**不会把沉默或超时视为批准。需要人工审核时请显式选择 `ask`，需要 Codex 自动审核器时请选择 `approve_for_me`。默认的 `inherit` 会把审核方选择交给原生 Codex，符合条件时可能启用自动审核。自动审核器的安全性不作保证。
- **按允许列表受限的 Codex 沙箱**为每个对话使用命名 Codex 权限配置，仅将项目目录作为唯一工作区根目录（`read` 或 `write`），允许读取最少系统运行时路径、指定的 Codex 可执行文件和通过校验的 `toolchain_paths`。服务器状态目录和配置文件明确禁止访问，未经批准不能联网，除非设置 `allow_external_tools = true`，外部 Codex MCP 服务器和插件保持禁用。Codex 进程本身仍使用你的凭据和网络访问模型服务。详见[安全模型](docs/security.zh-CN.md#项目边界与沙箱)。
- 使用 **Codex 原生功能**，包括子代理、计划模式、代码审查、分叉、排队和历史记录等。
- 你可以安排**并行工作并设置限额**。可选的 Git 工作树让并行任务各自拥有独立的检出目录，并交回可审核的补丁。小型计划按依赖顺序启动各步骤。任务组预算可以限制回合数、时间、token 用量和保存的输出量。
- 服务器只使用 Python 标准库，**无额外依赖**。支持 Windows、macOS 和 Linux，只用本地管道和套接字，从不监听网络端口。

## 目录

- [环境要求](#环境要求)
- [安装](#安装)
- [第一个任务](#第一个任务)
- [审批](#审批)
- [更新与卸载](#更新与卸载)
- [故障排除](#故障排除)
- [工作原理](#工作原理)
- [文档](#文档)
- [开发](#开发)

## 环境要求

| 需要 | 版本 | 检查命令 |
|---|---|---|
| Python | 3.11 或更新 | `python3 --version`（Windows：`py -3 --version`） |
| OpenAI Codex CLI | 0.167.0 或更新 | `codex --version` |
| Codex 登录 | ChatGPT 账号或 API 密钥 | `codex login status` |
| MCP 客户端 | Claude Code、Claude Desktop，或[其他 stdio 客户端](docs/installation.zh-CN.md#其他-mcp-客户端) | |

只要配置有效，即使尚未安装 Codex，客户端也能在任一受支持的工具集配置（`full` 或 `core`）下发现服务并列出工具。需要 broker 的调用要求 Codex CLI 能正常运行。运行模型前请先登录。

Codex 自身的沙箱必须能在你的电脑上正常工作，桥接服务绝不会关闭它。在 Windows 上，请使用受支持的[原生 MXC/elevated 沙箱](docs/installation.zh-CN.md#windows-说明)。桥接服务会拒绝旧版 `unelevated` 模式。

## 安装

以下步骤以 Claude Code 为例。其他客户端请看[第 5 步](#第-5-步连接-mcp-客户端)和 [docs/installation.zh-CN.md](docs/installation.zh-CN.md)。

### 第 1 步：安装 Python

- **Windows**：从 [python.org](https://www.python.org/downloads/) 安装 Python 3.11 或更新版本，安装时勾选 **Add python.exe to PATH**。安装程序同时会装好下文使用的 `py` 启动器。
- **macOS**：`brew install python`，或使用 python.org 的安装包。
- **Linux**：使用发行版自带的软件包，例如 `sudo apt install python3`。

### 第 2 步：安装并登录 Codex

```bash
npm install -g @openai/codex
codex login
```

任何官方安装方式都可以，见 [OpenAI 的 Codex CLI 指南](https://developers.openai.com/codex/cli)。然后检查：

```bash
codex --version
codex login status
```

版本必须是 **0.167.0 或更新**。旧版本可运行 `codex update` 升级。

### 第 3 步：下载 Codex MCP

<!-- release-status:start -->
- 本检出目录包含版本 `0.6.0` 的带日期源码快照（定稿于 `2026-12-30`），GitHub 发布仍待完成。
- 最新 GitHub 发布版为 [`v0.5.0`](https://github.com/houyhlouis/codex-mcp/releases/tag/v0.5.0)，发布于 `2026-12-27`，提交为 `b8c5ae97be146649605d107f898bb7dc01de24ae`。
- `2026-12-30` 查询 PyPI 时，`codex-local-mcp` 项目 JSON 以及 `0.6.0` 和 `0.5.0` 两个版本接口均返回 HTTP `404`，未核验到任何软件包发布。
- `0.6.0` 的 CI 须在精确提交上通过，并包含经人工审阅的 CLI 金丝雀结果。
- 源码定稿时，`0.6.0` 的受控模型路由尚无定论，未运行付费研究。
- 源码定稿时，`0.6.0` 的本地 TDQS 未认证，静态检查本身不构成评分。
- 源码定稿时，`0.6.0` 的 Glama TDQS 仍未验证，评级 `A`（`≥3.8`）且无任何工具为 `C` 或更低的目标尚未达成。`@houyhlouis` 应在发布时、`24/48/72` 小时后以及此后每周检查，未达标时在 `2` 个工作日内启动整改审阅。后续证据请查阅独立的发布记录。
<!-- release-status:end -->

版本说明请见[更新日志](CHANGELOG.zh-CN.md)，请按下方步骤直接从 GitHub 获取源码。

请把文件夹放在固定位置（例如 `~/tools/codex-mcp` 或 `C:\Tools\codex-mcp`），因为 MCP 客户端会从这个路径启动服务器。仓库是公开的，不需要 GitHub 账号。

1. **继续使用已发布的 `v0.5.0`。** 在 [`v0.5.0` 发布页](https://github.com/houyhlouis/codex-mcp/releases/tag/v0.5.0)下载 **Source code (zip)** 并把解压出的文件夹重命名为 `codex-mcp`，或直接克隆发布标签。[`v0.5.0` 中文 README](https://github.com/houyhlouis/codex-mcp/blob/v0.5.0/README.zh-CN.md) 仅用于参考该版本的专用命令，发布状态请以所链接的发布页为准，因为该标签内的 README 可能包含过时的标签与示例。版本 `0.5.0` 使用带 `kind: "models"` 的 `codex_options`。

   ```bash
   git clone --branch v0.5.0 https://github.com/houyhlouis/codex-mcp.git
   cd codex-mcp
   ```

   使用 `--branch v0.5.0` 克隆的仓库处于分离标签状态，无法通过简单的 `git pull` 更新。升级前请先查看[更新与卸载](#更新与卸载)。

   使用 GitHub Desktop 时，仅克隆默认分支不会固定到已发布的 `v0.5.0`。请直接使用发布页 ZIP，或在选择 **File → Clone repository**、打开 **URL** 选项卡、输入 `https://github.com/houyhlouis/codex-mcp`、选择本地路径并点击 **Clone** 后，在该干净检出目录中打开终端，先固定标签再检查 `--version`。

   ```bash
   git fetch --tags
   git checkout --detach v0.5.0
   ```

2. **从已审核提交测试 `0.6.0`。** 克隆仓库，在保护好任何未提交改动后将 `REVIEWED_COMMIT_SHA` 替换为已审核的提交 SHA，然后在第 4 步核验版本号。

   ```bash
   git clone https://github.com/houyhlouis/codex-mcp.git
   cd codex-mcp
   git checkout --detach REVIEWED_COMMIT_SHA
   ```

下载后不需要再安装任何东西，服务器直接从这个文件夹运行。如果你更想要一个 `codex-local-mcp` 命令，见[以 Python 包安装](docs/installation.zh-CN.md#以-python-包安装可选)。

### 第 4 步：确认可以运行

在 `codex-mcp` 文件夹中执行。`--version` 对已发布的 `v0.5.0` 输出 `codex-local-mcp 0.5.0`，对已检出的 `0.6.0` 提交输出 `codex-local-mcp 0.6.0`。

macOS / Linux：

```bash
python3 server.py --version
python3 server.py status
```

Windows（PowerShell）：

```powershell
py -3 server.py --version
py -3 server.py status
```

`status` 会启动后台 broker 和 Codex，并输出 JSON，其中应包含 `"signed_in": true`。它不会调用模型，也不消耗额度。broker 会在后台继续运行，需要时也会自动重新启动。

### 第 5 步：连接 MCP 客户端

**Claude Code**：在 `codex-mcp` 文件夹中执行。

macOS / Linux：

```bash
claude mcp add --transport stdio --scope user codex -- python3 "$PWD/server.py" serve
```

Windows（PowerShell）：

```powershell
claude mcp add --transport stdio --scope user codex -- py -3 "$PWD\server.py" serve
```

`--scope user` 表示在你所有项目中都可用，去掉它则只添加到当前项目。用 `claude mcp list` 或在 Claude Code 中输入 `/mcp` 检查连接，`codex` 应显示为已连接。

**Claude Desktop 和其他客户端。** 把以下内容加入客户端的 MCP 配置文件，然后重启客户端。在 Claude Desktop 中，打开 **Settings → Developer → Edit Config**。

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

Windows 上请用 `"command": "py"` 和 `"args": ["-3", "C:\\Tools\\codex-mcp\\server.py", "serve"]`。现成的配置文件见 [examples/mcp.json](examples/mcp.json) 和 [examples/mcp.windows.json](examples/mcp.windows.json)。

服务器默认使用 `full` 工具集（`29` 个工具）。可选的 `core` 工具集提供 `16` 个核心工具。公开的 `v0.4-full`（`34` 个工具）和 `v0.4-core`（`17` 个工具）启动选项仅存在于 `v0.5.x`，并已在 `0.6.0` 退役。详见[工具集配置](docs/installation.zh-CN.md#工具集配置)和[迁移对照表](docs/tools.zh-CN.md#迁移固定的-040-允许列表)。

### 第 6 步（可选）：告诉主代理工作流程

把 [examples/CLAUDE.zh-CN.md](examples/CLAUDE.zh-CN.md) 的内容复制到项目的 `CLAUDE.md`（或你的代理使用的说明文件）中。它说明了如何轮询进度、回答问题和处理审批。

不需要任何配置文件。如需自定义 Codex 路径、并发上限等可选设置，见 [docs/configuration.zh-CN.md](docs/configuration.zh-CN.md)。

## 第一个任务

直接用自然语言告诉主代理：

```text
让 Codex 在当前项目中找出测试失败的原因并修复。
随时告诉我进度，并回答它提出的问题。
```

```text
新建项目文件夹 ~/projects/todo-cli，让 Codex 做一个带测试的命令行待办事项应用。
这个任务使用 "Approve for me"。
```

```text
继续刚才的 Codex 对话：增加 --json 参数，然后重新运行测试。
```

### 基本任务流程与标识

1. **选择项目。** 调用无需操作键的 `codex_projects`，使用返回的 `projects[].id`（或 `select` 和 `create` 返回的 `id` 与 `project_id`）。
2. **预先检查选项（可选）。** 调用 `codex_options` 查询可见模型（`kind: "models"`）和项目已启用技能（`kind: "skills"`，传入 `workdir`、`project_id` 或 `task_id`）。预检不会启动工作。
3. **启动任务。** 携带新的 `operation_id` 调用 `codex_start`。执行敏感检查时请传入 `access: "read"` 和 `approval_mode: "ask"`。普通调用成功后，返回的任务记录包含 `id`。在 MCP `2025-06-18` 及更新版本中，请读取成功 JSON-RPC 响应中的 `result.structuredContent.id`。在仅返回文本的旧版本中，请将 `result.content[0].text` 解析为 JSON 后读取其 `id`。`server.py call` 会直接打印包含顶层 `id` 的纯 JSON 对象。后续调用请将该值作为 `task_id` 传入，切勿使用裸 `result.id` 或 JSON-RPC 的 `id`。
4. **区分各类 ID。** 已登记任务使用 `codex_list`（`source: "bridge"`）返回的 `tasks[].id`，并区分原生 `sessions[].thread_id`、当前 `turn_id` 与 `expected_turn_id`。启用 MCP `2026-07-28` Tasks 扩展时，`taskId` 是供 `tasks/get` 使用的不透明句柄，不是 `task_id`。在默认的 `--task-mode auto` 下，符合条件的调用可能返回 Tasks 句柄并使部分客户端等待终态输出，因此当等待中的代理需要立即拿到 `id` 并亲自回答 `ask_parent` 时，请使用 `python3 server.py serve --task-mode acknowledgment` 启动（仅影响新受理的调用，已有 Tasks 句柄仍可继续使用）。`--task-mode` 参数仅适用于 `0.6.0`，在 `v0.5.0` 上不可用。
5. **跟踪进度与读取证据。** 轮询 `codex_events` 直到回合结束。用 `codex_get` 查看状态、`workspace_claims`、权限记录和 `reconciliation`。用 `codex_evidence` 读取回合结果（`view: "result"`）、产物字节（`view: "artifact"`）和最新报告的原生差异（`view: "diff"`）。页面返回可选的 `next_reads` 时，须知该条目既不授予调用授权，也不代表所有续查均为被动只读（`codex_subagents` `refresh: true` 可能接管或恢复子代理，`codex_evidence` `view: "result"` 可能触发预算记账）。请先核对原始范围、效果与授权，再原样执行返回的参数而不改写令牌、偏移或固定标识，遇到 `continuation_warning` 时绝不猜测或盲目写入。
6. **处理待处理请求。** 将收件箱返回的 `pending_request_id` 传给 `codex_requests`（`view: "details"`）、`codex_prompt_human` 和 `codex_respond`。标准 `full` 和 `core` 拒绝在工具输入中传入 `request_id`（旧名 `request_id` 输入仅属于 `v0.5.x` 及更早版本）。已核验的待处理摘要可能附带 `response_tool` 及按类型匹配的 `response_template`，其中的无效空占位符绝不授予接受权或权限。

仅在安全且参数未变时复用同一 `operation_id` 重试。投递结果不确定时，先检查 `codex_get` 和 `codex_history`，绝不能自动发起新工作。客户端需要同时处理 `isError: true` 工具结果和 JSON-RPC 错误。切勿传入其他分支的字段，即使其值等于默认值。详见 [`request_id` 的两种含义](docs/tools.zh-CN.md#request_id-的两种含义)和[使用指南](docs/usage.zh-CN.md)。

### 同时观察多个任务

- 跟踪单个任务时，调用 `codex_events` 并传入 `task_id` 和 `include_descendants: false`。
- 全局轮询 `codex_events` 并指定 `view: "outcome"` 时，将 `tasks_next_cursor` 作为 `tasks_cursor` 传入直到变为 `null`。保持 `tasks_cursor`、各任务 `cursors` 和收件箱 `requests_cursor` 相互独立，并完全省略 `after`、`event_seq` 和 `event_offset`（即使为零）。
- 进行大规模重复巡检时，先用 `codex_list` 的 `view: "compact"` 和不超过 `50` 的 `limit` 分页枚举（将 `next_cursor` 作为 `cursor` 传入），跳过空页，再对每个窗口调用 `codex_events` 的 `view: "outcome"` 并显式传入 `task_ids`。每个窗口只发送适用于这些 ID 的已存 `cursors`，再按任务 ID 合并返回值。详见[同时观察多个任务](docs/tools.zh-CN.md#同时观察多个任务)。

### 计划（仅限标准 `full`）

在标准 `full` 上，`codex_plans` 支持无需操作键的 `action: "validate"` 预览，并支持直接在 `action: "start"` 节点上配置可选 `settings`（例如 `access: "read"` 和 `approval_mode: "ask"`）。`submit` 可能立即启动付费工作，因此仅应在获得明确授权后提交。计划提示词上限（`16,384` 字节）和紧凑 JSON 规范上限（`65,536` 字节）按包含 JSON 转义的 UTF-8 字节计量，例如 `6,000` 个汉字可能占 `18,000` 字节并超过提示词上限。计划 `handoff` 仅限同项目有界引用，Codex 通过 `ask_parent` 请求获准摘录。

从 `core` 切换到 `full` 须经明确授权、重启并使用 `--tool-profile full` 重连。详见[计划](docs/tools.zh-CN.md#计划)。

## 审批

当 Codex 需要执行沙箱之外的操作（例如运行需要联网的命令）时，会先请求批准。每个任务可以用 `approval_mode` 选择由谁决定：

| 模式 | 由谁决定 |
|---|---|
| `inherit`（默认） | 由原生 Codex 根据你的配置选择审核方，符合条件时可能使用自动审核。在 Codex `0.180.0` 上，它可能在符合条件的写入会话中使用自动决定（[上游发布说明](https://github.com/openai/codex/releases/tag/rust-v0.180.0)）。不要将 `inherit` 视为确定由人工审核。 |
| `ask` | 你本人。请求会以提示框形式出现在 MCP 客户端中，或在终端中审核。 |
| `approve_for_me` | Codex 内置的自动审核器。它可以在沙箱保持开启的前提下批准或拒绝，但不保证自动审核器一定安全。 |

执行敏感检查时，请显式将 `approval_mode` 设为 `"ask"`，并将 `access` 设为 `"read"`。桥接服务不会通告实验性的 `requiredHumanApproval`。对于[托管的 `humanCommand` 检查点](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/app-server/README.md#managed-human-command-checkpoints)，请使用支持该功能的原生客户端。详见[审批](docs/security.zh-CN.md#审批)。

- **被动查看。** 调用 `codex_requests` 并传入 `view: "details"` 和 `pending_request_id`。`offset` 默认为 `0`，即使省略且客户端支持表单也绝不会弹出提示框。
- **请求人工决定。** 在受信任客户端中显式调用 `codex_prompt_human` 并传入 `pending_request_id`（不接受调用方传入回答或授权）。
- **直接答复。** 调用 `codex_respond` 并传入 `pending_request_id`，用于父代理指导、拒绝、类型化回答和经授权答复，仍受现有实时检查约束。
- **代码审查。** 调用 `codex_review`（仅限 `full`）发起独立的代码审查回合。
- **迁移说明。** `v0.4-full` 和 `v0.4-core` 公开启动选项及旧版 `codex_review_request` 拼写仅适用于 `v0.5.x`，并已在 `0.6.0` 退役。详见[迁移对照表](docs/tools.zh-CN.md#迁移固定的-040-允许列表)。

主代理随时可以*拒绝*请求，但只有你在[配置](docs/configuration.zh-CN.md)中明确开启 `approval_relay` 后，它才能替你*批准*。如果客户端无法显示提示框，可以用以下命令在终端中审核。

```bash
python3 server.py review REQUEST_ID
```

## 更新与卸载

请在没有任务运行时**更新**。先用 `python3 server.py --version` 确认旧版本，并保留一份[私有备份](docs/installation.zh-CN.md#备份与清理)。如果客户端使用配置文件，请用 `python3 server.py --config FILE stop` 指定同一份配置文件来停止旧版 broker。在 Windows 上，用 `py -3 server.py stop` 停止 broker。

先运行 `git status` 确保本地改动安全，再根据下载方式选择更新步骤。

```bash
cd codex-mcp
python3 server.py stop
git status
```

- **工作区干净的普通分支克隆。** 运行 `git pull --ff-only`。
- **分离的发布标签克隆（例如 `--branch v0.5.0`）。** 简单的 `git pull` 无法推进分离的标签。请先运行 `git fetch --tags`，在保护好任何未提交改动后将 `TAG_OR_REVIEWED_SHA` 替换为目标标签或已审核提交 SHA，再运行 `git checkout --detach TAG_OR_REVIEWED_SHA`。如有本地改动，请在独立目录中重新克隆，避免丢失工作。
- **ZIP 安装。** 先停止 broker，再从[发布页](https://github.com/houyhlouis/codex-mcp/releases)下载所选版本的 **Source code (zip)** 并替换原文件夹。

从 `v0.5.0` 升级到 `0.6.0` 时，请按以下步骤操作（`v0.4.0` 用户须先排空旧会话并经由标记的 `v0.5.0` 检出迁移）。

1. 先准备一份独立的已审核 `0.6.0` 检出或源码副本，并在其中运行预览（`0.5.0` 和 `0.4.0` 不包含该脚本），执行 `python scripts/migration_preview.py --config PATH`（预览 JSON 如 `{"version":"0.5.0","profile":"core","allowlist":["codex_send"]}`，支持 `0.4.0` `full`/`core` 或 `0.5.0` `full`/`core`/`v0.4-full`/`v0.4-core`，运行 `python scripts/migration_preview.py --check` 可校验 `scripts/migration-v0.6.0.json`）。该脚本仅读取独立的 JSON 允许列表，不修改在线状态、不应用任何修改、不授予任何权限，并会标记需要显式重新授权或可靠的按选择器限制的宽泛映射。暂停新任务受理，并处理活跃审核或记录其待处理请求 ID。
2. 回到原始安装目录并使用其原有配置（如有配置文件，带上 `--config FILE`），先保存经核验的[私有备份](docs/installation.zh-CN.md#备份与清理)，再在替换文件前停止旧版 broker。继续沿用存储结构版本 11 和可丢弃的证据索引，不迁移用户同意状态，也不存在静默授权或降级。
3. 用已审核的 `0.6.0` 检出或压缩包替换文件夹，然后仅使用标准 `--tool-profile full`（`29` 个工具）或 `--tool-profile core`（`16` 个工具）**重启 MCP 客户端**，重新连接并刷新缓存的 `tools/list`。`0.6.0` 会拒绝已退役的 `v0.4-full` 和 `v0.4-core` 启动选项。
4. 在发起任何新的 `operation_id` 前，先检查待处理工作、工作区占用与回执，并用 `codex_get` 和 `codex_history` 核对结果不确定的投递。变更操作绝不会自动重放，过期或未核验的表单须经全新的人工审核。不要把工具集配置写入共享 broker 的配置文件。详见[迁移对照表](docs/tools.zh-CN.md#迁移固定的-040-允许列表)。

回滚时须使用与原始备份匹配的旧版二进制文件和原配置恢复经校验的原始备份。切勿假设旧版读取器可以打开新版状态，恢复备份也会丢失备份之后产生的变更。

如果从 `0.3.0` 或更早版本升级，也请在启动新版 broker 前缩小范围过宽的[工具链路径](docs/configuration.zh-CN.md#工具链路径)。

broker 的身份标识包含版本号。先停止旧版 broker，可以防止它加载新版本的文件，也能避免重新连接时出现版本不匹配。被这次停止打断的任务会一直占用项目，直到你对它调用 `codex_resume`。

**卸载**：

1. `python3 server.py stop`
2. `claude mcp remove codex --scope user`（或从客户端配置中删除该条目）
3. 删除 `codex-mcp` 文件夹。
4. 如需删除保存的任务记录：macOS/Linux 为 `~/.local/state/codex-mcp`，Windows 为 `%LOCALAPPDATA%\CodexMCP`。

## 故障排除

| 问题 | 解决方法 |
|---|---|
| 不确定问题出在哪里 | 运行 `python3 server.py doctor`。它可以在临时主目录中检查 CLI 版本，也可以查询正在运行的 broker。默认情况下不会启动 broker，也不会调用模型。见[故障排除](docs/troubleshooting.zh-CN.md#先运行-doctor)。 |
| `Codex executable not found` | 如果 `doctor` 同时报告 `config_ok` 和 `binary_missing`，请检查客户端的 `PATH`，或在[配置文件](docs/configuration.zh-CN.md)中把 `codex_binary` 设为完整路径。TOML 格式错误时会报告 `config_invalid`。 |
| `/mcp` 中没有 `codex` | 检查客户端配置中的路径，并手动运行相同的命令，例如 `python3 /path/to/server.py status`。 |
| 提示有其他版本、配置或 Codex 主目录（`CODEX_HOME`）的 broker 正在运行 | 运行 `python3 server.py stop`（如使用了 `--config`，请加上相同参数），然后重试。每个 Codex 主目录请使用各自的状态文件夹（`state_dir`）。 |
| 任务一直处于 `waiting` | 它在等待回答或审批。让主代理列出待处理请求，或运行 `server.py review REQUEST_ID`。 |
| 无法读取或恢复对话 | 如果 Codex 拒绝请求，服务器会保留已有的工作区占用记录，返回已脱敏的 `native_rejected` 错误，并在可用时附上数字错误码 `native_code`。传输失败或确认消息丢失时，可能返回其他错误码，也可能无法确定请求是否送达。请先检查 `codex_get` 和 `codex_history`，确认仍需恢复后，再用新的 `operation_id` 重试 `codex_resume`。切勿因为检查失败就删除对话。`codex_delete` 会永久删除对话，必须明确要求删除并提供 `confirm_thread_id`。见[常见问题](docs/troubleshooting.zh-CN.md#常见问题)。 |
| 其他问题 | 见 [docs/troubleshooting.zh-CN.md](docs/troubleshooting.zh-CN.md)。私有日志是状态文件夹中的 `broker.log`。 |

## 工作原理

```mermaid
flowchart LR
    A[主代理<br/>如 Claude Code] <-->|通过 stdio 传输 MCP 消息| B[server.py serve]
    B <-->|私有本地套接字 / 命名管道| C[后台 broker]
    C <-->|app-server 协议| D[Codex CLI]
    D --> E[你的项目]
```

客户端启动的 MCP 服务器只是一个轻量适配层。后台 *broker* 持有与 Codex 的连接，把任务和事件保存在私有 SQLite 数据库中，客户端断开后也会继续运行。重新连接的客户端可在保留期限内读取已留存的事件（已清理范围会返回 `cursor_expired`，背压下跳过的流式增量会记录为 `bridge/event_gap`）。结果不确定的变更操作绝不会自动重放，须先检查 `codex_get` 和 `codex_history`。详见[架构](docs/architecture.zh-CN.md)和[安全模型](docs/security.zh-CN.md)。

沙箱允许列表只限制 Codex 运行的命令。Codex 进程本身仍然使用你的登录信息和网络访问模型。命令具体能读取、修改和访问什么，见[安全模型](docs/security.zh-CN.md#项目边界与沙箱)。

## 文档

你也可以从 [GitHub Wiki 中文首页](https://github.com/houyhlouis/codex-mcp/wiki/Home-zh-CN) 浏览这些指南的英文版或简体中文版。

| 文档 | 内容 |
|---|---|
| [安装细节](docs/installation.zh-CN.md) | 其他 MCP 客户端、以 Python 包安装、Windows 说明、手动运行 broker |
| [使用指南](docs/usage.zh-CN.md) | 任务流程、审批、子代理、计划模式、分叉、排队、恢复 |
| [工具参考](docs/tools.zh-CN.md) | 工具参数、任务状态和响应格式 |
| [配置](docs/configuration.zh-CN.md) | 可选的配置文件 |
| [故障排除](docs/troubleshooting.zh-CN.md) | 常见错误及解决方法 |
| [安全模型](docs/security.zh-CN.md) | 信任模型、沙箱、审批和存储的数据 |
| [架构](docs/architecture.zh-CN.md) | 组件、消息流和投递保证 |
| [限制](docs/limitations.zh-CN.md) | 有意不支持的功能及替代方案 |
| [开发](docs/development.zh-CN.md) | 测试、CI、真实环境测试和发布打包 |
| [更新日志](CHANGELOG.zh-CN.md) | 版本说明 |

## 开发

```bash
python3 scripts/run_tests.py
```

离线测试使用模拟的 Codex 进程，不消耗模型额度。`python3 -m unittest discover -v` 仍可作为可选的手动单元测试命令。每次推送后，[CI](https://github.com/houyhlouis/codex-mcp/actions/workflows/tests.yml) 都会在 Windows、macOS 和 Linux 上用 Python 3.11 和 3.14 运行 `python3 scripts/run_tests.py`，并对照固定的 Codex 版本（`0.167.0` 和 `0.180.0`）检查原生协议。详见 [docs/development.zh-CN.md](docs/development.zh-CN.md) 和 [CONTRIBUTING.zh-CN.md](CONTRIBUTING.zh-CN.md)。

[Glama schema](https://glama.ai/mcp/servers/houyhlouis/codex-mcp/schema) 上针对 `v0.5.0`（`29` 个工具的 `full` 目录）的历史记录于 `2026-12-28` 评为 `B 3.0`（此前 `v0.4.0` 为 `B 3.2`），未独立证实所检查的 Git SHA。页面顶部的注册表徽章不代表当前检出提交的 CI 状态。

## 许可证

[MIT](https://github.com/houyhlouis/codex-mcp/blob/main/LICENSE)
