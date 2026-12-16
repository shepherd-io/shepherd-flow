"""厂商方言 —— 各厂商的参数名 / 截断信号词汇 / 思考形态。

契约：``docs/contracts/adapter-contract.md`` §7.2（参数与响应差异）
设计：``docs/design/llm-output-budget.md``（判据与处置）

**差异只在本层声明一次**。调用点（``core/llm.py`` 的组装与解析、
``core/loop.py`` 的截断分流）只读统一枚举与统一结构，不出现厂商特例分支。

四件事都在这里（契约 §7.2「实现形态」）：

1. **请求参数组装** —— 输出预算的参数名（``budget_fields``）、思考开关与预算
2. **响应归一化** —— 截断信号词汇（:func:`normalise_finish_reason`）、
   思考字段名（:data:`REASONING_FIELDS` / :data:`REASONING_BLOCK_TYPES`）
3. **能力声明** —— 是否支持显式思考预算、输出预算上限
4. **约束校验** —— 参数间依赖（思考预算 < 输出预算），违反即早响

新增厂商 = 在 :data:`DIALECTS` 里加一条、在 :data:`FINISH_VOCABULARY` 里补词，
**不改调用点**。
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from .endpoint_checks import azure_unsupported_message, looks_like_azure

# ══════════════════════════════════════════════════════════════════════
# 统一枚举 —— 「一轮调用是怎么结束的」
# ══════════════════════════════════════════════════════════════════════

#: 输出被上限截断 · Output truncated at the output cap.
#: ⚠️ 这是唯一必须被可靠识别的值：判错会让「预算耗尽、正文为空」
#: 看起来像「模型没有回复」—— 静默退回「看起来正常」比不处理更危险。
FINISH_LENGTH = "length"

#: 模型自然收尾 · Natural stop.
FINISH_STOP = "stop"

#: 模型要求调用工具 · Tool call requested.
FINISH_TOOL_CALLS = "tool_calls"

#: 各协议原词 → 统一枚举 · Provider vocabulary → unified enum.
#: 未列出的取值**原样返回**（「其它」桶）：保留厂商原词比编造一个词更有诊断
#: 价值，也保证新厂商的未知取值不会静默落进 ``stop``。
FINISH_VOCABULARY: dict[str, str] = {
    # ── OpenAI 兼容（DeepSeek / Kimi / GLM / Qwen / 豆包 …）``finish_reason``
    "stop": FINISH_STOP,
    "length": FINISH_LENGTH,
    "tool_calls": FINISH_TOOL_CALLS,
    "function_call": FINISH_TOOL_CALLS,          # 旧版 function calling
    # ── OpenAI Responses ``status`` / ``incomplete_details.reason``
    "completed": FINISH_STOP,
    "max_output_tokens": FINISH_LENGTH,          # ⚠️ 不是 ``max_tokens``
    # ── Anthropic Messages ``stop_reason``
    "end_turn": FINISH_STOP,
    "stop_sequence": FINISH_STOP,
    "max_tokens": FINISH_LENGTH,                 # ⚠️ 不是 ``length``
    "tool_use": FINISH_TOOL_CALLS,
    # ── Gemini ``finishReason``（全大写）
    "STOP": FINISH_STOP,
    "MAX_TOKENS": FINISH_LENGTH,
    # ── Bedrock Converse ``stopReason``
    #    与 Anthropic 同词（end_turn / stop_sequence / tool_use / max_tokens）
    #    ⇒ 已由上表覆盖，无需单列。
}

#: 大小写折算表（Gemini 全大写、Bedrock 小写，网关可能改写大小写）· Folded table.
_FINISH_VOCABULARY_FOLDED: dict[str, str] = {
    word.lower(): reason for word, reason in FINISH_VOCABULARY.items()
}


def normalise_finish_reason(raw: Any) -> str:
    """归一化截断 / 收尾信号 · Normalise a provider finish reason.

    覆盖四族词汇（OpenAI 兼容 / Anthropic Messages / Gemini / Bedrock
    Converse）⇒ 统一枚举：:data:`FINISH_LENGTH` / :data:`FINISH_STOP` /
    :data:`FINISH_TOOL_CALLS` / 其它原词。空值 ⇒ ``""``（未知）。
    """
    value = str(raw or "").strip()
    if not value:
        return ""
    mapped = FINISH_VOCABULARY.get(value)
    if mapped is None:
        mapped = _FINISH_VOCABULARY_FOLDED.get(value.lower())
    return mapped if mapped is not None else value


# ── 思考（推理）内容的位置 ────────────────────────────────────────────

#: 思考内容的**顶层字段**（OpenAI 兼容协议；DeepSeek 原生字段，部分网关叫
#: ``reasoning``）· Top-level thinking fields.
REASONING_FIELDS: tuple[str, ...] = ("reasoning_content", "reasoning")

#: 思考内容以**内容块**形式出现时的块类型（Anthropic Messages 协议）
#: · Thinking block types.
REASONING_BLOCK_TYPES: tuple[str, ...] = ("thinking", "redacted_thinking")

#: 思考块里的正文键（``redacted_thinking`` 只有加密载荷 ``data``，不可读但可计数）
#: · Body keys inside a thinking block.
REASONING_BLOCK_KEYS: tuple[str, ...] = ("thinking", "data")

# ══════════════════════════════════════════════════════════════════════
# 思考强度（``model.reasoning_effort``）—— 模型族判定与厂商映射唯一真源
# ══════════════════════════════════════════════════════════════════════

#: ``model.reasoning_effort`` 的合法取值集合（配置面枚举的单一真源）
#: · Accepted values for ``model.reasoning_effort``.
REASONING_EFFORT_VALUES: tuple[str, ...] = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
    "ultra",
)

#: 支持 ``reasoning_effort`` 参数的模型族标识 · Model families with effort knobs.
MODEL_FAMILY_GPT6 = "gpt6"
MODEL_FAMILY_DEEPSEEK_V41 = "deepseek_v4.1"

#: GPT-6.x：``gpt-6`` 前缀后不能紧跟数字（``gpt-60`` 不算），前导不能是字母数字。
#: 与 gateway/tool_use_enforcer.py 的 prompt pack 选择共用同一份判据（防漂移）。
_GPT6_MODEL_RE = re.compile(r"(?<![a-z0-9])gpt-6(?!\d)")
#: DeepSeek V4.1：生产名 ``deepseek-flash`` 与 ``deepseek-v4.1*`` 命名。
_DEEPSEEK_V41_MODEL_RE = re.compile(
    r"(?<![a-z0-9])(?:deepseek-v4\.1(?!\d)|deepseek-flash(?!\w))"
)


def detect_model_family(model: str) -> str | None:
    """解析模型名属不属于支持 ``reasoning_effort`` 的厂商子族。

    返回 :data:`MODEL_FAMILY_GPT6` / :data:`MODEL_FAMILY_DEEPSEEK_V41`，
    其它一律 ``None``。按边界匹配而非裸子串：``gpt-60`` 不命中 GPT-6.x，
    ``deepseek-v4.10`` 不命中 V4.1。
    """
    name = str(model or "").lower()
    if _GPT6_MODEL_RE.search(name):
        return MODEL_FAMILY_GPT6
    if _DEEPSEEK_V41_MODEL_RE.search(name):
        return MODEL_FAMILY_DEEPSEEK_V41
    return None


#: 需要 reasoning replay 的模型族 · Families whose history carries replay state.
#: 这些族要求上一轮 assistant 的 reasoning 项原样回传；任何破坏性的历史
#: 重写（摘掉中段 / splice 摘要）都会丢 reasoning 项并打破 prefix cache。
REASONING_REPLAY_FAMILIES: tuple[str, ...] = (
    MODEL_FAMILY_DEEPSEEK_V41,
    MODEL_FAMILY_GPT6,
)


def requires_reasoning_history_preserved(model: str) -> bool:
    """该模型是否要求历史中的 reasoning 项原样保留 · Needs reasoning history preserved.

    复用 :func:`detect_model_family` 的唯一判据（不新写 regex）：
    DeepSeek V4.1 / GPT-6.x ⇒ ``True``，其它模型族 ⇒ ``False``。
    """
    return detect_model_family(model) in REASONING_REPLAY_FAMILIES


#: GPT-6.x 可发送的取值与映射（拒绝 ``none``）· GPT-6.x effort mapping.
_GPT6_EFFORT_MAP: dict[str, str] = {
    "minimal": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "max",
}

#: DeepSeek V4.1 可发送的取值与映射（``none`` = 关闭 thinking）· DeepSeek mapping.
_DEEPSEEK_V41_EFFORT_MAP: dict[str, str] = {
    "none": "none",
    "minimal": "low",
    "low": "low",
    "medium": "high",
    "high": "high",
    "xhigh": "high",
    "max": "max",
    "ultra": "max",
}


# ══════════════════════════════════════════════════════════════════════
# 方言声明
# ══════════════════════════════════════════════════════════════════════


class DialectError(ValueError):
    """方言约束被违反 · A provider-dialect constraint was violated.

    在**配置期**抛出（构造 LLM 客户端时），不发请求 —— 参数间的依赖关系
    （如思考预算必须小于输出预算）在本地就能判定，不必等厂商拒绝。
    """


@dataclass(frozen=True)
class ProviderDialect:
    """一家厂商的请求 / 响应方言 · One provider's request & response dialect."""

    #: 方言标识（诊断用）· Dialect key.
    name: str
    #: 输出预算的参数名 · Payload key holding the output budget.
    budget_param: str
    #: 参数名的嵌套路径（空 = 顶层；Gemini 原生风格在 ``generationConfig`` 下）
    #: · Nesting path for the budget key.
    budget_nesting: tuple[str, ...] = ()
    #: 参数侧是否支持**显式思考预算** · Takes an explicit thinking budget.
    supports_thinking: bool = False
    #: 思考参数名 · Payload key holding the thinking declaration.
    thinking_param: str = "thinking"
    #: 思考预算在思考参数里的键 · Key holding the budget inside the thinking block.
    thinking_budget_field: str = "budget_tokens"
    #: 输出预算上限（``None`` = 未声明 —— 不编造数字，由厂商校验兜底）
    #: · Declared output-budget ceiling.
    max_output_tokens: int | None = None
    #: 参数侧是否支持思考强度 · Accepts a reasoning-effort knob.
    supports_reasoning_effort: bool = False
    #: 思考强度的嵌套路径（空 = 顶层 ``reasoning_effort``；Responses 放在
    #: ``reasoning.effort``）· Nesting path for the effort key.
    reasoning_effort_nesting: tuple[str, ...] = ()
    #: 思考强度在嵌套块里的键名 · Key holding effort inside the nesting block.
    reasoning_effort_param: str = "reasoning_effort"
    #: 备注（为何这样声明）· Why it is declared this way.
    note: str = ""

    def _nest(self, nesting: tuple[str, ...], key: str, value: Any) -> dict[str, Any]:
        """把 ``key: value`` 按嵌套路径展开 · Expand one key along *nesting*."""
        if not nesting:
            return {key: value}
        node: dict[str, Any] = {}
        cursor = node
        for part in nesting:
            cursor[part] = {}
            cursor = cursor[part]
        cursor[key] = value
        return node

    def budget_fields(self, budget: int) -> dict[str, Any]:
        """把「预算多大」组成本方言的参数片段 · Budget → payload fragment.

        调用点只说「预算多大」，参数名（含嵌套位置）由方言决定 ——
        ``max_tokens`` ↔ ``max_completion_tokens`` ↔ ``maxOutputTokens``。
        """
        return self._nest(self.budget_nesting, self.budget_param, budget)

    def _effort_fields(self, mapped: str) -> dict[str, Any]:
        """把映射后的 effort 组成本方言的参数片段 · Effort → payload fragment."""
        return self._nest(
            self.reasoning_effort_nesting, self.reasoning_effort_param, mapped
        )

    def thinking_fields(self, budget: int | None, max_tokens: int) -> dict[str, Any]:
        """思考预算 → 本方言的参数片段（含约束校验）· Thinking budget → payload.

        - 未声明预算（``None``）⇒ 返回空：请求里**不出现**思考参数，行为与
          历史版本逐字一致。
        - 方言不支持显式思考预算 ⇒ :class:`DialectError`（能力声明使然）。
        - ``思考预算 >= 输出预算`` ⇒ :class:`DialectError`：思考与正文共享同
          一个输出上限，Anthropic Messages 会直接拒绝这种请求 —— 本地早响
          比等请求被拒更省事，也更容易读懂。
        """
        if budget is None:
            return {}
        if not self.supports_thinking:
            raise DialectError(
                f"{self.name} 方言不支持显式思考预算："
                f"model.thinking_budget={budget}，请移除该项或改用支持思考预算的模型"
            )
        if budget >= max_tokens:
            raise DialectError(
                f"思考预算必须小于输出预算：model.thinking_budget={budget} >= "
                f"model.max_tokens={max_tokens}；思考与正文共享同一个输出上限，"
                f"该请求会被厂商拒绝 —— 请调小 thinking_budget 或调大 max_tokens"
            )
        return {self.thinking_param: {"type": "enabled", self.thinking_budget_field: budget}}

    def reasoning_fields(self, reasoning_effort: str | None, model: str = "") -> dict[str, Any]:
        """思考强度 → 本方言的参数片段（含厂商映射与取值校验）· Effort → payload.

        - ``None`` / 空串 ⇒ 返回空（请求里不出现 effort 参数，行为不变）。
        - 方言不接受 ``reasoning_effort``（Anthropic / Gemini）⇒ 返回空：
          不回退到别的参数，也不报错（Anthropic 已有 thinking_budget，不混用）。
        - 模型不属于目标族（GPT-6.x / DeepSeek V4.1）⇒ 静默返回空，
          保持请求体逐字兼容（gpt-4o / kimi / qwen / deepseek-chat 等）。
        - 目标族 ⇒ 按厂商映射；未知取值 / GPT-6.x 的 ``none`` ⇒
          :class:`DialectError`（配置期早响）。

        出处：官方 docs 2026-12-16（DeepSeek V4.1 Chat Completion 顶层
        ``reasoning_effort``：none/low/high/max，兼容映射 minimal→low、
        medium/xhigh→high；GPT-6.x：low/medium/high/xhigh/max，拒绝 none）。
        """
        if reasoning_effort is None or not self.supports_reasoning_effort:
            return {}
        raw = str(reasoning_effort).strip().lower()
        if not raw:
            return {}
        family = detect_model_family(model)
        if family == MODEL_FAMILY_GPT6:
            mapped = _GPT6_EFFORT_MAP.get(raw)
            if mapped is None:
                raise DialectError(
                    f"GPT-6.x 不接受 model.reasoning_effort={reasoning_effort!r}："
                    f"合法值 low | medium | high | xhigh | max"
                    f"（minimal 映射 low；GPT-6.x 拒绝 none）"
                )
            return self._effort_fields(mapped)
        if family == MODEL_FAMILY_DEEPSEEK_V41:
            mapped = _DEEPSEEK_V41_EFFORT_MAP.get(raw)
            if mapped is None:
                raise DialectError(
                    f"DeepSeek V4.1 不接受 model.reasoning_effort={reasoning_effort!r}："
                    f"合法值 none | minimal | low | medium | high | xhigh | max | ultra"
                )
            fields: dict[str, Any] = self._effort_fields(mapped)
            if mapped == "none" and not self.reasoning_effort_nesting:
                # 显式 thinking 优先于 reasoning_effort；两者同时给，语义更明确。
                # Responses 方言没有顶层 ``thinking`` 字段（会 400），effort 本身已表达。
                fields["thinking"] = {"type": "disabled"}
            return fields
        return {}


