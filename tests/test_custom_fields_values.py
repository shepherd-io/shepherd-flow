"""0.7.1 · #260 M3 · 自定义字段**值**面（写 / 读 / 清除 / history / required_at）。

真源：``docs/design/custom-fields.md`` §5（``required_at``）/ §6.3（字段值权限）/
§6.4（读可见性）/ §7.3（值 API）/ §7.4（读模型）/ §8.1（值事件）。

本文件覆盖：

1. 值写面 —— ``PATCH /v1/issues/{issueId}/fields``（原子批量 / 同值 no-op /
   ``expected_revisions`` 409 / 权限 403 / 未选 400 / 幂等重放不重复写事件）；
2. 读面 —— ``GET .../fields``、Issue 详情默认带 ``fields``、列表 ``include=fields``、
   ``visibility=managers`` 对非管理者按不存在处理；
3. 清除 —— ``DELETE .../fields/{key}``（写 clear 事件 + 领域事件 ``cleared=true``，行删除）；
4. history —— ``GET .../fields/{key}/history``（只含该实体该字段的 set/clear）；
5. 创建 / 迁移守卫 —— ``create_issue`` / ``append_task`` 的 ``custom_fields`` 与
   ``required_at=create``；``start`` / ``resolve`` / ``confirm`` 三个 effect 点；
6. Task 同族（``/v1/tasks/{taskId}/fields``）。
"""

from __future__ import annotations

import json
import sqlite3
from itertools import count
from typing import Any

import pytest
from _api_world import World

PRJ = "prj-cfv"
OWNER_UID = "uid-cfv-owner"
MAINTAINER_UID = "uid-cfv-maint"
DEVELOPER_UID = "uid-cfv-dev"
REPORTER_UID = "uid-cfv-reporter"
OUTSIDER_UID = "uid-cfv-outsider"

_SEQ = count(1)


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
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
    rev: int | None = None,
    key: str | None = None,
):
    merged: dict[str, str] = {}
    if token is not None:
        merged["Authorization"] = f"Bearer {token}"
    if rev is not None:
        merged["If-Match"] = f'"rev={rev}"'
    if key is not None:
        merged["Idempotency-Key"] = key
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload:
        merged["Content-Type"] = "application/json"
    return world.app.handle(method, target, merged, payload)


def _seed(world: World) -> dict[str, str]:
    world.add_project(PRJ, name="字段值项目", project_key="CFV")
    tokens = {
        "owner": world.mint(OWNER_UID, label="cfv-owner"),
        "maintainer": world.mint(MAINTAINER_UID, label="cfv-maint"),
        "developer": world.mint(DEVELOPER_UID, label="cfv-dev"),
        "reporter": world.mint(REPORTER_UID, label="cfv-reporter"),
        "outsider": world.mint(OUTSIDER_UID, label="cfv-outsider"),
    }
    world.add_member(OWNER_UID, "owner", project_id=PRJ)
    world.add_member(MAINTAINER_UID, "maintainer", project_id=PRJ)
    world.add_member(DEVELOPER_UID, "developer", project_id=PRJ)
    world.add_member(REPORTER_UID, "reporter", project_id=PRJ)
    return tokens


def _raw(world: World, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _create_field(
    world: World,
    tokens: dict[str, str],
    *,
    key: str,
    value_type: str = "string",
    applies_to: str = "both",
    required_at: str = "none",
    visibility: str = "project",
    editable_roles: list[str] | None = None,
    default_json: Any = None,
    enum_options: list[dict[str, Any]] | None = None,
    validation_json: dict[str, Any] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "key": key,
        "label": f"label-{key}",
        "value_type": value_type,
        "applies_to": applies_to,
        "required_at": required_at,
        "visibility": visibility,
        "reason": "test field",
    }
    if editable_roles is not None:
        body["editable_roles_json"] = json.dumps(editable_roles)
    if default_json is not None:
        body["default_json"] = default_json
    if enum_options is not None:
        body["enum_options"] = enum_options
    if validation_json is not None:
        body["validation_json"] = validation_json
    if required_at != "none":
        body["acknowledge_all_projects"] = True
    response = _call(
        world,
        "POST",
        "/v1/custom-fields",
        token=tokens["owner"],
        body=body,
        rev=0,
        key=f"cfv-field-{next(_SEQ)}",
    )
    assert response.status == 201, response.payload
    return response.payload["field"]


def _select(world: World, tokens: dict[str, str], keys: list[str], *, rev: int = 0):
    return _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/fields/selection",
        token=tokens["owner"],
        body={"mode": "selected", "field_keys": keys, "reason": "enable for test"},
        rev=rev,
        key=f"cfv-sel-{next(_SEQ)}",
    )


def _patch_fields(
    world: World,
    tokens: dict[str, str],
    target: str,
    body: dict[str, Any],
    *,
    token_name: str = "owner",
    key: str | None = None,
):
    return _call(
        world,
        "PATCH",
        target,
        token=tokens[token_name],
        body=body,
        key=key or f"cfv-patch-{next(_SEQ)}",
    )


def _clear_field(world: World, tokens: dict[str, str], target: str, *, token_name: str = "owner"):
    return _call(
        world,
        "DELETE",
        target,
        token=tokens[token_name],
        key=f"cfv-clear-{next(_SEQ)}",
    )


def _issue_fields_events(world: World, action: str) -> list[sqlite3.Row]:
    return _raw(
        world,
        "SELECT action, resource_type, resource_id, payload_json FROM domain_events"
        " WHERE action = ? ORDER BY id",
        (action,),
    )


def _add_issue(
    world: World,
    issue_id: str,
    *,
    status: str = "open",
    owner: str = OWNER_UID,
    assignee: str = "",
) -> None:
    """Issue 行（owner / assignee 写成真实 uid，供 ``own/assignee`` 权限通道判定）。"""
    conn = sqlite3.connect(world.db_path)
    try:
        conn.execute(
            "INSERT INTO issues (id, title, status, owner, assignee, flow, project_id,"
            " created_at, updated_at, revision, type)"
            " VALUES (?, ?, ?, ?, ?, '', ?, ?, ?, 0, 'story')",
            (issue_id, f"title-{issue_id}", status, owner, assignee, PRJ,
             "2024-01-01T00:00:00Z", "2024-01-01T00:00:00Z"),
        )
        conn.commit()
    finally:
        conn.close()


# ── 1. 值写面：PATCH / 同值 no-op / 幂等 / expected_revisions ─────────────────


