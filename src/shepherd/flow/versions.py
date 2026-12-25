"""项目版本 · Project versions（读模型与投影）。

版本是**项目级**实体：``project_versions`` 回答「这个项目有哪些版本」，
``issue_versions`` 回答「这条 Issue 的目标版本是哪一个」。本模块只放
**读侧投影与计数**，不建表、不写库 —— 表结构在 :mod:`shepherd.flow.db`，
写命令在 :mod:`shepherd.flow.commands`。

命名口径（已定稿）：

- 版本：``version_id`` / ``project_id`` / ``name`` / ``state``
- 目标版本关系：``relation='target'``（第一版只有这一种关系）
- 时间：``starts_at_ms`` / ``ends_at_ms`` 是**计划**时间；
  ``released_at_ms`` / ``archived_at_ms`` 是事实时间，可空
- 状态：``planned``（未开始）/ ``current``（当前）/ ``archived``（已归档）

进度口径：``resolved`` 是「等待验收」，**不算完成**；``archived`` 单列，
不计入完成率的分母。完成率由调用方用 ``progress.done / progress.total``
计算 —— 不存一个会过期的 ``progress`` 字段。
"""

from __future__ import annotations

import sqlite3
from typing import Any, Iterable

from shepherd.flow import _sqlite_guard as guard

VERSION_STATE_PLANNED = "planned"
VERSION_STATE_CURRENT = "current"
VERSION_STATE_ARCHIVED = "archived"
VERSION_STATES: tuple[str, ...] = (
    VERSION_STATE_PLANNED,
    VERSION_STATE_CURRENT,
    VERSION_STATE_ARCHIVED,
)

TARGET_RELATION = "target"

#: 计数字段。``other`` 是防御位：历史库可能出现未知状态，不把它静默吞掉。
COUNT_KEYS: tuple[str, ...] = (
    "open",
    "in_progress",
    "resolved",
    "done",
    "archived",
    "other",
)


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _text_or_empty(row: sqlite3.Row, key: str) -> str:
    """缺列（老库尚未自愈）⇒ 空串：读面如实说「没有记录」，不报 IndexError。"""
    try:
        return str(row[key] or "")
    except (IndexError, KeyError):
        return ""


def empty_counts() -> dict[str, int]:
    """一份全零计数（没有 Issue 的版本与「查不到」长得不一样，但都要有形状）。"""
    return {key: 0 for key in COUNT_KEYS}


def progress_of(counts: dict[str, int]) -> dict[str, int]:
    """由计数算进度：``done / (非归档总数)``，不存百分比字段。"""
    total = sum(counts.get(key, 0) for key in COUNT_KEYS if key not in ("archived", "other"))
    done = int(counts.get("done", 0))
    percent = round(done * 100 / total) if total else 0
    return {"done": done, "total": total, "percent": percent}


def version_row(row: sqlite3.Row, counts: dict[str, int] | None = None) -> dict[str, Any]:
    """``project_versions`` 行 → 对外投影（+ 计数与进度）。"""
    actual = empty_counts()
    if counts:
        actual.update({key: int(counts.get(key, 0)) for key in COUNT_KEYS})
    return {
        "version_id": str(row["version_id"] or ""),
        "project_id": str(row["project_id"] or ""),
        "name": str(row["name"] or ""),
        "semantic_version": str(row["semantic_version"] or ""),
        "state": str(row["state"] or VERSION_STATE_PLANNED),
        "description": str(row["description"] or ""),
        "owner_uid": str(row["owner_uid"] or ""),
        "sequence": _int_or_none(row["sequence"]) or 0,
        "starts_at_ms": _int_or_none(row["starts_at_ms"]),
        "ends_at_ms": _int_or_none(row["ends_at_ms"]),
        "released_at_ms": _int_or_none(row["released_at_ms"]),
        # 064 · 版本发布守卫留痕：发布者 / 强制发布者与原因（空串 = 未经 release 动作发布）
        "released_by": _text_or_empty(row, "released_by"),
        "release_forced_by": _text_or_empty(row, "release_forced_by"),
        "release_reason": _text_or_empty(row, "release_reason"),
        "archived_at_ms": _int_or_none(row["archived_at_ms"]),
        "archive_reason": str(row["archive_reason"] or ""),
        "created_by": str(row["created_by"] or ""),
        "created_at_ms": _int_or_none(row["created_at_ms"]) or 0,
        "updated_at_ms": _int_or_none(row["updated_at_ms"]) or 0,
        "revision": _int_or_none(row["revision"]) or 0,
        "counts": actual,
        "progress": progress_of(actual),
    }


