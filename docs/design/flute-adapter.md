# 牧笛平台适配器：投递归属

> 牧笛（Flute）A2A 通道的适配器如何把「收尾」交给框架、把「意图」留给模型，以及本轮重构的边界与摘除清单。
> **面向读者**：修改牧笛适配器、消息管线或跨智能体协作的贡献者。
> **前置阅读**：[适配器契约](../contracts/adapter-contract.md)、[A2A 契约](../contracts/a2a-contract.md)、[消息可靠性](message-reliability.md)

---

## 一、定位

协议侧的定稿在牧笛仓库 `docs/protocol.md` 的「投递归属」一节（**单一真源**）。本文只讲**本仓库适配器侧**怎么实现它。

一句话：**收尾由框架写一次，模型只声明。**

---

## 二、为什么重构

牧笛通道上，一次出站其实有两类东西，历史上被混在一起：

- **收尾（closure）** —— 对开启/延续本次交互的那条答复，是**回合的终点**（`deliver` / `answer`）
- **动作（act）** —— 非收尾的对外行为（开新会话、跨会话通知、给第三方投递）

当模型既能经工具写收尾、框架又会在回合末投一次回合末文本时，出现四个结构性问题：

1. **双写**：同一条会话的收尾被写两次，对端收到两条，内容还可能分叉
2. **丢失**：经工具写出的收尾**不在投递台账里** ⇒ 失败即终结，没有重投路径
3. **推断**：出站类型靠「最近入站类型 ＋ 全局回落」猜 ⇒ 显式声明的类型可能被静默改写（后果：需要开启新会话的类型被改成只能作为回复的类型，新会话永远开不起来）
4. **启发式堆积**：为收窄「第二条腿」而不断加条件（按角度、按类型、按是否已闭合、按归属是否被接手）—— 条件只增不减，而它们回答的是「谁该闭嘴」，不是「谁该写」

---

## 三、设计

### 3.1 收尾走框架的投递（单一写者）

收尾就是**回合的最终投递**，走既有投递管线（先记欠账 → 发 → 结算 → 失败可重投），与人类渠道共用同一条管线。

通道差异只剩**分型规则**：

| 通道角度 | 收尾形态 | 类型来源 |
|---|---|---|
| 人类（`origin = feishu:*`） | 回合末文本（散文） | 不适用（人类读文本） |
| A2A（`origin = flute:*`） | 带类型的协议消息 | **声明**（见 3.2） |

适配器在投递时**只读声明**，**不读入站类型**、不做任何推断。

> **适用面**：上表「人类」一行是对本宿主**既有回话链路**的陈述（回合末文本就是回答，且**不得再补一条**）；
> 本仓的收尾模块只服务 A2A 会话、**在模块内没有来源（`origin`）概念** ⇒ 该行由回话链路承载，不在本模块内。
> 协议侧同一适用面见牧笛仓 `docs/protocol.md` §七·六 6.2 的「适用面」段；跨实现一致性向量的 `sides` 按此登记。

### 3.2 声明：表达收尾，但不发送

- 声明内容：目标会话 ＋ 收尾类型（`deliver` / `answer`）＋ 正文
- 声明是**回合级**的：模型可以继续干活，收尾由框架在回合边界写出
- 多次声明 ⇒ **最后一次为准**
- **没有声明 ⇒ 什么都不写**；该会话留在「**未闭合**」可见面上（可查 ＋ 注入下一轮上下文）

> 「宁可不发，不猜类型」：静默缺失是可发现的事实，猜错类型会静默改写语义。

#### 3.2.1 声明的有效范围 = 声明者所在回合（回合类型）

写者只有一个 —— **牧笛回合**的回合边界（3.1）。所以一条声明的有效范围**就是**声明者所在的那个回合：

- **牧笛回合**（牧笛入站开启的那一轮）⇒ 有写者 ⇒ 声明成立
- **人类回合**（人类 / 定时 / 执行体回合；没有牧笛入站）⇒ **没有写者** ⇒ 声明在**当下**被**本地拒绝**，并把正确姿势还给模型（那里的回合末文本**就是**回答）
- **判不出**（没有回合标记：不经回合边界的直接调用）⇒ 照合同族条款 `CA` 的「判不出时不挡，但必须留痕」：放行 ＋ 留痕

判据是**本回合有没有收尾写者**（回合类型），**不是**「谁在说话」，更**不是**透传 `origin`（它答的是「这条链最初从哪开始」，会透传上游人类链 ⇒ 判身份必误伤或误放）。

回合归属记在 **`contextvars`**：人类回合跑在 `msg-worker` 线程、牧笛回合跑在 `flute-poll` 线程，同进程内两条通道可以并发 ⇒ 进程级全局会被并发通道覆盖（收尾落到别人的会话上、或把人类回合的声明当牧笛回合的声明写出）。值随 `run_feishu._run_async` 的 `copy_context()` 跨线程交接；回合类型由 `flute_closure.begin_round`（牧笛回合）/ `begin_human_round`（其余回合；牧笛回合内是空操作）在回合边界置位。

失败形态（重构前）：人类回合里声明收尾照样登记成功（模型收到「✅ 已声明成功」），而那个回合没有写者 ⇒ 下一个回合边界 `clear()` ⇒ **静默失效**（无写出、无告警、无痕）。

### 3.3 闭合型只能声明，不能直发

工具层**本地拒绝**对任何会话直发 `deliver` / `answer` / `done`，并把**正确姿势**作为错误信息返回给模型（引导它改用声明）。

