"""0.6.0 · #419 · 全局自定义 Issue 角色的项目启用选择（migration 066）。

真源：`docs/design/work-item-status-and-roles.md §8.13` 与 `docs/contracts/api-v1.yaml`
（`GET /v1/projects/{projectId}/workflow-roles`、
`PUT /v1/projects/{projectId}/workflow-roles/selection`）。

判据分五层：

1. **默认兼容** —— 没有选择头行 = 全部全局自定义角色可用（存量 / 新项目同一口径）；
   显式 `mode=selected` 是 allow-list（`role_keys: []` = 一个都不用）；
   `mode=all` 恢复全量。内置角色始终可用、不参与选择。全局 `GET /v1/workflow` 不变。
2. **校验与权限** —— 未知 / 已删除角色、内置角色出现在 `role_keys`、非法 `mode` 一律
   400 `invalid_workflow_config`；`reason` / `Idempotency-Key` / `If-Match` 必填；
   maintainer / owner（含智能体、`acting_as` 生效身份）可写，developer / reporter 403，
   非成员 404；跨项目隔离。
3. **移除保护** —— 项目内仍有未删除 Issue 的 `issue_roles` 在用某自定义角色时移除它
   ⇒ 409 `role_in_use`（带 issue 证据）；软删除的 Issue 不占用。全局删角色在同一事务
   清理所有项目选择并逐项目写审计。
4. **一致性** —— 有效迁移 allowed_roles = 策略 allowed_roles ∩ 项目可用角色 ∩ 业务线
   适用范围；过滤后为空且 `allow_any_developer=false` ⇒ 稳定拒绝
   `details.reason=allowed_roles_unavailable`（不自动放宽）；未选中角色的预设不自动
   填充；显式 `roles` / Task `role_key` 必须是项目可用角色；`GET /v1/issues/{id}/workflow`
   逐条标 `role_states` / `effective_allowed_roles` / `executable` 与
   `unavailable_references`（策略迁移 / 预设 / issue_roles 三类）。
5. **不越权** —— 选择不改 `ROLE_ORDER`、不改 `project_members`、不扩大
   `business_line_key` 作用域（业务线不匹配 ⇒ `business_line_mismatch`）。
"""

from __future__ import annotations

import json
import sqlite3
from itertools import count
from typing import Any

import pytest
from _api_world import World

from shepherd.flow import authz, role_selection

PRJ = "prj-wf"
OTHER_PRJ = "prj-wf-other"
BL = "ops-check"

OWNER_UID = "uid-owner"
MAINTAINER_UID = "uid-maint"
DEVELOPER_UID = "uid-dev"
REPORTER_UID = "uid-reporter"
OUTSIDER_UID = "uid-outsider"

BUILTIN_ROLE_KEYS = ["handler", "reviewer", "qa", "pm", "issue_owner"]

_SEQ = count(1)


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
    """一个项目 + 五个主体（都是 agent 账号：权限沿用的既有口径「含智能体」）。"""
    world.add_project(PRJ, name="角色选择项目", project_key="WF")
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


def _sel_target(project: str = PRJ) -> str:
    return f"/v1/projects/{project}/workflow-roles/selection"


def _view(world: World, token: str, *, project: str = PRJ):
    return _call(world, "GET", f"/v1/projects/{project}/workflow-roles", token=token)


def _select(
    world: World,
    token: str,
    *,
    mode: str,
    role_keys: list[str] | None = None,
    rev: int = 0,
    reason: str = "tune roles",
    project: str = PRJ,
    key: str | None = None,
    headers: dict[str, str] | None = None,
):
    body: dict[str, Any] = {"mode": mode, "reason": reason}
    if role_keys is not None:
        body["role_keys"] = role_keys
    return _call(
        world,
        "PUT",
        _sel_target(project),
        token=token,
        body=body,
        rev=rev,
        key=key or f"idem-sel-{next(_SEQ)}",
        headers=headers,
    )


def _create_role(
    world: World,
    token: str,
    key: str,
    *,
    business_line_key: str = "",
    label: str | None = None,
):
    body: dict[str, Any] = {
        "key": key,
        "label": label or key.replace("_", " ").title(),
        "reason": f"add {key}",
    }
    if business_line_key:
        body["business_line_key"] = business_line_key
    return _call(
        world,
        "POST",
        "/v1/workflow/roles",
        token=token,
        body=body,
        rev=0,
        key=f"idem-role-{key}-{next(_SEQ)}",
    )


def _create_status(world: World, token: str, key: str):
    return _call(
        world,
        "POST",
        "/v1/workflow/statuses",
        token=token,
        body={"key": key, "label": key.title(), "category": "todo", "reason": f"add {key}"},
        rev=0,
        key=f"idem-status-{key}-{next(_SEQ)}",
    )


def _create_issue(world: World, token: str, body: dict[str, Any], *, key: str | None = None):
    return _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/issues",
        token=token,
        body=body,
        key=key or f"idem-sel-issue-{next(_SEQ)}",
    )


def _append(world: World, token: str, issue_id: str, body: dict[str, Any], *, key: str | None = None):
    return _call(
        world,
        "POST",
        f"/v1/issues/{issue_id}/tasks",
        token=token,
        body=body,
        key=key or f"idem-sel-task-{next(_SEQ)}",
    )


def _set_preset(world: World, token: str, line: str, role_key: str, uid: str, *, rev: int = 0, key: str | None = None):
    return _call(
        world,
        "PUT",
        f"/v1/workflow/role-presets/{line}/{role_key}",
        token=token,
        body={"assignee_uid": uid, "reason": f"preset {role_key}"},
        rev=rev,
        key=key or f"idem-sel-preset-{next(_SEQ)}",
    )


def _roles_by_key(view_payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["key"]: item for item in view_payload["roles"]}


# ══════════════════════════════════════════════════════════════════════════
# ① 默认兼容 + 读面
# ══════════════════════════════════════════════════════════════════════════


