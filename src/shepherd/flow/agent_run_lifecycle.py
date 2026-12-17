"""子智能体 run 生命周期引擎（0.3.0 · S1a：create / claim / lease / heartbeat / cancel）。

Design: docs/design/agent-branches.md
Contract: docs/contracts/api-v1.yaml（``/v1/agent-runs`` 资源与 attempt 生命周期）

职责边界（S1a）：

- **只做判定与编排**：行读写全部经 :mod:`shepherd.flow.agent_branch_store`（repository
  层），本模块负责状态机迁移、租约判定、级联取消与 ``agent_events`` 编排。
- **不开事务、不 commit**：调用方（``flow/commands.py``）已经持有 ``BEGIN IMMEDIATE``
  事务；本模块的写全部 ``commit=False``，随调用方事务一起提交 / 回滚。
  🔴 业务失败抛 :class:`LifecycleError`，调用方**在事务内**捕获后返回失败结果
  （不把异常抛出 ``with _transaction``）—— 这样「惰性过期」这类已发生的写
  （旧 attempt 标 ``stale``、run 转 ``interrupted``）仍然会被提交，正是设计要的。
- **时间一律注入** ``now_ms``（测试确定性）；不读时钟以外环境。

状态机（设计 §18.2）：

- run：``queued → running → waiting | interrupted | succeeded | failed | cancelled``；
  ``waiting → cancelled``；``interrupted → running``（新 attempt，``reclaim``）。
  终态 = ``succeeded`` / ``failed`` / ``cancelled``，进入后任何旧 attempt 的写都是
  ``stale_attempt``，cancel 也不改终态（只追加 ``run.cancel_ignored`` 事件）。
- attempt：每 run 至多一个 ``active``（DDL 部分唯一索引兜底）；租约 **90s**，
  心跳周期 **30s**；``now_ms >= lease_expires_at_ms`` 即过期 ⇒ 旧 worker 的
  heartbeat / finish 一律 ``stale_attempt``，attempt 标 ``stale``、run 转
  ``interrupted`` 并可被重新 claim（``attempt_no`` 递增的新 attempt）。
- provider capability：0.3.0 只允许 ``provider=native``；create 与 claim 入口都做
  capability 闸门，非 ``native`` 一律 fail closed（``provider_unsupported``），
  **在 claim 之前**拒绝、不建 attempt。

不做的（切片边界）：checkpoint / effect / reconcile / pause / resume（S1b）；
branch / worktree / route / context（S2）；cron（S3）。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Any, NoReturn

from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import agent_branch_store as store

# ── 稳定错误码（与 ``flow/commands.py`` / ``api/errors.py`` 同一字面量）───────

CODE_RUN_NOT_FOUND = "agent_run_not_found"
CODE_STALE_ATTEMPT = "stale_attempt"
CODE_PROVIDER_UNSUPPORTED = "provider_unsupported"
CODE_ALREADY_CLAIMED = "already_claimed"
CODE_ALREADY_TERMINAL = "already_terminal"
#: 与 ``flow/lifecycle_actions.py::CODE_INVALID_TRANSITION`` 同字面量。
CODE_INVALID_TRANSITION = "invalid_transition"
CODE_INVALID_ARGUMENT = "invalid_argument"

# ── 租约 / capability 策略常量 ─────────────────────────────────────────────

#: 心跳周期 30s（设计 §18.2：心跳 30s、lease 90s）。
HEARTBEAT_INTERVAL_MS = 30_000
#: 租约长度 90s：claim / heartbeat 都把 ``lease_expires_at_ms`` 续到 ``now + 90s``。
LEASE_MS = 90_000
#: 0.3.0 的 provider 能力矩阵：只实现 native；其它一律 fail closed（§18.2）。
PROVIDERS_SUPPORTED: tuple[str, ...] = ("native",)
#: run 终态（进入后不可被覆盖）。
RUN_TERMINAL_STATUSES: tuple[str, ...] = ("succeeded", "failed", "cancelled")
#: S1a 允许被 claim 的非终态：``queued``（首发）与 ``interrupted``（租约过期后重领）。
RUN_CLAIMABLE_STATUSES: tuple[str, ...] = ("queued", "interrupted")
#: worker 回报的 run 目标状态（``waiting`` 必须带 ``waiting_reason``）。
FINISH_STATUSES: tuple[str, ...] = ("succeeded", "failed", "interrupted", "waiting")
#: worker 回报 → attempt 收尾状态（``waiting`` 没有自己的 attempt 状态，按
#: 「本次执行主动让出、没有 active attempt」记 ``interrupted``；见 §18.2）。
ATTEMPT_FINISH_STATUS: dict[str, str] = {
    "succeeded": "succeeded",
    "failed": "failed",
    "interrupted": "interrupted",
    "waiting": "interrupted",
}
WAITING_REASONS_REQUIRED: tuple[str, ...] = ("needs_input", "approval", "budget_exhausted")

#: 事件类型（``agent_events.event_type``；只增账本）。
EVENT_RUN_CREATED = "run.created"
EVENT_RUN_CLAIMED = "run.claimed"
EVENT_RUN_SUCCEEDED = "run.succeeded"
EVENT_RUN_FAILED = "run.failed"
EVENT_RUN_INTERRUPTED = "run.interrupted"
EVENT_RUN_WAITING = "run.waiting"
EVENT_RUN_CANCELLED = "run.cancelled"
EVENT_RUN_CANCEL_IGNORED = "run.cancel_ignored"
EVENT_ATTEMPT_STALE = "attempt.stale"


@dataclass(frozen=True)
class LifecycleError(ValueError):
    """生命周期判定失败（``code`` 是稳定错误码；``details`` 进错误信封 details）。"""

    code: str
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:  # pragma: no cover - 仅调试可读
        return f"{self.code}: {self.message or self.code}"


def _raise(code: str, message: str = "", **details: Any) -> NoReturn:
    raise LifecycleError(code, message or code, dict(details))


# ── 小工具 ────────────────────────────────────────────────────────────────


def require_provider(provider: Any) -> str:
    """provider capability 闸门：0.3.0 只允许 ``native``，其它 fail closed。"""
    text = str(provider if provider is not None else "").strip() or "native"
    if text not in PROVIDERS_SUPPORTED:
        _raise(
            CODE_PROVIDER_UNSUPPORTED,
            f"provider={text} 不在 0.3.0 支持矩阵",
            provider=text,
            supported=list(PROVIDERS_SUPPORTED),
        )
    return text


def _visible(run: dict[str, Any], viewer_uid: str) -> bool:
    """owner 隔离判据：owner 本人或创建者本人可见（不因别人可见而扩权）。"""
    uid = str(viewer_uid or "")
    return uid != "" and (str(run.get("owner_uid") or "") == uid or str(run.get("created_by_uid") or "") == uid)


def _require_run(conn: sqlite3.Connection, run_id: str, viewer_uid: str) -> dict[str, Any]:
    """取一条 run 并做 owner 隔离；不可见与不存在同一条 :data:`CODE_RUN_NOT_FOUND`。"""
    run = store.get_run(conn, str(run_id or ""))
    if run is None or not _visible(run, viewer_uid):
        _raise(CODE_RUN_NOT_FOUND, f"agent_run_not_found:{run_id}")
    assert run is not None  # noqa: S101 - 上一行对 None 已 raise
    return run


def _lease_expired(attempt: dict[str, Any], now_ms: int) -> bool:
    lease = attempt.get("lease_expires_at_ms")
    if lease is None:
        return True
    return int(now_ms) >= int(lease)


def _find_by_request_id(
    conn: sqlite3.Connection, owner_uid: str, request_id: str
) -> dict[str, Any] | None:
    """同一 owner 下同 ``request_id`` 的既有 run（幂等创建的唯一判据）。"""
    if not guard.has_table(conn, "agent_runs"):
        return None
    row = conn.execute(
        "SELECT * FROM agent_runs WHERE owner_uid = ? AND request_id = ?"
        " ORDER BY created_at_ms ASC, run_id ASC LIMIT 1",
        (str(owner_uid), str(request_id)),
    ).fetchone()
    return store.run_to_dict(row) if row is not None else None


def _descendant_run_ids(conn: sqlite3.Connection, root_run_id: str) -> list[str]:
    """``parent_run_id`` 树的全部后代（BFS，逐层按创建顺序；防环用 seen 集合）。"""
    if not guard.has_table(conn, "agent_runs"):
        return []
    out: list[str] = []
    seen: set[str] = {str(root_run_id)}
    frontier: list[str] = [str(root_run_id)]
    while frontier:
        marks = ", ".join("?" for _ in frontier)
        rows = conn.execute(
            f"SELECT run_id FROM agent_runs WHERE parent_run_id IN ({marks})"
            " ORDER BY created_at_ms ASC, run_id ASC",
            tuple(frontier),
        ).fetchall()
        frontier = []
        for row in rows:
            rid = str(row["run_id"] or "")
            if not rid or rid in seen:
                continue
            seen.add(rid)
            out.append(rid)
            frontier.append(rid)
    return out


def _mark_stale(
    conn: sqlite3.Connection,
    run: dict[str, Any],
    attempt: dict[str, Any],
    *,
    now_ms: int,
) -> dict[str, Any]:
    """租约过期的惰性收尾：attempt → ``stale``；运行中的 run → ``interrupted``。

    返回更新后的 run（终态 run 不动，只把 attempt 落成 ``stale``）。
    """
    attempt_id = str(attempt["attempt_id"])
    try:
        store.update_attempt(
            conn,
            attempt_id,
            expected_status="active",
            status="stale",
            ended_at_ms=int(now_ms),
            error_code="lease_expired",
            error_summary="attempt lease expired",
            commit=False,
        )
    except store.VersionConflict:
        # 同一事务内刚读到 active —— 到这里说明行已被别处收尾；不再重复写。
        return run
    store.append_event(
        conn,
        run["run_id"],
        EVENT_ATTEMPT_STALE,
        payload={
            "attempt_id": attempt_id,
            "attempt_no": attempt.get("attempt_no"),
            "worker_id": attempt.get("worker_id", ""),
            "lease_expires_at_ms": attempt.get("lease_expires_at_ms"),
        },
        now_ms=int(now_ms),
        commit=False,
    )
    status = str(run.get("status") or "")
    if status in RUN_TERMINAL_STATUSES:
        # 终态不可再改：只留 attempt 的 stale 事实。
        return run
    if status == "running":
        run_after = store.update_run(
            conn,
            run["run_id"],
            expected_version=int(run["version"]),
            status="interrupted",
            active_attempt_id=None,
            error_code="lease_expired",
            error_summary="attempt lease expired",
            commit=False,
        )
        store.append_event(
            conn,
            run["run_id"],
            EVENT_RUN_INTERRUPTED,
            payload={
                "previous_status": "running",
                "status": "interrupted",
                "reason": "lease_expired",
                "attempt_id": attempt_id,
            },
            now_ms=int(now_ms),
            commit=False,
        )
        return run_after
    if run.get("active_attempt_id") == attempt_id:
        return store.update_run(
            conn,
            run["run_id"],
            expected_version=int(run["version"]),
            active_attempt_id=None,
            commit=False,
        )
    return run


def _expire_if_due(
    conn: sqlite3.Connection, run: dict[str, Any], *, now_ms: int
) -> dict[str, Any] | None:
    """有 active attempt 且租约已过期 ⇒ 惰性收尾；返回更新后的 run（无变化 ⇒ ``None``）。"""
    if not run.get("active_attempt_id"):
        return None
    attempt = store.get_active_attempt(conn, run["run_id"])
    if attempt is None:
        return None
    if not _lease_expired(attempt, now_ms):
        return None
    return _mark_stale(conn, run, attempt, now_ms=now_ms)


def _require_live_attempt(
    conn: sqlite3.Connection,
    run: dict[str, Any],
    attempt_id: str,
    *,
    now_ms: int,
) -> dict[str, Any]:
    """worker 侧写（heartbeat / finish）的共同闸门：attempt 必须是本 run 的当前 active 且未过期。

    顺序即判据：存在 / 归属 → active → 终态 → 租约过期（触发惰性收尾）→ 当前 active。
    任何一关不过都是 :data:`CODE_STALE_ATTEMPT`（旧 worker / 旧 attempt 没有写权）。
    """
    aid = str(attempt_id or "").strip()
    if not aid:
        _raise(CODE_INVALID_ARGUMENT, "attempt_id_required", field="attempt_id")
    attempt = store.get_attempt(conn, aid)
    if attempt is None or str(attempt.get("run_id") or "") != run["run_id"]:
        _raise(
            CODE_STALE_ATTEMPT,
            f"attempt={aid} 不存在或不属于 run={run['run_id']}",
            attempt_id=aid,
            run_id=run["run_id"],
        )
    assert attempt is not None  # noqa: S101
    if attempt.get("status") != "active":
        _raise(
            CODE_STALE_ATTEMPT,
            f"attempt={aid} 不是 active（status={attempt.get('status')}）",
            attempt_id=aid,
            attempt_status=str(attempt.get("status") or ""),
        )
    if str(run.get("status") or "") in RUN_TERMINAL_STATUSES:
        _raise(
            CODE_STALE_ATTEMPT,
            f"run={run['run_id']} 已终态（{run.get('status')}）",
            attempt_id=aid,
            status=str(run.get("status") or ""),
        )
    if _lease_expired(attempt, now_ms):
        _mark_stale(conn, run, attempt, now_ms=now_ms)
        _raise(
            CODE_STALE_ATTEMPT,
            f"attempt={aid} 租约已过期",
            attempt_id=aid,
            lease_expires_at_ms=attempt.get("lease_expires_at_ms"),
        )
    if str(run.get("active_attempt_id") or "") != aid or str(run.get("status") or "") != "running":
        _raise(
            CODE_STALE_ATTEMPT,
            f"attempt={aid} 不是 run={run['run_id']} 的当前 active attempt",
            attempt_id=aid,
            active_attempt_id=run.get("active_attempt_id"),
            status=str(run.get("status") or ""),
        )
    return attempt


def _child_append(conn: sqlite3.Connection, run_id: str, event_type: str, payload: dict[str, Any],
                  *, actor_uid: str, now_ms: int) -> None:
    store.append_event(
        conn, run_id, event_type, actor_uid=actor_uid, payload=payload,
        now_ms=int(now_ms), commit=False,
    )


# ── 公开入口（全部在调用方事务内运行，不 commit）────────────────────────────


def create_run(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    project_id: str | None = None,
    parent_run_id: str | None = None,
    owner_profile: str = "",
    role: str = "executor",
    request_id: str = "",
    provider: str = "native",
    now_ms: int,
) -> dict[str, Any]:
    """创建 manual run（``kind=manual`` / ``trigger_kind=manual``），按 ``request_id`` 幂等。

    返回 ``{"run": <AgentRun>, "created": bool}``：重复 ``request_id`` ⇒ 返回同一 run
    且 ``created=False``（不再写新行、不再写事件）。父 run 必须存在且可见。
    """
    require_provider(provider)
    uid = str(viewer_uid or "").strip()
    if not uid:
        _raise(CODE_INVALID_ARGUMENT, "owner_uid_required", field="owner_uid")
    req = str(request_id or "").strip()
    if req:
        existing = _find_by_request_id(conn, uid, req)
        if existing is not None:
            return {"run": existing, "created": False}
    parent_id = str(parent_run_id or "").strip() or None
    if parent_id is not None:
        _require_run(conn, parent_id, uid)
    run = store.create_run(
        conn,
        kind="manual",
        trigger_kind="manual",
        parent_run_id=parent_id,
        owner_profile=str(owner_profile or "").strip(),
        owner_uid=uid,
        project_id=(str(project_id or "").strip() or None),
        role=str(role or "executor").strip() or "executor",
        created_by_uid=uid,
        request_id=req,
        now_ms=int(now_ms),
        commit=False,
    )
    _child_append(
        conn,
        run["run_id"],
        EVENT_RUN_CREATED,
        {
            "kind": run["kind"],
            "trigger_kind": run["trigger_kind"],
            "parent_run_id": parent_id,
            "project_id": run.get("project_id"),
            "request_id": req,
            "owner_uid": uid,
        },
        actor_uid=uid,
        now_ms=int(now_ms),
    )
    return {"run": run, "created": True}


def claim_run(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    run_id: str,
    worker_id: str,
    provider: str = "native",
    now_ms: int,
) -> dict[str, Any]:
    """worker 领取 run：CAS + 唯一 active attempt，只允许一个 worker 成功。

    - provider capability 闸门在任何状态变更之前（fail closed）；
    - 租约已过期的 active attempt 先惰性收尾（``stale`` + run ``interrupted``），
      随后本次 claim 按 ``reclaim`` 建新 attempt（``attempt_no`` 递增）；
    - 已被别人持有（``running`` / active attempt）⇒ :data:`CODE_ALREADY_CLAIMED`；
      终态 ⇒ :data:`CODE_ALREADY_TERMINAL`；``waiting`` ⇒ ``invalid_transition``（resume 属 S1b）。
    """
    require_provider(provider)
    worker = str(worker_id or "").strip()
    if not worker:
        _raise(CODE_INVALID_ARGUMENT, "worker_id_required", field="worker_id")
    stamp = int(now_ms)
    run = _require_run(conn, run_id, viewer_uid)
    if str(run.get("status") or "") in RUN_TERMINAL_STATUSES:
        _raise(
            CODE_ALREADY_TERMINAL,
            f"run={run['run_id']} 已终态（{run.get('status')}）",
            run_id=run["run_id"],
            status=str(run.get("status") or ""),
        )
    expired = _expire_if_due(conn, run, now_ms=stamp)
    if expired is not None:
        run = expired
    previous = str(run.get("status") or "")
    if previous == "running":
        _raise(
            CODE_ALREADY_CLAIMED,
            f"run={run['run_id']} 已被领取",
            run_id=run["run_id"],
            active_attempt_id=run.get("active_attempt_id"),
            status=previous,
        )
    if previous not in RUN_CLAIMABLE_STATUSES:
        _raise(
            CODE_INVALID_TRANSITION,
            f"run={run['run_id']} 状态 {previous} 不可 claim",
            run_id=run["run_id"],
            previous_status=previous,
            status="running",
        )
    trigger = "start" if previous == "queued" else "reclaim"
    lease_expires = stamp + LEASE_MS
    attempt_id = store.new_attempt_id(stamp)
    conn.execute("SAVEPOINT agent_run_claim")
    try:
        run_after = store.update_run(
            conn,
            run["run_id"],
            expected_version=int(run["version"]),
            status="running",
            active_attempt_id=attempt_id,
            started_at_ms=(int(run["started_at_ms"]) if run.get("started_at_ms") is not None else stamp),
            last_heartbeat_at_ms=stamp,
            waiting_reason="",
            error_code="",
            error_summary="",
            commit=False,
        )
        attempt = store.create_attempt(
            conn,
            run["run_id"],
            attempt_id=attempt_id,
            status="active",
            trigger_kind=trigger,
            worker_id=worker,
            lease_expires_at_ms=lease_expires,
            heartbeat_at_ms=stamp,
            started_at_ms=stamp,
            commit=False,
        )
        _child_append(
            conn,
            run["run_id"],
            EVENT_RUN_CLAIMED,
            {
                "previous_status": previous,
                "status": "running",
                "attempt_id": attempt_id,
                "attempt_no": attempt["attempt_no"],
                "trigger_kind": trigger,
                "worker_id": worker,
                "lease_expires_at_ms": lease_expires,
            },
            actor_uid=str(viewer_uid),
            now_ms=stamp,
        )
    except (store.VersionConflict, sqlite3.IntegrityError) as exc:
        conn.execute("ROLLBACK TO SAVEPOINT agent_run_claim")
        conn.execute("RELEASE SAVEPOINT agent_run_claim")
        _raise(
            CODE_ALREADY_CLAIMED,
            f"run={run['run_id']} 已被领取（CAS / 唯一 active 约束）",
            run_id=run["run_id"],
            reason=type(exc).__name__,
        )
    conn.execute("RELEASE SAVEPOINT agent_run_claim")
    return {"run": run_after, "attempt": attempt}


def heartbeat_run(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    run_id: str,
    attempt_id: str,
    now_ms: int,
) -> dict[str, Any]:
    """worker 报活 + 续租：attempt 必须仍是当前 active 且未过期。

    续租 = ``attempt.lease_expires_at_ms = now + 90s``（心跳周期 30s，设计 §18.2）。
    心跳不是状态迁移，不写 ``agent_events``（``attempt.heartbeat_at_ms`` 与
    ``run.last_heartbeat_at_ms`` 已是事实）。
    """
    stamp = int(now_ms)
    run = _require_run(conn, run_id, viewer_uid)
    attempt = _require_live_attempt(conn, run, attempt_id, now_ms=stamp)
    lease_expires = stamp + LEASE_MS
    attempt_after = store.update_attempt(
        conn,
        str(attempt["attempt_id"]),
        expected_status="active",
        heartbeat_at_ms=stamp,
        lease_expires_at_ms=lease_expires,
        commit=False,
    )
    run_after = store.update_run(
        conn,
        run["run_id"],
        expected_version=int(run["version"]),
        last_heartbeat_at_ms=stamp,
        commit=False,
    )
    return {
        "run": run_after,
        "attempt": attempt_after,
        "server_time_ms": stamp,
        "lease_expires_at_ms": lease_expires,
    }


def finish_attempt(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    run_id: str,
    attempt_id: str,
    status: str,
    waiting_reason: str = "",
    error_code: str = "",
    error_summary: str = "",
    now_ms: int,
) -> dict[str, Any]:
    """worker 写本次 attempt 的结果：``succeeded`` / ``failed`` / ``interrupted`` / ``waiting``。

    旧 attempt（非 active / 租约过期 / 非当前 active）一律 ``stale_attempt`` ——
    终态不可被覆盖。``waiting`` 必须带 ``waiting_reason``（``needs_input`` /
    ``approval`` / ``budget_exhausted``）；其 attempt 收尾记 ``interrupted``。
    """
    target = str(status or "").strip()
    if target not in FINISH_STATUSES:
        _raise(
            CODE_INVALID_ARGUMENT,
            f"invalid_status:{target}",
            field="status",
            allowed=list(FINISH_STATUSES),
        )
    reason = str(waiting_reason or "").strip()
    if target == "waiting":
        if reason not in WAITING_REASONS_REQUIRED:
            _raise(
                CODE_INVALID_ARGUMENT,
                "waiting_reason_required",
                field="waiting_reason",
                allowed=list(WAITING_REASONS_REQUIRED),
            )
    else:
        reason = ""
    code = str(error_code or "").strip()
    summary = str(error_summary or "").strip()
    stamp = int(now_ms)
    run = _require_run(conn, run_id, viewer_uid)
    attempt = _require_live_attempt(conn, run, attempt_id, now_ms=stamp)
    attempt_id_s = str(attempt["attempt_id"])
    attempt_status = ATTEMPT_FINISH_STATUS[target]
    terminal = target in RUN_TERMINAL_STATUSES
    attempt_after = store.update_attempt(
        conn,
        attempt_id_s,
        expected_status="active",
        status=attempt_status,
        ended_at_ms=stamp,
        error_code=code if target == "failed" else "",
        error_summary=summary if target == "failed" else "",
        commit=False,
    )
    run_after = store.update_run(
        conn,
        run["run_id"],
        expected_version=int(run["version"]),
        status=target,
        active_attempt_id=None,
        waiting_reason=reason if target == "waiting" else "",
        error_code=code if target == "failed" else "",
        error_summary=summary if target == "failed" else "",
        ended_at_ms=stamp if terminal else None,
        last_heartbeat_at_ms=stamp,
        commit=False,
    )
    payload: dict[str, Any] = {
        "previous_status": "running",
        "status": target,
        "attempt_id": attempt_id_s,
        "attempt_no": attempt.get("attempt_no"),
        "attempt_status": attempt_status,
    }
    if target == "waiting":
        payload["waiting_reason"] = reason
    if target == "failed":
        payload["error_code"] = code
    _child_append(
        conn,
        run["run_id"],
        f"run.{target}",
        payload,
        actor_uid=str(viewer_uid),
        now_ms=stamp,
    )
    return {"run": run_after, "attempt": attempt_after}


def cancel_run(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    run_id: str,
    cascade: bool = True,
    reason: str = "",
    now_ms: int,
) -> dict[str, Any]:
    """取消 run（默认级联 ``parent_run_id`` 子树）；终态不可再改，取消可审计。

    返回 ``{"run_id", "status", "cancelled_run_ids", "unchanged_run_ids"}``：
    ``cancelled_run_ids`` 是本次被取消的 run（含根），``unchanged_run_ids`` 是
    已在终态的 run（只追加 ``run.cancel_ignored`` 事件，状态 / version 不变）。
    """
    stamp = int(now_ms)
    note = str(reason or "").strip()
    root = _require_run(conn, run_id, viewer_uid)
    root_id = str(root["run_id"])
    targets: list[str] = [root_id]
    if cascade:
        targets.extend(_descendant_run_ids(conn, root_id))
    cancelled: list[str] = []
    unchanged: list[str] = []
    for rid in targets:
        run = store.get_run(conn, rid)
        if run is None:  # pragma: no cover - 子树刚查出，防御性跳过
            continue
        status = str(run.get("status") or "")
        if status in RUN_TERMINAL_STATUSES:
            _child_append(
                conn,
                rid,
                EVENT_RUN_CANCEL_IGNORED,
                {
                    "status": status,
                    "reason": "already_terminal",
                    "cascade": bool(cascade),
                    "note": note,
                },
                actor_uid=str(viewer_uid),
                now_ms=stamp,
            )
            unchanged.append(rid)
            continue
        active = store.get_active_attempt(conn, rid)
        active_id = str(active["attempt_id"]) if active is not None else None
        if active is not None:
            try:
                store.update_attempt(
                    conn,
                    str(active["attempt_id"]),
                    expected_status="active",
                    status="cancelled",
                    ended_at_ms=stamp,
                    error_code="cancelled",
                    error_summary=note or "cancelled",
                    commit=False,
                )
            except store.VersionConflict:  # pragma: no cover - 同事务内刚读到 active
                pass
        store.update_run(
            conn,
            rid,
            expected_version=int(run["version"]),
            status="cancelled",
            active_attempt_id=None,
            cancel_requested_at_ms=stamp,
            ended_at_ms=stamp,
            waiting_reason="",
            error_code="cancelled",
            error_summary=note or "cancelled",
            commit=False,
        )
        _child_append(
            conn,
            rid,
            EVENT_RUN_CANCELLED,
            {
                "previous_status": status,
                "status": "cancelled",
                "cascade": bool(cascade),
                "reason": note,
                "attempt_id": active_id,
                "parent_run_id": run.get("parent_run_id"),
            },
            actor_uid=str(viewer_uid),
            now_ms=stamp,
        )
        cancelled.append(rid)
    current = store.get_run(conn, root_id) or root
    return {
        "run_id": root_id,
        "status": str(current.get("status") or ""),
        "cancelled_run_ids": cancelled,
        "unchanged_run_ids": unchanged,
    }


__all__ = [
    "ATTEMPT_FINISH_STATUS",
    "EVENT_ATTEMPT_STALE",
    "EVENT_RUN_CANCEL_IGNORED",
    "EVENT_RUN_CANCELLED",
    "EVENT_RUN_CLAIMED",
    "EVENT_RUN_CREATED",
    "EVENT_RUN_FAILED",
    "EVENT_RUN_INTERRUPTED",
    "EVENT_RUN_SUCCEEDED",
    "EVENT_RUN_WAITING",
    "FINISH_STATUSES",
    "HEARTBEAT_INTERVAL_MS",
    "LEASE_MS",
    "LifecycleError",
    "PROVIDERS_SUPPORTED",
    "RUN_CLAIMABLE_STATUSES",
    "RUN_TERMINAL_STATUSES",
    "WAITING_REASONS_REQUIRED",
    "cancel_run",
    "claim_run",
    "create_run",
    "finish_attempt",
    "heartbeat_run",
    "require_provider",
]
