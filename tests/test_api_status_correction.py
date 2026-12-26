"""0.7.0 · #434 M5：状态纠错接口（``POST /v1/issues/{issueId}/status-corrections``）的 HTTP 契约。

真调用走真 app（``_api_world.World``）：200 回执按契约 ``IssueStatusCorrection`` 投影、
403 / 400 / 404 / 409 错误信封的 ``code`` 取自契约 enum；读面（``GET /v1/issues/{id}``）
能看到纠错后的状态。
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from _api_world import World

PRJ = "prj-434-api"
STORY = "issue-434-api"
MAINT = "uid-434-maint"
DEV = "uid-434-dev"
REPORTER = "uid-434-rep"
OWNER_UID = "human-434"
OWNER_UID2 = "human-434b"

CORRECTION_FIELDS = {
    "issue_id",
    "story_id",
    "status",
    "previous_status",
    "changed",
    "reason",
    "evidence_ref",
    "corrected_by",
    "authz_action",
    "reopen_count",
    "snapshot_ref",
    "revision",
}


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        w.add_project(PRJ)
        w.add_member(MAINT, "maintainer", project_id=PRJ)
        w.add_member(DEV, "developer", project_id=PRJ)
        w.add_member(REPORTER, "reporter", project_id=PRJ)
        w.add_story(STORY, PRJ, status="done", revision=3)
        w._conn.execute(
            "UPDATE issues SET reopen_count = 1 WHERE id = ?", (STORY,)
        )
        w._conn.commit()
        yield w
    finally:
        w.close()


def _token(world: World, uid: str, owner: str = OWNER_UID) -> str:
    return world.mint(uid, label=uid, owner_uid=owner)


def _call(
    world: World,
    method: str,
    target: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> Any:
    merged: dict[str, str] = dict(headers or {})
    if token is not None:
        merged["Authorization"] = f"Bearer {token}"
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload:
        merged["Content-Type"] = "application/json"
    return world.app.handle(method, target, merged, payload)


def _status(world: World, story_id: str = STORY) -> str:
    row = world._conn.execute(
        "SELECT status FROM issues WHERE id = ?", (story_id,)
    ).fetchone()
    assert row is not None
    return str(row["status"])


def test_maintainer_corrects_status_over_http(world: World) -> None:
    token = _token(world, MAINT, OWNER_UID2)

    response = _call(
        world,
        "POST",
        f"/v1/issues/{STORY}/status-corrections",
        token=token,
        body={"target_status": "resolved", "reason": "误点确认，纠回 resolved"},
    )

    assert response.status == 200, response.payload
    payload = response.payload or {}
    assert set(payload) == CORRECTION_FIELDS
    assert payload["issue_id"] == STORY
    assert payload["status"] == "resolved"
    assert payload["previous_status"] == "done"
    assert payload["changed"] is True
    assert payload["corrected_by"] == MAINT
    assert payload["authz_action"] == "issue:correct_status"
    assert payload["reopen_count"] == 2
    assert payload["snapshot_ref"] == "cycle:2"
    assert _status(world) == "resolved"

    # 读面同步
    read = _call(world, "GET", f"/v1/issues/{STORY}", token=token)
    assert read.status == 200, read.payload
    assert read.payload["status"] == "resolved"


def test_developer_is_forbidden(world: World) -> None:
    token = _token(world, DEV)

    response = _call(
        world,
        "POST",
        f"/v1/issues/{STORY}/status-corrections",
        token=token,
        body={"target_status": "open", "reason": "想自己改"},
    )

    assert response.status == 403, response.payload
    assert response.payload["code"] in ("forbidden_role", "grant_missing")
    assert _status(world) == "done"


def test_reporter_is_forbidden(world: World) -> None:
    token = _token(world, REPORTER)

    response = _call(
        world,
        "POST",
        f"/v1/issues/{STORY}/status-corrections",
        token=token,
        body={"target_status": "open", "reason": "reporter 不能改状态"},
    )

    assert response.status == 403, response.payload
    assert _status(world) == "done"


def test_missing_reason_is_400_reason_required(world: World) -> None:
    token = _token(world, MAINT, OWNER_UID2)

    response = _call(
        world,
        "POST",
        f"/v1/issues/{STORY}/status-corrections",
        token=token,
        body={"target_status": "resolved"},
    )

    assert response.status == 400, response.payload
    assert response.payload["code"] == "reason_required"
    assert _status(world) == "done"


@pytest.mark.parametrize("target", ["archived", "bogus", "closed"])
def test_invalid_target_status_is_400_invalid_status(world: World, target: str) -> None:
    token = _token(world, MAINT, OWNER_UID2)

    response = _call(
        world,
        "POST",
        f"/v1/issues/{STORY}/status-corrections",
        token=token,
        body={"target_status": target, "reason": "乱改"},
    )

    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_status"
    assert _status(world) == "done"


def test_missing_issue_is_404_story_not_found(world: World) -> None:
    token = _token(world, MAINT, OWNER_UID2)

    response = _call(
        world,
        "POST",
        "/v1/issues/issue-nope-434/status-corrections",
        token=token,
        body={"target_status": "resolved", "reason": "不存在"},
    )

    assert response.status == 404, response.payload
    assert response.payload["code"] == "story_not_found"


def test_same_status_returns_changed_false(world: World) -> None:
    token = _token(world, MAINT, OWNER_UID2)

    response = _call(
        world,
        "POST",
        f"/v1/issues/{STORY}/status-corrections",
        token=token,
        body={"target_status": "done", "reason": "已经是 done"},
    )

    assert response.status == 200, response.payload
    assert response.payload["changed"] is False
    assert response.payload["reopen_count"] == 1
    assert _status(world) == "done"


def test_if_match_revision_conflict_is_409(world: World) -> None:
    token = _token(world, MAINT, OWNER_UID2)

    response = _call(
        world,
        "POST",
        f"/v1/issues/{STORY}/status-corrections",
        token=token,
        body={"target_status": "resolved", "reason": "带过期 If-Match"},
        headers={"If-Match": '"rev=99"'},
    )

    assert response.status == 409, response.payload
    assert response.payload["code"] == "version_conflict"
    assert _status(world) == "done"


def test_body_expected_revision_is_accepted(world: World) -> None:
    token = _token(world, MAINT, OWNER_UID2)

    ok = _call(
        world,
        "POST",
        f"/v1/issues/{STORY}/status-corrections",
        token=token,
        body={"target_status": "resolved", "reason": "带当前版本", "expected_revision": 3},
    )

    assert ok.status == 200, ok.payload
    assert ok.payload["status"] == "resolved"
    assert ok.payload["revision"] == 4

    stale = _call(
        world,
        "POST",
        f"/v1/issues/{STORY}/status-corrections",
        token=token,
        body={"target_status": "done", "reason": "带过期版本", "expected_revision": 3},
    )

    assert stale.status == 409, stale.payload
    assert stale.payload["code"] == "version_conflict"
    assert _status(world) == "resolved"


def test_body_expected_revision_and_if_match_must_agree(world: World) -> None:
    token = _token(world, MAINT, OWNER_UID2)

    response = _call(
        world,
        "POST",
        f"/v1/issues/{STORY}/status-corrections",
        token=token,
        body={"target_status": "resolved", "reason": "两处版本不一致", "expected_revision": 3},
        headers={"If-Match": '"rev=2"'},
    )

    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_argument"
    assert response.payload["details"]["reason"] == "expected_revision_mismatch"
    assert _status(world) == "done"
