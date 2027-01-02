# 定时与自主调度

> 框架如何在「没人说话」时仍然前进——触发模型、执行体、智能体归属、任务生命周期、多智能体协作。
> **面向读者**：修改定时任务、自主触发或父子协作的贡献者。
> **前置阅读**：[感知层](perception.md)、[流程引擎](flow-engine.md)、[会话与记忆](session-and-memory.md)

---

## 一、定位

智能体不只被动响应消息。有大量工作必须发生在没人推动的时候：

- **定时感知**——把"我不在时发生的事"补进来（见[感知层](perception.md)）
- **定期复盘**——沉淀记忆与技能（见[学习闭环](learning-loop.md)）
- **看板轮询**——检查是否有需要自己接手的任务
- **健康检查与备份清理**——框架自身的维护

这些都依赖同一个**进程内调度底座**。

### 1.1 触发模型：定时只是触发器的第二种形态

框架的运转可以归纳为一条管线：

```
触发器（谁发起）→ 载体（做什么）→ 结构（怎么推进）→ 能力（用什么）→ 记忆（怎么延续）→ 交付
```

人工消息与定时任务在这条管线里**只有一个环节不同**：上游的触发源。人工由人敲字触发，定时由时钟触发；**下游完全相同**。

**为什么强调这一点**：如果定时被实现成独立子系统（独立的会话、独立的智能体实例、独立的上下文生命周期），下游整条管线——载体、结构、能力、记忆——都会与它失联。结果就是每次执行都像一个"从零开始的陌生人"：不记得上次做到哪、不知道这件事的来龙去脉、失败了也没有依据去判断原因。

**因此**：定时不是新功能，是**触发器的第二种形态**，它应当接进同一条管线，而不是重建一条。

### 1.2 三种触发形态，一条执行内核

§1.1 区分的是「谁发起」（人 vs 时钟）。对**框架自己要跑的模型职责**而言，触发实际有三类，差别只在入口：

- **回合触发**——由消息驱动，在对话收尾处追加一段职责（刻印、会话评审）。它必须跟着对话走：产物只对刚刚结束的那一轮有意义。
- **空闲触发**——由「用户不在用」驱动（记忆整理）。它挑的是**时机**：抢用户那一轮没有意义，因为整理不服务于任何一次具体对话。
- **槽位触发**——由时钟驱动（复盘、备份、巡检）。它挑的是**节律**，并要求「停机期间到点的槽位可计算、可补跑」。

入口语义确实不同，但**「怎么跑」没有业务差异**：装配一次模型调用 → 跑一轮 → 写产出 → 落一次留痕。职责之间的差异全部可以用**参数**表达：

- 提示词 / 人格（含「是否使用框架功课身份」，见 §1.3）
- 技能与工具白名单
- 身份（模型 / 凭据 / 归属 profile）
- 触发（上述三类之一）
- 产出落点与交付方式

**因此：执行内核只有一条，入口与身份是它的参数。** 这是纪律而非优化建议——同一类职责的实现一旦分裂成多套，代价是可预期的：

- 同一类缺陷要在每一套里各修一遍；漏修一套，就有一个职责长期不工作而无人察觉
- 每一套各自决定「要不要留痕」，可观测性必然参差不齐：有的职责执行有日志，有的**只在数据库里留一行、日志里一个字都没有**
- 「这件事归谁负责」在代码里没有唯一答案；出现「某条路径默认没有承担者」时，没有任何一处会报错

> **反模式：为一种「要跑模型」的职责新写一套执行路径。**
> 判据：如果两个职责的差异**全部能用参数表达**，就不许新写路径；如果表达不了，说明缺的是新的**维度**——那要先改 §1.3 的表，再写代码。

**实现落点**：`src/shepherd/core/kernel.py` —— 内核只做「装配 → 跑一轮 → 写产出 → 落留痕」四步，
职责差异落在 `ExecutionSpec` 的字段上（身份 / 触发 / 提示词 · 人格 / 技能与工具白名单 / 产出落点）。
反模式判据已固化为**可执行断言**（`tests/test_execution_kernel_guard.py`）：源码里出现绕过内核的新模型调用点即红，
且两个已迁移的调用方跑一轮时，模型调用栈的上一帧必须落在内核里 —— 于是 review 不必靠人眼盯。

### 1.3 判据：什么必须统一，什么必须分开

新增或改造任何「要跑模型」的职责前，逐维过一遍。**维度的性质决定答案**：这一维在职责之间**有真实业务差异**就必须分开，**没有差异**就必须统一。

| 维度 | 问题 | 判据 | 结论 |
|---|---|---|---|
| **触发** | 什么时候跑？ | 触发源的**本质**：消息 / 空闲 / 时钟 | **必须分开**。三类的「漏跑、重复、补跑」语义完全不同，混在一处必然靠打补丁收敛 |
| **身份** | 模型以谁的名义跑？ | 产出的**归属与责任**是谁的 | **必须分开**。取值见下 |
| **执行** | 怎么跑？ | 「装配 → 跑一轮 → 写产出 → 留痕」在职责之间有业务差异吗？ | **必须统一**。差异全部参数化（§1.2） |
| **载体** | 独立进程还是宿主进程内？ | 产出对「宿主进程活着」的依赖有多强 | **由触发推出**，不是偏好（见下） |

**身份轴的三种取值**（判据 = 产出的归属与责任）：

- **框架功课身份**——产出是**框架自己的功课**（刻印、复盘），不假借某个智能体对外说话。人格随框架走、与部署无关，且**不可被智能体改写**：可写的人类人格等于把偏见过继给功课。
- **业务智能体身份**——产出是**替某个智能体对外做事**（定时任务的结果投递、巡检产出的稿件）。身份 / 凭据 / 模型按归属 profile 加载；占用「分身」的号数与额度，因此纳入治理。
- **无身份**——不需要语义理解的确定性操作：纯脚本，不调用模型。

> 区分功课身份与业务身份不是为了整齐：功课产出**不进对外话语体系**，业务产出**会以某个智能体的名义发出**。两者混用只有两种后果——功课冒充业务身份对外说话，或业务产出无法追溯到责任主体。

**载体轴由触发推出**：

| 触发 | 载体 | 理由 |
|---|---|---|
| 回合 | 宿主进程内（跟随对话生命周期） | 对话结束，这一轮的产出即无意义 |
| 空闲 | 宿主进程内 | 空闲判定本身就是宿主的状态 |
| 槽位 | **独立进程** ＋ 槽位落库 ＋ 漏跑补执行 | 「没跑」必须可计算、可补；宿主重启不得丢失排班，也不得丢失在跑的那一轮 |

**交付前的一致性检查**（逐条答得上来才算设计完成）：

1. **唯一承担者**——这份职责在系统里只有一处排班；不允许「一处移交、另一处顺手做」
2. **可观测**——每次执行都落一次可查的留痕（成功 / 失败 / 跳过 / **被取消**都算），且至少有一处人类可读
3. **可补跑**——槽位触发必须能回答「停机期间欠了几轮、补了几轮、放弃了几轮」
4. **可归类**——这份职责能在这张表里找到**一格**；找不到 ⇒ 先改表，再写代码

**验证方式**：`python3 -m pytest tests/test_execution_body.py tests/test_learning_review_clock.py tests/test_cron_trigger_kind.py -q`（槽位排班与补执行 / 时钟持久化 / 触发来源），并在改动后跑 `scripts/check-docs.sh` 确认引用可解析。

---

## 二、执行体模型

定时任务的核心问题不是"怎么算触发时间"，而是**"由谁来执行"**。执行体的选择决定了任务需要什么上下文、要不要 Story、以及失败时能不能被分析。

### 2.1 三种参与程度

**（一）纯脚本**

- 执行体：无智能体参与，直接运行命令或脚本
- 载体：不需要 Story
- 适用：确定性操作——备份、健康检查、日志清理、数据同步、抓取落盘
- 判据：**这件事能被写成确定性代码吗？**能，就不该让智能体参与

> 智能体参与是有成本的：它引入不确定性、消耗轮次与 token、需要上下文。**确定性的活让脚本干**，是纪律不是妥协。

**（二）部分脚本 + 部分智能体**

- 执行体：脚本负责确定性部分（抓取、过滤、聚合、落盘），智能体负责需要理解的部分（归纳、判断、成文、决策）
- 载体：**Story**（承载阶段与延续）
- 适用：结果需要语义处理，但数据获取可以被确定化

> 典型形态：脚本产出结构化中间结果 → 智能体读取后归纳成文。这样既避免了"让智能体去做它不擅长的机械工作"，也避免了"纯脚本无法处理描述性内容"。

**（三）完全智能体主动执行**

- 执行体：智能体全程主动推进
- 载体：**Story**
- 适用：目标开放、需要判断与多步推进的长期任务（运营、跟进、持续改进）

### 2.2 智能体参与必须显式声明边界

**智能体一旦参与，就必须明确它接管的是哪一段。** 边界不清会导致两类问题：脚本该做的活被智能体做了（不可靠、不可复现），或智能体该判断的地方被脚本写死（僵化、遇到意外就失败）。

因此每条任务都应显式声明：

- **参与程度**（上述三种之一）
- **智能体接管的环节**（从哪一步到哪一步）
- **脚本与智能体的交接物**（什么格式、什么位置）

### 2.3 Story 在两个智能体参与模式中的作用

对「部分脚本 + 部分智能体」和「完全智能体主动执行」两种模式，**Story 是整个流程的控制面**。它让智能体在介入时能明确三件事：

1. **当前处于哪个阶段** —— 不需要每次重新推断"我该做什么"，Story 的阶段就是答案
2. **遇到意外时如何规避** —— 意外不是全新的处境，Story 里有前因、有既往结论、有已排除的路径
3. **失败时能不能判断** —— 这是最关键的一条。没有 Story，任务失败就只是"失败了"；有 Story，失败是可分析的：属于哪个阶段、此前是否发生过、有没有已知的规避方式、应当重试还是调整还是暂停

> **失败时没有判断逻辑，等于把不确定性直接丢给人。** Story 的价值不只是"记住上下文"，而是让失败**有依据被分析**。

### 2.4 Story 绑定模式

任务与 Story 的绑定关系由任务声明，三种模式：

- **单例**（`singleton`）—— 长期运营复用同一条 Story。绑定键固定
- **每次新建**（`per_run`）—— 每次执行产生一条新 Story。绑定键**必须逐次唯一**
- **窗口期**（`window`）—— 按周期滚动。粒度 `day` / `week` / `month`，绑定键形如 `week:2026-W37`

**为什么 `per_run` 的绑定键不能只用时间戳**：定时任务与手动触发可能落在同一秒。若绑定键只含"秒级时间戳"，两次执行会派生出同一个键 → 复用同一条 Story → "每次执行一条新 Story"**静默失效**。绑定键须含运行序号。

**声明约束**：

- 声明了流程模板（flow）即视为启用 Story 载体，绑定模式默认为单例
- 声明了非 `none` 的绑定模式则**必须**同时声明流程模板 —— 阶段来自模板，没有模板就没有"当前阶段"可载
- **纯脚本任务两者都不得声明**（见 §2.1）

**Story 载体不可用时**：**明确失败**，不得降级为"无 Story 执行"。理由：Story 是控制面——阶段感知、意外规避依据、失败可分析性全部来自它，失去 Story 等于失去这三样，那正是本机制要避免的状态。失败结果按 §10.3 走反应通道，由归属智能体判断后续（例如"Story 不存在，需创建"）。

---

## 三、智能体归属与权限边界

框架从设计之初就是**多智能体**的：每只智能体有自己的 profile、技能集、工具权限、凭据与数据边界。这给定时任务带来一个必须显式回答的问题：**这条任务是以谁的身份在做事？**

### 3.1 每条任务必须绑定归属智能体

**所有**任务类型（含纯脚本）都必须声明归属智能体。原因：

- **权限**——能访问哪些资源（消息平台、文档、数据库、外部 API）
- **能力**——可加载哪些技能
- **配置**——模型、工具集、工作目录、超时基线
- **凭据**——用谁的 token 去读写外部系统
- **数据边界**——能读写哪些会话、记忆域、文件

**为什么纯脚本也需要**：脚本同样会触碰外部资源。例如一个"读写飞书文档"的脚本，它用的是**谁的凭据**、操作的是**谁的文档空间**——这不是脚本自身的属性，而是**归属智能体**的属性。没有归属声明，脚本要么用调度进程的默认环境（错误且不可预测），要么无法确定权限。

### 3.2 执行时按归属加载环境

调度器自身的运行环境**不是**任务的执行环境。每次执行都应当：

1. 解析任务的归属智能体
2. 按该智能体的 profile 加载环境（配置、技能、工具集、凭据）
3. 在该环境内执行声明的工作
4. 以该身份记录审计

### 3.3 越权与边界防护

- **智能体不得创建"以其他智能体身份执行"的任务**——否则等于借用他人权限（需要时走显式授权，而非默认允许）
- **跨归属登记的显式授权路径（#173）**——`cron` 工具的 `create` 接受可选 `owner`：省略或等于调用者时走原路径（无审批）；`owner != 调用者` 时**必须先经人类审批**（既有 P0 审批卡，`action='cron.create.cross_owner'`，与 `cron.remove` 同档，**不能自批**），批准后调度层才接受 `owner=<他人>` + `created_by=agent:<caller>` 的落库，并把审批单 id 写进 `cron_job_audit`（一次性消费，重放拒绝）。**没有审批证明时**调度层照旧拒绝跨 owner 的 agent `created_by`；SelfGuard 的 `cron_bypass` 仍硬拒原始 CLI 形态。校验与一次性消费见 `cron/cross_owner.py`
- 归属智能体被停用/迁移时，其名下任务必须被显式处理（转移或停用），不能静默成为一个"无人认领但仍会执行"的孤儿
- 审计需区分两个维度：**由谁创建**（`created_by`）与**以谁的身份执行**（`owner`）

---

## 四、隔离执行：上下文与执行实例解耦

### 4.1 结论

**每次执行使用独立的智能体实例，不复用正在对话中的智能体会话。**

### 4.2 理由

