# 审批与风险分级

> 高风险操作如何被识别、拦截，并转交人工决策——风险等级、审批模式、平台卡片流程与失败语义。
> **面向读者**：新增工具、接入新平台审批、调整安全策略的贡献者。
> **前置阅读**：[自我防护与审批](../security/self-guard.md)、[流程引擎](flow-engine.md)

---

## 一、定位

自我防护（SelfGuard）解决「**不允许**」；审批解决「**可以，但需要人确认**」。二者互补：

- 工具层拦截 → 硬边界，直接拒绝
- 审批引擎 → 软边界，挂起并询问

分级的意义在于**让确认成本与风险匹配**：读操作不问、工作区内写不问、外部写与破坏性操作才问。

---

## 二、风险四级

| 等级 | 含义 | 典型例子 |
|---|---|---|
| `read_only` | 无副作用 | 读文件、查询、检索 |
| `safe_write` | 工作区范围内的写 | 工作区内的文件写入 |
| `risky_write` | 影响工作区之外 | 外部路径写、安装依赖 |
| `dangerous` | 破坏性/不可逆/提权 | 递归删除、`sudo`、磁盘与系统操作、向设备写入 |

判定来源有二：**命令模式匹配**（安全命令前缀白名单 / 危险模式清单）与**目标路径判定**（是否在工作区内）。两者结合给出等级——同一命令在不同目标下等级不同。

---

## 三、审批模式三档

| 模式 | 行为 | 适用 |
|---|---|---|
| `off` | 不做审批检查 | 完全受信环境（如一次性沙箱） |
| `manual` | **所有写操作**都需审批 | 高敏感环境 |
| `smart`（推荐） | **工作区内写自动放行**；工作区外写与危险操作需审批 | 日常使用 |

**`smart` 的核心判据是「工作区边界」**：工作区是本次任务的授权作业范围，范围内的改动画来自任务本身；范围外的写入影响到了任务之外，因此需要确认。

---

## 四、审批流程

```
① 申请     工具执行前提交审批请求（含操作类型、目标、风险等级）
② 挂起     请求持久化，等待决策（执行方阻塞在该操作上）
③ 询问     平台适配器发出交互式审批卡片（批准 / 拒绝 / 调整后重试）
④ 决策     用户操作 → 决策回写
⑤ 解锁     批准 → 继续执行；拒绝 → 中止该操作
```

### 4.1 超时与失败语义：fail-closed

- 审批有**有效期**（当前为 5 分钟）；到期未决策 → 判定为**拒绝**（超时）
- **fail-closed 是刻意的**：无人确认不等于默认同意。对危险操作，静默通过比拒绝危险得多

### 4.2 并发与去重

- **多个审批可同时挂起**，各自独立解锁，互不阻塞
- **防重复申请**：同一目标已有挂起请求时不再重复提交，避免刷屏
- `resolve` 的边界情况被显式处理：请求不存在、重复决策、非法决策值——都返回明确结果而非静默

### 4.3 与执行方的关系

审批期间执行方**阻塞在该操作上**，而不是继续往下跑——因为后续步骤可能依赖该操作的结果。这也是网关侧必须做「事件循环不阻塞」改造的原因之一（见[消息可靠性](message-reliability.md)）：等待审批的分钟级时长绝不能让长连接线程停摆。

### 4.4 通用审批卡的正文：四段式

审批人要回答的只有三个问题：**做什么**、**为什么**、**具体做什么**。卡片正文按这个顺序排四段，顺序固定（`approval/adapters.py::_generic_body`）：

1. **标题** —— 「主语 · 对象」的人话形式（`approval.generic_title`）。主语按 `action` / `context.target_class` / `target` 区分：
   - 远程发布（`git push` / `target_class=remote`）⇒ `approval.title_labels.remote_publish`（远程发布 / Remote publish）；
   - 已登记动作 ⇒ `approval.action_labels`（`code.modify` ⇒ 修改代码 / Modify code，`project.delete` ⇒ 删除项目 …）；
   - 未知动作 ⇒ `approval.title_labels.needs_approval`（需要授权 / Approval needed）—— 真实动作名仍留在灰色脚注（`action: …`），不丢排障信息。
   对象取 `target` 的第一段（`: ` 之后），截到 60 字符。
