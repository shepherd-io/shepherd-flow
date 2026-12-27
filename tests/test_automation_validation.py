"""0.7.0 · #432 M0 · 事件自动化：规则 schema 校验（trigger / condition / actions）。

真源：`docs/design/event-automation.md` §5（规则模型与配置校验）/ §7（动作闭集）。

覆盖：

- 七个动作的 happy path（0.7.1 · #260 M4b 加 ``set_custom_field``）+ 未知动作 /
  未知字段 / 缺必填 / 类型不符 / 超长 / 非法格式；
- 每个操作符一条合法叶子（结构校验）；
- 边界：触发事件 20 / 21、动作 10 / 11、深度 5 / 6、节点 50 / 51、动作总序列化 ≤32KB；
- 未知事件、非法 glob、未命中目录的 glob、未知顶层字段、缺失值；
- 稳定错误码 ``automation_rule_invalid`` + reason；
- 纯辅助：id 形状、确定性序列化、`merge_rule_patch`、`activate_cursor`。
"""

from __future__ import annotations

import copy
import sqlite3

import pytest

from shepherd.flow import automation_actions as actions_mod
from shepherd.flow import automation_rules as rules
from shepherd.flow.automation_errors import AutomationRuleError

BASE_RULE = {
    "name": "Auto target version",
    "description": "set target version on created stories",
    "enabled": True,
    "trigger": {"events": ["story.created"]},
    "condition": {"all": [{"path": "issue.issue_type", "op": "eq", "value": "story"}]},
    "actions": [{"type": "set_target_version", "version_id": "ver-1"}],
}

ALL_SIX_ACTIONS = [
    {"type": "set_target_version", "version_id": "ver-1"},
    {"type": "assign", "assignee_uid": "uid-1"},
    {"type": "transition", "to_status": "in_progress", "reason": "auto start"},
    {"type": "append_task", "title": "follow up", "description": "d", "role_key": "handler", "assignee_uid": "uid-1"},
    {"type": "notify", "recipient_uids": ["uid-1", "uid-2"], "title": "t", "message": "m"},
    {"type": "archive", "reason": "stale"},
]


def _rule(**overrides):
    data = copy.deepcopy(BASE_RULE)
    data.update(overrides)
    return data


def _reason(fn, *args, **kwargs) -> str:
    with pytest.raises(AutomationRuleError) as exc:
        fn(*args, **kwargs)
    assert exc.value.code == "automation_rule_invalid"
    return exc.value.reason


# ── ① happy path ──────────────────────────────────────────────────────────


def test_minimal_rule_validates_with_defaults():
    out = rules.validate_rule_input(
        {
            "name": "  minimal  ",
            "trigger": {"events": ["story.created"]},
            "actions": [{"type": "archive", "reason": "stale"}],
        }
    )
    assert out.name == "minimal"
    assert out.description == ""
    assert out.enabled is True
    assert out.condition == {}
    assert out.trigger == {"events": ["story.created"]}
    assert out.actions == [{"type": "archive", "reason": "stale"}]


def test_full_rule_with_all_six_actions_validates():
    out = rules.validate_rule_input(_rule(actions=ALL_SIX_ACTIONS))
    assert [a["type"] for a in out.actions] == [
        "set_target_version",
        "assign",
        "transition",
        "append_task",
        "notify",
        "archive",
    ]
    # 规范化后的动作键序 = type + 参数声明序
    assert list(out.actions[2]) == ["type", "to_status", "reason"]


@pytest.mark.parametrize(
    "action",
    [
        {"type": "set_target_version", "version_id": "ver-1"},
        {"type": "assign", "assignee_uid": "uid-1"},
        {"type": "transition", "to_status": "in_progress", "reason": "auto start"},
        {"type": "append_task", "title": "follow up"},
        {
            "type": "append_task",
            "title": "follow up",
            "description": "d",
            "role_key": "handler",
            "assignee_uid": "uid-1",
        },
        {"type": "notify", "recipient_uids": ["uid-1"], "title": "t", "message": "m"},
        {"type": "archive", "reason": "stale"},
    ],
)
def test_each_action_happy_path(action):
    normalized = actions_mod.validate_action(action)
    assert normalized["type"] == action["type"]


