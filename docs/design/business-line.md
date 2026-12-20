# 业务线（Business Line）

> 框架如何把「一类要做的事」定义成可寻址的装配单元：类型与实例的分层、装配解析、命中与消歧、以及由统计驱动命中率持续提升的成长闭环。
> **面向读者**：定义业务线的贡献者；修改技能分类、触发命中、上下文装配、埋点统计的贡献者。
> **前置阅读**：[架构总览](../architecture.md)、[技能系统](skills.md)、[流程引擎](flow-engine.md)、[学习闭环](learning-loop.md)。

---

## 一、定位与设计取向

### 1.1 要解决的问题

同一件事在不同环境下，**要走的过程一样，要核对的要点不同**。

以「运维检查」为例：步骤（采集现状 → 比对基线 → 定位异常 → 处置 → 产出报告）与运行环境无关；但每一步要看的要点依赖环境 —— Linux 看 `systemctl` / `journalctl` / `ss` / `df`，Windows 看服务管理器 / 事件查看器 / `netstat -ano`。

两者是**正交的两维**。若让清单直接绑流程：

- 想让两套环境清单共用同一条流程 ⇒ 只能**复制流程模板**（多份漂移）
- 或把环境判断塞进清单正文 ⇒ **污染**知识型内容
- 而「当前是哪个环境」这一维信息**无处安放**

### 1.2 设计取向

1. **两维正交** —— 骨架（环境无关）× 环境画像（环境相关）⇒ 装配
2. **类型与实例分离** —— 业务线是**类型**，Story 是**实例**
3. **只持引用、不持正文** —— 正文永远在技能里（单一权威）
4. **命中可成长** —— 命中质量由统计闭环持续改进，而非一次性调参

---

## 二、分层中的位置

框架的可复用能力分三层，业务线**不在技能层**，而在实体层：

| 层 | 成员 | 性质 |
|---|---|---|
| 内容腿（技能） | 知识技能 / 能力技能 / 流程技能 | 无状态、可复用、注入即完成 |
| 自指层 | 元技能 | 描述技能系统自身，不计入一般技能分类 |
| **实体层** | **业务线（类型）→ Story（实例）→ Phase → Task** | 有状态、可追踪、可审计 |

**为什么业务线不能是技能**：技能的定义是「无状态、可复用、注入即完成」（见[技能系统](skills.md)）。业务线要持有**环境选择规则**与**资产编目**，是有状态的配置实体，把它塞进技能分类会破坏该类的定义。

**为什么业务线不能放在 profile**：profile 是**执行者**的属性（谁在做），环境是**被作用对象**的属性（在哪台机器上做）。同一执行者可能同时管理多种环境 ⇒ 放 profile 会把「环境」错当成「执行者身份」。

**业务线与项目（Project）的区别**：项目是**工程路径作用域**（文件在哪、工具作用边界），业务线是**业务资产编目**（做这件事要带哪些件）。两者不可互相替代。

### 2.1 与流程技能的关系

流程技能是唯一**跨两条腿**的技能：正文是内容（技能文档），产物是结构（解析为 Phase / Task，落 `issues.flow`）。

⇒ **业务线是流程技能的类型层容器**：它引用一条骨架，并为该骨架在不同环境下补齐要点。骨架仍只有一份。

---

## 三、业务线定义

### 3.1 字段

| 字段 | 必填 | 含义 |
|---|---|---|
| `key` | ✅ | 稳定标识，人类可读（如 `ops-check`）。这是「讲到就能调出来」的把手 |
| `name` | ✅ | 显示名 |
| `skeleton` | ✅ | 骨架（流程技能名）。**一个业务线一条骨架，不复制** |
| `host_profiles` | | 支持的环境画像列表。**可空**（0.4.0 · #267）：空 = 不按环境维度装配（纯业务分类）；此时 `default_host` 与 `checklists` 必须为空 |
| `default_host` | | 环境画像无法判定时的兜底 |
| `checklists` | | **清单族**：`host → 清单技能名[]` |
| `capabilities` | | 本业务需要的能力技能 |
| `knowledge` | | 本业务需要的知识技能 |
| `tools` | | 所需工具（供权限与审批上下文判断） |
| `tracking` | | `full`（默认，同时落结构走校验）/ `light`（注入即止，不开单） |
| `track_level` | | 置信档：由统计推导（见 §6.6），驱动确认强度 |
| `triggers` / `aliases` | | 强触发词 / 别名（别名由统计生长，见 §6） |
| `negative` | | 否定词（命中即排除，治误命中） |
| `priority` | | 优先级（沿用流程规则的区间约定） |

### 3.2 存储与版本

**四个存储面各归其位**（按**作用域**分层、按**来源**分离）：

- **定义（人写 · 可 diff · 进 git）—— 按作用域分层**，与[技能系统](skills.md)的层叠**同一套优先级**：
  - `L1 引擎内置`：`<repo>/src/shepherd/flow/business_lines/*.yaml`
  - `L2 团队共享`：`$SHEPHERD_HOME/business_lines/*.yaml`（与 `$SHEPHERD_HOME/skills` 平行）
  - `L3 执行者专有`：`$SHEPHERD_HOME/profiles/<id>/business_lines/*.yaml`（与 `profiles/<id>/skills` 平行）
  - 覆盖：**L3 > L2 > L1**，同名 key 高层覆盖低层；**「生效层」必须可查**（否则「改了没生效」无从解释）
- **生长与分析产物（机器写）—— 框架级单点，不分层**：落 `$SHEPHERD_HOME/data/`，一次一份。
  统计是**管理员的分析视图**，不是定义 ⇒ **不做私有 / 共享二分**（也因而消灭「多执行者各长各的增量」这一漂移源）
- **登记 / 解析快照 —— 全层合一**：`flow.db` 的 `business_lines` 表（含生效层与归属）。
  它的读方是**诊断与审计**：某 key 生效的是哪层 / 哪版 / 什么指纹，一次查询答完
- **事件语料 —— 全层合一**（见 §6.2）；「本条命中用了哪层定义」由 `rule_version` 定义集指纹区分

**版本口径 —— 两条线，且互不声称对应**：

- `rule_version`（事件与留痕）= **定义集内容指纹**（规范化 JSON 的 sha256 前 16 位）—— 验证期分段比对的键
- 登记表的 `version` = **每 key 的登记序号**（内容未变不递增）—— 供人读与审计

**纪律**：业务线只持**引用**，不持正文 ⇒ 不会出现第二份真相。

> **落地状态**：**层叠已落地（批次 5a）** —— 定义目录三层通电（`L3 > L2 > L1`）、同名 key 整条覆盖、「生效层」可查、跨层覆盖留痕；**引用闭合已落地（批次 5b）** —— §3.4 的四条装载时硬校验（引用存在 / 不跨层上引 / 环境画像完整 / 覆盖可见）；**登记表与生长归位已落地（批次 5c）** —— 登记表补「生效层 / 归属」+ 装载时幂等登记 + 诊断读方，两条版本口径措辞统一。三步皆已落地，见 §八。

### 3.3 清单的性质

清单不是独立技能，它是**流程检查点的领域化展开**：内容形态是知识（要点），作用位在流程上（挂在某一步）。

与既有清单技能的契约一致：清单项与流程步骤对齐，**未来可由流程引擎合并为强制校验**。

### 3.4 引用闭合（作用域由引用推导）

业务线是**「引用的集合」**——`skeleton` / `checklists` / `capabilities` / `knowledge` / `tools` 全部指向技能。
既然技能分三层，**一条定义能落在哪一层，是它引用技能集合的函数**：

