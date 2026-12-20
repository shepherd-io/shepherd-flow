"""052 · Task 标识与必填（0.4.0 · #246 + #283）—— 定向测试。

钉住的判据：

1. **建 Task 即发号，同事务** —— ``T-00-001`` 起、按建 Task 顺序递增；999 进位
   （``T-00-999`` → ``T-01-001``）；格式受项目级 prefix / padding 约束。
2. **项目级序列账本** ``project_task_seq(project_id, next_value)`` —— 每项目独立；
   seed 可指定下一条号；失败不消耗号；存量行保持 NULL 不回填。
3. **task_key_mode=off** 只不发号（不建 sequence 行），**仍可建 Task**。
4. **task_required 默认 ON** —— 新 Issue 无 Task 被拒（400 reason=task_required）；
   存量零 Task Issue 照常可读（不追溯）；项目可置 OFF 放行。
5. **不可变** —— 触发器 ``trg_task_key_immutable`` 兜底；同项目唯一（部分唯一索引
   ``WHERE task_key IS NOT NULL``，NULL 行不冲突）。
6. **``_read_task`` id-or-key** —— claim / delivery / reassign / decline 传
   ``T-00-001`` 即命中；未知 key → 404 同口径；跨项目撞号 fail closed。
7. **HTTP** —— ``PATCH /v1/projects/{projectId}/task-settings`` 白名单 / 权限 /
   事件 / 幂等同值 no-op；``GET /v1/issues/{id}`` 与 claim 响应暴露 ``task_key``。

定向测试：不跑全量 pytest。
"""

from __future__ import annotations

import json
import sqlite3

import _flow_foundation_db as fx
import pytest
from _api_world import World

from shepherd.flow import commands, db as flow_db, subjects
from shepherd.flow import task_keys as tk

PRJ = "prj-1"
OTHER_PRJ = "prj-2"
OWNER = "human-h1"
DEV = "agent-a"
MAINT = "agent-a2"


def _cred(uid: str) -> subjects.Credential:
    return subjects.Credential(
        uid=uid, key_label=f"k-{uid}", authz_revision=1, owner_uid=OWNER
    )


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """临时 flow 库 + 一个 task_required **ON**（生产默认）的项目。"""
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    path = tmp_path / "flow-task-key.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ, task_required=True)
    fx.add_account(conn, DEV, owner_uid=OWNER)
    fx.add_account(conn, MAINT, owner_uid=OWNER)
    fx.add_account(conn, OWNER, kind="human")
    fx.bind_agent(DEV, OWNER)
    fx.bind_agent(MAINT, OWNER)
    fx.add_member(conn, DEV, "developer")
    fx.add_member(conn, MAINT, "maintainer")
    fx.add_member(conn, OWNER, "owner")
    return {"conn": conn, "path": str(path)}


def _phases(n: int = 1, *, start: int = 1) -> list[dict]:
    return [
        {"title": f"P{start + i}", "tasks": [{"title": f"T{start + i}"}]}
        for i in range(n)
    ]


# ══════════════════════════════════════════════════════════════════════
# 1 · 格式 / 进位（纯函数）
# ══════════════════════════════════════════════════════════════════════


def test_format_and_rollover():
    assert tk.format_task_key(1) == "T-00-001"
    assert tk.format_task_key(92) == "T-00-092"
    assert tk.format_task_key(999) == "T-00-999"
    # 每批 999 号，批号两位递增
    assert tk.format_task_key(1000) == "T-01-001"
    assert tk.format_task_key(1998) == "T-01-999"
    assert tk.format_task_key(1999) == "T-02-001"
    # 项目级 prefix / padding
    assert tk.format_task_key(7, prefix="AB", padding=4) == "AB-00-0007"
    assert tk.format_task_key(1000, prefix="X", padding=1) == "X-01-1"
    with pytest.raises(tk.TaskKeyError):
        tk.format_task_key(0)


