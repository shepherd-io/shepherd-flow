"""C1 验收 · 项目角色 CRUD + 角色解析 + 知识库元数据（``flow/project_store.py``）.

设计依据：
  Obsidian《群聊项目归属与话题增量同步》§26.4（三角色 + 解析规则）
  Obsidian《项目归属与知识库 推进方案》C1（本卡验收口径）

本文件断言的四条验收：

  1. ⭐ 角色 CRUD 正确（写入 / 重复指派是更新 priority / 列出 / 撤销）
  2. ⭐ ``answer`` 为空 ⇒ 回落到 ``conversation``；显式指派时**不**回落
  3. ⭐ ``curator`` 为空 ⇒ ``None``（不猜一个默认整理者）
  4. ⭐ 知识库绑定 ``set_kb`` / ``get_kb``；没登记 ⇒ ``None``

边界：只碰 ``flow.db`` 的临时库（monkeypatch ``flow_db.DB_PATH``），
不碰生产库、不起网关、不跑工具层。
"""

from __future__ import annotations

import sqlite3

import pytest

from shepherd.flow import db as flow_db
from shepherd.flow import project_store as S


@pytest.fixture()
def store_db(tmp_path, monkeypatch):
    """临时 flow.db（真实 ``ensure_schema()`` 建表）+ 两个项目。"""
    path = str(tmp_path / "flow-roles.db")
    monkeypatch.setattr(flow_db, "DB_PATH", path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", path)
    flow_db.ensure_schema()

    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO projects (id, name, project_key) VALUES ('prj-a', '项目A', 'PA')"
        )
        conn.execute(
            "INSERT INTO projects (id, name, project_key) VALUES ('prj-b', '项目B', 'PB')"
        )
        conn.commit()
    finally:
        conn.close()
    return path


def _role_count(path: str) -> int:
    conn = sqlite3.connect(path)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM project_agent_roles").fetchone()[0])
    finally:
        conn.close()


# ── 1. 角色 CRUD ─────────────────────────────────────────────────────

def test_set_role_creates_and_list_roles_reads_back(store_db):
    """写入 → 读回；一只智能体可以同时持有多个角色（每角色一行）。"""
    S.set_role("prj-a", "agent-a", S.ROLE_CONVERSATION, priority=5)
    S.set_role("prj-a", "agent-a", S.ROLE_CURATOR, priority=1)

    all_roles = S.list_roles("prj-a")
    assert {(r.agent_profile, r.role, r.priority) for r in all_roles} == {
        ("agent-a", S.ROLE_CONVERSATION, 5),
        ("agent-a", S.ROLE_CURATOR, 1),
    }
    only_conv = S.list_roles("prj-a", role=S.ROLE_CONVERSATION)
    assert [r.agent_profile for r in only_conv] == ["agent-a"]


def test_set_role_twice_updates_priority_without_duplicate_row(store_db):
    """同一 (项目, 智能体, 角色) 重复指派 ⇒ 只更新 priority，不长第二行。"""
    S.set_role("prj-a", "agent-a", S.ROLE_ANSWER, priority=1)
    S.set_role("prj-a", "agent-a", S.ROLE_ANSWER, priority=9)

    rows = S.list_roles("prj-a", role=S.ROLE_ANSWER)
    assert len(rows) == 1
    assert rows[0].priority == 9
    assert _role_count(store_db) == 1


def test_list_roles_orders_priority_desc_then_profile(store_db):
    """priority 越大越优先；同值按 agent_profile 字典序（稳定、可复现）。"""
    S.set_role("prj-a", "zeta", S.ROLE_ANSWER, priority=1)
    S.set_role("prj-a", "alpha", S.ROLE_ANSWER, priority=1)
    S.set_role("prj-a", "beta", S.ROLE_ANSWER, priority=7)

    profiles = [r.agent_profile for r in S.list_roles("prj-a", role=S.ROLE_ANSWER)]
    assert profiles == ["beta", "alpha", "zeta"]


def test_remove_role_only_reports_true_when_row_existed(store_db):
    S.set_role("prj-a", "agent-a", S.ROLE_CURATOR)
    assert S.remove_role("prj-a", "agent-a", S.ROLE_CURATOR) is True
    assert S.remove_role("prj-a", "agent-a", S.ROLE_CURATOR) is False
    assert S.list_roles("prj-a") == []


def test_roles_are_scoped_per_project(store_db):
    S.set_role("prj-a", "agent-a", S.ROLE_CONVERSATION)
    assert S.resolve_role("prj-b", S.ROLE_CONVERSATION) is None
    assert S.resolve_role("prj-a", S.ROLE_CONVERSATION) == "agent-a"


def test_list_roles_for_unknown_project_is_empty_not_error(store_db):
    """没登记角色 ⇒ 空列表（查询结论，不是异常）。"""
    assert S.list_roles("prj-nope") == []


# ── 2/3. 角色解析 ────────────────────────────────────────────────────

def test_answer_falls_back_to_conversation(store_db):
    """只指派 conversation ⇒ answer 用它（v1：同一只兼答）。"""
    S.set_role("prj-a", "agent-a", S.ROLE_CONVERSATION, priority=3)
    assert S.resolve_role("prj-a", S.ROLE_ANSWER) == "agent-a"
    assert S.resolve_role("prj-a") == "agent-a"  # 默认参数就是 answer


