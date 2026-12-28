---
name: model-config-guide
description: >
  Agent-facing quick reference for Shepherd's model / provider configuration:
  provider registry (providers.<id>.type / base_url / api_key_env), model.* keys
  (model.provider, model.default, model.api_key_env, model.base_url, model.api_style,
  model.fallback, retry / output / context budgets) and the endpoint env vars
  (SHEPHERD_BASE_URL / SHEPHERD_API_STYLE). Use when asked how to switch model or
  provider, where the API key env var goes, which api_style to pick, why a request
  hits the wrong URL, or before touching profile.yaml / profile.env / shared.env.
  Full reference: docs/design/configuration.md (§2.3 / §2.5 / §7.1).
shepherd_category: capability
capability_contract: {}
metadata:
  keywords:
    - 模型配置
    - 提供商
    - provider
    - model.provider
    - model.fallback
    - api_style
    - base_url
    - api_key_env
    - SHEPHERD_API_KEY
    - SHEPHERD_BASE_URL
    - SHEPHERD_API_STYLE
    - 模型端点
    - 换模型
---

# 模型 / Provider 配置速查 · Model & Provider Config Guide

> **本技能是速查入口，不复制全文。** 完整设计与判据以这些文档为准：
>
> - `docs/design/configuration.md` — 五层配置（§二）、模型窗口与上下文预算（§2.3）、
>   L4 环境变量覆盖（§2.5）、模型端点两键手册与端点/方言对照表（§7.1）
> - `docs/design/provider-endpoint.md` — base_url / api_style 的决策（D1–D9）与
>   `openai_responses` 方言（§十一）
> - `docs/design/llm-upstream-retry.md` — 错误分类、有界重试与 `model.fallback` 链（§四）
>
> 键的默认值唯一真源是 `src/shepherd/config_loader.py::DEFAULT_CONFIG`；键元数据（类型 /
> 生效时机 / 可写角色）在 `src/shepherd/config_schema.py::CONFIG_SCHEMA`；
> 机器可读的事实表见 `docs/design/configuration-facts.md`。

## 1. 配置写在哪（五层，从低到高）

- **L0** 代码内置默认 `DEFAULT_CONFIG`（无文件也能跑）
- **L1** `$SHEPHERD_HOME/defaults.yaml`（可选）
- **L2** `$SHEPHERD_HOME/shared.yaml`（实例共享）
- **L3** `$SHEPHERD_HOME/profiles/<id>/profile.yaml`（单个智能体）
- **L4** `SHEPHERD_OVERRIDE_*` 环境变量（`__` 分隔路径，如
  `SHEPHERD_OVERRIDE_MODEL__MAX_TOKENS=8192`；拼错的变量名 **启动失败**，不静默忽略）

凭证**只写引用不写值**：`model.api_key_env` 填**环境变量名**（缺省 `SHEPHERD_API_KEY`），
值放在 `shared.env`。⚠️ **不要**把模型 key 写进 `profile.env` —— 它是后加载的
`EnvironmentFile`，`SHEPHERD_API_KEY=` 空赋值会把 `shared.env` 里的真 key 置空。

## 2. Provider 注册表（`providers.<id>`）

内置两条（`DEFAULT_CONFIG`）：

- `deepseek` — `type: anthropic` · `base_url: https://api.deepseek.com/anthropic` · `api_key_env: SHEPHERD_API_KEY`
- `doubao` — `type: openai_chat` · `base_url: https://ark.cn-beijing.volces.com/api/v3` · `api_key_env: DOUBAO_API_KEY`

自建 / 第三方：在 `profile.yaml` 的 `providers:` 段声明新 id（`providers.*` 是动态命名空间，
豁免 schema 未知键扫描；**`profile set` 不支持写它，需直接编辑 profile.yaml**）：

```yaml
model:
  provider: deepseek
  default: deepseek-v4-pro
  api_key_env: SHEPHERD_API_KEY        # 变量名，不是值
providers:
  local-vllm:
    type: openai_chat
    base_url: http://127.0.0.1:8000/v1
    api_key_env: SHEPHERD_API_KEY
```

## 3. `model.*` 常用键（默认值见 `DEFAULT_CONFIG`）

- `model.provider`（默认 `deepseek`）— 指向 `providers` 注册表
- `model.default`（**无内置默认**）— 缺 key ⇒ 启动硬失败 `LLMError`，不静默换模型
- `model.api_key_env`（缺省回退 `SHEPHERD_API_KEY`）— 环境变量名；`writable_by: none`，
  `profile set` 拒写，用 `profile create --api-key-env` 或手改 profile.yaml
- `model.base_url`（可选）— 端点覆盖；缺省走 `providers.<provider>.base_url`
- `model.api_style`（可选）— `anthropic | openai_chat | openai_responses`；未在
  `CONFIG_SCHEMA` 登记（手改 profile.yaml 或设 `SHEPHERD_API_STYLE`），别指望 `profile set`
- `model.context_length`（默认 `null`）— 窗口是**模型属性**：显式声明 → `model_catalog`
  → 内置族表 → `256_000` + 一次性告警；最小 `64_000`
- `model.context_length_verified`（可选 bool）— 人工核验标记（压告警但留痕）
- `model.reasoning_effort`（默认 `medium`）— 仅部分模型族发送
- `model.max_tokens`（默认 `4096`）— 单次调用输出预算
- `model.thinking_budget`（默认 `null` = 请求不带思考参数）— 声明后必须 **< `max_tokens`**
- `model.max_retries`（默认 `3`，`0` = 不重试）
- `model.retry_base_delay`（`2.0`）· `model.retry_max_delay`（`60.0`）· `model.timeout`（`60.0` 秒）
- `model.fallback`（默认 `[]`）— 见 §5