def test_patch_issue_fields_writes_value_and_emits_events(world: World):
    tokens = _seed(world)
    field = _create_field(world, tokens, key="severity")
    assert _select(world, tokens, ["severity"]).status == 200
    _add_issue(world, "issue-fv-1")

    response = _patch_fields(
        world,
        tokens,
        "/v1/issues/issue-fv-1/fields",
        {"values": {"severity": "high"}},
    )
    assert response.status == 200, response.payload
    entry = response.payload["fields"]["severity"]
    assert entry["value"] == "high"
    assert entry["revision"] == 1
    assert entry["changed"] is True
    assert response.payload["changed"] is True

    rows = _raw(
        world,
        "SELECT value_json, revision, source FROM field_values"
        " WHERE field_id = ? AND entity_type = 'issue' AND entity_id = 'issue-fv-1'",
        (field["field_id"],),
    )
    assert len(rows) == 1
    assert json.loads(rows[0]["value_json"]) == "high"
    assert rows[0]["revision"] == 1
    assert rows[0]["source"] == "manual"

    events = _issue_fields_events(world, "issue.custom_field_changed")
    assert len(events) == 1
    payload = json.loads(events[0]["payload_json"])
    assert payload["field_key"] == "severity"
    assert payload["old_value"] is None
    assert payload["new_value"] == "high"
    assert payload["value_revision"] == 1
    assert payload["cleared"] is False
    assert payload["source"] == "manual"


def test_same_value_write_is_noop(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="severity")
    _select(world, tokens, ["severity"])
    _add_issue(world, "issue-fv-2")
    target = "/v1/issues/issue-fv-2/fields"
    assert _patch_fields(world, tokens, target, {"values": {"severity": "high"}}).status == 200
    again = _patch_fields(world, tokens, target, {"values": {"severity": "high"}})
    assert again.status == 200, again.payload
    assert again.payload["changed"] is False
    assert again.payload["fields"]["severity"]["changed"] is False
    assert again.payload["fields"]["severity"]["revision"] == 1
    assert len(_issue_fields_events(world, "issue.custom_field_changed")) == 1


def test_patch_replays_idempotently(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="severity")
    _select(world, tokens, ["severity"])
    _add_issue(world, "issue-fv-3")
    key = "cfv-idem-1"
    first = _patch_fields(
        world, tokens, "/v1/issues/issue-fv-3/fields", {"values": {"severity": "low"}}, key=key
    )
    assert first.status == 200
    replay = _patch_fields(
        world, tokens, "/v1/issues/issue-fv-3/fields", {"values": {"severity": "low"}}, key=key
    )
    assert replay.status == 200, replay.payload
    assert len(_issue_fields_events(world, "issue.custom_field_changed")) == 1
    assert len(_raw(world, "SELECT 1 FROM field_events WHERE action = 'set'")) == 1


def test_expected_revisions_conflict_is_409_and_atomic(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="severity")
    _create_field(world, tokens, key="component")
    _select(world, tokens, ["severity", "component"])
    _add_issue(world, "issue-fv-4")
    target = "/v1/issues/issue-fv-4/fields"
    assert _patch_fields(world, tokens, target, {"values": {"severity": "high"}}).status == 200

    conflict = _patch_fields(
        world,
        tokens,
        target,
        {"values": {"severity": "low", "component": "api"}, "expected_revisions": {"severity": 0}},
    )
    assert conflict.status == 409, conflict.payload
    assert conflict.payload["code"] == "version_conflict"
    assert conflict.payload["details"]["field_key"] == "severity"
    # 整笔回滚：component 也没写进去
    rows = _raw(world, "SELECT entity_id FROM field_values WHERE entity_type = 'issue'")
    assert len(rows) == 1


