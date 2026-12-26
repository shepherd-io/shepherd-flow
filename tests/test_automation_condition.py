"""0.7.0 · #432 M0 · 事件自动化：条件 DSL 校验 + 纯函数求值。

真源：`docs/design/event-automation.md` §6（条件 DSL）与 §4.3（只读投影）。

两组用例：

1. **校验**（``validate_condition``）：组合节点 / 叶子结构、操作符闭集、路径白名单、
   深度 ≤5、节点 ≤50、值类型与长度上限、未知字段拒绝、稳定 reason。
2. **求值**（``evaluate``）：all / any / not、eq / ne / in / contains / exists /
   gt / gte / lt / lte、缺失路径与类型错误一律 fail-closed（false）。
"""

from __future__ import annotations

import pytest

from shepherd.flow import automation_condition as cond
from shepherd.flow.automation_condition import ConditionContext
from shepherd.flow.automation_errors import AutomationRuleError

# ── helpers ────────────────────────────────────────────────────────────────


def _fail_reason(fn, *args, **kwargs) -> str:
    with pytest.raises(AutomationRuleError) as exc:
        fn(*args, **kwargs)
    assert exc.value.code == "automation_rule_invalid"
    return exc.value.reason


def _static_context() -> ConditionContext:
    return ConditionContext(
        event={
            "event_id": 42,
            "event_type": "issue.transitioned",
            "schema_version": 1,
            "occurred_at_ms": 1_700_000_000_000,
            "project_id": "prj-1",
            "actor_uid": "uid-1",
            "actor_agent": "agent-a",
            "on_behalf": "",
            "resource_type": "issue",
            "resource_id": "iss-1",
            "before_rev": 2,
            "after_rev": 3,
            "payload": {
                "from": "open",
                "to": "resolved",
                "transition_key": "resolve_in_progress",
                "effect": "resolve",
                "policy_key": "default",
                "reason": "done",
                "nested": {"a": 1},
            },
        },
        issue={
            "id": "iss-1",
            "status": "resolved",
            "issue_type": "story",
            "business_line_key": "game",
            "workflow_policy_key": "default",
            "target_version": "v1.2",
            "assignee": "uid-1",
            "owner": "uid-owner",
            "archived": False,
            "roles": {"qa": "uid-qa", "reviewer": "", "pm": None},
            "custom_fields": {"size": "M", "priority": 3},
        },
        task={
            "id": "tk-1",
            "issue_id": "iss-1",
            "status": "in_progress",
            "role_key": "handler",
            "assignee": "uid-1",
        },
        project={"id": "prj-1"},
    )


# ── ① 校验：结构 ──────────────────────────────────────────────────────────


def test_empty_condition_is_valid_and_true():
    assert cond.validate_condition({}) == {}
    assert cond.validate_condition(None) == {}
    assert cond.evaluate({}, _static_context()) is True
    assert cond.evaluate(None, _static_context()) is True


def test_design_example_condition_validates():
    raw = {
        "all": [
            {"path": "event.event_type", "op": "eq", "value": "issue.transitioned"},
            {"path": "event.payload.to", "op": "eq", "value": "resolved"},
            {"path": "issue.business_line_key", "op": "in", "value": ["game", "tool"]},
            {"path": "issue.roles.qa", "op": "exists", "value": True},
        ]
    }
    normalized = cond.validate_condition(raw)
    assert normalized == raw
    assert cond.evaluate(normalized, _static_context()) is True


@pytest.mark.parametrize(
    "leaf",
    [
        {"path": "event.event_type", "op": "eq", "value": "task.claimed"},
        {"path": "event.before_rev", "op": "ne", "value": 1},
        {"path": "issue.business_line_key", "op": "in", "value": ["game", "tool"]},
        {"path": "issue.status", "op": "contains", "value": "solv"},
        {"path": "issue.roles.qa", "op": "exists", "value": True},
        {"path": "event.occurred_at_ms", "op": "gt", "value": 10},
        {"path": "event.occurred_at_ms", "op": "gte", "value": 10},
        {"path": "event.occurred_at_ms", "op": "lt", "value": 10},
        {"path": "event.occurred_at_ms", "op": "lte", "value": 10},
    ],
)
def test_every_operator_accepts_a_valid_leaf(leaf):
    assert cond.validate_condition(leaf) == leaf


