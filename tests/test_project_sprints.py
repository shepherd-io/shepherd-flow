"""项目 Sprint（时间承诺轴）· API 行为测试（0.7.2 · 迁移 070 · §8.9 验收清单）。

覆盖：

1. 迁移 / schema：flow latest = 070；`issues` / `flow_tasks` 上没有 `sprint_id` 列；
   `RUNTIME_REQUIRED_TABLES` 含两张 Sprint 表；唯一 active / 唯一有效成员关系的
   部分唯一索引真实生效（直接写库撞约束）。
2. 生命周期：create（planned）→ start（唯一 active）→ close（只读）；时间窗校验；
   名称项目内唯一；未知字段 400；`If-Match` 必填与 409 `sprint_conflict`。
3. Issue 关联：PUT / DELETE；换 Sprint 保留历史（旧行 `removed_at_ms` / `removed_by`）；
   跨项目 404 `sprint_not_found`；已归档 Issue 409 `issue_archived`。
4. 关闭守卫：未完成成员（含 `resolved`）⇒ 409 `sprint_has_open_issues`；
   `force` 缺 `reason` ⇒ 400 `close_reason_required`；只有 `done` / `archived` 可直接关。
5. 过滤 / 游标：`sprint_id` 原生参数（不走 `field.*`）、空值不过滤、进 cursor scope；
   不带 `sprint_id` 时 scope 一字不改（旧游标继续可用）。
6. 权限：reporter 只读；developer 可设 Issue 的 Sprint 不可管理 Sprint；
   maintainer 可管理；非成员 / 不存在项目 404；`sprint:manage` 不在默认授予里。
7. 项目开关：默认 `off` 写命令 403 `sprint_disabled`、读面照常；`PATCH task-settings`
   写 `sprint_mode` 走 `project:update`；`off -> on -> off` 数据原样保留。
8. 投影 / 计数：Issue 详情 `sprint_id` / `sprint` 摘要；未分配 ⇒ `""` / `null`；
   列表与详情同源；`archived` 不进分母、`resolved` 不计 `done`；`unassigned_count`。
9. 事件：`sprint.created` / `sprint.updated` / `sprint.started` / `sprint.closed` /
   `issue.sprint_changed` 写入 `domain_events`，payload 与 §8.6 一致；五条都在
   automation trigger 目录里。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest
from _api_world import World

from shepherd import identity_ownership as ownership
from shepherd.flow import automation_events, db as flow_db

PRJ = "prj-spr"
OTHER = "prj-other"
MAINT = "uid-spr-maint"
DEV = "uid-spr-dev"
REPORTER = "uid-spr-reporter"
OUTSIDER = "uid-spr-outsider"


# ── 夹具与 helpers ──────────────────────────────────────────────────────────


def _token(world: World, uid: str) -> str:
    return world.mint(uid, kind="human", label=uid)


def _call(
    world: World,
    method: str,
    target: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    rev: int | None = None,
    key: str | None = None,
):
    headers: dict[str, str] = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if rev is not None:
        headers["If-Match"] = f'"rev={rev}"'
    if key is not None:
        headers["Idempotency-Key"] = key
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload:
        headers["Content-Type"] = "application/json"
    return world.app.handle(method, target, headers, payload)


def _seed(world: World) -> None:
    world.add_project(PRJ, name="Sprint 项目", project_key="SPRT")
    world.add_project(OTHER, name="另一个项目", project_key="OTHR")
    for uid, role in ((MAINT, "maintainer"), (DEV, "developer"), (REPORTER, "reporter")):
        world.add_member(uid, role, project_id=PRJ)
    world.add_member(MAINT, "maintainer", project_id=OTHER)


@pytest.fixture()
def world(tmp_path):
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _error(response, status: int = 400) -> tuple[str, dict]:
    assert response.status == status, response.payload
    return response.payload["code"], response.payload.get("details", {})


def _create_sprint(
    world: World,
    token: str,
    name: str,
    *,
    project: str = PRJ,
    key: str | None = None,
    **extra: Any,
):
    return _call(
        world,
        "POST",
        f"/v1/projects/{project}/sprints",
        token=token,
        body={"name": name, **extra},
        key=key,
    )


def _new_sprint(world: World, token: str, name: str, **extra: Any) -> dict[str, Any]:
    response = _create_sprint(world, token, name, **extra)
    assert response.status == 201, response.payload
    return response.payload["sprint"]


def _patch_sprint(world: World, token: str, sprint_id: str, rev: int, **body: Any):
    return _call(
        world,
        "PATCH",
        f"/v1/projects/{PRJ}/sprints/{sprint_id}",
        token=token,
        body=body,
        rev=rev,
    )


def _start(world: World, token: str, sprint_id: str, rev: int):
    return _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/sprints/{sprint_id}/start",
        token=token,
        rev=rev,
    )


def _close(
    world: World,
    token: str,
    sprint_id: str,
    rev: int,
    body: dict[str, Any] | None = None,
):
    return _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/sprints/{sprint_id}/close",
        token=token,
        body=body,
        rev=rev,
    )


def _set_issue_sprint(world: World, token: str, issue_id: str, sprint_id: str):
    return _call(
        world,
        "PUT",
        f"/v1/issues/{issue_id}/sprint",
        token=token,
        body={"sprint_id": sprint_id},
    )


def _clear_issue_sprint(world: World, token: str, issue_id: str):
    return _call(world, "DELETE", f"/v1/issues/{issue_id}/sprint", token=token)


def _enable_sprints(world: World, token: str, project: str = PRJ) -> None:
    """打开项目 Sprint 开关（默认 off；写命令需要显式 opt-in）。"""
    response = _call(
        world,
        "PATCH",
        f"/v1/projects/{project}/task-settings",
        token=token,
        body={"sprint_mode": "on"},
    )
    assert response.status == 200, response.payload
    assert response.payload["sprint_mode"] == "on"


def _events(world: World, action: str, resource_id: str = "") -> list[dict[str, Any]]:
    sql = "SELECT action, resource_type, resource_id, payload_json FROM domain_events WHERE action = ?"
    params: list[Any] = [action]
    if resource_id:
        sql += " AND resource_id = ?"
        params.append(resource_id)
    rows = world._conn.execute(sql + " ORDER BY id", tuple(params)).fetchall()
    return [
        {
            "action": row["action"],
            "resource_type": row["resource_type"],
            "resource_id": row["resource_id"],
            "payload": json.loads(row["payload_json"] or "{}"),
        }
        for row in rows
    ]


# ── 1. 迁移 / schema ────────────────────────────────────────────────────────


def test_migration_070_schema_shape(world: World):
    """迁移 070：latest >= 070；不预埋 issues.sprint_id；两张表在 RUNTIME_REQUIRED_TABLES."""
    from shepherd import schema_baseline

    # 070 的判据是「070 已落地、latest 不倒退」；后续迁移（071 …）只增不改。
    assert schema_baseline.latest_schema_version() >= 70
    assert "project_sprints" in flow_db.RUNTIME_REQUIRED_TABLES
    assert "issue_sprints" in flow_db.RUNTIME_REQUIRED_TABLES

    issue_cols = {
        str(row["name"])
        for row in world._conn.execute("PRAGMA table_info(issues)").fetchall()
    }
    assert "sprint_id" not in issue_cols
    task_cols = {
        str(row["name"])
        for row in world._conn.execute("PRAGMA table_info(flow_tasks)").fetchall()
    }
    assert "sprint_id" not in task_cols

    project_cols = {
        str(row["name"])
        for row in world._conn.execute("PRAGMA table_info(projects)").fetchall()
    }
    assert "sprint_mode" in project_cols
    # 读侧计算，不存会过期的 progress / counts 列
    sprint_cols = {
        str(row["name"])
        for row in world._conn.execute("PRAGMA table_info(project_sprints)").fetchall()
    }
    assert "progress" not in sprint_cols and "counts" not in sprint_cols
    # 没有 relation 列（v1 只有「属于这个 Sprint」一种语义）
    link_cols = {
        str(row["name"])
        for row in world._conn.execute("PRAGMA table_info(issue_sprints)").fetchall()
    }
    assert "relation" not in link_cols


def test_partial_unique_indexes_enforce_invariants_in_db(world: World):
    """唯二 active / 唯一有效成员关系由部分唯一索引兜底（并发场景的最后一道门）。"""
    _seed(world)
    conn = world._conn
    conn.execute(
        "INSERT INTO project_sprints (sprint_id, project_id, name, state,"
        " created_at_ms, updated_at_ms) VALUES ('spr-aaaa0001', ?, 'A', 'active', 1, 1)",
        (PRJ,),
    )
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO project_sprints (sprint_id, project_id, name, state,"
            " created_at_ms, updated_at_ms)"
            " VALUES ('spr-aaaa0002', ?, 'B', 'active', 1, 1)",
            (PRJ,),
        )
    conn.rollback()

    # 同项目重名（唯一索引）
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO project_sprints (sprint_id, project_id, name, state,"
            " created_at_ms, updated_at_ms)"
            " VALUES ('spr-aaaa0003', ?, 'A', 'planned', 1, 1)",
            (PRJ,),
        )
    conn.rollback()

    # 同一 Issue 最多一条有效成员关系
    world.add_story("story-1", PRJ)
    conn.execute(
        "INSERT INTO issue_sprints (issue_id, sprint_id, added_at_ms, added_by)"
        " VALUES ('story-1', 'spr-aaaa0001', 1, 'tester')"
    )
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO issue_sprints (issue_id, sprint_id, added_at_ms, added_by)"
            " VALUES ('story-1', 'spr-aaaa0001', 2, 'tester')"
        )
    conn.rollback()


# ── 2. 生命周期 ─────────────────────────────────────────────────────────────


def test_sprint_lifecycle_and_read_model(world: World):
    _seed(world)
    token = _token(world, MAINT)
    _enable_sprints(world, token)

    sprint = _new_sprint(
        world,
        token,
        "2026-S1",
        goal="把 Sprint 落地",
        starts_at_ms=1_764_600_000_000,
        ends_at_ms=1_767_192_000_000,
    )
    sprint_id = sprint["sprint_id"]
    assert sprint_id.startswith("spr-") and len(sprint_id) == 12
    assert sprint["state"] == "planned"
    assert sprint["goal"] == "把 Sprint 落地"
    assert sprint["sequence"] == 1
    assert sprint["revision"] == 0
    assert sprint["created_by"] == MAINT
    assert sprint["closed_at_ms"] is None
    assert sprint["closed_by"] == ""
    assert sprint["close_reason"] == ""
    assert sprint["counts"]["open"] == 0
    assert sprint["progress"] == {"done": 0, "total": 0, "percent": 0}

    # 同项目第二个 Sprint：sequence 递增；列表排序 planned 内按 starts_at_ms / sequence
    second = _new_sprint(world, token, "2026-S2")
    assert second["sequence"] == 2
    listed = world.get(f"/v1/projects/{PRJ}/sprints", token=token)
    assert listed.status == 200, listed.payload
    assert [item["sprint_id"] for item in listed.payload["items"]] == [
        sprint_id,
        second["sprint_id"],
    ]
    assert listed.payload["unassigned_count"] == 0

    detail = world.get(f"/v1/projects/{PRJ}/sprints/{sprint_id}", token=token)
    assert detail.status == 200, detail.payload
    assert detail.payload["name"] == "2026-S1"
    assert "counts" in detail.payload and "progress" in detail.payload

    # PATCH：改计划字段（If-Match 必填；不符 ⇒ 409 sprint_conflict）
    missing = _call(
        world,
        "PATCH",
        f"/v1/projects/{PRJ}/sprints/{sprint_id}",
        token=token,
        body={"goal": "新目标"},
    )
    code, details = _error(missing)
    assert code == "invalid_argument" and details["reason"] == "if_match_required"

    stale = _patch_sprint(world, token, sprint_id, 7, goal="新目标")
    code, details = _error(stale, 409)
    assert code == "sprint_conflict" and details["current_revision"] == 0

    patched = _patch_sprint(world, token, sprint_id, 0, goal="新目标", name="2026-S1b")
    assert patched.status == 200, patched.payload
    assert patched.payload["changed"] is True
    assert patched.payload["sprint"]["goal"] == "新目标"
    assert patched.payload["sprint"]["name"] == "2026-S1b"
    assert patched.payload["sprint"]["revision"] == 1

    # 同值 PATCH ⇒ changed=false（不写事件、不 bump revision）
    noop = _patch_sprint(world, token, sprint_id, 1, goal="新目标")
    assert noop.status == 200, noop.payload
    assert noop.payload["changed"] is False
    assert noop.payload["sprint"]["revision"] == 1

    # start：planned -> active
    started = _start(world, token, sprint_id, 1)
    assert started.status == 200, started.payload
    assert started.payload["changed"] is True
    assert started.payload["sprint"]["state"] == "active"
    assert started.payload["sprint"]["revision"] == 2

    # 已经 active ⇒ 幂等 200 changed=false
    again = _start(world, token, sprint_id, 2)
    assert again.status == 200, again.payload
    assert again.payload["changed"] is False

    # 列表排序：active 在 planned 之前
    listed = world.get(f"/v1/projects/{PRJ}/sprints", token=token)
    assert [item["state"] for item in listed.payload["items"]] == ["active", "planned"]
    active_only = world.get(f"/v1/projects/{PRJ}/sprints?state=active", token=token)
    assert [item["sprint_id"] for item in active_only.payload["items"]] == [sprint_id]

    # close：无成员 ⇒ 可直接关
    closed = _close(world, token, sprint_id, 2)
    assert closed.status == 200, closed.payload
    assert closed.payload["changed"] is True
    assert closed.payload["sprint"]["state"] == "closed"
    assert closed.payload["sprint"]["closed_at_ms"] is not None
    assert closed.payload["sprint"]["closed_by"] == MAINT
    assert closed.payload["sprint"]["close_reason"] == ""

    # 重复 close ⇒ changed=false 且保留首次关闭事实
    first_closed_at = closed.payload["sprint"]["closed_at_ms"]
    repeat = _close(world, token, sprint_id, 3)
    assert repeat.status == 200, repeat.payload
    assert repeat.payload["changed"] is False
    assert repeat.payload["sprint"]["closed_at_ms"] == first_closed_at
    assert repeat.payload["sprint"]["closed_by"] == MAINT


def test_sprint_only_one_active_per_project(world: World):
    _seed(world)
    token = _token(world, MAINT)
    _enable_sprints(world, token)
    first = _new_sprint(world, token, "S1")
    second = _new_sprint(world, token, "S2")

    ok = _start(world, token, first["sprint_id"], 0)
    assert ok.status == 200, ok.payload

    conflict = _start(world, token, second["sprint_id"], 0)
    code, details = _error(conflict, 409)
    assert code == "sprint_state_conflict"
    assert details["reason"] == "active_exists"
    assert details["current_sprint_id"] == first["sprint_id"]

    # 跨项目各有一个 active ⇒ 允许
    _enable_sprints(world, token, OTHER)
    other = _create_sprint(world, token, "Other S1", project=OTHER)
    assert other.status == 201, other.payload
    other_id = other.payload["sprint"]["sprint_id"]
    other_started = _call(
        world,
        "POST",
        f"/v1/projects/{OTHER}/sprints/{other_id}/start",
        token=token,
        rev=0,
    )
    assert other_started.status == 200, other_started.payload
    assert other_started.payload["sprint"]["state"] == "active"


def test_sprint_name_unique_within_project_only(world: World):
    _seed(world)
    token = _token(world, MAINT)
    _enable_sprints(world, token)
    _enable_sprints(world, token, OTHER)
    _new_sprint(world, token, "同名")
    dup = _create_sprint(world, token, "同名")
    code, details = _error(dup)
    assert code == "invalid_argument"
    assert details["reason"] == "duplicate_sprint_name"

    # 不同项目可以同名
    other = _create_sprint(world, token, "同名", project=OTHER)
    assert other.status == 201, other.payload


def test_sprint_window_validation_and_clear(world: World):
    _seed(world)
    token = _token(world, MAINT)
    _enable_sprints(world, token)

    bad = _create_sprint(world, token, "S-bad", starts_at_ms=2000, ends_at_ms=1000)
    code, details = _error(bad)
    assert code == "invalid_argument"
    assert details["reason"] == "invalid_sprint_window"

    sprint = _new_sprint(world, token, "S-ok", starts_at_ms=1000, ends_at_ms=2000)
    sid = sprint["sprint_id"]

    bad_patch = _patch_sprint(world, token, sid, 0, starts_at_ms=3000)
    code, details = _error(bad_patch)
    assert code == "invalid_argument"
    assert details["reason"] == "invalid_sprint_window"

    # 同时给值与 clear ⇒ 400
    both = _patch_sprint(world, token, sid, 0, starts_at_ms=1000, clear_starts_at_ms=True)
    code, details = _error(both)
    assert code == "invalid_argument"

    # clear 清空后不违反约束（ends 仍在、starts 为 null）
    cleared = _patch_sprint(world, token, sid, 0, clear_starts_at_ms=True)
    assert cleared.status == 200, cleared.payload
    assert cleared.payload["sprint"]["starts_at_ms"] is None
    assert cleared.payload["sprint"]["ends_at_ms"] == 2000


def test_sprint_unknown_body_fields_and_query(world: World):
    _seed(world)
    token = _token(world, MAINT)
    _enable_sprints(world, token)
    sprint = _new_sprint(world, token, "S-unknown")
    sid = sprint["sprint_id"]

    create_extra = _create_sprint(world, token, "S-extra", state="active")
    code, details = _error(create_extra)
    assert code == "invalid_argument" and details["reason"] == "unknown_body_field"

    patch_state = _patch_sprint(world, token, sid, 0, state="active")
    code, details = _error(patch_state)
    assert code == "invalid_argument" and details["reason"] == "unknown_body_field"

    patch_closed = _patch_sprint(world, token, sid, 0, closed_at_ms=123)
    code, details = _error(patch_closed)
    assert code == "invalid_argument" and details["reason"] == "unknown_body_field"

    close_extra = _close(world, token, sid, 0, {"bogus": True})
    code, details = _error(close_extra)
    assert code == "invalid_argument" and details["reason"] == "unknown_body_field"

    listed = _call(world, "GET", f"/v1/projects/{PRJ}/sprints?foo=bar", token=token)
    code, details = _error(listed)
    assert code == "invalid_argument"
    assert details["reason"] == "unknown_parameter" and details["param"] == "foo"


# ── 3. Issue 关联 / 历史关系 / 跨项目 ──────────────────────────────────────


def test_issue_sprint_link_history_and_projection(world: World):
    _seed(world)
    token = _token(world, MAINT)
    _enable_sprints(world, token)
    a = _new_sprint(world, token, "Sprint A", goal="A 的目标")
    b = _new_sprint(world, token, "Sprint B")
    world.add_story("story-1", PRJ, title="Issue 1", status="open")

    # 未分配 ⇒ "" / null（字段恒存在）
    detail = world.get("/v1/issues/story-1", token=token)
    assert detail.status == 200, detail.payload
    assert detail.payload["sprint_id"] == ""
    assert detail.payload["sprint"] is None

    # PUT 设置
    linked = _set_issue_sprint(world, token, "story-1", a["sprint_id"])
    assert linked.status == 200, linked.payload
    assert linked.payload["changed"] is True
    assert linked.payload["issue_id"] == "story-1"
    assert linked.payload["sprint"]["sprint_id"] == a["sprint_id"]
    assert linked.payload["sprint"]["name"] == "Sprint A"
    assert linked.payload["sprint"]["state"] == "planned"
    assert linked.payload["sprint"]["goal"] == "A 的目标"

    # 同一 Sprint 再 PUT ⇒ changed=false，不写新行
    same = _set_issue_sprint(world, token, "story-1", a["sprint_id"])
    assert same.status == 200, same.payload
    assert same.payload["changed"] is False
    rows = world._conn.execute(
        "SELECT id, removed_at_ms FROM issue_sprints WHERE issue_id = 'story-1' ORDER BY id"
    ).fetchall()
    assert len(rows) == 1 and rows[0]["removed_at_ms"] is None

    # 换 Sprint：旧行写 removed_at_ms / removed_by + 新增一行
    moved = _set_issue_sprint(world, token, "story-1", b["sprint_id"])
    assert moved.status == 200, moved.payload
    assert moved.payload["changed"] is True
    assert moved.payload["sprint"]["sprint_id"] == b["sprint_id"]
    rows = world._conn.execute(
        "SELECT id, sprint_id, removed_at_ms, removed_by FROM issue_sprints"
        " WHERE issue_id = 'story-1' ORDER BY id"
    ).fetchall()
    assert len(rows) == 2
    assert rows[0]["sprint_id"] == a["sprint_id"]
    assert rows[0]["removed_at_ms"] is not None
    assert rows[0]["removed_by"] == MAINT
    assert rows[1]["sprint_id"] == b["sprint_id"]
    assert rows[1]["removed_at_ms"] is None

    # 详情投影跟随当前有效关系
    detail = world.get("/v1/issues/story-1", token=token)
    assert detail.payload["sprint_id"] == b["sprint_id"]
    assert detail.payload["sprint"]["sprint_id"] == b["sprint_id"]
    assert set(detail.payload["sprint"]) == {
        "sprint_id",
        "name",
        "state",
        "starts_at_ms",
        "ends_at_ms",
        "goal",
    }

    # 列表投影同源
    listed = world.get(f"/v1/projects/{PRJ}/issues", token=token)
    assert listed.status == 200, listed.payload
    item = [i for i in listed.payload["items"] if i["issue_id"] == "story-1"][0]
    assert item["sprint_id"] == b["sprint_id"]
    assert item["sprint"] == detail.payload["sprint"]

    # DELETE 清空 → 事件 to=""；再 DELETE ⇒ changed=false
    cleared = _clear_issue_sprint(world, token, "story-1")
    assert cleared.status == 200, cleared.payload
    assert cleared.payload["changed"] is True
    assert cleared.payload["sprint"] is None
    rows = world._conn.execute(
        "SELECT removed_at_ms, removed_by FROM issue_sprints"
        " WHERE issue_id = 'story-1' AND removed_at_ms IS NULL"
    ).fetchall()
    assert rows == []

    again = _clear_issue_sprint(world, token, "story-1")
    assert again.status == 200, again.payload
    assert again.payload["changed"] is False

    # 清空后再 PUT 新增一行（历史保留）
    back = _set_issue_sprint(world, token, "story-1", a["sprint_id"])
    assert back.status == 200 and back.payload["changed"] is True
    total = world._conn.execute(
        "SELECT count(*) AS n FROM issue_sprints WHERE issue_id = 'story-1'"
    ).fetchone()["n"]
    assert total == 3


def test_issue_sprint_cross_project_and_archived(world: World):
    _seed(world)
    token = _token(world, MAINT)
    _enable_sprints(world, token)
    _enable_sprints(world, token, OTHER)
    mine = _new_sprint(world, token, "Mine")
    other = _create_sprint(world, token, "Other", project=OTHER)
    assert other.status == 201, other.payload
    other_id = other.payload["sprint"]["sprint_id"]
    world.add_story("story-1", PRJ, title="Issue 1", status="open")

    # 属于 PRJ 的 Issue PUT 别的项目的 Sprint ⇒ 404 sprint_not_found（不泄露存在）
    wrong = _set_issue_sprint(world, token, "story-1", other_id)
    code, details = _error(wrong, 404)
    assert code == "sprint_not_found"

    # 根本不存在 ⇒ 同一个 404
    missing = _set_issue_sprint(world, token, "story-1", "spr-doesnot01")
    code, details = _error(missing, 404)
    assert code == "sprint_not_found"

    # GET 别的项目的 sprint 路径同理 404
    foreign = world.get(f"/v1/projects/{PRJ}/sprints/{other_id}", token=token)
    code, details = _error(foreign, 404)
    assert code == "sprint_not_found"

    # 已归档 Issue ⇒ 409 issue_archived
    world.add_story("story-arch", PRJ, title="归档", status="archived")
    world._conn.execute(
        "UPDATE issues SET archived_at = '2026-01-01T00:00:00Z', archived_by = 'tester',"
        " archived_from_status = 'open' WHERE id = 'story-arch'"
    )
    world._conn.commit()
    archived = _set_issue_sprint(world, token, "story-arch", mine["sprint_id"])
    code, details = _error(archived, 409)
    assert code == "issue_archived"


# ── 4. closed 只读与关闭守卫 ───────────────────────────────────────────────


def test_closed_sprint_is_read_only_and_keeps_members(world: World):
    _seed(world)
    token = _token(world, MAINT)
    _enable_sprints(world, token)
    sprint = _new_sprint(world, token, "S-closed")
    sid = sprint["sprint_id"]
    world.add_story("story-1", PRJ, title="done issue", status="done")

    linked = _set_issue_sprint(world, token, "story-1", sid)
    assert linked.status == 200, linked.payload

    closed = _close(world, token, sid, 0)
    assert closed.status == 200, closed.payload
    assert closed.payload["sprint"]["state"] == "closed"

    # PATCH / start ⇒ 409 sprint_closed
    patched = _patch_sprint(world, token, sid, 1, goal="x")
    code, details = _error(patched, 409)
    assert code == "sprint_closed"

    started = _start(world, token, sid, 1)
    code, details = _error(started, 409)
    assert code == "sprint_closed"

    # PUT 指向 closed Sprint ⇒ 409 sprint_closed（无论 Issue 原先属于哪个 Sprint）
    world.add_story("story-2", PRJ, title="open issue", status="open")
    to_closed = _set_issue_sprint(world, token, "story-2", sid)
    code, details = _error(to_closed, 409)
    assert code == "sprint_closed"

    # 关闭不批量移除成员关系：removed_at_ms 保持 NULL
    rows = world._conn.execute(
        "SELECT removed_at_ms FROM issue_sprints WHERE issue_id = 'story-1' AND sprint_id = ?",
        (sid,),
    ).fetchall()
    assert len(rows) == 1 and rows[0]["removed_at_ms"] is None

    # 仍是读对象：详情 / 列表过滤照常
    detail = world.get(f"/v1/projects/{PRJ}/sprints/{sid}", token=token)
    assert detail.status == 200 and detail.payload["counts"]["done"] == 1
    filtered = world.get(
        f"/v1/projects/{PRJ}/issues?sprint_id={sid}", token=token
    )
    assert filtered.status == 200, filtered.payload
    assert [i["issue_id"] for i in filtered.payload["items"]] == ["story-1"]
    # Issue 详情摘要仍看得到它曾属于该 Sprint
    issue_detail = world.get("/v1/issues/story-1", token=token)
    assert issue_detail.payload["sprint"]["state"] == "closed"

    # DELETE 仍可清空（清的是 Issue 的当前归属）
    cleared = _clear_issue_sprint(world, token, "story-1")
    assert cleared.status == 200 and cleared.payload["changed"] is True


def test_close_guard_requires_force_and_reason(world: World):
    _seed(world)
    token = _token(world, MAINT)
    _enable_sprints(world, token)
    sprint = _new_sprint(world, token, "S-guard")
    sid = sprint["sprint_id"]
    for issue_id, status in (
        ("story-open", "open"),
        ("story-wip", "in_progress"),
        ("story-res", "resolved"),
    ):
        world.add_story(issue_id, PRJ, title=issue_id, status=status)
        linked = _set_issue_sprint(world, token, issue_id, sid)
        assert linked.status == 200, linked.payload

    blocked = _close(world, token, sid, 0)
    code, details = _error(blocked, 409)
    assert code == "sprint_has_open_issues"
    assert details["open_issue_count"] == 3

    # force 少 reason ⇒ 400 close_reason_required
    no_reason = _close(world, token, sid, 0, {"force": True})
    code, details = _error(no_reason)
    assert code == "invalid_argument"
    assert details["reason"] == "close_reason_required"

    # force + 空串 reason 也不行
    blank_reason = _close(world, token, sid, 0, {"force": True, "reason": "  "})
    code, details = _error(blank_reason)
    assert code == "invalid_argument" and details["reason"] == "close_reason_required"

    forced = _close(world, token, sid, 0, {"force": True, "reason": "时间窗已到"})
    assert forced.status == 200, forced.payload
    assert forced.payload["sprint"]["state"] == "closed"
    assert forced.payload["sprint"]["close_reason"] == "时间窗已到"

    events = _events(world, "sprint.closed", sid)
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["from"] == "planned"
    assert payload["to"] == "closed"
    assert payload["open_issue_count"] == 3
    assert payload["forced"] is True
    assert payload["reason"] == "时间窗已到"


def test_close_allowed_without_force_when_members_done_or_archived(world: World):
    _seed(world)
    token = _token(world, MAINT)
    _enable_sprints(world, token)
    sprint = _new_sprint(world, token, "S-done")
    sid = sprint["sprint_id"]
    # 已归档 Issue 不能「新关联」（409 issue_archived），但「先关联、后归档」是合法
    # 历史：这里先关联再在库里归档，验证归档成员不挡关闭。
    for issue_id, status in (("story-done", "done"), ("story-arch", "open")):
        world.add_story(issue_id, PRJ, title=issue_id, status=status)
        assert _set_issue_sprint(world, token, issue_id, sid).status == 200
    world._conn.execute("UPDATE issues SET status = 'archived' WHERE id = 'story-arch'")
    world._conn.commit()
    closed = _close(world, token, sid, 0)
    assert closed.status == 200, closed.payload
    assert closed.payload["sprint"]["state"] == "closed"
    payload = _events(world, "sprint.closed", sid)[0]["payload"]
    assert payload["forced"] is False
    assert payload["open_issue_count"] == 0


# ── 5. 过滤 / 游标 ─────────────────────────────────────────────────────────


def test_issue_list_sprint_filter_and_cursor_scope(world: World):
    _seed(world)
    token = _token(world, MAINT)
    _enable_sprints(world, token)
    sprint = _new_sprint(world, token, "S-filter")
    sid = sprint["sprint_id"]
    for idx in range(3):
        world.add_story(f"story-in-{idx}", PRJ, title=f"in {idx}", status="open")
        assert _set_issue_sprint(world, token, f"story-in-{idx}", sid).status == 200
    world.add_story("story-out", PRJ, title="out", status="open")

    listed = world.get(f"/v1/projects/{PRJ}/issues?sprint_id={sid}", token=token)
    assert listed.status == 200, listed.payload
    assert {i["issue_id"] for i in listed.payload["items"]} == {
        "story-in-0",
        "story-in-1",
        "story-in-2",
    }

    # 空值 = 不过滤
    empty = world.get(f"/v1/projects/{PRJ}/issues?sprint_id=", token=token)
    assert empty.status == 200, empty.payload
    assert len(empty.payload["items"]) == 4

    # 未知 sprint_id ⇒ 空页（不 404）
    unknown = world.get("/v1/projects/prj-spr/issues?sprint_id=spr-unknown01", token=token)
    assert unknown.status == 200, unknown.payload
    assert unknown.payload["items"] == []

    # 同过滤翻页
    page1 = world.get(f"/v1/projects/{PRJ}/issues?sprint_id={sid}&limit=2", token=token)
    assert page1.status == 200, page1.payload
    cursor = page1.payload["next_cursor"]
    assert cursor and len(page1.payload["items"]) == 2
    page2 = world.get(
        f"/v1/projects/{PRJ}/issues?sprint_id={sid}&limit=2&cursor={cursor}", token=token
    )
    assert page2.status == 200, page2.payload
    assert len(page2.payload["items"]) == 1
    seen = {i["issue_id"] for i in page1.payload["items"]} | {
        i["issue_id"] for i in page2.payload["items"]
    }
    assert seen == {"story-in-0", "story-in-1", "story-in-2"}

    # 换过滤条件（去掉 sprint_id / 换另一个）⇒ 旧游标 400 invalid_cursor
    dropped = world.get(f"/v1/projects/{PRJ}/issues?limit=2&cursor={cursor}", token=token)
    code, details = _error(dropped)
    assert code == "invalid_cursor"
    other = world.get(
        f"/v1/projects/{PRJ}/issues?sprint_id=spr-other001&limit=2&cursor={cursor}",
        token=token,
    )
    code, details = _error(other)
    assert code == "invalid_cursor"

    # 不带 sprint_id 的游标照旧有效（scope 字符串一字不改）
    plain1 = world.get(f"/v1/projects/{PRJ}/issues?limit=2", token=token)
    assert plain1.status == 200 and plain1.payload["next_cursor"]
    plain2 = world.get(
        f"/v1/projects/{PRJ}/issues?limit=2&cursor={plain1.payload['next_cursor']}",
        token=token,
    )
    assert plain2.status == 200, plain2.payload
    assert len(plain2.payload["items"]) >= 1

    # 状态过滤与 sprint_id 组合
    combo = world.get(
        f"/v1/projects/{PRJ}/issues?sprint_id={sid}&status=open", token=token
    )
    assert combo.status == 200 and len(combo.payload["items"]) == 3


# ── 6. 权限 ─────────────────────────────────────────────────────────────────


def test_sprint_permissions_by_role(world: World):
    _seed(world)
    maint = _token(world, MAINT)
    dev = _token(world, DEV)
    reporter = _token(world, REPORTER)
    outsider = _token(world, OUTSIDER)
    _enable_sprints(world, maint)
    sprint = _new_sprint(world, maint, "S-perm")
    sid = sprint["sprint_id"]

    # reporter：可读不可写
    assert world.get(f"/v1/projects/{PRJ}/sprints", token=reporter).status == 200
    assert (
        world.get(f"/v1/projects/{PRJ}/sprints/{sid}", token=reporter).status == 200
    )
    denied = _create_sprint(world, reporter, "nope")
    code, details = _error(denied, 403)
    assert code == "forbidden_role"
    denied_start = _start(world, reporter, sid, 0)
    code, details = _error(denied_start, 403)
    assert code == "forbidden_role"
    denied_close = _close(world, reporter, sid, 0)
    code, details = _error(denied_close, 403)
    assert code == "forbidden_role"

    # developer：可 PUT / DELETE Issue 的 Sprint，不可 create / start / close
    world.add_story("story-dev", PRJ, title="dev issue", status="open")
    linked = _set_issue_sprint(world, dev, "story-dev", sid)
    assert linked.status == 200, linked.payload
    cleared = _clear_issue_sprint(world, dev, "story-dev")
    assert cleared.status == 200, cleared.payload
    for response in (
        _create_sprint(world, dev, "dev-nope"),
        _patch_sprint(world, dev, sid, 0, goal="x"),
        _start(world, dev, sid, 0),
        _close(world, dev, sid, 0),
    ):
        code, details = _error(response, 403)
        assert code == "forbidden_role"

    # 非成员 ⇒ 404（读 / 写都一样，不泄露存在性）
    assert _error(world.get(f"/v1/projects/{PRJ}/sprints", token=outsider), 404)[0] == (
        "project_not_found"
    )
    assert _error(
        _create_sprint(world, outsider, "outsider-nope"), 404
    )[0] == "project_not_found"
    world.add_story("story-x", PRJ)
    assert _error(_set_issue_sprint(world, outsider, "story-x", sid), 404)[0] == (
        "project_not_found"
    )

    # 不存在的项目 ⇒ 404
    missing = _call(world, "GET", "/v1/projects/prj-missing/sprints", token=maint)
    assert _error(missing, 404)[0] == "project_not_found"


def test_sprint_manage_is_not_a_default_grant():
    """`sprint:manage` 与 `version:manage` 同纪律：列入 SELF_SCOPES，但不在默认授予里。"""
    assert "sprint:manage" in ownership.SELF_SCOPES
    assert "sprint:manage" not in ownership.DEFAULT_SELF_GRANTS


# ── 7. 项目开关 ─────────────────────────────────────────────────────────────


def test_project_switch_defaults_off_and_blocks_writes(world: World):
    _seed(world)
    token = _token(world, MAINT)
    world.add_story("story-1", PRJ)

    # 默认 off：写命令 403 sprint_disabled
    blocked = _create_sprint(world, token, "S-off")
    code, details = _error(blocked, 403)
    assert code == "sprint_disabled"

    # 读面照常：空页 + 0
    listed = world.get(f"/v1/projects/{PRJ}/sprints", token=token)
    assert listed.status == 200, listed.payload
    assert listed.payload == {"items": [], "unassigned_count": 1}

    # 未启用项目的 Issue 列表 / 详情行为不变：sprint_id 过滤恒空页（不 400 / 404）
    filtered = world.get(
        "/v1/projects/prj-spr/issues?sprint_id=spr-whatever01", token=token
    )
    assert filtered.status == 200, filtered.payload
    assert filtered.payload["items"] == []
    detail = world.get("/v1/issues/story-1", token=token)
    assert detail.status == 200
    assert detail.payload["sprint_id"] == ""
    assert detail.payload["sprint"] is None

    # 非成员先撞 404 而不是暴露开关（先判成员与角色，再判开关）
    outsider = _token(world, OUTSIDER)
    response = _create_sprint(world, outsider, "probe")
    assert _error(response, 404)[0] == "project_not_found"


def test_project_switch_toggle_preserves_data(world: World):
    _seed(world)
    token = _token(world, MAINT)
    _enable_sprints(world, token)
    sprint = _new_sprint(world, token, "S-toggle")
    sid = sprint["sprint_id"]
    assert _start(world, token, sid, 0).status == 200
    world.add_story("story-1", PRJ, status="done")
    assert _set_issue_sprint(world, token, "story-1", sid).status == 200

    # 关闭开关：写命令 403；读面照常（不藏数据）
    response = _call(
        world,
        "PATCH",
        f"/v1/projects/{PRJ}/task-settings",
        token=token,
        body={"sprint_mode": "off"},
    )
    assert response.status == 200, response.payload
    assert response.payload["sprint_mode"] == "off"
    assert response.payload["changed"] is True

    code, details = _error(_patch_sprint(world, token, sid, 1, goal="x"), 403)
    assert code == "sprint_disabled"
    code, details = _error(_set_issue_sprint(world, token, "story-1", sid), 403)
    assert code == "sprint_disabled"
    code, details = _error(_clear_issue_sprint(world, token, "story-1"), 403)
    assert code == "sprint_disabled"

    listed = world.get(f"/v1/projects/{PRJ}/sprints", token=token)
    assert listed.status == 200 and len(listed.payload["items"]) == 1
    detail = world.get(f"/v1/projects/{PRJ}/sprints/{sid}", token=token)
    assert detail.status == 200 and detail.payload["state"] == "active"
    issue_detail = world.get("/v1/issues/story-1", token=token)
    assert issue_detail.payload["sprint_id"] == sid

    # 数据原样保留：active 仍是 active、成员关系仍是有效
    row = world._conn.execute(
        "SELECT state FROM project_sprints WHERE sprint_id = ?", (sid,)
    ).fetchone()
    assert row["state"] == "active"
    links = world._conn.execute(
        "SELECT count(*) AS n FROM issue_sprints WHERE sprint_id = ? AND removed_at_ms IS NULL",
        (sid,),
    ).fetchone()["n"]
    assert links == 1

    # 重新 on 后原样继续使用（已 active 幂等 / 可继续关）
    again = _call(
        world,
        "PATCH",
        f"/v1/projects/{PRJ}/task-settings",
        token=token,
        body={"sprint_mode": "on"},
    )
    assert again.status == 200 and again.payload["sprint_mode"] == "on"
    assert _close(world, token, sid, 1).status == 200


def test_task_settings_sprint_mode_events_and_noop(world: World):
    _seed(world)
    token = _token(world, MAINT)

    # 同值（默认已是 off）⇒ changed=false 且不写事件
    noop = _call(
        world,
        "PATCH",
        f"/v1/projects/{PRJ}/task-settings",
        token=token,
        body={"sprint_mode": "off"},
    )
    assert noop.status == 200, noop.payload
    assert noop.payload["changed"] is False
    assert _events(world, "project.task_settings_changed") == []

    # 变更 ⇒ 写事件，payload 带 from / to（含 sprint_mode）
    changed = _call(
        world,
        "PATCH",
        f"/v1/projects/{PRJ}/task-settings",
        token=token,
        body={"sprint_mode": "on"},
    )
    assert changed.status == 200, changed.payload
    events = _events(world, "project.task_settings_changed")
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["from"] == {"sprint_mode": "off"}
    assert payload["to"] == {"sprint_mode": "on"}

    # 非法取值 ⇒ 400 invalid_argument
    bad = _call(
        world,
        "PATCH",
        f"/v1/projects/{PRJ}/task-settings",
        token=token,
        body={"sprint_mode": "maybe"},
    )
    code, details = _error(bad)
    assert code == "invalid_argument"
    assert details["reason"] == "invalid_task_settings"

    # 权限：developer 不可改开关（project:update = maintainer）
    dev = _token(world, DEV)
    denied = _call(
        world,
        "PATCH",
        f"/v1/projects/{PRJ}/task-settings",
        token=dev,
        body={"sprint_mode": "off"},
    )
    code, details = _error(denied, 403)
    assert code == "forbidden_role"


# ── 8. 计数 / 进度 / unassigned_count ──────────────────────────────────────


def test_sprint_counts_progress_and_unassigned(world: World):
    _seed(world)
    token = _token(world, MAINT)
    _enable_sprints(world, token)
    sprint = _new_sprint(world, token, "S-count")
    sid = sprint["sprint_id"]
    statuses = (
        ("story-open", "open"),
        ("story-wip", "in_progress"),
        ("story-res", "resolved"),
        ("story-done", "done"),
    )
    for issue_id, status in statuses:
        world.add_story(issue_id, PRJ, title=issue_id, status=status)
        assert _set_issue_sprint(world, token, issue_id, sid).status == 200
    # 归档成员：先以 open 关联，再归档（归档后不能新关联，但历史保留、单列计数）
    world.add_story("story-arch", PRJ, title="archived", status="open")
    assert _set_issue_sprint(world, token, "story-arch", sid).status == 200
    world._conn.execute("UPDATE issues SET status = 'archived' WHERE id = 'story-arch'")
    world._conn.commit()
    # 没有 Sprint 的 Issue（backlog 桶：open + done 都算；archived 不算）
    world.add_story("story-free-open", PRJ, title="free", status="open")
    world.add_story("story-free-done", PRJ, title="free done", status="done")
    world.add_story("story-free-arch", PRJ, title="free arch", status="archived")

    detail = world.get(f"/v1/projects/{PRJ}/sprints/{sid}", token=token)
    assert detail.status == 200, detail.payload
    counts = detail.payload["counts"]
    assert counts["open"] == 1
    assert counts["in_progress"] == 1
    assert counts["resolved"] == 1
    assert counts["done"] == 1
    assert counts["archived"] == 1
    # 归档不进分母；resolved 不算 done
    assert detail.payload["progress"] == {"done": 1, "total": 4, "percent": 25}

    listed = world.get(f"/v1/projects/{PRJ}/sprints", token=token)
    assert listed.payload["unassigned_count"] == 2
    assert listed.payload["items"][0]["progress"] == detail.payload["progress"]


# ── 9. 事件 / automation 目录 ──────────────────────────────────────────────


def test_sprint_events_payloads(world: World):
    _seed(world)
    token = _token(world, MAINT)
    _enable_sprints(world, token)
    sprint = _new_sprint(
        world,
        token,
        "S-events",
        goal="目标",
        starts_at_ms=1000,
        ends_at_ms=2000,
    )
    sid = sprint["sprint_id"]

    created = _events(world, "sprint.created", sid)
    assert len(created) == 1
    assert created[0]["resource_type"] == "sprint"
    payload = created[0]["payload"]
    assert payload["name"] == "S-events"
    assert payload["state"] == "planned"
    assert payload["starts_at_ms"] == 1000
    assert payload["ends_at_ms"] == 2000
    assert payload["goal"] == "目标"

    patched = _patch_sprint(world, token, sid, 0, goal="新目标", name="S-events2")
    assert patched.status == 200, patched.payload
    updated = _events(world, "sprint.updated", sid)
    assert len(updated) == 1
    assert updated[0]["resource_type"] == "sprint"
    assert set(updated[0]["payload"]["fields"]) == {"goal", "name"}

    # 同值 PATCH 不再写事件
    assert _patch_sprint(world, token, sid, 1, goal="新目标").status == 200
    assert len(_events(world, "sprint.updated", sid)) == 1

    started = _start(world, token, sid, 1)
    assert started.status == 200, started.payload
    started_events = _events(world, "sprint.started", sid)
    assert len(started_events) == 1
    assert started_events[0]["payload"] == {"from": "planned", "to": "active"}

    world.add_story("story-1", PRJ, status="open")
    assert _set_issue_sprint(world, token, "story-1", sid).status == 200
    changed = _events(world, "issue.sprint_changed", "story-1")
    assert len(changed) == 1
    assert changed[0]["resource_type"] == "issue"
    assert changed[0]["payload"]["from"] == ""
    assert changed[0]["payload"]["to"] == sid

    # 同一 Sprint 幂等 ⇒ 不再写事件
    assert _set_issue_sprint(world, token, "story-1", sid).status == 200
    assert len(_events(world, "issue.sprint_changed", "story-1")) == 1

    # 清空 ⇒ from=sid / to=""
    assert _clear_issue_sprint(world, token, "story-1").status == 200
    changed = _events(world, "issue.sprint_changed", "story-1")
    assert len(changed) == 2
    assert changed[1]["payload"]["from"] == sid
    assert changed[1]["payload"]["to"] == ""

    # 关闭（无未完成成员，force=false）
    closed = _close(world, token, sid, 2)
    assert closed.status == 200, closed.payload


def test_sprint_events_in_automation_catalog():
    """§8.6：五条事件进 automation trigger 目录；payload_fields 与事件一致。"""
    catalog = {entry.action: entry for entry in automation_events.EVENT_TYPES}
    for action in (
        "sprint.created",
        "sprint.updated",
        "sprint.started",
        "sprint.closed",
        "issue.sprint_changed",
    ):
        assert action in catalog, action

    assert catalog["sprint.created"].resource_type == "sprint"
    assert {f.name for f in catalog["sprint.created"].payload_fields} == {
        "name",
        "state",
        "starts_at_ms",
        "ends_at_ms",
        "goal",
    }
    assert catalog["sprint.updated"].resource_type == "sprint"
    assert {f.name for f in catalog["sprint.updated"].payload_fields} == {"fields"}
    assert catalog["sprint.started"].resource_type == "sprint"
    assert {f.name for f in catalog["sprint.started"].payload_fields} == {"from", "to"}
    assert catalog["sprint.closed"].resource_type == "sprint"
    assert {f.name for f in catalog["sprint.closed"].payload_fields} == {
        "from",
        "to",
        "open_issue_count",
        "forced",
        "reason",
    }
    assert catalog["issue.sprint_changed"].resource_type == "issue"
    fields = {f.name: f for f in catalog["issue.sprint_changed"].payload_fields}
    assert set(fields) == {"from", "to"}
    assert fields["to"].required is True
    assert catalog["sprint.created"].schema_version == automation_events.SCHEMA_VERSION