def test_unselected_field_is_400(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="severity")
    _select(world, tokens, [])
    _add_issue(world, "issue-fv-5")
    response = _patch_fields(
        world, tokens, "/v1/issues/issue-fv-5/fields", {"values": {"severity": "high"}}
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == "field_not_selected_in_project"
    assert response.payload["details"]["reason"] == "not_selected"


def test_unknown_field_is_400_unknown_field(world: World):
    tokens = _seed(world)
    _add_issue(world, "issue-fv-6")
    response = _patch_fields(
        world, tokens, "/v1/issues/issue-fv-6/fields", {"values": {"nope": "x"}}
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == "unknown_field"


def test_type_mismatch_is_400(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="points", value_type="integer")
    _select(world, tokens, ["points"])
    _add_issue(world, "issue-fv-7")
    response = _patch_fields(
        world, tokens, "/v1/issues/issue-fv-7/fields", {"values": {"points": "many"}}
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == "field_type_mismatch"


def test_reporter_cannot_write_field(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="severity")
    _select(world, tokens, ["severity"])
    _add_issue(world, "issue-fv-8")
    response = _patch_fields(
        world,
        tokens,
        "/v1/issues/issue-fv-8/fields",
        {"values": {"severity": "high"}},
        token_name="reporter",
    )
    assert response.status == 403, response.payload
    assert response.payload["code"] == "field_readonly"


def test_outsider_gets_404(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="severity")
    _select(world, tokens, ["severity"])
    _add_issue(world, "issue-fv-9")
    response = _patch_fields(
        world,
        tokens,
        "/v1/issues/issue-fv-9/fields",
        {"values": {"severity": "high"}},
        token_name="outsider",
    )
    assert response.status == 404, response.payload


# ── 2. 读面：GET fields / 详情 fields / 列表 include=fields / managers 可见性 ──


def test_get_fields_and_detail_carry_values(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="severity")
    _select(world, tokens, ["severity"])
    _add_issue(world, "issue-fv-10")
    _patch_fields(world, tokens, "/v1/issues/issue-fv-10/fields", {"values": {"severity": "high"}})

    listed = _call(world, "GET", "/v1/issues/issue-fv-10/fields", token=tokens["developer"])
    assert listed.status == 200, listed.payload
    state = listed.payload["fields"]["severity"]
    assert state["value"] == "high" and state["revision"] == 1
    assert state["value_type"] == "string" and state["source"] == "manual"
    assert state["updated_at_ms"] > 0

    detail = _call(world, "GET", "/v1/issues/issue-fv-10", token=tokens["developer"])
    assert detail.status == 200, detail.payload
    assert detail.payload["fields"] == {"severity": "high"}

    listed_issues = _call(world, "GET", f"/v1/projects/{PRJ}/issues", token=tokens["developer"])
    assert listed_issues.status == 200, listed_issues.payload
    item = listed_issues.payload["items"][0]
    assert "fields" not in item

    with_fields = _call(
        world,
        "GET",
        f"/v1/projects/{PRJ}/issues?include=fields",
        token=tokens["developer"],
    )
    assert with_fields.status == 200, with_fields.payload
    assert with_fields.payload["items"][0]["fields"] == {"severity": "high"}


def test_managers_visibility_hidden_from_developer(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="budget", visibility="managers")
    _select(world, tokens, ["budget"])
    _add_issue(world, "issue-fv-11")
    _patch_fields(world, tokens, "/v1/issues/issue-fv-11/fields", {"values": {"budget": "42"}})

    owner_view = _call(world, "GET", "/v1/issues/issue-fv-11/fields", token=tokens["owner"])
    assert owner_view.payload["fields"]["budget"]["value"] == "42"

    dev_view = _call(world, "GET", "/v1/issues/issue-fv-11/fields", token=tokens["developer"])
    assert dev_view.status == 200
    assert dev_view.payload["fields"] == {}

    dev_detail = _call(world, "GET", "/v1/issues/issue-fv-11", token=tokens["developer"])
    assert "budget" not in dev_detail.payload["fields"]

    denied = _patch_fields(
        world,
        tokens,
        "/v1/issues/issue-fv-11/fields",
        {"values": {"budget": "43"}},
        token_name="developer",
    )
    assert denied.status == 400, denied.payload
    assert denied.payload["code"] == "unknown_field"


# ── 3. 清除 + history ────────────────────────────────────────────────────────


def test_clear_field_writes_clear_event_and_history(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="severity")
    _select(world, tokens, ["severity"])
    _add_issue(world, "issue-fv-12")
    _patch_fields(world, tokens, "/v1/issues/issue-fv-12/fields", {"values": {"severity": "high"}})

    cleared = _clear_field(world, tokens, "/v1/issues/issue-fv-12/fields/severity")
    assert cleared.status == 200, cleared.payload
    assert cleared.payload["changed"] is True
    assert cleared.payload["fields"]["severity"]["changed"] is True
    assert cleared.payload["fields"]["severity"]["revision"] == 2

    assert _raw(world, "SELECT 1 FROM field_values WHERE entity_type = 'issue'") == []
    events = _issue_fields_events(world, "issue.custom_field_changed")
    payload = json.loads(events[-1]["payload_json"])
    assert payload["cleared"] is True
    assert payload["new_value"] is None
    assert payload["old_value"] == "high"

    again = _clear_field(world, tokens, "/v1/issues/issue-fv-12/fields/severity")
    assert again.status == 200, again.payload
    assert again.payload["changed"] is False

    history = _call(
        world, "GET", "/v1/issues/issue-fv-12/fields/severity/history", token=tokens["owner"]
    )
    assert history.status == 200, history.payload
    actions = [item["action"] for item in history.payload["events"]]
    assert actions == ["set", "clear"]
    assert history.payload["events"][0]["new_value"] == "high"
    assert history.payload["events"][1]["new_value"] is None


# ── 4. required_at 守卫（create / start / resolve / confirm）──────────────────


def test_required_at_create_blocks_issue_creation(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="severity", required_at="create")
    _select(world, tokens, ["severity"])
    missing = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/issues",
        token=tokens["owner"],
        body={"title": "需要必填字段"},
    )
    assert missing.status == 400, missing.payload
    assert missing.payload["code"] == "field_required"
    assert missing.payload["details"]["missing_fields"] == ["severity"]
    assert _raw(world, "SELECT 1 FROM issues WHERE title = '需要必填字段'") == []

    ok = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/issues",
        token=tokens["owner"],
        body={"title": "带字段建单", "custom_fields": {"severity": "high"}},
    )
    assert ok.status == 201, ok.payload
    assert ok.payload["fields"] == {"severity": "high"}


def test_required_at_start_blocks_start(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="severity", required_at="start")
    _select(world, tokens, ["severity"])
    _add_issue(world, "issue-fv-13")
    blocked = _call(
        world,
        "POST",
        "/v1/issues/issue-fv-13/transitions/start",
        token=tokens["owner"],
        body={},
    )
    assert blocked.status == 400, blocked.payload
    assert blocked.payload["code"] == "field_required"
    assert blocked.payload["details"]["effect"] == "start"


def test_required_at_resolve_and_confirm(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="closing", required_at="confirm")
    _select(world, tokens, ["closing"])
    _add_issue(world, "issue-fv-14", status="resolved")
    blocked = _call(
        world,
        "POST",
        "/v1/issues/issue-fv-14/transitions/confirm",
        token=tokens["owner"],
        body={"decision": "pass"},
    )
    assert blocked.status == 400, blocked.payload
    assert blocked.payload["code"] == "field_required"
    assert blocked.payload["details"]["effect"] == "confirm"


# ── 5. Task 同族 ─────────────────────────────────────────────────────────────


def test_task_fields_round_trip(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="effort", applies_to="task", value_type="integer")
    _select(world, tokens, ["effort"])
    _add_issue(world, "issue-fv-15")
    world.add_phase("phase-fv-1", "issue-fv-15")
    world.add_task("task-fv-1", phase_id="phase-fv-1", story_id="issue-fv-15", assignee=DEVELOPER_UID)

    response = _patch_fields(
        world,
        tokens,
        "/v1/tasks/task-fv-1/fields",
        {"values": {"effort": 3}},
    )
    assert response.status == 200, response.payload
    assert response.payload["fields"]["effort"]["value"] == 3

    events = _issue_fields_events(world, "task.custom_field_changed")
    assert len(events) == 1
    assert events[0]["resource_type"] == "task"

    listed = _call(world, "GET", "/v1/tasks/task-fv-1/fields", token=tokens["developer"])
    assert listed.status == 200, listed.payload
    effort = listed.payload["fields"]["effort"]
    assert effort["value"] == 3 and effort["revision"] == 1
    assert effort["value_type"] == "integer"

    detail = _call(world, "GET", "/v1/issues/issue-fv-15", token=tokens["developer"])
    assert detail.payload["tasks"][0]["fields"] == {"effort": 3}

    cleared = _clear_field(world, tokens, "/v1/tasks/task-fv-1/fields/effort")
    assert cleared.status == 200, cleared.payload
    assert cleared.payload["changed"] is True


# ── 6. 11 类型读写 / 枚举 disabled / 约束 / null 拒绝 ───────────────────────


_TYPE_CASES: list[tuple[str, Any, Any, dict[str, Any]]] = [
    ("string", "abc", "abc", {}),
    ("text", "很长的文本", "很长的文本", {}),
    ("integer", 7, 7, {}),
    ("number", 1.5, 1.5, {}),
    ("bool", True, True, {}),
    ("date", "2026-12-27", "2026-12-27", {}),
    ("datetime", "2026-12-27T10:00:00Z", "2026-12-27T10:00:00.000Z", {}),
    ("enum", "高", "高", {}),
    ("multi_enum", ["高", "低"], ["高", "低"], {}),
    ("user", OWNER_UID, OWNER_UID, {}),
    ("url", "https://example.com/a/b", "https://example.com/a/b", {}),
]


@pytest.mark.parametrize("value_type,raw,expected,_unused", _TYPE_CASES)
def test_eleven_value_types_round_trip(
    world: World, value_type: str, raw: Any, expected: Any, _unused: dict[str, Any]
):
    tokens = _seed(world)
    options = [{"label": "高"}, {"label": "低"}] if value_type in ("enum", "multi_enum") else None
    _create_field(world, tokens, key="typed", value_type=value_type, enum_options=options)
    _select(world, tokens, ["typed"])
    _add_issue(world, f"issue-type-{value_type}")

    written = _patch_fields(
        world,
        tokens,
        f"/v1/issues/issue-type-{value_type}/fields",
        {"values": {"typed": raw}},
    )
    assert written.status == 200, written.payload
    assert written.payload["fields"]["typed"]["value"] == expected

    listed = _call(
        world, "GET", f"/v1/issues/issue-type-{value_type}/fields", token=tokens["owner"]
    )
    assert listed.status == 200, listed.payload
    state = listed.payload["fields"]["typed"]
    assert state["value"] == expected
    assert state["value_type"] == value_type
    assert state["revision"] == 1 and state["source"] == "manual"

    detail = _call(world, "GET", f"/v1/issues/issue-type-{value_type}", token=tokens["owner"])
    assert detail.payload["fields"] == {"typed": expected}


def test_enum_disabled_option_rejected_for_new_write(world: World):
    tokens = _seed(world)
    field = _create_field(
        world, tokens, key="level", value_type="enum", enum_options=[{"label": "高"}, {"label": "低"}]
    )
    _select(world, tokens, ["level"])
    _add_issue(world, "issue-enum-dis")
    assert _patch_fields(
        world, tokens, "/v1/issues/issue-enum-dis/fields", {"values": {"level": "高"}}
    ).status == 200

    high = next(item for item in field["enum_options"] if item["label"] == "高")
    low = next(item for item in field["enum_options"] if item["label"] == "低")
    patched = _call(
        world,
        "PATCH",
        f"/v1/custom-fields/{field['field_id']}",
        token=tokens["owner"],
        body={
            "enum_options": [
                {"id": high["id"], "label": "高", "disabled": True},
                {"id": low["id"], "label": "低"},
            ],
            "reason": "disable high",
        },
        rev=1,
        key=f"cfv-enum-dis-{next(_SEQ)}",
    )
    assert patched.status == 200, patched.payload

    # 存量值仍可读（只拦新写入）
    listed = _call(world, "GET", "/v1/issues/issue-enum-dis/fields", token=tokens["owner"])
    assert listed.payload["fields"]["level"]["value"] == "高"

    rejected = _patch_fields(
        world, tokens, "/v1/issues/issue-enum-dis/fields", {"values": {"level": "高"}}
    )
    assert rejected.status == 400, rejected.payload
    assert rejected.payload["code"] == "field_value_not_allowed"
    assert rejected.payload["details"]["disabled"] is True


def test_validation_constraints_and_null_rejected(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="shorty", validation_json={"max_length": 3})
    _create_field(world, tokens, key="count", value_type="integer")
    _select(world, tokens, ["shorty", "count"])
    _add_issue(world, "issue-val")

    too_long = _patch_fields(
        world, tokens, "/v1/issues/issue-val/fields", {"values": {"shorty": "abcd"}}
    )
    assert too_long.status == 400, too_long.payload
    assert too_long.payload["code"] == "field_value_not_allowed"

    mismatch = _patch_fields(
        world, tokens, "/v1/issues/issue-val/fields", {"values": {"count": "not-int"}}
    )
    assert mismatch.status == 400, mismatch.payload
    assert mismatch.payload["code"] == "field_type_mismatch"

    null_rejected = _patch_fields(
        world, tokens, "/v1/issues/issue-val/fields", {"values": {"shorty": None}}
    )
    assert null_rejected.status == 400, null_rejected.payload
    assert null_rejected.payload["code"] == "field_value_not_allowed"
    assert null_rejected.payload["details"]["reason"] == "null_value"


# ── 7. 字段权限矩阵（maintainer / owner / owner→assignee / editable_roles / Task assignee）──


def test_field_permission_matrix_issue(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="severity")
    _select(world, tokens, ["severity"])
    # Issue owner/assignee = developer（项目角色 developer 在缺省 editable_roles 内）
    _add_issue(world, "issue-perm-dev", owner=DEVELOPER_UID, assignee=DEVELOPER_UID)
    target = "/v1/issues/issue-perm-dev/fields"

    ok_own = _patch_fields(world, tokens, target, {"values": {"severity": "high"}}, token_name="developer")
    assert ok_own.status == 200, ok_own.payload

    ok_maint = _patch_fields(world, tokens, target, {"values": {"severity": "low"}}, token_name="maintainer")
    assert ok_maint.status == 200, ok_maint.payload

    # developer 不是该 Issue 的 owner / assignee ⇒ 403
    _add_issue(world, "issue-perm-other", owner=OWNER_UID)
    denied_dev = _patch_fields(
        world,
        tokens,
        "/v1/issues/issue-perm-other/fields",
        {"values": {"severity": "high"}},
        token_name="developer",
    )
    assert denied_dev.status == 403, denied_dev.payload
    assert denied_dev.payload["code"] == "field_readonly"

    # reporter（在项目里，但不是 owner/assignee，且不在 editable_roles）⇒ 403
    _add_issue(world, "issue-perm-reporter", owner=REPORTER_UID)
    denied_reporter = _patch_fields(
        world,
        tokens,
        "/v1/issues/issue-perm-reporter/fields",
        {"values": {"severity": "high"}},
        token_name="reporter",
    )
    assert denied_reporter.status == 403, denied_reporter.payload
    assert denied_reporter.payload["code"] == "field_readonly"


def test_editable_roles_narrowing_blocks_non_owner_role(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="severity", editable_roles=["owner", "maintainer"])
    _select(world, tokens, ["severity"])
    _add_issue(world, "issue-perm-narrow", owner=DEVELOPER_UID)
    denied = _patch_fields(
        world,
        tokens,
        "/v1/issues/issue-perm-narrow/fields",
        {"values": {"severity": "high"}},
        token_name="developer",
    )
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "field_readonly"


def test_task_assignee_can_write_but_other_developer_cannot(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="effort", applies_to="task", value_type="integer")
    _select(world, tokens, ["effort"])
    world.add_phase("phase-perm-1", "issue-perm-task")
    _add_issue(world, "issue-perm-task", owner=OWNER_UID)
    world.add_task(
        "task-perm-1", phase_id="phase-perm-1", story_id="issue-perm-task", assignee=DEVELOPER_UID
    )
    ok = _patch_fields(
        world,
        tokens,
        "/v1/tasks/task-perm-1/fields",
        {"values": {"effort": 2}},
        token_name="developer",
    )
    assert ok.status == 200, ok.payload

    world.add_task(
        "task-perm-2", phase_id="phase-perm-1", story_id="issue-perm-task", assignee=OWNER_UID
    )
    denied = _patch_fields(
        world,
        tokens,
        "/v1/tasks/task-perm-2/fields",
        {"values": {"effort": 2}},
        token_name="developer",
    )
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "field_readonly"


# ── 8. 未选 / 已归档 / applies_to 错配统一 400 field_not_selected_in_project ──


def test_archived_and_applies_to_mismatch_use_same_400(world: World):
    tokens = _seed(world)
    task_only = _create_field(world, tokens, key="taskonly", applies_to="task")
    archived = _create_field(world, tokens, key="retired")
    _select(world, tokens, ["taskonly", "retired"])
    _add_issue(world, "issue-avail")

    mismatch = _patch_fields(
        world, tokens, "/v1/issues/issue-avail/fields", {"values": {"taskonly": "x"}}
    )
    assert mismatch.status == 400, mismatch.payload
    assert mismatch.payload["code"] == "field_not_selected_in_project"
    assert mismatch.payload["details"]["reason"] == "applies_to_mismatch"

    # 归档：先归档字段（选择仍指向旧的 field_id）
    archived_resp = _call(
        world,
        "POST",
        f"/v1/custom-fields/{archived['field_id']}/archive",
        token=tokens["owner"],
        body={"reason": "retire"},
        rev=1,
        key=f"cfv-archive-{next(_SEQ)}",
    )
    assert archived_resp.status == 200, archived_resp.payload
    gone = _patch_fields(
        world, tokens, "/v1/issues/issue-avail/fields", {"values": {"retired": "x"}}
    )
    assert gone.status == 400, gone.payload
    assert gone.payload["code"] == "field_not_selected_in_project"
    assert gone.payload["details"]["reason"] == "field_archived"


# ── 9. 空值投影 / 清除后重写从 1 计 / DELETE 幂等重放 ────────────────────────


def test_empty_selected_field_projects_null_not_zero(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="severity")
    _create_field(world, tokens, key="count", value_type="integer")
    _select(world, tokens, ["severity", "count"])
    _add_issue(world, "issue-empty")

    listed = _call(world, "GET", "/v1/issues/issue-empty/fields", token=tokens["owner"])
    assert listed.status == 200, listed.payload
    assert list(listed.payload["fields"]) == ["count", "severity"]
    for key, value_type in (("count", "integer"), ("severity", "string")):
        assert listed.payload["fields"][key] == {
            "value": None,
            "revision": 0,
            "value_type": value_type,
            "source": "",
        }
    detail = _call(world, "GET", "/v1/issues/issue-empty", token=tokens["owner"])
    assert detail.payload["fields"] == {}


def test_clear_then_rewrite_restarts_revision_and_delete_replay(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="severity")
    _select(world, tokens, ["severity"])
    _add_issue(world, "issue-rev")
    target = "/v1/issues/issue-rev/fields"
    assert _patch_fields(world, tokens, target, {"values": {"severity": "high"}}).status == 200

    clear_key = "cfv-clear-replay-1"
    first = _call(
        world, "DELETE", target + "/severity", token=tokens["owner"], key=clear_key
    )
    assert first.status == 200, first.payload
    assert first.payload["changed"] is True
    replay = _call(
        world, "DELETE", target + "/severity", token=tokens["owner"], key=clear_key
    )
    assert replay.status == 200, replay.payload
    assert replay.payload == first.payload
    clear_events = [
        row
        for row in _raw(
            world,
            "SELECT action FROM field_events WHERE entity_type = 'issue' AND action IN"
            " ('set','clear') ORDER BY event_id",
        )
    ]
    assert [str(row["action"]) for row in clear_events] == ["set", "clear"]

    rewrote = _patch_fields(world, tokens, target, {"values": {"severity": "low"}})
    assert rewrote.status == 200, rewrote.payload
    assert rewrote.payload["fields"]["severity"]["revision"] == 1


def test_patch_replay_does_not_duplicate_events(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="severity")
    _select(world, tokens, ["severity"])
    _add_issue(world, "issue-patch-replay")
    target = "/v1/issues/issue-patch-replay/fields"
    key = "cfv-patch-replay-1"
    first = _patch_fields(world, tokens, target, {"values": {"severity": "high"}}, key=key)
    replay = _patch_fields(world, tokens, target, {"values": {"severity": "high"}}, key=key)
    assert first.status == 200 and replay.status == 200, (first.payload, replay.payload)
    assert replay.payload == first.payload
    assert len(_issue_fields_events(world, "issue.custom_field_changed")) == 1
    assert len(_raw(world, "SELECT 1 FROM field_events WHERE action = 'set'")) == 1


# ── 10. required_at：只对已选字段；reopen 不拦；默认值；append_task ──────────


def test_required_at_unselected_field_does_not_block(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="unselected", required_at="create")
    _select(world, tokens, [])
    created = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/issues",
        token=tokens["owner"],
        body={"title": "未选字段不拦"},
    )
    assert created.status == 201, created.payload


