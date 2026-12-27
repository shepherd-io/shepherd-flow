"""0.7.1 · #260 M2 · 全局自定义字段定义 API + 项目字段选择 API。

真源：``docs/design/custom-fields.md`` §6（权限与写纪律）/ §7（API 面）/ §2
与 ``docs/contracts/api-v1.yaml``（``/v1/custom-fields*``、
``/v1/projects/{projectId}/fields``、``PUT .../fields/selection``）。

判据分五层：

1. **定义目录（全局一份词表）** —— ``POST /v1/custom-fields`` 201；``GET /v1/custom-fields``
   始终返回完整全局定义（不按项目过滤），默认只返回未归档，``include=archived`` 可看归档，
   ``applies_to`` 可过滤；``GET /v1/custom-fields/{fieldId}`` / ``usage`` 单条读面。
2. **写纪律** —— ``Idempotency-Key`` + ``If-Match``（新建 ``rev=0``）+ ``reason`` 必填；
   同值 200 ``changed=false``（不涨 revision、不写事件）；写 ``field_events``
   （``def_create`` / ``def_update`` / ``def_archive``）与 ``domain_events``
   ``field.def_*``；权限 ``workflow:manage``（maintainer / owner；developer ⇒ 403）。
3. **不可变 / 冲突族** —— ``key`` 不可变 409 ``field_key_immutable``；有值锁 ``value_type``
   409 ``field_type_locked``；``applies_to`` 收窄不得让已有值失效 409
   ``field_entities_in_use``；选项删除 / 改名被存量值引用 409 ``field_option_in_use``；
   ``validation_json`` 收紧让存量值非法 409 ``field_value_in_use``；活跃 label 冲突 409
   ``field_label_conflict``；全局必填字段的 ``mode=all`` 影响需 ack 409
   ``all_projects_impact_requires_ack``。
4. **归档** —— 跨全部项目扫描未软删 automation 规则（条件双前缀 + ``set_custom_field``
   的 ``field_key``）：命中 ⇒ 409 ``automation_reference_conflict`` + ``rule_ids``；
   软删规则不挡；通过后清理所有项目的选择明细并递增 selection revision。
5. **项目字段选择** —— 默认 opt-in（无头行 = ``mode=selected`` + 空清单 + ``explicit=false``），
   ``identity`` 字段不出现 / 不可选（400 ``field_not_project_selectable``）；
   移除保护 409 ``field_in_use``；收窄不改写规则，读面 ``unavailable_references`` 点名；
   变更写 ``field.project_selection_changed``（不写 ``field_events``）。
"""

from __future__ import annotations

import json
import sqlite3
from itertools import count
from typing import Any

import pytest
from _api_world import World

PRJ = "prj-cf"
OTHER_PRJ = "prj-cf-other"

OWNER_UID = "uid-cf-owner"
MAINTAINER_UID = "uid-cf-maint"
DEVELOPER_UID = "uid-cf-dev"
REPORTER_UID = "uid-cf-reporter"
OUTSIDER_UID = "uid-cf-outsider"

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
    world.add_project(PRJ, name="字段项目", project_key="CF")
    world.add_project(OTHER_PRJ, name="另一个字段项目", project_key="CFO")
    tokens = {
        "owner": world.mint(OWNER_UID, label="cf-owner"),
        "maintainer": world.mint(MAINTAINER_UID, label="cf-maint"),
        "developer": world.mint(DEVELOPER_UID, label="cf-dev"),
        "reporter": world.mint(REPORTER_UID, label="cf-reporter"),
        "outsider": world.mint(OUTSIDER_UID, label="cf-outsider"),
    }
    world.add_member(OWNER_UID, "owner", project_id=PRJ)
    world.add_member(MAINTAINER_UID, "maintainer", project_id=PRJ)
    world.add_member(DEVELOPER_UID, "developer", project_id=PRJ)
    world.add_member(REPORTER_UID, "reporter", project_id=PRJ)
    world.add_member(MAINTAINER_UID, "maintainer", project_id=OTHER_PRJ)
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


def _field_events(world: World, field_id: str) -> list[sqlite3.Row]:
    return _raw(
        world,
        "SELECT action, entity_type, entity_id, actor_uid, new_value_json FROM field_events"
        " WHERE field_id = ? ORDER BY event_id",
        (field_id,),
    )


def _payload(row: sqlite3.Row) -> dict[str, Any]:
    return json.loads(row["payload_json"] or "{}")


def _create_body(**over: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "key": "impact",
        "label": "影响面",
        "value_type": "string",
        "applies_to": "issue",
        "reason": "测试新增字段",
    }
    body.update(over)
    return body


def _create(
    world: World,
    tokens: dict[str, str],
    *,
    token_name: str = "owner",
    **over: Any,
):
    return _call(
        world,
        "POST",
        "/v1/custom-fields",
        token=tokens[token_name],
        body=_create_body(**over),
        rev=0,
        key=f"cf-create-{next(_SEQ)}",
    )


def _field_of(response: Any) -> dict[str, Any]:
    assert response.status == 201, response.payload
    return response.payload["field"]


def _patch(
    world: World,
    tokens: dict[str, str],
    field_id: str,
    body: dict[str, Any],
    *,
    rev: int = 1,
    token_name: str = "owner",
):
    return _call(
        world,
        "PATCH",
        f"/v1/custom-fields/{field_id}",
        token=tokens[token_name],
        body=body,
        rev=rev,
        key=f"cf-patch-{next(_SEQ)}",
    )


def _selection(world: World, tokens: dict[str, str], project_id: str = PRJ):
    return _call(
        world,
        "GET",
        f"/v1/projects/{project_id}/fields",
        token=tokens["owner"],
    )


def _set_selection(
    world: World,
    tokens: dict[str, str],
    body: dict[str, Any],
    *,
    project_id: str = PRJ,
    rev: int = 0,
    token_name: str = "owner",
):
    return _call(
        world,
        "PUT",
        f"/v1/projects/{project_id}/fields/selection",
        token=tokens[token_name],
        body=body,
        rev=rev,
        key=f"cf-sel-{next(_SEQ)}",
    )


def _insert_value(
    world: World,
    field_id: str,
    *,
    entity_type: str = "issue",
    entity_id: str = "issue-cf-1",
    value_json: str = '"高"',
    value_text: str | None = "高",
) -> None:
    _exec(
        world,
        "INSERT INTO field_values (field_id, entity_type, entity_id, value_json, value_num,"
        " value_text, source, revision, updated_by, updated_at_ms)"
        " VALUES (?, ?, ?, ?, NULL, ?, 'api', 1, 'uid-cf-owner', 1)",
        (field_id, entity_type, entity_id, value_json, value_text),
    )


def _insert_rule(
    world: World,
    rule_id: str,
    *,
    project_id: str = PRJ,
    condition: dict[str, Any] | None = None,
    actions: list[dict[str, Any]] | None = None,
    deleted_at_ms: int | None = None,
    name: str = "规则",
) -> None:
    _exec(
        world,
        "INSERT INTO automation_rules (id, project_id, name, description, enabled,"
        " rule_revision, trigger_json, condition_json, actions_json, start_after_event_id,"
        " disabled_reason, consecutive_failures, created_by, created_at_ms, updated_by,"
        " updated_at_ms, deleted_at_ms)"
        " VALUES (?, ?, ?, '', 1, 1, '{}', ?, ?, 0, '', 0, 'uid-cf-owner', 1,"
        " 'uid-cf-owner', 1, ?)",
        (
            rule_id,
            project_id,
            name,
            json.dumps(condition or {"all": [{"path": "issue.status", "op": "eq", "value": "open"}]}),
            json.dumps(actions or []),
            deleted_at_ms,
        ),
    )