def test_normalizers_reject_loose_values():
    assert tk.normalize_task_key_mode("OFF") == "off"
    assert tk.normalize_task_key_mode(" auto ") == "auto"
    with pytest.raises(tk.TaskKeyError):
        tk.normalize_task_key_mode("on")
    assert tk.normalize_task_key_prefix("XB") == "XB"
    for bad in ("", "t", "TOOOLONG1", "A-B", "中"):
        with pytest.raises(tk.TaskKeyError):
            tk.normalize_task_key_prefix(bad)
    assert tk.normalize_task_key_padding("4") == 4
    for bad in (0, 7, "x", True):
        with pytest.raises(tk.TaskKeyError):
            tk.normalize_task_key_padding(bad)
    assert tk.normalize_task_required(1) is True
    assert tk.normalize_task_required("false") is False
    with pytest.raises(tk.TaskKeyError):
        tk.normalize_task_required("maybe")


# ══════════════════════════════════════════════════════════════════════
# 2 · schema：列 / 表 / 索引 / 触发器
# ══════════════════════════════════════════════════════════════════════


def _columns(conn, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def test_migration_052_schema_objects_exist(world):
    conn = world["conn"]
    assert {"task_key", "project_id"} <= _columns(conn, "flow_tasks")
    assert {"task_key_mode", "task_key_prefix", "task_key_padding", "task_required"} <= _columns(
        conn, "projects"
    )
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    assert "project_task_seq" in tables
    indexes = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
    }
    assert "idx_ft_task_key" in indexes
    triggers = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")
    }
    assert "trg_task_key_immutable" in triggers
    # 新项目的默认值 = 生产默认（auto / T / 3 / ON）
    row = conn.execute("SELECT * FROM projects WHERE id = ?", (PRJ,)).fetchone()
    assert tk.task_key_mode_of(row) == "auto"
    assert tk.task_key_prefix_of(row) == "T"
    assert tk.task_key_padding_of(row) == 3
    assert tk.task_required_of(row) is True


def test_partial_unique_index_allows_null_and_blocks_duplicates(world):
    conn = world["conn"]
    issue_id = "issue-x"
    conn.execute(
        "INSERT INTO issues (id, project_id, title, issue_key) VALUES (?, ?, 'i', 'PRJ-1')",
        (issue_id, PRJ),
    )
    conn.execute(
        "INSERT INTO flow_phases (id, issue_id, title, sequence) VALUES ('ph-a', ?, 'p', 1)",
        (issue_id,),
    )
    # NULL task_key 可以多行（off 模式 / 存量行）
    for i in (1, 2):
        conn.execute(
            "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status,"
            " assignee, task_key, project_id) VALUES (?, 'ph-a', ?, ?, ?, 'open', '',"
            " NULL, ?)",
            (f"task-null-{i}", issue_id, f"t{i}", i, PRJ),
        )
    conn.commit()
    # 同项目重复 task_key ⇒ 约束冲突
    conn.execute(
        "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status,"
        " assignee, task_key, project_id) VALUES ('task-a1', 'ph-a', ?, 'a', 3,"
        " 'open', '', 'T-00-001', ?)",
        (issue_id, PRJ),
    )
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status,"
            " assignee, task_key, project_id) VALUES ('task-a2', 'ph-a', ?, 'a', 4,"
            " 'open', '', 'T-00-001', ?)",
            (issue_id, PRJ),
        )
    # 另一个项目同号不冲突（唯一性按项目）
    conn.rollback()
    conn.execute(
        "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status,"
        " assignee, task_key, project_id) VALUES ('task-b1', 'ph-a', ?, 'b', 5,"
        " 'open', '', 'T-00-001', ?)",
        (issue_id, OTHER_PRJ),
    )
    conn.commit()


