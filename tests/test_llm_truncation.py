"""LLM「空返回」归位 —— finish_reason 判据 / max_tokens 参数化 / 截断续写 / 判据归位。

设计：llm-empty-response-truncation-v1（输出预算截断的判据与落地）。

真实样本（本案的判据输入，来自 audit.db ops_metrics，可复跑）：

    09-30 21:57:13  turn 17  in=1089  out=4096  18.0s  content_len=0  tool_calls=0
    09-30 21:57:31  turn 18  in= 193  out=4096  18.2s  content_len=0  tool_calls=0

两轮都是「输出撞满上限（4096）+ 答案区为空」——内容全在思考里；解析层丢掉了
finish_reason / 思考长度，于是被误报成「模型返回为空」。

覆盖（验收 1-3）：
  D1 可观测性 —— 解析层返回 finish_reason / reasoning_len；逐轮日志一眼可判
  D2 参数化   —— profile 设 max_tokens ⇒ payload 实测；不设 ⇒ 4096（默认不动）
  D3 截断分流 —— finish=length ⇒ 续写（上限可配）；真·空 ⇒ 保留一次性原样重试
  D4 判据归位 —— 空返回不再标 EXIT_COMPLETED，且产出用户可见解释句（非空白）

不变量（正向对照）：正常文本回复（out < 上限）行为**逐字不变** —— 日志只增字段、
调用次数不变、不注入任何续写消息。
"""

from __future__ import annotations

import copy
import re

import pytest
from unittest.mock import AsyncMock, patch

import shepherd.core.llm as llm_mod
import shepherd.core.loop as loop_mod
from shepherd.config_loader import DEFAULT_CONFIG, load_profile_config
from shepherd.context.comparator import FRAMEWORK_INJECTION_PREFIX
from shepherd.core.llm import (
    DEFAULT_MAX_TOKENS,
    FINISH_LENGTH,
    LLM,
    normalise_finish_reason,
)
from shepherd.core.loop import (
    EXIT_COMPLETED,
    EXIT_EMPTY_CONTENT,
    agent_loop,
    empty_response_explanation,
    last_exit_reason,
    length_continuation_text,
    resolve_length_continuation_max,
)
from shepherd.gateway.adapter_base import (
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
)
from shepherd.gateway.core import ContextAssembler, GatewayCore, SessionManager
from shepherd.gateway.delivery import DeliveryEngine
from shepherd.gateway.router import AgentRouter
from shepherd.locales import LocaleManager
from shepherd.tools.registry import ToolRegistry

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_WORD_RE = re.compile(r"[A-Za-z]{2,}")


# ══════════════════════════════════════════════════════════════════════
# helpers —— 真实样本形态的响应构造器
# ══════════════════════════════════════════════════════════════════════

def truncated_response(reasoning_len: int = 3812, out_tokens: int = 4096,
                       in_tokens: int = 1089) -> dict:
    """turn 17/18 形态：输出撞满上限、答案区为空、预算全在思考里。"""
    return {
        "content": "",
        "tool_calls": [],
        "usage": {"input_tokens": in_tokens, "output_tokens": out_tokens},
        "finish_reason": FINISH_LENGTH,
        "reasoning_len": reasoning_len,
    }


def empty_response() -> dict:
    """真·空返回形态：没有 finish 信息、没有思考、没有 token（旧解析层的样例）。"""
    return {
        "content": "",
        "tool_calls": [],
        "usage": {"input_tokens": 10, "output_tokens": 0},
        "finish_reason": "",
        "reasoning_len": 0,
    }


def text_response(text: str, out_tokens: int = 120) -> dict:
    """正常文本回复（out < 上限）。"""
    return {
        "content": text,
        "tool_calls": [],
        "usage": {"input_tokens": 10, "output_tokens": out_tokens},
        "finish_reason": "end_turn",
        "reasoning_len": 0,
    }


class _CapturingLLM:
    """假 LLM：逐次记录 messages，并按序返回预置响应。"""

    def __init__(self, responses: list[dict]):
        self._responses = responses
        self.snapshots: list[list[dict]] = []
        self.mock = AsyncMock()
        self.mock.chat.side_effect = self._chat

    async def _chat(self, messages, **kwargs):
        self.snapshots.append(copy.deepcopy(messages))
        return self._responses[len(self.snapshots) - 1]


