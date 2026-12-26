"""0.7.0 · #432 M0 · 事件自动化：v1 事件目录 + 规范化事件信封。

真源：`docs/design/event-automation.md` §4（事件契约）。

本文件钉三件事：

1. **不发明事件**：目录里每条 action 都必须在 ``src/shepherd`` 的真实代码里以字符串
   字面量出现（命令层 / 生命周期层 / 门禁层写入 ``domain_events`` 的那一处）；
   同时钉住任务要求覆盖的关键事件都在目录里。
2. **Issue 创建事件是 ``story.created``**：代码里没有 ``issue.created``（0.6 兼容期
   保留旧名），目录不登记它 —— 写 ``issue.created`` 的规则在配置校验时被拒，
   不会变成「配了永远不触发」。
3. **信封 / glob / 目录投影**：``normalize_event`` 字段对齐 §4.2；glob 语义与订阅
   同源（``subscriptions.pattern_matches``）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from shepherd.flow import automation_events as ev
from shepherd.flow import events as flow_events
from shepherd.flow import subscriptions as subs

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src" / "shepherd"
PY_FILES = sorted(SRC_ROOT.rglob("*.py"))

#: 任务要求覆盖的关键事件（真实存在的事件名）。
REQUIRED_EVENTS = (
    "story.created",
    "issue.transitioned",
    "issue.assigned",
    "issue.role_assigned",
    "issue.target_version_changed",
    "task.appended",
    "task.claimed",
    "task.resolved",
    "delivery.submitted",
    "acceptance.decided",
)


def _source_texts() -> list[str]:
    return [path.read_text(encoding="utf-8") for path in PY_FILES]


def test_required_events_are_registered():
    for action in REQUIRED_EVENTS:
        assert ev.is_registered(action), f"事件目录缺关键事件：{action}"
        entry = ev.get_event_type(action)
        assert entry is not None
        assert entry.resource_type in {
            ev.RESOURCE_TYPE_ISSUE,
            ev.RESOURCE_TYPE_TASK,
            ev.RESOURCE_TYPE_DELIVERY,
            ev.RESOURCE_TYPE_VERSION,
            ev.RESOURCE_TYPE_PROJECT,
        }
        assert entry.payload_fields, f"{action} 应声明 payload 字段"
        assert entry.schema_version == ev.SCHEMA_VERSION == 1


def test_issue_created_is_not_invented():
    # 代码里 Issue 创建事件的 action 是 story.created（0.6 兼容期旧名），
    # 没有 issue.created 的写入点 —— 目录不登记它。
    assert not ev.is_registered("issue.created")
    assert ev.is_registered("story.created")
    assert "issue.created" not in ev.EVENT_ACTIONS
    # 反向确认：源码里确有 "story.created" 字面量、没有 "issue.created" 写入点。
    texts = "\n".join(_source_texts())
    assert '"story.created"' in texts
    assert '"issue.created"' not in texts


def test_catalog_actions_all_exist_in_source_code():
    """目录里登记的每个 action 都必须在源码里真实出现（防止发明事件名）。"""
    texts = "\n".join(_source_texts())
    missing = [action for action in sorted(ev.EVENT_ACTIONS) if f'"{action}"' not in texts]
    assert not missing, f"目录登记了源码里不存在的 action：{missing}"


def test_catalog_shape_and_uniqueness():
    entries = ev.list_event_types()
    assert len(entries) == len(ev.EVENT_ACTIONS)
    actions = [entry.action for entry in entries]
    assert len(actions) == len(set(actions))

    payload = ev.catalog()
    assert len(payload) == len(entries)
    for item in payload:
        assert set(item) == {
            "action",
            "resource_type",
            "description",
            "schema_version",
            "payload_fields",
        }
        assert item["description"]
        for field in item["payload_fields"]:
            assert set(field) == {"name", "type", "required", "description"}
            assert field["type"] in {
                "string",
                "integer",
                "number",
                "boolean",
                "array",
                "object",
                "any",
            }


def test_key_event_payload_fields_match_real_emit_sites():
    assert ev.payload_field_names("issue.transitioned") >= {
        "from",
        "to",
        "transition_key",
        "effect",
        "policy_key",
        "reason",
    }
    assert ev.payload_field_names("issue.assigned") >= {"from_uid", "to_uid", "reason"}
    assert ev.payload_field_names("issue.role_assigned") >= {"role", "from_uid", "to_uid"}
    assert ev.payload_field_names("issue.target_version_changed") >= {"from", "to"}
    assert ev.payload_field_names("task.appended") >= {
        "task_id",
        "issue_id",
        "phase_id",
        "title",
        "role_key",
        "assignee",
    }
    assert ev.payload_field_names("task.claimed") >= {"claim_id", "lease_expires_at_ms"}
    assert ev.payload_field_names("task.resolved") >= {"from", "to", "summary", "source"}
    assert ev.payload_field_names("delivery.submitted") >= {"task_id", "manifest_digest"}
    assert ev.payload_field_names("acceptance.decided") >= {"acceptance_id", "verdict"}
    assert ev.payload_field_names("story.created") >= {"title", "flow", "business_line_key"}


def test_glob_matching_expands_against_catalog_only():
    issue_actions = ev.matching_event_types("issue.*")
    assert "issue.transitioned" in issue_actions
    assert "issue.assigned" in issue_actions
    assert all(action.startswith("issue.") for action in issue_actions)

    assert ev.matching_event_types("task.claim??") == ["task.claimed"]
    assert ev.matching_event_types("task.*") == [
        entry.action for entry in ev.EVENT_TYPES if entry.action.startswith("task.")
    ]
    assert ev.matching_event_types("nope.*") == []
    assert ev.matching_event_types("") == []
    assert ev.matching_event_types("issue.created") == []


def test_glob_semantics_match_subscriptions():
    """trigger glob 与订阅 event_types 同源：* 任意串、? 单字符、大小写不敏感。"""
    patterns = ["issue.*", "issue.transitioned", "task.claim?", "task.claimed", "*", "issue.ASSIGNED"]
    actions = ["issue.transitioned", "issue.assigned", "task.claimed", "story.created"]
    for pattern in patterns:
        matched = set(ev.matching_event_types(pattern))
        for action in actions:
            in_catalog = action in ev.EVENT_ACTIONS
            assert (action in matched) == (in_catalog and subs.pattern_matches(pattern, action))


def test_actions_matching_dedupes_and_preserves_order():
    matched = ev.actions_matching(["issue.*", "issue.transitioned", "task.claimed"])
    assert len(matched) == len(set(matched))
    assert matched[0] == "issue.transitioned"
    assert matched[-1] == "task.claimed"


def test_normalize_event_envelope_from_domain_event():
    source = flow_events.DomainEvent(
        action="issue.transitioned",
        resource_type="issue",
        resource_id="iss-1",
        actor_uid="uid-1",
        actor_agent="agent-a",
        on_behalf="owner-1",
        project_id="prj-1",
        before_rev=2,
        after_rev=3,
        fence=7,
        request_id="req-1",
        idempotency_key="idem-1",
        payload={"from": "open", "to": "in_progress", "effect": "start"},
        occurred_at_ms=1_700_000_000_000,
        id=42,
    )
    envelope = ev.normalize_event(source)
    assert envelope == {
        "event_id": 42,
        "event_type": "issue.transitioned",
        "schema_version": 1,
        "occurred_at_ms": 1_700_000_000_000,
        "project_id": "prj-1",
        "actor_uid": "uid-1",
        "actor_agent": "agent-a",
        "on_behalf": "owner-1",
        "resource_type": "issue",
        "resource_id": "iss-1",
        "before_rev": 2,
        "after_rev": 3,
        "payload": {"from": "open", "to": "in_progress", "effect": "start"},
    }
    # payload 是副本（只读语义：改信封不反写事件对象）
    envelope["payload"]["to"] = "done"
    assert source.payload["to"] == "in_progress"


def test_normalize_event_accepts_mapping_and_missing_fields():
    envelope = ev.normalize_event(
        {
            "id": 5,
            "action": "task.claimed",
            "resource_type": "task",
            "resource_id": "tk-1",
            "project_id": "prj-1",
            "actor_uid": "uid-1",
            "payload": {"claim_id": "claim-1"},
        }
    )
    assert envelope["event_id"] == 5
    assert envelope["event_type"] == "task.claimed"
    assert envelope["schema_version"] == 1
    assert envelope["actor_agent"] == ""
    assert envelope["on_behalf"] == ""
    assert envelope["before_rev"] is None
    assert envelope["after_rev"] is None

    # 未知 action 也照样成信封（是否可触发由 runner 按目录判断）
    unknown = ev.normalize_event({"id": 6, "action": "tick.tocked", "resource_type": "run"})
    assert unknown["event_type"] == "tick.tocked"
    assert unknown["payload"] == {}


def test_is_automation_actor():
    assert ev.is_automation_actor("automation:rule_aaaaaaaaaaaaaaaa")
    assert not ev.is_automation_actor("uid-1")
    assert not ev.is_automation_actor("")
    assert not ev.is_automation_actor(None)


@pytest.mark.parametrize("value", [None, 123, "", "   "])
def test_get_event_type_rejects_non_action_values(value):
    assert ev.get_event_type(value) is None
    assert not ev.is_registered(value)


def test_event_pattern_regex_parity_with_subscriptions():
    """trigger 事件模式字符集必须与订阅 event_types 逐字一致（同源校验）。"""
    assert ev_trigger_pattern() == subs._EVENT_TYPE_PATTERN.pattern


def ev_trigger_pattern() -> str:
    from shepherd.flow import automation_rules as rules

    return rules.EVENT_PATTERN_RE.pattern
