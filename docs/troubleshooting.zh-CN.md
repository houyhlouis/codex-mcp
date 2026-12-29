# 故障排除

[English](troubleshooting.md) | 简体中文 · [返回 README](../README.zh-CN.md)

请在 `codex-mcp` 文件夹中运行以下命令。Windows 上用 `py -3` 代替 `python3`。如果使用了配置文件，请在命令前加上 `--config /path/config.toml`。

## 先做这些检查

```bash
python3 --version              # 3.11 或更新
codex --version                # 0.167.0 或更新
codex login status             # 已登录
python3 server.py --version
python3 server.py status       # 启动 broker；应显示 "signed_in": true
```

`codex doctor` 可以检查 Codex 本身的安装情况。broker 的私有日志是状态文件夹中的 `broker.log`：macOS/Linux 为 `~/.local/state/codex-mcp/`，Windows 为 `%LOCALAPPDATA%\CodexMCP\`。

## 先运行 doctor

```bash
python3 server.py doctor
```

`doctor` 先用一行概括检查结果，再列出问题和警告及相应的解决建议、通过的检查，以及检测到的路径和设置。它不会调用模型。默认情况下，它可以在私有的临时主目录中运行 `codex --version`，也可以向已在运行的 broker 查询健康状况和登录状态。只有在你明确要求时，它才会启动 broker。

它会报告：

- 服务器、Python 和 Codex 的版本，以及你的 Codex 版本是否经过测试；
- 实际使用的是哪个 Codex 程序，以及它是怎样找到的；
- 配置文件、状态文件夹和实际生效的 Codex 主目录（`CODEX_HOME`），以及状态文件夹是否私有；
- 当前环境中本地套接字（Windows 上是命名管道）能否使用；
- 是否有 broker 在运行，以及它是否由不同的版本、不同的设置或不同的 Codex 主目录启动；
- 状态数据库：版本、大小、一次快速的完整性检查（限时 2 秒，每满 64 MiB 加 1 秒，最多 60 秒）、各数据表是否与其版本相符，以及旁边找到的备份文件。

| 选项 | 额外作用 |
|---|---|
| `--json` | 输出机器可读的结果 |
| `--start-broker` | 允许 `doctor` 连接或启动 broker 和 Codex 以检查状态。启动时可能会创建状态文件夹 |
| `--schema` | 需要能正常运行的 Codex CLI。检查 Codex 生成的方法列表。从源码目录运行且已安装 `jsonschema` 时，还会验证协议消息，否则请留意 `schema_wire_unchecked` 提示。[stdio 冒烟测试](development.zh-CN.md#可选的兼容性检查)需另行运行 |

在 JSON 报告中，`facts.probes.start_broker` 和 `facts.probes.schema` 记录你指定的选项，`facts.probes.attempted` 则列出实际尝试过的检查（`version`、`start_broker`、`schema`）。各项检查的结果见报告中的诊断信息。例如，找不到可执行文件时，即使两个选项都已指定，列表也会是空的。

一切正常时退出码为 0，有警告时为 1，有错误时为 2。如果你使用配置文件，请像 MCP 客户端配置里那样传入：`python3 server.py --config /path/config.toml doctor`。

请在与 MCP 客户端相同的环境中运行 `doctor`。在终端里通过的检查，在受限的容器里可能失败，反过来也一样。

能获取相应配置和 broker 信息时，`--json` 输出中的以下字段会显示实际生效的 Codex 主目录。

```text
facts.environment_identity.codex_home    # 客户端的 Codex 主目录
facts.fingerprint_inputs.codex_home      # 纳入客户端身份标识的主目录
facts.broker.codex_home                  # 正在运行的 broker 的 Codex 主目录
```

当只有主目录不同时，`doctor` 会报告错误 `broker_identity_mismatch` 并说明 `The differences are CODEX_HOME.`，同时保留警告 `broker_environment_mismatch`。如果正在运行的 broker 早于 0.2.4，它会指出缺少 `support for checking CODEX_HOME`。

对于已检查的存储结构 `11` 数据库，`doctor --json` 会包含 `facts.database.retention_blockers.<category>.{count,oldest_age_seconds}`，类别为空或不可用时 `oldest_age_seconds` 为 `null`（包括不存储时间戳的 `workspace_claims`，以及不安全检查时的 `untracked_legacy_images`，后者此时 `count` 也为 `null`）。普通 `doctor` 输出仅显示非空分组。常见类别包括 `nonterminal_task_families`、`pending_requests`、`unresolved_operations`、`workspace_claims`、`active_executions`、`active_reviews`、`retained_executions`、`dependency_plans`、`delegation_contracts`、`retained_results` 以及图片引用（`native_image_history`、`pending_image_cleanup` 和 `untracked_legacy_images`）。各类别可能重叠，仅反映保留保护的来源而非预计可释放字节数。非破坏性备份核验与恢复检查见[私有备份、清理预览与恢复演练](installation.zh-CN.md#私有备份清理预览与恢复演练)。

如果数据库完整性检查仍未在限时内完成，`doctor` 会报告警告 `database_check_timeout`（`Doctor did not finish checking the SIZE database at PATH within N s.`，其中 `SIZE` 格式如 `413.0 MiB`）。报告还会给出建议 `A healthy large database can take longer to check. Use backup for a consistent copy. To shrink the file, stop the background server, review a prune plan, and apply it with --compact.` 即使数据库正常，数据量大时检查也可能耗时较长。可用备份命令获取一致的副本。若要缩小数据库文件，请先停止后台服务，审核清理计划，再启用压缩选项执行计划。加上 `--json` 时，`facts.database.check_seconds_allowed` 记录允许的秒数上限，`facts.database.check_seconds_used` 记录实际耗时（秒，精确到毫秒）。

如果 `doctor` 因其他原因无法检查数据库，会报告 `database_unchecked`，并按具体原因给出建议：

| 消息 | 级别 | 处理方法 |
|---|---|---|
| `The database at PATH is busy.` / `The database at PATH is locked.` | 警告 | 后台服务可能正在写入数据库。等它空闲后再运行 `doctor`，或先运行 `server.py stop` 停止它。 |
| `The database at PATH could not be opened.` | 警告 | 确认数据库仍然存在，并以拥有状态文件夹的账户运行 `doctor`。 |
| `The database at PATH could not be read with this account's access.` / `The database at PATH could not be checked through a read-only connection.` | 警告 | 以拥有状态文件夹的账户运行 `doctor`。检查该账户能否读取数据库，且文件权限为私有。 |
| `Access to the database at PATH could not be verified.` | 错误 | 同上，检查账户权限和文件私有性（打开数据库时遇到操作系统权限错误也会报告此项）。 |
| `The database at PATH has a write log but no shared-memory file. This check did not create one.` | 信息 | 请保留写入日志。等后台服务下次打开数据库后再运行 `doctor`。 |

