# 记忆写入通道：Agent 的自我长期记忆

> 一个 Agent 如何把「自己的经验」写进长期记忆，并保证它出现在自己下一轮的上下文里。
> **面向读者**：修改记忆写入、上下文注入或容量管理的贡献者。
> **前置阅读**：[会话、上下文与记忆](session-and-memory.md)、[工具系统](tool-system.md)。

---

## 一、定位

[会话、上下文与记忆](session-and-memory.md) 立了一条不变量：**记忆的写入入口只有一个（闸门）**。
本机制在这条不变量上**开第二条入口**，但只开一条窄缝 —— 让 Agent 能给自己写**自有长期记忆**。

判据一句话：**闸门负责「从对话里提取」，`remember` 负责「Agent 主动声明」。**

| | 闸门（Gate） | `remember` |
|---|---|---|
| 触发 | 每轮被动评估 | 回合内由 Agent 显式调用 |
| 来源标注 | 用户陈述 / 观察到 / 推断 | `agent` |
| 落库层级 | 默认短期，靠被验证晋升 | 直写长期，**锁衰减** |
| 可见范围 | 按对话用户 + 共享层 | **仅本 Agent** |

两者写的是同一张 `memories` 表，因此**容量、冲突仲裁、注入**这三处必须同时认得新通道 —— 这是本机制的全部成本所在。

> 0.8.0 · #134 设计（尚未落地）：写入之前的「这条经验该不该写、写到哪、有没有等价资产」由
> [学习审查：基于证据的改进决策](learning-review-evidence.md) 的提案层回答 —— 先建议、默认只读、
> opt-in，本通道的 `remember` 契约与写入边界不变。

---

## 二、缺口：三条链路各断在哪

在 `remember` 之前，「写记忆」只有两条路，都不是给主 Agent 用的：

- **闸门**（`src/shepherd/memory/gate.py`）：从会话中提取候选，经规则筛（`src/shepherd/memory/prefilter.py`）与置信度过滤后入库。它写出的记录**默认是短期记忆**（`MemoryRecord.tier` 默认 `short_term`），要靠反复被验证才晋升。⇒ 对「Agent 自己已经下过结论的经验」而言，这条路既不即时，也不确定。
- **`memory` 工具**（`src/shepherd/tools/memory.py`）：只挂独立审查智能体（见[独立审查智能体](review-agent.md)），`scope` / `agent_profile` / `source` 全部按审查场景写死。⇒ 主 Agent 的注册表里没有它。它的策略声明因此标了 `declare(..., conditional=True)`：条件工具的「声明在进程里、基座注册表里没有」是**设计不是漂移**，防漂移守卫不对它报违规（判据 ④ 的例外，`tool_policy.py::validate`）。
- **`write_signal`**（`src/shepherd/tools/write_signal.py`）：语义是**广播** —— 把一条信号写进共享层，供**其他** Agent 感知，不是「记给自己」。⇒ 用它存私有经验，语义不对，且会把内容推进共享可见范围。

结果：Agent 凭自己判断得出的经验，只有两条出路 —— 混进共享层（污染可见范围），或者哪儿都不去（下一轮就忘）。

---

## 三、设计：`remember` 工具

### 3.1 工具契约

`remember(action, predicate, content, confidence=0.9)`，`required = ["action", "predicate"]`

- `action`：`add`（写入 / 同 predicate 替换旧条）| `forget`（遗忘）
- `predicate`：蛇形短标签，**同时是去重键与注入块里的标题**；两个动作都按**归一化键**比对（`norm`：去空白、不区分大小写，原文不改写）
- `content`：≤ 500 字符；**`add` 必填**（handler 单独校验非空），`forget` 不需要
- `confidence`：缺省 0.9，越界**直接拒绝**，不静默夹取（仅 `add` 使用）
- **没有 `agent_profile` 参数** —— 归属由运行时注入（§3.2）
- 策略：`add` 与 `forget` 两个动作都声明为安全写（不触发审批），共用 `capabilities.remember` 这一个授予开关，**不新增权限档**；`input_schema` 的 `enum` 与 policy 的 `actions` 同增同减（防漂移守卫 `tool_policy.validate`）

