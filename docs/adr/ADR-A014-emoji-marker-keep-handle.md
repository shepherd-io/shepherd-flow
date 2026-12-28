# ADR-A014: 表情标记移除失败时保留句柄

- **ID**：ADR-A014
- **Date**：2026-09-10
- **Status**：accepted
- **Context**：处理完成后需移除「正在输入」标记。若移除调用失败就丢弃句柄，标记会永久残留在用户消息上，且无从补偿。
- **Decision**：移除成功才从待处理表中清理句柄；失败保留以供重试；句柄表设有容量上限兜底。
- **Consequences**：标记有重试与后续清理机会，不会静默泄漏。代价：需要容量上限防止极端情况下的内存增长。
- **Related**：[回执与状态表达](../design/ack-and-status.md)、`src/shepherd/gateway/feishu_adapter.py`
