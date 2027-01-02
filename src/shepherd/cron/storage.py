"""runtime.db 访问原语与 cron schema 自愈 — 调度/交付/执行体/Story 载体共用。

抽出来的原因：结果交付（``cron/delivery.py``）、执行体（``cron/executor.py``）
与 Story 载体（``cron/issue_carrier.py``）都需要连接、事务、时间口径与变更审计；
若都从 ``scheduler.py`` 取会形成循环导入。本模块只依赖标准库，谁都可以依赖它。

schema 口径与 ``migrations/010 + 017 + 018 + 019`` 及 ``migrations-runtime/035``
/ ``036`` / ``038`` / ``040`` / ``041`` / ``042`` 保持同步：版本化迁移是「新鲜安装与测试」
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


# ── 轮次触发方式（v1.7 §二②）────────────────────────────────
# 「**轮次不由时间定义 —— 时间只是一种触发方式**」：一轮 = 一次唤醒 = 一次执行，
# 触发方式只是这一轮的**属性**，不是轮次本身的定义（失败也算一轮，修好后手动再跑
# 一次 = 该任务的又一轮）。记录它的价值：排查时能分辨「这次是定时的，还是我手动跑的」。
#
# 扩展位：新增触发方式（例如将来的「审批放行」「上游唤醒」）只在此元组加取值 ——
# 读取侧按取值过滤，不写死「二选一」。
TRIGGER_SCHEDULED = "scheduled"   # 定时到达（调度周期发现任务到期）
TRIGGER_MANUAL = "manual"         # 人工触发（`cron run-once` / 修好失败后的重跑）
TRIGGER_KINDS: tuple[str, ...] = (TRIGGER_SCHEDULED, TRIGGER_MANUAL)


def normalize_trigger_kind(value: Any) -> str:
    """规范化轮次触发方式；**缺省 → ``scheduled``**（定时是默认触发方式）。

    Raises:
        CronError: 取值不在 :data:`TRIGGER_KINDS` 内。**不静默归一**到某个默认值 ——
            记错触发方式比不记录更坏（排查时会得出相反的结论）。
    """
    kind = str(value or "").strip().lower()
    if not kind:
        return TRIGGER_SCHEDULED
    if kind not in TRIGGER_KINDS:
        raise CronError(
            f"未知轮次触发方式 · unknown trigger kind: {value!r} "
            f"(valid: {', '.join(TRIGGER_KINDS)})"
        )
    return kind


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
    flow TEXT,
    story_binding TEXT NOT NULL DEFAULT 'none',
    story_window TEXT,
    steps TEXT,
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
    output TEXT,
    trigger_kind TEXT NOT NULL DEFAULT 'scheduled',
    run_id TEXT,
    owner TEXT,
    outcome_version INTEGER NOT NULL DEFAULT 0,
    artifact_status TEXT NOT NULL DEFAULT 'not_applicable',
    artifact_verified_at TEXT,
    delivery_status TEXT NOT NULL DEFAULT 'not_applicable',
    delivery_error_code TEXT,
    delivery_error_summary TEXT,
    delivery_updated_at TEXT
)
"""

# 040 追加的 ``cron_run_log`` 列（#122）。老库（010 / 035 形态）缺列 ⇒
# ``CREATE TABLE IF NOT EXISTS`` 不会补列，必须按 ``PRAGMA table_info`` 逐个 ALTER
# —— 否则新写路径一写 ``owner`` / ``outcome_version`` 就 ``no column named …``。
# 与 ``migrations-runtime/040_cron_run_outcomes.sql`` 逐列同构（声明文本一致）。
_ADDED_RUN_LOG_COLUMNS = {
    "owner": "TEXT",
    "outcome_version": "INTEGER NOT NULL DEFAULT 0",
    "artifact_status": "TEXT NOT NULL DEFAULT 'not_applicable'",
    "artifact_verified_at": "TEXT",
    "delivery_status": "TEXT NOT NULL DEFAULT 'not_applicable'",
    "delivery_error_code": "TEXT",
    "delivery_error_summary": "TEXT",
    "delivery_updated_at": "TEXT",
    # 041（#123）：一轮的槽位账 —— 误点数 / 被放弃数 / 原因 / 原定槽位。
    "missed_count": "INTEGER NOT NULL DEFAULT 0",
    "skipped_count": "INTEGER NOT NULL DEFAULT 0",
    "skip_reason": "TEXT",
    "scheduled_for": "TEXT",
}

