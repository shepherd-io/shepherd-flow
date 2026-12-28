# ADR-A029: 确认闸门消费统计档（`track_level` → `confirmation_level` 改名落地）；清单归属迁移解禁

- **ID**：ADR-A029
- **Date**：2026-10-11
- **Status**：accepted
- **Context**：上一条 ADR 定了「统计补齐六步闭环 + 置信档驱动确认强度」，但首批只落了**统计的产生**（`learning/business_line_analyzer.py` 推导并回写出 `track_level`），**消费端缺位** —— `process/` 的确认闸门仍只看模板静态档位（`maturity: draft|beta|stable|mature`），`track_level` 无处被读 ⇒ 又一个「只写不读」的哑字段，正是本机制最初失效的形态（设计 §6.7 埋点纪律）。同时清单归属（`checklists`）缺口只出建议、回写被显式拒绝；命名上 `process/` 的 `maturity` 与统计语义的「成熟度」同名两义。
  备选：(a) 在闸门里直接读业务线 key —— 需要第二张「模板 ↔ 业务线」映射表（否决：第二份真相）；(b) 让分析器直接改模板档位 —— 越界（分析器不得改定义）；(c) 用**模板名 = 骨架流程技能名 = 业务线 `skeleton`** 作关联把手，闸门经解析器读取（采纳）。
- **Decision**：
  1. **静态档改名**：`process/` 的 `maturity` → `confirmation_level`（`draft|beta|stable|mature`），全仓同步（代码 / 模板 / 文档 / ADR / 测试），不留中间态；取值域单一真源收在 `process/confirmation.py`。
  2. **统计优先、静态兜底**：闸门按**模板名**（= 骨架名）解析业务线 `track_level`（低档 ⇒ 每次反问；高档 ⇒ 直通），命中即**覆盖**模板静态档；无统计 / 取值非法 ⇒ 回退静态档（逐字保持旧行为），统计缺位不得中断流程执行；共享同一骨架的多条业务线取**最保守**（一条低档即低档）。
  3. **解禁 `ownership` 回写**：清单归属迁移经**同一个** `apply_suggestion(confirmed_by=…)` 入口写回 `checklists`（清单名由同族既有清单做 host 词元替换推导；无线索则明确拒绝，不凭空命名），留痕复用 `business_line_trail.jsonl`；`rollback` 仍拒绝（人工动作）。
- **Consequences**：统计第一次**真正改变下一次判断** —— 改一条业务线的 `track_level`，同一条模板的确认行为随之变化（低档逐步反问 / 高档直通），且回退是自动降档（纠正率回升 ⇒ 降档）。代价：闸门多一次定义加载（按模板名记忆，逐步不重复）；模板静态档从「唯一依据」降为「兜底」，仍必须给出（无统计的部署行为逐字不变）。已知限制：分析器尚未挂定时器（调度接入待定），`track_level` 的刷新依赖编排智能体触发。
- **Related**：[design/business-line.md](../design/business-line.md) §6.6 / §七 / §八、[design/flow-engine.md](../design/flow-engine.md) §3.2 / §十一
- **后续**：本条「已知限制」中的「分析器尚未挂定时器（调度接入待定）」已由 2026-10-12 条目消除（分析器接入复盘 tick，`track_level` 的刷新不再依赖编排智能体手动触发）。
