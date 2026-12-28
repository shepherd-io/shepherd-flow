# ADR-A038: 会话作用域键改为 (profile, user, chat) 三维；空 profile fail-closed

- **ID**：ADR-A038
- **Date**：2026-11-25
- **Status**：accepted（其中 `session_bindings` 主键部分 **superseded by**
  「路由前移到建会话之前；粘性绑定主键补语境维度」）
- **Context**：飞书入口身份键从 `open_id` 改成跨应用统一 `uid` 后，所有智能体看到同一个
  `user_id`，而会话复用/粘性绑定只按 `user_id` 判定 ⇒ 新建的智能体会读到默认智能体
  （牧羊人）的会话。同一智能体下不同对话（群 vs 私聊）也因 SQL 没有 `chat_id` 而串号。
  备选方案：① 按 chat 分家粘性绑定（会把 chat 放进绑定主键，牺牲「跨渠道同一段对话」）；
  ② 回填旧 `session_bindings` 到默认 profile（等于把脏数据固化成合法的串号）。
- **Decision**：会话复用判据改为 `profile_id × user_id × chat_id` 三维同时相等；`sessions`
  补 `chat_id`（历史行保持空串，不回填）；`session_bindings` 主键改 `(profile_id, user_id)`，
  存量行全部作废（作废条数写日志）；**路由前的空 `profile_id` 一律 fail-closed**——不复用
  任何已有会话，只开新会话。
- **Consequences**：安全底线成立（空 profile 再也命中不了别人的会话）。代价三条：
  ① 空 profile 的入站每次开新会话 ⇒ 必须与「路由前移到建会话之前」同批上线，否则对话
  历史清零；② 粘性绑定仍不含 chat，群↔私聊共享一段对话（既有契约，产品取舍未变）；
  ③ 历史会话 `chat_id=''`，三维查询不会命中 ⇒ 上线后第一次对话会开新会话（一次性）。
- **Related**：[session-and-memory.md §2.1.1](../design/session-and-memory.md)、
  `src/shepherd/gateway/core.py`（`get_or_create` / `_db_find_active` / `_ensure_binding_table`）、
  `src/shepherd/migrations/027_session_scope.sql`、ADR-A039