def test_explicit_answer_wins_without_fallback(store_db):
    """显式指派 answer 时用它，**不**回落到 conversation。"""
    S.set_role("prj-a", "agent-a", S.ROLE_CONVERSATION, priority=9)
    S.set_role("prj-a", "agent-b", S.ROLE_ANSWER, priority=1)
    assert S.resolve_role("prj-a", S.ROLE_ANSWER) == "agent-b"
    assert S.resolve_role("prj-a", S.ROLE_CONVERSATION) == "agent-a"


def test_answer_and_conversation_both_missing_resolve_none(store_db):
    assert S.resolve_role("prj-a", S.ROLE_ANSWER) is None
    assert S.resolve_role("prj-a", S.ROLE_CONVERSATION) is None


def test_curator_empty_returns_none(store_db):
    """curator 为空 ⇒ None（不猜默认整理者，提交只进不出）。"""
    S.set_role("prj-a", "agent-a", S.ROLE_CONVERSATION)
    assert S.resolve_role("prj-a", S.ROLE_CURATOR) is None


def test_curator_resolves_highest_priority(store_db):
    S.set_role("prj-a", "agent-a", S.ROLE_CURATOR, priority=2)
    S.set_role("prj-a", "agent-c", S.ROLE_CURATOR, priority=8)
    assert S.resolve_role("prj-a", S.ROLE_CURATOR) == "agent-c"


def test_resolve_role_rejects_unknown_role(store_db):
    with pytest.raises(S.ProjectStoreError):
        S.resolve_role("prj-a", "owner")


# ── 写入校验 ─────────────────────────────────────────────────────────

def test_set_role_rejects_unknown_project_and_does_not_create_it(store_db):
    """项目不存在 ⇒ 明确报错，**不**静默建项目（归属是 C2 的事）。"""
    with pytest.raises(S.ProjectStoreError):
        S.set_role("prj-ghost", "agent-a", S.ROLE_CONVERSATION)

    conn = sqlite3.connect(store_db)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM projects WHERE id='prj-ghost'"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_set_role_rejects_invalid_role_and_empty_profile(store_db):
    with pytest.raises(S.ProjectStoreError):
        S.set_role("prj-a", "agent-a", "Answer")  # 大小写敏感
    with pytest.raises(S.ProjectStoreError):
        S.set_role("prj-a", "   ", S.ROLE_ANSWER)
    assert _role_count(store_db) == 0


def test_set_role_rejects_non_integer_priority(store_db):
    with pytest.raises(S.ProjectStoreError):
        S.set_role("prj-a", "agent-a", S.ROLE_ANSWER, priority="high")  # type: ignore[arg-type]


# ── 4. 知识库元数据 ──────────────────────────────────────────────────

def test_kb_absent_returns_none(store_db):
    assert S.get_kb("prj-a") is None


def test_kb_roundtrip(store_db, tmp_path):
    repo = str(tmp_path / "projects" / "prj-a" / "knowledge")
    kb = S.set_kb(
        "prj-a",
        repo_path=repo,
        git_remote="git@example.com:proj/kb.git",
        vault_name="项目A知识库",
    )
    assert kb.repo_path == repo
    assert kb.status == S.KB_STATUS_ACTIVE
    assert kb.created_at  # 由库侧 datetime('now','localtime') 落值

    again = S.get_kb("prj-a")
    assert again == kb


def test_kb_upsert_updates_fields_and_keeps_created_at(store_db, tmp_path):
    first = S.set_kb("prj-a", repo_path=str(tmp_path / "kb1"))
    second = S.set_kb(
        "prj-a", repo_path=str(tmp_path / "kb2"), status="missing"
    )
    assert second.repo_path.endswith("kb2")
    assert second.status == "missing"
    assert second.created_at == first.created_at
    # 一个项目最多一个知识库 ⇒ 第二次是更新，不是插新行
    conn = sqlite3.connect(store_db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM project_kb").fetchone()[0] == 1
    finally:
        conn.close()


def test_kb_allows_empty_repo_path_but_rejects_relative(store_db):
    """登记先于落盘（C7 scaffold 之前）是合法状态；相对路径不可审计 ⇒ 拒绝。"""
    kb = S.set_kb("prj-a")
    assert kb.repo_path == ""
    with pytest.raises(S.ProjectStoreError):
        S.set_kb("prj-a", repo_path="relative/knowledge")
    with pytest.raises(S.ProjectStoreError):
        S.set_kb("prj-a", status="  ")


def test_kb_rejects_unknown_project(store_db, tmp_path):
    with pytest.raises(S.ProjectStoreError):
        S.set_kb("prj-ghost", repo_path=str(tmp_path / "kb"))


def test_deleting_project_cascades_roles_and_kb(store_db, tmp_path):
    """项目删除 ⇒ 角色 / 知识库元数据跟着走（FK ON DELETE CASCADE，库层保证）。"""
    S.set_role("prj-a", "agent-a", S.ROLE_CURATOR)
    S.set_kb("prj-a", repo_path=str(tmp_path / "kb"))

    conn = sqlite3.connect(store_db)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("DELETE FROM projects WHERE id='prj-a'")
        conn.commit()
    finally:
        conn.close()

    assert S.list_roles("prj-a") == []
    assert S.get_kb("prj-a") is None
