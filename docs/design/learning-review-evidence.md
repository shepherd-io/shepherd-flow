# 学习审查：基于证据的改进决策（0.8.0 · #134）

> **一句话**：让记忆刻印、技能候选与学习复盘回答**同一个问题**——「What should the agent do differently next time?」——并把这次回答做成一条**带证据、可比较、可复查、可追踪结果**的**学习提案**：先建议、默认只读、opt-in，写入边界与审批边界一寸不动。
>
> **面向读者**：修改记忆写入 / 技能候选与沉淀 / 学习复盘与独立审查智能体 / 项目知识库收件箱的贡献者。
>
> **前置阅读**：[学习闭环](learning-loop.md)（§6 复盘 · §6.4 刻印双出口 · §6.5 候选沉淀 · §6.6 团队复盘 · §6.7 handoff delta）、[记忆写入通道](memory-write-channel.md)、[独立审查智能体](review-agent.md)、[项目知识库收件箱与整理者](project-kb-inbox-curator.md)。

> 状态：**0.8.0 已落地（M1–M5；M6 应用桥 / 手工端到端不在 0.8.0）** —— 落地 `learning/proposal_store.py` / `evidence_signals.py` / `evidence_review.py` / `evidence_wiring.py`、`memory.db` 自愈三表、五个 `deployment.learning_review.evidence.*` 键（缺省关）、`gateway/learning_task.py` Step 2.7、`review_agent.py` opt-in、`cli.py` `learning proposals`；实施拆解与验收见 §十一。

---

## 零、结论（TL;DR）

1. **一个共同对象**：`LearningProposal`（学习提案）＝ `{信号, 主张, 证据, 归属, 动作, 复查条件}`。三路生产者（刻印出口 / 技能候选队列 / 学习复盘与审查智能体）**不再各自直接把「一次事件」写进长期资产**，而是共用同一条「比较后再写」的决策通道。
2. **信号不是结论**：六类信号闭集（`correction` / `repeated_failure` / `high_impact_incident` / `contradictory_guidance` / `obsolete_assumption` / `successful_method`）。信号按**观测指纹**去重——同一会话 / 同一任务里对同一件事的**多份摘要只算一次观测**；独立观测计数复用 `session_digest(session_id, profile_id)` 口径。允许**安静复盘**（零信号或未达阈值 ⇒ 不提任何建议，只留计数）。
3. **主张分两类，验证方式不同**：**偏好 / 设计意图**（人想要什么）不可被「现状证据」推翻，也不得冒充「现状事实」；**行为断言**（现在实际怎样）必须拿**权威证据**核对，并记录 `evidence_ref` / 反例 / `applicable_versions` / `recheck_condition`。核对不了 ⇒ `provisional`（临时假设），重复摘要**不能**把它升成事实。
4. **价值评估只排序、不越权**：五维评分（复用 / 犯错代价 / 判断提升 / 证据质量 / 稳定性）只影响**先看哪条**；缺证据或越权限一律不得出建议。能可靠防错的**确定性检查 / 回归测试优先于记忆或技能**。
5. **正确归属**：稳定决策前提 → **scoped memory**；可复用程序（分支 / 停止条件 / 验证步骤）→ **skill**；案例、理由、被否决假设与证据 → **项目知识库（KB）**；瞬时进度与结果 → **task record**；可自动防错 → **check（preflight / 测试）**。**一条程序只有一个 canonical source**，其余用**稳定引用**。
6. **比较后再写**：只搜索**调用者可见**的材料（本 profile 记忆 + 各层技能名 / 摘要 + 已绑定项目的 KB + 当前任务），动作闭集 **`create` / `update` / `merge` / `reference` / `supersede` / `decline`**；每条带短 rationale 与拟改内容；**扩权（L3→L2、私有→项目 KB / 共享层）必须过既有审批**。
7. **后续结果追踪与抑制**：接受 / 编辑 / 拒绝 / 暂缓都落事件；**同证据同指纹不再提**，证据实质变化才重开；区分**检索到（retrieved）**、**真正应用（applied）**、**结果（outcome）**。指标口径 = 重复错误 / 重复纠正 / 一次通过率 / 审查负担；原始记忆与技能条数只作**盘点库存**，不是效果指标。
8. **隐私与可见范围**：私有证据只在归属 profile 可见；共享产物只写**脱敏摘要 + 稳定引用**，绝不复制私有会话原文；跨 profile 一律 fail closed。
9. **零对外契约变更**：不改 HTTP API（操作数仍 196）、不改 `flow.db` schema、不新增迁移、不新增 agent 写工具（v1）。三张新表落在 `memory.db` 自愈 DDL（学习产物同库，与 `skill_revisions` / `skill_promotions` 同款）。建议经既有复盘结论收件箱回注 + 新增**本地运维 CLI** 查看 / 决策。
10. **opt-in**：`deployment.learning_review.evidence.enabled` 缺省 `false`；关 ⇒ 现有刻印 / 候选 / 复盘 / 写入路径**逐字不变**。

---

## 一、问题（#134 现状）

### 1.1 三路沉淀各答各的问题，没有「证据」这个一等对象

| 现有入口 | 现在产出什么 | 缺什么 |
|---|---|---|
| 刻印闸门 `memory/gate.py` → `memories` | `predicate/object/category/confidence/source` + `evidence_count` | 没有证据**引用**、反例、适用版本、复查条件；`evidence_count` 只是计数，分不清「三次独立观察」与「一句话被摘要三遍」 |
| 刻印出口 B `learning/skill_candidates.py` | 候选行（`pattern/title/trigger_text/confidence/session_count/session_digests/status`） | 已有独立会话去重（好），但候选只是「重复出现」≈ 值得技能，**未验证**「是否真能防错 / 是否已有别处承载」 |
| 学习复盘 `learning/curator_reflector.py` → `review_insight_inbox` | 报告 + 文本级 `suggestion` | 建议是**自由文本**，没有归属、动作、证据、复查；收件箱按**正文**去重（同一句换个说法就是新建议） |
| 独立审查智能体 `gateway/review_agent.py` | 直接调 `memory` / `skill_manage` 写记忆与技能 | 写前没有统一比较、没有证据要求；与复盘 / 候选三套判据并存 |
| 项目知识库收件箱 `knowledge/inbox.py` | 提案模板已有 `what / why / evidence / scope / suggested_target / confidence` | **只覆盖 KB 一个落点**；与记忆 / 技能的判定不互通 |

**根因一：信号、证据、建议混在一起。** 一次偶发失败、一句用户纠正、一条「版本变了」的事实，走的三条路都没有共同的验证与比较步骤——「撞上什么入口就写进什么资产」。

**根因二：没有可比对的「同一个问题的答案」。** 三路入口都在回答「下次该怎么做」，但产物形状不同（三元组 / pattern / 自由文本 / 记忆行），无法比较、无法去重、无法追踪有没有用。

