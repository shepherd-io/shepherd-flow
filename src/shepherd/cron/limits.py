"""执行额度与续期 — bounded 默认 · human-approved 持久排班 / 追加 max_runs（#120）。

设计文档 · Design: docs/design/scheduling.md §9.1

三条不变式（逐条可测 · each testable）:

  1. **bounded 是默认** —— 智能体创建任务必须显式给 ``max_runs`` 且 ≤ 上限（见
     ``tools/cron_tool.py`` 边界 4）；本模块不提供任何「免审批」的额度变更入口。
  2. **额度变更必须人类批准** —— 续期（追加 ``max_runs``）或改成持久排班
     （``max_runs = NULL``）都走既有审批引擎（``action='cron.renew'``，P0 发卡等
     决策；拒绝 / 超时 fail-closed）。批准记录 = ``cron_grants`` 一行：
     审批 ID / 审批人 / 理由 / review 日期 / 撤销，一样不少。
  3. **幂等** —— ``UNIQUE(job_id, request_id)``：同一 request ID 重试只落一行、
     只应用一次；续期不动 ``job_id`` / ``run_count`` / 运行历史 / 审批轨迹。

数据（runtime.db · 与 ``cron/storage.py::ensure_schema`` 同一份 schema 自愈）:

  - ``cron_jobs.base_max_runs``       创建时的 bounded 上限（撤销时据此重算）
  - ``cron_jobs.stop_reason``         停止原因：``max_runs_exhausted`` / ``grant_revoked`` /
                                      ``expired``（时间上限到期 · #521）
  - ``cron_jobs.exhaustion_notified_at``  耗尽前通知已发（只提醒一次）
  - ``cron_grants``                   批准记录（request_id / approval_id / 审批人 /
                                      review 日期 / 状态 / 撤销）

状态机（``cron_grants.status``）::

    pending ──approve──▶ active ──revoke──▶ revoked
       │
       ├──reject──▶ denied
       └──timeout─▶ timeout

撤销语义：
  - 生效上限 = ``base_max_runs + Σ(active extend.added_runs)``；有 active 的
    ``persistent`` 批准 ⇒ 无上限（``max_runs = NULL``）。
  - 撤销后按上面的公式重算；若 ``run_count`` 已达重算后的上限 ⇒ 任务转
    ``disabled`` 且 ``stop_reason='grant_revoked'``（停止原因写得明明白白）。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

from . import storage as _storage

# ── 批准种类 · Grant kinds ───────────────────────────────────────────
GRANT_EXTEND = "extend"          # 追加 max_runs（额度续期）
GRANT_PERSISTENT = "persistent"  # 持久排班（无上限）
GRANT_UNTIL = "until"            # 推后时间上限 until（#521）
GRANT_KINDS = (GRANT_EXTEND, GRANT_PERSISTENT, GRANT_UNTIL)

# ── 批准记录状态 · Grant statuses ───────────────────────────────────
STATUS_PENDING = "pending"
STATUS_ACTIVE = "active"
STATUS_DENIED = "denied"
STATUS_TIMEOUT = "timeout"
STATUS_REVOKED = "revoked"
GRANT_STATUSES = (
    STATUS_PENDING, STATUS_ACTIVE, STATUS_DENIED, STATUS_TIMEOUT, STATUS_REVOKED,
)

# ── 停止原因 · Stop reasons（cron_jobs.stop_reason 的取值集合）──────
STOP_MAX_RUNS = "max_runs_exhausted"  # 执行次数用尽（bounded 上限）
STOP_GRANT_REVOKED = "grant_revoked"  # 批准被撤销后重算上限，已达上限
STOP_EXPIRED = "expired"              # 时间上限到期（until 已过 · #521）

# ── 先到先停：哪个上限先到 · Which bound stops first（#521 §6.3）──────
BASIS_RUNS = "runs"
BASIS_UNTIL = "until"

# ── 阈值 · Thresholds ────────────────────────────────────────────────
REVIEW_DAYS_DEFAULT = 30
REVIEW_DAYS_MAX = 365
EXHAUSTION_WARN_RUNS = 5   # 剩余执行次数 ≤ 该值 ⇒ 耗尽前通知 owner（一次）
MAX_REQUEST_ID_LEN = 128
#: 估算耗尽时刻时最多迭代的调度周期数（防御畸形表达式造成长循环）
_ESTIMATE_MAX_STEPS = 5000


def _fmt(ts: datetime) -> str:
    return _storage._fmt(ts)


def review_date(days: int) -> str:
    """review 日期（``days`` 天后，本地时间字符串）· Review date ``days`` from now."""
    return _fmt(_storage._now() + timedelta(days=int(days)))


def _parse_ts(value: Any) -> datetime | None:
    try:
        return datetime.strptime(str(value), _storage._TS_FMT)
    except (TypeError, ValueError):
        return None


# ── 展示口径 · Derived views ─────────────────────────────────────────


def runs_remaining(job: dict[str, Any]) -> int | None:
    """剩余执行次数；无上限（持久 / 无 ``max_runs``）⇒ ``None``。"""
    max_runs = job.get("max_runs")
    if max_runs is None:
        return None
    return max(0, int(max_runs) - int(job.get("run_count") or 0))


def estimated_exhaustion_at(
    job: dict[str, Any], *, now: datetime | None = None
) -> str | None:
    """预计耗尽时刻（本地时间字符串）；算不出来 / 无上限 ⇒ ``None``。

    - 已耗尽（剩余 0）⇒ 最近一轮的执行时间（``last_run_at``）
    - 任务不在 active（停用 / 暂停）⇒ ``None``（不预测未在跑的节律）
    - 否则从 ``next_run_at`` 起再推 ``剩余 - 1`` 个周期：最后一轮触发的时刻
    """
    remaining = runs_remaining(job)
    if remaining is None:
        return None
    if remaining <= 0:
        return job.get("last_run_at") or None
    if str(job.get("status") or "") != "active":
        return None
    schedule = str(job.get("schedule") or "")
    base = _parse_ts(job.get("next_run_at")) or (now or _storage._now())
    if remaining - 1 > _ESTIMATE_MAX_STEPS:
        return None
    from .scheduler import compute_next_run  # 延迟 import：避免与 scheduler 形成环

    try:
        ts = _fmt(base)
        for _ in range(int(remaining) - 1):
            ts = compute_next_run(schedule, base=_parse_ts(ts))
        return ts
    except Exception:  # noqa: BLE001 - 估算失败不炸展示面（如实返回 None）
        return None


def _until_of(job: dict[str, Any]) -> str | None:
    """任务行的 ``until``（归一化本地时间字符串）；空 ⇒ ``None``（不限期）."""
    raw = job.get("until")
    return str(raw) if raw else None


def _stop_projection(
    job: dict[str, Any], *, exhaustion: str | None
) -> tuple[str | None, str | None]:
    """两维上限 → ``(estimated_stop_at, stop_basis)``（#521 §6.3 · 先到先停）.

    - 只在 ``status == 'active'`` 时预测（停机了看 ``stop_reason``，不预测）；
    - ``estimated_stop_at`` = ``min(次数耗尽预估, until)``：只有一个就用那个，都没有 ⇒ ``None``；
    - ``stop_basis`` = 哪个上限先到（``runs`` / ``until``）；并列 ⇒ ``runs``
      （``until`` 含端点：这一秒的运算被允许，是次数把它停下的）。
    """
    if str(job.get("status") or "") != "active":
        return None, None
    until = _until_of(job)
    if exhaustion is None and until is None:
        return None, None
    if exhaustion is None:
        return until, BASIS_UNTIL
    if until is None:
        return exhaustion, BASIS_RUNS
    if exhaustion <= until:
        return exhaustion, BASIS_RUNS
    return until, BASIS_UNTIL


def limit_view(job: dict[str, Any]) -> dict[str, Any]:
    """额度展示字段：剩余 runs / 预计耗尽时间 / 时间上限 / 预计停止时刻 / 先到先停依据."""
    exhaustion = estimated_exhaustion_at(job)
    estimated_stop_at, stop_basis = _stop_projection(job, exhaustion=exhaustion)
    return {
        "runs_remaining": runs_remaining(job),
        "estimated_exhaustion_at": exhaustion,
        "until": _until_of(job),
        "estimated_stop_at": estimated_stop_at,
        "stop_basis": stop_basis,
    }


def review_due(job: dict[str, Any], grant: dict[str, Any], *, now: datetime | None = None) -> bool:
    """批准记录的 review 日期是否已过（展示用）。"""
    review_at = _parse_ts(grant.get("review_at"))
    if review_at is None:
        return False
    return (now or _storage._now()) >= review_at


# ── 批准记录读取 · Grant reads ───────────────────────────────────────


def _grant_row(row: Any) -> dict[str, Any]:
    return dict(row)


def get_grant(grant_id: str) -> dict[str, Any] | None:
    _storage.ensure_schema()
    with _storage._tx() as conn:
        row = conn.execute("SELECT * FROM cron_grants WHERE id = ?", (grant_id,)).fetchone()
    return _grant_row(row) if row else None


def get_grant_by_request(job_id: str, request_id: str) -> dict[str, Any] | None:
    _storage.ensure_schema()
    with _storage._tx() as conn:
        row = conn.execute(
            "SELECT * FROM cron_grants WHERE job_id = ? AND request_id = ?",
            (job_id, request_id),
        ).fetchone()
    return _grant_row(row) if row else None


def list_grants(job_id: str | None = None, *, limit: int = 100) -> list[dict[str, Any]]:
    """审批轨迹（按时间正序，读起来就是一条 trail）。"""
    _storage.ensure_schema()
    with _storage._tx() as conn:
        if job_id:
            rows = conn.execute(
                "SELECT * FROM cron_grants WHERE job_id = ? ORDER BY created_at, rowid",
                (job_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM cron_grants ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
    return [_grant_row(r) for r in rows]


# ── 幂等受理 · Claim / finalize ──────────────────────────────────────


def _now_str() -> str:
    return _fmt(_storage._now())


def claim_request(
    *,
    job_id: str,
    request_id: str,
    kind: str,
    added_runs: int | None,
    review_days: int,
    review_at: str,
    requested_by: str,
    requested_reason: str = "",
    new_until: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """受理一次续期请求（幂等）→ ``(grant_row, created)``。

    ``UNIQUE(job_id, request_id)`` 是唯一裁判：第一次调用落一行 ``pending``；
    同一 ``(job_id, request_id)`` 的重试**不会**产生第二行，返回既有行
    （``created=False``，调用方据其状态给出同一结果）。

    ``new_until``（#521）只在 ``kind='until'`` 时给出 —— 目标值是**绝对值**
    （不是累加量），重放天然无副作用。``previous_until`` 与 ``previous_max_runs``
    一样在落地（:func:`apply_grant`）时按当时的 ``until`` 记（批准前可能已变）。
    """
    _storage.ensure_schema()
    grant_id = f"gr-{uuid.uuid4().hex[:8]}"
    now = _now_str()
    with _storage._tx() as conn:
        cur = conn.execute(
            """INSERT OR IGNORE INTO cron_grants
               (id, job_id, request_id, kind, approval_action, previous_max_runs,
                added_runs, new_until, review_days, review_at, requested_by,
                requested_reason, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                grant_id, job_id, request_id, kind, "cron.renew",
                None,  # previous_max_runs 在落地时按当时的 max_runs 记（批准前可能已变）
                added_runs, new_until, review_days, review_at, requested_by,
                requested_reason, STATUS_PENDING, now, now,
            ),
        )
        if cur.rowcount == 1:
            row = conn.execute("SELECT * FROM cron_grants WHERE id = ?", (grant_id,)).fetchone()
            return _grant_row(row), True
        row = conn.execute(
            "SELECT * FROM cron_grants WHERE job_id = ? AND request_id = ?",
            (job_id, request_id),
        ).fetchone()
        return _grant_row(row), False


