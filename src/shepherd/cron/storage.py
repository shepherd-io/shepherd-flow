"""runtime.db 访问原语与 cron schema 自愈 — 调度/交付/执行体共用。

抽出来的原因：结果交付（``cron/delivery.py``）与执行体（``cron/executor.py``）
都需要连接、事务、时间口径与变更审计；若都从 ``scheduler.py`` 取会形成循环导入。
本模块只依赖标准库，谁都可以依赖它。

schema 口径与 ``migrations/010 + 017 + 018`` 保持同步：版本化迁移是「新鲜安装与测试」
的权威，``ensure_schema()`` 让生产 runtime.db（可随时重建、不走 MigrationRunner）
在网关重启时自愈 —— 否则新增列在未迁移的库上会直接报错。

Design: docs/design/scheduling.md
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Iterator

# Database path for cron tables (now in runtime.db)
RUNTIME_DB_PATH = os.path.expanduser("~/.shepherd/data/runtime.db")

# 本框架的时区口径：全仓统一本地时间字符串 "YYYY-MM-DD HH:MM:SS"
_TS_FMT = "%Y-%m-%d %H:%M:%S"


class CronError(Exception):
    """任务定义/操作失败（命令行据此明确报错，不静默入库）。"""


def _get_db_path() -> str:
    return os.path.expanduser(
        os.environ.get("SHEPHERD_RUNTIME_DB_PATH", RUNTIME_DB_PATH)
    )


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_get_db_path(), timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def _tx() -> Iterator[sqlite3.Connection]:
    """事务上下文：成功提交、异常回滚、始终关闭连接。"""
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _now() -> datetime:
    return datetime.now()


def _fmt(ts: datetime) -> str:
    return ts.strftime(_TS_FMT)


# ── Schema 自愈 ────────────────────────────────────────────

_CRON_JOBS_DDL = """
CREATE TABLE IF NOT EXISTS cron_jobs (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    schedule TEXT NOT NULL,
    job_type TEXT NOT NULL,
    owner TEXT,
    skills TEXT,
    prompt TEXT,
    command TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    next_run_at TEXT,
    last_run_at TEXT,
    last_result TEXT,
    run_count INTEGER DEFAULT 0,
    max_runs INTEGER,
    timeout_seconds INTEGER DEFAULT 600,
    running_since TEXT,
    fail_count INTEGER DEFAULT 0,
    last_error TEXT,
    created_by TEXT DEFAULT 'system',
    participation TEXT NOT NULL DEFAULT 'script',
    agent_segment TEXT,
    handoff_format TEXT,
    delivery_target TEXT DEFAULT 'home',
    origin TEXT,
    reaction TEXT NOT NULL DEFAULT 'on_failure',
    wake_budget_per_hour INTEGER DEFAULT 6,
    attention_required INTEGER DEFAULT 0,
    retry_closed_at TEXT,
    created_at TEXT DEFAULT (datetime('now', 'localtime')),
    updated_at TEXT DEFAULT (datetime('now', 'localtime'))
)
"""

_CRON_RUN_LOG_DDL = """
CREATE TABLE IF NOT EXISTS cron_run_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES cron_jobs(id),
    status TEXT NOT NULL,
    started_at TEXT DEFAULT (datetime('now', 'localtime')),
    completed_at TEXT,
    duration_ms INTEGER,
    error TEXT,
    output TEXT
)
"""

_CRON_LEASE_DDL = """
CREATE TABLE IF NOT EXISTS cron_lease (
    name        TEXT PRIMARY KEY,
    owner       TEXT NOT NULL,
    expires_at  REAL NOT NULL,
    updated_at  TEXT DEFAULT (datetime('now', 'localtime'))
)
"""

_CRON_JOB_AUDIT_DDL = """
CREATE TABLE IF NOT EXISTS cron_job_audit (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      TEXT NOT NULL,
    changed_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    changed_by  TEXT NOT NULL,
    field       TEXT NOT NULL,
    old_value   TEXT,
    new_value   TEXT,
    reason      TEXT
)
"""

_CRON_WAKE_INBOX_DDL = """
CREATE TABLE IF NOT EXISTS cron_wake_inbox (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id          TEXT NOT NULL,
    owner           TEXT NOT NULL,
    status          TEXT NOT NULL,
    reason          TEXT,
    title           TEXT,
    body            TEXT,
    payload         TEXT,
    form            TEXT,
    degrade_reason  TEXT,
    delivery_target TEXT,
    delivery_error  TEXT,
    escalation      INTEGER DEFAULT 0,
    created_at      TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    consumed_at     TEXT,
    consumed_by     TEXT
)
"""

# 018 追加的列（列名 → 声明）。``owner`` 由 010 的 ``profile`` 重命名而来。
_ADDED_JOB_COLUMNS = {
    "running_since": "TEXT",
    "fail_count": "INTEGER DEFAULT 0",
    "last_error": "TEXT",
    "command": "TEXT",
    "owner": "TEXT",
    "created_by": "TEXT DEFAULT 'system'",
    "participation": "TEXT NOT NULL DEFAULT 'script'",
    "agent_segment": "TEXT",
    "handoff_format": "TEXT",
    "delivery_target": "TEXT DEFAULT 'home'",
    "origin": "TEXT",
    "reaction": "TEXT NOT NULL DEFAULT 'on_failure'",
    "wake_budget_per_hour": "INTEGER DEFAULT 6",
    "attention_required": "INTEGER DEFAULT 0",
    "retry_closed_at": "TEXT",
}

_CRON_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_cj_status ON cron_jobs(status)",
    "CREATE INDEX IF NOT EXISTS idx_cj_next_run ON cron_jobs(next_run_at)",
    "CREATE INDEX IF NOT EXISTS idx_cj_owner ON cron_jobs(owner)",
    "CREATE INDEX IF NOT EXISTS idx_crl_job ON cron_run_log(job_id)",
    "CREATE INDEX IF NOT EXISTS idx_cja_job ON cron_job_audit(job_id)",
    "CREATE INDEX IF NOT EXISTS idx_cwi_owner ON cron_wake_inbox(owner, consumed_at)",
    "CREATE INDEX IF NOT EXISTS idx_cwi_job ON cron_wake_inbox(job_id)",
)


def ensure_schema() -> None:
    """幂等补齐 cron schema（含 017/018 新增列、租约、审计与唤醒表）。

    与 ``SessionManager.ensure_schema`` 同一模式：版本化迁移文件是权威，
    本函数让生产 runtime.db 自愈。
    """
    with _tx() as conn:
        conn.execute(_CRON_JOBS_DDL)
        conn.execute(_CRON_RUN_LOG_DDL)
        conn.execute(_CRON_LEASE_DDL)
        conn.execute(_CRON_JOB_AUDIT_DDL)
        conn.execute(_CRON_WAKE_INBOX_DDL)

        cols = {r["name"] for r in conn.execute("PRAGMA table_info(cron_jobs)")}
        # 018：profile → owner（不保留别名；SQLite ≥ 3.25 支持 RENAME COLUMN）
        if "profile" in cols and "owner" not in cols:
            conn.execute("ALTER TABLE cron_jobs RENAME COLUMN profile TO owner")
            cols.discard("profile")
            cols.add("owner")
        for col, decl in _ADDED_JOB_COLUMNS.items():
            if col not in cols:
                conn.execute(f"ALTER TABLE cron_jobs ADD COLUMN {col} {decl}")
        for ddl in _CRON_INDEXES:
            conn.execute(ddl)


# ── 变更审计（§十一 11.3）────────────────────────────────────

def record_job_audit(
    job_id: str,
    *,
    changed_by: str,
    field: str,
    old_value: Any = None,
    new_value: Any = None,
    reason: str | None = None,
) -> None:
    """记录一次任务定义变更：谁改的 / 何时 / 改了什么 / 为什么。"""
    ensure_schema()
    with _tx() as conn:
        conn.execute(
            """INSERT INTO cron_job_audit
               (job_id, changed_at, changed_by, field, old_value, new_value, reason)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                job_id,
                _fmt(_now()),
                changed_by,
                field,
                None if old_value is None else str(old_value),
                None if new_value is None else str(new_value),
                reason,
            ),
        )


def audit_trail(job_id: str | None = None, *, limit: int = 100) -> list[dict[str, Any]]:
    """任务定义变更审计（谁 / 何时 / 改了什么 / 为什么）。"""
    ensure_schema()
    with _tx() as conn:
        if job_id:
            rows = conn.execute(
                """SELECT * FROM cron_job_audit WHERE job_id = ?
                   ORDER BY id DESC LIMIT ?""",
                (job_id, int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM cron_job_audit ORDER BY id DESC LIMIT ?", (int(limit),)
            ).fetchall()
    return [dict(r) for r in rows]
