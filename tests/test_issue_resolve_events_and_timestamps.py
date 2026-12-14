"""#69 生命周期事件正名 + 时间戳读写 + 移除不可达 ``closed`` 的终态身份。

覆盖：

1. resolve 发正式事件 ``issue.resolved``，兼容期（0.1.x）同一次 resolve 随发一条
   deprecated alias ``story.completed``（payload 带 ``alias_of`` / ``deprecated``）；
   两条事件共用同一 before/after revision，revision 只 bump 一次。
2. ``resolved_at_ms``：resolve 在同一 UPDATE 落毫秒时间戳；重复 resolve 不重写；
   reopen 不清除（历史是历史）；老库缺该列时 resolve 不炸。
3. API 读面暴露五个生命周期时间戳整数键；老库缺列 fallback ``0``。
4. ``TERMINAL_STATUSES`` / ``AUTO_ARCHIVE_STATUSES`` 只剩 ``done``，不可达的
   ``closed`` 不再有终态身份（``STATUS_CLOSED`` 仅 deprecated 常量）。
"""

from __future__ import annotations

import sqlite3

import _flow_foundation_db as fx
import pytest

from shepherd.api import reads
from shepherd.flow import commands, completion, events, subjects
from shepherd.flow import db as flow_db
from shepherd.flow import lifecycle_actions as la

PRJ = "prj-lc69"
OWNER = "human-h1"
DEV = "agent-a"
MAINTAINER = "agent-b"

_TS_KEYS = (
    "assigned_at_ms",
    "resolved_at_ms",
    "verified_at_ms",
    "refused_at_ms",
    "closed_at_ms",
)


class Env:
    def __init__(self, conn: sqlite3.Connection, path: str) -> None:
        self.conn = conn
        self.path = path
        self.dev = subjects.Credential(
            DEV, key_label="k-dev", authz_revision=1, owner_uid=OWNER
        )
        self.maintainer = subjects.Credential(
            MAINTAINER, key_label="k-mnt", authz_revision=1, owner_uid=OWNER
        )

    def ready(self) -> str:
        """建一条 in_progress 且 Task 已 resolved 的 Issue（无 Gate 的 Flow）。"""
        result = commands.create_issue(
            self.dev,
            project_id=PRJ,
            title="issue",
            content="c",
            flow="coding-flow",
            phases=[
                {"key": "build", "title": "build", "tasks": [{"title": "t1"}]},
            ],
        )
        assert result.ok, result.to_dict()
        issue_id = str(result.data["issue_id"])
        flow_db.update_story_status(issue_id, "in_progress")
        self.conn.execute(
            "UPDATE issues SET owner = '' WHERE id = ?", (issue_id,)
        )
        self.conn.execute(
            "UPDATE flow_tasks SET status = 'resolved' WHERE issue_id = ?",
            (issue_id,),
        )
        self.conn.commit()
        return issue_id

    def row(self, issue_id: str) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM issues WHERE id = ?", (issue_id,)
        ).fetchone()
        assert row is not None, issue_id
        return row

    def lifecycle_events(self, issue_id: str) -> list:
        return [
            e
            for e in events.list_after(0, conn=self.conn)
            if e.resource_id == issue_id
            and e.action in ("issue.resolved", "story.completed")
        ]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    path = tmp_path / "flow-69.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    for uid in (DEV, MAINTAINER):
        fx.add_account(conn, uid, owner_uid=OWNER)
        fx.bind_agent(uid, OWNER)
    fx.add_account(conn, OWNER, kind="human")
    fx.add_member(conn, DEV, "developer", project_id=PRJ)
    fx.add_member(conn, MAINTAINER, "maintainer", project_id=PRJ)
    fx.add_member(conn, OWNER, "owner", project_id=PRJ)
    yield Env(conn, str(path))
    conn.close()


# ══════════════════════════════════════════════════════════════════════════
# A. resolved 事件正名 + 一版 deprecated alias
# ══════════════════════════════════════════════════════════════════════════


def test_resolve_emits_issue_resolved_and_deprecated_alias(env: Env):
    iid = env.ready()
    before_rev = int(env.row(iid)["revision"])

    result = commands.complete(env.maintainer, story_id=iid)
    assert result.ok, result.to_dict()
    assert result.data["status"] == "resolved"

    emitted = env.lifecycle_events(iid)
    assert [e.action for e in emitted] == ["issue.resolved", "story.completed"]
    canonical, alias = emitted

    # 两条事件共用同一 before/after revision；revision 只 bump 一次
    assert canonical.before_rev == before_rev
    assert canonical.after_rev == before_rev + 1
    assert alias.before_rev == before_rev
    assert alias.after_rev == before_rev + 1
    assert int(env.row(iid)["revision"]) == before_rev + 1

    assert canonical.payload["status"] == "resolved"
    assert "gate_mode" in canonical.payload and "gates" in canonical.payload
    assert "alias_of" not in canonical.payload

    assert alias.payload["status"] == "resolved"
    assert alias.payload["gate_mode"] == canonical.payload["gate_mode"]
    assert alias.payload["gates"] == canonical.payload["gates"]
    assert alias.payload["alias_of"] == "issue.resolved"
    assert alias.payload["deprecated"] is True

    # 重复 resolve：幂等，不重发事件、不改 revision / 时间戳
    resolved_at = int(env.row(iid)["resolved_at_ms"])
    again = commands.complete(env.maintainer, story_id=iid)
    assert again.ok and again.data["changed"] is False
    assert len(env.lifecycle_events(iid)) == 2
    assert int(env.row(iid)["revision"]) == before_rev + 1
    assert int(env.row(iid)["resolved_at_ms"]) == resolved_at