1. **环境基线一致** —— 每次执行从同一个已知状态出发，行为可复现、可比较。若复用对话会话，则"环境"包含用户当前正在说的话、刚发生的上下文，同一任务在不同时间执行的环境完全不同，无法复现也无法验证
2. **不干扰正在进行的对话** —— 定时任务与人的对话是两个平行的执行流。复用会话意味着任务会挤进用户的对话轮次，既干扰用户，也被用户的消息干扰
3. **权限清晰** —— 隔离实例以任务声明的归属智能体身份运行，不会"借用"当前会话的权限与场景
4. **失败隔离** —— 任务崩溃、超时、陷入异常循环，都不会污染对话会话的状态
5. **审计清晰** —— 每次执行是一个独立可追溯的单元

### 4.3 那上下文从哪来

这是隔离执行最容易被误解的地方：**隔离 ≠ 无状态**。

隔离的是**执行实例**，不是**上下文**。任务的上下文来自**持久结构**：

- **Story 状态** —— 上次做到哪、结论是什么、遗留什么（见 §2.3）
- **技能与流程声明** —— 这条任务应当按什么方式做
- **归属智能体的记忆** —— 该智能体的长期记忆与刻印

**关键洞察**：上下文与执行实例**解耦**。因为上下文存在 Story 与记忆中，而不是存在某个会话里，所以每次执行都可以是全新的实例，却仍然"记得"这件事的来龙去脉。

> 这也是为什么"要不要复用正在对话的 AI"这个问法可以退役了——**一旦上下文由持久结构承载，复用会话就既无必要、也有害**（环境不可复现、干扰对话）。

### 4.4 已评估但未采用：投递到既有会话

曾评估过另一条路径：不新开实例，而是把任务**投递进既有会话**，由那个会话的智能体顺带处理。**不采用**，理由：

- 破坏环境基线一致性（§4.2 第 1 条）
- 与用户对话争夺轮次，必然产生排队与抢占问题
- 权限边界模糊（会话身份 vs 任务归属）
- 结论：**收益（省一次实例启动）远小于代价**

### 4.5 非交互执行：不等待人工审批

cron 唤起的智能体轮次**没有可交互的人类审批通道**（没人盯着一张十点才到的卡片）。
因此它在执行作用域内停用交互式审批请求（`security.self_guard.suppress_approval_requests`）：
命中的 SelfGuard P0 审批**立即 fail-closed**（不发卡、不轮询、直接拒绝），
与子智能体作用域同一语义；否则审批 TTL 与 cron 任务超时相等时，任务必被自己的审批等死。

同一作用域把会话归因设为任务归属 `owner`：审批记录 / 留痕的 `requester` 是归属
profile，而不是 `agent:unknown`（kernel 路径不继承任何对话会话的上下文）。

> 调度归属化（owner-scoped lease + 归属过滤 + 归属 bot 投递，GitHub #302）见 §六
> 与 §6.4。

---

## 五、多智能体协作

一条定时任务往往不是"一个智能体做一件事"，而是**多个智能体接力完成一件事**。例如：

1. 第一步：智能体 A 查询并分析信息
2. 第二步：交给负责写作的智能体 B，把信息整理成文档
3. 第三步：再由智能体 C 分发或做后续处理

### 5.1 现有机制已经支持

这条链路**不需要新机制**，框架已有的三样东西组合即可：

- **任务派发** —— 指定承接者并交接（Story → Task → 牧笛，见[流程引擎](flow-engine.md)）
- **父子委派** —— 同步委派并等待结果，参数含标题、承接者、正文、父任务 ID、超时（见 §七）
- **Story** —— 承载多步骤的阶段与状态，是可以被多个智能体接力推进的载体

**映射上述三步**：步骤 1 → 委派给 A；步骤 2 → 依赖步骤 1 的产出，委派给 B；步骤 3 → 依赖步骤 2 的产出，委派给 C。依赖关系由 Story 的阶段与任务表达，步骤间的产出通过 Story 与消息传递。

### 5.2 需要补充的部分

架构够用，但有两处需要明确：

- **编排声明** —— 任务定义里要能声明"这属于哪个流程"，即引用 Flow 模板与技能集，让每个接手的智能体知道自己处于哪个阶段（而非各自重新推断）
- **产物传递规范** —— 步骤之间传递什么、放在哪，需要有约定，否则第一步的分析结果到第二步可能"找不到"

#### 产物传递的三种位置

- **下一步看板任务的正文** —— 主通道。承接方开工即可见
- **Story 进度日志** —— 跨执行、跨承接方的延续通道
- **文件只传路径** —— 不复制内容，避免副本漂移

**上游产物缺失时**：任务正文须**显式标注**并给出上一步的任务 id，要求承接方**显式失败或显式降级**——不允许"没拿到就继续"。

#### 静态编排的边界

- 步骤字段采用**白名单**（标题、承接者、正文、超时）；未知字段直接报错，避免拼写错误被静默忽略
- 步骤数设上限；执行顺序 = 声明顺序
- 依赖由**看板父任务关系**表达（第 N 步的父 = 第 N-1 步）
- 整轮预算按剩余时间逐步收敛，但**预算紧张时仍照常派发**，由委派层超时报出**步骤定位**——否则失败会退化成"预算不够"，失去可分析性

### 5.3 静态编排 vs 动态编排

- **静态**：任务定义时就把步骤与承接者写清楚（适合稳定流程）
- **动态**：由当前阶段执行的智能体在运行时决定"下一步交给谁"（适合需要判断的场景）

两者都基于同一套机制（委派 + 看板 + Story），差别只在"谁决定下一步"。**建议先支持静态**，因为静态可测、可复现；动态编排依赖智能体判断的稳定性，应作为后续演进。

---

## 六、调度器

- **运行在网关进程内**，不是独立服务
- 解析标准 **cron 表达式**
- 两类任务：
  - **系统级**——框架自身的维护（整理、备份、清理等）
  - **用户级**——实例自定义的周期任务
- 默认**每 60 秒**检查一次到期任务

**为什么放在网关进程内**：调度任务大多要访问网关已持有的资源（会话、数据库、消息适配器、技能库）。拆成独立进程会引入跨进程协调与状态同步成本，而任务量与网关同量级，不值得。代价是任务生命周期与网关绑定——网关重启后调度随之恢复，不产生"孤儿定时器"。

**多进程下的排他（按归属的租约 + 归属过滤，owner-scoped scheduling）**：网关可能同时存在多个实例（多 profile），每个 profile 的网关都起自己的调度器。租约按**归属**命名（`cron_lease.name = scheduler:<profile>`），到期任务按 `owner = self.profile` 过滤 ⇒ A 的网关只执行 A 的到期任务，不会抢走 B 的任务，也不会用 A 的执行进程去跑 B 的身份（这正是 #302「wrong bot ⇒ 400」的根因：全局单租约 + 无 owner 过滤）。租约过期（持有者崩溃）后由同 owner 的下一个实例接管；单条任务落库前仍用 `running_since IS NULL` 原子占位。三条边界：

- **系统级维护任务**（`created_by='system'`，curator / backup / cleanup）是实例共享的：任一 profile 的调度器都可原子占位执行（不因最初 seed 它的 profile 停用而集体停摆）；其归属仍是 `owner` 字段（决定投递目标与凭据）。
- **无 profile 的调用**（CLI `run-once` / 测试 / 单机）：沿用全局租约名 `scheduler` 与全量到期任务 —— 行为与历史一致。
- **归属 profile 的网关停用时任务不静默丢失**：别家到期的任务留在原处（`next_run_at` 不动），计入 tick 结果的 `deferred` 并打 WARNING 日志；归属网关醒来后的首个 tick 按「逾期只补跑一次」执行。（0.10.0 · #123 起这是默认策略 `catch_up_once`；`misfire_policy=skip`（错过的槽位 > 1 时）/ 超出 `max_lateness_seconds` 窗口则放弃，见 §10.7）
- **僵尸占位对账**仍全局进行（只清超时的 `running_since`，不改控制态），任何实例都能回收崩溃实例留下的占位。

### 6.1 执行轮次与运行身份：cron ↔ `agent_runs`

每次 cron 执行（**调度触发**与**手动「立即执行一次」**共用同一条执行轮次）在 `flow.db` 的 `agent_runs` 里有一个**运行身份**，在 `runtime.db` 的 `cron_run_log` 里有**一行**运行日志；两者由 `run_id` 关联，一轮一行（部分唯一索引 `idx_crl_run`）。

**身份映射**（`src/shepherd/flow/agent_run_lifecycle.py` 的 cron 入口固定写，不接受调用方覆盖）：

- `kind='cron'`、`trigger_kind='scheduled' | 'manual'`（`CRON_TRIGGER_KINDS`）
- `source_job_id=<job_id>`、`owner_profile=<job.owner>`（**必须非空**；缺失时执行前失败，不落匿名 run）
- `owner_uid = created_by_uid = 'cron:<job_id>'`（服务主体，不是人类 UID）
- `role='executor'`、`branch_id=NULL`、`acceptance_state='not_required'`、`mode='live'`、`project_id=NULL`
- `request_id='cron:<job_id>:<run_marker>'` 是**创建幂等键**：同一轮重复创建返回同一 run、不重复写事件

cron run **不走** manual run 的 route / context manifest / 分支 / worktree / 验收解析 —— 那套是带人类 owner 的控制面入口，与不带用户身份的服务主体语义不同（见 [agent-branches.md](agent-branches.md)）。只做「创建 → claim（建 active attempt）→ 心跳 → 终态 / 取消」，事件为 `run.created` / `run.claimed` / `run.succeeded` / `run.failed`。

**一轮的写入顺序**（`src/shepherd/cron/scheduler.py` 的 `_execute_round`，调度与手动共用）：

1. `_claim_job` 原子占位 `running_since`（`UPDATE ... WHERE running_since IS NULL`）—— 失败即「并发实例 / 上一轮仍在跑」⇒ `skipped`，**不建 run、不写日志**
2. 建 run（`kind=cron`、`status=queued`）→ 立即 claim（`run.claimed`，建 active attempt，租约 90s）
3. `cron_run_log` 落**占位行**（`status='running'`，带 `run_id` / `trigger_kind` / `started_at`；`completed_at` / `duration_ms` 留空）—— 执行期间即可见
4. 执行 `_run_declared`；期间心跳续租（`cron/agent_run_link.py` 的 `HEARTBEAT_INTERVAL_SECONDS` = 30s）
5. 写 run / attempt 终态（**提交点**）→ 同一占位行回填终态与 `output` / `error`
6. 更新控制态：`last_run_at` / `run_count` / `fail_count` / 重排 `next_run_at` / 清 `running_since`

- **手动 run-once** 走同一轮，但 `trigger_kind='manual'` 且**不重排** `next_run_at`（`reschedule=False`）—— 人工执行不改变任务节律
- **状态映射**：执行体 `ok` → `succeeded`；`error` / 失败 → `failed`；超时 → `failed` + `cron_timeout`；意外异常 → `failed` + `cron_execution_failed`；执行体返回 `waiting` → `failed` + `cron_waiting_unsupported`（cron run 没有等待语义）；未知状态 → `failed`。`cron_run_log.output` / `error` 保留原有文本语义
- `_finish_job` 在**无占位行**时继续 `INSERT`（兼容旧调用）；有占位行时按 `placeholder_id` 原地更新并回填 `run_id`
- **事务边界**：`agent_run_lifecycle` 的 cron 入口只做判定与编排、写入一律 `commit=False`；`BEGIN IMMEDIATE` 事务由 `cron/agent_run_link.py` 持有。判定失败抛 `LifecycleError` 时**提交已发生的判定写入**（如租约过期的惰性收尾），其它异常回滚，不留半条 run

**失败语义（fail closed，错误码只增不改）**：

- `cron_run_create_failed` —— 建 run 失败（含 `owner` 缺失、flow.db 不可用）：**不执行任务**，写 error 日志、记 `fail_count`、清 `running_since`
- `cron_run_claim_failed` —— claim 失败：**不执行任务**，取消刚建的 queued run（`status='cancelled'`，不留无人处理的半条 run），写 error 日志并释放占位
- `cron_run_log_failed` —— 日志占位 / 更新写入失败（setup 阶段）：不执行任务，取消刚建的 run
- `cron_run_finish_failed` —— run 终态写入失败：**不更新日志占位、不清 `running_since`**，不触发成功交付；留给后续对账
- `cron_lease_lost` —— 心跳判定 `stale_attempt`：取消本地执行（**有界等待** + 杀子进程整组，不留孤儿进程），写 error 日志，**不再写 run 终态**（惰性过期已把 attempt 标 `stale`、run 标 `interrupted`），不伪造成功
- `cron_interrupted` / `cron_zombie_reclaimed` —— 僵尸占位对账的稳定错误码（见下）；对账不做自动重放
- 心跳的**瞬时 DB 错误**只记日志、下一周期重试，不终止执行

**子进程清理**：脚本执行体以独立进程组启动（`start_new_session=True`），超时或租约丢失时对整组 `SIGKILL`（`scheduler._kill_process_tree`）—— 只杀 shell 会留下它起的后台子进程。

### 6.2 僵尸占位对账

`_cleanup_zombies` 保留原超时判据 `max(stale_running_timeout, timeout_seconds + 60)`，但**不再只清空 `running_since`** —— 它要在跨库（runtime.db ↔ flow.db）上把僵尸那一轮的 run / attempt 事实收敛，再释放占位。执行分阶段：**先只读选候选（runtime.db 短事务）→ flow.db 对账 → runtime.db 条件落库**，不持 runtime 事务去等 flow.db。

对每个超时僵尸 job（`running_since` 非空且超时）：