def finalize_request(
    grant_id: str,
    *,
    approval_id: str = "",
    status: str,
    decided_by: str = "",
    decided_by_name: str = "",
) -> dict[str, Any] | None:
    """审批未通过（denied / timeout）—— 只落结果，不动任务。幂等：非 pending 原样返回。"""
    if status not in (STATUS_DENIED, STATUS_TIMEOUT):
        raise ValueError(f"finalize_request only accepts denied/timeout, got {status!r}")
    _storage.ensure_schema()
    now = _now_str()
    with _storage._tx() as conn:
        row = conn.execute("SELECT * FROM cron_grants WHERE id = ?", (grant_id,)).fetchone()
        if row is None:
            return None
        if row["status"] != STATUS_PENDING:
            return _grant_row(row)
        conn.execute(
            """UPDATE cron_grants
               SET status = ?, approval_id = COALESCE(NULLIF(?, ''), approval_id),
                   approved_by = ?, approved_by_name = ?, updated_at = ?
               WHERE id = ?""",
            (status, approval_id, decided_by, decided_by_name, now, grant_id),
        )
        fresh = conn.execute("SELECT * FROM cron_grants WHERE id = ?", (grant_id,)).fetchone()
        return _grant_row(fresh)


def _active_grants(conn: Any, job_id: str, *, exclude: str = "") -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM cron_grants WHERE job_id = ? AND status = ? ORDER BY created_at, rowid",
        (job_id, STATUS_ACTIVE),
    ).fetchall()
    return [dict(r) for r in rows if str(r["id"]) != exclude]