**根因三：写完就结束。** 没有 applied / outcome 记录，没有复查触发（版本变更、内容变更、到期），也没有「同一条建议在没有新证据时不再打扰」的抑制。收件箱只能按文本指纹去重（见 [学习闭环](learning-loop.md) §6.2 的实测：5 行内容完全相同的建议入队后又重复回注）。

**根因四：`evidence` 不是一等对象。** 除了 KB 收件箱模板，其它入口都没有把「证据引用 / 反例 / 适用版本 / 复查条件」当成必须填写的字段——于是「一次工具版本报错」和「工具承诺可用、第一单就失败」在数据上是同一条 confidence 行。

### 1.2 目标（#134 提出的验收场景，本文逐条给出设计落点）

1. 用户说出的**目标架构**与**当前实现**证据矛盾 ⇒ 审查保留**意图**并标出差异，**不把意图升成现状事实**（§4.4、§十一 M2）。
2. 两个技能用不同措辞描述同一程序 ⇒ 建议**一处 canonical 更新 + 另一处引用**；**版本特例保留限定**（§7、§十一 M3）。
3. 一次孤立但代价高的失败可触发**preflight 建议**；**例行的、没有教训的任务不提任何建议**（§3、§5、§十一 M2）。
4. 私有案例**不能被无关 profile 发现或修改**；被拒绝的建议在**证据实质变化前保持抑制**（§8、§6.4、§十一 M1/M4）。
5. 后续同类任务里审查者能看出：建议的检查**是否被应用**、错误**是否复现**；评估口径 = 重复错误 / 重复纠正 / 一次通过率 / 审查负担，**原始条数只作库存**（§9、§十一 M4/M5）。

---

## 二、口径与不变量

- **I1 建议先行（suggestion-only）**：本机制在 v1 **不自动写任何长期资产**——正式写入仍走现有路径（`remember` / 闸门 / `skill_manage` / `SkillPromoter` / KB 收件箱 / task 记录）。新增通道只产**提案**与**决策留痕**；关掉开关 = 回到接线前（逐字不变）。
- **I2 缺证据不提升**：没有权威证据的断言只能是 `provisional`；**重复摘要不增加证据**；`provisional` 永远不得以「被引用次数多」升级为事实。
- **I3 证据优先于评分**：价值分只能**排序**；缺证据 / 缺权限 / 越可见范围 ⇒ 门在前，分数不能补偿。
- **I4 可见范围 = 调用者权限**：比较只搜调用者**看得见**的材料；空 `profile_id` 的读写一律 fail closed；不跨 profile、不跨项目。
- **I5 一条程序一个真源**：同一程序只在一个资产里是 canonical（技能优先，其次记忆/检查）；其它位置只能**引用**或**取代**，不复制正文。
- **I6 扩权过既有审批**：L3 → L2 走 `skill_promotion` 的 owner 显式审批；私有 → 项目 KB 走 KB 收件箱 + 整理者；共享层不作本通道的新出口。本机制**不开新权限口子**，只把「需要审批」显式标在提案上。
- **I7 只加不改 / 只增不删**：新表是 `memory.db` 自愈建表（`CREATE TABLE IF NOT EXISTS`，不动 `memory_schema_max` / `flow.db`）；事件追加式；`supersede` 保留被取代者，不物理删除；证据存**引用与摘要**，不存原文。
- **I8 可关闭 / 可摘除**：缺省关；关后无建议、无额外写入、无额外读；删掉模块或入口不影响任何既有流程（调用处旁路 try + 单一开关）。
- **I9 不改权限与审批边界**：`profile_scope` 授权口径（`platform-admin` 跨 profile 需显式授权并留痕）、审批引擎、KB 项目成员可见性全部沿用。
- **I10 隐私最小化**：`evidence_ref` 只是「什么证据 + 结果 + 摘要 + 时间 + 版本」；不落会话原文、不落密钥、不落内部标识；共享目的地只能用脱敏摘要。

---

## 三、信号：识别、观测去重与安静复盘

### 3.1 六类信号（闭集）

| 信号 kind | 触发形态 | 例 | 单次即可？ |
|---|---|---|---|
| `correction` | 用户的显式纠正 / 负面反馈 | 「别用 X，用 Y」「你刚刚错了」 | 是（一次显式纠正算一个信号） |
| `repeated_failure` | 同一类失败重复出现 | 同一工具 / 同一命令 / 同一检查在不同会话失败 | 否（≥ 独立观测门槛） |
| `high_impact_incident` | 单次高影响事故 | 破坏性操作、生产误改、错误对外输出、审批被拒后绕开 | 是（代价本身足够） |
| `contradictory_guidance` | 相互矛盾的指引 | 记忆 vs 用户说法、技能 vs 实现、文档 vs 代码、两条记忆互相打架 | 是（但按 §4 核对后再提） |
| `obsolete_assumption` | 假设过时 | 版本升级、路径/接口/参数变了、技能引用的命令已不存在、复查到点 | 是（由复查条件触发） |
| `successful_method` | 跨会话重复成功的方法 | 同一套操作顺序在 ≥ 3 个独立会话里成功 | 否（沿用 `min_sessions = 3`） |

**关闭集之外不识别**：闲聊、一次性瞬态报错、本轮任务的进度/结果（那是 task record 的职责，不进学习提案）。**安静复盘**是一等结果：没有信号、或信号未达门槛、或验证后价值不足 ⇒ **不出提案、不发通知**，只写一行计数事件（与复盘「沉默即无事」同一纪律）。

### 3.2 观测 ≠ 摘要：去重与独立计数

- **观测指纹** `observation_key = digest(profile_id | signal_kind | subject_kind | subject_key | evidence_anchor_digest)`：
  - `subject_kind` 闭集：`tool | command | path | skill | memory | kb_doc | issue | approval | version`；
  - `evidence_anchor_digest` 是证据的**摘要**（如工具名 + 错误类别 / 路径 + 内容摘要 / memory id），**不含正文**。
- **同一观测只算一次**：`learning_signal_observations(profile_id, observation_key, session_digest)` 唯一；同一会话 / 同一任务里的重复摘要（复盘跑多轮、审查多个轮次、用户把同一件事说两遍）**只计一次**。`session_digest` 复用 `learning/skill_candidates.py::session_digest(session_id, profile_id)` 的哈希前 16 位口径（不存会话原文）。
- **观测计数** = 不同 `session_digest` 的行数（任务级信号用 task / delivery 的稳定摘要）。门槛：
  - `repeated_failure` ≥ `min_observations`（默认 2）；
  - `successful_method` ≥ `max(min_observations, memory.imprint.min_sessions)`（沿用刻印候选的 3）；
  - `correction` / `high_impact_incident` / `contradictory_guidance` / `obsolete_assumption`：1 次即可进入验证；
  - 门槛可在配置里调（§9.3），「不设零门槛：零门槛 = 回到逐事件写资产的老问题」。