async def _run(config: dict, responses: list[dict]) -> tuple[str, _CapturingLLM]:
    llm = _CapturingLLM(responses)
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        result = await agent_loop("go", config, registry=ToolRegistry())
    return result, llm


def _framework_texts_in(snapshot: list[dict]) -> list[str]:
    """快照里以框架前缀开头的注入文本（末段提醒 / 续写指令同一条通道）。"""
    found: list[str] = []
    for msg in snapshot:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            text = str(block.get("text", ""))
            if text.startswith(FRAMEWORK_INJECTION_PREFIX):
                found.append(text)
    return found


# ══════════════════════════════════════════════════════════════════════
# D1 · 解析层：finish_reason / reasoning_len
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
    """httpx.AsyncClient 的替身：记录**真实 payload**，返回预置响应体。

    在 HTTP 边界截获 —— 测的是「实际发出去的 max_tokens」，而不是内部属性。
    """

    def __init__(self, body: dict):
        self.body = body
        self.payloads: list[dict] = []

    async def post(self, url, json=None, headers=None):  # noqa: A002 - httpx 签名
        self.payloads.append(json)  # type: ignore[arg-type]
        return _FakeResponse(self.body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _llm_with_capture(style: str, body: dict, max_tokens: int = DEFAULT_MAX_TOKENS):
    client = LLM(
        model="test-model",
        base_url="http://localhost",
        api_key="k",
        api_style=style,
        max_tokens=max_tokens,
    )
    capture = _PostCapture(body)
    return client, capture


ANTHROPIC_THINKING_BODY = {
    "content": [{"type": "thinking", "thinking": "x" * 3812}],
    "stop_reason": "max_tokens",
    "usage": {"input_tokens": 1089, "output_tokens": 4096},
}

ANTHROPIC_TEXT_BODY = {
    "content": [{"type": "text", "text": "结论：没问题"}],
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 10, "output_tokens": 12},
}

OPENAI_TRUNCATED_BODY = {
    "choices": [
        {
            "message": {"content": "", "reasoning_content": "y" * 3000},
            "finish_reason": "length",
        }
    ],
    "usage": {"prompt_tokens": 1089, "completion_tokens": 4096},
}