1. 找它当前 `status='running'` 的 `cron_run_log` 占位行（按 job_id；多条时优先带 `run_id` 的最新一条）。
2. **有 `run_id`** → 调用 flow 侧对账入口 `flow/agent_run_lifecycle.py::reconcile_cron_run(job_id, run_id, now_ms)`（事务包装：`cron/agent_run_link.py::reconcile_run`；只读**已存在**的 flow.db，不建库、不执行 DDL、不做 schema 迁移）：
   - attempt 仍 active 且 lease 未过期 → 返回 `active`：**本次不回收**，保留占位与 `running_since`，下个 tick 再看（可能另有 worker 仍在执行）；
   - attempt active 且 lease 已过期 → attempt 标 `stale`（写 `attempt.stale` 事件）、run 标 `interrupted`（`error_code='cron_zombie_reclaimed'`，写 `run.interrupted` 事件），返回 `reclaimed`；**不重建 attempt、不重新 claim、不重放**；
   - run 仍是 `queued` / `running` 但无 active attempt（异常残留）→ 无有效 lease ⇒ 保守标 `interrupted`（同样 `cron_zombie_reclaimed`），返回 `reclaimed`；
   - run 已是终态（`succeeded` / `failed` / `cancelled` / `interrupted`）→ 返回 `terminal`：**原样返回**，不改 run、不写重复事件；
   - run 行不存在 / 非 cron run / `source_job_id` 与 job 不一致（断链），或 `waiting` 等非 cron 运行态 → 返回 `undetermined`：**保留占位与 `running_since`**，记录错误，下个 tick 重试；**不得伪造 run**；
   - flow.db 不可用 / `schema_unsupported` / 锁超时 → 抛错：**保留占位与 `running_since`**，下个 tick 重试；绝不因 flow 不可用而释放占位。
3. **没有 `run_id` 的旧占位 / 无占位的旧任务** → 保持旧行为：只清空 `running_since`，不伪造 run、不新增日志。
4. 对账得 `reclaimed` / `terminal` 时，在**同一个 runtime 事务**里落库：
   - 占位行条件更新 `WHERE id = ? AND status = 'running' AND run_id = ?` → 修复为与 run 一致的日志状态（`succeeded` → `ok`；`failed` / `cancelled` → `error`；`interrupted` → `interrupted`），补齐 `completed_at` / `duration_ms`，`error` 在中断/回收场景带 `cron_zombie_reclaimed`；
   - `cron_jobs.running_since` 条件清空 `WHERE running_since = <被观察到的值>`。

**幂等与竞争**：

- 重复对账 / 重复 tick 不产生第二条日志、不改已终态 run（`version` 不变）、不重复写事件、不新建 attempt。
- 占位更新带 `status='running'` 守卫、`running_since` 清理带观察值守卫：与正常 `_finish_job` 竞争时不会双重清占位、也不会覆盖已写好的终态。
- 僵尸回收**只清 `running_since`**，不改 `cron_jobs` 的 `status` / `fail_count` / `next_run_at`（不因回收额外 suspend）。
- `interrupted` 在对账语义里计为「已收敛」（不再二次打断）；cron run 没有自动恢复入口 —— 恢复只走显式 `run-once`（新 run、新日志），无隐式 replay。

### 6.3 读取面与只读投影（0.3.1）

**完整链**：一次 cron 执行可以从任务一路还原到运行尝试，四段都有稳定主键：

```
cron_jobs.id
  → cron_run_log（job_id …，一轮一行；run_id 指向 flow.db）
  → agent_runs（run_id，kind='cron'，source_job_id=job_id）
  → agent_attempts（run_id，attempt_no …）
```

**runtime.db 读取面（`cron/storage.py`）**：

- `list_run_records(job_id=None, trigger_kind=None, limit=50)` 返回 `cron_run_log` 行，**稳定包含**
  `run_id` 键：新行指向 `agent_runs.run_id`；0.3.1 之前的旧行保持 `NULL`（原样保留，
  不报错、不伪造）。`trigger_kind` 未知值仍抛 `CronError`。
- `latest_run_records(job_ids=None)` 取每个 job 最新一行（按 `id` 最大；没有记录不凭空造行）。
- `cron_run_log.run_id` 唯一部分索引 `idx_crl_run`（`WHERE run_id IS NOT NULL`）保持：
  同一 `run_id` 不可对应两行，多个 `NULL` 可共存。

**只读投影（`cron/read_view.py`）**：

`list_run_view(job_id=None, trigger_kind=None, limit=50)` / `latest_run_view(job_ids=None)`
在 `cron_run_log` 行上**只增**以下字段（原字段全部保留，`run_id` 原样）：

| 字段 | 含义 |
|---|---|
| `run_state` | `linked`（找到 run）/ `missing`（带 `run_id` 但无对应 run，断链）/ `unavailable`（flow.db 缺失、缺表或不可读）/ `none`（旧行，无 `run_id`） |
| `run_status` | `agent_runs.status`；`missing` / `unavailable` / `none` 时为 `null` |
| `run_error_code` / `run_kind` / `run_trigger_kind` / `run_source_job_id` / `run_owner_profile` | run 找到时的对应字段 |
| `attempt_id` / `attempt_status` | 最新一条 `agent_attempts`（`attempt_no` 最大） |
| `status_source` | `run`（有 run）/ `log`（降级为日志事实） |
| `effective_status` | run 在时取 `run_status`（**run 是权威**），否则取日志 `status` |

- **读侧不扩权**：投影只读**已存在**的 flow.db（SQLite `mode=ro`，不建库、不 DDL、不迁移、
  不改状态），只服务本地 CLI / 诊断。**不修改** `GET /v1/agent-runs*` 的 owner 隔离：
  cron run 的 `owner_uid='cron:<job_id>'` 是服务主体，普通用户列表 / 详情看不到；
  需要跳 API 时由有权限的读面用日志 / 投影返回的 `run_id` 查询。**不新增 API 端点**。
- **降级不报错**：flow.db 缺失 / 缺 `agent_runs` 表 / 不可读 ⇒ `run_state='unavailable'`、
  `status_source='log'`（日志侧事实照常可读）；`run_id` 有值但 run 不存在 ⇒
  `run_state='missing'`（不伪造 run）；旧行无 `run_id` ⇒ `run_state='none'`。
- **日志与 run 不一致**：两侧原值都保留，`effective_status` 取 run（`status_source='run'`）；
  僵尸对账也会把占位日志修复为与 run 一致（§6.2）。

**人类可读输出（旧字段不删、语义不变，`run_id` 为增量）**：

- 执行留痕一行（`scheduler.format_run_trace`）：追加 `run_id=<run_id>`；跳过回合 / 无 run 的
  旧路径记 `run_id=-`。
- `cron runs [job_id] [--trigger-kind scheduled|manual] [--limit N]`：列出轮次（只读投影），
  每行含 `status=`（日志）、`run_id=`、`run_state=`、`run_status=`、`attempt=`。
- `cron show <job_id>`：在任务字段之后追加最新一轮的 `last_run_id` / `last_run_status` /
  `last_run_attempt`（旧行 `last_run_id` 留空）。
- `cron list`：每行追加 `run_id=<最新 run_id 或 ->`（无记录为 `-`）。
- `cron run-once`：返回结果追加 `run_id` 字段（结果字典其余字段不变）。
- 智能体工具 `cron`（`tools/cron_tool.py`）：`list` 每条任务追加 `latest_run_id`（无轮次为
  `null`）；`show` 在最新一轮存在时追加 `latest_run`（`run_id` / `run_state` /
  `run_status` / `effective_status` / `attempt_status` / `trigger_kind` / `started_at`），
  旧字段全部保留。

**错误码与失败语义汇总**（稳定错误码，只增不改）：

| 错误码 | 阶段 / 触发 | 任务是否执行 | 日志 / 占位 | run 终态 |
|---|---|---|---|---|
| `cron_run_create_failed` | 建 run 失败（含 owner 缺失 / flow.db 不可用） | 否（fail closed） | error 日志，`run_id` 空 | 无 run |
| `cron_run_claim_failed` | claim run 失败 | 否 | error 日志（回填 `run_id`） | `cancelled`（不留 queued） |
| `cron_run_log_failed` | 日志占位 / 更新写入失败 | 否（setup 阶段） | 尝试写 error 日志；写不进则保留占位待对账 | 取消刚建的 run / 已终态则保留占位 |
| `cron_run_finish_failed` | run 终态写入失败 | 已执行 | 占位保持 `running`、`running_since` 不清 | `running`（由对账收敛） |
| `cron_timeout` | 执行超时 | 已执行 | error 日志 | `failed` |
| `cron_execution_failed` | 执行体失败 / 意外异常 | 已执行 | error 日志（保留原始状态） | `failed` |
| `cron_waiting_unsupported` | 执行体返回 `waiting` | 已执行 | 日志保留 `waiting` | `failed`（不自动 resume） |
| `cron_lease_lost` | 心跳 `stale_attempt` | 已执行（本地取消） | error 日志 | 不写终态（惰性过期已 `interrupted` / attempt `stale`） |
| `cron_interrupted` / `cron_zombie_reclaimed` | 进程中断 / 僵尸占位对账 | 不重放 | 占位修复为 `interrupted`（带 `cron_zombie_reclaimed`） | `interrupted`，attempt `stale` |

---

### 6.4 归属化投递凭据（owner-scoped delivery credentials）

投递目标按**归属**解析（`owner_home_target(owner)` → 归属 profile 的 `home_channel`），出站凭据也必须是**归属 profile 的 bot**：`FeishuTransport.for_owner(owner)` 从归属 profile 的 env 文件（systemd 顺序 `shared.env` → `profile.env`）经 `feishu_credentials.resolve_owner_credentials(owner)` 解析（声明键名 `deployment.feishu.app_id_env/app_secret_env` → per-profile JSON → 全局 JSON），随每次出站传给 `feishu.send_*` —— **卡片（富形态）与降级文本两条路径都覆盖**，且**不改进程级 `os.environ`**（同进程并发投递不会串 bot；`owner_env_scope` 只包执行体，投递在 scope 之外）。

- 归属 profile 没有凭据 ⇒ 明确失败（`投递通道不可用 · transport unavailable: 未找到飞书凭据…`），**不回退**到执行进程的 bot（不会再出现「用错 bot 发到别人的会话」的 400）。
- 归属为空 / 通道不支持 `for_owner`（自定义替身通道）⇒ 行为与历史一致（进程环境）。
- `tools/send_message` 的 cron-origin 主频道解析改走 `paths.get_profile_config_path`（`$SHEPHERD_HOME`），不再用 `~/.shepherd` —— `owner_env_scope` 里 `HOME` 已切到归属 home，`expanduser` 会读不到 `profile.yaml`（同 #303 根因）。

## 七、任务生命周期

| 状态 | 含义 |
|---|---|
| **active** | 正常等待下次触发 |
| **running** | 正在执行 |
| **active**（回到） | 执行结束，回到等待（正常循环） |
| **suspended** | 自动暂停（例如连续失败） |
| **disabled** | 手动禁用 |

**控制态与运行态必须分离**：`active`/`suspended`/`disabled` 是**控制态**（这条任务是否应当被调度），`running` 是**运行态**（此刻是否有实例正在执行）。两者混用同一个字段会产生一类严重缺陷——进程在执行中被终止时，状态永久停在"运行中"，而调度查询只挑"等待中"的任务，于是**这条任务永久静默死亡**，且没有任何告警。

因此运行态应单独记录（如 `running_since`），并在调度周期中清理超时的僵尸占位。

**为什么需要「自动暂停」**：持续失败的任务如果每个周期都重试，会持续消耗资源、刷满日志，而且"每次都失败"这件事会被淹没在噪声里。自动暂停把失败**变成一个可见状态**——需要人（或上层策略）看一眼再恢复，而不是无声地反复失败。

---

## 八、父子委派

父智能体可以把子任务**同步委派**给另一个智能体，并等待结果：

- 参数：标题、承接者、任务正文、父任务 ID、超时
- 默认轮询间隔 5 秒；默认超时 1 小时
- 委派产生的任务进入**看板**——与协作系统是同一数据面，不是另起一套

**为什么提供「同步」委派**：调用方常常需要结果才能继续（例如"先出设计，再按设计实现"）。同步让这种依赖在代码里直接表达，不必自己写轮询。

**代价与边界**：同步期间调用方被占用，所以**超时是必需参数**（默认 1 小时兜底）。长时、无严格先后依赖的协作走**看板任务**（异步），而不是同步委派。

---

## 九、任务的定义与操作

一条任务至少需要声明：

- 名称、调度表达式
- **归属智能体**（见 §三）
- 执行体（三种参与程度之一；智能体参与时还需声明接管环节与交接物）
- 载体（是否需要 Story、引用哪个流程与技能集）
- 结果投递目标
- 运行约束（最大执行次数、单次超时）

任务的创建与管理应当同时提供两条通道：

- **命令行**——供人与脚本使用（创建、列出、启用、停用、移除、立即执行一次）
- **智能体工具**——供智能体自己登记周期工作

**当前实现状态**（按代码现状核实，逐条可指认）：

- **命令行通道** ✅ 已实现——`src/shepherd/cli.py` 的 `cron` 子命令（`list` / `show` / `runs` / `create` / `update` / `enable` / `disable` / `remove` / `renew` / `revoke` / `grants` / `run-once` / `audit` / `wakes` / `stories`）；其中 `runs` 是 `cron_run_log` 的只读投影（见 §6.3）
- **智能体工具通道** ✅ 已实现——`src/shepherd/tools/cron_tool.py`（工具名 `cron`），在 `src/shepherd/core/loop.py` 的 `_build_registry()` 中登记，所有 profile 的主 agent 可见

上列边界**在工具层强制**，不依赖调用方自觉（工具与后门拦截必须同时存在——只加工具不堵后门，这条通道就只是「建议性」的）：

- **归属自锁**——`owner` 默认恒为调用者（`security/roles.py` 的 `current_profile_id()`），杜绝代他人登记；**唯一例外**是显式 `owner` 且 `owner != 调用者`（#173）——此时先经人类审批（P0，`cron.create.cross_owner`），批准后才由调度层放行并记审计（见 §3.3）
- **执行体白名单**——`FORBIDDEN_JOB_TYPES` 禁 `backup` / `cleanup` / `curator` 等会删数据的维护类
- **上限强制**——`max_runs` 必填且 ≤ `tools.cron.max_runs_limit`（默认 60，可配置 1..10000）、`timeout_seconds` ≤ 1800；可选的时间上限 `until` 见 §9.1
- **投递目标**——复用既有闸门（`cron/delivery.py` 的 `validate_delivery_target`），不在工具层另造一套
- **递归防护**——定时执行上下文内（`cron/executor.py` 的 `CRON_CONTEXT_ENV` 非空）不得再登记任务
- **表达式校验**——复用 `cron/scheduler.py` 的 `validate_schedule`，解析失败明确报错、不落库
- **移除需审批**——`remove` 经审批引擎发卡，拒绝 / 超时 fail-closed 不删
- **跨归属登记需审批**——`create` 带 `owner != 调用者` 时先发人类审批卡（`action='cron.create.cross_owner'`，P0），拒绝 / 超时 fail-closed 不落库；批准后 `created_by=agent:<caller>` + `owner=<他人>` 才被调度层接受，审批单 id 记入 cron 变更审计（一次性消费）
- **CLI 绕过后门已堵**——`terminal` 直调 `shepherd cron create/update/remove/renew/revoke/run-once/delivery-retry/delivery-reconcile/template adopt` 由 `src/shepherd/security/self_guard.py` 同步拦截（只读的 `list` / `show` / `audit` / `wakes` / `stories` 与只写提案的 `template export` / `preview` / `proposals` / `distribute` 放行；见 §10.8）