允许直发的是**动作**：开新会话（`task` / `request` / `query`）、跨会话或对第三方投递、通知（`chat`）。

这条把「不要重复交付」从**服务端事后裁决**前移为**客户端结构保证**。

### 3.4 幂等键

- 每条出站消息带稳定 `msg_id`；**重投使用同一个键**
- 收尾的键**跨重试稳定**（由 会话 ＋ 收尾类型 ＋ 内容摘要 派生），不是每次重试新生成
- 与服务端幂等配合：同键只处理一次（不重复落库 / 不重复投递 / 不重复推进状态）⇒ 重投**永远安全**

### 3.5 提问-作答：框架原语

`feedback` ⇄ `reply` 做成**回合内**的提问-作答原语，与人类渠道的提问机制同构：

1. **发起** —— 框架把提问以 `feedback` 发出
2. **挂起** —— 该回合挂起，等对端 `reply`
3. **恢复** —— `reply` 到达 ⇒ **恢复同一回合**，答案作为工具结果返回
4. **降级** —— 等待有**预算**；超时 ⇒ 回合继续（超时语义与人类渠道一致），模型可改判

约束：受 `feedback` 次数上限限制；对端离线是常态，**不得无限挂起**。

#### 3.5.1 状态键必须**折叠成 agent_id**（提问的两条腿要对得上）

「发起」与「解除」是两条腿，落在**同一张跨回合状态表**上：

- 发起腿：`tools/send_message._send_flute`（工具直发 `feedback` 成功后登记「待答」）
- 解除腿：适配器入站（对端 `reply` 到达 ⇒ 按入站 `sender` 解除）

宿主侧的状态表（story 锚点 / 会话表 / 入站类型 / 「待答」面）**一律折成规范对端键**
（`agent_id`）记 —— 适配器入站置位的就是 `agent_id`。所以出站侧**不得拿原始 `target`
当键**：`display_name` / `dm:<A>:<B>` 两种写法下会「登记键 ≠ 解铃键」，后果是
「待答」**永不清除**（可见面变噪声，且回合结算会把同一目标的真实欠账**减掉**）
与会话复用失准。F7 起**再加一维** —— 会话（同一对端多路会话不得互相覆盖，见 §3.5.2）。

判据：`_send_flute` 与适配器**同调一份**实现 —— `shepherd/flute_target.py`
的 `canonical_target(target, self_agent_id=…)`（三种写法 ⇒ 规范键；**认不出的写法
原样返回**，不发明归属；折叠幂等）。适配器的 `FluteAdapter._canonical_target`
只是转发（补上自己的 agent_id —— 只有 `dm:` 形态需要它判哪侧是对端）。

⚠️ **只换状态键**：寻址（URL / 信封 `to` / 飞书桥接显示的名字）仍用原始 `target`。

> 会话维度的「更彻底方向」已由 F7 落地 —— 见 §3.5.2。

#### 3.5.2 状态键必须带**会话维度**（F7 · 同一对端多路会话）

同一对端**可以同时跑多路会话**。只按对端记的状态表在第二路进来时必然覆盖第一路
⇒ 「收尾 / 待答 / 未闭合 / 欠答案落到**最后写入**的那个会话」（错配）。修法与
**Hermes v4.7 已修形态同形**（三条腿，逐条对应）：

1. **会话键带 `conversation_id`** —— 本仓的「会话键」= 一个**回合**（网关处理一条
   入站消息的那一段，串行不重叠）。回合开始处
   `flute_closure.begin_round(peer=…, conversation_id=…)` 置位本轮入站的归属
   （`tools/send_message.note_round_inbound`），出站由
   `tools/send_message.active_conversation` **知道**自己在答哪一路，不再从
   「最后一条入站」里猜；回合结束（`finalize_round`）清归属。
2. **按会话建索引** —— 状态表键 = `(规范对端键, 会话号)`；旧的按对端表**降为
   兜底**（会话未知时才用）。
3. **回投 / 收尾校验归属** —— 「只发交付」闸（`_a2a_intermediate_refusal`）与
   「欠答案」（`query_awaiting_answer`）按**本会话**的入站类型读
   （`inbound_type_for`），不再读「最后一条入站」。

键空间只有一处实现：`shepherd/flute_target.py` 的 `canonical_target` /
`state_key` / `conversation_key` / `looks_like_conversation_id`（适配器、工具腿、
收尾模块**同调一份**，不各折一套）。

⚠️ **统一 WS 帧的会话号读法（#106）**：Flute `9cdb747` 起，入站帧的
`conversation_id` 是**统一会话号**（`cv_…`，只给进度 / 已读回执 / 统一视图）；
状态机会话号（`conv-…`，Flute 状态机 / `flute_conversations` 的主键）只在
`legacy_conversation_id` 里。所有状态机 / 协议 closure 路径（适配器会话表、
`begin_round`、`_finalize_flute_round`、`_pending_query_reply_by_conv`、
`_inbound_type_by_conv`、core 的 Story 绑定 / 熔断 / 唤醒锚点）统一读
`flute_target.state_conversation_id(frame)`（legacy 优先；旧帧只有
`conversation_id` ⇒ 原样退回，行为不变）。拿 `cv_…` 写外发 closure 会被 Flute
409 `conversation_limit`（`flute_conversations` 没有 `cv_…` 行）。

⚠️ 会话号**只认形状**（`conv-…`）：认不出 ⇒ 视作未知 ⇒ 退回按对端的兜底槽，
**不发明会话**（把不相干的线程标识并成同一会话，比覆盖更难查）。会话号字面量只有
`flute_target.CONVERSATION_ID_PREFIX` 一处 —— `tests/test_flute_conversation_scope.py`
有**静默失效防线**：别处再写 `conv-` 字面量即用例失败。

