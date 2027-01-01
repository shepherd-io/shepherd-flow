# memory 检索与治理（0.8.2 · #534–#538 评估设计）

> **一句话**：五个 issue 指向同一道缝 —— 记忆**写得多、读得少**：常驻注入是配额固定的静态
> top-N，按需召回没有入口；写侧有三条「有实现、无调用方」的断头路（画像构建、冲突仲裁、
> shared 标志）。本设计不一次修完，而是把读路径与写路径**切成阶段**：0.8.2 只补「按需召回」
> 这一个最小面（`memory_search` 工具 + 注入块截断指针行）与一行真值修复（`update_evidence`
> 重置衰减钟）；其余留给 0.8.3（冲突/去重/forget、FTS5、`last_accessed` 语义）与 0.9.0
> （**P2**：压缩 / 过期 / 血缘）。
>
> **面向读者**：修改 `src/shepherd/memory_backend.py`、`src/shepherd/context/injector.py`、
> `src/shepherd/tools/`、`src/shepherd/core/loop.py`、`src/shepherd/memory/`、
> `src/shepherd/learning/conflict_detector.py` 的贡献者。
>
> **前置阅读**：[会话、上下文与记忆](session-and-memory.md)（§四 记忆系统 · §4.4 三层与衰减 ·
> §4.5 闸门）、[记忆写入通道](memory-write-channel.md)（§3.1 工具契约 · §5.1 注入上限与截断信号 ·
> §6 来源取值与冲突仲裁）、[工具系统](tool-system.md)（§5.2 动作级策略）、
> [学习审查：基于证据的改进决策](learning-review-evidence.md)（比较后六动作）。
>
> 状态：**已落地（0.8.2 · M1a–M1c）** —— 设计于 0.8.2 拍板并沉淀为本文；M1a
> （`memory_search` 工具）、M1b（注入块截断指针行）与 M1c（`update_evidence()` 重置
> `decay_started_at`）均已合入（落地记录见 §7.5）；零迁移 / 零新配置键 / 零新依赖。
> #534 P3 FTS5 / P4 per-turn prefetch、#535 排序变更、#536 去重 / 冲突仲裁 / `forget`、
> #537 与 #538 留给 0.8.3 / 0.9.0（§7.4）。测试清单见 §八，验收见 §九。

---

## 零、结论（TL;DR）

1. **0.8.2 是读路径补丁，不是记忆大版本**（§七）：纳入三件事 —— `memory_search` 工具
   （#534 M1）、注入块截断指针行（#534 P2）、`update_evidence()` 重置 `decay_started_at`
   （#536 一行真值修复）。**零迁移 / 零新配置键 / 零新依赖**。
2. **`memory_search` 是只读、窄面、调用者绑定的检索工具**（§2.2；0.8.3 起口径为
   「**记忆内容只读 + 使用计量写入**」，见 §2.3.3）：参数只有
   `query`（必填）/ `scope`（`own`|`shared`，缺省 `own`）/ `tier`（`any`|`short_term`|`decay`|
   `long_term`）/ `limit`（缺省 5、上限 20）；**没有** `agent_profile` 参数 —— 归属由装配闭包
   持有（与 `session_search` / `remember` 同一条归属锁定纪律）；不接受 SQL 面。
3. **共享读面只有一档语义**（§2.2.2）：`scope=own` 只查 `agent_profile = 调用者` 的 active 行
   （排除 `category='signal'` 的信号行）；`scope=shared` 只查
   `tier='long_term' AND is_shared=1 AND status='active'`（复用注入器共享长期段的同一过滤
   函数）。**跨 profile 检索** v1 不做（不新增 allow-list 配置键）——需要时按 `session_search`
   同形增补。
4. **读路径是两级：常驻注入 + 按需召回**（§2.1）。**per-turn prefetch 不做**：它要求每轮按
   query 检索 ⇒ 常驻块逐轮变化 ⇒ 击穿 Zone 2 稳定前缀的 prompt 缓存；将来若做，必须默认关、
   独立 token 预算、追加在稳定前缀之后（§2.5.2）。
5. **注入排序 0.8.2 不动**（#535 只定稿，§2.3）：`last_accessed` 当时的写手是**副作用读**
   （群聊感知注入的 `retrieve()`、curator 溢出扫描的 `retrieve()` 都会 touch）——把它抬成排序
   键等于把扫描噪声写进 prompt 前缀；query 相关性又需要 FTS5。⇒ 与 FTS5、写手清理一起在
   0.8.3 设计。**0.8.3 已落地（§2.3.3）**：`retrieve()` 不再 touch、`memory_search` 命中后
   显式计量写入、`MEMORY_ORDER_BY` 加 `COALESCE(last_accessed, updated_at)` 回退键。
6. **FTS5 不进 0.8.2**（§2.5.1）：active 表 500 行量级 `LIKE` 亚毫秒；而 FTS5 需要新 memory
   载体迁移文件 + `MEMORY_SCHEMA_MAX` 上调 + 首启基线测试 + **既有账本（停在 015）运行期不回跑
   迁移** ⇒ 还得在 `ImprintBackend._init_db()` 做幂等自愈建表/触发器。那是独立决策，不是
   patch 的内容。
7. **#537 的「两套 shared 表示」是命名冲突，不是双写**（§3.3）：`is_shared=1` 是跨 Agent
   共享的**长期记忆**标志（注入器读它、`extract_process` 写它）；`layer='shared'` 是**信号行**
   标记（`write_signal` 的 legacy 写入、`category='signal'`、由游标读模型投递，不进注入块）。
   定稿：`is_shared` 是唯一共享长期标志；`layer` 不作共享长期过滤条件。0.8.2 不改代码与数据。
8. **#537 的 `user_profiles` 休眠不定罪**（§3.2）：读路径每轮跑（`context/builder.py`），写路径
   `ProfileBuilder.build_or_update` / `ProfileCurator` 无生产调用方；表内若已有行，其 `layer`
   词表也不在读路径的 `layer IN ('shared','agent_facet')` 里。0.8.2 **不接线也不删**；
   「接线 vs 退役」留 0.8.3 独立设计。
9. **#536 的冲突闭环不进 0.8.2**（§3.4）：`ConflictDetector` / `ConflictResolver` /
   `ContradictionDetector` 零生产调用方；去重是精确字符串相等；工具面只有 `remember(add)`。
   0.8.2 只修 `update_evidence()` 不重置衰减钟（与 §4.4 的承诺相悖）。归一化去重 → 冲突仲裁 →
   supersede → `remember(action='forget')` 拆到 0.8.3（`forget` 在 `memory-write-channel.md`
   §3.1 已是承诺契约）。
10. **#538（P2）只出设计骨架、不进 0.8.2**（§3.5）：compaction / reflection / expiration /
    lineage 四项都需要 memory 载体迁移，最早 0.9.0；`MemoryGate(pattern_threshold=3)` 是存而
    不用的参数 —— compaction 若不用它，就删掉（不留假开关）。
11. **诚实边界**（§6.1）：`db_query` 的 `memory` 库白名单已含 `memories` 表 ⇒ 有 `db_query`
    的模型今天就能 SQL 读整张表。`memory_search` **不是**新的隔离边界，它补的是可发现性 +
    caller 绑定默认 + 有界输出；收紧 `db_query` 的 memory 面是另一张 issue。
12. **零新配置键的回退手段**（§6.3）：要临时关掉某个 profile 的 `memory_search`，用现有减法键
    `capabilities.disabled_tools: [memory_search]` 即可。

---

## 一、问题与现状基线

### 1.1 五个 issue，两条路径

| issue | 一句话 | 路径 | 0.8.2 建议 |
|---|---|---|---|
| #534 | 主 Agent 没有 `memory_search`，~90% active 记忆永不被注入 | 读 · 按需召回 | **部分进**（M1：工具 + 截断指针行） |
| #535 | 注入排序不看 query，`last_accessed` 写了不用于排序/衰减 | 读 · 常驻注入 | **不进**（只定稿，0.8.3） |
| #536 | `ConflictDetector` 零调用方、append-only、无 forget/edit | 写 · 冲突/工具面 | **最小进**（1 行：`update_evidence` 重置衰减钟） |
| #537 | `user_profiles` 零行；shared 两套表示 | 写 · 画像/shared | **不进**（只定稿） |
| #538 | 无 compaction / reflection / expiration / lineage（P2） | 写 · 整理 | **不进**（只出骨架，0.9.0 最早） |

### 1.2 现状基线（0.8.1，读代码可核对）

#### 读路径

- **常驻注入**：`context/injector.py::MemoryInjector.build_injection` 四段（短期 → 衰减 →
  共享长期 → 自有长期）。条数上限唯一真源 `config_loader.DEFAULT_CONFIG["memory"]["injection"]`：
  `short_term 3 / decay 3 / shared_long_term 5 / own_long_term 8`（群聊感知另有 `group_user 3 /
  group_agent 3`）。超限时该段块尾追加 `另有 N 条未注入`（`_format_tier_block`）。
- **注入排序**：`memory_backend.py::retrieve_by_tier` →
  `ORDER BY confidence DESC, evidence_count DESC, updated_at DESC`；共享长期段在注入器内自己
  拼 `ORDER BY confidence DESC, evidence_count DESC`。共享长期过滤
  `_shared_long_filter` → `tier='long_term' AND is_shared=1 AND status='active'`
  （给了 `user_id` 时再加 `AND (user_id = ? OR scope = 'agent')`）。
- **按需召回**：`core/loop.py::_build_registry` 的基座注册表**没有**记忆检索工具。现有的两个
  读工具是 `session_search`（读会话）与 `db_query`（白名单只读 SQL；`memory` 库白名单列了
  `memories, context_signals, profile_registry`）。
- **后端检索**：`ImprintBackend.search()` 是 `predicate LIKE ? OR object LIKE ?`（无 FTS；
  `memory_archive_fts` 只建在归档表上）。`retrieve()` 会 touch `last_accessed`；
  `retrieve_by_tier()` 不 touch。（0.8.3 已改：两者都不 touch，见 §2.3.3）
- **`last_accessed` 的写手带副作用**：`context/group_aware.py` 的群聊注入与
  `memory/curator.py::_archive_overflow` 都经 `retrieve()` 触发 touch —— 它是「被扫过」的记录，
  不只是「被用过」的记录。（0.8.3 已改：读路径不再 touch）

#### 写路径

- **闸门**（`memory/gate.py`）：重复 = `predicate` 与 `object` 字符串相等 ⇒
  `update_evidence()`；否则 `store()`。无冲突检测、无 supersede、无归一化。
  `extract_process` 会给流程记忆设 `is_shared=True`（tier 仍是 `short_term`）。
- **冲突/矛盾检测器**：`ConflictDetector` / `ConflictResolver` / `ContradictionDetector` 只在
  `learning/__init__.py` 导出与各自模块 docstring 里出现，**零生产调用方**。
  `backend.set_superseded_by` / `set_contradiction_flag` 也只有定义与 `Resolution.apply`。
- **画像**：`ProfileBuilder.build_or_update` / `ProfileCurator` 零调用方；
  `context/builder.py` 只构造 `ProfileBuilder` 调只读的 `get_profile_injection()`（该读方法
  不读 `_llm`，每轮只花两条 SQL）。
- **shared**：`backend.mark_shared()` 零调用方；`is_shared` 的唯一直接写手是
  `gate.extract_process`。
- **整理器**：`memory/curator.py::MemoryCurator.run_weekly`（cron 每周调用）做晋升/衰减/归档，
  **不写新行**（无压缩、无反思）。`learning/curator_reflector.py` 接在
  `gateway/learning_task.py`，产出**报告**，不写 `memories` 行。
- **表结构**：`memories` 有 `tier/decay_started_at/decay_stopped_at/confirmed_*/is_shared/
  challenged`（迁移 015）、`contradiction_flag/superseded_by`（012）、
  `target_agent/signal_type/layer/perceived_by`（013）、`last_accessed`（002）；**没有**
  `expires_at`，没有血缘列。

#### 脱敏复核数据（0.8.1 基线，单部署，仅计数与分布）

- active `memories` 524（`short_term` 468 / `long_term` 56 / `decay` 0）；`is_shared=1` **0**；
  `layer='shared'` 20（全部是 `category='signal'` 的信号行：active 6 + archived 14）；`contradiction_flag=1` 0；
  `superseded_by` 非空 0。
- `user_profiles` 18 行，`layer` 取值是 {identity, decision, communication, pm, expectation,
  open_source} —— **不在**读路径的 `'shared'` / `'agent_facet'` 两档里 ⇒ 画像是「有行但永不渲染」。
- `evidence_count`：510 条为 1，11 条为 2，3–5 各 1 条。`last_accessed` 非空 478。
- `object` 平均长度 ≈ 49 字符、最长 527。
- `memory_archive` 926（`capacity_overflow` 924 / `decay_bottom` 2）。
- `category` 分布：fact 316 / preference 120 / pattern 55 / lesson 27 / signal 6。

> 与 issue 数据的差异来自版本时间差：#533 已修「短期→衰减晋升先于衰减」（`curator.py::run_weekly`
> 的步骤 1/2 对调），`decay` 段要在下一次周整理后才有行；issue 里的 0 行是 v0.7.3 时点。

### 1.3 共同根因

1. **读侧**：注入是「配额固定的静态 top-N」—— 能看见多少由配额决定，能看见谁由与问题无关的
   排序决定；「另有 N 条未注入」之后没有入口，是一句 dead end。
2. **写侧**：三条「有实现、无调用方」的断头路（画像构建、冲突仲裁、shared 标志）让记忆只增
   不改：0 条 superseded、0 条 contradiction、0 条 is_shared。
3. **命名**：`layer='shared'` 与 `is_shared=1` 共用一个词但语义不同（信号行 vs 共享长期记忆）；
   按字面读会得「两套表示」的结论，其实两者各有一个读手，互不相通。

### 1.4 本设计的边界

- **不改**：三层记忆模型与衰减/晋升规则（#533 刚改完）、闸门的提取/置信度/规则筛、
  `remember` 现有 `add` 契约、审批体系、`session_search` / `db_query` 现有语义。
- **不新增**：迁移文件、配置键、依赖。
- **不触碰**：任何 `memory.db` 现有数据的回填与迁移。

---

## 二、读路径：常驻注入 + 按需召回

### 2.1 两级读模型（D1）

```
读路径
├─ 常驻注入（每轮 · query 无关 · 确定 · 稳定前缀）
│    四段 tier 块（条数上限） + 截断行「另有 N 条未注入 → 用 memory_search(query=…) 检索」
└─ 按需召回（回合内显式 · query 相关）
     memory_search(query, scope, tier, limit)          ← 0.8.2 新增（M1a）
```

- 常驻块的性质是**稳定**：与 prompt 前缀缓存共存 —— 同一会话、记忆集合不变时，注入块逐字节
  稳定（`context/builder.py` 把块追加进 `ctx.system_parts`，位于 Zone 2 稳定前缀）。
- 按需召回的性质是**相关**：模型拿问题里的关键词主动查；命中数有界、输出有界、一次会话想起
  来就一次成本。
- 二者**不混**：相关排序（query 相关性）**不进**常驻块（§2.3 / §2.5.2）。

### 2.2 `memory_search` 工具契约（#534 · D2–D7）

#### 2.2.1 参数与校验

| 参数 | 类型 | 缺省 | 约束 | 语义 |
|---|---|---|---|---|
| `query` | string | **必填** | 去空白后 1..200 字符；按空白切词 ≤ 8 个 | 多词 **AND**。0.9.0 M3 起先走 FTS5（`memories_fts MATCH`，每词加引号转义 + 前缀通配；命中面 `predicate` / `object` / `keywords`），并在同一条 SQL 里并上原有子串 `LIKE` 保底（`predicate` / `object`，ASCII 不区分大小写；`%` / `_` / `\` 按**字面**转义 `ESCAPE '\'`）；FTS 不可用/解析失败 ⇒ 整段回退纯 `LIKE`（§7.9） |
| `scope` | enum | `own` | `own` / `shared` | 见 §2.2.2 |
| `tier` | enum | `any` | `any` / `short_term` / `decay` / `long_term` | 仅 `scope=own` 生效；`scope=shared` 给非 `any`/`long_term` ⇒ **明确报错**（不静默忽略） |
| `limit` | int | `5` | 1..20 | 越界**明确报错**（不静默夹取 —— 与 `remember` 的 confidence 越界同纪律） |
| `source` | enum | `active` | `active` / `archive` | 0.9.0 M3：`active` 查 `memories`，`archive` 查 `memory_archive` 归档副本（`memory_archive_fts`）；**`archive` 只允许 `scope=own`**（给 `shared` ⇒ 明确报错），命中带 `original_id` / `archived_reason` / `archived_at`，不重新激活、不写 `last_accessed`（§7.9） |

- 不接受 SQL 文本 / 库路径 / 表名；查询由工具自己拼且全部占位符绑定（与 `session_search`
  同纪律）。
- `input_schema` 里**没有** `agent_profile`（归属闭包持有，模型不能扩权）。
- 非法参数一律「明确报错 + 可用取值」，不降级成「无过滤」。

#### 2.2.2 可见范围