def test_task_key_immutable_trigger(world):
    conn = world["conn"]
    issue_id = "issue-imm"
    conn.execute(
        "INSERT INTO issues (id, project_id, title, issue_key) VALUES (?, ?, 'i', 'PRJ-9')",
        (issue_id, PRJ),
    )
    conn.execute(
        "INSERT INTO flow_phases (id, issue_id, title, sequence) VALUES ('ph-i', ?, 'p', 1)",
        (issue_id,),
    )
    conn.execute(
        "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status,"
        " assignee, task_key, project_id) VALUES ('task-i', 'ph-i', ?, 't', 1, 'open',"
        " '', 'T-00-500', ?)",
        (issue_id, PRJ),
    )
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE flow_tasks SET task_key = 'T-99-999' WHERE id = 'task-i'")
    conn.rollback()
    # 号一经写入不可改、也不可清空（单向：NULL → 值可以，值 → 别的/清空都不行）
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE flow_tasks SET task_key = NULL WHERE id = 'task-i'")
    conn.rollback()
    # 首次写入（NULL → 值）是允许的
    conn.execute(
        "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status,"
        " assignee, task_key, project_id) VALUES ('task-j', 'ph-i', ?, 'j', 2, 'open',"
        " '', NULL, ?)",
        (issue_id, PRJ),
    )
    conn.execute("UPDATE flow_tasks SET task_key = 'T-00-777' WHERE id = 'task-j'")
    conn.commit()
    assert (
        conn.execute("SELECT task_key FROM flow_tasks WHERE id = 'task-j'").fetchone()[0]
        == "T-00-777"
    )


# ══════════════════════════════════════════════════════════════════════
# 3 · 建 Issue 同事务发号（命令层）
# ══════════════════════════════════════════════════════════════════════


def test_create_issue_allocates_keys_in_creation_order(world):
    res = commands.create_issue(
        _cred(DEV),
        project_id=PRJ,
        title="带两个阶段",
        phases=_phases(2),
        path=world["path"],
    )
    assert res.ok, res.to_dict()
    keys = [task["task_key"] for task in res.data["tasks"]]
    assert keys == ["T-00-001", "T-00-002"]
    seq = world["conn"].execute(
        "SELECT next_value FROM project_task_seq WHERE project_id = ?", (PRJ,)
    ).fetchone()
    assert seq[0] == 3

    res2 = commands.create_issue(
        _cred(DEV),
        project_id=PRJ,
        title="再加一个",
        phases=_phases(1, start=9),
        path=world["path"],
    )
    assert res2.ok, res2.to_dict()
    assert res2.data["tasks"][0]["task_key"] == "T-00-003"
    row = world["conn"].execute(
        "SELECT task_key, project_id FROM flow_tasks WHERE id = ?",
        (res2.data["tasks"][0]["id"],),
    ).fetchone()
    assert row["task_key"] == "T-00-003"
    assert row["project_id"] == PRJ


def test_task_key_lookup_hits_claim_and_delivery(world):
    res = commands.create_issue(
        _cred(DEV),
        project_id=PRJ,
        title="按编号操作",
        phases=_phases(1),
        assignee=DEV,
        path=world["path"],
    )
    assert res.ok, res.to_dict()

    claimed = commands.claim(
        _cred(DEV), task_id="T-00-001", lease_seconds=120, path=world["path"]
    )
    assert claimed.ok and claimed.http_status == 201, claimed.to_dict()
    assert claimed.data["task_key"] == "T-00-001"
    assert claimed.data["task_id"] == res.data["tasks"][0]["id"]
    fence = claimed.data["fence"]

    delivered = commands.submit_delivery(
        _cred(DEV),
        task_id="T-00-001",
        fence=fence,
        artifacts=[{"kind": "git_commit", "uri": "repo@deadbeef", "sha256": "a" * 64}],
        path=world["path"],
    )
    assert delivered.ok, delivered.to_dict()

    # 未知编号 ⇒ 与查无同口径
    missing = commands.claim(
        _cred(DEV), task_id="T-99-999", lease_seconds=120, path=world["path"]
    )
    assert not missing.ok and missing.http_status == 404