class TestParseLayerObservability:
    """D1：解析层必须把 finish_reason 与思考长度**读出来**（缺口 B）。"""

    @pytest.mark.asyncio
    async def test_anthropic_truncation_is_normalised_to_length(self):
        """真实样本：Anthropic 协议下截断的 stop_reason 是 ``max_tokens``。

        实测（DeepSeek 的 Anthropic 兼容端点，max_tokens=32 + 长文请求）：

            stop_reason: max_tokens
            block[0] type='thinking' len=59

        ⇒ 归一为 ``length`` 之后，分流判据只认一个值。
        """
        client, capture = _llm_with_capture("anthropic", ANTHROPIC_THINKING_BODY)
        with patch.object(llm_mod.httpx, "AsyncClient", lambda **kw: capture):
            result = await client.chat([{"role": "user", "content": "hi"}])

        assert result["content"] == ""
        assert result["finish_reason"] == FINISH_LENGTH
        assert result["reasoning_len"] == 3812
        assert result["usage"] == {"input_tokens": 1089, "output_tokens": 4096}
        assert capture.payloads[0]["max_tokens"] == 4096

    @pytest.mark.asyncio
    async def test_anthropic_normal_reply_maps_to_unified_stop(self):
        """正常收尾归一为统一枚举 ``stop``（``end_turn`` ⇒ ``stop``）+ 思考长度 0。

        词汇表按契约 §7.2 ① 扩为「四族原词 → 统一枚举」
        （``length`` / ``stop`` / ``tool_calls`` / 其它）；此前只对齐截断词、
        其余原样透传，调用点没有稳定的「正常收尾」值可用。
        """
        client, capture = _llm_with_capture("anthropic", ANTHROPIC_TEXT_BODY)
        with patch.object(llm_mod.httpx, "AsyncClient", lambda **kw: capture):
            result = await client.chat([{"role": "user", "content": "hi"}])

        assert result["content"] == "结论：没问题"
        assert result["finish_reason"] == "stop"
        assert result["reasoning_len"] == 0

    @pytest.mark.asyncio
    async def test_openai_style_reads_reasoning_content(self):
        """OpenAI 协议：``finish_reason=length`` + ``reasoning_content`` 计数。"""
        client, capture = _llm_with_capture("openai_chat", OPENAI_TRUNCATED_BODY)
        with patch.object(llm_mod.httpx, "AsyncClient", lambda **kw: capture):
            result = await client.chat([{"role": "user", "content": "hi"}])

        assert result["finish_reason"] == FINISH_LENGTH
        assert result["reasoning_len"] == 3000
        assert result["content"] == ""

    @pytest.mark.asyncio
    async def test_missing_fields_default_to_empty_and_zero(self):
        """缺省值：``""`` / ``0`` —— 旧形态响应也不得 KeyError。"""
        body = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
        client, capture = _llm_with_capture("openai_chat", body)
        with patch.object(llm_mod.httpx, "AsyncClient", lambda **kw: capture):
            result = await client.chat([{"role": "user", "content": "hi"}])

        assert result["finish_reason"] == "stop"
        assert result["reasoning_len"] == 0
        assert result["usage"] == {"input_tokens": 0, "output_tokens": 0}

    def test_normalise_table(self):
        """归一表：四族原词 → 统一枚举；表外的取值原样保留（「其它」桶）。

        契约 §7.2 ①：截断词各家不同（Anthropic ``max_tokens``、Gemini
        ``MAX_TOKENS``、Bedrock ``max_tokens``），收尾/工具词同样要对齐，
        否则调用点判「正常收尾」得同时记四套词汇。表外的未知词原样返回 ——
        静默落进 ``stop`` 会把「不认识」伪装成「正常」。
        """
        assert normalise_finish_reason("max_tokens") == FINISH_LENGTH
        assert normalise_finish_reason("length") == FINISH_LENGTH
        assert normalise_finish_reason("MAX_TOKENS") == FINISH_LENGTH
        assert normalise_finish_reason("end_turn") == "stop"
        assert normalise_finish_reason("stop_sequence") == "stop"
        assert normalise_finish_reason("tool_calls") == "tool_calls"
        assert normalise_finish_reason("tool_use") == "tool_calls"
        assert normalise_finish_reason("safety") == "safety"
        assert normalise_finish_reason(None) == ""
        assert normalise_finish_reason("") == ""


# ══════════════════════════════════════════════════════════════════════
# D2 · max_tokens 参数化（默认值不动）
# ══════════════════════════════════════════════════════════════════════