- 引用了 `L3 专有`技能 ⇒ **只能落 L3**（别的执行者没有那个技能，装了也是悬空）
- 只引用 `L1 ∪ L2` ⇒ 可落 L2
- 只引用 `L1` ⇒ 可落 L1（随框架发布）或 L2

⇒ **不新增「作用域」字段让人手填**：装载时**校验 + 报错**即可。
⇒ 「共享业务线只用共享技能」因此是**校验的必然结果**，而不是靠自觉。

**装载时四条硬校验**（与 §4.1「缺绑定显式报错、不静默退化」同一条纪律）：

1. **引用存在** —— 引用的技能必须在**本层及更低层**真实存在
2. **不跨层上引** —— 低层定义**不得**引用高层技能（否则内置定义跑到没有该技能的部署上就悬空）
3. **环境画像完整** —— 声明在 `host_profiles` 里的 host **必须配清单**（补现有 `resolve()` 的静默缺口）；`host_profiles` 为空（不按环境维度装配，0.4.0 · #267）⇒ 该条不适用，但 `default_host` 与 `checklists` **必须为空**（否则悬空、自相矛盾）
4. **覆盖可见** —— 同名 key 跨层覆盖时留痕「生效层」

> **落地状态**：**已落地（批次 5b）**。落点与边界（实现在 `flow/business_line.py`）：
>
> - 第 1 / 2 条落在**装载**（`load_layered`，唯一扫描入口）：引用的技能名对 `skills/loader.skill_names_by_layer`
>   给回的分层技能清单求「本层及更低层」，不符即 `BusinessLineError`（错误文案带 key / 字段 /
>   技能名 / 该技能所在层 / 改法「下沉到哪一层」）；**被覆盖的低层副本同样受检**（它随框架
>   发到别的部署上）。技能枚举**只有一套实现**（技能侧的目录解析 + 扫描），业务线侧不另写判定。
> - **`tools` 不在引用集内**：它是**工具名**（框架 / 插件工具），不是技能名、也不分层
>   —— `ops-check` 的 `[terminal, read_file, search_files]` 即是反证；工具存在性由工具注册表在
>   **调用期**裁决（本机制不做第二套工具枚举）。
> - 显式 `dirs=` 传入的序列**没有层名**（位次 `#n`）⇒ 只做**存在性**校验：无层可分时如实不做
>   跨层判定，而不是假装有层。
> - 第 3 条落在**装配**（`resolve()`）：声明了 host 却没配清单 ⇒ 显式报错（曾经的 `.get(h, ())`
>   会静默给出一张空清单）。定义本身仍可**装载** —— 生长闭环（§6.5 清单归属建议）要看得见
>   「哪个环境还缺清单」并出建议，人工确认后经 `apply_suggestion` 补上。
> - **无逃生门**：公开入口不接受「跳过校验」的开关（校验可关就等于不存在）。

**专有业务线的一条真实来源**：`L1 共享定义 + 某执行者特有的规则 ⇒ 人确认后下沉为该执行者的 L3 专有副本`。

---

## 四、装配解析

### 4.1 解析

- **输入**：`key` + `host`
- **处理**：纯查表 —— 读定义 → 按 `host` 选清单 → 汇总骨架 / 能力 / 知识 / 工具
- **输出**：装配单 `<skeleton, checklists[], capabilities[], knowledge[], tools[], tracking>`
- **纪律**：**不含推理、不调模型**；缺绑定即**显式报错**，不静默退化 —— key 未知 / host 未判定且无
  `default_host` / host 不在 `host_profiles` / **host 已声明却未配清单**（曾经的 `.get(h, ())` 静默空清单，
  批次 5b 补掉）。**`host_profiles` 为空（0.4.0 · #267）⇒ 不要求 `host`**：直接返回骨架部分
  （`host=""` / `checklists=()`）—— 定义不带环境维度，就没有「未判定」可言。

**判定性要求**：同一 `key + host` 在任意时刻解析结果**逐字节一致**。

### 4.2 注入

一次进入上下文，四段式：

```
【业务线：<name> · host=<host>】

▌一、骨架（按序执行，检查点未过不得推进）
▌二、本环境清单（逐项勾选）
▌三、本业务能力（按需调用）
▌四、工具与边界
```

**预算纪律**（沿用 [技能系统](skills.md) 既有约定）：上下文紧张时，**装配（当前要做的事）优先于参考资料**。

### 4.3 为什么「一次注入」是收益

把「每次都要重新做的判断」固化成「一次查表」：判断只做一次（定义期），执行期只读结果 ⇒ 执行期**零推理**，且结果确定、不随会话漂移。

**代价（必须显式承认）**：模型不再二次分析，也就**不再自我纠错**。因此「可见回执」（§5.3）不是可选项，而是本机制能安全运行的前提。

### 4.4 Issue 侧分类（0.4.0 · #267）

业务线除了驱动消息注入，还是 Issue 的**分类维度**（卡 8）：

- **定义仍跨项目复用**：L1/L2/L3 分层、按 key 引用；定义上**不加** `project_id`，也不做
  `parent_key` / `owner_uid`，不建项目级定义表与层级。
- **Issue 只记单值**：`issues.business_line_key`（第一版单值；多条再评估关联表）+
  `issues.business_line_digest`（绑定那一刻 `definition_digest(line)` 的快照，sha256 前 16 位，
  审计用）。空串 = 未分类，读面不伪造。
- **骨架只做默认**：创建时显式 `flow` 优先；没给 `flow` 而给了业务线 ⇒ 用 `skeleton` 当默认流程。
  **最终落到 Issue 的主 Flow 绑定快照才是实例** —— 业务线定义或 Flow 事后变化都**不追溯控制**已有
  Issue（摘要也不现算）。不做强模板 follow。
- **写入入口**：`POST /v1/projects/{projectId}/issues`（`business_line_key`，未知 key ⇒ 400
  `invalid_argument` / `details.reason=unknown_business_line`）、`PATCH /v1/issues/{issueId}`
  （缺省不改 / 空串清回未分类 / 变化写 `issue.business_line_changed`，payload
  `{from, to, digest, reason, actor}`，只改分类不动 flow 绑定）、消息命中路径
  （`run_feishu._business_line_path`：命中且已绑定 Issue ⇒ 写 key；未绑定不写）。
- **读面**：Issue 详情 / 列表投影这两列；`GET /v1/projects/{projectId}/issues?business_line_key=…`
  过滤（进游标 scope ⇒ 换过滤条件后游标失效）；`story` 工具的 create / list 同步接受
  `business_line_key`。
- **不追溯、不建关联表**：不在业务线变更时回写已有 Issue 的 flow，也不建 Issue↔业务线关联表。

---

## 五、命中

### 5.1 与流程命中的关系

| | 流程命中 | 业务线命中 |
|---|---|---|
| 问题类型 | **二分类**：要不要按这条流程开工 | **多分类**：是多条业务线里的哪一条 |
| 匹配对象 | 动作短语（`清理.*遗留`） | 业务名（`运维检查`），更概括 |
| 候选规模 | 现有流程数量级 | 更多，且彼此更易重叠 |
| 误命中代价 | 绑定错流程，**可纠正** | 装载错清单与能力，且模型**不会质疑** |

⇒ 流程命中已有的三层防线（专名遮蔽 / 短语边界 / 弱 pattern + 确认闸门 / 动作指令闸门 / priority 分区 / 多命中比唯一命中更保守，见[流程引擎](flow-engine.md)）**全部复用**；业务线另加下述四条。

### 5.2 消歧

