"""建项目 ⇒ 项目一出生就有人（用户 2026-12-03 裁定）。

规则：
- 创建者是 owner（「默认创建项目的人是管理员」）
- 替人建项目的 AI 同时落 maintainer ⇒ 项目一开始就是「一个人 + 一个 AI」
- 两者写在**同一个事务**里：成员写不进去，项目也不留（不产生无人能管的孤儿）

真源：``flow/projects.py::create_project`` + ``flow/authz.py::bootstrap_members``
"""

from __future__ import annotations

import sqlite3
import sys

import pytest

from shepherd.flow import authz
from shepherd.flow import db as flow_db
from shepherd.flow import projects as P

OU1_UID = "0000000000000002"


@pytest.fixture()
def flow_env(tmp_path, monkeypatch):
    flow_path = str(tmp_path / "flow-bootstrap.db")
    for mod_name in ("shepherd.flow.db", "src.shepherd.flow.db"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            monkeypatch.setattr(mod, "DB_PATH", flow_path)
            monkeypatch.setattr(mod, "FLOW_DB_PATH", flow_path)
    flow_db.ensure_schema()
    # #149：建项目 owner 成员走 canonical 解析 ⇒ ou_1 绑定到身份账本里的 active human
    from shepherd.identity_store import IdentityStore

    from shepherd.identity_store import IdentityStoreError

    with IdentityStore() as store:
        try:
            store.create_identity("human", uid=OU1_UID, handle="boot-ou1")
        except IdentityStoreError:
            pass  # 同进程其它用例已建过（身份账本跨用例共享）
        store.bind("feishu", "open_id", "ou_1", OU1_UID)
    # #149：建项目 agent 成员走 canonical 解析 ⇒ 测试用 agent-x 需在账号表可解析
    conn = sqlite3.connect(flow_path)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS accounts (uid TEXT PRIMARY KEY,"
            " kind TEXT NOT NULL DEFAULT 'agent',"
            " status TEXT NOT NULL DEFAULT 'active',"
            " owner_uid TEXT NOT NULL DEFAULT '',"
            " authz_epoch INTEGER NOT NULL DEFAULT 0)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO accounts (uid, kind) VALUES ('agent-x', 'agent')"
        )
        conn.commit()
    finally:
        conn.close()
    return flow_path


def _members(path: str, project_id: str) -> dict[str, str]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT uid, role FROM project_members"
            " WHERE project_id = ? AND revoked_at_ms IS NULL",
            (project_id,),
        ).fetchall()
    finally:
        conn.close()
    return {row["uid"]: row["role"] for row in rows}


def test_creator_becomes_owner(flow_env):
    project = P.create_project("甲项目", created_by="human:ou_1", project_key="AAA")
    assert _members(flow_env, project.id) == {OU1_UID: "owner"}


def test_ai_creator_gets_maintainer_next_to_human_owner(flow_env):
    project = P.create_project(
        "乙项目", created_by="human:ou_1", agent_uid="agent-x", project_key="BBB"
    )
    assert _members(flow_env, project.id) == {
        OU1_UID: "owner",
        "agent-x": "maintainer",
    }


def test_no_creator_means_no_members(flow_env):
    """程序化创建（测试 / 脚本）可以不给 created_by —— 但那就没有 owner，调用方负责。"""
    project = P.create_project("丙项目", project_key="CCC")
    assert _members(flow_env, project.id) == {}


def test_agent_equal_to_creator_is_not_duplicated(flow_env):
    project = P.create_project(
        "丁项目", created_by="agent-x", agent_uid="agent-x", project_key="DDD"
    )
    assert _members(flow_env, project.id) == {"agent-x": "owner"}


def test_cli_creator_without_owner_is_rejected(flow_env):
    """CLI 的 cli:<OS user> 只是审计归属，不能直接当 owner。"""
    with pytest.raises(P.ProjectOwnerUnknown):
        P.create_project("缺 owner", created_by="cli:ubuntu", project_key="NOOWN")
    assert P.get_project_opt("缺 owner") is None


def test_cli_creator_with_unknown_owner_is_rejected(flow_env):
    with pytest.raises(P.ProjectOwnerUnknown):
        P.create_project(
            "坏 owner",
            created_by="cli:ubuntu",
            owner_uid="human:nobody",
            project_key="BADOWN",
        )
    assert P.get_project_opt("坏 owner") is None


def test_cli_creator_with_active_owner_gets_owner(flow_env, tmp_path, monkeypatch):
    from shepherd.identity_store import IdentityStore

    identity_db = str(tmp_path / "identity.db")
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", identity_db)
    with IdentityStore(identity_db) as store:
        store.create_identity("human", uid="0000000000000001", handle="ou_1")

    project = P.create_project(
        "有 owner",
        created_by="cli:ubuntu",
        owner_uid="0000000000000001",
        project_key="WITHOW",
    )
    assert _members(flow_env, project.id) == {"0000000000000001": "owner"}


def test_bootstrap_refuses_non_empty_project(flow_env):
    project = P.create_project("戊项目", created_by="human:ou_1", project_key="EEE")
    conn = sqlite3.connect(flow_env)
    try:
        with pytest.raises(authz.AuthzError) as exc:
            authz.bootstrap_members(
                project.id, [("human:ou_2", "owner")], conn=conn
            )
    finally:
        conn.close()
    assert exc.value.code == authz.CODE_ALREADY_INITIALIZED


def test_member_failure_rolls_back_the_project(flow_env, monkeypatch):
    """成员写不进去 ⇒ 项目不能留下（否则就是无人能管的孤儿）。"""

    def boom(*args, **kwargs):
        raise authz.AuthzError(authz.CODE_AUTHZ_UNAVAILABLE, "模拟成员表不可用")

    monkeypatch.setattr(authz, "bootstrap_members", boom)
    with pytest.raises(authz.AuthzError):
        P.create_project("己项目", created_by="human:ou_1", project_key="FFF")
    assert P.get_project_opt("己项目") is None