#: Anthropic Messages 方言（``stop_reason`` / ``max_tokens`` 必填 / 思考块）
ANTHROPIC_DIALECT = ProviderDialect(
    name="anthropic",
    budget_param="max_tokens",
    supports_thinking=True,
    note="Messages API：max_tokens 必填；思考以 thinking/redacted_thinking 块返回",
)

#: OpenAI 兼容方言（``finish_reason`` / ``max_tokens``）
OPENAI_CHAT_DIALECT = ProviderDialect(
    name="openai_chat",
    budget_param="max_tokens",
    supports_reasoning_effort=True,
    note="Chat Completions 兼容（DeepSeek / Kimi / GLM / Qwen / 豆包 …）；"
    "reasoning_effort 只对目标模型族（GPT-6.x / DeepSeek V4.1）发送",
)

#: OpenAI 新模型方言（``o`` 系 / gpt-5 / gpt-6 ⇒ 拒收 ``max_tokens``）
OPENAI_COMPLETION_DIALECT = ProviderDialect(
    name="openai_chat_new_model",
    budget_param="max_completion_tokens",
    supports_reasoning_effort=True,
    note="新模型（o1/o3/o4/gpt-5/gpt-6 系）改用 max_completion_tokens，传旧名会被拒",
)

#: OpenAI Responses 方言（``POST {base_url}/responses``；``max_output_tokens``；
#: effort 在 ``reasoning.effort``，顶层 ``reasoning_effort`` 是 chat-only）
OPENAI_RESPONSES_DIALECT = ProviderDialect(
    name="openai_responses",
    budget_param="max_output_tokens",
    supports_reasoning_effort=True,
    reasoning_effort_nesting=("reasoning",),
    reasoning_effort_param="effort",
    note="Responses API：预算用 max_output_tokens；effort 走 reasoning.effort；"
    "system 放 instructions，工具调用是顶层 function_call / function_call_output 项",
)

