# 模型输出预算与截断处理

> 本文档面向所有贡献者。它描述的是**规则**（谁在什么条件下做什么），不是运维操作手册。

## 一、定位

长任务智能体在长轮次（turn 10+）里，偶发出现「停在一个空白回复」的现象：日志写 `exit=empty_content`，用户侧只看到空白。
本文档定义这类现象的**判据、处置与可观测性**，覆盖四个模块：

- `src/shepherd/core/llm.py` —— 请求参数与响应解析
- `src/shepherd/core/loop.py` —— 重试、退出原因与收尾
- `src/shepherd/providers/adapters.py` —— 请求结构的默认值
- `src/shepherd/config_loader.py` —— 配置默认值与注入

## 二、判据：为什么"模型返回为空"是一个错误归因

响应里的**三个字段**决定了一切，而它们此前**都没有被读取**：

- `finish_reason` —— `stop` / `length` / `tool_calls` / 其它
- `reasoning_content` —— 思考内容（推理型模型独立字段，与 `content` 并列）
- `usage.completion_tokens` —— 实际产出的 token 数（**含思考 token**）

一个反直觉但关键的事实：**`content` 为空 ≠ 模型没有输出**。
当输出预算被思考吃满时，形态是：

```
usage.completion_tokens == max_tokens   （预算耗尽）
finish_reason == "length"               （被截断）
content == ""                            （答案区为空）
tool_calls == []                         （也没有工具调用）
```

此时模型**确实产出了 token**，只是全部落在思考里。把它记成「模型返回为空」会误导后续所有判断（包括"重试一下就好了"这种错误处置）。

## 三、关键决策

### 1. 可观测性先行

逐轮日志必须能**一眼区分**三种情形，而不是统一记成"空"：

```
[loop] turn N: content_len=0, tool_calls=0, finish=length, reasoning_len=<n>, out_tokens=<n>, in_tokens=<n>, latency=<ms>
```

字段只增不改：既有的 `content_len` / `tool_calls` / `latency` 语义不变。

### 2. 输出预算必须可配

`max_tokens` 不得硬编码在调用点。它应当是**模型配置的一部分**，与 `context_length`、`reasoning_effort` 同级：

- 配置未显式声明时，行为与改动前**逐字一致**（默认值不变）
- 配置显式声明时，请求 payload 使用该值

理由：**上下文长度与输出预算必须匹配**。上下文开得很大（数十万 token）而输出只有几千 token 时，推理型模型的长思考会直接吃掉全部输出预算。

同一层级还有**思考预算**（`model.thinking_budget`，默认不声明）：只在需要显式声明思考预算的厂商上生效，
且必须**小于**输出预算（思考与正文共享同一个输出上限）——违反该约束在**配置期**报错，不发请求。
参数名与约束由适配器层负责（`src/shepherd/providers/provider_dialect.py`）。

**思考强度**（`model.reasoning_effort`，默认 `medium`）通过 OpenAI 兼容 Chat Completions
顶层字段 `reasoning_effort` 透传到请求体（映射与判据同样在 `provider_dialect.py`，
`ProviderDialect.reasoning_fields`），**只对目标模型族发送**（出处：官方 docs 2026-12-16）：

- **DeepSeek V4.1**（`deepseek-flash` / `deepseek-v4.1*`）：`none` → `none`（关闭 thinking，
  同时发 `thinking: {"type": "disabled"}`，显式 `thinking` 优先于 `reasoning_effort`）；
  `minimal`/`low` → `low`；`medium`/`high`/`xhigh` → `high`；`max`/`ultra` → `max`。
- **GPT-6.x**（`gpt-6` 前缀）：`low`/`medium`/`high`/`xhigh`/`max` 原样发送，`minimal` → `low`；
  **拒绝 `none`** 与未知值 ⇒ 配置期抛 `DialectError`（文案列出合法值）。
- **其它 `openai_chat` 模型**（`gpt-4o` / `kimi` / `qwen` / `deepseek-chat` 等）**不发**该字段，
  保持请求体逐字兼容；**Anthropic 路径不发**（已有 `thinking_budget`，不混用）。
- 模型族判据与网关 prompt pack 选择（`src/shepherd/gateway/tool_use_enforcer.py` 的
  `detect_prompt_pack`）**共用同一份正则**（`detect_model_family`）—— 边界匹配：
  `gpt-60` 不命中 GPT-6.x，`deepseek-v4.10` 不命中 V4.1。

`model.reasoning_effort` 的 `from_config` 路径不传 ⇒ 视为未声明（旧行为不变）；
`from_merged_config` 读合并后的 `model.reasoning_effort`（默认值唯一真源在
`config_loader.DEFAULT_CONFIG`）。

### 3. DeepSeek V4.1 reasoning_content 回放

DeepSeek V4.1（`deepseek-flash` / `deepseek-v4.1*`）在**请求携带 `tools`** 时，要求把
上一轮 assistant 的 `reasoning_content` 完整回传，否则直接 400 或丢失推理链。规则
（出处：官方 docs 2026-12-16）：