**`action='forget'`（0.8.3 · #536 M2）**：

- 按**归一化** `predicate` 归档调用者本 profile 的 active 记忆 —— `scope='agent'` 与
  `scope='user'` 中归属该 `agent_profile` 的行都算；比对键与去重同一份 `norm`
  （大小写 / 空白变体同样命中，落库原文不改写）
- **只归档、不物理删除**：行仍在库里（`status='archived'`），可检索 / 可回滚
- **幂等**：没有可归档的行 ⇒ 归档 0 条、`ids=[]`，不报错（重复调用同一 predicate 返回 0）
- **不跨 profile**：别的 `agent_profile` 的同名 predicate 行不受影响
- 返回归档条数与 id 列表（`已归档 N 条 (ids=[...])`）

### 3.2 归属锁定：模型不能指定「替谁写」

`agent_profile` 在网关装配工具时被绑进 handler，**不存在于模型的输入 schema**。

这条约束不是格式洁癖：如果 `agent_profile` 是可填参数，一次注入攻击或一次判断失误就能让某个实例**替另一个 Agent 写下「事实」**——而记忆是会被后续回合当作前提读回来的。归属锁定把这类越权变成「不可能表达」，而不是「运行时拒绝」。

### 3.3 落库契约

一条由 `remember` 写入的记录（`memories` 表）固定为：

- `scope='agent'`、`user_id=NULL`、`agent_profile=<调用者>`
- `source='agent'`
- `tier='long_term'`、`decay_stopped_at=<写入时刻>`（**锁衰减**）
- `is_shared=0`

「锁衰减」与人工确认晋升走的是同一组字段（对照 `promote_tier(lock_confidence=True)` / `confirm_memory`）：长期记忆不再因时间被降权，因此「长期记忆不可自动降级」这条规则在新通道上同样成立。

### 3.4 幂等：`predicate` 是天然主键

同一 `predicate` 二次 `add` ⇒ **旧条 `status='archived'`，新条 active**，`active` 计数不增。

比对按**归一化键**（`memory_backend.norm`：strip + casefold + 空白折叠）—— 大小写 / 空白
变体同样判为同一条（`Deploy_Target` 与 `Deploy  Target` 都能替换 `deploy_target`），
**落库原文不改写**（库里存的就是调用方写的那串）。同一键还覆盖本 profile 的
`scope='user'` 行（归属该 `agent_profile` 的行同样被归档）。`forget` 走同一个查找入口
（`find_active_by_agent_predicate`），只是不写新条、只归档。

选择「归档旧条 + 写新条」而不是「原地改旧条」，有两个理由：

- **留痕**：旧条仍可检索，能回答「这个结论之前是什么」——原地覆盖会把这层历史抹掉
- **失败安全**：写入失败时旧条仍是 active，不会出现「旧的没了、新的没写进」的空窗

因此 `predicate` 是**契约的一部分**：调用方应使用稳定的短标签（如 `deploy_target`），而不是把整句话当键 —— 键一变，去重就失效。

### 3.5 容量闸：超限拒写，不静默

`scope='agent'` 的记录不落在按用户计数的容量口径里（既有 `CapacityManager` 按用户/作用域计数）。因此新通道自带一道**按 Agent 计数的硬闸**：

- `active` 自有长期记忆达到上限（默认 **30**）⇒ **拒写**
- 返回值列出当前条目，让调用者自己决定忘掉哪条（配合 `forget`）

**为什么是「拒写」而不是「挤掉最低置信度」**：自有长期记忆是 Agent 自己写下的结论，**哪条不重要只有它自己知道**。由框架按置信度替它做减法，等于静默丢掉它认为重要的东西 —— 空间问题必须回到调用方，而不是消失在框架里。

与既有 `CapacityManager` 的分工：后者是**软保护**（到上限 90% 时归档一批最低置信度），面向闸门产出的批量记忆；新闸是**硬闸**，面向显式声明。两者不互相替代。

### 3.6 返回值：各情形都有明确文字

