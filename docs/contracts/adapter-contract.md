# 适配器契约

> 框架的两类适配器接口：**平台适配器**（消息进出）与**模型 Provider 适配器**（模型接入与缓存策略）。扩展框架时按本文实现。
> **面向读者**：接入新平台或新模型厂商的贡献者。
> **前置阅读**：[架构总览](../architecture.md)、[网关与消息管线](../design/gateway.md)、[回执与状态表达](../design/ack-and-status.md)

---

# 第一部分：平台适配器

## 一、调用管线

网关以**固定顺序**调用适配器方法：

```
① verify_request(raw) → bool          认证与合法性校验
② extract_message(raw) → InboundMessage   解析为统一消息
③ extract_user(raw) → PlatformUser        识别发送者
   …（核心处理：路由 → 上下文 → Agent 循环）…
④ send_message(target, content, msg_type) → SendResult   发送回复
   send_reaction(message_id, emoji) → SendResult         附加表情（可选动作）
```

①–③ 属于**入站**路径，④ 属于**出站**路径。适配器不感知核心的处理逻辑，核心不感知平台的协议细节。

## 二、必备方法

| 方法 | 语义 |
|---|---|
| `verify_request(raw)` | 校验请求真实性（签名、令牌）。返回 `True` 表示应继续处理 |
| `extract_message(raw)` | 把平台原始负载解析为 `InboundMessage` |
| `extract_user(raw)` | 提取发送者标识为 `PlatformUser`（至少填充 `user_id`） |
| `send_message(target, content, msg_type)` | 发送消息。`msg_type` 取 `text` / `post` / `interactive` |
| `send_reaction(message_id, emoji)` | 给既有消息附加表情。成功时返回的平台反应 ID 放在 `SendResult.message_id` |
| `platform_name()` | 平台标识字符串 |

**`send_reaction` 的失败约定**：平台不支持表情时，返回 `SendResult(success=False, ...)`，**不抛异常**。上层据此走降级链（见[回执与状态表达](../design/ack-and-status.md)）。

## 三、统一数据结构

- **`InboundMessage`** — 入站消息：`platform`、`message_id`、`user_id`、`chat_id`、`chat_type`、`content`、`content_type`、`mentions`、`reply_to`、`raw_payload`、`suppress_reply`、`timestamp`（`chat_type` 取框架统一词汇 `dm` / `group`；平台原始值如飞书 `p2p` 在适配器入站边界归一）
- **`PlatformUser`** — 平台用户标识（映射到统一 `user_id` 用）
- **`SendResult`** — 发送结果：`success`、`message_id`（平台返回的消息/反应 ID）、`error`、`raw`

**要求**：`message_id` 必须是平台内的**唯一标识**（用于去重与后续操作）；`raw_payload` 保留原始负载供排障，不参与业务逻辑。

## 四、可选能力：默认实现，覆写即启用

本节的两种能力**一律是可选钩子**（基类给默认实现，不进必备集合）：方法存在即启用，缺省即降级。新增平台不必为它们付出任何改动成本，未覆写的平台也**不会**因此失效。

### 4.1 处理状态钩子

两个**默认空实现**的钩子，用于表达处理状态：

- `on_processing_start(inbound)` — 消息开始处理（如附加「正在输入」表情）
- `on_processing_complete(inbound, outcome)` — 处理结束；`outcome` 取 `success` / `failure` / `cancelled`

**能力协商规则**：

1. **方法存在即启用**：覆盖了钩子就有效果，没覆盖就静默（框架不维护平台能力清单）
2. **钩子失败不得影响主流程**：编排层会吞掉钩子异常
3. **缺省即降级**：不实现 = 该平台无此反馈，不会报错

### 4.2 生命周期：连接循环归适配器

**谁驱动连接循环？平台适配器自己。** 握手、重连退避、看门狗、断连处置都在适配器内部；宿主（网关）对适配器的了解止于两句话：把 `run()` 跑起来、需要停时调 `stop()`。宿主**不得**读写适配器的任何私有成员（`adapter._running` 一类），也**不得**替它编排连接前步骤或挑传输库。

