"""项目清理：批量删除 Issue 的 HTTP 行为。

覆盖 owner 权限、显式 ID 删除、`all + expected_count` 快照校验、跨项目 ID 隔离、
以及重复请求的幂等回放。删除语义本身（软删 / 交付证据）由 ``db.delete_issue``
的单条路径保证；这里只验证批量接口没有绕过它。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import _flow_foundation_db as fx  # noqa: F401  (保持与其它 API 测试同一引导)
import pytest
from _api_world import World

PRJ = "prj-1"
PRJ2 = "prj-2"
OWNER = "human-owner"
DEVELOPER = "uid-dev"


@pytest.fixture()
def world(tmp_path):
    w = World(tmp_path)
    try:
        w.add_project(PRJ, name="cleanup-test", project_key="STAR")
        w.add_project(PRJ2, name="other", project_key="OTHER")
        w.add_member(OWNER, "owner", project_id=PRJ)
        w.add_member(DEVELOPER, "developer", project_id=PRJ)
        w.add_member(OWNER, "owner", project_id=PRJ2)
        for index in range(1, 4):
            w.add_story(f"story-{index}", PRJ, title=f"test {index}")
        w.add_story("story-other", PRJ2, title="other project")
        yield w
    finally:
        w.close()


def _token(world: World, uid: str, *, human: bool = True) -> str:
    token = world.mint(uid, label=uid)
    world.add_account(uid, kind="human" if human else "agent")
    return token


def _call(
    world: World,
    token: str,
    body: dict[str, Any],
    *,
    project_id: str = PRJ,
    headers: dict[str, str] | None = None,
):
    merged = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    merged.update(headers or {})
    return world.app.handle(
        "POST",
        f"/v1/projects/{project_id}/issues/batch-delete",
        merged,
        json.dumps(body, ensure_ascii=False).encode("utf-8"),
    )


def _ids(world: World, project_id: str = PRJ) -> list[str]:
    conn = sqlite3.connect(world.db_path)
    try:
        return [
            str(row[0])
            for row in conn.execute(
                "SELECT id FROM issues WHERE project_id = ? ORDER BY id", (project_id,)
            )
        ]
    finally:
        conn.close()


def test_owner_deletes_explicit_ids_and_reports_remaining(world: World):
    response = _call(
        world,
        _token(world, OWNER),
        {"issue_ids": ["story-1", "story-2"], "reason": "测试项目清理"},
    )

    assert response.status == 200, response.payload
    payload = response.payload or {}
    assert payload["deleted"] == ["story-1", "story-2"]
    assert payload["deleted_count"] == 2
    assert payload["skipped"] == []
    assert payload["remaining_count"] == 1
    assert _ids(world) == ["story-3"]


def test_all_requires_matching_snapshot_and_then_empties_project(world: World):
    token = _token(world, OWNER)

    mismatch = _call(
        world,
        token,
        {"all": True, "expected_count": 2, "reason": "清空测试项目"},
    )
    assert mismatch.status == 409, mismatch.payload
    assert (mismatch.payload or {})["code"] == "issue_batch_count_mismatch"
    assert len(_ids(world)) == 3

    ok = _call(
        world,
        token,
        {"all": True, "expected_count": 3, "reason": "清空测试项目"},
    )
    assert ok.status == 200, ok.payload
    payload = ok.payload or {}
    assert payload["deleted_count"] == 3
    assert payload["remaining_count"] == 0
    assert _ids(world) == []


def test_developer_cannot_batch_delete(world: World):
    response = _call(
        world,
        _token(world, DEVELOPER),
        {"all": True, "expected_count": 3, "reason": "越权清理"},
    )

    assert response.status == 403, response.payload
    assert (response.payload or {})["code"] == "forbidden_role"
    assert len(_ids(world)) == 3


def test_foreign_project_ids_are_skipped_not_deleted(world: World):
    response = _call(
        world,
        _token(world, OWNER),
        {"issue_ids": ["story-other", "missing"], "reason": "只清本项目"},
    )

    assert response.status == 200, response.payload
    payload = response.payload or {}
    assert payload["deleted"] == []
    assert {item["issue_id"] for item in payload["skipped"]} == {"story-other", "missing"}
    assert _ids(world, PRJ2) == ["story-other"]
    assert len(_ids(world)) == 3


def test_delivery_evidence_refuses_whole_batch(world: World):
    world.add_phase("phase-1", "story-1")
    world.add_task("task-1", phase_id="phase-1", story_id="story-1")
    conn = sqlite3.connect(world.db_path)
    try:
        conn.execute(
            "INSERT INTO delivery_manifests (delivery_id, task_id, run_id, claim_id,"
            " fence, artifacts_json, manifest_digest, submitted_by_uid, submitted_at_ms,"
            " state) VALUES ('delivery-1', 'task-1', 'run-1', 'claim-1', 1, '[]',"
            " 'sha256:delivery', 'uid-dev', 1700000000000, 'submitted')"
        )
        conn.commit()
    finally:
        conn.close()

    response = _call(
        world,
        _token(world, OWNER),
        {"issue_ids": ["story-1", "story-2"], "reason": "有交付证据时不能物理删"},
    )

    assert response.status == 409, response.payload
    payload = response.payload or {}
    assert payload["code"] == "task_has_delivery"
    assert payload["details"]["issue_ids"] == ["story-1"]
    assert _ids(world) == ["story-1", "story-2", "story-3"]


def test_same_idempotency_key_replays_without_second_delete(world: World):
    token = _token(world, OWNER)
    body = {"issue_ids": ["story-1"], "reason": "测试幂等"}
    headers = {"Idempotency-Key": "cleanup-1"}

    first = _call(world, token, body, headers=headers)
    second = _call(world, token, body, headers=headers)

    assert first.status == 200, first.payload
    assert second.status == 200, second.payload
    assert second.payload == first.payload
    assert _ids(world) == ["story-2", "story-3"]
