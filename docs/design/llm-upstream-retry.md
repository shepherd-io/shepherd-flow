# 模型上游错误分类与有界重试

> 本文档描述规则（谁在什么条件下做什么），不是运维手册。
> 范围：`src/shepherd/core/llm.py`（0.1.4 错误分类与有界重试；0.5.0 第 9 步接上
> `model.fallback` 模型链）。

## 一、定位

`LLM._post` 原先是一次 httpx POST：timeout / HTTPStatusError / RequestError
全部拍成同一个 `LLMError`，既不分类也不重试。偶发短暂的 502（如持续数秒）
就会让整轮 turn 被丢弃。本文档定义错误分类、有界重试与观测口径。

`model.fallback` 是同 provider 的**模型链**（不是 provider fallback），规则见第四节；
`providers/model_catalog.py` 也把它当作模型菜单的候选来源。

## 二、错误分类

`LLM._post_once` 做单次 HTTP 调用，把异常收敛成带字段的 `LLMError`：

- `status_code` —— HTTP 状态码（非 HTTP 错误为 `None`）
- `retryable` —— 是否属于可重试的上游错误
- `retry_after` —— `Retry-After` 解析出的秒数（缺失 / 解析失败为 `None`）
- `kind` —— `http` / `timeout` / `network`
- `retries` —— 这次失败前**已消耗的重试次数**（默认 0；耗尽预算抛出时由 `_post_main`
  回填，`model.fallback` 全失败时沿用主模型的次数）。只用作给用户的说明
  （「已自动重试 N 次仍失败」，见 [回执与状态表达](ack-and-status.md) §2.14），不参与重试决策

分类表：

- **可重试**：408、425、429、5xx、`httpx.TimeoutException`、`httpx.RequestError`
- **直接失败**：400 / 401 / 403 / 404 / 422 及其它确定性 4xx
- **5xx 例外**：响应体明确是请求校验错误（`invalid_request_error` /
  `validation_error` / `context_length_exceeded` / `maximum context length`）
  ⇒ 直接失败（窄判据，避免误伤）

错误文本形状保持不变：

- HTTP：`API <code>: <body[:200]>`
- 超时：`Timeout: <url>`
- 网络：`Network: <err>`

`LLMError` 的新参数都有默认值，旧的 `LLMError("...")` 调用兼容。

## 三、重试预算与退避

配置（`DEFAULT_CONFIG` 为唯一默认值真源）：

- `model.max_retries`（默认 3，min 0）—— **额外**重试次数；0 = 完全不重试，
  行为与改动前一致
- `model.retry_base_delay`（默认 2.0s，min 0）
- `model.retry_max_delay`（默认 60.0s，min 0）
- `model.timeout`（默认 60.0s）—— 单次 HTTP 请求超时

等待策略：

- 默认：`min(retry_max_delay, retry_base_delay * 2**attempt) + jitter`，
  `jitter = uniform(0, delay * 0.5)`
- `Retry-After` 优先：支持数字秒或 HTTP-date；解析失败忽略并退回指数退避；
  上限 600s；值 ≤ 0 或日期已过期 ⇒ 不等待（也不再叠抖动）

`LLM.from_merged_config` 读取上述四个键并传入构造器；`LLM.__init__` 的新参数
带默认值，保持现有直接构造兼容。

## 四、模型 fallback 链

`model.fallback` 是**同一 provider / 同一 endpoint / 同一 api_key** 下的候选
模型 id 列表（不做跨 provider）。

- **触发**：只有主模型在**可重试错误**上耗尽 `max_retries` 预算后，才依次尝试
  fallback 模型。400 / 401 / 403 / 404 / 422 与请求校验错误直接失败，不 fallback。
- **尝试次数**：每个 fallback 模型**只做一次初始尝试**（不再各自跑满重试，
  避免延迟乘法）；失败后按列表顺序试下一个；全部失败 ⇒ 抛最后一个 `LLMError`。
- **显式 `model=`**：调用方显式传 `model=` 的辅助调用**不走 fallback 链**；
  只有 `model is None`（主流程默认模型）才使用 `model.fallback`。
- **列表清洗**：只收非空字符串、去重、排除与默认模型同名项；非列表形状不静默
  当成列表（类型问题由配置校验负责）。
- **默认**：`model.fallback=[]` 或缺省 ⇒ 行为与改动前逐字一致；不新增配置键。
- **日志**：fallback 切换记 warning（主模型、fallback 模型、错误 kind/status），
  **不打印** key / header / payload；响应字段不夹带凭据。
- **三套 api_style 共用**：fallback 机制在 `_post` 一层实现，anthropic /
  openai_chat / openai_responses 各写一份请求体构造，但共用同一条模型链。

## 五、可观测性

每次重试记一行 warning 日志：尝试次数（第 n/total 次）、错误类别 / 状态码、
等待秒数。**不打印** API key、请求头或 payload。

辅助 LLM 调用不各自再套一层完整重试；共享同一个 `LLM` 实例时沿用这一层预算，
不新增第二套 retry。

## 六、验证

- `tests/test_llm_retry.py`（httpx.MockTransport，不触网）：502→502→200 单 turn
  成功且 3 次尝试；401 只尝试 1 次且不等待；`Retry-After: 3` 生效；重试耗尽
  错误文本仍为 `API 502: ...`；`max_retries: 0` 与旧行为一致；timeout / network
  可重试；`from_merged_config` 读取预算。
- `tests/test_llm_fallback.py`（httpx.MockTransport，不触网）：主模型 502 重试
  耗尽 → fallback 成功且调用次数 = `(1 + max_retries) + 1`；主模型 401 不
  fallback；fallback 全失败抛最后错误；列表顺序；显式 `model=` 不走 fallback；
  `fallback=[]` 行为不变；日志无 key/payload 泄漏。
- `python scripts/gen-config-table.py` ⇒ `docs/design/configuration-facts.md`
  同步更新，`--check` 干净。
- `tests/test_turn_failed_notice.py` 覆盖「重试耗尽后的用户可见表述」：
  `retries` 计数随分类话术呈现（失败提示在 §2.14）。