def test_duplicate_key_across_projects_fails_closed(world):
    conn = world["conn"]
    fx.add_project(conn, OTHER_PRJ, task_required=False)
    conn.execute(
        "INSERT INTO project_task_seq (project_id, next_value) VALUES (?, 1)", (OTHER_PRJ,)
    )
    conn.commit()
    first = commands.create_issue(
        _cred(DEV), project_id=PRJ, title="A", phases=_phases(1), path=world["path"]
    )
    assert first.ok, first.to_dict()
    # 另一个项目的任务也手工占上同一个 T-00-001（跨项目撞号）
    other_issue = "issue-other"
    conn.execute(
        "INSERT INTO issues (id, project_id, title, issue_key) VALUES (?, ?, 'o', 'PRJ2-1')",
        (other_issue, OTHER_PRJ),
    )
    conn.execute(
        "INSERT INTO flow_phases (id, issue_id, title, sequence) VALUES ('ph-o', ?, 'p', 1)",
        (other_issue,),
    )
    conn.execute(
        "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status,"
        " assignee, task_key, project_id) VALUES ('task-o', 'ph-o', ?, 't', 1, 'open',"
        " '', 'T-00-001', ?)",
        (other_issue, OTHER_PRJ),
    )
    conn.commit()
    # 撞号 ⇒ 解析不唯一 ⇒ fail closed（404 同口径）
    claimed = commands.claim(
        _cred(DEV), task_id="T-00-001", lease_seconds=120, path=world["path"]
    )
    assert not claimed.ok and claimed.http_status == 404
    # 精确 id 仍然照常
    by_id = commands.claim(
        _cred(DEV),
        task_id=first.data["tasks"][0]["id"],
        lease_seconds=120,
        path=world["path"],
    )
    assert by_id.ok, by_id.to_dict()


def test_rollback_does_not_consume_number(world):
    conn = world["conn"]
    conn.execute("BEGIN")
    key = tk.allocate_task_key(conn, PRJ)
    assert key == "T-00-001"
    conn.rollback()
    assert (
        conn.execute(
            "SELECT next_value FROM project_task_seq WHERE project_id = ?", (PRJ,)
        ).fetchone()
        is None
    )
    # 被 task_required 拒的建 Issue 也不开号
    rejected = commands.create_issue(
        _cred(DEV), project_id=PRJ, title="无 Task", path=world["path"]
    )
    assert not rejected.ok and rejected.http_status == 400
    assert rejected.data["reason"] == "task_required"
    assert (
        conn.execute(
            "SELECT next_value FROM project_task_seq WHERE project_id = ?", (PRJ,)
        ).fetchone()
        is None
    )
    # 下一次成功建的 Issue 仍然拿到 001
    ok = commands.create_issue(
        _cred(DEV), project_id=PRJ, title="有 Task", phases=_phases(1), path=world["path"]
    )
    assert ok.ok, ok.to_dict()
    assert ok.data["tasks"][0]["task_key"] == "T-00-001"


# ══════════════════════════════════════════════════════════════════════
# 4 · task_required（默认 ON）+ task_key_mode=off
# ══════════════════════════════════════════════════════════════════════


