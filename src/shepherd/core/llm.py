"""LLM adapter — Anthropic Messages + OpenAI Chat Completions.

Design: docs/design/llm-output-budget.md —— 输出预算（``max_tokens``）从配置取
（未配置 ⇒ 兜底 4096，默认行为逐字不变），并解析出 ``finish_reason`` 与思考长度
供上层「截断分流」使用。

Contract: docs/contracts/adapter-contract.md §7.2 —— 各厂商的**参数名 / 截断词汇 /
思考形态**差异在 :mod:`shepherd.providers.provider_dialect` 里声明一次，本模块
只**应用**那份方言（不在这里再写一套厂商判断）。
"""

from __future__ import annotations
import asyncio
import json
import logging
import math
import os
import random
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
import httpx, yaml

from ..config_loader import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_MAX_TOKENS,
    DEFAULT_REQUEST_TIMEOUT,
    DEFAULT_RETRY_BASE_DELAY,
    DEFAULT_RETRY_MAX_DELAY,
)
from ..profiles import load_profile, list_profiles as _list_profile_names
from ..providers import (
    FINISH_LENGTH,
    MODEL_FAMILY_DEEPSEEK_V41,
    REASONING_BLOCK_KEYS,
    REASONING_BLOCK_TYPES,
    REASONING_FIELDS,
    ProviderRegistry,
    detect_model_family,
    normalise_finish_reason,
    normalize_base_url,
    resolve_api_style,
    resolve_base_url,
    resolve_dialect,
    validate_api_style_for_model,
)
from ..providers.endpoint_checks import endpoint_warnings

logger = logging.getLogger(__name__)

# 输出预算兜底（配置未给 ``model.max_tokens`` 时用）· Fallback output budget.
# 从 :mod:`shepherd.config_loader` 取（唯一真源 = ``DEFAULT_CONFIG``）——正常路径
# 的值来自**合并后的配置**（``from_merged_config``），这里只是最后一道兜底。

# ``FINISH_LENGTH`` 与 ``normalise_finish_reason`` 由 providers 方言层导入后再导出：
# 调用点（``core/loop.py``）继续 ``from .llm import FINISH_LENGTH``，词汇表本身
# 只有一个真源（契约 §7.2 ①：归一化只做一次，调用点只读统一枚举）。
__all__ = ["FINISH_LENGTH", "LLM", "LLMError", "normalise_finish_reason"]


def _coerce_max_tokens(raw: Any, fallback: int = DEFAULT_MAX_TOKENS) -> int:
    """把配置里的 ``max_tokens`` 收敛成正整数 · Coerce the configured budget.

    非法值（缺省 / 非数字 / ≤ 0）一律回退 —— 输出预算绝不允许是 0 或负数
    （那会让每次调用都必然截断）。
    """
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return fallback
    return value if value > 0 else fallback


def _coerce_optional_budget(raw: Any) -> int | None:
    """把配置里的思考预算收敛成正整数或 ``None`` · Coerce the thinking budget.

    ``None`` = **未声明**（请求里不出现思考参数 ⇒ 行为逐字不变）。非法值
    （非数字 / ≤ 0）同样回退到 ``None``：宁可退回「不声明」，不要让一个坏数字
    变成必然被拒的请求。
    """
    if raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _coerce_reasoning_effort(raw: Any) -> str | None:
    """把配置里的 ``reasoning_effort`` 收敛成小写字符串或 ``None``。

    ``None`` / 空串 = 未声明（请求里不出现 effort 参数）。非法取值不在这里
    吞掉 —— 支持该参数的模型族由方言层抛 :class:`DialectError`（早响）；
    不支持的模型族由方言层静默忽略（请求体逐字兼容）。
    """
    if raw is None:
        return None
    value = str(raw).strip().lower()
    return value or None


def _coerce_nonneg_int(raw: Any, fallback: int) -> int:
    """非负整数（``0`` 合法：完全不重试）· Coerce a non-negative int.

    ``bool`` 不算数字（``int(True) == 1`` 会把开关误读成重试次数）。
    """
    if isinstance(raw, bool):
        return fallback
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return fallback
    return value if value >= 0 else fallback


def _coerce_nonneg_float(raw: Any, fallback: float) -> float:
    """非负有限浮点（退避秒数）· Coerce a non-negative finite float."""
    if isinstance(raw, bool):
        return fallback
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(value) or value < 0:
        return fallback
    return value


def _coerce_positive_float(raw: Any, fallback: float) -> float:
    """正有限浮点（超时秒数）· Coerce a positive finite float."""
    if isinstance(raw, bool):
        return fallback
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(value) or value <= 0:
        return fallback
    return value


def _coerce_fallback_models(raw: Any, primary: str = "") -> tuple[str, ...]:
    """清洗 ``model.fallback``：非空字符串、去重、排除默认模型 · Sanitize fallback list.

    语义（docs/design/llm-upstream-retry.md）：同一 provider / endpoint / api_key
    下的候选模型 id 列表。只接受列表 / 元组（其它形状不静默当列表，类型问题由
    配置校验负责报）；非字符串 / 空串跳过；保持声明顺序去重；与默认模型同名项
    剔除（主模型不会「fallback 到自己」）。
    """
    if raw is None or isinstance(raw, str) or not isinstance(raw, (list, tuple)):
        return ()
    cleaned: list[str] = []
    seen: set[str] = set()
    primary_id = (primary or "").strip()
    for item in raw:
        if not isinstance(item, str):
            continue
        model_id = item.strip()
        if not model_id or model_id == primary_id or model_id in seen:
            continue
        seen.add(model_id)
        cleaned.append(model_id)
    return tuple(cleaned)