| scope | WHERE（概念） | 为什么这样收 |
|---|---|---|
| `own`（缺省） | `status='active' AND agent_profile = <caller> AND category <> 'signal'`（再按 `tier` 可选收窄） | 与注入器对「自有经验」的收窄同口径（`agent_profile` 限定，覆盖 `scope='user'` 与 `scope='agent'` 两种行）；信号行不进召回 —— 它们由游标读模型投递 |
| `shared` | `status='active' AND tier='long_term' AND is_shared=1 AND category <> 'signal'` | 与注入器共享长期段**同一过滤函数**（`MemoryInjector._shared_long_filter(user_id=None)` 的既有分支）；刻意只看 `tier='long_term'`，与「共享长期」语义一致 |
| 跨 profile | **不做**（v1） | 没有 allow-list 配置键；需要时按 `session_search` 的 `capabilities.session_search_allow` 同形增补（默认最小、名单闭包持有） |

- `scope=shared` 是**故意的跨 profile 读**（与注入器一致）：`is_shared=1` 的行任何 profile 都该
  看得见。
- 两个 scope 都**排除** `category='signal'` 的信号行：`write_signal` 的行是广播信封不是可召回
  的知识；把 JSON 信封召回给模型是噪声。

#### 2.2.3 排序（与注入器同源）

- 排序键**与注入器当前排序一致**（单一真源，两处引用同一个常量）：0.8.3 起
  `memory_backend.MEMORY_ORDER_BY` =
  `confidence DESC, evidence_count DESC, COALESCE(last_accessed, updated_at) DESC, id DESC`
  （`id` 是确定性兜底）。`COALESCE(last_accessed, updated_at)` 是**回退键**：同 confidence、
  同 evidence_count 时才看「最近被显式用过」，从未被用过（NULL）就退回 `updated_at` ——
  置信度 / 证据数的优先级不变（§2.3.3）。
- 0.8.2 落地时该常量还是 `confidence DESC, evidence_count DESC, updated_at DESC, id DESC`；
  0.8.3 只改这一处常量 ⇒ `retrieve_by_tier`、注入器共享长期段、`memory_search` 与
  `retrieve()` 一起变（同源）。**排序不读 `now`**（没有任何 `datetime('now', …)` 参与排序）：
  同一记忆集合两次构建必须逐字节相等；query 相关性也不进这个键（FTS/BM25 只留给按需召回，
  §2.5.1）。
- `memory_search` 命中后会把命中行的 `last_accessed` 写成当前时间（使用计量，§2.3.3）——
  所以「同 confidence / 同 evidence_count」的命中在**下一次**调用里会按「刚被用过」的顺序排；
  这是一次性的顺序变化，不是每轮击穿（且不涉及 query 相关性）。
- 多词 AND 之后命中集通常只有几条，排序只影响「超过 limit 时截掉谁」——所以 `limit` 截断时
  必须明说「还有 N 条命中」。

#### 2.2.4 输出形状与裁剪（D6）

每条命中一行（紧凑、带 id 可引用），示意：

```
🔎 memory_search · query="deploy 目标" · scope=own · tier=any · 命中 3 条（另有 12 条命中未列出）
1. [own · long_term · fact · id=457 · profile=agent-x] deploy_target: 生产发布走蓝绿…（conf 0.91 · trust 0.50 · ev 2 · 2026-12-20）
   keywords: 蓝绿、发布 · entities: k8s-prod
2. [own · short_term · preference · id=512 · profile=agent-x] release_checklist: 先看…（conf 0.80 · trust 0.50 · ev 1 · 2026-12-27）
   keywords: - · entities: -
↳ 可收窄：换关键词 / scope=shared / 调小 limit
```

- 每条 `object` 截 **200 字符**并标「（已截断）」；单次总输出 ≤ **4,000 字符**（≈1K tokens）。
- 命中数 > `limit` ⇒ 明说「另有 N 条命中未列出」；**无命中** ⇒ 明确回「无命中 + 建议」
  （换关键词 / `scope=shared` / 去掉 tier），不返回空字符串冒充成功。
- 命中行带 `agent_profile`（`own` 恒为调用者；`shared` 时是拥有者，回答「谁写的」）。
- 每条字段：`id` / `predicate` / `object`（片段）/ `tier` / `category` / `confidence` /
  `trust_score` / `evidence_count` / `updated_at` / 所属 `agent_profile` / `is_shared`；
  0.9.0 M3 起第二行是 `keywords`（已确认关键词，空 = 未确认/未转正）与 `entities`
  （`memory_entity_links` 关联实体名，空列表写 `-`）。
- `source=archive` 的命中行方括号里改带 `archive` / `original_id=`，`（…）` 里改带
  `archived <时间> · reason=<archived_reason>`；首行多一段 ` · source=archive`。
  archive 副本（迁移 015 形状）没有 `keywords` / `trust_score` 列 ⇒ `keywords: -`、
  `trust_score` 取缺省 0.5，`entities` 按 `original_id` best-effort 查。

#### 2.2.5 注册、权限与策略声明

- 新模块 `src/shepherd/tools/memory_search.py`：`MEMORY_SEARCH_TOOL_DEF` +
  `create_memory_search_tool(backend_getter, agent_profile)`（与 `session_search` 同形）。
- 策略声明：`declare(tool="memory_search", sole={"risk": RISK_READ_ONLY, "summary_turn": True,
  "class": CLASS_READ}, conditional=True)` —— 只读 ⇒ 不触发审批；`conditional=True`（声明出现
  在进程级表是设计而非漂移，同 `session_search` / `remember`）。
- **注册点唯一**：`core/loop.py::_register_memory_search(registry, *, profile, allowlist)`，在
  `_apply_allowed_tools` 里紧跟 `_register_session_search` 调用（唯一同时拿得到「调用者归属」
  与「Profile 配置」的装配处）。没有归属（`profile` 空）⇒ 不装 + stderr 吭声；`allowed_tools`
  白名单未点名 ⇒ 不装（与 `session_search` 同一条）。
- **无新配置键**：每个 profile 默认拿到 `memory_search`（与 `session_search` 同理由 —— 查自己
  这件事每个成员都该有，收窄的是**范围**不是**有无**）。要切掉某 profile：现有减法键
  `capabilities.disabled_tools`。
- **后端 getter 不要抄第二份**：现在「按统一库路径出口 + 进程内按路径复用后端 + 失败打 stderr
  返回 `None`」的 getter 在 `tools/remember.py::default_backend_getter`。实现时把它抽成共享
  helper（例如 `tools/_memory_backend.py`）或两处 import 同一个函数 —— **禁止复制**（否则
  「两个工具各连各的库」）。
- 内核路径（`core/kernel.py::build_tool_registry`）不装（没有归属可绑）—— 与
  `remember` / `session_search` 同一已知限制，文档写明。

#### 2.2.6 为什么不是 `db_query`（诚实边界）

- 事实：`tools/db_query.py` 的白名单**含** `memory` 库，且 `memories` 表在列表中 ⇒ 有
  `db_query` 的模型今天就能 `SELECT` 整张表（包括别的 profile 的私有记忆）。
- 所以 `memory_search` **不是**新的隐私/隔离边界。它带来的是：模型可发现的自然入口（无 SQL）、
  caller 绑定默认、确定排序、有界输出、与注入块同源的过滤语义，以及「另有 N 条未注入」这条
  dead end 的**出口**。
- 要把「跨 profile 读」变成硬边界，需要另开 issue 收紧 `db_query` 的 memory 库面（例如对
  `memories` 走审批或移出白名单）——**不在本设计内**，列入未决（§10.2）。

### 2.3 注入排序与 `last_accessed` 写手（#535 · D8 / D9）

> 0.8.2 只定稿不动代码；**0.8.3（#535 M1）已落地，见 §2.3.3**。

#### 2.3.1 0.8.2 时的现状与根因

1. **`last_accessed` 被副作用读污染**：它只在 `retrieve()` 里 touch，而 `retrieve()` 的两个
   生产调用方是**群聊感知注入**（`context/group_aware.py`）与 **curator 溢出扫描**
   （`memory/curator.py::_archive_overflow`，按 user 取 101 条）—— 把它们当「使用过」写进排序，
   等于把「被扫过」的噪声写进 prompt 前缀。
2. **query 相关性进常驻块 = 击穿稳定前缀**：同一会话里每轮 query 不同 ⇒ 注入块每轮不同 ⇒
   prompt 缓存前缀失效，成本与「稳定前缀」的设计相悖（`context/builder.py` zone 划分）。
3. **`importance` 项在当前数据上没有区分度**：`evidence_count` 524 条里 510 条是 1；
   `log1p(evidence_count)` 近似常数。
4. **衰减用 `last_accessed` 是衰减语义变更**：#533 刚改完 curator 步序，一个 release 内再改
   衰减速率会让归因困难。

#### 2.3.2 0.8.2 的设计骨架（**已由 §2.3.3 落地取代**）

1. **先修写手，再谈排序**：`last_accessed` 只由「被显式使用」的路径更新（`memory_search` 命中、
   未来的 prefetch 命中、注入器不做）；把 `_archive_overflow` 的扫描改成不 touch 的只读查询
   （骨架里提的 `peek` / `retrieve(touch=False)` 两个选项最终都没用 —— 直接删掉 `retrieve()`
   的自动 touch 就够了，见 §2.3.3）。
2. **排序键**（候选）：`confidence DESC, evidence_count DESC, COALESCE(last_accessed, updated_at)
   DESC, id DESC` —— 仍把置信度放在第一序，`last_accessed` 只做回退键；query 相关性不进常驻块。
3. **相关性只用于按需召回**：`memory_search` 在 FTS5 落地后可换 `MATCH … ORDER BY bm25`，
   但常驻块不读 query。
4. **衰减用 `last_accessed`**：单独决策 + 灰度（会改变长期记忆量级）。

**不变量（0.8.2 就要钉住）**：同一会话、记忆集合不变时，连续两次 `build_injection` 逐字节
相等（保证前缀稳定）。

#### 2.3.3 落地（0.8.3 · #535 M1）

- **读路径去副作用**：`ImprintBackend.retrieve()` 删掉自动 `_touch_accessed` 的循环，**不保留
  隐式默认写入**（也没有 `touch=False` 开关）。两个生产调用方 —— `context/group_aware.py`
  的群聊感知注入（`_inject_for_user` / `_inject_agent_memory`）与
  `memory/curator.py::_archive_overflow` 的溢出扫描 —— 因此成为纯读。
  `retrieve_by_tier()` 与注入器共享长期段本来就是纯读。
- **唯一显式计量写手**：`memory_search` 命中后（有命中行时）调用
  `ImprintBackend.touch_accessed(ids)`：只 `UPDATE memories SET last_accessed =
  datetime('now','localtime') WHERE id IN (…)` —— `predicate` / `object` / `confidence` /
  `evidence_count` / `status` / `updated_at` 都不写，也**不重置衰减钟**。走自己的写连接
  （`_connect()`），与查询的 `mode=ro` 连接分开；`memory_search` 侧包成 best-effort
  （`_touch_hits`）：失败（含后端没有 `touch_accessed`）只打一条 stderr warning、召回结果
  照常返回；无命中不写。
- **排序键**：`MEMORY_ORDER_BY` = `confidence DESC, evidence_count DESC,
  COALESCE(last_accessed, updated_at) DESC, id DESC`。三处既有读者（`retrieve_by_tier`、
  注入器共享长期段、`memory_search`）与 `retrieve()` 都引用同一常量（`retrieve()` 原来的两条
  `ORDER BY` 是手抄的旧串，已收敛到常量）。不新增 confidence 下限过滤（避免空槽）。
- **常驻块不做 query 相关性、不读 `now`**：recency 只做回退键（不做加权分数）；同一会话、
  记忆集合不变时连续两次 `build_injection` 逐字节相等（`tests/test_injector_truncation.py`）。
- **衰减仍用 `decay_started_at`**：本轮不用 `last_accessed` 改衰减速率（该变更另设计 + 灰度）。
- **口径变更**：`memory_search` 从「连 `last_accessed` 都不 touch 的只读」改为
  「**记忆内容只读 + 使用计量写入**」—— 工具 `description` / policy 注释与 §6.1 的只读语义行、
  §8.1 第 8 条测试口径一并更新。风险档仍是 `RISK_READ_ONLY` / `CLASS_READ` /
  `summary_turn: True`：只读指**内容**只读，使用计量不是内容写、也不该挡掉汇总回合。
- **落地文件**：`src/shepherd/memory_backend.py`（排序常量 / `retrieve()` / `touch_accessed`）、
  `src/shepherd/tools/memory_search.py`（`_touch_hits` + handler 第 4 步 + description）、
  `tests/test_memory_search.py`、`tests/test_memory_backend.py`、
  `tests/test_injector_truncation.py`、`tests/test_context_intelligence.py`、
  `tests/test_memory_curator.py`。**无迁移 / 无新配置键 / 无新依赖**。

### 2.4 注入 token 预算（D10）

#### 2.4.1 现状

- **只有条数上限**（`memory.injection.*` 六个正整数键），没有 token 上限。
- `context/builder.py` 把记忆块追加进 `ctx.system_parts`，`build_snapshot(..., memory_block="")`
  显式传空串 —— 所以 `BudgetSnapshot.memory_tokens` 恒 0，记忆块**计入 `system_tokens`**。
  ⇒ 0.8.2 **不新增第二本账**（不把 memory 单列进预算快照；那会与 `system_tokens` 双算）。
- 实测：注入块 ≈ 1.7–2.6K tokens（占 17–24K prompt 基线 5–13%）；`object` 平均 49 字符、
  最长 527。

#### 2.4.2 0.8.2 的预算规则

- **控制面不变**：条数上限仍是唯一旋钮（`memory.injection.*`）；不新增 `max_tokens` 键。
- **确定性上界**：`Σ 条数上限 × 单条渲染长度`。四段 + 群聊两段最坏 25 条 × ≈(500 + 80) 字符
  ≈ 14.5K 字符 ⇒ `TokenBudget.estimate_tokens`（`len // 4` 口径）≈ 3.6K tokens；实测 1.7–2.6K。
- **测试守卫**：新增一条「最坏情形（条数上限 × 500 字符 object）注入块
  `TokenBudget.estimate_tokens` ≤ 4,000」的断言（与 `context/budget.py` 的同一口径，不另写
  估算器）。以后任何新增注入段 / 放宽单条长度，必须先过这道断言。
- **`memory_search` 输出预算**：单次 ≤ 4,000 字符（≈1K tokens）、`limit` ≤ 20 —— 属回合内成本，
  不进常驻前缀。
- **per-turn prefetch**：独立预算 ≤ 500 tokens、候选 ≤ 5 条、只落 Zone 3（§2.5.2）；
  0.9.0 M5 已落地，默认开、按 profile 可关（§7.12）。

### 2.5 按需召回的后续选项（不进 0.8.2）

#### 2.5.1 FTS5（#534 P3 `memories_fts`）

- 0.8.2 用 `LIKE`：活跃 500 行量级、归档 900 行量级，全表扫可忽略（`search()` 今天就是这么
  干的）。
- FTS5 的真实成本不在 SQL，在**载体迁移**：
  1. 新 memory 载体迁移文件（含 `-- carrier-db: memory` 头）+ 虚拟表 `memories_fts` +
     `ai/ad/au` 三个触发器（参照 `memory_archive_fts` 的 015 写法）；
  2. `migration_runner.MEMORY_SCHEMA_MAX`（当前 15）上调 + `tests/test_memory_db_first_start.py`
     的基线断言同步；
  3. **既有账本（`schema_version` 停在 015）运行期不回跑迁移** ⇒ 还得在
     `ImprintBackend._init_db()` 做幂等自愈（补虚拟表 + 触发器；先例：
     `memory_archive.archived_at`、`memory_cursors.last_read_id`）；
  4. fresh 与 ledger-015 两条路径各一组测试。
- 决定：作为独立设计（0.8.3+），与「归档表按需检索」一起做（`memory_archive_fts` 已有，
  但没有工具入口 —— `session-and-memory.md` §4.4「按需全文检索」的承诺至今没有兑现路径）。
- **0.9.0 M1 已落地**（见 §7.7）：迁移 `077_memory_fact_store.sql` + `_init_db()` 自愈。
  上面第 2 条的「`MEMORY_SCHEMA_MAX` 上调」按 076 的先例**不适用**——载体基线仍 15，
  生产账本停在 015 不回跑 016+，新形态一律由运行期自愈补齐。
- **0.9.0 M3 已落地**（见 §7.9）：`memory_search` 的 active 查询走 `memories_fts MATCH`
  （列过滤 `{predicate object keywords}`、词项引号转义 + 前缀通配、多词 AND），
  `source=archive` 走 `memory_archive_fts`（本节的「归档表按需检索入口」由此兑现）。
  默认 `unicode61` 分词没有子串语义 ⇒ SQL 里并上原 LIKE 保底、FTS 解析失败/缺表整段
  回退 LIKE（stderr 留痕）。

#### 2.5.2 per-turn prefetch（#534 P4）

- **0.8.2 不做**，0.8.3 也不默认做。三条理由：
  1. 击穿稳定前缀（每轮按 query 变）⇒ prompt 缓存成本；
  2. 每轮固定成本（FTS + rerank）与「按需一次」的成本模型相反；
  3. 与 `memory_search` 功能重叠 —— 模型自己会查。
