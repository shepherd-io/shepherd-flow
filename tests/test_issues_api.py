"""Issue 术语与项目级编号：/v1/issues + KEY-123 + 旧路径兼容。"""

from __future__ import annotations

import json
import re

import pytest
from _api_world import World

PRJ = "prj-1"


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    w.add_project(PRJ)
    w.add_member("uid-r", "developer", project_id=PRJ)
    try:
        yield w
    finally:
        w.close()


def _token(world: World) -> str:
    token = world.mint("uid-r", label="reporter")
    world.add_account("uid-r", owner_uid="owner-r")
    return token


def _call(world, method, target, *, token=None, body=None):
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode()
    if body is not None:
        headers["Content-Type"] = "application/json"
    return world.app.handle(method, target, headers, payload)


def test_create_issue_returns_project_scoped_key(world):
    token = _token(world)
    first = _call(world, "POST", f"/v1/projects/{PRJ}/issues",
                  token=token, body={"title": "导出按钮崩溃", "type": "bug"})
    assert first.status == 201, first.payload
    assert first.payload["type"] == "bug"
    assert first.payload["issue_id"] == first.payload["story_id"]  # 兼容字段
    assert re.fullmatch(r"[A-Z0-9]+-1", first.payload["issue_key"]), first.payload

    second = _call(world, "POST", f"/v1/projects/{PRJ}/issues",
                   token=token, body={"title": "新增导出筛选", "type": "story"})
    assert second.status == 201, second.payload
    prefix = first.payload["issue_key"].rsplit("-", 1)[0]
    assert second.payload["issue_key"] == f"{prefix}-2"
    assert second.payload["type"] == "story"


def test_get_issue_by_key_and_by_id(world):
    token = _token(world)
    created = _call(world, "POST", f"/v1/projects/{PRJ}/issues",
                    token=token, body={"title": "空指针", "type": "bug"}).payload

    by_key = _call(world, "GET", f"/v1/issues/{created['issue_key']}", token=token)
    by_id = _call(world, "GET", f"/v1/issues/{created['issue_id']}", token=token)
    assert by_key.status == by_id.status == 200
    assert by_key.payload["issue_id"] == by_id.payload["issue_id"] == created["issue_id"]
    assert by_key.payload["issue_key"] == created["issue_key"]

    events = _call(world, "GET", f"/v1/issues/{created['issue_key']}/events", token=token)
    assert events.status == 200


def test_list_issues_filters_by_type(world):
    token = _token(world)
    _call(world, "POST", f"/v1/projects/{PRJ}/issues",
          token=token, body={"title": "需求一", "type": "story"})
    _call(world, "POST", f"/v1/projects/{PRJ}/issues",
          token=token, body={"title": "缺陷一", "type": "bug"})

    all_items = _call(world, "GET", f"/v1/projects/{PRJ}/issues", token=token).payload["items"]
    bugs = _call(world, "GET", f"/v1/projects/{PRJ}/issues?type=bug", token=token).payload[
        "items"
    ]
    assert {item["type"] for item in all_items} == {"story", "bug"}
    assert len(bugs) == 1 and bugs[0]["title"] == "缺陷一"


def test_legacy_story_paths_still_work(world):
    token = _token(world)
    created = _call(world, "POST", f"/v1/projects/{PRJ}/issues",
                    token=token, body={"title": "旧路径兼容"}).payload
    legacy = _call(world, "GET", f"/v1/stories/{created['issue_id']}", token=token)
    assert legacy.status == 200
    assert legacy.payload["issue_id"] == created["issue_id"]
    assert legacy.payload["story_id"] == created["issue_id"]