### 3.6 摘除清单

以下旧路径在兼容窗口内**保留但冻结**（不新增条件），窗口结束一并摘除：

- **自动回投判据**：按角度 / 按类型 / 按是否已闭合 / 按归属是否被接手 —— 由「单一写者」整体取代
- **出站类型推断**：最近入站类型 ＋ 全局回落
- **闭合型的类型前提闸**（`_STORY_REQUIRED_TYPES` 里的 `done`、`_CONVERSATION_REQUIRED_TYPES` 里的 `deliver`）：闭合型在**禁直发闸**就被拦下 ⇒ 这两条闸对闭合型**不可达**（保留给仍可直发的动作类型：`task`/`feedback`/`reply` 走 story 闸，`feedback`/`reply` 走会话闸）。旧用例（`tests/test_a2a_protocol_guards.py`、`tests/test_summary_turn.py`）已按新契约改写 —— 不再把闭合型钉在「补 story/会话」这条结构上走不通的路上。

> 判据的替代关系：回投判据回答「第二条腿该不该发」；单一写者把第二条腿**去掉**，问题消失。

### 3.7 拒绝纪律：口径一致 · 状态不改 · 同因刹车

三件事，全部落在工具层 `tools/send_message._send_flute`（A2A 安全闸全链路复查的
F4 / F5 / F6）：

- **F4 · 口径一致**：`_authority_refusal` 的注释不再承诺「分身只能回派活方」这句
  **没有判据在执行**的话。该原则的**可执行内容** = 「不得开新会话 / 不得派发」，
  已由 `may_create_story()` / `may_dispatch()` 落地；`target` 与唤醒方的字面比对
  **刻意不做** —— flow 侧没有可靠单一真源（`origin` 是**透传**的：上游人类发起的
  A2A 链 `origin=feishu:*`）⇒ **半判据比不判更危险**；唯一完全不过闸的 `chat`
  由 `_a2a_intermediate_refusal`（对端在等协议回复时拦下）独立覆盖。口径 = 注释与
  代码一致：本闸只判「开新会话 / 派发」，**不判 target**。
- **F5 · 拒绝不改状态**：「欠答案」标记（`tools/send_message._pending_query_reply`）
  **不再在 `query → answer` 转换处** discard —— 那条路产出的 `answer` 是**收尾**
  ⇒ 闭合型闸必然拒绝 ⇒ 旧行为每次都是「先清标记、后拒绝」。现在唯一清除点 =
  **真的写出**：`flute_closure.mark_written`（只在投递成功后调用）→
  `tools/send_message.clear_pending_query`。被拒 ⇒ 标记仍在；写出成功 ⇒ 才消失；
  写出失败 ⇒ 仍在（下一轮可重投，重投同键）。
- **F6 · 同因连续拒绝刹车**：`_send_flute` 的**每一处**本地拒绝都经
  `_refusal(cause, text)` 出口 —— **同因**（`closure` / `story_missing` /
  `authority.create` / `authority.dispatch` / `intermediate` /
  `conversation_missing` / `system_message`）在**本回合内连续**出现 ⇒ 第 2 次起
  附更强指引（**保留**第 1 次原文，只追加）。计数器 `_refusal_streak` 的作用域 =
  一个回合：由 `flute_closure.begin_round()` 清零 —— **不留长期状态、不跨回合记账**。

> 三条共用一句纪律：**拒绝是可发现的事实，不是可重试的参数问题**。首次文案逐字不变
> （不回归）；只有「同因连续」才升级。

### 3.8 入站：自己发的回声只有一个判据（#62）

服务端会在重连时补发未读消息，其中可能包含**本方自己发出的**那些。适配器必须把它们
当成回声丢掉，否则每一条都会产生一个完整的入站回合（自唤醒 + token 燃烧；实测
90 分钟 5 条）。

判据**只在一处**：`FluteAdapter.is_self_sender(data)`（`plugins/platforms/flute/adapter.py`）。
接收循环以及将来任何入站入口（receipt / 事件）都调它 —— 本仓「同一条规则实现两遍然后
发散」是复发过的病，不接受调用点自己再写一次比较。

两种身份形态都认（老服务端 / 老部署只给后一种）：

- **`sender_uid`**（新服务端）：与本机 uid 比。本机 uid 已知时它是**决定性**判据 ——
  不等就是对端，legacy `sender` 文本不再参与（两套身份空间不混用）。
- **legacy `sender`**（`shepherd:<handle>`）：归一化（去空白 / 转小写 / 去 `shepherd:`
  前缀）后与本机 handle 集合比。集合 = 注册 handle（`identity.handle()`）＋
  `<profile><handle_suffix>`（`identity.default_handle()`）＋ 显式 legacy `agent_id`
  的 handle 段。**精确相等**才算自己，只差一个字符不算 —— 把对端误判成自己等于把
  整条入站链路静音。

命中必须**留痕**：`[flute] dropped self-echo id=<id> (<sender_uid|sender>=…)`。静默
`continue` 正是此前过滤失效无从发现的原因。回声在入站收据之前拦掉 —— 收据只为
「对端到达的帧」负责。

### 3.9 入站：控制帧与未知事件默认不进消息分支（#63）

