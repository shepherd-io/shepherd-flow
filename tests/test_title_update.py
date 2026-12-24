"""Task / Phase 标题可编辑（0.5.3 · #401）—— 命令层与 HTTP 层同一套边界。

钉住的判据（每条都是「错了就会静默改错 / 静默覆盖别人改动 / 悄悄放权」的那一类）：

1. 改得动且只改 ``title``：``revision + 1``、``task_key`` / ``status`` / ``assignee``
   一字不动、``domain_events`` 落一条 ``task.updated`` / ``phase.updated``
   （``old_title`` / ``new_title`` / ``actor_uid`` / ``source`` 齐全）。
2. 同值 ⇒ 200 ``changed=false``：不涨 ``revision``、不写事件。
3. 400 家族（**在鉴权之前**）：空 / 纯空白 ⇒ ``title_required``；> 200 ⇒
   ``title_too_long``（带 ``max_length=200``）；非字符串 ⇒ ``title_not_string``；
   HTTP 层再加：缺 body 字段 ⇒ ``title_required``、未知字段 ⇒ ``unknown_body_field``
   （``status`` / ``assignee`` / ``task_key`` 不走这里）、``null`` ⇒ ``null_not_allowed``。
4. 乐观锁：stale ``expected_revision`` ⇒ 409 ``version_conflict`` + ``current_revision``
   （Task 用既有 ``flow_tasks.revision``，Phase 用 061 新增的 ``flow_phases.revision``）。
5. 权限：Task = 维护者（``task:update_status``）**或** own 条件层（``task:update_own``：
   该 Task 的 assignee / Issue 经办人 / 活跃 claim 持有者）；Phase = ``issue:update``
   （developer 并集「Issue 创建者本人」，与 ``update_issue`` 逐字同判）。
   条件不过 ⇒ 403 ``forbidden_role``；局外人 ⇒ 403 ``forbidden_project``。
6. HTTP 传输层：``Idempotency-Key`` 与 ``If-Match`` 必填；同一把幂等键重放只落一条事件。
7. Phase 版本列（061）：新阶段 revision=1；老库缺列 ⇒ 运行时自愈补列（默认 1）；
   迁移 ``061_phase_revision.sql`` 重复应用幂等（列已在不 duplicate column）。
"""

from __future__ import annotations

import json
import sqlite3
import uuid

import pytest

import _flow_foundation_db as fx
from shepherd.flow import commands
from shepherd.flow import db as flow_db
from shepherd.flow import subjects as flow_subjects
from shepherd.migration_runner import MigrationRunner


PRJ = "prj-title"
OWNER = "human-h1"
MAINT = "agent-maint"  # maintainer ⇒ 走 task:update_status 维护者档
DEV = "agent-dev"      # developer，且是 task1 的 assignee
DEV2 = "agent-dev2"    # developer，不是任何 Task 的 assignee
REP = "agent-rep"      # reporter
OUT = "agent-out"      # 非本项目成员


def _cred(uid: str) -> flow_subjects.Credential:
    return flow_subjects.Credential(
        uid=uid, key_label=f"k-{uid}", authz_revision=1, owner_uid=OWNER
    )


def _acct(uid: str) -> flow_subjects.Account:
    return flow_subjects.Account(uid=uid, kind="agent", status="active", source="tool")


def _events(
    conn: sqlite3.Connection, resource_type: str, resource_id: str, action: str
) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT action, actor_uid, payload_json, before_rev, after_rev, request_id"
            " FROM domain_events WHERE resource_type = ? AND resource_id = ? AND action = ?"
            " ORDER BY id",
            (resource_type, resource_id, action),
        ).fetchall()
    )