def _effective_limit(job: dict[str, Any], active_grants: list[dict[str, Any]]) -> int | None:
    """按生效的批准记录重算上限：持久 ⇒ None；否则 base + Σadded。"""
    if any(str(g.get("kind")) == GRANT_PERSISTENT for g in active_grants):
        return None
    base = job.get("base_max_runs")
    if base is None:
        return job.get("max_runs")
    added = sum(int(g.get("added_runs") or 0) for g in active_grants
                if str(g.get("kind")) == GRANT_EXTEND)
    return int(base) + added


def _effective_until(job: dict[str, Any], active_grants: list[dict[str, Any]]) -> str | None:
    """按生效的批准记录重算时间上限（#521 §5.4）· Effective ``until`` from active grants.

    ``max([base_until] + [g.new_until for active until grants])``；全空 ⇒ ``None``
    （不限期）。时间侧与次数侧同构：撤销一条 ``kind=until`` 批准后据此写回。
    """
    values = [
        str(g.get("new_until"))
        for g in active_grants
        if str(g.get("kind")) == GRANT_UNTIL and g.get("new_until")
    ]
    base = job.get("base_until")
    if base:
        values.append(str(base))
    elif not values:
        raw = job.get("until")
        return str(raw) if raw else None
    return max(values) if values else None


