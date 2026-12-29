"""失败回合的单条系统提示（GitHub #555）—— 定向测试.

一次 LLM 调用失败（内置重试耗尽）期间，用户曾在飞书收到**两条**近似错误消息：

1. 状态层：``错误: Agent <profile>: API 502: {…}``
2. 响应回落：``(Agent error: API 502: {…})``

本文件锁住修复后的契约：

1. **分类 + 本地化文本**（zh/en）：⚠️ 系统提示样式、分类话术、重试次数、本轮已中止、
   原始异常放进**围栏代码块**；
2. **飞书状态层是唯一 owner**：发成功 ⇒ ``True``（核心抑制响应回落 ⇒ 一个回合一条）；
   没送到（无适配器 / 发送失败 / A2A / 牧笛）⇒ ``False``（响应回落照旧 ——
   非飞书平台仍有响应）；
3. **一个失败回合只发一条**：提示已送达时不再补「空回复解释句」，守卫重试后再挂
   也不重复发提示；
4. **历史不被原始异常污染**：assistant 行落的是规范化标记（存量原始错误行读出
   也映射成它），且标记仍被 ``_is_agent_error_text`` 认（既有判据兼容）；
5. **台账补全**（P3）：失败提示登记进 ``system_message_log``（``kind=framework_event``）。
"""

from __future__ import annotations

import io
import sqlite3
from unittest.mock import MagicMock, patch

import pytest

import shepherd.core.loop as _loop
from shepherd.core.llm import LLMError
from shepherd.gateway.adapter_base import (
    InboundMessage,
    PlatformUser,
    SendResult,
)
from shepherd.gateway.core import (
    AGENT_ERROR_HISTORY_MARKER,
    ContextAssembler,
    DeliveryEngine,
    GatewayCore,
    SessionManager,
    _assistant_history_text,
    _is_agent_error_text,
)
from shepherd.gateway.error_notice import (
    AUTH,
    CONTEXT_LENGTH,
    GENERIC,
    UPSTREAM,
    classify_run_error,
    format_run_error_notice,
)
from shepherd.gateway.flow_manifest import FlowManifest, ToolCallRequirement
from shepherd.gateway.router import AgentRouter
from shepherd.gateway.status import (
    CLIStatusReporter,
    FeishuStatusReporter,
    clear_turn_origin,
    note_turn_origin,
)
from shepherd.locales import LocaleManager

CHAT = "oc_chat1"
#: 事故里那条 502（issue #555 的原始形状：provider JSON 内联）
_RAW_502 = (
    'API 502: {"error":{"message":"Upstream service temporarily unavailable",'
    '"type":"upstream_error"}}'
)


def _err_502() -> LLMError:
    return LLMError(
        _RAW_502, status_code=502, retryable=True, kind="http", retries=3,
    )


# ═══════════════════════════════════════════════════════
# 1. 分类 + 文本
# ═══════════════════════════════════════════════════════


class TestClassifyRunError:

    def test_upstream_http_carries_status_and_retries(self):
        info = classify_run_error(_err_502())
        assert info.category == UPSTREAM
        assert info.cause_key == "upstream_http"
        assert info.status_code == 502
        assert info.retries == 3

    def test_upstream_timeout(self):
        info = classify_run_error(
            LLMError("Timeout: http://x", retryable=True, kind="timeout", retries=2)
        )
        assert (info.category, info.cause_key, info.retries) == (
            UPSTREAM, "upstream_timeout", 2,
        )
        assert info.status_code is None

    def test_upstream_network(self):
        info = classify_run_error(
            LLMError("Network: boom", retryable=True, kind="network")
        )
        assert (info.category, info.cause_key) == (UPSTREAM, "upstream_network")

    @pytest.mark.parametrize("status", [401, 403])
    def test_auth_by_status(self, status):
        info = classify_run_error(
            LLMError(f"API {status}: denied", status_code=status, kind="http")
        )
        assert info.category == AUTH
        assert info.status_code == status

    def test_auth_by_missing_credential(self):
        info = classify_run_error(LLMError("SHEPHERD_API_KEY not set"))
        assert info.category == AUTH

    def test_context_length_by_provider_body(self):
        info = classify_run_error(
            LLMError(
                'API 400: {"error":{"code":"context_length_exceeded"}}',
                status_code=400, kind="http",
            )
        )
        assert info.category == CONTEXT_LENGTH
        assert info.status_code == 400

    def test_generic_for_unknown_exception(self):
        info = classify_run_error(RuntimeError("simulated agent crash"))
        assert (info.category, info.cause_key, info.retries) == (GENERIC, "generic", 0)