| 方法 | 语义 | 默认实现 |
|---|---|---|
| `async run()` | 跑适配器**自带**的连接循环（返回 = 循环结束；被取消必须干净退出） | 立即返回（本平台无长连接） |
| `async stop()` | 请求停止 `run()`（**请求**语义：适配器在下一个检查点退出） | 空操作 |
| `stats()` | 运行状态快照（状态页 / 排查用，**JSON 可序列化**） | 平台名 + 未运行 |

宿主侧的唯一样板（`src/shepherd/gateway/adapter_base.py`）：

```python
from shepherd.gateway.adapter_base import run_adapter_in_thread

thread = run_adapter_in_thread(adapter, name="flute-poll")   # 独立守护线程 + 自建事件循环
...
await adapter.stop()                                          # 停机只表达意图
```

**纪律**：

1. **停止时机有铁律**：适配器在**收帧前的检查点**判断停止意图，因此宿主要优雅停机，
   必须把 `stop()` 放在**入站收据路径之后** —— 抢跑会让关停窗口内的入站帧无痕丢弃
   （违背「入站不处理也必须响」）。进程整体退出（daemon 线程随进程回收）是另一条合法
   路径，与是否调用 `stop()` 无关。
2. **`run()` 返回即结束**：宿主不需要、也不应该知道适配器内部是怎么连的；重连由适配器
   自己决定（瞬时故障继续重连、配置类错误一次即停）。
3. **连接不由自己驱动的平台**（如飞书：长连接归网关持有的 SDK 客户端；CLI：无长连接）
   **零改动** —— 默认实现即正确行为，这正是「可选钩子」与「必备方法」的分界。

### 4.3 入站附件：资源引用与入站下载（可选）

平台消息里的非文本内容（图片 / 文件 / 语音…）**不得只有一个占位符**：

1. **文本层保留可操作引用**：`InboundMessage.content` 里至少要能看见资源标识
   （飞书：`[图片 image_key=<key>]`、`[文件: 名字 (file_key=<key>)]`）。
   引用必须是**纯文本**形态 —— 网关的前缀注入可能把富文本重写成 `text` 再进
   `extract_message`，只有文本形态能穿过重写并被回读。
2. **入站下载（平台支持时）**：`extract_message` 可把资源下载到工作区临时区
   （飞书：`<workspace>/scratch/inbound-attachments/feishu/<message_id>/`），
   并把本地路径与资源标识一起附在 `content` 末尾交给 agent。
3. **失败不丢消息**：下载失败 / 超时 / 超大小上限 / 鉴权失败一律只写明确原因，
   原文与引用保留、`InboundMessage` 照常返回；**不得**抛异常挡住入站。
4. **必须写明限制**：大小上限、超时、单条消息的数量上限是适配器常量（飞书见
   `gateway/feishu_adapter.py` 的 `INBOUND_IMAGE_*`）；凭据（token / secret）
   **绝不**进 `content`、日志或返回值。
5. **落盘位置不得占用智能体 owner 的 scratch**（`scratch/agent-*` 会卡完成闸门）；
   用网关管理的临时区目录（飞书：`scratch/inbound-attachments/…`）。

参考实现：`src/shepherd/gateway/feishu_adapter.py`（`_inbound_image_manifest` /
`_download_inbound_image` / `_extract_post_text`），设计见
[网关与消息管线](../design/gateway.md) §3.6。

## 五、接入新平台的清单

1. 实现 `PlatformAdapter` 的六个必备方法
2. 把平台事件映射为 `InboundMessage`（注意 `mentions` 用于群聊归属判定）
3. 按需覆盖状态钩子（多数平台建议实现 `on_processing_start`）
4. **平台自带长连接时**：实现 `run()` / `stop()`（+ `stats()`），把握手、重连退避、看门狗、断连处置全部收进适配器内部（§4.2）；连接由宿主驱动的平台跳过本步
5. 在网关注册该适配器，并按平台配置提供凭据
6. 补测试：入站解析（正常/异常负载）、出站发送（成功/失败）、钩子行为、降级路径；自带连接循环的平台另补「断连后重连」「停机后 `run()` 收口」「宿主零私有访问」

---

# 第二部分：模型 Provider 适配器

## 六、动机

