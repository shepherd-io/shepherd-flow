# ADR-A030: 业务线分析接入复盘 tick（自己的水位线 + 事件条数判据，不起第二个定时器）

- **ID**：ADR-A030
- **Date**：2026-10-12
- **Status**：accepted
- **Context**：上一条 ADR 的已知限制「分析器尚未挂定时器（调度接入待定）」正是本次要消除的最后一处断链 —— 批次 2 落了语料（`business_line_events.jsonl`）、批次 3a 落了分析器（归因 + 建议 + 验证 + 回写闸门），但**没有任何调用方**：有语料也不会自动跑分析，「统计改变下一次判断」这条链在**时间维度**上仍是死的。备选：(a) 给分析器单起一个 6h 定时器 / 协程 —— 否决：多一套排班 = 多一套漂移源，本仓已有「两套时钟漂移导致水位线冻死」的事故；(b) 复用复盘的到点判据（`decide_review`）顺带跑分析 —— 否决：复盘数**新会话**、分析数**语料事件**，两个口径合成一个判据会互相绑架（复盘攒够 3 条会话时语料可能一条都没有）；(c) 在既有复盘 tick 里加**一步**，判据与水位线各自独立 —— 采纳。
- **Decision**：
  1. **接入点是复盘 tick 的一步**（`gateway/learning_task.run_learning_loop` 的 Step 2.5，`CuratorReflector` 之后、发消息之前），**不新增**定时器 / 协程 / cron 条目。
  2. **判据独立**：`decide_business_line_analysis` 数的是「自上次分析以来的**事件条数**」（阈值 = `business_line.analyzer.min_samples`），**不复用** `decide_review`；**没有时间节流** —— 节流由复盘的 6h tick 天然提供，再立一个 interval 就是给同一个事实造第二套时钟。
  3. **水位线独立**：分析器用自己那一组行（`learning_events.event_type = business_line_analysis`），不读复盘时钟（`reflection_run`）；跳过与失败都**不推**水位线（那批事件留给后面的轮次）。
  4. **门控 + 旁路**：`analyzer_should_run`（默认牧羊人）为假 ⇒ 不读语料、不留痕（`not-applicable` ≠ `skipped`）；分析失败只留 `failed` 痕，绝不影响复盘主链路。
  5. **建议落点 = 复盘结论收件箱**（`review_insight_inbox`，`kind=suggestion`）：智能体读回上下文；**回写唯一入口仍是 `apply_suggestion(confirmed_by=…)`**，本步不碰定义文件（验证层的回滚建议也一并有了出口）。
- **Consequences**：闭环第一次**自己在时间上跑起来** —— 语料攒够阈值即出建议，且「跑了 / 没跑为什么 / 出没出建议 / 出错」四态可查（`learning_events` 那一行）可读（一行 `print`）。代价：复盘 tick 多一次**纯读**分析（不调模型、不改定义，任何失败即旁路）；分析失败时水位线不前进 ⇒ 下一轮重跑（收件箱按内容指纹去重，重复入队不打扰人）。已知限制：分析频率上限 = 复盘 tick 频率（默认 6h）；阈值与开关沿用 `business_line.analyzer.*`，**不新增配置项**。
- **Related**：[design/business-line.md](../design/business-line.md) §6.7 / §6.8 / §八、[design/learning-loop.md](../design/learning-loop.md) §6.1（复盘 tick）、`src/shepherd/gateway/business_line_task.py`、`src/shepherd/gateway/learning_task.py`
