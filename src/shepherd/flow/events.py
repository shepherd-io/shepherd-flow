"""审计账本 · ``domain_events`` 追加写与增量读回（批 0 · 不接线）。

依据：``docs/design/api-and-state-integrity.md`` §10（先只做「写得进、读得回、改不了」）
与 ``docs/contracts/state-integrity-schema.sql`` 的 ``domain_events`` 定义
（``trg_de_no_update`` / ``trg_de_no_delete`` 保证不可改）。

本批的边界：

- **只提供函数**，不接到任何既有路径（不 import 本模块的既有代码 = 零行为变更）。
- **不建表**：``domain_events`` 由批次 1 的迁移（023）创建。表不存在时
  :func:`append` 返回 ``None``、:func:`list_after` 返回 ``[]`` —— 降级不抛异常。
- **不写生产库**：默认连接用 ``mode=rw`` 打开**已存在**的 flow.db；不存在则
  ``append`` 直接返回 ``None``，绝不创建空库。
- **不提供 UPDATE / DELETE**：账本是只增的。想改说明当初写错了，补一条新事件。

增量读回用**自增 id 游标**（``after``），不用时间戳：同一毫秒内多条事件用
时间戳会漏读或重读，id 单调且无并列。这也是对外接口 ``/v1/stories/{id}/events``
的 ``after`` 语义。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from shepherd.flow import _sqlite_guard as guard

TABLE = "domain_events"

#: 新写入的 Issue 资源类型 · Current resource type for issues.
RESOURCE_TYPE_ISSUE = "issue"
#: 旧账本里的资源类型（只读兼容）· Legacy resource type, read-compatible only.
RESOURCE_TYPE_STORY_LEGACY = "story"


def _expand_issue_resource_types(types: list[str]) -> list[str]:
    """story / issue 互为读写兼容：过滤任一个都要同时命中两种历史值."""
    out: list[str] = []
    for item in types:
        val = str(item or "").strip()
        if not val:
            continue
        if val in (RESOURCE_TYPE_ISSUE, RESOURCE_TYPE_STORY_LEGACY):
            for both in (RESOURCE_TYPE_ISSUE, RESOURCE_TYPE_STORY_LEGACY):
                if both not in out:
                    out.append(both)
        elif val not in out:
            out.append(val)
    return out
LIMIT_DEFAULT = 100
LIMIT_MAX = 200


@dataclass(frozen=True)
class DomainEvent:
    """一条领域事件。字段与 ``domain_events`` 表一一对应，``id`` 由库分配。"""

    action: str
    resource_type: str
    resource_id: str
    actor_uid: str = ""
    actor_agent: str = ""
    on_behalf: str = ""
    project_id: str = ""
    before_rev: int | None = None
    after_rev: int | None = None
    fence: int | None = None
    request_id: str = ""
    idempotency_key: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    occurred_at_ms: int = 0
    id: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "occurred_at_ms": self.occurred_at_ms,
            "actor_uid": self.actor_uid,
            "actor_agent": self.actor_agent,
            "on_behalf": self.on_behalf,
            "action": self.action,
            "resource_type": self.resource_type,
            "resource_id": self.resource_id,
            "project_id": self.project_id,
            "before_rev": self.before_rev,
            "after_rev": self.after_rev,
            "fence": self.fence,
            "request_id": self.request_id,
            "idempotency_key": self.idempotency_key,
            "payload": self.payload,
        }


_COLUMNS = (
    "occurred_at_ms, actor_uid, actor_agent, on_behalf, action, resource_type, "
    "resource_id, project_id, before_rev, after_rev, fence, request_id, "
    "idempotency_key, payload_json"
)


def _conn_or_none(conn: sqlite3.Connection | None) -> tuple[sqlite3.Connection | None, bool]:
    if conn is not None:
        return conn, False
    return guard.connect_existing(), True


def _clamp(limit: Any, *, default: int = LIMIT_DEFAULT, maximum: int = LIMIT_MAX) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        value = default
    return max(1, min(value, maximum))


def _as_event(source: DomainEvent | dict[str, Any]) -> DomainEvent | None:
    """把 dict 归一成事件；缺关键字段 ⇒ ``None``（调用方 bug，降级不抛）。"""
    if isinstance(source, DomainEvent):
        event = source
    elif isinstance(source, dict):
        try:
            event = DomainEvent(
                action=str(source.get("action", "") or ""),
                resource_type=str(source.get("resource_type", "") or ""),
                resource_id=str(source.get("resource_id", "") or ""),
                actor_uid=str(source.get("actor_uid", "") or ""),
                actor_agent=str(source.get("actor_agent", "") or ""),
                on_behalf=str(source.get("on_behalf", "") or ""),
                project_id=str(source.get("project_id", "") or ""),
                before_rev=source.get("before_rev"),
                after_rev=source.get("after_rev"),
                fence=source.get("fence"),
                request_id=str(source.get("request_id", "") or ""),
                idempotency_key=str(source.get("idempotency_key", "") or ""),
                payload=dict(source.get("payload") or {}),
                occurred_at_ms=int(source.get("occurred_at_ms") or 0),
            )
        except Exception:
            return None
    else:
        return None
    if not event.action or not event.resource_type or not event.resource_id:
        return None
    return event


def append(
    event: DomainEvent | dict[str, Any],
    *,
    conn: sqlite3.Connection | None = None,
) -> int | None:
    """追加一条事件，返回新行 ``id``。

    降级（**返回 ``None``，不抛**）：

    - 缺 ``action`` / ``resource_type`` / ``resource_id``
    - ``domain_events`` 表不存在（批次 1 迁移前）
    - 数据库打不开 / 写失败
    """
    normalized = _as_event(event)
    if normalized is None:
        return None
    when = normalized.occurred_at_ms or guard.now_ms()

    conn, owned = _conn_or_none(conn)
    try:
        if conn is None or not guard.has_table(conn, TABLE):
            return None
        cursor = conn.execute(
            f"INSERT INTO {TABLE} ({_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                when,
                normalized.actor_uid,
                normalized.actor_agent,
                normalized.on_behalf,
                normalized.action,
                normalized.resource_type,
                normalized.resource_id,
                normalized.project_id,
                normalized.before_rev,
                normalized.after_rev,
                normalized.fence,
                normalized.request_id,
                normalized.idempotency_key,
                guard.dumps(normalized.payload),
            ),
        )
        new_id = int(cursor.lastrowid or 0)
        if owned:
            conn.commit()
        return new_id
    except Exception:
        return None
    finally:
        if owned:
            guard.close_quietly(conn)


def _row_to_event(row: sqlite3.Row) -> DomainEvent:
    keys = row.keys()
    payload = guard.loads(row["payload_json"], {}) if "payload_json" in keys else {}
    return DomainEvent(
        action=str(row["action"] or ""),
        resource_type=str(row["resource_type"] or ""),
        resource_id=str(row["resource_id"] or ""),
        actor_uid=str(row["actor_uid"] or ""),
        actor_agent=str(row["actor_agent"] or ""),
        on_behalf=str(row["on_behalf"] or ""),
        project_id=str(row["project_id"] or ""),
        before_rev=row["before_rev"],
        after_rev=row["after_rev"],
        fence=row["fence"],
        request_id=str(row["request_id"] or ""),
        idempotency_key=str(row["idempotency_key"] or ""),
        payload=payload if isinstance(payload, dict) else {},
        occurred_at_ms=int(row["occurred_at_ms"] or 0),
        id=int(row["id"] or 0),
    )


def list_after(
    after_id: int = 0,
    *,
    resource_type: str | None = None,
    resource_id: str | None = None,
    limit: Any = LIMIT_DEFAULT,
    conn: sqlite3.Connection | None = None,
) -> list[DomainEvent]:
    """增量读回：``id > after_id`` 的事件，按 id 升序，最多 ``limit`` 条。

    ``resource_type`` / ``resource_id`` 可选过滤。表不存在 ⇒ ``[]``（降级不抛）。
    调用方拿最后一条的 ``id`` 当下一轮的 ``after_id`` 即可持续跟进。
    """
    where: list[str] = ["id > ?"]
    params: list[Any] = [int(after_id or 0)]
    if resource_type:
        types = _expand_issue_resource_types([str(resource_type)])
        if len(types) == 1:
            where.append("resource_type = ?")
            params.append(types[0])
        else:
            where.append(f"resource_type IN ({','.join('?' for _ in types)})")
            params.extend(types)
    if resource_id:
        where.append("resource_id = ?")
        params.append(str(resource_id))
    params.append(_clamp(limit))

    conn, owned = _conn_or_none(conn)
    try:
        if conn is None or not guard.has_table(conn, TABLE):
            return []
        rows = conn.execute(
            f"SELECT * FROM {TABLE} WHERE {' AND '.join(where)} ORDER BY id ASC LIMIT ?",
            tuple(params),
        ).fetchall()
        return [_row_to_event(row) for row in rows]
    except Exception:
        return []
    finally:
        if owned:
            guard.close_quietly(conn)


def list_member_events(
    project_id: str,
    *,
    after_id: int = 0,
    limit: Any = LIMIT_DEFAULT,
    conn: sqlite3.Connection | None = None,
) -> list[DomainEvent]:
    """项目成员变更事件的增量读回（``member.*``，按项目作用域）。

    #72 的授权事件读取能力的成员侧读回：成员变更事件以
    ``resource_type='project' / resource_id=<project_id>`` 写入，这里按
    ``member.%`` 前缀过滤，避免把项目上的其他事件（``project.*``）混进来，
    也避免给成员事件另建一套账本。表不存在 ⇒ ``[]``（降级不抛）。
    """
    conn, owned = _conn_or_none(conn)
    try:
        if conn is None or not guard.has_table(conn, TABLE):
            return []
        rows = conn.execute(
            f"SELECT * FROM {TABLE} WHERE id > ? AND resource_type = 'project'"
            " AND resource_id = ? AND action LIKE 'member.%' ORDER BY id ASC LIMIT ?",
            (int(after_id or 0), str(project_id), _clamp(limit)),
        ).fetchall()
        return [_row_to_event(row) for row in rows]
    except Exception:
        return []
    finally:
        if owned:
            guard.close_quietly(conn)


#: LIKE 转义字符 · Escape character used with ``ESCAPE '\'`` in action filters.
_LIKE_ESCAPE = "\\"


def _action_like(pattern: str) -> str:
    """把 action glob 模式（``*`` / ``?``）转成 **LIKE 模式**（已转义）。

    ``*`` → ``%``、``?`` → ``_``；模式文本里的 ``%`` / ``_`` / 转义符本身先转义，
    保证它们只按字面匹配（用户文本永远只是 LIKE 的**参数值**，不拼进 SQL）。
    """
    out: list[str] = []
    for char in str(pattern or ""):
        if char == "*":
            out.append("%")
        elif char == "?":
            out.append("_")
        elif char in ("%", "_", _LIKE_ESCAPE):
            out.append(_LIKE_ESCAPE + char)
        else:
            out.append(char)
    return "".join(out)


def parse_action_patterns(raw: str | Sequence[str] | None) -> list[str]:
    """解析 ``types``（逗号分隔的 action 模式）⇒ 去空项后的模式列表。

    接受 HTTP query 原值（字符串）或序列；按逗号切分并 strip，空项丢弃。
    全空 ⇒ ``[]``（调用方按「不过滤」处理）。模式不做大小写归一。
    """
    if raw is None:
        return []
    candidates: list[str] = []
    if isinstance(raw, str):
        candidates = raw.split(",")
    else:
        for item in raw:
            candidates.extend(str(item or "").split(","))
    patterns: list[str] = []
    for candidate in candidates:
        text = candidate.strip()
        if text:
            patterns.append(text)
    return patterns


def list_for_project(
    project_id: str,
    *,
    after_id: int = 0,
    action_patterns: Sequence[str] | str | None = None,
    limit: Any = LIMIT_DEFAULT,
    conn: sqlite3.Connection | None = None,
) -> list[DomainEvent]:
    """项目级、跨 Issue 的事件流：``project_id = ? AND id > ?``，按 id 升序。

    复用既有索引 ``idx_de_project(project_id, id)``。``action_patterns`` 给了非空
    模式时在 **SQL 里**过滤（glob：``*`` 任意串 / ``?`` 单字符 / 精确值；逗号多个
    模式取并集）—— 过滤条件进入 WHERE 之后 ``LIMIT`` 才生效，所以「过滤 + 分页」
    不会把一页取少。模式文本一律参数化 + 转义，绝不拼进 SQL。表不存在 ⇒ ``[]``。
    """
    patterns = parse_action_patterns(action_patterns)
    where: list[str] = ["project_id = ?", "id > ?"]
    params: list[Any] = [str(project_id), int(after_id or 0)]
    if patterns:
        likes = [_action_like(pattern) for pattern in patterns]
        where.append(
            "(" + " OR ".join("action LIKE ? ESCAPE '\\'" for _ in likes) + ")"
        )
        params.extend(likes)
    params.append(_clamp(limit))

    conn, owned = _conn_or_none(conn)
    try:
        if conn is None or not guard.has_table(conn, TABLE):
            return []
        rows = conn.execute(
            f"SELECT * FROM {TABLE} WHERE {' AND '.join(where)} ORDER BY id ASC LIMIT ?",
            tuple(params),
        ).fetchall()
        return [_row_to_event(row) for row in rows]
    except Exception:
        return []
    finally:
        if owned:
            guard.close_quietly(conn)


def list_for_resources(
    resource_ids: Sequence[str],
    *,
    after_id: int = 0,
    resource_types: Sequence[str] | None = None,
    limit: Any = LIMIT_DEFAULT,
    conn: sqlite3.Connection | None = None,
) -> list[DomainEvent]:
    """一条 Story 及其任务的事件流（``id IN (...)``，按 id 升序，最多 ``limit`` 条）。

    为什么加在这里而不是接口层：批 3 的 ``/v1/stories/{id}/events`` 要同时看到
    Story 自身与它名下任务的事件，而 :func:`list_after` 只接受**单个** ``resource_id``。
    接口层若自己写一份查询与字段映射，就等于给「事件长什么样」造了第二个副本 ——
    这里复用同一个 :func:`_row_to_event`，形状只有一处定义。

    ``resource_ids`` 为空 ⇒ ``[]``（不拼 ``IN ()`` 这种非法 SQL）。
    ``resource_types`` 给了才额外按类型过滤（``None`` = 不按类型过滤）。
    """
    ids = [str(item or "").strip() for item in resource_ids if str(item or "").strip()]
    if not ids:
        return []
    where: list[str] = ["id > ?", f"resource_id IN ({','.join('?' for _ in ids)})"]
    params: list[Any] = [int(after_id or 0), *ids]
    types = _expand_issue_resource_types(
        [str(item or "").strip() for item in (resource_types or []) if str(item or "").strip()]
    )
    if types:
        where.append(f"resource_type IN ({','.join('?' for _ in types)})")
        params.extend(types)
    params.append(_clamp(limit))

    conn, owned = _conn_or_none(conn)
    try:
        if conn is None or not guard.has_table(conn, TABLE):
            return []
        rows = conn.execute(
            f"SELECT * FROM {TABLE} WHERE {' AND '.join(where)} ORDER BY id ASC LIMIT ?",
            tuple(params),
        ).fetchall()
        return [_row_to_event(row) for row in rows]
    except Exception:
        return []
    finally:
        if owned:
            guard.close_quietly(conn)


def latest_id(
    *,
    resource_type: str | None = None,
    resource_id: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> int:
    """当前最大事件 id（读起点/水位线用）。表不存在或空表 ⇒ ``0``。"""
    where: list[str] = []
    params: list[Any] = []
    if resource_type:
        where.append("resource_type = ?")
        params.append(str(resource_type))
    if resource_id:
        where.append("resource_id = ?")
        params.append(str(resource_id))
    clause = f" WHERE {' AND '.join(where)}" if where else ""

    conn, owned = _conn_or_none(conn)
    try:
        if conn is None or not guard.has_table(conn, TABLE):
            return 0
        row = conn.execute(f"SELECT MAX(id) FROM {TABLE}{clause}", tuple(params)).fetchone()
        return int(row[0] or 0) if row is not None else 0
    except Exception:
        return 0
    finally:
        if owned:
            guard.close_quietly(conn)


__all__ = [
    "TABLE",
    "DomainEvent",
    "append",
    "latest_id",
    "list_after",
    "list_for_project",
    "list_for_resources",
    "parse_action_patterns",
]