def test_project_role_view_defaults_to_all_and_global_catalog_unchanged(world: World):
    tokens = _seed(world)
    assert _create_role(world, tokens["maintainer"], "tester").status == 201
    assert _create_role(world, tokens["maintainer"], "ops_auditor", business_line_key=BL).status == 201

    response = _view(world, tokens["developer"])
    assert response.status == 200, response.payload
    payload = response.payload
    assert payload["project_id"] == PRJ
    assert payload["selection"] == {
        "project_id": PRJ,
        "mode": "all",
        "role_keys": [],
        "explicit": False,
        "updated_by": "",
        "updated_at_ms": 0,
        "revision": 0,
    }
    by_key = _roles_by_key(payload)
    assert list(by_key) == BUILTIN_ROLE_KEYS + ["tester", "ops_auditor"]
    for key in BUILTIN_ROLE_KEYS:
        assert by_key[key]["builtin"] is True
        assert by_key[key]["selected"] is True
        assert by_key[key]["available"] is True
        assert by_key[key]["reason"] == ""
    for key in ("tester", "ops_auditor"):
        assert by_key[key]["builtin"] is False
        assert by_key[key]["selected"] is True
        assert by_key[key]["available"] is True
        assert by_key[key]["reason"] == ""
    assert payload["unavailable_references"] == []

    # 全局目录读面不变：仍返回完整全局角色（内置 5 + 两个自定义）
    catalog = _call(world, "GET", "/v1/workflow", token=tokens["developer"]).payload
    assert [r["key"] for r in catalog["roles"]] == BUILTIN_ROLE_KEYS + ["tester", "ops_auditor"]

    # 没有头行 = 未启用选择（不回填、不预置）
    assert _raw(world, "SELECT COUNT(*) AS n FROM project_role_selections")[0]["n"] == 0
    assert _raw(world, "SELECT COUNT(*) AS n FROM project_role_selection_items")[0]["n"] == 0


def test_project_role_view_visibility(world: World):
    tokens = _seed(world)
    # reporter / developer 可读（可见性同项目读）
    assert _view(world, tokens["reporter"]).status == 200
    assert _view(world, tokens["developer"]).status == 200
    # 非成员 404（不区分「不存在」）
    outsider = _view(world, tokens["outsider"])
    assert outsider.status == 404, outsider.payload
    assert outsider.payload["code"] == "project_not_found"
    missing = _view(world, tokens["developer"], project="prj-ghost")
    assert missing.status == 404, missing.payload
    assert missing.payload["code"] == "project_not_found"
    # 未认证 401
    assert _call(world, "GET", f"/v1/projects/{PRJ}/workflow-roles").status == 401


# ══════════════════════════════════════════════════════════════════════════
# ② 显式 allow-list / 空明细 / mode=all / 同值 no-op
# ══════════════════════════════════════════════════════════════════════════


def test_selected_allow_list_filters_and_mode_all_restores(world: World):
    tokens = _seed(world)
    for key in ("tester", "auditor", "writer"):
        assert _create_role(world, tokens["maintainer"], key).status == 201

    first = _select(
        world, tokens["maintainer"], mode="selected", role_keys=["tester"], rev=0, key="idem-sel-allow-1"
    )
    assert first.status == 200, first.payload
    assert first.payload["changed"] is True
    assert first.payload["revision"] == 1
    selection = first.payload["selection"]
    assert selection == {
        "project_id": PRJ,
        "mode": "selected",
        "role_keys": ["tester"],
        "explicit": True,
        "updated_by": MAINTAINER_UID,
        "updated_at_ms": selection["updated_at_ms"],
        "revision": 1,
    }
    assert selection["updated_at_ms"] > 0

    by_key = _roles_by_key(_view(world, tokens["developer"]).payload)
    assert by_key["tester"]["selected"] is True
    assert by_key["tester"]["available"] is True
    assert by_key["tester"]["reason"] == ""
    for key in ("auditor", "writer"):
        assert by_key[key]["selected"] is False
        assert by_key[key]["available"] is False
        assert by_key[key]["reason"] == "not_selected"
    for key in BUILTIN_ROLE_KEYS:
        assert by_key[key]["selected"] is True
        assert by_key[key]["available"] is True
        assert by_key[key]["reason"] == ""

    # 全局目录读面不变（选择只过滤项目读面）
    catalog = _call(world, "GET", "/v1/workflow", token=tokens["developer"]).payload
    assert [r["key"] for r in catalog["roles"]] == BUILTIN_ROLE_KEYS + ["tester", "auditor", "writer"]

    assert [
        tuple(r) for r in _raw(
            world, "SELECT project_id, selection_mode, updated_by, revision, updated_at_ms FROM project_role_selections"
        )
    ] == [(PRJ, "selected", MAINTAINER_UID, 1, selection["updated_at_ms"])]
    assert [
        r[0] for r in _raw(world, "SELECT role_key FROM project_role_selection_items ORDER BY role_key")
    ] == ["tester"]

    events = _events(world, "workflow.project_role_selection_changed")
    assert len(events) == 1
    payload = _payload(events[0])
    assert payload["operation"] == "set_selection"
    assert payload["reason"] == "tune roles"
    assert payload["actor"] == MAINTAINER_UID
    assert payload["before"]["mode"] == "all"
    assert payload["before"]["explicit"] is False
    assert payload["before"]["revision"] == 0
    assert payload["after"]["mode"] == "selected"
    assert payload["after"]["role_keys"] == ["tester"]
    assert payload["mode"] == "selected"
    assert payload["role_keys"] == ["tester"]
    assert payload["added_role_keys"] == []
    assert payload["removed_role_keys"] == ["auditor", "writer"]
    assert payload["revision"] == 1
    assert events[0]["actor_uid"] == MAINTAINER_UID

    # 同值 ⇒ 200 changed=false（不涨 revision、不写事件）
    same = _select(
        world, tokens["maintainer"], mode="selected", role_keys=["tester"], rev=1, key="idem-sel-allow-2"
    )
    assert same.status == 200, same.payload
    assert same.payload["changed"] is False
    assert same.payload["revision"] == 1
    assert len(_events(world, "workflow.project_role_selection_changed")) == 1

    # 空 allow-list = 显式一个自定义角色都不用
    empty = _select(
        world, tokens["maintainer"], mode="selected", role_keys=[], rev=1, key="idem-sel-allow-3"
    )
    assert empty.status == 200, empty.payload
    assert empty.payload["selection"]["role_keys"] == []
    assert empty.payload["revision"] == 2
    by_key = _roles_by_key(_view(world, tokens["developer"]).payload)
    assert by_key["tester"]["available"] is False
    assert by_key["tester"]["reason"] == "not_selected"
    # 内置角色不受影响
    assert all(by_key[k]["available"] is True for k in BUILTIN_ROLE_KEYS)

    # mode=all 恢复全量
    restore = _select(world, tokens["maintainer"], mode="all", rev=2, key="idem-sel-allow-4")
    assert restore.status == 200, restore.payload
    assert restore.payload["changed"] is True
    assert restore.payload["revision"] == 3
    assert restore.payload["selection"]["mode"] == "all"
    assert restore.payload["selection"]["role_keys"] == []
    by_key = _roles_by_key(_view(world, tokens["developer"]).payload)
    assert by_key["tester"]["available"] is True
    assert by_key["auditor"]["available"] is True
    assert _raw(world, "SELECT COUNT(*) AS n FROM project_role_selection_items")[0]["n"] == 0
    assert len(_events(world, "workflow.project_role_selection_changed")) == 3