- **同一事件的多份摘要**：按 `observation_key` 归并；**证据变了**（`evidence_digest` 变）才是新观测。

### 3.3 信号来源（只读；限本 profile）

| 来源 | 读取字段 / 方法 | 得到的信号 |
|---|---|---|
| 会话与消息 | `sessions` / `messages`（本 profile 窗口） | `correction`、`contradictory_guidance`（LLM 识别，结构化输出） |
| 工具审计 | `audit.db::tool_audit`（`tool_name/error_msg/approved/created_at`，按会话归并） | `repeated_failure`、`high_impact_incident` |
| 审批记录 | `approval_requests`（`status=rejected` / 超时 / 被拒后重试） | `repeated_failure`、`high_impact_incident` |
| 记忆表 | `memories`（`contradiction_flag=1`、`superseded_by`、`status=archived`、`confidence`） | `contradictory_guidance`、`obsolete_assumption` |
| 学习事件 | `learning_events`（`conflict_resolved`、`reflection_run`、`skill_generation`） | `contradictory_guidance`、`obsolete_assumption` |
| 技能候选 | `learning/skill_candidates.py::aggregate(profile_id=...)` 的 `session_digests` | `successful_method` |
| 技能版本 / 沉淀台账 | `skill_revisions`（`content_digest`、`action`）、`skill_promotions` | `obsolete_assumption`（内容 / 版本变了） |
| 复盘收件箱 | `review_insight_inbox` 既有结论 | 只是上下文，**不直接当证据** |
| 知识库 | 仅已绑定项目：`knowledge/search.py::search_project` 的 `path:line` | `contradictory_guidance`、`obsolete_assumption` |
| 工作项 | 当前项目 / 当前任务的状态迁移与评论（reopen / 失败 / resolved） | task record 去向；`repeated_failure` 的任务级证据 |

**跨 profile 不读**：团队级信息只有团队复盘 controller（[学习闭环](learning-loop.md) §6.6）能读团队级**聚合 / 元数据**，且本机制不把团队复盘私有明细带进提案。个人复盘路径沿用 `learning/profile_scope.py` 的 fail closed 口径。

---

## 四、主张验证：偏好/设计意图 vs 行为断言

### 4.1 两类主张（闭集 `claim_kind`）

| claim_kind | 含义 | 能怎么验 | 不能做什么 |
|---|---|---|---|
| `preference` / `design_intent` | 人想要什么 / 目标架构 / 约定的做法 | 只能由**人的显式表述**（用户原话、owner 决策、批准的设计文档）确认 | 不能拿「现在没实现」当反例；不能写成「现状事实」 |
| `behavioral_claim` | 现在实际发生什么（「工具可用」「支持 X」「命令返回 Y」） | 必须对**权威证据**核对（见 §4.2） | 没有权威支持证据 ⇒ 只能是 `provisional`，不得当事实 |

**一句话里混着两类**：拆成两条主张（intent 一条、behavior 一条）；intent 保留并标注差异，behavior 按证据核。例：「我们应该在部署后先跑一组最小操作」是 intent；「这工具已经能正常部署」是 behavioral claim——后者由「版本查询通过但第一单失败」的证据判 `contradicted`。

### 4.2 证据引用（闭集 `evidence_ref.kind`）

```json
{
  "kind": "command | file | test | api | db | kb | skill | memory | conversation | version",
  "ref": "<稳定的引用：命令类别 / 仓库相对路径:行 / 测试名 / 端点 / predicate+id / path:line / 名称@revision_digest>",
  "result": "supports | contradicts | inconclusive",
  "authoritative": true,
  "observed_at": "ISO8601",
  "version": {"framework": "…", "tool": "…", "platform": "…"},
  "digest": "<结果 / 内容的摘要，不含原文>"
}
```

- **权威性判据**：直接读源头（命令真实退出码与最小代表操作结果、源文件 `path:line`、测试真实运行结果、只读 API 响应、版本查询）才是 `authoritative: true`；**摘要 / 复述 / 另一份报告的转述都不是**。
- **反例（counterexample）**：同一断言在另一处 / 另一版本的相反证据（`result: contradicts`，可带 `resolved: true|false`）。**只要还有未解决反例** ⇒ 不得判 `verified`，也不得按「assertion 为真」给建议。
- **适用版本（`applicable_versions`）**：`{framework: ">=x.y.z,<a.b.c", tool: "…", platform: "…"}`；空 = 未限定（复查更勤，见 §4.3）。
- **常见证据来源与形状**（全部只存引用 + 摘要，不存原文）：
  - 命令类：命令类别 + 退出码 + 最小代表操作结果（**不只 `--version`**；#134 的例子正是版本查询成功而首个真实操作失败）；
  - 文件类：仓库相对路径 + 行区间 + 内容摘要 + 版本（如当前版本号）；
  - 测试类：测试路径 / 用例名 + 本次运行结果引用；
  - KB：`path:line` + `updated_at`；
  - 技能：技能名 + `skill_revisions.content_digest`；
  - 记忆：`memories.id` + `predicate` + `updated_at`；
  - 会话（仅私有）：`session_digest` + 消息序号区间（不存正文）。

### 4.3 复查条件（`recheck_condition`，每条行为断言**必填**）

闭集 `type`（可多条，至少一条；都没有 ⇒ 自动补 `manual` + 缺省 TTL）：

- `version_changed`：框架 / 工具 / 平台版本离开 `applicable_versions` 时重验；
- `content_changed`：引用的路径 / 文件内容摘要变了（技能 revision、KB 文档 `updated_at`、代码文件 digest）；
- `expires_at`：到期时间（缺省 `provisional_ttl_days` / `recheck_default_days`，见 §9.3）；
- `before_apply`：真正应用建议之前**当场重验**（最便宜、最可靠的一道）；
- `manual`：只能靠人 / 审查者显式触发。

### 4.4 验证结论（闭集 `verification`）

| 结论 | 判据 | 能做什么 |
|---|---|---|
| `verified` | ≥1 条 `authoritative` 且 `supports`，且无未解决反例 | 可提「按证据改正」的建议；仍只建议，不直接写 |
| `contradicted` | ≥1 条 `authoritative` 且 `contradicts` | 提「纠错」建议（旧假设 / 旧指引被证伪），走 `supersede` / `update` / `decline` |
| `provisional` | 无权威证据 / 只有摘要或转述 / 反例未解决 | 可提**标注临时**的建议（不得引用为事实）；到期或证据变化即重验 |
| `intent` | `preference` / `design_intent` | 保留意图；若与实现证据矛盾，**标差异**（不改写意图、不把意图写成现状） |