多命中时**不出装配单**，列候选反问用户，由用户选定后绑定。理由：出错代价高，宁可让用户点一下。

### 5.3 可见回执

每次装配显式打出：**命中哪条业务线、依据哪个词、装了哪些件、host 是什么**。

两重作用（**一处定义、两处收益**）：

- **安全机制** —— 模型不再自我纠错 ⇒ 由**用户**成为纠错回路
- **统计采集点** —— 回执字段即事件模型的核心字段（§6.2）

### 5.4 别名与否定词

- `aliases` —— 用户可能的不同说法
- `negative` —— 明确不属于本业务的词，用于排除

两者**不靠拍脑袋维护**，由统计闭环生长（§6）。

### 5.5 多信号融合

业务线命中不应只看词面。至少融合四路：

1. **字面触发词**（基础）
2. **环境画像** —— 若只有一条业务线支持某环境，该环境上的请求自然收敛到它；**环境本身就是消歧维度**
3. **会话 / Story 上下文** —— 已绑定的优先归入
4. **用户显式点名** —— 直通

### 5.6 漏命中：由模型反问，而非静默丢弃

**难点**：未命中任何业务线的消息，绝大多数本来就不该命中（闲聊、提问）。不能把「没命中」一律当成漏命中。

**处理方式与流程命中一致**：**弱信号 / 低置信 ⇒ 由模型反问用户**（不建容器，不静默记录或丢弃）。

这样处理有三重收益：

1. 漏命中在**当轮**就被补上，不等事后分析
2. 用户的回答成为**高质量标注**（比事后从日志里猜强）
3. 记录 `decision = asked` 后，反问本身的准确率也**可被统计**

**原则**：宁可漏、不可错 —— 漏了走「反问」，错了会带着错的清单执行。

**弱信号判据（落地口径 · 批次 2 / issue #136 收紧）**：反问**不与「未命中」等价** —— 未命中仍照记
`decision = none`（采集不丢），只有过闸的弱信号才反问。条件：

| 条件 | 落点 |
|---|---|
| 业务线零候选（`decision = none`） | `build_hit` |
| 环境画像**已判定**，且该 host 上**存在 ≥ 2 条**可反问的业务线 | `_bl_lines_on_host` |
| 入站是**人类的新需求**（非分身唤醒 / 非对端消息） | 复用来源闸 `_inbound_skips_flow_matching` |
| 无既有 `story_id` 容器（续接消息不反问） | `_business_line_path` |
| 本轮 flow **没在反问**（互斥） | `flow_asking` |
| 消息是**显式新工作流请求**（创建语义 / 显式点名流程）且**不是**回顾 / 状态 / 解释 / 续接 | `_bl_miss_is_weak`（复用 `_CREATE_SEMANTIC_RE` / `_EXPLICIT_FLOW_REQUEST_RE`，并加回顾判据） |

- 单独的**动作动词前缀**（检查一下 / 看看 / 清理 …）**不再**构成弱信号 —— 动作指令是执行动作，不是要开新流程。
- 只有一条可用业务线时**不反问**（`single_option`），已有 story 时**不反问**（`existing_story`），
  回顾 / 状态 / 解释 / 续接类消息判非弱信号（`not_weak_retrospective`）。
- 上述路由结果写进事件字段 `reason`（见 §6.2）；**只有真的发出反问**才写 `_pending_business_line`。

反问过闸即 `decision = asked`（反问这一事实本身可统计）；反问当轮**不建容器**，
由模型确认后自行 `story(action='create')`。反问与流程侧的反问
**互斥**：本轮流程已在反问 / hook 提醒 ⇒ 业务线只采集、不反问（同一轮两条反问会把模型带偏）。

---

## 六、命中率的统计闭环

### 6.1 六步闭环

```
① 采集 ──► ② 归因 ──► ③ 建议 ──► ④ 人工确认 ──► ⑤ 回写 ──► ⑥ 验证
   ▲                                                              │
   └──────────────── 新规则生效，进入下一轮 ◄─────────────────────┘
```

**只有六步齐全，命中率才会随使用而提升**。缺任何一步都会退化为「只记录、不改进」。

### 6.2 采集：事件模型

append-only JSONL，每条消息一行（落盘：`$SHEPHERD_HOME/data/business_line_events.jsonl`，
可用 `SHEPHERD_BUSINESS_LINE_EVENTS` 覆盖）：

| 字段 | 含义 |
|---|---|
| `ts` / `profile` / `chat_id` | 时间、执行者、会话 |
| `msg` | 消息原文（语义保留，供后续分析） |
| `host` | 环境画像 |
| `candidates[]` | **候选集**：`{line, matched_by, span, confidence}` |
| `decision` | `auto` / `asked` / `selected` / `none` |
| `chosen` / `rejected[]` | 最终归属 / 落选项 |
| `outcome` | `executed` / `corrected` / `abandoned` / `unknown` |
| `rule_version` | 当时生效的业务线定义版本（验证期比对用） |
| `reason` | 漏命中路由原因：`weak_signal` / `not_weak_retrospective` / `single_option` / `existing_story` / `flow_asking`（默认 `""`；只记枚举 token，不记原文） |

**两条字段纪律**：

- **必须记候选集（含落选）** —— [技能系统](skills.md) 已判定「落选次数是最有价值的纠偏数据」。只记赢家就无从调消歧
- **必须记消息原文** —— 挖掘「别名候选」必须知道用户原话；只留计数则无从挖起

**三条落地纪律（批次 2）**：

- **字段同源** —— 一行就是 `BusinessLineHit.to_dict()`，落盘模块**不定义字段**（不存在「命中 A、采集到 B」的第二次真相）
- **语料全量** —— `msg` 原文不截断、不设时间窗口；**保留策略是配置项**（体积上限 / 保留天数），默认 = 全量（什么都不裁）
- **采集无开关** —— 分析器可关（§6.8），采集照常（关闭分析不丢语料）；写失败静默降级（统计绝不阻塞主流程）

`decision` 的四个值各有出处：单命中 `auto`；多命中 `asked`；**漏命中过弱信号闸反问**
也记 `asked`（§5.6，反问准确率 = 被确认次数 / 反问总次数）；用户答复后当轮记 `selected`
（并把上轮候选集与落选一并落盘）。

**结局（`outcome`）怎么落**（2026-10-13 卡 D）：`outcome` 是 `build_hit()` 的**可选**入参，
默认 `unknown`（= 没有信号时的留白，键集与判定行为一字不动，见 §十）。**今天没有生产方**
（见 §十 最后一条），所以生产语料里恒为 `unknown`；将来接线时**只能追加**：

```
一行命中（12 键）            ← 永不改写
一行结局（原 12 键 + for_row）← 追加在命中行之后，for_row = 原行的行号
```

- **只追加**：命中行是历史，**不改写**（`O_APPEND` + `flock`，见 `flow/business_line_events.py`）。
- **`for_row`** 用**行号**（`read_all()` 顺序，0-based ⇒ 可直接回放）。
- 于是同一份语料里 `unknown` 与真实结局**混存** ⇒ 读方必须容忍（§6.4 的读数纪律要求
  读数按**可测性**分流，而不是把两种行混着当同一种）。⚠️ **读方如何消费结局行
  （折叠回原行 / 还是另立存储面）尚未裁定** —— 接线者必须先定（不折叠会重复计数）。
- **验证**：`python3 -m pytest tests/test_business_line_events.py -q`
  （`test_outcome_row_is_appended_and_points_at_the_original`：追加不改历史 · `for_row` 指对原行）。

### 6.3 三类负样本