#: ``Retry-After`` 上限（秒）：服务端给再大也不等超过这个数。
_RETRY_AFTER_CAP_SECONDS = 600.0
#: 退避抖动比例：``jitter = uniform(0, delay * ratio)``。
_RETRY_JITTER_RATIO = 0.5
#: 可重试的确定性状态码（超时 / Too Early / 限流）；5xx 另行按区间判定。
_RETRYABLE_STATUS = frozenset({408, 425, 429})
#: 5xx 响应体里出现这些标记 ⇒ 实际是请求校验错误，不是上游抖动。
_REQUEST_VALIDATION_MARKERS = (
    "invalid_request_error",
    "validation_error",
    "context_length_exceeded",
    "maximum context length",
)


def _parse_retry_after(raw: Any) -> float | None:
    """解析 ``Retry-After``（数字秒或 HTTP-date）· Parse Retry-After.

    解析失败 / 空值 ⇒ ``None``（忽略，退回指数退避）；上限 600s；
    数字 ≤ 0 或日期已过期 ⇒ ``0.0``（不等待）。``0`` 与 ``None`` 的区别是
    「服务端说别等」vs「服务端没说」—— 前者不再叠抖动。
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        seconds = None
    if seconds is not None:
        if not math.isfinite(seconds):
            return None
        return min(max(seconds, 0.0), _RETRY_AFTER_CAP_SECONDS)
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    delta = (when - datetime.now(timezone.utc)).total_seconds()
    if delta <= 0:
        return 0.0
    return min(delta, _RETRY_AFTER_CAP_SECONDS)


def _classify_status(status_code: int, body: str) -> bool:
    """HTTP 状态码是否可重试 · Whether an HTTP status is retryable.

    408 / 425 / 429 / 5xx 可重试；其余 4xx（400 / 401 / 403 / 404 / 422 …）
    是确定性错误，重试只会白白再挨一次同样的拒绝。5xx 若响应体明确是请求
    校验错误，同样直接失败（窄判据，避免把上游 5xx 文本里的普通词当判据）。
    """
    if status_code in _RETRYABLE_STATUS:
        return True
    if 500 <= status_code < 600:
        lowered = (body or "").lower()
        if any(marker in lowered for marker in _REQUEST_VALIDATION_MARKERS):
            return False
        return True
    return False


def _retry_delay(
    attempt: int,
    error: "LLMError",
    base_delay: float,
    max_delay: float,
) -> float:
    """一次重试前的等待秒数 · Delay before one retry.

    ``Retry-After`` 优先（显式等待，不加抖动）；否则
    ``min(max_delay, base * 2**attempt) + jitter``。
    """
    if error.retry_after is not None:
        return max(0.0, min(error.retry_after, _RETRY_AFTER_CAP_SECONDS))
    delay = min(max_delay, base_delay * (2 ** attempt))
    if delay <= 0:
        return 0.0
    return delay + random.uniform(0, delay * _RETRY_JITTER_RATIO)


def _first_value(node: Any, keys: tuple[str, ...]) -> Any:
    """取第一个出现的键值 · First present value among *keys*.

    思考内容在各界面的叫法不同（顶层字段 / 块内键）—— 取到哪个算哪个，
    **两条路都要保留**，否则「预算被思考吃了」会被漏判。
    """
    for key in keys:
        value = node.get(key)
        if value is not None:
            return value
    return None


def _reasoning_len_anthropic(blocks: Any) -> int:
    """思考块合计长度（Anthropic 协议）· Total length of reasoning blocks."""
    total = 0
    for block in blocks or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") not in REASONING_BLOCK_TYPES:
            continue
        # ``thinking`` 是正文；``redacted_thinking`` 只有加密载荷 ``data``
        # （不可读，但**可计数** —— 至少要能看出「预算被思考吃了」）。
        body = _first_value(block, REASONING_BLOCK_KEYS)
        total += len(str(body or ""))
    return total


def _reasoning_len_responses_item(item: dict[str, Any]) -> int:
    """Responses ``reasoning`` 项的可计数正文长度 · Countable reasoning text.

    Responses 把推理放在 ``summary`` / ``content`` 数组（块内有 ``text``），
    没有 chat 那种顶层字段。两者都算 —— 至少能看出「预算被思考吃了」。
    """
    total = 0
    for key in ("summary", "content"):
        parts = item.get(key)
        if not isinstance(parts, list):
            continue
        for part in parts:
            if isinstance(part, dict):
                total += len(str(part.get("text") or ""))
    return total


def _responses_text_content(kind: str, text: str) -> list[dict[str, Any]]:
    """Responses 消息的内容块 · One Responses content block."""
    return [{"type": kind, "text": text}]


def _responses_finish_reason(data: dict[str, Any], has_tool_calls: bool) -> str:
    """Responses ``status`` / ``incomplete_details.reason`` → 统一枚举。

    ``completed`` ⇒ ``stop``；``incomplete`` + ``max_output_tokens`` ⇒ ``length``；
    其余取值经 :func:`normalise_finish_reason` 保留原词（不编造），都缺失时
    有工具调用记 ``tool_calls``。
    """
    incomplete = data.get("incomplete_details")
    reason = ""
    if isinstance(incomplete, dict):
        reason = str(incomplete.get("reason") or "").strip()
    if reason:
        return normalise_finish_reason(reason)
    status = str(data.get("status") or "").strip()
    if status:
        return normalise_finish_reason(status)
    return "tool_calls" if has_tool_calls else ""


def _responses_input_items(
    messages: list[dict[str, Any]], system: Any = None
) -> tuple[list[str], list[dict[str, Any]]]:
    """loop 消息（Anthropic 形）→ Responses ``instructions`` + ``input`` 项。

    - ``system`` 参数与 role=system 的消息统一进 ``instructions``（不重复进 input）
    - user 文本 → ``input_text``；assistant 文本 → ``output_text``
    - assistant 的 ``tool_use`` → 顶层 ``function_call``（``call_id`` 与下一轮配对）
    - ``tool_result`` → 顶层 ``function_call_output``（``output`` 为文本）
    - ``reasoning`` 项原样回传（stateless replay；无 id 的跳过）
    """
    instructions: list[str] = []
    if system:
        instructions.append(str(system))
    items: list[dict[str, Any]] = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role", "user"))
        content = message.get("content", "")
        if role == "system":
            text = _message_text(content)
            if text:
                instructions.append(text)
            continue
        if isinstance(content, list):
            blocks = [b for b in content if isinstance(b, dict)]
            if role == "assistant":
                text = "\n".join(
                    str(b.get("text") or "")
                    for b in blocks
                    if b.get("type") == "text" and b.get("text")
                )
                for b in blocks:
                    if b.get("type") == "reasoning" and (
                        b.get("id") or b.get("encrypted_content")
                    ):
                        items.append(dict(b))
                if text:
                    items.append({
                        "role": "assistant",
                        "content": _responses_text_content("output_text", text),
                    })
                for b in blocks:
                    if b.get("type") != "tool_use":
                        continue
                    items.append({
                        "type": "function_call",
                        "call_id": str(b.get("id") or ""),
                        "name": str(b.get("name") or ""),
                        "arguments": json.dumps(
                            b.get("input") or {}, ensure_ascii=False
                        ),
                    })
                continue
            for b in blocks:
                if b.get("type") != "tool_result":
                    continue
                items.append({
                    "type": "function_call_output",
                    "call_id": str(b.get("tool_use_id") or ""),
                    "output": str(b.get("content") or ""),
                })
            text = "\n".join(
                str(b.get("text") or "")
                for b in blocks
                if b.get("type") == "text" and b.get("text")
            )
            if text:
                items.append({
                    "role": "user",
                    "content": _responses_text_content("input_text", text),
                })
            continue
        text = _message_text(content)
        if not text:
            continue
        if role == "assistant":
            items.append({
                "role": "assistant",
                "content": _responses_text_content("output_text", text),
            })
        else:
            items.append({
                "role": "user",
                "content": _responses_text_content("input_text", text),
            })
    return instructions, items


def _message_text(content: Any) -> str:
    """文本化一条消息的 content（字符串 / 块数组）· Plain text of content."""
    if isinstance(content, list):
        return "\n".join(
            str(b.get("text") or "")
            for b in content
            if isinstance(b, dict) and b.get("type") == "text" and b.get("text")
        )
    return str(content) if content is not None else ""


#: 已打过的端点判据 —— 同一进程内同一 ``(端点, 方言, 码)`` **只打一次**。
#: ``from_merged_config`` 每次构造客户端都会走一遍；没有这层去重，网关每次重连
#: 就把同一条警告再刷一行，警告会退化成噪音（进而被忽略）。
_WARNED_ENDPOINTS: set[tuple[str, str, str]] = set()


def _emit_endpoint_warnings(base_url: str, api_style: str) -> None:
    """运行时兜底：把端点形态判据打进日志（**只记日志**，不改任何返回 / 异常语义）。

    为什么运行时也要来一遍：执行体、网关这类入口**不经过** ``profile validate``，
    配置期那条路覆盖不到（设计 ``docs/design/provider-endpoint.md`` §十）。
    判据与校验器同一份（:func:`endpoint_checks.endpoint_warnings`）。
    """
    for code, message in endpoint_warnings(base_url, api_style):
        key = (base_url, api_style, code)
        if key in _WARNED_ENDPOINTS:
            continue
        _WARNED_ENDPOINTS.add(key)
        logger.warning("模型端点 [%s]：%s", code, message)


def _load_config() -> dict[str, Any]:
    config_path = Path("config.yaml")
    if not config_path.exists():
        return {}
    with open(config_path) as f:
        return yaml.safe_load(f)


class LLMError(Exception):
    """Raised when an LLM API call fails.

    保留原有 ``str`` 文本形状（``API <code>: <body[:200]>`` / ``Timeout: <url>`` /
    ``Network: <err>``），并携带结构化分类字段供上层判断：

    - ``status_code`` —— HTTP 状态码（非 HTTP 错误为 ``None``）
    - ``retryable``   —— 是否属于可重试的上游错误（超时 / 网络 / 408 / 425 /
      429 / 5xx）
    - ``retry_after`` —— 服务端 ``Retry-After`` 解析出的秒数（无 / 解析失败为 ``None``）
    - ``kind``        —— 错误类别（``http`` / ``timeout`` / ``network``；其余为 ``unknown``）
    - ``retries``     —— 抛出前**已用掉的重试次数**（``_post_main`` 重试预算耗尽时回填；
      其余路径默认 ``0``）—— 面向用户的错误提示据此说「已自动重试 N 次仍失败」
      （GitHub #555）

    所有新参数均有默认值 ⇒ 旧的 ``LLMError("...")`` 调用保持兼容。
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retryable: bool = False,
        retry_after: float | None = None,
        kind: str = "unknown",
        retries: int = 0,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable
        self.retry_after = retry_after
        self.kind = kind
        self.retries = int(retries or 0)


