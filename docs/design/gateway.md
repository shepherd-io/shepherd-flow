# 网关与消息管线

> 框架的消息入口层：多平台接入、身份与会话解析、流程触发、上下文装配、Agent 路由与响应投递。
> **面向读者**：接入新平台的贡献者、修改消息管线或会话逻辑的贡献者。
> **前置阅读**：[架构总览](../architecture.md)。**相关**：[回执与状态表达](ack-and-status.md)、[适配器契约](../contracts/adapter-contract.md)（🚧）、[流程引擎](flow-engine.md)（🚧）

---

## 一、定位与设计取向

网关把「平台差异」收敛在一个边界内：**平台适配器负责说各自的语言，网关核心只处理统一的消息语义**。

四条取向：

1. **平台差异下沉到适配器**：签名校验、事件解析、消息发送、平台能力差异全部在适配器内解决；核心只依赖统一数据结构
2. **Profile 隔离部署**：每个 agent profile 拥有独立的网关进程、独立配置与独立平台凭据；一个 profile 的适配器异常不影响其他
3. **消息处理与接入解耦**：接入层收到事件后立即确认（去重 + 入站标记），处理在后台任务中执行，长任务不阻塞接入通道
4. **能力按方法存在协商**：平台支持什么（表情回执、卡片、富文本），由适配器是否实现对应方法决定，核心不维护平台能力清单

### 部署形态

| 形态 | 进程与凭据 | 适用场景 |
|---|---|---|
| 独立部署（当前形态） | 每个 profile 一个网关进程、一套平台凭据 | 故障隔离、按团队/Agent 独立运维 |
| 共享部署（设计选项） | 一个进程服务多个 profile，按消息提及分发 | 个人/小团队单应用快速起步 |

两种形态共用同一套核心代码，差异只体现在「消息归属哪一个 profile」的路由判定上。

### 启动就绪播报：语义是「网关已就绪」

「网关已重启完成」这一类消息过去由 systemd `ExecStartPost` 的外部脚本**直发**：它只
证明「进程被拉起来了」，既不证明网关可用，也不证明平台连通（平台状态还是脚本里写死
的）。现在的语义是**网关已就绪**，两侧分工：

- **主路径（网关自己发）**：飞书长连接建立（SDK 的 `connected to …` 日志）**且**
  通信适配器收到握手帧（`on_connected` 回调）之后，网关经**投递层**把播报发到
  `deployment.home_channel.feishu_chat_id` —— 与「网关 → 人类」同一出口，出站身份、
  `system_message_log` 登记与审计照旧生效。一次性闸保证重复信号（平台重投、重连后的
  二次握手）**不双发**；发送异常**一律吞掉**，播报失败绝不能让网关起不来。
- **兜底（`scripts/startup_notify.py`）**：轮询就绪标记文件
  `profiles/<id>/gateway.ready.json`（最长 `SHEPHERD_STARTUP_NOTIFY_TIMEOUT` 秒，
  缺省 120）。就绪 ⇒ **不发**（主路径已发，避免双发）；超时 ⇒ 发**告警版**，平台
  状态取自标记里**已经拿到**的最后阶段（卡在哪一步必须看得见），绝不发「成功」。
- **回滚**：`SHEPHERD_STARTUP_NOTIFY_LEGACY=1` 回到改造前行为（盲等 + 脚本直发）。

判据、标记文件与文案渲染集中在 `src/shepherd/readiness.py`：主路径与兜底路径**共用
同一套文案**，两侧不会各说各话。标记文件同时是排查现场 —— 里面有真实的平台状态、
启动用时与 PID；网关每次启动都会重写它，兜底脚本再按「PID 存活 + 落盘够新」判新鲜度，
挡掉上一次运行的残留。

**消息形态**（用户裁定 · 恢复旧格式）：头部 `{icon} {name}网关已重启完成（{elapsed}）`，
正文三行 —— `档案 / 平台 / 时间`；平台的**就绪**措辞是「正常」（状态取自快照，只在
该平台真的就绪时才这么说，不是旧脚本那种写死）。`{time}` 取**就绪时刻**（北京时间）；
PID 不进这条消息 —— 它留在就绪标记与超时告警里。

⚠️ 行首横杆用 **U+2011 不换行连字符**，不要写成 ASCII `-`：渲染层
`gateway/markdown_compat.py::to_post_format` 会把行首 `- ` 主动换成子弹点 `•`，
而 U+2011 不在 markdown 列表语法里 ⇒ 原样显示成横杆。（该渲染层每行都做
`strip()`，所以行首空格留不住 —— 横杆必然贴最左，这与改造前的旧消息一致。）

---

## 二、消息完整生命周期

一条外部消息的九步处理链路：

```
平台事件到达
   │
   ▼
① 接入接收        平台回调/长连接/标准输入 → 适配器构造统一消息
② 认证验证        签名校验、令牌验证（适配器内实现）
③ 去重与标记      按平台消息 ID 去重；入站消息标记 in-flight
④ 用户识别        平台用户标识 → 统一 user_id
⑤ 会话定位        user_id + chat_id → 会话（复用或新建）
⑥ 即时命令分流    /前缀 的指令由框架层直接响应，不进 Agent 循环
⑦ 收到回执        按策略给出"已收到"反馈（见 ack-and-status）
⑧ 上下文组装      系统提示 + 记忆注入 + 技能注入 + 历史 + 当前消息
⑨ Agent 处理      循环推理与工具调用 → 产出经循环后守卫校验
   │
   ▼
⑩ 响应投递        按内容类型选择发送方式；记录投递结果
⑪ 收尾落库        标记处理完成、写入会话与记忆层
```

**为什么去重和落库要分开**：入站即写库会让「框架收到但没处理完」的消息在崩溃重启后被平台重投时被误判为已处理（用户永远等不到回复）；因此入站只做内存标记，**处理完成才落库**——崩溃重投可以重新处理，不丢消息。

---

## 三、适配器契约

### 3.1 统一数据结构

适配器把平台事件翻译成三种统一结构：

- **`InboundMessage`** — 入站消息：平台、消息 ID、统一用户 ID、会话 ID、会话类型、正文、内容类型、提及列表、被回复消息、原始负载、时间戳
- **`PlatformUser`** — 平台用户标识（用于映射到统一 `user_id`）
- **`SendResult`** — 发送结果：成功与否、平台返回的消息/反应 ID、错误信息

### 3.2 适配器接口

`PlatformAdapter` 抽象基类定义必备能力：

- `verify_request` — 验证请求合法性（签名/令牌）
- `extract_message` — 从原始请求提取统一消息
- `extract_user` — 识别用户
- `send_message(target, content, msg_type)` — 发送消息
- `send_reaction(message_id, emoji)` — 附加表情（返回 `SendResult`，携带平台反应 ID）
- `platform_name` — 平台标识

除上述必备方法外，**平台自带长连接时**还有一组**可选**的生命周期方法（基类给默认实现，未覆写的平台零改动）：

- `async run()` — 跑适配器**自带**的连接循环（握手、重连退避、看门狗、断连处置全在内部）
- `async stop()` — 请求停止 `run()`（**请求**语义，宿主不写适配器私有状态）
- `stats()` — 运行状态快照（状态页 / 排查用）

网关驱动它的方式只有两句：`run_adapter_in_thread(adapter)` 与 `await adapter.stop()`。网关**不得**访问 `adapter._` 私有成员，也不替适配器挑传输库。连接由网关持有的 SDK 客户端驱动（飞书）或没有长连接的平台（CLI），基类默认实现即正确行为。契约与停机纪律见[适配器契约](../contracts/adapter-contract.md) §4.2。

### 3.3 可选能力：处理状态钩子

