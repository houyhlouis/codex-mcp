# 使用 Codex 子代理

如果编程任务适合在持久的 Codex 对话中完成，请使用 `codex` MCP 服务器。本说明适用于标准的 `full`（`29` 个工具）和 `core`（`16` 个工具）工具集。

## 开始工作

- 用无需操作键的 `codex_projects` 选择或创建项目文件夹。保存返回的 `projects[].id`（或 `select` 和 `create` 返回的 `id` 与 `project_id`），作为 `project_id` 传给 `codex_start`（或直接传入绝对路径 `workdir`）。
- 告诉 Codex 具体目标、预期结果、相关限制和测试方法。不要包含密码、令牌或密钥。
- 只使用 `codex_options`（`kind: "models"`）列出的可见模型、推理强度和服务等级组合。可见不代表账户有权使用。启动工作前可用 `codex_options`（`kind: "skills"`，传入 `task_id`、`project_id` 或已有绝对路径 `workdir`，不接受路径）发现已启用技能名称。
- 执行敏感检查时，在 `codex_start` 上显式传入 `access: "read"` 和 `approval_mode: "ask"`。不要将默认的 `inherit` 视为确定由人工审核，也不要假定自动审核器一定安全。
- 每次执行需要操作标识的状态变更调用时，使用全新且唯一的 `operation_id`（`codex_projects` 的选择和创建无需操作标识）。仅在回复丢失后安全且参数未变时复用同一标识重试。投递结果不确定时先检查原始操作再行动，已过期的标识仍保持保留状态，绝不能仅凭不确定回执就自动发起新工作。
- 普通的 `codex_start` 调用成功后，返回的任务记录包含 `id`。在 MCP `2025-06-18` 及更新版本中，请读取成功 JSON-RPC 响应中的 `result.structuredContent.id`。在仅返回文本的旧版本中，请将 `result.content[0].text` 解析为 JSON 后读取其 `id`。`server.py call` 会直接打印包含顶层 `id` 的纯 JSON 对象。后续调用请将该值作为 `task_id` 传入，切勿使用裸 `result.id` 或 JSON-RPC 的 `id`。
- 启用 MCP `2026-07-28` Tasks 扩展时，`taskId` 是供 `tasks/get` 使用的不透明句柄，不同于桥接的 `task_id`。已登记任务请使用 `codex_list`（`source: "bridge"`）返回的 `tasks[].id`，并区分原生 `sessions[].thread_id`、当前 `turn_id` 与 `expected_turn_id`。
- 在 `codex_requests`（`view: "details"`）、`codex_prompt_human` 和 `codex_respond` 中传入收件箱返回的 `pending_request_id`。当前的 `full` 和 `core` 工具集拒绝在输入中使用 `request_id`。

## Codex 工作期间

- 轮询 `codex_events` 时将上次处理到的 `cursor` 作为 `after` 传入，并将 `wait_seconds` 设为不超过 25 秒。只要 `has_more` 为 true，就立即读取下一页。处理每一页中的所有待处理请求，并独立于 `after` 用 `pending_requests_next_cursor` 推进 `requests_cursor`。
- 要同时观察多个任务，请调用 `codex_events` 并传入 `"view": "outcome"` 和显式的 `task_ids`（最多 50 个），下次只按任务 ID 传回适用的已存 `cursors`。全局巡检时，将 `tasks_next_cursor` 作为 `tasks_cursor` 传入直到变为 `null`，保持 `tasks_cursor`、各任务 `cursors` 和 `requests_cursor` 彼此独立。
- 等待期间可用 `codex_events` 的 `"view": "compact"` 轮询以节省上下文。状态监控可使用 `codex_get`（`view: "compact"` 用于精简巡检，默认视图用于状态、`workspace_claims`、权限记录和 `reconciliation`）。不要依赖 `codex_get` 读取完整回合输出，回合结束后请调用 `codex_evidence` 的 `"view": "result"` 读取结果。
- 对于 `parent_question` 请求（`ask_parent`），请自行调用 `codex_respond`，传入 `pending_request_id` 和 `response.text`。这仅提供父代理指引，绝不批准权限或命令。仅当 `decision_summary.typed_response_allowed` 为 true、`decision_summary.expired` 为 false 且 `decision_envelope.options` 提供了选项时，才可在 `response.text` 之外附加 `response.decision`，包含必填的 `version: 1`、匹配的 `id`、匹配的 `context_hash` 和所提供的 `option_id`（可选 `rationale`）。决策结构不存在或已过期时，切勿附加 `decision`。
- 被动查看待审批提案时使用 `codex_requests`（`view: "details"` 和 `pending_request_id`）。即使省略 `offset`，它也不会弹出提示框或升级为人工审核。只有确实需要人工决定时，才显式调用 `codex_prompt_human` 并传入 `pending_request_id`（不接受调用方传入回答或授权）。如果客户端无法显示提示框，请让请求保持待处理，并请用户运行 `python3 server.py review PENDING_ID`。绝不能静默批准、凭空认定用户已同意或把调用方文本当作人工同意。你可以自行用 `codex_respond` 拒绝请求。标有 `person_review_required` 的请求只能由用户本人接受。
- 引导（`codex_send` `mode: "steer"`）和中断（`codex_interrupt`）都需要当前的 `expected_turn_id`。切勿在 `mode: "follow_up"` 上传入 `expected_turn_id`，也不要在 `steer` 上传入 `model`、`effort` 或 `output_schema`（包括 `{}`）。请求中断后，请等待状态变为 `interrupted`。
- 不要在同一个文件夹或相互重叠的目录中运行两个独立任务。并行工作时请使用各自独立的工作树。如果回合已经结束但项目仍显示为忙碌，请检查 `codex_get` 中的 `workspace_claims`。