class TestFormatRunErrorNotice:

    def test_zh_notice_shape(self):
        text = format_run_error_notice(_err_502(), LocaleManager("zh"))
        lines = text.splitlines()
        assert lines[0] == (
            "⚠️ 上游模型服务暂时不可用（HTTP 502），已自动重试 3 次仍失败，本轮已中止。"
        )
        assert "稍后重发即可" in text, "必须说清可以重发"
        # 原始异常在围栏代码块里（不是内联在一句话里）
        assert "```" in lines
        open_idx = lines.index("```")
        assert lines[open_idx + 1] == _RAW_502
        assert lines[open_idx + 2] == "```"
        assert text.rstrip().endswith("```")

    def test_en_notice_shape(self):
        text = format_run_error_notice(_err_502(), LocaleManager("en"))
        lines = text.splitlines()
        assert lines[0].startswith("⚠️ Upstream model service is temporarily unavailable")
        assert "(HTTP 502)" in lines[0]
        assert "retried 3 times" in lines[0]
        assert "aborted" in lines[0]
        assert "resend later" in text
        assert _RAW_502 in lines

    def test_no_retry_wording_when_retries_unknown(self):
        exc = LLMError("API 502: boom", status_code=502, retryable=True, kind="http")
        zh = format_run_error_notice(exc, LocaleManager("zh"))
        en = format_run_error_notice(exc, LocaleManager("en"))
        assert "已自动重试" not in zh
        assert "本轮已中止" in zh
        assert "retried" not in en
        assert "aborted" in en

    def test_auth_hint_says_resending_will_not_help(self):
        exc = LLMError("API 401: bad key", status_code=401, kind="http")
        zh = format_run_error_notice(exc, LocaleManager("zh"))
        assert "认证失败" in zh
        assert "重发不会解决认证问题" in zh
        en = format_run_error_notice(exc, LocaleManager("en"))
        assert "authentication" in en.lower()

    def test_context_hint_points_to_new_session(self):
        exc = LLMError(
            'API 400: {"error":"context_length_exceeded"}', status_code=400, kind="http",
        )
        zh = format_run_error_notice(exc, LocaleManager("zh"))
        assert "上下文超出模型窗口" in zh
        assert "/new" in zh

    def test_generic_notice_still_fenced(self):
        zh = format_run_error_notice(
            RuntimeError("simulated agent crash"), LocaleManager("zh")
        )
        assert zh.startswith("⚠️ 本轮处理时出现内部错误")
        assert "simulated agent crash" in zh
        assert "```" in zh

    def test_detail_backticks_cannot_close_the_fence(self):
        exc = RuntimeError("boom ```oops``` tail")
        zh = format_run_error_notice(exc, LocaleManager("zh"))
        fence_lines = [ln for ln in zh.splitlines() if ln.strip() == "```"]
        assert len(fence_lines) == 2, "围栏只应有一对（细节里的反引号必须被拆开）"
        assert "\u200b" in zh

    def test_overlong_detail_is_clipped(self):
        exc = RuntimeError("x" * 5000)
        zh = format_run_error_notice(exc, LocaleManager("zh"))
        assert len(zh) < 3000
        assert "…" in zh


# ═══════════════════════════════════════════════════════
# 2. 状态层单一 owner —— 飞书真发 / 其它平台交回响应回落
# ═══════════════════════════════════════════════════════


class _RecordingAdapter:
    """最小适配器桩：记录状态层直发（``send_text_sync``）与投递层（``send_message``）。"""

    edit_max_per_message = 20

    def __init__(self, *, send_ok: bool = True, platform: str = "feishu"):
        self.send_ok = send_ok
        self.platform = platform
        self.sent: list[dict] = []
        self.messages: list[tuple[str, str, str]] = []

    def platform_name(self) -> str:
        return self.platform

    def send_text_sync(self, target, text, **kwargs):
        self.sent.append({"target": target, "text": text, **kwargs})
        if not self.send_ok:
            return SendResult(success=False, error="send failed")
        return SendResult(success=True, message_id=f"om_notice_{len(self.sent)}")

    async def send_message(self, target, content, msg_type="text"):
        self.messages.append((target, content, msg_type))
        return SendResult(success=True, message_id=f"om_resp_{len(self.messages)}")

    async def verify_request(self, raw):
        return True

    async def extract_message(self, raw):
        return InboundMessage(
            platform="feishu", message_id="msg_001", user_id="ou_user1",
            chat_id=CHAT, chat_type="dm", content="hello",
        )

    async def extract_user(self, raw):
        return PlatformUser(user_id="ou_user1", platform="feishu")