# ══════════════════════════════════════════════════════════════════════════
# B. resolved_at_ms 写入 / 幂等 / reopen 保留 / 老库缺列
# ══════════════════════════════════════════════════════════════════════════


def test_resolve_writes_resolved_at_ms_and_reopen_keeps_history(env: Env):
    iid = env.ready()
    fixed = 1_700_000_111_222

    first = completion.resolve_issue(iid, now_ms=fixed)
    assert first["changed"] is True
    assert int(env.row(iid)["resolved_at_ms"]) == fixed

    # 重复 resolve（已 resolved）：不重写、不改时间
    second = completion.resolve_issue(iid, now_ms=fixed + 50_000)
    assert second["changed"] is False
    assert int(env.row(iid)["resolved_at_ms"]) == fixed

    # 打回：状态回 in_progress，resolved_at_ms 作为历史结论保留
    env.conn.execute(
        "UPDATE issues SET owner = ?, completion_policy = 'human_confirm' WHERE id = ?",
        (OWNER, iid),
    )
    env.conn.commit()
    reopened = la.reopen_resolved(
        env.conn, iid, actor_uid=OWNER, actor_kind="human", reason="返工"
    )
    assert reopened["status"] == "in_progress"
    assert int(env.row(iid)["resolved_at_ms"]) == fixed


def test_resolve_does_not_crash_when_resolved_at_ms_column_missing(env: Env):
    """旧库缺 ``resolved_at_ms`` 列：按 guard.table_columns 口径跳过，不 500。"""
    iid = env.ready()
    env.conn.execute("ALTER TABLE issues DROP COLUMN resolved_at_ms")
    env.conn.commit()
    cols = {str(r[1]) for r in env.conn.execute("PRAGMA table_info(issues)")}
    assert "resolved_at_ms" not in cols

    result = completion.resolve_issue(iid, conn=env.conn, now_ms=123_456)
    env.conn.commit()
    assert result["status"] == "resolved"
    assert result["changed"] is True
    assert str(env.row(iid)["status"]) == "resolved"


# ══════════════════════════════════════════════════════════════════════════
# API 读面：五个时间戳键存在；老库缺列 fallback 0
# ══════════════════════════════════════════════════════════════════════════


def test_issue_read_surface_exposes_five_timestamp_keys(env: Env):
    iid = env.ready()
    result = commands.complete(env.maintainer, story_id=iid)
    assert result.ok, result.to_dict()

    detail = reads.get_issue(env.conn, iid, OWNER)
    assert detail is not None
    for key in _TS_KEYS:
        assert key in detail, f"读面缺时间戳键 {key}"
        assert isinstance(detail[key], int), f"{key} 必须是整数"
    assert detail["resolved_at_ms"] > 0
    # refused / closed 状态当前不可达：两个键保留但恒 0
    assert detail["refused_at_ms"] == 0
    assert detail["closed_at_ms"] == 0


def test_issue_rows_from_legacy_schema_get_zero_timestamps():
    """老库（缺生命周期时间戳列）：读面 fallback 0，不 500。"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE issues ("
        "id TEXT PRIMARY KEY, project_id TEXT, title TEXT, status TEXT,"
        " revision INTEGER, owner TEXT, assignee TEXT, flow TEXT,"
        " updated_at TEXT, created_at TEXT)"
    )
    conn.execute(
        "INSERT INTO issues VALUES ('i-old', 'prj', 't', 'open', 0, '', '', '',"
        " '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
    )
    fragment = reads._issue_lifecycle_select(conn)
    row = conn.execute(
        "SELECT id, project_id, title, status, revision, owner AS story_owner,"
        " assignee, flow, updated_at, created_at, "
        + fragment
        + " FROM issues"
    ).fetchone()
    assert row is not None
    detail = reads._issue_row(row)
    for key in _TS_KEYS:
        assert detail[key] == 0, key
    conn.close()


# ══════════════════════════════════════════════════════════════════════════
# C. 不可达 closed 不再有终态身份
# ══════════════════════════════════════════════════════════════════════════


def test_terminal_and_auto_archive_sets_only_done(env: Env):
    assert la.TERMINAL_STATUSES == (la.STATUS_DONE,)
    assert la.AUTO_ARCHIVE_STATUSES == (la.STATUS_DONE,)
    assert "closed" not in la.TERMINAL_STATUSES
    assert "closed" not in la.AUTO_ARCHIVE_STATUSES
    assert la.STATUS_CLOSED == "closed"  # deprecated 常量保留一版

    # done 仍是终态：常规迁移一律 already_terminal
    iid = env.ready()
    env.conn.execute("UPDATE issues SET status = 'done' WHERE id = ?", (iid,))
    env.conn.commit()
    with pytest.raises(la.LifecycleError) as caught:
        la.reopen_resolved(
            env.conn,
            iid,
            actor_uid=OWNER,
            actor_kind="human",
            reason="回归",
        )
    assert caught.value.code == la.CODE_ALREADY_TERMINAL
