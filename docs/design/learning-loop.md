# 学习闭环：从执行中沉淀能力

> 智能体如何把「做过的事」变成「以后更会做」，以及如何避免把噪声沉淀成经验。
> **面向读者**：修改记忆、技能生成或复盘机制的贡献者。
> **前置阅读**：[会话、上下文与记忆](session-and-memory.md)、[技能系统](skills.md)

---

## 一、定位

智能体的「经验」不会自动积累——不沉淀，它每次都是新手。但**沉淀本身有风险**：

- 把一次侥幸的成功固化成技能 → 以后在别的场景里误用
- 把前后矛盾的事实同时留在记忆里 → 后续判断基于垃圾
- 把别处已经验证过的结论重复生成一遍 → 库里堆满近重复的技能

所以需要的是**闭环**而不是单点功能：**沉淀 + 校验 + 反馈**。四个环节各负责一件事。

---

## 二、四个环节

| 环节 | 输入 | 产出 |
|---|---|---|
| **记忆冲突检测与解决** | 新提取的事实 | 冲突清单 + 解决动作 |
| **技能自举** | 执行轨迹 | 候选技能 → 技能文档 |
| **跨视角矛盾检测** | 多个智能体的画像 | 矛盾清单 → 共享层升级建议 |
| **会话复盘** | 会话与技能使用记录 | 改进建议报告 |

---

## 三、记忆冲突：检测与解决

新事实写入前，检查它与记忆里已有事实是否冲突；冲突则按两条判据裁决：

1. **置信度**——更高的胜出
2. **来源可靠性**——更可靠的来源胜出

**为什么用排序而不是"后写覆盖"**：覆盖假设"新的总是对的"。但新事实也可能来自一次误判；按置信度与来源可靠性排序，才让"哪条更可信"变成显式判断而不是默认假设。

---

## 四、技能自举：从重复模式到技能

**触发判据是「重复的**工具组合**」，不是「一次成功」**。这是这个环节最重要的设计选择：

- 单次成功可能是巧合、可能依赖当时的上下文
- 重复出现的工具组合说明这是一条**稳定的可复用路径**

**生成物的规范**：

- 目录形态 `<skill-name>/SKILL.md`，带 frontmatter（名称 / 描述 / 兼容性 / 元数据）
- 默认落在 **L3（智能体专属层）**——不直接进共享层，因为它的可靠性尚未被其他智能体验证
- 标记 **来源类型为「生成」**——与「导入」「改编」区分，便于后续审计与清理

**流程**：扫描轨迹 → 抽出候选 → 生成技能文档 → 落盘。

> 0.3.1 / #105 起，候选队列的**消费**、落个人 L3 与复盘校准见 §6.5（L1）：
> 生成即生效（不设人工审批闸门），落点只能是本 profile 私有 L3；升 L2 仍需 owner 审批（L2 卡）。

**为什么默认 L3 且标来源**：自动生成的东西要能被追溯。如果它后来被证明无用，来源标记让清理有据可依；如果被多个智能体反复使用，再考虑提升层级。

---

## 五、跨视角矛盾：当隔离制造出假矛盾

同一个用户/对象，在不同智能体的画像里可能呈现**不一致的特质**（一个记成"正式"，另一个记成"随意"）。

这时有两种解释：

- 真的是矛盾 → 需要裁决
- **信息被隔离了**：两份记录各看到一部分真实，需要**升级到共享层**让它们互补

**默认建议是后者（升级到共享层）**——因为多智能体架构里，画像分片的常见成因是隔离而非冲突。这个环节的价值在于：把"看起来矛盾"翻译成"该共享而没共享"。

---

## 六、会话复盘：从清理到学习

复盘器不止做清理，它从记录里读出四类结论：

1. **会话模式**——高频路径、常见卡点
2. **技能有效性**——哪些技能真被用上、哪些从未命中
3. **记忆矛盾**——跨会话的事实不一致
4. **改进建议**——下一步该补什么、删什么

附带两类健康度检查：

- **来源分布**——生成 / 导入 / 改编各占多少（自动生成占比过高说明沉淀质量存疑）
- **重复检测**——库里是否存在近重复技能（重复是自动生成的典型副作用）

**产出是一份可读报告**（Markdown），给人看、指导后续动作——复盘结论要能被行动，而不是只存成数据。

---

### 6.1 周期触发：学习复盘任务

复盘不是等有人来点，而是由后台任务周期驱动（默认每 6 小时一次）：

```
① 等「到点」—— 时钟持久在 DB ⇒ 进程重启接着算，不重新计时
② 检查自上次复盘以来是否有新会话（无新增 → 本轮无事可做）
③ 触发判据：有新会话 ≥ 3 条，且距上次复盘 ≥ 一个周期 → 才进入复盘
   （否则本轮不跑、不发）
④ 复盘器分析会话与技能有效性
⑤ 自举器扫描重复的工具组合
⑥ 通过消息适配器发出双语摘要（仅当有见解）
```

**时钟必须持久化。** 计时器不能只活在进程内存里：网关会重启，而「先睡满 6 小时」
这种写法每次重启都从零开始计，于是 6 小时永远攒不满，复盘几乎从不真正执行
（实测启动记录：一天内多次重启，没有一次进程活过 6 小时）。所以「上次复盘时间」
落库——复用 `learning_events` 表（`migrations/012_learning_loop.sql` 已建）的
`reflection_run` 事件，重启后按「距离上次多久」算剩余时间；没有历史记录时等满
一个周期。节流语义不变，只是不再被重启打断；顺带留下一份可审计的复盘历史。

**触发判据：周期 × 阈值。** 「到点」只说明**可以**检查，不等于**必须**复盘。一轮
复盘要同时满足两条：

- **有新会话 ≥ 3 条**——1-2 条会话撑不起一整轮分析：白跑一遍模型，产出多半就是
  那条不变的统计行（正是用户眼里的定时噪音）。攒不够就跳过本轮，留给后面的轮次
- **距上次复盘 ≥ 一个周期**（默认 6h）——最多 6h 一次，会话密集时不会过度触发

**根本没有新会话**、或上面任一条不满足 ⇒ **不跑、不发**。判定是纯函数
`decide_review()`（`src/shepherd/gateway/learning_task.py`），返回值带跳过原因
（`no-new-sessions` / `below-threshold` / `throttled` / `triggered`），日志按原因留痕：
`Learning loop: review skipped (<reason>) — new_sessions=… threshold=…`。

**水位线只有一个来源：复盘时钟本身。** 「自上次复盘以来有哪些新会话」与「距上次
复盘多久」是**同一个事实**，只能有一处真源 —— 就是上面那条持久化复盘时钟
（`learning_events` 的 `reflection_run`）。曾经的实现把它读自 `cron_run_log` 里
`sys-curator` 的最后一次成功，而那是**旧 cron 回路**留下的遗迹：回路停摆之后再也
没人写它，水位线冻死（实测生产停在 2026-09-27）⇒「新会话数」恒为同一个数
（恒 9）⇒ 判定「无新会话」永远不成立，只剩 6 小时节流生效：**没有新会话也照跑**。

**计数口径**（`_count_new_sessions`，与复盘报告的会话窗口同源同口径）：

- **只数根会话**（`parent_session_id IS NULL`）：派生 / 续写会话是已有素材的分支，
  不是新素材
- **执行体自己的会话不算**（`id LIKE 'body:%'`，前缀见
  `process/execution_body.py::session_id_for`）：否则复盘造会话 ⇒ 下一轮把自己
  撑大（自证循环），越跑越勤
- **没有任何历史水位线 ⇒ 0**（首次运行宁可静默）：不许退回「最近 6 小时」这种
  **滑动窗口** —— 滑动窗口每轮都看得见同一批会话，等于让同一个 bug 原样复发
