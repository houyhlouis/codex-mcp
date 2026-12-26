# 贡献指南

[English](CONTRIBUTING.md) | 简体中文

感谢你帮助改进 Codex MCP。服务器面向 Windows、macOS 和 Linux 上的 Python 3.11 及更新版本，仅依赖标准库。

## 提交拉取请求之前

```bash
python3 scripts/run_tests.py
python3 -m compileall -q codex_local_mcp tests scripts server.py
```

这两项检查都必须通过。`python3 scripts/run_tests.py` 是 CI 运行的命令，`python3 -m unittest discover -v` 仍可作为可选的手动单元测试命令。每次推送代码或提交拉取请求时，CI 都会运行 `16` 个必需作业，包括 Windows、macOS 和 Linux 上 Python `3.11` 与 `3.14` 的 `6` 个离线作业、三个平台上 Codex `0.167.0` 与 `0.180.0` 的 `6` 个固定版本 `protocol` 作业、Python `3.11` 与 `3.14` 的 `2` 个 `windows-wire` 作业，以及 `routing` 和 `upgrade` 作业。另有独立的 `protocol-canary` 作业在定时触发或手动派发时运行。如何在本地运行协议检查、官方 MCP SDK 检查和真实环境测试，见 [docs/development.zh-CN.md](docs/development.zh-CN.md)。

## 如何找到要修改的代码

[架构](docs/architecture.zh-CN.md)介绍了各个模块的职责。下表列出了常见改动对应的代码位置以及覆盖这些改动的测试。请优先阅读和扩展表中的测试，并在提交拉取请求前运行完整的测试套件。

