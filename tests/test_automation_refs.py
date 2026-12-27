"""0.7.0 · #432 M0 · 事件自动化：与 0.6 配置的静态引用校验（DB 留接口）。

真源：`docs/design/event-automation.md` §5.2（引用校验）/ §5.3（项目隔离、删除冲突）。

M0 不改 0.6 语义：这里只**读** ``workflow_statuses`` / ``workflow_roles`` /
``project_versions`` / ``project_members`` / ``project_field_defs``；
``ProjectReferenceChecker`` 是只读 SQLite 实现，``checker=None`` 时静态校验不碰 DB。
"""

from __future__ import annotations

import sqlite3

import pytest

from shepherd.flow import automation_refs as refs
from shepherd.flow import automation_rules as rules
from shepherd.flow import db as flow_db
from shepherd.flow.automation_errors import AutomationRuleError

BASE_RULE = {
    "name": "ref rule",
    "trigger": {"events": ["story.created"]},
    "condition": {},
    "actions": [{"type": "archive", "reason": "stale"}],
}


def _reason(fn, *args, **kwargs) -> str:
    with pytest.raises(AutomationRuleError) as exc:
        fn(*args, **kwargs)
    return exc.value.reason


def _seed(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO projects (id, name, project_key) VALUES ('prj-1', 'P1', 'P1')")
        conn.execute("INSERT INTO projects (id, name, project_key) VALUES ('prj-2', 'P2', 'P2')")
        members = [
            ("uid-dev", "developer", None),
            ("uid-reporter", "reporter", None),
            ("uid-owner", "owner", None),
            ("uid-gone", "developer", 123),
        ]
        for uid, role, revoked in members:
            conn.execute(
                "INSERT INTO project_members (project_id, uid, role, granted_by, granted_at_ms,"
                " revoked_at_ms) VALUES ('prj-1', ?, ?, 'uid-owner', 1, ?)",
                (uid, role, revoked),
            )
        versions = [
            ("ver-planned", "prj-1", "planned"),
            ("ver-current", "prj-1", "current"),
            ("ver-archived", "prj-1", "archived"),
            ("ver-other", "prj-2", "planned"),
        ]
        for version_id, project_id, state in versions:
            conn.execute(
                "INSERT INTO project_versions (version_id, project_id, name, state,"
                " created_at_ms, updated_at_ms) VALUES (?, ?, ?, ?, 1, 1)",
                (version_id, project_id, version_id, state),
            )
        conn.execute(
            "INSERT INTO field_defs (field_id, key, label, value_type, applies_to)"
            " VALUES ('fd-size', 'size', 'Size', 'string', 'issue')"
        )
        conn.execute(
            "INSERT INTO project_field_selections (project_id, selection_mode, revision)"
            " VALUES ('prj-1', 'selected', 1)"
        )
        conn.execute(
            "INSERT INTO project_field_selection_items (project_id, field_id, selected_by,"
            " selected_at_ms) VALUES ('prj-1', 'fd-size', 'uid-owner', 1)"
        )
        conn.execute(
            "INSERT INTO workflow_statuses (key, label, category, builtin, deleted_at_ms)"
            " VALUES ('triage', 'Triage', 'todo', 0, NULL)"
        )
        conn.execute(
            "INSERT INTO workflow_statuses (key, label, category, builtin, deleted_at_ms)"
            " VALUES ('gone_status', 'Gone', 'todo', 0, 99)"
        )
        conn.execute(
            "INSERT INTO workflow_roles (key, label, builtin, deleted_at_ms)"
            " VALUES ('triage_bot', 'Triage bot', 0, NULL)"
        )
        conn.execute(
            "INSERT INTO workflow_roles (key, label, builtin, deleted_at_ms)"
            " VALUES ('retired_role', 'Retired', 0, 99)"
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def db_path(tmp_path) -> str:
    path = str(tmp_path / "flow.db")
    flow_db.ensure_schema(path)
    _seed(path)
    return path


@pytest.fixture()
def checker(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        yield refs.ProjectReferenceChecker(conn, "prj-1")
    finally:
        conn.close()


# ── ① ProjectReferenceChecker（只读） ────────────────────────────────────


def test_checker_status_and_role_lookup(checker):
    assert checker.status_exists("open") is True
    assert checker.status_exists("triage") is True  # 自定义、未删除
    assert checker.status_exists("gone_status") is False  # 软删
    assert checker.status_exists("nope") is False
    assert checker.status_exists("") is False

    assert checker.role_exists("handler") is True  # 内置
    assert checker.role_exists("triage_bot") is True  # 自定义、未删除
    assert checker.role_exists("retired_role") is False  # 软删
    assert checker.role_exists("nope") is False


def test_checker_custom_field_version_and_member_lookup(checker):
    assert checker.custom_field_enabled("prj-1", "size", "issue") is True
    assert checker.custom_field_enabled("prj-1", "missing") is False
    # 实体错配（size 只 applies_to=issue）⇒ 未启用
    assert checker.custom_field_enabled("prj-1", "size", "task") is False
    # 别的项目没选这个字段 ⇒ 未启用（field_defs 全局未归档也不算数）
    assert checker.custom_field_enabled("prj-2", "size", "issue") is False
    # 定义行只在可用时返回（literal 校验要读 value_type / enum / validation）
    assert checker.custom_field_definition("prj-1", "size", "issue")["value_type"] == "string"
    assert checker.custom_field_definition("prj-1", "size", "task") is None
    assert (
        checker.custom_field_reference_reason("prj-1", "size", "task") == "applies_to_mismatch"
    )
    assert checker.custom_field_reference_reason("prj-2", "size", "issue") == "not_selected"

    assert checker.version_state("ver-planned") == "planned"
    assert checker.version_state("ver-current") == "current"
    assert checker.version_state("ver-archived") == "archived"
    assert checker.version_state("ver-other") == ""  # 属于别的项目
    assert checker.version_state("nope") == ""

    assert checker.member_role("uid-dev") == "developer"
    assert checker.member_role("uid-reporter") == "reporter"
    assert checker.member_role("uid-owner") == "owner"
    assert checker.member_role("uid-gone") == ""  # 已撤销
    assert checker.member_role("uid-stranger") == ""


def test_checker_fail_closed_on_missing_tables(tmp_path):
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT)")
        checker = refs.ProjectReferenceChecker(conn, "prj-1")
        assert checker.status_exists("open") is False
        assert checker.custom_field_enabled("prj-1", "size") is False
        assert checker.custom_field_enabled("prj-1", "size", "issue") is False
        assert checker.version_state("ver-1") == ""
        assert checker.member_role("uid-1") == ""
    finally:
        conn.close()


# ── ② validate_references（条件 + 动作） ──────────────────────────────────


def test_checker_none_skips_db_checks():
    # 未知角色 / 未知状态 / 不存在版本在没有 checker 时只过静态形状校验
    out = rules.validate_rule_input(
        {
            "name": "no-checker",
            "trigger": {"events": ["story.created"]},
            "condition": {"path": "issue.roles.never_existed", "op": "exists", "value": True},
            "actions": [
                {"type": "transition", "to_status": "never_existed", "reason": "r"},
                {"type": "set_target_version", "version_id": "ver-nope"},
                {"type": "assign", "assignee_uid": "uid-stranger"},
            ],
        },
        checker=None,
    )
    assert len(out.actions) == 3


def test_condition_role_and_custom_field_references_checked(checker):
    ok = rules.validate_rule_input(
        {
            "name": "ok refs",
            "trigger": {"events": ["story.created"]},
            "condition": {
                "all": [
                    {"path": "issue.roles.triage_bot", "op": "exists", "value": True},
                    {"path": "issue.custom_fields.size", "op": "eq", "value": "M"},
                ]
            },
            "actions": [{"type": "archive", "reason": "stale"}],
        },
        checker=checker,
    )
    assert ok.condition["all"][0]["path"] == "issue.roles.triage_bot"

    bad_role = _reason(
        rules.validate_rule_input,
        {
            "name": "bad role",
            "trigger": {"events": ["story.created"]},
            "condition": {"path": "issue.roles.retired_role", "op": "exists", "value": True},
            "actions": [{"type": "archive", "reason": "stale"}],
        },
        checker=checker,
    )
    assert bad_role == "unknown_role"

    bad_field = _reason(
        rules.validate_rule_input,
        {
            "name": "bad field",
            "trigger": {"events": ["story.created"]},
            "condition": {"path": "issue.custom_fields.missing", "op": "exists", "value": True},
            "actions": [{"type": "archive", "reason": "stale"}],
        },
        checker=checker,
    )
    assert bad_field == "custom_field_not_enabled"


def test_action_status_reference_checked(checker):
    ok = rules.validate_rule_input(
        {
            "name": "ok transition",
            "trigger": {"events": ["task.resolved"]},
            "actions": [{"type": "transition", "to_status": "triage", "reason": "reopen triage"}],
        },
        checker=checker,
    )
    assert ok.actions[0]["to_status"] == "triage"

    assert (
        _reason(
            rules.validate_rule_input,
            {
                "name": "bad status",
                "trigger": {"events": ["task.resolved"]},
                "actions": [{"type": "transition", "to_status": "gone_status", "reason": "r"}],
            },
            checker=checker,
        )
        == "unknown_status"
    )
    assert (
        _reason(
            rules.validate_rule_input,
            {
                "name": "bogus status",
                "trigger": {"events": ["task.resolved"]},
                "actions": [{"type": "transition", "to_status": "no_such_status", "reason": "r"}],
            },
            checker=checker,
        )
        == "unknown_status"
    )


def test_action_version_reference_checked(checker):
    for version_id in ("ver-planned", "ver-current"):
        out = rules.validate_rule_input(
            {
                "name": "ok version",
                "trigger": {"events": ["story.created"]},
                "actions": [{"type": "set_target_version", "version_id": version_id}],
            },
            checker=checker,
        )
        assert out.actions[0]["version_id"] == version_id

    assert (
        _reason(
            rules.validate_rule_input,
            {
                "name": "unknown version",
                "trigger": {"events": ["story.created"]},
                "actions": [{"type": "set_target_version", "version_id": "ver-nope"}],
            },
            checker=checker,
        )
        == "unknown_version"
    )
    assert (
        _reason(
            rules.validate_rule_input,
            {
                "name": "other project version",
                "trigger": {"events": ["story.created"]},
                "actions": [{"type": "set_target_version", "version_id": "ver-other"}],
            },
            checker=checker,
        )
        == "unknown_version"
    )
    assert (
        _reason(
            rules.validate_rule_input,
            {
                "name": "archived version",
                "trigger": {"events": ["story.created"]},
                "actions": [{"type": "set_target_version", "version_id": "ver-archived"}],
            },
            checker=checker,
        )
        == "version_archived"
    )


def test_action_member_references_checked(checker):
    ok = rules.validate_rule_input(
        {
            "name": "ok members",
            "trigger": {"events": ["task.resolved"]},
            "actions": [
                {"type": "assign", "assignee_uid": "uid-dev"},
                {"type": "append_task", "title": "t", "assignee_uid": "uid-owner", "role_key": "triage_bot"},
                {
                    "type": "notify",
                    "recipient_uids": ["uid-reporter", "uid-dev"],
                    "title": "t",
                    "message": "m",
                },
            ],
        },
        checker=checker,
    )
    assert len(ok.actions) == 3

    assert (
        _reason(
            rules.validate_rule_input,
            {
                "name": "stranger assign",
                "trigger": {"events": ["task.resolved"]},
                "actions": [{"type": "assign", "assignee_uid": "uid-stranger"}],
            },
            checker=checker,
        )
        == "member_not_found"
    )
    assert (
        _reason(
            rules.validate_rule_input,
            {
                "name": "revoked member assign",
                "trigger": {"events": ["task.resolved"]},
                "actions": [{"type": "assign", "assignee_uid": "uid-gone"}],
            },
            checker=checker,
        )
        == "member_not_found"
    )
    # assign 要求至少 developer；reporter 不够
    assert (
        _reason(
            rules.validate_rule_input,
            {
                "name": "reporter assign",
                "trigger": {"events": ["task.resolved"]},
                "actions": [{"type": "assign", "assignee_uid": "uid-reporter"}],
            },
            checker=checker,
        )
        == "member_role_insufficient"
    )
    # notify 只要求项目成员（reporter 可收）
    # append_task 的角色 key 也要存在
    assert (
        _reason(
            rules.validate_rule_input,
            {
                "name": "retired role task",
                "trigger": {"events": ["task.resolved"]},
                "actions": [{"type": "append_task", "title": "t", "role_key": "retired_role"}],
            },
            checker=checker,
        )
        == "unknown_role"
    )
    # notify 收件人必须是成员
    assert (
        _reason(
            rules.validate_rule_input,
            {
                "name": "stranger notify",
                "trigger": {"events": ["task.resolved"]},
                "actions": [
                    {
                        "type": "notify",
                        "recipient_uids": ["uid-dev", "uid-stranger"],
                        "title": "t",
                        "message": "m",
                    }
                ],
            },
            checker=checker,
        )
        == "member_not_found"
    )


def test_reference_extraction_helpers():
    condition = {
        "all": [
            {"path": "issue.status", "op": "eq", "value": "resolved"},
            {"any": [{"path": "issue.roles.qa", "op": "exists", "value": True}]},
        ]
    }
    actions = [
        {"type": "transition", "to_status": "in_progress", "reason": "r"},
        {"type": "append_task", "title": "t", "role_key": "handler"},
    ]
    assert refs.referenced_status_keys(condition, actions) == ["resolved", "in_progress"]
    assert refs.referenced_role_keys(condition, actions) == ["qa", "handler"]
    assert refs.referenced_custom_field_keys(condition) == []

    in_condition = {"path": "issue.status", "op": "in", "value": ["open", "resolved"]}
    assert refs.referenced_status_keys(in_condition, []) == ["open", "resolved"]
    # ne 也引用状态（标量值）；exists 不看 value，contains 是子串语义 ⇒ 都不计入
    ne_condition = {"not": {"path": "issue.status", "op": "ne", "value": "triage"}}
    assert refs.referenced_status_keys(ne_condition, []) == ["triage"]
    assert refs.referenced_status_keys(
        {"path": "issue.status", "op": "exists", "value": "triage"}, []
    ) == []
    assert refs.referenced_status_keys(
        {"path": "issue.status", "op": "contains", "value": "triage"}, []
    ) == []
    custom = {"path": "issue.custom_fields.size", "op": "exists", "value": True}
    assert refs.referenced_custom_field_keys(custom) == ["size"]


# ── ③ 删除冲突扫描（§5.3） ────────────────────────────────────────────────


def test_find_rule_ids_referencing_status_and_role(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        inserts = [
            (
                "rule_aaaaaaaaaaaaaaaa",
                '{"events":["story.created"]}',
                '{"path":"issue.status","op":"eq","value":"triage"}',
                '[{"type":"archive","reason":"r"}]',
                None,
            ),
            (
                "rule_bbbbbbbbbbbbbbbb",
                '{"events":["story.created"]}',
                "{}",
                '[{"type":"transition","to_status":"triage","reason":"r"}]',
                None,
            ),
            (
                "rule_cccccccccccccccc",
                '{"events":["story.created"]}',
                '{"path":"issue.roles.triage_bot","op":"exists","value":true}',
                '[{"type":"append_task","title":"t","role_key":"triage_bot"}]',
                None,
            ),
            (
                "rule_dddddddddddddddd",
                '{"events":["story.created"]}',
                '{"path":"issue.status","op":"eq","value":"triage"}',
                '[{"type":"archive","reason":"r"}]',
                123,  # 已软删，不参与冲突
            ),
            (
                "rule_eeeeeeeeeeeeeeee",
                '{"events":["story.created"]}',
                '{"path":"issue.status","op":"eq","value":"open"}',
                '[{"type":"archive","reason":"r"}]',
                None,
            ),
        ]
        for rule_id, trigger_json, condition_json, actions_json, deleted in inserts:
            conn.execute(
                "INSERT INTO automation_rules (id, project_id, name, trigger_json,"
                " condition_json, actions_json, deleted_at_ms, created_at_ms)"
                " VALUES (?, 'prj-1', ?, ?, ?, ?, ?, 1)",
                (rule_id, rule_id, trigger_json, condition_json, actions_json, deleted),
            )
        conn.commit()

        # triage：条件引用（rule_a）+ 动作引用（rule_b）；已删的 rule_d 不算
        assert refs.find_rule_ids_referencing(conn, status_key="triage") == [
            "rule_aaaaaaaaaaaaaaaa",
            "rule_bbbbbbbbbbbbbbbb",
        ]
        assert refs.find_rule_ids_referencing(conn, status_key="open") == ["rule_eeeeeeeeeeeeeeee"]
        assert refs.find_rule_ids_referencing(conn, status_key="resolved") == []

        # triage_bot：条件路径 + 动作 role_key 都命中 rule_c（只有一个 rule）
        assert refs.find_rule_ids_referencing(conn, role_key="triage_bot") == [
            "rule_cccccccccccccccc",
        ]
        assert refs.find_rule_ids_referencing(conn, role_key="qa") == []
    finally:
        conn.close()


def test_find_rule_ids_referencing_without_table(tmp_path):
    conn = sqlite3.connect(":memory:")
    try:
        assert refs.find_rule_ids_referencing(conn, status_key="x") == []
        assert refs.find_rule_ids_referencing(conn, role_key="x") == []
    finally:
        conn.close()


def test_reference_conflict_error_shape():
    err = refs.reference_conflict_error(
        status_key="triage", rule_ids=["rule_aaaaaaaaaaaaaaaa"]
    )
    assert err.code == "automation_reference_conflict"
    assert err.reason == "automation_reference_conflict"
    assert err.detail["rule_ids"] == ["rule_aaaaaaaaaaaaaaaa"]
    assert err.detail["status_key"] == "triage"

    role_err = refs.reference_conflict_error(role_key="triage_bot", rule_ids=["rule_b"])
    assert role_err.detail["role_key"] == "triage_bot"
    assert role_err.detail["status_key"] == ""


def test_zero_six_config_is_not_mutated_by_reference_checks(db_path):
    """引用校验只读：跑完 checker 后 0.6 表行数不变。"""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    before = {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in (
            "workflow_statuses",
            "workflow_roles",
            "workflow_policies",
            "workflow_transitions",
            "workflow_binding_roles" if False else "project_workflow_bindings",
            "project_versions",
            "project_members",
            "field_defs",
            "project_field_selections",
            "project_field_selection_items",
        )
    }
    checker = refs.ProjectReferenceChecker(conn, "prj-1")
    rules.validate_rule_input(
        {
            "name": "read only",
            "trigger": {"events": ["story.created"]},
            "condition": {"path": "issue.roles.triage_bot", "op": "exists", "value": True},
            "actions": [
                {"type": "transition", "to_status": "triage", "reason": "r"},
                {"type": "set_target_version", "version_id": "ver-current"},
                {"type": "assign", "assignee_uid": "uid-dev"},
            ],
        },
        checker=checker,
    )
    after = {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in before
    }
    assert after == before
    conn.close()