未接线 / 触顶 / 被替换 / 新增成功 / 已归档（含幂等 0 条）—— 每种情形返回不同的、可被调用方判断的文字，不出现「看起来成功但什么也没发生」的返回值。

- `add` 新增：`已新增 (id=…)`
- `add` 替换：`已替换 (id=…, 旧条 id=… 已归档)`
- `forget` 命中：`已归档 N 条 (ids=[…])`（ids 为刚被归档的行 id）
- `forget` 幂等：`已归档 0 条 (ids=[])`

---

## 四、接线：后端以回调注入

框架里「工具拿后端」有两种写法，只有一种在演进：

- **回调范式**（`memory` 工具）：构造时传入 `backend_getter`（返回后端或 `None`），网关启动时装配 —— 工具自己不持有全局状态，测试可注入替身
- **模块级全局**（`write_signal`）：`set_backend()` 写一个模块全局变量 —— **没人调用它，它就永远是 `None`**，而工具对模型仍然可见、可调，失败要到调用那一刻才暴露

`remember` 采用**回调范式**；`write_signal` 一并迁到同一范式。否则会出现「一条新通道」与「一条已知会断的通道」并排存在，而两者的调用方从工具描述上看不出区别。

**未接线必须吭声**：后端为 `None` 时 handler 返回明确错误；网关启动时对未接线的工具输出告警。静默的 `None` 是这条通道最容易复发的故障形态 —— 工具存在、调用不报错、记忆没写进去。

### 4.1 注册点：唯一一处，且按 Profile 授予

实现落在 `src/shepherd/core/loop.py::_register_opt_in_tools`，由 `_apply_allowed_tools`
在**白名单早退之前**调用一次。选这里的理由只有一条：**它是唯一同时拿得到「调用者归属」
与「Profile 配置」的装配处**。归属（`agent_profile=<调用者>`）是 §3.2 的落库契约，
换到别处注册就得再把 profile 传一遍 —— 两处传同一个事实，迟早分叉。

三条纪律：

- **注册点只有一个**：主 Agent 的注册表由 `_apply_allowed_tools` 装配；审查侧自己那套
  （`gateway/review_agent.py`）不经过这里，因此永远不会装上它 —— 这是设计（§二）。
- **灰度开关是 Profile 布尔键**：`capabilities.remember`（缺省 `false`）。
  **不设全局默认值** = 没有哪个实例会因为代码落地而凭空多出一个写记忆的入口。
  授予是「插件式开启」，不是「白名单点名」：后者要求 Profile 把**全部**工具名列一遍
  （收窄面），不适合只开一个工具的灰度。
- **声明与注册同批落地**：`remember` 的 `declare()` 是模块级执行，因此装配处**懒 import**
  它 —— 先判授予、再 import，两件事发生在同一个动作里。它的声明标了
  `conditional=True`：授予是按 Profile 的，声明先于注册出现在进程级表里是设计，
  防漂移守卫（`tool_policy.validate` 判据 ④）对条件工具不作违规判定。
  为什么要这个标记：装配注册表是**每轮消息**一次，第一次 run 里的 import 会让声明留在
  进程表里，第二次 run 的基座装配没有它 —— 不加标记就是每轮一条漂移告警。

**后端 getter**（`remember.default_backend_getter()`）在装配处创建，库路径走统一出口
`paths.get_memory_db_path()`（与网关、注入器、刻印闸门同一个真源），按路径
**进程内复用**后端：装配是每轮一次，每次 `new ImprintBackend` 会把首启迁移 + DDL
（带 flock）搬到每条消息的路径上。缓存的是**后端资源**，归属仍逐实例闭包持有 ——
不是「工具持有全局状态」。未接线/建库失败 ⇒ 打一行 stderr 并返回 `None`（handler 会
把「后端不可用」原样回给模型）。

### 4.2 灰度口径

1. 先给**一个** Profile 开 `capabilities.remember: true`，其余保持缺省（`false`）；
2. 跑一周，看两件事：写入是否按契约落库（§3.3）、注入块是否按预期出现（§五）；
3. 稳了再逐个扩，最后才考虑把默认值改成 `true` —— 改默认值属于产品决策，不在接线里做。

