"""P2 Turn/Step 配对校验（工具调用完整性）测试。

覆盖验收标准（docs/design/core-loop.md）：
1. 正常对话（工具成对调用）→ 0 误报
2. 构造「有 call 无 result」→ 孤儿 call mismatch
3. 构造「有 result 无 call」→ 孤儿 result mismatch
4. 并行调用（同一步多个工具）→ id 精确匹配，不误报
5. result 在 call 之前 → 时序 mismatch
6. 同一 id 重复 call / 重复 result → mismatch
7. run_all_checks 默认包含 pairing 检查（可开关）
8. ContextChecker 集成 → context_check 表有 turn_step_pairing 记录
9. replay 脚本扫描孤儿调用
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from shepherd.context.comparator import (
    check_turn_step_pairing,
    run_all_checks,
    summarize,
)
from shepherd.context.checker import ContextChecker
from shepherd.security.audit import AuditLogger


# ── helpers ───────────────────────────────────────────────

def _tool_use(bid: str, name: str = "echo") -> dict:
    return {"type": "tool_use", "id": bid, "name": name, "input": {}}


def _tool_result(rid: str, content: str = "ok") -> dict:
    return {"type": "tool_result", "tool_use_id": rid, "content": content}


def _assistant(blocks: list[dict]) -> dict:
    return {"role": "assistant", "content": blocks}


def _user(blocks: list[dict]) -> dict:
    return {"role": "user", "content": blocks}


def _text(role: str, text: str) -> dict:
    return {"role": role, "content": text}


# ── 纯函数：check_turn_step_pairing ───────────────────────

class TestCheckTurnStepPairing:
    def test_no_tools_ok(self):
        """无工具调用 → ok（验收 1 边界）"""
        messages = [_text("user", "hi"), _text("assistant", "hello")]
        result = check_turn_step_pairing(messages)
        assert result.is_ok
        assert result.check_type == "turn_step_pairing"

    def test_normal_pair_ok(self):
        """正常成对调用 → 0 误报（验收 1）"""
        messages = [
            _text("user", "list files"),
            _assistant([_tool_use("t1", "ls")]),
            _user([_tool_result("t1", "file1")]),
            _text("assistant", "done"),
        ]
        result = check_turn_step_pairing(messages)
        assert result.is_ok, result.detail
        assert result.mismatches == []

    def test_parallel_calls_ok(self):
        """并行调用（同一消息多个 tool_use + 多个 tool_result）→ 不误报（验收 4）"""
        messages = [
            _text("user", "run both"),
            _assistant([
                _tool_use("p1", "tool_a"),
                _tool_use("p2", "tool_b"),
                _tool_use("p3", "tool_c"),
            ]),
            _user([
                _tool_result("p2", "b-out"),
                _tool_result("p1", "a-out"),
                _tool_result("p3", "c-out"),
            ]),
            _text("assistant", "all done"),
        ]
        result = check_turn_step_pairing(messages)
        assert result.is_ok, result.detail

    def test_text_and_tool_mixed_ok(self):
        """assistant 消息 text + tool_use 混合 → 正常配对"""
        messages = [
            _text("user", "do it"),
            _assistant([
                {"type": "text", "text": "calling now"},
                _tool_use("t1", "echo"),
            ]),
            _user([_tool_result("t1", "echo: hi")]),
        ]
        result = check_turn_step_pairing(messages)
        assert result.is_ok

    def test_orphan_call_mismatch(self):
        """有 call 无 result → 孤儿 call mismatch（验收 2）"""
        messages = [
            _text("user", "do it"),
            _assistant([_tool_use("t1", "terminal")]),
            _text("user", "what happened?"),  # 没有 tool_result
            _text("assistant", "I think it worked"),  # 幻觉
        ]
        result = check_turn_step_pairing(messages)
        assert not result.is_ok
        assert result.status == "mismatch"
        kinds = [m["kind"] for m in result.mismatches]
        assert "orphan_call" in kinds
        orphan = [m for m in result.mismatches if m["kind"] == "orphan_call"][0]
        assert orphan["id"] == "t1"
        assert orphan["name"] == "terminal"

    def test_orphan_result_mismatch(self):
        """有 result 无 call → 孤儿 result mismatch（验收 3）"""
        messages = [
            _text("user", "do it"),
            _assistant([_tool_use("t1", "echo")]),
            _user([_tool_result("t1", "ok"), _tool_result("ghost", "no call")]),
        ]
        result = check_turn_step_pairing(messages)
        assert not result.is_ok
        kinds = [m["kind"] for m in result.mismatches]
        assert "orphan_result" in kinds
        orphan = [m for m in result.mismatches if m["kind"] == "orphan_result"][0]
        assert orphan["tool_use_id"] == "ghost"

    def test_order_mismatch(self):
        """result 在 call 之前 → 时序 mismatch（验收 5）"""
        messages = [
            _user([_tool_result("t1", "early")]),  # result 先出现
            _text("user", "do it"),
            _assistant([_tool_use("t1", "echo")]),
        ]
        result = check_turn_step_pairing(messages)
        assert not result.is_ok
        kinds = [m["kind"] for m in result.mismatches]
        assert "order_mismatch" in kinds
        om = [m for m in result.mismatches if m["kind"] == "order_mismatch"][0]
        assert om["tool_use_id"] == "t1"
        assert om["call_msg_index"] > om["result_msg_index"]

    def test_duplicate_call_mismatch(self):
        """同一 id 两次 call → duplicate_call mismatch（验收 6）"""
        messages = [
            _text("user", "do it"),
            _assistant([_tool_use("t1", "echo")]),
            _assistant([_tool_use("t1", "echo")]),  # 重复 call
            _user([_tool_result("t1", "ok")]),
        ]
        result = check_turn_step_pairing(messages)
        assert not result.is_ok
        kinds = [m["kind"] for m in result.mismatches]
        assert "duplicate_call" in kinds

    def test_duplicate_result_mismatch(self):
        """同一 tool_use_id 两次 result → duplicate_result mismatch"""
        messages = [
            _text("user", "do it"),
            _assistant([_tool_use("t1", "echo")]),
            _user([_tool_result("t1", "ok"), _tool_result("t1", "ok2")]),
        ]
        result = check_turn_step_pairing(messages)
        assert not result.is_ok
        kinds = [m["kind"] for m in result.mismatches]
        assert "duplicate_result" in kinds

    def test_multiple_turns_pairing(self):
        """多轮工具调用各自配对 → 不误报"""
        messages = [
            _text("user", "a"),
            _assistant([_tool_use("t1", "echo")]),
            _user([_tool_result("t1", "a-out")]),
            _text("user", "b"),
            _assistant([_tool_use("t2", "echo")]),
            _user([_tool_result("t2", "b-out")]),
        ]
        result = check_turn_step_pairing(messages)
        assert result.is_ok, result.detail

    def test_mixed_mismatches_reported(self):
        """孤儿 call + 孤儿 result 同时存在 → 都报告"""
        messages = [
            _assistant([_tool_use("c1", "tool_a")]),
            _user([_tool_result("r1", "no call")]),
        ]
        result = check_turn_step_pairing(messages)
        kinds = sorted({m["kind"] for m in result.mismatches})
        assert kinds == ["orphan_call", "orphan_result"]


# ── run_all_checks 集成 ───────────────────────────────────

class TestRunAllChecks:
    def _pair_messages(self) -> list[dict]:
        return [
            _text("user", "hi"),
            _assistant([_tool_use("t1", "echo")]),
            _user([_tool_result("t1", "ok")]),
            _text("assistant", "done"),
        ]

    def test_pairing_included_by_default(self):
        """默认包含 turn_step_pairing（验收 7 默认开）"""
        results = run_all_checks(self._pair_messages(), [])
        types = [r.check_type for r in results]
        assert "turn_step_pairing" in types
        pr = [r for r in results if r.check_type == "turn_step_pairing"][0]
        assert pr.is_ok

    def test_pairing_disable(self):
        """enable_turn_step_pairing=False → 不包含"""
        results = run_all_checks(
            self._pair_messages(), [], enable_turn_step_pairing=False
        )
        types = [r.check_type for r in results]
        assert "turn_step_pairing" not in types

    def test_orphan_call_surfaces_in_summarize(self):
        """孤儿 call → summarize 状态 mismatch"""
        messages = [
            _text("user", "hi"),
            _assistant([_tool_use("t1", "echo")]),
            _text("assistant", "done"),  # 无 result
        ]
        results = run_all_checks(messages, [])
        status, detail = summarize(results)
        assert status == "mismatch"
        assert "turn_step_pairing" in detail


# ── ContextChecker 装配集成 ───────────────────────────────

class TestContextCheckerPairing:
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

    def test_checker_records_pairing_ok(self, tmp_path):
        """正常工具调用 → context_check 表有 turn_step_pairing ok 记录（验收 8）"""
        runtime, audit = self._setup_dbs(tmp_path)
        checker = ContextChecker(audit_logger=audit, runtime_db_path=runtime)
        result = checker.check_before_chat(
            session_id="s1", turn=1,
            messages=[
                _text("user", "hi"),
                _assistant([_tool_use("t1", "echo")]),
                _user([_tool_result("t1", "ok")]),
                _text("assistant", "done"),
            ],
            user_message="hi",
        )
        rows = audit.get_context_checks("s1")
        pairing_rows = [r for r in rows if r["check_type"] == "turn_step_pairing"]
        assert len(pairing_rows) == 1
        assert pairing_rows[0]["status"] == "ok"
        assert "配对" in pairing_rows[0]["detail"] or "精确配对" in pairing_rows[0]["detail"]
        # 主 capture 记录仍在
        capture_rows = [r for r in rows if r["check_type"] == "capture"]
        assert len(capture_rows) == 1

    def test_checker_orphan_call_records_mismatch(self, tmp_path):
        """孤儿 call → turn_step_pairing 记录 mismatch + 告警不阻断"""
        runtime, audit = self._setup_dbs(tmp_path)
        checker = ContextChecker(audit_logger=audit, runtime_db_path=runtime)
        result = checker.check_before_chat(
            session_id="s1", turn=1,
            messages=[
                _text("user", "do it"),
                _assistant([_tool_use("t1", "terminal")]),
                _text("assistant", "I think it worked"),  # 幻觉
            ],
            user_message="do it",
        )
        assert result.status == "mismatch"
        rows = audit.get_context_checks("s1")
        pairing_rows = [r for r in rows if r["check_type"] == "turn_step_pairing"]
        assert len(pairing_rows) == 1
        assert pairing_rows[0]["status"] == "mismatch"

    def test_checker_disable_pairing(self, tmp_path):
        """enable_turn_step_pairing=False → 无 turn_step_pairing 记录"""
        runtime, audit = self._setup_dbs(tmp_path)
        checker = ContextChecker(
            audit_logger=audit, runtime_db_path=runtime,
            enable_turn_step_pairing=False,
        )
        checker.check_before_chat(
            session_id="s1", turn=1,
            messages=[
                _text("user", "hi"),
                _assistant([_tool_use("t1", "echo")]),
                _user([_tool_result("t1", "ok")]),
            ],
            user_message="hi",
        )
        rows = audit.get_context_checks("s1")
        assert all(r["check_type"] != "turn_step_pairing" for r in rows)


# ── replay 脚本扫描 ───────────────────────────────────────

class TestReplayPairingScan:
    def _make_runtime_db(self, tmp_path, messages: list[tuple[str, str]]):
        """构造 runtime.db（messages 表，content 存 JSON 数组或纯文本）。"""
        runtime = tmp_path / "runtime.db"
        conn = sqlite3.connect(runtime)
        conn.executescript("""
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                profile_id TEXT, user_id TEXT, message_count INTEGER DEFAULT 0,
                created_at TEXT, updated_at TEXT, ended_at TEXT
            );
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                turn_number INTEGER DEFAULT 0,
                is_compressed INTEGER DEFAULT 0,
                compression_id TEXT,
                created_at TEXT DEFAULT (datetime('now', 'localtime'))
            );
        """)
        conn.execute(
            "INSERT INTO sessions (id, message_count) VALUES (?, ?)",
            ("sess-1", len(messages)),
        )
        for role, content in messages:
            conn.execute(
                "INSERT INTO messages (session_id, role, content) VALUES (?, ?, ?)",
                ("sess-1", role, content),
            )
        conn.commit()
        conn.close()
        return str(runtime)

    def test_replay_detects_orphan_call(self, tmp_path):
        """重放：block 形态 content 含孤儿 call → 报告 orphan_call"""
        from scripts.context_check_replay import replay_session

        messages = [
            ("user", json.dumps([{"type": "text", "text": "do it"}], ensure_ascii=False)),
            ("assistant", json.dumps([{"type": "tool_use", "id": "t1", "name": "terminal", "input": {}}], ensure_ascii=False)),
            ("assistant", "I think it worked"),  # 无 tool_result
        ]
        runtime = self._make_runtime_db(tmp_path, messages)
        report = replay_session("sess-1", runtime, str(tmp_path / "audit.db"))
        assert report.stats.get("block_content_msgs") == 2
        assert report.stats.get("pairing_status") == "mismatch"
        codes = [i["code"] for i in report.issues]
        assert "orphan_call" in codes

    def test_replay_parallel_ok(self, tmp_path):
        """重放：并行调用配对完整 → 不误报"""
        from scripts.context_check_replay import replay_session

        messages = [
            ("user", "do both"),
            ("assistant", json.dumps([
                {"type": "tool_use", "id": "p1", "name": "a", "input": {}},
                {"type": "tool_use", "id": "p2", "name": "b", "input": {}},
            ], ensure_ascii=False)),
            ("user", json.dumps([
                {"type": "tool_result", "tool_use_id": "p2", "content": "b"},
                {"type": "tool_result", "tool_use_id": "p1", "content": "a"},
            ], ensure_ascii=False)),
        ]
        runtime = self._make_runtime_db(tmp_path, messages)
        report = replay_session("sess-1", runtime, str(tmp_path / "audit.db"))
        codes = [i["code"] for i in report.issues]
        assert "orphan_call" not in codes
        assert "orphan_result" not in codes
        assert "pairing_ok" in codes

    def test_replay_plain_text_no_blocks(self, tmp_path):
        """重放：纯文本历史会话 → pairing_no_blocks info，不误报"""
        from scripts.context_check_replay import replay_session

        messages = [("user", "hi"), ("assistant", "hello")]
        runtime = self._make_runtime_db(tmp_path, messages)
        report = replay_session("sess-1", runtime, str(tmp_path / "audit.db"))
        assert report.stats.get("block_content_msgs") == 0
        codes = [i["code"] for i in report.issues]
        assert "pairing_no_blocks" in codes
        assert not report.has_errors
