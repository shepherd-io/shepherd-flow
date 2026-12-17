"""分支级干预（0.3.0 · S2c2）—— ``/v1/agent-branches/{branchId}`` 的 pause / resume / cancel / messages。

Design: docs/design/agent-branches.md §18.2（分支干预默认不级联；cancel 沿用现有子树级联语义）

职责：

- **解析目标 run**（:func:`resolve_operable_run`）：分支不存在或不可见 ⇒ 404
  ``agent_branch_not_found``；分支已终态（``merged`` / ``discarded``）⇒ 409
  ``branch_not_active``；优先 ``branch.current_run_id``（须为本 owner 可见且处于可操作
  状态），否则取该分支下最新一条可操作 run（``queued`` / ``running`` / ``waiting`` /
  ``interrupted``）；都没有 ⇒ 409 ``branch_no_active_run``。
- **pause / resume**：委托 :mod:`agent_run_lifecycle` 的 run 语义（不级联）；resume
  沿用 S1b 的 checkpoint / effect / env / 授权闸门。
- **cancel**：委托 run cancel（默认级联 ``parent_run_id`` 子树；可用 ``cascade=false``
  关掉），返回 run 状态与影响范围。
- **分支消息**：由 :mod:`agent_run_messages` 处理，本模块只提供「分支 owner 可发」的
  判定上下文。
"""

from __future__ import annotations

import sqlite3
from typing import Any, NoReturn

from shepherd.flow import agent_branch_store as store

# ── 稳定错误码（与 ``flow/commands.py`` / ``api/errors.py`` 同一字面量）───────

CODE_BRANCH_NOT_FOUND = "agent_branch_not_found"
CODE_BRANCH_NOT_ACTIVE = "branch_not_active"
CODE_BRANCH_NO_ACTIVE_RUN = "branch_no_active_run"

#: 分支终态（已释放写 scope，不再接受干预）。
BRANCH_TERMINAL_STATES: tuple[str, ...] = ("merged", "discarded")
#: 可操作 run 状态（非终态）。
RUN_ACTIVE_STATUSES: tuple[str, ...] = ("queued", "running", "waiting", "interrupted")


class BranchInterventionError(ValueError):
    """分支级干预领域拒绝。"""

    def __init__(self, code: str, message: str = "", **details: Any) -> None:
        super().__init__(message or code)
        self.code = str(code)
        self.message = str(message or code)
        self.details: dict[str, Any] = {k: v for k, v in details.items() if v is not None}


def _raise(code: str, message: str = "", **details: Any) -> NoReturn:
    raise BranchInterventionError(code, message, **details)


def _run_visible(run: dict[str, Any], viewer_uid: str) -> bool:
    uid = str(viewer_uid or "").strip()
    if not uid:
        return False
    return str(run.get("owner_uid") or "") == uid or str(run.get("created_by_uid") or "") == uid


def resolve_branch(
    conn: sqlite3.Connection, *, viewer_uid: str, branch_id: str
) -> dict[str, Any]:
    """owner 隔离取分支；不可见与不存在同码 404 ``agent_branch_not_found``。"""
    branch_id_s = str(branch_id or "").strip()
    branch = store.get_visible_branch(conn, branch_id_s, viewer_uid)
    if branch is None:
        _raise(
            CODE_BRANCH_NOT_FOUND,
            f"agent_branch_not_found:{branch_id_s}",
            branch_id=branch_id_s,
        )
    return branch


