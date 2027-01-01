# ADR-A089: 上下文压缩按「人类消息 + AI 文本结论」评估，工具消息不参与摘要

- **ID**：ADR-A089
- **Date**：2026-12-21
- **Status**：accepted（落地 `src/shepherd/context/compressor.py`（`_is_meaningful_message` / `tail_token_budget` / `tail_turn_count` / `_turns_to_text`）、`src/shepherd/context/builder.py`、`src/shepherd/core/loop.py`、`tests/test_in_loop_compression.py`；GitHub #333）
- **Context**：#333 暴露长工具 run 越过压缩阈值却从未压缩、最终上下文溢出硬退出的问题。修复时曾把工具回合当作「轮次」并计划把 `tool_use` / `tool_result` 的入参与结果正文一并送进摘要模型；但旧版压缩设计一直只把**人类消息与 AI 文本结论**作为摘要评估素材（`_turns_to_text` 只取 `text` block），工具消息正文在评估里没有太大意义，且塞入后会迅速吃满摘要输入预算。备选：(1) 继续把工具消息正文纳入摘要 —— 否决：摘要被长输出淹没，等于把压缩变成第二次原文复制；(2) 把 `protect_last_n` 解释为人类轮次并直接保护 20 个完整回合 —— 否决：实际会保护远超配置量的内容，长工具 run 仍压不动；(3) 按原始消息条数计数（含 tool_use/tool_result）—— 否决：工具消息占满名额，20 条可能只覆盖几个工具回合。
- **Decision**：
  1. **摘要与关联度评估只读 `text`**：`_turns_to_text()` 只取人类消息和 AI 的文本 block；`tool_use` 入参与 `tool_result` 正文不送摘要模型。
  2. **`protect_last_n` 只数「人类消息 + AI 文本结论」**：`_is_meaningful_message` 判定有效对话消息；工具消息不占保护条数。没有足够有效对话消息时退回按轮兜底，避免把整段工具 run 全部保护导致无法压缩。
  3. **压缩切分仍按整轮原子裁剪**：`split_message_turns` 按工具回合切分，只确保 `tool_call` / `tool_result` 成对不被拆散；它是裁剪单位，不是评估口径。
  4. **尾部 token 预算封顶**：保护窗口额外受 `2.5% × context_length`（10K–25K）预算约束；最后一条消息所在轮次永远保留。
  5. **摘要注入 system 提示**：多次压缩合并旧摘要，不追加到 messages；`context_overflow` 记为 `interrupt_reason` 而非 `completed`。
- **Consequences**：摘要不再被巨型工具输出撑爆，且评估口径回到人类意图与 AI 结论；长工具 run 能在进入溢出闸前压缩。代价：纯工具回合默认摘要信息很少（只保留工具轮次的结构与尾部窗口），工具过程细节依赖 messages 裁剪与 `turn_journal`；工具回合不占 `protect_last_n` 名额，因此保护量按有效对话消息计算，与旧版“每条消息都计数”的直觉不同。
- **Related**：[配置](../design/configuration.md) `context.compression`、`src/shepherd/context/compressor.py`、`src/shepherd/context/builder.py`、`src/shepherd/core/loop.py`、`tests/test_in_loop_compression.py`、GitHub #333、[ADR-A113](ADR-A113-in-turn-compression-action-ledger.md)（0.9.2 回合内动作账本）
- **补记（0.9.2 · [ADR-A113](ADR-A113-in-turn-compression-action-ledger.md)，交叉引用，不改本文件结论）**：本文件的「摘要只读 `text`、工具消息不参与摘要」继续**只适用于早期历史轮次**。当前用户回合里被裁掉的工具轮次**不靠文本摘要器**记录，改由确定性的**动作账本**逐条入账（tool name / 关键参数摘要 / ok-error-missing / 短结果摘要，脱敏、按 `tool_use_id` 去重保序），以独立区块注入 system 提示尾段，并由 checker 的 `in_turn_tool_accounting` 计数守恒校验；账本是动作元数据投影，不是把 `tool_use` 入参 / `tool_result` 正文送进摘要模型，本文件第 1 条的限制仍然成立。工具为主的历史轮次摘要信息少这条既有代价同样不变（覆盖缺口见 ADR-A113 后续评估）。