**事件帧和消息帧共用一条通道**，没有信封（envelope）判别字段。接线前的接收循环只有
两条 event 白名单（`connected` / `protocol_status`），**其余帧一律掉进消息分支** ——
而事件帧没有 `id` / `sender` / `type`，于是每条都换来：一张空收据 + 一条入站审计 +
一次**空 turn**（prompt 组装 + 模型调用）。实测 90 分钟 14 次，全部集中在重连窗口
（正是 `pong` / `sync_complete` / `receipt_ack` 最密的时候），成本隐形、无报错。

现在的判据（`adapter.py` 的 `_CONTROL_EVENTS` / `_LOUD_CONTROL_EVENTS`）：

- **带 `event` 的帧不是消息**（消息由 `id` + `sender` 定义）。
- **已知控制帧**（`pong` / `sync_complete` / `sync_error` / `receipt_ack` / `receipt`）：
  只留**一行**日志后 `continue`；不进 `note_inbound_receipt`、不写入站审计、不派发。
- `sync_error` 是唯一走 **warning** 的控制帧：它意味着重连窗口内的消息**没有补发成功**，
  静默丢掉等于「消息丢了但没人知道」。其余只在 debug 级留痕（默认不输出）。
- **未知 event 默认忽略**（debug 一行后 `continue`）：将来服务端新增 event 不再默认变成
  客户端事故 —— 白名单漏一个就烧一次 token 是不可接受的默认值。
- **消息帧形状校验**：进消息分支前要求 `id` 非空且 `sender` 去空白后非空。缺任一项 ⇒
  一行 warning（带帧自己的 `event` 键，缺失写 `event=<none>`）+ `continue`，**不留
  收据、不写审计、不派发** —— 这条帧不是消息，派发它只会得到 `from=` 空串的入站。
- 顺序不变：`connected` / `protocol_status` → 控制帧与未知事件 → 形状校验 →
  `is_self_sender` → 收据 → 路由。self-echo 判据仍在收据之前、仍在合法消息上判定。

### 3.10 中断回合的收尾补投：声明的持久 outbox（#306 · 0.8.1 已落地）

**问题**：声明状态在 `flute_closure.py` 的模块级 dict 里（进程内、回合级）。
回合边界（唯一写者 `write_declared_closures`）还没跑，进程就被 SIGTERM / 硬杀 ⇒
声明随进程消失、对端永远等不到回执，新进程的可见面也看不到该会话欠一条收尾。
`turn_journal`（runtime 迁移 034）只记回合本体（用户消息 / 工具轨迹 / 部分输出），
不含 `closure_type` / `target` / `body`，从中恢复不出要写什么。

**做法（最小增量）**：runtime 迁移 `037_flute_closure_outbox.sql` 新增
`flute_closure_outbox` 表（`flute_closure.py::CLOSURE_OUTBOX_DDL` 同源自愈，逐句一致），
主键 `(profile_id, peer_key, conversation_id)` —— 与内存声明表同键同语义（同会话最后
一次声明为准）：

- **声明时落库**：网关在回合开始（`GatewayCore._process_for_profile`，拿到 `turn_id`
  之后）把 `(turn_id, profile_id, runtime.db)` 绑进回合上下文（ContextVar，随执行
  线程的 `copy_context()` 交接）；`declare_closure` 看到绑定后把最后一次声明 upsert
  成 `pending`（`attempts=0`、含 `msg_id`）。没有绑定（单测 / 非网关调用）⇒ 纯内存
  行为逐字不变。
- **边界回写**：`write_declared_closures` 写出成功 ⇒ 行标 `delivered`（`msg_id` 必须
  对上，防陈旧边界把新声明标已写）；失败 ⇒ `attempts+1` + `last_error`，行留 `pending`。
- **启动补投**：`flute_closure.replay_pending_closures(deliver, db_path, profile_id)`
  只挑**回合 `interrupted`**（`turn_journal` 联查；回合行缺失也视为可补）的 `pending`
  行，用**同一把** `msg_id`（= `stable_msg_id`，会话＋收尾类型＋正文）幂等补投 ——
  服务端同键只处理一次，重投安全。`run_feishu` 在牧笛适配器启动后起独立线程调用
  （`_replay_pending_closures_on_startup`，失败只留痕，绝不拦启动）。
- **重试有界**：每次补投失败 `attempts+1`；达到 `OUTBOX_MAX_ATTEMPTS`（5）⇒
  `abandoned`，会话放回**未闭合可见面**（下一回合模型看得见还欠收尾）。成功 ⇒ 从可见面
  撤下并标 `delivered`；再跑一次不会重复发。
- **旧数据兼容**：表是纯增量 `CREATE TABLE IF NOT EXISTS`；老 runtime.db 直接补表，
  既有中断回合（无 outbox 行）不被重放、行为不变。已终结行保留 7 天后清理。

### 3.11 会话义务状态的持久读面：谁欠下一步（#307 · 0.8.3）

**问题**：`flute_closure` 的 `_awaiting` / `_unclosed` / `_round_open` 都是模块级 dict
（进程内），`visible_surface()` 只读内存 ⇒ 进程重启即丢：「该会话还欠一条收尾 /
在等对端回话」这件事重启后看不见。迁移 037 的 `flute_closure_outbox` 保存的是**收尾
声明**（`pending` / `delivered` / `abandoned`），没有 `open` / `awaiting_feedback` 这两个
义务状态 —— 不能直接当读面。