def _task_row(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM flow_tasks WHERE id = ?", (task_id,)).fetchone()
    assert row is not None
    return row


def _phase_row(conn: sqlite3.Connection, phase_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM flow_phases WHERE id = ?", (phase_id,)).fetchone()
    assert row is not None
    return row


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """一个项目 + 四个主体 + 一条带两阶段/两任务的 Issue（由 DEV 创建）。"""
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "identity.db"))
    path = tmp_path / "title.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    for uid in (MAINT, DEV, DEV2, REP, OUT):
        fx.add_account(conn, uid, owner_uid=OWNER)
        fx.bind_agent(uid, OWNER)
    fx.add_account(conn, OWNER, kind="human")
    fx.add_member(conn, MAINT, "maintainer", project_id=PRJ)
    fx.add_member(conn, DEV, "developer", project_id=PRJ)
    fx.add_member(conn, DEV2, "developer", project_id=PRJ)
    fx.add_member(conn, REP, "reporter", project_id=PRJ)
    fx.add_member(conn, OWNER, "owner", project_id=PRJ)

    made = commands.create_issue(
        _cred(DEV),
        project_id=PRJ,
        title="原始标题",
        phases=[
            {"title": "阶段一", "tasks": [{"title": "旧任务", "assignee": DEV}]},
            {"title": "阶段二", "tasks": [{"title": "另一个任务"}]},
        ],
        path=str(path),
    )
    assert made.ok, made
    issue_id = made.data["issue_id"]

    # REP 自己建的一条 Issue（测 Phase 的「创建者本人」并集）
    reps = commands.create_issue(
        _cred(REP),
        project_id=PRJ,
        title="reporter 的单",
        phases=[{"title": "reporter 的阶段", "tasks": [{"title": "reporter 的任务"}]}],
        path=str(path),
    )
    assert reps.ok, reps

    phases = conn.execute(
        "SELECT id, title FROM flow_phases WHERE issue_id = ? ORDER BY sequence", (issue_id,)
    ).fetchall()
    # 两个 Task 各属一个阶段、sequence 都是 1 ⇒ 必须按「阶段序号、任务序号」定序
    # （与读面 get_issue 的 ORDER BY p.sequence, t.sequence, t.id 同口径）
    tasks = conn.execute(
        "SELECT t.id, t.title, t.task_key FROM flow_tasks t"
        " JOIN flow_phases p ON p.id = t.phase_id"
        " WHERE t.issue_id = ? ORDER BY p.sequence, t.sequence, t.id",
        (issue_id,),
    ).fetchall()
    rep_phase = conn.execute(
        "SELECT id FROM flow_phases WHERE issue_id = ?", (reps.data["issue_id"],)
    ).fetchone()

    class W:
        pass

    W.db = str(path)
    W.conn = conn
    W.issue_id = issue_id
    W.phase1 = str(phases[0]["id"])
    W.phase2 = str(phases[1]["id"])
    W.task1 = str(tasks[0]["id"])          # assignee = DEV
    W.task2 = str(tasks[1]["id"])          # 无 assignee
    W.task1_key = str(tasks[0]["task_key"] or "")
    W.rep_issue_id = reps.data["issue_id"]
    W.rep_phase = str(rep_phase["id"])

    yield W
    conn.close()


# ── Task：改得动、涨版本、写对事件 ─────────────────────────────────────


def test_task_title_update_bumps_revision_and_emits_event(world):
    before = _task_row(world.conn, world.task1)
    old_rev = int(before["revision"] or 0)
    old_key = str(before["task_key"] or "")
    old_status = str(before["status"])
    old_assignee = str(before["assignee"])

    result = commands.update_task_title(
        _cred(MAINT),
        task_id=world.task1,
        title="  新任务名  ",                 # trim 后再落库
        expected_revision=old_rev,
        source="api",
        request_id="req-task-1",
        path=world.db,
        account=_acct(MAINT),
    )

    assert result.ok, result
    assert result.http_status == 200
    assert result.data["changed"] is True
    assert result.data["title"] == "新任务名"
    assert result.data["revision"] == old_rev + 1
    assert result.data["task_id"] == world.task1
    assert result.data["issue_id"] == world.issue_id
    # 维护者档命中的是原动作（不因改 title 新开第二个维护者动作名）
    assert result.data["authz_action"] == "task:update_status"

    after = _task_row(world.conn, world.task1)
    assert str(after["title"]) == "新任务名"
    assert int(after["revision"] or 0) == old_rev + 1
    assert str(after["task_key"] or "") == old_key        # 编号不动
    assert str(after["status"]) == old_status             # 状态不动
    assert str(after["assignee"]) == old_assignee         # 责任人不在这里改

    events = _events(world.conn, "task", world.task1, "task.updated")
    assert len(events) == 1
    event = events[0]
    assert str(event["actor_uid"]) == MAINT
    assert int(event["before_rev"] or 0) == old_rev
    assert int(event["after_rev"] or 0) == old_rev + 1
    assert str(event["request_id"]) == "req-task-1"
    payload = json.loads(str(event["payload_json"]))
    assert payload["old_title"] == "旧任务"
    assert payload["new_title"] == "新任务名"
    assert payload["actor_uid"] == MAINT
    assert payload["source"] == "api"
    assert payload["authz_action"] == "task:update_status"