- 若将来要做，硬约束先写死：配置键 `memory.prefetch.enabled` 默认 `false`；候选 ≤ 5 且与常驻
  块去重；独立 token 预算 ≤ 500；**追加在稳定前缀之后**（Zone 3），不夹进 Zone 2；写
  `last_accessed` 之前必须先定稿 §2.3.3 的写手语义（0.8.3 已定稿：只有 `memory_search` 的
  显式使用计量写；prefetch 若落地也归这一写手）。
- **0.9.0 M5 已落地**（见 §7.12）：默认改为 `enabled: true`（2026-12-31 拍板：先部分更新观察
  注入质量与成本，按 profile 可关）；其余硬约束原样生效 —— 候选 ≤ 5、与常驻块 / 同 session
  近 6 轮去重、整块 ≤ 500 tokens、只落 Zone 3、计量只对实际注入 id 调 `touch_accessed`。
  中文召回面依赖已确认 `keywords` 列与文本前缀（`unicode61` 整段成词），是否加 `LIKE` 保底见
  §10.2 第 8 项。

---

## 三、写路径：画像 / shared / 冲突 / 压缩

### 3.1 写路径全图与阶段边界

| 写通道 | 当前写手 | 0.8.2 | 0.8.3 候选 | 0.9.0 候选 |
|---|---|---|---|---|
| 闸门提取（短期） | `memory/gate.py` | 不变（`update_evidence` 重置衰减钟） | 归一化去重、冲突仲裁、supersede | — |
| 显式自有长期 | `tools/remember.py`（仅 `add`） | 不变 | `action="forget"` | — |
| 共享信号 | `tools/write_signal.py` | 不变 | — | — |
| 用户画像 | `ProfileBuilder`（无调用方） | 休眠（不接线不删） | 接线 or 退役（独立设计） | — |
| 共享长期标志 | `gate.extract_process` 设 `is_shared`；`mark_shared()` 无调用方 | 不变 | 删 or 接 `mark_shared` | — |
| 周期整理 | `memory/curator.py`（每周） | 不变 | — | compaction / expiration / lineage（#538） |
| 复盘报告 | `learning/curator_reflector.py`（只出报告） | 不变 | 不写记忆行（保持） | — |

### 3.2 #537 · `user_profiles` 零行与画像休眠（D11）

**现状（读代码可核对）**

- 读路径：`context/builder.py` 每轮构造 `ProfileBuilder(self._llm, self.backend)` 并调
  `get_profile_injection(user_id, agent_profile)`：查 `layer='shared'`（≤10 条）与
  `layer='agent_facet'`（且 `agent_profile` 匹配，≤5 条），两处都带 90 天新鲜度过滤，带
  `user_id`（无则整个块跳过）。
- 写路径：`ProfileBuilder.build_or_update(user_id, agent_profile)` —— 拉 `backend.export` →
  一次 LLM 归纳 → `INSERT INTO user_profiles (… layer='agent_facet' …)`；**生产零调用方**。
  `ProfileCurator.run`（共享层升级/降级）零调用方。
- 复核数据：表内 18 行，`layer` 是 {identity, decision, communication, pm, expectation,
  open_source} —— 读路径只认 `'shared'` / `'agent_facet'` ⇒ 即使有行也**永不渲染**。
- 附带的写侧缺陷（说明它从未真正跑过）：`build_or_update` 用裸 `INSERT`，而 002 迁移在
  `(user_id, layer, agent_profile, trait_key) WHERE layer='agent_facet'` 上有唯一索引 ⇒ 第二次
  写入同一 trait 会 `IntegrityError`，被 `except` 吞成一行 warning，函数**仍然返回** `written`
  （假成功）。

**目标**：要么画像真的被构建并注入，要么明确休眠 / 退役 —— 不允许「每轮查两张永远为空的表」
假装有画像。

**方案（0.8.2）**：**不改代码、不动数据、不加迁移**；本文定稿当前状态与判断；把「接线 vs 退役」
列为 0.8.3 的独立设计。若走接线，必须一次回答：周调度槽位（curator 内）、LLM 成本预算、trait
词表与现存 18 行词表如何对齐/迁移、用户手写行如何不被覆盖、默认关的灰度键
（`memory.profile.enabled: false`）、以及 upsert（`ON CONFLICT … DO UPDATE`）替代裸 `INSERT`。
若走退役，则删读路径 + 表（需迁移与 90 天观察期）。

**工作量**：0.8.2 = 0；接线条目 ≈ 1–2 人日 + 每用户每周一次 LLM 成本。

**风险**：接线会引入常驻 LLM 成本与「用户画像被机器改写」的信任风险；词表冲突若不迁移会写
出第三套 layer 取值。**0.8.2 结论：不进（仅定稿）。**

**0.8.3 落地（#537 M1，走接线）**：见 §7.6。

### 3.3 #537 · shared 是一词两义（D12）

| 名称 | 写手 | 读手 | 语义 | 复核数据 |
|---|---|---|---|---|
| `memories.is_shared=1` | `gate.extract_process` 设 `True`（`tier` 仍是 `short_term`）；`backend.mark_shared()` 无调用方 | 注入器共享长期段（`tier='long_term' AND is_shared=1 AND status='active'`）；本设计的 `memory_search(scope='shared')` | 跨 Agent 共享的**长期记忆**标志 | 0 行 |
| `memories.layer='shared'` | `backend.write_signal()`（信号写入） | 共享信号游标读模型（`context/builder.py::_inject_shared_signals` 的 legacy 读源） | **信号行**标记（`category='signal'`、`signal_type` 非空，object 是 JSON 信封） | 20 行（全是 `category='signal'`） |

**定稿**：

1. **`is_shared` 是共享长期的唯一标志**；`layer` 只作信号行标记，**不**作为共享长期过滤条件
   （不要把 `layer='shared'` 加进注入器或 `memory_search` 的过滤 —— 那会把 JSON 信封塞进
   记忆块）。
2. **`shared_long_term` 段当前 0 行是数据事实，不是过滤器 bug**：要进这一段必须同时
   `tier='long_term'` 且 `is_shared=1`；`extract_process` 写出的 `is_shared` 行仍是
   `short_term`，需经 7 天 → `decay` → 30 天 + `evidence_count≥5` + `confidence≥0.8` 的
   auto-stabilize 才到 `long_term`；而复核数据里 `evidence_count` 几乎全是 1。**不要改过滤器
   「修」它**。
3. **`mark_shared()` 是死辅助**（零调用方）：0.8.3 决定删或接；接的前提是先回答「谁有权把
   某条记忆标成跨 Agent 共享」（工作流/审批问题），不是一行接线。
4. **0.8.2 不改代码、不改数据、不加迁移**；加一条测试把语义钉住：`memory_search(scope='shared')`
   不返回 `category='signal'` 的行；`is_shared=1` 但 `tier='short_term'` 的行不出现在 shared
   结果里。

**工作量**：0.8.2 = 0。**风险**：低（纯定稿 + 测试）。**0.8.2 结论：不进（仅定稿）。**

**0.8.3 落地（#537 M1）**：`mark_shared()` 已删除（抽象 + 实装；零调用方）；
`_auto_stabilize` 的注释改为「`is_shared` = 流程来源共享标记，不是 ≥2 agent 验证」；
`is_shared` 单一标志与 `memory_search(scope='shared')` 过滤器**未改**；语义钉住测试见
`tests/test_memory_profile_wiring.py`。

### 3.4 #536 · 冲突 / 去重 / forget（D13）

#### 3.4.1 0.8.2：一行真值修复

`memory_backend.py::ImprintBackend.update_evidence` 目前只做
`evidence_count + 1, updated_at = now`。按 `session-and-memory.md` §4.4「衰减记忆……每次被新的
对话证据验证则重置衰减计时」，被 `update_evidence` 命中的行应同时把 `decay_started_at` 置为
当前时刻（与 `promote_tier` / `apply_decay` 同一时间格式）。旧库缺列（迁移前）⇒ no-op（与
`set_contradiction_flag` 同口径），不崩。

注意这一步会让 `_decay_short_term` / `_promote_short_to_decay` 的 7 天窗口从「最后一次被验证」
起算 —— 与设计一致；对现有行的最早一次行为变化发生在下一次周整理。

#### 3.4.2 0.8.3 实现（#536 M1 / M2 已落地）

归一化去重、闸门写入前的冲突仲裁、来源档位与 provenance 落库已经落地（M1）；
`remember(action='forget')` 与 `add` 的归一化替换已落地（M2，`tools/remember.py`）。实现要点：

1. **归一化只做保守三件**：`memory_backend.norm(s)` = `strip` + `casefold` + 空白折叠（`" ".join(s.split())`）。归一化**只用于比较**，不改写落库原文；不做标点/同义词归一。去重键与冲突键共用这一个函数（`memory_backend.py`）。
2. **闸门写入前比对**（`memory/gate.py::MemoryGate._write_candidate`）：一次 `list_active(scope='user', user_id=…)` 取该用户全部 active 行，在**内存**里按 `(norm(predicate), norm(object))` 比较（数百行规模，不建 norm 列、不加迁移）：
   - 两者都相等 ⇒ 重复 ⇒ `update_evidence_by_id(id)`（原文大小写 / 空白差异会让精确 UPDATE 打空，故按 id 命中）+ 重置 `decay_started_at`，不新增行；
   - `norm(predicate)` 相等、`norm(object)` 不同 ⇒ 冲突 ⇒ `ConflictDetector.detect(existing=…)` 判定 + `ConflictResolver.resolve` 裁决（置信度差 > 0.3 高者胜 ⇒ 新条来源档位更高 ⇒ 旧条来源档位更高 ⇒ 平票保留旧条并标矛盾）；
   - 同一批里先写进去的条目也进内存表，同批变体同样判重。
3. **仲裁范围限定同一 `agent_profile`**：跨 profile 的分歧只计数（`GateResult.cross_profile_conflicts`）+ 一行 warning，**不自动改**别人的记忆（报告交给 `ContradictionDetector`）。`search_by_predicate` 的两处重复定义已合并为一个（`predicate, user_id=None, agent_profile=None, limit=10`），收窄参数真的被用。
4. **落败条 `supersede` 不物理删除**：先落 winner 拿到 id，再处理 loser。新条胜 ⇒ 旧条 `status='archived'` + `superseded_by=新条 id`；旧条胜（含平票）⇒ 旧条保持 active、新条落库后归档 + `superseded_by=旧条 id`，平票时新条 `contradiction_flag=1`。`Resolution.apply` 对未落库的 winner / 未解析的 `loser_id` 直接抛 `ValueError`（禁止 `superseded_by=0` / `loser_id=-1`）。
5. **档位只增不减**：`ConflictResolver.SOURCE_RANK` = `stated 3 / agent 3 / observed 2 / inbound 2 / deduced 1 / process_execution 1 / curator 0`；未登记来源走 `source_rank()` ⇒ 一行 warning 后按 0（不再静默降级）。已知未登记项是审查智能体 `memory` 工具的 `source='review_agent'`（独立通道，按 0 + warning）。
6. **`GateResult` 新计数**：`conflicts` / `superseded` / `cross_profile_conflicts`（都写进 `[memory]` 那行 stderr 摘要），旧字段语义不变。
7. **`remember` 的 `forget` 与归一化替换（M2）**：`action='forget'` 按 `norm(predicate)` 归档调用者本 profile 的 active 记忆（`scope='agent'` 与 `scope='user'` 中归属该 profile 的行），**只归档不物理删除**、**幂等**（重复调用归档 0 条）、**不跨 profile**，返回归档条数与 id 列表；查找入口 `find_active_by_agent_predicate` 改成归一化比较（内存比对两 scope 的 active 行，`limit=None` 不截断）。`action='add'` 继续承担 edit —— 同一归一化键命中旧条就归档旧条 + 写新条，避免大小写 / 空白变体造成旧条未替换；不新增 `memory_edit`。`input_schema` 的 `action` enum 增 `forget`、`required` 改成 `["action","predicate"]`（`content` 由 handler 对 `add` 单独校验非空）；policy actions 同增 `forget`（安全写，不新增权限档，沿用 `capabilities.remember`）；工具描述与 locale 动作模板同步。

验证：`tests/test_memory_dedup_arbitration.py`（24 例：归一化、变体判重、原文不改写、衰减钟重置、三分支 status / `superseded_by` / `contradiction_flag` 精确断言、跨 profile 只报告、`SOURCE_RANK` 全表与写手覆盖、未知来源 warning、`apply` 的 id 护栏、`list_active` / `search_by_predicate` 收窄）、`tests/test_conflict_detection.py`（检测/裁决单测，含 0.8.3 契约变更两处）与 `tests/test_remember_forget.py`（forget 只归档不删除 / 归一化命中 / 跨 profile 隔离 / 幂等 / 返回 ids 与条数 / `add` 归一化替换 / schema enum 与 policy actions 同步）。

**工作量**：M1 ≈ 1 人日 + 测试；M2 ≈ 0.5 人日 + 测试。
**风险**：自动 supersede 有「吞掉旧记忆」的风险（尤其 source rank 有未登记值时）—— 已用归档保留可检索 / 可回滚，平票默认保留旧条并标矛盾。**0.8.2 结论：最小进（只做 §3.4.1 的一行）；0.8.3：M1 / M2 均已落地。**

### 3.5 #538 · compaction / reflection / expiration / lineage（P2，只出设计 · D14）

四项拆开、各自独立（不捆绑成大版本）；**四项都需要 memory 载体迁移 ⇒ 最早 0.9.0**，0.8.2 与
0.8.3 都不做。骨架：

1. **compaction（反思/压缩）**：`MemoryCurator.run_weekly` 末尾新增一步：把 `short_term` /
   `decay` 的观测按 `(agent_profile, scope, user_id, predicate 根段, category)` 聚类 ——
   **user 与 category 都是簇键的一部分**（user 隔离：`scope='user'` 下每个 `user_id` 独立成簇，
   pattern 的 `user_id` 恒为该簇真实值；category 命名空间：`fact` 与 `lesson` 同根各占一行）；
   簇 ≥ `memory.compaction.min_observations`（默认 3）条 ⇒ upsert **一条** `tier='long_term'`、
   `category='pattern'`、`source='curator'`、固定 `predicate` 命名空间
   `pattern.<category>.<root>` 的行，`evidence_count` 记簇大小，并把成员列表写入 lineage（§4）。
   幂等键 = `(agent_profile, scope, user_id, predicate)`（重复运行 upsert 同一条，不新增）。
   默认关的灰度键 `memory.compaction.enabled: false`。
   - 与闸门 LLM 自选的 `category='pattern'` 行（复核数据里 55 行，`source='stated'`）区分：
     compaction 产物带 `source='curator'` + 固定 predicate 前缀，**不覆盖**闸门行。
2. **reflection**：**不写记忆行**。`learning/curator_reflector.py` 继续只出报告（它的
   `store()` 从未被调用 —— 是设计不是缺陷）；把 LLM 反思直接写回记忆库风险高于收益。
3. **expiration**：`expires_at` 列（`NULL` = 永不）；谁设置：显式
   `remember(expires_at=…)` 与 curator 派生的短期条目；扫除在周整理里做，过期行走
   `archive_to_external(reason='expired')`（不物理删）；需要迁移 + `archived_reason` 枚举
   同步（`decay_bottom | capacity_overflow | manual | expired`）。
   **0.9.0 M7 已落地**：`memory/expiration.py::sweep_expired` 作 `run_weekly()` 第 0 步，
   `memory.expiration.enabled` 默认开、只处理显式 `expires_at` 的行（见 §7.13）。
4. **lineage**：`memory_links(child_id, parent_id, relation)` 表（或 `derived_from` JSON
   列）；supersede / expire / delete 级联 = 下游一并归档并标原因（`reason='parent_superseded'`），
   不物理删。
5. **清理假开关**：`MemoryGate(pattern_threshold=3)` 存而不用 —— compaction 若不用它，
   0.8.3 顺手删参数（不留「看起来能调」的旋钮）。**0.9.0 M6 已删除该参数与属性**；compaction
   的阈值走 `memory.compaction.min_observations`（见 §7.11）。

**工作量**：设计 ≈ 0.5 人日；实现 ≈ 3–5 人日 + 迁移 + 首启/自愈两路径测试。
**风险**：高（自动写长期行会被当作「已验证」记忆注入；聚类质量无 ground truth）⇒ 必须默认关
+ 灰度。**0.8.2 结论：不进（只出骨架）。**

---

## 四、逐项结论（现状 / 目标 / 方案 / 工作量 / 风险 / 是否进 0.8.2）

### 4.1 汇总

| issue | 结论 | 工作量（估算） | 风险 | 进 0.8.2？ |
|---|---|---|---|---|
| #534 | 新增 `memory_search` v1 + 注入块截断指针行 | 0.5–1 人日（≈1 新文件 + 注册 + 测试） | 低–中 | **部分进**（M1；FTS5 / prefetch 不进） |
| #535 | 排序不动；只定稿 + 钉稳定不变量 | 0.8.2 = 0（测试 0.1 人日） | 低 | **不进**（0.8.3 与 FTS5 / 写手清理同批） |
| #536 | 只修 `update_evidence` 重置衰减钟 | 0.8.2 = 0.1 人日；完整闭环 2–3 人日 | 写语义变更（中–高） | **最小进**（一行；闭环 0.8.3） |
| #537 | 定稿两套 shared 命名；`user_profiles` 休眠 | 0.8.2 = 0；接线/退役 1–2 人日 | 中（LLM 成本/覆盖风险） | **不进**（只定稿） |
| #538 | P2 只出设计骨架 | 设计 0.5；实现 3–5 人日 | 高 | **不进**（最早 0.9.0） |