def test_reopen_is_not_blocked_by_required_at(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="closing", required_at="confirm")
    _select(world, tokens, ["closing"])
    _add_issue(world, "issue-reopen", status="resolved")
    reopened = _call(
        world,
        "POST",
        "/v1/issues/issue-reopen/transitions/reopen",
        token=tokens["owner"],
        body={"reason": "rework"},
    )
    assert reopened.status == 200, reopened.payload


def test_default_json_written_on_issue_create(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="severity", default_json="\"high\"")
    _select(world, tokens, ["severity"])
    created = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/issues",
        token=tokens["owner"],
        body={"title": "带默认字段"},
    )
    assert created.status == 201, created.payload
    assert created.payload["fields"] == {"severity": "high"}

    values = _raw(
        world, "SELECT value_json, source, revision FROM field_values WHERE entity_type = 'issue'"
    )
    assert len(values) == 1
    assert values[0]["value_json"] == "\"high\""
    assert values[0]["source"] == "manual" and int(values[0]["revision"]) == 1
    events = _raw(world, "SELECT action, source FROM field_events WHERE action = 'set'")
    assert len(events) == 1 and events[0]["source"] == "manual"


def test_append_task_with_custom_fields_and_required_rollback(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="effort", applies_to="task", value_type="integer", required_at="create")
    _select(world, tokens, ["effort"])
    _add_issue(world, "issue-append-task")

    missing = _call(
        world,
        "POST",
        "/v1/issues/issue-append-task/tasks",
        token=tokens["owner"],
        body={"title": "无必填字段的 Task"},
        key=f"cfv-append-{next(_SEQ)}",
    )
    assert missing.status == 400, missing.payload
    assert missing.payload["code"] == "field_required"
    assert missing.payload["details"]["missing_fields"] == ["effort"]
    assert _raw(world, "SELECT 1 FROM flow_tasks WHERE issue_id = 'issue-append-task'") == []

    ok = _call(
        world,
        "POST",
        "/v1/issues/issue-append-task/tasks",
        token=tokens["owner"],
        body={"title": "带字段的 Task", "custom_fields": {"effort": 5}},
        key=f"cfv-append-{next(_SEQ)}",
    )
    assert ok.status == 201, ok.payload
    assert ok.payload["fields"] == {"effort": 5}


