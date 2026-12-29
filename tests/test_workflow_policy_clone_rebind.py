"""0.8.2 · #511 M1 · workflow policy 克隆（``POST /v1/workflow/policies/{policyKey}/clone``
+ CLI ``shepherd workflow policy clone``）。

真源：`docs/design/workflow-policy-clone-rebind.md` §三 / §八 M1 / §九 清单 1–15。

判据分四层：

1. **忠实拷贝** —— 内置 ``default`` 与自定义策略克隆后 ``initial_status`` / 全部迁移边 /
   角色矩阵逐字相等（新行 ``builtin=false``、``revision=1``）；源策略零改动；不拷
   绑定 / Issue / 角色预设。
2. **校验与冲突** —— 坏源 400 零写入；重复 key 409 ``duplicate_key``；``default``
   400 ``builtin_policy_immutable``；非法 key 400 ``invalid_policy_key``；缺头 / 缺
   reason / 未知字段 400；源不存在 404。
3. **权限 / 幂等 / 审计** —— ``workflow:manage`` 全局口径（maintainer 可写，
   developer / reporter 403）；同 key 同 body 重放不产生第二行 / 第二条事件；
   失败释放占位；1 条 ``workflow.policy_changed``（``operation="clone"`` +
   ``cloned_from`` + ``cloned_from_revision``），源策略无事件。
4. **CLI** —— 走真 argparse + dispatch，写路径走命令层。
"""

from __future__ import annotations

import json
import sqlite3
import sys
from typing import Any

import pytest
from _api_world import World

from shepherd import cli

PRJ = "prj-wf-clone"
BL = "ops-check"

OWNER_UID = "uid-owner"
MAINTAINER_UID = "uid-maint"
DEVELOPER_UID = "uid-dev"
REPORTER_UID = "uid-reporter"
OUTSIDER_UID = "uid-outsider"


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
    world.add_project(PRJ, name="克隆项目", project_key="WFC")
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


def _clone(
    world: World,
    token: str | None,
    source: str,
    *,
    policy_key: Any = "custom_flow",
    name: Any = "自定义流",
    reason: Any = "从 default 起步",
    rev: int | None = 0,
    key: str | None = "idem-clone-01",
    extra: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
):
    body: dict[str, Any] = {"policy_key": policy_key, "name": name, "reason": reason}
    body.update(extra or {})
    return _call(
        world,
        "POST",
        f"/v1/workflow/policies/{source}/clone",
        token=token,
        body=body,
        rev=rev,
        key=key,
        headers=extra_headers,
    )


def _policy(
    policy_key: str,
    *,
    transitions: list[dict[str, Any]],
    initial_status: str = "open",
) -> dict[str, Any]:
    return {
        "policy_key": policy_key,
        "name": policy_key.title(),
        "initial_status": initial_status,
        "transitions": transitions,
        "reason": "test policy",
    }


def _base_edges(prefix: str) -> list[dict[str, Any]]:
    return [
        {
            "transition_key": f"{prefix}_start",
            "from_status": "open",
            "to_status": "in_progress",
            "effect": "start",
            "allowed_roles": ["handler"],
        },
        {
            "transition_key": f"{prefix}_resolve",
            "from_status": "in_progress",
            "to_status": "resolved",
            "effect": "resolve",
            "allowed_roles": ["handler"],
        },
        {
            "transition_key": f"{prefix}_confirm",
            "from_status": "resolved",
            "to_status": "done",
            "effect": "confirm",
            "allowed_roles": ["issue_owner"],
        },
    ]


def _default_policy(world: World, token: str) -> dict[str, Any]:
    catalog = _call(world, "GET", "/v1/workflow", token=token)
    assert catalog.status == 200, catalog.payload
    return next(p for p in catalog.payload["policies"] if p["policy_key"] == "default")


# ══════════════════════════════════════════════════════════════════════════
# ① 忠实拷贝
# ══════════════════════════════════════════════════════════════════════════


def test_clone_default_copies_initial_status_and_all_edges(world: World):
    """清单 1：克隆内置 default ⇒ 16 条迁移边 / 18 条角色行逐字相等，源零改动。

    ⚠️ 契约变更（0.8.2 · #540 · 迁移 073）：默认策略添第 8 个内置状态 `assigned` 与
    `start_assigned` / `resolve_assigned` 两条边 + 两条 `handler` 角色行（062 的 14 / 16
    → 16 / 18）。
    """
    tokens = _seed(world)
    source = _default_policy(world, tokens["developer"])
    assert len(source["transitions"]) == 16
    source_roles = _raw(
        world,
        "SELECT transition_key, role_key FROM workflow_transition_roles"
        " WHERE policy_key = 'default' ORDER BY transition_key, role_key",
    )
    assert len(source_roles) == 18

    response = _clone(world, tokens["maintainer"], "default", key="idem-clone-01")
    assert response.status == 201, response.payload
    created = response.payload["policy"]
    assert created["policy_key"] == "custom_flow"
    assert created["name"] == "自定义流"
    assert created["builtin"] is False
    assert created["revision"] == 1
    assert created["initial_status"] == source["initial_status"]
    # 16 条迁移边逐字节相等（含 transition_key / effect / allow_any_developer /
    # require_reason / allowed_roles 的顺序与内容）
    assert created["transitions"] == source["transitions"]
    new_roles = _raw(
        world,
        "SELECT transition_key, role_key FROM workflow_transition_roles"
        " WHERE policy_key = 'custom_flow' ORDER BY transition_key, role_key",
    )
    assert [(r["transition_key"], r["role_key"]) for r in new_roles] == [
        (r["transition_key"], r["role_key"]) for r in source_roles
    ]

    # 源策略（行 / 边 / 角色行 / revision）一字未变
    after_source = _default_policy(world, tokens["developer"])
    assert after_source == source
    assert _raw(
        world,
        "SELECT COUNT(*) AS n FROM workflow_transitions WHERE policy_key = 'default'",
    )[0]["n"] == 16


def test_clone_custom_policy_preserves_roles_allow_any_and_normal_edge(world: World):
    """清单 2：自定义策略（改过 allowed_roles + allow_any_developer + normal 边）逐位保留。"""
    tokens = _seed(world)
    status = _call(
        world,
        "POST",
        "/v1/workflow/statuses",
        token=tokens["maintainer"],
        body={"key": "triage", "label": "Triage", "category": "todo", "reason": "need triage"},
        rev=0,
        key="idem-clone-s01",
    )
    assert status.status == 201, status.payload
    edges = [
        {
            "transition_key": "p2_triage",
            "from_status": "open",
            "to_status": "triage",
            "effect": "normal",
            "allowed_roles": ["handler", "reviewer"],
            "allow_any_developer": True,
            "require_reason": True,
        },
        {
            "transition_key": "p2_start",
            "from_status": "triage",
            "to_status": "in_progress",
            "effect": "start",
            "allowed_roles": ["handler"],
        },
        {
            "transition_key": "p2_resolve",
            "from_status": "in_progress",
            "to_status": "resolved",
            "effect": "resolve",
            "allowed_roles": ["handler"],
        },
        {
            "transition_key": "p2_reopen",
            "from_status": "resolved",
            "to_status": "reopen",
            "effect": "reopen",
            "allowed_roles": ["reviewer"],
            "require_reason": True,
        },
    ]
    created = _call(
        world,
        "POST",
        "/v1/workflow/policies",
        token=tokens["maintainer"],
        body=_policy("src_flow", transitions=edges),
        rev=0,
        key="idem-clone-s02",
    )
    assert created.status == 201, created.payload
    source = created.payload["policy"]

    response = _clone(
        world, tokens["maintainer"], "src_flow", policy_key="copied_flow", name="Copied",
        key="idem-clone-s03",
    )
    assert response.status == 201, response.payload
    copied = response.payload["policy"]
    assert copied["transitions"] == source["transitions"]
    normal = next(t for t in copied["transitions"] if t["transition_key"] == "p2_triage")
    assert normal["effect"] == "normal"
    assert normal["allow_any_developer"] is True
    assert normal["require_reason"] is True
    assert normal["allowed_roles"] == ["handler", "reviewer"]
    roles = _raw(
        world,
        "SELECT role_key FROM workflow_transition_roles"
        " WHERE policy_key = 'copied_flow' AND transition_key = 'p2_triage' ORDER BY role_key",
    )
    assert [r["role_key"] for r in roles] == ["handler", "reviewer"]


def test_clone_result_envelope_fields(world: World):
    """清单 3：响应体 cloned_from / cloned_from_revision / revision / changed 与白名单字段齐全。"""
    tokens = _seed(world)
    response = _clone(world, tokens["maintainer"], "default", key="idem-clone-03")
    assert response.status == 201, response.payload
    payload = response.payload
    assert set(payload) == {
        "policy",
        "revision",
        "changed",
        "cloned_from",
        "cloned_from_revision",
    }
    assert payload["revision"] == 1
    assert payload["changed"] is True
    assert payload["cloned_from"] == "default"
    assert payload["cloned_from_revision"] == 1
    assert payload["policy"]["policy_key"] == "custom_flow"


