"""项目级 claim 租约过期策略（0.6.0 · #408 · 迁移 063）。

每个项目一个 ``claim_lease_expiry`` 设置（``projects.claim_lease_expiry``）：

- ``off``（**默认**）—— ``task_claims.lease_expires_at_ms`` **不是**隐式过期依据：
  一条 ``state='active'`` 的领取在显式释放之前一直有效。任何无关命令（``claim`` /
  ``reassign`` / ``decline`` / ``submit_delivery``）都不得把它转成 ``expired``，也不得
  改写 ``flow_tasks.status`` / ``assignee`` / ``revision``；释放只能走显式命令
  （``release_claim`` / ``revoke_claims``）。
- ``lazy``（**仅显式 opt-in**）—— 保留 0.6.0 之前的懒清理行为：下一个触碰任务的命令
  把过租的 active 行落成 ``expired``、解锁任务并写 ``claim.expired``。

`off` 下读面（``effective_state`` / ``lease_expired``）与写侧判定（``subjects.active_claim`` /
``authz.holds_active_claim`` / ``claim()`` / 运行写闸门 / ``start_run``）必须**同源**：
同一模式只由本模块判定，不在调用点各自复算一遍。

任何读侧缺列 / 脏值 / 未知项目一律回落 ``off``（不猜 ``lazy``）。
"""

from __future__ import annotations

import sqlite3
from typing import Any, Iterable

from shepherd.flow import _sqlite_guard as guard

#: 不隐式过期（默认）：claim 只由显式命令释放。
CLAIM_LEASE_EXPIRY_OFF = "off"
#: 懒清理（旧行为）：无关命令顺带把过租 active 行转 ``expired``。
CLAIM_LEASE_EXPIRY_LAZY = "lazy"
#: 合法取值（读侧兜底与写侧校验共用这一份）。
CLAIM_LEASE_EXPIRIES: tuple[str, ...] = (
    CLAIM_LEASE_EXPIRY_OFF,
    CLAIM_LEASE_EXPIRY_LAZY,
)
#: 默认值（缺列 / 脏值 / 未知项目 ⇒ ``off``）。
DEFAULT_CLAIM_LEASE_EXPIRY = CLAIM_LEASE_EXPIRY_OFF


class ClaimLeaseExpiryError(ValueError):
    """``claim_lease_expiry`` 写入值非法（命令层翻成 400 ``invalid_task_settings``）。"""


def normalize_claim_lease_expiry(value: Any) -> str:
    """写侧校验：只接受 ``off`` / ``lazy``（大小写 / 空白归一）。"""
    raw = str(value if value is not None else "").strip().lower()
    if raw not in CLAIM_LEASE_EXPIRIES:
        raise ClaimLeaseExpiryError(
            f"claim_lease_expiry 必须是 off / lazy（收到 {value!r}）"
        )
    return raw


def claim_lease_expiry_of(row: Any) -> str:
    """读一行（缺列 / 脏值 ⇒ 默认 ``off``）的 ``claim_lease_expiry``。"""
    keys = row.keys() if hasattr(row, "keys") else ()
    if "claim_lease_expiry" not in keys:
        return DEFAULT_CLAIM_LEASE_EXPIRY
    try:
        raw = str(row["claim_lease_expiry"] or "").strip().lower()
    except (IndexError, KeyError, TypeError):
        return DEFAULT_CLAIM_LEASE_EXPIRY
    return raw if raw in CLAIM_LEASE_EXPIRIES else DEFAULT_CLAIM_LEASE_EXPIRY


def project_claim_lease_expiry(conn: sqlite3.Connection, project_id: str) -> str:
    """按项目 id 读 ``claim_lease_expiry``；未知项目 / 缺列 / 脏值一律默认 ``off``。"""
    pid = str(project_id or "").strip()
    if not pid:
        return DEFAULT_CLAIM_LEASE_EXPIRY
    try:
        if not guard.has_table(conn, "projects"):
            return DEFAULT_CLAIM_LEASE_EXPIRY
        if "claim_lease_expiry" not in guard.table_columns(conn, "projects"):
            return DEFAULT_CLAIM_LEASE_EXPIRY
        row = conn.execute(
            "SELECT claim_lease_expiry FROM projects WHERE id = ?", (pid,)
        ).fetchone()
    except sqlite3.Error:
        return DEFAULT_CLAIM_LEASE_EXPIRY
    if row is None:
        return DEFAULT_CLAIM_LEASE_EXPIRY
    return claim_lease_expiry_of(row)


def is_lazy(project_mode: str) -> bool:
    """该模式下租约到期是否作为隐式过期依据（只有 ``lazy``）。"""
    return str(project_mode or "").strip().lower() == CLAIM_LEASE_EXPIRY_LAZY


