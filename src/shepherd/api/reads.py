"""对外 API · 读模型（**只读 SQL，过滤全部下推**）。

契约：``docs/contracts/api-v1.yaml``（``Project`` / ``Issue`` / ``IssueDetail`` /
``FlowInstance`` / ``Event``）

四条纪律（每条都有对应测试）：

1. **过滤在 SQL 里，不在 Python 里**：成员判定是查询内的 ``EXISTS (project_members …)``，
   绝不「先拉全量再筛」。``project_ids`` 只可能来自 ``project_members`` 的查询结果，
   **不接受客户端传入**（接口层也不接受该参数，见 :mod:`shepherd.api.app`）。
2. **keyset 游标，禁止 offset**：排序键与索引一致
   （``idx_fs_project_page(project_id, updated_at, id)``），游标里带 ``s``（作用域），
   换到另一个项目/另一种筛选复用同一游标 ⇒ 400 ``invalid_cursor``。
3. **状态原值透传**：这里不出现任何「open 当 in_progress」之类的映射。
4. **零写 SQL**：本模块只有 ``SELECT``。
"""

from __future__ import annotations

import sqlite3
from typing import Any, Iterable

from shepherd.api import db as db_access
from shepherd.api import errors
from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import authz
from shepherd.flow import events as event_store
from shepherd.flow import idempotency
from shepherd.flow import pagination

#: 读动作名（与 ``authz.ACTION_MIN_ROLE`` 对应）。
ACTION_PROJECT_READ = "project:read"
ACTION_ISSUE_READ = "issue:read"
ACTION_STORY_READ = ACTION_ISSUE_READ  # 兼容别名（deprecated）


def roles_at_least(action: str) -> tuple[str, ...]:
    """该动作允许的角色集合（从 ``authz.ROLE_ORDER`` 推导，不抄一份角色表）。"""
    need = authz.ACTION_MIN_ROLE.get(action)
    if need is None or need not in authz.ROLE_ORDER:
        raise errors.internal_error(f"unknown_action:{action}")
    floor = authz.ROLE_ORDER[need]
    return tuple(role for role, rank in authz.ROLE_ORDER.items() if rank >= floor)


def _role_placeholders(action: str) -> tuple[str, tuple[str, ...]]:
    roles = roles_at_least(action)
    return ",".join("?" for _ in roles), roles


# ── 游标 ─────────────────────────────────────────────────────────────────

def decode_keyset(cursor: str | None, *, scope: str, secret: str | bytes | None) -> list[Any]:
    """解游标并校验作用域；任何异常形态 ⇒ 400 ``invalid_cursor``。

    ``scope`` 绑进签名内容：游标不是「万能的 whence」，它是**这一次查询**的位置。
    把 A 项目的游标拿去查 B 项目必须被拒 —— 否则越权者能借游标推断别的项目有多少条。
    """
    if not cursor:
        return []
    try:
        payload = pagination.decode_cursor(cursor, secret=secret)
    except pagination.PageError as exc:
        raise errors.invalid_cursor(exc.code) from exc
    if str(payload.get("s") or "") != scope:
        raise errors.invalid_cursor("scope_mismatch")
    keys = payload.get("k")
    if not isinstance(keys, list) or len(keys) != 2:
        raise errors.invalid_cursor("keyset_shape")
    return keys


def _paginate(
    rows: list[sqlite3.Row],
    *,
    limit: Any,
    item_fn,
    key_fn,
    scope: str,
    secret: str | bytes | None,
) -> dict[str, Any]:
    """多取一条判「还有下一页」，游标只由**本页最后一条**生成。

    行 → 契约形状的转换放在这里（``item_fn``）：游标键取自**原始行**，
    不用「先转成 dict 再按值反查」—— 那样一旦两条记录字段完全一致就会错位。
    """
    page_size = pagination.clamp_limit(limit)
    has_more = len(rows) > page_size
    kept = rows[:page_size]
    items = [item_fn(row) for row in kept]
    next_cursor = None
    if has_more and kept:
        keys = list(key_fn(kept[-1]))
        next_cursor = pagination.encode_cursor({"k": keys, "s": scope}, secret=secret)
    return {"items": items, "next_cursor": next_cursor}