class TestFeishuStatusOwner:

    def test_sends_one_markdown_notice_and_returns_true(self):
        adapter = _RecordingAdapter()
        r = FeishuStatusReporter("zh", adapter=adapter, chat_id=CHAT, throttle_sec=0)

        assert r.turn_failed(_err_502()) is True

        assert len(adapter.sent) == 1, "一个失败回合只发一条提示"
        sent = adapter.sent[0]
        assert sent["target"] == CHAT
        assert sent["form"] == "markdown", "围栏代码块要按 markdown 渲染"
        assert "上游模型服务暂时不可用（HTTP 502）" in sent["text"]
        assert "已自动重试 3 次" in sent["text"]
        assert "```" in sent["text"]

    def test_en_locale(self):
        adapter = _RecordingAdapter()
        r = FeishuStatusReporter("en", adapter=adapter, chat_id=CHAT, throttle_sec=0)
        assert r.turn_failed(_err_502()) is True
        text = adapter.sent[0]["text"]
        assert "Upstream model service is temporarily unavailable" in text
        assert "retried 3 times" in text

    def test_returns_false_when_send_fails(self):
        adapter = _RecordingAdapter(send_ok=False)
        r = FeishuStatusReporter("zh", adapter=adapter, chat_id=CHAT, throttle_sec=0)
        assert r.turn_failed(_err_502()) is False, "没送到 ⇒ 交回响应回落（消息绝不丢）"

    def test_returns_false_without_adapter(self):
        r = FeishuStatusReporter("zh", adapter=None, chat_id=CHAT, throttle_sec=0)
        assert r.turn_failed(_err_502()) is False

    def test_returns_false_without_chat(self):
        adapter = _RecordingAdapter()
        r = FeishuStatusReporter("zh", adapter=adapter, chat_id=None, throttle_sec=0)
        assert r.turn_failed(_err_502()) is False
        assert adapter.sent == []

    def test_returns_false_for_a2a_turn(self):
        """对端是另一个智能体 ⇒ 没有人类观众 ⇒ 本层不发（响应回落交回原通道）。"""
        adapter = _RecordingAdapter()
        r = FeishuStatusReporter("zh", adapter=adapter, chat_id=CHAT, throttle_sec=0)
        token = note_turn_origin("flute", chat_id="flute:peer", peer_is_agent=True)
        try:
            assert r.turn_failed(_err_502()) is False
        finally:
            clear_turn_origin(token)
        assert adapter.sent == []

    def test_returns_false_for_flute_turn(self):
        """牧笛回合：人类观众在牧笛那一侧 ⇒ 本层不发飞书。"""
        adapter = _RecordingAdapter()
        r = FeishuStatusReporter("zh", adapter=adapter, chat_id="flute:peer", throttle_sec=0)
        token = note_turn_origin("flute", chat_id="flute:peer", peer_is_agent=False)
        try:
            assert r.turn_failed(_err_502()) is False
        finally:
            clear_turn_origin(token)
        assert adapter.sent == []

    def test_notice_is_recorded_in_outbound_ledger(self, tmp_path, monkeypatch):
        """P3：失败提示登进 system_message_log（kind=framework_event）。"""
        from shepherd.gateway import system_message_log as sml

        monkeypatch.setenv(
            sml.ENV_DB_PATH, str(tmp_path / "system_message.db"),
        )
        adapter = _RecordingAdapter()
        r = FeishuStatusReporter("zh", adapter=adapter, chat_id=CHAT, throttle_sec=0)

        assert r.turn_failed(_err_502()) is True

        msg_id = "om_notice_1"
        row = sml.lookup(msg_id)
        assert row is not None, "失败提示必须进台账（此前状态层那条直发不进）"
        assert row["kind"] == "framework_event"
        assert row["chat_id"] == CHAT
        assert "上游模型服务暂时不可用" in row["snippet"]

    def test_base_reporter_does_not_own_user_channel(self):
        """CLI 等基类：提示只走日志面，返回 False（响应回落照旧）。"""
        stream = io.StringIO()
        r = CLIStatusReporter("zh", stream=stream)
        assert r.turn_failed(_err_502()) is False
        err = stream.getvalue()
        assert "上游模型服务暂时不可用" in err
        assert "```" in err