# ── 1. 定义目录 + 新增 ────────────────────────────────────────────────────────


class TestDefinitionCatalog:
    def test_create_returns_201_and_catalog_lists_the_definition(self, world, tmp_path):
        tokens = _seed(world)
        resp = _create(world, tokens)
        assert resp.status == 201, resp.payload
        field = resp.payload["field"]
        assert field["key"] == "impact"
        assert field["label"] == "影响面"
        assert field["value_type"] == "string"
        assert field["applies_to"] == "issue"
        assert field["revision"] == 1
        assert resp.payload["revision"] == 1
        assert resp.payload["changed"] is True
        assert field["field_id"].startswith("fld_")
        assert field["archived"] is False

        catalog = _call(world, "GET", "/v1/custom-fields", token=tokens["owner"])
        assert catalog.status == 200
        keys = [item["key"] for item in catalog.payload["definitions"]]
        assert "impact" in keys
        assert catalog.payload["revisions"][field["field_id"]] == 1

        # 目录是全局公共目录：developer 也能读（只读面不按项目过滤）
        dev_catalog = _call(world, "GET", "/v1/custom-fields", token=tokens["developer"])
        assert dev_catalog.status == 200

    def test_create_enum_options_get_server_generated_ids_sorted_by_order(self, world):
        tokens = _seed(world)
        resp = _create(
            world,
            tokens,
            key="severity",
            label="严重度",
            value_type="enum",
            enum_options=[{"label": "低", "order": 5}, {"label": "高"}],
        )
        field = _field_of(resp)
        options = field["enum_options"]
        assert [item["label"] for item in options] == ["高", "低"]
        assert all(item["id"].startswith("opt_") for item in options)
        assert len({item["id"] for item in options}) == 2
        assert all(item["disabled"] is False for item in options)

    def test_create_requires_idempotency_if_match_and_reason(self, world):
        tokens = _seed(world)

        missing_key = _call(
            world, "POST", "/v1/custom-fields", token=tokens["owner"], body=_create_body(), rev=0
        )
        assert missing_key.status == 400
        assert missing_key.payload["code"] == "invalid_argument"
        assert missing_key.payload["details"]["reason"] == "idempotency_key_required"

        missing_match = _call(
            world,
            "POST",
            "/v1/custom-fields",
            token=tokens["owner"],
            body=_create_body(),
            key="cf-no-match",
        )
        assert missing_match.status == 400
        assert missing_match.payload["details"]["reason"] == "if_match_required"

        wrong_rev = _call(
            world,
            "POST",
            "/v1/custom-fields",
            token=tokens["owner"],
            body=_create_body(),
            rev=3,
            key="cf-wrong-rev",
        )
        assert wrong_rev.status == 409
        assert wrong_rev.payload["code"] == "version_conflict"

        body = _create_body()
        body.pop("reason")
        no_reason = _call(
            world,
            "POST",
            "/v1/custom-fields",
            token=tokens["owner"],
            body=body,
            rev=0,
            key="cf-no-reason",
        )
        assert no_reason.status == 400
        assert no_reason.payload["code"] == "reason_required"

    def test_create_rejects_bad_key_and_unknown_value_type(self, world):
        tokens = _seed(world)
        bad_key = _create(world, tokens, key="Bad-Key")
        assert bad_key.status == 400
        assert bad_key.payload["code"] == "invalid_custom_field_config"
        assert bad_key.payload["details"]["reason"] == "invalid_field_key"

        bad_type = _create(world, tokens, value_type="blob")
        assert bad_type.status == 400
        assert bad_type.payload["details"]["reason"] == "invalid_value_type"

        # 未知 body 键：不静默忽略
        unknown = _call(
            world,
            "POST",
            "/v1/custom-fields",
            token=tokens["owner"],
            body={**_create_body(), "surprise": 1},
            rev=0,
            key="cf-unknown-body",
        )
        assert unknown.status == 400
        assert unknown.payload["details"]["reason"] == "unknown_body_field"

    def test_public_visibility_is_identity_only_and_identity_forces_required_at_none(
        self, world
    ):
        tokens = _seed(world)
        bad = _create(world, tokens, visibility="public")
        assert bad.status == 400
        assert bad.payload["details"]["reason"] == "invalid_visibility"

        # §9.1 / §9.8：identity 字段没有创建 / 迁移 effect ⇒ required_at 非 none 拒
        bad_required = _create(
            world,
            tokens,
            key="github_handle",
            label="GitHub 账号",
            applies_to="identity",
            visibility="public",
            required_at="create",
        )
        assert bad_required.status == 400
        assert bad_required.payload["code"] == "invalid_field_definition"
        assert bad_required.payload["details"]["reason"] == "invalid_required_at"

        identity = _create(
            world,
            tokens,
            key="github_handle",
            label="GitHub 账号",
            applies_to="identity",
            visibility="public",
        )
        field = _field_of(identity)
        assert field["applies_to"] == "identity"
        assert field["required_at"] == "none"

    def test_duplicate_key_and_label_conflict(self, world):
        tokens = _seed(world)
        _field_of(_create(world, tokens))

        dup_key = _create(world, tokens, label="另一个标签")
        assert dup_key.status == 409
        assert dup_key.payload["code"] == "version_conflict"
        assert dup_key.payload["details"]["reason"] == "duplicate_key"

        duplicate_label = _create(world, tokens, key="impact_two", label="  影响面  ")
        assert duplicate_label.status == 409
        assert duplicate_label.payload["code"] == "field_label_conflict"

    def test_catalog_include_archived_and_applies_to_filter(self, world):
        tokens = _seed(world)
        issue_field = _field_of(_create(world, tokens, key="issue_note", label="Issue 备注"))
        task_field = _field_of(
            _create(
                world,
                tokens,
                key="task_note",
                label="Task 备注",
                applies_to="task",
            )
        )
        _field_of(
            _create(
                world,
                tokens,
                key="both_note",
                label="双落点备注",
                applies_to="both",
            )
        )

        only_task = _call(
            world, "GET", "/v1/custom-fields?applies_to=task", token=tokens["owner"]
        )
        assert only_task.status == 200
        assert [item["key"] for item in only_task.payload["definitions"]] == ["task_note"]

        only_both_and_task = _call(
            world, "GET", "/v1/custom-fields?applies_to=task,both", token=tokens["owner"]
        )
        assert sorted(item["key"] for item in only_both_and_task.payload["definitions"]) == [
            "both_note",
            "task_note",
        ]

        bad_filter = _call(
            world, "GET", "/v1/custom-fields?applies_to=wat", token=tokens["owner"]
        )
        assert bad_filter.status == 400
        assert bad_filter.payload["code"] == "invalid_argument"

        unknown_param = _call(
            world, "GET", "/v1/custom-fields?project_id=x", token=tokens["owner"]
        )
        assert unknown_param.status == 400

        # 归档后：默认目录不再返回，include=archived 仍可查
        _call(
            world,
            "POST",
            f"/v1/custom-fields/{task_field['field_id']}/archive",
            token=tokens["owner"],
            body={"reason": "不再需要"},
            rev=1,
            key=f"cf-archive-{next(_SEQ)}",
        )
        default = _call(world, "GET", "/v1/custom-fields", token=tokens["owner"])
        keys = [item["key"] for item in default.payload["definitions"]]
        assert "task_note" not in keys
        assert "issue_note" in keys

        with_archived = _call(
            world, "GET", "/v1/custom-fields?include=archived", token=tokens["owner"]
        )
        archived_entry = next(
            item for item in with_archived.payload["definitions"] if item["key"] == "task_note"
        )
        assert archived_entry["archived"] is True

        # 单条详情：归档后仍可查
        detail = _call(
            world,
            "GET",
            f"/v1/custom-fields/{task_field['field_id']}",
            token=tokens["owner"],
        )
        assert detail.status == 200
        assert detail.payload["archived"] is True

        missing = _call(world, "GET", "/v1/custom-fields/fld_missing", token=tokens["owner"])
        assert missing.status == 404
        assert missing.payload["code"] == "unknown_field"
        assert issue_field["field_id"]

    def test_developer_cannot_create_but_maintainer_can(self, world):
        tokens = _seed(world)
        denied = _create(world, tokens, token_name="developer")
        assert denied.status == 403
        assert denied.payload["code"] == "forbidden_role"

        allowed = _create(world, tokens, token_name="maintainer", key="maint_field", label="维护者字段")
        assert allowed.status == 201

    def test_create_writes_field_events_and_domain_event(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        rows = _field_events(world, field["field_id"])
        assert [row["action"] for row in rows] == ["def_create"]
        assert rows[0]["entity_type"] == "field"
        assert rows[0]["entity_id"] == field["field_id"]
        assert rows[0]["actor_uid"] == OWNER_UID

        domain = _events(world, "field.def_created")
        assert len(domain) == 1
        payload = _payload(domain[0])
        assert payload["operation"] == "create"
        assert payload["after"]["key"] == "impact"
        assert payload["revision"] == 1
        assert payload["reason"] == "测试新增字段"
        assert domain[0]["resource_type"] == "field"
        assert domain[0]["resource_id"] == field["field_id"]


# ── 2. 修改定义（不可变 / 冲突族 / 同值 no-op）────────────────────────────────


class TestDefinitionUpdate:
    def test_patch_bumps_revision_and_writes_def_update(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        resp = _patch(
            world,
            tokens,
            field["field_id"],
            {"label": "影响面（新）", "description": "说明", "reason": "改个名"},
        )
        assert resp.status == 200, resp.payload
        assert resp.payload["revision"] == 2
        assert resp.payload["changed"] is True
        assert resp.payload["field"]["label"] == "影响面（新）"
        assert resp.payload["field"]["description"] == "说明"

        rows = _field_events(world, field["field_id"])
        assert [row["action"] for row in rows] == ["def_create", "def_update"]
        domain = _events(world, "field.def_updated")
        assert len(domain) == 1
        payload = _payload(domain[0])
        assert payload["before"]["label"] == "影响面"
        assert payload["after"]["label"] == "影响面（新）"
        assert payload["revision"] == 2

    def test_patch_same_value_is_noop_without_new_events(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        resp = _patch(
            world,
            tokens,
            field["field_id"],
            {"label": "影响面", "description": "", "reason": "同值"},
        )
        assert resp.status == 200
        assert resp.payload["changed"] is False
        assert resp.payload["revision"] == 1
        assert len(_field_events(world, field["field_id"])) == 1
        assert _events(world, "field.def_updated") == []

    def test_patch_key_is_immutable(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        resp = _patch(world, tokens, field["field_id"], {"key": "renamed", "reason": "想改名"})
        assert resp.status == 409
        assert resp.payload["code"] == "field_key_immutable"
        # 同值给 key 视为 no-op（不算改）
        same = _patch(world, tokens, field["field_id"], {"key": "impact", "reason": "同值"})
        assert same.status == 200
        assert same.payload["changed"] is False

    def test_patch_type_locked_when_values_exist(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        _insert_value(world, field["field_id"], value_json='"高"', value_text="高")
        resp = _patch(world, tokens, field["field_id"], {"value_type": "integer", "reason": "改类型"})
        assert resp.status == 409
        assert resp.payload["code"] == "field_type_locked"
        assert resp.payload["details"]["values_count"] == 1

    def test_patch_enum_option_removal_or_rename_blocked_when_in_use(self, world):
        tokens = _seed(world)
        field = _field_of(
            _create(
                world,
                tokens,
                key="severity",
                label="严重度",
                value_type="enum",
                enum_options=[{"label": "高"}, {"label": "低"}],
            )
        )
        high = next(item for item in field["enum_options"] if item["label"] == "高")
        low = next(item for item in field["enum_options"] if item["label"] == "低")
        _insert_value(world, field["field_id"], value_json='"高"', value_text="高")

        removed = _patch(
            world,
            tokens,
            field["field_id"],
            {"enum_options": [{"id": low["id"], "label": "低"}], "reason": "删高"},
        )
        assert removed.status == 409
        assert removed.payload["code"] == "field_option_in_use"
        assert removed.payload["details"]["option_id"] == high["id"]
        assert removed.payload["details"]["change"] == "removed"

        renamed = _patch(
            world,
            tokens,
            field["field_id"],
            {
                "enum_options": [
                    {"id": high["id"], "label": "很高"},
                    {"id": low["id"], "label": "低"},
                ],
                "reason": "改名",
            },
        )
        assert renamed.status == 409
        assert renamed.payload["code"] == "field_option_in_use"
        assert renamed.payload["details"]["change"] == "renamed"

        # 未引用的选项可以删；引用中的选项可以禁用（存量值不算非法）
        ok = _patch(
            world,
            tokens,
            field["field_id"],
            {
                "enum_options": [
                    {"id": high["id"], "label": "高", "disabled": True},
                ],
                "reason": "禁用高、删除低",
            },
        )
        assert ok.status == 200, ok.payload
        assert [item["label"] for item in ok.payload["field"]["enum_options"]] == ["高"]
        assert ok.payload["field"]["enum_options"][0]["disabled"] is True

    def test_patch_enum_options_need_existing_ids(self, world):
        tokens = _seed(world)
        field = _field_of(
            _create(
                world,
                tokens,
                key="severity",
                label="严重度",
                value_type="enum",
                enum_options=[{"label": "高"}],
            )
        )
        bad = _patch(
            world,
            tokens,
            field["field_id"],
            {"enum_options": [{"id": "opt_deadbeef", "label": "高"}], "reason": "未知 id"},
        )
        assert bad.status == 400
        assert bad.payload["code"] == "invalid_field_definition"
        assert bad.payload["details"]["column"] == "enum_json"

    def test_patch_validation_cannot_invalidate_existing_values(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        _insert_value(world, field["field_id"], value_json='"太长的一段文字"', value_text="太长的一段文字")
        resp = _patch(
            world,
            tokens,
            field["field_id"],
            {"validation_json": {"max_length": 2}, "reason": "收紧长度"},
        )
        assert resp.status == 409
        assert resp.payload["code"] == "field_value_in_use"
        assert resp.payload["details"]["invalid_count"] == 1

        # 放宽不会被拦
        ok = _patch(
            world,
            tokens,
            field["field_id"],
            {"validation_json": {"max_length": 500}, "reason": "放宽"},
        )
        assert ok.status == 200, ok.payload

    def test_patch_applies_to_narrowing_blocked_when_entities_in_use(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens, key="both_note", label="双落点备注", applies_to="both"))
        _insert_value(world, field["field_id"], entity_type="issue", entity_id="issue-cf-1")
        resp = _patch(world, tokens, field["field_id"], {"applies_to": "task", "reason": "只留 task"})
        assert resp.status == 409
        assert resp.payload["code"] == "field_entities_in_use"
        assert resp.payload["details"]["entities"] == ["issue"]

        # 没有 issue 值时同样收窄放行
        plain = _field_of(
            _create(world, tokens, key="plain_both", label="无值双落点", applies_to="both")
        )
        ok = _patch(world, tokens, plain["field_id"], {"applies_to": "task", "reason": "只留 task"})
        assert ok.status == 200, ok.payload
        assert ok.payload["field"]["applies_to"] == "task"

    def test_patch_requires_current_if_match_and_reason(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        stale = _patch(world, tokens, field["field_id"], {"label": "新名", "reason": "x"}, rev=7)
        assert stale.status == 409
        assert stale.payload["code"] == "version_conflict"

        no_reason = _patch(world, tokens, field["field_id"], {"label": "新名"})
        assert no_reason.status == 400
        assert no_reason.payload["code"] == "reason_required"

    def test_patch_unknown_or_archived_field_is_404(self, world):
        tokens = _seed(world)
        missing = _patch(world, tokens, "fld_nope", {"label": "x", "reason": "x"}, rev=1)
        assert missing.status == 404
        assert missing.payload["code"] == "unknown_field"

        field = _field_of(_create(world, tokens))
        archived = _call(
            world,
            "POST",
            f"/v1/custom-fields/{field['field_id']}/archive",
            token=tokens["owner"],
            body={"reason": "归档"},
            rev=1,
            key=f"cf-archive-{next(_SEQ)}",
        )
        assert archived.status == 200, archived.payload
        after = _patch(world, tokens, field["field_id"], {"label": "改名", "reason": "x"}, rev=2)
        assert after.status == 404
        assert after.payload["details"]["reason"] == "field_archived"


# ── 3. 归档（跨全部项目扫描 automation 引用）─────────────────────────────────


class TestArchive:
    def test_archive_blocked_by_automation_reference(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        # 另一项目里的规则也挡住（归档是跨全部项目扫描）
        _insert_rule(
            world,
            "rule_cf_1",
            project_id=OTHER_PRJ,
            condition={"all": [{"path": "issue.custom_fields.impact", "op": "exists"}]},
        )
        resp = _call(
            world,
            "POST",
            f"/v1/custom-fields/{field['field_id']}/archive",
            token=tokens["owner"],
            body={"reason": "归档"},
            rev=1,
            key=f"cf-archive-{next(_SEQ)}",
        )
        assert resp.status == 409
        assert resp.payload["code"] == "automation_reference_conflict"
        assert resp.payload["details"]["rule_ids"] == ["rule_cf_1"]
        assert resp.payload["details"]["project_ids"] == [OTHER_PRJ]

        # 定义未被改动（revision 仍是 1、仍然活跃）
        rows = _raw(
            world,
            "SELECT archived_at_ms, revision FROM field_defs WHERE field_id = ?",
            (field["field_id"],),
        )
        assert rows[0]["archived_at_ms"] is None
        assert rows[0]["revision"] == 1

    def test_archive_blocked_by_set_custom_field_action_reference(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        _insert_rule(
            world,
            "rule_cf_action",
            actions=[{"type": "set_custom_field", "field_key": "impact", "value": "x"}],
        )
        resp = _call(
            world,
            "POST",
            f"/v1/custom-fields/{field['field_id']}/archive",
            token=tokens["owner"],
            body={"reason": "归档"},
            rev=1,
            key=f"cf-archive-{next(_SEQ)}",
        )
        assert resp.status == 409
        assert resp.payload["details"]["rule_ids"] == ["rule_cf_action"]

    def test_soft_deleted_rule_does_not_block_archive(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        _insert_rule(
            world,
            "rule_cf_gone",
            condition={"all": [{"path": "task.custom_fields.impact", "op": "exists"}]},
            deleted_at_ms=12345,
        )
        resp = _call(
            world,
            "POST",
            f"/v1/custom-fields/{field['field_id']}/archive",
            token=tokens["owner"],
            body={"reason": "归档"},
            rev=1,
            key=f"cf-archive-{next(_SEQ)}",
        )
        assert resp.status == 200, resp.payload
        assert resp.payload["field"]["archived"] is True
        assert resp.payload["revision"] == 2
        rows = _field_events(world, field["field_id"])
        assert [row["action"] for row in rows] == ["def_create", "def_archive"]
        assert _events(world, "field.def_archived")

    def test_archive_clears_project_selection_items_and_bumps_revision(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        first = _set_selection(
            world,
            tokens,
            {"mode": "selected", "field_keys": ["impact"], "reason": "启用"},
            rev=0,
        )
        assert first.status == 200, first.payload
        assert first.payload["selection"]["revision"] == 1
        assert first.payload["selection"]["field_keys"] == ["impact"]

        archived = _call(
            world,
            "POST",
            f"/v1/custom-fields/{field['field_id']}/archive",
            token=tokens["owner"],
            body={"reason": "不再需要"},
            rev=1,
            key=f"cf-archive-{next(_SEQ)}",
        )
        assert archived.status == 200, archived.payload
        assert archived.payload["affected_projects"] == [{"project_id": PRJ, "revision": 2}]

        view = _selection(world, tokens)
        assert view.payload["selection"]["field_keys"] == []
        assert view.payload["selection"]["revision"] == 2
        assert [item["key"] for item in view.payload["fields"]] == []

        events = _events(world, "field.project_selection_changed")
        assert events
        payload = _payload(events[-1])
        assert payload["reason"] == "不再需要"
        assert payload["removed"] == ["impact"]
        assert payload["revision"] == 2


# ── 4. 项目字段选择 ──────────────────────────────────────────────────────────


class TestProjectSelection:
    def test_selection_view_default_is_opt_in_empty(self, world):
        tokens = _seed(world)
        _field_of(_create(world, tokens))
        _field_of(
            _create(
                world,
                tokens,
                key="task_note",
                label="Task 备注",
                applies_to="task",
            )
        )
        _field_of(
            _create(
                world,
                tokens,
                key="handle",
                label="账号",
                applies_to="identity",
                visibility="public",
            )
        )
        resp = _selection(world, tokens)
        assert resp.status == 200
        payload = resp.payload
        assert payload["project_id"] == PRJ
        selection = payload["selection"]
        assert selection["mode"] == "selected"
        assert selection["field_keys"] == []
        assert selection["explicit"] is False
        assert selection["revision"] == 0
        keys = [item["key"] for item in payload["fields"]]
        assert keys == ["impact", "task_note"]  # 按 key 升序；identity 不出现
        assert all(item["selected"] is False for item in payload["fields"])
        assert all(item["available"] is False for item in payload["fields"])
        assert all(item["reason"] == "not_selected" for item in payload["fields"])
        assert payload["unavailable_references"] == []

    def test_set_selection_selected_whitelist(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        _field_of(_create(world, tokens, key="task_note", label="Task 备注", applies_to="task"))

        resp = _set_selection(
            world,
            tokens,
            {"mode": "selected", "field_keys": ["impact"], "reason": "启用影响面"},
            rev=0,
        )
        assert resp.status == 200, resp.payload
        assert resp.payload["changed"] is True
        assert resp.payload["revision"] == 1
        assert resp.payload["selection"]["field_keys"] == ["impact"]
        assert resp.payload["selection"]["explicit"] is True
        assert resp.payload["impact"]["field_count"] == 1

        view = _selection(world, tokens)
        by_key = {item["key"]: item for item in view.payload["fields"]}
        assert by_key["impact"]["selected"] is True
        assert by_key["impact"]["available"] is True
        assert by_key["impact"]["reason"] == ""
        assert by_key["task_note"]["selected"] is False

        # 同值 ⇒ changed=false、不涨 revision
        same = _set_selection(
            world,
            tokens,
            {"mode": "selected", "field_keys": ["impact"], "reason": "再写一次"},
            rev=1,
        )
        assert same.status == 200
        assert same.payload["changed"] is False
        assert same.payload["revision"] == 1

        events = _events(world, "field.project_selection_changed")
        assert len(events) == 1
        payload = _payload(events[0])
        assert payload["added"] == ["impact"]
        assert payload["removed"] == []
        assert payload["mode"] == "selected"
        assert payload["reason"] == "启用影响面"
        assert payload["actor"] == OWNER_UID
        assert payload["authz_action"] == "workflow:manage"
        # 选择变更不写 field_events
        assert _field_events(world, field["field_id"]) == [
            row for row in _field_events(world, field["field_id"]) if row["action"] == "def_create"
        ]

    def test_selection_validation_errors(self, world):
        tokens = _seed(world)
        _field_of(_create(world, tokens))
        identity = _field_of(
            _create(
                world,
                tokens,
                key="handle",
                label="账号",
                applies_to="identity",
                visibility="public",
            )
        )
        assert identity["applies_to"] == "identity"

        bad_mode = _set_selection(
            world, tokens, {"mode": "some", "field_keys": [], "reason": "x"}, rev=0
        )
        assert bad_mode.status == 400
        assert bad_mode.payload["details"]["reason"] == "invalid_selection_mode"

        keys_with_all = _set_selection(
            world,
            tokens,
            {"mode": "all", "field_keys": ["impact"], "reason": "x"},
            rev=0,
        )
        assert keys_with_all.status == 400
        assert keys_with_all.payload["details"]["reason"] == "field_keys_not_allowed_with_mode_all"

        unknown = _set_selection(
            world, tokens, {"mode": "selected", "field_keys": ["nope"], "reason": "x"}, rev=0
        )
        assert unknown.status == 400
        assert unknown.payload["code"] == "invalid_custom_field_config"
        assert unknown.payload["details"]["reason"] == "unknown_field"

        identity_selected = _set_selection(
            world,
            tokens,
            {"mode": "selected", "field_keys": ["handle"], "reason": "x"},
            rev=0,
        )
        assert identity_selected.status == 400
        assert identity_selected.payload["code"] == "field_not_project_selectable"

        missing_reason = _set_selection(
            world, tokens, {"mode": "selected", "field_keys": []}, rev=0
        )
        assert missing_reason.status == 400
        assert missing_reason.payload["code"] == "reason_required"

    def test_selection_removal_protection_field_in_use(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        world.add_story("issue-cf-1", PRJ)
        _set_selection(
            world, tokens, {"mode": "selected", "field_keys": ["impact"], "reason": "启用"}, rev=0
        )
        _insert_value(world, field["field_id"], entity_type="issue", entity_id="issue-cf-1", value_json='"高"', value_text="高")

        removed = _set_selection(
            world, tokens, {"mode": "selected", "field_keys": [], "reason": "关掉"}, rev=1
        )
        assert removed.status == 409
        assert removed.payload["code"] == "field_in_use"
        assert removed.payload["details"]["field_key"] == "impact"
        assert removed.payload["details"]["count"] == 1
        assert removed.payload["details"]["entity_ids"] == ["issue-cf-1"]
        assert removed.payload["details"]["truncated"] is False

        # 清掉值之后可以移除
        _exec(world, "DELETE FROM field_values WHERE field_id = ?", (field["field_id"],))
        ok = _set_selection(
            world, tokens, {"mode": "selected", "field_keys": [], "reason": "关掉"}, rev=1
        )
        assert ok.status == 200, ok.payload
        assert ok.payload["revision"] == 2

    def test_selection_mode_all_and_impact_field_count(self, world):
        tokens = _seed(world)
        _field_of(_create(world, tokens))
        _field_of(_create(world, tokens, key="task_note", label="Task 备注", applies_to="task"))
        _field_of(
            _create(
                world,
                tokens,
                key="handle",
                label="账号",
                applies_to="identity",
                visibility="public",
            )
        )
        resp = _set_selection(world, tokens, {"mode": "all", "reason": "全量"}, rev=0)
        assert resp.status == 200, resp.payload
        assert resp.payload["selection"]["mode"] == "all"
        assert resp.payload["impact"]["field_count"] == 2  # identity 不算

        view = _selection(world, tokens)
        assert all(item["selected"] is True for item in view.payload["fields"])

        # 全局新增字段自动进入 mode=all 项目的启用集合
        _field_of(_create(world, tokens, key="auto_extra", label="新字段"))
        after = _selection(world, tokens)
        assert "auto_extra" in [item["key"] for item in after.payload["fields"] if item["selected"]]

    def test_selection_permissions(self, world):
        tokens = _seed(world)
        _field_of(_create(world, tokens))

        denied = _set_selection(
            world,
            tokens,
            {"mode": "all", "reason": "x"},
            rev=0,
            token_name="developer",
        )
        assert denied.status == 403
        assert denied.payload["code"] == "forbidden_role"

        outsider = _set_selection(
            world,
            tokens,
            {"mode": "all", "reason": "x"},
            rev=0,
            token_name="outsider",
        )
        assert outsider.status == 404
        assert outsider.payload["code"] == "project_not_found"

        allowed = _set_selection(
            world,
            tokens,
            {"mode": "all", "reason": "x"},
            rev=0,
            token_name="maintainer",
        )
        assert allowed.status == 200

        # 读面：非成员 404；developer 可读（项目读）
        hidden = _call(world, "GET", f"/v1/projects/{PRJ}/fields", token=tokens["outsider"])
        assert hidden.status == 404
        readable = _call(world, "GET", f"/v1/projects/{PRJ}/fields", token=tokens["developer"])
        assert readable.status == 200

    def test_selection_stale_if_match_conflicts(self, world):
        tokens = _seed(world)
        _field_of(_create(world, tokens))
        _set_selection(world, tokens, {"mode": "all", "reason": "x"}, rev=0)
        stale = _set_selection(
            world, tokens, {"mode": "selected", "field_keys": [], "reason": "x"}, rev=0
        )
        assert stale.status == 409
        assert stale.payload["code"] == "version_conflict"

    def test_narrowing_selection_exposes_unavailable_references_without_rewriting_rules(
        self, world
    ):
        tokens = _seed(world)
        _field_of(_create(world, tokens))
        _insert_rule(
            world,
            "rule_cf_view",
            name="用字段的规则",
            condition={"all": [{"path": "issue.custom_fields.impact", "op": "exists"}]},
        )
        _set_selection(
            world, tokens, {"mode": "selected", "field_keys": ["impact"], "reason": "启用"}, rev=0
        )
        view = _selection(world, tokens)
        assert view.payload["unavailable_references"] == []

        narrowed = _set_selection(
            world, tokens, {"mode": "selected", "field_keys": [], "reason": "收窄"}, rev=1
        )
        assert narrowed.status == 200, narrowed.payload
        view = _selection(world, tokens)
        refs = view.payload["unavailable_references"]
        assert len(refs) == 1
        assert refs[0]["rule_id"] == "rule_cf_view"
        assert refs[0]["field_key"] == "impact"
        assert refs[0]["reason"] == "not_selected"
        assert refs[0]["surface"] == "condition"
        # 规则本身没被改写
        rows = _raw(world, "SELECT deleted_at_ms, actions_json FROM automation_rules WHERE id = ?", ("rule_cf_view",))
        assert rows[0]["deleted_at_ms"] is None
        assert json.loads(rows[0]["actions_json"]) == []

    def test_reference_reason_prioritizes_applies_to_mismatch_then_archived(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens, key="task_note", label="Task 备注", applies_to="task"))
        _insert_rule(
            world,
            "rule_cf_arch",
            condition={"all": [{"path": "issue.custom_fields.task_note", "op": "exists"}]},
        )
        view = _selection(world, tokens)
        # 实体错配（task 字段写进 issue.custom_fields.*）先于「未选择」报出来
        assert view.payload["unavailable_references"][0]["reason"] == "applies_to_mismatch"

        # 规则还在引用 ⇒ 归档被挡（409），理由不变
        blocked = _call(
            world,
            "POST",
            f"/v1/custom-fields/{field['field_id']}/archive",
            token=tokens["owner"],
            body={"reason": "归档"},
            rev=1,
            key=f"cf-archive-{next(_SEQ)}",
        )
        assert blocked.status == 409
        assert blocked.payload["code"] == "automation_reference_conflict"

        # 软删规则后归档通过，引用理由转为「已归档」
        _exec(
            world,
            "UPDATE automation_rules SET deleted_at_ms = 42 WHERE id = ?",
            ("rule_cf_arch",),
        )
        archived = _call(
            world,
            "POST",
            f"/v1/custom-fields/{field['field_id']}/archive",
            token=tokens["owner"],
            body={"reason": "归档"},
            rev=1,
            key=f"cf-archive-{next(_SEQ)}",
        )
        assert archived.status == 200, archived.payload
        view = _selection(world, tokens)
        # 软删规则不再计入引用面 ⇒ 没有 unavailable_references；字段也已从可选清单消失
        assert view.payload["unavailable_references"] == []
        assert view.payload["fields"] == []


# ── 5. usage 读面 + mode=all 影响预警 ────────────────────────────────────────


class TestUsageAndImpact:
    def test_usage_reports_selection_values_and_references(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        world.add_story("issue-cf-1", PRJ)
        _set_selection(
            world, tokens, {"mode": "selected", "field_keys": ["impact"], "reason": "启用"}, rev=0
        )
        _insert_value(world, field["field_id"], entity_type="issue", entity_id="issue-cf-1")
        _insert_rule(
            world,
            "rule_cf_usage",
            condition={"all": [{"path": "issue.custom_fields.impact", "op": "exists"}]},
        )
        resp = _call(
            world, "GET", f"/v1/custom-fields/{field['field_id']}/usage", token=tokens["owner"]
        )
        assert resp.status == 200, resp.payload
        payload = resp.payload
        assert payload["field_key"] == "impact"
        assert payload["archived"] is False
        assert [item["project_id"] for item in payload["selected_projects"]] == [PRJ]
        assert payload["all_projects"] == []
        assert payload["values_count"]["issue"] == 1
        assert payload["values_count"]["total"] == 1
        assert payload["automation_references"]["rule_ids"] == ["rule_cf_usage"]
        assert [item["project_id"] for item in payload["automation_references"]["projects"]] == [PRJ]

        missing = _call(world, "GET", "/v1/custom-fields/fld_missing/usage", token=tokens["owner"])
        assert missing.status == 404
        assert missing.payload["code"] == "unknown_field"

    def test_usage_requires_workflow_manage(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        denied = _call(
            world, "GET", f"/v1/custom-fields/{field['field_id']}/usage", token=tokens["developer"]
        )
        assert denied.status == 403
        assert denied.payload["code"] == "forbidden_role"

    def test_required_field_impacts_mode_all_projects_and_needs_ack(self, world):
        tokens = _seed(world)
        _set_selection(world, tokens, {"mode": "all", "reason": "全量"}, rev=0)

        blocked = _create(world, tokens, key="due_date", label="截止日", required_at="create")
        assert blocked.status == 409
        assert blocked.payload["code"] == "all_projects_impact_requires_ack"
        assert [item["project_id"] for item in blocked.payload["details"]["projects"]] == [PRJ]

        acked = _create(
            world,
            tokens,
            key="due_date",
            label="截止日",
            required_at="create",
            acknowledge_all_projects=True,
        )
        assert acked.status == 201, acked.payload
        assert acked.payload["field"]["required_at"] == "create"

        # 非必填字段不需要 ack
        plain = _create(world, tokens, key="plain_note", label="普通备注")
        assert plain.status == 201, plain.payload


# ── 6. 幂等重放（同 key 第二次调用返回首次结果、不重复写事件）──────────────────


class TestIdempotentReplay:
    def test_create_replay_returns_first_result_without_new_events(self, world):
        tokens = _seed(world)
        body = _create_body()
        first = _call(
            world,
            "POST",
            "/v1/custom-fields",
            token=tokens["owner"],
            body=body,
            rev=0,
            key="cf-idem-create",
        )
        assert first.status == 201, first.payload
        second = _call(
            world,
            "POST",
            "/v1/custom-fields",
            token=tokens["owner"],
            body=body,
            rev=0,
            key="cf-idem-create",
        )
        assert second.status == 201, second.payload
        assert second.payload == first.payload
        field_id = first.payload["field"]["field_id"]
        assert [row["action"] for row in _field_events(world, field_id)] == ["def_create"]
        assert len(_events(world, "field.def_created")) == 1

    def test_patch_replay_returns_first_result_without_new_events(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        body = {"label": "影响面（新）", "reason": "改个名"}
        first = _call(
            world,
            "PATCH",
            f"/v1/custom-fields/{field['field_id']}",
            token=tokens["owner"],
            body=body,
            rev=1,
            key="cf-idem-patch",
        )
        assert first.status == 200, first.payload
        second = _call(
            world,
            "PATCH",
            f"/v1/custom-fields/{field['field_id']}",
            token=tokens["owner"],
            body=body,
            rev=1,
            key="cf-idem-patch",
        )
        assert second.status == 200, second.payload
        assert second.payload == first.payload
        assert second.payload["revision"] == 2
        assert [row["action"] for row in _field_events(world, field["field_id"])] == [
            "def_create",
            "def_update",
        ]
        assert len(_events(world, "field.def_updated")) == 1

    def test_archive_replay_after_archived_still_returns_200_with_same_payload(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        _set_selection(
            world, tokens, {"mode": "selected", "field_keys": ["impact"], "reason": "启用"}, rev=0
        )
        selection_events = len(_events(world, "field.project_selection_changed"))
        first = _call(
            world,
            "POST",
            f"/v1/custom-fields/{field['field_id']}/archive",
            token=tokens["owner"],
            body={"reason": "不再需要"},
            rev=1,
            key="cf-idem-archive",
        )
        assert first.status == 200, first.payload
        # 重放发生在「已归档」之后：仍必须返回首次的 200 结果，而不是 404/409
        second = _call(
            world,
            "POST",
            f"/v1/custom-fields/{field['field_id']}/archive",
            token=tokens["owner"],
            body={"reason": "不再需要"},
            rev=1,
            key="cf-idem-archive",
        )
        assert second.status == 200, second.payload
        assert second.payload == first.payload
        assert second.payload["affected_projects"] == [{"project_id": PRJ, "revision": 2}]
        assert second.payload["revision"] == 2
        # 选择 revision 只涨一次、事件各一条
        view = _selection(world, tokens)
        assert view.payload["selection"]["revision"] == 2
        assert len(_events(world, "field.project_selection_changed")) == selection_events + 1
        assert len(_events(world, "field.def_archived")) == 1
        assert [row["action"] for row in _field_events(world, field["field_id"])] == [
            "def_create",
            "def_archive",
        ]

    def test_selection_replay_returns_first_result_without_new_events(self, world):
        tokens = _seed(world)
        _field_of(_create(world, tokens))
        body = {"mode": "selected", "field_keys": ["impact"], "reason": "启用"}
        first = _call(
            world,
            "PUT",
            f"/v1/projects/{PRJ}/fields/selection",
            token=tokens["owner"],
            body=body,
            rev=0,
            key="cf-idem-selection",
        )
        assert first.status == 200, first.payload
        second = _call(
            world,
            "PUT",
            f"/v1/projects/{PRJ}/fields/selection",
            token=tokens["owner"],
            body=body,
            rev=0,
            key="cf-idem-selection",
        )
        assert second.status == 200, second.payload
        assert second.payload == first.payload
        assert second.payload["revision"] == 1
        assert len(_events(world, "field.project_selection_changed")) == 1

    def test_failed_write_releases_the_idempotency_key_for_retry(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        stale = _call(
            world,
            "POST",
            f"/v1/custom-fields/{field['field_id']}/archive",
            token=tokens["owner"],
            body={"reason": "归档"},
            rev=99,
            key="cf-idem-retry",
        )
        assert stale.status == 409, stale.payload
        assert stale.payload["code"] == "version_conflict"
        retried = _call(
            world,
            "POST",
            f"/v1/custom-fields/{field['field_id']}/archive",
            token=tokens["owner"],
            body={"reason": "归档"},
            rev=1,
            key="cf-idem-retry",
        )
        assert retried.status == 200, retried.payload
        assert retried.payload["field"]["archived"] is True


# ── 7. 归档推进受影响项目（selected ∪ mode=all）的 selection revision ─────────


class TestArchiveAffectedProjects:
    def test_archive_bumps_selected_and_all_mode_projects(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        selected = _set_selection(
            world, tokens, {"mode": "selected", "field_keys": ["impact"], "reason": "启用"}, rev=0
        )
        assert selected.status == 200, selected.payload
        all_mode = _set_selection(
            world,
            tokens,
            {"mode": "all", "reason": "全量"},
            project_id=OTHER_PRJ,
            rev=0,
            token_name="maintainer",
        )
        assert all_mode.status == 200, all_mode.payload

        world.add_story("issue-cf-keep", PRJ)
        _insert_value(world, field["field_id"], entity_type="issue", entity_id="issue-cf-keep")
        selection_events = len(_events(world, "field.project_selection_changed"))

        archived = _call(
            world,
            "POST",
            f"/v1/custom-fields/{field['field_id']}/archive",
            token=tokens["owner"],
            body={"reason": "不再需要"},
            rev=1,
            key=f"cf-archive-{next(_SEQ)}",
        )
        assert archived.status == 200, archived.payload
        assert archived.payload["affected_projects"] == [
            {"project_id": PRJ, "revision": 2},
            {"project_id": OTHER_PRJ, "revision": 2},
        ]

        events = _events(world, "field.project_selection_changed")[selection_events:]
        assert [
            (_payload(row)["project_id"], _payload(row)["mode"], _payload(row)["removed"])
            for row in events
        ] == [(PRJ, "selected", ["impact"]), (OTHER_PRJ, "all", ["impact"])]
        all_payload = _payload(events[1])
        assert all_payload["before"]["revision"] == 1
        assert all_payload["after"]["mode"] == "all"
        assert all_payload["after"]["revision"] == 2

        # 两个项目的读面都看不到该字段了；all 模式本身不变
        assert _selection(world, tokens).payload["fields"] == []
        other_view = _call(
            world, "GET", f"/v1/projects/{OTHER_PRJ}/fields", token=tokens["maintainer"]
        )
        assert other_view.status == 200
        assert other_view.payload["fields"] == []
        assert other_view.payload["selection"]["mode"] == "all"
        assert other_view.payload["selection"]["revision"] == 2

        # 历史 values / events 保留
        assert _raw(world, "SELECT COUNT(*) AS c FROM field_values")[0]["c"] == 1
        assert [row["action"] for row in _field_events(world, field["field_id"])] == [
            "def_create",
            "def_archive",
        ]


# ── 8. 自动化引用扫描：坏 JSON fail-closed（409 automation_reference_scan_failed）──


class TestReferenceScanFailClosed:
    @staticmethod
    def _archive(world, tokens, field):
        return _call(
            world,
            "POST",
            f"/v1/custom-fields/{field['field_id']}/archive",
            token=tokens["owner"],
            body={"reason": "归档"},
            rev=1,
            key=f"cf-archive-{next(_SEQ)}",
        )

    @staticmethod
    def _assert_not_archived(world, field):
        rows = _raw(
            world,
            "SELECT archived_at_ms, revision FROM field_defs WHERE field_id = ?",
            (field["field_id"],),
        )
        assert rows[0]["archived_at_ms"] is None
        assert rows[0]["revision"] == 1

    def test_malformed_condition_json_blocks_archive(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        _insert_rule(world, "rule_cf_bad_cond")
        _exec(
            world,
            "UPDATE automation_rules SET condition_json = ? WHERE id = ?",
            ("{not-json", "rule_cf_bad_cond"),
        )
        resp = self._archive(world, tokens, field)
        assert resp.status == 409, resp.payload
        assert resp.payload["code"] == "automation_reference_conflict"
        assert resp.payload["details"]["reason"] == "automation_reference_scan_failed"
        assert resp.payload["details"]["field_key"] == "impact"
        self._assert_not_archived(world, field)

    @pytest.mark.parametrize("actions_json", ["{not-list", "{}", '"set_custom_field"'])
    def test_malformed_or_non_list_actions_json_blocks_archive(self, world, actions_json):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        _insert_rule(world, "rule_cf_bad_actions")
        _exec(
            world,
            "UPDATE automation_rules SET actions_json = ? WHERE id = ?",
            (actions_json, "rule_cf_bad_actions"),
        )
        resp = self._archive(world, tokens, field)
        assert resp.status == 409, resp.payload
        assert resp.payload["code"] == "automation_reference_conflict"
        assert resp.payload["details"]["reason"] == "automation_reference_scan_failed"
        self._assert_not_archived(world, field)

    def test_non_object_condition_json_blocks_archive(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        _insert_rule(world, "rule_cf_cond_array")
        _exec(
            world,
            "UPDATE automation_rules SET condition_json = ? WHERE id = ?",
            ("[1, 2]", "rule_cf_cond_array"),
        )
        resp = self._archive(world, tokens, field)
        assert resp.status == 409, resp.payload
        assert resp.payload["details"]["reason"] == "automation_reference_scan_failed"
        self._assert_not_archived(world, field)

    def test_soft_deleted_malformed_rule_does_not_block_archive(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        _insert_rule(world, "rule_cf_bad_soft", deleted_at_ms=12345)
        _exec(
            world,
            "UPDATE automation_rules SET condition_json = ? WHERE id = ?",
            ("{not-json", "rule_cf_bad_soft"),
        )
        resp = self._archive(world, tokens, field)
        assert resp.status == 200, resp.payload
        assert resp.payload["field"]["archived"] is True

    def test_usage_read_surface_still_answers_when_a_rule_is_malformed(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        _insert_rule(world, "rule_cf_bad_usage")
        _exec(
            world,
            "UPDATE automation_rules SET condition_json = ? WHERE id = ?",
            ("{not-json", "rule_cf_bad_usage"),
        )
        resp = _call(
            world, "GET", f"/v1/custom-fields/{field['field_id']}/usage", token=tokens["owner"]
        )
        assert resp.status == 200, resp.payload
        assert resp.payload["automation_references"]["rule_ids"] == []


# ── 9. acknowledge_all_projects 必须是 JSON 布尔 ─────────────────────────────


class TestAckBooleanValidation:
    def test_create_rejects_non_boolean_acknowledge(self, world):
        tokens = _seed(world)
        _set_selection(world, tokens, {"mode": "all", "reason": "全量"}, rev=0)
        for bad in ("false", "true", 1, 0, None):
            resp = _call(
                world,
                "POST",
                "/v1/custom-fields",
                token=tokens["owner"],
                body=_create_body(
                    key="ack_flag",
                    label="确认开关",
                    required_at="create",
                    acknowledge_all_projects=bad,
                ),
                rev=0,
                key=f"cf-ack-{next(_SEQ)}",
            )
            assert resp.status == 400, (bad, resp.payload)
            assert resp.payload["code"] == "invalid_argument"
            assert resp.payload["details"]["field"] == "acknowledge_all_projects"
            assert resp.payload["details"]["reason"] == "acknowledge_all_projects_not_boolean"
        assert _raw(world, "SELECT COUNT(*) AS c FROM field_defs")[0]["c"] == 0

        ok = _create(
            world,
            tokens,
            key="ack_flag",
            label="确认开关",
            required_at="create",
            acknowledge_all_projects=True,
        )
        assert ok.status == 201, ok.payload

    def test_patch_rejects_non_boolean_acknowledge(self, world):
        tokens = _seed(world)
        field = _field_of(_create(world, tokens))
        _set_selection(world, tokens, {"mode": "all", "reason": "全量"}, rev=0)
        bad = _patch(
            world,
            tokens,
            field["field_id"],
            {"required_at": "create", "acknowledge_all_projects": "true", "reason": "改必填"},
        )
        assert bad.status == 400, bad.payload
        assert bad.payload["code"] == "invalid_argument"
        assert bad.payload["details"]["field"] == "acknowledge_all_projects"
        assert bad.payload["details"]["reason"] == "acknowledge_all_projects_not_boolean"
        rows = _raw(
            world,
            "SELECT required_at, revision FROM field_defs WHERE field_id = ?",
            (field["field_id"],),
        )
        assert rows[0]["required_at"] == "none"
        assert rows[0]["revision"] == 1

        ok = _patch(
            world,
            tokens,
            field["field_id"],
            {"required_at": "create", "acknowledge_all_projects": True, "reason": "改必填"},
        )
        assert ok.status == 200, ok.payload
        assert ok.payload["field"]["required_at"] == "create"


# ── 10. 删项目清理：issue/task 值 + 两张选择表（identity 值 / 定义 / 事件保留）──


class TestProjectDeleteCleanup:
    def test_delete_project_clears_issue_task_values_and_both_selection_tables(self, world):
        tokens = _seed(world)
        field = _field_of(
            _create(world, tokens, key="impact_both", label="双落点影响面", applies_to="both")
        )
        identity = _field_of(
            _create(world, tokens, key="handle", label="账号", applies_to="identity", visibility="public")
        )
        world.add_story("issue-cf-del", PRJ)
        world.add_phase("phase-cf-del", "issue-cf-del")
        world.add_task("task-cf-del", phase_id="phase-cf-del", story_id="issue-cf-del")
        _set_selection(
            world,
            tokens,
            {"mode": "selected", "field_keys": ["impact_both"], "reason": "启用"},
            rev=0,
        )
        _set_selection(
            world,
            tokens,
            {"mode": "all", "reason": "全量"},
            project_id=OTHER_PRJ,
            rev=0,
            token_name="maintainer",
        )
        _insert_value(world, field["field_id"], entity_type="issue", entity_id="issue-cf-del")
        _insert_value(world, field["field_id"], entity_type="task", entity_id="task-cf-del")
        _insert_value(
            world,
            identity["field_id"],
            entity_type="identity",
            entity_id="uid-cf-owner",
            value_json='"gh"',
            value_text="gh",
        )
        _exec(
            world,
            "INSERT INTO field_events (field_id, entity_type, entity_id, action)"
            " VALUES (?, 'issue', 'issue-cf-del', 'set')",
            (field["field_id"],),
        )
        events_before = _raw(world, "SELECT COUNT(*) AS c FROM field_events")[0]["c"]
        assert _raw(
            world,
            "SELECT COUNT(*) AS c FROM field_values WHERE entity_type IN ('issue', 'task')",
        )[0]["c"] == 2
        # 删项目前置：项目内不能有未删除 Issue（软删的随项目清理）；删除动作要人类 owner
        human_owner = "uid-cf-human-owner"
        human_token = world.mint(human_owner, kind="human", label="cf-human-owner")
        world.add_member(human_owner, "owner", project_id=PRJ)
        _exec(
            world,
            "UPDATE issues SET deleted_at_ms = 1700000001000, status = 'deleted' WHERE project_id = ?",
            (PRJ,),
        )

        response = _call(
            world,
            "DELETE",
            f"/v1/projects/{PRJ}",
            token=human_token,
            body={"reason": "清理字段数据"},
        )
        assert response.status == 200, response.payload

        # 本项目工作项值清空；identity 值保留
        assert _raw(
            world,
            "SELECT COUNT(*) AS c FROM field_values WHERE entity_type IN ('issue', 'task')",
        )[0]["c"] == 0
        assert _raw(
            world,
            "SELECT COUNT(*) AS c FROM field_values WHERE entity_type = 'identity'",
        )[0]["c"] == 1
        # 本项目两张选择表清空；另一项目的 all 选择不动
        assert _raw(
            world,
            "SELECT COUNT(*) AS c FROM project_field_selections WHERE project_id = ?",
            (PRJ,),
        )[0]["c"] == 0
        assert _raw(
            world,
            "SELECT COUNT(*) AS c FROM project_field_selection_items WHERE project_id = ?",
            (PRJ,),
        )[0]["c"] == 0
        other = _raw(
            world,
            "SELECT selection_mode, revision FROM project_field_selections WHERE project_id = ?",
            (OTHER_PRJ,),
        )
        assert [(row["selection_mode"], row["revision"]) for row in other] == [("all", 1)]
        # 全局定义 / 审计事件保留
        assert _raw(world, "SELECT COUNT(*) AS c FROM field_defs")[0]["c"] == 2
        assert events_before == 3
        assert _raw(world, "SELECT COUNT(*) AS c FROM field_events")[0]["c"] == events_before