不同模型厂商的**缓存机制**差异很大，直接用同一套请求策略会白白丢掉成本优势。Provider 适配器层负责「按模型特性组装请求 + 追踪缓存收益」。

差异不止影响**成本**，也影响**正确性**：输出预算的参数名、截断的信号词汇、思考（推理）内容的字段位置，各家都不同。
判错会让「输出预算耗尽、正文为空」看起来像「模型没有回复」—— 归一化要求见 §7.2。

## 七、各厂商差异总览

厂商差异分两类，两者都在适配器层归一化，**调用点不感知厂商**：

- **影响成本**的缓存机制（§7.1）
- **影响正确性**的参数与响应约定（§7.2）

### 7.1 缓存策略

| 机制 | 说明 | 适配要点 |
|---|---|---|
| 字节级前缀缓存 | 请求前缀与上次**逐字节相同**即自动命中 | 前缀必须完全不变（改一个空格即全失效） |
| 显式缓存 API | 通过标记缓存断点指定可缓存内容 | 为系统提示与静态工具定义打锚点 |
| 缓存控制标记 | 按内容块声明临时缓存 | 给系统提示与工具定义打标记 |
| 无缓存 | 厂商不支持 | 保持标准行为（成本更高，功能正常） |

**共同前提**：无论哪种机制，**会话内的前缀必须保持不变**。

### 7.2 参数与响应差异（输出预算 / 截断 / 思考）

以下五处差异决定「一轮调用是怎么结束的」。适配器必须把它们归一化成调用点可直接判读的统一结构。

**① 截断的信号词汇**

- OpenAI 兼容风格（含 DeepSeek / Kimi / GLM / Qwen 等）：`finish_reason: "length"`
- OpenAI Responses：`status: "incomplete"` + `incomplete_details.reason: "max_output_tokens"` ——
  **不是 `length`**；`status: "completed"` ⇒ `stop`
- Anthropic Messages：`stop_reason: "max_tokens"` —— **不是 `length`**
- Gemini 风格：`finishReason: "MAX_TOKENS"`；Bedrock Converse：`stopReason: "max_tokens"`

⇒ 适配器负责映射到统一枚举（`length` / `stop` / `tool_calls` / 其它）；调用点只读统一值。

**② 输出预算的参数名**

- OpenAI 兼容：`max_tokens`；**部分新模型改用 `max_completion_tokens`**（传旧名会被拒）
- OpenAI Responses：`max_output_tokens`（不发 chat 的 `max_completion_tokens` / `max_tokens`）
- Anthropic Messages：`max_tokens`（必填）
- Gemini 风格：嵌套的 `maxOutputTokens`

⇒ 参数名由适配器决定，调用点只表达「预算多大」。

**③ 思考字段与「思考预算」**

- DeepSeek：顶层 `reasoning_content`（部分网关叫 `reasoning`）
- OpenAI Responses：`output` 里的 `reasoning` 项（`summary` / `content` 数组）；
  思考强度在 `reasoning.effort`（**不是**顶层 `reasoning_effort`，后者是 chat-only）
- Anthropic Messages：`content` 中的 `thinking` / `redacted_thinking` **块**；且**思考预算需显式声明**，并受「必须小于输出预算」约束
- 思考不可见的厂商：正文无思考字段，只有用量里的推理明细
- 思考强度（仅 OpenAI 兼容 Chat Completions 的 GPT-6.x / DeepSeek V4.1）：顶层 `reasoning_effort`；
  DeepSeek V4.1 支持 `none`（关闭 thinking，可同发 `thinking: {"type": "disabled"}`），
  GPT-6.x 拒绝 `none`。映射与取值校验在方言层（`ProviderDialect.reasoning_fields`），
  其它模型与 Anthropic 路径**不发**该字段（出处：官方 docs 2026-12-16）

⇒ 适配器负责「提取思考长度」，也负责「思考预算与输出预算的约束校验」（违反即早响，别等到请求被拒）；
也负责「把思考强度映射成厂商可接受的取值」（未知值 / GPT-6.x 的 `none` 在配置期抛 `DialectError`）。

