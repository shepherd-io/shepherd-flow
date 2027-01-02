# 核心循环与上下文完整性

> 智能体一次执行的主循环如何组装上下文、调用模型与工具，以及为什么「工具调用必须成对」是一条硬不变量。
> **面向读者**：修改执行循环、上下文构建或工具注册的贡献者。
> **前置阅读**：[工具系统](tool-system.md)、[会话、上下文与记忆](session-and-memory.md)

---

## 一、定位

主循环做四件事：**组装上下文 → 调用模型 → 执行工具 → 把结果送回模型**，如此往复直到得出答复。

循环本身不复杂，复杂的是**它的不变量**：一次执行会在数据库里留下会话记录，任何一环的错位（工具调了没有结果、结果找不到调用、结果先于调用出现）都会让后续回放、审计和上下文重建全部失真。

所以核心循环配一条**配对校验**：工具调用必须成对，且顺序正确。

---

## 二、术语

- **turn（回合）**——一次模型调用，以及它产生的全部工具调用
- **step（步）**——一个具体的工具调用（一次 call + 它对应对的 result）
- **配对（pairing）**——`tool_use` 与 `tool_result` 通过 **id** 一一对应

一个 turn 可以包含多个 step（同一步里并行调多个工具是正常行为）。

---

## 三、上下文组装

每次调用模型前，循环把几类内容组装进上下文：

1. **会话上下文**——历史消息与当前输入
2. **技能注入**——按当前任务匹配的技能内容被注入（见[技能系统](skills.md)）
3. **工具注册表**——可用工具清单（含授权级别与描述）
4. **状态与审批接口**——用于向用户回报进度、请求审批

**工具注册表是单一入口**：内置工具在循环启动时集中注册，审计日志等横切能力通过注册表注入——而不是散落在各个工具实现里。

---

## 四、配对不变量

**一次工具调用必须有一个配对的 result；一个 result 必须来自一次调用；result 不得先于调用出现。** 同一 id 不得重复出现。

五类失配会被检查出来：

| 失配 | 含义 |
|---|---|
| **孤儿调用** | 有 call、无 result（调用了但没拿到结果） |
| **孤儿结果** | 有 result、无对应 call（结果来历不明） |
| **时序错位** | result 出现在 call 之前 |
| **重复** | 同一 id 被 call 两次或被 result 两次 |
| **并行误判** | 同一步并行多个工具时，必须按 **id 精确匹配**，不能按顺序猜 |

**为什么按 id 而不是按顺序**：并行调用是合法且常见的（一次 turn 里同时读文件、搜代码、查数据库）。按顺序配对在并行场景下必然错位——只有 id 是无歧义的。

---

## 五、校验如何接入

1. **默认开启，但可关**——全量检查集默认包含配对校验；需要时可按开关单独关闭
2. **结果落库**——校验结论写入上下文检查表，可按会话追溯
3. **离线回放可扫**——回放脚本可以扫描历史会话里的孤儿调用，用于事后审计

**为什么既在运行时校验又能离线回放**：运行时校验保证当场发现问题；离线回放能发现"当时没报但对不上"的历史数据——两者面对的是不同的时间窗口。

---

## 六、关键决策

| 决策 | 理由 |
|---|---|
| 工具调用配对作为**硬不变量**而非建议 | 配对错位会污染会话记录，进而影响回放、审计与上下文重建——必须当场拦 |
| 用 **id** 而非顺序配对 | 并行调用合法且常见，按顺序配对必然误判 |
| 校验默认开启、可单独关闭 | 默认安全；但允许在上游已保证的场景下省掉开销 |
| 校验结论**落库** | 会话级别的可追溯性：能回答"这次执行有没有结构性缺陷" |
| 既做运行时校验，也提供离线回放扫描 | 运行时抓当下，回放抓历史遗留 |
| 工具注册表作为横切能力注入点 | 审计、审批等能力集中接入，避免散落到每个工具 |

---

## 七、代码位置

- `src/shepherd/core/loop.py` — 主循环与工具注册
- `src/shepherd/core/llm.py` — 模型调用封装
- `src/shepherd/context/builder.py` — 上下文组装
- `src/shepherd/context/comparator.py` — 配对校验与全量检查集
- `src/shepherd/context/checker.py` — 校验结果落库
- `src/shepherd/skills/loader.py`、`injector.py` — 技能加载与注入
- `src/shepherd/tools/registry.py` — 工具注册表

---

## 八、验证方式

```bash
# 配对校验（孤儿 call / 孤儿 result / 时序 / 重复 / 并行）
python3 -m pytest tests/ -k "pairing" -q

# 全量
python3 -m pytest tests/ -q
```

手工路径：构造一段正常成对对话 → 校验应零误报；删掉一个 result → 应报孤儿调用；插入一个无来源 result → 应报孤儿结果；同一步并行两个工具 → 应按 id 精确配对、不误报。

---

## 九、已知限制

- **校验的是结构完整性，不是语义正确性**：成对的调用也可能"调了但结果无意义"——语义质量靠审查与验收
- **并行场景依赖上游正确写 id**：如果上游生成的 id 本身重复或缺失，校验会报"重复/孤儿"而非根因——排错时要结合原始会话记录
- **回放扫描依赖历史数据保留**：会话记录被清理后，历史窗口随之消失