关掉的方式就是删键或写 `false`：**下一轮**（会话构造期）即不再装上，无需改代码。

---

## 五、注入：自有长期记忆块

记忆注入分四段（`src/shepherd/context/injector.py`）：短期 → 衰减 → 共享长期 → **自有长期**，各段条数上限默认 **3 / 3 / 5 / 8**。`remember` 写下的条目出现在最后一段「💎 自有长期记忆」。

各段上限的唯一真源是 `config_loader.DEFAULT_CONFIG["memory"]["injection"]`（见 §5.1）；`MemoryInjector` 与 `GroupAwareInjector` 里不写任何数量字面量。

该段的过滤键是 `agent_profile`（当前运行的实例），**不按对话用户区分** —— 这是「自有」的语义选择：Agent 的经验不随对话对象变化。

短期段与衰减段遵循同一条键：三层记忆里的「经验」都属于写它的实例，只有 `is_shared=1` 的长期记忆才是跨实例的。漏传 `agent_profile` 时后端会静默退到 `(user_id = ? OR scope = 'agent')` 分支 —— `scope='agent'` 那一半没有实例限定，别人的短期 / 衰减记忆就会混进当前实例的注入块。因此 `build_injection` 里每一处 tier 检索都必须带该键，`tests/test_memory_injector_isolation.py` 直接盯调用点（AST），而不只是断言函数存在。

### 5.1 上限与截断信号

配置键（`memory.injection.*`，正整数，改完需重启网关 / 网页端；CLI 每次构建时读取）：

- `memory.injection.short_term`（默认 3）— 短期记忆段
- `memory.injection.decay`（默认 3）— 衰减记忆段
- `memory.injection.shared_long_term`（默认 5）— 共享长期记忆段（`is_shared=1`）
- `memory.injection.own_long_term`（默认 8；本机制引入前为 3）— 自有长期记忆段
- `memory.injection.group_user`（默认 3）— GroupAware：每个被 @ 用户的记忆条数
- `memory.injection.group_agent`（默认 3）— GroupAware：Agent 本体记忆条数

每条按 `confidence DESC, evidence_count DESC, updated_at DESC` 取。上限走现有五层配置（L0 代码默认 → L1 `defaults.yaml` → L2 `shared.yaml` → L3 `profile.yaml` → L4 `SHEPHERD_OVERRIDE_*` 环境变量）。实例层用法示例（`~/.shepherd/shared.yaml`）：

```yaml
memory:
  injection:
    own_long_term: 12   # 实例内所有智能体默认抬高自有长期记忆段上限
```

只给单个实例抬高时写在 `~/.shepherd/profiles/<id>/profile.yaml` 的同名路径（profile 覆盖实例层）；临时调试可用 `SHEPHERD_OVERRIDE_MEMORY__INJECTION__OWN_LONG_TERM=12`。非法值（0 / 负数 / 非整数 / bool）由 `config_validator` 报 `MEMORY_INJECTION_INVALID`（error），解析方 `context/injection_config.py::resolve_injection_limits` 也直接 `raise ValueError`，不静默回退。

**截断信号**：每个 tier 查询时同时取总量（与检索**复用同一过滤条件**：scope / tier / is_shared / user_id / agent_profile / status）；当实际可注入条数 < 总量时，在该段块尾追加一行 `另有 N 条未注入`，N 是**精确剩余条数**（总量 − 已注入）。条数未超过上限时不出现该行。

**截断指针行（0.8.2 · M1b）**：`hidden > 0` 时在 `另有 N 条未注入` 之后**追加**一句 `→ 用 memory_search(query=…) 检索`（同一行，旧句保持不动）；`hidden == 0`（含恰好等于上限）时该块**逐字节不变**。指针把「另有 N 条」从死胡同变成有出口的线索 —— 模型用它按关键词召回未注入的记忆（见[记忆检索与治理](memory-retrieval-governance.md) §2.2 / §2.4.2）。注入排序不动（0.8.2 不改排序；`last_accessed` 的写手语义见同一文档 §2.3）。