**通道分离契约（#256）**：思考**绝不进入** canonical `content` ——
`thinking` / `redacted_thinking` 块、`reasoning_content` / `reasoning`、
Responses `reasoning` 项只走 `thinking_blocks` + `reasoning_len`；
`content` 只放用户可见正文。响应归一化结构另外携带 `provider`（方言名）与
`api_style` 供可观测性记录。OpenAI 兼容网关把 reasoning 折叠进 `content`
的响应无法靠字段分离识别 —— 由循环层入口规范化（`normalize_assistant_content`，
见 `docs/design/core-loop.md` §⑦-bis）按形状拆分；适配器层与循环层的边界保持清晰。

**④ 思考是否占用输出预算**

- 主流实现**都占**：思考与正文共享同一个输出上限
- ⇒ 同样的预算，各家留给正文的余量不同 ⇒ **预算默认值不可跨厂商照抄**，只能按厂商实测（判据与处置见 `docs/design/llm-output-budget.md`）

**⑤ 用量字段名**

- `completion_tokens` / `prompt_tokens` ↔ `output_tokens` / `input_tokens`（Responses 同 Anthropic 口径）；
  思考 token 的明细字段位置各家也不同

⇒ 由适配器归一化为统一结构（缓存监控与输出预算判据都依赖它）。

**实现形态**：差异**收敛在适配器层**，不散在调用点。适配器至少提供四件事 ——

1. **请求参数组装**：预算参数名、思考开关与思考预算、思考强度映射
2. **响应归一化**：截断信号、思考长度、用量字段
3. **能力声明**：是否支持思考、是否必须声明思考预算、输出预算上限
4. **约束校验**：参数间的依赖关系（如思考预算 < 输出预算）

调用点（循环层）只依赖统一枚举与统一结构。参考形态：以 `api_mode` 注册表查适配器，抽象里带上「消息转换 / 工具转换 / 参数构造 / 响应归一化 / 截断信号映射」这组钩子。

## 八、前缀不可变约束

上下文装配必须保证系统提示前缀在会话中**永不改变**：

```
固定区（前缀，冻结后不可改）
├── 人格基底
├── 工具定义（JSON Schema）
└── 技能索引
──────────────────────────
动态区（可变，不影响前缀）
├── 记忆注入
└── 对话历史（只追加）
```

**实现约束**：

- 前缀在会话开始时**冻结**（记录哈希）；后续装配时校验；发现变化则告警
- 违反约束的常见操作（**反面清单**）：
  - 系统提示中拼接时间戳或每次变化的动态内容
  - 把技能全文按需加载进系统提示（正确做法：技能内容放消息体，不放系统提示）
  - 工具定义列表在会话中途变化

## 九、缓存收益可见

每次模型调用后提取缓存指标并累计：

- **指标**：输入 token 数、命中缓存 token 数、命中率、新写入缓存 token 数、节省成本
- **来源**：各厂商响应中的用量字段（字段名不同，由适配器归一化）
- **用途**：会话结束时可输出成本摘要；命中率过低时告警（前缀策略可能有 bug）

## 十、接入新模型厂商的清单

1. 实现 Provider 适配器：请求组装（含缓存标记/锚点）、响应解析（含用量与缓存字段归一化）
2. 声明该厂商的缓存机制类型；若为前缀缓存类，接入前缀冻结与校验
3. 注册到 Provider 注册表（厂商 → 适配器）
4. 无缓存能力的厂商使用通用适配器（降级路径）
5. 补测试：请求组装、缓存指标解析、无缓存降级
6. 声明输出预算：**参数名**（含新模型的重命名）、默认值与上限（§7.2 ②）
7. 实现响应归一化：**截断信号 → 统一枚举**、思考长度、用量字段（§7.2 ①③⑤）
8. 思考类厂商：声明思考预算，并实现与输出预算的**约束校验**（§7.2 ③）
9. 补测试：截断信号归一化、预算参数名、思考字段提取、约束校验（§十二）

---

## 十一、代码位置

