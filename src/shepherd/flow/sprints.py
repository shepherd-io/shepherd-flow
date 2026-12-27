"""项目 Sprint · Project sprints（读模型、投影与项目开关）。

Sprint 回答「这一段时间团队承诺做什么」，与 Version 是**两个轴**（§8.1）：
Version 是交付轴（target 关系 + 发布事实 + 快照），Sprint 是时间承诺轴
（时间窗 + 目标）。同一条 Issue 可以同时有一个目标版本和一个 Sprint，
互不约束、互不派生。

本模块只放**读侧投影、计数与项目开关判定**，不建表、不写库 —— 表结构在
:mod:`shepherd.flow.db`，写命令在 :mod:`shepherd.flow.commands`。

命名口径（§8.2 / §8.5 定稿）：

- ``sprint_id`` / ``project_id`` / ``name`` / ``goal`` / ``state``
- 时间：``starts_at_ms`` / ``ends_at_ms`` 是**计划**时间窗（可空）
- 状态：``planned``（未开始）/ ``active``（进行中）/ ``closed``（已关闭）
- 关系：``issue_sprints``（v1 只有「属于这个 Sprint」一种语义，**没有** relation 列）

进度口径与 Version **同源**（复用 :mod:`shepherd.flow.versions` 的分桶与算法）：
``resolved`` 不算完成；``archived`` 单列、不进分母。完成率由调用方用
``progress.done / progress.total`` 计算 —— 不存一个会过期的 ``progress`` 字段。

项目开关 ``projects.sprint_mode``：``off``（**默认**）/ ``on``。任何读侧缺列 /
脏值 / 未知项目一律回落 ``off``（不猜 ``on``）。开关只影响**写面**（``off`` 时
写命令 403 ``sprint_disabled``）；读面不分叉。
"""

from __future__ import annotations

import sqlite3
from typing import Any, Iterable

from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import versions as version_store

SPRINT_STATE_PLANNED = "planned"
SPRINT_STATE_ACTIVE = "active"
SPRINT_STATE_CLOSED = "closed"
SPRINT_STATES: tuple[str, ...] = (
    SPRINT_STATE_PLANNED,
    SPRINT_STATE_ACTIVE,
    SPRINT_STATE_CLOSED,
)

#: 计数字段与 Version 同口径（同一组键；分桶算法复用 versions.progress_of）。
COUNT_KEYS: tuple[str, ...] = version_store.COUNT_KEYS

#: 项目开关：``off``（默认，写面全拒）/ ``on``（显式 opt-in）。
SPRINT_MODE_OFF = "off"
SPRINT_MODE_ON = "on"
SPRINT_MODES: tuple[str, ...] = (SPRINT_MODE_OFF, SPRINT_MODE_ON)
DEFAULT_SPRINT_MODE = SPRINT_MODE_OFF


class SprintModeError(ValueError):
    """``sprint_mode`` 写入值非法（命令层翻成 400 ``invalid_task_settings``）。"""


def normalize_sprint_mode(value: Any) -> str:
    """写侧校验：只接受 ``off`` / ``on``（大小写 / 空白归一）。"""
    raw = str(value if value is not None else "").strip().lower()
    if raw not in SPRINT_MODES:
        raise SprintModeError(f"sprint_mode 必须是 off / on（收到 {value!r}）")
    return raw


def sprint_mode_of(row: Any) -> str:
    """读一行（缺列 / 脏值 ⇒ 默认 ``off``）的 ``sprint_mode``。"""
    keys = row.keys() if hasattr(row, "keys") else ()
    if "sprint_mode" not in keys:
        return DEFAULT_SPRINT_MODE
    try:
        raw = str(row["sprint_mode"] or "").strip().lower()
    except (IndexError, KeyError, TypeError):
        return DEFAULT_SPRINT_MODE
    return raw if raw in SPRINT_MODES else DEFAULT_SPRINT_MODE


def project_sprint_mode(conn: sqlite3.Connection, project_id: str) -> str:
    """按项目 id 读 ``sprint_mode``；未知项目 / 缺列 / 脏值一律默认 ``off``。"""
    pid = str(project_id or "").strip()
    if not pid:
        return DEFAULT_SPRINT_MODE
    try:
        if not guard.has_table(conn, "projects"):
            return DEFAULT_SPRINT_MODE
        if "sprint_mode" not in guard.table_columns(conn, "projects"):
            return DEFAULT_SPRINT_MODE
        row = conn.execute(
            "SELECT sprint_mode FROM projects WHERE id = ?", (pid,)
        ).fetchone()
    except sqlite3.Error:
        return DEFAULT_SPRINT_MODE
    if row is None:
        return DEFAULT_SPRINT_MODE
    return sprint_mode_of(row)


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _sprint_table(conn: sqlite3.Connection) -> bool:
    """Sprint 表存在性（走 ``guard.has_table``：静态 schema 事实命中缓存）。"""
    return guard.has_table(conn, "project_sprints")


def _issue_sprint_table(conn: sqlite3.Connection) -> bool:
    """成员关系表存在性（同上，走缓存）。"""
    return guard.has_table(conn, "issue_sprints")


def empty_counts() -> dict[str, int]:
    """一份全零计数（与 Version 同形）。"""
    return {key: 0 for key in COUNT_KEYS}


def progress_of(counts: dict[str, int]) -> dict[str, int]:
    """由计数算进度：``done / (非归档总数)`` —— **复用** Version 的同一判定。"""
    return version_store.progress_of(counts)


