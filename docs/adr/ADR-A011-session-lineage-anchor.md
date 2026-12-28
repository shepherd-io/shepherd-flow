# ADR-A011: 会话血缘用锚点，封存带原因

- **ID**：ADR-A011
- **Date**：2026-09-06
- **Status**：accepted
- **Context**：上下文压缩、闲置超时、用户显式开新会话都会产生新会话。若只用父子链关联，中间任一环丢失即断链，无法回答「这条对话属于哪条线」。同时需要区分「被打断」与「用户主动重开」——前者应延续，后者应断开。
- **Decision**：每条血缘设 `root_session_id` 锚点，所有后代直接指向锚点（`parent_session_id` 仅作可选完整链）；封存记录 `end_reason`，由原因决定下次复用是**继承血缘**（超时/超预算）还是**新开血缘**（用户要求/业务切换/模型建议）。
- **Consequences**：血缘不怕断链；「延续」与「割裂」有明确语义。代价：需迁移回填存量会话，且业务绑定（需求 ↔ 会话，1:N）与血缘是两个正交维度，需要分别维护。
- **Related**：[会话、上下文与记忆](../design/session-and-memory.md)、`src/shepherd/migrations/016_session_lineage.sql`