def test_condition_not_object_and_non_mapping_values():
    assert _fail_reason(cond.validate_condition, []) == "condition_not_object"
    assert _fail_reason(cond.validate_condition, "issue.status") == "condition_not_object"


def test_combo_nodes_ambiguous_or_unknown_fields():
    assert _fail_reason(
        cond.validate_condition, {"all": [], "any": []}
    ) == "condition_node_ambiguous"
    assert _fail_reason(
        cond.validate_condition,
        {"all": [{"path": "issue.status", "op": "eq", "value": "open"}], "bogus": 1},
    ) == "condition_unknown_field"
    assert _fail_reason(cond.validate_condition, {"bogus": 1}) == "condition_unknown_field"
    assert _fail_reason(cond.validate_condition, {"all": []}) == "condition_children_empty"
    assert _fail_reason(
        cond.validate_condition,
        {"all": {"path": "issue.status", "op": "eq", "value": "open"}},
    ) == "condition_children_not_array"
    assert _fail_reason(
        cond.validate_condition,
        {"any": [{"all": [{"path": "issue.status", "op": "eq", "value": "open"}]}, 3]},
    ) == "condition_not_object"


def test_not_node_accepts_single_node_or_one_item_array():
    leaf = {"path": "issue.status", "op": "eq", "value": "done"}
    assert cond.validate_condition({"not": leaf}) == {"not": leaf}
    # 单元素数组会被规范化为单节点（求值语义等价）
    assert cond.validate_condition({"not": [leaf]}) == {"not": leaf}
    assert cond.evaluate({"not": [leaf]}, _static_context()) == cond.evaluate(
        {"not": leaf}, _static_context()
    )
    assert _fail_reason(
        cond.validate_condition, {"not": [leaf, leaf]}
    ) == "condition_not_operand_invalid"
    assert _fail_reason(cond.validate_condition, {"not": "x"}) == "condition_not_operand_invalid"


def test_leaf_structure_errors():
    assert _fail_reason(
        cond.validate_condition, {"path": "issue.status", "op": "eq", "value": "x", "extra": 1}
    ) == "condition_leaf_unknown_field"
    assert _fail_reason(cond.validate_condition, {"op": "eq", "value": "x"}) == "condition_leaf_missing_path"
    assert _fail_reason(cond.validate_condition, {"path": "issue.status", "value": "x"}) == "condition_leaf_missing_op"
    assert _fail_reason(cond.validate_condition, {"path": "issue.status", "op": "eq"}) == "condition_leaf_missing_value"
    assert _fail_reason(
        cond.validate_condition, {"path": "issue.status", "op": "eq", "value": None}
    ) == "condition_leaf_missing_value"
    assert _fail_reason(
        cond.validate_condition, {"path": "issue.status", "op": "regex", "value": ".*"}
    ) == "condition_op_unknown"
    assert _fail_reason(
        cond.validate_condition, {"path": "issue.status", "op": "EXISTS", "value": True}
    ) == "condition_op_unknown"
    assert _fail_reason(
        cond.validate_condition, {"path": "issue.roles.qa", "op": "exists", "value": "yes"}
    ) == "condition_exists_value_not_boolean"


def test_leaf_value_type_limits():
    assert _fail_reason(
        cond.validate_condition, {"path": "issue.status", "op": "eq", "value": ["open"]}
    ) == "condition_value_not_scalar"
    assert _fail_reason(
        cond.validate_condition, {"path": "issue.status", "op": "eq", "value": {"a": 1}}
    ) == "condition_value_not_scalar"
    assert _fail_reason(
        cond.validate_condition, {"path": "issue.status", "op": "eq", "value": "x" * 513}
    ) == "condition_value_too_long"
    assert _fail_reason(
        cond.validate_condition, {"path": "issue.status", "op": "in", "value": "open"}
    ) == "condition_value_not_array"
    assert _fail_reason(
        cond.validate_condition, {"path": "issue.status", "op": "in", "value": []}
    ) == "condition_value_array_empty"
    assert _fail_reason(
        cond.validate_condition, {"path": "issue.status", "op": "in", "value": list(range(21))}
    ) == "condition_value_too_many_items"
    assert _fail_reason(
        cond.validate_condition, {"path": "issue.status", "op": "in", "value": [["open"]]}
    ) == "condition_value_not_scalar"
    assert _fail_reason(
        cond.validate_condition, {"path": "event.occurred_at_ms", "op": "gt", "value": True}
    ) == "condition_compare_value_invalid"
    assert _fail_reason(
        cond.validate_condition, {"path": "event.occurred_at_ms", "op": "gt", "value": [1]}
    ) == "condition_value_not_scalar"