- 老库（migrations/016 之前）没有血缘分栏 ⇒ 少一条排除也不报错（不炸、不编数）

阈值可调、也可**单独关掉**这一层：`deployment.learning_review.new_session_threshold`
（缺省 3；`<= 0` ⇒ 关掉阈值层，回到「有新会话就复盘」）——与「复盘整体可关」
（`enabled: false`）并列，两者互不影响。

**关键设计：仅在「有实质内容」时才发通知。** 复盘是周期任务，如果每轮都推一条
"本次没有发现"，用户很快就会把它当噪声忽略——等真有发现时也不会看。**沉默即无事**
比"报平安"更有价值。

「有实质内容」= 至少一条**见解**，而不是"有任何一行文字"：

- **指标**（会话数、平均轮次）只是数字——**单独出现不算有实质内容**：它每轮都会
  生成、内容几乎不变，正是最典型的噪声形态
- **见解**（技能有效性 / 记忆矛盾 / 过时条目 / 改进建议 / 候选技能）才值得打扰

有见解时指标行作为上下文一并展示；只有指标时静默跳过。平均轮次的口径是**每个会话
的用户轮数**（`messages` 表 `role='user'` 行数，与 ReviewAgent 的 turn 计数同口径），
不是消息条数。

复盘可以**单独关掉**：`deployment.learning_review.enabled: false`（缺省为开）。

这也是用户可见的「学习复盘」入口：让复盘从内部数据变成可感知的产出。

---

### 6.1.1 profile 作用域：个人复盘只读写本 profile

个人复盘是 **per-profile** 的（每个 profile 的网关各跑自己的学习循环、各有水位线
与结论收件箱）。它能成立的硬前提是：**输入、写入、跨 profile 清理都按 profile 限域**。
否则会出现 `#89` 的形态：调度按 profile、输入却是实例级、写路径全局 ——
A 的复盘把 B 的过时记忆归档掉。边界收敛在 `learning/profile_scope.py`。

**读路径：严格限本 profile，未传 profile 即 fail closed（返回 0 / 空），不退回全员聚合。**

- 会话计数与复盘窗口（`_count_new_sessions` / `_analyze_sessions`）都带
  `sessions.profile_id = ?` 谓词；缺失归属的旧会话（`profile_id` 为 NULL / 空串）
  不命中任何个人复盘；
- 复盘时钟（`review_watermark_at` / `record_review_tick`）按 profile 读写；
  `profile_id` 为空 ⇒ 读返回 `None`、写拒绝落库 —— 空串**不得**匹配
  `profile_id=''` 的旧行（那会把无归属行当成自己的水位线）；
- 记忆矛盾计数（`_count_contradictions`）只数 `agent_profile = 本 profile`；
- 结论收件箱本来就按 profile 读写（`deliver` / `take_pending`）；
- 技能候选队列（`skill_candidates.py`）读路径 `aggregate()` / `pending()` /
  `stats()` 与写路径 `record()` / `mark_status()` 都**必须显式给 `profile_id`**：
  未传 ⇒ 空列表 / 全 0 / 拒绝写（`record()` 返回 0），不返回全员聚合、不改空串旧行。

**写路径：强制带 profile 范围（fail closed）。**

- `_mark_stale`（过时记忆归档）的唯一实现是
  `archive_stale_memories_for_profile` —— 谓词强制 `agent_profile = ?`：
  A 的复盘永远触碰不到 B 的记忆；`profile_id` 为空 ⇒ 拒绝写（返回 0，不退回全表归档）；
- **缺失归属的旧数据**（`agent_profile` 为 NULL / 空串）采取**保守语义**：不归任何
  个人复盘自动清理 —— 既不能当「别人的」也不能当「自己的」，需要 owner 显式处理。

**跨 profile 清理：只有显式授权入口，且逐 profile 留痕。**

- `archive_stale_memories_cross_profile(profiles=[...], actor=...)` 与
  `archive_legacy_unattributed_memories(actor=...)` 是个人复盘之外的**唯一**跨
  profile 入口：`actor` 的 `profile.yaml` 必须显式声明 `role: platform-admin`，
  目标必须逐个列出（不支持空目标 / 实例级通配）；
- 授权判据与审计都在 `profile_scope.py`：授权与执行结果逐 profile 写入
  `learning_events` 的 `profile_scope_audit` 行（`actor` / `action` / `outcome` /
  `affected`；缺失归属旧数据记在 `profile_id=''` 的目标下）；
- 未授权 ⇒ **`ProfileScopeError`（拒绝、不修改）+ 拒绝痕**，不是静默跳过，
  更不是退化成实例级操作。

**实例级指标不能作为个人复盘的判断依据。**

技能使用量（`tool_audit` 的 `skill` 读痕、`.usage.json` 的 `load_count`）与技能
目录（L2 共享 / L1 内置）**没有 profile 维度** —— 它们是实例级事实。因此：

- 个人复盘（`review_scope="personal"`，由 `run_learning_loop` 传给复盘器）**只评估
  本 profile 的私有 L3 目录**（`skills_dir`），共享 L2/L1 技能与别人的使用量
  不进入个人复盘报告；
- 私有技能的统计如实带出（`evidence_scope="instance"` 标注来源口径），但个人复盘
  **不出「闲置 ⇒ 建议归档」这类判定**（`recommendation` 一律 `keep`）—— 判定与
  校准留给 L1（个人 L3 校准）与 L2（团队复盘），不在 L0 里用实例级数字做跨 profile
  结论；
- 直接构造 `CuratorReflector` 的既有调用方（缺省 `review_scope="instance"`）口径
  逐字不变（单 profile 部署 / 既有测试无回归）。

**L0 范围边界（不做的事）**：本层只做隔离止血 —— 不新增团队复盘（L2）、不实现
候选消费 / 自动生成技能（L1）、不改 handoff 的 candidate delta（L3）。个人复盘的
结论仍只进本 profile 的收件箱。

---

### 6.2 结论回注：让智能体自己也拿到复盘结论

**问题**：复盘产出的是**一份报告**，此前它只作为一条飞书消息发给人看。智能体自己
一条结论也拿不到 —— 于是「复盘修好了也不会变聪明」：修好的复盘只改善给人看的文字，
不改善智能体下一次的判断。

**做法**：把报告里的**结论性条目**回注进**智能体自己的上下文**。

```
复盘（每 6h）── 结论条目 ──▶ 复盘结论收件箱 ──▶ 下一条入站消息的上下文
   写方：learning_task                 读方：run_feishu（取即消费 · 只 Top N）
```

五条设计约束（都与「回注不是倒垃圾」有关）：

1. **只回注结论，不回注指标。** 回注的只有三类**结论**——记忆矛盾 / 标记过时 /
   改进建议；会话数、平均轮次、技能正常数这些**数字**一条都不进上下文。指标每轮
   都在变，回注它们只是把统计行搬进上下文，稀释注意力。
2. **只回注 Top N（缺省 3）。** 超出部分**不进上下文**：注入段标题里写明
   「回注了几条 / 该轮共几条」，被截断这件事本身是可见的；被截断的条目留在
   收件箱行里（留痕），不会消失。
3. **回注走既有注入通道。** 复用 `_build_injected_block` ⇒ `_prepend_user_message`
   （user 消息前缀强通道，带「这不是用户发言」的边界标记）⇒ 注入审计
   （`decision_audit`，tag 含 `review`）。**不另造第二套注入机制**：通道只有一条，
   模型才永远分得清「系统说的」与「用户说的」。
4. **取即消费。** 一批结论**只回注一次**，不会在之后每条消息里重复出现；两次复盘
   之间没人说话时只回注**最近一批**（更早的批次标记为未回注，留痕可查）。