- `src/shepherd/gateway/adapter_base.py` — 平台适配器契约与统一数据结构（`PlatformAdapter`、`InboundMessage`、`PlatformUser`、`SendResult`、**生命周期契约 `run()/stop()/stats()` 与宿主侧驱动 `run_adapter_in_thread`**）
- `src/shepherd/gateway/feishu_adapter.py`、`cli_adapter.py` — 平台实现；牧笛已插件化（`src/shepherd/plugins/platforms/flute/adapter.py`）
- `src/shepherd/providers/_registry.py` — Provider 注册表
- `src/shepherd/providers/adapters.py` — Provider 适配器与各厂商实现
- `src/shepherd/providers/provider_dialect.py` — 各厂商方言（预算参数名 / 截断词汇 / 思考形态 / 约束校验）
- `src/shepherd/providers/cache_monitor.py` — 缓存指标收集与告警
- `src/shepherd/context/append_only.py` — 前缀冻结与校验

---

## 十二、导入边界：`providers` 包不 eager 拉适配器

包被 import **不等于**装了适配器依赖 —— 这是契约，不是优化。

`shepherd/providers/__init__.py` 是对外的**惰性再导出门面**（PEP 562 的模块级
`__getattr__`，实现在 `src/shepherd/_lazy.py`）：名字在**首次访问**时才导入对应子模块，
`__all__` / `dir()` / `from shepherd.providers import X` 的对外契约一个不少。
`shepherd/context/__init__.py` 同理（`context` 是门面，import 它不装 budget/builder/window）。

**为什么写进契约**：`adapters.py` 顶层 `import httpx`。eager 时代任何对包内子模块的
import（例如 `providers.model_catalog` —— 窗口解析、配置校验、启动播报的远亲依赖）
都会先把 `httpx` 拉进 `sys.modules`，在没有 httpx 的解释器（系统 python3）上直接
`ModuleNotFoundError`。2026-12-03 的 `ExecStartPost` 事故就是这条链（§7.2 of
`docs/design/configuration.md`）：`Type=simple` 下 helper 导入失败 = 整个网关单元 failed。

**判据**（`tests/test_import_laziness.py`）：用一个 meta_path 阻断器**把 httpx 拦掉**后，
`import shepherd.context.window` / `shepherd.locales` / `providers.model_catalog` 仍必须
成功且 `'httpx' not in sys.modules`；而访问 `shepherd.providers.get_adapter`（要适配器）
仍然按需失败 —— 「延后」而不是「删掉」。**新增子模块导出时，登记到 `_EXPORTS` 里，
不要在 `__init__` 写回 `from .x import y`。**

## 十三、验证方式

```bash
# 平台适配器契约与实现
python3 -m pytest tests/test_gateway_adapters.py -q

# 生命周期契约（run/stop 归插件、默认实现不接管、宿主零私有访问、重连退避曲线）
python3 -m pytest tests/test_adapter_lifecycle_contract.py -q

# Provider 适配器与缓存监控
python3 -m pytest tests/ -k provider -q

# 厂商方言（预算参数名 / 截断词汇 / 思考预算与约束）
python3 -m pytest tests/test_provider_dialect.py -q

# 输出预算与截断判据（参数名 / 截断信号 / 思考字段）
python3 -m pytest tests/test_llm_truncation.py -q

# 前缀不可变
python3 -m pytest tests/ -k append_only -q

# 导入边界（拦掉 httpx 后轻消费者仍可导入；适配器按需才失败）
python3 -m pytest tests/test_import_laziness.py -q

# 全量
python3 -m pytest tests/ -q
```

---

## 十三、兼容性说明

- **新增必备方法属于破坏性变更**：会使既有适配器无法实例化。扩展能力请优先用**可选钩子**（默认空实现），而不是往必备集合里加方法 —— 生命周期 `run()/stop()/stats()`（§4.2）正是按这条纪律落地的：有默认实现 ⇒ 已有适配器零改动
- **`SendResult` 字段只增不改**：下游依赖它判断成功与否
- **协议字段命名稳定**：`InboundMessage` 的字段名是跨平台契约，重命名需同步所有适配器与测试
- **生命周期只有契约入口**：宿主驱动适配器**只能**走 `run() / stop() / stats()`；任何 `adapter._x` 形式的私有访问都是回归（`tests/test_adapter_lifecycle_contract.py` 有源码级判据守着）
