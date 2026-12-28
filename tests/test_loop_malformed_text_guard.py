"""畸形 text-only content 形状守卫（GitHub #191）。

设计：``docs/design/core-loop.md`` §十一「畸形 content 形状守卫」。

病象：模型把推理文本（``<thinking>…</thinking>``）或伪工具调用 XML
（``<read_file">…</read_file>`` / ``<terminal command>…</terminal>``）放进
``content``，同时 ``tool_calls=0`` / ``finish_reason=stop``。旧判据
「content 非空 + 无 tool_calls ⇒ exit=completed, stop=model_stop」是形状盲的：
网关把这段文本原样投递，而模型想做的操作一件都没执行。

验收点：
  A. 形状判据：两种真实形态都命中；code fence / 行内代码里的示例不误判；
     正常最终文本不误判。
  B. 出口：首次命中带 steer 重试一次（镜像 ``empty_retry_used``）；重试后仍
     畸形 ⇒ 不交付原始畸形文本，``stop_reason=model_malformed_text_only``，
     ``exit_reason`` 走既有 ``empty_content`` 语义；收尾轮命中不重试。
  C. 不破坏既有 empty-content retry / closeout 行为。
  D. 网关侧：用病因文案替代空白（不是原始畸形文本、不加 ✅）。
"""

from __future__ import annotations

import copy
import json

import pytest
from unittest.mock import AsyncMock, patch