## 十、工具消息回传与空转熔断

两条不变量，缺一条就会「模型以为工具没调过，于是原样再调一次」。

**① 工具调用与结果必须原样回传给模型**

- **Anthropic 协议**：`assistant` 消息里带上 `tool_use` 块，`user` 消息里带上
  `tool_result` 块，靠 `tool_use_id` 配对。
- **OpenAI 协议**：`assistant.tool_calls`（`function.name` + `arguments` JSON 串）
  + 独立的 `role="tool"` 消息（`tool_call_id`）。**不能拍平成文本** —— 拍平就等于
  把这一轮工具调用和结果整段抹掉。
- **thinking 块**：Anthropic 带思考时，`thinking` / `redacted_thinking` 必须
  **原样**（含 `signature`）放在 `assistant` 消息最前面回传；OpenAI 方言**不回传**
  `reasoning_content`（DeepSeek 等会 400）。

现场（2026-11-23）：OpenAI 方言侧把块拍平成文本，`tool_use` / `tool_result` 全丢，
模型每轮看到空的 assistant + 空的 user，同一个工具同样参数一路调到 `max_turns`
（60 轮）才退出。

**② 同一工具 + 同一参数重复 ⇒ 分级处理（不是一上来就杀 run）**

判据：`(工具名, 规范化参数)`（深排序 JSON，属性顺序不影响）。**双计数**：

- **连续链**：同签名连着出现才累加，中间插一个别的调用就回到 1
- **累计计数**：同签名在本次 run 内累计，不论连不连续 —— 补 `A, B, A, B` 这种交替
  （连续计数永远到不了 3，社区插件 `dsh-loop-brake` 也明说抓不到）

分级（默认值，参考 DeepSeek Harness 的 `[3, 5, 8]` 与 Hermes 的三层守卫）：

- 连续 **3 / 5** 次：**照常执行**，结果后**追加**一条 `[framework-note]` 提醒
  （回看上次结果、说明还缺什么、换工具或收窄参数）
- 连续 **8** 次或累计 **10** 次：**不执行**，回一条 `BLOCKED:` 合成结果 —— 阻断，
  但**不杀 run**，模型仍可收尾（这与「直接中断」不同）
- 连续 **12** 次或累计 **14** 次：以 `exit=tool_loop_repeated` 收手

**进展即清零**：同签名的结果与上次不同 ⇒ 说明拿到了新信息 ⇒ 双计数一起清零。
合法轮询（同参数、结果在变）因此永远不会被拦住；真空转（结果一字不差）才累积。

提醒只**追加**、不替换工具结果（审计里保留真实输出）；落 audit：
`tool_loop_blocked` / `tool_loop_breaker`。

实现在 `src/shepherd/core/tool_loop_guard.py`（判据与文案有独立单测
`tests/test_tool_loop_guard.py`），`loop.py` 只接线。

**阈值可覆盖**（写进 profile.yaml；不写就用默认值）：

```yaml
runtime:
  tool_loop_guardrails:
    remind_at: [3, 5]              # 连续第几次追加提醒
    block_after_consecutive: 8     # 连续第几次不再执行
    block_after_total: 10          # 同签名累计第几次不再执行（补交替调用）
    halt_after_consecutive: 12     # 连续第几次收手
    halt_after_total: 14           # 累计第几次收手
    args_preview_chars: 300        # 提醒里参数预览长度（50-4000）
```

坏值**只回落那一项**并打一行警告（守卫是兜底设施，不能因为一个写错的阈值
变成新的故障点）；`block_*` 必须小于对应的 `halt_*`，否则这两项一起回落默认。
`profile validate` 会把类型错误与顺序错误报成 `error`。

---

## 十一、轮次预算与异常出口

**问题（2026-12，GitHub #17）**：一次 run 烧掉 160 次工具调用后撞上轮次预算，投递层
把「最后一轮的中间叙述」当成最终回复，还在前面盖了一个 ✅。用户看到的是
「✅ 正在继续处理…」——**这是假回执**：活没干完，人以为干完了。同一处还有第二个错：
预算耗尽被说成「模型返回空内容」，用户据此做的下一步（重发同一条消息）也是错的。

根因不在 loop 会不会停，而在**出口没有类型**：所有收手方式都退回一个字符串，
投递层无从判断「这是结论还是残句」。

### ① 结局结构化：`RunOutcome`

`agent_loop_outcome()` 返回结构化结局，投递层按 `exit_reason` 分流，不再猜字符串。

| 字段 | 含义 |
|---|---|
| `text` | 交回的正文（异常出口下是**进度**，不是结论；零文字时为病因文案，绝不为空串） |
| `exit_reason` | 见下表，**唯一**的投递判据 |
| `tool_counts` | 本次 run 各工具实际执行次数（事实，不是模型自述） |
| `remaining` | 剩余轮次（>0 说明是主动收手，=0 说明撞墙） |
| `max_turns` / `finish_reason` / `interrupted_reason` | 归因细节 |
| `stop_reason` | **谁让它停的**（见下，不改 `exit_reason` 语义，GitHub #135） |
| `tool_failures` / `last_tool_error` | 框架判定为执行失败的工具调用次数 + 最后一次的一行截断摘要（≤ 200 字符，不写完整 stderr） |

