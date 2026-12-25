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


# ── 064 · #269 · 版本发布守卫（POST .../release） ──────────────────────────────


def _set_target(world: World, token: str, issue_id: str, version_id: str) -> None:
    response = _call(
        world,
        "PUT",
        f"/v1/issues/{issue_id}/target-version",
        token=token,
        body={"version_id": version_id},
    )
    assert response.status == 200, response.payload


def _release_events(world: World) -> list[dict[str, Any]]:
    rows = world._conn.execute(
        "SELECT actor_uid, payload_json, before_rev, after_rev FROM domain_events"
        " WHERE action = 'version.released' ORDER BY id"
    ).fetchall()
    return [
        {
            "actor_uid": str(row["actor_uid"]),
            "payload": json.loads(row["payload_json"] or "{}"),
            "before_rev": row["before_rev"],
            "after_rev": row["after_rev"],
        }
        for row in rows
    ]


def test_release_guard_pass_records_metadata_snapshot_and_event(world: World):
    _seed(world)
    token = _mint(world, "uid-maint")
    world.add_story("story-1", "prj-1", title="做完的需求", status="done")
    version = _create_version(world, token, "v1.0")
    version_id = version["version_id"]
    _set_target(world, token, "story-1", version_id)

    response = _call(
        world,
        "POST",
        f"/v1/projects/prj-1/versions/{version_id}/release",
        token=token,
    )
    assert response.status == 200, response.payload
    assert response.payload["changed"] is True
    released = response.payload["version"]
    assert released["released_at_ms"] is not None
    assert released["released_by"] == "uid-maint"
    assert released["release_forced_by"] == ""
    assert released["release_reason"] == ""
    # 发布不改状态：planned 仍是 planned
    assert released["state"] == version["state"] == "planned"
    assert released["revision"] == version["revision"] + 1
    # 读面持久化
    fetched = world.get(f"/v1/projects/prj-1/versions/{version_id}", token=token)
    assert fetched.status == 200, fetched.payload
    assert fetched.payload["released_by"] == "uid-maint"
    assert fetched.payload["released_at_ms"] == released["released_at_ms"]

    # 快照落库（目标 Issue 摘要）
    row = world._conn.execute(
        "SELECT release_snapshot_json FROM project_versions WHERE version_id = ?",
        (version_id,),
    ).fetchone()
    snapshot = json.loads(row["release_snapshot_json"])
    assert snapshot["version_id"] == version_id
    assert [item["issue_id"] for item in snapshot["issues"]] == ["story-1"]
    assert snapshot["issues"][0]["status"] == "done"
    assert snapshot["issues"][0]["title"] == "做完的需求"
    assert snapshot["progress"] == {"done": 1, "total": 1, "percent": 100}
    assert snapshot["blockers"] == []

    events = _release_events(world)
    assert len(events) == 1
    payload = events[0]["payload"]
    assert events[0]["actor_uid"] == "uid-maint"
    assert payload["released_by"] == "uid-maint"
    assert payload["forced"] is False
    assert payload["blocker_codes"] == []
    assert payload["target_issues"][0]["issue_id"] == "story-1"
    assert payload["progress"] == {"done": 1, "total": 1, "percent": 100}
    assert events[0]["after_rev"] == released["revision"]

    # 重复 release（无幂等键）⇒ 200 changed=False，保留首次时间与操作者
    again = _call(
        world,
        "POST",
        f"/v1/projects/prj-1/versions/{version_id}/release",
        token=token,
    )
    assert again.status == 200, again.payload
    assert again.payload["changed"] is False
    assert again.payload["version"]["released_at_ms"] == released["released_at_ms"]
    assert again.payload["version"]["released_by"] == "uid-maint"
    assert again.payload["version"]["revision"] == released["revision"]
    assert len(_release_events(world)) == 1


