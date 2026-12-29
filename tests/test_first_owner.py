"""First Owner 第一责任人（#285）—— 首次 Task claim 自动 assignee、不可变与转交。

范围（0.4.0 卡 3 · ``docs/design/work-item-status-and-roles.md`` §2.1）：

1. ``issues`` 增加 ``first_owner_uid`` / ``first_owner_at_ms``（迁移 051 + 运行时自愈）；
2. 首次 claim 该 Issue 任意 Task 时（同一事务）：
   - Issue 尚无 assignee ⇒ 自动把 assignee 设为领取者（写 assigner_uid / assigned_at_ms）；
   - 记录 first_owner_uid / first_owner_at_ms（不可变）；
   - Issue 已有 assignee 时**不覆盖**，只记录 first_owner；
3. 多 Task 协作：第一责任人 / 当前 Assignee **不阻断**其他人领取该 Issue 的其它 Task
   （不再有「Issue 已被认领 ⇒ claim 409」的规则；冲突只看 Task 的 claim / 租约）；
4. 转交走 ``issue:assign_own``（当前经办人）：只改 assignee，不改 first_owner；
   归档 / 撤回指派 / 再 claim 都不清空、不改写 first_owner；
5. 读面 / 事件：Issue 详情投影 first_owner；``issue.first_owner_set`` 事件带
   ``first_owner_uid`` / ``first_owner_at_ms`` / ``task_id``，在 Issue 事件流里可读；
6. 首次 claim **不改写** Issue 状态（First Owner 投影本身只写 assignee / first_owner 列）——
   但 0.8.2 · #540 起，**同一个 claim 事务**里的任务聚合投影写手会把受管态
   （``open`` / ``assigned``）的 Issue 推到 ``in_progress``（``issue.status_projected``）：
   那是投影写入，不走 ``require_primary_flow``（该守卫只守 ``db.update_story_status``
   这条 legacy 显式迁移路）；``reopen`` / 终态不被投影改动。
   设计口径见 docs/design/work-item-status-and-roles.md §2.1 / §3.0.1 / §8.16。

定向测试（不跑全量、不起网关）。
"""

from __future__ import annotations

import json
import sqlite3

import _flow_foundation_db as fx
import pytest
from _api_world import World as ApiWorld

from shepherd.api import reads
from shepherd.flow import commands, events, subjects
from shepherd.flow import db as flow_db
from shepherd.flow.db import FlowBindingError
from shepherd.migration_runner import MigrationRunner

PRJ = "prj-owner"
OWNER = "human-h1"
DEV = "agent-a"     # developer（首个领取者）
DEV2 = "agent-b"    # developer（第二个 Task 的领取者 / 转交目标）
DEV3 = "agent-g"    # developer（无关第三人）
MAINT = "agent-m"   # maintainer
REPORTER = "agent-r"  # reporter
NOW_MS = 1_700_000_000_000


# ══════════════════════════════════════════════════════════════════════════
# 夹具
# ══════════════════════════════════════════════════════════════════════════

@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    path = tmp_path / "first-owner.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    fx.add_account(conn, DEV, owner_uid=OWNER)
    fx.add_account(conn, DEV2, owner_uid=OWNER)
    fx.add_account(conn, DEV3, owner_uid=OWNER)
    fx.add_account(conn, MAINT, owner_uid=OWNER)
    fx.add_account(conn, REPORTER, owner_uid=OWNER)
    fx.add_account(conn, OWNER, kind="human")
    for uid in (DEV, DEV2, DEV3, MAINT, REPORTER):
        fx.bind_agent(uid, OWNER)
    # add_member 必须在 bind_agent 之后（夹具在已绑定时补 self 授权）
    fx.add_member(conn, DEV, "developer", project_id=PRJ)
    fx.add_member(conn, DEV2, "developer", project_id=PRJ)
    fx.add_member(conn, DEV3, "developer", project_id=PRJ)
    fx.add_member(conn, MAINT, "maintainer", project_id=PRJ)
    fx.add_member(conn, REPORTER, "reporter", project_id=PRJ)
    fx.add_member(conn, OWNER, "owner", project_id=PRJ)
    yield World(conn, str(path))
    conn.close()