# ── ② 每个操作符的合法叶子（在规则里） ────────────────────────────────────


@pytest.mark.parametrize(
    "leaf",
    [
        {"path": "event.event_type", "op": "eq", "value": "story.created"},
        {"path": "event.event_type", "op": "ne", "value": "issue.created"},
        {"path": "issue.status", "op": "in", "value": ["open", "resolved"]},
        {"path": "issue.status", "op": "contains", "value": "res"},
        {"path": "issue.roles.qa", "op": "exists", "value": True},
        {"path": "event.occurred_at_ms", "op": "gt", "value": 1},
        {"path": "event.occurred_at_ms", "op": "gte", "value": 1},
        {"path": "event.occurred_at_ms", "op": "lt", "value": 1},
        {"path": "event.occurred_at_ms", "op": "lte", "value": 1},
    ],
)
def test_each_operator_valid_inside_rule(leaf):
    out = rules.validate_rule_input(_rule(condition=leaf))
    assert out.condition == leaf


# ── ③ trigger 校验 ────────────────────────────────────────────────────────


def test_trigger_accepts_exact_and_glob_and_dedupes_preserving_order():
    out = rules.validate_rule_input(
        _rule(
            trigger={
                "events": [
                    "issue.*",
                    "story.created",
                    "issue.*",
                    "task.claim??",
                ]
            }
        )
    )
    assert out.trigger == {"events": ["issue.*", "story.created", "task.claim??"]}


def test_trigger_event_count_boundaries():
    events = ["task.appended" for _ in range(1)]
    # 去重后 1 项仍合法（重复被合并），构造 20 个不同真实事件
    from shepherd.flow.automation_events import EVENT_ACTIONS

    distinct = sorted(EVENT_ACTIONS)[:20]
    assert len(distinct) == 20
    assert rules.validate_trigger({"events": distinct}) == {"events": distinct}
    assert _reason(rules.validate_trigger, {"events": distinct + [sorted(EVENT_ACTIONS)[20]]}) == (
        "trigger_events_too_many"
    )
    assert events  # 保底引用


def test_trigger_structure_errors():
    assert _reason(rules.validate_trigger, "story.created") == "trigger_not_object"
    assert _reason(rules.validate_trigger, {}) == "trigger_events_missing"
    assert _reason(rules.validate_trigger, {"events": ["story.created"], "x": 1}) == "unknown_trigger_field"
    assert _reason(rules.validate_trigger, {"events": "story.created"}) == "trigger_events_not_array"
    assert _reason(rules.validate_trigger, {"events": []}) == "trigger_events_empty"
    assert _reason(rules.validate_trigger, {"events": [1]}) == "trigger_event_not_string"
    assert _reason(rules.validate_trigger, {"events": ["  "]}) == "trigger_event_empty"
    assert _reason(rules.validate_trigger, {"events": ["a" * 129]}) == "trigger_event_too_long"


def test_trigger_unknown_event_and_bad_glob():
    assert _reason(rules.validate_trigger, {"events": ["issue.created"]}) == "trigger_event_unknown"
    assert _reason(rules.validate_trigger, {"events": ["issue.nope"]}) == "trigger_event_unknown"
    assert _reason(rules.validate_trigger, {"events": ["issue created"]}) == "trigger_event_invalid_pattern"
    assert _reason(rules.validate_trigger, {"events": ["issue/created"]}) == "trigger_event_invalid_pattern"
    assert _reason(rules.validate_trigger, {"events": ["issue.created;drop"]}) == "trigger_event_invalid_pattern"
    assert _reason(rules.validate_trigger, {"events": ["nope.*"]}) == "trigger_pattern_no_match"
    assert _reason(rules.validate_trigger, {"events": ["issue.zzz*"]}) == "trigger_pattern_no_match"


# ── ④ actions 校验 ────────────────────────────────────────────────────────


def test_actions_structure_and_count_boundaries():
    assert _reason(actions_mod.validate_actions, "x") == "actions_not_array"
    assert _reason(actions_mod.validate_actions, []) == "actions_empty"
    assert _reason(actions_mod.validate_actions, ["x"]) == "action_not_object"
    ok = [{"type": "archive", "reason": f"r{i}"} for i in range(10)]
    assert len(actions_mod.validate_actions(ok)) == 10
    too_many = ok + [{"type": "archive", "reason": "r10"}]
    assert _reason(actions_mod.validate_actions, too_many) == "actions_too_many"