基类额外提供两个**默认空实现**的钩子，供平台表达处理状态：

- `on_processing_start(inbound)` — 收到消息（如附加「正在输入」表情）
- `on_processing_complete(inbound, outcome)` — 处理结束（移除标记；失败时附失败徽章）

**方法存在即启用，缺省即降级**：不实现的平台零成本静默，不受影响。钩子异常被编排层吞掉——反馈是体验增强，不能成为消息通路的新故障点。详见[回执与状态表达](ack-and-status.md)。

### 3.4 现有实现

| 适配器 | 接入方式 | 特点 |
|---|---|---|
| 飞书 | 事件长连接 + 卡片回调 | 文本/富文本/卡片、表情反应、文档链接、审批卡交互 |
| CLI | 标准输入 | 本地交互，无认证 |
| A2A（智能体间） | 平台消息通道 | 智能体间任务与消息传递，含消息类型状态机 |

接入新平台 = 实现 `PlatformAdapter` 并（可选）覆盖状态钩子，**不需要修改核心**。

### 3.5 只读查询：读"已经发出去的消息"

排障与对账经常需要回答一个**平台侧的事实**问题：*那条消息到底长什么样、有没有被改写过？*
——例：客户端那个「已编辑 / Edited」灰标到底是什么、工具进度消息实际发了几条、切了几次组。
这不该靠肉眼或推断，所以把能力落在适配器上（**只读，不发送、不编辑、不删除**）：

- `FeishuAdapter.list_messages(chat_id, *, start_time, end_time, page_size, max_pages)`
  ⇒ 归一化记录：`message_id / msg_type / create_time / update_time / updated / deleted /
  sender_type / text`（时间戳统一到**秒**；正文按 `msg_type` 提取）
- 前置条件（平台口径）：应用需 `im:message:readonly`（或 `im:message`），**且机器人须在会话内**；
  失败**不静默** —— 抛 `RuntimeError` 带上原始 `code/msg` 与权限提示
- 脚本壳：`scripts/feishu-message-audit.py`（按实例/会话/时间窗捞消息并判定，见其 `--help`）

**两个信号不可混为一谈（实测校准，2026-09-28）**：

| 信号 | 含义 | 可信度 |
|---|---|---|
| `update_time - create_time ≥ 3s` | 内容被**改写**（进度消息实测 +4s ~ +91s；39 行的进度消息跨 67s） | **可靠判据** |
| 时间戳推进 1~2s，或 `updated == true` | "这条消息被动过"——**含网关给入站消息加/删表情回应**（回执），与内容无关 | **不可单独当判据** |

跨端查证：把同一条进度消息的**正文从 API 取回来**（`--json`）——正文里**没有**「已编辑 / Edited」
字样（25 条实测 0 命中），所以那个灰标**不是**消息内容、也不是我们或模型塞进去的；
它是平台客户端对「内容被改写过的消息」的**渲染**（正文替换完再把标签元素画出来，
所以看起来"最后被塞进去、单独闪一下"）。

**客户端「已编辑」灰标**的成因因此明确：它由平台自动加在**内容被改写过**的消息上，
**文案语言随客户端界面语言**（服务端不可控）。工具进度是"先发一条、再持续改写"
⇒ 必然带标；一次发完的消息（结论 / 单条通知）不带 ⇒ 就是"有时有、有时没有"的来源。

### 3.6 入站附件：图片引用与入站下载（Feishu）

飞书把「文字 + 图片」以 `post` 送达（`{"tag": "img", "image_key": …}`），纯图片是
`msg_type=image`（`{"image_key": …}`）。两者都只带 key；以前被渲染成字面量
`[图片]` / `[图片 / Image]`，key 被丢掉 ⇒ agent 拿不到附件。现在有两道防线
（实现：`src/shepherd/gateway/feishu_adapter.py`）：

- **可操作引用**：有合法 key 时渲染 `[图片 image_key=<key>]`（无 key / key 形态非法
  ⇒ 逐字保持旧占位符）。`file` / `audio` / `media` 同理补 `file_key`
  （`[文件: 名字 (file_key=…)]`），无 key 时文本行为不变。
- **入站下载**：`extract_message` 按文本里的引用调
  `GET /im/v1/messages/{message_id}/resources/{image_key}?type=image`
  （权限与 `list_messages` 同档：`im:message:readonly` / `im:message`；机器人与消息
  须在同一会话内），落盘到
  `<workspace>/scratch/inbound-attachments/feishu/<message_id>/<image_key><ext>`
  （扩展名取自响应 `Content-Type`），并把本地路径以清单块附在消息末尾
  （`[入站图片附件 / Inbound image attachments]`）。`file` / `audio` / `media`
  目前只保留引用，不下载。
- **引用必须是纯文本**：网关的前缀注入（`_prepend_user_message`）会把 `post` 重写成
  `text` 再交给 `extract_message` —— 用同一形态的正则回读（`_INBOUND_IMAGE_REF_RE`）
  才能穿过这次重写；被引用消息（`[引用]`）里的图片不在这条消息的资源里，不参与下载。
- **限制与失败策略**（常量在 `feishu_adapter.py`）：单张上限 20 MB（边读边计数、
  立即中止并删半成品）、单张总超时 10s、单条消息总预算 20s、单条最多 10 张。
  失败 / 超时 / 鉴权失败 / 「200 却回 JSON」一律写进清单（`获取失败: <原因>`），
  **原文与引用保留、消息不丢**；token 不进消息、不进日志。
- **落盘位置**：网关管理的临时区（`scratch/inbound-attachments/…`，不是任务 /
  智能体 owner 的 scratch）—— 不参与智能体完成闸门；TTL 清扫
  （`shepherd workspace scratch sweep --apply`）会按 `scratch` 24h 过期移进隔离区。
- **重投复用**：同一 `message_id` 重投时已落盘的文件直接复用，不重复下载。

---

## 四、网关核心组件

- **`GatewayCore`** — 管线编排：认证 → 路由 → 上下文 → Agent 处理 → 投递；用 `try/finally` 保证处理状态钩子恰好一次（见 ack-and-status）
- **`SessionManager`** — 会话生命周期：按 `user_id + chat_id` 复用近期活跃会话，超时或显式结束则封存；会话封存触发记忆层的入库判断
- **`AgentRouter`** — 消息归属判定：独立部署直接返回本进程 profile；共享部署按提及列表或用户绑定选择目标 profile
- **`ContextAssembler`** — 上下文装配：人格基底 + 技能索引/注入 + 记忆注入 + 最近对话 + 工具定义 + 输出规范，受 Token 预算约束（见[会话与记忆](session-and-memory.md)🚧）
- **`DeliveryEngine`** — 投递：按**消息分层 `kind`** 决定形态（`framework_event` ⇒ post+md ／ `tool_progress` ⇒ text ／ `response` ⇒ 按内容自动），必要时分段，记录投递结果并落 `kind` 审计
- **`MarkdownCompat`** — 输出兼容检查：检测回复中的平台不支持语法（如表格）并给出告警

### 4.1 消息形态分层（`kind` ⇒ 形态）

出站只有一条路：**所有消息经投递层**，形态由 `kind` 决定（调用方**不自己选** `msg_type`）。
规范：`design-message-visual-tiers-v1.0`（§二/§三/§四）。

| 层 | 定义 | 形态 |
|---|---|---|
| `framework_event` | **系统决策**导致的持久对象变更（建/绑/推进/归档 Story…） | `post` + `md`（高辨识） |
| `tool_progress` | 运行中的**过程**信息（📁 项目: ／ 💻 终端: ／ ⏳ 处理中…） | `text`（**不升级**） |
| `response` | Agent 回复正文 | 按内容自动（`detect_markdown`） |