5. **入队前按内容指纹去重。** 指纹 = `profile + kind + 正文`（
   `review_insight_inbox.item_fingerprint`）：已存在同一结论（**含已回注过的**）
   ⇒ 不重复入队，日志记 `duplicate` —— 同一句「闲置技能建议归档」每 6 小时入队
   一次，等于每 6 小时把同一条结论塞回上下文（实测收件箱里 5 行内容完全相同、
   同一结论至少回注 2 次）。内容变了 ⇒ 指纹变了 ⇒ 照常入队。

**留痕**（「注入什么 / 多少条 / 来源」必须可查）：四层

- 注入段**原文**：落注入审计（`prompt_injection`，`context_snapshot` 即模型实际看到的块）
- 收件箱行（`review_insight_inbox` 表）：`items_json`（该轮全部结论）、
  `shown_count`（实际回注几条）、`source`（复盘周期 + 生成时刻）、
  `consumed_at`（何时回注）
- 进程日志：`[review] 回注复盘结论 N/M 条 -> 模型上下文 (row=… source=…)`
- 注入段脚注：来源回显给模型

**开关（可开关 · 可摘除）**：

```yaml
deployment:
  learning_review:
    enabled: false            # 整块学习复盘（含回注）关掉
    inject_insights: false    # 只关「结论回注」这一层：不写收件箱、不产出注入段
    inject_top_n: 3           # 回注条数上限（缺省 3）
```

关掉 `inject_insights` ⇒ 回到接线前：收件箱不写、上下文里没有任何回注段，
其余流程逐字不变。`inject_top_n` 只影响**回注侧**的截断，写入侧始终有界落库
（`review_insight_inbox.MAX_ITEMS`）—— 截断与留痕是两件事。

**旁路纪律**：收件箱读写失败、配置读不到、库不可用 ⇒ 一律静默（不注入、不报错），
绝不影响复盘与消息处理主链路。收件箱与 `system_message_log` 同款：建表自愈、
TTL（7 天）+ 容量（500 行）有界。

**边界标记**：回注段落在注入块**内部**，因此自动获得既有边界标记
（`inject.marker_open` / `inject.marker_close`）与通道说明（`inject.channel_note`）——
模型据此知道这段是系统产出的上下文，不是用户本轮的要求。注入段自己的标题也重申一次
（「系统产出，不是用户发言」），脚注再说明「不是用户本轮的要求，只在相关时参考」。

**为什么持久在 DB 而不是进程内存**：网关会重启（见 6.1 的同一教训）。复盘跑完到
人类下一条消息之间可能隔着重启 —— 结论落库才回注得出去。这同时让「结论回注」在
复盘被拆成独立进程时（P3 方向）依然成立：跨进程以数据库为信号面。

---

### 6.3 独立执行体：刻印者 / 复盘者不住在网关里

**问题**：6.1 把时钟修成持久化之后，刻印与复盘仍然是**网关进程内的线程**。
线程随网关一起死 ——（a）正在跑的那一轮直接丢；（b）进程内计时只在「进程活过
一个周期」时才有意义。把排班时钟落库解决了「攒不满」，没有解决「谁在跑」。

**做法**：把两者变成**独立执行体**（``src/shepherd/process/execution_body.py``）——
一个进程、一份人格、一条排班。三件事各由一个机制负责，互不混用：

| 维度 | 来源 | 为什么 |
|---|---|---|
| **人格** | ``souls/<name>.md``（**只读**框架 SOUL） | 刻印者/复盘者的人格必须随框架走。可写 = 可自我污染（记忆偏见），故与凭据同级纳入写保护（``security/self_guard.py``）；只读入口见 ``soul_registry.py`` |
| **身份** | 归属 profile（模型 / 凭据 / 技能目录） | 「以谁的身份执行」复用 ``cron.executor`` 的归属环境加载 —— 全框架只有一份实现；人格来自框架、身份来自部署，换部署不换人格 |
| **排班** | ``execution_body_slots``（落库的槽位） | 线程随进程死 ⇒ 没人知道「刚才那几轮没跑」；槽位落库后**停机期间的缺口是可计算的** |

```
独立进程（shepherd-body run imprint|review）
  ① 读只读人格（缺失 ⇒ 不跑，不假装有人格）
  ② 按归属 profile 重建身份
  ③ 排班：首次即跑 / 网格锚定 / 漏跑补执行
  ④ 每个槽位跑完落库（失败也落库）
```

**排班三条语义**（``plan_body_run``，纯函数）：

1. **首次启动即跑一轮**。执行体是这份职责**唯一**的承担者；进程刚起来先空等一个
   周期，等于把「刚重启」变成「又没跑」——那正是线程版的老毛病。
2. **网格锚定**：下一槽位 = 上槽位 + 周期（**不是** ``now`` + 周期）。锚在 ``now``
   上会让「晚起一分钟」永久顺延，节律越漂越远。
3. **漏跑补执行**：停机期间到点的槽位在恢复后补跑，一次最多 ``catch_up_max`` 个
   （保留**最近**的几个 —— 旧的复盘早被新的覆盖）；被放弃的数量写进 ``dropped``：
   **没跑这件事本身要留痕**，不能静默。

**与网关解耦（不留「顺手做」的路径）**：职责一旦移交独立执行体，网关那一侧就
**不应该**再跑同一件事 —— 两处并行 = 两套排班各写一份状态。网关内循环用
``adopted_by_independent_body(<body>)`` 自查，命中即整轮跳过。

**可开关 · 可摘除**：每个执行体一个独立开关，互不影响。

```yaml
deployment:
  execution_bodies:
    imprint:
      enabled: false          # 缺省关：关着时本模块一行都不会被执行
      interval_hours: 6
      catch_up_max: 3
    review:
      enabled: false
```

缺省全关 ⇒ 既有路径（网关内线程 + 各自的 ``enabled`` 开关）**逐字不变**；
要移交就把执行体的 ``enabled`` 打开、把网关内那一路关掉。两个执行体可以只移交
其中一个。移除本模块（或删掉 ``shepherd-body`` 入口）不影响任何既有流程。

**与既有「分身（具现）」的区别**：分身是**按需**具现、有额度与号数、面向「替本体
做事」；执行体是**常驻定时**、无人格之外的对外身份、面向「替框架做功课」。
前者是治理对象，后者是排班对象 —— 不复用同一套治理，避免把定时功课算进额度和号数。

> 这两类身份的取舍依据，以及「什么时候该统一、什么时候该分开」的总判据，
> 见[定时与自主调度](scheduling.md) §1.2 / §1.3（触发轴 / 身份轴 / 载体轴）。

---

### 6.4 刻印：一次读会话 ⇒ 两个出口（并产出，不并判定）

**问题（两件独立的事，一个根因：材料只读了一次，回执却押在会话语义上）**

- **刻印挂在会话同步路径上**：它调 LLM。LLM 慢或挂住 ⇒ **用户这一轮被拖住**。
  记忆是资产，但「提取记忆」不该成为对话的一环。
- **同一份材料被读了两遍**：刻印已经把整段会话读出来了，技能自举（§四）却另起
  一条扫描路径去读轨迹。同一份材料上的两件事，没有理由排成两趟。

**做法 ①：两个出口（并产出，不并判定）**

```
一次读会话 ─┬─▶ 出口 A：事实记忆（既有记忆闸门路径）
            └─▶ 出口 B：技能候选（候选队列）
```

三条不可动摇的边界：