**智能体侧的权限边界**（重要）：智能体创建任务等于获得**持续执行权**——一次性动作变成会重复发生的动作。因此：

- 必须设置上限（最大执行次数、单次超时）
- **归属智能体只能是创建者自己**（不得代他人登记，见 §3.3；经人类审批的跨归属登记是唯一例外，#173）
- 不得创建会删除数据的维护类任务
- 禁止由定时任务生成新的定时任务（递归）
- 结果投递目标受约束，避免把内容投递到无权限的会话

创建时必须校验调度表达式，解析失败要明确报错，不得静默入库。

### 9.1 执行额度与续期（human-approved · #120）

**问题**：60 次额度对每天一次的任务够用两个月，对每十分钟一次的任务只够十小时。运营需要
「可预测地继续已批准的工作，**不重建任务**」。

**不变式**：

1. **bounded 是默认**——智能体创建任务必须显式给出 `max_runs`（≤ `tools.cron.max_runs_limit`，默认 60）。
   既有 bounded 任务保留其上限。可再叠加一个时间上限 `until`（见本节的「时间维度」）。
2. **额度变更必须人类批准**——续期（追加 `max_runs`）或改持久排班（`max_runs = NULL`）走既有审批引擎
   （`action='cron.renew'`，P0 发卡等待；拒绝 / 超时 fail-closed）。批准记录 = `cron_grants` 一行：
   审批 ID / 审批人 / 理由 / review 日期 / 撤销，一样不少。续期种类 `kind`：`extend`（追加次数）/
   `persistent`（持久排班）/ `until`（推后时间上限，见 cron-time-bounds.md §5.2）。
3. **幂等**——`UNIQUE(job_id, request_id)`：同一 `request_id` 重试只落一行、只应用一次；
   续期不动 `job_id` / `run_count` / 运行历史 / 审批轨迹。
4. **拒绝自续期**——由定时任务唤起的智能体运行（`SHEPHERD_CRON_CONTEXT` 非空）不得 `renew`；
   智能体 `update` 只能**下调** `max_runs`（提高被拒）；`terminal` 直调
   `shepherd cron renew/revoke` 由 SelfGuard 拦截。人是唯一批准方（CLI `cron renew` 即批准，记录 `cli:<user>`）。

**数据**（runtime.db）：

- `cron_jobs.base_max_runs`——创建时的 bounded 上限（撤销时据此重算）
- `cron_jobs.stop_reason`——停止原因：`max_runs_exhausted` / `grant_revoked` / `expired`
- `cron_jobs.exhaustion_notified_at`——耗尽前提醒已发（只提醒一次）
- `cron_grants`——批准记录（`request_id` / `kind` / `approval_id` / `approved_by` / `review_at` /
  `status` / `revoked_at` / `revoke_reason` …）；状态机 `pending → active → revoked`，
  或 `pending → denied / timeout`

**可见性**：`cron show` / `cron list`（工具与 CLI）返回 `runs_remaining` / `estimated_exhaustion_at`
与 `until` / `estimated_stop_at` / `stop_basis`（两个上限里先到的是哪个：`runs` / `until`）；
`stop_reason` 说明为什么停。`show` 附带审批轨迹 `grants`（`kind=until` 的行显示 `prev_until` / `new_until`）。

**通知**（`cron/delivery.py`，走既有统一交付入口 `_hub_deliver`）：

- 剩余 ≤ `EXHAUSTION_WARN_RUNS`(5) 且仍有剩余 ⇒ 通知 owner **一次**（`final_status=blocked`，请求输入：要不要续期）
- 用尽 ⇒ 任务 `disabled` + `stop_reason=max_runs_exhausted` ⇒ 通知 owner 说明**为什么停**（`final_status=cancelled`）

**撤销**：`shepherd cron revoke <grant_id> --reason …`——`active` 的批准才可撤销；撤销后按剩余生效批准
重算上限（`base_max_runs + Σactive extend` / 有 active persistent ⇒ 无上限；时间侧同构：
`until = max(base_until, active until 批准)`）；若 `run_count` 已达重算后的上限 ⇒ `disabled` +
`stop_reason=grant_revoked`，或时间被拉回过去 ⇒ `disabled` + `stop_reason=expired`。
撤销不撤回已发生的执行（累计计数保留）。

**代码位置**：`src/shepherd/cron/limits.py`（额度/批准记录/状态机）、`cron/time_bounds.py`
（`until` 归一化与到期谓词，唯一判定点）、`cron/storage.py`
（schema 自愈 + `cron_grants`）、`cron/scheduler.py`（`_expire_jobs` 到期扫除、`_finish_job`
的 stop_reason 与通知）、`cron/delivery.py`（`build_exhausting_notice` / `build_exhausted_notice` /
`build_expired_notice`）、`tools/cron_tool.py`（`renew` 动作 · 边界 8）、`cli.py`
（`cron renew|revoke|grants`、`--until` / `--clear-until`）、
`migrations-runtime/036_cron_execution_limits.sql` + `migrations-runtime/038_cron_time_bounds.sql`。

**时间维度与上限阈值（0.8.2 · #521 已落地 M1–M3）**：本节原先只有「次数」一个维度，且 Agent 侧阈值是
模块常量。现已加入任务级时间上限 `until`（到期 `stop_reason='expired'`）、与次数的「先到先停」
（`estimated_stop_at` / `stop_basis`）、`renew kind=until`（P0 人类批准推后日期）与可配置键
`tools.cron.max_runs_limit`（默认 60）。完整设计见 [cron-time-bounds.md](cron-time-bounds.md)。

### 9.2 预检、dry_run 与受控 run-once（0.10.0 · #121）

**问题**：任务登记完之后，智能体与人都缺一个「不产生副作用地先问一句」的通道。缺的技能、不存在的
命令、解析不了的表达式、没配的 `home_channel`、未授权的投递目标，都要等到某个深夜的调度里静默失败
才发现；而「现在立刻跑一次看看」只能走命令行 `shepherd cron run-once`，既无审批也不幂等，还会
**扣掉调度额度**（把任务跑成 `disabled`）。

**设计（D1 定稿）**：

1. **`cron/preflight.py::validate_job()` 是唯一预检源** —— `validate` / `dry_run` / `run_once`
   三条路径共用同一份判定与同一组稳定错误码（见下）。**只读**：不写任何库、不弹审批、不跑子进程、
   不加载模型、不发送消息。**不回显凭据**：只给存在性 / 解析结果（布尔、名字、解析出的目标），
   所有 message 过 `redact_secrets()`，并把归属 `profile.env` 里的**凭据值**做字面替换
   （返回 JSON 不含 profile.env 的任何值）。
   - blocking（`ok=False`）：`owner_missing` / `owner_not_found` / `home_missing` /
     `schedule_invalid` / `job_type_invalid` / `participation_invalid` / `command_missing` /
     `prompt_missing` / `agent_segment_missing` / `handoff_format_missing` / `skill_not_found` /
     `command_not_found` / `delivery_target_unresolved` / `delivery_target_not_allowed` /
     `max_runs_invalid` / `timeout_invalid` / `until_invalid`（后三者仅草稿）
   - warning（仍 `ok=True`）：`credentials_absent` / `command_not_fully_verified`（含管道 / 重定向 /
     shell 内建 / 变量展开等无法静态证明的语法，**绝不执行**）/ `delivery_disabled`（`reaction=never`）/
     `cron_disabled`（归属 `deployment.cron_enabled=false`）
   - `resolved`：`owner` / `job_type` / `participation` / `skills[{name,found}]` /
     `command{text,executable,verified}` / `delivery_target` / `delivery_target_resolved` /
     `next_runs[3]` / `cron_enabled` / `home_exists` / `credentials_loaded`
2. **`validate`（只读，无审批）** —— `job_id`（本人任务）或 create 同名草稿字段**二选一**：
   两者都给 ⇒ `job_id_or_draft`；都不给 ⇒ `job_id_required`；非本人 ⇒ `not_owned`。
   自身执行成功但发现错误时仍 `status="ok"` + `valid=false`（错误在 `errors` 里，不伪装成 tool rejection）。
   cron 唤起的运行（`SHEPHERD_CRON_CONTEXT` 非空）**可以**调 `validate` / `dry_run`（只读）。
3. **`dry_run`（只读，无审批）** —— 只接受本人 `job_id`。返回 `dry_run: true` + `plan`
   （schedule 的 `next_runs[3]`、command 静态解析、skills、delivery_target、timeout/max_runs/reaction）
   + **固定非空 `unsupported`**：script 任务 `[{step:"script",reason:"dry_run_static_only"}]`；
   hybrid ⇒ `script` + `agent`；agent ⇒ `agent`。**不跑模型、不跑子进程、不写 `agent_runs`**
   （早先规划里的 `agent_runs.mode='dry_run'` 记录作废：静态计划已经可解释，写运行库反而模糊
   「有无副作用」的边界）。
4. **`run_once`（受控立即执行 · P0 审批）** —— 入口顺序（全过才执行）：
   1. 归属门禁（只能自己的任务）；
   2. **递归门禁**：`SHEPHERD_CRON_CONTEXT` 非空 ⇒ `rejected / recursion_denied`；
   3. `request_id`：可选，空 ⇒ `uuid4().hex`；格式 `[A-Za-z0-9][A-Za-z0-9._-]{7,63}`，
      不合法 ⇒ `invalid_request_id`；内部 flow 键 `tool:<request_id>`（与调度键
      `cron:<job>:<marker>` 不冲突）；
   4. **幂等预查**（只读 `find_run_by_request_id`）：已有同键 run ⇒ 终态回原 `run_id` /
      `run_status` + `deduplicated: true`；非终态 ⇒ `status: "in_progress"` + `deduplicated: true`。
      **不再审批、不再执行**；
   5. **执行前 preflight**（失败 ⇒ `rejected / preflight_failed` + errors/warnings，**不弹卡**）；
   6. **审批**：动作 `cron.run_once`，target `cron job <job_id>`，`risk_level=P0`
      （`tool_policy.approval_level("cron", action="run_once")`）；`_chat_id` / 引擎 / 适配器
      任一缺失 ⇒ `approval_context_unavailable`（fail-closed，不等待）；已有同 action+target 未决 ⇒
      `duplicate_pending`；拒绝 / 超时 ⇒ `run_once_rejected` / `run_once_timeout`（不执行）；
      审批卡只列风险摘要（job / owner / schedule / participation / request_id），**不回显 command / prompt / 凭据**；
   7. **批准后再跑一次 preflight**（防批准窗口期间任务被改坏 ⇒ `preflight_failed`）；
   8. **执行** `scheduler.run_job_once(job_id, request_id="tool:<rid>")`：任务被占用
      （`running_since` 非空）⇒ `rejected / job_running`（不排队、不并发）；
      响应含 `run_id` / `request_id` / `trigger_kind:"manual"` / `quota_effect:"none"` /
      `next_run_at`（未变）/ `approval_id` / `deduplicated:false` / `result` 摘要。
5. **额度语义修正（这是修 bug）** —— `_finish_job(..., track_quota=False)` 用于手动轮：
   `run_count` / `fail_count` / `status` / `next_run_at` / `stop_reason` / `last_result` /
   `last_error` / `exhaustion_notified_at` **全部保持原值**，只把 `running_since=NULL`、
   `updated_at=now` 并写运行日志（占位行由 `running` 更新为终态）。scheduled 路径行为**完全不变**。
   手动轮不投递、不唤醒（既有 `trigger_kind=manual` 语义）。
   连带修正：`per_run` Story 绑定的 `run_marker` 原先靠 `run_count + 1` 保证同秒唯一 ——
   手动轮不再扣 `run_count` ⇒ 序数不再单调，`run_marker` 补一段短随机后缀（同秒两次手动执行也各自唯一）。
6. **推翻「run-once CLI-only」的决定（ADR 级）** —— #九 原先写「No run-once / steps / audit
   actions (CLI-only by design)」。理由变了：`run-once` 是**唯一会触发真实副作用**的缺口 ——
   只给 CLI 等于 agent 要么没有这个能力、要么走 terminal 绕开审批。现在它进了工具通道，并且
   走的是**更严**的路径（P0 人类审批 + preflight + 幂等 + 无额度副作用）。`steps`（静态编排）与
   `audit`（审计读面）仍然 CLI-only。
7. **策略表**（`CRON_TOOL_DEF["policy"]["actions"]`）：`validate` / `dry_run` =
   `RISK_READ_ONLY` + `CLASS_EXECUTE` + 无审批（与 list / show 同档）；`run_once` =
   `RISK_RISKY_WRITE` + `approval: "P0"` + `CLASS_EXECUTE`。`MUTATING_ACTIONS` 只把 `run_once`
   视作写动作。不新增权限档、不新增配置键、不新增迁移、不新增 HTTP API。
8. **SelfGuard 名单（红线）** —— `security/self_guard.py` 的 `_CRON_BYPASS_ACTIONS` 与
   `_CRON_SHAPE_ANYWHERE` 加入 `run-once`，并补齐 #122 的 `delivery-retry` /
   `delivery-reconcile`（都会触发真实副作用）。只拦 agent 进程的 terminal 调用，人类本地 CLI 不受影响；
   只读子命令（`list` / `show` / `audit` / `wakes` / `stories`）与叙述形态（`grep "shepherd cron run-once"`
   这类）不误伤。