# ── 行 → 契约形状 ────────────────────────────────────────────────────────

def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _project_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"] or ""),
        "name": str(row["name"] or ""),
        "role": str(row["role"] or ""),
        "created_at_ms": db_access.local_ms(row["created_at"] if "created_at" in row.keys() else ""),
    }


def _issue_row(row: sqlite3.Row) -> dict[str, Any]:
    keys = row.keys()
    issue_id = str(row["id"] or "")
    return {
        # 🏷 对外术语：Issue（工作项）。``story_id`` / ``id`` 保留一版兼容
        "issue_id": issue_id,
        "issue_key": str(row["issue_key"] or "") if "issue_key" in keys else "",
        "type": str(row["type"] or "story") if "type" in keys else "story",
        "parent_issue_id": (
            str(row["parent_issue_id"] or "") if "parent_issue_id" in keys else ""
        ),
        "id": issue_id,
        "story_id": issue_id,
        "project_id": str(row["project_id"] or ""),
        "title": str(row["title"] or ""),
        "status": str(row["status"] or ""),
        "revision": _int(row["revision"]),
        "story_owner": str(row["story_owner"] or ""),
        "assignee": str(row["assignee"] or ""),
        "flow": str(row["flow"] or ""),
        "updated_at_ms": db_access.local_ms(row["updated_at"]),
        "created_at_ms": db_access.local_ms(row["created_at"]),
    }


def _phase_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"] or ""),
        "title": str(row["title"] or ""),
        "sequence": _int(row["sequence"]),
        "status": str(row["status"] or ""),
    }


def _metadata(raw: Any) -> dict[str, Any]:
    """``flow_tasks.metadata`` 是 JSON 文本；坏值 ⇒ ``{}``（不抛）。"""
    loaded = guard.loads(raw, {})
    return loaded if isinstance(loaded, dict) else {}


def _task_row(row: sqlite3.Row, depends_on: Iterable[str]) -> dict[str, Any]:
    keys = set(row.keys())
    return {
        "id": str(row["id"] or ""),
        "phase_id": str(row["phase_id"] or ""),
        "title": str(row["title"] or ""),
        "sequence": _int(row["sequence"]),
        "status": str(row["status"] or ""),
        "assignee": str(row["assignee"] or ""),
        "revision": _int(row["revision"]) if "revision" in keys else 0,
        "verified_delivery_id": str(row["verified_delivery_id"] or "")
        if "verified_delivery_id" in keys
        else "",
        "metadata": _metadata(row["metadata"] if "metadata" in keys else "{}"),
        "depends_on": list(depends_on),
    }


# ── 授权面 ───────────────────────────────────────────────────────────────

def authorized_project_ids(
    conn: sqlite3.Connection,
    uid: str,
    action: str = ACTION_PROJECT_READ,
) -> list[str]:
    """主体在该动作下**有权限**的项目 id（服务端唯一合法来源）。

    接口层从不读客户端的 ``project_ids`` —— 这个函数就是那句话的可执行版本：
    集合只可能来自 ``project_members``（未吊销 + 角色够）。
    """
    placeholder, roles = _role_placeholders(action)
    rows = conn.execute(
        f"SELECT project_id FROM project_members"
        f" WHERE uid = ? AND revoked_at_ms IS NULL AND role IN ({placeholder})"
        f" ORDER BY project_id",
        (uid, *roles),
    ).fetchall()
    return [str(row[0] or "") for row in rows]