| 边界 | 为什么 |
|---|---|
| **出口 B 失败绝不影响出口 A** | 记忆是资产，候选只是线索。候选队列自建表、自开连接，与记忆存储互不依赖 |
| **候选 ≠ 技能** | 刻印**只产候选**：进队列、不建技能。生成仍走既有「生成 ＋ 审批」路径，人仍然在环上 |
| **聚合提炼留在复盘** | 单次会话里的一时做法**不算模式**；跨 ≥ ``min_sessions`` 次**独立会话**重复出现才够格。候选按会话指纹去重计数，同一会话重复刻印**不涨数** |

**做法 ②：异步化（不阻塞会话）＋ 失败降级**

刻印整段经派发器（``gateway/imprint_async.py``）：

- **宽限期**（``grace_seconds``，缺省 0.25s）内跑完 ⇒ **原样交回结果**
  （回执时序与接线前一致）；超出 ⇒ **转后台继续跑**，会话这一段立即返回。
  宽限期是「快路径保序」的机制，**不是**「等刻印跑完」。
- 转后台的那一次**照样跑完**（不是取消），也照样把回执投出去 —— 只是晚一点。
- **失败降级**：失败 / 超时 ⇒ **静默降级**（一行 WARNING），**绝不**因刻印问题
  中断或拖慢用户对话。

**做法 ③：抽取可换更便宜的模型（默认不变）**

抽取是**结构化任务**（``predicate | object | category | confidence``），不需要强模型：
``memory.imprint.model`` 可指向更便宜的模型。缺省空串 = 与主模型同源 ——
调用形状与接线前**逐字一致**（不多传参数）。

**做法 ④：A2A 回合默认不刻印（issue #108）**

牧笛（Flute）入站 / 对端是另一个智能体的回合（判据 ``_inbound_is_a2a``，见
``gateway/core.py``）**默认不刻印**：出口 A 与出口 B 都不跑，也不发「💾 记住 N 条」
回执 —— 对端的请求 / 子 Agent 摘要不属于本 profile 的长期记忆。跳过时留一行
``[imprint] skipped — A2A angle``（print 级，journald 可见）。
人类回合（飞书等）不受影响。开关 ``memory.imprint.on_a2a`` 设为 ``true`` 恢复
旧行为。

**配置（可开关 · 可摘除）**

```yaml
memory:
  imprint:
    enabled: true            # 刻印异步化（关 ⇒ 同步等待的旧路径，异常语义同前）
    skill_candidates: true   # 出口 B（关 ⇒ 只产出口 A；记忆写入/去重逐字不变）
    on_a2a: false            # A2A 回合是否刻印（缺省关；开 ⇒ 旧行为）
    model: ""                # 抽取模型（空 = 主模型）
    min_sessions: 3          # 跨几次独立会话才算模式
    min_confidence: 0.6      # 候选阈值
    max_candidates: 3        # 单次刻印候选上限（限流，不是质量门）
    grace_seconds: 0.25      # 同步等待上限（超出即转后台）
    timeout_seconds: 60.0    # 后台任务的硬超时
```

三个开关**互相独立**：关异步化不影响出口 B，关出口 B 不影响出口 A，关 A2A 刻印
不影响人类回合。缺省值单一真源 = ``config_loader.DEFAULT_CONFIG['memory']['imprint']``
（开关命名遵循「功能开关规范」：``<域>.<功能>.enabled`` ⇒ 也可用
``load_feature_flag`` 直接查）。

> ⚠️ 别把这里的 ``enabled`` 理解成「关掉刻印」：刻印**照常产出**（生长不可关），
> 它关的只是**异步化这一层** —— 关闭语义是「回到接线前」。

---

### 6.5 技能沉淀闭环：候选 → 个人 L3 → 校准 → 版本（0.3.1 / #105）

**问题**：候选队列（§6.4 出口 B）此前**只写不读** —— `aggregate()` / `pending()` /
`mark_status()` / `stats()` 在模块外没有调用方，复盘里的技能自举只报告、不生成
（#105）。技能永远不会自动生成，也谈不上复盘校准与回滚。

**做法**：把候选接到个人 L3 技能沉淀闭环上 —— **生成 → 校准 → 版本 → 回滚**。
不做 L2 团队复盘、不做 L2 晋升审批、不改 handoff（L3）。

```
skill_candidates (pending, 本 profile)
   │  证据门槛：跨 ≥ min_sessions 次独立会话（session_digests 去重计数）
   ▼
SkillPromoter.promote_pending()          ← 个人复盘 Step 2.6 旁路调用
   ├─ 已生成过同一 (profile, pattern) ──▶ skipped（already-generated），候选收敛
   ├─ 同名活跃技能（L3 / L2 / L1）     ──▶ skipped（active-skill-exists），不覆盖
   ├─ 生成 / 写盘失败 / LLM 异常        ──▶ failed，候选**保持 pending**（下轮重试）
   └─ 成功 → 原子写 <L3>/<skill>/SKILL.md（source_type=generated）
              ──▶ 候选 promoted + skill_revisions(action=generate) + skill_promotions 台账
```

**证据门槛与「单次不算数」**：只消费本 profile 的 `status='pending'` 且
`session_count >= min_sessions` 的候选（`aggregate(profile_id=...)` 已按门槛筛选）；
单次会话（`session_count=1`）不生成。handoff 的 candidate delta 证据在 L3 卡之前
**先只支持已有的 `session_digests` 证据**（不在本卡伪造 handoff 入口）。

**去重 / 幂等**：

- 同一 `(profile_id, pattern)` 已经生成过 ⇒ 不再生成（`skill_promotions` 里
  `status='generated'` 的台账是幂等依据，另一 `user_id` 的同 pattern 候选行也收敛）；
- 已 `promoted` 的候选不重复消费（聚合只读 `pending`）—— 重复 tick 不重复生成、
  不重复写文件、不重复追加版本记录；
- **已有同名活跃技能时的行为 = 跳过并记录**（不是合并候选证据）：任何一层
  （本 profile L3 / L2 共享 / L1 内置）已有同名活跃技能或目标目录已存在 ⇒
  候选标记 `rejected` + `skill_promotions` 记一条 `skipped`（原因
  `active-skill-exists:<name>`），**不覆盖**旧技能（跨层重名会让网关启动预检直接拒绝）。

**写入与失败语义**：

- 落点只能是**当前 profile 的私有 L3 目录**（`skills_dir` / `$SHEPHERD_HOME/profiles/<id>/skills`）；
  传入 L2 共享 / L1 内置 / 别的 profile 目录 ⇒ `ProfileScopeError`（拒绝，不落盘）；
- 写文件**原子**（同目录临时文件 + fsync + rename），失败清理临时文件与新建空目录，
  不留半截技能；
- 生成复用既有 `SkillAutoCreator`（模板 / 可选 LLM 路径）的技能格式：frontmatter
  带 `name`（= 目录名）、`shepherd_category: capability`、`source_type: generated`、
  `source_pattern`、`evidence_digest`、`evidence_sessions` —— 生成物通过
  `ContractValidator` 严格校验并可被 `SkillLoader` 发现；
- 失败（LLM 异常 / 生成内容不合法 / 写盘失败）⇒ 候选**保持 `pending`** + 追加一条
  `failed` 台账（原因可查），不静默丢失候选。

**复盘校准：只允许四动作，每次动作追加一条版本记录**

| 动作 | 行为 | 约束 |
|---|---|---|
| `keep` | 保留（内容不变，留一条版本记录） | 目标必须在本 profile L3 活跃存在 |
| `rewrite` | 改写 SKILL.md | 重新校验技能仍在本 profile L3；写回**仅限该目录**；frontmatter 的 `name` 必须与技能名一致 |
| `archive` | 移入 `<L3>/_archived/<name>` | **不物理删除**；活跃视图消失（装载器跳过 `_archived`），文件与历史仍在 |
| `merge` | 合并本 profile 内的 L3 技能 | 只能合并**本 profile L3** 的来源技能（L2 / 别的 profile 的来源拒绝）；来源技能归档保留，正文与来源轨迹附到目标技能 |