class LLM:
    """Thin client for both Anthropic Messages and OpenAI Chat Completions.

    Construct via :meth:`LLM.from_config` (the preferred factory) or directly.
    """

    def __init__(
        self,
        model: str,
        base_url: str,
        api_key: str,
        api_style: str = "anthropic",
        max_tokens: int = DEFAULT_MAX_TOKENS,
        thinking_budget: int | None = None,
        reasoning_effort: str | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_base_delay: float = DEFAULT_RETRY_BASE_DELAY,
        retry_max_delay: float = DEFAULT_RETRY_MAX_DELAY,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
        fallback_models: tuple[str, ...] | list[str] = (),
    ):
        self.model = model
        #: 同 provider / endpoint / api_key 下的候选模型链（docs/design/
        #: llm-upstream-retry.md）——主模型可重试错误耗尽预算后按序尝试，
        #: 每个只做一次初始尝试；空 = 行为与改动前逐字一致。
        self.fallback_models = _coerce_fallback_models(fallback_models, model)
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.api_style = api_style
        #: 上游错误重试预算（docs/design/llm-upstream-retry.md）。
        #: ``max_retries`` 是**额外**重试次数：0 = 完全不重试（行为与改动前一致）。
        self.max_retries = _coerce_nonneg_int(max_retries, DEFAULT_MAX_RETRIES)
        self.retry_base_delay = _coerce_nonneg_float(
            retry_base_delay, DEFAULT_RETRY_BASE_DELAY
        )
        self.retry_max_delay = _coerce_nonneg_float(
            retry_max_delay, DEFAULT_RETRY_MAX_DELAY
        )
        self.timeout = _coerce_positive_float(timeout, DEFAULT_REQUEST_TIMEOUT)
        #: 单次调用的输出预算 · Output budget per call.
        #: 默认值 = 历史硬编码值（4096）⇒ 未配置时行为逐字不变；
        #: profile 写 ``model.max_tokens`` 即生效（见 from_merged_config）。
        self.max_tokens = _coerce_max_tokens(max_tokens)
        #: 本模型所属**方言**（参数名 / 截断词汇 / 思考形态）· Provider dialect.
        #: 按 api_style + 模型名 / 主机名判定，不把厂商名硬编码在这里
        #: （契约 §7.2：能力判定按模型名或主机名）。
        self.dialect = resolve_dialect(api_style, model, self.base_url)
        #: 显式思考预算（``None`` = 不声明）· Explicit thinking budget.
        self.thinking_budget = _coerce_optional_budget(thinking_budget)
        #: 思考参数片段 —— 在**构造期**组装 ⇒ 约束（思考预算 < 输出预算）在
        #: 配置期就报错，不必等请求被厂商拒绝（契约 §7.2 ③「违反即早响」）。
        self._thinking_fields = self.dialect.thinking_fields(
            self.thinking_budget, self.max_tokens
        )
        #: 思考强度（``model.reasoning_effort``；``None`` = 不声明）
        #: · Reasoning effort knob.
        self.reasoning_effort = _coerce_reasoning_effort(reasoning_effort)
        #: effort 参数片段 —— 同样在构造期组装：只有目标模型族
        #: （GPT-6.x / DeepSeek V4.1）才会出现，取值非法在配置期早响
        #: （:class:`DialectError`，不发请求）。
        self._reasoning_fields = self.dialect.reasoning_fields(
            self.reasoning_effort, self.model
        )

    @classmethod
    def from_config(cls, profile=None):
        """Create an LLM client from ``config.yaml`` and environment.

        When *profile* is given the matching profile section is loaded,
        provider configuration is resolved from the ``providers`` registry
        (if present), and API keys are read from the environment variable
        specified by the provider (``api_key_env``).

        Without *profile*, the top-level ``model`` / ``base_url`` keys are
        used and the key comes from ``SHEPHERD_API_KEY`` (legacy mode).
        """
        config = _load_config()
        registry = ProviderRegistry(config)
        api_key = os.environ.get("SHEPHERD_API_KEY", "")

        if profile is not None:
            p = load_profile(profile, config)

            # Try provider registry first for API key env var
            api_key_env = registry.resolve_api_key_env(
                p.provider, fallback=f"{p.provider.upper()}_API_KEY"
            )
            pk = os.environ.get(api_key_env, "")
            if pk:
                api_key = pk

            return cls(p.model, p.base_url, api_key, p.api_style)

        if not api_key:
            raise LLMError("SHEPHERD_API_KEY not set")
        return cls(config["model"], config["base_url"], api_key)

    @classmethod
    def from_merged_config(cls, config: dict, profile_id: str | None = None):
        """Create an LLM client from a merged profile config dict.

        Uses the config produced by ``config_loader.load_profile_config()``,
        which merges ``defaults.yaml`` + ``~/.shepherd/profiles/<id>/profile.yaml``
        according to the override rules (profile overrides same-name keys).

        Resolution order for ``base_url`` (设计 ``docs/design/provider-endpoint.md`` D2):
        1. ``SHEPHERD_BASE_URL`` (env — 部署拓扑，最高优先)
        2. Profile override (``config.model.base_url``)
        3. Provider registry (``config.providers.<provider>.base_url``)
        4. 都没有 ⇒ 硬失败（不猜）

        ``api_style`` 按 D3：显式（``SHEPHERD_API_STYLE`` / ``model.api_style``）
        > 端点启发 > ``providers.<provider>.type`` > ``anthropic``。
        """
        model_section: dict = config.get("model", {})
        model = model_section.get("default", "")
        api_key_env = model_section.get("api_key_env", "SHEPHERD_API_KEY")
        api_key = os.environ.get(api_key_env, "")

        if not model:
            raise LLMError(
                f"No model.default in merged config"
                + (f" for profile '{profile_id}'" if profile_id else "")
            )

        # 生效端点：env > model.base_url > providers.<p>.base_url（唯一真源在方言层，
        # 与 doctor 的 G 段共用 ⇒ 「算出来的主机」不会两处漂移）。
        providers_section = config.get("providers") or {}
        base_url = resolve_base_url(model_section, providers_section)
        if not base_url:
            raise LLMError(
                f"No model.base_url in merged config"
                + (f" for profile '{profile_id}'" if profile_id else "")
                + "（也未设 SHEPHERD_BASE_URL，provider 也没有内置端点）"
            )
        # 归一化 + 校验（只收 http/https、禁凭据/query/fragment、去尾斜杠、
        # 拒绝「完整端点」）—— 坏值在启动期就说清，别等请求 404。
        base_url, url_error = normalize_base_url(base_url)
        if url_error:
            raise LLMError(f"模型端点配置有误：{url_error}")
        if not api_key:
            raise LLMError(
                f"API key not found: env var {api_key_env} is not set"
            )

        # 生效方言：显式 > 端点启发 > providers.<p>.type > anthropic。
        # 非法显式值 ⇒ DialectError（配置期失败，列出合法值；不静默退回）。
        api_style = resolve_api_style(model_section, providers_section, base_url)
        # 官方 host 的 GPT-6.x 配 openai_chat ⇒ 配置期 fail-fast（relay 不受影响）。
        validate_api_style_for_model(model, base_url, api_style)
        # 端点形态兜底（明文过公网 / openai_chat 缺版本段 / Azure）：只记日志。
        _emit_endpoint_warnings(base_url, api_style)
        # 输出预算：配置优先（``model.max_tokens``），未配置 ⇒ 兜底 4096
        # ⇒ 默认值与改动前**逐字相同**（向后兼容，见设计「默认值不动」）。
        max_tokens = _coerce_max_tokens(model_section.get("max_tokens"))
        # 思考预算：同样只在显式声明时进入请求（未声明 ⇒ 参数片段为空）
        thinking_budget = _coerce_optional_budget(model_section.get("thinking_budget"))
        # 思考强度：只在显式声明时进入请求；目标模型族按厂商映射，其它忽略。
        reasoning_effort = model_section.get("reasoning_effort")
        # 上游错误重试预算（默认值只在 DEFAULT_CONFIG，缺省 / 非法 ⇒ 兜底）。
        max_retries = _coerce_nonneg_int(
            model_section.get("max_retries"), DEFAULT_MAX_RETRIES
        )
        retry_base_delay = _coerce_nonneg_float(
            model_section.get("retry_base_delay"), DEFAULT_RETRY_BASE_DELAY
        )
        retry_max_delay = _coerce_nonneg_float(
            model_section.get("retry_max_delay"), DEFAULT_RETRY_MAX_DELAY
        )
        timeout = _coerce_positive_float(
            model_section.get("timeout"), DEFAULT_REQUEST_TIMEOUT
        )
        # fallback 模型链（同一 provider / endpoint / api_key 下的模型 id 列表）。
        fallback_models = _coerce_fallback_models(
            model_section.get("fallback"), model
        )
        return cls(
            model,
            base_url,
            api_key,
            api_style,
            max_tokens,
            thinking_budget,
            reasoning_effort=reasoning_effort,
            max_retries=max_retries,
            retry_base_delay=retry_base_delay,
            retry_max_delay=retry_max_delay,
            timeout=timeout,
            fallback_models=fallback_models,
        )

    @classmethod
    def list_profiles(cls):
        return _list_profile_names(_load_config())

    async def chat(self, messages, tools=None, system=None, model=None):
        """Send a chat turn.

        ``model`` 为**可选覆盖**（缺省 ``None`` ⇒ 用本实例的 ``self.model``，
        行为逐字不变）。用途：结构化抽取类调用（记忆闸门 / 复盘）可指向更便宜的
        模型，而不影响主流程——
        见 ``gateway/imprint_async.py::imprint_config``。
        """
        if self.api_style == "openai_chat":
            return await self._chat_openai(messages, tools, system, model)
        if self.api_style == "openai_responses":
            return await self._chat_openai_responses(messages, tools, system, model)
        return await self._chat_anthropic(messages, tools, system, model)

    async def _chat_anthropic(self, messages, tools, system, model=None):
        # 端点以 ``/v1`` 结尾时不再重复拼一个 ``/v1``（``…/v1`` + ``/v1/messages``
        # 会拼出 ``/v1/v1/messages``，对自建端点是必然 404）—— 官方端点
        # （``https://api.deepseek.com/anthropic``）不含 ``/v1``，行为逐字不变。
        suffix = "/messages" if self.base_url.endswith("/v1") else "/v1/messages"
        url = f"{self.base_url}{suffix}"
        payload: dict[str, Any] = {
            "model": model or self.model,
            "messages": messages,
        }
        # 输出预算：**参数名由方言决定**（契约 §7.2 ②）—— 调用点只说「预算多大」。
        # 思考预算同理（未声明 ⇒ 空片段 ⇒ 请求逐字不变）。
        payload.update(self.dialect.budget_fields(self.max_tokens))
        payload.update(self._thinking_fields)
        if system:
            payload["system"] = system
        if tools:
            payload["tools"] = tools
        # 显式 ``model=`` 调用不走 fallback 链；主流程（``model is None``）才走。
        poster = self._post if model is None else self._post_no_fallback
        data = await poster(url, payload)
        text_parts, tool_calls = [], []
        # 思考块要**原样留着**：带 thinking 的 Anthropic 协议里，assistant 的
        # tool_use 回合必须把 thinking 块（含 signature）一起回传，否则下一轮
        # 直接 400 —— 工具调用链就断在这里。这里只收集，回传由 loop 拼。
        thinking_blocks: list[dict[str, Any]] = []
        for block in data.get("content", []):
            # 思考块（type="thinking"）**不进 content** —— 那是模型的内部推理，
            # 不是给用户的答复；但它的长度必须被**计数**（见 reasoning_len），
            # 否则「预算被思考吃满 ⇒ 答案区为空」会被误读成「模型返回为空」。
            if block.get("type") in ("thinking", "redacted_thinking"):
                thinking_blocks.append(block)
            elif block.get("type") == "text":
                text_parts.append(block.get("text", ""))
            elif block.get("type") == "tool_use":
                tool_calls.append(
                    {"id": block["id"], "name": block["name"], "input": block["input"]}
                )
        usage = data.get("usage", {})
        return {
            "content": "\n".join(text_parts),
            "tool_calls": tool_calls,
            "usage": {
                "input_tokens": usage.get("input_tokens", 0),
                "output_tokens": usage.get("output_tokens", 0),
            },
            # 可观测性字段（缺省 "" / 0）· Observability fields.
            "finish_reason": normalise_finish_reason(data.get("stop_reason")),
            "reasoning_len": _reasoning_len_anthropic(data.get("content")),
            # 思考块原样带回（含 signature）—— loop 要把它拼回 assistant 消息
            "thinking_blocks": thinking_blocks,
            # 通道归一化字段（#256）：思考只走 reasoning_len / thinking_blocks，
            # **绝不**进 canonical content；provider / api_style 供可观测性记录。
            "provider": self.dialect.name,
            "api_style": self.api_style,
        }

    async def _chat_openai(self, messages, tools, system, model=None):
        url = f"{self.base_url}/chat/completions"
        effective_model = model or self.model
        # DeepSeek V4.1 在**带 tools 的请求**里要求把上一轮 assistant 的
        # reasoning_content 原样回传（否则 400 或推理链断裂）；其它模型既不发
        # 响应里的 reasoning（保持旧行为），也不接收入参（逐字兼容）。
        replay_reasoning = bool(tools) and (
            detect_model_family(effective_model) == MODEL_FAMILY_DEEPSEEK_V41
        )
        msgs = []
        if system:
            msgs.append({"role": "system", "content": system})
        for m in messages:
            role = m.get("role", "user")
            content = m.get("content", "")
            if isinstance(content, list):
                _parts = [b for b in content if isinstance(b, dict)]
                text = "\n".join(
                    str(b.get("text", "")) for b in _parts
                    if b.get("type") == "text" and b.get("text")
                )
                _tool_uses = [b for b in _parts if b.get("type") == "tool_use"]
                _tool_results = [b for b in _parts if b.get("type") == "tool_result"]
                # 思考块 → OpenAI 侧 ``reasoning_content``（仅 DeepSeek V4.1 且
                # 本次请求带 tools）：多个 thinking 块按出现顺序用换行拼接，
                # 保留原文。其它模型忽略思考块（旧行为：不回传）。
                _reasoning_text = ""
                if role == "assistant" and replay_reasoning:
                    _reasoning_text = "\n".join(
                        body for body in (
                            str(b.get("thinking") or "")
                            for b in _parts
                            if b.get("type") in REASONING_BLOCK_TYPES
                        ) if body
                    )
                if role == "assistant" and _tool_uses:
                    # 🔴 模型自己的工具调用必须原样回传：丢了这一段，模型下一轮
                    # 只看到「空 assistant + 空 user」，会以为工具没调过 ⇒ 同一
                    # 个工具同样的参数再调一次，直到 max_turns（实测循环 60 轮）。
                    assistant_msg: dict[str, Any] = {
                        "role": "assistant",
                        "content": text or None,
                        "tool_calls": [
                            {
                                "id": str(b.get("id") or ""),
                                "type": "function",
                                "function": {
                                    "name": str(b.get("name") or ""),
                                    "arguments": json.dumps(
                                        b.get("input") or {}, ensure_ascii=False
                                    ),
                                },
                            }
                            for b in _tool_uses
                        ],
                    }
                    if _reasoning_text:
                        assistant_msg["reasoning_content"] = _reasoning_text
                    msgs.append(assistant_msg)
                    continue
                if _tool_results:
                    # 工具结果在 OpenAI 协议里是独立的 ``tool`` 消息，靠
                    # ``tool_call_id`` 认领 —— 也必须原样回传，否则模型永远
                    # 看不到执行结果。
                    for b in _tool_results:
                        msgs.append({
                            "role": "tool",
                            "tool_call_id": str(b.get("tool_use_id") or ""),
                            "content": str(b.get("content") or ""),
                        })
                    if text:
                        msgs.append({"role": role, "content": text})
                    continue
                plain_msg: dict[str, Any] = {"role": role, "content": text}
                if _reasoning_text:
                    plain_msg["reasoning_content"] = _reasoning_text
                msgs.append(plain_msg)
            else:
                msgs.append({"role": role, "content": str(content)})
        payload: dict[str, Any] = {
            "model": effective_model,
            "messages": msgs,
        }
        # 同上：新模型族（o 系 / gpt-5）走 ``max_completion_tokens``，
        # 其余兼容实现走 ``max_tokens`` —— 差异在方言层，不在这里判断。
        payload.update(self.dialect.budget_fields(self.max_tokens))
        payload.update(self._thinking_fields)
        payload.update(self._reasoning_fields)
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "parameters": t.get("input_schema", {}),
                    },
                }
                for t in tools
            ]
        # 显式 ``model=`` 调用不走 fallback 链；主流程（``model is None``）才走。
        poster = self._post if model is None else self._post_no_fallback
        data = await poster(url, payload)
        choice = data["choices"][0]
        msg = choice.get("message", {})
        content = msg.get("content", "") or ""
        tool_calls = []
        for tc in msg.get("tool_calls", []):
            f = tc.get("function", {})
            try:
                args = json.loads(f.get("arguments", "{}"))
            except Exception:
                args = {}
            tool_calls.append(
                {"id": tc.get("id", ""), "name": f.get("name", ""), "input": args}
            )
        usage = data.get("usage", {})
        # 思考字段名由方言声明（DeepSeek 走 OpenAI 协议时在 ``reasoning_content``，
        # 有的网关叫 ``reasoning``）；取到哪个算哪个，取不到就是空。
        reasoning_text = str(_first_value(msg, REASONING_FIELDS) or "")
        # 仅 DeepSeek V4.1 把 reasoning 保留为 thinking 块（供下一轮带 tools
        # 的请求回传 reasoning_content）；其它模型仍丢弃，保持旧行为。
        thinking_blocks: list[dict[str, Any]] = []
        if reasoning_text and (
            detect_model_family(effective_model) == MODEL_FAMILY_DEEPSEEK_V41
        ):
            thinking_blocks.append({"type": "thinking", "thinking": reasoning_text})
        return {
            "content": content,
            "tool_calls": tool_calls,
            "usage": {
                "input_tokens": usage.get("prompt_tokens", 0),
                "output_tokens": usage.get("completion_tokens", 0),
            },
            # 可观测性字段（缺省 "" / 0）· Observability fields.
            "finish_reason": normalise_finish_reason(choice.get("finish_reason")),
            # ``reasoning_len`` 始终是完整 reasoning 长度（含非 V4.1 模型）。
            "reasoning_len": len(reasoning_text),
            "thinking_blocks": thinking_blocks,
            # 通道归一化字段（#256）：``reasoning_content`` / ``reasoning`` 只进
            # reasoning_len（及 V4.1 的 thinking_blocks），**绝不**进 content；
            # provider / api_style 供可观测性记录。
            "provider": self.dialect.name,
            "api_style": self.api_style,
        }

    async def _chat_openai_responses(self, messages, tools, system, model=None):
        """OpenAI Responses API（``POST {base_url}/responses``）· Responses dialect.

        与 Chat Completions 的差异（见 ``docs/design/provider-endpoint.md``）：
        ``instructions`` + ``input`` 项、``max_output_tokens``、
        ``reasoning.effort``（不是顶层 ``reasoning_effort``）、顶层
        ``function_call`` / ``function_call_output`` 项。
        """
        url = f"{self.base_url}/responses"
        effective_model = model or self.model
        instruction_parts, input_items = _responses_input_items(messages, system)
        payload: dict[str, Any] = {
            "model": effective_model,
            "input": input_items,
        }
        instructions = "\n\n".join(part for part in instruction_parts if part)
        if instructions:
            payload["instructions"] = instructions
        # 预算与 effort 都由方言声明（``max_output_tokens`` / ``reasoning.effort``）；
        # 不出现 chat-only 的 ``max_completion_tokens`` / 顶层 ``reasoning_effort``。
        payload.update(self.dialect.budget_fields(self.max_tokens))
        payload.update(self._thinking_fields)
        payload.update(self._reasoning_fields)
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "parameters": t.get("input_schema", {}),
                }
                for t in tools
            ]
        # 显式 ``model=`` 调用不走 fallback 链；主流程（``model is None``）才走。
        poster = self._post if model is None else self._post_no_fallback
        data = await poster(url, payload)
        text_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        thinking_blocks: list[dict[str, Any]] = []
        reasoning_len = 0
        for item in data.get("output") or []:
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")
            if item_type == "message":
                for part in item.get("content") or []:
                    if not isinstance(part, dict):
                        continue
                    if part.get("type") == "output_text":
                        text_parts.append(str(part.get("text") or ""))
                    elif part.get("type") == "refusal":
                        text_parts.append(str(part.get("refusal") or ""))
            elif item_type == "function_call":
                raw_args = item.get("arguments")
                if isinstance(raw_args, str):
                    try:
                        args: Any = json.loads(raw_args or "{}")
                    except Exception:
                        args = {}
                elif isinstance(raw_args, dict):
                    args = raw_args
                else:
                    args = {}
                if not isinstance(args, dict):
                    args = {}
                tool_calls.append({
                    "id": str(item.get("call_id") or item.get("id") or ""),
                    "name": str(item.get("name") or ""),
                    "input": args,
                })
            elif item_type == "reasoning":
                # 原样保留（含 id / encrypted_content）：下一轮按 Responses 规则原样
                # 回传即可；本卡不做 chat 那套 reasoning_content 拼装。
                thinking_blocks.append(dict(item))
                reasoning_len += _reasoning_len_responses_item(item)
        if not text_parts and isinstance(data.get("output_text"), str):
            text_parts.append(data["output_text"])
        usage = data.get("usage") or {}
        return {
            "content": "\n".join(text_parts),
            "tool_calls": tool_calls,
            "usage": {
                "input_tokens": usage.get("input_tokens", 0),
                "output_tokens": usage.get("output_tokens", 0),
            },
            "finish_reason": _responses_finish_reason(data, bool(tool_calls)),
            "reasoning_len": reasoning_len,
            "thinking_blocks": thinking_blocks,
            # 通道归一化字段（#256）：``reasoning`` item 只进 thinking_blocks /
            # reasoning_len，**绝不**进 content；provider / api_style 供可观测性。
            "provider": self.dialect.name,
            "api_style": self.api_style,
        }

    async def _post(self, url, payload):
        """POST with bounded retry + model fallback chain.

        主模型走 :meth:`_post_main`（有界重试；预算耗尽 / 确定性错误抛出）；
        **可重试错误**耗尽预算后，若配置了 ``model.fallback``，依次尝试候选模型
        —— 每个只做一次初始尝试（不各自再跑满重试），全部失败抛最后一个
        :class:`LLMError`。非可重试错误（400/401/403/404/422、请求校验错误体）
        直接失败，不 fallback。

        保持 ``(url, payload)`` 两参签名兼容：现有测试与 helper 会 monkeypatch 它。
        显式 ``model=`` 调用走 :meth:`_post_no_fallback`，不经过本方法的链。
        """
        try:
            return await self._post_main(url, payload)
        except LLMError as err:
            if not self.fallback_models or not err.retryable:
                raise
            return await self._post_fallback_chain(url, payload, err)

    async def _post_no_fallback(self, url, payload):
        """主模型有界重试，不走 fallback 链（供显式 ``model=`` 调用）。"""
        return await self._post_main(url, payload)

    async def _post_main(self, url, payload):
        """主模型：有界重试（docs/design/llm-upstream-retry.md）。

        分类在 :meth:`_post_once` 里做（抛带 ``retryable`` 的 :class:`LLMError`）；
        这里只管有界预算、退避等待与逐次重试日志（不打印 key / payload）。
        """
        attempt = 0
        while True:
            try:
                return await self._post_once(url, payload)
            except LLMError as err:
                if not err.retryable or attempt >= self.max_retries:
                    # 已用掉的重试次数（GitHub #555）：上层错误提示说「已自动重试 N 次」
                    err.retries = attempt
                    raise
                delay = _retry_delay(
                    attempt, err, self.retry_base_delay, self.retry_max_delay
                )
                logger.warning(
                    "LLM 上游错误（kind=%s, status=%s），第 %d/%d 次重试，等待 %.2fs",
                    err.kind,
                    err.status_code,
                    attempt + 1,
                    self.max_retries,
                    delay,
                )
                if delay > 0:
                    await asyncio.sleep(delay)
                attempt += 1

    async def _post_fallback_chain(self, url, payload, primary_err: LLMError):
        """主模型耗尽预算后的模型链尝试（同 provider / endpoint / api_key）。

        每个候选模型**一次初始尝试**；失败按列表顺序试下一个；全部失败抛最后
        一个错误。日志只记模型名与 kind/status（不记 key / header / payload）。
        """
        primary_model = payload.get("model") or self.model
        last_err = primary_err
        for fallback_model in self.fallback_models:
            logger.warning(
                "LLM fallback 切换：主模型 %s 重试耗尽（kind=%s, status=%s）→ "
                "fallback 模型 %s（单次尝试）",
                primary_model,
                primary_err.kind,
                primary_err.status_code,
                fallback_model,
            )
            fallback_payload = dict(payload)
            fallback_payload["model"] = fallback_model
            try:
                return await self._post_once(url, fallback_payload)
            except LLMError as fb_err:
                last_err = fb_err
                logger.warning(
                    "LLM fallback 模型 %s 失败（kind=%s, status=%s）",
                    fallback_model,
                    fb_err.kind,
                    fb_err.status_code,
                )
        # 主模型已用掉的预算记在最终错误上（GitHub #555）：提示里的重试次数说的是
        # 「主模型自动重试了几次」（fallback 每个候选只做一次初始尝试，不计重试）。
        last_err.retries = getattr(primary_err, "retries", 0) or 0
        raise last_err

    async def _post_once(self, url, payload):
        """单次 HTTP POST，异常归类为 :class:`LLMError`。"""
        h = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout)) as c:
            try:
                r = await c.post(url, json=payload, headers=h)
                r.raise_for_status()
                return r.json()
            except httpx.TimeoutException:
                raise LLMError(
                    f"Timeout: {url}", retryable=True, kind="timeout"
                )
            except httpx.HTTPStatusError as e:
                status = e.response.status_code
                body = e.response.text[:200]
                retry_after = _parse_retry_after(
                    e.response.headers.get("Retry-After")
                )
                raise LLMError(
                    f"API {status}: {body}",
                    status_code=status,
                    retryable=_classify_status(status, body),
                    retry_after=retry_after,
                    kind="http",
                )
            except httpx.RequestError as e:
                raise LLMError(f"Network: {e}", retryable=True, kind="network")