**代码位置**：`src/shepherd/cron/preflight.py`（唯一预检源）、`src/shepherd/cron/scheduler.py`
（`run_job_once(request_id=…)` / `_execute_round(request_id=…)` / `_finish_job(track_quota=…)` /
`_release_claim` / `_dedup_run_result` / `CronJobRunningError`）、
`src/shepherd/cron/agent_run_link.py`（`create_run(request_id=…)` 回 `created`、
`find_run_by_request_id` 只读预查）、`src/shepherd/tools/cron_tool.py`（`validate` / `dry_run` /
`run_once` 三动作 + policy + schema）、`src/shepherd/security/self_guard.py`（旁路名单）、
`src/shepherd/approval/adapters.py`（`cron.run_once` 人话标签）、`locales/{zh,en}.yaml`。

**验证**：`tests/test_cron_preflight.py`（preflight 单测 + validate / dry_run / run_once 工具路径 +
调度器手动轮 + SelfGuard 名单），外加既有 `tests/test_cron_*.py` 不回归。

---

## 十、结果交付与智能体反应

任务跑完之后，结果去向哪里、以什么形态呈现、要不要触发进一步动作——这三件事需要分开设计。混在一起会导致两类问题：所有结果都涌向人（噪声），或失败静默消失（无人知晓）。

### 10.1 投递目标

结果投递目标在任务定义时声明，三种形态：

- **origin** —— 创建这条任务时所在的会话
- **home channel** —— 归属智能体的主频道（默认）
- **显式指定** —— 特定会话或平台目标

投递目标需要受权限约束：不得把内容投递到归属智能体无权访问的会话。

### 10.2 结果形态：按平台适配，失败时降级

同一条结果，在不同平台上能呈现的丰富程度不同。应当**按平台做默认适配**，并在能力不足时**降级而非失败**：

- **富形态**（平台增强消息，如飞书卡片）—— 结构化字段、状态标识、可点击
- **降级形态**（Markdown 文本）—— 通用可读，信息不丢

**降级触发条件**：

- 平台不支持富形态
- **权限不足**（缺卡片发送权限、缺应用权限等）
- 富形态发送失败

**降级不得静默**：降级原因必须记录，否则"为什么这条是纯文本"会成为无解的疑问。这与[回执与状态](ack-and-status.md)中"能力协商 + 降级"是同一模式——**优先用最好的形态，能力不足时退到通用形态，且留下痕迹**。

### 10.3 智能体要不要对结果做出反应

这是本节的核心问题。

**默认：不反应。** 执行体的隔离（见 §四）意味着任务的执行过程与对话上下文是分开的；结果默认进入运行日志（`cron_run_log`），不注入任何对话上下文。这与"执行隔离"是同一件事的两面——既然执行不复用会话，结果自然也不应无条件涌入会话。

**但这会留下一个真实缺口**：只隔离不反应会导致**失败静默**。纯脚本任务尤其明显——执行体没有智能体，脚本失败了没有任何人会知道，除非有人主动去翻日志。

因此需要一条**受控的反应通道**：

**触发条件**（按结果类型）：

- **正常完成** —— 默认不唤醒（大多数情况）
- **非正常结束** —— 失败、超时、被跳过、部分完成 → **唤醒归属智能体**

**唤醒方式**：把结果作为一条消息投递给**归属智能体**。它按常规流程处理这条消息——就像收到一条普通消息那样。意义在于：结果落在**有完整能力、有记忆、有判断力**的智能体手上，而不是落在一个"只为执行这次任务而生"的临时实例手上。

> **与 §4.4 的区别**：这里投递的是**结果**（一条消息），不是把**执行**放进既有会话。执行仍然隔离——隔离保证环境可复现，投递保证判断被唤起。

**双向开关**：任务可声明反应策略（`always` / `on_failure` / `never`），默认 `on_failure`。既有默认安全网，也允许对特定任务完全静默或完全上报。

### 10.4 双重保险：执行中 + 执行后

有了这条通道，同一条任务就有了**两层判断**：

1. **执行过程中的判断** —— 由 Story 承载的阶段、前因、既往结论提供依据（见 §2.3）
2. **执行结束后的判断** —— 由**归属智能体**（这条任务的主人）以它的视角复核结果

两层解决的不是同一个问题：

- 执行中的判断，解决"**这一次执行**遇到意外怎么办"
- 执行后的判断，解决"**这件事整体**是否需要调整"——脚本的缺陷、任务定义的错误、依赖的外部系统变更、路径需要重新规划

对纯脚本任务，第二层尤其关键，因为第一层根本不存在。

### 10.5 处理边界：简单明确的自己处理，不打扰人

收到非正常结果后，归属智能体的处理应当分级：

- **可自行修复的**（脚本报错、参数错误、临时性外部故障）→ 自主改进并发起再次尝试，**不打扰人**
- **需要判断或授权的**（目标变更、权限问题、策略冲突）→ 升级给人
- **反复失败后** → 见 §十一

判据是：**这件事的解决需不需要人的决策？**不需要就自己做完，需要就明确地找人——而不是把每一条能自动处理的失败都推给人。

### 10.6 三阶段状态模型：执行 / 产物 / 投递（0.10.0 · #122）

**问题**：旧模型只有一张 `cron_run_log` —— `status=ok` 既当「执行结果」又当「可以交付」的依据。于是「执行成功但通知没发出去」时唯一的补救是**重跑整个任务**（副作用重复、额度白烧），而首投失败后的重发又被 `flow.delivery` 的幂等键当成 duplicate 跳过。

**结论**：**执行成功、产物已验证、通知已送达是三个独立事实**，各有一份独立记录，互不改写。

- **执行**：`agent_runs.status`（flow.db）/ `cron_run_log.status` —— 既有 S3-b 生命周期，本机制**不改写它**
- **产物**：`cron_run_log.artifact_status` + `cron_run_artifacts`（runtime.db · 迁移 040）
- **投递**：`cron_run_log.delivery_status` + `cron_delivery_attempts`（runtime.db · 迁移 040）

**唯一锚点仍是 `run_id`**：`agent_runs.run_id`（flow.db）↔ `cron_run_log.run_id`（runtime.db）已 1:1 关联（迁移 035），#122 不再造第二套 run id，也不新增 flow.db 迁移。

#### 10.6.1 数据字典

`cron_run_log`（增量列，旧行**不** backfill）：

- `owner TEXT` —— 本轮归属**快照**（写 `job.owner`）。旧行为 NULL ⇒ 读侧回退 `cron_jobs.owner`（owner-scoped 历史用它过滤）。
- `outcome_version INTEGER NOT NULL DEFAULT 0` —— `0` = 旧行 / 无三阶段语义，`1` = 新写路径写入。
- `artifact_status TEXT NOT NULL DEFAULT 'not_applicable'` —— `not_applicable / pending / verified / failed`。
- `artifact_verified_at TEXT`
- `delivery_status TEXT NOT NULL DEFAULT 'not_applicable'` —— `not_applicable / pending / provider_accepted / confirmed / unknown / failed / partial`。
- `delivery_error_code TEXT`、`delivery_error_summary TEXT`（脱敏、≤300 字符）、`delivery_updated_at TEXT`。

`cron_run_artifacts`（一行对一个 run，**首次落库后不覆盖**）：`run_id` 主键、`job_id`、`owner`、`status`（`pending / verified / failed`）、`kind`（`inline / file / none`）、`ref`（inline 文本或文件路径）、`digest`（sha256：inline = canonical JSON 快照，file = 文件内容）、`size_bytes`、`snapshot_json`（冻结的渲染快照，≤64 KiB）、`verified_at`、`error_code`、`error_summary`、`created_at`。

`cron_delivery_attempts`（每目标每次发送一行，**不覆盖旧行**，除对账字段）：`id` 自增、`job_id`、`run_id`、`owner`、`target`、`channel`、`dedupe_key`（`cron-delivery:<run_id>:<target>`，重试**复用同一键**）、`attempt_no`（1 起，`UNIQUE(run_id, target, attempt_no)`）、`status`（`pending / provider_accepted / confirmed / unknown / failed`）、`provider_message_id`、`error_code`、`error_summary`、`reconcile_outcome`（`delivered / not_delivered / unknown`，NULL = 未对账）、`reconcile_note`、`reconciled_by`、`reconciled_at`、`created_at`、`accepted_at`、`confirmed_at`、`updated_at`。

索引与约束：`idx_crl_owner_id(owner, id)`；`idx_cda_run(run_id, target, attempt_no)`、`idx_cda_job(job_id, id)`；**部分唯一索引** `idx_cda_active_dedupe(dedupe_key) WHERE status IN ('pending','provider_accepted','confirmed')` —— 同一 `dedupe_key` 同时最多一个活跃 / 已接受 attempt，并发双发被数据库约束挡住。

`cron_wake_inbox` 增 `run_id TEXT` 可空列：新写入带 run_id，历史行 NULL（不伪造对应关系）。

#### 10.6.2 产物校验

生成时机：`_execute_round` 拿到 `result` / `run_id` 之后、`_finish_job` 写执行终态**之前**或同一段收尾流程内（`cron/run_outcomes.py::freeze_artifact`）。

- `not_applicable`：本轮不需要交付（`reaction=never`、手工执行 `trigger_kind=manual`、或正常完成且 `reaction=on_failure`）。**不要**把「没产物」一律判 failed。
- `verified`：`agent` ⇒ `response` 非空；`script` ⇒ `stdout` 非空且退出码 0；`hybrid` ⇒ `handoff` 文件存在、可读、`size_bytes > 0` 并记文件 sha256；inline 结果 ⇒ canonical JSON 快照 + digest 落库。
- `failed`：应交付但产物缺失 / 空 / 不可读 / digest 不匹配 / 落库失败。稳定短码：`artifact_missing`、`artifact_empty`、`artifact_unreadable`、`artifact_digest_mismatch`、`artifact_persist_failed`。
- `failed` 时**不建 attempt**；run 级 `delivery_status='failed'` + `delivery_error_code='artifact_unverified'`。**执行状态不被改写**（`status=ok` 可以伴随产物失败）。
- `verified` 后产物不可变；`retry_delivery` 前重新核对 file 类产物的 digest / 可读性，不一致 ⇒ 拒绝并标 `artifact_digest_mismatch`（**不覆盖旧产物**）。

`snapshot_json` 冻结「交付渲染所需」的输入：`_result_body` 会渲染的 `result` 字段（status / reason / stdout / response / handoff / story* / path …）、`job` 渲染字段（id / name / owner / participation / agent_segment / reaction）与 `run_marker`。不存凭据、不存完整会话、不存大文件正文；文本字段按展示上限（1500 字符）截断，总量再受 64 KiB 约束；`digest` 对 canonical JSON（`sort_keys=True, ensure_ascii=False`）计算。重试时**从快照重渲染正文**，与首投逐字一致。

#### 10.6.3 交付确认口径（一 attempt 一终态）

1. `dedupe_key = cron-delivery:<run_id>:<target>`（目标解析一次；无目标 ⇒ run 级 `failed` + `delivery_target_unavailable`，不建 attempt）。
2. `BEGIN IMMEDIATE` 短事务：确认没有活跃 attempt（唯一索引兜底）→ 取 `attempt_no = max+1` → 插入 `pending`。**网络调用期间不持 DB 事务**。
3. 调既有交付通道（`flow.delivery` + `ChannelDelivery`，归属化凭据不变）。稳定 `dedupe_key` 作为幂等键透传：通道签名接受 `idempotency_key` 就透传（平台 uuid / client_token）；不接受则把能力记在 `DeliveryResult.fields["idempotency"] = "local_only"`，只依赖本地 attempt 闸门。`delivery_log` 的幂等键加 `dedup_suffix = a<attempt_no>`，让同一次 run 的重试各自留痕（否则首投那条会把重试永久判成 duplicate）。
4. 唯一终态：
   - `confirmed` —— 仅当通道**声明并返回**回执能力（`supports_receipt`）。**飞书普通消息与卡片都没有回执 ⇒ 永远不能写 confirmed**
   - `provider_accepted` —— 平台 API 明确接受并返回 `message_id`（写 `provider_message_id`）。**这是飞书可确认的上限，不宣称「已送达」**
   - `failed` —— 确定的未发出 / 被拒（目标非法、凭据缺失、allowlist 拒绝、可判定的 4xx）
   - `unknown` —— 请求已发出后结果不可判定（超时、响应前断开、5xx、进程崩溃后读到超时的 `pending`）。**宁可 unknown，不冒充 failed**
5. 同一事务更新 attempt 终态 + run 级汇总 + `delivery_updated_at`；旧 attempt 不改（对账字段除外）。
6. `pending` 超过租约（`PENDING_LEASE_SECONDS = 300`）⇒ 读侧按 `unknown` 处理，**不自动重发**。
7. 单 run 每目标最多 5 次 attempt（常量 `MAX_ATTEMPTS_PER_TARGET`，不新增配置键），超限 `delivery_retry_limit`。

run 级 `delivery_status` 汇总（按所有 target 的最新 attempt）：无 attempt ⇒ `not_applicable`；任意 `pending` ⇒ `pending`；全部 `confirmed` ⇒ `confirmed`；全部 `confirmed` + `provider_accepted` ⇒ `provider_accepted`；只有 `unknown`（无成功无 failed）⇒ `unknown`；`failed` 且无其他成功 ⇒ `failed`；混合成功与失败 / 未知 ⇒ `partial`；`failed` 与 `unknown` 并存且无成功 ⇒ `failed`。

对账结论对汇总的折算（读侧口径，**不改写 attempt 行**）：`unknown` + `reconcile_outcome='not_delivered'` 视作 `failed`（已知没送到 ⇒ 可重试）；`unknown` + `'delivered'` 视作 `provider_accepted`（仍**不写** `confirmed` —— 平台确认才叫 confirmed）。

#### 10.6.4 对账与只重试交付

