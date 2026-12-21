"""053 · Task 生命周期（0.4.0 · #284）—— 定向测试。

钉住的判据（对应卡片验收）：

1. **六态 + 终态** —— ``TASK_STATES`` 六态；``TASK_WORK_STATES`` 四态（旧 ``update_task_status``
   只写这四态）；终态 ``cancelled`` / ``refused`` 走带 reason 的命令入口。
2. **追加 Task** ``POST /v1/issues/{issueId}/tasks``（命令层 ``commands.append_task``）：
   title 必填；无 phase ⇒ 复用 / 新建默认 ``Execution`` 阶段；``depends_on`` 支持 task_key
   并解析为规范 id；权限 = maintainer 或 own 条件（当前 Issue Assignee / 活跃 claim holder）；
   ``done`` / ``closed`` / ``archived`` ⇒ 409 ``issue_terminal``；``resolved`` ⇒ 同事务
   reopen 回 ``in_progress``（保留 ``resolved_at_ms``、``reopen_count + 1``、事件
   ``issue.reopened`` + ``reason="task_appended"``）；同 ``idempotency_key`` 重放不重复建。
3. **取消 / 拒绝** —— reason 必填；终态；撤销 active claim；``cancelled`` 从
   ``pending_tasks`` 排除；``refused`` 阻塞 Issue resolve（``tasks_refused``）；
   **全部 cancelled 不能自动算成功**（``tasks_all_cancelled``）；终态不可 claim / 不可被
   验收判回 ``resolved``（``task_terminal``）。
4. **``auto_resolve_on_last_task``** —— 项目开关默认 **ON**（缺列 / 脏值读侧兜底为 ON）；
   开启 + Issue ``in_progress`` + ``require_resolution_ready()`` 通过 ⇒ 系统 actor 触发
   ``in_progress -> resolved``（事件 actor=system / reason=auto_resolve_on_last_task）；
   被 gate 阻塞 / 开关 OFF ⇒ 保持 ``in_progress``。
5. **迁移 053** —— ``projects.auto_resolve_on_last_task INTEGER NOT NULL DEFAULT 1``；
   ``ensure_schema()`` 幂等；读模型 ``auto_resolve_on_last_task`` 暴露。

定向测试：不跑全量 pytest。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3

import _flow_foundation_db as fx
import pytest
from _api_world import World

from shepherd.flow import commands, db as flow_db, gate_results, subjects
from shepherd.flow import gate_results as gate_store
from shepherd.flow import projects as project_store
from shepherd.flow import task_lifecycle as tl

PRJ = "prj-1"
OWNER = "human-h1"
DEV = "agent-a"
DEV2 = "agent-a2"
MAINT = "agent-m"


def _cred(uid: str) -> subjects.Credential:
    return subjects.Credential(
        uid=uid, key_label=f"k-{uid}", authz_revision=1, owner_uid=OWNER
    )


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """临时 flow 库 + 一个生产形态的项目（``auto_resolve_on_last_task`` **ON**）。"""
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    path = tmp_path / "flow-task-lifecycle.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ, task_required=True, auto_resolve_on_last_task=True)
    fx.add_account(conn, DEV, owner_uid=OWNER)
    fx.add_account(conn, DEV2, owner_uid=OWNER)
    fx.add_account(conn, MAINT, owner_uid=OWNER)
    fx.add_account(conn, OWNER, kind="human")
    fx.bind_agent(DEV, OWNER)
    fx.bind_agent(DEV2, OWNER)
    fx.bind_agent(MAINT, OWNER)
    fx.add_member(conn, DEV, "developer")
    fx.add_member(conn, DEV2, "developer")
    fx.add_member(conn, MAINT, "maintainer")
    fx.add_member(conn, OWNER, "owner")
    return {"conn": conn, "path": str(path)}


def _phases(n: int = 1) -> list[dict]:
    return [
        {"title": f"P{i + 1}", "tasks": [{"title": f"T{i + 1}"}]}
        for i in range(n)
    ]


def _make_issue(world, *, phases: int = 1, assignee: str = "") -> tuple[str, list[str]]:
    res = commands.create_issue(
        _cred(DEV),
        project_id=PRJ,
        title="生命周期用例",
        phases=_phases(phases),
        assignee=assignee,
        path=world["path"],
    )
    assert res.ok, res.to_dict()
    issue_id = res.data["issue_id"]
    task_ids = [task["id"] for task in res.data["tasks"]]
    return issue_id, task_ids


def _events(conn, action: str) -> list[dict]:
    rows = conn.execute(
        "SELECT payload_json FROM domain_events WHERE action = ? ORDER BY id", (action,)
    ).fetchall()
    return [json.loads(row["payload_json"] or "{}") for row in rows]


# ══════════════════════════════════════════════════════════════════════
# 1 · 常量 / 纯函数 / schema（迁移 053）
# ══════════════════════════════════════════════════════════════════════


def test_task_states_are_six_with_two_terminal_states():
    assert flow_db.TASK_STATES == (
        "open",
        "assigned",
        "in_progress",
        "resolved",
        "cancelled",
        "refused",
    )
    assert flow_db.TASK_WORK_STATES == ("open", "assigned", "in_progress", "resolved")
    assert flow_db.TASK_TERMINAL_STATUSES == ("cancelled", "refused")
    assert tl.TASK_PENDING_EXCLUDED == ("cancelled",)
    assert set(tl.TASK_STOPPED_STATUSES) == {"cancelled", "refused"}


def test_auto_resolve_switch_normalize_and_read_fallback():
    assert tl.normalize_auto_resolve_on_last_task(True) is True
    assert tl.normalize_auto_resolve_on_last_task(0) is False
    assert tl.normalize_auto_resolve_on_last_task("off") is False
    assert tl.normalize_auto_resolve_on_last_task(" ON ") is True
    with pytest.raises(tl.TaskLifecycleError):
        tl.normalize_auto_resolve_on_last_task("maybe")

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    # 缺列（老库）⇒ 默认 ON
    row = conn.execute("SELECT 'prj-x' AS id").fetchone()
    assert tl.auto_resolve_on_last_task_of(row) is True
    # 脏值 ⇒ 默认 ON；明确 0 ⇒ False
    conn.execute("CREATE TABLE t (auto_resolve_on_last_task TEXT)")
    conn.execute("INSERT INTO t VALUES ('garbage')")
    conn.execute("INSERT INTO t VALUES ('0')")
    rows = conn.execute("SELECT * FROM t").fetchall()
    assert tl.auto_resolve_on_last_task_of(rows[0]) is True
    assert tl.auto_resolve_on_last_task_of(rows[1]) is False


def test_issue_accepts_appended_task_only_outside_terminal_states():
    for status in ("open", "assigned", "in_progress", "resolved", "refused"):
        assert tl.issue_accepts_appended_task(status) is True, status
    for status in ("done", "closed", "archived", "DONE", " Closed "):
        assert tl.issue_accepts_appended_task(status) is False, status


def test_migration_053_adds_project_switch_default_on(world):
    conn = world["conn"]
    columns = {row[1] for row in conn.execute("PRAGMA table_info(projects)")}
    assert "auto_resolve_on_last_task" in columns
    # 夹具显式置了 1；迁移 / 自愈的列默认值必须是 1（ON）
    default_row = conn.execute(
        "SELECT dflt_value FROM pragma_table_info('projects')"
        " WHERE name = 'auto_resolve_on_last_task'"
    ).fetchone()
    assert str(default_row[0]) == "1"
    assert tl.auto_resolve_on_last_task_of(
        conn.execute("SELECT * FROM projects WHERE id = ?", (PRJ,)).fetchone()
    ) is True
    # 自愈幂等：再跑一遍 ensure_schema() 不报错、列还在
    flow_db.ensure_schema()
    flow_db.ensure_schema()
    assert tl.project_auto_resolves(conn, PRJ) is True
    # 未知项目 / 读不到 ⇒ 默认 ON（不抛）
    assert tl.project_auto_resolves(conn, "prj-does-not-exist") is True


def test_create_project_defaults_auto_resolve_on(world):
    """生产默认：``projects.create_project`` 建出来的项目开关为 ON。"""
    created = project_store.create_project(
        "默认开关项目",
        created_by=OWNER,
        project_key="DFLT",
        agent_uid="",
        owner_uid=OWNER,
    )
    assert created.auto_resolve_on_last_task is True
    row = world["conn"].execute(
        "SELECT auto_resolve_on_last_task FROM projects WHERE id = ?", (created.id,)
    ).fetchone()
    assert int(row[0]) == 1


# ══════════════════════════════════════════════════════════════════════
# 2 · 守卫：pending_tasks / refused / all-cancelled
# ══════════════════════════════════════════════════════════════════════


def _set_task_status(world, task_id: str, status: str) -> None:
    conn = world["conn"]
    conn.execute("UPDATE flow_tasks SET status = ? WHERE id = ?", (status, task_id))
    conn.commit()


def test_cancelled_is_excluded_from_pending_and_refused_is_not(world):
    conn = world["conn"]
    issue_id, tasks = _make_issue(world, phases=3)
    _set_task_status(world, tasks[0], "resolved")
    _set_task_status(world, tasks[1], "cancelled")
    _set_task_status(world, tasks[2], "refused")
    pending = gate_store.pending_tasks(conn, issue_id)
    # cancelled 不算未完成；refused 算未完成（阻塞 resolve）
    assert pending == [tasks[2]]
    assert gate_store.refused_tasks(conn, issue_id) == [tasks[2]]
    assert gate_store.cancelled_tasks(conn, issue_id) == [tasks[1]]
    assert gate_store.all_tasks_cancelled(conn, issue_id) is False


def test_require_resolution_ready_raises_tasks_refused(world):
    conn = world["conn"]
    issue_id, tasks = _make_issue(world, phases=1)
    _set_task_status(world, tasks[0], "refused")
    with pytest.raises(gate_store.GateDecisionError) as excinfo:
        gate_store.require_resolution_ready(conn, issue_id)
    assert excinfo.value.code == gate_store.CODE_TASKS_REFUSED
    assert excinfo.value.detail.get("refused_tasks") == [tasks[0]]
    assert conn is not None and gate_results.CODE_TASKS_REFUSED == "tasks_refused"
    proj = gate_store.resolution_projection(conn, issue_id)
    assert proj["refused_tasks"] == [tasks[0]]
    assert proj["ready"] is False


def test_all_cancelled_tasks_never_count_as_success(world):
    conn = world["conn"]
    issue_id, tasks = _make_issue(world, phases=2)
    for task_id in tasks:
        _set_task_status(world, task_id, "cancelled")
    assert gate_store.all_tasks_cancelled(conn, issue_id) is True
    assert gate_store.pending_tasks(conn, issue_id) == []
    with pytest.raises(gate_store.GateDecisionError) as excinfo:
        gate_store.require_resolution_ready(conn, issue_id)
    assert excinfo.value.code == gate_store.CODE_TASKS_ALL_CANCELLED
    proj = gate_store.resolution_projection(conn, issue_id)
    assert proj["all_cancelled"] is True
    assert proj["ready"] is False
    assert set(proj["cancelled_tasks"]) == set(tasks)
    # 手动 resolve 同样被守卫挡住（不是只挡住自动收口）
    conn.execute("UPDATE issues SET status = 'in_progress' WHERE id = ?", (issue_id,))
    conn.commit()
    resolved = commands.transition_issue(
        _cred(MAINT), issue_id=issue_id, action="resolve", path=world["path"]
    )
    assert not resolved.ok
    assert resolved.code == gate_store.CODE_TASKS_ALL_CANCELLED


# ══════════════════════════════════════════════════════════════════════
# 3 · append_task（命令层）
# ══════════════════════════════════════════════════════════════════════


def test_append_task_creates_default_execution_phase_and_allocates_key(world):
    conn = world["conn"]
    issue_id, _ = _make_issue(world, phases=1)
    result = commands.append_task(
        _cred(MAINT), issue_id=issue_id, title="补一条任务", path=world["path"]
    )
    assert result.ok and result.http_status == 201, result.to_dict()
    data = result.data
    assert data["issue_id"] == issue_id
    assert data["reopened"] is False
    assert data["status"] == "open"
    assert data["task_key"].startswith("T-00-")
    phase = conn.execute(
        "SELECT title FROM flow_phases WHERE id = ?", (data["phase_id"],)
    ).fetchone()
    assert phase["title"] == tl.DEFAULT_EXECUTION_PHASE_TITLE
    row = conn.execute(
        "SELECT status, phase_id, issue_id, task_key FROM flow_tasks WHERE id = ?",
        (data["task_id"],),
    ).fetchone()
    assert row["status"] == "open" and row["issue_id"] == issue_id
    assert row["task_key"] == data["task_key"]
    # 事件完整
    payloads = _events(conn, "task.appended")
    assert len(payloads) == 1
    assert payloads[0]["task_id"] == data["task_id"]
    assert payloads[0]["issue_status_before"] == "open"
    assert payloads[0]["issue_reopened"] is False
    # 第二次无 phase 追加：复用同一个 Execution 阶段（不重复建）
    second = commands.append_task(
        _cred(MAINT), issue_id=issue_id, title="再补一条", path=world["path"]
    )
    assert second.ok, second.to_dict()
    assert second.data["phase_id"] == data["phase_id"]


def test_append_task_assignee_depends_on_and_validation(world):
    conn = world["conn"]
    issue_id, tasks = _make_issue(world, phases=1)
    first = commands.append_task(
        _cred(MAINT),
        issue_id=issue_id,
        title="带 assignee 与依赖",
        assignee=DEV,
        depends_on=["T-00-001"],
        path=world["path"],
    )
    assert first.ok, first.to_dict()
    # assignee 非空 ⇒ 直接 assigned；depends_on 按 task_key 解析成规范 id
    assert first.data["status"] == "assigned"
    assert first.data["assignee"] == DEV
    assert first.data["depends_on"] == [tasks[0]]
    dep_edge = conn.execute(
        "SELECT COUNT(*) FROM task_dependencies WHERE task_id = ? AND depends_on = ?",
        (first.data["task_id"], tasks[0]),
    ).fetchone()[0]
    assert dep_edge == 1

    missing_title = commands.append_task(
        _cred(MAINT), issue_id=issue_id, title="  ", path=world["path"]
    )
    assert not missing_title.ok and missing_title.http_status == 400
    assert missing_title.data.get("reason") == "title_required"

    bad_phase = commands.append_task(
        _cred(MAINT), issue_id=issue_id, title="x", phase="no-such-phase", path=world["path"]
    )
    assert not bad_phase.ok and bad_phase.http_status == 400
    assert bad_phase.data.get("reason") == "phase_not_found"

    bad_dep = commands.append_task(
        _cred(MAINT), issue_id=issue_id, title="x", depends_on=["T-99-999"], path=world["path"]
    )
    assert not bad_dep.ok and bad_dep.http_status == 400
    assert bad_dep.data.get("reason") == "depends_on_unknown"


def test_append_task_on_resolved_issue_reopens_and_keeps_history(world):
    conn = world["conn"]
    issue_id, tasks = _make_issue(world, phases=1)
    _set_task_status(world, tasks[0], "resolved")
    conn.execute(
        "UPDATE issues SET status = 'resolved', resolved_at_ms = 1700000000123,"
        " reopen_count = 1 WHERE id = ?",
        (issue_id,),
    )
    conn.commit()
    before = conn.execute("SELECT revision, reopen_count FROM issues WHERE id = ?", (issue_id,)).fetchone()

    result = commands.append_task(
        _cred(MAINT), issue_id=issue_id, title="补充任务", path=world["path"]
    )
    assert result.ok and result.http_status == 201, result.to_dict()
    assert result.data["reopened"] is True
    assert result.data["issue_status"] == "in_progress"

    row = conn.execute(
        "SELECT status, resolved_at_ms, reopen_count, revision FROM issues WHERE id = ?",
        (issue_id,),
    ).fetchone()
    assert row["status"] == "in_progress"
    # 历史 resolved_at_ms **保留**（不改写）
    assert int(row["resolved_at_ms"]) == 1700000000123
    assert int(row["reopen_count"]) == int(before["reopen_count"]) + 1
    assert int(row["revision"]) == int(before["revision"]) + 1

    reopened = _events(conn, "issue.reopened")
    assert len(reopened) == 1
    assert reopened[0]["reason"] == "task_appended"
    assert reopened[0]["from"] == "resolved" and reopened[0]["to"] == "in_progress"
    assert reopened[0]["task_id"] == result.data["task_id"]


@pytest.mark.parametrize("status", ["done", "closed", "archived"])
def test_append_task_rejected_on_terminal_issue(world, status):
    conn = world["conn"]
    issue_id, _ = _make_issue(world, phases=1)
    conn.execute("UPDATE issues SET status = ? WHERE id = ?", (status, issue_id))
    conn.commit()
    result = commands.append_task(
        _cred(MAINT), issue_id=issue_id, title="补一条任务", path=world["path"]
    )
    assert not result.ok and result.http_status == 409
    assert result.code == commands.CODE_ISSUE_TERMINAL
    assert result.data.get("status") == status
    assert result.data.get("hint") == "create_new_issue_with_ref"
    # 一行都没写
    assert conn.execute(
        "SELECT COUNT(*) FROM flow_tasks WHERE issue_id = ?", (issue_id,)
    ).fetchone()[0] == 1


def test_append_task_permissions_assignee_and_maintainer(world):
    conn = world["conn"]
    issue_id, tasks = _make_issue(world, phases=1)
    conn.execute("UPDATE issues SET assignee = ? WHERE id = ?", (DEV, issue_id))
    conn.commit()

    # 当前 Issue Assignee（developer）⇒ own 条件放行
    by_assignee = commands.append_task(
        _cred(DEV), issue_id=issue_id, title="assignee 追加", path=world["path"]
    )
    assert by_assignee.ok, by_assignee.to_dict()
    assert by_assignee.data["authz_action"] == "issue:append_task_own"

    # 无关 developer ⇒ 403 forbidden_role
    denied = commands.append_task(
        _cred(DEV2), issue_id=issue_id, title="路人追加", path=world["path"]
    )
    assert not denied.ok and denied.http_status == 403
    assert denied.code == subjects.CODE_FORBIDDEN_ROLE

    # maintainer 走原动作
    by_maint = commands.append_task(
        _cred(MAINT), issue_id=issue_id, title="maintainer 追加", path=world["path"]
    )
    assert by_maint.ok, by_maint.to_dict()
    assert by_maint.data["authz_action"] == "task:update_status"


def test_append_task_idempotent_replay_creates_one_task(world):
    conn = world["conn"]
    issue_id, _ = _make_issue(world, phases=1)
    first = commands.append_task(
        _cred(MAINT),
        issue_id=issue_id,
        title="幂等追加",
        idempotency_key="idem-append-1",
        path=world["path"],
    )
    assert first.ok, first.to_dict()
    again = commands.append_task(
        _cred(MAINT),
        issue_id=issue_id,
        title="幂等追加",
        idempotency_key="idem-append-1",
        path=world["path"],
    )
    assert again.ok
    assert again.data["task_id"] == first.data["task_id"]
    assert conn.execute(
        "SELECT COUNT(*) FROM flow_tasks WHERE issue_id = ?", (issue_id,)
    ).fetchone()[0] == 2  # 1 建单时 + 1 追加
    assert len(_events(conn, "task.appended")) == 1


# ══════════════════════════════════════════════════════════════════════
# 4 · cancel / refuse（命令层）
# ══════════════════════════════════════════════════════════════════════


def test_cancel_and_refuse_require_reason(world):
    _issue_id, tasks = _make_issue(world, phases=1)
    for fn in (commands.cancel_task, commands.refuse_task):
        result = fn(_cred(MAINT), task_id=tasks[0], reason="   ", path=world["path"])
        assert not result.ok and result.http_status == 400
        assert result.data.get("reason") == "reason_required"


def test_cancel_task_is_terminal_revokes_claim_and_leaves_pending(world):
    conn = world["conn"]
    issue_id, tasks = _make_issue(world, phases=2)
    claimed = commands.claim(
        _cred(DEV), task_id=tasks[0], lease_seconds=120, path=world["path"]
    )
    assert claimed.ok, claimed.to_dict()

    cancelled = commands.cancel_task(
        _cred(MAINT), task_id=tasks[0], reason="范围移除", path=world["path"]
    )
    assert cancelled.ok and cancelled.http_status == 200, cancelled.to_dict()
    assert cancelled.data["status"] == "cancelled"
    assert cancelled.data["previous_status"] in ("open", "assigned", "in_progress")
    assert claimed.data["claim_id"] in cancelled.data["revoked_claims"]

    claim_row = conn.execute(
        "SELECT state, release_reason FROM task_claims WHERE claim_id = ?",
        (claimed.data["claim_id"],),
    ).fetchone()
    assert claim_row["state"] == "revoked"
    assert claim_row["release_reason"] == "task_cancelled"

    payloads = _events(conn, "task.cancelled")
    assert len(payloads) == 1 and payloads[0]["reason"] == "范围移除"
    # 还剩另一个未完成 Task ⇒ 不是全 cancelled
    assert gate_store.pending_tasks(conn, issue_id) == [tasks[1]]
    assert gate_store.all_tasks_cancelled(conn, issue_id) is False
    # 再次取消 / 拒绝 ⇒ 409 task_terminal
    again = commands.cancel_task(
        _cred(MAINT), task_id=tasks[0], reason="再取消", path=world["path"]
    )
    assert not again.ok and again.http_status == 409 and again.code == commands.CODE_TASK_TERMINAL


def test_refuse_task_blocks_issue_resolve_and_is_not_completion(world):
    conn = world["conn"]
    issue_id, tasks = _make_issue(world, phases=1)
    refused = commands.refuse_task(
        _cred(MAINT),
        task_id=tasks[0],
        reason="与架构设计冲突",
        evidence={"conflict": "design-v2", "line": 42},
        path=world["path"],
    )
    assert refused.ok, refused.to_dict()
    assert refused.data["status"] == "refused"
    payloads = _events(conn, "task.refused")
    assert len(payloads) == 1
    assert payloads[0]["evidence"] == {"conflict": "design-v2", "line": 42}

    # refused **不算完成**：仍在 pending、阻塞 resolve
    assert gate_store.pending_tasks(conn, issue_id) == [tasks[0]]
    with pytest.raises(gate_store.GateDecisionError) as excinfo:
        gate_store.require_resolution_ready(conn, issue_id)
    assert excinfo.value.code == gate_store.CODE_TASKS_REFUSED

    conn.execute("UPDATE issues SET status = 'in_progress' WHERE id = ?", (issue_id,))
    conn.commit()
    resolve_attempt = commands.transition_issue(
        _cred(MAINT), issue_id=issue_id, action="resolve", path=world["path"]
    )
    assert not resolve_attempt.ok
    assert resolve_attempt.code == gate_store.CODE_TASKS_REFUSED


def test_terminal_task_cannot_be_claimed_and_resolved_task_cannot_be_stopped(world):
    _issue_id, tasks = _make_issue(world, phases=2)
    refused = commands.refuse_task(
        _cred(MAINT), task_id=tasks[0], reason="拒绝做", path=world["path"]
    )
    assert refused.ok, refused.to_dict()
    claim = commands.claim(
        _cred(DEV), task_id=tasks[0], lease_seconds=120, path=world["path"]
    )
    assert not claim.ok and claim.http_status == 409 and claim.code == commands.CODE_TASK_TERMINAL

    # 已 resolved 的 Task 不能再取消 / 拒绝
    _set_task_status(world, tasks[1], "resolved")
    for fn in (commands.cancel_task, commands.refuse_task):
        result = fn(_cred(MAINT), task_id=tasks[1], reason="晚了一步", path=world["path"])
        assert not result.ok and result.http_status == 409
        assert result.code == commands.CODE_TASK_TERMINAL


def test_task_stop_own_condition_accepts_issue_assignee(world):
    conn = world["conn"]
    issue_id, tasks = _make_issue(world, phases=2)
    conn.execute("UPDATE issues SET assignee = ? WHERE id = ?", (DEV, issue_id))
    conn.commit()
    ok = commands.cancel_task(
        _cred(DEV), task_id=tasks[0], reason="范围移除", path=world["path"]
    )
    assert ok.ok, ok.to_dict()
    assert ok.data["authz_action"] == "task:cancel_own"
    denied = commands.refuse_task(
        _cred(DEV2), task_id=tasks[1], reason="拒绝做", path=world["path"]
    )
    assert not denied.ok and denied.http_status == 403


# ══════════════════════════════════════════════════════════════════════
# 5 · HTTP + auto_resolve_on_last_task
# ══════════════════════════════════════════════════════════════════════

OWNER_A, OWNER_B = "human-h1", "human-h2"
UID_A, UID_B = "uid-a", "uid-b"
STORY = "story-1"
PHASE = "phase-1"
TASK = "task-1"
ARTIFACT = {"kind": "git_commit", "uri": "repo@deadbeef", "sha256": "a" * 64}


@pytest.fixture()
def http_world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _project(w: World, *, auto_resolve: bool) -> None:
    """建项目 + Issue（``in_progress``）+ 1 个 Task（``in_progress``）。"""
    w.add_project(PRJ)
    w._conn.execute(
        "UPDATE projects SET auto_resolve_on_last_task = ? WHERE id = ?",
        (1 if auto_resolve else 0, PRJ),
    )
    w._conn.commit()
    w.add_story(STORY, PRJ, status="in_progress")
    w.add_phase(PHASE, STORY)
    w.add_task(TASK, phase_id=PHASE, story_id=STORY, status="in_progress")


def _token(w: World, uid: str, *, role: str, owner: str, project: str = PRJ) -> str:
    w.bind_agent(uid, owner)
    token = w.mint(uid, label=uid)
    w.add_account(uid, owner_uid=owner)
    w.add_member(uid, role, project_id=project)
    return token


def _call(w: World, method: str, target: str, *, token=None, body=None, headers=None):
    merged = dict(headers or {})
    if token is not None:
        merged["Authorization"] = f"Bearer {token}"
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload:
        merged["Content-Type"] = "application/json"
    return w.app.handle(method, target, merged, payload)


def _resolve_last_task(w: World, dev: str, reviewer: str, *, task_id: str = TASK) -> dict:
    """领取 → 开跑 → 交付 → 独立验收 → 判 pass（返回 verdict 响应体）。"""
    claim = _call(
        w, "POST", f"/v1/tasks/{task_id}/claims", token=dev, body={"lease_seconds": 120}
    )
    assert claim.status == 201, claim.payload
    run = _call(
        w,
        "POST",
        f"/v1/claims/{claim.payload['claim_id']}/runs",
        token=dev,
        body={"fence": claim.payload["fence"], "branch": f"task/{task_id}"},
    )
    assert run.status == 201, run.payload
    delivery = _call(
        w,
        "POST",
        f"/v1/tasks/{task_id}/deliveries",
        token=dev,
        body={"fence": claim.payload["fence"], "artifacts": [dict(ARTIFACT)]},
    )
    assert delivery.status == 201, delivery.payload
    acceptance = _call(
        w,
        "POST",
        f"/v1/deliveries/{delivery.payload['delivery_id']}/acceptances",
        token=reviewer,
        body={"assignee_uid": UID_B, "criteria_version": "v1"},
    )
    assert acceptance.status == 201, acceptance.payload
    verdict = _call(
        w,
        "POST",
        f"/v1/acceptances/{acceptance.payload['acceptance_id']}/verdict",
        token=reviewer,
        body={"verdict": "pass"},
    )
    assert verdict.status == 200, verdict.payload
    return verdict.payload


def test_auto_resolve_on_last_task_default_on_triggers_system_resolve(http_world):
    w = http_world
    _project(w, auto_resolve=True)
    dev = _token(w, UID_A, role="developer", owner=OWNER_A)
    reviewer = _token(w, UID_B, role="maintainer", owner=OWNER_B)

    verdict = _resolve_last_task(w, dev, reviewer)
    assert verdict["task_status"] == "resolved"
    assert verdict["auto_resolved"] is True

    issue = w._conn.execute("SELECT status, resolved_at_ms FROM issues WHERE id = ?", (STORY,)).fetchone()
    assert issue["status"] == "resolved"
    assert int(issue["resolved_at_ms"] or 0) > 0

    row = w._conn.execute(
        "SELECT actor_uid, payload_json FROM domain_events WHERE action = 'issue.resolved'"
        " ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert row["actor_uid"] == "system"
    payload = json.loads(row["payload_json"])
    assert payload["actor"] == "system"
    assert payload["reason"] == "auto_resolve_on_last_task"
    assert payload["task_id"] == TASK


def test_auto_resolve_off_keeps_issue_in_progress(http_world):
    w = http_world
    _project(w, auto_resolve=False)
    dev = _token(w, UID_A, role="developer", owner=OWNER_A)
    reviewer = _token(w, UID_B, role="maintainer", owner=OWNER_B)

    verdict = _resolve_last_task(w, dev, reviewer)
    assert verdict["task_status"] == "resolved"
    assert verdict["auto_resolved"] is False
    assert verdict["auto_resolve_skipped"] == "switch_off"
    issue = w._conn.execute("SELECT status FROM issues WHERE id = ?", (STORY,)).fetchone()
    assert issue["status"] == "in_progress"
    assert w._conn.execute(
        "SELECT COUNT(*) FROM domain_events WHERE action = 'issue.resolved'"
    ).fetchone()[0] == 0


def test_auto_resolve_blocked_by_remaining_task_stays_in_progress(http_world):
    w = http_world
    _project(w, auto_resolve=True)
    w.add_task("task-2", phase_id=PHASE, story_id=STORY, status="open", sequence=2)
    dev = _token(w, UID_A, role="developer", owner=OWNER_A)
    reviewer = _token(w, UID_B, role="maintainer", owner=OWNER_B)

    verdict = _resolve_last_task(w, dev, reviewer, task_id=TASK)
    assert verdict["task_status"] == "resolved"
    assert verdict["auto_resolved"] is False
    assert verdict["auto_resolve_skipped"] == gate_store.CODE_TASKS_NOT_RESOLVED
    issue = w._conn.execute("SELECT status FROM issues WHERE id = ?", (STORY,)).fetchone()
    assert issue["status"] == "in_progress"


def test_http_append_cancel_refuse_roundtrip(http_world):
    w = http_world
    _project(w, auto_resolve=True)
    maint = _token(w, UID_A, role="maintainer", owner=OWNER_A)

    # 追加 Task（无 phase ⇒ 默认 Execution 阶段）
    appended = _call(
        w,
        "POST",
        f"/v1/issues/{STORY}/tasks",
        token=maint,
        body={"title": "补一条任务", "assignee": UID_A},
        headers={"Idempotency-Key": "idem-http-append"},
    )
    assert appended.status == 201, appended.payload
    new_task = appended.payload["task_id"]
    assert appended.payload["task_key"].startswith("T-00-")
    assert appended.payload["status"] == "assigned"
    assert appended.payload["reopened"] is False

    # 同 Idempotency-Key 重放 ⇒ 同一条
    replay = _call(
        w,
        "POST",
        f"/v1/issues/{STORY}/tasks",
        token=maint,
        body={"title": "补一条任务", "assignee": UID_A},
        headers={"Idempotency-Key": "idem-http-append"},
    )
    assert replay.status == 201 and replay.payload["task_id"] == new_task

    # 未知字段 ⇒ 400
    bad = _call(
        w,
        "POST",
        f"/v1/issues/{STORY}/tasks",
        token=maint,
        body={"title": "x", "sneaky": 1},
        headers={"Idempotency-Key": "idem-http-append-bad"},
    )
    assert bad.status == 400 and bad.payload["details"]["reason"] == "unknown_body_field"

    # 取消
    cancelled = _call(
        w,
        "POST",
        f"/v1/tasks/{new_task}/cancel",
        token=maint,
        body={"reason": "需求取消了"},
        headers={"Idempotency-Key": "idem-http-cancel"},
    )
    assert cancelled.status == 200, cancelled.payload
    assert cancelled.payload["status"] == "cancelled"

    # 拒绝（另一个 task）
    refused = _call(
        w,
        "POST",
        f"/v1/tasks/{TASK}/refuse",
        token=maint,
        body={"reason": "与架构冲突", "evidence": {"conflict": "a"}},
        headers={"Idempotency-Key": "idem-http-refuse"},
    )
    assert refused.status == 200, refused.payload
    assert refused.payload["status"] == "refused"

    # 缺 reason ⇒ 400 reason_required
    no_reason = _call(
        w,
        "POST",
        f"/v1/tasks/{TASK}/cancel",
        token=maint,
        body={},
        headers={"Idempotency-Key": "idem-http-cancel-2"},
    )
    assert no_reason.status == 400
    assert no_reason.payload["details"]["reason"] == "reason_required"

    # 终态 Issue 追加 ⇒ 409 issue_terminal
    w._conn.execute("UPDATE issues SET status = 'done' WHERE id = ?", (STORY,))
    w._conn.commit()
    terminal = _call(
        w,
        "POST",
        f"/v1/issues/{STORY}/tasks",
        token=maint,
        body={"title": "晚了"},
        headers={"Idempotency-Key": "idem-http-append-terminal"},
    )
    assert terminal.status == 409
    assert terminal.payload["code"] == "issue_terminal"


def test_http_task_settings_fifth_field_and_project_read_expose_switch(http_world):
    w = http_world
    _project(w, auto_resolve=True)
    maint = _token(w, UID_A, role="maintainer", owner=OWNER_A)

    patched = _call(
        w,
        "PATCH",
        f"/v1/projects/{PRJ}/task-settings",
        token=maint,
        body={"auto_resolve_on_last_task": False},
        headers={"Idempotency-Key": "idem-http-ts-1"},
    )
    assert patched.status == 200, patched.payload
    assert patched.payload["auto_resolve_on_last_task"] is False
    assert patched.payload["changed"] is True
    row = w._conn.execute(
        "SELECT payload_json FROM domain_events WHERE action = 'project.task_settings_changed'"
        " ORDER BY id DESC LIMIT 1"
    ).fetchone()
    payload = json.loads(row["payload_json"])
    assert payload["from"]["auto_resolve_on_last_task"] == 1
    assert payload["to"]["auto_resolve_on_last_task"] == 0

    listed = _call(w, "GET", "/v1/projects", token=maint)
    assert listed.status == 200, listed.payload
    items = listed.payload.get("items") or listed.payload.get("projects") or []
    assert items and items[0]["auto_resolve_on_last_task"] is False


# ══════════════════════════════════════════════════════════════════════
# 6 · progress 路径完成 Task 对齐验收路径（0.4.2 · #311）
# ══════════════════════════════════════════════════════════════════════

def _issue_in_progress(world, *, tasks: int = 1) -> tuple[str, list[str]]:
    """建 Issue（``n`` 个 Task）并 ``commands.start`` 推到 ``in_progress``。"""
    res = commands.create_issue(
        _cred(DEV),
        project_id=PRJ,
        title="progress 收口用例",
        phases=[{"title": "P1", "tasks": [{"title": f"T{i + 1}"} for i in range(tasks)]}],
        path=world["path"],
    )
    assert res.ok, res.to_dict()
    issue_id = res.data["issue_id"]
    task_ids = [t["id"] for t in res.data["tasks"]]
    started = commands.start(_cred(MAINT), story_id=issue_id, path=world["path"])
    assert started.ok, started.to_dict()
    assert started.data["status"] == "in_progress"
    return issue_id, task_ids


def _event_rows(conn, action: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT actor_uid, resource_type, resource_id, payload_json FROM domain_events"
        " WHERE action = ? ORDER BY id",
        (action,),
    ).fetchall()


def test_progress_done_last_task_auto_resolves_issue_and_emits_events(world):
    """progress 完成最后一个 Task ⇒ 写 resolved + task.resolved + 系统收口 Issue。"""
    conn = world["conn"]
    issue_id, task_ids = _issue_in_progress(world, tasks=1)
    task_id = task_ids[0]

    report = flow_db.write_progress_log(
        story_id=issue_id,
        task_id=task_id,
        status="done",
        summary="最后一条任务做完了",
        actor_uid="agent-a",
        actor_kind="agent",
    )

    assert report.checkpoint_status == "ok"
    assert report.auto_resolved is True
    assert report.auto_resolve_skipped == ""

    task_row = conn.execute(
        "SELECT status, completed_at, revision FROM flow_tasks WHERE id = ?", (task_id,)
    ).fetchone()
    assert task_row["status"] == "resolved"
    assert task_row["completed_at"]
    issue_row = conn.execute(
        "SELECT status, resolved_at_ms FROM issues WHERE id = ?", (issue_id,)
    ).fetchone()
    assert issue_row["status"] == "resolved"
    assert int(issue_row["resolved_at_ms"] or 0) > 0

    # ① Task 完成事件：task.resolved（resource=task；actor=汇报者；payload 可追溯）
    task_events = _event_rows(conn, "task.resolved")
    assert len(task_events) == 1
    assert task_events[0]["resource_type"] == "task"
    assert task_events[0]["resource_id"] == task_id
    assert task_events[0]["actor_uid"] == "agent-a"
    task_payload = json.loads(task_events[0]["payload_json"])
    assert task_payload["task_id"] == task_id
    assert task_payload["issue_id"] == issue_id
    assert task_payload["from"] == "open"
    assert task_payload["to"] == "resolved"
    assert task_payload["source"] == "progress"
    assert task_payload["report_id"] == report.report_id

    # ② Issue 自动收口：与验收路径同语义（system actor + reason）
    issue_events = _event_rows(conn, "issue.resolved")
    assert len(issue_events) == 1
    assert issue_events[0]["actor_uid"] == "system"
    issue_payload = json.loads(issue_events[0]["payload_json"])
    assert issue_payload["actor"] == "system"
    assert issue_payload["reason"] == "auto_resolve_on_last_task"
    assert issue_payload["task_id"] == task_id


def test_progress_done_switch_off_keeps_issue_in_progress(world):
    """开关 OFF ⇒ Task 照样完成 + 发事件，但 Issue 保持 ``in_progress``。"""
    conn = world["conn"]
    conn.execute("UPDATE projects SET auto_resolve_on_last_task = 0 WHERE id = ?", (PRJ,))
    conn.commit()
    issue_id, task_ids = _issue_in_progress(world, tasks=1)

    report = flow_db.write_progress_log(
        story_id=issue_id,
        task_id=task_ids[0],
        status="done",
        summary="开关关着",
    )

    assert report.auto_resolved is False
    assert report.auto_resolve_skipped == "switch_off"
    assert conn.execute(
        "SELECT status FROM flow_tasks WHERE id = ?", (task_ids[0],)
    ).fetchone()["status"] == "resolved"
    assert conn.execute(
        "SELECT status FROM issues WHERE id = ?", (issue_id,)
    ).fetchone()["status"] == "in_progress"
    assert len(_event_rows(conn, "task.resolved")) == 1
    assert len(_event_rows(conn, "issue.resolved")) == 0


def test_progress_done_non_last_task_does_not_auto_resolve(world):
    """非最后一条 Task:只完成自己,不提前收口;全部完成后才收口。"""
    conn = world["conn"]
    issue_id, task_ids = _issue_in_progress(world, tasks=2)
    first, second = task_ids

    report = flow_db.write_progress_log(
        story_id=issue_id, task_id=first, status="done", summary="先做第一条"
    )
    assert report.auto_resolved is False
    assert report.auto_resolve_skipped == gate_store.CODE_TASKS_NOT_RESOLVED
    assert conn.execute(
        "SELECT status FROM issues WHERE id = ?", (issue_id,)
    ).fetchone()["status"] == "in_progress"
    assert len(_event_rows(conn, "task.resolved")) == 1
    assert len(_event_rows(conn, "issue.resolved")) == 0

    final = flow_db.write_progress_log(
        story_id=issue_id, task_id=second, status="done", summary="最后一条也做完"
    )
    assert final.auto_resolved is True
    assert conn.execute(
        "SELECT status FROM issues WHERE id = ?", (issue_id,)
    ).fetchone()["status"] == "resolved"
    assert len(_event_rows(conn, "task.resolved")) == 2
    assert len(_event_rows(conn, "issue.resolved")) == 1


def test_progress_tool_path_reports_auto_resolve_and_actor(world):
    """工具入口 story_flow(progress, done) 走同一条收口,响应字段向后兼容。"""
    conn = world["conn"]
    issue_id, task_ids = _issue_in_progress(world, tasks=1)
    from shepherd.tools import story_flow as story_flow_tool

    old_profile = getattr(story_flow_tool, "_PROFILE", "")
    story_flow_tool.set_profile("agent-a")
    try:
        data = json.loads(
            asyncio.run(
                story_flow_tool.progress_handler(
                    story_id=issue_id,
                    task_id=task_ids[0],
                    status="done",
                    summary="工具路径完成",
                )
            )
        )
    finally:
        story_flow_tool.set_profile(old_profile)

    assert data["task_current_status"] == "resolved"
    assert data["auto_resolved"] is True
    assert data["auto_resolve_skipped"] == ""
    # 既有字段保持兼容（一个不少、名字不变）
    for key in ("report_id", "task_id", "status", "checkpoint_status"):
        assert key in data
    events = _event_rows(conn, "task.resolved")
    assert len(events) == 1
    assert events[0]["actor_uid"] == "agent-a"
    assert conn.execute(
        "SELECT status FROM issues WHERE id = ?", (issue_id,)
    ).fetchone()["status"] == "resolved"


def test_progress_done_after_acceptance_resolve_does_not_double_fire(http_world, monkeypatch):
    """验收路径已自动收口过 ⇒ progress 再报 done 不重复发 issue.resolved / task.resolved。"""
    w = http_world
    _project(w, auto_resolve=True)
    monkeypatch.setattr(flow_db, "DB_PATH", w.db_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", w.db_path)
    dev = _token(w, UID_A, role="developer", owner=OWNER_A)
    reviewer = _token(w, UID_B, role="maintainer", owner=OWNER_B)

    verdict = _resolve_last_task(w, dev, reviewer)
    assert verdict["auto_resolved"] is True
    assert w._conn.execute(
        "SELECT COUNT(*) FROM domain_events WHERE action = 'issue.resolved'"
    ).fetchone()[0] == 1

    report = flow_db.write_progress_log(
        story_id=STORY, task_id=TASK, status="done", summary="验收之后再报一次"
    )
    assert report.checkpoint_status == "ok"
    assert report.auto_resolved is False
    assert report.auto_resolve_skipped == ""
    assert w._conn.execute(
        "SELECT COUNT(*) FROM domain_events WHERE action = 'issue.resolved'"
    ).fetchone()[0] == 1
    assert w._conn.execute(
        "SELECT COUNT(*) FROM domain_events WHERE action = 'task.resolved'"
    ).fetchone()[0] == 0


def test_progress_in_progress_report_emits_no_completion_events(world):
    """非完成态报告：不发 task.resolved、不碰 Issue 状态（既有行为不变）。"""
    conn = world["conn"]
    issue_id, task_ids = _issue_in_progress(world, tasks=1)

    report = flow_db.write_progress_log(
        story_id=issue_id, task_id=task_ids[0], status="in_progress", summary="还在做"
    )

    assert report.auto_resolved is False
    assert report.auto_resolve_skipped == ""
    assert conn.execute(
        "SELECT status FROM flow_tasks WHERE id = ?", (task_ids[0],)
    ).fetchone()["status"] == "in_progress"
    assert conn.execute(
        "SELECT status FROM issues WHERE id = ?", (issue_id,)
    ).fetchone()["status"] == "in_progress"
    assert _event_rows(conn, "task.resolved") == []
    assert _event_rows(conn, "issue.resolved") == []