# ══════════════════════════════════════════════════════════════════════════
# ② 校验与冲突
# ══════════════════════════════════════════════════════════════════════════


def test_clone_duplicate_key_conflicts_and_writes_nothing(world: World):
    """清单 4：目标 key 已存在 ⇒ 409 duplicate_key + current_revision；零写入。"""
    tokens = _seed(world)
    first = _call(
        world,
        "POST",
        "/v1/workflow/policies",
        token=tokens["maintainer"],
        body=_policy("taken", transitions=_base_edges("tk")),
        rev=0,
        key="idem-clone-04a",
    )
    assert first.status == 201, first.payload
    rename = _call(
        world,
        "PATCH",
        "/v1/workflow/policies/taken",
        token=tokens["maintainer"],
        body={"name": "Taken Renamed", "reason": "bump"},
        rev=1,
        key="idem-clone-04b",
    )
    assert rename.status == 200, rename.payload
    assert rename.payload["revision"] == 2

    before_policies = _raw(world, "SELECT COUNT(*) AS n FROM workflow_policies")[0]["n"]
    before_events = len(_events(world, "workflow.policy_changed"))

    response = _clone(world, tokens["maintainer"], "default", policy_key="taken", key="idem-clone-04c")
    assert response.status == 409, response.payload
    assert response.payload["code"] == "version_conflict"
    assert response.payload["details"]["reason"] == "duplicate_key"
    assert response.payload["details"]["policy_key"] == "taken"
    assert response.payload["details"]["current_revision"] == 2
    assert _raw(world, "SELECT COUNT(*) AS n FROM workflow_policies")[0]["n"] == before_policies
    assert len(_events(world, "workflow.policy_changed")) == before_events


def test_clone_default_key_is_reserved(world: World):
    """清单 5：目标 key = default ⇒ 400 invalid_workflow_config / builtin_policy_immutable。"""
    tokens = _seed(world)
    response = _clone(world, tokens["maintainer"], "default", policy_key="default", key="idem-clone-05")
    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_workflow_config"
    assert response.payload["details"]["reason"] == "builtin_policy_immutable"
    assert _raw(world, "SELECT COUNT(*) AS n FROM workflow_policies")[0]["n"] == 1


