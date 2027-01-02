"""#620 context_check 结构性误报 —— 定向测试.

两个结构性根因（设计 D1 §二）：

1. **读时归一化不可见**：`gateway.core.SessionManager.load_messages` 读存量原始
   ``(Agent error: …)`` 行会换成 ``AGENT_ERROR_HISTORY_MARKER``，而
   ``context.checker._load_log_messages`` 读的是原始行 ⇒ 模型请求里的标记在
   日志里找不到，completeness 每轮误报。
2. **后台任务通知不落库**：``core.loop.sweep_background_notifications`` 每轮注入
   ``🔔 后台任务通知 …`` user 消息但从不写 ``messages``，completeness 每轮多报一条。

本文件锁住：
- legacy error 行 + marker ⇒ 日志读视图归一后 completeness / 压缩合法性都 ok；
- 后台任务通知注入 ⇒ 认作框架注入（str / text block 两形态），不触发 mismatch；
  生产文本前缀与 comparator 常量一致；
- 普通用户文本不误判（含恰好提到「后台任务通知」或 ``(Agent error:`` 的 user 文本）；
- 规则 B / C 与真实 mismatch 不被掩盖（真实泄漏照样报）。
"""

from __future__ import annotations

import sqlite3

from shepherd.context.checker import ContextChecker
from shepherd.context.comparator import (
    BACKGROUND_TASK_NOTIFICATION_PREFIX,
    FRAMEWORK_INJECTION_PREFIX,
    check_rule_a,
    check_rule_b,
    check_rule_c,
    is_framework_injection,
    is_non_logged_msg,
)
from shepherd.context.history_marker import (
    AGENT_ERROR_HISTORY_MARKER,
    is_agent_error_text,
    normalize_history_content,
)
from shepherd.security.audit import AuditLogger

#: 存量原始错误行（#555 之前落库的形状：provider JSON 内联）
LEGACY_ERROR_ROW = (
    '(Agent error: API 502: {"error":{"message":'
    '"Upstream service temporarily unavailable"}})'
)
SESSION = "sess-620"


def _msg(role: str, content):
    return {"role": role, "content": content}


def _seed_runtime_db(path, rows: list[tuple[str, str]]) -> None:
    """最小 messages 表（与 checker 读的列一致）+ 写入日志行（原样，不归一）。"""
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(
            """
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                is_compressed INTEGER DEFAULT 0,
                compression_id TEXT
            );
            """
        )
        for role, content in rows:
            conn.execute(
                "INSERT INTO messages (session_id, role, content) VALUES (?, ?, ?)",
                (SESSION, role, content),
            )
        conn.commit()
    finally:
        conn.close()


def _checker(tmp_path):
    runtime = tmp_path / "runtime.db"
    audit = AuditLogger(str(tmp_path / "audit.db"))
    checker = ContextChecker(audit_logger=audit, runtime_db_path=str(runtime))
    return checker, audit, runtime


# ── 共享模块：history_marker ─────────────────────────────


class TestHistoryMarkerModule:

    def test_marker_is_still_agent_error_text(self):
        assert is_agent_error_text(AGENT_ERROR_HISTORY_MARKER)
        assert is_agent_error_text("(Agent error: boom)")
        assert is_agent_error_text("(Agent retry error: boom)")
        assert not is_agent_error_text("normal reply")
        assert not is_agent_error_text("")
        assert not is_agent_error_text(None)
        assert not is_agent_error_text([{"type": "text", "text": "x"}])

    def test_normalize_only_rewrites_assistant_error_rows(self):
        assert normalize_history_content("assistant", LEGACY_ERROR_ROW) == (
            AGENT_ERROR_HISTORY_MARKER
        )
        assert normalize_history_content("assistant", "正常回复") == "正常回复"
        # user 恰好说了错误形态：不改写（只归一 assistant 存量行）
        assert normalize_history_content("user", LEGACY_ERROR_ROW) == LEGACY_ERROR_ROW
        assert normalize_history_content("assistant", None) is None

    def test_gateway_core_keeps_legacy_names_bound_to_shared_symbols(self):
        from shepherd.gateway import core as gw

        assert gw.AGENT_ERROR_HISTORY_MARKER is AGENT_ERROR_HISTORY_MARKER
        assert gw._is_agent_error_text is is_agent_error_text


