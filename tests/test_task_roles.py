"""0.6.0 · #407 M2 · Task 角色（``flow_tasks.role_key``）+ 业务线角色预设带入。

真源：0.6.0 设计《可编辑的状态、角色与迁移策略》§9（Task / 子任务扩展）/ §11（验收矩阵）。

判据分五层：

1. **默认** —— Task 创建（``create_issue`` 的 ``phases[].tasks[]`` / ``append_task``）
   不传角色 ⇒ ``role_key=handler``（= 0.5.4 的「经办人」）；读面（Issue 详情 / flow /
   ``AppendedTask`` / ``task execution``）都带 ``role_key``。
2. **显式角色** —— 传 ``role_key`` 就用它；未知角色 ⇒ 400 ``invalid_workflow_config``
   （``reason=unknown_role``），形态非法 ⇒ ``invalid_role_key``；整笔创建回滚（不留半成品）。
3. **业务线 flow 预留** —— Flow 模板 frontmatter 声明 ``process_contract.task_role``
   时 Task 自动带入该角色（扩展点：不改 flow schema）；没声明 ⇒ 回落 ``handler``。
4. **角色预设带入 assignee** —— ``(business_line_key, role_key)`` 预设自动填入
   ``assignee``（业务线优先于通用）；显式 assignee 优先；预设人员已不是项目成员 ⇒
   400 ``invalid_workflow_config``（``reason=preset_member_required``），不落非成员。
5. **不回归** —— Task 状态机与经办人路径不变（追加 → 完成、``task:update_status`` 语义）。

定向测试（不跑全量、不起网关）。
"""

from __future__ import annotations

import json
import sqlite3
from itertools import count
from pathlib import Path
from typing import Any

import pytest
from _api_world import World

from shepherd.flow import templates

PRJ = "prj-task-role"
BL = "ops-check"

OWNER_UID = "uid-owner"
MAINTAINER_UID = "uid-maint"
DEVELOPER_UID = "uid-dev"
REPORTER_UID = "uid-reporter"
OUTSIDER_UID = "uid-outsider"

#: 幂等键计数器：测试里每次调用的 body 都不尽相同，撞上同一个 Idempotency-Key 会 409。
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
    world.add_project(PRJ, name="Task 角色项目", project_key="TR")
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


def _task_rows(world: World, issue_id: str) -> list[sqlite3.Row]:
    return _raw(
        world,
        "SELECT id, status, assignee, role_key FROM flow_tasks WHERE issue_id = ?"
        " ORDER BY sequence, id",
        (issue_id,),
    )


def _create_issue(world: World, token: str, body: dict[str, Any], key: str | None = None):
    return _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/issues",
        token=token,
        body=body,
        key=key or f"idem-tr-issue-{next(_SEQ)}",
    )


def _append(
    world: World, token: str, issue_id: str, body: dict[str, Any], key: str | None = None
):
    return _call(
        world,
        "POST",
        f"/v1/issues/{issue_id}/tasks",
        token=token,
        body=body,
        key=key or f"idem-tr-append-{next(_SEQ)}",
    )


def _set_preset(
    world: World,
    token: str,
    role_key: str,
    assignee_uid: str,
    *,
    line: str = BL,
    rev: int = 0,
    key: str = "idem-tr-preset-01",
):
    return _call(
        world,
        "PUT",
        f"/v1/workflow/role-presets/{line}/{role_key}",
        token=token,
        body={"assignee_uid": assignee_uid, "reason": "task role preset"},
        rev=rev,
        key=key,
    )


def _write_flow_skill(root: Path, name: str, frontmatter: str) -> None:
    """在临时技能目录里落一个最小 Flow 模板（只带 frontmatter）。"""
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    body = f"---\nname: {name}\ndescription: test flow for task role\n{frontmatter}---\n\n# {name}\n"
    (folder / "SKILL.md").write_text(body, encoding="utf-8")


# ══════════════════════════════════════════════════════════════════════════
# ① 默认：role_key=handler + 读面包含 role_key
# ══════════════════════════════════════════════════════════════════════════


