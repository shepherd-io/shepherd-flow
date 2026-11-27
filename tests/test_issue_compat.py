"""Issue 改名后的兼容层：工具别名 + 事件 resource_type 双读。"""

from __future__ import annotations

import _flow_foundation_db as fx

from shepherd.core.loop import _build_registry
from shepherd.flow import events
from shepherd.tools import tool_policy as TP


def test_issue_tool_alias_uses_story_policy():
    """issue / issue_flow 与旧名共享同一份动作策略。"""
    assert TP.decide("issue", params={"action": "list"}) == TP.ALLOW
    assert TP.decide("issue", params={"action": "owner", "owner_action": "view"}) == TP.ALLOW
    assert TP.decide(
        "issue", params={"action": "owner", "owner_action": "transfer"}, summary_turn=True
    ) == TP.DENY
    assert TP.tool_category("issue_flow") == TP.CLASS_DISPATCH
    assert TP.declared_risk("issue", params={"action": "view"}) == TP.RISK_READ_ONLY


def test_registry_registers_issue_aliases_with_same_handler():
    """新名字可见、旧名字仍可执行；两者指向同一个 handler。"""
    registry = _build_registry()
    names = {tool["name"] for tool in registry.get_schemas()}
    assert {"issue", "issue_flow", "issue_approval", "issue_delete", "issue_archive"} <= names
    assert {"story", "story_flow", "story_approval", "story_delete", "story_archive"} <= names
    assert registry._tools["issue"]["handler"] is registry._tools["story"]["handler"]
    assert registry._tools["issue_flow"]["handler"] is registry._tools["story_flow"]["handler"]
    # 整场会话里被 import 的其它工具（如 remember）也会进声明表，
    # 是否注册由各自主人负责；这里只校验 issue/story 这一族没有漂移。
    problems = TP.validate(registry.tool_defs())
    assert not [p for p in problems if p.startswith(("issue", "story"))], problems


def test_issue_and_legacy_story_resource_types_read_each_other(tmp_path):
    """新账本写 issue，旧账本写 story；两种过滤都能读到两代事件。"""
    conn = fx.make_db(tmp_path / "flow-events-compat.db")
    try:
        events.append(
            events.DomainEvent(
                action="story.created", resource_type="issue", resource_id="issue-1"
            ),
            conn=conn,
        )
        events.append(
            events.DomainEvent(
                action="story.created", resource_type="story", resource_id="story-1"
            ),
            conn=conn,
        )
        by_story = events.list_after(0, resource_type="story", conn=conn)
        by_issue = events.list_after(0, resource_type="issue", conn=conn)
        assert {event.resource_id for event in by_story} == {"issue-1", "story-1"}
        assert {event.resource_id for event in by_issue} == {"issue-1", "story-1"}
        by_task = events.list_after(0, resource_type="task", conn=conn)
        assert by_task == []
    finally:
        conn.close()