#: Gemini 原生方言（``finishReason`` / 嵌套 ``maxOutputTokens``）
#: ⚠️ 适配器层尚未接入 Gemini 原生传输 —— 本方言只声明**词汇与参数名**，
#: 不参与自动判定（避免把 Gemini 的 OpenAI 兼容端点误判成原生端点）。
GEMINI_DIALECT = ProviderDialect(
    name="gemini",
    budget_param="maxOutputTokens",
    budget_nesting=("generationConfig",),
    note="原生 generateContent：预算在 generationConfig.maxOutputTokens；截断词 MAX_TOKENS",
)

#: 全部已声明方言（按标识查）· All declared dialects.
DIALECTS: dict[str, ProviderDialect] = {
    d.name: d for d in (
        ANTHROPIC_DIALECT,
        OPENAI_CHAT_DIALECT,
        OPENAI_COMPLETION_DIALECT,
        OPENAI_RESPONSES_DIALECT,
        GEMINI_DIALECT,
    )
}

# ── 能力判定：按**模型名 / 主机名**，不把厂商名硬编码进调用点 ──────────

#: OpenAI 新模型族前缀（拒收 ``max_tokens``）· New-model prefixes.
NEW_OPENAI_MODEL_PREFIXES: tuple[str, ...] = ("o1", "o3", "o4", "gpt-5", "gpt-6")