- 全部动作必须带显式 `profile_id` + 目标技能名 + 触发来源（复盘 run / owner 显式调用）；
  空 profile 抛 `ProfileScopeError`，跨 profile 目标不可见（返回 `applied=False`，不修改）；
- 每次动作追加一条 `skill_revisions` 行：动作 / 时间 / profile / skill / 触发来源 /
  复盘 run / 来源候选与证据 digest / 变更前后内容 digest / **内容快照**（回滚用）/
  归档或合并来源轨迹；**只增不覆盖**历史；
- **回滚**：默认恢复到「最近一条与当前磁盘内容不同的版本快照」（上一版），也可指定历史
  revision id；回滚本身也追加一条 `action='rollback'` 记录（不物理删除）。归档后回滚
  会把文件写回活跃目录（归档副本保留）；
- 自动判定 keep / rewrite / archive / merge 的 LLM 决策**不在本卡**：复盘侧通过
  `learning/skill_revisions.py::calibrate` / `apply_calibration_decisions` 调用。

**存储**：`memory.db` 自愈建表（`CREATE TABLE IF NOT EXISTS`，只加不删），不改
`memory_schema_max`、不改 `flow.db` schema：

- `skill_revisions` —— 追加式版本记录（校准 / 生成 / 回滚）；
- `skill_promotions` —— 候选消费台账（generated / skipped / failed + 原因 + 证据 digest +
  关联 revision id）。

**复盘接线（`gateway/learning_task.py` Step 2.6）**：

- 个人复盘 tick 里增加候选沉淀步骤（在技能自举扫描、业务线分析之后，构建报告之前）；
- 与 Step 2.5 同款**旁路纪律**：整段失败只记日志（`skill_promotion_error` 进 trace），
  绝不影响复盘主链路（`CuratorReflector` / 消息 / 收件箱照常）；
- 报告与结论收件箱体现本轮**生成 / 跳过 / 失败数量与技能名** —— 仅在确有实质内容
  （>0）时出现，避免定时噪音；trace 事件行带 `skill_promotion` 计数。

**L1 范围边界（不做的事）**：不做团队复盘（L2）、不做 L2 晋升审批（L2）、不改
handoff candidate delta（L3）、不做自动 LLM 校准判定；不删除任何技能文件；不新增
API 权限、不新增对外端点、不暴露密钥或完整对话。

---

### 6.6 团队复盘 scope 与 L2 晋升审批（0.3.1 / L2）

**目标**：在**同一个 review 执行体**里区分 `scope=personal` 与 `scope=team`，
在显式配置的主控 profile（controller）上按天生成团队复盘并投递主控收件箱；
同时落地「L2 晋升由团队复盘提名 + owner 显式审批」的保守闭环。
**不做** handoff candidate delta（L3）、**不做**自动晋升、不改 L1 个人候选/校准语义。

#### 6.6.1 scope 与执行体（同一人格 / 同一套调度）

- 复用 `process/execution_body.py::BODY_REVIEW` 与现有复盘配置真源
  （`deployment.learning_review`），**不新增第二个执行体 / 第二个复盘 owner /
  第二套配置真源**；在 `deployment.learning_review` 下增加 `team` 子块。
- `available_review_scopes(profile)`（`learning/team_review.py`）：缺省只有
  `personal`；仅当 `team.enabled` 为真且当前 profile 正是 `team.controller_profile`
  时返回 `["personal", "team"]`。关闭 / 非 controller ⇒ 既有 personal-only 路径
  逐字不变。`learning_task.review_scopes_for()` 是 review 循环侧的唯一读口。
- 同一轮 tick：controller 先跑个人复盘（既有主链路），之后执行 team 步骤
  （`learning_task._maybe_run_team_review`）。team 步骤**旁路纪律**：独立每日闸门、
  整段失败只记日志，绝不影响个人复盘主链路（与 Step 2.5 / 2.6 同款）。
- 个人复盘触发判据（新会话阈值/节流）不因 team 步骤改变；team 步骤有自己独立的
  每日闸门（个人静默日也能按天产出团队复盘）。

#### 6.6.2 作用域边界：仅 controller、按天、只读团队级资产

- **仅 controller profile 可执行**：`run_team_review` 在非 controller 调用时
  **fail closed**（`TeamScopeError`），并在 `learning_events` 写一条拒痕
  （`event_type=team_review_scope_audit`，`profile_id=调用者`，
  `{scope: team, outcome: denied, reason, controller_profile}`）；
  controller 未配置（空串）同样拒绝并留痕。显式调用但 `team.enabled=false`
  则拒绝（`team-review-disabled`，不写痕）。
- **按天最多一次**：同一自然日重复 tick ⇒ `skipped (same-day)`，不重复执行、
  不重复投递；跨日可补一次（`interval_hours` 默认 24 作为最小间隔约束，未满时
  `skipped (throttled)`，当天稍后满间隔后补跑）；多日漏跑只补一轮，不按天数补多轮。
  时钟持久化在 `learning_events` 的 `team_review` 行（重启不重置）。
- **输入边界（只读团队级共享资产 / 聚合 / 显式提名）**：
  - 共享 L2 技能目录（`$SHEPHERD_HOME/skills`）的盘点：技能名、内容摘要、
    `source_type` 分布、`.usage.json` 使用计数、异常（缺 SKILL.md / 名称非法 /
    名称不一致 / 重复名 / usage 文件损坏）；
  - 团队审计记录（本模块自己的 `team_review` 行，用于变更比对）；
  - 已提交的晋升提名**元数据**（`skill_promotion.pending_promotions()`：
    技能名、来源 profile、证据摘要/门限计数、approval_id，不含证据正文/笔记）。
  - 🔴 **不得读取**任何 profile 的私有记忆、私有会话内容、私有 L3 技能或私有
    复盘收件箱；团队复盘不得替个人复盘清理个人记忆。
- **投递**：结论只进 **controller 的 review-insight 收件箱**（复用
  `gateway/review_insight_inbox.deliver`，`kind=suggestion`）+ 团队审计/知识记录
  （`learning_events` 的 `team_review` 行，`summary_json.scope="team"`，含
  report_text / findings / inventory / pending_promotions / delivered / inbox_row）。
  **不群发**给其他 profile，不直接修改其他 profile 的收件箱/记忆/技能。
- **无实质发现**：`substantive=false` ⇒ `findings_summary="无"`、
  `report_text` 明确写「无」，**静默不投递**（同一眼静默纪律），只在审计行留痕。
  实质发现判据 = 共享资产异常 ∪ 共享 L2 变更（新增/变更/移除/首次基线）∪
  待审批晋升提名；纯盘点数字本身不算发现（避免定时噪音）。

#### 6.6.3 L2 晋升提名 + owner 显式审批（保守闭环）

模块 `learning/skill_promotion.py`；存储 `memory.db` 自愈建表（只加不删，不改
`memory_schema_max` / `flow.db` schema）：`skill_promotion_requests`（请求元数据 +
证据摘要 + 状态 + approval_id）与 `skill_promotion_events`（追加式审计）。