| `exit_reason` | 何时 | 投递层行为 |
|---|---|---|
| `completed` | 模型给出最终文本并自然结束 | **逐字投递**，加 ✅（唯一允许加 ✅ 的出口） |
| `max_turns_exhausted` | 轮次预算用满 | ⏸ 信封 + 工具摘要 + 续跑提示，**无 ✅** |
| `interrupted` | 用户 `/stop` 或检查点命中 | ⏹ 信封 + 已完成的进度，**无 ✅** |
| `empty_content` | 返回空文本（区分输出预算 `length` / 真·空），或畸形 text-only content 被拒交付（见 ⑦） | 病因文案，**无 ✅** |
| `tool_loop_repeated` | 空转熔断（见 §十） | 熔断说明，**无 ✅** |
| `context_overflow` | 调用前预算闸拒绝（估算 + 输出预算 > 窗口，见 ③之二） | ⛔ 信封 + 诊断（估算/窗口/来源），**无 ✅** |

判据只有一条铁律：**只有 `completed` 是完成**。异常信封里不出现任何完成标识
（`⏸` / `⏹` 本身是符号类，`_ensure_done_prefix` 对其幂等，不会再叠一个 ✅）。

**`stop_reason`（GitHub #135）**——review 用它区分「强制边界拦截 / 模型选择 / 预算耗尽」，
不改上面 `exit_reason` 的取值与投递分流：

| `stop_reason` | 何时 |
|---|---|
| `model_stop` | 模型自己给出最终文本收尾（上一批工具无错，或遇错后先调过诊断工具再收尾） |
| `model_stop_after_tool_error` | 上一批工具调用有执行失败（`Error executing tool` 前缀）且模型**未再调工具**就收尾 |
| `model_malformed_text_only` | 模型把推理包装 / 伪工具调用 XML 当正文返回（`tool_calls=0`），带 steer 重试后仍畸形 ⇒ 原始畸形文本被拒交付（`exit_reason=empty_content`，GitHub #191） |
| `max_turns_exhausted` | 轮次预算用满 |
| `context_budget` | 调用前上下文预算闸拒绝（`exit_reason=context_overflow`） |
| `interrupted` | 用户 `/stop` 或检查点命中 |
| `other` | 空返回 / 空转熔断（细分看 `exit_reason`） |

- **计数口径**：只认框架合成的执行失败（`_tool_result_status` 同一判据）；在**模型顺序
  提交**阶段累加 ⇒ 并行工具组（#159）完成顺序不定时计数仍确定、不串轮。
- **不做自动重试 / 自动对账**：恢复由模型按提示词驱动；runtime 只做观测。
- 网关 `result` dict 带 `stop_reason` / `tool_failures` / `last_tool_error`，并打一行
  日志（stop_reason + 计数，不记会话内容）。

### ② 预算：默认 120，硬上限 200

`runtime.max_turns` 默认 **120**（`MAX_TURNS_MAX = 200` 是校验闸门）。历史上 20 →
60 → 120：20 是测试期压成本，60 仍会被一次真实交付（读文件 + 改 + 跑测试）烧穿。
120 是「一个交付单元」的量级；200 留给运维者按 Profile 显式抬高。

70% 处打一条**可观测**提示（日志 + audit `decision_type="budget_usage"`），
**不往上下文里塞东西**——提示是给人的，不是给模型的。

### ③ 收尾轮：最后 N 轮不给工具

`runtime.closeout_turns`（默认 `1`，`0` 关闭）——预算是 `max_turns` 时，前
`max_turns - reserve` 轮照常给工具，最后 `reserve` 轮**省略 `tools` 字段**并注入一次
`closeout_nudge`（框架消息，前缀 `[framework-reminder]`），逼模型把已有进展写成话。

三个必须守住的细节：

- **省略字段，不传空数组**：`tools: []` 在部分 OpenAI 兼容层直接 400；不带这个键各层都接受。
- **收尾轮仍可能吐工具块**：忽略它（日志 + 计数），不让它把收尾轮变回工具循环。
- **收尾轮还是不说话**：不重试、不判 `empty_content`，让循环落到预算耗尽出口 ——
  真实病因是「轮次用完了」，不是「模型返回空内容」。
- **`reserve` 必须 `< max_turns`**：等于 `max_turns` 就是整轮不给工具（配置错误），
  由 `config_validator` 报 `VALUE_INVALID`。

### ③之二 调用前上下文预算闸（GitHub #148b）

每次 `llm.chat()` 前（含收尾轮、在 nudge 注入之后）估算 model-visible 载荷：

- **口径**：`check_context_budget()` = system prompt + 整份 messages（含
  `tool_result` / `tool_calls` 等嵌套 block）+ 本次实际携带的 tool schemas，
  `json.dumps`（`ensure_ascii=False`）serialize 后用 `TokenBudget.estimate_tokens`
  （CJK 感知：ASCII 4 字符/token、CJK 1 字/token、其余 UTF-8 字节/4 向上取整）
  —— **上界近似**，不是精确 tokenizer（不转义中文，避免每字约 1.5 token 的虚高，
  GitHub #615）。
