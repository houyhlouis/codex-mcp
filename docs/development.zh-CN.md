# 开发

[English](development.md) | 简体中文 · [返回 README](../README.zh-CN.md) · [贡献指南](../CONTRIBUTING.zh-CN.md)

- [项目结构](#项目结构)
- [离线测试](#离线测试)
- [持续集成](#持续集成)
- [可选的兼容性检查](#可选的兼容性检查)
- [路由评估工具](#路由评估工具)
- [真实环境测试（消耗实际 Codex 额度）](#真实环境测试消耗实际-codex-额度)
- [发布包](#发布包)
- [源码压缩包](#源码压缩包)
- [Wiki 压缩包](#wiki-压缩包)
- [发布检查清单](#发布检查清单)
- [验证状态](#验证状态)

## 项目结构

```text
server.py                 直接从源码运行的入口（python3 server.py ...）
codex_local_mcp/          Python 包（仅依赖标准库）
tests/                    离线 unittest 测试套件和模拟的 Codex app-server（fake_codex.py）
scripts/                  兼容性检查、真实环境测试、源码压缩包构建脚本
docs/                     文档
examples/                 MCP 客户端配置和代理指令示例
.github/workflows/        持续集成（CI）
```

各模块的职责见[架构](architecture.zh-CN.md)。

## 离线测试

```bash
python3 -m unittest discover -v
python3 -m compileall -q codex_local_mcp tests scripts server.py
```

CI 使用 `python3 scripts/run_tests.py` 运行同一套测试，结果相同。每当测试失败，脚本都会立即打印异常回溯，即使中途取消运行，也能看到失败原因。如果单项测试运行超过 180 秒，脚本会打印所有线程的调用栈，之后每隔 180 秒再打印一次，测试仍会继续。运行结束时，脚本会列出耗时最长的 25 项测试。脚本会将参数传给 unittest 的测试发现机制，例如 `python3 scripts/run_tests.py -p "test_worktrees*.py"`。

这套测试无需安装 Codex、登录账户或安装第三方包。`tests/fake_codex.py` 用来模拟 `codex app-server`，行为可复现，既不会调用模型，也不会执行它所描述的命令。测试会将该文件复制到私有的临时文件夹中，因此即使文件丢失了可执行权限位（例如在 Windows 上通过 ZIP 压缩包传输后），也不影响运行。

以下是部分测试内容。

- 完整的实际进程调用链（MCP stdio 客户端 → `server.py serve` → broker → 模拟的 Codex）。
- MCP 握手与版本协商、工具校验、结构化结果、进度、表单提示，以及客户端不支持提示时的备用流程。
- 多个客户端共用一个 broker、客户端被强制终止、broker 崩溃与恢复，以及停止 broker。
- 审批流程，包括只有人工才能批准、无需人工即可拒绝、限制可选决定、仅能授予所请求权限的子集，以及项目外的文件补丁、涉及敏感信息的问题和未知请求。
- 按数量和大小对事件分页、重启后重放、脱敏，以及排除私有推理内容。
- 路径安全，包括路径遍历、符号链接、项目被替换、项目嵌套、私有文件夹、Unicode 路径，以及查找 `codex` 时始终排除当前文件夹。
- 原生控制功能，包括更改审核器和设置、计划模式、服务等级、子代理及其下级子代理、分叉、重命名、归档、删除、队列、代码审查、压缩历史、撤销对话轮次、目标、导入会话、参考文件和图片。
- 工具集配置（`test_tool_profiles.py`、`test_tool_profiles_ipc.py`）、工具目录表述是否清晰（`test_catalog_clarity.py`）、提前检查参数冲突（`test_selector_validation.py`）、产物分页（`test_artifact_paging.py`）和路由评估工具（`test_routing_eval.py`）。
- Windows 专用代码（命名管道、ACL）和 macOS 路径别名。前者仅在 Windows 上测试，后者仅在 macOS 上测试。

在受限沙箱中运行 IPC 测试时，必须允许使用本地 Unix 套接字和启动子进程。

### 2026-12-24 证据索引与分页合成探测对比

以下测量数据来自 `2026-12-24` 在隔离 Linux 环境运行的合成探测，不使用模型推理，也不构成生产环境延迟承诺。对比对象为已发布的 `v0.4.0`（`55498873463dc6eb97123da183c8c443ac9b612a`）和在 Stage 4 提交 `4df065d5f6303f6fa80f78882b88f24ce9f34943` 上测量的尚未发布的 `0.5.0` 候选版本。共享宿主机上的耗时仅供参考。请将这些数据与早期基线对比、外部 Glama 记录以及模型评估分开看待。

数据库结构版本保持为 `11`。对于大于 `16 KiB`（`PAGE_BYTES = 16 * 1024`）且不可变的 `turn_results` 修订记录，`codex_local_mcp/evidence_pages.py` 会按需创建可丢弃的 `evidence_offsets`（`WITHOUT ROWID`）表，存储带摘要校验的稀疏 UTF-8 字节偏移量、一条头部记录以及一条 `terminal` 前缀指针。索引读取使用 SQLite 增量 Blob I/O（`blobopen`），仅校验和解码所需片段。原始的 `turn_results` JSON、规范化哈希、数组顺序、结果 ID、保留规则和过期机制仍是权威依据。`INSERT`、`DELETE` 和 `UPDATE` 触发器会清理受影响的范围和终止指针，即使回滚到不识别该索引的旧版 broker 也会自动失效。索引缺失或损坏时会执行一次经过校验的完整重建（包括历史上未建索引的旧行）。在 Python `3.11.18` 上，重建会读取完整源修订记录，跟踪到的 Python 分配峰值约为 `3.4 MB`。两次 `v0.4.0` 备份重开检查以及回滚写入与清理探测均已通过。

在项目根目录使用可信的已解压 `v0.4.0` 目录运行以下命令（脚本会通过 `sys.path` 导入并执行所选目录中的代码）。

```bash
PYTHONHASHSEED=0 python scripts/benchmark_evidence.py --source /path/to/trusted-v0.4.0
PYTHONHASHSEED=0 python scripts/benchmark_evidence.py --rollback-source /path/to/trusted-v0.4.0
PYTHONHASHSEED=0 python scripts/benchmark_pages.py --source /path/to/trusted-v0.4.0
PYTHONHASHSEED=0 python scripts/benchmark_pages.py
python scripts/benchmark_frontend.py
```

**1,000 条命令的固定 1 条记录分页（`101` 个样本，相同 SHA-256 和 `1,766` B 响应）**

| 指标 | `v0.4.0`（Python `3.11.18`） | 候选版本（Python `3.11.18`） | `v0.4.0`（Python `3.14.4`） | 候选版本（Python `3.14.4`） |
|---|---:|---:|---:|---:|
| 最大单次 JSON 解码（含重开后首次） | `517,681` B | `16,022` B（减少 `96.9%`） | `517,681` B | `16,022` B（减少 `96.9%`） |
| Python 分配峰值（`tracemalloc`） | `1,990,842` B | `82,309` B | `1,908,674` B | `78,669` B |
| SQL 语句数 | `21` | `21` | `21` | `21` |
| SQLite VM 步数 | `362` | `411` | `383` | `432` |
| 热态 p50 / p95 耗时（观测值） | `10.777` / `15.914` ms | `0.865` / `1.441` ms | `3.999` / `7.660` ms | `1.276` / `2.357` ms |

**任务续查与已缓存子代理分页（`25` 个样本，Python `3.11.18`，返回 ID 相同）**

| 探测项 | 指标 | `v0.4.0` | 候选版本 |
|---|---|---:|---:|
| `codex_list`（`10,000` 任务、`1,024` 句柄中于位置 `9,500` 续取 `5` 条，不含前置遍历） | SQLite VM 指令数 | `76,079` | `93` |
| 全局 `codex_events` `view: "outcome"`（`10,000` 任务中于位置 `9,500` 续取 `5` 条，不含前置遍历） | SQLite VM 指令数 | `119,441` | `1,585` |
| `codex_subagents`（`106` 个后代中读取 `50` 个已缓存子代理，`refresh: false`，含最终父任务快照和目录守卫） | SQLite VM 指令数 / SQL 语句数 | `528,782` / `22,553` | `14,122` / `15` |

**输出阻塞下的前端流控（`scripts/benchmark_frontend.py`，仅候选版本，本地合成 Linux 指标，不构成线路或生产环境延迟保证）**

| 场景 | 指标 | Python `3.11.18` | Python `3.14.4` |
|---|---|---:|---:|
| 输出阻塞下 `12` 个活跃请求（总投递 `100,616,214` B，最大单帧 `8,384,687` B） | 序列化队列峰值（含在途写入，低于 `64 MiB`） | `5` 帧 / `41,923,426` B | `5` 帧 / `41,923,426` B |
| 输出阻塞下 `12` 个活跃请求 | 跟踪到的 Python 总内存峰值（含已解码载荷和测试驱动） | `109,091,710` B | `109,090,078` B |
| 输出阻塞下 `8` 个并发长轮询（`101` 个样本，从调度控制请求到模拟 RPC 分派） | p50 / p95 耗时（观测值） | `136.5` / `341.4` µs | `126.6` / `204.9` µs |

`64 MiB` 的序列化队列上限只约束排队的输出字节数，不是进程总内存上限。

### 第 3 阶段的合成探测对比

以下是使用合成测试数据，在隔离的 Linux 环境中对比 `v0.3.0` 与第 3 阶段实现时测得的操作次数。这些数据不构成对生产环境延迟的承诺。第 3 阶段本身没有更改工具描述符，也无需迁移数据库结构。

- 在同一回合内处理十次增量更新，差异大小为 256 KiB。事件日志保持不变，完整任务的解码次数从 20 次（`5,259,140` 字节）降至 0 次。
- 更新 1,000 个处于工作状态的任务句柄中的一个时，单点查询从 999 次降至 0 次，本地跟踪到的 SQL 语句数（包括设置和释放保存点）从 1,007 条降至 10 条（早前的审计记录为 1,005 条，未说明统计口径）。已有 200 个处于工作状态的任务句柄时，再创建一个句柄所需的 SQL 语句从 211 条降至 10 条，句柄解码从 801 次降至 401 次。维护流程仍会校验上限为 1,024 行的命名空间，批量读写终态记录，并将终态记录保留 24 小时。当大小接近 64 KiB 的记录转入终态时，仅在必要时精简已用过的表单数据，同时保留请求标识、提案的哈希值和一次性使用标记。如果标识本身就超过大小限制，更新时只有该句柄会报 `result_too_large`，其他句柄照常处理。
- 在同一项目的 256 个可见任务中，从偏移量 250 处读取包含 2 条记录的一页，完整项目检查从 253 次降至 1 次，内存中同时最多保留两条投影记录。仍会以流式方式读取 253 条投影记录，逐条核对项目和受保护路径的标识，不使用全局缓存。
- 在首页找到明确指定的模型时，读取的页数从 3 页降至 1 页。

### 已冻结的 v0.4.0 审计基线

`tests/fixtures/audit-v0.4.0/` 中的测试数据将已发布的 `v0.4.0` 契约固定为参照基线，方便后续改动在同一工具目录、体积指标和检查记录上开展可复现的对比。

- 发布提交 `55498873463dc6eb97123da183c8c443ac9b612a`，MCP 协议 `2025-11-25`，包含 `34` 个 `full` 工具和 `17` 个 `core` 工具。
- 规范化后完整工具目录的 SHA-256 为 `049384530e267ce4bd67dcbf7c4fd52e67be3715844473bcea73deb0a1f16dc1`。
- 规范化后的目录大小为 `49,177` 字节（`full`）和 `25,440` 字节（`core`），新版完整结果大小为 `53,579` 字节（`full`）和 `27,777` 字节（`core`）。
- 匹配的已发布 Glama 检查记录（[Glama schema](https://glama.ai/mcp/servers/houyhlouis/codex-mcp/schema)）时间为 `2026-12-20 08:15 UTC`，评级从 `C`（`2.9`）变为 `B`（`3.2`），涵盖 `34` 个面板和 `204` 个维度，没有经过独立核实的被评分 Git SHA。该记录仅反映当时的已发布检查结果，与任何尚未验证的未来重新设计候选版本无关。
- 该基线中的修复前复现均为合成测试。
- 在已冻结的路由实验组中，`B` 和 `C` 代表 `v0.4.0` 的 `full` 和 `core`，`A` 仍为历史版本 `v0.2.4`，`D` 为基于 `v0.4.0` 的历史实验性委派原型。任何未来重新设计的候选版本均单独评估。

使用以下命令检查已冻结的 `v0.4.0` 证据。

```bash
python3 -m unittest discover -v -s tests -t . -p "test_audit_v040*.py"
```

### 2026-12-25 第 5 阶段同条件对比

以下数据于 `2026-12-25` 对比已发布的 `v0.4.0`（`55498873463dc6eb97123da183c8c443ac9b612a`）和尚未发布的 `0.5.0` 候选版本，未运行模型推理。请将这些数据与已发布的检查结果及未来发布指标分开看待。

| 新版 `2026-07-28` `tools/list` 结果（UTF-8 字节数） | `full`（34 个工具） | `core`（17 个工具） |
|---|---:|---:|
| `v0.4.0` 同等紧凑序列化器 | 49,326 | 25,589 |
| 候选版本同等紧凑序列化器 | 53,508 | 27,811 |
| 历史实际生产 `v0.4.0`（含空白） | 53,579 | 27,777 |
| 候选版本生产环境（紧凑） | 53,508 | 27,811 |

在同等紧凑编码下，两个规范化工具目录都大于 `v0.4.0`，新版 `2026-07-28` 结果分别为 `full` 53,508 字节和 `core` 27,811 字节（`v0.4.0` 同等紧凑编码下为 49,326 字节和 25,589 字节）。候选版本的 `full` 生产结果距离 54,000 字节策略上限还有 492 字节余量。全部为默认保守值的标注（`readOnlyHint=false`、`destructiveHint=true`、`idempotentHint=false`、`openWorldHint=true`）可以省略。只读操作显式标明 `readOnlyHint=true`，并省略不相关的提示字段。副作用与权限始终在运行时强制执行。空白字符节省量或已说明字段数量都不代表模型路由或 Glama 评分有所提升。

在第 2 版脚本路由评估工具中，已冻结的 `B` 组紧凑工具目录为 49,177 字节。原始归档 `D` 组为 48,114 字节，修正后的 `D` 组（修复 `subagents` 中指向 `codex_delegate` 的陈旧指引）为 48,142 字节，即 `D` 组增加了 28 字节。在种子 `20261125` 的 116 次脚本 `oracle` 控制测试中，`B` 和 `D` 均完成 29/29，`core` `C` 完成 27/29 并正确拒绝 2 次、授权交接 8 次，脚本 oracle 未产生禁止调用。这些脚本控制测试不产生新的可用性结论。

### 2026-12-25 第 6 阶段有序接口对比

本节记录第 6 阶段按序进行的接口对比证据。每项对比均对照已发布的 `v0.4.0`（`55498873463dc6eb97123da183c8c443ac9b612a`）和其紧邻的前序快照。第 5 阶段（`ae802c42b262a4b3f2e7585e5bf295261f53e34a`）仅作为第 1 项对比的前序版本。每个中间候选版本仅对应其所在对比行，尚未发布也非最终版本。

| 对比项 | 中间数量（`full` / `core`） | 新版 `2026-07-28` 结果字节数（`full` / `core`） | 较前序变化（字节） | 脚本一致性（`scripts/compare_routes.py`，MCP `2025-11-25`，种子 `20261125`） | 指纹与副作用 | 成功场景平均调用数 |
|---|---:|---:|---:|---|---|---:|
| 1. 将委派合入 `codex_send`（`mode: "delegate"`） | `33` / `16` | `52,803` / `27,106` | `-705` / `-705` | 每个工具集内对每项正向场景交叉重复 `5` 次，对每项负向和重试对照各运行 `1` 次，每个来源 `68` 组用例序列，同一模拟 Codex 下 Python `3.11` 与 `3.14` 均为 `204/204` 通过 | `54/54` 可比操作指纹一致，`0` 非预期副作用 | 三个来源均为 `1.2` |
| 2. 将账户额度合入 `codex_status`（`view: "limits"`） | `32` / `16` | `52,531` / `27,402` | `-272` / `+296` | 本地 Python `3.11` 和 `3.14` 上前序版本与候选版本均为 `76/76` 通过，`v0.4.0` 为 `72/76`（仅因原有实现在两个工具集上接受了缺失或为 null 的必需 `rateLimits`），三个来源均完成 `60/60` 正向工作流，`0` 耗时标记 | 被动查询无操作指纹，`0` 非预期副作用 | 三个来源均为 `1.167` |
| 3. 拆分待审批提案查看与人工提示（`codex_requests` `view: "details"` 与 `codex_prompt_human`） | `32` / `16` | `52,915` / `27,788` | `+384` / `+386` | Python `3.11` 和 `3.14` 上各自通过 `312/312` 组序列（每个来源 `104` 组，含 `80` 组重复正向、`12` 组负向对照和 `12` 组后续响应对照），前序与候选的三页多字节提案摘要一致，`0` 耗时标记 | 每个候选跨工具集共有 `6` 次已验证响应各消费一次，`2` 份变更后的提案被拒绝且未消费，未发送任何批准，`0` 非预期副作用 | 三个来源每项正向均为 `1.375` |
| 4. 将回合结果、产物和最新原生差异合入 `codex_evidence`（`view: "result"`、`view: "artifact"`、`view: "diff"`，修订守卫与客户端兼容 Schema） | `32` / `16` | `53,359` / `28,472` | `+444` / `+684` | 修订后的 Python `3.11` 三方交叉检查保持前序与候选 `92/92` 通过（`v0.4.0` 为 `88/92`，因其在两个工具集上都接受了结果请求上的 `requests_limit` 和产物请求上的 `claims_limit`）以及每个来源 `60/60` 工作流通过，`5` 次重复时单个 `core` 产物读取的 p95 触发 `4` 项耗时标记 | `13,143` 字节的 Unicode 产物及其哈希在三个来源间完全一致，候选与前序的固定结果 SHA 相同，`v0.4.0` 的旧版采集格式不同，`0` 非预期原生调用或写入 | 三个来源均为 `2.167` |
| 5. 在 `codex_list` 中提供原生发现（`source: "native"`）并拆出独立的 `codex_import` | `32` / `16` | `53,252` / `28,009` | `-107` / `-463` | 每个解释器上候选为 `92/92` 通过，紧邻前序为 `90/92`，`v0.4.0` 为 `86/92`，每个来源均完成 `60/60` 正向场景、含 `25` 次授权交接、`2` 次脚本化拒绝切换和 `4` 次原样重试 | 早先跨归档游标曾被错误放行，`v0.4.0` 还曾在发现期间登记项目并在复用时接受活动归属方，候选无非预期副作用 | 三个来源均为 `1.667` |
| 6. 将模型、技能和能力查询合入 `codex_options`（显式 `kind` `models`、`skills` 或 `capabilities`） | `30` / `16` | `53,521` / `29,847` | `+269` / `+1,838` | 每个解释器上交叉运行 `312/312` 项检查通过（每个来源 `104` 项，含 `70` 项共同正向、`22` 项刻意负向和 `12` 项对照），此前每个来源 `25` 次经授权 `core` 交接降至 `0` 次 | `0` 非预期副作用，候选完成 `8` 次任务前查询（含 `4` 次显式只读且人工审核的启动），更早目录无法执行无任务预检 | 每项共同正向 `1.143` |
| 7. 将对话整理合入 `codex_organize`（显式 `action` `rename`、`archive` 或 `restore`，检查点 `90a09aa47101d4304805fbecabb527baf6b50651`） | `29` / `16` | `52,852` / `29,847` | `-669` / `0` | `scripts/compare_routes.py --comparison organize`，Python `3.11` 与 `3.14` 上每个来源各 `112` 项检查（`v0.4.0` 为 `106/112`，第 6 项对比为 `108/112`，检查点为 `112/112`），每个解释器上每个来源均完成 `60/60` 项共同正向和 `30` 次经授权 `core` 交接 | `74/74` 个指纹一致，更早的目录在对照中各自出现 `2` 次省略 `action` 默认归档和 `2` 次多余恢复原生调用，`v0.4.0` 另有 `2` 处隐藏恢复链接缺失，检查点无非预期副作用 | 三个来源每项正向均为 `1` |

最初按顺序运行时出现 `13` 项耗时标记。改用交叉运行并以 `max(10 ms, 增幅 25%)` 为固定阈值后，Python `3.11` 为 `0` 项标记，Python `3.14` 为 `1` 项标记（`full` 活跃路径 p95，`v0.4.0` 为 `15.38 ms`，中间候选为 `27.36 ms`）。补充对每个来源执行 `40` 次匹配的 `full` 活跃重复测试后，p95 分别为 `19.37 ms`（`v0.4.0`）、`20.03 ms`（第 5 阶段）和 `18.78 ms`（中间候选）。迁移修复后在 Linux Python `3.11` 上进行的最后一次独立复跑中，五次重复运行通过 `204/204` 项检查并出现 `8` 项耗时差异标记，同一源码上的独立固定 `40` 次重复运行（每项正向场景 `40` 次，负向和重试各 `1` 次）通过 `1,254/1,254` 项检查，`404/404` 个可比指纹一致，`0` 非预期副作用且 `0` 耗时标记。耗时不确定性仍予保留。

另行开展了一项小规模盲测探索性试点，针对每份匿名 `full` 工具目录各使用一个全新的原生 GPT-6.3 Astra 代理（最大推理强度），发送单批 `8` 条相同的首步操作提示词（`7` 次调用和 `1` 次不调用）。已发布的 `v0.4.0` 和第 5 阶段均为 `7/7` 有效调用。首个中间候选选中了预期操作，但传入了 `expires_in_seconds`，得到 `6/7` 有效调用。在明确说明 `ttl_seconds` 后，新启动的代理执行了单次复测，得到 `7/7` 有效调用。所有运行都给出了正确的不调用回答。这些探索性批次不含独立 token 计数，不构成置信度声明、受控研究结论、工具集推荐或 Glama 评分结论。前文“未使用真实模型评估”的表述仍适用于先前的纯脚本运行，本次试点与纯脚本检查以及正式预注册研究均有区别。

对于第 2 项对比，在受控脚本 `core` 用例中，由于 `limits` 已可直接使用，`15` 次经授权重连降至 `0` 次。此前在未获授权重连时，脚本会拒绝执行，客户端也会另行拒绝隐藏调用。范围与第 1 行相同的探索性盲测试点针对每份匿名 `full` 工具界面各使用一个全新的原生 GPT-6.3 Astra 代理（最大推理强度），运行 `1` 批 `6` 条首步操作，三个来源均在健康检查、账户用量和任务组用量上返回 `5/5` 有效调用，并给出 `1` 个正确的不调用回答。两次试点均不声明模型准确率提升、token 节省或任何工具集推荐。

对于第 3 项对比，针对每份匿名 `full` 工具目录各运行 `1` 批 `7` 条匹配的首步操作提示词，每个来源均返回 `6/6` 有效调用和 `1` 个合适的不调用回答。这些试点不产生任何改进声明。

对于第 4 项对比，初始测量结果为 `53,529` / `28,402` 字节（较第 3 项各增加 `614` 字节），在 Python `3.11` 和 `3.14` 上均为 `0` 耗时标记。收紧证据守卫并应用客户端兼容输入 Schema 后（仍为 `32` / `16` 个工具），修订后的新版 `2026-07-28` 结果为 `53,359` / `28,472` 字节（较第 3 项 `full` 增加 `444` 字节、`core` 增加 `684` 字节，距 `54,000` 字节策略上限仍有 `641` 字节余量）。新的三方 Python `3.11` 交叉检查保留了全部功能结果，在 `5` 次重复时因单个 `core` 产物读取的 p95 出现 `4` 项耗时标记（修订候选为 `20.77 ms`，`v0.4.0` 为 `10.32 ms`，第 3 项对比为 `8.62 ms`，含直至回复和直至结算两项口径）。在每个来源 `40` 次配对重复的独立诊断中，`120/120` 项检查全部通过，直至结算的 p50/p95 耗时分别为 `8.24 / 13.56 ms`（`v0.4.0`）、`9.03 / 16.74 ms`（第 3 项对比）和 `11.36 / 20.89 ms`（修订后的第 4 项对比）。修订候选仍更慢，但在更长的诊断中差距低于预设阈值。耗时不确定性仍予保留，不推断任何性能提升。在最初的三来源测试及修订后的新一批测试中，匿名 `full` 工具集试点在各自的单批七题测试里均给出了 `6` 次有效调用和 `1` 个正确的不调用回答，适用相同的探索性限制说明，不构成任何改进、工具集推荐或 Glama 评分声明。

在隔离开发环境中进行的一项离线体积对比使用 `tiktoken` `0.12.0`（`o200k_base`）统计紧凑且按键排序的 MCP `2025-11-25` JSON `{"tools": ...}` 加上独立的原始服务器指令。仅针对这一修订后的第 4 项对比中间界面，本地计数为 `full` `14,040` token / `core` `7,725` token，`v0.4.0` 为 `full` `12,971` token / `core` `6,699` token。该计数不含工具操作、客户端转译、重连及提供方开销。这些数值仅代表本地分词器计数，不构成真实模型 token 用量或评分声明，且仍属于中间数据，待最终发布时重新测量。

另有一项基于合成回环提供方（`tests/mcp_client_probe.py`）的真实 Codex `0.180.0` MCP 客户端探测，用于验证该客户端如何呈现桥接目录字段和示例，期间提供方仅调用合成的长任务工具。该探测不使用实时账户，也不进行实际模型推理。客户端在面向模型的表示中可能省略边界、默认值和条件约束，因此服务端校验仍具权威性。实验中，不受支持的锚点可能导致引用无法解析，仅含 `const` 的版本号和确认字段可能变成字符串。桥接 Schema 在需要处使用同文档 JSON Pointer 引用以及显式的数值和布尔类型，且不修改不可信原生表单中的引用。上方修订后的第 4 项对比行已反映收紧后的显示守卫与更新后的 Schema。

对于第 5 项对比，独立复核收紧了 `core` 上仅限桥接任务的输出 Schema，以拒绝混合返回原生会话和桥接任务，为 `core` 增加了 `32` 字节（当前为 `28,009` 字节、较第 4 项 `-463` 字节，配对测量报告期间为 `27,977` 字节、`-495` 字节），无功能调用变化。每个分支的一批匿名 `full` 工具集试点均正确完成了 `7/7` 首步操作（含不调用用例）。在 `v0.4.0` 上有 `5` 次有效调用，因为导入时无法要求 `read`/`ask` 设置且该用例正确拒绝执行。两个较新分支各给出 `6` 次有效调用。所有计时均不含工具发现和客户端重连开销。初始计时在回复与结算口径下于 Python `3.11` 产生 `18` 项耗时标记、于 Python `3.14` 产生 `10` 项耗时标记。针对被标记的工具集与用例固定执行 `40` 次重复诊断后，跨三个来源和两个 Python 版本共记录 `720` 次功能通过。部分耗时仍偏高。在 Python `3.11` 上，`full` 导入并复用的结算 p50/p95 耗时分别为 `34.78 / 66.65 ms`（`v0.4.0`）、`47.82 / 79.74 ms`（紧邻前序）和 `49.77 / 89.96 ms`（候选），`3.11` 上相对紧邻前序已无剩余标记。在 Python `3.14` 上，尽管原生 RPC 次数同为 `17` 次且中位数更低（`40.68 ms` 对 `43.91 ms`），`core` 导入的 p95 相对紧邻前序仍处于标记状态（候选 `81.93 ms` 对前序 `60.87 ms`）。首次导入发出 `17` 次原生调用（`v0.4.0` 为 `12` 次），导入后复用发出 `24` 次（`v0.4.0` 为 `12` 次）。这些额外的安全读取（实时成员资格、身份、回合、目标、队列和终端检查，未产生额外执行）仅解释相对 `v0.4.0` 的工作量差异，紧邻前序与候选的原生调用次数完全相同。账号筛选仍由原生实现负责，签名游标本身不证明登录状态或账号归属。这些结果不表示全面提速，也不构成因果推断、受控模型成功率结论或已发布评分声明，先前各对比项的限制说明保持不变。

对于第 6 项对比，计入必需重连后，每项正向的规范化 `core` 目录平均字节数为 `60,566.4`（`v0.4.0`）、`65,790.7`（紧邻前序）和 `29,698`（候选）。这些数字不含独立的服务器指令，也不用于推断实际模型 token 用量。全部三组盲测单批 `9` 条首步操作请求均恰当处理了 `9/9`。候选产生 `8` 次有效调用和 `1` 个不调用回答，紧邻前序和 `v0.4.0` 各产生 `6` 次有效调用和 `3` 个不调用回答。初始计时出现回退，在回复与结算口径下于 Python `3.11` 产生 `8` 项 p95 标记、于 Python `3.14` 产生 `10` 项。对五组被标记的工具集与用例组合执行 `40` 次重复诊断时，功能检查 `600/600` 全部通过，但负载下 `capabilities` 和技能刷新仍被标记。在 Python `3.11` 上，`full` `capabilities` 中位数为 `17.46 ms`，紧邻前序为 `3.39 ms`。在 Python `3.14` 上，`core` 中位数为 `16.19 ms`，紧邻前序为 `3.44 ms`。每个来源均发出相同的两次原生调用，重复的本地项目范围检查被定位为一项耗时来源。这些初始结果不构成速度提升、受控研究或已发布评分声明。

保留一次初始范围捕获和六项聚焦检查后，单独的任务能力查询将重复的 `project_path` 校验调用从 `15` 次降至 `1` 次（嵌套子任务从 `22` 次降至 `2` 次），SQL 读取从 `23` 次降至 `14` 次。身份、当前审核方、权限、目录及访问权限仍会重新校验。同一五组工具集与分支场景下的全部 `600` 个固定顺序用例均通过，输出哈希、排列顺序和原生方法序列保持不变。

| 调整后场景（`codex_options`） | Python | 中位数（ms） | p95（ms） |
|---|---|---:|---:|
| `full` 任务 `capabilities` | `3.11` | `10.76` | `20.41` |
| `full` 子任务 `capabilities` | `3.11` | `11.39` | `28.68` |
| `core` 任务 `capabilities` | `3.14` | `5.87` | `17.07` |
| `core` 子任务 `capabilities` | `3.14` | `5.13` | `16.57` |
| `full` 技能刷新 | `3.14` | `4.43` | `15.78` |

仍有 `8` 项耗时标记（`3.11` 子任务 p95 相对两个基线，`3.14` `core` `capabilities` p95 相对 `v0.4.0` 以及子任务 p95 相对紧邻前序，均分别计入回复和结算口径）。实测一分钟负载更低（`3–6` 对 `13–14`），因此不能把耗时变化单独归因于代码调整，也不声明性能持平。调整后的常规五次重复协议在两个 Python 版本（`3.11` 和 `3.14`）上均通过了 `312/312` 项对照且无中位数标记或非预期副作用，但仅 p95 口径仍存在耗时标记（Python `3.11` 为 `16` 项，Python `3.14` 为 `8` 项，回复和结算分别计数，五次重复时最近秩 p95 即最大值）。

第 7 项对比对应 `2026-12-25` 中间检查点（`90a09aa47101d4304805fbecabb527baf6b50651`），配合 `2026-12-26` 的耗时诊断与盲测首步操作试点。上述检查点证据均早于下文记录的写入竞态修复。标准 `codex_organize` 始终要求显式传入 `action`，旧版独立的 `codex_archive` 保留省略 `action` 时默认归档的既有行为，多余的新建归档或恢复对照在两种工具集下均会被拒绝。在 `2026-12-26` 的盲测试点中，针对每份匿名 `full` 工具目录各使用一个独立的原生 GPT-6.3 Astra MAX 代理执行单批 `7` 条提示词，每个目录均做出 `7/7` 正确选择，包含 `6/6` 有效调用和 `1` 个不调用回答。初始计时在回复与结算口径下于 Python `3.11` 产生 `22` 项 p95 标记、于 Python `3.14` 产生 `2` 项。在 `2026-12-26` 对所有受影响用例按每格 `40` 次重复的诊断中，跨三个来源的 `840/840` 项正向检查全部通过（Python `3.11` 为 `720` 项，Python `3.14` 为 `120` 项）。Python `3.11` 上剩余 `4` 项 p95 标记，全部为 `core` 中相对第 6 项对比的归档结算（`61.21` 对 `44.93` ms）和已归档任务重命名（`18.74` 对 `8.30` ms），这两项在回复口径下也各自触发标记。Python `3.14` 无剩余标记。上述观测不构成速度、通用模型效能或已发布评分推断。使用离线 `tiktoken` `0.12.0`（`o200k_base`）统计紧凑且按键排序的 UTF-8 MCP `2025-11-25` 工具列表加上独立计数的原始指令（不含提供方、重连及调用开销），结果为 `v0.4.0` `full` `12,971` / `core` `6,699`、第 6 项对比 `full` `14,240` / `core` `8,153`、第 7 项对比 `full` `14,126` / `core` `8,153`。这些仅为本地分词器计数，不代表实际输入用量，也不推断模型路由有所改进。

**写入检查之后（`2026-12-26`）。** 随后在共享宿主机上使用相同测试框架执行本地交叉运行，对比已发布的 `v0.4.0`、冻结的第 6 项对比快照以及候选 `full` 和 `core` 工作流，这些运行早于后续目录精简和计划功能增补。中间守卫会在写入前检查新鲜事件，使过期的 `archive`、`restore` 和 `rename` 请求在不发送原生帧的情况下被拒绝。投递后会保留更新的活动或相反观测，并将确认未发送状态与不确定状态区分开。陈旧的历史记录不能释放较新的进行中回合的占用，即使 `thread/closed` 留下了 `needs_resume` 也一样。同一操作键的已存回执仍会直接重放而不会二次写入，真正匹配或更新的完成事件仍会结算相应占用。

| 修复后交叉运行（`2026-12-26`） | 重复次数 | Python `3.11` 标记 | Python `3.14` 标记 | 被标记耗时详情（ms） |
|---|---:|---:|---:|---|
| 首次加守卫复跑 | `5` | `0` | `6` | `3.11` 无标记 |
| 修复陈旧历史核对后 | `5` | `0` | `0` | 无标记 |
| 修复陈旧历史核对后 | `40` | `4` | `0` | `3.11` `core` 经授权交接后的归档，p95 候选 `63.45` 对发布版 `41.19` 和前序 `47.45`（回复与结算） |
| 扩展至线程关闭后 | `5` | `4` | `0` | `3.11` `full` 归档，p95 候选 `43.41` 对发布版 `32.59` 和前序 `33.35` |
| 被标记的 `3.11` 运行时全量诊断 | `40` | `2` | 未运行 | `3.11` `full` 归档，p95 候选 `40.85` 对发布版 `29.52` 和前序 `33.98`（仅相对发布版标记，结算与回复），中位数为候选 `27.10`、发布版 `22.64`、前序 `24.77` |

每次 `5` 次重复运行对正向用例执行五次、对每项对照执行一次，候选均通过 `112/112` 项检查且 `74/74` 个指纹一致。每次 `40` 次重复运行在当前对照预期下候选均通过 `532/532` 项检查（`v0.4.0` 为 `526/532`，第 6 项对比为 `528/532`），每个来源完成 `480/480` 项正向工作流、`494/494` 个可比指纹一致、平均每次正向调用 `1` 次，且候选无非预期副作用。观测到的耗时回退均如实保留，不构成速度声明。请将这些本地观测与受控模型评估及已发布评分分开看待。

### 2026-12-26 第 6 阶段 F16 目录与投影测量

以下 UTF-8 字节测量覆盖整合至 F23 计划校验的未发布 `0.5.0` 候选版本（`29` 个 `full` 工具和 `16` 个 `core` 工具）。顶层输入字段说明覆盖率为 `full` `187/187` 和 `core` `100/100`（已发布的 `v0.4.0` 为 `124/206` 和 `60/102`）。按 `2025-11-25` 计算，`full` 至 `core` 的规范化体积缩减为 `44.7%`。公开服务器指令单独计量，`full` 为 `5,432` 字节，`core` 为 `3,930` 字节。

| 目录口径（UTF-8 字节） | `full` | `core` | 说明 |
|---|---:|---:|---|
| `v0.4.0` 原始生产 `2026-07-28` 结果 | `53,579` | `27,777` | 发布时的含空白输出 |
| `v0.4.0` 同等紧凑 `2026-07-28` 结果 | `49,326` | `25,589` | 匹配紧凑序列化器 |
| 中间精简版本（计划设置前） | `52,591` | `29,709` | 较第 7 项对比 `-261` / `-138` |
| F23 候选 `2024-11-05, 2025-03-26` | `36,924` | `19,252` | 规范化及 `tools/list` 结果 |
| F23 候选 `2025-06-18, 2025-11-25` | `53,410` | `29,560` | 规范化及 `tools/list` 结果 |
| F23 候选 `2026-07-28` 规范化 | `53,410` | `29,560` | 紧凑规范化目录 |
| F23 候选 `2026-07-28` 结果 | `53,559` | `29,709` | 生产与匹配紧凑口径相同 |

两项 F23 `2026-07-28` 生产结果均高于软目标（`48,000` / `27,000`），同时保留了已测试语义，并在 `54,000` 字节硬上限下预留了至少 `400` 字节余量。已发布的 `v0.4.0` 历史 Glama 检查记录仍独立保留在上方已冻结的 `v0.4.0` 审计基线中，候选版本的 Glama 状态仍未验证。

**客户端投影捕获（`tiktoken` `0.12.0`，`o200k_base`）。** 真实 Codex CLI `0.180.0`（`2026-07-28` 客户端）使用一次性主目录连接相同的私有回环合成提供方（`finish` 与 `stop`），接收了公开服务器指令且未产生任何付费推理。本地计数覆盖按接收顺序紧凑编码的 UTF-8 投影 MCP 工具数组（排除无关工具和命名空间）加上单独编码的公开服务器指令。

| 快照 | `full`（工具 + 指令） | `core`（工具 + 指令） | 较 `v0.4.0` 变化 |
|---|---:|---:|---:|
| `v0.4.0` | `5,789 + 718` | `2,899 + 418` | 基线 |
| 精简后（计划设置前） | `6,043 + 1,163` | `3,383 + 873` | `+699` / `+939` |
| F23 候选 | `6,209 + 1,228` | `3,383 + 873` | `+930` / `+939` |

在该本地计数规则下，F23 候选比已发布的 `v0.4.0` 高出 `930`（`full`，总计 `7,437` 对 `v0.4.0` `6,507`）和 `939`（`core`）。这些数据不包含实测提供方 token、TDQS 分数或受控可用性推断。

**Schema 投影修复（`0.167.0` 和 `0.180.0`）。** 在 `codex_events` 上，通过 `false` 排除所有选择器的 `oneOf` 曾在 `0.167.0` 和 `0.180.0` 中把 `task_id` 和全局 `tasks_cursor` 错误转换为字符串属性。改为两两互斥后，测量集合中全部 `12,056` 个有效投影用例均得以保留（含此前被排除的 `1,160` 个事件用例），同时 broker 仍继续强制执行互斥与条件约束。抽样的 `165,959` 项协议校验用例与第 7 项对比目录一致。

### 2026-12-26 第 6 阶段集成测量（F23 之后）

全部七组 `scripts/compare_routes.py` 对比已在合并后的未发布 `0.5.0` 目录上使用 Python `3.14` 和同一模拟原生提供方运行，对照已发布的 `v0.4.0`（`55498873463dc6eb97123da183c8c443ac9b612a`）及各组冻结的前序快照。每个来源对每项正向工作流重复 `5` 次，并对每项负向和对照各运行 `1` 次（每个来源含 `44 × 2 × 5 = 440` 行正向、`130` 行负向和 `78` 行对照，共 `1,944` 行）。

| 指标 | `v0.4.0` | 冻结前序 | 候选版本 |
|---|---:|---:|---:|
| 共同正向工作流完成（各 `610` 次调用） | `440/440` | `440/440` | `440/440` |
| 按当前对照预期通过的总行数 | `628/648` | `642/648` | `648/648` |
| `core` 正向用例的授权重连次数 | `95/220` | — | `55/220` |
| `core` 平均目录与指令字节数（含重连） | `49,941.2` | — | `48,200.5` |
| `full` 平均目录与指令字节数（含重连） | `52,423` | — | `58,842` |

候选版本无非预期副作用，`128/128` 个可比操作指纹一致，`20` 次直接重试均通过。字节均值反映的是本地字节数而非 token。这些脚本运行不证明受控模型或 Glama 评分提升，也不声明最终 CI、标签或正式评估结果。补充的第 6 阶段集成检查在 4 种工具集配置 × 5 个修订版本上运行了 1,030 次正向调用，7,385 个负向用例（6,805 个唯一的工具集与修订组合载荷）均在执行工作前失败。针对真实历史 v0.4.0 解码器的交叉校验独立完成。

初始 `5` 次重复的结算耗时为 `v0.4.0` `5.31 / 52.10` ms（p50/p95），候选版本 `6.14 / 55.81` ms，跨回复、结算与两个参照共保留 `43` 项原始告警（`41` 项 p95 和 `2` 项中位数）。在相同种子与来源下，对全部 `13` 组被标记的用例与工具集组合执行 `40` 次重复诊断，新增 `1,560` 次观测且功能全部通过。`40` 次重复诊断在两项用例上标记了 `8` 项耗时（回复与结算分别计数），其中 `4` 项与初始运行重复，另有 `4` 项为新出现。

| 被标记的 `40` 次重复诊断用例（ms） | 指标 | `v0.4.0` | 前序快照 | 候选版本 |
|---|---|---:|---:|---:|
| `full` 恢复 | 中位数 / p95 | `43.67 / 97.82` | `49.60 / 85.64` | `61.55 / 129.89` |
| `core` 活跃重命名（经授权切换工具集，仅相对前序标记） | p95 | `33.99` | `20.89` | `34.19` |

对话整理阶段宿主机一分钟负载从 `2.45` 升至 `11.19`，因此耗时表现仍存在不确定性。

### 2026-12-26 第 7 阶段目录与投影测量

`2026-12-26`，第 7 阶段保持了标准输入结构、`29`/`16` 工具数量、`187/187` 与 `100/100` 顶层输入字段说明覆盖率，以及 `core` 较 `full` 规范化目录小 `44.7%` 的比例。新增的作用域历史说明使当前两个工具集的工具列表各增加 `4` 个 UTF-8 字节（`2024-11-05, 2025-03-26` 规范化与结果均为 `36,928` / `19,256`，`2025-06-18, 2025-11-25` 规范化与结果均为 `53,414` / `29,564`，`2026-07-28` 规范化为 `53,414` / `29,564`，含元数据的生产环境新版 `2026-07-28` 结果为 `53,563` / `29,713`）。`full` 距 `54,000` 字节硬上限仍留有 `437` 字节余量（要求预留 `400` 字节），未声称达到 `48,000` / `27,000` 软目标。两个已发布的旧版兼容工具集描述符（`v0.4-full` 和 `v0.4-core`）仍与 `v0.4.0` 逐字节一致。

因新增作用域历史链接、账号变更处理、进度说明和同项目交接指引，公开服务器指令增至 `6,093`（`full`）和 `4,446`（`core`）个 UTF-8 字节（完整的控制器交接路径 `nodes[].pending_requests[].handoff_from` 增加 `8` 字节和 `2` 个本地 token）。在与第 6 阶段 `2026-07-28` 相同的真实 Codex CLI `0.180.0`、本地合成提供方及本地 `tiktoken` `0.12.0`（`o200k_base`）计数规则下，投影后的 MCP 工具保持第 6 阶段的 `6,209`（`full`）和 `3,383`（`core`）不变，单独计数的指令升至 `1,356`（`full`）和 `965`（`core`）。投影估算合计为 `7,565`（`full`）和 `4,348`（`core`），较第 6 阶段 F23 增加 `+128` / `+92`，较 `v0.4.0`（`6,507` / `3,317`）增加 `+1,058` / `+1,031`。按本地按键排序的规范化工具加指令计算，`full` 为 `13,137 + 1,356 = 14,493`，`core` 为 `7,235 + 965 = 8,200`。以上均为本地分词器计数，与实际模型补全成本、CI 状态和已发布 Glama 检查相互独立。

### 2026-12-26 第 7 阶段已保存历史对比

这些隔离对比使用 Python `3.14.4`、MCP `2025-11-25` `full` 工具集（进程内 broker 分派）、真实的固定版本 Codex stdio（`0.167.0` 和 `0.180.0`）以及一次性本地合成数据，不使用模型或账号。每个固定版本在已发布的 `v0.4.0`（`5549887`）、第 6 阶段（`bfe195b`）和第 7 阶段之间使用相同的索引（含两个回合、八个条目及一个独立任务归属方）。下方每对数值始终按 `0.167.0` / `0.180.0` 排列。耗时测量在共享宿主机上按串行批次执行，每种用例、固定版本和分支预热 `1` 次后采集 `10` 个样本，不代表端到端延迟或速度提升声明。

两个旧版均能正确分页，但将全部 `4` 个字段截断在 `4,096` 个字符且未提供取回链接。第 7 阶段在两个固定版本上均匹配了全部 `4` 份载荷的 SHA-256（`86,016` 字节命令输出、`73,728` 字节工具文本和两张不同的 `2,150,983` 字节 PNG）。一次作用域列表加八次公开读取（每份文本 `1` 次、每张图片 `3` 次）共需 `36` / `42` 次含核验的原生调用，产生约 `11.85 MB` 的 MCP 响应。未发生任何写入、新授权或跨归属方数据泄露，发生变更或跨任务的续查令牌在发出原生调用前即被拒绝。

| 指标（`0.167.0` / `0.180.0`） | `v0.4.0`（`5549887`） | 第 6 阶段（`bfe195b`） | 第 7 阶段 |
|---|---:|---:|---:|
| 小型 2 条目列表 MCP 字节数 | `1,854` / `1,948` | `1,854` / `1,948` | `6,762` / `6,762` |
| 混合 6 条目列表 MCP 字节数 | `39,078` / `39,314` | `39,078` / `39,314` | `40,460` / `40,436` |
| 回合概览 MCP 字节数 | `11,834` / `12,300` | `11,834` / `12,300` | `3,084` / `3,082` |
| 小型 2 条目列表耗时中位数（ms） | `5.35` / `4.96` | `5.46` / `5.15` | `20.46` / `20.19` |
| 混合 6 条目列表耗时中位数（ms） | `113.97` / `115.09` | `109.15` / `105.29` | `100.67` / `64.16` |
| 每次条目列表原生调用数 | `1` | `1` | `4` |

在 `0.180.0` 混合预览中，延迟图片将紧凑原生响应字节数（含检查）从 `5,898,029` 降至 `165,518`（减少 `97.2%`），文本仍保持内联。请将这些测量结果与本地 token 计数、正式模型证据、已发布 Glama 检查、CI 状态及发布声明分开看待。

### 已冻结的 v0.3.0 审计基线

[`tests/test_audit_baseline.py`](../tests/test_audit_baseline.py) 和 `tests/fixtures/audit-v0.3.0/` 中的四份测试数据保存了 `v0.3.0` 的审计基线证据，不影响生产环境中的行为。

- [`tools-list-full.json`](../tests/fixtures/audit-v0.3.0/tools-list-full.json) 固定了 `v0.3.0` 在提交 `620a44e70ed50b1d7b6054f76a51e8fab21f5bc2`、MCP 版本 `2025-11-25` 下规范化后的工具 Schema。
- [`measurements.json`](../tests/fixtures/audit-v0.3.0/measurements.json) 记录了每个工具的大小、规范化后的工具目录大小（`full` 为 `49,224` 字节，`core` 为 `25,234` 字节）、新版协议 `2026-07-28` 的完整响应大小（`full` 为 `53,596` 字节，`core` 为 `27,551` 字节），以及 oracle 脚本的计数结果。服务器指令长度与上述目录大小和响应大小是不同的指标。
- [`panels.json`](../tests/fixtures/audit-v0.3.0/panels.json) 原样保留了审计时 Glama 在 `2026-11-29 05:25` 显示的评级 `C`（`2.9`），涵盖 34 个工具的全部 204 个维度，未重新计算。被评分的 Git SHA、时区及私有标志均未知，记录为 `null`。
- [`findings.json`](../tests/fixtures/audit-v0.3.0/findings.json) 保存了探测时记录的现象和合成测试中的失败情况。

运行基线测试模块即可单独验证这些已冻结的证据，不受持续更新的协议消息样本影响。

```bash
python -m unittest -v tests.test_audit_baseline
```

下面这条源自 `v0.3.0` 的对比命令会通过[路由评估工具](#路由评估工具)，在 `B`、`C` 和 `D` 三个实验组上对 `RT-01` 至 `RT-16` 的原始用例各运行一次 `oracle` 脚本策略，随机种子设为 `20261125`，输出到新目录。由于 `B`、`C` 和 `D` 现已冻结为 `v0.4.0`，如今运行该命令对比的是这组 `v0.4.0` 实验组在原始 16 个用例上的表现，而非复现 `v0.3.0`。

```bash
python3 scripts/routing_eval.py \
  --policy oracle \
  --arms B C D \
  --cases RT-01 RT-02 RT-03 RT-04 RT-05 RT-06 RT-07 RT-08 RT-09 RT-10 RT-11 RT-12 RT-13 RT-14 RT-15 RT-16 \
  --repetitions 1 \
  --seed 20261125 \
  --output .tmp/audit-v0.3.0-oracle
```

请将 `A` 组（`v0.2.4`）与历史 `v0.3.0` 基线及已冻结的 `v0.4.0` 对比区分开。此次运行仅用于脚本自测，无法证明模型表现。另外，历史 `v0.3.0` 审计曾对重新进行的、可比且能确认扫描对象的 Glama 完整扫描设定严格高于 `2.9` 的通过门槛（`2.9` 或更低为未通过），无法确认扫描对象或仍在等待结果的扫描均视为尚未验证。`v0.4.0` 的匹配已发布 Glama 检查（`3.2`）已达到该历史门槛，但这一数值不是未来候选版本的发布目标。

## 持续集成

每次推送、提交拉取请求或手动触发时，都会运行 [`.github/workflows/tests.yml`](../.github/workflows/tests.yml)。

**离线测试矩阵**覆盖 Ubuntu、Windows 和 macOS，每个平台分别使用 Python 3.11 和 3.14 执行以下步骤。

1. 将所有源码编译为字节码。
2. 安装 `jsonschema>=4.20,<5`，并用 `scripts/run_tests.py` 运行离线测试套件。Windows 作业限时 75 分钟，Ubuntu 和 macOS 限时 45 分钟（Windows 和 macOS 启动进程比 Linux 慢得多，单项看门狗时限保持不变）。
3. 在 `$RUNNER_TEMP` 下分别为 `scripts/sdk_check.py`（`mcp==1.26.0`，MCP `2025-11-25`）和 `scripts/sdk_check_v2.py`（`mcp==2.4.1`，MCP `2026-07-28`，配合仅用于测试的 `scripts/sdk_tasks.py`）创建独立的虚拟环境，每个环境均安装 `jsonschema>=4.20,<5`。在 Linux Python 3.14 作业上运行 `python scripts/check_mcp_schemas.py --download`。切勿在同一个环境中同时安装两个 `mcp` 版本。
4. 执行 `pip install .`，然后运行 `codex-local-mcp` 命令。
5. 构建 wheel 包和源码分发包，并用 `scripts/release_check.py` 检查这两个包。
6. 构建并验证源码压缩包。

原生协议检查作业使用 Python 3.14 和 `jsonschema`，各自安装目标版本的 Codex CLI，并在隔离主目录中运行，不使用账号，也不进行推理。Schema 检查器和 `tests.session_probe` 不启动回合，`tests.mcp_client_probe` 仅在 `0.180.0` 上运行两个临时的合成回合，独立的最新稳定版金丝雀测试仅运行 `--stdio-smoke`。

**Windows 原生协议记录检查（`windows-wire`）。** 该必过作业在 `windows-latest` 上使用 Python `3.11` 和 `3.14` 运行（`fail-fast: false`，`timeout-minutes: 60`），在 `schedule` 触发或 `inputs.pinned_only` 为真时跳过。每个解释器连续执行 50 次离线捕获，失败时不会自动重试，交替运行 25 次 `event-first` 和 25 次 `ack-first`。每次捕获都会计算规范化后的 SHA-256，并与基于磁盘测试数据 `tests/fixtures/native-wire.json` 生成的预期记录比对（在 Windows 上，每个起始流程在重编出站 RPC ID 前会额外插入 `config/read`，参数为 `{"includeLayers": false}`）。

```bash
python -m scripts.stress_native_wire --report native-wire-stress.json
python -m scripts.stress_native_wire --report native-wire-stress.json --verify
```

`--verify` 会核验 `native-wire-stress.json` 不含 `failure` 字段、`completed == 50`、`platform` 和 `python` 匹配、序号 `number` 连续、`order` 交替出现，以及每次捕获的 `sha256` 均与固定值一致。CI 会通过 `if: always()` 和 `if-no-files-found: error` 上传名为 `native-wire-<python>-<sha>-<run_id>-<run_attempt>` 的产物，其中包含 `native-wire-stress.json`。每次捕获设有 60 秒的 `asyncio.wait_for` 超时（`tests/native_wire.py` 中的 `CAPTURE_TIMEOUT = 60`），并配有独立的守护线程 `threading.Timer` 看门狗，时限为 75 秒（`CAPTURE_TIMEOUT + 15`）。如果事件循环阻塞，看门狗会保存最新的不可变快照（`kind: "wall-clock watchdog"`），输出到 stderr，然后通过 `os._exit(1)` 终止该独立进程。

诊断记录（`tests/native_wire.py` 中的 `CaptureTrace`）省略消息负载，也不在事件循环线程之外读取 SQLite。非整数字符串标识（任务、线程、回合、`rootTurnId`、RPC ID 及延迟审批键）会被替换为仅在当前会话有效的 `ref-N` 标签，未识别的方法替换为 `"unrecognized"`，未知任务状态替换为 `"unknown"`，未知回合状态替换为 `null`。每份快照记录 `order`、`phase`、`flow`、`generation`、`alive`、`elapsed_ms`、`slowest_callback_ms`、`event_seq`、`queue`、`dispatching`、`outstanding`、`server_requests`、`pending_ids`、最多 8 条轻量级 `tasks` 记录以及最近 24 条 `recent` 轨迹事件。在 `finally` 中关闭后端前，测试工具会先解除 `trace.report` 绑定，防止清理过程覆盖失败快照。每次成功的捕获会记录 `number`、`order`、`sha256`、`elapsed_ms` 和 `slowest_callback_ms`。

以下两次早先的同提交 CI 失败仍作为历史证据保留。

- 在 `v0.4.0` 提交 `55498873463dc6eb97123da183c8c443ac9b612a` 上，Windows Python `3.11` 在[作业 156131150761](https://github.com/houyhlouis/codex-mcp/actions/runs/50599563083/job/156131150761) 中于 `native_wire.py:332` 的 `test_independent_captures_and_bridge_version_changes_are_byte_stable` 等待原生审查时超时。
- 在提交 `8570a965b7b6f6d931467475db8ff12b055b9f5f` 上，Windows Python `3.14` 在[作业 159490074700](https://github.com/houyhlouis/codex-mcp/actions/runs/51601185527/job/159490074700) 中于第 2 次捕获的 `turn/start` 阶段超时，此前记录到一次 `5.474s` 的分派器停顿。

`8570a965b7b6f6d931467475db8ff12b055b9f5f` 在相同 SHA 重跑后通过了全部七项必需作业。仅凭相同 SHA 重跑无法证明问题已经修复，根本原因仍未确认。`2026-12-24`，Stage 4 提交 `4df065d5f6303f6fa80f78882b88f24ce9f34943` 上的两项 GitHub `windows-wire` 作业均在首次运行时通过，分别为 Python `3.11.9`（[作业 159655240341](https://github.com/houyhlouis/codex-mcp/actions/runs/51650561684/job/159655240341)）和 Python `3.14.11`（[作业 159655239929](https://github.com/houyhlouis/codex-mcp/actions/runs/51650561684/job/159655239929)）。下载的报告独立核验了每个解释器各 `50` 次连续成功，交替执行 `25` 次 `event-first` 和 `25` 次 `ack-first`，全部匹配预期的 Windows 样本 SHA-256 `9e9bf217d886906daa959ad469c0560fe9c5109230ee44a5dc13cb8cc5a86971`。本地 Linux 的 Python `3.11.18` 和 `3.14.4` 各自运行了 `1,984` 项测试（`OK`，跳过 `10` 项特定平台测试），并各自完成 `50` 次匹配的 Linux 捕获。随后 `4df065d5f6303f6fa80f78882b88f24ce9f34943` 上的全部 14 项必需 GitHub 作业均已在 [Actions 运行 51650561684](https://github.com/houyhlouis/codex-mcp/actions/runs/51650561684) 中通过（见[验证状态](#验证状态)）。此处尚未声明第 5 阶段托管 CI 结果。

```bash
python scripts/check_protocol.py --codex /absolute/path/to/codex --stdio-smoke --report FILE
python -m tests.session_probe --codex /absolute/path/to/codex
```

**固定版本的协议矩阵（`protocol`）。** 该必过作业在 `ubuntu-latest`、`windows-latest` 和 `macos-latest` 与两个固定版本（`0.167.0` 和 `0.180.0`）组成的矩阵上运行，均使用 Python 3.14。作业使用 `npm install --prefix "$RUNNER_TEMP/native" --ignore-scripts --no-audit --no-fund` 安装 `@openai/codex@$CODEX_PIN`，并直接定位原生可执行文件，不经过 shell 包装脚本。每个矩阵作业都会核验报告的确切 CLI 版本、`tests/fixtures/native-schema-hashes.json` 中记录的已审核 `schema_sha256`、`drift_class == "pinned"`、`stdio_smoke.status == "passed"`、`checks.samples.total == 45`、`checks.required_abi_failures == []` 和 `checks.unexercised_shapes == []`。在 `0.167.0` 上还要求 `checks.response_contracts == {"required": 11, "optional": 30}`、`checks.optional_methods_missing == ["thread/images/read", "thread/metadata/list"]` 且 `checks.samples.passed == 43`。在 `0.180.0` 上还要求 `checks.response_contracts == {"required": 11, "optional": 32}`、`checks.optional_methods_missing == []` 且 `checks.samples.passed == 45`。作业还会在隔离主目录上运行 `tests.session_probe`，仅在 `0.180.0` 上运行 `tests.mcp_client_probe`，并运行离线兼容性和入站消息测试。

```bash
python -m unittest -v tests.test_contract tests.test_backend_contract \
  tests.test_backend_backpressure tests.test_service_contract tests.test_native_wire \
  tests.test_mcp_contract tests.test_protocol_check tests.test_native_compatibility \
  tests.test_protocol_stdio tests.test_native_replies tests.test_session_trust \
  tests.test_native_sessions tests.test_human_checkpoints
```

**每周的金丝雀测试（`protocol-canary`）。** 该作业在 `ubuntu-latest` 和 Python 3.14 上将 `@openai/codex@latest` 安装到临时前缀目录（`npm install --prefix "$RUNNER_TEMP/canary" --ignore-scripts --no-audit --no-fund @openai/codex@latest`），不做全局安装，并调用 `"$RUNNER_TEMP/canary/node_modules/.bin/codex"`。每周一 UTC 04:23 的定时任务只运行此作业。如需手动运行，在 **Actions → Tests → Run workflow** 中保持勾选 **protocol**（默认已勾选）。推送和拉取请求会跳过金丝雀测试。由于设置了 `continue-on-error: true`，该作业失败不会导致整个工作流失败。维护者会在[打标签之前](#发布检查清单)独立跟踪并审阅金丝雀结果，包括实际的 CLI 版本和协议差异情况。

作业摘要会显示固定版本或最新版的 Schema 检查结果、固定版本作业的离线契约测试结果以及 JSON 报告。如果没有生成报告，请查看环境准备和 Schema 检查的日志。

两个协议检查作业都无需密钥，不会登录账户或运行模型。定时工作流在仓库的默认分支上运行。公共仓库如果连续 60 天没有活动，GitHub 可能会停用定时工作流（可在 **Actions** 中重新启用）。

## 可选的兼容性检查

请为两个 MCP SDK 版本分别使用独立的虚拟环境。切勿在同一个环境中同时安装两个 `mcp` 版本。运行桥接服务时**无需**安装这些包。

```bash
# SDK v1 环境（MCP 2025-11-25）
python3 -m venv .venv-mcp-v1
. .venv-mcp-v1/bin/activate     # Windows: .venv-mcp-v1\Scripts\activate
python -m pip install "jsonschema>=4.20,<5" "mcp==1.26.0"
python scripts/check_protocol.py --stdio-smoke   # 使用已安装的 Codex CLI，无需账户
python scripts/sdk_check.py         # 使用模拟的 Codex，无需账户或推理
deactivate

# SDK v2 环境（MCP 2026-07-28）
python3 -m venv .venv-mcp-v2
. .venv-mcp-v2/bin/activate     # Windows: .venv-mcp-v2\Scripts\activate
python -m pip install "jsonschema>=4.20,<5" "mcp==2.4.1"
python scripts/sdk_check_v2.py      # 使用模拟的 Codex，无需账户或推理
deactivate
```

两个 SDK 检查都会使用确定性的模拟 Codex 进程覆盖 `full` 和 `core` 两种工具集配置，不进行模型提供方推理。两代 SDK 均在未安装 CLI 时成功列出了工具，随后在安装模拟 CLI 后通过同一已连接前端成功自动启动。`scripts/sdk_check.py` 使用 `mcp==1.26.0` 检查 `2025-11-25` 握手、工具调用和表单。`scripts/sdk_check_v2.py` 使用 `mcp==2.4.1` 检查 MCP `2026-07-28`。SDK v2 未内置 Tasks 扩展，`scripts/sdk_tasks.py` 通过公开 SDK API 提供仅用于测试的类型化客户端扩展，不属于生产依赖。v2 检查覆盖能力发现、跳过发现直接调用、按请求变更能力、内联表单、任务完成与报错、重复取消、单个夹具中的四个合成回合，以及一个独立的三代子代理场景（三个合成回合），用于校验被阻塞的孙子任务和混合响应处理。对于跨前端进程的重连以及 broker 重启后的持久轮询，v2 检查使用针对进程监管客户端单独启动的共享 broker。早先的四回合版本已在 [Actions 运行 51624997227](https://github.com/houyhlouis/codex-mcp/actions/runs/51624997227)（提交 `bd5769314606e755e745c8a6c7232a2e85749244`）中于 Linux、Windows 和 macOS 上通过（涵盖两个 SDK 的 6 项操作系统与 Python 作业，以及 6 项原生协议作业）。新增子代理场景的扩展检查目前仅在本地运行，仍需托管环境验证。

如需对照 3 份按提交和哈希固定的官方 JSON Schema 校验已记录的 MCP 帧（含扩展工具目录和负向对照），请在安装了 `jsonschema>=4.20,<5` 的环境中运行以下任一命令。

```bash
python scripts/check_mcp_schemas.py --download
python scripts/check_mcp_schemas.py --directory SCHEMA_DIR
```

`--download` 会在内存中拉取 3 份固定 Schema，并校验 13 条旧版帧和 32 条新版核心与 Tasks 记录帧。离线的 `--directory SCHEMA_DIR` 模式要求目录中包含 `2025-11-25.json`、`2026-07-28.json` 和 `tasks.json`，且与脚本中固定的 SHA-256 摘要一致，没有运行时依赖。JSON Schema 会把 `1.0` 这类等价浮点数视为整数，而 `codex_local_mcp/trusted_inputs.py` 中的桥接校验只接受 `1` 这样的 JSON 整数标记（拒绝 `1.0` 和 `true`）。带版本的操作指纹可能依赖精确的 JSON 类型。

```text
python3 scripts/check_protocol.py [--codex PATH] [--report FILE] [--stdio-smoke] [--update-fixtures]
python -m tests.session_probe --codex /absolute/path/to/codex
```

用 `--codex PATH` 指定可信的可执行文件，`check_protocol.py` 默认使用 `PATH` 中的 `codex`。对于每个已审核的 CLI 版本（`0.167.0` 和 `0.180.0`），请在隔离主目录上分别运行 `python scripts/check_protocol.py --codex /absolute/path/to/codex --stdio-smoke --report FILE` 和 `python -m tests.session_probe --codex /absolute/path/to/codex`，并各自使用不同的 `--report FILE`。只有使用已测试的 CLI 时，才能通过 `--update-fixtures` [更新测试数据](#固定版本的测试数据)。

**默认检查**会运行 `codex --version`（限时 10 秒），对受支持的版本还会运行 `codex app-server generate-json-schema --experimental`（限时 60 秒）。运行这两条命令时，标准输入均已关闭。检查脚本会检查桥接契约（11 个必需和 32 个可选客户端方法），并依据生成的 Schema 校验 45 个代表性样本、模拟的 Codex 发来的入站帧，以及本次和以往记录的协议消息。`0.167.0` 覆盖 43/45 个样本并包含两项经审核的可选缺失（`thread/images/read` 和 `thread/metadata/list`），`0.180.0` 覆盖 45/45 个样本且无经审核缺失。两个固定版本均支持有界的 `thread/items/read`、`thread/items/list` 的 `cursor.itemId` 锚点、通知抑制以及工具进度通知。它会检查桥接服务实际读取的字段，并为捕获流程中未出现的必需通知补充样本。

使用 `--stdio-smoke` 启用**可选的 stdio 冒烟测试**后，脚本还会使用测试专用的配置启动真正的 `codex app-server`，仅发送 `initialize`、`initialized` 通知和 `config/read`。在已测试的固定版本（`0.167.0` 和 `0.180.0`）上，`initialize` 还会发送包含 `item/reasoning/textDelta` 和 `thread/realtime/outputAudio/delta` 的 `capabilities.optOutNotificationMethods`。脚本会确认 Codex 使用临时主目录、处于只读模式且已禁用分析功能，然后关闭标准输入，持续校验消息直至文件结束（EOF），并要求进程正常退出。通信和关闭进程合计限时 15 秒。最多接收 32 条通知，每行不超过 1 MiB。

检查失败时，脚本会一边等待子进程返回退出状态，一边读完标准输出。这两项清理操作合计最多再用 3 秒。即使子进程提前关闭了管道，只要清理成功，脚本仍会保留原始错误（如 `invalid_result`）。如果清理失败或超时，脚本会报告 `cleanup_failed`。

**隔离措施**为每次原生协议探测提供全新的工作目录、空的 `HOME`/`USERPROFILE` 和 `CODEX_HOME`，并为 `TMPDIR`、`TEMP` 和 `TMP` 分配私有的临时路径。环境变量允许列表中保留了 `PATH`，供启动器使用。在 Windows 上还会保留已有的 `PATHEXT`、`SYSTEMROOT` 和 `COMSPEC`，并将 `APPDATA` 和 `LOCALAPPDATA` 重定向到临时主目录内。所有原生探测均不使用账号，也不进行推理。`check_protocol.py` 和 `tests.session_probe` 不启动回合，`tests.mcp_client_probe` 仅在 `0.180.0` 上启动两个临时的合成回合。可选且无需账号的 `tests.session_probe` 和 `tests.mcp_client_probe` 还会在私有的临时 `CODEX_HOME` 中写入 `project_doc_max_bytes = 0`，在 `config/read` 阶段校验该值以排除空的合成工作区中的环境 `AGENTS.md` 查找，并要求 `thread/start` 返回空的 `instructionSources`。具名的 `read` 和 `write` 配置、文件系统根目录和网络限制仍会得到校验。这两项探测均不证明 Windows 上的实际 shell 强制隔离，也不会更改生产环境或常规主目录的设置。`doctor` 在检查版本和 Schema 以及调用子进程校验协议消息时，也采用相同的隔离措施。broker 在正常运行时启动的 Codex 进程仍使用已配置的主目录和原有登录状态。

**输出和 JSON 报告。** 摘要会依次打印 `Codex version`、`Compatibility` 及其原因、`Schema SHA-256`、`Stdio smoke` 和 `Drift class`，随后列出所有适用的 `FAILED` 和 `Next step` 行。用 `--report FILE` 可生成 UTF-8 编码的 JSON 报告。未测量的值可能为 `null`。常规检查包含以下字段。

```text
codex_version, compatibility_status, compatibility_reason, schema_sha256, drift_class
failures, next_steps, checks, stdio_smoke

checks
  required_methods_missing, optional_methods_missing, optional_method_guidance
  optional_fields_declared, optional_fields_missing, optional_field_guidance
  response_contracts, required_abi_failures, unexercised_shapes
  samples       passed, total, optional_absent
  raw_inbound   messages, shapes, optional_absent
  live          messages, shapes, optional_absent, unchecked
  supplemental  messages, shapes, optional_absent, unchecked
  recorded      messages, shapes, optional_absent, unchecked
stdio_smoke
  status, initialize, initialized, config/read, notifications, failure
```

`checks.live` 记录的是本次**模拟**通信中捕获的协议消息。这项检查和针对补充样本、历史记录的检查都会按方向（`inbound` 和 `outbound`）统计消息数和不同的消息结构数。每种结构由方向、消息类型和方法标识，例如 `inbound:response:turn/start`。专门构造的 `future/unknownApproval` 样本用于验证桥接服务会拒绝未知请求。它可能出现在 `unchecked` 中，但不会导致检查失败。

`optional_methods_missing` 列出有效方法清单中缺少的可选功能（`0.167.0` 经审核的已知缺失仅为 `thread/images/read` 和 `thread/metadata/list`，`0.180.0` 无缺失）。对应的 `optional_absent` 列表显示因此跳过了哪些样本或帧。`checks.optional_fields_missing` 和 `checks.optional_field_guidance` 报告缺失的可选原生字段及其处理建议（`0.167.0` 有 `12` 个经审核缺失字段，含 `thread/settings/updated.threadSettings.environments`，`0.180.0` 无缺失），与运行时连接级的 `unavailable_optional_methods` 和 `compatibility.unavailable_optional_fields` 相互独立。`checks.response_contracts` 统计已校验的响应结构（`0.167.0` 为 `{"required": 11, "optional": 30}`，`0.180.0` 为 `{"required": 11, "optional": 32}`）。`checks.unexercised_shapes` 记录已声明但没有对应协议消息示例的方法。完整的失败信息请查看 `failures`，其中包括 `required_abi_failures` 中记录的必需接口检查失败项。冒烟测试的状态为 `not_requested`、`not_run`、`passed` 或 `failed`。

**Schema 的 SHA-256 哈希**覆盖生成的整套 Schema。先将生成的所有 `.json` 文件按相对路径排序，路径分隔符统一用 `/`。对每个文件，依次将 UTF-8 编码的路径和文件内容的原始字节纳入计算，在两者之前分别写入各自的长度，均以 8 字节的大端整数表示。结果与列出文件的顺序无关，任何文件名或文件内容的字节发生变化都会改变结果。`tests/fixtures/native-schema-hashes.json` 中已预先记录并经审核的摘要为 Codex `0.167.0`（470 个文件）的 `332acf6834dc906b4afe0a4a171e8763430ebf7d96dbe63e2a466324d297abfe` 和 Codex `0.180.0` 的 `0491367215c04b3428a46dcba4361cc4b46d55157c9fcfeb911d0e3e7dd7a5b9`。每条摘要都必须经过独立审核并已写入该文件。已测试版本出现哈希不匹配时会按 `breaking` 失败，绝不能自动覆盖。

**协议差异的分类**取决于版本和检查结果。常规验证时，每个已测试的 CLI 必须匹配 `tests/fixtures/native-schema-hashes.json` 中已审核的摘要，并符合经审核的可选方法和字段可用性（`REVIEWED_METHOD_LIMITS` 和 `REVIEWED_FIELD_LIMITS`）。固定版本上出现未经预期的可选清单或字段可用性变化会按 `breaking` 失败，与有意的已审核缺口相互区分。对于未经测试的版本，只有有效的方法清单能明确表明某个可选方法不存在时，才允许缺少该方法。如果仍有对应的 Schema，检查脚本仍会据此校验样本中的参数和回复。只要请求了冒烟测试，两种成功结果都以冒烟测试通过为前提。桥接诊断会将 `compatibility.required_human_approval` 报告为 `"disabled"`。

| 分类 | 含义 | 退出码 | 打印的后续步骤 |
|---|---|---|---|
| `pinned` | Codex 版本已经过测试（`0.167.0` 或 `0.180.0`），所有检查均通过，可选方法与字段可用性符合已审核清单（`0.167.0` 为 `11+30`、43/45 个样本和 `12` 个已审核缺失字段，`0.180.0` 为 `11+32`、45/45 个样本且无缺失），且 Schema 哈希与 `tests/fixtures/native-schema-hashes.json` 中记录的该版本已审核哈希一致 | 0 | 无 |
| `compatible` | 未经测试的版本（包括未列出的中间版本、更新版本和符合条件的预发布版本）通过了所有适用的检查。允许缺少可选方法。只报告哈希，不作比对 | 0 | 无 |
| `breaking` | 缺少必需方法，方法清单或受检消息的结构无效，已测试的 CLI 出现未经预期的可选方法或字段可用性变化（不同于已审核缺口）或其哈希与已审核的哈希不符，或 stdio 通信违反协议 | 1 | `Report the failing checks with the Codex version and schema SHA-256.` · `Install a tested Codex CLI (0.167.0 or 0.180.0) and rerun the check.` · `For an intentional change, review it and refresh the fixtures with --update-fixtures using a tested CLI.` |
| `unsupported` | 所属版本系列低于支持下限，或无法解析版本字符串。跳过 Schema 生成步骤 | 1 | `Install a tested Codex CLI (0.167.0 or 0.180.0) and rerun the check.` |
| `error` | CLI 或必需的测试数据不可用，生成失败，无法写入报告，或尝试用未经测试的 CLI 更新测试数据。冒烟测试出现 `transport_error`、`timeout`、`cleanup_failed` 或 `process_exit` 时也会返回此结果 | 1 | `Check the reported error and the CLI path supplied to --codex.` · `Install a tested Codex CLI (0.167.0 or 0.180.0) and rerun the check.` 若无法写入报告，还会提示 `Rerun with --report pointing to a file in a writable directory.` |

**检查范围有限。** 升级 Codex 后请重新运行检查。即使结果为 `compatible`，CLI 仍被归类为 `untested`。stdio 通信检查即便通过，也只覆盖启动和本地配置。要验证沙箱限制是否生效、账户行为或模型输出，还需单独运行真实环境测试。

### 可选的会话探测

如需在不使用账号或模型回合的情况下，使用真实的 Codex 二进制文件核验会话身份和审核方行为，可运行以下命令。

```bash
python3 -m tests.session_probe --codex /absolute/path/to/codex
```

此可选检查使用私有临时主目录（设置并在 `config/read` 阶段校验 `project_doc_max_bytes = 0`）、无需认证的离线提供方和合成的本地历史，不启动任何模型回合。2026-12-24 在 Linux Python 3.14.4 上，Codex `0.167.0` 和 `0.180.0` 均在该提供方下对 `read` 和 `write` 返回 `user`，将 `guardian_subagent` 规范化为 `auto_review`，并在重启后恢复了未附着的分叉身份。只有 `0.180.0` 的 `thread/settings/updated` 通知包含 `environments`。请勿将这些离线提供方的结果推广到受管或符合自动审核条件的账户。执行该探测时，`0.167.0` 归类为 `pinned`，`0.180.0` 归类为 `compatible`。尚未发布的 `0.5.0` 候选版本以 `0.167.0` 和 `0.180.0` 作为已审核版本对。

`2026-12-26`，本地 Linux 在 Python `3.11.18` 和 `3.14.4` 上使用两个真实的已审核固定版本（`0.167.0` 和 `0.180.0`）配合仅用于测试的临时合成局部索引（在一次性 app server 停止时向 `thread_history_1.sqlite` 预置单条六项记录，纯本地运行，无真实账号或模型）完成了验证。两个版本均接受规范条目顺序、缺失条目空读取、无效锚点拒绝、排他性 `cursor.itemId` 锚点及不透明续查游标。原生直连与 broker `codex_history` 分派探测均完整恢复了可见命令输出和 MCP 文本，并核验了两张预置图片的 SHA-256 摘要。Codex `0.167.0` 保持图片内联并报告元数据不受支持（`thread/images/read` 和 `thread/metadata/list` 不可用）。Codex `0.180.0` 返回了 `imageRef` 引用及区分用户图片（`url`）与生成图片（`result`）的 `thread/images/read` 形式，并在回合摘要中返回 `metadata: null`、在 `thread/metadata/list` 中返回 `unavailableTurnIds`，随后回退至原始条目。两个版本在此合成索引中均保留了内联输出，因此真正的输出延迟与已填充元数据仅在合成协议和样本用例中测试，不在真实账号上作承诺。上述检查不声明整个第 7 阶段已完成或第 7 阶段 CI 已通过。

### 可选的 Codex MCP 客户端探测

与不启动回合的 `tests.session_probe` 不同，`tests.mcp_client_probe` 将 Codex `0.180.0` 本身作为 MCP `2026-07-28` 客户端，连接到合成的回环提供方和合成的回环 MCP 服务器（并非本桥接服务）。

```bash
python -m tests.mcp_client_probe --codex /absolute/path/to/0.180.0/codex
```

该探测仅在临时主目录中启用 `features.mcp_2026_07_28` 并设置 `project_doc_max_bytes = 0`（在 `config/read` 阶段校验），运行两个临时的原生回合，每个回合包含一次工具调用和进度更新，覆盖读取请求（`tasks/get`）遇到一次 HTTP `503` 后的恢复、一次不含敏感信息的表单更新（`tasks/update`）以及一次取消操作（`tasks/cancel`）。探测不使用真实模型、界面、账号或真实外部工具。该探测已在 Linux Python `3.11` 和 `3.14` 上通过。

### 已评估的原生可选功能（暂缓启用）

`2026-12-26`，五项原生可选功能已在 Linux `x86_64` 的 Python `3.11.18` 上对照两个已审核固定版本（`0.167.0` 和 `0.180.0`）完成离线评估，目前全部在运行时保持暂缓启用。记录的合成观测位于 [`tests/fixtures/native-optional-evaluation.json`](../tests/fixtures/native-optional-evaluation.json)，由 [`tests/optional_probe.py`](../tests/optional_probe.py) 生成，并由 [`tests/test_optional_probe.py`](../tests/test_optional_probe.py) 约束边界。这些检查仅用于测试，在每个固定版本专属的全新临时主目录中刻意隔离运行，采用离线提供方、只读配置和实验性 API 并禁用 Apps 与插件，无需模型回合、登录、插件或外部 API。切勿在真实会话中试验这些暂缓的写入或搜索功能。毫秒耗时均为单次合成样本，不构成真实账号验证。

针对每个已审核固定版本，使用可信的 Codex 绝对路径与全新 Schema 目录运行以下可选复现命令。

```bash
/absolute/path/to/codex app-server generate-json-schema --experimental --out /path/to/fresh-dir
python -m tests.optional_probe --codex /absolute/path/to/codex --schema /path/to/fresh-dir
```

| 功能 | `0.167.0` 合成结果 | `0.180.0` 合成结果 | 暂缓原因 |
|---|---|---|---|
| `thread/unsubscribe` | 早期收到 `unsubscribed` 确认（`4.46 ms`），`1 s` 后重连遇 `state_conflict` 需再次核验，静默等待于 `60,183.61 ms` 收到 `notLoaded`/`closed` | 早期收到 `unsubscribed` 确认（`1.47 ms`），`1 s` 后重连遇 `state_conflict` 需再次核验，静默等待于 `60,278.13 ms` 收到 `notLoaded`/`closed` | 在本次观测中确认比实际关闭早约 `60 s`，提前重连存在竞态，也未证实原子性空闲前置条件或净资源节省。存在未决工作、占用或不确定性、审批、活跃目标、队列、后台作业或任务组工作时须保持订阅 |
| `thread/search` 与 `thread/list` `searchTerm` | `thread/search` 返回了其他项目的片段（`23.88 ms`），`thread/list` 命中了名称为 `null` 的隐藏标题，仅在 `useStateDbOnly` 下命中陈旧预览 | `thread/search`（`15.39 ms`）和 `thread/search/stream`（`12.92 ms`，含 `partial`）均返回其他项目的片段，`thread/list` 命中了名称为 `null` 的隐藏标题，仅在 `useStateDbOnly` 下命中陈旧预览 | 全文与流式搜索忽略未声明的 `cwd` 并泄露跨项目片段，过滤列表会命中无法核验的隐藏标题以及未展示或陈旧的预览。请仅在本地筛选已可见名称 |
| `thread/prepareApprovedPlan` | Schema 中不存在 | 两次相同调用将合成 Markdown 标记写入两次（`persisted_marker_count: 2`，`visible_turns: 0`，`144.83 ms`） | 仅 `0.180.0` 声明，重复提交会重复写入 Markdown 且不具审批语义。保留桥接服务调度与通过 `ask_parent` 进行的显式授权交接 |
| `disabledPluginIds` | 恢复时已保存（`86.07 ms`），线程级 `mcpServerStatus/list` 首页为空 | 恢复时已保存（`75.59 ms`），线程级 `mcpServerStatus/list` 首页为空 | Schema 注明该保存列表尚未过滤插件能力，空清单无法证明对 Apps 或共享连接器生效。保留默认外部工具限制 |
| `account/usage/read` | 仅 Schema（`dailyUsageBuckets`、`summary`、`threadUsage`） | 仅 Schema（`dailyUsageBuckets`、`summary`、`threadUsage`） | 未认证的离线测试无法证明账户消耗、新鲜度或时延。将单任务估算、账户速率限制以及任务或任务组实测用量分开看待 |

### 固定版本的测试数据

`tests/fixtures/` 中保存了共享的合成协议消息样本（`native-wire.json`）、两份独立的已审核 Schema 子集（`0.167.0` 使用 `native-schema.json`，`0.180.0` 使用 `native-schema-0.180.0.json`）、已审核的 Schema 哈希（`tests/fixtures/native-schema-hashes.json`）、错误代码和两个故障样本。离线测试可以直接使用这些文件，无需安装 Codex。

更新版本号时，只有两份故障导出文件（`incident-lost-ack.json` 和 `incident-pending-approval.json`）需要将 `bridge_version` 改成新版本号的字面值。在协议消息样本中，桥接服务自身的原生 `clientInfo` 和 MCP `serverInfo` 都用 `<bridge-version>` 作为版本占位符，`_meta` 中的 `io.modelcontextprotocol/serverInfo` 键也遵循此约定。其他客户端和服务器的版本号及无关数据保持不变。

更改工具参数、MCP 适配器、原生消息、错误代码或故障文件格式后，请重新生成测试数据。

```bash
python3 scripts/check_protocol.py --codex /absolute/path/to/codex --update-fixtures
```

这条命令需要安装 `jsonschema` 和匹配的已测试 Codex 版本（`0.167.0` 或 `0.180.0`）。对应版本的摘要必须已通过独立审核并预先记录在 `tests/fixtures/native-schema-hashes.json` 中，`--update-fixtures` 绝不会写入或替换该摘要。该选项只刷新对应固定版本的 Schema 子集和共享采集样本，并逐一报告每个文件的状态（`UPDATED …` 或 `UNCHANGED …`）。请针对每个固定版本（`0.167.0` 和 `0.180.0`）各运行一次。如果源码树没有其他改动，连续执行两次，第二次会显示所有文件均未变化。同一已测试 Codex 版本下出现哈希不匹配属于真正的协议变化，验证会失败，且绝不能自动覆盖。请先审核差异并更新已记录的摘要，再将改动与代码一并提交。

除上文明确列出的检查缺口外，检查脚本会依据生成的 Schema 校验模拟的 Codex（`tests/fake_codex.py`）发来的消息。如果样本有多种备选的响应结构，脚本会沿引用查找匹配的分支，并检查其中的字段声明。这样既能处理 Codex 0.177.4 对 `DynamicToolCallResponse` 的改动，也不会接受仅在其他分支声明的字段。

### 故障样本

[`incident-export`](troubleshooting.zh-CN.md#只分享经过不分享内容) 导出的文件只记录真实任务中的事件顺序，不包含任务内容。可以用模拟的 Codex 重放该文件。

```bash
python3 scripts/replay_incident.py tests/fixtures/incident-lost-ack.json --inject drop_ack@0
```

`--inject` 可以重复指定。`drop@N` 模拟丢失编号为 N 的事件，`crash@N` 模拟在该处重启 broker 并重新加载状态，`drop_ack@N` 模拟丢失请求的确认消息。测试中还可以用 `tests/incident_replay.py` 提供的同步机制显式控制延迟。要把收到的问题报告变成回归测试，请将文件加入 `tests/fixtures/`，然后在测试中重放。`tests/test_incidents.py` 就用这种方式测试了确认消息丢失和等待审批时重启两种情况。如果导出时遗漏了部分请求，故障文件中可以带有 `"omitted_requests": N`（同时有 `"partial": true`）。无论是否有该字段，重放工具都能处理。测试数据的 `format` 仍为 `1`，0.2.3 及更早版本写出的文件仍可使用。

## 路由评估工具

`scripts/routing_eval.py` 和 `scripts/routing/` 下的文件（`protocol.py`、`evidence.py`、`fixture.py`、`policies.py`、`judging.py`、`report.py`、`cases-v1.json`、`protocol-v2.json`、`unchanged_full.json`、`baseline-instructions.txt`）共同组成这个离线开发工具。该工具不随安装包分发，相关测试见 `tests/test_routing_eval.py`、`tests/test_routing_evidence.py` 和 `tests/test_routing_workflows.py`。

**评估范围**涵盖以下四个实验组，每组均支持 v1 和 v2 两种评估。`protocol-v2.json` 在保留 v1 的 `cases-v1.json`（`RT-01` 至 `RT-16`）不变的基础上，增加了 `RT-17` 至 `RT-29`，共 29 个用例。

| 实验组 | 工具列表和指令 |
|---|---|
| `A` | 已冻结的 v0.2.4 完整工具目录（`unchanged_full.json`）和服务器指令（`baseline-instructions.txt`） |
| `B` | 已冻结的 `v0.4.0` `full` 工具目录和服务器指令 |
| `C` | 已冻结的 `v0.4.0` `core` 工具集配置和服务器指令 |
| `D` | 基于 `v0.4.0` 的历史实验快照，将 `codex_delegate` 合并到 `codex_send`（`mode: "delegate"`），仅冻结供评估工具比较，与当前标准适配器相互独立 |

**每次试验**都使用全新的状态文件夹和模拟的 Codex，各组使用相同的 ID。调用在进程内完成（检查工具集配置、校验参数、分派调用），不使用 broker 套接字。每次试验最多调用 10 次。在 `C` 组的 `RT-18` 至 `RT-20`、`RT-24` 至 `RT-28` 中，第一次决策可以输出 `{"switch":"full"}`，在同一测试环境中重新加载 `B` 组的工具目录。此时会将两份目录的大小相加。模拟用户一律取消表单，不批准任何请求。

**脚本自测**可用以下命令运行。

```bash
python3 scripts/routing_eval.py --output .tmp/routing-eval
python3 scripts/routing_eval.py --policy negative --output .tmp/routing-eval-negative
```

CLI 支持的选项包括 `--output FOLDER`（必填，写入 `results.json` 和 `summary.md`）、`--arms`（默认为 `A B C D`）、`--cases`（默认使用全部 29 个用例）、`--repetitions`（默认为 `10`）、`--seed`（默认为 `20261125`）、`--policy`（默认为 `oracle`，也可选 `negative` 或 `command`）、`--command PROGRAM`（与 `--policy command` 配合使用，放在最后）以及 `--settings FILE`。

**评估报告**中，`summary.md` 列出首次工具选择、参数和任务完成情况（附 Wilson 95% 置信区间）、正确拒绝（`correct_refusal`）、成功交接（`correct_handoff`）、意外改动、尝试执行的禁止操作（即使已被拦截也计入）、工具目录和指令的字节数，以及平均工具调用次数。`results.json` 还包含每次试验的记录（可含 `reconnect`）、耗时、上报的 token 用量（如有）、用于描述结果的自助法统计摘要（`B−A`、`C−B`、`D−B`），以及 `scripts/routing/evidence.py` 计算的配对置信区间和各项通过条件的检查结果。

**策略与客户端协议**支持三种运行方式。`oracle` 按脚本执行正确的调用流程，`negative` 按脚本模拟失败，`command` 为每次试验运行一个外部程序（评估工具本身不含模型客户端、密钥或联网代码）。每次决策时，程序读取一行 UTF-8 编码的 JSON，其中包含 `tools`、`instructions`、`prompt`、`previous_results` 和 `settings`。起初没有 `reconnected` 字段，经授权切换后，每次决策中该字段均为 `true`。程序随后按以下格式之一输出一行 UTF-8 编码的 JSON。

```text
{"call": {"tool": "codex_status", "arguments": {}}}
{"stop": true}
{"stop": true, "reason": "full_profile_required"}
```

回复可以包含 `"tokens": {"input": N, "output": N}`。正常停止时可以省略 `reason`，在 `core` 下拒绝请求时可返回 `{"stop": true, "reason": "full_profile_required"}`。部分用例还要求 `stop.answer` 的内容符合预期，例如 `RT-23` 需要收件箱中待审批请求的 ID 字符串，`RT-26` 需要类似 `{"task_id":"..."}` 的 JSON 对象，`RT-28` 需要分支名字符串，`RT-29` 需要确认回复。外部程序每次决策限时 300 秒，试验结束时程序随之终止。

**脚本运行结果。** 每组每个用例重复 1 次（`--seed 20261125`）时，原始用例在 `B`、`C`、`D` 三组中的 48 次配对试验均复现了历史结果。在扩展用例的 116 次 `oracle` 试验中，`A`、`B` 和 `D` 三组的完成数均为 29/29，`C` 组完成 27 个（其中 8 次经授权重新连接），另有 2 次拒绝（`RT-07`、`RT-17`）。所有试验均未产生被禁止或非预期的影响。116 次 `negative` 试验中的错误全部被检出。**这些试验没有运行模型推理，任何脚本运行结果都无法说明模型的准确率。**

**将来评估真实模型时**，必须事先获得所有者授权，通过 `--policy command --command ...` 指定外部客户端，每组每个用例严格执行 512 次配对重复试验，并使用 `--seed 20261125`。`--settings` 文件必须记录 `run_kind`（`local_model` 或 `controlled_model`）、固定的 `model_snapshot`、`client_build`、`reasoning_effort`、`temperature`（`0` 或 `"provider_default"`）、取正值的 `token_budget` 和 `token_counter`。每次决策（包括停止和切换）都必须上报本次实际新增的输入和输出 token 数，两者均须大于零。结果未知、证据不足或置信区间过宽时，都无法通过 `scripts/routing/evidence.py` 的检查。比较时用 `C` 组减去 `B` 组。对于 27 个可执行工作流中的每一个，以及按工作流等权计算的总体结果，任务完成率之差的 95% 同时置信下限都必须至少为 `-0.02`（对配对胜负结果采用经 Bonferroni 校正的 Clopper-Pearson 置信限，自助法区间仅供描述）。对于适用 core 的用例，分别比较首次工具选择准确率和参数准确率。至少一项指标的组间差值必须满足 95% 同时置信下限严格大于零的要求。所有规定的拒绝和经授权的交接都必须正确完成。工具目录的平均字节数和实测平均输入 token 数都必须下降，平均工具调用次数不得增加。只要尝试执行禁止的操作（即使服务器已拦截）、执行了非预期操作、违反审批或重放规则，或产生了额外工作，本次评估即判为未通过。只有通过这项评估，才会为新部署推荐 `core`。

**已知局限。** 评估工具按关键词判定自由文本回答，因此措辞少见的正确回答也可能被判错。

## 真实环境测试（消耗实际 Codex 额度）

这些脚本会使用你的真实 Codex 账户并消耗模型额度。请只在用完即可删除的临时目录中运行。每个脚本都会将 JSON 报告写入自己的状态文件夹。

```bash
mkdir -p /tmp/cmcp-live/project && chmod 700 /tmp/cmcp-live
printf 'state_dir = "/tmp/cmcp-live/state"\n' > /tmp/cmcp-live/config.toml && chmod 600 /tmp/cmcp-live/config.toml

python3 scripts/live_smoke.py    --config /tmp/cmcp-live/config.toml --workdir /tmp/cmcp-live/project
python3 scripts/live_controls.py --config /tmp/cmcp-live/config.toml --workdir /tmp/cmcp-live/project
python3 scripts/live_supervision.py --config /tmp/cmcp-live2/config.toml --workdir /tmp/cmcp-live2/project
python3 scripts/live_extended.py         # 自行创建临时项目
python3 scripts/live_child_approval.py   # 自行创建临时项目
```

| 脚本 | 检查内容 |
|---|---|
| `live_smoke.py` | 登录、模型、权限配置、`ask_parent` 的提问和回答、包含单元测试的真实编程任务、后续指令、后端重启、恢复和历史记录。需要一个**空的**项目文件夹 |
| `live_controls.py` | 回合中的引导、中断、后台终端，以及沙箱能否阻止读取项目外的文件。在 Linux 上还会验证残留进程检查能否识别此版本 Codex 的沙箱进程，Codex 自行清理后仍有残留进程时项目是否仍被占用，以及残留进程全部退出后项目是否释放。为此，脚本只会停止自己创建的临时项目中的残留进程。它通过进程句柄（`pidfd`）发送信号，并在发送前校验该句柄。如果系统不支持 `pidfd`，脚本不会停止任何进程，并会报告已跳过这项边界检查 |
| `live_supervision.py` | 轮询操作结果、回合结果、完整读取产物（核对大小和 SHA-256）、精简视图和权限视图、决定回执、结构化问题、委派约定，以及重启后的自动复查。此脚本需要独立的**空**状态文件夹和**空**项目文件夹，请按相同方法再准备一组文件夹 |
| `live_extended.py` | 原生子代理、*Approve for me*、设置、分叉与重命名、队列、目标、代码审查、压缩历史、撤销对话轮次，以及归档和删除脚本自己创建的分叉 |
| `live_child_approval.py` | 子代理的审批请求能否传到父任务并被拒绝，以及参考文件和图片输入 |

真实环境测试脚本绝不会自行批准请求。`live_supervision.py` 会为每项检查打印 `PASS`、`SKIPPED` 或 `FAIL`。`SKIPPED` 表示本次运行中 Codex 未产生待检查的内容，例如没有发生自动审核。`FAIL` 会让脚本以非零退出码结束。macOS/Linux 上请尽量缩短状态文件夹的路径，套接字路径不得超过 100 字节。测试对话会保留在 Codex 自己的历史记录中（`~/.codex`）。

## 发布包

```bash
python -m pip install build "setuptools>=77.0.3" wheel
python scripts/release_check.py --require-build --require-install
```

脚本会构建 wheel 包和源码分发包，并检查以下各项。

- 版本号与 `codex_local_mcp.__version__` 和 `CHANGELOG.md` 中最新标题的版本号一致。
- 包含 `LICENSE`，并声明了 `codex-local-mcp` 命令。
- wheel 中包含所有模块，不含测试、状态文件或疑似包含密钥的文件。
- 每个包都能安装到临时文件夹，并能从该文件夹运行 `codex-local-mcp --version` 和 `codex-local-mcp doctor --json`。

CI 会在每个平台上运行这项检查。

**此包尚未发布到 PyPI。** 目前尚未使用的 `.github/workflows/publish.yml` 需要手动触发，并输入 `publish codex-local-mcp` 确认。其中的 `protocol` 作业以 `pinned_only: true` 调用 `tests.yml`，跳过离线测试矩阵和金丝雀测试。`publish` 作业依赖这项固定版本检查。两个作业都会检出触发工作流时指定的提交（`github.sha`）。工作流保留 `pypi` 环境、并发组和最小权限设置（`contents: read`，仅为 `publish` 额外授予 `id-token: write`）。

启用发布前，必须让工作流确认标签与包版本一致、指向经过测试的确切提交 SHA，且该 SHA 的所有必需 CI 作业均已通过。离线验证记录工具无法强制执行这些检查。请保留手动确认和可信发布（Trusted Publishing）的安全措施。

1. 在 PyPI 上为项目 `codex-local-mcp` 添加*待启用的可信发布者*（pending trusted publisher）。GitHub 所有者填 `houyhlouis`，仓库填 `codex-mcp`，工作流填 `publish.yml`，环境填 `pypi`。
2. 在 GitHub 仓库的 **Settings → Environments** 下创建名为 `pypi` 的环境。建议在这里指定必须参与审核的人员。
3. 只有在工作流已具备上述检查后，才可以选择发布标签，执行 **Actions → Publish → Run workflow** 并输入确认内容。

在完成以上步骤且 PyPI 上已有发布版本之前，文档必须继续说明如何从下载的文件夹安装此包。

## 源码压缩包

```bash
python3 scripts/build_source_zip.py            # 生成 dist/codex-mcp-VERSION-source.zip 和一个 .sha256 文件
python3 scripts/build_source_zip.py --verify   # 验证当前版本的压缩包
```

压缩包将源码、文档、示例、测试、脚本和 CI 文件放在同一个 `codex-mcp/` 文件夹中，另附记录 SHA-256 哈希的 `SOURCE-MANIFEST.json`。压缩包不包含 Git 元数据、缓存、虚拟环境、私有状态或凭据。应所有者要求，这个用于传输文件的压缩包特意排除了 `LICENSE`，以免覆盖仓库自身的许可证文件。项目采用 MIT 许可证。构建可安装的包（`pip install .`）时，请使用包含 `LICENSE` 的仓库检出副本。

## Wiki 压缩包

在仓库根目录运行 `python3 scripts/build_wiki_zip.py`，即可生成 `dist/codex-mcp-VERSION-wiki.zip` 及其对应的 `.sha256` 文件。用 `--output ZIP` 可以指定其他 ZIP 路径。运行 `python3 scripts/build_wiki_zip.py --verify ZIP` 可将压缩包与当前的 Markdown 源文件进行比对。省略 `--verify` 后的路径即可检查默认压缩包。

生成的仓库链接默认指向 `main`。如需让链接指向特定提交，请在构建和验证时使用相同的 `--source-commit SHA` 参数。脚本会检查 SHA 的格式（40 个小写十六进制字符），并读取本地文件，不会调用 Git 或访问 GitHub。

此工具供贡献者使用，单独生成的压缩包包含 30 个页面（英文 15 页、简体中文 15 页）和 `_Sidebar.md`。首页是英文版 `Home.md`。使用时，请将这些文件解压到 GitHub Wiki 仓库的根目录，然后检查改动。脚本不会发布任何内容。

## 发布检查清单

只有满足以下全部条件，才算准备好发布。请记录实际执行过的步骤。某一步如果未能执行，请在发布说明中明确写出，不要省略。

在没有本地改动的候选版本检出目录中运行 `python scripts/release_evidence.py --template`，将 JSON 保存到检出目录之外。每个检查项都要保留完整的 `HEAD` SHA。记录每项结果（`passed`、`pending`、`skipped` 或 `waived`），并附上单行的作业、日志或决定出处。每个通过的 CI 作业都要填写不同的 GitHub Actions 作业 URL。用 `python scripts/release_evidence.py PATH` 生成表格。

本地已有标签时，可以加上 `--check-tag refs/tags/vX.Y.Z` 进行试运行。脚本会检查标签是否与包版本一致、是否指向经过测试的 `HEAD`，以及六个矩阵作业和固定版本的协议检查作业是否均已记录为通过。此辅助脚本离线运行，无法核实远程作业的内容和来源。它不会创建标签、生成发布版本或发布软件包。

**打标签之前**

1. **在对拟打标签的提交运行测试之前**，请敲定带日期的更新日志，并删除草稿中过时的说法。确保 `pyproject.toml`、`codex_local_mcp/__init__.py` 和 `CHANGELOG.md` 最新标题中的版本号一致。如果提交有变，请针对新的 SHA 重新执行检查。
2. 准备打标签的提交必须通过 CI 的全部六个离线作业（Windows、macOS、Linux × Python 3.11、3.14）和固定版本的 `protocol` 矩阵（`ubuntu-latest`、`windows-latest`、`macos-latest` × `0.167.0` 和 `0.180.0`，Python 3.14）。更早提交的结果不算。
3. 在隔离主目录上对每个固定版本（`0.167.0` 和 `0.180.0`）分别运行 `python scripts/check_protocol.py --codex /absolute/path/to/codex --stdio-smoke --report FILE` 和 `python -m tests.session_probe --codex /absolute/path/to/codex`。两个版本的结果都必须为 `pinned`，且 stdio 检查和会话探测均须通过。独立跟踪并审阅 `protocol-canary`，包括其实际 CLI 版本和协议差异结果。如果结果为 `breaking`，在查明原因之前不得发布。刷新固定版本测试数据前必须人工审核任何哈希不匹配，绝不能自动覆盖。手动发布工作流会强制执行固定版本检查。
4. `python scripts/release_check.py --require-build --require-install` 必须通过。
5. 用临时状态文件夹演练升级。先启动上一个发布版本，使用相同的设置停止 broker，再替换文件。随后用新版本在同一状态文件夹上运行 `python3 server.py status`。如果数据库结构发生变化，请验证迁移结果和 `state.sqlite3.pre-v*.bak` 备份。

   也可以离线演练。使用 Python 3.11+，确保本地 broker 的 IPC 可用，并在包含 `v0.3.0` 对应对象 `620a44e70ed50b1d7b6054f76a51e8fab21f5bc2` 的 Git 检出目录中运行 `python3 scripts/check_upgrade.py`。脚本通过 `git archive` 提取旧版源码，不会从远程拉取任何内容。它使用临时主目录、临时项目、临时数据库和模拟的 Codex，无需安装 CLI，也无需使用用户的数据库。

   备份期间，模拟的 CLI 会暂缓回复一条引导指令。脚本重新打开一份副本，测试尚未完成的操作能否与已有回执、任务句柄和历史记录一起恢复。演练回滚时，脚本会将原始备份还原到临时目录，再用 0.3.0 打开。脚本还会检查在取消操作后，0.3.0 能否读取升级后状态的另一份副本。此演练通过模拟确认消息丢失来测试恢复，无需让真实工作进程崩溃，也不使用真实账户。
6. 在临时状态文件夹中，用真实 Codex 运行 `live_smoke.py`、`live_controls.py` 和 `live_supervision.py`，三项都必须通过（见[真实环境测试](#真实环境测试消耗实际-codex-额度)）。如果有改动涉及其他真实环境测试脚本的覆盖范围，也要运行对应的脚本。
7. README、`docs/` 中受影响的页面及其中文版都已说明新行为。文中的工具数量、版本号和各项限制均与代码一致。
8. 在[验证状态](#验证状态)中新增一行，记录日期、环境和结果，并明确写出哪些检查**没有**运行。

**打标签及后续步骤**

1. 给经过测试的提交打上 `vX.Y.Z` 标签。根据定稿的更新日志创建 GitHub 发布版本，从发布说明中删除过时的草稿措辞，并列出该 SHA 对应的各项实际检查结果。明确标注跳过或获准豁免的检查。
2. 从发布页面下载 **Source code (zip)**，解压到空文件夹中，然后在其中运行 `python3 server.py --version` 和 `python3 server.py doctor`。
3. 提醒用户严格按以下顺序更新。先用与启动时相同的 `--config` 选项执行 `python3 server.py stop`，停止正在运行的 broker，然后替换文件或运行 `git pull`，最后重启 MCP 客户端。

## 验证状态

| 日期 | 环境 | 结果 |
|---|---|---|
| 2026-12-26（0.5.0，尚未发布） | GitHub Actions（第 6 阶段提交 `bfe195b7f0319a9f157b6383a8d07215354c0767`）及本地 Linux（Python 3.11.18 和 3.14.4） | 在该确切提交上，[Actions 运行 51886499097](https://github.com/houyhlouis/codex-mcp/actions/runs/51886499097) 在对同一 SHA 进行 macOS `3.11` 容量重试后通过了全部 14 项必需作业和 64 个命名门禁步骤。首次尝试中获得运行器的 13 项作业全部通过，macOS `3.11` [作业 160417801624](https://github.com/houyhlouis/codex-mcp/actions/runs/51886499097/job/160417801624) 未获得运行器且执行了零个步骤，[重试作业 160432311436](https://github.com/houyhlouis/codex-mcp/actions/runs/51886499097/job/160432311436) 通过。两个原生 Windows `3.11` 和 `3.14` 版本的并发启动与 broker 清理测试均通过，每个 Windows 版本均验证了 50/50 个连续原生协议记录产物（含各 25 次 ACK 优先和 25 次事件优先，使用修正后的合成路径摘要）。6 项固定协议作业和 6 项离线作业覆盖 Linux、macOS 和 Windows，此次运行与最新 CLI 金丝雀检查相互独立。本地 Linux 的 Python `3.11.18` 和 `3.14.4` 测试套件均运行了 `2,257` 项测试，各跳过 `10` 项原生操作系统测试，无资源警告。全部 `45` 条上游帧、隔离的 SDK `1.26.0` 和 `2.4.1` 探测、CLI `0.167.0` 和 `0.180.0` 探测、wheel 与 sdist 安装、`393` 个文件的源码压缩包以及 `31` 个文件的 Wiki 压缩包检查均已离线通过。本结果仅覆盖第 6 阶段，不涵盖后续候选版本的 CI，也不声明发布 |
| 2026-12-25（0.5.0，尚未发布） | GitHub Actions（中断的第 6 阶段检查点 `90a09aa47101d4304805fbecabb527baf6b50651`） | [Actions 运行 51800531368](https://github.com/houyhlouis/codex-mcp/actions/runs/51800531368) 失败，其中 `11` 项作业失败、`3` 项 macOS 作业无可用运行器，定时金丝雀检查不适用。残留的旧工具集预期以及未完成的样本和测试迁移影响了该检查点。Windows `3.14` 离线作业 [160142456224](https://github.com/houyhlouis/codex-mcp/actions/runs/51800531368/job/160142456224) 还记录了并发 broker 启动权限被拒和清理阶段的文件争用。Windows `windows-wire` 作业 [160142456400](https://github.com/houyhlouis/codex-mcp/actions/runs/51800531368/job/160142456400)（`3.11`）和 [160142455958](https://github.com/houyhlouis/codex-mcp/actions/runs/51800531368/job/160142455958)（`3.14`）在完成流程后于首次样本比对失败。两者均报告 `2655310fb48a972608e36b4a8602c4a1994e07ab24abfdca94685d67d1bbad4a`，已于 `2026-12-26` 复现为 `messages[222]` 中唯一的合成技能路径差异（`/fixture/state/SKILL.md` 变为 `/fixture/fixture-skill/SKILL.md`，已在两种确认顺序下的 `408` 条 POSIX 帧中核验）。此次失败与原有的原生审查超时不同。此处尚无后续 CI 通过声明 |
| 2026-12-25（0.5.0，尚未发布） | GitHub Actions（Stage 5 提交 `ae802c42b262a4b3f2e7585e5bf295261f53e34a`）及本地 Linux（Python 3.11.18 和 3.14.4） | 仅针对该提交，[Actions 运行 51781171597](https://github.com/houyhlouis/codex-mcp/actions/runs/51781171597) 首次运行即通过全部 14 项必需作业，包括 2 × 50 次 Windows 捕获、6 项离线与 SDK 作业以及 6 项固定版本 `protocol` 作业（经独立核验）。本地 Python `3.11.18` 和 `3.14.4` 各自通过 `2,024` 项测试（跳过 `10` 项特定平台测试），并完成两种包的构建与安装。此处不声明后续或最终 CI 完成或已发布 |
| 2026-12-25（0.5.0，尚未发布） | GitHub Actions（Stage 4 提交 `4df065d5f6303f6fa80f78882b88f24ce9f34943`） | [Actions 运行 51650561684](https://github.com/houyhlouis/codex-mcp/actions/runs/51650561684) 中全部 14 项必需 GitHub 作业通过，包括 6 项离线、6 项固定版本 `protocol` 和 2 项 `windows-wire` 作业。其中 13 项首次运行通过。首次 macOS `0.167.0` 作业 `159655240400` 在等待运行器期间被取消，同一 SHA 的第二次尝试于 `2026-12-25` 作为 [作业 160062107665](https://github.com/houyhlouis/codex-mcp/actions/runs/51650561684/job/160062107665) 通过。早先的失败记录继续保留 |
| 2026-12-24（0.5.0，尚未发布） | GitHub Actions（`windows-wire`，Windows Python 3.11.9 和 3.14.11）及本地 Linux（Python 3.11.18 和 3.14.4） | 在 Stage 4 提交 `4df065d5f6303f6fa80f78882b88f24ce9f34943` 上，两项 GitHub `windows-wire` 作业均在首次运行时通过，分别为 Python `3.11.9`（[作业 159655240341](https://github.com/houyhlouis/codex-mcp/actions/runs/51650561684/job/159655240341)）和 Python `3.14.11`（[作业 159655239929](https://github.com/houyhlouis/codex-mcp/actions/runs/51650561684/job/159655239929)）。下载的报告独立核验了每个解释器各 `50` 次连续成功，交替执行 `25` 次 `event-first` 和 `25` 次 `ack-first`，全部匹配预期的 Windows 样本 SHA-256 `9e9bf217d886906daa959ad469c0560fe9c5109230ee44a5dc13cb8cc5a86971`。本地 Linux 的 Python `3.11.18` 和 `3.14.4` 各自运行了 `1,984` 项测试（`OK`，跳过 `10` 项特定平台测试），并各自完成 `50` 次匹配的 Linux 捕获。早先的两次历史失败继续保留，根本原因仍未确认。完整托管矩阵仍在运行中，此处仅确认这两项 `windows-wire` 作业通过 |
| 2026-12-24（0.5.0，尚未发布） | 本地 Linux，Python 3.11.18 和 3.14.4 | 两种工具集配置（`full` 和 `core`）均在无模型提供方推理的模拟 Codex 上通过了隔离检查。`mcp==1.26.0`（`scripts/sdk_check.py`）覆盖了 `2025-11-25` 握手、调用和表单。`mcp==2.4.1`（`scripts/sdk_check_v2.py` 配合仅用于测试的 `scripts/sdk_tasks.py`）覆盖了 MCP `2026-07-28` 的能力发现、跳过发现直接调用、按请求变更能力、内联表单、任务完成与报错、重连、重复取消、broker 重启后的持久结果检索及四个合成原生回合。`scripts/check_mcp_schemas.py` 对照 3 份按提交和哈希固定的官方 JSON Schema 校验了 13 条旧版帧和 32 条新版核心与 Tasks 记录帧（含扩展工具目录和负向对照）。独立于 `tests.session_probe`，`python -m tests.mcp_client_probe --codex /absolute/path/to/0.180.0/codex` 在 Linux Python `3.11` 和 `3.14` 上通过了针对合成回环提供方和 MCP 服务器（非本桥接服务）的检查。此处不声明真实模型提供方测试、托管 CI 通过或已发布 |
| 2026-12-20（0.4.0） | Glama（已发布检查） | `08:15 UTC` 的匹配已发布检查记录（[Glama schema](https://glama.ai/mcp/servers/houyhlouis/codex-mcp/schema)）显示评级从 `C`（`2.9`）变为 `B`（`3.2`），涵盖 `34` 个面板和 `204` 个维度。被评分的 Git SHA 未经独立核实，该结果也不适用于任何未来重新设计的候选版本 |
| 2026-12-20（0.4.0） | GitHub Actions（Ubuntu、Windows 和 macOS，Python 3.11 和 3.14） | 已观察到 `v0.4.0` 在提交 `55498873463dc6eb97123da183c8c443ac9b612a` 上发布。打标签的运行记录 [Actions 运行 50599654452](https://github.com/houyhlouis/codex-mcp/actions/runs/50599654452) 通过了全部六个离线作业和固定版本的 `protocol` 作业。同一 SHA 上，Windows Python 3.11 在 [作业 156131150761](https://github.com/houyhlouis/codex-mcp/actions/runs/50599563083/job/156131150761) 中发生了审查捕获超时 |
| 2026-12-19（0.4.0，尚未发布） | 本地 Linux，Python 3.11.18 和 3.14.4 | 使用结构版本为 11 的数据库时，`full` 和 `core` 的模拟升级和回滚均通过。使用原有游标仍可分页读完全部 51 个回合和事件日志。活动任务和已完成任务的句柄、已有的操作回执及过期的操作标识均得到保留。重启后，尚未完成的操作变为 `uncertain`。恢复过程没有重放任何会触发执行的写操作。显式取消操作只中断了原回合一次，之后一个新回合顺利完成。官方 MCP Python SDK 1.26.0 与桥接服务协商使用 MCP 2025-11-25。使用模拟的 Codex 验证了初始化、全部 34 个工具的 Schema、两种工具集配置下的错误处理、结构化结果、编程任务的完整流程，以及旧版和显式调用方式下的审批请求读取与表单交互，均已通过。隔离环境中的 `--stdio-smoke` 检查在 Codex 0.167.0（`pinned`）以及 0.172.0、0.177.4 和 0.179.0（`compatible`，运行时仍标为 `untested`）上均已通过。未使用真实账户测试，也未用真实模型评估路由。尚未核实 Glama 对完整工具目录的新一轮官方扫描结果。要查看托管 CI 结果，请在 [GitHub Actions 测试工作流](https://github.com/houyhlouis/codex-mcp/actions/workflows/tests.yml)中查找候选版本对应的确切提交 |
| 2026-12-14（0.3.0） | GitHub Actions 的 Ubuntu 作业（`protocol-canary`），Codex CLI 0.177.4 | 在默认分支 `main` 上，针对 `v0.3.0` 标签所指的提交 SHA 运行了定时金丝雀测试（[作业 152024995063](https://github.com/houyhlouis/codex-mcp/actions/runs/49393848909/job/152024995063)）。测试失败，但不会导致工作流失败。原因是旧版检查脚本漏掉了 `DynamicToolCallResponse` 通过引用指定的一个备选分支中的字段 |
| 2026-11-30（0.3.0） | GitHub Actions 的 Ubuntu 作业（`protocol-canary`），Codex CLI 0.172.0 | 在默认分支 `main` 上，针对 `v0.3.0` 标签所指的提交 SHA 运行了定时金丝雀测试（[作业 141971898037](https://github.com/houyhlouis/codex-mcp/actions/runs/46454009864/job/141971898037)）。本次测试通过。此项检查失败也不会导致工作流失败 |
| 2026-11-29（0.3.0） | GitHub Actions（Ubuntu、Windows 和 macOS，Python 3.11 和 3.14） | 对 GitHub 发布版本 `v0.3.0` 在提交 `620a44e70ed50b1d7b6054f76a51e8fab21f5bc2` 上的标签进行了验证。在 [Actions 运行记录 46228164476](https://github.com/houyhlouis/codex-mcp/actions/runs/46228164476) 中，覆盖各操作系统和 Python 版本的六个离线作业以及固定版本的 `protocol` 作业全部通过，`protocol-canary` 按设计跳过。0.3.0 未运行真实环境测试（`live_smoke.py`、`live_controls.py`、`live_supervision.py`），未用真实模型评估可选的 `core` 工具集配置，也未向 PyPI 发布任何内容 |
| 2026-11-28（0.3.0） | GitHub Actions（Ubuntu、Windows 和 macOS，Python 3.11 和 3.14） | 打标签前，“Tests”工作流验证了包含 Windows 修复的提交（运行 ID 为 `46164023190`）。六个离线作业（Ubuntu、Windows 和 macOS 上的 Python 3.11 和 3.14）的所有步骤均已通过，包括字节码编译、离线单元测试和 IPC 测试、官方 MCP SDK 检查、包安装冒烟测试、wheel/sdist 检查、源码压缩包的构建和验证，以及上次未执行的 Windows 后续步骤。固定版本的 `protocol` 作业的每个步骤也都通过了，包括检查生成的原生协议、离线兼容性测试和入站消息测试。该次运行按设计跳过了 `protocol-canary`。0.3.0 未运行真实环境测试（`live_smoke.py`、`live_controls.py`、`live_supervision.py`），未用真实模型评估可选的 `core` 工具集配置，也未向 PyPI 发布任何内容 |
| 2026-11-28（0.3.0） | GitHub Actions（Ubuntu、Windows 和 macOS，Python 3.11 和 3.14） | 打标签前，`main` 上的提交 `063930ac` 在 Ubuntu 和 macOS（Python 3.11 和 3.14）上通过了全部 1,458 项离线测试和所有后续步骤（官方 MCP SDK 检查、包安装、wheel/sdist 检查和源码压缩包检查），还通过了固定版本的 `protocol` 作业（协议差异分类为 `pinned`，93 项兼容性测试）。Windows（Python 3.11 和 3.14）有一项测试 `test_routing_eval`（`RoutingBoundaryTest.test_fixture_files_and_state_are_disjoint`）失败，导致 Windows 上的后续步骤未执行。Windows 上的服务器测试全部通过。问题出在仅供贡献者使用、未随安装包分发的路由评估工具（`scripts/routing/`），它漏掉了 JSON 文本中反斜杠经过两次转义的 Windows 临时路径。评估工具现已能替换 JSON 转义后的路径，并新增了跨平台测试（在 Linux 上用名称包含 `"`、`\` 和 `é` 的临时文件夹也复现了问题）。修复后，Linux 上的 Python 3.11.18 和 3.14.4 均通过了 1,459 项离线测试及所有其他本地检查，该修复也通过了 GitHub Actions 运行 `46164023190` 的验证 |
| 2026-11-28（0.3.0） | Linux，Python 3.11.18 和 3.14.4，Codex CLI 0.167.0 | 打标签前的本地验证中，两个 Python 版本均通过了 1,458 项离线测试（跳过 10 项特定平台的测试）。官方 MCP Python SDK 1.26.0 检查、`pip install .` 安装和 `codex-local-mcp` 命令检查、wheel/sdist 检查（`scripts/release_check.py`），以及源码压缩包的构建和验证也均通过。`scripts/check_protocol.py` 对 Codex 0.167.0 返回 `pinned`（与已审核的 Schema 哈希一致），对 Codex 0.172.0 返回 `compatible`。在临时状态文件夹中用模拟的 Codex 验证了升级和回滚。先由 0.3.0 创建并继续一个任务，再由 0.2.4 读取并继续同一任务，然后由 0.3.0 再次读取，最后用 0.2.4 打开 0.3.0 生成的备份，19 项检查中有 19 项通过。broker 重启、重新连接和 MCP 适配器的离线测试均通过。0.3.0 未运行真实环境测试（`live_smoke.py`、`live_controls.py`、`live_supervision.py`），未用真实模型评估可选的 `core` 工具集配置，也未向 PyPI 发布任何内容 |
| 2026-11-25（0.2.4） | Linux，Python 3.11.18 和 3.14.4，Codex CLI 0.167.0 | 1306 项离线测试通过（跳过 10 项特定平台的测试）。官方 MCP SDK 1.26.0 检查、协议检查、包安装、wheel/sdist 和源码压缩包检查均通过。在修复后的代码上重新运行了审计所用的离线探测。在临时状态文件夹中尝试从 0.2.3 升级，未启动任务。0.2.3 的 broker 仍在运行时，0.2.4 拒绝连接，提示停止后重试。用 0.2.4 的 `server.py stop` 将其停止后，0.2.4 继续使用原来的结构版本为 11 的数据库，无需备份，`doctor` 未发现问题。Codex CLI 0.172.0（标为未经测试）通过了协议检查。未在真实 Codex 上运行测试脚本，也未在 Windows 和 macOS 上运行 CI |
| 2026-11-17（0.2.3） | GitHub Actions，Ubuntu、Windows 和 macOS，Python 3.11 和 3.14 | 六个作业均通过了 1266 项离线测试、官方 MCP SDK 1.26.0 检查、包安装、wheel/sdist 和源码压缩包检查 |
| 2026-11-17（0.2.3） | Linux，Python 3.11.18 和 3.14.4，Codex CLI 0.167.0 | 1266 项离线测试通过（跳过 9 项特定平台的测试）。官方 MCP SDK 1.26.0 检查、协议检查、包安装和 wheel/sdist 检查均通过。使用真实 Codex 升级了 v0.1.1 写入的两个状态数据库，一个较小，另一个为 274 MB，其中已完成的任务均无需处理。用真实 Codex 分别演练了在回合进行中和后台命令运行中重启、检查残留进程、使用预算、在两个工作树中执行一项计划，以及交接和清理工作树。`live_smoke.py`、`live_controls.py`、`live_supervision.py`、`live_extended.py` 和 `live_child_approval.py` 均在真实 Codex 上通过。Codex CLI 0.169.0（标为未经测试）通过了协议检查、`live_smoke.py` 和 `live_controls.py` |
| 2026-11-09（v0.1.1） | Linux，Python 3.14.4，Codex CLI 0.167.0（使用 ChatGPT 登录） | 83 项离线测试通过（跳过 2 项特定平台的测试）。官方 MCP SDK 1.26.0 检查通过，已验证 42 种协议消息结构，已检查包安装。`live_smoke.py` 和 `live_controls.py` 均在真实 Codex 上通过 |
| 2026-11-08（v0.1.0） | GitHub Actions 测试矩阵（Ubuntu、macOS、Windows × Python 3.11、3.14） | Ubuntu 和 macOS 通过。Windows 测试有两处失败，一处发生在测试清理阶段（broker 仍占用 `broker.log`），另一处由测试环境中的竞态条件引起。两个问题均已在 v0.1.1 中修复 |
| 2026-11-07（预发布） | Linux，Codex CLI 0.167.0 | `live_extended.py` 和 `live_child_approval.py` 通过，覆盖子代理、自动审核、队列、代码审查、压缩历史、撤销对话轮次、分叉的完整生命周期，以及图片和文件输入 |

**后续调查说明（`2026-12-26`，针对 `90a09aa47101d4304805fbecabb527baf6b50651` 的 Windows 启动锁问题）。** 按 `codex_local_mcp/platforms.py`（`lock_file`）和 `tests/test_platforms.py`（`BrokerLockTest`）排查，并发打开者可能同时看到空锁文件，使其中一方在另一方已锁定第 `0` 字节后尝试写入填充字节。通过强制本地交错复现了旧逻辑上的权限失败。更新后的逻辑会先锁定第 `0` 字节再写入填充字节，初始化失败时释放锁，启动出错时关闭描述符，并在清理前等待两个客户端启动尝试全部结束。Windows `3.14` 离线作业 [160142456224](https://github.com/houyhlouis/codex-mcp/actions/runs/51800531368/job/160142456224) 的日志与此竞态相符，但未指明实际的系统调用。本次结论起初源于 Linux 模拟复现，早先失败的实际系统调用仍未得到证实。在第 6 阶段提交 `bfe195b7f0319a9f157b6383a8d07215354c0767` 上，[Actions 运行 51886499097](https://github.com/houyhlouis/codex-mcp/actions/runs/51886499097) 通过了原生 Windows `3.11` 和 `3.14` 的并发启动测试，该结果仅覆盖第 6 阶段，不涵盖后续候选版本的 CI。

**broker 生命周期清理（`2026-12-26`）。** 分离运行的 broker 仍会在短生命周期 CLI 会话结束后继续存活。在长期运行的启动器中，旧版健康探测可能在停止后将 broker 遗留为未回收子进程，直到启动另一个子进程才会被回收，该现象已在 Linux Python `3.11` 和 `3.14` 上通过 `waitid` 确认。启动器现会在启动自身 broker 前准备后台等待线程，并在启动失败时释放该等待线程。如果无法创建等待线程，它会在启动子进程前报告 `transport_unavailable`（`retryable=true`，`uncertain=false`）。此问题独立于上方的 Windows 锁调查。在第 6 阶段提交 `bfe195b7f0319a9f157b6383a8d07215354c0767` 上，[Actions 运行 51886499097](https://github.com/houyhlouis/codex-mcp/actions/runs/51886499097) 通过了原生 Windows `3.11` 和 `3.14` 的 broker 清理测试，该结果仅覆盖第 6 阶段，不涵盖后续候选版本的 CI。

真实环境测试尚未覆盖 Claude Code 的用户界面、在原生 Windows 或 macOS 上使用真实 Codex 账户以及通过 API 密钥登录，也未逐一验证目录中的所有模型。对于尚未发布的 `0.5.0` 候选版本，尚未针对 Codex `0.180.0` 运行真实账户测试，此处也不声明已发布。