**做法（最小增量）**：runtime 迁移 `039_flute_conversation_surface.sql` 新增
`flute_conversation_surface` 表（`flute_surface.py::SURFACE_DDL` 同源自愈，逐句一致），
主键 `(profile_id, peer_key, conversation_id)`（与内存状态表同键同语义 —— 键空间只有
`flute_target.state_key` 一份），索引 `(profile_id, state, updated_at)`。
**一行 = 一个会话当前由谁欠下一步**；状态迁移覆盖 / 删除，不保存历史流水；**不存消息正文**。

- **状态域（三个，唯一一处）**：`open`（回合进行中）、`unclosed`（本方欠收尾）、
  `awaiting_feedback`（已发 `feedback`，等对端 `reply`）；`state` 列带 `CHECK`。
- **写穿（write-through）**：内存仍是热路径与判定来源；状态迁移同时 upsert / delete
  本表 —— `note_open` ⇒ `open`（**不覆盖** `awaiting_feedback`）、`note_awaiting` ⇒
  `awaiting_feedback`（覆盖 `open` / `unclosed`）、`finalize_round` ⇒ 本轮未闭合
  `unclosed`（`reason='no-declaration'`）＋ 已写出 / 已待答的 `open` / 旧 `unclosed` 撤下、
  `mark_written` ⇒ 删行、`clear_awaiting` ⇒ 删 `awaiting_feedback` 行（`unclosed` 不动）、
  `_note_unclosed` / `_clear_unclosed`（启动补投失败 / 成功）⇒ upsert `unclosed` / 删行。
- **`since` / `updated_at` 的口径**：`since` = 进入**当前状态**的时间（同状态重复写不重置，
  状态迁移才重置）；`updated_at` = 最近一次状态迁移时间 —— **不是**精确的
  `last_message_at`（v1 不伪造精确最后消息时间；要审计精确时间另接消息事件源）。
  `story_id` / `reason` 属于**当前状态**（迁移时按新状态取值，不沿用旧状态的原因）。
- **运行时目标（显式，不猜）**：写穿的 `(profile_id, runtime.db)` 来自
  `flute_closure._surface_binding()` —— 显式传入（启动补投路径）> 回合绑定
  （`bind_turn` 的 ContextVar，含 `turn_id`）> 进程级 `configure_runtime(db_path, profile_id)`
  （网关在牧笛启用时置位一次：回合边界的 `note_open` / `finalize_round` / `mark_written`
  与牧笛入站线程的 `clear_awaiting` 都**没有**回合绑定 —— ContextVar 是每线程一份，
  子线程里的绑定不回传调用方）。三者皆无（单测 / 非网关）⇒ 纯内存行为逐字不变。
  `SurfaceStore` 只接受显式 `db_path` ＋ 关键字 `profile_id`，不读全局默认路径。
- **写穿失败只 warning**：不改内存语义、不抛、不阻塞 A2A 会话（与 `_persist_declaration`
  同纪律）；读面可能因此少一行，但日志留痕、不静默。
- **启动回灌**：网关在收尾补投**之后**（同一启动线程）调
  `flute_closure.hydrate_surface(profile_id, db_path)`：`awaiting_feedback` / `unclosed`
  回灌内存（`surface_notice()` 重启后仍可见）；残留 `open` 表示上次进程在回合中中断 ⇒
  转 `unclosed` ＋ `reason='process-restart'`（读面不该永远显示「进行中」）。失败只留痕，
  绝不拦启动。
- **只读 CLI**：`python -m shepherd.cli flute status [--profile NAME] [--json]` ——
  `mode=ro` 打开 `runtime.db`，**不建表、不自愈、不写**；默认 profile =
  `SHEPHERD_PROFILE` / `default`，`--profile` 显式指定；不提供跨 profile 聚合。
  输出 `peer` / `conversation_id` / `state` / `next_speaker` / `since` / `updated_at` /
  `story_id` / `reason`（`updated_at` 升序，最久的义务在前）；`next_speaker` 派生：
  `awaiting_feedback` ⇒ `peer`，`unclosed` / `open` ⇒ `self`。空结果打印
  `no open conversations` 并退 0；表缺失 / 库不在 / 读失败 ⇒ `[flute_surface_unavailable]`
  ＋ 非零退出（不静默当空）。不输出消息正文、不解析 `flute.db`。
- **v1 不做**：HTTP endpoint、模型工具、解析 `flute.db`、自动过期（长时间静默的
  `awaiting_feedback` 保留可见性，CLI 显示 `since` 供判断）、精确 `last_message_at`；
  `surface_notice()` 注入行为逐字不变。
- **旧数据兼容**：表是纯增量 `CREATE TABLE IF NOT EXISTS`；老 runtime.db 首次写穿时
  补表；既有进程内存行为不变。

**验收（`tests/test_flute_conversation_surface.py`）**：状态迁移后行状态 / 时间 / 原因正确；
`mark_written` / `clear_awaiting` 后行删除；重启回灌（含 `open → unclosed` ＋
`process-restart`）后 CLI 仍能读到、`surface_notice()` 仍显示；多 profile 隔离（A 的行
不出现在 B 的读面 / 回灌里）；CLI 的 JSON 字段与排序、空结果、表缺失、只读连接、
不输出消息正文；迁移 039 与自愈 DDL 逐句一致 ＋ 版本序列连续断言；写穿失败只 warning、
不改内存语义；网关启动接线（`configure_runtime` → 补投 → 回灌的次序）；既有
`tests/test_flute_closure_durability.py` / `tests/test_flute_conversation_scope.py` /
`tests/test_flute_target_key.py` 不回归。

---

## 四、边界与不变量