# 041（#123）：命名资源锁（跨任务互斥）—— DB 持令牌 + TTL（重启后仍正确）。
# 一行 = 一个锁名当前持有者；过期行由 ``acquire`` / ``cleanup`` 条件回收。
_CRON_RESOURCE_LOCKS_DDL = """
CREATE TABLE IF NOT EXISTS cron_resource_locks (
    name           TEXT PRIMARY KEY,
    holder         TEXT NOT NULL,
    holder_run_id  TEXT,
    job_id         TEXT NOT NULL,
    acquired_at    TEXT NOT NULL,
    expires_at     REAL NOT NULL,
    updated_at     TEXT NOT NULL
)
"""

# 042（#124）：可移植 cron 模板 —— 提案表（批量分发，**未接管**）+ 应用记录表
# （本机已接管；`(template_id, revision, owner)` 唯一 ⇒ 幂等 / 孤儿检测 / 新修订冲突）。
# 提案与任务彻底分表：`distribute` 只写提案，`cron_jobs` 一行都不多。
_CRON_TEMPLATE_PROPOSALS_DDL = """
CREATE TABLE IF NOT EXISTS cron_template_proposals (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id         TEXT NOT NULL,
    template_id      TEXT NOT NULL,
    revision         TEXT NOT NULL,
    definition_json  TEXT NOT NULL,
    recipient_owner  TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'proposed',
    proposed_by      TEXT NOT NULL DEFAULT '',
    proposed_at      TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    resolved_at      TEXT,
    resolved_job_id  TEXT,
    note             TEXT,
    UNIQUE (batch_id, template_id, revision, recipient_owner)
)
"""

_CRON_TEMPLATE_APPLICATIONS_DDL = """
CREATE TABLE IF NOT EXISTS cron_template_applications (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    template_id      TEXT NOT NULL,
    revision         TEXT NOT NULL,
    owner            TEXT NOT NULL,
    job_id           TEXT,
    status           TEXT NOT NULL,
    applied_by       TEXT NOT NULL DEFAULT '',
    applied_at       TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    source_batch_id  TEXT,
    UNIQUE (template_id, revision, owner)
)
"""

# 040（#122）：一轮可交付的产物快照 —— 首次落库后不覆盖，重试只读它。
# ``status``：pending / verified / failed；``kind``：inline / file / none。
_CRON_RUN_ARTIFACTS_DDL = """
CREATE TABLE IF NOT EXISTS cron_run_artifacts (
    run_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    owner TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    kind TEXT NOT NULL,
    ref TEXT,
    digest TEXT,
    size_bytes INTEGER,
    snapshot_json TEXT,
    verified_at TEXT,
    error_code TEXT,
    error_summary TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
)
"""

# 040（#122）：每个目标每一次发送一行（不覆盖旧行，除对账字段）。
# 部分唯一索引 ``idx_cda_active_dedupe`` 兜底「同一 dedupe_key 同时最多一个活跃 /
# 已接受 attempt」—— 并发双发被数据库约束挡住。
_CRON_DELIVERY_ATTEMPTS_DDL = """
CREATE TABLE IF NOT EXISTS cron_delivery_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    owner TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT '',
    dedupe_key TEXT NOT NULL,
    attempt_no INTEGER NOT NULL,
    status TEXT NOT NULL,
    provider_message_id TEXT,
    error_code TEXT,
    error_summary TEXT,
    reconcile_outcome TEXT,
    reconcile_note TEXT,
    reconciled_by TEXT,
    reconciled_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    accepted_at TEXT,
    confirmed_at TEXT,
    updated_at TEXT,
    UNIQUE (run_id, target, attempt_no)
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
    consumed_by     TEXT,
    run_id          TEXT
)
"""

# 019 追加的 Story 绑定索引（§2.3）：任务声明绑定模式，运行时「定位/复用」而非每次新建
_CRON_STORY_BINDINGS_DDL = """
CREATE TABLE IF NOT EXISTS cron_story_bindings (
    job_id       TEXT NOT NULL,
    binding_key  TEXT NOT NULL,
    issue_id     TEXT NOT NULL,
    mode         TEXT NOT NULL,
    window_key   TEXT,
    created_at   TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    last_used_at TEXT,
    PRIMARY KEY (job_id, binding_key)
)
"""