#: OpenAI 官方端点主机 · OpenAI's own host.
_OPENAI_HOSTS: frozenset[str] = frozenset({"api.openai.com"})


def _host_of(base_url: str) -> str:
    """取 base_url 的主机名（小写；解析失败 ⇒ ``""``）· Host of a base URL."""
    try:
        return (urlparse(str(base_url or "")).hostname or "").lower()
    except ValueError:
        return ""


def uses_max_completion_tokens(model: str, base_url: str = "") -> bool:
    """该模型是否必须用 ``max_completion_tokens`` · Needs the new budget key.

    判据是**模型名 / 主机名**（不是厂商标签）：新模型族前缀命中，或直连
    OpenAI 官方端点 —— 未知的中转端点只要模型名对得上也照样升级。
    """
    name = str(model or "").strip().lower()
    if name.startswith(NEW_OPENAI_MODEL_PREFIXES):
        return True
    return _host_of(base_url) in _OPENAI_HOSTS


def resolve_dialect(api_style: str, model: str = "", base_url: str = "") -> ProviderDialect:
    """按 API 风格 + 模型名 / 主机名选方言 · Resolve the dialect in use.

    - ``openai_responses`` ⇒ Responses 方言
    - ``openai_chat`` 且模型属新模型族（或直连官方端点）⇒ 新模型方言
    - ``openai_chat`` 其余 ⇒ OpenAI 兼容方言
    - 其余风格（含未知 / 空）⇒ Anthropic Messages 方言（历史默认）
    """
    style = str(api_style or "").strip().lower()
    if style == OPENAI_RESPONSES_DIALECT.name:
        return OPENAI_RESPONSES_DIALECT
    if style == "openai_chat":
        if uses_max_completion_tokens(model, base_url):
            return OPENAI_COMPLETION_DIALECT
        return OPENAI_CHAT_DIALECT
    return ANTHROPIC_DIALECT


