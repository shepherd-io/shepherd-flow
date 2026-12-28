# ADR-A055: 旧 complete 收口到 resolved，禁止旁路 done

- **ID**：ADR-A055
- **Date**：2026-11-29
- **Status**：accepted
- **Context**：036 阶段 4 把「执行完成」与「最终完成确认」拆开：`in_progress -> resolved` 要求 Task 全完成 + 必需联调 Gate 全 `pass`。但两条老的「完成」入口仍在直写 `done` —— 工具层 `story_flow(action='complete')`（经 `db.update_story_status`）与命令层 `flow.commands.complete`（自拼 `UPDATE issues SET status='done'`）。只要留着任意一条，新守卫就能被绕过，「所有 `done` 都经过联调验收」这句话不成立；两条路各写一套判定，则改一处必漏另一处。备选：① 只修两个已知入口；② 在 `issues` 上加触发器统一拦截 `done`；③ 把「完成」收成一个服务，两个入口都只能走它。
- **Decision**：新增 `flow/completion.py::resolve_issue` 作为**完成收口的唯一写入者**：先过旧发布门禁（`gate.release_gate(ACTION_COMPLETE)`，保持 024 既有判据与错误码），再问 `gate_results.require_resolution_ready`（`tasks_not_resolved` / `integration_gate_required` / `integration_gate_failed`；无 Gate 的 Flow 空真放行 `gate_mode=none`），通过后只写 **`resolved`**。工具层与命令层都调它，命令层不再有 `UPDATE issues SET status='done'`；调用方仍传 `done` 只当老动作名，落点一样是 `resolved`。历史 `done` 行不改写（读侧仍当完成态），`done` 的**新写入**为零；`resolved -> done` 仍属 Lifecycle 完成确认（未落地）。写 `resolved` 不触发 024 的 `trg_story_complete_gate`（该触发器只认 `NEW.status='done'`），因此服务自己兑现发布门禁 token，保持「一次性」。
- **Consequences**：完成只有一条路，守卫无法被任一口径绕过；`done` 与 `resolved` 的语义在代码里只剩一处判定。代价：`resolved` 的写入从「直接一条 UPDATE」变成「两次守卫 + 一次 UPDATE」，命令层的响应字段从 `status: done` 变为 `status: resolved`（含 `note` 说明 `resolved ≠ done`），调用方需按新落点读；`done` 的 DB 级触发器兜底对新写入不再生效（守卫在应用层，DB 只在历史路径上留痕）。
- **Related**：[生命周期与执行 Flow](../design/lifecycle-and-execution-flow.md)（§3.5 验收分层）、[工作项状态与角色](../design/work-item-status-and-roles.md)（§8）、[术语表](../design/glossary.md)、`src/shepherd/flow/completion.py`、`src/shepherd/flow/commands.py`、`src/shepherd/tools/issue_flow.py`
