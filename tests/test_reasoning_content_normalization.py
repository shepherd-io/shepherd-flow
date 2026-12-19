"""reasoning / content 入口规范化与 provider 夹具（GitHub #256）。

设计：``docs/design/core-loop.md`` §⑦-bis「入口规范化」+
``docs/contracts/adapter-contract.md`` §7.2 ③「思考字段与通道分离」。

覆盖（acceptance criteria）：

  A. **provider 适配器通道分离**（四类响应夹具）：Anthropic Messages
     ``thinking`` / ``redacted_thinking`` 块、OpenAI Chat Completions
     ``reasoning_content`` / ``reasoning``、OpenAI Responses ``reasoning`` 项
     **都不进入** canonical ``content``；OpenAI 兼容网关把 reasoning 折叠进
     ``content`` 时由入口规范化（loop 层）拆分。
  B. **入口规范化（纯函数）**：known reasoning wrapper 成对块被剥离；代码块 /
     行内代码 / 标准 HTML（``<details><summary>``）不误判；伪工具调用当畸形
     处理 —— **绝不**剥掉它再把剩余内容当答案交付。
  C. **loop 三态**：可见正文 + wrapper ⇒ 剥 reasoning 留正文（不重试）；
     wrapper-only / 规范化后为空 / 伪工具调用 ⇒ 重试一次 → ``model_malformed_text_only``
     拒交付；``tool_calls > 0`` ⇒ assistant 历史只留规范化正文 + 计数。
  D. **多轮历史不污染**：规范化在写 assistant 历史之前完成 ⇒ 下一轮请求里
     不再出现原始 wrapper 文本。
  E. **可观测性**：每次 wrapper 事件记 ``provider`` / ``api_style`` / ``model`` /
     ``finish_reason`` / ``wrapper_kind`` / ``action`` 的计数 + audit 元数据；
     **不记**原始 wrapper 正文 / CoT。
"""

from __future__ import annotations

import copy
import json
import sqlite3
from unittest.mock import AsyncMock, patch

import pytest
from tool_fixtures import probe_tool

import shepherd.core.loop as loop_mod
from shepherd.core.llm import LLM
from shepherd.core.loop import (
    EXIT_COMPLETED,
    EXIT_EMPTY_CONTENT,
    STOP_MODEL_MALFORMED_TEXT_ONLY,
    STOP_MODEL_STOP,
    agent_loop_outcome,
    normalize_assistant_content,
    reset_wrapper_event_counts,
    set_locale,
    wrapper_event_counts,
)
from shepherd.security.audit import AuditLogger
from shepherd.tools.registry import ToolRegistry

# ══════════════════════════════════════════════════════════════════════
# 公共替身
# ══════════════════════════════════════════════════════════════════════

_TOOLS = ("read_file", "terminal", "echo")


class _CapturingLLM:
    """假 LLM：记录每轮 messages（深拷贝）与返回的响应。"""

    def __init__(self, responses: list[dict]) -> None:
        self._responses = responses
        self.calls: list[dict] = []
        self.mock = AsyncMock()
        self.mock.chat.side_effect = self._chat

    async def _chat(self, messages, tools=None, system=None):
        self.calls.append(
            {
                "messages": copy.deepcopy(messages),
                "tools": tools,
                "system": system,
            }
        )
        return self._responses[len(self.calls) - 1]


def _registry(audit: AuditLogger | None = None) -> ToolRegistry:
    registry = ToolRegistry()

    async def _noop(text: str = "") -> str:
        return f"ok: {text}"

    for name in _TOOLS:
        registry.register(probe_tool(name, _noop))
    if audit is not None:
        registry.set_audit_logger(audit)
        registry.set_session_id("sess-norm")
    return registry


def _text_response(text: str, *, provider: str = "openai_chat",
                   api_style: str = "openai_chat") -> dict:
    return {
        "content": text,
        "tool_calls": [],
        "usage": {"input_tokens": 4, "output_tokens": 6},
        "finish_reason": "stop",
        "reasoning_len": 0,
        "thinking_blocks": [],
        "provider": provider,
        "api_style": api_style,
    }