# ══════════════════════════════════════════════════════════════════════════
# ③ 校验：内置 / 未知 / 已删除角色拒绝 + 形态错误
# ══════════════════════════════════════════════════════════════════════════


def test_selection_rejects_builtin_unknown_deleted_and_invalid_shapes(world: World):
    tokens = _seed(world)
    assert _create_role(world, tokens["maintainer"], "tester").status == 201
    assert _create_role(world, tokens["maintainer"], "temp").status == 201
    deleted = _call(
        world,
        "DELETE",
        "/v1/workflow/roles/temp",
        token=tokens["maintainer"],
        body={"mode": "unassign", "reason": "retire temp"},
        rev=1,
        key="idem-sel-del-temp",
    )
    assert deleted.status == 200, deleted.payload

    builtin = _select(
        world, tokens["maintainer"], mode="selected", role_keys=["handler"], rev=0, key="idem-sel-b1"
    )
    assert builtin.status == 400, builtin.payload
    assert builtin.payload["code"] == "invalid_workflow_config"
    assert builtin.payload["details"]["reason"] == "builtin_role_not_selectable"
    assert builtin.payload["details"]["role_key"] == "handler"

    unknown = _select(
        world, tokens["maintainer"], mode="selected", role_keys=["ghost"], rev=0, key="idem-sel-b2"
    )
    assert unknown.status == 400, unknown.payload
    assert unknown.payload["code"] == "invalid_workflow_config"
    assert unknown.payload["details"]["reason"] == "unknown_role"
    assert unknown.payload["details"]["role_key"] == "ghost"

    deleted_role = _select(
        world, tokens["maintainer"], mode="selected", role_keys=["temp"], rev=0, key="idem-sel-b3"
    )
    assert deleted_role.status == 400, deleted_role.payload
    assert deleted_role.payload["details"]["reason"] == "unknown_role"

    bad_mode = _select(world, tokens["maintainer"], mode="partial", rev=0, key="idem-sel-b4")
    assert bad_mode.status == 400, bad_mode.payload
    assert bad_mode.payload["details"]["reason"] == "invalid_selection_mode"

    mode_all_with_keys = _select(
        world, tokens["maintainer"], mode="all", role_keys=["tester"], rev=0, key="idem-sel-b5"
    )
    assert mode_all_with_keys.status == 400, mode_all_with_keys.payload
    assert mode_all_with_keys.payload["details"]["reason"] == "role_keys_not_allowed_with_mode_all"

    not_array = _call(
        world,
        "PUT",
        _sel_target(),
        token=tokens["maintainer"],
        body={"mode": "selected", "role_keys": "tester", "reason": "x"},
        rev=0,
        key="idem-sel-b6",
    )
    assert not_array.status == 400, not_array.payload
    assert not_array.payload["details"]["reason"] == "invalid_role_keys"

    bad_key = _select(
        world, tokens["maintainer"], mode="selected", role_keys=["Bad Key!"], rev=0, key="idem-sel-b7"
    )
    assert bad_key.status == 400, bad_key.payload
    assert bad_key.payload["details"]["reason"] == "invalid_role_key"

    # 失败关闭：一条都没落库
    assert _raw(world, "SELECT COUNT(*) AS n FROM project_role_selections")[0]["n"] == 0
    assert _raw(world, "SELECT COUNT(*) AS n FROM project_role_selection_items")[0]["n"] == 0
    assert _events(world, "workflow.project_role_selection_changed") == []


def test_selection_write_requires_reason_and_headers(world: World):
    tokens = _seed(world)
    assert _create_role(world, tokens["maintainer"], "tester").status == 201

    no_reason = _call(
        world, "PUT", _sel_target(), token=tokens["maintainer"], body={"mode": "all"}, rev=0, key="idem-sel-h1"
    )
    assert no_reason.status == 400, no_reason.payload
    assert no_reason.payload["code"] == "reason_required"

    no_key = _call(
        world,
        "PUT",
        _sel_target(),
        token=tokens["maintainer"],
        body={"mode": "all", "reason": "x"},
        rev=0,
    )
    assert no_key.status == 400, no_key.payload
    assert no_key.payload["details"]["reason"] == "idempotency_key_required"

    no_if_match = _call(
        world,
        "PUT",
        _sel_target(),
        token=tokens["maintainer"],
        body={"mode": "all", "reason": "x"},
        key="idem-sel-h3",
    )
    assert no_if_match.status == 400, no_if_match.payload
    assert no_if_match.payload["details"]["reason"] == "if_match_required"

    assert _raw(world, "SELECT COUNT(*) AS n FROM project_role_selections")[0]["n"] == 0


# ══════════════════════════════════════════════════════════════════════════
# ④ 权限：maintainer / owner 可写，developer / reporter 拒，非成员 404
# ══════════════════════════════════════════════════════════════════════════


def test_selection_permissions(world: World):
    tokens = _seed(world)
    assert _create_role(world, tokens["maintainer"], "tester").status == 201

    owner = _select(
        world, tokens["owner"], mode="selected", role_keys=["tester"], rev=0, key="idem-sel-perm-1"
    )
    assert owner.status == 200, owner.payload
    assert owner.payload["selection"]["updated_by"] == OWNER_UID

    for who in ("developer", "reporter"):
        denied = _select(world, tokens[who], mode="all", rev=1, key=f"idem-sel-perm-{who}")
        assert denied.status == 403, denied.payload
        assert denied.payload["code"] == "forbidden_role"

    outsider = _select(world, tokens["outsider"], mode="all", rev=1, key="idem-sel-perm-out")
    assert outsider.status == 404, outsider.payload
    assert outsider.payload["code"] == "project_not_found"

    missing = _select(
        world, tokens["owner"], mode="all", rev=0, project="prj-ghost", key="idem-sel-perm-ghost"
    )
    assert missing.status == 404, missing.payload
    assert missing.payload["code"] == "project_not_found"

    # 被拒的写入没有改选择
    view = _view(world, tokens["developer"]).payload
    assert view["selection"]["mode"] == "selected"
    assert view["selection"]["role_keys"] == ["tester"]
    assert view["selection"]["revision"] == 1
    assert len(_events(world, "workflow.project_role_selection_changed")) == 1