def test_append_task_defaults_role_key_to_handler_and_reads_back(world: World):
    tokens = _seed(world)
    issue = _create_issue(world, tokens["reporter"], {"title": "无角色任务"}, key="idem-tr-i1")
    assert issue.status == 201, issue.payload
    issue_id = issue.payload["issue_id"]

    appended = _append(world, tokens["maintainer"], issue_id, {"title": "默认角色任务"})
    assert appended.status == 201, appended.payload
    assert appended.payload["role_key"] == "handler"
    assert appended.payload["assignee"] == ""
    assert appended.payload["status"] == "open"

    rows = _task_rows(world, issue_id)
    assert len(rows) == 1
    assert rows[0]["role_key"] == "handler"  # 列默认值是 handler（不是空串）

    detail = _call(world, "GET", f"/v1/issues/{issue_id}", token=tokens["developer"])
    assert detail.status == 200, detail.payload
    assert detail.payload["tasks"][0]["role_key"] == "handler"

    flow = _call(world, "GET", f"/v1/issues/{issue_id}/flow", token=tokens["developer"])
    assert flow.status == 200, flow.payload
    assert [p["title"] for p in flow.payload["phases"]] == ["Execution"]

    execution = _call(
        world, "GET", f"/v1/tasks/{appended.payload['task_id']}/execution", token=tokens["developer"]
    )
    assert execution.status == 200, execution.payload
    assert execution.payload["role_key"] == "handler"

    events = _raw(
        world,
        "SELECT payload_json FROM domain_events WHERE action = 'task.appended' ORDER BY id",
    )
    assert json.loads(events[-1]["payload_json"])["role_key"] == "handler"


def test_create_issue_without_phases_leaves_no_tasks_but_issue_role_ok(world: World):
    """没给 phases 的 Issue 不伪造 Task；默认 handler 只作用于真正建出来的 Task。"""
    tokens = _seed(world)
    issue = _create_issue(world, tokens["reporter"], {"title": "无阶段"}, key="idem-tr-i2")
    assert issue.status == 201, issue.payload
    assert issue.payload["tasks"] == []
    assert _task_rows(world, issue.payload["issue_id"]) == []


# ══════════════════════════════════════════════════════════════════════════
# ② 显式角色：写入 / 未知角色 / 形态非法
# ══════════════════════════════════════════════════════════════════════════


def test_append_task_explicit_role_key_and_unknown_or_malformed_fails(world: World):
    tokens = _seed(world)
    issue = _create_issue(world, tokens["reporter"], {"title": "显式角色"}, key="idem-tr-i3")
    assert issue.status == 201, issue.payload
    issue_id = issue.payload["issue_id"]

    explicit = _append(
        world, tokens["maintainer"], issue_id, {"title": "审阅任务", "role_key": "reviewer"}
    )
    assert explicit.status == 201, explicit.payload
    assert explicit.payload["role_key"] == "reviewer"
    assert _task_rows(world, issue_id)[0]["role_key"] == "reviewer"

    unknown = _append(
        world, tokens["maintainer"], issue_id, {"title": "幽灵角色", "role_key": "ghost"},
        key="idem-tr-a-unknown",
    )
    assert unknown.status == 400, unknown.payload
    assert unknown.payload["code"] == "invalid_workflow_config"
    assert unknown.payload["details"]["reason"] == "unknown_role"
    assert unknown.payload["details"]["role_key"] == "ghost"

    malformed = _append(
        world, tokens["maintainer"], issue_id, {"title": "坏形态", "role_key": "Bad Key!"},
        key="idem-tr-a-bad",
    )
    assert malformed.status == 400, malformed.payload
    assert malformed.payload["details"]["reason"] == "invalid_role_key"

    # 失败的两次都没落 Task（只有显式那一条）
    assert len(_task_rows(world, issue_id)) == 1


# ══════════════════════════════════════════════════════════════════════════
# ③ 角色预设带入 assignee（业务线优先 / 显式优先 / 非成员失败）
# ══════════════════════════════════════════════════════════════════════════