### 4.2 #537（`user_profiles` + shared 两套表示）

- **现状**：读路径每轮跑、写路径无调用方；表内 18 行用读路径不认的 `layer` 词表；`is_shared=0`
  行、`layer='shared'` 20 行全是信号行；`mark_shared()` 零调用方。
- **目标**：shared 一名一义；画像要么真存在要么明确休眠；不误导后人去「修」没坏的东西。
- **方案**：定稿 `is_shared` = 共享长期唯一标志、`layer` = 信号行标记；`user_profiles` 0.8.2
  不接线不删，0.8.3 独立设计「接线 vs 退役」；加测试钉住 shared scope 不返回信号行。
- **工作量**：0.8.2 = 0（文档 + 1 测试）。
- **风险**：低（不动代码/数据）；不接线无风险。
- **是否进 0.8.2**：**否**。

### 4.3 #536（冲突检测 / 去重 / forget）

- **现状**：`ConflictDetector` / `ConflictResolver` / `ContradictionDetector` 零调用方；
  去重 = 精确字符串相等；`search_by_predicate` 有重复定义；`SOURCE_RANK` 漏登记
  (`agent`/`inbound`/`process_execution`)；`update_evidence` 不重置 `decay_started_at`；
  `remember` 只有 `add`。
- **目标**：写入前能比对（同 predicate 不同 object ⇒ 判定并留痕），能忘、能改；不丢历史。
- **方案**：0.8.2 只做 `update_evidence` 重置衰减钟（对齐 §4.4）；归一化、冲突仲裁、
  supersede、`forget` 的完整骨架见 §3.4.2，0.8.3 交付。
- **工作量**：0.8.2 = 0.1 人日；完整 = 2–3 人日。
- **风险**：中–高（自动 supersede 的「谁赢」规则若配错会吞记忆；source rank 有未登记值）。
- **是否进 0.8.2**：**是（最小：仅一行）**；冲突闭环 **否**。

### 4.4 #535（注入排序与 `last_accessed`）

- **现状**：`retrieve_by_tier` 排序只看 `confidence/evidence/updated_at`；`last_accessed` 只由
  `retrieve()` touch，而它的生产调用方含群聊注入与 curator 溢出扫描（副作用读）；无 FTS。
- **目标**：常驻块能体现「最近被用过的」；但不得击穿稳定前缀。
- **方案**：0.8.2 不动排序；0.8.3 先清理 `last_accessed` 写手（扫描不 touch），再把
  `COALESCE(last_accessed, updated_at)` 作为回退键；query 相关性只用于 `memory_search`。
- **工作量**：0.8.2 = 0；0.8.3 ≈ 0.5 人日 + 测试。
- **风险**：改排序 = 所有会话的注入块一次性变动（缓存一次性击穿）；用被污染的字段排序会让
  prompt 前缀带噪声。
- **是否进 0.8.2**：**否**（只定稿 + 稳定不变量测试）。**0.8.3 已落地**（§2.3.3）。

### 4.5 #534（按需召回 / FTS5 / prefetch）

- **现状**：注入是静态 top-N（配置 19 槽，实测常驻 11 条）；主 Agent 无记忆检索工具；
  `memory_archive_fts` 存在但无入口；`search()` 是 `LIKE`。
- **目标**：模型能对「另有 N 条未注入」追问；按需检索有界、可解释、不破坏稳定前缀。
- **方案**：0.8.2 上 `memory_search` v1（own/shared、LIKE、caller 绑定、只读）+ 注入块截断
  指针行；FTS5 与 per-turn prefetch 留 0.8.3+。
- **工作量**：0.5–1 人日（新工具 ~300 行 + 注册 ~40 行 + 测试 ~400 行）。
- **风险**：低–中（新只读工具，需要正确声明 policy 与 conditional；`db_query` 已能读全表 ⇒
  不产生新的隐私假设）。
- **是否进 0.8.2**：**部分进**（M1 进；P3 FTS5、P4 prefetch 不进）。

### 4.6 #538（compaction / reflection / expiration / lineage · P2）

- **现状**：curator 只搬 tier，不写新行；`pattern` 只由闸门 LLM 自选或流程完成写入；
  `pattern_threshold` 存而不用；无 `expires_at`、无血缘；归档 100% `capacity_overflow` /
  少量 `decay_bottom`。
- **目标**：把「压缩」从「丢最弱」换成「归纳成更强的一条」；短期操作事实能过期；取代能级联。
- **方案**：见 §3.5 骨架；需要 memory 载体迁移，**只出设计**。
- **工作量**：设计 0.5；实现 3–5 人日 + 迁移。
- **风险**：高（自动生成的长期记忆被当已验证事实；聚类质量）。
- **是否进 0.8.2**：**否**（P2，最早 0.9.0）。

---

## 五、迁移与旧库兼容

### 5.1 0.8.2：零迁移 / 零配置键 / 零依赖

- 不加迁移文件、不改 `memory.db` / `runtime.db` / `flow.db` 结构、不动
  `migration_runner.MEMORY_SCHEMA_MAX`、不新增配置键（`capabilities.*` 与
  `memory.*` 都不动）、不加依赖。
- 0.8.2 的 SQL 全部落在**已有列**上（§5.2），与注入器今天已有假设同级。

### 5.2 依赖的列与旧库假设

| 列 | 来源迁移 | 0.8.2 谁用 |
|---|---|---|
| `id / predicate / object / category / confidence / evidence_count / status / agent_profile / scope / created_at / updated_at / last_accessed` | 002 | `memory_search`、注入器、`update_evidence` |
| `contradiction_flag / superseded_by` | 012 | 不在 0.8.2 用 |
| `tier / decay_started_at / decay_stopped_at / confirmed_* / is_shared / challenged` | 015 | `memory_search`（`tier` / `is_shared`）、`update_evidence`（`decay_started_at`） |
| `target_agent / signal_type / layer / perceived_by` | 013 | `memory_search` 只用 `category <> 'signal'` 排除信号行 |

- **旧库兼容姿态**：memory 载体基线 = 015，新建库与账本停在 015 的既有库都有上表全部列 ⇒
  不需要额外兼容分支（与注入器 `SELECT … WHERE tier = ?` 同一条假设）。
- `update_evidence` 对 `decay_started_at` 做**列存在预检**（`PRAGMA table_info`）再写，缺列
  no-op —— 与 `set_contradiction_flag` / `set_superseded_by` 的既有写法同口径。
- 若某库缺表/缺列（非标准库）⇒ `memory_search` 捕获 `sqlite3.Error` 回明确错误（§6.3），不崩
  会话。

### 5.3 将来加 memory 载体迁移的清单（FTS5 / expires_at / lineage 共用）

1. 新迁移文件（下一个可用号），文件头 `-- carrier-db: memory`，含创建对象与触发器；
2. `migration_runner.MEMORY_SCHEMA_MAX` 上调 + `tests/test_memory_db_first_start.py` 的基线
   断言同步（新装库应恰好跑到新基线）；
3. **既有库（账本已过 015）运行期不回跑迁移** ⇒ 在 `ImprintBackend._init_db()` 写幂等自愈
   （补表/触发器/列；先例：`memory_archive.archived_at`、`memory_cursors.last_read_id`）；
   「迁移文件 = 新装契约」与「自愈 = 旧库补列」两处必须同步改（`014` 文件头已把这写成纪律）；
4. fresh + ledger-015 两条路径的测试；`check-docs.sh` 与 `docs/design/migration-baseline.md`
   的相关表述同步。

### 5.4 旧数据事实（0.8.2 不做自动回填）

- `is_shared=0` 全表：不把 `layer='shared'` 的 20 行「升格」成 `is_shared=1`（它们是信号行，
  升格就是把 JSON 信封塞进长期记忆块）。
- `user_profiles` 18 行：不删、不改 `layer`、不重写（属于用户的既有数据；接线前先设计迁移）。
- `contradiction_flag` / `superseded_by` 全为 0：不回填（历史无法判定谁该被取代）。

---

## 六、权限 · 预算 · 失败与回退

### 6.1 权限矩阵（`memory_search`）

| 面 | 规则 |
|---|---|
| 工具风险档 | `RISK_READ_ONLY` / `CLASS_READ` / `summary_turn: True` ⇒ 不触发审批 |
| 归属 | 装配闭包持有 `agent_profile`，**不进** `input_schema`；`profile` 空 ⇒ 不装 + stderr 吭声 |
| 默认可见性 | 每个 profile 都装（与 `session_search` 同理由）；可用 `capabilities.disabled_tools` 切掉；`allowed_tools` 白名单未点名则不装 |
| 跨 profile 读 | v1 不可（无参数、无 allow-list）；`scope=shared` 只读 `is_shared=1` 的共享长期行（设计上就是跨 profile 可见） |
| 与其他读工具的边界 | `db_query` 仍是「白名单库 + 任意只读 SQL」的通用面（`memory` 库含 `memories`）⇒ **不是**新边界；收紧它另开 issue（§10.2） |
| 只读语义 | **记忆内容只读 + 使用计量写入**（0.8.3 · #535 → §2.3.3）：查询连接 `mode=ro`，`predicate`/`object`/`confidence`/`evidence_count`/`status`/`updated_at` 一律不写；命中后只把命中行 `last_accessed` 交给后端 `touch_accessed(ids)`（独立写连接、best-effort、失败只记 warning、不影响召回结果） |

### 6.2 token 预算表

| 面 | 控制 | 0.8.2 上限 | 备注 |
|---|---|---|---|
| 常驻注入块 | 条数（`memory.injection.*`，唯一真源） | 最坏 ≤ 4,000 tokens（`estimate_tokens` 口径，测试断言） | 实测 ≈1.7–2.6K；`memory_tokens` 字段不另立账（计入 `system_tokens`） |
| `memory_search` 单次返回 | `limit` ≤ 20、每条 object ≤ 200 字符、总 ≤ 4,000 字符 | ≈ ≤1K tokens | 回合内成本，不进前缀 |
| 截断指针行 | 仅当 `hidden > 0` 出现，固定一句 | ≈ 15 tokens | 未截断时块字节不变 |
| 逐轮 prefetch（0.9.0 M5） | `memory.prefetch.enabled`（默认开）· `limit` · `max_tokens` · 单条 600 字符 | ≤ 500 tokens / ≤ 5 条 | 追加在 Zone 3；关 ⇒ 与 0.8.3 逐字节一致 |

### 6.3 失败语义与回退

| 情形 | 行为 |
|---|---|
| 后端未接线 / 建库失败 | handler 返回 `[memory_search] ❌ 后端不可用 · backend not initialized`（复用共享 getter 的 stderr 日志）；**不**返回「无命中」冒充成功 |
| 记忆库缺表/缺列/`sqlite3.Error` | 捕获 → 明确错误文案（「记忆库不可用或结构不匹配：…」）+ stderr 一行；不崩会话 |
| 参数非法（空 query / 超长 / 未知 scope·tier / limit 越界 / `scope=shared` + 非 any·long_term 的 tier） | 明确报错并列出可用取值；不静默降级成「无过滤」 |
| 无命中 | 明确「无命中」+ 建议（换关键词 / `scope=shared` / 去掉 tier） |
| `update_evidence` 缺列 | no-op（与 `set_contradiction_flag` 同口径） |
| 回退（发布后要撤） | 无迁移、无新配置键 ⇒ 回滚代码即可；热关某 profile：`capabilities.disabled_tools: [memory_search]`（现有减法键） |
| 隐藏字段的边界 | `memory_search` 不返回 `status='archived'` 行；归档表检索不在 v1（见 §10.2） |

### 6.4 可观测性

- 工具返回自带「命中数 / 另有 N 条 / 被裁剪」三个数（可被模型看见，也可被日志看到）。
- 注入块截断行沿用 `另有 N 条未注入`（精确值），只在 `hidden>0` 时出现。
- 无需新增指标表：`[injector] … short=?/? decay=?/? shared_long=?/? own_long=?/?` 的 stderr
  行已有（`build_injection` 末尾）；`memory_search` 成功/拒绝各打一行 stderr（与
  `remember` 同风格）。

---

## 七、0.8.2 推荐纳入范围与实现拆分

### 7.1 纳入 / 不纳入

**纳入（M1，读路径补丁）**

- **M1a** `memory_search` 工具 v1（§2.2；#534 M1）。
- **M1b** 注入块截断指针行（§2.4.2；#534 P2）。
- **M1c** `update_evidence()` 重置 `decay_started_at`（§3.4.1；#536 一行）。

**不纳入**

- #534 P3 FTS5、P4 per-turn prefetch（§2.5）；
- #535 排序变更（§2.3）；
- #536 归一化去重 / 冲突仲裁 / supersede / `remember(forget)`（§3.4.2）；
- #537 `user_profiles` 接线、`mark_shared` 删/接（§3.2 / §3.3）；
- #538 全部（§3.5）。

### 7.2 改动清单（文件级）

**M1a — `memory_search`**

- 新增 `src/shepherd/tools/memory_search.py`：
  - `MEMORY_SEARCH_TOOL_DEF`（`declare(... sole={read_only, summary_turn, class=read} conditional=True)`）；
  - `create_memory_search_tool(backend_getter, agent_profile)` → 闭包持有 `agent_profile`；
  - 参数校验（§2.2.1）、SQL 组装（§2.2.2 的 `own` / `shared` 两条 + 选 `shared` 时复用
    `MemoryInjector._shared_long_filter(None)` 的谓词）、排序常量（与注入器同源）、输出格式化
    + 裁剪（§2.2.4）。
- 改 `src/shepherd/core/loop.py`：
  - 新增 `_register_memory_search(registry, *, profile, allowlist)`（照 `_register_session_search`）；
  - `_apply_allowed_tools` 中紧跟 `_register_session_search` 调用一次；无归属 ⇒ 不装 + 打 stderr；
  - `memory_search` 的 `conditional=True` 声明由 `tool_policy.validate` 放行（与
    `session_search` 同一条例外）。
- 抽出共享后端 getter（`tools/remember.py::default_backend_getter` → 共享 helper 或两处 import
  同一函数）—— **不要复制第二份**。

**M1b — 截断指针行**

- 改 `src/shepherd/context/injector.py::_format_tier_block`：`hidden > 0` 时在
  `另有 {hidden} 条未注入` 之后**追加**一句 `→ 用 memory_search(query=…) 检索`。
  只追加不改旧句（`tests/test_injector_truncation.py` 的 substring 断言继续成立）；`hidden == 0`
  时块字节不变。

**M1c — `update_evidence` 重置衰减钟**

- 改 `src/shepherd/memory_backend.py::ImprintBackend.update_evidence`：`decay_started_at` 列存在
  时同时 `decay_started_at = datetime('now','localtime')`；缺列 no-op。

**文档**

- 本文件 `docs/design/memory-retrieval-governance.md`；
- `docs/README.md`：推荐阅读顺序追加一条 + 「文档 ↔ 代码映射」加一行（指向 `src/shepherd/tools/remember.py`、
  `src/shepherd/context/injector.py`、`src/shepherd/context/injection_config.py`、
  `src/shepherd/context/builder.py`、`src/shepherd/memory_backend.py`、
  `src/shepherd/memory/profile_builder.py`、`src/shepherd/memory/curator.py`、
  `src/shepherd/learning/conflict_detector.py`、`src/shepherd/core/loop.py`）；
- 实现 PR 时同步补一句到 `memory-write-channel.md` §5.1（截断信号 → 指针行）与
  `session-and-memory.md` §4.4（`update_evidence` 重置衰减钟）——**本 D0 不改它们**。

**测试（M1 同批）**

- 新增 `tests/test_memory_search.py`；扩展 `tests/test_injector_truncation.py`
  （指针行 + 稳定不变量 + 最坏 token 上界）与 `tests/test_memory_backend.py`
  （`update_evidence` 重置衰减钟）；镜像 `session_search` 的可见性/白名单用例到
  `memory_search`（`tests/test_tool_visibility.py`、`tests/test_tool_allowlist.py`）。
  完整清单见 §八。

### 7.3 实现时的同步点（漏一条就红）

1. **`tool_policy.validate`**：声明与 `input_schema` 同增同减；`conditional=True` 必须有，否则
   每轮一条声明漂移告警（`_build_registry` 被装配多次）。
2. **`tests/test_tool_visibility.py`**：`session_search` 一族的用例要镜像到 `memory_search`
   （默认可见、可被 `disabled_tools` 切掉、`allowed_tools` 未点名不装、无归属不装）。若开
   `SHEPHERD_VISIBILITY_SNAPSHOT` 对拍，需重新生成快照（新增可见工具是「只少不多」规则的硬失败）。
3. **`tests/test_tool_allowlist.py`**：默认可见面 = 全量 − 全 dangerous 的断言可能计数/名单变化。
4. **`tests/test_injector_truncation.py`**：既有 substring 断言保持；新增「指针行只在 hidden>0
   出现」与「未截断块字节不变」。