class World:
    def __init__(self, conn: sqlite3.Connection, path: str) -> None:
        self.conn = conn
        self.path = path
        self.cred = {
            uid: subjects.Credential(uid, key_label=f"k-{uid}", authz_revision=1, owner_uid=OWNER)
            for uid in (DEV, DEV2, DEV3, MAINT, REPORTER)
        }

    # ── 造数据 ────────────────────────────────────────────────
    def issue(self, *, tasks: tuple[str, ...] = ("t1",), flow: str = "coding-flow",
              assignee: str = "") -> str:
        result = commands.create_issue(
            self.cred[DEV],
            project_id=PRJ,
            title="first owner",
            content="c",
            flow=flow,
            assignee=assignee,
            phases=[{
                "key": "build",
                "title": "build",
                "tasks": [{"title": title} for title in tasks],
            }],
        )
        assert result.ok, result.to_dict()
        return str(result.data["issue_id"])

    def task_ids(self, issue_id: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT id FROM flow_tasks WHERE issue_id = ? ORDER BY sequence, id",
            (issue_id,),
        ).fetchall()
        assert rows, issue_id
        return [str(row[0]) for row in rows]

    def claim(self, uid: str, task_id: str, **kwargs):
        return commands.claim(
            self.cred[uid], task_id=task_id, lease_seconds=120, now_ms=NOW_MS, **kwargs
        )

    def assign(self, uid: str, issue_id: str, target, **kwargs):
        return commands.assign_issue(
            self.cred[uid], issue_id=issue_id, assignee_uid=target, **kwargs
        )

    # ── 查数据 ────────────────────────────────────────────────
    def row(self, issue_id: str) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
        assert row is not None, issue_id
        return row

    def events(self, issue_id: str, action: str | None = None) -> list:
        return [
            e
            for e in events.list_after(0, conn=self.conn)
            if e.resource_id == issue_id and (action is None or e.action == action)
        ]


# ══════════════════════════════════════════════════════════════════════════
# A. Schema：迁移 051 + 运行时自愈（兼容旧库）
# ══════════════════════════════════════════════════════════════════════════

def _columns(db_path: str, table: str = "issues") -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    finally:
        conn.close()


def test_fresh_schema_has_first_owner_columns(world):
    columns = _columns(world.path)
    assert {"first_owner_uid", "first_owner_at_ms"} <= columns


def test_ensure_schema_self_heals_old_db_and_keeps_existing_rows(tmp_path):
    """老库（缺两列）走 ``ensure_schema()`` 自愈：补列 + 存量行默认空值、原数据不丢。"""
    db_path = str(tmp_path / "old.db")
    conn = fx.make_db(db_path)
    conn.execute(
        "INSERT INTO issues (id, title, content, status, assignee, project_id) "
        "VALUES ('iss-old', 'old', '', 'open', '', 'prj')"
    )
    conn.commit()
    conn.execute("ALTER TABLE issues DROP COLUMN first_owner_uid")
    conn.execute("ALTER TABLE issues DROP COLUMN first_owner_at_ms")
    conn.commit()
    conn.close()
    assert "first_owner_uid" not in _columns(db_path)

    old = (flow_db.DB_PATH, flow_db.FLOW_DB_PATH)
    flow_db.DB_PATH = flow_db.FLOW_DB_PATH = db_path
    try:
        flow_db.ensure_schema()
    finally:
        flow_db.DB_PATH, flow_db.FLOW_DB_PATH = old

    assert {"first_owner_uid", "first_owner_at_ms"} <= _columns(db_path)
    check = sqlite3.connect(db_path)
    try:
        row = check.execute(
            "SELECT title, first_owner_uid, first_owner_at_ms FROM issues WHERE id = 'iss-old'"
        ).fetchone()
    finally:
        check.close()
    assert row == ("old", "", 0)