def test_task_title_same_value_is_noop(world):
    before = _task_row(world.conn, world.task1)
    rev = int(before["revision"] or 0)
    result = commands.update_task_title(
        _cred(MAINT),
        task_id=world.task1,
        title=str(before["title"]),       # 同值
        expected_revision=rev,
        path=world.db,
        account=_acct(MAINT),
    )
    assert result.ok, result
    assert result.data["changed"] is False
    assert result.data["revision"] == rev
    after = _task_row(world.conn, world.task1)
    assert int(after["revision"] or 0) == rev
    assert _events(world.conn, "task", world.task1, "task.updated") == []


def test_task_title_shape_rejections_write_nothing(world):
    before = _task_row(world.conn, world.task1)
    cases = [
        ("", "title_required"),
        ("   ", "title_required"),
        ("x" * 201, "title_too_long"),
        (42, "title_not_string"),
    ]
    for bad, reason in cases:
        result = commands.update_task_title(
            _cred(MAINT),
            task_id=world.task1,
            title=bad,  # type: ignore[arg-type]
            path=world.db,
            account=_acct(MAINT),
        )
        assert not result.ok, (bad, result)
        assert result.http_status == 400
        assert result.code == commands.CODE_INVALID_ARGUMENT
        assert result.data.get("reason") == reason, bad
        if reason == "title_too_long":
            assert result.data.get("max_length") == 200
    after = _task_row(world.conn, world.task1)
    assert str(after["title"]) == str(before["title"])
    assert int(after["revision"] or 0) == int(before["revision"] or 0)
    assert _events(world.conn, "task", world.task1, "task.updated") == []

    # 边界：正好 200 字符要接受（与 create_issue / update_issue 同一口径）
    exact = "题" * 200
    ok = commands.update_task_title(
        _cred(MAINT), task_id=world.task1, title=exact, path=world.db, account=_acct(OWNER)
    )
    assert ok.ok, ok
    assert ok.data["title"] == exact


def test_task_title_stale_revision_conflicts(world):
    current = int(_task_row(world.conn, world.task1)["revision"] or 0)
    result = commands.update_task_title(
        _cred(MAINT),
        task_id=world.task1,
        title="抢跑的标题",
        expected_revision=current + 5,
        path=world.db,
        account=_acct(MAINT),
    )
    assert not result.ok
    assert result.http_status == 409
    assert result.code == commands.CODE_VERSION_CONFLICT
    assert result.data.get("current_revision") == current
    assert str(_task_row(world.conn, world.task1)["title"]) == "旧任务"
    assert _events(world.conn, "task", world.task1, "task.updated") == []


def test_task_title_missing_task_is_404_and_task_key_is_accepted(world):
    missing = commands.update_task_title(
        _cred(MAINT), task_id="task-nope", title="x", path=world.db, account=_acct(OWNER)
    )
    assert not missing.ok
    assert missing.http_status == 404
    assert missing.code == commands.CODE_TASK_NOT_FOUND

    assert world.task1_key, "夹具项目应发了 task_key（052 默认 auto）"
    by_key = commands.update_task_title(
        _cred(MAINT),
        task_id=world.task1_key,
        title="按 task_key 改",
        path=world.db,
        account=_acct(MAINT),
    )
    assert by_key.ok, by_key
    assert str(_task_row(world.conn, world.task1)["title"]) == "按 task_key 改"


# ── Task 权限：维护者档 / own 条件层 ───────────────────────────────────


def test_task_title_own_condition_allows_task_assignee(world):
    """developer + 是该 Task 的 assignee ⇒ 改字放行（authz_action=task:update_own）。"""
    result = commands.update_task_title(
        _cred(DEV),
        task_id=world.task1,
        title="自己改自己那句",
        expected_revision=int(_task_row(world.conn, world.task1)["revision"] or 0),
        path=world.db,
        account=_acct(DEV),
    )
    assert result.ok, result
    assert result.data["authz_action"] == "task:update_own"
    events = _events(world.conn, "task", world.task1, "task.updated")
    assert len(events) == 1
    assert json.loads(str(events[0]["payload_json"]))["authz_action"] == "task:update_own"


