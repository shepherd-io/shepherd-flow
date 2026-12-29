"""0.6.0 · #407 M1c · 全局工作流配置 API（状态 / 角色 / 策略 / 预设 / 项目绑定）。

真源：#407 设计《可编辑的状态、角色与迁移策略》（§3–§8 / §11）与
``docs/contracts/api-v1.yaml`` 的 15 个 0.6.0 操作。

判据分五层：

1. **读面** —— ``GET /v1/workflow``（任意已认证调用者）返回状态 / 角色 / 预设 /
   策略目录；``GET /v1/issues/{issueId}/workflow`` 的 ``available_actions`` 与
   ``GET /v1/issues/{issueId}`` **同一真源**；坏配置 ⇒ 409 ``workflow_config_invalid``
   （fail closed，不回落更宽松默认）。
2. **状态目录** —— 内置不可删（400）；自定义新增 / 改 label / 删除必须
   ``migrate_to``（非 ``done`` 现存状态）：事务迁移存量 Issue（``issue.status_migrated``）、
   摘掉策略引用边（受影响策略 revision 递增）、状态软删。
3. **角色目录与预设** —— 内置不可删；自定义删除必须 ``unassign`` 或
   ``migrate`` + ``migrate_to_role``（禁止悬空策略引用）；预设按
   ``(business_line_key, role_key)`` 配置，创建 Issue 自动填充，显式传入优先，非成员失败。
4. **策略与绑定** —— 校验族（effect / 状态 / 角色 / ``allow_any_developer`` / 可达性）
   fail closed；内置默认策略只读；项目绑定优先级
   ``exact×exact > exact×* > *×exact > *×* > builtin``；Issue 创建落
   ``workflow_policy_key``，条件变化不静默换策略。
5. **权限 / 审计 / 幂等** —— ``workflow:manage``（maintainer / owner，含智能体）；
   developer / reporter 403；非成员 403（全局配置）/ 404（项目绑定）；
   所有写入 ``reason`` + ``If-Match`` + ``Idempotency-Key``；同值 ``changed=false``；
   ``workflow.*_changed`` / ``issue.status_migrated`` / ``issue.role_migrated`` 事件。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest
from _api_world import World

PRJ = "prj-wf"
OTHER_PRJ = "prj-wf-other"
BL = "ops-check"

OWNER_UID = "uid-owner"
MAINTAINER_UID = "uid-maint"
DEVELOPER_UID = "uid-dev"
REPORTER_UID = "uid-reporter"
OUTSIDER_UID = "uid-outsider"

STATUS_BODY = {"key": "triage", "label": "Triage", "category": "todo", "reason": "need triage"}
ROLE_BODY = {"key": "tester", "label": "Tester", "reason": "need tester"}


# ── 夹具与工具 ───────────────────────────────────────────────────────────────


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
    headers: dict[str, str] | None = None,
):
    merged: dict[str, str] = {}
    if token is not None:
        merged["Authorization"] = f"Bearer {token}"
    if rev is not None:
        merged["If-Match"] = f'"rev={rev}"'
    if key is not None:
        merged["Idempotency-Key"] = key
    merged.update(headers or {})
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload:
        merged["Content-Type"] = "application/json"
    return world.app.handle(method, target, merged, payload)


def _seed(world: World) -> dict[str, str]:
    """一个项目 + 五个主体（都是 agent 账号：设计 §6.2「含智能体」）。"""
    world.add_project(PRJ, name="工作流项目", project_key="WF")
    tokens = {
        "owner": world.mint(OWNER_UID, label="owner"),
        "maintainer": world.mint(MAINTAINER_UID, label="maint"),
        "developer": world.mint(DEVELOPER_UID, label="dev"),
        "reporter": world.mint(REPORTER_UID, label="reporter"),
        "outsider": world.mint(OUTSIDER_UID, label="outsider"),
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


def _exec(world: World, sql: str, params: tuple[Any, ...] = ()) -> None:
    conn = sqlite3.connect(world.db_path)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _events(world: World, action: str) -> list[sqlite3.Row]:
    return _raw(
        world,
        "SELECT action, resource_type, resource_id, actor_uid, payload_json FROM domain_events"
        " WHERE action = ? ORDER BY id",
        (action,),
    )


def _payload(row: sqlite3.Row) -> dict[str, Any]:
    return json.loads(row["payload_json"] or "{}")


def _policy(
    policy_key: str,
    *,
    name: str | None = None,
    initial_status: str = "open",
    transitions: list[dict[str, Any]] | None = None,
    extra_edges: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """一份合法的最小策略：open -> in_progress -> resolved -> done（含 confirm 链）。"""
    edges = transitions or [
        {
            "transition_key": f"{policy_key}_start",
            "from_status": "open",
            "to_status": "in_progress",
            "effect": "start",
            "allowed_roles": ["handler"],
        },
        {
            "transition_key": f"{policy_key}_resolve",
            "from_status": "in_progress",
            "to_status": "resolved",
            "effect": "resolve",
            "allowed_roles": ["handler"],
        },
        {
            "transition_key": f"{policy_key}_confirm",
            "from_status": "resolved",
            "to_status": "done",
            "effect": "confirm",
            "allowed_roles": ["issue_owner"],
        },
    ]
    edges = list(edges) + list(extra_edges or [])
    return {
        "policy_key": policy_key,
        "name": name or policy_key.title(),
        "initial_status": initial_status,
        "transitions": edges,
        "reason": "test policy",
    }


def _create_policy(world: World, token: str, body: dict[str, Any], key: str = "idem-policy-01"):
    response = _call(
        world, "POST", "/v1/workflow/policies", token=token, body=body, rev=0, key=key
    )
    assert response.status == 201, response.payload
    return response.payload


def _create_status(world: World, token: str, body: dict[str, Any], key: str = "idem-status-01"):
    response = _call(
        world, "POST", "/v1/workflow/statuses", token=token, body=body, rev=0, key=key
    )
    return response


def _create_issue(world: World, token: str, body: dict[str, Any], key: str = "idem-issue-01"):
    return _call(
        world, "POST", f"/v1/projects/{PRJ}/issues", token=token, body=body, key=key
    )


# ══════════════════════════════════════════════════════════════════════════
# ① 读面
# ══════════════════════════════════════════════════════════════════════════


def test_catalog_defaults_for_any_authenticated_caller(world: World):
    tokens = _seed(world)
    response = _call(world, "GET", "/v1/workflow", token=tokens["developer"])
    assert response.status == 200, response.payload
    payload = response.payload
    assert [s["key"] for s in payload["statuses"]] == [
        "open",
        "assigned",
        "in_progress",
        "resolved",
        "reviewed",
        "accepted",
        "reopen",
        "done",
    ]
    assert all(s["builtin"] for s in payload["statuses"])
    assert [r["key"] for r in payload["roles"]] == [
        "handler",
        "reviewer",
        "qa",
        "pm",
        "issue_owner",
    ]
    assert all(r["builtin"] for r in payload["roles"])
    assert payload["role_presets"] == []
    assert [p["policy_key"] for p in payload["policies"]] == ["default"]
    default = payload["policies"][0]
    assert default["builtin"] is True
    assert default["initial_status"] == "open"
    assert len(default["transitions"]) == 16


def test_catalog_requires_authentication(world: World):
    _seed(world)
    response = _call(world, "GET", "/v1/workflow")
    assert response.status == 401, response.payload
    assert response.payload["code"] == "unauthorized"


def test_issue_workflow_matches_issue_detail_actions(world: World):
    tokens = _seed(world)
    world.add_story("story-wf1", PRJ, status="open")
    response = _call(world, "GET", "/v1/issues/story-wf1/workflow", token=tokens["developer"])
    assert response.status == 200, response.payload
    payload = response.payload
    assert payload["issue_id"] == "story-wf1"
    assert payload["status"] == "open"
    assert payload["workflow_policy_key"] == "default"
    assert payload["policy"]["builtin"] is True
    assert payload["policy"]["transitions"]
    assert [t["transition_key"] for t in payload["available_transitions"]]
    assert all(t["from_status"] == "open" for t in payload["available_transitions"])

    detail = _call(world, "GET", "/v1/issues/story-wf1", token=tokens["developer"])
    assert detail.status == 200, detail.payload
    # 同一真源：读面的可用动作逐项一致（available_actions 不含授权结论）
    assert payload["available_actions"] == detail.payload["available_actions"]
    assert all("allowed_roles" not in item for item in payload["available_actions"])
    # 默认策略没有 effect=normal 边 ⇒ 读面逐项等于 0.5.4 词表
    assert all("custom" not in item for item in payload["available_actions"])
    assert [r["role_key"] for r in payload["roles"]] == []


def test_issue_workflow_hidden_from_outsider(world: World):
    tokens = _seed(world)
    world.add_story("story-wf2", PRJ, status="open")
    response = _call(world, "GET", "/v1/issues/story-wf2/workflow", token=tokens["outsider"])
    assert response.status == 404, response.payload
    assert response.payload["code"] == "story_not_found"


def test_issue_workflow_corrupt_policy_fails_closed(world: World):
    """坏配置读侧拒绝（409 workflow_config_invalid），不回落更宽松默认。"""
    tokens = _seed(world)
    world.add_story("story-wf3", PRJ, status="open")
    _exec(
        world,
        "UPDATE issues SET workflow_policy_key = 'ghost-policy' WHERE id = 'story-wf3'",
    )
    response = _call(world, "GET", "/v1/issues/story-wf3/workflow", token=tokens["developer"])
    assert response.status == 409, response.payload
    assert response.payload["code"] == "workflow_config_invalid"
    assert response.payload["details"]["reason"] == "policy_not_found"
    # 同一 Issue 的 available_actions（issue detail）也 fail closed：空清单（不承诺写不进去的动作）
    detail = _call(world, "GET", "/v1/issues/story-wf3", token=tokens["developer"])
    assert detail.status == 200, detail.payload
    assert detail.payload["available_actions"] == []


# ══════════════════════════════════════════════════════════════════════════
# ② 状态目录：新增 / 改 / 删（必须 migrate_to）
# ══════════════════════════════════════════════════════════════════════════


def test_create_custom_status(world: World):
    tokens = _seed(world)
    response = _create_status(world, tokens["maintainer"], STATUS_BODY)
    assert response.status == 201, response.payload
    assert response.payload["status"] == {
        "key": "triage",
        "label": "Triage",
        "category": "todo",
        "semantic": "",
        "builtin": False,
        "revision": 1,
    }
    assert response.payload["revision"] == 1
    assert response.payload["changed"] is True

    catalog = _call(world, "GET", "/v1/workflow", token=tokens["developer"]).payload
    assert "triage" in [s["key"] for s in catalog["statuses"]]

    events = _events(world, "workflow.status_changed")
    assert len(events) == 1
    payload = _payload(events[0])
    assert payload["operation"] == "create"
    assert payload["before"] is None
    assert payload["after"]["key"] == "triage"
    assert payload["revision"] == 1
    assert payload["actor"] == MAINTAINER_UID
    assert payload["reason"] == "need triage"


def test_workflow_write_requires_headers(world: World):
    tokens = _seed(world)
    response = _call(
        world, "POST", "/v1/workflow/statuses", token=tokens["maintainer"], body=STATUS_BODY,
        key="idem-hdr-01",
    )
    assert response.status == 400, response.payload
    assert response.payload["details"]["reason"] == "if_match_required"

    response = _call(
        world, "POST", "/v1/workflow/statuses", token=tokens["maintainer"], body=STATUS_BODY,
        rev=0,
    )
    assert response.status == 400, response.payload
    assert response.payload["details"]["reason"] == "idempotency_key_required"

    response = _call(
        world, "POST", "/v1/workflow/statuses", token=tokens["maintainer"], body=STATUS_BODY,
        rev=0, key="idem-hdr-02", headers={"If-Match": "rev=abc"},
    )
    assert response.status == 400, response.payload
    assert response.payload["details"]["reason"] == "if_match_invalid"
    assert _raw(world, "SELECT COUNT(*) AS n FROM workflow_statuses WHERE key = 'triage'")[0]["n"] == 0


def test_create_status_rejects_builtin_key(world: World):
    tokens = _seed(world)
    response = _create_status(
        world, tokens["maintainer"], dict(STATUS_BODY, key="open"), key="idem-status-02"
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_workflow_config"
    assert response.payload["details"]["reason"] == "builtin_status_immutable"


def test_create_status_rejects_done_category(world: World):
    tokens = _seed(world)
    response = _create_status(
        world, tokens["maintainer"], dict(STATUS_BODY, category="done"), key="idem-status-03"
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_workflow_config"


def test_create_status_duplicate_key_conflicts(world: World):
    tokens = _seed(world)
    assert _create_status(world, tokens["maintainer"], STATUS_BODY).status == 201
    response = _create_status(world, tokens["maintainer"], STATUS_BODY, key="idem-status-04")
    assert response.status == 409, response.payload
    assert response.payload["code"] == "version_conflict"
    assert response.payload["details"]["reason"] == "duplicate_key"


def test_create_status_idempotent_replay(world: World):
    tokens = _seed(world)
    first = _create_status(world, tokens["maintainer"], STATUS_BODY, key="idem-replay-01")
    assert first.status == 201
    replay = _create_status(world, tokens["maintainer"], STATUS_BODY, key="idem-replay-01")
    assert replay.status == 201, replay.payload
    assert replay.payload == first.payload
    assert _raw(world, "SELECT COUNT(*) AS n FROM workflow_statuses WHERE key = 'triage'")[0]["n"] == 1
    assert len(_events(world, "workflow.status_changed")) == 1


def test_update_custom_status_and_same_value_noop(world: World):
    tokens = _seed(world)
    assert _create_status(world, tokens["maintainer"], STATUS_BODY).status == 201
    response = _call(
        world,
        "PATCH",
        "/v1/workflow/statuses/triage",
        token=tokens["maintainer"],
        body={"label": "Triage queue", "category": "in_progress", "reason": "rename"},
        rev=1,
        key="idem-patch-01",
    )
    assert response.status == 200, response.payload
    assert response.payload["status"]["label"] == "Triage queue"
    assert response.payload["status"]["category"] == "in_progress"
    assert response.payload["revision"] == 2
    assert response.payload["changed"] is True

    noop = _call(
        world,
        "PATCH",
        "/v1/workflow/statuses/triage",
        token=tokens["maintainer"],
        body={"label": "Triage queue", "category": "in_progress", "reason": "again"},
        rev=2,
        key="idem-patch-02",
    )
    assert noop.status == 200, noop.payload
    assert noop.payload["changed"] is False
    assert noop.payload["revision"] == 2
    assert len(_events(world, "workflow.status_changed")) == 2  # create + update（noop 不写）

    stale = _call(
        world,
        "PATCH",
        "/v1/workflow/statuses/triage",
        token=tokens["maintainer"],
        body={"label": "Stale", "reason": "stale"},
        rev=1,
        key="idem-patch-03",
    )
    assert stale.status == 409, stale.payload
    assert stale.payload["code"] == "version_conflict"


def test_builtin_status_label_editable_category_not(world: World):
    tokens = _seed(world)
    response = _call(
        world,
        "PATCH",
        "/v1/workflow/statuses/open",
        token=tokens["maintainer"],
        body={"label": "Open (new)", "reason": "typo"},
        rev=1,
        key="idem-patch-04",
    )
    assert response.status == 200, response.payload
    assert response.payload["status"]["label"] == "Open (new)"
    assert response.payload["status"]["builtin"] is True

    bad = _call(
        world,
        "PATCH",
        "/v1/workflow/statuses/open",
        token=tokens["maintainer"],
        body={"category": "in_progress", "reason": "bad"},
        rev=2,
        key="idem-patch-05",
    )
    assert bad.status == 400, bad.payload
    assert bad.payload["code"] == "invalid_workflow_config"
    assert bad.payload["details"]["reason"] == "builtin_status_immutable"


def test_delete_status_requires_migrate_to(world: World):
    tokens = _seed(world)
    assert _create_status(world, tokens["maintainer"], STATUS_BODY).status == 201
    response = _call(
        world,
        "DELETE",
        "/v1/workflow/statuses/triage",
        token=tokens["maintainer"],
        body={"reason": "cleanup"},
        rev=1,
        key="idem-del-01",
    )
    assert response.status == 400, response.payload
    assert response.payload["details"]["reason"] == "migrate_to_required"


def test_delete_status_rejects_done_and_self_and_builtin(world: World):
    tokens = _seed(world)
    assert _create_status(world, tokens["maintainer"], STATUS_BODY).status == 201

    to_done = _call(
        world,
        "DELETE",
        "/v1/workflow/statuses/triage",
        token=tokens["maintainer"],
        body={"migrate_to": "done", "reason": "cleanup"},
        rev=1,
        key="idem-del-02",
    )
    assert to_done.status == 400, to_done.payload
    assert to_done.payload["details"]["reason"] == "migrate_to_done"

    to_self = _call(
        world,
        "DELETE",
        "/v1/workflow/statuses/triage",
        token=tokens["maintainer"],
        body={"migrate_to": "triage", "reason": "cleanup"},
        rev=1,
        key="idem-del-03",
    )
    assert to_self.status == 400, to_self.payload
    assert to_self.payload["details"]["reason"] == "migrate_to_self"

    builtin = _call(
        world,
        "DELETE",
        "/v1/workflow/statuses/reopen",
        token=tokens["maintainer"],
        body={"migrate_to": "open", "reason": "cleanup"},
        rev=1,
        key="idem-del-04",
    )
    assert builtin.status == 400, builtin.payload
    assert builtin.payload["details"]["reason"] == "builtin_status_immutable"
    # 都没落库
    assert _raw(world, "SELECT deleted_at_ms FROM workflow_statuses WHERE key = 'triage'")[0][0] is None


def _policy_with_triage(extra_edges: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """一份引用自定义状态 ``triage`` 的策略（删状态时摘掉这两条边后仍可达）。"""
    edges = [
        {
            "transition_key": "p1_triage_in",
            "from_status": "open",
            "to_status": "triage",
            "effect": "normal",
            "allowed_roles": ["handler"],
        },
        {
            "transition_key": "p1_triage_out",
            "from_status": "triage",
            "to_status": "in_progress",
            "effect": "start",
            "allowed_roles": ["handler"],
        },
    ]
    return _policy("p1", extra_edges=edges + list(extra_edges or []))


def test_delete_status_migrates_issues_and_prunes_policies(world: World):
    tokens = _seed(world)
    assert _create_status(world, tokens["maintainer"], STATUS_BODY).status == 201
    _create_policy(world, tokens["maintainer"], _policy_with_triage(), key="idem-policy-02")

    world.add_story("story-t1", PRJ, status="triage")
    world.add_story("story-t2", PRJ, status="triage")
    world.add_story("story-t3", PRJ, status="open")

    response = _call(
        world,
        "DELETE",
        "/v1/workflow/statuses/triage",
        token=tokens["maintainer"],
        body={"migrate_to": "open", "reason": "retire triage"},
        rev=1,
        key="idem-del-05",
    )
    assert response.status == 200, response.payload
    assert response.payload["deleted"] == "triage"
    assert response.payload["migrate_to"] == "open"
    assert response.payload["migrated_issues"] == 2
    assert response.payload["affected_policies"] == ["p1"]
    assert response.payload["revision"] == 2
    assert response.payload["changed"] is True

    # 存量 Issue 真的迁走了（未受影响的 Issue 不动）
    statuses = {
        row["id"]: row["status"]
        for row in _raw(world, "SELECT id, status FROM issues")
    }
    assert statuses["story-t1"] == "open"
    assert statuses["story-t2"] == "open"
    assert statuses["story-t3"] == "open"
    assert _raw(world, "SELECT COUNT(*) AS n FROM issues WHERE status = 'triage'")[0]["n"] == 0

    # 每个迁移 Issue 一条事件（带 from / to / reason / 操作人）
    migrated = _events(world, "issue.status_migrated")
    assert {row["resource_id"] for row in migrated} == {"story-t1", "story-t2"}
    payload = _payload(migrated[0])
    assert payload["from"] == "triage"
    assert payload["to"] == "open"
    assert payload["reason"] == "retire triage"
    assert payload["actor"] == MAINTAINER_UID
    assert payload["config_operation"] == "workflow.status_deleted"

    # 策略引用边摘掉 + revision 递增
    policy_rows = _raw(
        world,
        "SELECT revision, initial_status FROM workflow_policies WHERE policy_key = 'p1'",
    )
    assert policy_rows[0]["revision"] == 2
    remaining = [
        row["transition_key"]
        for row in _raw(
            world,
            "SELECT transition_key FROM workflow_transitions WHERE policy_key = 'p1'"
            " ORDER BY rowid",
        )
    ]
    assert "p1_triage_in" not in remaining
    assert "p1_triage_out" not in remaining
    assert remaining == ["p1_start", "p1_resolve", "p1_confirm"]
    policy_events = _events(world, "workflow.policy_changed")
    pruned = [row for row in policy_events if _payload(row)["operation"] == "transitions_pruned"]
    assert len(pruned) == 1
    assert _payload(pruned[0])["removed_status"] == "triage"
    assert _payload(pruned[0])["revision"] == 2

    # 状态软删 + 目录不再列出
    catalog = _call(world, "GET", "/v1/workflow", token=tokens["developer"]).payload
    assert "triage" not in [s["key"] for s in catalog["statuses"]]
    assert _raw(
        world, "SELECT deleted_at_ms FROM workflow_statuses WHERE key = 'triage'"
    )[0][0] is not None


def test_delete_status_in_use_as_initial_status_rejected(world: World):
    tokens = _seed(world)
    assert _create_status(world, tokens["maintainer"], STATUS_BODY).status == 201
    _create_policy(
        world,
        tokens["maintainer"],
        _policy(
            "p2",
            initial_status="triage",
            transitions=[
                {
                    "transition_key": "p2_start",
                    "from_status": "triage",
                    "to_status": "in_progress",
                    "effect": "start",
                    "allowed_roles": ["handler"],
                }
            ],
        ),
        key="idem-policy-03",
    )
    response = _call(
        world,
        "DELETE",
        "/v1/workflow/statuses/triage",
        token=tokens["maintainer"],
        body={"migrate_to": "open", "reason": "retire"},
        rev=1,
        key="idem-del-06",
    )
    assert response.status == 400, response.payload
    assert response.payload["details"]["reason"] == "status_initial_status_reference"


# ══════════════════════════════════════════════════════════════════════════
# ③ 自定义迁移（effect=normal）：读面暴露 + 写入口
# ══════════════════════════════════════════════════════════════════════════


def test_normal_transition_exposed_and_executable(world: World):
    tokens = _seed(world)
    assert _create_status(world, tokens["maintainer"], STATUS_BODY).status == 201
    assert (
        _create_status(
            world,
            tokens["maintainer"],
            dict(STATUS_BODY, key="triage2", label="Triage 2"),
            key="idem-status-05",
        ).status
        == 201
    )
    _create_policy(
        world,
        tokens["maintainer"],
        _policy_with_triage(
            extra_edges=[
                {
                    "transition_key": "p1_triage2_in",
                    "from_status": "open",
                    "to_status": "triage2",
                    "effect": "normal",
                    "allowed_roles": ["handler"],
                    "allow_any_developer": True,
                },
                {
                    "transition_key": "p1_triage2_out",
                    "from_status": "triage2",
                    "to_status": "in_progress",
                    "effect": "start",
                    "allowed_roles": ["handler"],
                },
            ]
        ),
        key="idem-policy-04",
    )

    world.add_story("story-n1", PRJ, status="open")
    _exec(world, "UPDATE issues SET workflow_policy_key = 'p1' WHERE id = 'story-n1'")

    view = _call(world, "GET", "/v1/issues/story-n1/workflow", token=tokens["developer"])
    assert view.status == 200, view.payload
    actions = {item["action"]: item for item in view.payload["available_actions"]}
    assert "p1_triage_in" in actions
    assert actions["p1_triage_in"]["to_status"] == "triage"
    assert actions["p1_triage_in"]["custom"] is True
    assert actions["p1_triage_in"]["effect"] == "normal"
    # 内置 start 动作仍在同一读面里
    assert "start" in actions
    detail = _call(world, "GET", "/v1/issues/story-n1", token=tokens["developer"])
    assert detail.payload["available_actions"] == view.payload["available_actions"]

    # 写入口：现有 /transitions/{actionKey} 接自定义 transition_key
    moved = _call(
        world,
        "POST",
        "/v1/issues/story-n1/transitions/p1_triage_in",
        token=tokens["maintainer"],
        body={"reason": "go triage"},
        key="idem-trans-01",
    )
    assert moved.status == 200, moved.payload
    assert moved.payload["status"] == "triage"
    assert moved.payload["previous_status"] == "open"
    assert moved.payload["transition_key"] == "p1_triage_in"
    assert _raw(world, "SELECT status FROM issues WHERE id = 'story-n1'")[0][0] == "triage"

    events = _events(world, "issue.transitioned")
    assert len(events) == 1
    payload = _payload(events[0])
    assert payload["from"] == "open"
    assert payload["to"] == "triage"
    assert payload["transition_key"] == "p1_triage_in"
    assert payload["policy_key"] == "p1"
    assert payload["reason"] == "go triage"

    # 自定义状态出来的边按内置 effect（start）执行，走现有 actionKey
    after_in = _call(world, "GET", "/v1/issues/story-n1/workflow", token=tokens["developer"])
    assert after_in.status == 200, after_in.payload
    actions_in = {item["action"]: item for item in after_in.payload["available_actions"]}
    assert "start" in actions_in
    assert actions_in["start"]["to_status"] == "in_progress"
    back = _call(
        world,
        "POST",
        "/v1/issues/story-n1/transitions/start",
        token=tokens["maintainer"],
        body={"reason": "back to work"},
        key="idem-trans-02",
    )
    assert back.status == 200, back.payload
    assert back.payload["status"] == "in_progress"
    assert _raw(world, "SELECT status FROM issues WHERE id = 'story-n1'")[0][0] == "in_progress"

    # 权限矩阵：developer 没有该 Issue 的 handler 角色 ⇒ 403（不越闸）
    world.add_story("story-n1b", PRJ, status="open")
    _exec(world, "UPDATE issues SET workflow_policy_key = 'p1' WHERE id = 'story-n1b'")
    denied = _call(
        world,
        "POST",
        "/v1/issues/story-n1b/transitions/p1_triage_in",
        token=tokens["developer"],
        body={"reason": "not mine"},
        key="idem-trans-04",
    )
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "forbidden_role"

    # allow_any_developer=true 的边：同项目任意 developer 可执行（只限该边本身）
    world.add_story("story-n1c", PRJ, status="open")
    _exec(world, "UPDATE issues SET workflow_policy_key = 'p1' WHERE id = 'story-n1c'")
    allowed = _call(
        world,
        "POST",
        "/v1/issues/story-n1c/transitions/p1_triage2_in",
        token=tokens["developer"],
        body={"reason": "any developer"},
        key="idem-trans-05",
    )
    assert allowed.status == 200, allowed.payload
    assert allowed.payload["status"] == "triage2"


def test_normal_transition_unknown_key_rejected(world: World):
    tokens = _seed(world)
    world.add_story("story-n2", PRJ, status="open")
    response = _call(
        world,
        "POST",
        "/v1/issues/story-n2/transitions/no_such_edge",
        token=tokens["maintainer"],
        body={"reason": "?"},
        key="idem-trans-03",
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_argument"
    assert response.payload["details"]["reason"] == "unknown_transition"


# ── ③-b 终态不可作为迁移源（0.6.1 · #436）──────────────────────────────────


def _terminal_edge(effect: str) -> dict[str, Any]:
    """一条「除 from_status=done 外全都合法」的边：目标状态按 effect 内核语义绑定。"""
    target = {
        "start": "in_progress",
        "resolve": "resolved",
        "review_pass": "reviewed",
        "qa_pass": "accepted",
        "confirm": "done",
        "reopen": "reopen",
        "normal": "triage",
    }[effect]
    edge = {
        "transition_key": f"done_out_{effect}",
        "from_status": "done",
        "to_status": target,
        "effect": effect,
        "allowed_roles": ["issue_owner"],
    }
    if effect == "reopen":
        edge["require_reason"] = True
    return edge


@pytest.mark.parametrize(
    "effect",
    ["start", "resolve", "review_pass", "qa_pass", "confirm", "reopen", "normal"],
)
def test_terminal_from_status_edge_rejected_for_every_effect(world: World, effect: str):
    """任何 effect 的 `from_status=done` 边都拒：`invalid_workflow_config` +
    `reason=terminal_from_status`，一行不落库（`done` 是唯一终态，不能被常规迁移改回）。"""
    tokens = _seed(world)
    assert _create_status(world, tokens["maintainer"], STATUS_BODY).status == 201

    created = _call(
        world,
        "POST",
        "/v1/workflow/policies",
        token=tokens["maintainer"],
        body=_policy("p1", extra_edges=[_terminal_edge(effect)]),
        rev=0,
        key=f"idem-bad-terminal-{effect}"[:60],
    )
    assert created.status == 400, created.payload
    assert created.payload["code"] == "invalid_workflow_config"
    assert created.payload["details"]["reason"] == "terminal_from_status"
    assert (
        _raw(world, "SELECT COUNT(*) AS n FROM workflow_policies WHERE policy_key = 'p1'")[0]["n"]
        == 0
    )
    assert _raw(
        world, "SELECT COUNT(*) AS n FROM workflow_transitions WHERE from_status = 'done'"
    )[0]["n"] == 0
    assert _events(world, "workflow.policy_changed") == []


def test_terminal_from_status_edge_rejected_on_update(world: World):
    """PATCH 整表替换同一套校验：带终态出边的更新被拒，策略保持原样（revision 不变）。"""
    tokens = _seed(world)
    assert _create_status(world, tokens["maintainer"], STATUS_BODY).status == 201
    _create_policy(world, tokens["maintainer"], _policy("p1"), key="idem-policy-t1")

    patched = _call(
        world,
        "PATCH",
        "/v1/workflow/policies/p1",
        token=tokens["maintainer"],
        body={
            "transitions": _policy("p1", extra_edges=[_terminal_edge("normal")])["transitions"],
            "reason": "add done edge",
        },
        rev=1,
        key="idem-policy-t2",
    )
    assert patched.status == 400, patched.payload
    assert patched.payload["code"] == "invalid_workflow_config"
    assert patched.payload["details"]["reason"] == "terminal_from_status"
    # 原策略一行未改：revision 仍是 1，仍只有三条默认边
    assert (
        _raw(world, "SELECT revision FROM workflow_policies WHERE policy_key = 'p1'")[0][0] == 1
    )
    keys = sorted(
        row["transition_key"]
        for row in _raw(
            world, "SELECT transition_key FROM workflow_transitions WHERE policy_key = 'p1'"
        )
    )
    assert keys == ["p1_confirm", "p1_resolve", "p1_start"]


def test_legacy_terminal_edge_is_refused_at_execution(world: World):
    """存量坏策略（手工改库塞进来的 `done` 出边）：执行时被终态守卫拒，绝不离开 `done`。

    写侧拦不住的手工改库边在运行期仍有写路径守卫：`already_terminal`（409），
    且不留 revision / 事件 / 状态脏数据。
    """
    tokens = _seed(world)
    assert _create_status(world, tokens["maintainer"], STATUS_BODY).status == 201
    _exec(
        world,
        "INSERT INTO workflow_policies"
        " (policy_key, name, initial_status, builtin, revision) VALUES ('legacy', 'Legacy', 'open', 0, 1)",
    )
    for tkey, src, dst, effect, roles in (
        ("legacy_start", "open", "in_progress", "start", ("handler",)),
        ("legacy_resolve", "in_progress", "resolved", "resolve", ("handler",)),
        ("legacy_confirm", "resolved", "done", "confirm", ("issue_owner",)),
        ("legacy_done_out", "done", "triage", "normal", ("issue_owner",)),
    ):
        _exec(
            world,
            "INSERT INTO workflow_transitions"
            " (policy_key, transition_key, from_status, to_status, effect,"
            "  allow_any_developer, require_reason) VALUES ('legacy', ?, ?, ?, ?, 0, 0)",
            (tkey, src, dst, effect),
        )
        for role in roles:
            _exec(
                world,
                "INSERT INTO workflow_transition_roles (policy_key, transition_key, role_key)"
                " VALUES ('legacy', ?, ?)",
                (tkey, role),
            )

    world.add_story("story-done-1", PRJ, status="done")
    _exec(world, "UPDATE issues SET workflow_policy_key = 'legacy' WHERE id = 'story-done-1'")
    before = _raw(world, "SELECT status, revision FROM issues WHERE id = 'story-done-1'")[0]

    response = _call(
        world,
        "POST",
        "/v1/issues/story-done-1/transitions/legacy_done_out",
        token=tokens["maintainer"],
        body={"reason": "move out of done"},
        key="idem-trans-terminal-01",
    )
    assert response.status == 409, response.payload
    assert response.payload["code"] == "already_terminal"

    after = _raw(world, "SELECT status, revision FROM issues WHERE id = 'story-done-1'")[0]
    assert after["status"] == "done"
    assert after["revision"] == before["revision"]
    assert _events(world, "issue.transitioned") == []


# ══════════════════════════════════════════════════════════════════════════
# ④ 角色目录：内置不可删 / 自定义删除必须 unassign 或 migrate
# ══════════════════════════════════════════════════════════════════════════


def test_create_and_update_custom_role(world: World):
    tokens = _seed(world)
    created = _call(
        world,
        "POST",
        "/v1/workflow/roles",
        token=tokens["maintainer"],
        body=dict(ROLE_BODY, business_line_key=BL),
        rev=0,
        key="idem-role-01",
    )
    assert created.status == 201, created.payload
    assert created.payload["role"] == {
        "key": "tester",
        "label": "Tester",
        "builtin": False,
        "business_line_key": BL,
        "revision": 1,
    }
    events = _events(world, "workflow.role_changed")
    assert len(events) == 1
    assert _payload(events[0])["operation"] == "create"

    updated = _call(
        world,
        "PATCH",
        "/v1/workflow/roles/tester",
        token=tokens["maintainer"],
        body={"label": "QA tester", "reason": "rename"},
        rev=1,
        key="idem-role-02",
    )
    assert updated.status == 200, updated.payload
    assert updated.payload["role"]["label"] == "QA tester"
    assert updated.payload["revision"] == 2
    assert updated.payload["changed"] is True

    noop = _call(
        world,
        "PATCH",
        "/v1/workflow/roles/tester",
        token=tokens["maintainer"],
        body={"label": "QA tester", "reason": "again"},
        rev=2,
        key="idem-role-03",
    )
    assert noop.status == 200, noop.payload
    assert noop.payload["changed"] is False


def test_create_role_rejects_builtin_key_and_unknown_business_line(world: World):
    tokens = _seed(world)
    builtin = _call(
        world,
        "POST",
        "/v1/workflow/roles",
        token=tokens["maintainer"],
        body=dict(ROLE_BODY, key="reviewer"),
        rev=0,
        key="idem-role-04",
    )
    assert builtin.status == 400, builtin.payload
    assert builtin.payload["details"]["reason"] == "builtin_role_immutable"

    unknown_bl = _call(
        world,
        "POST",
        "/v1/workflow/roles",
        token=tokens["maintainer"],
        body=dict(ROLE_BODY, business_line_key="no-such-line"),
        rev=0,
        key="idem-role-05",
    )
    assert unknown_bl.status == 400, unknown_bl.payload
    assert unknown_bl.payload["details"]["reason"] == "unknown_business_line"


def test_delete_builtin_role_rejected(world: World):
    tokens = _seed(world)
    response = _call(
        world,
        "DELETE",
        "/v1/workflow/roles/pm",
        token=tokens["maintainer"],
        body={"mode": "unassign", "reason": "cleanup"},
        rev=1,
        key="idem-role-06",
    )
    assert response.status == 400, response.payload
    assert response.payload["details"]["reason"] == "builtin_role_immutable"


def test_delete_role_in_use_requires_explicit_mode_and_migrates(world: World):
    tokens = _seed(world)
    assert (
        _call(
            world,
            "POST",
            "/v1/workflow/roles",
            token=tokens["maintainer"],
            body=ROLE_BODY,
            rev=0,
            key="idem-role-07",
        ).status
        == 201
    )
    # 策略引用该角色 + Issue 角色分配 + 角色预设
    _create_policy(
        world,
        tokens["maintainer"],
        _policy(
            "p3",
            transitions=[
                {
                    "transition_key": "p3_start",
                    "from_status": "open",
                    "to_status": "in_progress",
                    "effect": "start",
                    "allowed_roles": ["handler", "tester"],
                }
            ],
        ),
        key="idem-policy-05",
    )
    world.add_story("story-r1", PRJ, status="open")
    _exec(
        world,
        "INSERT INTO issue_roles (issue_id, role_key, assignee_uid, source, assigned_by,"
        " assigned_at_ms) VALUES ('story-r1', 'tester', ?, 'explicit', 'test', 1)",
        (DEVELOPER_UID,),
    )
    preset = _call(
        world,
        "PUT",
        f"/v1/workflow/role-presets/{BL}/tester",
        token=tokens["maintainer"],
        body={"assignee_uid": DEVELOPER_UID, "reason": "preset tester"},
        rev=0,
        key="idem-preset-01",
    )
    assert preset.status == 200, preset.payload

    # 不给 mode ⇒ 400 role_in_use（不静默删掉责任）
    in_use = _call(
        world,
        "DELETE",
        "/v1/workflow/roles/tester",
        token=tokens["maintainer"],
        body={"reason": "retire tester"},
        rev=1,
        key="idem-role-08",
    )
    assert in_use.status == 400, in_use.payload
    assert in_use.payload["details"]["reason"] == "role_in_use"

    # unassign 但不能悬空策略引用
    dangling = _call(
        world,
        "DELETE",
        "/v1/workflow/roles/tester",
        token=tokens["maintainer"],
        body={"mode": "unassign", "reason": "retire tester"},
        rev=1,
        key="idem-role-09",
    )
    assert dangling.status == 400, dangling.payload
    assert dangling.payload["details"]["reason"] == "role_referenced_by_policy"

    # migrate 缺目标 / 目标是自己 / 目标不存在
    for body, reason, key in (
        ({"mode": "migrate", "reason": "x"}, "migrate_to_role_required", "idem-role-10"),
        (
            {"mode": "migrate", "migrate_to_role": "tester", "reason": "x"},
            "migrate_to_self",
            "idem-role-11",
        ),
        (
            {"mode": "migrate", "migrate_to_role": "ghost", "reason": "x"},
            "unknown_migrate_to_role",
            "idem-role-12",
        ),
    ):
        bad = _call(
            world,
            "DELETE",
            "/v1/workflow/roles/tester",
            token=tokens["maintainer"],
            body=body,
            rev=1,
            key=key,
        )
        assert bad.status == 400, (reason, bad.payload)
        assert bad.payload["details"]["reason"] == reason

    # migrate 到 qa：策略引用改写、Issue 分配改写、预设删除
    migrated = _call(
        world,
        "DELETE",
        "/v1/workflow/roles/tester",
        token=tokens["maintainer"],
        body={"mode": "migrate", "migrate_to_role": "qa", "reason": "merge into qa"},
        rev=1,
        key="idem-role-13",
    )
    assert migrated.status == 200, migrated.payload
    assert migrated.payload["deleted"] == "tester"
    assert migrated.payload["mode"] == "migrate"
    assert migrated.payload["migrate_to_role"] == "qa"
    assert migrated.payload["migrated_issues"] == 1
    assert migrated.payload["removed_presets"] == 1
    assert migrated.payload["affected_policies"] == ["p3"]

    # 策略引用改写 + revision 递增
    assert _raw(
        world,
        "SELECT role_key FROM workflow_transition_roles WHERE policy_key = 'p3'"
        " AND transition_key = 'p3_start' ORDER BY rowid",
    )[0]["role_key"] in ("handler", "qa")
    roles = [
        row["role_key"]
        for row in _raw(
            world,
            "SELECT role_key FROM workflow_transition_roles WHERE policy_key = 'p3'"
            " AND transition_key = 'p3_start'",
        )
    ]
    assert "tester" not in roles
    assert "qa" in roles
    assert _raw(
        world, "SELECT revision FROM workflow_policies WHERE policy_key = 'p3'"
    )[0]["revision"] == 2

    # Issue 分配改写到 qa + 事件
    assert _raw(
        world, "SELECT role_key FROM issue_roles WHERE issue_id = 'story-r1'"
    )[0]["role_key"] == "qa"
    cleared_events = _events(world, "issue.role_migrated")
    assert len(cleared_events) == 1
    assert _payload(cleared_events[0])["to_role"] == "qa"
    assert _payload(cleared_events[0])["role"] == "tester"

    # 角色软删 + 预设删除 + 目录不再列出
    assert _raw(world, "SELECT deleted_at_ms FROM workflow_roles WHERE key = 'tester'")[0][0] is not None
    assert _raw(world, "SELECT COUNT(*) AS n FROM workflow_role_presets WHERE role_key = 'tester'")[0]["n"] == 0
    catalog = _call(world, "GET", "/v1/workflow", token=tokens["developer"]).payload
    assert "tester" not in [r["key"] for r in catalog["roles"]]


def test_delete_unused_role_with_unassign(world: World):
    tokens = _seed(world)
    assert (
        _call(
            world,
            "POST",
            "/v1/workflow/roles",
            token=tokens["maintainer"],
            body=ROLE_BODY,
            rev=0,
            key="idem-role-14",
        ).status
        == 201
    )
    world.add_story("story-r2", PRJ, status="open")
    _exec(
        world,
        "INSERT INTO issue_roles (issue_id, role_key, assignee_uid, source, assigned_by,"
        " assigned_at_ms) VALUES ('story-r2', 'tester', ?, 'explicit', 'test', 1)",
        (DEVELOPER_UID,),
    )
    response = _call(
        world,
        "DELETE",
        "/v1/workflow/roles/tester",
        token=tokens["maintainer"],
        body={"mode": "unassign", "reason": "drop tester"},
        rev=1,
        key="idem-role-15",
    )
    assert response.status == 200, response.payload
    assert response.payload["migrated_issues"] == 1
    assert response.payload["migrate_to_role"] == ""
    assert _raw(
        world, "SELECT COUNT(*) AS n FROM issue_roles WHERE issue_id = 'story-r2'"
    )[0]["n"] == 0
    cleared = _events(world, "issue.role_cleared")
    assert len(cleared) == 1
    assert _payload(cleared[0])["role"] == "tester"
    assert _payload(cleared[0])["to_role"] == ""


# ══════════════════════════════════════════════════════════════════════════
# ⑤ 策略：校验族 / 内置只读 / 改策略
# ══════════════════════════════════════════════════════════════════════════


def test_create_policy_and_catalog(world: World):
    tokens = _seed(world)
    payload = _create_policy(world, tokens["maintainer"], _policy("p1"), key="idem-policy-06")
    assert payload["policy"]["policy_key"] == "p1"
    assert payload["policy"]["builtin"] is False
    assert payload["policy"]["initial_status"] == "open"
    assert len(payload["policy"]["transitions"]) == 3
    assert payload["revision"] == 1

    catalog = _call(world, "GET", "/v1/workflow", token=tokens["developer"]).payload
    assert [p["policy_key"] for p in catalog["policies"]] == ["default", "p1"]
    events = _events(world, "workflow.policy_changed")
    assert len(events) == 1
    event = _payload(events[0])
    assert event["operation"] == "create"
    assert event["before"] is None
    assert event["after"]["policy_key"] == "p1"
    assert event["actor"] == MAINTAINER_UID


def _bad_policy_cases() -> list[tuple[str, dict[str, Any]]]:
    def edge(**over: Any) -> dict[str, Any]:
        base = {
            "transition_key": "x_start",
            "from_status": "open",
            "to_status": "in_progress",
            "effect": "start",
            "allowed_roles": ["handler"],
        }
        base.update(over)
        return base

    return [
        ("empty_transitions", {"transitions": []}),
        ("unknown_effect", {"transitions": [edge(effect="teleport")]}),
        (
            "effect_target_mismatch",
            {"transitions": [edge(to_status="resolved", effect="start")]},
        ),
        (
            "normal_to_builtin",
            {"transitions": [edge(to_status="in_progress", effect="normal")]},
        ),
        (
            "unknown_role",
            {"transitions": [edge(allowed_roles=["ghost-role"])]},
        ),
        (
            "unknown_status",
            {"transitions": [edge(to_status="nonexistent")]},
        ),
        (
            "duplicate_pair",
            {
                "transitions": [
                    edge(),
                    edge(transition_key="x_start_2", effect="normal"),
                ]
            },
        ),
        (
            "reopen_requires_reason",
            {
                "transitions": [
                    edge(),
                    edge(
                        transition_key="x_reopen",
                        from_status="in_progress",
                        to_status="reopen",
                        effect="reopen",
                        allowed_roles=["reviewer"],
                    ),
                ]
            },
        ),
        (
            "unknown_transition_field",
            {"transitions": [edge(extra_field=True)]},
        ),
        (
            "unreachable_status",
            {
                "transitions": [
                    edge(),
                    edge(
                        transition_key="orphan",
                        from_status="resolved",
                        to_status="done",
                        effect="confirm",
                        allowed_roles=["issue_owner"],
                    ),
                ]
            },
        ),
    ]


@pytest.mark.parametrize("reason,overrides", _bad_policy_cases())
def test_policy_validation_fails_closed(world: World, reason: str, overrides: dict[str, Any]):
    tokens = _seed(world)
    body = _policy("p1")
    if "transitions" in overrides:
        body["transitions"] = overrides["transitions"]
    response = _call(
        world,
        "POST",
        "/v1/workflow/policies",
        token=tokens["maintainer"],
        body=body,
        rev=0,
        key=f"idem-bad-{reason}"[:60],
    )
    assert response.status == 400, (reason, response.payload)
    assert response.payload["code"] == "invalid_workflow_config"
    # 一行都没落库（fail closed）
    assert _raw(world, "SELECT COUNT(*) AS n FROM workflow_policies WHERE policy_key = 'p1'")[0]["n"] == 0
    assert _events(world, "workflow.policy_changed") == []


def test_builtin_policy_is_read_only(world: World):
    tokens = _seed(world)
    patch = _call(
        world,
        "PATCH",
        "/v1/workflow/policies/default",
        token=tokens["maintainer"],
        body={"name": "Hijacked", "reason": "rename"},
        rev=1,
        key="idem-policy-07",
    )
    assert patch.status == 400, patch.payload
    assert patch.payload["details"]["reason"] == "builtin_policy_immutable"

    create = _call(
        world,
        "POST",
        "/v1/workflow/policies",
        token=tokens["maintainer"],
        body=_policy("default"),
        rev=0,
        key="idem-policy-08",
    )
    assert create.status == 400, create.payload
    assert create.payload["details"]["reason"] == "builtin_policy_immutable"
    assert _raw(
        world, "SELECT name FROM workflow_policies WHERE policy_key = 'default'"
    )[0]["name"] == "Default"


def test_update_policy_noop_and_revision(world: World):
    tokens = _seed(world)
    _create_policy(world, tokens["maintainer"], _policy("p1"), key="idem-policy-09")

    renamed = _call(
        world,
        "PATCH",
        "/v1/workflow/policies/p1",
        token=tokens["maintainer"],
        body={"name": "P1 Renamed", "reason": "rename"},
        rev=1,
        key="idem-policy-10",
    )
    assert renamed.status == 200, renamed.payload
    assert renamed.payload["policy"]["name"] == "P1 Renamed"
    assert renamed.payload["revision"] == 2
    assert renamed.payload["changed"] is True

    noop = _call(
        world,
        "PATCH",
        "/v1/workflow/policies/p1",
        token=tokens["maintainer"],
        body={"name": "P1 Renamed", "reason": "again"},
        rev=2,
        key="idem-policy-11",
    )
    assert noop.status == 200, noop.payload
    assert noop.payload["changed"] is False
    assert noop.payload["revision"] == 2

    # transitions 整表替换（换成 2 条仍然可达的边）
    replaced = _call(
        world,
        "PATCH",
        "/v1/workflow/policies/p1",
        token=tokens["maintainer"],
        body={
            "transitions": [
                {
                    "transition_key": "p1_start",
                    "from_status": "open",
                    "to_status": "in_progress",
                    "effect": "start",
                    "allowed_roles": ["handler"],
                },
                {
                    "transition_key": "p1_resolve",
                    "from_status": "in_progress",
                    "to_status": "resolved",
                    "effect": "resolve",
                    "allowed_roles": ["handler"],
                },
            ],
            "reason": "shrink",
        },
        rev=2,
        key="idem-policy-12",
    )
    assert replaced.status == 200, replaced.payload
    assert replaced.payload["revision"] == 3
    assert [t["transition_key"] for t in replaced.payload["policy"]["transitions"]] == [
        "p1_start",
        "p1_resolve",
    ]
    assert len(_events(world, "workflow.policy_changed")) == 3

    missing = _call(
        world,
        "PATCH",
        "/v1/workflow/policies/nope",
        token=tokens["maintainer"],
        body={"name": "x", "reason": "x"},
        rev=1,
        key="idem-policy-13",
    )
    assert missing.status == 404, missing.payload
    assert missing.payload["code"] == "workflow_not_found"


# ══════════════════════════════════════════════════════════════════════════
# ⑥ 项目绑定 + Issue 创建（优先级 / 落 policy / 不静默换策略）
# ══════════════════════════════════════════════════════════════════════════


def _bind(
    world: World,
    token: str,
    *,
    issue_type: str | None = "story",
    business_line_key: str | None = BL,
    policy_key: str,
    rev: int = 0,
    key: str,
    project_id: str = PRJ,
    reason: str = "bind policy",
):
    body: dict[str, Any] = {"policy_key": policy_key, "reason": reason}
    if issue_type is not None:
        body["issue_type"] = issue_type
    if business_line_key is not None:
        body["business_line_key"] = business_line_key
    return _call(
        world,
        "PUT",
        f"/v1/projects/{project_id}/workflow-bindings",
        token=token,
        body=body,
        rev=rev,
        key=key,
    )


def test_binding_priority_and_issue_creation(world: World):
    tokens = _seed(world)
    for index, key in enumerate(("p1", "p2", "p3"), start=1):
        _create_policy(world, tokens["maintainer"], _policy(key), key=f"idem-policy-b{index}")

    exact = _bind(world, tokens["maintainer"], policy_key="p1", key="idem-bind-01")
    assert exact.status == 200, exact.payload
    assert exact.payload["binding"]["policy_key"] == "p1"
    assert exact.payload["binding"]["issue_type"] == "story"
    assert exact.payload["binding"]["business_line_key"] == BL
    assert exact.payload["changed"] is True
    assert exact.payload["revision"] == 1

    type_wild = _bind(
        world, tokens["maintainer"], issue_type="story", business_line_key="*",
        policy_key="p2", key="idem-bind-02",
    )
    assert type_wild.status == 200, type_wild.payload
    line_wild = _bind(
        world, tokens["maintainer"], issue_type="*", business_line_key=BL,
        policy_key="p3", key="idem-bind-03",
    )
    assert line_wild.status == 200, line_wild.payload

    # 读取绑定清单（成员可读，按 issue_type → business_line_key 排序）
    listing = _call(
        world, "GET", f"/v1/projects/{PRJ}/workflow-bindings", token=tokens["developer"]
    )
    assert listing.status == 200, listing.payload
    assert listing.payload["project_id"] == PRJ
    assert len(listing.payload["bindings"]) == 3

    # exact×exact 胜出
    story_bl = _create_issue(
        world,
        tokens["reporter"],
        {"title": "精确 Story", "type": "story", "business_line_key": BL},
        key="idem-issue-p1",
    )
    assert story_bl.status == 201, story_bl.payload
    assert story_bl.payload["workflow_policy_key"] == "p1"

    # bug × ops-check ⇒ *×exact（p3）
    bug_bl = _create_issue(
        world,
        tokens["reporter"],
        {"title": "缺陷", "type": "bug", "business_line_key": BL},
        key="idem-issue-p2",
    )
    assert bug_bl.status == 201, bug_bl.payload
    assert bug_bl.payload["workflow_policy_key"] == "p3"

    # story 未分类 ⇒ exact×*（p2）
    story_only = _create_issue(
        world,
        tokens["reporter"],
        {"title": "纯 Story"},
        key="idem-issue-p3",
    )
    assert story_only.status == 201, story_only.payload
    assert story_only.payload["workflow_policy_key"] == "p2"

    # bug 未分类 ⇒ 没有匹配 ⇒ 内置 default
    bug_only = _create_issue(
        world,
        tokens["reporter"],
        {"title": "纯缺陷", "type": "bug"},
        key="idem-issue-p4",
    )
    assert bug_only.status == 201, bug_only.payload
    assert bug_only.payload["workflow_policy_key"] == "default"

    # 条件变化不静默换策略：把 exact 绑定改到 p2 后再看老 Issue 仍是 p1
    rebind = _bind(
        world, tokens["maintainer"], policy_key="p2", rev=1, key="idem-bind-04"
    )
    assert rebind.status == 200, rebind.payload
    assert rebind.payload["revision"] == 2
    first_id = story_bl.payload["issue_id"]
    assert _raw(
        world, "SELECT workflow_policy_key FROM issues WHERE id = ?", (first_id,)
    )[0][0] == "p1"
    view = _call(world, "GET", f"/v1/issues/{first_id}/workflow", token=tokens["developer"])
    assert view.status == 200, view.payload
    assert view.payload["workflow_policy_key"] == "p1"


def test_binding_same_value_changed_false(world: World):
    tokens = _seed(world)
    _create_policy(world, tokens["maintainer"], _policy("p1"), key="idem-policy-c1")
    first = _bind(world, tokens["maintainer"], policy_key="p1", key="idem-bind-05")
    assert first.status == 200, first.payload
    again = _bind(world, tokens["maintainer"], policy_key="p1", rev=1, key="idem-bind-06")
    assert again.status == 200, again.payload
    assert again.payload["changed"] is False
    assert again.payload["revision"] == 1
    assert len(_events(world, "workflow.binding_changed")) == 1


def test_binding_validation_and_permissions(world: World):
    tokens = _seed(world)
    _create_policy(world, tokens["maintainer"], _policy("p1"), key="idem-policy-c2")

    unknown_policy = _bind(
        world, tokens["maintainer"], policy_key="ghost", key="idem-bind-07"
    )
    assert unknown_policy.status == 400, unknown_policy.payload
    assert unknown_policy.payload["code"] == "invalid_workflow_config"
    assert unknown_policy.payload["details"]["reason"] == "unknown_policy"

    bad_type = _bind(
        world, tokens["maintainer"], issue_type="epic", policy_key="p1", key="idem-bind-08"
    )
    assert bad_type.status == 400, bad_type.payload
    assert bad_type.payload["details"]["reason"] == "invalid_issue_type"

    unknown_bl = _bind(
        world, tokens["maintainer"], business_line_key="no-such-line", policy_key="p1",
        key="idem-bind-09",
    )
    assert unknown_bl.status == 400, unknown_bl.payload
    assert unknown_bl.payload["details"]["reason"] == "unknown_business_line"

    # developer 角色不足 ⇒ 403；非成员 ⇒ 404（项目绑定是项目级动作，不区分存在性）
    dev = _bind(world, tokens["developer"], policy_key="p1", key="idem-bind-10")
    assert dev.status == 403, dev.payload
    assert dev.payload["code"] == "forbidden_role"
    outsider = _bind(world, tokens["outsider"], policy_key="p1", key="idem-bind-11")
    assert outsider.status == 404, outsider.payload
    assert outsider.payload["code"] == "project_not_found"

    # owner 也能写
    owner = _bind(world, tokens["owner"], policy_key="p1", key="idem-bind-12")
    assert owner.status == 200, owner.payload

    # 绑定清单可见性同项目读：非成员 404
    hidden = _call(
        world, "GET", f"/v1/projects/{PRJ}/workflow-bindings", token=tokens["outsider"]
    )
    assert hidden.status == 404, hidden.payload


# ══════════════════════════════════════════════════════════════════════════
# ⑦ 角色预设：自动填充 / 显式优先 / 非成员失败
# ══════════════════════════════════════════════════════════════════════════


def test_role_preset_autofills_issue_roles_and_explicit_wins(world: World):
    tokens = _seed(world)
    preset = _call(
        world,
        "PUT",
        f"/v1/workflow/role-presets/{BL}/reviewer",
        token=tokens["maintainer"],
        body={"assignee_uid": DEVELOPER_UID, "reason": "default reviewer"},
        rev=0,
        key="idem-preset-02",
    )
    assert preset.status == 200, preset.payload
    assert preset.payload["role_preset"]["role_key"] == "reviewer"
    assert preset.payload["role_preset"]["assignee_uid"] == DEVELOPER_UID
    assert preset.payload["revision"] == 1
    assert preset.payload["changed"] is True

    noop = _call(
        world,
        "PUT",
        f"/v1/workflow/role-presets/{BL}/reviewer",
        token=tokens["maintainer"],
        body={"assignee_uid": DEVELOPER_UID, "reason": "again"},
        rev=1,
        key="idem-preset-03",
    )
    assert noop.status == 200, noop.payload
    assert noop.payload["changed"] is False

    # 预设自动填充
    auto = _create_issue(
        world,
        tokens["reporter"],
        {"title": "带业务线", "business_line_key": BL},
        key="idem-issue-r1",
    )
    assert auto.status == 201, auto.payload
    assert auto.payload["roles"]["reviewer"] == DEVELOPER_UID
    assert _raw(
        world, "SELECT reviewer_uid FROM issues WHERE id = ?", (auto.payload["issue_id"],)
    )[0][0] == DEVELOPER_UID
    view = _call(
        world, "GET", f"/v1/issues/{auto.payload['issue_id']}/workflow", token=tokens["developer"]
    )
    assert view.status == 200, view.payload
    auto_roles = {item["role_key"]: item for item in view.payload["roles"]}
    assert auto_roles["reviewer"]["assignee_uid"] == DEVELOPER_UID
    assert auto_roles["reviewer"]["source"] == "preset"

    # 显式传入优先
    explicit = _create_issue(
        world,
        tokens["reporter"],
        {
            "title": "显式审阅人",
            "business_line_key": BL,
            "roles": {"reviewer": MAINTAINER_UID},
        },
        key="idem-issue-r2",
    )
    assert explicit.status == 201, explicit.payload
    assert explicit.payload["roles"]["reviewer"] == MAINTAINER_UID
    assert _raw(
        world, "SELECT reviewer_uid FROM issues WHERE id = ?", (explicit.payload["issue_id"],)
    )[0][0] == MAINTAINER_UID
    view2 = _call(
        world, "GET", f"/v1/issues/{explicit.payload['issue_id']}/workflow", token=tokens["developer"]
    )
    assert view2.status == 200, view2.payload
    explicit_roles = {item["role_key"]: item for item in view2.payload["roles"]}
    assert explicit_roles["reviewer"]["assignee_uid"] == MAINTAINER_UID
    assert explicit_roles["reviewer"]["source"] == "explicit"


def test_role_preset_requires_project_member(world: World):
    tokens = _seed(world)
    response = _call(
        world,
        "PUT",
        f"/v1/workflow/role-presets/{BL}/reviewer",
        token=tokens["maintainer"],
        body={"assignee_uid": OUTSIDER_UID, "reason": "not a member"},
        rev=0,
        key="idem-preset-04",
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_workflow_config"
    assert response.payload["details"]["reason"] == "preset_member_required"
    assert _raw(world, "SELECT COUNT(*) AS n FROM workflow_role_presets")[0]["n"] == 0


def test_role_preset_unknown_role_and_wildcard_business_line(world: World):
    tokens = _seed(world)
    unknown_role = _call(
        world,
        "PUT",
        f"/v1/workflow/role-presets/{BL}/ghost",
        token=tokens["maintainer"],
        body={"assignee_uid": DEVELOPER_UID, "reason": "x"},
        rev=0,
        key="idem-preset-05",
    )
    assert unknown_role.status == 404, unknown_role.payload
    assert unknown_role.payload["code"] == "workflow_not_found"

    wildcard = _call(
        world,
        "PUT",
        "/v1/workflow/role-presets/*/reviewer",
        token=tokens["maintainer"],
        body={"assignee_uid": DEVELOPER_UID, "reason": "x"},
        rev=0,
        key="idem-preset-06",
    )
    assert wildcard.status == 400, wildcard.payload
    assert wildcard.payload["details"]["reason"] == "invalid_business_line_key"


def test_issue_create_with_unknown_role_and_non_member_fails(world: World):
    tokens = _seed(world)
    unknown = _create_issue(
        world,
        tokens["reporter"],
        {"title": "未知角色", "roles": {"ghost": DEVELOPER_UID}},
        key="idem-issue-r3",
    )
    assert unknown.status == 400, unknown.payload
    assert unknown.payload["code"] == "invalid_workflow_config"
    assert unknown.payload["details"]["reason"] == "unknown_role"

    non_member = _create_issue(
        world,
        tokens["reporter"],
        {"title": "非成员角色", "roles": {"reviewer": OUTSIDER_UID}},
        key="idem-issue-r4",
    )
    assert non_member.status == 400, non_member.payload
    assert non_member.payload["code"] == "invalid_workflow_config"
    assert non_member.payload["details"]["reason"] == "role_member_required"
    assert _raw(world, "SELECT COUNT(*) AS n FROM issues")[0]["n"] == 0


# ══════════════════════════════════════════════════════════════════════════
# ⑧ 配置写入权限：maintainer / owner（含智能体）可写，developer / reporter 拒
# ══════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("who", ["developer", "reporter", "outsider"])
def test_config_write_rejected_for_below_maintainer(world: World, who: str):
    tokens = _seed(world)
    response = _create_status(
        world, tokens[who], STATUS_BODY, key=f"idem-perm-{who}"[:60]
    )
    assert response.status == 403, response.payload
    assert response.payload["code"] == "forbidden_role"
    assert _raw(world, "SELECT COUNT(*) AS n FROM workflow_statuses WHERE key = 'triage'")[0]["n"] == 0


def test_config_write_allowed_for_owner_and_maintainer_agents(world: World):
    tokens = _seed(world)
    assert _create_status(world, tokens["maintainer"], STATUS_BODY, key="idem-perm-01").status == 201
    # owner 同样可写（同一 workflow:manage 闸门）
    second = _create_status(
        world,
        tokens["owner"],
        dict(STATUS_BODY, key="verify", label="Verify", category="in_progress"),
        key="idem-perm-02",
    )
    assert second.status == 201, second.payload


def test_global_config_write_requires_maintainer_in_some_project(world: World):
    """有 maintainer 角色的项目即可改全局配置；非成员（无任何项目角色）被拒。"""
    tokens = _seed(world)
    world.add_project(OTHER_PRJ, name="另一个项目", project_key="OT")
    _exec(
        world,
        "DELETE FROM project_members WHERE project_id = ? AND uid = ?",
        (PRJ, MAINTAINER_UID),
    )
    world.add_member(MAINTAINER_UID, "maintainer", project_id=OTHER_PRJ)
    response = _create_status(world, tokens["maintainer"], STATUS_BODY, key="idem-perm-03")
    assert response.status == 201, response.payload