def validate_api_style_for_model(model: str, base_url: str, api_style: str) -> None:
    """配置期 fail-fast：官方 host 上的 GPT-6.x 配 ``openai_chat`` ⇒ DialectError。

    官方 GPT-6.x 的工具调用要求 Responses API；只在**精确匹配**官方主机
    （``api.openai.com``）时拦截 —— 第三方 relay 同名模型仍可用 ``openai_chat``。
    显式选了 ``openai_responses`` 或模型不属 GPT-6.x 时不抛。
    """
    if (
        str(api_style or "").strip().lower() == OPENAI_CHAT_DIALECT.name
        and detect_model_family(model) == MODEL_FAMILY_GPT6
        and _host_of(base_url) in _OPENAI_HOSTS
    ):
        raise DialectError(
            f"模型 {model!r} 直连 OpenAI 官方端点（{_host_of(base_url)}）时"
            f"不能用 api_style=openai_chat：官方 GPT-6.x 的工具调用要求 Responses API。"
            f"请设 model.api_style: openai_responses 或 "
            f"{API_STYLE_ENV_VAR}=openai_responses；第三方 relay 仍可继续用 openai_chat"
        )


# ══════════════════════════════════════════════════════════════════════
# 端点（base URL）—— 归一化 / 校验 / 方言推断 / 生效优先级
#
# 设计：``docs/design/provider-endpoint.md``（D2 优先级 / D3 方言 / D4 取值 /
# D5 URL 校验 / D6 安全）。**唯一真源**：加载期校验（config_validator）、运行时
# 取值（core/llm.py）、doctor 的 G 段探测都调本节的同一批函数 —— 三处各写一份
# 判据的话，端点一改就会漂移（设计 §六「双源不一致」）。
# ══════════════════════════════════════════════════════════════════════

