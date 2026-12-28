# ADR-A059: 需求生命周期通知改卡片；底部备注进意图层；去重靠进程内 LRU

- **ID**：ADR-A059
- **Date**：2026-12-01
- **Status**：accepted（落地 [ack-and-status](../design/ack-and-status.md) §2.8.4）
- **Context**：创建 / 归档 / 恢复三条框架事件一直是 `post + md` 的整段四要素文本。
  状态变化是**结构化事实**（名称 / 编号 / 流程 / 状态 / 下一步 + 谁在何时做的），
  文本把它们埋进句子，人类要逐行读才知道发生了什么。用户裁定改为**飞书卡片 1.0**，
  正文只留事实、底部一行「操作人 · 操作时间」，并且**不放按钮**、不做 2.0。
  备选：① 继续用文本、只调文案（否决：形态本身就不承载结构）；② 直接做卡片 2.0
  （否决：小窗口通知优先全量客户端可见，2.0 需 7.20+ 且不支持 `note`）；
  ③ 在状态层直接拼卡片 JSON 并发出去（否决：会绕过「卡片知识只在飞书侧」的归属纪律，
  见 `tests/test_outbound_form_ownership.py`）；
  ④ 靠回复接口的 `uuid` 做幂等（暂缓：适配器要加可选参数，v1 先靠进程内窗口）。
- **Decision**：
  1. 底部备注是**平台无关的文本事实** ⇒ 进意图层 `RichForm.footer`；飞书侧
     `build_card(..., note=…)` 渲染成卡片 1.0 的 `note` 元素（空 ⇒ 结构逐字不变）。
  2. 事件意图由新模块 `gateway/story_card.py` 构造（**不含**任何卡片 JSON /
     形态名），状态层只交出意图，出站口由网关注入（`set_story_card_sink`）。
  3. 出口 `run_feishu._deliver_story_card` 负责落点（`card_topic` → `group_topic`
     话题锚点）、调用适配器的富形态入口、封组与留痕；**发不出去一律回落既有文本
     框架事件**（必达语义不变）。
  4. 幂等：进程内 LRU（键 `chat + story + event`，窗口 5 分钟，带锁），
     自动创建与工具创建同时触发时只发一条。
- **Consequences**：
  - 卡片**不经** `DeliveryEngine`（与审批卡同一条富形态旁路）⇒ 不落投递审计；
    排障靠 `[story-card] ok|fallback|dup skipped` 一行日志（已按此留痕）。
  - LRU 只在进程内：网关重启后 5 分钟窗口清空；跨进程/多网关不共享
    —— 通知是即时旁路，不是台账。要严格幂等仍需适配器的 `uuid` 参数（后续可加）。
  - 卡片新增两条语义配色（`info → blue` / `warning → orange`），不改既有配色表语义。
  - 范围外不动：审批卡三段式、CoT、归档闸门、`story_delete` / `story_flow` 文本事件。
- **Related**：[ack-and-status](../design/ack-and-status.md) §2.8.4 ·
  [gateway](../design/gateway.md)（出站分层）·
  `src/shepherd/message_form.py` · `src/shepherd/gateway/story_card.py` ·
  `src/shepherd/gateway/feishu_card.py` · `src/shepherd/gateway/run_feishu.py` ·
  `src/shepherd/gateway/status.py`
