"""P1 上下文完整性不变量（model-visible means logged）测试。

覆盖验收标准：
1. 正常对话（无压缩无异常）→ 0 误报
2. 手动注入幽灵消息 → 触发 mismatch
3. 压缩后摘要消息通过白名单，不误报
4. /new 新会话 → 旧上下文不在模型中，不误报
5. context_check 表有记录（每次 LLM 请求 1 条）
6. comparator 纯函数 + checker 集成 + agent_loop 集成
"""

from __future__ import annotations

import os
import sqlite3

import pytest

from shepherd.context.comparator import (
    check_rule_a,
    check_rule_b,
    check_rule_c,
    fingerprint,
    hash_system_prompt,
    is_tool_chain_msg,
    normalize_content,
    run_all_checks,
    summarize,
)
from shepherd.context.checker import ContextChecker
from shepherd.security.audit import AuditLogger


# ── fixtures ─────────────────────────────────────────────

def _msg(role: str, content: str) -> dict:
    return {"role": role, "content": content}


def _log_messages(pairs: list[tuple[str, str]]) -> list[dict]:
    """构造日志消息（runtime.db messages 行）。"""
    out = []
    for i, (role, content) in enumerate(pairs, start=1):
        out.append({
            "id": i, "session_id": "s", "role": role, "content": content,
            "is_compressed": 0, "compression_id": None,
        })
    return out


@pytest.fixture
def audit_db(tmp_path):
    """AuditLogger on a temp db file."""
    return AuditLogger(str(tmp_path / "audit.db"))


# ── normalize / fingerprint 工具 ─────────────────────────

class TestNormalize:
    def test_str_passthrough(self):
        assert normalize_content("hello") == "hello"

    def test_blocks_text(self):
        content = [{"type": "text", "text": "hi"}, {"type": "text", "text": "there"}]
        assert normalize_content(content) == "hi\nthere"

    def test_tool_blocks_ignored_for_text(self):
        content = [{"type": "tool_use", "id": "x", "name": "ls"}]
        assert normalize_content(content) == ""

    def test_tool_chain_detection(self):
        assert is_tool_chain_msg({"role": "assistant", "content": [
            {"type": "text", "text": "calling"},
            {"type": "tool_use", "id": "x", "name": "ls"},
        ]})
        assert is_tool_chain_msg({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "x", "content": "out"},
        ]})
        assert not is_tool_chain_msg({"role": "user", "content": "plain"})

    def test_hash_stable(self):
        assert hash_system_prompt("abc") == hash_system_prompt("abc")
        assert hash_system_prompt("abc") != hash_system_prompt("abd")
        assert hash_system_prompt("") == ""


# ── 规则 A：消息完备性 ───────────────────────────────────