def test_create_issue_bad_custom_field_rolls_back_everything(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="count", value_type="integer")
    _select(world, tokens, ["count"])
    bad = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/issues",
        token=tokens["owner"],
        body={"title": "坏字段值", "custom_fields": {"count": "not-int"}},
    )
    assert bad.status == 400, bad.payload
    assert bad.payload["code"] == "field_type_mismatch"
    assert _raw(world, "SELECT 1 FROM issues WHERE title = '坏字段值'") == []
    assert _raw(world, "SELECT 1 FROM field_values") == []


def test_include_fields_invalid_value_is_400(world: World):
    tokens = _seed(world)
    bad = _call(
        world,
        "GET",
        f"/v1/projects/{PRJ}/issues?include=everything",
        token=tokens["developer"],
    )
    assert bad.status == 400, bad.payload
    assert bad.payload["code"] == "invalid_argument"
    assert bad.payload["details"]["reason"] == "invalid_include"


# ── 11. 侧信道补漏：managers 字段的 history / 列表；required_at 的 resolve 与旁路 ──


def test_managers_visibility_hidden_from_history_and_list(world: World):
    """``visibility=managers`` 在 history / 列表 ``include=fields`` 两面同样按「不存在」处理。"""
    tokens = _seed(world)
    _create_field(world, tokens, key="budget", visibility="managers")
    _select(world, tokens, ["budget"])
    _add_issue(world, "issue-fv-16")
    _patch_fields(world, tokens, "/v1/issues/issue-fv-16/fields", {"values": {"budget": "42"}})

    hidden = _call(
        world,
        "GET",
        "/v1/issues/issue-fv-16/fields/budget/history",
        token=tokens["developer"],
    )
    assert hidden.status == 400, hidden.payload
    assert hidden.payload["code"] == "unknown_field"
    assert hidden.payload["details"]["reason"] == "unknown_field"

    visible = _call(
        world,
        "GET",
        "/v1/issues/issue-fv-16/fields/budget/history",
        token=tokens["owner"],
    )
    assert visible.status == 200, visible.payload
    assert [item["action"] for item in visible.payload["events"]] == ["set"]

    dev_list = _call(
        world,
        "GET",
        f"/v1/projects/{PRJ}/issues?include=fields",
        token=tokens["developer"],
    )
    assert dev_list.status == 200, dev_list.payload
    assert dev_list.payload["items"][0]["fields"] == {}

    owner_list = _call(
        world,
        "GET",
        f"/v1/projects/{PRJ}/issues?include=fields",
        token=tokens["owner"],
    )
    assert owner_list.status == 200, owner_list.payload
    assert owner_list.payload["items"][0]["fields"] == {"budget": "42"}


