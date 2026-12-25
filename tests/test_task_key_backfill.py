"""task_key 批量回填（0.6.1 · #312）—— 命令层 + CLI 定向测试。

设计依据 · Design: docs/design/work-item-status-and-roles.md §8.8

钉住的判据（错了会静默改错号 / 留下半截状态的那一类）：

1. ``--dry-run`` 不写库：不写 ``flow_tasks.task_key``、不涨 revision、不写事件、
   不建 / 不动 ``project_task_seq``、守卫表为空；只输出「将分配」的映射。
2. 按创建顺序分配（``rowid, id``）：序号从 ``--from N`` 起逐条 +1；999 进位
   （``T-00-999`` → ``T-01-001``）；格式与 ``format_task_key`` 同源（prefix /
   padding / batch_segment）。
3. 已有 ``task_key`` 的行一律不动、不重号；只处理 ``task_key IS NULL``。
4. 空项目（0 条待补）成功且零写入。
5. 撞号（项目内 / 遗留 ``project_id=''`` 命名空间）⇒ 整批失败（409
   ``task_key_conflict`` + ``conflicts``），**一行都不写**（不留半截状态）。
6. 写入中途失败 ⇒ 整笔回滚（先前已改的行回到 NULL、无事件、守卫表为空）。
7. 每项走 #326 的受守卫改号：``task.task_key_changed`` 事件带 reason
   ``backfill-task-keys`` / actor；守卫表最终为空；直接 UPDATE 仍被触发器拦住。
8. 游标联动：``project_task_seq.next_value`` 抬到 ``max(当前, from+n)``（只抬不降），
   之后 ``append_task`` 不再与回填的号撞号。
9. 权限沿用 ``task:reassign``（maintainer 档）—— developer 拒绝；CLI 默认操作者 =
   项目唯一 owner。

定向测试：不跑全量 pytest。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys

import _flow_foundation_db as fx
import pytest

from shepherd import cli
from shepherd.flow import commands, subjects

PRJ = "prj-1"
OTHER_PRJ = "prj-2"
ISSUE = "issue-1"
PHASE = "phase-1"

OWNER = "human-h1"  # 项目唯一 owner（CLI 默认操作者）
MAINT = "uid-maint"  # agent maintainer
DEV = "uid-dev"  # agent developer
OUTSIDER = "uid-outsider"

REASON = commands.BACKFILL_TASK_KEYS_REASON


# ── 夹具 · Fixture ────────────────────────────────────────────────────────


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """临时 flow 库：两个项目（PRJ 有成员与一个 Issue + Phase；OTHER_PRJ 空）。"""
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    path = tmp_path / "flow-backfill.db"
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(path))
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ, task_required=True)
    fx.add_project(conn, OTHER_PRJ, task_required=True)
    fx.add_account(conn, OWNER, kind="human")
    fx.add_member(conn, OWNER, "owner")
    fx.add_account(conn, MAINT, owner_uid=OWNER)
    fx.bind_agent(MAINT, OWNER)
    fx.add_member(conn, MAINT, "maintainer")
    fx.add_account(conn, DEV, owner_uid=OWNER)
    fx.bind_agent(DEV, OWNER)
    fx.add_member(conn, DEV, "developer")
    fx.add_account(conn, OUTSIDER, kind="human")  # 有账号、不是 PRJ 成员
    # OTHER_PRJ 是「空项目」场景：给 MAINT maintainer 身份，但没有 owner（CLI 默认操作者解析为空）
    fx.add_member(conn, MAINT, "maintainer", project_id=OTHER_PRJ)
    _issue(conn, ISSUE, PRJ)
    conn.execute(
        "INSERT INTO flow_phases (id, issue_id, title, sequence) VALUES (?, ?, '阶段一', 1)",
        (PHASE, ISSUE),
    )
    conn.commit()
    return {"conn": conn, "path": str(path)}


def _issue(conn: sqlite3.Connection, issue_id: str, project_id: str) -> None:
    conn.execute(
        "INSERT INTO issues (id, title, status, project_id, created_at, updated_at, revision)"
        " VALUES (?, ?, 'in_progress', ?, '2026-12-26 00:00:00', '2026-12-26 00:00:00', 0)",
        (issue_id, f"标题-{issue_id}", project_id),
    )
    conn.commit()


def _task(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    task_key: str | None = None,
    issue_id: str = ISSUE,
    phase_id: str = PHASE,
    project_id: str = PRJ,
    revision: int = 0,
) -> None:
    conn.execute(
        "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status, assignee,"
        " task_key, project_id, revision) VALUES (?, ?, ?, ?, 1, 'open', '', ?, ?, ?)",
        (task_id, phase_id, issue_id, f"任务-{task_id}", task_key, project_id, revision),
    )
    conn.commit()


def _cred(uid: str) -> subjects.Credential:
    return subjects.Credential(uid=uid, key_label=f"k-{uid}", authz_revision=1, owner_uid=OWNER)


def _human(uid: str = OWNER) -> subjects.Account:
    return subjects.Account(uid=uid, kind="human", status="active", source="cli")


def _row(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row:
    return conn.execute("SELECT * FROM flow_tasks WHERE id = ?", (task_id,)).fetchone()


def _events(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM domain_events WHERE action = ? ORDER BY id",
        ("task.task_key_changed",),
    ).fetchall()


def _guard_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM task_key_rekey_guard").fetchall()


def _seq(conn: sqlite3.Connection, project_id: str = PRJ) -> int | None:
    row = conn.execute(
        "SELECT next_value FROM project_task_seq WHERE project_id = ?", (project_id,)
    ).fetchone()
    return int(row[0]) if row is not None else None


def _set_project_format(
    conn: sqlite3.Connection,
    *,
    prefix: str = "T",
    padding: int = 3,
    batch_segment: int = 1,
    mode: str = "auto",
    project_id: str = PRJ,
) -> None:
    conn.execute(
        "UPDATE projects SET task_key_prefix = ?, task_key_padding = ?,"
        " task_key_batch_segment = ?, task_key_mode = ? WHERE id = ?",
        (prefix, padding, batch_segment, mode, project_id),
    )
    conn.commit()


# ── ① dry-run 不写库；真跑按创建顺序补齐 + 审计 / 守卫表 ────────────────────


def test_dry_run_writes_nothing_then_real_run_assigns_in_creation_order(world):
    conn, path = world["conn"], world["path"]
    # 故意让 id 的字典序与插入序相反：分配必须按创建顺序（rowid），不是 id 字母序
    _task(conn, "task-zzz")
    _task(conn, "task-mmm")
    _task(conn, "task-aaa")

    dry = commands.backfill_task_keys(
        _cred(MAINT), project_id=PRJ, from_number=1, dry_run=True, path=path
    )
    assert dry.ok, dry.to_dict()
    assert dry.http_status == 200
    assert dry.data["dry_run"] is True
    assert dry.data["count"] == 3
    assert dry.data["changed"] == 0
    assert dry.data["next_value"] == 4
    assert [(i["task_id"], i["task_key"]) for i in dry.data["items"]] == [
        ("task-zzz", "T-00-001"),
        ("task-mmm", "T-00-002"),
        ("task-aaa", "T-00-003"),
    ]
    # 一行都没写：task_key 仍 NULL、revision 未涨、无事件、守卫表空、无序列行
    for tid in ("task-zzz", "task-mmm", "task-aaa"):
        row = _row(conn, tid)
        assert row["task_key"] is None
        assert int(row["revision"]) == 0
    assert _events(conn) == []
    assert _guard_rows(conn) == []
    assert _seq(conn) is None

    real = commands.backfill_task_keys(_cred(MAINT), project_id=PRJ, from_number=1, path=path)
    assert real.ok, real.to_dict()
    assert real.data["dry_run"] is False
    assert real.data["count"] == 3
    assert real.data["changed"] == 3
    assert real.data["next_value"] == 4
    assert [(i["task_id"], i["task_key"], i["revision"]) for i in real.data["items"]] == [
        ("task-zzz", "T-00-001", 1),
        ("task-mmm", "T-00-002", 1),
        ("task-aaa", "T-00-003", 1),
    ]
    for tid, expected in (("task-zzz", "T-00-001"), ("task-mmm", "T-00-002"), ("task-aaa", "T-00-003")):
        row = _row(conn, tid)
        assert row["task_key"] == expected
        assert row["project_id"] == PRJ  # 写回项目命名空间
        assert int(row["revision"]) == 1
        # Task 身份 / 内容不动
        assert row["status"] == "open" and row["assignee"] == ""
        assert row["issue_id"] == ISSUE and row["phase_id"] == PHASE
        assert row["title"] == f"任务-{tid}"

    # 每条一个审计事件：task.task_key_changed，带 reason / actor / old→new
    events = _events(conn)
    assert len(events) == 3
    for event, (tid, new_key) in zip(
        events,
        [("task-zzz", "T-00-001"), ("task-mmm", "T-00-002"), ("task-aaa", "T-00-003")],
    ):
        assert event["resource_type"] == "task"
        assert event["resource_id"] == tid
        assert event["actor_uid"] == MAINT
        assert int(event["before_rev"]) == 0 and int(event["after_rev"]) == 1
        payload = json.loads(event["payload_json"])
        assert payload["task_id"] == tid
        assert payload["issue_id"] == ISSUE
        assert payload["old_task_key"] == ""
        assert payload["new_task_key"] == new_key
        assert payload["actor_uid"] == MAINT
        assert payload["reason"] == REASON == "backfill-task-keys"
        assert payload["revision"] == 1
        assert payload["authz_action"] == "task:reassign"
        assert isinstance(payload["changed_at_ms"], int) and payload["changed_at_ms"] > 0

    assert _guard_rows(conn) == []
    assert _seq(conn) == 4

    # 无旁路：直接 UPDATE 仍被不可变触发器拦住（守卫表空 = 没有常开白名单）
    with pytest.raises(sqlite3.IntegrityError, match="task_key_immutable"):
        conn.execute("UPDATE flow_tasks SET task_key = 'T-00-099' WHERE id = 'task-zzz'")
    conn.rollback()
    assert _row(conn, "task-zzz")["task_key"] == "T-00-001"

    # 游标联动：后续 append_task 拿到 from+n（不撞号）
    appended = commands.append_task(
        _cred(MAINT), issue_id=ISSUE, title="回填之后追加", path=path
    )
    assert appended.ok and appended.http_status == 201, appended.to_dict()
    assert appended.data["task_key"] == "T-00-004"
    assert _seq(conn) == 5


# ── ② 已有 key 不动、不重号；--from 起点；999 进位 ──────────────────────────


def test_existing_keys_are_left_alone_and_from_sets_the_start(world):
    conn, path = world["conn"], world["path"]
    _task(conn, "task-null-1", revision=2)
    _task(conn, "task-keep", task_key="T-00-005", revision=7)
    _task(conn, "task-null-2", revision=1)
    _task(conn, "task-null-3", revision=0)

    res = commands.backfill_task_keys(_cred(MAINT), project_id=PRJ, from_number=10, path=path)
    assert res.ok, res.to_dict()
    assert res.data["count"] == 3
    assert res.data["next_value"] == 13
    assert [(i["task_id"], i["task_key"]) for i in res.data["items"]] == [
        ("task-null-1", "T-00-010"),
        ("task-null-2", "T-00-011"),
        ("task-null-3", "T-00-012"),
    ]
    # 已有 key 的行一字不动（含 revision）、不占号
    kept = _row(conn, "task-keep")
    assert kept["task_key"] == "T-00-005"
    assert int(kept["revision"]) == 7
    # 空行 revision 各自 +1
    assert int(_row(conn, "task-null-1")["revision"]) == 3
    assert int(_row(conn, "task-null-2")["revision"]) == 2
    assert int(_row(conn, "task-null-3")["revision"]) == 1
    # 事件只给被回填的三条
    assert [e["resource_id"] for e in _events(conn)] == [
        "task-null-1",
        "task-null-2",
        "task-null-3",
    ]
    assert _seq(conn) == 13

    # 再跑一次：已无 NULL 行 ⇒ 0 条、零写入
    again = commands.backfill_task_keys(_cred(MAINT), project_id=PRJ, from_number=1, path=path)
    assert again.ok and again.data["count"] == 0 and again.data["changed"] == 0
    assert again.data["items"] == []
    assert again.data["next_value"] == 13  # 游标只抬不降
    assert _seq(conn) == 13
    assert len(_events(conn)) == 3


def test_batch_rollover_at_999_and_padding_prefix(world):
    conn, path = world["conn"], world["path"]
    _task(conn, "task-a")
    _task(conn, "task-b")

    res = commands.backfill_task_keys(_cred(MAINT), project_id=PRJ, from_number=999, path=path)
    assert res.ok, res.to_dict()
    assert [i["task_key"] for i in res.data["items"]] == ["T-00-999", "T-01-001"]
    assert res.data["next_value"] == 1001
    assert _seq(conn) == 1001

    # 项目编号设置同源：无批次段 + 两位前缀 + padding=3
    _set_project_format(conn, prefix="OR", padding=3, batch_segment=0, mode="off")
    _task(conn, "task-or-1")
    _task(conn, "task-or-2")
    res2 = commands.backfill_task_keys(_cred(MAINT), project_id=PRJ, from_number=483, path=path)
    assert res2.ok, res2.to_dict()
    assert [(i["task_id"], i["task_key"]) for i in res2.data["items"]] == [
        ("task-or-1", "OR-483"),
        ("task-or-2", "OR-484"),
    ]
    assert res2.data["mode"] == "off"
    assert res2.data["next_value"] == 1001  # 已更高 ⇒ 只抬不降
    assert _seq(conn) == 1001


# ── ③ 空项目 ──────────────────────────────────────────────────────────────


def test_empty_project_is_a_successful_noop(world):
    conn, path = world["conn"], world["path"]
    res = commands.backfill_task_keys(_cred(MAINT), project_id=OTHER_PRJ, from_number=5, path=path)
    assert res.ok, res.to_dict()
    assert res.data["count"] == 0 and res.data["changed"] == 0
    assert res.data["items"] == []
    assert res.data["next_value"] == 1  # 无序列行 ⇒ 默认下一条 1（与 allocator 首次发号一致）
    assert _seq(conn, OTHER_PRJ) is None  # 0 条待补 ⇒ 不建序列行
    assert _events(conn) == []
    assert _guard_rows(conn) == []

    dry = commands.backfill_task_keys(
        _cred(MAINT), project_id=OTHER_PRJ, from_number=5, dry_run=True, path=path
    )
    assert dry.ok and dry.data["count"] == 0 and dry.data["items"] == []


# ── ④ 撞号 ⇒ 整批失败（一行都不写）；失败回滚 ──────────────────────────────


@pytest.mark.parametrize("dry_run", [False, True])
def test_conflict_aborts_the_whole_batch(world, dry_run: bool):
    conn, path = world["conn"], world["path"]
    _task(conn, "task-a")  # 计划 T-00-001
    _task(conn, "task-b")  # 计划 T-00-002 → 撞 legacy
    _task(conn, "task-keep", task_key="T-00-003")  # 项目内已占 T-00-003
    _task(conn, "task-c")  # 计划 T-00-004
    # 遗留命名空间（project_id=''）的存量行占 T-00-002
    _task(conn, "task-legacy", task_key="T-00-002", project_id="")

    res = commands.backfill_task_keys(
        _cred(MAINT), project_id=PRJ, from_number=1, dry_run=dry_run, path=path
    )
    assert not res.ok
    assert res.code == "task_key_conflict"
    assert res.http_status == 409
    conflicts = res.data["conflicts"]
    assert {
        (c["task_key"], c["task_id"], c["conflict_task_id"], c["conflict_project_id"])
        for c in conflicts
    } == {
        ("T-00-002", "task-b", "task-legacy", ""),
        ("T-00-003", "task-c", "task-keep", PRJ),
    }

    # 整批未执行：没有半截状态
    for tid in ("task-a", "task-b", "task-c"):
        row = _row(conn, tid)
        assert row["task_key"] is None
        assert int(row["revision"]) == 0
    assert _row(conn, "task-keep")["task_key"] == "T-00-003"
    assert _row(conn, "task-legacy")["task_key"] == "T-00-002"
    assert _events(conn) == []
    assert _guard_rows(conn) == []
    assert _seq(conn) is None


def test_conflict_with_project_row_and_no_partial_writes(world):
    conn, path = world["conn"], world["path"]
    _task(conn, "task-a")  # → T-00-001
    _task(conn, "task-b")  # → T-00-002 撞同项目已有行
    _task(conn, "task-taken", task_key="T-00-002")

    res = commands.backfill_task_keys(_cred(MAINT), project_id=PRJ, from_number=1, path=path)
    assert not res.ok and res.code == "task_key_conflict"
    assert [(c["task_id"], c["task_key"], c["conflict_task_id"]) for c in res.data["conflicts"]] == [
        ("task-b", "T-00-002", "task-taken")
    ]
    # 第一条（T-00-001）也**不能**先写进去 —— 整批回滚语义
    assert _row(conn, "task-a")["task_key"] is None
    assert int(_row(conn, "task-a")["revision"]) == 0
    assert _events(conn) == [] and _guard_rows(conn) == [] and _seq(conn) is None


def test_mid_batch_write_failure_rolls_back_everything(world, monkeypatch):
    """写入阶段第 2 条失败 ⇒ 第 1 条也必须回滚（不留半截状态 / 守卫行 / 游标）。"""
    conn, path = world["conn"], world["path"]
    _task(conn, "task-a")
    _task(conn, "task-b")
    _task(conn, "task-c")

    real = commands._apply_rekey_task_row
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            return None, commands._fail(commands.CODE_TASK_KEY_CONFLICT, "simulated failure")
        return real(*args, **kwargs)

    monkeypatch.setattr(commands, "_apply_rekey_task_row", flaky)
    res = commands.backfill_task_keys(_cred(MAINT), project_id=PRJ, from_number=1, path=path)
    assert not res.ok and res.code == "task_key_conflict"
    assert calls["n"] == 2  # 第 3 条根本没轮上
    for tid in ("task-a", "task-b", "task-c"):
        row = _row(conn, tid)
        assert row["task_key"] is None
        assert int(row["revision"]) == 0
    assert _events(conn) == []
    assert _guard_rows(conn) == []
    assert _seq(conn) is None


# ── ⑤ 权限沿用 task:reassign（maintainer 档） ──────────────────────────────


@pytest.mark.parametrize("uid", [DEV, OUTSIDER])
def test_permission_denied_leaves_db_untouched(world, uid: str):
    conn, path = world["conn"], world["path"]
    _task(conn, "task-a")
    res = commands.backfill_task_keys(
        _cred(uid), project_id=PRJ, from_number=1, path=path
    )
    assert not res.ok
    assert res.http_status in (403, 404)
    assert res.code in ("forbidden_role", "project_hidden", "forbidden_project")
    assert _row(conn, "task-a")["task_key"] is None
    assert _events(conn) == [] and _guard_rows(conn) == [] and _seq(conn) is None


def test_unauthenticated_and_bad_args_are_rejected(world):
    conn, path = world["conn"], world["path"]
    _task(conn, "task-a")
    assert not commands.backfill_task_keys(None, project_id=PRJ, from_number=1, path=path).ok
    for bad in (0, -1, True):
        res = commands.backfill_task_keys(
            _cred(MAINT), project_id=PRJ, from_number=bad, path=path
        )
        assert not res.ok and res.code == "invalid_argument", bad
    missing = commands.backfill_task_keys(
        _cred(MAINT), project_id="prj-nope", from_number=1, path=path
    )
    assert not missing.ok and missing.code == "project_not_found"
    assert _row(conn, "task-a")["task_key"] is None


def test_project_owner_is_allowed(world):
    """owner ≥ maintainer ⇒ 项目唯一 owner（人类，CLI 默认操作者）也能回填。"""
    conn, path = world["conn"], world["path"]
    _task(conn, "task-a")
    res = commands.backfill_task_keys(
        subjects.Credential(uid=OWNER),
        project_id=PRJ,
        from_number=1,
        path=path,
        account=_human(),
    )
    assert res.ok, res.to_dict()
    assert _row(conn, "task-a")["task_key"] == "T-00-001"
    assert _events(conn)[0]["actor_uid"] == OWNER


# ── ⑥ CLI（人用）────────────────────────────────────────────────────────────


def _ns(**kwargs) -> argparse.Namespace:
    base = {
        "command": "project",
        "project_action": "backfill-task-keys",
        "name": PRJ,
        "from_number": 1,
        "dry_run": False,
        "actor": None,
    }
    base.update(kwargs)
    return argparse.Namespace(**base)


def test_cli_dry_run_and_real_run(world, capsys):
    conn = world["conn"]
    _task(conn, "task-a")
    _task(conn, "task-b")

    rc = cli._handle_project(_ns(dry_run=True))
    assert rc == 0
    out = capsys.readouterr().out
    assert "dry-run project=prj-1" in out
    assert "count=2" in out and "next_value=3" in out
    assert "  task-a -> T-00-001" in out
    assert "  task-b -> T-00-002" in out
    assert _row(conn, "task-a")["task_key"] is None
    assert _seq(conn) is None

    rc = cli._handle_project(_ns())
    assert rc == 0
    out = capsys.readouterr().out
    assert "ok project=prj-1" in out
    assert "count=2" in out and "next_value=3" in out
    assert "  task-a -> T-00-001" in out
    assert _row(conn, "task-a")["task_key"] == "T-00-001"
    assert _row(conn, "task-b")["task_key"] == "T-00-002"
    assert _seq(conn) == 3


def test_cli_errors_and_actor_resolution(world, capsys):
    conn = world["conn"]
    _task(conn, "task-a")

    # 参数非法 ⇒ 2
    assert cli._handle_project(_ns(from_number=0)) == 2
    # 项目不存在 ⇒ 1
    assert cli._handle_project(_ns(name="nope")) == 1
    # 没有 owner 又没有 --as ⇒ 2（不猜操作者）
    assert cli._handle_project(_ns(name=OTHER_PRJ)) == 2
    assert "pass --as" in capsys.readouterr().err
    # developer --as ⇒ 权限不足 ⇒ 1
    assert cli._handle_project(_ns(actor=DEV)) == 1
    assert "forbidden_role" in capsys.readouterr().err
    # 一次都没写
    assert _row(conn, "task-a")["task_key"] is None
    assert _events(conn) == [] and _seq(conn) is None

    # 显式 --as owner 成功
    assert cli._handle_project(_ns(actor=OWNER)) == 0
    assert _row(conn, "task-a")["task_key"] == "T-00-001"


def test_cli_parser_wires_backfill_subcommand(monkeypatch):
    argv = [
        "shepherd", "project", "backfill-task-keys", "prj-1",
        "--from", "5", "--dry-run", "--as", OWNER,
    ]
    monkeypatch.setattr(sys, "argv", argv)
    args = cli._parse_args()
    assert args.command == "project"
    assert args.project_action == "backfill-task-keys"
    assert args.name == "prj-1"
    assert args.from_number == 5
    assert args.dry_run is True
    assert args.actor == OWNER