def test_path_whitelist_and_limits():
    ok_paths = [
        "event.event_type",
        "event.payload.to",
        "event.payload.from_uid",
        "issue.status",
        "issue.workflow_policy_key",
        "issue.roles.qa",
        "issue.roles.custom_role",
        "issue.custom_fields.size",
        "task.id",
        "task.role_key",
        "project.id",
    ]
    for path in ok_paths:
        assert cond.validate_path(path) == path

    bad_paths = [
        "issue.bogus",
        "event.bogus",
        "event.payload.to.deep",
        "event.payload.bad-key",
        "issue.roles.QA",
        "issue.roles.qa.extra",
        "issue.roles.",
        "issue.custom_fields.",
        "task.assignee.uid",
        "project.name",
        "role.qa",
        "",
    ]
    for path in bad_paths:
        assert _fail_reason(cond.validate_path, path) in {
            "condition_path_not_whitelisted",
            "condition_path_empty",
        }, path

    assert _fail_reason(cond.validate_path, 123) == "condition_path_not_string"
    assert _fail_reason(cond.validate_condition, {"path": "issue." + "a" * 130, "op": "eq", "value": "x"}) == "condition_path_too_long"


def test_condition_depth_boundary_is_five():
    def nest(depth: int) -> dict:
        node: dict = {"path": "issue.status", "op": "eq", "value": "open"}
        for _ in range(depth - 1):
            node = {"all": [node]}
        return node

    assert cond.validate_condition(nest(5))  # 深度 5 = 允许
    assert _fail_reason(cond.validate_condition, nest(6)) == "condition_depth_exceeded"


def test_condition_node_count_boundary_is_fifty():
    leaf = {"path": "issue.status", "op": "eq", "value": "open"}

    ok = {"all": [dict(leaf) for _ in range(49)]}  # 1 组合 + 49 叶子 = 50
    assert cond.validate_condition(ok)

    too_many = {"all": [dict(leaf) for _ in range(50)]}  # 51 节点
    assert _fail_reason(cond.validate_condition, too_many) == "condition_nodes_exceeded"


def test_condition_paths_extracts_all_leaf_paths():
    tree = {
        "all": [
            {"path": "event.event_type", "op": "eq", "value": "issue.transitioned"},
            {"any": [{"path": "issue.roles.qa", "op": "exists", "value": True}]},
            {"not": {"path": "issue.status", "op": "eq", "value": "done"}},
        ]
    }
    assert cond.condition_paths(tree) == [
        "event.event_type",
        "issue.roles.qa",
        "issue.status",
    ]


def test_role_and_custom_field_key_extraction():
    assert cond.role_key_of_path("issue.roles.qa") == "qa"
    assert cond.role_key_of_path("issue.status") == ""
    assert cond.custom_field_key_of_path("issue.custom_fields.size") == "size"
    assert cond.custom_field_key_of_path("issue.status") == ""


# ── ② 求值：组合与操作符 ──────────────────────────────────────────────────


def test_all_any_not_evaluation():
    ctx = _static_context()
    is_resolved = {"path": "event.payload.to", "op": "eq", "value": "resolved"}
    is_story = {"path": "issue.issue_type", "op": "eq", "value": "story"}
    is_bug = {"path": "issue.issue_type", "op": "eq", "value": "bug"}

    assert cond.evaluate({"all": [is_resolved, is_story]}, ctx) is True
    assert cond.evaluate({"all": [is_resolved, is_bug]}, ctx) is False
    assert cond.evaluate({"any": [is_bug, is_story]}, ctx) is True
    assert cond.evaluate({"any": [is_bug]}, ctx) is False
    assert cond.evaluate({"not": is_bug}, ctx) is True
    assert cond.evaluate({"not": is_resolved}, ctx) is False
    assert cond.evaluate({"not": {"all": [is_resolved, is_story]}}, ctx) is False


