# ADR-A003: Provider 适配器按模型差异化缓存策略

- **ID**：ADR-A003
- **Date**：2026-06-28
- **Status**：accepted
- **Context**：不同模型厂商的缓存机制差异极大（字节级前缀缓存 / 显式缓存锚点 / 缓存控制标记 / 无缓存），统一请求策略会白白丢掉成本优势。
- **Decision**：新增 Provider 适配器层，按模型特性组装请求并归一化用量与缓存字段；上下文装配保证系统提示前缀在会话内**冻结不变**；缓存命中率与节省成本对使用者可见。
- **Consequences**：长会话输入成本显著下降。代价：前缀必须绝对稳定——任何动态拼接（时间戳、按需加载的技能全文、工具定义变动）都会让缓存整体失效，这条约束反过来影响上下文设计的自由度。
- **Related**：[适配器契约](../contracts/adapter-contract.md)、`src/shepherd/providers/`、`src/shepherd/context/append_only.py`