def test_migration_051_adds_columns_and_is_idempotent(tmp_path):
    """版本化迁移 051：在缺列的库上补列；账本记住后二次运行不再执行。"""
    db_path = str(tmp_path / "mig.db")
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE issues (id TEXT PRIMARY KEY, title TEXT NOT NULL)")
    conn.commit()
    conn.close()

    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    source = (
        __import__("pathlib").Path(__file__).resolve().parents[1]
        / "src" / "shepherd" / "migrations" / "051_issue_first_owner.sql"
    )
    (migrations_dir / source.name).write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    runner = MigrationRunner(db_path, str(migrations_dir))

    applied = runner.run_all()
    assert [m.version for m in applied] == [51]
    assert {"first_owner_uid", "first_owner_at_ms"} <= _columns(db_path)
    assert runner.run_all() == []  # 账本生效：重放不再执行


def test_legacy_db_without_first_owner_columns_degrades_to_empty_and_claim_still_works(world):
    """老库（缺 051 两列）：读面给常量不 500；claim 照常成功，但不写第一责任人。"""
    issue_id = world.issue()
    task_id = world.task_ids(issue_id)[0]
    for column in ("first_owner_uid", "first_owner_at_ms"):
        world.conn.execute(f"ALTER TABLE issues DROP COLUMN {column}")
    world.conn.commit()
    assert not ({"first_owner_uid", "first_owner_at_ms"} & _columns(world.path))

    detail = reads.get_issue(world.conn, issue_id, DEV)
    assert detail is not None, "缺列不能让详情接口 500"
    assert detail["first_owner_uid"] == ""
    assert detail["first_owner_at_ms"] == 0

    result = world.claim(DEV, task_id)
    assert result.ok, result.to_dict()
    assert world.row(issue_id)["assignee"] == "", "缺列时整段投影跳过（不半写 assignee）"
    assert world.events(issue_id, "issue.first_owner_set") == []


def test_migrations_numbering_is_sequential_through_051():
    """新增迁移按仓库迁移号顺序延（051 跟在 050 之后，无重号）。"""
    from pathlib import Path

    migrations = Path(__file__).resolve().parents[1] / "src" / "shepherd" / "migrations"
    versions = sorted(int(p.name[:3]) for p in migrations.glob("*.sql"))
    assert len(versions) == len(set(versions)), "迁移号不得重号"
    assert max(versions) >= 51
    assert (migrations / "051_issue_first_owner.sql").exists()


# ══════════════════════════════════════════════════════════════════════════
# B. 首次 claim：自动 assignee + first_owner
# ══════════════════════════════════════════════════════════════════════════

def test_first_claim_on_unassigned_issue_sets_assignee_and_first_owner(world):
    issue_id = world.issue()
    task_id = world.task_ids(issue_id)[0]
    before = world.row(issue_id)
    assert before["assignee"] == "" and before["first_owner_uid"] == ""

    result = world.claim(DEV, task_id)
    assert result.ok and result.http_status == 201, result.to_dict()

    row = world.row(issue_id)
    assert row["assignee"] == DEV, "Issue 尚无 assignee ⇒ 自动设为领取者"
    assert row["assigner_uid"] == DEV, "自动分配也要写 assigner_uid（与 assign 同一组列）"
    assert row["assigned_at_ms"] == NOW_MS
    assert row["first_owner_uid"] == DEV
    assert row["first_owner_at_ms"] == NOW_MS
    # revision +2（0.8.2 · #540）：First Owner 投影 +1，同一事务里的 Issue 状态投影 +1
    assert row["revision"] == before["revision"] + 2
    assert row["status"] == "in_progress", (
        "0.8.2 · #540：claim ⇔ 任务 in_progress ⇒ Issue 按聚合同步投影到 in_progress"
    )
    projected = world.events(issue_id, "issue.status_projected")
    assert len(projected) == 1
    assert projected[0].payload["trigger"] == "claim"
    assert (projected[0].payload["from_status"], projected[0].payload["to_status"]) == (
        "open",
        "in_progress",
    )

    first = world.events(issue_id, "issue.first_owner_set")
    assert len(first) == 1
    assert first[0].payload == {
        "first_owner_uid": DEV,
        "first_owner_at_ms": NOW_MS,
        "task_id": task_id,
    }
    assert first[0].actor_uid == DEV
    assigned = world.events(issue_id, "issue.assigned")
    assert len(assigned) == 1
    assert assigned[0].payload["from_uid"] == ""
    assert assigned[0].payload["to_uid"] == DEV
    assert assigned[0].payload["authz_action"] == "task:claim"
    assert assigned[0].payload["source"] == "first_claim"
    assert assigned[0].payload["task_id"] == task_id