```
显式提名（team review / owner_explicit）
   │  证据门槛（默认 2，配置 deployment.learning_review.team.min_evidence）
   ├─ ≥2 个独立 profile 成功使用证据 或 ≥2 条独立验收证据
   ├─ 无未解决反例（is_counterexample / failure 且未 resolved ⇒ 拒绝）
   ├─ 同 profile 重复证据只算 1；同 verification_id 重复只算 1
   ├─ 证据格式非法 / 为空 ⇒ 明确拒绝 + 审计（state=rejected_evidence）
   └─ 源技能必须在本 profile 私有 L3 存在，revision 摘要须一致（否则拒绝）
   ▼
待审批请求（state=pending_approval）
   │  复用 approval/engine.py 的 approval_requests 表（action=skill.promote_l2,
   │  P1，target=L2:<skill>，status=pending）；同为待审批时重复提名幂等
   ▼
decide_promotion(request_id, decision, decided_by=...)
   ├─ 审批人判据：admin 角色（platform-admin / skill-admin）或显式 controller；
   │  被提名技能所属 profile 不能自批（除非它本身就是 owner 且显式操作）⇒
   │  越权 ⇒ 拒绝（unauthorized_approver 事件），请求保持 pending_approval
   ├─ reject  ⇒ state=rejected + 审计，不改动 L2/L3
   ├─ approve ⇒ 同名 L2 技能已存在 ⇒ state=conflict + 审计，不覆盖
   └─ approve 且无冲突 ⇒ 仅**复制**到共享 L2（原子落位；写 promotion.json 保留
      来源 profile / 证据引用 / 版本摘要 / approval_id / approved_by）
      个人 L3 原件保留；审计追加 approved + published
```

- **证据必须显式提供**：不从私有会话内容/记忆/收件箱自动抓取证据；每条证据含
  独立 profile 或验收标识、时间、结果（success/failure）、是否反例与是否已解决。
- **绝不自动晋升**：team review 只汇总待审批提名摘要（只读元数据），不创建晋升、
  不审批；任何晋升都必须经过显式 `decide_promotion` 决策。
- **不删除技能**：任何路径都不物理删除 L2/L3 技能；拒绝/冲突只记审计。
- **与 L3 handoff 的边界**：本卡不做子智能体 handoff candidate delta，不新增
  candidate 表/写入入口；证据只来自**显式提供**的证据列表（handoff 证据接入属 L3）。
- **配置**（单一真源 `config_loader.DEFAULT_CONFIG`，关闭即回到 personal-only）：

```yaml
deployment:
  learning_review:
    team:
      enabled: false             # 缺省关：关 ⇒ personal-only 路径逐字不变
      controller_profile: ""     # 显式指定主控 profile；空串 ⇒ team scope fail closed
      interval_hours: 24         # 每日最小间隔（按天最多一次 + 跨日补一次）
      min_evidence: 2            # 升 L2 证据门槛
```

**L2 范围边界（不做的事）**：不做 handoff candidate delta（L3）；不做自动晋升；
不改 L1 个人候选/校准语义；不新增对外 API 端点/权限；不暴露密钥或完整对话；
不改 `flow.db` schema；`memory.db` 新表沿用自愈 DDL + 只加不删。

---

### 6.7 handoff candidate delta：验收通过才入沉淀队列（0.3.1 · L3）

**问题**：子智能体在 handoff 里说「我学到一条做法 / 一条事实 / 一段经验」，此前
没有任何承载；要么只能明文写进 summary（不可结构化、无证据、无人校验），要么越过
验收直接写共享记忆 / L3 技能 —— 两者都不可接受。

**做法**：把「候选」与「应用」拆成两段，中间卡一道**验收**。

```
子智能体 handoff manifest.candidate_delta（可选，schema 见 agent-branches §14.6）
   │  提交阶段：**只随 handoff 持久化**（delivery_manifests.manifest_json）
   │           入队数 = 0；不写 skill_candidates / 记忆 / 技能文件
   ▼
验收（flow/agent_branch_acceptance.review）
   ├─ reject / undecidable / 未验收 / 返工未复审 ⇒ 永不入队（只留审计）
   └─ verdict=pass ⇒ branch accepted ⇒ enqueue_handoff_delta(...)
        ├─ skills      → 既有 skill_candidates（L1 候选队列；source='handoff'，
        │                  source_ref=delivery_id，digest=session_digest(delivery,profile)）
        ├─ memories    → candidate_delta_items(kind=memories)   ┐
        ├─ experiences → candidate_delta_items(kind=experiences)┘ 待复盘消费
        └─ 台账 candidate_delta_enqueues：幂等键 (profile_id, delivery_id)
```

- **目标 profile 只取 `run.owner_profile`**：空 profile ⇒ `failed` +
  `owner_profile_missing`（fail closed，**不**回退到当前进程 profile，不跨 profile
  读写）；`profile_id` 空的一律读不到（`skill_candidates.pending(profile_id="")` 等）。
- **幂等**：同一 handoff 重复读取 / 重复验收（同 verdict 200 `deduplicated`）/ 重复
  调用入队 ⇒ 不新增行、不涨 `session_count`、不再追加事件（返回 `enqueued` +
  `deduplicated=true`）。
- **入队失败不回滚验收**：`memory.db` 不可用、写队列异常 ⇒ 验收照常 accepted；
  回执 `candidate_delta.status=failed` + `reason`，追加 `handoff.candidate_delta`
  事件（`retryable=true`），台账 `candidate_delta_enqueues.status=failed` +
  `attempts` 递增，后续可重试（重试成功即 `enqueued`，候选行 `INSERT OR IGNORE`
  不重复）。
- **不越界**：不在此生成 L3 `SKILL.md`、不写共享记忆 / L2；技能只进既有 L1 候选
  队列（由 L1 promoter / 复盘继续消费：重复 accepted 同一 `pattern` 累加独立
  `session_digests`，达 `min_sessions` 后 `aggregate` 可消费）；记忆 / 经验只进
  `candidate_delta_items` 等待复盘/L1 侧接入（本卡不消费）。
- **存储（无 schema 迁移）**：`memory.db` 自愈建表 `candidate_delta_items` /
  `candidate_delta_enqueues`（`CREATE TABLE IF NOT EXISTS`，只加不删，不动
  `memory_schema_max`）；`skill_candidates` 只加不删自愈两列
  `source`（缺省 `imprint`，存量行不变）/ `source_ref`（缺省空串）。
  `flow.db` **未改动**。
- **可观测**：`POST /v1/agent-branches/{branchId}/review` 回执新增
  `candidate_delta = {status, reason, profile_id, skills, memories, experiences,
  deduplicated}`（`status ∈ enqueued|skipped|failed`；未 accepted ⇒ `skipped` +
  `verdict_not_accepted`，幂等重放 ⇒ `skipped` + `deduplicated`）；run 的
  `agent_events` 追加 `handoff.candidate_delta`（payload 含 `delivery_id`、
  `branch_id`、`acceptance_id`、计数、`retryable`）。
- **读侧**（运维 / 复盘消费）：`list_delta_items(profile_id, kind=...)`、
  `enqueue_state(profile_id, delivery_id)`、`list_failed_enqueues(profile_id)`
  —— profile 参数必填，空 ⇒ 空结果 / `None`（不跨 profile）。
- **验证**：`tests/test_handoff_candidate_delta.py`（见 `agent-branches.md` §15.6）。

**L3 范围边界（不做的事）**：不生成 L3 `SKILL.md`、不做 L3 技能校准 / 晋升、不改
L1 候选消费阈值与 L2 晋升审批逻辑、不改 `flow.db` schema、不新增对外 API 端点或权限。

---

### 6.8 证据化学习审查：三路沉淀共用「下次该怎么做」的决策（0.8.0 · #134 设计，已落地 M1–M5）

前面的六节把「沉淀管道」各自接通了（刻印出口 A/B、候选队列、L1 沉淀、L2 晋升、handoff
delta、团队复盘），但每条管道的**判据各自为政**：信号（一次纠正、一次失败、一次版本变化）、
证据、建议混在一起，没有统一的「这条改动凭什么值得写、写到哪、怎么复查、后来有没有用」。