def test_task_preset_autofills_assignee_and_explicit_assignee_wins(world: World):
    tokens = _seed(world)
    preset = _set_preset(world, tokens["maintainer"], "handler", DEVELOPER_UID, key="idem-tr-p1")
    assert preset.status == 200, preset.payload

    issue = _create_issue(
        world, tokens["reporter"], {"title": "带业务线", "business_line_key": BL}, key="idem-tr-i4"
    )
    assert issue.status == 201, issue.payload
    issue_id = issue.payload["issue_id"]
    # Issue 级角色预设（M1c）也把 Issue 的 handler 角色填成了同一个人（双写 assignee）
    assert issue.payload["roles"]["handler"] == DEVELOPER_UID

    auto = _append(world, tokens["maintainer"], issue_id, {"title": "预设带入"})
    assert auto.status == 201, auto.payload
    assert auto.payload["assignee"] == DEVELOPER_UID
    assert auto.payload["status"] == "assigned"
    assert auto.payload["role_key"] == "handler"

    explicit = _append(
        world,
        tokens["maintainer"],
        issue_id,
        {"title": "显式负责人", "assignee": MAINTAINER_UID},
        key="idem-tr-a2",
    )
    assert explicit.status == 201, explicit.payload
    assert explicit.payload["assignee"] == MAINTAINER_UID

    rows = _task_rows(world, issue_id)
    assert [(row["assignee"], row["status"], row["role_key"]) for row in rows] == [
        (DEVELOPER_UID, "assigned", "handler"),
        (MAINTAINER_UID, "assigned", "handler"),
    ]


def test_task_preset_prefers_business_line_over_generic(world: World):
    tokens = _seed(world)
    # 通用（business_line_key=''）预设 → owner；业务线精确预设 → developer（应优先）
    _exec(
        world,
        "INSERT INTO workflow_role_presets"
        " (business_line_key, role_key, assignee_uid, assigned_by, assigned_at_ms, revision)"
        " VALUES ('', 'handler', ?, 'test', 1, 1)",
        (OWNER_UID,),
    )
    assert _set_preset(
        world, tokens["maintainer"], "handler", DEVELOPER_UID, key="idem-tr-p2"
    ).status == 200

    with_line = _create_issue(
        world, tokens["reporter"], {"title": "带业务线", "business_line_key": BL}, key="idem-tr-i5"
    )
    assert with_line.status == 201, with_line.payload
    exact = _append(
        world, tokens["maintainer"], with_line.payload["issue_id"], {"title": "业务线预设"}
    )
    assert exact.status == 201, exact.payload
    assert exact.payload["assignee"] == DEVELOPER_UID

    no_line = _create_issue(world, tokens["reporter"], {"title": "无业务线"}, key="idem-tr-i6")
    assert no_line.status == 201, no_line.payload
    generic = _append(
        world, tokens["maintainer"], no_line.payload["issue_id"], {"title": "通用预设"}
    )
    assert generic.status == 201, generic.payload
    assert generic.payload["assignee"] == OWNER_UID


def test_task_preset_non_member_fails_closed_on_append(world: World):
    tokens = _seed(world)
    assert _set_preset(
        world, tokens["maintainer"], "handler", DEVELOPER_UID, key="idem-tr-p3"
    ).status == 200
    # 预设配置时是成员；之后被移出项目 → 追加 Task 必须失败（fail closed）
    _exec(
        world,
        "UPDATE project_members SET revoked_at_ms = 1 WHERE project_id = ? AND uid = ?",
        (PRJ, DEVELOPER_UID),
    )

    issue = _create_issue(
        world, tokens["reporter"], {"title": "预设失效", "business_line_key": BL}, key="idem-tr-i7"
    )
    assert issue.status == 201, issue.payload
    issue_id = issue.payload["issue_id"]
    phases_before = _raw(
        world, "SELECT COUNT(*) AS n FROM flow_phases WHERE issue_id = ?", (issue_id,)
    )[0]["n"]

    failed = _append(world, tokens["maintainer"], issue_id, {"title": "非成员预设"})
    assert failed.status == 400, failed.payload
    assert failed.payload["code"] == "invalid_workflow_config"
    assert failed.payload["details"]["reason"] == "preset_member_required"
    assert failed.payload["details"]["role_key"] == "handler"

    # 没落 Task，也没留下「默认 Execution 阶段」这类半成品
    assert _task_rows(world, issue_id) == []
    assert (
        _raw(world, "SELECT COUNT(*) AS n FROM flow_phases WHERE issue_id = ?", (issue_id,))[0]["n"]
        == phases_before
    )


# ══════════════════════════════════════════════════════════════════════════
# ④ Issue 创建（phases[].tasks[]）：默认 / 显式 / 预设 / 失败回滚
# ══════════════════════════════════════════════════════════════════════════