- 对账：`cron/run_outcomes.py::reconcile_attempt(attempt_id, outcome, note, actor)`；CLI `shepherd cron delivery-reconcile <attempt_id> --outcome delivered|not_delivered|unknown [--note …] [--by …]`。仅 `unknown`（含超时 `pending`）可对账，其余 `delivery_not_reconcilable`；写 `reconcile_outcome / reconcile_note / reconciled_by / reconciled_at`，**不把 `unknown` 改写成 `confirmed`**。
- 重试门禁：`provider_accepted` / `confirmed` ⇒ `delivery_already_delivered`；`pending` ⇒ `delivery_in_progress`；`unknown` 未对账（或对账 `unknown`）⇒ `delivery_reconcile_required`；对账 `delivered` ⇒ `delivery_already_delivered`；`failed` 或对账 `not_delivered` 或无 attempt ⇒ 允许新建 attempt（同 `dedupe_key`、`attempt_no+1`）。
- 只重试交付：`cron/delivery.py::retry_delivery(run_id, target="")`；CLI `shepherd cron delivery-retry <run_id> [--target T]`。读 `cron_run_log` + `cron_run_artifacts` → 校验产物 digest → 过门禁 → 新 attempt → 发送 → 落终态 + 汇总。**不调用执行体、不改 `agent_runs`、不改 `run_count` / 额度 / `next_run_at` / job 控制态**。首版**不自动重试**：每次调用只生成一轮新 attempt。
- 显式 `--target T` 与解析目标不同（**含默认解析为空 —— 无 `home_channel` / 无 `origin`**）⇒ 过归属 allowlist（`validate_delivery_target`），不允许投到归属无权访问的会话；被拒 ⇒ `delivery_target_unavailable`，不建 attempt、不发送；通过后投递目标以该显式 `T` 为准（不被空解析覆盖）。

#### 10.6.5 历史读面（owner-scoped + 游标分页 + 脱敏）

- `cron/read_view.py::list_run_history(owner, job_id=None, before_id=None, limit=20)`：`owner` **必填**；只返回 `cron_run_log.owner = ?` 的轮次，旧行（owner 为 NULL / 空）回退 `cron_jobs.owner`；跨 owner 不返回。游标 `id DESC` + `WHERE id < before_id`，取 `limit+1` 判 `has_more`，返回 `next_before_id`。
- 每行字段：`id`、`run_id`、`job_id`、`job_name`、`owner`、`trigger_kind`、`started_at`、`completed_at`、`duration_ms`、`effective_status`（run 权威；沿用 `run_state` / `status_source`）、`artifact_status`、`artifact_verified_at`、`artifact_digest`、`delivery_status`、`delivery_updated_at`、`delivery_error_code`、`delivery_error_summary`、`legacy`、`delivery_attempts`（摘要列表：`id / attempt_no / target / channel / status / effective_status / provider_message_id / error_code / error_summary / created_at / reconcile_outcome / reconciled_at`）。
- **不返回** `output` 全文、`snapshot_json`、凭据；错误摘要统一 `cron/redact.py::redact_secrets(text, limit=300)`（Bearer / token / secret / key / Authorization / password 模式 → `[redacted]`；绝对 home 路径归一 `~`；截断 ≤300）。
- CLI：`shepherd cron runs [job_id] [--owner X] [--before-id N] [--limit N]`（不传 `--owner` 保持人类全量视图；传则 owner-scoped）；输出含 `artifact=` / `delivery=` / `legacy` 与 attempt 摘要。**不新增 HTTP API**（agent 工具的动作面与审批留给 #121）。
- **legacy 读语义（写死）**：`outcome_version = 0` 的行读出 `legacy=true`，`artifact_status` / `delivery_status` 一律 `not_applicable` —— **绝不**从 `status=ok` 推断「已交付」。迁移前的历史没有产物 / 投递事实，推断等于编造。

#### 10.6.6 写入顺序（与 S3-b 生命周期对齐）

```
_execute_round:
  create_run → claim_run → open_run_log(run_id, owner, outcome_version=1)
  → _run_declared(result)
  → freeze_artifact(runtime tx: cron_run_artifacts + cron_run_log.artifact_status)
  → _finish_job(result)   # agent_runs 终态 + cron_run_log 执行终态；不改写 artifact/delivery
_execute_job:
  deliver_result(job, result, run_id=...)   # artifact 闸门 → attempt 建行 → 发送 → 终态 + 汇总
  → record_wake(..., run_id=...)           # cron_wake_inbox 带 run_id
```

- 不跨网络调用持 runtime 事务；不跨 flow / runtime 两库大事务。
- 执行 / finish 失败语义保持既有 S3-b；产物校验或交付失败**不回写**执行状态。`cron_run_finish_failed` / lease lost 的对账路径不变。
- 不传 `run_id` 的 `deliver_result` 调用保持旧口径（无 attempt，只写 `cron_wake_inbox`）。

#### 10.6.7 边界（明确不做）

- 不自动重试（任何把 `unknown` 当 `failed` 的自动重试都禁止）。
- 不宣称「已送达」：`provider_accepted` 是飞书上限；读面文案不得把 accepted 写成 delivered。
- 不新增 HTTP API、不做 UI、不做清理任务（留待后续）、不泛化为通用事件交付。
- agent 工具的审批化动作留给 #121。

### 10.7 误点策略、重叠、命名资源锁与调度抖动（0.10.0 · #123）

旧实现只有**一种**写法：`next_run_at` 翻过去就补跑一次、占位失败就排到下一个 tick、所有到点任务在同一个 tick 里串行起跑。本节把这三件事拆成**可配置的策略**，并加上**跨任务命名资源锁**与**有界调度抖动** —— 默认值逐项等于旧行为，因此不配置任何新字段的存量任务逐字不变。

#### 10.7.1 策略字段（`cron_jobs`，runtime 迁移 `041_cron_policies_and_locks.sql`，纯增量）

| 列 | 取值 | 默认（= 现状） |
| --- | --- | --- |
| `misfire_policy` | `catch_up_once` / `skip` | `catch_up_once` |
| `max_lateness_seconds` | 正整数 ≤ 2592000（30 天）；`NULL` = 不限 | `NULL` |
| `overlap_policy` | `queue` / `skip` | `queue` |
| `max_jitter_seconds` | `0..300` | `0` |
| `next_run_jitter_seconds` | 本次 `next_run_at` 实际加的抖动秒数（展示 / 审计） | `0` |
| `resource_locks` | JSON 字符串数组（去重、字典序、≤8 个；名字 `^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$`） | `'[]'` |

`cron_run_log` 追加**槽位账**四列（普通轮 = `1 / 0 / NULL / 原槽位`；手动轮 = `0 / 0 / NULL / NULL`）：

- `missed_count` —— 本轮涉及的到期槽位数（含补跑的那一个）
- `skipped_count` —— 被放弃的槽位数（`catch_up_once` 时 = `missed_count - 1`；`misfire_policy=skip` 放弃 / 窗口外时 = `missed_count`；定时轮 `lock_conflict` 时 = 本轮 `missed_count`）
- `skip_reason` —— `misfire_catch_up` / `misfire_skip` / `misfire_window_exceeded` / `overlap_skip` / `lock_conflict`
- `scheduled_for` —— 原定槽位（`cron_jobs.next_run_at` 的旧值）

新表 `cron_resource_locks`：`name` 主键 + `holder`（锁令牌 `lock:<job_id>:<nonce>`）+ `holder_run_id`（拿到 run 后回填）+ `job_id` + `acquired_at` + `expires_at`（epoch 秒，便于原子过期判断）+ `updated_at`；索引 `idx_crlock_holder` / `idx_crlock_expires` / `idx_crlock_job`（索引名避开既有 `idx_crl_job`）。

#### 10.7.2 误点决策（占位**之前**）

`_execute_due_jobs` 对每条到期任务先算 `decide_misfire(job, now, due_at)`（纯函数，不读时钟 / 不碰 DB）：

1. `missed_slots(schedule, due_at, now)` **逐槽回推**到 `≤ now`（**不用除法**：月 / 日 / 5 / 6 段表达式用周期除法会错）；最老槽位就是 `due_at`；超过 `cap=1000` 截断并标 `capped=true`，不无限循环。
2. `lateness = now - due_at`（最早到期槽的年龄）。
3. 判定顺序：`max_lateness_seconds` 非空且 `lateness >` 窗口 ⇒ 跳过（`misfire_window_exceeded`，`skipped_count = missed_count`）；`misfire_policy=skip` **且 `missed_count > 1`** ⇒ 跳过（`misfire_skip`，`skipped_count = missed_count`）；否则**补跑一次**（`misfire_catch_up`，`skipped_count = missed_count - 1`）。**`missed_count=1` 是正常按时到期**（`due_at` 含在计数里）—— 不因 `misfire_policy=skip` 跳过，但仍受 `max_lateness_seconds` 窗口约束；`missed_count<=0` 按普通 exec 处理（`skipped_count=0`）。

跳过不占位、不建 `agent_runs`、不扣额度、不投递 —— 由 `_record_skipped_tick` 单事务完成 **CAS 推进 `next_run_at`（带抖动）+ 插一条聚合 `cron_run_log`**（`status='skipped'`、`run_id=NULL`、`outcome_version=1`、产物 / 投递 `not_applicable`）。CAS 未命中 ⇒ 已被别的实例 / 操作推进，不写重复行。**不动** `status` / `run_count` / `fail_count` / `last_result` / `last_error` / `stop_reason`。一次连续错过 N 个槽位只写 1 行（聚合）。

#### 10.7.3 重叠策略（`_claim_job` 失败时）

- `queue`（默认）：`next_run_at` **不动**，下个 tick 再试 —— 与旧实现逐字一致（只在 trace 里留一行，不写 run log，避免每 tick 刷一条）。
- `skip`：记一条 `overlap_skip`（`missed_count=1 / skipped_count=1`）并推进 `next_run_at`；不建 run、不扣额度。

#### 10.7.4 命名资源锁（`cron/resource_locks.py`）

- **互斥**：`acquire(job_id, names, holder, ttl, now)` 在**单个事务**里按名字**字典序**逐把 `INSERT … ON CONFLICT(name) DO UPDATE … WHERE expires_at <= now`；任一名被活跃持有 ⇒ 抛 `ResourceLockBusy(conflicts=[...])`、**事务回滚（全有或全无）**。排序 + 单事务 ⇒ 不出现交叉半持的死锁与部分持锁。
- **重启安全**：令牌 + `expires_at` 在 DB，**不靠进程内状态**；持有者被 kill -9 后靠 TTL 过期条件回收（`tick()` 每轮 `cleanup(now)`；`_cleanup_zombies` 释放占位后按 `job_id` 条件清该任务遗留的锁，不误删新持有者）。
- **TTL** = `max(120, timeout_seconds + 60)`；执行期间随 run 心跳（默认 30s）`renew`；续到的行数 < 应持数量 ⇒ 按 `lease_lost` 走既有取消 / 对账路径，**绝不无声继续并发**。正常结束 / 异常 / 取消都在 `finally` 释放。
- **获取时机**：占位成功后、`_execute_round` 之前（**先拿锁再建 run**）；建 run 后 `bind_holder(holder, run_id)`。
- 定时轮撞锁 ⇒ 释放占位、记 `lock_conflict`（`missed_count` = 本轮决策的槽位数、`skipped_count` = 同值 —— catch-up 前已错过 N 槽被拒 ⇒ `N / N`；普通轮 `missed_count=1` ⇒ `1 / 1`）并推进；手动 `run_once` 撞锁 ⇒ 释放占位、抛 `CronResourceLockedError`，#121 工具层映射 `rejected / lock_conflict`（带冲突锁名 / 持有 job，不建 run、不执行）。
- 跨主机不支持（沿用单 `runtime.db` 语义）。

#### 10.7.5 有界抖动

`jitter_offset(job_id, base_slot, max_jitter)` = `sha256(f"{job_id}:{base_slot}")` 前 4 字节取模 `max_jitter+1` —— **确定性**、同一 job / 槽位可复算（`show` 可复现）；`max_jitter=0` 时恒为 0。`next_run_with_policy(job, base)` = `compute_next_run` 基准槽 + 偏移 → `(next_run_at, jitter_seconds)`；`create_job` / `update_job` / `_finish_job` / 跳过推进 / `dry_run` 的 `next_runs` **全部走它**（默认 0 与旧值逐字相同）。`next_run_jitter_seconds` 落库可查。

#### 10.7.6 受控并发

- 新配置键 `tools.cron.max_concurrent_runs`：`int`，默认 **1**，范围 **1..16**（越界 / 非法回退 1）；每 tick 现读（`reload: live`）。
- 默认 1 ⇒ 走原串行循环（顺序与错误行为逐字不变）。
- `>1` ⇒ `asyncio.Semaphore(n)` + `asyncio.gather(return_exceptions=True)`：单条异常只记日志并计 skipped，不影响同批其余任务；`executed` 只计非 skipped；`due` 总数不变。并发路径启动一个 tick 级租约保活任务（每 `max(30, lease.ttl_seconds/3)` 调 `lease.acquire()`），失去租约置 `lease_lost` ⇒ 后续任务不再占位、已在跑的收尾；`finally` 取消保活。锁续期（按 holder 令牌）与调度租约（按进程 owner）是两套。
- 不新增进程内等待队列、不实现 `replace` 语义。

#### 10.7.7 配置面与可观测性

- 工具 `cron create` / `update` 与 CLI `shepherd cron create` / `update` 新增 `--misfire-policy` / `--max-lateness-seconds`（0 = 不限）/ `--overlap-policy` / `--max-jitter-seconds` / `--resource-locks`（逗号分隔或 JSON 数组；`update` 未给字段保持原值，`0` / `[]` / 空串清空）。非法值返回稳定拒绝码（`misfire_policy_invalid` / `max_lateness_invalid` / `overlap_policy_invalid` / `max_jitter_invalid` / `resource_locks_invalid`）且不落库。
- `show` / `list` 返回 `effective_policy`（含默认值，永远不是「没配置」）+ `next_run_jitter_seconds`；`show` 另带 `active_locks`（该任务声明的锁名当前被谁持有；只读）。
- `validate` / `dry_run` 共用 `normalize_policy_fields` 校验，返回 `effective_policy`；「next_runs」按抖动计算。
- `cron runs` / `list_run_history` 透出 `missed_count` / `skipped_count` / `skip_reason` / `scheduled_for`；skipped 行 `run_state='none'`、`legacy=false`、产物 / 投递 `not_applicable`。
- `update_job` 对策略字段变更写 `cron_job_audit`（field = 列名，old/new = 规范化值）。
- 新增 locale 文案：`cron.misfire_policy_invalid` / `cron.overlap_policy_invalid` / `cron.max_lateness_invalid` / `cron.max_jitter_invalid` / `cron.resource_locks_invalid` / `cron.run_once_lock_conflict`（中英并轨）。