def test_task_title_own_condition_denies_unrelated_developer(world):
    result = commands.update_task_title(
        _cred(DEV2),
        task_id=world.task1,
        title="别人的活我来改",
        path=world.db,
        account=_acct(DEV2),
    )
    assert not result.ok
    assert result.http_status == 403
    assert result.code == flow_subjects.CODE_FORBIDDEN_ROLE
    assert str(_task_row(world.conn, world.task1)["title"]) == "旧任务"
    assert _events(world.conn, "task", world.task1, "task.updated") == []


def test_task_title_own_condition_allows_issue_assignee(world):
    world.conn.execute("UPDATE issues SET assignee = ? WHERE id = ?", (DEV2, world.issue_id))
    world.conn.commit()
    result = commands.update_task_title(
        _cred(DEV2),
        task_id=world.task2,                 # DEV2 不是它 assignee，但他是 Issue 经办人
        title="经办人改标题",
        path=world.db,
        account=_acct(DEV2),
    )
    assert result.ok, result
    assert result.data["authz_action"] == "task:update_own"


def test_task_title_own_condition_allows_active_claim_holder(world):
    world.conn.execute(
        "INSERT INTO task_claims (claim_id, task_id, uid, fence, state,"
        " lease_expires_at_ms, created_at_ms) VALUES (?, ?, ?, 1, 'active', ?, ?)",
        (f"claim-{uuid.uuid4().hex[:8]}", world.task2, DEV2, 9_999_999_999_999, 1),
    )
    world.conn.commit()
    result = commands.update_task_title(
        _cred(DEV2),
        task_id=world.task2,
        title="持 claim 的人改标题",
        path=world.db,
        account=_acct(DEV2),
    )
    assert result.ok, result
    assert result.data["authz_action"] == "task:update_own"


def test_task_title_outsider_and_anonymous_are_rejected(world):
    outsider = commands.update_task_title(
        _cred(OUT), task_id=world.task1, title="局外人", path=world.db, account=_acct(OUT)
    )
    assert not outsider.ok
    assert outsider.http_status == 403
    # 非成员：授权级先拒（没授过任何 self 作用域 ⇒ grant_missing）或角色级拒
    # ⇒ forbidden_project；两档都是 403，都不泄露项目存在性
    assert outsider.code in (
        flow_subjects.CODE_GRANT_MISSING,
        flow_subjects.CODE_FORBIDDEN_PROJECT,
    )

    anonymous = commands.update_task_title(
        None, task_id=world.task1, title="匿名改", path=world.db
    )
    assert not anonymous.ok
    assert anonymous.http_status in (401, 403)
    assert str(_task_row(world.conn, world.task1)["title"]) == "旧任务"


# ── Phase：改得动、涨版本、写对事件、权限同 issue:update ───────────────


def test_phase_title_update_bumps_revision_and_emits_event(world):
    before = _phase_row(world.conn, world.phase1)
    old_rev = int(before["revision"] or 0)
    assert old_rev == 1                              # 061 建列默认值
    old_issue = str(before["issue_id"])
    old_seq = int(before["sequence"] or 0)

    result = commands.update_phase_title(
        _cred(DEV2),                                 # developer（不是创建者）⇒ 走 issue:update
        phase_id=world.phase1,
        title="新阶段名",
        expected_revision=old_rev,
        source="api",
        request_id="req-phase-1",
        path=world.db,
        account=_acct(DEV2),
    )

    assert result.ok, result
    assert result.data["changed"] is True
    assert result.data["title"] == "新阶段名"
    assert result.data["revision"] == old_rev + 1
    assert result.data["phase_id"] == world.phase1
    assert result.data["issue_id"] == world.issue_id

    after = _phase_row(world.conn, world.phase1)
    assert str(after["title"]) == "新阶段名"
    assert int(after["revision"] or 0) == old_rev + 1
    assert str(after["issue_id"]) == old_issue
    assert int(after["sequence"] or 0) == old_seq

    events = _events(world.conn, "phase", world.phase1, "phase.updated")
    assert len(events) == 1
    event = events[0]
    assert str(event["actor_uid"]) == DEV2
    assert int(event["before_rev"] or 0) == old_rev
    assert int(event["after_rev"] or 0) == old_rev + 1
    payload = json.loads(str(event["payload_json"]))
    assert payload["old_title"] == "阶段一"
    assert payload["new_title"] == "新阶段名"
    assert payload["actor_uid"] == DEV2
    assert payload["source"] == "api"
    assert payload["authz_action"] == "issue:update"


