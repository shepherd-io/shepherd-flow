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

`remember(action, predicate, content, confidence=0.9)`

- `action`：`add`（写入）| `forget`（遗忘）
- `predicate`：蛇形短标签，**同时是去重键与注入块里的标题**
- `content`：≤ 500 字符
- `confidence`：缺省 0.9，越界**直接拒绝**，不静默夹取
- **没有 `agent_profile` 参数** —— 归属由运行时注入（§3.2）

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

### 3.6 返回值：四种情形都有明确文字

未接线 / 触顶 / 被替换 / 新增成功 —— 每种情形返回不同的、可被调用方判断的文字，不出现「看起来成功但什么也没发生」的返回值。

---

## 四、接线：后端以回调注入

框架里「工具拿后端」有两种写法，只有一种在演进：

- **回调范式**（`memory` 工具）：构造时传入 `backend_getter`（返回后端或 `None`），网关启动时装配 —— 工具自己不持有全局状态，测试可注入替身
- **模块级全局**（`write_signal`）：`set_backend()` 写一个模块全局变量 —— **没人调用它，它就永远是 `None`**，而工具对模型仍然可见、可调，失败要到调用那一刻才暴露

`remember` 采用**回调范式**；`write_signal` 一并迁到同一范式。否则会出现「一条新通道」与「一条已知会断的通道」并排存在，而两者的调用方从工具描述上看不出区别。

**未接线必须吭声**：后端为 `None` 时 handler 返回明确错误；网关启动时对未接线的工具输出告警。静默的 `None` 是这条通道最容易复发的故障形态 —— 工具存在、调用不报错、记忆没写进去。

---

## 五、注入：自有长期记忆块

记忆注入分四段（`src/shepherd/context/injector.py`）：短期 top-3 → 衰减 top-3 → 共享长期 top-5 → **自有长期 top-N**。`remember` 写下的条目出现在最后一段「💎 自有长期记忆」。

该段的过滤键是 `agent_profile`（当前运行的实例），**不按对话用户区分** —— 这是「自有」的语义选择：Agent 的经验不随对话对象变化。

短期段与衰减段遵循同一条键：三层记忆里的「经验」都属于写它的实例，只有 `is_shared=1` 的长期记忆才是跨实例的。漏传 `agent_profile` 时后端会静默退到 `(user_id = ? OR scope = 'agent')` 分支 —— `scope='agent'` 那一半没有实例限定，别人的短期 / 衰减记忆就会混进当前实例的注入块。因此 `build_injection` 里每一处 tier 检索都必须带该键，`tests/test_memory_injector_isolation.py` 直接盯调用点（AST），而不只是断言函数存在。

### 5.1 上限与截断信号

- 上限默认 **8** 条（本机制引入前为 3），按 `confidence DESC, evidence_count DESC, updated_at DESC` 取
- 超过上限时，块尾追加一行「另有 N 条未注入」——**截断可见**
- 上限可配置：允许先对单个实例抬高、确认 token 曲线与命中率后再全量

**为什么必须带截断信号**：注入是框架对「模型能看见什么」的唯一控制面。静默截断会让 Agent 以为「没记住」，于是重复写入 —— 一个空间问题被放大成行为问题，而两次写入都会被计入容量。

---

## 六、来源取值与冲突仲裁

`source` 是冲突仲裁的输入：`src/shepherd/learning/conflict_detector.py` 的 `SOURCE_RANK` 用来源可靠性决定「新条替换旧条」还是「保留旧条 + 标矛盾」。**未登记的取值会取到默认 0**（与最低可靠性并列），且不报错 —— 新来源会被静默降级成「最不可靠」。

⇒ 新增 `source` 取值必须**同步登记可靠性档位**：

- `agent` — Agent 显式声明（3）
- `inbound` — 来自外部输入的声明（2）

（本通道只写 `agent`；`inbound` 供「外部消息中的事实」走同一张表时使用。）

---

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

- `src/shepherd/tools/remember.py` — 工具定义与 handler
- `src/shepherd/tools/memory.py` — 审查用记忆工具（回调注入范式的参照）
- `src/shepherd/tools/write_signal.py` — 共享信号工具（迁到同一注入范式）
- `src/shepherd/context/injector.py` — 自有长期记忆块的注入上限与截断信号
- `src/shepherd/memory_backend.py` — 记录模型与按 Agent 的容量查询
- `src/shepherd/learning/conflict_detector.py` — `SOURCE_RANK`
- `src/shepherd/core/loop.py` — 内置工具注册表
- `src/shepherd/gateway/run_feishu.py` — 启动时的后端装配与注入

---

## 九、验证方式

```bash
# 工具契约：新增 / 幂等替换 / confidence 越界 / 未接线报错
python3 -m pytest tests/test_remember_tool.py -q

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