def _tool_turn_response(text: str) -> dict:
    return {
        "content": text,
        "tool_calls": [
            {"id": "t1", "name": "echo", "input": {"text": "1"}},
        ],
        "usage": {"input_tokens": 4, "output_tokens": 6},
        "finish_reason": "tool_calls",
        "reasoning_len": 0,
        "thinking_blocks": [],
        "provider": "openai_chat",
        "api_style": "openai_chat",
    }


_CFG = {
    "model": {"default": "test-model"},
    "base_url": "http://localhost",
    "max_turns": 4,
}


async def _run(responses: list[dict], *, audit: AuditLogger | None = None,
               config: dict | None = None):
    llm = _CapturingLLM(responses)
    cfg = dict(config or _CFG)
    registry = _registry(audit)
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        outcome = await agent_loop_outcome("go", cfg, registry=registry)
    return outcome, llm


@pytest.fixture(autouse=True)
def _clean_state():
    set_locale("zh")
    reset_wrapper_event_counts()
    yield
    reset_wrapper_event_counts()
    set_locale("en")


def _decision_rows(audit_db: str) -> list[dict]:
    conn = sqlite3.connect(audit_db)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT decision_type, summary, context_snapshot, model_name "
        "FROM decision_audit ORDER BY id ASC"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ══════════════════════════════════════════════════════════════════════
# A · provider 适配器：通道分离 + 响应夹具
# ══════════════════════════════════════════════════════════════════════


ANTHROPIC_MIXED = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "content": [
        {"type": "thinking", "thinking": "internal plan text", "signature": "sig"},
        {"type": "redacted_thinking", "data": "ENCRYPTED"},
        {"type": "text", "text": "Visible answer."},
        {
            "type": "tool_use",
            "id": "tu_1",
            "name": "echo",
            "input": {"text": "1"},
        },
    ],
    "stop_reason": "tool_use",
    "usage": {"input_tokens": 10, "output_tokens": 20},
}

CHAT_MIXED = {
    "choices": [
        {
            "message": {
                "role": "assistant",
                "content": "Visible final.",
                "reasoning_content": "hidden chain of thought",
            },
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 3, "completion_tokens": 4},
}

RESPONSES_MIXED = {
    "id": "resp_1",
    "status": "completed",
    "output": [
        {
            "type": "reasoning",
            "id": "rs_1",
            "summary": [{"type": "summary_text", "text": "hidden reasoning"}],
        },
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Visible final."}],
        },
    ],
    "usage": {"input_tokens": 3, "output_tokens": 4},
}


async def _adapter_result(client: LLM, payload: dict, messages=None) -> dict:
    async def _fake_post(url, body):
        return payload

    client._post = _fake_post  # type: ignore[assignment]
    return await client.chat(messages or [{"role": "user", "content": "hi"}])