#: 生效端点（前缀）的环境变量名 · Env var holding the effective base URL.
BASE_URL_ENV_VAR = "SHEPHERD_BASE_URL"

#: 显式接口风格的环境变量名 · Env var holding an explicit API style.
API_STYLE_ENV_VAR = "SHEPHERD_API_STYLE"

#: 可选的合法方言取值 · Accepted API styles.
#: （不静默接受 ``openai`` 之类的近义写法 —— 请求路径只差一个词，错了极难查。）
#: ``openai_responses`` 不由端点启发推断（``infer_api_style`` 仍只给
#: ``anthropic`` / ``openai_chat``）—— 必须显式选择。
API_STYLES: tuple[str, ...] = ("anthropic", "openai_chat", "openai_responses")

#: 误填成「完整端点」的结尾判据 · Full-endpoint suffixes.
#: 端点要填的是**前缀**（客户端自己拼 ``/v1/messages`` 或 ``/chat/completions``），
#: 填成完整端点会拼出 ``/v1/messages/v1/messages`` 这种必然 404 的路径。
FULL_ENDPOINT_SUFFIXES: tuple[str, ...] = (
    "/chat/completions",
    "/v1/chat/completions",
    "/v1/messages",
    "/responses",
    "/v1/responses",
)

#: 官方 Anthropic 端点主机 · Official Anthropic hosts.
#: 为什么要有它：官方端点的**路径**里没有 ``/anthropic``（就是 ``/v1``），
#: 只按路径推断会把它判成 OpenAI 兼容 ⇒ 真正走 Messages 协议反而被误判。
_ANTHROPIC_HOSTS: frozenset[str] = frozenset({"api.anthropic.com"})


