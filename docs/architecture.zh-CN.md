# 架构

[English](architecture.md) | 简体中文 · [返回 README](../README.zh-CN.md)

## 组件

```text
MCP 客户端（如 Claude Code）
    │  通过标准输入和标准输出传输 MCP JSON-RPC 消息
    ▼
server.py serve            ── mcp.py、tools.py 负责握手、工具 schema、校验和人工审核提示
    │  通过私有 Unix 套接字或 Windows 命名管道通信，每个连接传送一个 JSON 请求
    ▼
后台 broker                ── broker.py 负责生命周期、锁和本地进程间通信
    │                         service.py、extensions.py 负责任务、审批、子代理和控制操作
    │                         store.py 用 SQLite 存储任务、请求、操作标识和事件日志
    │  通过子进程的标准输入和标准输出传输 JSON-RPC 消息
    ▼
codex app-server           ── backend.py 启动 Codex、发送请求并按顺序分派事件
    │  原生登录、沙箱、审批、工具
    ▼
你的项目 / OpenAI 模型服务
```

| 模块 | 职责 |
|---|---|
| [`cli.py`](../codex_local_mcp/cli.py) | 命令行入口（`serve`、`start`、`stop`、`status`、`doctor`、`backup`、`prune`、`incident-export`、`review`、`call`） |
| [`diagnostics.py`](../codex_local_mcp/diagnostics.py) | 检查安装情况，包括 CLI 版本和运行中 broker 的健康状况。只有 `doctor --start-broker` 会请求启动 broker |
| [`probe_environment.py`](../codex_local_mcp/probe_environment.py) | 为无需账号的 CLI 检查提供临时主目录，只传入允许列表中的环境变量 |
| [`mcp.py`](../codex_local_mcp/mcp.py) | MCP stdio 服务器、协议协商、进度通知和表单提示（表单本身由 `mcp_presentation.py` 构建，通用的调用处理逻辑在 `mcp_call.py` 中） |
| [`mcp_output.py`](../codex_local_mcp/mcp_output.py) | 有界 FIFO stdio 输出写入器（`StdioOutput`），使用单个阻塞写入线程（`mcp-stdout`）、响应帧与错误帧独立保留区、停顿看门狗以及 EOF 排空宽限期 |
| [`mcp_modern.py`](../codex_local_mcp/mcp_modern.py)、[`protocol_tasks.py`](../codex_local_mcp/protocol_tasks.py) | MCP 2026-07-28 的独立适配器，处理每个请求声明的能力、审核表单和 Tasks 扩展 |
| [`execution_results.py`](../codex_local_mcp/execution_results.py) | 核验操作回执与已确认回合，从不可变的 `turn_results` 证据中读取已完成 MCP Tasks 的有界终态投影 |
| [`execution_recovery.py`](../codex_local_mcp/execution_recovery.py) | 负责已绑定回合的精确回合历史结算，绝不从后续回合推断较早回合，公开 `execution_recovery` 恢复提示，并在终态回合账本匹配后结算已绑定句柄 |
| [`task_dependencies.py`](../codex_local_mcp/task_dependencies.py) | 维护内存中的原生实时依赖（`turn.rootTurnId`、`collabAgentToolCall` 的 `wait` 与 `spawnAgent`），并为 Tasks 句柄上的子代理阻塞项核验 `scope_hash` |
| [`forms.py`](../codex_local_mcp/forms.py) | 面向原生接收与所有审核路径的统一非凭据表单策略，处理 `user_input` 与 `elicitation`（封闭标量 schema、大小与选项限制、敏感词识别、拒绝 URL 模式正向接受） |
| [`approvals.py`](../codex_local_mcp/approvals.py) | 从 `service.py` 拆分的原生审批接收、文件提案跟踪与修订号更新、路径和权限校验以及一次性投递 |
| [`mcp_presentation.py`](../codex_local_mcp/mcp_presentation.py) | 服务器指令，以及两个 MCP 适配器和 `review` 共用的人工审核提示、表单和 schema |
| [`profiles.py`](../codex_local_mcp/profiles.py) | 供公开 `serve` 和 `call` 使用的前端静态工具集配置（`full` 和 `core`）。在 `core` 上拒绝 `codex_list` `source: "native"`，仅选择私有 `native_discovery` 供该工具集分派。公开的 `v0.4-full` 和 `v0.4-core` 启动选项已在 `0.6.0` 退役。broker 按稳定的内部操作分派 |
| [`tests/history/__init__.py`](../tests/history/__init__.py)、[`scripts/migration_preview.py`](../scripts/migration_preview.py) | 仅用于测试样本的历史兼容测试框架（`tests/history/__init__.py`，安装包绝不导入），在测试中重放已归档的 `0.5` 线缆捕获，以及离线允许列表预览工具（`scripts/migration_preview.py`） |
| [`operation_contracts.py`](../codex_local_mcp/operation_contracts.py) | 稳定的内部 broker 操作族（`OPERATIONS`）、选项、副作用、默认值与示例，以及当前公开（`PUBLIC_OPERATIONS`）和 `core`（`CORE_OPERATIONS`）工具集界面 |
| [`operation_arguments.py`](../codex_local_mcp/operation_arguments.py) | 将 MCP 与 broker 输入规范化为内部 `request_id` 解码以服务指纹和计划节点绑定，仅在比较历史指纹时恢复旧版默认值，并校验所选的公开契约 |
| [`trusted_inputs.py`](../codex_local_mcp/trusted_inputs.py) | 仅针对服务器自有定义的 Schema 子集校验。外部原生表单继续保持受限 |
| [`catalog_guidance.py`](../codex_local_mcp/catalog_guidance.py)、[`catalog_routes.py`](../codex_local_mcp/catalog_routes.py) | 生成符合当前工具集配置的引用与路由指引，在 `full` 和 `core` 上拒绝 `request_id`，投影 `codex_options` `kind` 与 `codex_list` `source` 字段并省略较新的扫描偏移量，路由公开选项而不改写任意原生载荷（历史工具集重放仅保留在 [`tests/history/__init__.py`](../tests/history/__init__.py) 中） |
| [`approval_routes.py`](../codex_local_mcp/approval_routes.py) | 仅在指定的桥接自有请求摘要位置投影被动的 `codex_requests` `view: "details"` 链接（`detail_tool` 和 `detail_arguments`），适配默认的审核失败建议，保持已存回执、句柄和原生载荷不变 |
| [`evidence_routes.py`](../codex_local_mcp/evidence_routes.py) | 在当前工具集上将指定的桥接自有证据链接（`evidence_ref`、`result_ref`、`artifact_ref`、`next_steps` 及完整的 `bridge/budget_stop` 记录）投影到 `codex_evidence`，保持不可变采集数据、回执和历史 `v0.4` 重放产物不变 |
| [`skill_catalog.py`](../codex_local_mcp/skill_catalog.py) | 为 `codex_options` `kind: "skills"` 预检（不登记目录）和实际使用时的重新校验捕获单个受检项目 `Scope`，校验元数据路径而不授予新的沙箱读取根目录，并排除已禁用、存在歧义或已脱敏的名称 |
| [`model_catalog.py`](../codex_local_mcp/model_catalog.py) | 负责按提供方绑定的模型发现、会话准入前提检查（`config/read`、原生参数为 `null` 的 `configRequirements/read` 以及 `model/list`）、限定范围的 `modelProvider` 校验（在 `0.167.0` 上拒绝冲突的非默认提供方且不回退）、broker 本地 `models:` 游标保存，以及推理强度、服务层级与输入模态校验 |
| [`result_contracts.py`](../codex_local_mcp/result_contracts.py) | 定义在线传输和展开后的输出投影，保留必需的 `result_version`、`ok` 及可恢复错误字段 |
| [`tools.py`](../codex_local_mcp/tools.py) | 工具参数规范化、broker 分派、旧版重放、错误标注与后端分派允许列表 |
| [`results.py`](../codex_local_mcp/results.py) | 结果封装（`result_version`、`ok`）、大小计算、截断、紧凑单帧 `tools/list` 封装以及响应大小限制（无关结果预算保持不变） |
| [`broker.py`](../codex_local_mcp/broker.py) | 启动、查找和停止 broker，提供私有的进程间通信通道 |
| [`service.py`](../codex_local_mcp/service.py) | 后台 broker 门面模块，持有实时状态映射和后台任务，并在各拆分模块间协调任务与控制操作 |
| [`event_processor.py`](../codex_local_mcp/event_processor.py) | 在 broker 事件循环上有序处理入站原生消息和断开连接（格式错误处理、逻辑回合投影、进度缺口和断连清理），独立于 `queries.py` 中的只读查询与日志重放 |
| [`sessions.py`](../codex_local_mcp/sessions.py) | 单个 Codex 连接上的原生线程与会话身份校验、`Scope` 匹配、按线程隔离的 `SessionTrust` 失效屏障以及审核方模式映射 |
| [`native_sessions.py`](../codex_local_mcp/native_sessions.py) | 被动的原生会话发现（调用 `thread/list`，不登记项目也不启动工作），以及已停止根会话的显式导入校验与登记 |
| [`operations.py`](../codex_local_mcp/operations.py) | 持久化的操作受理、执行、重放、失败结算、清理以及 `WorkspaceBusy` 错误 |
| [`operation_context.py`](../codex_local_mcp/operation_context.py) | 在内存中跟踪操作投递状态（`before_write`、`native_refusal`、`acknowledged`、`unknown`、`partial_effect`），阻止已拒绝操作的子任务继续写入 |
| [`lifecycle.py`](../codex_local_mcp/lifecycle.py) | 管理任务状态和回合转换。只有这个模块能更改任务状态 |
| [`extensions.py`](../codex_local_mcp/extensions.py) | 设置、子代理、分叉、代码审查、队列、目标等原生控制功能 |
| [`backend.py`](../codex_local_mcp/backend.py) | 管理 Codex app-server 进程、权限配置和有容量上限的事件队列 |
| [`contract.py`](../codex_local_mcp/contract.py) | 指明支持的 Codex 和 MCP 版本，以及哪些 Codex 方法是必需的、哪些是可选的 |
| [`store.py`](../codex_local_mcp/store.py) | 用 SQLite 持久化数据，管理数据库结构版本和升级 |
| [`projects.py`](../codex_local_mcp/projects.py) | 根据文件夹路径确定项目身份，管理已保存的项目记录，检查受管工作树是否可用 |
| [`authority.py`](../codex_local_mcp/authority.py) | 说明接受请求会授予哪些权限，统一规定谁可以接受请求 |
| [`decisions.py`](../codex_local_mcp/decisions.py)、[`guidance_retention.py`](../codex_local_mcp/guidance_retention.py) | 结构化问题、委派约定及其记录的保留期限 |
| [`reconciliation.py`](../codex_local_mcp/reconciliation.py) | 在工作中断后生成核对报告，说明请求了什么、实际发生了什么、还有哪些情况未知 |
| [`outcomes.py`](../codex_local_mcp/outcomes.py)、[`supervision.py`](../codex_local_mcp/supervision.py) | 用于同时观察多个任务的结果视图（含全局 `tasks_cursor` 键集分页、单任务结果游标、前向保留游标及按范围绑定的待处理请求续查游标），以及支持该视图和决定回执的带索引的小型数据表 |
| [`pagination.py`](../codex_local_mcp/pagination.py) | 绑定数据库身份、保留纪元、排序方向和查询范围的无状态 HMAC 签名 `page:` 续查令牌（`Continuation`、`TaskScan`），以及共用的 `outcome:` 令牌签名与校验 |
| [`queries.py`](../codex_local_mcp/queries.py) | 同步任务列表查询（`list_tasks`，单页项目描述符与路径身份校验缓存上限为 200 个项目）、待处理请求分页（`request_page`）以及事件日志等待（`events`） |
| [`children.py`](../codex_local_mcp/children.py) | 单游标 `codex_subagents` 同步逻辑（`discover`、`page`、`summaries`），每次调用最多读取一页原生 `thread/list`，原生 I/O 期间不持有事务或任务组锁，在发现阶段检测环路，完成后按水位线分页返回已缓存子代理 |
| [`evidence.py`](../codex_local_mcp/evidence.py) | 汇总回合结果，包括 Codex 在该回合报告的内容、各项信息的来源和存放大段内容的产物 |
| [`evidence_pages.py`](../codex_local_mcp/evidence_pages.py) | 面向大型不可变 `turn_results` JSON 的可丢弃结构版本 11 `evidence_offsets` 索引，存储带摘要校验的稀疏 UTF-8 字节偏移量和终止前缀指针 |
| [`artifact_cache.py`](../codex_local_mcp/artifact_cache.py) | 为 `evidence.py` 提供进程内的 LRU 缓存，存放已通过完整校验的产物字节（最多 128 个产物，总计不超过 64 MiB） |
| [`incidents.py`](../codex_local_mcp/incidents.py) | 实现 `incident-export`，仅导出任务结构，省略任务内容 |
| [`retention.py`](../codex_local_mcp/retention.py) | 实现供操作者使用的 `backup` 和 `prune` 命令，负责制定计划、保护数据和清理 |
| [`processes.py`](../codex_local_mcp/processes.py) | 记录与 Codex 失去联系时仍在运行的工作，扫描旧日志以查找未结束的命令 |
| [`plans.py`](../codex_local_mcp/plans.py)、[`execution_plans.py`](../codex_local_mcp/execution_plans.py) | 检查计划并判断哪些步骤可以运行（这两项检查均无副作用），再通过常规操作存储和启动各步骤 |
| [`resources.py`](../codex_local_mcp/resources.py) | 统计任务组用量并管理预算，包括计数器、受理操作时的资源预留和协作式停止（对未能发出的预算中断请求跟踪有限次重试的状态） |
| [`worktrees.py`](../codex_local_mcp/worktrees.py)、[`managed_worktrees.py`](../codex_local_mcp/managed_worktrees.py) | 用受限的 Git 辅助程序准备工作树、交回成果并移除工作树，处理工作树与项目、预留记录和产物之间的关联 |
| [`procscan.py`](../codex_local_mcp/procscan.py)、[`workspace_processes.py`](../codex_local_mcp/workspace_processes.py) | 仅用于 Linux。读取 `/proc` 查找项目中残留的 Codex 沙箱进程。只要还有这类进程，项目就保持占用。绝不向进程发送信号 |
| [`security.py`](../codex_local_mcp/security.py) | 路径检查、私有文件和文件夹、脱敏 |
| [`config.py`](../codex_local_mcp/config.py) | 校验设置，为 `serve` 延后查找可执行文件，确定 broker 的身份标识 |
| [`platforms.py`](../codex_local_mcp/platforms.py)、[`windows.py`](../codex_local_mcp/windows.py) | 各操作系统专用的锁、进程、stdio 以及 Win32 命名管道和 ACL 相关代码 |

