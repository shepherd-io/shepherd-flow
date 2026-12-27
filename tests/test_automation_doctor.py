"""0.7.0 · #432 M4 · doctor F6 事件自动化读侧体检（``automation_inventory``）。

真源：`docs/design/event-automation.md` §10（失败处理与防护）/ §11（可观测）/
§13（M4 运维与可观测）。

判据：写侧校验拦不住的「写进去之后才坏的东西」与运行面不可见故障必须被点名 ——
规则 JSON 损坏 / 未知 action / 无效 trigger / 0.6 引用悬空 / 自动停用 / 限流 /
游标落后 / 最近 tick 过旧 / 租约过期残留 / ``deployment.automation`` 配置写错。

用例：
  · 刚迁移完的库 ⇒ ``ok``；未建自动化表的库 / 不存在的路径 ⇒ ``absent``；
  · 规则 JSON 损坏 / 未知动作 / 无效 trigger ⇒ ``warn`` 且点名 rule id；
  · 状态 / 角色 / 版本 / 成员 / 自定义字段引用悬空 ⇒ ``warn``（自定义字段按全局
    ``field_defs`` + 本项目选择 + 实体类型查：未选 / 归档 / applies_to 错配 / 未启用 ⇒
    点名 ``dangling custom field <key>``；缺 ``field_defs`` 表 ⇒ fail-closed）；
  · 自动停用规则、限流 run、游标落后、tick 过旧、租约过期 ⇒ ``warn``；tick 过旧阈值 =
    ``max(60s, 2 × poll_interval)``（大间隔合法配置不误报，真过旧照样点名）；
  · 读侧查询失败（runs / runner state / runner lease / domain events 表损坏）⇒ 点名
    ``runs:`` / ``runner state:`` / ``runner lease:`` / ``events:``，不吞成「无数据」；
  · 返回值带 ``checked_at_ms``（= 判据所用的 ``now``）；
  · 缺表（只建了一部分）⇒ ``warn`` + missing table；
  · ``deployment.automation`` 写错（mode / poll_interval / batch_size / 未知键 / 非布尔）
    ⇒ ``warn``；standalone 模式没人持租约 ⇒ ``warn``；
  · 体检只读：不改库、不建 -wal/-shm。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import _flow_foundation_db as fx

from shepherd.flow.automation_doctor import (
    automation_config_view,
    automation_inventory,
    tick_stale_ms,
)

NOW_MS = 1_800_000_000_000


def _write(path, sql: str, params: tuple = ()) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _flow_db(tmp_path: Path) -> Path:
    path = tmp_path / "flow.db"
    conn = fx.make_db(path)
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.commit()
    conn.close()
    return path


def _insert_rule(
    path: Path,
    *,
    rule_id: str = "rule_aaaaaaaaaaaaaaaa",
    project_id: str = "prj-a",
    enabled: int = 1,
    trigger: object = None,
    condition: object = None,
    actions: object = None,
    trigger_raw: str | None = None,
    condition_raw: str | None = None,
    actions_raw: str | None = None,
    disabled_reason: str = "",
    failures: int = 0,
) -> None:
    trig = trigger_raw if trigger_raw is not None else json.dumps(
        trigger if trigger is not None else {"events": ["story.created"]}
    )
    cond = condition_raw if condition_raw is not None else json.dumps(
        condition if condition is not None else {}
    )
    acts = actions_raw if actions_raw is not None else json.dumps(
        actions if actions is not None else [{"type": "assign", "assignee_uid": "dev-1"}]
    )
    _write(
        path,
        "INSERT INTO automation_rules"
        " (id, project_id, name, description, enabled, rule_revision, trigger_json,"
        "  condition_json, actions_json, start_after_event_id, disabled_reason,"
        "  consecutive_failures, created_by, created_at_ms, updated_by, updated_at_ms)"
        " VALUES (?, ?, 'r', '', ?, 1, ?, ?, ?, 0, ?, ?, 'owner', 1, 'owner', 1)",
        (rule_id, project_id, enabled, trig, cond, acts, disabled_reason, failures),
    )


def _setup_base(path: Path) -> None:
    """项目 + owner/developer 成员（规则引用检查的底子）。"""
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "INSERT OR IGNORE INTO projects (id, name, description, created_by,"
            " project_key, task_required, auto_resolve_on_last_task)"
            " VALUES ('prj-a', 'name-prj-a', '', 'tester', 'PRJ', 0, 0)"
        )
        conn.execute(
            "INSERT INTO project_members (project_id, uid, role, granted_by,"
            " granted_at_ms, revoked_at_ms, revoked_by)"
            " VALUES ('prj-a', 'owner-1', 'owner', 'admin', 1, NULL, ''),"
            "        ('prj-a', 'dev-1', 'developer', 'admin', 1, NULL, '')"
        )
        conn.commit()
    finally:
        conn.close()


def _mark_runner_healthy(path: Path, *, last_event_id: int = 0, tick_ms: int = NOW_MS - 1000) -> None:
    _write(
        path,
        "INSERT OR REPLACE INTO automation_runner_state"
        " (runner_name, last_event_id, last_tick_at_ms, last_error, updated_at_ms)"
        " VALUES ('automation', ?, ?, '', ?)",
        (last_event_id, tick_ms, tick_ms),
    )


# ══════════════════════════════════════════════════════════════════════════
# 状态基线
# ══════════════════════════════════════════════════════════════════════════


def test_fresh_db_is_ok(tmp_path):
    path = _flow_db(tmp_path)
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "ok", report
    assert report["problems"] == []
    assert report["counts"]["rules"] == 0


def test_missing_db_is_absent(tmp_path):
    report = automation_inventory(str(tmp_path / "nope.db"), now_ms=NOW_MS)
    assert report["state"] == "absent"
    assert report["problems"] == []


def test_db_without_automation_tables_is_absent(tmp_path):
    path = tmp_path / "empty.db"
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE projects (id TEXT PRIMARY KEY)")
    conn.commit()
    conn.close()
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "absent"


def test_missing_automation_table_is_warn(tmp_path):
    path = _flow_db(tmp_path)
    _write(path, "DROP TABLE automation_runs")
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "warn", report
    assert any("missing table automation_runs" in p for p in report["problems"]), report
    assert report["counts"]["missing_tables"] == 1


def test_inventory_is_read_only(tmp_path):
    path = _flow_db(tmp_path)
    before = sorted(p.name for p in tmp_path.iterdir())
    automation_inventory(str(path), now_ms=NOW_MS)
    after = sorted(p.name for p in tmp_path.iterdir())
    assert before == after


def test_valid_enabled_rule_with_healthy_runner_is_ok(tmp_path):
    path = _flow_db(tmp_path)
    _setup_base(path)
    _insert_rule(path, trigger={"events": ["story.created"]}, actions=[{"type": "assign", "assignee_uid": "dev-1"}])
    _mark_runner_healthy(path)
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "ok", report
    assert report["counts"]["rules"] == 1
    assert report["counts"]["enabled_rules"] == 1


# ══════════════════════════════════════════════════════════════════════════
# 规则级：JSON 损坏 / 未知动作 / 无效 trigger / 悬空引用
# ══════════════════════════════════════════════════════════════════════════


def test_corrupt_rule_json_is_warn(tmp_path):
    path = _flow_db(tmp_path)
    _setup_base(path)
    _insert_rule(path, trigger_raw="{not-json")
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "warn", report
    assert any("corrupt trigger_json" in p for p in report["problems"]), report
    assert report["counts"]["rules_invalid"] == 1


def test_unknown_action_is_warn(tmp_path):
    path = _flow_db(tmp_path)
    _setup_base(path)
    _insert_rule(path, actions=[{"type": "run_shell", "cmd": "rm -rf /"}])
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "warn", report
    assert any("unknown_action" in p for p in report["problems"]), report


def test_invalid_trigger_is_warn(tmp_path):
    path = _flow_db(tmp_path)
    _setup_base(path)
    _insert_rule(path, trigger={"events": ["no.such.event"]})
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "warn", report
    assert any("invalid trigger (trigger_event_unknown)" in p for p in report["problems"]), report


def test_invalid_condition_is_warn(tmp_path):
    path = _flow_db(tmp_path)
    _setup_base(path)
    _insert_rule(
        path,
        condition={"all": [{"path": "issue.status", "op": "regex", "value": ".*"}]},
    )
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "warn", report
    assert any("invalid condition" in p for p in report["problems"]), report


def test_dangling_references_are_warn(tmp_path):
    path = _flow_db(tmp_path)
    _setup_base(path)
    _insert_rule(
        path,
        condition={
            "all": [
                {"path": "issue.status", "op": "eq", "value": "ghost_status"},
                {"path": "issue.roles.ghost_role", "op": "exists", "value": True},
            ]
        },
        actions=[
            {"type": "transition", "to_status": "ghost_status", "reason": "auto"},
            {"type": "set_target_version", "version_id": "v-ghost"},
            {"type": "notify", "recipient_uids": ["ghost-user"], "title": "t", "message": "m"},
        ],
    )
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "warn", report
    joined = "\n".join(report["problems"])
    assert "dangling status 'ghost_status'" in joined, joined
    assert "dangling role 'ghost_role'" in joined, joined
    assert "dangling version 'v-ghost'" in joined, joined
    assert "member 'ghost-user' is not an active project member" in joined, joined


FIELD_DEF_INSERT = (
    "INSERT INTO field_defs (field_id, key, label, value_type, applies_to, archived_at_ms)"
    " VALUES (?, ?, ?, 'string', ?, ?)"
)


def _add_field_def(
    path: Path,
    key: str,
    *,
    field_id: str = "",
    applies_to: str = "issue",
    archived_at_ms: int | None = None,
    selected: bool = True,
    project_id: str = "prj-a",
) -> str:
    """写一条**全局**字段定义（0.7.1 · #260 M4 起 doctor 读 ``field_defs`` + 项目选择）。

    默认在 ``prj-a`` 已选择；``selected=False`` 用来造「项目未选 / 选择收窄」。
    """
    fid = field_id or f"fd-{key}"
    _write(path, FIELD_DEF_INSERT, (fid, key, key.title(), applies_to, archived_at_ms))
    if selected:
        _write(
            path,
            "INSERT OR IGNORE INTO project_field_selections (project_id, selection_mode, revision)"
            " VALUES (?, 'selected', 1)",
            (project_id,),
        )
        _write(
            path,
            "INSERT OR IGNORE INTO project_field_selection_items"
            " (project_id, field_id, selected_by, selected_at_ms)"
            " VALUES (?, ?, 'uid-owner', 1)",
            (project_id, fid),
        )
    return fid


SIZE_CONDITION = {"all": [{"path": "issue.custom_fields.size", "op": "eq", "value": "L"}]}


def test_enabled_custom_field_reference_is_ok(tmp_path):
    """条件引用**已启用**的自定义字段 ⇒ 不算悬空。"""
    path = _flow_db(tmp_path)
    _setup_base(path)
    _add_field_def(path, "size")
    _insert_rule(path, condition=SIZE_CONDITION)
    _mark_runner_healthy(path)
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "ok", report
    assert not any("custom field" in p for p in report["problems"]), report


def test_deleted_custom_field_reference_is_dangling_warn(tmp_path):
    """字段定义被删（停用）后 ⇒ warn，且 problem 命中该规则 + 字段 key。"""
    path = _flow_db(tmp_path)
    _setup_base(path)
    _add_field_def(path, "size")
    _insert_rule(path, condition=SIZE_CONDITION)
    _mark_runner_healthy(path)
    _write(path, "DELETE FROM field_defs WHERE key = ?", ("size",))
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "warn", report
    joined = "\n".join(report["problems"])
    assert "rule rule_aaaaaaaaaaaaaaaa: dangling custom field 'size'" in joined, joined
    assert "not enabled in this project" in joined, joined


def test_missing_field_defs_table_points_at_dangling_custom_field(tmp_path):
    """缺 ``field_defs`` 表 ⇒ fail-closed（照样点名，不静默放过）。"""
    path = _flow_db(tmp_path)
    _setup_base(path)
    _insert_rule(path, condition=SIZE_CONDITION)
    _mark_runner_healthy(path)
    _write(path, "DROP TABLE field_defs")
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "warn", report
    assert any("dangling custom field 'size'" in p for p in report["problems"]), report


def test_unselected_custom_field_reference_is_named(tmp_path):
    """字段全局未归档但**本项目没选**（选择收窄）⇒ 点名 ``not selected``（不自动改规则）。"""
    path = _flow_db(tmp_path)
    _setup_base(path)
    _add_field_def(path, "size")
    _insert_rule(path, condition=SIZE_CONDITION)
    _mark_runner_healthy(path)
    _write(
        path,
        "DELETE FROM project_field_selection_items WHERE project_id = ? AND field_id = ?",
        ("prj-a", "fd-size"),
    )
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "warn", report
    joined = "\n".join(report["problems"])
    assert "rule rule_aaaaaaaaaaaaaaaa: dangling custom field 'size'" in joined, joined
    assert "not selected in this project (issue)" in joined, joined


def test_archived_custom_field_reference_is_named(tmp_path):
    """全局字段归档（未硬删，选择题删了）⇒ 点名 ``field archived``。"""
    path = _flow_db(tmp_path)
    _setup_base(path)
    _add_field_def(path, "size", archived_at_ms=123)
    _insert_rule(path, condition=SIZE_CONDITION)
    _mark_runner_healthy(path)
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "warn", report
    joined = "\n".join(report["problems"])
    assert "dangling custom field 'size'" in joined, joined
    assert "field archived" in joined, joined


def test_applies_to_mismatched_prefix_is_named(tmp_path):
    """``issue.custom_fields.*`` 引用了 task-only 字段 ⇒ applies_to 错配点名。"""
    path = _flow_db(tmp_path)
    _setup_base(path)
    _add_field_def(path, "size", applies_to="task")
    _insert_rule(path, condition=SIZE_CONDITION)
    _mark_runner_healthy(path)
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "warn", report
    joined = "\n".join(report["problems"])
    assert "dangling custom field 'size'" in joined, joined
    assert "applies_to does not cover issue" in joined, joined


def test_task_prefix_condition_uses_task_entity(tmp_path):
    """``task.custom_fields.<key>`` 只接受 applies_to 含 task 且已选的字段。"""
    path = _flow_db(tmp_path)
    _setup_base(path)
    _add_field_def(path, "estimate", applies_to="both")
    _insert_rule(
        path,
        condition={"all": [{"path": "task.custom_fields.estimate", "op": "exists", "value": True}]},
    )
    _mark_runner_healthy(path)
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "ok", report


def test_set_custom_field_action_reference_uses_trigger_landing(tmp_path):
    """M4b：动作 ``set_custom_field.field_key`` 的落点由触发事件资源类型推导（doctor F6）。

    ``task.appended`` 触发 + issue-only 字段 ⇒ 落点为 task ⇒ ``applies_to`` 错配点名；
    同一字段换 Issue 侧触发 ⇒ 不点名。归档 / 未选同样走 F6 点名（M4a 的同一判据）。
    """
    path = _flow_db(tmp_path)
    _setup_base(path)
    _add_field_def(path, "size", applies_to="issue")
    action = [{"type": "set_custom_field", "field_key": "size", "value": "L"}]
    _insert_rule(path, trigger={"events": ["task.appended"]}, actions=action)
    _mark_runner_healthy(path)
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "warn", report
    joined = "\n".join(report["problems"])
    assert "dangling custom field 'size' [action (set_custom_field)]" in joined, joined
    assert "applies_to does not cover task" in joined, joined

    # 换 Issue 侧触发（落点 issue）⇒ 同一字段可用，不点名
    sub = tmp_path / "issue-side"
    sub.mkdir()
    path2 = _flow_db(sub)
    _setup_base(path2)
    _add_field_def(path2, "size", applies_to="issue")
    _insert_rule(path2, trigger={"events": ["story.created"]}, actions=action)
    _mark_runner_healthy(path2)
    ok = automation_inventory(str(path2), now_ms=NOW_MS)
    assert ok["state"] == "ok", ok
    assert not any("custom field" in p for p in ok["problems"]), ok


def test_report_exposes_checked_at_ms(tmp_path):
    """文档 §13 的返回契约里有 ``checked_at_ms``（= 判据所用的 now）。"""
    path = _flow_db(tmp_path)
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["checked_at_ms"] == NOW_MS
    # absent / 早退路径同样带上（调用方统一读同一时钟）
    absent = automation_inventory(str(tmp_path / "nope.db"), now_ms=NOW_MS + 5)
    assert absent["checked_at_ms"] == NOW_MS + 5


def test_member_below_developer_is_warn(tmp_path):
    path = _flow_db(tmp_path)
    _setup_base(path)
    _write(
        path,
        "INSERT INTO project_members (project_id, uid, role, granted_by,"
        " granted_at_ms, revoked_at_ms, revoked_by)"
        " VALUES ('prj-a', 'rep-1', 'reporter', 'admin', 1, NULL, '')",
    )
    _insert_rule(path, actions=[{"type": "assign", "assignee_uid": "rep-1"}])
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "warn", report
    assert any("below developer" in p for p in report["problems"]), report


def test_auto_disabled_rule_is_warn(tmp_path):
    path = _flow_db(tmp_path)
    _setup_base(path)
    _insert_rule(
        path,
        enabled=0,
        disabled_reason="too_many_failures",
        failures=5,
    )
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "warn", report
    assert any("auto-disabled after 5 consecutive failures" in p for p in report["problems"]), report
    assert report["counts"]["auto_disabled_rules"] == 1


# ══════════════════════════════════════════════════════════════════════════
# 运行面：限流 / 游标落后 / tick 过旧 / 租约过期
# ══════════════════════════════════════════════════════════════════════════


def test_rate_limited_runs_are_warn(tmp_path):
    path = _flow_db(tmp_path)
    _setup_base(path)
    _insert_rule(path)
    _mark_runner_healthy(path)
    _write(
        path,
        "INSERT INTO automation_runs"
        " (id, project_id, rule_id, rule_revision, rule_name, event_id, event_action,"
        "  trigger_actor_uid, resource_type, resource_id, issue_id, status, actions_json,"
        "  error_code, error_message, started_at_ms, finished_at_ms, duration_ms)"
        " VALUES ('run_0000000000000001', 'prj-a', 'rule_aaaaaaaaaaaaaaaa', 1, 'r', 1,"
        "         'story.created', 'dev-1', 'issue', 'i1', 'i1', 'failed', '[]',"
        "         'automation_rate_limited', 'rate limited', ?, ?, 0)",
        (NOW_MS - 1000, NOW_MS - 1000),
    )
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "warn", report
    assert any("rate limited: 1 run(s)" in p for p in report["problems"]), report
    assert report["counts"]["rate_limited_recent"] == 1


def test_cursor_lag_and_stale_tick_are_warn(tmp_path):
    path = _flow_db(tmp_path)
    _setup_base(path)
    _insert_rule(path)
    _write(
        path,
        "INSERT INTO domain_events (occurred_at_ms, actor_uid, action, resource_type,"
        " resource_id, project_id, payload_json)"
        " VALUES (1, 'dev-1', 'story.created', 'story', 'i1', 'prj-a', '{}')",
    )
    _mark_runner_healthy(path, last_event_id=0, tick_ms=NOW_MS - 120_000)
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "warn", report
    joined = "\n".join(report["problems"])
    assert "runner cursor lag: 1 event(s) behind" in joined, joined
    assert "no runner is ticking" in joined, joined
    assert report["counts"]["cursor_lag"] == 1


def test_runner_never_initialized_is_warn(tmp_path):
    path = _flow_db(tmp_path)
    _setup_base(path)
    _insert_rule(path)
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "warn", report
    assert any("runner cursor not initialized" in p for p in report["problems"]), report


def test_expired_lease_is_warn(tmp_path):
    path = _flow_db(tmp_path)
    _setup_base(path)
    _insert_rule(path, enabled=0)
    _write(
        path,
        "INSERT INTO automation_runner_lease"
        " (lease_name, owner, expires_at_ms, acquired_at_ms, renewed_at_ms)"
        " VALUES ('automation', 'host:1:abcd', ?, ?, ?)",
        (NOW_MS - 5_000, NOW_MS - 35_000, NOW_MS - 35_000),
    )
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "warn", report
    assert any("runner lease expired" in p for p in report["problems"]), report
    assert report["lease"]["expired"] is True
    assert report["lease"]["held"] is False


def test_active_lease_is_not_a_problem(tmp_path):
    path = _flow_db(tmp_path)
    _setup_base(path)
    _insert_rule(path)
    _mark_runner_healthy(path)
    _write(
        path,
        "INSERT INTO automation_runner_lease"
        " (lease_name, owner, expires_at_ms, acquired_at_ms, renewed_at_ms)"
        " VALUES ('automation', 'host:1:abcd', ?, ?, ?)",
        (NOW_MS + 20_000, NOW_MS - 10_000, NOW_MS - 10_000),
    )
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "ok", report
    assert report["lease"]["held"] is True


# ══════════════════════════════════════════════════════════════════════════
# 配置体检（deployment.automation.*）
# ══════════════════════════════════════════════════════════════════════════


def test_config_view_clean_defaults():
    view = automation_config_view({})
    assert view["present"] is False
    assert view["issues"] == []


def test_config_view_flags_invalid_values():
    view = automation_config_view(
        {
            "deployment": {
                "automation": {
                    "enabled": "yes",
                    "mode": "off",
                    "poll_interval": 0.1,
                    "batch_size": 0,
                    "surprise": 1,
                }
            }
        }
    )
    codes = {issue["code"] for issue in view["issues"]}
    assert {
        "invalid_enabled",
        "invalid_mode",
        "invalid_poll_interval",
        "invalid_batch_size",
        "unknown_key",
    } <= codes, view["issues"]
    assert view["mode"] == "embedded"  # 非法 mode 的生效后果：按 embedded 跑


def test_config_view_flags_non_object_block():
    view = automation_config_view({"deployment": {"automation": "standalone"}})
    assert [i["code"] for i in view["issues"]] == ["automation_block_not_object"]


def test_inventory_surfaces_config_issues_even_when_tables_absent(tmp_path):
    path = _flow_db(tmp_path)
    report = automation_inventory(
        str(path),
        now_ms=NOW_MS,
        config={"deployment": {"automation": {"mode": "bogus"}}},
    )
    assert report["state"] == "warn", report
    assert any("invalid_mode" in p for p in report["problems"]), report
    assert report["counts"]["config_issues"] == 1


def test_inventory_surfaces_config_issues_with_healthy_db(tmp_path):
    path = _flow_db(tmp_path)
    report = automation_inventory(
        str(path),
        now_ms=NOW_MS,
        config={"deployment": {"automation": {"poll_interval": "fast"}}},
    )
    assert report["state"] == "warn", report
    assert any("invalid_poll_interval" in p for p in report["problems"]), report


def test_standalone_mode_without_runner_is_warn(tmp_path):
    path = _flow_db(tmp_path)
    _setup_base(path)
    _insert_rule(path)
    _mark_runner_healthy(path, last_event_id=0, tick_ms=NOW_MS - 120_000)
    report = automation_inventory(
        str(path),
        now_ms=NOW_MS,
        config={"deployment": {"automation": {"enabled": True, "mode": "standalone"}}},
    )
    assert report["state"] == "warn", report
    assert any("standalone mode: no runner holds the automation lease" in p for p in report["problems"]), report


def test_standalone_mode_with_active_lease_is_ok(tmp_path):
    path = _flow_db(tmp_path)
    _setup_base(path)
    _insert_rule(path)
    _mark_runner_healthy(path)
    _write(
        path,
        "INSERT INTO automation_runner_lease"
        " (lease_name, owner, expires_at_ms, acquired_at_ms, renewed_at_ms)"
        " VALUES ('automation', 'host:1:abcd', ?, ?, ?)",
        (NOW_MS + 20_000, NOW_MS - 10_000, NOW_MS - 10_000),
    )
    report = automation_inventory(
        str(path),
        now_ms=NOW_MS,
        config={"deployment": {"automation": {"enabled": True, "mode": "standalone"}}},
    )
    assert report["state"] == "ok", report


def test_embedded_mode_does_not_require_lease(tmp_path):
    path = _flow_db(tmp_path)
    _setup_base(path)
    _insert_rule(path)
    _mark_runner_healthy(path)
    report = automation_inventory(
        str(path),
        now_ms=NOW_MS,
        config={"deployment": {"automation": {"enabled": True, "mode": "embedded"}}},
    )
    assert report["state"] == "ok", report


# ══════════════════════════════════════════════════════════════════════════
# tick 过旧阈值随 poll_interval 放宽（大间隔合法配置不误报）
# ══════════════════════════════════════════════════════════════════════════


def _poll_config(poll_interval: float) -> dict:
    return {"deployment": {"automation": {"poll_interval": poll_interval}}}


def test_tick_stale_ms_is_60s_min_and_two_poll_intervals():
    assert tick_stale_ms(2) == 60_000  # 默认 2s ⇒ 仍 60s
    assert tick_stale_ms(30) == 60_000  # 30s 边界：2×30s = 60s
    assert tick_stale_ms(31) == 62_000
    assert tick_stale_ms(120) == 240_000
    assert tick_stale_ms(None) == 60_000  # 取不到 ⇒ 回默认，不放宽成无限


def test_default_config_keeps_60s_stale_threshold(tmp_path):
    """无配置（默认 poll_interval=2）⇒ 阈值仍是 60s，120s 前的 tick 照样点名。"""
    path = _flow_db(tmp_path)
    _setup_base(path)
    _insert_rule(path)
    _mark_runner_healthy(path, last_event_id=0, tick_ms=NOW_MS - 120_000)
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "warn", report
    assert report["runner"]["tick_stale_ms"] == 60_000
    assert any(
        "no runner is ticking" in p and "(> 60s)" in p for p in report["problems"]
    ), report


def test_large_poll_interval_healthy_runner_is_ok(tmp_path):
    """``poll_interval=120`` + 上次 tick 90s 前（runner 健康）⇒ ok，不误报。"""
    path = _flow_db(tmp_path)
    _setup_base(path)
    _insert_rule(path)
    _mark_runner_healthy(path, last_event_id=0, tick_ms=NOW_MS - 90_000)
    report = automation_inventory(str(path), now_ms=NOW_MS, config=_poll_config(120))
    assert report["state"] == "ok", report
    assert report["runner"]["tick_stale_ms"] == 240_000
    assert not any("no runner is ticking" in p for p in report["problems"]), report


def test_large_poll_interval_really_stale_runner_is_warn(tmp_path):
    """``poll_interval=120`` + 上次 tick 300s 前（> 2×120s）⇒ 照样 warn。"""
    path = _flow_db(tmp_path)
    _setup_base(path)
    _insert_rule(path)
    _mark_runner_healthy(path, last_event_id=0, tick_ms=NOW_MS - 300_000)
    report = automation_inventory(str(path), now_ms=NOW_MS, config=_poll_config(120))
    assert report["state"] == "warn", report
    assert any(
        "no runner is ticking" in p and "(> 240s)" in p for p in report["problems"]
    ), report


def test_large_poll_interval_standalone_uses_same_stale_threshold(tmp_path):
    """standalone 的「没人消费」判据用同一阈值：90s 前的 tick 不算没人消费。"""
    path = _flow_db(tmp_path)
    _setup_base(path)
    _insert_rule(path)
    _mark_runner_healthy(path, last_event_id=0, tick_ms=NOW_MS - 90_000)
    report = automation_inventory(
        str(path),
        now_ms=NOW_MS,
        config={"deployment": {"automation": {"mode": "standalone", "poll_interval": 120}}},
    )
    assert report["state"] == "ok", report
    assert not any("standalone mode: no runner holds" in p for p in report["problems"]), report


# ══════════════════════════════════════════════════════════════════════════
# 读侧错误不得静默（吞成「无数据」⇒ doctor 假 ok）
# ══════════════════════════════════════════════════════════════════════════


def _break_table(path: Path, table: str, keep_column: str) -> None:
    """把表换成缺列的同名表 ⇒ 读侧查询必然抛 ``sqlite3.OperationalError``。

    不动表结构语义（不改表名、不加列），只让既有查询列解析不到；自动化盘点对
    这几张表只读，所以这是最接近「表损坏 / 查询失败」的注入方式。
    """
    _write(path, f"DROP TABLE {table}")
    _write(path, f"CREATE TABLE {table} ({keep_column} TEXT)")


def test_runs_read_error_is_not_silent(tmp_path):
    path = _flow_db(tmp_path)
    _setup_base(path)
    _break_table(path, "automation_runs", "id")
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "warn", report
    assert any(p.startswith("runs: ") for p in report["problems"]), report
    assert report["counts"]["rate_limited_recent"] == 0  # 读失败不改返回结构


def test_runner_state_read_error_is_not_silent(tmp_path):
    path = _flow_db(tmp_path)
    _setup_base(path)
    _insert_rule(path)
    _break_table(path, "automation_runner_state", "runner_name")
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "warn", report
    assert any(p.startswith("runner state: ") for p in report["problems"]), report


def test_runner_lease_read_error_is_not_silent(tmp_path):
    """embedded 下没有启用规则时，lease 读失败也照样点名（不被吞成空闲）。"""
    path = _flow_db(tmp_path)
    _setup_base(path)
    _insert_rule(path, enabled=0)
    _mark_runner_healthy(path)
    _break_table(path, "automation_runner_lease", "lease_name")
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "warn", report
    assert any(p.startswith("runner lease: ") for p in report["problems"]), report
    assert report["lease"]["held"] is False


def test_events_read_error_is_not_silent(tmp_path):
    path = _flow_db(tmp_path)
    _setup_base(path)
    _insert_rule(path)
    _mark_runner_healthy(path)
    _break_table(path, "domain_events", "nope")
    report = automation_inventory(str(path), now_ms=NOW_MS)
    assert report["state"] == "warn", report
    assert any(p.startswith("events: ") for p in report["problems"]), report


# ══════════════════════════════════════════════════════════════════════════
# E2E：真跑 install.sh doctor（F6 事件自动化）
# ══════════════════════════════════════════════════════════════════════════

from test_install_doctor import (  # noqa: E402  (E2E helpers live in the doctor test module)
    REPO_ROOT,
    _checkout_with_venv,
    _healthy_world,
    _line,
    _out,
    _run_doctor,
)

LABEL = "F6 事件自动化"


def _make_flow_db(path):
    import os
    import subprocess
    import sys

    path.parent.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "SHEPHERD_FLOW_DB_PATH": str(path),
        "PYTHONPATH": str(REPO_ROOT / "src"),
    }
    proc = subprocess.run(
        [sys.executable, "-c", "from shepherd.flow.db import ensure_schema; ensure_schema()"],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    assert path.exists()


def _pin_checkout_src(checkout) -> None:
    """让临时检出的 venv 解释器 import 到**本检出**的 ``src``（同 F5 用例）。"""
    import sysconfig

    site = next((checkout / ".venv" / "lib").glob("python*/site-packages"))
    site.unlink()
    site.mkdir()
    purelib = Path(sysconfig.get_paths()["purelib"])
    for entry in purelib.iterdir():
        if entry.name.endswith(".pth"):
            continue
        (site / entry.name).symlink_to(entry)
    (site / "0_local_src.pth").write_text(str(REPO_ROOT / "src") + "\n", encoding="utf-8")


def _world(tmp_path):
    root = tmp_path / "w"
    checkout = _checkout_with_venv(root)
    _pin_checkout_src(checkout)
    home, _shepherd_home, unit_dir = _healthy_world(root)
    return root, checkout, home, unit_dir


def _doctor(root, checkout, home, unit_dir):
    proc, _home = _run_doctor(
        root,
        "--profile",
        "demo",
        "--dir",
        checkout,
        "--unit-dir",
        unit_dir,
        home=home,
    )
    return proc


def test_doctor_f6_ok_on_fresh_flow_db(tmp_path):
    root, checkout, home, unit_dir = _world(tmp_path)
    _make_flow_db(home / ".shepherd" / "data" / "flow.db")

    proc = _doctor(root, checkout, home, unit_dir)
    line = _line(proc, LABEL)
    assert line.startswith("[OK]"), line
    assert "全部正常" in line, line
    assert proc.returncode == 0, _out(proc)


def test_doctor_f6_warns_on_broken_rule(tmp_path):
    root, checkout, home, unit_dir = _world(tmp_path)
    db = home / ".shepherd" / "data" / "flow.db"
    _make_flow_db(db)
    _write(
        db,
        "INSERT INTO automation_rules (id, project_id, name, trigger_json,"
        " condition_json, actions_json) VALUES ('rule_bbbbbbbbbbbbbbbb', 'prj-x',"
        " '坏规则', '{not-json', '{}', '[]')",
    )

    proc = _doctor(root, checkout, home, unit_dir)
    line = _line(proc, LABEL)
    assert line.startswith("[WARN]"), line
    assert "automation_invalid" in line, line
    assert "corrupt trigger_json" in line, line
    assert proc.returncode == 0, _out(proc)  # WARN 不挡主通道（退出码仍 0）
