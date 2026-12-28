# ADR-A043: 被顶替交付不可再产生结论 —— 两半取代 + 落结论前读交付态

- **ID**：ADR-A043
- **Date**：2026-11-26
- **Status**：accepted
- **Context**：`submit_delivery` 顶替旧交付时只标交付（`submitted`/`accepted` →
  `superseded`），**没同时作废它上面未判定的验收**；`record_verdict` 落结论前也**不读
  交付态**。两条叠出一个后门：在新交付落地**之前**建好的 `open` 验收，可以在新交付
  落地**之后**被判 `pass` —— 旧交付被扶正、新交付被打成 `superseded`、任务标 `done`
  且 `verified_delivery_id` 指回旧版本；门禁的 `superseded_delivery` 因为看的就是这个
  字段而看不到异常。备选：① 只补 `record_verdict` 的交付态检查（**不足**：悬空
  `open` 行仍占着 `idx_at_open`，且历史里会积累挂在死交付上的验收）；② 只补取代语义
  （**不足**：存量数据与并发窗口里已经存在的 `open` 行仍能落结论）；③ 让「被顶替
  交付的验收判 `pass`」复用 `acceptance_closed`（**否决**：那个码说的是「结论已有 /
  已被同交付的新验收取代」，客户端该「别再判」；这里验收没有结论、作废的是它底下的
  交付，客户端该「对最新交付新建验收」—— 动作不同，合并会教错客户端）。
- **Decision**：两半一起补。**取代语义两半一起落**：交付被顶替的同一事务内，把这些
  交付上 `open`/`in_review` 的验收一并标 `superseded`（事件 `acceptance.superseded`，
  payload 带 `reason=delivery_superseded`）；`pass` 时同任务其它在途交付被顶替的那条
  路径同样处理。**落结论前读交付态**：`record_verdict` 在写任何一行之前检查
  `delivery_manifests.state`，`superseded` ⇒ `409 delivery_superseded`（新错误码，
  `details` 带 `acceptance_id`/`delivery_id`/`delivery_state`/`task_id`/`hint`），
  交付态、任务态、事件、验收行一律不写。
  状态判定顺序：先「已有结论」(`acceptance_closed`，结论不可覆盖)，再「交付被顶替」
  (`delivery_superseded`)，最后「验收状态不可判」(`acceptance_closed`)。
- **Consequences**：`acceptance_tasks.state` 多了一个合法来源（交付被顶替），
  `done` + `verdict` 的历史仍一字不动（取代只碰 `open`/`in_review`）。建验收一侧的
  拒绝码**不变**（仍是 `acceptance_closed`：那里没有悬挂行要判，本次不动它的语义）。
  多一条事件流水（每次顶替带 pending 验收时才写）。新增错误码进契约 enum，客户端需
  按 code 分支：`delivery_superseded` 的补救动作是「换最新交付」，不是「别再判」。
- **Related**：[design/api-and-state-integrity.md](../design/api-and-state-integrity.md) §8.4、
  [接入指南 · 错误码表](../api/接入指南.md)、[API 契约](../contracts/api-v1.yaml)、
  `src/shepherd/flow/commands.py`（`_supersede_pending_acceptances` / `record_verdict` /
  `submit_delivery` / `_decide_acceptance`）、`src/shepherd/api/errors.py`、
  `tests/test_acceptance_lifecycle_e2e.py`