| 类型 | 采集方式 |
|---|---|
| **落选** | 多命中时直接记录 `candidates` / `chosen` / `rejected`。零额外成本 |
| **误命中** | `outcome = corrected`（用户否定、绑定被改、任务被重开）。**最重要的反向指标** |
| **漏命中** | 主口径：**弱信号反问**（§5.6）——反问即采集；辅以显式点名后的回溯 |

### 6.4 指标定义

⚠️ **不要用「所有消息」当分母算命中率** —— 大部分消息本来就不需要命中，该数无意义。

采用四个可测指标：

| 指标 | 定义 | 高值含义 |
|---|---|---|
| **采用率** | `chosen / candidates` | 低 ⇒ 候选质量差（误命中多） |
| **纠正率** | `corrected / chosen` | 高 ⇒ 命中不可信，须降 `track_level` |
| **漏命中率** | 反问被确认「确实要做」/ 反问总次数 | 高 ⇒ 别名与触发词覆盖不足 |
| **消歧准确率** | 多命中选对 / 多命中总次数 | 低 ⇒ 需调 `priority` 或补 `negative` |

**读数纪律：分母里有「没有信号」的行时，纠正率不可测（2026-10-13 卡 D）**

纠正率的分子只能由 `outcome ∈ {corrected, abandoned}` 产生。生产侧今天**没有**结局
信号源（见 §十 最后一条），所以语料里的 `outcome` 恒为 `unknown`，`corrected / with_chosen`
恒为 0 —— 而 0 读起来正是「从未被纠正 = 命中很准」，**一个看着在正常工作、实则在报喜的
数字**。读数侧据此规定：

- **可测性判据（单点定义）**：`outcomes_known` = 有归属且 `outcome ∈ KNOWN_OUTCOMES`
  （`KNOWN_OUTCOMES = OUTCOMES - {unknown}`，定义在 `flow/business_line.py`）的行数。
  `outcomes_known == 0` ⇒ **纠正率与误命中不可测**。
- **不许展示 `0`**：`Metrics.to_dict()["correction_rate"]` 在不可测时给 `null`，
  并附带 `correction_rate_measurable` / `outcomes_known` / `correction_unknown`；
  渲染（`format_report`）写「纠正率 不可测」并给出**为什么**。
- **误命中显式占位**：结局全未知时 `false-hit` 必然是空集 —— 空集会被读成
  「0 次误命中」，所以渲染里必须出现一行「[误命中] **不可测**」，见 §6.3。
- **部分未知 ⇒ 是下界**：有部分行结局已知时数字照给，但渲染明说
  「纠正率 X% 是**下界**（真值只可能更高）」。
- 留痕同步：复盘 tick 行的 `correction_rate_measurable` 与那一行 trace 都标出可测性，
  否则「跑了但没出建议」会被读成「一切正常」（见 §6.8「已接入调度」）。

**验证**：`python3 -m pytest tests/test_business_line_analyzer.py -q`
（`TestUnmeasurableOutcome`：全 unknown 不可测 / 渲染不出现 `0` / 误命中占位 / 假 0 不出档位建议 /
有结局信号时分子真的动）。

### 6.5 归因与建议

**形态**：定时运行、**只出建议、不自动改规则**（人工确认后回写）。
**输入**：事件日志 + 业务线定义 + 环境画像分布。
**输出**：四类建议，每条必须带【样本数 / 支持证据 / 反例数】。

1. **别名候选**（治漏命中）——「N 条消息出现某说法且未命中，随后用户显式点名；建议加入 `aliases`」
2. **否定词候选**（治误命中）——「含某词的消息 M 次命中该业务线，其中 K 次被纠正；建议加入 `negative`」
3. **消歧规则**（治多命中选错）——「两条业务线多命中时，用户 R% 选其一；建议调 `priority` 或让后者更具体」
4. **环境信号权重**（治 host 判断）——「某环境的请求 R% 属于某业务线；可用环境直接收敛，减少反问」

**算法纪律**：

- **结构化字段优先**（`candidates` / `chosen` / `rejected` / `outcome`），**文本挖掘为辅** —— 结构化数据不误报
- 文本挖掘必须复用与流程触发**同一套结构判据**（专名遮蔽、短语边界），**不得**用裸 n-gram 重叠 —— 后者会在专名内部与跨分句处误报
- **阈值门**：样本数低于阈值不出建议（少样本 ⇒ 结论不可信）

**落地（批次 3a）**：分析器 = `learning/business_line_analyzer.py`，入口 `analyze()`
（语料入口恒为 `BusinessLineEventLog.read_all()`）。四类归因的**判据**（结构化字段优先）：

| 归因 | 判据 |
|---|---|
| 漏命中 `missed` | `decision == 'asked'` 且 `candidates == []`（弱信号反问的落盘形态） |
| 落选 `rejected` | `rejected[]` 非空 ⇒ 谁击败了谁、被谁击败 |
| 误命中 `false-hit` | `decision ∈ {auto, selected}` 且 `outcome ∈ {corrected, abandoned}` |
| 低置信 `low-confidence` | `decision == 'auto'` 但候选 `confidence == 'low'` |

**纪律落地**：每条结论/建议都带 `Evidence`（原话 + `matched_by`/`span` + `rule_version`）；
空证据的结论**构造即抛**（`_finding`）⇒ 「无证据不输出」不是靠自觉。文本挖掘仅用于
「别名候选」一类，且只做**标点切分 + 请求脚手架前缀剥离**（不是裸 n-gram）。

### 6.6 回写、验证与置信档

**回写留痕**：每次改动记录 `effective_from` + `new_version` + 来源建议 + 样本数 + 证据。

**验证（最易漏、也最关键）**：分析器每次运行**先算上一批改动的效果** —— 对比 `effective_from` 前后窗口的指标变化。效果为负 ⇒ 输出**回滚建议**（人工确认）。

> 没有验证这一步，闭环会退化成「不断加词，永远不知道加对了没有」——这是关键词表失控的标准路径。

**置信档 `track_level`**：

- 样本少 **或** 纠正率高 ⇒ 低档 ⇒ **每次反问**（不建容器）
- 样本足 **且** 纠正率低 ⇒ 高档 ⇒ **直通**
- **纠正率回升 ⇒ 自动降档**（安全的自动回退，优于「只升不降」）

**命名纪律**：本机制**不使用 `maturity`** —— 该词在本仓库已表示**步骤确认强度**（`process/`），同名两义会造成误读。业务线侧统一用 `track_level`。

**落地接口**：`process/` 的确认闸门已有回调位（由模板静态档位决定是否请求确认），把静态档位换成**由统计推导的档位**即可 —— 这正是[技能系统](skills.md) 已知限制里「成熟度分级（按执行次数/失败率自动调整确认强度）尚在设计中」的那一环。**统计就是它的燃料。**

🔴 **前置条件：纠正率必须可测**（2026-10-13 卡 D）。「样本足 **且** 纠正率低 ⇒ 高档」
里的「纠正率低」是**结论**，不是默认值：结局全未知时读到的是**下界 0**，据它升档就是把
「越用越可信」变成「**不可逆地越用越自信**」——因为自动降档（安全阀）唯一的触发条件正是
纠正率回升，它恒 0 ⇒ 一旦升到高档（直通、不再反问）就再也不会退回来。
因此 `_suggest_track_level` 在 `not metrics.correction_rate_measurable` 时
**整条线的档位建议都不出**（唯一判据缺信号时升档与降档同样没有依据），维持模板静态档；
`recommend_track_level` 只接受可测的读数（调用方负责先过这一关）。