- **判据**：`estimated_tokens + max_tokens > context_length` 即 overflow（输出预算先
  从窗口里扣；`.threshold_tokens` 是压缩触发点，**不是**硬闸）。
- **窗口来源**：`resolve_run_context_budget()` 每个 run 只调一次
  `compression_policy()`（唯一解析顺序：`model.context_length` → catalog →
  family → fallback 256k 带 source）。解析失败 ⇒ fail closed（同样
  `context_overflow` 退出，说明里带原因），不静默放过。
- **出口**：**不调用 provider**，`RunOutcome.exit_reason = context_overflow`，
  `RunOutcome.context_budget` 落结构化数字（`estimated_tokens` / `max_tokens` /
  `context_length` / `window_source` / 分项估算）；文案含数字、来源与「缩小工具
  输出 / 清理历史后重试」的下一步，**不回 dump messages**；审计记
  `decision_type="context_overflow"`，日志一行 `[loop] ⛔ context overflow ...`。
- **in-loop 压缩先于溢出闸（GitHub #333）**：每次 `llm.chat()` 前（收尾轮同样，在
  nudge 注入之后、预算闸判定之前）先按同一份估算检查 `estimated_tokens > threshold_tokens`；
  策略允许（`compression.enabled` 且 `disabled_reason` 为空）时，run 级
  `_InLoopCompressor` 把中段轮次**按当前用户回合边界二分**：历史轮次交给
  `ContextCompressor` 生成摘要，摘要进 system 提示尾段的「历史摘要」区（多次压缩合并
  旧摘要，不追加到 messages）；当前回合被裁的工具轮次改走**确定性动作账本**（见 ③之三）。
  messages 只保留头部轮次 + 受保护尾部整轮（`tool_call` / `tool_result` 成对不拆散；
  `protect_last_n` 只数人类消息 + AI 文本结论，另受尾部 token 预算封顶：窗口 2.5%、
  10K–25K）。
  两次尝试之间要求估算增长 ≥ `1.25×`，单 run 最多 50 次；压缩无收益即封口，不重复重试。
  压缩批次记 `compression_batches` 台账，`compression_legality` /
  `reverse_completeness` 不变量不变。
- **为什么仍保留硬闸**：压缩器关闭（`enabled: false` 或 reasoning-replay opt-in
  `preserve_reasoning_history: true`）、压缩失败 / 无收益、或压缩后
  `estimated_tokens + max_tokens > context_length` 时，仍在调用前结构化拒绝
  （`exit_reason=context_overflow`），而不是把超窗请求发给厂商换回 400。摘要对
  reasoning replay / prompt cache 的影响见 `docs/design/configuration.md` §2.3
  （默认开启压缩，#151e / #167；显式 opt-in 才跳过）。

测试：`tests/test_context_budget_gate.py`（边界恰好等于/高 1 token、超大 tool
schemas、收尾轮同样检查、显式窗口来源优先、解析失败 fail closed、旧签名包装）与
`tests/test_in_loop_compression.py`（阈值触发、摘要进 system、多次合并、无收益封口、
工具配对、overflow 记中断、尾部保护口径）。

### ③之三 回合内压缩：当前回合动作账本（0.9.2 · GitHub #582 / #601）

决策记录见 [ADR-A113](../adr/ADR-A113-in-turn-compression-action-ledger.md)；本节是执行口径。

**边界（#582 的病根）**：in-loop 压缩把「当前用户回合自己的工具调用历史」当成早期对话
裁掉。`_turn_spans()` 按「用户文本 / tool_result 后的 assistant」切轮次，同一用户回合的
多次工具循环因此被当成多个 turn，`maybe_compress()` 只保护最近 5 条日志消息与当前用户
消息，同一回合后续的工具 span 不在保护区内。0.9.2 起 `_InLoopCompressor` 记下 run 起始
那条用户消息的**对象标识**（`current_turn_msg`），每次压缩定位其所在 span：该 span 及
其后所有 span 属于**当前回合**，之前的属于**早期历史**。边界只认 run 起始消息、不认
「最后一条 user 文本」（run 中途的 nudge / steer 也是 user 角色，不能把同一回合切成两半）。
当前用户消息所在 span 继续受 `_protected_ids` 保护；head / tail 策略、阈值、增长闸门
（`1.25×`）、attempt 上限（50）与 `compression.enabled` 语义均不变。

- **历史候选** → 继续走 `ContextCompressor.compress_turns()` 的 LLM 文本摘要
  （[ADR-A089](../adr/ADR-A089-context-compress-human-ai-text.md)：只读 text，工具消息
  不参与摘要），多次压缩合并旧摘要、不追加到 messages。
- **回合内候选** → **不送摘要模型**，改走确定性动作账本；只有回合内候选时跳过摘要 LLM
  调用（不为空摘要提前返回）。**未压缩与纯历史压缩的 system 提示与 0.9.1 逐字一致**。

**动作账本区块**：从被裁的 assistant `tool_use` 与 user `tool_result` 按 `tool_use_id`
配对、按执行顺序排列；一行一次调用：