class TestMaxTokensParameterisation:
    """D2：profile 显式开启才生效；不写 ⇒ 与改动前逐字相同（4096）。"""

    def test_builtin_default_is_unchanged(self):
        assert DEFAULT_CONFIG["model"]["max_tokens"] == 4096
        assert DEFAULT_MAX_TOKENS == DEFAULT_CONFIG["model"]["max_tokens"]

    def _write_profile(self, tmp_path, body: str) -> str:
        profile_dir = tmp_path / "profiles" / "probe"
        profile_dir.mkdir(parents=True)
        (profile_dir / "profile.yaml").write_text(body, encoding="utf-8")
        return str(tmp_path)

    def _merged(self, tmp_path, model_extra: str) -> dict:
        base = self._write_profile(
            tmp_path,
            "model:\n  default: probe-model\n  provider: deepseek\n"
            "  api_key_env: PROBE_KEY\n" + model_extra,
        )
        config = load_profile_config("probe", base_dir=base)
        assert config["model"]["default"] == "probe-model"
        return config

    @pytest.mark.asyncio
    async def test_profile_omitting_max_tokens_still_sends_4096(self, tmp_path, monkeypatch):
        """不设 ⇒ payload 实测 4096（向后兼容：默认值不动）。"""
        monkeypatch.setenv("PROBE_KEY", "k")
        config = self._merged(tmp_path, "")
        llm = LLM.from_merged_config(config, "probe")
        capture = _PostCapture(ANTHROPIC_TEXT_BODY)
        with patch.object(llm_mod.httpx, "AsyncClient", lambda **kw: capture):
            await llm.chat([{"role": "user", "content": "hi"}])
        assert capture.payloads[0]["max_tokens"] == 4096

    @pytest.mark.asyncio
    async def test_profile_setting_8192_flows_into_payload(self, tmp_path, monkeypatch):
        """profile 设 ``max_tokens: 8192`` ⇒ payload 实测 8192（验收 3）。"""
        monkeypatch.setenv("PROBE_KEY", "k")
        config = self._merged(tmp_path, "  max_tokens: 8192\n")
        assert config["model"]["max_tokens"] == 8192
        llm = LLM.from_merged_config(config, "probe")
        assert llm.max_tokens == 8192
        capture = _PostCapture(ANTHROPIC_TEXT_BODY)
        with patch.object(llm_mod.httpx, "AsyncClient", lambda **kw: capture):
            await llm.chat([{"role": "user", "content": "hi"}])
        assert capture.payloads[0]["max_tokens"] == 8192

    @pytest.mark.asyncio
    async def test_openai_style_payload_also_parameterised(self, tmp_path, monkeypatch):
        """两套 API 形态都从配置取（不是只改了 Anthropic 那条路）。"""
        monkeypatch.setenv("PROBE_KEY", "k")
        config = self._merged(tmp_path, "  max_tokens: 8192\n")
        config["model"]["provider"] = "doubao"
        config.setdefault("providers", {})["doubao"] = {
            "type": "openai_chat",
            "base_url": "http://localhost",
            "api_key_env": "PROBE_KEY",
        }
        llm = LLM.from_merged_config(config, "probe")
        capture = _PostCapture(OPENAI_TRUNCATED_BODY)
        with patch.object(llm_mod.httpx, "AsyncClient", lambda **kw: capture):
            await llm.chat([{"role": "user", "content": "hi"}])
        assert capture.payloads[0]["max_tokens"] == 8192

    def test_invalid_values_fall_back(self):
        """非法值（0 / 负数 / 非数字）一律回退 —— 输出预算不允许是 0。"""
        assert LLM("m", "http://x", "k", "anthropic", 0).max_tokens == DEFAULT_MAX_TOKENS
        assert LLM("m", "http://x", "k", "anthropic", -5).max_tokens == DEFAULT_MAX_TOKENS
        # 字符串是**故意**喂进去的（配置来自 YAML，可能不是 int）
        bogus = LLM("m", "http://x", "k", "anthropic", "abc")  # type: ignore[arg-type]
        numeric = LLM("m", "http://x", "k", "anthropic", "8192")  # type: ignore[arg-type]
        assert bogus.max_tokens == DEFAULT_MAX_TOKENS
        assert numeric.max_tokens == 8192


# ══════════════════════════════════════════════════════════════════════
# D3 · 截断分流 + 续写
# ══════════════════════════════════════════════════════════════════════

