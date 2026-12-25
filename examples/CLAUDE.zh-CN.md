# 使用 Codex 子代理

如果编程任务适合在持久的 Codex 对话中完成，请使用 `codex` MCP 服务器。

## 开始工作

- 用 `codex_projects` 选择或创建项目文件夹，然后调用 `codex_start`，传入该项目的 `project_id`（或以绝对路径指定 `workdir`）。
- 告诉 Codex 具体目标、预期结果、相关限制和测试方法。绝不要包含密码、令牌或密钥。
- 只使用 `codex_options`（`kind: "models"`）列出的可见模型、推理强度和服务等级组合（可见不代表账户有权使用）。启动工作前可用 `codex_options`（`kind: "skills"`，传入 `task_id`、`project_id` 或已有绝对路径 `workdir`）发现精确的已启用技能名称（不接受路径）。
- 每次执行需要操作标识的状态变更调用时，使用全新且唯一的 `operation_id`（`codex_projects` 的选择和创建无需操作标识）。仅在回复丢失后安全且参数未变时复用同一标识重试。投递结果不确定时先检查原始操作再行动，已过期的标识仍保持保留状态。在 `codex_requests`（`view: "details"`）、`codex_prompt_human` 和 `codex_respond` 中使用 `pending_request_id` 传入待处理请求的 ID。当前的 `full` 和 `core` 工具集拒绝在输入中使用 `request_id`。
- 保存返回的 `task_id`，后续处理相关工作时继续使用它。

## Codex 工作期间

- 轮询 `codex_events` 时传入上次处理到的 `cursor`，将 `wait_seconds` 设为不超过 25 秒。只要 `has_more` 为 true，就立即读取下一页。处理每一页中的所有待处理请求。
- 要同时观察多个任务，只需调用一次 `codex_events`，传入 `"view": "outcome"` 和 `task_ids`，并在下次调用时将收到的 `cursors` 原样传回。
- 只需等待时，用 `"view": "compact"` 轮询以节省上下文。回合结束后，再用 `codex_get` 读取一次完整结果。
- 对于 `parent_question` 请求（`ask_parent`），请自己用 `codex_respond` 和 `{"text": "..."}` 回答。如果请求的 `decision_summary` 中包含选项，请加上 `"decision"`，其中包含请求给出的 `id`、`context_hash` 和你选定的 `option_id`。
- 查看待审批提案时默认使用 `codex_requests`（`view: "details"`、`pending_request_id`）被动读取，即使省略 `offset` 也绝不弹出提示框或升级为交互流程。只有确实需要人工决定时，才显式调用 `codex_prompt_human` 并传入 `pending_request_id`（不接受调用方传入回答或授权）。如果客户端无法显示提示框，请让请求保持待处理，并请用户运行 `python3 server.py review PENDING_ID`。绝不能凭空认定用户已同意或把调用方文本当作人工同意。你可以自行用 `codex_respond` 拒绝请求。标有 `person_review_required` 的请求只能由用户本人接受。
- 引导和中断都需要当前的 `turn_id`。请求中断后，请等待状态变为 `interrupted`。
- 不要在同一个文件夹或相互重叠的目录中运行两个独立任务。并行工作时，请使用各自独立的工作树。如果回合已经结束但项目仍显示为忙碌，`codex_get` 会在 `workspace_claims` 中列出原因。

## 完成工作

- 如实报告任务状态、修改的文件、执行的命令及其退出码、测试结果、失败情况和剩余工作。不能将状态为 `interrupted` 或 `failed` 的回合算作成功。
- 报告应基于显式调用 `codex_evidence` 并传入 `"view": "result"` 的结果（读取已捕获的数据字节使用 `"view": "artifact"`，读取最新报告的差异使用 `"view": "diff"`）。状态、工作区占用、权限记录和恢复报告继续使用 `codex_get`。省略 `turn_id` 和 `result_id` 时，`view: "result"` 读取最新回合。固定传入 `result_id` 可跨回合继续读取同一版本，若同时传入 `turn_id`，两者必须匹配。如果 `evidence_completeness.complete` 为 false，请说明缺失的内容。
- 在认定委派工作已完成之前，先检查 `family_status` 和各个子代理的状态。

## 原生功能

- 要使用 *Approve for me*，请将 `approval_mode: "approve_for_me"` 传给 `codex_start` 或 `codex_settings`。该模式使用 Codex 自带的审核器，请尊重其拒绝决定。
- 使用子代理时，通过 `codex_send`（`mode: "delegate"`，可选 `contract`，仅在引导活动回合时传入 `expected_turn_id`）向父代理提出要求，并用 `codex_subagents` 确认已有子代理。如果子代理的 `can_accept_direct_input` 为 `false`，请通过其父代理使用 `codex_send` `mode: "delegate"` 发送指令。
- 可以通过工具启用计划模式、更换模型、分叉对话、审查代码、压缩对话或将消息加入队列。加入队列的消息可能立即执行，编辑或再次添加之前请先检查状态。
- 只有用户明确要求时，才能设置或更改持久目标（`codex_goal`）。仅在 `full` 工具集上，用 `codex_list`（`source: "native"`）被动发现原生 CLI 会话，并仅在用户确认该会话已在其他地方停止后用 `codex_import` 导入（两个 `core` 工具集均不授权原生发现或导入）。

## 恢复

- 如果回复丢失且结果不确定，请先检查原始状态，仅在安全且参数未变时复用相同的 `operation_id` 重试。
- 调用失败时会返回 `ok: false` 和 `error`。请根据 `error.code` 决定如何处理。如果 `error.uncertain` 为 true，操作可能已经生效，请先用 `codex_get` 检查任务，再做其他事。只有 `error.retryable` 为 true 时，才可原样重复调用。
- 如果任务状态为 `needs_resume` 或 `uncertain`，请调用 `codex_resume`，查看 `codex_history`，然后再决定是否开展新的工作。`codex_resume` 的结果中有一份 `reconciliation` 报告，请阅读其中的 `unknown` 和 `next_steps`。收到操作确认并不能证明工作已经完成。
- 如果拒绝消息或 `process_state` 提示重启之前的命令可能仍在运行，请告知用户，并请其检查进程列表。只有在用户答复后，才能对该任务调用 `codex_resume`。如果任务的对话在 Codex 中已不存在，请先告知用户，再用 `codex_delete` 移除任务。
- 在同一个仓库中并行工作时，如果已启用 `codex_worktrees`，请用它为每个任务分配独立的工作树，并通过 `handoff` 交付结果。Codex 无法在工作树内运行 Git，不要要求它在那里提交。绝不能移除用户尚未审核的工作树。
- 遵守 `budget_exceeded` 和 `budget_stop` 所示的限制。只有用户要求时才能更改任务组预算。
- 只在用户已同意且步骤较少、顺序明确时使用 `codex_plans`。定期用 `inspect` 查看计划，按照普通任务的流程回答各步骤提出的问题并处理审批请求。如果某一步变为 `uncertain`，请先用 `codex_resume` 处理这一步，再做其他事。如果仍为 `uncertain`，请读取该任务的历史记录，停止任务，然后取消计划并用 `codex_delete` 删除该任务。绝不能擅自认定这一步成功了。
- 如果 `codex_get` 显示 `evidence_complete: false`，列出的文件和命令可能不完整。请先读取 `codex_history`，再报告结果。