class TestRuleA:
    def test_all_messages_in_log(self):
        """正常对话：模型消息全部在日志中 → ok（验收 1）"""
        model = [_msg("user", "hi"), _msg("assistant", "hello!")]
        log = _log_messages([("user", "hi"), ("assistant", "hello!")])
        result = check_rule_a(model, log)
        assert result.is_ok

    def test_ghost_message_mismatch(self):
        """幽灵消息：模型看到但日志没有 → mismatch（验收 2）"""
        model = [
            _msg("user", "hi"),
            _msg("assistant", "hello!"),
            _msg("user", "ghost message not in log"),
        ]
        log = _log_messages([("user", "hi"), ("assistant", "hello!")])
        result = check_rule_a(model, log)
        assert not result.is_ok
        assert result.check_type == "completeness"
        assert any("ghost" in m["content_preview"] for m in result.mismatches)

    def test_current_user_whitelist(self):
        """当前轮新 user 消息（时序允许）→ 白名单不误报"""
        model = [
            _msg("user", "previous turn"),
            _msg("assistant", "ok"),
            _msg("user", "current message"),
        ]
        # 日志只有历史（当前消息还没写入 —— gateway save 在 agent_loop 之后）
        log = _log_messages([("user", "previous turn"), ("assistant", "ok")])
        result = check_rule_a(model, log, current_user_text="current message")
        assert result.is_ok

    def test_tool_chain_skipped(self):
        """工具链消息（tool_use/tool_result）不落库 → 跳过不误报"""
        model = [
            _msg("user", "hi"),
            {"role": "assistant", "content": [
                {"type": "text", "text": "calling"},
                {"type": "tool_use", "id": "t1", "name": "echo"},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "echo: hi"},
            ]},
            _msg("assistant", "done"),
        ]
        log = _log_messages([("user", "hi"), ("assistant", "done")])
        result = check_rule_a(model, log)
        assert result.is_ok

    def test_duplicate_content_matched_once(self):
        """相同内容消息两条，日志也有两条 → 各匹配一次，不误报"""
        model = [_msg("user", "same"), _msg("user", "same")]
        log = _log_messages([("user", "same"), ("user", "same")])
        result = check_rule_a(model, log)
        assert result.is_ok

    def test_duplicate_content_only_one_in_log(self):
        """相同内容消息两条但日志只有一条 → 一条匹配另一条 mismatch"""
        model = [_msg("user", "same"), _msg("user", "same")]
        log = _log_messages([("user", "same")])
        result = check_rule_a(model, log)
        assert not result.is_ok

    def test_framework_injection_skipped(self):
        """框架注入（末段提醒）不落库 → 跳过不误报（设计 3.3）"""
        from shepherd.context.comparator import FRAMEWORK_INJECTION_PREFIX

        model = [
            _msg("user", "hi"),
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "t1", "name": "echo", "input": {}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "echo: hi"},
            ]},
            {"role": "user", "content": [
                {"type": "text",
                 "text": f"{FRAMEWORK_INJECTION_PREFIX} 2 turns remain."},
            ]},
            _msg("assistant", "done"),
        ]
        log = _log_messages([("user", "hi"), ("assistant", "done")])
        result = check_rule_a(model, log)
        assert result.is_ok, result.detail

    def test_framework_injection_last_turn_does_not_break_rule_b(self):
        """框架注入只出现在模型侧 → 不能反过来触发「日志消息丢失」误报"""
        from shepherd.context.comparator import FRAMEWORK_INJECTION_PREFIX

        model = [
            _msg("user", "hi"),
            _msg("assistant", "hello"),
            {"role": "user", "content": [
                {"type": "text", "text": f"{FRAMEWORK_INJECTION_PREFIX} 8 turns remain."},
            ]},
        ]
        log = _log_messages([("user", "hi"), ("assistant", "hello")])
        assert check_rule_b(model, log, []).is_ok

    def test_is_framework_injection_detection(self):
        """识别侧只认带前缀的文本（用户真说的话不能被当成框架注入）"""
        from shepherd.context.comparator import (
            FRAMEWORK_INJECTION_PREFIX,
            is_framework_injection,
        )

        assert is_framework_injection(
            {"role": "user", "content": f"{FRAMEWORK_INJECTION_PREFIX} x"}
        )
        assert is_framework_injection({
            "role": "user",
            "content": [{"type": "text",
                         "text": f"{FRAMEWORK_INJECTION_PREFIX} x"}],
        })
        assert not is_framework_injection({"role": "user", "content": "x"})
        assert not is_framework_injection(
            {"role": "user", "content": [{"type": "text", "text": "x"}]}
        )
        assert not is_framework_injection({"role": "user", "content": None})


# ── 规则 B：压缩合法性 ───────────────────────────────────

class TestRuleB:
    def test_no_drop_ok(self):
        """日志全部在模型中 → ok"""
        model = [_msg("user", "a"), _msg("assistant", "b")]
        log = _log_messages([("user", "a"), ("assistant", "b")])
        result = check_rule_b(model, log, [])
        assert result.is_ok

    def test_drop_without_compression_mismatch(self):
        """日志有但模型没有，且无压缩批次 → mismatch（异常丢失）"""
        model = [_msg("user", "a"), _msg("assistant", "b")]
        log = _log_messages([
            ("user", "a"), ("assistant", "b"),
            ("user", "c"), ("assistant", "d"),
        ])
        result = check_rule_b(model, log, [])
        assert not result.is_ok

    def test_drop_with_compression_ok(self):
        """日志有但模型没有，且有压缩批次 → 合法（验收 3）"""
        model = [_msg("user", "a"), _msg("assistant", "b")]
        log = _log_messages([
            ("user", "a"), ("assistant", "b"),
            ("user", "c"), ("assistant", "d"),
        ])
        batches = [{"compression_id": "cmp_1", "turn_range": "1-2"}]
        result = check_rule_b(model, log, batches)
        assert result.is_ok

    def test_current_user_not_dropped(self):
        """当前 user 消息不计入 dropped（白名单）"""
        model = [_msg("user", "prev"), _msg("assistant", "ok"), _msg("user", "cur")]
        log = _log_messages([("user", "prev"), ("assistant", "ok")])
        # 无压缩批次，但 dropped 应为空（cur 是白名单）→ ok
        result = check_rule_b(model, log, [], current_user_text="cur")
        assert result.is_ok