## 生命周期

- MCP 客户端启动 `server.py serve`。校验设置后，前端在本地处理旧版协议的 `initialize`、新版协议的 `server/discover` 和各工具集的 `tools/list`。即使没有安装 Codex、没有运行 broker，也能发现服务和工具。
- 首次向 broker 发出请求前，前端会解析配置中指定的可执行文件路径并检查访问权限。确定 broker 身份和发送后续请求时都会复用这个路径。前端会连接现有的 broker，或在持有启动锁的情况下启动一个，避免两个客户端同时启动相互竞争的 broker。broker 在后台独立运行，客户端退出后仍会继续运行。
- broker 按需启动 `codex app-server`。所有对话共用一个 app-server。
- `server.py stop` 请求 broker 关停，并等待其进程退出。broker 在关停时会停止 Codex。
- broker 根据服务器版本、设置和实际生效的 Codex 主目录的规范路径记录指纹。主目录由 `CODEX_HOME` 指定，未设置或为空时使用 `~/.codex`。broker 用记录下来的主目录运行 `codex app-server`。如果客户端的指纹不匹配，broker 会在运行任何工具之前拒绝请求，但仍可使用 `server.py stop` 和查看健康报告。
- 前端工具集配置（在 `serve` 和 `call` 上通过 `--tool-profile` 指定，默认为 `full`，或可选 `core`）在每个连接期间固定不变，既不写入共享 broker 设置，也不属于 broker 身份标识。公开的 `v0.4-full` 和 `v0.4-core` 启动选项已在 `0.6.0` 退役。只要其他设置相同，使用 `full` 或 `core` 的前端共用同一个 broker。