def _azure_label(raw: str) -> str:
    """错误文案里的 Azure 主体：``host[:port]``（不印完整路径）。"""
    try:
        parsed = urlparse(raw)
        host = parsed.hostname or ""
        port = parsed.port
    except ValueError:
        return str(raw or "")
    if not host:
        return str(raw or "")
    return f"{host}:{port}" if port else host


def normalize_base_url(url: Any, *, label: str = "模型端点") -> tuple[str, str]:
    """归一化并校验端点前缀 · Normalise & validate a base URL.

    返回 ``(规范化端点, 错误文案)``：通过时错误为空串，失败时端点为空串。
    规则（设计 D5）：

    - 只接受 ``http`` / ``https``，且必须带主机名
    - 禁止 URL 内嵌凭据（``user:pass@host``）/ query（``?``）/ fragment（``#``）
    - 去掉尾部 ``/``（客户端按 ``base_url + "/v1/messages"`` 拼接）
    - 以 ``/chat/completions``、``/v1/chat/completions``、``/v1/messages`` 结尾
      ⇒ 报错并点明「这里填**前缀**」

    ``label`` 只影响错误文案里的称呼（默认「模型端点」）：飞书域名（``FEISHU_BASE_URL``）
    复用同一套规则时传「飞书域名」，判据一份、称呼各说各的。**默认值逐字保持原样**
    （既有文案与用例不受影响）。
    """
    raw = str(url or "").strip()
    if not raw:
        return "", f"{label}为空白：请填 provider 前缀（如 http://127.0.0.1:8000/v1）"
    if any(ch.isspace() for ch in raw):
        return "", f"{label}里不能有空白字符：{raw!r}"
    if "?" in raw or "#" in raw:
        # 带 query / fragment 一律是用法错误（端点填的是**前缀**），但 Azure 形态
        # 的错因不同：`?api-version=` 正是 Azure 的必需参数，说明「不是填错了，
        # 是内核不支持这种方言」（设计 §十 Azure 形态）。文案换一句，判据不变。
        if looks_like_azure(raw):
            return "", azure_unsupported_message(_azure_label(raw))
        return "", f"{label}只填前缀：不要带 query（?）或 fragment（#）（当前: {raw!r}）"
    try:
        parsed = urlparse(raw)
        scheme = (parsed.scheme or "").lower()
        host = parsed.hostname or ""
        _ = parsed.port  # 非法端口在这里抛 ValueError
    except ValueError as exc:
        return "", f"{label}解析失败（{exc}）：{raw!r}"
    if scheme not in ("http", "https"):
        return "", f"{label}必须以 http:// 或 https:// 开头（当前: {raw!r}）"
    if not host:
        return "", f"{label}缺少主机名：{raw!r}"
    if parsed.username is not None or parsed.password is not None:
        return "", f"{label}里不能内嵌凭据（user:pass@host）：{raw!r}"
    path = (parsed.path or "").rstrip("/")
    lowered = path.lower()
    for suffix in FULL_ENDPOINT_SUFFIXES:
        if lowered.endswith(suffix):
            hint = path[: -len(suffix)] or "/v1"
            return "", (
                f"{label}以 {suffix} 结尾 —— 这里填**前缀**，不是完整端点："
                f"去掉 {suffix}（应填 {scheme}://{parsed.netloc}{hint}）"
            )
    return f"{scheme}://{parsed.netloc}{path}", ""


