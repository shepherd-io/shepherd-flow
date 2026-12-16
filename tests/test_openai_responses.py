"""OpenAI Responses API 方言（``openai_responses``）· Responses dialect.

目标（issue #151c）：

  - ``API_STYLES`` 增加 ``openai_responses``；显式选择（env / ``model.api_style``），
    端点启发不猜测；完整端点（``/responses`` / ``/v1/responses``）被前缀校验拦下。
  - 请求转换：``instructions``（system）+ ``input`` 项（``input_text`` /
    ``output_text`` / ``function_call`` / ``function_call_output``）、
    ``tools`` 无 ``function`` 外壳、``max_output_tokens``（不发
    ``max_completion_tokens``）、effort 在 ``reasoning.effort``（不发顶层
    ``reasoning_effort``）。
  - 响应转换：``output`` 的 ``message.output_text`` / ``function_call`` /
    ``reasoning``；``usage`` 用 ``input_tokens`` / ``output_tokens``；
    ``status`` / ``incomplete_details.reason`` 归一化。
  - 配置期 fail-fast：GPT-6.x + ``api.openai.com`` + ``openai_chat`` ⇒
    :class:`DialectError`；relay host 与 ``openai_responses`` 不受影响。

覆盖：

  P1 风格与端点
  P2 文本请求 / 响应
  P3 工具调用与下一轮配对（含 reasoning 原样回传）
  P4 多轮 / 混合消息 / tools 格式
  P5 配置期 fail-fast（官方 host vs relay）
  P6 reasoning effort 在 Responses 下的映射
  P7 loop 端到端
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from shepherd.config_validator import validate_config
from shepherd.core.llm import LLM
from shepherd.core.loop import agent_loop
from shepherd.providers import (
    API_STYLES,
    DialectError,
    OPENAI_RESPONSES_DIALECT,
    infer_api_style,
    normalize_base_url,
    resolve_api_style,
    validate_api_style_for_model,
)
from shepherd.tools.registry import ToolRegistry
from tool_fixtures import probe_tool

# ══════════════════════════════════════════════════════════════════════
# 替身：注入 ``client._post``，在请求边界取证
# ══════════════════════════════════════════════════════════════════════


TEXT_RESPONSE = {
    "id": "resp_1",
    "status": "completed",
    "output": [
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "你好"}],
        }
    ],
    "usage": {"input_tokens": 11, "output_tokens": 7, "total_tokens": 18},
}

TOOL_RESPONSE = {
    "status": "completed",
    "output": [
        {
            "type": "reasoning",
            "id": "rs_1",
            "summary": [{"type": "summary_text", "text": "先想一想"}],
        },
        {
            "type": "function_call",
            "id": "fc_1",
            "call_id": "call_1",
            "name": "echo",
            "arguments": "{\"text\": \"1\"}",
        },
    ],
    "usage": {"input_tokens": 5, "output_tokens": 3},
}

TOOLS = [{"name": "echo", "description": "d", "input_schema": {"type": "object"}}]


def _client(
    model: str = "gpt-6.3-astra",
    *,
    base_url: str = "https://api.openai.com/v1",
    max_tokens: int = 4096,
    reasoning_effort: str | None = None,
) -> LLM:
    return LLM(
        model=model,
        base_url=base_url,
        api_key="k",
        api_style="openai_responses",
        max_tokens=max_tokens,
        reasoning_effort=reasoning_effort,
    )


async def _call(
    client: LLM,
    messages: list[dict],
    *,
    tools=None,
    system=None,
    response: dict | None = None,
) -> tuple[str, dict, dict]:
    seen: dict[str, object] = {}

    async def _fake_post(url, payload):
        seen["url"] = url
        seen["payload"] = payload
        return response if response is not None else TEXT_RESPONSE

    client._post = _fake_post  # type: ignore[assignment]
    result = await client.chat(messages, tools=tools, system=system)
    return str(seen["url"]), seen["payload"], result  # type: ignore[return-value]


# ══════════════════════════════════════════════════════════════════════
# P1 · 风格与端点
# ══════════════════════════════════════════════════════════════════════


class TestStyleAndEndpoint:
    def test_api_styles_includes_responses(self):
        assert "openai_responses" in API_STYLES

    def test_resolve_api_style_explicit_from_env(self, monkeypatch):
        monkeypatch.setenv("SHEPHERD_API_STYLE", "openai_responses")
        assert resolve_api_style(
            {"provider": "openai"}, {}, "https://api.openai.com/v1"
        ) == "openai_responses"

    def test_resolve_api_style_explicit_from_model_section(self, monkeypatch):
        monkeypatch.delenv("SHEPHERD_API_STYLE", raising=False)
        assert resolve_api_style(
            {"api_style": "openai_responses", "provider": "openai"},
            {},
            "https://api.openai.com/v1",
        ) == "openai_responses"

    @pytest.mark.parametrize(
        "url",
        [
            "https://api.openai.com/v1",
            "https://api.deepseek.com/v1",
            "http://127.0.0.1:8000/v1",
        ],
    )
    def test_infer_api_style_never_guesses_responses(self, url):
        assert infer_api_style(url) in ("anthropic", "openai_chat")

    @pytest.mark.parametrize(
        "raw",
        [
            "https://api.openai.com/v1/responses",
            "https://api.openai.com/responses",
        ],
    )
    def test_full_endpoint_suffixes_rejected(self, raw):
        normalised, error = normalize_base_url(raw)
        assert normalised == ""
        assert "前缀" in error
        assert "/responses" in error

    def test_responses_dialect_budget_key(self):
        assert OPENAI_RESPONSES_DIALECT.budget_param == "max_output_tokens"
        assert OPENAI_RESPONSES_DIALECT.budget_fields(4096) == {
            "max_output_tokens": 4096
        }


# ══════════════════════════════════════════════════════════════════════
# P2 · 文本请求 / 响应
# ══════════════════════════════════════════════════════════════════════


class TestTextTurn:
    @pytest.mark.asyncio
    async def test_payload_path_and_shape(self):
        client = _client()
        url, payload, result = await _call(
            client,
            [{"role": "user", "content": "你好"}],
            system="你是助手",
        )
        assert url == "https://api.openai.com/v1/responses"
        assert payload["model"] == "gpt-6.3-astra"
        assert payload["instructions"] == "你是助手"
        assert payload["input"] == [
            {"role": "user", "content": [{"type": "input_text", "text": "你好"}]}
        ]
        assert payload["max_output_tokens"] == 4096
        assert "max_completion_tokens" not in payload
        assert "max_tokens" not in payload
        assert "messages" not in payload
        # 响应解析
        assert result["content"] == "你好"
        assert result["tool_calls"] == []
        assert result["usage"] == {"input_tokens": 11, "output_tokens": 7}
        assert result["finish_reason"] == "stop"
        assert result["reasoning_len"] == 0
        assert result["thinking_blocks"] == []

    @pytest.mark.asyncio
    async def test_system_message_goes_to_instructions_not_input(self):
        client = _client()
        _, payload, _ = await _call(
            client,
            [
                {"role": "system", "content": "规则一"},
                {"role": "user", "content": "hi"},
            ],
            system="规则零",
        )
        assert payload["instructions"] == "规则零\n\n规则一"
        roles = [item.get("role") for item in payload["input"]]
        assert "system" not in roles
        assert roles == ["user"]

    @pytest.mark.asyncio
    async def test_incomplete_max_output_tokens_maps_to_length(self):
        client = _client()
        response = {
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": "截断"}],
                }
            ],
            "usage": {"input_tokens": 3, "output_tokens": 4096},
        }
        _, _, result = await _call(
            client, [{"role": "user", "content": "hi"}], response=response
        )
        assert result["finish_reason"] == "length"
        assert result["content"] == "截断"


# ══════════════════════════════════════════════════════════════════════
# P3 · 工具调用与下一轮配对
# ══════════════════════════════════════════════════════════════════════


class TestToolCalls:
    @pytest.mark.asyncio
    async def test_function_call_parsed_to_loop_shape(self):
        client = _client()
        _, payload, result = await _call(
            client, [{"role": "user", "content": "hi"}], tools=TOOLS,
            response=TOOL_RESPONSE,
        )
        # tools 格式：顶层 name / description / parameters，没有 function 外壳
        assert payload["tools"] == [
            {
                "type": "function",
                "name": "echo",
                "description": "d",
                "parameters": {"type": "object"},
            }
        ]
        assert "function" not in payload["tools"][0]
        # function_call → loop 形状（id 用 call_id，便于配对）
        assert result["tool_calls"] == [
            {"id": "call_1", "name": "echo", "input": {"text": "1"}}
        ]
        assert result["content"] == ""
        # reasoning 项保留原始结构供回传 + 计数
        assert result["thinking_blocks"] == [TOOL_RESPONSE["output"][0]]
        assert result["reasoning_len"] == len("先想一想")

    @pytest.mark.asyncio
    async def test_next_turn_pairs_function_call_and_output(self):
        client = _client()
        messages = [
            {"role": "user", "content": "查一下"},
            {
                "role": "assistant",
                "content": [
                    TOOL_RESPONSE["output"][0],
                    {"type": "text", "text": "我先查"},
                    {"type": "tool_use", "id": "call_1", "name": "echo",
                     "input": {"text": "1"}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "call_1",
                     "content": "echo: 1"},
                ],
            },
        ]
        _, payload, _ = await _call(client, messages, tools=TOOLS)
        items = payload["input"]
        calls = [i for i in items if i.get("type") == "function_call"]
        outputs = [i for i in items if i.get("type") == "function_call_output"]
        assert calls == [
            {
                "type": "function_call",
                "call_id": "call_1",
                "name": "echo",
                "arguments": "{\"text\": \"1\"}",
            }
        ]
        assert outputs == [
            {
                "type": "function_call_output",
                "call_id": "call_1",
                "output": "echo: 1",
            }
        ]
        assert calls[0]["call_id"] == outputs[0]["call_id"]
        # reasoning 项原样回传，assistant 文本用 output_text，tool_result 不产 user 消息
        assert items[1] == TOOL_RESPONSE["output"][0]
        assistant_msgs = [i for i in items if i.get("role") == "assistant"]
        assert assistant_msgs == [
            {
                "role": "assistant",
                "content": [{"type": "output_text", "text": "我先查"}],
            }
        ]
        user_msgs = [i for i in items if i.get("role") == "user"]
        assert len(user_msgs) == 1  # 只有第一条真实用户消息
        assert user_msgs[0]["content"][0]["type"] == "input_text"


# ══════════════════════════════════════════════════════════════════════
# P4 · 多轮 / 混合消息转换
# ══════════════════════════════════════════════════════════════════════


class TestMessageConversion:
    @pytest.mark.asyncio
    async def test_multi_turn_plain_strings(self):
        client = _client()
        messages = [
            {"role": "user", "content": "第一问"},
            {"role": "assistant", "content": "第一答"},
            {"role": "user", "content": "第二问"},
        ]
        _, payload, _ = await _call(client, messages)
        assert payload["input"] == [
            {"role": "user", "content": [{"type": "input_text", "text": "第一问"}]},
            {
                "role": "assistant",
                "content": [{"type": "output_text", "text": "第一答"}],
            },
            {"role": "user", "content": [{"type": "input_text", "text": "第二问"}]},
        ]
        assert "instructions" not in payload  # 无 system ⇒ 不发空 instructions

    @pytest.mark.asyncio
    async def test_user_blocks_with_text_and_tool_result_keep_both(self):
        client = _client()
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "补充说明"},
                    {"type": "tool_result", "tool_use_id": "call_9",
                     "content": "ok"},
                ],
            }
        ]
        _, payload, _ = await _call(client, messages)
        assert payload["input"] == [
            {
                "type": "function_call_output",
                "call_id": "call_9",
                "output": "ok",
            },
            {"role": "user", "content": [{"type": "input_text", "text": "补充说明"}]},
        ]


# ══════════════════════════════════════════════════════════════════════
# P5 · 配置期 fail-fast（官方 host vs relay）
# ══════════════════════════════════════════════════════════════════════


def _merged_config(model: str, base_url: str, api_style: str | None = None) -> dict:
    model_section: dict = {
        "default": model,
        "provider": "probe",
        "api_key_env": "PROBE_KEY",
    }
    if api_style:
        model_section["api_style"] = api_style
    return {
        "model": model_section,
        "providers": {
            "probe": {
                "type": "openai_chat",
                "base_url": base_url,
                "api_key_env": "PROBE_KEY",
            }
        },
    }


class TestOfficialHostFailFast:
    def _clean_env(self, monkeypatch):
        monkeypatch.setenv("PROBE_KEY", "k")
        monkeypatch.delenv("SHEPHERD_BASE_URL", raising=False)
        monkeypatch.delenv("SHEPHERD_API_STYLE", raising=False)

    def test_gpt6_official_host_chat_raises_actionable_error(
        self, monkeypatch
    ):
        self._clean_env(monkeypatch)
        config = _merged_config("gpt-6.3-astra", "https://api.openai.com/v1")
        with pytest.raises(DialectError) as exc:
            LLM.from_merged_config(config, "probe")
        message = str(exc.value)
        assert "openai_responses" in message
        assert "SHEPHERD_API_STYLE" in message
        assert "api.openai.com" in message
        assert "relay" in message

    def test_relay_host_not_blocked(self, monkeypatch):
        self._clean_env(monkeypatch)
        config = _merged_config("gpt-6.3-astra", "https://relay.example.com/v1")
        client = LLM.from_merged_config(config, "probe")
        assert client.api_style == "openai_chat"

    def test_responses_style_not_blocked(self, monkeypatch):
        self._clean_env(monkeypatch)
        config = _merged_config(
            "gpt-6.3-astra", "https://api.openai.com/v1",
            api_style="openai_responses",
        )
        client = LLM.from_merged_config(config, "probe")
        assert client.api_style == "openai_responses"

    def test_non_gpt6_official_host_chat_not_blocked(self, monkeypatch):
        self._clean_env(monkeypatch)
        config = _merged_config("gpt-4o", "https://api.openai.com/v1")
        client = LLM.from_merged_config(config, "probe")
        assert client.api_style == "openai_chat"

    def test_profile_validate_flags_official_gpt6_chat(self, monkeypatch):
        monkeypatch.delenv("SHEPHERD_BASE_URL", raising=False)
        monkeypatch.delenv("SHEPHERD_API_STYLE", raising=False)

        def _cfg(model: str, base_url: str, api_style: str | None = None):
            model_section = {
                "default": model,
                "api_key_env": "PROBE_KEY",
                "provider": "probe",
                "base_url": base_url,
            }
            if api_style:
                model_section["api_style"] = api_style
            return {
                "profile": {"id": "probe", "name": "Probe"},
                "model": model_section,
                "deployment": {"gateway_mode": "shared", "platforms": []},
                "security": {"approval_mode": "smart"},
            }

        errors = validate_config(
            _cfg("gpt-6.3-astra", "https://api.openai.com/v1")
        )
        flags = [e for e in errors if e.code == "API_STYLE_REQUIRES_RESPONSES"]
        assert flags and flags[0].severity == "error"
        assert flags[0].path == "model.api_style"
        assert "openai_responses" in flags[0].message
        # relay host / openai_responses / 非 GPT-6.x 不报
        for cfg in (
            _cfg("gpt-6.3-astra", "https://relay.example.com/v1"),
            _cfg("gpt-6.3-astra", "https://api.openai.com/v1", "openai_responses"),
            _cfg("gpt-4o", "https://api.openai.com/v1"),
        ):
            assert not [
                e for e in validate_config(cfg)
                if e.code == "API_STYLE_REQUIRES_RESPONSES"
            ], cfg

    def test_validate_helper_only_triggers_on_exact_condition(self):
        # 精确官方 host + GPT-6.x + openai_chat ⇒ 抛
        with pytest.raises(DialectError):
            validate_api_style_for_model(
                "gpt-6.3-astra", "https://api.openai.com/v1", "openai_chat"
            )
        # 子域 / 其它 host 不抛
        for base_url in (
            "https://relay.example.com/v1",
            "https://proxy.api.openai.com/v1",
            "https://api.openai.com.evil.example/v1",
        ):
            validate_api_style_for_model(
                "gpt-6.3-astra", base_url, "openai_chat"
            )
        # 其它风格 / 其它模型不抛
        validate_api_style_for_model(
            "gpt-6.3-astra", "https://api.openai.com/v1", "openai_responses"
        )
        validate_api_style_for_model(
            "gpt-4o", "https://api.openai.com/v1", "openai_chat"
        )


# ══════════════════════════════════════════════════════════════════════
# P6 · reasoning effort 在 Responses 下的映射
# ══════════════════════════════════════════════════════════════════════


class TestResponsesReasoningEffort:
    @pytest.mark.parametrize(
        "effort, expected",
        [
            ("minimal", "low"),
            ("low", "low"),
            ("medium", "medium"),
            ("high", "high"),
            ("xhigh", "xhigh"),
            ("max", "max"),
        ],
    )
    @pytest.mark.asyncio
    async def test_gpt6_effort_lands_in_reasoning_effort(self, effort, expected):
        client = _client(reasoning_effort=effort)
        _, payload, _ = await _call(client, [{"role": "user", "content": "hi"}])
        assert payload["reasoning"] == {"effort": expected}
        assert "reasoning_effort" not in payload
        assert "thinking" not in payload

    @pytest.mark.asyncio
    async def test_deepseek_effort_maps_without_top_level_fields(self):
        client = _client(
            "deepseek-flash",
            base_url="https://api.deepseek.com/v1",
            reasoning_effort="medium",
        )
        _, payload, _ = await _call(client, [{"role": "user", "content": "hi"}])
        assert payload["reasoning"] == {"effort": "high"}
        assert "reasoning_effort" not in payload
        assert "thinking" not in payload

    @pytest.mark.asyncio
    async def test_deepseek_none_omits_thinking_field(self):
        client = _client(
            "deepseek-flash",
            base_url="https://api.deepseek.com/v1",
            reasoning_effort="none",
        )
        _, payload, _ = await _call(client, [{"role": "user", "content": "hi"}])
        assert payload["reasoning"] == {"effort": "none"}
        assert "thinking" not in payload

    @pytest.mark.asyncio
    async def test_unsupported_model_sends_no_reasoning(self):
        client = _client("gpt-4o", reasoning_effort="high")
        _, payload, _ = await _call(client, [{"role": "user", "content": "hi"}])
        assert "reasoning" not in payload
        assert "reasoning_effort" not in payload

    def test_gpt6_none_still_rejected_before_request(self):
        with pytest.raises(DialectError):
            _client("gpt-6.3-astra", reasoning_effort="none")


# ══════════════════════════════════════════════════════════════════════
# P7 · loop 端到端（function_call → function_call_output → 最终正文）
# ══════════════════════════════════════════════════════════════════════


def _registry() -> ToolRegistry:
    registry = ToolRegistry()

    async def _echo(text: str = "") -> str:
        return f"echo: {text}"

    registry.register(probe_tool("echo", _echo))
    return registry


@pytest.mark.asyncio
async def test_loop_tool_roundtrip_through_responses():
    client = _client()
    payloads: list[dict] = []

    async def _fake_post(url, payload):
        payloads.append(payload)
        if len(payloads) == 1:
            return TOOL_RESPONSE
        return {
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "done"}],
                }
            ],
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }

    client._post = _fake_post  # type: ignore[assignment]
    config = {"model": "m", "base_url": "http://localhost", "max_turns": 4}
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = client
        result = await agent_loop("go", config, registry=_registry())

    assert result == "done"
    assert len(payloads) == 2
    second_items = payloads[1]["input"]
    calls = [i for i in second_items if i.get("type") == "function_call"]
    outputs = [i for i in second_items if i.get("type") == "function_call_output"]
    assert calls and outputs
    assert calls[0]["call_id"] == outputs[0]["call_id"] == "call_1"
    assert outputs[0]["output"] == "echo: 1"