# 执行额度的批准记录（#120）—— 持久排班 / 追加 max_runs 的人类批准轨迹。
# 一条记录 = 一次续期请求：**审批 ID / 审批人 / 理由 / review 日期 / 撤销** 都在这一行。
# ``UNIQUE(job_id, request_id)`` 是幂等闸门：同一 request ID 重试只能落一行。
_CRON_GRANTS_DDL = """
CREATE TABLE IF NOT EXISTS cron_grants (
    id                TEXT PRIMARY KEY,
    job_id            TEXT NOT NULL,
    request_id        TEXT NOT NULL,
    kind              TEXT NOT NULL,                 -- extend | persistent
    approval_action   TEXT NOT NULL DEFAULT 'cron.renew',
    approval_id       TEXT NOT NULL DEFAULT '',
    previous_max_runs INTEGER,
    added_runs        INTEGER,
    new_max_runs      INTEGER,
    previous_until    TEXT,                          -- 批准落地前的 until（时间侧）
    new_until         TEXT,                          -- kind=until 的目标值（时间侧）
    review_days       INTEGER,
    review_at         TEXT,
    requested_by      TEXT NOT NULL DEFAULT '',
    requested_reason  TEXT NOT NULL DEFAULT '',
    approved_by       TEXT NOT NULL DEFAULT '',
    approved_by_name  TEXT NOT NULL DEFAULT '',
    approved_at       TEXT,
    status            TEXT NOT NULL DEFAULT 'pending',  -- pending|active|denied|timeout|revoked
    revoked_at        TEXT,
    revoked_by        TEXT,
    revoke_reason     TEXT,
    created_at        TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at        TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    UNIQUE (job_id, request_id)
)
"""

# 018 追加的列（列名 → 声明）。``owner`` 由 010 的 ``profile`` 重命名而来。
# 019 追加的列同理（flow / story_binding / story_window / steps）。
# 执行额度（#120）：``base_max_runs`` = 创建时的 bounded 上限（批准只改 ``max_runs``，
# 撤销时据此重算）；``stop_reason`` = 停止原因（max_runs_exhausted / grant_revoked）；
# ``exhaustion_notified_at`` = 耗尽前通知已发（只提醒一次）。
# 时间上限（#521）：``until`` = 生效上限（归一化本地时间，NULL = 不限期）；
# ``base_until`` = 基线（创建 / update 写；撤销批准时据此重算）。
_ADDED_JOB_COLUMNS = {
    "base_max_runs": "INTEGER",
    "stop_reason": "TEXT",
    "exhaustion_notified_at": "TEXT",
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
    "flow": "TEXT",
    "story_binding": "TEXT NOT NULL DEFAULT 'none'",
    "story_window": "TEXT",
    "steps": "TEXT",
    "until": "TEXT",
    "base_until": "TEXT",
    # 041（#123）：调度策略列 —— 默认值逐项等于现状（catch_up_once / 不限迟到 /
    # queue / 0 抖动 / 无锁）⇒ 存量任务行为逐字不变。
    "misfire_policy": "TEXT NOT NULL DEFAULT 'catch_up_once'",
    "max_lateness_seconds": "INTEGER",
    "overlap_policy": "TEXT NOT NULL DEFAULT 'queue'",
    "max_jitter_seconds": "INTEGER NOT NULL DEFAULT 0",
    "next_run_jitter_seconds": "INTEGER NOT NULL DEFAULT 0",
    "resource_locks": "TEXT NOT NULL DEFAULT '[]'",
}

# 038 追加的 ``cron_grants`` 列（时间侧批准：``previous_until`` / ``new_until``）。
# 老库的 ``cron_grants`` 表已存在 ⇒ ``CREATE TABLE IF NOT EXISTS`` 不会补列，
# 必须按 ``PRAGMA table_info`` 逐个 ALTER，否则一续期就 ``no column named new_until``。
_ADDED_GRANT_COLUMNS = {
    "previous_until": "TEXT",
    "new_until": "TEXT",
}