0.8.0 的 #134 设计给三路生产者一个**共用的决策层**：把「What should the agent do differently
next time?」做成一条带证据、可比较、可复查、可追踪结果的**学习提案**（`LearningProposal`）——
先建议、默认只读、opt-in；不替换本章任何既有闭环（刻印 / 候选 / 沉淀 / 晋升 / 团队复盘均
照旧），只是在它们之上补「信号 → 验证 → 归属 → 比较 → 六动作 → 结果 / 抑制」这一段。
要点：

- 六类信号闭集 + **观测去重**（同一会话 / 任务的多份摘要只算一次观测，复用 `session_digest`）；
- 主张分 **偏好 / 设计意图** 与 **行为断言**（后者必须有权威证据、反例、版本、复查条件）；
- 价值评估**只排序**；能可靠防错时**确定性检查优先于记忆 / 技能**；
- 归属边界：scoped memory / skill / KB / task record / check，**一条程序一个真源**；
- 比较只搜调用者可见材料，动作闭集 `create / update / merge / reference / supersede / decline`；
- 结果追踪区分 retrieved / applied / outcome，同证据被拒的建议保持抑制；
- 三张新表落 `memory.db` 自愈 DDL（不改 `flow.db` / 不占迁移号），零 HTTP 契约变更，本地 CLI 决策。

完整规格、数据模型、灰度回滚与 M1–M6 拆解见 [学习审查：基于证据的改进决策](learning-review-evidence.md)。

---

## 七、关键决策

| 决策 | 理由 |
|---|---|
| 用「闭环」（沉淀 + 校验 + 反馈）而非单点自动沉淀 | 自动沉淀会把噪声固化；校验与反馈是不可省略的一半 |
| 冲突裁决用「置信度 + 来源可靠性」排序，而非后写覆盖 | 覆盖隐含"新的总是对的"，让判断退化为默认假设 |
| 技能自举判据是「重复的工具组合」 | 单次成功可能是巧合；重复才是稳定路径的证据 |
| 自动生成的技能默认 L3 且标注来源 | 未经其他智能体验证的产物不应直接进共享层；来源标记让清理有据 |
| 跨视角矛盾默认建议「升级共享层」 | 多智能体场景里，画像分片更常见的原因是隔离而非真冲突 |
| 复盘产出人可读报告 | 结论要能被行动，不能只沉淀成数据 |
| 复盘时钟持久在 DB（事件表），而非进程内存 | 内存计时会被重启打断；重启即归零的节流形同没有 |
| 复盘判据 =「有新会话 ≥ 3」且「距上次复盘 ≥ 一个周期」 | 「到点」只说明可以检查，不等于必须复盘；1-2 条会话撑不起整轮分析，只会产出那条不变的统计行 |
| 「有实质内容」按「至少一条见解」判据，指标行单独不成条 | 每轮都生成的统计行是噪声而非发现；沉默即无事 |
| 刻印**并产出、不并判定**：一次读会话 ⇒ 事实记忆 ＋ 技能候选两个出口 | 同一份材料读两遍没有理由；但两个出口的**性质不同**（资产 vs 线索），失败必须隔离、判定必须分开 |
| 刻印**异步化**（宽限期内同步、超出转后台）而不是「后台队列」 | 要改的是「不许拖住会话」，不是「换个地方排队」；宽限期让**快路径**保住既有回执时序，慢路径才让路 |
| 刻印失败**静默降级** | 记忆提取是增益；增益出问题时的正确反应是少一点增益，而不是把对话本身拖坏 |
| 抽取模型**可换小的**、默认不动 | 抽取是结构化任务（字段化输出），强模型的能力溢价用不上；「可换」与「已换」是两件事，缺省保持现状 |
| 个人复盘读/写严格限本 profile（未传 profile 即 fail closed） | per-profile 调度配实例级输入 = 跨 profile 泄漏（#89）；空 profile 不得匹配无归属旧行 |
| 跨 profile 清理只有显式授权入口（platform-admin）且逐 profile 留痕 | 个人复盘不该有能力改别人的记忆；未授权必须拒绝并留痕，不能静默退化成实例级 |
| 实例级技能使用量不作为个人复盘判断依据 | 审计库 / `.usage.json` 没有 profile 维度；个人复盘只评估私有 L3 且不出闲置判定，判定留给 L1/L2 |
| 候选沉淀落点只认当前 profile 私有 L3（写 L2 / 别的 profile 目录抛 `ProfileScopeError`） | 生成即落盘就必须 fail closed：错 profile 落盘 / 跨层重名比不生成更糟 |
| 已有同名活跃技能时**跳过并记录**（候选 `rejected` + skipped 台账），不覆盖也不合并证据 | 自动升级会动到人工维护的技能与跨层重名底线；跳过留痕可事后人工处理 |
| 同一 `(profile_id, pattern)` 只生成一次，台账即幂等依据 | 定时复盘反复 tick，不去重就是重复造技能 + 版本噪音 |
| 失败（LLM / 生成不合法 / 写盘）保持候选 `pending` | 一次抖动不该永久丢候选；下轮复盘自然重试 |
| 校准只允许 keep / rewrite / archive / merge 四动作，归档移入 `_archived/` 不删除 | 技能文件是用户资产；撤销靠回滚（追加记录），不靠删除 |
| 版本记录 / 台账落 `memory.db` 自愈表（不改 schema 版本与 `flow.db`） | 学习回路产物同库；避免为 append-only 表扩迁移面 |
| 回滚 = 恢复到「最近一条与当前内容不同的快照」，回滚本身也追加记录；L1 不自动用 LLM 判定校准动作 | 审计链只增不减；自动校准判定留待后续卡 |

---

## 八、代码位置

- `src/shepherd/learning/conflict_detector.py` — 记忆冲突检测与解决
- `src/shepherd/learning/skill_autocreator.py` — 执行轨迹扫描与技能生成
- `src/shepherd/learning/skill_candidates.py` — 刻印**出口 B**：技能候选识别 ＋ 候选队列（只产候选，不建技能）
- `src/shepherd/learning/skill_promoter.py` — **候选消费**：聚合本 profile 达标候选 → 生成 SKILL.md 落个人 L3（去重 / 冲突跳过 / 失败留 pending / 原子写）
- `src/shepherd/learning/skill_revisions.py` — **复盘校准 ＋ 追加式版本记录**：keep / rewrite / archive / merge / rollback（`skill_revisions` + `skill_promotions` 表）
- `src/shepherd/learning/curator_reflector.py` — 会话复盘与有效性评估（profile 限域写路径、实例级指标不作个人判定）
- `src/shepherd/learning/profile_scope.py` — 学习复盘的 profile 作用域：授权关口 + 逐 profile 审计（`profile_scope_audit`）
- `src/shepherd/learning/team_review.py` — **团队复盘 scope**（仅 controller / 按天 / 只读共享 L2 / 审计 + controller 收件箱投递 / 无发现显式「无」）
- `src/shepherd/learning/skill_promotion.py` — **L2 晋升提名 + owner 显式审批**（证据门槛 / 反例阻断 / 复用 approval 引擎 / 复制到 L2 保留 L3 / 同名冲突不覆盖 / 追加式审计）
- `src/shepherd/gateway/imprint_async.py` — 刻印**异步化**（宽限期 / 转后台 / 失败降级）+ ``memory.imprint`` 配置读取
- `src/shepherd/gateway/learning_task.py` — 周期触发、复盘时钟（持久化）、产物门控、结论抽取
- `src/shepherd/gateway/review_insight_inbox.py` — 复盘结论收件箱（结论 ⇒ 上下文的中转 + 留痕）
- `src/shepherd/soul_registry.py` — 框架内置 SOUL 的**只读**注册表（人格分层：框架层 vs profile 层）
- `src/shepherd/process/execution_body.py` — 刻印者 / 复盘者的**独立执行体**（只读人格 + 归属身份 + 槽位排班 + 漏跑补执行）
- `src/shepherd/learning/contradiction_detector.py` — 跨视角矛盾检测
- `src/shepherd/memory_backend.py` — 记忆存储（事实与轨迹的数据源）
- `src/shepherd/skills/` — 生成技能的落盘位置