def test_phase_title_same_value_is_noop_and_shape_is_400(world):
    before = _phase_row(world.conn, world.phase1)
    rev = int(before["revision"] or 0)

    same = commands.update_phase_title(
        _cred(DEV2),
        phase_id=world.phase1,
        title=str(before["title"]),
        expected_revision=rev,
        path=world.db,
        account=_acct(DEV2),
    )
    assert same.ok, same
    assert same.data["changed"] is False
    assert same.data["revision"] == rev
    assert _events(world.conn, "phase", world.phase1, "phase.updated") == []

    for bad, reason in (("", "title_required"), ("  ", "title_required"),
                        ("x" * 201, "title_too_long")):
        result = commands.update_phase_title(
            _cred(DEV2),
            phase_id=world.phase1,
            title=bad,
            path=world.db,
            account=_acct(DEV2),
        )
        assert not result.ok, (bad, result)
        assert result.http_status == 400
        assert result.data.get("reason") == reason
    assert _phase_row(world.conn, world.phase1)["revision"] == rev
    assert _events(world.conn, "phase", world.phase1, "phase.updated") == []


def test_phase_title_stale_revision_conflicts_and_missing_is_404(world):
    current = int(_phase_row(world.conn, world.phase1)["revision"] or 0)
    stale = commands.update_phase_title(
        _cred(DEV2),
        phase_id=world.phase1,
        title="抢跑",
        expected_revision=current + 3,
        path=world.db,
        account=_acct(DEV2),
    )
    assert not stale.ok
    assert stale.http_status == 409
    assert stale.code == commands.CODE_VERSION_CONFLICT
    assert stale.data.get("current_revision") == current
    assert _phase_row(world.conn, world.phase1)["revision"] == current

    missing = commands.update_phase_title(
        _cred(DEV2), phase_id="phase-nope", title="x", path=world.db, account=_acct(DEV2)
    )
    assert not missing.ok
    assert missing.http_status == 404
    assert missing.code == commands.CODE_PHASE_NOT_FOUND


def test_phase_title_permission_follows_issue_update(world):
    # ① reporter 是创建者 ⇒ 改自己 Issue 的阶段名放行（update_issue 的创建者并集）
    own = commands.update_phase_title(
        _cred(REP),
        phase_id=world.rep_phase,
        title="reporter 改名",
        path=world.db,
        account=_acct(REP),
    )
    assert own.ok, own

    # ② reporter 不是别人 Issue 的创建者，且角色低于 developer ⇒ 403（不是 404：
    #    他是项目成员，Issue 对他是可见的）
    theirs = commands.update_phase_title(
        _cred(REP),
        phase_id=world.phase1,
        title="改别人的阶段名",
        path=world.db,
        account=_acct(REP),
    )
    assert not theirs.ok
    assert theirs.http_status == 403
    assert theirs.code == flow_subjects.CODE_FORBIDDEN_ROLE
    assert str(_phase_row(world.conn, world.phase1)["title"]) == "阶段一"

    # ③ 局外人 ⇒ 404（与「Phase 不存在 / Issue 不可见」同一口径，不泄露存在性）
    outsider = commands.update_phase_title(
        _cred(OUT), phase_id=world.phase1, title="局外人",
        path=world.db, account=_acct(OUT),
    )
    assert not outsider.ok
    assert outsider.http_status == 404
    assert outsider.code == commands.CODE_STORY_NOT_FOUND


# ── Phase 版本列（061）：自愈 + 迁移幂等 ──────────────────────────────