import shepherd.core.loop as loop_mod
from shepherd.core.loop import (
    EXIT_COMPLETED,
    EXIT_EMPTY_CONTENT,
    STOP_MODEL_MALFORMED_TEXT_ONLY,
    STOP_MODEL_STOP,
    STOP_OTHER,
    agent_loop_outcome,
    empty_reply_text,
    malformed_text_only_kind,
    set_locale,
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
from tool_fixtures import probe_tool


# ══════════════════════════════════════════════════════════════════════
# 语料：issue #191 观测到的两种真实形态
# ══════════════════════════════════════════════════════════════════════

def _malformed_occurrence_one() -> dict:
    """形态 1：``<thinking>`` 包装 + ``<read_file">`` 伪工具调用（issue 正文）。"""
    return {
        "content": (
            "<thinking>Deploy done and diff clean. Now update dev config + "
            "drop-in, restart, verify.</thinking>\n"
            "<read_file\">\n"
            "<path>/srv/app/xl070-dev.json</path>\n"
            "</read_file>"
        ),
        "tool_calls": [],
        "usage": {"input_tokens": 10, "output_tokens": 20},
        "finish_reason": "stop",
    }


def _malformed_occurrence_two() -> dict:
    """形态 2：无 thinking 包装，只有 ``<terminal command>`` 伪调用（评论）。"""
    return {
        "content": (
            "<terminal command>\n"
            "set -a; . shared.env; echo done\n"
            "</terminal>"
        ),
        "tool_calls": [],
        "usage": {"input_tokens": 10, "output_tokens": 20},
        "finish_reason": "stop",
    }


def _compaction_summary_text() -> str:
    """#253 形态：模型生成的会话压缩摘要（``<analysis>`` + ``<summary>`` 成对块）。"""
    return (
        "<analysis>\n"
        "The user asked for a recap of the session. I reviewed the edited files\n"
        "and the focused test results, then condensed the decisions.\n"
        "</analysis>\n"
        "<summary>\n"
        "1. Primary Request and Intent\n"
        "   Fix the malformed text-only guard.\n"
        "2. Key Technical Concepts\n"
        "   Shape detection, retry, withhold.\n"
        "</summary>"
    )


def _dsml_pseudo_call_text() -> str:
    """#286 评论形态：DeepSeek DSML 伪工具调用（开标签被吃掉前缀，收尾仍带 DSML 标记）。

    原样复刻 issue 评论里被误交付的 466 字符正文（只截短 payload 细节）。
    """
    return (
        "<terminal>\n"
        "<command>GIT=\"/mnt/c/tools/git.exe\"; \"$GIT\" -C \"E:/AI/proj\" commit "
        "--amend --no-verify -F \"E:/AI/_tmp_commitmsg.txt\" | tail -3; echo '--- log'; "
        "\"$GIT\" log --oneline | head -3; echo '--- count'; \"$GIT\" rev-list --count HEAD"
        "</｜｜DSML｜｜ parameter>\n"
        "</｜｜DSML｜｜ invoke>\n"
        "</｜｜DSML｜｜ calls>"
    )


def _dsml_pseudo_call_response() -> dict:
    return {
        "content": _dsml_pseudo_call_text(),
        "tool_calls": [],
        "usage": {"input_tokens": 10, "output_tokens": 20},
        "finish_reason": "stop",
    }


def _anthropic_style_pseudo_call_text(tool: str = "terminal") -> str:
    """GitHub #513 形态：Anthropic 风格伪调用，工具名后紧跟冒号。

    ``<terminal: invoke name="terminal">``：``_TAG_RE`` 把 ``:`` 算进标签名，旧
    实现捕获到的是 ``terminal:``（带冒号）⇒ 不在已知工具名集合 ⇒ 三个形状判据
    全部跳过 ⇒ ``malformed_text_only_kind`` 返回 ``""``、原始 XML 被当最终答复。
    """
    return (
        f'<{tool}: invoke name="{tool}">\n'
        f'<parameter name="command">ls -la</parameter>\n'
        f'</{tool}: invoke>'
    )


def _compaction_summary_response() -> dict:
    return {
        "content": _compaction_summary_text(),
        "tool_calls": [],
        "usage": {"input_tokens": 10, "output_tokens": 20},
        "finish_reason": "stop",
    }


def _text_response(text: str) -> dict:
    return {
        "content": text,
        "tool_calls": [],
        "usage": {"input_tokens": 1, "output_tokens": 1},
        "finish_reason": "end_turn",
    }


def _empty_response() -> dict:
    return {
        "content": "",
        "tool_calls": [],
        "usage": {"input_tokens": 1, "output_tokens": 0},
        "finish_reason": "",
    }


def _tool_call_response(turn: int) -> dict:
    return {
        "content": "",
        "tool_calls": [
            {"id": f"t{turn}", "name": "echo", "input": {"text": f"{turn}"}},
        ],
        "usage": {"input_tokens": 10, "output_tokens": 3},
        "finish_reason": "tool_calls",
    }


# ══════════════════════════════════════════════════════════════════════
# A. 形状判据（纯函数）
# ══════════════════════════════════════════════════════════════════════

_TOOLS = ("read_file", "terminal", "echo")


class TestShapeDetector:
    def test_occurrence_one_thinking_wrapper_hits(self):
        kind = malformed_text_only_kind(_malformed_occurrence_one()["content"], _TOOLS)
        assert kind, "形态 1（<thinking> 包装 + <read_file\">）必须命中"
        assert "reasoning_wrapper" in kind

    def test_occurrence_two_pseudo_terminal_hits(self):
        kind = malformed_text_only_kind(_malformed_occurrence_two()["content"], _TOOLS)
        assert kind == "pseudo_tool_call:<terminal>", (
            "形态 2（<terminal command>…</terminal>，无 thinking 包装）必须命中"
        )

    def test_well_formed_pseudo_tool_call_hits(self):
        text = "<read_file>\n<path>/srv/app/x.json</path>\n</read_file>"
        assert malformed_text_only_kind(text, _TOOLS) == "pseudo_tool_call:<read_file>"

    def test_self_closing_pseudo_tool_call_hits(self):
        text = 'checking now <read_file path="/srv/app/x.json"/> done'
        assert malformed_text_only_kind(text, _TOOLS) == "pseudo_tool_call:<read_file>"

    def test_generic_pseudo_tag_at_line_start_hits(self):
        text = "<tool_call>\n{\"name\": \"read_file\"}\n</tool_call>"
        assert malformed_text_only_kind(text, _TOOLS) == "pseudo_tool_call:<tool_call>"

    def test_code_fence_examples_are_not_flagged(self):
        """正常答复里贴出的示例标签/伪调用（在代码块里）不得误判。"""
        text = (
            "模型会返回形如下面的畸形输出：\n\n"
            "```\n"
            "<thinking>…</thinking>\n"
            "<terminal command>\nls -la\n</terminal>\n"
            "</read_file>\n"
            "```\n\n"
            "守卫命中后带 steer 重试一次。"
        )
        assert malformed_text_only_kind(text, _TOOLS) == ""

    def test_tilde_fence_examples_are_not_flagged(self):
        text = "示例：\n~~~\n<thinking>x</thinking>\n~~~\n完毕。"
        assert malformed_text_only_kind(text, _TOOLS) == ""

    def test_inline_code_mentions_are_not_flagged(self):
        text = "守卫会拦截 `<thinking>` 与 `<terminal command>` 这类写在正文里的标签。"
        assert malformed_text_only_kind(text, _TOOLS) == ""

    def test_prose_mentioning_tool_names_is_not_flagged(self):
        text = "我用 read_file 读了配置，并用 terminal 跑了测试；结论：全部通过。"
        assert malformed_text_only_kind(text, _TOOLS) == ""

    def test_normal_final_text_is_not_flagged(self):
        for text in (
            "✅ 已完成：配置已更新，服务已重启，验证通过。",
            "Fixed the off-by-one in the pagination helper; all 42 tests pass.",
            "## 结论\n- 改动 3 个文件\n- 测试全绿",
        ):
            assert malformed_text_only_kind(text, _TOOLS) == "", text

    def test_unrelated_xml_markup_is_not_flagged(self):
        text = '<div class="note">hello</div>\n<span>ok</span>'
        assert malformed_text_only_kind(text, _TOOLS) == ""

    def test_tool_name_must_be_currently_available(self):
        """未知标签名（不在当前可用工具 / 常见伪标签里）不命中。"""
        text = "<deploy_to_prod>\n<env>dev</env>\n</deploy_to_prod>"
        assert malformed_text_only_kind(text, _TOOLS) == ""

    def test_empty_content_is_not_flagged(self):
        assert malformed_text_only_kind("", _TOOLS) == ""

    # ── #253：会话压缩摘要 / 结构包装形态 ──────────────────────────────────

    def test_compaction_summary_analysis_summary_wrapper_hits(self):
        """#253：``<analysis>…</analysis>\\n<summary>…</summary>`` 必须命中。"""
        kind = malformed_text_only_kind(_compaction_summary_text(), _TOOLS)
        assert kind == "reasoning_wrapper:<analysis>"

    def test_summary_only_wrapper_hits(self):
        text = (
            "<summary>\n"
            "1. Primary Request and Intent\n"
            "   Fix the malformed text-only guard.\n"
            "</summary>"
        )
        assert malformed_text_only_kind(text, _TOOLS) == "reasoning_wrapper:<summary>"

    def test_plan_and_reflection_wrappers_hit(self):
        for tag in ("plan", "reflection"):
            text = (
                f"<{tag}>\n"
                "Step 1: inspect the diff\n"
                "Step 2: patch the guard\n"
                f"</{tag}>"
            )
            assert malformed_text_only_kind(text, _TOOLS) == (
                f"reasoning_wrapper:<{tag}>"
            ), tag

    def test_generic_unknown_xml_wrapper_with_prose_hits(self):
        """换一个非标准包装名（整段成对块 + 成段文本）也要识别，不只认白名单。"""
        text = (
            "<scratchpad>\n"
            "I still need to read the configuration, patch the validator and\n"
            "re-run the focused tests before replying.\n"
            "</scratchpad>"
        )
        assert malformed_text_only_kind(text, _TOOLS) == "xml_wrapper:<scratchpad>"

    def test_generic_unknown_sibling_wrapper_blocks_hit(self):
        text = (
            "<notes>\n"
            "The deploy log shows the new drop-in was not picked up yet.\n"
            "</notes>\n"
            "<next_steps>\n"
            "Reload the unit file and verify the setting after restart.\n"
            "</next_steps>"
        )
        assert malformed_text_only_kind(text, _TOOLS) == "xml_wrapper:<notes>"

    def test_analysis_summary_in_code_fence_is_not_misjudged(self):
        """正常答复里用代码块展示压缩摘要标签示例 ⇒ 不是畸形输出。"""
        text = (
            "模型会返回如下压缩摘要形态：\n\n"
            "```xml\n"
            "<analysis>\n...\n</analysis>\n"
            "<summary>\n1. Primary Request and Intent\n...\n</summary>\n"
            "```\n\n"
            "守卫按包装形态识别它。"
        )
        assert malformed_text_only_kind(text, _TOOLS) == ""

    def test_analysis_summary_in_inline_code_is_not_misjudged(self):
        text = "守卫会拦截 `<analysis>` 与 `<summary>` 这类整体包装标签。"
        assert malformed_text_only_kind(text, _TOOLS) == ""

    def test_prose_mentioning_analysis_tag_is_not_misjudged(self):
        """散文里提到标签名（非整段包装）不误判。"""
        text = "模型有时会把推理塞进 analysis 标签（即 <analysis> 那一类）里。"
        assert malformed_text_only_kind(text, _TOOLS) == ""

    def test_standard_html_details_summary_is_not_misjudged(self):
        """原生 HTML ``<details><summary>`` 不是畸形包装。"""
        text = (
            "<details>\n"
            "<summary>详细结论</summary>\n"
            "本次改动覆盖了形状守卫与回归测试，定向用例全部通过。\n"
            "</details>"
        )
        assert malformed_text_only_kind(text, _TOOLS) == ""

    def test_standard_html_wrapper_with_prose_is_not_misjudged(self):
        text = (
            "<div class=\"note\">\n"
            "这是一段正常的 HTML 说明文本，长度足够但标签是标准 HTML。\n"
            "</div>"
        )
        assert malformed_text_only_kind(text, _TOOLS) == ""

    def test_dsml_pseudo_call_markup_hits(self):
        """#286 评论形态：DSML 收尾标记 ⇒ 判伪工具调用（不再当正常正文交付）。"""
        kind = malformed_text_only_kind(_dsml_pseudo_call_text(), _TOOLS)
        assert kind == "pseudo_tool_call:dsml"

    def test_dsml_markup_in_code_fence_is_not_misjudged(self):
        """代码块 / 行内代码里贴 DSML 示例 ⇒ 不误判（与既有剥代码纪律一致）。"""
        text = (
            "模型有时会把收尾标记写成下面这样：\n\n"
            "```\n</｜｜DSML｜｜ invoke>\n```\n\n"
            "这类形状由守卫拦下。"
        )
        assert malformed_text_only_kind(text, _TOOLS) == ""

    def test_unclosed_nested_tool_tag_hits(self):
        """#286 评论形态的第二种证据：裸工具开标签 + 嵌套标签 + 无闭标签。"""
        kind = malformed_text_only_kind(
            "<terminal>\n<command>ls -la</command>\n", _TOOLS
        )
        assert kind == "pseudo_tool_call:<terminal>"

    def test_prose_starting_with_tool_tag_name_is_not_misjudged(self):
        """正文以工具标签名开头但后面是散文（无嵌套标签）⇒ 不误判。"""
        text = "<terminal> is the tag the model emitted; it never closed it."
        assert malformed_text_only_kind(text, _TOOLS) == ""

    # ── #513：Anthropic 风格 ``<tool: invoke …>`` 的冒号后缀 ──────────────────

    def test_anthropic_style_colon_pseudo_call_hits(self):
        """#513：``<terminal: invoke name="terminal">`` 必须命中。

        反证：修复前 ``_TAG_RE`` 把标签名捕获成 ``terminal:``（带冒号）⇒ 不在
        已知工具名集合 ⇒ 三个形状判据全部跳过 ⇒ 返回 ``""``（本条修前必红）。
        """
        kind = malformed_text_only_kind(
            _anthropic_style_pseudo_call_text("terminal"), _TOOLS
        )
        assert kind == "pseudo_tool_call:<terminal>"

    def test_anthropic_style_colon_pseudo_call_hits_for_other_tool_names(self):
        """其它已知工具名走同一形状也要命中（不是给 terminal 开的后门）。"""
        for tool in ("read_file", "echo"):
            kind = malformed_text_only_kind(
                _anthropic_style_pseudo_call_text(tool), _TOOLS
            )
            assert kind == f"pseudo_tool_call:<{tool}>", tool

    def test_anthropic_style_colon_open_tag_alone_hits(self):
        """裸的 ``<tool: invoke …>``（无嵌套标签 / 无闭标签）也要命中。"""
        for text in (
            '<terminal: invoke name="terminal">',
            '<terminal:invoke name="terminal">',
            '<terminal : invoke name="terminal">',
        ):
            assert malformed_text_only_kind(text, _TOOLS) == (
                "pseudo_tool_call:<terminal>"
            ), text

    def test_plain_terminal_pseudo_call_still_hits(self):
        """回归：正常 ``<terminal>`` / ``<terminal command>`` 形状照旧命中。"""
        for text in (
            "<terminal>\nls -la\n</terminal>",
            "<terminal command>\nls -la\n</terminal>",
        ):
            assert malformed_text_only_kind(text, _TOOLS) == (
                "pseudo_tool_call:<terminal>"
            ), text

    def test_anthropic_style_colon_pseudo_call_in_code_fence_is_not_misjudged(self):
        """代码块里贴出的 ``<tool: invoke …>`` 示例不算发作（既有剥代码纪律）。"""
        text = (
            "模型会返回这样的伪调用：\n\n"
            "```\n"
            '<terminal: invoke name="terminal">\n'
            '<parameter name="command">ls -la</parameter>\n'
            '</terminal: invoke>\n'
            "```\n\n"
            "守卫按形状拦下它。"
        )
        assert malformed_text_only_kind(text, _TOOLS) == ""

    def test_namespaced_markup_tags_are_not_misjudged(self):
        """命名空间标签（``<ns:tag>``，工具名不在已知集合）不因冒号归一被误判。"""
        text = '<svg:path d="M0 0"></svg:path>\n<ns:terminal>hello</ns:terminal>'
        assert malformed_text_only_kind(text, _TOOLS) == ""


# ══════════════════════════════════════════════════════════════════════
# B/C. loop 出口行为
# ══════════════════════════════════════════════════════════════════════

class _CapturingLLM:
    """假 LLM：逐次记录入参（messages 深拷贝）与 responses。"""

    def __init__(self, responses: list[dict]) -> None:
        self._responses = responses
        self.calls: list[dict] = []
        self.mock = AsyncMock()
        self.mock.chat.side_effect = self._chat

    async def _chat(self, messages, tools=None, system=None):
        self.calls.append(
            {"messages": copy.deepcopy(messages), "tools": tools, "system": system}
        )
        return self._responses[len(self.calls) - 1]


def _registry() -> ToolRegistry:
    registry = ToolRegistry()

    async def _noop(text: str = "") -> str:
        return f"ok: {text}"

    for name in _TOOLS:
        registry.register(probe_tool(name, _noop))
    return registry


async def _run(config: dict, responses: list[dict]):
    llm = _CapturingLLM(responses)
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        outcome = await agent_loop_outcome("go", config, registry=_registry())
    return outcome, llm


_CFG = {"model": "test-model", "base_url": "http://localhost"}


@pytest.fixture(autouse=True)
def _zh_locale():
    set_locale("zh")
    yield
    set_locale("en")


@pytest.mark.asyncio
async def test_malformed_reply_retries_once_with_steer_then_succeeds(capsys):
    """首次命中 ⇒ 带 steer 重试一次；模型改给纯文本 ⇒ 正常收尾。"""
    config = {**_CFG, "max_turns": 4}
    responses = [
        _malformed_occurrence_one(),
        _text_response("结论：配置文件已更新并验证通过。"),
    ]
    outcome, llm = await _run(config, responses)
    out = capsys.readouterr().out

    assert len(llm.calls) == 2, "首次命中必须重试一次"
    assert outcome.exit_reason == EXIT_COMPLETED
    assert outcome.stop_reason == STOP_MODEL_STOP
    assert outcome.text == "结论：配置文件已更新并验证通过。"

    steer_text = llm.calls[1]["messages"][-1]["content"][0]["text"]
    assert steer_text == LocaleManager("zh").t("loop.malformed_text_retry")
    assert steer_text.startswith(loop_mod.FRAMEWORK_INJECTION_PREFIX)

    # 畸形文本不得被写回上下文（in-context 范例会诱发下一次同样输出）
    history = json.dumps(llm.calls[1]["messages"], ensure_ascii=False)
    assert "Deploy done and diff clean" not in history
    assert "<read_file" not in history

    assert "malformed text-only reply" in out
    assert "retrying once" in out


@pytest.mark.asyncio
async def test_malformed_twice_is_not_delivered_as_final_answer(capsys):
    """重试后仍畸形 ⇒ 不交付原始畸形文本，给可区分的 stop_reason。"""
    config = {**_CFG, "max_turns": 4}
    responses = [_malformed_occurrence_two(), _malformed_occurrence_two()]
    outcome, llm = await _run(config, responses)
    out = capsys.readouterr().out

    assert len(llm.calls) == 2, "只重试一次（镜像 empty_retry_used）"
    assert outcome.exit_reason == EXIT_EMPTY_CONTENT, "走既有 empty_content 出口语义"
    assert outcome.stop_reason == STOP_MODEL_MALFORMED_TEXT_ONLY
    assert outcome.text == "", "原始畸形文本不得作为最终答复交付"
    assert "<terminal" not in outcome.text
    assert "raw text withheld" in out


@pytest.mark.asyncio
async def test_compaction_summary_reply_is_retried_then_withheld(capsys):
    """#253：压缩摘要首次命中 ⇒ steer 重试；仍畸形 ⇒ 不交付、可区分 stop_reason。"""
    config = {**_CFG, "max_turns": 4}
    responses = [_compaction_summary_response(), _compaction_summary_response()]
    outcome, llm = await _run(config, responses)
    out = capsys.readouterr().out

    assert len(llm.calls) == 2, "压缩摘要形态必须触发一次性 steer 重试"
    assert outcome.exit_reason == EXIT_EMPTY_CONTENT
    assert outcome.stop_reason == STOP_MODEL_MALFORMED_TEXT_ONLY
    assert outcome.text == "", "压缩摘要不得作为最终答复交付"
    assert "analysis" not in outcome.text and "summary" not in outcome.text
    assert "raw text withheld" in out

    steer_text = llm.calls[1]["messages"][-1]["content"][0]["text"]
    assert steer_text == LocaleManager("zh").t("loop.malformed_text_retry")
    history = json.dumps(llm.calls[1]["messages"], ensure_ascii=False)
    assert "Primary Request and Intent" not in history, "畸形文本不得写回上下文"


@pytest.mark.asyncio
async def test_dsml_pseudo_call_is_retried_then_withheld(capsys):
    """#286 评论形态：DSML 伪调用不再当正文交付，也不写进上下文。"""
    config = {**_CFG, "max_turns": 4}
    responses = [_dsml_pseudo_call_response(), _dsml_pseudo_call_response()]
    outcome, llm = await _run(config, responses)
    out = capsys.readouterr().out

    assert len(llm.calls) == 2, "DSML 伪调用必须触发一次性 steer 重试"
    assert outcome.exit_reason == EXIT_EMPTY_CONTENT
    assert outcome.stop_reason == STOP_MODEL_MALFORMED_TEXT_ONLY
    assert outcome.text == "", "DSML 原始 markup 不得作为最终答复交付"
    assert "DSML" not in outcome.text
    assert "raw text withheld" in out

    history = json.dumps(llm.calls[1]["messages"], ensure_ascii=False)
    assert "DSML" not in history, "DSML markup 不得写回上下文（in-context 范例）"
    assert "<terminal>" not in history


@pytest.mark.asyncio
async def test_anthropic_style_colon_pseudo_call_is_retried_then_withheld(capsys):
    """#513：``<tool: invoke …>`` 伪调用不再当正文交付，也不写进上下文。"""
    config = {**_CFG, "max_turns": 4}
    response = {
        "content": _anthropic_style_pseudo_call_text("terminal"),
        "tool_calls": [],
        "usage": {"input_tokens": 10, "output_tokens": 20},
        "finish_reason": "stop",
    }
    outcome, llm = await _run(config, [response, response])
    out = capsys.readouterr().out

    assert len(llm.calls) == 2, "Anthropic 风格伪调用必须触发一次性 steer 重试"
    assert outcome.exit_reason == EXIT_EMPTY_CONTENT
    assert outcome.stop_reason == STOP_MODEL_MALFORMED_TEXT_ONLY
    assert outcome.text == "", "原始伪调用 XML 不得作为最终答复交付"
    assert "invoke" not in outcome.text
    assert "raw text withheld" in out

    history = json.dumps(llm.calls[1]["messages"], ensure_ascii=False)
    assert "invoke" not in history, "伪调用 XML 不得写回上下文（in-context 范例）"


@pytest.mark.asyncio
async def test_malformed_budget_resets_after_a_successful_tool_turn(capsys):
    """#286 ①：恢复（工具执行成功）后预算重置 ⇒ 再撞畸形仍可再重试一次。"""
    config = {**_CFG, "max_turns": 8}
    responses = [
        _malformed_occurrence_one(),  # turn 1 畸形 ⇒ 用掉重试
        _tool_call_response(1),  # turn 2 工具执行成功 ⇒ 预算重置
        _malformed_occurrence_one(),  # turn 3 再畸形 ⇒ 必须还能重试
        _text_response("结论：已完成并验证。"),
    ]
    outcome, llm = await _run(config, responses)
    out = capsys.readouterr().out

    assert len(llm.calls) == 4, "恢复后再次畸形必须重新获得一次 steer 重试"
    assert out.count("retrying once") == 2
    assert outcome.exit_reason == EXIT_COMPLETED
    assert outcome.stop_reason == STOP_MODEL_STOP
    assert outcome.text == "结论：已完成并验证。"


@pytest.mark.asyncio
async def test_consecutive_malformed_after_recovery_still_fails_closed(capsys):
    """#286 ②：恢复后**连续**两次畸形 ⇒ 仍 fail-closed（不交付、不无限循环）。"""
    config = {**_CFG, "max_turns": 8}
    responses = [
        _malformed_occurrence_one(),  # turn 1 畸形 ⇒ 重试
        _tool_call_response(1),  # turn 2 工具成功 ⇒ 重置
        _malformed_occurrence_one(),  # turn 3 畸形 ⇒ 重试（重置后的那一次）
        _malformed_occurrence_one(),  # turn 4 仍畸形 ⇒ 拒交付
    ]
    outcome, llm = await _run(config, responses)
    out = capsys.readouterr().out

    assert len(llm.calls) == 4, "连续两次畸形只允许一次重试"
    assert outcome.exit_reason == EXIT_EMPTY_CONTENT
    assert outcome.stop_reason == STOP_MODEL_MALFORMED_TEXT_ONLY
    assert outcome.text == ""
    assert "raw text withheld" in out


@pytest.mark.asyncio
async def test_normal_final_text_is_not_retried():
    """正向对照：正常最终文本不重试、逐字交付。"""
    config = {**_CFG, "max_turns": 4}
    outcome, llm = await _run(config, [_text_response("普通回复")])

    assert len(llm.calls) == 1
    assert outcome.exit_reason == EXIT_COMPLETED
    assert outcome.stop_reason == STOP_MODEL_STOP
    assert outcome.text == "普通回复"


@pytest.mark.asyncio
async def test_code_fence_answer_is_not_misjudged():
    """正向对照：答复里用代码块展示标签示例 ⇒ 不是畸形输出。"""
    config = {**_CFG, "max_turns": 4}
    text = (
        "问题原因：模型把伪调用写进正文。\n\n"
        "```\n<thinking>x</thinking>\n<terminal command>ls</terminal>\n```\n\n"
        "修复见 loop.py 的形状守卫。"
    )
    outcome, llm = await _run(config, [_text_response(text)])

    assert len(llm.calls) == 1
    assert outcome.exit_reason == EXIT_COMPLETED
    assert outcome.text == text


@pytest.mark.asyncio
async def test_empty_content_retry_behaviour_is_unchanged():
    """回归：空返回一次性重试 + stop_reason=other（不被畸形守卫接管）。"""
    config = {**_CFG, "max_turns": 4}
    outcome, llm = await _run(config, [_empty_response(), _empty_response()])

    assert len(llm.calls) == 2, "空返回仍只重试一次"
    assert outcome.exit_reason == EXIT_EMPTY_CONTENT
    assert outcome.stop_reason == STOP_OTHER
    assert outcome.text == ""
    # 空返回重试不注入 steer（与畸形守卫的路径可区分）
    assert len(llm.calls[1]["messages"]) == len(llm.calls[0]["messages"])


@pytest.mark.asyncio
async def test_malformed_on_closeout_turn_is_rejected_without_retry(capsys):
    """收尾轮命中：不重试（收尾轮纪律），直接拒交付。"""
    config = {**_CFG, "max_turns": 2}
    responses = [_tool_call_response(1), _malformed_occurrence_one()]
    outcome, llm = await _run(config, responses)
    out = capsys.readouterr().out

    assert len(llm.calls) == 2
    assert llm.calls[1]["tools"] is None, "第二拍是收尾轮（省略 tools）"
    assert outcome.exit_reason == EXIT_EMPTY_CONTENT
    assert outcome.stop_reason == STOP_MODEL_MALFORMED_TEXT_ONLY
    assert outcome.text == ""
    assert "retrying once" not in out


@pytest.mark.asyncio
async def test_closeout_with_plain_text_still_completes():
    """回归：收尾轮正常给文本 ⇒ 照旧 completed。"""
    config = {**_CFG, "max_turns": 2}
    responses = [_tool_call_response(1), _text_response("收尾结论")]
    outcome, llm = await _run(config, responses)

    assert len(llm.calls) == 2
    assert outcome.exit_reason == EXIT_COMPLETED
    assert outcome.text == "收尾结论"


# ══════════════════════════════════════════════════════════════════════
# D. 网关侧：安全替代文案（不是原始畸形文本、无 ✅）
# ══════════════════════════════════════════════════════════════════════

class _RecordingAdapter(PlatformAdapter):
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def verify_request(self, raw):  # noqa: ANN001
        return True

    async def extract_message(self, raw):  # noqa: ANN001
        return InboundMessage(
            platform="probe",
            message_id="msg_001",
            user_id="uid_1",
            chat_id="chat_1",
            chat_type="dm",
            content="hello",
        )

    async def extract_user(self, raw):  # noqa: ANN001
        return PlatformUser(user_id="uid_1", platform="probe")

    async def send_message(self, target, content, msg_type="text"):  # noqa: ANN001
        self.sent.append(content)
        return SendResult(success=True, message_id="msg_out")

    async def send_reaction(self, message_id, emoji):  # noqa: ANN001
        return SendResult(success=False, error="no reactions")

    def platform_name(self) -> str:
        return "probe"


@pytest.mark.asyncio
async def test_gateway_delivers_cause_note_instead_of_malformed_text(
    tmp_path, monkeypatch
):
    """端到端：真实 loop + 桩 LLM ⇒ 畸形拒交付 ⇒ 用户收到病因文案。"""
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

    async def fake_outcome(user_message, cfg, **kwargs):  # noqa: ANN001
        # 不转发 kwargs：无组装上下文时 ctx 是 _FallbackContext（无 .messages）
        return await agent_loop_outcome(user_message, cfg, registry=_registry())

    monkeypatch.setattr(loop_mod, "agent_loop_outcome", fake_outcome)

    core = GatewayCore(
        adapter=adapter,
        router=router,
        delivery=DeliveryEngine(),
        session_manager=SessionManager(),
        context_assembler=ContextAssembler(),
        agent_fn=None,
        profile_config_loader=lambda pid: config,
    )

    llm = _CapturingLLM([_malformed_occurrence_two(), _malformed_occurrence_two()])
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        results = await core.process({"event": {"message": {"message_id": "m1"}}})

    res = results[0]
    response = res["response"]
    assert res["exit_reason"] == EXIT_EMPTY_CONTENT
    assert res["stop_reason"] == STOP_MODEL_MALFORMED_TEXT_ONLY
    assert response == LocaleManager("zh").t("loop.malformed_text_only")
    assert "<terminal" not in response, "原始畸形文本不得投递"
    assert not response.startswith("✅"), "畸形拒交付不是完成，不得打勾"
    assert adapter.sent and adapter.sent[-1] == response, "必须真的投出去"


@pytest.mark.asyncio
async def test_gateway_note_reflects_applied_work_when_tools_ran(tmp_path, monkeypatch):
    """#286 ③：本轮已执行过工具 ⇒ 文案改说「核对已生效部分」，不说「工作没有执行」。"""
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
        "max_turns": 4,
    }

    async def fake_outcome(user_message, cfg, **kwargs):
        return await agent_loop_outcome(user_message, cfg, registry=_registry())

    monkeypatch.setattr(loop_mod, "agent_loop_outcome", fake_outcome)

    core = GatewayCore(
        adapter=adapter,
        router=router,
        delivery=DeliveryEngine(),
        session_manager=SessionManager(),
        context_assembler=ContextAssembler(),
        agent_fn=None,
        profile_config_loader=lambda pid: config,
    )

    llm = _CapturingLLM([
        _tool_call_response(1),
        _malformed_occurrence_two(),
        _malformed_occurrence_two(),
    ])
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        results = await core.process({"event": {"message": {"message_id": "m1"}}})

    res = results[0]
    response = res["response"]
    assert res["exit_reason"] == EXIT_EMPTY_CONTENT
    assert res["stop_reason"] == STOP_MODEL_MALFORMED_TEXT_ONLY
    assert res["tool_counts"] == {"echo": 1}
    assert response == LocaleManager("zh").t(
        "loop.malformed_text_only_after_tools", tool_count="1"
    )
    assert "没有执行" not in response, "已执行过工具时不得再说「工作没有执行」"
    assert "1" in response
    assert "<terminal" not in response, "原始畸形文本不得投递"
    assert not response.startswith("✅"), "畸形拒交付不是完成，不得打勾"
    assert adapter.sent and adapter.sent[-1] == response, "必须真的投出去"