**落地状态（批次 3a + 3b，已全落）**：置信档的**统计推导**（`recommend_track_level`：
样本少 **或** 纠正率高 ⇒ 低档；样本足 **且** 纠正率低 ⇒ 高档）、**回写**（写进定义的
`track_level`，经 `resolve()` 出现在装配单里）与**消费**（确认闸门）均已落地。

**消费点（批次 3b）**：`process/engine.py::ProcessEngine._confirmation_check` 取
`ProcessEngine.effective_confirmation_level()` —— **统计优先、静态兜底**：

| 统计档 `track_level` | 确认档 `confirmation_level` | 行为 |
|---|---|---|
| `low` | `draft` | 每次反问（不建容器；首步直通） |
| `high` | `stable` | 直通 |
| 未定 / 空 / 未知 | —— | 回退模板静态档（**逐字保持旧行为**） |

关联把手是**模板名 = 骨架流程技能名 = 业务线 `skeleton`**（`process/confirmation.py`）：
一条链路，不需要第二张映射表；多条业务线共享同一骨架时取**最保守**（一条低档即低档）。
⇒ 「改一条业务线的 `track_level`，同一条模板的**确认行为随之变化**」，而不是只改了个字符串。

**回写与留痕（批次 3a）**：唯一回写入口 `apply_suggestion(suggestion, confirmed_by=…)` ——
`confirmed_by` 为空**即拒绝**（分析器自己不得改定义）。改动落在
`flow/business_lines/*.yaml`（**行级编辑，保留注释与排版**；重新解析校验不过则**还原文件**）
+ 登记 `business_lines` 表；留痕落
`$SHEPHERD_HOME/data/business_line_trail.jsonl`（可用 `SHEPHERD_BUSINESS_LINE_TRAIL` 覆盖），
每条记「哪次建议 / 依据哪些事件行（+ 证据指纹）/ 谁确认 / 改前改后 `rule_version`」。

### 6.7 埋点纪律

> **统计的目的不是「记录历史」，而是「改变下一次的判断」。**
> **任何一个埋点字段，必须能回答「它改变了哪一次决策」。**
> 答不上来的字段就是**哑数据** —— 要么接线，要么删除，不要留着制造「我们统计过了」的错觉。

**落地状态（批次 4）**：分析器接入复盘调度后，埋点字段第一次有了**周期性消费方** ——
`candidates` / `rejected` / `outcome` / `rule_version` 每轮被读进归因与建议，
而不是「等人手动跑一次看报表」（接线细节见 §6.8「已接入调度」）。

### 6.8 运行位置与开关

- 分析器**可开关**，且**指定执行者**：默认由框架的编排智能体承担，可由配置改指或关闭（并非所有部署都启用编排智能体）
- 采集与分析解耦：即使分析器关闭，采集仍应照常运行（关闭分析不丢语料）
- **采集侧没有开关**（批次 2 落地）：命中路径每次都落一条事件，写失败静默降级；
  落盘位置与保留策略两个配置项——`SHEPHERD_BUSINESS_LINE_EVENTS`（路径覆盖）与
  `Retention(max_bytes / max_age_days)`（默认全量，见 `flow/business_line_events.py`）
- **分析器开关（批次 3a 落地）**：`business_line.analyzer.enabled`（总开关，默认开）+
  `business_line.analyzer.agent`（执行者，默认 `muyangren`）+ `business_line.analyzer.min_samples`
  （阈值门，默认 3），默认值只写 `config_loader.DEFAULT_CONFIG`（单一真源）。
  消费方 `learning/business_line_analyzer.py::analyzer_should_run(running_agent)` ——
  **执行者不是指定者就不跑**（Hermes 侧不接这条路径）；关掉分析器，采集与命中路径逐字不变。

#### 已接入调度（批次 4 落地）

分析器**不再是「有代码没调用方」**：`gateway/learning_task.run_learning_loop` 的
**Step 2.5**（`CuratorReflector` 之后、发消息之前）调用
`gateway/business_line_task.run_business_line_analysis(profile_id)`。

- **复用既有 tick**：不新增定时器 / 协程 / cron 条目（多一套排班 = 多一套漂移源）
- **判据独立**：看「自上次分析以来的**事件条数**」（阈值 = `min_samples`），**不复用**
  复盘的 `decide_review`（它数的是**新会话**）；**没有时间节流** —— 节流由复盘的
  6h tick 天然提供，再立一个 interval 就是给同一个事实造第二套时钟
- **水位线独立**：`learning_events` 里 `event_type = business_line_analysis` 那一组行
  （复盘时钟是 `reflection_run`）—— 「自上次分析以来」只有一个来源；跳过与失败都**不推**
  水位线（那批事件留给后面的轮次）
- **门控**：`analyzer_should_run` 为假 ⇒ **不读语料、不写收件箱、不留痕**
  （`not-applicable` 与 `skipped` 是两件事）
- **旁路**：分析失败只留 `failed` 痕，复盘主链路照常走完（对齐 Step 3.5 的既有旁路纪律）
- **建议落点**：复盘结论收件箱（`review_insight_inbox`，`kind=suggestion`）⇒ 由入站侧
  回注进模型上下文；**回写唯一入口仍是** `apply_suggestion(confirmed_by=…)`，本步**不写定义**
  （验证层「效果为负」的回滚建议也一并入收件箱 —— 否则它谁也不到）
- **留痕**：`ran` / `no-finding` / `skipped`（带原因）/ `failed` 四态 + `not-applicable`；
  可查的那半 = 分析自己那一行（`learning_events`），可读的那半 = 一行 `print`；
  「跳过态」没有自己的行，它捎带在复盘 tick 行的 `business_line_*` 字段上

**验证**：`python3 -m pytest tests/test_business_line_scheduling.py tests/test_learning_loop.py -q`
（不启任何服务、不发任何消息：直调 tick + 临时目录 + 造事件语料）。

---

## 七、命名一致性（重构要求）

本机制是对既有实现的**重构**，涉及语义已变化的旧名。**旧名按新定义修正，避免将来误解埋坑**；字段改名需配套旧数据读取兼容，不做静默截断。

| 旧名 | 问题 | 修正为 |
|---|---|---|
| `view_count`（写入方直接赋值为命中数） | 名实不符；它不是「显式查看」的计数 | 删除，或分离为真正的显式计数 |
| `miss_count` | 「没命中」与「输给别人」被混为一谈 | 拆为**漏命中**与**落选**两个字段 |
| `chosen_over` | 与「候选 / 采纳」术语不一致 | `adopted_over` |
| `record_hits` | 「命中」口径含糊（扫到 ≠ 采用） | `record_scan_hits` |
| `record_use` / `beaten` | 「用」含糊；`beaten` 语义不直白 | `record_adoption` / `rejected` |
| `record_load` | 与「显式查看」对应关系不明 | `record_implicit_load` |
| `maturity`（`process/`） | 与统计语义的「成熟度」同名两义 | 步骤确认侧改 `confirmation_level`；统计侧用 `track_level` |
| `companion_flow`（清单侧） | 清单归属已升级为业务线 | 新增 `owner_business_line`；`companion_flow` 保留为兼容读取 |

**纪律**：改名必须**同步更新文档与调用点**，不留「旧名还在、语义已变」的中间态。

**落地状态（批次 2 + 批次 3b 已执行）**：上表**全部**已落地 —— 批次 2 落了 `.usage.json`
的字段与方法（见下），批次 3b 补上最后一格：`maturity`（`process/`）→ `confirmation_level`
（取值域单一真源收在 `process/confirmation.py`，全仓同步；旧名只在本表与 [ADR](../ADR.md)
的改名记录里作为**历史**出现）：