## 常见问题

| 现象 | 原因与解决方法 |
|---|---|
| `Codex executable not found` | 同时出现 `config_ok` 和 `binary_missing` 表示配置有效，但客户端的 `PATH` 中找不到 Codex，或配置指定的可执行文件已移至别处。查找时会跳过空条目和 `.` 这样的相对路径。请安装 Codex，或在[配置文件](configuration.zh-CN.md)中更正 `codex_binary` 指定的绝对路径。 |
| `config_invalid` | 请检查配置文件及其权限。TOML 格式错误会导致服务发现中止。诊断程序不会猜测或运行其他可执行文件。 |
| `codex_binary=... is a relative path` | 在 `codex_binary` 中写 Codex 程序的绝对路径。见[如何查找 Codex](configuration.zh-CN.md#如何查找-codex)。 |
| `Codex 0.167.0 or newer is required` | 运行 `codex update`，然后运行 `python3 server.py stop`。 |
| `Codex version check failed` / `Codex version check timed out` | `--version` 以非零状态退出会阻止启动（`transport_unavailable`，`uncertain: false`）。`--version` 超过 10 秒后会终止进程，最多等待 5 秒完成退出清理，并保留 `native_timeout`。绝不能仅凭失败或超时检查的 stdout 推断当前 CLI 版本可信。重启前请确认所配置的可执行文件能正常完成 `--version`。 |
| `optional_native_capability_unavailable: ...` | 已安装的 Codex 缺少这个工具需要的某个可选功能。对于 `codex_history`，不支持的可选延迟参数在可用时会回退至内联条目，不可用的延迟图片读取需在 Codex 中检查原图。请改用其他控制方式，或者安装经过测试的 Codex 版本，然后运行 `python3 server.py stop`。 |
| `Tool … is not available in the core tool profile. …` | MCP 服务器以 `--tool-profile core` 启动，公开 `16` 个工具并隐藏 `13` 个仅限 `full` 的工具（`codex_list` 的 `source: "native"` 也仅限 `full`，会返回 `Native discovery needs the full tool profile.`）。在请求到达 broker 或 Codex 之前，服务器就会拒绝这类调用（`tool_not_in_profile`，JSON-RPC `-32602`，`retryable: false`，`uncertain: false`）。请将客户端配置改为 `--tool-profile full`（或去掉 `--tool-profile`），重启 MCP 服务器，重新连接客户端并刷新其缓存的工具列表。见[工具集配置](tools.zh-CN.md#工具集配置)。 |
| `Codex event ingress budget exceeded` | Codex 产生事件的速度超过了保存速度，为了不超出内存限制，与 Codex 的连接被重置。请调用 `codex_resume`，然后查看 `codex_history`（受 `16 KiB` 列表预览、脱敏、省略及构建能力限制，不保证包含全部流式输出）。 |
| `Task has a native protocol error` | Codex 发来了当前版本无法理解的消息。请调用 `codex_resume` 并检查 `codex_history`。如果再次出现，请查看 `server.py status` 输出中的 `compatibility`（`untested` 涵盖未列出的中间版本、更新版本和符合条件的预发布版本）。 |
| `native_protocol_incompatible: thread/read in <Codex version>: <reason>. Inspect codex_status and codex_history before resuming` | Codex 对 `thread/read`（在 `codex_resume` 或重连后、启动时的自动检查中发送）返回了不符合预期结构的回复（同一 `operation_id` 下 `retryable: false`，`uncertain: true`）。原因会指出缺失或无效的字段（`result must contain a thread object`、`thread.status must be an object`、`thread.status.type must be a string`、`thread.id must be a nonempty string` 或 `thread.cwd must be a nonempty path string without a NUL character`）。服务器不会释放任何工作区占用，不会将任何回合标记为已结束，也不会重放任何提示或命令，任务状态不变。任务所在文件夹会继续保持占用（失败的 `codex_resume` 会添加原因为 `operation_outcome` 的 `uncertain` 占用，且带 `view: "reconciliation"` 的 `codex_get` 会在 `reconciliation.unknown` 中列出 `resume_failed:native_protocol_incompatible` 并报告 `reconciliation.rebuilt: false`；自动检查会记录 `"scope": "task"` 的 `bridge/protocol_error` 事件并在稍后重试），直到后续格式正确的回复验证了该会话（通过再次调用 `codex_resume`，或对空闲任务由后续自动检查验证；运行中的回合仍保留自身占用）。请检查 `codex_status`（Codex 版本和 `compatibility`）和 `codex_history`，然后换一个新的 `operation_id` 重试 `codex_resume`。如果持续出现，说明已安装的 Codex 可能发送了当前版本无法理解的回复：请安装经过测试的 Codex 版本（`0.167.0` 或 `0.180.0`），或运行 `python3 scripts/check_protocol.py`（见[可选的兼容性检查](development.zh-CN.md#可选的兼容性检查)）。 |
| `Native thread scope is unverified; resume before ...` | 自上次重启或重新连接以来，这个会话还没有与 Codex 核对过。请先对该任务调用 `codex_resume`，再重复这个操作。在此期间，待处理的审批会保持待处理状态，你仍然可以拒绝它。 |
| `Resume the original active turn before retrying cancellation` | 显式重试 `tasks/cancel` 时，实时信任已失效，或在原生写入锁处不再匹配原有的 `inProgress` 任务、线程和回合（`scope_unverified`）。broker 仅在内部记录私有标记（`operation_rejected` 和 `operation_refused`，不会出现在公开任务错误中）。在确认尚未发出的写入前失败（`uncertain: false`，含账号切换导致的 `scope_unverified`）之后，请先用 `codex_resume` 检查并重新核验原任务、原线程和实时回合，仅在仍需中断时才显式对原句柄重复调用 `tasks/cancel`。对于已进入终态的任务，`tasks/cancel` 仅返回确认而不发送另一次中断。请通过 `tasks/get` 获取最终状态。已被接受、结果不确定或已被原生明确拒绝的工作绝不会发送第二次中断（即使 `uncertain` 为 `false`）。请轮询 `tasks/get` 确认实际结束。常规 `codex_interrupt` 会保留被拒绝的 `operation_id`，直至你传入新标识。见 [MCP 2026-07-28 与 Tasks](tools.zh-CN.md#mcp-2026-07-28-与-tasks)。 |
| `Codex connection changed ...; resume before retrying` | 操作发送途中 Codex 重启了。请调用 `codex_resume`，查看 `codex_get`，再决定是否重复该操作。 |
| `Codex native message timed out before it was sent` | 等待向 Codex 发送消息达到 30 秒上限，没有任何内容发出（`retryable: true`，`uncertain: false`）。请先刷新任务或请求状态再重试。遇到此超时的待处理审批回答仍为 `pending`，重新回答即可。 |
| `Codex native write timed out. The outcome is uncertain.` | 向 Codex 写入消息时达到 30 秒上限，结果未知（`uncertain: true`）。服务器已关闭与 Codex 的连接，并按断开连接后的流程恢复：正在运行的任务需要调用 `codex_resume`，发送途中的审批回答也已过期（带 `view: "permissions"` 的 `codex_get` 会显示 `decision_receipts[].delivery: "uncertain"`）。重复任何操作之前，请先调用 `codex_resume` 并检查 `codex_get` 和 `codex_history`。 |
| `Broker request timed out before it was sent` | 仅 macOS 和 Linux。连接 broker 或向其发送请求在内容到达 broker 之前达到了时间上限（工具调用 90 秒，内部 `ping` 2 秒；`transport_unavailable`，`retryable: true`，`uncertain: false`）。重新连接并重试同一请求即可。见[与 broker 通信超时](tools.zh-CN.md#与-broker-通信超时)。 |
| `Timed out waiting for the broker reply. Inspect task state before retrying.` | 仅 macOS 和 Linux。等待 broker 回复达到了 90 秒上限（`native_timeout`，`uncertain: true`）。会改变状态的工具返回 `retryable: false`，只读工具的该字段为 `true`。broker 已接受的工作会继续运行。请用 `codex_get` 和 `codex_events` 检查任务，或用相同的 `operation_id` 重复调用以取回已保存的结果。在 `codex_prompt_human`（或 `--tool-profile v0.4-full` 和 `--tool-profile v0.4-core` 上的 `codex_review_request`）提交人工决定后如果丢失了 broker 回复，也会返回此错误。见[与 broker 通信超时](tools.zh-CN.md#与-broker-通信超时)。 |
| `MCP frontend is busy. This request was not dispatched.` | `frontend_overloaded`（JSON-RPC `-32050`，仅在确认派发前拒绝时返回 `retryable: true` 和 `uncertain: false`）。stdio 连接达到了在途请求上限（总计 `12` 个，普通最多 `8` 个，普通加提示/列表最多 `10` 个，预留 `2` 个给紧急输入、取消、中断和恢复），或输出队列已满（`12` 帧 / `64 MiB`）。请先读取待接收回复或取消多余轮询，适用时再原样重复带操作键的调用。派发后断连情况不同，请先检查任务、事件和原始操作，切勿仅因连接关闭就发起新的执行。见[前端流控](tools.zh-CN.md#前端流控)。 |
| `Context file "…" is not valid UTF-8 text` | `context_files` 中的某个文件不是有效的 UTF-8 文本（`invalid_arguments`，`retryable: false`，`uncertain: false`）。调用在任何操作开始之前就被拒绝，没有向 Codex 发送任何内容，没有创建任务，也没有占用工作区。修复或移除该文件后，请换一个新的 `operation_id` 重新调用（沿用旧标识仍会返回同样的拒绝）。 |
| `Drive-relative approval paths are not supported` | 补丁或权限请求使用了 `C:folder\file` 这样的 Windows 路径。请拒绝它；Codex 应该使用项目内的路径。 |
| `/mcp` 或客户端的服务器列表中没有 `codex`，或显示失败 | 在终端中运行客户端配置里的那条命令（把 `serve` 换成 `status`），查看错误信息。确认 `server.py` 的路径是绝对路径。 |
| `A broker started by a different version or configuration is still running` | 你更新了代码或修改了设置（0.2.3 或更早版本的 broker 在任何身份不一致时也会返回这条消息）。运行 `python3 server.py stop`（如有 `--config` 请加上相同参数），然后重试。 |
| ``The running broker uses a different Codex home (CODEX_HOME). Stop it with `python server.py stop` (add the same --config option if you use one), then retry. Use separate state directories (state_dir) to run different Codex homes at the same time.`` | 客户端实际生效的 `CODEX_HOME` 与正在运行的 broker 不同。运行 `python3 server.py stop`（如有 `--config` 请加上相同参数）后重试，或为每个 Codex 主目录配置独立的 `state_dir`，见[Codex 主目录与状态文件夹](configuration.zh-CN.md#codex-主目录与状态文件夹)。 |
| `Broker failed to start` / `did not become ready` | 查看状态文件夹中的 `broker.log`。某些受限容器禁止使用 Unix 套接字。 |
| `Work directory ... missing` / `must be an absolute path` | 传入绝对路径，或让主代理用 `codex_projects`（`action: "create"`）创建文件夹。 |
| `Project directory must exclude the home directory and filesystem roots` | 请选择专用的子目录。你的主目录及其上级目录都不能用作项目目录。 |
| `Project directory overlaps private state or credential storage` 或 `Project directory overlaps the operator configuration or Codex credentials` | 项目目录必须位于[受保护路径](security.zh-CN.md#项目边界与沙箱)之外，也不能包含这些路径。检查范围还包括路径解析后指向的实际位置。 |
| `State database schema version ... is newer than supported version ...` | 这个状态文件夹上次是由更新版本的 codex-mcp 使用的。请把代码更新到那个版本，或者把 `state_dir` 指向另一个文件夹。数据库没有被修改。 |
| `State database migration failed; previous state was preserved` | 升级已被撤销。请保留状态文件夹以及其中的 `state.sqlite3.pre-v*.bak` 备份，并报告这个问题。 |
| `Another task is active in this project` | 同一文件夹中同一时间只能有一个独立任务。请等待、中断活动任务，或改用其他文件夹或工作树。错误信息会在 `Blocking workspace claims:` 之后指出阻塞任务和原因，例如 `[goal=active]` 或 `[background=active]`。请暂停或清除目标（仅限用户明确要求时）、清空队列或停止后台终端，然后对该任务调用 `codex_resume`。一旦 Codex 确认项目里没有东西会再运行，项目会自动释放。见[项目为何一直被占用](tools.zh-CN.md#项目为何一直被占用)。 |
| `Commands started before the restart may still be running in this project` | 后台服务停止或崩溃时仍有工作在运行，而 Codex 已经看不到这些命令。请按[仍在运行的命令](#仍在运行的命令)处理，然后对提示中的任务调用 `codex_resume`。 |
| `N Codex sandbox processes are still running in this project (PID ...)` | 仅 Linux。Codex 已不再列出的命令仍在这个文件夹中运行。用 `kill PID` 停止它们，之后项目会自动释放，无需再次调用。如果提示以 "No task accounts for them" 结尾，表示这些进程不属于本服务器的任何任务，可能是通过 Codex CLI 等其他方式启动的。请等待它们结束或停止它们，然后换一个新的 `operation_id` 重试。见 [Linux 上的残留进程](tools.zh-CN.md#linux-上的残留进程)。 |
| `Task ... is archived.` / `This conversation is archived. For archived task ...` | 已归档的任务仍占用着项目。遇到 `state_conflict` 时，标准 `full` 会报告 `Task <id> is archived. Check for surviving processes before continuing.`。遇到包含已归档阻塞占用的 `workspace_busy` 或 `workspace_read_unavailable` 时，会报告 `Workspace retained. Inspect codex_get workspace_claims and check for surviving processes.`（对于 `workspace_read_unavailable`，还会追加 `Native activity could not be verified. Install a tested Codex version and restart.` 并移除过时的通用 `codex_resume` 重试步骤。若 `uncertain` 为 `true`，还会追加 `Outcome uncertain. Inspect the task and its events before any new action.`）。响应包含 `recovery_profile`（`full` 或 `v0.4-full`）。在 `full` 上，请检查并停止残留进程，用 `codex_organize`（`action: "restore"`，新的 `operation_id`）恢复后再调用 `codex_resume`（新的 `operation_id`）。仅在明确需要永久删除空闲任务组时，才使用 `codex_delete` 并传入 `confirm_thread_id`（错误中未提供时先通过 `codex_get` 核实）。在 `core` 和 `v0.4-core` 上，请保留已归档任务处于待处理状态，并按重启交接指引切至 `--tool-profile full` 或 `--tool-profile v0.4-full`。旧版 `v0.4-full` 保留 `codex_archive`（`action: "unarchive"`）。生成上述指引绝不会修改占用归属。 |
| `Task-family reconciliation did not settle within 5 seconds` | `codex_delete` 等待服务器对该任务组的自身检查（例如刚启动后），但这些检查没有及时完成。没有删除任何内容。先查看 `codex_get`，再换一个新的 `operation_id` 重试。 |
| `send and review nodes must name an earlier start node as target` | 在[计划](tools.zh-CN.md#计划)中，`send` 或 `review` 步骤使用前面某个 `start` 步骤的对话：写成 `"target": {"node": "ID"}`，并把那个步骤列在 `after` 中。 |
| `A plan stores its prompts until they run; remove the value that looks like a password, token or key ...` | 从提示中指出的步骤里删掉这个机密值。计划会把提示保存在状态数据库中，直到该步骤运行。 |
| `This plan was removed by cleanup and cannot run again under the same identity` | 修改计划的 `name` 后重新提交，它会作为新计划运行。 |
| 计划步骤一直是 `uncertain` | 它的结果未知，例如重启之后。对 `inspect` 指出的任务调用 `codex_resume`，之后计划会继续。如果步骤仍然是 `uncertain`，说明服务器无法确定哪一轮属于这个步骤；见[结束一直受阻的计划](tools.zh-CN.md#计划)。 |
| `Stored dependency plan operation identity is inconsistent; inspect state before running more work` | 计划步骤的存储记录与步骤不一致，服务器不会再为它启动任何工作。运行 `doctor`，用 `inspect` 查看计划、用 `codex_history` 查看任务，然后取消计划。 |
| `This task never reached Codex; pass confirm_thread_id equal to the task id to delete it` | 这个任务没有 Codex 对话。把任务 ID 作为 `confirm_thread_id` 传入。见[未送达 Codex 的任务](tools.zh-CN.md#未送达-codex-的任务)。 |
| `No Codex thread was created for this task` | 任务的启动仍在进行，或者记录无法证明没有运行任何东西。等启动结束后用 `codex_get` 检查任务，再调用 `codex_resume`。如果消息仍然出现，运行 `doctor` 并按[报告问题](#报告问题)一节导出事件结构。 |
| `Native turn identity is incomplete; workspace ownership was retained` 以及其他以 `workspace ownership was retained` 结尾的消息 | 重启之后，服务器无法从 Codex 的历史或自己的记录证明任务的最后一个回合已经结束，所以项目仍被占用。先查看 `codex_history`，再调用 `codex_resume`。 |
| `Inline review turn identity is unresolved; use codex_resume, then codex_history` 或 `Inline review turn identity is ambiguous across threads; ...` | 服务器无法确定哪个回合在执行内联代码审查，通常发生在子代理内部。为避免误判，任务会保持忙碌状态。请调用 `codex_resume`，然后查看 `codex_history`。见[工具参考](tools.zh-CN.md)中 `codex_history` 下方的“嵌套回合”。 |
| `Revert requires a root turn id; use logical_turn_id from codex_history` | 这个 ID 属于另一个回合内部的回合，例如内联代码审查。请先在 `codex_history` 中预览回合行，仅在明确执行撤销时使用该条目的 `logical_turn_id`（包含式历史撤销根回合）。 |
| `History scope changed during this read` / `Native item anchor was not exclusive` / `Native item anchor changed` / `Turn is absent or outside the bounded search. Page codex_history turns and use items_read.` | 已保存历史的游标不再匹配任务、连接、构建版本或锚点，或手动指定的 `turn_id` 超出了有界回合头搜索范围。请省略 `cursor` 重新开始 `codex_history`，并原样跟随返回的 `items_read`、`read`、`after`、`images[].read` 和 `metadata.next`。切勿伪造令牌或跨任务、跨会话传递游标。 |
| `Deferred output was not saved or returned. Inspect the source item in Codex.` / `Deferred image reads are unavailable. Inspect this image in Codex.` / `source: "local"` | 延迟输出属于可选项，即使支持相关方法也不保证一定返回。延迟输出或图片不可用、或图片超过 `8 MiB` 时，请在 Codex 中检查源条目。`metadata` 为 `null` 或回退时请改用 `items_read`，出现 `source: "local"` 时请调用 `codex_resume` 核验原生历史。 |
| `Turn was not found in bounded native history; inspect codex_history before reverting` | 服务器查看了最近 500 个回合，没有找到这一回合。在 `codex_history` 中核对 ID。 |
| `Git changed during version verification; retry after the installation finishes.` | 服务器检查 Git 版本时，Git 程序被替换了，通常是因为 Git 正在更新。等更新完成后再重试。 |
| `Family budget ... reached: observed ..., limit ...` | 任务组的[预算](tools.zh-CN.md#任务组用量与预算)已用完，或软限制让它停了下来。在根任务上用 `codex_settings`（`scope: "next"`，`budget`）提高或去掉限制，然后换一个新的 `operation_id` 重试。 |
| `Cooperative budget stop; may overshoot` | 超过了某个软预算限制，服务器向 Codex 发送了中断请求（如果确定未能发出，会在 1、2、4 秒后重试，最多 4 次）。查看 `codex_get` 中的 `budget_stop` 和 `family_usage`。如果未能中断该回合（`budget_stop.interrupt.state` 为 `failed`、`unknown` 或 `skipped`），请按 `budget_stop.interrupt.next_steps` 中的步骤处理（例如调用 `codex_get`，并用新的 `operation_id` 调用 `codex_interrupt`）。已经执行的操作不会被撤销。 |
| `expected_turn_id requires an active matching turn; omit it for an idle delegation` | 传给 `codex_send`（`mode: "delegate"`）的回合已经结束（显式 `--tool-profile v0.4-full` 和 `--tool-profile v0.4-core` 保留 `codex_delegate`）。父任务空闲时不要传 `expected_turn_id`。 |
| `Managed worktree actions require worktrees = true in the settings file; inspect remains available` | `worktrees` 关闭时 `inspect` 仍可正常使用。`plan`、`create`、`handoff` 和 `cleanup` 需要在设置文件中配置 `worktrees = true` 并重启 broker。 |
| `Worktree changes need the main checkout to be idle` | 有任务正在仓库的主检出目录中工作。等它结束后，换一个新的 `operation_id` 重试。见 [Git 工作树](tools.zh-CN.md#git-工作树)。 |
| `... prepare this worktree manually instead` | 该仓库使用了可能让服务器的 Git 运行程序或从别处读取数据的功能（例如 Git LFS 等过滤器、包含的配置、稀疏检出等）。请自己用 `git worktree add` 创建工作树，再把它选为项目。 |
| `The worktree has unsaved or ignored files ...; nothing was removed` | 先保存或移走工作树中的改动。可以用 `handoff` 把它们保存为补丁。 |
| `The worktree has commits outside its base; use keep_branch=True ...` | 使用 `keep_branch: true` 清理，会删除文件夹并保留带有这些提交的分支。 |
| `The process list could not be read; workspace ownership is kept` | 仅 Linux。服务器无法读取 `/proc`，因此无法判断是否仍有残留进程，于是保持项目占用。运行 `python3 server.py doctor` 查看原因。如果无法让 `/proc` 可读，请设置 `sandbox_process_check = false` 并重启 broker。 |
| `Workspace changed during the process check` | 服务器查找残留进程期间，项目的占用情况连续三次发生变化。先查看 `codex_get`，再换一个新的 `operation_id` 重试。 |
| `Stored conversation could not be read` / `Codex could not resume this conversation. Inspect its history before retrying` / `Codex could not read the requested conversation history` | Codex 拒绝读取或恢复对话。服务器会保留已有的工作区占用记录，返回脱敏后的 `native_rejected` 错误，并在可用时附上数字错误码 `native_code`（较早的占用记录可能返回 `state_conflict`）。传输失败或确认消息丢失时，可能返回其他错误码，也可能无法确定请求是否送达。请先检查 `codex_get` 和 `codex_history`，确认仍需恢复后，再用新的 `operation_id` 重试 `codex_resume`。服务器不会自动删除任何内容。切勿因为检查失败就删除对话。`codex_delete` 会永久删除现有对话，必须由所有者明确要求删除并提供 `confirm_thread_id`。如果历史记录缺失或无法读取，要在本地移除相应任务，必须由用户另行确认，且服务器须经两轮检查确认对话不存在。见[对话已不存在的任务](tools.zh-CN.md#对话已不存在的任务)。 |
| `File approval proposal is stale or unknown` | 补丁在显示之后被 Codex 修改了。请重新审核该请求。 |
| `Concurrent task limit reached` | 结束或中断一个任务，或者调大 `max_tasks`。 |
| `Configuration must be owned by this user...` | 对配置文件执行 `chmod 600`（macOS/Linux）。在 Windows 上，确认只有你的账户可以修改它。 |
| `State directory must be owned by this user with mode 0700` | 对状态文件夹执行 `chmod 700`，或选择新的 `state_dir`。 |
| `state_dir is too long for a Unix socket path` | 选择更短的 `state_dir`。 |
| `The legacy unelevated Windows sandbox cannot enforce denied reads` | 启动时因沙箱不兼容而被拒绝，会返回 `native_protocol_incompatible` 和 `uncertain: false`。请在 Codex 中选择能正常运行的[原生 MXC/elevated 沙箱](installation.zh-CN.md#windows-说明)。如果启动时确实断开了连接，错误码为 `transport_unavailable`。 |
| `unelevated restricted-token sandbox cannot enforce split filesystem read restrictions` | 在未设置沙箱选择的 Windows 主机上，原生 Codex 可能会选择旧版非提权模式。在启动会话或加载项目指令时出现此错误，说明 Codex 拒绝了其无法强制执行的权限范围。显式选择旧版模式同样可能被桥接服务拒绝。请按原生 Codex 要求配置受支持且可正常工作的 MXC 或由管理员配置的提权沙箱（见 [Windows 沙箱文档](https://learn.chatgpt.com/docs/windows/windows-sandbox)），保持原有各项限制不变，并使用原来的桥接设置重启 broker。 |
| Codex 提示找不到某个工具，或 `doctor` 报告 `toolchain_unreadable` | 确认工具存在且可读。只在 [`toolchain_paths`](configuration.zh-CN.md#工具链路径) 中授权读取工具的实际文件或专用目录。修改配置后请停止 broker 并重启客户端。 |
| `Model is not in the visible Codex catalog` / `Unsupported reasoning effort` | 调用 `codex_options` 并指定 `kind: "models"`，使用其中列出的组合（`v0.4-full` 和 `v0.4-core` 保留 `codex_models`）。 |
| `Previous operation with this operation_id is uncertain` | 这个键已经用过，且那次操作失败或被打断。请先检查任务和原始操作，确认仍需新工作时再换用新的 `operation_id`。当前的 `full` 和 `core` 工具集拒绝将 `request_id` 作为输入字段。仅显式的 `--tool-profile v0.4-full` 和 `--tool-profile v0.4-core` 接受与 `operation_id` 一致的旧名 `request_id`。 |
| `Resume could not commit a consistent native recovery snapshot` | `codex_resume` 从 Codex 读取任务状态时，任务连续三次发生了变化。没有确认任何内容，也没有释放任何占用。先查看 `codex_get`，再换一个新的 `operation_id` 重新调用 `codex_resume`。 |
| 原因已经消除，却仍收到同样的拒绝 | 受理前在参数校验阶段被拒绝的新调用不会记在它的 `operation_id` 下，修正后的调用可以继续复用该标识。受理开始后被拒绝的调用（例如 `workspace_busy`、`budget_exceeded`，或服务内部在写入前发生的错误，如无效的 UTF-8 上下文文件）会连同 `operation_id` 一起保存，重复传入同一标识会返回同样的错误。对于受理开始后已保存的拒绝，请换用新的 `operation_id` 重新发送修正后的调用。 |
| `operation_id was already used with different arguments` | 每个新的需标识操作都要使用全新且唯一的 `operation_id`。仅在安全且参数未变时复用已有标识。当前的 `full` 和 `core` 工具集拒绝将 `request_id` 作为输入字段。在显式的 `--tool-profile v0.4-full` 和 `--tool-profile v0.4-core` 上，同时传入 `operation_id` 和旧名 `request_id` 时两者值必须相等。 |
| `Operation key has expired` | 那次调用保存的结果已被 `prune` 删除。这个键会有意保持保留状态。检查任务后，为新的工作换一个新的 `operation_id`。 |
| `Event cursor has expired` | 游标所指的事件已被 `prune` 删除。从错误中的 `resume_after` 继续。 |
| `Pruning requires a stopped broker` | 运行 `python3 server.py stop`（使用相同的 `--config`），然后再次运行 `prune`。 |
| 状态目录变得很大 | 见[备份与清理](installation.zh-CN.md#备份与清理)。不会自动删除任何内容。 |

## 任务处于等待状态

`waiting` 状态的任务需要一个回答。

1. 用 `codex_requests`（默认 `view: "list"`）列出待处理请求（或读取 `codex_get` 中的 `pending_requests`）。被动查看完整提案时请调用 `codex_requests` 并传入 `view: "details"` 和 `pending_request_id`（即使省略 `offset` 且客户端支持表单也绝不会弹出提示框）。
2. 对于 `parent_question`，主代理用 `codex_respond` 传入 `pending_request_id` 和 `{"text": "..."}` 回答。
3. 对于需要人工决定的审批和用户问题，请显式调用 `codex_prompt_human` 并传入 `pending_request_id`（不接受调用方传入回答或授权）。绝不能把调用方文本当作人工同意。如果客户端无法显示提示框，请求会保持待处理，你可以在终端中运行 `python3 server.py review PENDING_ID`。当前的 `full` 和 `core` 工具集拒绝在输入中使用 `request_id`。显式指定的 `--tool-profile v0.4-full` 和 `--tool-profile v0.4-core` 保留 `codex_review_request`（`mode: "details"` 或任何含 `0` 的 `offset` 为被动读取，`mode: "prompt"` 禁止传入 `offset`，两者皆省时沿用旧版交互路径）以及 `request_id`。
4. Codex 重启后请求会过期。如果回答因过期被拒绝，请调用 `codex_resume`，让 Codex 重新发起请求。

如果取消子代理的审批后父任务一直在等待，请中断父任务的这一轮，等待 `interrupted`，再发送一条说明下一步做法的后续指令。

## 关闭客户端后任务就停止了

有些 MCP 宿主程序退出时会结束所有子进程，broker 也会被结束。请在打开客户端之前，先在普通终端中运行 `python3 server.py start` 启动 broker。

## 崩溃或重启后的恢复

- 正在进行的任务会变为 `needs_resume`。调用 `codex_resume`，阅读 `codex_history`，再发送后续指令。不会自动重放任何内容。
- 从上次保存的游标继续读取 `codex_events`，已提交的事件不会丢失。
- `uncertain` 状态表示某个操作的确认丢失了。重复任何操作之前，先查看 `codex_get` 和 `codex_history`。
- 如果排队的消息提示 "is no longer pending"（已不再等待处理），说明 Codex 很可能已经开始执行它。请检查任务，不要重复添加。
- 重启前已经结束的任务不需要任何操作，它的项目会在几秒内重新可用。重启时仍在工作的任务会一直占用项目，直到你对它调用 `codex_resume`。请先阅读下一节。
- 当回合 B 已开始或完成后遗漏了已绑定回合 A 时，绝不能从 B 推断 A。请查看 `codex_resume` 或 `codex_get`（`view: "reconciliation"`）中的 `reconciliation.execution_recovery`，并在未解决 A 的非终态 `tasks/get` 上查看 `_meta["codex-local-mcp/recovery"]` 和 `statusMessage`。随后用 `codex_history`（`kind: "turns"`，跟随 `nextCursor`）查看该回合的 `items_read`，并使用新的 `operation_id` 再次调用 `codex_resume` 推进有界恢复，不会自动重新提交。当 A 已结算但更新的活跃回合 B 在已保存历史中不可见时，`codex_resume` 仍可能返回 `state_conflict` 并保留工作区占用，直至 B 得到核验。若没有经核验的最终文本，恢复后的终态 Tasks 结果会返回空 `summary`、`summary_status: "unavailable"`、`evidence_complete: false`、`summary_may_be_stale` 缺口和绑定范围的 `codex_history` 条目下一步建议，而不可变结果在重启后仍保持固定。
- 目标或队列操作丢失回复后，请先检查状态和回执，切勿盲目重放，也不要假定所有未知写入都会释放预留。目标写入器就绪前的崩溃会释放遗留的孤立目标槽位。不带 `queued_id` 的队列 `start` 会核验并固定原生队首，即使重排后仍匹配同一预算预留。队首变更、存在歧义或为空时会安全失败并返回 `state_conflict`，此时请刷新队列 `list`，在仍需执行时携带新 `operation_id` 显式传入仍待处理的 `queued_id`。

## 仍在运行的命令

服务器只能通过 Codex 的报告了解有哪些命令在运行。以下三种情况会让命令继续在项目中运行，而没有任何任务显示它：

- 后台服务停止或崩溃时，某个回合或后台终端仍在运行。停止后台服务并不会停止这些命令。
- 命令自己脱离了 Codex，例如使用 `nohup ... &`。
- 在 Linux 上使用 Codex 0.167.0 时，Codex 报告已终止的后台终端可能仍在运行。这是用 `codex_terminals` 的 `terminate` 和 `clean` 实测到的，属于 Codex 的问题，不是本服务器的问题。

**在 Linux 上，服务器会自己查找这类残留进程。** 只要找到，服务器就会保留项目占用，在拒绝信息和 `codex_get` 中列出进程的 PID，并在它们结束后释放项目。`python3 server.py doctor` 也会列出这些进程。在 macOS 和 Windows 上，以及对于已经脱离 Codex 沙箱的进程，你需要自己查找。

查找并停止残留进程的方法：

```bash
pgrep -af codex-linux-sandbox        # Linux：Codex 启动的沙箱命令，命令行中带有项目文件夹
ps -eo pid,etime,args | grep /path/to/project
kill PID
```

macOS 上同样使用 `ps`。Windows 上使用任务管理器或 `Get-Process`。在 Linux 上，要停止的是命令行中带有你的项目路径的 `codex-linux-sandbox` 进程，它里面的命令会随之结束。如果服务器给出了重启警告，再对该任务调用 `codex_resume`。对于 Linux 检查发现的残留进程，不需要任何调用。

为避免这种情况，运行 `server.py stop` 之前，先用 `codex_list` 查看是否有正在运行的任务，用 `codex_terminals` 查看是否有后台终端。

## 报告问题

请附上 `python3 server.py --version`、`codex --version` 的输出、操作系统、失败的工具调用以及已脱敏的错误信息，并说明离线测试（`python3 -m unittest discover`）是否通过。不要上传状态文件夹、`~/.codex` 或完整的对话历史，其中可能包含私有代码和提示词。安全问题请参见 [SECURITY.zh-CN.md](../SECURITY.zh-CN.md)。

### 只分享经过，不分享内容

如果问题与任务的行为有关（任务卡住、回答丢失、状态不对），可以只附上任务的*结构*，不包含其内容：

```bash
python3 server.py incident-export --task-id TASK_ID
```

这只会输出预览，不写入任何文件。预览中是该任务的事件和请求序列。所有文本、路径、命令和输出都被替换为占位符，例如 `{"$omitted": {"type": "string", "length": 412}}`；所有 ID 都被替换为中性的引用，例如 `ref-0003`。请先读一遍。如果愿意分享，带上它输出的 `preview_id` 再运行一次：

```bash
python3 server.py incident-export --task-id TASK_ID --output incident.json --confirm-preview PREVIEW_ID
```

只有当数据与预览时完全相同，文件才会被写入。这个命令不会启动 broker 或 Codex，不会向任何地方发送数据，也绝不会覆盖已有文件。它也不会升级数据库：刚更新之后，请先启动一次服务器（`python3 server.py status`），再导出。

| 选项 | 含义 |
|---|---|
| `--task-id` | 任务 ID，最多可以给出 8 次 |
| `--after`、`--limit` | 包含哪些事件：某个游标之后的事件（默认 0），默认 200 条，最多 1,000 条 |
| `--json` | 输出 JSON |
| `--output`、`--confirm-preview` | 看过预览之后写入文件 |

**请求数量上限与导出预算。** 导出在所有选定任务中总共最多包含 1,000 条请求（事件有独立的上限 `--limit`，最多 1,000 条）。如果请求更多，导出会先保留待处理请求，其次是选定事件引用的请求。接着保留与选定事件同一回合的请求，最后按从新到旧保留其余请求。当有请求被省略时，预览和文件中会带有 `"partial": true` 和 `"omitted_requests": N`（未省略任何请求时不含 `omitted_requests`）。纯文本预览会显示例如 `1000 requests included (1 omitted)`。省略数量变化时 `preview_id` 也会变化，因此 `--confirm-preview` 仍然只写入你看到的那份内容。

为了符合导出预算（30,000 个结构节点、嵌套深度 24 或 2 MiB），导出也可能从最低优先级开始省略请求。这些被省略的请求同样计入 `omitted_requests`（同时带有 `"partial": true`），即使原本不到 1,000 条请求也是如此。只有在去掉所有请求后导出仍然超出预算时，命令才会以 `result_too_large` 失败。错误消息以 `Incident structure exceeds the export budget`（结构节点过多或嵌套过深）或 `Incident exceeds the 2 MiB export budget`（字节数过多）开头，后面接着 `. Preview one task with --limit 1 or select a different event window with --after. If that still exceeds the budget, report the bridge version and this error`。如果存储的数据无法构成有效的事件结构（正常情况下不会发生），则会以 `state_invalid` 失败：`Stored data could not form a structural incident. <details>. Run server.py doctor with the same configuration and report the bridge version and this error`。较长的请求历史不再因 `Unsupported or malformed structural incident fixture` 失败。

维护者可以用模拟的 Codex 重放这样的文件，并把它变成测试，见[故障样本](development.zh-CN.md#故障样本)。
