"""037 生命周期基座：完成策略快照 + lifecycle/归档列（只做 schema、快照与读模型）。

真源：``docs/design/work-item-status-and-roles.md`` §3.0 / §8.1。

本卡**只做**三件事，验收逐条对应：

1. **schema 幂等** —— 新库由 ``CREATE TABLE`` 带列；老库由 ``ensure_schema()``
   补列（跑两遍不炸）；历史行留空，不按今天的项目模式倒推策略。
2. **创建时快照** —— ``create_issue`` 在**同一事务**里读项目 ``operating_mode``
   并解析一次：``solo`` ⇒ ``human_confirm``、``team`` ⇒ ``independent``；
   写进 ``issues.completion_policy`` 之后，项目模式再怎么 PATCH 都不动在途行。
3. **读模型** —— Issue 行返回 ``lifecycle_version`` / ``completion_policy`` /
   ``verifier_uid`` / 归档留痕（``archived_at`` + ``archived_at_ms`` /
   ``archive_reason`` / ``archived_by``）；老库缺列时给常量，不 500。

**不做**（下一张卡）：``resolved -> done/reopen`` 迁移、归档守卫、HTTP 新接口；
本文件也不碰生产库（全部临时库）。
"""

from __future__ import annotations

import sqlite3
from typing import Any

import _flow_foundation_db as fx
import pytest

from shepherd.api import reads
from shepherd.flow import commands, lifecycle_policy, subjects
from shepherd.flow import db as flow_db

PRJ = "prj-lc"
OWNER = "human-h1"
DEV = "agent-a"

#: 037 落到 ``issues`` 上的列（§8.1 的最小可验收集 + 时间/计数留痕）
_LIFECYCLE_COLUMNS = (
    "lifecycle_version_id",
    "completion_policy",
    "reporter_uid",
    "creator_uid",
    "assigner_uid",
    "verifier_uid",
    "assigned_at_ms",
    "resolved_at_ms",
    "verified_at_ms",
    "refused_at_ms",
    "closed_at_ms",
    "reopen_count",
    "archive_reason",
    "archived_by",
)

_LEGACY_ISSUES_DDL = """
CREATE TABLE issues (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    content     TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'open',
    assignee    TEXT NOT NULL DEFAULT '',
    user_id     TEXT NOT NULL DEFAULT '',
    source_type TEXT NOT NULL DEFAULT '',
    source_ref  TEXT NOT NULL DEFAULT '',
    created_by_incarnation TEXT NOT NULL DEFAULT '',
    owner       TEXT NOT NULL DEFAULT '',
    reply_channel TEXT NOT NULL DEFAULT 'none',
    flow        TEXT NOT NULL DEFAULT '',
    flow_status TEXT NOT NULL DEFAULT '',
    type        TEXT NOT NULL DEFAULT 'story',
    issue_key   TEXT NOT NULL DEFAULT '',
    issue_number INTEGER NOT NULL DEFAULT 0,
    parent_issue_id TEXT NOT NULL DEFAULT '',
    project_id  TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    archived_at TEXT
);
INSERT INTO issues (id, title, status, archived_at)
VALUES ('story-legacy', '历史行', 'done', '2026-01-01 00:00:00');
"""


def _columns(path: str, table: str = "issues") -> set[str]:
    conn = sqlite3.connect(path)
    try:
        return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
    finally:
        conn.close()


def _scalar(path: str, sql: str, params: tuple[Any, ...] = ()) -> Any:
    conn = sqlite3.connect(path)
    try:
        row = conn.execute(sql, params).fetchone()
    finally:
        conn.close()
    return None if row is None else row[0]


# ══════════════════════════════════════════════════════════════════════════
# ① 解析器（纯函数，不碰库）
# ══════════════════════════════════════════════════════════════════════════


def test_resolver_maps_team_to_independent_and_everything_else_to_human():
    assert lifecycle_policy.resolve_completion_policy("team") == "independent"
    assert lifecycle_policy.resolve_completion_policy("solo") == "human_confirm"
    # 首尾空白按写入侧口径剥掉（``projects.normalize_operating_mode`` 同样 strip）
    assert lifecycle_policy.resolve_completion_policy(" team ") == "independent"
    # 解析不了就保守：缺列 / 空 / 未知 / 大小写不同 ⇒ 人类确认
    for value in ("", None, "Team", "TEAM", "unknown", "project_default"):
        assert lifecycle_policy.resolve_completion_policy(value) == "human_confirm"


def test_valid_policy_rejects_empty_and_project_default():
    assert lifecycle_policy.is_valid_completion_policy("independent")
    assert lifecycle_policy.is_valid_completion_policy("human_confirm")
    # 空串 = 未快照，不是一种策略；``project_default`` 是解析输入，绝不落库
    for value in ("", None, "project_default", "human-confirm"):
        assert not lifecycle_policy.is_valid_completion_policy(value)


