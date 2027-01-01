# ADR-A079: 归属写路径加条件更新，快照只搬数据不搬判据

- **ID**：ADR-A079
- **Date**：2026-12-12
- **Status**：accepted（落地 [智能体归属 · §九](../design/agent-ownership.md#九快照边界导出--导入) · `src/shepherd/identity_ownership.py`（`_require_single_row` / `revoke` / `set_grants` / `_activate`）、`src/shepherd/api/errors.py`（`CODE_REVISION_CONFLICT` / `from_ownership_store_error`）、`src/shepherd/flow/commands.py`（`_HTTP_STATUS`）、`docs/contracts/api-v1.yaml`、`tests/test_identity_ownership.py`、`tests/test_api_ownership.py`、`tests/test_cli_ownership.py`）
- **Context**：P1/P2 之后所有写方法都在 `BEGIN IMMEDIATE` 里，但三个写方法的 `UPDATE` 并不是条件更新：`revoke` 的 `WHERE` 带了 `status` / `revision` 却**不看命中行数**；`set_grants` 与 `confirm` 的换绑分支干脆只按 `agent_uid` 写，没有任何版本条件。锁能挡住并发事务，却挡不住「读到旧值 → 拿它去写」这一类回归：只要将来有人把 `SELECT` 挪出事务（或从快照 / 缓存里读一份「当前绑定」再拿去写），覆盖就是**静默**的 —— 撤销之后又被改回 active，账本上就出现「撤销了但旧凭据还能过 gate」。备选方案：(1) 只依赖 `BEGIN IMMEDIATE`（现状），前提是「所有写者都从事务入口进来」，而这类前提没有编译期保证；(2) 加一张版本历史表做 OCC，为一次校验引入新表与新迁移；(3) 条件更新 + 命中行数检查。
- **Decision**：走 (3)，并新增稳定码：
  1. `revoke` / `set_grants` / `confirm`（换绑）在事务内读出现状，`UPDATE ... WHERE agent_uid = ? AND status = ? AND revision = ?`，`cursor.rowcount != 1` ⇒ `OwnershipError(CODE_REVISION_CONFLICT)`（`revision_conflict`），**在事务内抛出**让整笔回滚 —— 不写事件、不写授权、不动请求状态。
  2. `set_grants` 的顺序改成「先 CAS 命中原行、再替换授权行」：反过来的话「命中 0 行」会留下半笔写入（授权换了、版本没加）。
  3. 状态码分档：`409`（当前状态与你读到的不一致，重读后重试即可），与 `already_decided` / `ownership_exists` 各自独立；接口层 `from_ownership_store_error`、命令层 `_HTTP_STATUS`、契约 enum 三处同码同档。
  4. 快照边界写进设计文档 §九：导出物只是「那一刻」的一行，导入方必须按 `agent_uid + revision + status` 重新校验（`binding_revoked` / `authz_stale`）；撤销不同步快照是刻意限制，不是遗漏。
- **Consequences**：成功语义一字未改（幂等仍幂等：重复 `revoke` / `confirm` 照样返回现状、不写第二遍事件），失败方向从「静默覆盖」变成「显式冲突」。代价与已知限制：这个分支在 SQLite 下**很难靠线程时序稳定复现**（`BEGIN IMMEDIATE` 会把写者串行化，输家看到的通常是赢家提交后的现状），所以测试用「事务内先读 + 注入一条竞争 `UPDATE`」覆盖它，并在注释里写明为什么不是靠 sleep 卡窗口；快照导入的校验责任落在使用方（本层不提供导出 / 导入 API），这是刻意划的边界。
- **Related**：[design/agent-ownership.md §九](../design/agent-ownership.md#九快照边界导出--导入)、[api-v1.yaml](../contracts/api-v1.yaml)、[ADR-A112](ADR-A112-provisioning-agent-identity-http.md)、`src/shepherd/identity_ownership.py`、`src/shepherd/api/errors.py`、`src/shepherd/flow/commands.py`、`tests/test_identity_ownership.py`
- **补记（0.9.1 · [ADR-A112](ADR-A112-provisioning-agent-identity-http.md)，两轴拆分；本文件的 CAS 口径不变）**：0.9.1 起归属表多一列 `credential_revision`（凭据纪元，只管「哪些 key 还有效」）。本文件的 `WHERE agent_uid = ? AND status = ? AND revision = ?` 与 `expected_revision` 仍按 `revision` 判（`set_grants` / `set_default_authorization` 只抬 `revision`，长期 key 不再因此失效）；owner 重置（`rotate_credential_revision`）用同款 CAS 抬 `credential_revision`（`WHERE agent_uid=? AND status='active' AND credential_revision=?`），不动 `revision`、不写归属事件。
