# 模型上游错误分类与有界重试

> 本文档描述规则（谁在什么条件下做什么），不是运维手册。
> 范围：`src/shepherd/core/llm.py`（0.1.4，issue #80 的 a 部分）。

## 一、定位

`LLM._post` 原先是一次 httpx POST：timeout / HTTPStatusError / RequestError
全部拍成同一个 `LLMError`，既不分类也不重试。偶发短暂的 502（如持续数秒）
就会让整轮 turn 被丢弃。本文档定义错误分类、有界重试与观测口径。

**不做** provider fallback / `model.fallback`（属于 #80 的 b 部分，另行设计）。
`model.fallback` 是 reserved 键，`core/llm.py` 不消费（仅
`providers/model_catalog.py` 把它当作模型菜单的候选来源）。

## 二、错误分类

`LLM._post_once` 做单次 HTTP 调用，把异常收敛成带字段的 `LLMError`：

- `status_code` —— HTTP 状态码（非 HTTP 错误为 `None`）
- `retryable` —— 是否属于可重试的上游错误
- `retry_after` —— `Retry-After` 解析出的秒数（缺失 / 解析失败为 `None`）
- `kind` —— `http` / `timeout` / `network`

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

## 四、可观测性

每次重试记一行 warning 日志：尝试次数（第 n/total 次）、错误类别 / 状态码、
等待秒数。**不打印** API key、请求头或 payload。

辅助 LLM 调用不各自再套一层完整重试；共享同一个 `LLM` 实例时沿用这一层预算，
不新增第二套 retry。

## 五、验证

- `tests/test_llm_retry.py`（httpx.MockTransport，不触网）：502→502→200 单 turn
  成功且 3 次尝试；401 只尝试 1 次且不等待；`Retry-After: 3` 生效；重试耗尽
  错误文本仍为 `API 502: ...`；`max_retries: 0` 与旧行为一致；timeout / network
  可重试；`from_merged_config` 读取预算。
- `python scripts/gen-config-table.py` ⇒ `docs/design/configuration-facts.md`
  同步更新，`--check` 干净。