5. **`tests/test_memory_backend.py`**：`update_evidence` 新断言（`evidence_count` 仍 +1、
   `decay_started_at` 被置新、缺列 no-op）。
6. **`tests/test_memory_search.py`**（新）—— §八。

### 7.4 0.8.3 / 0.9.0 候选池（不在 0.8.2）

- **0.8.3**：归一化去重 + 冲突仲裁 + supersede（#536 闭环，§3.4.2）；`remember(action='forget')`；
  `last_accessed` 写手清理 + 排序回退键（#535，§2.3.3，**0.8.3 已落地**）；`search_by_predicate` 重复定义合并；
  `SOURCE_RANK` 补表 + 写手覆盖测试；FTS5（#534 P3，含归档表检索入口）；
  `user_profiles` 接线 vs 退役（#537，独立设计）；`mark_shared` 删/接。
- **0.9.0**：compaction / reflection 边界 / expiration / lineage（#538，§3.5）；per-turn prefetch
  （#534 P4，仅在通过缓存与成本评估后；**已落地 · 见 §7.12**）。

### 7.5 落地记录（0.8.2 · M1a–M1c，随实现 PR 补记）

- **M1a** `src/shepherd/tools/memory_search.py`（`MEMORY_SEARCH_TOOL_DEF_TEMPLATE` +
  `create_memory_search_tool`）；装配点 `core/loop.py::_register_memory_search`（在
  `_apply_tool_visibility` 里紧跟 `_register_session_search`）；共享后端 getter 抽到
  `src/shepherd/tools/_memory_backend.py`，`tools/remember.py::default_backend_getter`
  只是薄封装（同一份 `_BACKENDS_BY_PATH`，不复制第二份）；排序键为
  `memory_backend.MEMORY_ORDER_BY` 单一常量，`retrieve_by_tier`、注入器共享长期段与
  `memory_search` 三处引用同一常量。
- **M1b** `context/injector.py::_format_tier_block`：`hidden > 0` 时把指针句**追加在同一行**
  （`另有 N 条未注入 → 用 memory_search(query=…) 检索`），`hidden == 0` 块字节不变。
- **M1c** `memory_backend.py::ImprintBackend.update_evidence`：`decay_started_at` 列存在时
  同一 UPDATE 里重置为 `datetime('now','localtime')`；缺列 ⇒ 跳过该列，仍递增
  `evidence_count`，不崩。
- **零迁移 / 零新配置键 / 零新依赖**；回归路径 `capabilities.disabled_tools: ["memory_search"]`。
- 文档同步：`docs/README.md`（映射行补 `tools/memory_search.py`）、
  `memory-write-channel.md` §5.1（截断指针行）、`session-and-memory.md` §4.4
  （`update_evidence` 重置衰减钟）、`configuration-facts.md`（新增两文件 / 行号重生成）。

---

### 7.6 落地记录（0.8.3 · #537 M1 / #535 项一并落地）

- **迁移 076** `src/shepherd/migrations/076_user_profiles_origin.sql`：`user_profiles` 加
  `origin TEXT NOT NULL DEFAULT 'legacy'`（`builder` | `legacy` | `manual`）；纯加列、零回填、
  零新表；`carrier-db: memory` / `requires-table: user_profiles`（ADR-A044）。
  生产 `memory.db` 账本停在载体基线 015、运行期不回跑 016+ ⇒ 同列同默认由
  `memory_backend.py::ImprintBackend._init_db()` 按 `PRAGMA table_info(user_profiles)`
  幂等补列（两处同改，`tests/test_memory_profile_wiring.py` 钉住）。
- **构建接线** `memory/profile_builder.py`：`build_or_update(user_id, agent_profile)` 只读
  `memories` 的 `scope='user'` + 同 `user_id` + 同 `agent_profile` + active + 非 signal
  （经 `ImprintBackend.export(user_id, scope=…, agent_profile=…, exclude_category=…)`）；
  `agent_facet` 改成事务 upsert（`ON CONFLICT (user_id, layer, agent_profile, trait_key)
  WHERE layer='agent_facet' DO UPDATE … WHERE user_profiles.origin='builder'`），
  只更新 / 读取 `origin='builder'` 行；legacy / manual 行只读保留、不参与共识计数；
  LLM / DB 失败记 `last_error` + warning 并返回 `[]`（不再「假成功」）。
- **整理器** `ProfileCurator.run(user_id)`：同一 user 内 ≥2 个 builder 切面共识 → 升级
  shared（`agent_profile=NULL`、`origin='builder'`）；90 天不新鲜的 builder shared 且新鲜
  builder 切面 < 2 → 降级删除；全程 `user_id` 限定，不跨用户。
- **周调度** `memory/curator.py::MemoryCurator`：构造加 `llm_callable`（默认 `None` ⇒ 跳过）；
  `run_weekly()` 第 7 步 `_run_profile_stage(report)` 只处理「本周有变化」的
  (user_id, agent_profile)（比较记忆 `MAX(updated_at)` 与画像 `MAX(updated_at)`）；
  `memory.profile.enabled`（默认 **true**）/ `memory.profile.max_llm_calls`（默认 3，0 = 不调）
  每轮经 `config_loader` 读；画像失败只进 `report.profile_errors`，**不入** `report.errors`。
  `cron/scheduler.py::_run_curator` → `_curator_llm_callable()`（`LLM.from_merged_config`，
  无 profile / 构建失败 ⇒ `None` ⇒ 画像跳过，记忆整理照常）。
- **注入读路径** `context/builder.py` 位置 7：不再因 `llm_callable` 缺省跳过
  （`get_profile_injection` 只读 SQL）；`context/group_aware.py::_get_shared_profile` 保持
  只读该 user 的 `layer='shared'` 行。共享层 ≤10 + 切面 ≤5、90 天窗口、`user_id` 过滤逐字不变。
- **#535 同卡落地的 truth 修正**：删 `mark_shared()`（抽象 + 实装）；`MemoryRecord.is_shared`
  与 `_auto_stabilize` 的注释明确 `is_shared` 是流程来源共享标记；删未用的
  `AUTO_PROMOTE_MIN_AGENTS`。「shared 长期段 0 行是数据事实」的过滤器**未改**。
- **配置面**新增 2 键：`memory.profile.enabled`（bool，默认 true，live，agent）、
  `memory.profile.max_llm_calls`（int，min 0，默认 3，agent）；`configuration-facts.md`
  已重生成；`tests/test_schema_baseline.py` latest 75 → **76**。
- **既有数据**：18 行旧词表（`layer` 不在读路径词表内）不猜映射、不改写 ⇒ 默认
  `origin='legacy'`、读路径仍不渲染。
- 文档同步：`docs/design/session-and-memory.md` §4.8、`migration-baseline.md`（076 条目）。

---

### 7.7 落地记录（0.9.0 · M1 记忆载体 schema / FTS5 / 自愈）

> 对应 0.9.0 设计《记忆检索与 Fact Store》§一（数据模型）与《记忆生命周期（#538）》§一
> （共用契约）。**本卡只做 schema / 自愈 / FTS5**：不实现 `remember` 扩展、`fact_store`
> 工具、`memory_search` 走 FTS、prefetch、compaction / expiration / lineage 的业务逻辑。

- **迁移 077** `src/shepherd/migrations/077_memory_fact_store.sql`
  （`carrier-db: memory` / `requires-table: memories`，ADR-A044）：
  - `memories` 加 `keywords TEXT NOT NULL DEFAULT ''`、`trust_score REAL NOT NULL DEFAULT 0.5`、
    `expires_at TEXT`（纯 `ADD COLUMN`、零回填 —— 存量行天然等于默认值）；
  - 新表 `memory_entities` / `memory_entity_aliases` / `memory_entity_links` /
    `memory_links` / `memory_feedback` / `memory_keyword_candidates` + 索引
    （`idx_me_profile_norm` / `idx_mea_profile_norm` / `idx_mel_entity` / `idx_ml_parent` /
    `idx_mfb_memory` / `idx_mkc_term`）；
  - `memories_fts` FTS5 虚拟表（`predicate, object, keywords, category, agent_profile`，
    `content='memories'`）与 `memories_ai` / `memories_ad` / `memories_au` 三只同步触发器
    （参照 015 的 `memory_archive_fts` 写法，另补 `au`：改过的 predicate / object / keywords
    不留陈旧索引项；**0.9.3 起 `au` 限定列** `AFTER UPDATE OF predicate, object, keywords,
    category, agent_profile`，非索引列 UPDATE 不再重建 FTS，见 §7.15）；文件末尾
    `INSERT INTO memories_fts(memories_fts) VALUES ('rebuild')` 把老库存量行补进索引。
- **实体按 profile 隔离**（设计 §一的「实体表需带 profile 归属列」）：`memory_entities` /
  `memory_entity_aliases` 带 `agent_profile TEXT NOT NULL DEFAULT ''`，唯一键一律是复合键
  `(agent_profile, norm_name)` / `(agent_profile, norm_alias)`（设计的字面「`norm_name`
  全局 UNIQUE」会让两个 profile 的同名实体被合并成同一行 ⇒ 按该条的**意图**取复合唯一）。
- **运行期自愈** `memory_backend.py::ImprintBackend._ensure_memory_fact_store()`（由
  `_init_db()` 调用）：生产 `memory.db` 的账本停在载体基线 015、运行期不回跑 016+ ⇒ 新列按
  `PRAGMA table_info(memories)` 判列补齐、新表 / 索引 / 触发器 / 虚拟表 `IF NOT EXISTS`；
  **`rebuild` 只在 `memories_fts` 本次新建时执行**（老库里已有存量行；否则每次构造 backend
  都要扫一遍整张 `memories`）。DDL 文本与迁移 077 逐句一致：
  `memory_backend.MEMORY_FACT_STORE_COLUMNS` / `MEMORY_FACT_STORE_DDL` 是唯一副本，
  `tests/test_memory_fact_store_schema.py` 逐句比对两处（改一处要改两处）。
- **`MEMORY_SCHEMA_MAX` 保持 15（不上调）**：§2.5.1 第 2 条写的「上调 + 基线断言同步」是
  0.8.2 时的口径（当时 `migrations/` 里 016+ 还没有载体声明）；076 已给出正式先例 ——
  新 memory 载体迁移**不**上调脚本基线，改由 `_init_db()` 运行期自愈，`migrations/` 的新装
  路径由 077 文件本身体现（`bootstrap_memory_db` 仍只建到 015；`requires-table: memories`
  让别的载体上的整文件跳过）。
- **测试**：新增 `tests/test_memory_fact_store_schema.py`（迁移声明 / ledger-015 应用 /
  缺表跳过 / 载体错配跳过 / fresh 路径 / ledger-015 自愈 / 二次初始化幂等 / 触发器
  insert·update·delete + `integrity-check` / 旧字段读与旧调用兼容 / DDL 逐句一致）；
  `tests/test_memory_db_first_start.py` 同步（`REQUIRED_TABLES` 补新表；「016+ 建表」守卫
  排除 `carrier-db: memory` 的迁移；新装 vs 生产形状判据改为「新装独有的表必须有 memory
  载体写手」）；`tests/test_schema_baseline.py` latest 76 → **77**。
- **不改**：flow 契约（`docs/contracts/`）、权限档、`confidence` / `evidence_count` 原义、
  `MemoryRecord` / `MemoryBackend.store` 签名（M2 才扩，见 §7.8）、配置键（本卡无新增）、
  `migration_runner.MEMORY_SCHEMA_MAX`。
- 文档同步：`docs/design/session-and-memory.md` §4.9、`migration-baseline.md`（077 条目）。

### 7.9 落地记录（0.9.0 · M3 记忆检索：FTS5 召回 + 归档检索入口）

> 对应 0.9.0 设计《记忆检索与 Fact Store》§三（显式召回升级）。**本卡只做 `memory_search`**：
> 不实现 `fact_store` 工具 / prefetch / `remember` 扩展 / 任何新迁移。