**验收场景 1 的落点**：目标架构（intent）与当前实现证据矛盾时，提案保留 intent，同时带一条 `behavioral_claim: contradicted` 的证据引用与差异描述；**意图不作为既成事实**进入记忆。

---

## 五、价值评估（只排序，不越权）

### 5.1 五维评分（各 0..1，固定权重常数）

| 维度 | 含义 |
|---|---|
| `reuse` | 下次类似的场景多不多（只按可见事实估计：跨会话次数 / 命中次数 / 任务类型） |
| `cost_of_error` | 再犯一次的代价（数据 / 安全 / 时间 / 对外影响） |
| `judgment_gain` | 是否改变下一次的**判断 / 就绪结论**（例如「先验最小代表操作」 vs 只是备忘） |
| `evidence_quality` | 证据质量（`verified` + 权威条数 > `provisional` > 纯摘要） |
| `stability` | 是否跨版本 / 跨会话稳定（版本特例、一次性环境问题扣分） |

- `value_score = Σ wᵢ·dimᵢ`（权重是模块内常量，v1 不做配置项，避免调分数掩盖证据问题）。
- **硬规则**：缺证据 / 缺权限 / 越可见范围 ⇒ 不出提案（分数不能补偿）；`provisional` 不得排在 `verified` 之前；每轮最多 `max_suggestions_per_tick` 条（默认 3）进收件箱；低分则**安静**。
- **确定性优先**：如果「一条 preflight / 回归测试」能**可靠地**阻止该错误，归属优先 `check`（预检脚本 / 测试），其次才是 skill / memory——分数只在这一步之后做排序。
- **价值评估不是真理**：它是**排序启发式**；所有提案都必须带 rationale 与证据，让人 / 审查者决定。

---

## 六、正确归属：四类长期资产 + 一个优先项

| 内容形状 | 归属 `destination` | 落点 / 现有通道 | 不归它 |
|---|---|---|---|
| 稳定的决策前提（用户偏好、长期约束、agent 自身已下结论的经验） | `memory` | `memories`（`scope=user/agent`、`agent_profile`、`tier`；写入口 `remember` / 闸门） | 长程序、案例原文、瞬时状态 |
| 可复用程序（步骤、分支、停止条件、验证步骤） | `skill` | `skills/<name>/SKILL.md`（L3 私有 → L2 需 owner 审批） | 一次性事实、大段证据 |
| 案例、理由、被否决的假设、证据 | `kb` | 项目知识库（`inbox/` 提案模板 → 整理者 → `decisions/` `pitfalls/` `issues/`） | 需要跨项目复用的程序（应进 skill） |
| 瞬时进度、当前任务状态、本轮结果 | `task_record` | 工作项 / 任务记录（issue / task 评论） | 长期记忆或技能 |
| 可可靠防错的确定性检查 | `check`（**优先项**） | 回归测试 / preflight 脚本（可被技能引用） | 只靠记忆提醒（不如机器查） |
| 没有值得写的 / 重复 / 无证据 / 无权限 | `none` + `decline` | 只留决策记录 | 任何资产 |

**判定顺序**（先便宜后昂贵、先确定性后文本）：

```
① 能被确定性检查可靠防住？ → check（除非已有等价 check → reference）
② 是可复用程序（有分支 / 停止条件 / 验证）？ → skill
③ 是稳定、短、跨回合会被当前提用的决策前提？ → memory
④ 是案例 / 理由 / 被否决假设 / 证据？ → kb
⑤ 只是本轮进度或结果？ → task_record
⑥ 以上都不是 / 重复 / 无证据 → none（decline，留痕）
```

**稳定引用（`ref` 形态，跨资产可解析）**：

- `memory:<id>`（同一 profile 内）
- `skill:<name>@<revision_digest>`（`skill_revisions.content_digest`）
- `kb:<project_id>:<path>`（引用用 `path:line`）
- `task:<issue_id>` / `task:<task_id>`
- `check:<path>::<test_or_check_name>`
- `proposal:<id>`

**一条程序一个真源**：已有 canonical（比如某个 skill）时，其它位置的提案只能是 `reference` / `update` / `merge` / `supersede`；**版本特例**（只对某版本成立）必须带 `applicable_versions`，不升级为通用规则。

---

## 七、比较后再写：六个动作（闭集）

### 7.1 比较的搜索面（只搜调用者可见材料）

- **记忆**：本 profile 的 `memories`（同 predicate / 同 object / 近义 predicate；`find_by_predicate_object`、`find_active_by_agent_predicate`）；冲突用 `memory_backend.py` 的读取 + `learning/conflict_detector.py` 口径。
- **技能**：本 profile 私有 L3 + 共享 L2 + 内置 L1（**只读**；沿用复盘扫描面：`skill_scan_dirs`，名称 / 摘要 / `source_type` / revision digest）。近重复用**廉价的词面匹配**（名称 + 摘要标题 token 重叠 / 触发词重叠），不引向量、不引新依赖。
- **KB**：只对**已绑定项目**（`knowledge/search.py::search_project`，`path:line`）；无项目绑定不搜。
- **任务记录**：当前任务 / 当前项目的 issue 评论（`task:<id>`）。
- **私有材料不回显**：搜索结果只带引用（id / 名称 / `path:line`）与短摘要；不带原文、不带别的 profile 的私有数据。
- **搜不到 ≠ 不存在**：`scope_limited=true` 记「可能已有、但对调用者不可见」，此时**不**给 create 建议（给 `decline` + 原因，或留给有权限的人）。

### 7.2 六个动作

| 动作 | 何时 | 提案里必须带什么 |
|---|---|---|
| `create` | 无等价物、价值足、归属清楚 | 拟写正文 / 模板（有界）、目标 `destination`、依据证据 |
| `update` | 已有资产不准确 / 过时（版本变、证据反驳、步骤缺验证） | 目标 `target_ref` + 变更前后摘要 + 差异描述 |
| `merge` | 多处近重复（两个技能 / 多条记忆 / 多份 KB 提案描述同一程序） | 目标 canonical + 待合并项 + 「合并后一处引用、其余归档或引用」 |
| `reference` | 已有资产已覆盖（**用户显式说「记住 X」但 X 已在 KB / 测试 / 技能里**也一样） | 目标 `target_ref` + rationale（为什么不必新建） |
| `supersede` | 新证据使旧指引失效 | `target_ref`（旧的）+ 新指向 + 保留旧记录的说明 |
| `decline` | 无价值 / 无证据 / 归属不明 / 重复 / 隐私受限 / 不可行动 | 拒绝原因（闭集 `reason`）+ 是否 `scope_limited` |