def test_first_claim_does_not_overwrite_existing_assignee(world):
    issue_id = world.issue()
    assigned = world.assign(MAINT, issue_id, DEV2, reason="先指派")
    assert assigned.ok, assigned.to_dict()
    task_id = world.task_ids(issue_id)[0]
    before = world.row(issue_id)
    assert before["assignee"] == DEV2 and before["assigner_uid"] == MAINT

    result = world.claim(DEV, task_id)
    assert result.ok, result.to_dict()

    row = world.row(issue_id)
    assert row["assignee"] == DEV2, "已有经办人时首次 claim 不覆盖 assignee"
    assert row["assigner_uid"] == before["assigner_uid"] == MAINT
    assert row["assigned_at_ms"] == before["assigned_at_ms"]
    assert row["first_owner_uid"] == DEV, "第一责任人 = 首个领取 Task 的人（不是原经办人）"
    assert row["first_owner_at_ms"] == NOW_MS
    assert len(world.events(issue_id, "issue.assigned")) == 1, "没改 assignee 就不补发 assigned 事件"
    assert len(world.events(issue_id, "issue.first_owner_set")) == 1


def test_failed_claim_does_not_write_first_owner(world):
    """领取被拒（已被别人占租约）⇒ 一行都不写、first_owner 保持空。"""
    issue_id = world.issue()
    task_id = world.task_ids(issue_id)[0]
    assert world.claim(DEV, task_id).ok

    denied = world.claim(DEV2, task_id)
    assert not denied.ok and denied.code == "already_claimed"
    assert denied.http_status == 409

    row = world.row(issue_id)
    assert row["first_owner_uid"] == DEV
    assert row["assignee"] == DEV
    assert len(world.events(issue_id, "issue.first_owner_set")) == 1


# ══════════════════════════════════════════════════════════════════════════
# C. 多 Task 协作：第一责任人 / 当前 Assignee 不阻断其他 Task 领取
# ══════════════════════════════════════════════════════════════════════════

def test_second_task_can_be_claimed_by_another_user_first_owner_unchanged(world):
    """#285 明确不沿用「Issue 已是别人的 ⇒ claim 409」：冲突只看 Task 租约。"""
    issue_id = world.issue(tasks=("t1", "t2"))
    t1, t2 = world.task_ids(issue_id)
    assert world.claim(DEV, t1).ok
    after_first = dict(world.row(issue_id))

    other = world.claim(DEV2, t2)
    assert other.ok and other.http_status == 201, other.to_dict()

    row = world.row(issue_id)
    assert row["first_owner_uid"] == DEV, "第二个领取者不改写第一责任人"
    assert row["first_owner_at_ms"] == after_first["first_owner_at_ms"]
    assert row["assignee"] == DEV, "已有 assignee 不被第二个领取者覆盖"
    assert row["revision"] == after_first["revision"], "只记 first_owner，不碰 Issue 行"
    assert len(world.events(issue_id, "issue.first_owner_set")) == 1
    # 两人各自持有自己 Task 的 active claim
    holders = {
        str(r["task_id"]): str(r["uid"])
        for r in world.conn.execute(
            "SELECT task_id, uid FROM task_claims WHERE state = 'active'"
        ).fetchall()
    }
    assert holders == {t1: DEV, t2: DEV2}


