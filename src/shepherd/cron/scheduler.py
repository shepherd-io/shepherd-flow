"""Cron scheduler — periodic job execution within the Gateway process.

依赖 croniter 解析标准 cron 表达式。在网关进程内运行两类任务：
系统级维护（curator / backup / cleanup）与实例自定义任务。

生命周期（控制态与运行态分离）:
- **控制态** ``status``：``active`` / ``suspended`` / ``disabled``
  —— 这条任务是否应当被调度
- **运行态** ``running_since``：此刻是否有实例正在执行（执行结束清空）

两者混用同一字段会产生一类严重缺陷：进程在执行中被终止时状态永久停在「运行中」，
而调度查询只挑「等待中」的任务，于是这条任务永久静默死亡。运行态单独记录后，
进程被 kill 只会留下 ``running_since``，超时由调度周期清理（僵尸占位清理），
控制态不被动过，任务重启后仍可被调度。

失败处理：连续失败达 ``MAX_CONSECUTIVE_FAILURES`` 次 → 自动暂停（``suspended``），
把失败变成一个可见状态，而不是每周期无声重试。

多实例排他：数据库租约（``cron_lease``）。任一时刻只有一个实例持有租约并运行调度循环，
未持有者不查询不执行；租约过期（持有者崩溃）后由其他实例接管。单条任务落库前
还要用 ``running_since IS NULL`` 做原子占位，即使同一实例并发触发也只执行一次。

执行体：``script`` 直跑命令行（纯脚本，无智能体参与）；``curator`` / ``backup`` /
``cleanup`` 为系统维护；``agent`` 尚未实现 —— **返回明确失败，不记 success**。

Design: docs/design/scheduling.md
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import sqlite3
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

import croniter

logger = logging.getLogger("shepherd.cron")

# Default check interval: 60 seconds
DEFAULT_CHECK_INTERVAL = 60

# Database path for cron tables (now in runtime.db)
RUNTIME_DB_PATH = os.path.expanduser("~/.shepherd/data/runtime.db")

# 连续失败达此阈值 → 自动暂停（§七）
MAX_CONSECUTIVE_FAILURES = 3

# 运行态僵尸占位超时（秒）：超过此值仍标着 running_since 视为持有者已崩溃
STALE_RUNNING_TIMEOUT = 3600

# 租约名（同一 runtime.db 上的所有实例竞争同一个租约）
LEASE_NAME = "scheduler"

# 已知执行体类型；``agent`` 已知但未实现（调用即明确失败）
VALID_JOB_TYPES = ("script", "curator", "backup", "cleanup", "agent")

# 控制态取值（对外校验用）
VALID_STATUSES = ("active", "suspended", "disabled")

# 本框架的时区口径：全仓统一本地时间字符串 "YYYY-MM-DD HH:MM:SS"
_TS_FMT = "%Y-%m-%d %H:%M:%S"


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


# ── 表达式校验与下次触发时间 ────────────────────────────────

class CronError(Exception):
    """任务定义/操作失败（命令行据此明确报错，不静默入库）。"""


def validate_schedule(schedule: str) -> str:
    """校验 cron 表达式；非法即抛 CronError（不得静默入库）。"""
    expr = (schedule or "").strip()
    if not expr:
        raise CronError("调度表达式为空 · empty schedule expression")
    try:
        ok = croniter.croniter.is_valid(expr)
    except Exception:
        ok = False
    if not ok:
        raise CronError(f"非法 cron 表达式 · invalid cron expression: {expr!r}")
    return expr


def compute_next_run(schedule: str, base: datetime | None = None) -> str:
    """按 cron 表达式计算 ``base`` 之后的下一次触发时间（本地时间字符串）。"""
    expr = validate_schedule(schedule)
    base = base or _now()
    return _fmt(croniter.croniter(expr, base).get_next(datetime))


# ── Schema 自愈 ────────────────────────────────────────────
# 与 migrations/010 + 017 保持同步：版本化迁移是「新鲜安装与测试」的权威，
# 本函数让生产 runtime.db（可随时重建、不走 MigrationRunner）在网关重启时自愈。

_CRON_JOBS_DDL = """
CREATE TABLE IF NOT EXISTS cron_jobs (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    schedule TEXT NOT NULL,
    job_type TEXT NOT NULL,
    profile TEXT,
    skills TEXT,
    prompt TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    next_run_at TEXT,
    last_run_at TEXT,
    last_result TEXT,
    run_count INTEGER DEFAULT 0,
    max_runs INTEGER,
    timeout_seconds INTEGER DEFAULT 600,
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

# 017 追加的列（列名 → 声明）
_ADDED_JOB_COLUMNS = {
    "running_since": "TEXT",
    "fail_count": "INTEGER DEFAULT 0",
    "last_error": "TEXT",
    "command": "TEXT",
}

_CRON_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_cj_status ON cron_jobs(status)",
    "CREATE INDEX IF NOT EXISTS idx_cj_next_run ON cron_jobs(next_run_at)",
    "CREATE INDEX IF NOT EXISTS idx_crl_job ON cron_run_log(job_id)",
)