# ══════════════════════════════════════════════════════════════════════════
# ② schema：新库 / 老库 / 幂等
# ══════════════════════════════════════════════════════════════════════════


def test_new_db_carries_lifecycle_columns(tmp_path):
    path = str(tmp_path / "flow-new.db")
    conn = fx.make_db(path)
    conn.close()
    columns = _columns(path)
    missing = [name for name in _LIFECYCLE_COLUMNS if name not in columns]
    assert not missing, f"新库缺列：{missing}"


def test_ensure_schema_is_idempotent_and_keeps_rows(tmp_path, monkeypatch):
    path = str(tmp_path / "flow-idem.db")
    conn = fx.make_db(path)
    conn.execute(
        "INSERT INTO issues (id, title, completion_policy) VALUES ('story-x', 't', ?)",
        (lifecycle_policy.COMPLETION_POLICY_HUMAN_CONFIRM,),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(flow_db, "DB_PATH", path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", path)

    flow_db.ensure_schema()
    flow_db.ensure_schema()  # 第二遍必须是空操作（否则 duplicate column）

    assert _scalar(path, "SELECT completion_policy FROM issues WHERE id = 'story-x'") == (
        lifecycle_policy.COMPLETION_POLICY_HUMAN_CONFIRM
    )


def test_legacy_db_is_upgraded_with_empty_snapshot_and_keeps_history(tmp_path, monkeypatch):
    path = str(tmp_path / "flow-legacy.db")
    raw = sqlite3.connect(path)
    raw.executescript(_LEGACY_ISSUES_DDL)
    raw.commit()
    raw.close()

    monkeypatch.setattr(flow_db, "DB_PATH", path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", path)
    flow_db.ensure_schema(check_baseline=False)

    columns = _columns(path)
    missing = [name for name in _LIFECYCLE_COLUMNS if name not in columns]
    assert not missing, f"老库补列失败：{missing}"

    # 历史行：不伪造策略、不伪造版本，也不改原状态
    row = sqlite3.connect(path).execute(
        "SELECT status, lifecycle_version_id, completion_policy, verifier_uid,"
        " reopen_count, archive_reason, archived_by FROM issues WHERE id = 'story-legacy'"
    ).fetchone()
    assert row[0] == "done"
    assert row[1:] == ("", "", "", 0, "", "")


def test_legacy_row_is_readable_through_data_layer(tmp_path, monkeypatch):
    path = str(tmp_path / "flow-legacy-read.db")
    raw = sqlite3.connect(path)
    raw.executescript(_LEGACY_ISSUES_DDL)
    raw.commit()
    raw.close()

    monkeypatch.setattr(flow_db, "DB_PATH", path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", path)
    flow_db.ensure_schema(check_baseline=False)

    issue = flow_db.get_issue_opt("story-legacy")
    assert issue is not None
    assert issue.completion_policy == ""
    assert issue.lifecycle_version_id == ""
    assert issue.archived_at == "2026-01-01 00:00:00"


def test_issue_lifecycle_select_falls_back_when_columns_absent():
    """老库（补列之前）上读面给常量，不拼出不存在的列。"""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE issues (id TEXT PRIMARY KEY)")
    try:
        fragment = reads._issue_lifecycle_select(conn)
    finally:
        conn.close()
    for name, fallback in reads._ISSUE_LIFECYCLE_COLUMNS:
        assert fallback in fragment, f"{name} 缺列时没有兜底常量"
        assert f"s.{name}" not in fragment, f"{name} 缺列时仍拼了真列"


# ══════════════════════════════════════════════════════════════════════════
# ③ 创建快照（命令层 · 真实事务）
# ══════════════════════════════════════════════════════════════════════════


class Env:
    def __init__(self, conn: sqlite3.Connection, path: str) -> None:
        self.conn = conn
        self.path = path
        self.dev = subjects.Credential(
            DEV, key_label="k-dev", authz_revision=1, owner_uid=OWNER
        )
        self.owner = subjects.Credential(OWNER, key_label="k-owner")

    def create(self, *, project_id: str = PRJ, title: str = "issue") -> str:
        result = commands.create_issue(
            self.dev, project_id=project_id, title=title, content="c", path=self.path
        )
        assert result.ok, result.to_dict()
        return str(result.data["issue_id"])

    def policy_of(self, issue_id: str) -> str:
        row = self.conn.execute(
            "SELECT completion_policy FROM issues WHERE id = ?", (issue_id,)
        ).fetchone()
        assert row is not None
        return str(row["completion_policy"])

    def set_mode(self, mode: str) -> None:
        """走**命令层**（真实 PATCH 路径），不直接 UPDATE 项目行。"""
        result = commands.update_project(
            self.owner, project_id=PRJ, operating_mode=mode, path=self.path
        )
        assert result.ok, result.to_dict()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    path = tmp_path / "flow-lc.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    fx.add_account(conn, DEV, owner_uid=OWNER)
    fx.bind_agent(DEV, OWNER)  # #28 P1 · 归属绑定（版本 1）
    fx.add_account(conn, OWNER, kind="human")
    fx.add_member(conn, DEV, "developer", project_id=PRJ)
    fx.add_member(conn, OWNER, "owner", project_id=PRJ)
    yield Env(conn, str(path))
    conn.close()


def test_solo_project_snapshots_human_confirm(env):
    issue_id = env.create()
    assert env.policy_of(issue_id) == lifecycle_policy.COMPLETION_POLICY_HUMAN_CONFIRM


def test_team_project_snapshots_independent(env):
    env.set_mode("team")
    issue_id = env.create()
    assert env.policy_of(issue_id) == lifecycle_policy.COMPLETION_POLICY_INDEPENDENT


def test_mode_change_does_not_rewrite_in_flight_issue(env):
    """创建时的快照与在途行隔离：先 solo 建、再改 team，老行不动、新行按新策略。"""
    before = env.create(title="in-flight")
    assert env.policy_of(before) == lifecycle_policy.COMPLETION_POLICY_HUMAN_CONFIRM

    env.set_mode("team")
    assert env.policy_of(before) == lifecycle_policy.COMPLETION_POLICY_HUMAN_CONFIRM

    after = env.create(title="after-switch")
    assert env.policy_of(after) == lifecycle_policy.COMPLETION_POLICY_INDEPENDENT

    # 反向：改回 solo 也不能动已建行
    env.set_mode("solo")
    assert env.policy_of(before) == lifecycle_policy.COMPLETION_POLICY_HUMAN_CONFIRM
    assert env.policy_of(after) == lifecycle_policy.COMPLETION_POLICY_INDEPENDENT


def test_create_writes_no_project_default_value(env):
    """库里不存 ``project_default``：只有解析后的两个合法值。"""
    env.set_mode("team")
    team_issue = env.create()
    env.set_mode("solo")
    solo_issue = env.create()
    stored = {
        env.policy_of(team_issue),
        env.policy_of(solo_issue),
    }
    assert stored == {
        lifecycle_policy.COMPLETION_POLICY_INDEPENDENT,
        lifecycle_policy.COMPLETION_POLICY_HUMAN_CONFIRM,
    }
    assert all(lifecycle_policy.is_valid_completion_policy(value) for value in stored)


def test_primitive_create_defaults_to_conservative_policy(tmp_path, monkeypatch):
    """底层原语（trigger 路径）不知道项目 ⇒ 保守快照，绝不空串。"""
    path = str(tmp_path / "flow-primitive.db")
    conn = fx.make_db(path)
    conn.close()
    monkeypatch.setattr(flow_db, "DB_PATH", path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", path)

    unknown = flow_db.create_issue(title="no-mode")
    team = flow_db.create_issue(title="team-mode", operating_mode="team")
    assert unknown.completion_policy == lifecycle_policy.COMPLETION_POLICY_HUMAN_CONFIRM
    assert team.completion_policy == lifecycle_policy.COMPLETION_POLICY_INDEPENDENT
    # 版本表族未落地 ⇒ 未版本化，读面如实空串
    assert unknown.lifecycle_version_id == ""
    assert team.lifecycle_version_id == ""


# ══════════════════════════════════════════════════════════════════════════
# ④ 读模型
# ══════════════════════════════════════════════════════════════════════════


def test_detail_read_exposes_lifecycle_and_archive_fields(env):
    env.set_mode("team")
    issue_id = env.create()

    detail = reads.get_issue(env.conn, issue_id, DEV)
    assert detail is not None
    assert detail["completion_policy"] == lifecycle_policy.COMPLETION_POLICY_INDEPENDENT
    assert detail["lifecycle_version_id"] == ""
    assert detail["lifecycle_version"] == ""
    assert detail["verifier_uid"] == ""
    assert detail["archived_at"] == ""
    assert detail["archived_at_ms"] == 0
    assert detail["archive_reason"] == ""
    assert detail["archived_by"] == ""


def test_list_read_exposes_lifecycle_fields(env):
    issue_id = env.create()
    page = reads.list_issues(env.conn, PRJ, DEV)
    items = page["items"]
    assert [item["issue_id"] for item in items] == [issue_id]
    item = items[0]
    assert item["completion_policy"] == lifecycle_policy.COMPLETION_POLICY_HUMAN_CONFIRM
    assert "lifecycle_version" in item
    assert "verifier_uid" in item
    assert "archive_reason" in item
    assert "archived_by" in item