_CRON_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_cj_status ON cron_jobs(status)",
    "CREATE INDEX IF NOT EXISTS idx_cj_next_run ON cron_jobs(next_run_at)",
    "CREATE INDEX IF NOT EXISTS idx_cj_owner ON cron_jobs(owner)",
    "CREATE INDEX IF NOT EXISTS idx_crl_job ON cron_run_log(job_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_crl_run ON cron_run_log(run_id) "
    "WHERE run_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_cja_job ON cron_job_audit(job_id)",
    "CREATE INDEX IF NOT EXISTS idx_cwi_owner ON cron_wake_inbox(owner, consumed_at)",
    "CREATE INDEX IF NOT EXISTS idx_cwi_job ON cron_wake_inbox(job_id)",
    "CREATE INDEX IF NOT EXISTS idx_csb_story ON cron_story_bindings(issue_id)",
    "CREATE INDEX IF NOT EXISTS idx_cg_job ON cron_grants(job_id)",
    "CREATE INDEX IF NOT EXISTS idx_cg_approval ON cron_grants(approval_id)",
    "CREATE INDEX IF NOT EXISTS idx_cj_until ON cron_jobs(until)",
    "CREATE INDEX IF NOT EXISTS idx_crl_owner_id ON cron_run_log(owner, id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_cda_active_dedupe "
    "ON cron_delivery_attempts(dedupe_key) "
    "WHERE status IN ('pending', 'provider_accepted', 'confirmed')",
    "CREATE INDEX IF NOT EXISTS idx_cda_run ON cron_delivery_attempts(run_id, target, attempt_no)",
    "CREATE INDEX IF NOT EXISTS idx_cda_job ON cron_delivery_attempts(job_id, id)",
    # 041（#123）：命名资源锁 —— 索引名避开既有 ``idx_crl_job``（那是 cron_run_log 的）。
    "CREATE INDEX IF NOT EXISTS idx_crlock_holder ON cron_resource_locks(holder)",
    "CREATE INDEX IF NOT EXISTS idx_crlock_expires ON cron_resource_locks(expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_crlock_job ON cron_resource_locks(job_id)",
    # 042（#124）：可移植 cron 模板 —— 提案（按接收归属 + 状态列提案）与接管记录。
    "CREATE INDEX IF NOT EXISTS idx_ctp_owner ON cron_template_proposals(recipient_owner, status, id)",
    "CREATE INDEX IF NOT EXISTS idx_cta_owner ON cron_template_applications(owner, status)",
    "CREATE INDEX IF NOT EXISTS idx_cta_job ON cron_template_applications(job_id)",
)