@pytest.mark.parametrize(
    "leaf,expected",
    [
        ({"path": "issue.status", "op": "eq", "value": "resolved"}, True),
        ({"path": "issue.status", "op": "eq", "value": "open"}, False),
        ({"path": "issue.status", "op": "ne", "value": "open"}, True),
        ({"path": "issue.status", "op": "ne", "value": "resolved"}, False),
        ({"path": "issue.business_line_key", "op": "in", "value": ["game", "tool"]}, True),
        ({"path": "issue.business_line_key", "op": "in", "value": ["tool"]}, False),
        ({"path": "issue.status", "op": "contains", "value": "solv"}, True),
        ({"path": "issue.status", "op": "contains", "value": "SOLV"}, False),
        ({"path": "issue.roles.qa", "op": "exists", "value": True}, True),
        ({"path": "issue.roles.qa", "op": "exists", "value": False}, False),
        ({"path": "issue.roles.reviewer", "op": "exists", "value": False}, True),
        ({"path": "issue.roles.pm", "op": "exists", "value": False}, True),
        ({"path": "issue.roles.missing", "op": "exists", "value": False}, True),
        ({"path": "event.occurred_at_ms", "op": "gt", "value": 1_600_000_000_000}, True),
        ({"path": "event.occurred_at_ms", "op": "gte", "value": 1_700_000_000_000}, True),
        ({"path": "event.occurred_at_ms", "op": "lt", "value": 1_700_000_000_000}, False),
        ({"path": "event.occurred_at_ms", "op": "lte", "value": 1_700_000_000_000}, True),
        ({"path": "event.payload.transition_key", "op": "gt", "value": "r"}, True),
        ({"path": "issue.before_rev", "op": "eq", "value": 1}, False),
        ({"path": "event.before_rev", "op": "eq", "value": 2}, True),
        ({"path": "issue.assignee", "op": "in", "value": ["uid-1", "uid-2"]}, True),
        ({"path": "issue.custom_fields.priority", "op": "eq", "value": 3}, True),
        ({"path": "issue.custom_fields.size", "op": "contains", "value": "M"}, True),
        ({"path": "task.role_key", "op": "eq", "value": "handler"}, True),
        ({"path": "project.id", "op": "eq", "value": "prj-1"}, True),
    ],
)
def test_operator_evaluation_matrix(leaf, expected):
    assert cond.evaluate(leaf, _static_context()) is expected


def test_contains_on_array_value():
    ctx = ConditionContext(
        event={"event_type": "issue.transitioned", "payload": {"tags": ["a", "b"]}}
    )
    assert cond.evaluate({"path": "event.payload.tags", "op": "contains", "value": "a"}, ctx) is True
    assert cond.evaluate({"path": "event.payload.tags", "op": "contains", "value": "c"}, ctx) is False
    assert cond.evaluate({"path": "event.payload.tags", "op": "contains", "value": 1}, ctx) is False
    assert cond.evaluate({"path": "event.payload.tags", "op": "contains", "value": ["a", "c"]}, ctx) is False
    assert cond.evaluate({"path": "event.payload.tags", "op": "contains", "value": ["a", "b"]}, ctx) is True


# ── ③ fail-closed ────────────────────────────────────────────────────────


def test_missing_path_is_false_for_positive_assertions_including_ne():
    ctx = _static_context()
    missing = {"path": "issue.roles.phantom", "op": "exists", "value": False}
    assert cond.evaluate(missing, ctx) is True

    assert cond.evaluate({"path": "issue.roles.phantom", "op": "eq", "value": "x"}, ctx) is False
    assert cond.evaluate({"path": "issue.roles.phantom", "op": "ne", "value": "x"}, ctx) is False
    assert cond.evaluate({"path": "event.payload.missing", "op": "eq", "value": ""}, ctx) is False
    assert cond.evaluate({"path": "event.payload.missing", "op": "ne", "value": ""}, ctx) is False
    assert cond.evaluate({"path": "event.payload.missing", "op": "in", "value": ["x"]}, ctx) is False
    assert cond.evaluate({"path": "event.payload.missing", "op": "contains", "value": "x"}, ctx) is False
    assert cond.evaluate({"path": "event.payload.missing", "op": "gt", "value": 0}, ctx) is False
    assert cond.evaluate({"path": "event.payload.missing", "op": "exists", "value": True}, ctx) is False