def test_phase_revision_self_heals_legacy_db_and_migration_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "identity.db"))
    path = tmp_path / "legacy.db"
    conn = fx.make_db(str(path))
    fx.add_project(conn, PRJ)
    fx.add_account(conn, DEV, owner_uid=OWNER)
    fx.bind_agent(DEV, OWNER)
    fx.add_member(conn, DEV, "developer", project_id=PRJ)
    made = commands.create_issue(
        _cred(DEV), project_id=PRJ, title="老库单",
        phases=[{"title": "老阶段", "tasks": [{"title": "t"}]}], path=str(path),
    )
    assert made.ok, made
    phase_id = str(
        conn.execute(
            "SELECT id FROM flow_phases WHERE issue_id = ?", (made.data["issue_id"],)
        ).fetchone()[0]
    )

    # 模拟「061 之前」的库：列不存在
    conn.execute("ALTER TABLE flow_phases DROP COLUMN revision")
    conn.commit()
    columns = {row[1] for row in conn.execute("PRAGMA table_info(flow_phases)")}
    assert "revision" not in columns

    # ① 运行时自愈：update_phase_title 开头 flow_db.ensure_schema(path) 补列（默认 1）
    result = commands.update_phase_title(
        _cred(DEV), phase_id=phase_id, title="自愈后改名", path=str(path), account=_acct(DEV)
    )
    assert result.ok, result
    assert result.data["revision"] == 2        # 缺列兜底 1 ⇒ 改一次成 2
    columns = {row[1] for row in conn.execute("PRAGMA table_info(flow_phases)")}
    assert "revision" in columns
    assert str(_phase_row(conn, phase_id)["title"]) == "自愈后改名"

    # ② 迁移 061 重复应用幂等（列已在 ⇒ 存在性预检跳过，不 duplicate column）
    runner = MigrationRunner(str(path))
    runner.run_all()
    applied_61 = conn.execute(
        "SELECT version FROM schema_version WHERE version = 61"
    ).fetchone()
    assert applied_61 is not None
    conn.execute("DELETE FROM schema_version WHERE version = 61")
    conn.commit()
    runner.run_all()                           # 再跑一次：061 的 ADD COLUMN 必须被跳过
    assert conn.execute(
        "SELECT version FROM schema_version WHERE version = 61"
    ).fetchone() is not None
    columns = [row[1] for row in conn.execute("PRAGMA table_info(flow_phases)")]
    assert columns.count("revision") == 1
    conn.close()


# ── HTTP 层（传输判据 + 状态码 / ETag / 读面投影）─────────────────────


HTTP_PRJ = "prj-http"


def _http(world, method, target, *, token=None, body=None, headers=None):
    merged = dict(headers or {})
    if token:
        merged["Authorization"] = f"Bearer {token}"
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode()
    if body is not None:
        merged["Content-Type"] = "application/json"
    return world.app.handle(method, target, merged, payload)


@pytest.fixture()
def api(tmp_path, monkeypatch):
    """一个项目 + developer / developer2 / reporter；Issue 由 reporter 建（含阶段与任务）。"""
    from _api_world import World

    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    w.add_project(HTTP_PRJ)
    for uid in ("uid-dev", "uid-dev2", "uid-rep"):
        w.mint(uid, label=uid)
        w.add_account(uid, owner_uid=f"{uid}-owner")
    w.add_member("uid-dev", "developer", project_id=HTTP_PRJ)
    w.add_member("uid-dev2", "developer", project_id=HTTP_PRJ)
    w.add_member("uid-rep", "reporter", project_id=HTTP_PRJ)

    tokens = {
        "dev": w.mint("uid-dev", label="uid-dev-2"),
        "dev2": w.mint("uid-dev2", label="uid-dev2-2"),
        "rep": w.mint("uid-rep", label="uid-rep-2"),
    }

    made = _http(
        w, "POST", f"/v1/projects/{HTTP_PRJ}/issues",
        token=tokens["rep"],
        body={
            "title": "HTTP 单",
            "phases": [{"title": "阶段一", "tasks": [{"title": "旧任务", "assignee": "uid-dev"}]}],
        },
    )
    assert made.status == 201, made.payload
    issue_id = made.payload["issue_id"]

    detail = _http(w, "GET", f"/v1/issues/{issue_id}", token=tokens["rep"])
    assert detail.status == 200, detail.payload
    phase = detail.payload["phases"][0]
    task = detail.payload["tasks"][0]

    class A:
        pass

    A.world = w
    A.tokens = tokens
    A.issue_id = issue_id
    A.phase_id = phase["id"]
    A.phase_rev = int(phase["revision"])
    A.task_id = task["id"]
    A.task_rev = int(task["revision"])
    yield A
    w.close()


def _headers(etag: str = "", key: str = "idem-title-1") -> dict[str, str]:
    headers = {}
    if key:
        headers["Idempotency-Key"] = key
    if etag:
        headers["If-Match"] = etag
    return headers