def test_selection_write_respects_acting_as_effective_identity(world: World, monkeypatch):
    """`acting_as` 的生效身份原样生效：人类 owner 以 developer 智能体身份 ⇒ 403；
    以 maintainer 智能体身份 ⇒ 200，审计 actor 仍是人、payload 带 effective_uid。"""
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(world.root / "identity.db"))
    human = "MASTER0000000001"
    agent = "AGENTA0000000001"
    world.add_project(PRJ, name="acting_as 项目", project_key="AS")
    world.add_account(human, kind="human")
    human_token = world.mint(human, kind="human", label="human-owner")
    world.add_member(human, "owner", project_id=PRJ)
    world.bind_agent(agent, human)
    world.add_member(agent, "developer", project_id=PRJ)
    assert _create_role(world, human_token, "tester").status == 201

    as_developer = _call(
        world,
        "PUT",
        _sel_target(),
        token=human_token,
        body={"mode": "selected", "role_keys": ["tester"], "reason": "acting as dev"},
        rev=0,
        key="idem-sel-act-1",
        headers={"X-Shepherd-Acting-As": f"agent:{agent}"},
    )
    assert as_developer.status == 403, as_developer.payload
    assert as_developer.payload["code"] == "forbidden_role"

    as_owner = _call(
        world,
        "PUT",
        _sel_target(),
        token=human_token,
        body={"mode": "selected", "role_keys": ["tester"], "reason": "human owner"},
        rev=0,
        key="idem-sel-act-2",
    )
    assert as_owner.status == 200, as_owner.payload
    assert as_owner.payload["selection"]["updated_by"] == human

    _exec(
        world,
        "UPDATE project_members SET role = 'maintainer' WHERE project_id = ? AND uid = ?",
        (PRJ, agent),
    )
    as_maintainer = _call(
        world,
        "PUT",
        _sel_target(),
        token=human_token,
        body={"mode": "all", "reason": "acting as maintainer"},
        rev=1,
        key="idem-sel-act-3",
        headers={"X-Shepherd-Acting-As": f"agent:{agent}"},
    )
    assert as_maintainer.status == 200, as_maintainer.payload
    assert as_maintainer.payload["selection"]["updated_by"] == agent

    events = _events(world, "workflow.project_role_selection_changed")
    assert len(events) == 2
    last = events[-1]
    assert last["actor_uid"] == human
    assert _payload(last)["effective_uid"] == agent
    assert _payload(last)["actor"] == agent


# ══════════════════════════════════════════════════════════════════════════
# ⑤ If-Match / 幂等
# ══════════════════════════════════════════════════════════════════════════


def test_selection_if_match_and_idempotency(world: World):
    tokens = _seed(world)
    assert _create_role(world, tokens["maintainer"], "tester").status == 201

    first = _select(
        world, tokens["maintainer"], mode="selected", role_keys=["tester"], rev=0, key="idem-sel-idem-1"
    )
    assert first.status == 200, first.payload

    stale = _select(world, tokens["maintainer"], mode="all", rev=0, key="idem-sel-idem-2")
    assert stale.status == 409, stale.payload
    assert stale.payload["code"] == "version_conflict"
    assert stale.payload["details"]["current_revision"] == 1

    # 同 key 同 body ⇒ 原样重放（不再写业务表、不涨 revision、不重复事件）
    replay = _select(
        world, tokens["maintainer"], mode="selected", role_keys=["tester"], rev=0, key="idem-sel-idem-1"
    )
    assert replay.status == 200, replay.payload
    assert replay.payload == first.payload
    assert len(_events(world, "workflow.project_role_selection_changed")) == 1
    assert _view(world, tokens["developer"]).payload["selection"]["revision"] == 1

    # 同 key 不同 body ⇒ 409 idempotency_mismatch
    mismatch = _select(world, tokens["maintainer"], mode="all", rev=1, key="idem-sel-idem-1")
    assert mismatch.status == 409, mismatch.payload
    assert mismatch.payload["code"] == "idempotency_mismatch"


# ══════════════════════════════════════════════════════════════════════════
# ⑥ 跨项目隔离
# ══════════════════════════════════════════════════════════════════════════


def test_selection_is_per_project(world: World):
    tokens = _seed(world)
    world.add_project(OTHER_PRJ, name="另一个项目", project_key="OT")
    world.add_member(OWNER_UID, "owner", project_id=OTHER_PRJ)
    world.add_member(MAINTAINER_UID, "maintainer", project_id=OTHER_PRJ)
    assert _create_role(world, tokens["maintainer"], "tester").status == 201

    prj = _select(
        world, tokens["maintainer"], mode="selected", role_keys=["tester"], rev=0, key="idem-sel-x-1"
    )
    assert prj.status == 200, prj.payload

    other = _view(world, tokens["maintainer"], project=OTHER_PRJ)
    assert other.status == 200, other.payload
    assert other.payload["selection"]["mode"] == "all"
    assert other.payload["selection"]["explicit"] is False
    assert other.payload["selection"]["revision"] == 0
    other_tester = _roles_by_key(other.payload)["tester"]
    assert other_tester["selected"] is True
    assert other_tester["available"] is True

    other_sel = _select(
        world,
        tokens["maintainer"],
        mode="selected",
        role_keys=[],
        rev=0,
        project=OTHER_PRJ,
        key="idem-sel-x-2",
    )
    assert other_sel.status == 200, other_sel.payload

    # 另一个项目收窄后，第一个项目不受影响
    first = _view(world, tokens["developer"]).payload
    assert first["selection"]["role_keys"] == ["tester"]
    assert first["selection"]["revision"] == 1
    assert _roles_by_key(first)["tester"]["available"] is True
    second = _view(world, tokens["maintainer"], project=OTHER_PRJ).payload
    assert second["selection"]["role_keys"] == []
    assert second["selection"]["revision"] == 1
    assert _roles_by_key(second)["tester"]["available"] is False


# ══════════════════════════════════════════════════════════════════════════
# ⑦ 移除保护：角色仍在 issue_roles 中使用 ⇒ 409 role_in_use
# ══════════════════════════════════════════════════════════════════════════