# ═══════════════════════════════════════════════════════
# 3. 核心端到端：一个失败回合 = 一条消息
# ═══════════════════════════════════════════════════════


def _router(tmp_path) -> AgentRouter:
    return AgentRouter(
        mode="shared",
        db_path=str(tmp_path / "router.db"),
        profile_names=["agent-a"],
        default_profile="agent-a",
    )


def _session_manager(tmp_path) -> SessionManager:
    sm = SessionManager(db_path=str(tmp_path / "runtime.db"), ttl=999999)
    sm.ensure_schema()
    return sm


def _core(adapter, tmp_path, *, agent_fn, reporter) -> GatewayCore:
    return GatewayCore(
        adapter=adapter,
        router=_router(tmp_path),
        delivery=DeliveryEngine(),
        session_manager=_session_manager(tmp_path),
        context_assembler=ContextAssembler(),
        agent_fn=agent_fn,
        profile_config_loader=lambda pid: {"model": {"default": "test"}},
        status_reporter=reporter,
    )


def _assistant_rows(db_path: str) -> list[str]:
    conn = sqlite3.connect(db_path)
    try:
        return [
            r[0]
            for r in conn.execute(
                "SELECT content FROM messages WHERE role = 'assistant' ORDER BY id"
            ).fetchall()
        ]
    finally:
        conn.close()


async def _boom(user_message, config, **kwargs):
    raise _err_502()


