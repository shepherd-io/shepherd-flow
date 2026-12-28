# ADR-A045: 自定义字段采用定义 / 值 / 事件三层

- **ID**：ADR-A045
- **Date**：2026-11-28
- **Status**：proposed（待评审；部分决策由 2026-12-27「自定义字段 v2」条目取代：`applies_to` 取值、`required_at` 语义、排序能力、旧表视图、与自动化闭环）
- **Context**：现有字段定义表只有定义，没有值、校验、权限和审计；继续把结构化信息塞进 `metadata` 会让查询和授权继续分叉。备选：① 继续用自由 JSON；② 纯 EAV 表；③ 定义、值、事件三层。自由 JSON 无校验，纯 EAV 难约束类型；三层模型能把类型、权限和审计各自放在正确位置。
- **Decision**：`field_defs` 存定义与约束，`field_values` 存按类型编码的值，`field_events` 追加记录定义与值变更；字段有值后锁类型；定义由 owner/maintainer 管理，值由 Issue owner/assignee 或 Task assignee 写；第一版只支持展示和按定义过滤，不支持任意字段排序。
- **Consequences**：新增三张表和迁移；旧 `project_field_defs` 保留只读视图一版；批量写入单事务；字段数量需要项目级上限；JSON 查询能力有限，复杂筛选留到后续投影列或索引表。
- **Related**：[design/custom-fields.md](../design/custom-fields.md)、[design/work-item-status-and-roles.md](../design/work-item-status-and-roles.md)、ADR-A100