def test_task_required_default_on_and_legacy_rows_still_readable(world):
    # 默认 ON：无 Task 新 Issue 被拒
    rejected = commands.create_issue(
        _cred(DEV), project_id=PRJ, title="零 Task", path=world["path"]
    )
    assert not rejected.ok and rejected.http_status == 400
    assert rejected.data["reason"] == "task_required"

    created = commands.create_issue(
        _cred(DEV), project_id=PRJ, title="带 Task", phases=_phases(1), path=world["path"]
    )
    assert created.ok, created.to_dict()
    issue_id = created.data["story_id"]

    # 项目置 OFF ⇒ 无 Task 也能建（存量风格）
    off = commands.update_task_settings(
        _cred(OWNER), project_id=PRJ, task_required=False, path=world["path"]
    )
    assert off.ok, off.to_dict()
    assert off.data["changed"] is True
    legacy = commands.create_issue(
        _cred(DEV), project_id=PRJ, title="零 Task 放行", path=world["path"]
    )
    assert legacy.ok, legacy.to_dict()

    # 再置回 ON：存量零 Task Issue 照常可读（不追溯失败）
    back = commands.update_task_settings(
        _cred(OWNER), project_id=PRJ, task_required=True, path=world["path"]
    )
    assert back.ok, back.to_dict()
    detail = flow_db.get_issue(issue_id)
    assert detail is not None
    # 存量零 Task Issue 详情照常读（HTTP 层见下）
    assert flow_db.get_issue(legacy.data["story_id"]) is not None


def test_task_key_mode_off_issues_no_number_and_no_seq_row(world):
    off = commands.update_task_settings(
        _cred(OWNER), project_id=PRJ, task_key_mode="off", path=world["path"]
    )
    assert off.ok, off.to_dict()
    res = commands.create_issue(
        _cred(DEV), project_id=PRJ, title="不发号", phases=_phases(2), path=world["path"]
    )
    assert res.ok, res.to_dict()
    assert [t["task_key"] for t in res.data["tasks"]] == ["", ""]
    conn = world["conn"]
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM project_task_seq WHERE project_id = ?", (PRJ,)
        ).fetchone()[0]
        == 0
    )
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM flow_tasks WHERE id IN (?, ?)",
            (res.data["tasks"][0]["id"], res.data["tasks"][1]["id"]),
        ).fetchone()[0]
        == 2
    )
    # 依然能按 id 认领
    claimed = commands.claim(
        _cred(DEV),
        task_id=res.data["tasks"][0]["id"],
        lease_seconds=120,
        path=world["path"],
    )
    assert claimed.ok, claimed.to_dict()
    assert claimed.data["task_key"] == ""


def test_custom_prefix_and_padding_apply_to_new_keys(world):
    changed = commands.update_task_settings(
        _cred(OWNER),
        project_id=PRJ,
        task_key_prefix="AB",
        task_key_padding=4,
        path=world["path"],
    )
    assert changed.ok, changed.to_dict()
    res = commands.create_issue(
        _cred(DEV), project_id=PRJ, title="自定义格式", phases=_phases(1), path=world["path"]
    )
    assert res.ok, res.to_dict()
    assert res.data["tasks"][0]["task_key"] == "AB-00-0001"


def test_seed_sets_next_value_and_keeps_existing_rows_null(world):
    conn = world["conn"]
    # 存量：off 模式建过一个 Task（task_key NULL）
    commands.update_task_settings(
        _cred(OWNER), project_id=PRJ, task_key_mode="off", path=world["path"]
    )
    legacy = commands.create_issue(
        _cred(DEV), project_id=PRJ, title="存量", phases=_phases(1), path=world["path"]
    )
    assert legacy.ok, legacy.to_dict()
    legacy_task = legacy.data["tasks"][0]["id"]
    commands.update_task_settings(
        _cred(OWNER), project_id=PRJ, task_key_mode="auto", path=world["path"]
    )
    # seed next_value=93（已有 92 条手工编号）
    tk.seed_next_value(conn, PRJ, 93)
    conn.commit()
    # 存量行保持 NULL，不回填
    assert (
        conn.execute(
            "SELECT task_key FROM flow_tasks WHERE id = ?", (legacy_task,)
        ).fetchone()[0]
        is None
    )
    nxt = commands.create_issue(
        _cred(DEV), project_id=PRJ, title="下一条", phases=_phases(1), path=world["path"]
    )
    assert nxt.ok, nxt.to_dict()
    assert nxt.data["tasks"][0]["task_key"] == "T-00-093"
    assert (
        conn.execute(
            "SELECT next_value FROM project_task_seq WHERE project_id = ?", (PRJ,)
        ).fetchone()[0]
        == 94
    )


