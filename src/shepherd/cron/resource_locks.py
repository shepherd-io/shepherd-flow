"""命名资源锁（0.10.0 · #123）—— 跨任务互斥，DB 持令牌 + TTL。

设计 · Design: docs/design/scheduling.md（「命名资源锁」）

- 一行 = 一个锁名当前的持有者（``cron_resource_locks``，``name`` 主键）。
- **全有或全无**：``acquire`` 在一个事务里按名字**字典序**逐个 ``INSERT … ON CONFLICT
  DO UPDATE … WHERE expires_at <= now``（过期行条件回收）；任一名被活跃持有 ⇒ 抛
  :class:`ResourceLockBusy`（事务回滚，不留半份）。
- **崩溃 / 重启安全**：令牌在库里，TTL 过期即可被条件回收 —— 不靠进程内状态。
- **续期**：执行期间由 run 心跳调 :func:`renew`；续到的行数少于应持数量 ⇒ 调用方按
  ``lease_lost`` 走现有取消 / 对账路径。
- 时间统一 epoch 秒（``expires_at REAL``）—— 与 :class:`cron.lease.Lease` 同口径。
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from .storage import CronError, _fmt, _now, _tx

#: 锁 TTL 下限（秒）—— 短于 2 分钟的锁对重启 / 慢执行没有保护意义。
MIN_LOCK_TTL_SECONDS = 120


class ResourceLockBusy(CronError):
    """锁名被活跃持有 · Resource lock busy.

    ``conflicts`` 是 ``[{name, job_id, holder_run_id, expires_at}]``（**不含**
    ``holder`` 令牌本身以外的任何敏感信息 —— 令牌也不是 secret）。
    """

    def __init__(self, conflicts: list[dict[str, Any]], message: str | None = None) -> None:
        self.conflicts = conflicts
        names = ", ".join(str(c.get("name")) for c in conflicts) or "?"
        super().__init__(message or f"resource lock busy: {names}")


def lock_ttl_seconds(timeout_seconds: Any) -> int:
    """锁 TTL = ``max(120, timeout_seconds + 60)``（执行超时后仍留 60 秒余量）。"""
    try:
        timeout = float(timeout_seconds)
    except (TypeError, ValueError):
        timeout = 600.0
    if timeout < 0:
        timeout = 0.0
    return int(max(MIN_LOCK_TTL_SECONDS, timeout + 60))


def _now_str(now: float) -> str:
    try:
        return _fmt(datetime.fromtimestamp(float(now)))
    except (OverflowError, OSError, ValueError):
        return _fmt(_now())


def _row_conflict(row: Any) -> dict[str, Any]:
    return {
        "name": row["name"],
        "job_id": row["job_id"],
        "holder_run_id": row["holder_run_id"],
        "acquired_at": row["acquired_at"],
        "expires_at": row["expires_at"],
    }


def acquire(
    job_id: str,
    names: list[str] | tuple[str, ...],
    holder: str,
    ttl_seconds: float,
    *,
    now: float | None = None,
) -> list[str]:
    """原子占位（全有或全无）。返回实际占到的锁名（字典序）。

    Raises:
        ResourceLockBusy: 任一名被活跃持有（事务回滚，不留半份）。
    """
    wanted = sorted({str(n) for n in names if str(n).strip()})
    if not wanted:
        return []
    moment = float(time.time() if now is None else now)
    now_str = _now_str(moment)
    expires_at = moment + max(1.0, float(ttl_seconds))
    conflicts: list[dict[str, Any]] = []

    with _tx() as conn:
        for name in wanted:
            cur = conn.execute(
                """INSERT INTO cron_resource_locks
                       (name, holder, holder_run_id, job_id, acquired_at, expires_at, updated_at)
                   VALUES (?, ?, NULL, ?, ?, ?, ?)
                   ON CONFLICT(name) DO UPDATE SET
                       holder = excluded.holder,
                       holder_run_id = NULL,
                       job_id = excluded.job_id,
                       acquired_at = excluded.acquired_at,
                       expires_at = excluded.expires_at,
                       updated_at = excluded.updated_at
                   WHERE cron_resource_locks.expires_at <= ?""",
                (name, holder, str(job_id), now_str, expires_at, now_str, moment),
            )
            if cur.rowcount != 1:
                row = conn.execute(
                    "SELECT name, job_id, holder_run_id, acquired_at, expires_at "
                    "FROM cron_resource_locks WHERE name = ?",
                    (name,),
                ).fetchone()
                if row is not None:
                    conflicts.append(_row_conflict(row))
                else:  # 理论不可达（rowcount 0 而查询无行）—— 仍按冲突处理，绝不静默
                    conflicts.append(
                        {
                            "name": name,
                            "job_id": "",
                            "holder_run_id": None,
                            "acquired_at": None,
                            "expires_at": None,
                        }
                    )
        if conflicts:
            raise ResourceLockBusy(conflicts)
    return wanted


def bind_holder(holder: str, run_id: str | None) -> int:
    """把占位时的 ``holder`` 绑定到本轮 ``run_id``（建 run 之后调用）。"""
    if not run_id:
        return 0
    with _tx() as conn:
        cur = conn.execute(
            "UPDATE cron_resource_locks SET holder_run_id = ?, updated_at = ? WHERE holder = ?",
            (str(run_id), _fmt(_now()), str(holder)),
        )
        return int(cur.rowcount or 0)


def renew(holder: str, ttl_seconds: float, *, now: float | None = None) -> int:
    """续期：把该 holder 名下**尚未过期**的锁推到 ``now + ttl``；返回续到的行数。"""
    moment = float(time.time() if now is None else now)
    expires_at = moment + max(1.0, float(ttl_seconds))
    with _tx() as conn:
        cur = conn.execute(
            "UPDATE cron_resource_locks SET expires_at = ?, updated_at = ? "
            "WHERE holder = ? AND expires_at > ?",
            (expires_at, _fmt(_now()), str(holder), moment),
        )
        return int(cur.rowcount or 0)


def release(holder: str) -> int:
    """释放该 holder 名下的全部锁（只删自己的 —— 条件按 holder）。"""
    with _tx() as conn:
        cur = conn.execute("DELETE FROM cron_resource_locks WHERE holder = ?", (str(holder),))
        return int(cur.rowcount or 0)


def cleanup(*, now: float | None = None) -> int:
    """回收全部过期行（``tick`` 每轮调用；幂等）。"""
    moment = float(time.time() if now is None else now)
    with _tx() as conn:
        cur = conn.execute(
            "DELETE FROM cron_resource_locks WHERE expires_at <= ?", (moment,)
        )
        return int(cur.rowcount or 0)


def release_for_job(job_id: str, *, holder_run_id: str | None = None) -> int:
    """清僵尸占位后按 ``job_id`` 清理该任务遗留的锁（条件删除，不误删新持有者）。

    条件：``job_id`` 匹配 **且** 该行没有绑定 run（``holder_run_id IS NULL``）或绑定的
    正是那个僵尸 ``run_id``。别的任务（不同 ``job_id``）/ 新持有者（新 ``holder`` 绑定
    了新 run）都不受影响。
    """
    with _tx() as conn:
        if holder_run_id:
            cur = conn.execute(
                "DELETE FROM cron_resource_locks WHERE job_id = ? "
                "AND (holder_run_id IS NULL OR holder_run_id = ?)",
                (str(job_id), str(holder_run_id)),
            )
        else:
            cur = conn.execute(
                "DELETE FROM cron_resource_locks WHERE job_id = ? AND holder_run_id IS NULL",
                (str(job_id),),
            )
        return int(cur.rowcount or 0)


def active_for(
    names: list[str] | tuple[str, ...] | None = None,
    *,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """当前活跃持有者（只读；``names=None`` ⇒ 全表）。"""
    moment = float(time.time() if now is None else now)
    wanted = [str(n) for n in (names or []) if str(n).strip()]
    sql = (
        "SELECT name, holder, holder_run_id, job_id, acquired_at, expires_at "
        "FROM cron_resource_locks WHERE expires_at > ?"
    )
    params: list[Any] = [moment]
    if wanted:
        placeholders = ",".join("?" for _ in wanted)
        sql += f" AND name IN ({placeholders})"
        params.extend(wanted)
    sql += " ORDER BY name"
    with _tx() as conn:
        rows = conn.execute(sql, tuple(params)).fetchall()
    return [dict(r) for r in rows]


def active_for_job(job_id: str) -> list[dict[str, Any]]:
    """某任务当前**仍持有**的锁（``show`` 展示 / 排障用）。"""
    with _tx() as conn:
        rows = conn.execute(
            "SELECT name, holder, holder_run_id, job_id, acquired_at, expires_at "
            "FROM cron_resource_locks WHERE job_id = ? ORDER BY name",
            (str(job_id),),
        ).fetchall()
    return [dict(r) for r in rows]


__all__ = [
    "MIN_LOCK_TTL_SECONDS",
    "ResourceLockBusy",
    "acquire",
    "active_for",
    "active_for_job",
    "bind_holder",
    "cleanup",
    "lock_ttl_seconds",
    "release",
    "release_for_job",
    "renew",
]