- 每条提案带：`action`、`destination`、`target_ref(s)`、`rationale`（短）、`proposed_change`（create/update/merge 时的有界拟改内容）、`evidence_refs`、`counterexamples`、`applicable_versions`、`recheck_condition`、`verification`、`value_score`、`requires_approval`、`requested_scope`。
- **扩权必须明示**：`requires_approval=true` 时，提案只描述「需要谁批什么」——L3→L2 复用 `skill_promotion`（owner 显式审批，证据门槛与反例阻断不变）；私有→项目 KB 走 KB 收件箱 + 整理者；共享层不在本通道开口子。
- **拒绝也是结果**：`decline` 必须落库（原因可查），不是静默丢弃。

### 7.3 比较的判定（比较优先级）

```
① 同一条程序已有 canonical skill？      → update / merge / reference（绝不 create 第二份）
② 已有等价的确定性检查（测试 / 预检）？  → reference / update（比记忆更可靠）
③ 已被新证据证伪的旧记忆 / 旧技能？      → supersede / update
④ 与现有资产不冲突、归属清楚？          → create（或按 §6 判定为无 → decline）
⑤ 只是重复 / 可见性受限 / 无证据？      → decline（带原因）
```

**验收场景 2 的落点**：两个技能措辞不同但程序相同 ⇒ 提案 `action=merge` / `update`（挑一处 canonical，另一处改为 `reference`），若其中一个只对某版本成立，则把版本写进 `applicable_versions` 并保留限定。

---

## 八、隐私与可见范围

### 8.1 可见级别（闭集）

| 级别 | 范围 | 例子 |
|---|---|---|
| `private` | 归属 profile | 私有记忆（`scope=agent`）、L3 技能、会话证据 |
| `project` | 项目成员（沿用项目角色 / 成员判定） | 项目 KB、项目内 task record |
| `shared` | 共享层（经审批发布） | L2 技能（只读比较 + 只走审批发布） |
| `audit` | 仅 `platform-admin` 显式审计 | 跨 profile 清点 / 合规抽查（逐次留痕） |

### 8.2 规则

- **读**：只搜调用者可见材料（§7.1）。无 profile / 无项目绑定 ⇒ 不搜、不写（fail closed）。
- **写**：本机制 v1 **不写**长期资产；提案本身落归属 profile 名下（`learning_proposals.profile_id`）。跨 profile 读写沿用 `learning/profile_scope.py`（需要 `platform-admin` 显式授权并逐 profile 留痕；未授权 ⇒ `ProfileScopeError`）。
- **共享目的地脱敏**：`destination` 为 `kb` / `skill`（L2）时，提案只能引用**脱敏摘要 + 稳定引用**（如 `session_digest`、`path:line`、测试名、命令类别）；**不得**把私有会话原文、私有记忆正文、密钥、内部标识写进提案的共享部分。私有证据保留为 `private` 引用，别的 profile 解析不到。
- **KB 边界**：KB 写入只走 `knowledge/inbox.py`（项目绑定 + 模板 + 只写 `inbox/`），本机制不直接写 KB 正式区。
- **审计**：本 profile 内的提案可被本 profile 查看；`platform-admin` 的跨 profile 读取写 `learning_events` 的 `profile_scope_audit` 行（复用既有事件，不另造审计表）。

### 8.3 结果指标（不含原始会话内容）

| 指标 | 口径 | 说明 |
|---|---|---|
| 重复错误率 | 同一 `observation_key` 在建议被接受后**再次出现**的次数 / 同类可比任务数 | 错误是否复现 |
| 重复纠正率 | 同一 `correction` 指纹再次出现 / 同类可比任务数 | 人是否还要再说一遍 |
| 一次通过率 | 同类可比任务首轮成功（无纠正、无重试）占比 | 判断是否变好 |
| 审查负担 | 每 tick 提案数、接受 / 编辑 / 拒绝 / 暂缓比、决策耗时 | 别把审查变成噪音 |
| 应用率 | `applied` / `retrieved` / 决定总数 | 区分「看到」与「真用」 |

- **库存不是效果**：原始记忆条数 / 技能条数只作 inventory（盘点点数），**不作为**学习效果的证据。
- 可比任务 = 同一任务类型 / 项目 / 信号类别的聚合；只算计数与摘要，不保留原始会话内容。

---

## 九、数据模型 / 事件 / 权限 / 接口 / 审查流

### 9.1 存储（`memory.db` 自愈建表，不动 schema 版本）

与 `skill_revisions` / `skill_promotions` / `skill_candidate` / `review_insight_inbox` 同款：`CREATE TABLE IF NOT EXISTS`，只加不删，**不改** `memory_schema_max`、**不改** `flow.db` schema、**无**迁移文件。

```sql
-- 观测去重：同一观测在同一独立会话只计一次
CREATE TABLE IF NOT EXISTS learning_signal_observations (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id       TEXT NOT NULL,
    observation_key  TEXT NOT NULL,      -- digest(...)，不含正文
    signal_kind      TEXT NOT NULL,      -- 六类闭集
    subject_kind     TEXT NOT NULL,
    subject_ref      TEXT NOT NULL DEFAULT '',
    session_digest   TEXT NOT NULL,      -- session_digest(session_id, profile_id)
    evidence_digest  TEXT NOT NULL,
    first_seen_at    REAL NOT NULL,
    last_seen_at     REAL NOT NULL,
    UNIQUE(profile_id, observation_key, session_digest)
);

-- 学习提案：一条建议一行
CREATE TABLE IF NOT EXISTS learning_proposals (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id             TEXT NOT NULL,
    project_id             TEXT NOT NULL DEFAULT '',
    source                 TEXT NOT NULL,          -- imprint | skill_candidate | learning_review | review_agent | owner
    source_ref             TEXT NOT NULL DEFAULT '',
    signal_kind            TEXT NOT NULL,
    claim_kind             TEXT NOT NULL,          -- preference | design_intent | behavioral
    claim_text             TEXT NOT NULL,          -- 有界（≤300）
    expected_change        TEXT NOT NULL DEFAULT '', -- 有界（≤500）
    verification           TEXT NOT NULL,          -- verified | contradicted | provisional | intent
    destination            TEXT NOT NULL,          -- check | memory | skill | kb | task_record | none
    action                 TEXT NOT NULL,          -- create | update | merge | reference | supersede | decline
    target_ref             TEXT NOT NULL DEFAULT '',
    target_refs_json       TEXT NOT NULL DEFAULT '[]',
    evidence_json          TEXT NOT NULL DEFAULT '[]',   -- 引用 + 摘要，无原文
    counterexamples_json   TEXT NOT NULL DEFAULT '[]',
    versions_json          TEXT NOT NULL DEFAULT '{}',
    recheck_condition_json TEXT NOT NULL DEFAULT '{}',
    rationale              TEXT NOT NULL DEFAULT '',     -- 有界
    proposed_change        TEXT NOT NULL DEFAULT '',     -- 有界；create/update/merge 用
    value_score            REAL NOT NULL DEFAULT 0.0,
    value_json             TEXT NOT NULL DEFAULT '{}',
    risk                   TEXT NOT NULL DEFAULT 'low',
    requires_approval      INTEGER NOT NULL DEFAULT 0,
    requested_scope        TEXT NOT NULL DEFAULT 'private',
    claim_fingerprint      TEXT NOT NULL,          -- 抑制用的「同一主张」指纹
    evidence_digest        TEXT NOT NULL,          -- 证据摘要（变了才重开）
    fingerprint            TEXT NOT NULL,          -- claim_fingerprint + evidence_digest
    status                 TEXT NOT NULL DEFAULT 'proposed',
         -- proposed | accepted | edited | rejected | deferred | superseded | expired
    supersedes_id          INTEGER DEFAULT NULL,
    created_at             REAL NOT NULL,
    updated_at             REAL NOT NULL,
    decided_at             REAL DEFAULT NULL,
    decided_by             TEXT NOT NULL DEFAULT '',
    decision_note          TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_learning_proposals_fp
    ON learning_proposals(profile_id, fingerprint);
CREATE INDEX IF NOT EXISTS idx_learning_proposals_profile_status
    ON learning_proposals(profile_id, status, updated_at);

-- 追加式事件（只增不删）：提出 / 抑制 / 接受 / 编辑 / 拒绝 / 暂缓 / 应用 / 结果 / 复查 / 过期
CREATE TABLE IF NOT EXISTS learning_proposal_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id  INTEGER NOT NULL,
    profile_id   TEXT NOT NULL,
    event_type   TEXT NOT NULL,   -- proposed|suppressed|compared|accepted|edited|rejected|deferred|
                                  -- applied|outcome_recorded|rechecked|expired|superseded
    actor        TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',   -- 仅摘要 / 计数 / 引用，无原文
    created_at   REAL NOT NULL
);
```