# ── 规则 C：反向完备性 ───────────────────────────────────

class TestRuleC:
    def test_protected_zone_all_present(self):
        """保护区（最近 5 轮）消息全部在模型中 → ok"""
        model = [_msg("user", f"u{i}") for i in range(5)]
        model += [_msg("assistant", f"a{i}") for i in range(5)]
        # 日志 = user0/assistant0, user1/assistant1 ... 交替
        log = _log_messages(
            [(r, c) for pair in [
                ("u0", "a0"), ("u1", "a1"), ("u2", "a2"),
                ("u3", "a3"), ("u4", "a4"),
            ] for r, c in (("user", pair[0]), ("assistant", pair[1]))]
        )
        result = check_rule_c(model, log)
        assert result.is_ok

    def test_protected_zone_missing_mismatch(self):
        """保护区消息在模型中缺失 → mismatch（工具结果丢失类）"""
        model = [_msg("user", "u0"), _msg("assistant", "a0")]
        log = _log_messages(
            [("user", "u0"), ("assistant", "a0"),
             ("user", "u1"), ("assistant", "a1")]
        )
        result = check_rule_c(model, log, protected_recent_turns=5)
        assert not result.is_ok

    def test_empty_log_ok(self):
        """日志为空（/new 新会话）→ ok（验收 4）"""
        model = [_msg("user", "first message in new session")]
        result = check_rule_c(model, [])
        assert result.is_ok

    def test_compressed_protected_excluded(self):
        """保护区内已压缩消息不要求存在"""
        model = [_msg("user", "u0"), _msg("assistant", "a0")]
        log = [
            {"id": 1, "role": "user", "content": "u0",
             "is_compressed": 1, "compression_id": "cmp_x"},
            {"id": 2, "role": "assistant", "content": "a0",
             "is_compressed": 1, "compression_id": "cmp_x"},
        ]
        result = check_rule_c(model, log, protected_recent_turns=5)
        assert result.is_ok


# ── run_all_checks + summarize ───────────────────────────

class TestRunAll:
    def test_all_ok_normal(self):
        model = [_msg("user", "hi"), _msg("assistant", "hello!")]
        log = _log_messages([("user", "hi"), ("assistant", "hello!")])
        results = run_all_checks(model, log)
        status, _ = summarize(results)
        assert status == "ok"

    def test_ghost_triggers_mismatch(self):
        model = [_msg("user", "hi"), _msg("user", "GHOST")]
        log = _log_messages([("user", "hi")])
        results = run_all_checks(model, log)
        status, detail = summarize(results)
        assert status == "mismatch"
        assert "completeness" in detail

    def test_rule_c_disabled(self):
        model = [_msg("user", "u0"), _msg("assistant", "a0")]
        log = _log_messages(
            [("user", "u0"), ("assistant", "a0"),
             ("user", "u1"), ("assistant", "a1")]
        )
        results = run_all_checks(model, log, enable_rule_c=False)
        # 规则 C 关闭 → 只有 A/B；B 会因 dropped 无压缩批次 → mismatch
        types = [r.check_type for r in results]
        assert "reverse_completeness" not in types


# ── audit Tier 4 ─────────────────────────────────────────

class TestAuditTier4:
    def test_tables_created(self, audit_db, tmp_path):
        conn = sqlite3.connect(tmp_path / "audit.db")
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        conn.close()
        assert "context_check" in tables
        assert "compression_batches" in tables

    def test_log_and_get_context_check(self, audit_db):
        rid = audit_db.log_context_check(
            session_id="s1", turn_number=2, check_type="capture",
            status="mismatch", detail="ghost message",
        )
        assert rid > 0
        rows = audit_db.get_context_checks("s1")
        assert len(rows) == 1
        assert rows[0]["status"] == "mismatch"
        assert rows[0]["session_id"] == "s1"
        assert rows[0]["turn_number"] == 2

    def test_count_recent_mismatches(self, audit_db):
        audit_db.log_context_check(session_id="s1", check_type="capture", status="mismatch")
        audit_db.log_context_check(session_id="s1", check_type="capture", status="ok")
        audit_db.log_context_check(session_id="s1", check_type="capture", status="mismatch")
        assert audit_db.count_recent_mismatches("s1", window_seconds=3600.0) == 2
        assert audit_db.count_recent_mismatches("s1", window_seconds=-1.0) == 0

    def test_compression_batch_ledger(self, audit_db):
        rid = audit_db.log_compression_batch(
            session_id="s1", compression_id="cmp_abc",
            turn_range="1-5", summary_preview="user asked about X",
        )
        assert rid > 0
        rows = audit_db.get_compression_batches("s1")
        assert len(rows) == 1
        assert rows[0]["compression_id"] == "cmp_abc"
        assert rows[0]["turn_range"] == "1-5"