判据：**「它改变了系统的持久状态吗？」** 是 ⇒ 框架事件；否 ⇒ 工具进度。
短暂但**要求用户回应**的提示（审批卡、确认反问）按框架事件处理。

- 框架事件文案固定**四要素**：发生了什么 ＋ 关键事实 ＋ ⚠️ 影响（是否接管会话焦点）＋ 你可以（决策点 ＋ **撤销入口**）
  - 例外（2026-11-30 用户裁定）：**阶段推进/完成**（`advanced` / `advance_rejected` / `advance_all_done` / `completed`）只保留「发生了什么」；焦点/下一步提示由回复卡片承载，不再重复。
  - 标识（2026-11-30 用户裁定）：最终出站**不再追加「（框架事件）」后缀** —— `需求 Xx` / `BUG Xx` 这类带 Issue 编号的格式本身就是判别标记。配置 `gateway.issue_url_template`（或环境变量 `SHEPHERD_ISSUE_URL_TEMPLATE`，模板须含 `{id}`）后，标识渲染为 Markdown 链接；未配置 ⇒ 纯文本。实现见 `gateway/issue_display.py`，只在 `DeliveryEngine` 的最终框架事件出站文本上生效。
- 🔴 **禁止 Markdown 表格**（`|` 在飞书会被降级 ⇒ 全篇格式丢失）
- 已声明的例外：关停通知（进程退出期裸 HTTP）与审批卡（`interactive`，不进三类）
- 源码级约束：`run_feishu.py` 内**不得**出现 `*.send_message(...)` 直调，见 `tests/test_message_visual_tiers.py`

### 4.2 指令注册表：`/help` 的唯一真源

`gateway/commands.py` 的 `COMMANDS` 是「有哪些 `/xxx` 指令」的唯一真源：`/help` 正文、`needs_human`（人类专属）标注、后续闸门都从它取，任何地方不得再手写指令清单。

- **别名是注册表字段，不是第二份判定**：同一分支的兼容写法（`/accept`、`/done` 之于 `/验收`）登记为 `Command.aliases`，`/help` 渲染时跟在主名同一行（不另起行 —— 否则看起来是三条独立指令）。别名散落在 `startswith((...))` 里会导致「用户能用、`/help` 看不见、闸门取不到」。
- **双向守卫**（`tests/test_command_registry.py`）：源码里出现的每个指令字面量必须是某条的**主名或别名**；反之注册表里的主名/别名也必须在源码里找得到判定。计数 = 主名数 + 别名数。字面量形态含汉字开头（`/验收`、`/完成` 是真实指令），只看 `[a-z]` 会让它们落在守卫视野外。
- **声明式 `needs_human`**：人类专属指令（重启/中断/Home Channel/风暴解除/验收）在表里标注；验收天然属于此类 —— 结论必须由人在授权卡上落，智能体不得代发。本次只在 `/help` 标注，分支行为逐字不变。

---

## 五、流程触发与循环后守卫

### 5.1 Flow Enforcer：关键词触发的流程注入

消息进入 Agent 之前，`flow_enforcer.py` 用规则扫描正文：

- 规则是「模式 → 动作」：匹配到关键词即执行动作
- 动作有两类：**注入技能**（把对应技能的指令注入本轮上下文）与**触发流程**（按流程模板引导 Agent 逐步执行）
- 规则可按部署自定义；命中统计用于后续调优

这层解决的是「Agent 不会自觉调用某能力」的问题：**框架层保证关键能力在合适的输入上必然被激活**，而不是依赖模型记住。

### 5.2 Flow Manifest：流程的工具调用要求

流程模板可声明本流程要求调用的工具集（`flow_manifest.py`）。它为后续校验提供依据：流程是否真的按预期执行了。

### 5.3 Post-Loop Guard：产出守卫

Agent 循环结束后，`post_loop_guard.py` 对产出做校验：

- 检查流程要求是否满足（如声明的检查点、必需的工具调用）
- 违规分等级处理：拦截（要求重试）或记录
- 所有判定写入审计日志

这层是「幻觉拦截」：**流程声明了要做的事，就必须留下执行痕迹**。

### 5.4 工具使用强制器

`tool_use_enforcer.py` 提供工具调用的强制与提醒模式，用于关键场景下确保 Agent 真的调用工具而非直接作答。

**分层结构**（`build_injection` 拼接顺序）：

1. `FRAMEWORK_BOUNDARY` — 框架强制边界标记（不可被 SOUL 覆盖）
2. `ENFORCEMENT_BASE` — 通用禁令 + 流程执行协议（`inject_base` 控制）
3. `ENFORCEMENT_SELF_AUDIT` — 自我审查协议块（`inject_base` 控制），**仅非推理族追加**
4. 模型专用层 — 按 family / 子族 pack 选择

**模型族与 prompt pack 选择**（`detect_prompt_pack` 为唯一真源，按边界匹配，非裸子串）：

| 模型名（小写后） | family | pack | 注入的模型层 | Self-Audit |
|---|---|---|---|---|
| `gpt-4o`、`gpt-5*`、`o1/o3/o4`、`codex` | `openai` | — | `ENFORCEMENT_OPENAI`（旧 GPT 4 条） | ✅ |
| `gpt-6*`（如 `gpt-6.3-astra`，`gpt-60` 不命中） | `openai` | `openai_gpt6` | `ENFORCEMENT_OPENAI_GPT6` | ❌ |
| `deepseek-flash`、`deepseek-v4.1*`（`v4.10` 不命中） | `deepseek` | `deepseek_v41` | `ENFORCEMENT_DEEPSEEK_V41` | ❌ |
| 其它 `deepseek-*`（如 `deepseek-chat`） | `deepseek` | — | 无（仅通用层） | ✅ |
| `gemini*`、`gemma*` | `google` | — | `ENFORCEMENT_GOOGLE` | ✅ |
| `claude*` | `anthropic` | — | 无（AUTO 不注入） | — |

- `_detect_family` 的返回值保持 `openai / deepseek / google / anthropic / qwen / unknown`，子族仅在
  `build_injection` 内选文案，不改 `NEEDS_ENFORCEMENT` 与模式判断。
- 开关语义不变：`inject_base=false` 时不注入 base + self-audit，但模型层仍按 family 注入；
  `inject_openai=false` 时 GPT/Codex 层（含 GPT-6.x pack）不注入；`mode=never/always/custom` 语义照旧。
- 推理族（GPT-6.x / DeepSeek V4.1）不追加 Self-Audit 块：思维链自查会重复消耗推理预算。
- GPT-6.x pack 写 done definitions / decision boundaries / partial-blocker handling 与反幻觉底线，
  不含「停下等用户」式措辞与空泛风格规则。

**失败指引是「只停依赖步骤」（GitHub #135）**：`ENFORCEMENT_BASE` 的流程执行协议把
「工具调用失败 ⇒ 停止当前流程」改成 scoped 口径（所有模型族共用一份，不按族堆叠）：

- 如实报告**原始错误**；失败步骤不得标记完成，也不得用文字总结冒充结果
- 只停**依赖该结果**的步骤；不依赖该结果且已获授权的任务可以继续做完
- 允许安全诊断（只读检查 / 日志 / 读回 / 状态查询）
- 有界重试：同一失败原因最多修正参数后重试 **2 次**，仍失败则报告并停止依赖步骤
- 写操作超时或结果未知：先对账，确认前不重试；仍未知则升级给用户，不猜
- 强制流程检查点在验证前保持关闭；权限拒绝 / 人工审批是硬边界（不得绕过或换等价工具）
- 反捏造 / 反跳步（不要降级、不要跳过）原样保留

