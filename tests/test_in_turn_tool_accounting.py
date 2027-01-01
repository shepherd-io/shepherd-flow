"""0.9.2 · #582 · M2 · 当前回合工具调用守恒 + audit 自愈列。

覆盖设计文档 §3.5 / §5 的验收：

1. audit.db 的 ``compression_batches`` 用自愈 DDL 新增
   ``dropped_tool_calls`` / ``accounted_tool_calls``（旧库缺列自动补，旧行按 0）。
2. comparator 新增独立校验 ``in_turn_tool_accounting``：
   - 计数守恒（``dropped > 0`` 且 ``accounted < dropped``）→
     ``in_turn_tool_history_dropped``（**所有**批次都查）；
   - **当前批次**（``current_compression_id``）有回合内丢弃但 system 提示里
     没有动作账本区块标记 → ``in_turn_ledger_missing``（旧批次不要求当前 run
     的账本，防跨 run 误报）；
   - 纯历史批次（``dropped = 0``）/ 旧审计行（缺列）→ 不新增告警。
3. ``ContextChecker`` 把 system prompt 传给 comparator；批次落账与计数
   同一次写入（不重复、不遗漏）；86→6 场景不再假绿。
"""

from __future__ import annotations

import sqlite3

import pytest

from shepherd.context.checker import ContextChecker
from shepherd.context.comparator import (
    ACTION_LEDGER_MARKER,
    HISTORY_SUMMARY_MARKER,
    IN_TURN_DROPPED_KIND,
    IN_TURN_LEDGER_MISSING_KIND,
    check_in_turn_tool_accounting,
    run_all_checks,
    summarize,
)
from shepherd.context.compressor import (
    ACTION_LEDGER_HEADER,
    ACTION_LEDGER_INTRO,
)
from shepherd.core.loop import _HISTORY_SUMMARY_HEADER
from shepherd.security.audit import AuditLogger

# ── helpers ───────────────────────────────────────────────

_RUNTIME_SCHEMA = """
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    is_compressed INTEGER DEFAULT 0,
    compression_id TEXT,
    created_at TEXT DEFAULT (datetime('now', 'localtime'))
);
"""

#: 0.9.1 及更早的 ``compression_batches`` 形状（**没有**两个守恒计数列）。
_OLD_COMPRESSION_BATCHES_SCHEMA = """
CREATE TABLE compression_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL DEFAULT '',
    compression_id TEXT NOT NULL DEFAULT '',
    turn_range TEXT DEFAULT '',
    summary_preview TEXT DEFAULT '',
    created_at REAL NOT NULL
);
"""


def _runtime_db(tmp_path):
    """建 runtime.db（空 messages 表）."""
    path = tmp_path / "runtime.db"
    conn = sqlite3.connect(path)
    conn.executescript(_RUNTIME_SCHEMA)
    conn.commit()
    conn.close()
    return str(path)


def _ledger_prompt(n_entries: int = 80, summary: str = "历史摘要正文") -> str:
    """带历史摘要区 + 动作账本区的 system 提示（真实拼装形状）."""
    lines = [
        f'- #{i} terminal · args={{"command":"echo {i}"}} · ok · done'
        for i in range(1, n_entries + 1)
    ]
    return (
        "你是助手。\n\n"
        f"{HISTORY_SUMMARY_MARKER.strip()}\n{summary}\n\n"
        f"{ACTION_LEDGER_HEADER}{ACTION_LEDGER_INTRO}" + "\n".join(lines)
    )


def _summary_only_prompt(summary: str = "历史摘要正文") -> str:
    """只有历史摘要区、**没有**动作账本区的 system 提示（#582 的病态形状）."""
    return f"你是助手。\n\n{HISTORY_SUMMARY_MARKER.strip()}\n{summary}"


def _tool_use(bid: str, name: str = "terminal") -> dict:
    return {"type": "tool_use", "id": bid, "name": name, "input": {"command": "ls"}}


def _tool_result(rid: str, content: str = "ok") -> dict:
    return {"type": "tool_result", "tool_use_id": rid, "content": content}