- **去重规则**：`fingerprint` 唯一 ⇒ 同主张 + 同证据只存一行；`status=rejected` 的同指纹再次出现 ⇒ 不新建行，写 `suppressed` 事件（不打扰）；**证据变了**（`evidence_digest` 变）⇒ 新指纹 ⇒ 可重开提案，并记 `supersedes_id` 链。
- **字段有界**：`claim_text` / `rationale` / `expected_change` / `proposed_change` 服务端截断（与 `review_insight_inbox.FIELD_LIMIT` 同风格）；不存原始会话正文。
- **profile 必填**：`profile_id` 空 ⇒ 拒绝写（同 `profile_scope` 口径）。

### 9.2 事件

- `learning_proposal_events` 闭集：`proposed`、`suppressed`、`compared`、`accepted`、`edited`、`rejected`、`deferred`、`applied`、`outcome_recorded`、`rechecked`、`expired`、`superseded`。
- 跨 profile 越权拒痕仍写既有 `learning_events.event_type='profile_scope_audit'`（不新建第二个审计面）。
- **区分三件事**：`retrieved`（提案进了收件箱 / CLI 被读到）、`applied`（人 / 现有通道真的把建议落到资产上，或检查真的被跑）、`outcome_recorded`（后续同类任务的结果）。三者各有事件，不混为一谈。

### 9.3 配置（单一真源：`config_loader.DEFAULT_CONFIG`）

```yaml
deployment:
  learning_review:
    evidence:
      enabled: false              # 缺省关：关 ⇒ 现有路径逐字不变
      max_suggestions_per_tick: 3 # 每 tick 最多进收件箱的条数（回注侧仍受 inject_top_n 约束）
      min_observations: 2         # repeated_failure 门槛；successful_method 取 max(此值, memory.imprint.min_sessions)
      provisional_ttl_days: 30    # provisional 默认有效期 / 到期重验
      recheck_default_days: 30    # 复查找不到具体条件时的缺省 TTL
```

- 开关遵循「功能开关规范」`<域>.<功能>.enabled`（可用 `load_feature_flag` 查询），`enabled: false` ⇒ 不采集信号、不出提案、不读额外数据。
- 不新增环境变量；不新增配置键以外的行为设置；v1 不把价值权重 / 评分阈值做成配置项。
- 实现落地时同步再生成 [configuration-facts](configuration-facts.md)（`scripts/gen-config-table.py`）；本文所在 docs PR 不改生成物。

### 9.4 权限与接口面

- **零 HTTP 契约变更**（`docs/contracts/api-v1.yaml` 操作数不变）。
- **不新增 agent 写工具**：v1 提案只是建议；正式写入继续走 `remember` / 闸门 / `skill_manage` / `SkillPromoter` / KB 收件箱 / task 评论。**不开放**「agent 调一个工具就能接受并落盘」的口子（避免把接受权从人/owner 手里拿走）。
- **既有收件箱**：建议以 `review_insight_inbox` 既有 `kind='suggestion'` 文本条目（≤300 字符，带提案短标识 + rationale + 归属）回注；结构化细节只留在 `learning_proposals`（收件箱 `normalize_items` 只保留 `kind/text`，这是现状，**不**扩它的结构）。回注仍走既有注入通道与 Top N 纪律（[学习闭环](learning-loop.md) §6.2）。
- **本地运维 CLI**（对照 `shepherd approval grants` 的本地 CLI 模式；不暴露 HTTP）：

```
shepherd learning proposals list  [--profile P] [--status S] [--json]
shepherd learning proposals show  <id>
shepherd learning proposals decide <id> --accept|--edit|--reject|--defer [--note TEXT]
shepherd learning proposals mark-applied <id> [--note TEXT]
shepherd learning proposals outcome <id> --recurred|--not-recurred [--note TEXT]
shepherd learning proposals recheck <id>        # 按 recheck_condition 判定到期 / 重验
```

  `--accept` / `--edit` / `--reject` / `--defer` **只记录决定**（写事件 + 更新状态），**不直接改任何记忆 / 技能 / KB**；真正落盘仍由既有通道完成，之后用 `mark-applied` 记录。`--edit` 记下编辑后的内容摘要（不覆盖 `claim_text` 原件，保留被编辑前的提案）。

### 9.5 审查流（一条建议的完整生命周期）

```
[生产者：刻印出口 / 技能候选 / 学习复盘 / 审查智能体]   （v1 只负责「产信号」）
        │  learning_signal_observations（观测去重）
        ▼
Step 2.7  evidence_decisions（学习复盘 tick 的旁路步骤 · opt-in）
  ① 取本轮新观测 + 触发复查的旧提案（按 profile）
  ② 归类 claim：preference/intent vs behavioral（拆句）
  ③ 行为断言 → 取权威证据引用 / 反例 / 版本 → verification
  ④ 价值评分（只排序；确定性检查优先）
  ⑤ 归属判定（check > skill > memory > kb > task_record > none）
  ⑥ 比较可见材料 → 选六动作之一 + 拟改内容 + requires_approval
  ⑦ 落 learning_proposals（同指纹抑制）+ 事件
  ⑧ 取 Top N → review_insight_inbox（文本建议）+ 日志 / 计数事件
        │
        ▼
  人 / 审查者（CLI）→ accept/edit/reject/defer（只记决定）
        │
        ▼
  既有通道落盘（remember / skill_manage / skill_promotion / KB 收件箱 / task 评论）
        │  mark-applied → applied 事件
        ▼
  后续同类任务 → outcome_recorded（复现 / 未复现）→ 指标；复查到期 → rechecked → 重开 / 过期 / 取代
```

