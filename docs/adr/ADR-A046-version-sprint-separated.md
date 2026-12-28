# ADR-A046: 版本与 Sprint 分离，Task 继承 Issue

- **ID**：ADR-A046
- **Date**：2026-11-28
- **Status**：accepted（0.7.2 落地：迁移 070 + `project_sprints` / `issue_sprints` + 8 条路由 + `sprint_mode` 项目开关）
- **Context**：只给 Issue 加 `sprint_id` 无法保留「换 Sprint」「一个 Issue 影响多个版本」「Sprint 关闭时承诺范围」的历史。备选：① 单列 `sprint_id`；② 用通用标签/自定义字段表达；③ 版本与 Sprint 各建实体并用关联表。单列丢历史，标签无约束，只有关联表能同时满足历史、唯一性和发布冻结。
- **Decision**：`project_versions` 与 `project_sprints` 分开建模；Issue 通过 `issue_sprints` 与 `issue_versions` 关联，保留移除历史；Task 不重复存 Sprint/Version，从 Issue 继承；同项目校验、一个 Issue 一个活跃 Sprint、已关闭 Sprint/已发布 Version 只读；Sprint 默认关闭，按项目启用。
- **Consequences**：新增表和索引，不改现有 Issue 列；历史数据不回填；查询需要 join；Task 响应需标注继承来源；未来若出现任务跨 Sprint，才增加任务覆盖字段。
- **Related**：[design/version-and-sprint.md](../design/version-and-sprint.md)、[design/flow-engine.md](../design/flow-engine.md)