2. **原因** —— 标签「原因 / Reason」（`approval.why_label`）。**guard 判据**（`context.category` + `context.target_class`）走确定性模板 `approval.reason_templates.<verdict>`（`remote_publish` / `soul_edit` / `framework_edit` / …），不引入 LLM 依赖；机器串原样留在审批行的 `context.reason`（审计/事件字段），不丢审计信息。非 guard 请求保留人给的理由，只剥掉末尾与脚注重复的机器括号尾巴（`[operator=… role=… mode=… target_class=… target=…]`）。没有原因时明确写「（未提供理由）」，不静默省略。
3. **目标 / 命令块** —— 非 `code.*` 给「目标」块（目标**落全长**）；`code.*` 只给**一个**参数预览命令块，命令**落全长**（不再截 3 行 / 200 字符，也不再把同一命令渲染成「目标」+「参数预览」两块）。超 `TARGET_BODY_MAX` 才截断，并附「完整内容见审批单 `apv-…`」。
4. **灰色脚注** —— 只保留**正文里没有出现**的技术字段：内部枚举（`action` / `tool` / `category` / `mode` / `operator_role` / `target_class`）、发起方、发起时间与其余上下文降为 `<font color='grey'>` 小字，不占正文版面。`reason` 已在第一段出现、`tool` 已在命令块前缀出现、取值为正文已知内容的字段，脚注**不重复**。

风险等级不占新段落：头部配色与等级标签已有，P0 才在正文里多给一句短警示（「P0 高危 · 强制审批」），P1/P2 不重复。

**作用域行（0.8.0 · #213）**：**可记忆**的请求（`context.scope.eligible=true`，见 [审批作用域](approval-scope.md) §五）在正文与灰色脚注之间多一行「将记住：`<pattern_label>` · 仅限本 profile · 30 天可撤销 / 本会话有效」—— 操作者点按钮之前就能看到自己授权的是哪一类；**不可记忆**的卡没有这一行、也没有 scope 按钮。

`story.delete` / `story.complete` 有各自的专用渲染（用户已习惯的文案与按钮），**不走**这套通用四段式；通用卡改动后必须跑它们的回归。

**截断纪律 · Truncation discipline**：

- **写入侧不截断** —— 审批记录里的 `target` 是**全长**（`request_code_modify_approval` 不再 `[:120]`）。写入侧截断是不可逆的信息丢失：审批人看不到长命令的尾部参数（往往才是危险的那一段），等于让人盲批。
- **展示层截断必须明说** —— 卡片正文只在超过 `TARGET_BODY_MAX`（4000 字符）时截断，并附「完整内容见审批单 `apv-…`」，绝不静默缩短。

### 4.5 审批人身份：机器键 + 名字快照

审批卡要回答「**是谁**批的」，审计要回答「**哪个账号**批的」。这是两个问题，落在两列上（`approval/engine.py::SCHEMA_SQL`）：