def role_in_project(conn: sqlite3.Connection, uid: str, project_id: str) -> str:
    """当前有效角色；不是成员 / 已撤销 ⇒ 空串（不区分「没有这个项目」）。"""
    row = conn.execute(
        "SELECT role FROM project_members WHERE project_id = ? AND uid = ?"
        " AND revoked_at_ms IS NULL ORDER BY granted_at_ms DESC, id DESC LIMIT 1",
        (project_id, uid),
    ).fetchone()
    return str(row[0] or "") if row is not None else ""


def project_of_story(conn: sqlite3.Connection, story_id: str) -> str:
    """Story 的（有效）项目归属；无绑定 ⇒ 空串。"""
    row = conn.execute(
        "SELECT project_id FROM issues WHERE id = ?", (story_id,)
    ).fetchone()
    return str(row[0] or "") if row is not None else ""


def issue_exists(conn: sqlite3.Connection, story_id: str) -> bool:
    row = conn.execute("SELECT 1 FROM issues WHERE id = ?", (story_id,)).fetchone()
    return row is not None


# ── /v1/projects ─────────────────────────────────────────────────────────

def list_projects(
    conn: sqlite3.Connection,
    uid: str,
    *,
    cursor: str | None = None,
    limit: Any = pagination.LIMIT_DEFAULT,
    action: str = ACTION_PROJECT_READ,
    secret: str | bytes | None = None,
) -> dict[str, Any]:
    """当前主体可见的项目。排序键 ``(granted_at_ms, id)`` —— 单调且无并列。"""
    scope = f"projects:{uid}"
    keys = decode_keyset(cursor, scope=scope, secret=secret)
    after_ms = _int(keys[0]) if keys else 0
    after_id = _int(keys[1]) if keys else 0
    placeholder, roles = _role_placeholders(action)
    page_size = pagination.clamp_limit(limit)

    rows = conn.execute(
        "SELECT p.id AS id, p.name AS name, p.created_at AS created_at,"
        " pm.role AS role, pm.granted_at_ms AS granted_at_ms, pm.id AS member_id"
        " FROM project_members pm JOIN projects p ON p.id = pm.project_id"
        " WHERE pm.uid = ? AND pm.revoked_at_ms IS NULL"
        f"   AND pm.role IN ({placeholder})"
        "   AND (pm.granted_at_ms > ? OR (pm.granted_at_ms = ? AND pm.id > ?))"
        " ORDER BY pm.granted_at_ms, pm.id LIMIT ?",
        (uid, *roles, after_ms, after_ms, after_id, page_size + 1),
    ).fetchall()

    return _paginate(
        rows,
        limit=page_size,
        item_fn=_project_row,
        key_fn=lambda row: (row["granted_at_ms"], row["member_id"]),
        scope=scope,
        secret=secret,
    )


# ── /v1/projects/{id}/stories ────────────────────────────────────────────