## 完成工作

- 如实报告任务状态、修改的文件、执行的命令及其退出码、测试结果、失败情况和剩余工作。不能将状态为 `interrupted` 或 `failed` 的回合算作成功。
- 报告应基于显式调用 `codex_evidence` 并传入 `"view": "result"` 的结果。读取已捕获的数据字节使用 `"view": "artifact"`，读取最新报告的原生差异使用 `"view": "diff"`（非独立的 Git 审计）。省略 `turn_id` 和 `result_id` 时，`view: "result"` 读取最新回合。固定传入 `result_id` 可跨回合继续读取同一版本，若同时传入 `turn_id`，两者必须匹配。如果 `evidence_completeness.complete` 为 false，请说明缺失的内容。
- 任务状态、`workspace_claims`、权限记录和 `reconciliation` 继续通过 `codex_get` 查看。
- 在认定委派工作已完成之前，先检查 `family_status` 和各个子代理的状态。

## 原生功能与工具集

- *Approve for me* 通过在 `codex_start` 或 `codex_settings` 上设置 `approval_mode: "approve_for_me"` 启用。它会在沙箱保持开启的前提下使用 Codex 自带的审核器，但不保证自动审核器一定安全。请尊重其拒绝决定。
- 使用子代理时，通过 `codex_send`（`mode: "delegate"`，可选 `contract`，仅在引导活动回合时传入 `expected_turn_id`）向父代理提出要求，并用 `codex_subagents` 确认已有子代理（沿 `cursor=nextCursor` 翻页直到 `null`）。如果子代理的 `can_accept_direct_input` 为 `false`，请通过其父代理使用 `codex_send` `mode: "delegate"` 发送指令。
- 仅限 `full` 的受支持控制工具包括 `codex_plans`、`codex_worktrees`、`codex_settings`、`codex_fork`、`codex_organize`（`rename`、`archive`、`restore`）、`codex_delete`、`codex_compact`、`codex_revert`、`codex_queue`、`codex_review`、`codex_terminals`、`codex_goal`、`codex_list`（`source: "native"`）和 `codex_import`。在 `core` 上调用隐藏工具前，请先请求明确授权以使用 `--tool-profile full` 重启。
- 加入队列的消息可能立即执行。编辑或再次添加之前请先检查状态。
- 只有用户明确要求时，才能设置或更改持久目标（`codex_goal`）。
- 仅在 `full` 工具集上，用 `codex_list`（`source: "native"`）被动发现原生 CLI 会话，返回值包含 `sessions[].thread_id`。仅在用户确认该会话已在其他地方停止后，再用 `codex_import` 导入。两个 `core` 工具集均不授权原生发现或导入。
- 继续读取 `codex_history` 时，请原样复用返回的 `items_read`、`read`、`after`、`images[].read` 和 `metadata.next` 参数对象，并在同一 `task_id`、`kind` 和 `turn_id` 范围内将 `nextCursor` 作为 `cursor` 传入直到 `null`。作用域、连接或构建版本变化后，请省略 `cursor` 重新开始。
- 旧版 `--tool-profile` 选项在整个 `0.5.x` 期间保持支持，保留 `v0.4.0` 工具名、`request_id` 输入和数值扫描偏移（`codex_list` 的 `offset`、`codex_subagents` 配合 `refresh` 的 `offset` 以及全局 `codex_events` 的 `tasks_offset`）。`v0.4-full` 保留 `34` 个工具。`v0.4-core` 保留 `17` 个工具。切勿在标准的 `full` 或 `core` 连接上发送旧版名称或 `request_id`。

