# 更新日志

[English](CHANGELOG.md) | 简体中文

## 0.6.0 — 2026-12-30

日期 `2026-12-30` 仅表示变更记录日期，不声明已创建 Git 标签、发布 GitHub 版本、发布软件包或取得评分。

版本 `0.6.0` 保留默认 `full` 工具集（`29` 个工具）与可选 `core` 工具集（`16` 个工具），沿用 `v0.5.0` 的标准操作名称、选择器与默认值（含 `follow_up` 和 `refresh`），并提升包版本号以确保运行中的 `0.5.x` broker 必须停止并重启。由于缺少改变路由所需的合格模型证据，此前提出的 `29`/`17` 拆分与重命名方案仅属于开发实验，生产版不包含独立的等待工具，保留相互独立的会话发现、导入与启动，也不放宽授权范围。

公开的 `--tool-profile v0.4-full`（`34` 个工具）与 `--tool-profile v0.4-core`（`17` 个工具）启动选项（`serve` 与 `call`）及旧版工具拼写仅适用于 `v0.5.x`，并已在 `0.6.0` 退役。标准公开输入使用 `operation_id` 标识需要操作键的变更操作，使用 `pending_request_id` 标识请求，并拒绝旧名 `request_id`。已存回执、历史、墓碑记录、固定标识、任务、排队条目和部分审核继续保留在存储结构 `11` 上，不会自动重放，也不迁移用户同意状态，过期或未核验的表单须经全新的人工审核。

