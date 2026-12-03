"""``POST /v1/issues/{issueId}/assign`` 的 HTTP 契约测试。

命令层的行为由 ``tests/test_assign_issue.py`` 覆盖；这里只钉**接线**：

1. 路由真的接到 handler（不是 501 / 404）
2. maintainer 200，响应体是契约 schema ``IssueAssignment``
3. developer 403 ``forbidden_role``，一个字节都不写
4. 缺 ``assignee_uid`` 字段 ⇒ 400（空串是撤销，缺字段是非法）

真源：``docs/contracts/api-v1.yaml`` 的 ``/v1/issues/{issueId}/assign``。
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from _api_world import World

PRJ = "prj-1"
STORY = "story-1"
MAINT = "uid-maint"
DEV = "uid-dev"


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _seed(world: World) -> None:
    world.add_project(PRJ)
    world.add_story(STORY, PRJ)
    world.add_account(MAINT)
    world.add_account(DEV)
    world.add_member(MAINT, "maintainer", project_id=PRJ)
    world.add_member(DEV, "developer", project_id=PRJ)


def _post(
    world: World, path: str, body: dict[str, Any] | None, *, token: str | None = None
):
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
    return world.app.handle("POST", path, headers, payload)


def _row(world: World) -> dict[str, Any]:
    return dict(
        world.writer().execute(
            "SELECT assignee, assigner_uid, assigned_at_ms, revision FROM issues WHERE id = ?",
            (STORY,),
        ).fetchone()
    )


def test_maintainer_assigns_via_http(world):
    _seed(world)
    before = _row(world)
    response = _post(
        world,
        f"/v1/issues/{STORY}/assign",
        {"assignee_uid": DEV, "reason": "归这只羊"},
        token=world.mint(MAINT),
    )
    assert response.status == 200, response.payload
    body = response.payload
    assert set(body) == {"issue_id", "assignee", "previous_assignee", "revision", "changed"}
    assert body["assignee"] == DEV
    assert body["changed"] is True
    assert _row(world)["assignee"] == DEV
    assert _row(world)["revision"] == before["revision"] + 1


def test_developer_is_forbidden(world):
    _seed(world)
    response = _post(
        world,
        f"/v1/issues/{STORY}/assign",
        {"assignee_uid": DEV},
        token=world.mint(DEV),
    )
    assert response.status == 403, response.payload
    assert _row(world)["assignee"] == ""


def test_missing_field_is_400_not_unassign(world):
    """空串 = 撤销；**缺字段** = 400。两者不能混。"""
    _seed(world)
    response = _post(world, f"/v1/issues/{STORY}/assign", {}, token=world.mint(MAINT))
    assert response.status == 400, response.payload


def test_unassign_via_http(world):
    _seed(world)
    token = world.mint(MAINT)
    assert _post(world, f"/v1/issues/{STORY}/assign", {"assignee_uid": DEV}, token=token).status == 200
    response = _post(world, f"/v1/issues/{STORY}/assign", {"assignee_uid": ""}, token=token)
    assert response.status == 200, response.payload
    assert response.payload["assignee"] == ""
    assert response.payload["previous_assignee"] == DEV
    assert _row(world)["assignee"] == ""
