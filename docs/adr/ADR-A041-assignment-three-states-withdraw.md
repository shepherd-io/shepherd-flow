# ADR-A041: 指派三态 —— 拒绝独立成操作，撤回用 `to_uid=""` 表达

- **ID**：ADR-A041
- **Date**：2026-11-26
- **Status**：accepted
- **Context**：指派只有「接受（claim）」与「换人（reassign）」两个动作，缺「被派人
  不接受」与「收回成无主」。备选：① 拒绝复用 `reassign`（`to_uid` 指向一个"无人"
  账号 / 用 `reason` 约定），**否决**：拒绝的授权判据是「你是不是被派人」，
  改派的判据是 maintainer 角色 —— 混在一个操作里必然要按 caller 身份分叉权限，
  且被派人拿不到 `task:reassign`；② 撤回另开 `DELETE /v1/tasks/{taskId}/assignee`，
  **否决**：多一条 N×M 的路由面，而它的语义与改派只差"目标为空"；
  ③ 让 `to_uid` 缺省即撤回，**否决**：把「没填」和「撤回」压成同一件事，
  客户端少传字段就会静默清空派单。
- **Decision**：`POST /v1/tasks/{taskId}/decline` 独立成契约操作（20 个操作之第 20 个），
  只认 `flow_tasks.assignee` 本人（新增错误码 `not_task_assignee`，403；与
  `not_task_responsible` 分开，客户端按 code 分支）；已有 active 领取 409
  `already_claimed`。`reassign.to_uid` 改为 `minLength: 0`：**空串 = 撤回成无主**，
  字段仍 `required`（缺字段仍是 400）。两者都只改 `assignee` 与 `revision`，
  不删历史（claim / 交付 / 事件全留）、不动 `status`。
- **Consequences**：拒绝后任务回到「无主可领取」，任何满足项目角色的人都能 claim
  —— 不需要 maintainer 再派一次；代价是「拒绝」与「撤回」两个入口都会清空
  `assignee`，审计上必须靠事件名（`task.declined` / `task.reassigned`）区分意图，
  payload 里分别带 `from_uid` / `withdrawn`。
- **Related**：[接入指南 · 指派三态](../api/接入指南.md)、[API 契约](../contracts/api-v1.yaml)、
  `src/shepherd/flow/commands.py`、`src/shepherd/api/app.py`