# ── ContextChecker 集成 ──────────────────────────────────

class TestContextChecker:
    def _setup_dbs(self, tmp_path):
        """创建 runtime.db（messages）+ audit.db。"""
        runtime = tmp_path / "runtime.db"
        conn = sqlite3.connect(runtime)
        conn.executescript("""
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                is_compressed INTEGER DEFAULT 0,
                compression_id TEXT,
                created_at TEXT DEFAULT (datetime('now', 'localtime'))
            );
        """)
        conn.commit()
        conn.close()
        audit = AuditLogger(str(tmp_path / "audit.db"))
        return str(runtime), audit

    def test_normal_conversation_ok(self, tmp_path):
        """正常对话 → 0 误报（验收 1）"""
        runtime, audit = self._setup_dbs(tmp_path)
        conn = sqlite3.connect(runtime)
        conn.execute(
            "INSERT INTO messages (session_id, role, content) VALUES (?, ?, ?)",
            ("s1", "user", "hi"),
        )
        conn.execute(
            "INSERT INTO messages (session_id, role, content) VALUES (?, ?, ?)",
            ("s1", "assistant", "hello!"),
        )
        conn.commit()
        conn.close()

        checker = ContextChecker(audit_logger=audit, runtime_db_path=runtime)
        result = checker.check_before_chat(
            session_id="s1", turn=2,
            messages=[
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "hello!"},
                {"role": "user", "content": [{"type": "text", "text": "new msg"}]},
            ],
            user_message="new msg",
        )
        assert result.status == "ok"

        # 验收 5：context_check 表有记录（每次 LLM 请求 1 条主记录）
        rows = audit.get_context_checks("s1")
        capture_rows = [r for r in rows if r["check_type"] == "capture"]
        assert len(capture_rows) == 1
        assert capture_rows[0]["status"] == "ok"
        # P2：配对校验单独落账（默认开启）→ 另有 1 条 turn_step_pairing
        pairing_rows = [r for r in rows if r["check_type"] == "turn_step_pairing"]
        assert len(pairing_rows) == 1
        assert pairing_rows[0]["status"] == "ok"

    def test_ghost_message_mismatch(self, tmp_path):
        """幽灵消息 → mismatch + 记录（验收 2）"""
        runtime, audit = self._setup_dbs(tmp_path)
        conn = sqlite3.connect(runtime)
        conn.execute(
            "INSERT INTO messages (session_id, role, content) VALUES (?, ?, ?)",
            ("s1", "user", "real message"),
        )
        conn.commit()
        conn.close()

        checker = ContextChecker(audit_logger=audit, runtime_db_path=runtime)
        # 幽灵消息是「日志中没有的历史消息」，与当前 user 消息不同
        # （若幽灵消息 == user_message 会被白名单豁免——那是正确行为）
        result = checker.check_before_chat(
            session_id="s1", turn=1,
            messages=[
                {"role": "user", "content": "real message"},
                {"role": "assistant", "content": "GHOST injected reply"},
            ],
            user_message="current new message",
        )
        assert result.status == "mismatch"
        rows = audit.get_context_checks("s1")
        assert rows[0]["status"] == "mismatch"

    def test_new_session_no_log_ok(self, tmp_path):
        """/new 后新会话：旧上下文不在模型中，日志为空 → 不误报（验收 4）"""
        runtime, audit = self._setup_dbs(tmp_path)
        # 新 session：runtime.db 中该 session 无消息
        checker = ContextChecker(audit_logger=audit, runtime_db_path=runtime)
        result = checker.check_before_chat(
            session_id="brand-new-session", turn=1,
            messages=[{"role": "user", "content": "first msg"}],
            user_message="first msg",
        )
        assert result.status == "ok"

    def test_runtime_db_missing_skips(self, tmp_path):
        """runtime.db 不存在 → skipped 不算 mismatch"""
        audit = AuditLogger(str(tmp_path / "audit.db"))
        checker = ContextChecker(
            audit_logger=audit,
            runtime_db_path=str(tmp_path / "nope" / "runtime.db"),
        )
        result = checker.check_before_chat(
            session_id="s1", turn=1,
            messages=[{"role": "user", "content": "hi"}],
        )
        assert result.status == "skipped"

    def test_compression_ledger_recorded(self, tmp_path):
        """ctx 带 compression → compression_batches 落账 + 校验通过"""
        runtime, audit = self._setup_dbs(tmp_path)
        conn = sqlite3.connect(runtime)
        # 日志有 20 条消息 = 10 轮（> head 3 + tail 5 = 8 轮 → 触发裁剪）
        for i in range(20):
            conn.execute(
                "INSERT INTO messages (session_id, role, content) VALUES (?, ?, ?)",
                ("s1", "user" if i % 2 == 0 else "assistant", f"msg{i}"),
            )
        conn.commit()
        conn.close()

        class FakeCompression:
            compression_id = "cmp_replay_1"
            turn_range = "1-5"
            summary = "早期对话摘要"

        class FakeCtx:
            compression = FakeCompression()

        checker = ContextChecker(audit_logger=audit, runtime_db_path=runtime)
        # 模型只看到裁剪后的 head(3轮=msg0-5) + tail(5轮=msg10-19) + 当前 user
        # （模拟 builder 压缩后的 ctx.messages：中间 msg6-9 被裁）
        model_msgs = [
            {"role": "user", "content": f"msg{i}"}
            if i % 2 == 0 else {"role": "assistant", "content": f"msg{i}"}
            for i in list(range(0, 6)) + list(range(10, 20))
        ]
        model_msgs.append(
            {"role": "user", "content": [{"type": "text", "text": "current"}]}
        )
        result = checker.check_before_chat(
            session_id="s1", turn=11, messages=model_msgs,
            user_message="current", ctx=FakeCtx(),
        )
        # 有压缩批次 → dropped 合法 → ok（验收 3）
        assert result.status == "ok", result.detail
        batches = audit.get_compression_batches("s1")
        assert len(batches) == 1
        assert batches[0]["compression_id"] == "cmp_replay_1"
        # 再次 check 同 ctx → 不重复记录
        checker.check_before_chat(
            session_id="s1", turn=12, messages=model_msgs,
            user_message="current", ctx=FakeCtx(),
        )
        assert len(audit.get_compression_batches("s1")) == 1


