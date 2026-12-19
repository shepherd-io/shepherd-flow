"""cron 执行 ↔ flow.db ``agent_runs`` 运行身份的桥（0.3.1 · S3-b）。

Design: docs/design/scheduling.md（「cron 执行 ↔ agent_runs 运行身份」一节）

职责边界：

- **只做连接与事务**：``flow.db`` 的连接（缺库 / 缺表时幂等补 schema，走
  ``flow.db.ensure_schema`` 的升级基线闸门）与 ``BEGIN IMMEDIATE`` 事务边界。
  字段映射与状态机判定全部在 :mod:`shepherd.flow.agent_run_lifecycle` 的 cron
  入口（``create_cron_run`` / ``claim_cron_run`` / …）。
- **失败语义**：生命周期判定失败（:class:`~shepherd.flow.agent_run_lifecycle.LifecycleError`）
  时事务**提交**已发生的判定写入（例如租约过期触发的惰性收尾），再把异常抛给调用方
  决定收尾；其它异常（磁盘 / 锁 / schema 不可用）回滚，不留半条 run。
- **错误码**沿用设计 §二 的稳定码（只增不改）。
"""

from __future__ import annotations

import logging
import os
import sqlite3
from typing import Any

from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import agent_run_lifecycle as lifecycle
from shepherd.paths import get_flow_db_path

logger = logging.getLogger("shepherd.cron")

# ── 稳定错误码（设计 §二；只使用这些码，别处按字面量引用）────────────────────

#: 建 run 失败（fail closed：不执行任务）。
CODE_RUN_CREATE_FAILED = "cron_run_create_failed"
#: claim run 失败（不执行任务；取消刚建的 queued run）。
CODE_RUN_CLAIM_FAILED = "cron_run_claim_failed"
#: 执行体失败 / 意外异常。
CODE_EXECUTION_FAILED = "cron_execution_failed"
#: 执行超时。
CODE_TIMEOUT = "cron_timeout"
#: run 租约丢失（心跳 ``stale_attempt``）——不再写 run 终态。
CODE_LEASE_LOST = "cron_lease_lost"
#: 进程被杀 / 中断（留给 S3-c 对账使用）。
CODE_INTERRUPTED = "cron_interrupted"
#: 僵尸占位回收（留给 S3-c 对账使用）。
CODE_ZOMBIE_RECLAIMED = "cron_zombie_reclaimed"
#: run 终态写入失败（占位保留，交给后续对账）。
CODE_RUN_FINISH_FAILED = "cron_run_finish_failed"
#: 运行日志占位 / 更新写入失败（setup 阶段失败，不执行任务）。
CODE_RUN_LOG_FAILED = "cron_run_log_failed"
#: 执行体返回 ``waiting`` —— 0.3.1 不支持 cron run 等待人工输入。
CODE_WAITING_UNSUPPORTED = "cron_waiting_unsupported"

#: 心跳周期 = 生命周期同真源（30s 心跳 / 90s lease）。
HEARTBEAT_INTERVAL_SECONDS = lifecycle.HEARTBEAT_INTERVAL_MS / 1000.0

#: 生命周期错误类型 / 判定码的转发（cron 侧不直接依赖 flow 模块的内部命名）。
LifecycleError = lifecycle.LifecycleError
CODE_STALE_ATTEMPT = lifecycle.CODE_STALE_ATTEMPT


def is_stale_attempt(exc: BaseException) -> bool:
    """``exc`` 是否 ``stale_attempt``（attempt 已不是当前 active / 租约过期）。"""
    return isinstance(exc, lifecycle.LifecycleError) and exc.code == CODE_STALE_ATTEMPT


# ── flow.db 连接 / 事务 ───────────────────────────────────────────────────