@pytest.mark.parametrize("bad_key", ["CustomFlow", "a", "has-dash", "", "9leading"])
def test_clone_rejects_invalid_policy_key_shapes(world: World, bad_key: str):
    """清单 6：目标 key 形态非法（大写 / 1 位 / 含 - 等）⇒ 400 invalid_policy_key。"""
    tokens = _seed(world)
    response = _clone(
        world, tokens["maintainer"], "default", policy_key=bad_key, key="idem-clone-06"
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_workflow_config"
    assert response.payload["details"]["reason"] == "invalid_policy_key"
    assert _raw(world, "SELECT COUNT(*) AS n FROM workflow_policies")[0]["n"] == 1


def test_clone_missing_source_is_404(world: World):
    """清单 7：源不存在 ⇒ 404 workflow_not_found（details.policy_key）。"""
    tokens = _seed(world)
    response = _clone(world, tokens["maintainer"], "ghost", key="idem-clone-07")
    assert response.status == 404, response.payload
    assert response.payload["code"] == "workflow_not_found"
    assert response.payload["details"]["policy_key"] == "ghost"


def test_clone_bad_source_config_fails_closed(world: World):
    """清单 8：源坏配置（引用已软删状态的边）⇒ 400 + 源 reason + source_policy_key，不产生新行。"""
    tokens = _seed(world)
    status = _call(
        world,
        "POST",
        "/v1/workflow/statuses",
        token=tokens["maintainer"],
        body={"key": "triage", "label": "Triage", "category": "todo", "reason": "need triage"},
        rev=0,
        key="idem-clone-08a",
    )
    assert status.status == 201, status.payload
    edges = [
        {
            "transition_key": "bs_triage",
            "from_status": "open",
            "to_status": "triage",
            "effect": "normal",
            "allowed_roles": ["handler"],
        },
        {
            "transition_key": "bs_start",
            "from_status": "triage",
            "to_status": "in_progress",
            "effect": "start",
            "allowed_roles": ["handler"],
        },
    ]
    broken = _call(
        world,
        "POST",
        "/v1/workflow/policies",
        token=tokens["maintainer"],
        body=_policy("broken_src", transitions=edges),
        rev=0,
        key="idem-clone-08b",
    )
    assert broken.status == 201, broken.payload
    # 直接改库：把被引用的状态软删 ⇒ 源策略成为坏配置
    _exec(world, "UPDATE workflow_statuses SET deleted_at_ms = 1 WHERE key = 'triage'")
    before_policies = _raw(world, "SELECT COUNT(*) AS n FROM workflow_policies")[0]["n"]
    before_events = len(_events(world, "workflow.policy_changed"))

    response = _clone(
        world, tokens["maintainer"], "broken_src", policy_key="washed", key="idem-clone-08c"
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_workflow_config"
    assert response.payload["details"]["source_policy_key"] == "broken_src"
    assert response.payload["details"]["reason"] == "unknown_to_status"
    assert _raw(world, "SELECT COUNT(*) AS n FROM workflow_policies")[0]["n"] == before_policies
    assert len(_events(world, "workflow.policy_changed")) == before_events


def test_clone_headers_if_match_and_reason(world: World):
    """清单 9：缺 Idempotency-Key / 缺 If-Match / If-Match: rev=1 / 缺 reason。"""
    tokens = _seed(world)
    missing_key = _clone(world, tokens["maintainer"], "default", key=None)
    assert missing_key.status == 400, missing_key.payload
    assert missing_key.payload["details"]["reason"] == "idempotency_key_required"

    missing_if_match = _clone(world, tokens["maintainer"], "default", rev=None, key="idem-clone-09a")
    assert missing_if_match.status == 400, missing_if_match.payload
    assert missing_if_match.payload["details"]["reason"] == "if_match_required"

    wrong_rev = _clone(world, tokens["maintainer"], "default", rev=1, key="idem-clone-09b")
    assert wrong_rev.status == 409, wrong_rev.payload
    assert wrong_rev.payload["code"] == "version_conflict"
    assert wrong_rev.payload["details"]["current_revision"] == 0

    no_reason = _clone(world, tokens["maintainer"], "default", reason="", key="idem-clone-09c")
    assert no_reason.status == 400, no_reason.payload
    assert no_reason.payload["code"] == "reason_required"
    assert _raw(world, "SELECT COUNT(*) AS n FROM workflow_policies")[0]["n"] == 1
    assert _events(world, "workflow.policy_changed") == []


@pytest.mark.parametrize(
    "extra,expected_field",
    [
        ({"transitions": []}, "transitions"),
        ({"initial_status": "open"}, "initial_status"),
        ({"policy_key_extra": 1}, "policy_key_extra"),
    ],
)
def test_clone_body_is_closed_set(world: World, extra: dict[str, Any], expected_field: str):
    """清单 10：body 多给 transitions / initial_status 等 ⇒ 400 invalid_argument / unknown_field。"""
    tokens = _seed(world)
    response = _clone(
        world, tokens["maintainer"], "default", extra=extra, key="idem-clone-10"
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_argument"
    assert response.payload["details"]["reason"] == "unknown_field"
    assert response.payload["details"]["field"] == expected_field
    assert _raw(world, "SELECT COUNT(*) AS n FROM workflow_policies")[0]["n"] == 1


# ══════════════════════════════════════════════════════════════════════════
# ③ 权限 / 幂等 / 审计 / 副作用
# ══════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("who", ["developer", "reporter", "outsider"])
def test_clone_rejected_for_below_maintainer(world: World, who: str):
    """清单 11：developer / reporter / outsider ⇒ 403 forbidden_role，零写入。"""
    tokens = _seed(world)
    response = _clone(world, tokens[who], "default", key=f"idem-clone-11-{who}")
    assert response.status == 403, response.payload
    assert response.payload["code"] == "forbidden_role"
    assert _raw(world, "SELECT COUNT(*) AS n FROM workflow_policies")[0]["n"] == 1
    assert _events(world, "workflow.policy_changed") == []


def test_clone_allowed_for_owner_and_maintainer_and_requires_auth(world: World):
    """清单 11：maintainer / owner ⇒ 201；无凭据 ⇒ 401。"""
    tokens = _seed(world)
    anonymous = _clone(world, None, "default", key="idem-clone-11a")
    assert anonymous.status == 401, anonymous.payload
    assert anonymous.payload["code"] == "unauthorized"

    for key, token in (("idem-clone-11b", tokens["maintainer"]), ("idem-clone-11c", tokens["owner"])):
        response = _clone(world, token, "default", policy_key=f"p_{key[-2:]}", key=key)
        assert response.status == 201, response.payload
    assert _raw(world, "SELECT COUNT(*) AS n FROM workflow_policies")[0]["n"] == 3


def test_clone_idempotent_replay_and_placeholder_release(world: World):
    """清单 12：同 key 同 body 重放不产生第二行 / 第二条事件；失败释放占位；换 body 冲突。"""
    tokens = _seed(world)
    taken = _call(
        world,
        "POST",
        "/v1/workflow/policies",
        token=tokens["maintainer"],
        body=_policy("taken", transitions=_base_edges("tk")),
        rev=0,
        key="idem-clone-12-taken",
    )
    assert taken.status == 201, taken.payload

    # 失败（duplicate_key）必须释放占位：同一个 key 换对 body 重试应成功，不是 in_progress
    failed = _clone(
        world, tokens["maintainer"], "default", policy_key="taken", key="idem-clone-12"
    )
    assert failed.status == 409, failed.payload
    assert failed.payload["details"]["reason"] == "duplicate_key"

    first = _clone(world, tokens["maintainer"], "default", policy_key="c1", key="idem-clone-12")
    assert first.status == 201, first.payload

    replay = _clone(world, tokens["maintainer"], "default", policy_key="c1", key="idem-clone-12")
    assert replay.status == 201, replay.payload
    assert replay.payload == first.payload
    assert _raw(
        world, "SELECT COUNT(*) AS n FROM workflow_policies WHERE policy_key = 'c1'"
    )[0]["n"] == 1
    clone_events = [
        e for e in _events(world, "workflow.policy_changed") if e["resource_id"] == "c1"
    ]
    assert len(clone_events) == 1

    conflict = _clone(world, tokens["maintainer"], "default", policy_key="c2", key="idem-clone-12")
    assert conflict.status == 409, conflict.payload
    assert conflict.payload["code"] == "idempotency_mismatch"

    # 参数非法（校验在占位之前）后换正参数同 key 重试 ⇒ 也不是 in_progress
    invalid = _clone(world, tokens["maintainer"], "default", policy_key="Bad", key="idem-clone-12b")
    assert invalid.status == 400, invalid.payload
    fixed = _clone(world, tokens["maintainer"], "default", policy_key="c3", key="idem-clone-12b")
    assert fixed.status == 201, fixed.payload


def test_clone_writes_single_audit_event_with_cloned_from(world: World):
    """清单 13：恰好 1 条 workflow.policy_changed（operation=clone + cloned_from + revision=1）。"""
    tokens = _seed(world)
    response = _clone(world, tokens["maintainer"], "default", key="idem-clone-13")
    assert response.status == 201, response.payload
    events = _events(world, "workflow.policy_changed")
    assert len(events) == 1
    row = events[0]
    assert row["resource_type"] == "workflow_policy"
    assert row["resource_id"] == "custom_flow"
    assert row["actor_uid"] == MAINTAINER_UID
    payload = _payload(row)
    assert payload["operation"] == "clone"
    assert payload["cloned_from"] == "default"
    assert payload["cloned_from_revision"] == 1
    assert payload["revision"] == 1
    assert payload["before"] is None
    assert payload["after"]["policy_key"] == "custom_flow"
    assert payload["reason"] == "从 default 起步"
    assert payload["actor"] == MAINTAINER_UID
    # 源策略不写事件
    assert [e for e in events if e["resource_id"] == "default"] == []


def test_clone_has_no_side_effects_on_bindings_issues_or_presets(world: World):
    """清单 14：绑定行 / Issue 的 workflow_policy_key / 角色预设全表不变。"""
    tokens = _seed(world)
    binding = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/workflow-bindings",
        token=tokens["maintainer"],
        body={
            "issue_type": "story",
            "business_line_key": BL,
            "policy_key": "default",
            "reason": "bind",
        },
        rev=0,
        key="idem-clone-14-bind",
    )
    assert binding.status == 200, binding.payload
    preset = _call(
        world,
        "PUT",
        f"/v1/workflow/role-presets/{BL}/reviewer",
        token=tokens["maintainer"],
        body={"assignee_uid": DEVELOPER_UID, "reason": "preset"},
        rev=0,
        key="idem-clone-14-preset",
    )
    assert preset.status == 200, preset.payload
    world.add_story("story-c1", PRJ)
    world.add_story("story-c2", PRJ)

    def snapshot() -> dict[str, Any]:
        return {
            "bindings": [
                dict(r)
                for r in _raw(
                    world,
                    "SELECT project_id, issue_type, business_line_key, policy_key, revision"
                    " FROM project_workflow_bindings ORDER BY project_id, issue_type, business_line_key",
                )
            ],
            "issues": [
                (r["id"], r["workflow_policy_key"])
                for r in _raw(world, "SELECT id, workflow_policy_key FROM issues ORDER BY id")
            ],
            "presets": [
                dict(r)
                for r in _raw(
                    world,
                    "SELECT business_line_key, role_key, assignee_uid, revision"
                    " FROM workflow_role_presets ORDER BY business_line_key, role_key",
                )
            ],
        }

    before = snapshot()
    response = _clone(world, tokens["maintainer"], "default", key="idem-clone-14")
    assert response.status == 201, response.payload
    assert snapshot() == before
    assert all(k == "default" for _, k in before["issues"])


# ══════════════════════════════════════════════════════════════════════════
# ④ CLI
# ══════════════════════════════════════════════════════════════════════════


def _run_cli(monkeypatch, capsys, *argv: str) -> tuple[int, str, str]:
    monkeypatch.setattr(sys, "argv", ["shepherd", *argv])
    args = cli._parse_args()
    rc = cli._handle_subcommand(args)
    out = capsys.readouterr()
    assert rc is not None, f"子命令没接上 dispatch：{argv!r}"
    return rc, out.out, out.err


def test_cli_workflow_policy_clone(cli_world, monkeypatch, capsys):
    """清单 15：CLI ``workflow policy clone`` 走真 argparse + dispatch + 命令层。"""
    world = cli_world
    db = world.db_path

    # 缺 --as ⇒ 退出 2 并提示
    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        "workflow",
        "policy",
        "clone",
        "default",
        "--key",
        "c1",
        "--name",
        "X",
        "--reason",
        "r",
        "--db",
        db,
    )
    assert rc == 2, (out, err)
    assert "--as" in err

    # 正常：退出 0 且 --json 输出含 policy_key=c1
    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        "workflow",
        "policy",
        "clone",
        "default",
        "--key",
        "c1",
        "--name",
        "X",
        "--reason",
        "r",
        "--as",
        MAINTAINER_UID,
        "--db",
        db,
        "--json",
    )
    assert rc == 0, (out, err)
    payload = json.loads(out)
    assert payload["policy"]["policy_key"] == "c1"
    assert payload["cloned_from"] == "default"
    assert payload["cloned_from_revision"] == 1
    assert payload["revision"] == 1
    assert _raw(
        world, "SELECT COUNT(*) AS n FROM workflow_policies WHERE policy_key = 'c1'"
    )[0]["n"] == 1

    # 非 --json 文本输出一行
    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        "workflow",
        "policy",
        "clone",
        "default",
        "--key",
        "c2",
        "--name",
        "Y",
        "--reason",
        "r",
        "--as",
        MAINTAINER_UID,
        "--db",
        db,
    )
    assert rc == 0, (out, err)
    assert "cloned policy c2 from default (source rev=1) → rev=1" in out

    # 非 maintainer ⇒ 退出 1，打印 forbidden_role
    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        "workflow",
        "policy",
        "clone",
        "default",
        "--key",
        "c3",
        "--name",
        "Z",
        "--reason",
        "r",
        "--as",
        DEVELOPER_UID,
        "--db",
        db,
    )
    assert rc == 1, (out, err)
    assert "forbidden_role" in err

    # 同参数重跑（新 key 已被占用）⇒ 409 冲突退出 1
    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        "workflow",
        "policy",
        "clone",
        "default",
        "--key",
        "c1",
        "--name",
        "X",
        "--reason",
        "r",
        "--as",
        MAINTAINER_UID,
        "--db",
        db,
    )
    assert rc == 1, (out, err)
    assert "version_conflict" in err


@pytest.fixture()
def cli_world(tmp_path, monkeypatch):
    """给 CLI 用例的 World：只建项目与三个主体（owner / maintainer / developer）。

    主体用 ``kind='human'`` 账号（CLI 的 ``--as <uid>`` 直接用 uid 造
    ``Credential(uid=...)``，智能体账号还要求归属绑定的 authz 版本一致）。
    """
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        w.add_project(PRJ, name="CLI 项目", project_key="WFC")
        w.add_account(OWNER_UID, kind="human")
        w.add_account(MAINTAINER_UID, kind="human")
        w.add_account(DEVELOPER_UID, kind="human")
        w.add_member(OWNER_UID, "owner", project_id=PRJ)
        w.add_member(MAINTAINER_UID, "maintainer", project_id=PRJ)
        w.add_member(DEVELOPER_UID, "developer", project_id=PRJ)
        yield w
    finally:
        w.close()