# ══════════════════════════════════════════════════════════════════════
# 5 · HTTP：PATCH task-settings / 详情暴露 task_key / claim 响应
# ══════════════════════════════════════════════════════════════════════


@pytest.fixture()
def http_world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    w.add_project(PRJ)
    # 夹具默认 task_required=0；本文件要验生产默认 ⇒ 显式打开
    w._conn.execute("UPDATE projects SET task_required = 1 WHERE id = ?", (PRJ,))
    w._conn.commit()
    w.add_member("uid-maint", "maintainer", project_id=PRJ)
    w.add_member("uid-dev", "developer", project_id=PRJ)
    w.add_member("uid-owner", "owner", project_id=PRJ)
    try:
        yield w
    finally:
        w.close()


def _tok(w: World, uid: str) -> str:
    token = w.mint(uid, label=f"{uid}-label")
    w.add_account(uid, owner_uid=f"{uid}-owner")
    return token


def _call(w, method, target, *, token=None, body=None, headers=None):
    merged = dict(headers or {})
    if token:
        merged["Authorization"] = f"Bearer {token}"
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode()
    if body is not None:
        merged["Content-Type"] = "application/json"
    return w.app.handle(method, target, merged, payload)


def test_http_task_settings_patch_roundtrip_and_permissions(http_world):
    w = http_world
    maint = _tok(w, "uid-maint")
    dev = _tok(w, "uid-dev")

    patched = _call(
        w,
        "PATCH",
        f"/v1/projects/{PRJ}/task-settings",
        token=maint,
        body={"task_key_prefix": "AB", "task_key_padding": 4, "task_required": False},
        headers={"Idempotency-Key": "idem-ts-1"},
    )
    assert patched.status == 200, patched.payload
    assert patched.payload["task_key_prefix"] == "AB"
    assert patched.payload["task_key_padding"] == 4
    assert patched.payload["task_required"] is False
    assert patched.payload["changed"] is True

    # 同值 ⇒ 200 changed=false，不写第二条事件
    again = _call(
        w,
        "PATCH",
        f"/v1/projects/{PRJ}/task-settings",
        token=maint,
        body={"task_key_prefix": "AB"},
        headers={"Idempotency-Key": "idem-ts-2"},
    )
    assert again.status == 200 and again.payload["changed"] is False
    events = w._conn.execute(
        "SELECT COUNT(*) FROM domain_events WHERE action = 'project.task_settings_changed'"
    ).fetchone()[0]
    assert events == 1
    # payload 记录 from / to
    row = w._conn.execute(
        "SELECT payload_json FROM domain_events WHERE action = 'project.task_settings_changed'"
    ).fetchone()
    payload = json.loads(row["payload_json"])
    assert payload["from"]["task_key_prefix"] == "T"
    assert payload["to"]["task_key_prefix"] == "AB"
    assert payload["to"]["task_required"] == 0

    # developer 无权（project:update = maintainer+）
    denied = _call(
        w,
        "PATCH",
        f"/v1/projects/{PRJ}/task-settings",
        token=dev,
        body={"task_key_mode": "off"},
        headers={"Idempotency-Key": "idem-ts-3"},
    )
    assert denied.status == 403
    # 未知字段 / 空 body / 非法值都是 400
    unknown = _call(
        w,
        "PATCH",
        f"/v1/projects/{PRJ}/task-settings",
        token=maint,
        body={"task_key_mode": "off", "sneaky": 1},
        headers={"Idempotency-Key": "idem-ts-4"},
    )
    assert unknown.status == 400 and unknown.payload["details"]["reason"] == "unknown_body_field"
    empty = _call(
        w,
        "PATCH",
        f"/v1/projects/{PRJ}/task-settings",
        token=maint,
        body={},
        headers={"Idempotency-Key": "idem-ts-5"},
    )
    assert empty.status == 400 and empty.payload["details"]["reason"] == "no_task_settings"
    bad = _call(
        w,
        "PATCH",
        f"/v1/projects/{PRJ}/task-settings",
        token=maint,
        body={"task_key_prefix": "lower"},
        headers={"Idempotency-Key": "idem-ts-6"},
    )
    assert bad.status == 400 and bad.payload["details"]["reason"] == "invalid_task_settings"