测试：`tests/test_tool_failure_scope.py`（文案断言 + 各模型族注入 + loop 停止原因）。

---

## 六、幂等、并发与容错

- **消息去重**：按平台消息 ID 去重，防止平台重投或共享部署下多进程重复处理
- **入站标记 / 完成落库分离**：见第二节说明
- **接入与处理解耦**：接入线程只做解析、去重、标记、快速响应；处理交给后台任务池，长任务不阻塞后续消息接入
- **硬超时（进展感知）**：单条消息处理的判据是「**连续无进展**」而非「墙钟总时长」——
  `runtime.gateway_timeout` 是**无进展容忍窗口**（连续这么久没有新轮次/工具返回 ⇒ 判卡死），
  只要 loop 还在推进就续期，续期上限 = `gateway_timeout × _GW_HARD_CAP_FACTOR`（绝对上限，防无限跑）。
  停止等待时**成果不丢弃**：退出线程池时 pipeline 已跑完，已产出的结论会被取出——
  结论已交付 ⇒ 发框架事件说明事实（不重复发结论）；结论未交付 ⇒ 补发正文 ＋ 一行超阈说明；
  无结论 ⇒ 发框架事件（四要素）。超时提示属**框架级事件**（`post+md`，见
  `design-message-visual-tiers-v1.0` §二/§三），不是灰字工具进度。
  超时不把该消息标记为已处理（允许平台重投后重新处理）
- **超时提示里的两个数字必须如实**（0.8.1 · #532 已落地）：
  - **阈值** = 真正命中的那个判据：`stall` ⇒ 无进展窗口 `gateway_timeout`；
    `hard_cap` ⇒ 绝对上限 `gateway_timeout × _GW_HARD_CAP_FACTOR`。撞上限时不许再
    把 stall 窗口（600s）印成「阈值」。
  - **用时** = `GatewayHardTimeout.elapsed` 是**整轮墙钟用时**（线程池 join 之后才测）；
    判据命中（停止等待）那一刻的读数另记在 `criterion_elapsed`，文案两个都印。
    旧实现把命中时读数当「整轮用时」（事故：整轮 2884s 说成 1800s）。
- **心跳不随判据命中断**：`stop waiting` ≠ `turn finished`。判据命中后线程池 join
  仍可能在等 pipeline 跑好几分钟（事故里 1084s）⇒ 心跳线程（独立守护线程，
  `_HEARTBEAT_INTERVAL_SECONDS`）一直活到 pipeline 真正结束才收工。
  心跳线程不许进线程池：池退出要 join 所有 worker，会与心跳互等或被提前停。
- **适配器错误隔离**：适配器内的异常不向核心传播；发送失败进入投递结果告警

---

## 七、群聊与多用户

- 群聊中框架解析**提及列表**判定消息归属哪些 Agent
- 记忆注入按提及**过滤**：某用户的记忆只注入到被该用户提及的 Agent 上下文，未被提及的用户记忆不注入
- 多位 Agent 各自独立回复，上下文互不污染

### 7.1 群聊止血：@ 门禁 / 群内静默 / 话题即会话 / 话题并行

**问题**：群消息**没 @ 也进模型**（烧钱、脏上下文、群里刷屏）；多个话题共用一段会话
（串线）且排队互相阻塞（A 话题长任务把 B 话题卡住，用户以为 bot 死了）。

四条机制（实现在 `gateway/group_admission.py` · `group_topic.py` · `topic_lanes.py`）：

1. **@ 门禁（入队前判）** — 群消息只有在 `mentions` 里**直接 @ 到本 bot**
   （`open_id` / `user_id` / 显示名任一命中）才进管线。
   - 只有 `@所有人`、没有直接 @ 本 bot ⇒ 丢弃；`@所有人` **且**直接 @ 本 bot ⇒ **处理**
     （广播里点名找你，就是找你）。
   - 表情消息（`sticker` / `emotion`）丢弃 —— 那不是一句话。
   - **判据位置 = `run_feishu.on_msg` 入队之前**：standalone 路由对所有群消息都返回
     绑定 profile，进管线再判已经花了模型钱、脏了上下文。
   - **身份未知 ⇒ fail-closed**：身份来源 = `GET /bot/v3/info` 的 `bot.open_id`（进程内
     缓存，成功 24h / 失败 60s 重试）→ `FEISHU_BOT_OPEN_ID` 等环境变量 → profile
     `deployment.feishu_bot_*`；都没有 ⇒ 群消息全丢 ＋ 一次性 warning（可发现、可修），
     绝不退化成「任何群消息都回」。
2. **群内静默过程信息** — 工具进度（`KIND_TOOL_PROGRESS`）在群里**一条都不发**；
   判据是 `group_topic` 的**群聊登记表**（`on_msg` 入站登记、有界 LRU 512），
   不从 `chat_id` 前缀猜（`oc_`/`ou_` 不是稳定契约，猜错一次过程信息就漏进群）。
   私聊 / 未登记会话 ⇒ 逐字不变。
3. **话题即会话边界** — `topic_id` 唯一判据在 `group_topic.topic_id_from_message`：
   群聊有原生 `thread_id` 时取**线程根** `root_id`，否则取本条 `message_id`；私聊空串。
   🔴 只用原生 `thread_id` 判「是否在话题里」，**不**单独拿 `root_id` 当话题
   （普通引用回复也带 `root_id`，那样会把每句引用误判成新话题，一句一个会话）。
   话题进入四维会话键 `(profile, user, chat, topic)`：热缓存键、粘性绑定
   （`session_topic_bindings`）、`sessions.topic_id` 与活跃/中断查询全都多一维。
   出站侧：投递层按 `group_topic` 的 **ContextVar** 锚点把本条入站的**全部**出站
   （结论 / 分段 / 框架事件）挂回原话题；锚点为空 ⇒ 投递层不动作 ⇒ 行为与接线前
   逐字一致（顺位：卡片话题 > 群话题；话题发不出去由 `_send_once` 的
   230071/230072 降级路径回落，消息不丢）。
4. **话题并行、同话题串行** — 群聊按话题分 lane（`topic_lanes.TopicLanes`）：
   同 lane 严格串行（会话历史不能乱序），不同 lane 并行，**并发上限默认 2**
   （`gateway.chat.group.max_concurrency`，夹在 1..4；8 个网关同时放开并发会打爆内存）；
   共享模式（一个网关服务多 profile）恒为 1（出站身份寄存器是进程级单例）。
   私聊仍走 `_MSG_QUEUE` + 单 worker，**逐字不变**。
5. **排队可见** — 并发上限之外的条目只躺在 lane 队列里，「发了没反应」与机器人挂掉
   无法区分。`TopicLanes.submit()` 返回**三态**（判定与入队同一临界区，不加锁、
   不改调度语义）：`started`（话题空闲且有空位，下一拍就开跑）/ `running`（该话题
   lane 已在跑或已排上调度，本条排在后面）/ `waiting`（话题空闲但无空位）。
   编排在 `gateway/queue_ack.py`：
   - 非 `started` ⇒ `note_queued()` 起 **2.5s** 定时器；等待不足 2.5s 就开跑 ⇒ 定时器
     取消，**不出表情**（防闪烁）；到点仍未开跑 ⇒ 加飞书 `OneSecond` 表情并记 `reaction_id`。
   - lane 真正开跑（`_run_group_item` 入口）⇒ `note_started()` 先摘 `OneSecond`，
     再由既有 `_ack_processing` 加 `Typing`；收尾 `note_finished()` 兜底清理。
   - `Typing` / `CrossMark` 语义不变。表情接口失败（频控 / 权限 / 网络）**只记 warning**，
     绝不阻断消息处理；移除失败保留 handle，收尾再试一次，仍失败则放弃。
   - 🔴 表情调用全在模块自己的**单 worker 线程**里（`asyncio.run` 局部事件循环）⇒
     lane 线程与 ws 事件循环**从不**等待表情接口。进程重启后内存表丢失、残留表情
     不清理 —— 可接受：表情只是提示，不是状态机。
   - 两个竞态已收口：`submit()` 返回到 `note_queued()` 之间 lane 可能已开跑 ⇒
     `note_started/note_finished` 对无登记项的消息写**有界墓碑**（`OrderedDict`，上限同
     LRU），`note_queued` 见到墓碑直接放弃；加表情途中被 LRU 淘汰 ⇒ `_do_add` 拿到
     `reaction_id` 后复核登记项仍是自己，不是则立刻摘掉，不留孤儿表情。