# ── 1. audit.db 自愈列 ────────────────────────────────────

class TestAuditSelfHealColumns:
    def test_new_db_has_both_columns(self, tmp_path):
        AuditLogger(str(tmp_path / "audit.db"))
        conn = sqlite3.connect(tmp_path / "audit.db")
        cols = {
            r[1]
            for r in conn.execute("PRAGMA table_info(compression_batches)").fetchall()
        }
        conn.close()
        assert {"dropped_tool_calls", "accounted_tool_calls"} <= cols

    def test_log_and_get_roundtrip_counts(self, tmp_path):
        audit = AuditLogger(str(tmp_path / "audit.db"))
        audit.log_compression_batch(
            session_id="s1", compression_id="cmp_x", turn_range="in-turn:80",
            summary_preview="", dropped_tool_calls=80, accounted_tool_calls=80,
        )
        rows = audit.get_compression_batches("s1")
        assert len(rows) == 1
        assert rows[0]["dropped_tool_calls"] == 80
        assert rows[0]["accounted_tool_calls"] == 80

    def test_legacy_caller_defaults_to_zero(self, tmp_path):
        """老调用方不传计数 ⇒ 0（纯历史批次口径）."""
        audit = AuditLogger(str(tmp_path / "audit.db"))
        audit.log_compression_batch(
            session_id="s1", compression_id="cmp_hist",
            turn_range="1-5", summary_preview="早期对话",
        )
        row = audit.get_compression_batches("s1")[0]
        assert row["dropped_tool_calls"] == 0
        assert row["accounted_tool_calls"] == 0

    def test_old_db_without_columns_self_heals(self, tmp_path):
        """0.9.1 的 audit.db（无两列）→ 构造 AuditLogger 自动补列，旧行按 0."""
        db = tmp_path / "audit.db"
        conn = sqlite3.connect(db)
        conn.executescript(_OLD_COMPRESSION_BATCHES_SCHEMA)
        conn.execute(
            "INSERT INTO compression_batches "
            "(session_id, compression_id, turn_range, summary_preview, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("s1", "cmp_old", "1-3", "旧摘要", 1700000000.0),
        )
        conn.commit()
        conn.close()

        audit = AuditLogger(str(db))  # 自愈：幂等 ALTER TABLE ADD COLUMN
        cols = {
            r[1]
            for r in sqlite3.connect(db)
            .execute("PRAGMA table_info(compression_batches)")
            .fetchall()
        }
        assert {"dropped_tool_calls", "accounted_tool_calls"} <= cols

        rows = audit.get_compression_batches("s1")
        assert len(rows) == 1
        assert rows[0]["compression_id"] == "cmp_old"
        assert rows[0]["dropped_tool_calls"] == 0, "旧行缺列 ⇒ 0（纯历史批次）"
        assert rows[0]["accounted_tool_calls"] == 0

        # 自愈后可正常写入新批次（带计数）
        audit.log_compression_batch(
            session_id="s1", compression_id="cmp_new",
            dropped_tool_calls=3, accounted_tool_calls=3,
        )
        rows = audit.get_compression_batches("s1")
        assert [r["compression_id"] for r in rows] == ["cmp_old", "cmp_new"]
        assert rows[1]["dropped_tool_calls"] == 3

    def test_self_heal_is_idempotent(self, tmp_path):
        db = str(tmp_path / "audit.db")
        AuditLogger(db)
        AuditLogger(db)
        AuditLogger(db)
        conn = sqlite3.connect(db)
        cols = [
            r[1]
            for r in conn.execute("PRAGMA table_info(compression_batches)").fetchall()
        ]
        conn.close()
        assert cols.count("dropped_tool_calls") == 1
        assert cols.count("accounted_tool_calls") == 1

    @pytest.mark.parametrize("bad", [-5, "abc", None, 3.7, True])
    def test_counts_sanitized(self, tmp_path, bad):
        audit = AuditLogger(str(tmp_path / "audit.db"))
        audit.log_compression_batch(
            session_id="s1", compression_id="cmp_bad",
            dropped_tool_calls=bad, accounted_tool_calls=-1,
        )
        row = audit.get_compression_batches("s1")[0]
        assert row["dropped_tool_calls"] >= 0
        assert row["accounted_tool_calls"] == 0
        if isinstance(bad, str):
            assert row["dropped_tool_calls"] == 0
        elif isinstance(bad, bool):
            assert row["dropped_tool_calls"] == 1
        elif bad is None:
            assert row["dropped_tool_calls"] == 0
        elif isinstance(bad, float):
            assert row["dropped_tool_calls"] == 3

    def test_get_batches_without_columns_like_dict_tolerated(self):
        """forward-compatible：字典里缺键（旧审计行的模拟）⇒ 0."""
        result = check_in_turn_tool_accounting(
            [{"compression_id": "cmp_old", "turn_range": "1-3"}]
        )
        assert result.is_ok
        assert result.check_type == "in_turn_tool_accounting"