def _connect(path: str) -> sqlite3.Connection:
    """打开**已存在**的 flow.db：``isolation_level=None`` 便于手写 ``BEGIN IMMEDIATE``。"""
    conn = sqlite3.connect(
        f"file:{path}?mode=rw",
        uri=True,
        timeout=15.0,
        isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _open_flow_connection() -> sqlite3.Connection:
    """打开 flow.db；缺库 / 缺 ``agent_runs`` 表时先幂等补 schema。

    ``flow.db.ensure_schema()`` 自带升级基线闸门（``schema_unsupported`` 直接抛），
    所以这里不会悄悄改一个不支持的老库 —— 抛出后由调用方按「建 run 失败」收尾。
    """
    path = get_flow_db_path()
    if os.path.exists(path):
        conn = _connect(path)
        if guard.has_table(conn, "agent_runs"):
            return conn
        conn.close()
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    from shepherd.flow import db as flow_db

    flow_db.ensure_schema(path)
    return _connect(path)


class _FlowTransaction:
    """flow.db 的 ``BEGIN IMMEDIATE`` 事务（同类实现，不用 ``@contextmanager``）。

    🔴 不能用 ``contextlib.contextmanager``：Python 3.11+ 的生成器上下文管理器在
    异常离开 ``with`` 时会重设 ``exc.__traceback__``，而 :class:`LifecycleError`
    是冻结 dataclass（``__setattr__`` 被禁）⇒ 抛 ``FrozenInstanceError`` 把原始
    判定码吞掉。
    """

    def __init__(self) -> None:
        self.conn: sqlite3.Connection | None = None

    def __enter__(self) -> sqlite3.Connection:
        conn = _open_flow_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
        except BaseException:
            conn.close()
            raise
        self.conn = conn
        return conn

    def __exit__(self, exc_type: Any, exc: BaseException | None, tb: Any) -> bool:
        conn = self.conn
        if conn is None:  # pragma: no cover - __enter__ 失败时不会进来
            return False
        try:
            if exc is None:
                conn.execute("COMMIT")
            elif isinstance(exc, lifecycle.LifecycleError):
                # 判定失败也可能已写入（惰性过期 / attempt→stale / run→interrupted）——
                # 与 flow/commands.py 同一语义：提交已发生的判定，异常原样往上抛。
                try:
                    conn.execute("COMMIT")
                except sqlite3.Error:  # pragma: no cover - 提交失败只能放弃
                    logger.warning("flow.db 提交失败（cron run 生命周期判定）", exc_info=True)
            else:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:  # pragma: no cover - 回滚失败无更好处置
                    logger.warning("flow.db 回滚失败（cron run 生命周期判定）", exc_info=True)
        finally:
            conn.close()
        return False


def _flow_tx() -> _FlowTransaction:
    return _FlowTransaction()


# ── 对外入口（调度器调用；同步、短事务）────────────────────────────────────


def create_run(
    *,
    job_id: str,
    owner_profile: str,
    trigger_kind: str,
    run_marker: str,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """创建 cron run（``kind=cron`` / ``status=queued``）；返回 run 投影。"""
    stamp = int(now_ms if now_ms is not None else guard.now_ms())
    with _flow_tx() as conn:
        outcome = lifecycle.create_cron_run(
            conn,
            job_id=job_id,
            owner_profile=owner_profile,
            trigger_kind=trigger_kind,
            run_marker=run_marker,
            now_ms=stamp,
        )
    return dict(outcome["run"])


def claim_run(
    *,
    job_id: str,
    run_id: str,
    worker_id: str = "",
    now_ms: int | None = None,
) -> dict[str, Any]:
    """claim cron run（建 active attempt）；返回 ``{"run", "attempt"}``。"""
    stamp = int(now_ms if now_ms is not None else guard.now_ms())
    with _flow_tx() as conn:
        return lifecycle.claim_cron_run(
            conn,
            job_id=job_id,
            run_id=run_id,
            worker_id=worker_id,
            now_ms=stamp,
        )


def heartbeat(*, job_id: str, run_id: str, attempt_id: str, now_ms: int | None = None) -> dict[str, Any]:
    """续租（90s）；``stale_attempt`` 由调用方判定（:func:`is_stale_attempt`）。"""
    stamp = int(now_ms if now_ms is not None else guard.now_ms())
    with _flow_tx() as conn:
        return lifecycle.heartbeat_cron_run(
            conn,
            job_id=job_id,
            run_id=run_id,
            attempt_id=attempt_id,
            now_ms=stamp,
        )


def finish_run(
    *,
    job_id: str,
    run_id: str,
    attempt_id: str,
    status: str = "succeeded",
    error_code: str = "",
    error_summary: str = "",
    now_ms: int | None = None,
) -> dict[str, Any]:
    """写 run / attempt 终态（``succeeded`` / ``failed``）。"""
    stamp = int(now_ms if now_ms is not None else guard.now_ms())
    with _flow_tx() as conn:
        return lifecycle.finish_cron_run(
            conn,
            job_id=job_id,
            run_id=run_id,
            attempt_id=attempt_id,
            status=status,
            error_code=error_code,
            error_summary=error_summary,
            now_ms=stamp,
        )


def cancel_run(
    *,
    job_id: str,
    run_id: str,
    reason: str = "",
    now_ms: int | None = None,
) -> dict[str, Any]:
    """取消尚未执行的 cron run（claim 失败时释放 queued run）。"""
    stamp = int(now_ms if now_ms is not None else guard.now_ms())
    with _flow_tx() as conn:
        return lifecycle.cancel_cron_run(
            conn,
            job_id=job_id,
            run_id=run_id,
            reason=reason,
            now_ms=stamp,
        )


__all__ = [
    "CODE_EXECUTION_FAILED",
    "CODE_INTERRUPTED",
    "CODE_LEASE_LOST",
    "CODE_RUN_CLAIM_FAILED",
    "CODE_RUN_CREATE_FAILED",
    "CODE_RUN_FINISH_FAILED",
    "CODE_RUN_LOG_FAILED",
    "CODE_STALE_ATTEMPT",
    "CODE_TIMEOUT",
    "CODE_WAITING_UNSUPPORTED",
    "CODE_ZOMBIE_RECLAIMED",
    "HEARTBEAT_INTERVAL_SECONDS",
    "LifecycleError",
    "cancel_run",
    "claim_run",
    "create_run",
    "finish_run",
    "heartbeat",
    "is_stale_attempt",
]