## 计划与安全交接

- 只在用户已同意且步骤较少、顺序明确时使用 `codex_plans`（仅限 `full`）。
- 先使用无需操作键的 `action: "validate"` 预览。可选的 `settings` 直接放在 `action: "start"` 节点上（例如 `{"access": "read", "approval_mode": "ask"}`）。
- 仅在获得明确授权后，才携带新的 `operation_id` 调用 `action: "submit"`，因为 `submit` 可能立即启动付费工作。
- 定期调用 `action: "inspect"` 查看计划，并按普通任务流程处理各步骤的问题和审批。
- 当 `inspect` 在实时 `ask_parent` 问题上附加 `handoff_from` 时，请仅将其视为指引。逐个查找所列节点的固定 `result_ref`（`codex_evidence` 的 `view: "result"`，在旧版 `v0.4-full` 上为 `codex_get` 的 `view: "result"`），核验同项目范围后，只将获准摘录填入 `codex_respond` 的 `response.text`。切勿泄露跨项目数据，也不要假定子任务具有 MCP 访问权限。
- 遇到 `uncertain` 步骤时先保持等待，并检查 `codex_get`、`codex_history`、`reconciliation`、可能仍在运行的进程以及已知占用记录再决定下一步。绝不能假定步骤已成功，绝不能重放结果不确定的变更操作，也绝不能自动删除不确定的步骤或自动执行 `codex_resume`、取消或中断。执行任何破坏性干预（包括 `codex_delete`）前，必须取得用户的明确指示。

## 恢复

- 如果回复丢失或投递结果不确定，请先检查原始状态（`codex_get`、`codex_events` 和 `codex_history`）再行动。仅在安全且参数未变时复用相同的 `operation_id` 重试，绝不能仅凭不确定回执就自动发起新工作。
- 调用失败时会返回 `ok: false` 和 `error` 对象（较旧的 MCP 版本会在 JSON-RPC 错误 `data` 中返回）。请根据 `error.code` 决定如何处理。如果 `error.uncertain` 为 true，请先用 `codex_get` 检查任务再做其他事。只有 `error.retryable` 为 true 时，才可原样重复调用。
- 如果任务状态为 `needs_resume` 或 `uncertain`，请先保持等待，并检查 `codex_get`、`codex_history`、`reconciliation.unknown`、`reconciliation.next_steps`、可能仍在运行的进程以及已知占用记录，再决定是否开展新工作。不要假定 `codex_resume` 总能消除不确定性，执行 `codex_resume`、取消、中断或删除前必须取得用户的明确指示。收到操作确认并不能证明工作已经完成。
- 如果拒绝消息或 `process_state` 提示重启之前的命令可能仍在运行，请告知用户并请其在执行任何 `codex_resume` 前检查进程列表。绝不能把沉默、通知或仅完成检查视为授权。使用 `codex_delete` 永久删除现存历史必须有所有者的明确意图，且 `confirm_thread_id` 须匹配任务的 `thread_id`。对于缺失或无法读取的历史执行本地移除，则既需要独立的人工确认，也需要服务器的两轮不存在性检查。
- 在同一个仓库中并行工作时，如果已通过 `worktrees = true` 启用 `codex_worktrees`，请用它为每个任务分配独立工作树，并通过 `handoff` 交付结果。Codex 无法在工作树内运行 Git。绝不能移除用户尚未审核的工作树。
- 遵守 `budget_exceeded` 和 `budget_stop` 所示的限制。只有用户要求时才能更改任务组预算。
- 如果 `codex_get` 显示 `evidence_complete: false`，列出的文件和命令可能不完整。请先读取 `codex_history` 再报告结果。