def ensure_schema() -> None:
    """幂等补齐 cron schema（含 017/018/019 新增列、租约、审计、唤醒与 Story 绑定表）。

    与 ``SessionManager.ensure_schema`` 同一模式：版本化迁移文件是权威，
    本函数让生产 runtime.db 自愈。
    """
    with _tx() as conn:
        conn.execute(_CRON_JOBS_DDL)
        conn.execute(_CRON_RUN_LOG_DDL)
        conn.execute(_CRON_LEASE_DDL)
        conn.execute(_CRON_JOB_AUDIT_DDL)
        conn.execute(_CRON_WAKE_INBOX_DDL)
        conn.execute(_CRON_STORY_BINDINGS_DDL)
        conn.execute(_CRON_GRANTS_DDL)
        # 040（#122）：产物快照 + 投递 attempt 两张新表（幂等建表；老库首次写穿时补出）
        conn.execute(_CRON_RUN_ARTIFACTS_DDL)
        conn.execute(_CRON_DELIVERY_ATTEMPTS_DDL)
        # 041（#123）：命名资源锁表（幂等建表；老库首次写穿时补出）
        conn.execute(_CRON_RESOURCE_LOCKS_DDL)
        # 042（#124）：可移植 cron 模板的两张表（幂等建表；老库首次使用时补出）
        conn.execute(_CRON_TEMPLATE_PROPOSALS_DDL)
        conn.execute(_CRON_TEMPLATE_APPLICATIONS_DDL)

        # 019 的列名收口（幂等）：老库的绑定表仍是 ``story_id``，而 DDL/INSERT 已写
        # ``issue_id`` —— ``CREATE TABLE IF NOT EXISTS`` 不补列也不改列，于是
        # ``put_story_binding`` 在生产库直接 ``no column named issue_id``。
        # 旧索引 idx_csb_story 跟着 RENAME COLUMN 改指新列名（名字不变）。
        binding_cols = {
            r["name"] for r in conn.execute("PRAGMA table_info(cron_story_bindings)")
        }
        old_binding_col = "story_" + "id"
        if old_binding_col in binding_cols and "issue_id" not in binding_cols:
            conn.execute(
                "ALTER TABLE cron_story_bindings RENAME COLUMN "
                f"{old_binding_col} TO issue_id"
            )

        cols = {r["name"] for r in conn.execute("PRAGMA table_info(cron_jobs)")}
        # 018：profile → owner（不保留别名；SQLite ≥ 3.25 支持 RENAME COLUMN）
        if "profile" in cols and "owner" not in cols:
            conn.execute("ALTER TABLE cron_jobs RENAME COLUMN profile TO owner")
            cols.discard("profile")
            cols.add("owner")
        for col, decl in _ADDED_JOB_COLUMNS.items():
            if col not in cols:
                conn.execute(f"ALTER TABLE cron_jobs ADD COLUMN {col} {decl}")

        # 038（#521）：老库的 cron_grants 已存在 ⇒ CREATE TABLE IF NOT EXISTS 不补列。
        # 时间侧批准列按同一套 PRAGMA 模式逐个补齐（幂等）。
        grant_cols = {
            r["name"] for r in conn.execute("PRAGMA table_info(cron_grants)")
        }
        for col, decl in _ADDED_GRANT_COLUMNS.items():
            if col not in grant_cols:
                conn.execute(f"ALTER TABLE cron_grants ADD COLUMN {col} {decl}")

        # 执行额度（#120）：老库缺 ``base_max_runs`` → 以**当前** ``max_runs`` 回填。
        # 只填空值：新建任务在 INSERT 里直接写 base；已批准过的任务 base 非空 ⇒ 不再覆盖。
        conn.execute(
            "UPDATE cron_jobs SET base_max_runs = max_runs "
            "WHERE base_max_runs IS NULL AND max_runs IS NOT NULL"
        )

        # 轮次触发方式（v1.7 §二②）：老库的 cron_run_log 没有这一列 → 幂等补上。
        # 既有轮次无从判断「当时是定时的还是手动的」，一律按**定时**回填
        # （历史轮次都是调度周期触发的，人工 run-once 当时也没有记录口径）。
        run_cols = {r["name"] for r in conn.execute("PRAGMA table_info(cron_run_log)")}
        if "trigger_kind" not in run_cols:
            conn.execute(
                "ALTER TABLE cron_run_log ADD COLUMN "
                f"trigger_kind TEXT NOT NULL DEFAULT '{TRIGGER_SCHEDULED}'"
            )
        # 0.3.1 S3-a：cron 执行 ↔ agent_runs 的 1:1 链接（可空，旧行保持 NULL）。
        # 老库缺列 → 幂等补上；索引由 _CRON_INDEXES 统一建（唯一部分索引，
        # 同 run_id 不可插两行，多个 NULL 可共存）。
        if "run_id" not in run_cols:
            conn.execute("ALTER TABLE cron_run_log ADD COLUMN run_id TEXT")
        # 040（#122）：三阶段状态列（owner / outcome_version / artifact_* / delivery_*）。
        # 老库缺列 ⇒ 逐个 ALTER；旧行天然 outcome_version=0（= legacy，读侧不推断交付）。
        for col, decl in _ADDED_RUN_LOG_COLUMNS.items():
            if col not in run_cols:
                conn.execute(f"ALTER TABLE cron_run_log ADD COLUMN {col} {decl}")

        # 040（#122）：cron_wake_inbox.run_id（可空，旧行保持 NULL 不伪造）
        wake_cols = {r["name"] for r in conn.execute("PRAGMA table_info(cron_wake_inbox)")}
        if "run_id" not in wake_cols:
            conn.execute("ALTER TABLE cron_wake_inbox ADD COLUMN run_id TEXT")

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


# ── Story 实例绑定索引（§2.3）────────────────────────────────
# 定时任务作为 Story 的定时触发器：到点执行时「定位/复用」Story 实例，而不是每次新建。
# binding_key 由绑定模式派生（singleton → ''；per_run → 运行标记；window → 窗口键）。


