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
    """清单 1：克隆内置 default ⇒ 14 条迁移边 / 16 条角色行逐字相等，源零改动。"""
    tokens = _seed(world)
    source = _default_policy(world, tokens["developer"])
    assert len(source["transitions"]) == 14
    source_roles = _raw(
        world,
        "SELECT transition_key, role_key FROM workflow_transition_roles"
        " WHERE policy_key = 'default' ORDER BY transition_key, role_key",
    )
    assert len(source_roles) == 16

    response = _clone(world, tokens["maintainer"], "default", key="idem-clone-01")
    assert response.status == 201, response.payload
    created = response.payload["policy"]
    assert created["policy_key"] == "custom_flow"
    assert created["name"] == "自定义流"
    assert created["builtin"] is False
    assert created["revision"] == 1
    assert created["initial_status"] == source["initial_status"]
    # 14 条迁移边逐字节相等（含 transition_key / effect / allow_any_developer /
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
    )[0]["n"] == 14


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