- `.usage.json` 字段：`hit_count` / `use_count` / `load_count` / `rejected_count`（落选）/
  `missed_count`（漏命中）/ `adopted_over` / `last_{hit,used,rejected,missed,loaded}_at`；
  `view_count`（`hit_count` 的镜像赋值，无信息量）**删除**
- 方法：`record_scan_hits` / `record_adoption(name, rejected=…)` / `record_missed` / `record_implicit_load`；
  `ensure_entries` 改为**缺键则补**（老条目不再永远缺列）
- **旧数据读取兼容**（不做静默截断）：老 `.usage.json` 里的 `miss_count` → `rejected_count`、
  `chosen_over` → `adopted_over`、`last_miss_at` → `last_rejected_at` 由**读取迁移**完成
  （旧名是旧语义的唯一载体，迁移表是旧名在代码里的唯一去处：`skills/usage_tracker.py`）
- 埋点写入方 `kind="business-line"`（业务线是实体层，不是技能 ⇒ 侧车里用 `type` 区分）


---

## 八、代码位置

- `src/shepherd/flow/business_line.py` — 业务线定义 / 加载 / 装配解析 / 命中事件（实体层；**定义分层加载** `L3 > L2 > L1` + 「生效层」可查 + **引用闭合硬校验**）· **批次 1 / 5a / 5b**
- `src/shepherd/flow/business_lines/*.yaml` — 定义落仓库（`L1 引擎内置`；可审阅、可 diff；样例如 `ops-check`）· **批次 1**
- `$SHEPHERD_HOME/business_lines/*.yaml`（`L2 团队共享`）与 `$SHEPHERD_HOME/profiles/<id>/business_lines/*.yaml`（`L3 执行者专有`）— 与技能分层同构的定义层叠 · **批次 5a**
- `src/shepherd/paths.py` — 定义 / 技能目录解析的同一出口（`resolve_business_line_dirs` 与 `resolve_skill_dirs` 同源，不手拼路径）· **批次 5a**
- `src/shepherd/skills/loader.py` — 技能扫描与分层标签（`skill_names_by_layer`：业务线引用闭合消费的**唯一**技能枚举）· **批次 5b**
- `src/shepherd/flow/business_line_store.py` — 实体表 `business_lines` 的 CRUD（登记 + 版本）· **批次 1**
- `src/shepherd/flow/db.py` — 表结构幂等自愈（flow.db 不走 MigrationRunner）
- `src/shepherd/migrations/021_business_lines.sql` — 版本化迁移（新鲜安装与测试的权威）· **批次 1**
- `src/shepherd/migrations/022_business_line_effective_layer.sql` — 登记表补「生效层 / 归属」（与 `flow/db.py::_ensure_business_line_columns` 逐列一致）· **批次 5c**
- `src/shepherd/migrations/056_issue_business_line.sql` — Issue 侧业务线分类（`issues.business_line_key` / `business_line_digest`；与 `flow/db.py::_RUNTIME_COLUMN_DDL` 逐列一致）· **0.4.0 · 卡 8 / #267**
- `src/shepherd/gateway/business_line_injector.py` — 四段式注入渲染 + 可见回执 · **批次 1**
- `src/shepherd/flow/business_line_events.py` — 命中事件 append-only JSONL 落盘 + 读取（批次 3 分析器的语料入口）· **批次 2**
- `src/shepherd/gateway/flow_enforcer.py` — 命中与清单注入（`build_checklist_instruction` 增 `host` 选清单）
- `src/shepherd/skills/ops-check-{linux,windows}-checklist/` — 清单技能（由业务线持有，正文不变）· **批次 1**
- `src/shepherd/skills/usage_tracker.py` — 埋点写入（§七 命名与字段修正）· **批次 2**
- `src/shepherd/skills/flow_scanner.py` — 触发自声明编译（业务线触发并入规则表）
- `src/shepherd/gateway/run_feishu.py` — 命中路径接线点（`plan_injection` 接入 + 采集写入 + 漏命中反问 + 环境画像判定 + 命中已绑定 Issue 写分类 `_bind_issue_business_line`）· **批次 2 / 0.4.0 卡 8**
- `src/shepherd/process/` — 骨架模板解析与确认闸门（`track_level` 接入点）
- `src/shepherd/process/confirmation.py` — 确认档取值域 + 统计档折算（`track_level` → `confirmation_level`，闸门消费点）· **批次 3b**
- `src/shepherd/flow/` — 实体层（业务线定义与 Story 实例）
- `src/shepherd/learning/` — 归因与建议的落点
- `src/shepherd/learning/business_line_analyzer.py` — **归因 + 建议 + 验证 + 回写留痕**（批次 3a）
- `src/shepherd/gateway/business_line_task.py` — **分析器接入复盘调度**（自己的水位线 + 事件条数判据 + 建议入收件箱 + 四态留痕）· **批次 4**
- `src/shepherd/config_loader.py` — 分析器开关默认值（`business_line.analyzer.*`，单一真源）

**已落地（批次 1）**：业务线定义与解析、四段式注入与可见回执、实体表登记与版本。
**已落地（批次 2）**：命中事件采集（append-only JSONL）、埋点按 §七 改名接线、漏命中弱信号反问、`plan_injection` 接入消息路径（含环境画像判定）。
**已落地（批次 3a）**：归因分析器（四类归因 · 带证据建议 · 只出建议）、验证层（按 `rule_version` 分段比对，效果为负出回滚建议）、回写与留痕（唯一入口 `apply_suggestion`，人工确认闸门）、`track_level` 的统计推导与回写、分析器开关与执行者配置。
**已落地（批次 3b）**：**确认闸门消费统计档**（`process/confirmation.py`：`track_level` 低档 ⇒ 每次反问 / 高档 ⇒ 直通，模板静态档降为兜底）、`maturity → confirmation_level` 全仓改名（代码 / 模板 / 文档 / ADR / 测试同步，旧名只在改名记录里作历史）、**清单归属迁移解禁**（`ownership` 经同一个 `apply_suggestion` 写回 `checklists`，`rollback` 仍拒绝）。
**已落地（批次 4）**：**分析器接入复盘调度**（`gateway/business_line_task.py` + `learning_task` 的 Step 2.5：复用既有 tick、判据与水位线各自独立、门控 + 旁路、建议入复盘结论收件箱、四态留痕）—— 闭环第一次**自己在时间上跑起来**。
**已落地（批次 5a · 存储分层第 1 步）**：**层叠通电** —— 定义目录接上 `L2` / `L3`（`paths.resolve_business_line_dirs` 与 `resolve_skill_dirs` 同源解析，不手拼路径），覆盖语义 `L3 > L2 > L1` 生效（同名 key **整条覆盖**，不做字段级 merge），「**生效层**」可查（`definition_sources()` ⇒ `{layer, path}`），跨层覆盖打一行留痕（`trace_definition_override`，`print` 级）；显式 `dirs=` 契约与「只有 `L1` ⇒ 行为逐字不变」两条回归锁定。既有调用方（命中注入 / 确认闸门 / 分析器 / 回写定位）**零改动** —— `load_all` / `definition_dirs` 签名不变，缺省即分层，于是「执行者专有的业务线」在注入与闸门处**自动生效**；回写定位（`_definition_file`）顺带落到了**生效层**那份文件上。
**已落地（批次 5b · 存储分层第 2 步）**：**引用闭合** —— 装载时硬校验（`flow/business_line.validate_reference_closure`，挂点 `load_layered` 这一唯一扫描入口）：`skeleton` / `checklists` / `capabilities` / `knowledge` 的每个引用须在**本层及更低层**真实存在（B1），低层定义**不得**上引高层技能（B2），报错文案带 key / 字段 / 技能名 / 该技能所在层 / 「下沉到哪一层」；**技能枚举复用技能侧**（`skills/loader.skill_names_by_layer`，目录解析与扫描同一套，业务线侧不另写判定），被覆盖的低层副本同样受检。装配侧补掉静默缺口（B3）：声明在 `host_profiles` 的 host 未配清单 ⇒ `resolve()` **显式报错**（不再是 `.get(h, ())` 的空清单），而定义本身仍可装载 —— 清单归属建议（§6.5）由此仍看得见缺口、人工确认后回写。`tools` 是**工具名**、不分层，不在引用集内（存在性由工具注册表在调用期裁决）；显式 `dirs=` 无层名 ⇒ 只做存在性校验、如实不做跨层判定；**无「跳过校验」开关**。存量 `ops-check`（引用全在 L1）照常装载 + 解析，新增回归锁定。