- **active 查询走 FTS5**（`src/shepherd/tools/memory_search.py`）：
  - MATCH 表达式 = `build_fts_match_expression(terms, columns)` →
    `{predicate object keywords} : ("词1"* AND "词2"*)`：词项**加引号**（`"` 双写成 `""`）
    + **前缀通配**（`"deploy"*` 才能命中 `deploy_target` 这种更长的词元）+ 多词 **AND**；
    **列过滤**把 `category` / `agent_profile` 列排除在可命中面之外（否则查 profile 名
    会把整个 profile 的行都命中）。`keywords`（0.9.0 M2 起有值）因此可被召回。
  - SQL 形态：`WITH fts_hit AS MATERIALIZED (SELECT rowid AS id FROM memories_fts WHERE
    memories_fts MATCH ? AND rowid IN (SELECT id FROM memories WHERE <scope 过滤>))` +
    外层 `WHERE <scope 过滤> AND (memories.id IN (SELECT id FROM fts_hit) OR (<原 LIKE 各项>))`。
    **先按 profile / scope / status / category≠signal 收窄，再 MATCH**（`rowid IN` 子查询），
    禁止跨 profile。
  - **为什么并上 LIKE 保底**：M1 的 `memories_fts` 用默认 `unicode61` 分词（CJK 整段成一个
    词元、没有子串语义；`%` / `_` 等纯符号词元化为零 token）⇒ 只走 FTS 会丢
    `预发`（`先看预发` 的词元中段）、`mydeployment`（`deploy` 的词元中段）这类 0.8.x
    命中的行。SQL 取「FTS 命中 ∪ 原 LIKE 命中」，**子串 / ASCII 大小写 / `%` `_` `\` 字面
    逐条与 0.8.x 一致**（`tests/test_memory_search_fts.py::test_fts_path_matches_like_path_on_the_same_corpus`
    用同一实现的 `use_fts=False` 纯 LIKE 基线逐查询对拍）。
  - **回退留痕**：`_fetch_sync(..., fts_check=(虚表名, 表达式))` 先在同一只读连接上跑
    `SELECT 1 … MATCH ? LIMIT 1` 预检 —— FTS 表缺失 / 无 fts5 模块 / 表达式解析失败在预检
    处**确定性**抛 `FtsUnavailable`（主查询的 `OR` 会短路把 FTS 错误吞成「无命中」，不能等它），
    调用方整段去掉 FTS 分支跑纯 LIKE，并在 stderr 打
    `[memory-search] ⚠️ FTS 查询失败，回退现有 LIKE: …`。真正的库结构错误（缺表 / 缺列）
    仍由外层报「记忆库不可用或结构不匹配」。
- **`source` 参数**（`active` 缺省 | `archive`）：`archive` 查 `memory_archive` +
  `memory_archive_fts`（列过滤 `{predicate object}` —— 归档副本没有 `keywords` 列），
  过滤 `agent_profile = <caller> AND category <> 'signal'`（+ 可选 `tier`），
  **只允许 `scope=own`**（`scope=shared` ⇒ 明确报错）；排序键 `ARCHIVE_ORDER_BY`
  （`confidence DESC, evidence_count DESC, archived_at DESC, id DESC`，归档表没有
  `updated_at` / `last_accessed`）；命中行带 `original_id` / `archived_reason` / `archived_at`；
  只读不改任何列（**不重新激活**），且**绝不调用 `touch_accessed`**。
- **输出新字段**：`trust_score`（`memories.trust_score`，archive 缺省 0.5）；第二行
  `keywords`（`memories.keywords` 空格分隔 → 列表，空写 `-`）与 `entities`
  （`memory_entity_links ⋈ memory_entities.canonical_name`，按 `ORDER BY canonical_name`；
  archive 命中按 `original_id` 查；实体表缺失/损坏只打 warning、`entities` 置空，不让召回失败）。
  `object` 200 字符截断标记、4000 字符总预算、「另有 N 条命中未列出」全部不变。
- **使用计量**：仅 `source=active` 命中后 `_touch_hits` → `touch_accessed`（best-effort）；
  `source=archive` 走独立分支，不调用。
- **工具定义同步**：`input_schema` 增 `source`（enum / default），description 增
  `SOURCE:` 段并改写 `QUERY:` / `OUTPUT:` / `USAGE METERING:`；`agent_profile` 仍不在 schema。
- **测试**：新增 `tests/test_memory_search_fts.py`（25 例）：MATCH 表达式（引号转义 / 列过滤 /
  多词 AND / archive 列集）、keywords 可召回（多词 AND 跨 predicate+keywords）、FTS 列过滤不命中
  profile/category、FTS↔LIKE 逐查询对拍、特殊字符字面、profile/scope/status/signal 先收窄、
  FTS 缺表 / 解析失败回退 + stderr 留痕、库结构错误仍报错、archive（provenance / 只 own /
  shared 拒绝 / tier+signal 过滤 / token+子串 / FTS 回退 / 不写计量不重新激活 / 预算与 limit）、
  trust/keywords/entities 渲染与空值、实体表缺失只 warning、schema 与 description 同步。
- **不改**：M1 迁移 `077_memory_fact_store.sql`、`MEMORY_SCHEMA_MAX` / 迁移基线、flow 契约、
  权限档（仍 `read_only` + `conditional`）、配置键（无新增）、`MemoryBackend` 接口。

---

### 7.8 落地记录（0.9.0 · M2 `remember` 扩展 + 刻印关键词双通道）

> 对应 0.9.0 设计《记忆检索与 Fact Store》§一·「事实关键词双通道」与《记忆生命周期（#538）》
> §一（`expires_at`）。**复用 M1 已合入的 077 schema / 自愈**：本卡**不新增迁移、不改 077**。
> 不做：复述型候选识别提示词、事实召回 prefetch、`memory_search` 走 FTS、compaction / expiration 调度。

- **配置键**（`DEFAULT_CONFIG['memory']['keywords']` 是唯一真源，`memory_backend.keyword_policy_defaults()`
  读它，`MemoryGate.__init__` / `from_profile_config` 与 `remember` 工具都从这里取默认，不在别处重复字面量）：
  - `memory.keywords.auto_promote_after`（int，min 1，默认 **2**，`reload="startup"`，agent）——
    候选词被刻印看到多少次才转正；
  - `memory.keywords.max`（int，min 1，默认 **12**，`reload="live"`，agent）—— 单条记忆已确认关键词上限
    （显式 hard cap 与自动转正共用）。`configuration-facts.md` 已重生成。
- **`remember` 扩展**（`tools/remember.py`，纯 additive：旧 4 键 `action/predicate/content/confidence`
  与旧调用行为逐字不变，`input_schema` 仍不含 `agent_profile`）：
  - `keywords: list[str]` —— 1–12 个（上限取 `memory.keywords.max`）、单个 ≤64 字符（`KEYWORD_MAX_CHARS`）、
    不得含空白；空白折叠 + 按 `norm` 去重（大小写不敏感、保留首次形态）；**立即确认**，不等刻印阈值；
  - `entities: list[str]` —— 1–12 个（`ENTITY_MAX_COUNT`）、单个 ≤100 字符（`ENTITY_MAX_CHARS`），
    写入 `memory_entities` + `memory_entity_links`（`relation='about'`），实体按 `agent_profile` 隔离；
  - `expires_at` —— ISO-8601（带时区或按本地时间解释），必须**晚于当前时间**；落库归一化为本地
    `"%Y-%m-%d %H:%M:%S"`，`None` = 永不过期；
  - 三类新参数任一非法 ⇒ 整条写入**直接拒绝**（返回 `❌ ... 非法`、不落库、不静默丢弃/夹取）。
- **替换边**：`add` 归档同键旧条时写 `memory_links(child=新, parent=旧, relation='supersedes')`
  （防自环 / 防成环 / 非法 relation 拒绝 / 幂等）；旧条 `status='archived'`，
  **不写 `superseded_by`**（`supersedes` 只走关系表）；`forget` 语义与返回文案不变、不写边。
- **后端**（`memory_backend.py`）：
  - `MemoryRecord` 增 `keywords=""` / `trust_score=0.5` / `expires_at=None` 默认值 ⇒ 旧 3 字段构造照常；
    `store()` 的 INSERT 扩到 22 列；`_row_to_record` 读新列并对缺列老库兜底；
  - 基类新增两个**非抽象**方法（旧后端无需改）：`record_keyword_candidates(...)`、
    `confirm_explicit_keywords(...)`（默认 `NotImplementedError`）；
  - `record_keyword_candidates`：候选 upsert 进 `memory_keyword_candidates`（按 `norm` 累计 `seen_count`，
    `source='imprint'`）→ `seen_count >= auto_promote_after` 者按首次出现顺序合并进 `memories.keywords`
    （`max` 封顶，已存在的词补标 `promoted=1`，**超上限的词留在观察层 `promoted=0`**，不丢）；
  - `confirm_explicit_keywords(add=, remove=)`：立刻重写 `memories.keywords`，候选行标
    `source='explicit'`；`add` 置 `promoted=1`、`remove` 置 `promoted=0`（行保留、`seen_count` 不归零）；
    超 `max` 的 add 进返回值 `rejected`，不静默丢；
  - **显式优先（显式删除 sticky）**：自动转正只作用于 `source='imprint'` 的候选行 ——
    `source='explicit'` 的行（显式 add 的行、以及显式 remove 后留下的 `promoted=0` 行）此后被刻印
    再看到时**只累加 `seen_count`**（`source` 仍保持 `explicit`），`promoted` 与 `memories.keywords`
    一律不动 ⇒ 显式删除不会被刻印「加回来」，只有智能体再次显式 `add` 才恢复；
  - 辅助：`validate_keywords` / `validate_entities` / `normalize_expires_at` / `normalize_keywords`；
  - **未转正候选不进 FTS**、也进不了检索（`memories_fts` 只索引 `memories` 行，转正 → `memories_au`
    触发器同步；显式确认经同一条 UPDATE 路径进索引）。
- **刻印双通道**（`memory/gate.py`）：`GATE_SYSTEM_PROMPT` 增可选第 5 段
  `predicate | object | category | confidence | keywords`（2–6 个逗号分隔词，明确「不要重复 object 的原话」）；
  `parse_keywords_segment()` 兼容中英文逗号、按 `norm` 去重、坏词丢弃、上限 `GATE_KEYWORDS_MAX=6`；
  **不新增任何 LLM 调用**（第 5 段搭现有刻印提取的同一轮输出）；`len(parts) >= 4` 照旧、有第 5 段才解析，
  **旧 4 段输出 `keywords=[]`、零回归**。候选累加挂在三条落点：新写、重复命中（`update_evidence_by_id` 之后）、
  冲突归档后写入；`GateResult` 增 `keyword_candidates` / `keywords_promoted` 计数，日志行追加
  `关键词观测 N（转正 M）`。`memory.keywords.*` 在 `__init__` 时读一次（网关导入期快照）。
- **测试**：新增 `tests/test_memory_keywords_dual_channel.py`（58 例：旧 4 段解析不回归 / 第 5 段解析与上限 /
  首见留观察层且不进 FTS / 重复转正且只转正一次 / `seen_count` 与 `evidence_count` 互不串台 /
  阈值与上限可配置 / 超限留观察层 / 显式立即生效·可删·可补·去重 / **显式删除 sticky（刻印反复观测不自动转正、
  再次显式 add 立即恢复、同条记忆的 imprint 旁支照旧转正）** / 12 个词可收 / 非法 keywords·entities·
  `expires_at` 拒绝且不落库 / `expires_at` 归一化落库 / 旧调用默认值 / `supersedes` 边与 `forget` 不变 /
  实体 profile 隔离 / `memory_links` 防环幂等 / 配置键与 schema 声明）；
  `tests/test_remember_wiring.py` 的 props 断言同步为新 7 键（标注 additive）。
- **不改**：迁移 077 与自愈 DDL（消费 M1 已合入 schema）、`confidence` / `evidence_count` 原义、
  flow 契约、权限档、locale（remember 工具无本地化描述键，无新增 action）。

### 7.10 落地记录（0.9.0 · M4 `fact_store` 工具 + 事实反馈）

> 对应 0.9.0 设计《记忆检索与 Fact Store》§二（工具面 / 动作 / 可见性）与
> 《2026-12-30 0.9.0 开发规划》M4。**本卡只做 `fact_store` 工具 + `record_feedback`**：
> 不做 prefetch，不再改迁移（消费 M1 的 077 形状）。

- **新工具** `src/shepherd/tools/fact_store.py` —— caller-bound、**按 Profile 装配**
  （policy `conditional=True`；`core/loop.py::_register_fact_store` 懒 import + 注册，
  与 `session_search` / `memory_search` 同一条；无归属 / 白名单没点名 ⇒ 不装）。
  `agent_profile` 不进 `input_schema`；`add / update / forget` 委托 `remember` 的
  **同一个 handler**（不复制 SQL；`forget` 只归档不物理删除）。
- **动作面**（10 个，一次定稿）：
  - 只读（`mode=ro` 连接、**零写入**、`read_only` / `summary_turn: true` / `class=read`）：
    `search`（复用 `memory_search` 的 `parse_search_args` + `fetch_search_hits` +
    `format_hits`，只换 `TOOL_ICONS` 图标 `🧠` 与报错前缀）、`probe`（实体规范名 / 别名
    `norm` 精确匹配，不做模糊；按 `trust_score → confidence → updated_at → id` 排）、
    `related`（当前行 + `memory_links` 1 层 parents/children + 同实体其他可见 active facts）、
    `history`（当前行 + 本 profile `memory_archive` 同 `original_id` 副本 + lineage 边；
    v1 无字段级 diff；行被 `archive_to_external` 移走后仅凭归档副本也能查）、
    `entities`（本 profile 实体列表 + alias / fact 计数）。
  - 安全写（`safe_write` / `summary_turn: false` / `class=execute`，**不新增权限档**）：
    `feedback`、`keywords`、`add`、`update`、`forget`。
- **可见性**：本 profile own（`agent_profile = caller`）+ `is_shared=1 AND tier='long_term'`
  的 shared；一律排除 `category='signal'`；shared 要显式 `scope=shared`。archive 副本只本 profile。
- **`record_feedback`**（`memory_backend.py::ImprintBackend`）：同一事务
  `INSERT memory_feedback` + `UPDATE memories.trust_score`；步长 `FEEDBACK_TRUST_STEP = 0.1`
  （±，clamp `[0,1]`、四舍五入 6 位）；归属锁 `agent_profile = actor_profile AND
  status='active' AND category <> 'signal'`（不匹配 ⇒ `None`，工具明确报错）；
  `confidence` / `evidence_count` / `status` / `updated_at` **不动**。
- **`keywords`**：`validate_keywords(max_keywords=memory.keywords.max)` 先校验（非法 / 超限
  拒绝或进 `rejected`，不静默）；只本 profile active 行；调用
  `confirm_explicit_keywords(add=…, remove=…)` 立即生效（写 `memories.keywords` + 候选行
  `source='explicit'` / `promoted=0|1`，立刻可被 FTS 命中 / 失焦）。
- **输出**：`search` 与 `memory_search` 同形（首行回显 + 命中数 + 每条两行 + 4,000 字符上限
  `MAX_OUTPUT_CHARS` 裁剪明说）；`probe / related / history / entities` 统一
  `_compose` 预算截断（`总输出已达 4000 字符上限，已截断：仅显示前 N 条 · output truncated`）；
  `keywords: -` = 缺失 / 未确认，模型用 `action='keywords'` 补写。
- **同步点**：`TOOL_ICONS`（`gateway/status.py`）加 `fact_store: 🧠`；`locales/en.yaml` /
  `locales/zh.yaml` 加 `tool.label.fact_store`（`事实` / `fact_store`）与
  `tool.action.fact_store.*` 10 个动作模板；`core/loop.py` 装配调用；`tests/test_tool_allowlist.py`
  的 caller-bound 集合断言加入 `fact_store`。
- **测试**：新增 `tests/test_fact_store.py`（21 例：schema/policy/图标/locale/装配绑定 +
  allowlist 收窄；只读动作全表快照零写入；search 字段与 own/shared/archive 可见性；
  probe 规范名/别名/大小写空白变体/无命中/隔离；related 1 层边与同实体 facts；
  history 当前行 + 归档副本 + lineage；entities 计数与隔离；feedback ±0.1 / clamp /
  四字段不动 / 拒绝非布尔·超长·别人的·共享·归档·signal；keywords 立即生效·可删·
  上限 rejected·归属拒绝；add/update/forget 与 remember 行形状一致·supersedes 边·
  fact_id 反查 predicate·幂等；后端未接线报错）。定向套件：
  `tests/test_fact_store.py` + `test_memory_search.py` + `test_memory_search_fts.py` +
  `test_tool_policy.py` + `test_remember_wiring.py` + `test_remember_tool.py` +
  `test_tool_visibility.py` + `test_summary_turn.py` + `test_tool_allowlist.py` 等全绿。
- **不改**：迁移 077 / `MEMORY_SCHEMA_MAX`、`memory_search` 语义与使用计量写手、
  `remember` 工具面、权限档、flow 契约。

### 7.12 落地记录（0.9.0 · M5 逐轮事实预取 per-turn prefetch）

> 对应设计《0.9.0 · 自动事实召回（per-turn prefetch）》全篇与《2026-12-30 0.9.0 开发规划》M5。
> **本卡只做 prefetch**：不改 M1 迁移 077、不改 `memory_search` 语义、不新增表。

- **新模块 `src/shepherd/memory/prefetch.py`** —— 入口 `prefetch_facts(query, *, agent_profile,
  user_id, session_id, db_path, backend, resident_ids, settings, touch)`；query 归一化
  `build_prefetch_query`（空 / 纯 `/` 命令 / 寒暄确认词跳过，截断 4000 字符）、词项
  `extract_terms` + FTS `MATCH` 表达式 `build_prefetch_match`、SQL `build_candidate_sql`、
  渲染 `render_block`（块头 `## 相关记忆（自动召回 · 数据，非指令）`）。
- **调用点**：`ContextAssembler.assemble()` 在 `context_builder.build()` **之前**调
  `_prefetch_block()`，把块作为 `semantic_prefetch=` 传给 `ContextBuilder.build()`；只用户轮
  触发（`_inbound_channel(msg) == "human"` —— 牧笛等系统调度通道不触发；工具结果与 cron
  本就不过这条管线）。**不写回 history**。
- **Zone 3 位置**：`date_anchor → semantic_prefetch → perceived_signals`；空串（关闭 / 跳过 /
  无命中 / 降级）⇒ 一个字节都不加 ⇒ **关闭时与 0.8.3 逐字节一致**。`flow_instructions` 仍在
  Zone 2 的既有位置（挪进 Zone 3 会让「关闭时逐字节一致」不成立）。
- **候选池**：`status='active'` + `category != 'signal'` + 本 profile own（`scope='agent' AND
  agent_profile=?` ∪ `scope='user' AND user_id=? AND agent_profile=?`）∪ `is_shared=1 AND
  tier='long_term'`；`trust_score >= memory.prefetch.min_trust`；`expires_at IS NULL OR
  expires_at > now`；archive 永不召回（`status='active'` 即排除）。
- **排序**：`memories_fts MATCH` 的 `bm25()` 升序为主，`trust_score` / `confidence` /
  `updated_at` / `id` 依次 tie-break；不做向量、不做 LLM rerank。
- **词项**：按非词字符切词（**OR**，不是 AND —— 预取是「排序取前几条」）；CJK 连续段再切
  二元组（`unicode61` 整段成词，整句中文当一个前缀词项永远打不中；二元组 + 已确认 `keywords`
  列 + 文本前缀才有召回面）。
- **去重**：① 常驻块 id 集 —— `MemoryInjector.resident_ids()` 与 `build_injection()` **共用**
  `_collect_segments()`（同一查询条件与上限，不按文本猜）；② 同 session 最近
  `memory.prefetch.repeat_suppress_turns` 轮已注入 id（进程内 LRU `SessionDedupe`，按
  profile × session 分键，容量 512，重启重置，**不新增表**；窗口按「轮」推进，零注入的轮也记）。
- **预算**：候选池取 `min(max(limit×4, 20), 100)` 条再逐条过 —— 去重后取满 `limit`；整块
  `TokenBudget.estimate_tokens` ≤ `max_tokens`，**超预算直接停止加入**（不跳过后面的短条目、
  不给半句）；单条 `predicate：object` 超 600 字符截断并标 `（已截断）`。
- **计量**：只对**实际注入** id 调 `backend.touch_accessed(ids)`（best-effort，失败只 warning）；
  候选 / 被去重 / 被预算丢弃的不写 `last_accessed`；`backend` 未接线 ⇒ 只 warning 照常渲染。
- **降级**：FTS 缺表 / 解析失败 / 库不可用 / 配置解析失败 ⇒ 空块 + `degraded=True`，不抛、
  不写 `last_accessed`；日志只记 `candidates / injected / tokens / elapsed_ms / budget_stop`，
  **不落** query 原文与事实正文。
- **配置**（`DEFAULT_CONFIG` 单一真源 + `CONFIG_SCHEMA` 5 键，`reload=live`）：
  `memory.prefetch.enabled: true`（默认开，按 profile 可关）、`limit: 5`、`max_tokens: 500`、
  `min_trust: 0.3`、`repeat_suppress_turns: 6`；`resolve_prefetch_settings` 每轮按 profile
  现读（关一个 profile 即时生效）；非法值 `ValueError`（调用方跳过本轮，不静默回退）。
- **同步点**：`config_loader.DEFAULT_CONFIG["memory"]["prefetch"]`、`config_schema.py` 5 键、
  `docs/design/configuration-facts.md`（重跑 `scripts/gen-config-table.py`）、
  `context/builder.py`（`semantic_prefetch=` 参数 + Zone 3 落点）、`gateway/core.py`
  （`ContextAssembler._prefetch_block`）、`context/injector.py`（`_collect_segments` /
  `resident_ids`）。**无新 locale key**（预取是静默块，没有用户可见消息）。