def test_claim_by_non_assignee_is_allowed_when_issue_assigned_to_someone_else(world):
    issue_id = world.issue(tasks=("t1", "t2"))
    assert world.assign(MAINT, issue_id, DEV2).ok
    t1, t2 = world.task_ids(issue_id)

    assert world.claim(DEV, t1).ok, "Issue 经办人是别人，不阻断领取自己的 Task"
    assert world.row(issue_id)["first_owner_uid"] == DEV
    assert world.row(issue_id)["assignee"] == DEV2

    assert world.claim(DEV2, t2).ok
    assert world.row(issue_id)["first_owner_uid"] == DEV
    assert len(world.events(issue_id, "issue.first_owner_set")) == 1


def test_task_level_assignee_rule_is_unchanged(world):
    """Task 自身的 assignee 规则（#285 明确不动）：派给别人的 Task 别人不能领。"""
    issue_id = world.issue(tasks=("t1",))
    task_id = world.task_ids(issue_id)[0]
    world.conn.execute("UPDATE flow_tasks SET assignee = ? WHERE id = ?", (DEV2, task_id))
    world.conn.commit()

    denied = world.claim(DEV, task_id)
    assert not denied.ok and denied.code == "not_task_responsible"
    assert world.row(issue_id)["first_owner_uid"] == ""
    assert world.row(issue_id)["assignee"] == ""


def test_release_and_reclaim_keeps_first_owner(world):
    issue_id = world.issue(tasks=("t1", "t2"))
    t1, t2 = world.task_ids(issue_id)
    first = world.claim(DEV, t1)
    assert first.ok
    released = commands.release_claim(
        world.cred[DEV], claim_id=str(first.data["claim_id"]), reason="released"
    )
    assert released.ok, released.to_dict()

    # 换个人领同一 Task（租约已释放）：first_owner 仍是第一个人
    again = world.claim(DEV2, t1)
    assert again.ok, again.to_dict()
    row = world.row(issue_id)
    assert row["first_owner_uid"] == DEV
    assert row["first_owner_at_ms"] == NOW_MS
    assert len(world.events(issue_id, "issue.first_owner_set")) == 1


# ══════════════════════════════════════════════════════════════════════════
# D. 不可变：转交 / 撤回 / 归档 / 再 claim 都不改 first_owner
# ══════════════════════════════════════════════════════════════════════════

def test_transfer_changes_assignee_only_and_keeps_first_owner(world):
    issue_id = world.issue(tasks=("t1", "t2"))
    t1, t2 = world.task_ids(issue_id)
    assert world.claim(DEV, t1).ok
    assert world.row(issue_id)["assignee"] == DEV

    # 当前经办人经 issue:assign_own 转交（卡 2 通道）
    handover = world.assign(DEV, issue_id, DEV2, reason="转交")
    assert handover.ok, handover.to_dict()
    row = world.row(issue_id)
    assert row["assignee"] == DEV2
    assert row["first_owner_uid"] == DEV, "转交只改 assignee，不改第一责任人"
    assert row["first_owner_at_ms"] == NOW_MS
    assigned = world.events(issue_id, "issue.assigned")
    assert assigned[-1].payload["authz_action"] == "issue:assign_own"

    # 转交后原经办人不能再转交（403），first_owner 照旧
    denied = world.assign(DEV, issue_id, DEV3)
    assert not denied.ok and denied.http_status == 403
    assert world.row(issue_id)["first_owner_uid"] == DEV

    # 新经办人再转手 + maintainer 撤销指派：first_owner 一律不变
    assert world.assign(DEV2, issue_id, DEV3).ok
    assert world.row(issue_id)["first_owner_uid"] == DEV
    unassign = world.assign(MAINT, issue_id, "")
    assert unassign.ok, unassign.to_dict()
    row = world.row(issue_id)
    assert row["assignee"] == ""
    assert row["first_owner_uid"] == DEV
    assert row["first_owner_at_ms"] == NOW_MS

    # 撤回后再有人 claim 别的 Task：不重新写 first_owner、不会自动补 assignee
    assert world.claim(DEV2, t2).ok
    row = world.row(issue_id)
    assert row["first_owner_uid"] == DEV
    assert row["assignee"] == "", "自动设 assignee 只属于首次领取（first_owner 已写之后不补）"
    assert len(world.events(issue_id, "issue.first_owner_set")) == 1


