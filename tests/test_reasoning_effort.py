"""思考强度透传 · ``model.reasoning_effort`` → OpenAI-chat wire.

依据（官方 docs 2026-12-16）：

- DeepSeek V4.1 Chat Completion 顶层 ``reasoning_effort``：``none``（关闭思考）/
  ``low`` / ``high`` / ``max``；兼容映射 ``minimal→low``、``medium/xhigh→high``。
  可选 ``thinking: {"type": "disabled"}`` 也可关闭；显式 ``thinking`` 优先于
  ``reasoning_effort``。
- GPT-6.x：``low/medium/high/xhigh/max``，**拒绝 ``none``**；新模型方言用
  ``max_completion_tokens``。
- 其它 openai_chat 模型（gpt-4o / kimi / qwen / deepseek-chat …）**不发** effort，
  保持请求体逐字兼容；Anthropic 路径不发（已有 ``thinking_budget``）。

覆盖：
  R1 DeepSeek V4.1 映射（medium→high、none→none + thinking disabled、low/max/...）
  R2 GPT-6.x 映射 + ``none`` 拒绝 + ``max_completion_tokens``
  R3 非目标模型逐字兼容 / Anthropic 不出现字段
  R4 配置全链路（``from_merged_config`` + 默认 ``medium`` → DeepSeek ``high``）
  R5 与 #151a prompt pack 共用同一份模型族判据（无漂移）
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

import shepherd.core.llm as llm_mod
from shepherd.config_loader import DEFAULT_CONFIG, load_profile_config
from shepherd.core.llm import LLM
from shepherd.gateway.tool_use_enforcer import (
    PACK_DEEPSEEK_V41,
    PACK_OPENAI_GPT6,
    detect_prompt_pack,
)
from shepherd.providers import (
    DialectError,
    detect_model_family,
    uses_max_completion_tokens,
)

# ══════════════════════════════════════════════════════════════════════
# HTTP 替身：在 HTTP 边界取真实 payload
# ══════════════════════════════════════════════════════════════════════


class _FakeResponse:
    status_code = 200
    text = ""

    def __init__(self, body: dict):
        self._body = body

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._body


class _PostCapture:
    def __init__(self):
        self.payloads: list[dict] = []

    async def post(self, url, json=None, headers=None):  # noqa: A002
        self.payloads.append(json)  # type: ignore[arg-type]
        return _FakeResponse(
            {
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


async def _payload(client: LLM) -> dict:
    capture = _PostCapture()
    with patch.object(llm_mod.httpx, "AsyncClient", lambda **kw: capture):
        await client.chat([{"role": "user", "content": "hi"}])
    assert capture.payloads, "请求没有发出"
    return capture.payloads[0]


def _client(model: str, effort: str | None = "medium", *, style: str = "openai_chat",
            base_url: str = "https://api.deepseek.com/v1", max_tokens: int = 4096) -> LLM:
    return LLM(
        model=model,
        base_url=base_url,
        api_key="k",
        api_style=style,
        max_tokens=max_tokens,
        reasoning_effort=effort,
    )


# ══════════════════════════════════════════════════════════════════════
# R1 · DeepSeek V4.1 映射
# ══════════════════════════════════════════════════════════════════════


class TestDeepSeekV41Mapping:
    @pytest.mark.parametrize(
        "effort, expected",
        [
            ("none", "none"),
            ("minimal", "low"),
            ("low", "low"),
            ("medium", "high"),
            ("high", "high"),
            ("xhigh", "high"),
            ("max", "max"),
            ("ultra", "max"),
        ],
    )
    @pytest.mark.asyncio
    async def test_effort_maps_onto_wire(self, effort, expected):
        payload = await _payload(_client("deepseek-flash", effort))
        assert payload["reasoning_effort"] == expected
        if expected == "none":
            assert payload["thinking"] == {"type": "disabled"}
        else:
            assert "thinking" not in payload
        assert payload["max_tokens"] == 4096
        assert "max_completion_tokens" not in payload

    @pytest.mark.parametrize("model", ["deepseek-flash", "deepseek-v4.1", "deepseek-v4.1-pro"])
    @pytest.mark.asyncio
    async def test_production_aliases_all_map(self, model):
        payload = await _payload(_client(model, "medium"))
        assert payload["reasoning_effort"] == "high"

    @pytest.mark.asyncio
    async def test_none_turns_thinking_off(self):
        payload = await _payload(_client("deepseek-flash", "none"))
        assert payload["reasoning_effort"] == "none"
        assert payload["thinking"] == {"type": "disabled"}

    def test_unknown_value_raises_dialect_error_before_request(self):
        with pytest.raises(DialectError) as err:
            _client("deepseek-flash", "bogus")
        message = str(err.value)
        assert "bogus" in message
        assert "none" in message and "max" in message

    def test_absent_effort_sends_nothing(self):
        client = _client("deepseek-flash", None)
        assert client._reasoning_fields == {}
        assert client.reasoning_effort is None

    def test_default_config_keeps_medium(self):
        assert DEFAULT_CONFIG["model"]["reasoning_effort"] == "medium"


# ══════════════════════════════════════════════════════════════════════
# R2 · GPT-6.x 映射 + none 拒绝 + max_completion_tokens
# ══════════════════════════════════════════════════════════════════════


class TestGpt6Mapping:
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
    async def test_effort_maps_onto_wire(self, effort, expected):
        payload = await _payload(
            _client("gpt-6.3-astra", effort, base_url="https://api.openai.com/v1")
        )
        assert payload["reasoning_effort"] == expected
        assert "thinking" not in payload
        # 新模型方言：max_completion_tokens 而非 max_tokens
        assert payload["max_completion_tokens"] == 4096
        assert "max_tokens" not in payload

    def test_none_is_rejected(self):
        with pytest.raises(DialectError) as err:
            _client("gpt-6.3-astra", "none")
        message = str(err.value)
        assert "none" in message
        assert "GPT-6" in message
        assert "xhigh" in message

    @pytest.mark.parametrize("effort", ["bogus", "ultra"])
    def test_unknown_or_ultra_is_rejected(self, effort):
        with pytest.raises(DialectError):
            _client("gpt-6.3-astra", effort)

    def test_gpt6_prefix_needs_max_completion_tokens(self):
        assert uses_max_completion_tokens("gpt-6.3-astra") is True


# ══════════════════════════════════════════════════════════════════════
# R3 · 非目标模型逐字兼容 / Anthropic 不出现字段
# ══════════════════════════════════════════════════════════════════════


class TestUnsupportedModelsIgnoreEffort:
    @pytest.mark.parametrize(
        "model, base_url",
        [
            ("gpt-4o", "https://api.openai.com/v1"),
            ("kimi-k2", "https://api.moonshot.cn/v1"),
            ("qwen-max", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
            ("deepseek-chat", "https://api.deepseek.com/v1"),
            ("gpt-60", "https://api.openai.com/v1"),
            ("deepseek-v4.10", "https://api.deepseek.com/v1"),
        ],
    )
    @pytest.mark.asyncio
    async def test_no_effort_fields_on_wire(self, model, base_url):
        payload = await _payload(_client(model, "medium", base_url=base_url))
        assert "reasoning_effort" not in payload
        assert "thinking" not in payload

    def test_unsupported_model_never_raises_on_any_value(self):
        for raw in ("none", "bogus", "ultra"):
            client = _client("gpt-4o", raw, base_url="https://api.openai.com/v1")
            assert client._reasoning_fields == {}

    @pytest.mark.asyncio
    async def test_anthropic_path_has_no_effort_field(self):
        payload = await _payload(
            _client(
                "deepseek-flash",
                "none",
                style="anthropic",
                base_url="https://api.deepseek.com/anthropic",
            )
        )
        assert "reasoning_effort" not in payload
        assert "thinking" not in payload

    @pytest.mark.asyncio
    async def test_anthropic_claude_ignores_effort_value(self):
        payload = await _payload(
            _client(
                "claude-sonnet-4",
                "bogus",
                style="anthropic",
                base_url="https://api.anthropic.com",
            )
        )
        assert "reasoning_effort" not in payload

    @pytest.mark.asyncio
    async def test_tools_payload_not_disturbed(self):
        client = _client("deepseek-flash", "low")
        capture = _PostCapture()
        with patch.object(llm_mod.httpx, "AsyncClient", lambda **kw: capture):
            await client.chat(
                [{"role": "user", "content": "hi"}],
                system="sys",
                tools=[{"name": "t", "description": "d", "input_schema": {}}],
            )
        payload = capture.payloads[0]
        assert payload["reasoning_effort"] == "low"
        assert payload["tools"][0]["function"]["name"] == "t"
        assert payload["max_tokens"] == 4096


# ══════════════════════════════════════════════════════════════════════
# R4 · 配置全链路
# ══════════════════════════════════════════════════════════════════════


class TestMergedConfigWiring:
    def _write_profile(self, tmp_path: Path, body: str) -> str:
        profile_dir = tmp_path / "profiles" / "probe"
        profile_dir.mkdir(parents=True)
        (profile_dir / "profile.yaml").write_text(body, encoding="utf-8")
        return str(tmp_path)

    def _config(self, tmp_path: Path, monkeypatch, body: str):
        monkeypatch.setenv("PROBE_KEY", "k")
        base = self._write_profile(tmp_path, body)
        config = load_profile_config("probe", base_dir=base)
        config.setdefault("providers", {})["deepseek"] = {
            "type": "openai_chat",
            "base_url": "https://api.deepseek.com/v1",
            "api_key_env": "PROBE_KEY",
        }
        return config

    @pytest.mark.asyncio
    async def test_default_medium_maps_to_high_on_deepseek(self, tmp_path, monkeypatch):
        """默认 ``medium``（DEFAULT_CONFIG）在 DeepSeek V4.1 上映射 ``high``。"""
        body = (
            "model:\n  default: deepseek-flash\n  provider: deepseek\n"
            "  api_key_env: PROBE_KEY\n"
        )
        config = self._config(tmp_path, monkeypatch, body)
        client = LLM.from_merged_config(config, "probe")
        assert client.reasoning_effort == "medium"
        payload = await _payload(client)
        assert payload["reasoning_effort"] == "high"

    @pytest.mark.asyncio
    async def test_explicit_none_reaches_wire(self, tmp_path, monkeypatch):
        body = (
            "model:\n  default: deepseek-flash\n  provider: deepseek\n"
            "  api_key_env: PROBE_KEY\n  reasoning_effort: none\n"
        )
        config = self._config(tmp_path, monkeypatch, body)
        client = LLM.from_merged_config(config, "probe")
        payload = await _payload(client)
        assert payload["reasoning_effort"] == "none"
        assert payload["thinking"] == {"type": "disabled"}

    @pytest.mark.asyncio
    async def test_gpt6_from_merged_config(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PROBE_KEY", "k")
        base = self._write_profile(
            tmp_path,
            "model:\n  default: gpt-6.3-astra\n  provider: openai\n"
            "  api_key_env: PROBE_KEY\n  reasoning_effort: xhigh\n",
        )
        config = load_profile_config("probe", base_dir=base)
        config.setdefault("providers", {})["openai"] = {
            "type": "openai_chat",
            # 第三方 relay：官方 api.openai.com 上的 GPT-6.x + openai_chat 会配置期
            # fail-fast（要求 Responses），relay host 不受影响。
            "base_url": "https://relay.example.com/v1",
            "api_key_env": "PROBE_KEY",
        }
        client = LLM.from_merged_config(config, "probe")
        payload = await _payload(client)
        assert payload["reasoning_effort"] == "xhigh"
        assert payload["max_completion_tokens"] == 4096

    def test_merged_config_rejects_bad_effort_on_supported_family(self, tmp_path, monkeypatch):
        body = (
            "model:\n  default: deepseek-flash\n  provider: deepseek\n"
            "  api_key_env: PROBE_KEY\n  reasoning_effort: bogus\n"
        )
        config = self._config(tmp_path, monkeypatch, body)
        with pytest.raises(DialectError):
            LLM.from_merged_config(config, "probe")


# ══════════════════════════════════════════════════════════════════════
# R5 · 与 #151a prompt pack 共用同一份模型族判据
# ══════════════════════════════════════════════════════════════════════


class TestSharedModelFamily:
    @pytest.mark.parametrize(
        "model, pack",
        [
            ("gpt-6.3-astra", PACK_OPENAI_GPT6),
            ("deepseek-flash", PACK_DEEPSEEK_V41),
            ("openai/deepseek-v4.1-pro", PACK_DEEPSEEK_V41),
            ("gpt-4o", None),
            ("deepseek-chat", None),
            ("gpt-60", None),
            ("deepseek-v4.10", None),
        ],
    )
    def test_prompt_pack_matches_family_detector(self, model, pack):
        family = detect_model_family(model)
        if pack == PACK_OPENAI_GPT6:
            assert family == "gpt6"
        elif pack == PACK_DEEPSEEK_V41:
            assert family == "deepseek_v4.1"
        else:
            assert family is None
        assert detect_prompt_pack(model) == pack