# ── 2. comparator 纯函数 ──────────────────────────────────

class TestCheckInTurnToolAccounting:
    def test_no_batches_ok(self):
        result = check_in_turn_tool_accounting([])
        assert result.is_ok
        assert result.check_type == "in_turn_tool_accounting"

    def test_none_batches_ok(self):
        assert check_in_turn_tool_accounting(None).is_ok

    def test_pure_history_batch_no_warning(self):
        """纯历史批次（dropped=0）不新增告警 —— 即便 prompt 里没有账本区."""
        result = check_in_turn_tool_accounting(
            [{"dropped_tool_calls": 0, "accounted_tool_calls": 0}],
            system_prompt=_summary_only_prompt(),
        )
        assert result.is_ok

    def test_full_accounting_ok(self):
        """账本完整且计数一致 → 通过（验收：有完整账本且计数一致）."""
        result = check_in_turn_tool_accounting(
            [{
                "compression_id": "cmp_1", "turn_range": "in-turn:80",
                "dropped_tool_calls": 80, "accounted_tool_calls": 80,
            }],
            system_prompt=_ledger_prompt(80),
        )
        assert result.is_ok, result.detail
        assert "80" in result.detail

    def test_shortfall_mismatch_even_with_ledger_present(self):
        """丢弃 80 但账本只交代 6 → mismatch + 标识 in_turn_tool_history_dropped."""
        result = check_in_turn_tool_accounting(
            [{
                "compression_id": "cmp_1", "turn_range": "in-turn:80",
                "dropped_tool_calls": 80, "accounted_tool_calls": 6,
            }],
            system_prompt=_ledger_prompt(6),
        )
        assert result.status == "mismatch"
        assert IN_TURN_DROPPED_KIND in result.detail
        assert result.mismatches
        assert result.mismatches[0]["kind"] == IN_TURN_DROPPED_KIND
        assert result.mismatches[0]["missing"] == 74

    def test_zero_accounted_mismatch(self):
        """丢弃 80 且完全没有账本条目 → mismatch."""
        result = check_in_turn_tool_accounting(
            [{"dropped_tool_calls": 80, "accounted_tool_calls": 0}],
            system_prompt=_summary_only_prompt(),
        )
        assert result.status == "mismatch"
        kinds = {m["kind"] for m in result.mismatches}
        assert IN_TURN_DROPPED_KIND in kinds
        assert IN_TURN_LEDGER_MISSING_KIND in kinds

    def test_ledger_missing_mismatch(self):
        """计数看似一致，但 system 提示里没有账本区块 → in_turn_ledger_missing."""
        result = check_in_turn_tool_accounting(
            [{
                "compression_id": "cmp_1",
                "dropped_tool_calls": 80, "accounted_tool_calls": 80,
            }],
            system_prompt=_summary_only_prompt(),
        )
        assert result.status == "mismatch"
        assert IN_TURN_LEDGER_MISSING_KIND in result.detail
        kinds = [m["kind"] for m in result.mismatches]
        assert kinds == [IN_TURN_LEDGER_MISSING_KIND]

    def test_plain_prompt_no_persistent_false_alarm(self):
        """跨 run：prompt 里没有任何压缩产物 → 不拿旧批次要求账本标记（防常驻误报）."""
        result = check_in_turn_tool_accounting(
            [{"dropped_tool_calls": 80, "accounted_tool_calls": 80}],
            system_prompt="你是助手。",
        )
        assert result.status == "ok", result.detail

    def test_system_prompt_none_skips_marker_check(self):
        """调用方没传 system prompt ⇒ 不判账本区块（但计数守恒照查）."""
        ok = check_in_turn_tool_accounting(
            [{"dropped_tool_calls": 80, "accounted_tool_calls": 80}],
            system_prompt=None,
        )
        assert ok.status == "ok"
        bad = check_in_turn_tool_accounting(
            [{"dropped_tool_calls": 80, "accounted_tool_calls": 0}],
            system_prompt=None,
        )
        assert bad.status == "mismatch"
        assert IN_TURN_DROPPED_KIND in bad.detail

    def test_ledger_only_prompt_ok(self):
        """只有账本区（纯回合内压缩、无历史摘要）→ 通过."""
        prompt = f"{ACTION_LEDGER_HEADER}{ACTION_LEDGER_INTRO}- #1 terminal · ok"
        result = check_in_turn_tool_accounting(
            [{"dropped_tool_calls": 1, "accounted_tool_calls": 1}],
            system_prompt=prompt,
        )
        assert result.status == "ok", result.detail

    def test_markers_match_single_source(self):
        """marker 常量必须与真源一致（compressor / loop 各一处）."""
        assert ACTION_LEDGER_MARKER in ACTION_LEDGER_HEADER
        assert HISTORY_SUMMARY_MARKER == _HISTORY_SUMMARY_HEADER.strip()

    def test_run_all_checks_includes_by_default(self):
        results = run_all_checks(
            [{"role": "user", "content": "hi"}],
            [],
            compression_batches=[{"dropped_tool_calls": 80, "accounted_tool_calls": 0}],
            system_prompt=_summary_only_prompt(),
        )
        types = [r.check_type for r in results]
        assert "in_turn_tool_accounting" in types
        status, detail = summarize(results)
        assert status == "mismatch"
        assert IN_TURN_DROPPED_KIND in detail

    def test_run_all_checks_can_disable(self):
        results = run_all_checks(
            [{"role": "user", "content": "hi"}],
            [],
            compression_batches=[{"dropped_tool_calls": 80, "accounted_tool_calls": 0}],
            system_prompt=_summary_only_prompt(),
            enable_in_turn_tool_accounting=False,
        )
        assert "in_turn_tool_accounting" not in [r.check_type for r in results]

    def test_turn_step_pairing_untouched(self):
        """新校验不改 turn_step_pairing 的原职责：86→6 后它照旧只数剩余配对."""
        messages = [{"role": "user", "content": "do it"}]
        for i in range(6):
            messages.append({
                "role": "assistant",
                "content": [_tool_use(f"keep{i}")],
            })
            messages.append({
                "role": "user",
                "content": [_tool_result(f"keep{i}")],
            })
        results = run_all_checks(
            messages,
            [],
            compression_batches=[{
                "compression_id": "cmp_582", "dropped_tool_calls": 80,
                "accounted_tool_calls": 0,
            }],
            system_prompt=_summary_only_prompt(),
        )
        by_type = {r.check_type: r for r in results}
        assert by_type["turn_step_pairing"].status == "ok", "配对仍只看剩余 messages"
        # 但整体不再假绿
        assert by_type["in_turn_tool_accounting"].status == "mismatch"
        assert summarize(results)[0] == "mismatch"

    # ── 跨 run 误报回归（0.9.2 · #582-fix）──────────────────
    # 场景：run A 发生过回合内压缩（旧批次 dropped=80 / accounted=80）；
    # run B 只做了纯历史压缩（新批次 dropped=0），system 提示有历史摘要但
    # 当前 run 没有动作账本；旧批次仍在 compression_batches 里 ⇒ 旧实现
    # 误报 in_turn_ledger_missing。现在只按**当前批次**判定该告警。

    def test_cross_run_old_in_turn_plus_pure_history_current_ok(self):
        """旧 in-turn 批次 + 当前 run 纯历史批次（有历史摘要无账本）→ ok."""
        batches = [
            {
                "compression_id": "cmp_runA", "turn_range": "in-turn:80",
                "dropped_tool_calls": 80, "accounted_tool_calls": 80,
            },
            {
                "compression_id": "cmp_runB", "turn_range": "1-12",
                "dropped_tool_calls": 0, "accounted_tool_calls": 0,
            },
        ]
        result = check_in_turn_tool_accounting(
            batches,
            system_prompt=_summary_only_prompt(),
            current_compression_id="cmp_runB",
        )
        assert result.status == "ok", result.detail
        assert IN_TURN_LEDGER_MISSING_KIND not in result.detail

    def test_current_in_turn_batch_still_requires_ledger(self):
        """当前批次本身是 in-turn（dropped>0）且无账本 → 仍 in_turn_ledger_missing."""
        batches = [
            {
                "compression_id": "cmp_runA",
                "dropped_tool_calls": 80, "accounted_tool_calls": 80,
            },
            {
                "compression_id": "cmp_runB",
                "dropped_tool_calls": 80, "accounted_tool_calls": 80,
            },
        ]
        result = check_in_turn_tool_accounting(
            batches,
            system_prompt=_summary_only_prompt(),
            current_compression_id="cmp_runB",
        )
        assert result.status == "mismatch"
        kinds = [m["kind"] for m in result.mismatches]
        assert kinds == [IN_TURN_LEDGER_MISSING_KIND]
        assert result.mismatches[0]["compression_id"] == "cmp_runB"
        assert result.mismatches[0]["dropped_tool_calls"] == 80

    def test_current_compression_id_empty_skips_ledger_check(self):
        """当前 run 没有压缩批次（current id 给 ""）→ 旧 in-turn 批次不触发账本缺失."""
        result = check_in_turn_tool_accounting(
            [{
                "compression_id": "cmp_runA",
                "dropped_tool_calls": 80, "accounted_tool_calls": 80,
            }],
            system_prompt=_summary_only_prompt(),
            current_compression_id="",
        )
        assert result.status == "ok", result.detail

    def test_old_batch_count_shortfall_still_checked(self):
        """旧批次仍查计数守恒（accounted<dropped）—— 只是不要求当前 run 的账本."""
        result = check_in_turn_tool_accounting(
            [{
                "compression_id": "cmp_runA",
                "dropped_tool_calls": 80, "accounted_tool_calls": 6,
            }],
            system_prompt=_summary_only_prompt(),
            current_compression_id="cmp_runB_pure",
        )
        assert result.status == "mismatch"
        kinds = {m["kind"] for m in result.mismatches}
        assert kinds == {IN_TURN_DROPPED_KIND}


