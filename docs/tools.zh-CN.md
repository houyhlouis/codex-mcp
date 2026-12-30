# 工具参考

[English](tools.md) | 简体中文 · [返回 README](../README.zh-CN.md) · [使用指南](usage.zh-CN.md)

<!-- release-status:start -->
- 本检出目录包含版本 `0.6.0` 的带日期源码快照（定稿于 `2026-12-30`），GitHub 发布仍待完成。
- 最新 GitHub 发布版为 [`v0.5.0`](https://github.com/houyhlouis/codex-mcp/releases/tag/v0.5.0)，发布于 `2026-12-27`，提交为 `b8c5ae97be146649605d107f898bb7dc01de24ae`。
- `2026-12-30` 查询 PyPI 时，`codex-local-mcp` 项目 JSON 以及 `0.6.0` 和 `0.5.0` 两个版本接口均返回 HTTP `404`，未核验到任何软件包发布。
- `0.6.0` 的 CI 须在精确提交上通过，并包含经人工审阅的 CLI 金丝雀结果。
- 源码定稿时，`0.6.0` 的受控模型路由尚无定论，未运行付费研究。
- 源码定稿时，`0.6.0` 的本地 TDQS 未认证，静态检查本身不构成评分。
- 源码定稿时，`0.6.0` 的 Glama TDQS 仍未验证，评级 `A`（`≥3.8`）且无任何工具为 `C` 或更低的目标尚未达成。`@houyhlouis` 应在发布时、`24/48/72` 小时后以及此后每周检查，未达标时在 `2` 个工作日内启动整改审阅。后续证据请查阅独立的发布记录。
<!-- release-status:end -->

默认的 `full` 工具集公开 `29` 个工具。可选的 `core` 工具集公开 `16` 个重叠工具，其中 `codex_list` 仅接受 `source: "bridge"`。见[工具集配置](#工具集配置)。每次调用都用 JSON 对象传递参数，未知字段会被拒绝。JSON Schema 允许用 `1.0` 这类数值等价的浮点数表示整数，而桥接参数和计划中的整数字段要求使用 `1` 这样的 JSON 整数写法，不能传入 `1.0` 或 `true`。请为分页限制、优先级和其他整数字段使用十进制整数标记，因为带版本的指纹可能依赖精确的 JSON 类型。结果以 JSON 文本返回。在 MCP 2025-06-18 及更新版本中，服务器还会以 `structuredContent` 返回结果，每个工具也都会公布输出 schema。调用失败时会返回稳定的 `code`，见[结果与错误](#结果与错误)。

服务器有意不提供用于执行任意 shell 命令、读取文件、更改配置、登录或退出登录、管理令牌或直接调用 Codex 底层协议的工具。

- [`request_id` 的两种含义](#request_id-的两种含义)
- [结果与错误](#结果与错误)
- [工具集配置](#工具集配置)
- [项目、状态与模型](#项目状态与模型)
- [任务](#任务)
- [进度与历史记录](#进度与历史记录)
- [问题与审批](#问题与审批)
- [设置与子代理](#设置与子代理)
- [对话控制](#对话控制)
- [扩展输入](#扩展输入)
- [任务状态](#任务状态)
- [`codex_respond` 的回答格式](#codex_respond-的回答格式)
- [MCP 2026-07-28 与 Tasks](#mcp-2026-07-28-与-tasks)
- [各项限制](#各项限制)
- [从命令行调用工具](#从命令行调用工具)

## `request_id` 的两种含义

新客户端应只使用以下两个规范标识字段。`tools/list` 对每个工具仅公开适用的规范输入字段名。

| 规范输入字段 | 作用 | 适用工具 |
|---|---|---|
| `operation_id` | 调用方为需要操作标识的状态变更操作指定的防重复标识 | 需要操作标识的状态变更操作（`codex_projects` 的 `select` 和 `create` 为确定性操作，无需标识） |
| `pending_request_id` | 服务器为单个实时问题或审批返回的句柄 | `codex_requests`（`view: "details"`）、`codex_prompt_human`、`codex_respond` |

当前的 `0.6.0` `full` 和 `core` 工具集在工具输入上拒绝 `request_id` 并返回 `invalid_arguments`（`Use operation_id instead of request_id`、`Use pending_request_id instead of request_id`，或在无标识工具上返回 `arguments: unknown field`）。输入字段 `request_id` 仅存在于 `v0.4.0` 和 `v0.5.x` 的旧版迁移工具集（`--tool-profile v0.4-full` 和 `--tool-profile v0.4-core`）中，在标准 `0.6.0` 上一律拒绝（见[迁移固定的 0.4.0 允许列表](#迁移固定的-040-允许列表)）。响应中保留实际返回键，包括 `pending_request_id` 或 `operation_id`，以及 `request_id_kind`（`"operation"` 或 `"pending_request"`）。

请区分以下六个标识。

| 标识 | 范围与含义 |
|---|---|
| MCP `taskId` | MCP 2026-07-28 Tasks 中代表单个回合的句柄 |
| 桥接 `task_id` | 本桥接服务内持久 Codex 对话的句柄（任务记录中的 `id` 字段） |
| `thread_id` | Codex 自己的原生对话 ID |
| `turn_id` | 对话中的一个工作回合 |
| `operation_id` | 调用方为单个需标识的状态变更操作选择的防重复标识 |
| `pending_request_id` | 服务器为单个待处理问题或审批分配的句柄 |

对于普通的成功 `codex_start` 回复，请将返回任务记录中的 `id` 字段作为后续调用的 `task_id`。`server.py call` 输出带有顶层 `id` 的 JSON 对象。`2025-06-18` 及更新的 MCP 版本在 `result.structuredContent.id` 中返回该值，更早的纯文本版本需要把 `result.content[0].text` 解析为 JSON 后再读取 `id`。绝不要使用原始 `result.id` 或 JSON-RPC 的 `id`，也请将 MCP Tasks 的 `taskId` 句柄与它区分开。

**重放、校验与恢复。** 用同一个 `operation_id` 和完全相同的参数重复调用会返回已保存的响应，绝不会再次分派。用同一个标识传入不同参数会被拒绝。如果标识已存在于存储的 `operations` 或 `operation_tombstones` 表中，回执查找会在更严格的新静态校验之前执行，确保原有回执、冲突、不确定记录和过期墓碑记录仍按原样返回。确定的派发前拒绝会将 `uncertain` 设为 `false`。没有部分生效的明确原生拒绝同样将 `uncertain` 设为 `false`，用同一标识原样重试时会保留已知失败结果。发生不确定或部分生效的情况（`uncertain: true`）后，请先检查 `codex_get`、`codex_events` 和 `codex_history` 再行动，切勿盲目重放。仅在安全且参数未变时复用 `operation_id`。已过期的标识仍保持保留状态，新工作需使用新的 `operation_id`。

支持多种操作的工具中，`codex_settings`、`codex_queue`、`codex_terminals`、`codex_goal`、`codex_worktrees` 和 `codex_plans` 仅在执行需要操作标识的状态变更操作时要求 `operation_id`，仅限 `full` 的 `codex_import` 始终要求 `operation_id`。`codex_projects` 的 `select` 和 `create` 行为确定，所有操作均无需操作标识。当前的选择器契约严格校验每种操作，误传其他操作的参数会被拒绝，并收到类似 `codex_queue action=delete: argument prompt does not apply` 的提示。已保存的早期回执在重放时仍保留历史指纹匹配规则。

新调用在参数校验阶段被拒绝时，服务器不会将它记在 `operation_id` 下。这个标识仍未使用，改正参数后可以继续用它调用。如果该标识已在此前的调用中登记，仍会返回已保存的结果、冲突或拒绝信息。

## 结果与错误

每个成功的结果都多出两个字段，即 `"ok": true` 和 `"result_version": 1`。其他字段与早期版本相同。

`ok` 只说明工具调用是否成功。即使 Codex 本轮工作失败，读取任务的调用仍可以成功，此时 `ok` 为 `true`，任务的 `status` 为 `failed`。

调用失败时会返回 `isError: true`，内容如下。

```json
{
  "result_version": 1,
  "ok": false,
  "error": {
    "code": "stale_turn",
    "message": "...",
    "retryable": false,
    "uncertain": false,
    "next_steps": ["Refresh codex_get before controlling the current turn"],
    "ids": {"task_id": "TASK", "expected_turn_id": "TURN"}
  }
}
```

| 字段 | 含义 |
|---|---|
| `code` | 标识失败类型的稳定名称。请根据错误代码决定如何处理，不要依赖消息的措辞 |
| `message` | 供人阅读的说明，措辞可能随版本变化 |
| `retryable` | 仅当重复同一次调用既安全又有可能成功时才为 `true`。`retryable` 独立于 `code` 和 `uncertain` |
| `uncertain` | 结果不确定或可能已部分生效时为 `true`。确定的派发前拒绝和没有部分生效的明确原生拒绝都会将 `uncertain` 设为 `false`。重复使用同一 `operation_id` 只会返回已保存的响应而不会再次分派，因此请先检查并核对状态，再决定是否需要使用新的 `operation_id` |
| `next_steps` | 关于下一步操作的简短建议 |
| `ids` | 这次调用中与错误有关的 ID |

有些错误还带有额外字段，例如 Codex 本身拒绝请求时会加上 `native_code`。在 MCP `2025-11-25` 和 `2026-07-28` 中，已知的 `tools/call` 参数值错误会返回结构化的 `isError: true` 工具结果。旧版协议在前端校验参数值时仍使用 JSON-RPC 错误 `-32602`，并把上述内容放在 `data` 中。工具未知或已隐藏、请求格式错误、已下发的审核状态无效，以及能力协商出错（例如缺少 Tasks 能力，错误代码为 `-32021`），仍属于 JSON-RPC 协议错误。`tasks/*` 请求失败也会返回 JSON-RPC 错误，而已完成的任务结果本身可能包含 `isError: true`。多种版本共存时，请同时处理 `isError: true` 工具结果和 JSON-RPC 错误中的 `data`。

### 错误代码

**调用有误**

| 错误代码 | 含义 | 处理方法 |
|---|---|---|
| `invalid_arguments` | 缺少参数、参数未知、取值超出范围，或参数不适用于所选操作 | 修正调用 |
| `tool_not_in_profile` | 工具存在，但服务器启动时所选的工具集隐藏了它（在向 broker 或 Codex 发送任何内容前就返回 JSON-RPC 错误 `-32602`） | 用 `--tool-profile full`（或不带 `--tool-profile`）重启 MCP 服务器，重新连接客户端并刷新其缓存的工具列表 |
| `invalid_response` | 通过 `codex_respond` 发送的回答不符合请求要求 | 见[回答格式](#codex_respond-的回答格式) |
| `not_found` | 找不到任务、待处理请求或项目 | 用 `codex_list`、`codex_requests` 或 `codex_projects` 刷新 |
| `operation_conflict` | 这个操作标识已用于另一组参数 | 新工作请用新标识 |
| `user_request_required` | 尝试更改目标时没有传入 `user_requested: true` | 仅在用户要求时更改目标 |
| `mcp_version_unsupported` | 请求指定了服务器不支持的 MCP 版本（仅限 MCP 2026-07-28） | 从 `server/discover` 列出的版本中选择 |
| `mcp_capability_required` | 请求需要客户端未声明的能力，例如 Tasks 或表单（仅限 MCP 2026-07-28） | 在该请求中声明所需能力，或使用常规工具 |
| `unsupported_task_operation` | 使用了 get、update 和 cancel 之外的 Tasks 方法 | 使用这三种方法之一 |
| `result_too_large` | 所请求的一页内容过大，无法在单个结果中返回 | 减小每页请求的数据量 |
| `frontend_overloaded` | MCP 前端因连接并发或输出队列已满而在派发前拒绝了请求（JSON-RPC `-32050`，`retryable: true`，`uncertain: false`） | 先读取待接收回复或取消多余轮询，适用时再原样重复带操作键的调用。见[前端流控](#前端流控) |
| `artifact_not_found` | 找不到产物，或产物属于其他任务 | 用 `view: "result"` 重新读取引用 |
| `artifact_too_large` | 内容超过 32 MiB，服务器未采集 | 记录中会注明这一点，无需重试 |

**任务尚不具备执行此操作的条件**

| 错误代码 | 含义 | 处理方法 |
|---|---|---|
| `state_conflict` | 任务当前的状态不允许执行此操作 | 用 `codex_get` 读取任务 |
| `stale_turn` | `expected_turn_id` 与当前运行的回合不符 | 用 `codex_get` 刷新 |
| `stale_request` | 待处理请求已获答复、已过期，或有人正在答复 | 用 `codex_requests` 刷新 |
| `stale_proposal` | 缺少 `proposal_hash`，或它与当前文件修改不匹配 | 审核当前请求并发送其哈希值 |
| `decision_mismatch` | 结构化回答与问题、给出的选项或引用的证据不匹配 | 重新读取请求，使用其中的 `id`、`context_hash` 和选项 |
| `decision_expired` | 结构化问题或委派约定已超过截止时间 | 用纯文本回答，或用新标识发起新的委派 |
| `human_review_required` | 此请求只能由人工批准 | 使用 `codex_prompt_human` 或 `server.py review` |
| `person_review_required` | 包含隐藏值的文件修改只能由人工批准，即使启用了 `approval_relay` 也一样 | 使用 `codex_prompt_human` 或 `server.py review`，并阅读警告 |
| `workspace_busy` | 其他任务仍占用项目，或已达到 `max_tasks` 上限 | 见[项目为何一直被占用](#项目为何一直被占用) |
| `workspace_read_unavailable` | 服务器无法检查项目中还有哪些工作在运行，因此保留了项目占用 | 调用 `codex_resume`，并使用经过测试的 Codex 版本 |
| `scope_unverified` | 服务器无法确认对话属于这个项目，或当前活跃回合的设置来源尚未确认 | 先用 `codex_get` 检查已核验任务，对运行中的工作查看 `effective.turn_verified`，作用域未核验时调用 `codex_resume` 并查看 `codex_history`，并按[设置与子代理](#设置与子代理)中的纠正指引处理，切勿盲目重试或推定权限 |
| `artifact_version_mismatch` | 文件或保存的内容已与引用不符 | 读取当前结果，不要使用旧内容 |

**旧数据已清理**

| 错误代码 | 含义 | 处理方法 |
|---|---|---|
| `cursor_expired` | 游标指向已删除的事件或请求 | 从 `resume_after` 继续。对于待处理请求，请去掉游标重新开始 |
| `operation_expired` | 此操作标识下保存的结果已删除。该标识仍被锁定，操作不会再次执行 | 检查任务，新工作请用新标识 |
| `result_expired` | 这个回合的记录已删除 | 使用 `codex_history`。不要在记录缺失时认定信息完整 |

**操作结果未知**（`uncertain` 为 `true`）

| 错误代码 | 含义 | 处理方法 |
|---|---|---|
| `operation_uncertain` | 无法确定此前使用该标识的尝试是否已生效 | 用 `codex_get` 和 `codex_events` 检查。如果还需继续工作，请用新标识 |
| `native_timeout` | 向 Codex 发送消息或等待其回复超过了 30 秒上限（尚未发送任何内容时为 `uncertain: false`，否则为 `uncertain: true`），或 broker 的回复未及时到达（始终为 `uncertain: true`） | 见[与 Codex 通信超时](#与-codex-通信超时)和[与 broker 通信超时](#与-broker-通信超时)。只读工具仍可重试 |
| `transport_unavailable` | 与 broker 或 Codex 的连接中断，或发往 broker 的请求在发送前超时（如果没有任何内容到达 broker，则为 `uncertain: false`、`retryable: true`） | 重新连接。如果 `uncertain: true`，请在重试前检查任务。如果 Codex 已断开连接，随后调用 `codex_resume`。见[与 broker 通信超时](#与-broker-通信超时) |
| `native_protocol_incompatible` | 当前版本无法安全处理 Codex 发来的消息，或回复格式不符合预期（例如 `thread/read` 的回复在执行 `codex_resume` 期间格式不符）。任务将继续占用文件夹，直至后续检查成功 | 查看 `codex_status` 和 `codex_history`，然后重试 `codex_resume`，为 `operation_id` 指定新值 |
| `internal_error` | 服务器内部发生意外错误 | 重复任何操作前请先检查任务，并查看 `broker.log` |

**Codex 拒绝请求或缺少某项功能**

| 错误代码 | 含义 | 处理方法 |
|---|---|---|
| `native_rejected` | Codex 拒绝了请求。`native_code` 中有它的错误编号 | 阅读错误消息并查看任务 |
| `optional_native_capability_unavailable` | 已安装的 Codex 不提供这项功能 | 改用其他控制方式，或更新 Codex |

**安装与已存数据**

| 错误代码 | 含义 | 处理方法 |
|---|---|---|
| `broker_identity_mismatch` | 启动当前 broker 时使用的版本、设置或实际生效的 Codex 主目录（`CODEX_HOME`）不同（`retryable: false`、`uncertain: false`，在运行任何工具前就会拒绝调用） | 运行 `server.py stop`，带上相同的 `--config`，然后重试。每个 Codex 主目录都应使用单独的 `state_dir`（见[配置](configuration.zh-CN.md#codex-主目录与状态文件夹)） |
| `broker_identity_unchecked` | 运行中的 broker 版本太旧，无法报告其启动方式 | 用启动它的版本停止它 |
| `state_newer_schema` | 数据库由更新版本写入 | 使用更新版本。本次未做任何更改 |
| `state_migration_failed` | 数据库升级失败，旧数据完好无损 | 保留状态文件夹及其备份，并报告问题 |
| `state_invalid` | 保存的数据未通过一致性检查 | 保留状态文件夹，见[故障排除](troubleshooting.zh-CN.md) |
| `duplicate_thread_id` | 两个已保存的任务对应同一个 Codex 对话 | 保留状态文件夹并报告问题 |
| `incident_preview_mismatch` | 要求 `incident-export` 写入文件，但数据在预览后发生了变化，或缺少确认信息 | 重新预览并确认新的 `preview_id` |
| `maintenance_busy` | 启动 `prune` 时仍有 broker 在运行 | 用相同的 `--config` 停止 broker，然后重试 |
| `prune_plan_limit` | 等待执行的清理计划过多（32 个计划或 16 MiB） | 应用一个计划，或等待一小时，让旧计划过期 |
| `backup_destination_exists` | 为 `backup --destination` 指定的文件已存在 | 选择新文件名。现有文件未被改动 |
| `prune_plan_invalid` | 清理计划未知、已超过一小时、已应用，或数据在生成计划后发生了变化 | 生成新计划 |
| `maintenance_failed` | 清理失败。`applied` 表示是否有内容被删除 | 保留状态文件夹，并生成新计划 |
| `bridge_error` | 其他任何拒绝情况 | 阅读错误消息 |

#### 与 Codex 通信超时

每个发往 Codex 的请求都有 30 秒的总时限，涵盖等待发送、发送和等待回答三个阶段。对 Codex 自己发起的请求作答（例如发送审批决定）或发送其他消息时，发送时限同样是 30 秒。没有单独的设置项或工具参数可以调整时限。以下三种情况都会返回 `native_timeout`。

| 超时发生的时机 | 消息 | 含义 |
|---|---|---|
| 尚未发送任何内容 | `Codex native message timed out before it was sent` | 没有任何内容到达 Codex。错误详情为 `retryable: true`、`uncertain: false`、`next_steps: ["Refresh task or request state before retrying"]`。如果审批答复未能发出，请求仍为 `pending`，请重新回答（会再次检查权限和 `proposal_hash`） |
| 正在发送 | `Codex native write timed out. The outcome is uncertain.` | 无法确定 Codex 是否收到消息（`uncertain: true`）。服务器会关闭与 Codex 的连接，并按断线后的流程恢复。原先正在运行的任务需要调用 `codex_resume`。所有使用该连接的任务都会受到影响，服务器绝不会自动重复操作。处于这种状态的审批答复会过期，调用 `codex_get` 并指定 `view: "permissions"` 会看到 `decision_receipts[].delivery: "uncertain"` |
| 发送完毕，正在等待回答 | `Codex {method} response timed out; action outcome may be uncertain. Do not blindly retry`（实际消息中会填入方法名） | 与 0.2.3 版相同。错误详情为 `uncertain: true`、`next_steps: ["Inspect codex_get and codex_history; do not blindly retry"]`。连接保持打开，其他请求继续处理，迟到的回答会被忽略 |

只读工具仍和以前一样可以重试。发送或等待期间如果连接失败或发生变化，仍按原有规则报告 `transport_unavailable` 错误（例如 `Codex connection failed during native write` 或 `Codex connection changed during native write`）。

#### 与 broker 通信超时

在 macOS 和 Linux 上，MCP 前端通过私有 Unix 套接字与 broker 通信（Windows 仍使用命名管道，行为不变）。建立连接、发送请求和等待回复共用一个时限，工具调用为 90 秒，内部 `ping` 为 2 秒。关闭连接最多等待 1 秒，随后强制断开。在 broker 一端，读取请求限时 10 秒，发送回复限时 5 秒，关闭连接限时 1 秒。因此，即使客户端停止读取回复，也无法阻塞 `stop` 或关停流程。

客户端放弃等待后，broker 已接受的工作会继续运行。使用相同的 `operation_id` 重复同一次调用会返回已保存的结果，工作不会执行两次。

| 超时发生的时机 | 错误代码与消息 | 含义 |
|---|---|---|
| 请求尚未发出 | `transport_unavailable`，`Broker request timed out before it was sent` | 没有任何内容到达 broker。错误详情为 `retryable: true`、`uncertain: false`、`next_steps: ["Reconnect and retry the same request"]` |
| 正在等待 broker 回复 | `native_timeout`，`Timed out waiting for the broker reply. Inspect task state before retrying.` | 请求可能已经执行（`uncertain: true`）。对于会改变状态的工具，`retryable` 为 `false`，对于只读工具则为 `true`。重复调用前请先检查任务（`codex_get`、`codex_events`），也可以用相同的 `operation_id` 重复调用，取回已保存的结果 |
| broker 断开连接或回复被截断 | `transport_unavailable`，`Broker disconnected; reconnect and inspect task state before retrying` | 涵盖连接中断和回复在传输完成前被截断两种情况 |

通过 MCP 表单进行人工审核时（调用 `codex_prompt_human` 并传入 `pending_request_id`），如果人工决定提交后 broker 的回复丢失，调用会失败并报告上述 broker 超时，此时结果不确定。只有审核者在 300 秒内未答复表单时，才会返回 `Review timed out; no approval was sent`（没有发出任何内容）。使用 MCP 2026-07-28 的任务句柄时，等待 broker 回复超时会带上错误代码 `native_timeout`（JSON-RPC 错误代码仍为 `-32603`）。

派发请求之前的启动或连接超时会设置 `uncertain: false` 和 `retryable: true`（访问 broker 出错时为 `retryable: false`），重新连接后可以重试。对于已发出但结果不确定的写入操作和答复，必须先检查状态才能安全地重试。调用 `codex_prompt_human` 或 `codex_respond` 时，如果 `tools/call` 的回复丢失，错误中会带上 `pending_request_id`，方便调用方检查对应请求是否仍待处理。若丢失的是 `tasks/update` 的回复，错误中会带上 `mcp_task_id`。

#### 前端流控

每个 stdio 连接都会强制执行固定的准入上限与输出边界，防止积压的轮询或缓慢的客户端读取阻塞紧急输入、取消、中断和恢复操作。

- **单连接并发上限。** 总计最多 `12` 个在途请求。普通请求最多 `8` 个，普通请求加上审核与列表请求（不含 `inputResponses` 的 `codex_prompt_human` 以及 `codex_requests`）合计最多 `10` 个，预留 `2` 个槽位专门用于紧急操作（`tasks/update`、`tasks/cancel`、`codex_respond`、`codex_interrupt`、`codex_resume`、包含 `inputResponses` 的 `codex_prompt_human`，以及 `action: "cancel"` 的 `codex_plans`）。
- **派发前过载（`frontend_overloaded`）。** 达到准入上限或普通请求遇到输出队列已满时，前端会在派发前以 JSON-RPC `-32050`（`MCP frontend is busy. This request was not dispatched.`）、`retryable: true` 和 `uncertain: false` 拒绝该请求。请先读取待接收回复或取消多余轮询（`notifications/cancelled`），适用时再原样重复带操作键的调用。
- **派发后断连。** 派发后丢失 stdio 连接与 `frontend_overloaded` 不同。请先检查任务状态、事件（`codex_get`、`codex_events`、`codex_history`）以及原始操作的结果，再决定下一步操作。切勿仅因连接关闭就发起新的执行。
- **有序写入线程与输出上限。** 单个与事件循环隔离的阻塞写入线程（`mcp-stdout`）按 FIFO 顺序写出响应帧。响应队列最多容纳 `12` 帧和 `64 MiB` 序列化字节（含正在写入的那一帧）。独立的拒收保留区最多容纳 `256` 个小型协议或错误帧（合计 `2 MiB`），耗尽该保留区会关闭会话。
- **停顿与 EOF 计时。** 输出连续 `5` 秒无写入进展会中止会话，关闭时提供 `1` 秒的 EOF 排空宽限期。这两个计时器均属于连接保护机制，既非单次调用超时，也无法保证消息已送达。

为避免饱和，请保持客户端持续读取 stdout、及时取消已过时的轮询、避免在单个连接上堆叠过多并发普通调用或等待中的人工审核表单，并在同时监控多个任务时优先使用 `view: "compact"` 或 `view: "outcome"`。

#### 提前拒绝参数冲突的调用

对于下列参数冲突或缺失的情况，桥接服务会在受理请求、启动新的原生工作或记录新回执之前拒绝调用。对于需要操作标识的调用，若标识已存在于存储的 `operations` 或 `operation_tombstones` 中，回执查找会在更严格的新静态校验之前执行，确保原有回执、冲突、不确定记录和过期墓碑记录仍按原样返回。

| 参数组合 | 错误代码 | 消息 |
|---|---|---|
| `codex_start`、`codex_list`（`source: "native"`）或 `codex_import` 同时传入 `workdir` 和 `project_id`，或两者都没传 | `invalid_arguments` | `Supply exactly one existing workdir or selected project_id` |
| `codex_import` 没有传入 `confirm_stopped: true` | `invalid_arguments` | `Confirm that this conversation is stopped in other Codex clients before importing it` |
| `codex_send` 使用 `mode: "steer"` 时没有传入 `expected_turn_id` | `stale_turn` | `Steering requires the current active expected_turn_id` |
| `codex_send` 使用 `mode: "steer"` 时传入 `model`、`effort` 或 `output_schema`（包括 `{}`） | `state_conflict` | `Change model/effort on a follow-up turn, not during steering` |
| `codex_send` 使用 `mode: "follow_up"` 时传入 `expected_turn_id` | `invalid_arguments` | `codex_send mode=follow_up: argument expected_turn_id does not apply` |
| `codex_send` 使用 `mode: "delegate"` 时传入 `model`、`effort`、`output_schema`、`images`、`context_files` 或 `skills` | `invalid_arguments` | `codex_send mode=delegate: argument <field> does not apply` |
| 在 `full` 或 `core` 的工具输入中传入 `request_id` | `invalid_arguments` | `Use operation_id instead of request_id` / `Use pending_request_id instead of request_id` / `arguments: unknown field` |
| `codex_events` 使用 `view: "outcome"` 时传入 `after`、`event_seq` 或 `event_offset`（即使值为 `0`） | `invalid_arguments` | `For codex_events view=outcome omit after, event_seq and event_offset, even when zero. Reuse per-task tokens in cursors.`（含 `details.omit_fields`） |
| `codex_events` 使用 `view: "outcome"` 时同时传入 `task_id` 和 `task_ids` | `invalid_arguments` | `Use task_id or between 1 and 50 task_ids for outcome observation` |
| `codex_events` 使用 `view: "outcome"` 时传入 `tasks_offset` | `invalid_arguments` | `arguments: unknown field tasks_offset` |
| `codex_events` 使用 `view: "outcome"` 时，`cursors` 中包含未选中的任务 | `invalid_arguments` | `Outcome cursors must name only the selected task_ids` |
| 向 `codex_list` 传入 `offset` | `invalid_arguments` | `arguments: unknown field offset` |
| 向 `codex_subagents` 传入 `offset` | `invalid_arguments` | `arguments: unknown field offset` |
| `codex_evidence` 缺少 `view` | `invalid_arguments` | `codex_evidence: argument view is required` |
| `codex_evidence` 使用 `view: "result"` 时 `limit` 大于 200，或使用 `view: "artifact"` 时 `limit` 大于 262144 | `invalid_arguments` | `arguments.limit: number outside bounds` |
| `codex_evidence` 使用 `view: "artifact"` 时缺少 `artifact_id` | `invalid_arguments` | `codex_evidence view=artifact: argument artifact_id is required` |
| `codex_evidence` 使用 `view: "diff"` 时传入 `offset` | `invalid_arguments` | `codex_evidence view=diff: argument offset does not apply` |
| `codex_get` 使用 `view: "permissions"` 时，`limit` 大于 200 | `invalid_arguments` | `Permission receipt limit must be between 1 and 200` |
| `codex_review` 的目标为 `baseBranch`、`commit` 或 `custom`，却缺少相应的 `branch`、`commit` 或 `instructions` | `invalid_arguments` | `Base branch is required` / `Commit is required` / `Review instructions are required` |
| `codex_review` 使用新的 `operation_id`，同时传入属于其他 `target` 的字段 | `invalid_arguments` | `codex_review target=<target>: argument <field> does not apply` |
| `codex_queue` 的 `action: "reorder"` 操作中，`ordered_ids` 为空或含有重复 ID | `invalid_arguments` | `Provide a nonempty list of unique ordered_ids` |

这类新调用在校验参数时就被拒绝，因此不会记在它的 `operation_id` 下。修正后可以复用该标识。标准公开 Schema 仅公布当前分支适用的默认值，并拒绝其他分支的显式字段（即使取值等于默认值）。如果该标识已在此前的调用中登记，仍会返回已保存的结果、冲突或拒绝信息。如果一次调用存在多个问题，与任务不存在等后续检查发现的错误相比，上述参数错误可能会优先报告。

## 工具集配置

`serve` 和 `call` 接受可选参数 `--tool-profile {full,core}`，用法为 `python3 server.py [--config FILE] serve [--tool-profile {full,core}]` 或 `python3 server.py [--config FILE] call [--tool-profile {full,core}] TOOL --args JSON`（以软件包方式安装时同样支持 `codex-local-mcp`）。默认值为 `full`。命令行会拒绝无效值，并以退出码 2 退出。其他命令（`review`、`doctor`、`status`、`stop` 等）不接受 `--tool-profile`。

由于缺少改变路由所需的合格模型证据，版本 `0.6.0` 采用低迁移成本方案。完整的 `29` 工具 `full` 默认配置与 `16` 工具可选 `core` 配置保持不变，保留 `v0.5.0` 的标准操作名称、选择器及默认值（含 `follow_up` 和 `refresh`）。此前提出的 `29`/`17` 拆分与重命名方案仅属于开发实验，生产版不包含独立的等待工具，不作独立的获取操作合并，也不放宽授权范围。公开的 `--tool-profile v0.4-full` 和 `--tool-profile v0.4-core` 启动选项（`serve` 与 `call`）以及旧版工具拼写仅适用于 `v0.5.x`，并已在 `0.6.0` 退役。标准公开输入使用 `operation_id` 标识需要操作键的状态变更操作，使用 `pending_request_id` 标识实时请求，并拒绝旧名 `request_id`。已存回执、历史、墓碑记录、固定标识、任务、排队条目和部分审核均完整保留在存储结构 `11` 上，不会自动重放，也不迁移用户同意状态。过期或未核验的表单须经全新的人工审核。

已有配置和新配置的默认值都保持为 `full`。`core` 工具集**可选，暂不推荐设为默认**，因为尚未通过正式的实测对比（探索性的首步操作试点记录见[开发指南](development.zh-CN.md#2026-12-25-第-6-阶段有序接口对比)）。

要让客户端使用 `core`，请将 `"--tool-profile", "core"` 添加到 `"serve"` 之后，两者在 `args` 列表中应前后相邻，配置项的其余内容保持不变（例如 Windows 上的 `"-3"` 和 WSL 的 `"python3"`）。Claude Code 可运行 `claude mcp add --transport stdio --scope user codex -- python3 "$PWD/server.py" serve --tool-profile core`。省略该选项或指定 `--tool-profile full` 时，服务器公开默认的 `29` 个工具。

- **`full`（默认）** 列出全部 `29` 个工具。
- **`core`** 按顺序列出 `16` 个工具，包含全部 `codex_options` 类型（`models`、`skills`、`capabilities`）以及 `codex_status` 的 `health`/`limits`。共享工具名中仅有一处不同，`core` 上的 `codex_list` 只接受 `source: "bridge"`（`source: "native"` 仅限 `full`）。
  `codex_status`、`codex_projects`、`codex_options`、`codex_start`、`codex_list`、`codex_get`、`codex_events`、`codex_send`、`codex_resume`、`codex_interrupt`、`codex_history`、`codex_requests`、`codex_respond`、`codex_prompt_human`、`codex_subagents`、`codex_evidence`。
- **仅在 `full` 中提供（`13` 个工具）**
  `codex_plans`、`codex_worktrees`、`codex_settings`、`codex_fork`、`codex_organize`、`codex_delete`、`codex_compact`、`codex_revert`、`codex_queue`、`codex_review`、`codex_terminals`、`codex_goal`、`codex_import`。

### 迁移固定的 0.4.0 允许列表

公开的 `--tool-profile v0.4-full`（`34` 个工具）和 `--tool-profile v0.4-core`（`17` 个工具）启动选项及旧版工具拼写仅存在于标记的 `v0.5.x` 检出中（`v0.5.0` 对应提交 `b8c5ae97be146649605d107f898bb7dc01de24ae`），已在 `0.6.0` 退役并被当前检出拒绝。仍停留在 `v0.4.0`（`55498873463dc6eb97123da183c8c443ac9b612a`）的操作者必须先排空旧会话并经由 `v0.5.x` 迁移，再升级至 `0.6.0`。

| `0.4.0` 路由与范围 | `0.5.x` 过渡 / 标准路由 | `0.6.0` 标准路由与范围 |
|---|---|---|
| `codex_delegate`（`full`、`core`） | 仅 `v0.4-full`/`v0.4-core`，或标准 `codex_send`（`mode: "delegate"`） | `codex_send`（`mode: "delegate"`）（`full`、`core`） |
| `codex_usage`（`full`） | 仅 `v0.4-full`，或标准 `codex_status`（`view: "limits"`） | `codex_status`（`view: "limits"`）（`full`、`core`） |
| `codex_models`（`full`、`core`） | 仅 `v0.4-full`/`v0.4-core`，或标准 `codex_options`（`kind: "models"`） | `codex_options`（`kind: "models"`）（`full`、`core`） |
| `codex_skills`（`full`） | 仅 `v0.4-full`，或标准 `codex_options`（`kind: "skills"`） | `codex_options`（`kind: "skills"`，在 `task_id`、`project_id` 或 `workdir` 中恰好传一项）（`full`、`core`） |
| `codex_capabilities`（`full`） | 仅 `v0.4-full`，或标准 `codex_options`（`kind: "capabilities"`） | `codex_options`（`kind: "capabilities"`，`task_id`）（`full`、`core`） |
| `codex_sessions`（`action: "list"`）（`full`） | 仅 `v0.4-full`，或标准 `codex_list`（`source: "native"`） | `codex_list`（`source: "native"`）（仅 `full`） |
| `codex_sessions`（`action: "import"`）（`full`） | 仅 `v0.4-full`，或标准 `codex_import` | `codex_import`（`confirm_stopped: true`、`operation_id`）（仅 `full`） |
| `codex_get`（`view: "result"` 或 `"artifact"`）（`full`、`core`） | 仅 `v0.4-full`/`v0.4-core`，或标准 `codex_evidence` | `codex_evidence`（`view: "result"` 或 `"artifact"`）（`full`、`core`） |
| `codex_diff`（`full`、`core`） | 仅 `v0.4-full`/`v0.4-core`，或标准 `codex_evidence`（`view: "diff"`） | `codex_evidence`（`view: "diff"`，不传 `offset`）（`full`、`core`） |
| `codex_review_request`（`mode: "details"`，或传入含 `0` 的任意 `offset`）（`full`、`core`） | 仅 `v0.4-full`/`v0.4-core`，或标准 `codex_requests`（`view: "details"`） | `codex_requests`（`view: "details"` 和 `pending_request_id`，省略 `offset` 仍为被动读取）（`full`、`core`） |
| `codex_review_request`（`mode: "prompt"` 且不传 `offset`，或两者皆省）（`full`、`core`） | 仅 `v0.4-full`/`v0.4-core`，或标准 `codex_prompt_human` | `codex_prompt_human`（仅传 `pending_request_id`）（`full`、`core`） |
| `codex_rename`（`full`） | 仅 `v0.4-full`，或标准 `codex_organize`（`action: "rename"`） | `codex_organize`（`action: "rename"` 和 `name`）（仅 `full`） |
| `codex_archive`（`action: "archive"` 或省略）（`full`） | 仅 `v0.4-full`，或标准 `codex_organize`（`action: "archive"`） | `codex_organize`（必填 `action: "archive"`）（仅 `full`） |
| `codex_archive`（`action: "unarchive"`）（`full`） | 仅 `v0.4-full`，或标准 `codex_organize`（`action: "restore"`） | `codex_organize`（必填 `action: "restore"`）（仅 `full`） |
| `codex_status`（无 `view`）（`full`、`core`） | `v0.4-full`/`v0.4-core`，或标准默认 `view: "health"` | `codex_status`（默认 `view: "health"`）（`full`、`core`） |
| `codex_requests`（无 `view`）（`full`、`core`） | `v0.4-full`/`v0.4-core`，或标准默认 `view: "list"` | `codex_requests`（默认 `view: "list"`）（`full`、`core`） |
| `codex_list`（`offset`、`next_offset`，无 `source`）（`full`、`core`） | `v0.4-full`/`v0.4-core` 数值扫描，或标准 `source: "bridge"` 配 `cursor` | `codex_list`（默认 `source: "bridge"`，`cursor` / `next_cursor`）（`full`、`core`） |
| `codex_subagents`（两阶段 `refresh: true` 配 `cursor`，再 `refresh: false` 配 `offset`）（`full`、`core`） | `v0.4-full`/`v0.4-core` 两阶段扫描，或标准单一 `cursor` | `codex_subagents` 单一 `cursor` / `nextCursor` 序列（`full`、`core`） |
| `codex_events` 全局 `view: "outcome"`（`tasks_offset`、`tasks_next_offset`）（`full`、`core`） | `v0.4-full`/`v0.4-core` 数值偏移，或标准 `tasks_cursor` | `codex_events` 全局 `view: "outcome"`（`tasks_cursor`、`tasks_next_cursor`）（`full`、`core`） |

上表已覆盖从 `0.4.0` 经 `0.5.x` 迁往 `0.6.0` 的全部重命名、合并、拆分或调整分页方式的路由。其余 `v0.4.0` 工具名在 `0.5.x` 与 `0.6.0` 中均保持不变，合计覆盖全部 `34` 个历史 `v0.4.0` 工具。

- **共享保留工具名（`full` 和 `core`）。** 项目与任务生命周期使用 `codex_projects`、`codex_start`、`codex_resume` 和 `codex_interrupt`。历史记录与请求应答使用 `codex_history` 和 `codex_respond`。
- **仅限 `full` 的保留工具名。** 计划、工作树与设置使用 `codex_plans`、`codex_worktrees` 和 `codex_settings`。对话控制使用 `codex_fork`、`codex_delete`、`codex_compact` 和 `codex_revert`。队列、审查、终端与目标使用 `codex_queue`、`codex_review`、`codex_terminals` 和 `codex_goal`。
- **标准选择参数补充。** `v0.4.0` 历史描述符中 `codex_status` 和 `codex_requests` 没有 `view`，`codex_list` 没有 `source`，`codex_send` 没有 `mode: "delegate"`。
- **兼容的非扫描偏移量。** `event_offset`、`subagents_offset`、`claims_offset`、`permissions` 的 `offset`、`codex_projects` 的 `offset`、`codex_evidence` 的 `offset`、`codex_requests` `details` 的 `offset`、`codex_worktrees` `inspect` 的 `offset` 以及 `codex_plans` `list` 的 `offset` 继续可用。
- **离线允许列表预览（[`scripts/migration_preview.py`](../scripts/migration_preview.py)）。** 运行 `python scripts/migration_preview.py --check` 校验 [`scripts/migration-v0.6.0.json`](../scripts/migration-v0.6.0.json)，确认覆盖 `0.4.0` 的 `71` 个 `full` 和 `31` 个 `core` 选项、`0.5.0` 的 `71` 个 `full` 和 `33` 个 `core` 选项，且 `grants` 为空数组（`[]`）。运行 `python scripts/migration_preview.py --config PATH` 读取预览 JSON（支持 `0.4.0` `full`/`core` 或 `0.5.0` `full`/`core`/`v0.4-full`/`v0.4-core`）。输入 `{"version":"0.5.0","profile":"core","allowlist":["codex_send"]}` 会映射全部三个未变更的发送选择器，因此 `requires_reauthorization` 为 `false`。较窄的条目 `{"name":"codex_send","selector":{"mode":"steer"}}` 会将 `requires_reauthorization` 设为 `true` 并在 `additional_selectors_by_name` 中列出同名兄弟选择器，因此若客户端无法强制执行按选择器限制，则须经过更严格的显式重新授权后才能放行更宽泛的工具名。脚本仅读取本地文件并输出 JSON，不修改任何客户端、不启动 broker、不执行调用，每次预览均须操作者审阅（`requires_review` 为 `true`）且不授予任何权限（`grants` 始终为 `[]`）。禁止复制更宽泛的权限或转移既有同意，因为合并后的名称可能暴露原授权从未覆盖的操作，且一次性审核决定仅绑定到当时展示给审核人的精确实时请求与提案。与 `operations` 中保留回执匹配的完全相同重试仍会按历史指纹（仅归档的 `0.4` 拼写接受 `request_id`）返回原有回执或冲突而不会重放，而 `operation_tombstones` 中的墓碑会以 `operation_expired` 拒绝重试且不重放，绝不会再次执行工作。
- **`codex_options` `kind: "models"` 作用域扩展（`0.5.0` → `0.6.0`，`full` 和 `core`）。** 在 `0.5.0` 中，`full` 和 `core` 上的 `codex_options` `kind: "models"` 仅接受 `cursor` 和 `limit`，而 `0.6.0` 还允许在该选择器上传入 `task_id` 以查看已保存任务所用的不同提供方。离线预览现会针对整名授权和仅限 `models` 的选择器同时标记此作用域，要求审阅并重新授权。若要保留此前获批的仅限 broker 默认提供方的限制，请省略 `task_id` 并在客户端强制执行该限制，因为仅靠工具名或选择器已无法限制它。批准此前允许的默认项不会授予新的提供方访问权限，预览脚本也不会自动应用任何更改或授予任何权限。
- **仅限 `v0.5.x` 的历史命令。** 传入 `--tool-profile v0.4-full` 或 `--tool-profile v0.4-core` 的命令仅适用于标记的 `v0.5.0` 检出（`b8c5ae97be146649605d107f898bb7dc01de24ae`），当前的 `0.6.0` 检出会拒绝这两个选项。

**不可逆影响、不可迁移状态与回滚。**

- 不存在用户同意状态迁移。过期或未核验的表单须经全新的人工审核，一次性审批与表单绝不会重放。
- 将历史 `v0.4-full` `codex_sessions` 导入（`action: "import"`）迁移至 `codex_import` 时，即使看似仅涉及选择器变更，也必须就新增可用的访问权限和审核方选择执行显式作用域审阅。
- 旧版 `v0.4` 客户端的带键重试须保持相同的逻辑操作、标识以及全部适用参数，仅移除已知会被忽略的旧兄弟分支默认值（例如 `codex_queue` `action: "add"` 上的 `limit` `50`），并按文档完成提示与分页字段重命名。切勿重试已变更或结果不确定的工作，务必先检查状态。
- 现有回执、历史、墓碑记录、固定标识、任务、排队条目和部分审核继续保留在存储结构 `11` 上，已存的 `operations` 与 `operation_tombstones` 在原样重试时保留历史指纹匹配。结果不确定的投递绝不会自动重放。
- 回滚时须使用与原始备份匹配的旧版二进制文件和原配置恢复经校验的原始备份。切勿假设旧版读取器可以打开新版状态，恢复备份也会丢失备份之后产生的所有变更。

**操作者升级检查清单（`0.5.x` → `0.6.0`，以及 `0.4.0` → `0.5.x` → `0.6.0`）。**

1. 先准备一份独立的已审核 `0.6.0` 检出或源码副本，在其中针对独立的 JSON 允许列表运行 `python scripts/migration_preview.py --config PATH`（`0.5.0` 和 `0.4.0` 不包含该脚本）且不修改在线状态，然后暂停新任务受理。`--check` 仅校验随附的发布清单，绝不校验操作者的允许列表。
2. 停机前处理活跃审核或记录其待处理请求 ID。
3. 回到原始安装目录并使用其原有配置，保存经核验的私有备份（`python3 server.py --config FILE backup --json`，确认 `integrity_check` 为 `ok`），并在替换文件前使用原有 `--config` 停止原 broker。
4. 若当前仍为 `0.4.0`，先排空旧会话并经由标记的 `v0.5.0` 检出迁移，再升级到 `0.6.0`。
5. 替换为 `0.6.0` 文件，仅使用标准 `--tool-profile full` 或 `--tool-profile core` 重启客户端，并刷新缓存的工具列表。
6. 在发起任何新的 `operation_id` 前，先检查待处理工作、工作区占用和回执，并用 `codex_get` 和 `codex_history` 核对结果不确定的投递。

工具集在单次连接期间固定不变。在 `core` 与 `full` 之间切换时，必须先获得明确许可再以选定的 `--tool-profile` 重启 MCP 服务器、重新连接客户端并刷新缓存的工具 schema，然后才能调用新名称。

**服务器指令。** 客户端连接时（`initialize` 和 `server/discover`），服务器会发送与所选工具集相符的指令，`0.6.0` 通过将分支专属细节移入工具说明、嵌套字段指引和这些文档来缩短启动指令。`core` 的指令较短，不会点名隐藏工具。遇到不可用工作时，它会保留请求操作处于待处理状态，给出切换到 `full` 的交接提示，并说明如何用 `--tool-profile full`（或不带 `--tool-profile`）重启 MCP 服务器、重新连接客户端并刷新缓存的 schema。在 `core` 中，两种工具集共有的工具说明不会给出调用隐藏工具的方式。在 `core` 连接上，服务器自有的失败指引（`budget_exceeded`、`worktree_plan_mismatch`、`worktree_interrupted` 以及由 broker 标记的 `recovery_profile: "full"`）以及 `codex_get` 和 `codex_resume` 的 `reconciliation.next_steps` 会将仅限 `full` 的操作（包括需先调用 `codex_organize` `action: "restore"` 的归档任务 `codex_resume`）收束为附带重启指引的 `full` 交接提示，且不会改写任意原生数据、证据或错误文本。两组指令的安全规则相同，均要求客户端绝不能把沉默或超时当作批准，仅在安全且原样重试时复用 `operation_id`，并在重启后先调用 `codex_resume` 和读取 `codex_history`，再发送新的工作。

**调用隐藏的工具。** 如果在 `core` 服务器上调用 `13` 个仅限 `full` 的工具之一（或在 `codex_list` 上传入 `source: "native"`），服务器会**在向 broker 或 Codex 发送任何内容之前**拒绝调用，返回 JSON-RPC 错误代码 `-32602`（与工具名未知时相同）。错误数据中 `error.code` 的值为 `tool_not_in_profile`，还包含 `retryable: false`、`uncertain: false`。`next_steps` 的值为 `["Restart the MCP server with --tool-profile full (or without --tool-profile) and reconnect the client."]`。以下是消息示例。

```text
Tool codex_queue is not available in the core tool profile. Restart the MCP server with --tool-profile full (or without --tool-profile) and reconnect the client.
```

```text
Native discovery needs the full tool profile. Restart the MCP server with --tool-profile full (or without --tool-profile) and reconnect the client.
```

服务器绝不会用另一个工具代替。如果工具名在 `full` 中也不存在，仍会返回 `Unknown tool`。

**工具集在一次连接期间固定不变，也不构成安全边界。** 工具集只是筛选器，并不具备独立授权。连接期间无法切换工具集。要切换，请更新客户端配置，让客户端重启 MCP 服务器，重新连接并刷新客户端缓存的工具列表。所选工具集不会写入设置文件，也不会改变 broker 的身份标识。在这一边界之后，broker 按原有的稳定内部标识存储和分派，因此设置相同的 `core` 前端和 `full` 前端会共享同一个 broker，并看到相同的任务。

**工具目录大小与交付（`29` 个 `full` 工具和 `16` 个 `core` 工具，UTF-8 字节数，`2026-12-29` 同名修复检查点对比历史 `v0.5.0`）**

`tools/list` 在登录前返回单个确定性的紧凑 JSON 页面。下表字节数统计 JSON-RPC 封包前的紧凑 `tools/list` 结果（新版 `2026-07-28` 列包含响应元数据）。为保留依赖关系、完善效果与分支指引并新增保持作用域安全的 `next_reads`，单页上限由 `40,000`（纯文本）和 `54,000`（新版）提升至 `45,056` 和 `61,440`，并至少保留 `400` 字节新版余量（`full` 预留 `404` 字节）。详细测量与对比运行归档于[开发指南](development.zh-CN.md#2026-12-29-060-同名修复检查点)。

| MCP 版本 | `0.6.0` `full` / `core` | 历史 `v0.5.0` `full` / `core` | 差值（`full` / `core`） | 单页上限 |
|---|---:|---:|---:|---:|
| `2024-11-05, 2025-03-26` | 42,414 / 21,869 | 36,928 / 19,256 | +5,486 / +2,613 | 45,056 |
| `2025-06-18, 2025-11-25` | 60,887 / 33,784 | 53,414 / 29,564 | +7,473 / +4,220 | 61,440 |
| `2026-07-28` | 61,036 / 33,933 | 53,563 / 29,713 | +7,473 / +4,220 | 61,440 |

服务器指令单独计量，`full` 为 `2,529` 个 UTF-8 字节，`core` 为 `2,074` 字节（历史 `v0.5.0` 为 `6,093` 和 `4,446`）。在历史 `v0.5.x` 中，现已退役的 `v0.4-full` 和 `v0.4-core` 描述符仍与 `v0.4.0` 逐字节一致。顶层输入字段说明覆盖 `full` `187/187` 和 `core` `100/100`，`full` 嵌套字段说明覆盖 `23` 个计划、`16` 个委派和 `5` 个预算字段。每个工具均显示 `readOnlyHint`，写入工具显示 `destructiveHint`，仅限本地的工具带 closed-world 提示，其余采用保守默认（非幂等 `false` 与开放世界 `true`）。这些提示绝不授予任何权限。

基于本地 `tiktoken` `0.12.0`（`o200k_base`）对 Codex `0.180.0` 投影工具数组加独立指令的计数，`full` 由 `7,565` 升至 `7,848`（`+283`，`7,253` + `595`），`core` 由 `4,348` 升至 `4,428`（`+80`，`3,946` + `482`），不含提供方或计费实测。在 Linux Python `3.11.18` 同宿主 `101` 组配对样本中，新版 `full` 峰值 Python 内存分配由 `481,313` 降至 `456,510` 字节、p50/p95 由 `3.630 / 5.081` 变为 `3.499 / 5.443` ms，较小的 `core` 峰值由 `383,290` 降至 `374,714` 字节、p50/p95 由 `3.725 / 4.690` 变为 `4.474 / 5.748` ms（两者峰值均下降，`full` 中位数下降，两者 p95 均略高，全部十组均在计划容差内），因此不作性能优化声明。参考 TDQS `0.1.0` lint 无硬性标记或错误，缺失标注警告由 `20/8` 降至 `0/0`，潜在重叠警告保持 `4/2`。

[Glama schema](https://glama.ai/mcp/servers/houyhlouis/codex-mcp/schema) 上针对 `v0.5.0`（`29` 个工具的 `full` 目录）的历史记录于 `2026-12-28` 评分为 `B 3.0`（此前 `v0.4.0` 为 `B 3.2`），未独立证实所检查的 Git SHA。不推断任何 `0.6.0` TDQS 结果。

## 项目、状态与模型

| 工具 | 必填参数 | 可选参数（默认值） | 返回内容 |
|---|---|---|---|
| `codex_status` | 无 | `view`（`health` 或 `limits`，默认 `health`）、`requests_cursor`、`requests_limit`（50，1–200，仅 `health`） | 使用 `view: "health"`（默认）时返回 Codex 版本、登录方式（不含凭据）、数据库 schema 版本、待处理请求摘要（每页最多 `requests_limit` 条）和事件游标，独立于可选的速率限制读取。使用 `view: "limits"` 时读取可选的账户级速率限制和剩余额度（只读，不产生计费变更，拒绝 `requests_cursor` 和 `requests_limit`）。必要时可以启动本地 broker 和 Codex |
| `codex_projects` | `path`（用于 `select`/`create`） | `action`（`list`）、`offset`（0）、`limit`（100） | 之前选过的项目，或本次选择或创建的项目及其 `project_id` |
| `codex_options` | `kind`（`models`、`skills` 或 `capabilities`），`capabilities` 需传 `task_id`，`skills` 需在 `task_id`、`project_id` 或已有绝对路径 `workdir` 中恰好传一项 | `cursor` 和 `limit`（100，`1–200`，仅 `models`）、`force_reload`（`false`，仅 `skills`） | `kind: "models"` 返回模型目录页（模型 ID、推理强度、服务层级、默认值和 `nextCursor`，可见不代表账户有权使用）。`kind: "capabilities"` 返回协作模式、权限配置、兼容性与可用性、任务专属设置，以及子代理是否接受直接输入（`can_accept_direct_input`，若为 `false`，请对其父代理调用 `codex_send` 并指定 `mode: "delegate"`）。`kind: "skills"` 可在启动任务或登记目录前发现技能，除原生数据外还返回 `kind`、`enabled_skills`（唯一精确名称）、`scope`（`{workdir, task_id?, project_id?}`）和 `force_reload` |

读取 broker 健康状况和待处理请求分页时使用 `view: "health"`（默认），它会返回 `bridge_version`（当前 broker 包版本）、`codex_version`（原生 CLI 版本）和 `state_schema_version`。要继续读取 `codex_status` 返回的待处理请求，请调用 `codex_requests`，把 `pending_requests_next_cursor` 作为 `cursor` 传入（不传 `task_id`）。读取可选的账户级速率限制时传入 `view: "limits"`，不要同时传入 `requests_cursor` 或 `requests_limit`。两种视图都可能启动原生连接，但会推迟占用核对，占用核对仍须通过显式恢复或活跃操作完成。任务和任务组用量仍通过 `codex_get`（`usage` 和 `family_usage`）查看，与本地任务组预算（`codex_settings` 的 `budget`）和账户限制彼此独立，不会产生任何计费变更。

```json
{"view": "health", "requests_limit": 50}
```

```json
{"view": "limits"}
```

在启动工作前检查可用模型或项目技能时，请显式指定 `kind` 调用 `codex_options`。带范围的 `kind: "skills"` 发现可在当前的 `full` 和 `core` 两种工具集上于启动任务或登记目录之前使用，本身不会启动任何工作。

```json
{"kind": "skills", "workdir": "/Users/me/projects/demo"}
```

核对返回选项并取得授权后，再另行调用 `codex_start` 并显式传入 `access: "read"`、`approval_mode: "ask"` 和新的 `operation_id`（`skills` 传入精确的已启用名称，切勿传路径）。列出选项绝不会隐式启动工作，服务器会在实际使用时重新校验所选技能。

```json
{"workdir": "/Users/me/projects/demo", "prompt": "检查失败的测试并汇报发现。", "access": "read", "approval_mode": "ask", "skills": ["SKILL_NAME"], "operation_id": "preflight-start-1"}
```

**技能范围校验与大型发现结果。** `codex_options` 的 `kind: "skills"` 会对照项目边界、凭据与私有路径边界校验恰好一项 `task_id`、`project_id` 或已有绝对路径 `workdir`，且不会登记目录。实际使用时，服务器会为该范围重新获取目录，并复核归属方、后端代次和技能文件身份（绝不单凭先前的预检结果放行）。已禁用、存在歧义、空白、不可打印、超长或已脱敏的技能名称和路径会被排除。原生及全局已启用技能通过元数据校验继续可用，不会为沙箱授予新的文件读取根目录。对于较大的 `codex_options` 响应，服务器仅在 `models` 和 `skills` 上缩短超过 `256` 个字符的 `description` 字符串（返回 `truncated: true`、最多 `100` 项的 `truncated_fields`、`truncated_fields_more` 和 `original_bytes`）。当完整的可选数据、`capabilities` 或游标仍无法放入 `8 MiB` 响应预算时，调用会失败并返回 `result_too_large` 及安全处理建议。对于 `kind: "models"` 分页，`nextCursor` 缺失或为 `null` 表示扫描结束。遇到格式错误的行或无效、不安全、重复、超长的游标时，调用会在使用前失败，此时应不带游标重新开始扫描。

**按提供方限定范围的模型发现与输入兼容性。** `codex_options` 的 `kind: "models"` 可接受已有的 `task_id` 以查看该任务已保存并核验的提供方，不传 `task_id` 时使用 broker 默认提供方（不接受用户自行指定提供方）。模型发现与准入检查会核验 `config/read`（要求存在 `model_provider` 字段，值为 `null` 表示 `"openai"`）、`configRequirements/read`（在两个已审核固定版本 `0.167.0` 和 `0.180.0` 上均以原生参数 `null` 调用，并执行 `allowLocal`、`modelProvider`、`allowedModelProviders`、`allowedApprovalsReviewers`、`autoReview.requiredOnModels`、`allowedApprovalPolicies`、`allowedSandboxModes` 和 `allowedPermissionProfiles` 等策略限制）以及 `model/list`。较旧的 Codex CLI `0.167.0` 在 `model/list` 上会忽略 `modelProvider`，因此冲突的非默认提供方会显式失败且不回退。对按任务限定范围的模型列表翻页时，须在每一页重复完全相同的 `task_id`、范围、设置及已核验的 broker 本地游标（由 broker 进程保存的 `models:` 令牌，而非浏览器存储，上限 `128` 条、`2 MiB`、有效期 `300` 秒），在游标过期或账号、提供方、配置变更后省略游标重新开始。更换模型后，保留的服务层级仍须有效，针对不支持层级的更正设置仅适用于已核验的空闲工作。未实测真实服务层级权益，合成提供方可能返回 `null`。即使配置了不同的后续默认值，当前回合既有的限制在重连后仍然保留。显式仅支持文本的模型会在暂存或启动工作前拒绝图片输入并与待处理的排队图片冲突，缺少模态信息的模型沿用原有的文本与图片假设。可见不保证获得授权或具备访问权。`2026-12-29` 已核对稳定版 CLI `0.180.0` 为最新版本，未发起真实模型调用。

### 兼容性信息

`codex_status` 和 `codex_options`（`kind: "capabilities"`）还会报告已安装的 Codex 与本服务器的已知兼容情况。

| 字段 | 含义 |
|---|---|
| `compatibility` | 包含 `version`、`status`、`reason`、值为 `"disabled"` 的 `required_human_approval`（桥接服务不会通告实验性的 `requiredHumanApproval`），以及 `optional_methods_missing`、`optional_method_guidance`、`optional_fields_missing`、`optional_field_guidance` 和 `unavailable_optional_fields`。已知缺失列表仅适用于精确匹配的已审核版本（`0.167.0` 和 `0.180.0`），与当前连接观察到的运行时拒绝（`unavailable_optional_methods` 和 `unavailable_optional_fields`）分开报告。对于 `tested_codex_versions` 中列出的版本，`status` 为 `tested`。对于未列出的中间版本、更新版本和符合条件的预发布版本，则为 `untested`。未经测试的版本仍可运行，因为无论使用哪个版本，服务器都会为每个对话核实权限检查是否生效 |
| `minimum_codex_version`、`tested_codex_versions` | 当前分别为 `0.167.0` 和 `["0.167.0", "0.180.0"]`（`0.180.0` 仅完成无真实账号的隔离检查，未做真实模型提供方测试）。未列出的中间版本、更新版本和符合条件的预发布版本在运行时仍为 `untested` |
| `supported_mcp_revisions` | 服务器支持的 MCP 版本 |
| `unavailable_optional_methods` | 当前连接期间，已安装的 Codex 拒绝过的可选功能。重启 Codex 之前，服务器不会再次调用这些功能 |
| `os_process_check` | [残留进程检查](#linux-上的残留进程)的状态，包括 `enabled`、`available` 和 `reason`（`ok`、`not_linux`、`proc_unreadable` 或 `disabled`） |
| `ingress_backlog` | 来自 Codex、正等待存储的事件统计，包括 `events`、`bytes`、`oldest_age_seconds`、`dropped_events` |

在 `compatibility` 中，`optional_methods_missing` 和 `optional_fields_missing` 仅针对精确匹配的已审核版本推断已知缺失项（`REVIEWED_METHOD_LIMITS` 和 `REVIEWED_FIELD_LIMITS`），并在 `optional_method_guidance` 和 `optional_field_guidance` 中给出可执行建议。当前连接上被明确拒绝的可选方法与参数单独记录在 `unavailable_optional_methods` 和 `compatibility.unavailable_optional_fields` 中，重连后重置。桥接契约覆盖 `12` 个必需和 `32` 个可选客户端方法（含两个已审核固定版本上原生参数为 `null` 的必需方法 `configRequirements/read`）。Codex `0.167.0` 支持 `12` 个必需和 `30` 个可选方法（由于仅接受 `null` 的 `configRequirements/read` 没有独立的请求参数对象，代表性请求样本仍为 `43/45`），仅 `thread/images/read` 和 `thread/metadata/list` 为经审核缺失的可选方法，另含 `15` 个经审核缺失字段（`account/updated.reason`、`configRequirements/read.requirements.allowLocal`、`configRequirements/read.requirements.allowedModelProviders`、`model/list.modelProvider`、`thread/items/list.data.*.outputDeferred`、`thread/items/list.deferImages`、`thread/items/list.deferOutput`、`thread/items/read.data.*.outputDeferred`、`thread/items/read.deferImages`、`thread/items/read.deferOutput`、`thread/list.currentAccountOnly`、`thread/list.includedThreadIds`、`thread/settings/updated.threadSettings.environments`、`thread/turns/list.data.*.metadata` 和 `thread/turns/list.deferImages`）。Codex `0.180.0` 支持全部 `12` 个必需和 `32` 个可选方法（代表性请求样本仍为 `45/45`），无经审核缺失的方法或字段。两个固定版本均支持有界的 `thread/items/read`、`thread/items/list` 的 `cursor.itemId` 锚点、通知抑制（`capabilities.optOutNotificationMethods`）以及 `item/mcpToolCall/progress`。如需 `0.167.0` 缺少的可选方法与字段，请升级到 `0.180.0` 并运行 `server.py stop`（如使用配置文件，带上相同 `--config`）。与配置相关的限制仍会保持可见，切勿绕过项目或账号检查。

如果工具需要的某项 Codex 可选功能在已安装的 Codex 中不可用，调用会失败并返回 `optional_native_capability_unavailable: METHOD is unavailable in VERSION`，后面附有下一步建议。不会有工作处于部分启动的状态。可以改用其他控制方式，也可以安装经过测试的 Codex 版本，然后运行 `server.py stop`。

协议检查报告新增 `checks.optional_fields_missing`、`checks.optional_field_guidance`、`checks.response_contracts` 和 `checks.unexercised_shapes`。见[可选的兼容性检查](development.zh-CN.md#可选的兼容性检查)。

`codex_projects` 的 `list` 操作会列出已登记的项目（用 `offset` 和 `limit` 分页）。`select` 和 `create` 的行为都是确定的，都要求 `path` 为绝对路径，都不接受操作标识。`select` 登记已有目录，`create` 在目录不存在时创建普通目录，也接受已有文件夹。它不会克隆仓库、运行 `git init` 或安装依赖。工作树请用 [`codex_worktrees`](#git-工作树) 创建。即使模型列在目录中，你的账号仍可能无法使用它，届时相应回合会报告这一错误。

- `codex_projects {"action":"list"}`
- `codex_projects {"action":"select","path":"/work/repo"}`
- `codex_projects {"action":"create","path":"/work/new"}`

## 任务

| 工具 | 必填参数 | 可选参数（默认值） | 作用 |
|---|---|---|---|
| `codex_start` | `prompt`、`operation_id`，另外必须在 `workdir` 和 `project_id` 中二选一 | `model`、`effort`、`access`（`read` 或 `write`，默认 `write`）、`approval_mode`（`inherit`）、`collaboration_mode`（`default`）、`service_tier`、`name`、[扩展输入](#扩展输入) | 创建持久对话，授予对项目的 `read` 或 `write` 访问权限并启动第一个回合。调用立即返回 |
| `codex_send` | `task_id`、`prompt`、`operation_id` | `mode`（`follow_up`、`steer` 或 `delegate`，默认 `follow_up`）、`expected_turn_id`、`contract`、`model`、`effort`、[扩展输入](#扩展输入) | `follow_up` 在空闲任务上启动新回合，拒绝 `expected_turn_id` 和 `contract`。`steer` 为正在进行的回合补充输入，需要 `expected_turn_id`，拒绝 `model`、`effort`、`output_schema`（包括 `{}`）和 `contract`。`delegate` 请求父代理创建或控制原生子代理（仅在引导活动回合时传入可选 `expected_turn_id`，支持可选 `contract`），并拒绝 `model`、`effort`、`output_schema`、`images`、`context_files` 和 `skills` |
| `codex_interrupt` | `task_id`、`expected_turn_id`、`operation_id` | 无 | 要求 Codex 停止当前回合。请轮询，直到状态变为 `interrupted` |
| `codex_resume` | `task_id`、`operation_id` | 无 | 在重启后重新加载已保存的对话。绝不会重放提示词 |
| `codex_list` | 当 `source: "native"` 时须在 `workdir` 和 `project_id` 中二选一 | `source`（默认 `bridge`，仅 `full` 支持 `native`）、`view`（`default` 或 `compact`，仅 `bridge`）、`archived`（`false`，仅 `native`）、`cursor`、`limit`（`50`，`1–200`） | 使用 `source: "bridge"`（默认）时按从新到旧列出已登记任务（`source: "bridge"`，`tasks[].id` 为桥接 `task_id`，返回 `next_cursor`）。使用 `source: "native"`（仅 `full`）时被动列出原生根会话，不登记归属方或项目（`source: "native"`，`sessions[].id` 与 `sessions[].thread_id` 指向同一原生根 ID，返回 `next_cursor`） |
| `codex_get` | `task_id` | `view`（`default`、`compact`、`reconciliation` 或 `permissions`）、`offset`、`limit`、`requests_cursor`、`requests_limit`（50）、`subagents_offset`（0）、`subagents_limit`（50）、`claims_offset`（0）、`claims_limit`（100） | 读取任务快照（`default` 与 `compact`）、待处理请求/占用/子代理分页、`reconciliation` 报告和 `permissions` 回执。回合结果、产物和最新原生差异请使用 `codex_evidence` |
| `codex_evidence` | `task_id`、`view`（`result`、`artifact` 或 `diff`），`artifact` 另需 `artifact_id` | `turn_id`（`result`）、`result_id`（`result`）、`offset`、`limit`（`result` 默认 50 最大 200 条记录，`artifact` 默认 65536 最大 262144 字节） | 读取回合结果/命令/改动项（`view: "result"`）、已捕获或实时文件字节片段（`view: "artifact"`），以及最新原生回合报告的差异与文件（`view: "diff"`，附 `diff_turn_id`）。请跟随返回的工具集感知链接，不要自行猜测操作名 |

`summary` 是 Codex 写下的最新一条代理消息，在工作期间可能只是一条进度消息。断开连接后，`codex_resume` 会按 Codex 保存的历史顺序，将 `summary` 设为本轮最新的代理消息（如果服务器的事件日志里同一条消息的文本更完整，则采用日志副本）。恢复期间读取 Codex 历史仍受原有的 5 秒时限约束。服务器会按顺序读取本轮前 100 项，如果回合更长，还会从最新记录往回读，最多两页，每页 100 项。仅凭命令的退出码为 0，无法证明所有要求运行的测试都已通过。请阅读输出和最终报告。

在 MCP `2026-07-28` 上，默认的 `--task-mode auto` 可能在符合条件的启动回合调用上返回 Tasks 句柄，部分客户端会在交回控制权前自动等待终态输出。进行交互式委派且调用方代理必须亲自回答 `ask_parent` 时，请使用 `python3 server.py serve --task-mode acknowledgment` 启动服务器以获取带 `id` 的普通桥接记录。该选项仅影响新受理的调用，已有 Tasks 句柄仍可继续使用。见 [MCP 2026-07-28 与 Tasks](#mcp-2026-07-28-与-tasks)。

**`codex_list` 分页。** 标准的 `codex_list` 将返回的 `next_cursor` 作为 `cursor` 传入，既不接受也不返回数值扫描偏移量。同一查询下请原样传回 `next_cursor` 直至为 `null`，即使中间页为空也继续传递。若项目、连接或查询范围变化，请跟随重启指引。在 `source: "bridge"` 下，每个签名的 `page:` 扫描令牌（最多 2,048 个字符）绑定数据库身份、保留纪元、`rowid-desc` 排序和 `view`。在 `source: "native"`（仅 `full`）下，请对同一查询原样传回不透明的原生续查令牌。更改 `view`、维护操作（`VACUUM`）推进保留纪元，或传入无效令牌，都会失败并返回 `cursor_expired`。高于水位线的新增任务不会移动当前分页位置，删除操作保留墓碑记录以保持位置稳定，每页都会重新核验项目和受保护路径的访问权限。非扫描偏移量（`event_offset`、`codex_get` 的 `subagents_offset`、`claims_offset` 与 `permissions` `offset`、`codex_projects` `offset`、`codex_evidence` 的记录/字节 `offset`、`codex_requests` `view: "details"` 的 `offset`、`codex_worktrees` `inspect` 的 `offset` 和 `codex_plans` `list` 的 `offset`）继续可用。

**引导（调用 `codex_send` 并指定 `mode: "steer"`）。** 请将正在运行的回合 ID 作为 `expected_turn_id` 传入。缺少它时，调用会失败并返回 `stale_turn`（`Steering requires the current active expected_turn_id`）。对于新调用，`mode: "steer"` 会拒绝 `model`、`effort` 和 `output_schema`（包括 `{}`），返回 `state_conflict`（`Change model/effort on a follow-up turn, not during steering`）。对于新调用，`mode: "follow_up"` 会拒绝 `expected_turn_id`，返回 `invalid_arguments`（`codex_send mode=follow_up: argument expected_turn_id does not apply`）。已存储结果的匹配仍沿用历史路径，可识别早先被忽略的字段，包括引导时传入的 `{}` 和后续回合中多余的 `expected_turn_id`。

**委派（调用 `codex_send` 并指定 `mode: "delegate"`）。** 请求父任务创建或控制其原生子代理（是否创建由父任务决定，不保证创建子代理）。请用 `codex_subagents` 确认已有子代理。当且仅当引导活动父回合时传入 `expected_turn_id`，并可附带仅作指引用的类型化 `contract`。`mode: "delegate"` 拒绝 `model`、`effort`、`output_schema`、`images`、`context_files` 和 `skills`。

**`codex_get` 的视图与分页。** `default` 和 `compact` 读取任务快照（见[精简视图](#精简视图)）。`permissions` 返回 `decision_receipts`、`permission_view` 和 `receipts_next_offset`（`offset` 和 `limit` 按记录数计，默认 50 条，最多 200 条）。`reconciliation` 读取[恢复时生成的核对报告](#核对报告)。待处理请求、子代理和项目占用情况分别用 `requests_cursor` / `requests_limit`、`subagents_offset` / `subagents_limit` 和 `claims_offset` / `claims_limit` 控制分页，继续读取时分别用 `pending_requests_next_cursor`、`subagents_next_offset` 和 `workspace_claims_next_offset`。回合结果、产物和最新原生差异统一由 `codex_evidence` 提供。

### 任务记录中的字段

| 字段 | 含义 |
|---|---|
| `turn_id`、`turn_status` | 最新回合及其在 Codex 中的状态，可能为 `inProgress`、`completed`、`failed`、`interrupted`，如果没有已知回合，则为 `null` |
| `summary`、`files`、`commands`、`plan`、`diff`、`error` | 只包含当前回合的结果，新回合开始时清空 |
| `diff_turn_id` | 已保存的差异（diff）属于哪个回合 |
| `active_settings` | 仅针对运行中的回合所做的设置变更，以及它们适用的 `turn_id`。下一回合清空 |
| `usage`、`usage_scope` | token 用量。`usage_scope` 为 `"cumulative"`，表示数值涵盖整个对话，而非单个回合 |
| `evidence_complete`、`evidence_gaps` | 如果文件、命令或差异可能不完整（例如重启后），前者为 `false`，后者会列出原因，例如 `["recovery"]` 或 `["command_limit"]` |
| `workspace_reserved`、`workspace_claims` | 这个任务组是否仍占用项目及其原因。见[项目为何一直被占用](#项目为何一直被占用) |
| `background_observation` | Codex 最近一次报告的任务后台终端情况，包括是否有终端处于 `active` 状态，以及隐藏了敏感信息的简短命令预览 |
| `process_state` | 服务器与 Codex 失去联系时若仍有工作在运行，就会出现此字段。见[重启或更新之后](#重启或更新之后)。在 Linux 上，它还会包含 `os_process_check`，即最近一次统计的[残留进程](#linux-上的残留进程)数量，因此即使没有任何警告也可能出现此字段 |
| `process_scan` | 对从旧数据库接管的任务，说明是否完成了对最后一轮中未结束命令的检查（`complete`），以及找到了多少条（`unfinished`）。扫描未能完成时，项目会继续被占用 |
| `revision` | 每次记录发生变化时都会递增的计数器 |

### 回合结果与产物

`codex_evidence` 要求显式传入 `view`（`result`、`artifact` 或 `diff`）。省略 `view` 会失败并返回 `invalid_arguments`（`codex_evidence: argument view is required`）。指定 `view: "result"` 时，会汇总某个回合的已知信息并注明每项信息的来源。撰写最终报告时请依据已记录的证据。

```json
{"task_id": "TASK", "view": "result"}
```

省略 `turn_id` 和 `result_id` 时默认读取最新回合。固定传入 `result_id` 可在后续新回合开始后继续读取同一版本，若同时传入 `turn_id`，两者必须匹配。记录会放在返回值的 `result` 中。

| 字段 | 含义 |
|---|---|
| `result_id`、`revision`、`sha256` | 标识记录的这个版本。只有证据发生变化时才会生成新版本 |
| `turn_id`、`status` | 回合及其状态 |
| `agent_claims` | Codex 声称自己做了什么。仅凭这些说法无法证明工作已经完成 |
| `observed_commands` | Codex 报告的命令及其退出码 |
| `reported_changes` | Codex 报告的文件修改 |
| `artifacts` | 对大段内容和已修改文件的引用 |
| `limitations` | 说明记录无法反映哪些情况 |
| `evidence_completeness` | 包含 `complete`，如有缺失，还会在 `gaps` 中列出缺失项 |
| `counts`、`next_offset` | 各项总数和下一页的起始位置 |

每条观测记录都带有 `source`，其中包含来源事件在日志中的序号。各列表一起分页，`offset` 和 `limit` 按**记录数**计（默认 50 条，最多 200 条）。续查时请绑定 `task_id`、`turn_id` 和返回的 `result_id`，配合下一页的 `offset` 以保持同一版本。切勿假定完整证据始终存在。

成功的 `view: "result"` 读取（包括固定 `result_id` 或 `turn_id` 的历史读取）绝不会启动新回合，但可能调度一次[任务组软预算检查](#任务组用量与预算)，并在返回 `result` 的同时附带 `family_usage` 和 `budget_stop`。若软预算已启用且被触发，整个任务组内正在运行的回合（不仅限当前读取的回合）都可能收到协作中断。在假定工作仍在运行或已结束之前，请先通过 `codex_get` 检查 `family_usage`、`budget` 和 `budget_stop`。产物分页读取（`view: "artifact"`）本身不会调度这项结果视图检查。

**终态摘要与不可变性。** 过程进度或评论消息绝不会被当作最终答复。实时完成事件若仅含过程评论而无最终答复，或完成事件被遗漏且缺少经核验的最终文本，都可能产生 `summary_status: "unavailable"`、空 `summary`、`summary_may_be_stale` 缺口、`evidence_complete: false` 以及限定范围的 `codex_history` 指引。缺少摘要并不代表操作失败，请分别查看 `status` 和限定范围的原生历史。已发布的终态记录及其 `terminal_preview` 在保存后保持不可变。

**产物（`view: "artifact"`）。** 超过 16 KiB 的内容不会直接放入记录，记录中只保存引用，包括 `artifact_id`、`kind`、`sha256`、`size_bytes`，如果是文件还会包含相对路径 `path`。请显式传入 `view` 读取内容。

```json
{"task_id": "TASK", "view": "artifact", "artifact_id": "ARTIFACT", "offset": 0}
```

返回结果中有一个 `artifact` 对象，包含 `data`（base64）、`sha256`、`size_bytes` 和 `next_offset`。将 `offset` 设为 `next_offset`，反复调用直到后者为 `null`。这里 `offset` 和 `limit` 按**字节**计（默认 65,536 字节，最多 262,144 字节）。请先拼接各页解码后的字节并校验 SHA-256，再解码文本或 JSON。缺少 `artifact_id` 时会失败并返回 `invalid_arguments`（`codex_evidence view=artifact: argument artifact_id is required`）。`view: "result"` 的 `limit` 大于 200 或 `view: "artifact"` 的 `limit` 大于 262,144 时，会返回 `invalid_arguments`（`arguments.limit: number outside bounds`）。

**最新原生差异（`view: "diff"`）。** 显式传入 `view: "diff"` 可读取最新原生回合报告的差异与文件列表，附带 `diff_turn_id` 并返回 `view: "diff"`。

```json
{"task_id": "TASK", "view": "diff"}
```

它不是独立的 Git diff 或审计记录，绝不会把早先回合的差异当作当前回合的差异展示。查看更早回合报告的改动，请使用带 `turn_id` 的固定回合结果（`view: "result"`）。原生对话记录请使用 `codex_history`，实时变更请使用 `codex_events`。在 `view: "diff"` 中传入 `offset` 会失败并返回 `invalid_arguments`（`codex_evidence view=diff: argument offset does not apply`）。

请跟随返回的工具集感知链接，不要自行猜测操作名。

对于 `captured` 产物，首次读取时会一次性核验完整大小和 SHA-256，后续页面直接取自 broker 内存中已核验的副本，因此能快速分页读取大型产物。对于项目中的实时文件（`live_file`），仍会在每次翻页时重新读取并核验。如果产物属于其他任务，或已因删除任务或清理数据而被移除，读取时仍会失败并返回 `artifact_not_found`（`Artifact is not retained for this task`）。

| 类型 | 含义 |
|---|---|
| `captured` | 在回合结束时保存的字节，之后不会改变 |
| `live_file` | 已修改的文件，按需从项目中读取，每页都会核验。如果文件在该回合结束后又有变化，调用会失败并返回 `artifact_version_mismatch`，不返回任何文件内容，确保同一引用不会取回不同的内容 |

- 只有 Codex 报告在该任务中改动过的文件才能成为产物。没有可用来指定文件路径的参数。
- 文本与其他结果一样会做脱敏处理（适用于有效的 UTF-8 文本，JSON 文本则逐字段处理）。对于并非有效 UTF-8 的内容（例如图片或其他二进制文件），服务器会逐字节原样存储和返回，不做脱敏，并将 `content_redacted` 设为 `false`。`content_redacted` 表示文本是否经过脱敏，`sha256` 则是你实际收到的字节的哈希值。
- 单个产物最多容纳 32 MiB。超过上限的内容会标为 `content_omitted: true`，记录也会标为不完整。
- 对于升级至 0.2.0 之前已结束的回合，服务器会在首次查询时生成记录。此类记录会标为不完整，缺失原因标为 `historical_evidence`，也不会为它采集文件内容。
- 旧数据[清理](installation.zh-CN.md#备份与清理)后，某些结果可能已不存在。此时调用会失败并返回 `result_expired`。

### 核对报告

重启、回复丢失或出现 `uncertain` 状态后，你通常需要弄清三件事。之前请求了什么？实际上发生了什么？还有哪些情况无法确定？现在可以用 `codex_resume` 查明这些情况。它的结果中包含一份 `reconciliation` 报告。调用 `codex_get` 并指定 `view: "reconciliation"`，就可以再次取得上次保存的报告，无需联系 Codex。

```json
{"task_id": "TASK", "view": "reconciliation"}
```

| 字段 | 含义 |
|---|---|
| `native` | 最近一次查询时 Codex 自己报告的对话状态、最新回合、目标、队列和后台终端情况。如果无法检查终端（例如命令是在重启前启动的），`background_terminals` 就为 `null`，`background_terminals_checked` 为 `false`。`current_backend_background_terminals` 只统计当前运行的 Codex 进程启动的后台终端 |
| `operations` | 近期的状态变更调用，最多 20 条。每条都包含 `requested`、`acknowledgement`（`acknowledged`、`pending`、`unknown`、`rejected` 或 `failed`）和 `effect_observed`。如果观察到操作产生了效果，`effect_source` 会注明依据。`native_queue` 表示指令已在 Codex 的队列里，`turn_record` 表示能将调用与 Codex 报告的某个回合关联起来（`effect_turn_status` 给出该回合的状态） |
| `os_process_check` | 在 Linux 上，显示服务器此刻在项目中看到多少个[残留进程](#linux-上的残留进程)（`processes_total`，并在 `pids` 中列出最多十个进程号）。此时 `next_steps` 中会有一项包含 `action: "stop_processes"` |
| `rebuilt` | `codex_resume` 从 Codex 历史中重新补齐的信息，例如命令列表 |
| `projection_sources` | 各部分恢复数据的来源，可能是服务器自己的事件日志或 Codex 历史记录。`projection_sources.summary`（也可通过 `reconciliation.projection_sources.summary` 查看）会报告 `source`（`journal` 或 `native_history`）、`event_seq` 和 `turn_id`（若为日志条目，还包含 `method`） |
| `unknown` | 无法确认的事项，例如 `operation_acknowledgement_unknown`、`journal_native_disagreement`、`native_projection_incomplete`（即使已确认最终答复，命令和文件列表也可能不完整）或 `summary_may_be_stale`（恢复时未能确认 `summary` 是否为最新消息，例如无法读取 Codex 历史，或未能完整读取较长回合的历史） |
| `next_steps` | 现在可以安全执行的操作，每项都给出了可直接使用的工具调用及理由 |
| `report_stale` | 如果任务在报告生成后发生了变化，则为 `true`。调用 `codex_resume` 获取新报告 |

解读报告时请注意以下几点。

- 收到确认只表示 Codex 已接受调用，无法据此断定工作已经完成。`acknowledgement_proves_completion` 始终为 `false`。
- 服务器不会自动替你重复任何操作。`automatic_retry` 和 `replay_permitted` 始终为 `false`。如果某项操作的状态为 `unknown`，请检查任务，并为新工作使用新的操作标识。
- `effect_observed: false` 表示无法确认调用与结果之间有何关联，不能据此断定操作没有生效。
- 如果事件日志与 Codex 历史记录不一致，两者都会保留，差异会列在 `unknown` 下。服务器不会凭空补出缺失的 diff。
- 如果保存的参数或结果过大，报告会将其省略（`requested_omitted`、`cached_result_omitted`），此时 `unknown` 中会包含 `operation_record_budget`。

**精确回合执行恢复（`reconciliation.execution_recovery`）。** `codex_resume` 和 `codex_get`（`view: "reconciliation"`）包含 `reconciliation.execution_recovery`，列出 `checked`、`unresolved`、`history_has_more`、逐回合结果、`source`（`native_history`）以及 `next_steps`。当回合 B 已开始或完成后遗漏了已绑定回合 A 时，绝不能从 B 推断 A。每次显式扫描最多检查 5 页、每页 100 条回合头（为核验错误文本而重读页面同样计入该上限），保存的检查点仅在 broker 内部私有保留，不会作为公开游标返回。扫描未完成时，之前已看到的回合也可能保持未解决状态，因为跨页扫描尚无法排除重复身份或谱系歧义。`history_has_more` 表示仍可通过另一次显式扫描继续，`history_window_incomplete` 表示本轮有界扫描在结算或错误核验完成前提前结束，而 `ambiguous_turn` 表示重复身份、隐藏内容、与当前回合头不匹配或谱系歧义阻碍了安全结算。恢复过程绝不会重放原始操作。针对未解决 A 的非终态 `tasks/get` 会公开 `_meta["codex-local-mcp/recovery"]` 和 `statusMessage`。请先查看精确限定范围的 `codex_history`（`kind: "turns"`，跟随 `nextCursor`，再读该回合的 `items_read`），再使用新的 `operation_id` 发起另一次经核验的 `codex_resume`，以推进恢复或在归属方、连接、回合头、授权或保留纪元变更后从最新页面重新开始扫描。当 A 已结算但更新的活跃回合 B 在已保存历史中不可见，或已绑定的终态回合头缺少足够历史或存在歧义时，`codex_resume` 仍可能返回带 `execution_recovery` 详情的 `state_conflict` 并保留既有工作区占用，直至该回合头得到核验。其他经独立核验的较早回合可在完整扫描后结算。只含过程评论而无最终答复的实时完成事件，以及缺少经核验最终文本的遗漏完成，都可能产生空 `summary`、`summary_status: "unavailable"`、`evidence_complete: false`、`summary_may_be_stale` 缺口和限定范围的 `codex_history` 条目指引，但这并不代表操作失败。已发布的终态记录在重启后仍保持不可变，空闲的已恢复任务仅在终态回合账本匹配且其他全部保留保护均已解除后才符合操作者 `prune` 的清理条件。

## 进度与历史记录

| 工具 | 必填参数 | 可选参数（默认值） | 返回内容 |
|---|---|---|---|
| `codex_events` | 无 | `task_id`、`after`（0）、`limit`（100）、`wait_seconds`（0，最大 25）、`view`（`default`、`compact` 或 `outcome`）、`task_ids`、`cursors`、`tasks_cursor`、`include_descendants`（true）、`requests_cursor`、`requests_limit`（50）、`event_seq`、`event_offset` | 游标之后的日志事件、下一个 `cursor`、`has_more` 和当前的待处理请求 |
| `codex_history` | `task_id` | `kind`（`turns` 或 `items`，默认 `turns`）、`cursor`、`limit`（50）、`turn_id` | 在两种工具集配置（`full` 和 `core`）下使用相同输入参数名与不透明作用域 `cursor` 读取 Codex 持久化历史。`kind: "turns"` 列出回合摘要并拒绝 `turn_id`。`kind: "items"` 读取选定原生 `turn_id` 的条目（或复用 `items_read`），受 `16 KiB` 列表预览、脱敏、省略及构建能力限制 |

查看最新原生回合报告的差异与文件列表，请使用 `codex_evidence` 并指定 `view: "diff"`（含 `diff_turn_id`）。

**已保存历史的使用流程（`codex_history`）。** 两种工具集配置（`full` 和 `core`）均提供该工具，保留相同输入参数名并引入新的不透明作用域 `cursor`。首次调用省略 `cursor` 以列出回合摘要。

```json
{"task_id": "TASK", "kind": "turns", "limit": 5}
```

对可见且归属本任务的回合行，请原样复用返回的 `items_read` 参数对象，或传入 `kind: "items"` 并将该行的原生 `id` 作为 `turn_id`（手动指定 `turn_id` 时最多扫描 5 页、每页 100 条回合头）。隐藏回合可能仅返回 `id` 和 `limitation`。可见回合行保留原生 `id` 及存在时的可选原生 `rootTurnId`，并新增计算得到的 `logical_turn_id`（仅用于历史撤销的包含式根回合）。请通过回合行显式预览撤销边界，绝不要自动触发任何写操作。继承回合不提供 `items_read`，条目详情需在原始任务中读取。活跃步骤的进度证据请继续通过 `codex_events` 和 `codex_get` 获取，系统不会自动重放任何操作。

请将返回的 `items_read`、`read`、`after`、`images[].read` 和 `metadata.next` 参数对象原样传回 `codex_history`，并在相同的 `task_id`、`kind` 和 `turn_id` 下将不透明 `nextCursor` 作为 `cursor` 传入直至变为 `null`。切勿伪造令牌或跨任务、跨会话传递游标。一旦作用域、连接或构建版本发生变化，请省略 `cursor` 重新开始。

| `source` | 返回内容与限制 |
|---|---|
| `turns` | 持久化回合摘要。隐藏回合仅返回 `id` 和 `limitation`，可见回合行新增计算得到的 `logical_turn_id`（与可选的原生 `rootTurnId` 区分）。可见且归属本任务的回合行包含 `itemsView: "summary"`、`items_read` 及 `metadata`（为 `null` 时附限制说明，需改用 `items_read`） |
| `items` | 单个回合的已保存条目（省略 `turn_id` 时跨回合列出且不请求延迟输出），支持单项读取时返回 `read`、可选 `after` 及 `images[].read` |
| `item` | 通过 `thread/items/read` 读取的单个目标条目，`16 KiB` 内直接内联，超出时按脱敏 JSON 字符分块返回 |
| `image` | 单张已保存的 PNG、JPEG、WebP 或 GIF 图片（上限 `8 MiB`），按 base64 分块返回，含 `mime_type`、`offset_unit: "bytes"`、`total_bytes`、`sha256`、`index` 和 `next_offset` |
| `metadata` | 通过 `thread/metadata/list` 分页读取的元数据行（`limit` 上限 `128`），单行超预算时收缩为 `type` 并附 `items_read` |
| `local` | 无 `cursor` 的 `kind: "turns"` 遇到任务隔离或 `thread/read` 兼容性失败时，仅返回最后观测到的回合边界（取自 `turn_id` 和 `turn_status` 的 `id`、`logical_turn_id` 和 `status`，`nextCursor: null`）。请调用 `codex_resume` 核验原生历史 |

当回合行返回 `metadata: null` 时，表示已保存的元数据不可用，必须通过 `items_read` 读取原始条目。完整的空页（`data: []` 且 `nextCursor: null`，或元数据 `complete: true` 且 `data: []`）可以是最终页。若 `metadata.next` 续查遇到元数据不可用或 `unavailableTurnIds` 包含该回合，`codex_history` 会附带 `limitation` 说明并从该回合开头回退至 `source: "items"`，绝不会将元数据游标传给原始条目读取方法。

Codex `0.167.0` 支持有界的目标条目读取（`thread/items/read`）和条目锚点（`cursor.itemId`）。Codex `0.180.0` 新增图片读取（`thread/images/read`）、元数据（`thread/metadata/list` 和 `data.*.metadata`）及可选延迟字段（`deferImages`、`deferOutput` 和 `outputDeferred`），当可选展示参数被拒绝或不可用时会回退至内联数据。旧版构建与内联响应会直接返回条目数据。即使支持相关方法，也不保证一定能取回延迟输出，若延迟输出缺失或未返回，调用会失败并返回 `state_conflict`，提示在 Codex 中检查源条目。

请区分 MCP `2026-07-28` Tasks 与原生历史。MCP 任务句柄代表单个回合，通过 `tasks/get` 轮询获取有界终态摘要，而 `codex_history` 被动读取跨回合、条目、图片与元数据的 Codex 持久化对话历史。

显式 JSON 恢复页（`source: "item"`、`format: "json"`、`offset_unit: "characters"`）起始上限为 `1,048,576` 个 Unicode 字符，必要时会缩小以适应响应预算。图片恢复页（`source: "image"`、`format: "base64"`、`offset_unit: "bytes"`）每块上限为 `1,048,576` 个解码后字节，必要时同样会缩小。请勿假定固定分块长度，应持续跟随 `nextCursor` 直至为 `null`。读取文本分块时，先按顺序拼接 `chunk` 字符串再解析 JSON，并基于拼接后的 UTF-8 字节校验 `sha256`（同时核对 `total_chars` 和 `total_bytes`）。读取图片分块时，先对每个 `chunk` 单独执行 base64 解码再拼接解码后的字节，然后核对 `total_bytes`、各页一致的 `sha256` 摘要以及匹配的 `id`、`turnId` 和 `index`。常规每条记录的列表预算仍保持为 `16 KiB`。

常规列表响应对每条记录限制 `16 KiB` 预算，缩短的预览会标出 `truncated: true`、`original_bytes` 和 `truncated_fields` 并保持路由字段与签名令牌完整（过大的回合级错误会替换为 `Inspect this oversized error in Codex.`，若仅链接就超出预算则返回 `result_too_large`）。已保存历史仅返回可见内容。原始私有推理（含推理标签、加密或思维链标记及私钥头）、隐藏、私有、内部或未获准展示的审核记录与字段、凭据、含凭据或签名参数的 URI、非 HTTP(S) 的 `url` 字段、不受支持的条目类型、任意 MCP 结构化数据、工具参数和结构化 `webSearch` `results` 会被省略或掩码为 `[REDACTED]`。无关绝对路径及含 `..` 的路径会掩码为 `[PATH]`，`/dev/null`、不含 `..` 的相对路径和项目内路径保持可用。`mcpToolCall` 和 `dynamicToolCall` 仅公开可见文本，`collabAgentToolCall` 将 `agentsStates` 限制为同一会话、项目和任务组内已登记的接收方（最多 `32` 个），并通过 HMAC-SHA256 戳记绑定含隐藏字段在内的原始条目而不公开隐藏字段的明文哈希。每条记录最多返回 `32` 张图片，隐藏的 `imageRef` 会被丢弃，不超过 `8 MiB` 但字节内容匹配可识别私有或凭据模式的图片会失败并返回 `state_conflict` 而不会改动字节。如需查看被省略、结构化或敏感的数据，请直接在原生 Codex 中检查对应条目。服务器不承诺返回已排除或私有数据，遇到不可用、格式异常或已变更的记录时会明确失败，绝不猜测。

**嵌套回合。** Codex 执行内联代码审查时，会在发起审查的回合内再运行一个回合。任务、任务结果与产物、计划步骤和预算都以外层回合为准，因此一次审查只计一个回合，并在外层回合结束时完成。在 `codex_history` 中，每个回合都保留 Codex 自己的 `id` 和 `rootTurnId`，并增加 `logical_turn_id`。如果外层回合属于同一任务，这个字段就是外层回合的 ID，否则就是本回合自己的 `id`。请将 `logical_turn_id` 传给 `codex_revert`。

子代理回合的 `rootTurnId` 也会指向父代理的回合。由于该回合属于另一个对话，子代理的回合单独计数，也独立结束。在极少数情况下，审查发生在子代理内部，沿着回合之间的关联又会追溯到父代理，此时服务器无法确定哪个回合对应审查。此时任务会保持忙碌，项目仍被占用，调用会被拒绝并返回 `Inline review turn identity is unresolved; use codex_resume, then codex_history`。请调用 `codex_resume`，然后读取 `codex_history`。服务器不会猜测，也不会依靠计时器来判定。

使用事件游标时请遵循以下规则。

- `after` 不包含游标所指的事件。处理完一页后再保存它的 `cursor`。只要 `has_more` 为 true，就立即取下一页。
- 按任务筛选时得到的游标不能用于未筛选的调用，反之亦然。
- 如果旧事件已被[清理](installation.zh-CN.md#备份与清理)，而你的游标指向被删除的范围，会先收到该范围之前仍然存在的事件，然后收到 `cursor_expired` 错误。用错误中的 `resume_after` 作为游标继续读取。
- 事件包括 Codex 的消息、已完成项、命令输出、文件修改、计划、用量、自动审核结果和 `bridge/*` 生命周期事件。绝不包含原始的私有推理内容。
- 每页都包含待处理请求，因此即使错过通知也能看到请求。每页最多包含 `requests_limit` 条。如果 `pending_requests_has_more` 为 true，请将 `requests_cursor` 设为 `pending_requests_next_cursor` 再次调用。只有 `codex_events` 接受 `include_descendants`（设为 `false` 并指定 `task_id` 时仅查看指定任务）。单独调用 `codex_requests` 时，范围仍是整个任务组。更改 `include_descendants` 会使内嵌的 `requests_cursor` 和返回的结果视图 `cursors` 同时失效（报错 `cursor_expired`），请去掉不兼容的游标重新开始。
- 如果 Codex 产生输出的速度超过存储速度，服务器会跳过部分流式文本和输出增量，并通过 `bridge/event_gap` 事件报告跳过的数量（`dropped_events`）。审批、已完成项和最终结果绝不会被跳过。可通过 `codex_history` 读取 Codex 保存的历史记录，但单条记录仍可能按 `16 KiB` 预览、脱敏或省略排除内容，且不保证包含未持久化输出。
- `bridge/protocol_error` 事件表示 Codex 发送了当前版本无法理解的消息。受影响的任务会变为 `needs_resume`，请先调用 `codex_resume` 并查看 `codex_history`，再继续工作。如果事件源于恢复检查失败（带有 `"scope": "task"` 和 `recovery` 提示，例如 `Inspect codex_history and retry codex_resume with a new operation_id`），任务状态和所有工作区占用记录都保持不变。请查看 `codex_history`，然后重试 `codex_resume`，并使用新的 `operation_id`。
- 一个事件过大、单页放不下时，会分段返回。此时页面包含 `fragment`、`fragment_complete: false`、`event_seq` 和 `next_event_offset`。请保持 `after` 和 `event_seq` 不变，把返回的 `next_event_offset` 作为参数 `event_offset` 传入，直到 `fragment_complete` 为 `true`。此时才能使用新的 `cursor`。传入正数 `event_offset` 时必须同时传入正数 `event_seq`。

**运行时工具进度与通知抑制。** 当已核验的原生 `mcpToolCall` 条目在活跃回合中运行时，Codex 可能发送 `item/mcpToolCall/progress` 通知。broker 仅在内存中公开可选的临时 `progress_message`，并严格绑定到已核验的 `thread_id`、`turn_id`、`itemId`、实时信任状态和账号纪元。它绝不进入事件日志，绝不作为回执，也绝不证明任务完成或获得批准。

临时 `progress_message` 可出现在常规 `codex_get` 读取（无执行中操作时）、单任务 `codex_events`（`default`、`compact` 及会因此提前唤醒的 `wait_seconds` 轮询）、已投递的 `codex_events` `view: "outcome"` 行（仅将实时展示文本纳入结果游标指纹），以及线程、回合与代次均匹配的 MCP `2026-07-28` 工作态 `tasks/get` 的 `statusMessage` 中。在传入 `_meta.progressToken` 的旧版 stdio `codex_events` 调用上，`notifications/progress` 仅衡量该次轮询本身（RPC 前报 `0`，返回时报 `1`，仅在显式选中单个任务、无待处理请求且无 `budget_stop` 时附上 `progress_message`）。每回合最多跟踪 `256` 个条目，最新条目完成后会回显仍在运行的上一个最近更新条目，已完成 ID 在本回合内保持退役，回合报错、断连、重启或信任与纪元失效时会清除展示。

服务器绝不原样回显或记录工具的原始状态文本。仅当输入为不超过 `64` 个字符的可打印 ASCII 文本，且匹配已识别的短阶段（`checking inputs`、`processing`、`preparing`、`waiting`、`running`）、百分比（`0%` 至 `100%`）或步数（`N/M`、`N of M`、`step N/M`、`step N of M`，其中 `0 <= N <= M`、`M > 0` 且最多四位数字）时，才渲染为桥接自有文案（`MCP tool is <phase>`、`MCP tool reports <N>%` 或 `MCP tool reports <N> of <M>`）。其余内容统一回退为 `MCP tool is running`。请将进度展示与结果证据（`codex_evidence`）、等待状态（`waiting` 或 `input_required`）以及实时审批（`codex_requests`、`codex_prompt_human`、`codex_respond`）区分开。

在原生 `initialize` 阶段，桥接服务仅在对应二进制支持时才发送包含 `item/reasoning/textDelta` 和 `thread/realtime/outputAudio/delta` 的 `capabilities.optOutNotificationMethods`（若被明确拒绝则去掉该字段重试一次），不会假定所有版本均支持。收到的 `item/reasoning/textDelta`、`thread/realtime/outputAudio/delta` 和 `codex/event/*` 通知也会在接管、隔离或写入日志前于本地直接丢弃，且在缓冲区背压下优先淘汰这些临时通知（含 `item/mcpToolCall/progress`）。生命周期、审批、提案、记账（`thread/tokenUsage/updated`）和公开状态事件保持启用，也不会扩展 `requiredHumanApproval` 或强制授权规则。

### 精简视图

`codex_get`、`codex_list` 和 `codex_events` 都接受 `view: "compact"`。精简视图保留相同的基本信息，省去体积较大的部分，大幅减少日常轮询对主代理上下文的占用。

| 工具 | 省略的内容 | 替代信息 |
|---|---|---|
| `codex_get`、`codex_list` | `summary`、`files`、`commands`、`plan`、`diff`、`error`、`usage` | `counts`（`files`、`commands` 的条目数和 `plan` 的步骤数）、`has_diff`、`has_error` |
| `codex_events` | 每个事件的正文（`data`） | `data_omitted: true`，以及表示已存正文大小的 `content_bytes` |

状态、回合 ID、证据标记、待处理请求、子代理和项目占用情况仍会返回。要读取省略的内容，请去掉 `view` 后重复调用。精简视图下的 `codex_events` 不能与 `event_seq` 或 `event_offset` 一起使用。

建议用 `view: "compact"` 轮询，等回合结束后再读取一次完整记录。

### 同时观察多个任务

调用 `codex_events` 并指定 `view: "outcome"`，一次就能获知最多 50 个任务有哪些*变化*，无需逐条重放事件。主代理同时监督多个任务，或只需知道何时该查看任务时，可以用这个视图。

```json
{"view": "outcome", "task_ids": ["TASK"], "wait_seconds": 25}
```

服务器会将 `task_ids` 所列任务的状态汇总在 `outcomes` 中（状态、回合、各项计数、有无差异或错误，以及证据是否完整），同时返回当前的 `pending_requests` 和不透明游标 `cursors`。下次调用时原样传回 `cursors`。这种游标与用于详细重放事件的 `after` 相互独立。只要有一个任务发生变化，调用就会立即返回，否则会在等待 `wait_seconds` 后返回。

```json
{"view": "outcome", "task_ids": ["TASK"], "cursors": {"TASK": "CURSOR_FROM_THE_LAST_RESULT"}, "wait_seconds": 25}
```

- 第一次调用不带 `cursors`。首次结果描述当前状态。
- 如果既不传 `task_id` 也不传 `task_ids`，服务器会按从新到旧的顺序报告可访问的任务，每页最多 50 个（实际数量可能少于上限，或受 2 MiB 大小限制）。标准的全局 `codex_events` `view: "outcome"` 将 `tasks_next_cursor` 作为 `tasks_cursor` 传入（最多 2,048 个字符）直至 `null`，既不接受也不返回数值 `tasks_offset` 或 `tasks_next_offset`。请将 `tasks_cursor` 与单任务 `cursors`、待处理请求续查（`requests_cursor` 设为 `pending_requests_next_cursor`）以及详细日志或分段重放（`after`、`event_seq`、`event_offset`，日志分段 `event_offset` 继续可用）保持相互独立。请按任务 ID 汇集所有页面返回的 `cursors`，供下一轮检查使用（只保留最后一页会漏掉前面的任务）。常规情况下，后续窗口会前向保留已存游标，且不确认任何变化。如果全局扫描收到超过 `512` 条游标、包含超过 `2,048` 个字符的键，或回显全部游标会使响应超出 `2 MiB` 预算，响应会设置 `cursors_partial: true` 并附带 `cursor_guidance`，仅返回本页已投递任务的游标。全局 `tasks_cursor` 是签名的 `page:` 令牌，绑定数据库身份、保留纪元、`rowid-desc` 排序和 `include_descendants` 范围。若将其与显式 `task_id`/`task_ids` 混用、更改范围或因维护推进保留纪元，调用会失败并返回 `cursor_expired`。高于水位线的新增条目不会移动当前全局窗口，删除操作保留墓碑记录，每页都会重新核验任务及待处理请求对应的项目与受保护路径访问权限。仅在全局查找时才会滤掉不可访问的项目，显式传入 `task_id` 或 `task_ids` 访问这类项目仍会失败。在结果视图中，`pending_requests_next_cursor` 同样绑定数据库身份、保留纪元、请求纪元、任务范围和 `include_descendants`。即使只观察指定任务（`include_descendants: false`），仍可能收到任务组占用情况或用量的变化。
- **大规模重复巡检（避免触发 1 MiB stdio 帧上限）。** 面对 `10,000` 个任务等规模时，切勿通过 stdio 提交庞大的 `cursors` 映射。请在本地维护按任务 ID 索引的游标映射，仅合并本页已投递的游标，即使响应返回空的 `outcomes` 也保留原有记录不变。如需可重复的大规模巡检，请先用 `codex_list` 的 `view: "compact"` 和不超过 `50` 的 `limit` 配合 `next_cursor` 传回 `cursor` 分页枚举任务，并跳过空的 `codex_list` 页面（切勿发送 `task_ids: []`）。然后对每个非空窗口调用 `codex_events` `view: "outcome"`，传入显式 `task_ids` 以及仅适用于这些 ID 的已存 `cursors`（切勿同时传入全局 `tasks_cursor` 和显式 `task_ids`）。在每个批次内，只要 `pending_requests_has_more` 为 `true` 就推进 `requests_cursor`，继续读取更多变化时保留最后一个非空 `pending_requests_next_cursor`，在批次内及跨窗口按 ID 对待处理请求去重（祖先任务与后代任务的请求可能重叠），在 `has_more` 为 `false` 时结束当前批次（即使仍有未解决的待处理请求），并在开始下一批次时重置 `requests_cursor`。
- 条目中的 `result_ref` 是可直接使用的 `codex_evidence`（`view: "result"`）调用，用来取回[回合结果](#回合结果与产物)。请跟随返回的工具集感知链接，不要自行猜测操作名。
- `suggested_wait_seconds` 给出下次调用前的建议等待时间。有待处理请求时为 0 秒，任务运行中为 1 秒，其他情况为 5 秒。
- 流式文本和命令输出不算变化。仍可通过常规事件重放读取它们，重放有自己独立的数字游标 `after`（日志分段仍保留 `event_seq` 和 `event_offset`）。使用 `view: "outcome"` 时，即使为零也须完全省略 `after`、`event_seq` 和 `event_offset`。
- **桥接续查投影（`next_reads`）。** 标准工具集的部分已完成页面可能附带可选的 `next_reads` 数组，每项包含 `tool`、`arguments` 和 `unit`（`unit` 取自 `cursor`、`records`、`sequence`、`characters`、`bytes` 或 `outcome`）。工具发现在分页工具上声明这一包含必填 `tool`、`arguments` 和 `unit` 的紧凑 `next_reads` 属性，部分变更操作快照也可能返回经核验的链接，且所有链接在发出前都会经过完整的针对性类型、目标、作用域与选择器校验。返回条目本身既不授予调用授权，也不代表所有续查均为被动只读（`codex_subagents` `refresh: true` 可能接管或恢复子代理，`codex_worktrees` `action: "inspect"` 可能核对本地状态，`codex_evidence` `view: "result"` 可能触发预算记账），被动查看提案也仍不授予任何权限。请保持原始范围、效果与授权，绝不续执行调用方未授权的效果，核对后仅原样执行返回参数而不修改不透明令牌、偏移、固定的 `turn_id` 或 `result_id`、页面范围或默认值，并保持各条续查独立（`codex_events` `view: "outcome"` 在 `cursors_partial: true` 时会省略 `next_reads`）。页面不完整并返回 `continuation_warning` 时（包括缺少已消费游标的旧版已存任务快照），绝不猜测或执行盲目、不安全的重试。
- 游标还涵盖任务组对项目的占用情况。当本任务或关联任务新增、变更或解除占用时，下一次调用会立即返回。
- 结果视图的每个游标都只适用于一个任务、一种 `include_descendants` 范围和一个数据库。数据[清理](installation.zh-CN.md#备份与清理)后、换用其他任务时或更改 `include_descendants` 后，沿用原有游标会导致调用失败并返回 `cursor_expired`。请去掉不兼容的结果视图游标或 `requests_cursor`，重新开始。

## 问题与审批

| 工具 | 必填参数 | 可选参数（默认值） | 作用 |
|---|---|---|---|
| `codex_requests` | 无（`view: "list"`），`pending_request_id`（`view: "details"`） | `view`（`list` 或 `details`，默认 `list`）、`task_id`、`cursor`、`limit`（`list` 默认 50，`details` 默认 65536 最大 262144）、`offset`（`details` 默认 `0`） | 省略 `view`（或 `view: "list"`）时列出待回答的问题和待处理的审批（含子代理），返回 `requests`、`next_cursor`、`has_more`、`total`，并附带现成的 `detail_tool` 和 `detail_arguments` 链接（含 `view: "details"` 和 `pending_request_id`）。指定 `view: "details"` 和 `pending_request_id` 时，即使启用表单或省略 `offset` 也会被动读取完整提案。见[大型请求](#大型请求) |
| `codex_prompt_human` | `pending_request_id` | 无 | 请求受信任客户端中的人工对已有待处理请求作出决定。不接受交互式回答、`offset`、调用方 `mode` 或授权字段。客户端不支持表单时保持 `pending`，可用 `server.py review PENDING_ID` 审核或用 `codex_respond` 拒绝 |
| `codex_respond` | `pending_request_id`、`response` | `proposal_hash` | 向待处理的指导或审核请求发送已校验的答复。`response` 必须符合请求类型，任何回答格式本身都不会赋予答复者相应权限。见[回答格式](#codex_respond-的回答格式)。只有在同意文件审批请求时才需要 `proposal_hash` |

在 `codex_requests`（`view: "details"`）、`codex_prompt_human` 和 `codex_respond` 中，请将从 `codex_requests`、`codex_events` 或 `codex_status` 获取的待处理请求 ID 作为 `pending_request_id` 传入。当前的 `0.6.0` `full` 和 `core` 工具集拒绝在输入中使用 `request_id`（见[迁移固定的 0.4.0 允许列表](#迁移固定的-040-允许列表)）。每个待处理请求还带有 `pending_request_id`（与 `id` 值相同）、`content_redacted` 和 `redaction_count`。`content_redacted: true` 表示服务器在展示请求前已将看起来像凭据的内容替换为 `[REDACTED]`，`redaction_count` 表示替换了多少个值。已持久化的数据和 Codex 实际执行时使用的请求不会被改写。

### 请求涉及哪些权限、谁做了决定

每个待处理请求都带有 `permission_summary`，通过 `codex_requests`（`view: "details"`）读取的完整请求还带有 `permission_view`。这些字段会以统一格式说明请求所需的权限。

| 字段 | 含义 |
|---|---|
| `sources`、`destinations`、`filesystem` | 涉及的路径，每项都包含请求中的原始路径、解析后的路径（`normalized`）和 `in_project` |
| `network` | 是否请求联网以及要访问哪台主机。`scope` 可以为 `none`、`all_hosts` 或 `specified_host` |
| `scope` | 权限的有效期。只可能针对单个请求或单个回合，`session_grant` 始终为 `false` |
| `requested_cwd`、`cwd` | 分别表示请求指定的命令工作目录和解析后的目录路径（无法解析时为 `null`） |
| `scope_verified`、`unknown` | 服务器能否确认对话所属的项目，以及无法解读的事项。若命令的工作目录无法解析或位于项目之外，会分别列出 `command_cwd_unresolved` 或 `command_cwd_outside_project`，此时 `scope_verified` 为 `false` |

这些信息只用于说明请求，不会授予任何权限。Codex 仍会执行自己的规则。

调用 `codex_get` 并指定 `view: "permissions"`，可得到 `decision_receipts`、`permission_view` 和 `receipts_next_offset`（`offset` 和 `limit` 按记录数计，默认 50 条，最多 200 条）。`permission_view` 下直接包含三类设置视图，另附 `current_turn_overrides`（仅在 `turn_id` 与当前回合匹配时生效）。

| `permission_view` 下的字段 | 含义 |
|---|---|
| `requested` | 为任务显式请求的值（`requested_source` 标明为 `recorded_input` 或 `stored_projection`）。`approval_mode` 可能为 `inherit`，可选字段可能为 `null` |
| `inherited` | 对设为 `null` 的字段或设为 `inherit` 的 `approval_mode` 所继承的有效值（子代理通过 `inherited_from_task_id` 标明父任务） |
| `effective` | `access`、`approval_mode`、`model`、`effort`、`collaboration_mode` 和 `service_tier` 的当前生效值，另含 `approvals_reviewer`、`permission_profile`、`approval_policy` 和 `cwd` |
| `effective.verified` | 仅当项目仍然存在、线程在当前 Codex 连接和失效修订号下持有实时信任、任务已加载且未被删除、归档或隔离，以及可识别的审核方与 `approval_mode` 匹配时才为 `true` |
| `effective.turn_verified` | 仅在状态为 `running`、`waiting` 或 `interrupting` 时出现。仅当 `effective.verified` 为 `true` 且当前回合具备已证实的模型、推理强度、服务层级和审核方证据时才为 `true` |
| `effective.thread_defaults` | 仅在状态为 `running`、`waiting` 或 `interrupting` 且 `effective.turn_verified` 为 `false` 时出现。列出当前仅作为线程默认值已知的字段（`approval_mode` 和 `approvals_reviewer`，若当前回合的模型作用域也未证实，另含 `model`、`effort` 和 `service_tier`） |

`unknown` 和 `scope_verified` 仅出现在待处理提案各自的权限视图中（例如通过 `codex_requests` 的 `view: "details"` 查看），不会出现在 `codex_get` 的 `view: "permissions"` 中。在待处理提案的权限视图中，未核验的线程会在 `unknown` 中加入 `native_thread_unverified`，并将 `scope_verified` 设为 `false`。未知的原生审核方值（即 `user`、`auto_review` 或旧版 `guardian_subagent` 之外的值）或错误的原生线程、会话、父任务、根任务、分叉身份均无权获信，服务器不会信任它们。

```json
{"task_id": "TASK", "view": "permissions"}
```

每次回答请求都会生成一份回执。它会记录请求、所审核提案的哈希值、决定、时间和 `decision_source`。

| `decision_source` | 谁做了决定 |
|---|---|
| `host_elicitation` | 审核者在客户端的提示框中做出决定 |
| `local_terminal` | 审核者通过 `server.py review` 做出决定 |
| `operator_relay` | 主代理代为决定，因为已启用 `approval_relay` |
| `main_agent_denial` | 主代理拒绝了请求 |
| `main_agent` | 主代理回答了向它提出的问题 |
| `codex_reviewer` | Codex 自带的审核器（*Approve for me*） |
| `human` | 审核者通过客户端做出决定，但客户端未说明具体途径 |

回执不含回答文本或文件内容。它只适用于那一个请求，不能复用。答复写入 Codex 后，`delivery` 为 `sent`，但这不足以证明 Codex 已采纳答复。`codex_respond` 返回本次调用自己的回执。

**包含隐藏值的文件修改。** 如果补丁中有看起来像凭据的内容，供审核的副本会在相应位置显示 `[REDACTED]`，请求也会带上 `content_redacted`、`person_review_required: true` 和 `review_warning`。这类补丁只能由人工批准，可在客户端的提示框中接受，也可通过 `server.py review` 接受。两种方式都会显示警告和隐藏值的数量。即使启用了 `approval_relay`，主代理也无法接受这种补丁，尝试接受会导致调用失败并返回 `person_review_required`。主代理仍可拒绝。

要批准请求，需由审核者在提示框或终端（`server.py review PENDING_ID`）中做出决定，或由操作者设置 `approval_relay = true`。主代理始终可以发送拒绝决定，也可以回答 `parent_question`。桥接服务不会通告实验性的 `requiredHumanApproval`。托管的 `humanCommand` 检查点需要支持该功能的原生客户端，不能用自动审核、`approval_relay`、已保存的授权或普通表单替代。涉及网络目标的命令审批会在被动详情和摘要的 `review_warning` 中附上提示，与人工表单和终端提示保持一致，并保留所请求的主机与协议而不凭空补造端口。写入前网络审批会在发送时绑定当前展示的精确目标。一次决定可能放行多个排队连向该目标的连接，但绝非会话级授权，绝不把缺失命令或展示提示当作同意，拒绝也不授予任何权限，且仅经审阅的人工决定或明确启用的 `approval_relay`（适用时）可批准请求。详见[审批](security.zh-CN.md#审批)。

### 大型请求

小型请求会完整返回。超过 4 KiB 的请求（例如大补丁）会以摘要形式返回，包括 ID、类型、大小信息、512 个字符的 `preview` 和 `details_truncated: true`。文件审批还会包含 `proposal_revision` 和 `proposal_hash`。

`codex_requests` 的 `view: "details"` 用于被动读取已有的待审批提案，`codex_prompt_human` 用于在受信任客户端中请求人工决定，`codex_review` 用于发起独立的原生代码审查。

- **被动读取详情（`codex_requests` `view: "details"`）。** 调用 `codex_requests {"view":"details","pending_request_id":"R"}`。`offset` 默认为 `0`，即使省略 `offset` 且客户端支持表单，此路径也绝不会弹出提示框。`details` 调用不能用来回答提示表单。每页最多返回 `limit` 个字符（默认 65,536，最多 262,144），包含 `detail`、`next_offset`、`detail_total_chars`、`detail_sha256` 和 `detail_complete`。按 `next_offset` 翻页，直到它为 `null`。依次拼接 `detail` 片段，核对总字符数是否与 `detail_total_chars` 一致，再核对按 UTF-8 编码计算出的 SHA-256 是否与 `detail_sha256` 一致。只有单页容纳了整个请求时，`detail_complete` 才为 `true`，因此遇到更长的请求时不要等待它变为真。待处理任务摘要提供现成的 `detail_tool` 和 `detail_arguments` 链接（含被动 `view: "details"` 和 `pending_request_id`），标准 `details` 在末页（`next_offset` 为 `null`）会省略 `detail_arguments`，以免把重新读取伪装成续页。对于标准工具集下已核验的待处理摘要，桥接服务还会补充 `response_tool`（`codex_respond`）以及按类型匹配的 `response_template`，内含刻意设为无效的空占位符（`parent_question` 为 `{"text": ""}`，审批类为 `{"decision": null}` 且 `file_approval` 附带 `proposal_hash` 占位符，`permissions` 为 `{"permissions": "<requested subset or {}>", "scope": "turn"}`，`user_input` 为 `{"answers": {"<each question ID>": {"answers": []}}}`，`elicitation` 为 `{"action": null, "content": {}}`）。这些模板绝不授予接受权或权限，也绝不复制实时提案或表单值，当权限作用域明确未核验（`scope_verified` 为 `false`）时，桥接服务会隐藏 `response_tool` 和 `response_template`，同时保留被动的 `detail_tool` 和 `detail_arguments` 供查阅。旧版客户端引用仍显式保持被动，与先前的值一致，并在可用时额外提供安全的 `detail_arguments`。
- **人工审核（`codex_prompt_human`）。** 调用 `codex_prompt_human {"pending_request_id":"R"}`。它不接受交互式回答、`offset`、调用方 `mode` 或授权字段。在旧版客户端中，只有支持表单的 `2025-06-18` 和 `2025-11-25` 客户端会显示 `elicitation/create` 表单，更早的客户端会让请求保持 `pending`。支持表单的 MCP `2026-07-28` 客户端收到的 `resultType` 为 `"input_required"`，还会带上服务器下发的状态。批准请求必须经过人工决定或启用 `approval_relay`，不能绕过审批或重放决定。若客户端不支持表单，请求会保持 `pending`，等待通过 `server.py review PENDING_ID` 审核，或通过 `codex_respond` 拒绝。

人工审核提示框和终端审核都会先加载并校验完整请求。如果在人工审核时校验失败，服务器会禁止接受该请求并返回 `invalid_response`（`Request detail integrity check failed; acceptance is disabled`）。如果请求太大，无法在客户端提示框中展示，提示框就不会提供接受选项，必须在终端里审核。

## 设置与子代理

| 工具 | 必填参数 | 可选参数（默认值） | 作用 |
|---|---|---|---|
| `codex_settings` | `task_id`，更改时还需 `operation_id` | `scope`（`get`、`next`、`current`）、`expected_turn_id`、`model`、`effort`、`approval_mode`（`ask`/`approve_for_me`）、`collaboration_mode`（`default`/`plan`）、`service_tier`、`access`（`read`/`write`）、`budget` | 读取或更改设置（`model`、`effort` 和 `service_tier` 可从 `codex_options` `kind: "models"` 获取）。`current` 只适用于正在运行的回合（需要 `expected_turn_id`），不能更改访问权限、协作模式或预算。`next` 适用于之后的回合。已有的待处理审批仍由原来的审核者处理。`budget` 用来设置[任务组预算](#任务组用量与预算)（在根任务上指定 `scope: "next"`），立即生效 |
| `codex_send`（`mode: "delegate"`） | `task_id`、`prompt`、`operation_id` | `expected_turn_id`（仅在引导活动父回合时传入，如果该回合已结束则拒绝并返回 `stale_turn`）、`contract`（仅作指引且不授予权限，可选 `ttl_seconds` 为 `60` 至 `604800` 秒） | 请父代理创建或控制其原生子代理。是否使用子代理由父代理决定，不保证创建子代理。请用 `codex_subagents` 确认已有子代理。拒绝 `model`、`effort`、`output_schema`、`images`、`context_files` 和 `skills`。`contract` 详见[结构化问题与委派约定](#结构化问题与委派约定) |
| `codex_subagents` | `task_id` | `cursor`（首次调用时省略）、`limit`（50，1–200）、`refresh`（true）、`archived`（false） | 发现并列出父任务下已验证的各级原生子代理。返回 `subagents`、`nextCursor`、`next_steps`、`refresh`、`discovery_complete` 和 `note` |

**`codex_subagents` 的分页**使用单一不透明游标，持续传递直至 `nextCursor` 为 `null`（也可原样跟随 `next_steps` 直至其变为 `[]`）。续查期间必须保持 `task_id`、`refresh` 和 `archived` 不变。

- **单一续查流程。** 标准的 `codex_subagents` 首次调用省略 `cursor`，此后将每次返回的 `nextCursor` 原样作为 `cursor` 传回直至为 `null`（即使中间页为空也继续传递），既不接受也不返回数值扫描偏移量。`codex_get` 的 `subagents_offset` 在任务快照内继续可用于子代理摘要分页。
- **原生同步（`refresh: true`，默认）。** 每次调用最多读取一页原生 `thread/list`。`archived` 为 `false` 时，该页上未核验或未加载的子代理会经过核验，并可能被接管或恢复。仍有未读完的原生发现页时，`discovery_complete` 为 `false`，`subagents` 可能为空且 `nextCursor` 非空。原生发现完成后，桥接服务会记录本地水位线，并在同一游标流程中自动切换为返回已缓存摘要（`discovery_complete: true`）。
- **读取缓存（`refresh: false`）。** 跳过原生 `thread/list` 发现，直接分页读取已缓存的已验证子代理，`discovery_complete` 为 `true`。
- **范围、重启与环路规则。** 每个签名的 `page:` 令牌绑定数据库身份、保留纪元、`id-asc` 排序、父任务范围（`id`、`thread_id`、`session_id`、`parent_task_id`、`root_task_id`、`project_id`、`project`、`archived`）、`refresh` 和 `archived`。在原生发现阶段，令牌还会绑定当前存活的 Codex 连接、后端代次和 broker 本地 `account_epoch`，在 `0.180.0` 及更新版本上发送 `currentAccountOnly: true` 且绝不放宽被拒绝的筛选条件，同时检测重复的原生游标。任务组安全扫描不带 `currentAccountOnly` 和 `includedThreadIds`，确保仍能看到所有活跃后代。更改范围、切换账号、Codex 重启、出现原生游标环路或保留纪元递增时，调用会失败并返回 `cursor_expired`。
- **页面未满与大小限制。** 每页结果控制在约 6 MiB 以内，因此记录较大时返回的子代理数量可能少于 `limit`。如果单个子代理的元数据就超出页面预算，调用会失败并返回 `result_too_large`。
- **升级前的 `0.4` 游标。** 升级前 `0.4` broker 保留的原始原生子代理游标必须重新开始发现。当前调用方使用单一的 `nextCursor` 到 `cursor` 序列，并保持 `limit`、父任务（`task_id`）和归档（`archived`）筛选条件不变。
- **已归档子代理与能力缺失。** `archived: true` 会列出此前已验证且已归档的子代理，不会接管未经验证的已归档原生对话线程。如果已安装的 Codex 不支持原生子代理列表查询（`optional_native_capability_unavailable`），`next_steps` 会提示使用 `refresh=false` 且不带游标重新开始，仅读取已缓存子代理。

每个子代理都有 `can_accept_direct_input`。当它为 `false` 时，请对该子代理的父任务（`parent_task_id`）调用 `codex_send` 并指定 `mode: "delegate"`。对父任务调用 `codex_events` 和 `codex_requests` 时，也会看到子代理的请求。`codex_get` 使用 `subagents_offset`、`subagents_limit` 和 `subagents_next_offset` 对子代理摘要单独分页。

`approval_mode` 的取值包括 `inherit`（可用于 `codex_start` 和 `codex_import`，把审核方选择交给原生 Codex，符合条件时可能启用自动审核。在 `0.180.0` 上，符合条件的写入会话可能使用自动决定，见[上游发布说明](https://github.com/openai/codex/releases/tag/rust-v0.180.0)。不要将其视为确定的人工审核）、`ask`（人工审核 `user`）和 `approve_for_me`（Codex 自动审核器 `auto_review` 或旧版 `guardian_subagent`）。进行敏感或需要人工监督的检查时，请显式传入 `access: "read"` 和 `approval_mode: "ask"`。`codex_settings` 不接受 `inherit`，传入时会返回 `invalid_arguments`，请在此处选择 `ask` 或 `approve_for_me`。服务层级必须由所选模型提供，使用 `default` 可清除已设置的层级。

**未核验的当前回合设置。** 对于 `running`、`waiting` 或 `interrupting` 状态的任务，`permission_view.effective.verified` 仅反映会话信任，而 `effective.turn_verified` 表明当前回合是否同时具备已证实的模型、推理强度、服务层级和审核方证据。当 `effective.turn_verified` 为 `false` 时，即使线程本身已核验，`effective.thread_defaults` 也会列出仅作为线程默认值已知的字段。丢失设置确认、账号变更或重新接入但缺少新证明的回合，都可能以 `scope_unverified` 阻止引导或当前回合更新。切勿从线程默认值推断审核方授权或活跃服务层级，也切勿盲目重试结果不确定的写入。在归属方和任务重新核验后，请先通过 `codex_get` 检查，仅在获得明确授权且使用 `full` 工具集时（`codex_settings` 仅限 `full`），针对处于 `running` 或 `waiting` 状态的回合发送纠正性更新（绝不承诺更改处于 `interrupting` 状态的回合，该操作会以 `stale_turn` 失败），传入 `scope: "current"`、实时 `expected_turn_id`、全新的 `operation_id`，以及显式的 `model`、`service_tier`（`"default"` 会清除已设层级）和 `approval_mode`。若仅缺少审核方证明（`thread_defaults` 仅列出 `approval_mode` 和 `approvals_reviewer`），仅显式传入 `approval_mode` 即可。此处不存在静默回退。在 `core` 工具集上，请等待回合完成或寻求授权中断，仅在获准时才重新连接到 `full`。

```json
{"task_id": "TASK", "scope": "current", "expected_turn_id": "TURN", "model": "MODEL", "service_tier": "default", "approval_mode": "ask", "operation_id": "settings-current-1"}
```

### 结构化问题与委派约定

Codex 提出的问题和交给子代理的委派通常都是纯文本。两者都可以附带可选的结构化信息，以便双方就具体要决定或交付的内容达成一致。两个方向使用相同的结构。

| 字段 | 含义 |
|---|---|
| `version`、`id` | 前者始终为 `1`，后者是发起者选定的短标签（允许使用字母、数字、`.`、`:`、`_`、`-`） |
| `goal` | 要决定的事项或要达成的目标 |
| `constraints`、`deliverables`、`verification` | 若干简短文本组成的列表，分别说明要遵守的限制、要交付的内容和核验方式 |
| `options` | 问题提供的选项，每项都有 `id` 和 `label` |
| `evidence` | 对同一任务组中[回合结果或产物](#回合结果与产物)的引用，包括 `task_id`、`turn_id`、`result_id`、`sha256` 和可选的 `artifact_id`。产物必须属于所引用的结果。绝不会把内容复制进来 |
| `ttl_seconds` | 可选的有效期，范围为 `60` 至 `604800` 秒（7 天）。服务器计算截止时间，并在 `expires_at` 中返回。约定指引不授予任何权限 |

服务器会补充此结构的归属信息（任务、回合、请求）和 `context_hash`，然后将其保存。整个结构不得超过 32 KiB。

发起**带约定的委派**时，请将约定作为 `contract` 参数传给 `codex_send`（`mode: "delegate"`）。

```json
{"task_id": "TASK", "mode": "delegate", "prompt": "Review the parser changes.", "operation_id": "delegate-review-1", "contract": {"version": 1, "id": "parser-review", "goal": "Find defects in the parser changes", "deliverables": ["A list of defects with file and line"], "verification": ["Each defect has a failing test or a reproduction"], "ttl_seconds": 3600}}
```

此后，任务记录中会显示 `delegation_contract` 和它的 `delivery` 状态（`acknowledged` 及收到约定的回合、`rejected`、`uncertain` 等）。如果约定在发出前就已过期，调用会失败并返回 `decision_expired`，不会发送任何内容。发送后才过期的约定只会被标为过期，不会停止已经开始的工作。约定只属于收到它的子代理。由 Codex 自行启动、之后才由服务器接管的其他子代理没有此约定。

**带选项的问题。** 当 Codex 随问题附上结构化信息时，待处理请求会包含 `decision_summary`（其中有 `id`、`context_hash`、目标预览、`expired` 和 `typed_response_allowed`）。查看完整请求中的 `decision_envelope` 即可获取全部结构化信息。主代理既可以像以前一样用纯文本回答，也可以选择一个选项。

```json
{"pending_request_id": "PENDING_ID", "response": {"text": "Use option B; it keeps the public API.", "decision": {"version": 1, "id": "ID_FROM_THE_REQUEST", "context_hash": "HASH_FROM_THE_REQUEST", "option_id": "b"}}}
```

- `id` 和 `context_hash` 必须来自原请求，`option_id` 必须是给出的选项之一，`rationale` 为可选项。否则，答复会被拒绝并返回 `decision_mismatch`，问题仍待回答。
- 超过截止时间后，选择选项会被拒绝并返回 `decision_expired`，以免应用迟到的决定。仍可用纯文本回答，例如告诉 Codex 作决定的时限已过。
- 此结构仅用来提供指导。它只适用于向主代理提出的问题和委派，不适用于审批、权限请求或面向用户的问题，也不会授予任何权限。

### 任务组用量与预算

每个任务组（一个根任务及其子代理）都有一条 `family_usage` 记录。在 `codex_get`、回合结果和核对报告中都能看到这条记录，[结果视图](#同时观察多个任务)中还会显示其简版。原有的 `usage` 字段保持不变，仍是 Codex 自己针对单个对话统计的 token 用量。

| 字段 | 含义 |
|---|---|
| `turns` | 通过本服务器启动的回合，包括由排队指令（在 Codex 接手后）、委派和激活目标所启动的回合 |
| `native_turns` | Codex 自行启动的回合，例如为继续推进活动目标而启动的回合 |
| `active_seconds` | 任务组内各回合运行时间的总和。无法确定时为 `null`，已知的部分会放在 `known_active_seconds` 中 |
| `tokens` | 根据 Codex 自己的用量报告汇总的 `input`、`output` 和 `total`。对于分叉或导入的会话，只计入分叉或导入之后的用量 |
| `output_bytes` | 服务器为该任务组存储的数据量，包括事件日志和已采集的产物。清理会减少此值 |
| `children`、`reserved_turns`、`reserved_children` | 子代理数，以及为已受理但尚未确认的工作预留的回合和子代理名额 |
| `complete`、`gaps` | 某项数值无法完全确定时，前者为 `false`，后者列出原因 |

`gaps` 中的原因说明缺失了什么，例如 `not_counted_before_upgrade`（升级至此版本之前的用量）、`active_time_unknown`（重启后）、`tokens_not_reported`、`usage_delayed`、`inherited_token_baseline_unknown`（分叉时的初始用量尚不清楚）、`queued_turn_unconfirmed`（某个排队回合槽位仍未确认）或 `queued_turn_attribution_inferred`（排队条目消失，桥接服务保守地将观测到的工作计入硬回合上限，因此 `turns` 与 `native_turns` 的划分即使在重启后仍不确定）。可选客户端 ID 不能证明回合来自桥接服务还是原生启动，且不会自动重放。继续发起新工作前，请先通过 `codex_get` 检查 `family_usage`，并用 `codex_history`（先用 `kind: "turns"`，再按需读取 `items_read`）核验已保存的回合。服务器绝不会将用量折算为预估金额。

**预算**限制整个任务组。请在根任务上设置。

```json
{"task_id": "TASK", "scope": "next", "operation_id": "budget-1", "budget": {"max_turns": 20, "max_active_seconds": 3600, "max_tokens": 2000000}}
```

预算为任务组整个生命周期的用量设定上限，设置后立即生效。使用 `{}` 可移除预算，使用 `scope: "get"` 可查看预算。可以在设置文件中为每个新任务组指定默认预算（见[配置](configuration.zh-CN.md)），这样从任务组的第一个回合开始就有预算限制。

| 字段 | 类型 | 限制方式 |
|---|---|---|
| `max_turns` | 硬限制 | 如果再启动一个回合就会超出上限，服务器会在向 Codex 发送任何内容前拒绝该回合 |
| `max_children` | 硬限制 | 超出上限的委派会被拒绝。服务器无法阻止 Codex 自行创建子代理，但会统计并报告这些子代理 |
| `max_active_seconds` | 软限制 | 回合运行时由定时器检查 |
| `max_tokens` | 软限制 | Codex 报告用量时检查 |
| `max_output_bytes` | 软限制 | 收到输出时检查 |

所有字段都是可选的正整数。不设置预算就没有这些限制。

**达到硬限制时**，调用会失败并返回 `budget_exceeded`，同时指出触发的上限和观测值。

```text
Family budget max_turns reached: observed 1, limit 1. Use codex_settings on the root task to raise the limit or set budget={} to clear it
```

**超出软限制时**，服务器会在任务中记录 `budget_stop`，并中断任务组内正在运行的回合。

```text
Cooperative budget stop; may overshoot. Commands already executed are not rolled back
```

如果可以确定中断请求未能发出（例如收到 `Codex native message timed out before it was sent`，或 Codex 在写入前已断开连接），服务器会依次等待 1、2、4 秒后重试，连同首次尝试在内最多 4 次（间隔固定，不增加设置项或工具参数）。每次重试都要求当前任务、回合和 Codex 连接仍与之前相同，且停止要求仍有效。如果无法确定中断请求是否送达或是否收到答复，服务器绝不会自动重发。期间若切换了回合，之前的尝试不会中断新回合（新回合仍受常规预算检查约束）。broker 重启后，发送中的中断请求会变为 `unknown`，等待重试的请求会变为 `skipped`。重试不会跨越重启继续进行。

`budget_stop`（可在 `codex_get` 中查看，或调用 `codex_get` 并指定 `view: "reconciliation"`，在 `reconciliation.budget_stop` 中查看）包含 `stop_id`（本次停止操作的 ID）和 `interrupt`（以 `{state, task_id, turn_id, attempts}` 表示与本次停止操作最相关的一次中断尝试，也可能为 `null`）。

| `interrupt.state` | 含义 |
|---|---|
| `requested` | 正在发送中断请求 |
| `unsent` | 中断请求未能发出，正在等待重试 |
| `acknowledged` | Codex 已接受中断请求（回合是否真的停止需查看任务状态） |
| `failed` | 尝试了 4 次均未能发出 |
| `unknown` | 无法确定是否送达或是否收到答复 |
| `skipped` | 尝试前，回合、连接或停止要求已发生变化 |

状态为 `failed`、`unknown` 或 `skipped` 时，`interrupt.next_steps` 会明确列出手动处理步骤，例如 `codex_get task_id=T1` 和 `codex_interrupt task_id=T1 expected_turn_id=U1`。调用 `codex_interrupt` 时请使用新的 `operation_id`。每次状态变化还会在 `codex_events` 中记录为 `bridge/budget_interrupt` 事件，包含 `state`、`task_id`、`turn_id`、`attempts` 和 `budget_stop_id`。

与受理阶段的硬限制（`max_turns` 和 `max_children`）不同，软限制在 `max_active_seconds` 达到上限（`>=`）、可靠的 `tokens.total` 严格超过 `max_tokens`（`>`）或 `output_bytes.total` 严格超过 `max_output_bytes`（`>`）时触发。只要 `gaps` 存在不可靠的 token 缺口（`usage_*`、`tokens_*`、`token_*` 或 `inherited_token_baseline_unknown`）或总 token 数不可用，就会跳过 `max_tokens` 软检查。由于软限制只在特定时机检查（包括成功的 `codex_evidence` `view: "result"` 读取之后，但不包括 `view: "artifact"` 分页），因此在停止生效之前，任务组的用量可能已超过上限。例如，一次传来大块输出时，只有等整块数据到达后才会计入用量。已经执行的操作不会撤销。停止后，任务组内的新工作会被拒绝并返回 `budget_exceeded`。检查和恢复所需的操作仍然可用，包括读取、`codex_resume`、中断、回答或拒绝待处理请求、停止后台终端、归档、删除和更改预算。提高或移除上限可解除停止状态。

Codex 为继续推进活动目标而自行启动的回合，无需经过服务器受理，因此回合数硬限制无法阻止这类回合。它们会计入 `native_turns`，也仍受软限制约束。在空闲对话中启动目标计作一个回合。原生目标自己的 token 预算（`codex_goal`）会在 `native_goal_budgets` 中报告，服务器绝不会更改该预算。

## 对话控制

以下需要操作标识的操作使用 `task_id`（`codex_import` 为 `workdir` 或 `project_id`）和 `operation_id`，大多还要求任务组处于空闲状态。

| 工具 | 其他参数 | 作用 |
|---|---|---|
| `codex_review` | `target`（默认为 `uncommittedChanges`，无需额外的目标参数。其他组合为 `baseBranch` + `branch`、`commit` + `commit`、`custom` + `instructions`） | 启动一个原生代码审查回合。被动查看待审批请求请用 `codex_requests`（`view: "details"`），请求人工决定请用 `codex_prompt_human`，回答或拒绝请用 `codex_respond`。代码审查和人工审核是相互独立的工具 |
| `codex_fork` | `name`、`last_turn_id`（可选） | 将对话历史复制到一个新任务，不会启动工作 |
| `codex_organize` | `action`（`rename`、`archive` 或 `restore`，每次调用必填）、`name`（1–200 个字符，仅 `rename`） | 仅限 `full` 工具集（`core` 需显式交接）。`rename` 更新显示名称并保留线程和任务标识（与 `codex_fork` 不同）。`archive` 和 `restore` 保留空闲任务组与项目检查、保留对话记录和标识，绝不删除历史。遵循恢复指引前先恢复已归档任务，绝不自动重放 |
| `codex_delete` | `confirm_thread_id`（必须与任务的 `thread_id` 相同。对于[未送达 Codex 的任务](#未送达-codex-的任务)，则填任务 ID） | 永久删除原生对话和子代理。桥接服务的审计记录会保留。也可用来移除[对话在 Codex 中已不存在](#对话已不存在的任务)的任务 |
| `codex_compact` | 无 | 压缩对话历史，可能会消耗模型额度 |
| `codex_revert` | `before_turn_id`（即 `logical_turn_id`，可从 `codex_history` 获取）、`confirm_history_only: true` | 从原生对话历史中删除选定的逻辑根回合本身及后续所有回合。仅在任务组空闲且显式确认时允许。文件及桥接服务的本地审计记录均保持不变。请先用 `codex_history` 预览边界，如需保留当前历史请使用 `codex_fork`。如果传入 `confirm_history_only: false`，调用会失败并返回 `invalid_arguments`，消息为 `Confirm that this removes conversation history, not filesystem changes` |
| `codex_queue` | `action`（`list`、`add`、`update`、`delete`、`reorder`、`start`）、`prompt`、`queued_id`、`ordered_ids`、`cursor`、`limit`、[扩展输入](#扩展输入) | 管理 Codex 原生队列中的指令（`list` 不需要 `operation_id`）。新加的指令可能立即运行。`start` 使用对话的设置。`update` 要求同时提供 `prompt` 和 `queued_id`（否则返回 `invalid_arguments`，消息为 `codex_queue action=update: argument prompt is required`） |
| `codex_terminals` | `action`（`list`、`terminate`、`clean`）、`process_id`、`cursor`、`limit` | 列出或停止任务的后台进程。`terminate` 停止指定 `process_id` 的单个进程，`clean` 停止该任务的全部后台进程。不支持执行 shell 命令或向 stdin 写入内容。`list` 不需要 `operation_id` |
| `codex_goal` | `action`（`get`、`set`、`clear`）、`objective`、`status`、`token_budget`、`user_requested` | 管理原生持久目标。`get` 读取目标（无需 `operation_id`），`set` 接受 `objective`、`status` 或 `token_budget`，`clear` 移除目标。活动目标可能使 Codex 持续工作并消耗额度。`token_budget` 是原生目标自己的预算，独立于[任务组预算](#任务组用量与预算)（通过 `codex_settings` 设置）。两者都不能限制总费用。`set` 和 `clear` 需要用户明确指示，并传入 `user_requested: true` 和 `operation_id`（否则返回 `user_request_required`，消息为 `Goal mutations require an explicit user request; do not infer one from a coding task`） |
| `codex_import` | `workdir` 或 `project_id`、`thread_id`、`confirm_stopped: true`、新的 `operation_id`，可选 `access`、`approval_mode`、`archived` | 仅限 `full` 工具集。显式导入启动目录与本项目目录完全一致且已停止的原生 Codex 根对话（来自 Codex CLI、VS Code 扩展、`codex exec` 或 app-server 客户端）。被动发现请使用 `codex_list`（`source: "native"`，仅限 `full`）。详见下文 |

**队列启动与目标预留恢复。** 精确的桥接启动会匹配经核验的待处理提交，并为每次观测到的启动仅扣减其自身的预算预留一次，同时保留精确回执且绝不盲目重试。在 `full` 工具集的 `codex_queue` 执行 `action: "start"` 时，恢复期间（含重启后）的首次经核验队列观测会锚定隐式队首或显式 `queued_id`。模型与输入校验涵盖排队图片，未知或不支持的排队输入类型不能视作安全，会失败并返回 `state_conflict`。模型校验完成后，即使 ID 未变，桥接服务仍会重新核对完整的选定条目，任何已观测到的队列、账号或任务变化都会在写入前否决过期启动。由于原生 `thread/queue/start` 仅接受线程 ID 与排队提交 ID 且不带修订号条件，最终读取之后若出现未产生观测变化的并发外部修改则无法被原子排除，因此在 `start` 期间应避免竞争客户端同时操作或重排队列。遇到冲突后，请先检查队列 `list`、`codex_history` 及先前操作，仅在执行新获授权的操作时携带经重新核验的 `queued_id` 和新 `operation_id`，切勿盲目重放或静默改选下一条。在缺少匹配桥接确认时恢复的原生启动会分开记录，可选客户端 ID 不能证明其来源。若排队条目消失，持久化的 `family_usage.gaps` 值 `queued_turn_attribution_inferred` 表示桥接服务保守地将观测到的工作计入硬回合上限，且 `turns` 与 `native_turns` 的划分即使在重启后仍不确定，而 `queued_turn_unconfirmed` 表示某个槽位仍未确认且不会自动重放。目标写入器就绪前的崩溃会释放遗留的孤立目标槽位。在丢失回复后重试或继续发起新工作前，请先用 `codex_get` 检查 `family_usage` 与回执，并用 `codex_history` 核验已保存的回合，也不要假定所有未知写入都会释放预留。

`codex_organize` 显式调用示例（仅限 `full` 工具集，每次都需要 `action`、`task_id` 和新的 `operation_id`）。

- `codex_organize {"task_id":"T","action":"rename","name":"Parser fix","operation_id":"org-1"}`
- `codex_organize {"task_id":"T","action":"archive","operation_id":"org-2"}`
- `codex_organize {"task_id":"T","action":"restore","operation_id":"org-3"}`

只有 `action: "rename"` 接受 `name`。对未归档的对话发起新的 `restore`，或对已归档的对话发起新的 `archive`，都会在启动任何新的原生工作前被拒绝并返回 `state_conflict`。决定前请先用 `codex_get` 检查已记录的状态。由于已存回执查找先于该检查执行，使用原始 `operation_id` 和相同参数重试仍可取回已保存的确认信息。若先前结果不确定，请先检查恢复状态与事件记录。对话整理保留精确 `name`、空闲任务组检查与历史保留，与 `codex_fork`、`codex_revert` 及 `codex_delete` 相互独立。标准的 `codex_organize` 始终要求传入 `action`，`core` 需显式交接给 `full`。

以下四种写法都为 `codex_review` 显式指定了目标。每次使用新的 `operation_id`，并且只传入与所选目标匹配的选择字段。

- `codex_review {"task_id":"T","operation_id":"rev-1","target":"uncommittedChanges"}`
- `codex_review {"task_id":"T","operation_id":"rev-2","target":"baseBranch","branch":"main"}`
- `codex_review {"task_id":"T","operation_id":"rev-3","target":"commit","commit":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}`
- `codex_review {"task_id":"T","operation_id":"rev-4","target":"custom","instructions":"Focus on error handling"}`

`codex_review` 的 `target` 默认为 `uncommittedChanges`，不附带额外字段。字段 `branch` 在目标为 `baseBranch` 时必填，字段 `commit` 在目标为 `commit` 时必填，字段 `instructions` 在目标为 `custom` 时必填。该工具映射到原生的内联 `review/start`。服务器会先查找回执，如果新的 `operation_id` 带有与目标不符的字段，会在受理请求或启动新的原生工作之前拒绝调用。已有回执、通过别名精确关联的操作标识、结果不确定的记录和过期标识的墓碑记录都会保持原样。对于普通的旧版回执，参数相同则返回已保存的结果，参数有变则报告冲突，过期后仍不得复用操作标识。下面的提交审查示例会向原生 `review/start` 发送请求，其中 `delivery` 为 `"inline"`，`target` 为 `{"type": "commit", "sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}`。

```json
{"task_id": "TASK", "operation_id": "OPERATION_ID", "target": "commit", "commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}
```

**发现与导入原生会话（`codex_list` `source: "native"` 和 `codex_import`）。** 两者均要求使用 `full` 工具集，必须在 `workdir` 和 `project_id` 中二选一，并支持布尔型 `archived` 选择参数（默认 `false`）。`core` 工具集不授权发现或导入原生会话。

- **被动发现（`codex_list` `source: "native"`）。** 要求传入 `workdir` 或 `project_id`，接受可选的 `archived`（`false`）、`limit`（`1–200`，默认 `50`）和 `cursor`，不接受 `view`。列出持久化的根对话，绝不登记归属方或项目，也不会导入、发送提示、恢复、加载线程或启动工作。结果仅保留规范路径与项目 `cwd` 完全一致、`source` 属于 `cli`、`vscode`、`exec` 或 `appServer`、无父线程或附着线程、`ephemeral: false` 且 `archived` 状态匹配的会话。响应返回 `source: "native"`、`sessions` 和 `next_cursor`，其中 `sessions[].id` 与 `sessions[].thread_id` 指向同一原生根 ID。同一查询下请将 `next_cursor` 原样作为 `cursor` 传回直至为 `null`，即使中间页为空也继续传递。若项目、连接或范围变化，请跟随重启指引。
- **导入要求（`codex_import`）。** 要求传入一个项目选择器（`workdir` 或 `project_id`）、已停止的原生根对话 `thread_id`、`confirm_stopped: true`（确认该对话已在所有其他 Codex 客户端中停止，传入 `confirm_stopped: false` 时返回 `invalid_arguments`，消息为 `Confirm that this conversation is stopped in other Codex clients before importing it`）以及新的 `operation_id`。可选参数 `access`（`read` 或 `write`）、`approval_mode`（`inherit`、`ask` 或 `approve_for_me`）和 `archived`（`false`）仅用于 `codex_import`。新导入时省略它们会默认使用 `write` 和 `inherit`。已保存的操作键会区分省略与显式传入的值。进行需要人工监督的检查时，请先明确确认对话已在其他客户端中停止，再显式传入 `access: "read"` 和 `approval_mode: "ask"`。

  ```json
  {"project_id":"PROJECT_ID","thread_id":"THREAD_ID","confirm_stopped":true,"access":"read","approval_mode":"ask","operation_id":"OPERATION_ID"}
  ```

  线程必须通过根身份校验、规范 `cwd` 精确匹配、`canAcceptDirectInput` 不为 `false`、状态为 `idle` 或 `notLoaded`，且最新回合已结束或无回合。新导入会对照目录校验模型和推理强度。非归档导入还会核验无活动或未核验的目标、队列为空，并在 `idle` 时确认无后台终端。
- **已归档历史。** 传入 `archived: true` 时，已归档对话可用于发现和导入。原生归档会拒绝目标和队列读取，因此已归档导入会跳过这些检查，并保持未加载状态（`status: "archived"`）。
- **已有注册与归属。** 若根线程已在所选精确项目中登记、归档状态匹配、处于非活动状态（`archived: true` 时为 `archived`，否则为 `idle` 或终态）、无队列预留或不确定状态，且未被隔离，导入会返回现有任务并附上 `already_registered: true`。此时省略 `access` 或 `approval_mode` 会保留已登记任务的当前偏好，显式传入的值则必须匹配（否则拒绝）。项目冲突、非根归属、活动状态或归档状态不匹配，或处于隔离状态时，会失败并返回 `scope_unverified` 或 `state_conflict`。新登记的导入会返回 `already_registered: false`（已归档时保持未加载，否则在已停止前提下恢复）。登记后的恢复若失败或结果不确定，任务可能仍保留为已登记状态。请使用 `codex_get` 和 `codex_resume` 检查并恢复，不要重新创建。
- **账号范围与旧历史限制。** 在 Codex `0.180.0` 及更新版本上，原生列表、导入查找以及显式请求的 `codex_subagents` `refresh: true` 会发送 `currentAccountOnly: true`（定向查找时同时发送 `includedThreadIds`），且绝不放宽被拒绝的筛选条件。该参数属于原生可见性筛选，既不证明账号身份，也不保证隔离全部共享本地历史。较旧的 `0.167.0` 省略这些参数，保留项目、谱系与归属检查，并通过 `thread/list` 翻页扫描（最多 100 页，每页 100 条），不会改用直接按 ID 读取。任务组安全扫描始终不带账号筛选，以便仍能看到所有子代理。观测到 `account/updated` 或成功的 `account/login/completed` 通知时（排除 `success: false`，以及受支持已审核构建上已知同归属方的 `workspaceRoutingReady`），服务器会失效实时会话授权、待处理表单和受影响游标，在不确定期间保留工作区占用，且不存储任何原始账号机密。上述机制不涵盖无人值守或未被观测到的账号切换。切换账号后请省略 `cursor` 重新开始原生列表。受阻或授权被撤销的任务需使用新的 `operation_id` 显式调用 `codex_resume`，支持时会在重新接入前复核根会话成员可见性。

## Git 工作树

要让两个任务同时处理同一个仓库，每个任务都需要自己的文件夹。Git 工作树（worktree）就是这样的文件夹，它是同一仓库在独立分支上的另一份检出目录。`codex_worktrees` 会准备工作树，将它登记为项目，并将任务结果整理成可供审核的补丁。它绝不会合并、推送、删除未保存的工作或强制执行任何操作。

除 `inspect` 外，所有操作默认都关闭。即使未启用此设置，`inspect` 仍然可用，其他操作会失败并返回 `worktrees_disabled`（`Managed worktree actions require worktrees = true in the settings file; inspect remains available`）。要启用这些操作，请将 `worktrees = true` 写入[设置文件](configuration.zh-CN.md)，然后重启 broker。需要 Git 2.36 或更新版本。

| `action` | 参数 | 作用 |
|---|---|---|
| `plan` | `repo`（绝对路径）或 `project_id`，以及 `name`（1–64 个字符，可用字母、数字、`.`、`_` 或 `-`。不能以 `.` 或 `-` 开头，不能包含 `..`，不能以 `.` 或 `.lock` 结尾）、`base`（`HEAD`） | 预览将创建的内容，包括文件夹、分支 `codex/NAME`、基准提交、共享的 Git 目录和 `plan_id`。不会做任何更改 |
| `create` | 与 `plan` 相同，另加 `plan_id` 和 `operation_id` | 如果自生成计划以来没有变化，就创建工作树，并返回其 `project_id` |
| `inspect` | `project_id` 或 `path`，以及 `offset`（0）、`limit`（50） | 工作树的状态，包括分支、当前 HEAD、未保存的修改、正在使用它的任务和未完成的操作 |
| `handoff` | `task_id`（指定工作树中的任务，要求其回合已结束） | 将相对基准提交的修改保存为补丁产物，并返回相应引用 |
| `cleanup` | `project_id`、`operation_id`、`keep_branch`（默认 false） | 移除受管工作树的文件夹及其分支（设置 `keep_branch: true` 可以保留分支） |

默认在仓库的父目录中创建 `REPO.worktrees/NAME` 文件夹，除非 `worktree_root` 指定了其他位置。新项目的使用方法与其他项目相同，调用 `codex_start` 时传入它的 `project_id` 即可。同一仓库的两个工作树是不同的项目，可以同时运行任务。

**Codex 无法在工作树内使用 Git。** 工作树的 Git 数据保存在主仓库的 `.git` 文件夹中。这个文件夹在工作树项目之外，因此也在 Codex 沙箱之外。Codex 可以编辑文件和运行测试，但在这里运行 `git status`、`git diff`、`git log`、`git add` 和 `git commit` 都会失败并提示 "not a git repository"。Codex 无法单独为某个任务授予对该文件夹的只读访问权限，服务器也不会扩大沙箱范围。交付物是 `handoff` 生成的补丁。`plan` 和 `inspect` 会在 `shared_resources` 下列出共享文件夹，并标明 `task_access: "not_granted"`。

**交付补丁**包含相对基准提交的所有更改，包括 Git 未忽略的新文件（因此请用 `.gitignore` 忽略构建输出）。补丁上限为 1 MiB，作为任务最新回合的产物保存。读取时调用 `codex_evidence`，传入 `view: "artifact"` 和返回的 `artifact_id`（请跟随返回的工具集感知链接，不要自行猜测操作名），得到的内容采用 base64 编码。交付操作不会更改工作树及其索引。

**有任务在主检出目录中工作时**，`create`、`handoff` 和 `cleanup` 会被拒绝，`inspect` 会将工作树的修改情况报告为未知。

```text
Worktree changes need the main checkout to be idle. Blocking tasks: TASK_ID.
```

这是一条安全规则。服务器自己使用的 Git 在沙箱外运行，而主检出目录中的任务可以更改仓库的 Git 配置。为确保服务器绝不会执行此类任务暗中写入配置的命令，服务器会等到没有任务在该目录中工作时才继续。在 Linux 上，主检出目录中残留的沙箱进程也算作仍在工作。

**服务器使用的 Git 受到限制。** 它会忽略系统和个人 Git 配置，禁用钩子和文件系统监视器，并始终自行明确指定工作树的 Git 目录。若仓库可能使 Git 运行命令或从其他地方读取数据，服务器会拒绝操作并给出易懂的提示，这时请手动准备工作树。此类情况包括过滤器（含 Git LFS）、引入其他配置或按条件引入配置、稀疏检出、部分克隆、备用对象库以及会运行程序的设置。目标文件夹或其上级目录中有符号链接时，操作也会被拒绝。

**清理不会删除任何可能尚未保存的工作。** 如果仍有任务在使用工作树，或其中还有已修改的文件、新文件或被忽略的文件，服务器会拒绝清理。Git 索引标记可能隐藏修改或子模块内存在文件时也会拒绝清理。如果分支上还有基准版本中没有的提交，只有指定 `keep_branch: true` 才会移除文件夹，分支会保留。如果 `create` 或 `cleanup` 被中断，文件夹会保持占用，重启后也一样，直到你用 `inspect` 查看了其中的实际内容。

**在终端中**也可以通过 `python3 server.py worktree plan|create|inspect|handoff|cleanup` 使用同一辅助工具（见 `--help`）。它与服务器共用一把锁，却看不到服务器的任务。请确保只在没有 Codex 任务使用主检出目录时运行它。

## 计划

计划让主代理可以一次说明若干步骤及其先后顺序，例如“在两个工作树中分别分析两种方案，然后实现其中一种，再进行审查”。`codex_plans` 仅在标准 `full` 工具集中提供（`core` 会隐藏该工具）。从 `core` 切换到 `full` 需要明确授权、重启并使用 `--tool-profile full` 重新连接。已存回执查找仍会优先执行。服务器会在前置步骤成功后按常规限制启动下一步，绝不会自行重试、合并、部署或替主代理做决定。

| `action` | 参数 | 作用 |
|---|---|---|
| `validate` | `spec`（无需操作键，拒绝 `operation_id`） | 校验依赖图并解析各 `start` 范围，不创建任务、不授予权限、不登记项目、不预留工作区、不调度工作，也不调用 Codex |
| `submit` | `spec`、`operation_id` | 校验并保存计划、登记解析后的起始项目，并可通过常规任务受理流程立即启动实际付费的 Codex 工作 |
| `inspect` | `plan_id` | 查看每一步的状态、受阻原因和下一步建议 |
| `list` | `offset`（0）、`limit`（20） | 计划列表，最新计划排在前面 |
| `cancel` | `plan_id`、`operation_id` | 阻止新步骤启动，并要求中断正在运行的步骤。`cancel` 返回时，运行中的步骤可能还在收尾 |

计划（`spec`）必须包含 `version: 1`、`name`（最多 64 个字符）和 1 至 16 个 `nodes`，另可指定 `max_parallel`（1 至 4，默认 2）和可选的 `needs_resolution`（省略，或原样回显计算出的无序节点 ID 对）。规范化计划总大小不得超过 65,536 个 UTF-8 字节（按含转义的紧凑 JSON 计量）。

建议先用无需操作键的 `validate` 预览，并在 `action: "start"` 节点上显式传入只读且需人工审核的 `settings`。

```json
{"action": "validate", "spec": {"version": 1, "name": "inspect-parser", "nodes": [
  {"id": "a", "action": "start", "target": {"project_id": "PROJECT_ID"}, "prompt": "Inspect the parser and report findings.", "settings": {"access": "read", "approval_mode": "ask"}},
  {"id": "review", "action": "review", "after": ["a"], "target": {"node": "a"}}
]}}
```

仅在获得明确授权后，再携带全新的 `operation_id` 提交完全相同的 `spec`。每次 `submit` 都可能按常规预算、范围、身份与审批规则立即启动付费的 Codex 工作。

```json
{"action": "submit", "operation_id": "plan-inspect-1", "spec": {"version": 1, "name": "inspect-parser", "nodes": [
  {"id": "a", "action": "start", "target": {"project_id": "PROJECT_ID"}, "prompt": "Inspect the parser and report findings.", "settings": {"access": "read", "approval_mode": "ask"}},
  {"id": "review", "action": "review", "after": ["a"], "target": {"node": "a"}}
]}}
```

多起始节点计划可在各自的工作树或项目中并行运行独立分支，再进入依赖它们的审查步骤。

```json
{"action": "submit", "operation_id": "plan-1", "spec": {"version": 1, "name": "parser-fix", "max_parallel": 2, "nodes": [
  {"id": "a", "action": "start", "target": {"project_id": "WORKTREE_A"}, "prompt": "Fix the parser bug with approach A and add tests."},
  {"id": "b", "action": "start", "target": {"project_id": "WORKTREE_B"}, "prompt": "Fix the parser bug with approach B and add tests."},
  {"id": "review", "action": "review", "target": {"node": "a"}, "after": ["a", "b"], "prompt": "Review approach A in this worktree. If you need authorized context from the controller, call ask_parent."}
]}}
```

**`validate` 的返回值。** 响应包含 `action: "validate"`、`plan_id`（规范化计划的 SHA-256）、`existing`（该完全一致的规范化计划是否已保存，若计划 ID 已被清理则会失败并返回 `operation_expired`）、`max_parallel`、`nodes` 和 `conflicts`。`nodes` 中的每项列出 `id`、`action`、`after`、`start_node`（所属起始节点）、`scope`（解析后的 `project_id` 和 `workdir`）以及 `settings`（预期或请求的设置与默认起始值 `access: "write"`、`approval_mode: "inherit"`、`collaboration_mode: "default"` 合并后的预览，未设置的 `model`、`effort` 和 `service_tier` 为 `null`）。`validate` 不执行任何步骤、不创建预留，也不会在 `start` 实际运行前核验真实访问权限或可用性。

**范围检查与漂移。** 受理时会解析各起始项目，项目发生变更时不会重定向（`invalid_target`）。在受理、派发和原生写入期间，服务器会持续复核已接受的项目路径、`project_id`、`task_id`、`thread_id`、`native_cwd` 以及实时会话绑定。若项目或对话在执行前发生变化，受理或写入前检查会以 `scope_unverified` 拒绝该步骤。

**实时争用。** `validate` 在 `conflicts` 中报告当前的 `workspace_busy` 和 `max_tasks` 状态，附带 `nodes` 和通用 `message`，绝不暴露其他项目的标识、路径或错误。这些实时状态不会使计划变为非法。

**起始节点的 `settings`。** 可选的 `settings` 作为对象直接写在 `action: "start"` 的节点上（不存在嵌套的 `start` 对象）。`settings` 要求 `minProperties: 1`，拒绝未知字段，`send` 和 `review` 节点也拒绝传入 `settings`。六个类型化字段为 `access`（`"read"` 或 `"write"`）、`approval_mode`（`"inherit"`、`"ask"` 或 `"approve_for_me"`）、`collaboration_mode`（`"default"` 或 `"plan"`），以及长度 1 至 128 个字符的非空可打印字符串 `model`、`effort` 和 `service_tier`。省略的字段不会写入保存的规范化计划，仅在执行时应用默认值（`write`、`inherit`、`default`，未指定的模型选项延后确定）。显式指定的 `settings` 会改变规范化计划及其 `plan_id`，省略时则保留原有 `plan_id` 和重放行为。每次节点实际执行时，服务器会重新核验项目范围、项目登记、真实访问权限以及模型、推理强度和服务层级的可用性。

| 节点字段 | 含义 |
|---|---|
| `id` | 必填。简短的名称，可用字母、数字、`.`、`_` 或 `-`，最多 32 个字符 |
| `action` | 必填。取值为 `start`（新任务）、`send`（后续指令）或 `review`（代码审查） |
| `target` | 必填。对于 `start`，使用 `{"project_id": ...}` 或绝对路径 `{"workdir": ...}`。对于 `send` 和 `review`，使用 `{"node": ID}` 指向经 `after` 链条到达的直接或间接前置 `start` 节点 |
| `prompt` | 新建的 `start` 和 `send` 节点必填且不得为空（仅 `review` 可省略 `prompt` 或传入空字符串，已保存的旧版空提示仅在身份核验时可读），最多 16,384 个 UTF-8 字节（按字节而非字符计算，例如 `6,000` 个汉字可能占 `18,000` 字节并超过上限）。保存至执行前，因此提示词和 `settings` 均不得包含任何看起来像密码、令牌或密钥的内容 |
| `settings` | 仅 `start` 节点可选（`access`、`approval_mode`、`collaboration_mode`、`model`、`effort`、`service_tier`）。`send` 和 `review` 均拒绝 |
| `after` | 可选，列出本步骤直接依赖且必须先成功完成的其他步骤 `id`。仅直接依赖会参与 `handoff` 引用 |
| `priority` | 整数 `-10` 至 `10`（默认 `0`）。优先级较高的步骤先启动，等待时间较长的步骤会自动提权以免饥饿 |
| `on_failure` | `stop`（默认）在失败（包括派发前的同步失败）后将后续 `pending` 和 `ready` 步骤标记为 `skipped`（原因 `plan_stopped`）。`continue` 仅跳过依赖该步骤的后续步骤 |
| `handoff` | `true`（默认）仅针对同一工作区的直接前置依赖附加有界引用块（`2,048` 字节，每项直接依赖最多 `64` 个产物，仅含任务、结果和产物 ID，绝不含正文）。生成的交接文本本身绝不触发或授权执行。跨项目引用会被扣留（`References from other projects are withheld.`）。原生 Codex 应通过 `ask_parent` 请求获准摘录，绝不能指示子代理直接调用 MCP 或跨项目读取 |

**依赖图校验与实时争用。** 语义依赖图校验失败会返回 `invalid_arguments` 并附带 `details.plan_error`（`invalid_plan`、`cycle`、`unknown_dependency`、`duplicate_id`、`same_workspace_parallel`、`too_large` 或 `invalid_target`）。部分前端参数校验返回的 `invalid_arguments` 可能不含 `details.plan_error`。无先后顺序的步骤不能使用相同或相互重叠的解析后工作区（包括混用 `project_id` 和 `workdir`），请通过在 `after` 中添加依赖，或改用独立项目及 [`codex_worktrees`](#git-工作树) 工作树来修正依赖图。实时的 `workspace_busy` 和 `max_tasks` 状态会出现在 `validate` 的 `conflicts` 数组中，并在 `submit` 时让等待步骤保持在 `ready`，既不会将计划判为失败，也不占用并行名额。

**判定步骤成功**需要同时满足三个条件。该回合已在 Codex 中完成，子代理已成功完成工作，且没有请求在等待答复。仅有 Codex 接受请求还不够。如果回合失败、被中断、因所在任务组的[预算](#任务组用量与预算)限制而停止，或在派发前未通过受理或范围检查（例如 `invalid_target` 或 `scope_unverified`），这一步就会失败。

**派发前的同步失败。** 如果某一步在派发开始前同步失败，调度器会停止继续按当前决策批次启动后续步骤，转而重新计算跳过与派发决定。若该节点配置为 `on_failure: "stop"`，后续的 `pending` 和 `ready` 步骤会以原因 `plan_stopped` 被跳过。

**常规受理规则。** 每一步都遵循项目占用、残留进程检查、预算和 `max_tasks` 限制。因文件夹被占用或并发名额已满而暂无法启动的步骤会保持 `ready`，在下次发生变化时再尝试启动，不计作失败。每一步对应的任务与其他任务一样，会将问题和审批请求交给主代理，计划会等待答复。

**结果未知时**，例如步骤运行期间发生回复丢失或重启，步骤状态变为 `uncertain`。它仍占用一个名额，后续步骤会等待，服务器不会为它重新启动任何工作。`inspect` 会指出对应任务。请对该任务调用 `codex_resume`，待任务结果明确后，计划就会继续。

**回合归属。** 只有当服务器能确定某个 Codex 回合属于该步骤时，才算步骤已启动，依据可以是 Codex 返回的回合 ID，也可以是服务器发出这一步的请求后才开始的回合。无论是本任务还是同组其他任务中原先就有的回合，都不算在内。如果任务的[目标](#设置与子代理)或队列可能自行启动新回合，这样的新回合也不算在内。此时若包含回合 ID 的回复丢失，步骤会保持 `uncertain`，因为服务器不会擅自把最新回合当成该步骤的回合。

**结束一直受阻的计划。** 有时，服务器始终无法获知哪个回合属于某个步骤，因此 `codex_resume` 也无法确定该步骤的结果。请亲自读取任务历史，停止任务组，然后用 `cancel` 取消计划，并用 `codex_delete` 删除该步骤对应的任务。这样，该步骤就会以 `cancelled` 状态结束，原因为 `task_deleted`，计划也就可以结束。该步骤不会被记录为成功。

在 `inspect` 中可能看到以下步骤原因。

| 原因 | 含义 |
|---|---|
| `cancelled_before_dispatch` | 计划在步骤发出前已取消 |
| `cancelled_before_execution` | 取消计划时步骤正在发送，记录显示没有执行任何工作 |
| `plan_stopped` | 配置了 `on_failure: "stop"` 的步骤失败（含派发前同步失败）并阻止后续启动 |
| `task_deleted` | 计划取消后，该步骤的任务已被删除，结果仍然未知 |
| `not_started` | 该步骤的任务[未送达 Codex](#未送达-codex-的任务) |

**在 `ask_parent` 请求上查看 `handoff_from`。** 在该节点的活跃回合中，针对经 `ask_parent` 生成的精确实时 `parent_question`，`codex_plans` 的 `action: "inspect"` 可在 `nodes[].pending_requests[]` 中附上 `handoff_from`，列出符合条件的直接前置依赖节点 ID 数组。`handoff_from` 仅作指引，绝不授予权限，绝不提供答案，也不会写入 `submit` 或 `cancel` 回执（两者均省略指引）。回答时请在 `nodes` 中查找每个列出的节点 ID，跟随其固定的 `result_ref` 工具与参数（`codex_evidence` 的 `view: "result"`），核对其中获准的同项目上下文，再用 `pending_request_id` 和仅包含获准摘录的 `response.text` 调用 `codex_respond`。缺少上下文时切勿作答，也切勿绕过审批、假定子任务可直接访问 MCP 或披露跨项目信息。遇到作用域过期、观测到账号切换、内存核验丢失、broker 重启、计划结束、`cancel_requested`、`handoff: false`、待处理审批（或任何非 `ask_parent` 请求），或前置依赖证据不完整、缺失、过期或为空（`agent_claims`、`observed_commands`、`reported_changes`、`artifacts` 计数全为零且 `terminal_preview.summary` 为空）时，服务器不会附上 `handoff_from`。`inspect` 严格以只读方式读取证据，绝不会创建或修复缺失、损坏的证据索引，对于未建索引的大型结果（超过 `16 KiB`）也可能不附上 `handoff_from`。已有回执与计划正文身份保持不变，也不会自动启动任何工作。

**等待或调度期间的账号变更。** 观测到 `account/updated` 或成功的 `account/login/completed` 通知（排除 `success: false` 及受支持已审核构建上已知同归属方的 `workspaceRoutingReady`）后，服务器会撤销实时会话授权、待处理表单和受影响的游标，丢弃过期的排队通知，并以 `-32601` 拒绝过期的传入请求，同时在不确定期间保留工作区占用。等待和计划调度期间会再次触发作用域复核，你可能需要使用新的 `operation_id` 显式调用 `codex_resume` 核验受阻任务。

**结果。** `inspect` 会为每一步显示 `status`（`pending`、`ready`、`dispatching`、`running`、`succeeded`、`failed`、`uncertain`、`cancelled`、`skipped`）、`task_id` 和 `turn_id`、`result_ref`、等待或被跳过的原因、待处理请求以及 `next_steps`。计划的 `outcome` 为 `running`、`blocked`、`succeeded`、`failed` 或 `cancelled`。步骤对应的任务中会显示 `plan_id` 和 `plan_node_id`。

**同键重放。** 再次提交完全相同的规范化计划会返回已保存的计划，不会生成第二份。`submit` 调用本身遵循常规 `operation_id` 重放规则。已经结束的计划一旦被清理，就不能再沿用原来的标识运行，请为它指定不同的 `name` 作为新计划运行。

## 扩展输入

`codex_start`、`codex_send`（仅 `follow_up` 和 `steer`，不含 `delegate`）和 `codex_queue`（`add`/`update`）接受以下字段。

| 字段 | 含义与限制 |
|---|---|
| `context_files` | 最多 20 个 UTF-8 文本文件，以相对于项目的路径指定。文件内容会作为上下文加入提示词。每个文件上限为 262,144 字节（256 KiB），总计上限为 524,288 字节（512 KiB），两者均可等于上限。大小按磁盘上的字节数计算（开头的 UTF-8 字节顺序标记会计入上限并保留）。超过总上限时，调用会失败并返回 `invalid_arguments`（`Combined context files exceed 512 KiB`）。如果文件不是有效的 UTF-8 文本，服务器会在执行任何操作之前拒绝调用，返回 `invalid_arguments`（`Context file "notes/bad.txt" is not valid UTF-8 text`，其中会使用传入的项目相对路径，绝不显示文件内容，`retryable: false`、`uncertain: false`）。此时不会向 Codex 发送任何内容，不会创建任务，也不会占用工作区，任务状态保持不变。由于上下文文件检查在受理预留 `operation_id` 之后于 `codex_start`、`codex_send` 和 `codex_queue`（`add`/`update`）内部执行，这些拒绝会保存在对应的 `operation_id` 下，修正后需改用新标识（这与受理前被拒绝且不会占用 `operation_id` 的 schema 和参数校验失败不同）。`codex_send` 的 `mode: "delegate"` 拒绝 `context_files`、`images`、`skills` 和 `output_schema` |
| `images` | 最多 10 个相对于项目的路径，扩展名为 `.png`、`.jpg`、`.jpeg`、`.webp` 或 `.gif`（不区分大小写），每个文件最多 20 MiB。不能传入 URL 或图片数据。Codex 读取前，服务器会先将图片复制到私有存储中 |
| `skills` | 最多 10 个由 `codex_options`（`kind: "skills"`）列出的精确已启用技能名称（不接受路径）。每个名称必须能唯一确定一个已启用的技能，并在使用时重新校验 |
| `output_schema` | 最终答复的 JSON Schema（仅适用于 `codex_start` 和发送后续指令的 `codex_send`。新的 `mode: "steer"` 和 `mode: "delegate"` 调用会拒绝 `output_schema`，包括 `{}`） |

所有路径都必须位于项目内。符号链接会被拒绝。

## 任务状态

| 状态 | 含义 |
|---|---|
| `starting` | 某项操作正在等待 Codex 确认 |
| `queued` | 一条排队指令正在等待运行 |
| `running` | 有一个回合正在运行 |
| `waiting` | 有问题或审批请求需要答复 |
| `interrupting` | 已请求中断，正在等待确认 |
| `completed` | 最新回合成功结束 |
| `failed` | 任务创建失败或最新回合失败，见 `error` 和事件记录 |
| `interrupted` | Codex 已确认中断 |
| `needs_resume` | 与 Codex 的连接已断开，请调用 `codex_resume` |
| `uncertain` | 确认消息丢失，重试前请先检查 |
| `idle` | 已加载，当前没有正在运行的回合 |
| `archived` | 请先用 `codex_organize`（`action: "restore"`，仅限 `full`）恢复，再遵循恢复指引 |
| `deleted` | 原生历史记录已删除，审计记录仍保留 |

只要任务本身或任何已知子代理正在活动、排队或等待恢复，`family_status` 就为 `active`。

### 项目为何一直被占用

只要项目中还有任务可能修改文件，项目就会保持占用。即使回合已经结束，也可能出现这种情况。`codex_get` 会在 `workspace_claims` 中列出占用原因。

| 占用类型 `kind` | 占用条件 | 解除条件 |
|---|---|---|
| `turn` | 某个回合正在启动或运行 | 回合结束，或 `codex_resume` 通过 Codex 的历史记录确认回合已经结束 |
| `queue` | 队列中有等待执行的指令，或某次添加指令的操作可能已生效 | Codex 的队列为空，且没有从该队列启动任何工作 |
| `goal` | 有活动的原生目标 | 目标已暂停、受阻、已完成或已清除 |
| `uncertain` | 某项操作的确认消息丢失 | `codex_resume` 已核查 Codex 实际做了什么 |
| `background` | 存在后台终端、状态尚未查明的子代理，或在 Linux 上发现了[残留进程](#linux-上的残留进程) | 上述情况均已消除 |

通常无需手动处理占用。每个回合结束时，服务器会询问 Codex 项目中是否还有工作可能运行（队列、目标、后台终端、子代理），并解除 Codex 已确认结束的每一项占用。只要仍有占用，就会每隔几秒重新检查。没有待解除占用的 broker 不会发起此类调用。

在占用解除前，同一文件夹、其子目录或上级目录中的第二个独立任务都会被拒绝。如果检查尚在进行，调用会先等待检查完成，最多等 5 秒。拒绝消息会说明是什么占用了项目。

```text
Another task is active in this project. Use a separate project/worktree or finish it first. Blocking workspace claims: task TASK_ID [background=active]. Inspect codex_get for workspace_claims. For task TASK_ID, use codex_terminals to list, then terminate each process_id or clean. Use codex_resume with a new operation_id to re-check native state.
```

消息会指出分别用哪个工具解除各类占用。用 `codex_terminals` 处理 `background`，用 `codex_goal` 处理 `goal`（只有用户要求时才能更改目标），用 `codex_queue` 处理 `queue`。占用原因消失后，项目会自动释放。

占用记录保存在数据库中，broker 重启后依然有效。只有 Codex 确认没有剩余工作可运行时，服务器才会解除占用，绝不会凭超时或猜测解除。如果已安装的 Codex 缺少检查所需的可选功能，占用就会保留。

### Linux 上的残留进程

Codex 在沙箱进程内运行每条命令。在 Linux 的 Codex 0.167.0 上，即使 Codex 已报告命令终止、broker 已停止，或命令通过 `nohup ... &` 自行脱离，这类进程仍可能继续运行并向项目写入内容。此时 Codex 已不再列出它。

因此，在 Linux 上，服务器会在释放项目前自行检查进程列表。它只查找属于你的用户账号、且命令行中提到项目文件夹、其子目录或上级目录的 Codex 沙箱进程。它绝不会主动停止进程。

- **只要还有这类进程，项目就会保持占用。** `workspace_claims` 会显示一条 `background` 占用记录，其中有 `source: "os_process_scan"`、最多十个 `pids` 和 `processes_total`。例如，拒绝消息可能如下所示。

  ```text
  1 Codex sandbox process is still running in this project (PID 1234). Codex no longer tracks them. Stop them with kill PID; the project is then freed automatically.
  ```

- **这些进程消失后，无需再次调用，项目就会自动释放。** 服务器起初每 5 秒检查一次，如果一直没有变化，检查频率就会逐渐降低，间隔最长为 5 分钟。`codex_start` 因项目被占用而受阻时会立即复查，调用 `codex_resume` 也会立即复查，因此停止进程后不用等待。
- **即使没有任务占用该文件夹，新的独立任务也会被拒绝。** 例如，进程可能由 Codex CLI 启动，也可能是旧版本遗留的进程。这时消息会以 "No task accounts for them." 结尾。
- **这项检查绝不会阻止同一对话中的后续指令。** 这些进程可能就是该对话自己的进程，例如它启动的开发服务器。对分叉或导入的对话，在它通过本服务器实际在该文件夹中运行过工作之前，都按新对话处理。
- **重启警告单独处理。** 无论本项检查发现了什么，`processes_unverified` 仍需显式调用 `codex_resume` 才能解除。

这项检查只能尽力识别残留进程。它根据进程名识别 Codex 沙箱，已用 Codex 0.167.0 测试过，无法发现已脱离沙箱的进程。文件夹名称会先按原样比较，必要时还会在解析符号链接后再次比较。

如果无法读取进程列表，服务器就无法判断情况，会保留项目占用，绝不会猜测。此时占用记录会带有 `reason: "process_check_unavailable"`，并在消息中说明这一点。

```text
The process list could not be read; workspace ownership is kept. Run doctor; set sandbox_process_check = false to turn the check off.
```

在进程列表变得不可读之前已发现的进程仍会计入统计。此时占用记录中会有 `partial: true`，其中的 `processes_total` 可能低于实际数量。

服务器报告的每项计数（见 `os_process_check`，可在 `process_state` 和核对报告中查看）都会带上扫描时间 `checked_at`。如果扫描之后 Codex 又启动或停止了某项工作，计数就会显示为 `reason: "not_checked"` 和 `processes_total: null`，这样上次扫描得到的零值就不会被当作当前值显示。macOS 和 Windows 上没有这项检查，本节内容均不适用。

要关闭检查，请将 `sandbox_process_check = false` 写入[设置文件](configuration.zh-CN.md)，然后重启 broker。由这项检查引起的占用将被解除。如果你经常在服务器使用的文件夹中自己运行 Codex CLI，可以考虑关闭此项，因为 CLI 的命令同样会占用文件夹。

### 重启或更新之后

broker 停止、崩溃或更新时，它启动的 Codex 进程也会结束。新的 Codex 进程对旧进程启动过的命令一无所知。因此，服务器会区分以下两种情况。遇到 `thread/closed` 事件、`notLoaded` 状态更新，或设置缺失、相互冲突时，受影响线程的实时信任同样会被清除，相关实时审批随之过期。桥接服务在继续写入前要求重新核验（可以自动重新打开，`codex_resume` 是显式恢复路径）。已过期的审批不能重发。

**当时没有工作在运行。** 任务已结束，记录中没有运行中的回合或后台终端。此时服务器会自行复查任务的占用记录。它只读取 Codex 已保存的对话信息，包括状态、最新回合、目标和队列，不会加载、恢复或启动任何工作。如果最新回合已结束，也没有活动的目标或排队指令，项目就会释放。从 0.1.x 更新后通常属于这种情况，已完成的旧任务无需处理。

**当时仍有工作在运行。** 失去联系时，任务仍有运行中的回合或后台终端。这些命令可能在旧的 Codex 进程结束后仍然存活，并继续向项目写入内容。从服务器这端无法核实这一点，因此项目会以 `processes_unverified` 为由保持占用，任务记录中也会增加 `process_state`。

| 字段 | 含义 |
|---|---|
| `previous_backend_unverified` | `true` 表示无法核实重启前的命令 |
| `acknowledged` | 值为 `false`，直到对该任务调用 `codex_resume` |
| `acknowledged_turn_status`、`acknowledged_event_seq` | 由上述调用设置，分别记录最新回合是如何结束的，以及此次确认覆盖到任务事件历史中的哪个位置。早于该位置的内容不会再次触发警告，新的回合或后台命令则会 |
| `commands_preview`、`commands_truncated` | 最多列出五条当时已知正在运行的命令（已缩短并隐藏敏感信息），并说明是否还有更多命令 |

请查看系统进程列表，停止残留进程，然后对该任务调用 `codex_resume`。只有这次显式调用才能解除这项占用。此后任务为 `idle`，`turn_status` 会说明意外中断的回合如何结束，通常为 `interrupted`。这次调用只记录你已经查看过（`acknowledged: true`），无法证明进程都已退出。[核对报告](#核对报告)会继续将 `processes_unverified` 列在 `unknown` 下，直到下一回合开始。子代理如果有这类记录，整个任务组都会保持占用，直到该子代理本身被恢复。如果任务已经归档，请先恢复（调用 `codex_organize` 并指定 `action: "restore"`，仅限 `full`），或将它删除。拒绝消息会指出是哪个任务，并列出两种处理方法。`core` 工具集需显式交接给 `full`。

在 Linux 上，`process_state.os_process_check` 会显示服务器能在项目中看到的残留进程数，供你判断。计数为零是好迹象，但无法证明所有进程都已退出，因为服务器只能看到 Codex 自己的沙箱进程。

复查后仍然保留的占用记录会带有以下原因之一。

| `reason` | 含义 | 处理方法 |
|---|---|---|
| `processes_unverified` | 重启前的命令可能仍在运行 | 检查进程列表，然后调用 `codex_resume` |
| `conversation_not_loaded` | 已保存的最新回合没有结束 | 调用 `codex_resume` 并查看 `codex_history`，再发送新的工作 |
| `stored_state_unavailable` | Codex 拒绝读取或无法读取已保存的对话，工作区仍被占用 | 查看 `codex_get` 和 `codex_history`，然后重试 `codex_resume`，并使用新的 `operation_id`。见[对话已不存在的任务](#对话已不存在的任务) |
| `native_state_unavailable` | 已读到对话，但未能读取其目标、队列或终端 | 查看 `codex_history`，然后重试 `codex_resume`，并使用新的 `operation_id` |
| `native_state_changed` | 对话在检查期间变为活动状态 | 无需操作，等待下次检查判定 |

与对话一起保存的子代理也遵循相同规则。只要还有一个子代理未被确认已停止活动，整个任务组就会保持占用。如果检查因同一原因反复失败，重查间隔会从每 5 秒一次逐渐延长至最长每 5 分钟一次。结果没有变化时不会写入任何内容。`codex_resume` 会立即复查。

### 未送达 Codex 的任务

如果服务器在创建任务后、Codex 打开相应对话前停止，该任务就没有 `thread_id`，并保持 `needs_resume`。服务器总是在要求 Codex 启动任何回合之前先保存对话 ID，因此没有对话 ID 的任务不可能运行过任何工作。此时 `codex_resume` 会直接结束任务，无需联系 Codex。

| 字段 | 值 |
|---|---|
| `status` | `failed` |
| `native_conversation` | `not_started` |
| `message` | `Codex never started this task; nothing ran.` |

任务占用的项目会同时释放。要删除此类任务，请将任务 ID 作为 `confirm_thread_id` 传入，Codex 中没有相应的对话需要删除。对于所有其他任务，`codex_delete` 仍需要真正的 `thread_id`。

如果任务仍在启动，`codex_resume` 不会执行上述处理。它会回复 `No Codex thread was created for this task`，不做任何更改。请等启动完成后再检查任务。

如果 Codex 恰好在服务器停止前收到了请求，Codex 自己的历史记录中可能留有一个没有任何回合的空对话。服务器既不会使用它，也不会删除它。

### 对话已不存在的任务

读取或恢复失败并不能证明对话已经不存在。如果 Codex 拒绝读取或恢复已保存的对话，服务器会保留已有的工作区占用记录，并返回脱敏后的 `native_rejected` 错误，在有可用数值错误码时还会附上 `native_code`。传输失败和确认消息丢失可能会返回其他错误代码，或导致无法确定是否送达。请先查看 `codex_get` 和 `codex_history`。若仍需恢复，请主动重试 `codex_resume`，并使用新的 `operation_id`。服务器不会自动删除任何内容。

```text
Codex could not resume this conversation. Inspect its history before retrying
```

核对和读取历史记录时也遵循相同的恢复流程（已有占用仍被保留时提示 `Stored conversation could not be read`，或提示 `Codex could not read the requested conversation history`）。对于未保存原生错误代码的旧占用记录，会报告 `state_conflict`，检查和恢复步骤相同。绝不能仅因检查失败就认定应当删除。

调用 `codex_delete` 并将 `confirm_thread_id` 设为任务的 `thread_id`，适用于两种不同情况。删除现存对话是永久性的，必须由所有者通过 `confirm_thread_id` 明确表达删除意图。若原生历史记录似乎缺失或无法读取，要在本地移除相应任务，既需要用户独立确认，也需要服务器做两轮检查以确认对话不存在。每轮都要确认该对话不在 Codex 已加载的对话列表中，且读取对话失败时返回的是数字错误码，错误与协议或能力无关。如果 Codex 仍有已加载的对话，而服务器无法确定其所属任务，删除操作会被拒绝，不会做任何更改。请稍后重试。返回结果会说明实际发生的情况。

| 字段 | 含义 |
|---|---|
| `native_conversation` | `"deleted"` 表示 Codex 已删除对话。`"unavailable"` 表示 Codex 中没有可删除的对话 |
| `native_conversations_unavailable` | 任务组内不可用的对话数量 |
| `processes_unverified`、`process_states` | 如果重启前还有工作在运行，前者为 `true`，后者会列出受影响的任务及其 `process_state`。请自行检查残留进程 |

在 `"unavailable"` 的情况下，服务器不会在 Codex 中删除任何内容。如果对话其实仍然存在，例如只是短暂无法读取，那么它会继续保留在 Codex 自己的历史记录中。正因如此，两项检查都要做两遍，开始时做一遍，移除任务前再做一遍。

如果 Codex 本身报告某个对话已被删除，服务器会在同一步操作中将任务标为已删除并解除它对项目的占用。如果这时重启警告仍未解除，它会以 `process_state.deletion_outcome: "native_deleted_unacknowledged"` 的形式保留在任务的审计记录中。之后对该任务调用 `codex_delete` 会记录你已看到这条警告。

任务的审计记录会一直保留，直到被[清理](installation.zh-CN.md#备份与清理)。

## `codex_respond` 的回答格式

**`parent_question`**

```json
{"pending_request_id": "PENDING_ID", "response": {"text": "Use the existing parser interface."}}
```

如果问题附带选项，`response` 中还可以包含 `decision` 对象。结构化 `response.decision` 对象仅适用于 `ask_parent` 问题，要求 `response.text` 不为空或纯空白，绝不授予权限，也不能用作审批答复。不要在同一个 `response` 对象中混用不同类型的答复，例如将命令审批与 `text` 混用，或将 `text` 与 `permissions` 混用。见[结构化问题](#结构化问题与委派约定)。

**`command_approval` 和 `file_approval`。** 回答必须是 `accept`、`decline` 或 `cancel` 之一，并且只能从 Codex 在 `availableDecisions` 中提供的选项里选择。如果没有提供 `decline`，请用 `cancel` 拒绝（这可能会中断回合）。不支持整个会话期间有效的批准，也不支持更改规则。补丁只要涉及项目外的任何内容，文件审批就会被拒绝。

```json
{"pending_request_id": "PENDING_ID", "response": {"decision": "accept"}}
```

要同意**文件审批**请求，还需从待处理请求中复制 `proposal_hash` 并传入。它精确标识了你审核过的补丁。如果在此之后 Codex 修改了补丁，答复会被拒绝并返回 `File approval proposal is stale or unknown. Read the current proposal and review its proposal_hash.`。请求会保持待处理状态，重新审核前请再次用 `codex_requests`（`view: "details"` 和 `pending_request_id`）获取最新的被动详情。`decline` 和 `cancel` 不需要哈希值。人工审核提示框和终端审核都会替你发送哈希值。

```json
{"pending_request_id": "PENDING_ID", "response": {"decision": "accept"}, "proposal_hash": "HASH_FROM_THE_REQUEST"}
```

补丁中的每个路径都必须位于项目内，包括修改的文件、重命名的目标位置和请求的 `grantRoot`。服务器会先解析符号链接。无法识别格式的补丁不能被接受。

**`user_input`。** 每个问题 ID 都要回答。不受支持、涉及机密或包含敏感内容的普通问题（包括凭据或支付相关字样以及 `isSecret: true`）会被拒绝。桥接服务可以保留带警告的脱敏待处理占位记录，以便在不保留提示正文的情况下显示阻塞状态。切勿通过桥接服务提交凭据或支付信息。请引导用户使用原生 Codex 或提供方的认证或支付流程。

```json
{"pending_request_id": "PENDING_ID", "response": {"answers": {"choice": {"answers": ["Use the current schema."]}}}}
```

**`permissions`。** 只能在请求的范围内授予权限，且仅限当前回合。`{}` 表示不授予任何权限。任何不授予权限的答复（例如 `{"network": {"enabled": false}}`）都算作拒绝，无需人工决定。文件系统路径必须位于项目内（相对路径以项目为基准），不接受 glob 通配路径或特殊路径。

```json
{"pending_request_id": "PENDING_ID", "response": {"permissions": {"network": {"enabled": true}}, "scope": "turn"}}
```

**`elicitation`**（来自外部 MCP 工具的表单）

```json
{"pending_request_id": "PENDING_ID", "response": {"action": "accept", "content": {"choice": "yes"}}}
```

`decline` 和 `cancel` 不发送任何内容（`{"action": "decline", "content": null}` 或 `{"action": "cancel", "content": null}`）。桥接服务仅支持符合限制的封闭标量 `form` 和 `openai/form` schema（最多 128 个字段、256 个不重复选项、256 KiB 以内）。不支持通过桥接服务对 URL 模式请求进行正向接受。不受支持、涉及机密、敏感或发生变更的普通表单（包括凭据或支付字样、含凭据的 URL、嵌套或开放 schema）会被拒绝。桥接服务可以保留带警告的脱敏待处理占位记录及安全的 `decline` 或 `cancel` 路径。切勿通过桥接服务提交凭据或支付信息。请引导用户使用原生 Codex 或提供方的认证或支付流程。

如果对话线程级的 `elicitation` 请求没有原生 `turnId`，同一回合中的进度消息和延迟到达的进度消息都不会影响其待处理状态，直到活动回合发生变化或结束。一旦收到答复、原生端处理完请求、请求过期或连接断开，该请求也会关闭。受支持的请求会保留其原生原始参数、提案哈希、一次性人工授权和决定回执。对于不受支持或敏感的请求，仅暴露脱敏的待处理占位记录，不含可供接受的原始含凭据提示、URL 或提案哈希。

## MCP 2026-07-28 与 Tasks

使用 MCP `2026-07-28` 的客户端按所选工具集获得相同的工具列表（`full` 为 `29` 个，`core` 为 `16` 个且 `codex_list` 仅限 `source: "bridge"`）。使用更早 MCP 版本的客户端保留原有握手与传输流程，工具目录仍由 `--tool-profile` 决定。在 `2026-07-28` 上有三处行为不同。

**无需握手。** 每个请求都要注明协议版本和客户端的能力。服务器回复 `server/discover` 时无需启动 broker 或 Codex。仅支持 stdio 传输。

**审批提示框。** 在新版协议中，仅当提案受支持且客户端具备表单能力时，`codex_prompt_human` 请求才会返回 `input_required` 并附上表单，否则请求保持 `pending`。继续处理时，必须传回服务器下发的 `requestState`、单个输入键和匹配的 `pending_request_id`。过期或未核验的旧版表单须经全新的人工审核。`details` 调用不能用来回答提示表单。表单只能使用一次，不可重放，5 分钟后过期，并与展示的提案、版本和修改内容绑定。在 5 分钟过期临界点已确认送达的审查会返回已存回执，不会因表单过期而显得失败，结果不确定的投递仍保持 `uncertain: true`，绝不能盲目重试。仍可通过 `codex_respond` 拒绝。

**Tasks（可选）。** 在默认的 `--task-mode auto` 下，如果客户端在启动回合的调用中声明了 Tasks 扩展，结果中可能包含一个 MCP 任务及其独立的 `taskId`。支持此功能的调用有 `codex_start`、发送后续指令的 `codex_send`、`codex_review`、`codex_compact`，以及对空闲任务调用的 `codex_send`（`mode: "delegate"`）。部分客户端会自动等待 Tasks 句柄到达终态并阻塞调用方。进行交互式委派且等待中的代理需要亲自回答 `ask_parent` 时，请使用 `python3 server.py serve --task-mode acknowledgment` 启动服务器。该选项仅影响新受理的调用，返回带 `id` 的普通桥接记录，已有 Tasks 句柄仍可继续使用。`taskId` 只代表这一个回合，与 Codex 对话的桥接 `id` 和 `task_id` 不同。

| `tasks/get` 状态 | 查看内容 | 下一步操作 |
|---|---|---|
| `working` | 有 `statusMessage`、`_meta["codex-local-mcp/pendingRequests"]` 或 `_meta["codex-local-mcp/recovery"]` 时查看提示（省略 `inputRequests`，绝不返回空映射） | 任务运行中或等待被动阻塞项（无已下发的可操作键，例如 `parent_question`、无回合的 `elicitation`、正在提交的答复、作用域未核验或客户端不支持表单）时继续轮询。对于 `parent_question`，请用服务器下发的 `pending_request_id` 和 `response.text` 调用 `codex_respond`（无人工表单，不转移同意权限）。其他被动查看或外部审核请用 `codex_requests`（`view: "details"` 和 `pending_request_id`）或运行 `server.py review PENDING_ID`。若未解决的已绑定回合出现 `_meta["codex-local-mcp/recovery"]`，请先用 `codex_history`（先 `kind: "turns"` 再用 `items_read`）检查，再使用新的 `operation_id` 调用 `codex_resume` |
| `input_required` | `inputRequests` 中的一个或多个已下发可操作键，以及 `_meta["codex-local-mcp/pendingRequests"]`（合计最多显示 32 条，包含被动条目） | 与人工审核已下发的表单，仅对已下发的键发送 `tasks/update`。混合子代理阻塞项保留各自的作用域和归属方。对于 `parent_question`，请用精确归属任务的 `pending_request_id` 和 `response.text` 调用 `codex_respond` |
| `completed`（`result.isError` 为 `false`） | `result.structuredContent.summary`、`native_execution`、`result_id`、`result_revision`、`summary_artifact_id`（保留时）、`artifacts`（最多 32 个）、`evidence_complete`、`evidence_gaps`、`summary_truncated`、`artifacts_truncated` | 从 `result.structuredContent.native_execution.task_id`（或 `id`）取得 `task_id`。有 `summary_artifact_id` 时用 `codex_evidence` 的 `view: "artifact"` 读取，有 `result.structuredContent.next_steps[0]`（返回的工具集感知链接）时按其指示用 `codex_evidence` 的 `view: "result"` 分页读取 |
| `completed`（`result.isError` 为 `true`） | `result.structuredContent.ok: false`、错误码 `native_rejected` 以及脱敏的 `result.structuredContent.native_error`（上限 4,096 字节） | 如实报告失败，并在所绑定的 `task_id` 和 `turn_id` 上检查历史记录 |
| `cancelled` | 仅含终态状态（无 `result` 载荷） | 如实报告回合已中断，按需检查对话 |

- **结果字段与分页。** `result.structuredContent.summary` 长度有界（脱敏并经 JSON 转义后上限为 16 KiB）。`evidence_complete` 和 `evidence_gaps` 反映采集完整性，`summary_truncated` 和 `artifacts_truncated` 反映展示限制。若 `summary_truncated` 为 `true` 且完整回答已保留，`result.structuredContent.summary_artifact_id` 会指向该已捕获的回答。请在原 `task_id`（取自 `result.structuredContent.native_execution.task_id` 或 `result.structuredContent.id`）上用 `codex_evidence` 的 `view: "artifact"` 分页获取，先拼接各页解码后的字节并校验 SHA-256，再按 UTF-8 JSON 解码并读取其 `text` 字段。保留了摘要产物或省略了更多产物引用时，`result.structuredContent.next_steps[0]` 会固定 `codex_evidence` 的 `view: "result"` 及 `task_id`、`turn_id` 和 `result_id` 以便稳定分页（请跟随返回的工具集感知链接，不要自行猜测操作名）。若完整回答未保留，则没有 `summary_artifact_id`，`evidence_complete` 为 `false`，且 `evidence_gaps` 包含 `summary_unavailable`。分页不能重建缺失的数据。其他产物字节请在同一个 `task_id` 上用 `codex_evidence` 的 `view: "artifact"` 和 `artifact_id` 按字节偏移读取。`codex_send`（`mode: "delegate"`）的结果会保留原回合绑定的委派约定，并在读取时重新计算时间过期状态，不含后续任务状态。
- **轮询与重试的区别。** 轮询 `tasks/get` 会跨越后续回合和 broker 重启，返回原回合的有界终态结果。在句柄仍保留期间，重试启用 Tasks 的 `tools/call` 会复用原任务句柄。使用相同 `operation_id` 重试普通操作时，返回其已保存的确认信息。请将 MCP `taskId` 与桥接 `id` 和 `task_id` 区分开。
- **失败与过期。** 已结束的 MCP 任务会保持结束状态。后续回合会获得新的 `taskId`。已完成的 MCP 任务若结果已按操作者的保留策略过期，会返回 `result_expired`。若原回执已不再保留，会返回 `not_found`。只含过程评论而无最终答复的实时完成事件，以及缺少经核验最终文本的遗漏完成，都可能返回空 `summary`、`summary_status: "unavailable"`、`evidence_complete: false`、`summary_may_be_stale` 缺口和绑定范围的 `codex_history` 条目下一步建议。缺少摘要并不代表操作失败。已发布的终态记录在重启后仍保持不可变，空闲的已恢复任务仅在终态回合账本匹配且其他全部保留保护均已解除后才符合操作者 `prune` 的清理条件。
- **关联子代理阻塞项。** 只有已核验的关联工作才会出现在父任务的 `tasks/get` 视图中。仅有父子谱系不会授予可见性或权限，混合子代理阻塞项保留各自的作用域和归属方。先按范围过滤，再应用合计 32 条上限（含被动条目）。被动阻塞项（无已下发的可操作键，含 `parent_question`、无回合的 `elicitation`、正在提交的答复、作用域未核验或客户端不支持表单）保持 `working`，提供 `statusMessage` 与 `_meta["codex-local-mcp/pendingRequests"]` 并省略 `inputRequests`。仅在下发一个或多个可操作表单键时才会返回 `input_required`。仅拒绝表单也只在客户端支持表单时展示，外部检查仍可通过 `codex_requests` 或被动审核完成。只有经过核验的当前归属任务才能下发表单，且 `tasks/update` 仅适用于已下发的键。缺少 `turnId` 的对话线程级 `elicitation` 请求保持待处理状态，须通过 `codex_prompt_human` 或 `server.py review PENDING_ID` 处理。
- **混合 `tasks/update` 与部分投递。** `tasks/update` 仅应用于已下发的键。若另有有效活跃键，Tasks 更新可跳过能安全识别的过期键（已消费、已替代、已解决的请求、未知的 32 位十六进制键，或接收时已确定超时的表单键），让有效活跃答复继续送达。提案或修订号发生变更时必须重新轮询。在 `accept` 中传入格式错误的未知键，或整批已无剩余有效键（含仅剩过期键，或发送 `accept` 时已无活跃键），都会失败并返回 `stale_request`。活跃输入仍须通过当前身份、授权、过期与一次性检查。在 5 分钟过期临界点已确认送达的审查会返回已存回执，不会因过期而显得失败。内联 `codex_prompt_human` 后续响应仍须精确匹配其下发的单个键。若批次在至少派发一条答复后失败，会返回 `uncertain: true` 和 `retryable: false`，并附带 `mcp_task_id` 和 `task_id`。请调用 `tasks/get` 并检查 `codex_requests` 和 `codex_events`，绝不要重发整批答复。
- **取消。** `tasks/cancel` 会像 `codex_interrupt` 一样中断回合，收到确认并不表示回合已经停止，仍需轮询 `tasks/get` 确认实际结束，并将返回的状态、结果与已存操作结果区分开。broker 仅在内部检查私有存储标记（`operation_rejected` 和 `operation_refused`，不会暴露在公开任务错误中）以判断是否允许重试。在确认尚未发出的写入前失败（`uncertain: false`），且错误码为 `state_conflict`、`stale_turn`、`scope_unverified`（包括观测到账号切换后），或属于可重试的 `transport_unavailable`、`native_timeout` 时，请先检查并重新核验原任务、原线程和实时 `inProgress` 回合，仅在仍需中断时才显式对原句柄重复调用 `tasks/cancel`。桥接服务会在原生写入锁处再次核对该绑定与信任快照。对于已进入终态的任务，`tasks/cancel` 仅返回确认而不发送另一次中断。请通过 `tasks/get` 获取最终状态。在中断已被接受、结果不确定或已被原生明确拒绝（即使 `uncertain` 为 `false`，原生拒绝也是最终结果）后，重复请求取消绝不会发送第二次中断。`tasks/cancel` 绝不会自动重试，绝不会中断后续或替换回合，并发重试时绝不会发出重复原生写入，也绝不会重放可能已送达的中断请求。常规带键的 `codex_interrupt` 调用会让遭到拒绝的 `operation_id` 继续绑定到已保存的错误，直至你传入新的 `operation_id`。[预算触发的协作式停止](#任务组用量与预算)则会对未发出的中断请求自行执行次数有限的重试。
- **保留期限。** 服务器最多保留 1,024 个 MCP 任务（每个任务在 64 KiB 以内最多保留 128 条输入历史记录），每个任务结束后再保留 24 小时。对应的 Codex 对话不受影响。

此版本不支持 HTTP 传输、其他 Tasks 方法、订阅、资源、提示词、采样和 URL 表单。

上述支持遵循已发布的规范和固定 Schema。官方 MCP Python SDK `2.4.1` 已通过仅用于测试的 Tasks 扩展和模拟原生后端调用了桥接服务，CI 则在全部三个操作系统的 Python `3.11` 和 `3.14` 独立虚拟环境中分别运行 `mcp==1.26.0` 和 `mcp==1.30.0` 的 `scripts/sdk_check.py` 以及 `mcp==2.4.1` 的 `scripts/sdk_check_v2.py`（未对未运行提交声明托管 CI 通过）。真实 Codex CLI `0.180.0` MCP 客户端经桥接 stdio 对接独立回环提供方（无真实账户推理）现已覆盖十条流程（八条自动流程含目标网络拒绝、两条确认流程、一次忽略关闭和一次显式取消，零次意外取消），其中无表单场景仅刻意移除了客户端能力。早先的 HTTP 回环探测（`tests.mcp_client_probe`）仍作为独立覆盖保留。终端用户界面与真实账户仍未测试，此处也不保证托管 CI 覆盖。对于子进程监管可能在前端退出时终止 broker 的宿主（例如 Windows 上的 Python SDK v2 客户端），请先在客户端外部启动持久的共享 broker。详见[手动运行 broker](installation.zh-CN.md#手动运行-broker)和[验证状态](development.zh-CN.md#验证状态)。

## 各项限制

| 限制项 | 数值 |
|---|---|
| 提示词长度 | 100,000 个字符 |
| 每页大小 | 1–200 条记录 |
| 轮询等待时间 | 0–25 秒 |
| 事件页大小 | 约 1 MiB（更大的事件会按每段 65,536 个字符分段返回） |
| 回合结果页 | 上限为 2 MiB |
| 结果视图的每页大小 | 2 MiB，最多 50 个任务，每个任务 16 KiB |
| 回合结果中直接保留的内容 | 16 KiB。更大的内容会转为产物 |
| 产物 | 32 MiB。默认每次读取 65,536 字节，最多 262,144 字节 |
| 工具结果 | 8 MiB。较长的列表会分页，过大的字段会被缩短并标为 `truncated` |
| 完整显示的待处理请求 | 最多 4 KiB。更大的请求会显示为摘要，附带 512 个字符的预览 |
| 请求详情页 | 默认 65,536 个字符，最多 262,144 个字符 |
| MCP 输入帧 | 上限为 1 MiB |
| 前端单连接并发请求数 | 总计 12 个（普通最多 8 个，普通加提示/列表最多 10 个，预留 2 个给紧急请求） |
| 前端 stdio 输出队列 | 12 帧响应 / 64 MiB 序列化字节（含正在写入的帧），另有 256 个错误帧 / 2 MiB 独立保留区 |
| 前端输出停顿 / EOF 排空宽限 | 无进展 5 秒 / 宽限 1 秒（两者均非单次调用超时或送达保证） |
| Codex 帧 / broker 响应 | 上限分别为 16 MiB 和 32 MiB |
| 并发运行的独立任务组数 | `max_tasks`（默认 4） |

## 从命令行调用工具

命令行工具（CLI）使用相同的校验规则和允许列表，适合用于诊断问题。

```bash
python3 server.py call codex_events --args '{"task_id": "TASK", "after": 0, "wait_seconds": 25}'
```

`--args -` 从 stdin 读取 JSON，这样 JSON 内容就不会出现在进程列表中。`call` 也支持 `--tool-profile {full,core}`（默认 `full`）。