def test_unknown_action_and_unknown_field_rejected():
    assert _reason(actions_mod.validate_action, {"type": "delete_everything"}) == "unknown_action"
    assert _reason(actions_mod.validate_action, {}) == "unknown_action"
    assert _reason(
        actions_mod.validate_action, {"type": "archive", "reason": "x", "force": True}
    ) == "unknown_action_field"
    assert _reason(
        actions_mod.validate_action, {"type": "assign", "assignee_uid": "u", "note": "n"}
    ) == "unknown_action_field"


@pytest.mark.parametrize(
    "action",
    [
        {"type": "set_target_version"},
        {"type": "assign"},
        {"type": "transition", "to_status": "in_progress"},
        {"type": "transition", "reason": "r"},
        {"type": "append_task"},
        {"type": "notify", "title": "t", "message": "m"},
        {"type": "notify", "recipient_uids": ["u"], "message": "m"},
        {"type": "notify", "recipient_uids": ["u"], "title": "t"},
        {"type": "archive"},
    ],
)
def test_missing_required_action_field(action):
    assert _reason(actions_mod.validate_action, action) == "missing_action_field"


@pytest.mark.parametrize(
    "action,expected_reason",
    [
        ({"type": "archive", "reason": 123}, "action_field_type_mismatch"),
        ({"type": "archive", "reason": "   "}, "action_field_empty"),
        ({"type": "archive", "reason": "r" * 513}, "action_field_too_long"),
        ({"type": "transition", "to_status": "in_progress", "reason": "r" * 513}, "action_field_too_long"),
        ({"type": "transition", "to_status": "done", "reason": "r"}, "transition_done_forbidden"),
        ({"type": "transition", "to_status": "DONE", "reason": "r"}, "action_field_invalid"),
        ({"type": "transition", "to_status": "in-progress", "reason": "r"}, "action_field_invalid"),
        ({"type": "assign", "assignee_uid": ""}, "action_field_empty"),
        ({"type": "assign", "assignee_uid": "uid 1"}, "action_field_invalid"),
        ({"type": "assign", "assignee_uid": "u" * 129}, "action_field_too_long"),
        ({"type": "append_task", "title": "t" * 201}, "action_field_too_long"),
        ({"type": "append_task", "title": "t", "description": "d" * 2001}, "action_field_too_long"),
        ({"type": "append_task", "title": "t", "role_key": "QA"}, "action_field_invalid"),
        ({"type": "append_task", "title": "t", "role_key": "x"}, "action_field_invalid"),
        ({"type": "notify", "recipient_uids": "uid-1", "title": "t", "message": "m"}, "action_field_type_mismatch"),
        ({"type": "notify", "recipient_uids": [], "title": "t", "message": "m"}, "action_field_too_few_items"),
        ({"type": "notify", "recipient_uids": [1], "title": "t", "message": "m"}, "action_field_type_mismatch"),
        ({"type": "notify", "recipient_uids": ["u"] * 21, "title": "t", "message": "m"}, "action_field_too_many_items"),
        ({"type": "notify", "recipient_uids": ["u"], "title": "t" * 201, "message": "m"}, "action_field_too_long"),
        ({"type": "notify", "recipient_uids": ["u"], "title": "t", "message": "m" * 2001}, "action_field_too_long"),
        ({"type": "set_target_version", "version_id": ""}, "action_field_empty"),
    ],
)
def test_action_field_validation_matrix(action, expected_reason):
    assert _reason(actions_mod.validate_action, action) == expected_reason


def test_notify_recipients_dedupe_preserving_order():
    out = actions_mod.validate_action(
        {"type": "notify", "recipient_uids": [" b ", "a", "b"], "title": "t", "message": "m"}
    )
    assert out["recipient_uids"] == ["b", "a"]


def test_actions_serialized_size_limit():
    huge = [
        {
            "type": "notify",
            "recipient_uids": [f"u{i:02d}" + "x" * 120 for i in range(20)],
            "title": "t" * 200,
            "message": "m" * 2000,
        }
        for _ in range(10)
    ]
    assert len(actions_mod.dumps_canonical(huge).encode("utf-8")) > actions_mod.ACTIONS_JSON_MAX_BYTES
    assert _reason(actions_mod.validate_actions, huge) == "actions_too_large"