def ensure_schema() -> None:
    """幂等补齐 cron 相关 schema（含 017 新增列与租约表）。

    与 ``SessionManager.ensure_schema`` 同一模式：版本化迁移文件是权威，
    本函数让生产 runtime.db 自愈 —— 否则新增列在未迁移的库上会直接报错。
    """
    with _tx() as conn:
        conn.execute(_CRON_JOBS_DDL)
        conn.execute(_CRON_RUN_LOG_DDL)
        conn.execute(_CRON_LEASE_DDL)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(cron_jobs)")}
        for col, decl in _ADDED_JOB_COLUMNS.items():
            if col not in cols:
                conn.execute(f"ALTER TABLE cron_jobs ADD COLUMN {col} {decl}")
        for ddl in _CRON_INDEXES:
            conn.execute(ddl)


# ── 租约 · Lease ───────────────────────────────────────────

def _lease_owner(owner: str | None = None) -> str:
    """租约持有者标识：主机名 + 进程号（多实例下唯一）。"""
    return owner or f"{socket.gethostname()}:{os.getpid()}"


class CronLease:
    """数据库租约 —— 保证同一 runtime.db 上只有一个调度循环在跑。

    获取/续约使用 ``BEGIN IMMEDIATE``（写锁），并发实例被 SQLite 串行化，
    因此「同一时刻只有一个持有者」是数据库层面保证的，不依赖应用层时序。
    """

    def __init__(self, name: str = LEASE_NAME, owner: str | None = None,
                 ttl_seconds: float | None = None):
        self.name = name
        self.owner = _lease_owner(owner)
        self.ttl_seconds = float(ttl_seconds) if ttl_seconds else 180.0

    def acquire(self, ttl_seconds: float | None = None) -> bool:
        """尝试获取或续约租约；返回是否持有。"""
        ttl = float(ttl_seconds or self.ttl_seconds)
        now = time.time()
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT owner, expires_at FROM cron_lease WHERE name = ?",
                (self.name,),
            ).fetchone()
            held = False
            if row is None:
                conn.execute(
                    """INSERT INTO cron_lease (name, owner, expires_at, updated_at)
                       VALUES (?, ?, ?, ?)""",
                    (self.name, self.owner, now + ttl, _fmt(_now())),
                )
                held = True
            elif row["owner"] == self.owner or float(row["expires_at"]) <= now:
                conn.execute(
                    """UPDATE cron_lease SET owner = ?, expires_at = ?, updated_at = ?
                       WHERE name = ?""",
                    (self.owner, now + ttl, _fmt(_now()), self.name),
                )
                held = True
            conn.commit()
            return held
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def holder(self) -> str | None:
        """当前租约持有者（未持有或已过期则为 None）。"""
        with _tx() as conn:
            row = conn.execute(
                "SELECT owner, expires_at FROM cron_lease WHERE name = ?",
                (self.name,),
            ).fetchone()
        if row is None:
            return None
        if float(row["expires_at"]) <= time.time():
            return None
        return str(row["owner"])

    def release(self) -> None:
        """主动释放（仅当自己是持有者）。"""
        with _tx() as conn:
            conn.execute(
                "DELETE FROM cron_lease WHERE name = ? AND owner = ?",
                (self.name, self.owner),
            )


# ── 任务定义与操作（CLI / 智能体工具共用）────────────────────

def get_job(job_id: str) -> dict[str, Any] | None:
    ensure_schema()
    with _tx() as conn:
        row = conn.execute("SELECT * FROM cron_jobs WHERE id = ?", (job_id,)).fetchone()
    return dict(row) if row else None