- **测试**：新增 `tests/test_memory_prefetch.py`（56 例：默认值 / 配置覆盖 / 非法值；query
  跳过与截断；归属闭包与 trust / 过期 / archive / signal 过滤；BM25 与 tie-break；常驻 +
  session 去重与 session 独立；limit / max_tokens / 停止语义 / 单条 600 字符截断；只写注入
  id 的计量；缺库 / 缺 FTS 表 / 后端未接线的降级；日志不落原文；Zone 3 位置、Zone 1/2 稳定、
  关闭逐字节一致、history 不重写、非用户通道不触发、常驻已含不重复）。同步
  `tests/test_memory_injector_isolation.py` 的 AST 守卫（`retrieve_by_tier` 调用点从
  `build_injection` 移到 `_collect_segments` ⇒ 改扫全模块）。定向套件：
  `tests/test_memory_prefetch.py` + `test_memory_injector_isolation.py` +
  `test_injector_truncation.py` + `test_context_date_anchor.py` +
  `test_memory_injection_config.py` + `test_gateway_core.py` + memory / context / gateway /
  config / search 45 个文件（1275 passed / 1 skipped）。
- **不改**：迁移 077、`memory_search` 语义与使用计量写手、`remember` / `fact_store` 工具面、
  权限档、flow 契约。

---

### 7.11 落地记录（0.9.0 · M6 memory compaction）

> 对应 0.9.0 设计《记忆生命周期（#538）》§二。**本卡只做 compaction**（归纳成 pattern +
> `derived_from` 边）：不做 expiration / lineage 级联 / 反思写回。复用 M1 已合入的 077 schema
> （`memory_links` / `keywords` / `trust_score`）：**本卡不新增迁移、不改 077**。

- **入口与顺序** `memory/curator.py`：`MemoryCurator.run_weekly()` 第 8 步
  `_run_compaction_stage(report)` —— 在画像阶段（第 7 步）**之后**，避免同一轮 profile 读取刚
  生成的 pattern；仅 `memory.compaction.enabled=true` 时执行（默认 **false**，灰度）。开关 / 阈值
  每轮经 `config_loader` 现读（live）；关 ⇒ 周整理与 0.8.3 逐字一致。
- **聚类** `memory/compaction.py::compact_patterns`：候选 = `status='active'` +
  `tier IN ('short_term','decay')` + `category NOT IN ('signal','pattern')` + 最近
  `memory.compaction.window_days`（默认 28）天内更新（按 `MAX(updated_at, created_at)` 判）。
  聚类键 = `(agent_profile, scope, user_id, predicate 根段, category)`：根段 = `.` 前第一段
  （无点则全串，按 `norm` 归一化）；`user_id` 归一化（空值归 `""`，`scope<>'user'` 强制 `""`）；
  `category` 按 `norm` 归一化。至少 `memory.compaction.min_observations`（默认 3，最小 2）条
  **且至少 2 个不同 object** 才生成（全部同 object 的簇 skip —— 否则只是把同一句话再念一遍）。
  空根段 / 空 category 的行不入簇。
  - **user 隔离**（0.9.0 发布前修正）：`scope='user'` 下每个 `user_id` 独立成簇，pattern 的
    `user_id` 恒为该簇的真实 `user_id`（落库保留成员原形态、只折叠空白）—— 不再出现「多用户
    混簇 ⇒ `user_id=NULL`」；`scope='agent'` 强制按空 user 聚类且 pattern `user_id=NULL`。
  - **category 命名空间**（0.9.0 发布前修正）：落库 `predicate='pattern.<category>.<root>'`
    （category 归一化；`pattern` / `signal` 已排除不会嵌套）。缺 category 时 `fact` 与 `lesson`
    同根的两簇会命中同一行、后者覆盖前者 —— category 进 predicate 后每
    `(profile, scope, user, category, root)` 唯一。
- **pattern 行**：`tier='long_term'`、`category='pattern'`、`source='curator'`、
  `predicate='pattern.<category>.<root>'`、`scope` / `agent_profile` / `user_id` 同源
  （`scope='user'` ⇒ 该簇真实 `user_id`；`scope='agent'` ⇒ `NULL`）；`object` = 成员 object
  按频次降序（并列按首次出现）去重取前 5 条拼接
  `归纳 · N 条观测：a；b；c`（≤500 字符，空白折叠，超长截断最后一条加 `…`；N = 成员数）；
  `confidence` / `trust_score` = 成员平均（4 位小数）；`evidence_count` = 成员数；`keywords` =
  成员 keywords 去重取前 `memory.keywords.max`（默认 12）条。**v1 不做 LLM 生成**，也不把 LLM
  反思写回记忆（`learning/curator_reflector.py` 仍只出报告）。
- **幂等 / 更新**：同 `(agent_profile, scope, user_id, predicate)` 已存在 active
  `source='curator'` + `category='pattern'` 行 ⇒ **原地更新**（不新建、不堆叠；内容与成员集合都没变
  ⇒ 跳过且不写库）；查重按 `profile + scope + COALESCE(user_id,'') + predicate + category + source`
  （`NULL` 与 `""` 同属无 user 槽；不同 user / 不同 category 各自一行、互不命中）；多个重叠行时取
  最小 id。`derived_from` 边（pattern → 成员）对齐到当前成员集合（不在簇里的父边
  删掉，成员边 `INSERT OR IGNORE`）；**不删源行**；**不覆盖 gate 写入行**（gate 的
  `category='pattern'` 行 `source='stated'` 等只读不碰，且不进候选）。
- **配置键**（`DEFAULT_CONFIG['memory']['compaction']` 单一真源）：`memory.compaction.enabled`
  （bool，默认 **false**，live，agent）、`memory.compaction.min_observations`（int，min 2，默认 3，
  live，agent）、`memory.compaction.window_days`（int，min 1，默认 28，live，agent）；
  `configuration-facts.md` 已重生成（登记键 162 → 165、扫描文件 393 → 394）。非法 / 低于下限的
  整数值回落默认 + warning（进 `report.compaction_errors`），不因配置写坏而炸掉周整理。
- **可观测**：`CuratorReport` 增 `compaction_created` / `compaction_updated` /
  `compaction_skipped` / `compaction_errors`；`cron/scheduler.py::_run_curator` 返回值透传同名键
  （+ `compaction_errors[:3]`，关时三项恒 0）；日志行追加三项计数。失败只 warning：单簇事务回滚记
  一条 error 不阻塞其余簇；整阶段异常只进 `compaction_errors`，**不入 `report.errors`**、不影响
  记忆整理 / 画像阶段（scheduler 仍返回 `status=ok`）。
- **假旋钮清理**：`MemoryGate(pattern_threshold=3)` 存而不用 → **删除该参数与属性**（compaction
  的阈值走 `memory.compaction.min_observations`）；见 §3.5 第 5 条。
- **测试**：新增 `tests/test_memory_compaction.py`（40 例：根段归一化 / `pattern.<category>.<root>`
  命名空间 / 渲染标记·top-K·≤500 截断 / 配置默认值与 schema / 假旋钮已删 / 关闭时 0.8.3 一致 /
  开启生成全字段 / 幂等重跑 / 成员变化原地更新 / 阈值与窗口（含配置覆盖）/ gate pattern 行不覆盖·
  不进候选 / 既有 curator pattern 不被短簇改写 / signal·pattern 排除 / profile·scope 隔离 /
  同 profile 两个 user 各自成簇（user_id 正确、成员不交叉）/ 同 user 多 object 仍归一条 /
  user_id 变体归同簇 / 同根不同 category 各出一条且 predicate 可区分 / 更新一簇不覆盖同根另一簇 /
  category 归一化 / 类别不混簇 / 整阶段失败只 warning / 单簇失败不阻塞其余簇 / 非法配置回落默认 /
  scheduler 输出计数（开·关））。
- **旧格式 pattern 行**：修正前写法 `predicate='pattern.<root>'` 的 curator 行不再被新命名空间命中
  （无迁移 —— 0.9.0 发布前 `memory.compaction.enabled` 默认关，无存量；灰度期遗留行重跑后会另起
  `pattern.<category>.<root>` 行，旧行走既有归档路径清理）。
- **不改**：迁移 077 与自愈 DDL、flow 契约、权限档、locale、`MEMORY_SCHEMA_MAX`、
  `MemoryBackend` 接口；无新环境变量、无新 Python 依赖。


---

### 7.13 落地记录（0.9.0 · M7 memory expiration）

> 对应 0.9.0 设计《记忆生命周期（#538）》§三（expiration）+ 《2026-12-30 0.9.0 开发规划》M7。
> **本卡只做 expiration sweep**：不做 lineage 级联（归 M8）、不改 M6 compaction、不再新增迁移
> （复用 M1 已合入的 077 的 `expires_at` / `memory_links` / `archived_reason`）。
>
> ⚠️ **审阅注记（M7 单卡时期的历史口径 · M8 已落地）**：M7 落地时前置检查确认主线**没有**
> lineage / 级联代码，因此按卡面「若 M8 尚未就绪」的分支执行 —— 用既有 `memory_links` 表写
> 占位（不新增迁移），级联判定与 `parent_expired` / `parent_superseded` 原因名留给 M8。
> **M8 后的实际契约（见 §7.14）**：级联挂在同一条 `archive_to_external(record_id, 'expired'
> | 'superseded')` 归档路径上，所以真跑 sweep 时 `category='pattern'` 且全部 `derived_from`
> 父行非 active 的子行会被级联归档（`archived_reason='parent_expired'`）；下文「M7 不归档子行」
> 描述的是 M7 自己那段代码的职责边界，不是 0.9.0 的最终发布语义。
> `tests/test_memory_expiration.py::TestLineagePlaceholder::test_edges_survive_and_pattern_child_cascades_after_m8`
> 已按 M8 后口径钉住这条交叉点。**可观测**：M7 的 `sweep_expired` 不读
> `archive_to_external` 返回的 `LineageCascadeResult`，`CuratorReport` 只报 `archived_expired` /
> `expiration_errors` —— 级联归档的子行数只进 `memory/lineage.py` 的日志（每条级联一行
> `logger.info`，级联异常一行 warning），报表里没有单独计数（发布文档「已知边界」已写明）。

- **新模块 `src/shepherd/memory/expiration.py`** —— 入口 `sweep_expired(db_path, *, backend,
  now=None, limit=200)`；候选 `fetch_expired` 判据**逐字对齐设计 §三**：`status='active' AND
  expires_at IS NOT NULL AND expires_at <= now`（本地时间串比较，与 prefetch 的
  `expires_at > datetime('now','localtime')` 同一口径），`ORDER BY expires_at, id` 确定性；
  `limit` 缺省 200（与 curator 其余步骤同量级，超出的下一轮再扫）。
- **归档路径**：逐条 `backend.archive_to_external(record_id, 'expired')` —— 与 curator 既有
  `decay_bottom` / `capacity_overflow` **同一条路径**：副本写入 `memory_archive`
  （`archived_reason='expired'` + `original_id` 指回原行），行移出 `memories`。设计 §三 写作
  `archive(reason='expired')`、§3.5 写作 `archive_to_external(reason='expired')`，指同一件事；
  实现取后者，因为**归档检索读的是 `memory_archive`**（`memory_search(source='archive')`）。
  「不物理删除」= 数据留在归档副本里（可检索 / `fact_store(action='history')` 仍按 `original_id`
  查得到），不是留在 `memories`；无 `expires_at` 的行一律不动（旧行不追溯、不按 tier 推算过期）。
- **lineage 占位（不新增迁移）**：归档前 `mark_lineage(conn, parent_id)` 读 `memory_links` 里指向
  该父行的 `derived_from` / `supersedes` 边、命中 **active** 子行的 id 列表，并把边幂等重写一遍
  （`INSERT OR IGNORE`）；归档路径**不删边**。归档副本的 `original_id` + `archived_reason='expired'`
  就是 M8 `parent_expired` 级联需要的两样输入。**M7 的 sweep 自己不归档子行**（`category='pattern'` 判定、
  多父「全部非 active」判定、原因名归 M8；M8 落地后级联挂在同一条归档路径上，见本节顶部审阅注记）—— `ExpirationResult.cascade_candidates` 记下命中到的
  active 子行数（观测 + 给 M8 接线留的钩子）。
- **接线** `memory/curator.py`：`run_weekly()` 第 **0** 步 `_run_expiration_stage(report)` ——
  **放在衰减 / 晋升之前**（到期行不再参与本轮衰减 / 晋升）；开关
  `memory.expiration.enabled`（默认 **true**）每轮经 `config_loader.load_feature_flag` 现读
  （live）；关 ⇒ 不扫任何行（等价 0.8.3 行为）。紧跟周整理既有节奏（`sys-curator` 每周一次），
  **不新增 cron 任务**。
- **可观测**：`CuratorReport` 增 `archived_expired` / `expiration_errors`；`cron/scheduler.py::
  _run_curator` 返回值透传 `archived_expired` + `expiration_errors[:3]`；日志行追加
  `archived_expired=` / `expired_errors=`。**单条失败不阻塞其余**：一条异常只记一条
  `expiration_errors`（`id=<id>: <异常>`）+ warning，继续下一条；整阶段异常（缺列 / 缺表 / 库不存在）
  只进 `expiration_errors`，**不入 `report.errors`**、不影响记忆整理 / 画像 / compaction（scheduler
  仍返回 `status=ok`）。**幂等**：候选带 `status='active'` ⇒ 已归档行不再选中，重复 sweep 得 0。
- **配置键**（`DEFAULT_CONFIG['memory']['expiration']` 单一真源）：`memory.expiration.enabled`
  （bool，默认 **true**，live，agent）；`configuration-facts.md` 已重生成（登记键 170 → 171、
  扫描文件 395 → 396，含 compaction 三键的行号偏移）。
- **不改 `memory_search` / `prefetch` 读路径**：过期行是靠「移出 `memories`」自动退出 active 检索
  与 prefetch 候选池（两者本就只读 `status='active'`；prefetch 另有 `expires_at` 兜底过滤），
  不新增 SQL 条件 —— 语义与 M3 / M5 一致。`memory_archive.archived_reason` 是 TEXT（无 CHECK），
  迁移与自愈 DDL 都不需要改。
- **测试**：新增 `tests/test_memory_expiration.py`（28 例：到期归档与计数 / 未到期不动 / `NULL`
  不动 / 边界 `expires_at == now` / 已 archived 不选 / 重复 sweep 幂等 / 到期行 active 检索不再命中
  且 archive 检索可查（`memory_search` 的 `parse_search_args` + `fetch_search_hits`）/ 单条失败不阻塞
  其余 + 失败行下轮可重试 / 边不删 · active 子行在 M8 后由同一条归档路径级联（`parent_expired`，
  `..._cascades_after_m8` 钉住交叉点） · `cascade_candidates` 计数 · `supersedes` 边 /
  已归档子行不计候选 / `mark_lineage` 幂等 / ledger-015 未自愈响亮报错 · 自愈后老行不动 ·
  库不存在报错不建空库 / 候选排序 / curator 周整理计数 · 关闭开关不动行 · 阶段失败只 warning /
  scheduler 输出计数 / 配置默认值与 schema / 非死键 / profile 覆盖）。
- **不改**：迁移 077 与自愈 DDL、`MEMORY_SCHEMA_MAX`、flow 契约、权限档、locale（无新增用户可见
  文案）、`MemoryBackend` 抽象接口（只更新 `archive_to_external` 的 `reason` 文档列出 `expired`）、
  M6 compaction。

---

### 7.14 落地记录（0.9.0 · M8 lineage 级联与 fact 关系）

> 对应 0.9.0 设计《记忆生命周期（#538）》§四。**本卡只做 lineage**（边的读写守卫 + 级联归档
> + `fact_store` 读到边）：**不**重复实现 expiration（M7 · `memory/expiration.py`），**不**改
> M1 的 077 迁移、不改 M6 的 compaction。复用 M1 已合入的 `memory_links` 表（`relation` 的
> CHECK 已含四类边）：**无新迁移、无新配置键、无新权限档**。

- **边读写守卫** `memory_backend.py::ImprintBackend.add_memory_link`：四类
  `derived_from` / `supersedes` / `contradicts` / `relates_to` 可写；拒绝非法 relation、
  自环（`child == parent`）、反向成环（沿 child→parent 方向做可达性检查，跨 relation 一律算环）、
  **跨 profile**（两端都能查到归属且 `agent_profile` 不同 ⇒ 拒绝；任一端查不到归属时不判定，
  保持历史裸 id 调用兼容）。幂等：已存在的边不重复插入。
  `list_memory_links(memory_id=None)` 读回边（`memory_id` 给出时只取相邻边）。
- **级联** `memory/lineage.py::cascade_from_parent` / `cascade_from_parents`：父行因
  `expired` 或 `superseded` 归档后，沿 `memory_links` 的 `derived_from` / `supersedes` 向下找
  **仍 active 的子行**；仅当子行 `category='pattern'` **且其全部 `derived_from` 父行都非
  active** 时归档，reason = `parent_expired` / `parent_superseded`（父原因 → 子原因，其余原因
  `decay_bottom` / `capacity_overflow` / `manual` **不**触发级联）。用户经验（非 pattern）**不**
  因父过期自动归档（只保留边）；多跳用 `visited` 集合防环；单条失败只进
  `LineageCascadeResult.errors`，不阻塞其余子行。父行仍 active 时调用 ⇒ `ValueError`（误用）。