def apply_grant(
    grant_id: str,
    *,
    approval_id: str = "",
    approved_by: str = "",
    approved_by_name: str = "",
    approved_at: str | None = None,
) -> dict[str, Any] | None:
    """批准通过 → 落地（幂等：非 pending 原样返回，**不会**重复加额度 / 推后期限）。

    返回 ``{"grant": <row>, "job": <job row>, "reactivated": bool}``；
    grant 不存在 → ``None``；任务不存在 → :class:`storage.CronError`（不静默留脏行）。

    ``kind=until``（#521 §5.3）：写 ``cron_jobs.until = new_until``（``base_until`` 不动），
    审计 ``field="until"``。复活判定按「剩余约束是否允许继续跑」——``disabled`` 且
    停用原因是上限触达（``max_runs_exhausted`` / ``grant_revoked`` / ``expired``）时，
    只有次数与日期**都**允许才复活（``active`` + 重算 ``next_run_at``）；否则保持停用并
    把 ``stop_reason`` 归为仍然约束它的那一个（fail-closed：``new_until <= now`` 的批准
    照落 grant ``active``，但不放行）。
    """
    _storage.ensure_schema()
    now = _now_str()
    from .scheduler import compute_next_run

    reactivated = False
    old_max: Any = None
    old_until: Any = None
    applied_new_until: str | None = None
    applied_expired = False
    audit_reason = ""
    kind = ""
    with _storage._tx() as conn:
        row = conn.execute("SELECT * FROM cron_grants WHERE id = ?", (grant_id,)).fetchone()
        if row is None:
            return None
        grant = dict(row)
        kind = str(grant.get("kind") or "")
        if grant["status"] != STATUS_PENDING:
            job_row = conn.execute(
                "SELECT * FROM cron_jobs WHERE id = ?", (grant["job_id"],)
            ).fetchone()
            return {"grant": grant, "job": dict(job_row) if job_row else None, "reactivated": False}

        job_row = conn.execute(
            "SELECT * FROM cron_jobs WHERE id = ?", (grant["job_id"],)
        ).fetchone()
        if job_row is None:
            raise _storage.CronError(
                f"任务不存在 · cron job not found: {grant['job_id']}"
            )
        job = dict(job_row)
        old_max = job.get("max_runs")
        old_until = job.get("until")
        old_status = str(job.get("status") or "")
        old_stop = str(job.get("stop_reason") or "")
        run_count = int(job.get("run_count") or 0)

        if kind == GRANT_UNTIL:
            applied_new_until = str(grant.get("new_until") or "")
            if not applied_new_until:
                raise _storage.CronError(
                    "kind=until 的批准记录缺少 new_until · until grant has no new_until"
                )
            new_max: int | None = old_max
        elif kind == GRANT_PERSISTENT:
            new_max = None
        else:
            if old_max is None:
                raise _storage.CronError(
                    "任务没有执行上限，无法追加 max_runs · job is already unbounded"
                )
            new_max = int(old_max) + int(grant.get("added_runs") or 0)

        # 落地后的生效上限（用于「剩余约束是否允许继续跑」的判定）
        effective_max = new_max
        effective_until = applied_new_until if kind == GRANT_UNTIL else (
            str(old_until) if old_until else None
        )

        # 续期让「因额度耗尽 / 批准被撤销 / 时间到期而停用」的任务继续跑
        # （保留 job id 与累计计数）。任何一个仍约束的上限不允许 ⇒ fail-closed 保持停用。
        status, next_run = old_status, job.get("next_run_at")
        stop_reason = None          # 与既有行为一致：落地续期即清掉旧的停用原因
        if old_status == "disabled" and old_stop in (
            STOP_MAX_RUNS, STOP_GRANT_REVOKED, STOP_EXPIRED,
        ):
            runs_ok = effective_max is None or run_count < int(effective_max)
            until_ok = not (effective_until and effective_until <= now)
            if runs_ok and until_ok:
                status = "active"
                next_run = compute_next_run(str(job.get("schedule") or ""))
                stop_reason = None
                reactivated = True
            elif not runs_ok:
                # 续期日期救不了次数用尽的任务（#521 §5.3）· which bound still constrains
                stop_reason = STOP_MAX_RUNS
            else:
                stop_reason = STOP_EXPIRED
                applied_expired = kind == GRANT_UNTIL

        if kind == GRANT_UNTIL:
            conn.execute(
                """UPDATE cron_jobs
                   SET until = ?, status = ?, next_run_at = ?, stop_reason = ?,
                       exhaustion_notified_at = NULL, updated_at = ?
                   WHERE id = ?""",
                (applied_new_until, status, next_run, stop_reason, now, grant["job_id"]),
            )
        else:
            conn.execute(
                """UPDATE cron_jobs
                   SET max_runs = ?, status = ?, next_run_at = ?, stop_reason = ?,
                       exhaustion_notified_at = NULL, updated_at = ?
                   WHERE id = ?""",
                (new_max, status, next_run, stop_reason, now, grant["job_id"]),
            )
        conn.execute(
            """UPDATE cron_grants
               SET status = ?, approval_id = COALESCE(NULLIF(?, ''), approval_id),
                   previous_max_runs = ?, new_max_runs = ?,
                   previous_until = ?, new_until = COALESCE(NULLIF(?, ''), new_until),
                   approved_by = ?, approved_by_name = ?, approved_at = ?, updated_at = ?
               WHERE id = ?""",
            (
                STATUS_ACTIVE, approval_id,
                old_max if kind != GRANT_UNTIL else None,
                new_max if kind != GRANT_UNTIL else None,
                old_until if kind == GRANT_UNTIL else None,
                applied_new_until or "",
                approved_by, approved_by_name, approved_at or now, now, grant_id,
            ),
        )
        fresh_grant = dict(
            conn.execute("SELECT * FROM cron_grants WHERE id = ?", (grant_id,)).fetchone()
        )
        fresh_job = dict(
            conn.execute(
                "SELECT * FROM cron_jobs WHERE id = ?", (grant["job_id"],)
            ).fetchone()
        )
        audit_reason = (
            f"human-approved {grant['kind']} grant {grant_id} "
            f"(approval {approval_id or '-'}): {grant.get('requested_reason') or ''}"
        )
        if applied_expired:
            # 审计如实写「已落地但不放行」（#521 §5.3 · fail-closed）
            audit_reason += " · 已落地但不放行（new_until 已过期）"

    approver = f"human:{approved_by}" if approved_by else "system:renewal"
    if kind == GRANT_UNTIL:
        _storage.record_job_audit(
            grant["job_id"], changed_by=approver, field="until",
            old_value=old_until, new_value=fresh_job.get("until"), reason=audit_reason,
        )
    else:
        _storage.record_job_audit(
            grant["job_id"], changed_by=approver, field="max_runs",
            old_value=old_max, new_value=fresh_job.get("max_runs"), reason=audit_reason,
        )
    if reactivated:
        _storage.record_job_audit(
            grant["job_id"], changed_by=approver, field="status",
            old_value="disabled", new_value="active",
            reason=f"续期批准后恢复 · resumed by grant {grant_id}",
        )
    return {"grant": fresh_grant, "job": fresh_job, "reactivated": reactivated}