def list_jobs() -> list[dict[str, Any]]:
    ensure_schema()
    with _tx() as conn:
        rows = conn.execute("SELECT * FROM cron_jobs ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def create_job(
    *,
    name: str,
    schedule: str,
    job_type: str,
    job_id: str | None = None,
    profile: str | None = None,
    command: str | None = None,
    prompt: str | None = None,
    skills: str | None = None,
    max_runs: int | None = None,
    timeout_seconds: int = 600,
) -> dict[str, Any]:
    """登记一条任务。表达式非法 / 类型未知 / id 冲突 → 抛 CronError 且不入库。"""
    ensure_schema()

    expr = validate_schedule(schedule)

    job_type = (job_type or "").strip()
    if job_type not in VALID_JOB_TYPES:
        raise CronError(
            f"未知执行体类型 · unknown job type: {job_type!r} "
            f"(valid: {', '.join(VALID_JOB_TYPES)})"
        )

    if job_type == "script" and not (command or "").strip():
        raise CronError("script 任务必须提供 --command · script job requires a command")

    if not (name or "").strip():
        raise CronError("任务名称不能为空 · job name is required")

    jid = (job_id or "").strip() or f"job-{uuid.uuid4().hex[:8]}"
    if any(ch.isspace() for ch in jid):
        raise CronError(f"任务 id 不得包含空白 · invalid job id: {jid!r}")

    if max_runs is not None and int(max_runs) <= 0:
        raise CronError("--max-runs 必须为正整数 · --max-runs must be a positive integer")
    if int(timeout_seconds) <= 0:
        raise CronError("--timeout 必须为正整数 · --timeout must be a positive integer")

    next_run = compute_next_run(expr)
    now_str = _fmt(_now())
    profile = profile or os.environ.get("SHEPHERD_PROFILE") or None

    with _tx() as conn:
        if conn.execute("SELECT id FROM cron_jobs WHERE id = ?", (jid,)).fetchone():
            raise CronError(f"任务 id 已存在 · job id already exists: {jid}")
        conn.execute(
            """INSERT INTO cron_jobs
               (id, name, schedule, job_type, profile, skills, prompt, command,
                status, next_run_at, run_count, max_runs, timeout_seconds, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, 0, ?, ?, ?, ?)""",
            (jid, name.strip(), expr, job_type, profile, skills, prompt,
             (command or "").strip() or None, next_run, max_runs,
             int(timeout_seconds), now_str, now_str),
        )
    logger.info("Cron job created: %s (%s, %s)", jid, expr, job_type)
    return get_job(jid)  # type: ignore[return-value]