def project_lease_expires_implicitly(conn: sqlite3.Connection, project_id: str) -> bool:
    """项目级判据：``lazy`` ⇒ True（租约到期即视为过期）；``off`` ⇒ False。"""
    return is_lazy(project_claim_lease_expiry(conn, project_id))


def _project_of_task(conn: sqlite3.Connection, task_id: str) -> str:
    """task → issue → project（缺表 / 缺列 / 读失败 ⇒ 空串）。"""
    task_s = str(task_id or "").strip()
    if not task_s:
        return ""
    try:
        if not guard.has_table(conn, "flow_tasks") or not guard.has_table(conn, "issues"):
            return ""
        if "project_id" not in guard.table_columns(conn, "issues"):
            return ""
        row = conn.execute(
            "SELECT i.project_id AS project_id FROM flow_tasks t"
            " JOIN issues i ON i.id = t.issue_id WHERE t.id = ?",
            (task_s,),
        ).fetchone()
    except sqlite3.Error:
        return ""
    return str(row["project_id"] or "").strip() if row is not None else ""


def issue_lease_expires_implicitly(conn: sqlite3.Connection, issue_id: str) -> bool:
    """Issue 级判据（``authz.holds_active_claim`` 用）：按 Issue 所属项目读模式。"""
    issue_s = str(issue_id or "").strip()
    if not issue_s:
        return False
    try:
        if not guard.has_table(conn, "issues"):
            return False
        if "project_id" not in guard.table_columns(conn, "issues"):
            return False
        row = conn.execute(
            "SELECT project_id FROM issues WHERE id = ?", (issue_s,)
        ).fetchone()
    except sqlite3.Error:
        return False
    if row is None:
        return False
    return project_lease_expires_implicitly(conn, str(row["project_id"] or ""))


def task_lease_expires_implicitly(conn: sqlite3.Connection, task_id: str) -> bool:
    """任务级判据（写侧 / 读侧同源）：task → issue → project → 模式。"""
    return project_lease_expires_implicitly(conn, _project_of_task(conn, str(task_id)))


def lazy_task_ids(conn: sqlite3.Connection, task_ids: Iterable[str]) -> set[str]:
    """批量判定：哪些 task 所属项目是 ``lazy``（一条 IN 查询，不制造 N+1）。"""
    ids = tuple(dict.fromkeys(str(t) for t in task_ids if str(t)))
    if not ids:
        return set()
    try:
        if not guard.has_table(conn, "flow_tasks") or not guard.has_table(conn, "issues"):
            return set()
        if not guard.has_table(conn, "projects"):
            return set()
        issue_columns = guard.table_columns(conn, "issues")
        project_columns = guard.table_columns(conn, "projects")
        if "project_id" not in issue_columns:
            return set()
        mode_expr = (
            "p.claim_lease_expiry AS claim_lease_expiry"
            if "claim_lease_expiry" in project_columns
            else "'' AS claim_lease_expiry"
        )
        marks = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT t.id AS task_id, {mode_expr} FROM flow_tasks t"
            " JOIN issues i ON i.id = t.issue_id"
            " JOIN projects p ON p.id = i.project_id"
            f" WHERE t.id IN ({marks})",
            ids,
        ).fetchall()
    except sqlite3.Error:
        return set()
    return {
        str(row["task_id"])
        for row in rows
        if is_lazy(claim_lease_expiry_of(row))
    }


def active_claim_where(
    *, lazy: bool, alias: str = "", now_ms: int = 0
) -> tuple[str, tuple[Any, ...]]:
    """``task_claims`` 的「当前有效 active 行」SQL 片段 + 参数（两处查询共用这一条判据）。

    ``lazy`` 时有效 = ``state='active'`` 且租约未到期（旧行为）；
    ``off`` 时有效 = ``state='active'``（租约不参与判定）。
    """
    col = f"{alias}." if alias else ""
    if lazy:
        return f"{col}state = 'active' AND {col}lease_expires_at_ms > ?", (int(now_ms),)
    return f"{col}state = 'active'", ()


def effective_claim_state(
    state: str, lease_expires_at_ms: Any, now_ms: int, *, lazy: bool
) -> str:
    """读面投影（与 :func:`active_claim_where` 同源）：``expired`` 只在 ``lazy`` 投影。

    ``off`` 下 ``lease_expires_at_ms`` 不参与有效性判断 ⇒ ``effective_state`` 恒等于
    存储的 ``state``（写侧不会隐式把 active 行转 expired）。
    """
    state_s = str(state or "")
    if not lazy or state_s != "active":
        return state_s
    try:
        lease = int(lease_expires_at_ms or 0)
    except (TypeError, ValueError):
        lease = 0
    return "expired" if lease <= int(now_ms) else state_s
