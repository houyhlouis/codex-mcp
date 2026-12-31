# 使用指南

[English](usage.md) | 简体中文 · [返回 README](../README.zh-CN.md)

本指南说明主代理（例如 Claude Code）如何通过本服务器与 Codex 协作。通常你只需用自然语言和主代理对话，工具由它替你调用。下面的 JSON 片段展示了背后发生的事情。请把 `TASK`、`TURN`、`PENDING_ID` 等占位符换成真实 ID。

- [基本流程](#基本流程)
- [问题与审批](#问题与审批)
- [后续指令、引导与中断](#后续指令引导与中断)
- [原生子代理](#原生子代理)
- [设置：模型、计划模式、审核方式、访问权限](#设置模型计划模式审核方式访问权限)
- [参考文件、图片与技能](#参考文件图片与技能)
- [审查、分叉、排队及其他控制](#审查分叉排队及其他控制)
- [重启或断开连接之后](#重启或断开连接之后)
- [一个完整的例子](#一个完整的例子)
- [获得好结果的建议](#获得好结果的建议)

## 基本流程

1. **选择项目。** 主代理选定一个绝对路径的目录。`codex_projects` 可以创建它并返回 `project_id`：

   ```json
   {"action": "create", "path": "/Users/me/projects/demo"}
   ```

   对同一路径再次选择或创建，会返回同一个 `project_id`，所以 `codex_projects` 不需要 `operation_id`。也可以把已有目录直接作为 `workdir` 传入。主目录本身、文件系统根目录以及服务器的私有文件夹会被拒绝。

2. **启动任务。** `codex_start` 会立即返回一条任务记录，Codex 在后台工作。

   ```json
   {"project_id": "PROJECT_ID", "prompt": "修复解析器测试失败的问题并重新运行这些测试。", "operation_id": "fix-parser-1"}
   ```

   普通的 `codex_start` 成功后，请从返回的任务记录中读取 `id` 并在后续调用中作为 `task_id` 传入。`server.py call` 直接打印包含顶层 `id` 的纯 JSON 对象。MCP `2025-06-18` 及更新版本返回 `result.structuredContent.id`，仅返回文本的旧版本需将 `result.content[0].text` 解析为 JSON 后读取 `id`。切勿使用裸 `result.id` 或 JSON-RPC 的 `id`。启用 MCP `2026-07-28` Tasks 扩展时，`taskId` 是供 `tasks/get` 使用的不透明句柄，不同于 `task_id`。

   在 MCP `2026-07-28` 上，默认的 `--task-mode auto` 可能在符合条件的启动回合调用上返回 Tasks 句柄，部分客户端会自动等待终态输出并阻塞调用方。如果等待中的代理需要亲自回答 `ask_parent`，请使用 `python3 server.py serve --task-mode acknowledgment` 启动服务器。该选项仅影响新受理的调用，返回带 `id` 的普通桥接记录，已有 Tasks 句柄仍可继续使用。

   `operation_id` 是你为这次操作自己起的唯一标识。如果回复丢失，在安全且参数未变的情况下重复调用会得到已保存的结果，不会启动第二个任务。一个标识只对应一组参数，换了参数再用同一个标识会报错。如果第一次调用失败了，或者无法确定它是否成功，请先检查原始操作再决定下一步，不要再次盲目执行。哪些工具需要这个标识以及旧名 `request_id` 的迁移说明，见[哪些调用需要 `operation_id`](#哪些调用需要-operation_id)。

3. **跟踪进度。** 用上一次的游标调用 `codex_events`（从 `0` 开始）。`wait_seconds`（最多 25）会让调用等待新事件：

   ```json
   {"task_id": "TASK", "after": 0, "wait_seconds": 25}
   ```

   处理完这一页后保存返回的 `cursor`，再次调用。如果 `has_more` 为 true，立即获取下一页。每一页都会列出 `pending_requests`。受支持的标准桥接页面附带可选的 `next_reads` 时（包含 `tool`、`arguments` 和 `unit`，`unit` 取自 `cursor`、`records`、`sequence`、`characters`、`bytes` 或 `outcome`），须知返回条目本身既不授予调用授权，也不代表所有续查均为被动只读。例如，`codex_subagents` 的 `refresh: true` 可能接管或恢复子代理，`codex_worktrees` 的 `action: "inspect"` 可能核对本地状态，`codex_evidence` 的 `view: "result"` 可能触发预算记账，而被动查看提案仍不授予任何权限。请保持原始范围、效果与授权，绝不续执行调用方未授权的效果，核对后仅原样执行返回参数，切勿修改不透明令牌、偏移、固定的 `turn_id` 或 `result_id`、页面范围或默认值。各条续查须保持独立，出现 `continuation_warning` 时切勿猜测或盲目写入。

   ```json
   {"next_reads": [{"tool": "codex_events", "arguments": {"task_id": "TASK", "include_descendants": true, "limit": 100, "requests_limit": 50, "after": 12, "view": "default"}, "unit": "sequence"}]}
   ```

   使用 `codex_events` 的 `view: "outcome"` 时，即使为零也须完全省略 `after`、`event_seq` 和 `event_offset`，改为复用 `cursors` 中的单任务令牌。日志分段仍保留 `event_seq` 和 `event_offset`。

   等待时可以加上 `"view": "compact"` 来节省上下文。[精简视图](tools.zh-CN.md#精简视图)省略事件正文，保留任务状态和一页待处理请求。[待处理请求的分页](tools.zh-CN.md#进度与历史记录)与事件分页相互独立。只要 `pending_requests_has_more` 为 true，就在下次调用时将 `pending_requests_next_cursor` 的值作为 `requests_cursor` 传入。已核验且正在运行的原生 MCP 工具调用还可能在 `codex_get`、`codex_events` 以及工作态 MCP `tasks/get` 的 `statusMessage`（和旧版 `codex_events` `progressToken` 轮询）中提供可选的、经桥接服务净化的 `progress_message`，与结果证据、等待状态和实时审批相互独立。

4. **处理请求。** 见[问题与审批](#问题与审批)。

5. **读取结果。** 状态变为 `completed`（或 `failed` / `interrupted`）后，`codex_get` 返回总结、修改的文件、带退出码的命令、计划和 token 用量。

   写报告时请调用 `codex_evidence` 并显式传入 `"view": "result"`。它会为该回合返回一条记录，将 Codex *说了什么*与它*报告的*命令和文件修改分开列出，并标明缺失内容。读取已捕获的数据字节时使用 `"view": "artifact"`（按字节分页，上限 `262,144`），读取最新原生回合报告的差异时使用 `"view": "diff"`（含 `diff_turn_id`，并非独立的 Git 审计）。省略 `turn_id` 和 `result_id` 时，`view: "result"` 读取最新回合。固定传入 `result_id` 可在后续新回合开始后继续读取同一版本，若同时传入 `turn_id`，两者必须匹配。记录分页每页上限为 `200` 条。任务状态、工作区占用、权限记录和恢复报告继续通过 `codex_get` 读取。见[回合结果](tools.zh-CN.md#回合结果与产物)。

每个任务就是一个持久的 Codex 对话。相关的后续工作请继续使用同一个 `task_id`。

**调用失败时**，请同时处理标有 `isError: true` 的工具结果和 JSON-RPC 错误。在工具结果或 JSON-RPC 错误的 `data`（如有）中查找 `"ok": false` 和 `error`，其中的 `code` 是稳定的错误代码。`retryable` 独立于 `code` 和 `uncertain`。确定的派发前拒绝和没有部分生效的明确原生拒绝都会将 `uncertain` 设为 `false`（原样重试会保留已知失败，不会执行更多工作）。发生不确定或部分生效的情况（`uncertain: true`）后，请先检查并核对任务状态，再决定是否需要使用新的 `operation_id`。见[结果与错误](tools.zh-CN.md#结果与错误)。

## 问题与审批

待处理请求会出现在 `codex_events`、`codex_get` 和 `codex_requests` 中。每个请求有一个 `kind`：

| 类型 | Codex 需要什么 | 谁可以回答 |
|---|---|---|
| `parent_question` | 来自主代理的上下文或决定（`ask_parent`） | 主代理 |
| `command_approval` | 在沙箱之外运行命令的许可 | 人工；主代理只能拒绝 |
| `file_approval` | 应用补丁的许可 | 人工；主代理只能拒绝 |
| `permissions` | 本轮所需的额外权限，例如联网 | 人工；主代理只能不授予任何权限 |
| `user_input` | 需要用户回答的问题 | 人工 |
| `elicitation` | 外部 MCP 工具的表单 | 人工；主代理可以拒绝 |

被动查看待处理请求时，请将请求的 `id` 作为 `pending_request_id` 传给 `codex_requests`（`view: "details"`）。请求受信任客户端中的人工决定时，请传给 `codex_prompt_human`。回答、拒绝或经授权转交决定时，请传给 `codex_respond`。标准工具集下已核验的待处理摘要会附带被动的 `detail_tool` 和 `detail_arguments`（末页 `details` 会省略 `detail_arguments`），以及 `response_tool`（`codex_respond`）和按类型匹配的 `response_template`，其中的无效空占位符绝不授予接受权或权限。这三个工具都不接受 `operation_id`，后者仅用于需要操作标识的状态变更工具。当前的 `full` 和 `core` 工具集只接受 `pending_request_id`，传入 `request_id` 会返回 `invalid_arguments`（旧名 `request_id` 输入及 `v0.4-*` 工具集仅适用于 `v0.5.x`，并已在 `0.6.0` 退役）。见 [`request_id` 的两种含义](tools.zh-CN.md#request_id-的两种含义)与[迁移对照表](tools.zh-CN.md#迁移固定的-040-允许列表)。

**主代理用 `codex_respond` 回答 Codex 的提问。**

```json
{"pending_request_id": "PENDING_ID", "response": {"text": "沿用现有的解析器接口，并运行它的单元测试。"}}
```

当 `codex_plans` 的 `action: "inspect"` 在实时 `ask_parent` 问题上返回 `handoff_from` 时，请在 `nodes` 中查找每个列出的节点 ID，跟随其固定的 `result_ref`（`codex_evidence` 的 `view: "result"`），再通过 `codex_respond` 仅发送获准的同项目摘录。`handoff_from` 绝不授予权限或提供答案，不会写入 `submit` 或 `cancel` 回执，且在作用域过期、账号切换、重启、`handoff: false`、待处理审批或证据不完整时不会返回。缺少上下文时切勿作答，切勿假定子任务可直接访问 MCP 或披露跨项目数据。见[计划](tools.zh-CN.md#计划)。

**需要人工决定时**，日常检查应默认使用 `codex_requests`（`view: "details"` 和 `pending_request_id`）被动查看，即使省略 `offset` 且客户端支持表单也绝不会弹出提示框或升级为交互流程。只有确实需要人工决定时，才显式调用 `codex_prompt_human` 并传入 `pending_request_id`（不接受调用方传入回答或授权）。绝不能把调用方文本当作人工同意。如果客户端支持 MCP 表单提示，你会看到请求并做出选择。关闭提示框或超时都不会批准任何操作，主代理仍可用 `codex_respond` 拒绝请求。如果客户端不支持表单提示，请求会保持待处理状态，你可以用以下命令在终端中回答。

```bash
python3 server.py review PENDING_ID
```

**拒绝**随时都可以，不需要人工：

```json
{"pending_request_id": "PENDING_ID", "response": {"decision": "decline"}}
```

有些命令只提供 `accept` 和 `cancel`，这时用 `cancel` 表示拒绝。对于 `permissions` 请求，`{"permissions": {}, "scope": "turn"}` 表示不授予任何权限。

**审核方选择与 Approve for me。** 将 `approval_mode` 设为 `"inherit"` 会把审核方选择交给原生 Codex，符合条件时可能启用自动审核。不要将 `inherit` 视为确定由人工审核。进行需要人工监督的检查时，请显式传入 `"access": "read"` 和 `"approval_mode": "ask"`。如需显式选用 Codex 自带的自动审核器，请在启动任务时传入 `"approval_mode": "approve_for_me"`，或用 `codex_settings` 切换。它可以批准或拒绝，沙箱和项目边界保持不变。它与 `approval_relay` 设置无关，你不需要开启后者。

沉默永远不代表批准。本轮结束、Codex 连接重启、线程报告 `thread/closed` 或 `notLoaded`，或设置缺失、相互冲突导致实时信任失效时，请求会过期。已过期的审批不能重发。请重新核验会话（`codex_resume` 是显式恢复路径），再让 Codex 重新发起请求。

**文件审批与你看到的补丁绑定。** 每个待处理的文件审批都带有一个 `proposal_hash`。提示框和终端审核会自动把它发回去。如果在你做决定的过程中 Codex 修改了补丁，你的回答会被拒绝，请求保持待处理状态，这样你可以重新审核新的补丁。获准代为批准的主代理（`approval_relay`）必须把同一个 `proposal_hash` 传给 `codex_respond`。

**含有隐藏内容的文件修改必须由你本人决定。** 如果补丁中有看起来像凭据的内容，服务器会在供审查的副本中把它隐藏起来，并给这个请求加上警告。这样的补丁只能由人来接受：在客户端的提示框里，或者在终端里。即使启用了 `approval_relay`，主代理也不能接受，因为除了你，没有人能审查被隐藏的内容。

**不受支持或敏感的表单。** 带有凭据或支付提示、使用不受支持的 schema 或请求 URL 模式接受的普通 `user_input` 和 `elicitation` 表单会被拒绝。桥接服务可以保留带警告的脱敏待处理占位记录，`elicitation` 仍可使用安全的 `decline`/`cancel`（审批和权限请求仍可拒绝）。切勿通过桥接服务提交凭据或支付信息。详见[工具参考](tools.zh-CN.md#codex_respond-的回答格式)。

**每个决定都会留下一条记录**，说明是谁做的决定、针对的是哪个补丁。见[请求涉及哪些权限、谁做了决定](tools.zh-CN.md#请求涉及哪些权限谁做了决定)。

**列表会缩短大型请求的内容。** 较大的补丁只显示摘要和预览。调用 `codex_requests` 并传入 `view: "details"` 和 `pending_request_id`，即可分页读取完整内容而不会弹出提示框（即使省略 `offset` 且客户端支持表单也从 `0` 开始，并按既有单位保留 `detail_total_chars`、`detail_sha256`、`offset` 和 `limit`）。见[大型请求](tools.zh-CN.md#大型请求)。

## 后续指令、引导与中断

- **后续指令**：在本轮结束后发送，可以同时更换模型：

  ```json
  {"task_id": "TASK", "prompt": "接下来增加 --json 参数并更新测试。", "operation_id": "follow-1"}
  ```

- **引导**正在进行的一轮。使用 `codex_get` 返回的当前 `turn_id`：

  ```json
  {"task_id": "TASK", "prompt": "先不要管文档，专注于失败的测试。", "mode": "steer", "expected_turn_id": "TURN", "operation_id": "steer-1"}
  ```

- **委派**：通过父对话使用 `mode: "delegate"`（可选 `contract`，仅在引导活动父回合时传入 `expected_turn_id`）。此模式拒绝 `model`、`effort`、`output_schema`、`images`、`context_files` 和 `skills`。见[原生子代理](#原生子代理)。

- **中断**：使用 `codex_interrupt`（`task_id`、`expected_turn_id`、`operation_id`）。任务先变为 `interrupting`，Codex 确认后变为 `interrupted`。面对宽泛的“全部停止”请求时，须先确认作用域是否包含活动回合、后台终端、后续排队工作、计划和目标（`codex_terminals`、`codex_queue`、`codex_plans` 与 `codex_goal` 均仅限 `full`），因为中断一个活动回合不会取消其余各项或还原文件，也绝不授权一揽子终止。

同一目录（或其子目录）中同一时间只能有一个独立任务在运行。如需并行工作，请使用不同的目录，例如不同的 Git 工作树。

## 原生子代理

使用 `codex_send` 的 `mode: "delegate"` 让父任务委派工作。是否创建子代理由 Codex 自行决定，桥接服务不保证会创建子代理。

```json
{"task_id": "TASK", "mode": "delegate", "prompt": "用一个子代理检查解析器，另一个检查它的测试。修改文件前先汇报发现。", "operation_id": "delegate-1"}
```

当且仅当需要引导正在运行的父回合时传入 `expected_turn_id`。`follow_up` 仅适用于空闲任务，`steer` 仅适用于运行中的回合，`mode: "delegate"` 则在空闲时启动新回合、在运行时引导当前回合。该模式接受可选的 `contract`，并拒绝 `model`、`effort`、`output_schema`、`images`、`context_files` 和 `skills`。

对于需要明确交付的工作，可以附上类型化的 `contract`（上限 32 KiB，可选 `ttl_seconds` 为 60 秒至 7 天）。

```json
{"task_id": "TASK", "mode": "delegate", "prompt": "Review the parser changes.", "operation_id": "delegate-review-1", "contract": {"version": 1, "id": "parser-review", "goal": "Find defects in the parser changes", "deliverables": ["A list of defects with file and line"], "verification": ["Each defect has a failing test or a reproduction"], "ttl_seconds": 3600}}
```

- 用 `codex_subagents` 确认已有的已验证子代理，每个子代理都有自己的 `task_id`。请将 `nextCursor` 原样作为 `cursor` 传回（也可原样跟随 `next_steps`），直至 `nextCursor` 为 `null`（`next_steps` 为 `[]`），即使中间页为空也继续传递，并保持 `task_id`、`refresh` 和 `archived` 不变。标准的 `codex_subagents` 既不接受也不返回数值扫描偏移量。使用 `refresh: true`（默认）时，原生同步阶段的页面可能为空（`discovery_complete: false`），期间会核验并接管或恢复子代理，完成后自动切换为返回已缓存摘要（`discovery_complete: true`）。使用 `refresh: false` 时直接读取已缓存摘要。如需查看子代理详情，请调用 `codex_get`。
- 轮询父任务的事件时会包含子代理的事件和请求（`include_descendants` 默认为 true）。
- 只有 `codex_events` 接受 `include_descendants`。将其设为 `false` 并传入 `task_id`，默认视图、精简视图和结果视图就只返回该任务的事件和待处理请求。单独调用 `codex_requests` 时没有 `include_descendants` 参数，查询范围仍是整个任务组。即使只观察一个任务，结果视图仍可能报告任务组的占用情况或用量变化。如果 `requests_cursor` 与当前范围不兼容，请省略该游标并重新开始。
- 只要还有子代理在工作，`family_status` 就保持 `active`。父任务这一轮结束并不代表所有子代理都已完成。
- 如果子代理标有 `can_accept_direct_input: false`，请通过父任务使用 `codex_send` 的 `mode: "delegate"` 向它发送指令。
- 委派 `contract` 仅作为指引提供目标、交付物、核验步骤和可选截止时间，不会授予任何权限。反过来，Codex 也可以给问题附上选项，由主代理选择其中一个来回答。见[结构化问题与委派约定](tools.zh-CN.md#结构化问题与委派约定)。
- 如果取消子代理的审批后父任务一直在等待，请中断父任务的这一轮，等待 `interrupted`，再发送一条说明下一步做法的后续指令。
- 使用 MCP 2026-07-28 Tasks 时，由父任务轮询 `tasks/get`，各子任务保留所有权和权限。完成后的轮询在 `result.structuredContent.summary` 返回有界终态输出，重试原启动调用仍返回其自身原始确认信息。`tasks/update` 发生部分失败后，请先调用 `tasks/get` 并检查 `codex_requests` 和 `codex_events` 再采取行动。详见 [MCP 2026-07-28 与 Tasks](tools.zh-CN.md#mcp-2026-07-28-与-tasks)。

## 设置：模型、计划模式、审核方式、访问权限

`codex_options`（`kind: "models"`）列出可见的模型及其推理强度、服务等级和默认值（可见不代表账户有权使用），请只使用其中列出的组合。`codex_settings` 读取或修改任务设置：

```json
{"task_id": "TASK", "scope": "next", "collaboration_mode": "plan", "operation_id": "plan-1"}
```

| 范围 | 作用 |
|---|---|
| `get` | 读取当前设置（不需要 `operation_id`） |
| `next` | 作用于之后的各轮：`model`、`effort`、`approval_mode`、`collaboration_mode`、`service_tier`、`access` |
| `current` | 只作用于正在进行的一轮（需要 `expected_turn_id`）：`model`、`effort`、`approval_mode`、`service_tier` |

计划模式（`collaboration_mode: "plan"`）让 Codex 只提出计划而不实施，切换回 `default` 后再实施。`access` 可以是同一项目内的 `read` 或 `write`。`codex_settings` 不能选择 `inherit`（仅 `codex_start` 和 `codex_import` 接受该值）。`service_tier: "default"` 会清除之前选择的服务等级。

对于 `running`、`waiting` 或 `interrupting` 状态的任务，`permission_view.effective.verified` 反映会话信任，而 `effective.turn_verified` 确认当前回合的模型、推理强度、服务层级和审核方证明。若 `effective.turn_verified` 为 `false`，即使线程本身已核验，`effective.thread_defaults` 也会列出仅作为线程默认值已知的字段。丢失设置确认、账号变更或重新接入但缺少新证明的回合，都可能以 `scope_unverified` 阻止引导或当前回合更新。切勿从线程默认值推断审核方授权或活跃服务层级，也切勿盲目重试结果不确定的写入。重新核验归属方和任务后，请先通过 `codex_get` 检查，仅在获得明确授权且使用 `full` 工具集时（`codex_settings` 仅限 `full`，且 `scope: "current"` 会以 `stale_turn` 拒绝处于 `interrupting` 状态的回合），携带实时 `expected_turn_id`、全新的 `operation_id` 以及显式的 `model`、`service_tier`（`"default"` 会清除已设层级）和 `approval_mode` 发送纠正性更新（仅缺少审核方证明时，显式传入 `approval_mode` 即可）。此处不存在静默回退。在 `core` 工具集上，请等待完成或寻求授权中断，仅在获准时才重新连接到 `full`。见[权限视图字段](tools.zh-CN.md#请求涉及哪些权限谁做了决定)。

```json
{"task_id": "TASK", "scope": "current", "expected_turn_id": "TURN", "model": "MODEL", "service_tier": "default", "approval_mode": "ask", "operation_id": "settings-current-1"}
```

## 参考文件、图片与技能

`codex_start`、`codex_send`（仅 `follow_up` 和 `steer`，不含 `delegate`）和 `codex_queue` 可以接收额外输入，路径相对于项目目录：

```json
{"task_id": "TASK", "prompt": "根据规格说明和截图提出修复方案。", "context_files": ["docs/spec.md"], "images": ["screenshots/bug.png"], "operation_id": "context-1"}
```

- `context_files`：最多 20 个 UTF-8 文本文件，每个最多 256 KiB（262,144 字节），总计最多 512 KiB（524,288 字节），均按磁盘上的字节数计算（包含开头的 UTF-8 字节顺序标记）。如果文件不是有效的 UTF-8 文本，调用会在任何操作开始之前被拒绝，返回 `invalid_arguments`（`Context file "notes/bad.txt" is not valid UTF-8 text`，其中为传入的路径）；不会向 Codex 发送任何内容，不会创建任务，也不会占用工作区。修复文件后，请换一个新的 `operation_id` 重新调用。
- `images`：最多 10 个 PNG、JPEG、WebP 或 GIF 文件，每个 20 MiB。Codex 读取前会先复制到私有存储中。
- `skills`：最多 10 个来自 `codex_options`（`kind: "skills"`，传入 `task_id`、`project_id` 或已有绝对路径 `workdir`）的精确已启用技能名称（不接受路径，可在启动任务或登记目录前使用，并在实际使用时重新校验）。
- `output_schema`（仅 start/send）：Codex 最终回答的 JSON Schema。

不会跟随符号链接。

## 审查、分叉、排队及其他控制

| 目的 | 工具及主要参数 |
|---|---|
| 代码审查 | `codex_review`，`target` 为 `uncommittedChanges`、`baseBranch`（加 `branch`）、`commit`（加 `commit`）或 `custom`（加 `instructions`） |
| 分叉对话 | `codex_fork`（可选 `name`、`last_turn_id`）。只复制历史，不创建 Git 工作树 |
| 排队后续指令 | `codex_queue`，`action` 为 `list`、`add`、`update`、`delete`、`reorder`、`start`。空闲任务可能会立即执行新加入的条目 |
| 查看差异 | `codex_evidence` 并指定 `view: "diff"`（Codex 为最新回合报告的差异，含 `diff_turn_id`，并非独立的 Git 审计） |
| 压缩历史 | `codex_compact`（会消耗模型额度） |
| 重命名 / 归档 / 恢复 | `codex_organize`（仅限 `full`），必填 `action`（`rename` 需 `name` 1–200 个字符、`archive` 或 `restore`）、`task_id` 和新的 `operation_id`。保留标识和对话记录，绝不删除历史，与 `codex_fork` 不同 |
| 撤销对话轮次 | `codex_revert`，传入 `before_turn_id` 和 `confirm_history_only: true`。**不会还原文件** |
| 永久删除 | `codex_delete`，`confirm_thread_id` 必须等于任务的 `thread_id` |
| 后台进程 | `codex_terminals`（`list`、`terminate`、`clean`） |
| 持久目标 | `codex_goal`。只有在用户明确要求时才修改（`user_requested: true`） |
| 发现原生会话 | `codex_list`（`source: "native"`，仅限 `full`，被动只读，不接受 `view`），传入 `workdir` 或 `project_id` 其中之一及可选布尔参数 `archived`（`false`）、`limit`（`1–200`，默认 `50`）和 `cursor`。返回 `source: "native"`、`sessions`（`id` 与 `thread_id` 指向同一原生根 ID）和 `next_cursor`。同一查询下请将 `next_cursor` 原样作为 `cursor` 传回直至为 `null`，即使中间页为空也继续传递。若项目、连接或范围变化，请跟随重启指引。默认的 `source: "bridge"` 列出已登记任务（`tasks[].id` 为桥接 `task_id`，返回 `next_cursor`，`view` 为 `default` 或 `compact`）。原生发现绝不登记归属方或项目、导入会话、发送提示、恢复或启动工作 |
| 导入原生会话 | `codex_import`（仅限 `full`），传入精确的项目选择器（`workdir` 或 `project_id`）、已停止的原生根对话 `thread_id`、`confirm_stopped: true`、新的 `operation_id`，以及可选的 `access`、`approval_mode` 和 `archived`。保留精确目录所有权检查与旧键重放 |
| 账户额度 | `codex_status` 并指定 `view: "limits"`（可选的账户级额度，独立于 `view: "health"` 和待处理请求分页，任务和任务组用量仍在 `codex_get` 中查看，不产生计费变更） |

全部参数见[工具参考](tools.zh-CN.md)。

当 `codex_queue` 在不带 `queued_id` 的情况下执行 `action: "start"` 时，桥接服务会核验并固定原生队首，即使重排后仍匹配同一预算预留。若无法核验队首，请先刷新 `list`，确认意图后再显式选择 `queued_id`。目标写入器就绪前的崩溃会释放遗留的孤立目标槽位。丢失回复后绝不能假定可以安全重放目标或队列操作，请先检查状态和回执。

如需只读并由人工审核的 `codex_import` 导入（仅限 `full` 工具集），请先明确确认该对话已在所有其他 Codex 客户端中停止，再显式传入 `access: "read"` 和 `approval_mode: "ask"`（新导入省略它们时会默认为 `write` 和 `inherit`，已登记且非活动的匹配导入省略时会保留当前偏好，显式传入的值必须匹配）。

```json
{"project_id":"PROJECT_ID","thread_id":"THREAD_ID","confirm_stopped":true,"access":"read","approval_mode":"ask","operation_id":"OPERATION_ID"}
```

`access` 和 `approval_mode` 不适用于 `codex_list` 的 `source: "native"`，已保存的操作键会区分省略与显式传入的值。`core` 工具集不授权发现或导入原生会话。

### 哪些调用需要 `operation_id`

需要操作标识的状态变更调用使用 `operation_id`，这是你自己起的唯一标识，用于识别重复调用，避免执行两次。`codex_projects` 的选择和创建是确定性操作，不需要操作标识。

| 工具 | 是否需要 `operation_id` |
|---|---|
| `codex_start`、`codex_send`（含 `delegate` 在内的所有模式）、`codex_resume`、`codex_interrupt`、`codex_fork`、`codex_organize`、`codex_delete`、`codex_compact`、`codex_revert`、`codex_review`、`codex_import` | 始终需要 |
| `codex_settings` | `scope` 为 `next` 或 `current` 时需要 |
| `codex_plans`（仅限 `full`） | `submit` 和 `cancel` 需要（`validate` 无需操作标识） |
| `codex_worktrees`（仅限 `full`） | `create` 和 `cleanup` 需要 |
| `codex_queue`、`codex_terminals` | 除 `list` 以外的所有 `action` 都需要 |
| `codex_goal` | `set` 和 `clear` 需要 |
| `codex_requests`（`view: "details"`）、`codex_prompt_human`、`codex_respond` | 使用 `pending_request_id`（即待处理请求的 `id`，而非操作标识） |
| `codex_projects`、`codex_list`（`source: "bridge"` 或 `"native"`）以及只读取信息的工具 | 不需要 |

当前的 `full` 和 `core` 工具集只接受 `operation_id`（需要操作标识的状态变更）或 `pending_request_id`（`codex_requests` `view: "details"`、`codex_prompt_human` 和 `codex_respond`），传入 `request_id` 会返回 `invalid_arguments`。旧版 `v0.4-full` 和 `v0.4-core` 启动选项与工具拼写仅适用于 `v0.5.x`，并已在 `0.6.0` 退役（见[迁移对照表](tools.zh-CN.md#迁移固定的-040-允许列表)）。`core` 工具集不授权发现、导入原生会话或整理对话，这些操作均需显式交接给 `full`。投递结果不确定时，须先检查原始操作或请求，切勿盲目重放。仅在安全且参数未变时复用 `operation_id`。已过期的标识仍保持保留状态。

## 重启或断开连接之后

- **MCP 客户端断开或重启。** 不会丢失任何东西，broker 仍在运行。从保存的游标继续轮询 `codex_events` 即可。
- **broker 或 Codex 重启、线程报告 `thread/closed` 或 `notLoaded`，或设置缺失、相互冲突。** 受影响的实时审批会过期且不能重发。桥接服务在继续写入前要求重新核验（可以自动重新打开，`codex_resume` 是显式恢复路径）。请查看 `codex_history`，让 Codex 重新发起所需审批，如有需要再发送后续指令。不会自动重放任何内容。
- **恢复前先核验残留宿主机进程。** 会话中断或重启后，两种工具集配置均可查阅 `codex_get` 中的 `process_state` 以及 `view: "reconciliation"`（如可用）。在 Linux 上，操作系统扫描仅覆盖 Codex 沙箱进程且带有时间戳，因此不可用、过期甚至为零的计数都不能证明所有进程已停止。`codex_terminals`（仅限 `full`）仅覆盖原生后台终端。不确定时请直接检查操作系统或请操作者核验，保持工作区占用不动，且绝不自动终止进程。随后再调用 `codex_resume`，查看 `codex_history`，在不作自动重试的前提下决定下一步。详见 [Linux 上的残留进程](tools.zh-CN.md#linux-上的残留进程)与[重启或更新之后](tools.zh-CN.md#重启或更新之后)。
- **观测到账号变更或登录成功。** 实时授权、待处理表单以及受影响的发现、子代理和历史游标均会失效，工作区占用在不确定期间继续保留（排除 `success: false` 登录及受支持已审核构建上已知同归属方的 `workspaceRoutingReady`）。等待或计划调度期间观测到账号变更也会触发作用域复核，因此你可能需要使用新的 `operation_id` 显式调用 `codex_resume` 核验受阻或被撤销授权的任务（支持时会复核根会话成员可见性）。请省略 `cursor` 重新开始原生列表，仅需查看已缓存子代理时改用 `codex_subagents` `refresh: false`。未被观测到的切换无法检出，`currentAccountOnly` 也不保证身份或隔离全部共享本地历史。
- **状态为 `uncertain`。** 某个操作的确认丢失了。重试之前先查看 `codex_get` 和 `codex_history`，不要盲目重复工作。
- **到底发生了什么？** `codex_resume` 的结果中有一份[核对报告](tools.zh-CN.md#核对报告)：请求了什么、Codex 确认了什么、从它的历史中恢复了什么、还有什么不清楚，以及接下来可以安全地做什么。
- **遗漏已绑定回合的精确回合恢复。** `codex_resume` 和 `codex_get`（`view: "reconciliation"`）包含 `reconciliation.execution_recovery`，列出 `checked` 和 `unresolved` 计数、逐回合结果、`source` 和 `next_steps`。如果回合 B 已开始或完成后遗漏了回合 A，绝不能从 B 推断 A。针对未解决 A 的非终态 `tasks/get` 会公开 `_meta["codex-local-mcp/recovery"]` 和 `statusMessage`。请先查看 `codex_history`（`kind: "turns"`，跟随 `nextCursor`）及该回合的 `items_read`，再用新的 `operation_id` 再次调用 `codex_resume` 推进有界恢复，不会自动重新提交。若没有经核验的最终文本，恢复后的终态 Tasks 结果会返回空 `summary`、`summary_status: "unavailable"`、`evidence_complete: false`、`summary_may_be_stale` 缺口和绑定范围的 `codex_history` 条目下一步建议。不可变结果在重启后仍保持固定。
- **回合已经结束，但项目仍被占用。** 回合结束时，服务器会向 Codex 询问项目里是否还有东西会运行，一旦确认没有，就立即释放项目。如果项目仍被占用，说明确实还有未完成的事情：排队中的指令、处于活动状态的目标、后台终端，或者结果未知的操作。拒绝信息和 `codex_get` 中的 `workspace_claims` 会指出是哪一项。在 Linux 上，服务器还会查找 Codex 已不再跟踪的命令，并列出它们的进程号。如果停止后台服务时仍有工作在运行，项目会一直被占用，直到你对那个任务调用 `codex_resume`，因为重启前启动的命令可能仍在运行。可以暂停或清除目标、清空队列或停止后台终端；调用 `codex_resume` 会立即重新检查。见[项目为何一直被占用](tools.zh-CN.md#项目为何一直被占用)。
- **部分进度文本缺失。** 输出量过大时，服务器会跳过一部分流式文本，并用 `bridge/event_gap` 事件标出位置。最终结果和审批请求绝不会被跳过。可通过 `codex_history` 读取 Codex 保存的历史记录，但受 `16 KiB` 列表预览、脱敏、省略及构建能力限制，不保证包含完整输出。
- **重启后结果可能不完整。** 这时 `codex_get` 会显示 `evidence_complete: false`，原因列在 `evidence_gaps` 中。用 `codex_history` 翻页查看 Codex 保存的内容。

## 一个完整的例子

这个例子跟随一个任务从开始到交付，中间包含一次提问、一次审批和一次重启。JSON 代码块是主代理调用工具时使用的参数。

**1. 开始。** 用户要求修改一个已有的项目，并希望亲自决定审批：

```json
{"workdir": "/Users/me/projects/shop", "prompt": "为结账表单添加输入校验，并运行测试。", "approval_mode": "ask", "operation_id": "checkout-start-1"}
```

`codex_start` 立即返回状态 `running` 和包含 `id` 的任务记录（后续调用将其作为 `task_id` 传入）。MCP `2025-06-18` 及更新版本读取 `result.structuredContent.id`，仅返回文本的旧版本将 `result.content[0].text` 解析为 JSON 后读取 `id`，`server.py call` 读取顶层 `id`。切勿使用裸 `result.id`、JSON-RPC 的 `id` 或 Tasks 的 `taskId`。由于默认的 `--task-mode auto` 可能返回 Tasks 句柄，且部分客户端会自动等待终态输出而阻塞调用方，当调用方需要在第 3 步立即拿到 `id` 以亲自回答 `ask_parent` 时，请使用 `python3 server.py serve --task-mode acknowledgment`。该设置仅改变新受理的调用，已有 Tasks 句柄仍可继续使用。

**2. 等待。** 主代理用精简视图轮询，这样占用的上下文很少：

```json
{"task_id": "TASK", "after": 0, "wait_seconds": 25, "view": "compact"}
```

它保存返回的 `cursor`，并在下一次调用中作为 `after` 传入。

如果同时运行着多个任务，一次调用就可以同时观察它们，见[同时观察多个任务](tools.zh-CN.md#同时观察多个任务)。标准的 `codex_list`、`codex_subagents` 和全局 `codex_events` `view: "outcome"` 不再接受或返回数值扫描偏移量（分别使用 `next_cursor` 传回 `cursor`、`nextCursor` 传回 `cursor` 以及 `tasks_next_cursor` 传回 `tasks_cursor`）。请将单任务 `cursors`、`requests_cursor` 和 `after` 保持相互独立。非扫描偏移量（日志分段 `event_offset`、`codex_get` 的 `subagents_offset`/`claims_offset`/`permissions` `offset`、`codex_projects` `offset`、`codex_evidence` 的记录/字节 `offset`、`codex_requests` `view: "details"` `offset`、`codex_worktrees` `inspect` `offset` 和 `codex_plans` `list` `offset`）继续可用。进行大规模重复巡检时，请先用 `codex_list` 的 `view: "compact"`（`limit` 不超过 `50`）枚举任务并跳过空页（切勿发送 `task_ids: []`），再按批传入显式 `task_ids` 和本地映射中仅与本批对应的已存 `cursors`（切勿通过 stdio 发送庞大的游标映射，不要混用 `tasks_cursor` 和显式 `task_ids`，仅合并已投递的游标，跨窗口对待处理请求 ID 去重以处理祖先和后代的重叠，并为每个新批次重置 `requests_cursor`）。

**3. Codex 向主代理提问。** 某一页列出了一个 `"kind": "parent_question"` 的待处理请求。主代理知道答案，自己回答：

```json
{"pending_request_id": "PENDING_ID", "response": {"text": "服务端也要做校验。测试用 npm test 运行。"}}
```

**4. Codex 请求审批。** 之后出现了一个 `"kind": "command_approval"` 的请求，因为 `npm install` 需要联网。这不能由主代理决定。它把请求展示给用户：

```json
{"pending_request_id": "PENDING_ID"}
```

调用 `codex_prompt_human` 后，支持表单提示的客户端会显示这条命令，由用户选择接受或拒绝。如果结果是 `"status": "pending"`，可能是客户端无法显示提示框，也可能是用户关闭了提示框或取消了操作。这时请用以下命令在终端中审核。

```bash
python3 server.py review PENDING_ID
```

如果用户在对话里表示不同意，主代理可以自己发送拒绝：

```json
{"pending_request_id": "PENDING_ID", "response": {"decision": "decline"}}
```

**5. 电脑重启了。** 重启后的下一次轮询显示状态为 `needs_resume`。第 4 步的审批请求已经过期，不会自动重复任何操作。主代理重新加载对话，并查看 Codex 保存了什么：

```json
{"task_id": "TASK", "operation_id": "checkout-resume-1"}
```

```json
{"task_id": "TASK", "kind": "turns", "limit": 5}
```

第一个调用是 `codex_resume`，第二个是 `codex_history`。如需下钻查看回合行，请原样复用返回的 `items_read`、`read`、`after`、`images[].read` 或 `metadata.next` 参数对象，或传入 `kind: "items"` 并将该行的原生 `id` 作为 `turn_id`（`logical_turn_id` 仅作为包含式历史撤销根回合，绝不要自动触发写操作）。在相同的 `task_id`、`kind` 和 `turn_id` 下将不透明 `nextCursor` 作为 `cursor` 传回，切勿伪造或跨任务、跨会话传递令牌，作用域变化后请省略 `cursor` 重新开始。遇到 `metadata: null` 时改用 `items_read`，将完整空页视为有效终页，持续跟随 `nextCursor` 且勿假定固定分块长度（显式 JSON 恢复页起始上限为 `1,048,576` 个 Unicode 字符，图片分块上限为 `1,048,576` 个解码后字节，必要时会缩小，常规列表预算仍为 `16 KiB`），延迟输出缺失时请在 Codex 中检查源条目。`codex_history` 仅返回可见内容（不含原始推理、隐藏或未获准展示的审核字段、凭据、无关绝对路径、结构化 MCP 结果、工具参数以及不受支持或敏感的图片），普通源码和项目内路径仍保持可用。需要查看被省略或敏感条目时，请直接前往原生 Codex 检查。各 `source` 值、构建差异（`0.167.0` 与 `0.180.0`）及脱敏限制见[进度与历史记录](tools.zh-CN.md#进度与历史记录)。历史记录显示，回合在测试运行之前就被打断了，于是主代理在同一个对话中发送后续指令：

```json
{"task_id": "TASK", "prompt": "电脑刚刚重启了。请检查之前的改动，完成剩余工作并运行测试。", "operation_id": "checkout-continue-1"}
```

**6. 交付。** 状态变为 `completed` 后，主代理显式调用 `codex_evidence` 并传入 `view: "result"` 读取回合证据。

```json
{"task_id": "TASK", "view": "result"}
```

它向用户报告 Codex *声称*做了什么、*报告*了哪些命令和文件修改，以及 `evidence_completeness.gaps` 中列出的任何内容。如果回合以 `failed` 或 `interrupted` 结束，就如实说明，而不是把工作说成已经完成。

这个例子的要点：

- 每个新的需标识操作都使用新的 `operation_id`（`checkout-start-1`、`checkout-resume-1` 等）。第 3 步和第 4 步将待处理请求的 ID 作为 `pending_request_id` 传入。当前的 `full` 和 `core` 工具集拒绝在输入中使用 `request_id`。
- 主代理回答向它提出的问题；审批只能由用户决定。
- 重启之后，先核验残留宿主机进程（保持占用不动且绝不自动终止），再运行 `codex_resume`，查看 `codex_history`，在不作自动重试的前提下做决定。绝不要盲目地重新发送原来的提示词。

## 获得好结果的建议

- 给 Codex 明确的目标、预期结果以及测试方法。
- 切勿在提示词或回答中放入密码、令牌或密钥。
- 如实报告结果：`interrupted` 或 `failed` 的一轮不算成功。请查看 `codex_get` 中命令的退出码。
- 把 [examples/CLAUDE.zh-CN.md](../examples/CLAUDE.zh-CN.md) 的内容复制到项目中，让主代理遵循这些规则。