def test_required_at_resolve_blocks_then_succeeds(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="closing", required_at="resolve")
    _select(world, tokens, ["closing"])
    _add_issue(world, "issue-fv-17", status="in_progress")
    blocked = _call(
        world,
        "POST",
        "/v1/issues/issue-fv-17/transitions/resolve",
        token=tokens["owner"],
        body={},
        key=f"cfv-resolve-{next(_SEQ)}",
    )
    assert blocked.status == 400, blocked.payload
    assert blocked.payload["code"] == "field_required"
    assert blocked.payload["details"]["effect"] == "resolve"
    assert blocked.payload["details"]["missing_fields"] == ["closing"]
    rows = _raw(world, "SELECT status FROM issues WHERE id = 'issue-fv-17'")
    assert rows[0]["status"] == "in_progress"

    filled = _patch_fields(
        world,
        tokens,
        "/v1/issues/issue-fv-17/fields",
        {"values": {"closing": "done-note"}},
    )
    assert filled.status == 200, filled.payload
    ok = _call(
        world,
        "POST",
        "/v1/issues/issue-fv-17/transitions/resolve",
        token=tokens["owner"],
        body={},
        key=f"cfv-resolve-{next(_SEQ)}",
    )
    assert ok.status == 200, ok.payload


def test_status_correction_is_not_blocked_by_required_at(world: World):
    tokens = _seed(world)
    _create_field(world, tokens, key="closing", required_at="confirm")
    _select(world, tokens, ["closing"])
    _add_issue(world, "issue-fv-18", status="done")
    conn = sqlite3.connect(world.db_path)
    try:
        conn.execute("UPDATE issues SET reopen_count = 1 WHERE id = 'issue-fv-18'")
        conn.commit()
    finally:
        conn.close()
    corrected = _call(
        world,
        "POST",
        "/v1/issues/issue-fv-18/status-corrections",
        token=tokens["owner"],
        body={"target_status": "resolved", "reason": "状态纠错不被必填字段拦"},
    )
    assert corrected.status == 200, corrected.payload
    assert corrected.payload["status"] == "resolved"


# ── 12. 批量写值原子性（P1）：任一 key 校验失败 ⇒ 整批一行不落 ───────────────