def test_release_guard_blocks_open_issue_and_force_requires_reason(world: World):
    _seed(world)
    token = _mint(world, "uid-maint")
    world.add_story("story-1", "prj-1", status="in_progress")
    version = _create_version(world, token, "v1.0")
    version_id = version["version_id"]
    _set_target(world, token, "story-1", version_id)

    blocked = _call(
        world,
        "POST",
        f"/v1/projects/prj-1/versions/{version_id}/release",
        token=token,
    )
    assert blocked.status == 409, blocked.payload
    assert blocked.payload["code"] == "version_release_blocked"
    details = blocked.payload["details"]
    assert details["blocker_codes"] == ["target_issue_not_done"]
    assert details["blockers"][0]["refs"] == ["story-1"]
    assert "in_progress" in details["blockers"][0]["items"][0]

    # 被拒后：未写发布事实 / 未写事件
    row = world._conn.execute(
        "SELECT released_at_ms, released_by, revision FROM project_versions"
        " WHERE version_id = ?",
        (version_id,),
    ).fetchone()
    assert row["released_at_ms"] is None
    assert row["released_by"] == ""
    assert row["revision"] == version["revision"]
    assert _release_events(world) == []

    # force 但无 reason ⇒ 400
    no_reason = _call(
        world,
        "POST",
        f"/v1/projects/prj-1/versions/{version_id}/release",
        token=token,
        body={"force": True},
    )
    assert no_reason.status == 400, no_reason.payload
    assert no_reason.payload["details"]["reason"] == "release_reason_required"

    # 带 reason 的 force ⇒ 200，记录 forced_by / reason，状态不变
    forced = _call(
        world,
        "POST",
        f"/v1/projects/prj-1/versions/{version_id}/release",
        token=token,
        body={"force": True, "reason": "紧急修复已确认"},
    )
    assert forced.status == 200, forced.payload
    assert forced.payload["changed"] is True
    released = forced.payload["version"]
    assert released["released_by"] == "uid-maint"
    assert released["release_forced_by"] == "uid-maint"
    assert released["release_reason"] == "紧急修复已确认"
    assert released["state"] == "planned"

    events = _release_events(world)
    assert len(events) == 1
    assert events[0]["payload"]["forced"] is True
    assert events[0]["payload"]["forced_by"] == "uid-maint"
    assert events[0]["payload"]["reason"] == "紧急修复已确认"
    assert events[0]["payload"]["blocker_codes"] == ["target_issue_not_done"]


def test_release_guard_blocks_on_unresolved_completion_gate(world: World):
    _seed(world)
    token = _mint(world, "uid-maint")
    # Issue 本身 done，但还有未完成阶段 ⇒ 完成门禁未过
    world.add_story("story-1", "prj-1", status="done")
    world.add_phase("phase-1", "story-1", status="open")
    world._conn.execute(
        "INSERT OR REPLACE INTO gate_policy (project_id, enforce, updated_at_ms, updated_by)"
        " VALUES ('prj-1', 1, 1, 'tester')"
    )
    world._conn.commit()
    version = _create_version(world, token, "v1.0")
    version_id = version["version_id"]
    _set_target(world, token, "story-1", version_id)

    blocked = _call(
        world,
        "POST",
        f"/v1/projects/prj-1/versions/{version_id}/release",
        token=token,
    )
    assert blocked.status == 409, blocked.payload
    assert blocked.payload["code"] == "version_release_blocked"
    details = blocked.payload["details"]
    assert "unfinished_phase" in details["blocker_codes"]
    assert "target_issue_not_done" not in details["blocker_codes"]
    gate_block = next(
        item for item in details["blockers"] if item["code"] == "unfinished_phase"
    )
    assert gate_block["issue_id"] == "story-1"
    assert gate_block["refs"] == ["phase-1"]

    # 关掉门禁后同一版本可正常发布（守卫只拦未解决项）
    world._conn.execute("DELETE FROM gate_policy")
    world._conn.commit()
    passed = _call(
        world,
        "POST",
        f"/v1/projects/prj-1/versions/{version_id}/release",
        token=token,
    )
    assert passed.status == 200, passed.payload
    assert passed.payload["changed"] is True