def resolve_operable_run(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    branch_id: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """解析分支当前的 ``(branch, run)``；不可操作 ⇒ 404 / 409。"""
    branch = resolve_branch(conn, viewer_uid=viewer_uid, branch_id=branch_id)
    branch_id_s = str(branch["branch_id"])
    state = str(branch.get("state") or "")
    if state in BRANCH_TERMINAL_STATES:
        _raise(
            CODE_BRANCH_NOT_ACTIVE,
            f"branch={branch_id_s} 已终态（{state}），不再接受干预",
            branch_id=branch_id_s,
            state=state,
        )
    runs = [
        run
        for run in store.list_runs(conn, branch_id=branch_id_s, limit=500)
        if _run_visible(run, viewer_uid)
    ]
    by_id = {str(run["run_id"]): run for run in runs}
    current_id = str(branch.get("current_run_id") or "").strip()
    current = by_id.get(current_id) if current_id else None
    if current is not None and str(current.get("status") or "") in RUN_ACTIVE_STATUSES:
        return branch, current
    # list_runs 已按 created_at_ms DESC, run_id DESC ⇒ 第一条活动 run 即最新可操作 run。
    for run in runs:
        if str(run.get("status") or "") in RUN_ACTIVE_STATUSES:
            return branch, run
    _raise(
        CODE_BRANCH_NO_ACTIVE_RUN,
        f"branch={branch_id_s} 没有可操作的 run",
        branch_id=branch_id_s,
        state=state,
        current_run_id=current_id or None,
    )


def pause_branch(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    branch_id: str,
    reason: str = "",
    now_ms: int,
) -> dict[str, Any]:
    """分支 pause = 对分支当前 run 发 pause 请求（checkpoint 边界生效，不级联）。"""
    from shepherd.flow import agent_run_lifecycle as lifecycle_mod

    branch, run = resolve_operable_run(conn, viewer_uid=viewer_uid, branch_id=branch_id)
    outcome = lifecycle_mod.pause_run(
        conn,
        viewer_uid=viewer_uid,
        run_id=str(run["run_id"]),
        reason=str(reason or ""),
        now_ms=int(now_ms),
    )
    return {
        "branch_id": str(branch["branch_id"]),
        "run": outcome["run"],
        "newly_paused": bool(outcome["newly_paused"]),
        "affected_run_ids": [str(run["run_id"])],
    }


def resume_branch(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    branch_id: str,
    checkpoint_id: str = "",
    worker_id: str = "",
    resume_request_id: str = "",
    authorization_ref: str = "",
    provider: str = "native",
    now_ms: int,
    recipes_path: str | None = None,
) -> dict[str, Any]:
    """分支 resume = 从分支当前 run 的 verified checkpoint 起新 attempt（不级联）。"""
    from shepherd.flow import agent_run_lifecycle as lifecycle_mod

    branch, run = resolve_operable_run(conn, viewer_uid=viewer_uid, branch_id=branch_id)
    outcome = lifecycle_mod.resume_run(
        conn,
        viewer_uid=viewer_uid,
        run_id=str(run["run_id"]),
        checkpoint_id=str(checkpoint_id or ""),
        worker_id=str(worker_id or ""),
        resume_request_id=str(resume_request_id or ""),
        authorization_ref=str(authorization_ref or ""),
        provider=str(provider or "native"),
        now_ms=int(now_ms),
        recipes_path=recipes_path,
    )
    return {
        "branch_id": str(branch["branch_id"]),
        "run": outcome["run"],
        "attempt": outcome["attempt"],
        "checkpoint": outcome["checkpoint"],
        "messages": list(outcome.get("messages") or []),
    }


def cancel_branch(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    branch_id: str,
    cascade: bool = True,
    reason: str = "",
    now_ms: int,
) -> dict[str, Any]:
    """分支 cancel = 取消分支当前 run（默认级联子树；返回 run 状态与影响范围）。"""
    from shepherd.flow import agent_run_lifecycle as lifecycle_mod

    branch, run = resolve_operable_run(conn, viewer_uid=viewer_uid, branch_id=branch_id)
    run_id = str(run["run_id"])
    outcome = lifecycle_mod.cancel_run(
        conn,
        viewer_uid=viewer_uid,
        run_id=run_id,
        cascade=bool(cascade),
        reason=str(reason or ""),
        now_ms=int(now_ms),
    )
    updated = store.get_run(conn, run_id) or run
    return {
        "branch_id": str(branch["branch_id"]),
        "run": updated,
        "run_id": str(outcome["run_id"]),
        "status": str(outcome["status"]),
        "cancelled_run_ids": list(outcome["cancelled_run_ids"]),
        "unchanged_run_ids": list(outcome["unchanged_run_ids"]),
    }


__all__ = [
    "BRANCH_TERMINAL_STATES",
    "CODE_BRANCH_NOT_ACTIVE",
    "CODE_BRANCH_NOT_FOUND",
    "CODE_BRANCH_NO_ACTIVE_RUN",
    "RUN_ACTIVE_STATUSES",
    "BranchInterventionError",
    "cancel_branch",
    "pause_branch",
    "resolve_branch",
    "resolve_operable_run",
    "resume_branch",
]