## 一次对话的流程

```mermaid
sequenceDiagram
    participant Main as 主代理
    participant Bridge as 后台 broker
    participant Codex as Codex
    Main->>Bridge: codex_start(prompt)
    Bridge->>Codex: thread/start + turn/start
    Bridge-->>Main: 任务记录（id）
    Codex->>Bridge: ask_parent(question)
    Note over Bridge: 保存待处理请求
    Main->>Bridge: codex_events(task_id, cursor)
    Bridge-->>Main: 事件和待处理请求
    Main->>Bridge: codex_respond(pending_request_id, text)
    Bridge-->>Codex: 原工具调用的结果
    Codex->>Bridge: 进度、改动和最终消息
    Main->>Bridge: codex_get(task_id)
    Bridge-->>Main: 状态、摘要、文件和命令
```

`thread/start` 将 `ask_parent` 注册为动态工具，添加简短的子代理指令，并选用受限的权限配置。Codex 调用 `ask_parent` 或请求审批时，broker 会保留 Codex 的原始请求 ID，并为 MCP 客户端分配一个待处理请求 ID。回答会作为那一次调用的结果返回给 Codex，Codex 就能在同一回合内继续工作。

服务器绝不会自行调用主代理的模型。主代理必须轮询 `codex_events`（也可以用 `wait_seconds` 等待）才能了解进度。如果客户端支持进度通知和表单提示，服务器会利用这些功能。即使客户端不支持，整个流程也能正常运行。