**已落地（批次 5c · 存储分层第 3 步）**：**登记表与生长归位** —— ① 登记表补 **生效层**（`effective_layer`，取值 = 卡 A 解析出的层标签 `L3-profile` / `L2-shared` / `L1-builtin`；显式 `dirs=` 序列无层名 ⇒ 如实记位次 `#n`）与 **归属**（`owner_profile`：专有层 = 该执行者，共享 / 内置为空）两列（`migrations/022` + `flow/db.py::_ensure_business_line_columns` 幂等自愈，**两处 DDL 逐列一致**；老库补列**不回填** —— 拿今天的分层结果回填历史行 = 编造当时的事实）。② **装载时幂等登记**：`gateway/run_feishu._business_lines()` 是生产**唯一的装载边界**（进程内缓存一次）⇒ 登记每进程一遍、**不给消息热路径加写库**；登记内容（name / 快照 / 生效层 / 归属 四元组）未变 ⇒ 不写库、不刷版本；失败**不影响命中路径**（定义文件是权威、表是旁证，响亮一行不静默）。③ **生长与分析产物落框架级单点**：语料 / 留痕一律 `$SHEPHERD_HOME/data/`、一次一份，**不随执行者分片**（该不变式由用例钉住，见 §九）。④ 登记表获得**真读方**：`business_line_store.diagnose` / `report` 一次答完「某 key 生效的是哪层 / 哪版 / 什么指纹」，并可 `python -m shepherd.flow.business_line_store <key>` 直接查；生产调用方两处（网关装载 + 人工回写 `apply_suggestion`）。⑤ **两条版本口径措辞统一**（`flow/db.py` / `migrations/021` 头注释 / 本模块 docstring）：`rule_version` = 定义集内容指纹、表 `version` = 每 key 的登记序号，**互不声称对应**（**改措辞、不改行为**）。

**落地轨迹（存储分层 · 三步皆已落地）**：

1. ~~**层叠通电**~~ —— **已落地（批次 5a）**：定义目录接上 `L2` / `L3`，覆盖语义（`L3 > L2 > L1`）生效，「生效层」可见
2. ~~**引用闭合**~~ —— **已落地（批次 5b）**：§3.4 的四条装载时硬校验（引用存在 / 不跨层上引 / 环境画像完整 / 覆盖可见）
3. ~~**登记表与生长归位**~~ —— **已落地（批次 5c）**：登记表补「生效层 / 归属」+ 装载时幂等登记；生长与分析产物落框架级单点（不随执行者分片）；登记表获得诊断读方（同时统一 §3.2 的两条版本口径措辞）

**已落地（0.4.0 · 卡 8 / #267）**：**Issue 侧业务线分类 + `host_profiles` 可选** —— ① `host_profiles` **非必填**（空 = 不按环境维度装配；空时 `default_host` / `checklists` 必须为空；`resolve()` 不要求 host、直接返回骨架部分；`match_candidates` 视空为与环境无关）；② **Issue 单值分类** `issues.business_line_key` + 绑定时刻的 `business_line_digest`（`business_line.definition_digest`，迁移 `056`，与 `_RUNTIME_COLUMN_DDL` 同构）；③ 写入面 `create_issue` / `update_issue`（未知 key ⇒ 400 `unknown_business_line`；骨架只做默认 flow；变化写 `issue.business_line_changed`）/ `api/app.py` / `tools/issue.py` / `flow/trigger.py`；④ 消息命中且已绑定 Issue ⇒ `run_feishu._bind_issue_business_line`（未绑定不写）；⑤ 读面投影 + 列表过滤（`business_line_key` 进游标 scope）。业务线定义**仍跨项目复用**（无 project_id / 无层级 / 不追溯）。

---

## 九、验证方式

```bash
# 业务线定义与解析（解析确定 · 缺绑定显式报错）
python3 -m pytest tests/ -k business_line -q

# 定义分层（三层同名取 L3 · L2 覆盖 L1 · 只有 L1 逐字不变 · 显式 dirs= 不被污染）
python3 -m pytest tests/test_business_line_layers.py -q

# 引用闭合（B1 引用存在 · B2 不跨层上引 · B3 环境画像完整 · 无跳过开关 · ops-check 回归）
python3 -m pytest tests/test_business_line_closure.py -q

# 登记表与生长归位（生效层/归属两列 · 旧库幂等自愈 · 两处 DDL 逐列一致 · 装载时幂等登记 ·
#                    生长单点不随执行者分片 · 诊断读方 · 三处版本措辞 · schema 失败不静默）
python3 -m pytest tests/test_business_line_registry.py -q

# Issue 侧分类 + host_profiles 可选（0.4.0 · 卡 8 / #267）：
#   host_profiles 空 = 不按环境维度（resolve 返骨架 / match_candidates 与环境无关）·
#   create/update 校验 key 并落摘要快照 · 列表过滤 · 摘要不追溯 · 消息路径命中写已绑定 Issue
python3 -m pytest tests/test_issue_business_line.py -q

# 命中采集 + 漏命中反问（事件一行一消息 · 字段非哑 · 弱信号判据）
python3 -m pytest tests/test_business_line_events.py -q

# 命中与消歧（多命中出候选 · 弱信号反问 · 回执字段）
python3 -m pytest tests/ -k "flow_enforcer or scanner" -q

# 埋点与统计（字段非哑 · 落选可观测 · 旧名迁移不截断）
python3 -m pytest tests/ -k usage -q

# 成长闭环（四类归因 · 带证据建议 · 验证层 · 回写必须人工确认 · 空语料/坏行边界）
python3 -m pytest tests/test_business_line_analyzer.py -q

# 接入调度（门控 · 旁路 · 三态留痕 · 不自动回写 · 自己的水位线）
python3 -m pytest tests/test_business_line_scheduling.py tests/test_learning_loop.py -q

# 骨架模板与确认闸门（track_level 驱动确认强度）
python3 -m pytest tests/test_process_engine.py -k "track_level or confirmation" -q

# 全量
python3 -m pytest tests/ -q
```

**实际操作路径**：定义一条含两种环境画像的业务线 → 以同一句话在两种环境下各触发一次 → 断言两次装配的骨架相同、清单不同 → 制造一次多命中（应出候选而不出装配单）→ 制造一次弱信号（应反问而非静默）→ 检查事件日志能回答「为什么没命中 / 为什么被否」。

批次 2 的可复现检查（事件日志落地）：