- **人类渠道行为与观感不变**（含人类渠道的提问机制）
- **对端不因非收尾消息被唤醒**（不制造额外的 inbound 回合）
- **会话状态的权威在服务端**，本地状态只是缓存（回执写入，可作废重取）
- **已关闭的会话不得再被推进**（含绕过状态机的类型）
- **归属（分身/本体）语义保留**：本体接手 = 收尾写者转移；只有中继成功才转移，无锚点一律保留原写者

---

## 五、验证方式

**回归**（先跑，确认没碰坏既有行为）：

```
python -m pytest tests/test_flute_closure_discipline.py tests/test_flute_story_anchor.py -q
```

**回声判据（#62）**：

```
python -m pytest tests/test_flute_self_echo.py tests/test_flute_inbound_receipt.py -q
```

覆盖：`sender_uid` 命中 / 不命中、legacy `sender` 命中 / 差一字符不命中、接收循环
必须调用统一判据（spy）、以及「重连补发自己的消息 ⇒ 0 个 inbound turn」。

**控制帧与未知事件（#63）**：

```
python -m pytest tests/test_flute_control_frames.py -q
```

覆盖：5 个控制帧各自 0 派发 / 0 收据 / 0 审计 / 恰好一行日志（`sync_error` 为 warning）、
未知 event（`heartbeat_v2`）不派发、缺 `id` / 缺 `sender` 的帧一行 warning 后拒掉、
`connected` / `protocol_status` 行为不变、混合帧序列派发次数 == 消息帧数。

**新增用例**（命名随实现，落在 `tests/`）逐条对应本节的设计：

1. 声明 ⇒ 出站**恰好一条**；同回合直发闭合型 ⇒ **本地拒绝**（有码、有理由）
2. 无声明 ⇒ **不出站**，且会话在未闭合可见面上
3. 收尾失败重投 N 次（同 `msg_id`）⇒ 对端只收到一条
4. 提问原语：`feedback` 发出后回合挂起，`reply` 到达恢复同一回合；超时 ⇒ 降级且有留痕
5. 人类渠道回归：回合末文本照旧投递（不被新逻辑影响）

**文档一致性**：`bash scripts/check-docs.sh`（相对链接零死链、代码路径引用可解析）。

---

## 六、落地顺序

1. 收尾单一写者 ＋ 禁直发闭合型（先拿住「不双写」）—— **本轮已落地**（见 §七）
2. 幂等键（拿住「可重投」）—— **本轮已落地**（见 §七）
3. 提问-作答原语（挂起/恢复）—— **本轮落「异步待答形态」**（见 §七末）；回合内挂起/恢复见后续卡
4. 摘除旧判据（兼容窗口结束）

---

## 七、落地进展 · What ships in this repo now

实现位置（本仓）：

- 状态与判据：`src/shepherd/flute_closure.py`（声明表 / 待答面 / 未闭合可见面 / 幂等键 / 单一写者）
- 模型入口：`src/shepherd/tools/declare_closure.py`（工具 `declare_closure`，登记在 `src/shepherd/core/loop.py`）
- 禁直发：`src/shepherd/tools/send_message.py` 的 `_send_flute`（闸取真源 `flute_closure.DIRECT_SEND_TYPES`）
- 规范键（状态键折叠）：`src/shepherd/flute_target.py` 的 `canonical_target`（适配器与工具腿**同调一份**，见 §3.5.1）
- 回合边界写者：`src/shepherd/gateway/run_feishu.py` 的 `_finalize_flute_round`（在 `process()` 返回后调一次）
- 投递透传：`src/shepherd/gateway/delivery.py` 的 `platform_payload`（能力探测后透传，适配器不支持 ⇒ 不传）
- 适配器：`src/shepherd/plugins/platforms/flute/adapter.py` 的 `send_message(platform_payload=…)`（**声明路径：不推断**）
- 会话状态读面（#307）：`src/shepherd/flute_surface.py`（表自愈 DDL ／ `SurfaceStore` 写穿仓库 ／ `read_surface` 只读查询）
  ＋ `src/shepherd/flute_closure.py`（写穿 / `hydrate_surface` 回灌）
  ＋ `src/shepherd/migrations-runtime/039_flute_conversation_surface.sql`
  ＋ `src/shepherd/cli.py` 的 `flute status` 子命令

对照设计（§三）逐条：