# ── agent_loop 集成（验收 5：每次 LLM 请求 1 条）──────────

class TestLoopIntegration:
    @pytest.mark.asyncio
    async def test_loop_records_context_check(self, tmp_path, base_config, monkeypatch):
        """agent_loop 每次 llm.chat() 前记录 context_check（验收 5）"""
        from unittest.mock import AsyncMock, patch
        from shepherd.core.loop import agent_loop
        from shepherd.tools.registry import ToolRegistry

        runtime = tmp_path / "runtime.db"
        conn = sqlite3.connect(runtime)
        conn.executescript("""
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                is_compressed INTEGER DEFAULT 0,
                compression_id TEXT
            );
        """)
        conn.commit()
        conn.close()

        audit = AuditLogger(str(tmp_path / "audit.db"))
        registry = ToolRegistry()
        registry.set_audit_logger(audit)
        registry.set_session_id("loop-sess")

        mock_llm = AsyncMock()
        mock_llm.chat.side_effect = [
            {
                "content": "first response",
                "tool_calls": [],
                "usage": {"input_tokens": 10, "output_tokens": 3},
            },
            {
                "content": "second response",
                "tool_calls": [],
                "usage": {"input_tokens": 10, "output_tokens": 3},
            },
        ]
        with patch("shepherd.core.loop.LLM") as llm_cls, \
             patch.dict(os.environ, {"SHEPHERD_RUNTIME_DB_PATH": str(runtime)}):
            llm_cls.from_merged_config.return_value = mock_llm
            # 两次调用 agent_loop → 每次 1 条 LLM 请求
            await agent_loop("hi", base_config, registry=registry, session_id="loop-sess")
            await agent_loop("again", base_config, registry=registry, session_id="loop-sess")

        rows = audit.get_context_checks("loop-sess")
        assert len(rows) >= 4
        # 每次请求 1 条主记录（2 次请求 = 2 条 capture）
        capture_rows = [r for r in rows if r["check_type"] == "capture"]
        assert len(capture_rows) >= 2
        # P2：每次请求另有 1 条 turn_step_pairing
        pairing_rows = [r for r in rows if r["check_type"] == "turn_step_pairing"]
        assert len(pairing_rows) >= 2

    @pytest.mark.asyncio
    async def test_loop_no_session_id_skips(self, tmp_path, base_config, monkeypatch):
        """无 session_id → 不做 context check（不影响无会话场景）"""
        from unittest.mock import AsyncMock, patch
        from shepherd.core.loop import agent_loop
        from shepherd.tools.registry import ToolRegistry

        audit = AuditLogger(str(tmp_path / "audit.db"))
        registry = ToolRegistry()
        registry.set_audit_logger(audit)

        mock_llm = AsyncMock()
        mock_llm.chat.return_value = {
            "content": "ok", "tool_calls": [],
            "usage": {"input_tokens": 5, "output_tokens": 2},
        }
        with patch("shepherd.core.loop.LLM") as llm_cls:
            llm_cls.from_merged_config.return_value = mock_llm
            await agent_loop("hi", base_config, registry=registry)

        rows = audit.get_context_checks()
        assert len(rows) == 0

    @pytest.mark.asyncio
    async def test_framework_reminder_does_not_trigger_mismatch(
        self, tmp_path, monkeypatch
    ):
        """端到端：末段提醒注入后，上下文校验仍报 ok（不误报为上下文泄漏）。

        覆盖工作项 5 —— ``loop.py`` 的捕获点 ``check_before_chat()`` 与 session
        历史回填都不会把 ``[framework-reminder]`` 当成异常上下文 / 普通 user 消息。
        去掉 comparator 的框架注入例外后本用例必须失败（正向验证）。
        """
        from unittest.mock import AsyncMock, patch
        from shepherd.core.loop import agent_loop
        from shepherd.tools.registry import ToolRegistry

        runtime = tmp_path / "runtime.db"
        conn = sqlite3.connect(runtime)
        conn.executescript("""
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                is_compressed INTEGER DEFAULT 0,
                compression_id TEXT
            );
        """)
        conn.commit()
        conn.close()

        audit = AuditLogger(str(tmp_path / "audit.db"))
        registry = ToolRegistry()
        registry.set_audit_logger(audit)
        registry.set_session_id("reminder-sess")

        async def _echo(text: str = "") -> str:
            return f"echo: {text}"

        registry.register({
            "name": "echo",
            "description": "Echo back the input",
            "input_schema": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
            "handler": _echo,
        })

        max_turns = 12  # 8 / 4 / 2 三档都会被触发
        calls = {"n": 0}

        async def _chat(messages, **kwargs):
            calls["n"] += 1
            return {
                "content": "",  # 每轮都是工具调用 → 一路跑到预算耗尽
                "tool_calls": [
                    # 参数逐轮不同：本用例测的是末段提醒，不是空转熔断
                    # （同参连续 3 次会被熔断，见 tests/test_llm_tool_roundtrip.py）
                    {"id": f"t{calls['n']}", "name": "echo", "input": {"text": f"x{calls['n']}"}}
                ],
                "usage": {"input_tokens": 10, "output_tokens": 3},
            }

        mock_llm = AsyncMock()
        mock_llm.chat.side_effect = _chat
        config = {
            "model": "test-model",
            "base_url": "http://localhost",
            "max_turns": max_turns,
        }

        with patch("shepherd.core.loop.LLM") as llm_cls, \
             patch.dict(os.environ, {"SHEPHERD_RUNTIME_DB_PATH": str(runtime)}):
            llm_cls.from_merged_config.return_value = mock_llm
            await agent_loop(
                "go", config, registry=registry,
                session_id="reminder-sess",
            )

        rows = audit.get_context_checks("reminder-sess")
        capture_rows = [r for r in rows if r["check_type"] == "capture"]
        assert len(capture_rows) == max_turns
        bad = [r for r in capture_rows if r["status"] != "ok"]
        assert not bad, f"框架注入被误报: {[r['detail'] for r in bad][:2]}"