def _binding_row(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    """绑定记录 → dict，列键**统一为** ``issue_id``。

    老 runtime.db 的列名是 ``story_id``（改名迁移之前写下的行/尚未自愈的库），
    而调用方（``cron/issue_carrier.py``）按 ``existing["issue_id"]`` 取值 ——
    这里显式映射，不把列名分歧泄漏给上层。
    """
    d = dict(row)
    if "issue_id" not in d:
        d["issue_id"] = d.get("story_" + "id", "")
    return d


def get_story_binding(job_id: str, binding_key: str) -> dict[str, Any] | None:
    """读取 (任务, 绑定键) → Story 实例的绑定记录；未绑定时返回 None。"""
    ensure_schema()
    with _tx() as conn:
        row = conn.execute(
            "SELECT * FROM cron_story_bindings WHERE job_id = ? AND binding_key = ?",
            (job_id, binding_key),
        ).fetchone()
    return _binding_row(row) if row else None


def put_story_binding(
    job_id: str,
    binding_key: str,
    story_id: str,
    *,
    mode: str,
    window_key: str | None = None,
) -> None:
    """记录绑定（幂等：同键重写 Story 实例，见于原 Story 消失后重新创建的情况）。"""
    ensure_schema()
    now_str = _fmt(_now())
    with _tx() as conn:
        conn.execute(
            """INSERT INTO cron_story_bindings
               (job_id, binding_key, issue_id, mode, window_key, created_at, last_used_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(job_id, binding_key) DO UPDATE SET
                   issue_id = excluded.issue_id,
                   mode = excluded.mode,
                   window_key = excluded.window_key,
                   last_used_at = excluded.last_used_at""",
            (job_id, binding_key, story_id, mode, window_key, now_str, now_str),
        )


def touch_story_binding(job_id: str, binding_key: str) -> None:
    """刷新「最近使用」时间（复用判定与人工排查的依据）。"""
    ensure_schema()
    with _tx() as conn:
        conn.execute(
            "UPDATE cron_story_bindings SET last_used_at = ? WHERE job_id = ? AND binding_key = ?",
            (_fmt(_now()), job_id, binding_key),
        )


def list_story_bindings(job_id: str | None = None, *, limit: int = 50) -> list[dict[str, Any]]:
    """列出 Story 绑定（命令行 `cron stories` 用）。"""
    ensure_schema()
    with _tx() as conn:
        if job_id:
            rows = conn.execute(
                """SELECT * FROM cron_story_bindings WHERE job_id = ?
                   ORDER BY created_at DESC LIMIT ?""",
                (job_id, int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM cron_story_bindings ORDER BY created_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
    return [_binding_row(r) for r in rows]


# ── 运行日志占位（0.3.1 · S3-b）──────────────────────────────
# 一次真执行的写入顺序：先占位（``status='running'`` + ``run_id``），执行结束后由
# 调度器把同一行更新为最终状态。占位行让「正在跑的这一轮」在日志里同样可见；
# ``run_id`` 是唯一部分索引（``idx_crl_run``），一行一轮。

def open_run_log(
    *,
    job_id: str,
    run_id: str,
    trigger_kind: str,
    started_at: str,
    owner: str = "",
    missed_count: int = 0,
    skipped_count: int = 0,
    skip_reason: str | None = None,
    scheduled_for: str | None = None,
) -> int:
    """插入 ``cron_run_log`` 占位行（``status='running'``），返回行 id。

    ``completed_at`` / ``duration_ms`` / ``output`` 留空待收尾时写入。调用方保证
    cron schema 已就绪（刚 ``_claim_job`` 成功 ⇒ cron_jobs 表存在）。

    ``owner``（040 · #122）：本轮归属**快照** —— 写侧落当时 ``job.owner``，读侧
    owner-scoped 历史据此过滤（旧行 NULL ⇒ 回退 ``cron_jobs.owner``）。
    ``outcome_version=1`` 标记「新写路径写入，具三阶段语义」（旧行默认 0 = legacy）。

    ``missed_count`` / ``skipped_count`` / ``skip_reason`` / ``scheduled_for``
    （041 · #123）：本轮槽位账 —— 占位时即落，收尾覆盖为最终值。
    """
    kind = normalize_trigger_kind(trigger_kind)
    with _tx() as conn:
        cur = conn.execute(
            """INSERT INTO cron_run_log
               (job_id, status, started_at, trigger_kind, run_id, owner, outcome_version,
                missed_count, skipped_count, skip_reason, scheduled_for)
               VALUES (?, 'running', ?, ?, ?, ?, 1, ?, ?, ?, ?)""",
            (
                job_id,
                started_at,
                kind,
                run_id,
                str(owner or ""),
                int(missed_count or 0),
                int(skipped_count or 0),
                skip_reason,
                scheduled_for,
            ),
        )
        return int(cur.lastrowid or 0)


# ── 轮次记录读取（v1.7 §二）──────────────────────────────────
# 一轮 = 一次唤醒 = 一次执行。``cron_run_log`` 每条 = 该任务的一轮，字段齐四项：
#
#   - 轮次标识 · round:  ``id``（该任务的第几轮，自增） + ``job_id``
#   - 触发方式 · trigger: ``trigger_kind``（scheduled / manual）
#   - 起止     · span:    ``started_at`` / ``completed_at``（``duration_ms``）
#   - 结果     · outcome: ``status`` / ``error`` / ``output``
#
# 0.3.1 S3-a 起多一列 ``run_id``（可空）：有 run 的轮次指向 flow.db ``agent_runs``；
# 旧轮次保持 ``NULL`` —— 读取面**原样保留**，不报错、不伪造。
#
# 「记录触发方式的价值」（v1.7 §二②）：排查时一眼看出**这轮是定时的，还是人手动跑的**。

def _run_record_row(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    """轮次记录行 → dict；**稳定包含** ``run_id`` 键。

    旧库 / 旧行没有 run 时保持 ``None``（不补造字符串、不省略该键），
    让读取方的 ``row.get("run_id")`` 与 ``row["run_id"]`` 行为一致。
    """
    d = dict(row)
    if "run_id" not in d:
        d["run_id"] = None
    return d


def list_run_records(
    job_id: str | None = None,
    *,
    trigger_kind: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """读轮次记录（按轮次倒序）。

    Args:
        job_id: 只看某条任务；None = 全部任务
        trigger_kind: 只看某种触发方式（``scheduled`` / ``manual``）；
            未知取值 → :class:`CronError`（不静默返回空集）
        limit: 上限（取最近的 N 轮）

    返回行**稳定包含** ``run_id``（旧行 ``None``，原样保留）。
    """
    kind = normalize_trigger_kind(trigger_kind) if trigger_kind else None
    ensure_schema()
    where: list[str] = []
    params: list[Any] = []
    if job_id:
        where.append("job_id = ?")
        params.append(job_id)
    if kind:
        where.append("trigger_kind = ?")
        params.append(kind)
    sql = "SELECT * FROM cron_run_log"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(int(limit))
    with _tx() as conn:
        rows = conn.execute(sql, tuple(params)).fetchall()
    return [_run_record_row(r) for r in rows]


def latest_run_records(job_ids: list[str] | None = None) -> list[dict[str, Any]]:
    """每个 job 的最新一行 ``cron_run_log``（供 ``cron list`` 展示 ``run_id``）。

    ``job_ids=None`` ⇒ 全部 job；显式空列表 ⇒ 返回 ``[]``（不误读成全部）。
    没有轮次记录的 job 不凭空造行。
    """
    ensure_schema()
    with _tx() as conn:
        if job_ids is not None:
            ids = [str(x) for x in job_ids if str(x or "").strip()]
            if not ids:
                return []
            placeholders = ",".join("?" for _ in ids)
            rows = conn.execute(
                f"""SELECT * FROM cron_run_log
                    WHERE id IN (
                        SELECT MAX(id) FROM cron_run_log
                        WHERE job_id IN ({placeholders}) GROUP BY job_id
                    )
                    ORDER BY job_id""",
                tuple(ids),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT * FROM cron_run_log
                   WHERE id IN (SELECT MAX(id) FROM cron_run_log GROUP BY job_id)
                   ORDER BY job_id"""
            ).fetchall()
    return [_run_record_row(r) for r in rows]