| 设计条目 | 落地证据 |
|---|---|
| 3.1 收尾走框架投递（单一写者） | `_finalize_flute_round` → 投递引擎 → 适配器声明路径；回合末文本回投对 A2A 已由 `_flute_reply_disposition` 无条件抑制 ⇒ A2A 回合末只有这一个写者 |
| 3.2 声明制 | `declare_closure` 工具（`deliver` / `answer`；`done` 按别名归一）；同目标**最后一次为准**；**无声明 ⇒ 不出站**且进未闭合可见面 |
| 3.3 闭合型只能声明 | `_send_flute` 对 `deliver` / `done` / `answer` **本地拒绝**并返回正确姿势（含 `query→answer` 这条旧路） |
| 3.4 幂等键 | `stable_msg_id(会话, 类型, 正文)` ⇒ 出站信封带 `msg_id`（协议侧 `idempotency_key`），**跨重试稳定** |
| 3.5 提问-作答（本轮） | **异步待答形态**：`feedback` 发出 ⇒ 标「待答」并可见（可查 ＋ 注入下一轮上下文）；对端 `reply` 到达 ⇒ 解除，本回合继续处理。**回合内挂起/恢复（阻塞等 reply）见后续卡** |
| 3.6 摘除清单 | **保留但冻结**：适配器的「入站类型推断」与旧回投判据一行未加、一行未改（守门用例见下） |
| 3.7 拒绝纪律（F4 / F5 / F6） | F4：`_authority_refusal` 注释与代码一致（只判开新会话 / 派发，不判 target）；F5：`_pending_query_reply` 只在 `flute_closure.mark_written`（真写出）清除；F6：每处本地拒绝经 `_refusal(cause, text)`，同因连续第 2 次起加强指引，计数器由 `begin_round` 清零 |
| 3.5.2 会话维度（F7） | 状态键 = `(规范对端键, 会话号)`（`flute_target.state_key` / `conversation_key`）；回合开始 `begin_round(peer=…, conversation_id=…)` 置位归属，出站经 `active_conversation` 取本回合会话（不落最后写入者）；「只发交付」闸与「欠答案」按 `inbound_type_for` / `query_awaiting_answer` 读本会话；`conv-` 形状只有 `CONVERSATION_ID_PREFIX` 一处 |
| 3.11 会话义务状态读面（#307） | `flute_conversation_surface`（迁移 039 ＋ `flute_surface.py::SURFACE_DDL` 同源自愈）写穿 `note_open` / `note_awaiting` / `finalize_round` / `mark_written` / `clear_awaiting` / `_note_unclosed` / `_clear_unclosed`；网关启动补投后 `hydrate_surface` 回灌（残留 `open` 转 `unclosed` ＋ `process-restart`）；只读 CLI `shepherd flute status [--profile] [--json]`（`mode=ro`，不建表） |

可见面（可查 ＋ 注入）：`flute_closure.visible_surface()`（待答 / 未闭合两张表）＋
适配器 `closure_notice()`（入站解析时一行注入，同一份可见面只注入一次）。

**禁直发的次序**（本轮定稿）：闭合型闸在**归一化之后、任何状态改动之前** ——
`query→answer` 这条旧路产出的也是收尾，同样走到本闸；拒绝时**一行状态都不改**
（不生成 conv、不落锚点）。因此「缺 story_id / conversation_id」这两条既有闸对闭合型
**不可达**：正确姿势是 `declare_closure`，不是去补一条结构上走不通的前提（见 §3.6）。

**本轮不做**（有意为之，见后续卡）：回合内挂起/恢复（阻塞等 `reply`，带预算与降级）、
出站类型推断的**摘除**（兼容窗口未结束，冻结不等于已删）。

---

## 八、验证方式（本轮实现）

```
python -m pytest tests/test_flute_delivery_ownership.py tests/test_flute_closure_discipline.py \
                 tests/test_flute_story_anchor.py tests/test_flow_bound_story_no_reask.py \
                 tests/test_flute_target_key.py tests/test_flute_conversation_scope.py -q
```

`tests/test_flute_delivery_ownership.py` 逐条对应 §五 的新增用例：
单一写者（同回合每会话恰好一条）、声明制（有/无/多次）、禁直发闭合型（三种类型 + 旧
`query→answer` 路）、幂等键同键重投、待答面（feedback ⇒ 可见；reply ⇒ 解除）、
端到端协议事实透传（真投递引擎 + 真适配器）与能力回落（适配器不认识 `platform_payload`）。

`tests/test_flute_target_key.py` 钉 §3.5.1 的**规范键**：显示名 / 频道号两种写法
登记「待答」⇒ 都被 `agent_id` 解除（含**端到端**：工具腿登记 → 适配器入站 `reply` 帧
解除）；认不出的写法**原样**进表（不发明归属、折叠幂等）；同对端两种写法落同一把键
且不误伤别的对端；两条腿同调 `shepherd.flute_target`（换掉实现 ⇒ 两边结果一起换）。
注册库用**临时** sqlite（`flute_target.get_flute_db_path` 注入点），出站 HTTP 与飞书桥接全桩掉。

§3.7 的拒绝纪律各有定向用例：`tests/test_flute_delivery_ownership.py` 的
「被拒 ⇒ 欠答案标记仍在 / 写出成功才消失 / 写出失败仍在」三条（F5）；
`tests/test_a2a_protocol_guards.py` 的「第 1 次原样、第 2 次同因加强指引」「换因由从头算」
「回合边界清零」三条（F6）。F4 是**口径**（注释与代码一致），由 `_authority_refusal`
的 docstring 承担，无新增行为用例。

**既有用例（按新契约改写，非静默丢弃）**：`tests/test_a2a_protocol_guards.py`（`done`
从 story 闸移出、会话闸改用仍可直发的 `reply`，并新增「闭合型在最前面被拒」三条）、
`tests/test_summary_turn.py`（409 归因改用 `reply`）、`tests/test_flute_plugin_boundary.py`
（回合边界的真函数体并入受控命名空间）。投递归属的**进程级状态**由
`tests/conftest.py` 的 autouse 夹具逐条清空（跨用例不串味 —— 否则一个用例发出的
`feedback` 会把 `[flute-closure]` 注入行漏进别的用例的入站正文）。

`tests/test_flute_conversation_scope.py` 钉 §3.5.2 的**会话维度**（F7）：同一对端
两路会话并存（入站类型 / story 锚点 / 待答 / 欠答案互不覆盖）；收尾与出站回投落到
**本回合**那一路（不是最后写入者）；回合边界清归属（下一回合不继承）；「只发交付」闸
与「欠答案」按本会话读；键空间只有一处实现（`conv-` 字面量出现在别处即用例失败）。

