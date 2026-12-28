# ADR-A085: agent run 生命周期：惰性过期在事务内提交，时间一律注入（S1a）

- **ID**：ADR-A085
- **Date**：2026-12-17
- **Status**：accepted（落地 `src/shepherd/flow/agent_run_lifecycle.py`、`src/shepherd/flow/commands.py`、`src/shepherd/flow/agent_branch_store.py`（`get_attempt`）、`src/shepherd/api/app.py`、`src/shepherd/api/reads.py`、`src/shepherd/api/errors.py`、`docs/contracts/api-v1.yaml`、`docs/design/agent-branches.md` §6、`tests/test_api_agent_runs.py`）
- **Context**：0.3.0 S1a 要实现 create / claim / heartbeat / finish / cancel。租约 90s 过期后旧 worker 的写必须被拒（409 `stale_attempt`），同时「过期」这一事实（attempt → `stale`、run → `interrupted`、对应事件）必须落库，不能因为本次请求失败而丢失。备选：(1) 后台清扫线程定期扫描过期 attempt；(2) 生命周期模块自持事务并在拒写时 commit 再抛错；(3) 模块不开事务、不 commit，业务失败抛 `LifecycleError`，由 `commands.py` 在 `BEGIN IMMEDIATE` 事务内捕获并返回失败结果。
- **Decision**：选 (3)。生命周期模块只做判定与编排（行读写全部委托 `agent_branch_store`，`commit=False`），事务边界统一留在 `commands.py`；`LifecycleError` 在事务内被捕获成失败 `CommandResult`，使惰性过期的写随事务一起提交。时间（`now_ms`）一律由调用方注入，不读真实时钟；租约过期判据 `now_ms >= lease_expires_at_ms`。
- **Consequences**：没有后台清扫线程，过期只在被读到的那一刻显形（惰性）；因为失败请求也会提交事务，所有「先写后拒」的路径必须把拒绝放在写之后、且只做幂等的过期收尾（本切片仅 `attempt.stale` / `run.interrupted` / `run.cancel_ignored` 三类）。provider capability 闸门（0.3.0 仅 `native`）放在任何状态变更之前，避免写入后拒。`agent_runs.request_id` 是 body 创建幂等键，与响应信封的 `request_id` 同名不同物（不投影进信封字段冲突面时以 HTTP 请求 id 为准）。
- **Related**：[agent-branches](../design/agent-branches.md) §6、[api-v1.yaml](../contracts/api-v1.yaml)（`/v1/agent-runs*`）