```bash
# 落盘路径（可用环境变量覆盖）
echo "$SHEPHERD_HOME/data/business_line_events.jsonl"     # 或 SHEPHERD_BUSINESS_LINE_EVENTS
# 一行一条消息；键集 = BusinessLineHit.to_dict()
tail -1 "$SHEPHERD_HOME/data/business_line_events.jsonl" | python3 -c \
  "import json,sys; row=json.load(sys.stdin); print(sorted(row)); print(row['decision'], row['candidates'])"
```

批次 5a 的可复现检查（分层通电 · 「生效层」可查 · 覆盖留痕）：

```bash
# 把 L1 那份原样放一份到 L2（团队共享）—— 应看到一行 🔀 留痕，且生效层变为 L2
SHEPHERD_HOME="${SHEPHERD_HOME:-$HOME/.shepherd}"
mkdir -p "$SHEPHERD_HOME/business_lines"
cp src/shepherd/flow/business_lines/ops-check.yaml "$SHEPHERD_HOME/business_lines/ops-check.yaml"
python3 -c "from shepherd.flow import business_line as BL; print(BL.definition_dirs()); \
print(BL.definition_sources()['ops-check'])"
# 预期：先一行 🔀（生效层=L2-shared 被覆盖层=L1-builtin 出处=…/business_lines/ops-check.yaml），
#       再 DefinitionSource(key='ops-check', layer='L2-shared', path='…/business_lines/ops-check.yaml')
# 收回：删掉那份 L2 副本 ⇒ 生效层回到 L1-builtin，且不再有留痕
```

批次 5c 的可复现检查（登记表诊断 · 装载时幂等登记 · 生长单点）：

```bash
# ① 诊断查询：某 key 现在生效的是哪一层 / 哪一版 / 什么指纹（一次答完）
python3 -m shepherd.flow.business_line_store ops-check
# 预期：🔎 … key=ops-check 生效层=L1-builtin 版本=<登记序号> 指纹=<sha256 前 16 位> 出处=…/ops-check.yaml
#       （表里没有这一行 ⇒ 末尾提示「跑一次装载登记」；定义了没登记也是一种故障，必须分得开）
# 退出码：查到了 0；问了不存在的 key ⇒ 1（「查无此物」不许报成成功）

# ② 装载时幂等登记：网关装载是唯一入口（进程内缓存一次），可单独触发同一条路径
python3 -c "from shepherd.flow import business_line_store as ST; print(ST.register_all(created_by=ST.CREATED_BY_LOAD))"
# 预期：{'ops-check': 1}；再跑一次仍是 1（内容未变 ⇒ 不写库、不刷版本）

# ③ 生长与分析产物是**框架级单点**（不随执行者分片）
echo "$SHEPHERD_HOME/data/business_line_events.jsonl"   # 语料
echo "$SHEPHERD_HOME/data/business_line_trail.jsonl"    # 回写留痕
# 两者都只看 SHEPHERD_HOME，与 SHEPHERD_PROFILE 无关（换执行者路径逐字相同）
```

**文档一致性**：`bash scripts/check-docs.sh`。

---

## 十、已知限制

- **命中以触发词 + 多信号为主**，语义匹配（向量检索）尚未纳入默认路径；同义表达依赖 `aliases` 生长
- **别名与否定词的增长是有代价的**：规则越多越难维护。防线是每条规则**可追溯到某次分析的某个样本**，且**可验证、可回滚**（§6.6）
- **置信档的自动降档依赖纠正信号**：用户不纠正时，误命中不会被发现 ⇒ 可见回执（§5.3）是它成立的前提
- **语料保留策略**：当前全量保留（含原文），时间窗口与体积上限留作配置项；部署侧需自行评估合规要求
- **分析频率上限 = 复盘 tick 频率**（默认 6h）：分析器接入复盘调度后**没有独立排班**（刻意的，见 §6.8）—— 要更勤或更疏，改的是复盘的 interval，不是分析器的
- **环境画像粒度**：当前为 OS 级字符串；若需要叠加运行形态（本地 / 云 / 容器）等多维，需升级为结构化对象
- **存储分层三步皆已落地（批次 5a / 5b / 5c）**：定义按 `L3 > L2 > L1` 层叠、跨层覆盖有留痕且「生效层」可查；§3.4 的四条装载时硬校验（引用存在 / 不跨层上引 / 环境画像完整 / 覆盖可见）在装载与装配处**硬报错**；登记表补「生效层 / 归属」并具备诊断读方。**残留边界两条**：① 装载期硬报错在网关侧会**整条停用命中路径**（装载失败 ⇒ 该进程当轮没有业务线可用）—— 这是把「悬空引用静默通过」换成「响亮拒绝」的代价，刻意的；② 引用闭合校验的是**技能名是否存在**，不校验技能语义是否真的适合该业务线（后者是清单与知识的人工职责）
- **层数封顶 3**：不引入**补丁式覆盖**（同名 key 即整条覆盖），也不做自动化归并通道 —— 层数本身就是漂移源（本仓有过两套时钟漂移的教训）
- **Issue 侧分类是单值**（0.4.0 · 卡 8 / #267）：`issues.business_line_key` 同一时刻至多一条，不建 Issue↔业务线关联表；跨多条线的需求需另立规格。业务线定义 / Flow 事后变化**不追溯**已有 Issue（摘要快照 `business_line_digest` 只在绑定那一刻算一次）
- **作用域不做「角色」维度**：只该某角色命中的业务线，靠**部署侧「装 / 不装」**隔离（决策见 [ADR](../ADR.md) 2026-10-12 条）
- **纠正信号尚无生产方（2026-10-13 卡 D 复核后的结论，含「为什么今天仍不可测」）**：§6.6 的自动降档依赖 `outcome = corrected`，但**没有任何机械可观测的信号源**产生它 —— 逐条核过：(a) `process/` 确认闸门的拒绝 / 改写路径（`ProcessEngine._confirmation_check` / `process/approval.resolve_approval` 认 `N-` / `M-`）在**生产从未被接线**（`ProcessEngine` 无实例化、`confirm_step` 回调无调用方）；(b) 多命中反问的「未被采纳」（`_consume_pending_business_line` 把 `chosen not in candidates` 静默丢掉）落在 `chosen == ""` 的 `asked` 行上，**喂不动任何消费点**，且「没选候选」也可能只是换了话题（那是猜，不是观测）；(c) §6.3 原话的「绑定被改 / 任务被重开」（`story_flow_bindings` / `reopen_story`）确有其事，但事件 11 键里没有 story_id ⇒ 机械归行做不到。⇒ **本轮只让 `outcome` 能被填上（`build_hit` 可选入参，默认留白），一行埋点都不写**；读数侧按 §6.4 的读数纪律标「不可测」（**不得把 `0` 当作「没有误命中」**，也**不得据它升档**）。**接线者注意**：结局行只能 append-only 追加并用 `for_row` 指回原行行号（`read_all()` 顺序，0-based）；而**「读方如何消费结局行」（折叠回原行 / 还是另立存储面）尚未裁定** —— 不折叠会让同一次命中被计两次（污染命中率的分母与 `corrected` 的分子），接线前必须先定这一条。

---

## 相关

- [技能系统](skills.md) — 三层分类、注入策略、使用量口径与埋点纪律
- [流程引擎](flow-engine.md) — 流程模板、触发自声明、确认闸门与动作指令闸门
- [学习闭环](learning-loop.md) — 从执行中沉淀能力
- [配置与实例管理](configuration.md) — 分析器开关与执行者配置的落点
- [ADR.md](../ADR.md) — 本机制的关键决策与权衡