def test_http_task_patch_requires_both_headers(api):
    no_key = _http(
        api.world, "PATCH", f"/v1/tasks/{api.task_id}",
        token=api.tokens["dev"], body={"title": "x"},
        headers={"If-Match": f'"rev={api.task_rev}"'},
    )
    assert no_key.status == 400, no_key.payload
    assert no_key.payload["details"]["reason"] == "idempotency_key_required"

    no_match = _http(
        api.world, "PATCH", f"/v1/tasks/{api.task_id}",
        token=api.tokens["dev"], body={"title": "x"},
        headers=_headers(key="K-task-2"),
    )
    assert no_match.status == 400, no_match.payload
    assert no_match.payload["details"]["reason"] == "if_match_required"

    malformed = _http(
        api.world, "PATCH", f"/v1/tasks/{api.task_id}",
        token=api.tokens["dev"], body={"title": "x"},
        headers=_headers(etag="rev=abc", key="K-task-3"),
    )
    assert malformed.status == 400, malformed.payload
    assert malformed.payload["details"]["reason"] == "if_match_invalid"


@pytest.mark.parametrize(
    "body, reason",
    [
        ({}, "title_required"),
        ({"title": None}, "null_not_allowed"),
        ({"title": ""}, "title_required"),
        ({"title": "x" * 201}, "title_too_long"),
        ({"title": "x", "status": "done"}, "unknown_body_field"),
        ({"title": "x", "assignee": "uid-dev2"}, "unknown_body_field"),
        ({"title": "x", "task_key": "T-99-001"}, "unknown_body_field"),
    ],
)
def test_http_task_patch_body_whitelist_and_shape(api, body, reason):
    got = _http(
        api.world, "PATCH", f"/v1/tasks/{api.task_id}",
        token=api.tokens["dev"], body=body,
        headers=_headers(etag=f'"rev={api.task_rev}"', key=f"K-{reason}"),
    )
    assert got.status == 400, got.payload
    assert got.payload["code"] == "invalid_argument"
    assert got.payload["details"]["reason"] == reason
    detail = _http(api.world, "GET", f"/v1/issues/{api.issue_id}", token=api.tokens["dev"])
    assert detail.payload["tasks"][0]["title"] == "旧任务"
    assert int(detail.payload["tasks"][0]["revision"]) == api.task_rev


def test_http_task_patch_success_noop_and_projection(api):
    first = _http(
        api.world, "PATCH", f"/v1/tasks/{api.task_id}",
        token=api.tokens["dev"],            # developer + 该 Task 的 assignee ⇒ own 条件层
        body={"title": "新任务名"},
        headers=_headers(etag=f'"rev={api.task_rev}"', key="K-ok"),
    )
    assert first.status == 200, first.payload
    assert first.payload["changed"] is True
    assert first.payload["title"] == "新任务名"
    assert first.payload["revision"] == api.task_rev + 1
    assert first.payload["authz_action"] == "task:update_own"
    assert first.headers.get("ETag") == f'"rev={api.task_rev + 1}"'

    detail = _http(api.world, "GET", f"/v1/issues/{api.issue_id}", token=api.tokens["dev"])
    assert detail.payload["tasks"][0]["title"] == "新任务名"
    assert int(detail.payload["tasks"][0]["revision"]) == api.task_rev + 1

    again = _http(
        api.world, "PATCH", f"/v1/tasks/{api.task_id}",
        token=api.tokens["dev"], body={"title": "新任务名"},
        headers=_headers(etag=f'"rev={api.task_rev + 1}"', key="K-same"),
    )
    assert again.status == 200, again.payload
    assert again.payload["changed"] is False
    assert again.payload["revision"] == api.task_rev + 1
    assert again.headers.get("ETag") == f'"rev={api.task_rev + 1}"'