**生效时机**：`model.*` 在 `LLM` 构造期读取（`startup`）⇒ 改完必须重启网关进程；
`shepherd profile get <id> model` 可查「值 + 来源层 + 生效时机 + 消费者」。

## 4. 端点与接口方言（最常见踩坑处）

**生效优先级（唯一真源在 `providers/provider_dialect.py`）**：

- 端点：`SHEPHERD_BASE_URL`（env，最高）> `model.base_url` > `providers.<provider>.base_url`
  > 空 ⇒ **硬失败**（不猜、不静默套默认）
- 方言：`SHEPHERD_API_STYLE` / `model.api_style`（显式，永远优先）> 端点启发
  （路径含 `/anthropic` 或主机 `api.anthropic.com` ⇒ `anthropic`，否则 `openai_chat`）
  > `providers.<provider>.type` > `anthropic`

**三条必记**：

1. `base_url` 填**前缀**，不是完整端点。以 `/chat/completions`、`/v1/chat/completions`、
   `/v1/messages`、`/responses`、`/v1/responses` 结尾 ⇒ 配置期报错并提示「填前缀」。
2. **版本段归谁补**：`anthropic` 由代码补 `/v1/messages`（base 已以 `/v1` 结尾则只拼
   `/messages`）；`openai_chat` / `openai_responses` **必须由 `base_url` 自带版本段**
   （如 `http://127.0.0.1:8000/v1`），否则会拼出 `/chat/completions` 而 404。
3. `openai_responses` **不由端点推断**，必须显式设；GPT-6.x + 官方 `api.openai.com` +
   `openai_chat` ⇒ 配置期 `DialectError`（第三方 relay 不受影响）；Azure 形态（
   `*.openai.azure.com` / `?api-version=`）**不支持**（error）。其它非法 `api_style` 值
   ⇒ 配置期失败并列出合法值，不静默退回。

端点属实例配置，写在 `profile.env`（systemd `EnvironmentFile=` 加载；安装器只留键名空行）：

```sh
# 自定义模型端点（留空 = 用 provider 内置官方端点；填前缀）
SHEPHERD_BASE_URL=
# 接口风格：anthropic | openai_chat | openai_responses（留空 = 按端点自动判断）
SHEPHERD_API_STYLE=
```

告警（不阻断，见 `providers/endpoint_checks.py`）：`http` + 公网地址（Key 明文过网）；
`openai_chat` 端点路径缺版本段。

## 5. 重试与 `model.fallback` 链

- **可重试**：408 / 425 / 429 / 5xx、`httpx.TimeoutException`、`httpx.RequestError`
- **直接失败**：400 / 401 / 403 / 404 / 422 及其它确定性 4xx；5xx 但响应体明确是请求校验
  错误（`invalid_request_error` / `context_length_exceeded` …）也直接失败
- `model.fallback` 是**同一 provider / 同一端点 / 同一 api_key 下的模型 id 列表**
  （不是 provider fallback）：主模型耗尽 `max_retries` 后按序尝试，每个 fallback
  只做一次初始尝试；全部失败抛最后一个错误
- 显式传 `model=` 的辅助调用**不走 fallback**；`[]` / 缺省 ⇒ 行为与无 fallback 一致

```yaml
model:
  fallback: ["deepseek-v4-pro", "deepseek-flash"]
```

## 6. 常用命令（写配置前先确认身份档）

- 新建身份：`shepherd profile create <id> --name "<名>" --model <model>
  [--provider <provider>] [--api-key-env <ENV_NAME>]`
  - `--provider` 必须在合并后的 `providers` 注册表里，否则报错且**不落盘**；
  - `--api-key-env` 缺省按所选 provider 的 `api_key_env` 推导
- 改键（最小 diff、写前校验、改完重启网关）：`shepherd profile set
  model.default=<model> model.fallback='["a","b"]' --profile <id>`
  - 只接受 `CONFIG_SCHEMA` 声明键；`providers.*` / `model.api_key_env` /
    `model.api_style` 不在可写面 ⇒ 手改 `profile.yaml`；
  - `agent` 身份（已声明 `SHEPHERD_PROFILE`）**一律不许 set** —— 只有终端人操作者
    （无 `SHEPHERD_PROFILE`）或 `platform-admin` 可写；跨 profile 需
    `--allow-other --reason "<理由>"`（写审计）
- 查事实：`shepherd profile get <id> model`（子树）/ `--json` / `--all --only-alive`
- 校验：`shepherd profile validate <id>`（`--all --strict`；`API_KEY_ENV_UNSET` warning
  会点名缺哪个环境变量）
- 配置事实表回归：`python scripts/gen-config-table.py --check`
- 改完 `model.*` 后由用户 / 运维重启网关，不要 agent 自行重启

## 7. 判据与测试

- 本技能（frontmatter / 关键词 / 可被 `SkillLoader` 发现与列出）：`tests/test_model_config_skill.py`
- 端点与方言：`tests/test_model_endpoint.py`、`tests/test_endpoint_checks.py`、`tests/test_provider_dialect.py`
- 重试与 fallback：`tests/test_llm_retry.py`、`tests/test_llm_fallback.py`
- 窗口 / 输出预算：`tests/test_context_window.py`、`tests/test_llm_truncation.py`
- 配置读面与事实表：`tests/test_config_facts_table.py`、`tests/test_config_env_override.py`