#### 10.7.8 默认行为回归清单（不配置任何新字段时必须成立）

- `misfire_policy=catch_up_once` + `max_lateness_seconds=NULL` + `overlap_policy=queue` + 抖动 0 + 无锁 + 并发 1 ⇒ 错过的槽位只补跑一次（被跳过的 N-1 个槽位才开始有记录，此前根本没记）、占位失败仍排下个 tick、`next_run_at` 与旧实现逐字相同。
- `run_once` 行为、额度、审批、投递与 #121 / #122 逐条不变。

### 10.8 可移植 cron 模板：导出 / 提案 / 本地接管（0.10.0 · #124）

任务定义要跨安装、跨 profile 搬动时，「把定义抄一遍」会同时带来两类事故：带走本机绑定（归属 / 投递目标 / 运行态），以及把凭据随 `command` / `prompt` 抄出去。本节把**可移植部分**收成一个版本化声明式文件，其余全部留在本地显式选择。

**三条不变式**（实现与测试都以它们为准）：

1. **导出只含可移植字段白名单** —— 归属 / 投递目标 / 运行态 / 审批 / 运行历史**结构上排除**（不是靠过滤）；字符串字段再做敏感扫描，命中即拒绝（不提供覆盖开关）。**导出物视同公开级别**。
2. **提案与任务彻底分表** —— 分发只写提案表，不写任务表、不触发调度；缺依赖时提案保持 `proposed`。
3. **接管只能由本地人类 CLI 显式执行** —— 接管必须显式给本机归属 / 投递目标 / 承接者映射，并走 `scheduler.create_job` 既有闸门；智能体侧工具不暴露本模块任何动作，SelfGuard 拦 `shepherd cron template adopt`。

#### 10.8.1 bundle 文件形态

```json
{
  "format": "cron-template-bundle",
  "schema_version": 1,
  "templates": [
    {"template_id": "nightly-backup", "revision": "…16 hex…", "definition": { … }}
  ]
}
```

- `format` / `schema_version` 逐字匹配，不兼容直接拒（`format_unsupported` / `schema_unsupported`）。
- `template_id`：`^[a-z0-9][a-z0-9._-]{3,63}$`（全局稳定名，不含归属）；导出时缺省由 job id 派生（`job-<job_id>`），可 `--template-id` 覆盖。
- `revision` = `sha256(canonical_json(definition))` 前 16 hex —— **可重算**、确定性（同定义永远同修订号，改任一字段即变）；导入时重算不符 ⇒ `revision_mismatch`。
- `definition` 只允许 `PORTABLE_FIELDS` 白名单：`name` / `schedule` / `job_type` / `participation` / `agent_segment` / `handoff_format` / `prompt` / `command` / `skills` / `flow` / `steps` / `story_binding` / `story_declaration` / `reaction` / `max_runs` / `timeout_seconds` + #123 策略字段（`misfire_policy` / `max_lateness_seconds` / `overlap_policy` / `max_jitter_seconds` / `resource_locks`）。出现白名单外字段（`owner` / `created_by` / `delivery_target` / `origin` / `status` / `next_run_at` / `run_count` / `until` / `attention_required` …）⇒ `non_portable_field`（不静默丢弃：模板文件里残留本机绑定说明它来自别处，必须让人看见）。

#### 10.8.2 导出（`cron template export`）

- 从 `cron_jobs` 读定义 → 只取白名单字段 → 规范化（`resource_locks` 排序去重、`skills` 归一）→ 算修订号。
- **敏感扫描**：`command` / `prompt` / `steps[].body` 逐个过 `cron/redact.py` 的既有凭据模式（同一套与展示面脱敏同源：`has_secret()`）；命中 ⇒ 导出拒绝（exit 2，`sensitive_content_detected` + 字段路径），**不产出文件**，输出**不回显值**。
- 绝对路径（`has_home_path()`）**只提醒不阻断**（`non_portable_path` 警告）——本机脚本路径是可移植性的弱点而非凭据泄漏。
- 只读：导出不写 `cron_jobs` / 审计表。
- 导出物**视同公开**：CLI 写出时返回 `public_export: true` 与 locale 提醒（`cron.template_public_export`）。**不要**把带凭据的命令写进模板 —— 凭据留本机环境（`profile.env`），模板只描述「做什么」。

#### 10.8.3 导入前预览（`cron template preview`，零副作用）

解析 bundle → 校验版本 / 白名单 / 修订号 → 按本机现状解析一切「本地才有的东西」，全部写成稳定错误码（`ok=false`，`errors[]` 带 `code` / `field` / `message`）：

- 文件与模板：`bundle_invalid` / `format_unsupported` / `schema_unsupported` / `template_id_invalid` / `template_required`（多模板未选）/ `template_ambiguous` / `template_not_found` / `duplicate_template` / `revision_mismatch` / `definition_invalid` / `non_portable_field` / `sensitive_content_detected`
- 本机身份：`owner_missing`（没给）/ `owner_invalid`（名字不合法）/ `owner_not_found`（本机无此 profile）/ `delivery_target_required`（**不默认 home**）/ `delivery_target_not_allowed`（复用 `cron/delivery.py` 的既有白名单校验）
- 能力依赖：`skill_missing`（归属 profile 没装该技能）/ `flow_missing` / `story_declaration_invalid` / `step_limit_exceeded` / `step_invalid` / `assignee_unresolved`（步骤承接者在本机不存在且没给 `--map-assignee`）/ `policy_invalid` / `max_runs_invalid` / `timeout_invalid`
- 其余走 `cron/preflight.py` 的 `validate_job`（唯一源，不另造一套：`schedule_invalid` / `command_not_found` …）

预览返回 `resolved`（归属 / 投递目标 / 每个技能是否找到 / 步骤承接者 / `effective_policy` / `next_runs`），**不写任何表**（`cron_jobs` / 提案表 / 接管表 / 审计表行数不变）。

#### 10.8.4 分发（`cron template distribute`）—— 只写提案

- 对每个接收方 owner × 每条待分发模板 `INSERT INTO cron_template_proposals`；**不写 `cron_jobs`、不触发调度、不建 Story**。
- **多模板 bundle 可直接批量分发**：不带 `--template-id` ⇒ 分发 bundle 内**全部**模板（每个接收方各收全部模板，不报 `template_required`）；只有显式 `--template-id` 时才单选那一条（其余模板忽略）。`preview` / `adopt` 仍是一次一条，多模板未选维持 `template_required`。
- 建议同 bundle 重发幂等：`batch_id` 由模板集合（template_id + revision）稳定派生（`batch-…`），表级 `UNIQUE (batch_id, template_id, revision, recipient_owner)` 兜底 ⇒ 重发返回 `existing` 不增行；显式 `--batch-id` 可另起一批。
- 接收方无效（`owner_invalid`）或 bundle 敏感/非法 ⇒ 整批拒绝（`TemplateError`），不写半批。
- 提案字段：`template_id` / `revision` / `definition_json` / `recipient_owner` / `batch_id` / `note` / `proposed_by` / `proposed_at` / `status ∈ proposed|adopted` / `resolved_job_id` / `resolved_at`。
- 缺依赖时提案**保持 `proposed`**：分发不做本机解析（接收方环境未必和分发方一样）；补齐后由接收方自己 `preview` → `adopt`。

#### 10.8.5 本地接管（`cron template adopt`）

- **必须显式**：`--owner`（本机 profile）、`--delivery-target`（不默认 `home`）、步骤承接者不一致时 `--map-assignee OLD=NEW`。**绝不沿用源 owner / 源投递目标**（模板里根本没有这些字段）。
- 闸门复用：预览通过后调 `scheduler.create_job(...)`（既有上限 / 投递校验 / 归属校验 / 审计），**不直写 `cron_jobs`**；`created_by = cli:<user>`（本机人类身份）。
- 落 `cron_template_applications(template_id, revision, owner, job_id, status, applied_by, applied_at, source_batch_id)`，`UNIQUE (template_id, revision, owner)`：
    - 成功 ⇒ `adopted`，记录 `status=active`，并写一条 `cron_job_audit`（`field='template'`，`new_value='<template_id>@<revision>'`，`reason='adopted via cli'`）
    - 同修订重放 ⇒ `already_adopted`（exit 0，不新建；记录与任务状态不符时自愈记 `active`）
    - 记录在、任务已被删 ⇒ `orphaned_application`（记录标 `orphaned`，**不静默重建**）；显式 `--recreate` 才重建并回到 `adopted`
    - 同 `template_id` 新修订、旧任务仍 `active` ⇒ `revision_conflict`（给出 `conflicting_job_id`）；旧任务停用/删除后再 adopt ⇒ 新任务生效，旧记录标 `superseded`（`superseded_by` 指向新记录）
    - 任何校验未过 ⇒ `rejected`（不落接管记录、不建任务）；`create_job` 抛错 ⇒ `create_failed` 且回滚刚插入的 `pending` 记录
- 从提案接管：`cron template adopt --proposal <id>` —— 用提案里的定义走同一套预览 + 接管，成功后提案 `status=adopted`、`resolved_job_id` / `resolved_at` 回填。

#### 10.8.6 边界：人类 CLI / SelfGuard / 智能体工具

- CLI：`shepherd cron template export|preview|adopt|distribute|proposals`（`cli.py::_handle_cron_template`）。退出码：0 成功（含 `already_adopted`）/ 1 未找到（job / proposal / 模板）/ 2 参数非法、校验未过或操作被拒。
- SelfGuard（`src/shepherd/security/self_guard.py`）：`shepherd cron template adopt` 视同 `cron bypass` 拦截（两段式 token 解析，深度 3，覆盖 `python -m shepherd` / `bash -c` / 管道喂 shell / `sudo` 前缀）；**只读动作放行** `export` / `preview` / `proposals`，`distribute` 只写提案不建任务也放行。
- 智能体侧 `tools/cron_tool.py`：`ACTIONS` **不新增**任何模板动作（`export` / `import` / `adopt` / `distribute` 都没有）—— 接管 = 授予持续执行权，只能由人类在本机命令行显式执行。

#### 10.8.7 迁移与自愈

- `src/shepherd/migrations-runtime/042_cron_templates.sql`（`carrier-db: runtime`、`requires-table: cron_jobs`，纯新增表）：`cron_template_proposals` / `cron_template_applications` + 索引 `idx_ctp_owner` / `idx_cta_owner` / `idx_cta_job`。
- `cron/storage.py` 的 `ensure_schema()` 同步建两表（老库首次使用即自愈），与 042 迁移逐列一致（parity 守卫覆盖）。
- 新增 locale 文案：`cron.template_action_missing` / `cron.template_no_proposals` / `cron.template_public_export`（中英并轨）。

#### 10.8.8 默认行为回归清单

- 不导出/不导入/不分发 ⇒ 现有 cron 行为逐字不变；`cron_jobs` / `cron_run_log` / 审计表无新增写入。
- 分发的 bundle 里没有依赖 ⇒ 只有提案行，没有任务行。

---

## 十一、兜底与升级

自主重试必须有上限。没有上限的"自我改进"会变成资源黑洞，而且失败本身会被淹没在反复尝试的噪声里——反而更难被发现。

### 11.1 三层上限

- **单次执行上限** —— 单次执行的超时（见 §九）
- **重试上限** —— 同一任务连续失败达阈值后自动暂停（见 §七），并通知人
- **唤醒频率上限** —— 单位时间内因同一任务唤醒归属智能体的次数上限，防止"失败 → 唤醒 → 重试失败 → 再唤醒"形成高频循环

### 11.2 升级路径

达到上限后不再自主重试，而是**升级给人**：

- 产出一条明确标注"需要人工介入"的消息
- 附失败历史（哪几次、什么原因、尝试过什么）
- 该任务的自主重试通道关闭，直到人处理

**为什么不同时保留自主尝试**：达上限意味着"已知的自主手段都用过了"。继续尝试只会消耗资源、制造噪声，并掩盖"这件事需要人看"这个事实。

### 11.3 变更审计

归属智能体在处理失败时可能会调整任务本身（修改脚本、调整表达式、改配置）。任务定义的变更必须留痕：

- **谁改的**（人 / 智能体）
- **何时、改了什么**
- **为什么改**（关联到哪次失败）

没有变更审计，任务定义会随反复修补逐渐偏离原意，且无人能说清现在的定义为什么长这样。

---

## 十二、关键决策