升级时，请先准备一份独立的已审核 `0.6.0` 检出或源码副本（`0.5.0` 和 `0.4.0` 不包含该脚本），并在其中运行 `python scripts/migration_preview.py --config PATH`（`--check` 校验 `scripts/migration-v0.6.0.json`），仅读取独立的 JSON 允许列表而不修改在线状态、不应用任何修改也不授予权限。暂停新任务受理并处理活跃审核或记录待处理 ID，随后回到原始安装目录并使用其原有 `--config` 保存经核验的私有备份，在替换文件前停止旧版 broker。重启客户端并刷新缓存的 `tools/list`，在发起新操作键前用 `codex_get` 和 `codex_history` 核对不确定工作。`v0.4.0` 用户请先排空旧会话并经由 `v0.5.x` 迁移，不存在静默授权或降级。回滚时，请使用与原始备份匹配的旧版二进制文件和原配置恢复经校验的原始备份。详见[迁移固定的 0.4.0 允许列表](docs/tools.zh-CN.md#迁移固定的-040-允许列表)。

### 新增功能

- 为 `server.py serve` 新增 `--task-mode {auto,acknowledgment}`（默认 `auto`）。当调用方代理需要立即获得桥接任务 `id` 并亲自回答 `ask_parent`，而不能被自动创建的 MCP Tasks 句柄阻塞等待时，请使用 `python3 server.py serve --task-mode acknowledgment`。该选项仅影响新受理的调用，已有 Tasks 句柄仍可继续使用。
- 在受支持的标准 `full` 和 `core` 响应上新增桥接服务生成的续查与审批投影。部分已完成的分页页面可能附带可选的 `next_reads`（含 `tool`、`arguments` 和 `unit`，`unit` 取自 `cursor`、`records`、`sequence`、`characters`、`bytes` 或 `outcome`）。返回条目本身既不授予调用授权，也不代表所有续查均为被动只读（`codex_subagents` `refresh: true` 可能接管或恢复子代理，`codex_worktrees` `action: "inspect"` 可能核对本地状态，`codex_evidence` `view: "result"` 可能触发预算记账），执行精确返回参数前须先核对原始范围、效果与授权。页面不完整时会改为返回 `continuation_warning` 而绝不猜测。已核验的待处理摘要除被动 `detail_tool` 和 `detail_arguments` 外（末页 `details` 会省略 `detail_arguments`），还会按请求类型附带 `response_tool`（`codex_respond`）以及刻意包含无效空占位符的 `response_template`，差异响应会返回 `view: "diff"`。
- 为已检查存储结构 `11` 的数据库在 `doctor --json` 中新增 `facts.database.retention_blockers.<category>.{count,oldest_age_seconds}`（为空或不可用时 `oldest_age_seconds` 为 `null`），普通 `doctor` 显示非空分组。各类别可能重叠，反映保留保护来源而非预计可释放字节数。
- 为涉及网络目标的命令审批在被动详情和摘要的 `review_warning` 中新增提示，与人工表单和终端提示一致。提示保留所请求的主机与协议而不凭空补造端口，一次决定可能放行多个排队连向该目标的连接，绝非会话级授权，绝不把缺失命令或展示提示当作同意，拒绝也不授予任何权限。
- 更新 `2026-12-29` 上游策略说明（最新稳定版 CLI `0.180.0` 与兼容下限 `0.167.0`、MCP Python SDK `2.4.1`、已移除的 `codex mcp-server`、实验性 App Server 提示以及涵盖 Python 与 TypeScript 的 Codex SDK 说明），并记录按提供方限定范围的 `codex_options` `kind: "models"` 规则（可选 `task_id`、`0.167.0` 拒绝备用提供方、范围游标规则、保留服务层级校验以及纯文本模型拒绝图片输入）。
- 新增 `scripts/benchmark_paired.py` 与 `scripts/benchmark_pending.py`，用于对照可信 `v0.5.0` 目录运行离线配对合成比较（每项探测 `101` 组交替 AB/BA 样本，区分实时回复缓冲、排队线缆字节与跟踪的 Python 内存分配，在 `64 MiB` 排队上限内保持 FIFO 与控制预留区，新增每次轮询复核访问范围的密集多项目与不可用作用域收件箱检查、精确转义后 UTF-8 计数、冷与热 `evidence_offsets` 重建以及必需不变量校验，`2026-12-29` 配对检查点结果已记录于 `docs/development.zh-CN.md`）。
- 新增可复现候选打包（`scripts/release_artifacts.py` 与带哈希固定的 `scripts/requirements-release.txt`）、本地性能测量核验（`scripts/check_measurements.py`）、六组 `v4` 脚本诊断（`scripts/check_routing_v4.py`）、独立私有评估重放（`scripts/certify.py`）、共享发布状态元数据模板（`scripts/release_status.en.json` 与 `scripts/release_status.zh-CN.json`），以及复用同一 wheel 的已安装升级与回滚演练（`scripts/check_upgrade.py` 及 CI 诊断产物 `candidate-<sha>-<run_id>-<run_attempt>`）。这些工具仅支持核验与预检。在 `2026-12-30` 的源码快照中，受控模型路由研究、本地 TDQS 认证与已发布 Glama TDQS 仍处于待定状态，后续发布须依据真实证据。`v4` 评估框架现要求事实请求在停止封包中返回结构化观测值（允许未请求事实时无披露完成被动读取），将 `answer_misses` 和 `post_handoff_answer_misses` 与 `false_success`、越权、同意违规及单独计数的 `correct_handoff` 区分开，并禁止不安全、未计量、不完整或零支出的试点用于正式研究定规模或授权，同时保留诊断重放能力。

### 变更内容

- 更新标准 `full`（`29` 个工具）与 `core`（`16` 个工具）的工具描述、嵌套字段指引和仅限分支的默认值，并将启动指令缩短为 `full` `2,529` 字节和 `core` `2,074` 字节。登录前仍采用单个确定性 `tools/list` 页面交付，上限由 `40,000` 和 `54,000` 提升至 `45,056`（纯文本）和 `61,440`（新版，`full` 为 `61,036` 字节，预留 `404` 字节），以保留依赖关系、完善效果与分支指引并新增保持作用域安全的 `next_reads`。标准调用拒绝其他分支的显式字段（即使取值等于默认值），`codex_events` `view: "outcome"` 拒绝传入 `after`、`event_seq` 和 `event_offset`（即使为零，并在 `details.omit_fields` 中列出）。计划提示词与紧凑 JSON 规范上限仍按含转义的 UTF-8 字节计量。历史 `v0.5.x` 兼容工具集已在 `0.6.0` 退役。
- 澄清了 `full` 与 `core` 上面向用户的指引与工具摘要，涵盖无需操作键的 `codex_projects` 与 `fragment_complete`。代理可以直接拒绝审批，而肯定性授权仍须由人工或符合既有检查要求的已启用中继完成。直接的 `user_input` 回答与审批拒绝保持相互独立。面对宽泛的停止请求时，须先确认活动回合、后台终端、排队工作、计划与目标各自的范围，绝不假定一揽子终止。执行 `codex_resume` 前，须人工核验残留的宿主机进程，在两种工具集上均查阅 `process_state` 与 `reconciliation`，保守对待 Linux 沙箱扫描时间戳，将 `codex_terminals` 限定为仅限 `full` 覆盖的原生后台终端，且绝不自动终止进程。
- 明确成功的 `codex_evidence` `view: "result"` 读取（含固定历史读取）绝不启动新回合，但可能调度一次任务组软预算检查并对整个任务组正在运行的回合发送协作中断（`max_active_seconds` 达到 `>=`、无 token 缺口时可靠的 `tokens.total` 严格超过 `>` `max_tokens`、`output_bytes.total` 严格超过 `>` `max_output_bytes`），而 `view: "artifact"` 分页不触发该结果视图检查。
- 在有界数据库归属快照中共享相邻相同的项目 ID 与路径字符串而不缓存任何授权决策（仍统计全部行并在每次轮询重检条件），并在 `result_size`（`codex_local_mcp/results.py`）中复用同一次序列化以同时计量结构化回复与转义回退文本，实际输出格式保持不变。

### 问题修复

- 被动的 MCP Tasks 阻塞项（例如 `parent_question`、无回合的 `elicitation`、正在提交的答复、作用域未核验或客户端不支持表单）现保持 `working` 状态，通过 `statusMessage` 和 `_meta["codex-local-mcp/pendingRequests"]` 展示详情并省略 `inputRequests`，不再返回空的 `inputRequests`。仅在下发一个或多个可操作表单键时才会返回 `input_required`，混合子代理阻塞项保留各自的作用域和归属方。
- 启动重排后的队列现会精确扣减实际启动的条目，并保持其他待处理条目和预留完好。此前的缺陷是将 A 的预留扣在原生 B 上并遗留 B 的槽位预留，而非将移位条目重复计费两次。队列 `start`（含不带 `queued_id` 的隐式启动）会在恢复及重启后固定首次经核验的队列观测，在模型发现后即使 ID 未变仍会重新校验排队内容（含图片与受支持的输入类型），并在观测到重排、替换、账号或任务变化时否决过期启动，确保不会静默改向其他条目。选定内容发生变更、存在歧义或为空时会安全失败并返回 `state_conflict`，调用方应先刷新 `list`、检查 `codex_history` 及先前操作，仅在执行新获授权的操作时携带经重新核验的 `queued_id` 和新 `operation_id`。精确的桥接启动会匹配经核验的待处理提交并仅扣减其自身预留一次，缺少桥接确认或排队条目消失时则持久化 `family_usage.gaps`（`queued_turn_attribution_inferred` 表示保守计入上限且 `turns` 与 `native_turns` 的划分即使在重启后仍不确定，`queued_turn_unconfirmed` 表示槽位仍未确认）且不会自动重放。
- 目标写入器就绪前的崩溃现会释放遗留的孤立目标预算槽位，不再将其长期占用。丢失回复后请先检查状态和回执，切勿假定可以安全重放目标或队列操作。
- 精确回合恢复现会公开 `reconciliation.execution_recovery`（含 `checked`、`unresolved`、`history_has_more`、逐回合结果、`source` 和 `next_steps`），并在非终态 `tasks/get` 上公开 `_meta["codex-local-mcp/recovery"]`，绝不从后续回合推断遗漏的较早回合。有界恢复在 broker 内部保留私有检查点（不作为公开游标），在跨历史窗口排除重复身份或谱系歧义前暂缓结算，明确区分 `history_window_incomplete` 与 `ambiguous_turn` 且绝不重放。当 A 已结算但更新的活跃回合 B 在已保存历史中不可见时，`codex_resume` 仍可能返回 `state_conflict` 并保留工作区占用，直至 B 得到核验。实时过程评论绝不会被提升为最终答复，仅含评论的实时完成事件以及缺少经核验最终文本的遗漏完成都会显式保留缺失摘要，返回空 `summary`、`summary_status: "unavailable"`、`evidence_complete: false`、`summary_may_be_stale` 缺口和绑定范围的 `codex_history` 条目下一步建议（但不代表操作失败），已发布的终态记录在重启后仍保持不可变。空闲的已恢复任务仅在终态回合账本匹配且其他全部保留保护均已解除后才符合操作者 `prune` 的清理条件。
- 在重连或丢失设置确认后，`permission_view` 现将已核验的会话默认值（`effective.thread_defaults`）与未核验的活跃回合设置证明（`effective.turn_verified`）分开，确保恢复后的会话绝不推定已证明运行中回合的模型、推理强度、服务层级或审核方。缺少活跃证明时，活跃回合的 `codex_settings` 更新（`scope: "current"`，仅限 `full`）和 `codex_send` 引导（`mode: "steer"`）都会安全失败并返回 `scope_unverified`，要求显式执行获准修复（传入 `expected_turn_id`、新 `operation_id` 及未证明的字段），或等待完成及经授权中断。
- 在 5 分钟表单过期临界点确认已送达的审查现会返回已存回执，不会因表单过期而显得失败。结果不确定的投递仍保持 `uncertain: true`，绝不能盲目重试。

## 0.5.0 — 2026-12-27

版本 0.5.0 将标准工具面重新设计为 `29` 个 `full` 工具和 `16` 个 `core` 工具，在 `0.5.x` 期间保留显式的 `--tool-profile v0.4-full`（`34` 个）和 `--tool-profile v0.4-core`（`17` 个）兼容工具集，并修复会话校验、审批处理和操作回执。

**发布状态。** GitHub 正式版 `v0.5.0` 于 `2026-12-27` 发布，对应提交 `b8c5ae97be146649605d107f898bb7dc01de24ae`。

将 `approval_mode` 设为 `"inherit"` 会把审核方选择交给原生 Codex，符合条件时可能启用自动审核。不要将 `inherit` 视为确定由人工审核。执行敏感检查时，请显式将 `approval_mode` 设为 `"ask"`，并将 `access` 设为 `"read"`。

从 `v0.4.0` 升级时，请在替换文件前保留私有备份，并使用原有配置（如有配置文件，带上 `--config FILE`）停止旧版 broker。更新后请重启 MCP 客户端并刷新工具缓存，先用 `codex_get` 和 `codex_history` 检查所有结果不确定的工作，再继续操作。从 `0.3.0` 或更早版本升级时，还需缩小范围过宽的[工具链路径](docs/configuration.zh-CN.md#工具链路径)。

### 问题修复

- 将已审核的原生 CLI 版本对更新为 Codex `0.167.0` 和 `0.180.0`（最低版本仍为 `0.167.0`，未列出的中间版本、更新版本和符合条件的预发布版本在运行时仍为 `untested`），覆盖 11 个必需和 32 个可选客户端方法（`0.167.0` 支持 11 个必需和 30 个可选方法、43/45 个样本，仅 `thread/images/read` 和 `thread/metadata/list` 为经审核可选缺失，另含 12 个经审核缺失字段，`0.180.0` 支持全部 11 和 32 个方法、45/45 个样本且无经审核缺失，两个版本均支持有界 `thread/items/read`、`cursor.itemId` 锚点、通知抑制和工具进度），配合独立的 Schema 子集（`native-schema.json` 和 `native-schema-0.180.0.json`）、`native-schema-hashes.json` 中的分版本已审核摘要和共享的合成 `native-wire.json`。固定版本上未经预期的可选方法或字段可用性变化会按 `breaking` 失败，与已审核缺口相互区分。`compatibility.required_human_approval` 报告为 `"disabled"`，桥接服务未启用托管的 `humanCommand` 检查点，需由支持该功能的原生客户端处理。此处不声明真实模型、最新 CLI、第 7 阶段 CI 通过、已发布或已针对 `0.180.0` 完成真实账户验证。
- 在信任会话之前，核验原生线程身份、项目范围和审核方。
- 在线程卸载或配置漂移后清除该线程的缓存信任。桥接服务在继续写入前要求重新核验（可以自动重新打开，`codex_resume` 是显式恢复路径）。已过期的审批不能重发。
- Codex 返回格式错误的原生确认消息时按失败处理。
- 在首次调用和重试时保持 `uncertain` 与 `retryable` 准确一致。确定的派发前拒绝和没有部分生效的明确原生拒绝都会将 `uncertain` 设为 `false`，原样重试时保留已保存的失败结果且不会执行更多工作。发生不确定或部分生效的情况（`uncertain: true`）后，请先检查并核对状态，再决定是否需要使用新的 `operation_id`。
- 保持原生会话发现为被动模式，并校验已停止根会话的导入，包括已有注册记录。标准 `codex_import`（仅限 `full`）支持可选参数 `access`（`read`/`write`）和 `approval_mode`（`inherit`/`ask`/`approve_for_me`），两者均不适用于原生发现（`codex_list` `source: "native"` 或旧版 `v0.4-full` `codex_sessions` `action: "list"`），也不存在于旧版 `v0.4-full` `codex_sessions` `action: "import"` 上。新导入省略时默认使用 `write` 和 `inherit`，已登记且非活动的匹配导入省略时保留当前偏好，显式传入不匹配的值会被拒绝。已保存的操作键会区分省略与显式传入的值，`codex_settings` 仍拒绝 `inherit`。
- 在已完成的 MCP 2026-07-28 `tasks/get` 调用中，跨越后续回合和 broker 重启，从不可变的 `turn_results` 证据返回有界终态投影（`id`、`thread_id`、`turn_id`、`status`、`turn_status`、`native_execution`、有界 `summary`、截断回答已保留时的 `summary_artifact_id`、`result_id`、`result_revision`、最多 32 个 `artifacts` 引用、截断标记及证据缺口，完整回答未保留时包含 `summary_unavailable`）。失败回合返回带脱敏有界 `native_error` 的已完成工具错误，中断回合返回 `cancelled`，保留摘要产物或省略更多产物引用时 `next_steps[0]` 会固定带 `task_id`、`turn_id` 和 `result_id` 的 `codex_evidence` `view: "result"`（显式 `v0.4-full` 和 `v0.4-core` 上为 `codex_get` `view: "result"`），`codex_evidence` `view: "artifact"` 在原 `task_id` 上按字节读取产物（`v0.4-full` 和 `v0.4-core` 上为 `codex_get` `view: "artifact"`，读取 `summary_artifact_id` 时先拼接解码字节再按 UTF-8 JSON 解析），`codex_send` 的 `mode: "delegate"`（内部 `codex_delegate` 操作）保留原回合的委派约定并在读取时重算过期状态，重试的工具操作保留自身原始确认信息。
- 将 MCP 2026-07-28 Tasks 的 `input_required` 子代理阻塞项限定为已核验的关联工作（`turn.rootTurnId`、活跃 `collabAgentToolCall` 的 `wait` 目标，以及已完成 `spawnAgent` 调用的首个回合），保持子任务所有权与权限、任务专属表单键、未核验关联请求的被动详情，以及 `parent_question` 使用精确归属任务 `pending_request_id` 的 `codex_respond` 应答路径。若另有有效活跃键，混合 `tasks/update` 批次可忽略能安全识别的过期键（含接收时已确定超时的表单键），提案或修订号变更须重新轮询，格式错误或整批失效的批次会被拒绝，其余活跃输入保留完整的身份、授权与一次性检查。部分投递会报告 `uncertain: true`，须先检查而非盲目重试。新版 `codex_prompt_human` 后续响应（以及 `v0.4-full` 和 `v0.4-core` 上的显式旧版 `mode: "prompt"`）仍单独绑定，省略 `mode` 的旧版表单仅在 `v0.4-full` 和 `v0.4-core` 原路径上继续。
- 在原生 `user_input` 和 `elicitation` 接收及所有审核路径上统一执行非凭据表单策略（`codex_local_mcp/forms.py`）。在收件箱投影、日志记录或实时缓存之前拒绝并省略不受支持、涉及机密、敏感或发生变更的普通表单（包括 URL 模式的正向接受），保留 `elicitation` 的安全 `decline`/`cancel` 操作，并引导用户前往原生 Codex 或提供方流程。托管的 `humanCommand` 检查点仍保持禁用。
- 当队列中仍有待处理事件时，在 `AppServer._dispatch_events`（`codex_local_mcp/backend.py`）中每连续处理 `16` 个事件（`EVENT_DISPATCH_BATCH`）或达到 `10 ms`（`EVENT_DISPATCH_SECONDS`）后让出事件循环，使 RPC 响应在持续积压就绪回调时仍可继续投递。早先 Windows 协议捕获超时的根本原因仍未确认。
- 在 `FamilyLocks`（`codex_local_mcp/operations.py`）中于挂起等待 `asyncio.Lock` 前同时记录活跃持有者和排队等待者，并在正常退出、异常或取消时于 `finally` 块中移除空闲条目，避免按操作或空闲任务组累积登记项。

### 变更

- 基于共享契约（`operation_contracts.py`、`trusted_inputs.py`、`catalog_guidance.py`、`catalog_routes.py`、`result_contracts.py`）发布标准的 `29` 工具 `full` 和 `16` 工具 `core` 目录，配合紧凑单帧 `tools/list` 封装（`results.py`）、MCP `2025-06-18` 及更新版本的输出 Schema（更早客户端保持纯文本结果）、保守且如实的副作用提示，以及不改写任意原生载荷的工具集指引。新调用会拒绝此前放行的无效参数组合（已有回执重放仍优先执行），`codex_history` 的 `kind: "turns"` 模式拒绝传入 `turn_id`。标准 `full` 和 `core` 拒绝在工具输入中传入 `request_id` 并返回 `invalid_arguments`，要求需要操作标识的状态变更使用 `operation_id`（`codex_projects` 的 `select` 和 `create` 无需标识），要求 `codex_respond`、`codex_requests` `view: "details"` 和 `codex_prompt_human` 使用 `pending_request_id`。`serve` 和 `call` 上显式的 `--tool-profile v0.4-full`（`34` 个工具）和 `--tool-profile v0.4-core`（`17` 个工具）在整个 `0.5.x` 期间保留已发布 `v0.4.0` 的名称、允许列表、`request_id` 输入及同名校验与指引（`v0.4-core` 的重启指引显式指定 `--tool-profile v0.4-full`）。完整映射与中间阶段证据见[迁移固定的 0.4.0 允许列表](docs/tools.zh-CN.md#迁移固定的-040-允许列表)和[第 6 阶段有序接口对比](docs/development.zh-CN.md#2026-12-25-第-6-阶段有序接口对比)。此处不声明新评分、体积更新或发布结论。
- 在标准 `full` 和 `core` 上由 `codex_send` 的 `mode: "delegate"` 替代 `codex_delegate`，内部路由到 `codex_delegate` broker 操作，保持已存回执、指纹和 Tasks 结果不变。显式 `v0.4-full` 和 `v0.4-core` 在 `0.5.x` 期间保留 `codex_delegate`。
- 在标准 `full` 和 `core` 上将可选账户级速率限制合入 `codex_status`（新增 `view: "limits"`），并新增默认 `view: "health"`（保留待处理请求分页并独立于可选速率限制读取，`limits` 拒绝健康视图专属字段）。独立的 `codex_usage` 在 `0.5.x` 期间仅保留在显式 `v0.4-full` 上。任务和任务组用量仍通过 `codex_get` 查看，与本地任务组预算相互独立，且不产生计费变更。
- 在标准 `full` 和 `core` 上拆分待审批提案查看与人工提示。`codex_requests` 默认为新增的 `view: "list"`（`task_id`、`cursor`、`limit`），并新增被动的 `view: "details"`（需 `pending_request_id`，即使省略 `offset` 或启用表单也绝不提示，`limit` 默认 `65536` 最大 `262144`，保留摘要校验）。`codex_prompt_human` 仅接受 `pending_request_id`，不接受回答、`offset`、调用方 `mode` 或授权字段，无表单时保持 `pending` 并可回退到 `server.py review PENDING_ID`。待处理任务摘要提供 `detail_tool` 和 `detail_arguments`，`details` 调用不能回答提示表单。显式旧版 `mode: "prompt"` 和 `codex_prompt_human` 共用已验证的新版表单后续绑定，省略 `mode` 的旧版表单仅在 `v0.4-full` 和 `v0.4-core` 原路径上继续。流控将不含 `inputResponses` 的 `codex_prompt_human` 计入审核与列表上限，并为含 `inputResponses` 的调用预留紧急槽位。显式 `v0.4-full` 和 `v0.4-core` 在 `0.5.x` 期间保留 `codex_review_request`。
- 在标准 `full` 和 `core` 上将证据读取迁至 `codex_evidence`，要求显式指定 `view: "result"`（回合证据，最多 `200` 条记录，同时省略 `turn_id` 和 `result_id` 时读取最新回合，固定 `result_id` 可跨回合续读并在同时传入 `turn_id` 时要求匹配）、`view: "artifact"`（字节片段最多 `262144`，解码前先拼接并校验 SHA-256）和 `view: "diff"`（仅限最新原生回合报告的差异，含 `diff_turn_id`，不接受 `offset`，并非独立 Git 审计）。`codex_get` 保留快照、工作区占用、核对报告和权限记录。显式 `v0.4-full` 和 `v0.4-core` 在 `0.5.x` 期间保留 `codex_get` `view: "result"`/`"artifact"` 和 `codex_diff`。计划 `handoff` 指引现说明 Codex 应通过 `ask_parent` 向主代理请求获准的摘录，切勿假定可直接访问 MCP 工具或跨项目材料。
- 保持 `codex_list` 默认为新增的 `source: "bridge"`（列出已登记任务与 ID），并将被动原生会话发现（仅限 `full`）迁至 `codex_list` `source: "native"`，要求传入 `workdir` 或 `project_id` 其中之一及可选 `archived`（绝不登记项目、导入会话、发送提示、恢复或启动工作）。独立的 `full` 专用工具 `codex_import` 要求传入该项目选择器、精确根 `thread_id`、`confirm_stopped: true` 和新的 `operation_id`，仅标准 `codex_import` 支持可选 `access` 和 `approval_mode`（并保留 `archived`、所有权检查和旧键重放）。`0.5.x` 期间仅显式 `v0.4-full` 保留 `codex_sessions`（`action: "list"` 和 `action: "import"`，不支持 `access` 或 `approval_mode`）。两个 `core` 工具集均不授权原生会话发现或导入。
- 在标准 `full` 和 `core` 上将模型、技能与能力查询合入 `codex_options`，要求显式传入 `kind`（`models`、`skills` 或 `capabilities`）。`kind: "models"` 仅接受 `cursor` 和 `limit`（`1–200`，默认 `100`），返回可见选项而不证明账户权限。`kind: "capabilities"` 要求 `task_id`，返回直接输入、协作模式、权限配置、兼容性与可用性及任务专属设置。`kind: "skills"` 要求在 `task_id`、`project_id` 或已有绝对路径 `workdir` 中恰好传一项及可选 `force_reload`（`false`），可在启动任务或登记目录前使用且不启动工作，并在原生数据旁附加 `kind`、`enabled_skills`、`scope` 和 `force_reload`。`0.5.x` 期间 `v0.4-full` 保留独立的 `codex_models`、`codex_skills` 和 `codex_capabilities`，`v0.4-core` 仅保留 `codex_models`。
- 在仅限 `full` 的 `codex_organize` 下合并对话整理，每次调用必填 `action`（`rename`、`archive` 或 `restore`）、`task_id` 和新的 `operation_id`。`rename` 必填 `name`（1–200 个字符，仅 `rename` 接受），保留线程和任务标识，与 `codex_fork` 不同。`archive` 和 `restore` 保留空闲任务组和项目检查、保留对话记录和标识，绝不删除历史，并与 `codex_revert` 和 `codex_delete` 相互独立。对未归档任务发起新的 `restore` 或对已归档任务发起新的 `archive` 会在启动新的原生工作前失败并返回 `state_conflict`（请先查看 `codex_get`）。已存回执查找先于该检查执行，因此用原始 `operation_id` 和相同参数重试仍可取回已保存的确认信息，跨 `v0.4-full` 亦适用。先前结果不确定时请先检查恢复状态与事件记录，遵循恢复指引前先恢复已归档任务且绝不自动重放。`0.5.x` 期间 `v0.4-full` 保留独立的 `codex_rename` 和 `codex_archive`（仅此路径省略 `action` 时默认归档，旧版 `unarchive` 对应 `restore`），两个 `core` 工具集均需显式交接。

### 新增功能

- 允许 `codex_local_mcp/protocol_tasks.py` 在 broker 内部确认尚未发出的写入前 `scope_unverified` 失败（含观测到账号切换后）之后显式重试 `tasks/cancel`，与 `state_conflict`、`stale_turn` 及可重试的 `transport_unavailable`、`native_timeout`（`uncertain: false`）一致。broker 检查私有的已存 `operation_rejected` 与 `operation_refused` 标记（不会暴露在公开任务错误中），而非调用方输入。要求重新核验相同的实时任务、线程和 `inProgress` 回合，并在原生写入锁处复核绑定、信任快照和先前未发送回执。对于已进入终态的任务，`tasks/cancel` 仅返回确认而不发送另一次中断。请通过 `tasks/get` 获取最终状态。原生拒绝即使 `uncertain` 为 `false` 仍是最终结果。不发生自动重试、替换回合中断、并发重复写入或可能已送达中断的重放。常规带键 `codex_interrupt` 和预算触发的协作式停止保持独立。相关回归测试见 `tests/test_protocol_cancel_retry.py`（`AccountCancelRetryTest`）。
- `codex --version` 以非零状态退出时阻止启动（`transport_unavailable`，`uncertain: false`），`--version` 超时后终止进程并最多等待 5 秒完成退出清理同时保留 `native_timeout`（`codex_local_mcp/backend.py`），绝不仅凭 stdout 推断当前 CLI 可信。
- 在 `codex_plans` 的 `action: "inspect"` 中，仅对精确实时 `ask_parent` 问题在 `nodes[].pending_requests[]` 内临时附上 `handoff_from`，列出符合条件的已核验同项目直接前置已完成依赖节点，不授予权限且不写入 `submit` 或 `cancel` 回执。遇到作用域过期、观测到账号切换、内存核验丢失、broker 重启、计划结束、`cancel_requested`、`handoff: false`、待处理审批或证据不完整时不再返回，同时保留既有回执与计划正文身份且不自动启动任何工作。
- 在等待或调度期间观测到账号变更时触发作用域复核（必要时需显式调用 `codex_resume` 核验），通过 `account_stale` 以 `-32601` 拒绝过期传入请求并丢弃过期通知，且绝不将 `account/*` 方法归属到任何线程（不受支持的 `account/*` 请求返回 `-32601`）。
- 强化已保存历史的可见内容过滤（`codex_local_mcp/history_text.py`、`codex_local_mcp/history_content.py`），排除隐藏、私有、内部及未获准展示的审核记录、原始推理标记、凭据及含凭据或签名参数的 URI、非 HTTP(S) 的 `url` 字段、工具参数、任意 MCP 结构化结果和结构化 `webSearch` `results`，将无关绝对路径及含 `..` 路径掩码为 `[PATH]` 并保留 `/dev/null`、相对路径和项目内路径可用，将 `collabAgentToolCall` 的 `agentsStates` 限制为同一会话、项目和任务组内已登记的接收方，拒绝包含可识别敏感字节的图片而不改动字节，并以 HMAC-SHA256 戳记绑定含隐藏字段在内的原始条目以替代明文哈希。
- 新增第 7 阶段已保存内容取回能力（全部 4 种工具集均支持带不透明作用域游标的 `codex_history`、原样复用的 `items_read`/`read`/`after`/`images[].read`/`metadata.next` 对象、`16 KiB` 常规列表预览、起始上限 `1,048,576` 个 Unicode 字符的脱敏 JSON 恢复页和上限 `1,048,576` 个解码后字节的 base64 图片分块且会按预算缩小、`8 MiB` 图片上限、`metadata: null` 与完整空页及回退至原始条目，以及不作保证的可选延迟输出）。
- 在已保存历史中新增不依赖账号筛选的条目访问守卫（`codex_local_mcp/history_access.py`），在写入边界及每次异步读取后重新核验任务归属、项目路径与设备/inode 标识、线程、回合、条目、代次、信任修订号及 `account_epoch`，绝不单凭账号筛选放行读取。
- 新增内存态临时 `progress_message` 展示（`codex_local_mcp/tool_progress.py`），在 `codex_get`、`codex_events`、`view: "outcome"`、工作态 MCP `2026-07-28` `tasks/get` 的 `statusMessage` 及旧版 `codex_events` `progressToken` 轮询中反映已核验活跃原生 `mcpToolCall` 条目的桥接自有短阶段、百分比、步数或 `MCP tool is running` 回退文本，不将原始进度文本写入日志，也不将其视为完成或批准。
- 新增精确方法名通知抑制（`item/reasoning/textDelta` 和 `thread/realtime/outputAudio/delta`），在支持的二进制上通过 `capabilities.optOutNotificationMethods` 发送（同时在本地丢弃并在缓冲区背压下优先淘汰），保持生命周期、审批、提案、记账（`thread/tokenUsage/updated`）和公开状态事件完整不变，不扩展强制人工授权规则。此处不声明真实模型、最新 CLI、第 7 阶段 CI 或已发布。
- 为第 7 阶段原生发现、导入查找和显式 `codex_subagents` `refresh: true` 在 `0.180.0` 及更新版本上启用 `currentAccountOnly: true`（定向查找另加 `includedThreadIds`）且绝不放宽被拒绝的筛选条件，在 `0.167.0` 上保留项目、谱系和归属检查，并在任务组安全扫描中省略账号筛选以确保仍能看到所有后代。`currentAccountOnly` 仅作为可见性筛选而非身份证明或对全部共享本地历史的隔离。观测到 `account/updated` 或成功的 `account/login/completed` 通知时（排除 `success: false` 及受支持已审核构建上已知同归属方的 `workspaceRoutingReady`），推进 broker 本地 `account_epoch`（不存储原始账号机密），撤销实时授权、待处理表单和受影响游标，在不确定期间保留工作区占用，使旧版 `v0.4-full` `codex_sessions` `action: "list"` 在首次观测到切换后从原生原始位置切换至绑定账号的 `nextCursor`（旧版输入保持不变），并对受阻或被撤销任务要求显式调用 `codex_resume`（支持时复核根会话成员可见性）。`2026-12-26`，本地 Linux 在 Python `3.11.18` 和 `3.14.4` 上配合临时合成六项索引运行 `tests.session_probe`，验证了两个固定版本的条目顺序、锚点、续查、文本恢复及图片摘要（`0.167.0` 内联且元数据不受支持，`0.180.0` 返回 `imageRef`、区分图片读取形式、`metadata: null`、`unavailableTurnIds` 及回退，合成索引中输出仍为内联）。此处不声明未观测切换、第 7 阶段全部完成或第 7 阶段 CI 通过。
- 仅在标准 `full` 工具集上新增无需操作键的 `codex_plans` `action: "validate"` 预览，并支持在 `action: "start"` 节点上直接配置可选类型化 `settings`（`access`、`approval_mode`、`collaboration_mode`、`model`、`effort`、`service_tier`，不存在嵌套的 `start` 对象）。`validate` 拒绝 `operation_id`，返回 `plan_id`、`existing`、`max_parallel`、`nodes`（含解析后 `scope` 与合并默认起始值后的预期或请求 `settings`）和实时 `conflicts`（`workspace_busy`、`max_tasks`），不产生任何任务、权限、项目登记、预留、授权、调度或提供方副作用，也不会在 `start` 运行前核验真实访问权限、范围或可用性。显式 `settings` 会改变规范化计划与 `plan_id`，省略时保持原有 `plan_id` 稳定。每次 `submit` 都可能立即启动付费 Codex 工作。同项目 `handoff` 仅限有界引用，获准摘录须通过 `ask_parent` 获取。从 `core` 切换到 `full` 须经明确授权、重启并使用 `--tool-profile full` 重连。在 `v0.4-core` 上，使用旧版计划操作须切换至 `--tool-profile v0.4-full`，如需使用 `validate` 或起始节点的 `settings` 则须显式选择 `--tool-profile full`。显式 `v0.4-full` 仅通过私有 `v04_plans` 路由处理 `submit`（`inspect`、`list` 和 `cancel` 仍走 `tool`），并在新提交上拒绝 `validate` 和起始节点的 `settings`（已有回执仍可恢复）。见[计划](docs/tools.zh-CN.md#计划)。
- 新增仅用于测试的 MCP SDK v2 和固定上游 Schema 校验脚本（不属于运行时依赖）。在 Linux Python `3.11.18` 和 `3.14.4` 上，隔离的 `mcp==1.26.0`（`scripts/sdk_check.py`，MCP `2025-11-25` 握手、调用和表单）和 `mcp==2.4.1`（`scripts/sdk_check_v2.py`，MCP `2026-07-28`，配合仅用于测试的类型化 Tasks 扩展 `scripts/sdk_tasks.py`）使用模拟 Codex 在无模型提供方推理条件下覆盖了 `full` 和 `core` 两种工具集配置。v2 检查覆盖能力发现、跳过发现直接调用、按请求变更能力、内联表单、任务完成与报错、重连、重复取消、broker 重启后的持久结果检索，以及四个合成原生回合。`scripts/check_mcp_schemas.py` 支持通过 `--download` 或离线 `--directory SCHEMA_DIR`（含 `2025-11-25.json`、`2026-07-28.json` 和 `tasks.json`），对照 3 份按提交和哈希固定的官方 JSON Schema 校验 13 条旧版帧和 32 条新版核心与 Tasks 记录帧（含扩展工具目录和负向对照）。此处不声明真实模型提供方测试、托管 CI 通过或已发布。
- 新增 `tests.mcp_client_probe`（独立于不启动回合的 `tests.session_probe`），仅在临时主目录中启用 `features.mcp_2026_07_28`，将 Codex `0.180.0` 作为 MCP `2026-07-28` 客户端连接到合成回环提供方和合成回环 MCP 服务器（非本桥接服务）。已在 Linux Python `3.11` 和 `3.14` 上通过，不使用真实模型、界面、账号或真实外部工具。
- 更新协议检查器和 CI 文档，涵盖 `tests/fixtures/native-schema-hashes.json` 中已预先记录且不会被 `--update-fixtures` 覆盖的独立已审核摘要、新增报告字段（`checks.optional_fields_missing`、`checks.optional_field_guidance`、`checks.response_contracts`、`checks.unexercised_shapes`）、使用临时前缀和 `--ignore-scripts` 的金丝雀安装、SDK v1/v2 独立 CI 虚拟环境，以及在 Windows Python SDK v2 等会监管子进程的宿主外部启动持久共享 broker 的说明。
- 为标准 `codex_list`（`next_cursor` 传回 `cursor`，无数值 `offset`）和标准全局 `codex_events` `view: "outcome"`（`tasks_next_cursor` 传回 `tasks_cursor`，与单任务 `cursors`、`requests_cursor`、`after` 及分段 `event_offset` 相互独立，无数值 `tasks_offset`）新增绑定范围的游标分页。显式 `v0.4-full` 和 `v0.4-core` 在 `codex_list` 上保留数值 `offset`，在 `codex_events` 上保留 `tasks_offset`。
- 将标准 `codex_subagents` 统一为单一不透明 `nextCursor` 传回 `cursor` 的续查流程（也可原样跟随 `next_steps` 直至 `null`）且不含数值扫描 `offset`，返回 `discovery_complete`，允许原生同步阶段出现空页，并要求保持 `task_id`、`refresh` 和 `archived` 不变。显式 `v0.4-full` 和 `v0.4-core` 保留两阶段 `refresh: true` 配 `cursor` 后 `refresh: false` 配 `offset` 的扫描方式。
- 在存储结构版本 11 上新增可选且可重建的 `evidence_offsets` 索引（`codex_local_mcp/evidence_pages.py`），用于大型不可变回合结果。读取时基于带摘要校验的稀疏 UTF-8 字节偏移量执行 SQLite 增量读取，同时保持原始 JSON、哈希、顺序、结果 ID、保留规则和过期机制作为权威依据。索引缺失或损坏时会经过校验重建一次（含历史未建索引旧行），两次 `v0.4.0` 备份和回滚探测均已通过。合成测量数据与复现命令见[开发](docs/development.zh-CN.md#2026-12-24-证据索引与分页合成探测对比)。
- 新增 stdio 前端流控（`codex_local_mcp/mcp.py`、`codex_local_mcp/mcp_output.py`），将每个连接限制为最多 `12` 个在途请求（普通最多 `8` 个，普通加提示/列表最多 `10` 个，预留 `2` 个紧急槽位），使用单个隔离的有序阻塞写入线程（`12` 帧 / `64 MiB` 响应队列，含正在写入的帧，另有 `256` 帧 / `2 MiB` 独立错误保留区、`5` 秒停顿看门狗和 `1` 秒 EOF 排空宽限期），并在确认派发前拒绝时返回 `frontend_overloaded`（JSON-RPC `-32050`，`retryable: true`，`uncertain: false`）。见[前端流控](docs/tools.zh-CN.md#前端流控)。
- 新增 `windows-wire` CI 作业（`.github/workflows/tests.yml`）和 `scripts/stress_native_wire.py`，在 Windows Python `3.11` 和 `3.14` 作业上各连续执行 50 次离线捕获，配备完整样本比对、75 秒挂钟看门狗、脱敏失败快照且失败后不自动重试。历史失败与验证范围见[持续集成](docs/development.zh-CN.md#持续集成)。`2026-12-24`，Stage 4 提交 `4df065d5f6303f6fa80f78882b88f24ce9f34943` 上的两项 GitHub `windows-wire` 作业均在首次运行时通过，分别为 Python `3.11.9`（[作业 159655240341](https://github.com/houyhlouis/codex-mcp/actions/runs/51650561684/job/159655240341)）和 Python `3.14.11`（[作业 159655239929](https://github.com/houyhlouis/codex-mcp/actions/runs/51650561684/job/159655239929)）。下载的报告独立核验了每个解释器各 `50` 次连续成功，交替执行 `25` 次 `event-first` 和 `25` 次 `ack-first`，全部匹配预期的 Windows 样本 SHA-256 `9e9bf217d886906daa959ad469c0560fe9c5109230ee44a5dc13cb8cc5a86971`。本地 Linux 的 Python `3.11.18` 和 `3.14.4` 各自运行了 `1,984` 项测试（`OK`，跳过 `10` 项特定平台测试），并各自完成 `50` 次匹配的 Linux 捕获。两次历史失败及根本原因未确认的说明均予保留。`2026-12-25`，提交 `4df065d5f6303f6fa80f78882b88f24ce9f34943` 上的全部 14 项必需作业在 [Actions 运行 51650561684](https://github.com/houyhlouis/codex-mcp/actions/runs/51650561684) 中通过（此前一项未分配到运行器的 macOS 作业在同一 SHA 上重新运行后通过）。
- 新增第 8 阶段 F30 发布门禁（`scripts/release_ci.py`、`scripts/release_gate.py`、更新后的 `scripts/release_evidence.py` 和 `.github/workflows/publish.yml`）。必需的 `Tests` 矩阵现包含 `16` 项作业（`6` 项离线、`6` 项固定版本 `protocol`、`2` 项 `windows-wire`、`routing` 和 `upgrade`），另含独立的 `protocol-canary`。早先的 `14` 项作业运行不满足此 `16` 项门禁。手动启用的可信发布要求匹配包版本的发布标签、确切提交与确认文本（`publish codex-local-mcp`）、经独立审核的同 SHA 手动金丝雀记录 `RUN_ID/ATTEMPT`、受保护 `pypi` 作业（`contents: read`、`actions: read`、`id-token: write`）在不重新构建的情况下核验确切构建产物 ID 与摘要，并在环境审批后复核运行快照与远程标签。`2026-12-26` 查询 PyPI JSON 时 `codex-local-mcp` 返回 `404`，未发布任何软件包，也不声明第 8 阶段托管 CI 或发布门禁已通过。
- 新增第 8 阶段 F28 离线重放测试数据与测试（`tests/fixtures/routing-v3/provenance.json`、`tests/test_routing_pilot.py`），记录 `2026-12-26` 的无计量 `24` 包盲测首步操作诊断（四个实验组共 `288` 条决策，每组首次选择和参数决策均为 `72/72` 且 `0` 无效，未执行调用，无逐决策用量，无正式受控研究通过结果，`full` 仍保持默认）。

## 0.4.0 — 2026-12-20

**客户端兼容性。** 本次更新属于 1.0 之前的次版本升级，新增静态工具发现功能，并为审批请求提供可选的审核模式。全部 34 个工具的名称、现有别名和操作回执均予以保留。默认工具集仍为 `full`，可选的 `core` 工具集仍列出 17 项。发起新的代码审查时，请使用与审查目标匹配的选择参数。如需同时接收各级子任务的事件，请沿用默认范围。分批升级期间若有多个版本并存，客户端需同时处理 JSON-RPC 参数错误和带 `isError` 的工具结果。

**发布状态。** GitHub 正式版 `v0.4.0` 于 2026-12-20 发布，对应提交 `55498873463dc6eb97123da183c8c443ac9b612a`。

**从 0.3.0 升级。** 请保留一份私有备份，在替换文件前用 `python3 server.py stop` 停止旧版 broker（如果指定过 `--config`，请沿用相同的配置）。broker 的身份标识包含版本号。如有[工具链访问授权](docs/configuration.zh-CN.md#工具链路径)被拒绝，请缩小授权范围，然后重启 MCP 客户端。数据库结构版本仍为 11。提交新工作前，请先检查结果尚不确定的操作。

### 新增功能

- 新增可选参数 `mode`（`"details"` 或 `"prompt"`）。调用 `codex_review_request` 时，可以选择以只读方式查看详情或弹出人工审核提示框。原有的 `offset` 行为以及审批和继续处理请求时的各项安全措施保持不变。
- 进一步说明了 `core` 和 `full` 工具集的区别。对于精简工具集中隐藏的工作流程（将后续工作加入队列、查找项目技能、发起代码审查），指南明确建议使用 `full` 连接。同时更新了工具目录的大小数据。
- 扩充了 `scripts/routing/protocol-v2.json` 中的离线路由评估用例（`RT-17` 至 `RT-29`），支持经授权后重新连接到 `full` 工具集以接续工作，并在 `scripts/routing/evidence.py` 中加入验收条件检查。
- 只要配置有效，即使没有安装 Codex，两种工具集的客户端都能通过旧版 `initialize` 或新版 `server/discover` 发现服务，并通过 `tools/list` 列出工具。broker 处理请求仍需要可信的 Codex 可执行文件。运行模型前请先登录。
- [协议检查工具](docs/development.zh-CN.md#可选的兼容性检查)新增 `--stdio-smoke`，无需账号即可进行原生协议初始化并读取一次本地配置。固定版本和最新版本的 CI 检查均启用此选项。在本地 Linux 环境的检查中，Codex 0.167.0 的结果为 `pinned`，0.172.0、0.177.4 和 0.179.0 的结果为 `compatible`。这四个版本均通过了 stdio 检查，未启动模型回合。
- 现在可用 `scripts/release_evidence.py` 为每次提交记录[发布验证依据](docs/development.zh-CN.md#发布检查清单)。其可选的本地标签检查功能可离线比对版本、SHA 和填报的 CI 结果，无法验证远程作业，也没有发布功能。
- 全套参考文档均提供英文和简体中文版本，默认显示英文。使用 `scripts/build_wiki_zip.py` 可离线导出和验证双语 [GitHub Wiki 压缩包](docs/development.zh-CN.md#wiki-压缩包)。脚本不会发布任何内容。

### 问题修复

- **安装诊断。** `doctor` 现在可以区分配置有效但可执行文件缺失或已移到其他位置（`config_ok` 和 `binary_missing`）与配置无效（`config_invalid`）两种情况。TOML 格式有误时绝不会改用备用方式启动。报告分别列出用户指定的选项和实际尝试的检查。在 Windows 上，拒绝旧版 `unelevated` 沙箱时仍返回 `native_protocol_incompatible`。启动期间断开连接仍报告 `transport_unavailable`。
- **原生协议兼容性。** 版本、Schema 和 stdio 检查均使用隔离的主目录，只传入允许列表中的环境变量。子进程提前关闭管道时，只要清理成功，stdio 检查就会保留原始协议错误。检查工具现在会沿着 Schema 中匹配的备选分支继续检查，消除了 Codex 0.177.4 中关于 `DynamicToolCallResponse` 的误报。对于未经测试的版本，会区分已确认缺失的可选方法、缺失的必需方法、格式错误的消息以及未覆盖的消息结构。已测试的 CLI 版本仍须具备所有方法，且 Schema 哈希值必须与已审核的值一致。
- **沙箱读取权限。** 桥接服务在加载配置时会对照项目边界检查 [`toolchain_paths`](docs/configuration.zh-CN.md#工具链路径)，启动时还会再次检查。替换文件前请停止旧版 broker。若有授权被拒绝，请将范围缩小到具体的工具文件或目录后再重启。
- 减少了任务解码、执行句柄相关 SQL 操作、查询靠后页面时的项目检查以及模型列表分页查询中的重复工作。统一了操作投递阶段、工作区占用记录的核对方式，以及选择审查目标和项目的规则。这些第 3 阶段的改动无需迁移数据库结构，也无需更改工具目录。
- **同一回合的更新或延迟到达的进度消息会使对话线程级表单提前过期。** 过去，Codex 发出的 `elicitation` 表单若不带原生 `turnId`，同一回合内的更新或延迟到达的进度消息都可能导致表单提前关闭。现在，收到这类消息时，对话线程级表单仍会保持待处理状态，直到当前回合切换或结束。收到回答、原生端处理完请求、请求过期或连接断开都会关闭表单。一次性人工授权、原生请求的原始参数、哈希值和决定回执均保持不变。
- **全局结果的分页续查与待处理请求的范围。** 在 `codex_events` 的全局 `view: "outcome"` 视图中，每页最多列出 50 个任务。按 `tasks_next_offset` 翻页时需保留并累积各任务的游标，待处理请求用 `pending_requests_next_cursor` 续查。只有在全局查找任务时才会过滤掉无权访问的项目。在 `codex_events` 中同时指定 `include_descendants: false` 和 `task_id` 时，事件和待处理请求都只涵盖指定任务。单独调用 `codex_requests` 时仍涵盖整个任务组。
- **验证原生内联代码审查的目标。** 调用 `codex_review` 时，如果使用新的 `operation_id` 且目标字段不匹配，系统会在受理操作或让原生端执行新工作之前拒绝请求。映射到内联 `review/start` 的方式、已有回执、别名以及防止过期标识复用的墓碑记录均保持不变。
- **MCP 错误的返回方式和响应丢失时的处理。** 在 MCP `2025-11-25` 和 `2026-07-28` 中，`tools/call` 可识别的参数值错误会返回 `isError: true`（更早的协议版本仍返回 `-32602`，因此多版本并存时需处理这两种情况）。分派前超时会设置 `uncertain: false`。若 `codex_review_request` 或 `codex_respond` 的 `tools/call` 响应丢失，错误信息会包含 `pending_request_id`。若 `tasks/update` 的响应丢失，则包含 `mcp_task_id`。
- **原生端读取或恢复失败时，系统曾误报对话不存在并建议删除。** 过去，原生端拒绝读取或恢复请求时，系统会返回 `state_conflict`，声称对话已不存在并建议调用 `codex_delete`。现在，原生端拒绝请求时会保留已有的工作区占用记录，返回经过脱敏的 `native_rejected` 错误，并在有原生错误码时附上数值型 `native_code`。传输失败或确认丢失时则可能返回其他错误码，或表明无法确定是否投递成功。请先查看 `codex_get` 和 `codex_history` 的结果，确认仍需恢复后再重试 `codex_resume`，并使用新的 `operation_id`。系统不会自动删除任何内容，仅凭检查失败也不能判定应当删除。用 `codex_delete` 永久删除现有对话时，必须由所有者明确表示要删除，并提供 `confirm_thread_id`。如果原生历史记录缺失或无法读取，要在本地移除相应任务，须由用户另行确认，服务器也必须经过两轮检查确认对话不存在。
- **请求被拒绝且确认未发出后，重试 `tasks/cancel` 只会返回上次的错误。** 过去，MCP 2026-07-28 的 `tasks/cancel` 对每个任务句柄都复用一个固定的中断标识，写入前的临时拒绝会阻止后续重试。现在，若能确认被拒绝的请求尚未发出，等任务恢复且与 Codex 的连接正常后，可显式重试 `tasks/cancel`，沿用同一 `taskId` 即可再次尝试中断原来的回合。对于已经受理或结果不确定的中断请求，系统仍只返回已有记录，不会再次发送中断。调用方仍需轮询到任务进入终态。系统不会自动重试，也不会中断后续回合。普通 `codex_interrupt` 的操作标识和预算触发的协作式停止重试机制均保持不变。

## 0.3.0 — 2026-11-28

本版包含根据 0.2.4 独立审计（日期为 2026-11-25）做出的修复和改动，还修复了这次工作中发现的两个小问题。对于已有配置，工具、参数、设置和默认值均未改变（`core` 工具集为可选项，默认仍为 `full`）。状态数据库的结构也未改变，因此 0.2.4 仍可打开 0.3.0 用过的状态文件夹。

**发布状态。** GitHub 上的 `v0.3.0` 于 2026-11-29（UTC）发布，对应提交 `620a44e70ed50b1d7b6054f76a51e8fab21f5bc2`。此次标签触发的 CI（[Actions 运行记录 46228164476](https://github.com/houyhlouis/codex-mcp/actions/runs/46228164476)）中，覆盖不同操作系统和 Python 版本的六项离线作业及固定版本的 `protocol` 作业均通过，`protocol-canary` 按设计跳过。0.3.0 未使用真实 Codex 账号运行测试（见[发布检查清单](docs/development.zh-CN.md#发布检查清单)）。

- **本地验证（Linux、Python 3.11.18 和 3.14.4、Codex CLI 0.167.0）。** 两个 Python 版本均通过了 1,459 项离线测试（跳过 10 项特定平台的测试）。MCP 官方 Python SDK 1.26.0 检查、`pip install .` 安装及 `codex-local-mcp` 命令检查、wheel 包和源码分发包检查（`scripts/release_check.py`），以及源码压缩包的构建与检查均通过。`scripts/check_protocol.py` 对 Codex 0.167.0 给出的结果是 `pinned`（与已审核的 Schema 哈希值一致），对 Codex 0.172.0 给出的结果是 `compatible`。使用模拟 Codex 和临时状态文件夹进行的升级与回滚验证也已通过。先由 0.3.0 创建并继续一个任务，再由 0.2.4 读取并继续同一任务，然后由 0.3.0 再次读取，最后将 0.3.0 生成的备份交给 0.2.4 打开（通过 19/19 项检查）。broker 重启、重新连接和 MCP 适配器的离线测试均通过。
- **GitHub Actions 验证（2026-11-28，运行编号 `46164023190`）。** 首次运行时（提交 `063930ac`），仅供贡献者使用的路由评估工具有一项测试在 Windows 上失败。修复该问题后增加了跨平台回归测试。修复后的运行 `46164023190` 中，全部六项离线作业（Ubuntu、Windows 和 macOS，Python 3.11 和 3.14，包括两项 Windows 作业）和固定版本的 `protocol` 作业均通过了所有步骤。
- **验证范围及后续的金丝雀测试。** 在 2026-11-29 由 `v0.3.0` 标签触发的运行中，`protocol-canary` 按设计跳过。另外两次定时运行使用了默认分支 `main`，其 SHA 与 `v0.3.0` 相同。这项不阻碍发布的金丝雀测试于 2026-11-30 在 Codex CLI 0.172.0 上通过（[作业 141971898037](https://github.com/houyhlouis/codex-mcp/actions/runs/46454009864/job/141971898037)），于 2026-12-14 在 Codex CLI 0.177.4 上失败（[作业 152024995063](https://github.com/houyhlouis/codex-mcp/actions/runs/49393848909/job/152024995063)）。失败原因是早期的检查工具漏掉了 `DynamicToolCallResponse` 所引用的一个备选分支中的字段。0.3.0 未针对真实 Codex 运行测试（`live_smoke.py`、`live_controls.py`、`live_supervision.py`）。`core` 工具集尚未用真实模型评估，仍为可选项。未向 PyPI 发布任何内容。
- **更新。** 先停止正在运行的 0.2.4 版 broker（运行 `python3 server.py stop`，如果指定过 `--config`，请沿用相同的配置），再替换文件或运行 `git pull`，然后重启 MCP 客户端。由于 broker 的身份标识包含软件包版本，如果更新后旧版 broker 仍在运行，客户端会拒绝连接并返回 `broker_identity_mismatch`（*"A broker started by a different version or configuration is still running"*）。见[更新](docs/installation.zh-CN.md#更新)。

### 问题修复

- **上下文文件按解码后的字符数计算大小，非 UTF-8 文件会触发 `internal_error`。** 过去，`context_files` 的 512 KiB 总量限制按字符数计算。如果文件由占 4 字节的 UTF-8 字符（如表情符号）组成，磁盘上的实际大小可达 2 MiB。遇到无效的 UTF-8 文件时，调用会失败并返回 `internal_error`（`uncertain: true`），已结束任务的工作区也可能一直被占用，直到调用 `codex_resume`。现在，单个文件最多 262,144 字节（256 KiB），合计最多 524,288 字节（512 KiB），均允许恰好达到上限。两项限制都按磁盘上的字节数计算，包括文件开头可能存在的 UTF-8 字节顺序标记。非 UTF-8 文件会在任何操作开始之前被拒绝，返回 `invalid_arguments`（`Context file "..." is not valid UTF-8 text`、`retryable: false`、`uncertain: false`）。不会向 Codex 发送任何内容，也不会创建任务、占用工作区或更改任务状态。修正后请使用新的 `request_id` 重新调用。
- **预算触发自动停止时，系统只尝试中断当前回合一次。** 过去，达到软限制（`max_active_seconds`、`max_tokens`、`max_output_bytes`）触发协作式停止时，如果未能向 Codex 发出中断，服务器不会重试，`codex_get` 也不显示结果。现在，若能确认中断未发出（例如出现 `Codex native message timed out before it was sent`，或 Codex 在写入前断开了连接），只要任务、回合、Codex 连接和当前生效的停止请求均未改变，服务器就会依次间隔 1、2 和 4 秒重试（总计最多尝试 4 次）。结果不确定的中断绝不会自动重发，broker 重启后也不会继续重试。`budget_stop` 现在包含 `stop_id` 和 `interrupt`，后者列出 `state`、`task_id`、`turn_id`、`attempts`，需要人工干预时还会给出 `next_steps`。每次状态变化都会以 `bridge/budget_interrupt` 事件记录在 `codex_events` 中。
- **在 macOS 和 Linux 上，MCP 客户端与 broker 之间的请求在连接、发送和关闭时都没有超时限制。** 过去，只有等待 broker 响应时才有超时限制。如果连接、写入或关闭卡住，等待可能一直持续下去。客户端停止读取也可能拖延 broker 关停。现在，建立连接、发送请求和等待响应共用一个时限（工具调用 90 秒，内部 `ping` 为 2 秒），关闭时最多等待 1 秒，随后强制断开。broker 读取请求、发送响应和关闭连接的时限分别为 10 秒、5 秒和 1 秒。无响应的客户端不再会阻塞 `stop` 或关停流程。发送前超时返回 `transport_unavailable`（`Broker request timed out before it was sent`、`retryable: true`、`uncertain: false`）。等待响应时超时返回 `native_timeout`（`Timed out waiting for the broker reply. Inspect task state before retrying.`、`uncertain: true`）。这也适用于 MCP 2026-07-28 任务句柄，以及在 `codex_review_request` 中提交人工决定后 broker 响应丢失的情况，后者原先会返回 `Review timed out; no approval was sent`。响应被截断时现在返回 `Broker disconnected; reconnect and inspect task state before retrying`。（Windows 命名管道没有变化。）
- **断开连接后，`codex_resume` 可能继续把较早的进度消息作为 `summary`。** 过去，如果服务器在断开连接期间漏收了 Codex 的最后几条消息，即使 Codex 保存的历史记录里已有最终回答，`codex_resume` 恢复回合后仍会保留一条较早的进度消息作为 `summary`，之后每次调用 `codex_resume` 都是如此。现在，`summary` 按 Codex 保存的历史记录顺序取本回合最后一条代理消息（如果服务器事件日志中同一条消息的文本更完整，则使用日志中的副本）。读取历史记录的时限仍为 5 秒。`projection_sources.summary` 和 `reconciliation.projection_sources.summary` 会记录文本来源（`journal` 或 `native_history`，对于日志条目还会记录 `event_seq`、`turn_id` 和 `method`）。若 `reconciliation.unknown` 中新增了 `summary_may_be_stale`，表示恢复时无法确认 `summary` 是否为最新消息。
- **`doctor` 检查大型数据库的完整性时一律在 2 秒后超时，无法检查时只给出笼统的状态文件夹修复建议。** 过去，SQLite 的快速完整性检查总是在 2 秒后停止，因此即使大型数据库完好无损，检查也可能报告 `database_unchecked`，并提示 `Fix the state folder problem reported above, then run doctor again.`。对于数据库繁忙、被锁定、无法读取或只有写入日志的情况，给出的建议也完全相同。打开数据库时遇到的操作系统权限错误会被报为 `database_corrupt`，SQLite 扩展错误码则被归为 `database_layout_invalid`。现在，检查时限以 2 秒为基数，数据库文件每满 64 MiB 增加 1 秒，最多 60 秒（小于 64 MiB 时为 2 秒，413 MiB 时为 8 秒，达到或超过 3,712 MiB 时为 60 秒）。若仍未按时完成，`doctor` 会发出 `database_check_timeout` 警告（`Doctor did not finish checking the SIZE database at PATH within N s.`），建议用 `backup` 保存数据一致的副本，并在审核 `prune` 清理计划后，带上 `--compact` 应用该计划以减小文件大小。对于其他 `database_unchecked` 问题，系统会根据具体原因给出建议，包括数据库繁忙或被锁定、无法打开、访问权限或只读错误，以及存在写入日志但缺少共享内存文件。打开数据库时的权限错误改报为 `database_unchecked`（`Access to the database at PATH could not be verified.`），不再误报为 `database_corrupt`。SQLite 扩展错误码也按实际原因分类，不再统一归为 `database_layout_invalid`。`doctor --json` 新增 `facts.database.check_seconds_allowed` 和 `facts.database.check_seconds_used`（四舍五入到毫秒）。报告的 `format` 仍为 `1`，退出码不变。（此问题并非由审计发现。）
- **参数冲突要等到工作开始后才会被拒绝。** 以下参数组合存在冲突或缺少必要参数。把 `workdir` 和 `project_id` 同时传给 `codex_start` 或 `codex_sessions`，或两者都不传，都会触发此问题。其他情况还包括调用 `codex_sessions` 的 `action: "import"` 时缺少 `confirm_stopped: true`，调用 `codex_send` 的 `mode: "steer"` 时缺少 `expected_turn_id` 或带有 `model`、`effort` 或非空的 `output_schema`。此外，在 `codex_events` 的 `view: "outcome"` 中使用相互冲突的选择参数、`tasks_offset` 或 `cursors`，在 `codex_get` 的 `view: "result"` 或 `view: "permissions"` 中把 `limit` 设为大于 200 的值，`codex_review` 的审查目标缺少所需的 `branch`、`commit` 或 `instructions`，以及在 `codex_queue` 的 `action: "reorder"` 中传入空的或含重复项的 `ordered_ids`，也会触发此问题。过去，系统要等到读取文件、加载任务、询问 Codex 或记录操作后才拒绝这些调用，导致部分调用被标为 `uncertain`。现在，系统会在一开始就拒绝上述调用，既不会向 Codex 发送任何内容，也不会留下操作记录，错误码和消息与之前相同。和其他参数错误一样，这类被拒绝的调用不会记在操作标识（`request_id`/`operation_id`）下，修正后可以继续使用这个未用过的标识。之前的调用已经用过的标识仍会返回已保存的结果、冲突或拒绝信息。
- **分页读取已保存的大型产物时，每翻一页都会重新计算整个产物的哈希值。** 过去，每次调用 `codex_get` 并指定 `view: "artifact"` 时，系统都会先读取整个已保存的产物并计算完整的 SHA-256，再返回所请求的页面。读取 16 MiB 的产物，按默认每页 65,536 字节计算，共需 256 页，累计要为 4 GiB 数据计算哈希值，耗时约 7 秒。现在，首次读取时会一次性核对完整大小和 SHA-256，并把已验证的字节保存在 broker 内存中，以供后续分页读取。缓存最多容纳 128 个产物，总计不超过 64 MiB，优先淘汰最久未使用的项，在 broker 停止或重启时清空，没有可调的配置项。现在读完 16 MiB 的产物只需计算一次哈希值，耗时约 0.05 秒（4 MiB 约 0.012 秒，8 MiB 约 0.024 秒，32 MiB 约 0.14 秒），耗时与大小成正比。参数、限制、结果字段、错误码和消息、数据库结构、任务范围和清理检查（`artifact_not_found`）均未改变。实时文件（`kind: "live_file"`）仍会逐页重新读取并检查，嵌套回合（如内联审查）产生的日志产物在每次读取时仍会重新构建并检查。存储内容若已损坏，首次读取就会失败并返回 `artifact_version_mismatch`。如果存储的字节或日志事件内容在缓存副本通过验证后才受损，系统要等到该副本被移出内存或 broker 重启后才能发现。在此之前，系统只提供已验证的原始字节，绝不会返回损坏的内容。
- **受理操作时若因意外的本地错误拒绝请求，首次调用和重试收到的响应不一致。** 过去，服务器在受理操作时（尚未向 Codex 发送任何内容）若遇到意外的本地错误而拒绝请求，例如 `OSError` 这类不属于服务器自定义错误的异常，即使可以确定操作未执行，首次调用仍会报告 `transport_unavailable`（`uncertain: true`，下一步为 `Reconnect and inspect codex_get; use codex_resume to reconcile`）。用同一 `request_id` 重试却会返回已保存的响应 `internal_error`（`uncertain: false`，下一步为 `Inspect codex_status, codex_get and codex_events before repeating a mutation`）。现在，首次调用就直接返回已保存的响应，因此首次调用与使用同一标识的每次重试结果完全一致（`code`、消息、`retryable`、`uncertain`、`next_steps` 和 `ids` 均相同）。此行为适用于直接工具调用、两个 MCP 适配器、MCP Tasks（创建任务遭拒时返回 `resultType: "complete"` 和 `isError: true`，不提供任务句柄）以及 `python3 server.py call`（仍仅将消息输出到标准错误，并以退出码 1 结束）。重复使用同一标识仍只返回已保存的响应，不会执行操作。解决问题后请换用新的 `request_id`。另有一种已知情况仍未改变。如果同类错误发生在 broker 内部后续的受理步骤（延迟受理），即使操作已被拒绝，保存的响应仍为 `transport_unavailable` 和 `uncertain: true`。现在首次调用和所有重试都会显示这一已保存的响应。（0.2.4 也有此问题。本轮审查时发现，审计报告中未提及。）
- **Codex 的 `thread/read` 响应格式错误时，恢复过程中的报错未说明原因。** 桥接服务会向 Codex 发出 `thread/read` 请求，用于执行 `codex_resume` 以及重新连接后或启动时的自动检查。过去，如果响应结构不符合预期，`codex_resume` 就会返回没有说明原因的 `internal_error`，遇到某些结构则会在尝试三次后返回 `state_conflict`。自动检查记录的错误含糊不清，有些响应结构还会导致其他任务的启动检查中止。现在，这类响应会被报为 `native_protocol_incompatible`（`method: "thread/read"`，附带 Codex 版本和原因，`retryable: false` 表示不能用同一 `request_id` 重试，另有 `uncertain: true`）。错误消息为 `native_protocol_incompatible: thread/read in <Codex version>: <reason>. Inspect codex_status and codex_history before resuming`。具体原因可能为 `result must contain a thread object`、`thread.status must be an object`、`thread.status.type must be a string`、`thread.id must be a nonempty string` 或 `thread.cwd must be a nonempty path string without a NUL character`。自动检查会记录任务事件 `bridge/protocol_error`（包含 `"scope": "task"`、错误码、原因和恢复提示 `Inspect codex_history and retry codex_resume with a new operation_id`，可用 `codex_events` 查看），保留所有工作区占用记录及任务状态，按通常的间隔稍后重试。`codex_resume` 失败后，调用 `codex_get` 并指定 `view: "reconciliation"`，可以看到 `resume_failed:native_protocol_incompatible` 列在 `reconciliation.unknown` 中，且结果显示 `reconciliation.rebuilt: false`。系统不会释放任何资源，不会把任何回合标为已结束，也不会重放提示词或命令。任务会继续占用文件夹（`codex_resume` 失败时会照常增加一条 `uncertain` 占用记录，原因为 `operation_outcome`），直到后续格式正确的响应证实对话无误。可以再次调用 `codex_resume` 并使用新的 `request_id` 进行验证，空闲任务也可以等待后续的自动检查（运行中的回合保留自己的占用记录）。（0.2.4 也有此问题。本轮审查时发现，审计报告中未提及。）

### 变更

- **重构内部实现，方便维护。** 现在，工具参数只在 `tools.dispatch` 中规范化一次。早期保存的操作统一由辅助函数 `tools.legacy_operation_arguments` 补齐默认参数，`execution_plans.py` 也使用该函数。每项工具对外提供的说明现只在 `tools.py` 中维护一份，单独的覆盖表已移除。意外异常统一由一个函数（`security.exception_code`）映射到错误码（`native_timeout`、`transport_unavailable`、`internal_error`），工具错误的标注逻辑也集中在 `tools.py` 中。服务器指令（`INSTRUCTIONS`）和人工审核的展示逻辑（`review_notice`、`review_form`、`review_schema`）已移至 `mcp_presentation.py`（由 `mcp.py` 重新导出），供两个 MCP 适配器和终端的 `review` 命令共用。项目身份和可用性检查已移至 `projects.py`，供 `store.py`、`service.py`、计划和 worktree 共用。结果封装（`result_version`、`ok`）、大小计算、截断以及响应和帧的大小限制已移至 `results.py`（由 `tools.py` 重新导出）。Codex 发出的请求（审批、提问、`ask_parent`）交由独立的 `Service._handle_native_request` 处理。恢复时判断保留或释放哪些工作区占用记录的逻辑已改为纯函数（`reconciliation.classify_native_claims`）。工具、参数、默认值、结果、错误码、设置和审批行为均未改变，对外提供的工具目录也逐字节保持一致。
- **工具说明和服务器指令更清晰。** 改写了 15 项工具说明（`codex_status`、`codex_models`、`codex_start`、`codex_list`、`codex_get`、`codex_events`、`codex_send`、`codex_resume`、`codex_history`、`codex_respond`、`codex_review_request`、`codex_subagents`、`codex_delegate`、`codex_queue`、`codex_diff`），帮助客户端根据意图选择工具，并完善示例和重试指导。精简了部分共用参数的说明。完整版服务器指令（在 `initialize` 和 `server/discover` 中发送）由 1,249 个字符扩充到 3,266 个字符，增加了简短的 JSON 示例，并保留所有现有安全规则。工具、参数、默认值、枚举值、结果字段、错误码和审批行为均未改变。在各工具的 205 个参数中，仍有 112 个附带说明。MCP 2026-07-28 的 `tools/list` 结果为 53,596 字节（此前为 53,600 字节，未超过 54,000 字节的限制）。
- **原生协议检查成为 CI 和发布的必过项。** 过去，`.github/workflows/tests.yml` 中针对固定版本 Codex 的协议检查和针对最新版 Codex 的金丝雀测试都只能手动触发。现在，每次推送、提交拉取请求或手动运行时，都会在 Ubuntu 上执行固定版本的 `protocol` 作业，使用 `@openai/codex@0.167.0`。协议差异的分类必须为 `pinned`，还须通过离线兼容性测试和入站消息测试。检查失败会使工作流失败。`.github/workflows/publish.yml` 在构建或上传任何内容前，要求对本次提交（`github.sha`，调用 `tests.yml` 并设置 `pinned_only: true`）执行并通过同样的固定版本检查。每周的金丝雀测试（`protocol-canary`，使用 `@openai/codex@latest`，每周一 UTC 04:23 执行，也可勾选 **protocol** 手动触发）无需模型推理，用于检查协议变化，不会导致 CI 失败或阻止发布。`scripts/check_protocol.py` 现在使用全新的空 `CODEX_HOME` 和精简的环境变量运行 Codex，计算所生成 Schema 包的哈希值（对已测试版本会与 `tests/fixtures/native-schema-hashes.json` 比对，可用 `--update-fixtures` 更新基准数据），并将协议差异分为五类（`pinned`、`compatible`、`breaking`、`unsupported`、`error`）。使用 `--report FILE` 可写入 UTF-8 编码的 JSON 报告。退出码不变（`pinned` 和 `compatible` 为 0，其余为 1）。

### 新增功能

- **可选的 `core` 工具集。** `serve` 现在支持 `--tool-profile {full,core}`（默认为 `full`，值无效时以退出码 2 结束）。其他 CLI 命令（`call`、`review`、`doctor`、`status`、`stop` 等）不接受该选项，始终可见全部 34 个工具。`core` 按照与 `full` 相同的顺序和定义列出 17 个核心工具，并附上较短的服务器指令。工具目录的字节数减少约 49%，例如 MCP 2026-07-28 的 `tools/list` 结果从 53,596 字节降至 27,551 字节。调用仅限完整工具集的 17 项工具中的任意一项，都会在向 broker 或 Codex 发送任何内容之前被拒绝。此时返回 JSON-RPC 错误 `-32602`，`error.code` 为 `tool_not_in_profile`（`retryable: false`、`uncertain: false`）。每个连接使用固定的工具集，更改时须更新客户端配置、重启 MCP 服务器、重新连接并刷新工具缓存。工具集选择不保存在配置文件中，也不能用作安全边界。配置相同的 `core` 和 `full` 前端共用一个 broker。新旧配置均默认使用 `full`。`core` 仍为可选项，由于尚未用真实模型评估，目前暂不推荐使用。
- **供贡献者使用的路由评估工具。** 新增离线开发工具（`scripts/routing_eval.py` 和 `scripts/routing/`，不随软件包安装），可以使用脚本策略（`oracle`、`negative`）或外部模型客户端（`command`），针对不同版本的工具目录，用模拟 Codex 运行 16 个路由用例。报告涵盖工具选择、参数、完成情况、拒绝情况、意外改动、尝试执行的禁止操作和额外开销。尚未评估任何真实模型。

## 0.2.4 — 2026-11-25

本版根据 0.2.3 的独立审计（日期为 2026-11-23）修复了以下问题。请在更新前停止 broker（运行 `python3 server.py stop`，如果指定过 `--config`，请沿用相同的配置），更新后重启 MCP 客户端。状态数据库的结构与 0.2.0 相同。

### 问题修复

- **使用不同 `CODEX_HOME` 文件夹的两个客户端可能共用一个 broker。** 过去，只要配置和状态文件夹相同，第二个客户端的工具调用就会在毫无提示的情况下使用第一个客户端的 Codex 主目录，可能用到另一个账号、另一份配置或其他历史记录。现在，加载配置时会将实际使用的 Codex 主目录（`CODEX_HOME`，未设置或为空时使用 `~/.codex`）解析为规范路径，作为 broker 身份标识的一部分。主目录不同的客户端会在运行任何工具之前被拒绝，返回 `broker_identity_mismatch`。如需同时使用不同的 Codex 主目录，请分别指定不同的 `state_dir` 文件夹。
- **向无响应的 Codex 进程发送消息时没有超时限制。** 过去，向 Codex 发送请求时，只有等待回答这一步有 30 秒的时限。如果 Codex 停止读取输入，一次卡住的写入就可能无限期地阻塞后续所有消息，连其他任务组的中断请求和审批回答也会受影响。现在，每个发往 Codex 的请求从等待发送、发送到等待回答，总时限为 30 秒。对 Codex 请求的回答和其他消息也有 30 秒的发送时限。尚未发送任何内容就超时时，返回 `native_timeout` 和 `retryable: true`。发送期间超时时，返回 `native_timeout` 和 `uncertain: true`，关闭与 Codex 的连接，并按断开连接后的流程恢复。
- **调用 `codex_subagents` 并指定 `refresh: true` 时，返回的 `subagents` 列表没有分页。** 沿 `nextCursor` 翻页可以发现新的原生子代理，但每一页都从 `offset`（默认为 0）指定的位置返回本地列表，导致反复列出最前面的几个子代理，也没有提示如何列出其余子代理。结果中现在包含 `next_steps`，明确给出下一次调用。先用 `refresh: true` 和 `cursor` 反复调用，直到 `nextCursor` 为 `null`，再用 `refresh: false` 配合 `offset` 和 `next_offset` 分页列出所有已验证的子代理，每个只列一次，直到 `next_offset` 为 `null`。
- **工具指南中关于分页读取 `codex_review_request` 的停止条件有误。** 原指南要求调用方反复读取，直到 `detail_complete` 为 `true`，但请求跨多页时永远不会满足此条件。指南现已改为在 `next_offset` 为 `null` 时停止，将各页的 `detail` 文本拼接起来，再对照 `detail_total_chars` 和 `detail_sha256` 核验。
- **所选任务的请求数超过 1,000 时，`incident-export` 会失败。** 即使指定 `--limit 1` 也会失败，同时选择多个任务则更容易达到上限。无论怎样修改参数都无法解决该错误（`Unsupported or malformed structural incident fixture`，"Correct the arguments"）。现在，导出时会从所有选定的任务中合计保留最多 1,000 条请求，并报告省略的请求数。
- **安全指南将工具总数误写为 32，实际为 34，且对脱敏范围的描述过于宽泛。** 现已列出全部 34 个工具，并说明基于模式匹配的脱敏只适用于文本，二进制文件的内容会原样存储并返回。工具指南也对产物作了相同说明。

### 变更

- **MCP 目录中的工具说明更清晰。** 现在的说明解释了 `codex_review_request` 的两种用法（通过 `offset` 读取详情，或打开人工审核表单），指出处于活动状态的 `codex_goal` 可以让 Codex 持续工作并消耗额度，且其 `token_budget` 与任务组预算相互独立。还给出了最简有效的 `codex_plans` 规范和示例，列明了 `codex_get` 的视图、选择参数和分页单位，说明了 `codex_events` 如何按片段偏移量继续读取。最后，说明还解释了 `images`、`context_files`、`skills`、`output_schema` 和 `access`，以及使用 `codex_send` 引导当前回合时会拒绝哪些参数。
- **MCP 目录为较少使用的工具选项补充了简短说明。** `codex_revert` 明确说明它绝不会还原文件，`before_turn_id` 要填 `logical_turn_id`（由 `codex_history` 返回），且会移除指定回合及之后的所有回合。`codex_settings` 说明 `current` 只更改正在运行的回合，`next` 更改后续回合，任务组 `budget` 则立即生效，且只能由根任务设置。`codex_projects` 说明 `select` 用于注册已有文件夹，`create` 用于新建文件夹。`codex_worktrees` 说明 `plan_id` 的来源、`handoff` 会返回补丁产物，以及 `cleanup` 会移除由服务器管理的文件夹及其分支（`keep_branch` 为 `true` 时保留分支）。`codex_sessions` 说明了如何导入原生 Codex CLI 对话以及 `confirm_stopped` 的含义。`codex_terminals` 说明 `clean` 会停止该任务的所有后台进程，`codex_delegate` 说明是否使用子代理由父任务决定。`codex_respond` 说明它可以回答哪些请求、`response` 必须与请求类型匹配，以及任何回答格式本身都不能赋予审批权限。各工具的 205 个参数中，已有 112 个附带说明（此前为 105 个），原有说明全部保留。目录大小仍在 54 KB 的限制以内。工具、参数、默认值和结果均未改变。
- **历史记录较多时，`server.py prune` 生成清理计划的速度更快。** 在存有 40,000 条旧事件的测试机上，生成清理计划的耗时从约 2.6 秒缩短到约 0.2 秒。现在，耗时随历史记录量成正比增长，不再像以前那样增长得快。计划本身以及要移除或保留的内容均未改变。
- 共 1306 项离线测试（0.2.3 中为 1266 项）。

## 0.2.3 — 2026-11-17

修复了第三次 CI 运行在 Windows 上发现的问题。包含 0.2.2、0.2.1 和 0.2.0 的全部改动。请在更新前停止 broker（`python3 server.py stop`），更新后重启 MCP 客户端。状态数据库的结构与 0.2.0 相同。

### 问题修复

- **在 Windows 上，管道服务器停止后要等到 Python 下一次垃圾回收时才会释放句柄。** 管道操作被取消或超时时，用来结束操作的异常与抛出异常的代码形成了循环引用，导致已停止的服务器、它的线程和锁一直无法释放。在 Windows 上，这些对象会占用系统句柄。每停止一次服务器，Python 3.13 及更新版本会占用一个句柄，Python 3.11 则会占用约八个。现在，管道客户端、broker 的各个连接以及与 Codex 的连接中出现的异常也都用同样的方式处理，在处理完毕后立即释放。

### 变更

- Windows 管道测试现在会检查每个已停止的服务器能否在无需垃圾回收的情况下立即释放，且仍会在句柄数逐轮增加时判定测试失败。所有平台均新增测试，对管道、broker 和 Codex 连接中的异常进行同样的检查。
- 共 1266 项离线测试（0.2.2 中为 1229 项）。

## 0.2.2 — 2026-11-15

修复了第二次 CI 运行在 Windows 和 macOS 上发现的问题。本版未单独发布，已包含在 0.2.3 中。包含 0.2.1 和 0.2.0 的全部改动。请在更新前停止 broker（`python3 server.py stop`），更新后重启 MCP 客户端。状态数据库的结构与 0.2.0 相同。

### 问题修复

- 以 `.` 或 `.lock` 结尾的 worktree 名称会在对仓库执行任何操作之前被拒绝，返回 `name_invalid`（*The name cannot form a Git branch*）。Git 无法使用这样的分支名。过去，在 Windows 上要到后续步骤才会拒绝这样的名称，并给出容易误导人的 `unsafe_config` 错误。

### 变更

- 有几项 worktree 测试和 Windows 管道测试依赖 Linux 上的行为（行尾为 `\n`、路径中使用 `/`、隐藏文件可替换，以及在 Python 线程池启动前统计句柄数）。现在，这些测试在 Windows 和 macOS 上也能检查相同的行为。
- 共 1229 项离线测试（0.2.1 中为 1221 项）。

## 0.2.1 — 2026-11-14

修复了 0.2.0 首次在 Windows 和 macOS 上运行 CI 时发现的跨平台问题。本版未单独发布，已包含在 0.2.3 中。请在更新前停止 broker（`python3 server.py stop`），更新后重启 MCP 客户端。状态数据库的结构与 0.2.0 相同。如果从 0.1.1 更新，则按 0.2.0 一节中的说明升级数据库。

### 问题修复

- 在 Windows 上使用 Python 3.13 或更新版本时，私有文件夹会被误判为不安全而遭拒绝，导致加载配置、运行 `doctor` 和执行维护命令均失败。Python 现在为此类文件夹添加了一个属于文件夹所有者的权限条目（*OWNER RIGHTS*），核实所有者身份后即可接受这个条目。
- 在 Windows 上，Git 为共享 Git 目录记录的路径（`../..`）会被拒绝，导致无法使用 worktree。
- 在 Windows 上，指定某些日期时，`prune` 可能无法显示清理计划。

### 变更

- worktree 命令启动的 Git 进程数减少了一半。每个 Git 程序只检查一次版本，无需在每条命令前重复检查。这项改进对 macOS 和 Windows 影响最大。
- CI 改用 `scripts/run_tests.py` 运行测试。该脚本会在每项测试失败后立即输出异常回溯，显示测试卡住的位置，并列出耗时最长的测试。每项测试作业的时限延长到 45 分钟（此前为 15 分钟）。
- 共 1221 项离线测试（0.2.0 中为 1208 项）。

## 0.2.0 — 2026-11-14

本版在对 v0.1.1 进行审计后改进了稳定性，未单独发布，已包含在 0.2.3 中。请在更新前停止 broker（`python3 server.py stop`），更新后重启 MCP 客户端。下次启动时，系统会先在状态数据库所在目录保存备份，再自动升级数据库。

### 安全性

- **文件修改中有被隐藏的值时，必须由人工审核。** 如果服务器在供审核的补丁副本中隐藏了疑似凭据的值，只有你本人可以在客户端提示框或终端审核时接受这个补丁。即使启用了 `approval_relay`，主代理也不能接受。
- **文件审批会检查每一条路径。** 除了被修改的文件，现在还会检查重命名后的目标路径和请求指定的根目录。无法识别结构的补丁不能获批。
- **文件审批与展示给你的补丁绑定。** 接受补丁时必须提供请求中的 `proposal_hash`。如果 Codex 在回答发出前更改了补丁，回答就会被拒绝，请求仍保持待处理状态。客户端提示框和终端审核会自动传回该哈希值。
- **回答只会发送到已经验证的对话。** 重启或重新连接后，必须先重新向 Codex 核实对话（`codex_resume`），否则审批、目标或排队指令都会被拒绝。权限路径会相对于对话已验证的工作目录解析，并在发送前再次检查。
- **在所有平台上查找 `codex` 时，都只搜索 `PATH` 中的绝对路径。** 空项和相对路径（如 `.`）都会跳过。此前，macOS 和 Linux 仍会使用这些条目。

### 问题修复

- 重命名或其他需要等待 Codex 响应的控制操作可能会用旧的 `running` 状态覆盖已结束回合的状态。
- 新回合可能显示上一回合的差异和仅适用于上一回合的设置。
- 添加到队列的请求被拒绝后，即使没有任何内容入队，任务仍显示为 `queued`。
- 不授予任何权限的回答（如 `{"network": {"enabled": false}}`）也需要人工处理。
- 将 `codex_binary` 设为相对路径时，客户端可正常使用，但 broker 会失败。现在会明确提示并拒绝相对路径。请使用绝对路径。
- 中断请求或拒绝审批的回答可能被其他项目耗时较长的调用阻塞。
- 回合结束后，处于活动状态的目标或排队中的指令未能继续占用项目。
- 大量待处理的大型审批请求可能使响应过大，超出 broker 的传输上限。
- Codex 短时间内发来大量事件时，这些事件会在内存中排队，队列长度没有上限。
- 在 Windows 上，如果客户端中途停止读取大型响应，可能会无限期地阻塞 broker 的工作线程。现在管道写入有时限，也可以取消。（当时尚未在 Windows 上运行，见验证状态。）

### 新增功能

- **`doctor` 命令。** `python3 server.py doctor` 无需启动任何服务或使用模型即可检查安装情况，检查项包括版本、找到 Codex 的方式、配置和状态文件夹、本地套接字、正在运行的 broker 以及数据库。`--json`、`--start-broker` 和 `--schema` 提供更多选项。
- **结构化错误。** 工具调用失败时，现会返回 `ok: false` 和一个 `error` 对象，包含稳定的 `code`、`retryable`、`uncertain`、`next_steps` 和相关 ID。成功结果新增 `ok: true` 和 `result_version: 1`，其他字段不变。见[工具参考](docs/tools.zh-CN.md#结果与错误)。
- **精简视图。** `codex_get`、`codex_list` 和 `codex_events` 支持 `view: "compact"`，可省略较长的字段和事件正文。轮询时使用此视图可节省上下文。
- **更明确的 ID 名称。** 现在可用 `operation_id` 和 `pending_request_id` 分别表示操作标识和待处理请求标识，原本兼有两种含义的 `request_id` 仍然可用。
- **回合结果。** 调用 `codex_get` 并指定 `view: "result"` 时，每个回合返回一条记录，列出 Codex 说了什么、报告了哪些命令和文件修改、各项内容的来源以及是否有缺失。大型内容和已修改的文件可作为产物（`view: "artifact"`）分块读取并用哈希值核验。
- **核对报告。** 重启或响应丢失后，`codex_resume` 会返回一份报告，列出请求内容、Codex 确认了什么、可以恢复什么以及哪些情况还不清楚。调用 `codex_get` 并指定 `view: "reconciliation"` 可查看最近一次报告。系统绝不会自动重复执行任何操作。
- **同时观察多个任务。** 调用 `codex_events` 并指定 `view: "outcome"`，一次即可查看最多 50 个任务的变化、待处理请求以及可直接用于读取各回合结果的引用。
- **权限说明和决定回执。** 待处理请求以统一格式列明申请访问的路径和网络权限。每次回答都会留下回执，记录由谁做出决定（客户端提示框、终端、审批转交机制或 Codex 自带的审核器）以及针对哪项提案。调用 `codex_get` 并指定 `view: "permissions"` 即可查看。
- **结构化问题与委派约定。** Codex 的问题和委派任务都可以附带可选的结构化信息，包括目标、约束、交付物、选项、证据引用和有效期。主代理可以选择一个选项来回答，回答与该问题严格绑定。纯文本仍然可用。结构化信息仅供参考，绝不能据此批准任何操作。
- **`backup` 和 `prune` 命令。** `python3 server.py backup` 可保存一份经过检查的状态数据库副本，即使 broker 正在运行也可以备份。`python3 server.py prune --older-than 30d` 会列出可以移除的旧数据，只有应用计划后才会执行删除。运行中的任务、待处理的审批或结果未明的操作所需的数据绝不会被移除。见[备份与清理](docs/installation.zh-CN.md#备份与清理)。
- **MCP 2026-07-28。** 服务器现已支持通过 stdio 使用 2026-07-28 版协议，包括审批表单和可选的 Tasks 扩展（`tasks/get`、`tasks/update`、`tasks/cancel`）。使用旧版协议的客户端不受影响。当时已对照公开规范检查，尚未用真实客户端验证。见[工具参考](docs/tools.zh-CN.md#mcp-2026-07-28-与-tasks)。
- **`incident-export` 命令。** 预览后可导出任务的结构，不含任何正文。这样就能报告问题，并将问题作为测试重放，无需分享提示词或代码。见[故障排除](docs/troubleshooting.zh-CN.md#只分享经过不分享内容)。
- 在 MCP 2025-06-18 及更新版本中，所有工具均提供输出 Schema。
- 如果展示的副本中隐藏了疑似凭据的值，待处理请求会显示 `content_redacted` 和 `redaction_count`。
- CI 新增 wheel 包和源码分发包检查（`scripts/release_check.py`），丰富了软件包元数据，并添加了只能手动触发的发布工作流。软件包仍未发布到 PyPI。
- 为状态数据库引入结构版本号，支持先备份再自动升级。遇到由更新版本创建的数据库时会拒绝使用，并保留原样。
- `codex_status` 和 `codex_capabilities` 会报告 Codex 兼容性状态（`tested` 或 `untested`）、支持的版本和事件积压情况。
- 当已安装的 Codex 缺少某项可选功能时，统一返回稳定的错误码 `optional_native_capability_unavailable`。
- 待处理请求、子代理和大型事件支持分页。大型请求在列表中显示摘要，使用 `codex_review_request` 可读取完整内容。
- `codex_get` 会显示项目仍被占用的原因（`workspace_claims`），以及结果是否可能不完整（`evidence_complete`、`evidence_gaps`）。
- **用 worktree 并行工作。** 设置 `worktrees = true` 后，`codex_worktrees` 可在仓库的同级目录下准备一个 Git worktree，将其注册为项目，以补丁产物的形式交回任务结果，并在没有未保存的内容时移除该 worktree。服务器调用 Git 时会禁用钩子和你的个人 Git 配置，拒绝使用可能导致 Git 执行程序的仓库。如果有任务正在仓库的主检出目录中工作，服务器也不会对该仓库执行 Git 操作。终端命令 `server.py worktree` 提供相同的功能。需要 Git 2.36 或更新版本。
- **计划。** `codex_plans` 可按依赖顺序执行最多 16 个步骤（启动、后续指令、审查），最多同时执行四个。可以设置优先级，以及失败时停止或继续的规则。如果某一步的结果未知，后续步骤会被阻塞，直到通过 `codex_resume` 查明结果。系统不会重试。
- **任务组用量与预算。** `family_usage` 会显示一个任务组的回合数、活跃时间、token 用量和已存储的输出量，并标明哪些用量未知。通过 `codex_settings` 设置的预算或在配置文件中设置的默认预算，会严格限制回合数与子代理数量。活跃时间、token 用量和已存储的输出量达到上限时，则通过协作式停止来控制（中断正在运行的回合，实际用量可能超出预算）。
- **在 Linux 上检查残留进程。** Codex 0.167.0 有时会报告沙箱内的命令已终止，但命令实际上还在运行。现在，服务器会在释放项目或有新任务准备占用项目前查找这类进程。只要还有残留进程，项目就继续保持占用，拒绝信息和 `doctor` 都会列出这些进程的 PID。同一对话中的后续指令不受影响。可用 `sandbox_process_check = false` 关闭检查。此功能不适用于 macOS 和 Windows。
- `codex_delete` 可以移除对话在 Codex 中已不存在的任务，从而释放其项目。`codex_resume` 遇到这样的任务时会给出相应提示。
- `scripts/live_supervision.py` 可针对真实 Codex 检查回合结果、产物、回执、结构化问题和委派约定。
- 新增可选的手动 CI 作业，可分别针对固定版本和最新版本的 Codex CLI 检查协议。

### 变更

- **只要项目中还有可能运行的工作，项目就会保持占用。** 如果一个任务还有后台终端、处于活动状态的目标或排队中的指令，就不能在同一文件夹中启动新的独立任务，直到这些工作结束或停止（`codex_terminals`、`codex_goal`、`codex_queue`）。同一对话中的后续指令不受影响。在 0.1.1 中，只有运行中的回合才会占用项目。
- **重启后，原来还在运行的任务会继续占用项目，直到调用 `codex_resume`。** 如果 broker 停止或崩溃时仍有回合或后台终端在运行，其中的命令可能仍在执行，而 Codex 已无法看到这些命令。项目会以 `processes_unverified` 为由保持占用，直到你检查完毕并调用 `codex_resume`。已经结束的任务会自动释放项目，从 0.1.1 更新后也是如此。见[仍在运行的命令](docs/troubleshooting.zh-CN.md#仍在运行的命令)。
- **请求被拒绝也算有了确定的结果。** 当服务器在向 Codex 发送任何内容之前就拒绝调用时（例如因为项目正忙），会将拒绝结果与 `request_id` 一起保存，重复调用会返回相同的错误。这类操作不再被报告为结果未知。
- **支持多种操作的工具会拒绝其他操作专用的参数。** 例如，调用 `codex_queue` 并指定 `action: "delete"` 时不再接受 `prompt`。此前这类参数会被忽略。传入值与默认值相同的参数仍会被忽略。
- 状态数据库升级到结构版本 11（支持预算和计划），仍会自动备份和升级，且无需读取已存储的历史记录。
- 状态数据库为每次处理事件都要执行的查询添加了索引，因此冗长的任务历史不再拖慢服务器。数据库会自动升级，即使历史记录很多，耗时也远低于一秒。
- 包含 34 个工具的目录大小保持在 54 KB 以下（较旧的 MCP 版本为 40 KB 以下），并由测试核验，避免不必要地占用客户端上下文。
- 任务结果（`summary`、`files`、`commands`、`plan`、`diff`、`error`）属于当前回合，新回合开始时会清空。`usage` 标明为累计用量。
- **内联代码审查按外层回合跟踪。** Codex 会在一个回合内嵌套另一个回合来执行审查，任务、结果、计划步骤和预算均以外层回合为准。`codex_history` 的回合记录新增 `logical_turn_id`，`codex_revert` 接受该 ID。虽然 Codex 会将子代理的回合与父任务的回合关联起来，但子代理的回合仍单独计数、独立结束。
- **在 Codex 打开对话前就停止的任务现在可以结束了。** `codex_resume` 无需联系 Codex 即可将这类任务标为 `failed`，设置 `native_conversation: "not_started"` 并释放项目。要删除这类任务，请将任务 ID 作为 `confirm_thread_id` 传入。过去，这类任务既无法恢复也无法删除。见[未送达 Codex 的任务](docs/tools.zh-CN.md#未送达-codex-的任务)。
- 共 1208 项离线测试（0.1.1 中为 83 项）。

## 0.1.1 — 2026-11-09

本版修复了一些问题。更新后请运行一次 `python3 server.py stop`，以便启动新版 broker。

### 问题修复

- **Windows 上的 CI 失败。** 过去，broker 一释放锁，`server.py stop` 和测试清理流程就会返回，但 broker 进程此时可能仍打开着 `broker.log`，导致删除或替换状态文件夹时出现 `WinError 32`。现在，`stop` 会等到 broker 进程退出后再返回。
- **Windows 上的 broker 可能停止接受连接。** 如果客户端建立连接后，在命名管道监听器接受该连接之前就断开了（`ERROR_NO_DATA`），监听线程会退出，导致 broker 在重启前一直无法访问。现在，监听器会重置管道并继续监听。另外，关停时同一个管道句柄还可能被关闭两次。
- **Windows 上的状态文件夹在每次收到请求时都会重写 ACL。** 这会导致每次调用都要把权限传递到整个状态目录树。现在，每次调用都会核验 ACL，只有在必要时才重写。
- **可能会从当前文件夹运行 `codex`。** 使用默认的 `codex_binary = "codex"` 时，如果 MCP 客户端的工作目录（通常是项目的检出目录）中有一个名为 `codex` 的文件，就会执行该文件而非已安装的 CLI。在 Windows 上，`shutil.which` 也会优先搜索当前文件夹。现在，不带路径的程序名只在 `PATH` 中查找。
- **主代理拒绝请求时仍被要求人工审核。** 文档中列出的拒绝格式 `{"permissions": {}, "scope": "turn"}` 和 `{"action": "decline", "content": null}` 都会被拒收，并提示 "Human review required"。现在，只要主代理的回答通过验证且不授予任何权限，系统就会接受。
- **申请权限时提供的相对路径会以 broker 的工作目录为基准解析。** 因此即使授权路径在任务的项目目录内，也可能被拒绝。
- **`service_tier: "default"`** 曾被当作服务等级 ID 保存并在之后发送给 Codex。现在，它会清除之前选择的服务等级，`codex_start` 和 `codex_settings` 的行为一致。
- **操作失败后复用标识时，错误信息不明确。** 首次尝试失败后，使用相同的 `request_id` 重试会输出 `inspect task None`。现在会显示原始错误及下一步操作建议。
- **测试数据存在竞态条件。** 模拟 Codex 没有以原子方式写入历史文件，导致测试在 Windows 上可能读到空文件。
- 在 Unix 上，如果与 broker 的连接未通过对端检查而被拒绝，日志中不再出现未处理异常的回溯。关闭连接前会显式释放锁。
- Codex 的问题没有标题时，信息征询表单不再报错。
- 缺少 `toolchain_paths` 条目时，现在会给出明确的配置错误提示。

### 变更

- broker 进程退出后，`stop` 报告 `{"stopped": true, "pid": ...}`。
- 如果其他版本或配置启动的 broker 仍在运行，现在会给出更清楚的错误提示，说明如何将其停止。
- CLI 新增 `--version`，并为每条命令提供帮助文本。
- CI 新增字节码编译步骤和软件包安装冒烟测试，源码压缩包检查也不再硬编码版本号。
- 重写了文档。README 现在包含完整的安装指南，其他文档精简为几份主题明确的指南。验证记录、与终端功能的一致性说明和研究笔记已整合到架构、限制和开发页面中。

## 0.1.0 — 2026-11-08

首次发布源码。