§3.2.1 的**回合类型**（声明的有效范围）钉在
`tests/test_flute_delivery_ownership.py` 末尾一节：牧笛回合声明成立；
**人类回合 ⇒ `RoundRefusal` ＋ 一条都不登记**（`RoundRefusal` 与「参数写错」分成
两类错误 ⇒ 工具层还的姿势不同），工具层在人类回合**不得**回「✅ 已声明」；
跨回合没写出的声明**不得静默消失**（回合边界清它时留 ⚠️ 痕，也不得被下一个回合
当自己的写出）；**归属校验** —— 另一条通道（另一线程）开人类回合**翻不掉**本轮的
牧笛回合判定、跨线程 `copy_context()` 交接后判据仍读本上下文、牧笛回合里调
`begin_human_round` 是**空操作**（那正是网关管线与执行内核两处**无条件**调它的前提）。

**会话义务状态的持久读面（#307 · §3.11）**：`tests/test_flute_conversation_surface.py`

```
python -m pytest tests/test_flute_conversation_surface.py \
                 tests/test_flute_closure_durability.py \
                 tests/test_flute_conversation_scope.py \
                 tests/test_flute_target_key.py -q
```

覆盖：写穿的状态迁移（`open` / `awaiting_feedback` / `unclosed`）与删除（`mark_written`
/ `clear_awaiting`）、`note_open` 不覆盖 `awaiting_feedback`、`since` 只在状态迁移时重置；
重启回灌（`awaiting_feedback` / `unclosed` 回灌后 `surface_notice()` 仍显示；残留 `open`
转 `unclosed` ＋ `reason='process-restart'`）；多 profile 隔离；只读 CLI（JSON 字段与
`updated_at` 升序、`next_speaker` 派生、空结果退 0、表缺失 / 库不在非零退出、只读连接
不建表、不输出消息正文、不碰 `flute.db`）；迁移 039 与 `SURFACE_DDL` 逐句一致 ＋ 版本
序列连续断言；写穿失败只 warning（内存语义不变、收尾照常投递）；网关启动接线
（`configure_runtime` → 补投 → 回灌的次序，回灌失败不拦启动）。

### 8.1 跨实现一致性向量：vendored 快照与刷新流程

投递归属的判据不只在本仓：协议侧是**两侧共同的上游**，一份**跨实现一致性向量清单**
（每条向量 = 场景 → 期望出站 / 期望拒绝 / 期望留痕）在三个实现上跑**同一份**清单
（`tests/test_delivery_ownership_vectors.py`）。清单真源在对端契约仓（牧笛仓库 `shepherd-flute`）
的 `tests/delivery_ownership_vectors.py`。

**为什么要快照**：CI 上没有并列的对端 checkout ⇒ 这个文件此前**恒 skip** ——「零覆盖的假安全」：
一条都没跑，却被算作通过。把清单 **vendored** 进本仓（`tests/vendor/delivery_ownership_vectors.py`），
CI 才真跑这份契约。

**装载优先级**（`_load_vectors()`，三档，**先命中先用**）：

1. `FLUTE_PROTOCOL_VECTORS`（环境变量，绝对路径）—— **live 真源**：开发期跑上游最新版走这一档；
2. `tests/vendor/delivery_ownership_vectors.py` —— **默认档**：CI 与本地**同跑一份快照**；
3. 并列的牧笛仓库（`../shepherd-flute/tests/…`）—— 没有快照时的兜底。

三档全落空 ⇒ **夹具级** skip（只摘掉真正需要清单的用例，原因随 `-rs` 可见）；文件里**不依赖
清单**的用例在任何环境下照跑（模块级 skip 会让整个文件在收集期消失，覆盖归零）。

**刷新流程**（谁触发 / 怎么取 / 怎么核）：

- **谁触发**：上游清单变更时（对端契约仓的向量有增删改，或条款覆盖变化）。刷新是**显式动作**
  —— 快照不会随上游自动更新（见下面「残余风险」）。
- **怎么取**：取上游该文件的原样字节，**不重排 / 不格式化 / 不改一个字**；更新快照文件头的
  「快照锚点」（源提交的描述性定位）、「抓取日期」与「正文 sha256」，并同步更新
  `tests/test_delivery_ownership_vectors.py` 的 `VENDORED_PAYLOAD_SHA256`（**两处一起改**：
  正文与 pin 只改一处，自校验用例即红）。
- **怎么核**：

  ```
  python -m pytest tests/test_delivery_ownership_vectors.py -q -rs
  ```

  清单非空 ＋ 必需条款覆盖齐 ＋ 向量全绿 ＋ 快照正文哈希与 pin 一致 ⇒ 快照可信。哈希的用途是
  **完整性校验**（防手改 / 腐坏 / 静默过期），**不是历史定位** —— 它答「快照有没有被动过」，
  不答「这是哪一次提交」。
- **残余风险（已知并接受）**：快照**不会**自动发现上游变更 ⇒ 可能过期而无人知。处置 = 上面的
  刷新流程；等真出现「快照过期未被发现」的实例再升级（只读 token / 跨仓 checkout 会引入 CI
  密钥管理与跨仓耦合，收益不抵成本）。

⚠️ **公开性评估结论（2026-10-09）**：本仓与快照源仓（牧笛仓）**同日转为公开**，两仓同一
许可（MIT）⇒ 快照携带对端契约内容**不构成跨仓泄露**（正文逐字节来自对端仓同名文件，源仓
公开后同文可见）。同一条提醒写在快照文件头，**刷新时不得删除** —— 刷新要按同一条判据重新
评估「两仓是否仍同为公开且同许可」，若否，须改为不携带对端内容的替代形态。