# ══════════════════════════════════════════════════════════════════════════
# ⑤ M2 · 存量 Issue 重绑（POST /v1/workflow/policies/{policyKey}/rebind-issues）
# ══════════════════════════════════════════════════════════════════════════

TARGET = "custom_flow"
PRJ_B = "prj-wf-rebind-b"


def _target_edges() -> list[dict[str, Any]]:
    """目标策略的迁移边：open → in_progress → resolved → done（节点集 4 个）。"""
    return [
        {
            "transition_key": "cf_start",
            "from_status": "open",
            "to_status": "in_progress",
            "effect": "start",
            "allowed_roles": ["handler"],
        },
        {
            "transition_key": "cf_resolve",
            "from_status": "in_progress",
            "to_status": "resolved",
            "effect": "resolve",
            "allowed_roles": ["handler"],
        },
        {
            "transition_key": "cf_confirm",
            "from_status": "resolved",
            "to_status": "done",
            "effect": "confirm",
            "allowed_roles": ["issue_owner"],
        },
    ]


def _create_target(
    world: World,
    token: str,
    key: str = TARGET,
    edges: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    response = _call(
        world,
        "POST",
        "/v1/workflow/policies",
        token=token,
        body=_policy(key, transitions=edges if edges is not None else _target_edges()),
        rev=0,
        key=f"idem-rebind-target-{key}",
    )
    assert response.status == 201, response.payload
    return response.payload["policy"]


def _rev(world: World, token: str, key: str = TARGET) -> int:
    """策略当前 revision（从 ``GET /v1/workflow`` 读，不猜）。"""
    catalog = _call(world, "GET", "/v1/workflow", token=token)
    assert catalog.status == 200, catalog.payload
    return int(
        next(p for p in catalog.payload["policies"] if p["policy_key"] == key)["revision"]
    )


def _add_issue(
    world: World,
    issue_id: str,
    project_id: str = PRJ,
    *,
    status: str = "open",
    issue_type: str = "story",
    business_line_key: str = "",
    policy_key: str | None = None,
    archived_at: str | None = None,
    assignee: str = "",
) -> str:
    world.add_story(issue_id, project_id, status=status, type=issue_type)
    _exec(
        world,
        "UPDATE issues SET business_line_key = ?, assignee = ? WHERE id = ?",
        (business_line_key, assignee, issue_id),
    )
    if policy_key is not None:
        _exec(
            world,
            "UPDATE issues SET workflow_policy_key = ? WHERE id = ?",
            (policy_key, issue_id),
        )
    if archived_at is not None:
        _exec(
            world, "UPDATE issues SET archived_at = ? WHERE id = ?", (archived_at, issue_id)
        )
    return issue_id


def _rebind(
    world: World,
    token: str | None,
    target: str = TARGET,
    *,
    body: dict[str, Any] | None = None,
    rev: int | None = None,
    key: str | None = None,
    headers: dict[str, str] | None = None,
    **fields: Any,
):
    payload: dict[str, Any] = {"reason": "重绑"}
    payload.update(fields)
    if body is not None:
        payload = body
    return _call(
        world,
        "POST",
        f"/v1/workflow/policies/{target}/rebind-issues",
        token=token,
        body=payload,
        rev=rev,
        key=key,
        headers=headers,
    )


def _issues(world: World, project_id: str | None = None) -> dict[str, dict[str, Any]]:
    if project_id is None:
        rows = _raw(world, "SELECT * FROM issues ORDER BY id")
    else:
        rows = _raw(
            world, "SELECT * FROM issues WHERE project_id = ? ORDER BY id", (project_id,)
        )
    return {r["id"]: dict(r) for r in rows}


def _bind_row(world: World, project_id: str, issue_type: str, bl: str, policy_key: str) -> None:
    _exec(
        world,
        "INSERT INTO project_workflow_bindings (project_id, issue_type, business_line_key,"
        " policy_key, bound_by, bound_at_ms, revision) VALUES (?, ?, ?, ?, 'uid-seed', 1, 1)",
        (project_id, issue_type, bl, policy_key),
    )


def _issue_events(world: World) -> list[sqlite3.Row]:
    return _raw(
        world,
        "SELECT * FROM domain_events WHERE action = 'issue.workflow_policy_changed'"
        " ORDER BY id",
    )


# ── ① 过滤模式 happy path ───────────────────────────────────────────────────


def test_rebind_filter_mode_rebinds_eligible_issues(world: World):
    """清单 16：5 个 default Issue 全在目标节点集内 ⇒ 5/5/5，revision +1，其余列不动。"""
    tokens = _seed(world)
    _create_target(world, tokens["maintainer"])
    rev = _rev(world, tokens["maintainer"])
    for index, status in enumerate(
        ["open", "in_progress", "resolved", "done", "open"], start=1
    ):
        _add_issue(world, f"iss-r{index}", status=status, policy_key="default", assignee="uid-x")
    before = _issues(world)

    response = _rebind(
        world,
        tokens["maintainer"],
        body={"project_id": PRJ, "from_policy_key": "default", "reason": "项目切自定义策略"},
        rev=rev,
        key="idem-rebind-16",
    )
    assert response.status == 200, response.payload
    payload = response.payload
    assert payload["policy_key"] == TARGET
    assert payload["policy_revision"] == rev
    assert payload["dry_run"] is False
    assert payload["matched"] == 5
    assert payload["planned"] == 5
    assert payload["applied"] == 5
    assert payload["changed"] is True
    assert payload["skipped"] == []
    assert payload["skipped_counts"] == {}
    assert len(payload["items"]) == 5
    for item in payload["items"]:
        assert item["from_policy_key"] == "default"
        assert item["to_policy_key"] == TARGET
        assert item["revision"] == before[item["issue_id"]]["revision"] + 1

    after = _issues(world)
    for issue_id, row in before.items():
        assert after[issue_id]["workflow_policy_key"] == TARGET
        assert after[issue_id]["revision"] == row["revision"] + 1
        # 只改 workflow_policy_key / revision / updated_at，其余列一字不动
        assert after[issue_id]["status"] == row["status"]
        assert after[issue_id]["assignee"] == row["assignee"]
        assert after[issue_id]["updated_at"] != row["updated_at"]
    assert len(_issue_events(world)) == 5


def test_rebind_skips_issue_status_not_in_target_policy(world: World):
    """清单 17：停在目标策略没有的 reviewed ⇒ 跳过并报告，那一行零改动。"""
    tokens = _seed(world)
    _create_target(world, tokens["maintainer"])
    rev = _rev(world, tokens["maintainer"])
    for index in range(4):
        _add_issue(world, f"iss-ok{index}", status="open", policy_key="default")
    _add_issue(world, "iss-reviewed", status="reviewed", policy_key="default")
    before = _issues(world)

    response = _rebind(
        world,
        tokens["maintainer"],
        body={"project_id": PRJ, "from_policy_key": "default", "reason": "rb"},
        rev=rev,
        key="idem-rebind-17",
    )
    assert response.status == 200, response.payload
    payload = response.payload
    assert (payload["matched"], payload["planned"], payload["applied"]) == (5, 4, 4)
    assert payload["skipped_counts"] == {"status_not_in_target_policy": 1}
    assert len(payload["skipped"]) == 1
    skipped = payload["skipped"][0]
    assert skipped["issue_id"] == "iss-reviewed"
    assert skipped["project_id"] == PRJ
    assert skipped["status"] == "reviewed"
    assert skipped["current_policy_key"] == "default"
    assert skipped["reason"] == "status_not_in_target_policy"

    after = _issues(world)
    assert after["iss-reviewed"]["workflow_policy_key"] == "default"
    assert after["iss-reviewed"]["revision"] == before["iss-reviewed"]["revision"]
    assert len(_issue_events(world)) == 4


def test_rebind_explicit_ids_skip_reasons_and_priority(world: World):
    """清单 18/19/20：already / archived 的跳过原因与优先级（archived 先命中）。"""
    tokens = _seed(world)
    _create_target(world, tokens["maintainer"])
    rev = _rev(world, tokens["maintainer"])
    _add_issue(world, "iss-ready", status="open", policy_key=TARGET)
    _add_issue(
        world, "iss-arch", status="open", policy_key="default", archived_at="2026-01-02 00:00:00"
    )
    _add_issue(
        world,
        "iss-arch-target",
        status="open",
        policy_key=TARGET,
        archived_at="2026-01-02 00:00:00",
    )
    _add_issue(world, "iss-move", status="open", policy_key="default")

    response = _rebind(
        world,
        tokens["maintainer"],
        body={
            "issue_ids": ["iss-ready", "iss-arch", "iss-arch-target", "iss-move"],
            "reason": "显式名单",
        },
        rev=rev,
        key="idem-rebind-18",
    )
    assert response.status == 200, response.payload
    payload = response.payload
    assert payload["matched"] == 4
    assert payload["planned"] == 1
    assert payload["applied"] == 1
    reasons = {entry["issue_id"]: entry["reason"] for entry in payload["skipped"]}
    assert reasons == {
        "iss-ready": "already_on_target_policy",
        "iss-arch": "archived",
        "iss-arch-target": "archived",
    }
    assert payload["skipped_counts"] == {"archived": 2, "already_on_target_policy": 1}
    rows = _issues(world)
    assert rows["iss-move"]["workflow_policy_key"] == TARGET
    assert rows["iss-ready"]["workflow_policy_key"] == TARGET
    assert rows["iss-ready"]["revision"] == 0
    assert len(_issue_events(world)) == 1


def test_rebind_filter_selectors_status_type_business_line_and_legacy_key(world: World):
    """清单 21：status / issue_type / business_line_key 过滤生效；空串老行按 default 算。"""
    tokens = _seed(world)
    _create_target(world, tokens["maintainer"])
    rev = _rev(world, tokens["maintainer"])
    _add_issue(world, "iss-open-legacy", status="open", policy_key="")
    _add_issue(world, "iss-prog", status="in_progress", policy_key="default")
    _add_issue(world, "iss-bug", status="open", issue_type="bug", policy_key="default")
    _add_issue(world, "iss-bl", status="open", business_line_key=BL, policy_key="default")
    _add_issue(world, "iss-elsewhere", status="open", policy_key="elsewhere")

    base = {"project_id": PRJ, "from_policy_key": "default", "reason": "筛", "dry_run": True}
    all_hits = _rebind(world, tokens["maintainer"], body=base, rev=rev, key="idem-rebind-21a")
    assert all_hits.status == 200, all_hits.payload
    assert all_hits.payload["matched"] == 4
    assert "iss-elsewhere" not in {i["issue_id"] for i in all_hits.payload["items"]}

    only_prog = _rebind(
        world,
        tokens["maintainer"],
        body={**base, "status": ["in_progress"]},
        rev=rev,
        key="idem-rebind-21b",
    )
    assert only_prog.status == 200, only_prog.payload
    assert [i["issue_id"] for i in only_prog.payload["items"]] == ["iss-prog"]

    only_bug = _rebind(
        world,
        tokens["maintainer"],
        body={**base, "issue_type": "bug"},
        rev=rev,
        key="idem-rebind-21c",
    )
    assert only_bug.status == 200, only_bug.payload
    assert [i["issue_id"] for i in only_bug.payload["items"]] == ["iss-bug"]

    only_bl = _rebind(
        world,
        tokens["maintainer"],
        body={**base, "business_line_key": BL},
        rev=rev,
        key="idem-rebind-21d",
    )
    assert only_bl.status == 200, only_bl.payload
    assert [i["issue_id"] for i in only_bl.payload["items"]] == ["iss-bl"]

    real = _rebind(
        world,
        tokens["maintainer"],
        body={
            "project_id": PRJ,
            "from_policy_key": "default",
            "status": ["open"],
            "issue_type": "story",
            "reason": "只迁这两个",
        },
        rev=rev,
        key="idem-rebind-21e",
    )
    assert real.status == 200, real.payload
    assert sorted(i["issue_id"] for i in real.payload["items"]) == ["iss-bl", "iss-open-legacy"]
    rows = _issues(world)
    assert rows["iss-prog"]["workflow_policy_key"] == "default"
    assert rows["iss-bug"]["workflow_policy_key"] == "default"
    assert rows["iss-elsewhere"]["workflow_policy_key"] == "elsewhere"


def test_rebind_explicit_ids_cross_projects(world: World):
    """清单 22：显式名单跨两个项目 ⇒ 都写；两条事件各带自己的 project_id。"""
    tokens = _seed(world)
    world.add_project(PRJ_B, name="B 项目", project_key="WFB")
    world.add_member(OWNER_UID, "owner", project_id=PRJ_B)
    world.add_member(MAINTAINER_UID, "maintainer", project_id=PRJ_B)
    _create_target(world, tokens["maintainer"])
    rev = _rev(world, tokens["maintainer"])
    _add_issue(world, "iss-p1", project_id=PRJ, policy_key="default")
    _add_issue(world, "iss-p2", project_id=PRJ_B, policy_key="default")

    response = _rebind(
        world,
        tokens["maintainer"],
        body={"issue_ids": ["iss-p1", "iss-p2"], "reason": "跨项目"},
        rev=rev,
        key="idem-rebind-22",
    )
    assert response.status == 200, response.payload
    assert response.payload["applied"] == 2
    assert sorted(i["issue_id"] for i in response.payload["items"]) == ["iss-p1", "iss-p2"]
    rows = _issues(world)
    assert rows["iss-p1"]["workflow_policy_key"] == TARGET
    assert rows["iss-p2"]["workflow_policy_key"] == TARGET
    events = _issue_events(world)
    assert sorted(e["project_id"] for e in events) == sorted([PRJ, PRJ_B])
    assert sorted(e["resource_id"] for e in events) == ["iss-p1", "iss-p2"]


def test_rebind_explicit_missing_issue_is_404_and_writes_nothing(world: World):
    """清单 23：名单里有查不到的 id ⇒ 404 story_not_found（details.issue_id），零写入。"""
    tokens = _seed(world)
    _create_target(world, tokens["maintainer"])
    rev = _rev(world, tokens["maintainer"])
    _add_issue(world, "iss-good", policy_key="default")

    response = _rebind(
        world,
        tokens["maintainer"],
        body={"issue_ids": ["iss-good", "iss-ghost"], "reason": "名单"},
        rev=rev,
        key="idem-rebind-23",
    )
    assert response.status == 404, response.payload
    assert response.payload["code"] == "story_not_found"
    assert _issues(world)["iss-good"]["workflow_policy_key"] == "default"
    assert _issue_events(world) == []


# ── ② 权限 ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("who", ["developer", "reporter"])
def test_rebind_filter_mode_rejected_for_below_maintainer(world: World, who: str):
    """清单 24：过滤模式里 developer / reporter ⇒ 403 forbidden_role 零写入。"""
    tokens = _seed(world)
    _create_target(world, tokens["maintainer"])
    rev = _rev(world, tokens["maintainer"])
    _add_issue(world, "iss-perm", policy_key="default")

    response = _rebind(
        world,
        tokens[who],
        body={"project_id": PRJ, "from_policy_key": "default", "reason": "rb"},
        rev=rev,
        key=f"idem-rebind-24-{who}",
    )
    assert response.status == 403, response.payload
    assert response.payload["code"] == "forbidden_role"
    assert _issues(world)["iss-perm"]["workflow_policy_key"] in ("", "default")
    assert _issue_events(world) == []


def test_rebind_explicit_ids_requires_manage_in_every_project(world: World):
    """清单 24：跨两项目、只在其中一个项目是 maintainer ⇒ 403 且两项目都零写入。"""
    tokens = _seed(world)
    world.add_project(PRJ_B, name="B 项目", project_key="WFB")
    world.add_member(OWNER_UID, "owner", project_id=PRJ_B)
    # 在 PRJ_B 里只是 developer（成员但角色不足 ⇒ 403 forbidden_role + project_id）
    world.add_member(MAINTAINER_UID, "developer", project_id=PRJ_B)
    _create_target(world, tokens["maintainer"])
    rev = _rev(world, tokens["maintainer"])
    _add_issue(world, "iss-in-a", project_id=PRJ, policy_key="default")
    _add_issue(world, "iss-in-b", project_id=PRJ_B, policy_key="default")

    response = _rebind(
        world,
        tokens["maintainer"],
        body={"issue_ids": ["iss-in-a", "iss-in-b"], "reason": "跨项目"},
        rev=rev,
        key="idem-rebind-24b",
    )
    assert response.status == 403, response.payload
    assert response.payload["code"] == "forbidden_role"
    assert response.payload["details"]["project_id"] == PRJ_B
    rows = _issues(world)
    assert rows["iss-in-a"]["workflow_policy_key"] in ("", "default")
    assert rows["iss-in-b"]["workflow_policy_key"] in ("", "default")
    assert _issue_events(world) == []


# ── ③ 目标 / 源 / 项目都不存在 ──────────────────────────────────────────────


def test_rebind_target_source_and_project_must_exist(world: World):
    """清单 25：目标策略 / from_policy_key / 项目不存在 ⇒ 404，零写入。"""
    tokens = _seed(world)
    _create_target(world, tokens["maintainer"])
    rev = _rev(world, tokens["maintainer"])
    _add_issue(world, "iss-t", policy_key="default")

    missing_target = _rebind(
        world,
        tokens["maintainer"],
        target="ghost_flow",
        body={"issue_ids": ["iss-t"], "reason": "rb"},
        rev=0,
        key="idem-rebind-25a",
    )
    assert missing_target.status == 404, missing_target.payload
    assert missing_target.payload["code"] == "workflow_not_found"
    assert missing_target.payload["details"]["policy_key"] == "ghost_flow"

    missing_source = _rebind(
        world,
        tokens["maintainer"],
        body={"project_id": PRJ, "from_policy_key": "ghost_flow", "reason": "rb"},
        rev=rev,
        key="idem-rebind-25b",
    )
    assert missing_source.status == 404, missing_source.payload
    assert missing_source.payload["code"] == "workflow_not_found"
    assert missing_source.payload["details"]["policy_key"] == "ghost_flow"
    assert missing_source.payload["details"]["source"] == "filter"

    missing_project = _rebind(
        world,
        tokens["maintainer"],
        body={"project_id": "prj-ghost", "from_policy_key": "default", "reason": "rb"},
        rev=rev,
        key="idem-rebind-25c",
    )
    assert missing_project.status == 404, missing_project.payload
    assert missing_project.payload["code"] == "project_not_found"
    assert _issues(world)["iss-t"]["workflow_policy_key"] == "default"
    assert _issue_events(world) == []


def test_rebind_bad_target_config_is_400_and_writes_nothing(world: World):
    """清单 25：目标策略坏配置（引用已软删状态）⇒ 400 invalid_workflow_config 零写入。"""
    tokens = _seed(world)
    status = _call(
        world,
        "POST",
        "/v1/workflow/statuses",
        token=tokens["maintainer"],
        body={"key": "triage", "label": "Triage", "category": "todo", "reason": "need triage"},
        rev=0,
        key="idem-rebind-25d-status",
    )
    assert status.status == 201, status.payload
    _create_target(
        world,
        tokens["maintainer"],
        key="broken_target",
        edges=[
            {
                "transition_key": "bt_triage",
                "from_status": "open",
                "to_status": "triage",
                "effect": "normal",
                "allowed_roles": ["handler"],
            }
        ],
    )
    _exec(world, "UPDATE workflow_statuses SET deleted_at_ms = 1 WHERE key = 'triage'")
    rev = _rev(world, tokens["maintainer"], "broken_target")
    _add_issue(world, "iss-badcfg", policy_key="default")

    response = _rebind(
        world,
        tokens["maintainer"],
        target="broken_target",
        body={"issue_ids": ["iss-badcfg"], "reason": "rb"},
        rev=rev,
        key="idem-rebind-25e",
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_workflow_config"
    assert response.payload["details"]["reason"] == "unknown_to_status"
    assert _issues(world)["iss-badcfg"]["workflow_policy_key"] == "default"
    assert _issue_events(world) == []


# ── ④ 选择器非法矩阵 ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "fields,expected_reason",
    [
        ({"issue_ids": ["iss-1"], "project_id": PRJ, "from_policy_key": "default"},
         "selector_mode_conflict"),
        ({}, "selector_required"),
        ({"project_id": PRJ}, "from_policy_key_required"),
        ({"status": ["open"]}, "filter_without_project"),
        ({"issue_ids": []}, "issue_ids_empty"),
        ({"issue_ids": [f"iss-{i}" for i in range(501)]}, "issue_ids_too_many"),
        ({"issue_ids": ["iss-1", "iss-1"]}, "duplicate_issue_id"),
        ({"issue_ids": ["iss-1", ""]}, "invalid_issue_id"),
        ({"project_id": PRJ, "from_policy_key": "default", "issue_type": "*"},
         "invalid_issue_type"),
        ({"project_id": PRJ, "from_policy_key": "default", "business_line_key": "*"},
         "invalid_business_line_key"),
        ({"project_id": PRJ, "from_policy_key": "default", "status": ["ghost_status"]},
         "invalid_status_filter"),
        ({"issue_ids": ["iss-1"], "status": ["open"]}, "filter_without_project"),
    ],
)
def test_rebind_rejects_illegal_selectors(
    world: World, fields: dict[str, Any], expected_reason: str
):
    """清单 26：选择器非法矩阵 —— 逐条 400 invalid_argument + details.reason，零写入。"""
    tokens = _seed(world)
    _create_target(world, tokens["maintainer"])
    rev = _rev(world, tokens["maintainer"])
    _add_issue(world, "iss-1", policy_key="default")
    _add_issue(world, "iss-2", policy_key="default")
    body = {"reason": "非法", **fields}

    response = _rebind(
        world,
        tokens["maintainer"],
        body=body,
        rev=rev,
        key=f"idem-rebind-26-{expected_reason}-{len(fields)}",
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_argument"
    assert response.payload["details"]["reason"] == expected_reason
    assert _issues(world)["iss-1"]["workflow_policy_key"] == "default"
    assert _issue_events(world) == []


def test_rebind_body_is_closed_set(world: World):
    """清单 26 附带：未知 body 字段 ⇒ 400 invalid_argument / unknown_field。"""
    tokens = _seed(world)
    _create_target(world, tokens["maintainer"])
    rev = _rev(world, tokens["maintainer"])
    _add_issue(world, "iss-1", policy_key="default")
    response = _rebind(
        world,
        tokens["maintainer"],
        body={"issue_ids": ["iss-1"], "reason": "rb", "policy_key": TARGET},
        rev=rev,
        key="idem-rebind-26z",
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_argument"
    assert response.payload["details"]["reason"] == "unknown_field"
    assert response.payload["details"]["field"] == "policy_key"
    assert _issues(world)["iss-1"]["workflow_policy_key"] == "default"


# ── ⑤ 头 / If-Match / reason ────────────────────────────────────────────────


def test_rebind_headers_if_match_and_reason(world: World):
    """清单 27：缺 Idempotency-Key / 缺 If-Match / 旧 rev 409 / 缺 reason。"""
    tokens = _seed(world)
    _create_target(world, tokens["maintainer"])
    rev = _rev(world, tokens["maintainer"])
    _add_issue(world, "iss-h", policy_key="default")
    body = {"issue_ids": ["iss-h"], "reason": "rb"}

    no_key = _rebind(world, tokens["maintainer"], body=body, rev=rev, key=None)
    assert no_key.status == 400, no_key.payload
    assert no_key.payload["details"]["reason"] == "idempotency_key_required"

    no_match = _rebind(world, tokens["maintainer"], body=body, rev=None, key="idem-rebind-27a")
    assert no_match.status == 400, no_match.payload
    assert no_match.payload["details"]["reason"] == "if_match_required"

    patched = _call(
        world,
        "PATCH",
        f"/v1/workflow/policies/{TARGET}",
        token=tokens["maintainer"],
        body={"name": "改名了", "reason": "改名"},
        rev=rev,
        key="idem-rebind-27-patch",
    )
    assert patched.status == 200, patched.payload

    stale = _rebind(world, tokens["maintainer"], body=body, rev=rev, key="idem-rebind-27b")
    assert stale.status == 409, stale.payload
    assert stale.payload["code"] == "version_conflict"
    assert stale.payload["details"]["current_revision"] == rev + 1
    assert _issues(world)["iss-h"]["workflow_policy_key"] == "default"

    no_reason = _rebind(
        world,
        tokens["maintainer"],
        body={"issue_ids": ["iss-h"]},
        rev=rev + 1,
        key="idem-rebind-27c",
    )
    assert no_reason.status == 400, no_reason.payload
    assert no_reason.payload["code"] == "reason_required"
    assert _issues(world)["iss-h"]["workflow_policy_key"] == "default"
    assert _issue_events(world) == []


# ── ⑥ dry-run / 幂等 / 审计 ─────────────────────────────────────────────────


def test_rebind_dry_run_matches_real_run_and_is_not_idempotent_registered(world: World):
    """清单 28/29：dry-run 与真跑同形、库零改动、不登记幂等 ⇒ 同 key 真跑真的写。"""
    tokens = _seed(world)
    _create_target(world, tokens["maintainer"])
    rev = _rev(world, tokens["maintainer"])
    for index in range(3):
        _add_issue(world, f"iss-d{index}", status="open", policy_key="default")
    _add_issue(world, "iss-d-reviewed", status="reviewed", policy_key="default")
    before = _issues(world)
    idem_before = _raw(world, "SELECT COUNT(*) AS n FROM idempotency_keys")[0]["n"]
    selector = {"project_id": PRJ, "from_policy_key": "default", "reason": "先数后写"}

    dry = _rebind(
        world,
        tokens["maintainer"],
        body={**selector, "dry_run": True},
        rev=rev,
        key="idem-rebind-28",
    )
    assert dry.status == 200, dry.payload
    planned = dry.payload
    assert planned["dry_run"] is True
    assert planned["matched"] == 4
    assert planned["planned"] == 3
    assert planned["applied"] == 0
    assert planned["changed"] is False
    assert planned["skipped_counts"] == {"status_not_in_target_policy": 1}
    assert len(planned["items"]) == 3
    assert all(item["revision"] == 0 for item in planned["items"])
    assert _issues(world) == before
    assert _issue_events(world) == []
    assert _raw(world, "SELECT COUNT(*) AS n FROM idempotency_keys")[0]["n"] == idem_before

    real = _rebind(world, tokens["maintainer"], body=selector, rev=rev, key="idem-rebind-28")
    assert real.status == 200, real.payload
    assert real.payload["dry_run"] is False
    assert real.payload["planned"] == planned["planned"]
    assert real.payload["applied"] == planned["planned"]
    assert real.payload["changed"] is True
    assert real.payload["skipped"] == planned["skipped"]
    assert len(_issue_events(world)) == 3


def test_rebind_idempotent_replay_conflict_and_rerun(world: World):
    """清单 30：同 key 同 body 重放 ⇒ 原响应；换 body ⇒ 冲突；换新 key 重跑 ⇒ matched=0。"""
    tokens = _seed(world)
    _create_target(world, tokens["maintainer"])
    rev = _rev(world, tokens["maintainer"])
    for index in range(2):
        _add_issue(world, f"iss-i{index}", policy_key="default")
    body = {"project_id": PRJ, "from_policy_key": "default", "reason": "幂等"}

    first = _rebind(world, tokens["maintainer"], body=body, rev=rev, key="idem-rebind-30")
    assert first.status == 200, first.payload
    assert first.payload["applied"] == 2
    rows_after_first = _issues(world)
    events_after_first = len(_issue_events(world))

    replay = _rebind(world, tokens["maintainer"], body=body, rev=rev, key="idem-rebind-30")
    assert replay.status == 200, replay.payload
    assert replay.payload == first.payload
    assert _issues(world) == rows_after_first
    assert len(_issue_events(world)) == events_after_first

    mismatch = _rebind(
        world,
        tokens["maintainer"],
        body={**body, "reason": "不同 body"},
        rev=rev,
        key="idem-rebind-30",
    )
    assert mismatch.status == 409, mismatch.payload
    assert mismatch.payload["code"] == "idempotency_mismatch"

    rerun = _rebind(world, tokens["maintainer"], body=body, rev=rev, key="idem-rebind-30b")
    assert rerun.status == 200, rerun.payload
    assert rerun.payload["matched"] == 0
    assert rerun.payload["planned"] == 0
    assert rerun.payload["applied"] == 0
    assert rerun.payload["changed"] is False
    assert rerun.payload["items"] == []
    assert rerun.payload["skipped"] == []
    assert len(_issue_events(world)) == events_after_first


def test_rebind_events_shape_and_envelope(world: World):
    """清单 31：每个被改 Issue 一条 issue.workflow_policy_changed，payload 齐全。"""
    tokens = _seed(world)
    _create_target(world, tokens["maintainer"])
    rev = _rev(world, tokens["maintainer"])
    _add_issue(world, "iss-e1", status="open", policy_key="default", assignee="uid-a")
    _add_issue(world, "iss-e2", status="in_progress", policy_key="default")

    response = _rebind(
        world,
        tokens["maintainer"],
        body={"project_id": PRJ, "from_policy_key": "default", "reason": "批量迁移"},
        rev=rev,
        key="idem-rebind-31",
    )
    assert response.status == 200, response.payload
    events = _issue_events(world)
    assert len(events) == 2
    for row in events:
        assert row["resource_type"] == "issue"
        assert row["project_id"] == PRJ
        assert row["actor_uid"] == MAINTAINER_UID
        assert row["before_rev"] == 0
        assert row["after_rev"] == 1
        assert row["idempotency_key"] == "idem-rebind-31"
    assert len({row["request_id"] for row in events}) == 1
    assert events[0]["request_id"]
    statuses = {row["resource_id"]: row["resource_id"] for row in events}
    assert set(statuses) == {"iss-e1", "iss-e2"}
    first_payload = _payload(events[0])
    assert first_payload["operation"] == "rebind"
    assert first_payload["from_policy_key"] == "default"
    assert first_payload["to_policy_key"] == TARGET
    assert first_payload["status"] in ("open", "in_progress")
    assert first_payload["reason"] == "批量迁移"
    assert first_payload["actor"] == MAINTAINER_UID
    assert first_payload["before"] == {
        "status": first_payload["status"],
        "policy_key": "default",
    }
    assert first_payload["after"] == {
        "status": first_payload["status"],
        "policy_key": TARGET,
    }


# ── ⑦ 读面 ──────────────────────────────────────────────────────────────────


def test_rebind_updates_workflow_and_event_read_faces(world: World):
    """清单 33：GET issue workflow / issue events / project events 都反映新策略。"""
    tokens = _seed(world)
    _create_target(world, tokens["maintainer"])
    rev = _rev(world, tokens["maintainer"])
    _add_issue(world, "iss-read", status="open", policy_key="default")

    response = _rebind(
        world,
        tokens["maintainer"],
        body={"project_id": PRJ, "from_policy_key": "default", "reason": "读面"},
        rev=rev,
        key="idem-rebind-33",
    )
    assert response.status == 200, response.payload

    workflow = _call(world, "GET", "/v1/issues/iss-read/workflow", token=tokens["developer"])
    assert workflow.status == 200, workflow.payload
    assert workflow.payload["workflow_policy_key"] == TARGET
    assert workflow.payload["policy"]["policy_key"] == TARGET
    assert {t["transition_key"] for t in workflow.payload["available_transitions"]} == {
        "cf_start"
    }

    detail = _call(world, "GET", "/v1/issues/iss-read", token=tokens["developer"])
    assert detail.status == 200, detail.payload

    timeline = _call(world, "GET", "/v1/issues/iss-read/events", token=tokens["developer"])
    assert timeline.status == 200, timeline.payload
    actions = [item.get("action") for item in timeline.payload["items"]]
    assert "issue.workflow_policy_changed" in actions

    project_events = _call(
        world,
        "GET",
        f"/v1/projects/{PRJ}/events?types=issue.workflow_policy_changed",
        token=tokens["developer"],
    )
    assert project_events.status == 200, project_events.payload
    items = project_events.payload["items"]
    assert [item["resource_id"] for item in items] == ["iss-read"]
    assert items[0]["request_id"]


# ── ⑧ 绑定漂移块 ────────────────────────────────────────────────────────────


def test_binding_drift_block_reports_forward_only_state(world: World):
    """清单 34：PUT/GET 绑定都带 existing_issues 派生快照；重绑后 on_policy 上涨。"""
    tokens = _seed(world)
    _create_target(world, tokens["maintainer"])
    _add_issue(world, "iss-m1", status="open", policy_key="default")
    _add_issue(world, "iss-m2", status="in_progress", policy_key="default")
    _add_issue(world, "iss-m3", status="reviewed", policy_key="default")

    put = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/workflow-bindings",
        token=tokens["maintainer"],
        body={
            "issue_type": "*",
            "business_line_key": "*",
            "policy_key": TARGET,
            "reason": "项目切策略",
        },
        rev=0,
        key="idem-rebind-34a",
    )
    assert put.status == 200, put.payload
    drift = put.payload["existing_issues"]
    assert drift == {
        "matched": 3,
        "on_policy": 0,
        "on_other_policy": 3,
        "by_policy": [{"policy_key": "default", "count": 3}],
    }
    assert put.payload["binding"]["existing_issues"] == drift

    listed = _call(
        world, "GET", f"/v1/projects/{PRJ}/workflow-bindings", token=tokens["maintainer"]
    )
    assert listed.status == 200, listed.payload
    row = next(b for b in listed.payload["bindings"] if b["policy_key"] == TARGET)
    assert row["existing_issues"] == drift

    again = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/workflow-bindings",
        token=tokens["maintainer"],
        body={
            "issue_type": "*",
            "business_line_key": "*",
            "policy_key": TARGET,
            "reason": "同值再写",
        },
        rev=put.payload["revision"],
        key="idem-rebind-34b",
    )
    assert again.status == 200, again.payload
    assert again.payload["changed"] is False
    assert again.payload["existing_issues"] == drift

    rev = _rev(world, tokens["maintainer"])
    reb = _rebind(
        world,
        tokens["maintainer"],
        body={"project_id": PRJ, "from_policy_key": "default", "reason": "重绑"},
        rev=rev,
        key="idem-rebind-34c",
    )
    assert reb.status == 200, reb.payload
    assert reb.payload["applied"] == 2

    listed2 = _call(
        world, "GET", f"/v1/projects/{PRJ}/workflow-bindings", token=tokens["maintainer"]
    )
    assert listed2.status == 200, listed2.payload
    row2 = next(b for b in listed2.payload["bindings"] if b["policy_key"] == TARGET)
    assert row2["existing_issues"] == {
        "matched": 3,
        "on_policy": 2,
        "on_other_policy": 1,
        "by_policy": [
            {"policy_key": TARGET, "count": 2},
            {"policy_key": "default", "count": 1},
        ],
    }


# ── ⑨ 纯函数：绑定优先级 / 可达节点集 ────────────────────────────────────────


def test_resolve_binding_row_picks_winning_tier(world: World):
    """清单 35：exact×exact > exact×* > *×exact > *×* ⇒ 胜出行（不是只有 policy_key）。"""
    tokens = _seed(world)
    _create_target(world, tokens["maintainer"])
    _bind_row(world, PRJ, "*", "*", "default")
    _bind_row(world, PRJ, "story", "*", TARGET)
    _bind_row(world, PRJ, "*", BL, "default")
    _bind_row(world, PRJ, "story", BL, TARGET)

    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    try:
        from shepherd.flow import workflow_config

        exact = workflow_config.resolve_binding_row(conn, PRJ, "story", BL)
        assert exact is not None
        assert (exact["issue_type"], exact["business_line_key"], exact["policy_key"]) == (
            "story",
            BL,
            TARGET,
        )
        type_only = workflow_config.resolve_binding_row(conn, PRJ, "story", "")
        assert type_only is not None
        assert (type_only["issue_type"], type_only["business_line_key"]) == ("story", "*")
        bl_only = workflow_config.resolve_binding_row(conn, PRJ, "bug", BL)
        assert bl_only is not None
        assert (bl_only["issue_type"], bl_only["business_line_key"]) == ("*", BL)
        wildcard = workflow_config.resolve_binding_row(conn, PRJ, "bug", "")
        assert wildcard is not None
        assert (wildcard["issue_type"], wildcard["business_line_key"]) == ("*", "*")
        assert workflow_config.resolve_binding_row(conn, "prj-ghost", "story", BL) is None
    finally:
        conn.close()


def test_reachable_statuses_helper_and_policy_nodes(world: World):
    """清单 36：reachable_statuses 是判据与校验的唯一实现；校验拒绝仍然红。"""
    from shepherd.flow import status_policy, workflow_config

    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    try:
        policy = status_policy.load_policy(conn, "default")
        nodes = workflow_config.policy_status_nodes(policy)
        assert set(workflow_config.BUILTIN_STATUS_KEYS) <= nodes
    finally:
        conn.close()

    short = workflow_config.reachable_statuses(
        "open", [{"from_status": "open", "to_status": "in_progress"}]
    )
    assert short == {"open", "in_progress"}
    assert "done" not in short

    with pytest.raises(workflow_config.ConfigError) as exc:
        workflow_config.validate_reachability(
            "open",
            [
                {"from_status": "open", "to_status": "in_progress"},
                {"from_status": "done", "to_status": "resolved"},
            ],
        )
    assert exc.value.reason == "unreachable_status"

    with pytest.raises(workflow_config.ConfigError) as exc:
        workflow_config.validate_reachability("open", [])
    assert exc.value.reason == "workflow_policy_unreachable"


def test_rebind_tables_and_routes_are_wired(world: World):
    """清单 38 附带：命令表 / 必需表 / 路由表都对得上。"""
    from shepherd.api import app as api_app
    from shepherd.flow import commands as flow_commands

    assert flow_commands._IDEM_PATH["rebind_issue_policies"] == "flow.commands.rebind_issue_policies"
    tables = set(flow_commands._REQUIRED_TABLES["rebind_issue_policies"])
    assert {"workflow_policies", "project_workflow_bindings", "issues", "domain_events"} <= tables
    routes = {(spec.method, spec.template) for spec in api_app._ROUTES}
    assert (
        "POST",
        "/v1/workflow/policies/{policyKey}/rebind-issues",
    ) in routes
    assert flow_commands.rebind_issue_policies.__module__ == "shepherd.flow.commands"


# ── ⑩ 零副作用 ──────────────────────────────────────────────────────────────


def test_rebind_leaves_other_issue_columns_and_roles_untouched(world: World):
    """清单 40：assignee / status / resolved_at_ms / archived_* / issue_roles 一字不动。"""
    tokens = _seed(world)
    _create_target(world, tokens["maintainer"])
    rev = _rev(world, tokens["maintainer"])
    world.add_story("iss-cols", PRJ, status="in_progress", type="story")
    _exec(
        world,
        "UPDATE issues SET workflow_policy_key = 'default', assignee = 'uid-keep',"
        " resolved_at_ms = 123, archived_by = '', archive_reason = '' WHERE id = 'iss-cols'",
    )
    _exec(
        world,
        "INSERT INTO issue_roles (issue_id, role_key, assignee_uid, source, assigned_by,"
        " assigned_at_ms) VALUES ('iss-cols', 'handler', 'uid-keep', 'manual', 'uid-keep', 7)",
    )
    columns = (
        "status",
        "assignee",
        "resolved_at_ms",
        "archived_at",
        "archived_by",
        "archive_reason",
        "archived_from_status",
    )
    before = _issues(world)["iss-cols"]
    roles_before = [
        dict(r)
        for r in _raw(
            world,
            "SELECT role_key, assignee_uid, source, assigned_by, assigned_at_ms"
            " FROM issue_roles WHERE issue_id = 'iss-cols' ORDER BY role_key",
        )
    ]

    response = _rebind(
        world,
        tokens["maintainer"],
        body={"issue_ids": ["iss-cols"], "reason": "零副作用"},
        rev=rev,
        key="idem-rebind-40",
    )
    assert response.status == 200, response.payload
    assert response.payload["applied"] == 1
    after = _issues(world)["iss-cols"]
    assert after["workflow_policy_key"] == TARGET
    for column in columns:
        assert after[column] == before[column], column
    roles_after = [
        dict(r)
        for r in _raw(
            world,
            "SELECT role_key, assignee_uid, source, assigned_by, assigned_at_ms"
            " FROM issue_roles WHERE issue_id = 'iss-cols' ORDER BY role_key",
        )
    ]
    assert roles_after == roles_before


# ── ⑪ CLI ───────────────────────────────────────────────────────────────────


def test_cli_workflow_policy_rebind_issues(cli_world, monkeypatch, capsys):
    """清单 37：CLI 干跑 / 真写 / 选择器混用退 2 / 项目名可解析 / owner 可省略 --as。"""
    world = cli_world
    db = world.db_path
    _add_issue(world, "iss-cli1", status="open", policy_key="default")
    _add_issue(world, "iss-cli2", status="open", policy_key="default")

    cloned = _run_cli(
        monkeypatch,
        capsys,
        "workflow",
        "policy",
        "clone",
        "default",
        "--key",
        TARGET,
        "--name",
        "CLI 目标",
        "--reason",
        "r",
        "--as",
        MAINTAINER_UID,
        "--db",
        db,
    )
    assert cloned[0] == 0, cloned

    before = _issues(world)
    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        "workflow",
        "policy",
        "rebind-issues",
        TARGET,
        "--project",
        "CLI 项目",
        "--from-policy",
        "default",
        "--reason",
        "r",
        "--dry-run",
        "--db",
        db,
        "--json",
    )
    assert rc == 0, (out, err)
    planned = json.loads(out)
    assert planned["dry_run"] is True
    assert planned["planned"] == 2
    assert planned["applied"] == 0
    assert _issues(world) == before

    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        "workflow",
        "policy",
        "rebind-issues",
        TARGET,
        "--project",
        PRJ,
        "--from-policy",
        "default",
        "--reason",
        "r",
        "--db",
        db,
        "--json",
    )
    assert rc == 0, (out, err)
    applied = json.loads(out)
    assert applied["applied"] == 2
    assert applied["changed"] is True
    rows = _issues(world)
    assert rows["iss-cli1"]["workflow_policy_key"] == TARGET
    assert rows["iss-cli2"]["workflow_policy_key"] == TARGET

    # 文本输出一行
    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        "workflow",
        "policy",
        "rebind-issues",
        TARGET,
        "--issue-id",
        "iss-cli1",
        "--reason",
        "r",
        "--as",
        MAINTAINER_UID,
        "--db",
        db,
    )
    assert rc == 0, (out, err)
    assert "rebound 0 issues" in out
    assert "already_on_target_policy 1" in out

    # 两种选择器混用 ⇒ 退出 2
    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        "workflow",
        "policy",
        "rebind-issues",
        TARGET,
        "--project",
        PRJ,
        "--from-policy",
        "default",
        "--issue-id",
        "iss-cli1",
        "--reason",
        "r",
        "--db",
        db,
    )
    assert rc == 2, (out, err)
    assert "--issue-id" in err

    # 显式名单模式省略 --as ⇒ 退出 2
    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        "workflow",
        "policy",
        "rebind-issues",
        TARGET,
        "--issue-id",
        "iss-cli1",
        "--reason",
        "r",
        "--db",
        db,
    )
    assert rc == 2, (out, err)
    assert "--as" in err

    # 非 maintainer ⇒ 退出 1
    rc, out, err = _run_cli(
        monkeypatch,
        capsys,
        "workflow",
        "policy",
        "rebind-issues",
        TARGET,
        "--project",
        PRJ,
        "--from-policy",
        "default",
        "--reason",
        "r",
        "--as",
        DEVELOPER_UID,
        "--db",
        db,
    )
    assert rc == 1, (out, err)
    assert "forbidden_role" in err