class TestTruncationSplit:
    """判据 = ``finish_reason``，不是「content 为空」。"""

    @pytest.mark.asyncio
    async def test_truncated_turn_is_continued_and_not_judged_empty(self, capsys):
        """验收 1（回归样本）：out=4096 + content_len=0 ⇒ 判为预算耗尽并续写。

        新日志必须显示 ``finish=length`` + ``reasoning_len>0``，且**不再出现**
        ``exit=empty_content``（这一轮最终给出了结论）。
        """
        config = {"model": "test-model", "base_url": "http://localhost", "max_turns": 4}
        responses = [
            truncated_response(),
            text_response("结论：输出预算被思考吃满，不是模型返回为空"),
        ]
        result, llm = await _run(config, responses)
        out = capsys.readouterr().out

        assert result == "结论：输出预算被思考吃满，不是模型返回为空"
        assert len(llm.snapshots) == 2, "应触发一次续写（多一次调用）"
        # 判据先行：一眼可判「输出预算耗尽」
        assert "finish=length" in out
        assert "reasoning_len=3812" in out
        assert "out_tokens=4096" in out
        assert "in_tokens=1089" in out
        # 正向对照（验收 2）：既有字段的形态**逐字保留**（新字段是插入，不是改写）
        assert "[loop] turn 1: content_len=0, tool_calls=0," in out
        assert ", latency=" in out
        assert "✂️ output budget exhausted at turn 1" in out
        assert "continuation 1/1" in out
        # 续写指令进上下文，且是框架注入（带来源前缀，不是冒充用户输入）
        injected = _framework_texts_in(llm.snapshots[-1])
        assert length_continuation_text() in injected
        # 判据归位：这一轮不再是「空返回」
        assert last_exit_reason() == EXIT_COMPLETED
        assert "exit=empty_content" not in out

    @pytest.mark.asyncio
    async def test_truncation_does_not_blind_retry(self, capsys):
        """原样重试对「预算吃满」必然再犯 ⇒ 续写用尽后**直接判空**，不再盲重试。"""
        config = {"model": "test-model", "base_url": "http://localhost", "max_turns": 6}
        responses = [truncated_response(), truncated_response()]
        result, llm = await _run(config, responses)
        out = capsys.readouterr().out

        assert result == ""
        assert len(llm.snapshots) == 2, "上限 1 ⇒ 一共 2 次调用（原始 + 1 次续写）"
        assert "🔁 empty response" not in out, "截断型不得走盲重试"
        assert "exit=empty_content at turn 2" in out
        assert "output budget exhausted (finish=length)" in out
        assert last_exit_reason() == EXIT_EMPTY_CONTENT

    @pytest.mark.asyncio
    async def test_continuation_cap_zero_disables_continuation(self, capsys):
        """``length_continuation_max: 0`` ⇒ 截断即判空（可配置开关）。"""
        config = {
            "model": "test-model",
            "base_url": "http://localhost",
            "max_turns": 4,
            "runtime": {"length_continuation_max": 0},
        }
        result, llm = await _run(config, [truncated_response()])
        out = capsys.readouterr().out

        assert result == ""
        assert len(llm.snapshots) == 1
        assert "✂️" not in out
        assert last_exit_reason() == EXIT_EMPTY_CONTENT

    @pytest.mark.asyncio
    async def test_genuine_empty_keeps_single_blind_retry(self, capsys):
        """真·空（无 finish 信息）⇒ 保留原有的一次性原样重试（零回归）。"""
        config = {"model": "test-model", "base_url": "http://localhost", "max_turns": 6}
        responses = [empty_response(), empty_response()]
        result, llm = await _run(config, responses)
        out = capsys.readouterr().out

        assert result == ""
        assert len(llm.snapshots) == 2, "真·空仍然只重试一次"
        assert "🔁 empty response at turn 1 — retrying once" in out
        assert "exit=empty_content at turn 2" in out
        assert "LLM returned empty text with no tool calls" in out
        assert last_exit_reason() == EXIT_EMPTY_CONTENT
        assert _framework_texts_in(llm.snapshots[-1]) == [], "真·空不得注入续写指令"

    def test_resolve_continuation_cap_precedence(self):
        """三层取值：runtime > 顶层 > 内置默认；非法 / ≤0 收敛为 0。"""
        assert resolve_length_continuation_max({}) == 1
        assert resolve_length_continuation_max({"length_continuation_max": 3}) == 3
        assert resolve_length_continuation_max(
            {"runtime": {"length_continuation_max": 2}, "length_continuation_max": 9}
        ) == 2
        assert resolve_length_continuation_max(
            {"runtime": {"length_continuation_max": 0}}
        ) == 0
        assert resolve_length_continuation_max(
            {"runtime": {"length_continuation_max": -3}}
        ) == 0
        assert resolve_length_continuation_max(
            {"runtime": {"length_continuation_max": "abc"}}
        ) == 1


# ══════════════════════════════════════════════════════════════════════
# D4 · 判据归位 + 用户可见解释句
# ══════════════════════════════════════════════════════════════════════