def test_action_specs_expose_closed_set_and_schema():
    specs = actions_mod.action_specs()
    assert [s["type"] for s in specs] == list(actions_mod.ACTION_TYPES)
    assert actions_mod.ACTION_TYPES == (
        "set_target_version",
        "assign",
        "transition",
        "append_task",
        "notify",
        "archive",
        "set_custom_field",
    )
    for spec in specs:
        assert spec["description"]
        assert spec["params"]
        for param in spec["params"]:
            assert param["type"] in {"string", "string_list", "any"}
    # 0.7.1 · #260 M4b：只有 set_custom_field.value 可空（null = 清除）
    by_name = {spec["type"]: spec for spec in specs}
    nullable = {
        param["name"]
        for spec in specs
        for param in spec["params"]
        if param.get("nullable")
    }
    assert nullable == {"value"}
    assert actions_mod.get_action_spec("set_custom_field") is not None
    assert by_name["set_custom_field"]["params"][1]["type"] == "any"


def test_referenced_keys_helpers():
    assert actions_mod.referenced_status_keys(
        [{"type": "transition", "to_status": "in_progress", "reason": "r"}]
    ) == ["in_progress"]
    assert actions_mod.referenced_role_keys(
        [
            {"type": "append_task", "title": "t", "role_key": "handler"},
            {"type": "archive", "reason": "r"},
        ]
    ) == ["handler"]


# ── ⑤ 规则顶层校验 ────────────────────────────────────────────────────────


def test_rule_top_level_errors():
    assert _reason(rules.validate_rule_input, "x") == "rule_not_object"
    assert _reason(rules.validate_rule_input, _rule(bogus=1)) == "unknown_field"
    assert _reason(rules.validate_rule_input, _rule(name="")) == "name_required"
    assert _reason(rules.validate_rule_input, {k: v for k, v in BASE_RULE.items() if k != "name"}) == "name_required"
    assert _reason(rules.validate_rule_input, _rule(name=123)) == "name_not_string"
    assert _reason(rules.validate_rule_input, _rule(name="n" * 121)) == "name_too_long"
    assert _reason(rules.validate_rule_input, _rule(description=123)) == "description_not_string"
    assert _reason(rules.validate_rule_input, _rule(description="d" * 501)) == "description_too_long"
    assert _reason(rules.validate_rule_input, _rule(enabled=1)) == "enabled_not_boolean"
    assert _reason(rules.validate_rule_input, _rule(trigger=None)) == "trigger_required"
    assert _reason(rules.validate_rule_input, _rule(actions=None)) == "actions_required"


def test_rule_rejects_unknown_event_and_operator_in_nested_condition():
    bad_event = _rule(trigger={"events": ["issue.created"]})
    assert _reason(rules.validate_rule_input, bad_event) == "trigger_event_unknown"
    bad_leaf = _rule(condition={"all": [{"path": "issue.status", "op": "matches", "value": ".*"}]})
    assert _reason(rules.validate_rule_input, bad_leaf) == "condition_op_unknown"
    bad_path = _rule(condition={"all": [{"path": "issue.secret", "op": "eq", "value": "x"}]})
    assert _reason(rules.validate_rule_input, bad_path) == "condition_path_not_whitelisted"


def test_rule_limits_boundaries_through_full_rule():
    # 深度 5 通过 / 6 拒绝
    def nest(depth: int) -> dict:
        node: dict = {"path": "issue.status", "op": "eq", "value": "open"}
        for _ in range(depth - 1):
            node = {"all": [node]}
        return node

    assert rules.validate_rule_input(_rule(condition=nest(5))).condition
    assert _reason(rules.validate_rule_input, _rule(condition=nest(6))) == "condition_depth_exceeded"

    leaf = {"path": "issue.status", "op": "eq", "value": "open"}
    assert rules.validate_rule_input(_rule(condition={"all": [dict(leaf) for _ in range(49)]}))
    assert _reason(
        rules.validate_rule_input, _rule(condition={"all": [dict(leaf) for _ in range(50)]})
    ) == "condition_nodes_exceeded"