## 标识与投递保证

| 标识 | 含义 |
|---|---|
| `task_id` | 桥接服务用于指代一个对话的句柄（也适用于已验证的子代理和导入的会话）。普通的 `codex_start` 成功后，从返回的任务记录中读取 `id` 并在后续调用中作为 `task_id` 传入（`server.py call` 打印顶层 `id`，MCP `2025-06-18` 及更新版本返回 `result.structuredContent.id`，仅返回文本的旧版本需将 `result.content[0].text` 解析为 JSON 后读取 `id`）。切勿使用裸 `result.id` 或 JSON-RPC 的 `id` |
| MCP `taskId` | MCP `2026-07-28` Tasks 扩展下供 `tasks/get`、`tasks/update` 和 `tasks/cancel` 使用的不透明句柄，不同于桥接 `task_id` 和 `pending_request_id` |
| `thread_id` | Codex 自己的对话 ID |
| `turn_id` | 对话中的一个工作回合 |
| `operation_id` | 需要操作标识的状态变更操作的防重复标识（`codex_projects` 无需操作标识）。公开的 `full` 和 `core` 客户端使用 `operation_id`，旧名 `request_id` 在 `0.6.0` 上被拒绝 |
| `pending_request_id` | 在 `codex_requests`（`view: "details"`）、`codex_prompt_human` 和 `codex_respond` 中指向单个实时问题或审批的句柄。公开的 `full` 和 `core` 客户端使用 `pending_request_id`，旧名 `request_id` 在 `0.6.0` 上被拒绝 |
| 事件的 `cursor` | 当前 broker 事件日志中的位置，从该位置之后开始读取 |
| 历史记录的 `cursor` | Codex 历史记录 API 返回的不透明分页令牌，与事件游标不同 |

