# ADR-A039: 路由前移到建会话之前；粘性绑定主键补语境维度（chat_type）

- **ID**：ADR-A039
- **Date**：2026-11-25
- **Status**：accepted
- **Context**：上一轮把会话作用域补成 `(profile, user, chat)` 三维后，留下了两条耦合的
  问题：① 会话仍在**路由之前**创建 ⇒ 空 `profile_id` 的入站每次启动留一条空壳会话，
  且一条消息路由给 N 个智能体时 N 个 profile **共用同一个会话 id**（各自的消息写进
  同一段对话）；② 粘性绑定主键是 `(profile_id, user_id)`，不含语境 ⇒ 同一个人在群聊
  与私聊里被粘成同一段对话（把群内容带进一对一私聊 = 隐私问题）。备选：绑定主键用
  `chat_id`（**否决**：同一个人的飞书 DM 与网页会话 `chat_id` 不同，进主键就杀掉
  「跨渠道同一段对话」这个绑定的唯一目的）；回填存量绑定（**否决**：缺维度，回填等于
  固化作废数据）。
- **Decision**：① `_run_processing_pipeline` **先路由再建会话**，按 profile 各建一段
  独立会话，收尾（落库 / 封存 / 刻印 / 审查）也按段跑；路由无结果 ⇒ **不建会话**。
  ② `session_bindings` 主键 = `(profile_id, user_id, chat_type)`（`chat_type` 是
  「跨通道稳定、跨语境不同」的那一维），`_bound_session` / `_bind_session` 带语境；
  存量绑定作废并记条数。
- **Consequences**：群 ↔ 私聊彻底分家（同一人、同一智能体）；一条入站 ⇒ N 段会话
  ⇒ 记忆闸门 / 审查每段各跑一次（成本按路由数线性）；`sessions.chat_id=''` 的历史行
  仍不会被三维查询命中 ⇒ 上线后每个老用户第一次说话新开一段会话（一次性，明确接受）。
- **Related**：[session-and-memory.md §2.1.1](../design/session-and-memory.md)、
  `src/shepherd/gateway/core.py`（`_run_processing_pipeline` / `_finalize_profile_session` /
  `_bound_session` / `_bind_session`）、`src/shepherd/migrations/028_binding_chat_type.sql`