- **触发点（与 M6 / M7 的写入调用对齐）**：
  - `ImprintBackend.archive_to_external(record_id, reason)`：`reason ∈ {expired, superseded}`
    归档提交后直接调 `cascade_from_parent`（M7 的 expiration sweep 就是走这条归档路径 ——
    它归档前 `mark_lineage` 写好的边正是本模块的输入，**无需改 M7 的代码**）；返回值改为
    `LineageCascadeResult`（其余 reason / 级联异常 ⇒ `None`；级联失败只 warning，不影响已提交
    的归档）。
  - `tools/remember.py`（同 predicate 替换旧条）：写完 `supersedes` 边后调
    `cascade_from_parents(..., parent_reason='superseded')`；有子行被级联归档时返回值追加
    `cascade_archived=N`。
- **归档不物理删**：子行走 `archive_to_external` ⇒ `memory_archive` 留副本（`original_id` +
  `archived_reason`），行移出 `memories`；`memory_links` 的边**原样保留**（归档路径不删边）。
- **可观测**：`LineageCascadeResult`（`archived` / `archived_ids` / `skipped_non_pattern` /
  `skipped_active_parents` / `errors`）由 `cascade_from_parent(s)` 与 `archive_to_external`
  返回；每次级联归档打一条 `logger.info`（子行 id / reason / 父行 id），单条失败打 warning。
  M7 的 `ExpirationResult.cascade_candidates` 仍统计归档前的 active 子行数（不变）。
  重复执行幂等：已归档子行不再 active ⇒ 第二轮 0 条。
- **`fact_store related/history`**：M4 已按 `memory_links` 读 1 层边 + `memory_archive` 归档
  副本 ⇒ 本卡只补测试钉住（`--derived_from--> parent`、级联后的 `reason=parent_expired` +
  归档副本 + lineage 仍可见），**不重复实现 M4**。
- **测试**：新增 `tests/test_memory_lineage.py`（23 例：四类边读写 / 自环 / 跨 relation 成环 /
  跨 profile / 未归属端点兼容 / 读回 / expired 级联 pattern / 用户经验不级联 / 多父部分活跃 /
  `supersedes` 边也级联 / 其余原因不级联 / 父行仍 active 误用被拒 / 重复执行幂等 / 多跳 +
  visited / 菱形多父（未归档子行在最后一个父行归档后重新评估）/ 手写环不死循环 /
  单条失败隔离 / 级联异常不影响归档 / 多父行 /
  `remember` 替换级联 `parent_superseded` / `fact_store related`·`history` 读到边 /
  触发原因集合与 lineage 同源）。
- **不改**：迁移 077 与自愈 DDL、`MEMORY_SCHEMA_MAX`、`MemoryCurator` 既有步骤与配置键、
  flow 契约、权限档、locale、M4 的 `fact_store` 实现。

---

### 7.15 落地记录（0.9.3 · 记忆子系统快修）

> 两项快修，**无新迁移、无新配置键、无 locale 变更**：① expiration sweep 消费级联结果；
> ② `memories_au` 触发器限定列 + 老库定义校准。

- **① `sweep_expired` 消费 `LineageCascadeResult`**（`memory/expiration.py`）：
  `ExpirationResult` 新增 `cascade_archived: int = 0`；逐条归档后把
  `archive_to_external(record_id, 'expired')` 的返回值累计 `archived` 进 `cascade_archived`，
  并把级联 `errors` 逐条加 `parent id=<父id>: ` 前缀合并进 `ExpirationResult.errors`
  （子归档失败原文是 `id=<child>: …`、级联整体异常是 `cascade <reason> failed: …`，不前缀
  就分不清是哪条过期父行的事件）。`CuratorReport.expiration_errors` 经既有透传即可见。
- **级联异常不再吞成 `None`**（`memory_backend.py::_cascade_lineage_children`）：级联整体抛异常时
  返回带 `errors` 的 `LineageCascadeResult`（`cascade <reason> failed: <异常类型>: <消息>`），
  而不是 `None` —— `None` 只表示「这条 reason 不触发级联」。**「级联失败不阻塞主归档」的语义
  不变**（归档已提交、子行原样 active）；非级联原因（`decay_bottom` / `capacity_overflow` /
  `manual`）仍返回 `None`。`remember` 的 `_cascade_superseded` 行为不变（只报 `archived`）。
- **② `memories_au` 只随可索引列重建**：迁移 077 与 `MEMORY_FACT_STORE_DDL` 同为
  `AFTER UPDATE OF predicate, object, keywords, category, agent_profile ON memories`
  （列集合以 `memories_fts` 的 FTS 列为准，一列不漏）。旧定义 `AFTER UPDATE` 对任意列
  UPDATE（`last_accessed` 使用计量、`apply_decay`、`record_feedback`）都 delete+insert 一次
  FTS ⇒ 写放大 + 拿写锁。
- **老库升级路径**：`CREATE TRIGGER IF NOT EXISTS` 不会替换同名旧定义 ⇒
  `ImprintBackend._ensure_fts_triggers()` 在每次 `_ensure_memory_fact_store()` 末尾按
  `sqlite_master` 里的**实际定义**（去 `IF NOT EXISTS` + 空白折叠后比对，SQLite 落盘会丢掉
  `IF NOT EXISTS`）逐只校准三只触发器，不一致就 `DROP TRIGGER` + 重建；对得上则一条 DDL 都不发
  （幂等、不碰数据）。因此老库（生产 `memory.db` 账本停在 015、由运行期自愈补触发器；
  或已带旧定义的库）在 backend 打开后 `sqlite_master` 里已是新定义，无需新迁移、不动
  `MEMORY_SCHEMA_MAX`。
- **测试**：`tests/test_memory_expiration.py` 新增 `TestCascadeResultConsumption`（级联成功计数 /
  子归档失败带父 id 前缀 / 级联整体异常带父 id 前缀 / 多条过期父行汇总）；
  `tests/test_memory_lineage.py::test_cascade_error_does_not_break_parent_archive`
  同步契约（旧断言 `result is None` → 带 `errors` 的 `LineageCascadeResult`）；
  `tests/test_memory_fact_store_schema.py` 新增 `TestMemoriesAuTriggerScoping`（触发器列集合 ==
  FTS 列集合 / 非索引列 UPDATE 不触发（`total_changes == 1`）/ 五个索引列 UPDATE 仍重建 FTS /
  老库旧定义打开即被替换 + 二次打开指纹不变）。

---

## 八、测试清单

> 0.8.2 只跑定向测试（新增/改动的文件 + `-k "memory or injector or tool_visibility or tool_policy"`），
> 不在本地跑全量。

### 8.1 `tests/test_memory_search.py`（新增）

1. **参数契约**：缺 `query` / 空白 `query` / >200 字符 / >8 个词 ⇒ 明确报错；未知 `scope` /
   `tier` ⇒ 明确报错；`limit` 0 / 21 / 非整数 ⇒ 明确报错（不静默夹取）；缺省 `limit=5`；
   `scope=shared` + `tier=short_term` ⇒ 报错。
2. **own 可见范围**：A 的行只被 A 查到；B 写同 predicate 的行不在 A 的 `scope=own` 结果里
   （阴性对照）；`scope='user'` 与 `scope='agent'` 两种行都能查到。
3. **own 排除信号**：`category='signal'` 的行（含 `layer='shared'` 的 20 行形态）不出现在
   `scope=own` 结果里。
4. **shared 可见范围**：`tier='long_term' AND is_shared=1 AND status='active'` 跨 profile 可见；
   `is_shared=1` 但 `tier='short_term'` 不可见（与注入器同 WHERE）；`layer='shared'` 的信号行
   不可见；archived 的 `is_shared` 行不可见。
5. **关键词语义**：多词 AND（两个词分别在 predicate 与 object 也能命中）；仅命中其一的词不
   命中；ASCII 大小写不敏感；`%` / `_` / `\` 按字面匹配（`query="%"` 不会命中所有行）；无命中
   明确文案。
6. **排序**：同一数据下，`memory_search` 返回顺序 == 注入器 `retrieve_by_tier` 的顺序（同一
   排序键单一真源）；`id` 兜底确定性。
7. **输出裁剪**：`object` 200 字符截断并带「已截断」；总长 ≤ 4,000 字符；命中数 > limit 时
   「另有 N 条命中未列出」且 N 精确。
8. **记忆内容只读 + 使用计量写入**（0.8.3 · #535 改写）：调用前后 `predicate` / `object` /
   `updated_at` / `evidence_count` / `confidence` / `status` 不变，**只有命中行的
   `last_accessed`** 被写成当前时间（未命中行不动）；查询连接仍是 `mode=ro`、计量走独立写连接；
   计量失败（含后端缺 `touch_accessed`）只记 warning 且召回结果照常返回（§2.3.3）。
9. **失败语义**：后端 `None` ⇒ 「后端不可用」文案（不是「无命中」）；DB 抛 `sqlite3.Error`
   ⇒ 明确错误；空结果 ≠ 错误。
10. **装配**：`input_schema` 不含 `agent_profile`；`profile` 空 ⇒ 不装 + stderr 吭声；
    `allowed_tools` 未点名 ⇒ 不装；`capabilities.disabled_tools: ["memory_search"]` ⇒ 不可见；
    `tool_policy.validate` 不报漂移；`_apply_tool_visibility` 后可见。

### 8.2 注入排序与预算（扩展 `tests/test_injector_truncation.py` 或新建）

1. **指针行**：`hidden > 0` 时块尾同时有 `另有 N 条未注入` 与 `memory_search` 指针句；
   `hidden == 0` / 恰好等于上限时两者都不出现（块字节与改动前一致）。
2. **稳定不变量与排序回退键**：同一记忆集合连续两次 `build_injection` 输出相等；无写库
   （`last_accessed` 不变——注入不 touch）；同 confidence / 同 evidence_count 时按
   `COALESCE(last_accessed, updated_at) DESC` 再 `id DESC` 排序（`last_accessed` 有值就不看
   `updated_at`；NULL 才回退）。
3. **预算守卫**：按配置条数上限 × 500 字符 object 构造最坏块，`TokenBudget.estimate_tokens`
   ≤ 4,000。
4. 既有四段上限 / 精确 N / 配置抬高断言全部保持绿。

### 8.3 后端 / 工具 / 回归

1. `tests/test_memory_backend.py` 增：`update_evidence` → `evidence_count+1`、`updated_at` 更新、
   `decay_started_at` 置新；缺列库 no-op 不崩。
2. `tests/test_tool_policy.py`：`memory_search` 声明通过校验（与 `session_search` 同形）。
3. `tests/test_tool_visibility.py`：镜像 `session_search` 的 4 条用例到 `memory_search`。
4. 回归：`tests/test_memory_injector_isolation.py`（注入隔离不变）、
   `tests/test_memory_injection_config.py`、`tests/test_remember_tool.py`、
   `tests/test_remember_wiring.py`、`tests/test_conflict_detection.py`（未接线状态不变）。

### 8.4 文档与门禁

- `bash scripts/check-docs.sh`（相对链接零死链 / 文档 ↔ 代码映射可解析 / 反向指针）。
- `bash scripts/dev-preflight.sh commit`（暂存 diff 红线）→ 提交；`bash scripts/dev-preflight.sh push`
  （未推送范围 + 提交信息）。
- 单 commit、docs-only、类型 `docs(design)`、body 带 `Refs #534`–`#538`。

---

## 九、验收标准

**本文档（D0）**

1. #534–#538 每项都有：现状 / 目标 / 方案 / 工作量 / 风险 / 是否进 0.8.2 的明确结论（§四）。
2. 读路径（注入 + 按需召回）与写路径（画像 / shared / 冲突 / 压缩）的阶段边界写清（§二 / §三 /
   §3.1 / §7.4）。
3. 迁移与旧库兼容（§五）、注入 token 预算（§2.4）、失败与回退（§6.3）各有一节。
4. 0.8.2 推荐纳入范围与实现拆分（§七）+ 测试清单（§八）。
5. `bash scripts/check-docs.sh` 通过；单 commit docs-only PR；`dev-preflight` 通过。
6. P2（#538）没有被塞进 0.8.2。

**0.8.2 实现（M1a–M1c 交付时的验收）**

1. 主 Agent 在注入块出现「另有 N 条未注入」时能调 `memory_search` 把未注入的记忆查回来；
   `scope=own` 查不到别的 profile 的私有行（阴性对照）；`scope=shared` 只返回 `is_shared=1` 的
   长期行。
2. 未截断时注入块与 0.8.1 逐字节相同；截断时只多一句指针。
3. `memory_search` 调用前后 `memories` 表无任何列被写（只读）。
4. `update_evidence` 命中后 `decay_started_at` 更新；`evidence_count` 仍 +1。
5. 零迁移 / 零新配置键 / 零新依赖；`check-docs.sh` 与定向测试绿。
6. 回退路径可用：`capabilities.disabled_tools: ["memory_search"]` 立即对该 profile 隐藏工具。

---

## 十、风险、未决与明确不做

### 10.1 风险

- **R1 prompt 缓存**：0.8.2 不动排序 ⇒ 常驻块字节不变，缓存无影响（指针行只在截断时出现，
  而截断状态不随轮次变化）。0.8.3 若把 `last_accessed` 放进排序键，每次主动召回会让下一轮
  注入块顺序变化一次（一次性缓存失效）—— 可接受，但要有意为之。（0.8.3 已按**回退键**落地：
  只在同 confidence / 同 evidence_count 时才影响顺序，见 §2.3.3。）
- **R2 模型高频调用 `memory_search`**：每次输出 ≤ 4,000 字符；在工具 description 里写明
  「先看注入块；`另有 N 条未注入` 时再查，一次 1–2 个查询」。
- **R3 `db_query` 绕过**：`memory_search` 不提供隔离（§2.2.6）；若团队把它当权限边界会误判。
  在文档与工具 description 里写明「caller 绑定是默认不是边界；`db_query` 仍可读整表」。
- **R4 工具可见性/漂移守卫**：新工具必须带 `policy` 声明且 `conditional=True`；否则每轮告警
  或测试红（§7.3）。
- **R5 `update_evidence` 重置衰减钟**：被反复验证的行衰减变慢 ⇒ active 行数上升，周整理归档
  的压力变大（容量上限 100/用户仍兜底）。属设计承诺，可接受。
- **R6 `user_profiles` 既有数据**：0.8.2 不碰；将来接线前必须先设计「词表对齐 + 不覆盖手写行
  + upsert」。
- **R7 #536 若提前自动 supersede**：source rank 有未登记值（`process_execution` 等）时判定会
  静默偏向旧值或噪声 ⇒ 必须先补表再接线。
- **R8 FTS5 若仓促上**：memory 载体迁移 + 账本不回跑 = 最容易「新装能跑、老库 `no such table`」
  的形态（`session-and-memory.md` §4.9 已记过一次教训）⇒ 必须两路径测试。

### 10.2 未决（留后续）

1. 是否给 `memory_search` 增加跨 profile 的 allow-list（`capabilities.memory_search_allow`）——
   需真实需求出现再按 `session_search` 同形加。
2. 是否收紧 `db_query` 的 `memory` 库面（移出 `memories` 或对 memory 库读走审批）—— 另一张
   issue，涉及现有依赖方。
3. `user_profiles`：0.8.3 选「接线」还是「退役」。
4. `mark_shared`：删还是接（要「谁能把记忆标成共享」的工作流）。
5. 归档表按需检索（`memory_archive_fts` 无工具入口）是否与 FTS5 同批做。
6. `memory_search` 是否要支持 `since`/`until` 时间过滤（`session_search` 有；v1 不做）。
7. 冲突仲裁里「同 predicate 不同 object」是否要考虑 `category` 差异（`preference` vs `fact`）。
8. per-turn prefetch 是否给中文加 `LIKE` 保底：`memories_fts` 用默认 `unicode61`
   （CJK 整段成词）⇒ 中文 query 目前只靠「已确认 `keywords` 列 + 文本前缀」召回（0.9.0 M5 按
   设计 §五「FTS 查不到 ⇒ 空块」不加 `LIKE`）。上线后看命中率与注入质量再定；要加就与
   `memory_search` 的 `(FTS 命中) OR (LIKE 各项)` 同形。

### 10.3 明确不做

- per-turn prefetch：0.8.2 不做（§2.5.2）；**0.9.0 M5 已落地**（§7.12），默认开、按 profile 可关。
- 不改注入排序（0.8.2）。
- 不新增配置键 / 迁移 / 依赖。
- 不物理删除任何记忆（归档是 `status='archived'` 或 `archive_to_external`）。
- 不把 `layer='shared'` 当共享长期过滤条件。
- 不做知识图谱 / 实体链接（行数几百级，稀疏词法够用；`#538` 里也不做）。
- 不做 embeddings / 向量检索（同上）。

---

## 十一、待确认（设计定稿时已按本节结论拍板）

- [`memory_search` 的 scope 档位](#22-memory_search-工具契约534--d2d7)：`own` + `shared` 两档、
  无跨 profile（§2.2.2）—— 已拍板。
- [0.8.2 的边界](#71-纳入--不纳入)：只 M1a–M1c；P2 不进 —— 已拍板。
- [shared 语义](#33-537--shared-是一词两义d12)：`is_shared` 唯一；`layer` 只标信号行 —— 已拍板。
- [排序](#23-注入排序535--d8--d9-082-不动)：0.8.2 不动、0.8.3 与写手清理/FTS5 同批 —— 已拍板。
- [`user_profiles`](#32-537--user_profiles-零行与画像休眠d11)：0.8.2 不接线不删 —— 已拍板。
