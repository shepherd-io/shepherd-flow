"""厂商方言 —— 截断词汇表 / 输出预算参数名 / 思考预算与约束（契约 §7.2）。

规范（仓库内，唯一真源）：

- ``docs/contracts/adapter-contract.md`` §7.2 参数与响应差异
  （+ §十 接入清单 6–8 条、§十二 验证方式）
- ``docs/design/llm-output-budget.md`` §四 代码位置（判据与处置）

覆盖：

  D1 词汇表   —— 四族原词（OpenAI 兼容 / Anthropic / Gemini / Bedrock）
                 → 统一枚举 ``length`` / ``stop`` / ``tool_calls`` / 其它
  D2 参数名   —— 按 provider/model 决定预算参数名
                 （``max_tokens`` ↔ ``max_completion_tokens`` ↔ ``maxOutputTokens``）
  D3 思考预算 —— Anthropic 风格的 ``thinking`` 声明 + 「思考预算 < 输出预算」
                 在**配置期**早响（不发请求）；两条思考长度提取路径都保留

不回归（正向对照）：DeepSeek 路径的 payload **逐字不变**。
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

import shepherd.core.llm as llm_mod
from shepherd.config_loader import DEFAULT_CONFIG, DEFAULT_MAX_TOKENS, load_profile_config
from shepherd.core.llm import LLM
from shepherd.providers import (
    DIALECTS,
    FINISH_LENGTH,
    FINISH_STOP,
    FINISH_TOOL_CALLS,
    GEMINI_DIALECT,
    DialectError,
    normalise_finish_reason,
    resolve_dialect,
    uses_max_completion_tokens,
)

# ══════════════════════════════════════════════════════════════════════
# HTTP 替身：记录**真实 payload**（在 HTTP 边界取证，不看内部属性）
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
    """httpx.AsyncClient 的替身：记录 payload，返回预置响应体。"""

    def __init__(self, body: dict | None = None):
        self.body = body if body is not None else {
            "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        self.payloads: list[dict] = []

    async def post(self, url, json=None, headers=None):  # noqa: A002 - httpx 签名
        self.payloads.append(json)  # type: ignore[arg-type]
        return _FakeResponse(self.body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _openai_body(**message) -> dict:
    return {
        "choices": [{"message": message, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    }


async def _capture_payload(client: LLM, body: dict | None = None) -> list[dict]:
    """跑一轮 chat，返回真正发出去的 payload 列表。"""
    capture = _PostCapture(body)
    with patch.object(llm_mod.httpx, "AsyncClient", lambda **kw: capture):
        await client.chat([{"role": "user", "content": "hi"}])
    return capture.payloads


# ══════════════════════════════════════════════════════════════════════
# D1 · 截断信号词汇表（四族 → 统一枚举）
# ══════════════════════════════════════════════════════════════════════


class TestFinishVocabulary:
    """各风格取值逐条归一化（验收 1）。"""

    @pytest.mark.parametrize(
        "raw, expected",
        [
            # OpenAI 兼容（DeepSeek / Kimi / GLM / Qwen …）
            ("length", FINISH_LENGTH),
            ("stop", FINISH_STOP),
            ("tool_calls", FINISH_TOOL_CALLS),
            ("function_call", FINISH_TOOL_CALLS),
            # Anthropic Messages（stop_reason）
            ("max_tokens", FINISH_LENGTH),
            ("end_turn", FINISH_STOP),
            ("stop_sequence", FINISH_STOP),
            ("tool_use", FINISH_TOOL_CALLS),
            # Gemini（finishReason，全大写）
            ("MAX_TOKENS", FINISH_LENGTH),
            ("STOP", FINISH_STOP),
            # Bedrock Converse（stopReason）与 Anthropic 同词 ⇒ 同一张表覆盖
            ("end_turn", FINISH_STOP),
            ("max_tokens", FINISH_LENGTH),
            # 空值 = 未知
            ("", ""),
            (None, ""),
        ],
    )
    def test_raw_word_maps_to_unified_enum(self, raw, expected):
        assert normalise_finish_reason(raw) == expected

    def test_unknown_word_is_preserved(self):
        """「其它」桶：未知取值原样返回 —— 不静默变成 ``stop``（那等于漏判）。"""
        assert normalise_finish_reason("safety") == "safety"
        assert normalise_finish_reason("guardrail_intervened") == "guardrail_intervened"

    def test_case_folded_fallback(self):
        """各家大小写不同（Gemini 全大写 / Bedrock 小写）⇒ 大小写不敏感兜底。"""
        assert normalise_finish_reason("Max_Tokens") == FINISH_LENGTH
        assert normalise_finish_reason("End_Turn") == FINISH_STOP

    def test_truncation_is_recognised_on_every_route(self):
        """截断判据只有一个值：四族说法都必须落到 ``length``（漏判 = 静默正常）。"""
        for word in ("length", "max_tokens", "MAX_TOKENS"):
            assert normalise_finish_reason(word) == FINISH_LENGTH

    def test_vocabulary_is_a_single_source(self):
        """词汇表只此一份：``core.llm`` 导出的是方言层同一对象（不是副本）。"""
        from shepherd.core import llm as core_llm
        from shepherd.providers import provider_dialect

        assert core_llm.FINISH_LENGTH is provider_dialect.FINISH_LENGTH
        assert core_llm.normalise_finish_reason is provider_dialect.normalise_finish_reason


# ══════════════════════════════════════════════════════════════════════
# D2 · 输出预算的参数名（按 provider / 模型 / 主机判定）
# ══════════════════════════════════════════════════════════════════════


class TestBudgetParameterName:
    """给定 provider/model ⇒ payload 里的参数名正确（验收 2）。"""

    @pytest.mark.parametrize(
        "model",
        ["o1-preview", "o3-mini", "o4-mini", "gpt-5", "gpt-5-mini"],
    )
    def test_new_openai_models_need_max_completion_tokens(self, model):
        assert uses_max_completion_tokens(model, "https://api.openai.com/v1") is True
        assert resolve_dialect("openai_chat", model, "https://api.openai.com/v1").budget_param == (
            "max_completion_tokens"
        )

    @pytest.mark.parametrize(
        "model, base_url",
        [
            ("deepseek-v4-flash", "https://api.deepseek.com/anthropic"),
            ("deepseek-chat", "https://api.deepseek.com"),
            ("kimi-k2", "https://api.moonshot.cn/v1"),
            ("doubao-seed-1.6", "https://ark.cn-beijing.volces.com/api/v3"),
            ("qwen-max", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
        ],
    )
    def test_legacy_compatible_names_keep_max_tokens(self, model, base_url):
        """兼容实现（含自建中转）不得被误判成新模型 —— 传错名字同样会被拒。"""
        assert uses_max_completion_tokens(model, base_url) is False
        assert resolve_dialect("openai_chat", model, base_url).budget_param == "max_tokens"

    def test_openai_host_alone_is_enough(self):
        """模型名不认识、但直连官方端点 ⇒ 仍按新模型处理。"""
        assert uses_max_completion_tokens("some-future-model", "https://api.openai.com/v1") is True

    def test_anthropic_style_always_max_tokens(self):
        for model in ("deepseek-v4-flash", "claude-sonnet-4", "gpt-5"):
            assert resolve_dialect("anthropic", model, "https://api.deepseek.com/anthropic").budget_param == (
                "max_tokens"
            )

    def test_gemini_style_budget_is_nested(self):
        """Gemini 原生风格：``generationConfig.maxOutputTokens``（词汇表已声明）。"""
        assert DIALECTS["gemini"] is GEMINI_DIALECT
        assert GEMINI_DIALECT.budget_fields(4096) == {
            "generationConfig": {"maxOutputTokens": 4096}
        }

    @pytest.mark.asyncio
    async def test_new_model_payload_uses_the_new_key(self):
        """端到端：新模型 ⇒ payload 里是 ``max_completion_tokens``（不是 ``max_tokens``）。"""
        client = LLM(
            model="gpt-5",
            base_url="https://api.openai.com/v1",
            api_key="k",
            api_style="openai_chat",
            max_tokens=8192,
        )
        payloads = await _capture_payload(client, _openai_body(content="ok"))
        assert payloads[0]["max_completion_tokens"] == 8192
        assert "max_tokens" not in payloads[0], "传旧名会被拒 ⇒ 旧名不得同时出现"

    @pytest.mark.asyncio
    async def test_deepseek_payload_is_byte_identical(self):
        """🔴 不回归反证：DeepSeek 路径 payload **逐字不变**（含键顺序）。

        对照形态 = 本议题改动前的既有 payload：只有 ``model`` / ``messages`` /
        ``max_tokens`` 三个键（``system`` / ``tools`` 依次追加）。
        """
        client = LLM(
            model="deepseek-v4-flash",
            base_url="https://api.deepseek.com/anthropic",
            api_key="k",
            api_style="anthropic",
            max_tokens=DEFAULT_MAX_TOKENS,
        )
        payloads = await _capture_payload(client)
        assert payloads[0] == {
            "model": "deepseek-v4-flash",
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 4096,
        }
        assert list(payloads[0]) == ["model", "messages", "max_tokens"]

    @pytest.mark.asyncio
    async def test_deepseek_payload_key_order_with_system_and_tools(self):
        """带 system / tools 时键顺序也不变（system → tools 追加在预算之后）。"""
        client = LLM(
            model="deepseek-v4-flash",
            base_url="https://api.deepseek.com/anthropic",
            api_key="k",
            api_style="anthropic",
            max_tokens=4096,
        )
        capture = _PostCapture()
        with patch.object(llm_mod.httpx, "AsyncClient", lambda **kw: capture):
            await client.chat(
                [{"role": "user", "content": "hi"}],
                system="sys",
                tools=[{"name": "t", "input_schema": {}}],
            )
        assert list(capture.payloads[0]) == ["model", "messages", "max_tokens", "system", "tools"]


# ══════════════════════════════════════════════════════════════════════
# D3 · 思考预算与约束校验
# ══════════════════════════════════════════════════════════════════════


class TestThinkingBudget:
    """Anthropic 风格：思考预算声明 + 「思考预算 < 输出预算」早响（验收 3）。"""

    @pytest.mark.asyncio
    async def test_declared_budget_lands_in_payload(self):
        client = LLM(
            model="claude-sonnet-4",
            base_url="https://api.anthropic.com",
            api_key="k",
            api_style="anthropic",
            max_tokens=8192,
            thinking_budget=2048,
        )
        payloads = await _capture_payload(client)
        assert payloads[0]["thinking"] == {"type": "enabled", "budget_tokens": 2048}
        assert payloads[0]["max_tokens"] == 8192

    @pytest.mark.asyncio
    async def test_absent_budget_sends_no_thinking_key(self):
        """未声明 ⇒ 请求里不出现思考参数（默认行为逐字不变）。"""
        client = LLM(
            model="deepseek-v4-flash",
            base_url="https://api.deepseek.com/anthropic",
            api_key="k",
            api_style="anthropic",
            max_tokens=4096,
        )
        payloads = await _capture_payload(client)
        assert "thinking" not in payloads[0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("budget", [4096, 8192])
    async def test_budget_not_below_output_budget_is_rejected_before_request(self, budget):
        """``思考预算 >= 输出预算`` ⇒ 早响（可读报错）+ **不发请求**。"""
        capture = _PostCapture()
        with patch.object(llm_mod.httpx, "AsyncClient", lambda **kw: capture):
            with pytest.raises(DialectError) as err:
                LLM(
                    model="claude-sonnet-4",
                    base_url="https://api.anthropic.com",
                    api_key="k",
                    api_style="anthropic",
                    max_tokens=4096,
                    thinking_budget=budget,
                )
        assert capture.payloads == [], "约束在本地就能判定 ⇒ 不得把请求发出去"
        message = str(err.value)
        assert "thinking_budget" in message and "max_tokens" in message

    def test_budget_on_a_dialect_without_support_is_rejected(self):
        """能力声明：OpenAI 兼容方言不接思考预算 ⇒ 早响（而不是静默丢掉）。"""
        with pytest.raises(DialectError) as err:
            LLM(
                model="deepseek-chat",
                base_url="https://api.deepseek.com",
                api_key="k",
                api_style="openai_chat",
                max_tokens=4096,
                thinking_budget=1024,
            )
        assert "openai_chat" in str(err.value)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("raw", [0, -5, "abc", ""])
    async def test_invalid_budget_falls_back_to_absent(self, raw):
        """非法值 ⇒ 退回「不声明」（而不是变成一个必然被拒的请求）。"""
        client = LLM(
            model="claude-sonnet-4",
            base_url="https://api.anthropic.com",
            api_key="k",
            api_style="anthropic",
            max_tokens=4096,
            thinking_budget=raw,  # type: ignore[arg-type]
        )
        assert client.thinking_budget is None
        payloads = await _capture_payload(client)
        assert "thinking" not in payloads[0]

    def test_default_config_declares_the_knob_as_off(self):
        """默认值是 ``None``（单一真源 = ``DEFAULT_CONFIG``）—— 默认行为不变。"""
        assert DEFAULT_CONFIG["model"]["thinking_budget"] is None

    def _write_profile(self, tmp_path, body: str) -> str:
        profile_dir = tmp_path / "profiles" / "probe"
        profile_dir.mkdir(parents=True)
        (profile_dir / "profile.yaml").write_text(body, encoding="utf-8")
        return str(tmp_path)

    @pytest.mark.asyncio
    async def test_merged_config_wires_the_budget(self, tmp_path, monkeypatch):
        """配置 → payload 全链路：profile 写 ``thinking_budget`` ⇒ payload 实测生效。"""
        monkeypatch.setenv("PROBE_KEY", "k")
        base = self._write_profile(
            tmp_path,
            "model:\n  default: claude-sonnet-4\n  provider: anthropic\n"
            "  api_key_env: PROBE_KEY\n  max_tokens: 8192\n  thinking_budget: 2048\n",
        )
        config = load_profile_config("probe", base_dir=base)
        config.setdefault("providers", {})["anthropic"] = {
            "type": "anthropic",
            "base_url": "https://api.anthropic.com",
            "api_key_env": "PROBE_KEY",
        }
        client = LLM.from_merged_config(config, "probe")
        payloads = await _capture_payload(client)
        assert payloads[0]["thinking"] == {"type": "enabled", "budget_tokens": 2048}

    def test_merged_config_rejects_violating_pair(self, tmp_path, monkeypatch):
        """配置违规对（思考预算 ≥ 输出预算）⇒ 配置期早响。"""
        monkeypatch.setenv("PROBE_KEY", "k")
        base = self._write_profile(
            tmp_path,
            "model:\n  default: claude-sonnet-4\n  provider: anthropic\n"
            "  api_key_env: PROBE_KEY\n  max_tokens: 4096\n  thinking_budget: 4096\n",
        )
        config = load_profile_config("probe", base_dir=base)
        config.setdefault("providers", {})["anthropic"] = {
            "type": "anthropic",
            "base_url": "https://api.anthropic.com",
            "api_key_env": "PROBE_KEY",
        }
        with pytest.raises(DialectError):
            LLM.from_merged_config(config, "probe")


class TestReasoningLengthExtraction:
    """两条思考长度提取路径**都要保留**（Anthropic 块 / OpenAI 顶层字段）。"""

    @pytest.mark.asyncio
    async def test_anthropic_thinking_and_redacted_blocks_both_count(self):
        body = {
            "content": [
                {"type": "thinking", "thinking": "x" * 10},
                {"type": "redacted_thinking", "data": "y" * 5},
                {"type": "text", "text": "答案"},
            ],
            "stop_reason": "max_tokens",
            "usage": {"input_tokens": 1, "output_tokens": 4096},
        }
        client = LLM("claude-sonnet-4", "https://api.anthropic.com", "k", "anthropic", 4096)
        capture = _PostCapture(body)
        with patch.object(llm_mod.httpx, "AsyncClient", lambda **kw: capture):
            result = await client.chat([{"role": "user", "content": "hi"}])
        assert result["reasoning_len"] == 15
        assert result["content"] == "答案"
        assert result["finish_reason"] == FINISH_LENGTH

    @pytest.mark.asyncio
    @pytest.mark.parametrize("field", ["reasoning_content", "reasoning"])
    async def test_openai_style_reads_both_field_names(self, field):
        """DeepSeek 原生字段 + 网关别名，取到哪个算哪个。"""
        client = LLM("deepseek-chat", "https://api.deepseek.com", "k", "openai_chat", 4096)
        capture = _PostCapture(_openai_body(content="ok", **{field: "z" * 7}))
        with patch.object(llm_mod.httpx, "AsyncClient", lambda **kw: capture):
            result = await client.chat([{"role": "user", "content": "hi"}])
        assert capture.payloads[0]["max_tokens"] == 4096
        assert result["reasoning_len"] == 7

    @pytest.mark.asyncio
    async def test_reasoning_content_wins_over_alias(self):
        """两个字段都在时以 ``reasoning_content`` 为准（原生优先）。"""
        body = _openai_body(content="", reasoning_content="AA", reasoning="BBBBB")
        client = LLM("deepseek-chat", "https://api.deepseek.com", "k", "openai_chat", 4096)
        capture = _PostCapture(body)
        with patch.object(llm_mod.httpx, "AsyncClient", lambda **kw: capture):
            result = await client.chat([{"role": "user", "content": "hi"}])
        assert result["reasoning_len"] == 2