| 修改内容 | 相关代码或文件 | 优先阅读和扩展的测试 |
|---|---|---|
| 工具参数、结果字段或错误代码 | `tools.py`、`results.py`、`security.py`（`BridgeError.CODES`） | `test_mcp_contract.py`、`test_result_contract.py`、`test_operation_identity.py`、`test_admission_failure_consistency.py`、`test_catalog_sources.py`、`test_catalog_clarity.py`、`test_selector_validation.py`、`test_error_mapping.py`、`test_results_module.py`。随后请重新生成[测试数据](docs/development.zh-CN.md#固定版本的测试数据) |
| 任务的启动、发送消息、恢复和状态变化 | `service.py`、`lifecycle.py` | `test_service.py`、`test_lifecycle.py`、`test_stabilization.py`、`test_context_preflight.py`、`test_budget_interrupt_retry.py`、`test_native_request_intake.py` |
| 审批、权限以及谁有权答复 | `service.py`、`authority.py` | `test_approval_proposals.py`、`test_permission_receipts.py` |
| 设置、子代理、队列、目标和分叉 | `extensions.py` | `test_extensions.py`、`test_workspace_claims.py` |
| 与 Codex 的连接及消息收发 | `backend.py`、`contract.py`、`tests/fixtures/native-schema-hashes.json` | `test_backend_contract.py`、`test_native_wire.py`、`test_protocol_check.py` 和 `scripts/check_protocol.py` |
| 数据存储和升级 | `store.py`、`projects.py`（项目标识）以及管理相应数据表的模块 | `test_store.py`、`test_project_identity.py`、`test_state7.py`、`test_state8.py`。升级时不得读取整个事件日志 |
| 回合结果、产物、清理和备份 | `evidence.py`、`artifact_cache.py`、`retention.py` | `test_evidence_results.py`、`test_artifact_paging.py`、`test_retention.py`、`test_maintenance_cli.py` |
| 恢复时的核对报告与任务监控 | `reconciliation.py`、`outcomes.py` | `test_reconciliation_report.py`、`test_claim_decision.py`、`test_outcomes.py`、`test_recovery_summary.py`、`test_thread_read_shape.py` |
| MCP 端的握手、工具集配置、提示框、MCP 2026-07-28 和 Tasks | `mcp.py`、`mcp_modern.py`、`protocol_tasks.py`、`mcp_presentation.py`、`profiles.py` | `test_mcp.py`、`test_mcp_modern.py`、`test_modern_wire.py`、`test_presentation.py`、`test_tool_profiles.py`、`test_tool_profiles_ipc.py` |
| 启动、查找和路由 broker（含内部 `mcp_tasks` 路由），以及 Windows 管道和权限 | `broker.py`、`platforms.py`、`windows.py` | `test_platforms.py`、`test_windows_pipes.py`、`test_pipe_control.py`、`test_broker_deadlines.py` |
| `doctor`、`incident-export` | `diagnostics.py`、`incidents.py` | `test_diagnostics.py`、`test_doctor_wording.py`、`test_incidents.py`、`test_incident_request_bound.py` |
| 路由评估工具（`v3` 评估、盲测诊断与历史 `v2` 对照） | `scripts/routing_eval.py`、`scripts/routing/`（`study.py`、`first_action.py`、`protocol-v3.json`） | `test_routing_eval.py`、`test_routing_evidence.py`、`test_routing_workflows.py` |
| 文档 | 根目录下的 Markdown 文件、`docs/`、`examples/` 和拉取请求模板 | `test_documentation_contract.py` 会检查 JSON 示例、工具名和内部链接。另见 `test_documentation_pairs.py` 和 `test_wiki_zip.py` |

为保证测试结果可信，所有改动都必须遵守以下两条原则。

- **模拟的 Codex 必须符合真实行为。** 测试会对照 Codex 自己的 Schema 校验 `tests/fake_codex.py` 发出的每条消息。如果需要在模拟中加入新的行为，请确保真实的 Codex 也能做到。
- **不要用休眠来等待。** 测试必须等待明确的事件，绝不能靠等待固定时间来同步。只有在机器足够快时才能通过的测试，在 Windows 的 CI 环境中会失败。

只在真实会话中出现的缺陷也可以转化为测试用例。请向报告人索取[故障记录文件](docs/troubleshooting.zh-CN.md#只分享经过不分享内容)，然后按[故障样本](docs/development.zh-CN.md#故障样本)中的说明重放。

## 报告缺陷和安全问题

报告缺陷时请使用议题表单。表单会要求你提供 `python3 server.py doctor` 的输出，并提醒你哪些内容绝不能粘贴到公开议题里。安全问题请通过 [SECURITY.zh-CN.md](SECURITY.zh-CN.md) 中的私密渠道报告，不要提交到议题中。

## 基本原则

- **严格限定工具提供的能力。** 不要增加直接调用 Codex 底层 RPC、使用不受限制的 shell 或访问凭据的途径，也不能在未告知用户的情况下降低权限保护级别。
- **绝不擅自替他人批准请求。** 请保留 [docs/security.zh-CN.md](docs/security.zh-CN.md) 中的审批规则。随时都可以拒绝请求。批准请求则需要人工决定，或显式启用 `approval_relay`。
- **测试风险较高的执行路径。** 更改恢复流程、重试机制、竞态条件处理或权限检查时，请增加回归测试。理想情况下，如果没有这次改动，该测试就会失败。
- **同步更新文档。** 英语是主要语言。每份英文 Markdown 文件都有一份简体中文版本，文件名主体相同，后缀为 `.zh-CN.md`。请同时更新两个版本，包括示例和模板。[Wiki 压缩包](docs/development.zh-CN.md#wiki-压缩包)也使用这些文件。
- **确保示例可移植。** 不要包含真实凭据、个人路径、运行时数据库或操作者的配置。
- **如实说明测试情况。** 在拉取请求中写明你实际运行了哪些测试，以及在哪个平台上运行。不要声称测试过你未实际验证的平台或客户端。
- 请在 [CHANGELOG.zh-CN.md](CHANGELOG.zh-CN.md) 中**记录用户可以感知的改动**。如果改动需要用户重启 broker，请同时更新 `pyproject.toml` 和 `codex_local_mcp/__init__.py` 中的版本号。
- **发布时请遵循[发布检查清单](docs/development.zh-CN.md#发布检查清单)。**