def test_batch_type_error_leaves_no_partial_write(world: World):
    """批里排在后面的 key 类型错 ⇒ 400 且排在前面那个合法 key **什么都不留**。

    ⚠️ key 排序是判据的一部分：``_store_field_values`` 按 key 升序处理，所以合法 key
    必须排在非法 key **之前**（这里 ``alpha_string`` < ``zeta_integer``）—— 反过来说，
    如果合法 key 排在后面，旧实现也不会先落库，这条用例就失去了反证能力。
    """
    tokens = _seed(world)
    _create_field(world, tokens, key="alpha_string", value_type="string")
    _create_field(world, tokens, key="zeta_integer", value_type="integer")
    _select(world, tokens, ["alpha_string", "zeta_integer"])
    _add_issue(world, "issue-fv-atomic-1")
    target = "/v1/issues/issue-fv-atomic-1/fields"

    response = _patch_fields(
        world,
        tokens,
        target,
        {"values": {"alpha_string": "ok", "zeta_integer": "not-int"}},
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == "field_type_mismatch"
    assert response.payload["details"]["field_key"] == "zeta_integer"

    # 整笔一行不落：值行 / 值事件 / 领域事件 / 投影 revision
    assert _raw(world, "SELECT 1 FROM field_values") == []
    assert _raw(world, "SELECT 1 FROM field_events WHERE action IN ('set','clear')") == []
    assert _issue_fields_events(world, "issue.custom_field_changed") == []
    listed = _call(world, "GET", target, token=tokens["owner"])
    assert listed.status == 200, listed.payload
    assert listed.payload["fields"]["alpha_string"]["value"] is None
    assert listed.payload["fields"]["alpha_string"]["revision"] == 0
    assert listed.payload["fields"]["zeta_integer"]["value"] is None

    # 同一批里带 null（清除形态）同样在形状层被拒 ⇒ 一行不落
    null_rejected = _patch_fields(
        world,
        tokens,
        target,
        {"values": {"alpha_string": "ok", "zeta_integer": None}},
    )
    assert null_rejected.status == 400, null_rejected.payload
    assert null_rejected.payload["code"] == "field_value_not_allowed"
    assert _raw(world, "SELECT 1 FROM field_values") == []


def test_failed_batch_keeps_existing_value_revision_and_events(world: World):
    """已有值时批量后半段失败 ⇒ 旧值 / revision / 事件条数（含 ``clear`` 行）原样不变。"""
    tokens = _seed(world)
    field = _create_field(world, tokens, key="alpha_string", value_type="string")
    _create_field(world, tokens, key="zeta_integer", value_type="integer")
    _select(world, tokens, ["alpha_string", "zeta_integer"])
    _add_issue(world, "issue-fv-atomic-2")
    target = "/v1/issues/issue-fv-atomic-2/fields"

    first = _patch_fields(world, tokens, target, {"values": {"alpha_string": "old"}})
    assert first.status == 200, first.payload
    assert first.payload["fields"]["alpha_string"]["revision"] == 1

    def _snapshot() -> tuple[list[sqlite3.Row], int, int, int]:
        rows = _raw(
            world,
            "SELECT value_json, revision FROM field_values"
            " WHERE field_id = ? AND entity_type = 'issue' AND entity_id = 'issue-fv-atomic-2'",
            (field["field_id"],),
        )
        field_events = _raw(world, "SELECT 1 FROM field_events WHERE action IN ('set','clear')")
        domain_events = _issue_fields_events(world, "issue.custom_field_changed")
        issue_rows = _raw(world, "SELECT revision FROM issues WHERE id = 'issue-fv-atomic-2'")
        return rows, len(field_events), len(domain_events), int(issue_rows[0]["revision"])

    before = _snapshot()
    assert len(before[0]) == 1 and before[1] == 1 and before[2] == 1

    response = _patch_fields(
        world,
        tokens,
        target,
        {"values": {"alpha_string": "new", "zeta_integer": "not-int"}},
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == "field_type_mismatch"
    assert response.payload["details"]["field_key"] == "zeta_integer"

    after = _snapshot()
    assert [dict(row) for row in after[0]] == [dict(row) for row in before[0]]
    assert json.loads(after[0][0]["value_json"]) == "old"
    assert after[0][0]["revision"] == 1
    assert (after[1], after[2], after[3]) == (before[1], before[2], before[3])
    # 没有 delete 掉旧行、也没有新写事件
    domain_payload = json.loads(
        _issue_fields_events(world, "issue.custom_field_changed")[0]["payload_json"]
    )
    assert domain_payload["old_value"] is None
    assert domain_payload["new_value"] == "old"
    assert domain_payload["value_revision"] == 1


def test_failed_batch_leaves_no_partial_write_on_task_path(world: World):
    """Task 值写走同一 ``_store_field_values`` ⇒ 同样一行不落。"""
    tokens = _seed(world)
    _create_field(world, tokens, key="alpha_string", value_type="string", applies_to="task")
    _create_field(
        world, tokens, key="zeta_integer", value_type="integer", applies_to="task"
    )
    _select(world, tokens, ["alpha_string", "zeta_integer"])
    _add_issue(world, "issue-fv-atomic-3")
    world.add_phase("phase-fv-atomic-3", "issue-fv-atomic-3")
    world.add_task(
        "task-fv-atomic-3",
        phase_id="phase-fv-atomic-3",
        story_id="issue-fv-atomic-3",
        assignee=OWNER_UID,
    )
    target = "/v1/tasks/task-fv-atomic-3/fields"

    response = _patch_fields(
        world,
        tokens,
        target,
        {"values": {"alpha_string": "ok", "zeta_integer": "not-int"}},
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == "field_type_mismatch"

    assert _raw(world, "SELECT 1 FROM field_values WHERE entity_type = 'task'") == []
    assert _raw(world, "SELECT 1 FROM field_events WHERE action IN ('set','clear')") == []
    assert _issue_fields_events(world, "task.custom_field_changed") == []
    listed = _call(world, "GET", target, token=tokens["owner"])
    assert listed.status == 200, listed.payload
    assert listed.payload["fields"]["alpha_string"]["revision"] == 0


# ── 13. 值写鉴权动作是写类动作（P1）：只读 grant 的智能体不能写字段 ──────────

ACTING_AS = "X-Shepherd-Acting-As"
AGENT_UID = "uid-cfv-agent"


def _seed_for_value_write(
    world: World,
    *,
    grants: tuple[str, ...] = ("issue:read:owner",),
) -> dict[str, str]:
    """人类 owner 项目成员 + 该 owner 名下只持指定 grant 的智能体凭据。

    关掉夹具的「按角色补授权」（``grant_scopes_for_role = False``）：本组用例验的
    正是授权集合本身，夹具顺手补全 self 作用域会让「只读 grant」失去意义。
    """
    world.add_project(PRJ, name="字段值项目", project_key="CFV")
    world.grant_scopes_for_role = False
    owner_token = world.mint(OWNER_UID, kind="human", label="cfv-human-owner")
    world.add_member(OWNER_UID, "owner", project_id=PRJ)
    world.bind_agent(AGENT_UID, OWNER_UID, grants=grants)
    agent_token = world.mint(
        AGENT_UID, kind="agent", owner_uid=OWNER_UID, label="cfv-agent-owner"
    )
    return {"owner": owner_token, "agent": agent_token}


def _value_write_as_owner(
    world: World,
    method: str,
    target: str,
    *,
    token: str,
    body: dict[str, Any] | None = None,
):
    """以 ``acting_as=owner`` 身份维度（智能体凭据）发写请求。"""
    headers: dict[str, str] = {
        "Authorization": f"Bearer {token}",
        ACTING_AS: "owner",
        "Idempotency-Key": f"cfv-as-owner-{next(_SEQ)}",
    }
    payload = b""
    if body is not None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    return world.app.handle(method, target, headers, payload)


def test_agent_with_read_only_grant_cannot_patch_or_clear_issue_values(world: World):
    """只持 ``issue:read:owner`` 的智能体（``acting_as=owner`` / owner 项目角色）⇒ 403。

    旧实现用 ``action="issue:read"`` 做值写 bootstrap：grant 只查读作用域 ⇒ 通过，
    ``project_role=owner`` 让 ``field_values.can_edit`` 直接放行 ⇒ 只读 grant 也能写。
    """
    tokens = _seed_for_value_write(world, grants=("issue:read:owner",))
    _create_field(world, tokens, key="severity")
    _select(world, tokens, ["severity"])
    _add_issue(world, "issue-fv-grant-1")
    target = "/v1/issues/issue-fv-grant-1/fields"

    denied = _value_write_as_owner(
        world, "PATCH", target, token=tokens["agent"], body={"values": {"severity": "high"}}
    )
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "grant_missing"
    assert denied.payload["details"]["failed_level"] == "grant"

    denied_clear = _value_write_as_owner(
        world, "DELETE", f"{target}/severity", token=tokens["agent"]
    )
    assert denied_clear.status == 403, denied_clear.payload
    assert denied_clear.payload["code"] == "grant_missing"

    assert _raw(world, "SELECT 1 FROM field_values") == []
    assert _raw(world, "SELECT 1 FROM field_events WHERE action IN ('set','clear')") == []
    assert _issue_fields_events(world, "issue.custom_field_changed") == []

    # 同一 agent 补上写作用域（``issue:write:owner``）⇒ PATCH 与 DELETE 都能做
    world.bind_agent(
        AGENT_UID, OWNER_UID, grants=("issue:read:owner", "issue:write:owner")
    )
    allowed = _value_write_as_owner(
        world, "PATCH", target, token=tokens["agent"], body={"values": {"severity": "high"}}
    )
    assert allowed.status == 200, allowed.payload
    assert allowed.payload["fields"]["severity"]["value"] == "high"
    assert allowed.payload["fields"]["severity"]["revision"] == 1

    cleared = _value_write_as_owner(
        world, "DELETE", f"{target}/severity", token=tokens["agent"]
    )
    assert cleared.status == 200, cleared.payload
    assert cleared.payload["fields"]["severity"]["value"] is None
    assert _raw(world, "SELECT 1 FROM field_values") == []


def test_agent_with_read_only_grant_cannot_write_task_values(world: World):
    """Task 值写与 Issue 共用 ``_value_write_bootstrap`` ⇒ 同一判据。"""
    tokens = _seed_for_value_write(world, grants=("issue:read:owner",))
    _create_field(world, tokens, key="effort", applies_to="task", value_type="integer")
    _select(world, tokens, ["effort"])
    _add_issue(world, "issue-fv-grant-2")
    world.add_phase("phase-fv-grant-2", "issue-fv-grant-2")
    world.add_task(
        "task-fv-grant-2",
        phase_id="phase-fv-grant-2",
        story_id="issue-fv-grant-2",
        assignee=AGENT_UID,
    )
    target = "/v1/tasks/task-fv-grant-2/fields"

    denied = _value_write_as_owner(
        world, "PATCH", target, token=tokens["agent"], body={"values": {"effort": 3}}
    )
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "grant_missing"
    denied_clear = _value_write_as_owner(
        world, "DELETE", f"{target}/effort", token=tokens["agent"]
    )
    assert denied_clear.status == 403, denied_clear.payload
    assert denied_clear.payload["code"] == "grant_missing"
    assert _raw(world, "SELECT 1 FROM field_values WHERE entity_type = 'task'") == []
    assert _issue_fields_events(world, "task.custom_field_changed") == []

    world.bind_agent(
        AGENT_UID, OWNER_UID, grants=("issue:read:owner", "issue:write:owner")
    )
    allowed = _value_write_as_owner(
        world, "PATCH", target, token=tokens["agent"], body={"values": {"effort": 3}}
    )
    assert allowed.status == 200, allowed.payload
    assert allowed.payload["fields"]["effort"]["value"] == 3
    cleared = _value_write_as_owner(
        world, "DELETE", f"{target}/effort", token=tokens["agent"]
    )
    assert cleared.status == 200, cleared.payload


def test_human_reporter_in_editable_roles_can_still_write_values(world: World):
    """人类 reporter + 字段 ``editable_roles_json`` 含 reporter + 是 Issue/Task 责任人 ⇒ 仍可写。

    写类动作选 ``issue:comment``（最低角色 ``reporter``）而不是 ``issue:update``
    （最低角色 ``developer``）：后者会把 editable_roles 里显式给了 reporter 的配置
    一刀切拒掉。本用例就是那条口径的守卫。
    """
    world.add_project(PRJ, name="字段值项目", project_key="CFV")
    owner_token = world.mint(OWNER_UID, kind="human", label="cfv-human-owner")
    reporter_token = world.mint(REPORTER_UID, kind="human", label="cfv-human-reporter")
    world.add_member(OWNER_UID, "owner", project_id=PRJ)
    world.add_member(REPORTER_UID, "reporter", project_id=PRJ)
    tokens = {"owner": owner_token, "reporter": reporter_token}

    _create_field(world, tokens, key="severity", editable_roles=["reporter"])
    _create_field(
        world,
        tokens,
        key="effort",
        applies_to="task",
        value_type="integer",
        editable_roles=["reporter"],
    )
    _select(world, tokens, ["severity", "effort"])
    _add_issue(world, "issue-fv-human-1", owner=REPORTER_UID, assignee=REPORTER_UID)
    world.add_phase("phase-fv-human-1", "issue-fv-human-1")
    world.add_task(
        "task-fv-human-1",
        phase_id="phase-fv-human-1",
        story_id="issue-fv-human-1",
        assignee=REPORTER_UID,
    )

    issue_target = "/v1/issues/issue-fv-human-1/fields"
    ok_issue = _patch_fields(
        world,
        tokens,
        issue_target,
        {"values": {"severity": "high"}},
        token_name="reporter",
    )
    assert ok_issue.status == 200, ok_issue.payload
    assert ok_issue.payload["fields"]["severity"]["value"] == "high"
    cleared = _clear_field(
        world, tokens, f"{issue_target}/severity", token_name="reporter"
    )
    assert cleared.status == 200, cleared.payload

    task_target = "/v1/tasks/task-fv-human-1/fields"
    ok_task = _patch_fields(
        world, tokens, task_target, {"values": {"effort": 2}}, token_name="reporter"
    )
    assert ok_task.status == 200, ok_task.payload
    assert ok_task.payload["fields"]["effort"]["value"] == 2