- **响应解析**：`src/shepherd/core/llm.py::_chat_openai` 取出思考文本（`REASONING_FIELDS`
  声明的 `reasoning_content` / `reasoning`），**仅当**模型族为 `deepseek_v4.1`
  （`detect_model_family`）且文本非空时，返回 `thinking_blocks=[{"type": "thinking",
  "thinking": <text>}]`（OpenAI 格式，不伪造 `signature`）；`reasoning_len` 仍记录完整
  长度（所有模型）。`content` 只放最终正文，思考文本不混入用户可见内容。
- **请求转换**：assistant 消息的 content blocks 里含思考块（`REASONING_BLOCK_TYPES`：
  `thinking` / `redacted_thinking`）时，**仅当本次请求带 `tools` 且模型族为
  `deepseek_v4.1`**，在生成的 assistant message 上加 `reasoning_content`；多个思考块
  按出现顺序用 `"\n"` 拼接、保留原文；`tool_calls` / `content` 结构不变。
- **`tools` 为空/None（如 closeout 轮）不回传**：按「requests carrying tools」条件。
- **其它模型逐字兼容**：`gpt-4o` / GPT-6.x / 其它 `openai_chat` 模型忽略思考块、
  不回传 `reasoning_content`，请求体与改动前一致；`_chat_anthropic` 行为不变
  （它走自己的 `thinking` 块 + `signature` 回传）。
- **跨轮**：`src/shepherd/core/loop.py` 把 `result["thinking_blocks"]` 放在 assistant
  消息最前面回传，下一轮 `_chat_openai` 据此取回思考文本；thinking 块本身已进 assistant 消息，
  不改用户可见正文或工具结果。

已知边界：这不是「思考内容必须常驻历史」的通用机制——只处理现有工具调用流程；历史压缩
策略由下一条 §3.2 保护。`openai_responses` 路径（§3.1）回放的是 Responses 的 `reasoning`
项原样回传，不走 chat 的 `reasoning_content` 规则。

### 3.1 OpenAI Responses 方言（`openai_responses`）

`api_style: openai_responses` 时请求走 `POST {base_url}/responses`、系统提示放
`instructions`、消息转 `input` 项（`input_text` / `output_text` / 顶层
`function_call` / `function_call_output`）、工具定义无 `function` 外壳。
预算与思考字段由 `OPENAI_RESPONSES_DIALECT` 声明：

- 输出预算：`max_output_tokens`（不发 `max_completion_tokens`）
- 思考强度：`reasoning: {"effort": ...}`（**不发**顶层 `reasoning_effort` —— 那是
  chat-only，在 Responses 下会 400）；映射与 chat 共用同一份家族映射；
  DeepSeek `none` 在 Responses 下不发顶层 `thinking` 字段
- 响应：`output[].type == "message"` 的 `output_text` 收正文；`function_call` 转 loop 的
  `tool_calls`（`id` 取 `call_id`）；`reasoning` 项计入 `reasoning_len` 并原样进
  `thinking_blocks`，下一轮原样回传（stateless 最小 replay，不做 chat 的
  `reasoning_content` 拼接）
- 截断：`status: "incomplete"` + `incomplete_details.reason: "max_output_tokens"`
  归一化为 `length`（`completed` ⇒ `stop`）；用量 `input_tokens` / `output_tokens`
- 显式思考预算 `thinking_budget` 在 Responses 方言不支持（配置期 `DialectError`），
  用 `reasoning_effort` 表达
- 配置期 fail-fast：GPT-6.x + 官方 `api.openai.com` + `openai_chat` ⇒ `DialectError`
  （要求 `openai_responses`；relay host 不受影响）

完整差异表与限制见 [provider-endpoint.md](provider-endpoint.md) §十一；
验证：`pytest tests/test_openai_responses.py -q`。

#### 3.2 reasoning-replay 保护是显式 opt-in（#151e / #167）

需要 reasoning replay 的模型族（DeepSeek V4.1：`deepseek-flash` / `deepseek-v4.1*`；
GPT-6.x：`gpt-6*`）在 `ContextBuilder` 压缩时会走 `_keep_head_tail_turns` 摘掉中段并
splice 摘要 —— 丢 reasoning 项、破坏 DeepSeek prefix cache。但**压缩是默认标配**：
模型族不能改变默认行为，只有用户显式 opt-in 才跳过（0.2.3 / #167 修正 #165 的默认关闭）。

- 判据真源：`providers/provider_dialect.py::requires_reasoning_history_preserved(model)`
  （复用 `detect_model_family`；`gpt-60` / `deepseek-v4.10` 不命中），
  `context/window.py::compression_policy` 模型感知。
- **默认（`context.compression.preserve_reasoning_history` 缺省或 `false`）** ⇒ 完全沿用
  v0.2.2：reasoning 模型族同样 `enabled=True`（`conservative` 规则也照 v0.2.2）。