- `#n`（提交账本时分配，多次压缩连续编号）· 工具名 · `args={...}` · 状态 · 短结果；
- 关键参数摘要：JSON 紧凑、key 排序、单字段约 200 字符，超长先缩叶子字符串（保持合法 JSON，
  key 名不丢）；敏感 key（`token` / `secret` / `password` / `authorization` / `cookie` /
  `api_key` / `credential` 等）与 `Bearer …` / `token=…` 形态值换成 `<redacted>`；
- 状态：`ok` / `error`（`is_error` 或框架失败前缀 `Error executing tool `）/ `missing`
  （找不到配对结果，不臆造）；
- 短结果摘要：去换行、脱敏、首约 160 字符；
- 单行上限约 400 字符；**不设静默丢弃条目的总数上限**（账本过大导致无收益 ⇒ 走既有
  no-gain 封口并保留可重试语义，不为压下去少记动作）；
- 账本按 `tool_use_id` 去重、保持首次出现顺序；多次压缩只追加新裁掉的调用；
- 以独立标题 `## 本轮已执行动作 · Current-turn action ledger` 注入 system 提示尾段
  （「历史摘要 → 本轮动作账本」分别成段，`_compose_history_summary`）；**不得**写成
  `[早期对话]` 或混进历史摘要正文。没有账本时不注入新区块。

**失败安全**：

- 账本更新只在**预算检查通过、确认应用之后**提交（与 `_record_batch` 同点）——
  `no-gain` / 摘要失败 / 异常时保持原 messages 与原账本，不出现「messages 没变但账本变了」；
- 账本构造失败（消息形状异常 ⇒ `ActionLedgerError`）时本次不裁剪回合内候选、不调用摘要
  模型，记录审计决策（`decision_type="in_loop_compression"`）并保持原 messages；
- 无历史摘要且无账本可记时不丢候选；历史摘要失败 / 无收益沿用既有封口（`blocked=True`，
  本 run 不再重试）。

**checker 审计列与检查**：

- `compression_batches` 经 audit.db 自愈 DDL 新增两列（旧库 `ALTER` 补列、旧行按 0，不占
  flow / runtime 迁移号）：`dropped_tool_calls`（本批次被裁的回合内 `tool_use` 数）、
  `accounted_tool_calls`（实际入账条目数）。loop 的 `_record_batch` 与 checker 落账同点
  带上两个计数。
- comparator 新增独立校验 `in_turn_tool_accounting`（不改 `turn_step_pairing` 原职责）：
  - 任一 in-turn 批次 `accounted_tool_calls < dropped_tool_calls` ⇒ `mismatch`，
    detail 标识 `in_turn_tool_history_dropped`；
  - **当前批次**有回合内丢弃、但本次请求 system 提示里找不到账本区块标记（且该请求确实带
    压缩产物：历史摘要或账本区块）⇒ `mismatch`，detail 标识 `in_turn_ledger_missing`；
    「当前批次」由 `ctx.compression.compression_id` 指定（跨 run 的旧 in-turn 批次只查计数
    守恒，不拿它要求当前 run 的账本）；
  - `dropped_tool_calls = 0` 的纯历史批次与缺列旧行不新增告警（forward-compatible）；
  - system prompt 由 `ContextChecker.check()` 传入 comparator，不靠 `summary_preview`
    的截断文本；每次 LLM 请求各落一条 `check_type="in_turn_tool_accounting"` 审计行。

**用户可见提示（#601）**：压缩成功必须让**人**看得见，且**永不进入模型上下文**。

- 仅在 `_InLoopCompressor` **确认应用**分支发出（与 `_record_batch` 同点），每次成功批次
  恰好一条；`no-gain` / 摘要失败 / 账本构造异常 / 跳过 / 未达阈值不发；
- 经 `StatusReporter.context_compressed` 专用方法，只带 8 个结构化字段：
  `compression_id`、`before_tokens`、`after_tokens`、`dropped_messages`、
  `dropped_tool_calls`、`accounted_tool_calls`、`ledger_entries`、`turn_range` ——
  **不含**摘要正文、账本正文、工具参数或结果原文；
- 通道：飞书 `framework_event=True` 走既有统一投递层（post+md，不受节流与 `show_tools`
  影响）；CLI / journald 走状态行；无会话 / 无适配器 / A2A 回合 / 牧笛回合 / Null 报告器
  ⇒ no-op，**不回落**成模型消息；
- 不向 `messages` 追加任何内容，不修改 system prompt / 摘要 / 账本；reporter 缺失 /
  不支持该方法 ⇒ 不发，reporter 抛异常 ⇒ 吞掉，不影响已提交的压缩结果与回合；
- 文案 `gateway.context_compressed`（zh / en 并轨），不新增配置键。

测试：`tests/test_in_loop_compression.py`（回合内账本、边界、脱敏、失败安全、多次压缩）、
`tests/test_in_turn_tool_accounting.py`（checker 计数守恒、当前批次范围、旧审计行）、
`tests/test_context_compressed_notice.py`（提示恰好一条 / 不发分支 / 不污染上下文 / 飞书
post+md / 无受众 no-op）。

### ④ 空回复只有一个真源