def test_archive_does_not_clear_first_owner(world):
    issue_id = world.issue()
    task_id = world.task_ids(issue_id)[0]
    assert world.claim(DEV, task_id).ok

    archived = flow_db.archive_story(issue_id, conn=world.conn, reason="收纳")
    world.conn.commit()
    assert archived is True

    row = world.row(issue_id)
    assert row["status"] == "archived"
    assert row["first_owner_uid"] == DEV
    assert row["first_owner_at_ms"] == NOW_MS


def test_each_issue_has_its_own_first_owner(world):
    first_issue = world.issue()
    second_issue = world.issue()
    assert world.claim(DEV, world.task_ids(first_issue)[0]).ok
    assert world.claim(DEV2, world.task_ids(second_issue)[0]).ok
    assert world.row(first_issue)["first_owner_uid"] == DEV
    assert world.row(second_issue)["first_owner_uid"] == DEV2


# ══════════════════════════════════════════════════════════════════════════
# E. 守卫：不绕生命周期 / 主 Flow 守卫
# ══════════════════════════════════════════════════════════════════════════

def test_first_claim_projects_in_progress_without_primary_flow(world):
    """⚠️ 契约变更（0.8.2 · #540）：claim 同事务的 Issue 状态投影把 ``open`` 推到
    ``in_progress``，**不走** ``primary_flow_required`` —— 投影不是人迁移，守卫只守
    ``db.update_story_status`` 这条 legacy 显式迁移路（docs/design/work-item-status-and-roles.md
    §3.0.1 / §8.16）。First Owner 投影本身仍只写 assignee / first_owner 列。
    """
    issue_id = world.issue(flow="")
    assert flow_db.get_primary_flow(issue_id, conn=world.conn) is None

    # legacy 裸写状态仍被主 Flow 守卫拒绝：守卫没被绕开，也没被拆掉
    with pytest.raises(FlowBindingError) as excinfo:
        flow_db.update_story_status(issue_id, "in_progress")
    assert excinfo.value.code == "primary_flow_required"
    assert world.row(issue_id)["status"] == "open"

    task_id = world.task_ids(issue_id)[0]
    assert world.claim(DEV, task_id).ok

    row = world.row(issue_id)
    assert row["status"] == "in_progress", "任务进入执行态 ⇒ Issue 按聚合同步投影"
    assert row["first_owner_uid"] == DEV
    assert row["assignee"] == DEV
    projected = world.events(issue_id, "issue.status_projected")
    assert len(projected) == 1
    assert projected[0].payload["trigger"] == "claim"
    assert (projected[0].payload["from_status"], projected[0].payload["to_status"]) == (
        "open",
        "in_progress",
    )

    # 显式 start（生命周期动作）照旧走权限判定：无关 developer 403
    started = commands.start(world.cred[DEV3], story_id=issue_id)
    assert not started.ok and started.http_status == 403
    assert world.row(issue_id)["status"] == "in_progress"


def test_first_claim_with_primary_flow_projects_in_progress(world):
    """有主 Flow：claim 直接投影到 in_progress（0.8.2 · #540）⇒ 显式 start 退化为幂等 no-op。"""
    issue_id = world.issue(flow="coding-flow")
    assert flow_db.get_primary_flow(issue_id, conn=world.conn) is not None
    task_id = world.task_ids(issue_id)[0]

    assert world.claim(DEV, task_id).ok
    assert world.row(issue_id)["status"] == "in_progress"

    # 已是目标态：start 200 + changed=false，不写库、不写事件（与 resolve 的幂等口径一致）
    revision = world.row(issue_id)["revision"]
    started = commands.start(world.cred[DEV], story_id=issue_id)
    assert started.ok, started.to_dict()
    assert started.data["changed"] is False
    assert world.row(issue_id)["status"] == "in_progress"
    assert world.row(issue_id)["revision"] == revision
    assert world.events(issue_id, "issue.started") == []
    assert world.row(issue_id)["first_owner_uid"] == DEV