def infer_api_style(base_url: Any) -> str:
    """按端点推断方言 · Guess the API style from the endpoint.

    路径含 ``/anthropic``（如 ``https://api.deepseek.com/anthropic``）⇒
    :data:`ANTHROPIC_DIALECT` 那一族（``anthropic``）；官方 Anthropic 端点
    （路径只有 ``/v1``）同样判 ``anthropic``；其余一律按 OpenAI 兼容
    （自建 vLLM / SGLang / 第三方转发的主流形态）。

    启发式只用在「人没明说」的时候 —— 显式 ``SHEPHERD_API_STYLE`` /
    ``model.api_style`` 永远优先（设计 D3）。
    """
    try:
        parsed = urlparse(str(base_url or ""))
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "").lower()
    except ValueError:
        return OPENAI_CHAT_DIALECT.name
    if "/anthropic" in path or host in _ANTHROPIC_HOSTS:
        return ANTHROPIC_DIALECT.name
    return OPENAI_CHAT_DIALECT.name


def resolve_base_url(
    model_section: Mapping[str, Any] | None,
    providers: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """生效端点：env > ``model.base_url`` > ``providers.<p>.base_url`` > 空。

    空串 = 一个候选都没有（调用方**硬失败**，不猜）。这里是 D2 的唯一实现，
    ``core/llm.py`` 与 ``scripts/install.sh`` 的 doctor G 段都调它。
    """
    model = model_section or {}
    env = os.environ if environ is None else environ
    provider_name = str(model.get("provider") or "")
    provider_base = ((providers or {}).get(provider_name) or {}).get("base_url", "")
    candidates = (
        env.get(BASE_URL_ENV_VAR),
        model.get("base_url"),
        provider_base,
    )
    for candidate in candidates:
        value = str(candidate or "").strip()
        if value:
            return value
    return ""


def resolve_api_style(
    model_section: Mapping[str, Any] | None,
    providers: Mapping[str, Any] | None = None,
    base_url: str = "",
    environ: Mapping[str, str] | None = None,
) -> str:
    """生效方言：显式 > 端点启发 > ``providers.<p>.type`` > ``anthropic``。

    显式来源 = ``SHEPHERD_API_STYLE``（env）或 ``model.api_style``（profile.yaml）。
    显式值只认 :data:`API_STYLES`；其它值 ⇒ :class:`DialectError`（配置期失败并
    列出合法值，**不**静默退回默认 —— 静默退回的后果是请求打到错误路径）。
    """
    model = model_section or {}
    env = os.environ if environ is None else environ
    explicit = str(env.get(API_STYLE_ENV_VAR) or "").strip() or str(
        model.get("api_style") or ""
    ).strip()
    if explicit:
        style = explicit.lower()
        if style not in API_STYLES:
            raise DialectError(
                f"接口风格 api_style={explicit!r} 不合法：只能取 "
                f"{' | '.join(API_STYLES)}（设置处：{API_STYLE_ENV_VAR} 或 model.api_style）"
            )
        return style
    if str(base_url or "").strip():
        return infer_api_style(base_url)
    provider_name = str(model.get("provider") or "")
    provider_style = str(
        ((providers or {}).get(provider_name) or {}).get("type") or ""
    ).strip().lower()
    return provider_style if provider_style in API_STYLES else ANTHROPIC_DIALECT.name