- **显式 opt-in `preserve_reasoning_history: true`** 且 reasoning 模型族、且
  `context.compression.enabled` 未显式声明 `true`、且当前原本会启用 ⇒ `enabled=False`，
  策略暴露 `reasoning_history_preserved=True` / `disabled_reason="reasoning_replay"`，
  `describe()` / `to_json()` / `profile get` 派生事实与一次性日志（按模型去重，不每轮刷）
  都说明原因；`ContextBuilder` 在 `enabled=False` 时 `should_compress()` 恒假，不调用
  compressor、不改写 messages。
- 显式 `context.compression.enabled: true` ⇒ 优先于该 flag，保持开启（用户承担 reasoning
  丢失 / cache 失效风险）；显式 `false` ⇒ 照旧关且 `disabled_reason=None`（用户自己关的）。
- 非 reasoning 模型族设 flag ⇒ 不适用，保持默认压缩开，不报错。
- 与调用前预算闸（#148b）的关系：不压缩时如果仍然超窗（`估算 + 输出预算 > 窗口`），
  `core/loop.py` 在调用前结构化拒绝（`exit_reason=context_overflow` 带诊断数字），
  而不是发出请求换回 400。
- 测试：`tests/test_context_window.py`（默认开 / flag true 跳过 / 显式 true 优先 /
  显式 false / 非 reasoning 族不适用 / `declared_paths=None` / 保守规则回归 / helper 边界 /
  日志一次 / 真实配置 origin 面）与 `tests/test_message_processing.py`（`enabled=False` 时
  compressor 不被调用、messages 不被改写）。

### 4. 截断与真·空必须分流

两者病因不同，处置也必须不同：

- `finish_reason == "length"` ⇒ 判为「**输出预算耗尽**」⇒ 触发**续写**（附一条"请继续输出结论"的消息），而非原样重试
- 原样重试对"预算耗尽"**必然再犯**（同样的上下文 + 同样的预算 ⇒ 同样的截断），属于无效重试
- 真·空（无 `finish_reason` 或非 `length`）⇒ 保留既有的一次性重试

条件必须显式：**仅 `length` 触发续写**，且有次数上限，避免变成无限循环。

### 5. 退出原因与用户可见反馈

空返回**不得**被上报为"正常完成"——否则消费方（总结、状态播报）无从解释，用户只看到空白。

- 退出原因需要与"正常收尾"区分开（独立的 `EXIT_EMPTY_CONTENT`）
- 面向用户的收尾应当给出**可执行的解释句**（例：本轮输出预算耗尽、已完成的部分已保留），而不是空字符串或 `(empty)` 占位符
- 正常回合的文案**逐字不变**（避免"为了解释异常而改变正常体验"）

## 四、代码位置

- 请求与解析：`src/shepherd/core/llm.py`（payload 构造 / 响应字段提取）
- 逐轮日志与退出原因：`src/shepherd/core/loop.py`（逐轮日志、空返回分支、`EXIT_*` 常量）
- 请求默认值：`src/shepherd/providers/adapters.py`
- **厂商方言（声明侧）**：`src/shepherd/providers/provider_dialect.py`（预算参数名 / 截断词汇 / 思考形态 / 思考强度映射 + 约束校验）
- 配置默认与注入：`src/shepherd/config_loader.py`、`src/shepherd/gateway/run_feishu.py`
- **跨厂商差异的归一化契约**（预算参数名 / 截断信号 / 思考字段）：`docs/contracts/adapter-contract.md` §7.2
  —— 本文只定义判据与处置；**厂商差异一律在适配器层归一化**，调用点不感知厂商

## 五、验证方式

1. **回归样本**：构造「`completion_tokens == max_tokens` 且 `content` 为空」的响应对照 ⇒ 断言
   - 日志出现 `finish=length` 与 `reasoning_len > 0`
   - **不再**出现 `exit=empty_content`（应由续写路径接管）
2. **正向对照**：正常文本回复（`completion_tokens < max_tokens`）行为逐字不变
3. **参数化**：配置显式声明输出预算 ⇒ payload 实测生效；不声明 ⇒ 沿用默认值
4. **reasoning_content 回放**：`tests/test_deepseek_reasoning_replay.py` —— V4.1 带 tools 回传
   / 无 tools 不回传 / 非 V4.1（gpt-4o、GPT-6.x）请求体不出现 `reasoning_content` /
   多 thinking 块按序拼接 / loop 端到端第二轮 payload 带 `reasoning_content`
5. **全量回归**：`pytest` 全绿 + 文档门禁（`scripts/check-docs.sh`）与内容合规检查通过

## 六、已知限制

- **成本**：提高输出预算会增加单次调用成本 ⇒ 默认值保持不变，仅在需要时按配置开启
- **续写**：会多一次调用 ⇒ 必须限制为「仅截断时触发 + 次数上限」
- **消息序列合法性**是另一类会导致空返回的土壤（非法 role 交替会让部分上游返回空内容），
  其前置修复属于**独立议题**，不在本文档范围内
- 上游参考实现（`conversation_loop.py` 的截断识别与续写、`turn_finalizer.py` 的异常收尾解释、
  `agent_runtime_helpers.py` 对 `reasoning` / `reasoning_content` / `reasoning_details` 的保留与回传）
  可作为实现时的对照，但**代码不共享**，本仓库独立实现