`empty_reply_text(exit_reason, finish_reason, *, stop_reason="")` 是**唯一**真源，
四种病因四种文案：

| 病因 | 文案说什么 | locale key |
|---|---|---|
| 轮次耗尽 | 「轮次预算耗尽」——不是模型空手 | `loop.max_turns_no_text` |
| 畸形 text-only content 被拒交付（`stop_reason == model_malformed_text_only`，本轮未执行过工具） | 推理文本 / 伪工具调用格式没有真实工具调用 ⇒ 未执行、不展示 | `loop.malformed_text_only` |
| 同上，但本轮**已执行过工具**（`tool_count > 0`，GitHub #286） | 已执行 N 次工具调用、改动已生效；最后一步的文本不展示，请核对已生效部分并回复「继续」 | `loop.malformed_text_only_after_tools` |
| 输出预算被思考吃满（`finish_reason == length`） | 输出预算耗尽 | `loop.empty_budget_exhausted` |
| 其余空返回 | 真·空 | `loop.empty_genuine` |

旧的 `commands.empty_response`（「模型返回空内容」）已删除——两套说法并存时，
预算耗尽必然被归因成模型空手。`empty_response_explanation()` 保留为旧签名薄封装
（读模块级状态 → 调同一个函数），不再各写一套。

### ⑤ 并发安全：ContextVar，不是模块级全局量

网页通道用 `create_task` + `run_in_executor` 跑轮次（`src/shepherd/plugins/platforms/web/server.py`），
同一进程里两个 run 交错执行。模块级 `_last_exit_reason` 会被后完成的那次覆盖，
于是**慢任务的 ⏸ 信封可能盖到快任务的回复上**。

所以真实路径只认两样：**返回值**（`RunOutcome`）或 `current_outcome()`（`ContextVar`，
按线程/任务隔离）。模块级全局量仅作为旧签名兼容通道保留，且 `_coerce_outcome` 在
`from_loop=True` 时要求**正文匹配**才采信，防止注入替身误取上一轮真实 run 的陈旧结局。

### ⑥ 代码位置与验证

- `src/shepherd/core/loop.py` — `RunOutcome` / `resolve_closeout_turns` /
  `agent_loop_outcome` / 收尾轮 / 各出口 / `empty_reply_text` /
  `malformed_text_only_kind`（#191 形状守卫）/
  `normalize_assistant_content`（#256 入口规范化）/ `check_context_budget` /
  `resolve_run_context_budget`
- `src/shepherd/gateway/core.py` — `_coerce_outcome` / `process()` 结局发布 / 信封
- `src/shepherd/gateway/run_feishu.py` — 空回复兜底改用同一真源
- `src/shepherd/config_loader.py` / `config_validator.py` / `config_schema.py` — 默认值与校验
- `locales/zh.yaml` / `locales/en.yaml` — `loop.*` 文案（两语言同步）

```bash
python -m pytest tests/test_loop_closeout.py tests/test_empty_reply_causes.py \
                 tests/test_gateway_abnormal_exit.py -q   # 本节专项
python -m pytest tests/test_loop_malformed_text_guard.py -q  # #191 形状守卫
python -m pytest tests/test_tool_failure_scope.py -q       # #135 停止原因与失败范围
python -m pytest tests/ -q                                # 全量
```

专项用例覆盖：收尾轮省略 `tools`（两种方言的请求体都断言「没有 `tools` 键」）/
收尾轮忽略伪工具块 / 零文字预算耗尽归因 / `closeout_turns: 0` 的零回归 /
预算耗尽与中断的信封无 ✅ / 并发两 run 的 `exit_reason` 不串台。

### ⑦ 畸形 content 形状守卫（GitHub #191）

**问题（2026-12）**：模型把**推理文本**（`<thinking>…</thinking>`）或**伪工具调用
XML**（`<read_file">…</read_file>`、`<terminal command>…</terminal>`）放进
`content`，同时 `tool_calls=0` / `finish_reason=stop`。旧出口判据是形状盲的
（「content 非空 + 无 tool_calls」⇒ `exit=completed, stop=model_stop`），网关
原样投递：模型想做的操作**一件都没执行**，人却收到一份「已完成」的答复。

**判据**（`malformed_text_only_kind(content, tool_names)`，`core/loop.py`）：