- 任务状态和收到的事件会一起提交到 SQLite。
- 标准的 `full` 和 `core` 发现响应不包含旧版名称，对需要操作标识的变更操作只公开 `operation_id`，对审批流程（`codex_requests` `view: "details"`、`codex_prompt_human` 和 `codex_respond`）只公开 `pending_request_id`。`codex_projects` 的选择和创建仍无需操作标识。在 `full` 或 `core` 上传入 `request_id` 会失败并返回 `invalid_arguments`。公开的 `--tool-profile v0.4-full` 和 `--tool-profile v0.4-core` 启动选项仅存在于 `v0.5.x`，已在 `0.6.0` 退役。
- 参数未变时重复使用同一个操作标识会返回已保存的确认消息。投递结果不确定时，先检查原始操作或请求再行动。仅在安全且参数未变时复用 `operation_id`。已过期的标识仍保持保留状态。结果未知的操作会标为 `uncertain`，绝不会自动重放。
- 客户端重新连接后，可从保存的游标重放已留存的事件（已清理范围会返回 `cursor_expired`，背压下跳过的流式增量会记录 `bridge/event_gap`）。
- broker 或 Codex 重启后，活动任务会变为 `needs_resume`，待处理请求会过期。`codex_resume` 会重新加载对话，并根据 Codex 的历史记录核对最近一个回合。Codex 以流式方式发出但 broker 从未收到的事件无法重建。可以用 `codex_history` 分页读取 Codex 保存的历史记录。
- 读取 Codex 输出和处理事件由两个独立的任务负责。因此，处理子代理事件时可以查询 Codex，不会阻塞响应。
- `pagination.py` 签发无状态的签名 `page:` 游标，绑定数据库身份、保留纪元（维护 `VACUUM` 前递增）、排序顺序与精确查询范围。删除操作保留墓碑记录，高于水位线的新增条目不会移动当前扫描位置，每页都会重新核验项目和路径访问权限。标准的 `codex_list`、`codex_subagents` 和全局 `codex_events` `view: "outcome"` 既不接受也不返回数值扫描偏移量（分别使用 `next_cursor` 传回 `cursor`、`nextCursor` 传回 `cursor` 以及 `tasks_next_cursor` 传回 `tasks_cursor`）。公开的 `v0.4-full` 和 `v0.4-core` 启动选项仅在 `v0.5.x` 期间保留数值扫描偏移量，已在 `0.6.0` 退役。非扫描偏移量（日志分段 `event_offset`、`codex_get` 的 `subagents_offset`/`claims_offset`/`permissions` `offset`、`codex_projects` `offset`、`codex_evidence` 的记录/字节 `offset`、`codex_requests` `view: "details"` `offset`、`codex_worktrees` `inspect` `offset` 和 `codex_plans` `list` `offset`）继续可用。
- 所有任务变更都经过 `lifecycle.py`，只更新最新记录中的相应字段。即使对 Codex 的调用耗时很长，旧的任务副本也绝不会覆盖较新的事件。文件差异等结果都带有所属回合的 ID。
- 项目是否被占用取决于数据库中的*工作区占用记录*，仅看任务状态无法判断。因此，在两个回合之间以及重启后，排队中的指令或活动目标仍会占用项目。回合结束时，broker 会主动向 Codex 核查。每当 Codex 确认一项工作已结束，broker 就会解除相应的工作区占用。见[项目为何一直被占用](tools.zh-CN.md#项目为何一直被占用)。
- `operation_context.py` 独立于错误代码和重试策略，跟踪五种投递证据（`before_write`、`native_refusal`、`acknowledged`、`unknown`、`partial_effect`），并在操作被拒绝后阻止子任务写入。如果不支持向队列添加指令，或因预算限制在发送前拒绝操作，只有相关记录仍未变更时才会恢复原有的预留和占用记录。原生端返回错误响应会记录为 `native_refusal`（消息已发出，不可盲目重发）。结果未知或部分生效时保留预留记录。收到确认后会先记录操作已被接受，再刷新状态。即使预留记录已恢复，操作回执仍可能是 `uncertain`。
- `sessions.py` 通过 `SessionTrust` 维护实时信任，仅在 `start`、`resume` 或 `fork` 通过核验后才会建立。消息进入时，读取器会在 broker 事件循环上同步触发失效屏障，早于有序事件工作器等待子代理发现，且绝不获取任务组锁、写入锁或等待其他原生消息。收到 `thread/settings/updated`（设置缺失或未通过 `Scope.matches` 校验，包括缺少 `environments`）、`thread/closed`，以及状态为 `notLoaded` 或格式无效的 `thread/status/changed` 时，只会推进该线程的修订号并使其失效。失效会清除实时 `Scope`、将任务移出已加载集合、递增 `protocol_epochs`、清理该线程缓存的 `native_observations` 和 `file_proposals`，按需隔离任务，并使受影响的实时审批过期。`incoming` 只记录不可丢弃的条目，受事件队列预算限制，断开连接时 `reset()` 会清空 `live`、`revisions`、`incoming` 和已加载任务集合。`write_guard` 在按线程作用域的变更写入前拍摄 `(generation, sequence)` 快照，后续恢复绝不会让旧修订号下的写入重新生效。`SessionTrust` 和 `authority.py` 还将已核验的线程默认值（`effective.thread_defaults`）与活跃回合设置证明（`effective.turn_verified` 和 `turn_overrides`）分开，使恢复操作仅确认线程默认值，而不会推定已证明运行中回合的覆盖设置。
- `native_sessions.py` 每次调用仅针对一个已授权的项目目录，发现阶段（仅限 `full` 的 `codex_list` `source: "native"`，返回 `source: "native"`、`sessions[].id` 与 `sessions[].thread_id` 及 `next_cursor`）始终传入 `register=False`，绝不登记归属方或项目。已停止根会话的导入通过 `codex_import`（仅限 `full`）运行，只有 `_register` 会在单个 SQLite 事务中写入项目和任务登记记录，最终归属复核与登记之间不包含任何 `await`。公开的 `v0.4-full` 和 `codex_sessions` 仅存在于 `v0.5.x` 并已在 `0.6.0` 退役，`core` 工具集不授权原生发现或导入。
- `operations.py` 仅在简短的预留和清理事务中持有 `admission_lock`，绝不跨越原生 I/O 或任务组锁。`submit` 在单个事务中检查 `operation_tombstones`、已存 `operations` 行、关停状态和 `admissions` 后再预留新键，释放锁与登记工作任务之间没有挂起点。控制操作在各自的任务组锁下运行（`codex_interrupt` 和 `codex_worktrees` 除外），`_acknowledge` 和 `_failure` 会在单个事务中一并提交回执和 `resources.finish`。`finally` 阶段会重新获取 `admission_lock`，除非 `managed_worktrees.retained(key)` 仍需保留，否则删除 `admissions` 行并移除 `project_operations[key]`。`FamilyLocks` 在挂起等待 `asyncio.Lock` 之前，会先在 `Counter`（`_users`）中登记活跃持有者和排队等待者，因为锁从持有者移交给首个等待者期间 `Lock.locked()` 可能为 `False`。在正常退出、异常或取消时，`finally` 块都会递减 `_users[lock]`，仅当计数归零且字典中的条目仍为同一把锁时才删除该锁，避免按操作或空闲任务组持续累积登记项。
- `lifecycle.py` 将观测到的回合标识和已知进度分开处理，避免重复解码任务。核对占用记录时，先将观测结果保存为不可变的 `ClaimObservation` 快照，再由 `reconciliation.py` 中的纯函数进行分类。只有修订号仍然匹配时才会同步应用更新。
- `tools.py` 区分稳定的内部 broker 操作（`OPERATIONS`）和当前公开工具集（`PUBLIC_OPERATIONS` 与 `CORE_OPERATIONS`）。历史兼容重放仅保留在安装包绝不导入的测试框架 [`tests/history/__init__.py`](../tests/history/__init__.py) 中。较旧的回执、不可变采集数据和任务句柄绝不因投影而改写。`approval_routes.py` 和 `evidence_routes.py` 仅适配指定的桥接自有链接（请求摘要、`evidence_ref`、`result_ref`、`artifact_ref`、`next_steps` 及完整的 `bridge/budget_stop` 记录），绝不改写任意原生载荷。`catalog_guidance.py` 和 `catalog_routes.py` 生成符合当前工具集配置的指引，在 `full` 和 `core` 上拒绝 `request_id`，将 `codex_send` 的 `mode: "delegate"` 路由到内部 `codex_delegate`，在 `full` 和 `core` 上将 `codex_evidence`（`view: "result"`、`view: "artifact"` 和 `view: "diff"`）与 `codex_get` 分开路由，仅在 `full` 上路由 `codex_list` `source: "native"` 与 `codex_import`（`core` 工具集不授权原生发现或导入），并路由 `codex_options`（`kind: "models"`、`"skills"` 或 `"capabilities"`）。对于较大的 `codex_options` 发现结果，`tools.py` 中的 `_option_result` 仅在 `models` 和 `skills` 上缩短超过 `256` 个字符的 `description` 字段（返回 `truncated`、最多 `100` 项的 `truncated_fields`、`truncated_fields_more` 和 `original_bytes`）。当完整的可选数据、`capabilities` 或游标仍无法放入 `8 MiB` 响应预算时，会返回 `result_too_large` 并给出安全建议。`result_contracts.py` 定义保留 `result_version`、`ok` 及可恢复错误字段的输出投影。
- `skill_catalog.py` 在 `codex_options` `kind: "skills"` 预检时使用 `register=False` 对照项目边界以及凭据和私有路径边界校验恰好一项 `task_id`、`project_id` 或已有绝对路径 `workdir`，并在实际使用时重新读取项目目录、复核归属方、后端代次和文件身份。它会排除已禁用、存在歧义、空白、不可打印、超长或已脱敏的名称与路径，并在不增加沙箱文件读取根目录的前提下校验原生及全局已启用技能的元数据位置。
- `operation_arguments.py` 将 MCP 和 broker 输入规范化为内部 `request_id` 字段名，使已存指纹和计划节点绑定独立于公开字段名。计算指纹前，它会丢弃从其他分支复制的字面量默认值（含旧版默认值 `confirm_stopped: false` 和 `user_requested: false`），并沿用宽松的线上类型解码，直到 broker 检查完 `operations` 和 `operation_tombstones`。若操作标识已存在于 `operations` 或 `operation_tombstones` 中，回执查找会优先于 `operation_arguments.check` 的严格封闭 Schema 报错执行，使已有回执、冲突、不确定记录和过期标识墓碑继续生效。`legacy_operation_arguments` 仅在重放时用于比较历史指纹而恢复旧版和契约默认值，绝不用于执行。
- 启动工作时只会短暂持有全局锁，用于检查各项限制并记录操作标识。随后调用 Codex 时，每个任务组各用一把锁。中断和回答无需等待这把锁，因此一个项目中耗时较长的调用不会耽误停止另一个项目的工作。
- 在 macOS 和 Linux 上，前端通过 Unix 套接字向 broker 发出请求时，建立连接、发送请求和等待回复共用一个时限（工具调用为 90 秒，内部 `ping` 为 2 秒），关闭连接最多等待 1 秒。broker 读取请求限时 10 秒，发送回复限时 5 秒，关闭连接限时 1 秒。因此，即使客户端卡住，也无法阻塞 `stop` 或关停流程。
- `mcp.py` 和 `mcp_output.py` 将每个 stdio 连接限制为最多 `12` 个在途请求（普通最多 `8` 个，普通加审核/列表最多 `10` 个，含不含 `inputResponses` 的 `codex_prompt_human` 与 `codex_requests`，另有 `2` 个槽位预留给含 `inputResponses` 的 `codex_prompt_human`、`tasks/update`、取消、中断和恢复）。单个与事件循环隔离的有序阻塞写入线程（`mcp-stdout`）最多缓冲 `12` 帧响应和 `64 MiB` 序列化字节（含正在写入的帧），并另设 `256` 个小型协议或错误帧、合计最多 `2 MiB` 的独立保留区（耗尽该保留区会关闭会话）。输出无进展 `5` 秒会中止会话，关闭时提供 `1` 秒 EOF 排空宽限期（两者均非单次调用超时或送达保证）。派发前过载会返回 `frontend_overloaded`（JSON-RPC `-32050`，`retryable: true`，`uncertain: false`）。派发后断连则须检查任务、事件和原始操作，不可直接发起新工作。
- 发往 Codex 的消息有 30 秒的总时限，涵盖等待发送、发送以及等待回复（仅限请求）。如果在写入任何内容之前就已超时，可以重试。写入期间超时则会关闭与 Codex 的共享连接并触发恢复流程，避免一次卡住的写入阻塞其他任务组。
- 预算达到软限制后会触发协作式停止。如果在向 Codex 发出中断之前就失败了，只要任务、回合、Codex 连接和当前生效的停止请求均未改变，broker 就会依次间隔 1、2 和 4 秒重试（总计最多尝试 4 次）。结果不确定的中断会在 `budget_stop.interrupt` 中报告，绝不会自动重发。
- 来自 Codex 的事件会在有容量上限的队列中等待处理（最多 1,024 个事件或 4 MiB）。队列满时，只会丢弃流式进度增量，并在日志中写入 `bridge/event_gap` 标记。如果仅受保护的事件就会超出上限，broker 会断开与 Codex 的连接，活动任务会变为 `needs_resume`。当队列中仍有待处理事件时，`AppServer._dispatch_events` 会在连续处理 `16` 个事件（`EVENT_DISPATCH_BATCH`）或达到 `10 ms`（`EVENT_DISPATCH_SECONDS`）后执行 `await asyncio.sleep(0)` 让出事件循环，使读取任务在持续积压就绪回调的情况下仍能投递 RPC 响应。
- 如果当前版本无法识别 Codex 发来的某条消息，只要安全可行，就会把影响限制在该消息所属的任务内。格式错误的请求会被拒绝，不会授予任何权限。
- 每个工具返回的结果都小于 8 MiB。长列表会分页，大型请求会显示摘要，可按需获取完整内容。
- 数据库带有结构版本号。备份后，升级会在一个事务中完成。如果升级失败，原有状态会保留。
- 每个任务、每个待处理请求各存为一条 JSON 记录。经常查询的字段（Codex 的对话 ID、父任务和根任务、状态、项目）还会存入带索引的列，记录和列在同一个事务中写入。因此，无论历史记录有多长，只需查询一次索引就能找到事件所属的任务。数据库确保每个对话 ID 只能属于一个任务。
- 大段输出只存一份。对于来自日志的输出，产物只保留对日志事件的引用。只有日志中没有的文件内容才会单独存储。broker 每次运行期间，首次读取已保存的产物时会核对完整大小和 SHA-256，后续页面直接读取内存中已校验的副本（嵌套回合的日志产物除外，每次读取都要重新构建并校验）。每次读取都会检查产物所属的任务和来源事件的身份，实时文件则会逐页重新读取并校验。只要还有产物引用某条日志事件，就不能清理这条事件。
- 清理绝不会自动执行。`prune` 只能在 broker 停止后运行，应用清理计划前会再次检查计划。移除操作结果时会留下一个小标记，确保同一个操作标识永远无法让工作再执行一次。游标指向已清理的事件时会得到明确的错误。
- 每次回答请求都会留下决定回执，记录请求、提案的哈希值、决定、时间和答复渠道。渠道由可信适配器（客户端提示框或终端）确定，工具参数不能指定。回执仅供查阅，不能作为日后授权的依据。
- `approvals.py` 将接收和提案更新与受影响请求的 `revision` 及 `proposal_revision` 同步提交。任何 SQLite 事务都不会跨越 `await`，审批路径也绝不获取受理锁或任务组锁。投递在让出执行前先将状态从 `pending` 声明为 `answering`，随后在原生写入锁内的 `before_send` 和 `check_write` 中复核实时信任、提案哈希、请求修订号、执行绑定、`scope_hash` 以及表单哈希与过期时间，在发送前写入决定回执，发送后提交 `answered` 和日志事件。
- `event_processor.py` 在 broker 事件循环上有序应用入站原生消息和断开连接，独立于 `queries.py` 的只读任务列表、请求分页和日志重放。`backend.py`（`AppServer`）负责读取器、事件队列和工作协程，`sessions.py`（`SessionTrust`）在入口处执行屏障校验并撤销权限，`approvals.py` 负责请求接收与提案绑定，`lifecycle.py` 负责回合修订号、占用记录和请求过期，`resources.py` 负责用量统计，`service.py` 作为门面持有实时映射和后台任务。事件分派在使用请求或提案前检查捕获的代次与会话修订号，在子代理发现后重新核验归属（接管逻辑持有自身锁），且不获取受理锁或任务组锁，因此事件可以先于或晚于控制操作的确认到达。子代理发现、队列读取和删除扫描在 SQLite 事务之外执行，每条通知则在单个事务中一并提交逻辑回合、日志条目和投影。回合完成同时处理迟到的确认，并仅清理匹配的审核和提案状态。进度缺口会将证据标为不完整，协议错误会撤销并隔离受影响任务的会话，断连则会先清空会话与实时状态并使 `pending` 和 `answering` 请求过期，再唤醒观察者。
- `execution_results.py` 在核验操作回执与 `acknowledged_turn` 快照时，固定已确认回合在 `turn_results` 中首个非 `inProgress` 修订版本（较旧桥接数据缺失时仅捕获一次）。活跃句柄会保护所绑定回合不被清理，直至按操作者保留策略过期。
- `execution_recovery.py` 通过有界倒序扫描（每次显式扫描最多 5 页、每页 100 条回合头，错误重读同样计入上限）负责已绑定回合的精确回合历史结算，绝不从后续回合推断遗漏的较早回合。它在 broker 内部私有保留限定范围的续查检查点（不作为公开游标）以跨越多次显式 `codex_resume`，只要跨页扫描尚无法排除重复身份或谱系歧义，之前已看到的回合仍会保持未解决状态。它填充 `reconciliation.execution_recovery`（含 `checked`、`unresolved`、`history_has_more`、逐回合结果 `history_window_incomplete` 或 `ambiguous_turn`、`source` 和 `next_steps`），在未结束的 `tasks/get` 上为未解决回合公开 `_meta["codex-local-mcp/recovery"]` 和 `statusMessage`，且仅在再次使用新 `operation_id` 显式调用 `codex_resume` 时继续推进或重新开始扫描（绝不重放）。进度与过程评论绝不会发布为最终文本，因此只含过程评论的实时完成事件或遗漏完成可能产生 `summary_status: "unavailable"`、空 `summary`、`summary_may_be_stale` 和 `evidence_complete: false`，但这并不代表操作失败。不可变的终态记录在重启后仍保持固定，空闲的已恢复任务仅在终态回合账本匹配且其他全部保留保护均已解除后才符合操作者 `prune` 的清理条件。
- `extensions.py` 将 `full` 工具集 `codex_queue` 的 `action: "start"` 固定到恢复期间（含重启后）的首次经核验队列观测，以锚定隐式队首或显式 `queued_id`。它会校验排队图片并拒绝未知或不支持的输入类型（返回 `state_conflict`），在模型校验后即使 ID 未变仍会重新核对完整的选定条目，并在观测到队列、账号或任务变化时于写入前否决过期启动。由于原生 `thread/queue/start` 仅接受线程 ID 和提交 ID 且不带修订号条件，最终读取后未触发通知的外部修改无法被原子排除，因此在 `start` 期间应避免竞争客户端同时操作或重排队列。遇到冲突时须先检查队列、任务历史与先前操作，再用新 `operation_id` 为新获授权的 `queued_id` 发起操作，同时保留精确回执、禁止盲目重放并确保每次观测到的启动仅扣减一次。
- `evidence_pages.py` 在可丢弃的 `evidence_offsets` 表中为大于 16 KiB 的不可变 `turn_results` 记录存储带摘要校验的稀疏 UTF-8 字节偏移量（数据库结构版本仍为 11），读取时通过 SQLite 增量 Blob I/O 获取所需片段。原始 JSON、规范化哈希、数组顺序、结果 ID、保留规则和过期机制仍是权威依据。数据库触发器会在 `INSERT`、`DELETE` 和 `UPDATE` 时使受影响条目失效（包括回滚到 `v0.4.0` 后），索引缺失或损坏时会触发一次经校验的完整重建（含历史未建索引旧行）。
- `protocol_tasks.py` 对执行元数据强制执行 CAS `revision` 校验和终态不可变性（最多 1,024 条记录，每条上限 64 KiB，输入历史最多 128 条，终态保留 24 小时）。仅当终态写入超出 64 KiB 时，才会精简实时输入字段（`item_id`、`form_hash`、`expires_at`、`deny_only`），命名空间维护在单个事务内执行。
- `task_dependencies.py` 在回合投影提交后同步更新内存中的回合生命周期。每次范围核验都会重建完整实时路径（`task_id`、`thread_id`、`turn_id`、`session_id`、`verified_generation` 和信任修订号）并计算 `scope_hash`。
- `forms.py` 在收件箱投影、事件日志或 `raw_requests` 保留数据之前省略不受支持或敏感的提示内容。`approvals.py` 仅存储脱敏后的作用域元数据和警告标记。
- 观察任务无需读取历史记录。每当任务、请求或预留记录发生变化，该任务的计数器都会在同一事务中递增。结果视图通过比较计数器来判断变化。
- 每个错误都带有稳定的错误代码，统一取自 `security.py` 中的 `BridgeError.CODES` 表。broker 会把错误代码和消息一起发给 MCP 适配器，适配器无需从消息文本推断错误类型。

## 原生子代理

调用 `codex_send` 并指定 `mode: "delegate"` 会请求父对话使用 Codex 自带的子代理工具，内部路由到 `codex_delegate` broker 操作以兼容既有回执。公开的 `v0.4-full` 和 `v0.4-core` 启动选项已在 `0.6.0` 退役，内部 `codex_delegate` 路由仍保留用于回执兼容。通过事件或 `codex_subagents` 发现新的子代理时，broker 会沿着父子关系向上追溯，确认能找到由自己管理的任务，并检查子代理的目录是否位于父代理的项目内。随后，broker 会用相同的权限配置恢复子代理，并核验 Codex 的确认消息。子代理有自己的 `task_id`，它的事件和请求都会标明父任务和根任务的 ID。后端重启后，broker 会重新检查已知的子代理并再次订阅它们的事件。

## 为什么选择 Codex app-server

在 Codex 提供的接口中，只有 app-server 协议同时支持有明确类型的双向审批和问答、持久化对话线程、历史记录分页以及原生子代理元数据。我们还评估过以下方案。

| 备选方案 | 未采用的原因 |
|---|---|
| `codex exec --json` / `exec resume` | 适合批处理任务，但没有交互式审批通道 |
| [Codex 官方 SDK](https://learn.chatgpt.com/docs/codex-sdk) | 覆盖 Python 和 TypeScript。直接使用 stdio App Server 协议可避免引入运行时依赖并保持请求转发路径明确，任何替换前均须先测试 SDK 一致性 |
| 共用用户已有的 app-server 守护进程 | 会接管用户可能正在依赖的守护进程，还会暴露它能访问的更多对话线程 |
| 操控终端界面 | 抓取屏幕内容和模拟按键会丢失请求 ID 和决定的类型信息 |
| 旧版 `codex mcp-server` | [上游文档](https://learn.chatgpt.com/docs/mcp-server)已明确说明移除，桥接服务仅使用直连 stdio App Server 协议而不回退到已移除命令 |

上游 [MCP 服务器迁移文档](https://learn.chatgpt.com/docs/mcp-server)还明确指出 App Server 命令仍属实验性质，不支持生产工作负载。`2026-12-29` 经独立核对 GitHub 发布页、npm 与 PyPI，最新稳定版 Codex CLI 为 `0.180.0`（兼容下限 `0.167.0` 不变），最新稳定版 MCP Python SDK 为 `2.4.1`。可选测试套件在独立环境中运行 `1.26.0`（下限）、`1.30.0`（补充）和 `2.4.1` 的真实 SDK 冒烟检查（v2 Tasks 使用测试侧扩展），不增加运行时依赖，也不作任何提供方或计费声明。

`scripts/check_protocol.py` 会对照本机安装的 Codex 生成的 schema 检查请求和响应的结构。测试还会记录桥接服务实际发出的消息，并用相同的方式检查。每次推送、提交拉取请求以及发布前，CI 都会使用已测试的 Codex 版本运行这项检查，并记录所生成的 schema 包的 SHA-256 哈希值。CI 还会每周用最新版 Codex 运行一次检查，这项检查不会阻塞流程。

## 历史兼容性与退役策略

- 操作回执指纹、保留的操作标识及墓碑记录的生命周期长于发现阶段的别名。必须保留旧请求重试时的单一结果语义、参数变更时的冲突报错、结果不确定时的检查流程，以及包括回滚场景在内的过期语义。
- 保留 SQLite 迁移逻辑和全部五条受支持的 MCP 协商路径（`2024-11-05`、`2025-03-26`、`2025-06-18`、`2025-11-25` 和 `2026-07-28`），直到明确调整兼容窗口，并完成历史安装环境测试、允许列表校验、升级与恢复测试以及文档化的迁移说明。
- 在 `sessions.py` 的入口处将原生 `guardian_subagent` 规范化为 `auto_review`。
- 在证明存在等效保护机制之前，保留 Linux 进程与孤儿进程检查（`procscan.py`、`workspace_processes.py`）和 Windows 传输实现（`windows.py`、`platforms.py`）。
- 仅用于展示的别名和未使用的实现细节，在确认引用关系及有意保留的重新导出后，可以单独退役。
- 公开前端工具集 `--tool-profile v0.4-full` 和 `--tool-profile v0.4-core` 仅在 `v0.5.x` 期间受支持，已在 `0.6.0` 退役。已有的 broker 回执、操作键预留、原始绑定内的待处理表单以及任务句柄继续保留在结构版本 `11` 上并各自维持独立生命周期，不受展示层退役影响。句柄仍会过期，不存在授权迁移或变更操作的自动重放，恢复备份会丢失备份之后产生的变更。
- 以上兼容性路径均未设定固定的退役日期。