def test_removing_role_used_by_issue_roles_returns_409_role_in_use(world: World):
    tokens = _seed(world)
    assert _create_role(world, tokens["maintainer"], "tester").status == 201
    assert _create_role(world, tokens["maintainer"], "writer").status == 201
    sel = _select(
        world,
        tokens["maintainer"],
        mode="selected",
        role_keys=["tester", "writer"],
        rev=0,
        key="idem-sel-use-1",
    )
    assert sel.status == 200, sel.payload
    # 预设让 tester 进入「策略 ∪ 预设」作用域（#407 既有口径：显式 roles 只在范围内落库）
    assert _set_preset(world, tokens["maintainer"], BL, "tester", MAINTAINER_UID).status == 200

    issue = _create_issue(
        world,
        tokens["reporter"],
        {"title": "用着 tester", "business_line_key": BL, "roles": {"tester": DEVELOPER_UID}},
        key="idem-sel-use-issue1",
    )
    assert issue.status == 201, issue.payload
    issue_id = issue.payload["issue_id"]

    blocked = _select(
        world, tokens["maintainer"], mode="selected", role_keys=["writer"], rev=1, key="idem-sel-use-2"
    )
    assert blocked.status == 409, blocked.payload
    assert blocked.payload["code"] == "role_in_use"
    details = blocked.payload["details"]
    assert details["reason"] == "role_in_use"
    assert details["role_keys"] == ["tester"]
    assert details["in_use"] == [
        {"role_key": "tester", "count": 1, "issue_ids": [issue_id], "truncated": False}
    ]

    # 被拒后选择原样
    view = _view(world, tokens["developer"]).payload
    assert view["selection"]["role_keys"] == ["tester", "writer"]
    assert view["selection"]["revision"] == 1
    assert len(_events(world, "workflow.project_role_selection_changed")) == 1

    # mode=all 只增不减（当前两个自定义都已在选里）⇒ 不触发 role_in_use，正常恢复全量
    restore_all = _select(world, tokens["maintainer"], mode="all", rev=1, key="idem-sel-use-3")
    assert restore_all.status == 200, restore_all.payload
    assert restore_all.payload["changed"] is True
    assert restore_all.payload["revision"] == 2
    assert restore_all.payload["selection"]["mode"] == "all"

    # 软删除的 Issue 不占用：不再阻止移除
    _exec(world, "UPDATE issues SET deleted_at_ms = 1 WHERE id = ?", (issue_id,))
    freed = _select(
        world, tokens["maintainer"], mode="selected", role_keys=["writer"], rev=2, key="idem-sel-use-4"
    )
    assert freed.status == 200, freed.payload
    assert freed.payload["changed"] is True
    assert freed.payload["selection"]["role_keys"] == ["writer"]
    assert freed.payload["selection"]["revision"] == 3


# ══════════════════════════════════════════════════════════════════════════
# ⑧ 策略迁移：有效角色交集 + 空集合稳定拒绝
# ══════════════════════════════════════════════════════════════════════════


def _seed_policy_world(world: World, tokens: dict[str, str]) -> None:
    """自定义状态 `triage`/`triage2` + 自定义角色 `tester` + 绑到 PRJ 的策略 `p1`。

    p1 的 open 状态出发有三条自定义迁移（(from,to) 唯一，故 any_developer 走 triage2）：
      * p1_triage_in  —— allowed_roles: [tester]（自定义角色专属）
      * p1_triage_any —— allowed_roles: [tester], allow_any_developer=true（open → triage2）
      * p1_start / p1_resolve / p1_confirm —— handler / issue_owner 的内置通道
    """
    assert _create_status(world, tokens["maintainer"], "triage").status == 201
    assert _create_status(world, tokens["maintainer"], "triage2").status == 201
    assert _create_role(world, tokens["maintainer"], "tester").status == 201
    policy = _call(
        world,
        "POST",
        "/v1/workflow/policies",
        token=tokens["maintainer"],
        body={
            "policy_key": "p1",
            "name": "P1",
            "initial_status": "open",
            "reason": "p1 for 419",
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
                {
                    "transition_key": "p1_confirm",
                    "from_status": "resolved",
                    "to_status": "done",
                    "effect": "confirm",
                    "allowed_roles": ["issue_owner"],
                },
                {
                    "transition_key": "p1_triage_in",
                    "from_status": "open",
                    "to_status": "triage",
                    "effect": "normal",
                    "allowed_roles": ["tester"],
                },
                {
                    "transition_key": "p1_triage_any",
                    "from_status": "open",
                    "to_status": "triage2",
                    "effect": "normal",
                    "allowed_roles": ["tester"],
                    "allow_any_developer": True,
                },
            ],
        },
        rev=0,
        key="idem-sel-pol-1",
    )
    assert policy.status == 201, policy.payload
    bind = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/workflow-bindings",
        token=tokens["maintainer"],
        body={
            "policy_key": "p1",
            "issue_type": "*",
            "business_line_key": "*",
            "reason": "bind p1",
        },
        rev=0,
        key="idem-sel-bind-1",
    )
    assert bind.status == 200, bind.payload