| 决策 | 理由 |
|---|---|
| 定时与人工消息共享同一条管线 | 下游（载体/结构/能力/记忆）完全一致；独立子系统会让定时任务失去全部上下文 |
| 调度器在网关进程内，不做独立服务 | 任务依赖网关资源；独立进程的协调成本高于收益 |
| **`cron_enabled` 默认开启** | 定时是"智能体自主性"的最小形态——默认关等于默认把框架降级为问答机器人。且默认关造成的是**不可发现的缺失**（用户不知道自己缺这个功能 → 不会去开 → 功能等于不存在），比"可发现的打扰"更难被修复。实证：本项默认关期间，3 条系统任务过期 25 天未运行、`memory.db` 从未备份，无人察觉。**用户若要关闭，显式设 false 即可** |
| 用标准 cron 表达式 | 用户的既有心智模型；无需自造调度语法 |
| 执行体分级，而不是"一律启智能体" | 确定性工作交给脚本更可靠、可复现、成本低 |
| 智能体参与时必须声明接管环节 | 边界不清会导致脚本该做的被智能体做（不可复现）、或该判断的被写死（遇意外即失败） |
| 智能体参与的两种模式用 Story 承载 | 提供阶段感知、意外规避依据、失败可分析性 |
| 纯脚本任务不建 Story | 避免 Story 语义膨胀——Story 应保留给"需要延续"的任务 |
| **所有任务（含纯脚本）必须绑定归属智能体** | 权限、能力、配置、凭据、数据边界都是 per-agent 的；脚本读写外部系统同样需要确定"用谁的身份" |
| **执行时按归属智能体加载环境，而非调度器环境** | 调度器环境与任务执行环境是两回事，混用会导致权限错误且不可预测 |
| **采用隔离执行，不复用对话会话** | 环境基线可复现、不干扰用户对话、权限清晰、失败隔离、审计清晰 |
| **上下文由持久结构（Story/记忆）承载，不靠共享会话** | 上下文与执行实例解耦——这是隔离执行可行的前提 |
| 不采用"投递到既有会话" | 破坏环境一致性、与用户对话争抢轮次、权限边界模糊；收益不抵代价 |
| 多智能体接力复用看板 + 委派 + Story，不新建机制 | 三者已具备，且与协作系统同一数据面 |
| 先支持静态编排（步骤与承接者在定义时确定） | 静态可测、可复现；动态编排依赖判断稳定性，应后置 |
| 控制态与运行态分离存储 | 混用会导致进程异常终止后任务永久静默死亡 |
| 多实例用数据库租约排他 | 多 profile 并存时防止同一任务被重复执行 |
| 区分系统级与用户级任务 | 框架维护与实例自定义的权限、审计要求不同 |
| 任务有 suspended / disabled 两种停用 | 自动暂停（失败）与手动禁用（人为）是不同原因，不能混为一谈 |
| 连续失败 → 自动暂停 | 把失败变成可见状态，避免每周期重试刷满日志 |
| 委派是同步的，且必须带超时 | 依赖关系需要结果才能继续；占用调用方是代价，超时是保护 |
| 委派任务进看板（同一数据面） | 避免"子任务"在协作系统之外形成平行账本 |
| 结果按平台适配形态，能力不足时降级而非失败 | 平台能力不一致；降级保住信息可达性，硬失败会让结果彻底丢失 |
| 降级必须留痕 | 否则"为什么这条是纯文本"会成为无解的疑问 |
| 正常完成默认不唤醒智能体，非正常结束才唤醒 | 全部上报会淹没在成功噪声里；全部静默会让失败无人知晓 |
| 反应通道投递的是结果，而非把执行放进会话 | 执行隔离保证环境可复现，结果投递保证判断被唤起——两者不冲突 |
| 非正常结果先由归属智能体自主处理，需要人的决策时才升级 | 把不确定性在能自行吸收的层级吸收掉，不把可自处理的失败推给人 |
| 自主重试必须有上限（单次/重试次数/唤醒频率） | 无上限的自我改进会变成资源黑洞，且掩盖"这件事需要人看"的事实 |
| 任务定义变更需审计 | 反复修补会让定义偏离原意，且无人能说清现状从何而来 |
| **上限是「次数 + 时间」两个维度，先到先停** | 有的任务寿命天然由日期描述（「做到项目结束」），有的由次数描述；两者并存时由被触达更早的那个决定 `stop_reason`（并列 ⇒ 次数，因为 `until` 含端点），`estimated_stop_at` / `stop_basis` 回答「哪个先到」 |
| **`update` 只收紧，`renew kind=until` 才放宽** | 与 `max_runs` 对称：放宽权限必须人类批准（P0 发卡）；推后日期是绝对值、不累加，重放天然幂等 |
| **模板不收归属 / 投递目标 / 运行态** | 可移植性是定义本身的属性；带上本机绑定就会在异地静默「继承了别人的身份」。结构上排除比事后过滤可靠 |
| **导出物视同公开，命中凭据即拒绝** | 「导出时顺手带上密钥」是最容易发生也最难撤回的泄漏；不提供覆盖开关，避免压力下被绕过 |
| **分发只写提案表，与任务分表** | 提案不执行、不占额度、不受上限约束；分表让「收到别人的建议」和「我名下有这个任务」在数据上就无法混淆 |
| **接管只能本地人类 CLI 显式执行** | 接管 = 授予持续执行权；与 `cron create` 同级敏感，必须带本机身份（归属 / 投递目标）走既有闸门 |

---

## 十三、代码位置

- `src/shepherd/cron/scheduler.py` — 周期任务调度（cron 解析、生命周期、检查间隔、租约）
- `src/shepherd/cron/storage.py` — runtime.db 访问原语与 cron schema 自愈（`list_run_records` / `latest_run_records`，读取结果稳定含 `run_id`）
- `src/shepherd/cron/time_bounds.py` — 时间上限 `until` 的归一化、含端点谓词与到期判定（唯一判定点）
- `src/shepherd/cron/agent_run_link.py` — cron 执行 ↔ `agent_runs` 的桥（flow.db 连接 / `BEGIN IMMEDIATE` 事务 / 稳定错误码；字段映射与状态机在 `flow/agent_run_lifecycle.py`）
- `src/shepherd/cron/read_view.py` — cron 日志只读投影（`cron_run_log` → `agent_runs` / `agent_attempts`；只读 flow.db、不放宽 API 权限，见 §6.3）
- `src/shepherd/cron/run_outcomes.py` — 三阶段状态模型（产物校验/冻结、交付 attempt 状态机、对账、汇总、重试门禁；§10.6）
- `src/shepherd/cron/policy.py` — 调度策略纯函数（误点槽位回推 / 决策、抖动、策略字段校验与生效策略、锁名规范化；§10.7）
- `src/shepherd/cron/resource_locks.py` — 命名资源锁（单事务全有或全无获取、TTL 续期、按 holder 释放、过期回收；§10.7.4）
- `src/shepherd/cron/templates.py` — 可移植 cron 模板（导出白名单 / 修订号 / 敏感扫描 / 零副作用预览 / 分发只写提案 / 接管幂等与孤儿、冲突处理；§10.8）
- `src/shepherd/cron/redact.py` — `redact_secrets()`（历史读面的唯一脱敏出口：凭据模式 + home 路径归一 + 截断 ≤300）；`has_secret()` / `has_home_path()` 供导出侧判定（同源正则）
- `src/shepherd/cron/delegate.py` — 父子同步委派（轮询、超时）
- `src/shepherd/cron/executor.py` — 执行体分级与归属环境加载；**不再自造执行现场**（改为调 `flow/avatar_wake.py` 的 `wake`，跑完 `deliver`）
- `src/shepherd/cron/story_carrier.py` — Story 载体（`singleton` / `per_run` / `window` 绑定模式 + 轮次记录 + `trigger_kind`）
- `src/shepherd/cron/` — 任务定义、归属解析与执行体分发
- `src/shepherd/flow/avatar_wake.py` — **唤醒入口**（具现模块的唯一产生路径：`wake` / `deliver`；现场 id 由此生成，不接受调用方传入）
- `src/shepherd/flow/avatar_wake_tree.py` — **唤醒源树**（深度 / 宽度 / 轮次三个维度的上限；阈值取自 `config_loader` 的 `max_wake_tree_depth` / `max_wake_tree_width` / `max_wake_tree_rounds`，超限明确拒绝且可查）
- `src/shepherd/tools/cron_tool.py` — 智能体侧任务通道（工具名 `cron`，边界在工具内强制；见 §九、§9.2）
- `src/shepherd/cron/preflight.py` — cron 预检的唯一源（`validate` / `dry_run` / `run_once` 共用；稳定错误码 + 不回显凭据；§9.2）
- `src/shepherd/security/self_guard.py` — 拦 `shepherd cron create/update/remove/renew/revoke/run-once/delivery-retry/delivery-reconcile` 与 `cron template adopt` 的 CLI 绕过（保护上一条通道的门禁）
- `src/shepherd/kanban/` — 委派任务落入的协作数据面
- `src/shepherd/gateway/run_feishu.py` — 调度器随网关启动
- `src/shepherd/cli.py` — 任务的命令行操作（含 `cron template export|preview|adopt|distribute|proposals`，人类专用路径）

---

## 十四、验证方式

```bash
# 调度与委派
python3 -m pytest tests/ -k "cron or delegate" -q

# cron 执行 ↔ agent_runs 生命周期
python3 -m pytest tests/test_cron_agent_run_lifecycle.py -q

# 僵尸占位对账（跨库 run 收敛 / flow 不可用 / 断链 / 重复对账幂等）
python3 -m pytest tests/test_cron_zombie_reconcile.py -q

# cron run 读取面与端到端回归（旧行 run_id=NULL / run 权威 / flow 降级 / owner 隔离）
python3 -m pytest tests/test_cron_run_read_surface.py -q

# 时间上限 until（归一化 / 到期扫除 / 先到先停 / renew kind=until / revoke 重算 / 展示面）
python3 -m pytest tests/test_cron_time_bounds.py -q

# 执行额度与续期（#120 不回归）
python3 -m pytest tests/test_cron_execution_limits.py -q

# 预检 / dry_run / 受控 run-once（#121）
python3 -m pytest tests/test_cron_preflight.py -q

# 三阶段状态模型（产物冻结 / attempt 分类 / 对账 / 只重试交付 / 历史读面脱敏 / 迁移 040）
python3 -m pytest tests/test_cron_run_outcomes.py -q

# 调度策略纯函数（#123）
python3 -m pytest tests/test_cron_policy.py -q

# 命名资源锁（#123）
python3 -m pytest tests/test_cron_resource_locks.py -q

# 误点 / 重叠 / 资源锁 / 抖动 / 受控并发（调度器层，#123）
python3 -m pytest tests/test_cron_scheduler_policies.py -q

# 可移植 cron 模板（导出白名单 / 凭据拒绝 / 预览零副作用 / 分发只写提案 / 接管幂等·孤儿·冲突 / 迁移 042 / SelfGuard）
python3 -m pytest tests/test_cron_templates.py -q

# 全量
python3 -m pytest tests/ -q
```

手工路径：

- 登记一个秒级周期任务 → 应按时触发并回到等待态
- 构造一个持续失败的任务 → 应自动暂停而非无限重试
- 发起一次带短超时的委派 → 超时应向调用方返回失败而不是永久挂起
- **并发验证**：同时启动多个网关实例 → 同一任务只应执行一次
- **崩溃恢复**：任务执行中终止进程 → 重启后该任务应仍能被调度（不卡在运行态）
- **执行体分级**：分别登记三种参与程度的任务 → 各自按声明的环节执行，交接物格式正确
- **归属验证**：以智能体 A 登记一条需要外部凭据的任务 → 执行时应使用 A 的环境与凭据（而非调度器的）；以 A 的身份登记"归属 B"的任务 → 应被拒绝
- **隔离验证**：任务执行期间与用户对话同时进行 → 两者互不干扰，任务的环境不包含对话内容
- **多智能体接力**：登记一条"分析 → 写作 → 分发"三步任务 → 三个智能体按依赖顺序执行，产物正确传递
- **结果形态与降级**：在支持富形态的平台上执行 → 应发富形态；构造权限不足的场景 → 应降级为文本形态且记录降级原因
- **反应通道**：正常完成的任务 → 不唤醒归属智能体；构造一次失败 → 归属智能体应被唤醒并收到结果（按常规消息处理）
- **上限与升级**：连续失败达阈值 → 任务自动暂停、停止自主重试、并产出"需要人工介入"的消息（含失败历史）

---

## 十五、已知限制

- **精度受检查间隔约束**：默认 60 秒轮询意味着触发有分钟级抖动，不适合秒级精度需求
- **调度与网关同生命周期**：网关停机期间到期的槽位由 `misfire_policy` 决定 —— 默认 `catch_up_once` + 不限迟到窗口 ⇒ 恢复后的首个 tick **只补跑一次**、其余槽位记 `skipped`（`skip_reason='misfire_catch_up'`）；设了 `max_lateness_seconds` 且迟到超出窗口 ⇒ 一次也不补（`misfire_window_exceeded`）；`misfire_policy=skip` ⇒ 放弃全部错过的槽位（`misfire_skip`；仅当 `missed_count > 1`，`missed_count=1` 是正常到期照常执行）。无论哪种，`next_run_at` 都会被推进到未来，不会每 tick 重复跳过（§10.7）
- **自动暂停需要人来恢复**：设计如此——但如果没有配套的告警，任务可能长期停在 suspended
- **同步委派会占用调用方**：并发委派多个子任务时，调用方的轮次预算会被显著消耗
- **智能体参与引入不确定性**：智能体接管的环节越宽，任务的可复现性越弱。这是"部分脚本 + 部分智能体"存在的理由——把不确定性限制在必要的环节内
- **Story 会随时间增长**：以 Story 承载的长期任务，其上下文长度会累积，需要按阶段或时间做整理，避免每次执行都装载全量
- **动态编排尚未支持**：当前只支持在任务定义时确定步骤与承接者；运行时决定下一步需要额外设计
- **归属变更需人工处理**：智能体停用或迁移时，其名下任务不会自动转移
- **降级会损失交互能力**：降级为文本后，富形态特有的交互（如卡片按钮）无法呈现——需要人点按确认的场景在降级后无法完成，只能退回文字沟通
- **唤醒智能体有成本**：每次唤醒都是一次完整的智能体轮次。非正常结果频繁发生时，即使有频率上限，也会消耗可观的预算——这也是"正常完成默认不唤醒"的原因之一
- **自主修复的效果依赖智能体能力**：归属智能体能否真正修好（而非反复调整表面参数），取决于它对任务的理解与可用工具；因此变更审计是必要的兜底观察面
- **模板不携带凭据与本机环境**：`command` / `prompt` / `steps[].body` 命中凭据形态直接拒绝导出，所以模板只能描述「做什么」；用到的密钥 / 令牌必须在目标机 `profile.env` 里另行配置，否则接管后首次执行才暴露缺失（预览会给 `credentials_absent` 提醒）
- **孤儿接管不自动重建**：接管的记录在、任务已被删时只报 `orphaned_application`，需显式 `--recreate`；这是刻意的——自动重建会让「我删掉的任务」被一次无关的重放悄悄复活
- **分发的提案不做跨机确认**：提案只存在于接收方本机的 `cron_template_proposals` 表，没有已读回执 / 拒绝回传通道；分发方只能看到自己写了哪些行
- **模板接管不跨实例互斥**：同一模板可在多个实例各自被接管并各自执行（没有跨实例锁）；需要全局唯一的任务只能在一处接管
