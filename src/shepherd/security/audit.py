"""Three-tier audit logging for Shepherd agent operations.

Design (v2.2 Ch7):
  Tier 1 (Security Audit)  — tool calls + approval events + permission violations
  Tier 2 (Decision Audit)  — LLM decision summaries + context snapshots
  Tier 3 (Ops Metrics)     — token/latency aggregation

All tiers stored in a single SQLite database. Schema designed for:
- Fast inserts (no foreign keys on hot path)
- Time-range queries (indexed timestamps)
- Cross-tier correlation via session_id
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Optional


def _non_negative_int(value: Any) -> int:
    """把计数值归一成「非负整数」（None / 非法 / 负数 ⇒ 0）· Non-negative int.

    0.9.2 · #582 的两个守恒计数（``dropped_tool_calls`` / ``accounted_tool_calls``）
    只接受非负整数：旧行（缺列 / NULL）、老调用方（不传）一律归 0 = 纯历史批次，
    checker 不会因缺列或脏值误报。
    """
    if value is None or isinstance(value, bool):
        return int(value) if isinstance(value, bool) else 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


class AuditLogger:
    """SQLite-backed three-tier audit logger.

    Usage:
        logger = AuditLogger("audit.db")
        logger.log_tool_call(session_id="s1", tool_name="terminal",
                             params={"command": "ls"}, risk_level="safe_write",
                             approved=True, approved_by="smart_workspace")
        logger.log_decision(session_id="s1", turn=3, decision_type="tool_choice",
                            summary="Chose terminal to list files",
                            context_snapshot="...")
        logger.log_metrics(session_id="s1", tokens_in=1500, tokens_out=200,
                           latency_ms=1200, tool_calls=2)
    """

    def __init__(self, db_path: str = "audit.db") -> None:
        self.db_path = db_path
        self._init_db()

    # ── Schema ───────────────────────────────────────────────────────

    def _init_db(self) -> None:
        conn = sqlite3.connect(self.db_path)
        conn.executescript("""
            -- Tier 1: Security Audit — every tool invocation + approval event
            CREATE TABLE IF NOT EXISTS tool_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL DEFAULT '',
                tool_name TEXT NOT NULL,
                params_json TEXT NOT NULL DEFAULT '{}',
                risk_level TEXT NOT NULL DEFAULT 'unknown',
                approved INTEGER NOT NULL DEFAULT 0,
                approved_by TEXT NOT NULL DEFAULT '',
                duration_ms REAL,
                result_preview TEXT DEFAULT '',
                error_msg TEXT DEFAULT '',
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_tool_audit_session
                ON tool_audit(session_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_tool_audit_risk
                ON tool_audit(risk_level, approved);

            -- Tier 2: Decision Audit — LLM decision summaries
            CREATE TABLE IF NOT EXISTS decision_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL DEFAULT '',
                turn_number INTEGER NOT NULL DEFAULT 0,
                decision_type TEXT NOT NULL DEFAULT 'unknown',
                summary TEXT NOT NULL DEFAULT '',
                context_snapshot TEXT DEFAULT '',
                model_name TEXT DEFAULT '',
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_decision_audit_session
                ON decision_audit(session_id, created_at);

            -- Tier 3: Operations Metrics — aggregated per-turn/per-session
            CREATE TABLE IF NOT EXISTS ops_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL DEFAULT '',
                turn_number INTEGER,
                tokens_in INTEGER DEFAULT 0,
                tokens_out INTEGER DEFAULT 0,
                latency_ms REAL DEFAULT 0,
                tool_calls_count INTEGER DEFAULT 0,
                model_name TEXT DEFAULT '',
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_ops_metrics_session
                ON ops_metrics(session_id, created_at);

            -- Pending approvals (used by ApprovalEngine)
            CREATE TABLE IF NOT EXISTS pending_approvals (
                id TEXT PRIMARY KEY,
                tool_name TEXT NOT NULL,
                params_json TEXT NOT NULL,
                risk_level TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at REAL NOT NULL,
                resolved_at REAL,
                resolved_by TEXT
            );

            -- Tier 4: Context Integrity Check (P1: model-visible means logged)
            -- 每次 LLM 请求 1 条校验结果；mismatch 用于发现上下文泄漏/重复注入/丢失
            CREATE TABLE IF NOT EXISTS context_check (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL DEFAULT '',
                turn_number INTEGER NOT NULL DEFAULT 0,
                check_type TEXT NOT NULL DEFAULT 'completeness',
                status TEXT NOT NULL DEFAULT 'ok',
                detail TEXT DEFAULT '',
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_context_check_session
                ON context_check(session_id, created_at);

            -- Compression batch ledger — 压缩批次记录（规则 B 校验依据）
            -- 每次压缩发生 1 条：turn_range + compression_id 证明被裁剪轮次确实被摘要化
            --
            -- 0.9.2 · #582 新增两列（checker 的 ``in_turn_tool_accounting`` 守恒依据）：
            --   dropped_tool_calls   = 本批次被裁掉的**回合内** tool_use 数量
            --   accounted_tool_calls = 实际写入动作账本的条目数量
            -- 老库（无这两列）走 :meth:`_self_heal_compression_batch_columns` 的
            -- 幂等 ``ALTER TABLE ADD COLUMN`` 补列；旧行按 0 处理（纯历史批次）。
            -- 不占 flow / runtime 迁移号：audit.db 一直用自愈 DDL。
            CREATE TABLE IF NOT EXISTS compression_batches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL DEFAULT '',
                compression_id TEXT NOT NULL DEFAULT '',
                turn_range TEXT DEFAULT '',
                summary_preview TEXT DEFAULT '',
                dropped_tool_calls INTEGER NOT NULL DEFAULT 0,
                accounted_tool_calls INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_compression_batches_session
                ON compression_batches(session_id, created_at);

            -- Hook 审计（内核 pre/post tool hooks · docs/design/agent-hooks.md）
            -- 🔴 只记元数据 / 摘要 / 截断后的原因：**禁止** tool_input、result 原文。
            CREATE TABLE IF NOT EXISTS hook_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL DEFAULT '',
                profile TEXT NOT NULL DEFAULT '',
                hook_id TEXT NOT NULL DEFAULT '',
                event TEXT NOT NULL DEFAULT '',
                tool_name TEXT NOT NULL DEFAULT '',
                decision TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT '',
                exit_code INTEGER,
                duration_ms REAL,
                args_digest TEXT DEFAULT '',
                result_digest TEXT DEFAULT '',
                error_type TEXT DEFAULT '',
                message_preview TEXT DEFAULT '',
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_hook_audit_session
                ON hook_audit(session_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_hook_audit_hook
                ON hook_audit(hook_id, created_at);
        """)
        self._self_heal_compression_batch_columns(conn)
        conn.commit()
        conn.close()

    def _self_heal_compression_batch_columns(self, conn: sqlite3.Connection) -> None:
        """老库自愈：``compression_batches`` 补 0.9.2 的两个守恒计数列（幂等）.

        audit.db 不用迁移号，一律「建表带列 + ``PRAGMA table_info`` 检测后
        ``ALTER TABLE ADD COLUMN``」。带 ``DEFAULT 0`` ⇒ 旧行自动视为
        「没有回合内丢弃」的纯历史批次，checker 不会因缺列误报
        （0.9.2 · #582）。
        """
        columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(compression_batches)").fetchall()
        }
        if "dropped_tool_calls" not in columns:
            conn.execute(
                "ALTER TABLE compression_batches "
                "ADD COLUMN dropped_tool_calls INTEGER NOT NULL DEFAULT 0"
            )
        if "accounted_tool_calls" not in columns:
            conn.execute(
                "ALTER TABLE compression_batches "
                "ADD COLUMN accounted_tool_calls INTEGER NOT NULL DEFAULT 0"
            )

    # ── Tier 1: Security Audit ───────────────────────────────────────

    def log_tool_call(
        self,
        *,
        session_id: str = "",
        tool_name: str,
        params: dict[str, Any],
        risk_level: str = "unknown",
        approved: bool = True,
        approved_by: str = "",
        duration_ms: Optional[float] = None,
        result_preview: str = "",
        error_msg: str = "",
    ) -> int:
        """Record a tool invocation in the security audit trail.

        Returns the row id.
        """
        conn = sqlite3.connect(self.db_path)
        cursor = conn.execute(
            """INSERT INTO tool_audit
               (session_id, tool_name, params_json, risk_level,
                approved, approved_by, duration_ms, result_preview, error_msg, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                session_id,
                tool_name,
                json.dumps(params, ensure_ascii=False),
                risk_level,
                1 if approved else 0,
                approved_by,
                duration_ms,
                result_preview[:500] if result_preview else "",
                error_msg[:500] if error_msg else "",
                time.time(),
            ),
        )
        row_id = cursor.lastrowid
        conn.commit()
        conn.close()
        return row_id or 0

    # ── Tier 2: Decision Audit ───────────────────────────────────────

    def log_decision(
        self,
        *,
        session_id: str = "",
        turn_number: int = 0,
        decision_type: str = "unknown",
        summary: str = "",
        context_snapshot: str = "",
        model_name: str = "",
    ) -> int:
        """Record an LLM decision for audit trail.

        decision_type examples: 'tool_choice', 'text_response', 'clarification',
        'error_handling', 'approval_required'.
        """
        conn = sqlite3.connect(self.db_path)
        cursor = conn.execute(
            """INSERT INTO decision_audit
               (session_id, turn_number, decision_type, summary,
                context_snapshot, model_name, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                session_id,
                turn_number,
                decision_type,
                summary[:2000] if summary else "",
                context_snapshot[:5000] if context_snapshot else "",
                model_name,
                time.time(),
            ),
        )
        row_id = cursor.lastrowid
        conn.commit()
        conn.close()
        return row_id or 0

    # ── Tier 3: Operations Metrics ───────────────────────────────────

    def log_metrics(
        self,
        *,
        session_id: str = "",
        turn_number: Optional[int] = None,
        tokens_in: int = 0,
        tokens_out: int = 0,
        latency_ms: float = 0,
        tool_calls_count: int = 0,
        model_name: str = "",
    ) -> int:
        """Record operational metrics for a turn or session."""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.execute(
            """INSERT INTO ops_metrics
               (session_id, turn_number, tokens_in, tokens_out,
                latency_ms, tool_calls_count, model_name, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                session_id,
                turn_number,
                tokens_in,
                tokens_out,
                latency_ms,
                tool_calls_count,
                model_name,
                time.time(),
            ),
        )
        row_id = cursor.lastrowid
        conn.commit()
        conn.close()
        return row_id or 0

    # ── Query helpers ────────────────────────────────────────────────

    def get_session_tool_calls(self, session_id: str, limit: int = 100) -> list[dict]:
        """Get all tool calls for a session (most recent first)."""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT * FROM tool_audit WHERE session_id = ?
               ORDER BY created_at DESC LIMIT ?""",
            (session_id, limit),
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def get_tool_logs(self, session_id: str, limit: int = 100) -> list[dict]:
        """Get all tool calls for a session, oldest first (时间正序).

        Structured records: tool_name / params_json / duration_ms /
        result_preview / error_msg / created_at / session_id.
        """
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT * FROM tool_audit WHERE session_id = ?
               ORDER BY created_at ASC LIMIT ?""",
            (session_id, limit),
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def get_tool_log(
        self, session_id: str, tool_name: Optional[str] = None
    ) -> Optional[dict]:
        """Get a single tool call record for a session (most recent by default).

        Args:
            session_id: The session to query.
            tool_name: Optional filter — return the most recent call of this tool.

        Returns:
            The matching record dict, or None if not found.
        """
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        if tool_name:
            row = conn.execute(
                """SELECT * FROM tool_audit WHERE session_id = ? AND tool_name = ?
                   ORDER BY created_at DESC LIMIT 1""",
                (session_id, tool_name),
            ).fetchone()
        else:
            row = conn.execute(
                """SELECT * FROM tool_audit WHERE session_id = ?
                   ORDER BY created_at DESC LIMIT 1""",
                (session_id,),
            ).fetchone()
        conn.close()
        return dict(row) if row else None

    def get_rejected_calls(self, limit: int = 50) -> list[dict]:
        """Get recently rejected tool calls (potential security incidents)."""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT * FROM tool_audit WHERE approved = 0
               ORDER BY created_at DESC LIMIT ?""",
            (limit,),
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def get_dangerous_calls(self, limit: int = 50) -> list[dict]:
        """Get recent dangerous-level tool calls."""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT * FROM tool_audit WHERE risk_level = 'dangerous'
               ORDER BY created_at DESC LIMIT ?""",
            (limit,),
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def get_session_metrics(self, session_id: str) -> dict[str, Any]:
        """Aggregate metrics for a session."""
        conn = sqlite3.connect(self.db_path)
        row = conn.execute(
            """SELECT
                COUNT(*) as total_tool_calls,
                SUM(CASE WHEN approved = 0 THEN 1 ELSE 0 END) as rejected_calls,
                SUM(CASE WHEN risk_level = 'dangerous' THEN 1 ELSE 0 END) as dangerous_calls
              FROM tool_audit WHERE session_id = ?""",
            (session_id,),
        ).fetchone()
        metrics_row = conn.execute(
            """SELECT
                SUM(tokens_in) as total_tokens_in,
                SUM(tokens_out) as total_tokens_out,
                AVG(latency_ms) as avg_latency_ms
              FROM ops_metrics WHERE session_id = ?""",
            (session_id,),
        ).fetchone()
        conn.close()
        return {
            "total_tool_calls": row[0] if row else 0,
            "rejected_calls": row[1] if row else 0,
            "dangerous_calls": row[2] if row else 0,
            "total_tokens_in": metrics_row[0] if metrics_row else 0,
            "total_tokens_out": metrics_row[1] if metrics_row else 0,
            "avg_latency_ms": round(metrics_row[2] or 0, 1) if metrics_row else 0,
        }


    # ── Tier 4: Context Integrity Check (P1) ─────────────────────────

    def log_context_check(
        self,
        *,
        session_id: str = "",
        turn_number: int = 0,
        check_type: str = "completeness",
        status: str = "ok",
        detail: str = "",
    ) -> int:
        """Record one LLM-request context-integrity check result.

        check_type examples: 'completeness' (规则 A), 'compression_legality'
        (规则 B), 'reverse_completeness' (规则 C), 'capture' (捕获记录).
        status: 'ok' | 'mismatch' | 'error'.
        """
        conn = sqlite3.connect(self.db_path)
        cursor = conn.execute(
            """INSERT INTO context_check
               (session_id, turn_number, check_type, status, detail, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                session_id,
                turn_number,
                check_type,
                status,
                detail[:2000] if detail else "",
                time.time(),
            ),
        )
        row_id = cursor.lastrowid
        conn.commit()
        conn.close()
        return row_id or 0

    def get_context_checks(
        self, session_id: str = "", limit: int = 200
    ) -> list[dict]:
        """Get context integrity check records.

        Oldest first by default.  Pass *session_id* to filter one session.
        """
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        if session_id:
            rows = conn.execute(
                """SELECT * FROM context_check WHERE session_id = ?
                   ORDER BY created_at ASC LIMIT ?""",
                (session_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT * FROM context_check
                   ORDER BY created_at ASC LIMIT ?""",
                (limit,),
            ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    def count_recent_mismatches(
        self, session_id: str = "", window_seconds: float = 3600.0
    ) -> int:
        """Count mismatch checks in a trailing window (alert escalation)."""
        conn = sqlite3.connect(self.db_path)
        row = conn.execute(
            """SELECT COUNT(*) FROM context_check
               WHERE status = 'mismatch' AND created_at >= ?"""
            + (" AND session_id = ?" if session_id else ""),
            (time.time() - window_seconds,)
            + ((session_id,) if session_id else ()),
        ).fetchone()
        conn.close()
        return row[0] if row else 0

    def log_compression_batch(
        self,
        *,
        session_id: str = "",
        compression_id: str = "",
        turn_range: str = "",
        summary_preview: str = "",
        dropped_tool_calls: int = 0,
        accounted_tool_calls: int = 0,
    ) -> int:
        """Record a compression batch (ledger for Rule B + 0.9.2 ledger accounting).

        Args:
            dropped_tool_calls: 本批次被裁掉的**回合内** tool_use 数量
                （纯历史批次为 0）。负数 / 非整数按 0 处理。
            accounted_tool_calls: 实际写入动作账本的条目数量（与 dropped 一一
                对应才算守恒；checker 的 ``in_turn_tool_accounting`` 用它判等）。
        """
        conn = sqlite3.connect(self.db_path)
        cursor = conn.execute(
            """INSERT INTO compression_batches
               (session_id, compression_id, turn_range, summary_preview,
                dropped_tool_calls, accounted_tool_calls, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                session_id,
                compression_id,
                turn_range,
                summary_preview[:500] if summary_preview else "",
                _non_negative_int(dropped_tool_calls),
                _non_negative_int(accounted_tool_calls),
                time.time(),
            ),
        )
        row_id = cursor.lastrowid
        conn.commit()
        conn.close()
        return row_id or 0

    def get_compression_batches(
        self, session_id: str = "", limit: int = 100
    ) -> list[dict]:
        """Get compression batch ledger records (oldest first).

        旧行缺 ``dropped_tool_calls`` / ``accounted_tool_calls`` 时按 0 返回
        （forward-compatible：0.9.1 及更早的审计行 = 纯历史批次，不告警）。
        """
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        if session_id:
            rows = conn.execute(
                """SELECT * FROM compression_batches WHERE session_id = ?
                   ORDER BY created_at ASC LIMIT ?""",
                (session_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT * FROM compression_batches
                   ORDER BY created_at ASC LIMIT ?""",
                (limit,),
            ).fetchall()
        conn.close()
        out: list[dict] = []
        for r in rows:
            row = dict(r)
            for col in ("dropped_tool_calls", "accounted_tool_calls"):
                row[col] = _non_negative_int(row.get(col))
            out.append(row)
        return out

    # ── Hook audit (kernel pre/post tool hooks) ───────────────────────

    def log_hook(
        self,
        *,
        session_id: str = "",
        profile: str = "",
        hook_id: str = "",
        event: str = "",
        tool_name: str = "",
        decision: str = "",
        status: str = "",
        exit_code: Optional[int] = None,
        duration_ms: Optional[float] = None,
        args_digest: str = "",
        result_digest: str = "",
        error_type: str = "",
        message_preview: str = "",
    ) -> int:
        """Record one hook execution in the hook audit trail.

        🔴 Metadata only: ``args_digest`` / ``result_digest`` are hashes. Raw
        tool arguments or tool results must never be passed in — this table is
        deliberately not a copy of the tool payload (docs/design/agent-hooks.md).
        """
        conn = sqlite3.connect(self.db_path)
        cursor = conn.execute(
            """INSERT INTO hook_audit
               (session_id, profile, hook_id, event, tool_name, decision, status,
                exit_code, duration_ms, args_digest, result_digest, error_type,
                message_preview, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                session_id,
                profile,
                hook_id,
                event,
                tool_name,
                decision,
                status,
                exit_code,
                duration_ms,
                args_digest or "",
                result_digest or "",
                error_type or "",
                message_preview[:200] if message_preview else "",
                time.time(),
            ),
        )
        row_id = cursor.lastrowid
        conn.commit()
        conn.close()
        return row_id or 0

    def get_hook_audit(self, session_id: str = "", limit: int = 200) -> list[dict]:
        """Get hook audit records (oldest first), optionally for one session."""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        if session_id:
            rows = conn.execute(
                """SELECT * FROM hook_audit WHERE session_id = ?
                   ORDER BY created_at ASC LIMIT ?""",
                (session_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT * FROM hook_audit ORDER BY created_at ASC LIMIT ?""",
                (limit,),
            ).fetchall()
        conn.close()
        return [dict(r) for r in rows]


def create_audit_logger(db_path: Optional[str] = None) -> AuditLogger:
    """Create an AuditLogger at the default isolated path.

    Default: ``~/.shepherd/data/audit.db`` — physically separate from
    ``runtime.db`` (messages). Use this factory in production wiring so the
    audit trail never mixes with message storage.

    The default path can be overridden with the ``SHEPHERD_AUDIT_DB_PATH``
    environment variable (mirrors ``SHEPHERD_RUNTIME_DB_PATH``; used by tests
    to keep the audit trail out of production data).

    Args:
        db_path: Override the database file path (mainly for tests).

    Returns:
        A ready-to-use AuditLogger instance (schema created on init).
    """
    import os

    if db_path is None:
        db_path = os.environ.get(
            "SHEPHERD_AUDIT_DB_PATH",
            os.path.expanduser("~/.shepherd/data/audit.db"),
        )
    # Ensure parent dir exists (e.g. ~/.shepherd/data may not exist yet)
    parent = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(parent, exist_ok=True)
    return AuditLogger(db_path)
