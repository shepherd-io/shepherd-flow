# ADR-A007: 单库共享记忆

- **ID**：ADR-A007
- **Date**：2026-07-04
- **Status**：accepted
- **Context**：多实例各自独立记忆库会让用户偏好散落各处、无法形成统一画像；一个实例学到的信息另一个永远不知道；跨实例矛盾检测不可能实现。
- **Decision**：所有实例共享同一份记忆存储；配合共享作用域与跨实例信号层。
- **Consequences**：统一画像、矛盾检测、用户免于重复表达、备份只需管一处。代价：假设实例部署在同一环境；需要物理隔离的场景（隐私合规）须改用外部记忆后端。
- **Related**：[会话、上下文与记忆](../design/session-and-memory.md)、`src/shepherd/memory/shared.py`