def test_create_issue_phases_task_roles_default_explicit_and_preset(world: World):
    tokens = _seed(world)
    assert _set_preset(
        world, tokens["maintainer"], "handler", DEVELOPER_UID, key="idem-tr-p4"
    ).status == 200

    created = _create_issue(
        world,
        tokens["reporter"],
        {
            "title": "带阶段",
            "business_line_key": BL,
            "phases": [
                {
                    "title": "实现",
                    "tasks": [
                        {"title": "预设带入"},
                        {"title": "显式负责人", "assignee": MAINTAINER_UID},
                        {"title": "显式角色", "role_key": "reviewer"},
                    ],
                }
            ],
        },
        key="idem-tr-i8",
    )
    assert created.status == 201, created.payload
    issue_id = created.payload["issue_id"]
    tasks = created.payload["tasks"]
    assert [(t["role_key"], t["assignee"]) for t in tasks] == [
        ("handler", DEVELOPER_UID),
        ("handler", MAINTAINER_UID),
        ("reviewer", ""),
    ]
    rows = _task_rows(world, issue_id)
    assert [row["role_key"] for row in rows] == ["handler", "handler", "reviewer"]
    assert [row["assignee"] for row in rows] == [DEVELOPER_UID, MAINTAINER_UID, ""]


def test_create_issue_task_role_failures_roll_back_everything(world: World):
    tokens = _seed(world)
    unknown = _create_issue(
        world,
        tokens["reporter"],
        {"title": "未知角色任务", "phases": [{"title": "P", "tasks": [{"title": "T", "role_key": "ghost"}]}]},
        key="idem-tr-i9",
    )
    assert unknown.status == 400, unknown.payload
    assert unknown.payload["code"] == "invalid_workflow_config"
    assert unknown.payload["details"]["reason"] == "unknown_role"
    assert _raw(world, "SELECT COUNT(*) AS n FROM issues")[0]["n"] == 0
    assert _raw(world, "SELECT COUNT(*) AS n FROM flow_phases")[0]["n"] == 0
    assert _raw(world, "SELECT COUNT(*) AS n FROM flow_tasks")[0]["n"] == 0

    # 预设人员非成员 ⇒ 同样整笔回滚
    assert _set_preset(
        world, tokens["maintainer"], "handler", DEVELOPER_UID, key="idem-tr-p5"
    ).status == 200
    _exec(
        world,
        "UPDATE project_members SET revoked_at_ms = 1 WHERE project_id = ? AND uid = ?",
        (PRJ, DEVELOPER_UID),
    )
    non_member = _create_issue(
        world,
        tokens["reporter"],
        {
            "title": "非成员预设任务",
            "business_line_key": BL,
            "phases": [{"title": "P", "tasks": [{"title": "T"}]}],
        },
        key="idem-tr-i10",
    )
    assert non_member.status == 400, non_member.payload
    assert non_member.payload["details"]["reason"] == "preset_member_required"
    assert _raw(world, "SELECT COUNT(*) AS n FROM issues")[0]["n"] == 0
    assert _raw(world, "SELECT COUNT(*) AS n FROM flow_tasks")[0]["n"] == 0


# ══════════════════════════════════════════════════════════════════════════
# ⑤ 业务线 flow 预留：Flow 模板声明 task_role 即自动带入（扩展点）
# ══════════════════════════════════════════════════════════════════════════