**开关（`profile.yaml`，单一解析器 `gateway/chat_policy.py`，启动解析一次）**：

```yaml
gateway:
  chat:
    dm:
      enabled: true
      show_tool_progress: true
    group:
      enabled: true
      require_mention: true            # 群聊必须直接 @bot
      at_all_counts_as_mention: false  # 仅 @所有人 不算；@all + @bot 仍算
      ignore_stickers: true            # sticker / emotion 不响应
      show_tool_progress: false        # 群里不输出工具进度 / 心跳
      reply_in_thread: true            # 回复进话题（无话题则以入站消息开一个）
      session_scope: topic             # topic | chat（chat = 整群一个会话）
      max_concurrency: 2               # 跨话题并发上限（1 = 完全串行）
      rules:
        oc_some_group:                 # 单群覆盖（只覆盖写到的键）
          require_mention: false
```

优先级 first non-None wins：`group.rules.<chat_id>` → `group` → 安全默认值
（`chat_policy.DEFAULT_CONFIG`）。`dm` 只读 `gateway.chat.dm`，不受 `rules` 影响。
其余语义：布尔键「未设置 = 继承」（`None` 才算未设置）；非法 `require_mention`
按 `true`（安全侧更严）；`max_concurrency` 越界夹到 1..4；未知键 warning 后忽略；
`enabled: false` ⇒ 该类对话整类不处理（DM 不受 group 覆盖影响）。
`max_concurrency` 是**进程级**量（lane 调度器一个进程一个）⇒ 只取
`gateway.chat.group.max_concurrency`，单群 `rules` 里的该键不参与（其余键照常生效）。

**已知取舍**：群聊**不走**忙碌回执 / 中途 steer / 显式中断（`_TASK_STATE`、
`_PENDING_STEER` 是**全局单例**状态，两条 lane 并行后会串线——让 A 话题的进度
出现在 B 话题里）。代价：群里的 `/stop`、补充说明当**下一条消息**排队（同话题串行），
不会打断正在跑的那一轮。

**迁移与回滚**：`sessions.topic_id` 走 `ALTER TABLE ... DEFAULT ''`（存量行 = 无话题 ⇒
DM 与升级前的群聊会话照旧命中）；话题绑定**另起一张表** `session_topic_bindings`
（SQLite 改不了主键，改老表只能 DROP+重建、存量行作废）。回滚时老代码看不见新表
（只是孤儿表，可 DROP 可留）；无话题的旧群聊会话在第一次按话题收尾时被封存
（`ended_at` 置位，数据保留，不删）。

**验证**：
- `pytest tests/test_group_chat_triage.py -q` —— 门禁（含 `@所有人 + @本bot` 通过 /
  仅 `@所有人` 丢弃 / sticker 丢弃 / 身份未知 fail-closed）、群内工具静默、话题投递
  （开话题 / 回原话题 / 分段同锚点 / 无锚点不变 / 话题不支持时回落）、话题会话隔离
  （两话题两会话 / 同话题复用 / 冷启动命中 / 旧无话题行封存）、多话题并行（并发证据 +
  上限 + 单条失败不杀 lane）、三态返回值（started/running/waiting + 排队话题照样跑到）、
  排队可见性接线（AST 级：非 started 才登记、开跑先 note_started 再进管线、收尾必
  note_finished）。
- `pytest tests/test_queue_ack.py -q` —— 排队表情：到点才出现 / 等待不足 2.5s 不出现 /
  开跑移除 / 收尾兜底 / 接口异常与失败结果一律不外抛 / 移除失败收尾重试 / LRU 上限 /
  调用方不被阻塞 / 加表情途中被取消不留孤儿表情 / 先 start 后 queue 不挂表情 /
  加表情途中被 LRU 淘汰自动摘除。
- 手工复现：群里发「@bot 你好」⇒ 一条话题回复；发「@所有人 通知」⇒ **无**回复；
  发「@所有人 @bot 你看下」⇒ 正常话题回复；两个话题同时提问 ⇒ 互不等待；
  4 个话题同时提问（上限 2）⇒ 第 3、4 条 2.5s 后出现 `OneSecond`，开跑时换成 `Typing`；
  两个话题快速连续提问（< 2.5s）⇒ 不出现 `OneSecond`。

---

## 八、投递与输出格式

- **内容类型自适应**：纯文本按文本发送；含 Markdown 语法（标题/列表/代码块/链接等）时按富文本发送，保留渲染效果
- **分段**：超长回复按段落边界分段发送，避免平台单条长度上限截断
- **输出规范检查**：`MarkdownCompat` 检测平台不支持的语法并告警（如表格在部分平台会降级为纯文本）
- **投递记录**：每次投递记录目标、平台消息 ID、结果、耗时与失败原因，供排障

### 8.1 出站唯一出口：工具直发与网关出口同路

- **问题**：`send_message` 工具对 `feishu:` 目标**裸调** `shepherd.feishu.send_message`
  ⇒ 绕过投递引擎 ⇒ 同一次来回产生的两条消息**出口不同**：工具直发那条**无署名**、
  **不进 `system_message_log`**（连带破坏「人类引用系统消息 ⇒ 打标」的一致性）。
- **做法（单一出站路径）**：出口由**网关注入** —— `gateway/run_feishu.py` 调
  `set_delivery_sink(_tool_feishu_delivery)`；工具的飞书出站只有
  `tools/send_message.py::_feishu_send_id` 一条路径 ——
  已接线 ⇒ 走投递层 `_deliver_out_async(chat_id, text, kind=KIND_RESPONSE)`
  （**同一个** `DeliveryEngine`）；未接线（CLI / 定时进程 / 单测）⇒ 原有直发路径
  **逐字不变**。
- **四项与网关出口一致**：署名（出站身份前缀「本体名·N号」）、登记（`system_message_log`）、
  形态（按 `kind` 判 `post+md` / `text`）、回落（无处可投 ⇒ 告警）。
- **对外语义不变**：还是发到**同一目标**，只是补上署名与登记。
- **摘除**：`set_delivery_sink(None)` 即回到原有直发路径（不必回退代码）。

### 8.2 人类落点：`deployment.feishu.allowed_users` 的用途、效果与接续回落链

- **是什么**：`profiles/<id>/profile.yaml` → `deployment.feishu.allowed_users` ——
  一串**人类 open_id**（可含 `"*"` 通配）；未配 = 空集（可发现的缺失，不用假 id 冒充）。
- **用途 ①（审批卡操作者白名单）**：`_is_operator_authorized()` ——
  空集（未配）⇒ **全部放行**（宽容默认，对齐 Hermes）；配置后 ⇒ 仅白名单内（或 `"*"`）可操作审批卡。