class TestExitReasonAndExplanation:
    """空返回**不得**再标成「正常收尾」，且必须有用户可见的解释句。"""

    @pytest.mark.asyncio
    async def test_empty_run_is_not_marked_completed(self):
        """判据归位：空返回出口 = ``EXIT_EMPTY_CONTENT``（不再是 completed）。"""
        config = {
            "model": "test-model",
            "base_url": "http://localhost",
            "max_turns": 4,
            "runtime": {"length_continuation_max": 0},
        }
        await _run(config, [truncated_response()])
        assert last_exit_reason() == EXIT_EMPTY_CONTENT
        assert last_exit_reason() != EXIT_COMPLETED

    @pytest.mark.asyncio
    async def test_normal_run_has_no_explanation_and_stays_completed(self):
        """正向对照：正常回合（out < 上限）逐字不变 —— 无解释句、出口 completed。"""
        config = {"model": "test-model", "base_url": "http://localhost", "max_turns": 4}
        result, llm = await _run(config, [text_response("普通回复")])
        assert result == "普通回复"
        assert len(llm.snapshots) == 1
        assert last_exit_reason() == EXIT_COMPLETED
        assert empty_response_explanation() == ""

    @pytest.mark.asyncio
    async def test_explanation_matches_cause(self, monkeypatch):
        """两种病因两种解释句；文案来自 locale（运行时单语言）。"""
        monkeypatch.setattr(loop_mod, "_locales", LocaleManager("zh"))

        config = {
            "model": "test-model",
            "base_url": "http://localhost",
            "max_turns": 4,
            "runtime": {"length_continuation_max": 0},
        }
        await _run(config, [truncated_response()])
        budget_note = empty_response_explanation()
        assert budget_note == LocaleManager("zh").t("loop.empty_budget_exhausted")
        assert _CJK_RE.search(budget_note), "zh 文案必须是中文"
        assert not budget_note.startswith(FRAMEWORK_INJECTION_PREFIX), (
            "用户可见解释句不得带框架来源前缀（那是给模型的标注）"
        )

        await _run(config, [empty_response(), empty_response()])
        genuine_note = empty_response_explanation()
        assert genuine_note == LocaleManager("zh").t("loop.empty_genuine")
        assert genuine_note != budget_note, "两种病因必须能区分"

    @pytest.mark.asyncio
    async def test_explanation_is_cleared_at_run_start(self, monkeypatch):
        """run 起点重置：上一轮的病因绝不解释这一轮（单 worker 串行的前提）。"""
        monkeypatch.setattr(loop_mod, "_locales", LocaleManager("zh"))
        config = {
            "model": "test-model",
            "base_url": "http://localhost",
            "max_turns": 4,
            "runtime": {"length_continuation_max": 0},
        }
        await _run(config, [truncated_response()])
        assert empty_response_explanation() != ""

        await _run(config, [text_response("这一轮正常")])
        assert empty_response_explanation() == ""

    def test_explanation_texts_are_user_facing(self):
        """解释句本身：非空、非 ``(empty)``、两种语言都不得混排。"""
        for lang in ("en", "zh"):
            lm = LocaleManager(lang)
            for key in ("loop.empty_budget_exhausted", "loop.empty_genuine"):
                text = lm.t(key)
                assert text.strip()
                assert "(empty)" not in text
                assert not text.startswith(FRAMEWORK_INJECTION_PREFIX)
            if lang == "en":
                # 英文文案里不得混进中文（防两种语言粘贴串行）
                assert not _CJK_RE.search(lm.t("loop.empty_budget_exhausted"))
                assert not _CJK_RE.search(lm.t("loop.empty_genuine"))
            else:
                # 中文文案必须是中文（防漏译 —— 英文兜底会让 zh 用户看不懂）
                assert _CJK_RE.search(lm.t("loop.empty_budget_exhausted"))
                assert _CJK_RE.search(lm.t("loop.empty_genuine"))

    def test_continuation_text_is_framework_labelled(self):
        """续写指令是**模型侧**文案：带来源前缀，两种语言下都一样。"""
        for lang in ("en", "zh"):
            text = LocaleManager(lang).t("loop.length_continuation")
            assert text.startswith(FRAMEWORK_INJECTION_PREFIX)


