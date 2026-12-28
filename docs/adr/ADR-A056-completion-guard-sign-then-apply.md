# ADR-A056: 完成守卫先判后签、写完再兑现；Task 完成态只有一个来源

- **ID**：ADR-A056
- **Date**：2026-11-29
- **Status**：accepted（修正上一条 ADR 的两处实现细节：守卫顺序、依赖检查的完成态判据）
- **Context**：上一条「旧 complete 收口到 resolved」落地后复审，发现两个当前测试未覆盖的边界。① `resolve_issue` 先 `release_gate()`（通过即签发一次性 `gate_token`）再 `require_resolution_ready()`；命令层 `_transaction` 捕获 `GateDecisionError` 后**正常返回**并 COMMIT，于是「完成被拒」这条路上 token 已被消费并提交 —— 库里出现一次没有对应完成的凭证。② `flow/gate.py::_dependency_unmet` 仍按 `t2.status != 'done'` 判定；036 起 Task 完成态是 `resolved`（`legacy_done` / 老 `done` 同算），于是「所有 Task 都 resolved、依赖满足」的 Issue 永久 `dependency_unmet`，两条完成入口都被锁死。备选：① 只把 `_consume_gate_token` 挪到写入之后；② 只把 `require_resolution_ready` 提到 `release_gate` 之前；③ 两者都做，并让依赖检查复用唯一状态集合。
- **Decision**：守卫按「不经判、不签凭证」排序 —— `require_resolution_ready` → `release_gate` → 写 `resolved` → 兑现 token；`_consume_gate_token` 不再吞异常，兑现失败抛 `GateTokenConsumeError`（刻意**不是** `CompletionError`：命令层会把它当业务拒绝正常返回并 COMMIT，正好留下「状态写了、凭证没兑现」的半成品），由调用方回滚，状态写入与凭证兑现同生共死。`_dependency_unmet` 改为复用 `phase_graph.TASK_COMPLETE_STATES` 过滤，不再手写第二套完成态枚举。
- **Consequences**：被拒的完成不签发、不留 token；通过的完成恰好兑现一次；`resolved` 依赖不再挡完成。代价：两类守卫同时不通过时，错误码优先报 `require_resolution_ready` 那一族（`tasks_not_resolved` / `integration_gate_*`）而非 `gate_blocked`；凭证兑现在写入之后，因此它是「写入 + 兑现」的最后一步，兑现不上整个事务回滚（调用方看到基础设施故障，而不是一次干净的业务拒绝）。
- **Related**：同日的「旧 complete 收口到 resolved，禁止旁路 done」（本条修正其守卫顺序与依赖判据）、[生命周期与执行 Flow](../design/lifecycle-and-execution-flow.md)（§3.5）、[发布门禁契约](../contracts/release-gate.md)（§三 token 生命周期）、`src/shepherd/flow/completion.py`、`src/shepherd/flow/gate.py`、`src/shepherd/flow/phase_graph.py`、`tests/test_flow_completion_service.py`、`tests/test_flow_gate.py`