# ══════════════════════════════════════════════════════════════════════════
# F. 读面 / 事件（Issue 详情 + 事件流 + 审计）
# ══════════════════════════════════════════════════════════════════════════

def test_issue_detail_and_event_stream_expose_first_owner(world):
    issue_id = world.issue()
    task_id = world.task_ids(issue_id)[0]

    before = reads.get_issue(world.conn, issue_id, DEV)
    assert before is not None
    assert before["first_owner_uid"] == "" and before["first_owner_at_ms"] == 0

    assert world.claim(DEV, task_id).ok

    detail = reads.get_issue(world.conn, issue_id, DEV)
    assert detail is not None
    assert detail["first_owner_uid"] == DEV
    assert detail["first_owner_at_ms"] == NOW_MS
    assert detail["assignee"] == DEV
    # 0.8.2 · #540：claim 同事务的 Issue 状态投影把 open → in_progress
    assert detail["status"] == "in_progress"

    # 列表投影同口径
    listed = reads.list_issues(world.conn, PRJ, DEV)["items"]
    item = [row for row in listed if row["issue_id"] == issue_id][0]
    assert item["first_owner_uid"] == DEV
    assert item["first_owner_at_ms"] == NOW_MS

    # Issue 事件流（详情接口背后的同一读函数）：first_owner_set 在流里、payload 带 task_id
    stream = reads.story_events(world.conn, issue_id, after=0, limit=100)["items"]
    actions = [item["action"] for item in stream]
    assert "task.claimed" in actions and "issue.first_owner_set" in actions
    event = [item for item in stream if item["action"] == "issue.first_owner_set"][0]
    assert event["resource_type"] == "issue"
    assert event["payload"] == {
        "first_owner_uid": DEV,
        "first_owner_at_ms": NOW_MS,
        "task_id": task_id,
    }
    assert event["actor_uid"] == DEV


# ══════════════════════════════════════════════════════════════════════════
# G. HTTP 端到端：claim → 详情 read API 投影 first_owner
# ══════════════════════════════════════════════════════════════════════════

@pytest.fixture()
def api_world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = ApiWorld(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _api_call(world, method: str, target: str, *, token: str | None = None, body=None):
    headers = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload:
        headers["Content-Type"] = "application/json"
    return world.app.handle(method, target, headers, payload)


def test_http_claim_then_detail_and_events_show_first_owner(api_world):
    prj, story, phase, task = "prj-ho", "story-ho", "phase-ho", "task-ho"
    api_world.add_project(prj)
    api_world.add_story(story, prj)
    api_world.add_phase(phase, story)
    api_world.add_task(task, phase_id=phase, story_id=story)
    token = api_world.mint("uid-ho", label="ho")
    api_world.add_member("uid-ho", "developer", project_id=prj)

    claimed = _api_call(
        api_world, "POST", f"/v1/tasks/{task}/claims", token=token, body={"lease_seconds": 120}
    )
    assert claimed.status == 201, claimed.payload

    detail = api_world.get(f"/v1/issues/{story}", token=token)
    assert detail.status == 200, detail.payload
    assert detail.payload["first_owner_uid"] == "uid-ho"
    assert detail.payload["first_owner_at_ms"] > 0
    assert detail.payload["assignee"] == "uid-ho"
    # 0.8.2 · #540：claim 同事务的 Issue 状态投影把 open → in_progress
    assert detail.payload["status"] == "in_progress"

    events = api_world.get(f"/v1/issues/{story}/events", token=token)
    assert events.status == 200, events.payload
    actions = [item["action"] for item in events.payload["items"]]
    assert "issue.first_owner_set" in actions
    assert "issue.assigned" in actions
    first = [i for i in events.payload["items"] if i["action"] == "issue.first_owner_set"][0]
    assert first["payload"]["first_owner_uid"] == "uid-ho"
    assert first["payload"]["task_id"] == task