class TestSameReadView:
    """checker 的日志读视图 == gateway SessionManager.load_messages 的读视图."""

    def test_legacy_error_row_same_view_across_gateway_and_checker(self, tmp_path):
        from shepherd.gateway.core import SessionManager

        sm = SessionManager(db_path=str(tmp_path / "runtime.db"), ttl=999999)
        sm.ensure_schema()
        sid = sm.get_or_create(
            user_id="ou_user", chat_id="chat-x", chat_type="dm",
            profile_id="agent-a",
        )
        sm.save_message(sid, "user", "你好")
        sm.save_message(sid, "assistant", LEGACY_ERROR_ROW, origin="feishu")
        sm.save_message(sid, "user", "再来")
        sm.save_message(sid, "assistant", "好的", origin="feishu")

        loaded = sm.load_messages(sid)
        assert loaded[1]["content"] == AGENT_ERROR_HISTORY_MARKER
        assert loaded[3]["content"] == "好的"

        checker, _audit, _rt = _checker(tmp_path)
        log_rows = checker._load_log_messages(sid)
        assert [r["content"] for r in log_rows] == [
            m["content"] for m in loaded
        ]
        assert log_rows[1]["content"] == AGENT_ERROR_HISTORY_MARKER


# ── 根因 1：legacy error 行 + marker ⇒ completeness ok ────


class TestLegacyErrorRowNormalized:

    def test_reproduces_mismatch_without_normalization(self):
        """反证：不归一（存量原始行直接比 marker）⇒ 规则 A 必报 mismatch。"""
        raw_log = [
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": LEGACY_ERROR_ROW},
        ]
        model = [
            _msg("user", "你好"),
            _msg("assistant", AGENT_ERROR_HISTORY_MARKER),
        ]
        assert not check_rule_a(model, raw_log).is_ok

    def test_check_before_chat_ok_with_legacy_error_row(self, tmp_path):
        checker, _audit, runtime = _checker(tmp_path)
        _seed_runtime_db(runtime, [("user", "你好"), ("assistant", LEGACY_ERROR_ROW)])
        model = [
            _msg("user", "你好"),
            _msg("assistant", AGENT_ERROR_HISTORY_MARKER),
        ]

        result = checker.check_before_chat(session_id=SESSION, turn=1, messages=model)

        assert result.is_ok, f"仍误报：{result.detail}"

    def test_checker_does_not_rewrite_stored_rows(self, tmp_path):
        checker, _audit, runtime = _checker(tmp_path)
        _seed_runtime_db(runtime, [("user", "你好"), ("assistant", LEGACY_ERROR_ROW)])

        checker._load_log_messages(SESSION)

        conn = sqlite3.connect(str(runtime))
        try:
            raw = conn.execute(
                "SELECT content FROM messages WHERE role = 'assistant'"
            ).fetchone()[0]
        finally:
            conn.close()
        assert raw == LEGACY_ERROR_ROW, "读时归一化不得改写 messages 表"


# ── 根因 2：后台任务通知注入 ⇒ 框架注入 ────────────────


