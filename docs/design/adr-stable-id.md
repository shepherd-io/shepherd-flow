# ADR 稳定 ID 与一文件一决策（0.8.0 · #339）

> **一句话**：把单文件累积的 [ADR](../ADR.md) 拆成 `docs/adr/ADR-<字母><3 位数字>-<slug>.md` 的**一文件一决策**，给每条决策一个**永不变、永不复用**的稳定 ID；旧条目按**最老优先**确定性映射并逐字保留正文；[ADR.md](../ADR.md) 保留并退役为**索引 + 写作规范**。
>
> **面向读者**：写 ADR 的贡献者、改文档门禁的人、需要按 ID 引用决策的代码与设计文档作者。
>
> **前置阅读**：[文档索引与编辑规范](../README.md#编辑规范)、[提交历史策略](../maintenance/history-policy.md)、[检查器 `scripts/check-docs.sh`](../../scripts/check-docs.sh)（[D] 组现状）。

> 状态：**0.8.0 已落地（一个 PR 内 M1–M5）** —— M1 `scripts/adr.py`（`next` / `new` / `check` / `index` / `dup` / `migrate` / `renumber`，纯函数 `check_tree`）+ `tests/test_adr_tool.py`；M2 一次迁移产物 `docs/adr/`（快照 111 条——设计期基线 107 条，期间新增 4 条；`legacy-mapping.md` / `tombstones.md` / `docs/ADR.md` 新骨架）；M3 `check-docs.sh` [D] 改薄壳委托 + `--selftest` D 组 11 例（4 正 7 负之外再含未迁移/墓碑补齐）+ `.githooks/pre-commit`；M4 文档口径（`docs/README.md`、`AGENTS.md`、`CONTRIBUTING.md`、`docs/ADR.md` 写作规范）；M5 收尾验证（`adr.py check` / `check-docs.sh` / 红线扫描全绿）。展开见 §十。

---

## 零、结论（TL;DR）

1. **稳定 ID = `ADR-<字母><3 位数字>`**，字母 + 编号恒为 **4 字符宽**：`ADR-A001` … `ADR-A999` → `ADR-B001` … `ADR-Z999`。容量 **26 × 999 = 25,974**。**不拓宽成 5 位、不回卷到 A001**；编号部分正则 `^[A-Z][0-9]{3}$`（整 ID `^ADR-[A-Z][0-9]{3}$`）。
2. **一文件一决策**：`docs/adr/ADR-A001-<slug>.md`。目录是**白名单**：只许 ADR 文件 + `legacy-mapping.md` + `tombstones.md`，别的一律判错。
3. **ID 冻结**：上过 `main` 的 ID 不改、不复用、不预分配、无子编号（`ADR-A001.1`、`ADR-A001a` 都非法）。未落地前的冲突靠**改号**解决（不是加后缀）。
4. **`docs/ADR.md` 保留**（不删、不改名）：退役为「索引 + 写作规范」。理由：仓库内 57 行引用它、34 处**按日期**引用某条决策、代码与迁移头注释用 `docs/ADR.md <日期> 条` 定位 —— 留着即零重写；索引带日期列，旧引用继续可查。
5. **迁移 = 一次确定性映射**（oldest-first）：按键 `(日期 ASC, 原文件位置 DESC)` 排序后 `A001` 起顺序分配；结果与源文件 sha256 一起冻结在 `docs/adr/legacy-mapping.md`（107 行，见 §5.1）。`migrate --apply` 是 `(快照, mapping)` 的纯函数，重跑逐字节一致（幂等）。
6. **只改壳、不改决策**：H1 加 ID 前缀、拆出 `ID` / `Date` 字段、`Status` 首词归一（括号里的 note 逐字保留）、`**相关**` 改名 `**Related**`（内容逐字）、相对链接统加一级 `../`（实测 305 条）。**`Context` / `Decision` / `Consequences` 一个字不改**。
7. **取代链机器字段只表达「整条取代」**：`Supersedes` / `Superseded by`（值只允许 ID）；**部分取代**仍写 Status 括号 note + `Related`（基线 8 条「部分取代」散文逐字保留，不改语义；其中 7 条指向另一条 ADR）。互指必双向、禁自指、禁成环；`Superseded by` 恰一个 ID。
8. **字段闭集 + pass-through**：必填 `ID` / `Date` / `Status` / `Context` / `Decision` / `Consequences` / `Related`；可选 `Supersedes` / `Superseded by` / `Tags`；**未知 `- **…**` bullet 一律保留、不报错**（未来加字段不被检查器锁死）；`<TODO` 未填 = 判错。
9. **一个实现**：`scripts/adr.py`（单文件、**只用标准库**、无状态、无计数器文件）—— `next`（即 `--next`）/ `new` / `check` / `index` / `dup` / `migrate` / `renumber`。`next` = 「目录 ∪ tombstones」里最大 `(字母, 编号)` + 1；空目录 → `A001`；`Z999` 已用 → **退出 2 报错**（不拓宽、不回卷）。
10. **门禁改造**：`scripts/check-docs.sh` 的 [D] 组从「单文件日期非递增」改成「**ADR 记录结构检查**」，实现**委托** `python3 scripts/adr.py check`（规则 R1–R12 见 §7.4）；`--selftest` 增补 8 个负样本；新增 `.githooks/pre-commit`（只查已暂存的 ADR 变更）；`.github/workflows/docs-check.yml` 不动（它本来就跑 check-docs）。
11. **容量与时间**：25,974 条；当前速度（12-21 的 89 条 → 12-28 的 107 条，7 天 +18 条 ≈ 2.6 条/天）约够 **27 年**。用尽时另立新前缀设计（如 `ADR2-`），**不在本方案上拓位数**。
12. **纯文档、可回滚**：迁移是**单 commit 文档改动**（不碰 `src/`、迁移号、契约、配置、运行时），`git revert` 可完整还原；一旦有新格式条目落地，改走前向修正（revert 会丢新条目）。

---

## 一、问题（#339 现状与量测）

### 1.1 现状：一份文件装下全部决策，标题只有日期

`docs/ADR.md` 是**单个 append-only 文件**：每条决策是一个 `## YYYY-MM-DD: 标题` 二级标题，正文是五段固定 bullet（`Status` / `Context` / `Decision` / `Consequences` / `相关`），条目之间用 `---` 分隔，整份文件**倒序累积（最新在上）**。

### 1.2 量测（基线：迁移前的 `docs/ADR.md`，2026-12-28）

| 指标 | 数值 |
|---|---|
| 文件体积 / 行数 | 313,811 字节（≈306 KiB）/ 1,443 行 |
| 条目数 | **107 条**（issue #339 立项时 89 条 / ~222 KB；7 天 +18 条） |
| 日期区间 | 2026-06-27 … 2026-12-28 |
| 同日多条 | 最挤的一天 10 条（2026-12-12）；2026-11-29、2026-11-28 各 6 条 |
| 最长条目 | 37 行 / 2.9 KB（均值 13 行）——**0 条**触及 120 行 / 10 KB 拆分线 |
| 条目内相对链接 | 305 条：`design/` 230、`contracts/` 49、`security/` 8、`../` 5、`api/` 5、`postmortem/` 3、`maintenance/` 1、裸文件名 3、纯锚点 1 |
| 引用这份文件的行 | 57 行（`docs/` 21 + 代码/脚本/测试 36，其中 `check-docs.sh` 自身 9） |
| **按日期**引用某条决策 | 34 处（文档 19 + 代码/测试/迁移头注释 15），形如「ADR 2026-11-26」「见 `docs/ADR.md` 2026-10-08 条」 |
| 仓库内 `ADR.md#<锚点>` 链接 | **0 处**（无锚点依赖） |
| 条目里 `Status` 值的写法 | 首词：99 `accepted`、4 `proposed`、4 `superseded by …`（后者的括号 note 里多注明「部分仍有效 / 仅某部分被取代」）；另有 8 条在 `accepted` / `proposed` 的 note 里写「部分取代 / 部分被 … 取代」（7 条指向另一条 ADR） |
| 额外 bullet 字段 | 5 条有（`被否决的备选` 2、`后续…` 3）——迁移必须原样保留 |

> **条目数不写死**：#339 立项写 89 条、任务背景写 104 条、实测 107 条 —— 数字一直在长。迁移的锚不是「N 条」，而是**源快照的 sha256 + mapping 表行数**（§5.1）；本文出现的数字都是 2026-12-28 的基线量测。

### 1.3 根因（三条）

1. **决策没有稳定标识符** —— 标题靠日期 + 自由文本。同日 10 条时「ADR 2026-12-12」指向 10 条里的哪一条要靠人读；改标题就改掉了引用；代码注释里那句 `docs/ADR.md 2026-11-26 条` 无法被机器校验。
2. **一份文件承载 107 条并持续增长** —— 每次追加都改同一份 306 KiB 的文件：合并冲突热点、diff 噪声、无法按条 review；检索只能全文搜。
3. **没有机器判据** —— `check-docs.sh` 的 [D] 组只检查「日期非递增」。ID 是否存在、是否唯一、取代链是否两端都在、引用是否指到不存在的条目，**一个都查不了**。

### 1.4 为什么不是「继续往单文件里追加」

- 给现有单文件加 ID 字段：仍是单文件（冲突热点 / 体积 / 无法按条 review 都没解决），且没有东西强制 ID 唯一与取代链闭环。
- **一文件一决策**才是 #339 的目标形态：一条决策一个文件、一个 ID、一个可校验的壳。

---

## 二、口径与不变量

- **I1 宽度永不拓宽**：ID 恒 4 字符宽（字母 1 + 数字 3）。`A999` 之后是 `B001`，**不是** `A1000`；`Z999` 是最后一号。
- **I2 ID 冻结**：ID 一旦进 `main` ⇒ 不改、不复用、不预分配、无子编号。改号只允许发生在**该 ID 从未进过 `main`** 之前（§3.4）。
- **I3 一文件一决策**：一个 `ADR-…md` 文件恰含一条决策；取代是**整条**的（新文件 + 旧文件 `Status: superseded` + 双向指认）。
- **I4 不丢决策、不改语义**：迁移逐字搬运 `Context` / `Decision` / `Consequences` 与全部 note；只改「壳」（H1、字段名、链接层级、Status 首词）。已 accepted 的决策**语义不变**。
- **I5 日期是事实不是顺序**：`Date` = 决策**被记录/接受**的那天，迁移时从旧 `## YYYY-MM-DD:` 标题原样取。迁移期用 `Date` 决定**第一次**分配顺序（oldest-first），分配完 `ID` 即定序、不再用日期排序；新条目不得回填旧日期（R9）。
- **I6 判不了就判错**（fail-closed）：缺字段、ID 不匹配、取代链单向、索引过期、序号有洞、`<TODO` 残留 ⇒ 判错。宁可挡住也不放过。
- **I7 单实现**：ID 分配、校验、索引生成、迁移**只**在 `scripts/adr.py` 一处实现；`check-docs.sh` 的 [D] 组是它的**薄壳**（委托 + 统一输出格式），不写第二份解析。
- **I8 纯文档**：不改 `src/`、不改迁移号、不改 API 契约、不新增配置键 / 环境变量 / Python 依赖、不动运行时。

---

## 三、ID 方案

### 3.1 语法与形状校验

```
ID          := "ADR-" letter 3digit
letter      := "A".."Z"            （大写单字母；不是分类、不是年代、无语义）
3digit      := "001".."999"        （固定 3 位、零填充；000 非法）
```

- 整 ID 正则：`^ADR-[A-Z][0-9]{3}$`；编号部分：`^[A-Z][0-9]{3}$`。
- **拒收**（每条都要有负样本）：`ADR-AA001`（多字母）、`ADR-a001`（小写）、`ADR-001`（无字母）、`ADR-A000`（编号 0）、`ADR-A001.1` / `ADR-A001a`（子编号）、`ADR-A01`（两位）、`A001`（缺前缀）。
- 比较 `(字母, 编号)` 的字典序即**分配序**（`A001 < A002 < … < A999 < B001 < … < Z999`）—— 这就是「ID 可排序」的全部含义；**时间仍以 `Date` 为准**，ID 序只是记录序。

### 3.2 进位与容量

- 编号在同一字母块内 +1：`A001 → A002 → … → A999`。
- **唯一一次进位**：`A999` 之后 `B001`；同理 `B999 → C001`。
- 容量 **26 × 999 = 25,974**。末号 `Z999` 用掉后没有下一号：`next` **退出 2** 并打印「容量用尽（Z999）：不拓宽宽度、不回卷；另立新前缀设计」。
- 为什么不拓宽：ID 宽度一变，所有正则、排序、文件名宽度、本设计的校验全部作废；为什么不回卷：回卷等于复用。用尽概率≈27 年后（§零.11），届时另立新前缀（`ADR2-`）是**新设计**，不在本方案里预留分支。

### 3.3 分配算法（`next`）

```
candidates = { docs/adr/ADR-*.md 文件名里的 (letter, number) } ∪ { tombstones.md 里的 (letter, number) }
若 candidates 为空          → "A001"
否则 (L, N) = max(candidates)
     N < 999                → f"{L}{N+1:03d}"
     N == 999 且 L < "Z"    → f"{nextLetter(L)}001"
     L == "Z" 且 N == 999   → 报错退出 2
```

- **没有计数器文件**（如 `.adr-next`）：每次分配都改它 ⇒ 每条新 ADR 的 PR 都在同一行冲突。分配只看「现有文件 + 墓碑」，是**纯函数输入**。
- **不预分配**：ID 只在「文件存在的同一个提交」里诞生。散文里写下的 `ADR-B001`（还没文件）**不占号**，也不会被 `next` 看见。
- **不看时钟**：`next` 与日期无关（同日多条目自然拿连续号）。

### 3.4 并发与冲突（改号只在落地前）

- 两个分支各自 `next` 都拿到 `ADR-A108`：**先合并者冻结**，后到者的 PR CI 在**合并态**上跑到「同一 ID 两个文件」⇒ 判错。
- 后到者的处置：**改号**（`adr.py renumber ADR-A108 ADR-A109`，或手改 3 处：文件名 / H1 / `ID` 字段 + 同分支内的引用），然后过 CI。改号**不允许**触碰已上 `main` 的 ID —— 工具先查 `origin/main` 树，命中就拒绝（退出 2）。
- 仓库层面没有任何「占位 / 预分配 / 加锁」：并发靠 CI 的重复检查兜底，成本是一次 renumber。

### 3.5 字母无语义

- 字母块**只是容量块**：不表示类别（审批 / 身份 / 网关…）、不表示年代、不表示稳定纪元。分类靠 `Tags`（§4.2）。
- 否决「按类别分配字母段」：类别会变、跨类条目遍地（#405 一条同时触及审批 / 身份 / 项目归属）、读的人会从字母反推含义（猜错就误读）。

---

## 四、文件形态与字段

### 4.1 路径、命名、目录白名单

- 路径：`docs/adr/ADR-A001-<slug>.md`。
- 文件名：`^ADR-([A-Z])([0-9]{3})-([a-z0-9]+(-[a-z0-9]+)*)\.md$`。
- **slug**：小写 ASCII kebab，1–5 段，总长 ≤ 40；不用版本号/日期；不做拼音全拼堆砌；文件主干（`ADR-A001-<slug>`）≤ 60 字符。
- **目录白名单**（R1）：`docs/adr/` 下只许 `ADR-<字母><3 位>-<slug>.md`、`legacy-mapping.md`、`tombstones.md`。多出的文件（散落草稿、`ADR-A001.md` 缺 slug、`2026-10-08-xxx.md` 日期名、副本 `xxx copy.md`）一律判错。

### 4.2 文件头字段

机器字段（闭集，**英文名**，与既有 `Status` / `Context` / `Decision` / `Consequences` 一致）：

| 字段 | 必填 | 值 | 说明 |
|---|---|---|---|
| `ID` | ✅ | `ADR-A001` | 必须等于文件名里的 ID（R2） |
| `Date` | ✅ | `YYYY-MM-DD` | 原决策日期（I5） |
| `Status` | ✅ | 首词 ∈ `proposed` / `accepted` / `superseded` / `deprecated` | 之后可跟**括号 note**（自由文本，逐字保留，不校验） |
| `Supersedes` | 可选 | ID 列表（逗号分隔） | **整条**取代了哪些旧条（可多条） |
| `Superseded by` | 可选 | **单个** ID | 被哪条**整条**取代 |
| `Related` | ✅（可空） | 散文 + 链接 + 可选 ADR ID token | 原 `**相关**` 字段**改名**而来，内容逐字 |
| `Tags` | 可选 | 小写 kebab 标签，逗号分隔 | **开放词表**；迁移**不回填**（不编造元数据） |

- `Context` / `Decision` / `Consequences`：必填三段，**内容格式不变**。
- **pass-through**：任何其它 `- **…**：` bullet（如现状的 `被否决的备选`、`后续（2026-10-12 补正）`）**原样保留、不报错**；检查器只校验上表与必填三段。
- **`相关` → `Related`**：只改字段名，不合并两套概念（否决「保留 `相关` 再加 `Related`」：同一个意思两个字段，早晚分叉）。`Related` 里的 `ADR-[A-Z][0-9]{3}` token 必须解析到现有 ADR（R7）；散文与相对链接交给 `check-docs.sh` [A] 与 [C]。
- **取代链只表达整条取代**（#339 的「whole-entry supersede only」）：Status 首词**照条目自身的声明**归一（基线 4 条 `superseded by …` → `Status: superseded` + `Superseded by`；note 里「部分仍有效」逐字保留，不替它改判）；只在 note 里写「部分取代 / 某部分被取代」的 8 条**不填机器字段**（Status 保持原首词，目标 ID 只记 `Related`；其中 7 条指向另一条 ADR）。`Superseded by` 恰 1 个（一条 ADR 不会被两条整条取代 —— 多条并存是链，不是多父）。`Supersedes` 可列多个（基线里两条旧条指向同一条新条）。

### 4.3 文件骨架

```markdown
# ADR-A001: 技能三层分类

- **ID**：ADR-A001
- **Date**：2026-06-27
- **Status**：accepted（← 可带括号 note，逐字保留）
- **Supersedes**：ADR-A0xx            ← 可选；整条取代了谁
- **Superseded by**：ADR-A0yy         ← 可选；被谁整条取代（⇒ Status 必为 superseded）
- **Related**：ADR-A0zz、[审批与风险分级](../design/approval.md) §4.5
- **Tags**：skills, classification      ← 可选

- **Context**：…
- **Decision**：…
- **Consequences**：…
```

（`←` 注释只出现在本骨架示例里；真实文件不得留 `<TODO`。）

### 4.4 取代链与指针规则（机器判据）

- `Superseded by` 存在 ⇔ `Status: superseded`（缺一即错）。
- `Supersedes` 存在 ⇒ `Status` ∈ {`accepted`, `superseded`}（`proposed` 不能取代已接受的决策）。
- **互指**：`A.Superseded by = B` ⇔ `B.Supersedes ∋ A`；单向 ⇒ 判错并同时报出两侧。
- **禁自指**；沿 `Superseded by` 走若回到自身（环）⇒ 判错。
- `Superseded by` / `Supersedes` 的目标必须**存在**（不能指墓碑、不能指未落地的号）。
- `Related` 是**单向**指针（不要求互指）；目标存在即可。

### 4.5 拆分提示（不阻断）

- 单文件 > **120 行** 或 > **10 KB** ⇒ `adr.py check` 输出 `[i]` 提示：「本条已超规模：优先**整条取代**（新 ID + 旧条 `Status: superseded`）；**不要**加子编号、不要拆成 `ADR-A001-1.md`」。
- 阈值**只提示不判错**（`[i]`，退出码仍 0）；计数口径 = 文件总行数 / 文件字节数。
- 现状：107 条里 **0 条**超阈（最长 37 行 / 2.9 KB）⇒ 迁移不触发提示；阈值只约束未来。
- 为什么禁子编号：子编号让「一条决策」变成树，ID 不再等宽、排序不再简单、取代链出现父子二义；拆分的正确姿势是**新的整条决策**并指认旧的。

---

## 五、旧条目迁移（确定性映射）

### 5.1 源快照与可复算

- **源** = 迁移前最后一个提交里的 `docs/ADR.md`（迁移 PR 的父提交）。**不写提交哈希**（[编辑规范](../README.md#编辑规范)第 7 条）；锚用**内容哈希**：`legacy-mapping.md` 头部记录 `源 sha256` + `条目数` + `日期区间` + `分隔符/字段清单`。
- 任何人对同一快照重跑 `migrate --plan` 都得到**逐字节相同**的 mapping（slug 在 mapping 里，是输入不是输出）。
- `migrate --apply` 的输入 = (源快照, mapping 文件) → 输出 = `docs/adr/*.md` + 新 `docs/ADR.md` 索引块 + `legacy-mapping.md` + 空 `tombstones.md`；**纯函数、幂等**（第二次跑零 diff，退出 0）。
- 失败**不落盘**：先算完全部产物在内存，再统一写；中途任何断言失败（段缺失、`###` 子标题、找不到取代目标、链接重写后不可解析）⇒ 退出 2，目录不动。

### 5.2 排序规则（oldest-first）

```
key(entry) = (Date ASC, 原文件中的块序号 DESC)
```

- **主键 `Date` 升序**：最老的拿 `A001`，一眼对得上「ID 序 = 时间序」（#339 的默认建议）。
- **同日并列的次序**：文件是「最新在上」累积的，所以**同一日期里位置越靠下 = 写得越早** ⇒ 取块序号**倒序**（下 → 上）。
- 为什么不用「块序号正序」：那会把同日**最新**写的那条发到更小的号，破坏「ID 序 = 记录序」。
- 为什么不用「标题字母序 / 哈希序」：与时间脱钩，读者无法从号推年代，且哈希撞号要额外处理。

分配结果（基线 107 条）：`A001`（2026-06-27，最老）… `A107`（2026-12-28，最新）。同日样例：2026-12-12 的 10 条占据连续的 10 个号，**文件里最靠下的那条号最小**。

### 5.3 slug 取值

- slug **不是** ID 的一部分，不参与确定性排序；它是人读的提示词。
- 迁移时逐条从标题里取关键英文标识符（`profile-registry`、`approval-scope`、`carrier-db` 之类）或语义译名，**记录在 mapping 里**；重跑按 mapping 输出，不重算。
- 规则：小写 ASCII kebab、1–5 段、≤ 40 字符；同一目录内**唯一**（撞了就在 mapping 里改，工具不自动消歧）。

### 5.4 逐字保留与「壳层改写」清单

**只做下面这些机械改写**（可机器核对；除此之外一字不改）：

1. `## YYYY-MM-DD: <标题>` → 文件 H1 `# ADR-A001: <标题>` + `- **ID**：ADR-A001` + `- **Date**：YYYY-MM-DD`；标题文本**逐字**（含 `#339` 之类 issue 号、含 `——` 及后文）。
2. `- **Status**：<首词>…` → 首词归一（§5.5），括号 note **逐字**。
3. `- **相关**：…` → `- **Related**：…`，冒号后**逐字**。
4. **相对链接统加一级 `../`**：条目从 `docs/` 移到 `docs/adr/`，深度 +1。规则：非 `http(s)://`、非 `mailto:`、非纯 `#锚点` 的链接目标一律前缀 `../`（`design/x.md → ../design/x.md`、`../CONTRIBUTING.md → ../../CONTRIBUTING.md`、`architecture.md → ../architecture.md`）。基线实测 305 条命中此规则；重写后必须 0 死链（`check-docs.sh` [A] 复核）。
5. 条目间的 `---` 分隔行**删除**（一文件一条，不再需要分隔）；文件末尾单换行。
6. **不动**：`Context` / `Decision` / `Consequences` 正文、反引号里的代码路径（仓库相对路径与文件深度无关）、额外 bullet（`被否决的备选` / `后续…`）、issue 号、日期写法。

### 5.5 Status 归一与取代链解析

- 首词闭集：`accepted`（99）/ `proposed`（4）/ `superseded`（4，原写法 `superseded by …`）/ `deprecated`（0）。首词**只做映射**，不重写括号 note。
- **尊重条目自身的声明**：4 条以 `superseded by …` 开头的条目全部归一为 `Status: superseded` + `Superseded by: <目标 ID>`（目标条补 `Supersedes`）。其中 3 条的括号 note 写着「部分仍有效 / 仅某部分被取代」——**不替条目改判**（判成 `accepted` 等于改语义，违反 I4）：note 逐字保留，读的人照样看到哪部分还活着。`superseded` 的语义是「不再作为该主题的现行口径入口」，现行口径沿 `Superseded by` 去新条看。
- **解析目标要人判**：mapping 文件里带一张**取代解析表**，逐行 `旧条 → Status 首词 → 目标 ID → 依据（被引标题 / 日期）`。基线的 4 行：
  - 2 条 note 只给标题（`superseded by「<标题>」`）—— 按标题查 mapping；
  - 2 条给 `日期 + 标题`（`superseded by <日期>「<标题>」`）—— 按 `(日期, 标题)` 查；
  - 实测已有一处：**引用方转述了标题**（year 编号/引号嵌套对不上），按标题**精确匹配查不到** ⇒ 只能由解析表指认。这正是「表要人填、工具不猜」的证据。
- **部分取代（只写在 note 里）不填机器字段**：8 条 `accepted` / `proposed` 条目的 note 写「第 2、3 点由 … 取代」「部分被 … 取代」「主键部分 superseded by …」（7 条指向另一条 ADR、1 条指向设计文档）：Status 保持原首词，note 逐字，指向的 ADR 只记进 `Related`。
- **解析不出目标 ⇒ 迁移中止**（退出 2，列出哪条哪句），不猜、不跳号。
- 迁移后 `adr.py check` 的互指规则（§4.4）立刻复核这批解析结果：4 组 `Superseded by` ⇔ `Supersedes` 必须两端都在（基线里两个旧条指向同一条「生命周期与执行 Flow 分离」，那条的 `Supersedes` 列两个 ID）。

### 5.6 旧锚点与旧引用的兼容

- **仓库内 `ADR.md#<锚点>` = 0 处**（实测），因此不承诺保留 GitHub 自动生成的标题锚点。需要稳定定位的外部链接改指 `docs/adr/ADR-A0xx-<slug>.md`（**ID 即锚点**）。
- `docs/ADR.md` 仍在 ⇒ 57 行「指向这份文件」的引用与 `check-docs.sh` [C] 的指针全部照旧可解析。
- 34 处**按日期**引用（「ADR 2026-11-26」「`docs/ADR.md` 2026-10-08 条」）**本轮不批量改写**：索引带 `Date` 列、`legacy-mapping.md` 有 `日期 → ID` 表，按日期仍可查到；同时索引给每一行加 `<a id="d-<Date>"></a>`（同日多条加 `-2`、`-3` 后缀），让「日期 + 序号」也能落到具体条目。改写这些散文引用列为后续可选清扫（§十一）。

### 5.7 旧 `docs/ADR.md` 的去向

**保留并退役为「索引 + 写作规范」**（同文件、同路径，不改名不删除）：

- 保留「为什么记录」（逐字）+ **重写**「格式 / 规则 / 怎么写 / 怎么找」四节（新形态）；
- 正文条目**全部移出**（迁到 `docs/adr/`），文件里只留一块**生成式索引**（§6.1）。

否决的备选：
- **删除 ADR.md** —— 57 行引用断、`check-docs.sh` [B] 映射表的 `ADR.md` 行失效、外部书签 404；还得再造一个重定向页。
- **删除 + 重定向 stub** —— stub 一样要保留文件，还得解释「为什么是空壳」；索引比 stub 有用。
- **整份自动生成（含规则文本）** —— 规则是散文，塞进生成器模板等于把文档藏进代码。
- **索引里嵌正文摘要** —— 单文件体量复活，等于没拆。

---

## 六、`docs/ADR.md`：索引 + 写作规范

### 6.1 生成式索引块

- 位置：`docs/ADR.md` 末尾，用两个标记夹住，**标记外手写、标记内只由工具写**：

```markdown
<!-- ADR-INDEX:START -->
| ID | 日期 | 标题 | 状态 |
|---|---|---|---|
| ADR-A107 | 2026-12-28 | … | accepted |
| ADR-A106 | 2026-12-28 | … | accepted |
| … | … | … | … |
| ADR-A001 | 2026-06-27 | … | accepted |
<!-- ADR-INDEX:END -->
```

（上面只是形状示意：真实索引里 **ID 列是相对 `docs/ADR.md` 的 Markdown 链接** —— 显示文本是 ID，链接目标是 `adr/ADR-A107-<slug>.md`，所以 `check-docs.sh` [A] 组天然校验「索引指向的文件存在」。）

- **倒序（新在上）**：沿用旧规则「最新在上」的阅读习惯；每行 ID 链接到文件，日期可被 `rg` 搜到，`<a id="d-2026-11-26"></a>` 锚点让旧的按日期引用有着落。
- **生成**：`adr.py index` 重写标记之间；**校验**：`adr.py check` 逐字节比对（过期 ⇒ 判错并提示跑 `adr.py index`）。
- 标题里的 `|` 转义为 `\|`；状态列写首词，`superseded` 追加 `→ ADR-A0yy`。
- 为什么不按日期排而按 ID 排：ID 一次性代表了「记录序」，且避免同日并列时索引自身变成需要「找哪条更新」的谜题（同日并列在索引里就是连续号）。

### 6.2 写作规范（新 `docs/ADR.md` 的章节骨架）

1. **为什么记录**（逐字保留）
2. **怎么找一条决策**（新增）：按 ID 直接打开 / 按日期查索引与 `docs/adr/legacy-mapping.md` / 按状态筛 / 按标签 `rg -l '^\*\*Tags\*\*:.*approval' docs/adr` / 沿取代链往上追（`Superseded by` 正反向）。
3. **怎么写一条决策**（新增）：`python3 scripts/adr.py next` → `adr.py new <slug>` → 填 `Context/Decision/Consequences` → `adr.py check` → `bash scripts/check-docs.sh` → PR。取代流程：新条 `Supersedes` + 旧条 `Status: superseded` + `Superseded by`（同一个 PR 内两边都改）。
4. **格式**（新骨架 + 字段表 + 规则 + **校验要求**摘要；读者不用读本设计就知道什么会被拦）。
5. **规则**：ID 冻结 / 一文件一决策 / 整条取代 / 不预分配 / 不回填日期 / **拆分提示 120 行或 10 KB，禁子编号**。
6. **索引**（生成块）。

### 6.3 `legacy-mapping.md` 与 `tombstones.md`

- `docs/adr/legacy-mapping.md`（迁移产物、**冻结**）：
  - 头部：源 sha256、条目数、日期区间、排序规则、slug 规则、生成方式（「由迁移脚本一次生成，之后**只读**，不随新条目更新」）；
  - 主表：`ID | 日期 | 原标题 | slug`（107 行，按 ID 升序）；
  - 取代解析表（§5.5）。
- `docs/adr/tombstones.md`（**追加式**墓碑表）：`ID | 退役日期 | 原因 | 替代`。
  - 用途：让「**永不复用**」可被机器验证 —— `next` 会把墓碑计入候选，`check` 允许序号空洞**仅当**被墓碑覆盖。
  - 触发条件：只允许在「`main` 上已存在的 ADR 文件被移除」时写一行（正常流程**不删**：`deprecated` / `superseded` 都是留在原地的状态）。
  - 迁移时建立**空表**（只有表头）—— 基线没有退役条目（#339 的 non-goal：不归档、不删除、不截断）。

---

## 七、工具：`scripts/adr.py`

### 7.1 总览

单文件、**只用 Python 标准库**、无状态、无网络、无计数器文件；`python3 scripts/adr.py <cmd>`（也接受 `--<cmd>` 写法的 `--next` 等价形式）。

| 子命令 | 作用 | 写盘 |
|---|---|---|
| `next`（`--next`） | 打印下一个 ID（§3.3） | 否 |
| `new <slug>` | 分配 `next` + 生成骨架到 `docs/adr/ADR-…-<slug>.md` | 是 |
| `check`（`--check`；`--staged`；`--selftest`） | 跑规则 R1–R12（§7.4），输出 `[ok]` / `[i]` / `[X]`；`--selftest` 用内存 fixture 跑正负样本（不读仓库） | 否 |
| `index` | 重新生成 `docs/ADR.md` 索引块 | 是 |
| `dup` | 复制 / 近似重复报告（§7.6，只报告不改退出码） | 否 |
| `migrate --plan` / `--apply --mapping <path>` | 一次性迁移（§5.1） | plan: 否 / apply: 是 |
| `renumber <old> <new>` | 改号（仅限未上 `main` 的 ID，§3.4） | 是 |

退出码统一：`0` 通过 / `1` 判错（有 `[X]`）/ `2` 用法或环境错误（含「容量用尽」「尚未迁移」「已上 main 不可改号」）。

### 7.2 `next` 与 `new`

- `next`：只读目录 + 墓碑，打印 1 行 ID（如 `ADR-A108`）；空目录 `ADR-A001`；`A999` 后 `ADR-B001`；`Z999` 用掉后退出 2。**不写任何文件**（不「占号」）。
- `new <slug>`：校验 slug 与唯一性（同名文件存在 ⇒ 退出 2）；要 `next`；按 §4.3 骨架落盘，`Status: proposed`、正文留 `<TODO: Context>` 等哨兵（⇒ `check` 会拦住未填完的文件，防止半成品进 PR）；**不 git add / 不 commit**（提交由作者做）。`--date` 只接受今天（拒绝回填，R9）；`--title` 可选（缺省用 slug 占位并留 `<TODO`）。

### 7.3 `check` 的输入层（纯函数）

- 内核是 `check_tree(files: Mapping[str, str]) -> Report`（只吃「路径 → 文本」）。
- 三种输入源共用同一内核：① 工作树目录（默认）；② `--staged`：从 git index 取 `docs/adr/**` 与 `docs/ADR.md` 的 blob（`git show :<path>`）+ 未改文件取工作树 ⇒ **pre-commit 检查的是「将要提交的内容」**，不是工作树；③ `--selftest` 的内存 fixture。
- 纯函数 ⇒ `check --selftest` 可离线构造正负样本（8 负 + 3 正，§8.3），不依赖真实仓库状态。

### 7.4 规则 R1–R12

| # | 判据 | 违例处置 |
|---|---|---|
| R1 | 目录白名单 + 文件名正则（§4.1） | `[X]` 退出 1 |
| R2 | H1 `# ADR-XXXX: <标题>`、`- **ID**` 字段、文件名三处 ID 相同 | `[X]`（报三处实际值） |
| R3 | 唯一：同 ID 两文件、归一化标题完全相同、正文（`Context+Decision+Consequences`）sha256 相同 | `[X]`（重复 / 复制） |
| R4 | 必填字段齐全（`ID/Date/Status/Context/Decision/Consequences/Related`）；`Date` 是合法日历日；无 `<TODO` 残留 | `[X]` |
| R5 | `Status` 首词 ∈ 闭集（§4.2）；`superseded` 后必须有 `Superseded by` | `[X]` |
| R6 | 取代链：`Superseded by` 恰 1 个 ID；`Supersedes` 仅在 `accepted`/`superseded` 出现；**双向互指**；禁自指；禁环；目标必须存在 | `[X]`（同时报两侧） |
| R7 | 结构化字段里的 `ADR-[A-Z][0-9]{3}` token 全部解析到现有文件；形状不合法（小写/多字母/子编号）单独报错 | `[X]` |
| R8 | 序号连续：最小 `A001`、相邻无空洞（空洞仅可由墓碑补齐） | `[X]`（报缺号） |
| R9 | ID 升序 ⇒ `Date` 非递减（同日并列允许） | `[X]`（报相对两条） |
| R10 | `docs/ADR.md` 索引块与 `index` 输出逐字节一致；索引链接指向的文件存在 | `[X]`（提示跑 `adr.py index`） |
| R11 | `tombstones.md` 行格式；墓碑 ID 形状合法、文件确实不存在、不被复用 | `[X]` |
| R12 | 单文件 > 120 行 或 > 10 KB | `[i]` **仅提示**（退出码不变） |

补充：
- `docs/adr/` 不存在（或 `docs/ADR.md` 缺索引标记）⇒ `[X]`「尚未迁移或被误删」（fail-closed，不给「0 条 = 通过」的假绿）。
- 散文（非结构化字段）里出现的 `ADR-…` 形状字符串**不校验**（设计文档 / 模板里需要例子）；只有字段值与索引受 R7/R10 约束。
- 输出约定与 `check-docs.sh` 一致：`  [ok] …` / `  [i] …` / `  [X] …`，末尾一行汇总（如 `ADR 记录 107 条 · 规则 12 组`）。

### 7.5 `index`

- 读全部 `docs/adr/ADR-*.md`，取 `ID / Date / H1 标题 / Status`（+ 取代目标），按 `(字母, 编号)` **倒序**生成索引表；只替换 `docs/ADR.md` 两个标记之间的内容，标记外不动；幂等。
- 索引带 `<a id="d-<Date>"></a>` 锚点行（同日多条 `-2`、`-3`，按 ID 升序编号）——让「按日期」的老引用能落到具体条目。

### 7.6 `dup`（复制 / 重复检测）

- R3 已覆盖的三条**判错**：同 ID、归一化标题相同、正文哈希相同（归一化 = 去 ID 前缀、去标点、压缩空白、casefold）。
- `dup` 子命令额外给**近似重复报告**（不改退出码）：标题 token Jaccard ≥ 0.8 的条目对；`Context` 首段 Jaccard ≥ 0.8 的条目对；逐对列「ID + 标题 + 分值 + 建议（是不是该整条取代旧条，而不是新写一条）」。
- 与 `.github/workflows/dup-check.yml`（jscpd 标记级代码查重）**无关**：ADR 重复检测不走 jscpd、不需要 node；本期也不在本地跑 jscpd。

### 7.7 `migrate`

- `--plan`：读源快照，输出 mapping（stdout 或 `--out <path>`），不写仓库。
- `--apply --mapping <path>`：校验 mapping 头部 sha256 与源快照一致、条目数一致、slug 合法且唯一、取代解析表完整 ⇒ 在内存算出全部产物 ⇒ 统一写盘（`docs/adr/*.md`、`legacy-mapping.md`、`tombstones.md`、`docs/ADR.md` 新骨架含索引块）；写前要求 `docs/adr/` 不存在或为空（非空 ⇒ 退出 2，防覆盖）；幂等（第二次 0 diff）。
- 为什么 Python 而不是 bash：`check-docs.sh` 目前纯 bash + grep/awk；把 107 个文件的字段解析、UTF-8 中文 note 保真、索引生成、逐字节比对塞进 bash 会变成第二套难测的解析器。项目本身要求 `python3`（CI runner 自带；不加新依赖，不装包）。

---

## 八、门禁与 CI 适配

### 8.1 `scripts/check-docs.sh` [D] 组改写

现状 [D]：抓 `docs/ADR.md` 的 `^## YYYY-MM-DD:` 序列，要求日期非递增。

**迁移后它必然误绿**：新 `docs/ADR.md` 没有日期型二级标题 ⇒ 计数 0、`bad=0`、输出「ADR 条目 0 条 … [ok]」。因此 [D] 必须在**迁移同一个 PR** 内改写：

- 新 [D] 名：**ADR 记录结构（ID · 唯一 · 序号 · 取代链 · 索引同步）**；
- 实现：**薄壳**，跑 `python3 "$SCRIPT_DIR/adr.py" check --root "$root"` 并透传退出码（脚本路径取**检查器自己的目录**，不是 `$root` —— 这样 `--selftest` 的临时 fixture 也能跑真脚本）；输出沿用 `  [ok] / [i] / [X]` 风格；
- 旧「日期非递增」判据**退役**：它的意图（新在上、可读的时间序）由「索引由工具生成、倒序」+ R8/R9（ID 序 = 记录序、ID 升序 ⇒ 日期非递减）取代，且比人眼比对更强；
- 失败提示保留「可复制的修法」风格（例：`缺号 ADR-A0xx：跑 python3 scripts/adr.py next 复核；不要手改序号`）；
- 脚本头注释、`--help`、`--selftest` 的计数行同步更新。

### 8.2 其余三组的影响

- **[A] 相对链接零死链**：`find docs -name '*.md'` 本就**递归**，`docs/adr/*.md` 与两个新文件自动纳入；迁移后 0 死链是硬验收（305 条链接重写后必须全绿）。
- **[B] 映射完整性**：`docs/README.md` 映射表补一行（新设计文档 ↔ `scripts/check-docs.sh`、`.github/workflows/docs-check.yml`、`.githooks/pre-push`，均为现有路径）；`ADR.md` 那一行照旧（文件还在）。`docs/adr/` 是文档数据不是源码，**不**进代码列（否则以后新增一个 ADR 文件就会被「模块未登记」误伤）。
- **[C] 反向指针可解析**：不动。口径补充（写进 `docs/adr/` 外围文档，不改检查器）：**新**代码注释指决策优先写 `docs/adr/ADR-A0xx-<slug>.md`（ID 稳定）；旧的 `docs/ADR.md <日期>` 与 `docs/ADR.md` 链接继续可解析，不强制改写。

### 8.3 `--selftest` 增补（8 个负样本 + 3 个正样本）

正样本：最小合法树（1 条 accepted + 1 条 superseded 互指 + 索引同步）⇒ 退出 0；空目录（未迁移）⇒ 退出 1；墓碑补齐空洞 ⇒ 退出 0。

负样本（各构造一个，断言输出关键字 + 退出 1）：重复 ID（两文件同 ID）、ID 三处不一致、`Superseded by` 单向无互指、`superseded` 缺 `Superseded by`、索引过期、序号空洞无墓碑、ID 形状非法（`ADR-AA001` / `ADR-A001.1`）、日期倒挂（ID 更大但日期更早）。

fixture 做法：`mk_fixture` 增建 `docs/adr/` 与 `docs/ADR.md` 索引块；[D] 组用 `$SCRIPT_DIR/adr.py check --root <fixture>` 跑**真脚本**（不往 fixture 复制脚本），所以自测同时也是 `scripts/adr.py` 的回归。

### 8.4 CI 与本地 hook

- `.github/workflows/docs-check.yml`：**不必改**（它先跑 `--selftest`，再跑 `check-docs.sh`，[D] 改动自动生效）。`docs-check` 是始终运行的 workflow，PR 与 `push: main` 两边都跑 ⇒ 「合并态再查一次」天然具备（重复 ID 在合并态判错）。
- **新增 `.githooks/pre-commit`**（现只有 `pre-push`）：用 `git diff --cached --name-only` 判断暂存区是否触及 `docs/adr/**` 或 `docs/ADR.md`；触及则跑 `python3 scripts/adr.py check --staged`（§7.3 的 index 视图）并以其退出码为准；不触及则立刻返回（不拖慢日常提交）。`scripts/install-git-hooks.sh` 已经 `chmod +x .githooks/*` 并打印每个 hook，无需改逻辑。
- 与 `pre-push` 的分工：`pre-commit` 管**结构**（ID / 唯一 / 取代链 / 索引），`pre-push` 管**内容合规**（红线词表）；`git commit --no-verify` / `push --no-verify` 都能绕，所以**合并态的 CI 才是最终判据**。

### 8.5 提交前本地命令（写进 CONTRIBUTING / AGENTS）

```
python3 scripts/adr.py next                  # 看下一个号
python3 scripts/adr.py new <slug>            # 建骨架
python3 scripts/adr.py check                 # 结构自检（或 --staged）
python3 scripts/adr.py index                 # 改完新条目后重生成索引
bash scripts/check-docs.sh                   # 文档一致性四组
```

### 8.6 不在本期

- 不在本地跑 jscpd（`dup-check.yml` 的事）、不跑全量测试、不建 tag / Release。

---

## 九、回滚与兼容

- **迁移 commit 是纯文档单 commit**：`git revert <迁移提交>` 即回到单文件 ADR（`docs/adr/` 整目录随之移除）；不涉及数据、迁移号、契约、配置 ⇒ 无「数据已迁回不来」的问题。
- **回滚窗口**：只在「迁移之后**没有新的 ADR 文件落地**」时可用 revert。若已有新格式条目合并，revert 会**丢决策**（违反 I4）⇒ 改为**前向修正**（发现的问题另立条目 / 修检查器）。
- **读者兼容**：Markdown 渲染不变；`docs/ADR.md` 仍是入口且仍是链接目标；按日期的引用按索引 `Date` 列与 `legacy-mapping.md` 可查。
- **工具兼容**：旧版 `check-docs.sh`（旧 [D]）在新树上会报「0 条通过」= **假绿** ⇒ 这就是 §8.1 要求 [D] 与迁移同 PR 的原因。迁移期间并行分支的冲突面：分支若在迁移后往旧 `docs/ADR.md` 追加了条目（把条目写回单文件）⇒ 合并时人工改写成 `docs/adr/` 新文件 + `adr.py next` 取号（迁移 PR 里写清这条 rebase 指引）。
- **不做迁移兼容壳**：不保留旧格式追加路径，不给 `docs/ADR.md` 开「兼容两套写法」的后门（双格式 = 检查器永远有洞）。

---

## 十、实施拆解与验收

**一个 PR、不可拆**（拆开必然出现中间态误绿：旧 [D] 在空索引上通过、新 check 缺目录必红）。PR 内五个里程碑，单 commit 即可（迁移产物是机器生成的，逐条 commit 只增噪声）。

### M1 · 工具（`scripts/adr.py` + `tests/test_adr_tool.py`）

- `next` / `new` / `check`（R1–R12）/ `index` / `dup` / `migrate` / `renumber`，stdlib only；
- `check_tree` 纯函数 + 三种输入源（目录 / `--staged` / 内存 fixture）；
- 测试：`next` 进位（`A999 → B001`、`Z999 → 退出 2`、空目录 `A001`）、文件名与 ID 形状拒收清单、R1–R11 各一负样本、R12 只提示不改退出码、`migrate` 幂等（跑两次 0 diff）。
- **验收**：`python3 -m pytest tests/test_adr_tool.py -q` 全绿；`python3 scripts/adr.py check --selftest`（或测试等价入口）通过。

### M2 · 迁移产物（一次生成、冻结）

- 用 `migrate --plan` 产 mapping → 人工补齐 slug 与 4 条取代解析 → `migrate --apply`；
- 产出：`docs/adr/ADR-A001…A0xx-<slug>.md`（现状 107 条）、`docs/adr/legacy-mapping.md`（头部 sha256 + 107 行 + 取代解析表）、`docs/adr/tombstones.md`（空表）、`docs/ADR.md` 新骨架 + 生成索引块；
- **验收**：条目数 == 源快照条目数（逐条对账，不丢一条）；正文哈希对账（除壳层改写外 `Context/Decision/Consequences` 字节一致）；`adr.py check` 0 错；`bash scripts/check-docs.sh` [A] 0 死链。

### M3 · 门禁

- `check-docs.sh` [D] 改写为薄壳委托 + 头注释 / `--help` / 输出措辞更新；`--selftest` 增补 §8.3 用例；
- 新增 `.githooks/pre-commit`；`scripts/README.md` 是红线脚本专属文档（不登记通用脚本清单）⇒ 不新增条目，工具用法写在 `docs/ADR.md` 的写作规范节与本文 §七；
- **验收**：`bash scripts/check-docs.sh --selftest` 全绿（含新用例）；`bash scripts/check-docs.sh` 输出 [D] `[ok]` 且条目数与目录一致；负样本树上退出 1。

### M4 · 文档口径

- `docs/README.md`：文档类型里 ADR 一句改成「一文件一决策 + 索引」；推荐阅读顺序补本文；映射表补本文一行；**编辑规范第 1 条**加例外（`docs/adr/ADR-<ID>-<slug>.md` 的 ID 前缀是**身份**不是版本号，与 `postmortem/` 的日期前缀同一理由）；编辑规范补一条「新增决策走 `adr.py`」；
- `AGENTS.md`（决策记录那条）与 `CONTRIBUTING.md`（对应英文句）改成「在 `docs/adr/` 新增文件 + 跑 `adr.py next/check`」；
- 本文状态行从「设计定稿」改为「已落地」并补 `M1–M5` 的实际提交描述（不写哈希）。
- **验收**：`bash scripts/check-docs.sh` 四组全绿；文档里无残留「往 docs/ADR.md 追加条目」的旧指令（`rg 'ADR\.md' docs/ README.md AGENTS.md CONTRIBUTING.md` 逐行确认是「索引」语义）。

### M5 · 收尾验证

- `bash scripts/check-docs.sh --selftest` / `bash scripts/check-docs.sh`
- `python3 scripts/adr.py check`，并抽查：`next` 在迁移树上返回 `ADR-A108`
- `bash scripts/prepush-redline-check.sh --worktree`（写文档阶段扫一遍）
- **不跑**：jscpd、全量 pytest、不建 tag / Release。

### 对 #339 验收清单的逐条映射

| #339 验收项 | 落点 |
|---|---|
| 新 ADR 用 `docs/adr/ADR-<字母><3 位>-<slug>.md` 且过 `^[A-Z][0-9]{3}$` | §3.1 / §4.1 / R1 / R2 |
| 分配器返回下一个 ID 且 `A999 → B001` 不拓宽 | §3.2 / §3.3 / M1 测试 |
| pre-commit 与合并态拒绝重复或畸形 ID | §3.4 / §8.4 / R3 / R8 |
| docs-check 校验 ID / 唯一 / 序号 / 链接；旧日期序检查被取代或扩展 | §8.1 / §8.2 / §8.3 |
| 旧条目确定性迁移、映射有文档、引用可解析 | §五 / §5.1 / §5.2 / M2 验收 |
| 取代链与查找指引能回答「以前定过吗、为什么」且不删历史 | §4.4 / §5.5 / §6.2 |
| （non-goal）不归档 / 不删除 / 不截断决策 | I4 / §6.3 / §5.4 |
| （non-goal）不改已 accepted 条目的语义 | I4 / §5.4 |

---

## 十一、不做 / 已知限制

- **不做**：批量改写 34 处「按日期」的散文引用（留给后续清扫 PR；本轮靠索引日期列 + mapping 兜底）；给 ADR 做全文检索引擎 / 标签闭集 / 站点；自动改号（`renumber` 要人工确认目标号）；已 `main` 的 ID 迁移（不存在）。
- **不做**：把 ADR 变成配置/代码输入（ADR 是给人读的决策记录，不进运行时）。
- **已知限制**：① ID 与日期的一致性靠 R9（假定「记录日不回填」），跨时区提交时以提交者本地日期为准；② `Tags` 开放词表 ⇒ 同义标签（`authz` / `authorization`）会并存，靠 review 收敛；③ `legacy-mapping.md` 一旦冻结就不再更新，新条目只在索引里（按日期找旧条目 → mapping，找新条目 → 索引）；④ 外部指向旧 GitHub 标题锚点的链接不保证可用（仓库内实测 0 处）；⑤ 用尽 `Z999` 需要新设计（约 27 年后）。
- **不做**：`Context/Decision/Consequences` 的历史改写检查（需要 git 历史比对；当期靠 review 纪律）。

---

## 十二、验证方式

```
# 设计期（本文所在 PR，docs-only）：只跑文档一致性
bash scripts/check-docs.sh --selftest
bash scripts/check-docs.sh

# 落地后（M1–M5）
python3 -m pytest tests/test_adr_tool.py -q
python3 scripts/adr.py check
python3 scripts/adr.py next        # 迁移后应输出 ADR-A108
bash scripts/check-docs.sh --selftest
bash scripts/check-docs.sh
bash scripts/prepush-redline-check.sh --worktree
```
