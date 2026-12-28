# ADR-A006: 任务与需求永不删除，只归档

- **ID**：ADR-A006
- **Date**：2026-06-30
- **Status**：accepted
- **Context**：删除任务/需求会同时抹掉执行历史——而历史是审计与复盘的唯一依据，也是「同类需求如何被处理过」的知识来源。
- **Decision**：任务与需求不提供删除能力，只提供归档（可恢复）；归档改变状态与可见性，不做数据清理。
- **Consequences**：历史可溯、可复盘。代价：需要归档机制与查询端的过滤约定。
- **Related**：[看板协作](../design/kanban-collaboration.md)、[流程引擎](../design/flow-engine.md)