def list_issues(
    conn: sqlite3.Connection,
    project_id: str,
    uid: str,
    *,
    status: str | None = None,
    issue_type: str | None = None,
    cursor: str | None = None,
    limit: Any = pagination.LIMIT_DEFAULT,
    action: str = ACTION_STORY_READ,
    secret: str | bytes | None = None,
) -> dict[str, Any]:
    """项目内 Story。成员判定与筛选**都在一条 SQL 里**（无「拉全量再筛」）。"""
    status_filter = (status or "").strip()
    scope = f"stories:{project_id}:{status_filter}:{uid}"
    keys = decode_keyset(cursor, scope=scope, secret=secret)
    after_updated = str(keys[0]) if keys else ""
    after_id = str(keys[1]) if keys else ""
    placeholder, roles = _role_placeholders(action)
    page_size = pagination.clamp_limit(limit)

    params: list[Any] = [project_id, uid, *roles]
    status_clause = ""
    if status_filter:
        status_clause = " AND s.status = ?"
        params.append(status_filter)
    type_filter = (issue_type or "").strip().lower()
    if type_filter:
        status_clause += " AND s.type = ?"
        params.append(type_filter)
    params.extend([after_updated, after_updated, after_id, page_size + 1])

    rows = conn.execute(
        "SELECT s.id AS id, s.project_id AS project_id, s.title AS title,"
        " s.status AS status, s.revision AS revision, s.owner AS story_owner,"
        " s.assignee AS assignee, s.flow AS flow, s.type AS type,"
        " s.issue_key AS issue_key, s.issue_number AS issue_number,"
        " s.parent_issue_id AS parent_issue_id,"
        " s.updated_at AS updated_at, s.created_at AS created_at"
        " FROM issues s"
        " WHERE s.project_id = ?"
        "   AND EXISTS (SELECT 1 FROM project_members pm"
        "               WHERE pm.project_id = s.project_id AND pm.uid = ?"
        f"                 AND pm.revoked_at_ms IS NULL AND pm.role IN ({placeholder}))"
        f"{status_clause}"
        "   AND (s.updated_at > ? OR (s.updated_at = ? AND s.id > ?))"
        " ORDER BY s.updated_at, s.id LIMIT ?",
        tuple(params),
    ).fetchall()

    return _paginate(
        rows,
        limit=page_size,
        item_fn=_issue_row,
        key_fn=lambda row: (row["updated_at"], row["id"]),
        scope=scope,
        secret=secret,
    )


# ── /v1/stories/{id} ─────────────────────────────────────────────────────

def get_issue(
    conn: sqlite3.Connection,
    story_id: str,
    uid: str,
    *,
    action: str = ACTION_STORY_READ,
) -> dict[str, Any] | None:
    """Story 详情（含 phases / tasks）。不可见与不存在**同一个** ``None``。"""
    placeholder, roles = _role_placeholders(action)
    row = conn.execute(
        "SELECT s.id AS id, s.project_id AS project_id, s.title AS title,"
        " s.status AS status, s.revision AS revision, s.owner AS story_owner,"
        " s.assignee AS assignee, s.flow AS flow, s.type AS type,"
        " s.issue_key AS issue_key, s.issue_number AS issue_number,"
        " s.parent_issue_id AS parent_issue_id,"
        " s.updated_at AS updated_at, s.created_at AS created_at"
        " FROM issues s"
        " WHERE (s.id = ? OR s.issue_key = ?)"
        "   AND EXISTS (SELECT 1 FROM project_members pm"
        "               WHERE pm.project_id = s.project_id AND pm.uid = ?"
        f"                 AND pm.revoked_at_ms IS NULL AND pm.role IN ({placeholder}))"
        " LIMIT 1",
        (story_id, story_id.strip().upper(), uid, *roles),
    ).fetchone()
    if row is None:
        return None

    detail = _issue_row(row)
    resolved = str(row["id"])
    detail["phases"] = [
        _phase_row(item)
        for item in conn.execute(
            "SELECT id, title, sequence, status FROM flow_phases"
            " WHERE issue_id = ? ORDER BY sequence, id",
            (resolved,),
        ).fetchall()
    ]

    deps: dict[str, list[str]] = {}
    try:
        for dep in conn.execute(
            "SELECT task_id, depends_on FROM task_dependencies"
            " WHERE task_id IN (SELECT id FROM flow_tasks WHERE issue_id = ?)"
            " ORDER BY depends_on",
            (resolved,),
        ).fetchall():
            deps.setdefault(str(dep["task_id"] or ""), []).append(str(dep["depends_on"] or ""))
    except sqlite3.Error:  # 迁移未装 ⇒ 依赖为空（不伪造边）
        deps = {}

    task_rows = conn.execute(
        "SELECT t.* FROM flow_tasks t"
        " JOIN flow_phases p ON p.id = t.phase_id"
        " WHERE t.issue_id = ?"
        " ORDER BY p.sequence, t.sequence, t.id",
        (resolved,),
    ).fetchall()
    detail["tasks"] = [_task_row(item, deps.get(str(item["id"] or ""), [])) for item in task_rows]
    return detail


