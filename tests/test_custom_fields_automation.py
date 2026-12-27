"""0.7.1 · #260 M4a —— 自定义字段 × 事件自动化（事件目录 / 运行期投影 / 保存期校验）。

真源：``docs/design/custom-fields.md``（§8.2 / §8.3 / §8.6 / §9.6）与
``docs/design/event-automation.md``（0.7.1 自定义字段标注 + §4.1 / §4.3 / §5.2）。

判据：
  1. 值事件 ``issue.custom_field_changed`` / ``task.custom_field_changed`` 已登记，
     payload 形状含 ``field_id`` / ``field_key`` / ``value_type`` / ``old_value`` /
     ``new_value`` / ``value_revision`` / ``cleared`` / ``source`` / ``request_id``；
  2. 定义 / 选择事件（``field.def_created`` / ``field.def_updated`` /
     ``field.def_archived`` / ``field.project_selection_changed``）**不是**规则触发器；
  3. 值事件能真的触发规则：条件走 ``issue.custom_fields.<key>`` /
     ``task.custom_fields.<key>``（运行期投影自 ``field_values``）；
  4. 投影口径：只投项目已选 + ``applies_to`` 覆盖该实体 + 未归档 + 非
     ``visibility=managers``；别的实体类型的字段不出现；读失败 fail-closed（缺失 ⇒ false）；
  5. 保存期：前缀 / 实体错配 / 未选 / 已归档字段 ⇒ 拒绝；字面量按 ``value_type``
     与字段约束校验（enum 停用选项 / ``max_length`` / 整数字段的字符串）；
  6. 运行期不做字面量复验（字段后来收紧，老规则照样评估）。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from typing import Any

import pytest

from shepherd.flow import automation_actions as actions_mod
from shepherd.flow import automation_condition as cond_mod
from shepherd.flow import automation_context as ctx_mod
from shepherd.flow import automation_errors as errors_mod
from shepherd.flow import automation_events as events_mod
from shepherd.flow import automation_principal as principal_mod
from shepherd.flow import automation_runner as runner_mod
from shepherd.flow import commands, subjects
from tests import _flow_foundation_db as fx

PRJ = "prj-cfa"
PRJ2 = "prj-cfb"
OWNER = "human-owner"
DEV = "dev-1"


@dataclass
class World:
    conn: sqlite3.Connection
    path: str


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    path = tmp_path / "flow.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    fx.add_project(conn, PRJ2)
    fx.add_account(conn, OWNER, kind="human")
    fx.add_account(conn, DEV, owner_uid=OWNER)
    fx.bind_agent(DEV, OWNER)
    fx.add_member(conn, OWNER, "owner", project_id=PRJ)
    fx.add_member(conn, DEV, "developer", project_id=PRJ)
    fx.add_member(conn, OWNER, "owner", project_id=PRJ2)
    try:
        yield World(conn=conn, path=str(path))
    finally:
        conn.close()


# ── 夹具小工具 ───────────────────────────────────────────────────────────────


def _owner() -> subjects.Credential:
    return subjects.Credential(uid=OWNER, key_label="k", verified=True)


def _dev() -> subjects.Credential:
    return subjects.Credential(
        uid=DEV, key_label="k2", verified=True, owner_uid=OWNER, authz_revision=1
    )


def _field(
    world: World,
    key: str,
    *,
    value_type: str = "string",
    applies_to: str = "issue",
    visibility: str = "project",
    enum_options: Any = None,
    validation_json: Any = None,
    select: bool = True,
    project_id: str = PRJ,
) -> dict[str, Any]:
    res = commands.create_custom_field(
        _owner(),
        key=key,
        label=key,
        value_type=value_type,
        applies_to=applies_to,
        visibility=visibility,
        enum_options=enum_options,
        validation_json=validation_json,
        reason="测试建字段",
        expected_revision=0,
        idempotency_key=f"k-{uuid.uuid4().hex}",
    )
    assert res.ok, res.data
    if select:
        _select(world, [key], project_id=project_id)
    return res.data["field"]


def _select(world: World, keys: list[str], *, project_id: str = PRJ, merge: bool = True) -> None:
    if merge:
        rows = world.conn.execute(
            "SELECT d.key AS key FROM project_field_selection_items i"
            " JOIN field_defs d ON d.field_id = i.field_id WHERE i.project_id = ?",
            (project_id,),
        ).fetchall()
        keys = sorted({str(r["key"]) for r in rows} | set(keys))
    row = world.conn.execute(
        "SELECT revision FROM project_field_selections WHERE project_id = ?", (project_id,)
    ).fetchone()
    rev = int(row["revision"]) if row is not None else 0
    res = commands.set_project_field_selection(
        _owner(),
        project_id=project_id,
        mode="selected",
        field_keys=list(keys),
        reason="测试选择",
        expected_revision=0 if row is None else rev,
        idempotency_key=f"k-{uuid.uuid4().hex}",
    )
    assert res.ok, res.data


def _issue(world: World, title: str = "需求") -> str:
    res = commands.create_issue(_dev(), project_id=PRJ, title=title, content="c")
    assert res.ok, res.data
    return res.data["story_id"]


def _task(world: World, issue_id: str) -> str:
    res = commands.append_task(_owner(), issue_id=issue_id, title="子任务")
    assert res.ok, res.data
    data = res.data
    tid = ""
    if isinstance(data.get("task"), dict):
        tid = str(data["task"].get("id") or "")
    tid = tid or str(data.get("task_id") or "")
    if not tid:
        row = world.conn.execute(
            "SELECT id FROM tasks WHERE issue_id = ? ORDER BY rowid DESC LIMIT 1", (issue_id,)
        ).fetchone()
        tid = str(row["id"])
    return tid


def _rule(
    world: World,
    *,
    events: list[str],
    condition: dict[str, Any] | None = None,
    actions: list[dict[str, Any]] | None = None,
    start_after: int = 0,
):
    res = commands.create_automation_rule(
        _owner(),
        project_id=PRJ,
        payload={
            "name": "字段规则",
            "description": "",
            "enabled": True,
            "trigger": {"events": list(events)},
            "condition": condition or {},
            "actions": actions or [{"type": "assign", "assignee_uid": DEV}],
        },
        expected_revision=0,
        idempotency_key=f"k-{uuid.uuid4().hex}",
    )
    if res.ok:
        world.conn.execute(
            "UPDATE automation_rules SET start_after_event_id = ? WHERE id = ?",
            (int(start_after), res.data["rule"]["id"]),
        )
        world.conn.commit()
    return res


def _rule_ok(world: World, **kwargs: Any) -> str:
    res = _rule(world, **kwargs)
    assert res.ok, res.data
    return res.data["rule"]["id"]


def _set_values(
    world: World,
    entity_type: str,
    entity_id: str,
    values: dict[str, Any],
    *,
    request_id: str = "",
    cred: subjects.Credential | None = None,
):
    return commands.set_custom_field_values(
        cred if cred is not None else _dev(),
        entity_type=entity_type,
        entity_id=entity_id,
        values=values,
        request_id=request_id or f"req-{uuid.uuid4().hex}",
        idempotency_key=f"k-{uuid.uuid4().hex}",
    )


def _runner(world: World, **kwargs: Any) -> runner_mod.AutomationRunner:
    return runner_mod.AutomationRunner(db_path=world.path, **kwargs)


def _assignee(world: World, issue_id: str) -> str:
    row = world.conn.execute("SELECT assignee FROM issues WHERE id = ?", (issue_id,)).fetchone()
    return str(row["assignee"] or "")


def _succeeded_runs(world: World) -> int:
    row = world.conn.execute(
        "SELECT COUNT(*) AS n FROM automation_runs WHERE status = 'succeeded'"
    ).fetchone()
    return int(row["n"])


def _ctx_of(issue: dict[str, Any] | None, task: dict[str, Any] | None, event: dict | None = None):
    return cond_mod.ConditionContext(
        event=dict(event or {}), issue=issue, task=task, project=None
    )


# ── 1. 事件目录 ─────────────────────────────────────────────────────────────


def test_catalog_registers_both_value_events_with_payload_shape() -> None:
    for action, rtype in (
        ("issue.custom_field_changed", "issue"),
        ("task.custom_field_changed", "task"),
    ):
        spec = events_mod.get_event_type(action)
        assert spec is not None, action
        assert spec.resource_type == rtype
        names = set(events_mod.payload_field_names(action))
        assert {
            "field_id",
            "field_key",
            "value_type",
            "old_value",
            "new_value",
            "value_revision",
            "cleared",
            "source",
            "request_id",
        } <= names, names


def test_definition_and_selection_events_are_not_rule_triggers() -> None:
    """§8.2 / §9.6：定义 / 选择 / identity 事件只进审计，不当规则触发器。"""
    for action in (
        "field.def_created",
        "field.def_updated",
        "field.def_archived",
        "field.project_selection_changed",
        "identity.attribute_changed",
    ):
        assert events_mod.get_event_type(action) is None, action


def test_rule_cannot_be_saved_with_unregistered_field_event(world: World) -> None:
    res = _rule(world, events=["field.def_created"])
    assert not res.ok
    joined = str(res.data)
    assert "field.def_created" in joined or "event" in joined, joined


# ── 2. 值事件真的触发规则（含投影） ─────────────────────────────────────────


def test_issue_value_event_triggers_rule_with_projected_fields(world: World) -> None:
    _runner(world).run_once()  # 落基线
    _field(world, "size", applies_to="issue")
    issue_id = _issue(world)
    _rule_ok(
        world,
        events=["issue.custom_field_changed"],
        condition={"all": [{"path": "issue.custom_fields.size", "op": "eq", "value": "L"}]},
    )
    res = _set_values(world, "issue", issue_id, {"size": "L"})
    assert res.ok, res.data
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1, stats
    assert _assignee(world, issue_id) == DEV


def test_condition_not_met_does_not_act(world: World) -> None:
    _runner(world).run_once()
    _field(world, "size", applies_to="issue")
    issue_id = _issue(world)
    _rule_ok(
        world,
        events=["issue.custom_field_changed"],
        condition={"all": [{"path": "issue.custom_fields.size", "op": "eq", "value": "XL"}]},
    )
    res = _set_values(world, "issue", issue_id, {"size": "S"})
    assert res.ok, res.data
    _runner(world).run_once()
    assert _assignee(world, issue_id) == ""
    assert _succeeded_runs(world) == 0


def test_task_value_event_projects_task_fields(world: World) -> None:
    _runner(world).run_once()
    _field(world, "estimate", value_type="integer", applies_to="task")
    issue_id = _issue(world)
    task_id = _task(world, issue_id)
    _rule_ok(
        world,
        events=["task.custom_field_changed"],
        condition={
            "all": [{"path": "task.custom_fields.estimate", "op": "gte", "value": 3}]
        },
    )
    res = _set_values(world, "task", task_id, {"estimate": 5}, cred=_owner())
    assert res.ok, res.data
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1, stats
    assert _assignee(world, issue_id) == DEV


def test_clear_emits_value_event_and_projects_missing_field(world: World) -> None:
    """清除一个字段 ⇒ 事件 ``cleared=true``；条件 ``exists`` 立刻 false（不再命中）。"""
    _runner(world).run_once()
    _field(world, "size", applies_to="issue")
    issue_id = _issue(world)
    res = _set_values(world, "issue", issue_id, {"size": "L"})
    assert res.ok, res.data
    cleared = commands.clear_custom_field_value(
        _dev(),
        entity_type="issue",
        entity_id=issue_id,
        field_key="size",
        request_id="req-clear-1",
        idempotency_key="k-clear-1",
    )
    assert cleared.ok, cleared.data
    rows = world.conn.execute(
        "SELECT action, payload_json FROM domain_events WHERE action = ? ORDER BY id",
        ("issue.custom_field_changed",),
    ).fetchall()
    assert len(rows) >= 2, rows
    import json

    last = json.loads(rows[-1]["payload_json"])
    assert last.get("cleared") is True, last
    assert last.get("new_value") is None, last
    assert last.get("field_key") == "size", last
    proj = ctx_mod.issue_projection(world.conn, issue_id)
    assert proj is not None and "size" not in proj["custom_fields"]


def test_batch_value_events_share_request_id_and_carry_source(world: World) -> None:
    """批量 PATCH 多字段：每字段一条值事件，同一 ``request_id``、按 key 排序、带 ``source``。"""
    import json

    _field(world, "alpha", applies_to="issue")
    _field(world, "beta", applies_to="issue")
    issue_id = _issue(world)
    res = _set_values(
        world,
        "issue",
        issue_id,
        {"beta": "B", "alpha": "A"},
        request_id="req-batch-1",
        cred=_owner(),
    )
    assert res.ok, res.data
    rows = world.conn.execute(
        "SELECT payload_json FROM domain_events WHERE action = ? ORDER BY id",
        ("issue.custom_field_changed",),
    ).fetchall()
    payloads = [json.loads(row["payload_json"]) for row in rows]
    assert [p["field_key"] for p in payloads] == ["alpha", "beta"], payloads
    assert {p["request_id"] for p in payloads} == {"req-batch-1"}
    assert {p["source"] for p in payloads} == {"manual"}
    assert all(p["cleared"] is False for p in payloads)
    # 投影同时含两个字段的当前值
    proj = ctx_mod.issue_projection(world.conn, issue_id)
    assert proj is not None
    assert proj["custom_fields"] == {"alpha": "A", "beta": "B"}, proj["custom_fields"]


# ── 3. 投影口径（selection / applies_to / 可见性 / 归档 / fail-closed） ─────


def _insert_value(world: World, field_id: str, entity_type: str, entity_id: str, text: str) -> None:
    world.conn.execute(
        "INSERT OR REPLACE INTO field_values (field_id, entity_type, entity_id, value_json,"
        " value_num, value_text, source, revision, updated_by, updated_at_ms)"
        " VALUES (?, ?, ?, ?, NULL, ?, 'api', 1, 'u', 1)",
        (field_id, entity_type, entity_id, '"' + text + '"', text),
    )
    world.conn.commit()


def test_projection_selection_applies_to_visibility_archive(world: World) -> None:
    f_issue = _field(world, "issue_only", applies_to="issue")
    _field(world, "both_f", applies_to="both")
    f_task = _field(world, "task_only", applies_to="task")
    f_secret = _field(world, "secret", applies_to="issue", visibility="managers")
    f_gone = _field(world, "gone", applies_to="issue")
    _field(world, "unselected", applies_to="issue", select=False)

    issue_id = _issue(world)
    task_id = _task(world, issue_id)

    # 已选字段走真实写路径
    assert _set_values(world, "issue", issue_id, {"issue_only": "a", "both_f": "b"}).ok
    # 其余用 SQL 造脏数据（未选 / managers / 归档），证明投影层自己兜底
    _insert_value(world, f_secret["field_id"], "issue", issue_id, "s")
    _insert_value(world, f_gone["field_id"], "issue", issue_id, "g")
    world.conn.execute(
        "UPDATE field_defs SET archived_at_ms = 1 WHERE field_id = ?", (f_gone["field_id"],)
    )
    world.conn.commit()
    _insert_value(world, f_task["field_id"], "task", task_id, "t")
    _insert_value(world, _field_id(world, "both_f"), "task", task_id, "b2")

    iproj = ctx_mod.issue_projection(world.conn, issue_id)
    assert iproj is not None
    assert set(iproj["custom_fields"]) == {"issue_only", "both_f"}, iproj["custom_fields"]
    assert iproj["custom_fields"]["issue_only"] == "a"

    tproj = ctx_mod.task_projection(world.conn, task_id)
    assert tproj is not None
    assert set(tproj["custom_fields"]) == {"task_only", "both_f"}, tproj["custom_fields"]
    assert tproj["custom_fields"]["task_only"] == "t"


def test_projection_fails_closed_on_read_error(world: World) -> None:
    _field(world, "size", applies_to="issue")
    issue_id = _issue(world)
    assert _set_values(world, "issue", issue_id, {"size": "L"}).ok
    world.conn.execute("DROP TABLE project_field_selection_items")
    world.conn.commit()
    proj = ctx_mod.issue_projection(world.conn, issue_id)
    assert proj is not None
    assert proj["custom_fields"] == {}
    # 缺失路径 ⇒ 条件 false（不是异常、不是 true）
    evaluated = cond_mod.evaluate(
        {"all": [{"path": "issue.custom_fields.size", "op": "eq", "value": "L"}]},
        _ctx_of(proj, None),
    )
    assert evaluated is False


def test_runtime_prefix_mismatch_is_false(world: World) -> None:
    """运行期：``issue.custom_fields.<task-only key>`` 永远 missing ⇒ false。"""
    _field(world, "task_only", applies_to="task")
    _field(world, "issue_only", applies_to="issue")
    issue_id = _issue(world)
    task_id = _task(world, issue_id)
    _insert_value(world, _field_id(world, "task_only"), "task", task_id, "t")
    _insert_value(world, _field_id(world, "issue_only"), "issue", issue_id, "i")
    iproj = ctx_mod.issue_projection(world.conn, issue_id)
    tproj = ctx_mod.task_projection(world.conn, task_id)
    c = _ctx_of(iproj, tproj)
    assert (
        cond_mod.evaluate(
            {"all": [{"path": "issue.custom_fields.task_only", "op": "exists", "value": True}]}, c
        )
        is False
    )
    assert (
        cond_mod.evaluate(
            {"all": [{"path": "task.custom_fields.issue_only", "op": "exists", "value": True}]}, c
        )
        is False
    )
    assert (
        cond_mod.evaluate(
            {"all": [{"path": "task.custom_fields.task_only", "op": "exists", "value": True}]}, c
        )
        is True
    )


def _field_id(world: World, key: str) -> str:
    row = world.conn.execute("SELECT field_id FROM field_defs WHERE key = ?", (key,)).fetchone()
    return str(row["field_id"])


# ── 4. 保存期：引用可用性 ───────────────────────────────────────────────────


def _save(world: World, path: str, *, events: list[str] | None = None, value: Any = True):
    return _rule(
        world,
        events=events or ["issue.custom_field_changed"],
        condition={"all": [{"path": path, "op": "exists", "value": value}]},
    )


def test_save_rejects_unknown_unselected_archived_and_mismatched_field(
    world: World,
) -> None:
    _field(world, "issue_only", applies_to="issue")
    _field(world, "task_only", applies_to="task")
    _field(world, "arch", applies_to="issue")
    world.conn.execute("UPDATE field_defs SET archived_at_ms = 1 WHERE key = 'arch'")
    world.conn.commit()

    # 未知字段
    assert not _save(world, "issue.custom_fields.nope").ok
    # 已归档字段
    assert not _save(world, "issue.custom_fields.arch").ok
    # 前缀 × applies_to 错配（issue 条件引用 task-only / task 条件引用 issue-only）
    assert not _save(world, "issue.custom_fields.task_only").ok
    assert not _save(world, "task.custom_fields.issue_only").ok
    # 对照：合法引用可保存
    assert _save(world, "issue.custom_fields.issue_only").ok
    res = _rule(
        world,
        events=["task.custom_field_changed"],
        condition={"all": [{"path": "task.custom_fields.task_only", "op": "exists", "value": True}]},
    )
    assert res.ok, res.data


def test_save_rejects_field_not_selected_in_project(world: World) -> None:
    _field(world, "issue_only", applies_to="issue")
    _field(world, "other", applies_to="issue", select=False)
    assert not _save(world, "issue.custom_fields.other").ok
    # 选择收窄（把已选字段移除后再保存引用）⇒ 拒
    _select(world, ["issue_only"], merge=False)
    assert _save(world, "issue.custom_fields.issue_only").ok
    _select(world, [], merge=False)
    assert not _save(world, "issue.custom_fields.issue_only").ok


def test_save_validates_literal_by_value_type_and_constraints(world: World) -> None:
    _field(world, "size", value_type="string", validation_json={"max_length": 2})
    _field(world, "points", value_type="integer")
    env = _field(
        world,
        "env",
        value_type="enum",
        enum_options=[{"label": "生产"}, {"label": "开发"}],
    )
    import json as _json

    opts = env.get("enum_options")
    if not opts:
        row = world.conn.execute(
            "SELECT enum_json FROM field_defs WHERE key = 'env'"
        ).fetchone()
        opts = _json.loads(row["enum_json"] or "[]")
    assert len(opts) == 2, env
    # enum / multi_enum 的写入值与投影值都按 **label** 匹配（custom_fields.enum_options_by_label）
    for o in opts:
        if o["label"] == "开发":
            o["disabled"] = True
    world.conn.execute(
        "UPDATE field_defs SET enum_json = ? WHERE field_id = ?",
        (_json.dumps(opts, ensure_ascii=False), _field_id(world, "env")),
    )
    world.conn.commit()

    def cond_eq(key: str, value: Any):
        return _rule(
            world,
            events=["issue.custom_field_changed"],
            condition={"all": [{"path": f"issue.custom_fields.{key}", "op": "eq", "value": value}]},
        )

    # 字符串超长 ⇒ 拒；合规 ⇒ 过
    assert not cond_eq("size", "abc").ok
    assert cond_eq("size", "ab").ok
    # 整数字段给字符串 ⇒ 拒；给整数 ⇒ 过
    assert not cond_eq("points", "five").ok
    assert cond_eq("points", 5).ok
    # enum：停用选项 ⇒ 拒；有效选项 ⇒ 过；未知值 ⇒ 拒（按 label 匹配，不是 option id）
    assert not cond_eq("env", "开发").ok
    assert cond_eq("env", "生产").ok
    assert not cond_eq("env", "不存在").ok


def test_validate_custom_field_literal_is_callable_unit(world: World) -> None:
    """保存期字面量校验可单点调用（供 M4b 动作值复用）。"""
    _field(world, "points", value_type="integer")
    defn = world.conn.execute(
        "SELECT * FROM field_defs WHERE key = 'points'"
    ).fetchone()
    assert defn is not None
    assert (
        cond_mod.validate_custom_field_literal(
            defn, path="issue.custom_fields.points", op="eq", value=3, field="condition.all[0]"
        )
        is None
    )
    with pytest.raises(cond_mod.AutomationRuleError):
        cond_mod.validate_custom_field_literal(
            defn, path="issue.custom_fields.points", op="eq", value="x", field="condition.all[0]"
        )


def test_runtime_does_not_revalidate_literals_after_tightening(world: World) -> None:
    """老规则存的是 ``size='long-value'``；字段后来收紧 max_length=2 ⇒ 运行期仍按老规则评估。"""
    _field(world, "size", value_type="string")
    issue_id = _issue(world)
    assert _set_values(world, "issue", issue_id, {"size": "long-value"}).ok
    # 模拟字段后来收紧
    world.conn.execute(
        "UPDATE field_defs SET validation_json = ? WHERE key = 'size'",
        ('{"max_length": 2}',),
    )
    world.conn.commit()
    proj = ctx_mod.issue_projection(world.conn, issue_id)
    assert proj is not None and proj["custom_fields"]["size"] == "long-value"
    assert (
        cond_mod.evaluate(
            {"all": [{"path": "issue.custom_fields.size", "op": "eq", "value": "long-value"}]},
            _ctx_of(proj, None),
        )
        is True
    )


def test_new_logic_ignores_legacy_project_field_defs(world: World) -> None:
    """切新表后：legacy ``project_field_defs`` 的增 / 删 / 改 / 缺表都不影响 refs / 投影 / 规则保存。"""
    from shepherd.flow import automation_refs as refs_mod

    _field(world, "size", applies_to="issue")
    issue_id = _issue(world)
    assert _set_values(world, "issue", issue_id, {"size": "L"}).ok
    # legacy 表里放一条本项目未知字段、并删掉 size 的 legacy 行 —— 若仍读 legacy 就会误判
    world.conn.execute(
        "INSERT INTO project_field_defs (project_id, key, type, created_at_ms)"
        " VALUES (?, 'legacy_only', 'string', 1)",
        (PRJ,),
    )
    world.conn.execute(
        "DELETE FROM project_field_defs WHERE project_id = ? AND key = 'size'", (PRJ,)
    )
    world.conn.commit()
    checker = refs_mod.ProjectReferenceChecker(world.conn, PRJ)
    assert checker.custom_field_enabled(PRJ, "size", "issue") is True
    assert checker.custom_field_enabled(PRJ, "legacy_only", "issue") is False
    proj = ctx_mod.issue_projection(world.conn, issue_id)
    assert proj is not None and proj["custom_fields"] == {"size": "L"}
    assert _save(world, "issue.custom_fields.size").ok
    # 连 legacy 表都删掉，新逻辑照样工作
    world.conn.execute("DROP TABLE project_field_defs")
    world.conn.commit()
    assert checker.custom_field_enabled(PRJ, "size", "issue") is True
    assert _save(world, "issue.custom_fields.size").ok


# ══ 5. 0.7.1 · #260 M4b —— set_custom_field 动作 ═══════════════════════════════


def _cf(key: str, value: Any) -> dict[str, Any]:
    return {"type": "set_custom_field", "field_key": key, "value": value}


def _value_row(world: World, entity_type: str, entity_id: str, key: str):
    return world.conn.execute(
        "SELECT v.* FROM field_values v JOIN field_defs d ON d.field_id = v.field_id"
        " WHERE v.entity_type = ? AND v.entity_id = ? AND d.key = ?",
        (entity_type, entity_id, key),
    ).fetchone()


def _field_events(world: World, entity_id: str, key: str) -> list[sqlite3.Row]:
    return world.conn.execute(
        "SELECT e.* FROM field_events e JOIN field_defs d ON d.field_id = e.field_id"
        " WHERE e.entity_id = ? AND d.key = ? AND e.action IN ('set','clear')"
        " ORDER BY e.event_id ASC",
        (entity_id, key),
    ).fetchall()


def _runs(world: World) -> list[sqlite3.Row]:
    return world.conn.execute(
        "SELECT * FROM automation_runs ORDER BY started_at_ms ASC, id ASC"
    ).fetchall()


def _value_payloads(world: World, action: str) -> list[dict[str, Any]]:
    rows = world.conn.execute(
        "SELECT payload_json FROM domain_events WHERE action = ? ORDER BY id ASC", (action,)
    ).fetchall()
    return [json.loads(row["payload_json"]) for row in rows]


def test_set_custom_field_action_spec_and_static_validation() -> None:
    """动作目录第 7 项：``{field_key, value}``；``value`` 是唯一可空参数（null = 清除）。"""
    spec = actions_mod.get_action_spec(actions_mod.ACTION_SET_CUSTOM_FIELD)
    assert spec is not None and spec.action == "set_custom_field"
    assert [p.name for p in spec.params] == ["field_key", "value"]
    assert spec.params[0].type == "string" and spec.params[0].nullable is False
    assert spec.params[1].type == "any" and spec.params[1].nullable is True
    assert actions_mod.ACTION_SET_CUSTOM_FIELD in actions_mod.ACTION_TYPES
    assert len(actions_mod.ACTION_TYPES) == 7

    ok = actions_mod.validate_action(_cf("size", "L"), index=0)
    assert ok == {"type": "set_custom_field", "field_key": "size", "value": "L"}
    cleared = actions_mod.validate_action(_cf("size", None), index=0)
    assert "value" in cleared and cleared["value"] is None
    for value in (0, True, 3.5, ["a"], {"k": "v"}):
        assert actions_mod.validate_action(_cf("size", value))["value"] == value

    def reason(raw: dict[str, Any]) -> str:
        with pytest.raises(errors_mod.AutomationRuleError) as caught:
            actions_mod.validate_action(raw, index=0)
        return caught.value.reason

    assert reason({"type": "set_custom_field", "field_key": "size"}) == "missing_action_field"
    assert reason({"type": "set_custom_field", "value": "L"}) == "missing_action_field"
    assert (
        reason({"type": "set_custom_field", "field_key": "size", "value": "L", "issue_id": "i"})
        == "unknown_action_field"
    )
    assert reason(_cf("", "L")) == "action_field_empty"
    assert reason(_cf("a" * 41, "L")) == "action_field_too_long"
    assert reason(_cf("Bad-Key", "L")) == "action_field_invalid"
    assert reason(_cf("a", "L")) == "action_field_invalid"  # 至少 2 字符
    assert reason(_cf("size", 1) | {"field_key": 5}) == "action_field_type_mismatch"
    # 体积上限：超长 value 撑爆 actions_json 32KB 上限
    with pytest.raises(errors_mod.AutomationRuleError) as caught:
        actions_mod.validate_actions([_cf("size", "x" * 40000)])
    assert caught.value.reason == "actions_too_large"


def test_set_custom_field_save_checks_landing_entity_and_selection(world: World) -> None:
    """保存期：落点 = 触发事件资源类型（issue / task）；未知 / 未选 / 归档 / 错配 ⇒ 拒。"""
    _field(world, "issue_only", applies_to="issue")
    _field(world, "task_only", applies_to="task")
    _field(world, "both_f", applies_to="both")
    _field(world, "unselected", applies_to="issue", select=False)
    _field(world, "arch", applies_to="issue")
    world.conn.execute("UPDATE field_defs SET archived_at_ms = 1 WHERE key = 'arch'")
    world.conn.commit()

    def save(events: list[str], key: str, value: Any = "L"):
        return _rule(world, events=list(events), actions=[_cf(key, value)])

    # Issue 侧事件（story.created / issue.custom_field_changed）⇒ 落点 issue
    assert save(["story.created"], "issue_only").ok
    assert save(["story.created"], "both_f").ok
    assert save(["issue.custom_field_changed"], "issue_only").ok
    bad = save(["story.created"], "task_only")
    assert not bad.ok and bad.code == "automation_rule_invalid"
    assert bad.data["reason"] == "custom_field_not_enabled"
    for key in ("unselected", "arch", "nope"):
        res = save(["story.created"], key)
        assert not res.ok and res.code == "automation_rule_invalid", (key, res.data)
    # Task 侧事件 ⇒ 落点 task
    assert save(["task.custom_field_changed"], "task_only").ok
    assert save(["task.custom_field_changed"], "both_f").ok
    bad_task = save(["task.custom_field_changed"], "issue_only")
    assert not bad_task.ok and bad_task.data["reason"] == "custom_field_not_enabled"
    # 混合触发（issue + task 事件）⇒ 不细分落点：任一可选实体 + 已选即可
    assert save(["task.custom_field_changed", "story.created"], "issue_only").ok
    assert save(["task.custom_field_changed", "story.created"], "task_only").ok
    assert not save(["task.custom_field_changed", "story.created"], "unselected").ok
    # value: null 不校验字面量（清除合法）
    assert save(["story.created"], "issue_only", None).ok


def test_set_custom_field_save_validates_value_literal(world: World) -> None:
    """保存期：值的类型 / enum 停用选项 / multi_enum 数组形态 / validation_json / datetime 规范 UTC。"""
    _field(world, "points", value_type="integer", applies_to="issue")
    _field(world, "size", applies_to="issue", validation_json={"max_length": 2})
    env = _field(
        world, "env", value_type="enum", applies_to="issue",
        enum_options=[{"label": "生产"}, {"label": "开发"}],
    )
    tags = _field(
        world, "tags", value_type="multi_enum", applies_to="issue",
        enum_options=[{"label": "a"}, {"label": "b"}],
    )
    _field(world, "due", value_type="datetime", applies_to="issue")
    # 停用 env 的「开发」与 tags 的「b」
    for field, label in ((env, "开发"), (tags, "b")):
        row = world.conn.execute(
            "SELECT enum_json FROM field_defs WHERE field_id = ?", (field["field_id"],)
        ).fetchone()
        opts = json.loads(row["enum_json"] or "[]")
        for o in opts:
            if o["label"] == label:
                o["disabled"] = True
        world.conn.execute(
            "UPDATE field_defs SET enum_json = ? WHERE field_id = ?",
            (json.dumps(opts, ensure_ascii=False), field["field_id"]),
        )
    world.conn.commit()

    def save(key: str, value: Any):
        return _rule(world, events=["story.created"], actions=[_cf(key, value)])

    assert save("points", 5).ok
    bad = save("points", "five")
    assert not bad.ok and bad.data["reason"] == "custom_field_value_type_mismatch"
    assert save("size", "ab").ok
    bad = save("size", "abc")
    assert not bad.ok and bad.data["reason"] == "custom_field_value_not_allowed"
    assert save("env", "生产").ok
    bad = save("env", "开发")
    assert not bad.ok and bad.data["reason"] == "custom_field_value_not_allowed"
    assert not save("env", "不存在").ok
    assert save("tags", ["a"]).ok
    assert save("tags", []).ok
    bad = save("tags", ["a", "b"]  )
    assert not bad.ok and bad.data["reason"] == "custom_field_value_not_allowed"
    bad = save("tags", "a")
    assert not bad.ok and bad.data["reason"] == "custom_field_value_type_mismatch"
    assert save("due", "2026-01-01T00:00:00.000Z").ok
    bad = save("due", "2026-01-01T08:00:00+08:00")
    assert not bad.ok and bad.data["reason"] == "custom_field_literal_not_canonical"


def test_runner_set_custom_field_writes_value_and_events_on_issue(world: World) -> None:
    """运行期：Issue 落点写值，``source='automation'``、actor=``automation:<rule_id>``、事件 payload 完整。"""
    _runner(world).run_once()
    _field(world, "size", applies_to="issue")
    rule_id = _rule_ok(world, events=["story.created"], actions=[_cf("size", "L")])
    issue_id = _issue(world)
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1, _runs(world)
    run = _runs(world)[-1]
    assert run["status"] == "succeeded", dict(run)
    entry = json.loads(run["actions_json"])[0]
    assert entry["type"] == "set_custom_field" and entry["status"] == "succeeded", entry
    result = entry["result"]
    assert result["entity_type"] == "issue" and result["entity_id"] == issue_id
    assert result["field_key"] == "size" and result["cleared"] is False
    assert result["value"] == "L" and result["value_revision"] == 1
    assert result["source"] == "automation"

    row = _value_row(world, "issue", issue_id, "size")
    assert row is not None
    assert json.loads(row["value_json"]) == "L" and row["revision"] == 1
    assert row["source"] == "automation" and row["updated_by"] == f"automation:{rule_id}"

    events = _field_events(world, issue_id, "size")
    assert len(events) == 1 and events[0]["action"] == "set"
    assert events[0]["source"] == "automation"
    assert events[0]["actor_uid"] == f"automation:{rule_id}"
    assert events[0]["actor_kind"] == "automation"

    payload = _value_payloads(world, "issue.custom_field_changed")[-1]
    assert payload["field_key"] == "size" and payload["cleared"] is False
    assert payload["old_value"] is None and payload["new_value"] == "L"
    assert payload["value_revision"] == 1 and payload["source"] == "automation"
    # 投影能读到自动化写入的值
    proj = ctx_mod.issue_projection(world.conn, issue_id)
    assert proj is not None and proj["custom_fields"]["size"] == "L"


def test_runner_set_custom_field_null_clears_value(world: World) -> None:
    """运行期 ``value: null`` ⇒ 清除（删行 + clear 值事件 + 领域事件 cleared=true）。"""
    _runner(world).run_once()
    _field(world, "size", applies_to="issue")
    issue_id = _issue(world)
    assert _set_values(world, "issue", issue_id, {"size": "L"}).ok
    rule_id = _rule_ok(world, events=["issue.updated"], actions=[_cf("size", None)])
    res = commands.update_issue(_dev(), issue_id=issue_id, title="清除触发")
    assert res.ok, res.data
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1, _runs(world)

    assert _value_row(world, "issue", issue_id, "size") is None
    events = _field_events(world, issue_id, "size")
    assert [e["action"] for e in events] == ["set", "clear"]
    assert events[-1]["source"] == "automation" and events[-1]["actor_uid"] == f"automation:{rule_id}"
    payload = _value_payloads(world, "issue.custom_field_changed")[-1]
    assert payload["cleared"] is True and payload["new_value"] is None
    assert payload["old_value"] == "L" and payload["source"] == "automation"
    assert payload["value_revision"] == 2
    proj = ctx_mod.issue_projection(world.conn, issue_id)
    assert proj is not None and "size" not in proj["custom_fields"]
    run = _runs(world)[-1]
    result = json.loads(run["actions_json"])[0]["result"]
    assert result["cleared"] is True and result["value"] is None
    assert result["value_revision"] == 2


def test_runner_set_custom_field_lands_on_task_for_task_events(world: World) -> None:
    """Task 侧事件（``task.appended``）⇒ 落点 Task（不是 Issue）；两条动作各自写一个字段。"""
    _runner(world).run_once()
    _field(world, "estimate", value_type="integer", applies_to="task")
    _field(world, "both_f", applies_to="both")
    issue_id = _issue(world)
    _rule_ok(
        world,
        events=["task.appended"],
        actions=[_cf("estimate", 5), _cf("both_f", "t")],
    )
    res = commands.append_task(_owner(), issue_id=issue_id, title="子任务")
    assert res.ok, res.data
    data = res.data if isinstance(res.data, dict) else {}
    task_id = str(data.get("task_id") or "")
    if not task_id and isinstance(data.get("task"), dict):
        task_id = str(data["task"].get("id") or "")
    assert task_id, data
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1, _runs(world)

    est = _value_row(world, "task", task_id, "estimate")
    assert est is not None and json.loads(est["value_json"]) == 5
    assert est["source"] == "automation"
    both = _value_row(world, "task", task_id, "both_f")
    assert both is not None and json.loads(both["value_json"]) == "t"
    # Issue 侧没有被误写
    assert _value_row(world, "issue", issue_id, "estimate") is None
    assert _value_row(world, "issue", issue_id, "both_f") is None
    payload = _value_payloads(world, "task.custom_field_changed")[-1]
    assert payload["field_key"] == "both_f" and payload["source"] == "automation"


def test_runner_set_custom_field_fails_closed_when_field_becomes_unavailable(world: World) -> None:
    """规则保存后字段被移出选择 / 归档 / 改 applies_to / 收紧约束 ⇒ 运行期失败、零写入。"""
    _runner(world).run_once()
    _field(world, "f_unsel", applies_to="issue")
    _field(world, "f_arch", applies_to="issue")
    _field(world, "f_mismatch", applies_to="issue")
    _field(world, "f_tight", applies_to="issue", validation_json={"max_length": 10})
    rules = {}
    for key in ("f_unsel", "f_arch", "f_mismatch", "f_tight"):
        rules[key] = _rule_ok(world, events=["story.created"], actions=[_cf(key, "L")])
    # 保存后篡改（模拟字段侧变化 / 并发）
    _select(world, ["f_arch", "f_mismatch", "f_tight"], merge=False)  # f_unsel 被移出项目选择
    world.conn.execute("UPDATE field_defs SET archived_at_ms = 1 WHERE key = 'f_arch'")
    world.conn.execute("UPDATE field_defs SET applies_to = 'task' WHERE key = 'f_mismatch'")
    world.conn.execute(
        "UPDATE field_defs SET validation_json = ? WHERE key = 'f_tight'",
        (json.dumps({"max_length": 0}),),
    )
    world.conn.commit()
    issue_id = _issue(world)
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 0 and stats["runs_failed"] == 4, stats
    for key in ("f_unsel", "f_arch", "f_mismatch", "f_tight"):
        assert _value_row(world, "issue", issue_id, key) is None, key
    runs_by_rule = {r["rule_id"]: r for r in _runs(world)}
    for key in ("f_unsel", "f_arch", "f_mismatch"):
        run = runs_by_rule[rules[key]]
        assert run["status"] == "failed"
        assert run["error_code"] == "field_not_selected_in_project", (key, dict(run))
    tight = runs_by_rule[rules["f_tight"]]
    assert tight["status"] == "failed"
    assert tight["error_code"] == "field_value_not_allowed", dict(tight)
    assert _field_events(world, issue_id, "f_tight") == []


def test_automation_ignores_editable_roles_and_visibility(world: World) -> None:
    """自动化授权不含 ``editable_roles_json`` / ``visibility``（§8.4）；人类按 editable_roles 照旧被拦。"""
    _runner(world).run_once()
    _field(world, "secret_note", applies_to="issue")
    _field(world, "hidden", applies_to="issue", visibility="managers")
    world.conn.execute(
        "UPDATE field_defs SET editable_roles_json = ? WHERE key = 'secret_note'",
        (json.dumps(["owner"]),),
    )
    world.conn.commit()
    _rule_ok(
        world,
        events=["story.created"],
        actions=[_cf("secret_note", "auto"), _cf("hidden", "auto-hidden")],
    )
    issue_id = _issue(world)
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1, _runs(world)
    row = _value_row(world, "issue", issue_id, "secret_note")
    assert row is not None and json.loads(row["value_json"]) == "auto"
    assert row["source"] == "automation"
    hidden = _value_row(world, "issue", issue_id, "hidden")
    assert hidden is not None and json.loads(hidden["value_json"]) == "auto-hidden"

    # 人类 developer 不在 editable_roles → 仍被 400 field_readonly 拦（自动化口径不改人类口径）
    human = _set_values(world, "issue", issue_id, {"secret_note": "human"})
    assert not human.ok
    assert human.code == "field_readonly", human.data
    row = _value_row(world, "issue", issue_id, "secret_note")
    assert json.loads(row["value_json"]) == "auto"


def test_human_credential_cannot_call_automation_set_custom_field(world: World) -> None:
    """人类 / 智能体凭据直接调 ``set_issue_custom_field`` ⇒ fail closed ``unknown_action``、零写入。"""
    _field(world, "size", applies_to="issue")
    issue_id = _issue(world)
    for cred in (_owner(), _dev()):
        res = commands.set_issue_custom_field(
            cred, issue_id=issue_id, field_key="size", value="x",
            idempotency_key=f"k-{uuid.uuid4().hex}",
        )
        assert not res.ok
        assert res.code == "unknown_action", res.data
    assert _value_row(world, "issue", issue_id, "size") is None
    assert _field_events(world, issue_id, "size") == []


def _principal_for(
    world: World, rule_id: str, action_type: str, action: str, *, index: int = 0
):
    credential = principal_mod.credential_for(
        rule_id, rule_revision=1, action_type=action_type, action_index=index
    )
    return principal_mod.verify(
        credential, world.conn, now_ms=1000, project_id=PRJ, action=action
    )


def test_principal_allows_set_custom_field_commands_only(world: World) -> None:
    """窄白名单：``issue:set_custom_field`` / ``task:set_custom_field`` 放行；其余动作/命令/无 grant 拒。"""
    _field(world, "size", applies_to="issue")
    rule_id = _rule_ok(world, events=["story.created"], actions=[_cf("size", "L")])
    assign_rule = _rule_ok(
        world, events=["story.created"], actions=[{"type": "assign", "assignee_uid": DEV}]
    )
    allowed = principal_mod.ALLOWED_COMMAND_ACTIONS[actions_mod.ACTION_SET_CUSTOM_FIELD]
    assert allowed == frozenset({"issue:set_custom_field", "task:set_custom_field"})

    for command in ("issue:set_custom_field", "task:set_custom_field"):
        subject = _principal_for(world, rule_id, "set_custom_field", command)
        assert subject.verified, subject.checks
        assert subject.kind == "automation"

    for command in ("", "issue:assign", "issue:gate_decide", "story:archive"):
        subject = _principal_for(world, rule_id, "set_custom_field", command)
        assert not subject.verified, command
        assert subject.failed.details["reason"] == principal_mod.REASON_ACTION_NOT_ALLOWED

    wrong_type = _principal_for(world, assign_rule, "assign", "issue:set_custom_field")
    assert not wrong_type.verified
    assert wrong_type.failed.details["reason"] == principal_mod.REASON_ACTION_NOT_ALLOWED

    bare = subjects.Credential(
        uid=f"automation:{rule_id}", key_label="k", verified=True
    )
    missing = principal_mod.verify(
        bare, world.conn, now_ms=1000, project_id=PRJ, action="issue:set_custom_field"
    )
    assert not missing.verified
    assert missing.failed.details["reason"] == principal_mod.REASON_GRANT_MISSING

    undeclared = _principal_for(world, rule_id, "set_custom_field", "issue:set_custom_field", index=2)
    assert not undeclared.verified
    assert undeclared.failed.details["reason"] == principal_mod.REASON_ACTION_NOT_DECLARED


def test_archiving_field_referenced_only_by_action_is_409(world: World) -> None:
    """只被 ``set_custom_field.field_key`` 引用的字段归档 ⇒ 409 ``automation_reference_conflict``。"""
    field = _field(world, "size", applies_to="issue")
    rule_id = _rule_ok(world, events=["story.created"], actions=[_cf("size", "L")])
    res = commands.archive_custom_field(
        _owner(),
        field_id=field["field_id"],
        reason="归档",
        expected_revision=field["revision"],
        idempotency_key=f"k-{uuid.uuid4().hex}",
    )
    assert not res.ok
    assert res.code == "automation_reference_conflict", res.data
    assert res.data["rule_ids"] == [rule_id]
    assert res.data["references"][0]["surface"] == "action"
    row = world.conn.execute(
        "SELECT archived_at_ms FROM field_defs WHERE field_id = ?", (field["field_id"],)
    ).fetchone()
    assert row["archived_at_ms"] is None
