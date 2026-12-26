## 本次改动

<!-- 用一两句话说明改动。如果有关联的议题，请附上链接。 -->

## 测试方法

<!-- 列出实际运行的命令，并注明使用的系统。如实说明未能测试的内容。 -->

- [ ] `python3 scripts/run_tests.py` 已通过（CI 命令，可选手动单元测试命令为 `python3 -m unittest discover -v`）
- [ ] `python3 -m compileall -q codex_local_mcp tests scripts server.py` 已通过
- 操作系统和 Python 版本：
- 未测试的内容：

## 检查清单

- [ ] 如果改动涉及恢复、重试、竞态条件、审批或权限检查，已有测试覆盖该改动
- [ ] 没有新增直接发起 Codex 底层请求、运行不受限制的 shell 或未经人工同意就批准请求的途径
- [ ] 已更新 README 和 `docs/` 中受影响的页面（如有对应的中文页面，也已同步更新）
- [ ] 对于用户可以感知的改动，已在 `CHANGELOG.md` 中添加记录
- [ ] 变更内容中没有凭据、个人路径或运行时数据
