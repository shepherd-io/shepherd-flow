"""项目删除：只有空项目能删，软删 Issue 会随项目一起清理。

覆盖 owner 权限、非空守卫、删除后的关联数据清理、软删 Issue 清理和审计事件。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import _flow_foundation_db as fx  # noqa: F401  (保持与其它 API 测试同一引导)
import pytest
from _api_world import World

PRJ = "prj-1"
OWNER = "human-owner"
DEVELOPER = "uid-dev"


@pytest.fixture()
def world(tmp_path):
    w = World(tmp_path)
    try:
        w.add_project(PRJ, name="cleanup-test", project_key="STAR")
        w.add_member(OWNER, "owner", project_id=PRJ)
        w.add_member(DEVELOPER, "developer", project_id=PRJ)
        w.add_story("story-1", PRJ)
        w.add_story("story-2", PRJ)
        w._conn.execute(
            "INSERT INTO project_versions (version_id, project_id, name, created_at_ms,"
            " updated_at_ms) VALUES ('ver-1', ?, 'v1', 1700000000000, 1700000000000)",
            (PRJ,),
        )
        w._conn.execute(
            "INSERT INTO project_paths (project_id, name, path) VALUES (?, 'repo', 'repo')",
            (PRJ,),
        )
        w._conn.execute(
            "INSERT INTO project_issue_seq (project_id, next_value) VALUES (?, 3)", (PRJ,)
        )
        w._conn.execute(
            "INSERT INTO gate_policy (project_id, enforce, updated_at_ms, updated_by)"
            " VALUES (?, 0, 1700000000000, 'test')",
            (PRJ,),
        )
        w._conn.commit()
        yield w
    finally:
        w.close()


def _token(world: World, uid: str) -> str:
    token = world.mint(uid, label=uid)
    world.add_account(uid, kind="human")
    return token


def _call(
    world: World,
    method: str,
    path: str,
    *,
    token: str,
    body: dict[str, Any] | None = None,
):
    headers = {"Authorization": f"Bearer {token}"}
    payload = b""
    if body is not None:
        headers["Content-Type"] = "application/json"
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    return world.app.handle(method, path, headers, payload)


def _count(world: World, table: str, project_id: str = PRJ) -> int:
    conn = sqlite3.connect(world.db_path)
    try:
        column = "id" if table == "projects" else "project_id"
        return int(
            conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {column} = ?", (project_id,))
            .fetchone()[0]
        )
    finally:
        conn.close()


def test_non_empty_project_is_rejected(world: World):
    response = _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ}",
        token=_token(world, OWNER),
        body={"reason": "测试清理"},
    )

    assert response.status == 409, response.payload
    payload = response.payload or {}
    assert payload["code"] == "project_not_empty"
    assert payload["details"]["issue_count"] == 2
    assert _count(world, "projects") == 1
    assert _count(world, "issues") == 2


def test_owner_deletes_empty_project_and_cleans_relations(world: World):
    token = _token(world, OWNER)
    batch = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/issues/batch-delete",
        token=token,
        body={"all": True, "expected_count": 2, "reason": "先清 Issue"},
    )
    assert batch.status == 200, batch.payload

    response = _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ}",
        token=token,
        body={"reason": "重建项目"},
    )

    assert response.status == 200, response.payload
    payload = response.payload or {}
    assert payload["deleted"] is True
    assert payload["deleted_issue_count"] == 0
    assert payload["deleted_version_count"] == 1
    assert payload["deleted_member_count"] == 2
    assert payload["remaining_issue_count"] == 0
    for table in (
        "projects",
        "issues",
        "project_versions",
        "project_members",
        "project_paths",
        "project_issue_seq",
        "gate_policy",
    ):
        assert _count(world, table) == 0, table

    conn = sqlite3.connect(world.db_path)
    try:
        event = conn.execute(
            "SELECT payload_json FROM domain_events WHERE action = 'project.deleted'"
        ).fetchone()
    finally:
        conn.close()
    assert event is not None
    assert json.loads(event[0])["reason"] == "重建项目"


def test_soft_deleted_issues_are_purged_with_project(world: World):
    conn = sqlite3.connect(world.db_path)
    try:
        conn.execute(
            "UPDATE issues SET deleted_at_ms = 1700000001000, status = 'deleted'"
            " WHERE project_id = ?",
            (PRJ,),
        )
        conn.commit()
    finally:
        conn.close()

    response = _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ}",
        token=_token(world, OWNER),
        body={"reason": "清理已软删 Issue"},
    )

    assert response.status == 200, response.payload
    assert (response.payload or {})["deleted_issue_count"] == 2
    assert _count(world, "issues") == 0
    assert _count(world, "projects") == 0


def test_delete_project_clears_custom_field_values_and_selection(world: World):
    """删项目：清 issue 的 ``field_values`` + 项目字段选择；全局定义 / 事件 / identity 值保留.

    0.7.1 · #260 M1（迁移 068）。``field_defs`` 是全局词表 → 不删；``field_events`` 是
    append-only 审计（触发器拒 DELETE）→ 保留；``identity`` 值不随项目删。
    """
    conn = sqlite3.connect(world.db_path)
    try:
        # 两张已软删 Issue 所属项目才能删（与 test_soft_deleted_issues_are_purged_with_project 同法）
        conn.execute(
            "UPDATE issues SET deleted_at_ms = 1700000001000, status = 'deleted'"
            " WHERE project_id = ?",
            (PRJ,),
        )
        conn.execute(
            "INSERT INTO field_defs (field_id, key, label, value_type) SELECT"
            " 'fld_00000000000000aa', 'story_points', 'story_points', 'integer'"
            " WHERE NOT EXISTS (SELECT 1 FROM field_defs WHERE field_id = 'fld_00000000000000aa')"
        )
        conn.execute(
            "INSERT INTO field_values (field_id, entity_type, entity_id, value_json, value_num)"
            " VALUES ('fld_00000000000000aa', 'issue', 'story-1', '3', 3)"
        )
        conn.execute(
            "INSERT INTO field_values (field_id, entity_type, entity_id, value_json, value_text)"
            " VALUES ('fld_00000000000000aa', 'identity', 'uid-1', '\"abc\"', 'abc')"
        )
        conn.execute(
            "INSERT INTO project_field_selections (project_id, updated_by)"
            " VALUES (?, 'test')",
            (PRJ,),
        )
        conn.execute(
            "INSERT INTO project_field_selection_items (project_id, field_id)"
            " VALUES (?, 'fld_00000000000000aa')",
            (PRJ,),
        )
        conn.execute(
            "INSERT INTO field_events (field_id, entity_type, entity_id, action)"
            " VALUES ('fld_00000000000000aa', 'issue', 'story-1', 'set')"
        )
        conn.commit()
    finally:
        conn.close()

    response = _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ}",
        token=_token(world, OWNER),
        body={"reason": "清理自定义字段数据"},
    )
    assert response.status == 200, response.payload

    conn = sqlite3.connect(world.db_path)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM field_values WHERE entity_type IN ('issue', 'task')"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM field_values WHERE entity_type = 'identity'"
        ).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM project_field_selections").fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM project_field_selection_items"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM field_defs WHERE field_id = 'fld_00000000000000aa'"
        ).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM field_events").fetchone()[0] == 1
    finally:
        conn.close()


def test_developer_cannot_delete_project(world: World):
    response = _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ}",
        token=_token(world, DEVELOPER),
        body={"reason": "越权"},
    )

    assert response.status == 403, response.payload
    assert (response.payload or {})["code"] == "forbidden_role"
    assert _count(world, "projects") == 1


def test_reason_is_required(world: World):
    response = _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ}",
        token=_token(world, OWNER),
        body={},
    )

    assert response.status == 400, response.payload
    assert (response.payload or {})["code"] == "invalid_argument"