class TestProviderAdapterChannelSeparation:
    @pytest.mark.asyncio
    async def test_anthropic_thinking_blocks_never_enter_content(self):
        client = LLM("claude-x", "https://api.example.invalid", "k",
                     "anthropic", 1024)
        result = await _adapter_result(client, ANTHROPIC_MIXED)

        assert result["content"] == "Visible answer."
        assert "internal plan text" not in result["content"]
        assert "ENCRYPTED" not in result["content"]
        # 思考块走独立通道（含 signature / redacted payload 原样保留）
        assert result["thinking_blocks"] == ANTHROPIC_MIXED["content"][:2]
        assert result["reasoning_len"] == len("internal plan text") + len("ENCRYPTED")
        assert result["tool_calls"] == [
            {"id": "tu_1", "name": "echo", "input": {"text": "1"}}
        ]
        assert result["provider"] == "anthropic"
        assert result["api_style"] == "anthropic"

    @pytest.mark.asyncio
    async def test_anthropic_thinking_only_yields_empty_content(self):
        """provider 只给了 thinking 块 ⇒ content 为空串（不是 thinking 文本）。"""
        payload = {
            "content": [
                {"type": "thinking", "thinking": "only reasoning", "signature": "s"},
            ],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 2},
        }
        client = LLM("claude-x", "https://api.example.invalid", "k",
                     "anthropic", 1024)
        result = await _adapter_result(client, payload)

        assert result["content"] == ""
        assert result["reasoning_len"] == len("only reasoning")
        assert result["thinking_blocks"] == payload["content"]

    @pytest.mark.asyncio
    async def test_openai_chat_reasoning_content_never_enters_content(self):
        client = LLM("deepseek-flash", "https://api.example.invalid/v1", "k",
                     "openai_chat", 1024)
        result = await _adapter_result(client, CHAT_MIXED)

        assert result["content"] == "Visible final."
        assert "hidden chain of thought" not in result["content"]
        assert result["reasoning_len"] == len("hidden chain of thought")
        # DeepSeek V4.1 保留 thinking 块供 reasoning_content 回传
        assert result["thinking_blocks"] == [
            {"type": "thinking", "thinking": "hidden chain of thought"}
        ]
        assert result["provider"] == "openai_chat"
        assert result["api_style"] == "openai_chat"

    @pytest.mark.asyncio
    async def test_openai_chat_reasoning_field_alias_never_enters_content(self):
        """部分网关把 reasoning 字段叫 ``reasoning``（不是 reasoning_content）。"""
        payload = {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "Visible final.",
                        "reasoning": "alias reasoning field",
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
        client = LLM("gpt-4o-mini", "https://api.example.invalid/v1", "k",
                     "openai_chat", 1024)
        result = await _adapter_result(client, payload)

        assert result["content"] == "Visible final."
        assert "alias reasoning field" not in result["content"]
        assert result["reasoning_len"] == len("alias reasoning field")
        # 非 DeepSeek V4.1：不回传 thinking 块（旧行为），但长度仍可观测
        assert result["thinking_blocks"] == []

    @pytest.mark.asyncio
    async def test_openai_responses_reasoning_items_never_enter_content(self):
        client = LLM("gpt-6.3-astra", "https://api.openai.com/v1", "k",
                     "openai_responses", 1024)
        result = await _adapter_result(client, RESPONSES_MIXED)

        assert result["content"] == "Visible final."
        assert "hidden reasoning" not in result["content"]
        assert result["thinking_blocks"] == [RESPONSES_MIXED["output"][0]]
        assert result["reasoning_len"] == len("hidden reasoning")
        assert result["provider"] == "openai_responses"
        assert result["api_style"] == "openai_responses"

    @pytest.mark.asyncio
    async def test_openai_compatible_gateway_folding_reasoning_into_content(self):
        """网关把 reasoning 折叠进 content ⇒ 适配器原样透出，入口规范化拆开。

        这类响应不是协议字段差异，适配器无法仅靠字段分离识别 —— 必须由
        loop 层入口规范化（形状判据）兜底。
        """
        folded = (
            "<thinking>I should read the file, patch it and rerun the "
            "focused tests.</thinking>\n"
            "Visible final."
        )
        payload = {
            "choices": [
                {
                    "message": {"role": "assistant", "content": folded},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 2, "completion_tokens": 2},
        }
        client = LLM("local-gateway", "http://127.0.0.1:9999/v1", "k",
                     "openai_chat", 1024)
        result = await _adapter_result(client, payload)
        # 适配器层如实给出网关折叠后的内容……
        assert result["content"] == folded
        assert result["reasoning_len"] == 0
        # ……入口规范化把 reasoning 拆出去，只留可见正文。
        normalized = normalize_assistant_content(result["content"], _TOOLS)
        assert normalized.visible == "Visible final."
        assert normalized.wrapper_kinds == ("reasoning_wrapper:<thinking>",)
        assert normalized.malformed_kind == ""

    @pytest.mark.asyncio
    async def test_gateway_folded_reasoning_is_stripped_end_to_end(self):
        """端到端：真适配器 + 真 loop ⇒ 折叠进 content 的 reasoning 不交付。"""
        folded = (
            "<thinking>internal plan for the gateway reply</thinking>\n"
            "Visible final."
        )
        payload = {
            "choices": [
                {
                    "message": {"role": "assistant", "content": folded},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 2, "completion_tokens": 2},
        }
        client = LLM("local-gateway", "http://127.0.0.1:9999/v1", "k",
                     "openai_chat", 1024)

        async def _fake_post(url, body):
            return payload

        client._post = _fake_post  # type: ignore[assignment]

        with patch("shepherd.core.loop.LLM") as llm_cls:
            llm_cls.from_merged_config.return_value = client
            outcome = await agent_loop_outcome("go", dict(_CFG), registry=_registry())

        assert outcome.exit_reason == EXIT_COMPLETED
        assert outcome.text == "Visible final."
        assert "internal plan for the gateway reply" not in outcome.text
        counts = wrapper_event_counts()
        assert counts == {
            "openai_chat|reasoning_wrapper:<thinking>|stripped|text": 1
        }


# ══════════════════════════════════════════════════════════════════════
# B · 入口规范化（纯函数）
# ══════════════════════════════════════════════════════════════════════


class TestNormalizeAssistantContent:
    def test_visible_answer_plus_reasoning_wrapper_is_stripped(self):
        text = (
            "<thinking>Let me check the diff first.</thinking>\n"
            "已修复并验证通过。"
        )
        norm = normalize_assistant_content(text, _TOOLS)

        assert norm.visible == "已修复并验证通过。"
        assert norm.wrapper_kinds == ("reasoning_wrapper:<thinking>",)
        assert norm.malformed_kind == ""

    def test_wrapper_only_is_malformed(self):
        norm = normalize_assistant_content(
            "<thinking>only reasoning, no answer</thinking>", _TOOLS
        )
        assert norm.visible == ""
        assert norm.malformed_kind == "reasoning_wrapper:<thinking>"
        assert norm.wrapper_kinds == ("reasoning_wrapper:<thinking>",)

    def test_multiple_wrapper_blocks_and_visible_text(self):
        text = (
            "<think>first</think>\n"
            "<reasoning>second</reasoning>\n"
            "结论：全部通过。"
        )
        norm = normalize_assistant_content(text, _TOOLS)

        assert norm.visible == "结论：全部通过。"
        assert norm.wrapper_kinds == (
            "reasoning_wrapper:<think>",
            "reasoning_wrapper:<reasoning>",
        )
        assert norm.malformed_kind == ""

    def test_pseudo_tool_call_blocks_delivery_of_remainder(self):
        """伪工具调用当畸形 —— 绝不能剥掉它再把剩余内容当答案交付。"""
        text = (
            "已处理完毕，下面只是确认。\n"
            "<read_file>\n<path>/srv/app/x.json</path>\n</read_file>"
        )
        norm = normalize_assistant_content(text, _TOOLS)

        assert norm.visible == ""
        assert norm.malformed_kind == "pseudo_tool_call:<read_file>"

    def test_thinking_plus_pseudo_tool_call_is_malformed_not_stripped(self):
        """#191 形态 1：剥掉 thinking 后剩下伪调用 ⇒ 仍畸形（不交付残余）。"""
        text = (
            "<thinking>Deploy done and diff clean.</thinking>\n"
            "<read_file\">\n<path>/srv/app/x.json</path>\n</read_file>"
        )
        norm = normalize_assistant_content(text, _TOOLS)

        assert norm.visible == ""
        assert norm.malformed_kind.startswith("pseudo_tool_call:")

    def test_code_fence_examples_are_untouched(self):
        text = (
            "模型可能返回下面的畸形形态：\n\n"
            "```\n"
            "<thinking>…</thinking>\n"
            "<terminal command>\nls -la\n</terminal>\n"
            "```\n\n"
            "入口规范化会把 reasoning 剥掉。"
        )
        norm = normalize_assistant_content(text, _TOOLS)

        assert norm.visible == text, "代码块里的标签是示例，不得改写原文"
        assert norm.wrapper_kinds == ()
        assert norm.malformed_kind == ""

    def test_inline_code_mentions_are_untouched(self):
        text = "守卫会拦截 `<thinking>` 与 `<terminal command>` 这类标签。"
        norm = normalize_assistant_content(text, _TOOLS)

        assert norm.visible == text
        assert norm.wrapper_kinds == ()
        assert norm.malformed_kind == ""

    def test_standard_html_details_is_untouched(self):
        text = (
            "<details>\n"
            "<summary>详细结论</summary>\n"
            "本次改动覆盖了入口规范化与回归测试，定向用例全部通过。\n"
            "</details>"
        )
        norm = normalize_assistant_content(text, _TOOLS)

        assert norm.visible == text
        assert norm.wrapper_kinds == ()
        assert norm.malformed_kind == ""

    def test_compaction_summary_wrapper_still_malformed(self):
        """#253 压缩摘要整段包装：行为不变（畸形，不交付）。"""
        text = (
            "<analysis>\nThe user asked for a recap.\n</analysis>\n"
            "<summary>\n1. Primary Request and Intent\n</summary>"
        )
        norm = normalize_assistant_content(text, _TOOLS)

        assert norm.visible == ""
        assert norm.malformed_kind == "reasoning_wrapper:<analysis>"

    def test_unknown_whole_reply_wrapper_still_malformed(self):
        """#253 非标准包装名整段成段文本：仍是畸形（结构判据，不是白名单）。"""
        text = (
            "<scratchpad>\n"
            "I still need to read the config, patch it and rerun the tests.\n"
            "</scratchpad>"
        )
        norm = normalize_assistant_content(text, _TOOLS)

        assert norm.visible == ""
        assert norm.malformed_kind == "xml_wrapper:<scratchpad>"

    def test_unpaired_wrapper_mention_still_malformed(self):
        """未配对的 wrapper 提及不剥（剥不了）；仍按 #254 判畸形。"""
        norm = normalize_assistant_content("<thinking>truncated without close", _TOOLS)
        assert norm.visible == ""
        assert norm.malformed_kind == "reasoning_wrapper:<thinking>"

    def test_plain_answer_is_byte_identical(self):
        text = "普通回复：全部通过。"
        norm = normalize_assistant_content(text, _TOOLS)
        assert norm.visible == text
        assert norm.wrapper_kinds == ()
        assert norm.malformed_kind == ""

    def test_empty_content(self):
        norm = normalize_assistant_content("", _TOOLS)
        assert norm == loop_mod.NormalizedContent()


# ══════════════════════════════════════════════════════════════════════
# C · loop 三态
# ══════════════════════════════════════════════════════════════════════


_MIXED_FINAL = (
    "<thinking>Let me verify the config was written before replying.</thinking>\n"
    "结论：配置已更新并验证通过。"
)


class TestLoopThreeStates:
    @pytest.mark.asyncio
    async def test_visible_plus_wrapper_is_stripped_without_retry(self, capsys):
        outcome, llm = await _run([_text_response(_MIXED_FINAL)])
        out = capsys.readouterr().out

        assert len(llm.calls) == 1, "剥 reasoning 留正文 ⇒ 不重试"
        assert outcome.exit_reason == EXIT_COMPLETED
        assert outcome.stop_reason == STOP_MODEL_STOP
        assert outcome.text == "结论：配置已更新并验证通过。"
        assert "Let me verify" not in outcome.text
        assert "wrapper=reasoning_wrapper:<thinking>" in out
        assert "action=stripped" in out

        counts = wrapper_event_counts()
        assert sum(v for k, v in counts.items() if "|stripped|text" in k) == 1

    @pytest.mark.asyncio
    async def test_wrapper_only_retries_once_then_succeeds(self, capsys):
        only = "<thinking>I still need to read the file and rerun tests.</thinking>"
        outcome, llm = await _run(
            [_text_response(only), _text_response("最终答复：已全部完成。")]
        )
        out = capsys.readouterr().out

        assert len(llm.calls) == 2, "wrapper-only ⇒ 带 steer 重试一次"
        assert outcome.exit_reason == EXIT_COMPLETED
        assert outcome.text == "最终答复：已全部完成。"
        assert "retrying once" in out
        # 重试请求里不得出现原始 wrapper（in-context 范例会诱发同样输出）
        history = json.dumps(llm.calls[1]["messages"], ensure_ascii=False)
        assert "I still need to read the file" not in history
        assert "<thinking>" not in history
        steer = llm.calls[1]["messages"][-1]["content"][0]["text"]
        assert steer.startswith(loop_mod.FRAMEWORK_INJECTION_PREFIX)

    @pytest.mark.asyncio
    async def test_wrapper_only_twice_is_withheld(self, capsys):
        only = "<thinking>no visible answer at all</thinking>"
        outcome, llm = await _run([_text_response(only), _text_response(only)])
        out = capsys.readouterr().out

        assert len(llm.calls) == 2, "只重试一次"
        assert outcome.exit_reason == EXIT_EMPTY_CONTENT
        assert outcome.stop_reason == STOP_MODEL_MALFORMED_TEXT_ONLY
        assert outcome.text == ""
        assert "raw text withheld" in out

        counts = wrapper_event_counts()
        assert sum(v for k, v in counts.items() if "|retried|text" in k) == 1
        assert sum(v for k, v in counts.items() if "|withheld|text" in k) == 1

    @pytest.mark.asyncio
    async def test_pseudo_tool_call_with_visible_text_is_never_delivered(self):
        text = (
            "已完成，另外调用一下工具确认。\n"
            "<terminal command>\nls -la\n</terminal>"
        )
        outcome, llm = await _run([_text_response(text), _text_response(text)])

        assert len(llm.calls) == 2
        assert outcome.exit_reason == EXIT_EMPTY_CONTENT
        assert outcome.stop_reason == STOP_MODEL_MALFORMED_TEXT_ONLY
        assert outcome.text == ""
        assert "已完成" not in outcome.text, "剩余内容绝不能当答案交付"
        assert "<terminal" not in outcome.text

    @pytest.mark.asyncio
    async def test_pseudo_tool_call_retry_recovers(self):
        bad = "先说明一下。\n<read_file>\n<path>/srv/x.json</path>\n</read_file>"
        outcome, llm = await _run(
            [_text_response(bad), _text_response("正常答复。")]
        )
        assert len(llm.calls) == 2
        assert outcome.exit_reason == EXIT_COMPLETED
        assert outcome.text == "正常答复。"

    @pytest.mark.asyncio
    async def test_tool_call_turn_keeps_only_normalized_content(self, capsys):
        """tool_calls > 0：assistant 历史只留可见正文 + 记录 wrapper 出现。"""
        turn1 = _tool_turn_response(
            "<thinking>I will call echo with text=1.</thinking>\n"
            "先执行一次 echo。"
        )
        outcome, llm = await _run([turn1, _text_response("完成。")])
        out = capsys.readouterr().out

        assert outcome.exit_reason == EXIT_COMPLETED
        assert outcome.text == "完成。"
        # 第二轮请求的 assistant 历史：有可见正文、没有 wrapper / CoT
        assistant_msgs = [
            m for m in llm.calls[1]["messages"] if m.get("role") == "assistant"
        ]
        assert assistant_msgs, "第一轮 assistant 消息必须回传"
        blob = json.dumps(assistant_msgs, ensure_ascii=False)
        assert "先执行一次 echo。" in blob
        assert "I will call echo" not in blob
        assert "<thinking>" not in blob
        # 不静默丢弃：计数 + 日志 + audit 元数据
        counts = wrapper_event_counts()
        assert sum(v for k, v in counts.items() if "|stripped|tool_turn" in k) == 1
        assert "turn=tool" in out
        assert "wrapper=reasoning_wrapper:<thinking>" in out

    @pytest.mark.asyncio
    async def test_tool_call_turn_normal_answer_is_not_counted(self):
        outcome, _llm = await _run(
            [_tool_turn_response("直接执行。"), _text_response("完成。")]
        )
        assert outcome.exit_reason == EXIT_COMPLETED
        assert wrapper_event_counts() == {}, "无 wrapper 不应虚报事件"

    @pytest.mark.asyncio
    async def test_code_fence_answer_is_delivered_verbatim(self):
        text = (
            "问题原因：模型把伪调用写进正文。\n\n"
            "```\n<thinking>x</thinking>\n<terminal command>ls</terminal>\n```\n\n"
            "修复见入口规范化。"
        )
        outcome, llm = await _run([_text_response(text)])

        assert len(llm.calls) == 1
        assert outcome.exit_reason == EXIT_COMPLETED
        assert outcome.text == text
        assert wrapper_event_counts() == {}

    @pytest.mark.asyncio
    async def test_standard_html_details_is_delivered_verbatim(self):
        text = (
            "<details>\n<summary>详细结论</summary>\n"
            "本次改动覆盖了入口规范化与回归测试，定向用例全部通过。\n"
            "</details>"
        )
        outcome, llm = await _run([_text_response(text)])

        assert len(llm.calls) == 1
        assert outcome.exit_reason == EXIT_COMPLETED
        assert outcome.text == text
        assert wrapper_event_counts() == {}

    @pytest.mark.asyncio
    async def test_closeout_wrapper_only_is_withheld_without_retry(self):
        cfg = {**_CFG, "max_turns": 2}
        only = "<thinking>no visible answer on the closeout turn</thinking>"
        outcome, llm = await _run(
            [_tool_turn_response(""), _text_response(only)], config=cfg
        )

        assert len(llm.calls) == 2
        assert llm.calls[1]["tools"] is None, "第二拍是收尾轮（省略 tools）"
        assert outcome.exit_reason == EXIT_EMPTY_CONTENT
        assert outcome.stop_reason == STOP_MODEL_MALFORMED_TEXT_ONLY
        assert outcome.text == ""

    @pytest.mark.asyncio
    async def test_multi_turn_history_not_contaminated_by_wrapper(self):
        """多轮：第一轮混合内容（无 tool_calls 不可能多轮）⇒ 用 tool turn 验污染。"""
        turn1 = _tool_turn_response(
            "<thinking>SECRET_COT_MARKER for turn one</thinking>\n"
            "现在检查文件。"
        )
        outcome, llm = await _run([turn1, _text_response("结论。")])

        assert outcome.exit_reason == EXIT_COMPLETED
        assert "SECRET_COT_MARKER" not in json.dumps(
            llm.calls[1]["messages"], ensure_ascii=False
        )
        # 第三轮再跑一次（模拟下一轮）：历史里仍然没有 wrapper
        assert "SECRET_COT_MARKER" not in json.dumps(
            llm.calls[-1]["messages"], ensure_ascii=False
        )


# ══════════════════════════════════════════════════════════════════════
# E · 可观测性：元数据齐全 + 绝不记正文 / CoT
# ══════════════════════════════════════════════════════════════════════


class TestObservability:
    @pytest.mark.asyncio
    async def test_stripped_event_records_metadata_not_body(self, tmp_path, capsys):
        audit_db = str(tmp_path / "audit.db")
        audit = AuditLogger(audit_db)
        outcome, _ = await _run([_text_response(_MIXED_FINAL)], audit=audit)
        out = capsys.readouterr().out

        assert outcome.text == "结论：配置已更新并验证通过。"
        rows = [
            r for r in _decision_rows(audit_db)
            if r["decision_type"] == "malformed_text_normalized"
        ]
        assert len(rows) == 1
        meta = json.loads(rows[0]["context_snapshot"])
        assert meta["provider"] == "openai_chat"
        assert meta["api_style"] == "openai_chat"
        assert meta["model"] == "test-model"
        assert meta["finish_reason"] == "stop"
        assert meta["wrapper_kind"] == "reasoning_wrapper:<thinking>"
        assert meta["action"] == "stripped"
        assert meta["content_len"] == len(_MIXED_FINAL)
        # 绝不记原始正文 / CoT
        assert "Let me verify" not in rows[0]["context_snapshot"]
        assert "Let me verify" not in rows[0]["summary"]
        assert "Let me verify" not in out

    @pytest.mark.asyncio
    async def test_retry_and_withheld_events_record_metadata_not_body(
        self, tmp_path
    ):
        audit_db = str(tmp_path / "audit.db")
        audit = AuditLogger(audit_db)
        only = "<thinking>SECRET_COT body that must never be logged</thinking>"
        outcome, _ = await _run([_text_response(only), _text_response(only)],
                                audit=audit)

        assert outcome.stop_reason == STOP_MODEL_MALFORMED_TEXT_ONLY
        rows = _decision_rows(audit_db)
        retry = [r for r in rows if r["decision_type"] == "malformed_text_retry"]
        rejected = [
            r for r in rows if r["decision_type"] == "malformed_text_rejected"
        ]
        assert len(retry) == 1 and len(rejected) == 1
        retry_meta = json.loads(retry[0]["context_snapshot"])
        rejected_meta = json.loads(rejected[0]["context_snapshot"])
        assert retry_meta["action"] == "retried"
        assert rejected_meta["action"] == "withheld"
        for meta in (retry_meta, rejected_meta):
            assert meta["provider"] == "openai_chat"
            assert meta["api_style"] == "openai_chat"
            assert meta["model"] == "test-model"
            assert meta["finish_reason"] == "stop"
            assert meta["wrapper_kind"] == "reasoning_wrapper:<thinking>"
            assert meta["content_len"] == len(only)
        for row in (retry[0], rejected[0]):
            assert "SECRET_COT" not in row["context_snapshot"]
            assert "SECRET_COT" not in row["summary"]

    @pytest.mark.asyncio
    async def test_tool_turn_event_records_metadata_not_body(self, tmp_path):
        audit_db = str(tmp_path / "audit.db")
        audit = AuditLogger(audit_db)
        turn1 = _tool_turn_response(
            "<thinking>SECRET_COT on tool turn</thinking>\n先执行。"
        )
        outcome, _ = await _run([turn1, _text_response("完成。")], audit=audit)

        assert outcome.exit_reason == EXIT_COMPLETED
        rows = [
            r for r in _decision_rows(audit_db)
            if r["decision_type"] == "malformed_text_tool_turn"
        ]
        assert len(rows) == 1
        meta = json.loads(rows[0]["context_snapshot"])
        assert meta["wrapper_kind"] == "reasoning_wrapper:<thinking>"
        assert meta["action"] == "stripped"
        assert meta["provider"] == "openai_chat"
        assert meta["api_style"] == "openai_chat"
        assert meta["model"] == "test-model"
        assert meta["finish_reason"] == "tool_calls"
        assert "SECRET_COT" not in rows[0]["context_snapshot"]
        assert "SECRET_COT" not in rows[0]["summary"]

    @pytest.mark.asyncio
    async def test_counts_key_includes_provider_kind_action(self):
        await _run([_text_response(_MIXED_FINAL)])
        counts = wrapper_event_counts()
        key = "openai_chat|reasoning_wrapper:<thinking>|stripped|text"
        assert counts == {key: 1}