def test_type_mismatch_is_fail_closed():
    ctx = _static_context()
    # 数字与字符串不隐式转换
    assert cond.evaluate({"path": "event.before_rev", "op": "eq", "value": "2"}, ctx) is False
    assert cond.evaluate({"path": "event.before_rev", "op": "ne", "value": "2"}, ctx) is False
    assert cond.evaluate({"path": "event.before_rev", "op": "gt", "value": "1"}, ctx) is False
    # bool 与 number 不混（Python 里 True == 1，这里必须不相等）
    assert cond.evaluate({"path": "issue.archived", "op": "eq", "value": 0}, ctx) is False
    assert cond.evaluate({"path": "issue.archived", "op": "eq", "value": False}, ctx) is True
    # 数字列表里混字符串：严格相等不命中
    assert cond.evaluate(
        {"path": "issue.custom_fields.priority", "op": "in", "value": ["3", 3]}, ctx
    ) is True
    assert cond.evaluate(
        {"path": "issue.custom_fields.priority", "op": "in", "value": ["3"]}, ctx
    ) is False
    # 对非容器做 contains / 对字符串做 gt（类型不符）
    assert cond.evaluate({"path": "issue.custom_fields.priority", "op": "contains", "value": 3}, ctx) is False
    assert cond.evaluate({"path": "issue.archived", "op": "gt", "value": True}, ctx) is False


def test_missing_projection_is_fail_closed():
    event_only = ConditionContext(event={"event_type": "task.claimed", "payload": {}})
    assert cond.evaluate({"path": "issue.status", "op": "eq", "value": "open"}, event_only) is False
    assert cond.evaluate({"path": "issue.roles.qa", "op": "exists", "value": True}, event_only) is False
    assert cond.evaluate({"path": "task.id", "op": "exists", "value": True}, event_only) is False
    assert cond.evaluate({"path": "project.id", "op": "eq", "value": "prj-1"}, event_only) is False
    assert cond.evaluate({"path": "event.event_type", "op": "eq", "value": "task.claimed"}, event_only) is True
    # 投影缺失时 exists:false 是「不存在」的正向断言 ⇒ true
    assert cond.evaluate({"path": "issue.roles.qa", "op": "exists", "value": False}, event_only) is True


def test_evaluate_fail_closed_on_broken_structure_or_context():
    assert cond.evaluate("not-a-dict", _static_context()) is False
    assert cond.evaluate({"bogus": 1}, _static_context()) is False
    assert cond.evaluate({"all": "not-array"}, _static_context()) is False
    assert cond.evaluate({"path": "issue.status", "op": "regex", "value": ".*"}, _static_context()) is False

    class _Boom(dict):
        def __contains__(self, item):  # 模拟投影读取失败
            raise RuntimeError("boom")

    broken = ConditionContext(event=_Boom(event_type="x"))
    ok, reason = cond.evaluate_with_reason(
        {"path": "event.event_type", "op": "eq", "value": "x"}, broken
    )
    assert ok is False
    assert reason == "condition_error:RuntimeError"

    ok, reason = cond.evaluate_with_reason(
        {"path": "issue.status", "op": "eq", "value": "resolved"}, _static_context()
    )
    assert ok is True
    assert reason == ""


def test_current_projection_not_historical_snapshot_semantics():
    """§4.3 语义约束：投影是评估时的当前状态，历史值只能从 event.payload 读。"""
    ctx = ConditionContext(
        event={
            "event_type": "issue.transitioned",
            "payload": {"from": "open", "to": "resolved"},
        },
        issue={"status": "done"},  # 事件发生后 Issue 已被确认到 done
    )
    assert cond.evaluate({"path": "event.payload.to", "op": "eq", "value": "resolved"}, ctx) is True
    assert cond.evaluate({"path": "issue.status", "op": "eq", "value": "resolved"}, ctx) is False
    assert cond.evaluate({"path": "issue.status", "op": "eq", "value": "done"}, ctx) is True
