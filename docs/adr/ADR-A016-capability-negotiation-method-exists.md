# ADR-A016: 回执钩子用「方法存在即启用」做平台能力协商

- **ID**：ADR-A016
- **Date**：2026-09-10
- **Status**：accepted
- **Context**：用户发出消息到 Agent 回复之间存在处理空窗，需要「已收到 / 已处理完」反馈。但平台能力差异大（有的支持表情标记，有的不支持，有的有原生输入指示）；若在核心维护平台能力清单，每接入一个平台都要改核心。
- **Decision**：适配器基类定义两个默认空实现（no-op）的状态钩子——`on_processing_start` / `on_processing_complete`；编排层按固定管线调用并吞掉钩子异常。**实现即启用，缺省即降级**，核心不维护能力清单。
- **Consequences**：新增平台零改动核心；不实现钩子的平台自然静默、无成本；反馈失败不会成为消息通路的新故障点。代价：平台支持什么需要读适配器实现才知道，没有集中声明。
- **Related**：[回执与状态表达](../design/ack-and-status.md)、[适配器契约](../contracts/adapter-contract.md)、`src/shepherd/gateway/adapter_base.py`