- **旁路纪律**（与 §6.5 / §6.6 同款）：Step 2.7 整段失败只记日志（`evidence_decisions_error` 进 trace），绝不影响复盘主链路（`CuratorReflector` / 消息 / 收件箱 / 候选沉淀照常）；**默认关**，关 = 不加这一步。
- **复盘时钟与窗口**：沿用学习复盘的持久化时钟与水位线（一个事实一个来源，见 [学习闭环](learning-loop.md) §6.1）；提案步骤另有自己的事件计数（观测数），不另起一个调度器。
- **独立执行体**：复盘已移交 `shepherd-body review` 时（[学习闭环](learning-loop.md) §6.3），本步骤随复盘执行体一起跑，不另造第二个执行体。
- **审查智能体（per-session）接入（M5，opt-in）**：`gateway/review_agent.py` 在 `evidence` 开关打开时，可把「本来要直接写记忆 / 技能的发现」改为**先产提案**（`source='review_agent'`）；开关关闭时保持现状（现有 `memory` / `skill_manage` 写入行为逐字不变）。这是「一条通道、一个比较」的收口，不是新写入口。
- **刻印与候选（既有出口）不动**：刻印出口 A（事实记忆）与出口 B（技能候选队列）继续照常工作；本机制只是把它们产出的候选 / 信号**再走一遍**证据化决策，**不替换**候选队列、不改变 `SkillPromoter` 的阈值与审批。默认关 ⇒ 它们逐字不变。

---

## 十、灰度与回滚

### 10.1 灰度（opt-in，逐 profile）

1. **单测 / 无 LLM 路径先绿**：存储、去重、归属判定、抑制、事件（M1–M4）。
2. **一个 profile 开灰**：`deployment.learning_review.evidence.enabled: true`，`max_suggestions_per_tick: 1`；观察 ≥ 1 周：提案接受/拒绝比、审查负担、`provisional` 占比、旁路失败计数（必须不影响主链路）、无隐私事件（无跨 profile / 无原文入库）。
3. **扩展**：当接受 + 编辑占比 ≥ 约定阈值、无隐私事件、重复建议被抑制生效，再把 `max_suggestions_per_tick` 提到 3；再逐个 profile 扩。
4. 默认值保持 `false`，改默认值属于产品决策，不在接线里做。

### 10.2 观测口径（灰度期）

- 每 tick：观测数、提案数、进入收件箱条数、被抑制条数、`provisional` 占比；
- 决策：accepted / edited / rejected / deferred 比、平均决策耗时；
- 结果：应用率（applied / proposed）、重复错误率、重复纠正率、一次通过率（同类可比任务）；
- 健康：旁路失败数（应为 0 影响主链路）、`check-docs` / 配置事实同步绿。

### 10.3 回滚（< 1 分钟）

- **先关开关**：`enabled: false` ⇒ 下一 tick 一步不跑（live，经 `load_feature_flag` 读）；已写表与历史保留为惰性数据，不删除。
- **无破坏性写入**：v1 不自动改记忆 / 技能 / KB ⇒ 关闭后**没有数据要修复**；已接受的建议只留在提案账本里。
- **删模块也不影响**：调用点旁路 try + 延迟 import；移除 `learning/evidence_*.py` / Step 2.7 后，现有复盘 / 刻印 / 候选 / 收件箱 / 审批路径行为不变。
- **无迁移回滚**：新表是自愈 DDL，不占迁移号、不动 `flow.db`；老库缺表自动建，表在但开关关着就不读不写。

---

## 十一、实现拆解与验收

### M1 · 观测与提案存储（`src/shepherd/learning/proposal_store.py`）

- `ensure_schema(db_path)`：三张表自愈 DDL（§9.1）；不动 `memory_schema_max` / `flow.db`。
- `record_observation(...)`（按 `(profile_id, observation_key, session_digest)` 幂等；返回是否新观测）；`count_observations(...)`。
- `create_proposal(...)`（`fingerprint` 唯一；同指纹已存在 ⇒ 返回 `suppressed` 不新建，写 `suppressed` 事件）；`get/list/decide/event`。
- `suppression_lookup(profile_id, claim_fingerprint, evidence_digest)`：同证据 → 抑制；证据变 → 可重开 + `supersedes_id`。
- 所有读写要求非空 `profile_id`（空 ⇒ 拒绝 / 返回空）。
- **验收**（`tests/test_learning_proposals.py`）：同会话重复摘要只计 1 次观测；跨会话计 2 次；同指纹重复不提；同主张新证据可重开并挂 `supersedes_id`；空 profile 拒绝；老 `memory.db` 升级后表自建且不动 schema 号；事件只增不改。

### M2 · 信号识别与主张验证（`src/shepherd/learning/evidence_signals.py` + `evidence_review.py`）

- 六类信号闭集、`observation_key` 派生（纯函数）、门槛（`min_observations` / `successful_method` 取 `min_sessions`）、安静复盘（未达门槛 ⇒ 无提案）。
- claim 拆分（intent vs behavioral）、`evidence_ref` 校验（kind 闭集 + `authoritative` + digest）、反例、版本、`recheck_condition` 必填（缺失补 `manual` + TTL）、`verification` 四值推导。
- 价值评分五维 + 「确定性检查优先」判定（`destination=check` 候选）。
- **验收**（`tests/test_evidence_review.py`，对应 #134 验收 1–3）：
  1. 目标架构（intent）与实现证据矛盾 ⇒ `verification=intent` 保留意图 + 标差异，**不当现状事实**；命题不被升为 fact。
  2. 版本查询成功但首单失败 ⇒ 命令证据引用明确要求「最小代表操作」，仅 `--version` 不足以判 verified；孤立高代价失败 ⇒ 出 `check` 建议；例行无教训任务 ⇒ 零提案（安静）。
  3. 只有重复摘要、无权威证据 ⇒ `provisional`，不得因观测次数多被判 `verified`。

### M3 · 归属判定与「比较后再写」（`evidence_review.py`）

