# ADR-A009: 流程模板从技能文档解析（而非硬编码）

- **ID**：ADR-A009
- **Date**：2026-07-12
- **Status**：accepted
- **Context**：最初的流程阶段定义硬编码在代码里，与技能文档中的流程说明形成双份维护——改一处忘一处，且模板不可读、不可审。
- **Decision**：流程阶段从技能文档中的结构化步骤**解析**得出；模板与文档同源；解析失败或模板缺失时，退化为「无阶段 Story」而不是报错中断。
- **Consequences**：编辑模板即编辑 Markdown，同源无二义，模板可读可审。代价：需要解析器与格式约定，格式错误会静默退化（需校验器补位）。
- **Related**：[流程引擎](../design/flow-engine.md)、`src/shepherd/process/template.py`、`src/shepherd/flow/templates.py`