**为什么必须带截断信号**：注入是框架对「模型能看见什么」的唯一控制面。静默截断会让 Agent 以为「没记住」，于是重复写入 —— 一个空间问题被放大成行为问题，而两次写入都会被计入容量。

验证：`tests/test_injector_truncation.py`（上限 / 精确 N / 恰好等于上限无提示 / 四段 / 配置抬高上限 / 指针行只在截断时出现 / 未截断块字节不变 / 最坏 token 上界）与 `tests/test_memory_injection_config.py`（默认值 / shared.yaml 覆盖 / profile 覆盖 / 非法值 / 构造点接线）。

---

## 六、来源取值与冲突仲裁

`source` 是冲突仲裁的输入：`src/shepherd/learning/conflict_detector.py` 的 `SOURCE_RANK` 用来源可靠性决定「新条替换旧条」还是「保留旧条 + 标矛盾」。冲突仲裁在**闸门写入前**执行（`memory/gate.py::MemoryGate._write_candidate`），判断逻辑只有一份 —— 就在 `ConflictDetector` / `ConflictResolver` 里，别处不再写第二份「同 predicate 不同 object」的比较。

### 6.1 归一化与比较键

`memory_backend.norm(s)`：只做 `strip` + `casefold` + 空白折叠（`" ".join(s.split())`），**只用于比较、不改写落库原文**；不做标点 / 同义词归一（语义风险）。当前规模（数百行 active）在**内存**比对：`ImprintBackend.list_active(scope='user', user_id=…)` 一次性取该用户的 active 行，不建 norm 列、不加迁移。

- `(norm(predicate), norm(object))` 都相等 ⇒ **重复**：按命中行 id 调 `update_evidence_by_id`（库里原文与候选的大小写 / 空白可能不同 ⇒ 精确 UPDATE 会打空），`decay_started_at` 重置，不新增行。
- `norm(predicate)` 相等但 `norm(object)` 不同 ⇒ **冲突**：`ConflictResolver` 按顺序裁决 —— ① 置信度差 > 0.3 高者胜；② `SOURCE_RANK` 新条更高 ⇒ 新条胜；③ 旧条更高 ⇒ 旧条胜（不标矛盾）；④ 仍相同（平票）⇒ 保留旧条 + 新条 `contradiction_flag=1`。
- **只在同一 `agent_profile` 内自动仲裁**。跨 profile 的分歧只报告（`GateResult.cross_profile_conflicts` + 一行 warning），不碰别的 Agent 的行 —— 交给 `ContradictionDetector` 报告。

### 6.2 落库顺序与 supersede

**先落 winner 拿到 id，再处理 loser**（`Resolution.apply` 在 winner 没有 id / loser 未解析时直接抛 `ValueError`，禁止写出 `superseded_by=0` / `loser_id=-1`）。**不物理删除**：

- 新条胜：新条 `active`，旧条 `status='archived'` + `superseded_by=新条 id`。
- 旧条胜（含平票）：旧条保持 `active`；新条先落库再归档，`superseded_by=旧条 id`；平票时新条 `contradiction_flag=1`。

### 6.3 来源档位表（`SOURCE_RANK`）

- `stated` — 闸门从对话提取（3）
- `agent` — Agent 显式声明 / `remember`（3）
- `observed` — 观测到的行为（2，预留）
- `inbound` — 外部输入的声明（2，预留）
- `deduced` — 推断（1，预留）
- `process_execution` — 流程执行结果（闸门 `extract_process`，1）
- `curator` — 整理器派生（0）

未登记的取值 ⇒ `ConflictResolver.source_rank()` **打一行 warning 后按 0 处理**（与最低档并列），不再静默降级。已知未登记项：独立审查智能体的 `memory` 工具写 `source='review_agent'`（`tools/memory.py`，独立通道），按 0 + warning 处理；要提升它得先登记档位。