- **用途 ②（接续落点的「人类门牌号」）**：本体侧「结论接续」要把分身的结论送回**人类那条会话**，
  会话键 = `(user_id, chat_id)`，其中 `user_id` 取 `allowed_users` 的首个 open_id
  （`_handoff_human_user()`）。只有这样，接续才落回**人类那条**会话，而不是另开一条自说自话的会话。
- **不配会怎样**：白名单为空 ⇒ 授权仍放行（不阻断）；但接续**取不到人类门牌号**。
  此前接续因此 **100% 失败**（新功能在现网默认 profile 下「上线即失效」——属**设计缺陷**，
  不是「让用户去配」）⇒ 现在走**回落链**。
- **回落链（`_handoff_landing()`，与既有「回落」判据同一纪律：去向必须有，且不得静默）**：
  1. `allowed_users` **已配** ⇒ **现状不变**：落 `home_channel`（或锚点目标），
     会话键 = 人类 open_id（落回人类**那条**会话）；
  2. **未配** ⇒ **回落**到 `deployment.home_channel.feishu_chat_id`
     （= 该智能体**对人类说话的默认会话**）。接续目标是「**会话**」而不是「@某个 user」
     ⇒ 会话键取**会话自己的 id**（`user_id = chat_id`）：人类在飞书那边**照样看得见**，
     且**不伪造**一个不存在的 open_id；
  3. 回落也**不可用** ⇒ **告警**（`[handoff] ⚠️ 无法接续 … home_channel=未配 …`），
     **绝不静默** —— 与「哪条结论没交到本体眼前必须可定位」同一纪律。
- **开关**：`flow.avatar.handoff_channel_fallback`（默认开；消费方 `_handoff_landing` 现读、不缓存）。
  关掉 ⇒ 只认第 ① 条（回到接线前：未配即告警、不接续），**可单独摘除**。
- **何时该配**：
  - 一个 Bot 被**多个人**使用（群聊 / 共享部署），且要限制**谁可以点审批卡** ⇒ **该配**（列授权 open_id，或 `"*"` 全放行）；
  - 只有一个人用，且 `home_channel` 已指向人类会话 ⇒ **可以不配**（接续自动落 `home_channel`，行为可用）；
  - 希望接续**精确落回人类那条会话**（而不是默认会话）⇒ **该配**。
- **日志**：每次接续打一行
  `[handoff] landing id=… chat=… source=allowed_users|home_channel 回落|无出口 session_key=…`
  —— 一眼看出这次是靠**白名单**还是靠**回落**落的。

### 8.3 工具进度的两种显示形态：`txt | cot`

**一条配置项 `gateway.feishu.tool_display.mode`（`txt` / `cot`），默认 `cot`。**
它不是「开关 + 形态」两个旋钮 —— 形态互斥，开关本身就是这条取值。
（取值非法时回落 `txt` 并打一行 WARN：**默认档**是 `cot`，**故障档**是 `txt`。）

- **`txt`**（旧形态逐字不变；现为**故障档**）：私聊把工具行攒进一条**可编辑**的工具组消息；
  群聊受 `chat.group.show_tool_progress` 门禁（默认静默）。
- **`cot`**：私聊与群大厅都开**一条飞书原生「思考过程」气泡**
  （`im/v1/message_cot` + AG-UI 事件流），事件按工具配对写入；
  **不出文本工具组**（审批 `force` 行除外 —— 状态先于授权卡可见是一条独立通道）。
  - 群大厅**不受** `show_tool_progress` 限制：该门禁的语义是「别把文本工具组刷进群」，
    气泡是折叠的、主动展开才看，不制造群消息噪音。
  - **工具行的图标在标题里，不在卡片上**（用户 2026-12-03 裁定）：标题形如
    `📖 读取文件: a.py`（emoji + 标签 + 参数，群聊不带参数），
    `TOOL_CALL_START` **不再发 `icon` 字段** —— 卡片自绘的那个图标在手机上看不见，
    发它只会让桌面端一行出现两个图标。`feishu_cot.TOOL_ICON` 留作开关：
    置回非空即恢复自绘。
- **心跳门禁两模式一致**（`show_tool_progress`：私聊发、群聊静默）；
  `cot` 另有「**有话题锚点 ⇒ 零输出**」（不建气泡、不发工具组、不发心跳）——
  锚点为空/不该显示时宁可不显示，也不显示错地方。
- **失败只降级**：创建失败 ⇒ 私聊回落文本工具组、群聊静默（日志带平台 `code/msg`）；
  追加/收尾失败 ⇒ 只记日志。**任何 CoT 故障都不影响工具执行与最终回复**。
- **孤儿状态文件只记真 ID，测试必须隔离**：`data/feishu-cot-open.json` 是在途气泡的
  唯一凭据，启动时逐条补 `RUN_ERROR + complete`；写进去的 ID 一旦是假的（mock 对象），
  每次启动都会重试一次注定失败的 HTTP。两道闸：`_register_orphan()` 拒绝 `<…>` /
  `MagicMock` 形态的 ID；`tests/conftest.py` 的 autouse fixture 把
  `SHEPHERD_FEISHU_COT_STATE` 钉到临时目录、并在每个用例前后清空会话登记表
  （登记表泄漏会让后跑用例以为气泡还开着，从而吞掉它的文本工具组）。
- **收尾靠投递事实**：`on_delivered(kind=response)` 才 `RUN_FINISHED` + `complete` ——
  语义是「用户已经看得见答案」；另有异常收尾（`RUN_ERROR`）、空闲兜底（15 分钟无事件
  且无在途工具）、重启后孤儿补收尾（运行时文件 `data/feishu-cot-open.json`）。
- **平台细节不外溢**：`message_cot` 的路径与字段只出现在
  `gateway/feishu_cot.py` / `gateway/feishu_adapter.py`；状态层只知道
  「工具开始 / 工具结束 / 收尾」三件事。
- **回滚** = 配置改回 `txt`（不必回退代码）。

细节与隐私边界见 `docs/design/ack-and-status.md` §2.13；
配置项语义见 `docs/design/configuration.md` §7.7。

**验证**：`pytest tests/test_feishu_cot.py -q`。

### 8.4 审批卡三段式：头部状态 / 主体逐字留存 / 底部审批人

审批卡发出去之后会**就地变成决策结果**（卡片回调返回更新后的卡片），因此卡片按
三段组织，每段只承担一件事：

- **头部**：待决策 = 橙/红（按风险等级）+ 原标题；已决策 = 绿/红 + 「已批准 / 已拒绝」，
  决策标签之后接原标题 —— 同一个会话里能一眼看出批的是哪张卡。
- **主体**：发送时把正文拆成 `body_main` + 末段**状态句**（如「此操作需要您的授权。」）；
  待决策卡 = 两者拼接；决策后 = `body_main`（**逐字不变**）+ 决策状态句 ——
  只替换末段，正文一个字符都不动。
  - 主体靠**发送成功后的缓存**保证逐字一致：按 `approval_id` 的进程内 LRU（256 条）。
  - 进程重启 / LRU 淘汰 ⇒ 缓存缺失 ⇒ 用请求事实重建，并留一行
    `[approval] body_main cache miss — rebuilt from request: <id>` —— **不静默**：
    用户至少能从日志看出「这张卡的正文是重建的」。
- **底部**：已决策卡加 `note`：`审批人：X · 审批时间：YYYY-MM-DD HH:MM`；待决策卡没有这段。
- **审批时间 = 卡片回调到达时刻**（不是库里的 `resolved_at`）：人点按钮那一瞬间才是他
  以为的「审批时间」。
- **按钮**：决策后移除，其余布局不动（决策后不可再操作）。