| 列 | 语义 | 可变性 |
|---|---|---|
| `decided_by` | **机器键**：飞书 `open_id` / 机器键（`audit:P2` …） | 决策时写入，**永不改写、不回填、不迁移** |
| `decided_by_name` | **名字快照**：决策那一刻解析到的名字（拿不到名字时留空，不存掩码） | 决策时写入；老行为空串 |
| `decided_by_uid` | **规范人类 uid 快照**（0.8.0 · [#405](approval-identity.md)）：决策时解析到的可归属 uid；`''` = 未解析 / 机器键 / 歧义 / 账本不可读 | 决策时写入，**永不改写、不回填**（老行为空串） |

- **为什么不合并成一列**：机器键是**唯一可精确回查**的东西（审计、越权排查都靠它）；名字会重、会改，当键就是错的。反过来，36 位 `open_id` 印在卡片上既读不懂又撑破版面。两件事分两列，各司其职。
- **为什么是快照而不是「渲染时实时查」**：实时查要依赖「此刻还查得到」，进程重启、成员缓存被清、消息被归档都会让它变成空；快照是那次决策的**证据**，重启后仍在（改名也不回改旧卡 —— 记录的是当时那个人）。
- **老行 `decided_by_name=''`**：本列存在之前的记录**不回填**（回填等于按今天的名字改写历史决策人），渲染侧按 `decided_by` **实时解析**兜底，**不显示空**。
- **`decided_by_uid` 与身份链接（0.8.0 · #405）**：渠道键（`open_id`，app 级）只是证据，不是归属。决策时经 `approval/decider_identity.py::resolve_decider` 解析：精确三元组命中绑定 → 有 active 身份链接则落到 **canonical uid**（IdP / 登录侧），无链接则**保留聊天 uid**（现行语义）；多候选 / 冲突 / 链接断 / 账本不可读 ⇒ fail closed（`decided_by_uid=''`，不铸造归属）。审批驱动的写入（`project_create` 的 `created_by` + owner、`cron renew` / 归档回执的 `approved_by`）一律用该 uid。链接受 `identity_links` 显式管理（仅 proven platform-admin CLI），**不是授权**：授权判定仍按 uid 字面比较，只有同人比较（自批 / 提议者 ≠ 批准者）跟随链接。完整规格见 [审批人规范身份](approval-identity.md)。

解析顺序（`gateway/people_lookup.py::display_name`，命中即返回）：

1. **身份账本**（`account_bindings(channel='feishu', claim='open_id', external_id=<open_id>)` → `identities.display_name`；只读 + 活绑定 + 主键查，O(1)；账本不存在 / 未绑 ⇒ 跳过；0.8.0 起该 uid 若为 alias 且自身无 `display_name`，跟随 active 身份链接取 canonical 的 `display_name`）；
2. 进程内 `_sender_name_cache`（消息事件 / 回调 operator 收集）；
3. `chat_members_cache` 主键读（`chat_id` + `open_id`，O(1)）；
4. `resolve_person(open_id, chat_id=…)` 里 `matched_by == "open_id"` 的那条 `name`（**会扫 `messages`**）；
5. **掩码** `ou_04b4…d07`（前 6 + `…` + 后 4）。

🔴 **第 5 步是终点，不是「回退 `open_id`」**：任何路径都不把完整 36 位 `open_id` 端给用户。

深链 / 浅链（`deep` 参数）：

- `deep=False` = **卡片回调的同步路径**：做第 1–3 步（身份账本 + 进程缓存 + 成员缓存主键读），不扫 `messages` —— ws 回调必须立刻返回，无界增长的表不能挂在它上面；
- `deep=True` = **后台线程**（`_CARD_EXECUTOR` 里的 `_resolve_approval_and_notify`）：补上第 4 步，解析结果**同时**用于 `resolve(decided_by_name=…)` 落快照与卡片回执。浅链解析到的名字会回填进程缓存，所以两条路径在常见情形下给出同一个名字。浅链 miss（回执只能打掩码）时，后台深链仍会把解析到的名字写进 `decided_by_name`；全都解析不到时快照留空，绝不把掩码固化成名字。
- 落库路径：`resolve(approval_id, decision, decided_by=…, decided_by_name=…)` —— 两个参数分开传，机器键由适配器给（原始 `open_id`），名字由解析链给。

### 4.6 审批作用域：once / session / always（0.8.0 · #213）

决策带**作用域**，不再是一次性：`once`（默认，今天的行为）· `session`（本会话，进程内）· `always`（跨会话，30 天，可撤销）。卡片在**可记忆**的请求上给三枚作用域按钮 + 拒绝，其余请求仍是今天的两枚按钮。

- **作用域落在哪**：`approval_requests.scope`（纯加列，默认 `once`）；`always` 落 `flow.db::approval_grants`（`(profile_id, pattern_key)` 唯一、30 天 TTL、CLI 可撤销）；`session` **不落库**（进程内 `(profile, session_id, pattern_key)`，换会话 / 进程退出即失效）。
- **可记忆 = 闭集**：`category=self_modify` × `target_class=other`（data / 自定义保护目录）× `tool=terminal` × 只读证据（`SELECT` / `.tables` / `.schema` / `mode=ro` / 只读 shell 动词）× 扫描完整。写、无证据的未知、扫描不完整、不可逆（`remote` / `soul` / `framework` / `shared_skills` / `git_destructive` / `self_process`）、非 guard 动作（`story.*` / `project.*` / `cron.*`）一律 `once`。
- **pattern key**：`{category}|{verb}|{form}|{target}|{evidence}`（不含命令正文 / SQL 全文）。
- **不放松判据**：能证明只读的命令直接 `allow`（不查 grant）；`write` / `deny` 永不参与；`session` 与 `always` 都不跨 profile；子智能体作用域（`suppress_approval_requests()`）不查 grant。每次 grant 复用留一条 `approval_requests`（`decided_by='grant:<id>'`）+ 一行 `self_guard_events`。
- **卡片**：可记忆的卡在正文与灰色脚注之间多一行「将记住：`<pattern_label>`（仅限本 profile · 30 天可撤销）」；按钮为 批准·仅本次（主）/ 本会话允许 / 始终允许（30 天）/ 拒绝，`shepherd_action` 取 `approve_once` / `approve_session` / `approve_always` / `reject`（旧值 `approve` 仍等价 `approve_once`）。
- **管理**：`shepherd approval grants list|revoke|prune`（本地 CLI；无 HTTP 端点、无 agent 工具）。

完整规格（归一化规则、闭集门槛、数据模型、失败语义、安全测试、实施拆解）见 [审批作用域](approval-scope.md)。

---

## 五、接入方式：观察者模式

审批不侵入工具核心流程，而是**挂接到工具注册表**：工具执行前经过审批检查，检查通过则继续。

**好处**：

- 新增工具只要声明自己的风险等级与目标，就自动获得审批保护
- 审批逻辑与工具实现解耦，可整体关闭（`off`）而不改代码
- 适配器可替换（不同平台用不同的卡片实现）

**义务**：新增工具**必须**声明风险等级；未声明的工具应按保守值处理，而不是默认放行。

---

## 六、与流程引擎的联动

审批也是一种**等待点**，因此它与流程中的「人工确认」节点共用同一套机制：

- 流程中的确认节点 → 发起审批请求 → 挂起阶段 → 决策后继续
- 需求/任务的删除等敏感操作同样走审批（保护数据完整性）
- 历史审批记录与流程状态关联，事后可追溯「这一步是谁批的、什么时候批的」

---

## 七、关键决策

| 决策 | 理由 |
|---|---|
| 风险分四级而非二元（问/不问） | 让确认成本与风险匹配，避免「全都问」导致用户疲劳后无脑批准 |
| `smart` 默认放行工作区内写 | 工作区是任务授权范围，反复确认同范围操作没有信息增量 |
| 超时 = 拒绝（fail-closed） | 无人确认不等于同意；危险操作的静默通过不可接受 |
| 审批走观察者模式挂接工具注册表 | 不侵入工具实现，可整体开关，适配器可替换 |
| 审批期间执行方阻塞 | 后续步骤可能依赖该操作结果；阻塞的代价由「事件循环不阻塞」吸收 |
| 防重复申请 | 同一目标多个挂起请求会让用户困惑且可能重复批准 |
| 决策带作用域（`once` / `session` / `always`），但只对闭集可记忆类别开口 | 一次性决策让同一条只读查询反复弹卡（实测 117 张卡 / 14 超时）；但「能记住」是安全判据的放松 ⇒ 只给带只读证据、扫描完整、非写、不可逆之外的那一小口，且 `always` 有 30 天 TTL 与撤销、每次复用留痕（[审批作用域](approval-scope.md)） |

---

## 八、代码位置

- `src/shepherd/security/approval.py` — 风险等级、审批模式、命令与路径判定
- `src/shepherd/approval/engine.py` — 审批请求生命周期（申请 / 决策 / 超时 / 查询 / 迁移）
- `src/shepherd/approval/decider_identity.py` — 审批人规范身份解析（`resolve_decider`；0.8.0 · #405）
- `src/shepherd/approval/identity_repair.py` — 审批驱动归属的清点 / 修复（0.8.0 · #405）
- `src/shepherd/approval/adapters.py` — 平台审批适配器（交互卡片）
- `src/shepherd/approval/pattern.py` — 审批作用域的模式键与可记忆判定（`derive_scope_hint`；0.8.0 · #213 起）
- `src/shepherd/approval/grants.py` — 审批作用域 grant 存储：`approval_grants` 表、session 内存表、lookup / revoke / prune（0.8.0 · #213 起）
- `src/shepherd/approval/guard.py` — 工具侧审批守卫（挂接与拦截）
- `src/shepherd/tools/` — 工具声明风险等级与目标

---

## 九、验证方式

```bash
# 审批生命周期（申请/决策/超时/并发/去重）
python3 -m pytest tests/test_approval_engine.py -q

# 工具侧守卫
python3 -m pytest tests/test_approval_guard.py -q

# 平台适配器
python3 -m pytest tests/test_approval_adapters.py -q

# 卡片 v2：目标落全长 + 四段式正文
python3 -m pytest tests/test_approval_card_v2.py -q

# 审批人身份：名字快照落库 + 解析链（账本/缓存/成员缓存/掩码）+ 深链浅链
python3 -m pytest tests/test_approval_identity.py -q

# 审批卡 UX 收尾（#371）：标题/原因模板/唯一命令块/脚注去重/审批人姓名
python3 -m pytest tests/test_approval_card_ux.py -q

# 审批作用域（#213）：模式键/可记忆闭集/session 与 always grant/伪造 scope/跨 profile
python3 -m pytest tests/test_approval_scope.py -q

# 全量（含风险分级相关）
python3 -m pytest tests/ -k approval -q
```

手工路径：触发一次工作区外写入 → 应收到审批卡片（标题是人话「动作 · 对象」、正文第一段是原因、目标完整可见、内部枚举只在灰色脚注）；**不操作等待超时** → 该操作应被拒绝（fail-closed），执行方继续后续步骤；连续两次同一目标操作 → 应只出现一个挂起请求。

---

## 十、已知限制

- **命令模式匹配有固有局限**：安全白名单与危险清单是前缀/模式判定，复杂的命令组合（管道、子 shell、别名）可能被低估风险——工具层拦截（SelfGuard 的真实写目标解析）是兜底
- **审批在平台侧依赖交互能力**：不支持交互卡片的平台只能退化为文本确认或直接拒绝
- **阻塞语义带来排队**：审批期间后续消息排队等待（单线程串行，见[消息可靠性](message-reliability.md)）

---

## 十一、牧笛客户端呈现（网页 / 嵌入窗）

内核的审批发生在 agent 侧；牧笛只是**呈现与决策通道**。三层契约：

### 11.1 授权是服务端对象，不是一条消息

```
approvals(
  approval_id TEXT PK, conversation_id TEXT, agent_uid TEXT,
  title TEXT, body TEXT, actions TEXT(JSON), created_at TEXT,
  expires_at TEXT, status TEXT(pending|approved|denied|expired),
  decided_by TEXT, decided_at TEXT, choice TEXT
)
```

- 落库在牧笛（`flute.db`），不写进 `flute_messages`（不占 seq、不进 A2A 状态机）
- 状态变化发**新事件**（`approval_request` / `approval_resolved`），事件账本里可追溯
- **只有 human 能决策**：agent 只能申请，`system` 不能决策

### 11.2 接口

```
POST /api/v1/conversations/{id}/approvals                     agent 申请 → 201 {approval_id, expires_at}
GET  /api/v1/conversations/{id}/approvals?status=pending      人查待办
POST /api/v1/conversations/{id}/approvals/{aid}/resolve       human 决策 {choice} → 200
```

- 申请方必须是该会话的 agent 参与者；决策方必须是该会话的 human 参与者，越权 403
- 重复决策 ⇒ 409（已决策的不可改）；`expires_at` 已过 ⇒ 410，按 fail-closed 记 `expired`
- 超时由服务端巡检推进（与内核 §4.1 fail-closed 一致：超时 = 拒绝，不默认放行）

### 11.3 回传给执行方

决策后向申请方 agent 推一帧控制消息（不进消息流、不占 seq）：

```json
{"type": "approval_result", "approval_id": "...", "choice": "allow_once", "decided_by": "<uid>", "status": "approved"}
```

适配器收到后调用内核的 `resolve_gateway_approval`，把结果交回正在等待的回合；超时由服务端先推 `status=expired`，适配器按拒绝处理。

### 11.4 客户端表现

- 网页 / 嵌入窗：会话内渲染卡片（标题、命令摘要、风险等级、按钮组），决策后就地变灰显示「已批准 · 由谁 · 时间」
- 卡片按 `actions` 渲染，不写死按钮文案（与飞书侧 `ea_action_labels` 同源）
- **审批人与飞书同口径**（§4.5）：`decided_by_name` 有就用名字；没有就按 `decided_by` 打掩码（`ou_04b…d07`）；查看者是本人时仍显示「我」。36 位 `open_id` **不出现**在任何一层（页面白名单 `im.approval_view` 也只透出 `decided_by` / `decided_by_name` / `action`）
- **标题兜底**：`title` 优先；没有 `title` 用 `action` 的人话标签（`story.delete` ⇒ 删除 Story，未登记回退原文）；两样都没有才用中性文案「需要授权」
- SSR 无、无 JS 环境下退化为文本：「该操作需要人工确认，请在网页端处理」——**不允许**静默通过

### 11.5 第三方只读场景

只读分析多数不触发审批；但**只要有写操作、命令执行，就必须有卡片入口**，否则回合会阻塞到超时，体验断在这里。因此哪怕对接方以只读为主，这条也要做。