---

## 九、验证方式

```bash
# 学习闭环：冲突 / 技能自举 / 复盘 / 矛盾
python3 -m pytest tests/ -k "conflict or autocreator or curator or contradiction" -q

# 复盘任务：时钟持久化 / 产出门控 / 平均轮次口径
python3 -m pytest tests/test_learning_review_clock.py -q

# 复盘触发判据：有新会话 ≥ 3 才复盘 / 最多 6h 一次 / 无会话不跑
python3 -m pytest tests/test_learning_review_trigger.py -q

# 结论回注：复盘结论 ⇒ 上下文（Top N / 边界标记 / 留痕 / 可开关）
python3 -m pytest tests/test_review_insight_injection.py -q

# 通道分离（注入 → 模型 与 出站 → 人类 的文案键不得相交）
python3 -m pytest tests/test_injection_channel_audit.py -q

# 独立执行体：只读人格 / 身份接线 / 独立进程 / 漏跑补执行 / 缺省不回归
python3 -m pytest tests/test_execution_body.py -q

# 刻印：异步不阻塞 / 失败降级 / 两出口隔离 / 只产候选 / 抽取模型可配 / 不回归
python3 -m pytest tests/test_imprint_async.py -q

# 出口 B 候选队列：记账（独立会话去重）/ 阈值 / 失败隔离 / 不建技能
python3 -m pytest tests/test_skill_candidates.py -q

# profile 隔离止血：双 profile 会话/记忆/候选/收件箱 + 跨 profile 授权与审计
python3 -m pytest tests/test_learning_profile_isolation.py -q

# 技能沉淀闭环：候选 → 个人 L3（双 profile 隔离 / 门槛 / 幂等 / 同名跳过 / 失败留 pending / 复盘接线）
python3 -m pytest tests/test_skill_promotion.py -q

# 复盘校准与追加式版本：keep/rewrite/archive/merge + rollback + 跨 profile fail closed
python3 -m pytest tests/test_skill_revisions.py -q

# 团队复盘 scope：仅 controller / 按天 / 不读私有 / 只投 controller 收件箱 / 无发现静默
python3 -m pytest tests/test_team_review_scope.py -q

# L2 晋升提名 + owner 显式审批：证据门槛 / 反例阻断 / 越权拒绝 / 冲突不覆盖 / L3 保留
python3 -m pytest tests/test_skill_promotion_l2.py -q

# 配置事实表（同步再生成后比对）
python3 scripts/gen-config-table.py --check

# 全量
python3 -m pytest tests/ -q
```

手工路径（学习闭环）：写入两条互相冲突的事实 → 检测器应报冲突、裁决器应按置信度/来源给出结论；构造一段重复的工具组合轨迹 → 自举器应产出候选技能且默认标为 L3、来源为生成；把一条结论条目投进复盘结论收件箱 → 下一条入站消息的注入块里应能看到它（且只回注 Top N 条、只在有结论时出现）。

手工路径（独立执行体）：把 ``deployment.execution_bodies.review.enabled`` 打开 →
``shepherd-body show review --print-soul`` 应打印只读人格摘要与归属身份；
``shepherd-body plan review --now '<未来时刻>'`` 应给出 ``catch-up`` 且补跑槽位在
上限之内；``shepherd-body run review --once`` 在独立进程里跑一个周期并把槽位落库；
此时网关内的复盘循环应**自己让路**（``adopted by an independent execution body``）。

手工路径（刻印双出口）：把 ``memory.imprint.skill_candidates`` 打开 → 跑一轮对话 →
候选队列里出现该会话识别出的候选（``session_count=1``），且**技能目录里没有任何新文件**；
换一个新会话重复同一套做法 → ``session_count`` 涨到 2（同一会话重复刻印不涨）；
把 ``memory.imprint.grace_seconds`` 压到 ``0`` 再跑 → 会话照常返回，日志出现
「转后台继续」；把 ``memory.imprint.model`` 指向另一个模型 → 抽取走那个模型，
不写配置时调用形状与接线前一致。

手工路径（技能沉淀闭环）：往某 profile 的候选队列写入跨 ≥ 3 个独立会话的同一
pattern 候选 → 跑一轮个人复盘 tick → 该 profile 私有 L3 出现 `SKILL.md`
（`source_type: generated`、带证据 digest），候选状态 `promoted`，`skill_revisions`
有 `generate` 记录；另一 profile 的 L3 / 候选 / 版本记录不变。再 tick 一次 → 不重复
生成。放一个同名技能到 L3 或 L2 → 候选变 `rejected` 且 `skill_promotions` 记
`skipped`，旧文件内容不变。对已生成技能调用 `calibrate(profile, skill, 'rewrite',
content=...)` / `'archive'` / `'merge'` → 文件变更且 `skill_revisions` 追加；调用
`rollback` → 恢复到上一版内容并再追加一条 `rollback` 记录。

---

## 十、已知限制

- **轨迹质量决定技能质量**：自举是"从重复中提炼"，重复的坏习惯同样会被提炼——需要人工复核新生成的技能
- **冲突裁决依赖置信度打分**：打分本身来自模型，可能系统性地偏乐观或偏保守
- **跨视角矛盾的建议是"建议"**：升级到共享层需要人工或上层策略确认，不会自动执行
- **复盘是周期性的**：不会实时发现问题，适合按会话批次或定时触发
- **候选队列的识别质量取决于抽取模型**：出口 B 的「可复用做法」由模型识别，
  宁缺毋滥的阈值只能滤掉低置信条目，滤不掉「模型自信但其实是废话」的条目 ——
  所以 L1 生成即落**个人 L3** 后由复盘校准（keep/rewrite/archive/merge）与回滚兜底，
  升级到 L2 仍必须经 owner 审批（L2 卡）
- **校准动作目前由调用方显式给出**：L1 不会自动让 LLM 判定 keep/rewrite/archive/merge，
  待后续卡接入；handoff 的 candidate delta 证据**入队已接入（§6.7）**，但 L1
  promoter 的跨会话门槛仍只认 `session_digests`（delta 入队时以
  `session_digest(delivery_id, profile_id)` 作为一条独立证据）
- **宽限期不是硬实时**：宽限期内跑完的刻印仍然占用会话这一段的时间（缺省 0.25s）；
  它保证的是「慢的不拖会话」，不是「快的不花时间」
- **转后台的刻印不参与本轮回执时序**：转后台的那一次要等它自己跑完才投回执，
  若网关在它跑完前退出，这一轮的回执（不是记忆本身）会丢
- **团队复盘只看团队级共享资产**：不读任何 profile 私有数据，因此不会给出个人级
  明细/跨 profile 对比；变更判据是共享 L2 清单摘要（新增/变更/移除）与异常、
  待审批提名，纯盘点数字不算发现（避免定时噪音）
- **L2 晋升证据必须显式提供**：不从私有会话/记忆自动抓证据；子智能体 handoff 的
  candidate delta 证据接入属于 L3（§6.7 已入队到 `skill_candidates` / 
  `candidate_delta_items`，L2 仍只接受显式证据列表，不直接读 delta）