def test_transition_roles_intersect_and_empty_intersection_is_refused(world: World):
    tokens = _seed(world)
    _seed_policy_world(world, tokens)

    # ① 默认（未启用选择）= 全部自定义角色可用：显式分配给 tester 的 developer 能走该迁移
    ok_issue = _create_issue(
        world,
        tokens["reporter"],
        {"title": "tester 通道", "roles": {"tester": DEVELOPER_UID}},
        key="idem-sel-tr-issue1",
    )
    assert ok_issue.status == 201, ok_issue.payload
    ok_id = ok_issue.payload["issue_id"]

    moved = _call(
        world,
        "POST",
        f"/v1/issues/{ok_id}/transitions/p1_triage_in",
        token=tokens["developer"],
        body={"reason": "tester 走 normal 迁移"},
        key="idem-sel-tr-1",
    )
    assert moved.status == 200, moved.payload
    assert moved.payload["status"] == "triage"

    # 软删这个 Issue 释放 tester 角色（否则收窄选择会被 409 role_in_use 拦住）
    _exec(world, "UPDATE issues SET deleted_at_ms = 1 WHERE id = ?", (ok_id,))

    # ② 收窄：一个自定义角色都不启用
    narrowed = _select(
        world, tokens["maintainer"], mode="selected", role_keys=[], rev=0, key="idem-sel-tr-sel"
    )
    assert narrowed.status == 200, narrowed.payload

    # 读面：迁移不隐藏，逐条标 effective_allowed_roles / executable / role_states
    issue2 = _create_issue(world, tokens["reporter"], {"title": "空交集"}, key="idem-sel-tr-issue2")
    assert issue2.status == 201, issue2.payload
    issue2_id = issue2.payload["issue_id"]

    view = _call(world, "GET", f"/v1/issues/{issue2_id}/workflow", token=tokens["developer"])
    assert view.status == 200, view.payload
    transitions = {t["transition_key"]: t for t in view.payload["available_transitions"]}
    assert set(transitions) == {"p1_triage_in", "p1_triage_any", "p1_start"}

    triage_in = transitions["p1_triage_in"]
    assert triage_in["allowed_roles"] == ["tester"]
    assert triage_in["effective_allowed_roles"] == []
    assert triage_in["executable"] is False
    assert triage_in["role_states"] == [
        {"role_key": "tester", "selected": False, "available": False, "reason": "not_selected"}
    ]

    # allow_any_developer=true ⇒ 仍可执行（角色被过滤掉不算失效）
    triage_any = transitions["p1_triage_any"]
    assert triage_any["effective_allowed_roles"] == []
    assert triage_any["executable"] is True

    # 内置角色通道不受影响
    start = transitions["p1_start"]
    assert start["effective_allowed_roles"] == ["handler"]
    assert start["executable"] is True
    assert start["role_states"] == [
        {"role_key": "handler", "selected": True, "available": True, "reason": ""}
    ]

    # 不可用引用：策略迁移里引用了未选中的 tester（两条边）
    refs = [r for r in view.payload["unavailable_references"] if r["kind"] == "policy_transition"]
    assert {(r["policy_key"], r["transition_key"], r["role_key"], r["reason"]) for r in refs} == {
        ("p1", "p1_triage_in", "tester", "not_selected"),
        ("p1", "p1_triage_any", "tester", "not_selected"),
    }

    # available_actions 与 Issue 详情同一真源（不隐藏迁移）
    detail = _call(world, "GET", f"/v1/issues/{issue2_id}", token=tokens["developer"])
    assert detail.status == 200, detail.payload
    assert detail.payload["available_actions"] == view.payload["available_actions"]

    # ③ 写侧：过滤后为空且 allow_any_developer=false ⇒ 稳定拒绝 allowed_roles_unavailable
    transitioned_before = len(_events(world, "issue.transitioned"))
    denied = _call(
        world,
        "POST",
        f"/v1/issues/{issue2_id}/transitions/p1_triage_in",
        token=tokens["developer"],
        body={"reason": "试试"},
        key="idem-sel-tr-2",
    )
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "forbidden_role"
    details = denied.payload["details"]
    assert details["reason"] == "allowed_roles_unavailable"
    assert details["effective_allowed_roles"] == []
    assert details["unavailable_roles"] == [{"role_key": "tester", "reason": "not_selected"}]
    assert details["allow_any_developer"] is False
    assert _raw(world, "SELECT status FROM issues WHERE id = ?", (issue2_id,))[0]["status"] == "open"
    assert len(_events(world, "issue.transitioned")) == transitioned_before

    # ④ allow_any_developer=true 的边照旧放行任意 developer
    any_ok = _call(
        world,
        "POST",
        f"/v1/issues/{issue2_id}/transitions/p1_triage_any",
        token=tokens["developer"],
        body={"reason": "any developer"},
        key="idem-sel-tr-3",
    )
    assert any_ok.status == 200, any_ok.payload
    assert any_ok.payload["status"] == "triage2"

    # ⑤ maintainer 永久旁路：迁移没被隐藏（再建一张 Issue 走 p1_triage_in）
    issue3 = _create_issue(world, tokens["reporter"], {"title": "maintainer 旁路"}, key="idem-sel-tr-issue3")
    assert issue3.status == 201, issue3.payload
    by_maint = _call(
        world,
        "POST",
        f"/v1/issues/{issue3.payload['issue_id']}/transitions/p1_triage_in",
        token=tokens["maintainer"],
        body={"reason": "maintainer"},
        key="idem-sel-tr-4",
    )
    assert by_maint.status == 200, by_maint.payload
    assert by_maint.payload["status"] == "triage"


def test_issue_workflow_view_marks_unselected_role_assignment_and_preset(world: World):
    tokens = _seed(world)
    _seed_policy_world(world, tokens)
    # 给 tester 配业务线预设（BL）
    assert _set_preset(world, tokens["maintainer"], BL, "tester", DEVELOPER_UID).status == 200

    # 选中 tester（allow-list）→ 建一张带业务线的 Issue（策略 p1 + tester 在 issue_roles）
    assert _select(
        world, tokens["maintainer"], mode="selected", role_keys=["tester"], rev=0, key="idem-sel-v1"
    ).status == 200
    issue = _create_issue(
        world,
        tokens["reporter"],
        {"title": "带业务线", "business_line_key": BL, "roles": {"tester": DEVELOPER_UID}},
        key="idem-sel-v-issue1",
    )
    assert issue.status == 201, issue.payload
    issue_id = issue.payload["issue_id"]
    assert issue.payload["roles"]["tester"] == DEVELOPER_UID

    # 收窄为「一个自定义角色都不用」⇒ 被 issue_roles 拦住（409）—— 换一张不分配 tester 的 Issue
    blocked = _select(world, tokens["maintainer"], mode="selected", role_keys=[], rev=1, key="idem-sel-v2")
    assert blocked.status == 409, blocked.payload
    assert blocked.payload["code"] == "role_in_use"

    # 用一张干净的 Issue 先收窄，再手工写一条 issue_roles（模拟历史悬挂引用）看读面是否显式暴露
    _exec(world, "DELETE FROM issue_roles WHERE issue_id = ?", (issue_id,))
    narrowed = _select(world, tokens["maintainer"], mode="selected", role_keys=[], rev=1, key="idem-sel-v3")
    assert narrowed.status == 200, narrowed.payload
    _exec(
        world,
        "INSERT INTO issue_roles (issue_id, role_key, assignee_uid, source, assigned_by, assigned_at_ms)"
        " VALUES (?, 'tester', ?, 'explicit', 'test', 0)",
        (issue_id, DEVELOPER_UID),
    )

    view = _call(world, "GET", f"/v1/issues/{issue_id}/workflow", token=tokens["developer"])
    assert view.status == 200, view.payload
    payload = view.payload

    roles = {item["role_key"]: item for item in payload["roles"]}
    assert roles["tester"]["assignee_uid"] == DEVELOPER_UID
    assert roles["tester"]["selected"] is False
    assert roles["tester"]["available"] is False
    assert roles["tester"]["reason"] == "not_selected"

    refs = payload["unavailable_references"]
    kinds = {(r["kind"], r["role_key"]) for r in refs}
    assert ("policy_transition", "tester") in kinds
    assert ("role_preset", "tester") in kinds
    assert ("issue_role", "tester") in kinds
    preset_ref = next(r for r in refs if r["kind"] == "role_preset")
    assert preset_ref["business_line_key"] == BL
    assert preset_ref["assignee_uid"] == DEVELOPER_UID
    assert preset_ref["reason"] == "not_selected"
    issue_ref = next(r for r in refs if r["kind"] == "issue_role")
    assert issue_ref["issue_id"] == issue_id
    assert issue_ref["assignee_uid"] == DEVELOPER_UID
    assert issue_ref["reason"] == "not_selected"

    # 项目读面同样暴露 预设 / issue_roles（项目级读面不按业务线裁剪）
    project_view = _view(world, tokens["developer"]).payload
    project_refs = {(r["kind"], r["role_key"]) for r in project_view["unavailable_references"]}
    assert ("role_preset", "tester") in project_refs
    assert ("issue_role", "tester") in project_refs
    assert ("policy_transition", "tester") in project_refs