分工 · Ownership：正文拆分与缓存、`req` / 决策人 / 回调时刻的传参在
`src/shepherd/approval/adapters.py`（`build_approval_body` / `cache_body_main` /
`build_resolved_card`）；卡片 JSON（元素顺序、`note`、配色）只在
`src/shepherd/gateway/feishu_card.py`；回调侧取时间在 `src/shepherd/gateway/run_feishu.py`
（`_handle_approval_engine_callback`）。文案仍全部走 `locales.t()`（`approval.*`），
结构里不写字。

卡片 1.0 的底部用 `note` 元素；卡片 2.0 换成普通文本 + `text_size: notation` + 灰色，
**位置不变**（二选一，按当前卡片版本）。

**验证**：`python3 -m pytest tests/test_approval_card_three_section.py tests/test_approval_adapters.py -q`。

---

### 8.5 跨平台回落与 A2A 闸门（issue #107）

**跨平台回落**（`_deliver_foreign_channel_to_home`）只对**真正的跨平台入站**
（非牧笛、非本层适配器的平台，如微信）成立：正文带来源标记 + 身份前缀，投到本
profile 的 `deployment.home_channel.feishu_chat_id`，并留痕。

**A2A 回合绝不改道 human home channel**：牧笛（agent-to-agent）入站的产出只以
**显式协议 closure**（`declare_closure` → `deliver` / `answer`）返回给对端 ——
answer 正文、memory-gate / review 回执、工具进度、CoT 思考卡**一律不得**出现在
人类飞书会话里（这一轮没有人类在等）。

- **唯一闸门判据** `core._inbound_is_a2a(msg)`：`_inbound_platform(msg) == "flute"`
  **或** `origin` 命中 A2A 角度 `status.origin_is_agent(origin)`（与
  `run_feishu._flute_origin_is_agent` / `_flute_reply_disposition` ① **同一个实现**）。
  角度取自**入站平台 / 对端**，**不只看** `origin` 前缀是否以 `flute:` 开头 ——
  `origin` 为 `feishu:*` / 空 / `cron` 的牧笛帧同样按 A2A 处理（有验收用例覆盖）。
  判据故障 ⇒ 按非 A2A（fail-open，绝不因探针故障拦人类入站）。
- **所有 kind 一律不投**（`response` / `framework_event` / 回执）：逐条留一行
  `[gateway] ⛔ A2A turn — no home-channel reroute for …`（不静默）。
- **过程面在报告器层同步静默**：`FeishuStatusReporter` 的 `_a2a_gate`（判据 =
  `current_turn_origin().peer_is_agent`）让 CoT 思考卡 / 文本工具组 / 框架事件零输出，
  每回合留一行 `[feishu-cot] ⛔ A2A turn — no CoT/tool output to Feishu …`。
- **会话行记真实入站平台**：`sessions.platform` 由 `_inbound_platform(msg)` 写入
  （牧笛 ⇒ `flute`；此前写死 `feishu`）。

**验证**：`pytest tests/test_foreign_home_fallback.py tests/test_channel_scoped_delivery.py tests/test_flute_status_reporter.py -q`。

---

### 8.6 订阅唤醒（wake）的宿主侧落点（#317 4D · D6）

`event_subscriptions` 里 `mode=wake` 的订阅**不经过通知桥**（4C 桥一律忽略它）：
它在**订户本体所在的网关宿主进程**里被消费 —— 落点是订户本体，不是新造一个分身。

- **身份（fail closed）**：本宿主的订户 uid 由 `shepherd.identity.authz_uid(PROFILE)`
  解析；为空 ⇒ **不启动**消费并打印告警。只消费
  `mode='wake' AND state='active' AND subscriber_uid == 本宿主 uid` 的订阅（含
  `paused` 的只做 epoch / 游标维护、不唤醒）；人类 / 应用订户没有宿主进程，
  本进程不消费其订阅。
- **模块**：`gateway/wake_subscription_poller.py` —— 网关启动时与 knock 消费者并列起
  daemon 线程（`_start_wake_subscription_consumer`），随进程生灭；单轮异常不杀线程。
- **状态库**：宿主自有 `wake.db`（与 `flow.db` 同目录）—— 只由宿主进程写，
  **不写** `flow.db` / `notify.db`：
  - `wake_cursors(subscription_id PK, project_id, epoch, cursor_event_id, updated_at_ms)`
  - `wake_seen(subscription_id, event_id, woken_at_ms, PK(subscription_id, event_id))`
- **匹配与游标（与 4C 同口径）**：事件来自 `domain_events`（按 `project_id` + `id > cursor`）；
  `event_types` glob 与 `filters` 复用 `flow/subscriptions.py` 的 `pattern_matches` /
  `matches_filters`；游标规则（新订阅水位 / epoch reset）共享实现在
  `flow/subscription_cursor.py`（与通知桥同一份，不各写一份）。新订阅从
  `subscription.created` 事件 id 起（找不到用 `created_at_ms`
  时刻项目水位），**不从 0 重放**；`paused` 游标不动、恢复后追平；`epoch` 变化按同 epoch
  `subscription.cursor_reset` 的 `after_event_id` 重置；`actor_uid == subscriber_uid` 的
  自触发事件跳过；同一事件同一订阅只入队一次（`wake_seen` + 确定性入队 key
  `wake-sub:{subscription_id}:{last_event_id}`）。
- **唤醒形态（硬约束 · D6）**：**合成人类通道入站**（knock 形态）进本体串行队列
  `_MSG_QUEUE`（与真人消息同一个 worker）；**不得**走 `avatar_wake.wake()` /
  `_wake_avatar_incarnation()`，**不得**带 `_flute_original`（那会判成分身唤醒），
  **不得**打汇总模式 `WAKE_KEY`。
- **内容 id-only**：`event_id` / `event` / `project_id` / `subscription_id` /
  `issue_id` / `task_id`（有则带）；不带状态正文、不带可执行指令 —— 醒来后宿主自行
  重读权威状态。
- **忙 / 合并 / 冷却 / 无落点**：宿主忙（`_human_turn_pending()`）⇒ 不唤醒、不推进
  游标；空闲后把积压的匹配事件**合并成一次**唤醒（最多 `max_batch` 条，内容列出
  event_id）；每次唤醒后按订阅冷却（缺省 60s）。无 home / landing chat ⇒ 告警并
  **保留游标重试**（绝不静默降级成分身、绝不丢弃）。
- **开关与配置**：`deployment.wake_subscriptions.enabled`（缺省 true）、
  `poll_interval`（缺省 30s）、`cooldown`（缺省 60s）、`max_batch`（缺省 20）。
  与 `deployment.knock.enabled` **无关** —— knock 关闭不连带关闭订阅唤醒。
- **Flute 边界**：外来消息上的未知 `wake` 字段**不触发回合**（非人类 `chat` 仍
  context-only）；订阅唤醒只由本地宿主对已授权 `mode=wake` 订阅执行；未来跨主机
  wake 另行设计（见 [a2a-contract.md §九](../contracts/a2a-contract.md)）。

**验证**：`pytest tests/test_wake_subscription_poller.py tests/test_notify_subscriptions.py -q`。

### 8.7 同回合重复回复：工具已发到本 chat ⇒ final 文本抑制（#358）

**问题**：人类飞书回合里，模型既调 `send_message(target='origin', …)` 成功发到当前 chat，
又产出 final assistant text ⇒ **同一 chat 连发两条近似回复**（两条是两次生成，不是重试）。

**做法（回合级出站记录，真源只有一处）**：

- **写点**：`tools/send_message.py::_feishu_send_id` —— 飞书出站**唯一出口**，且**只在发送
  成功之后**（`message_id` 非空）调 `note_round_feishu_outbound(chat_id)`；记的是**已解析的
  真实目标 chat**，不是 `target` 字符串。发送失败 ⇒ **不记**。