def test_flow_template_task_role_declaration_is_honored(world: World, tmp_path, monkeypatch):
    tokens = _seed(world)
    skills = tmp_path / "skills"
    _write_flow_skill(skills, "mini-flow", "process_contract:\n  task_role: reviewer\n")
    _write_flow_skill(skills, "top-level-flow", "task_role: qa\n")
    _write_flow_skill(skills, "plain-flow", "")
    monkeypatch.setattr(templates, "FLOW_SKILL_DIRS", [str(skills), *templates.FLOW_SKILL_DIRS])

    assert templates.resolve_flow_task_role_key("mini-flow") == "reviewer"
    assert templates.resolve_flow_task_role_key("top-level-flow") == "qa"
    assert templates.resolve_flow_task_role_key("plain-flow") == ""  # 没声明 ⇒ 空串（回落 handler）
    assert templates.resolve_flow_task_role_key("no-such-flow") == ""

    # append_task 从 Issue 的主 Flow 拿角色
    issue = _create_issue(
        world, tokens["reporter"], {"title": "模板角色", "flow": "mini-flow"}, key="idem-tr-i11"
    )
    assert issue.status == 201, issue.payload
    appended = _append(world, tokens["maintainer"], issue.payload["issue_id"], {"title": "T"})
    assert appended.status == 201, appended.payload
    assert appended.payload["role_key"] == "reviewer"

    # create_issue + phases 同样吃到模板角色；显式 role_key 覆盖模板
    created = _create_issue(
        world,
        tokens["reporter"],
        {
            "title": "模板角色 + 阶段",
            "flow": "top-level-flow",
            "phases": [
                {"title": "P", "tasks": [{"title": "模板角色"}, {"title": "显式覆盖", "role_key": "handler"}]}
            ],
        },
        key="idem-tr-i12",
    )
    assert created.status == 201, created.payload
    assert [(t["role_key"], t["assignee"]) for t in created.payload["tasks"]] == [
        ("qa", ""),
        ("handler", ""),
    ]

    # 没声明的模板 ⇒ handler（默认兜底，不是「无角色」）
    plain = _create_issue(
        world, tokens["reporter"], {"title": "无声明模板", "flow": "plain-flow"}, key="idem-tr-i13"
    )
    assert plain.status == 201, plain.payload
    plain_task = _append(world, tokens["maintainer"], plain.payload["issue_id"], {"title": "T"})
    assert plain_task.status == 201, plain_task.payload
    assert plain_task.payload["role_key"] == "handler"


def test_business_line_skeleton_without_role_field_still_defaults_to_handler(world: World):
    """业务线定义（ops-check → ops-flow）当前没有 role 字段 ⇒ 默认 handler（扩展点已备好）。"""
    tokens = _seed(world)
    issue = _create_issue(
        world, tokens["reporter"], {"title": "业务线默认", "business_line_key": BL},
        key="idem-tr-i14",
    )
    assert issue.status == 201, issue.payload
    assert issue.payload["flow"] == "ops-flow"
    task = _append(world, tokens["maintainer"], issue.payload["issue_id"], {"title": "T"})
    assert task.status == 201, task.payload
    assert task.payload["role_key"] == "handler"


# ══════════════════════════════════════════════════════════════════════════
# ⑥ 不回归：Task 状态机与经办人路径照旧
# ══════════════════════════════════════════════════════════════════════════


def test_task_lifecycle_and_assignee_path_unchanged(world: World):
    tokens = _seed(world)
    assert _set_preset(
        world, tokens["maintainer"], "handler", DEVELOPER_UID, key="idem-tr-p6"
    ).status == 200
    issue = _create_issue(
        world, tokens["reporter"], {"title": "生命周期", "business_line_key": BL},
        key="idem-tr-i15",
    )
    assert issue.status == 201, issue.payload
    appended = _append(world, tokens["maintainer"], issue.payload["issue_id"], {"title": "干活"})
    assert appended.status == 201, appended.payload
    task_id = appended.payload["task_id"]
    assert appended.payload["assignee"] == DEVELOPER_UID

    # 预设带入的 assignee 就是该 Task 的经办人：可以自己完成任务（task:update_status 语义不变）
    done = _call(
        world,
        "POST",
        f"/v1/tasks/{task_id}/complete",
        token=tokens["developer"],
        body={"summary": "做完了"},
        key="idem-tr-complete-01",
    )
    assert done.status == 200, done.payload
    assert done.payload["status"] == "resolved"
    assert done.payload["changed"] is True

    # 非 assignee 的 developer（reporter 也不是）不能替它完成 —— 授权路径没被角色字段带偏
    other = _call(
        world,
        "POST",
        f"/v1/tasks/{task_id}/complete",
        token=tokens["reporter"],
        body={"summary": "替人完成"},
        key="idem-tr-complete-02",
    )
    assert other.status in (403, 404), other.payload

    # 追加到终态 Issue 的既有语义不变（这里 Issue 尚未终态 ⇒ 仍可追加）
    second = _append(
        world, tokens["maintainer"], issue.payload["issue_id"], {"title": "第二个"}, key="idem-tr-a3"
    )
    assert second.status == 201, second.payload