def sprint_row(row: sqlite3.Row, counts: dict[str, int] | None = None) -> dict[str, Any]:
    """``project_sprints`` 行 → 对外投影（列表 ``items[]`` 与详情**同一投影**）。"""
    actual = empty_counts()
    if counts:
        actual.update({key: int(counts.get(key, 0)) for key in COUNT_KEYS})
    return {
        "sprint_id": str(row["sprint_id"] or ""),
        "project_id": str(row["project_id"] or ""),
        "name": str(row["name"] or ""),
        "goal": str(row["goal"] or ""),
        "state": str(row["state"] or SPRINT_STATE_PLANNED),
        "sequence": _int_or_none(row["sequence"]) or 0,
        "starts_at_ms": _int_or_none(row["starts_at_ms"]),
        "ends_at_ms": _int_or_none(row["ends_at_ms"]),
        "closed_at_ms": _int_or_none(row["closed_at_ms"]),
        "closed_by": str(row["closed_by"] or ""),
        "close_reason": str(row["close_reason"] or ""),
        "created_by": str(row["created_by"] or ""),
        "created_at_ms": _int_or_none(row["created_at_ms"]) or 0,
        "updated_at_ms": _int_or_none(row["updated_at_ms"]) or 0,
        "revision": _int_or_none(row["revision"]) or 0,
        "counts": actual,
        "progress": progress_of(actual),
    }


def issue_sprint_projection(row: sqlite3.Row) -> dict[str, Any]:
    """``issue_sprints JOIN project_sprints`` 行 → Issue 详情里的 Sprint 摘要。"""
    return {
        "sprint_id": str(row["sprint_id"] or ""),
        "name": str(row["name"] or ""),
        "state": str(row["state"] or SPRINT_STATE_PLANNED),
        "starts_at_ms": _int_or_none(row["starts_at_ms"]),
        "ends_at_ms": _int_or_none(row["ends_at_ms"]),
        "goal": str(row["goal"] or ""),
    }


def sprints_for(
    conn: sqlite3.Connection, issue_ids: Iterable[str]
) -> dict[str, dict[str, Any]]:
    """一页 Issue 的 Sprint 摘要（**一条 SQL**，不做 N+1）。

    缺表（未迁移）/ 旧库 ⇒ 空映射：读面如实返回「未分配」，不猜、不报错。
    """
    ids = [str(item) for item in issue_ids if str(item or "").strip()]
    if not ids or not _sprint_table(conn) or not _issue_sprint_table(conn):
        return {}
    marks = ",".join("?" for _ in ids)
    try:
        rows = conn.execute(
            "SELECT isp.issue_id AS issue_id, sp.sprint_id AS sprint_id,"
            " sp.name AS name, sp.state AS state,"
            " sp.starts_at_ms AS starts_at_ms, sp.ends_at_ms AS ends_at_ms,"
            " sp.goal AS goal"
            " FROM issue_sprints isp"
            " JOIN project_sprints sp ON sp.sprint_id = isp.sprint_id"
            f" WHERE isp.issue_id IN ({marks}) AND isp.removed_at_ms IS NULL"
            " ORDER BY isp.id",
            tuple(ids),
        ).fetchall()
    except sqlite3.Error:
        return {}
    return {str(row["issue_id"]): issue_sprint_projection(row) for row in rows}


def sprint_for(conn: sqlite3.Connection, issue_id: str) -> dict[str, Any] | None:
    """单条 Issue 的 Sprint 摘要（复用批量查询，保持投影只有一份）。"""
    return sprints_for(conn, [issue_id]).get(str(issue_id))


def counts_for(
    conn: sqlite3.Connection, project_id: str, sprint_ids: Iterable[str]
) -> dict[str, dict[str, int]]:
    """一页 Sprint 的成员 Issue 计数（按状态分组，**一条 SQL**）。"""
    ids = [str(item) for item in sprint_ids if str(item or "").strip()]
    if not ids or not _sprint_table(conn) or not _issue_sprint_table(conn):
        return {}
    out = {sprint_id: empty_counts() for sprint_id in ids}
    marks = ",".join("?" for _ in ids)
    try:
        rows = conn.execute(
            "SELECT isp.sprint_id AS sprint_id, s.status AS status, COUNT(*) AS n"
            " FROM issue_sprints isp"
            " JOIN issues s ON s.id = isp.issue_id"
            " WHERE isp.sprint_id IN (" + marks + ")"
            "   AND isp.removed_at_ms IS NULL"
            "   AND s.project_id = ?"
            "   AND s.deleted_at_ms IS NULL"
            " GROUP BY isp.sprint_id, s.status",
            (*ids, project_id),
        ).fetchall()
    except sqlite3.Error:
        return out
    for row in rows:
        sprint_id = str(row["sprint_id"] or "")
        status = str(row["status"] or "").strip().lower()
        key = status if status in COUNT_KEYS else "other"
        out.setdefault(sprint_id, empty_counts())[key] += int(row["n"] or 0)
    return out


def unassigned_count(conn: sqlite3.Connection, project_id: str) -> int:
    """项目内**还没有 Sprint** 的未归档、未软删 Issue 数（backlog 桶）。"""
    if not _sprint_table(conn) or not _issue_sprint_table(conn):
        return 0
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM issues s"
            " WHERE s.project_id = ? AND s.deleted_at_ms IS NULL"
            "   AND s.status != 'archived'"
            "   AND NOT EXISTS ("
            "     SELECT 1 FROM issue_sprints isp"
            "     WHERE isp.issue_id = s.id AND isp.removed_at_ms IS NULL"
            "   )",
            (project_id,),
        ).fetchone()
    except sqlite3.Error:
        return 0
    return int(row["n"] or 0) if row is not None else 0
