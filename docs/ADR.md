# 架构决策记录（ADR）

> 记录影响架构边界、契约或跨模块交互的关键决策，以及做出该决策时的权衡。
> **面向读者**：所有贡献者。改动以下决策前，请先读对应条目。

## 为什么记录

代码说明「怎么做」，不说明「为什么这样做」。ADR 保存决策的**上下文与代价**，用于：

- 新贡献者快速理解既有设计约束，而不是靠猜
- 避免已经权衡并否决过的方案被反复提出
- 未来重构时，知道哪些看似奇怪的选择是刻意的

## 格式

每条 ADR 一个二级标题：

```
## YYYY-MM-DD: 决策标题

- **Status**：accepted | superseded by <条目> | deprecated
- **Context**：面临的问题与约束（当时的背景与备选方案）
- **Decision**：决定了什么
- **Consequences**：结果与代价（含已知限制）
- **相关**：涉及的文档与代码位置（仓库内相对链接）
```

**规则**

- **倒序累积**（最新在上）
- 决策被推翻时**不改写历史**：新增一条，并在旧条目标注 `superseded by`
- 只记录**有替代方案且做过权衡**的决策；显然的选择不占篇幅
- 引用只用仓库内相对链接（见 [编辑规范](README.md#编辑规范)）

---

## 2026-12-28: #339 D0 —— ADR 改用稳定 ID（ADR-A001…Z999）与一文件一决策；旧条目最老优先映射，`docs/ADR.md` 退役为索引

- **Status**：accepted（**0.8.0 设计定稿（docs-only）**；规格 [ADR 稳定 ID 与一文件一决策](design/adr-stable-id.md)，迁移产物与工具尚未落地。）
- **Context**：`docs/ADR.md` 是单个 append-only 文件：二级标题只有日期（`## YYYY-MM-DD: 标题`）+ 自由标题，条目间 `---` 分隔，倒序累积（最新在上）。迁移前基线实测：306 KiB / 1,443 行 / 107 条（#339 立项时 89 条 / 约 222 KiB，7 天 +18 条），最挤一天 10 条同日；条目内相对链接 305 条；仓库内引用该文件 57 行，其中 34 处按「ADR <日期>」定位某条决策（代码与迁移头注释 15、文档 19）；`ADR.md#<锚点>` 引用 0 处。于是：决策没有稳定标识符（同日多条时日期指不到具体条目、改标题即改引用、代码注释里的日期串没法校验）；一份文件承载全部决策（冲突热点、体积、无法按条 review）；检查器只查「日期非递增」（ID 唯一性 / 取代链两端 / 引用可达性一个都查不了）。备选：(a) 单文件里给每条加 ID 字段 —— 否决：单文件三个病一个没治，也没有东西强制唯一与闭环；(b) 4 位数字 / 随机 8 位 / 标题哈希当 ID —— 否决：等宽与可排序性丢失、哈希撞号要额外处理、读者无法从号推年代；(c) 删除 `docs/ADR.md` —— 否决：57 行引用断、检查器映射表该行失效、还得再造重定向页；(d) 索引里嵌正文摘要 —— 否决：单文件体量复活；(e) 按类别分配字母段（审批 = A、身份 = B）—— 否决：类别会变、跨类条目遍地、读者会从字母反推语义；(f) 计数器文件 `.adr-next` 记下一个号 —— 否决：每条新 ADR 的 PR 都在同一行冲突；(g) 预分配（设计文档里先占号）—— 否决：空号永久浪费 + 「未落地的号」占位语义含糊；(h) 保留 `相关` 再加 `Related` 两个字段 —— 否决：同一概念两处早晚分叉；(i) 在 bash 里再写一套 ADR 解析 —— 否决：第二套难测的解析器；(j) 本决定。
- **Decision**：
  1. **稳定 ID** = `ADR-<字母><3 位数字>`，字母 + 编号恒 **4 字符宽**（`A001`…`A999` → `B001`…`Z999`，容量 26×999 = 25,974）；正则 `^ADR-[A-Z][0-9]{3}$`（编号部分 `^[A-Z][0-9]{3}$`），拒收 `AA001` / `a001` / `001` / `A000` / `A001.1` / `A01`。**不拓宽成 5 位、不回卷**；`Z999` 用掉 ⇒ 分配器退出 2 报错，届时另立新前缀设计。字母**无语义**（纯容量块）。
  2. **一文件一决策** `docs/adr/ADR-A001-<slug>.md`（slug 小写 ASCII kebab、1–5 段、≤ 40 字符）；`docs/adr/` 目录**白名单**：只许 ADR 文件 + `legacy-mapping.md` + `tombstones.md`。
  3. **ID 冻结**：上 `main` 即不改 / 不复用 / 不预分配 / 无子编号；分配 `next` = 「目录 ∪ 墓碑」里最大 `(字母, 编号)` + 1（空目录 `A001`），**无计数器文件**、不看时钟；并发拿同号由合并态 CI 判错 ⇒ 后到者**改号**（只允许改未上 `main` 的 ID）。序号连续（空洞须墓碑补齐）由检查器强制 —— 墓碑表是「永不复用」的唯一可验证机制。
  4. **`docs/ADR.md` 保留并退役为「索引 + 写作规范」**：正文条目全部迁出，文件里只留生成式索引块（两标记夹住、倒序（新在上）沿用旧习惯、每行带 `<a id="d-<日期>">` 锚点）+ 重写的写作规范（怎么找 / 怎么写 / 格式 / 规则 / 拆分提示）。理由：57 行引用 + 34 处按日期引用继续可解析。
  5. **迁移一次、确定性、oldest-first**：`key = (Date ASC, 原文件块序号 DESC)`（同日里位置靠下 = 写得越早）；`A001` 起顺发；mapping（源 sha256 + 条目数 + ID/日期/原标题/slug + 取代解析表）冻结在 `docs/adr/legacy-mapping.md`；`migrate --apply` 是 `(快照, mapping)` 的纯函数、幂等、失败不落盘。**只改壳**：H1 加 ID、拆 `ID` / `Date`、`Status` 首词归一（括号 note 逐字）、`相关` → `Related`（内容逐字）、相对链接统加一级 `../`（基线 305 条）、删条目间 `---`；`Context` / `Decision` / `Consequences` 与额外 bullet（`被否决的备选` / `后续…`，基线 5 条）一字不改。
  6. **取代链只表达整条取代**：`Supersedes`（ID 列表）/ `Superseded by`（恰 1 个 ID）机器可验 —— `Superseded by` ⇔ `Status: superseded`、互指必双向、禁自指、禁环、目标必须存在；首词**照条目自身声明**归一（基线 4 条 `superseded by …` → `Status: superseded` + `Superseded by`，note 里「部分仍有效」逐字保留，不替它改判）；**部分取代**只在 note 里写的 8 条（7 条指向另一条 ADR）仍留原首词 + `Related`。`Related` 由 `相关` 改名而来（散文 + 链接 + 可选 ID token），单向允许。可选 `Tags`（开放词表）迁移**不回填**；未知 bullet 字段 pass-through 不报错。
  7. **单实现 `scripts/adr.py`**（stdlib only、无状态）：`next`（= `--next`）/ `new` / `check`（规则 R1–R12：命名 · ID 三处一致 · 唯一与复制（标题归一 / 正文哈希）· 必填字段与 `<TODO` 哨兵 · Status 闭集 · 取代链互指无环 · 引用可解析 · 序号连续（空洞须墓碑补齐）· ID 升序 ⇒ 日期非递减 · 索引逐字节同步 · 墓碑格式 · >120 行 / >10 KB 仅提示）/ `index` / `dup`（近似重复报告，不改退出码）/ `migrate` / `renumber`。检查内核是纯函数 `check_tree(files)`，三种输入源（目录 / `--staged` index 视图 / 内存 fixture）。
  8. **门禁**：`scripts/check-docs.sh` [D] 从「单文件日期非递增」改为「ADR 记录结构」并**委托** `python3 scripts/adr.py check`（旧判据退役；不改会让新索引树报「0 条通过」的假绿 ⇒ **必须与迁移同一个 PR**）；[A] 递归扫描本就覆盖 `docs/adr/`，[B] 映射表补一行，[C] 指针口径不变；`--selftest` 增补负样本；新增 `.githooks/pre-commit`（只查触及 `docs/adr/**` 或 `docs/ADR.md` 的暂存变更）；`.github/workflows/docs-check.yml` 不动。
  9. **不碰** 运行时 / 迁移号 / 契约 / 配置 / 依赖；迁移是单 commit 文档改动，`git revert` 可还原（窗口 = 无新格式条目落地之前；此后走前向修正）。
- **Consequences**：`docs/ADR.md` 从 107 条正文退成索引（107 行表）；`docs/adr/` 新增 107 个文件 + `legacy-mapping.md` + `tombstones.md`；`check-docs.sh` [D] 语义换了（旧「日期非递增」由「索引倒序 + R8/R9」机器保证）；新增 `scripts/adr.py` 与 `tests/test_adr_tool.py`；新 ADR 流程多两步（`adr.py next` / `check`）。已知限制：按日期的散文引用（34 处）本轮不改写、靠索引日期列与 mapping 兜底；`Tags` 开放词表会有同义词；`legacy-mapping.md` 冻结后不随新条目更新；旧 GitHub 标题锚点不保证可用（仓库内 0 处依赖）；容量约 27 年（按 7 天 18 条估算）。#339 的 non-goal（不归档 / 不删除 / 不截断、不改已 accepted 条目语义）由不变量 I4 与墓碑机制守住。
- **相关**：[ADR 稳定 ID 与一文件一决策](design/adr-stable-id.md) · [文档索引与编辑规范](README.md#编辑规范) · [提交历史策略](maintenance/history-policy.md) · [docs/ADR.md](ADR.md) · `scripts/check-docs.sh`、`.github/workflows/docs-check.yml`、`.githooks/pre-push`

---

## 2026-12-28: #134 D0 —— 学习审查走证据化决策：信号 ≠ 结论、意图 ≠ 事实、先比较后建议、评估只排序不越权

- **Status**：accepted（**0.8.0 设计定稿（docs-only）**；规格 [学习审查：基于证据的改进决策](design/learning-review-evidence.md)，实施拆解 M1–M6 尚未落地。前置：`learning-loop.md` §6 的刻印双出口 / 候选队列 / L1 沉淀 / L2 晋升 / 团队复盘 / handoff delta 边界不变；新增 `memory.db` 自愈三表 `learning_signal_observations` / `learning_proposals` / `learning_proposal_events`。）
- **Context**：#134 RFC 希望 memory imprint、skill candidates 与 learning review 共用「What should the agent do differently next time?」的证据化决策。现状是三条沉淀管道各答各的：闸门写 `memories`（有 `confidence`/`evidence_count`，没有证据引用 / 反例 / 版本 / 复查条件）；候选队列（`skill_candidates`）把「跨会话重复出现」≈ 值得技能，未验证能否防错、是否已有别处承载；复盘只产自由文本 `suggestion`（`review_insight_inbox` 按**正文**指纹去重 ⇒ 换措辞即新建议、同句重复入队）；审查智能体直接写记忆 / 技能；KB 收件箱模板已有 `what/why/evidence/scope/suggested_target/confidence` 但只覆盖 KB 一个落点。结果：一次偶发失败 / 一句纠正 / 一条版本变化「撞上什么入口就写进什么资产」，没有比较、没有结果追踪、没有复查与抑制。备选：(a) 给 `memories` 加证据 / 复查列并让各写入口按它判 —— 否决：记忆表是事实存储不是提案队列，schema churn 且仍无「建议」态；(b) 新建独立 learning 库 / 新存储服务 —— 否决：学习产物（`skill_revisions` / `skill_promotions` / 候选 / 收件箱）本来就在 `memory.db` 自愈表，另起库多一套备份 / 权限 / 漂移；(c) 新 `flow.db` 迁移放提案表 —— 否决：学习回路不占产品 schema 号（沿用 `skill_revisions` 先例，避免扩迁移面）；(d) 让建议自动应用（accept = 直接写） —— 否决：等于把写入边界与审批边界交给一个启发式，且失败难回滚；(e) 向量 / embedding 语义去重 —— 否决：引新依赖与漂移，词面匹配漏检的代价只是多一条提案；(f) 把重复摘要 / 多次复述当成多条证据 —— 否决：RFC 明确「one event 的多次摘要算一次观测」；(g) 统一成一个新写入口 / 新 agent 工具替换既有刻印 / 候选 / `remember` —— 否决：破坏三条通道各自的性质与权限边界（记忆是资产、候选是线索、建议是决策），且违背 opt-in 回归双字不变；(h) 开 HTTP 端点做建议管理 —— 否决：合并信任根动作，HTTP 证明不了 operator 身份，沿用本地 CLI 先例（同 `approval grants` / CLI 先例）；(i) 给个人记忆 / 技能加「跨 profile 比较」 —— 否决：#89 的根因就是 per-profile 调度配实例级读写；可见范围必须等于调用者权限；(j) 本决定。
- **Decision**：
  1. **共同对象**：`LearningProposal` = `{信号, 主张, 证据, 归属, 动作, 复查条件}`；三路生产者（刻印 / 技能候选 / 学习复盘与审查智能体）共用一条「比较后再写」的决策通道；**v1 只产建议**（suggestion-only），正式写入仍走既有通道（`remember` / 闸门 / `skill_manage` / `SkillPromoter` / KB 收件箱 / task 记录）。
  2. **信号 ≠ 结论**：六类信号闭集（`correction` / `repeated_failure` / `high_impact_incident` / `contradictory_guidance` / `obsolete_assumption` / `successful_method`）；**观测去重**按 `observation_key + session_digest(session_id, profile_id)`（同一会话 / 任务的多份摘要只算一次）；`repeated_failure` ≥ `min_observations`（默认 2）、`successful_method` ≥ `max(min_observations, memory.imprint.min_sessions)`（=3）；其余一次即可进入验证；**安静复盘**是一等结果（无信号 / 不过门槛 / 价值不足 ⇒ 零提案、不发通知）。
  3. **意图 ≠ 事实**：`claim_kind` 闭集 `preference | design_intent | behavioral`；偏好 / 设计意图只能由人的显式表述确认（`verification=intent`），**不得**被「现状未实现」当反例、**不得**写成现状事实；行为断言必须拿**权威证据**（`evidence_ref`：真实退出码 + 最小代表操作结果 / `path:line` + 内容摘要 / 真实测试结果 / 只读 API / 版本查询）核对；只有摘要或转述 ⇒ `provisional`（重复摘要**不**升级）；有未解决反例 ⇒ 不得 `verified`。
  4. **证据字段必填**：`evidence_ref` 带 `kind/ref/result/authoritative/observed_at/version/digest`；反例 `counterexamples`；`applicable_versions`；行为断言**必填** `recheck_condition`（闭集 `version_changed | content_changed | expires_at | before_apply | manual`，缺失自动补 `manual` + 缺省 TTL）。
  5. **价值只排序**：五维（`reuse` / `cost_of_error` / `judgment_gain` / `evidence_quality` / `stability`）固定权重；只影响先看哪条与每 tick 的 Top N（默认 3）；缺证据 / 缺权限 / 越可见范围 ⇒ 门在前，分数不能补偿；`provisional` 不排在 `verified` 之前；「确定性检查 / 回归测试能可靠防错」时**优先 `check`**，其次才是 skill / memory。
  6. **归属边界**：`destination` 闭集 `check | memory | skill | kb | task_record | none`；顺序 = check（确定性优先）→ skill（可复用程序，含分支 / 停止条件 / 验证）→ memory（稳定决策前提，scoped `scope=user/agent`）→ kb（案例 / 理由 / 被否决假设 / 证据，且必须项目绑定）→ task_record（瞬时进度 / 本轮结果）→ none；**一条程序一个 canonical source**，其余只能引用；稳定引用形如 `memory:<id>` / `skill:<name>@<revision_digest>` / `kb:<project_id>:<path>` / `task:<id>` / `check:<path>::<name>` / `proposal:<id>`。
  7. **比较后再写**：只搜调用者可见材料（本 profile 记忆 + L3/L2/L1 技能名称 / 摘要 / revision + 已绑定项目的 KB `search_project` + 当前任务记录）；搜不到可见材料 ⇒ 标 `scope_limited`、**不**给 create；动作闭集 `create | update | merge | reference | supersede | decline`（**拒绝也落库**，带原因）；每条带短 rationale + 有界 `proposed_change`；**扩权必须明示**（`requires_approval`）：L3→L2 走 `skill_promotion` owner 显式审批，私有→项目 KB 走 KB 收件箱 + 整理者，共享层不开新口子。用户显式要求「记住 X」而已有等价回归测试 / KB 条目 ⇒ `decline` + `reference`。
  8. **结果追踪与抑制**：事件闭集（`proposed|suppressed|compared|accepted|edited|rejected|deferred|applied|outcome_recorded|rechecked|expired|superseded`）落 `learning_proposal_events`（append-only）；区分 retrieved / applied / outcome；`fingerprint = claim_fingerprint + evidence_digest` 唯一 ⇒ 同主张同证据只存一行，`rejected` 后同证据再出现只写 `suppressed` 事件，**证据实质变化**才重开（`supersedes_id` 链，保留替代历史）；指标口径 = 重复错误率 / 重复纠正率 / 一次通过率 / 审查负担 / 应用率，**库存条数只作盘点**。
  9. **存储与接口**：三表落 `memory.db` 自愈 DDL（`CREATE TABLE IF NOT EXISTS`，只加不删，不动 `memory_schema_max`、不改 `flow.db`、无迁移文件）；**零 HTTP 契约变更**（操作数仍 196）；**不新增 agent 写工具**（v1）；建议经既有 `review_insight_inbox` 的 `kind='suggestion'` 文本条目（≤300 字符）回注、结构化细节留在提案表；新增本地运维 CLI `shepherd learning proposals list|show|decide|mark-applied|outcome|recheck`（`--accept/--edit/--reject/--defer` **只记决定，不改任何资产**）；后续落地 `deployment.learning_review.evidence.enabled`（默认 `false`）等五键，单一真源 `config_loader.DEFAULT_CONFIG`。
  10. **灰度与回滚**：默认关 ⇒ 现有路径逐字不变；单 profile 灰（`max_suggestions_per_tick: 1`，观察 ≥1 周：接受/拒绝比、审查负担、provisional 占比、旁路失败数、隐私事件为 0）；回滚 = `enabled: false` 即停（live），v1 无破坏性写入 ⇒ 无数据修复；删模块不影响既有流程（旁路 try + 延迟 import）。
- **Consequences**：三张新表 + 本地 CLI + 复盘 tick 一个旁路步骤（Step 2.7），`memory.db` 只加不删；v1 只在 opt-in 下跑、只产建议，收益（跨通道比较 / 证据化 / 抑制重复 / 结果追踪）是渐进兑现的；`provisional` 有 TTL，到期没有新证据即 `expired`（不保留永久未验证断言）；词面近重复会漏 paraphrase（代价 = 多一条提案，不是引依赖）；`proposal` 的 `value_score` 是排序启发式不是真理，靠证据 + 人决定兜底；共享目的地只能带脱敏摘要与引用，跨 profile 读不到；未量测（设计不宣称基线），灰度期按 §10.2 采集后再谈扩默认；`review_insight_inbox` 仍只保留 `kind/text`（不扩它的结构），结构化细节只在提案表；既有 6.x 各闭环、审批、KB、刻印/候选阈值与 `remember` 契约均不回归。
- **相关**：[学习审查：基于证据的改进决策](design/learning-review-evidence.md) · [学习闭环](design/learning-loop.md) §6.4–§6.8 · [记忆写入通道](design/memory-write-channel.md) · [独立审查智能体](design/review-agent.md) · [技能系统](design/skills.md) · [项目知识库收件箱与整理者](design/project-kb-inbox-curator.md) · [项目知识库检索](design/project-kb-search.md) · [审批作用域](design/approval-scope.md)

---

## 2026-12-28: #232 D0 —— terminal 分类冻结为可复算口径；只加只读替代工具（`list_dir` / `search_files` 三参数 / 只读 `git`），写动作与 `http`/`service` 不进工具面

- **Status**：accepted（**0.8.0 设计定稿（docs-only）**；规格 [terminal 的分类与替代工具](design/terminal-alternatives.md)，实施拆解 M1–M5 尚未落地。前置：[工具系统](design/tool-system.md) §3.4 / §5.1 / §5.2 / §5.3 与 [自我防护与审批](security/self-guard.md) §4.4 / §4.5 口径不变，SelfGuard 与审批引擎一字不改；新增 2 个只读工具 + 3 个可选参数，零迁移 / 零配置键 / 零 HTTP 契约变更。）
- **Context**：#232 的 7 天样本（19 会话 / 11,450 次调用）里 terminal 占 **49.3%**（5,646 次），其中 34.9% 是文件检查/文本处理、17.1% ad-hoc python、11.6% git、6.7% 进程/服务、3.5% http，57.4% 以 `cd … &&` 开头 —— 主通道是 terminal 不是别的工具。根因是「没有名词」（无列目录工具；`search_files(target="files")` 只能按名字搜）、「参数不像 grep」（`search_files` 缺 `-i`/`-F`/`-A|-B`）、「没有 git 工具」。本机 `audit.db` 复核：同窗口 951 行 / 5 会话（11,450 行那批数据不在本地），**比例结构复算得上** —— terminal 50.6%、换 banner-aware 分类法后 file_inspect 48.4%。备选：(a) 把 `ls` 做成 `search_files` 的一个动作（`target="list"`）—— 否决：`pattern` 必填与目录清单矛盾，10 个参数里 8 个用不上（判据 3 参数重叠 < 一半）；(b) 另起 `grep` 工具 —— 否决：与 `search_files` 重叠、两套内容检索必然漂移；(c) git 工具一次做全（含 add/commit/push）—— 否决：git 写判据只应有一份实现（`self_guard` 命令级），工具内重写 = 第二份判据 + 新增审批入口；(d) `http` / `service` 工具 —— 否决（本版）：新出站能力类 / 主机级共享 OS 用户，审批半径与凭据面要单独设计；(e) 把 terminal 改窄或让 `ls`/`grep`/`git` 进审批 —— 否决：伤真实工作流（管道/聚合只能拼命令），且与 #170 方向相反；(f) 只改提示词 / Zone 2 加指路 —— 否决（作为唯一手段）：提示没有可发现性也没有可审计性；(g) 用「桶是只读」去改审批判据 —— 否决：桶是词法的（首段承重不反映整条命令的风险；`&&` 后可能就在写），风险判定只走 SelfGuard；(h) 本决定。
- **Decision**：
  1. **分类法冻结**（可复算）：R1 切段（`&&`/`||`/`;`/换行）→ R2 剥前缀（环境变量赋值 / 包装词 / 跳过词）→ R3 跳过**横幅动词**（`echo`/`printf`/`date`/`sleep`/`false`/`pwd`）取首个承重动词 → R4 闭集动词→桶 → R5 双粒度（每条命令一个桶 + 全部段动词直方图）；另有 7 个形状信号（`cd_prefix`/`pipe`/`tail_or_err`/`heredoc`/`gt500`/`ge5seg`/`simple_readonly`）；`unparsed` 必须报数；每个百分比带 `(窗口, n)`。作废口径：按 `echo` 分类会把 `echo "==="; ls …` 记成 shell_misc（本机 26.6% vs #232 8.0%）。
  2. **P1（先做）**：`search_files` 补 `ignore_case` / `literal` / `context`（0–5，仅 `target="content"` 且 `output_mode="content"` 合法；三个都不给时 argv 与输出**逐字节不变**）；新增 `list_dir`（单动作只读；`path`/`depth` 0–3/`kind`/`sort`/`limit` 1–500/`show_hidden`；上限登记 `tool_limits.py`；重目录剪枝与 `search_files._relaxed_filters` 同源）。
  3. **P2**：新增 `git` 六只读动作（`status`/`log`/`diff`/`show`/`branch_list`/`rev_parse`）；固定 argv 前缀（`--no-pager --literal-pathspecs --no-optional-locks -c core.fsmonitor=false -c core.quotepath=false --no-ext-diff --no-textconv`）+ `GIT_OPTIONAL_LOCKS=0`/`GIT_TERMINAL_PROMPT=0`/`GIT_PAGER=cat`；`ref`/`range` 与 `path` 校验（不以 `-` 开头、`--` 分隔、无 shell）—— 关掉仓库自带 `core.fsmonitor` / 外部 diff 的代码执行面（比 terminal 更窄）；**写动作不暴露**。
  4. **不做**：git 写动作 · `http` · `service` · 独立 `grep` 工具 · 改窄 terminal · 用桶判风险。`service` / `http` 的重开判据 = 发布后第 4 周桶占比仍 > 5% 且卡在只读形态。
  5. **安全**：新工具全部 `risk=read_only` + `summary_turn: true` + `class: read` ⇒ 不弹审批、不调 `check_command`（无命令文本、无写动作，与 `read_file`/`search_files` 同路）；不新建权限类（能看到的今天 `read_file`/`search_files`/terminal 已能看到）；git 写判据仍只在 terminal 的命令级闸门（`_git_push_gate` / `_git_local_write_guard` / `_git_destructive_hit`）。与 #170 互补不替代：一方让只读写法被证明为 `read`，一方让这些调用根本不进 terminal。
  6. **度量**：M1 先落 `scripts/tool_call_audit.py`（同一份可复算脚本，只读打开 `audit.db`）；指标 = `terminal_share` / 桶占比 / `readonly_direct_rate`（#232 口径基线 34.5%，本机 27.5%）/ `cd_prefix_share` / `tail_or_err_share`；护栏 = `approval_requests` 里 `action='code.modify'` 与 `self_guard_events decision='approval'` 的周计数**不得上升**、新工具失败率 < 3%；目标窗口 = 发布后 4 周（7 天窗口），目标只是效率目标不阻断发布。
  7. **上线纪律**：新增可见工具触发可见面快照硬失败 ⇒ 上线卡必须 `python scripts/tool_visibility_snapshot.py --write` 重录并逐 profile 认过；不要的 profile 用 `capabilities.disabled_tools: [list_dir, git]` 否决；回滚 = 回退提交，无持久态。
- **Consequences**：文件检查与 git 读这两大块有了结构化出口（#232 样本理论天花板约 40–45% 的 terminal 调用），且不扩大权限类；代价 = 工具面 +2（31 → 33 个基座工具，M2/M4 各一次）、要同步语言包（`tool.label.*` / 动作文案）、图标（`TOOL_ICONS` 📂 / 🌿）、并发分类器、`tool_limits.py`、`tool-system.md` 边界表与可见面基线；已知限制：分类法是词法的（不做完整 shell 解析，`$(...)`/`bash -c`/`xargs` 内的动词看不到）、桶占比跨实例不可比（只有规则可移植）、#232 的 11,450 行绝对数在本机不可复算、`sqlite3` CLI 与 ad-hoc python 不在本文范围（归 `db_query` 白名单 / #282 / #170 / #213）。
- **相关**：[terminal 的分类与替代工具](design/terminal-alternatives.md) · [工具系统](design/tool-system.md) §3.2 / §3.4 / §5.1 / §5.2 / §5.3 · [自我防护与审批](security/self-guard.md) §4.4 / §4.5 · [审批作用域](design/approval-scope.md) §5.5 · `src/shepherd/tools/search_tool.py` · `src/shepherd/tools/tool_limits.py` · `scripts/tool_visibility_snapshot.py`

---

## 2026-12-28: #102 D0 —— profile 元数据唯一真源 = `profile.yaml`；`memory.db::profile_registry` 是唯一派生索引（可整表重建）；另两份同名副本退役

- **Status**：accepted（**0.8.0 已落地（M1–M5）**；规格 [profile registry](design/profile-registry.md) —— 落地 `src/shepherd/profile_files.py`（真源访问层）、`src/shepherd/profile_index.py`（`derive` / `read_index` / `rebuild_index`）、`src/shepherd/profile_cli/`（`registry rebuild` / `validate` / `profile`）、`src/shepherd/flow/avatar.py` 与 `src/shepherd/identity.py`（`display_name` 一条实现）、`src/shepherd/perception/capability_matrix.py`（声明源回配置）、`src/shepherd/config_loader.py` / `config_schema.py` / `config_validator.py`（`capabilities.capability_domains` 登记）、`src/shepherd/tools/db_query.py`（移除 `registry`）、`tests/test_profile_files.py` / `tests/test_profile_index.py`。）
- **Context**：同一个事实散在三份同名表里：`$SHEPHERD_HOME/registry.db`（`registry.py::Registry` 建/写，`profile create` 是唯一写手）、`$SHEPHERD_HOME/data/registry.db`（v0.3.1 前的遗留，0 字节、无表）、`memory.db::profile_registry`（006 建表 / 013 补 `capability_domains`；`flow/avatar.py::display_name` 与 `perception/capability_matrix.py` 在读，`_write_entries` 还会 auto-register）。实测：`profile create` 写了几个月，被读的那份一行没变 —— 7 个有配置的 profile 里 4 个显示名回落成 id、1 个显示旧值；`capability_matrix` 34 行里 23 行指向磁盘上不存在的 id；`capabilities.capability_domains` 6 份 YAML 声明被 `validate` 判 `UNKNOWN_KEY`（从没有读取点）。备选：(a) 索引搬回 `registry.db` —— 否决：无迁移账本、无 `capability_domains` 列、两个活读者都在 `memory.db` 侧，删 `memory.db::profile_registry` 还要重建 `capability_matrix` 的 FK；(b) 三份都留、靠 `sync` 保持一致 —— 否决：多写手永不收敛；(c) 读面读索引加缓存/TTL —— 否决：把事实与快照的差别交给刷新机制，正是本病根因；(d) 连索引一起删 —— 否决：`capability_matrix.profile_id` FK 与 `db_query` 的 SQL 面都要它，删表要重建表反而更大；(e) 把 `status` 四态写进 YAML —— 否决：零消费者零写路径；(f) `db_query` 留 `registry` 别名指向 memory —— 否决：一个库两个名字 = 又一份口径且语义欺骗；(g) `create`/`set` 后自动 rebuild —— 否决：写路径副作用扩散、唯一写手变成谁都可以；(h) 用 `built_at` 条目记新鲜度 —— 否决：载体基线冻结在 015，加列要另开迁移；(i) `display_name` 改读 `agent.json.display_name` —— 否决：那是远端登记快照，可能过期且依赖注册。
- **Decision**：
  1. **真源** = `profiles/<id>/profile.yaml`（存在即身份，`id` = 目录名）。不新增 YAML 键；`capabilities.capability_domains` 是既有键补登记（`DEFAULT_CONFIG` 默认 `[]` + `CONFIG_SCHEMA` 条目 + 形态 warning）。
  2. **唯一派生索引** = `memory.db::profile_registry`，定义是纯函数 `derive(profiles/*/profile.yaml)` 的投影（列形状不变、不加迁移）；唯一写手 `shepherd profile registry rebuild --apply`（缺省 `--dry-run`）；`profile create`/`set` 不写它；`capability_matrix` 不写它（auto-register 删）。
  3. **`registry.db` / `data/registry.db` 退役**：`src/shepherd/registry.py` 整个删除（不保留别名），`migration_runner.merge_registry_if_exists` 删除；两份文件先归档到 `data/backups/profile-registry-<UTC>.json`（0600）再显式 `rm`（工具只提示、不代劳）。
  4. **读者分层**：事实读（展示名 / 身份 / 配置 / 校验 / 陈旧判定）读 YAML；SQL 投影读（`db_query` `db="memory"`）读索引；`db_query` 的 `registry` 入口移除 + 专属迁移报错。
  5. **`display_name` 一条实现**：`src/shepherd/profile_files.py`（由 `profile_cli/filesystem.py` 上移）的 `declared_name` / `display_name`（`profile.name` → 回退 id，`mtime` 缓存，不碰 DB）；`avatar.display_name` / `identity.profile_display_name`（去 `profile.display_name` 旧别名）/ `deploy/service_unit.read_profile_display_name` 同源。
  6. **`status` 无真源 ⇒ 退场**：索引行恒 `'active'`；`profile list --status` 与 `Registry` 状态机（`_VALID_TRANSITIONS` / `set_status`）删除；不把四态写进 YAML。
  7. **陈旧判据** = 卫生段三段 `orphans / unmanaged / drifted`（逐列比较，不新增列），仍不参与退出码。
  8. **不丢数据**：归档先于落盘（失败不落盘）、`BEGIN IMMEDIATE` + `PRAGMA foreign_keys=ON`、先删 `capability_matrix` 孤儿行再删父行、内容列相等的行跳过（幂等，二次 0 变化）。
- **Consequences**：`profile registry sync` 子命令删除（`rebuild` 取代）；`profile list --status` 删除；`db_query` 少一个库名（给模型的工具面变化 ⇒ 记 release note）；`profile_cli/filesystem.py` 上移改名（6 个导入点 + 1 个测试改 import）；无 schema 迁移 ⇒ 降级安全（旧代码读到「`registry.db` 不存在」会建空库，表现为全部 `unmanaged`）。已知限制：索引仍会漂移（`set` 不同步是刻意的），`--dry-run` 是缺省、`validate` 卫生段指路。perception 层未接线 ⇒ 当前无现网影响。
- **相关**：[profile registry](design/profile-registry.md)、[配置与实例管理](design/configuration.md) §2.1、[感知层](design/perception.md) §六、[会话与记忆](design/session-and-memory.md) §4.9、源码 `src/shepherd/flow/avatar.py`、`src/shepherd/perception/capability_matrix.py`、`src/shepherd/tools/db_query.py`、`src/shepherd/profile_files.py`、`src/shepherd/profile_index.py`、`src/shepherd/profile_cli/`

---

## 2026-12-28: #213 D0 —— 审批决策带作用域 once / session / always：闭集可记忆类别 + 账本化 grant + grant 只降询问频率不改判据

- **Status**：accepted（**0.8.0 设计定稿（docs-only）**；规格 [审批作用域](design/approval-scope.md)，实施拆解 M1–M5 尚未落地。前置：`approval.md` §4.4 四段式与 §4.5 审批人身份口径不变，新增 `approval_requests.scope` 一列 + `approval_grants` 一表。）
- **Context**：`ApprovalEngine.request()` 的决策是一次性的 —— 不表达「这一类以后还批不批」，也没有「模式」这个可比对的对象。实测：3 天 117 张审批卡（103 批准 / 14 超时，600 s fail-closed 后果是命令没跑）；7 天 `code.modify` 195 张（P0），其中 135 张是 `python3 … sqlite3 …` 对 `*.db` 的脚本、130 张被批；一个 agent 7 分钟内为**同一条只读 `SELECT`** 的 7 个写法弹了 7 张卡；一次升级会话 5 张卡（≈50 分钟）全超时，操作者最后把产物写到保护目录外绕开闸门。备选：(a) 按完整命令 / 哈希记忆 —— 否决：变体永不命中（7 写法 7 卡）；(b) 用户手写 glob 白名单（Hermes `command_allowlist`）—— 否决：glob 易过宽、判据不进键（记忆绕过证明）、无 profile 边界、无 TTL、无 granted_by；(c) `always` 写进 `profile.yaml`（Hermes 做法）—— 否决：配置是声明不是账本（无归属人 / 无 TTL / 无撤销 / 与共享配置写入并发冲突）；(d) 用 `approval_requests` 反查「上次同 target 批过」—— 否决：把一次性决策变成隐式永久授权；(e) 只做 session 不做 always —— 否决：跨会话 / 重启即失效，而量测的 135 张卡跨数天；(f) 只做 always 不做 session —— 否决：只想在本会话放宽的 operator 无处可去；(g) `unknown` 且无证据也一律可记忆 —— 否决：等于给「证明不了 → 批过 → 以后不用证明」开绕过通道；(h) 在 HTTP 上开 grants 管理端点 —— 否决：合并信任根动作，HTTP 证明不了 platform-admin（与 #405 同口径）；(i) 永久 grant / 自动续期 —— 否决：永久旁路无复审节拍；(j) 本决定。
- **Decision**：
  1. **作用域三值**：`once`（默认，今天的行为）/ `session`（本会话）/ `always`（跨会话 30 天，可撤销）。`approval_requests.scope TEXT NOT NULL DEFAULT 'once'`（纯加列，老行不回填）；`ApprovalRequest` / `resolve(..., scope=...)` / 卡片回调都带这个闭集。
  2. **`session` 不落库**：进程内 `(profile_id, session_id, pattern_key)` 表（`approval/grants.py`，`threading.Lock` + 每会话 64 键 / 128 会话上限）；**会话 = 运行时 session id**（`sessions.id`，与 `tools/registry.py::set_session_id` 同一个值）⇒ 换会话 / `/new` / 会话重置 / 进程退出即失效。新增第三个 ContextVar `_session_id` + `set_session_id()`（`core/loop.py`、`cron/executor.py` 与 `set_session(...)` 同点写入）。session id 未知 ⇒ 不出「本会话允许」按钮，收到该回调降级 `once`。**CLI 撤不了 session**（不在库里）。
  3. **`always` 落 `flow.db::approval_grants`**（flow 迁移 **072** + 四处同改）：`(profile_id, pattern_key)` 唯一索引 ⇒ 再次授予是 upsert（刷新 `expires_at` / `granted_*`、清 `revoked_at`），幂等恒 1 行；`expires_at = granted_at + 30 天`（常量 `APPROVAL_GRANT_TTL_DAYS`，**不设配置键**，无自动续期）；撤销写 `revoked_at/revoked_by/revoke_reason` 不删行；`use_count` / `last_used_at` 记收益。撤销 / 列举 / 清理 = 本地 CLI `shepherd approval grants list|revoke|prune`（**无 HTTP 端点、无 agent 工具**）。
  4. **可记忆 = 闭集（正向白名单，默认不可记忆）**：`action=code.modify` × `tool=terminal` × `category=self_modify` × `target_class=other`（data / 自定义保护目录）× 命中是目录级 × **无写信号**（`_extract_write_targets` 空、`_sqlite3_write_hit` 为 None、无 SQL 写关键字、无 `PRAGMA x = y` 赋值、`verdict != write`）× **扫描完整**（脚本都读得到 / 未截断 / 命中路径可解析 / 无嵌套内联）× **有只读证据**（`mode=ro` / `SELECT`·`.tables`·`.schema` / 只读 shell 动词）。写、无证据的未知、扫描不完整、`target_class≠other`（remote/soul/framework/shared_skills/protected_file/profile_config）、`category≠self_modify`（git_destructive/self_process/…）、非 guard 动作（`story.*`/`project.*`/`cron.*`）一律 `once` —— 故 #242 新开的审批档位**默认 once**，不需要改代码。
  5. **模式键 `{category}|{verb}|{form}|{target}|{evidence}`**（`approval/pattern.py::derive_scope_hint`）：`verb` = 承载段程序名、`form` = 闭集 `c|heredoc|stdin|script|cli`、`target` = 首个命中的保护路径（`~` 前缀归一、保留相对深度）、`evidence` = 闭集 `ro|select|readverb|none`。**键里不含命令正文 / SQL 全文 / 源码 / 时间戳 / 临时路径**（键可直接印在卡片上）；含 `$VAR`/通配符/多保护根/超 512 字符 ⇒ 不可记忆。#170 改的是 `read` verdict 的证明侧，不动这三个派生函数（`read` 命令不查 grant）。
  6. **grant 只降低询问频率，不改判据**：`allow` / `deny` 判定顺序与文案不动（能证明只读的命令本来就 allow、**不查 grant**；`write`/`deny` 永不参与）；`suppress_approval_requests()` 作用域**不查 grant**（子智能体照旧直接拒）；grant 按发起请求的 profile（`requester = agent:<profile>`）精确匹配，**不跨 profile**；lookup 侧与建 grant 侧**都**判 `eligible`（伪造 scope 只按 `once` 记 + `grant_refused:ineligible` 审计）。命中 ⇒ `record_grant_covered`：写一条 `approval_requests`（`decided_by='grant:<id>'`、`scope=<grant.scope>`）+ 一行 `self_guard_events`（`decision='allow'`、`matched='grant:<id>'`）→ 返回 True，不等卡。
  7. **决策与授予同一事务**：`resolve()` 条件更新（`WHERE id=? AND status='pending'` + rowcount 守卫）与 grant upsert 同库同事务，**先提交后 `Event.set()`**；任何一步失败整笔回滚 ⇒ 审批保持 pending（无半截态）。`self_guard_events.decision` 仍是 `deny|allow|approval` 三值闭集。
  8. **卡片**：可记忆的卡给 4 枚按钮（`approve_once` 主 / `approve_session` / `approve_always` / `reject`；`shepherd_action` 新三值，旧 `approve` 仍等价 `approve_once`），正文与脚注之间多一行「将记住：`<pattern_label>` · 仅限本 profile · 30 天可撤销」；**不可记忆的卡仍是今天的 2 枚按钮、一字不改**；`story.delete` / `story.complete` 专用渲染不动。`context.scope = {eligible, pattern_key, pattern_label, session_id}` 是请求期写的唯一 hint（卡片渲染 + resolve 建 grant 两处消费）。
  9. **零 HTTP 契约变更**（操作数仍 196）；不改 `api/`、不改 `resolve_identity`、不新增配置键 / 环境变量 / Python 依赖 / `domain_events`。
- **Consequences**：多一张表 + 一列 + 一个进程内表；`session` 不跨进程（重启后要重问一次，fail-closed 方向）且 CLI 撤不了；`evidence` 是**词法标记不是证明** ⇒ 对 `unknown` verdict 的 grant 语义是「同形状同证据标记的未证明命令不再询问」，靠 30 天 TTL + 可撤销 + `target_class=other` 小口子 + 每次复用留痕兜底；模式粗粒度（`target` 到保护目录一级，不区分 SQL 表 / 列）—— 这正是要的合并，代价由卡片显示 pattern 让操作者决定；lookup 与 revoke 的竞争只对撤销提交之后开始的请求生效（本地 SQLite，不做跨进程锁）；#170 落地越多，可记忆集合越小（预期收益由「直接 allow」吃掉，方向正确）；牧笛仓的 `actions` 仍只发两枚按钮是独立 follow-up；迁移号 071 归 #405（`decided_by_uid`），本文占 072。
- **相关**：[审批作用域](design/approval-scope.md) · [审批与风险分级](design/approval.md) §4.4 / §4.6 · [自我防护与审批](security/self-guard.md) §七 · [审批人规范身份](design/approval-identity.md) · [迁移基线](design/migration-baseline.md)

---

## 2026-12-28: #296 D0 —— 项目级 / 仓库级 AGENTS.md 走同一套上下文注入：五层发现域、管理员层高于仓库层、预算按优先级倒着发

- **Status**：accepted（**0.8.0 设计定稿（docs-only）**；规格 [团队规范 AGENTS.md](design/agents-md.md)，M1–M4 待实施。0.7.x 的 instance / profile / project 三层与「顺序即优先级」保留，新增 `repo` / `nested` 两个**仓库层**并把 `project` 层接上线）
- **Context**：#40 的加载器写了三层（instance → profile → project），但 `gateway/core.py` 只传 `profile_id` ⇒ `projects/<id>/AGENTS.md` **不可达**；`project_paths` 指向的工程目录里那些真正写仓库约定的 `AGENTS.md` 从来没读过；没有嵌套 / 最近目录发现；`docs/design/agents-md.md` §9 的 gating（「等 `project.yaml`」）已过期；单一 128 KiB 钱包按读序吃满 ⇒ 最具体的 `project` 层最先被挤掉；`gateway/tool_use_enforcer.py` 的冲突句还声明着一个载不进来的层。备选：(a) 只接 `project` 层（最小修复）—— 不够：仓库自己的规范仍然读不到；(b) 让管理员把仓库约定抄一份进 `projects/<id>/AGENTS.md` —— 否决：两份拷贝必然漂移，且抄的是别人的仓库；(c) 把仓库 `AGENTS.md` 当管理员级可信、按单一顺序「最后者赢」—— 否决：仓库文件可能由贡献者、上游同步或工具写入，不能让它压过实例级安全规定；(d) 工具调用时按目标路径注入（lazy on touch）—— 否决：`assemble()` 在循环之前拿不到目标路径，注入进工具结果会随历史压缩丢失、要靠会话级去重状态决定是否重发，还会重复喂大 context；(e) 向上找 `.git` 再读祖先目录 —— 否决：越出管理员登记的工程路径边界；(f) 读 `AGENTS.override.md` / `AGENTS.local.md` / `CLAUDE.md` 等别名与 local overlay —— 否决：标准只要求 `AGENTS.md`，别名另立议题；(g) 新配置键 / 灰度开关 —— 否决：没有要灰度的新入口（文件不存在 = 旧行为），配置面留给真需要时；(h) 本决定。
- **Decision**：
  1. **五个发现域**：读序（= 注入序，由宽到窄）`instance → profile → repo → nested → project`。`repo` = 每个项目工程路径 `<path>/AGENTS.md`（`project_paths`，primary 在前，≤8 个路径）；`nested` = 该路径之下有界扫描（深度 ≤3 层、每个路径 ≤200 个目录、BFS 按名排序、跳过隐藏目录与 `node_modules`/`__pycache__`/`dist`/`build`/`target`/`coverage`），同路径内按（深度升序、相对路径字典序）。标签 `repo:<绝对路径>` / `nested:<绝对路径>`；固定路径三层标签不变。
  2. **优先级两档**：**管理员层**（instance / profile / project）**高于仓库层**（repo / nested）；同层内靠后越具体（管理员层 `project > profile > instance`；仓库层目录越深越具体）。注入文案第一段（`_ORDER_NOTE`）与 `tool_use_enforcer` 冲突句同口径改写（「用户指令 > 管理员规范 > 仓库规范 > 技能」）。
  3. **项目上下文与 P-Tools 同源**：回合 scope = ① 会话焦点 Story → `flow.projects.resolve_story_project`（与路径工具同一解析入口）→ `(project_id, all_paths)`；无 Story 时回落 ② 群话题项目绑定（`SessionManager.resolve_project` → `list_paths`，受既有 `projects.enabled` 门禁）。`ContextAssembler.assemble()` 新增两个 keyword-only 参数（`project_id`、`repo_paths`，默认空）透传 `load_agents_md(profile_id, project_id, repo_paths=…)`；解析失败 / 库坏 ⇒ 当「没有项目上下文」，**不** fallback。
  4. **安全**：仓库层只读普通文件（`lstat` 是符号链接即跳过）、不进入符号链接目录、候选与工程路径取 `realpath` 且候选必须落在该路径内；`project_id` / `profile_id` 走与 `flow.projects.get_project_home` 同一套非法 id 校验；所有层继续**不解析 / 不执行 / 不当工具指令**；仓库层**不能授予权限**（SelfGuard / 审批 / 工具注册表的真源仍是代码与配置）。
  5. **预算仍 64 KiB/份、128 KiB/总量，但分配顺序倒置**：`project → profile → instance → nested（深层先）→ repo 根`，输出仍按读序；截断标记与「未注入」清单沿用，发现上限另给一条声明；这是对「总量 128 KiB」既有用例的**契约变更**（被挤掉的不再是最具体的层）。
  6. **不缓存**：每轮现读文件 + 现做有界目录扫描，增删改下一轮生效；前缀随之变化 ⇒ 该会话前缀缓存失效一次（与「改了就下一轮生效」同一取舍）；注入文案不含时间戳 / 文件大小，同内容逐字节稳定。
  7. **注入位置不变**：仍是 Zone 1 `[3.7]`（边界规则之后、Zone1→2 分隔之前），`build(agents_md=…)` 签名不变；空串 ⇒ 一个字节都不加。
  8. **零配置面**：不新增配置键 / 环境变量 / 迁移 / API / 灰度开关；无任何 `AGENTS.md` 时逐字不变；`cli.py` 交互式 CLI 不接（已知边界）。
- **Consequences**：`projects/<id>/AGENTS.md` 与仓库根 / 子树的 `AGENTS.md` 下一轮即生效；管理员层永远压得住仓库层（仓库内容不能靠文本越权）；被挤掉的一定是最宽的那层且页脚明说；升级无迁移，回退 = 删掉文件。代价：每轮多一次有界目录遍历（毫秒级）；仓库文件变更或换 Story 会让本会话前缀缓存失效一次；深于 3 层、超 200 目录、超 8 个路径的规范不发现（文本明说「不发现」）；仓库 `AGENTS.md` 尚未纳入 `protected_files`（工具可写，属后续 SelfGuard 议题）；不读 `project.yaml`、不注入知识库入口文件。
- **相关**：[团队规范 AGENTS.md](design/agents-md.md) · [项目家](design/project-home.md) · [群 → 项目绑定](design/project-binding.md) · [配置与实例](design/configuration.md) · [工具系统](design/tool-system.md)

---

## 2026-12-28: #405 D0 —— 审批人规范身份走显式身份链接（不改绑、不自动合并）、审批记录双键、旧归属可证才修

- **Status**：accepted（**0.8.0 设计定稿（docs-only）**；规格 [审批人规范身份](design/approval-identity.md)，实施拆解 M1–M4 尚未落地。前置：`approval.md` §4.5 的机器键 + 名字快照口径不变，新增 `decided_by_uid` 一列。）
- **Context**：飞书审批卡决策落 `approval_requests.decided_by = open_id`（app 级），下游 `human:<open_id>` → `resolve_member_identity()` → `account_bindings` → **聊天侧 uid A**（无 `display_name`）；同一个人的 IdP 登录身份是**另一个** active human uid B（持 `display_name`、tenant 绑定）。两者**无共同键**，于是审批建的项目 owner / `created_by` 落在 A，UI 显示空白名，运维手工迁 owner。备选：(a) `resolve_identity` 启发式推 B —— 否决：跨弱标识猜测，违反 `unified-uid.md` §3.3；(b) 自动合并 / 迁绑定 —— 否决：不可逆、无确认；(c) 用 `bind(allow_move=True)` 把 `open_id`/`union_id` 改绑到 B —— 否决为**本版**主方案：改的是**全部**飞书消息的身份解析（会话 / 记忆 / 既有成员行断档），范围远超「审批归属」；(d) 新 HTTP 端点 / app scope —— 否决：合并人类身份是信任根动作，HTTP 证明不了调用进程 unit；(e) 只在读时现解析不落列 —— 否决：历史决策随链接漂移、审计不可复现；(f) 回填老审批行 —— 否决：用今天的链接改写当时证据；(g) 只改 `project_tool` —— 否决：其他审批动作与已误铸数据仍在；(h) 本决定。
- **Decision**：
  1. **显式身份链接** `identity_links`（`identity.db` 纯加表，`identity_store._ensure_schema()` 自愈，不占迁移号）：`alias_uid → canonical_uid`，alias 唯一 active 链接、无链（canonical 不得是 alias）、行只追加（撤销 `status='revoked'`）。**唯一写入口 = 进程内已证明的 platform-admin CLI**（`shepherd identity link|unlink|links`，与 owner claim / 身份属性 override 同证明链；无 HTTP、无新 scope、无 `--by`）；写 `identity.link_created|revoked` 领域事件，写失败整笔回滚。**不改绑 `account_bindings`、不合并 / 停用 uid**。canonical 资格 = active human + 至少一条 active 登录侧绑定（`scope ∈ {tenant, global}` 且 `channel` 形如 `<issuer>:<tenant>`）；无 IdP 部署没有链接 ⇒ 行为与今天一致。
  2. **决策时解析 + 双键落库**：新模块 `approval/decider_identity.py::resolve_decider`（只读、只做精确三元组查、不在回调线程做网络查询）。`approval_requests.decided_by_uid TEXT NOT NULL DEFAULT ''`（flow 迁移 **071** + 四处同改，老行不回填）+ `context.decided_identity` 证据。判定：渠道键命中唯一 active 绑定 → 有 active 链接则 canonical（`binding+link`），无链接则**保留聊天 uid**（`binding`）；凭据主体 `credential`；多候选 / 冲突 / 目标坏 / 成链 / 账本不可读 ⇒ **fail closed**（`decided_by_uid=''`，不铸造归属）。`resolve()` 收紧为 `WHERE id=? AND status='pending'` 条件更新。
  3. **审批驱动写入用 canonical uid**：`project_create` 的 `created_by` + owner（解析失败 ⇒ `create_failed` 零写入）、`cron renew` 的 `approved_by` / 审计 `changed_by`、`issue_archive` 回执 `approved_by`；`project_actions.decide_request` 同事务写 `decided_by_uid`。展示名解析（`people_lookup`）跟随链接兜底（老卡也读出名字）。
  4. **链接不是授权**：授权判定（`project_members` / `grant` / `agent_ownership` / `acting_as=owner`）一律按 uid 字面，不跟随链接；**同人比较**（`authz.approve_grant` 自批、`project_actions` 的 `self_approval`）改用 `same_human()` 跟随 active 链接。
  5. **旧数据只修可证明的**：`shepherd identity repair-approval-ownership`（默认 dry-run；`--apply` 需 proven admin + SQLite Backup API 备份 + `BEGIN IMMEDIATE` 单事务 + 幂等 + `ownership.decider_repaired` 事件）只处理 active link 的 alias 且 `projects.created_by=alias` **且** alias 仍是 active owner 的项目（`rename` 或 `merge`，保至少一名 active owner）；`not_approval_minted` / `pending_grant_on_alias` / `canonical_not_active_human` 等只列歧义不改。不碰审批行、老事件、`cron_grants`、`agent_ownership`。
  6. **零 HTTP 契约变更**（操作数仍 196）；不改 `resolve_identity` 语义；不新增配置键 / 环境变量 / 依赖。
- **Consequences**：新表 + 新列 + 两个领域事件；`decided_by_uid` 是决策时快照（写了不改，撤销链接不回溯）；无链接部署逐字不变；解析 fail-closed 时审批后建项目会失败（带稳定错误码与证据，不留半截）；跨库无分布式事务（解析只读在 flow.db UPDATE 之前）。后续可选另立「身份统一」设计（#405 选项 1 的绑定改绑）与自助并号 UI，本版不做。
- **相关**：[审批人规范身份](design/approval-identity.md) · [审批与风险分级](design/approval.md) §4.5 · [统一身份](design/unified-uid.md) · [智能体身份](design/account-identity.md) §6.8 · [接入补成员](design/access-and-membership.md) §1.3 · [智能体归属](design/agent-ownership.md) §七 / §9.3

---

## 2026-12-28: #425 D0 —— 全局身份目录用 app 能力标签 `identity:directory:read`、`last_seen_at` 落账本一列、认证链节流写

- **Status**：accepted（**0.7.3 已落地（M1）**，契约 `GET /v1/identities`（196 操作）+ `IdentityProjection.last_seen_at_ms`；部分取代同日早前「#425 身份枚举只做『项目范围』」条目的第 2、3 点：`GET /v1/identities` 与 `last_seen_at` 已补上；该条的项目范围枚举口径（`GET /v1/projects/{projectId}/identities`、`project:read`、扫描窗口、游标 scope）继续有效；0.7.3 发布准备已收口：`info.version` = 0.7.3、`docs/README.md` 的 196 操作数已与契约对账）
- **Context**：0.7.2 的 #425 只交付项目范围枚举，留下两件不做：全库 `GET /v1/identities`（「需要尚不存在的系统级授权模型」）与 `last_seen_at`（「没有数据源 + 认证热路径写库」）。用户 2026-12-28 裁定单开 0.7.3 把两件补齐（按「完整解决」而不是再做项目范围裁剪）。硬约束：不引入可伪造 header；不造第二套角色模型；不把认证变成会失败 / 变慢的写路径；不伪造历史活跃数据。前提已核实：内核仍无人类系统角色（`authz.ROLE_ORDER` 只有项目四级），HTTP 仍证明不了 platform-admin（#442 条目的 unit 证明结论）；但 #442 M6 已把 `app_profiles.scopes` 做成有 enforcement 的 app 能力标签（`identity:attributes:sync|write`，默认关闭、CLI 授予、`identity.app_scope_changed` 审计）。备选：(a) 放开给任何已登录者 —— 否决：全库名册公共化；(b) 新造平台管理员角色 / 新表 —— 否决：第二套授权模型 + 要连证明链一起造；(c) 复用 `workflow:manage` —— 否决：每个项目 maintainer / owner 都持有 ⇒ 任意项目管理员可枚举全库，且语义不符；(d) 管理员 header / query 口令 —— 否决：自述不是证明；(e) `?project_id=` 过滤 —— 否决：与项目路由重复、授权与错误语义二义；(f) `last_seen_at` 从 sessions / audit 派生 —— 否决：跨库 + 口径二义 + 探测面；(g) 独立活动流水表或无限频写 —— 否决：写放大与隐私面；(h) 本决定。
- **Decision**：
  1. **授权 = app 能力标签，不是新角色**：`GET /v1/identities` 仅「持有效凭据的 `kind='app'` active 身份 + `app_profiles.scopes` 精确含 `identity:directory:read`」可调；不足一律 403 `forbidden`（`details.reason=identity_directory_scope_required`，人类 / agent / 无 scope 的 app / 缺 `app_profiles` 表响应逐字相同）；无凭据照旧 401。闭集 `IDENTITY_APP_SCOPES` 2 → 3 值（`flow/identity_attributes.py::SCOPE_DIRECTORY`）；授予 / 收回仍走 `shepherd identity app-scope set <app-uid> --scopes …`（同事务 `identity.app_scope_changed`、operator 证明）；**默认关闭**（无内置 app 带）；枚举调用本身不写事件；无 HTTP 写 scope 面 ⇒ 不可自授；`acting_as` 借不到（scope 按 effective uid 判）。项目范围路由与权限不变，全局 scope 不绕项目隔离（非成员读项目路由仍 404 `project_not_found`）。
  2. **API 契约**：`GET /v1/identities?kind=&status=&limit=&cursor=` —— 闭集参数；`kind` ∈ `human|agent|app`、`status` ∈ `active|disabled`、`limit` 50 / 上限 200；**不加 `project_id` 过滤**（项目维度走项目路由）；`ORDER BY created_at ASC, uid ASC`，账本单表单库 keyset（过滤落 SQL ⇒ 页恒满，仅末页可短，无扫描窗口）；游标签名 scope `(kind, status, viewer_uid)`；条目 = `IdentityProjection`（含可见 `attributes` + `last_seen_at_ms`），无 `project_role`、无 `exists:false`；写方法 405；静态路由与 `/lookup`、`/resolve`、`/{uid}` 同层登记、静态优先。契约 **+1 path / +1 操作（195 → 196）**、新增 `IdentityDirectoryPage`、`IdentityProjection` 增恒定键 `last_seen_at_ms`（进 `required`）；改 `ProjectIdentity` 与项目枚举描述的「恒不带 last_seen_at」措辞；无新错误码（复用 `forbidden` / `invalid_kind` / `invalid_status` / `invalid_cursor` / `unknown_parameter` / `offset_not_supported`）。
  3. **`last_seen_at` 唯一数据源 = 身份账本一列**：`identities.last_seen_at TEXT NOT NULL DEFAULT ''`（本地时间串；空串 = 未知）；契约字段 **`last_seen_at_ms: integer|null`**（`api/db.py::local_ms()` 换算，与 `archived_at_ms` 同函数；`null` 不区分「不可见」与「从未记录」；停用目标 / 老库存量为 `null`；不用 `0` 哨兵）。不回填、不从会话 / 审计派生、不建活动流水表；盖章只写这一列，不动 `updated_at`、不写事件。
  4. **写入 = 唯一入口 + 两道限频**：`identity_store.touch_last_seen(uid, *, now="")`；进程内 per-uid 300s 合并（LRU 4096）+ SQL 条件 `UPDATE identities SET last_seen_at=? WHERE uid=? AND (last_seen_at='' OR last_seen_at<?)`；`LAST_SEEN_THROTTLE_SECONDS = 300` 常量（不设配置键）；`mode=rw` 只开已存在库（`busy_timeout=200ms`），缺库 / 缺列 / 被锁一律返回 False 并吞异常（认证不失败）；不建库、不建表、不 ALTER。入口（只在成功之后、只盖持有人 / 被解析 uid）：`api/auth.py::authenticate`（持有人在 `agent:<uid>` 派生之前；覆盖全部 bearer 路由）、`_portal_exchange`、`_agent_exchange`、`_agent_enrollment`、`gateway/feishu_identity.py::resolve_sender_id`（含缓存命中出口）、`plugins/platforms/web/identity_link.py::ensure_uid`、`plugins/platforms/web/embed.py::_resolve_or_error`、`plugins/platforms/flute/adapter.py`（抽 `sender_uid_of`，只认形状合格 `sender_uid`）；MCP 由 API 入口覆盖（不另写）；本地 CLI 不盖。
  5. **隐私 / 可见性**：`last_seen_at_ms` 只对本人 / 目标的 active owner / 共享 active 项目的读者 / 持 `identity:directory:read` 的 app / 进程内 platform-admin 给值，其余 `null`（恒定键；`null` 不区分不可见与未知 ⇒ 无探测面）；复用 `is_identity_owner` / `_shared_project_members` / `app_scopes`，判定放 `flow/identity_attributes.py::last_seen_visible`；**不参与任何授权判定**；单列覆盖写、无历史轨迹、不记 IP / UA / 设备；保留期 = 身份行寿命，运维可置空清除（不新增 API）。
  6. **迁移：不需要 flow 迁移，071 不占号**（flow latest 070 已确认）—— `identities.last_seen_at` 由 `identity_store._ensure_schema()` 幂等自愈补列（`#386` `nickname` 同块、并发 `duplicate column name` 兜底），新老列序一致（新库 `CREATE TABLE` 表尾带列）；`schema_baseline`、升级窗口、冻结快照、`migrations/`、`flow/db.py` 零改动；无新配置键 / 环境变量 / 依赖。
- **Consequences**：全局目录交到持 scope 的 app 手里（默认谁都不行，运营要显式 `app-scope set`，审计可查）；人类仍没有 HTTP 侧全库枚举（走 CLI / 直读）。`last_seen_at` 粒度 5 分钟且只是「记录到的最近露面」，UI / 文档不得当在线。每次认证多一次节流写尝试，绝大多数请求被进程内合并挡掉，最坏代价是 200ms 锁等待被丢写（不影响认证）。代价：`IdentityProjection` 多一个恒定键、`ProjectIdentity` 契约措辞翻转（0.7.2 客户端若做严格字段白名单要同步）；读 `identity.db` 的消费者会看到 `identities` 多一列（`DEFAULT ''`，旧代码忽略）；既有「读面账本逐字节不变」断言在调用者本身在账本里时要按 `last_seen_at` 列放宽。契约操作数 195 → 196，`docs/README.md` 与 `info.version` 已在 0.7.3 发布准备收口（196 操作数 + `info.version` 0.7.3）。
- **相关**：[account-identity](design/account-identity.md) §6.3 / §6.4 / §6.5 / §6.6 / §6.7、[access-and-membership](design/access-and-membership.md) §3.3、[custom-fields](design/custom-fields.md) §9.3.3、[api-v1.yaml](contracts/api-v1.yaml)、`src/shepherd/identity_store.py`、`src/shepherd/flow/identity_attributes.py`、`src/shepherd/api/auth.py`、`src/shepherd/api/app.py`、`src/shepherd/api/reads.py`、`src/shepherd/gateway/feishu_identity.py`、`src/shepherd/plugins/platforms/web/identity_link.py`、`src/shepherd/plugins/platforms/web/embed.py`、`src/shepherd/plugins/platforms/flute/adapter.py`、`tests/test_api_identity_directory.py`、`tests/test_identity_last_seen.py`

## 2026-12-28: #425 身份枚举只做「项目范围」—— 不新造系统级角色、不绑 `last_seen_at`、扫描有上限

- **Status**：accepted（0.7.2 落地，契约 `GET /v1/projects/{projectId}/identities`；第 2、3 点由同日「#425 D0 —— 全局身份目录用 app 能力标签 `identity:directory:read`、`last_seen_at` 落账本」条目取代：`GET /v1/identities` 与 `last_seen_at` 在 0.7.3 补上；本条的 project 范围枚举口径继续有效）
- **Context**：#425 要求补「身份集合读面」（现有点读 / 批量 resolve / 外部 lookup 都不能枚举）并加 `last_seen_at`，提案是 `GET /v1/identities?kind=&status=` 加「platform-admin 见全部」。核代码后两处前提不成立：① 内核没有 platform-admin —— `authz.ROLE_ORDER` 只有四级**项目**角色，把整库目录挂在它下面等于要么新造一套系统级授权模型，要么退化成「任何登录者枚举全库身份 + owner 关系」；② 内核不记录「最新认证活动」—— `authenticate()` 是纯读，`last_seen_at` 需要新列 + 认证热路径写库（限频 / 写放大），与身份账本的只读契约冲突。备选：(a) 全库枚举 + 新系统角色 —— 否决：授权模型是另一件事，会把可立刻交付的读面拖进大改；(b) `GET /v1/identities?project_key=` —— 否决：项目键二义（`projects.name` vs `projects.project_key`），且无项目范围的入口本身放大隐私面；(c) 项目子路径 + 复用 `project:read`（本决定）。
- **Decision**：
  1. 只加**项目范围**枚举 `GET /v1/projects/{projectId}/identities?kind=&status=&limit=&cursor=`，**不加** `GET /v1/identities`。权限复用 `project:read`（与 `/members` 同口径）：非成员 / 项目不存在 ⇒ 404 `project_not_found`（两者响应逐字相同，不泄露存在性）。不新造 `identity:read`、不新造系统级角色。
  2. 不绑 `last_seen_at`：不返回该字段、不建列（写路径另立设计）。
  3. 跨库分页：主游标 = `project_members` 既有 keyset `(granted_at_ms, id)`（排除已撤销），身份账本另库不能 JOIN ⇒「成员行分页 → 整窗一次批量投影」。单次请求扫描上限 200 行；过滤命中率低时页可不足 `limit`（可为空）并带 `next_cursor`（游标指向最后一条已检查成员行）—— 无界续扫被排除在契约之外，调用方按游标继续即可。
  4. 游标 scope 绑 `(projectId, viewer_uid, kind, status)`；`kind` 只认 `human` / `agent`（`app` 不属成员目录），`status` 用账本合法枚举 `active` / `disabled`；未知参数 400。
  5. 条目 = `GET /v1/identities/{uid}` 同形状投影（含可见 `attributes`，复用 §9.2 裁剪）+ `project_role`；成员在成员表但账本缺行的（`exists:false` 最小投影）照旧出现并带 `project_role`。
- **Consequences**：workbench 的「项目成员 / 智能体列表」改为一次分页读面，不再要求调用方先知道所有 uid；全库目录与活跃时间留白（各需一次新设计）。代价：过滤选择性高时客户端要多翻几页（契约写明短页 + `next_cursor`）；`IdentityProjection` 的 `attributes` 恒定键此前只在实现里，这次回填进契约。
- **相关**：[account-identity](design/account-identity.md) §6.2、[access-and-membership](design/access-and-membership.md) §3.2、[api-v1.yaml](contracts/api-v1.yaml)、`src/shepherd/api/reads.py`（`list_project_identities`）、`src/shepherd/api/app.py`（`_project_identities`）、`tests/test_api_project_identities.py`

## 2026-12-27: #442 identity attributes Stage 2 —— 可见性矩阵、写权 × `source` 推导、`platform-admin` override 只在进程内、不需要 069

- **Status**：accepted（0.7.1 已落地；Stage 2 设计定稿，实现见 M6。是 2026-12-27「自定义字段 v3」条目第 7 点的**实现级细化** —— 归属域 / 可见性三档 / `source` 优先级已在 v3 定死，本条目只补「怎么落地」并定死 v3 留白的四处：读面 SQL、`source` 由谁推导、`idp-sync` 的 principal 载体、管理员 override 在 API 面能不能证明）
- **Context**：#442 的 v3 定下了「全局属性 + 全局定义、`public|project|managers`、`idp-sync > manual > api`、override 需 reason / audit、不进 trigger、不参与项目选择」，但实现卡 M6 之前有四处悬空：① `project` 档的「共享项目」用哪张表、`role` 算不算、`selection_mode='all'` 要不要叠加；② 写面 `source` 到底从哪读（`identities.kind` / `agent_ownership` / 项目角色？）；③ `idp-sync` 同步 principal 的身份从哪来 —— 全仓没有任何 IdP 主体模型（`app_profiles.scopes` 只写不读）；④ `platform-admin` 的 override 如果在 HTTP 面放行，靠什么证明调用者是管理员（现有 `resolve_operator` 要 `profile.yaml` + `/proc/self/cgroup` 单元证明，HTTP 凭据证明不了）；再加一个待答：要不要迁移 069。备选：(a) `project` 档用「项目 `maintainer`/`owner`」而不是成员关系 —— 否决：可见性会退化成角色可见性，普通成员读不到自己项目里的同事属性；(b) `source` 从请求体 `source` 字段读 —— 否决：自报即可伪装成 `idp-sync` 抢到最高优先级，优先级形同虚设；(c) 为同步主体新建 `role` / 全局角色表 —— 否决：第二套授权模型（v3 已否决「新增全局角色」）；(d) HTTP 面接受 `override: true` 加 `X-Admin` 头 —— 否决：自述 header 不是证明；(e) 本决定。
- **Decision**：
  1. **`project` 档 = `project_members` 共享项目**：调用者与目标 uid 至少共有一个项目、且双方在该项目都是 active 成员（`revoked_at_ms IS NULL`）；行的 `role` **不参与**（`reporter` 与 `owner` 同权）；`selection_mode='all'` **不**授予 identity 可见性。`managers` 档 = 本人，或目标 `kind=agent` 的 active `agent_ownership.owner_uid`，或进程内证明的 platform-admin —— **与 #386 昵称写权同一口径**（M6 合并成一个 helper）；**项目 `maintainer` / `owner` 不因项目关系获得 `managers` 读权**。
  2. **读面三档统一走一个裁剪函数**（`flow/identity_attributes.py::visible_identity_fields`），`GET /v1/identities/{uid}/attributes`、`GET /v1/identities/{uid}` 投影、`POST /v1/identities/resolve` 批量、写响应四个面共用；**不可见 / 无值 / 目标停用 / 未知 uid 一律按缺失**（读面**有值才出现**，与 issue / task 的 `fields` 枚举已选字段不同）；未知 / 畸形 uid ⇒ 200 + `attributes: {}`（不 404）；批量共享项目用一条 SQL，不 N+1。
  3. **写权 × `source` 矩阵由 principal 推导**（§9.3.2）：本人（`caller == target`）或目标 agent 的 active owner（human）⇒ `manual`；`who.kind=='app'` 且 `app_profiles.scopes` 含 `identity:attributes:sync` ⇒ `idp-sync`，只含 `identity:attributes:write` ⇒ `api`（两者都有 ⇒ `idp-sync` 优先，确定性规则）；其余 403 `field_readonly`。**`app_profiles.scopes` 的第一个读取点就在这里**（此前全仓只写不读）；scope 是 app 的能力标签（账本数据），不进 `ROLE_ORDER`、不是新角色；默认关闭（`upsert_app` 缺省空），运营入口 `shepherd identity app-scope set` + 审计 `identity.app_scope_changed`。`app_profiles.owner_uid` 不授予写权；`applies_to != 'identity'` / 归档 / 不存在三种 key 同为 400 `unknown_field`。
  4. **`platform-admin` override 只在进程内 CLI 入口**（`shepherd identity attribute set … --reason`，复用 `resolve_operator` + `_require_proven_admin` 同判据，恒为 override，`--reason` 必填）；**HTTP 面 `override: true` 一律 403 `platform_admin_required`** —— API 凭据证明不了调用进程的 unit（`flow/owner_claim.py` 已有同一结论），`acting_as` 也没有管理员维度。`override` 只跳过 `source` 优先级两列，字段活跃 / key 形态 / 类型约束 / `expected_revisions` 照旧生效。
  5. **「无变化」的判据是 `(value_json, source)` 二元组**：同源同值才 no-op；**高源覆盖低源即使值相同也 `revision+1` + 改写 source + 写事件**（否则 `idp-sync` 的权威落不进 `field_values.source`，下一步 `manual` 仍能覆盖）；**低源写入一律 409 `attribute_source_conflict`，值相同也 409**（否则 200 / 409 二值就是逐字猜高源当前值的预言机）。
  6. **写面不判可见性**（同 §8.4 自动化写值不套 `editable_roles_json` 的纪律）：写权只由主体关系 / scope 决定 ⇒ 允许「写得进读不出」（sync app 填 `managers` 字段）；`visibility` 只在读面裁剪。
  7. **事件**：`identity.attribute_changed` 落 `domain_events`（`resource_type='identity'`、`resource_id=uid`、**`project_id=''`** ⇒ 不进项目事件流、不随项目删除）；payload 字段名与 `issue/task.custom_field_changed` 同一套（`field_id` / `field_key` / `value_type` / `old_value` / `new_value` / `value_revision` / `cleared` / `source` / `request_id`）另加 `override` / `reason`（override 加 operator 证明四字段）；`field_events` 同事务 append-only（`entity_type='identity'`）；**不进 0.7.1 automation trigger 目录**（规则保存期即拒、运行期不匹配）。
  8. **不需要迁移 069**（068 已含：`field_values.entity_type` / `source` 闭集、`field_events` 同、`field_defs.applies_to` + `visibility`；无 `project_id` 列 ⇒ identity 值与项目删除天然解耦；审计字段落 `domain_events.payload_json`，不加列）。契约草案 1 path / 2 操作先登记（待实现账本 ⇒ 501 `not_implemented`），实现卡 M6 同批销账并把 `attributes` 恒定键补进 `IdentityProjection`。
- **Consequences**：M6 拿到的是一份可直接照抄的规格（§9.8 含 9 条实现项 + 场景清单），不需要再拍板；`identity` 读面多一次 `project_members` 查询（批量时一条 SQL，不随 uid 数增长）；`write` 面可能写得进读不出（刻意，测试必须覆盖）；scope 与 owner 关系是两套正交能力，运营要做同步 app 时必须显式 `app-scope set`（默认关闭）。代价：`app_profiles.scopes` 从此有了 enforcement，写错 scope 会真的 403；`identity.attribute_changed` 永远不进自动化（未来若要做「身份属性变化触发规则」须另立设计，不能顺手登记）；HTTP 面永远没有管理员 override 通道（运维要走 CLI 或直读）。契约里提前登记了 2 个操作（实现未落 ⇒ 501），`PENDING_WRITE_OPS` 从空集重新非空，M6 必须销账。
- **相关**：[custom-fields](design/custom-fields.md)（§九 = 本决定的完整规格，含 SQL / 错误码闭集 / 验收清单）、[api-v1.yaml](contracts/api-v1.yaml)（`/v1/identities/{uid}/attributes` 草案）、[event-automation](design/event-automation.md)（trigger 目录）、`src/shepherd/api/app.py`（`_PENDING_WRITE_ROUTES` / `_PENDING_READ_ROUTES`）、`tests/test_api_contract_conformance.py`（`PENDING_WRITE_OPS` / `HANDLERS` / `SAMPLES`）

## 2026-12-27: 自定义字段 v3 —— 全局定义目录 + 项目选择、identity 全局属性与 `source` 优先级（#260 / #442）

- **Status**：accepted（0.7.1 已落地；取代 2026-12-27「自定义字段 v2」条目中 `field_defs.project_id` 与项目内定义 CRUD 的口径；v2 的三层模型 / 类型化索引 / effect 绑定必填 / 过滤排序 / 与自动化闭环继续有效）
- **Context**：用户 2026-12-27 裁定「自定义字段按全局自定义，Issue / Task 这类自定义字段归属项目时用项目可选方案，跟之前的角色自定义思路类似，全局但项目可选」—— 0.6 已是「全局自定义 Issue 角色目录 + `project_role_selections` 项目选择」。v2 草案把 `field_defs` 做成项目级（`project_id` 外键 + 项目内定义 CRUD），会造出 N 份同名 key 的词表：同名 key 语义分叉、自动化规则引用按项目各写一遍、#442 的 identity 属性无处安放。备选：(a) 维持每项目定义（v2 现状）—— 否决：多份词表、跨项目对不齐；(b) 全局定义 + 项目选择（本决定，沿用角色选择的成熟模式）；(c) 全局定义 + per-project 覆盖（Jira context 式）—— 否决：本版不做差异覆盖，项目只选字段。identity attributes 的三项待拍板（归属域 / 可见性 / `source`）按推荐方案一并定死。
- **Decision**：
  1. **定义全局化**：`field_defs` 去掉 `project_id`，唯一索引改 `UNIQUE(key) WHERE archived_at_ms IS NULL`；全局目录一份词表，`GET /v1/custom-fields` 不按项目过滤（与 `GET /v1/workflow` 同思路）。
  2. **项目选择层（Issue / Task 专属）**：新增 `project_field_selections`（`project_id` PK、`selection_mode` 默认 `selected`、`updated_by` / `updated_at_ms` / `revision`）+ `project_field_selection_items`（`(project_id, field_id)` PK、`selected_by` / `selected_at_ms`、索引 `field_id`）。**默认与角色选择相反**：角色无头行 = `all`；字段无头行 = `selected` 空 = 一个都不启用（显式 opt-in）；`mode='all'` 是显式全量（新建的全局字段自动加入）。选择是过滤器不是授权；`identity` 字段不可被项目选择（400 `field_not_project_selectable`）。
  3. **取消项目内定义 CRUD**：`POST/PATCH /v1/projects/{projectId}/fields` 取消；定义走 `/v1/custom-fields`（list / create / patch / archive）；`GET /v1/projects/{projectId}/fields` 改为选择视图（`selection` + 逐项 `selected` / `available` / `reason` + `unavailable_references`）；新增 `PUT /v1/projects/{projectId}/fields/selection`（`mode` / `field_keys` / `reason`、`Idempotency-Key` + `If-Match`、同值 `changed=false`、移除保护 `409 field_in_use`、automation 引用只暴露不阻止）。
  4. **legacy `project_field_defs` 按 key 全局合并**：同 key 的 `type` / `enum_json` / `required` 一致 ⇒ 合并为一个全局定义，有旧行的项目回填 selection 头行 `selected` + 明细；同 key 语义冲突 **fail-closed**（报冲突 key / 项目、升级停止，不自动改名、不静默选一个）；旧表保留只读、不建 view。
  5. **`field_values.source` 四值闭集**：`manual|automation|api|idp-sync`（默认 `manual`）；issue / task 用 `manual|automation|api`，identity 用 `manual|idp-sync|api`；来源由入口 / 主体推导，不由请求体自报。`field_events` 定义事件统一 `entity_type='field'` / `entity_id=field_id`。
  6. **自动化 selection-aware**：`custom_fields` 投影按「项目选择 + `applies_to`」；`custom_field_enabled(project_id, key, entity_type)`；规则保存 / 运行期都校验已选；全局字段归档跨**全部项目**扫描规则 ⇒ 409（`rule_ids` + `project_ids`）；选择收窄不自动禁规则（`unavailable_references` / doctor 点名 + 运行期 fail-closed）；`set_custom_field` 校验已选并写 `source='automation'`。
  7. **#442 identity attributes 定为全局属性 + 全局定义**：`applies_to='identity'`、不参与项目选择；visibility `public|project|managers`（默认 `project`，`public` 仅 identity）；值写 owner / `platform-admin`（manual）与同步 principal（idp-sync）；`source` 优先级 `idp-sync > manual > api`，低优先级覆盖 409 `attribute_source_conflict`，`platform-admin` override 需 reason / audit；`required_at` 强制 `none`；`identity.attribute_changed` 不进 trigger 目录；API `/v1/identities/{uid}/attributes`；068 已含 `source`，预计不需要 069。
  8. **权限不新开档**：全局定义管理复用 `workflow:manage`（与全局状态 / 角色一致）；项目选择 = `workflow:manage` + 项目角色（最低 maintainer / owner，与 [work-item-status-and-roles](design/work-item-status-and-roles.md) §8.13 角色选择同口径）。
- **Consequences**：迁移 068 建五张表（含 `field_values.source`）；项目默认不启用任何字段（必须显式 opt-in，避免全局必填字段突袭存量项目），存量 legacy 项目由迁移回填；全局归档是跨项目操作（一次归档影响所有项目，冲突扫描也跨项目）；legacy 冲突 fail-closed 可能挡住升级，先清旧表即可（旧表本来无值）；identity 复用同一引擎，068 已含 `source` ⇒ 预计不需要 069。代价：`key` 成为全局命名空间（不同项目想用同名不同语义的 key 必须先起不同 key）；项目界面要多一步「选字段」。
- **相关**：[custom-fields](design/custom-fields.md)（v3 全文）、[event-automation](design/event-automation.md)（文首 0.7.1 增补 / §一 / §4.1 / §4.3 / §5.2 / §5.3 / §7.1 / §11.3 / §13）、[work-item-status-and-roles](design/work-item-status-and-roles.md)（§3.6 必填接点 / §8.13 角色选择同构）

## 2026-12-27: 自定义字段 v2 —— 类型化索引、effect 绑定必填、与事件自动化读写闭环（#260）

- **Status**：accepted（0.7.1 已落地；核心三层模型 / 类型化索引 / effect 绑定必填 / 过滤排序 / 与自动化闭环继续有效；**部分被 2026-12-27「自定义字段 v3」取代**：`field_defs.project_id`、项目内定义 CRUD（`POST/PATCH /v1/projects/{projectId}/fields`）、旧表按项目独立定义的口径 —— 现行为全局定义 + 项目选择）
- **Context**：2026-11-28 的三层模型（定义 / 值 / 事件）确定后，0.6 落地了可编辑工作流与管理员状态纠错、0.7 落地了事件自动化（迁移 067）。v1 草案的五处口径与现状冲突：① `required_at` 用 `create` / `start` / `done` 绑内置状态名，自定义工作流改名 / 加中间状态后失效；② `applies_to` 只有三种取值，缺 #442（identity attributes）的入口；③ 值层只有 `value_json`，列表不能按数值 / 时间字段排序，过滤靠字符串比较；④ 旧表「保留只读视图」的计划在 SQLite 同名 view + 迁移判定上会造歧义；⑤ 0.7.0 预留的 `issue.custom_fields.<key>` 条件投影恒为空（无取值存储），自动化不能读也不能写。备选：(a) 只补 v1 的缺项、不改 `required_at` —— 否决：必然给自定义工作流埋下「改状态名即静默失效」的坑；(b) 另起一套「自动化专用字段表」—— 否决：第二套真源，权限与可见性会分叉；(c) 在 v1 三层模型上做 v2 收敛（本决定）。
- **Decision**：
  1. **三层模型不变，值层加类型化索引**：`value_json` 仍是唯一真源，另落 `value_num`（`integer` / `number` / `date` / `datetime`，`bool` 0/1）与 `value_text`（`string` / `text` / `enum` / `url` / `user`，`multi_enum` 规范 JSON）；空值不存行、清除也写事件。
  2. **`applies_to` 四值闭集 `issue|task|both|identity`**；`required_at` 改为 `none|create|start|resolve|confirm`，绑定迁移 **effect** 而不是状态名，只有 `start` / `resolve` / `confirm` 三种 effect 上报，其它 effect（`normal` / `review_pass` / `qa_pass` / `reopen`）不上报；历史不追溯，管理员状态纠错不被阻断；`field_required` + `details.missing_fields` 同事务回滚。
  3. **列表过滤走 `field.<key>` 前缀（等值 + 后缀操作符），排序 `sort=field.<key>` 只允许 `integer` / `number` / `date` / `datetime`、单排序键、缺失值最后**；操作符逐字复用 0.7 automation condition DSL 的词表与缺失语义，不造第二套；cursor scope 含规范化过滤指纹 + 排序指纹 + 查看者。
  4. **旧表 `project_field_defs` 迁移映射后保留不写**：不建同名只读视图；代码、`automation_refs`、doctor F6 一律切 `field_defs`（只认 `archived_at_ms IS NULL`，并按实体类型判 `applies_to`：`custom_field_enabled(key, entity_type=...)` 或等价接口，不能只查 key）；`required=1` 只映射 `required_at='create'`。
  5. **与 0.7 自动化读写闭环**：值变更写 `issue.custom_field_changed` / `task.custom_field_changed`；`custom_fields` 投影由 `field_defs` + `field_values` 供数，按 `applies_to` 分 issue / task 两份（各自只含覆盖本实体的字段），条件路径 `issue.custom_fields.<key>` 与 `task.custom_fields.<key>` 各自只认对应实体（错配按未启用 / 缺失处理）；新增 `set_custom_field` 动作（`value: null` 清除），按落点实体校验 `applies_to`，走命令层 + 自动化窄白名单，`editable_roles_json` 不套用于自动化；归档被引用字段（两种前缀的条件路径或动作 `field_key`）⇒ `409 automation_reference_conflict`。
  6. **权限不新开档**：定义管理复用 `workflow:manage`；`editable_roles_json` 是项目成员角色（`project_members`），不混用 0.6 Issue 角色；`visibility=managers` 在投影 / 过滤 / 排序 / 自动化条件四个面都按「不存在」处理（防侧信道）；定义写 `Idempotency-Key` + `If-Match`，值写 `Idempotency-Key` + `expected_revisions`。
- **Consequences**：迁移 068 新增三张表（`flow.db::ensure_schema()` 同构双写 + `schema_flags.custom_fields_v1`）；过滤 / 排序从字符串比较改为类型化列比较；Issue / Task 两份 `custom_fields` 投影与两种条件前缀共用同一份 `applies_to` 约束与同一 checker（按实体类型判启用，旧引用无法只凭 key 蒙过）；`applies_to='identity'` 与迁移 069 留给 #442 Stage 2（归属域 / 可见性 / `source` 三项待拍板）。代价：多两列索引（写放大可接受）、`multi_enum` 包含过滤依赖 JSON1（性能不足再加 item 表）、旧的「只读视图」方案作废（旧表保留一版后删除）。
- **相关**：[custom-fields](design/custom-fields.md)（v3 全文；本条目口径以 v3 未改动部分为准）、[event-automation](design/event-automation.md)（§4.1 / §4.3 / §5.2 / §5.3 / §7.1 / §13）、[work-item-status-and-roles](design/work-item-status-and-roles.md)（§3.6 必填接点）

## 2026-12-25: `task_key` 的不可变 + 受审计改号通道（守卫表例外，#326）

- **Status**：accepted（落地 [work-item-status-and-roles](design/work-item-status-and-roles.md) §8.8、[migration-baseline](design/migration-baseline.md)、[api-v1.yaml](contracts/api-v1.yaml)、`src/shepherd/migrations/065_task_key_rekey.sql`、`src/shepherd/flow/db.py`、`src/shepherd/flow/task_keys.py`、`src/shepherd/flow/commands.py`、`src/shepherd/api/app.py`、`src/shepherd/api/errors.py`、`tests/test_task_key_rekey.py`）
- **Context**：0.6.0 · #326。`flow_tasks.task_key` 写入后永久不可改：迁移 052 的触发器 `trg_task_key_immutable` 对「值 → 别的值」与「值 → NULL」都 abort，且没有任何 API / CLI 能指定 key（发号永远走 `allocate_task_key`）。生产上一个项目的 5 个 Task 被发到与仓库 `AI/TASKS/` 撞号的 key，唯一修法是**删 Task 再重建**（claim / 交付 / 依赖 / 历史全丢，只是当时恰好为空）。备选：(1) 直接删掉触发器 —— 否决：不可变是防误改的**数据库层最后一道**，全砍等于把规则交给应用层约定；(2) 扩展 `PATCH /v1/tasks/{taskId}` 允许改 `task_key` —— 否决：标题编辑是 developer 档的窄端点，改号是维护者级的寻址变更，权限档与审计口径都不同；(3) 原样拆触发器、同事务 `DROP TRIGGER → UPDATE → CREATE TRIGGER` —— 否决：规则「靠编排维持」，事务里看不出来；(4) 守卫表 + 触发器谓词加例外（本决定）。
- **Decision**：
  1. **不可变不改，触发器加守卫例外**：迁移 `065_task_key_rekey.sql` 新增**瞬时**守卫表 `task_key_rekey_guard(task_id PK, actor_uid, reason, created_at_ms)`，并**重建** `trg_task_key_immutable` —— 值 → 别的值 / 值 → NULL 仍 abort，**除非**该 Task 在守卫表有行：`BEFORE UPDATE OF task_key … WHEN (OLD.task_key IS NOT NULL AND NEW.task_key IS NULL) OR (OLD.task_key IS NOT NULL AND NEW.task_key IS NOT OLD.task_key AND NOT EXISTS (SELECT 1 FROM task_key_rekey_guard WHERE task_id = OLD.id))`。守卫表正常**恒为空**（残行 = 白名单常开，测试断言成功 / 失败 / 回滚后都为空）。
  2. **两份副本同改**：`flow/db.py::ensure_task_key_rekey_schema` 是运行时自愈的同构实现（`RUNTIME_REQUIRED_TABLES` 加 `task_key_rekey_guard`；触发器**必须重建**而不是 `CREATE TRIGGER IF NOT EXISTS`，否则 052 的旧谓词在既有库上静默留着）；健康库只读两条 `sqlite_master`、零写。
  3. **一个事务收口**：`POST /v1/tasks/{taskId}/task-key` → `flow.commands.rekey_task` 在同一事务里 `INSERT` 守卫行 → `UPDATE flow_tasks SET task_key = …, project_id = …, revision = revision + 1 WHERE id = ? AND revision = ?`（乐观锁 CAS）→ 消费（DELETE）守卫行（`rowcount != 1` ⇒ 整笔回滚）→ 写事件 `task.task_key_changed`（payload：old/new key、actor_uid、reason、revision、时间、`authz_action`）。
  4. **权限沿用 `task:reassign`（maintainer 档）**：不新增权限档、不加 own 变体（改的是外部寻址键）。`reason` 必填非空（≤500）；`Idempotency-Key` 与 `If-Match` 都必填；同值 ⇒ 200 `changed=false`（不涨 revision、不写事件）。
  5. **格式与唯一性在命令层**：`task_keys.validate_task_key_value` 与 `format_task_key` **同源**（形状匹配 + 按序号 round-trip 逐字比对，不 strip）⇒ 400 `task_key_invalid`；`NULL → 值` 补号允许，**不支持清空为 NULL**。冲突检查把遗留 `project_id=''` 行按全局命名空间一起算（`find_task_key_conflicts`）⇒ 409 `task_key_conflict`（带 `conflicts`）；并发撞号由 `idx_ft_task_key` 兜底，`IntegrityError` 同样映射 409（不 500）。
  6. **不改 Task 身份**：`id` / `status` / `assignee` / 活跃 claim / 依赖 / 交付 / 历史一律不动；只动 `task_key` + `revision`（+ `project_id` 同步成 Issue 归属项目，唯一索引的命名空间）。
  7. **显式后置（不在本卡）**：CLI `shepherd project rekey-task`（`--dry-run` / `--advance-sequence`）、序列游标联动、守卫表残留的 `doctor` 自检。
- **Consequences**：撞号 / 发号错的 Task 不再需要删了重建；任何绕过命令的直接 SQL 改写（含清空为 NULL）照旧被数据库拦住，只有带 reason 与 actor 的单事务通道能过。代价：多了一张「应该永远是空」的表和一条必须重建的触发器；触发器有两个副本（迁移 + 运行时自愈）需要同步改；`task_key` 是 `_read_task` 的寻址入口，改号后旧 key 不再指向本 Task，调用方需同步更新外部记录；序列游标不联动（下次发号仍可能撞号，靠唯一索引曝光）。
- **相关**：[work-item-status-and-roles](design/work-item-status-and-roles.md)、[migration-baseline](design/migration-baseline.md)、[api-v1.yaml](contracts/api-v1.yaml)、`src/shepherd/migrations/052_task_key.sql`、`src/shepherd/migrations/065_task_key_rekey.sql`、`src/shepherd/flow/db.py`、`src/shepherd/flow/task_keys.py`、`src/shepherd/flow/commands.py`、`src/shepherd/api/app.py`、`tests/test_task_key_rekey.py`

## 2026-12-24: Task / Phase 标题可编辑 —— `PATCH /v1/tasks/{taskId}` 与 `/v1/phases/{phaseId}`（#401）

- **Status**：accepted（落地 [work-item-status-and-roles](design/work-item-status-and-roles.md) §6 / §8.10、[lifecycle-and-execution-flow](design/lifecycle-and-execution-flow.md) §6、[flow-phase-graph](design/flow-phase-graph.md) §3、[migration-baseline](design/migration-baseline.md)、[api-v1.yaml](contracts/api-v1.yaml)、`src/shepherd/flow/commands.py`、`src/shepherd/flow/authz.py`、`src/shepherd/flow/grant_policy.py`、`src/shepherd/flow/db.py`、`src/shepherd/migrations/061_phase_revision.sql`、`src/shepherd/api/app.py`、`src/shepherd/api/errors.py`、`src/shepherd/api/reads.py`、`tests/test_title_update.py`）
- **Context**：0.5.3 · #401。Task / Phase 的 `title` 创建后不可改：写错了只能重建 Task（烧掉一个 `task_key`、留下一条 `cancelled` 行、断掉 claim / run / delivery 的引用）或直接改库（绕过版本、角色与审计）。Issue 侧在 #43 已有 `PATCH /v1/issues/{issueId}`（`update_issue`），Task / Phase 缺同等入口。备选：(1) 重建 Task —— 否决：消耗编号 + 断引用；(2) 开一个通用 `PATCH task` 改所有字段 —— 否决：`status` / `assignee` / `task_key` 各有自己的动作与不可变规则；(3) 只做标题编辑的两个窄端点（本决定）。
- **Decision**：
  1. **两个窄端点**：`PATCH /v1/tasks/{taskId}` 与 `PATCH /v1/phases/{phaseId}`，body 白名单**只认** `title`（trim 后 1–200 字符；空 / 超长 / 缺省 / 显式 null / 未知字段 400，与 `update_issue` 同口径）。`status` / `assignee` / `task_key` 不在这里改。
  2. **乐观锁沿用 `If-Match` / `expected_revision` 契约**：Task 用既有 `flow_tasks.revision`；Phase 原本没有版本列 ⇒ 新增迁移 **061**：`flow_phases.revision INTEGER NOT NULL DEFAULT 1`，并在 `flow/db.py::_RUNTIME_COLUMN_DDL` 同步（老库运行时自愈、新老列序一致；列不写进 `CREATE TABLE`，照 023 `flow_tasks.revision` 先例）。这是本卡**唯一** schema 变更。默认 1（与 `flow_tasks.revision` 的 0 不同）：存量阶段与新建阶段同值，首次成功编辑后为 2；读面缺列兜底 1。
  3. **同值 no-op**：`200 {changed:false}`，不涨 revision、不写事件。有变化 ⇒ `revision+1` + 同事务一条事件（Task `task.updated` / Phase `phase.updated`，payload 带 `old_title` / `new_title` / `actor_uid` / `source`）。
  4. **权限不新开角色档**：Task = 维护者档 `task:update_status`（`task:manage` 作用域）**或** own 条件层 `task:update_own`（`task:work` + 现有 own 条件：该 Task 的当前 assignee / 活跃 claim 持有者 / Issue 当前经办人；动作名列进 `OWN_CONDITION_ACTIONS` 与 `CLAIM_GRANTED_ACTIONS`，Task 级身份另列 `TASK_ASSIGNEE_GRANTED_ACTIONS`）；Phase = `issue:update`（developer 并集 Issue 创建者本人，与 `update_issue` 逐字同判）。拒绝码沿用 `forbidden_role`（403），非成员同既有 403/404 口径。
  5. **不改 `story` / `story_flow` 工具**（`STORY_ACTIONS` 已到 8 个上限）；不加批量改名端点；不引入新幂等键（重复相同值走 no-op，重放同 `Idempotency-Key` 拿原回执）。
- **Consequences**：Task / Phase 改名不再需要重建或裸写库；两个端点的乐观锁口径一致（都能 409）。Phase 多了一列版本号（老库由运行时自愈补列，无回填）。Phase 读写面的 `IssueDetail.phases[].revision` 恒存在（老库缺列给 1），客户端可拿它做 `If-Match`。版本号由写入方 `revision = revision + 1` 显式递增，不靠触发器；`UPDATE ... WHERE id = ? AND revision = ?` 的 CAS 兜底「判定后被抢跑」。
- **相关**：[work-item-status-and-roles](design/work-item-status-and-roles.md)、[lifecycle-and-execution-flow](design/lifecycle-and-execution-flow.md)、[flow-phase-graph](design/flow-phase-graph.md)、[migration-baseline](design/migration-baseline.md)、[api-v1.yaml](contracts/api-v1.yaml)、`src/shepherd/flow/commands.py`、`src/shepherd/flow/authz.py`、`src/shepherd/flow/db.py`、`src/shepherd/api/app.py`、`tests/test_title_update.py`

---

## 2026-12-24: 身份投影补 `owner_nickname`，owner 标签一次读拼齐（#397）

- **Status**：accepted（落地 [agent-ownership](design/agent-ownership.md) §六.1、[access-and-membership](design/access-and-membership.md) §三、[unified-uid](design/unified-uid.md) §4.1、[api-v1.yaml](contracts/api-v1.yaml)、`src/shepherd/identity_ownership.py`、`src/shepherd/api/app.py`、`tests/test_api_identity_owner_nickname.py`）
- **Context**：0.5.3 第 1 项（#397）。身份投影已有自身的 `nickname`（#386）与 agent 的 `owner_display_name`（#377），但**没有 owner 的 `nickname`** —— 按 #386 的展示规则（`nickname` 优先、回落 `display_name`）拼「owner 昵称 + agent 昵称」标签时，客户端读完 agent 还得按 `owner_uid` 再逐个补查一次（N+1，只能自己加 TTL 缓存掩盖）。数据本来就在 `identities` 的同一行里，只是没投影。备选：(1) 客户端继续补查 —— 否决：每个消费方都要重写一遍 TTL 缓存；(2) 新增批量「按 owner 取昵称」端点 —— 否决：多一个端点、多一次往返，且仍要客户端自己拼；(3) 投影里加 `owner_nickname`（本决定）。
- **Decision**：
  1. **投影新增 `owner_nickname`**：`GET /v1/identities/{uid}` 与 `POST /v1/identities/resolve`（共用 `_identity_projections`）每项恒带该键，含 `exists:false` 最小投影（空串）。取值与 `owner_display_name` 逐字同条件：`kind == "agent"` 且 `agent_ownership` 为 **active** 时取 owner 的 `identities.nickname`；无 active owner / revoked / unbound / 人类 / app / 不存在 ⇒ `""`。
  2. **同一次查询取回**：`identity_ownership` 新增 sibling helper `identity_names_of()`（返回 `IdentityNames(display_name, nickname)`），仍是**一条** `SELECT uid, display_name, nickname FROM identities WHERE uid IN (…)`，列存在性逐列走既有 `guard.table_columns`（老库缺 `nickname` ⇒ 空串，不建列、不 ALTER、不建库）。`display_names_of()` 委托它，入参 / 返回形状 / 语义不变。
  3. **`owner_display_name` 语义不变**（仍是 owner 的 `identities.display_name`）；客户端 owner 标签展示顺序 `owner_nickname` → `owner_display_name`（与 #386 的 `nickname` → `display_name` 同一条规则）。
  4. **边界**：不加 `owner_handle`，不改鉴权面（owner 字段本已对所有已登录调用者可见，昵称与 `display_name` 同级），不加迁移号 / 配置键。
- **Consequences**：批量 resolve 的查询次数不随 agent / owner 数增长（每批 owner 名一次查询，与 #377 时相同）；旧客户端忽略未知字段即可；老库只读路由仍不 ALTER。无 schema 迁移，无新增写路径。
- **相关**：[agent-ownership](design/agent-ownership.md)、[access-and-membership](design/access-and-membership.md)、[unified-uid](design/unified-uid.md)、[api-v1.yaml](contracts/api-v1.yaml)、`src/shepherd/identity_ownership.py`、`src/shepherd/api/app.py`

---

## 2026-12-24: `X-Shepherd-Acting-As: agent:<uid>` —— 人类所有者以自己 active 绑定的智能体身份行动（#393）

- **Status**：accepted（落地 [agent-ownership](design/agent-ownership.md) §八、[api-v1.yaml](contracts/api-v1.yaml)、`src/shepherd/flow/grant_policy.py`、`src/shepherd/flow/subjects.py`、`src/shepherd/api/auth.py`、`src/shepherd/api/app.py`、`src/shepherd/api/errors.py`、`src/shepherd/flow/lifecycle_actions.py`、`src/shepherd/flow/completion.py`、`src/shepherd/flow/issue_gates.py`、`src/shepherd/flow/commands.py`、`tests/test_acting_as_agent.py`）
- **Context**：任务 `assignee` / Issue 经办人是智能体，人类所有者在界面上点「领取 / 完成 / 开始 / 解决」时只能拿自己的凭据；此前只有 `self` / `owner` 两个身份维度，没有「以那个智能体的身份行动」这条路。备选：(1) 给授权表加第三个维度（`agent`）—— 否决：那一列表达的是「以别人身份」，授权表要有「某个 uid 的所有权」类语义，且会让从未被授予的代理关系绕过智能体自身的 ceiling；(2) 客户端持有智能体凭据 —— 否决：把智能体密钥下发给人类客户端，正是「先有绑定才能行动」的反面；(3) 服务端派生 effective 身份（本决定）。
- **Decision**：
  1. **不新增授权维度**：`grant_policy.ACTING_AS_VALUES` 仍是 `("self", "owner")`；`parse_acting_as()` 是全仓唯一解析点，返回 `(维度, 目标 uid)`，坏形状一律 `("", "")` ⇒ 400 `invalid_acting_as`（不默认 self）。
  2. **effective 身份切换**：人类凭据 + `agent:<uid>` ⇒ 先验真实调用者（凭据 / 账号 / kind=human），再核验「目标是 agent、有 active 归属绑定、`owner_uid` 是调用者」，用**当前 active 绑定**派生 effective 凭据（`uid=agent`、`owner_uid=调用者`、`authz_revision=绑定版本`、`acting_as=self`）后走**同一套**六级 gate。effective 永远不做嵌套（不叠加 `owner`）。
  3. **两层身份**：`Subject.actor_uid` / `Authenticated.actor_uid` 记真实操作者，`Subject.audit_uid` 决定审计列写谁；`domain_events.actor_uid` 只写它，两者的 payload 另带 `effective_uid`。`_emit` 的入参 `actor_uid` 是 effective（授权 / 任务条件用），`audit_actor_uid` 是审计列 —— 命令层与生命周期服务同一口径。
  4. **错误映射**：非 owner / 已撤销 / 未知 / 非 agent / 人类目标一律 403 `not_owner`（不区分，避免探测）；智能体用 `agent:<uid>` 与人类用 `owner` 一律 400 `acting_as_not_supported`。
  5. **无迁移、无新配置键、无新端点**：claim 写 effective uid（智能体之后仍可 `start_run`），`claim_identity=owner` 语义不变。
- **Consequences**：人类所有者可以代替自己绑定的智能体做任务 / Issue 状态操作，同时智能体的授权与项目角色仍是硬天花板（owner 关系不提升它）。代价：审计读面要同时看 `actor_uid` 与 payload 的 `effective_uid` 才知道「谁以谁的身份做的」；`commands` / `lifecycle_actions` / `issue_gates` / `completion` 的事件发射多带一个 `audit_actor_uid`，漏传会把代理调用记成智能体自己做的（默认缺省不改变既有行为）。
- **相关**：[agent-ownership](design/agent-ownership.md)、[api-v1.yaml](contracts/api-v1.yaml)、`tests/test_acting_as_agent.py`

---

## 2026-12-23: Issue 列表页的任务计数走聚合读面，不再逐行 detail GET（#384）

- **Status**：accepted（落地 [api-and-state-integrity](design/api-and-state-integrity.md) §7.8、[api-v1.yaml](contracts/api-v1.yaml)、`src/shepherd/api/app.py`、`src/shepherd/api/reads.py`、`tests/test_api_issue_task_counts.py`）
- **Context**：0.5.2 第 1 步（#384）。Issue 列表页每行调一次 detail GET 取任务进度是 N+1；批量 identity 读面已由 #377 的 `POST /v1/identities/resolve` 提供，缺的只有任务计数这一项。备选：(1) 列表投影里直接带任务计数 —— 否决：`GET /v1/projects/{projectId}/issues` 的分页投影会被按状态分组计数撑大，且计数与 Issue 筛选条件（status/type/version）无关地每页都要重算；(2) 新增 `GET /v1/identities?uids=` 顺带补 —— 否决：#377 已定 `POST /v1/identities/resolve`，再造一条读路径是重复；(3) 逐行 `GET /v1/issues/{id}` 客户端并发 —— 否决：N+1 不消失，只是从串行变并发。
- **Decision**：
  1. **独立 page-level 聚合读面**：`GET /v1/projects/{projectId}/issue-task-counts?issueIds=id1,id2,...`。`issueIds` 必填、逗号分隔；原始项最多 200（含重复项，超限 400）、去空白后不得有空项（400）；重复 id 去重并保留首次出现顺序。未知 / 重复 query 参数 400。
  2. **响应 `{"items": [...], "missing_ids": [...]}`**：`items` 与 `missing_ids` 都按去重后请求顺序，不交且并集等于请求去重后的 id 集合。可见但无任务的 Issue 出现为 `task_total: 0` 且 `task_by_status: {}`；不可见 / 不存在 / 属于别的项目一律进 `missing_ids`，三者不可区分（不泄露存在性）。
  3. **计数语义与真源同源**：`task_done` 复用 `phase_graph.TASK_COMPLETE_STATES`（resolved / legacy_done / done），不在契约或读面硬编码状态名；`task_total` 是所有状态计数；`task_cancelled` 是 `cancelled` 计数；`task_by_status` 只含实际出现的状态。
  4. **可见性与计数同一条 SQL**：复用 `list_issues` 的授权门（查询内 `EXISTS (project_members …)` + `_role_placeholders(action)`，action 取 `issue:read`），`issues LEFT JOIN flow_tasks` 一条查询同时完成可见性过滤、零任务补齐与按状态计数；不先查任务再鉴权，不做 N+1。只读：零写 SQL、不新增迁移、不改 flow schema。
- **Consequences**：列表页从「每行一次 detail GET」变成「每页一次聚合读」，查询数不再随页大小线性增长。契约多一个只读操作（`IssueTaskCount` / `IssueTaskCountsPage` 两个 schema）。"不可见 / 不存在"合并进 `missing_ids` 意味着客户端无法区分二者（与既有读面的 404 不泄露口径一致）。无 schema 迁移，无新增配置键。
- **相关**：[api-and-state-integrity](design/api-and-state-integrity.md)、[api-v1.yaml](contracts/api-v1.yaml)、`src/shepherd/api/reads.py`、`src/shepherd/api/app.py`、`tests/test_api_issue_task_counts.py`

---

---

## 2026-12-23: 身份新增可写 nickname，display_name 保持 IdP 真源（#386）

- **Status**：accepted（落地 [unified-uid](design/unified-uid.md) §4.1、[agent-ownership](design/agent-ownership.md) §6.1、[api-v1.yaml](contracts/api-v1.yaml)、`src/shepherd/identity_store.py`、`src/shepherd/api/app.py`、`src/shepherd/api/errors.py`、`tests/test_api_identity_nickname.py`）
- **Context**：0.5.2 第 4 项（#386）。门户若在本地改名，同一身份会在 Issue 列表 / 详情 / 审批卡出现两个名字。需要持久化「用户选择的展示名」。备选：(1) 直接改 `identities.display_name` —— 否决：它仍是 IdP / enrollment 同步真源，改写会被下次同步覆盖且丢失来源；(2) 在 API 之外新开一张展示名表 —— 否决：身份投影多一个真源，归属 / 解析 / 读面要二次拼装；(3) 新增独立列 `nickname`（本决定）。
- **Decision**：
  1. **独立列**：`identities.nickname TEXT NOT NULL DEFAULT ''`；`display_name` 不改写。展示优先 `nickname`，为空回落 `display_name`。
  2. **自愈**：新库在 `identity_store._SCHEMA` 建列；老库由写侧 `IdentityStore._ensure_schema()` 经 `PRAGMA table_info` + `ALTER TABLE ... ADD COLUMN` 幂等补列；只读路由不建库 / 不建表 / 不 ALTER，缺列时按空串读。无 flow 迁移号，flow latest 不变。
  3. **写路径**：新增 `PATCH /v1/identities/{uid}`，只收 `{"nickname": "<str>"}`；本人或 active agent 的人工 owner 可写，其余 403 `forbidden`（`details.reason=identity_nickname_forbidden`）；不存在 404 `identity_not_found`（不创建身份）；`""` 清除；trim / ≤80 字符 / 禁控制字符与换行 / 不得等于 uid；校验失败 400 `invalid_argument`。响应与 `GET /v1/identities/{uid}` 同形状。写身份账本、不经过 `flow/commands.py`，登记在 `_OWNERSHIP_WRITE_HANDLERS`（与归属类写操作一致）。
  4. **存储纪律**：专用 `set_nickname` 只改 `nickname` + `updated_at`；`upsert_identity` 永不把 `nickname` 覆盖回空（保留用户值）。
  5. **读面**：`GET /v1/identities/{uid}` 与 `POST /v1/identities/resolve` 每项恒带 `nickname`（`exists:false` 最小投影给空串），`owner_uid` / `owner_display_name` 逻辑不变。
  6. **审计**：身份账本没有通用事件表，本轮不新增、不伪造审计记录。
- **Consequences**：旧客户端忽略新增字段即可；既有 `display_name` / `handle` / owner 字段语义不变；写路由需要可写的 `identity.db`（只读部署形态下会被权限拦住，属部署面既有写面约束）。不新增配置键 / 环境变量 / 依赖 / flow 迁移。
- **相关**：[unified-uid](design/unified-uid.md)、[agent-ownership](design/agent-ownership.md)、[api-v1.yaml](contracts/api-v1.yaml)、`src/shepherd/identity_store.py`、`src/shepherd/api/app.py`
---

## 2026-12-23: 项目级 claim 身份策略：agent 默认 / owner 代领（#378）

- **Status**：accepted（落地 [api-and-state-integrity](design/api-and-state-integrity.md) §6.4、[agent-ownership](design/agent-ownership.md) §十二、[api-v1.yaml](contracts/api-v1.yaml)、`src/shepherd/flow/claim_identity.py`、`src/shepherd/flow/commands.py`、`src/shepherd/api/app.py`、`src/shepherd/api/reads.py`、迁移 `060_claim_identity.sql`、`tests/test_claim_identity.py`）
- **Context**：0.5.1 第 3 步（#378）。智能体的任务责任单位默认是领取它的智能体凭据 uid；但有些部署里责任单位应是 owner 本人（人），一个 owner 下多个智能体应视为同一责任单位。备选：(1) 全局切换 —— 否决：不同项目责任口径可不同，且会破坏默认行为；(2) owner 模式下限制「只能由领取者本人完成」—— 否决：会降低效率，违背 D3（同一 owner 任意 active 智能体权限等价）；(3) 用 `X-Shepherd-Acting-As: owner` 顺带改变任务责任 —— 否决：违反 ADR 2026-12-13（该头只影响项目角色 / 授权）。
- **Decision**：
  1. **项目级设置** `projects.claim_identity`：`agent`（默认，旧行为逐字不变）/ `owner`；经 `PATCH /v1/projects/{projectId}/task-settings` 写入（maintainer · `project:update`），事件复用 `project.task_settings_changed`；迁移 060。
  2. **owner 模式**：`claim()` gate 4 接受 `assignee in (subject.uid, subject.owner_uid)`；owner 取自核验后的 `Subject.owner_uid`（active binding），legacy / 未绑定 fail closed（`owner_unknown`）；`claim.uid` 仍是智能体凭据 uid（租约 / fence / 接管 / `start_run` gate 3 不变），`task_claims.on_behalf_uid` 记 owner 快照；`flow_tasks.assignee` 与 `issues.first_owner_uid`（含自动指派）写 owner uid。
  3. **同 owner 可代完成**：`complete_task` developer fallback 在 owner 模式下接受 `assignee == own.owner_uid`（同一 owner 任意 active 绑定智能体），保留 `assignee == own.uid`；agent 模式行为不变（sibling 仍不算）。
  4. **读面**：`Claim.on_behalf_uid` 与 `TaskExecutionClaim.on_behalf_uid` 投影；事件 `on_behalf` 已有 owner，不新增字段。
  5. **切换语义**：不改写存量 Task 的 `assignee`；已有 active claim 保持 fence 身份，新 claim 按新策略；`owner -> agent` 后已写为 owner 的 Task 需改派或先切回 `owner`。
  6. **边界**：`X-Shepherd-Acting-As: owner` 只影响项目角色 / 授权，不改变任务责任。
- **Consequences**：默认 `agent` 模式零行为变化；owner 模式让看板显示人、同 owner 任意 active 智能体可代领 / 代完成，代价是切换 `owner -> agent` 时需要改派存量 owner-assigned Task（已在文档写明），legacy / 未绑定智能体在 owner 模式 fail closed（不回退自述 owner）。
- **相关**：[api-and-state-integrity](design/api-and-state-integrity.md)、[agent-ownership](design/agent-ownership.md)、[api-v1.yaml](contracts/api-v1.yaml)、`src/shepherd/flow/claim_identity.py`

---

## 2026-12-23: owner 归属读面对所有登录用户可见，grant / 申请明细权限不变（#377）

- **Status**：accepted（落地 [agent-ownership](design/agent-ownership.md) §六.1、[access-and-membership](design/access-and-membership.md) §三、[api-v1.yaml](contracts/api-v1.yaml)、`src/shepherd/api/app.py`、`src/shepherd/identity_store.py`、`src/shepherd/identity_ownership.py`、`tests/test_api_identity_owner_surface.py`）
- **Context**：0.5.1 第 2 步（#377）。智能体的 owner 是责任关系，但读面上 `GET /v1/identities/{uid}` 只返回身份与绑定，看不到「这是谁负责的」；批量展示（门户列表 / 看板）还得逐个调 owner-only 端点，普通登录用户直接 403。备选：(1) 按项目成员或调用者裁剪 owner 字段 —— 否决：责任关系不是隐私，裁剪后同一智能体在不同调用者眼里归属不同，排障与责任追溯失真；(2) 放开 `GET /v1/agents/{agentUid}/ownership` 与 `GET /v1/owners/{ownerUid}/agents` —— 否决：它们还带 `grants` 与申请明细，是管理面不是归属面；(3) 只改 `GET /v1/identities/{uid}` 而不提供批量 —— 否决：列表场景 N+1，且每次都要过一遍鉴权。
- **Decision**：
  1. **D2 全局可见**：`GET /v1/identities/{uid}` 与新增的 `POST /v1/identities/resolve` 对任意已登录调用者返回 `owner_uid` 与 `owner_display_name`（owner 的 `identities.display_name`），不按项目或调用者裁剪。
  2. **只对 active agent 绑定有值**：`kind == "agent"` 且 `agent_ownership` 为 `active` 时才有值；revoked / unbound / 不存在 / 人类 / app ⇒ 两个字段都是空串，且响应形状始终带这两个字段（含 `exists:false` 最小投影）。数据源是 active `agent_ownership`，**不**回退到 legacy `agent_keys.owner_uid` 自述。
  3. **只读批量解析**：`POST /v1/identities/resolve` 走读侧鉴权（不进写侧审批 / 幂等），请求体只认 `{"uids": [...]}`（非空数组、最多 200 项、每项非空字符串，非法输入 400），重复 uid 去重并保留首次出现顺序，响应数组与去重后顺序逐项对齐、每项与 detail 同形状；不建库、不建身份、不写库。
  4. **管理面权限不变**：`GET /v1/agents/{agentUid}/ownership` 与 `GET /v1/owners/{ownerUid}/agents` 仍是 owner-only（它们还带 `grants` / 申请明细）。
- **Consequences**：归属读面不再有「看不见 owner」的盲区；身份读面的响应新增两个字段（含 `exists:false` 分支），旧客户端忽略未知字段即可兼容。`owner` 成为公开可读事实，但 `grants`、申请材料与写路径的权限边界原样保留。无 schema 迁移，无新增写路径。
- **相关**：[agent-ownership](design/agent-ownership.md)、[access-and-membership](design/access-and-membership.md)、[api-v1.yaml](contracts/api-v1.yaml)、`src/shepherd/api/app.py`、`src/shepherd/identity_ownership.py`

---

## 2026-12-23: 验收通过只发完成提示，不自动归档（`done ≠ archived`）（#310）

- **Status**：accepted（落地 [工作项状态与角色](design/work-item-status-and-roles.md) §3.1 / §3.4、`src/shepherd/gateway/story_card.py`、`src/shepherd/tools/issue_flow.py`、`src/shepherd/gateway/run_feishu.py`、`tests/test_story_completion_notice.py`）
- **Context**：0.5.0 第 1 步（#310）。当时两处口径相反：`story_card.completed_form()` 写好了却没有生产调用者（`_send_story_advance_notify()` 对 `kind="completed"` 直接 return，2026-12-02 裁定验收授权卡是唯一弹卡入口）；而 `work-item-status-and-roles.md` §3.1 仍写 `done` / `closed` 进入终态自动归档与 `archive_on_enter`。备选：(1) `confirm_done()` 直接自动归档并解绑 —— 否决：刚完成的事项从默认视图消失、焦点被解除，用户没有明确同意，出错成本是「找不到 / 误以为已关闭」；(2) 再弹一张审批 / 验收授权卡 —— 否决：同一决策两张卡，且验收授权卡已是唯一弹卡入口；(3) `done` 保持独立（不写 `archived_at`），验收通过后发一条**非审批**的完成提示，归档仍由人类显式 `story_archive`。
- **Decision**：`done ≠ archived`。`issues.archived_at` 只有显式归档（`story_archive` / 人类提前收口）才写；`AUTO_ARCHIVE_STATUSES` 只表示「对该状态显式归档时免人类二次授权」（当前仅 `done`），**不表示进入状态即归档**；`lifecycle_states.archive_on_enter` 不引入代码。验收通过真正把 Issue 推进到 `done` 时，Gateway 在验收卡所在会话发一条一次的完成提示（`story_card.completed_form`：验收通过 + 下一步归档，去重键 `done`）；卡片发送失败回落框架事件文本（`story.completed_notice`）。该通知不打开 approval、不要求归档授权、不改 2026-12-02 的「验收授权卡是唯一弹卡入口」（那是授权动作，这是结果通知）；`kind="completed"` 的旧语义（`resolved` 交付完成）保持不变。
- **Consequences**：Issue 进入 `done` 后仍是可见的活跃工作项，需要人类显式归档才从默认列表消失；重复确认（幂等重放，`changed=false`）与打回（`reopen`）不发完成提示；solo/team 归档、解绑与 `archive_issue()` 门禁行为不变；文档 §3.1 的 `archive_on_enter` 描述随本卡纠偏。
- **相关**：[工作项状态与角色](design/work-item-status-and-roles.md)、ADR 2026-12-01「完成确认只有一个写入者；归档只收纳、提前归档要人类授权」、`src/shepherd/gateway/story_card.py`、`src/shepherd/tools/issue_flow.py`、`src/shepherd/gateway/run_feishu.py`

---

## 2026-12-22: PR 统一 rebase 合入，main 历史保持线性

- **Status**：accepted（落地 `docs/maintenance/history-policy.md`、`CONTRIBUTING.md`、`docs/design/lifecycle-and-execution-flow.md` §3.6；历史清理已保留备份分支与备份 tag）
- **Context**：0.4.1 发布期间，多个 PR 通过 GitHub API 以 `merge_method=merge` 合入，产生了 merge commit，违反项目既定的 rebase / 线性历史约定，也触发 Identity Audit 把 `GitHub <noreply@github.com>` 的 merge commit 判为未知身份。第一反应是放宽审计（PR #344），随后确认方向错误：默认合入方式必须恢复 rebase，审计只接受 rebase / squash 的线性平台提交。仓库已开源，但已确认无外部下游依赖，允许对已推送 `main` 做一次性线性化重写。备选：(1) 保留 merge commit 并永久放宽审计 —— 否决：把偏差固化进规则，后续历史继续分叉；(2) 前向追加 revert / reapply —— 否决：能恢复内容，但已有 merge commit 仍无法线性化；(3) 直接 force push 不备份 —— 否决：丢失回滚路径。
- **Decision**：
  1. **PR 合入默认一律使用 rebase**（线性历史，不生成 merge commit）；GitHub API 自动化使用 `merge_method=rebase`；PR 分支提交标题以 `(#N)` 收尾，满足 Identity Audit 的平台提交识别。**确实需要 merge 方式时，必须获得人类维护者的显式授权**，否则（包括所有自动化路径）不得使用 merge。
  2. **Identity Audit 维持严格规则**：只接受 `author == committer`，或 `committer=GitHub <noreply@github.com>` 且 subject 以 `(#N)` 结尾（squash / rebase 平台提交）；不接受 `Merge pull request #...` merge commit。
  3. **已推送历史重写需显式授权 + 备份**：先推送备份分支与备份 tag（保留旧 `main` 和旧 `v0.4.1` 目标）；重写后必须保持最终 tree 不变；同步移动 `v0.4.1` tag 与 GitHub Release target，并验证 Identity Audit。
  4. 本次将 `v0.4.0` 之后 19 个 merge commit 对应历史重写为 24 个线性提交（无 merge commit）；`main` 最终 tree 与重写前一致；`v0.4.1` tag 指向重写后的对应提交。
- **Consequences**：`main` 历史线性，Identity Audit 无需放宽即可通过；未来 PR 需保证提交标题带 `(#N)` 并走 rebase。旧的 0.4.1 提交哈希全部变化，已有 clone 需要重新同步；依赖旧提交哈希的外部引用会失效（已确认没有外部跟随者）。`docs/maintenance/history-policy.md` 的「只进不退」新增例外：在明确授权、备份和保持 tree 不变的前提下可重写；本文档不将重写作为常规操作。
- **相关**：[提交历史策略](maintenance/history-policy.md)、[贡献流程](../CONTRIBUTING.md)、[生命周期与执行 Flow](design/lifecycle-and-execution-flow.md) §3.6、[agent branches](design/agent-branches.md) §16.4

---

## 2026-12-21: 上下文压缩按「人类消息 + AI 文本结论」评估，工具消息不参与摘要

- **Status**：accepted（落地 `src/shepherd/context/compressor.py`（`_is_meaningful_message` / `tail_token_budget` / `tail_turn_count` / `_turns_to_text`）、`src/shepherd/context/builder.py`、`src/shepherd/core/loop.py`、`tests/test_in_loop_compression.py`；GitHub #333）
- **Context**：#333 暴露长工具 run 越过压缩阈值却从未压缩、最终上下文溢出硬退出的问题。修复时曾把工具回合当作「轮次」并计划把 `tool_use` / `tool_result` 的入参与结果正文一并送进摘要模型；但旧版压缩设计一直只把**人类消息与 AI 文本结论**作为摘要评估素材（`_turns_to_text` 只取 `text` block），工具消息正文在评估里没有太大意义，且塞入后会迅速吃满摘要输入预算。备选：(1) 继续把工具消息正文纳入摘要 —— 否决：摘要被长输出淹没，等于把压缩变成第二次原文复制；(2) 把 `protect_last_n` 解释为人类轮次并直接保护 20 个完整回合 —— 否决：实际会保护远超配置量的内容，长工具 run 仍压不动；(3) 按原始消息条数计数（含 tool_use/tool_result）—— 否决：工具消息占满名额，20 条可能只覆盖几个工具回合。
- **Decision**：
  1. **摘要与关联度评估只读 `text`**：`_turns_to_text()` 只取人类消息和 AI 的文本 block；`tool_use` 入参与 `tool_result` 正文不送摘要模型。
  2. **`protect_last_n` 只数「人类消息 + AI 文本结论」**：`_is_meaningful_message` 判定有效对话消息；工具消息不占保护条数。没有足够有效对话消息时退回按轮兜底，避免把整段工具 run 全部保护导致无法压缩。
  3. **压缩切分仍按整轮原子裁剪**：`split_message_turns` 按工具回合切分，只确保 `tool_call` / `tool_result` 成对不被拆散；它是裁剪单位，不是评估口径。
  4. **尾部 token 预算封顶**：保护窗口额外受 `2.5% × context_length`（10K–25K）预算约束；最后一条消息所在轮次永远保留。
  5. **摘要注入 system 提示**：多次压缩合并旧摘要，不追加到 messages；`context_overflow` 记为 `interrupt_reason` 而非 `completed`。
- **Consequences**：摘要不再被巨型工具输出撑爆，且评估口径回到人类意图与 AI 结论；长工具 run 能在进入溢出闸前压缩。代价：纯工具回合默认摘要信息很少（只保留工具轮次的结构与尾部窗口），工具过程细节依赖 messages 裁剪与 `turn_journal`；工具回合不占 `protect_last_n` 名额，因此保护量按有效对话消息计算，与旧版“每条消息都计数”的直觉不同。
- **相关**：[配置](design/configuration.md) `context.compression`、`src/shepherd/context/compressor.py`、`src/shepherd/context/builder.py`、`src/shepherd/core/loop.py`、`tests/test_in_loop_compression.py`、GitHub #333

---

## 2026-12-20: own/assignee 条件层：developer 只在自己 Issue 上扩权，角色通道优先

- **Status**：accepted（落地 `src/shepherd/flow/authz.py`（`OWN_CONDITION_ACTIONS` / `own_condition` / `may_own`）、`src/shepherd/flow/grant_policy.py`、`src/shepherd/flow/commands.py`（`_verify_role_or_own`）、`src/shepherd/flow/lifecycle_actions.py`（`start_issue` 的 `authz_action`）、`tests/test_authz_own_condition.py`）
- **Context**：#265 要求「持有活跃 Task claim 的 developer 可 start / resolve 自己 Issue；当前 Assignee 可转交」，同时 maintainer 及以上原有权限不变、无关 developer 403。备选：(1) 直接把 `task:update_status` / `issue:assign` 的最低角色降到 developer —— 会把「改任何 Issue 状态 / 换任何经办人」一起放开，越权；(2) 在 `ROLE_ORDER` 里加第五档角色 —— 造出第二套角色比较模型；(3) 给两条原动作原地加条件 —— 改动原动作语义，所有既有调用方与授权映射一起受影响。
- **Decision**：新增三个**并列**动作 `issue:start_own` / `issue:resolve_own` / `issue:assign_own`（最低 `developer`，授权作用域 `task:work`，不进入 `ROLE_ORDER`），条件由 `authz.own_condition` 单判（当前 Assignee，或该 Issue 下任一 `state='active'` 且租约未过期的 Task claim；`assign_own` 只认 Assignee，且只允许转交给项目成员，撤销指派仍归 maintainer）。命令层**先跑原动作**（`task:update_status` / `issue:assign`，判定逐字不变）；仅当失败码是「高档动作不足」（`forbidden_role` / `grant_missing` / `owner_forbidden_role`）且回落验证后的有效角色**恰好**是 `developer` 时，才按 own 动作 + 条件放行；条件不过的拒绝码仍是 `forbidden_role`（403），审计 `checks` 带 `condition=own_or_assignee`。成功事件 payload 记 `authz_action`。
- **Consequences**：maintainer 及以上的判定路径（角色 / owner 天花板 / 授权 / 平台与既有拒绝码）保持不变；developer 只在「自己经办或持有该 Issue 活跃 claim」时多出 start / resolve / 转交三项能力，且生命周期守卫与联调 Gate 守卫照常执行（resolve 仍要求 Task 全 `resolved` + 必需 Gate `pass`）。代价：新增动作必须同时进 `ACTION_MIN_ROLE` 与 `grant_policy` 的两张映射表（既有穷尽性测试兜底）；条件按「本次实际授权的身份」判 —— `acting_as=self` 比智能体自己 uid，`acting_as=owner` 比责任主体（owner）的 uid，两种模式都不做额外换算。
- **相关**：[工作项状态与角色](design/work-item-status-and-roles.md) §七、[对外接口与状态完整性](design/api-and-state-integrity.md) §五/§十二、[api-v1.yaml](contracts/api-v1.yaml)、[接入指南](api/接入指南.md) §2

---

## 2026-12-20: 0.4.0 设计基线：Issue 级 Review / QA 门禁、门禁开关、First Owner 与 PR 位置

- **Status**：accepted（设计基线，尚未实现；落地分卡见 0.4.0 规划。相关文档：[工作项状态与角色](design/work-item-status-and-roles.md) §2.1 / §2.2 / §3.2.1 / §3.5 / §8.7、[生命周期与执行 Flow](design/lifecycle-and-execution-flow.md) §3.5–§3.7、[术语表](design/glossary.md)）
- **Context**：现有设计把 QA / Reviewer 当作 Flow 的 `assignee_role`，把最终验收只放在 `resolved -> done` 的完成确认上，缺少「整体 Review / QA」门禁，也没有第一责任人。0.4.0 团队协作闭环需要补这三块。核对过的冲突与备选：(1) 通用 Review / QA 若留在 Flow 层，作用域只有单个 Task 或阶段，且会与 Issue 级完成确认形成两套角色；(2) 若引入通用 `issue_roles` 表，会造出第三套角色系统并与 `ROLE_ORDER` 权限表打架；(3) 首个 Task claim 若自动 `open -> in_progress`，会绕过主 Flow 守卫，若因「Issue 已被认领」拒绝其他 Task claim，会破坏多 Task 并行；(4) 门禁开关若在运行时不规则回溯，会改写历史结论或让在途 Issue 漂移；(5) PR 若建模为 Task / Flow 状态，会把代码托管细节塞进状态机。
- **Decision**：
  1. **状态机扩为十个状态**：`open -> assigned -> in_progress -> resolved -> reviewed -> accepted -> done`，保留 `reopen` / `refused` / `closed`；`resolved` = 执行完成待 Review，`reviewed` = Review pass 待 QA，`accepted` = QA pass 待 Verifier 完成确认；`done` 仍只由完成确认写入。
  2. **Review / QA 是 Issue 级顺序门禁**，属于生命周期层，不是 Flow 通用角色；Flow 层只保留任务执行、自测、局部/模块检查与 `integration_acceptance` 联调 Gate；Flow 的 `gate_kind=review` 为步骤内局部/模块检查，同名不同层。
  3. **显式槽位** `issues.reviewer_uid` / `issues.qa_uid`，不引入通用 `issue_roles` 表，不进入 `ROLE_ORDER`；门禁结论写 `issue_gate_results`（只追加，`decision=pass|rework|skipped`），绑定交付快照 `snapshot_ref`。
  4. **返工失效**：Review / QA 判 `rework` 或完成确认打回 ⇒ `reopen`，旧快照上的 Issue 级门禁 `pass` 全部失效，重新按顺序过门；历史结论只读保留。
  5. **两级开关**：项目级 `review_required` / `qa_required`（默认关闭）；Issue 级 `review_policy` / `qa_policy` ∈ `inherit|require|skip`（默认 `inherit`）；管理员（maintainer / owner）维护；已通过 / 已跳过的门禁是历史事实不回溯；跳过写 `skipped` 且不进入对应 pass 状态，状态只表示最后通过的 Gate；策略变更写 domain event。
  6. **First Owner**：首个领取该 Issue 任意 Task 的人写入不可变的 `first_owner_uid` / `first_owner_at_ms`；Issue 无 `assignee` 时自动设 `assignee`（已有经办人不覆盖）；转交只改 `assignee`；不改 Issue 状态（不隐式 `open -> in_progress`）、不阻断其他 Task claim；不是 `ROLE_ORDER` 角色，不授予权限。
  7. **PR 位置**：PR 是 Issue 级集成产物，不是 Task / Flow 步骤 / 门禁状态；`resolved` 时 ready，Review 通过后合并，QA 验证合并后的集成产物 / staging；默认一个 Issue 一个集成 PR，可多 PR；PR 级 review 不能替代 Issue 级 `reviewed` 门禁。
- **Consequences**：门禁开启时 `resolved` 不再是完成确认的唯一起点，`done` 只能由 `accepted`（或门禁全部未生效时的 `resolved` / `reviewed`）确认；完成确认卡改在 `accepted` 发出（门禁关闭 / 跳过时行为不变）。`reviewer_uid` / `qa_uid` 缺失时 `in_progress -> resolved` 直接拒绝（`reviewer_uid_required` / `qa_uid_required`），越权返回 `not_reviewer` / `not_qa`，自审返回 `self_review` / `self_qa`。First Owner 只影响 assignee 投影与读面字段，不改变 claim 租约语义与主 Flow 守卫；Permission 仍由角色门槛与后续 `own/assignee` 条件层（`issue:start_own` / `issue:resolve_own` / `issue:assign_own`）决定。本 ADR 仅是文档基线，实现按 0.4.0 规划分卡落地（门禁核心 → 开关与 PR 集成）。
- **相关**：[工作项状态与角色](design/work-item-status-and-roles.md)、[生命周期与执行 Flow](design/lifecycle-and-execution-flow.md)、[术语表](design/glossary.md)、[Flow 绑定主次模型](design/flow-binding-roles.md) §6.3、[对外接口与状态完整性](design/api-and-state-integrity.md) §十四

---

## 2026-12-20: code-exec 判据统一为「行为结论 × 命中范围」（#233 / #241 / #215）

- **Status**：accepted（落地 [自我防护与审批 · §4.5](security/self-guard.md#45-code-exec-只读证明v40) · `src/shepherd/security/self_guard.py`（`_code_exec_gate` / `_code_exec_protected_hits` / `_scan_script_file` / `_ce_const_str`）、`tests/test_code_exec_gate.py`、`tests/test_self_guard_code_exec.py`、`locales/{en,zh}.yaml::security.code_exec_unproven_pass|code_exec_write_pass`）
- **Context**：v4.0 那条（[2026-12-12](#2026-12-12-代码执行改正证明只读且形态识别先于一切判据)）只改了「能证明只读」这一侧，`write` / `unknown` 仍逐字沿用**命令文本子串**兜底 ⇒ 三处相互耦合的偏差：(a) **#233 fail-open** —— `python3 purge.py` 的写目标只在脚本里 ⇒ 文本匹配不到 ⇒ 静默放行且**零审计行**，`bash` / `node` / `make` 连 code-exec 都不算；(b) **#241 通道不一致** —— 文本兜底把命中的保护目录**根**（`profiles/<id>`）交给身份判据 ⇒ L3 `skills/` 豁免在 code-exec 通道失效（`check_path` 放行、`check_command` 拒绝）；(c) **#215 语法决定判定** —— 只读 SQL 换个写法（`for` / `with` / 变量 / f-string / `%` / `expanduser`）落入 `unknown` ⇒ 发 P0 卡。备选方案：(1) 继续加/改文本关键字（黑名单，v4.0 已否过一次，且换写法即绕过）；(2) 一律拦（连只读也拦）；(3) 把判据收成**两问**：行为结论（`read`/`write`/`unknown`）× 命中范围（解析成具体路径、逐条过 `_is_protected_path`），并给脚本文件一个有边界的**只升级**扫描。
- **Decision**：走 (3)：
  1. **映射固定**：`read × 命中` ⇒ allow + 审计；`read × 未命中` ⇒ 静默 allow；`write/unknown × 命中` ⇒ 身份×目标判据（approval/deny，§4.2）；`write/unknown × 未命中` ⇒ **allow + 审计行**（`code_exec:write_outside_protected` / `code_exec:unproven`）—— `unknown` 永不静默。
  2. **命中范围解析到具体路径**：从保护目录命中处向后取完整路径 token，逐条过 `_is_protected_path`（含 L3 豁免）⇒ 与 `check_path` 同判；升级时 `target` 写真实路径，不再误判 `target_class=profile_config`。
  3. **只读证明扩到惯用形态**（不再由写法决定）：`for`（遍历只读结果）/ `with`（只读连接·游标）/ `try`（`Exception` / `sqlite3.Error`）+ 常量折叠（`=` / f-string / `+` / `%` / `os.path.expanduser`；`import os` 只为 expanduser 放行）；动态来源（`input()` / `sys.argv` / 未知变量）、`if` / `def` / 类 / 动态调用仍 `unknown`；重绑定让旧常量作废（`sql="SELECT 1"; sql="DELETE …"` 判 `write`）。
  4. **脚本文件扫描只升级、不证明**：`python3 x.py` / `perl x.pl` / `bash x.sh` / `node x.js` / `make`（`-f` / `Makefile`）读文件只用于**发现**保护对象命中；扫到的内容**绝不**喂 `classify_code_exec`（脚本形态 `source` 仍恒为空串，旧约束「绝不读文件内容当源码」原样保留）。边界：路径含 shell 展开/通配不读、常规文件、≤ 64 KiB、UTF-8 可解码，任一不满足即按「没读到」处理（仍 `unknown` 审计放行）。非 Python 解释器形态带 `shell:` / `node:` / `make:` 前缀，永不进 Python AST 证明。
- **Consequences**：`unknown` 的「看不到」从此有审计行可查，写脚本不再是一条无痕旁路；L3 `skills/` 写与 `check_path` 同判；同一只读查询的 `for` / `with` / 变量 / f-string 写法不再发卡。代价与已知限制：每条 `python3 -m …` / 脚本执行的未知形态会写一行 `self_guard_events`（审计量上升，这是刻意换可观测性）；解释器识别扩到 `sh/bash/node/make` 后，它们的任何调用都按 code-exec 处理（未命中 ⇒ 审计放行，不拦）；**残留**：脚本内动态拼装的保护路径、超 64 KiB 或非 UTF-8 的脚本、`bash -c 'python -c …'` 嵌套一层 —— 仍是 `unknown` 审计放行，要把这一整类关掉需进程级物理隔离（本轮不做）。
- **相关**：[security/self-guard.md §4.5](security/self-guard.md#45-code-exec-只读证明v40)、[security/developer-mode.md](security/developer-mode.md)、`src/shepherd/security/self_guard.py`、`tests/test_code_exec_gate.py`、`tests/test_self_guard_code_exec.py`

---

## 2026-12-17: agent run 生命周期：惰性过期在事务内提交，时间一律注入（S1a）

- **Status**：accepted（落地 `src/shepherd/flow/agent_run_lifecycle.py`、`src/shepherd/flow/commands.py`、`src/shepherd/flow/agent_branch_store.py`（`get_attempt`）、`src/shepherd/api/app.py`、`src/shepherd/api/reads.py`、`src/shepherd/api/errors.py`、`docs/contracts/api-v1.yaml`、`docs/design/agent-branches.md` §6、`tests/test_api_agent_runs.py`）
- **Context**：0.3.0 S1a 要实现 create / claim / heartbeat / finish / cancel。租约 90s 过期后旧 worker 的写必须被拒（409 `stale_attempt`），同时「过期」这一事实（attempt → `stale`、run → `interrupted`、对应事件）必须落库，不能因为本次请求失败而丢失。备选：(1) 后台清扫线程定期扫描过期 attempt；(2) 生命周期模块自持事务并在拒写时 commit 再抛错；(3) 模块不开事务、不 commit，业务失败抛 `LifecycleError`，由 `commands.py` 在 `BEGIN IMMEDIATE` 事务内捕获并返回失败结果。
- **Decision**：选 (3)。生命周期模块只做判定与编排（行读写全部委托 `agent_branch_store`，`commit=False`），事务边界统一留在 `commands.py`；`LifecycleError` 在事务内被捕获成失败 `CommandResult`，使惰性过期的写随事务一起提交。时间（`now_ms`）一律由调用方注入，不读真实时钟；租约过期判据 `now_ms >= lease_expires_at_ms`。
- **Consequences**：没有后台清扫线程，过期只在被读到的那一刻显形（惰性）；因为失败请求也会提交事务，所有「先写后拒」的路径必须把拒绝放在写之后、且只做幂等的过期收尾（本切片仅 `attempt.stale` / `run.interrupted` / `run.cancel_ignored` 三类）。provider capability 闸门（0.3.0 仅 `native`）放在任何状态变更之前，避免写入后拒。`agent_runs.request_id` 是 body 创建幂等键，与响应信封的 `request_id` 同名不同物（不投影进信封字段冲突面时以 HTTP 请求 id 为准）。
- **相关**：[agent-branches](design/agent-branches.md) §6、[api-v1.yaml](contracts/api-v1.yaml)（`/v1/agent-runs*`）

## 2026-12-16: 项目成员管理走 HTTP 契约（复用 granted_at_ms 作 revision，不新增表）

- **Status**：accepted（落地 `src/shepherd/api/app.py`、`src/shepherd/api/reads.py`、`src/shepherd/api/errors.py`、`src/shepherd/flow/commands.py`、`src/shepherd/flow/authz.py`、`src/shepherd/approval/project_actions.py`、`docs/contracts/api-v1.yaml`、`docs/design/access-and-membership.md`、`docs/design/api-and-state-integrity.md`、`tests/test_api_project_members.py`）
- **Context**：门户需要查询项目成员、变更角色、撤销成员与读回授权事件，但 v0.2.0 只有 CLI 与库函数。备选：(1) 新增成员 revision 列 + 迁移；(2) 复用活跃成员行 `granted_at_ms` 作为成员投影的 `revision` 并把 upsert 改成单调递增；(3) 给智能体新增可授予的 member_manage 作用域。
- **Decision**：新增五个 HTTP 操作（列表/单成员/成员事件/角色变更/撤销），写路径统一 `project:member_manage`：owner 直通，maintainer+ 非 owner 复用 #110b 项目级审批（202，批准后在同一事务执行一次），owner 角色授予必须带人类审批上下文走既有 `propose_grant` + `approve_grant`。成员 `revision` 复用 `granted_at_ms` 并在 `_guarded_upsert_membership` 保证单调递增；撤销标 `revoked_at_ms`。成员变更写现有 `domain_events`（`member.*`），读回复用事件流。
- **Consequences**：零 schema 变更 / 零迁移；`granted_at_ms` 从此带版本语义（同毫秒也 +1）；`project:member_manage` 仍对智能体永不授予（成员写操作由人类凭据或人类审批执行）。成员事件读回是新接口，但复用现有事件账本与形状。已知限制：202 审批发起本身不按 `Idempotency-Key` 去重（沿用 #110b 现有行为）。
- **相关**：[access-and-membership](design/access-and-membership.md) §八、[api-and-state-integrity](design/api-and-state-integrity.md) §五/§十二、[api-v1.yaml](contracts/api-v1.yaml)

## 2026-12-15: owner-tier 项目动作分档（归档 / 越闸 / 项目设置 → maintainer）

- **Status**：accepted（落地 `src/shepherd/flow/authz.py`（`ACTION_MIN_ROLE`）、`src/shepherd/flow/grant_policy.py`（`ACTION_GRANT_SCOPE` / `ACTION_OWNER_GRANT_SCOPE` / `SCOPE_MIN_ROLE`）、`docs/contracts/api-v1.yaml`、`docs/api/接入指南.md`、`docs/design/api-and-state-integrity.md`、`tests/test_flow_authz.py`、`tests/test_grant_policy.py`、`tests/test_grant_ceiling.py`）
- **Context**：维护项目的智能体只有 `maintainer`（或平台管理员）角色时，连单字段可逆的项目配置都改不了，只能升级到 `owner` —— 那会连 `project:delete` / `project:member_manage` 一起给出去。备选：(1) 保持 owner 档、仅靠审批卡（#110b）；(2) 把可逆 / 有审计的动作降到 maintainer，破坏性与授权性动作仍锁 owner。
- **Decision**：`project:update`、`issue:archive`（含 `story:archive` 别名）、`issue:override_gate`（含 `story:override_gate` 别名）最低角色 owner → maintainer；`issue:delete`、`project:delete`、`project:member_manage` 保持 owner。同步授权映射：`issue:override_gate` 由 `None` 改为 `task:manage`（与验收 / 联调 Gate 同域），`project:write` / `issue:archive` 的 `SCOPE_MIN_ROLE` 降为 maintainer（无剩余 owner 档作用域）。本卡不做审批授权（#110b）与 platform-admin 路径（#110c）。
- **Consequences**：maintainer 可直接改 `operating_mode` / `display_name`、归档与越闸（仍有事件留痕；未完成目标的归档仍走人类授权）；developer 及以下仍 `403 forbidden_role`。升级后此前冻结在 owner 档的写面开放给 maintainer，破坏性动作边界不变。
- **相关**：[design/api-and-state-integrity.md](design/api-and-state-integrity.md)（§4/§5）、[contracts/api-v1.yaml](contracts/api-v1.yaml)、[api/接入指南.md](api/接入指南.md)、`src/shepherd/flow/authz.py`、`src/shepherd/flow/grant_policy.py`

---

## 2026-12-14: 工作区落点显式化 + 临时区完成闸门

- **Status**：accepted（落地 [工作区落点与临时区生命周期](design/workspace-scratch-lifecycle.md) · `src/shepherd/workspace/`（`layout` / `lifecycle` / `gate` / `tool`）、`src/shepherd/core/loop.py`、`src/shepherd/tools/issue_flow.py`、`src/shepherd/kanban/tools.py`、`src/shepherd/kanban/worker.py`、`src/shepherd/cli.py`、`tests/test_workspace_lifecycle.py`、`tests/test_workspace_gate_wiring.py`）
- **Context**：本机制之前，「文件该落在哪」只写在文档和技能提示词里，没有任何机制回答。于是出现两类无人兜底的事故：临时日志 / 下载 / 草稿与持久文档混在一起，任务完成后没人知道哪些还有用；需要留下的文档被手工复制进知识库后两边各留一份。三条备选：(1) **继续用提示词提醒模型「记得整理」** —— 已经证明漏一次就漏一次，且没有任何东西会报错；(2) **按扩展名 / 内容语义自动分拣** —— 猜错是单向风险：持续文档被误判为临时会被清掉，临时垃圾被误判为持久会污染知识库并跟着备份；(3) **落点由调用方显式声明（`kind`）+ 临时区带 TTL + 完成前逐项处置**。
- **Decision**：选 (3)。工作区根下分三类落点：`knowledge/inbox/`（永不自动清理）、`scratch/<owner>/`（24h）、`handoff/<owner>/`（7d），`owner` 为 `task-<id>` / `story-<id>` / `agent-<profile>`。唯一允许的缺省是「Markdown ⇒ knowledge」，其余后缀必须显式给 `kind`。`promote` 是**移动**（同 FS `os.replace`，跨 FS 复制 + fsync + sha256 校验 + 删源），同内容（比 sha256，不比文件名）已在知识库时删临时侧并记 `duplicate`。过期先进 `scratch/quarantine/<date>/`，隔离再过期才删。完成闸门只装在**智能体侧**完成入口（`story_flow(complete)` / `kanban_complete` / kanban worker），接口层完成（`POST …/transitions/resolve`）明确不接：远程调用方没有本地 scratch，把服务器目录塞进 API 完成语义会让远程调用被本地文件阻塞。
- **Consequences**：好处是三类事都变成可检查状态 —— 落点可查（`check`）、副本可查（`duplicates`）、漏整理会被拒绝完成（`scratch_not_settled` + 逐文件清单 + 三种处置提示）。代价：(a) 非 Markdown 写入必须多说一个参数，工具调用失败会多一轮；(b) 每次完成多一次工作区扫描（按 owner 目录，通常个位数文件）；(c) `defer` 是「约定」不是免死金牌 —— 到期后重新算未处置；(d) 语义去重仍不做：改了内容又改名的副本发现不了（留给整理者）。闸门有开关 `workspace.scratch_gate`（默认 true），关掉即接受「模型可能忘记整理」。
- **相关**：[工作区落点与临时区生命周期](design/workspace-scratch-lifecycle.md) · [配置与实例管理](design/configuration.md#工作区内的三类落点knowledgescratchhandoff) · [项目知识库收件箱](design/project-kb-inbox-curator.md) · [发布门禁](design/release-gate.md)

---

## 2026-12-13: 授权级进入运行时 gate（`acting_as` + owner 天花板）

- **Status**：accepted（落地 [智能体归属 · §八](design/agent-ownership.md#八运行时判定核验链从五级变六级28-p1b--51-p5a) · `src/shepherd/flow/grant_policy.py`、`src/shepherd/flow/subjects.py`（`_check_grant` / `_check_project` 的 `owner_ceiling`）、`src/shepherd/api/auth.py`（`X-Shepherd-Acting-As`）、`src/shepherd/api/errors.py`、`src/shepherd/identity_ownership.py`（`backfill_default_grants`）、`tests/test_grant_policy.py`、`tests/test_subjects_ownership_gate.py`）
- **Context**：授权表（`agent_permission_grants`）在 P0–P3 里只被写、不被读 —— 智能体能做什么完全由项目角色决定，「授权清单」形同备注。P5a 要把它变成运行时判据，于是有三个岔口：(1) **授权取代项目 ACL**（只查授权表，角色不再判）—— 授权是资源域级的，一旦取代 ACL 就等于把「这个项目让不让你做」抹平；(2) **两个判据都要过，且不设 owner 天花板** —— 那么 owner 把自己做不了的事授权给分身，就多出一条绕过 owner 自身角色的提权面；(3) **两个判据都要过，同时叠加 owner 角色上限**。
- **Decision**：走 (3)，并把两处边界写死：
  1. **授权是天花板，不是 ACL 替代品**：`grant` 级排在 `project_authorized` 之前（先证明「你有这项授权」，再证明「这个项目让你做」），两级都过才算通过。动作 → 作用域的映射收在 `grant_policy.ACTION_GRANT_SCOPE`，**必须对 `authz.ACTION_MIN_ROLE` 穷尽**（`None` = 永不授予智能体，是显式裁定而非漏写），穷尽性由测试直接比对键集合保证。
  2. **`self` 模式也施加 owner 天花板，但只在 owner 于目标项目里有成员行时生效**：owner 不是成员 ⇒ 没有可施加的上限（智能体的项目权限来自项目管理员把它拉进项目，不是 owner 转移的）。一律拒会把「只加智能体、不加 owner」的既有部署在升级当天全部打成 403，并把责任指向一个可能无权加自己进项目的人。
  3. **身份维度 `X-Shepherd-Acting-As: self|owner` 只给智能体凭据用，且只来自 header**：`self` ⇒ 项目角色按智能体算但 owner 也须够；`owner` ⇒ 项目角色按 owner 算、任务责任仍按智能体算。人类 / app 声明 `owner` ⇒ 400 `acting_as_not_supported`（把「这个人是谁」变成请求参数的入口）；取值非法 ⇒ 400 `invalid_acting_as`（不默默当 self）。
  4. **拒绝码分两档**（都 403）：`grant_missing`（下一步找 owner 授权）与 `owner_forbidden_role`（下一步找 owner 提角色）。合并会把责任指错人。
  5. **存量绑定回填是显式运维动作**：`shepherd ownership backfill-grants [--apply]` 只给「active 绑定、零授权」的智能体补 `DEFAULT_SELF_GRANTS`，不推断 owner 组授权、不动 revision（抬版本会让所有在跑凭据立刻 `authz_stale`）；`legacy_unbound` 凭据继续放行并留痕，不替它回填。
- **Consequences**：授权从「记账」变成「生效」，配置错误会以 403 的形式立刻暴露（而不是静默放行）。代价：新增一处必须与 `ACTION_MIN_ROLE` 同步维护的映射表（靠穷尽性测试兜底）；`grant` 级每次受保护调用多一次授权表读（随 uid 走索引，量级同归属读）；「owner 不是项目成员 ⇒ 不设上限」是一条刻意的宽松边界，集成方若要求 owner 强制成为成员，应在项目成员管理入口做（P5b），不要在 gate 里加第二套判据。P5b 的授权管理 HTTP 端点尚未开放，当前改授权仍走 CLI / `OwnershipStore.set_grants`。
- **相关**：[design/agent-ownership.md §八](design/agent-ownership.md#八运行时判定核验链从五级变六级28-p1b--51-p5a)、[api-v1.yaml](contracts/api-v1.yaml)、`src/shepherd/flow/grant_policy.py`、`src/shepherd/flow/subjects.py`、`src/shepherd/api/auth.py`、`src/shepherd/api/errors.py`、`src/shepherd/identity_ownership.py`、`tests/test_grant_policy.py`

---

## 2026-12-12: P4 门户不进入内核交付，归属管理只开放 API

- **Status**：accepted（取代 `agent-ownership.md` 中「剩余 P4（门户）」的旧口径）
- **Context**：归属绑定只在**多人协作**场景才有需求；通用 Web 面向个人使用，没有成员、角色、审批与多人权限模型，硬做一套能覆盖各种团队的门户，成本高且必然只覆盖一部分组织形态。内核侧已经具备完整的归属生命周期 API（申请 / 读绑定 / 读请求 / 确认 / 拒绝 / 撤销 / owner 反查），且这些能力与业务 Web 的个人模式无关。
- **Decision**：
  1. **P4 门户不作为内核交付物**：不新增归属管理页面，不把成员/角色/审批 UI 塞进通用 Web。
  2. **内核只维护 API 与 CLI**：多人协作的团队若要自己的门户、成员管理、审批流与通知，由集成方基于 `docs/contracts/api-v1.yaml` 自建；内核不为某个团队的 UI 形状做定制。
  3. **保留运维边界**：第一把凭据的铸造、管理员撤销仍走 CLI（API 没有 admin 凭据种类）；授权编辑当前没有 HTTP 端点，若接入方需要「确认后改授权」，另立契约任务，不混进 P4。
- **Consequences**：少一个长期维护的前端面；内核交付面收敛为「状态机 + 契约 + 审计 + 运行时 gate」。代价是接入方要自己承担登录态、页面、通知与成员模型；内核只保证归属事实、版本线与错误码的稳定。归属 API 的契约测试与快照边界文档就是对接方的最小依据。
- **相关**：[design/agent-ownership.md](design/agent-ownership.md)、[api-v1.yaml](contracts/api-v1.yaml)

---

## 2026-12-12: 归属写路径加条件更新，快照只搬数据不搬判据

- **Status**：accepted（落地 [智能体归属 · §九](design/agent-ownership.md#九快照边界导出--导入) · `src/shepherd/identity_ownership.py`（`_require_single_row` / `revoke` / `set_grants` / `_activate`）、`src/shepherd/api/errors.py`（`CODE_REVISION_CONFLICT` / `from_ownership_store_error`）、`src/shepherd/flow/commands.py`（`_HTTP_STATUS`）、`docs/contracts/api-v1.yaml`、`tests/test_identity_ownership.py`、`tests/test_api_ownership.py`、`tests/test_cli_ownership.py`）
- **Context**：P1/P2 之后所有写方法都在 `BEGIN IMMEDIATE` 里，但三个写方法的 `UPDATE` 并不是条件更新：`revoke` 的 `WHERE` 带了 `status` / `revision` 却**不看命中行数**；`set_grants` 与 `confirm` 的换绑分支干脆只按 `agent_uid` 写，没有任何版本条件。锁能挡住并发事务，却挡不住「读到旧值 → 拿它去写」这一类回归：只要将来有人把 `SELECT` 挪出事务（或从快照 / 缓存里读一份「当前绑定」再拿去写），覆盖就是**静默**的 —— 撤销之后又被改回 active，账本上就出现「撤销了但旧凭据还能过 gate」。备选方案：(1) 只依赖 `BEGIN IMMEDIATE`（现状），前提是「所有写者都从事务入口进来」，而这类前提没有编译期保证；(2) 加一张版本历史表做 OCC，为一次校验引入新表与新迁移；(3) 条件更新 + 命中行数检查。
- **Decision**：走 (3)，并新增稳定码：
  1. `revoke` / `set_grants` / `confirm`（换绑）在事务内读出现状，`UPDATE ... WHERE agent_uid = ? AND status = ? AND revision = ?`，`cursor.rowcount != 1` ⇒ `OwnershipError(CODE_REVISION_CONFLICT)`（`revision_conflict`），**在事务内抛出**让整笔回滚 —— 不写事件、不写授权、不动请求状态。
  2. `set_grants` 的顺序改成「先 CAS 命中原行、再替换授权行」：反过来的话「命中 0 行」会留下半笔写入（授权换了、版本没加）。
  3. 状态码分档：`409`（当前状态与你读到的不一致，重读后重试即可），与 `already_decided` / `ownership_exists` 各自独立；接口层 `from_ownership_store_error`、命令层 `_HTTP_STATUS`、契约 enum 三处同码同档。
  4. 快照边界写进设计文档 §九：导出物只是「那一刻」的一行，导入方必须按 `agent_uid + revision + status` 重新校验（`binding_revoked` / `authz_stale`）；撤销不同步快照是刻意限制，不是遗漏。
- **Consequences**：成功语义一字未改（幂等仍幂等：重复 `revoke` / `confirm` 照样返回现状、不写第二遍事件），失败方向从「静默覆盖」变成「显式冲突」。代价与已知限制：这个分支在 SQLite 下**很难靠线程时序稳定复现**（`BEGIN IMMEDIATE` 会把写者串行化，输家看到的通常是赢家提交后的现状），所以测试用「事务内先读 + 注入一条竞争 `UPDATE`」覆盖它，并在注释里写明为什么不是靠 sleep 卡窗口；快照导入的校验责任落在使用方（本层不提供导出 / 导入 API），这是刻意划的边界。
- **相关**：[design/agent-ownership.md §九](design/agent-ownership.md#九快照边界导出--导入)、[api-v1.yaml](contracts/api-v1.yaml)、`src/shepherd/identity_ownership.py`、`src/shepherd/api/errors.py`、`src/shepherd/flow/commands.py`、`tests/test_identity_ownership.py`

---

## 2026-12-12: 撤销走 HTTP 但不开放 admin；owner 反查只认自己

- **Status**：accepted（落地 [智能体归属 · §6.1](design/agent-ownership.md#61-http-端点p2a-申请--查询--确认--拒绝--p2b-撤销--owner-反查) · `src/shepherd/api/app.py`（`_revoke_ownership` / `_owner_agents_view` / `_include_revoked`）、`src/shepherd/api/errors.py`（`REASON_*`）、`docs/contracts/api-v1.yaml`、`tests/test_api_ownership.py`）
- **Context**：P2b 要把「撤销」与「owner 反查」接到 HTTP。领域层的 `OwnershipStore.revoke()` 已经支持 `actor_kind='admin'`，而 API 的凭据种类里**没有** admin —— 于是有三个岔口：(1) **为撤销端点造一种 admin 凭据**（新的签发与轮换路径，只为一条路由存在）；(2) **在请求体里收一个 `admin: true`**（等于把撤销权从凭据挪到请求体，正好推翻 P2a 的「身份只来自凭据」）；(3) **HTTP 只认 owner 本人，管理员撤销继续走 CLI**。另一处岔口在幂等：领域层对 `status=revoked` 是「原样返回」，如果 API 直接把请求丢给领域层，**任何一个第三方 human 都能拿到 200** 并从响应里读出别人的绑定状态。
- **Decision**：
  1. **撤销走 HTTP 但只认 owner 本人**：`DELETE /v1/agents/{agentUid}/ownership` 走完整五级 gate（`check_ownership=True`），`kind != human` ⇒ 403 `kind_not_human`。管理员撤销**只保留 CLI**（`shepherd ownership revoke --admin`）—— 不为一个端点凭空造一种凭据种类；请求体里也不收任何「以管理员身份」的字段。
  2. **幂等放在 owner 判定之后**：handler 先 `get_binding`（没有 ⇒ 404 `agent_not_bound`）再比 `owner_uid`（不是本人 ⇒ 403 `not_owner`），最后才调 `store.revoke()`。这样「重复撤销仍 200」只对本人成立，第三方拿不到「这条绑定已经被撤过」这个事实。
  3. **owner 反查只认自己**：`GET /v1/owners/{ownerUid}/agents` 要求路径 uid 与凭据 uid 逐字相等（否则 403 `owner_uid_mismatch`，**不是**空数组 —— 空数组会把「不是你的名册」和「你没有 agent」混成同一个答案，等于留一条探测面）；缺省只列 active，`include_revoked` 只认 `true` / `false`，其他值 400 而不是「按默认处理」。
- **Consequences**：撤销与反查都不写 SQL（全走 `OwnershipStore`），`check_ownership=False` 仍然只有「申请」一处，测试直接断言路由表。代价与已知限制：管理员遇到「owner 本人失联」只能上机跑 CLI（这是刻意的，不把运维便利换成身份种类膨胀）；撤销不删除授权行，重新 confirm 时授权集合按基线重置；`include_revoked` 的布尔词表是字符串（`true` / `false` 大小写不敏感），空值按非法 400 处理 —— 静默当默认值会让调用方以为过滤生效了。
- **相关**：[design/agent-ownership.md §6](design/agent-ownership.md#六http-端点与-bootstrap-流程)、[api-v1.yaml](contracts/api-v1.yaml)、`src/shepherd/identity_ownership.py`（`revoke` / `list_agents_of`）、`src/shepherd/api/app.py`、`tests/test_api_ownership.py`、`tests/test_api_contract_conformance.py`

---

## 2026-12-12: 归属级只在「申请」端点关掉，签发 gate 一律不开

- **Status**：accepted（落地 [智能体归属 · §6.2](design/agent-ownership.md#62-bootstrap-例外只开在申请这一个端点) · `src/shepherd/flow/subjects.py::verified_subject`、`src/shepherd/api/auth.py::authenticate`、`src/shepherd/api/app.py`（`RouteSpec.check_ownership` / `_OWNERSHIP_WRITE_HANDLERS`）、`docs/contracts/api-v1.yaml`、`tests/test_api_ownership.py`）
- **Context**：P1b 的运行时 gate 让「没有 active 绑定的智能体」在所有受保护动作上返回 `agent_not_bound`。这在业务动作上是对的，但它把 P2 的入口堵死了：一个「有凭据、还没人认领」的智能体连**申请被认领**都调不进来 —— 「先有绑定才能申请绑定」是死锁。备选方案有三：(1) **给申请端点配一把专用凭据**（另一套签发与轮换，等于为一次 bootstrap 再造一套身份）；(2) **在 API 层给「申请」开一条完全不做 gate 的旁路**（连凭据 / 账号级也不判，最简单，但等于在鉴权层开一个天窗）；(3) **把归属级做成可选开关**，只在一处关掉，其余判据一条不动。
- **Decision**：走 (3)：
  1. `subjects.verified_subject(..., check_ownership: bool = True)` 增加可选开关，缺省 `True`（现有行为逐字不变）。`False` 时**不评估**归属级 —— 不进 `checks`，而 `Subject.verified` 的判据是「评估过的全通过」，跳过不等于通过。
  2. `api/auth.py::authenticate()` 透传；关掉哪一级由**路由表**表达（`RouteSpec.check_ownership`），全仓只有 `POST /v1/agents/{agentUid}/ownership-requests` 一处为 `False`，测试直接断言这张表 —— 例外是数据结构，不是注释。
  3. 关掉归属级后仍保留四条：凭据有效 / 账号 active / `kind == "agent"` / 路径 uid 与凭据 uid 逐字相等（后两条在 handler 里判）。除申请端点外，GET 绑定 / GET 请求 / confirm / reject 走完整五级 gate。
  4. **P2 不开放签发 gate**：这五个端点管的是「关系」，不铸凭据。第一把凭据仍走 `request → confirm → mint`（mint 由宿主 / 部署脚本调用）。
- **Consequences**：未绑定的智能体可以自助发起申请，其余动作的 gate 强度完全不变（`agent_not_bound` 在别的端点上仍是 403，只有「读/写这条绑定本身」对外是 404，因为资源确实不存在）。代价与已知限制：`check_ownership=False` 是**安全敏感参数**，未来任何人加一处都会扩大旁路面积 —— 因此它只存在于路由表字段里、缺省为 `True`，并有「关掉它的路由集合必须恰好等于一个」的测试守着；申请端点因此不做归属级判定，它**不能**用来读任何已有绑定的信息（那需要绑定的端点仍走 gate）。
- **相关**：[design/agent-ownership.md §6](design/agent-ownership.md#六http-端点与-bootstrap-流程)、[api-v1.yaml](contracts/api-v1.yaml)、`src/shepherd/flow/subjects.py`、`src/shepherd/api/auth.py`、`src/shepherd/api/app.py`（`RouteSpec` / `_request_ownership` / `_authenticate_agent_ownership`）、`tests/test_api_ownership.py`

---

## 2026-12-12: 代码执行改「正证明只读」，且形态识别先于一切判据

- **Status**：superseded by 2026-12-20「code-exec 判据统一为行为结论 × 命中范围」（见本文上方最新条目；本条的取源与只读证明保留，`write`/`unknown` 的文本兜底与 L3 豁免缺口由新条收口）· 原落地（[自我防护与审批 · §4.5](security/self-guard.md#45-code-exec-只读证明v40) · `src/shepherd/security/self_guard.py`（`_extract_code_exec_source` / `classify_code_exec` / `_code_exec_read_pass_result`）、`tests/test_self_guard_code_exec.py`、`locales/{en,zh}.yaml::security.code_exec_read_pass`）
- **Context**：代码执行类命令（`python3 -c` / `python3 -m` / `perl -e`）的写入路径由代码任意拼装，早期的处置是「命中 `python3 -c` 之后拿**命令全文**找保护路径」—— 判据看着保守，实际两个方向都错：(a) **形态漏判**，`python3 - <<'PY'` 与 `echo … | python3 -` 一种都不识别，同一段代码换个写法即绕过；(b) **反向误伤**，纯只读查询被当作「可能的写」，一律按身份判据拦，与「读永远放行」的设计原则冲突。备选方案有三：(1) **补写 token 黑名单**（把 `INSERT/DELETE/DROP` 等再列一堆）—— 黑名单天然不完备（`WITH … DELETE`、`PRAGMA` 赋值、`exec()` 里再拼），且「没命中黑名单」会被当成「已证明安全」，把失败方向搞反；(2) **一律拦（连只读也拦）**—— 简单，但让「查审计库」「核对 schema」这类基本只读动作都要审批，模型会转而寻找绕路；(3) **正证明**：只有能从源码完整证明「只读」才放行，证明不了一律维持拦截。
- **Decision**：走**正证明**，并把**形态识别**提到分类之前（形态不统一，分类就没有统一输入）：
  1. **先统一取源**（`_extract_code_exec_source`）：token + heredoc 解析出一份 `(source, form)`，`-c` / heredoc / 管道字面量共用同一解析路径 ⇒ **同源同判**；`-m` / `- < file` / 脚本文件识别为代码执行但源码为空 ⇒ `unknown`（**不读文件内容再执行** —— 那只是把绕过挪个位置）。
  2. **再正证明**（`classify_code_exec` → `read` / `write` / `unknown`）：`ast` 白名单（`import sqlite3` / 字面量赋值 / `execute`-`fetchone`-`fetchall`-`print` 调用链）＋ 只读连接（`file:…?mode=ro` 或 `immutable=1` 且 `uri=True`）＋ 常量 SQL 的词法检查（`SELECT` / `EXPLAIN` / 只读 `PRAGMA`）。任何一步证不出来 ⇒ `unknown`；出现写 SQL ⇒ `write`（明确写意图，不是「不确定」）。
  3. **放行必留痕**：只有 `read` **且**命令文本命中保护范围才放行并落 `self_guard_events`（与 git 放行留痕同一口径）；未命中保护范围的只读返回「普通放行」，零审计噪音；`write` / `unknown` **逐字沿用**旧判据（文本兜底 ＋ 身份判据），一条都不放宽。
- **Consequences**：heredoc 与管道形态从「完全不识别」变为「同源同判」，`-m` / 脚本文件从「静默放过」变为「按未证明处理」；只读查询（含 `PRAGMA quick_check`）可以放行且可追溯（形态 / 依据 / ≤120 字符命令摘要写进 reason，正文与源码不进卡片）。代价与已知限制：证明面**只覆盖 sqlite3 只读形态**，`pandas.read_sql`、`subprocess` 包装、`bash -c 'python -c …'` 这类嵌套形态仍是 `unknown` ⇒ 保持拦截（代价是多一次审批，方向安全）；`perl -e` 即使取到源码也必然是 `unknown`（分类器只认 Python AST）；`unknown` 的失败方向是「拦」，因此新增只读用法需要扩展分类器而不是加特例。
- **相关**：[security/self-guard.md §4.5](security/self-guard.md#45-code-exec-只读证明v40)、[security/developer-mode.md](security/developer-mode.md)（同一套「放行必留痕」口径）、`src/shepherd/security/self_guard.py`、`tests/test_self_guard_code_exec.py`

---

## 2026-12-12: 项目清单是生成物，落盘在首次使用（惰性）

- **Status**：accepted（落地 [项目家](design/project-home.md) · `src/shepherd/flow/projects.py`（`get_project_home` / `ensure_project_home` / `sync_project_home`）、`src/shepherd/flow/commands.py::create_issue` 与 `::set_project_display_name` 的提交后触发、`src/shepherd/paths.py::get_projects_dir`）
- **Context**：项目在库里是完整实体，但磁盘上没有它自己的位置 —— 项目级 `AGENTS.md` 与 `knowledge/` 已经假设 `$SHEPHERD_HOME/projects/<id>/` 存在，中间那层却没人负责创建；而人/脚本要「按项目找东西」只能翻数据库。要补这份元数据（`project.yaml`）就得回答两个问题：(a) **它是真源还是生成物** —— 若双向同步，`name` / `display_name` / `workspace_mode` 每个字段都会出现两个写入口与两种失败语义；(b) **什么时候写** —— 建项目时写（eager）还是首次使用时写（lazy）？
- **Decision**：清单是**生成物**，且**惰性落盘**：
  1. **DB 唯一真源**：`project.yaml` 只由 DB 事实渲染（`schema` / `id` / `name` / `display_name` / `workspace_mode` / `created_at`，字段固定），**不反向读回数据库、不做迁移、不做 watcher**。渲染确定性保证「内容一致 ⇒ 一个字节都不写」，不一致才 `tmp + os.replace` 原子重写 —— 手改清单一律在下次访问时被打回。
  2. **惰性**：`create_project` 不碰文件系统；触发点只有两处 —— 第一次 `add_path`、第一次 `create_issue`，都在**事务提交之后**执行（文件 IO 绝不进 `BEGIN IMMEDIATE` 事务）。读路径（`list` / `get` / `show` / `GET /v1/projects`）**永不**创建目录；`set_project_display_name` 只在目录已存在时刷新清单，不存在则不创建。
  3. **失败不反噬业务**：建目录 / 写文件失败只 `logger.warning`，不改库、不让 `add_path` / `create_issue` / 改名失败，下次访问自动重试；非法 `project_id`（空 / `.` / `..` / 含分隔符）直接返回空串，**不拼路径**。
  4. **范围只到「项目在盘上有个身份」**：不建 `knowledge/`（归 `knowledge/scaffold.py`，它要初始化独立 git 仓库并改父仓库 `.gitignore`，有副作用须人确认）、不建任何 workspace 子目录（`workspace_mode='none'` 同样只有元数据目录）。
- **Consequences**：建项目仍是纯库操作（零文件副作用），从没用过的项目不会在盘上留空壳；清单字段永远与现实一致，不存在「盘上说的和库里不一样」的第三种状态；外面有了一个可 `diff`、可 `git` 跟踪的确定性文件。**测试隔离的连带改动**：CLI 端到端用例用子进程，只能继承环境变量，所以 `get_projects_dir()` 补了 `SHEPHERD_PROJECTS_DIR` 覆盖（与 `SHEPHERD_PROFILES_DIR` 同款，只挪项目树、不搬 profile），测试会话级 + 用例级都钉到临时目录。代价与限制：项目家可能**长期不存在**（外部工具须容忍缺文件，用 `get_project_home` 判断而不是假定目录在）；清单不含路径列表（路径真源是 `project_paths` 表，抄一份就是第二个真源）；项目删除时**不删目录**（删盘不可逆，交给管理员/后续归档策略）；落盘失败只在日志里可见（业务侧感知不到，靠下次访问自愈）。
- **相关**：[design/project-home.md](design/project-home.md)、[design/project-kb-scaffold.md](design/project-kb-scaffold.md)（`knowledge/` 边界）、[design/configuration.md](design/configuration.md)（路径解析）、`src/shepherd/flow/projects.py`、`src/shepherd/flow/commands.py`、`src/shepherd/paths.py`、`tests/test_project_home.py`、`tests/conftest.py`

---

## 2026-12-12: 实例级 AGENTS.md 走上下文注入，不是 workspace 文件

- **Status**：accepted（落地 [团队规范 AGENTS.md](design/agents-md.md) · `src/shepherd/context/agents_md.py`、`src/shepherd/paths.py`（`get_instance_agents_path` / `get_profile_agents_path` / `get_project_agents_path`）、`src/shepherd/context/builder.py::build(agents_md=...)`、`src/shepherd/gateway/core.py::ContextAssembler.assemble`）
- **Context**：一个实例里多个智能体必须遵守同一套团队规范，但这套规范既不是单个人格（写进每份 `SOUL.md` ⇒ N 份拷贝、改一次改 N 处、必然漂移），也不是单个项目的约定。备选方案有三个：(a) **放在实例的 workspace 目录**，让所有智能体从同一个工作区读 —— 但智能体的工作区是**各自**的执行环境（代码/产物/临时文件，生命周期跟任务），"实例工作区"在框架里并不存在，要造它就得先给实例一层"共享执行目录"，把身份层的东西塞进执行层；(b) **放进每个 profile 的 `SOUL.md`**（拷贝方案，漂移不可避免，且 SOUL 是人格不是团队规范）；(c) **放进项目目录**（项目是业务域，团队规范跨项目，作用域对不上）。
- **Decision**：文件放在实例数据目录（`$SHEPHERD_HOME/AGENTS.md`、`profiles/<id>/AGENTS.md`、`projects/<id>/AGENTS.md`），由**上下文构建器**在每次 `build()` 时现读并注入到身份层：
  1. **顺序 = 优先级**：instance → profile → project（由宽到窄），注入文案明写「越靠后越具体，冲突时以靠后者为准」，不另设权重表。
  2. **注入位置是身份层**（边界规则之后、Zone 1→2 分隔之前），与 `SOUL.md` 同级；不覆盖 SOUL、不改 `output_rules`，空串时**一个字节都不加**。
  3. **不缓存**：每轮现读，文件改动下一轮生效（用户明确要求"规范改了立刻生效"），代价是几次 `open()`。
  4. **失败跳过、绝不降级**：缺失 / 非普通文件 / 读失败 ⇒ 跳过该份并继续；加载异常在加载器内吞掉，`assemble` 再兜一层，绝不因此走 fallback 上下文。
  5. **不创建任何目录或文件**，也**不引入实例 workspace 概念**：`paths` 只返回路径，有没有这份文件由管理员决定。只认大写 `AGENTS.md`，不做小写兜底（小写同名文件常是私有笔记）。
  6. **大小受控**：单文件 64 KiB、总量 128 KiB，超出截断并写明原文字节数；一份都没进来的在末尾列名。
- **Consequences**：改团队规范不再需要改 N 份 SOUL，也不再需要重启网关；没有文件时上下文与引入前**逐字一致**（零迁移）。代价与限制：每轮多几次文件读（页缓存命中，可忽略）；`AGENTS.md` 与 `SOUL.md` 同级可信，写它等于改所有智能体的行为基线 ⇒ 需要管理员级权限；项目级注入要等 `project.yaml` 一起接线（加载器已支持 `project_id` 参数，网关侧本卡只传 profile）；不做 diff/版本化，历史交给实例目录自身的 git/备份策略。
- **相关**：[design/agents-md.md](design/agents-md.md)、[design/configuration.md](design/configuration.md)（路径解析）、`src/shepherd/context/agents_md.py`、`src/shepherd/paths.py`、`src/shepherd/context/builder.py`、`src/shepherd/gateway/core.py`、`tests/test_context_agents_md.py`、`tests/test_context_intelligence.py`、`tests/test_gateway_core.py`

---

## 2026-12-12: 项目显示名与稳定键分离 —— `name` 永不改，`display_name` 只管展示

- **Status**：accepted（落地 [术语表](design/glossary.md)「项目名与稳定键（name / display_name）」· `src/shepherd/flow/db.py`、`src/shepherd/flow/projects.py`、`src/shepherd/flow/commands.py::set_project_display_name`、`src/shepherd/api/app.py::_set_project_display_name`、`src/shepherd/cli.py::_handle_project_rename`、`src/shepherd/migrations/042_project_display_name.sql`）
- **Context**：`projects.name` 同时承担两件事：**引用键**（`story(action='create', ..., project="shepherd")` 按名引用，`idx_prj_name` 全局唯一）和**界面上显示的名字**。于是「把项目改个叫法」变成一个两难：让 `name` 可改 ⇒ 所有按名引用的历史（Story 创建时写的项目名、工具调用、人脑里的记忆锚点）在改名瞬间指向了另一个东西；不让改 ⇒ 命名错误（打错字、团队更名、想用中文简称）永远修不掉。备选还有两个：(a) 加一张 `project_aliases` 别名表（谁是权威名 / 别名能否重复 / 按别名能否引用，三个问题都必须回答，且必然分叉出第二套引用语义）；(b) 只加一个只读的「备注」字段，不提供修改入口（等于把问题留给下一个人）。
- **Decision**：拆成**两列**，一条写路径：
  1. **`name` 是稳定引用键，永不改**。命令层 / API / CLI **都不提供**改它的入口：`set_project_display_name` 没有 `name` 形参；API 的 `POST /v1/projects/{projectId}/rename` 收到 `name` ⇒ **422** `invalid_argument` + `details.reason=name_immutable` + `details.use=display_name`（**不是** 400 `unknown_body_field` —— 那是「字段写错了」，而这里调用方的意图是对的，错的是「这个键不能改」）；CLI 的 `project rename --name` 在**解析期**就报未知参数，并让 argparse 打出带 `--display-name` 的 usage。数据层 `update_project(name=...)` 保留给框架内部/历史调用方，但文档明确「不是对外入口」。
  2. **`display_name` 只管展示**：可变、**不唯一**（无唯一索引）、**不参与查找/路由**（`get_project` / `<id|name>` 解析仍只查 `name`），长度 ≤ 80（strip 后），空串 = **清除**（显示回落 `name`）。写入**只有一条路**：命令层 `set_project_display_name`（`project:update` = owner；#110 起为 maintainer，幂等 + `project.display_name_changed` 事件带 `old_display_name` / `new_display_name` / `actor` / `reason`）。数据层 `update_project` **不**碰这一列 —— 两条写路径会让「谁改的、什么时候改的」出现两个口径。
  3. **老库不回填**：补列默认空串只保证「列在」；显示侧回落 `name`（`Project.label` 是唯一回落口径）。空串不写回 `name` 的拷贝 —— 「从没设过」与「设成和 name 一样」必须可区分。
  4. **保留全部既有锚点**：project id / `project_key` / Issue 编号 / 成员 / 路径 / 历史一字不动（改名只写一列）。
- **Consequences**：`GET /v1/projects`、`PATCH /v1/projects/{projectId}` 与新增的 `POST …/rename` 都多一个 `display_name` 键，旧客户端忽略即可（向后兼容）；`project list` / `show` 改为**优先显示** `display_name` 并单列稳定键 `name`（依赖旧输出格式的脚本需要注意多出来的那一行）。已知限制：显示名不唯一 ⇒ 不能靠它定位项目（这是**设计**，不是缺陷 —— 定位一律用 id / `name`）；显示名不表达权限或编号语义，改它不会触发任何迁移；`name` 永久不可改意味着「项目名打错字」只能用显示名覆盖显示，数据库里的引用键仍是原来那个拼写（本卡选择「引用稳定 > 拼写好看」）。
- **相关**：[design/glossary.md](design/glossary.md)（项目名与稳定键 / 身份与编号）、[contracts/api-v1.yaml](contracts/api-v1.yaml)（`Project.display_name`、`ProjectDisplayNameInput`、`ProjectRenameResult`、`POST /v1/projects/{projectId}/rename`）、`src/shepherd/flow/db.py`、`src/shepherd/flow/projects.py`、`src/shepherd/flow/commands.py`、`src/shepherd/api/app.py`、`src/shepherd/api/errors.py::project_name_immutable`、`src/shepherd/api/reads.py`、`src/shepherd/cli.py`、`src/shepherd/migrations/042_project_display_name.sql`、`tests/test_project_display_name.py`

---

## 2026-12-12: 管理型项目允许没有工作区 —— 用显式 `workspace_mode`，不从「缺 path」推断

- **Status**：accepted（落地 [术语表](design/glossary.md)「项目与工作区（workspace_mode）」· `src/shepherd/flow/projects.py`、`src/shepherd/flow/db.py::_migrate_project_workspace_mode`、`src/shepherd/migrations/041_project_workspace_mode.sql`、`src/shepherd/cli.py::_handle_project`、`src/shepherd/tools/project_tool.py`、`src/shepherd/api/reads.py::_project_row`）
- **Context**：建项目此前**必须**给绝对路径（「不建空项目」），于是「计划 / 文档 / 讨论」这类没有代码仓库的项目只有两条烂路：编一个假路径（把假事实写进 `project_paths`，搜索类工具随后在不存在/错的目录上工作），或者根本建不出来（业务范围无法声明、Story 无处可绑）。要让它们合法，看起来最省事的是**把「有没有路径」当判据**：`paths=[]` 就当管理型项目（建项目不必给路径、读面看到空路径就当没有工程）。备选还有两个：(a) 建一张独立的 `management_projects` 表（两个项目概念、两套读口，绑定/权限/编号全要分叉）；(b) 保留必填路径、允许 `/dev/null` 之类占位（假事实入库，且删路径时会静默改变语义）。
- **Decision**：加一列 `projects.workspace_mode`（`integrated` 默认 / `none`），**语义只由这一列表达**：
  1. **不靠「缺 path」推断**。读面只如实返回 `workspace_mode`，`paths=[]` 不是异常也不是推导输入；一条 `integrated` 项目把路径删光之后**仍是** `integrated`（它在等新路径）。这样「一次误删路径」不会静默把项目改造成另一类。
  2. **两个方向都不自动，只有一个例外**：`none` 项目**第一次** `add_path()` 在同一事务里把 mode 翻成 `integrated`（并让该路径成为 `primary`）—— 这是「先有 primary 才能加 secondary」的机械结论，不猜意图；对 `none` 项目显式要 `secondary` 直接报错。反向（删路径 ⇒ 转回 `none`）不做，那是显式动作。
  3. **入口按 mode 分流、两个方向都硬报错**：`integrated` 无路径 ⇒ 原错误 + 提示可用 `--workspace-mode none`；`none` 给路径 ⇒ `workspace_mode_conflict`（工具）/ 参数非法（CLI），**不**静默忽略、**不**自动转模式。工具的 `paths` 因此从 schema 级 `required` 里拿掉（必填判据改在 handler 里按 mode 分流）。
  4. **老库按事实回填一次**：补列默认 `integrated` 只保证「列在」，事实由 `migrations/041` 与运行时 `_migrate_project_workspace_mode` 写入（有 `project_paths` 行 = `integrated`，一条都没有 = `none`），用 `schema_flags` 标记**只跑一次** —— 不在每次读写时按「今天有没有路径」重算，否则删光路径会被静默改写。
- **Consequences**：CLI / 工具的**文案与退出码**变了（`integrated` 缺路径的报错多了「可用 none」的出路；`--path` 从必填变成按 mode 必填），依赖旧文案的脚本/提示词需要同步；`project list` / `show` / `GET /v1/projects` / `project_list` 都多了 `workspace_mode`，旧客户端忽略新键即可（向后兼容）。已知限制：`none` 只是**数据层语义**，哪些工具在管理型项目上该怎么退化（例如搜索类工具没有路径可搜时是提示还是空结果）由各自的 P-Tools 行为决定，本列不替它们下判断；`none` 与 `solo`/`team`（`operating_mode`）是两个正交维度，不互相推导。
- **相关**：[design/glossary.md](design/glossary.md)、[contracts/api-v1.yaml](contracts/api-v1.yaml)（`Project.workspace_mode`）、`src/shepherd/flow/projects.py`、`src/shepherd/flow/db.py`、`src/shepherd/migrations/041_project_workspace_mode.sql`、`src/shepherd/cli.py`、`src/shepherd/tools/project_tool.py`、`src/shepherd/api/reads.py`、`tests/test_project_workspace_mode.py`

---

## 2026-12-12: 归属 gate 的 legacy 过渡与 revision 语义

- **Status**：accepted（落地 [智能体归属绑定](design/agent-ownership.md) §八 · `src/shepherd/flow/subjects.py::_check_ownership`、`src/shepherd/flow/credentials.py::mint_key`、`src/shepherd/identity_ownership.py`、`src/shepherd/cli.py::_handle_ownership`）
- **Context**：#28 把「这个智能体归谁」从凭据属性（`agent_keys.owner_uid`，谁铸的钥匙）搬成独立关系表（`agent_ownership` + revision 版本线）。上线即撞上存量数据：`agent_keys.authz_revision` 是本轮新加的列，此前签发的凭据全是 `0`，而一旦主体有了 active 绑定（revision ≥ 1），它们与绑定「版本不相等」⇒ 按新 gate 一律 `authz_stale`。同一时刻还有第二个问题：撤销绑定时要不要顺手把该 agent 的过期凭据批量吊销。两条都有看起来更「干净」的备选：(a) 迁移时按现有 owner 回填 revision=1；(b) 撤销时 `UPDATE agent_keys SET status='revoked'` 批量吊销。
- **Decision**：
  1. **`authz_revision == 0` 且凭据 `owner_uid` 非空 = legacy 放行**（标记 `legacy_unbound`，每 uid 每小时一条 warning），**不回填、不猜测**旧值；主体一旦建立绑定，同一把凭据立刻判 `authz_stale`。理由：回填等于替历史签发行为「背书」——那把 key 到底是谁同意的，库里没有答案，猜一个 revision 就是把自述又写回数据层。legacy 放行是**升级当天的缓冲垫**，不是可复用的长期豁免。
  2. **撤销只 `revision += 1`，不批量吊销 key**。理由：凭据的作用是「证明主体是谁」，绑定的作用才是「它归谁」；把两者混在撤销里会让「换绑后重新铸造」变成隐式行为，也销毁了「旧 key 在哪台机器上、什么时候被拒」的审计线索。`revision` 只增不减，旧 key 下一次请求自然 `authz_stale` —— 判定留在请求时，可解释。
- **Consequences**：升级当天不会整片 403，但**存量集群会在主体建立绑定后陆续看到 `authz_stale`**（一次性的、可预期的迁移噪声）；`shepherd ownership reconcile` 因此是**只读**盘点（按 uid 聚合 `authz_revision=0` / `owner_uid=''` 的 active 凭据，只给建议命令），绝不自动 reconcile 写库 —— 建立绑定是人的动作。代价还有两条已知限制：legacy 放行的 warning 是按 uid 限流的，多实例部署下每小时最多 N 条（不做跨进程去重）；撤销后的在途调用不中断，下一次调用才按新 revision 判定。
- **相关**：[design/agent-ownership.md](design/agent-ownership.md) §六（运维 CLI 与 bootstrap）/ §八（运行时判定与存量 reconcile）、`src/shepherd/flow/subjects.py`、`src/shepherd/flow/credentials.py`、`src/shepherd/identity_ownership.py`、`src/shepherd/cli.py`、`tests/test_subjects_ownership_gate.py`、`tests/test_cli_ownership.py`

---

## 2026-12-11: 空环境变量按「未设置」处理 —— 工作区锚点不再静默落到进程 CWD

- **Status**：accepted
- **Context**：`SHEPHERD_WORKSPACE` 在老实例里被骨架写成 `SHEPHERD_WORKSPACE=`（存在且为空）。`paths.get_workspace_path()` 与 read_file / write_file / terminal 各自复制了一份 `os.environ.get(k, default)`，而 `get(k, default)` 对空串返回空串 ⇒ `Path("") == Path(".")` ⇒ 工作区锚点变成进程 CWD（systemd unit 的 `WorkingDirectory=`，即框架 checkout）。文件写进源码树、升级时被 `git clean` 删掉，全程无报错。备选方案：只改渲染器（不写空行）、只改读取端、两者都改。
- **Decision**：两层都改。读取端统一走 `paths.get_workspace_path()`，空串 / 纯空白按未设置处理，默认 `$SHEPHERD_HOME/workspaces/<profile>`；三个工具删掉各自复制的解析逻辑。渲染器新增 `KeySpec.comment_only`，`SHEPHERD_WORKSPACE` 只写 `# SHEPHERD_WORKSPACE=` 注释占位，不写生效空行；`plan()` 把已存在的注释占位视为已补齐，保持幂等。
- **Consequences**：工具在空 env 下的默认落点从 `/tmp/shepherd_ws` 变为 `$SHEPHERD_HOME/workspaces/<profile>`；依赖 `/tmp` 落点的脚本需改。其余可选键仍写生效空行（它们的消费者已把空值当未设置），避免改变 `env_skeleton` 的「新键可见性」语义。
- **相关**：[configuration.md](design/configuration.md) §路径解析 / §7.1、`src/shepherd/paths.py`、`src/shepherd/deploy/env_skeleton.py`、`src/shepherd/tools/{read_file,write_file,terminal}.py`

---

## 2026-12-10: 循环出口带上类型 —— 只有 `completed` 才是完成，预算与中断走信封

- **Status**：accepted
- **Context**：轮次预算耗尽或用户 `/stop` 时，主循环把「最后一轮的中间叙述」当字符串交回，投递层无从判断这是结论还是残句，于是既把它当最终回复、又补了一个 ✅——用户看到「✅ 正在继续处理…」，活没干完却以为干完了（GitHub #17：一次 run 烧掉 160 次工具调用后撞墙）。同一处还有归因错误：预算耗尽被说成「模型返回空内容」，用户据此做的下一步（重发同一条消息）也是错的。另有一个并发陷阱：网页通道同进程跑多个 run，模块级 `last_exit_reason()` 会被后完成的那次覆盖，信封可能盖到别人的回复上。
- **Decision**：主循环返回结构化 `RunOutcome`（正文 + `exit_reason` + `tool_counts` + `remaining`），投递层按 `exit_reason` 分流：只有 `completed` 加 ✅，`max_turns_exhausted` / `interrupted` / `empty_content` / `tool_loop_repeated` 走 ⏸/⏹ 或病因文案。配套三件事：轮次默认抬到 **120**（校验硬上限 200）、新增 `runtime.closeout_turns`（默认 1，最后 N 轮**省略 `tools` 字段**逼模型说话）、空回复收敛到单一真源 `empty_reply_text()`（删除重复的 `commands.empty_response`）。真实路径只读返回值或 `ContextVar`，模块级全局量仅作旧签名兼容通道。
- **Consequences**：假回执消失；异常出口交回的是**可解释的进度**（含工具事实与续跑提示）。代价：出口枚举成为契约，新增收手方式必须同时在投递层定义行为（否则会退化成「未知出口」）；`closeout_turns` 与 `max_turns` 的关系需要校验（`reserve >= max_turns` 等于整轮不给工具，属配置错误）；预算抬高后单 run 成本上限相应变大，靠 70% 可观测提示 + audit 兜住。
- **相关**：[核心循环](design/core-loop.md) §十一、`src/shepherd/core/loop.py`、`src/shepherd/gateway/core.py`

## 2026-12-10: 共享记忆写入层的四件事：启动绑定 / 两源两游标 / 收件人过滤 / 失败不许记成成功

- **Status**：accepted（落地 [会话与记忆](design/session-and-memory.md) §4.7.1 与 [工具系统](design/tool-system.md) §4.3 · `src/shepherd/tools/write_signal.py`、`src/shepherd/memory/cursor.py`、`src/shepherd/context/builder.py`、`src/shepherd/tools/registry.py`）
- **Context**：外部反馈 #15 报「`write_signal` 共享记忆层从未通电」，逐条核验全部成立，且比报告更严重。五个结构性缺陷：①`write_signal` 的后端是模块级注入槽，`src/` 内**零调用** ⇒ 生产路径必然返回 `Error: backend not initialized`；②该错误**被记成 `success=True`**（`ToolCallRecord.success` 只认 handler 抛异常，而工具契约是返回字符串，全仓 33 处 `return "Error/❌"` 全部漏判），连带污染审计、本轮工具摘要与 `PostLoopGuard`，与 #17「假 ✅」同病；③legacy 读路径（`memories(layer='shared')`）没有收件人过滤 ⇒ A 写给 B 的定向信号进 C 的完整上下文（隔离边界破损）；④读游标只认 `created_at`，秒级精度下「同一秒后写入」的行被永久跳过，且 legacy 行根本没有 `created_at` 字段 ⇒ 游标停在 1970、前 20 条每轮重复注入、第 21 条以后永不可达；⑤去重键缺 `scope` ⇒ 同一句话发给两个目标时第二条被判重复，B 的 `shared_memories` 永远没有对应行而工具仍报「成功」。备选：(a) 只补一行 `set_backend` 就关闭 → 否决：只让写入不报错，隔离/游标/去重四个缺陷全在；(b) 直接做「`shared_memories` 单一真源、删除 legacy 读路径」的大迁移 → 不在热修范围内，且会与 #17/#18 的在途分支大面积冲突；(c) 热修四条 + 明确标注结构性终局 → 采纳。
- **Decision**：
  1. **启动绑定 + 失败快**：`write_signal.set_backend()` 变成**校验型**（后端必须实现 `write_signal()`、profile 非空，否则抛 `WriteSignalNotBound`），并在**每条真实装配路径**（飞书 `gateway/run_feishu.py`、网页 `plugins/platforms/web/runner.py`）启动段调用，紧接着 `require_bound()` —— 谁删了绑定，进程在**启动时**就炸，不留到第一次工具调用。模块级全局成立的前提（单 profile 一进程；网页是单 profile 但进程内并发跑轮次）写进代码注释，多 profile 同进程时要换成 per-run 上下文。
  2. **`success` 覆盖三种失败出口**：异常（原有）+ 返回值自述失败（首行 `Error:` / `Error ` / `❌`）+ `terminal` 非零退出（末行 `[exit code: N]`）。只认首/末行以免误伤正文；**已知取舍**：命令输出首行就是 `Error: …` 时会保守判失败（宁可把成功标成失败，不能反过来）。终局是结构化 `ToolResult(ok, content, error)`，已写进文档。
  3. **收件人过滤**：legacy 查询补 `(target_agent IS NULL OR target_agent = ?)`。
  4. **两源两游标 + keyset**：`shared_memories` 用 `<profile>`、`memories(layer='shared')` 用 `<profile>|legacy`，各自在自己的时间基准里比较（前者 UTC、后者本地时间）；游标是 `(last_read_at, last_read_id)` 两元组，查询用 `created_at > ? OR (created_at = ? AND seq > ?)`，`ORDER BY created_at, seq` 与之同序。**排序键取行序号而非公开 id**：`shared_memories.id` 是随机 uuid，用它当同秒排序键会漏掉「后插入但 uuid 更小」的行，故 v1.2 侧用 `rowid`（`SharedMemory.seq`），legacy 侧用 `AUTOINCREMENT` 的 `id`。`advance()` 拒绝倒退（慢读者不得让已投递行再投一次）；`update(ts)` 清空 id 半段。
  5. **去重键补 `scope`**：`scope + predicate + object + source_agent`，同目标重写仍幂等。
  6. **schema**：`memory_cursors.last_read_id` 由 `migrations/014`（新装契约）+ `UnreadCursor._ensure_keyset_column`（既有库幂等补列）双写；建表仍只有 014 一个写手（`tests/test_memory_db_first_start.py` 的守卫不变）。
- **Consequences**：①**行为变化**：装配不完整的进程起不来（这是刻意的——共享层没接好比起来更贵）；同一秒内的共享信号现在会被完整投递（此前会丢）；定向信号不再泄漏。②**已知限制**：字符串嗅探必然漏项（`terminal` 超时既不判成功也不判失败），且无法区分「工具自述失败」与「命令恰好打印 Error: 首行」；`shared_memories` 的 keyset 用 `rowid`，删掉最大行再插入时 SQLite 可能复用该 rowid（同秒窗口内的极小概率重复投递，方向是「多投一次」而非「丢」）。③**结构性终局未做**：`shared_memories` 单一真源、删除 legacy 读路径 —— 那会让本文第 3、4 条的一部分缺陷**结构性消失**，排在下一个 minor。
- **相关**：[会话与记忆](design/session-and-memory.md) §4.7 / §4.7.1 / §4.9、[工具系统](design/tool-system.md) §4.3；`src/shepherd/tools/write_signal.py`、`src/shepherd/memory/cursor.py`、`src/shepherd/memory/shared.py`、`src/shepherd/context/builder.py`、`src/shepherd/tools/registry.py`、`src/shepherd/gateway/run_feishu.py`、`src/shepherd/plugins/platforms/web/runner.py`、`src/shepherd/migrations/014_shared_memory_v12.sql`；`tests/test_shared_memory_isolation.py`、`tests/test_cursor_keyset.py`、`tests/test_tool_result_success.py`；复盘 [write_signal 假成功](postmortem/2026-10-05-write-signal-shared-memory-false-success.md)

## 2026-12-10: 人员预置用「邮箱邀请 + 首次可信登录认领」，邮箱是 claim 不是身份列

- **Status**：accepted（落地 [邮箱邀请与首次登录认领](design/email-invitations.md) · `src/shepherd/identity_invitations.py`、`src/shepherd/plugins/platforms/web/embed.py`）
- **Context**：接入方的项目里常常是「人还没登录过」。需要提前把这个人放进项目、分好角色，等他第一次用企业 IAM 登录时自动接上。备选：(a) 让管理员等到人先登录、拿到 uid 再授予 —— 否决：入职第一天没人能进项目，而且管理员得盯着；这一条就是最初的需求来源。(b) 用邮箱当身份主键 —— 否决：邮箱会改、会回收，同一个人在多个租户本来是两个身份，把邮箱写进 `identities` 会让「换租户 = 换人」这件事无法表达。(c) 发邀请邮件、点链接注册 —— 否决：接入方已有 IAM，多一套注册是重复造轮子，还会造出「未登录却可访问」的账号。(d) 预置一个「空账号」占位 —— 否决：任何未登录的账号都是可被抢注的风险面。
- **Decision**：
  1. **邮箱只是 claim**：绑定键 `(workbench:<tenant>, email, <email_norm>)`、`scope='tenant'`，同一邮箱在两个租户是两个 uid；`identities` 表不加邮箱列（D1）。
  2. **导入即铸 uid**，邀请行自带这个 uid；认领只绑 `sub`、不铸号，所以没有「并发首登铸两个号」的窗口（D2）。
  3. **认领是 saga 不是事务**：邀请行在身份库、成员在业务库，先在一个 `BEGIN IMMEDIATE` 里绑 `sub` + 置 `claimed`，提交后逐条 `authz.grant()`；失败留 `failed` / `needs_approval`，由 `project invite reconcile` 重放（授予是幂等 upsert）（D3）。
  4. **只信可信签发方断言的 verified email**：`email_verified` 只接受布尔 `true`；未验证就拒绝自动认领（`email_verification_required`），**不**为这个 `sub` 另铸号（否则一人两身份）（D4）。
  5. **角色天花板校验两次**（导入 + 认领）；`owner` 一律拒绝，必须走 `propose_grant` + 人类批准（D5）；绑定冲突不改绑（`identity_conflict`），账号合并只能人工做（D6）。
  6. **邀请 ≠ 授予**：未认领的人没有成员行，因此没有任何访问权。
- **Consequences**：老令牌（不带 `email` / `email_verified`）行为逐字不变，接入方可以分批升级门户；代价是「有邀请但令牌没带邮箱」时人会按老流程铸新号、邀请留在 `pending` —— 这是可接受的降级，不需要额外机制。跨库 saga 意味着崩溃后短暂出现「已认领、未授予」，靠 `reconcile` 收敛而不是追求假原子性。未做：发信、OIDC/JWKS 直连、provisioning HTTP API、账号合并、邀请即授予。
- **相关**：[邮箱邀请与首次登录认领](design/email-invitations.md) · [统一身份](design/unified-uid.md) §4.6 · [嵌入式对话](design/embed-chat.md) 令牌 claim · `src/shepherd/identity_invitations.py` · `src/shepherd/plugins/platforms/web/embed.py`

## 2026-12-10: 发布包的依赖契约 = 运行期闭包；doctor 判「能不能导入」而不是「cache 目录在不在」

- **Status**：accepted（落地 [内置运行时](design/bundled-runtime.md) §13、`scripts/install.sh` 的 A10/A11/A11b 与 `doctor --deps`、`tests/test_install_doctor_deps.py`）
- **Context**：#16 问「发布包到底承诺哪些依赖、装完怎么验证」。三处事实同时成立却互相矛盾：①`pyproject.toml` 的运行期依赖 7 个，`scripts/bundle/build.sh` 用 `uv export --no-dev --no-emit-project --frozen` 只投影运行期闭包；②`scripts/install.sh` 的 bundle 路径已全程 `uv pip install --offline`，缺清单 / 缺 cache / 漂移都硬失败；③`docs/design/bundled-runtime.md` 头部仍写「待评审（未实现）」，且 doctor 的 A10 **只查 `uv-cache` 目录是否存在**、不查依赖能否导入。于是「手工卸掉一个包 / 半途失败的安装」会得到一份**全绿的 doctor** 和一个起不来的实例。备选：(a) 把 pytest / ruff 打进发布包 —— 否决：体积与攻击面不划算，且违背锁定清单的 `--no-dev` 契约；(b) 安装期再联网校验 —— 否决：离线可装是本设计的**前提**；(c) 只改文档 —— 否决：判据缺口照旧，下次还会问同样的问题。
- **Decision**：
  1. **契约写成可执行的一条**：发布包只承诺运行期依赖闭包，由锁定清单唯一确定、随 bundle 的 `uv-cache/` 离线安装；dev 工具保持 optional（`uv sync --extra dev`），不进发行物。
  2. **doctor 增加导入级判据**：A11 逐个 `import` 7 个运行期顶层包（`BUNDLE_IMPORT_NAMES`，与发行名逐位对应），**任一失败 ⇒ FAIL** 并给可复制的修法；A11b 用 `uv pip check` 判元数据一致性，不通过仅 WARN；A10（cache 目录）保持 WARN —— cache 缺失只影响离线重装，不挡在跑的实例。
  3. **`install.sh doctor --deps`** 作为「装完 / 卸包 / 升级后」的收口视图，与全量 doctor **共用同一份判据实现**（两套判据必漂）；单独给 `--deps` 是用法错误（exit 2），绝不悄悄走安装流程。
  4. 安装期失败语义不变：`--offline` 硬失败（`EXIT_BUNDLE_OFFLINE`），刻意不静默联网。
- **Consequences**：「东西能不能跑」从「看日志猜」变成一条可离线复现的判据；文档状态与实现入口写在同一节，代码变了不改它就等于再次失真（用测试钉住调用点与导入名清单）。代价：doctor 多花一次子进程 import（毫秒级）；A11 依赖实例 venv 存在，不存在时如实 WARN「取不到」而不 FAIL（还没装的东西不算坏）。
- **相关**：[内置运行时](design/bundled-runtime.md) §13、`scripts/install.sh`（`doctor_deps_*` / `--deps`）、`tests/test_install_doctor_deps.py`、`tests/test_install_bundle.py`
---

## 2026-12-03: 操作者身份 = profile 声称 + cgroup 证明；非管理员不得自改配置、不得自重启

- **Status**：accepted（落地 [配置与实例管理](design/configuration.md) §2.2「restart 权限」与 §2.4「权限边界」· `src/shepherd/profile_cli/operator.py`）
- **Context**：一次常规运维（给另一个实例关掉压缩）被权限闸拦了两次 —— 跨 profile 写入要求 `--allow-other --reason` **且**必须「人类在终端（TTY）」，而执行者是无人值守的进程，TTY 这条永远不满足。最后的绕法是**手改 YAML**，于是那次修改**没有进 `audit.db`**：闸挡住了正路，把人逼到了无痕的旁路。追查发现三个结构问题：①判据只认「你是谁」（环境变量），不认「你是什么角色」（`profile.yaml` 的 `role`），也不看进程实际属于哪个单元；②跨 profile 必 TTY ⇒ 平台管理员（无 TTY 的进程）永远改不了别人，而人类在终端本来就不需要这套 CLI；③`restart` 只挡自重启，**跨 profile 重启完全无闸** —— 任何一只普通羊都能重启另一只的网关。备选：(a) 只把 TTY 要求删掉 —— 否决：那等于「任何羊都能改别人」，闸形同虚设；(b) 相信 `$SHEPHERD_PROFILE` + `role` —— 否决：任何进程 `export SHEPHERD_PROFILE=<管理员>` 就能冒充管理员，等于没有闸；(c) 角色 + `$SHEPHERD_PROFILE` 声称 与 `/proc/self/cgroup` 证明的实际单元一致 —— 采纳：成本极低（读一个文件），挡掉最低成本的冒充。
- **Decision**：
  1. **身份 = 声称 + 证明**：`role: platform-admin`（profile.yaml 显式声明）**且** `$SHEPHERD_PROFILE` 声称的身份与 `/proc/self/cgroup` 末段单元名一致（∈ `resolve_unit_candidates()` 候选表，规范名与历史 `-gateway` 形态都认）。任一步失败 ⇒ fail-closed，按 `agent` 对待并打印**具体原因**（读不到 cgroup / 单元不符 / role 读不到）；容器等无法证明的环境要说「本环境无法证明身份」，不静默降级。
  2. **四档矩阵**：`human`（无 `SHEPHERD_PROFILE` + TTY）四路径全放行；`admin` 改/重启自己放行，跨 profile 需 `--allow-other --reason`（**不再要 TTY**）并写 `audit.db`；`agent`（其余已声明身份，含 `skill-admin`）改自己 / 改别人 / 重启任何人**一律拒绝**并提示交给管理员；`anonymous` 一律拒绝。`skill-admin` **不**给跨 profile 权力（要走显式白名单，不按 role 前缀匹配）。
  3. **单一判据**：新模块 `profile_cli/operator.py` 提供 `resolve_operator()` + `judge()`，`set` 与 `restart` 共用，禁止两处各写一套。
  4. **审计**：`self_guard_events` 新增 `unit` 列（老库自动补列），管理员每次跨 profile 写入 / 重启记 `operator` / `role` / `unit` / `target` / `keys` / `reason` / `ts`。
  5. **退出码**沿用 `0` 成功 / `2` 配置或权限拒绝 / `3` 身份无法确定（含目标 profile 不存在）。`--allow-self` 删除：自重启闸已被角色闸取代，留一个永远不起作用的开关只会误导。
- **Consequences**：①**行为变化**：普通实例不能再自己调自己的参数，也不能自重启 —— 要改找管理员或人类。这是刻意的：自改会把「谁改的」从管理员变成被改者，且自重启会挟断正在回答的那一回合。②**已知限制**：不在任何 shepherd 单元里跑的调用（kanban worker 的 scope、容器、本地 shell）证不出身份 ⇒ 一律按 agent 处理，改配置必须转给管理员。这不是 bug，是「证不出来就不承认」。③护栏性质不变：同 UID 下能改写自身 cgroup 视角的进程仍可绕过，`role` + cgroup 都是同一台机器上的自证，不是凭据学鉴权。④`audit.db` 的 `unit` 列对历史行为空串（老库补列），查询时不要把它当「一定填过」。
- **相关**：[配置与实例管理](design/configuration.md) §2.2 / §2.4；`src/shepherd/profile_cli/operator.py`、`set.py`、`restart.py`；`src/shepherd/deploy/service_unit.py`（候选表）、`src/shepherd/security/self_guard.py`（审计列）；`tests/test_profile_operator.py`、`tests/test_profile_set.py`、`tests/test_profile_restart.py`

## 2026-12-03: 单元名由角色派生，产物必须等于生成器输出

- **Status**：accepted（落地 [配置与实例管理](design/configuration.md) §2.2 · `service_unit.py` · `scripts/install.sh` doctor D2/D5b/D5c）
- **Context**：生成器早就写明规则 —— `platform-admin` ⇒ `shepherd-listener.service`，其余 ⇒ `shepherd-<profile>.service`。但线上五个网关单元实际叫 `shepherd-<profile>-gateway.service`，**生成器从来没产出过这个名字**（历史手写产物，从未按生成器重生成）。后果是 `shepherd profile restart <p>` 拿规范名去 systemd 里找，除管理员外一律误报「单元不存在」。同一天还暴露了同一病根的另一面：`ExecStartPost` 用的是系统 `python3`（生成器默认已是 venv），一次重启直接把单元判 failed、主进程被杀、服务掉线 70 秒。两个事故的共同点是**验收只看代码、不看产物**。备选：(a) 把生成器模板改成 `-gateway` 去迁就线上 —— 否决：那会让真源迁就产物，且 `shepherd-listener` 变成更刺眼的例外（要么一起改名影响 56 处引用，要么留一条「管理员不带后缀」的怪规则）；(b) 只加 `Alias=` 零停机 —— 否决作为终态：两个名字永久并存，`list-unit-files` 里仍是历史形态，「规范」只完成一半（保留为可选折中）；(c) 派生返回候选表 + systemctl 探测 —— 采纳：既承认线上形态，又不靠猜。
- **Decision**：① 名字**只由 role 派生一次**，候选表 = 规范名在前、历史 `-gateway` 其次，`list-unit-files` 探测命中即用，全不命中才报错并列出探测过的名字；② 五个线上单元**改名为规范形态**（逐只、drop-in 目录先行），`shepherd-listener.service` 作为 platform-admin 的唯一例外保留；③ doctor 新增 **D5c**：逐 profile 比对「生成器应产出的单元名 + 解释器」与「线上实际名 + `ExecStartPost` 解释器」，不一致只 WARN（不自动收敛），并给 `install --dry-run` 预览。
- **Consequences**：产物与生成器重新对齐，`restart` 回到单值语义；代价是五只各停机 10–15 秒（迁移窗口内该身份收不到飞书消息），且**迁移顺序被锁死**：drop-in 目录必须先于 unit 文件改名，否则 `ExecStartPost` 退回系统解释器，重演 02:22 事故。兼容槽（`-gateway`）在候选表里**保留**，直到确认无站点仍用旧名 —— 它现在是「历史形态」，不是「规范」。**口径已统一（2026-12-03 同日）**：`audit` 把「没有单元」拆成 `not_deployed`（无单元、无就绪标记 ⇒ 模板 profile，不报警）与 `missing`（有就绪标记但单元没了 ⇒ 真缺口），doctor 的 D5c 以前者只做脚注、后者升级为 WARN —— 此前 audit 报 `missing`、doctor 报「未部署」的两套说法不再并存。
- **相关**：[配置与实例管理](design/configuration.md) · [`deploy/service_unit.py`](../src/shepherd/deploy/service_unit.py) · [`scripts/install.sh`](../scripts/install.sh) · 设计部《单元命名收敛方案（2026-12-03）》

---

## 2026-12-03: 窗口由模型解析，压缩三数分离（声明 / 生效 / 触发点）

- **Status**：accepted（落地 [配置与实例管理](design/configuration.md) §2.3；决策 D8/D9）
- **Context**：压缩四键 `context.compression.*` 在 Phase 1 是**零消费者** —— 压缩恒开、阈值读的是旧键 `model.compress_threshold`，`target_ratio` / `protect_last_n` 只存在于构造参数默认值里。窗口则相反：它被写成全局默认（历史 `128000` → `131072`），等于用一只智能体的窗口套所有智能体。此外触发点用 `int(threshold × context_limit)`，**没扣输出预算**；小窗口（128K）按 0.5 触发意味着半窗就压缩；`enabled: false` 一旦被当作「换个阈值」就会静默改变语义。备选：(a) 保留全局默认窗口、只把 128000 改成更大的数 —— 否决：换模型仍然沉默地错，只是错得晚一点；(b) `enabled: false` 实现成「阈值设为 1.0」—— 否决：那仍然会压缩，只是压得晚，与「关」是两件事；(c) 未知模型直接报 error —— 否决：名单必然补不全，硬报错只会让人绕过校验；(d) 迁移脚本顺手把 `context_length` 换成新默认 —— 否决：窗口是部署者的决定，脚本替他做决定就是替部署事故埋单；(e) 三处（网关 / 网页端 / CLI）各自解析窗口 —— 否决：这是本仓反复出现的「双份真相」病。
- **Decision**：
  1. **窗口只有一个算子**（`src/shepherd/context/window.py::resolve_context_window`）：显式声明 → `model_catalog.context_window` → 内置族表（**最长前缀**）→ `256_000` + 一次性告警（按 `model+provider` 去重）。解析结果带来源（`explicit|catalog|family|fallback`），网关 / 网页端 / CLI / `get` / `doctor` 全部引用它。
  2. **有效阈值 raise-only**：窗口 `< 512_000` 时 `effective = max(threshold, 0.75)`；触发点 = `(context_length − max_tokens) × effective`，下限 `64_000`，下限绑定时封顶 `85%`。声明值与生效值**分开建模**，两者都能查。
  3. **压缩四键成为唯一真源**：`enabled: false` = 完全不压缩；`target_ratio` / `protect_last_n` 接进 `ContextCompressor`；`enabled: false` 与调参键并存 ⇒ `COMPRESSION_CONFLICT`（warning），运行时**保守保持开**等人拍。
  4. **旧键只读别名**：`model.compress_threshold` 降为 `writable_by = none`，仅在新键未被显式声明时回看；`validate` 报 `DEPRECATED_KEY`；`scripts/migrate-config-v2.py` 做同值搬迁（文本级最小 diff + 备份 + 冲突跳过 + 不动 `context_length`）。
  5. **L0 的 `null` 进 origin 账**：`model.context_length` 的默认 `None` 是**基值**（「未声明」），必须记进来源链 —— 否则 L3/L4 覆盖它时 `shadowed` 答不出「压掉了谁」。覆盖层（L1–L4）的 `null` 仍然不记（合并时它不生效）。
- **Consequences**：①**行为变化**：小窗口部署的声明阈值 0.5 实际按 0.75 触发（压缩更晚、摘要调用更少）；触发点也比旧算法略早（扣了 `max_tokens`），`524288` 窗口从 262,144 变为 260,096。②`TokenBudget(context_limit=…)` 由「有默认值」改为**必填** —— 破坏性 API 变化，已记 CHANGELOG；构造时缺窗口会直接 `TypeError`，而不是悄悄用 128K。③未知模型的兜底 `256_000` 会成为压缩基准，`validate` 每份配置报一条 warning —— 这是刻意的：宁可吵一次，也不要沉默地用错数。④族表只是「猜」，来源如实标 `family`，不伪装成厂商核验值。⑤`model.context_length_verified: true` 能把告警降为 info，但 `get` 会写明「人工声明」——压得掉提醒，压不掉痕迹。
- **相关**：[配置与实例管理](design/configuration.md) §2.3、[配置事实表](design/configuration-facts.md)；`src/shepherd/context/window.py`、`src/shepherd/context/budget.py`、`src/shepherd/providers/model_catalog.py`、`src/shepherd/config_validator.py`、`scripts/migrate-config-v2.py`；`tests/test_context_window.py`、`tests/test_migrate_config_v2.py`

## 2026-12-02: 配置写面以 L3 原始文件为唯一真源（`set` 最小 diff · 三档护栏 · `restart` 就绪判据）

- **Status**：superseded by 2026-12-03「操作者身份 = profile 声称 + cgroup 证明；非管理员不得自改配置、不得自重启」（权限部分：TTY 与「谁能改谁」已被四档矩阵取代；写入面 / 最小 diff / 就绪判据仍有效）（落地 [配置与实例管理](design/configuration.md) §2.2「生效语义」与 §2.4「权限边界」）
- **Context**：读面（同日 ADR）回答了「现在是什么」，但**改**仍只有手工编辑一条路。四个缺口：①手改 `profile.yaml` 无法保证「写前校验」，一次笔误就能让网关起不来，而错误要到重启时才暴露；②整篇 `yaml.safe_dump` 重写会吞掉注释、重排键序，改一个数字产出一份几百行 diff —— 评审看不出改了什么，回滚也回不干净；③「改完要不要重启」只能靠试：同一个键在三个进程里的读取时机不同；④「重启完了」过去等同于 `systemctl is-active`，而进程活着 ≠ 平台连上了。备选：(a) 用 `ruamel.yaml` 保留注释整篇重写 —— 否决：引入新依赖且仍会重排/重引号，diff 仍不可逐字核对；(b) schema 里手写「哪些键不许 CLI 写」的黑名单 —— 否决：与 `writable_by` 形成第二份权限真相；(c) 就绪只看 `is-active` —— 否决：网关在 pending 阶段也会重写就绪标记，时间戳会变新，只看它会报「已就绪」；(d) `set` 顺手同步 registry —— 否决：登记是派生索引，那就等于又造一份真源。
- **Decision**：写入面只写 L3 原始 `profile.yaml`，且是**文本级区间替换**（`yaml.compose()` 的 `start_mark`/`end_mark`）；写前 `_deep_merge` 到合并视图跑 `validate_config`，error 不落盘；原子写（`flock` + 同目录 tmp + `fsync` + `os.replace`）与 `profile.yaml.bak.<ts>`（保留 10 份）；权限照 schema 的 `writable_by` 查表（`agent`/`human`/`none`），跨 profile 需 `--allow-other --reason` + TTY 并写 `audit.db`；未知键分「凭据 / 豁免命名空间 / 真未知」三类报文，凭据判据优先。`restart` 的单元名走 `resolve_unit_name()`，就绪 = `is-active` 且 `gateway.ready.json.updated_at > 重启时刻` 且 `ready: true`。
- **Consequences**：`set` 拒绝所有「边界不可靠」的 YAML 形态（anchor / alias / 多文档 / 多行标量 / 重复键 / 覆盖对象）—— 这些文件仍可手工编辑，命令**报错退出**而不猜。护栏不是鉴权：同 UID 下仍可绕过（有意越权拦不住），价值在「误触被挡、越权留痕」。`set` **不同步 registry**，改 `model.default` 后 `profile show` 会标 `PROFILE_METADATA_STALE` —— 这是刻意的：一份事实一个来源。`restart` 新增 `ready: true` 判据（比设计原文的「时间戳晚于重启时刻」更严），理由写进 `profile_cli/restart.py` 模块头。
- **相关**：[配置与实例管理](design/configuration.md) §2.2 / §2.4；`src/shepherd/profile_cli/set.py`、`yaml_edit.py`、`restart.py`；`tests/test_profile_set.py`、`tests/test_profile_restart.py`

## 2026-12-02: 配置读面以文件与扫描为准（`get` 契约 · list/show 让位文件系统）

- **Status**：accepted（落地 [配置与实例管理](design/configuration.md) §2.1「读面」）
- **Context**：事实模型（同日的另一条 ADR）解决了「四个问题有没有字段」，但**谁来回答、答案从哪来**仍是空的。三个具体缺口：①没有命令能回答「这个键现在生效的值、来自哪一层」—— 只能读代码 + 猜 + 重启试试；②`profile show/validate` 认 registry 为真，而 registry 与 `profiles/` 长期不同步（真实实例里 7 个有配置的 Profile 全部没有登记，唯一的登记是一条没有配置的 orphan），于是「查自己」查不到；③死键只能靠人记（`capabilities.toolsets` 的零消费者写在代码注释里，`context.compression.threshold` 被误当成已接线）。备选：(a) `get` 从 registry 解析身份 —— 否决：那正是 ② 的病根，把过期索引当真相；(b) `dead` 由 schema 手写标记 —— 否决：同一个事实有了第二份来源，且已经有错（`context.compression.threshold` 的 note 声称 run_feishu 在读它，实际读的是旧键 `model.compress_threshold`）；(c) 三个 profile 命令各读一半（show 读 registry、list 读 registry、get 读文件）—— 否决：同一条事实三种答案；(d) 「末段不存在就新建」继续留着 —— 否决：拼错的键名会变成永远没人读的死键。
- **Decision**：
  1. **身份真源 = `profiles/<id>/profile.yaml` 存在**。`get` 完全不读 registry；`list` 分三区（有配置 / 只有 `device_id` / registry orphan）；`show` 以 YAML 为身份字段，registry 只作派生元数据注解，不一致时打 `PROFILE_METADATA_STALE` 到 stderr（**一条事实，不造第二份真相**）。
  2. **`dead` / `refs` 由扫描得出**（`src/shepherd/config_consumers.py`：AST + 三个读入口 + 常量/包装函数/子树选择器识别），豁免命名空间与「块级变量键」读取的块**不判死**；展示层（`profile_cli/`）不算消费者 —— 否则每个键都会被自己判活。
  3. **`get` 契约固定**：人读一行 + `--json` 固定字段（含 `schema_version`）/ 前缀 ⇒ 子树 / `--all` 全量 + 末尾「未知键 / 死键」/ `--only-alive` 给脚本；退出码 `0/1/2/3`（命中 / 键不存在 / 配置读不了或校验失败 / profile 不存在）。
  4. **事实表是构建产物**：`scripts/gen-config-table.py` 生成 `docs/design/configuration-facts.md`，CI 以 `--check` 比对；不手改。
  5. **`registry sync` 本阶段只有 `--dry-run`**：打印「将插入 N 条 + orphan」不写盘；写入面随 `set` 接线。
- **Consequences**：四个问题第一次有命令可查、有字段可核；死键与未知键从「注释里的自述」变成「可复现的扫描结果」。代价：①扫描是**静态与保守**的 —— 变量键、跨模块常量只能记「动态读取」而不能给行号，宁可说「不能判死」也不谎报死键；②`dead` 依赖扫描器准确性，扫描器本身成为被测对象（`tests/test_config_consumers.py` 用合成样本钉住五种形态）；③`profile show` 的输出形态变了（字段来源改为 YAML），依赖旧 registry 字段的脚本会看到变化；④`registry sync` 的写入面缺席期间，登记仍会落后于文件 —— 但**落后不再影响任何读命令的正确性**，这正是本次决策的目的。
- **相关**：[配置与实例管理](design/configuration.md)（§2.1 事实模型 / 读面）、[配置事实表](design/configuration-facts.md)、`src/shepherd/config_consumers.py`、`src/shepherd/profile_cli/get.py`、`src/shepherd/profile_cli/facts.py`、`src/shepherd/profile_cli/filesystem.py`、`src/shepherd/profile_cli/registry_sync.py`、`scripts/gen-config-table.py`

## 2026-12-02: 配置事实模型与智能体写权限边界

- **Status**：accepted（落地 [配置与实例管理](design/configuration.md) §2.1–§2.4）
- **Context**：配置**能跑**，但回答不了四个问题：这个键现在生效的值是多少、来自哪一层、改了哪个进程什么时候生效、它到底有没有消费者。三处具体症状：①`SHEPHERD_OVERRIDE_*` 用单下划线切分路径，`MODEL_CONTEXT_LENGTH` 被切成 `model.context.length` 后静默丢弃，且路径不存在时也静默返回 —— 部署期覆盖**看起来配了、实际没生效**；②同一个「压缩阈值」有两个名字（`context.compression.threshold` 与 `model.compress_threshold`），其中一个零消费者，而消费方读的是另一个；③`profile show/validate` 依赖一张与文件系统不同步的注册表，真实实例查不到自己。备选：(a) 只补 `get`/`set` 两个命令 —— 否决：命令只是入口，回答不了「来源 / 生效 / 死键」，问题会原样搬到新命令里；(b) 在 schema 里人工登记每个键的消费点行号 —— 否决：行号必然漂移，漂移的事实表比没有更危险；(c) 把某个模型族的窗口写成全局默认 —— 否决：换模型即错，且错得没有声音；(d) 用 `set` 里的 if-else 黑名单表达写权限 —— 否决：权限口径散在代码里，无法被测试与文档引用。
- **Decision**：
  1. **默认值只有一份**（`DEFAULT_CONFIG`）。`CONFIG_SCHEMA` 只存「无法从代码推导」的元数据（类型 / 生效时机 / 可写角色 / 弃用别名），**不存值**，也不设兼容常量。
  2. **消费者不登记**，由 `scripts/gen-config-table.py` 扫描生成 `docs/design/configuration-facts.md`，CI 以 `git diff --exit-code` 比对。
  3. **读入口只有两个**（`load_config_value` / `load_feature_flag`）：对未声明路径 `raise`；裸 `.get()` 链视为违规。`live` 语义因此由读取形态保证，不靠人手声明。
  4. **生效四态** `startup | live | process | never`；`never` 用于死键。`restart` 的单元名取单一真源，默认拒绝自重启，就绪判据是「单元 active + 就绪文件时间戳晚于重启时刻」，不是 `active` 本身。
  5. **窗口是模型属性**：`model.context_length` 默认 `None`，解析顺序 显式 → 模型目录 → 内置族表 → `256_000` + 一次性告警；低于 `64_000` 或高于已知窗口一律 error。**有效阈值与声明阈值分开**：窗口 `< 512_000` 时有效阈值 `max(threshold, 0.75)`（只上调），触发点按 `(窗口 − max_tokens) × 有效阈值` 计。
  6. **写权限三档**（`agent` / `human` / `none`）写在 schema 里；凭据只许写 `*_env` 引用。
- **Consequences**：配置从「能跑」变成「可解释」—— 四个问题各自有命令与字段可查；死键与未知键第一次可被机器发现。代价：①`KeySpec` 需要人工维护两列（生效时机 / 可写角色），腐坏风险用「覆盖度测试 + 死键快照」兜，而不是靠自觉；②`TokenBudget(context_limit=…)` 由带默认改为必填（构造签名破坏，记 CHANGELOG）；③解析链引入一次「兜底 256K」的假设，对小窗口模型是偏大的值 —— 用一次性告警把它喊出来，不静默；④**三档写权限是护栏不是鉴权**：同 OS 用户下 CLI 拦不住有意越权，价值在「误触被挡、越权留痕」，真正的边界在单元环境文件权限、审批引擎与工具执行层。
- **相关**：[配置与实例管理](design/configuration.md)（§2.1 事实模型 / §2.2 生效语义 / §2.3 窗口与预算 / §2.4 权限边界）、`src/shepherd/config_loader.py`、`src/shepherd/config_schema.py`、`src/shepherd/config_validator.py`、`src/shepherd/providers/model_catalog.py`、`src/shepherd/context/budget.py`

## 2026-12-01: 需求生命周期通知改卡片；底部备注进意图层；去重靠进程内 LRU

- **Status**：accepted（落地 [ack-and-status](design/ack-and-status.md) §2.8.4）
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
- **相关**：[ack-and-status](design/ack-and-status.md) §2.8.4 ·
  [gateway](design/gateway.md)（出站分层）·
  `src/shepherd/message_form.py` · `src/shepherd/gateway/story_card.py` ·
  `src/shepherd/gateway/feishu_card.py` · `src/shepherd/gateway/run_feishu.py` ·
  `src/shepherd/gateway/status.py`

---

## 2026-12-01: 完成确认只有一个写入者；归档只收纳、提前归档要人类授权

- **Status**：accepted（落地 [工作项状态与角色](design/work-item-status-and-roles.md) §3.1 / §3.2 / §7 的 `resolved -> done` / `resolved -> reopen` 与归档守卫）；自动归档措辞已被 2026-12-23「验收通过只发完成提示，不自动归档」取代（归档只收纳、提前归档要人类授权仍有效）
- **Context**：`resolved -> done` 此前**没有任何代码路径**（`done` 的新写入为零，历史行只读），也正因为没有入口，谁都可以在下一张卡里各写一套「完成确认」；历史 `archived` 行则只有一句「不猜是 done 还是 closed」的约定，没有落地的留痕字段。归档路径当时只问旧发布门禁（`gate_policy` 空表 = 全部放行），智能体可以在工作项没做完时归档它 —— 归档虽不写 `done`，但「已收纳」在列表里与「已完成」难以区分，等于给未完成工作项换了个更像完成的壳。备选：① 让 API 层各自判（否决：判定会分裂成 N 份）；② 归档时顺手把 `status` 写成 `done` 再归档（否决：直接把未完成伪装成完成）；③ 把完成确认与归档守卫收进一个生命周期服务，所有入口都走它。
- **Decision**：新增 `flow/lifecycle_actions.py` 作为**唯一**生命周期写入口：`confirm_done`（`resolved -> done`，协作模式只认 `issues.verifier_uid` 且过 `authz.acceptance_independence` 的 owner 级独立性；个人模式/未快照行只认**人类** Issue owner，owner 不是人类即 `human_owner_required`）、`reopen_resolved`（必须给原因，落点 `in_progress`，`reopen_count + 1`，历史结论一行不改）、`archive_issue`（**不写** `done`，只记 `archived_from_status` / `archive_reason` / `archived_by`；`done` / `closed` 可自动归档，其它状态提前归档必须**人类授权**；原因可选，给了永久留痕）。命令层新增 `commands.verify`（`pass` / `reopen`）作为 HTTP 下一卡的唯一入口，`commands.archive` 改走该服务；智能体归档工具在授权卡批准后才带 `human_authorized=True`。`issues` 补两列（`archived_from_status` / `verification_evidence`），老库幂等补列，历史归档行读面标 `legacy_archived`，**不**静默算成 `done`。
- **Consequences**：`done` 只有一个写入者，源码级守卫（`tests/test_lifecycle_confirmation_and_archive.py` 的 AST 扫描）保证没有第二处 SQL 直写；归档不再可能把未完成工作项伪装成完成，代价是智能体对非终态工作项的归档会先走人类授权卡（无通道即拒绝）。`completion_policy` 为空的历史行按 `human_confirm` 保守处理 —— 宁可要人类确认，也不让智能体盖章。原因不是归档硬门槛（设计 §7 的 `reason_required` 只覆盖关闭/拒绝/打回），但 `archived_by` 永远有值（人类 uid 或 `framework`）。
- **相关**：[工作项状态与角色](design/work-item-status-and-roles.md)（§3.1 归档 / §3.2 迁移 / §7 错误码 / §8.1 增量列）、[生命周期与执行 Flow](design/lifecycle-and-execution-flow.md)、`src/shepherd/flow/lifecycle_actions.py`、`src/shepherd/flow/commands.py`、`src/shepherd/flow/db.py`、`src/shepherd/tools/issue_archive.py`、`tests/test_lifecycle_confirmation_and_archive.py`

## 2026-11-30: Hook 面的信任根是「受信任管理员属主」，不是「非 world-writable」

- **Status**：accepted
- **Context**：内核 Hook v1 只拒绝 world-writable。但 `$SHEPHERD_HOME` 实际是 `ubuntu:ubuntu 775`，注册表与脚本若由运行用户创建，智能体自己的 `write_file` / `terminal` 就能改写它们 —— 下一次 run 加载任意命令，这就是权限提升；group-writable 同理（同组用户）。备选：(a) 只补 `S_IWGRP` —— 否决：属主仍是智能体，它随时可以 `chmod`；(b) 要求整条祖先链 root-owned —— 否决：`$SHEPHERD_HOME` 在 `/home/<user>` 下，永远不满足；(c) 要求注册表、`hooks/`、`hooks/bin/`、`command[0]` 的 `st_uid` = 受信任管理员 uid（默认 `0`），同时拦截 group/world 写位，并用 `SHEPHERD_HOOKS_ADMIN_UID` 给非 root 部署留出口 —— 采纳。
- **Decision**：信任根是**属主**，权限位只是附加条件。目录也要查属主（属主能在自己目录里删/换文件，「文件是 root 的」不够）。`SHEPHERD_HOOKS_ADMIN_UID` **只从进程环境读**，绝不从 Profile 读 —— 否则智能体写 Profile 就能自封管理员。
- **Consequences**：既有非 `root:root` 的部署会**拒跑**（刻意的：宁可吵，不可静默无守卫）；`umask 002` 上要显式 `install -m` 才不会写出 0664。父目录仍可被运行用户改写 ⇒ 只能做**破坏性替换**（删/换 `hooks/`），替换后的注册表因属主不符被拒收，不会静默加载攻击者的命令；要消除该 DoS 需把 `hooks/` 放到运行用户不可写的位置。测试用 `os.stat` 伪装属主，不需要真 root。
- **相关**：[agent-hooks.md §2.1](design/agent-hooks.md)、[`src/shepherd/core/hooks.py`](../src/shepherd/core/hooks.py)、[`tests/test_shepherd_hooks.py`](../tests/test_shepherd_hooks.py)

## 2026-11-29: 完成守卫先判后签、写完再兑现；Task 完成态只有一个来源

- **Status**：accepted（修正上一条 ADR 的两处实现细节：守卫顺序、依赖检查的完成态判据）
- **Context**：上一条「旧 complete 收口到 resolved」落地后复审，发现两个当前测试未覆盖的边界。① `resolve_issue` 先 `release_gate()`（通过即签发一次性 `gate_token`）再 `require_resolution_ready()`；命令层 `_transaction` 捕获 `GateDecisionError` 后**正常返回**并 COMMIT，于是「完成被拒」这条路上 token 已被消费并提交 —— 库里出现一次没有对应完成的凭证。② `flow/gate.py::_dependency_unmet` 仍按 `t2.status != 'done'` 判定；036 起 Task 完成态是 `resolved`（`legacy_done` / 老 `done` 同算），于是「所有 Task 都 resolved、依赖满足」的 Issue 永久 `dependency_unmet`，两条完成入口都被锁死。备选：① 只把 `_consume_gate_token` 挪到写入之后；② 只把 `require_resolution_ready` 提到 `release_gate` 之前；③ 两者都做，并让依赖检查复用唯一状态集合。
- **Decision**：守卫按「不经判、不签凭证」排序 —— `require_resolution_ready` → `release_gate` → 写 `resolved` → 兑现 token；`_consume_gate_token` 不再吞异常，兑现失败抛 `GateTokenConsumeError`（刻意**不是** `CompletionError`：命令层会把它当业务拒绝正常返回并 COMMIT，正好留下「状态写了、凭证没兑现」的半成品），由调用方回滚，状态写入与凭证兑现同生共死。`_dependency_unmet` 改为复用 `phase_graph.TASK_COMPLETE_STATES` 过滤，不再手写第二套完成态枚举。
- **Consequences**：被拒的完成不签发、不留 token；通过的完成恰好兑现一次；`resolved` 依赖不再挡完成。代价：两类守卫同时不通过时，错误码优先报 `require_resolution_ready` 那一族（`tasks_not_resolved` / `integration_gate_*`）而非 `gate_blocked`；凭证兑现在写入之后，因此它是「写入 + 兑现」的最后一步，兑现不上整个事务回滚（调用方看到基础设施故障，而不是一次干净的业务拒绝）。
- **相关**：同日的「旧 complete 收口到 resolved，禁止旁路 done」（本条修正其守卫顺序与依赖判据）、[生命周期与执行 Flow](design/lifecycle-and-execution-flow.md)（§3.5）、[发布门禁契约](contracts/release-gate.md)（§三 token 生命周期）、`src/shepherd/flow/completion.py`、`src/shepherd/flow/gate.py`、`src/shepherd/flow/phase_graph.py`、`tests/test_flow_completion_service.py`、`tests/test_flow_gate.py`

---

## 2026-11-29: 旧 complete 收口到 resolved，禁止旁路 done

- **Status**：accepted
- **Context**：036 阶段 4 把「执行完成」与「最终完成确认」拆开：`in_progress -> resolved` 要求 Task 全完成 + 必需联调 Gate 全 `pass`。但两条老的「完成」入口仍在直写 `done` —— 工具层 `story_flow(action='complete')`（经 `db.update_story_status`）与命令层 `flow.commands.complete`（自拼 `UPDATE issues SET status='done'`）。只要留着任意一条，新守卫就能被绕过，「所有 `done` 都经过联调验收」这句话不成立；两条路各写一套判定，则改一处必漏另一处。备选：① 只修两个已知入口；② 在 `issues` 上加触发器统一拦截 `done`；③ 把「完成」收成一个服务，两个入口都只能走它。
- **Decision**：新增 `flow/completion.py::resolve_issue` 作为**完成收口的唯一写入者**：先过旧发布门禁（`gate.release_gate(ACTION_COMPLETE)`，保持 024 既有判据与错误码），再问 `gate_results.require_resolution_ready`（`tasks_not_resolved` / `integration_gate_required` / `integration_gate_failed`；无 Gate 的 Flow 空真放行 `gate_mode=none`），通过后只写 **`resolved`**。工具层与命令层都调它，命令层不再有 `UPDATE issues SET status='done'`；调用方仍传 `done` 只当老动作名，落点一样是 `resolved`。历史 `done` 行不改写（读侧仍当完成态），`done` 的**新写入**为零；`resolved -> done` 仍属 Lifecycle 完成确认（未落地）。写 `resolved` 不触发 024 的 `trg_story_complete_gate`（该触发器只认 `NEW.status='done'`），因此服务自己兑现发布门禁 token，保持「一次性」。
- **Consequences**：完成只有一条路，守卫无法被任一口径绕过；`done` 与 `resolved` 的语义在代码里只剩一处判定。代价：`resolved` 的写入从「直接一条 UPDATE」变成「两次守卫 + 一次 UPDATE」，命令层的响应字段从 `status: done` 变为 `status: resolved`（含 `note` 说明 `resolved ≠ done`），调用方需按新落点读；`done` 的 DB 级触发器兜底对新写入不再生效（守卫在应用层，DB 只在历史路径上留痕）。
- **相关**：[生命周期与执行 Flow](design/lifecycle-and-execution-flow.md)（§3.5 验收分层）、[工作项状态与角色](design/work-item-status-and-roles.md)（§8）、[术语表](design/glossary.md)、`src/shepherd/flow/completion.py`、`src/shepherd/flow/commands.py`、`src/shepherd/tools/issue_flow.py`

## 2026-11-29: 生产库迁移先副本演练再上线；完成确认（`resolved -> done`）明确延后

- **Status**：accepted
- **Context**：`flow.db` 的表由 `ensure_schema()` 幂等自愈（`RUNTIME_REQUIRED_TABLES` / `RUNTIME_COLUMN_DDL`），**没有**「启动时跑迁移文件」这一步 ⇒ 036 一旦以新代码被首个读写路径调用，就会在生产库上一次性执行加列 / 回填 / 建表，且没有自动回滚。备选：① 写一次性迁移脚本，由部署脚本显式执行；② 直接在唯一的生产库上跑，靠跑前手工备份；③ 只读复制出副本，在副本上连跑两次 `ensure_schema()` 并对账（四组行数、`issues.status` 分布、绑定行原有列内容摘要、逐表行摘要幂等、源库 size/mtime/sha256 未变），上线前另做一份库备份。
- **Decision**：取 ③。副本演练是「这次上线会改生产库什么」的准入证据：四个数（Issue / Task / 绑定 / 无绑定 Issue）必须前后一致，只允许**声明过**的机械改写（`done -> legacy_done`、`open+assignee -> assigned`、legacy 绑定四列回填）；生产库保持未迁移，等新代码首次调用 `ensure_schema()` 时自动迁移，迁移前先备份。
- **Consequences**：上线动作被拆成「演练证据 + 备份 + 首次调用自动迁移」三段，不能再靠「跑一下试试」。演练里暴露了三类**已知延后**：没有 `lifecycle_*` 表族 ⇒ `resolved -> done` 完成确认不存在（`verifier_required` / `self_acceptance` / `human_confirmation_required` 等错误码不可达，`resolved` 当前是终点）；老的 `complete` 命令仍直写 Issue `done` —— 即「最终完成」这条老路**没有**经过新的联调守卫，两条路并存期间不能假设 `done` 都经过 Gate；`legacy_archived` 标记未落地（历史 `archived` 原值保留）。文档按「已落地 / 未落地」逐条标注，避免把设计当现状。
- **相关**：[生命周期与执行 Flow](design/lifecycle-and-execution-flow.md) §3.5 / §7 / §7.1、[工作项状态与角色](design/work-item-status-and-roles.md) §8.6、[术语表](design/glossary.md)、`src/shepherd/flow/db.py::ensure_schema`

---

## 2026-11-29: 执行完成与最终完成分离；联调 Gate 结论用只追加账本

- **Status**：accepted
- **Context**：Task 原先只有 `done` 一个终态，「这一步做完了」与「多角色产出联调通过」混在同一个值里：验收一通过就写 `done`，阶段推导、依赖解锁、Issue 完成都读同一个字段，于是「谁在什么时候判定联调通过」查不出来，返工也只能回写状态、没有历史。备选：① 在 `flow_tasks` 上加 `integration_passed` 布尔列；② 让 Gate 结论覆盖写一行（`UNIQUE(binding_id, gate_key)` + `UPSERT`）；③ 新增只追加表 `flow_gate_results`，同一 `(binding_id, gate_key)` 以**最新一行**为有效结论。① 只能表达「通过了」、表达不了「谁判的、为什么、返工到哪」；② 「最新结论」会被覆盖，返工回路失去审计；③ 才同时满足可审计与可查询，代价是读侧要取最新一行（索引 `(issue_id, binding_id, gate_key, created_at_ms)`）。
- **Decision**：
  1. Task 四态 `open / assigned / in_progress / resolved`；`resolved` 只表示执行完成。旧值 `done` 迁移为 `legacy_done` 并继续算完成（`phase_graph.TASK_COMPLETE_STATES` 是唯一来源，`db.TASK_COMPLETE_STATUSES` 跟随）。
  2. 没有 `done` 写入路径：旧调用方传 `done` 一律归一化为 `resolved`；`resolved -> done` 的最终完成确认属后续生命周期，本阶段不实现。
  3. `flow_gate_results` 只追加：应用层只 `INSERT`，库层两只触发器拒 `UPDATE` / `DELETE`；两边各自独立成立，互不假设。
  4. `in_progress -> resolved` 守卫：Task 全完成 + 所有声明的联调 Gate 最新结论为 `pass`。Flow 未声明 Gate ⇒ 空真放行，但读模型如实给 `gate_mode='none'` / `gates=[]`，**不伪造 pass**。
  5. `rework` 只重开目标 Task、让下游重新阻塞，Issue 仍 `in_progress`；拒绝码按「客户端下一步不同」拆成 `tasks_not_resolved` / `integration_gate_required` / `integration_gate_failed`，与 `not_integrator`（角色不足）分开。
- **Consequences**：读侧必须区分「无 Gate」（空真）与「Gate 已通过」，否则会把没验过的当通过；老库没有该表时按「无 Gate」处理（不猜、不伪造）。Gate 判定权限沿用 `issue:gate_decide` = maintainer（Flow 上的 Integrator），与验收同档。内嵌 schema 与 `migrations/038_flow_gate_results.sql` 是同一份契约的两处，改一处要改两处。
- **相关**：[生命周期与执行流](design/lifecycle-and-execution-flow.md) §3.5 / §八、[flow 引擎](design/flow-engine.md)、[API 契约](contracts/api-v1.yaml)、`src/shepherd/flow/gate_results.py`、`src/shepherd/flow/db.py`、`src/shepherd/flow/phase_graph.py`

## 2026-11-29: 阶段图用显式边表达，阶段状态是推导出来的

- **Status**：accepted
- **Context**：`flow_phases` 只有 `sequence`，`refresh_phase_statuses` 只按 `i+1` 解锁，表达不了并行分支、汇合、返工；`task_dependencies` 表存在但没有写入方。备选：① 在 `flow_phases` 上加 `depends_on_json`/`parallel_with_json`，让排序字段自己表达图；② 复用 `sequence` 加约定（偶数并行、奇数汇合）；③ 新增实例级显式边表 `flow_phase_edges`，`depends_on` 无环参与解锁、`rework` 允许有环不参与解锁。① 成环判定只能整段解析 JSON、返工回路无法只增不改地审计；② 把语义压进整数，读一次就要解释一次；③ 才能让「初始偏序」和「返工回路」各自可查、可校验。
- **Decision**：图的边落 `flow_phase_edges(issue_id, from_phase_id, to_phase_id, edge_kind ∈ {depends_on, rework, handoff}, created_at_ms)`，唯一约束 `(issue, from, to, kind)`；`flow_phases` 只补两条非图元数据 `parallel_group`（展示用）与 `join_policy`（当前只有 `all`）。`create_issue` 的 `phases` 入参接受 `key` / `depends_on` / `parallel_group` / `join_policy` 与任务级 `depends_on`，引用/自环/成环在**事务之外**校验，拒绝时一行不写。`refresh_phase_statuses` 改为拓扑序推导（Task 集合 + 入边完成 + 审批态保护），`blocked` 是读面派生态、不新增第五个任务状态。没有 `depends_on` 边的 Issue 逐字沿用 `sequence` 推导。
- **Consequences**：并行/汇合/返工可以被真实表达并被测试（`tests/test_flow_phase_graph.py`）；返工边是只增的历史事实。代价：多一张表与一次拓扑排序；`join_policy` 只有 `all`，`any`/`quorum` 需要先定义语义；模板声明的依赖写错时只告警不阻断（结构优先于图）。
- **相关**：[阶段图](design/flow-phase-graph.md)、[生命周期与执行 Flow](design/lifecycle-and-execution-flow.md)、[对外接口与状态完整性](design/api-and-state-integrity.md)、`src/shepherd/flow/phase_graph.py`、`src/shepherd/migrations/037_flow_phase_edges.sql`

## 2026-11-29: Issue 必须有唯一主 Flow，Sub Flow 按作用域补充

- **Status**：proposed（待评审）
- **Context**：一个 Issue 可以绑定多个 Flow 后，如果所有绑定平级，就无法回答「谁负责切分初始阶段」。实际执行中，阶段边界必须只有一个来源；否则两个 Flow 各生成一套 Phase，任务归属和联调 Gate 都会冲突。备选：① 所有绑定平级，由读模型按时间取第一个；② 允许多个主 Flow，按优先级排序；③ 恰好一个主 Flow，其余只能是 Phase / Task 级 Sub Flow。① 把歧义留给调用方，② 仍然会产生两套阶段树，③ 才能让阶段切分有唯一责任。
- **Decision**：`flow_bindings` 增加 `binding_role=primary|sub`。每个 Issue 最多一个 active 主 Flow，进入执行时必须恰好有一个，作用域必须是 `issue`，且 Flow 必须具备 `bootstrap_capability=issue|any`；主 Flow 是初始 Phase / Task 切分的唯一来源。主 Flow 由业务线候选集收敛，不允许多个并绑。Sub Flow 只能绑定 `phase` 或 `task`，每个作用域最多一个 active Sub Flow，不能改变 Issue 生命周期或主 Flow 已切好的阶段边界。主 Flow 用部分唯一索引兜底；换主 Flow 必须新增绑定并把旧绑定标 `superseded`，已开始执行时必须带迁移方案。未绑定主 Flow 的 Issue 只能停留在 `open`，不能进入 `assigned` / `in_progress`。
- **Consequences**：新增 `primary_flow_required`、`primary_flow_conflict`、`primary_flow_scope_invalid`、`sub_flow_scope_invalid`、`sub_flow_conflict`、`flow_binding_superseded`；读接口返回 `primary_flow` 投影；31 条 legacy 绑定回填 `binding_role=primary`、`scope_kind=issue`、`origin=legacy`；108 条无绑定 Issue 保持 `unbound`，不能凭历史状态直接开始新执行；主 Flow 变更需要审计和迁移，不能原地改历史。
- **相关**：[design/lifecycle-and-execution-flow.md](design/lifecycle-and-execution-flow.md)、[design/work-item-status-and-roles.md](design/work-item-status-and-roles.md)、[design/glossary.md](design/glossary.md)、[design/flow-engine.md](design/flow-engine.md)

## 2026-11-28: 联调验收与完成确认分离

- **Status**：proposed（待评审）
- **Context**：资源开发和玩法系统开发里，不同阶段由不同角色完成，执行本身需要一个跨任务、跨角色的联调验收门禁。此前只有“Task 完成”和“Issue 验收”两层，导致两个问题：一是把联调验收塞进某个 Task，形成第二套任务验收；二是把联调验收直接当成 Issue `done`，让 Flow 写了生命周期终态。备选：① 验收只做 Issue 生命周期迁移；② 验收做成独立 Task；③ 拆成 Flow 的联调验收 Gate + Lifecycle 的完成确认。① 无法表达执行层的集成质量门禁，② 会制造任务级验收和第二套状态机，③ 才能让执行验收与最终收口各归其位。
- **Decision**：联调验收是 Flow 的 `checkpoint`，`gate_kind=integration_acceptance`；可以 `pass` / `rework`，`rework` 必须指定 `rework_to`，只触发返工，不改变 Issue 状态。`resolved` 的含义是“执行完成、联调验收通过、等待完成确认”；`in_progress -> resolved` 的守卫要求所有必需 Task `resolved` 且所有必需联调 Gate `pass`。`resolved -> done` / `reopen` 是完成确认，由 Verifier 或人类 Issue owner 执行。联调验收人（Integrator）是 Flow 角色；完成确认人（Verifier）是 Lifecycle 角色。个人模式由人类 Issue owner 完成确认；协作模式由独立 Verifier 完成确认。`flow_gate_results` 只追加，不覆盖历史。
- **Consequences**：API 分成 Flow Gate 决策与 Lifecycle 迁移两类；`record_verdict` 不再把任务置 `done`；阶段图需要 `depends_on` / `rework_to` / `gate_policy`；`flow_tasks` 需要 `assignee_role`、`flow_binding_id`；单人模式仍由人类确认，不因“没有第二个人”而跳过；团队模式可以把联调验收交给技术负责人/QA，但最终完成确认仍须独立。
- **相关**：[design/lifecycle-and-execution-flow.md](design/lifecycle-and-execution-flow.md)、[design/work-item-status-and-roles.md](design/work-item-status-and-roles.md)、[design/flow-engine.md](design/flow-engine.md)、[design/api-and-state-integrity.md](design/api-and-state-integrity.md)、[design/glossary.md](design/glossary.md)

## 2026-11-28: 生命周期与执行 Flow 分离

- **Status**：proposed（待评审）
- **Context**：现有 Flow 技能记录的是「一件事怎么做」——步骤、检查点、工具、拆解建议。它不是工作项生命周期。此前把状态机并入 Flow 版本，虽然解决了独立 Workflow 聚合的问题，但仍然把「怎么做」和「在哪、谁负责、何时完成」绑在一起：Flow 一改，状态语义就可能跟着漂；状态机一改，又要重发 Flow。备选：① Flow 包含生命周期；② 生命周期包含 Flow 步骤；③ 生命周期与执行 Flow 分离，Flow 只负责步骤/检查点/拆解，生命周期只负责状态/角色/验收。① 会让方法演化冲击状态契约，② 会让状态机承担执行细节，③ 才能让两者独立成长、在绑定点组合。
- **Decision**：`lifecycle_*` 独立建模，负责 story/bug 的状态、迁移、角色、完成策略和归档；`flow_*` 只负责执行步骤、检查点、工具与拆解建议，不包含 Issue 状态 schema。Issue 固定一个 `lifecycle_version_id`；Flow 通过 `flow_bindings` 绑定到 issue/phase/task 作用域，每个绑定独立固定 `flow_version_id`，并带 `binding_role=primary|sub`。每个进入执行的 Issue 恰好一个 active 主 Flow，Sub Flow 只能挂在 Phase / Task 下。Flow 的 `step_kind=phase/task/checkpoint/activity` 决定生成结构或门禁；步骤完成不等于状态完成。联调验收是 Flow Gate，最终完成确认只由生命周期迁移完成。现有 15 个 Flow 全部注册为执行 Flow，不新增 15 套生命周期；`ops-check` 是 business line，`flow-selector` 是选择器。
- **Consequences**：API 分成 Flow、Lifecycle、Flow binding、状态迁移四类；Flow 和 Lifecycle 各自版本化、各自成长，不再争夺同一个版本时钟；现有 `issue_flow_bindings` 扩为 `flow_bindings`，旧行回填 `binding_role=primary`、`scope_kind=issue`、`origin=legacy`；31 条空版本绑定标 `legacy`，108 条无绑定 Issue 标 `unbound`；Task 保持四态；归档仍在生命周期终态完成。
- **相关**：[design/lifecycle-and-execution-flow.md](design/lifecycle-and-execution-flow.md)、[design/work-item-status-and-roles.md](design/work-item-status-and-roles.md)、[design/flow-engine.md](design/flow-engine.md)、[design/api-and-state-integrity.md](design/api-and-state-integrity.md)

## 2026-11-28: 状态机并入 Flow 版本，取消独立 Workflow 聚合

> 术语说明：本条中的 `Workflow` 是当时对被否决的独立状态机聚合的称呼；现行术语不再使用 `Workflow`，统一为 `Lifecycle`（状态机）与 `Execution Flow`（执行方法）。

- **Status**：superseded by「生命周期与执行 Flow 分离」（两者独立建模）
- **Context**：内核既支持个人使用，也支持牧笛团队协作。个人模式没有独立验收人，完成需要人类确认；协作模式有独立验收人。需求与 Bug 目前状态相同，但它们是两个流程，后续会分别调整；状态若写死成全局枚举，流程编辑就会变成改代码。最初的方案是另建 `workflow_defs` / `workflow_versions`，但第一性原理分析发现这会与「可成长的 Flow」形成两个过程定义、两个版本时钟、两个发布入口和两个成长回路：`issue_flow_bindings` 已固定阶段模板版本，再加 `workflow_version_id` 会让同一个 Issue 可能按两套版本各走各的。备选：① 继续共用一套全局状态；② 独立 Workflow 聚合；③ 状态机作为 Flow 版本的一个面，随 Flow 版本原子发布。① 无法分化，② 会制造版本漂移，③ 才能同时满足分化、编辑、审计和单一成长闭环。
- **Decision**：把状态机并入 Flow 版本。`flow_defs` 表示流程家族（story/bug 两个 Issue 家族，另有 procedure 一类非 Issue Flow；`flow-selector` 只是选择器，不进入 Flow），`flow_versions` 同时包含阶段/任务结构、Issue/Task 状态 schema、迁移、守卫和完成策略；`flow_version_states` / `flow_version_transitions` 是版本子表，不是独立聚合。Issue 只固定一个 `flow_version_id`，Task 继承该版本，不再有独立的任务工作流版本。现有 15 个 Flow 分为 9 个 Issue Flow、5 个 Procedure Flow、1 个 Meta 选择器；`ops-check` 是 business line 装配，不是 Flow 家族。只有 story/bug 两族 Issue 状态 schema，Procedure Flow 不拥有 Issue 状态。创建 Issue 时把 `completion_policy` 解析为 `independent` 或 `human_confirm` 并快照到 Issue；项目 `operating_mode` 默认 `solo`，可改 `team`，但不动态改变在途 Issue。`done` / `closed` 进入终态即归档，取消独立 `archived` 业务状态；历史 `archived` 先标 `legacy_archived`，按证据映射，不静默算 `done`。
- **Consequences**：`Issue.status` 不再是全局枚举，API 需返回 Flow 版本元数据与 `available_actions`；当前负责人、迁移权限、完成守则由 Flow 版本数据驱动；Flow 编辑必须版本化，在途工作项不静默漂移；状态 schema 与阶段模板一起校验、一起算 digest；归档门禁从 status 触发器迁移到终态/人工收口两条路径；任务级验收写入需停止，改由 Issue 验收统一收口；跨版本指标必须按语义类别和 transition key 统计。
- **相关**：[design/lifecycle-and-execution-flow.md](design/lifecycle-and-execution-flow.md)、[design/work-item-status-and-roles.md](design/work-item-status-and-roles.md)、[design/flow-engine.md](design/flow-engine.md)、[design/api-and-state-integrity.md](design/api-and-state-integrity.md)

## 2026-11-28: 工作项角色与验收状态 —— 验收不是独立 Task

- **Status**：superseded by「生命周期与执行 Flow 分离」（状态集与归档部分）
- **Context**：把「待验收」实现成一条 acceptance task，会让同一个工作项在执行队列和验收队列各出现一次，验收任务本身还要被领取、分配、完成，形成第二套状态机。工作项上又缺少报告人、创建人、分配人、验收人，无法回答「现在谁负责」。备选：① 继续用 acceptance task 作为队列来源；② 只在项目角色上判断验收，不引入工作项角色；③ 工作项只加一个 `assignee`，验收人复用 `owner`。三者都无法同时表达「创建与报告可不同人」「开发不能自验」「未分配时负责人是分配能力角色」。
- **Decision**：工作项统一使用 `open`、`assigned`、`in_progress`、`resolved`、`done`、`reopen`、`refused`、`closed` 八个业务状态；工作项增加报告人、创建人、分配人、经办人、验收人五类角色，角色变更写追加事件；当前负责人由状态与角色派生，不落独立表；验收是 `resolved -> done` 的状态迁移，不是独立 Task；Task 只保留经办人，不单独验收；Issue 经办人是总负责人；最终验收必须通过 uid 与 owner 级独立性检查。
- **Consequences**：内核不再定义个人队列分类，使用方按状态和角色自行组合；历史 `done` 标记为 `legacy_done`，不强制回填验收人；历史 `archived` 保留为系统归档态；新增角色列与事件表，命令服务需在同一事务维护 `assignee` 投影；`acceptance_tasks` 保留为交付证据/审计，直到证据模型完全迁移。
- **相关**：[design/work-item-status-and-roles.md](design/work-item-status-and-roles.md)、[design/glossary.md](design/glossary.md)、[design/api-and-state-integrity.md](design/api-and-state-integrity.md)

## 2026-11-28: 版本与 Sprint 分离，Task 继承 Issue

- **Status**：accepted（0.7.2 落地：迁移 070 + `project_sprints` / `issue_sprints` + 8 条路由 + `sprint_mode` 项目开关）
- **Context**：只给 Issue 加 `sprint_id` 无法保留「换 Sprint」「一个 Issue 影响多个版本」「Sprint 关闭时承诺范围」的历史。备选：① 单列 `sprint_id`；② 用通用标签/自定义字段表达；③ 版本与 Sprint 各建实体并用关联表。单列丢历史，标签无约束，只有关联表能同时满足历史、唯一性和发布冻结。
- **Decision**：`project_versions` 与 `project_sprints` 分开建模；Issue 通过 `issue_sprints` 与 `issue_versions` 关联，保留移除历史；Task 不重复存 Sprint/Version，从 Issue 继承；同项目校验、一个 Issue 一个活跃 Sprint、已关闭 Sprint/已发布 Version 只读；Sprint 默认关闭，按项目启用。
- **Consequences**：新增表和索引，不改现有 Issue 列；历史数据不回填；查询需要 join；Task 响应需标注继承来源；未来若出现任务跨 Sprint，才增加任务覆盖字段。
- **相关**：[design/version-and-sprint.md](design/version-and-sprint.md)、[design/flow-engine.md](design/flow-engine.md)

## 2026-11-28: 自定义字段采用定义 / 值 / 事件三层

- **Status**：proposed（待评审；部分决策由 2026-12-27「自定义字段 v2」条目取代：`applies_to` 取值、`required_at` 语义、排序能力、旧表视图、与自动化闭环）
- **Context**：现有字段定义表只有定义，没有值、校验、权限和审计；继续把结构化信息塞进 `metadata` 会让查询和授权继续分叉。备选：① 继续用自由 JSON；② 纯 EAV 表；③ 定义、值、事件三层。自由 JSON 无校验，纯 EAV 难约束类型；三层模型能把类型、权限和审计各自放在正确位置。
- **Decision**：`field_defs` 存定义与约束，`field_values` 存按类型编码的值，`field_events` 追加记录定义与值变更；字段有值后锁类型；定义由 owner/maintainer 管理，值由 Issue owner/assignee 或 Task assignee 写；第一版只支持展示和按定义过滤，不支持任意字段排序。
- **Consequences**：新增三张表和迁移；旧 `project_field_defs` 保留只读视图一版；批量写入单事务；字段数量需要项目级上限；JSON 查询能力有限，复杂筛选留到后续投影列或索引表。
- **相关**：[design/custom-fields.md](design/custom-fields.md)、[design/work-item-status-and-roles.md](design/work-item-status-and-roles.md)

## 2026-11-26: 迁移文件声明**载体库** —— 027/028 迁出基线目录，载体错配整文件跳过

- **Status**：accepted
- **Context**：`027_session_scope.sql` / `028_binding_chat_type.sql` 讲的 `sessions` /
  `session_bindings` 是**运行时库**（`runtime.db`）的表，文件却躺在 `migrations/`
  （迁移账本库 `memory.db` 的基线，也是测试与新鲜安装的权威）。后果：手工
  `MigrationRunner(flow.db).run_all()` 在 027 的 `CREATE INDEX … ON sessions` 上直接炸
  （表不在本库），而 028 的 `DROP/CREATE TABLE session_bindings` 更糟 —— 不报错，但会在
  flow.db 里**建出**运行时表（错库污染，事后无人察觉）。备选：(a) 给这两条加
  `requires-table: sessions` —— **不够**：`memory.db` 的迁移基线里 001 也建了 `sessions`，
  表级依赖判不出「这是运行时载体」；(b) 让索引/触发器语句逐句跳过缺表 —— **否决**
  （ADR 2026-11-25 已否决，`test_real_errors_still_raise` 钉住「缺表必须响亮」）；
  (c) 按 DDL 自动推断载体表 —— 否决：要猜语句归属，028 的 `CREATE TABLE` 会被判成
  「它自己建载体」，正是要拦的情况。
- **Decision**：
  1. **载体专属迁移住 `src/shepherd/migrations-runtime/`**（默认目录 `migrations/` 是
     账本库基线，`MigrationRunner` 默认只读它）⇒ flow.db / memory.db 的常规运行根本看不到 027/028。
  2. 迁移**文件头**可声明 `-- carrier-db: <name>`。`MigrationRunner.apply` 执行前比对
     「声明载体 vs 目标库载体」：目标库是**另一个已知载体**（`memory` / `runtime` / `flow`，
     取库文件名首段）⇒ **整文件跳过 + WARN**（`schema_version` 照记录，与 `requires-table`
     同一套账本语义）。认不出的库名（测试临时库、手工副本）**不参与判定** ⇒ 放行：
     误杀一条本该应用的迁移比误放代价更大。
  3. 静态守卫 `TestCarrierScope::test_every_runtime_migration_declares_its_carrier`：
     `migrations-runtime/` 里每个文件都必须声明 `carrier-db`，否则新加的运行时迁移会让
     这条纪律静默失效。
- **Consequences**：`MigrationRunner(flow.db).run_all()` 不再报错（默认目录里已没有 027/028），
  拿着 runtime 目录跑到 flow.db 上得到两条 WARN 而不是一次建表。代价：**载体由库文件名
  判定** —— 把 `runtime.db` 复制成 `copy.db` 再跑 runtime 目录不会被拦（视为未声明载体），
  这个盲区写在 `_db_carrier` 的 docstring 里；另一代价是账本一次性：跳过的版本已记入
  `schema_version`，事后要把它们真正应用需删掉对应行再重跑（与 `requires-table` 相同）。
- **相关**：[design/session-and-memory.md](design/session-and-memory.md)、
  `src/shepherd/migration_runner.py`、`src/shepherd/migrations-runtime/027_session_scope.sql`、
  `src/shepherd/migrations-runtime/028_binding_chat_type.sql`、`tests/test_migration.py`

## 2026-11-26: 被顶替交付不可再产生结论 —— 两半取代 + 落结论前读交付态

- **Status**：accepted
- **Context**：`submit_delivery` 顶替旧交付时只标交付（`submitted`/`accepted` →
  `superseded`），**没同时作废它上面未判定的验收**；`record_verdict` 落结论前也**不读
  交付态**。两条叠出一个后门：在新交付落地**之前**建好的 `open` 验收，可以在新交付
  落地**之后**被判 `pass` —— 旧交付被扶正、新交付被打成 `superseded`、任务标 `done`
  且 `verified_delivery_id` 指回旧版本；门禁的 `superseded_delivery` 因为看的就是这个
  字段而看不到异常。备选：① 只补 `record_verdict` 的交付态检查（**不足**：悬空
  `open` 行仍占着 `idx_at_open`，且历史里会积累挂在死交付上的验收）；② 只补取代语义
  （**不足**：存量数据与并发窗口里已经存在的 `open` 行仍能落结论）；③ 让「被顶替
  交付的验收判 `pass`」复用 `acceptance_closed`（**否决**：那个码说的是「结论已有 /
  已被同交付的新验收取代」，客户端该「别再判」；这里验收没有结论、作废的是它底下的
  交付，客户端该「对最新交付新建验收」—— 动作不同，合并会教错客户端）。
- **Decision**：两半一起补。**取代语义两半一起落**：交付被顶替的同一事务内，把这些
  交付上 `open`/`in_review` 的验收一并标 `superseded`（事件 `acceptance.superseded`，
  payload 带 `reason=delivery_superseded`）；`pass` 时同任务其它在途交付被顶替的那条
  路径同样处理。**落结论前读交付态**：`record_verdict` 在写任何一行之前检查
  `delivery_manifests.state`，`superseded` ⇒ `409 delivery_superseded`（新错误码，
  `details` 带 `acceptance_id`/`delivery_id`/`delivery_state`/`task_id`/`hint`），
  交付态、任务态、事件、验收行一律不写。
  状态判定顺序：先「已有结论」(`acceptance_closed`，结论不可覆盖)，再「交付被顶替」
  (`delivery_superseded`)，最后「验收状态不可判」(`acceptance_closed`)。
- **Consequences**：`acceptance_tasks.state` 多了一个合法来源（交付被顶替），
  `done` + `verdict` 的历史仍一字不动（取代只碰 `open`/`in_review`）。建验收一侧的
  拒绝码**不变**（仍是 `acceptance_closed`：那里没有悬挂行要判，本次不动它的语义）。
  多一条事件流水（每次顶替带 pending 验收时才写）。新增错误码进契约 enum，客户端需
  按 code 分支：`delivery_superseded` 的补救动作是「换最新交付」，不是「别再判」。
- **相关**：[design/api-and-state-integrity.md](design/api-and-state-integrity.md) §8.4、
  [接入指南 · 错误码表](api/接入指南.md)、[API 契约](contracts/api-v1.yaml)、
  `src/shepherd/flow/commands.py`（`_supersede_pending_acceptances` / `record_verdict` /
  `submit_delivery` / `_decide_acceptance`）、`src/shepherd/api/errors.py`、
  `tests/test_acceptance_lifecycle_e2e.py`

## 2026-11-26: 接管前置检查 —— 租约过期 ≠ 旧进程已停

- **Status**：accepted
- **Context**：改派（`reassign`）此前的做法是「过期 ⇒ 直接换人 + 新 fence」。fence
  只保护**权威状态**，保护不了**工作区**：旧进程可能仍在同一份代码目录里改文件，
  于是冲突以「莫名其妙的冲突文件 / 半截提交」出现在下一个人手里。需求原话是
  「契约过期不代表进程或代码工作区已停止」。备选：① 服务端杀进程 / 删工作区
  （**否决**：跨机、跨运行时，能力上不成立，写进代码就是假承诺）；② 只认
  `stop-confirm`（**否决**：执行者崩溃时永远不会回报，任务永久卡死 —— 这正是接管要
  解决的场景）；③ 把「旧 run 还活着」并进 `already_claimed`（**否决**：客户端的下一步
  动作不同 —— release vs stop-confirm/等待，合并会教错客户端）。
- **Decision**：`reassign` 增加一道**接管前置检查**：旧 run 未进终止态
  （`stopped`/`orphaned`/`expired`）且最近心跳距服务端 `now` 不到静默窗口 ⇒ `409
  takeover_unconfirmed`（新错误码，`details` 带 `run_id`/`silent_for_ms`/
  `silence_window_ms`/`hint`）；静默超窗 ⇒ 放行并在 `task.reassigned` 的 payload
  记 `takeover_silent_for_ms`（弱证据的唯一留痕）；已 `stop-confirm` ⇒ 直接放行。
  窗口默认 300000ms，env `SHEPHERD_TAKEOVER_SILENCE_MS` 可覆盖（0 合法：紧急接管）。
  同批给 `runs` 加 `workspace_id`（执行侧自报，迁移 032 + `ensure_schema`），改派
  响应回 `previous_workspace_id` —— 平台只传坐标，不分配、不清理工作区。
- **Consequences**：接管多了一次「等到有证据」的延迟，崩溃场景下最长 5 分钟；换来的是
  「不会在有人还在干活时把任务交给另一个人」。`takeover_unconfirmed` 与
  `already_claimed` 是两个码、两个动作 —— 客户端必须按 code 分支。弱证据下的接管
  仍可能撞车（静默不等于死亡），所以下游必须显式标记，不能当成干净交接。没有 run、
  run 已结束、run 已 stop-confirm 的路径行为**一字不变**。
- **相关**：[design/takeover.md](design/takeover.md)、
  [design/api-and-state-integrity.md](design/api-and-state-integrity.md) §7.3、
  [接入指南 · 改派与接管](api/接入指南.md)、[API 契约](contracts/api-v1.yaml)、
  `src/shepherd/flow/commands.py`、`src/shepherd/flow/db.py`、
  `src/shepherd/migrations/032_run_workspace_id.sql`

## 2026-11-26: 指派三态 —— 拒绝独立成操作，撤回用 `to_uid=""` 表达

- **Status**：accepted
- **Context**：指派只有「接受（claim）」与「换人（reassign）」两个动作，缺「被派人
  不接受」与「收回成无主」。备选：① 拒绝复用 `reassign`（`to_uid` 指向一个"无人"
  账号 / 用 `reason` 约定），**否决**：拒绝的授权判据是「你是不是被派人」，
  改派的判据是 maintainer 角色 —— 混在一个操作里必然要按 caller 身份分叉权限，
  且被派人拿不到 `task:reassign`；② 撤回另开 `DELETE /v1/tasks/{taskId}/assignee`，
  **否决**：多一条 N×M 的路由面，而它的语义与改派只差"目标为空"；
  ③ 让 `to_uid` 缺省即撤回，**否决**：把「没填」和「撤回」压成同一件事，
  客户端少传字段就会静默清空派单。
- **Decision**：`POST /v1/tasks/{taskId}/decline` 独立成契约操作（20 个操作之第 20 个），
  只认 `flow_tasks.assignee` 本人（新增错误码 `not_task_assignee`，403；与
  `not_task_responsible` 分开，客户端按 code 分支）；已有 active 领取 409
  `already_claimed`。`reassign.to_uid` 改为 `minLength: 0`：**空串 = 撤回成无主**，
  字段仍 `required`（缺字段仍是 400）。两者都只改 `assignee` 与 `revision`，
  不删历史（claim / 交付 / 事件全留）、不动 `status`。
- **Consequences**：拒绝后任务回到「无主可领取」，任何满足项目角色的人都能 claim
  —— 不需要 maintainer 再派一次；代价是「拒绝」与「撤回」两个入口都会清空
  `assignee`，审计上必须靠事件名（`task.declined` / `task.reassigned`）区分意图，
  payload 里分别带 `from_uid` / `withdrawn`。
- **相关**：[接入指南 · 指派三态](api/接入指南.md)、[API 契约](contracts/api-v1.yaml)、
  `src/shepherd/flow/commands.py`、`src/shepherd/api/app.py`

## 2026-11-26: 门禁 fail-closed —— 判不了就不放行（`check_error`）

- **Status**：accepted
- **Context**：`release_gate` 用 `strict = not gated` 区分两条路径，于是 policy 模式
  （`gated=True`）下 `_collect` 捕获求值异常后只 `logger.warning` 并**跳过该项**。表结构
  漂移、半迁移、SQL 报错时那条检查静默通过 ⇒ Story 可能被放行。这是「完成门禁」唯一
  会静默放行的地方。备选：① 把求值失败也塞进 `BLOCKER_CODES` 枚举（**否决**：会改变默认
  `checks` 数量、返回顺序与 `snapshot.checked`，把「跑不了」伪装成「跑过了」）；
  ② 让失败直接抛异常到调用方（**否决**：policy 模式是智能体自动路径，抛异常会让归档入口
  500，而不是给出一份可读的 blocker 清单）。
- **Decision**：新增**非枚举**编码 `check_error`（与 `gate_unavailable` 同款取舍）：
  已开闸项目上任何一项求值失败 ⇒ 该 blocker 进结果、`ok=false`、不签 token；明细进
  `snapshot.errors = [{check, error_type}]`，日志升到 `logger.error`；证据面一次扫描失败
  时三条 check 都记，任务清单读不出时默认口径每一项都记。关闭态（policy 未启用）与显式
  `checks=`（`check_story_complete` 老硬门）**零行为改变**：前者不求值、后者照旧抛异常。
  人类仍是唯一出口：`can_override=true` + `override_gate(reason=...)` 留痕。新增
  `gate.policy_snapshot()` 作为 doctor 的只读判据（bash 不另抄 SQL），doctor 增加
  `F4 门禁策略` 一行。
- **Consequences**：门禁自身不可信时不再假绿，代价是**门禁故障会全线拦下**（有意为之，
  排障入口是 doctor 的 F3/F4 与 `snapshot.errors[].error_type`）；不提供任何自动降级
  （「连续失败 N 次就放行」这类自适应正是最容易被利用的缺口）。
- **相关**：[门禁 fail-closed 设计](design/release-gate.md)、[门禁契约](contracts/release-gate.md)、
  `src/shepherd/flow/gate.py`、`scripts/install.sh`（doctor F4）

## 2026-11-25: 路由前移到建会话之前；粘性绑定主键补语境维度（chat_type）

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
- **相关**：[session-and-memory.md §2.1.1](design/session-and-memory.md)、
  `src/shepherd/gateway/core.py`（`_run_processing_pipeline` / `_finalize_profile_session` /
  `_bound_session` / `_bind_session`）、`src/shepherd/migrations/028_binding_chat_type.sql`

---

## 2026-11-25: 会话作用域键改为 (profile, user, chat) 三维；空 profile fail-closed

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
- **相关**：[session-and-memory.md §2.1.1](design/session-and-memory.md)、
  `src/shepherd/gateway/core.py`（`get_or_create` / `_db_find_active` / `_ensure_binding_table`）、
  `src/shepherd/migrations/027_session_scope.sql`

---

## 2026-11-25: 只读接口的系统级单元也由单元生成器渲染（路径成为参数）

- **Status**：accepted
- **Context**：`deploy/shepherd-api.service` 是一份手写的系统级单元，`ExecStart` /
  `WorkingDirectory` 写死了一个安装落点（`/opt/<检出>`）。后果：任何不装在该路径的机器
  直接起不来，而 `systemd-analyze verify` 只报 `Command … is not executable` —— **症状指向
  解释器，根因是「部署路径是常量」**。同时它与网关单元形成两套部署模型（网关单元由
  `shepherd.deploy.service_unit` 按实例参数渲染，API 单元写死），同一份仓库里两种形态。
  备选：(a) 单元改成从 `Environment=` 读路径，`ExecStart=$SHEPHERD_API_PYTHON …` ——
  **否决**：`systemd.service(5)` 规定 ExecStart 的第一个参数不能是变量，只能再套一层
  启动器，而启动器自身路径又得写死（问题推后一步），且「解释器指错」从 verify 期能发现
  退化成起服务时静默失败；(b) 仓库继续留一份单元 + 部署脚本 `sed` 替换占位 —— **否决**：
  两份真相必然漂移（`sed` 后的副本才开始跑偏）；(c) 另写第二个生成器专管 API 单元 ——
  **否决**：同一件事的第二套实现，参数语义会分叉。
- **Decision**：复用**同一个**生成器，新增 ``api-render`` / ``api-install`` / ``api-check``
  三个动作（`ApiUnitParams` 全显式参数：代码目录、解释器、数据目录、StateDirectory 名、
  环境文件、账号/组、监听面）。`deploy/shepherd-api.service` 从仓库删除（与网关单元一致：
  服务定义不是仓库资产）。每次渲染都跑
  `assert_paths_derived_from_params`：单元里**每个绝对路径**都必须由参数派生，写死一条
  即 exit 2 并指出行号 —— 这就是「路径可配置」的可判据化。
- **Consequences**：改路径 = 换参数重跑 `api-install`（不要手改已装单元；`--force` 才覆盖）。
  `StateDirectory=` 只接受**名字**（systemd 255 实测：绝对路径被忽略）⇒ 唯一可写落点固定为
  `/var/lib/<name>`，审计库不能挪出该目录（挪出去只能加 `ReadWritePaths=`，等于扩大可写面，
  故刻意不提供开关）。幂等语义与网关单元一致：内容相同 ⇒ 不动，用户改过 ⇒ 不覆盖。
  安全面（独立 `User=` / `ProtectSystem=strict` / `ReadOnlyPaths=` / `Restart=on-failure`
  + `StartLimit`）原样保留，`systemd-analyze security` 仍为 1.9 OK。
- **相关**：[api-deploy.md](api-deploy.md) §4.2 ·
  [configuration.md](design/configuration.md) §7.2 ·
  `src/shepherd/deploy/service_unit.py` · `tests/test_api_unit.py`

## 2026-11-25: 迁移文件可声明 `requires-table` —— 表不在本库就整文件跳过

- **Status**：accepted
- **Context**：`flow.db` 的表由 `flow/db.py::ensure_schema()` 幂等自愈（**不走** MigrationRunner），而 `memory.db` 走版本化迁移。新增的 023/024 是**门禁/状态完整性层**，全部 DDL 都挂在 flow 表上（`ALTER TABLE flow_stories`、`CREATE TRIGGER … ON flow_stories`）。若原样放进 `migrations/`，任何「只装迁移账本」的库（测试里的 `memory.db`、部分迁移的旧库）都会在 `no such table` 上炸掉整轮迁移。备选：(a) 让索引/触发器语句也像补列那样逐句跳过缺表 —— **否决**：`tests/test_migration.py::TestMigrationExecution::test_real_errors_still_raise` 明确要求「缺表 = 项目缺迁移，必须响亮」，逐句跳过会把拼错表名一起吞掉；(b) 迁移里顺手 `CREATE TABLE IF NOT EXISTS flow_*` —— **否决**：两个 schema 写手同一张表，必然漂移；(c) 把 flow 表纳入 MigrationRunner —— **否决**：超出本批范围，且会改变 flow.db 的建库权威。
- **Decision**：迁移文件**头注释**可声明 `-- requires-table: a, b`。`MigrationRunner.apply` 执行前检查：库上缺其中任一张 ⇒ **整个文件跳过**（记一条 WARN，`schema_version` 账本照记），一条语句都不执行。整文件而非逐句：一个迁移里的 DDL 互相依赖（加列 → 建索引 → 建触发器），半执行会留下错位结构。**没有声明的文件行为完全不变**（既有 22 个迁移都无声明）。
- **Consequences**：`memory.db` 上 023/024 被跳过（本就不该承载 flow 门禁表），`flow.db` 上完整落地。代价：跳过是**一次性**的 —— 若某库先跑过迁移、后才有 flow 表，需要删掉 `schema_version` 对应行再重跑（WARN 文本里写了这一点）。已知限制：声明表名拼错 ⇒ 该文件永远被跳过（与补列的同名取舍一致）。
- **相关**：[design/api-and-state-integrity.md](design/api-and-state-integrity.md)、[contracts/release-gate.md](contracts/release-gate.md)、`src/shepherd/migration_runner.py`、`src/shepherd/migrations/023_state_integrity.sql`

## 2026-11-25: 状态权威落在三处 —— 唯一写入口、数据库级唯一性、触发器门禁

- **Status**：accepted（设计已定，尚未实现）
- **Context**：Story / Flow 通过接口对外开放时，出现三个新前提：执行体可能不在本机（不可观察、不可终止）、操作者不是本实例进程（需要可验证身份）、交付物不只是代码。现有实现在三处撑不住：任务没有领取记录（`update_task_status()` 是无条件 UPDATE）、完成判定只看阶段与任务状态、归档有四条口径不同的路径（其中待收口超时会归档未完成的 Story）。再叠加一层对外接口，就是第五条口径。
- **Decision**：
  1. **写路径收敛**：所有状态变更走单一命令服务，接口层只做认证、校验、转发，禁止出现写 SQL 字面量。原子性只能在进程内的单一事务边界里做。
  2. **唯一性落库**：任务唯一有效领取用部分唯一索引（`WHERE state='active'`）、Story 唯一有效项目绑定、验收结论不可覆盖用触发器。不靠调用方自觉。
  3. **门禁收敛**：`release_gate()` 唯一判定，通过后签发一次性、5 分钟有效的 `gate_token`；`BEFORE UPDATE` 触发器校验 token，使手工改库与未来新增路径同样被拦。
  4. **身份与授权分离**：认证（凭据）、账号状态、项目角色、任务职责四级各自判定；「在线」不参与任何一级；验收独立性比到 owner 级，而非 uid 级。
- **Consequences**：
  - 触发器一旦对某项目生效，该项目存量「已完成但未验收」的 Story 会立刻无法归档 ⇒ 必须按「装 schema 不启用 → 改调用方只记录 → 置 `enforce=1` → 收口」四步灰度
  - 存量测试会红（归档与完成相关断言），这是门禁真的生效的证据，不是回归
  - **装 ≠ 启用**：门禁表与触发器单独成一层，开关是 `gate_policy` 数据行；空表时触发器条件恒假，单独使用内核的实例行为不变
  - SQLite 单写者成为并发上限；内部平台量级够用，多租户化前需把方言隔离在一层
  - 跨机场景下平台只能保证权威状态不被旧执行者污染，不能保证它没有产生副作用；该限制须写入产品语义
- **相关**：[design/api-and-state-integrity.md](design/api-and-state-integrity.md)、[contracts/release-gate.md](contracts/release-gate.md)、[contracts/state-integrity-schema.sql](contracts/state-integrity-schema.sql)

## 2026-10-15: 安装器「身份 / 模型」两问后置 + 模型一问改两级菜单 —— 名单会腐坏，所以「调不到」≠「没有」

- **Status**：accepted
- **Context**：零参数安装里「身份」「模型」两问原先跑在九阶段**之前**，那一刻两样都还不存在：实例配置没生成（可选模型**必然为空**）、落点 venv 没建（读名单要靠**装了依赖的解释器** —— `providers` 包会把适配器依赖一起拉起来，裸解释器往往 import 就失败）。两个症状同一根因：**问得太早**。更坏的是失败被 `… 2>/dev/null || true` 压平：「框架坏了」与「框架说没有候选」渲染成**同一条**手输提示，名单备得再好也照样无声退回（与业务线那条「不可测 ≠ 假 0」同源）。交互形态上，模型一问原先只「列一串候选 + 手输」：没有分组、也没有「手输」的显式位置。备选：(a) 把名单抄进 `install.sh` —— 否决：破坏既有规矩「bash 里不写死任何模型名」，且安装器会随模型换代腐坏；(b) 让裸解释器也能 import 名单（惰性化包初始化）—— 否决：后置之后 venv 已就绪，**没必要为此动核心文件**（该方案曾列入计划，实施前取消）；(c) 一级分组平铺菜单 —— 否决：用户选定**两级**（先提供商、再模型），每次可选更少、长名单也能用；(d) 顺带让 `--admin` 也问模型 —— 否决：那是**行为变更**（现状 `--admin` 必须带 `--model`），本次只做「后置 + 选项菜单」两条。
- **Decision**：
  1. **两问后置** ——「身份」「模型」从九阶段之前搬到 `config` 之后、`profile` 之前（**只搬提问，机制不搬**）：那一刻实例配置与 venv 都已就位 ⇒ 候选非空、框架读得到；两处的用法错误最迟在**建身份之前**响亮失败（不产生半个实例）。「安装目录」一问**留在早期** —— 它是 `repository` 阶段的输入，不能跟着后移。
  2. **模型一问是两级选项菜单** —— 先提供商、再该提供商下的模型；每一级都收**三种答法**（编号选 / 直接打字 / `0) 手动输入`），回车 = 该级默认项。默认项来自框架侧（`model.default` 落在候选里 > 名单该组的 `recommended` > 无 ⇒ 只给手输）并**标出来源**（框架目录推荐 / 你自己的偏好）；🔴 展示用的标记**不污染取值**（落进配置的始终是**纯模型名**）。交互形态**参考了既有问答式交互的约定**：推荐项排前、`0) 手动输入` **永远是菜单里的一行**（不是兜底提示）。
  3. 🔴 **「调不到」≠「没有」** —— 框架侧按行协议回 `status` / `reason`：**调不到**（解释器缺依赖 / 配置读不出 / 协议版本不认识）⇒ 安装器**把原因说出来**再退回手输；框架明确说**没有**候选 ⇒ 是**另一句**说明。两种都不静默降级、不造假默认。
  4. **模型名只有一处真源**（`src/shepherd/providers/model_catalog.py`）—— 安装器与文档都不抄第二份；名单可「做不全」但**可持续完善**。
- **Consequences**：
  - 得：三个症状被**结构性**修掉（同根因）；装框架与定身份**解耦**（中途中断 ⇒ 环境已好、只差身份，重跑接着来）；模型名在框架内**首次有唯一真源**；不必动 `providers` 包的核心文件。
  - 代价 ① **名单会腐坏**（模型下线 / 改名），而腐坏名单**比手输更危险** —— 它看起来像「官方推荐」，会被放心地选错 ⇒ 三条软约束兜：**出处与核验日期写在注释**（义务，**不做加载期硬校验**：硬报错会把「来补名单的人」卡住）、加载期只校**结构**不变量（id 非空不重复 / 每组至多一条 `recommended`，违反即早响）、菜单里**手输那一行永远在**。维护方式见 [配置与实例管理](design/configuration.md) §7.1。
  - 代价 ② 测试侧「**不建 venv 也能判读问答**」这条引导前提被打破（候选现在向落点 venv 问）⇒ 替代方案是把问答抽成**可单独驱动的入口**、并保住「向导产出 == 显式参数产出」的强不变量（同批改动落地）。
  - 明确不做：`--admin` 的触发判据**照抄现状**（不问模型）；非交互 `--model` 路径**逐字不变**；不新增面向用户的命令行面。
- **相关**：[配置与实例管理](design/configuration.md)（§7.1 创建 / §九 代码位置 / §十 验证）、`src/shepherd/providers/model_catalog.py`、`scripts/install.sh`、`tests/test_install_wizard.py`、`tests/test_model_catalog.py`

---

## 2026-10-13: `outcome` 只填不猜 —— 无信号源时读数标「不可测」，并撤掉由假 0 推导的升档

- **Status**：accepted
- **Context**：成长闭环的负反馈那半边全挂在事件字段 `outcome` 上（纠正率的分子、误命中归因 `false-hit`、§6.6 的置信档自动降档）。而 `build_hit()` **没有** `outcome` 入参 ⇒ 生产语料里全是 `unknown`，三处一起失效，其中最危险的是**方向相反**的一处：`corrected / with_chosen` 恒为 `0`，`0` 读起来正是「从未被纠正 = 命中很准」，于是 `recommend_track_level` 会据这个假 0 给出**升档（直通、不再反问）**建议 —— 而 §6.6 的安全阀（纠正率回升自动降档）唯一的触发条件就是纠正率，它恒 0 ⇒ 一条线一旦升到高档就**再也不会因为它开始出错了退回来**。（更糟的是当时的测试 `test_track_level_upgrades_on_low_correction` 把这条行为写成了绿灯。）本卡先调研「哪些地方**机械地、可观测地**产生纠正 / 放弃信号」：候选三条逐条核过代码 —— ① `process/` 确认闸门的拒绝 / 改写路径：`ProcessEngine` 生产**从未被实例化**（`confirm_step` 回调无接线），`process/approval.resolve_approval`（认 `N-` / `M-`）也无生产调用方；② 多命中反问「未被采纳」：`_consume_pending_business_line` 确实丢掉了它（`chosen not in candidates` 静默返回空），但它落在 `chosen == ""` 的 asked 行上，**喂不动三个消费点**，且「没选候选」也可能只是换了话题（= 猜）；③ 设计 §6.3 原话的「绑定被改 / 任务被重开」：`story_flow_bindings` / `reopen_story` 都真实存在，但事件 11 键里没有 story_id，机械归行做不到（靠 `chat_id + ts` 猜关联即造数据）。备选：(a) 用大模型 / 文本挖掘判「用户是不是在纠正」—— 否决：那只是把「读数的假 0」换成「语料的假数据」，更坏；(b) 先加一个「信号不稳定」开关兜着 —— 否决：需要开关来兜的信号本就不该用；(c) **只让结局能被填上（可选入参，默认留白）+ 读数侧如实标注不可测 + 撤掉由假 0 推导的升档**（本次采用，埋点一行不写）。
- **Decision**：`outcome` 是 `build_hit()` 的**可选**入参（默认 `unknown`，11 键与判定行为一字不动，坏值显式报错）；合法域 / 可测域 / 否定域（`OUTCOMES` / `KNOWN_OUTCOMES` / `NEGATIVE_OUTCOMES`）在 `flow/business_line.py` 单点定义。**没有机械可观测信号就是留白**，本卡不接任何生产方。读数侧：可测性 = 「有归属且结局已知的行数 > 0」；不可测 ⇒ `Metrics.to_dict()["correction_rate"]` 给 `None`、报告渲染写「不可测」（不出现 `0`）、误命中显式占位「不可测」（空集 ≠ 一次没误命中）、**整条线的档位建议都不出**（唯一判据缺信号时升档与降档同样没有依据）；留痕（复盘 tick 行的 `correction_rate_measurable` + 一行 trace）同步标注。
- **Consequences**：语料里的留白不再被读成「一切正常」；安全阀在缺信号时**保持不动作**（维持模板静态档）而不是被假 0 顶到高档。代价：① 在信号源接上之前，纠正率 / 误命中 / 置信档自动降档三项**功能性地不可用**（这是实情，不是回归）；② 将来接生产方时必须**先裁定**追问「结局行如何被读方消费」（本轮已定：只能 append-only 追加、`for_row` 指回原行行号；而**折叠 / 去重的读法未裁定** —— 混存时不折叠会重复计数，接线者必须先定，见设计 §十）；③ 读数处多了一处「不可测」分支，任何新增指标都必须先回答「它的信号源在哪」。
- **相关**：[业务线设计](design/business-line.md) §6.2 / §6.4 / §6.6 / §十、`src/shepherd/flow/business_line.py`、`src/shepherd/learning/business_line_analyzer.py`、`src/shepherd/gateway/business_line_task.py`

## 2026-10-12: 补列迁移在「表还不存在」时跳过（语句级预检的第三个「无事可做」形态）

- **Status**：accepted
- **Context**：迁移执行器的语句级预检（见本文件 2026-10-08 条目）只认两种「无需执行」：`ADD COLUMN` 的列已在、`RENAME COLUMN` 的重命名已完成；**`ADD COLUMN` 而表根本不存在**被算作真错误、照旧抛。但补列迁移的语义是「保证该列存在」，表由建表者**连同列一起**创建 ⇒ 当某条建表迁移没在这个库上跑过时，补列先到就是 `no such table`，整轮迁移中断。真实触发：`tests/test_session_lineage.py` 的「v15 旧库」fixture 用**手写 ignore 名单**排除 016+，新增 022（补列）后名单没同步 ⇒ 这份「旧库」混进了 022、却没有 021 的建表语句 ⇒ 补列撞空表（且只在跑全量时才暴露）。备选：(a) 把 022 补进 fixture 的手写名单 —— 否决：只修这次症状，名单陷阱原封不动；(b) 让 022 自己 `CREATE TABLE IF NOT EXISTS business_lines` —— 否决：建表 DDL 会出现第三处副本，破坏「021 / 022 / `flow/db.py` 三处逐列一致」的既有纪律；(c) 把「表不存在」并入预检的跳过集合（本次采用）。
- **Decision**：
  1. `ALTER TABLE <t> ADD COLUMN …` 而 `<t>` 在**本库**不存在 ⇒ **跳过该语句 + 记一条 WARN**，与「列已在」同一套判据来源（`sqlite_master` + `PRAGMA table_info`）与同一套账本语义（已应用的仍记进 `schema_version`）。
  2. **只加这一种跳过**：`RENAME COLUMN` 的表不存在、「旧列在 / 新列不在」，以及任何非「补列 / 重命名」形态的语句，判据**逐字不变**，照旧抛（真错误必须响亮）。
  3. 测试侧的「旧库」fixture 改为**按文件名里的版本号过滤**（只拷版本 ≤ 15），不再手写名单 —— 将来新增迁移时它自动正确。
- **Consequences**：
  - 得：只加载了部分迁移的库不再被补列 DDL 打断；「v15 旧库」这类 fixture 不会因新增迁移而悄悄失真（`len(applied15) == 15` 与「集合里不含 > 15 的迁移」两条断言同时钉住）。
  - 代价：`ADD COLUMN` 的**表名拼错**也会被当作「还没轮到」而静默跳过（判据只有库的实际状态，无法区分「故意还没建」与「拼错」）。兜底：补列迁移的表名由**建表迁移**的真实存在来体现，且迁移 ↔ 自愈声明表的一致性仍由静态守卫（`tests/test_migration_column_parity_guard.py`）把关。
  - 明确不做：补列迁移代建表（建表 DDL 只应有一处权威）；try/except 吞 `no such table`（跳过会变得不可见）。
- **相关**：`src/shepherd/migration_runner.py`、`tests/test_migration.py`（`TestAddColumnOnMissingTable`）、`tests/test_session_lineage.py`、[架构总览](architecture.md)、[复盘：迁移账本 × 自愈补列双写撞车](postmortem/2026-10-08-migration-ledger-vs-selfheal-column-double-write.md)

---

## 2026-10-12: 业务线存储分层与引用闭合（作用域由引用推导，生长不分层）

- **Status**：accepted
- **Context**：业务线只持**引用**（骨架 / 清单 / 能力 / 知识 / 工具全是技能名），而**技能早已分层**（执行者专有 / 团队共享 / 引擎内置）。但业务线定义只有**引擎内置一层** ⇒「某个执行者独有的业务线」**无处安放**：定义目录的注释已写「与技能分层同构」，默认却只返回一个目录（钩子在、没接线）。备选：(a) 加一个「作用域」字段让人手填 —— 否决：手填字段会与它实际引用的技能漂移，且多一个必填项；(b) 照技能那样分层，但**作用域由引用推导** —— 采纳；(c) 不做分层、全部共享 —— 否决：专有的真实动机正是「它引用的技能别人没有」，全共享必然产生悬空引用。
- **Decision**：
  1. 定义按作用域分层，与技能**同一套优先级**：`L3 执行者专有 > L2 团队共享 > L1 引擎内置`，同名 key 高层覆盖低层，「生效层」可查。
  2. **作用域由引用推导** —— 一条定义引用了某层的技能，它至少落在那一层；装载时校验，不靠人填字段。
  3. **引用闭合为硬校验**（装载时报错）：引用的技能必须在本层及更低层存在；低层定义不得引用高层技能；声明了环境画像必须配清单；跨层覆盖留痕。
  4. **生长与分析产物不分层** —— 落框架级单点。统计是**管理员的分析视图**，不是定义；也因此消灭「多执行者各长各的增量」这一漂移源。
  5. **人写与机器写不混写** —— 定义文件里只出现**已被人确认**的规则；生长只在单点累积，经确认才回写到定义所在层。
  6. **不新增「角色」维度** —— 只该某角色命中的业务线，靠**部署侧「装 / 不装」**隔离，不引入第四个判定维度。
- **Consequences**：
  - 得：专有业务线有了安放之处；「共享业务线只用共享技能」由**校验**保证而非自觉；生长只有一份，不随执行者数量分叉。
  - 代价：解析多了一层覆盖（「改了没生效」需靠**生效层可查**来兜）；**层数封顶 3** —— 层数本身就是漂移源。
  - 明确不做：**补丁式覆盖**（同名 key 即整条覆盖）；自动化归并通道（生长分层被否，见 Decision 4）。
- **相关**：[业务线](design/business-line.md)（§三.2 存储与版本 · §三.4 引用闭合）· [技能系统](design/skills.md)（三层分类与分层）
- **后续（批次 5b 落地澄清）**：Decision 3「装载时报错」按条落点不同 —— 第 1 / 2 条（引用存在 / 不跨层上引）落在**装载**（`load_layered`，唯一扫描入口）；「声明了环境画像必须配清单」落在**装配**（`resolve()`）。后者不放装载的理由是它与 §6.5 的**修复路径**互锁：「声明了 host 却缺清单」正是清单归属建议要修的对象，装载即拒绝 ⇒ 分析器读不到该定义 ⇒ 「看得见缺口 → 人确认 → 回写」这条链自己锁死；且网关侧定义加载失败会**整条停用**命中路径，代价远大于一次装配报错。装配报错已消灭静默空清单（`.get(h, ())`），缺口照旧可见、可修。

---


## 2026-10-12: 业务线分析接入复盘 tick（自己的水位线 + 事件条数判据，不起第二个定时器）

- **Status**：accepted
- **Context**：上一条 ADR 的已知限制「分析器尚未挂定时器（调度接入待定）」正是本次要消除的最后一处断链 —— 批次 2 落了语料（`business_line_events.jsonl`）、批次 3a 落了分析器（归因 + 建议 + 验证 + 回写闸门），但**没有任何调用方**：有语料也不会自动跑分析，「统计改变下一次判断」这条链在**时间维度**上仍是死的。备选：(a) 给分析器单起一个 6h 定时器 / 协程 —— 否决：多一套排班 = 多一套漂移源，本仓已有「两套时钟漂移导致水位线冻死」的事故；(b) 复用复盘的到点判据（`decide_review`）顺带跑分析 —— 否决：复盘数**新会话**、分析数**语料事件**，两个口径合成一个判据会互相绑架（复盘攒够 3 条会话时语料可能一条都没有）；(c) 在既有复盘 tick 里加**一步**，判据与水位线各自独立 —— 采纳。
- **Decision**：
  1. **接入点是复盘 tick 的一步**（`gateway/learning_task.run_learning_loop` 的 Step 2.5，`CuratorReflector` 之后、发消息之前），**不新增**定时器 / 协程 / cron 条目。
  2. **判据独立**：`decide_business_line_analysis` 数的是「自上次分析以来的**事件条数**」（阈值 = `business_line.analyzer.min_samples`），**不复用** `decide_review`；**没有时间节流** —— 节流由复盘的 6h tick 天然提供，再立一个 interval 就是给同一个事实造第二套时钟。
  3. **水位线独立**：分析器用自己那一组行（`learning_events.event_type = business_line_analysis`），不读复盘时钟（`reflection_run`）；跳过与失败都**不推**水位线（那批事件留给后面的轮次）。
  4. **门控 + 旁路**：`analyzer_should_run`（默认牧羊人）为假 ⇒ 不读语料、不留痕（`not-applicable` ≠ `skipped`）；分析失败只留 `failed` 痕，绝不影响复盘主链路。
  5. **建议落点 = 复盘结论收件箱**（`review_insight_inbox`，`kind=suggestion`）：智能体读回上下文；**回写唯一入口仍是 `apply_suggestion(confirmed_by=…)`**，本步不碰定义文件（验证层的回滚建议也一并有了出口）。
- **Consequences**：闭环第一次**自己在时间上跑起来** —— 语料攒够阈值即出建议，且「跑了 / 没跑为什么 / 出没出建议 / 出错」四态可查（`learning_events` 那一行）可读（一行 `print`）。代价：复盘 tick 多一次**纯读**分析（不调模型、不改定义，任何失败即旁路）；分析失败时水位线不前进 ⇒ 下一轮重跑（收件箱按内容指纹去重，重复入队不打扰人）。已知限制：分析频率上限 = 复盘 tick 频率（默认 6h）；阈值与开关沿用 `business_line.analyzer.*`，**不新增配置项**。
- **相关**：[design/business-line.md](design/business-line.md) §6.7 / §6.8 / §八、[design/learning-loop.md](design/learning-loop.md) §6.1（复盘 tick）、`src/shepherd/gateway/business_line_task.py`、`src/shepherd/gateway/learning_task.py`

---

## 2026-10-11: 确认闸门消费统计档（`track_level` → `confirmation_level` 改名落地）；清单归属迁移解禁

- **Status**：accepted
- **Context**：上一条 ADR 定了「统计补齐六步闭环 + 置信档驱动确认强度」，但首批只落了**统计的产生**（`learning/business_line_analyzer.py` 推导并回写出 `track_level`），**消费端缺位** —— `process/` 的确认闸门仍只看模板静态档位（`maturity: draft|beta|stable|mature`），`track_level` 无处被读 ⇒ 又一个「只写不读」的哑字段，正是本机制最初失效的形态（设计 §6.7 埋点纪律）。同时清单归属（`checklists`）缺口只出建议、回写被显式拒绝；命名上 `process/` 的 `maturity` 与统计语义的「成熟度」同名两义。
  备选：(a) 在闸门里直接读业务线 key —— 需要第二张「模板 ↔ 业务线」映射表（否决：第二份真相）；(b) 让分析器直接改模板档位 —— 越界（分析器不得改定义）；(c) 用**模板名 = 骨架流程技能名 = 业务线 `skeleton`** 作关联把手，闸门经解析器读取（采纳）。
- **Decision**：
  1. **静态档改名**：`process/` 的 `maturity` → `confirmation_level`（`draft|beta|stable|mature`），全仓同步（代码 / 模板 / 文档 / ADR / 测试），不留中间态；取值域单一真源收在 `process/confirmation.py`。
  2. **统计优先、静态兜底**：闸门按**模板名**（= 骨架名）解析业务线 `track_level`（低档 ⇒ 每次反问；高档 ⇒ 直通），命中即**覆盖**模板静态档；无统计 / 取值非法 ⇒ 回退静态档（逐字保持旧行为），统计缺位不得中断流程执行；共享同一骨架的多条业务线取**最保守**（一条低档即低档）。
  3. **解禁 `ownership` 回写**：清单归属迁移经**同一个** `apply_suggestion(confirmed_by=…)` 入口写回 `checklists`（清单名由同族既有清单做 host 词元替换推导；无线索则明确拒绝，不凭空命名），留痕复用 `business_line_trail.jsonl`；`rollback` 仍拒绝（人工动作）。
- **Consequences**：统计第一次**真正改变下一次判断** —— 改一条业务线的 `track_level`，同一条模板的确认行为随之变化（低档逐步反问 / 高档直通），且回退是自动降档（纠正率回升 ⇒ 降档）。代价：闸门多一次定义加载（按模板名记忆，逐步不重复）；模板静态档从「唯一依据」降为「兜底」，仍必须给出（无统计的部署行为逐字不变）。已知限制：分析器尚未挂定时器（调度接入待定），`track_level` 的刷新依赖编排智能体触发。
- **相关**：[design/business-line.md](design/business-line.md) §6.6 / §七 / §八、[design/flow-engine.md](design/flow-engine.md) §3.2 / §十一
- **后续**：本条「已知限制」中的「分析器尚未挂定时器（调度接入待定）」已由 2026-10-12 条目消除（分析器接入复盘 tick，`track_level` 的刷新不再依赖编排智能体手动触发）。

---

## 2026-10-11: 业务线是**实体层容器**（不进技能分类）；命中统计补上「读」的腿并接置信档

- **Status**：accepted
- **Context**：同一件事在不同环境（如 Linux / Windows）下，**流程骨架相同、要核对的清单不同**。既有实现把「清单 → 流程」表达为一根字符串绑定（清单侧 `companion_flow`），**没有环境维度**，于是「两套环境清单共用一条流程」表达不了 —— 只能复制流程模板（多份漂移），或把环境判断塞进清单正文（污染知识内容）。
  三个备选：(a) 新造一个「作业包」装配件挂在技能体系之外（否决：不回答「它属于哪一层」，会成为第二个真相源）；(b) 把它做成**第四类技能**（否决：技能的定义是「无状态、可复用、注入即完成」，而业务线要持有**环境选择规则**与**资产编目**，是有状态的配置实体，塞进技能分类会破坏该类的定义）；(c) 作为**实体层容器**，与项目、Story 同级（采纳）。
  同时发现：命中统计**只移植了「写」**（计数器）而**没有「读」**（无分析器、无原始语料），且多个字段恒为空或名实不符（`miss_count` / `chosen_over` 恒空；`view_count` 写入时被直接赋值为命中数）⇒ 统计无法改变任何一次判断。
- **Decision**：
  1. **业务线是实体层的类型**，Story 是它的实例；**不进技能分类**，与「项目（工程路径作用域）」职责分离。
  2. 业务线**只持引用、不持正文**（正文永远在技能里），**不承担执行状态**（状态在 Story 上）⇒ 不会产生第二份真相。
  3. 骨架唯一、环境只分化清单 ⇒ **零流程复制**；清单纯为「流程检查点的领域化展开」。
  4. **命中补三层**：消歧（多命中出候选不出装配）、**可见回执**（模型不再自我纠错 ⇒ 由用户成为纠错回路）、别名/否定词 + 多信号融合（含**环境画像**本身作为消歧维度）。**漏命中与流程命中同策：弱信号由模型反问**（裸容器 + 询问），不静默丢弃。
  5. **统计补齐六步闭环**（采集 / 归因 / 建议 / 人工确认 / 回写 / 验证），并接**置信档 `track_level`** 驱动确认强度自动升降（纠正率回升则自动降档）。命名避开已被占用的 `maturity`（同名两义）。
  6. **命名按新定义修正**（旧名语义已变者一并改，不留中间态）：`view_count` 删除或分离、`miss_count` 拆为漏命中/落选、`chosen_over` → `adopted_over`、`record_hits` → `record_scan_hits`、`record_use`/`beaten` → `record_adoption`/`rejected`、`maturity`（步骤确认侧）→ `confirmation_level`、清单侧新增 `owner_business_line`（`companion_flow` 保留兼容读）。
- **Consequences**：**收益** —— 一条骨架服务多环境（零流程复制）；一次注入替代每轮重新判断（执行期零推理，结果确定）；命中质量随使用提升而非一次性调参。**代价** —— 装配是确定性查表，模型不再二次分析，**也不再自我纠错** ⇒ 可见回执由「锦上添花」升为**机制成立的前提**；命中统计的语料需保留消息原文，部署侧须自行评估合规与体积；关键词/别名会随时间增长，故必须配套「每条规则可追溯到某次分析的某个样本」+「效果可验证、可回滚」两条防线，否则退化为规则失控。**已知限制**见 [design/business-line.md](design/business-line.md) §十。
- **相关**：[design/business-line.md](design/business-line.md)、[design/skills.md](design/skills.md)、[design/flow-engine.md](design/flow-engine.md)

---

## 2026-10-09: 牧笛（A2A 消息总线）是**可选组件**：安装靠委派、状态靠 WARN、默认不启用

- **Status**：accepted
- **Context**：两仓一起公开 —— 框架仓（`shepherd-io/shepherd-flow`）带客户端侧（适配器 + 技能），牧笛服务端在另一个仓（`shepherd-io/shepherd-flute`）。三个问题同时要答：**框架安装器要不要内置牧笛安装逻辑**（内置 = 版本与参数迟早漂移的第二份真相，且框架仓要为别人的安装脚本负责）；**用户怎么知道能装**（不做提示 ⇒ 不知道有这东西；开箱就提示「未连接」⇒ 噪音，且新用户并未选择它）；**缺它算不算故障**（算 ⇒ 「可选」二字立刻作废，缺少一个组件的人装不上框架）。备选：(a) 安装器内置牧笛安装（否决：第二份真相 + 跨仓耦合）；(b) 不提牧笛，纯文档（否决：与「不可发现的缺失」同类问题 —— 用户不知道缺什么就不会去装）；(c) 缺牧笛即 FAIL（否决：把可选组件升级成启动前提，违反主通道分级）。
- **Decision**：① **默认不启用**：新建 Profile 的内置默认平台只有主通道，要接牧笛**显式**声明（`deployment.platforms` 加 `flute`）；`deployment.flute.endpoint` 缺省时取插件清单默认端点（运行期口径）。② **安装 = 委派**：九阶段收尾之后问一句「是否安装牧笛？」，**默认 N**（明确同意才装），走与零参数向导**同一条 fd 3 通道**（不新造输入通道）；答「是」只跑**牧笛仓自己的引导件**（`curl -fsSL "$SHEPHERD_FLUTE_INSTALL_URL" | bash`）—— 框架不实现它的安装逻辑、不解析它的参数；`--with-flute` / `--skip-flute` 与作答**等价**（同一个开关变量）；非交互 ⇒ 不提问、不阻塞、不失败，只打印一行含安装命令的指引。③ **失败隔离**：牧笛装不成**不得**让框架安装失败（两边退出码与输出独立，并给一句可重试的命令）；`bash <检出>/scripts/install.sh flute` 是同一实现的单独入口。④ **报告不升级**：`doctor` 的 `C5 牧笛` 只取 WARN / OK（未部署 / 端点不通 / 可达），**永不 FAIL**；端点按运行期同一口径解析（清单默认值参与），把「有默认端点」与「未部署」分开。
- **Consequences**：开箱安静（不问、不提示未连接），想用时一处显式声明 + 一条命令可装；框架仓不为牧笛的实现负责，牧笛仓换版本不需要改框架仓。代价与已知限制：**装了牧笛不会自动改 profile 配置**（是否启用该平台仍是部署侧显式声明，安装器只负责委派安装）；委派不传参数（牧笛引导件的参数属牧笛仓的口径，框架不代它决定），需要传参时由 `SHEPHERD_FLUTE_INSTALL_URL` 指向的引导件自行处理；测试用 `file://` 桩替代真实引导件（判据落在「桩真被执行」上）。
- **相关**：[配置与实例管理](design/configuration.md)（§7.3 / §7.6）、`scripts/install.sh`、`src/shepherd/plugins/platforms/flute/plugin.yaml`、`tests/test_install_flute.py`、`tests/test_install_doctor.py`

---

## 2026-10-08: 迁移执行做语句级存在性预检（两本 schema 真源任意顺序共存）

- **Status**：accepted
- **Context**：同一张表的 schema 有**两处真源**：版本化迁移文件（新鲜安装与测试的权威，形态是裸 `ALTER TABLE … ADD COLUMN`，非幂等）与幂等自愈声明表（生产库不走迁移、按声明表按需补列，例如 `src/shepherd/cron/storage.py::_ADDED_JOB_COLUMNS`）。两条路径写同一张表时，「自愈先补列、迁移后跑」会让补列撞已存在的列，建库/迁移期直接抛 `duplicate column name`；同源的还有「重命名已完成、迁移再重命名」的 `no such column`。触发与否取决于哪条路径先跑到 —— **顺序敏感**，跑一遍判不出来。
- **Decision**：迁移执行由「整块灌脚本」改为**逐语句执行 + 执行前存在性预检**：`ADD COLUMN` 的列已存在、或 `RENAME COLUMN` 的旧列不在而新列已在 ⇒ 跳过该语句并记一条 WARN；判据只读实际库状态（`sqlite_master` + `PRAGMA table_info`），不用 try/except 吞异常（真错误照旧响亮）；账本语义不变（已应用仍记、未应用仍补）。另加静态守卫：迁移里的补列「列名 + 声明」必须与自愈声明表逐列一致（含负向自证）。
- **Consequences**：任意顺序、任意次数的运行都幂等，顺序不再决定成败；「跳过」这件事在日志里可见。代价：迁移执行从一次 `executescript` 变成逐语句（语句边界用 `sqlite3.complete_statement` 判定）；新增列必须**同时**改迁移文件与自愈声明表，只改一边守卫即红。
- **被否决的备选**：
  1. **让自愈只建表、不补列** —— 会拆掉生产库的自愈路径，未迁移的老库缺列直接报错；
  2. **try/except 吞掉 `duplicate column name`** —— 把真错误（拼错列名/表名）一起吞掉，且跳过不可见；
  3. **靠「跑一遍看看」验收** —— 顺序敏感意味着单次运行不足以判定，必须由用例把两种顺序钉住。
- **相关**：`src/shepherd/migration_runner.py`、`src/shepherd/cron/storage.py`、[调度与定时任务](design/scheduling.md)、[复盘：迁移账本 × 自愈补列双写撞车](postmortem/2026-10-08-migration-ledger-vs-selfheal-column-double-write.md)
- **后续（2026-10-12 补正）**：「跳过」的形态**多了一种** —— `ADD COLUMN` 而表在**本库**还不存在 ⇒ 也跳过（补列语义是「保证该列存在」，表由建表者连同列创建；建表迁移没跑过的库上，这条补列还没轮到）。原两条判据（列已在 / 重命名已完成）与 `RENAME COLUMN` 的表不存在照旧抛，**逐字未改**。来由与代价见本文件 2026-10-12 条目。

## 2026-10-08: 工具策略声明表的口径 = 未接线不声明；守卫判据 = 干净进程评估

- **Status**：accepted
- **Context**：动作级策略声明表（`tools/tool_policy.py` 的 `_DECLARATIONS`）是**进程级模块级全局**：每个工具模块在自己的定义里 `declare()`，写入发生在**导入期** ⇒ 表里有什么取决于**这个进程 import 过谁**，而不是取决于装配结果。防漂移守卫（`validate` / `report_drift`）拿它跟 `core.loop._build_registry` 装配出的注册表比对。CI 上出现三条红，读数都是「声明存在，但注册表里没有这个工具」（`remember`）。原推断是「HOME 口径产物」，实测**推翻**：干净 HOME 与真实 HOME 下同为 22 工具 / 22 声明且都**没有** `remember`；真变量是**同一次收集里是否 import 了 `shepherd.tools.remember`** —— `tests/test_remember_tool.py` 一进收集，该模块就在导入期登记，而它在 `src/` 内**零调用点**（声明落地了、装配从未接线）。备选方案：(a) 给 `remember` 补装配（把它注册进注册表）—— 已否决：该工具的声明与装配收尾归**工具作者**，且「它该不该进主 Agent 的能力面」是另一个待决问题，不该被一次 CI 修复顺手决定；(b) 在测试里预先把注册表塞进夹具、或清空声明表 —— 已否决：那是**把守卫调成绿的**，不是让判据反映生产；(c) 把判据恢复到生产口径（本次采用）。
- **Decision**：① **未接线不声明** —— 声明只对**装配后真实存在且会被调用**的工具写，声明与装配点**同片落地**（模块不被装配路径 import，就不该把自己写进全局表）。② **守卫的真注册表读数一律在干净进程里取**（判据与生产同构）：新进程只 import 装配路径上的模块（`core.loop` ＋ `tool_policy` ＋ `flow.summary_mode`），在**里面**装配真注册表再断言；子进程先自检「未接线的工具模块不在 `sys.modules` 里」，口径被污染就**失败**，不给假绿灯。③ 这条口径固化为 CI 守卫用例：`validate` / `declared_not_registered` / `summary_mode.allowlist_not_registered`（同一张表的三个消费者）读**同一个**子进程读数，另配一条**植入幽灵声明**的自证用例（否则「全绿」无法区分「真干净」与「判据空转」）。
- **Consequences**：守卫的结论不再随**收集顺序**漂移 —— 修前同一套守卫在子集里绿、在全量里红（实测：`test_tool_policy.py + test_summary_turn.py` ⇒ 79 passed；加上 `test_remember_tool.py` ⇒ 3 failed / 84 passed），而那份红是**测试口径**造的，还会把真漂移淹掉。代价与已知限制：守卫多起一个子进程（约 1 秒，会话内缓存复用）；声明表的**导入期登记**性质本身没改 —— 仍然是「谁 import 谁登记」，纪律 ① 靠**同片落地**守、不靠机制禁止；`remember` 的装配缺口仍在（它还没进主 Agent 的能力面），其声明 / 装配收尾归工具作者，本决策既不代它决定、也不为它放宽守卫。
- **相关**：[工具系统](design/tool-system.md)、`src/shepherd/tools/tool_policy.py`、`src/shepherd/core/loop.py`、`tests/clean_registry_guard.py`

---

## 2026-10-06: 收尾归框架、意图归模型 —— 牧笛投递从「模型自己发」改为「声明 ＋ 框架写」

- **Status**：accepted
- **Context**：牧笛（A2A）通道上一次出站其实是两类东西 —— **收尾**（终结本次交互的那条答复）与**动作**（开新会话、跨会话通知）。历史上两者都由模型经工具直发，同时框架还会在回合末把回合末文本再投一次（「回投」）。后果是结构性的：同一收尾被写两次（对端收两条，内容还可能分叉）；经工具写出的收尾**不在投递台账里**（失败即终结，无重投路径）；出站类型靠「最近入站类型 ＋ 全局回落」猜（显式类型会被静默改写，需要开启新会话的类型被改成只能作回复的类型）；而为了收窄第二腿不断加条件（按角度、按类型、按是否已闭合、按归属是否被接手）。备选方案：(a) 继续给回投判据加条件 —— 已否决：它回答的是「谁该闭嘴」而不是「谁该写」，条件只增不减，且判错的代价（内容丢失）不可逆；(b) 让模型继续写收尾、框架完全不投 A2A —— 已否决：收尾仍进不了台账，失败无法重投；(c) 收尾归框架、模型只声明（本次采用）。
- **Decision**：收尾（`deliver` / `answer`）由**框架**在回合边界写出**一次**，与人类渠道共用同一条投递管线（欠账 → 发 → 结算 → 可重投）；模型只**声明**（目标会话 ＋ 收尾类型 ＋ 正文），**闭合型只能声明、不能直发**（工具层本地拒绝并返回正确姿势）；**没有声明就不写**，且**不得从入站类型推断**收尾类型；`feedback` ⇄ `reply` 升级为**框架原语**（发出即挂起、作答即恢复同一回合、等待有预算并到点降级）；每条出站带**稳定 `msg_id`**，重投同键，由服务端幂等去重。跨框架约束的定稿写在协议侧（牧笛仓库 `docs/protocol.md` 的「投递归属」），本仓库负责实现与验证。
- **Consequences**：**回投判据整体退役** —— 兼容窗口内保留但冻结（不新增条件），窗口结束摘除；出站类型不再存在「推断」这条路径，显式类型不会被静默改写。代价三项：声明缺失时该轮不产出对端可见消息（有意为之：宁可不发，不猜类型），因此「未声明」必须留在未闭合可见面上；提问等待会占住一个回合，需设预算并到点降级，不得无限挂起；幂等的有效性依赖发送方带键 —— 不带键的重投会真的造出第二条消息。归属（分身/本体）语义不变，只是重述为「谁是收尾的写者」。
- **相关**：[牧笛平台适配器：投递归属](design/flute-adapter.md)、[适配器契约](contracts/adapter-contract.md)、[A2A 契约](contracts/a2a-contract.md)、`src/shepherd/plugins/platforms/flute/`、`src/shepherd/gateway/run_feishu.py`

---

## 2026-10-06: 给「Agent 自我记忆」开第二条写入入口 —— 新增 `remember`，闸门仍是唯一提取入口

- **Status**：accepted
- **Context**：框架有一条明文不变量 —— 记忆的写入入口只有一个（闸门）。但闸门是**被动提取器**：它从会话里抽事实，产出默认落在**短期记忆**，要靠反复被验证才晋升；单实例凭自己判断得出的结论，既不能即时落库，也不保证能晋升。另外两条现成路径都不是给主 Agent 用的：审查用的 `memory` 工具按审查场景写死归属与来源；`write_signal` 的语义是**广播**（写给别的 Agent 感知，进共享可见范围），不是「记给自己」。后果是：Agent 的私有经验要么混进共享层污染可见范围，要么下一轮就丢。备选方案：(a) 扩 `write_signal`，加一个「写给自己」的模式 —— 已否决：一个工具的语义同时承担「广播」与「私有」两种可见范围，调用方读描述分不出来，且共享层的容量与去重规则会被顺手继承；(b) 参数化审查用的 `memory` 工具、推到主 Agent —— 已否决：把审查场景的硬编码（`scope` / `category` / `source` / 置信度）逐个变成参数，等于让一个审查工具长成通用写入器，且它仍缺「归属不可指定」这条约束；(c) 新增独立工具 `remember`，把归属锁在运行时、把可见范围钉死在自有层（本次采用）。
- **Decision**：新增 `remember(action, predicate, content, confidence)`，落库契约固定为 `scope='agent'` / `user_id=NULL` / `agent_profile=<调用者>` / `source='agent'` / `tier='long_term'` / 锁衰减 / `is_shared=0`。**归属由网关装配时注入，不存在于模型的输入 schema** —— 越权成为「无法表达」而非「运行时拒绝」。同一 `predicate` 二次写入按「归档旧条 + 写新条」处理（保留历史，且失败时旧条仍在），`predicate` 因此是接口契约的一部分。写入通道自带**按 Agent 计数的硬容量闸**：触顶**拒写**并把现有条目交回调用方，另配 `forget` 动作 —— 不做「按置信度替它挤掉一条」。后端注入统一采用**回调范式**（构造时传 `backend_getter`），并据此把 `write_signal` 从模块级全局迁到同一范式。新来源取值 `agent`（3）/ `inbound`（2）同步登记进 `SOURCE_RANK`。
- **Consequences**：闸门「唯一提取入口」的表述需要精确化 —— 它仍是**从会话提取**的唯一入口；本决策新增的是**显式声明**这条入口，且只通向自有层（`is_shared=0`），不触及共享层与跨 Agent 去重。代价有三处必须同步，否则新通道会静默失效：容量口径（按 Agent 计数，不复用按用户计数的软保护）、冲突仲裁（新来源未登记会取默认 0，被当作最不可靠且不报错）、注入可见性（上限与截断信号 —— 静默截断会让模型以为「没记住」而重复写入）。**已知限制**：注入上限与容量上限是经验值，需依实际数据校准；自有记忆块按实例过滤、不区分对话用户（用户级经验仍走闸门）。
- **相关**：[记忆写入通道](design/memory-write-channel.md)、[会话、上下文与记忆](design/session-and-memory.md)、[工具系统](design/tool-system.md)、`src/shepherd/tools/remember.py`、`src/shepherd/context/injector.py`、`src/shepherd/learning/conflict_detector.py`

---

## 2026-10-05: A2A 回投的判据换轴 —— 按 origin 分角度，A2A 角度无条件不回投

- **Status**：accepted
- **Context**：回合末响应自动回传（回投）原先只有一个判据：**入站类型**该不该回话。它是为**人类聊天**写的（人类问 ⇒ 这一轮的最终文本就是回答），被 A2A **复用**了。后果：A2A 角度下把智能体的最终文本回传给对端，等于在对端**造一条 inbound**，对端据此当**新需求**再唤醒一次；实测这条腿也从未承担过「唯一送达」（显式协议消息已把内容送到，回投只产生重复）。
- **Decision**：判据换轴 —— 看**角度**（消息携带的 `origin` 标明会话最初从哪来），不看类型：`origin = feishu:*`（人类会话）⇒ 回投适用；`origin = flute:*`（对端是另一个智能体）⇒ **无条件**不适用；归属未知 ⇒ 不发明角度。回投不适用时框架**不代发**，走既有的未闭合会话可见性，由智能体自己补一条显式回复。两个宿主（牧羊人 / Hermes）各有一份同源实现。
- **Consequences**：A2A 上不再产生重复投递与二次唤醒；「唯一送达」完全由显式协议消息承担。代价：A2A 角度下若某一轮**没有**发出显式协议消息，对端收不到该轮文本——因此「未闭合可见性」从可选变成必需（会话留在可查询 + 注入下一轮的可见面上）。
- **被否决的备选**：
  1. **加条件拦截**（仅当「本回合已发显式终态」时不回投）——保留了一条在 A2A 上语义错误的腿，只把它调窄；
  2. **全局关闭回投**——会一并关掉人类渠道（回合末文本就是对人的回答），属于破坏性修改。
- **相关**：[智能体间通信契约](contracts/a2a-contract.md) §四之三、`src/shepherd/gateway/run_feishu.py`

## 2026-10-03: 平台接线归工厂 —— 组装 / 配置 / 出站通道搬进插件目录

- **Status**：accepted
- **Context**：注册表（上一阶段）只被**写入**：网关仍在自己的接线块里**字面量 `import` 具体适配器、逐键解析平台配置、手工 `new`**，出站通道选路也仍硬编码。后果是「注册表」与「真实接线」两套描述并存 —— 清单退化成装饰，改一处要改两处；平台代码继续散在核心目录里，网关仍是唯一知道「怎么组装牧笛」的地方。备选方案：(a) 网关仍手工组装、只把参数改从清单读 —— 已否决：仍要改网关，等于把硬编码挪了个位置；(b) 组装、配置解析、通道实现一并搬进插件目录，网关只「问注册表 + 调工厂」（本次采用）。
- **Decision**：`src/shepherd/plugins/platforms/flute/` 成为牧笛平台的**全部**：`adapter.py`（原 `gateway/flute_adapter.py`，对外接口签名不变）、`transport.py`（原 `delivery_channels.FluteTransport`）、`plugin.yaml`、`__init__.py`（登记适配器工厂 / 通道工厂）。网关那一段收敛为一行工厂调用：`entry = registry.get_platform("flute")` 后 `entry.build(profile=PROFILE, config=<本 profile 的 deployment.flute 块>)` —— 配置按清单 `config_schema` 解析后注入（未声明的键不进插件视野），出站身份 `shepherd:<profile>` 也由插件拼装。`default_transport_factory` 保留老路径兜底（尚未迁移的平台），并**同时捕获 `PluginLoadError`**：插件坏了只打 ERROR 日志、选道结果逐字不变（此前一个清单的 YAML 错误会打掉**全平台**出站选道，含飞书人类回复）。老落点删除，不留别名并存。
- **Consequences**：新增一个平台 = 新目录 + 清单 + 登记，核心不改；平台与核心的边界从「约定」变成可机器判定的「目录 + 零字面量」（导入路径、`FluteAdapter(` 字面量、核心是否仍持有通道类）。守住的不变量：`DeliveryEngine` 仍是唯一出口（插件只提供**通道**，不提供直发句柄，登记面不授予 `send_handler`）；牧笛通道**不进** `system_message_log`、**不留** `card_trace`（搬迁 = 换位置，不改语义）。代价：适配器模块路径变更，按路径直接导入的调用方（测试）同步跟改；`FluteTransport` 仍按环境变量取端点，配置面收口属后续阶段。
- **相关**：[适配器契约](contracts/adapter-contract.md)、[网关与消息管线](design/gateway.md)、`src/shepherd/plugins/platforms/flute/`、`src/shepherd/gateway/delivery_channels.py`

---

## 2026-10-03: 适配器生命周期归插件 —— 只能经 `run()/stop()` 驱动

- **Status**：accepted
- **Context**：平台适配器虽已有统一契约（认证 / 解析 / 发送），但**连接循环的驱动权在宿主（网关）手里**：网关直写 `adapter._running`、直跑适配器内部循环（`_ws_loop`），还为了挑传输库伸手 `import` 适配器模块的 WS 库。后果有三：适配器内部一旦改动就是宿主与插件同时改；宿主替适配器编排「连接前步骤」（凭据、运行态），把插件行为写进了宿主；「插件化」只停在文件位置上 —— 换平台仍要读懂宿主里的私有调用。备选方案：(a) 让网关有个「统一连接管理」模块替所有平台编排 —— 已否决：平台连接形态差异大（SDK 长连接 / WS / 无连接），统一编排必然长出平台分支；(b) 把驱动权还给插件，宿主只持契约与线程（本次采用）。
- **Decision**：在适配器契约里加**可选**生命周期 —— `async run()`（插件自带连接循环：握手 / 重连退避 / 看门狗 / 断连处置全在内部）、`async stop()`（请求停止；宿主不再写适配器私有状态）、`stats()`（状态快照，JSON 可序列化）。宿主侧唯一入口是 `run_adapter_in_thread(adapter)`（独立守护线程 + 自建事件循环）。三者一律**默认实现**（不往必备方法集合里加抽象方法），未迁移的平台零改动。网关的牧笛接线随之收敛为「回调注册 + 一行驱动」。
- **Consequences**：宿主对适配器的了解止于契约，`adapter._x` 形式的私有访问成为可机器判定的回归（源码级判据守着）；重连 / 协商 / 看门狗行为面收进插件后有了运行时测试（含隔离实例的真实重连序列）。代价：**停机时机**要讲清楚 —— 适配器在收帧前检查停止意图，所以优雅停机必须排在入站收据路径之后，否则关停窗口内的入站帧会无痕丢弃（违背「入站不处理也必须响」）；因此本阶段网关的停机路径仍是进程退出（daemon 线程回收），`stop()` 供有收据保护时序的调用方使用。
- **相关**：[适配器契约](contracts/adapter-contract.md)、[网关与消息管线](design/gateway.md)、`src/shepherd/gateway/adapter_base.py`、`src/shepherd/plugins/platforms/flute/adapter.py`

---

## 2026-10-03: 平台注册表先行 —— 「登记」与「接线」解耦

- **Status**：accepted
- **Context**：平台接入目前是「应用内模块化 + 硬编码接线」：网关字面量 `import` 平台适配器、手工构造，核心到处认识平台名字符串。后果是新增一个平台要同时改网关接线、生命周期驱动、入站桥接、核心特例、投递通道选路、工具出口等多处；「某平台到底有什么能力」也只能读代码。备选方案：(a) 一次性把接线全部搬进插件目录 —— 已否决，行为面（断连重连、协议协商、回话判据）影响太大，出一次错就是生产事故，且回滚要整块撤销；(b) 先立注册表与清单骨架、接线仍走老路径（本次采用）。
- **Decision**：新增 `src/shepherd/plugins/`（注册表 + 清单解析 + 内置平台插件目录），两个平台各自在自己的插件目录里登记适配器工厂、出站通道工厂与能力声明；`default_transport_factory` 改为「查表 + 老 if/else 兜底」，兜底分支逐字保留。**注册表只被写入，不参与其它决策**；未登记 / 认不出平台一律明确报错（fail-closed）。
- **Consequences**：插件形状（清单 + 登记）先立起来，后续把接线搬进插件目录时行为面可逐块比对；配置错误不再静默（未登记平台名、缺必填项、密钥带默认值都当场报错）。代价：在接线搬迁完成前，同一份配置存在两套描述（老路径取值 + 清单声明），必须保持一致，否则清单会退化成装饰。
- **相关**：[适配器契约](contracts/adapter-contract.md)、`src/shepherd/plugins/`、`src/shepherd/gateway/delivery_channels.py`

---

## 2026-09-27: 实例供给标准化 —— 服务定义由生成器产出，配置类错误不按瞬时故障重试

- **Status**：accepted
- **Context**：实例从「配置」到「常驻服务」这一段长期靠手工：复制服务定义、手填凭据、逐个改路径。后果是同一份机制在不同机器上长出不同形态（同一组服务出现多种重启策略与字段组合），而漂移只在出事故时才被发现。另有两条隐式契约：运行时数据目录与外部服务数据库路径的默认值是**从 `HOME` 推导**的，而部署时往往只声明 `HOME`。
- **Decision**：三条——
  1. **服务定义由代码生成、由命令安装**：仓库只放生成器与模板，不放实例文件；手工改动由漂移检测报出
  2. **外部协作服务的凭据按需在运行期登记**，服务本身不是启动前提；不可达即降级，登记失败即显式失败
  3. **`HOME` 与数据目录成对声明**：`HOME` 指向实例自己的家目录（隔离），数据目录显式钉死，不依赖推导
- **Consequences**：新增实例不再需要编辑框架文件；漂移不再能无声存活；配置缺失不再伪装成「连接失败」。代价：生成器需要与机制同批维护；`HOME` 变更成为需要成对处理的运维动作，不再只是「改一个环境变量」。
- **相关**：[配置与实例管理](design/configuration.md)、`src/shepherd/paths.py`、`deploy/systemd/`

## 2026-09-27: 统一执行内核，身份与触发参数化

- **Status**：accepted
- **Context**：框架里「要跑模型」的职责（刻印、复盘、定时任务的智能体段、记忆整理）分散在四种载体上：消息流水线、宿主进程内的常驻线程、调度器进程内、以及一套已实现但**未启用**的独立执行体。各自的实现、留痕口径、身份处理互不相同。后果已经显现：同一种缺陷（工作被寄存在一个寿命不确定的载体上）只在其中一条路径上被修，另一条长期零产出而无人察觉；并出现「某条职责默认没有承担者」而没有任何机制报错。对照另一类常见实现——每类触发都复用同一个智能体身份、执行只有一条内核、入口按业务分——可以看出：**入口按业务分开是合理的，执行按职责分裂不是。** 备选方案：(a) 维持现状逐条打补丁——已否决，新增一类职责就要重踩一遍同样的坑；(b) 完全照搬「身份恒定、执行单一」的做法——已否决，会丢掉**功课类身份**（外部视角，防止复盘与本体共享盲区）与**独立进程**（槽位可补跑）两项我们已有设计。
- **Decision**：确立判据并写入[定时与自主调度](design/scheduling.md) §1.2 / §1.3：**「怎么跑」必须统一为一条执行内核；「谁在跑、什么时候跑」必须分开。** 具体地——执行内核一条（装配 → 跑一轮 → 写产出 → 留痕），职责差异**只允许用参数表达**（提示词/人格、技能与工具白名单、身份、触发、产出落点）；身份轴取三种值（框架功课 / 业务智能体 / 无）；载体**由触发推出**（回合与空闲在宿主进程内，槽位必须独立进程 ＋ 槽位落库 ＋ 漏跑补执行）；反模式明确为「为一种要跑模型的职责新写一套执行路径」。
- **Consequences**：好处是新增职责只需声明参数、同类缺陷只需修一处、可观测性与治理口径统一。代价是执行内核成为共享件，必须同时满足「回合触发不阻塞对话」与「槽位触发可补跑」两类要求，且「身份 × 触发」的组合面变大，需靠四条一致性检查兜底（唯一承担者 / 可观测 / 可补跑 / 可归类）。**已知限制**：功课类身份与独立进程是本模型**保留**的部分，不因统一执行而取消；本决策不改变既有路径的默认行为，迁移按职责逐个进行（可只移交其中一个）。
- **相关**：[定时与自主调度](design/scheduling.md)、[学习闭环](design/learning-loop.md)（独立执行体）、`src/shepherd/process/execution_body.py`、`src/shepherd/cron/scheduler.py`

---

## 2026-09-10: 回执钩子用「方法存在即启用」做平台能力协商

- **Status**：accepted
- **Context**：用户发出消息到 Agent 回复之间存在处理空窗，需要「已收到 / 已处理完」反馈。但平台能力差异大（有的支持表情标记，有的不支持，有的有原生输入指示）；若在核心维护平台能力清单，每接入一个平台都要改核心。
- **Decision**：适配器基类定义两个默认空实现（no-op）的状态钩子——`on_processing_start` / `on_processing_complete`；编排层按固定管线调用并吞掉钩子异常。**实现即启用，缺省即降级**，核心不维护能力清单。
- **Consequences**：新增平台零改动核心；不实现钩子的平台自然静默、无成本；反馈失败不会成为消息通路的新故障点。代价：平台支持什么需要读适配器实现才知道，没有集中声明。
- **相关**：[回执与状态表达](design/ack-and-status.md)、[适配器契约](contracts/adapter-contract.md)、`src/shepherd/gateway/adapter_base.py`

## 2026-09-10: 完成前缀由工具层唯一注入，并按「首字符是否符号」幂等

- **Status**：accepted
- **Context**：需要给「已处理完」一个可见标识。若同时通过系统提示要求模型自己加、代码层也加，必然出现双标识；且模型自身可能已带语气表情（如 🎉、⚠️）。
- **Decision**：前缀**只由工具层注入**；注入前判断回复首字符是否为图形符号（Unicode `So` 类）——是则跳过。仅正常完成的回复带标识，异常回落文本不带。
- **Consequences**：一条判断覆盖所有表情变体，不必穷举；尊重模型自带表达；错误消息不会被误打勾。代价：字符类判断不等于语义判断（内容错误但格式正常的回复仍会带标识）。
- **相关**：[回执与状态表达](design/ack-and-status.md)、`src/shepherd/gateway/core.py`

## 2026-09-10: 表情标记移除失败时保留句柄

- **Status**：accepted
- **Context**：处理完成后需移除「正在输入」标记。若移除调用失败就丢弃句柄，标记会永久残留在用户消息上，且无从补偿。
- **Decision**：移除成功才从待处理表中清理句柄；失败保留以供重试；句柄表设有容量上限兜底。
- **Consequences**：标记有重试与后续清理机会，不会静默泄漏。代价：需要容量上限防止极端情况下的内存增长。
- **相关**：[回执与状态表达](design/ack-and-status.md)、`src/shepherd/gateway/feishu_adapter.py`

## 2026-09-10: 引用合法性 = 能否在仓库内解析（红线 v3）

- **Status**：accepted
- **Context**：文档随代码开源后，需要一条可自动化、可解释的判据来区分「合法引用」与「泄漏内部资产」。此前以「是否出现内部文档编号」为判据，导致通用词（如「设计文档」自指 `docs/design/`）被误判，假阳性掩盖真阳性。
- **Decision**：判据改为**可解析性**——能在仓库内解析的引用（相对链接、仓库相对路径、自指通用词）合法；无法解析的引用（内部私有编号、内部系统链接、绝对路径）违规。扫描工具据此**词表分层**：通用规则内置随仓库分发，项目特定规则外置不入库；并为规则文本提供行内豁免标记。
- **Consequences**：规则可解释、可自动化、可被外部贡献者复用（工具即开源）。代价：工具需要维护分层结构与豁免机制，并需防误报（误报会掩盖真阳性）。
- **相关**：[编辑规范](README.md#编辑规范)、`scripts/prepush-redline-check.sh`、`scripts/redline-patterns.example`

## 2026-09-09: 保护必留通道（受控变更 + 角色门槛 + 审计）

- **Status**：accepted
- **Context**：Agent 能改文件、跑命令、改自身配置，因而能自我提权、清洗审计、覆盖凭据。但若把受保护资源**完全禁止写入**，保护会退化为锁死，并催生绕过工具层、无审计的后门操作（自我审计悖论）。
- **Decision**：直写（通用写文件/编辑/裸命令）一律拒绝；受信内部工具可声明自己是**受控通道**，携带调用者角色信息对特定目标定向写入放行，全程留痕；读操作永远放行；角色由用户授予，身份文件本身受保护以防自我提权。
- **Consequences**：保护与可变更共存，变更可审计可回滚。代价：新增变更场景需显式声明通道（宁可拒绝，不可静默放行）；部分目录存在粒度偏粗的过度拦截。
- **相关**：[自我防护与审批](security/self-guard.md)、`src/shepherd/security/self_guard.py`

## 2026-09-06: 会话血缘用锚点，封存带原因

- **Status**：accepted
- **Context**：上下文压缩、闲置超时、用户显式开新会话都会产生新会话。若只用父子链关联，中间任一环丢失即断链，无法回答「这条对话属于哪条线」。同时需要区分「被打断」与「用户主动重开」——前者应延续，后者应断开。
- **Decision**：每条血缘设 `root_session_id` 锚点，所有后代直接指向锚点（`parent_session_id` 仅作可选完整链）；封存记录 `end_reason`，由原因决定下次复用是**继承血缘**（超时/超预算）还是**新开血缘**（用户要求/业务切换/模型建议）。
- **Consequences**：血缘不怕断链；「延续」与「割裂」有明确语义。代价：需迁移回填存量会话，且业务绑定（需求 ↔ 会话，1:N）与血缘是两个正交维度，需要分别维护。
- **相关**：[会话、上下文与记忆](design/session-and-memory.md)、`src/shepherd/migrations/016_session_lineage.sql`

## 2026-07-28: A2A 协作的状态机下沉到工具层

- **Status**：accepted
- **Context**：智能体间协作需要明确的回合规则（分配 / 提问 / 回答 / 交付）。仅靠提示词约束类型，模型仍可能发出语义不明的消息，使对话退化为无规则的自由聊天；且双方可无限互相追问。
- **Decision**：工具层按当前对话状态校验拟发送的类型，非法直接拒绝并把错误信息作为上下文回灌，引导模型修正；反馈问询设上限（3 次），达到上限后只允许交付。`done` / `answer` 为终止符。
- **Consequences**：非法回合物理上无法发出；错误信息即引导，不依赖模型记忆规则；协作有确定终点。代价：状态存于运行时，进程重启后计数清零（可接受——上下文同样丢失）。
- **相关**：[智能体间通信契约](contracts/a2a-contract.md)、`src/shepherd/tools/send_message.py`

## 2026-07-12: 流程模板从技能文档解析（而非硬编码）

- **Status**：accepted
- **Context**：最初的流程阶段定义硬编码在代码里，与技能文档中的流程说明形成双份维护——改一处忘一处，且模板不可读、不可审。
- **Decision**：流程阶段从技能文档中的结构化步骤**解析**得出；模板与文档同源；解析失败或模板缺失时，退化为「无阶段 Story」而不是报错中断。
- **Consequences**：编辑模板即编辑 Markdown，同源无二义，模板可读可审。代价：需要解析器与格式约定，格式错误会静默退化（需校验器补位）。
- **相关**：[流程引擎](design/flow-engine.md)、`src/shepherd/process/template.py`、`src/shepherd/flow/templates.py`

## 2026-07-08: 网关重启后恢复「被中断」的会话

- **Status**：accepted
- **Context**：网关重启后会话上下文丢失，原逻辑仅按闲置超时匹配旧会话——把「上次没聊完被打断」与「聊完很久没来」当成同一件事，导致用户刚说过的话在新会话里消失。
- **Decision**：区分两种情形——活跃窗口内直接复用；**超出窗口但未封存的会话判定为「被中断」，主动恢复**（恢复窗口设上限，避免拉回远古会话）。
- **Consequences**：重启不再丢上下文。代价：恢复窗口需要调参，过长会拉回不相关会话。
- **相关**：[会话、上下文与记忆](design/session-and-memory.md)、`src/shepherd/gateway/core.py`

## 2026-07-04: 单库共享记忆

- **Status**：accepted
- **Context**：多实例各自独立记忆库会让用户偏好散落各处、无法形成统一画像；一个实例学到的信息另一个永远不知道；跨实例矛盾检测不可能实现。
- **Decision**：所有实例共享同一份记忆存储；配合共享作用域与跨实例信号层。
- **Consequences**：统一画像、矛盾检测、用户免于重复表达、备份只需管一处。代价：假设实例部署在同一环境；需要物理隔离的场景（隐私合规）须改用外部记忆后端。
- **相关**：[会话、上下文与记忆](design/session-and-memory.md)、`src/shepherd/memory/shared.py`

## 2026-06-30: 任务与需求永不删除，只归档

- **Status**：accepted
- **Context**：删除任务/需求会同时抹掉执行历史——而历史是审计与复盘的唯一依据，也是「同类需求如何被处理过」的知识来源。
- **Decision**：任务与需求不提供删除能力，只提供归档（可恢复）；归档改变状态与可见性，不做数据清理。
- **Consequences**：历史可溯、可复盘。代价：需要归档机制与查询端的过滤约定。
- **相关**：[看板协作](design/kanban-collaboration.md)、[流程引擎](design/flow-engine.md)

## 2026-06-29: 加工层与存储层分离（刻印 / 印记）

- **Status**：accepted
- **Context**：早期设计把闸门提取、画像归纳、周期整理等加工逻辑耦合在存储实现里，结果是**更换记忆后端会一并丢掉框架的加工智能**。
- **Decision**：拆分——**刻印**（记忆引擎：闸门、归纳、整理、感知；框架固定不可替换）与**印记**（存储实现：默认内置，可替换为外部记忆引擎）。
- **Consequences**：更换后端只影响「存在哪」，不影响「怎么提取、归纳、衰减」。代价：两者接口边界必须严格，否则加工逻辑会再次渗入存储层。
- **相关**：[会话、上下文与记忆](design/session-and-memory.md)、`src/shepherd/memory/`

## 2026-06-28: 网关把平台差异下沉到适配器，实例按 profile 隔离部署

- **Status**：accepted
- **Context**：多平台协议差异大（签名、事件结构、发送方式、内容类型）；若适配器共享一个进程与错误域，一个平台的长连接异常会拖垮整体。另需支持不同实例独立运维。
- **Decision**：平台差异全部下沉到适配器（认证、解析、发送、能力差异），核心只依赖统一数据结构；每个实例（profile）使用独立进程与独立平台凭据；共享部署作为设计选项保留（按消息提及分发）。
- **Consequences**：核心不感知平台细节；故障隔离、可独立运维。代价：多进程运维成本更高；共享部署形态需额外处理群聊幂等。
- **相关**：[网关与消息管线](design/gateway.md)、[适配器契约](contracts/adapter-contract.md)

## 2026-06-28: Provider 适配器按模型差异化缓存策略

- **Status**：accepted
- **Context**：不同模型厂商的缓存机制差异极大（字节级前缀缓存 / 显式缓存锚点 / 缓存控制标记 / 无缓存），统一请求策略会白白丢掉成本优势。
- **Decision**：新增 Provider 适配器层，按模型特性组装请求并归一化用量与缓存字段；上下文装配保证系统提示前缀在会话内**冻结不变**；缓存命中率与节省成本对使用者可见。
- **Consequences**：长会话输入成本显著下降。代价：前缀必须绝对稳定——任何动态拼接（时间戳、按需加载的技能全文、工具定义变动）都会让缓存整体失效，这条约束反过来影响上下文设计的自由度。
- **相关**：[适配器契约](contracts/adapter-contract.md)、`src/shepherd/providers/`、`src/shepherd/context/append_only.py`

## 2026-06-27: 流程优先 + 一个任务模型

- **Status**：accepted
- **Context**：没有流程层时，Agent 行为完全靠提示词约束，带来三个问题——任务状态不可见（只存在于对话里）、执行不可验（检查点是否真做了无人校验）、经验不可复用（同类需求每次从零开始）。且流程步骤、看板卡片、需求子任务、审批点若各用一套表与状态机，会出现无法自动同步、依赖关系无法表达。
- **Decision**：需求被实例化为三层结构（Story / Phase / Task）；流程步骤、看板卡片、子任务、审批点**统一为同一任务抽象的视图**，共享「负责人 / 状态 / 检查点 / 依赖」核心字段；阶段推进与完成需通过结构化校验。
- **Consequences**：状态可查、执行可验、模板可复用；跨系统同步不再需要人工搬运。代价：执行者必须显式留下进度痕迹，否则无法推进——这是刻意的强约束。
- **相关**：[流程引擎](design/flow-engine.md)、[看板协作](design/kanban-collaboration.md)

## 2026-06-27: 技能三层分类

- **Status**：accepted
- **Context**：把「规范参考」「某类任务的方法」「多步交付流程」当成同一种技能，会同时踩三个坑：多步流程全文注入系统提示既占预算、模型又不会逐步执行；流程没有执行状态；技能只是文档，没有执行数据，无法迭代改进。
- **Decision**：技能分三层——知识型（告知规则）、能力型（提升某类任务表现）、业务流程（多步交付）。知识与能力型按触发注入系统提示；流程型**不注入**，由流程引擎逐步展开（≥4 步归流程，≤3 步归能力型）。
- **Consequences**：注入预算可控、流程有状态、技能可演进。代价：创建技能时需判断分类，分类错误会导致体验退化。
- **相关**：[技能系统](design/skills.md)、`src/shepherd/skills/`