# ── /v1/stories/{id}/flow ────────────────────────────────────────────────

def resolve_issue_id(conn: sqlite3.Connection, ident: str) -> str:
    """把 ``issue_id`` 或 ``KEY-123`` 解析成内部 id；解析不到原样返回。"""
    raw = str(ident or "").strip()
    if not raw:
        return raw
    row = conn.execute(
        "SELECT id FROM issues WHERE id = ? OR issue_key = ? LIMIT 1",
        (raw, raw.upper()),
    ).fetchone()
    return str(row["id"]) if row is not None else raw


def get_issue_by_project_number(
    conn: sqlite3.Connection, project_ref: str, number: str, uid: str
) -> dict[str, Any] | None:
    """``/v1/projects/{projectRef}/issues/{n}`` —— 项目内短路径。

    ``projectRef`` 可以是项目 id、``project_key`` 或项目名；``number`` 是项目内序号。
    解析成 ``<KEY>-<n>`` 后复用 :func:`get_issue`，可见性判定与全局路径完全一致。
    """
    raw_ref = str(project_ref or "").strip()
    if not raw_ref:
        return None
    try:
        seq = int(str(number or "").strip())
    except (TypeError, ValueError):
        return None
    if seq <= 0:
        return None
    project = conn.execute(
        "SELECT project_key FROM projects WHERE id = ? OR project_key = ? OR name = ? LIMIT 1",
        (raw_ref, raw_ref.upper(), raw_ref),
    ).fetchone()
    if project is None:
        return None
    key = str(project["project_key"] or "").strip()
    if not key:
        return None
    return get_issue(conn, f"{key}-{seq}", uid)


def get_story_flow(conn: sqlite3.Connection, story_id: str, uid: str) -> dict[str, Any] | None:
    """Flow 实例：名称 / **绑定时刻的模板快照** / 绑定状态 + 阶段。

    ``flow_version`` / ``flow_digest`` 读的是绑定行上的快照（迁移 031），
    **不读现在的模板文件** —— 模板后续演化不得改变已绑定 Story 的语义。
    ``snapshot_source`` 如实交代这份值的来源：

    - ``binding`` — 绑定行带快照（本次及以后写的新行）
    - ``legacy`` — 绑定行是老行（031 之前写的，两列都是空串）：无快照可追溯
    - ``unbound`` — 这条 Story 根本没有绑定行（``flow`` 可能是空串）

    不可见或不存在 ⇒ ``None``。
    """
    story = get_issue(conn, story_id, uid)
    if story is None:
        return None
    try:
        binding = conn.execute(
            "SELECT flow, created_at, flow_version, flow_digest FROM issue_flow_bindings"
            " WHERE issue_id = ? ORDER BY id DESC LIMIT 1",
            (story_id,),
        ).fetchone()
    except sqlite3.Error:
        # 031 之前的库：列还不存在 ⇒ 按老行读（不报错、也不假装有快照）。
        binding = conn.execute(
            "SELECT flow, created_at FROM issue_flow_bindings WHERE issue_id = ?"
            " ORDER BY id DESC LIMIT 1",
            (story_id,),
        ).fetchone()

    if binding is None:
        flow_name = flow_version = flow_digest = ""
        snapshot_source = "unbound"
        bound_at_ms = 0
    else:
        keys = set(binding.keys())
        flow_name = str(binding["flow"] or "")
        flow_version = str(binding["flow_version"] or "") if "flow_version" in keys else ""
        flow_digest = str(binding["flow_digest"] or "") if "flow_digest" in keys else ""
        snapshot_source = "binding" if (flow_version or flow_digest) else "legacy"
        bound_at_ms = db_access.local_ms(binding["created_at"])
    return {
        "story_id": story["id"],
        "flow": flow_name or story["flow"],
        # 绑定时刻的快照（固化在绑定行上）；老库/老行如实返回空串。
        "flow_version": flow_version,
        "flow_digest": flow_digest,
        "snapshot_source": snapshot_source,
        "bound_at_ms": bound_at_ms,
        "phases": story["phases"],
    }


