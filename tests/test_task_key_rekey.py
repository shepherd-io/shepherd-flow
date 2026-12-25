"""task_key 受审计改号（0.6.0 · #326）—— 命令层 + HTTP 层同一套判据（定向测试）。

钉住的判据（错了会静默改错 / 静默放权 / 静默丢历史的那一类）：

1. 改号成功：``task_key`` 改写、``revision + 1``；**不改** Task 身份
   （``id`` / ``status`` / ``assignee`` / ``claim`` / ``依赖`` / ``历史`` 全不动）；
   事件 ``task.task_key_changed`` 带 old/new、actor、reason、revision、时间。
2. 守卫表 ``task_key_rekey_guard``：成功 / 失败 / 回滚后**恒为空**（残行 = 白名单常开）。
3. 无旁路：直接 ``UPDATE flow_tasks SET task_key = …`` 仍被 052 触发器 abort
   （值 → 别的值 / 值 → NULL 都拦）。
4. 格式：与 ``format_task_key`` 同源（项目 prefix / padding / batch_segment）；
   非法 / 空 / 非规范补零 ⇒ 400 ``task_key_invalid``；``NULL → 值`` 补号允许；
   **不支持**清空为 NULL。
5. 唯一性：项目内 + 遗留 ``project_id=''`` 命名空间都算占用 ⇒ 409
   ``task_key_conflict``（带 ``conflicts``）；同值 ⇒ 200 ``changed=false``（不涨
   revision、不写事件）。
6. 权限 = ``task:reassign``（maintainer 档）：developer / reporter ⇒ 403
   ``forbidden_role``；非成员 ⇒ 404；未认证 ⇒ 401。
7. ``Idempotency-Key`` 必填（同键重放只落一条事件）；``If-Match`` 必填
   （缺 ⇒ 400 ``if_match_required``；stale ⇒ 409 ``version_conflict``）。
8. 传输层：未知 body 字段 / null / 缺字段都是 400，且**先于**业务判定。
9. 寻址：改号后新 key 解析到本 Task，旧 key 不再解析（``_read_task``）。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest
from _api_world import World

from shepherd.flow import commands as flow_commands

PRJ = "prj-1"
ISSUE = "issue-src"
PHASE = "phase-src-1"

TASK = "task-1"  # 主角：T-00-001
TASK_FREE = "task-2"  # 存量未发号行（task_key IS NULL）
TASK_TAKEN = "task-3"  # 占用 T-00-005
TASK_LEGACY = "task-4"  # 遗留 project_id='' 命名空间：占 T-00-777

OWNER = "human-h1"
MAINT = "uid-maint"
DEV = "uid-dev"
REP = "uid-rep"
OUTSIDER = "uid-outsider"

NEW_KEY = "T-00-093"

_RESPONSE_FIELDS = frozenset(
    {"task_id", "task_key", "previous_task_key", "changed", "revision"}
)


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


# ── 造数 / 请求 / 读库 ────────────────────────────────────────────────────


def _token(
    world: World,
    uid: str,
    *,
    role: str = "developer",
    member: bool = True,
) -> str:
    world.bind_agent(uid, OWNER)
    token = world.mint(uid, label=uid)
    world.add_account(uid, owner_uid=OWNER)
    if member:
        world.add_member(uid, role, project_id=PRJ)
    return token


def _seed(world: World) -> None:
    world.add_project(PRJ)
    world.add_story(ISSUE, PRJ, status="in_progress")
    world.add_phase(PHASE, ISSUE, title="阶段一", sequence=1)
    conn = world._conn
    conn.execute(
        "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status, assignee,"
        " role_key, project_id, task_key, revision) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 3)",
        (TASK, PHASE, ISSUE, "要改号的任务", 1, "in_progress", DEV, "handler", PRJ, "T-00-001"),
    )
    conn.execute(
        "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status, assignee,"
        " role_key, project_id, task_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
        (TASK_FREE, PHASE, ISSUE, "未发号的行", 2, "open", "", "handler", PRJ),
    )
    conn.execute(
        "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status, assignee,"
        " role_key, project_id, task_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (TASK_TAKEN, PHASE, ISSUE, "占用 T-00-005", 3, "open", "", "handler", PRJ, "T-00-005"),
    )
    conn.execute(
        "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status, assignee,"
        " role_key, project_id, task_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', ?)",
        (TASK_LEGACY, PHASE, ISSUE, "遗留命名空间行", 4, "open", "", "handler", "T-00-777"),
    )
    # 活跃 claim + 依赖：改号后必须一字不动
    conn.execute(
        "INSERT INTO task_claims (claim_id, task_id, uid, agent_id, fence, state,"
        " lease_expires_at_ms, created_at_ms) VALUES ('claim-1', ?, ?, 'dev-agent', 7,"
        " 'active', 1900000000000, 1700000000000)",
        (TASK, DEV),
    )
    conn.execute(
        "INSERT INTO task_dependencies (task_id, depends_on, created_at_ms)"
        " VALUES (?, ?, 1700000000000)",
        (TASK_TAKEN, TASK),
    )
    conn.commit()


def _call(
    world: World,
    method: str,
    target: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
):
    merged = dict(headers or {})
    if token is not None:
        merged["Authorization"] = f"Bearer {token}"
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload:
        merged["Content-Type"] = "application/json"
    return world.app.handle(method, target, merged, payload)


def _rekey(
    world: World,
    token: str | None,
    *,
    task_id: str = TASK,
    body: dict[str, Any] | None = None,
    key: str = "idem-rekey-01",
    if_match: str | None = '"rev=3"',
):
    headers: dict[str, str] = {}
    if key:
        headers["Idempotency-Key"] = key
    if if_match is not None:
        headers["If-Match"] = if_match
    if body is None:
        body = {"task_key": NEW_KEY, "reason": "与仓库 TASKS 撞号"}
    return _call(
        world,
        "POST",
        f"/v1/tasks/{task_id}/task-key",
        token=token,
        body=body,
        headers=headers,
    )


def _query(world: World, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _one(world: World, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row:
    rows = _query(world, sql, params)
    assert rows, f"没有查到行：{sql} {params}"
    return rows[0]


def _task(world: World, task_id: str = TASK) -> sqlite3.Row:
    return _one(world, "SELECT * FROM flow_tasks WHERE id = ?", (task_id,))


def _events(world: World, action: str) -> list[sqlite3.Row]:
    return _query(
        world,
        "SELECT actor_uid, resource_type, resource_id, payload_json, before_rev, after_rev"
        " FROM domain_events WHERE action = ? ORDER BY id",
        (action,),
    )


def _guard_rows(world: World) -> list[sqlite3.Row]:
    return _query(world, "SELECT * FROM task_key_rekey_guard")


# ── ① 成功改号：字段、事件、身份保留、守卫表清空 ────────────────────────────


def test_rekey_happy_path(world: World):
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")
    before = _task(world)

    response = _rekey(world, maint)
    assert response.status == 200, response.payload
    payload = response.payload
    assert set(payload) == _RESPONSE_FIELDS
    assert payload["task_id"] == TASK
    assert payload["task_key"] == NEW_KEY
    assert payload["previous_task_key"] == "T-00-001"
    assert payload["changed"] is True
    assert payload["revision"] == int(before["revision"]) + 1

    row = _task(world)
    assert row["task_key"] == NEW_KEY
    assert int(row["revision"]) == int(before["revision"]) + 1
    # 身份 / 内容 / 状态 / assignee / phase / sequence 一字不动
    for col in ("id", "issue_id", "phase_id", "title", "sequence", "status", "assignee",
                "role_key", "project_id", "completed_at"):
        assert row[col] == before[col], col
    # claim / 依赖 / 历史不动
    claim = _one(world, "SELECT * FROM task_claims WHERE claim_id = 'claim-1'")
    assert claim["task_id"] == TASK and claim["state"] == "active" and int(claim["fence"]) == 7
    dep = _one(world, "SELECT * FROM task_dependencies WHERE depends_on = ?", (TASK,))
    assert dep["task_id"] == TASK_TAKEN

    # 守卫表必须为空（残留 = 白名单常开）
    assert _guard_rows(world) == []

    # 事件字段齐全
    events = _events(world, "task.task_key_changed")
    assert len(events) == 1
    event = events[0]
    assert event["resource_type"] == "task"
    assert event["resource_id"] == TASK
    assert event["actor_uid"] == MAINT
    assert int(event["before_rev"]) == int(before["revision"])
    assert int(event["after_rev"]) == int(before["revision"]) + 1
    data = json.loads(event["payload_json"])
    assert data["task_id"] == TASK
    assert data["issue_id"] == ISSUE
    assert data["old_task_key"] == "T-00-001"
    assert data["new_task_key"] == NEW_KEY
    assert data["actor_uid"] == MAINT
    assert data["reason"] == "与仓库 TASKS 撞号"
    assert data["revision"] == int(before["revision"]) + 1
    assert data["authz_action"] == "task:reassign"
    assert isinstance(data["changed_at_ms"], int) and data["changed_at_ms"] > 0

    # 寻址：新 key 指向本 Task；旧 key 不再解析到本 Task
    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    try:
        by_new = flow_commands._read_task(conn, NEW_KEY)
        by_old = flow_commands._read_task(conn, "T-00-001")
        by_id = flow_commands._read_task(conn, TASK)
        assert by_new is not None and by_new["id"] == TASK
        assert by_old is None
        assert by_id is not None and by_id["id"] == TASK
    finally:
        conn.close()

    # 同键重放：回原回执，不重复写事件、不涨 revision
    replay = _rekey(world, maint)
    assert replay.status == 200, replay.payload
    assert replay.payload == payload
    assert len(_events(world, "task.task_key_changed")) == 1
    assert int(_task(world)["revision"]) == int(before["revision"]) + 1
    assert _guard_rows(world) == []


def test_rekey_backfills_null_task_key(world: World):
    """``NULL → 值``（补号）合法：存量未发号行可以补一个规范号。"""
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")
    before = _task(world, TASK_FREE)
    assert before["task_key"] is None

    response = _rekey(
        world,
        maint,
        task_id=TASK_FREE,
        body={"task_key": "T-00-010", "reason": "补号"},
        key="idem-rekey-null",
        if_match=f'"rev={int(before["revision"])}"',
    )
    assert response.status == 200, response.payload
    assert response.payload["previous_task_key"] == ""
    assert response.payload["task_key"] == "T-00-010"
    assert response.payload["changed"] is True
    assert _task(world, TASK_FREE)["task_key"] == "T-00-010"
    assert _guard_rows(world) == []


def test_rekey_same_key_is_noop(world: World):
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")
    before = _task(world)

    response = _rekey(
        world,
        maint,
        body={"task_key": "T-00-001", "reason": "已经是这个号"},
        key="idem-rekey-noop",
    )
    assert response.status == 200, response.payload
    assert response.payload == {
        "task_id": TASK,
        "task_key": "T-00-001",
        "previous_task_key": "T-00-001",
        "changed": False,
        "revision": int(before["revision"]),
    }
    assert int(_task(world)["revision"]) == int(before["revision"])
    assert _events(world, "task.task_key_changed") == []
    assert _guard_rows(world) == []


# ── ② 格式非法 ⇒ 400 task_key_invalid ────────────────────────────────────


@pytest.mark.parametrize(
    "bad_key",
    [
        "",
        "   ",
        "BAD-1",
        "T-00-000",  # 序号 0
        "T-00-1",  # 非规范补零
        "T-00-1000",  # padding=3 的批次段容不下 4 位
        "X-00-001",  # 前缀不对
        "T-01-001x",
        "T-00-001\n",
    ],
)
def test_rekey_rejects_invalid_key(world: World, bad_key: str):
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")
    before = _task(world)

    response = _rekey(
        world,
        maint,
        body={"task_key": bad_key, "reason": "坏格式"},
        key=f"idem-bad-{abs(hash(bad_key))}",
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == "task_key_invalid"
    # 一行不动、无事件、守卫表空
    row = _task(world)
    assert row["task_key"] == "T-00-001"
    assert int(row["revision"]) == int(before["revision"])
    assert _events(world, "task.task_key_changed") == []
    assert _guard_rows(world) == []


def test_rekey_rejects_blank_reason(world: World):
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")
    response = _rekey(
        world,
        maint,
        body={"task_key": NEW_KEY, "reason": "   "},
        key="idem-blank-reason",
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == "reason_required"
    assert _task(world)["task_key"] == "T-00-001"
    assert _guard_rows(world) == []


def test_rekey_respects_project_numbering_scheme(world: World):
    """格式按项目设置校验（prefix=OR / padding=0 / batch_segment=off）。"""
    _seed(world)
    world._conn.execute(
        "UPDATE projects SET task_key_prefix = 'OR', task_key_padding = 0,"
        " task_key_batch_segment = 0 WHERE id = ?",
        (PRJ,),
    )
    world._conn.commit()
    maint = _token(world, MAINT, role="maintainer")

    # 旧格式（批次段）在新设置下非法
    old_style = _rekey(
        world,
        maint,
        body={"task_key": "T-00-093", "reason": "x"},
        key="idem-scheme-old",
    )
    assert old_style.status == 400, old_style.payload
    assert old_style.payload["code"] == "task_key_invalid"

    ok = _rekey(
        world,
        maint,
        body={"task_key": "OR-483", "reason": "改回仓内编号"},
        key="idem-scheme-ok",
    )
    assert ok.status == 200, ok.payload
    assert ok.payload["task_key"] == "OR-483"
    assert _task(world)["task_key"] == "OR-483"


# ── ③ 冲突 ⇒ 409 task_key_conflict ────────────────────────────────────────


def test_rekey_conflict_within_project(world: World):
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")
    before = _task(world)

    response = _rekey(
        world,
        maint,
        body={"task_key": "T-00-005", "reason": "想抢别人的号"},
        key="idem-conflict-1",
    )
    assert response.status == 409, response.payload
    assert response.payload["code"] == "task_key_conflict"
    details = response.payload.get("details") or response.payload
    assert any(item["task_id"] == TASK_TAKEN for item in details["conflicts"])
    assert _task(world)["task_key"] == "T-00-001"
    assert int(_task(world)["revision"]) == int(before["revision"])
    assert _events(world, "task.task_key_changed") == []
    assert _guard_rows(world) == []


def test_rekey_conflict_with_legacy_namespace(world: World):
    """遗留 ``project_id=''`` 的行按全局命名空间计 —— 撞了同样 409。"""
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")

    response = _rekey(
        world,
        maint,
        body={"task_key": "T-00-777", "reason": "撞遗留行"},
        key="idem-conflict-legacy",
    )
    assert response.status == 409, response.payload
    assert response.payload["code"] == "task_key_conflict"
    details = response.payload.get("details") or response.payload
    assert any(item["task_id"] == TASK_LEGACY for item in details["conflicts"])
    assert _task(world)["task_key"] == "T-00-001"
    assert _guard_rows(world) == []


# ── ④ 权限：task:reassign（maintainer 档） ────────────────────────────────


@pytest.mark.parametrize("role", ["developer", "reporter"])
def test_rekey_requires_maintainer(world: World, role: str):
    _seed(world)
    token = _token(world, f"uid-{role}", role=role)
    response = _rekey(world, token, key=f"idem-role-{role}")
    assert response.status == 403, response.payload
    assert response.payload["code"] == "forbidden_role"
    assert _task(world)["task_key"] == "T-00-001"
    assert _events(world, "task.task_key_changed") == []
    assert _guard_rows(world) == []


def test_rekey_non_member_is_not_found(world: World):
    _seed(world)
    token = _token(world, OUTSIDER, role="maintainer", member=False)
    response = _rekey(world, token, key="idem-outsider")
    assert response.status == 404, response.payload
    assert _task(world)["task_key"] == "T-00-001"
    assert _guard_rows(world) == []


def test_rekey_unauthenticated_is_401(world: World):
    _seed(world)
    response = _rekey(world, None, key="idem-anon")
    assert response.status == 401, response.payload
    assert _task(world)["task_key"] == "T-00-001"


def test_rekey_missing_task_is_404(world: World):
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")
    response = _rekey(world, maint, task_id="task-missing", key="idem-missing")
    assert response.status == 404, response.payload
    assert response.payload["code"] == "task_not_found"


# ── ⑤ 版本 / 幂等 / 传输层 ────────────────────────────────────────────────


def test_rekey_stale_if_match_is_version_conflict(world: World):
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")
    before = _task(world)
    response = _rekey(world, maint, if_match='"rev=2"', key="idem-stale")
    assert response.status == 409, response.payload
    assert response.payload["code"] == "version_conflict"
    assert int(_task(world)["revision"]) == int(before["revision"])
    assert _task(world)["task_key"] == "T-00-001"
    assert _guard_rows(world) == []


def test_rekey_transport_checks_precede_business(world: World):
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")

    # 未知 body 字段
    r = _rekey(world, maint, body={"task_key": NEW_KEY, "reason": "x", "extra": 1},
               key="idem-t1")
    assert r.status == 400 and r.payload["code"] == "invalid_argument"
    # 显式 null
    r = _rekey(world, maint, body={"task_key": None, "reason": "x"}, key="idem-t2")
    assert r.status == 400
    # 缺 task_key
    r = _rekey(world, maint, body={"reason": "x"}, key="idem-t3")
    assert r.status == 400 and r.payload["code"] == "invalid_argument"
    # 缺 reason
    r = _rekey(world, maint, body={"task_key": NEW_KEY}, key="idem-t4")
    assert r.status == 400 and r.payload["code"] == "invalid_argument"
    # 缺 Idempotency-Key
    r = _rekey(world, maint, key="")
    assert r.status == 400
    # 缺 If-Match
    r = _rekey(world, maint, if_match=None, key="idem-t5")
    assert r.status == 400 and r.payload["code"] == "invalid_argument"
    # 形状不合的 If-Match
    r = _rekey(world, maint, if_match='"rev=abc"', key="idem-t6")
    assert r.status == 400
    # reason 超长
    r = _rekey(world, maint, body={"task_key": NEW_KEY, "reason": "x" * 501}, key="idem-t7")
    assert r.status == 400 and r.payload["code"] == "invalid_argument"

    # 一条都没落库
    assert _task(world)["task_key"] == "T-00-001"
    assert _events(world, "task.task_key_changed") == []
    assert _guard_rows(world) == []


# ── ⑥ 无旁路：不可变触发器仍然成立 ────────────────────────────────────────


def test_direct_sql_update_still_blocked(world: World):
    _seed(world)
    conn = world.writer()
    try:
        with pytest.raises(sqlite3.IntegrityError, match="task_key_immutable"):
            conn.execute("UPDATE flow_tasks SET task_key = 'T-00-999' WHERE id = ?", (TASK,))
        conn.rollback()
        # 清空为 NULL 同样被拦（本版不支持清空）
        with pytest.raises(sqlite3.IntegrityError, match="task_key_immutable"):
            conn.execute("UPDATE flow_tasks SET task_key = NULL WHERE id = ?", (TASK,))
        conn.rollback()
    finally:
        conn.close()
    assert _task(world)["task_key"] == "T-00-001"
    assert _guard_rows(world) == []


def test_guard_table_gives_no_standing_exception(world: World):
    """守卫表是**瞬时**的：有守卫行才放行，命令跑完必须消费掉。"""
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")
    ok = _rekey(world, maint)
    assert ok.status == 200, ok.payload
    assert _guard_rows(world) == []

    # 守卫表空 ⇒ 直接改仍 abort
    conn = world.writer()
    try:
        with pytest.raises(sqlite3.IntegrityError, match="task_key_immutable"):
            conn.execute("UPDATE flow_tasks SET task_key = 'T-00-998' WHERE id = ?", (TASK,))
        conn.rollback()
    finally:
        conn.close()


def test_rekey_failure_leaves_no_guard_residue(world: World):
    """并发撞号（唯一索引）路径也不得留守卫行。"""
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")
    # 让冲突预检看不到的那一行「后来才出现」：用同项目另一条 Task 占住 T-00-093
    world._conn.execute(
        "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status, assignee,"
        " role_key, project_id, task_key) VALUES ('task-race', ?, ?, '抢先占号', 5, 'open',"
        " '', 'handler', ?, ?)",
        (PHASE, ISSUE, PRJ, NEW_KEY),
    )
    world._conn.commit()

    response = _rekey(world, maint, key="idem-race")
    assert response.status == 409, response.payload
    assert response.payload["code"] == "task_key_conflict"
    assert _task(world)["task_key"] == "T-00-001"
    assert _guard_rows(world) == []