# ══════════════════════════════════════════════════════════════════════════
# ⑨ 预设填充 / 显式 Issue 角色 / Task 角色：同一可用角色真源
# ══════════════════════════════════════════════════════════════════════════


def test_presets_for_unselected_roles_are_not_autofilled_and_explicit_roles_rejected(world: World):
    tokens = _seed(world)
    assert _create_role(world, tokens["maintainer"], "auditor").status == 201
    assert _set_preset(world, tokens["maintainer"], BL, "auditor", DEVELOPER_UID).status == 200

    assert _select(
        world, tokens["maintainer"], mode="selected", role_keys=[], rev=0, key="idem-sel-pf1"
    ).status == 200

    # 未选中角色的预设不自动填充
    bare = _create_issue(
        world, tokens["reporter"], {"title": "不填充", "business_line_key": BL}, key="idem-sel-pf-issue1"
    )
    assert bare.status == 201, bare.payload
    assert "auditor" not in bare.payload["roles"]
    assert (
        _raw(
            world,
            "SELECT role_key FROM issue_roles WHERE issue_id = ? AND role_key = 'auditor'",
            (bare.payload["issue_id"],),
        )
        == []
    )

    # 显式 roles 传入未选中角色 ⇒ 409 role_not_selected_in_project
    explicit = _create_issue(
        world,
        tokens["reporter"],
        {"title": "显式未选中", "business_line_key": BL, "roles": {"auditor": DEVELOPER_UID}},
        key="idem-sel-pf-issue2",
    )
    assert explicit.status == 409, explicit.payload
    assert explicit.payload["code"] == "role_not_selected_in_project"
    assert explicit.payload["details"]["reason"] == "not_selected"
    assert explicit.payload["details"]["role_key"] == "auditor"
    assert explicit.payload["details"]["project_id"] == PRJ

    # 选中它 ⇒ 预设恢复填充、显式也恢复可用
    assert _select(
        world, tokens["maintainer"], mode="selected", role_keys=["auditor"], rev=1, key="idem-sel-pf2"
    ).status == 200
    filled = _create_issue(
        world, tokens["reporter"], {"title": "填充", "business_line_key": BL}, key="idem-sel-pf-issue3"
    )
    assert filled.status == 201, filled.payload
    assert filled.payload["roles"]["auditor"] == DEVELOPER_UID
    explicit_ok = _create_issue(
        world,
        tokens["reporter"],
        {"title": "显式选中", "business_line_key": BL, "roles": {"auditor": MAINTAINER_UID}},
        key="idem-sel-pf-issue4",
    )
    assert explicit_ok.status == 201, explicit_ok.payload
    assert explicit_ok.payload["roles"]["auditor"] == MAINTAINER_UID


def test_business_line_role_is_not_widened_by_selection(world: World):
    tokens = _seed(world)
    assert _create_role(world, tokens["maintainer"], "ops_auditor", business_line_key=BL).status == 201
    assert _select(
        world, tokens["maintainer"], mode="selected", role_keys=["ops_auditor"], rev=0, key="idem-sel-bl1"
    ).status == 200

    # 项目级读面（没有业务线上下文）：已选中即可用
    item = _roles_by_key(_view(world, tokens["developer"]).payload)["ops_auditor"]
    assert item["selected"] is True
    assert item["available"] is True
    assert item["business_line_key"] == BL

    # Issue 没有该业务线 ⇒ 显式分配被拒（业务线不匹配，不因选中而放大作用域）
    wrong = _create_issue(
        world,
        tokens["reporter"],
        {"title": "错业务线", "roles": {"ops_auditor": DEVELOPER_UID}},
        key="idem-sel-bl-issue1",
    )
    assert wrong.status == 409, wrong.payload
    assert wrong.payload["code"] == "role_not_selected_in_project"
    assert wrong.payload["details"]["reason"] == "business_line_mismatch"
    assert wrong.payload["details"]["business_line_key"] == ""

    # 对的业务线：先配一个预设让该角色进入作用域（#407：显式 roles 只在策略∪预设范围落库）
    assert _set_preset(world, tokens["maintainer"], BL, "ops_auditor", MAINTAINER_UID).status == 200
    ok = _create_issue(
        world,
        tokens["reporter"],
        {"title": "对的业务线", "business_line_key": BL, "roles": {"ops_auditor": DEVELOPER_UID}},
        key="idem-sel-bl-issue2",
    )
    assert ok.status == 201, ok.payload
    assert ok.payload["roles"]["ops_auditor"] == DEVELOPER_UID

    issue_view = _call(
        world, "GET", f"/v1/issues/{ok.payload['issue_id']}/workflow", token=tokens["developer"]
    ).payload
    roles = {item["role_key"]: item for item in issue_view["roles"]}
    assert roles["ops_auditor"]["selected"] is True
    assert roles["ops_auditor"]["available"] is True
    assert roles["ops_auditor"]["reason"] == ""