def revoke_grant(
    grant_id: str,
    *,
    revoked_by: str,
    reason: str = "",
) -> dict[str, Any]:
    """撤销一条**生效中**的批准记录（人用 · CLI ``cron revoke``）。

    - 只允许撤销 ``active`` 的批准（pending 的请走审批拒绝；已撤销的幂等返回）。
    - 撤销后按剩余生效批准重算上限（``base_max_runs + Σactive extend`` / 持久 ⇒ None）；
      时间侧同构：``until = max(base_until, Σactive until grants)``（#521 §5.4）。
      若 ``run_count`` 已达重算后的次数上限 ⇒ ``disabled`` + ``stop_reason='grant_revoked'``；
      若重算后的 ``until`` 已过去且任务当时是 ``active`` ⇒ ``disabled`` + ``stop_reason='expired'``。
    - 撤销不动 ``base_until`` / ``base_max_runs`` / ``run_count`` / 已发生的执行。
    - 返回 ``{"grant": ..., "job": ..., "stopped": bool, "stop_reason": str | None}``。
    """
    _storage.ensure_schema()
    now = _now_str()
    with _storage._tx() as conn:
        row = conn.execute("SELECT * FROM cron_grants WHERE id = ?", (grant_id,)).fetchone()
        if row is None:
            raise _storage.CronError(
                f"批准记录不存在 · cron grant not found: {grant_id}"
            )
        grant = dict(row)
        job_row = conn.execute(
            "SELECT * FROM cron_jobs WHERE id = ?", (grant["job_id"],)
        ).fetchone()
        if job_row is None:
            raise _storage.CronError(
                f"任务不存在 · cron job not found: {grant['job_id']}"
            )
        if grant["status"] == STATUS_REVOKED:
            return {"grant": grant, "job": dict(job_row), "stopped": False, "stop_reason": None}
        if grant["status"] != STATUS_ACTIVE:
            raise _storage.CronError(
                f"只能撤销生效中的批准（当前状态 {grant['status']}）· only an active grant "
                "can be revoked"
            )

        job = dict(job_row)
        old_max = job.get("max_runs")
        old_until = job.get("until")
        old_status = str(job.get("status") or "")
        remaining_active = _active_grants(conn, grant["job_id"], exclude=grant_id)
        new_max = _effective_limit(job, remaining_active)
        new_until = _effective_until(job, remaining_active)

        status = old_status
        stop_reason = job.get("stop_reason")
        stopped = False
        run_count = int(job.get("run_count") or 0)
        if new_max is not None and run_count >= new_max:
            if old_status == "active":
                status = "disabled"
                stop_reason = STOP_GRANT_REVOKED
                stopped = True
        elif new_until is not None and new_until < now:
            # 撤销把时间上限拉回到了过去（#521 §5.4）—— 约束它的是日期而不是批准本身
            if old_status == "active":
                status = "disabled"
                stop_reason = STOP_EXPIRED
                stopped = True

        conn.execute(
            """UPDATE cron_grants
               SET status = ?, revoked_at = ?, revoked_by = ?, revoke_reason = ?,
                   updated_at = ?
               WHERE id = ?""",
            (STATUS_REVOKED, now, revoked_by, reason, now, grant_id),
        )
        conn.execute(
            """UPDATE cron_jobs
               SET max_runs = ?, until = ?, status = ?, stop_reason = ?,
                   exhaustion_notified_at = NULL, updated_at = ?
               WHERE id = ?""",
            (new_max, new_until, status, stop_reason, now, grant["job_id"]),
        )
        fresh_grant = dict(
            conn.execute("SELECT * FROM cron_grants WHERE id = ?", (grant_id,)).fetchone()
        )
        fresh_job = dict(
            conn.execute(
                "SELECT * FROM cron_jobs WHERE id = ?", (grant["job_id"],)
            ).fetchone()
        )

    if str(grant.get("kind")) == GRANT_UNTIL:
        _storage.record_job_audit(
            grant["job_id"], changed_by=revoked_by, field="until",
            old_value=old_until, new_value=fresh_job.get("until"),
            reason=f"grant revoked {grant_id}: {reason}",
        )
    else:
        _storage.record_job_audit(
            grant["job_id"], changed_by=revoked_by, field="max_runs",
            old_value=old_max, new_value=fresh_job.get("max_runs"),
            reason=f"grant revoked {grant_id}: {reason}",
        )
    if stopped:
        stop_note = (
            f"批准撤销后已过时间上限 · {STOP_EXPIRED}"
            if stop_reason == STOP_EXPIRED
            else f"批准撤销后已达执行上限 · {STOP_GRANT_REVOKED}"
        )
        _storage.record_job_audit(
            grant["job_id"], changed_by=revoked_by, field="status",
            old_value=old_status, new_value="disabled", reason=stop_note,
        )
    return {
        "grant": fresh_grant, "job": fresh_job,
        "stopped": stopped, "stop_reason": stop_reason if stopped else None,
    }


__all__ = [
    "GRANT_EXTEND", "GRANT_PERSISTENT", "GRANT_UNTIL", "GRANT_KINDS", "GRANT_STATUSES",
    "STATUS_PENDING", "STATUS_ACTIVE", "STATUS_DENIED", "STATUS_TIMEOUT", "STATUS_REVOKED",
    "STOP_MAX_RUNS", "STOP_GRANT_REVOKED", "STOP_EXPIRED", "BASIS_RUNS", "BASIS_UNTIL",
    "REVIEW_DAYS_DEFAULT", "REVIEW_DAYS_MAX", "EXHAUSTION_WARN_RUNS", "MAX_REQUEST_ID_LEN",
    "runs_remaining", "estimated_exhaustion_at", "limit_view", "review_due",
    "get_grant", "get_grant_by_request", "list_grants",
    "claim_request", "finalize_request", "apply_grant", "revoke_grant",
]