# ── 3. ContextChecker 装配集成 ────────────────────────────

class TestContextCheckerAccounting:
    def test_full_ledger_ok(self, tmp_path):
        """完整账本 + 计数一致 → checker 通过（且落 in_turn_tool_accounting 行）."""
        runtime = _runtime_db(tmp_path)
        audit = AuditLogger(str(tmp_path / "audit.db"))
        audit.log_compression_batch(
            session_id="s1", compression_id="cmp_ok", turn_range="in-turn:80",
            dropped_tool_calls=80, accounted_tool_calls=80,
        )
        checker = ContextChecker(audit_logger=audit, runtime_db_path=runtime)
        result = checker.check_before_chat(
            session_id="s1", turn=2,
            messages=[{"role": "user", "content": "hi"}],
            system_prompt=_ledger_prompt(80),
            user_message="hi",
        )
        assert result.status == "ok", result.detail
        rows = [
            r for r in audit.get_context_checks("s1")
            if r["check_type"] == "in_turn_tool_accounting"
        ]
        assert len(rows) == 1 and rows[0]["status"] == "ok"

    def test_checker_reads_counts_written_by_loop(self, tmp_path):
        """loop 先落批次（带计数），checker 读到同一批次 → 不重复、不遗漏、报 mismatch."""
        runtime = _runtime_db(tmp_path)
        audit = AuditLogger(str(tmp_path / "audit.db"))
        audit.log_compression_batch(
            session_id="s1", compression_id="cmp_582", turn_range="in-turn:80",
            dropped_tool_calls=80, accounted_tool_calls=0,
        )
        checker = ContextChecker(audit_logger=audit, runtime_db_path=runtime)
        # ctx.compression 指向同一 compression_id ⇒ checker 不得再插一条
        comp = type("C", (), {
            "compression_id": "cmp_582", "turn_range": "in-turn:80", "summary": "",
            "dropped_tool_calls": 80, "accounted_tool_calls": 0,
        })()
        ctx = type("Ctx", (), {"compression": comp})()
        result = checker.check_before_chat(
            session_id="s1", turn=2,
            messages=[{"role": "user", "content": "hi"}],
            system_prompt=_summary_only_prompt(),
            user_message="hi",
            ctx=ctx,
        )
        assert result.status == "mismatch"
        assert IN_TURN_DROPPED_KIND in result.detail
        assert IN_TURN_LEDGER_MISSING_KIND in result.detail
        batches = audit.get_compression_batches("s1")
        assert len(batches) == 1, "同一 compression_id 不重复落账"
        assert batches[0]["dropped_tool_calls"] == 80
        assert batches[0]["accounted_tool_calls"] == 0

    def test_checker_records_batch_with_counts_when_loop_did_not(self, tmp_path):
        """loop 没落账（直接构造 checker 的调用方）→ checker 落账时把计数一起写入."""
        runtime = _runtime_db(tmp_path)
        audit = AuditLogger(str(tmp_path / "audit.db"))
        checker = ContextChecker(audit_logger=audit, runtime_db_path=runtime)
        comp = type("C", (), {
            "compression_id": "cmp_direct", "turn_range": "in-turn:80", "summary": "",
            "dropped_tool_calls": 80, "accounted_tool_calls": 80,
        })()
        ctx = type("Ctx", (), {"compression": comp})()
        result = checker.check_before_chat(
            session_id="s1", turn=1,
            messages=[{"role": "user", "content": "hi"}],
            system_prompt=_summary_only_prompt(),
            user_message="hi",
            ctx=ctx,
        )
        assert result.status == "mismatch"
        assert IN_TURN_LEDGER_MISSING_KIND in result.detail
        rows = audit.get_compression_batches("s1")
        assert len(rows) == 1
        assert rows[0]["compression_id"] == "cmp_direct"
        assert rows[0]["dropped_tool_calls"] == 80
        assert rows[0]["accounted_tool_calls"] == 80
        assert rows[0]["summary_preview"] == ""

    def test_checker_86_to_6_no_longer_false_green(self, tmp_path):
        """#582 复现：86 次调用裁掉 80，账本缺失 ⇒ 整体 mismatch（不再假绿）."""
        runtime = _runtime_db(tmp_path)
        audit = AuditLogger(str(tmp_path / "audit.db"))
        audit.log_compression_batch(
            session_id="s582", compression_id="cmp_582", turn_range="in-turn:80",
            dropped_tool_calls=80, accounted_tool_calls=0,
        )
        messages = [{"role": "user", "content": "把 86 步都做完"}]
        for i in range(6):
            messages.append({"role": "assistant", "content": [_tool_use(f"t{i}")]})
            messages.append({"role": "user", "content": [_tool_result(f"t{i}")]})
        checker = ContextChecker(audit_logger=audit, runtime_db_path=runtime)
        result = checker.check_before_chat(
            session_id="s582", turn=7,
            messages=messages,
            system_prompt=_summary_only_prompt(),
            user_message="把 86 步都做完",
        )
        assert result.status == "mismatch"
        assert IN_TURN_DROPPED_KIND in result.detail
        # mismatch 明细通过 CheckResult 暴露（含 80/0 计数）
        kinds = {m.get("kind") for m in (result.mismatches or [])}
        assert IN_TURN_DROPPED_KIND in kinds

    def test_old_audit_db_no_columns_no_false_alarm(self, tmp_path):
        """旧 audit DB（无新列）→ 自愈补列 + 旧批次按 0 ⇒ 不误报（验收）."""
        runtime = _runtime_db(tmp_path)
        db = tmp_path / "audit.db"
        conn = sqlite3.connect(db)
        conn.executescript(_OLD_COMPRESSION_BATCHES_SCHEMA)
        conn.execute(
            "INSERT INTO compression_batches "
            "(session_id, compression_id, turn_range, summary_preview, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("s_old", "cmp_old", "1-3", "早期对话", 1700000000.0),
        )
        conn.commit()
        conn.close()

        audit = AuditLogger(str(db))
        checker = ContextChecker(audit_logger=audit, runtime_db_path=runtime)
        result = checker.check_before_chat(
            session_id="s_old", turn=4,
            messages=[{"role": "user", "content": "hi"}],
            system_prompt=_summary_only_prompt(),
            user_message="hi",
        )
        assert result.status == "ok", result.detail
        assert "in_turn_tool_accounting: ok" in result.detail, "旧批次按 0 ⇒ 本项 ok"

    def test_disable_flag_no_row(self, tmp_path):
        runtime = _runtime_db(tmp_path)
        audit = AuditLogger(str(tmp_path / "audit.db"))
        audit.log_compression_batch(
            session_id="s1", compression_id="cmp_582",
            dropped_tool_calls=80, accounted_tool_calls=0,
        )
        checker = ContextChecker(
            audit_logger=audit, runtime_db_path=runtime,
            enable_in_turn_tool_accounting=False,
        )
        result = checker.check_before_chat(
            session_id="s1", turn=2,
            messages=[{"role": "user", "content": "hi"}],
            system_prompt=_summary_only_prompt(),
            user_message="hi",
        )
        assert "in_turn_tool_accounting" not in result.detail
        rows = [
            r for r in audit.get_context_checks("s1")
            if r["check_type"] == "in_turn_tool_accounting"
        ]
        assert rows == []

    # ── 跨 run 误报回归（0.9.2 · #582-fix）──────────────────

    def test_cross_run_old_in_turn_plus_pure_history_current_ok(self, tmp_path):
        """回归：run A 旧 in-turn 批次 + run B 纯历史批次（有摘要无账本）→ 不误报.

        run A：回合内压缩 dropped=80/accounted=80（旧批次留在 compression_batches）；
        run B：纯历史压缩 dropped=0（当前 ctx.compression），system 提示只有历史
        摘要、当前 run 没有动作账本 ⇒ 必须 ok（旧实现误报 in_turn_ledger_missing）。
        """
        runtime = _runtime_db(tmp_path)
        audit = AuditLogger(str(tmp_path / "audit.db"))
        audit.log_compression_batch(
            session_id="s1", compression_id="cmp_runA", turn_range="in-turn:80",
            dropped_tool_calls=80, accounted_tool_calls=80,
        )
        comp = type("C", (), {
            "compression_id": "cmp_runB", "turn_range": "1-12",
            "summary": "历史摘要正文",
            "dropped_tool_calls": 0, "accounted_tool_calls": 0,
        })()
        ctx = type("Ctx", (), {"compression": comp})()
        checker = ContextChecker(audit_logger=audit, runtime_db_path=runtime)
        result = checker.check_before_chat(
            session_id="s1", turn=3,
            messages=[{"role": "user", "content": "hi"}],
            system_prompt=_summary_only_prompt(),
            user_message="hi",
            ctx=ctx,
        )
        assert result.status == "ok", result.detail
        assert "in_turn_tool_accounting: ok" in result.detail
        rows = [
            r for r in audit.get_context_checks("s1")
            if r["check_type"] == "in_turn_tool_accounting"
        ]
        assert len(rows) == 1 and rows[0]["status"] == "ok"
        batches = audit.get_compression_batches("s1")
        assert [b["compression_id"] for b in batches] == ["cmp_runA", "cmp_runB"]

    def test_current_in_turn_batch_without_ledger_still_mismatch(self, tmp_path):
        """对照：当前批次（ctx.compression）是 in-turn 且无账本 → 仍 mismatch."""
        runtime = _runtime_db(tmp_path)
        audit = AuditLogger(str(tmp_path / "audit.db"))
        audit.log_compression_batch(
            session_id="s1", compression_id="cmp_runA", turn_range="in-turn:80",
            dropped_tool_calls=80, accounted_tool_calls=80,
        )
        comp = type("C", (), {
            "compression_id": "cmp_runB", "turn_range": "in-turn:40",
            "summary": "", "dropped_tool_calls": 40, "accounted_tool_calls": 40,
        })()
        ctx = type("Ctx", (), {"compression": comp})()
        checker = ContextChecker(audit_logger=audit, runtime_db_path=runtime)
        result = checker.check_before_chat(
            session_id="s1", turn=3,
            messages=[{"role": "user", "content": "hi"}],
            system_prompt=_summary_only_prompt(),
            user_message="hi",
            ctx=ctx,
        )
        assert result.status == "mismatch"
        assert IN_TURN_LEDGER_MISSING_KIND in result.detail
        assert IN_TURN_DROPPED_KIND not in result.detail, "计数守恒没问题，只缺账本"
        kinds = [m["kind"] for m in result.mismatches]
        assert kinds == [IN_TURN_LEDGER_MISSING_KIND]
        assert result.mismatches[0]["compression_id"] == "cmp_runB"
        assert result.mismatches[0]["dropped_tool_calls"] == 40

    def test_ctx_without_compression_skips_ledger_check(self, tmp_path):
        """本次 run 没有压缩（ctx.compression 为空）→ 旧批次不要求当前 run 的账本."""
        runtime = _runtime_db(tmp_path)
        audit = AuditLogger(str(tmp_path / "audit.db"))
        audit.log_compression_batch(
            session_id="s1", compression_id="cmp_runA", turn_range="in-turn:80",
            dropped_tool_calls=80, accounted_tool_calls=80,
        )
        ctx = type("Ctx", (), {"compression": None})()
        checker = ContextChecker(audit_logger=audit, runtime_db_path=runtime)
        result = checker.check_before_chat(
            session_id="s1", turn=4,
            messages=[{"role": "user", "content": "hi"}],
            system_prompt=_summary_only_prompt(),
            user_message="hi",
            ctx=ctx,
        )
        assert result.status == "ok", result.detail
        assert "in_turn_tool_accounting: ok" in result.detail

    def test_run_all_checks_forwards_current_compression_id(self):
        """run_all_checks 把 current_compression_id 透传给账本守恒校验."""
        batches = [
            {
                "compression_id": "cmp_runA",
                "dropped_tool_calls": 80, "accounted_tool_calls": 80,
            },
            {
                "compression_id": "cmp_runB",
                "dropped_tool_calls": 0, "accounted_tool_calls": 0,
            },
        ]
        results = run_all_checks(
            [{"role": "user", "content": "hi"}],
            [],
            compression_batches=batches,
            system_prompt=_summary_only_prompt(),
            current_compression_id="cmp_runB",
        )
        by_type = {r.check_type: r for r in results}
        assert by_type["in_turn_tool_accounting"].status == "ok", (
            by_type["in_turn_tool_accounting"].detail
        )
        # 不传（None）⇒ 历史口径：旧批次仍触发账本缺失（既有 31 例的形态）
        legacy = run_all_checks(
            [{"role": "user", "content": "hi"}],
            [],
            compression_batches=batches,
            system_prompt=_summary_only_prompt(),
        )
        legacy_by_type = {r.check_type: r for r in legacy}
        assert legacy_by_type["in_turn_tool_accounting"].status == "mismatch"