1. 先剥掉 Markdown 代码块（``` / ~~~ 围栏）与行内代码 —— 正常代码/文档答复里
   贴出的示例标签不算发作（误伤正常回答是这类守卫最常见的回归）；
2. 剩余文本出现 reasoning wrapper（`<thinking>` / `<think>` / `<reasoning>` /
   `<thought>` 任一标签）⇒ 命中；
3. 或出现伪工具调用 XML：标签名属**当前可用工具名**（来源 `registry.get_schemas()`，
   与策略收窄同源）或常见伪标签（`tool_call` / `tool_use` / `function_call` …），
   且 ① 有配对闭标签；或 ② 开标签形状畸形（属性位引号 / 裸词 / 自闭合）；或 ③ 常见伪标签出现在行首；
   - **Anthropic 风格冒号后缀（0.8.1 · #513 已落地）**：`<terminal: invoke name="terminal">`
     这类伪调用把冒号紧跟在工具名后；`_TAG_RE` 允许 `:` 进标签名，捕获到的是
     `terminal:`（带冒号）⇒ 不在已知工具名集合 ⇒ 三个形状判据全部跳过。判据先剥掉
     冒号后缀再按已知工具名匹配，且冒号后缀本身算「开标签畸形」⇒
     `pseudo_tool_call:<terminal>`（正常 `<terminal>` / `<terminal …>` 形状不变）；
   - **DSML 伪调用（GitHub #286）**：剥代码后的文本里出现 `｜｜DSML｜｜`（或
     `<|DSML|>` 形态）标记 ⇒ `pseudo_tool_call:dsml` —— DeepSeek DSML 片段的
     开标签前缀被服务端吃掉后只剩裸 `<terminal>` / `<command>`，收尾标记仍在，
     这个标记在正常答复里绝不出现；
   - **无闭标签的嵌套工具标签**：整段以已知工具裸开标签起头、紧跟另一个标签、
     全程无 `</tool>` ⇒ `pseudo_tool_call:<tool>`（正文里提到标签名不误判）；
4. 或**整段包装形态**（GitHub #253）：剥掉代码后的整段内容**只**由成对 XML-ish
   标签块组成（前后与块间仅空白）——
   - 块标签属结构包装标签（`<analysis>` / `<summary>` / `<plan>` /
     `<reflection>`，即模型会话语义压缩摘要 / 计划 / 反思的整体包装）⇒
     `reasoning_wrapper:<tag>`；只按整段形态认定（不按「出现即命中」），
     避免正常答复里原生 HTML 的 `<details><summary>…</summary></details>` 误判；
   - 或块标签是**非标准**标签（不在常见 HTML 标签表里）且块内（剥嵌套标签后）
     是成段文本（≥ 20 个非空白字符）⇒ `xml_wrapper:<tag>` —— 模型换一个新包装
     名也不会漏；短小的未知标签载荷（`<deploy_to_prod><env>dev</env></deploy_to_prod>`）
     与标准 HTML 标签块（`<div>` / `<details>` / `<span>` …）不命中（#218 契约不变）。

**处置**（`tool_calls == 0` 的非空 content 出口，镜像 `empty_retry_used`）：

- **首次命中**（非收尾轮）⇒ 带一条 `[framework-reminder]` steer
  （`loop.malformed_text_retry`）**重试一次**；畸形文本**不写回上下文**
  （in-context 范例会诱发下一次同样输出）；
  - 预算按**连续**畸形（streak）计（GitHub #286）：后续任一轮有工具**真正
    执行成功** ⇒ 重置重试预算（恢复后再撞畸形仍可再重试一次）；否则早期
    用过一次 retry 后，长 run 再撞一次畸形就被直接掐死（55/200 轮、已执行
    67 次工具的实测事故）。**连续**两次畸形仍 fail-closed，收尾轮不重试；
- **重试后仍畸形 / 收尾轮命中** ⇒ `exit_reason=empty_content`（既有异常出口语义，
  无 ✅）、`stop_reason=model_malformed_text_only`、`text=""` —— 原始畸形文本
  **不交付**；网关照旧用 `empty_reply_text(..., stop_reason=…, tool_count=…)` 的
  病因文案替代空白：未执行过工具 ⇒ `loop.malformed_text_only`，已执行过工具 ⇒
  `loop.malformed_text_only_after_tools`（不再说「工作没有执行」）；
- 命中文本同时**不**进 `_last_content`（预算耗尽兜底的「最后一段非空输出」同样
  不得把畸形文本交出去）；
- audit：`malformed_text_retry` / `malformed_text_rejected`（`context_snapshot`
  为结构化元数据 JSON——**不含**原始正文/CoT，见 §⑦-bis 可观测性），
  日志行 `[loop] 🧪 …retrying once with a steer` /
  `[loop] ⛔ …raw text withheld`。

### ⑦-bis 入口规范化与 provider 夹具（GitHub #256）

**问题**：上面的形状守卫（#254）只在**最终答复出口**、且只在 `tool_calls == 0`
时兜底；三个结构缺口仍在：

1. 已经写进 assistant 历史的 reasoning wrapper 会在下一轮被原样回放，变成
   in-context 范例（持续强化同一种输出形态）；
2. `tool_calls == 0` 仍把「任何非空 content」当合法最终答复——wrapper-only /
   压缩摘要 / 伪工具调用都会被交付；
3. `tool_calls > 0` 时畸形 wrapper 文本被丢弃却**没有计数**（静默积累）。

**方案**：在**入口**（写历史 / 交付之前）做一次规范化，保留 #254 出口守卫作兜底。

**1. provider 适配器通道分离**（`core/llm.py`）

- Anthropic `thinking` / `redacted_thinking` 块只进 `thinking_blocks` +
  `reasoning_len`，**不进入** canonical `content`；
- OpenAI Chat Completions 的 `reasoning_content` / `reasoning` 只进
  `reasoning_len`（DeepSeek V4.1 另保留 `thinking_blocks` 供回传），
  **不进入** `content`；
- OpenAI Responses 的 `reasoning` item 只进 `thinking_blocks` + `reasoning_len`；
- 响应归一化结果新增 `provider`（方言名）与 `api_style` 两个字段，供 loop
  可观测性记录（不参与控制流）；
- OpenAI 兼容网关把 reasoning **折叠进 content** 的形态，适配器只能如实透出
  —— 由下一层的入口规范化（形状判据）拆分。

**2. 入口规范化**（`normalize_assistant_content(content, tool_names)`，`core/loop.py`）

返回 `NormalizedContent(visible, wrapper_kinds, malformed_kind)`：

1. 剥 Markdown 代码块 / 行内代码后出现**伪工具调用** XML ⇒ 畸形
   （`visible=""`）—— **绝不**剥掉伪调用再把剩余内容当答案交付；
2. 受保护代码区间之外有**成对 reasoning wrapper 块**（`<thinking>` / `<think>` /
   `<reasoning>` / `<thought>`）⇒ 剥掉：
   - 剩余为空（wrapper-only）⇒ 畸形；
   - 剩余可见正文自身仍畸形（如压缩摘要整段包装）⇒ 畸形；
   - 否则 ⇒ `visible` 为可见正文，`wrapper_kinds` 记命中种类；
3. 没有可剥的成对块 ⇒ 退回 #254 的整段结构判据（#191 / #218 / #253 行为不变）。

**不新增任意标签白名单**：只剥已知 reasoning wrapper 的**成对块**；判定仍走
结构规则（整段成对块 + 成段文本 ⇒ `xml_wrapper`）。代码块 / 行内代码 /
标准 HTML（`<details><summary>` 等）里的标签不误判、原文逐字不改写。

**3. loop 三态**（`agent_loop_outcome` 每个 turn 取到 `result` 之后）：

- **可见正文 + reasoning wrapper** ⇒ 剥 reasoning 留正文：`content = visible`，
  **不重试**，交付可见正文；assistant 历史只写可见正文（下一轮不重放 wrapper）；
- **wrapper-only / 规范化后为空 / 伪工具调用** ⇒ 畸形：首次（非收尾轮）带
  `loop.malformed_text_retry` steer **重试一次**（原始畸形文本不写回上下文）；
  重试后仍畸形 / 收尾轮命中 ⇒ `exit_reason=empty_content`、
  `stop_reason=model_malformed_text_only`、`text=""`（拒交付，网关用
  `loop.malformed_text_only` 文案替代空白）；
- **`tool_calls > 0`** ⇒ assistant 消息的 text 块只放规范化后的可见正文
  （Anthropic 的 `thinking` 块仍按协议原样回传），并**记录** wrapper 出现
  （计数 + 日志 + audit，不静默丢弃）。

**4. 可观测性**（不新增表 / 列；**不记**原始正文、CoT 或 provider key）：

- 进程内计数：`wrapper_event_counts()` —— 键
  `"<provider>|<wrapper_kind>|<action>|<text|tool_turn>"` → 次数；
- 结构化日志行：`[loop] 🛡️ wrapper event: kind=…, action=…, provider=…,
  api_style=…, finish=…, content_len=…, turn=text|tool`；逐轮日志在命中时追加
  `, wrapper=<kind>`；
- audit 决策行（`context_snapshot` 为元数据 JSON，字段 `provider` /
  `api_style` / `model` / `finish_reason` / `wrapper_kind` / `action` /
  `content_len`）：
  - `malformed_text_normalized` — 混合形态剥 reasoning 留正文（`action=stripped`）；
  - `malformed_text_retry` / `malformed_text_rejected` — 畸形重试 / 拒交付
    （`action=retried` / `withheld`）；
  - `malformed_text_tool_turn` — `tool_calls > 0` 的 tool turn 上出现 wrapper
    （`action=stripped`）。

**代码位置与专项测试**：

- `src/shepherd/core/loop.py` — `normalize_assistant_content` /
  `NormalizedContent` / `wrapper_event_meta` / `record_wrapper_event` /
  `wrapper_event_counts`
- `src/shepherd/core/llm.py` — 三方言响应归一化（`provider` / `api_style` 字段）
- `tests/test_reasoning_content_normalization.py` — provider 夹具矩阵 +
  规范化纯函数 + loop 三态 + 多轮历史不污染 + 可观测性
- `tests/test_loop_malformed_text_guard.py` — #254 出口守卫回归（不变）

```bash
python -m pytest tests/test_reasoning_content_normalization.py \
                 tests/test_loop_malformed_text_guard.py -q
```

### ⑧ 已知限制

- **信封是「进度」不是「交付」**：模型可能在收尾轮硬编一份看起来完整的结论——质量仍靠审查
- **`tool_counts` 只统计真正执行过的调用**：被守卫拦下（`BLOCKED:`）的调用不计入，
  想看清「试了多少次」要看 audit 的 `tool_loop_blocked`
- **续跑是新 run**：`exit_continue_hint` 让用户回「继续」，已完成的工作不重做，但
  上下文要重新组装，跨 run 的推理链不会自动接上
- **`closeout_turns > 1` 很少需要**：多留几轮只是多给几次说话机会，不改变归因；
  默认 1 是「一次机会」够用的观察结果