def test_empty_reply_text_branches_on_applied_work():
    """#286 ④：tool_count 分叉 —— 0 说「工作没有执行」，>0 说「核对已生效部分」。"""
    tail = empty_reply_text(
        EXIT_EMPTY_CONTENT, stop_reason=STOP_MODEL_MALFORMED_TEXT_ONLY
    )
    after = empty_reply_text(
        EXIT_EMPTY_CONTENT,
        stop_reason=STOP_MODEL_MALFORMED_TEXT_ONLY,
        tool_count=67,
    )
    zh = LocaleManager("zh")
    assert tail == zh.t("loop.malformed_text_only")
    assert after == zh.t("loop.malformed_text_only_after_tools", tool_count="67")
    assert "67" in after
    assert "没有执行" not in after
    assert "没有执行" in tail
    for lang in ("zh", "en"):
        note = LocaleManager(lang).t(
            "loop.malformed_text_only_after_tools", tool_count="67"
        )
        assert "67" in note
        assert "did not run" not in note
        assert "没有执行" not in note
        assert not note.startswith(loop_mod.FRAMEWORK_INJECTION_PREFIX)


def test_malformed_locale_texts_are_user_facing():
    """用户可见文案（malformed_text_only）不带框架前缀；steer 必须带。"""
    for lang in ("zh", "en"):
        lm = LocaleManager(lang)
        note = lm.t("loop.malformed_text_only")
        steer = lm.t("loop.malformed_text_retry")
        assert note.strip() and steer.strip()
        assert not note.startswith(loop_mod.FRAMEWORK_INJECTION_PREFIX)
        assert steer.startswith(loop_mod.FRAMEWORK_INJECTION_PREFIX)
        assert note != lm.t("loop.empty_genuine"), "畸形病因不得与真·空同文案"