def set_job_status(job_id: str, status: str) -> bool:
    """启用/停用任务（手动控制态切换）。返回是否命中。"""
    if status not in VALID_STATUSES:
        raise CronError(f"非法状态 · invalid status: {status!r}")
    ensure_schema()
    now_str = _fmt(_now())
    with _tx() as conn:
        row = conn.execute("SELECT schedule FROM cron_jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            return False
        # 启用时重算下次触发（避免启用后仍带一个过期时间点）；同时清掉失败计数
        if status == "active":
            next_run = compute_next_run(row["schedule"])
            conn.execute(
                """UPDATE cron_jobs SET status = ?, next_run_at = ?, fail_count = 0,
                   updated_at = ? WHERE id = ?""",
                (status, next_run, now_str, job_id),
            )
        else:
            conn.execute(
                "UPDATE cron_jobs SET status = ?, updated_at = ? WHERE id = ?",
                (status, now_str, job_id),
            )
    logger.info("Cron job %s → %s", job_id, status)
    return True


def remove_job(job_id: str) -> bool:
    """移除任务（连同运行日志）。返回是否命中。"""
    ensure_schema()
    with _tx() as conn:
        if conn.execute("SELECT id FROM cron_jobs WHERE id = ?", (job_id,)).fetchone() is None:
            return False
        conn.execute("DELETE FROM cron_run_log WHERE job_id = ?", (job_id,))
        conn.execute("DELETE FROM cron_jobs WHERE id = ?", (job_id,))
    logger.info("Cron job removed: %s", job_id)
    return True


# ── Cron scheduler ────────────────────────────────────────────

class CronScheduler:
    """周期任务调度器（网关进程内运行，多实例经数据库租约排他）。"""

    def __init__(
        self,
        check_interval: int | float = DEFAULT_CHECK_INTERVAL,
        *,
        profile: str | None = None,
        owner: str | None = None,
        lease_ttl: float | None = None,
        stale_running_timeout: float = STALE_RUNNING_TIMEOUT,
        max_consecutive_failures: int = MAX_CONSECUTIVE_FAILURES,
    ):
        self.check_interval = check_interval
        self.profile = profile
        self.lease = CronLease(
            owner=owner,
            ttl_seconds=lease_ttl or max(3 * float(check_interval), 30.0),
        )
        self.stale_running_timeout = float(stale_running_timeout)
        self.max_consecutive_failures = int(max_consecutive_failures)

    # ── 主循环 ────────────────────────────────────────────────

    async def run(self, stop: asyncio.Event | None = None) -> None:
        """主调度循环。``stop`` 置位后退出（测试与优雅停机用）。"""
        ensure_schema()
        logger.info(
            "Cron scheduler started (check=%ss, lease=%ss, owner=%s)",
            self.check_interval, self.lease.ttl_seconds, self.lease.owner,
        )

        self._seed_system_jobs()

        while not (stop is not None and stop.is_set()):
            try:
                await self.tick()
            except Exception:
                logger.exception("Cron scheduler tick error")

            try:
                if stop is not None:
                    await asyncio.wait_for(stop.wait(), timeout=float(self.check_interval))
                else:
                    await asyncio.sleep(float(self.check_interval))
            except asyncio.TimeoutError:
                pass

        logger.info("Cron scheduler stopped (owner=%s)", self.lease.owner)

    async def tick(self) -> dict[str, Any]:
        """一个调度周期：取租约 → 清僵尸 → 取到期任务 → 原子占位 → 执行。

        未持有租约的实例不查询不执行（多实例排他）。
        """
        if not self.lease.acquire():
            logger.debug(
                "Cron tick skipped — lease held by %s", self.lease.holder()
            )
            return {"lease": False, "zombies": 0, "due": 0, "executed": 0}

        zombies = self._cleanup_zombies()
        executed, due = await self._execute_due_jobs()
        logger.info(
            "Cron tick: due=%d executed=%d zombies=%d lease=%s",
            due, executed, zombies, self.lease.owner,
        )
        return {"lease": True, "zombies": zombies, "due": due, "executed": executed}

    # ── 立即执行一次 ──────────────────────────────────────────

    async def run_job_once(self, job_id: str) -> dict[str, Any]:
        """立即执行一条任务一次（不改变控制态与下次触发时间）。

        用于 ``shepherd cron run-once`` 与人工排障：suspended / disabled 的任务
        也可以手动跑一次看结果。返回执行体结果 dict（含 status）。
        """
        job = get_job(job_id)
        if job is None:
            raise CronError(f"任务不存在 · cron job not found: {job_id}")

        started_at = _fmt(_now())
        started_ms = int(time.time() * 1000)
        with _tx() as conn:
            cur = conn.execute(
                """UPDATE cron_jobs SET running_since = ?, last_run_at = ?, updated_at = ?
                   WHERE id = ? AND running_since IS NULL""",
                (started_at, started_at, started_at, job_id),
            )
            claimed = cur.rowcount == 1
        if not claimed:
            raise CronError(f"任务正在执行中 · job is already running: {job_id}")

        timeout = float(job.get("timeout_seconds") or 600)
        try:
            result = await asyncio.wait_for(self._run_job_type(job), timeout=timeout + 5)
            if not isinstance(result, dict):
                result = {"status": "error", "reason": f"非法返回类型: {type(result).__name__}"}
        except asyncio.TimeoutError:
            result = {"status": "error", "reason": f"timeout after {timeout:g}s"}
        except Exception as exc:
            logger.exception("Cron job %s raised (run-once)", job_id)
            result = {"status": "error", "reason": f"{type(exc).__name__}: {exc}"[:500]}

        self._finish_job(
            job, result, started_at, int(time.time() * 1000) - started_ms,
            reschedule=False,
        )
        return result

    # ── seed system jobs ──────────────────────────────────────

    def _seed_system_jobs(self) -> None:
        """确保系统级任务存在，且 ``next_run_at`` 是未来时间（按表达式计算）。

        已存在的任务只补 ``next_run_at IS NULL``（从未排期）；**不覆盖**已过期的
        ``next_run_at`` —— 逾期的补跑由调度周期完成一次（§十五「只补跑一次」），
        跑完即写回未来的时间点。
        """
        ensure_schema()
        system_jobs = [
            {
                "id": "sys-curator",
                "name": "Curator周期整理",
                "schedule": "0 3 * * 0",  # Sundays at 3 AM
                "job_type": "curator",
            },
            {
                "id": "sys-backup",
                "name": "数据库备份",
                "schedule": "0 2 * * *",  # Daily at 2 AM
                "job_type": "backup",
            },
            {
                "id": "sys-cleanup",
                "name": "会话清理",
                "schedule": "0 4 * * *",  # Daily at 4 AM
                "job_type": "cleanup",
            },
        ]

        now_str = _fmt(_now())
        with _tx() as conn:
            for job in system_jobs:
                existing = conn.execute(
                    "SELECT id, next_run_at FROM cron_jobs WHERE id = ?", (job["id"],)
                ).fetchone()
                if existing is None:
                    conn.execute(
                        """INSERT INTO cron_jobs
                           (id, name, schedule, job_type, status, next_run_at,
                            run_count, timeout_seconds)
                           VALUES (?, ?, ?, ?, 'active', ?, 0, 600)""",
                        (job["id"], job["name"], job["schedule"], job["job_type"],
                         compute_next_run(job["schedule"])),
                    )
                elif not existing["next_run_at"]:
                    conn.execute(
                        "UPDATE cron_jobs SET next_run_at = ?, updated_at = ? WHERE id = ?",
                        (compute_next_run(job["schedule"]), now_str, job["id"]),
                    )

    # ── 僵尸占位清理 ──────────────────────────────────────────

    def _cleanup_zombies(self) -> int:
        """清理运行态僵尸占位：持有者已崩溃 → 清空 ``running_since``。

        控制态 ``status`` 不被动过 —— 任务因此不会被永久卡在「运行中」。
        """
        with _tx() as conn:
            rows = conn.execute(
                """SELECT id, running_since, timeout_seconds FROM cron_jobs
                   WHERE running_since IS NOT NULL"""
            ).fetchall()
            stale = []
            for r in rows:
                # 单条任务的占位容忍度不低于它自己的执行超时 —— 长任务执行中不会被误判为僵尸
                allowed = max(self.stale_running_timeout, float(r["timeout_seconds"] or 600) + 60)
                if _age_seconds(r["running_since"]) > allowed:
                    stale.append(r["id"])
            if stale:
                conn.executemany(
                    "UPDATE cron_jobs SET running_since = NULL, updated_at = ? WHERE id = ?",
                    [(_fmt(_now()), jid) for jid in stale],
                )
        for jid in stale:
            logger.warning("Cron job %s: running marker expired → reclaimed", jid)
        return len(stale)

    # ── 执行 ──────────────────────────────────────────────────

    async def _execute_due_jobs(self) -> tuple[int, int]:
        """找出到期任务并逐个执行；返回（执行数, 到期数）。"""
        now = _now()
        with _tx() as conn:
            due = conn.execute(
                """SELECT * FROM cron_jobs
                   WHERE status = 'active' AND next_run_at IS NOT NULL AND next_run_at <= ?""",
                (_fmt(now),),
            ).fetchall()

        jobs = [dict(r) for r in due]
        executed = 0
        for job in jobs:
            # 每条任务执行前续约：租约在长任务执行期间过期会让接管者与本实例交错
            if not self.lease.acquire():
                logger.warning(
                    "Cron: lease lost (%s) — 本轮剩余任务交给接管者 · stop this tick",
                    self.lease.holder(),
                )
                break
            outcome = await self._execute_job(job, now)
            if outcome != "skipped":
                executed += 1
        return executed, len(jobs)

    async def _execute_job(self, job: dict[str, Any], now: datetime) -> str:
        """执行单条任务：原子占位 → 执行 → 写运行日志 → 更新控制态与下次触发时间。"""
        job_id = job["id"]
        started_ms = int(time.time() * 1000)
        started_at = _fmt(now)

        # 原子占位：只有把 running_since 从 NULL 置位成功的实例才执行
        if not self._claim_job(job_id, started_at):
            logger.debug("Cron job %s already claimed — skip", job_id)
            return "skipped"

        timeout = float(job.get("timeout_seconds") or 600)
        try:
            # 执行体自身按声明超时收尾（见 _run_script 的子进程清理）；外层的
            # wait_for 只作兜底，留 5s 余量 —— 否则会在执行体清理子进程之前
            # 抢先把协程取消掉，留下孤儿进程。
            result = await asyncio.wait_for(self._run_job_type(job), timeout=timeout + 5)
            if not isinstance(result, dict):
                result = {"status": "error", "reason": f"非法返回类型: {type(result).__name__}"}
        except asyncio.TimeoutError:
            result = {"status": "error", "reason": f"timeout after {timeout:g}s"}
        except Exception as exc:  # 执行体崩溃 → 明确失败，不静默
            logger.exception("Cron job %s raised", job_id)
            result = {"status": "error", "reason": f"{type(exc).__name__}: {exc}"[:500]}

        duration_ms = int(time.time() * 1000) - started_ms
        return self._finish_job(job, result, started_at, duration_ms)

    def _claim_job(self, job_id: str, started_at: str) -> bool:
        """原子占位：``running_since IS NULL`` 是唯一成功的条件。"""
        with _tx() as conn:
            cur = conn.execute(
                """UPDATE cron_jobs
                   SET running_since = ?, last_run_at = ?, updated_at = ?
                   WHERE id = ? AND status = 'active' AND running_since IS NULL""",
                (started_at, started_at, started_at, job_id),
            )
            return cur.rowcount == 1

    def _finish_job(
        self,
        job: dict[str, Any],
        result: dict[str, Any],
        started_at: str,
        duration_ms: int,
        *,
        reschedule: bool = True,
    ) -> str:
        """写运行日志并把任务放回控制态，按结果更新失败计数/自动暂停/下次触发。

        ``reschedule=False``（手动 run-once）不动 ``next_run_at`` —— 人工触发不改变
        任务自身的节律。
        """
        job_id = job["id"]
        status = str(result.get("status") or "error")
        completed_at = _fmt(_now())
        error = result.get("reason") if status not in ("ok", "skipped") else None

        run_count = int(job.get("run_count") or 0) + 1
        fail_count = int(job.get("fail_count") or 0)
        control = job.get("status") or "active"

        if status == "ok":
            fail_count = 0
        elif status == "skipped":
            pass
        else:  # error / failed / 任何非 ok 非 skipped
            fail_count += 1

        max_runs = job.get("max_runs")
        if max_runs is not None and run_count >= int(max_runs):
            control = "disabled"
        elif status not in ("ok", "skipped") and fail_count >= self.max_consecutive_failures:
            control = "suspended"

        next_run = job.get("next_run_at") if not reschedule else None
        if not next_run:
            next_run = compute_next_run(job["schedule"])

        with _tx() as conn:
            conn.execute(
                """INSERT INTO cron_run_log
                   (job_id, status, started_at, completed_at, duration_ms, error, output)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (job_id, status, started_at, completed_at, duration_ms,
                 error, str(result)),
            )
            conn.execute(
                """UPDATE cron_jobs
                   SET status = ?, next_run_at = ?, last_result = ?, last_error = ?,
                       run_count = ?, fail_count = ?, running_since = NULL, updated_at = ?
                   WHERE id = ?""",
                (control, next_run, status, error, run_count, fail_count,
                 completed_at, job_id),
            )

        if status == "ok":
            logger.info("Cron job %s completed: %s (next: %s)", job_id, status, next_run)
        elif control == "suspended":
            logger.warning(
                "Cron job %s 连续失败 %d 次 → 自动暂停 · suspended after %d consecutive failures",
                job_id, fail_count, fail_count,
            )
        else:
            logger.warning("Cron job %s finished with %s: %s", job_id, status, error)
        return status

    # ── 执行体分发 ────────────────────────────────────────────

    async def _run_job_type(self, job: dict[str, Any]) -> dict[str, Any]:
        """按执行体类型分发。未实现/未知类型 → 明确失败（不得记 success）。"""
        job_type = job.get("job_type")

        if job_type == "script":
            return await self._run_script(job)
        if job_type == "curator":
            return await self._run_curator(job)
        if job_type == "backup":
            return await self._run_backup()
        if job_type == "cleanup":
            return await self._run_cleanup()
        if job_type == "agent":
            # 智能体执行体（归属环境加载、Story 载体、结果投递）属于后续批次
            return {
                "status": "error",
                "reason": "job_type 'agent' 尚未实现（本批次不含智能体执行体）",
            }
        if job_type not in VALID_JOB_TYPES:
            return {"status": "error", "reason": f"未知执行体类型 · unknown job type: {job_type!r}"}
        return {"status": "error", "reason": f"执行体 {job_type!r} 无实现路径"}

    async def _run_script(self, job: dict[str, Any]) -> dict[str, Any]:
        """纯脚本执行体（§二 2.1（一））：直跑命令行，无智能体参与。

        退出码 0 = ok，非 0 = error（附 stderr 摘要）。输出落 cron_run_log。
        """
        command = str(job.get("command") or "").strip()
        if not command:
            return {"status": "error", "reason": "script 任务缺少 command"}

        env = os.environ.copy()
        env["SHEPHERD_CRON_JOB_ID"] = str(job.get("id") or "")
        if job.get("profile"):
            env.setdefault("SHEPHERD_PROFILE", str(job["profile"]))

        timeout = float(job.get("timeout_seconds") or 600)
        proc = await asyncio.create_subprocess_shell(
            command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            try:  # 收尾：reap 进程并关闭管道（避免留下未关闭的 transport）
                await asyncio.wait_for(proc.communicate(), timeout=5)
            except Exception:
                proc.kill()
                await proc.wait()
            return {"status": "error", "reason": f"脚本超时 · script timeout after {timeout:g}s"}

        stdout = (out or b"").decode("utf-8", "replace")[:2000]
        stderr = (err or b"").decode("utf-8", "replace")[:2000]
        if proc.returncode == 0:
            return {"status": "ok", "exit_code": 0, "stdout": stdout}
        return {
            "status": "error",
            "reason": f"exit_code={proc.returncode}: {stderr[-300:] or stdout[-300:]}",
            "exit_code": proc.returncode,
        }

    async def _run_curator(self, job: dict[str, Any] | None = None) -> dict[str, Any]:
        """记忆整理（每周）：调用真实的 MemoryCurator 跑一轮。"""
        from ..memory.curator import MemoryCurator
        from ..memory_backend import ImprintBackend
        from ..paths import get_memory_db_path

        db_path = get_memory_db_path()
        if not os.path.isfile(db_path):
            return {"status": "error", "reason": f"memory.db 不存在 · not found: {db_path}"}
        try:
            backend = ImprintBackend(db_path=db_path)
            report = await MemoryCurator(backend, db_path=db_path).run_weekly()
        except Exception as exc:
            return {"status": "error", "reason": f"curator failed: {exc}"[:500]}
        if report.errors:
            return {"status": "error", "reason": f"curator errors: {report.errors}"[:500]}
        return {
            "status": "ok",
            "action": "curator_cycle",
            "actions": report.total_actions,
            "short_to_decay": report.short_to_decay,
            "decay_to_long": report.decay_to_long,
        }

    async def _run_backup(self) -> dict[str, Any]:
        """备份 **memory.db**（核心资产，不可丢失）到 ``<data>/backups/``。

        用 SQLite backup API（WAL 安全），保留最近 7 份。runtime.db 按数据分层
        定位为「可随时重建」，不参与备份（见 docs/architecture.md 数据分层）。
        """
        from ..paths import get_memory_db_path

        try:
            db_path = get_memory_db_path()
            if not os.path.isfile(db_path):
                return {"status": "error", "reason": f"memory.db 不存在 · not found: {db_path}"}

            backup_dir = os.path.join(os.path.dirname(db_path), "backups")
            os.makedirs(backup_dir, exist_ok=True)

            timestamp = _now().strftime("%Y%m%d_%H%M%S")
            backup_path = os.path.join(backup_dir, f"memory_{timestamp}.db")

            src = sqlite3.connect(db_path)
            dst = sqlite3.connect(backup_path)
            try:
                src.backup(dst)
            finally:
                src.close()
                dst.close()

            # Cleanup old backups (keep last 7)
            backups = sorted(Path(backup_dir).glob("memory_*.db"))
            for old in backups[:-7]:
                old.unlink()

            logger.info("Backup: memory.db → %s", backup_path)
            return {"status": "ok", "path": backup_path, "source": db_path}
        except Exception as e:
            return {"status": "error", "reason": str(e)}

    async def _run_cleanup(self) -> dict[str, Any]:
        """清理 30 天前已结束的会话。"""
        try:
            with _tx() as conn:
                result = conn.execute(
                    """DELETE FROM sessions
                       WHERE ended_at IS NOT NULL
                       AND ended_at < datetime('now', '-30 days', 'localtime')"""
                )
                deleted = result.rowcount
            logger.info("Cleanup: removed %d old sessions", deleted)
            return {"status": "ok", "deleted_sessions": deleted}
        except Exception as e:
            return {"status": "error", "reason": str(e)}

    # ── Profile lifecycle hooks ───────────────────────────────

    def on_profile_suspended(self, profile_id: str) -> None:
        """归属智能体被停用 → 其名下任务进入 suspended（控制态）。"""
        ensure_schema()
        with _tx() as conn:
            conn.execute(
                "UPDATE cron_jobs SET status = 'suspended' WHERE profile = ? AND status = 'active'",
                (profile_id,),
            )
        logger.info("Cron jobs for profile %s → suspended", profile_id)

    def on_profile_archived(self, profile_id: str) -> None:
        """归属智能体被归档 → 其名下任务 disabled。"""
        ensure_schema()
        with _tx() as conn:
            conn.execute(
                "UPDATE cron_jobs SET status = 'disabled' WHERE profile = ?",
                (profile_id,),
            )
        logger.info("Cron jobs for profile %s → disabled", profile_id)

    def on_profile_activated(self, profile_id: str) -> None:
        """归属智能体恢复 → 其名下被停用/暂停的任务回到 active（重算下次触发）。"""
        ensure_schema()
        now_str = _fmt(_now())
        with _tx() as conn:
            rows = conn.execute(
                """SELECT id, schedule FROM cron_jobs
                   WHERE profile = ? AND status IN ('suspended', 'disabled')""",
                (profile_id,),
            ).fetchall()
            for row in rows:
                conn.execute(
                    """UPDATE cron_jobs SET status = 'active', next_run_at = ?,
                       fail_count = 0, updated_at = ? WHERE id = ?""",
                    (compute_next_run(row["schedule"]), now_str, row["id"]),
                )
        logger.info("Cron jobs for profile %s → active (%d)", profile_id, len(rows))


def _age_seconds(ts: str | None) -> float:
    """本地时间字符串距今秒数（解析失败视为「非常旧」，可被清理）。"""
    if not ts:
        return float("inf")
    try:
        return (_now() - datetime.strptime(ts, _TS_FMT)).total_seconds()
    except Exception:
        return float("inf")


# ── 网关接线 · Gateway startup hook ─────────────────────────

def start_cron_scheduler(
    profile: str | None = None,
    config: dict[str, Any] | None = None,
    *,
    check_interval: float | None = None,
):
    """随网关启动拉起调度循环（后台守护线程）。

    受 ``deployment.cron_enabled`` 开关控制（默认 false：不启动，不查询不执行）。
    返回线程对象；未启用则返回 None。调度器随网关进程生命周期 —— 网关停机即停止，
    不产生孤儿定时器（见 docs/design/scheduling.md §六）。
    """
    import threading

    deployment = (config or {}).get("deployment", {}) or {}
    if not deployment.get("cron_enabled", False):
        logger.info(
            "Cron scheduler disabled by config (deployment.cron_enabled=false) — 未启动 · not started"
        )
        return None

    interval = check_interval
    if interval is None:
        interval = deployment.get("cron", {}).get("check_interval", DEFAULT_CHECK_INTERVAL)

    scheduler = CronScheduler(check_interval=interval, profile=profile)

    def _loop() -> None:
        try:
            asyncio.run(scheduler.run())
        except Exception:
            logger.exception("Cron scheduler thread exited unexpectedly")

    thread = threading.Thread(target=_loop, daemon=True, name="cron-scheduler")
    thread.start()
    print(
        f"[cron] scheduler started — profile={profile or 'default'} "
        f"check={interval}s owner={_lease_owner()}",
        flush=True,
    )
    return thread


if __name__ == "__main__":  # 手工冒烟：python -m shepherd.cron.scheduler [seconds]
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    _seconds = float(sys.argv[1]) if len(sys.argv) > 1 else float(DEFAULT_CHECK_INTERVAL)

    async def _smoke() -> None:
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(_seconds, stop.set)
        await CronScheduler(check_interval=min(_seconds, 5)).run(stop)

    asyncio.run(_smoke())