验证：`tests/test_memory_dedup_arbitration.py`（归一化变体判重 / 原文不改写 / 衰减钟重置 / 三分支精确断言 / 跨 profile 只报告 / `SOURCE_RANK` 全表与写手 source 覆盖 / 未知来源 warning / `apply` 的 id 护栏）与 `tests/test_conflict_detection.py`（检测与裁决单测）。

## 七、不变量与非目标

**必须保持**：

- 闸门仍是「从会话提取记忆」的唯一入口；其规则筛、置信度闸门、容量软保护逐字不变
- 三层记忆模型（短期 / 衰减 / 长期）与「长期记忆不可自动降级」不变
- 独立审查智能体的 `memory` 工具语义不变
- 审批体系不变：本工具属「安全写」风险档，不触发审批

**明确不做**：

- **不写共享层**：`is_shared=0`，不进共享长期记忆块、不参与跨 Agent 去重。Agent 之间要共享，用 `write_signal`
- **不自动挑要忘哪条**：见 §3.5
- **不做跨 Agent 的写**：归属锁定在运行时，见 §3.2

---

## 八、代码位置

- `src/shepherd/tools/remember.py` — 工具定义、handler、默认后端 getter
- `src/shepherd/tools/memory.py` — 审查用记忆工具（回调注入范式的参照）
- `src/shepherd/tools/write_signal.py` — 共享信号工具（迁到同一注入范式）
- `src/shepherd/context/injector.py` — 自有长期记忆块的注入上限与截断信号
- `src/shepherd/memory_backend.py` — 记录模型与按 Agent 的容量查询
- `src/shepherd/learning/conflict_detector.py` — `SOURCE_RANK`
- `src/shepherd/core/loop.py` — 内置工具注册表 + **唯一的注册点**
  （`_register_opt_in_tools`，由 `_apply_allowed_tools` 在会话构造期调用）
- `src/shepherd/config_loader.py` / `config_schema.py` — 授予开关
  `capabilities.remember`（缺省 `false` · 灰度）
- `src/shepherd/gateway/run_feishu.py` — 启动时的后端装配与注入

---

## 九、验证方式

```bash
# 工具契约：新增 / 幂等替换 / confidence 越界 / 未接线报错
python3 -m pytest tests/test_remember_tool.py -q

# forget 语义：只归档不删除 / 归一化命中 / 跨 profile 隔离 / 幂等 / schema-policy 同步
python3 -m pytest tests/test_remember_forget.py -q

# 接线：不设全局默认值 / 授予即装上 / 归属锁定 / 经注册表落库 / 两个注册表都不漂移
python3 -m pytest tests/test_remember_wiring.py -q

# 注入上限与截断信号
python3 -m pytest tests/test_injector_truncation.py -q

# 冲突仲裁认得新来源
python3 -m pytest tests/ -k conflict -q

# 记忆相关全量
python3 -m pytest tests/ -k memory -q
```

端到端人工路径：调用一次 `remember` → 查 `memories` 表（应出现 `scope='agent'` / `tier='long_term'` / `source='agent'` 的行）→ **下一轮自己的上下文里出现该条**（只验库不算通过）→ 同 `predicate` 再写一次（旧条应 `archived`，`active` 计数不增）。

---

## 十、已知限制

- **上限是经验值**：注入 8 条 / 容量 30 条按当前使用强度设定，长期运行后需依实际数据校准
- **自有块不分对话用户**：用户级经验仍应走闸门，本通道不承担这一职责
- **`forget` 只归档不物理删除**：归档条仍可被检索（与「会话只追加不删除」同一取向）
- **可见性受 profile 工具白名单约束**：白名单收窄会让本通道对该实例不可见 —— 属配置行为，不在本机制内
- **内核装配路径（cron / 流程执行体）拿不到它**：那些路径走 `core/kernel.py::build_tool_registry`
  （`build_registry().restrict_to()`），不经过 `_apply_allowed_tools`，因此不会装上 `remember`。
  灰度期这是**有意的窄面**（先在会话主路径上验）；要覆盖内核路径，得另做一张「按 profile 授予」
  的装配表 —— 那会是第二个注册点，本片刻意不做（约束：注册点只能有一个）