- `destination` 判定（§6 顺序）；`ref` 稳定引用格式解析 / 校验。
- 可见搜索：本 profile 记忆查询、技能扫描（L3 + L2 + L1 名称 / 摘要 / revision）、KB（仅已绑定项目，`search_project`）、task record；`scope_limited` 处理（搜不到可见材料不出 create）。
- 六动作判定 + `proposed_change`（有界）+ `requires_approval`（L3→L2 / 私有→KB 标审批）。
- **验收**（`tests/test_evidence_compare.py`）：
  - 两个技能同程序不同措辞 ⇒ `merge` / `update` 挑 canonical + 另一处 `reference`；版本特例带 `applicable_versions` 不扩散。
  - 用户显式要求「记住 X」但已有等价回归测试 / KB 条目 ⇒ `decline` + `reference`（说明为什么不新建）。
  - 归属表每行各一例：memory / skill / kb / task_record / check / none；「瞬时进度」不进记忆 / 技能。
  - 共享目的地只带脱敏摘要与引用；空 profile / 无项目绑定 ⇒ 不搜不写；跨 profile 读不到。

### M4 · 结果追踪、复查与抑制（`proposal_store.py` + `evidence_review.py`）

- `applied` / `outcome_recorded` / `rechecked` / `expired` 事件；`retrieved / applied / outcome` 三态区分。
- `recheck_due(now)`：`version_changed` / `content_changed` / `expires_at` / `before_apply` 判定；`recheck` 结果 `still_valid | stale | superseded`。
- 抑制：`rejected` 同证据不重提；**证据实质变化**才重开；被取代保留替代链（`supersedes_id`）。
- 指标聚合函数（只出计数 / 比例，无原文）：重复错误率、重复纠正率、一次通过率、审查负担、应用率；库存条数单列。
- **验收**（`tests/test_evidence_outcomes.py`，对应 #134 验收 4–5）：被拒建议同证据不再入队 / 不再回注，证据变后重开；版本 / 内容摘要 / TTL 触发重验；检索 vs 应用 vs 结果三个事件互不混；复现与未复现都能记录；库存计数不进效果指标。

### M5 · 审查流接线 + 收件箱 + CLI + 配置（`gateway/learning_task.py`、`cli.py`、`config_loader.py`、`locales/`、`gateway/review_agent.py`）

- `config_loader.DEFAULT_CONFIG['deployment']['learning_review']['evidence']` 五键（§9.3）+ `config_schema` 校验；`enabled: false` 时一步不跑。
- `learning_task.py` Step 2.7：旁路 try；读本轮观测 → 出提案 → Top N 进 `review_insight_inbox`（`kind='suggestion'` 文本，≤300 字）+ 计数事件；独立执行体（`shepherd-body review`）跑时同路径生效。
- 本地 CLI：`shepherd learning proposals list|show|decide|mark-applied|outcome|recheck`（§9.4，不碰 HTTP）。
- `review_agent.py` opt-in：`evidence` 开 ⇒ 把本要直接写的发现先产提案（`source='review_agent'`）；关 ⇒ 现状逐字不变。
- 文案走 `locales/zh.yaml` + `locales/en.yaml`（双基准）；`configuration-facts.md` 再生成。
- **验收**（`tests/test_learning_evidence_wiring.py`）：默认关 ⇒ 现有复盘 / 刻印 / 候选 / 收件箱测试逐字不变；开启 ⇒ 一轮 tick 内提案落库 + 收件箱只进 Top N + 同指纹不进第二次；旁路抛异常主链路照常（有日志、无崩溃）；CLI 六子命令可跑且 `--accept` 不改任何资产；开关 live 生效；`python -m shepherd.locales check`、`scripts/gen-config-table.py --check` 绿。

### M6 · 应用桥与端到端（二期 · 可在 M5 灰度后单独开卡）

- `accepted` 提案 → 既有写入通道的应用桥（`remember` / `skill_manage` / `SkillPromoter` / KB 收件箱 / task 评论），**每次落盘仍走原权限**；`mark-applied` 记 `applied`。
- **手工端到端（对应 #134 验收 5 条）**：
  1. 写一条与实现证据矛盾的 intent → 提案保留 intent + 标差异；记忆里不出现「现状事实」。
  2. 造两个同程序技能 → 提案建议一处 canonical + 另一处引用；版本特例保留限定。
  3. 造一次孤立高代价失败 → 出 preflight 建议；再跑一个例行无教训任务 → 零提案。
  4. profile A 的私有提案对 profile B 不可见、不可改（读取 / 写入均拒或空）；拒绝一条提案后用同证据再跑 → 被抑制；换新证据 → 重开。
  5. 接受建议 → 落盘 → 同类任务复跑：能看到 applied 与 outcome（复现 / 未复现）；指标面板口径与 §8.3 一致，库存单列。

### 交付判据（本设计卡 = docs-only）

- 只改 `docs/`：新增本文 + 更新 [学习闭环](learning-loop.md) / [记忆写入通道](memory-write-channel.md) / [独立审查智能体](review-agent.md) / [技能系统](skills.md) 指针 + [文档索引](../README.md) + [ADR](../ADR.md)；**不动** `src/`、`locales/`、`docs/contracts/`、`src/shepherd/migrations/`。
- `bash scripts/check-docs.sh` 绿；`python -m shepherd.locales check` 绿；`bash scripts/dev-preflight.sh push` 绿（红线扫描行数 > 0）；不建 tag / Release。

---

## 十二、不做 / 已知限制

- **不做自动应用**：v1 不自动改记忆 / 技能 / KB / 任务记录；`accepted` 只是决定，落盘仍由既有通道完成。
- **不做新 HTTP 端点、新 agent 写工具**：不合并信任根；管理入口是本地 CLI。
- **不做向量 / 语义去重**：近重复用廉价词面匹配 + 既有 revision / 内容摘要；释义 paraphrases 可能漏检——代价是偶尔多一条提案，而不是引一个新依赖。
- **不做跨 profile 比较 / 共享**：只搜调用者可见材料；跨 profile 需要 `platform-admin` 显式授权（沿用 `profile_scope` 口径）。
- **不替换既有机制**：不改 `SkillPromoter` 门槛、`skill_promotion` 审批、`review_insight_inbox` 的 Top N / 正文去重、刻印出口 A/B、`remember` 契约、KB 收件箱模板。
- **不改 `memories` / 技能 / KB 的表结构**：证据字段只进新表；引用不复制正文。
- **不把价值分当真理**：评分只是排序启发式；缺证据 / 缺权限 / 越可见范围一律门在前。
- **不承诺实时**：信号来自周期复盘窗口（6h 量级），实时纠正仍在会话里由正常对话处理。
- **尚未量测**：本设计不声称已有基线数字；灰度期按 §10.2 采集后再评估是否扩默认。
- **LLM 识别有噪声**：信号分类与 claim 拆分依赖模型的结构化输出；`provisional` / `recheck` / 抑制与人工决定是它的兜底。
- **`provisional` 会过期**：TTL 到期没有新证据 ⇒ `expired`；不保留永久未验证断言。
- **「比较」看不到不可见材料**：`scope_limited` 提案给的 `decline` 不是断言「不存在」，只是「我这条路径看不到」。
