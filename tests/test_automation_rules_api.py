"""0.7.0 · #432 M1 · 事件自动化规则配置 API（读面 + 写面 + 审计）。

真源：`docs/design/event-automation.md` §5（规则模型与校验）/ §8（审计）/ §11（API 面）。

判据分六层：

1. **CRUD** —— 创建（201 / ``revision=1``）、清单、详情、PATCH 修改、软删；
   软删后读面不可见（清单不含 / 详情 404）、run 历史不动。
2. **revision 乐观锁** —— ``If-Match: "rev=N"`` 与当前不符 ⇒ 409 ``version_conflict``
   且不落库；创建只接受 ``rev=0``。
3. **幂等** —— 同一 ``Idempotency-Key`` 重放回放首次响应，不新建第二条规则。
4. **启用边界** —— 创建/修改内容/重新启用都会刷新
   ``start_after_event_id = max(domain_events.id)``；停用不动边界；启用清空失败计数。
5. **权限** —— maintainer / owner 可写；developer / reporter 403 ``forbidden_role``；
   非成员 404（不泄露项目存在性）；项目成员可读。
6. **审计 / 目录 / 校验** —— ``automation.rule_*`` 事件落 ``domain_events``
   （``resource_type=automation_rule``，payload 带 before/after/revision/actor）；
   ``GET /v1/automation/event-types`` 与 ``automation_events.catalog()`` 同源；
   非法规则 400 ``automation_rule_invalid`` + ``details.reason`` / ``details.field``。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest
from _api_world import World

from shepherd.flow import automation_events, automation_rules

PRJ = "prj-auto"
OTHER_PRJ = "prj-auto-other"

OWNER_UID = "uid-owner"
MAINTAINER_UID = "uid-maint"
DEVELOPER_UID = "uid-dev"
REPORTER_UID = "uid-reporter"
OUTSIDER_UID = "uid-outsider"

RULE_BODY: dict[str, Any] = {
    "name": "归档陈旧 Story",
    "description": "story.created 时归档",
    "enabled": True,
    "trigger": {"events": ["story.created"]},
    "condition": {},
    "actions": [{"type": "archive", "reason": "stale"}],
}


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
    world.add_project(PRJ, name="自动化项目", project_key="AU")
    world.add_project(OTHER_PRJ, name="另一个项目", project_key="AO")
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
        "SELECT action, resource_type, resource_id, actor_uid, project_id,"
        " before_rev, after_rev, payload_json FROM domain_events"
        " WHERE action = ? ORDER BY id",
        (action,),
    )


def _payload(row: sqlite3.Row) -> dict[str, Any]:
    return json.loads(row["payload_json"] or "{}")


def _max_event_id(world: World) -> int:
    rows = _raw(world, "SELECT COALESCE(MAX(id), 0) AS m FROM domain_events")
    return int(rows[0]["m"]) if rows else 0


def _create(world: World, token: str, body: dict[str, Any] | None = None, key: str = "idem-auto-01"):
    return _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/automation-rules",
        token=token,
        body=body if body is not None else RULE_BODY,
        rev=0,
        key=key,
    )


# ══════════════════════════════════════════════════════════════════════════
# ① 创建 / 读面 / 修改 / 软删
# ══════════════════════════════════════════════════════════════════════════


def test_create_rule_returns_201_with_revision_one(world):
    tokens = _seed(world)
    response = _create(world, tokens["maintainer"])
    assert response.status == 201, response.payload
    rule = response.payload["rule"]
    assert rule["id"].startswith("rule_")
    assert rule["project_id"] == PRJ
    assert rule["name"] == RULE_BODY["name"]
    assert rule["enabled"] is True
    assert rule["revision"] == 1
    assert rule["trigger"] == {"events": ["story.created"]}
    assert rule["actions"] == [{"type": "archive", "reason": "stale"}]
    assert rule["created_by"] == MAINTAINER_UID
    assert response.payload["revision"] == 1
    assert response.payload["changed"] is True


def test_list_and_detail_read_back_the_rule(world):
    tokens = _seed(world)
    rule_id = _create(world, tokens["maintainer"]).payload["rule"]["id"]

    listed = _call(
        world, "GET", f"/v1/projects/{PRJ}/automation-rules", token=tokens["reporter"]
    )
    assert listed.status == 200, listed.payload
    assert listed.payload["project_id"] == PRJ
    assert [item["id"] for item in listed.payload["items"]] == [rule_id]

    detail = _call(
        world,
        "GET",
        f"/v1/projects/{PRJ}/automation-rules/{rule_id}",
        token=tokens["reporter"],
    )
    assert detail.status == 200, detail.payload
    assert detail.payload["id"] == rule_id
    assert detail.payload["revision"] == 1


def test_patch_updates_content_and_bumps_revision(world):
    tokens = _seed(world)
    rule_id = _create(world, tokens["maintainer"]).payload["rule"]["id"]

    patched = _call(
        world,
        "PATCH",
        f"/v1/projects/{PRJ}/automation-rules/{rule_id}",
        token=tokens["maintainer"],
        body={"name": "改名了", "condition": {}},
        rev=1,
        key="idem-auto-patch-01",
    )
    assert patched.status == 200, patched.payload
    assert patched.payload["revision"] == 2
    assert patched.payload["rule"]["name"] == "改名了"
    assert patched.payload["changed"] is True
    assert patched.payload["rule"]["revision"] == 2


def test_same_value_patch_is_changed_false_and_keeps_revision(world):
    tokens = _seed(world)
    rule_id = _create(world, tokens["maintainer"]).payload["rule"]["id"]
    body = {"name": RULE_BODY["name"], "trigger": {"events": ["story.created"]}}

    patched = _call(
        world,
        "PATCH",
        f"/v1/projects/{PRJ}/automation-rules/{rule_id}",
        token=tokens["maintainer"],
        body=body,
        rev=1,
        key="idem-auto-noop-01",
    )
    assert patched.status == 200, patched.payload
    assert patched.payload["changed"] is False
    assert patched.payload["revision"] == 1
    assert _events(world, automation_rules.ACTION_RULE_UPDATED) == []


def test_delete_is_soft_and_hides_rule_but_keeps_runs(world):
    tokens = _seed(world)
    rule_id = _create(world, tokens["maintainer"]).payload["rule"]["id"]
    _exec(
        world,
        "INSERT INTO automation_runs (id, project_id, rule_id, event_id, status, started_at_ms)"
        " VALUES ('run_aaaaaaaaaaaaaaaa', ?, ?, 1, 'succeeded', 1)",
        (PRJ, rule_id),
    )

    deleted = _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ}/automation-rules/{rule_id}",
        token=tokens["maintainer"],
        rev=1,
        key="idem-auto-del-01",
    )
    assert deleted.status == 200, deleted.payload
    assert deleted.payload["rule_id"] == rule_id
    assert deleted.payload["revision"] == 2
    assert deleted.payload["changed"] is True
    assert isinstance(deleted.payload["deleted_at_ms"], int)

    listed = _call(
        world, "GET", f"/v1/projects/{PRJ}/automation-rules", token=tokens["maintainer"]
    )
    assert listed.payload["items"] == []
    detail = _call(
        world,
        "GET",
        f"/v1/projects/{PRJ}/automation-rules/{rule_id}",
        token=tokens["maintainer"],
    )
    assert detail.status == 404
    assert detail.payload["code"] == "automation_rule_not_found"

    row = _raw(
        world, "SELECT deleted_at_ms, rule_revision FROM automation_rules WHERE id = ?", (rule_id,)
    )[0]
    assert row["deleted_at_ms"] is not None
    assert row["rule_revision"] == 2
    runs = _raw(world, "SELECT COUNT(*) AS n FROM automation_runs WHERE rule_id = ?", (rule_id,))
    assert int(runs[0]["n"]) == 1


def test_rule_of_other_project_is_not_found(world):
    tokens = _seed(world)
    rule_id = _create(world, tokens["maintainer"]).payload["rule"]["id"]
    world.add_member(OWNER_UID, "owner", project_id=OTHER_PRJ)

    detail = _call(
        world,
        "GET",
        f"/v1/projects/{OTHER_PRJ}/automation-rules/{rule_id}",
        token=tokens["owner"],
    )
    assert detail.status == 404
    assert detail.payload["code"] == "automation_rule_not_found"


# ══════════════════════════════════════════════════════════════════════════
# ② revision 乐观锁 / ③ 幂等
# ══════════════════════════════════════════════════════════════════════════


def test_create_requires_rev_zero(world):
    tokens = _seed(world)
    response = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/automation-rules",
        token=tokens["maintainer"],
        body=RULE_BODY,
        rev=3,
        key="idem-auto-rev0",
    )
    assert response.status == 409
    assert response.payload["code"] == "version_conflict"
    assert _raw(world, "SELECT COUNT(*) AS n FROM automation_rules")[0]["n"] == 0


def test_stale_if_match_conflicts_and_does_not_write(world):
    tokens = _seed(world)
    rule_id = _create(world, tokens["maintainer"]).payload["rule"]["id"]
    stale = _call(
        world,
        "PATCH",
        f"/v1/projects/{PRJ}/automation-rules/{rule_id}",
        token=tokens["maintainer"],
        body={"name": "不该落库"},
        rev=9,
        key="idem-auto-stale-01",
    )
    assert stale.status == 409
    assert stale.payload["code"] == "version_conflict"
    row = _raw(world, "SELECT name, rule_revision FROM automation_rules WHERE id = ?", (rule_id,))[0]
    assert row["name"] == RULE_BODY["name"]
    assert row["rule_revision"] == 1


def test_delete_with_stale_if_match_conflicts(world):
    tokens = _seed(world)
    rule_id = _create(world, tokens["maintainer"]).payload["rule"]["id"]
    stale = _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ}/automation-rules/{rule_id}",
        token=tokens["maintainer"],
        rev=7,
        key="idem-auto-stale-del",
    )
    assert stale.status == 409
    assert _raw(world, "SELECT deleted_at_ms FROM automation_rules WHERE id = ?", (rule_id,))[0][
        "deleted_at_ms"
    ] is None


def test_idempotency_key_replays_without_creating_second_rule(world):
    tokens = _seed(world)
    first = _create(world, tokens["maintainer"], key="idem-auto-replay")
    assert first.status == 201
    second = _create(world, tokens["maintainer"], key="idem-auto-replay")
    assert second.status == 201
    assert second.payload["rule"]["id"] == first.payload["rule"]["id"]
    assert _raw(world, "SELECT COUNT(*) AS n FROM automation_rules")[0]["n"] == 1


def test_write_headers_are_required(world):
    tokens = _seed(world)
    no_key = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/automation-rules",
        token=tokens["maintainer"],
        body=RULE_BODY,
        rev=0,
    )
    assert no_key.status == 400
    assert no_key.payload["details"]["reason"] == "idempotency_key_required"
    no_match = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/automation-rules",
        token=tokens["maintainer"],
        body=RULE_BODY,
        key="idem-auto-nomatch",
    )
    assert no_match.status == 400
    assert no_match.payload["details"]["reason"] == "if_match_required"


# ══════════════════════════════════════════════════════════════════════════
# ④ 启用边界 / 启停
# ══════════════════════════════════════════════════════════════════════════


def test_create_sets_start_after_to_current_max_event(world):
    tokens = _seed(world)
    world.add_event("issue.created", resource_type="issue", resource_id="iss-1", project_id=PRJ)
    before = _max_event_id(world)
    rule_id = _create(world, tokens["maintainer"]).payload["rule"]["id"]
    row = _raw(
        world, "SELECT start_after_event_id FROM automation_rules WHERE id = ?", (rule_id,)
    )[0]
    assert int(row["start_after_event_id"]) == before


def test_enable_transition_refreshes_boundary_and_clears_failures(world):
    tokens = _seed(world)
    rule_id = _create(
        world, tokens["maintainer"], body={**RULE_BODY, "enabled": False}
    ).payload["rule"]["id"]
    _exec(
        world,
        "UPDATE automation_rules SET disabled_reason = 'too_many_failures',"
        " consecutive_failures = 5 WHERE id = ?",
        (rule_id,),
    )
    world.add_event("issue.created", resource_type="issue", resource_id="iss-2", project_id=PRJ)
    boundary = _max_event_id(world)

    enabled = _call(
        world,
        "PATCH",
        f"/v1/projects/{PRJ}/automation-rules/{rule_id}",
        token=tokens["maintainer"],
        body={"enabled": True},
        rev=1,
        key="idem-auto-enable-01",
    )
    assert enabled.status == 200, enabled.payload
    assert enabled.payload["rule"]["enabled"] is True
    assert enabled.payload["revision"] == 2
    row = _raw(
        world,
        "SELECT start_after_event_id, disabled_reason, consecutive_failures"
        " FROM automation_rules WHERE id = ?",
        (rule_id,),
    )[0]
    assert int(row["start_after_event_id"]) == boundary
    assert row["disabled_reason"] == ""
    assert int(row["consecutive_failures"]) == 0
    assert len(_events(world, automation_rules.ACTION_RULE_ENABLED)) == 1


def test_disable_does_not_move_boundary(world):
    tokens = _seed(world)
    rule_id = _create(world, tokens["maintainer"]).payload["rule"]["id"]
    boundary_before = int(
        _raw(
            world, "SELECT start_after_event_id FROM automation_rules WHERE id = ?", (rule_id,)
        )[0]["start_after_event_id"]
    )
    world.add_event("issue.created", resource_type="issue", resource_id="iss-3", project_id=PRJ)

    disabled = _call(
        world,
        "PATCH",
        f"/v1/projects/{PRJ}/automation-rules/{rule_id}",
        token=tokens["maintainer"],
        body={"enabled": False},
        rev=1,
        key="idem-auto-disable-01",
    )
    assert disabled.status == 200, disabled.payload
    assert disabled.payload["rule"]["enabled"] is False
    row = _raw(
        world, "SELECT start_after_event_id FROM automation_rules WHERE id = ?", (rule_id,)
    )[0]
    assert int(row["start_after_event_id"]) == boundary_before
    assert len(_events(world, automation_rules.ACTION_RULE_DISABLED)) == 1


def test_content_change_refreshes_boundary(world):
    tokens = _seed(world)
    rule_id = _create(world, tokens["maintainer"]).payload["rule"]["id"]
    world.add_event("issue.created", resource_type="issue", resource_id="iss-4", project_id=PRJ)
    boundary = _max_event_id(world)

    patched = _call(
        world,
        "PATCH",
        f"/v1/projects/{PRJ}/automation-rules/{rule_id}",
        token=tokens["maintainer"],
        body={"description": "改了描述"},
        rev=1,
        key="idem-auto-content-01",
    )
    assert patched.status == 200, patched.payload
    row = _raw(
        world, "SELECT start_after_event_id FROM automation_rules WHERE id = ?", (rule_id,)
    )[0]
    assert int(row["start_after_event_id"]) == boundary


# ══════════════════════════════════════════════════════════════════════════
# ⑤ 权限矩阵
# ══════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("who", ["developer", "reporter"])
def test_non_maintainer_cannot_create(world, who):
    tokens = _seed(world)
    response = _create(world, tokens[who], key=f"idem-auto-deny-{who}")
    assert response.status == 403
    assert response.payload["code"] == "forbidden_role"
    assert _raw(world, "SELECT COUNT(*) AS n FROM automation_rules")[0]["n"] == 0


def test_outsider_sees_404_not_403(world):
    tokens = _seed(world)
    response = _create(world, tokens["outsider"], key="idem-auto-outsider")
    assert response.status == 404
    assert response.payload["code"] == "project_not_found"


@pytest.mark.parametrize("who", ["developer", "reporter"])
def test_outsider_role_cannot_patch_or_delete(world, who):
    tokens = _seed(world)
    rule_id = _create(world, tokens["maintainer"]).payload["rule"]["id"]
    patched = _call(
        world,
        "PATCH",
        f"/v1/projects/{PRJ}/automation-rules/{rule_id}",
        token=tokens[who],
        body={"name": "nope"},
        rev=1,
        key=f"idem-auto-patch-{who}",
    )
    assert patched.status == 403
    deleted = _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ}/automation-rules/{rule_id}",
        token=tokens[who],
        rev=1,
        key=f"idem-auto-del-{who}",
    )
    assert deleted.status == 403


def test_owner_can_write(world):
    tokens = _seed(world)
    response = _create(world, tokens["owner"], key="idem-auto-owner")
    assert response.status == 201


@pytest.mark.parametrize("who", ["developer", "reporter", "maintainer"])
def test_any_member_can_read(world, who):
    tokens = _seed(world)
    rule_id = _create(world, tokens["maintainer"]).payload["rule"]["id"]
    listed = _call(world, "GET", f"/v1/projects/{PRJ}/automation-rules", token=tokens[who])
    assert listed.status == 200
    detail = _call(
        world,
        "GET",
        f"/v1/projects/{PRJ}/automation-rules/{rule_id}",
        token=tokens[who],
    )
    assert detail.status == 200


def test_outsider_cannot_read(world):
    tokens = _seed(world)
    listed = _call(world, "GET", f"/v1/projects/{PRJ}/automation-rules", token=tokens["outsider"])
    assert listed.status == 404


# ══════════════════════════════════════════════════════════════════════════
# ⑥ 审计 / 校验 / 目录
# ══════════════════════════════════════════════════════════════════════════


def test_create_writes_audit_event_with_before_after_revision(world):
    tokens = _seed(world)
    rule = _create(world, tokens["maintainer"]).payload["rule"]
    rows = _events(world, automation_rules.ACTION_RULE_CREATED)
    assert len(rows) == 1
    row = rows[0]
    assert row["resource_type"] == "automation_rule"
    assert row["resource_id"] == rule["id"]
    assert row["actor_uid"] == MAINTAINER_UID
    assert row["project_id"] == PRJ
    assert int(row["after_rev"]) == 1
    payload = _payload(row)
    assert payload["operation"] == "create"
    assert payload["before"] is None
    assert payload["after"]["id"] == rule["id"]
    assert payload["revision"] == 1
    assert payload["actor"] == MAINTAINER_UID


def test_update_enable_disable_delete_write_distinct_events(world):
    tokens = _seed(world)
    rule_id = _create(world, tokens["maintainer"]).payload["rule"]["id"]
    _call(
        world,
        "PATCH",
        f"/v1/projects/{PRJ}/automation-rules/{rule_id}",
        token=tokens["maintainer"],
        body={"name": "更新过"},
        rev=1,
        key="idem-auto-ev-update",
    )
    _call(
        world,
        "PATCH",
        f"/v1/projects/{PRJ}/automation-rules/{rule_id}",
        token=tokens["maintainer"],
        body={"enabled": False},
        rev=2,
        key="idem-auto-ev-disable",
    )
    _call(
        world,
        "PATCH",
        f"/v1/projects/{PRJ}/automation-rules/{rule_id}",
        token=tokens["maintainer"],
        body={"enabled": True},
        rev=3,
        key="idem-auto-ev-enable",
    )
    _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ}/automation-rules/{rule_id}",
        token=tokens["maintainer"],
        rev=4,
        key="idem-auto-ev-delete",
    )
    for action in (
        automation_rules.ACTION_RULE_UPDATED,
        automation_rules.ACTION_RULE_DISABLED,
        automation_rules.ACTION_RULE_ENABLED,
        automation_rules.ACTION_RULE_DELETED,
    ):
        rows = _events(world, action)
        assert len(rows) == 1, action
        assert rows[0]["resource_type"] == "automation_rule"
        assert rows[0]["resource_id"] == rule_id
    deleted_payload = _payload(_events(world, automation_rules.ACTION_RULE_DELETED)[0])
    assert deleted_payload["operation"] == "delete"
    assert deleted_payload["before"]["deleted_at_ms"] is None
    assert deleted_payload["after"]["deleted_at_ms"] is not None


def test_invalid_rule_returns_stable_error_with_reason(world):
    tokens = _seed(world)
    bad = {**RULE_BODY, "trigger": {"events": ["story.nope"]}}
    response = _create(world, tokens["maintainer"], body=bad, key="idem-auto-bad-01")
    assert response.status == 400
    assert response.payload["code"] == "automation_rule_invalid"
    assert response.payload["details"]["reason"]
    assert response.payload["details"]["field"] == "trigger.events[0]"
    assert _raw(world, "SELECT COUNT(*) AS n FROM automation_rules")[0]["n"] == 0


def test_unknown_field_is_rejected(world):
    tokens = _seed(world)
    response = _create(
        world,
        tokens["maintainer"],
        body={**RULE_BODY, "nope": 1},
        key="idem-auto-unknown-01",
    )
    assert response.status == 400
    assert response.payload["details"]["reason"] == "unknown_field"
    assert response.payload["details"]["field"] == "nope"


def test_event_types_catalog_matches_single_source(world):
    tokens = _seed(world)
    response = _call(world, "GET", "/v1/automation/event-types", token=tokens["reporter"])
    assert response.status == 200, response.payload
    assert response.payload["schema_version"] == automation_events.SCHEMA_VERSION
    assert response.payload["items"] == automation_events.catalog()


def test_event_types_requires_auth(world):
    _seed(world)
    response = _call(world, "GET", "/v1/automation/event-types")
    assert response.status == 401


# ══════════════════════════════════════════════════════════════════════════
# 降级：067 未装（缺表）
# ══════════════════════════════════════════════════════════════════════════


def test_read_degrades_when_automation_tables_missing(world):
    tokens = _seed(world)
    _exec(world, "DROP TABLE automation_runs")
    _exec(world, "DROP TABLE automation_rules")

    listed = _call(world, "GET", f"/v1/projects/{PRJ}/automation-rules", token=tokens["maintainer"])
    assert listed.status == 200
    assert listed.payload["items"] == []
    detail = _call(
        world,
        "GET",
        f"/v1/projects/{PRJ}/automation-rules/rule_0123456789abcdef",
        token=tokens["maintainer"],
    )
    assert detail.status == 404
    assert detail.payload["code"] == "automation_rule_not_found"


# ══════════════════════════════════════════════════════════════════════════
# 0.7.0 · #432 M2 · 只读预览 dry-run（只评估、不写 run、不动游标、不执行动作）
# ══════════════════════════════════════════════════════════════════════════

DRY_RUN_RULE_BODY: dict[str, Any] = {
    "name": "自动指派",
    "description": "story.created 时指派给 developer",
    "enabled": True,
    "trigger": {"events": ["story.created"]},
    "condition": {},
    "actions": [{"type": "assign", "assignee_uid": DEVELOPER_UID}],
}


def _dry_run(world: World, token: str, rule_id: str, query: str = ""):
    target = f"/v1/projects/{PRJ}/automation-rules/{rule_id}/dry-run"
    if query:
        target = f"{target}?{query}"
    return _call(world, "GET", target, token=token)


def test_dry_run_returns_plan_and_has_no_side_effects(world):
    tokens = _seed(world)
    created = _create(world, tokens["maintainer"], body=DRY_RUN_RULE_BODY, key="idem-dry-01")
    assert created.status == 201, created.payload
    rule_id = created.payload["rule"]["id"]

    world.add_story("story-dry-1", PRJ, title="dry")
    world.add_event(
        "story.created",
        resource_type="story",
        resource_id="story-dry-1",
        project_id=PRJ,
        actor_uid=DEVELOPER_UID,
    )
    runs_before = _raw(world, "SELECT COUNT(*) AS n FROM automation_runs")[0]["n"]
    cursor_before = _raw(
        world, "SELECT COUNT(*) AS n FROM automation_runner_state"
    )[0]["n"]

    response = _dry_run(world, tokens["developer"], rule_id)
    assert response.status == 200, response.payload
    payload = response.payload
    assert payload["dry_run"] is True
    assert payload["rule_id"] == rule_id
    assert payload["rule_revision"] == 1
    assert payload["rule_enabled"] is True
    assert payload["evaluated_events"] >= 1
    hit = [m for m in payload["matched"] if m["would_run"]]
    assert len(hit) == 1
    assert hit[0]["event_action"] == "story.created"
    assert hit[0]["trigger_matched"] is True
    assert hit[0]["condition_result"] is True
    assert hit[0]["actions"][0]["type"] == "assign"
    assert hit[0]["actions"][0]["executable"] is True

    # 只读：不写 run、不动游标、不改 Issue
    assert _raw(world, "SELECT COUNT(*) AS n FROM automation_runs")[0]["n"] == runs_before
    assert (
        _raw(world, "SELECT COUNT(*) AS n FROM automation_runner_state")[0]["n"]
        == cursor_before
    )
    assignee = _raw(world, "SELECT assignee FROM issues WHERE id = 'story-dry-1'")[0][
        "assignee"
    ]
    assert assignee == ""


def test_dry_run_single_event_and_non_matching_event(world):
    tokens = _seed(world)
    rule_id = _create(world, tokens["maintainer"], body=DRY_RUN_RULE_BODY, key="idem-dry-02").payload["rule"]["id"]
    world.add_story("story-dry-2", PRJ)
    matched_event = world.add_event(
        "story.created",
        resource_type="story",
        resource_id="story-dry-2",
        project_id=PRJ,
        actor_uid=DEVELOPER_UID,
    )
    other_event = world.add_event(
        "issue.assigned",
        resource_type="issue",
        resource_id="story-dry-2",
        project_id=PRJ,
        actor_uid=DEVELOPER_UID,
    )

    matched = _dry_run(world, tokens["developer"], rule_id, query=f"event_id={matched_event}")
    assert matched.status == 200, matched.payload
    assert [m["event_id"] for m in matched.payload["matched"]] == [matched_event]
    assert matched.payload["matched"][0]["would_run"] is True

    skipped = _dry_run(world, tokens["developer"], rule_id, query=f"event_id={other_event}")
    assert skipped.status == 200, skipped.payload
    entry = skipped.payload["matched"][0]
    assert entry["trigger_matched"] is False
    assert entry["would_run"] is False
    assert entry["skip_reason"] == "trigger_not_matched"


def test_dry_run_validation_and_visibility(world):
    tokens = _seed(world)
    rule_id = _create(world, tokens["maintainer"], body=DRY_RUN_RULE_BODY, key="idem-dry-03").payload["rule"]["id"]

    # 权限同项目读：非成员 ⇒ 404（不泄露存在性）；无 token ⇒ 401
    outsider = _dry_run(world, tokens["outsider"], rule_id)
    assert outsider.status == 404
    anonymous = _call(
        world, "GET", f"/v1/projects/{PRJ}/automation-rules/{rule_id}/dry-run"
    )
    assert anonymous.status == 401
    # 规则不存在 ⇒ 404 automation_rule_not_found
    missing = _dry_run(world, tokens["developer"], "rule_0123456789abcdef")
    assert missing.status == 404
    assert missing.payload["code"] == "automation_rule_not_found"
    # 非法参数 ⇒ 400 invalid_argument
    bad_limit = _dry_run(world, tokens["developer"], rule_id, query="limit=0")
    assert bad_limit.status == 400
    assert bad_limit.payload["code"] == "invalid_argument"
    bad_event = _dry_run(world, tokens["developer"], rule_id, query="event_id=abc")
    assert bad_event.status == 400
    # 指定事件不存在 / 属于别的项目 ⇒ 404（reason=automation_event_not_found）
    unknown_event = _dry_run(world, tokens["developer"], rule_id, query="event_id=999999")
    assert unknown_event.status == 404
    assert unknown_event.payload["details"]["reason"] == "automation_event_not_found"