class TestGatewayCoreSingleMessage:

    @pytest.mark.asyncio
    async def test_feishu_failed_turn_sends_exactly_one_message(self, tmp_path):
        """520 事件复现：修复前两条（错误行 + 响应回落）；修复后只有一条。"""
        adapter = _RecordingAdapter()
        reporter = FeishuStatusReporter("zh", adapter=adapter, chat_id=None, throttle_sec=0)
        core = _core(adapter, tmp_path, agent_fn=_boom, reporter=reporter)

        results = await core.process({})

        assert len(adapter.sent) == 1, f"应只发一条提示，实际 {adapter.sent}"
        assert adapter.messages == [], "响应回落必须被抑制（否则就是第二条消息）"
        text = adapter.sent[0]["text"]
        assert text.startswith("⚠️ 上游模型服务暂时不可用（HTTP 502）")
        assert "(Agent error:" not in text
        assert "错误: Agent" not in text
        assert results[0]["response"] == ""
        assert results[0]["error_notice_delivered"] is True

        # P2：assistant 行落的是规范化标记 —— 原始异常 / provider JSON 不进历史
        rows = _assistant_rows(str(tmp_path / "runtime.db"))
        assert rows == [AGENT_ERROR_HISTORY_MARKER]
        assert all("Upstream service" not in r for r in rows)

    @pytest.mark.asyncio
    async def test_truthy_non_bool_report_is_not_delivery(self, tmp_path):
        """状态层返回真值但不是 ``True``（桩 / 替身）⇒ 不当作已送达，回落照旧。

        宁可多一条 ``(Agent error: …)`` 回落，也不让用户「什么都收不到」。
        """
        adapter = _RecordingAdapter()
        reporter = MagicMock()
        reporter.turn_failed.return_value = "sent"
        core = _core(adapter, tmp_path, agent_fn=_boom, reporter=reporter)

        results = await core.process({})

        assert results[0]["response"].startswith("(Agent error:")
        assert not results[0].get("error_notice_delivered")
        assert len(adapter.messages) == 1

    @pytest.mark.asyncio
    async def test_non_feishu_platform_still_gets_response(self, tmp_path):
        """非飞书（CLI 状态层）：状态层没送到用户通道 ⇒ 响应回落照旧。"""
        adapter = _RecordingAdapter()
        reporter = CLIStatusReporter("zh")
        core = _core(adapter, tmp_path, agent_fn=_boom, reporter=reporter)

        results = await core.process({})

        assert results[0]["response"].startswith("(Agent error:")
        assert _RAW_502 in results[0]["response"]
        assert not results[0].get("error_notice_delivered")
        # 回落文本仍会被投递（投递层发出的那条 = 失败回合唯一的用户可见消息）
        assert len(adapter.messages) == 1
        # P2 同款：历史里仍是标记，不是原始异常
        rows = _assistant_rows(str(tmp_path / "runtime.db"))
        assert rows == [AGENT_ERROR_HISTORY_MARKER]

    @pytest.mark.asyncio
    async def test_guard_retry_second_failure_does_not_double_notice(self, tmp_path):
        """同一回合里第二次失败（守卫自查重试后再挂）不再发第二条提示。"""
        adapter = _RecordingAdapter()
        reporter = FeishuStatusReporter("zh", adapter=adapter, chat_id=None, throttle_sec=0)
        calls: list[int] = []

        async def _audited(user_message, config, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                # 触发 PostLoopGuard R1 自查重试：声称写入了 CONTEXT.md，轨迹为空
                return "已完成步骤 1，写入了 CONTEXT.md。", []
            raise _err_502()

        core = _core(adapter, tmp_path, agent_fn=_boom, reporter=reporter)
        core.set_flow_manifests([
            FlowManifest(
                flow_name="coding-flow",
                required_tool_calls=[
                    ToolCallRequirement(
                        tool_name="write_file", step_id=1,
                        checkpoint="CONTEXT.md 已写入",
                    ),
                ],
            )
        ])
        with patch.object(_loop, "agent_loop_with_audit", _audited), patch.object(
            _loop, "last_interrupt_reason", lambda: None
        ), patch.object(_loop, "last_exit_reason", lambda: "completed"):
            results = await core.process({})

        assert len(calls) == 2, "第一次正常收尾 ⇒ 守卫应触发一次自查重试"
        assert len(adapter.sent) == 1, f"只发一条提示，实际 {adapter.sent}"
        assert adapter.messages == []
        assert results[0]["response"] == ""
        assert results[0]["error_notice_delivered"] is True


# ═══════════════════════════════════════════════════════
# 4. 历史 / 既有持久化兼容（P2）
# ═══════════════════════════════════════════════════════


class TestHistoryNotPoisoned:

    def test_marker_keeps_agent_error_predicate(self):
        """标记保留 ``(Agent error:`` 前缀 ⇒ 既有判据（不补 ✅）照旧成立。"""
        assert _is_agent_error_text(AGENT_ERROR_HISTORY_MARKER)
        assert "Upstream" not in AGENT_ERROR_HISTORY_MARKER
        assert len(AGENT_ERROR_HISTORY_MARKER) < 80

    def test_assistant_history_text_normalizes_error_fallback(self):
        assert _assistant_history_text({"response": "(Agent error: boom)"}) == (
            AGENT_ERROR_HISTORY_MARKER
        )
        assert _assistant_history_text(
            {"response": "(Agent retry error: boom)"}
        ) == AGENT_ERROR_HISTORY_MARKER
        # 提示已送达（response 为空）⇒ 也落标记（不跳过：下一轮历史保持一问一答）
        assert _assistant_history_text(
            {"response": "", "error_notice_delivered": True}
        ) == AGENT_ERROR_HISTORY_MARKER
        # 正常回复逐字不变
        assert _assistant_history_text({"response": "正常回复"}) == "正常回复"

    def test_legacy_raw_error_rows_are_normalized_on_load(self, tmp_path):
        """存量兼容：库里已有的原始错误行（#555 之前落库的）读出来换成标记。"""
        sm = _session_manager(tmp_path)
        sid = sm.get_or_create(
            user_id="ou_user1", chat_id=CHAT, chat_type="dm", profile_id="agent-a",
        )
        sm.save_message(sid, "user", "你好")
        sm.save_message(sid, "assistant", f"(Agent error: {_RAW_502})", origin="feishu")
        sm.save_message(sid, "user", "再来")
        sm.save_message(sid, "assistant", "好的", origin="feishu")

        loaded = sm.load_messages(sid)
        assert loaded[1]["content"] == AGENT_ERROR_HISTORY_MARKER
        assert loaded[3]["content"] == "好的"
        # 原始行本身不动（只改读出口径；不给旧库做不可逆改写）
        conn = sqlite3.connect(str(tmp_path / "runtime.db"))
        try:
            raw = conn.execute(
                "SELECT content FROM messages WHERE role='assistant' ORDER BY id LIMIT 1"
            ).fetchone()[0]
        finally:
            conn.close()
        assert raw.startswith("(Agent error:")