def issue_target_projection(row: sqlite3.Row) -> dict[str, Any]:
    """``issue_versions JOIN project_versions`` 行 → Issue 详情里的目标版本摘要。"""
    return {
        "version_id": str(row["version_id"] or ""),
        "name": str(row["name"] or ""),
        "semantic_version": str(row["semantic_version"] or ""),
        "state": str(row["state"] or VERSION_STATE_PLANNED),
        "starts_at_ms": _int_or_none(row["starts_at_ms"]),
        "ends_at_ms": _int_or_none(row["ends_at_ms"]),
        "released_at_ms": _int_or_none(row["released_at_ms"]),
    }


def _version_table(conn: sqlite3.Connection) -> bool:
    """版本表存在性（走 ``guard.has_table``：静态 schema 事实命中缓存，#353）。"""
    return guard.has_table(conn, "project_versions")


def _issue_version_table(conn: sqlite3.Connection) -> bool:
    """版本绑定表存在性（同上，走缓存）。"""
    return guard.has_table(conn, "issue_versions")


def target_versions_for(
    conn: sqlite3.Connection, issue_ids: Iterable[str]
) -> dict[str, dict[str, Any]]:
    """一页 Issue 的目标版本（**一条 SQL**，不做 N+1）。

    缺表 / 旧库 ⇒ 空映射：读面如实返回「没有目标版本」，不猜。
    """
    ids = [str(item) for item in issue_ids if str(item or "").strip()]
    if not ids or not _version_table(conn) or not _issue_version_table(conn):
        return {}
    marks = ",".join("?" for _ in ids)
    try:
        rows = conn.execute(
            "SELECT iv.issue_id AS issue_id, v.version_id AS version_id, v.name AS name,"
            " v.semantic_version AS semantic_version, v.state AS state,"
            " v.starts_at_ms AS starts_at_ms, v.ends_at_ms AS ends_at_ms,"
            " v.released_at_ms AS released_at_ms"
            " FROM issue_versions iv"
            " JOIN project_versions v ON v.version_id = iv.version_id"
            f" WHERE iv.issue_id IN ({marks})"
            "   AND iv.relation = 'target' AND iv.removed_at_ms IS NULL"
            " ORDER BY iv.id",
            tuple(ids),
        ).fetchall()
    except sqlite3.Error:
        return {}
    return {str(row["issue_id"]): issue_target_projection(row) for row in rows}


def target_version_for(
    conn: sqlite3.Connection, issue_id: str
) -> dict[str, Any] | None:
    """单条 Issue 的目标版本（复用批量查询，保持投影只有一份）。"""
    return target_versions_for(conn, [issue_id]).get(str(issue_id))


def counts_for(
    conn: sqlite3.Connection, project_id: str, version_ids: Iterable[str]
) -> dict[str, dict[str, int]]:
    """一页版本的目标 Issue 计数（按状态分组，一条 SQL）。"""
    ids = [str(item) for item in version_ids if str(item or "").strip()]
    if not ids or not _version_table(conn) or not _issue_version_table(conn):
        return {}
    out = {version_id: empty_counts() for version_id in ids}
    marks = ",".join("?" for _ in ids)
    try:
        rows = conn.execute(
            "SELECT iv.version_id AS version_id, s.status AS status, COUNT(*) AS n"
            " FROM issue_versions iv"
            " JOIN issues s ON s.id = iv.issue_id"
            " WHERE iv.version_id IN (" + marks + ")"
            "   AND iv.relation = 'target' AND iv.removed_at_ms IS NULL"
            "   AND s.project_id = ?"
            "   AND s.deleted_at_ms IS NULL"
            " GROUP BY iv.version_id, s.status",
            (*ids, project_id),
        ).fetchall()
    except sqlite3.Error:
        return out
    for row in rows:
        version_id = str(row["version_id"] or "")
        status = str(row["status"] or "").strip().lower()
        key = status if status in COUNT_KEYS else "other"
        out.setdefault(version_id, empty_counts())[key] += int(row["n"] or 0)
    return out


def unassigned_count(conn: sqlite3.Connection, project_id: str) -> int:
    """项目内**还没有目标版本**的未归档 Issue 数（看板的「未分配」桶）。"""
    if not _version_table(conn) or not _issue_version_table(conn):
        return 0
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM issues s"
            " WHERE s.project_id = ? AND s.deleted_at_ms IS NULL"
            "   AND s.status != 'archived'"
            "   AND NOT EXISTS ("
            "     SELECT 1 FROM issue_versions iv"
            "     WHERE iv.issue_id = s.id AND iv.relation = 'target'"
            "       AND iv.removed_at_ms IS NULL"
            "   )",
            (project_id,),
        ).fetchone()
    except sqlite3.Error:
        return 0
    return int(row["n"] or 0) if row is not None else 0
