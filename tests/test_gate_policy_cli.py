"""门禁开关的工具化 · ``shepherd gate status / enable / disable``（本卡验收）。

为什么单独一组用例：门禁是**数据行开关**（``gate_policy``）——没有受控入口时，
开闸只能手写 SQL：谁开的、什么时候开的、重复执行会不会插出两行，全都无人负责。
这组用例钉住三件事：

1. **闭环**：``enable`` → ``status`` 可见 → 重复 ``enable`` 幂等 → ``disable`` → 回到「0 个项目」。
2. **留痕**：每次真变更写且只写一条 ``domain_events``（``gate.policy.enabled|disabled``）；
   幂等命中时**一个字节都不写**。
3. **不骗人**：库/表不存在、项目名查不到 ⇒ 拒绝并说清原因；``status`` 绝不建库；
   ``api --check`` 在 0 个项目时**明写**「门禁未启用，完成/归档不会被拦」。

全局行（``project_id=''``）语义单列：它优先于项目行，所以 ``disable`` 一个项目
不能把全局开闸关掉 —— CLI 必须喊出来（否则人会以为已经关闸）。
"""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

import pytest

from shepherd.api import db as api_db
from shepherd.flow import db as flow_db
from shepherd.flow import events as flow_events
from shepherd.flow import gate
from shepherd.flow import projects as P
import shepherd.cli as cli


# ── 夹具 · Fixtures ──────────────────────────────────────────────────


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """隔离的 flow.db（跑过 ``ensure_schema``）+ 一个真实项目。

    #149：``create_project`` 的 ``created_by`` 走写边界解析 —— ``human:tester``
    必须绑定到账本里的 active human 才能解析成 canonical UID。身份账本同样
    落在 ``tmp_path``（``SHEPHERD_IDENTITY_DB``），不碰生产身份库。
    """
    from shepherd.identity_store import IdentityStore

    db_path = tmp_path / "flow.db"
    monkeypatch.setattr(flow_db, "DB_PATH", str(db_path), raising=False)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(db_path), raising=False)
    identity_path = tmp_path / "identity.db"
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(identity_path))
    with IdentityStore(str(identity_path)) as store:
        store.create_identity("human", uid="0000000000000002", handle="gate-tester")
        store.bind("feishu", "open_id", "tester", "0000000000000002")
    flow_db.ensure_schema()
    project = P.create_project("gate-demo", created_by="human:tester", project_key="GATE")
    return {"path": db_path, "project": project}


def _ns(**kwargs) -> argparse.Namespace:
    base = dict(
        command="gate",
        gate_action="status",
        project=None,
        db=None,
        by=None,
        enforce=False,
    )
    base.update(kwargs)
    return argparse.Namespace(**base)


def _policy_rows(db_path: Path | str) -> list[tuple]:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(
            "SELECT project_id, enforce, updated_at_ms, updated_by FROM gate_policy ORDER BY project_id"
        ).fetchall()
    finally:
        conn.close()


def _gate_events(db_path: Path | str) -> list:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row      # _row_to_event 按列名取值
    try:
        return flow_events.list_after(0, resource_type="gate_policy", conn=conn)
    finally:
        conn.close()


# ── ① 闭环：enable → status → 幂等 → disable ───────────────────────────


def test_enable_status_disable_roundtrip(world, capsys):
    db = str(world["path"])
    pid = world["project"].id

    # 起点：0 个项目开闸 —— status 必须明写「门禁未启用」
    assert cli._handle_gate(_ns(gate_action="status", db=db)) == 0
    out = capsys.readouterr().out
    assert "门禁未启用" in out and "完成/归档不会被拦" in out
    assert _policy_rows(db) == []

    # 开闸
    assert cli._handle_gate(
        _ns(gate_action="enable", project="gate-demo", db=db, by="cli:tester")
    ) == 0
    out = capsys.readouterr().out
    assert "开闸" in out and "enforce=1" in out

    rows = _policy_rows(db)
    assert len(rows) == 1
    project_id, enforce, updated_at_ms, updated_by = rows[0]
    assert project_id == pid                     # name → id 解析过
    assert enforce == 1
    assert updated_at_ms > 0
    assert updated_by == "cli:tester"

    # status 可见（项目 + 是否开闸 + 变更人）
    assert cli._handle_gate(_ns(gate_action="status", db=db)) == 0
    out = capsys.readouterr().out
    assert "yes" in out and "gate-demo" in out and "cli:tester" in out
    assert "已开闸" in out

    # 重复 enable：幂等（不插第二行、时间不变、不写事件、输出说「未变更」）
    before = _policy_rows(db)
    assert cli._handle_gate(
        _ns(gate_action="enable", project="gate-demo", db=db, by="cli:another")
    ) == 0
    out = capsys.readouterr().out
    assert "未变更" in out
    assert _policy_rows(db) == before
    assert [e.action for e in _gate_events(db)] == [gate.ACTION_POLICY_ENABLED]

    # 关闸：状态回「未开闸」，行留着但 enforce=0（不是删行）
    assert cli._handle_gate(_ns(gate_action="disable", project=pid, db=db)) == 0
    capsys.readouterr()
    rows = _policy_rows(db)
    assert len(rows) == 1 and rows[0][1] == 0
    assert cli._handle_gate(_ns(gate_action="status", db=db)) == 0
    out = capsys.readouterr().out
    assert "门禁未启用" in out

    # 事件账本：真变更各一条，幂等那次没有留痕
    assert [e.action for e in _gate_events(db)] == [
        gate.ACTION_POLICY_ENABLED,
        gate.ACTION_POLICY_DISABLED,
    ]