def test_http_create_paths_expose_task_key_and_claim_by_key(http_world):
    w = http_world
    maint = _tok(w, "uid-maint")
    dev = _tok(w, "uid-dev")

    # 默认 ON：无 Task ⇒ 400 task_required
    rejected = _call(
        w,
        "POST",
        f"/v1/projects/{PRJ}/issues",
        token=dev,
        body={"title": "无 Task"},
    )
    assert rejected.status == 400, rejected.payload
    assert rejected.payload["details"]["reason"] == "task_required"

    created = _call(
        w,
        "POST",
        f"/v1/projects/{PRJ}/issues",
        token=dev,
        body={
            "title": "带 Task",
            "phases": [{"title": "P1", "tasks": [{"title": "T1"}]}],
        },
    )
    assert created.status == 201, created.payload
    task = created.payload["tasks"][0]
    assert task["task_key"] == "T-00-001"

    detail = _call(w, "GET", f"/v1/issues/{created.payload['issue_key']}", token=dev)
    assert detail.status == 200
    assert detail.payload["tasks"][0]["task_key"] == "T-00-001"

    claimed = _call(
        w,
        "POST",
        "/v1/tasks/T-00-001/claims",
        token=dev,
        body={"lease_seconds": 120},
        headers={"Idempotency-Key": "idem-claim-key-1"},
    )
    assert claimed.status == 201, claimed.payload
    assert claimed.payload["task_key"] == "T-00-001"
    assert claimed.payload["task_id"] == task["id"]

    # 项目读侧也带新字段
    listing = _call(w, "GET", "/v1/projects", token=maint)
    assert listing.status == 200, listing.payload
    items = {item["id"]: item for item in listing.payload["items"]}
    assert items[PRJ]["task_key_mode"] == "auto"
    assert items[PRJ]["task_key_prefix"] == "T"
    assert items[PRJ]["task_key_padding"] == 3
    assert items[PRJ]["task_required"] is True


# ══════════════════════════════════════════════════════════════════════
# 6 · 升级窗口：老库（052 之前）自愈 + 读侧兜底
# ══════════════════════════════════════════════════════════════════════


def test_old_db_self_heals_and_falls_back(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    path = tmp_path / "old.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ, task_required=True)
    # 拆掉 052 的全部落点，模拟 051 时代的库
    conn.execute("DROP TRIGGER IF EXISTS trg_task_key_immutable")
    conn.execute("DROP INDEX IF EXISTS idx_ft_task_key")
    conn.execute("DROP TABLE IF EXISTS project_task_seq")
    for col in ("task_key", "project_id"):
        conn.execute(f"ALTER TABLE flow_tasks DROP COLUMN {col}")
    for col in ("task_key_mode", "task_key_prefix", "task_key_padding", "task_required"):
        conn.execute(f"ALTER TABLE projects DROP COLUMN {col}")
    conn.commit()
    # 读侧兜底（缺列 ⇒ 生产默认）
    row = conn.execute("SELECT * FROM projects WHERE id = ?", (PRJ,)).fetchone()
    assert tk.task_key_mode_of(row) == "auto"
    assert tk.task_key_prefix_of(row) == "T"
    assert tk.task_key_padding_of(row) == 3
    assert tk.task_required_of(row) is True
    # 自愈：补列 + 表 + 索引
    flow_db.ensure_task_key_columns(conn)
    conn.commit()
    assert {"task_key", "project_id"} <= _columns(conn, "flow_tasks")
    assert conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE name = 'project_task_seq'"
    ).fetchone()[0] == 1