def test_http_task_patch_stale_409_missing_404_and_denied_403(api):
    stale = _http(
        api.world, "PATCH", f"/v1/tasks/{api.task_id}",
        token=api.tokens["dev"], body={"title": "抢跑"},
        headers=_headers(etag=f'"rev={api.task_rev + 9}"', key="K-stale"),
    )
    assert stale.status == 409, stale.payload
    assert stale.payload["code"] == "version_conflict"
    assert stale.payload["details"]["current_revision"] == api.task_rev

    missing = _http(
        api.world, "PATCH", "/v1/tasks/task-missing",
        token=api.tokens["dev"], body={"title": "x"},
        headers=_headers(etag='"rev=0"', key="K-missing"),
    )
    assert missing.status == 404, missing.payload
    assert missing.payload["code"] == "task_not_found"

    # uid-dev2 是 developer，但既不是 assignee 也不是经办人 / claim holder ⇒ 403
    denied = _http(
        api.world, "PATCH", f"/v1/tasks/{api.task_id}",
        token=api.tokens["dev2"], body={"title": "替别人改"},
        headers=_headers(etag=f'"rev={api.task_rev}"', key="K-denied"),
    )
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "forbidden_role"


def test_http_task_patch_idempotent_replay_writes_one_event(api):
    key = f"idem-{uuid.uuid4().hex}"
    first = _http(
        api.world, "PATCH", f"/v1/tasks/{api.task_id}",
        token=api.tokens["dev"], body={"title": "只改一次"},
        headers=_headers(etag=f'"rev={api.task_rev}"', key=key),
    )
    assert first.status == 200, first.payload
    second = _http(
        api.world, "PATCH", f"/v1/tasks/{api.task_id}",
        token=api.tokens["dev"], body={"title": "只改一次"},
        headers=_headers(etag=f'"rev={api.task_rev}"', key=key),
    )
    assert second.status == 200, second.payload
    assert second.payload["revision"] == first.payload["revision"]
    rows = api.world._conn.execute(
        "SELECT COUNT(*) FROM domain_events WHERE resource_type = 'task'"
        " AND resource_id = ? AND action = 'task.updated'",
        (api.task_id,),
    ).fetchone()[0]
    assert int(rows) == 1


def test_http_phase_patch_success_projects_revision(api):
    first = _http(
        api.world, "PATCH", f"/v1/phases/{api.phase_id}",
        token=api.tokens["dev2"],           # developer ⇒ issue:update
        body={"title": "新阶段名"},
        headers=_headers(etag=f'"rev={api.phase_rev}"', key="K-phase-ok"),
    )
    assert first.status == 200, first.payload
    assert first.payload["changed"] is True
    assert first.payload["phase_id"] == api.phase_id
    assert first.payload["issue_id"] == api.issue_id
    assert first.payload["revision"] == api.phase_rev + 1
    assert first.headers.get("ETag") == f'"rev={api.phase_rev + 1}"'

    detail = _http(api.world, "GET", f"/v1/issues/{api.issue_id}", token=api.tokens["dev2"])
    assert detail.payload["phases"][0]["title"] == "新阶段名"
    assert int(detail.payload["phases"][0]["revision"]) == api.phase_rev + 1

    stale = _http(
        api.world, "PATCH", f"/v1/phases/{api.phase_id}",
        token=api.tokens["dev2"], body={"title": "抢跑"},
        headers=_headers(etag=f'"rev={api.phase_rev}"', key="K-phase-stale"),
    )
    assert stale.status == 409, stale.payload
    assert stale.payload["details"]["current_revision"] == api.phase_rev + 1

    missing = _http(
        api.world, "PATCH", "/v1/phases/phase-missing",
        token=api.tokens["dev2"], body={"title": "x"},
        headers=_headers(etag='"rev=1"', key="K-phase-missing"),
    )
    assert missing.status == 404, missing.payload
    assert missing.payload["code"] == "flow_phase_not_found"


def test_http_phase_patch_reporter_creator_allowed_and_whitelist(api):
    # Issue 是 reporter 建的 ⇒ 创建者并集放行
    ok = _http(
        api.world, "PATCH", f"/v1/phases/{api.phase_id}",
        token=api.tokens["rep"], body={"title": "reporter 改自己的"},
        headers=_headers(etag=f'"rev={api.phase_rev}"', key="K-phase-creator"),
    )
    assert ok.status == 200, ok.payload

    bad = _http(
        api.world, "PATCH", f"/v1/phases/{api.phase_id}",
        token=api.tokens["rep"], body={"title": "x", "sequence": 9},
        headers=_headers(etag=f'"rev={api.phase_rev + 1}"', key="K-phase-unknown"),
    )
    assert bad.status == 400, bad.payload
    assert bad.payload["details"]["reason"] == "unknown_body_field"