# ── /v1/stories/{id}/events ──────────────────────────────────────────────

def story_events(
    conn: sqlite3.Connection,
    story_id: str,
    *,
    after: Any = 0,
    limit: Any = event_store.LIMIT_DEFAULT,
) -> dict[str, Any]:
    """Story 自身 + 其任务的事件流（``id > after``，升序）。"""
    try:
        after_id = int(after or 0)
    except (TypeError, ValueError):
        raise errors.invalid_argument("after_must_be_integer")
    if after_id < 0:
        raise errors.invalid_argument("after_must_be_non_negative")
    task_ids = [
        str(row[0] or "")
        for row in conn.execute(
            "SELECT id FROM flow_tasks WHERE issue_id = ? ORDER BY sequence, id", (story_id,)
        ).fetchall()
    ]
    found = event_store.list_for_resources(
        [story_id, *task_ids],
        after_id=after_id,
        resource_types=("issue", "story", "task"),
        limit=limit,
        conn=conn,
    )
    page_size = min(pagination.clamp_limit(limit, default=event_store.LIMIT_DEFAULT), 200)
    items = [item.to_dict() for item in found[:page_size]]
    next_after = int(items[-1]["id"]) if items else after_id
    return {"items": items, "next_after": next_after}


# ── /v1/operations/{key} ─────────────────────────────────────────────────

def operation_result(
    conn: sqlite3.Connection,
    key: str,
    uid: str,
    *,
    now_ms: int | None = None,
) -> dict[str, Any] | None:
    """幂等结果查询（**只读幂等表，不重放副作用**）。

    返回 ``{"status_code": 当时的状态码, "response": 当时的响应体}``；
    查不到 / 键已过 TTL / 表不存在 ⇒ ``None``（接口层回 404）。

    三条边界：

    - **作用域按主体**：只查 ``subject_uid = uid`` 的行。别人用同一个键跑的
      操作对本次调用方等于不存在（幂等表主键就是 ``(key, subject_uid)``）。
    - **过期即不存在**：TTL 到了这个键可以被重新占用，历史值不再代表「这次操
      作」⇒ 与「查不到」同一处理（不返回一条会误导客户端重放的新旧混血结果）。
    - ``status_code == 0`` 表示首次请求**仍在执行**（账已登记、结果未写回）。
      接口层据此回 409 ``idempotency_in_progress``，而不是拿 0 冒充「当时那次
      响应」。
    """
    outcome = idempotency.lookup(str(key or ""), subject_uid=str(uid or ""), conn=conn)
    if outcome is None:
        return None
    now = int(now_ms if now_ms is not None else guard.now_ms())
    if outcome.expires_at_ms and outcome.expires_at_ms <= now:
        return None
    stored = outcome.response
    body = stored.get("data") if isinstance(stored, dict) else None
    if not isinstance(body, dict):
        body = stored if isinstance(stored, dict) else None
    return {"status_code": int(outcome.status_code or 0), "response": body}


__all__ = [
    "ACTION_PROJECT_READ",
    "ACTION_STORY_READ",
    "ACTION_ISSUE_READ",
    "authorized_project_ids",
    "decode_keyset",
    "get_issue",
    "get_story_flow",
    "list_projects",
    "list_issues",
    "operation_result",
    "project_of_story",
    "role_in_project",
    "roles_at_least",
    "story_events",
    "issue_exists",
]


# ── 兼容别名（deprecated，下个大版本删）────────────────────────────────
get_story = get_issue
list_stories = list_issues
story_exists = issue_exists
_issue_row = _issue_row