def test_task_role_must_be_usable_in_project(world: World):
    tokens = _seed(world)
    assert _create_role(world, tokens["maintainer"], "tester").status == 201
    issue = _create_issue(world, tokens["reporter"], {"title": "任务角色"}, key="idem-sel-task-issue")
    assert issue.status == 201, issue.payload
    issue_id = issue.payload["issue_id"]

    # 默认全量：自定义角色可做 Task 角色
    ok = _append(
        world, tokens["maintainer"], issue_id, {"title": "t1", "role_key": "tester"}, key="idem-sel-task-1"
    )
    assert ok.status == 201, ok.payload
    assert ok.payload["role_key"] == "tester"

    # 收窄后：同一 role_key 不再可用 ⇒ 409 role_not_selected_in_project
    assert _select(
        world, tokens["maintainer"], mode="selected", role_keys=[], rev=0, key="idem-sel-task-sel"
    ).status == 200
    denied = _append(
        world, tokens["maintainer"], issue_id, {"title": "t2", "role_key": "tester"}, key="idem-sel-task-2"
    )
    assert denied.status == 409, denied.payload
    assert denied.payload["code"] == "role_not_selected_in_project"
    assert denied.payload["details"]["reason"] == "not_selected"
    assert denied.payload["details"]["role_key"] == "tester"
    assert denied.payload["details"]["project_id"] == PRJ

    # 内置 Task 角色（handler 默认）不受影响
    default_ok = _append(world, tokens["maintainer"], issue_id, {"title": "t3"}, key="idem-sel-task-3")
    assert default_ok.status == 201, default_ok.payload
    assert default_ok.payload["role_key"] == "handler"


# ══════════════════════════════════════════════════════════════════════════
# ⑩ 全局删除角色：同事务清理所有项目选择 + 逐项目审计
# ══════════════════════════════════════════════════════════════════════════


def test_deleting_global_role_cleans_project_selection_and_audits(world: World):
    tokens = _seed(world)
    world.add_project(OTHER_PRJ, name="另一个项目", project_key="OT")
    world.add_member(OWNER_UID, "owner", project_id=OTHER_PRJ)
    world.add_member(MAINTAINER_UID, "maintainer", project_id=OTHER_PRJ)
    assert _create_role(world, tokens["maintainer"], "tester").status == 201
    assert _create_role(world, tokens["maintainer"], "writer").status == 201

    assert _select(
        world,
        tokens["maintainer"],
        mode="selected",
        role_keys=["tester", "writer"],
        rev=0,
        key="idem-sel-del-1",
    ).status == 200
    assert _select(
        world,
        tokens["maintainer"],
        mode="selected",
        role_keys=["tester"],
        rev=0,
        project=OTHER_PRJ,
        key="idem-sel-del-2",
    ).status == 200

    deleted = _call(
        world,
        "DELETE",
        "/v1/workflow/roles/tester",
        token=tokens["maintainer"],
        body={"mode": "unassign", "reason": "retire tester"},
        rev=1,
        key="idem-sel-del-role",
    )
    assert deleted.status == 200, deleted.payload
    assert deleted.payload["removed_role_selections"] == 2
    assert deleted.payload["affected_projects"] == sorted([PRJ, OTHER_PRJ])
    assert deleted.payload["revision"] == 2
    assert deleted.payload["changed"] is True

    # 选择明细清理干净（不留悬挂引用）
    assert _raw(
        world, "SELECT COUNT(*) AS n FROM project_role_selection_items WHERE role_key = 'tester'"
    )[0]["n"] == 0

    prj_view = _view(world, tokens["developer"]).payload
    assert prj_view["selection"]["role_keys"] == ["writer"]
    assert prj_view["selection"]["revision"] == 2
    assert "tester" not in _roles_by_key(prj_view)

    other_view = _view(world, tokens["maintainer"], project=OTHER_PRJ).payload
    assert other_view["selection"]["mode"] == "selected"
    assert other_view["selection"]["role_keys"] == []
    assert other_view["selection"]["revision"] == 2

    events = [
        row
        for row in _events(world, "workflow.project_role_selection_changed")
        if _payload(row)["operation"] == "role_deleted_cleanup"
    ]
    assert len(events) == 2
    by_project = {row["resource_id"]: _payload(row) for row in events}
    assert set(by_project) == {PRJ, OTHER_PRJ}
    for pid, payload in by_project.items():
        assert payload["operation"] == "role_deleted_cleanup"
        assert payload["deleted_role"] == "tester"
        assert payload["reason"] == "retire tester"
        assert payload["revision"] == 2
        assert payload["before"]["revision"] == 1
        assert payload["after"]["revision"] == 2
    assert by_project[PRJ]["before"]["role_keys"] == ["tester", "writer"]
    assert by_project[PRJ]["after"]["role_keys"] == ["writer"]
    assert by_project[OTHER_PRJ]["before"]["role_keys"] == ["tester"]
    assert by_project[OTHER_PRJ]["after"]["role_keys"] == []

    role_events = [
        row
        for row in _events(world, "workflow.role_changed")
        if row["resource_id"] == "tester" and _payload(row)["operation"] == "delete"
    ]
    assert len(role_events) == 1
    assert _payload(role_events[0])["removed_role_selections"] == 2
    assert _payload(role_events[0])["affected_projects"] == sorted([PRJ, OTHER_PRJ])


# ══════════════════════════════════════════════════════════════════════════
# ⑪ 选择是过滤器：不碰 ROLE_ORDER / project_members；老库缺表退化
# ══════════════════════════════════════════════════════════════════════════


def test_selection_never_touches_role_order_or_membership(world: World):
    tokens = _seed(world)
    assert _create_role(world, tokens["maintainer"], "tester").status == 201
    order_before = dict(authz.ROLE_ORDER)
    members_sql = (
        "SELECT project_id, uid, role FROM project_members ORDER BY project_id, uid, role"
    )
    members_before = [tuple(row) for row in _raw(world, members_sql)]

    assert _select(
        world, tokens["maintainer"], mode="selected", role_keys=["tester"], rev=0, key="idem-sel-noauth"
    ).status == 200

    assert dict(authz.ROLE_ORDER) == order_before
    assert [tuple(row) for row in _raw(world, members_sql)] == members_before
    # 内置角色仍在、仍可用
    by_key = _roles_by_key(_view(world, tokens["developer"]).payload)
    assert all(by_key[key]["builtin"] is True and by_key[key]["available"] is True for key in BUILTIN_ROLE_KEYS)


def test_read_helpers_degrade_when_selection_tables_are_absent():
    assert role_selection.tables_present(None) is False
    selection = role_selection.read_selection(None, PRJ)
    assert selection["mode"] == "all"
    assert selection["role_keys"] == []
    assert selection["explicit"] is False
    assert selection["revision"] == 0
    keys = role_selection.effective_role_keys(None, PRJ)
    assert set(BUILTIN_ROLE_KEYS) <= keys