# ══════════════════════════════════════════════════════════════════════
# 消费方（投递层）：空返回交付解释句，而不是**空白**
# ══════════════════════════════════════════════════════════════════════

class _RecordingAdapter(PlatformAdapter):
    """最小适配器：记录发出去的每一条文本。"""

    def __init__(self):
        self.sent: list[str] = []

    async def verify_request(self, raw):
        return True

    async def extract_message(self, raw):
        return InboundMessage(
            platform="feishu",
            message_id="msg_001",
            user_id="ou_user1",
            chat_id="oc_chat1",
            chat_type="dm",
            content="hello",
        )

    async def extract_user(self, raw):
        return PlatformUser(user_id="ou_user1", platform="feishu")

    async def send_message(self, target, content, msg_type="text"):
        self.sent.append(content)
        return SendResult(success=True, message_id="msg_out")

    async def send_reaction(self, message_id, emoji):
        return SendResult(success=False, error="no reactions")

    def platform_name(self):
        return "feishu"


class TestDeliveryOfEmptyExplanation:
    """网关投递层据此产出用户可见解释句（设计 §D4 消费方）。"""

    @pytest.mark.asyncio
    async def test_empty_run_delivers_explanation_not_silence(
        self, tmp_path, monkeypatch
    ):
        """端到端：真实 loop + 桩 LLM ⇒ 空返回 ⇒ 用户收到解释句（不是空白）。"""
        adapter = _RecordingAdapter()
        router = AgentRouter(
            mode="shared",
            db_path=str(tmp_path / "router.db"),
            profile_names=["probe"],
            default_profile="probe",
        )
        config = {
            "model": {"default": "test-model"},
            "runtime": {"length_continuation_max": 0},
            "max_turns": 3,
        }

        async def fake_agent(user_message, cfg, **kwargs):
            # 照 test_gateway_core.py 的既有形态：**不转发** kwargs —— 无组装上下文
            # 时其中 ``ctx`` 是 ``_FallbackContext``（没有 ``.messages``），而真实
            # loop 只认组装好的上下文。本用例要验的是「真实 loop 跑出空返回后，
            # 投递层交付解释句」，不是上下文组装。
            return await agent_loop(user_message, cfg, registry=ToolRegistry())

        core = GatewayCore(
            adapter=adapter,
            router=router,
            delivery=DeliveryEngine(),
            session_manager=SessionManager(),
            context_assembler=ContextAssembler(),
            agent_fn=fake_agent,
            profile_config_loader=lambda pid: config,
        )

        llm = _CapturingLLM([truncated_response()])
        with patch("shepherd.core.loop.LLM") as llm_cls:
            llm_cls.from_merged_config.return_value = llm.mock
            results = await core.process({"event": {"message": {"message_id": "m1"}}})

        response = results[0]["response"]
        assert response, "空返回不得变成空白（用户会以为卡住了）"
        assert "(empty)" not in response
        assert not response.startswith("✅"), "警告句不得被打勾前缀"
        assert _CJK_RE.search(response) or _LATIN_WORD_RE.search(response)
        assert last_exit_reason() == EXIT_EMPTY_CONTENT
        assert adapter.sent and adapter.sent[-1].strip(), "必须真的投出去"

    @pytest.mark.asyncio
    async def test_normal_run_response_untouched(self, tmp_path):
        """正向对照：正常回复照旧投递（解释层是空操作）。"""
        adapter = _RecordingAdapter()
        router = AgentRouter(
            mode="shared",
            db_path=str(tmp_path / "router.db"),
            profile_names=["probe"],
            default_profile="probe",
        )

        async def fake_agent(user_message, cfg, **kwargs):
            return "正常回复"

        core = GatewayCore(
            adapter=adapter,
            router=router,
            delivery=DeliveryEngine(),
            session_manager=SessionManager(),
            context_assembler=ContextAssembler(),
            agent_fn=fake_agent,
            profile_config_loader=lambda pid: {"model": {"default": "t"}},
        )
        results = await core.process({"event": {"message": {"message_id": "m1"}}})
        assert results[0]["response"] == "✅ 正常回复"