def test_strict_error_code_and_detail_shape():
    with pytest.raises(AutomationRuleError) as exc:
        rules.validate_rule_input(_rule(trigger={"events": ["nope.event"]}))
    err = exc.value
    assert err.code == "automation_rule_invalid"
    assert err.reason == "trigger_event_unknown"
    assert err.detail["reason"] == "trigger_event_unknown"
    assert err.detail["field"] == "trigger.events[0]"
    assert err.detail["action"] == "nope.event"


# ── ⑥ patch / id / 序列化 / 游标 ──────────────────────────────────────────


def test_merge_rule_patch_revalidates_whole_rule():
    current = rules.validate_rule_input(BASE_RULE).to_dict()
    patched = rules.merge_rule_patch(current, {"name": "renamed"})
    assert patched.name == "renamed"
    assert patched.actions == current["actions"]

    enabled = rules.merge_rule_patch(current, {"enabled": False})
    assert enabled.enabled is False

    assert _reason(rules.merge_rule_patch, current, {"trigger": {"events": ["issue.created"]}}) == (
        "trigger_event_unknown"
    )
    assert _reason(rules.merge_rule_patch, current, {"bogus": 1}) == "unknown_field"
    assert _reason(rules.merge_rule_patch, current, "x") == "rule_not_object"


def test_id_generators_and_shapes():
    rule_id = rules.new_rule_id()
    run_id = rules.new_run_id()
    assert rules.is_rule_id(rule_id)
    assert rules.is_run_id(run_id)
    assert rule_id != rules.new_rule_id()
    assert not rules.is_rule_id(run_id)
    assert not rules.is_run_id(rule_id)
    assert not rules.is_rule_id("rule_XYZ")
    assert not rules.is_run_id("run_123")


def test_is_enable_transition_only_for_zero_to_one():
    assert rules.is_enable_transition(False, True) is True
    assert rules.is_enable_transition(True, True) is False
    assert rules.is_enable_transition(True, False) is False
    assert rules.is_enable_transition(False, False) is False


def test_storage_serialization_roundtrip():
    out = rules.validate_rule_input(_rule(actions=ALL_SIX_ACTIONS))
    trigger_json, condition_json, actions_json = rules.dumps_rule_components(out)
    assert rules.loads_trigger(trigger_json) == out.trigger
    assert rules.loads_condition(condition_json) == out.condition
    assert rules.loads_actions(actions_json) == out.actions
    # 坏值读侧不抛
    assert rules.loads_trigger("not json") == {}
    assert rules.loads_condition("[]") == {}
    assert rules.loads_actions("{}") == []


def test_activate_cursor_reads_max_domain_event_id():
    conn = sqlite3.connect(":memory:")
    try:
        # 缺表 ⇒ 0（fail-safe：不重放历史）
        assert rules.activate_cursor(conn) == 0
        conn.executescript(
            """
            CREATE TABLE domain_events (id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT);
            INSERT INTO domain_events (action) VALUES ('story.created');
            INSERT INTO domain_events (action) VALUES ('issue.transitioned');
            """
        )
        assert rules.activate_cursor(conn) == 2
    finally:
        conn.close()


def test_runner_and_audit_constants():
    assert rules.RUNNER_NAME == "automation"
    assert rules.RUNNER_LEASE_NAME == "automation"
    assert rules.TABLE_RULES == "automation_rules"
    assert rules.TABLE_RUNS == "automation_runs"
    assert rules.TABLE_RUNNER_STATE == "automation_runner_state"
    assert rules.TABLE_RUNNER_LEASE == "automation_runner_lease"
    assert rules.RUN_STATUSES == ("succeeded", "failed")
    assert rules.RESOURCE_TYPE_AUTOMATION_RULE == "automation_rule"
    assert {
        rules.ACTION_RULE_CREATED,
        rules.ACTION_RULE_UPDATED,
        rules.ACTION_RULE_ENABLED,
        rules.ACTION_RULE_DISABLED,
        rules.ACTION_RULE_DELETED,
    } == {
        "automation.rule_created",
        "automation.rule_updated",
        "automation.rule_enabled",
        "automation.rule_disabled",
        "automation.rule_deleted",
    }
