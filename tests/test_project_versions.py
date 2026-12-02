"""项目版本（target version）· API 行为测试。

覆盖：
1. 建版本 → 设目标 → 读 Issue / 列表过滤 → 清空；
2. 当前版本唯一、启动 / 归档守卫；
3. 权限（maintainer 写入，developer 只读 / 不可建版本）；
4. 跨项目目标版本拒绝；
5. 换目标版本保留关系历史。
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from _api_world import World


@pytest.fixture()
def world(tmp_path):
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _call(
    world: World,
    method: str,
    target: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
):
    merged = dict(headers or {})
    if token is not None:
        merged["Authorization"] = f"Bearer {token}"
    payload = b""
    if body is not None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        merged["Content-Type"] = "application/json"
    return world.app.handle(method, target, merged, payload)


def _seed(world: World) -> None:
    world.add_project("prj-1")
    world.add_member("uid-maint", "maintainer", project_id="prj-1")
    world.add_member("uid-dev", "developer", project_id="prj-1")
    world.add_member("uid-reporter", "reporter", project_id="prj-1")


def _mint(world: World, uid: str) -> str:
    return world.mint(uid)


def _create_version(
    world: World, token: str, name: str = "v1.0", **extra: Any
) -> dict[str, Any]:
    response = _call(
        world,
        "POST",
        "/v1/projects/prj-1/versions",
        token=token,
        body={"name": name, **extra},
    )
    assert response.status == 201, response.payload
    return response.payload["version"]


def test_version_target_progress_and_issue_projection(world: World):
    _seed(world)
    token = _mint(world, "uid-maint")
    world.add_story("story-1", "prj-1", title="待做", status="open")
    world.add_story("story-2", "prj-1", title="已做", status="done")

    version = _create_version(
        world,
        token,
        "2026.12",
        semantic_version="2026.12.0",
        starts_at_ms=1_764_600_000_000,
        ends_at_ms=1_767_192_000_000,
    )
    version_id = version["version_id"]
    assert version["state"] == "planned"
    assert version["counts"]["open"] == 0
    assert version["progress"] == {"done": 0, "total": 0, "percent": 0}

    for issue_id in ("story-1", "story-2"):
        response = _call(
            world,
            "PUT",
            f"/v1/issues/{issue_id}/target-version",
            token=token,
            body={"version_id": version_id},
        )
        assert response.status == 200, response.payload
    assert response.payload["target_version"]["name"] == "2026.12"

    detail = world.get("/v1/issues/story-1", token=token)
    assert detail.status == 200, detail.payload
    assert detail.payload["target_version_id"] == version_id
    assert detail.payload["target_version"]["state"] == "planned"

    listed = world.get("/v1/projects/prj-1/versions", token=token)
    assert listed.status == 200, listed.payload
    item = listed.payload["items"][0]
    assert item["counts"]["open"] == 1
    assert item["counts"]["done"] == 1
    assert item["progress"] == {"done": 1, "total": 2, "percent": 50}
    assert listed.payload["unassigned_count"] == 0

    filtered = world.get(
        f"/v1/projects/prj-1/issues?target_version_id={version_id}", token=token
    )
    assert filtered.status == 200, filtered.payload
    assert {item["issue_id"] for item in filtered.payload["items"]} == {
        "story-1",
        "story-2",
    }

    cleared = _call(
        world,
        "DELETE",
        "/v1/issues/story-1/target-version",
        token=token,
    )
    assert cleared.status == 200, cleared.payload
    assert cleared.payload["target_version"] is None
    assert cleared.payload["changed"] is True

    after = world.get("/v1/issues/story-1", token=token)
    assert after.payload["target_version"] is None
    listed = world.get("/v1/projects/prj-1/versions", token=token)
    assert listed.payload["unassigned_count"] == 1
    assert listed.payload["items"][0]["counts"]["open"] == 0


def test_one_current_and_archive_guards(world: World):
    _seed(world)
    token = _mint(world, "uid-maint")
    world.add_story("story-1", "prj-1", status="in_progress")
    first = _create_version(world, token, "v1")
    second = _create_version(world, token, "v2")

    started = _call(
        world,
        "POST",
        f"/v1/projects/prj-1/versions/{first['version_id']}/start",
        token=token,
    )
    assert started.status == 200, started.payload
    assert started.payload["version"]["state"] == "current"

    conflict = _call(
        world,
        "POST",
        f"/v1/projects/prj-1/versions/{second['version_id']}/start",
        token=token,
    )
    assert conflict.status == 409, conflict.payload
    assert conflict.payload["code"] == "version_state_conflict"
    assert conflict.payload["details"]["current_version_id"] == first["version_id"]

    _call(
        world,
        "PUT",
        "/v1/issues/story-1/target-version",
        token=token,
        body={"version_id": first["version_id"]},
    )
    blocked = _call(
        world,
        "POST",
        f"/v1/projects/prj-1/versions/{first['version_id']}/archive",
        token=token,
    )
    assert blocked.status == 409, blocked.payload
    assert blocked.payload["code"] == "version_has_open_issues"
    assert blocked.payload["details"]["open_issue_count"] == 1

    no_reason = _call(
        world,
        "POST",
        f"/v1/projects/prj-1/versions/{first['version_id']}/archive",
        token=token,
        body={"force": True},
    )
    assert no_reason.status == 400, no_reason.payload

    archived = _call(
        world,
        "POST",
        f"/v1/projects/prj-1/versions/{first['version_id']}/archive",
        token=token,
        body={"force": True, "reason": "release moved"},
    )
    assert archived.status == 200, archived.payload
    assert archived.payload["version"]["state"] == "archived"
    assert archived.payload["version"]["archive_reason"] == "release moved"

    # 归档后目标版本不再可写；但历史 Issue 仍能读出它
    rejected = _call(
        world,
        "PUT",
        "/v1/issues/story-1/target-version",
        token=token,
        body={"version_id": first["version_id"]},
    )
    assert rejected.status == 409, rejected.payload
    assert rejected.payload["code"] == "version_archived"

    started_second = _call(
        world,
        "POST",
        f"/v1/projects/prj-1/versions/{second['version_id']}/start",
        token=token,
    )
    assert started_second.status == 200, started_second.payload
    assert started_second.payload["version"]["state"] == "current"


def test_version_permissions_and_cross_project_target(world: World):
    _seed(world)
    world.add_project("prj-2")
    world.add_member("uid-maint", "maintainer", project_id="prj-2")
    world.add_story("story-1", "prj-1", status="open")

    dev_token = _mint(world, "uid-dev")
    maintainer_token = _mint(world, "uid-maint")

    forbidden = _call(
        world,
        "POST",
        "/v1/projects/prj-1/versions",
        token=dev_token,
        body={"name": "v-dev"},
    )
    assert forbidden.status == 403, forbidden.payload
    assert forbidden.payload["code"] == "forbidden_role"

    other = _create_version(world, maintainer_token, "other-project-version")
    # 在 prj-2 建一个同名（不同项目允许同名）
    other_prj = _call(
        world,
        "POST",
        "/v1/projects/prj-2/versions",
        token=maintainer_token,
        body={"name": "v2"},
    )
    assert other_prj.status == 201, other_prj.payload
    foreign_id = other_prj.payload["version"]["version_id"]

    cross = _call(
        world,
        "PUT",
        "/v1/issues/story-1/target-version",
        token=maintainer_token,
        body={"version_id": foreign_id},
    )
    assert cross.status == 404, cross.payload
    assert cross.payload["code"] == "version_not_found"

    assert other["project_id"] == "prj-1"


def test_target_version_change_keeps_history(world: World):
    _seed(world)
    token = _mint(world, "uid-maint")
    world.add_story("story-1", "prj-1", status="open")
    v1 = _create_version(world, token, "v1")
    v2 = _create_version(world, token, "v2")

    for version_id in (v1["version_id"], v2["version_id"]):
        response = _call(
            world,
            "PUT",
            "/v1/issues/story-1/target-version",
            token=token,
            body={"version_id": version_id},
        )
        assert response.status == 200, response.payload

    rows = world._conn.execute(
        "SELECT version_id, removed_at_ms FROM issue_versions"
        " WHERE issue_id = 'story-1' ORDER BY id"
    ).fetchall()
    assert [row["version_id"] for row in rows] == [v1["version_id"], v2["version_id"]]
    assert rows[0]["removed_at_ms"] is not None
    assert rows[1]["removed_at_ms"] is None

    detail = world.get("/v1/issues/story-1", token=token)
    assert detail.payload["target_version_id"] == v2["version_id"]


def test_version_validation_state_filter_and_revision_conflict(world: World):
    _seed(world)
    token = _mint(world, "uid-maint")
    reporter_token = _mint(world, "uid-reporter")

    invalid_window = _call(
        world,
        "POST",
        "/v1/projects/prj-1/versions",
        token=token,
        body={
            "name": "bad-window",
            "starts_at_ms": 2_000,
            "ends_at_ms": 1_000,
        },
    )
    assert invalid_window.status == 400, invalid_window.payload
    assert invalid_window.payload["details"]["reason"] == "invalid_version_window"

    version = _create_version(world, token, "v1")
    duplicate = _call(
        world,
        "POST",
        "/v1/projects/prj-1/versions",
        token=token,
        body={"name": "v1"},
    )
    assert duplicate.status == 400, duplicate.payload
    assert duplicate.payload["details"]["reason"] == "duplicate_version_name"

    stale = _call(
        world,
        "PATCH",
        f"/v1/projects/prj-1/versions/{version['version_id']}",
        token=token,
        body={"description": "new"},
        headers={"If-Match": '"rev=99"'},
    )
    assert stale.status == 409, stale.payload
    assert stale.payload["code"] == "version_conflict"

    updated = _call(
        world,
        "PATCH",
        f"/v1/projects/prj-1/versions/{version['version_id']}",
        token=token,
        body={"description": "new"},
        headers={"If-Match": '"rev=0"'},
    )
    assert updated.status == 200, updated.payload
    assert updated.payload["version"]["revision"] == 1

    planned = world.get("/v1/projects/prj-1/versions?state=planned", token=reporter_token)
    assert planned.status == 200, planned.payload
    assert [item["version_id"] for item in planned.payload["items"]] == [
        version["version_id"]
    ]

    bad_state = world.get("/v1/projects/prj-1/versions?state=released", token=token)
    assert bad_state.status == 400, bad_state.payload
    assert bad_state.payload["code"] == "invalid_argument"
