# ADR-A047: 工作项角色与验收状态 —— 验收不是独立 Task

- **ID**：ADR-A047
- **Date**：2026-11-28
- **Status**：superseded（状态集与归档部分）
- **Superseded by**：ADR-A049
- **Context**：把「待验收」实现成一条 acceptance task，会让同一个工作项在执行队列和验收队列各出现一次，验收任务本身还要被领取、分配、完成，形成第二套状态机。工作项上又缺少报告人、创建人、分配人、验收人，无法回答「现在谁负责」。备选：① 继续用 acceptance task 作为队列来源；② 只在项目角色上判断验收，不引入工作项角色；③ 工作项只加一个 `assignee`，验收人复用 `owner`。三者都无法同时表达「创建与报告可不同人」「开发不能自验」「未分配时负责人是分配能力角色」。
- **Decision**：工作项统一使用 `open`、`assigned`、`in_progress`、`resolved`、`done`、`reopen`、`refused`、`closed` 八个业务状态；工作项增加报告人、创建人、分配人、经办人、验收人五类角色，角色变更写追加事件；当前负责人由状态与角色派生，不落独立表；验收是 `resolved -> done` 的状态迁移，不是独立 Task；Task 只保留经办人，不单独验收；Issue 经办人是总负责人；最终验收必须通过 uid 与 owner 级独立性检查。
- **Consequences**：内核不再定义个人队列分类，使用方按状态和角色自行组合；历史 `done` 标记为 `legacy_done`，不强制回填验收人；历史 `archived` 保留为系统归档态；新增角色列与事件表，命令服务需在同一事务维护 `assignee` 投影；`acceptance_tasks` 保留为交付证据/审计，直到证据模型完全迁移。
- **Related**：[design/work-item-status-and-roles.md](../design/work-item-status-and-roles.md)、[design/glossary.md](../design/glossary.md)、[design/api-and-state-integrity.md](../design/api-and-state-integrity.md)