class TestBackgroundTaskNotification:

    def test_prefix_detection_str_and_text_block(self):
        assert BACKGROUND_TASK_NOTIFICATION_PREFIX == "🔔 后台任务通知"
        payload = (
            f"{BACKGROUND_TASK_NOTIFICATION_PREFIX} · background task notifications\n"
            "（这些任务由你之前起，现已结束）"
        )
        assert is_framework_injection(_msg("user", payload))
        assert is_framework_injection(
            _msg("user", [{"type": "text", "text": payload}])
        )
        assert is_non_logged_msg(_msg("user", payload))
        # 既有前缀照旧识别（规则不回归）
        assert is_framework_injection(
            _msg("user", f"{FRAMEWORK_INJECTION_PREFIX} 8 turns remain.")
        )

    def test_ordinary_user_text_not_treated_as_injection(self):
        assert not is_framework_injection(_msg("user", "请解释一下后台任务通知是什么"))
        assert not is_framework_injection(
            _msg("user", "我看到了 🔔 后台任务通知")   # 前缀不在开头
        )
        assert not is_framework_injection(
            _msg("user", [{"type": "text", "text": "后台任务通知"}])
        )
        assert not is_framework_injection(_msg("user", None))

    def test_production_prefix_matches_comparator_constant(self, monkeypatch):
        """loop 生产文本前缀必须与 comparator 常量一致（改文案会红）。"""
        from shepherd.core import loop
        from shepherd.tools import proc_registry

        class _FakeRegistry:
            def sweep(self):
                return ["task-1: done"]

        monkeypatch.setattr(
            proc_registry, "get_registry", lambda: _FakeRegistry()
        )
        text = loop.sweep_background_notifications()
        assert text.startswith(BACKGROUND_TASK_NOTIFICATION_PREFIX)
        assert is_non_logged_msg(_msg("user", text))

    def test_injected_notification_does_not_trigger_mismatch(self, tmp_path):
        checker, _audit, runtime = _checker(tmp_path)
        _seed_runtime_db(runtime, [("user", "你好"), ("assistant", "好的")])
        injected = (
            f"{BACKGROUND_TASK_NOTIFICATION_PREFIX} · background task notifications\n"
            "（这些任务由你之前用 terminal(background=True) 起，现已结束）"
        )
        model = [
            _msg("user", "你好"),
            _msg("assistant", "好的"),
            _msg("user", injected),
        ]

        result = checker.check_before_chat(session_id=SESSION, turn=2, messages=model)

        assert result.is_ok, f"后台通知注入仍误报：{result.detail}"


# ── 真实 mismatch 不被掩盖 / 既有规则 B、C 不变 ─────────


class TestRealMismatchesStillFlagged:

    def test_plain_unlogged_user_text_still_mismatch(self, tmp_path):
        checker, _audit, runtime = _checker(tmp_path)
        _seed_runtime_db(runtime, [("user", "你好"), ("assistant", "好的")])
        model = [
            _msg("user", "你好"),
            _msg("assistant", "好的"),
            _msg("user", "请解释一下后台任务通知是什么"),
        ]

        result = checker.check_before_chat(session_id=SESSION, turn=2, messages=model)

        assert result.status == "mismatch"
        assert "completeness" in result.detail

    def test_user_agent_error_text_not_normalized_mismatch(self):
        model = [
            _msg("user", "你好"),
            _msg("assistant", AGENT_ERROR_HISTORY_MARKER),
            _msg("user", LEGACY_ERROR_ROW),
        ]
        log = [
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": LEGACY_ERROR_ROW},
        ]
        assert not check_rule_a(model, log).is_ok

    def test_unlogged_marker_still_mismatch(self):
        log = [
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "正常的回答"},
        ]
        model = [
            _msg("user", "你好"),
            _msg("assistant", AGENT_ERROR_HISTORY_MARKER),
        ]
        assert not check_rule_a(model, log).is_ok

    def test_rule_b_still_flags_dropped_message_without_batch(self, tmp_path):
        checker, _audit, runtime = _checker(tmp_path)
        _seed_runtime_db(
            runtime,
            [("user", "a"), ("assistant", LEGACY_ERROR_ROW), ("user", "b")],
        )
        log = checker._load_log_messages(SESSION)
        model = [
            _msg("user", "a"),
            _msg("assistant", AGENT_ERROR_HISTORY_MARKER),
        ]

        result = check_rule_b(model, log, [])

        assert not result.is_ok
        assert "压缩批次" in result.detail

    def test_rule_c_still_flags_missing_protected_message(self, tmp_path):
        checker, _audit, runtime = _checker(tmp_path)
        _seed_runtime_db(runtime, [("user", "a"), ("assistant", LEGACY_ERROR_ROW)])
        log = checker._load_log_messages(SESSION)

        result = check_rule_c([_msg("user", "a")], log)

        assert not result.is_ok