def test_disable_is_idempotent_and_leaves_no_new_row(world):
    db = str(world["path"])
    # 从没开过闸就 disable ⇒ 什么都不写（不插一行 enforce=0 的空壳）
    assert cli._handle_gate(_ns(gate_action="disable", project="gate-demo", db=db)) == 0
    assert _policy_rows(db) == []
    assert _gate_events(db) == []


def test_event_payload_carries_previous_value(world):
    db = str(world["path"])
    assert cli._handle_gate(
        _ns(gate_action="enable", project="gate-demo", db=db, by="cli:tester")
    ) == 0
    assert cli._handle_gate(
        _ns(gate_action="disable", project="gate-demo", db=db, by="cli:tester")
    ) == 0

    enabled, disabled = _gate_events(db)
    assert enabled.payload["previous_enforce"] is None      # 原来没有行
    assert enabled.payload["enforce"] == 1
    assert disabled.payload["previous_enforce"] == 1        # 原来开着
    assert disabled.payload["enforce"] == 0
    assert enabled.actor_uid == "cli:tester"                # 谁改的，进账本


# ── ② 不骗人：查不到项目 / 库表不存在 ⇒ 拒绝并说清 ─────────────────────


def test_unknown_project_is_refused(world, capsys):
    db = str(world["path"])
    assert cli._handle_gate(_ns(gate_action="enable", project="typo-prj", db=db)) == 1
    err = capsys.readouterr().err
    assert "项目不存在" in err and "typo-prj" in err
    assert _policy_rows(db) == []


def test_missing_gate_policy_table_fails_loudly(tmp_path, capsys, monkeypatch):
    db_path = tmp_path / "old.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO projects (id, name) VALUES ('project-old', 'old')")
    conn.commit()
    conn.close()
    monkeypatch.setattr(flow_db, "DB_PATH", str(db_path), raising=False)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(db_path), raising=False)

    assert cli._handle_gate(_ns(gate_action="enable", project="old", db=str(db_path))) == 1
    err = capsys.readouterr().err
    assert "gate_policy 表不存在" in err
    assert "ensure_schema" in err


def test_status_never_creates_the_database(tmp_path, capsys):
    db_path = tmp_path / "nothing-here" / "flow.db"
    assert cli._handle_gate(_ns(gate_action="status", db=str(db_path))) == 0
    out = capsys.readouterr().out
    assert "库不存在" in out and "门禁未启用" in out
    assert not db_path.exists()


# ── ③ 全局行：优先于项目行，disable 一个项目关不掉它 ────────────────────


def test_global_row_wins_and_disable_warns(world, capsys):
    db = str(world["path"])
    assert cli._handle_gate(_ns(gate_action="enable", project="global", db=db)) == 0
    capsys.readouterr()
    rows = _policy_rows(db)
    assert len(rows) == 1 and rows[0][0] == "" and rows[0][1] == 1
    assert rows[0][3] == cli._operator_identity()

    # 项目行 enforce=0，但全局行仍然生效 ⇒ 状态必须是「开闸（来源=全局）」
    assert cli._handle_gate(_ns(gate_action="disable", project="gate-demo", db=db)) == 0
    captured = capsys.readouterr()
    assert "全局行" in captured.err and "仍然会被拦" in captured.err
    assert cli._handle_gate(_ns(gate_action="status", project="gate-demo", db=db)) == 0
    out = capsys.readouterr().out
    assert "yes" in out and "全局" in out

    # 关掉全局行才是真的全关
    assert cli._handle_gate(
        _ns(gate_action="disable", project="(全局)", db=db)
    ) == 0
    assert all(row[1] == 0 for row in _policy_rows(db))


# ── ④ api --check：0 个项目时明写「完成/归档不会被拦」────────────────────


def test_api_check_gate_line_when_nothing_is_enforced(world):
    conn = sqlite3.connect(str(world["path"]))
    try:
        report = api_db.readiness(conn, strict_readonly=False)
    finally:
        conn.close()
    assert report["gate"]["enabled_count"] == 0
    assert report["gate"]["state"] == "closed"
    assert "门禁未启用" in report["gate"]["summary"]
    assert "完成/归档不会被拦" in report["gate"]["summary"]


def test_api_check_gate_line_lists_enforced_projects(world):
    gate.set_policy(world["project"].id, enforce=True, updated_by="cli:tester", path=str(world["path"]))
    conn = sqlite3.connect(str(world["path"]))
    try:
        report = api_db.readiness(conn, strict_readonly=False)
    finally:
        conn.close()
    assert report["gate"]["enabled_count"] == 1
    assert report["gate"]["enforced_projects"] == [world["project"].id]
    assert "判不了" in report["gate"]["summary"]
    assert "完成/归档不会被拦" not in report["gate"]["summary"]