def test_release_permissions_and_patch_bypass_rejected(world: World):
    _seed(world)
    token = _mint(world, "uid-maint")
    dev_token = _mint(world, "uid-dev")
    reporter_token = _mint(world, "uid-reporter")
    world.add_story("story-1", "prj-1", status="open")
    version = _create_version(world, token, "v1.0")
    version_id = version["version_id"]
    _set_target(world, token, "story-1", version_id)

    forbidden = _call(
        world,
        "POST",
        f"/v1/projects/prj-1/versions/{version_id}/release",
        token=dev_token,
    )
    assert forbidden.status == 403, forbidden.payload
    assert forbidden.payload["code"] == "forbidden_role"

    forbidden_reporter = _call(
        world,
        "POST",
        f"/v1/projects/prj-1/versions/{version_id}/release",
        token=reporter_token,
    )
    assert forbidden_reporter.status == 403, forbidden_reporter.payload

    # 旁路：PATCH released_at_ms 一律拒绝（非空 / null 都不行）
    for value in (1_700_000_000_000, None):
        bypass = _call(
            world,
            "PATCH",
            f"/v1/projects/prj-1/versions/{version_id}",
            token=token,
            body={"released_at_ms": value},
        )
        assert bypass.status == 400, bypass.payload
        assert bypass.payload["code"] == "invalid_argument"
        assert bypass.payload["details"]["reason"] == "released_at_field_forbidden"
        assert bypass.payload["details"]["field"] == "released_at_ms"

    row = world._conn.execute(
        "SELECT released_at_ms, released_by, revision FROM project_versions"
        " WHERE version_id = ?",
        (version_id,),
    ).fetchone()
    assert row["released_at_ms"] is None
    assert row["released_by"] == ""
    assert row["revision"] == version["revision"]
    assert _release_events(world) == []


def test_release_idempotency_conflict_archived_and_not_found(world: World):
    _seed(world)
    token = _mint(world, "uid-maint")
    world.add_story("story-1", "prj-1", status="done")
    version = _create_version(world, token, "v1.0")
    version_id = version["version_id"]
    _set_target(world, token, "story-1", version_id)

    # 不存在 ⇒ 404
    missing = _call(
        world,
        "POST",
        "/v1/projects/prj-1/versions/ver-missing/release",
        token=token,
    )
    assert missing.status == 404, missing.payload
    assert missing.payload["code"] == "version_not_found"

    # 陈旧 If-Match ⇒ 409 version_conflict，不写发布事实
    stale = _call(
        world,
        "POST",
        f"/v1/projects/prj-1/versions/{version_id}/release",
        token=token,
        headers={"If-Match": '"rev=99"'},
    )
    assert stale.status == 409, stale.payload
    assert stale.payload["code"] == "version_conflict"

    # 同 Idempotency-Key 重放：返回同一结果，不重复写事件 / 不推进 revision
    first = _call(
        world,
        "POST",
        f"/v1/projects/prj-1/versions/{version_id}/release",
        token=token,
        body={},
        headers={"Idempotency-Key": "release-key-1"},
    )
    assert first.status == 200, first.payload
    assert first.payload["changed"] is True
    replay = _call(
        world,
        "POST",
        f"/v1/projects/prj-1/versions/{version_id}/release",
        token=token,
        body={},
        headers={"Idempotency-Key": "release-key-1"},
    )
    assert replay.status == 200, replay.payload
    assert replay.payload["version"]["released_at_ms"] == first.payload["version"]["released_at_ms"]
    assert replay.payload["version"]["revision"] == first.payload["version"]["revision"]
    assert len(_release_events(world)) == 1

    # 已归档版本不能发布 ⇒ 409 version_archived
    archived_version = _create_version(world, token, "v2.0")
    archived_id = archived_version["version_id"]
    archived = _call(
        world,
        "POST",
        f"/v1/projects/prj-1/versions/{archived_id}/archive",
        token=token,
    )
    assert archived.status == 200, archived.payload
    rejected = _call(
        world,
        "POST",
        f"/v1/projects/prj-1/versions/{archived_id}/release",
        token=token,
    )
    assert rejected.status == 409, rejected.payload
    assert rejected.payload["code"] == "version_archived"
    assert len(_release_events(world)) == 1