- **记录**：`_round_outbound_chats`（contextvar，值为**可变 set**）。用可变对象而非重绑
  frozenset：agent loop 的并行工具组跑在 `asyncio.create_task` 子上下文（子上下文里
  `ContextVar.set` 的绑定不回流父上下文，但对同一 set 的 `add` 两边都看得见）。
- **回合边界**：`flute_closure.begin_human_round()` / `note_round_inbound()` 每回合**换新
  对象**；`end_human_round()` / `end_round()` 清空（`finally` 路径 ⇒ 异常与取消同样清）——
  只在本回合生效，下一回合（没调工具）final 文本照常投递。
- **读点（唯一）**：`gateway/core.py::_process_for_profile` ⑥ Deliver ——
  `_final_text_already_sent(chat_id, response, envelope)` 命中 ⇒ **抑制 final 文本投递**，
  结果标 `final_text_suppressed=True`；正文仍留在 `result['response']`（落库 / 台账不丢）。
- **不抑制的情形（宁可多投一条，不吞答案）**：本轮没发 / 发到**别的** chat / 工具发送失败
  / 判据层异常 / **异常出口**（`_envelope` 非空或 agent error 文本 —— 那是诊断信息，
  不是「重复的回答」，口径同 ⑥「异常出口不加 ✅」）。
- **牧笛回合不动**：只在 human 回合记录与查（`round_origin() != ROUND_HUMAN` ⇒ 不记不判）；
  牧笛回合的回话抑制仍归 `suppress_reply` / `declare_closure`。
- **提示词侧**：`send_message` 工具描述写明「人类飞书回合的 final 文本会自动投递；同回合
  成功发到同一 chat 会抑制重复的 final 文本；对同一 chat 再调一次仍会重复发送」。

**验证**：`pytest tests/test_feishu_round_outbound_dedup.py -q`（真 `GatewayCore.process`
＋ 真工具 handler ＋ 真 `DeliveryEngine` ＋ 记下出站的假适配器）。

---

## 九、代码位置

- `src/shepherd/gateway/adapter_base.py` — 统一数据结构与适配器契约（含状态钩子、生命周期 `run()/stop()/stats()` 与宿主侧驱动 `run_adapter_in_thread`）
- `src/shepherd/gateway/core.py` — 网关核心、会话管理、上下文装配、管线编排
- `src/shepherd/gateway/router.py` — Agent 路由
- `src/shepherd/gateway/delivery.py` — 投递引擎
- `src/shepherd/gateway/feishu_adapter.py` — 飞书适配器（含 §3.5 的只读消息查询 `list_messages`）
- `scripts/feishu-message-audit.py` — 飞书消息审计探针（只读：按会话+时间窗捞消息、判定是否被改写）
- `src/shepherd/gateway/cli_adapter.py` — CLI 适配器
- `src/shepherd/plugins/platforms/flute/adapter.py` — 智能体间通信适配器
- `src/shepherd/gateway/run_feishu.py` — 飞书接入进程（事件接收、去重、命令分流、回执、超时与重试）
- `src/shepherd/gateway/status.py` — 状态报告器（进度、心跳、工具可见性）
- `src/shepherd/gateway/flow_enforcer.py`、`flow_manifest.py` — 流程触发与要求声明
- `src/shepherd/gateway/wake_subscription_poller.py` — wake 订阅的宿主侧消费（§8.6：只读 flow.db、自有 wake.db、id-only 合成入站）
- `src/shepherd/gateway/post_loop_guard.py` — 循环后守卫与审计
- `src/shepherd/gateway/tool_use_enforcer.py` — 工具使用强制
- `src/shepherd/gateway/markdown_compat.py` — 输出兼容检查
- `src/shepherd/tools/send_message.py` — 消息工具（飞书出站的**唯一**出口 `_feishu_send_id`；`set_delivery_sink()` 由网关注入出口）
- `src/shepherd/gateway/system_message_log.py` — 出站登记表（署名「by」与归属「owner」分列）
- `src/shepherd/gateway/outbound_identity.py` — 出站身份前缀「本体名·N号」的唯一生成处
- `src/shepherd/readiness.py` — 启动就绪判据、就绪标记文件与播报文案（网关主路径与兜底脚本共用；见 §一「启动就绪播报」）
- `scripts/startup_notify.py` — 启动播报**兜底**：等就绪标记，超时才发告警（旧行为在 `SHEPHERD_STARTUP_NOTIFY_LEGACY` 开关后）

---

## 十、验证方式

```bash
# 适配器契约与各平台实现
python3 -m pytest tests/test_gateway_adapters.py -q

# 适配器生命周期（run/stop 归插件、宿主零私有访问、重连退避曲线）
python3 -m pytest tests/test_adapter_lifecycle_contract.py -q

# 牧笛协议协商（握手 / 定级 / 差集注入 / 告警去重）
python3 -m pytest tests/test_flute_protocol_negotiation.py -q

# 核心管线（路由、装配、投递、钩子编排）
python3 -m pytest tests/test_gateway_core.py -q

# 接入进程（去重、命令分流、回执降级、超时）
python3 -m pytest tests/test_run_feishu_ack.py -q

# 出站唯一出口（工具直发 ⇒ 署名 ＋ 登记 ＋ 与网关出口逐字节一致 ＋ 未接线回落直发）
python3 -m pytest tests/test_tool_outbound_delivery.py -q

# 接续落点回落链（allowed_users 未配 ⇒ 落 home_channel；也不可用 ⇒ 告警；开关可关）
python3 -m pytest tests/test_avatar_handoff.py -q

# 只读消息查询（§3.5：时间戳归一 / 分页 / 失败出声 / 归一化视图）
python3 -m pytest tests/test_feishu_list_messages.py -q

# 启动就绪播报（就绪判据 / 标记文件 / 文案 / 网关接线 / 兜底脚本）
python3 -m pytest tests/test_readiness.py tests/test_startup_notify.py -q

# 审批卡三段式（主体逐字留存 / 缓存与重建 / 底部审批人 · 回调时刻）
python3 -m pytest tests/test_approval_card_three_section.py -q

# 跨平台回落 / A2A 闸门（§8.5：真实跨平台入站仍回落；A2A 回合零改道 + 零过程面）
python3 -m pytest tests/test_foreign_home_fallback.py -q

# 订阅唤醒宿主侧消费（§8.6：只消费本宿主 wake 订阅 / 忙时合并 / 无落点重试 / id-only 入队）
python3 -m pytest tests/test_wake_subscription_poller.py -q

# 全量
python3 -m pytest tests/ -q
```

---

## 十一、已知限制

- **共享部署形态**（单进程服务多 profile、按提及分发）为设计选项，当前主要使用独立部署形态
- **平台能力清单不集中声明**：能力靠适配器方法存在性表达，阅读时需要对照适配器实现判断某平台支持什么
- **投递重试上限固定**：暂未按平台特性差异化配置

---

## 另见 · 智能体间通信适配器

- **客户端侧实现**：`src/shepherd/plugins/platforms/flute/adapter.py`
  —— 本框架与通信服务之间的适配器（连接、健康检查看门狗、入站归属校验）。
  **连接循环由适配器自带**（`run()/stop()`，含重连退避与协议协商）；网关只经契约驱动
  （`run_adapter_in_thread`），不写 `adapter._` 私有状态、不 import 它的 WS 库。
- **服务端侧文档（唯一真源）**：通信服务仓库 `docs/delivery-reliability.md`
  —— 投递链路、消息状态机、可靠性要求与验收
- ➕ **改动约定**：投递语义变更 ⇒ **先改服务端真源**；本仓库仅讲客户端视角
