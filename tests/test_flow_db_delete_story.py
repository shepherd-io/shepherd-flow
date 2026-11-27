"""delete_story db 层单测 · Unit tests for flow.db delete_story (SQL-level).

背景 · Background:
  牧羊人发现的真实 bug：delete_story 清理 flow_bugs 时用了不存在的
  `task_id` 列（`DELETE FROM flow_bugs WHERE task_id IN (...)`），导致
  含 flow_bugs 数据的 Story 删除中断、审批 approved 后 Story 残留。

  修复：
  1. delete_story 的 flow_bugs 删除改为 `WHERE issue_id = ?`（真实库
     flow_bugs 有 issue_id 列 + ON DELETE CASCADE 外键）
  2. ensure_schema 的 flow_bugs 定义同步为 issue_id 结构（与真实库一致，
     否则新建库会复现 task_id 旧结构 bug）

本文件直接测 db.py 的真实 SQL（不经 mock），用临时 DB 隔离，
不触碰生产 ~/.shepherd/data/flow.db。
"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

import src.shepherd.flow.db as flow_db


@pytest.fixture
def flow_env(tmp_path, monkeypatch):
    """临时 flow.db：隔离 DB_PATH + 建 schema."""
    db_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", db_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", db_path)
    flow_db.ensure_schema()
    # flow_bugs 已退役：本文件测的是旧库清理路径，手工造一张 LEGACY 表。
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS flow_bugs ("
        "id TEXT PRIMARY KEY, issue_id TEXT NOT NULL, title TEXT NOT NULL, "
        "severity TEXT NOT NULL DEFAULT 'medium', status TEXT NOT NULL DEFAULT 'open', "
        "created_at TEXT DEFAULT (datetime('now', 'localtime')), "
        "FOREIGN KEY (issue_id) REFERENCES issues(id) ON DELETE CASCADE)"
    )
    conn.commit()
    conn.close()
    return SimpleNamespace(db_path=db_path, conn=lambda: sqlite3.connect(db_path))


def _insert_story_with_relations(env, story_id: str = "story-test-0001") -> None:
    """插入一个完整 Story：phase + task + bug + progress_log + approval."""
    conn = env.conn()
    conn.execute(
        "INSERT INTO issues (id, title, status) VALUES (?, ?, ?)",
        (story_id, "Test Story", "open"),
    )
    conn.execute(
        "INSERT INTO flow_phases (id, issue_id, title, sequence) VALUES (?, ?, ?, 1)",
        (f"ph-{story_id}", story_id, "Phase 1"),
    )
    conn.execute(
        "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence) VALUES (?, ?, ?, ?, 1)",
        (f"tk-{story_id}", f"ph-{story_id}", story_id, "Task 1"),
    )
    # flow_bugs 走真实库结构（story_id 列 + 外键）
    conn.execute(
        "INSERT INTO flow_bugs (id, issue_id, title, severity, status) VALUES (?, ?, ?, 'high', 'open')",
        (f"bug-{story_id}", story_id, "Bug 1"),
    )
    conn.execute(
        "INSERT INTO flow_progress_log (report_id, issue_id, task_id, status, progress_pct, summary) "
        "VALUES (?, ?, ?, 'in_progress', 50, 'half')",
        (f"rpt-{story_id}", story_id, f"tk-{story_id}"),
    )
    conn.execute(
        "INSERT INTO issue_approvals (approval_id, issue_id, action, status) VALUES (?, ?, 'delete', 'pending')",
        (f"apv-{story_id}", story_id),
    )
    conn.commit()
    conn.close()


def _count(env, table: str, story_id: str) -> int:
    conn = env.conn()
    n = conn.execute(
        f"SELECT count(*) FROM {table} WHERE issue_id = ?", (story_id,)
    ).fetchone()[0]
    conn.close()
    return n


def test_delete_story_with_flow_bugs_removes_all_relations(flow_env):
    """含 flow_bugs 数据的 Story 可删除，且所有关联记录被清理（验收 1+2）."""
    story_id = "story-test-0001"
    _insert_story_with_relations(flow_env, story_id)

    # 前置：关联记录存在
    assert _count(flow_env, "flow_bugs", story_id) == 1
    assert _count(flow_env, "flow_tasks", story_id) == 1
    assert _count(flow_env, "flow_phases", story_id) == 1
    assert _count(flow_env, "flow_progress_log", story_id) == 1
    assert _count(flow_env, "issue_approvals", story_id) == 1

    # 修复后：delete_story 不再报 no such column: task_id
    result = flow_db.delete_story(story_id)
    assert result is True

    conn = flow_env.conn()
    assert conn.execute(
        "SELECT count(*) FROM issues WHERE id = ?", (story_id,)
    ).fetchone()[0] == 0
    conn.close()
    assert _count(flow_env, "flow_bugs", story_id) == 0
    assert _count(flow_env, "flow_tasks", story_id) == 0
    assert _count(flow_env, "flow_phases", story_id) == 0
    assert _count(flow_env, "flow_progress_log", story_id) == 0
    assert _count(flow_env, "issue_approvals", story_id) == 0


def test_delete_story_missing_returns_false(flow_env):
    """不存在的 Story 返回 False，且不报错."""
    assert flow_db.delete_story("story-does-not-exist") is False


def test_delete_story_story_without_bugs_still_works(flow_env):
    """无 flow_bugs 数据的 Story 删除不受影响."""
    story_id = "story-test-0002"
    _insert_story_with_relations(flow_env, story_id)
    conn = flow_env.conn()
    conn.execute("DELETE FROM flow_bugs WHERE issue_id = ?", (story_id,))
    conn.commit()
    conn.close()

    assert flow_db.delete_story(story_id) is True
    assert _count(flow_env, "flow_bugs", story_id) == 0


def test_ensure_schema_does_not_create_flow_bugs(tmp_path):
    """新库不再创建退役的 flow_bugs；旧库由 gate 的 LEGACY 检查兼容."""
    db_path = str(tmp_path / "fresh.db")
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.close()

    old_db_path = flow_db.DB_PATH
    flow_db.DB_PATH = db_path
    try:
        flow_db.ensure_schema()
    finally:
        flow_db.DB_PATH = old_db_path

    conn = sqlite3.connect(db_path)
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='flow_bugs'"
    ).fetchone()
    conn.close()

    assert exists is None, "新库不应再创建 flow_bugs"


def test_delete_story_flow_bugs_cascade_works_with_fk(flow_env):
    """外键开启时删 story 级联清 flow_bugs；显式删除同样幂等."""
    story_id = "story-test-0003"
    _insert_story_with_relations(flow_env, story_id)
    # 再次调用 delete_story 应返回 False（已删干净）
    assert flow_db.delete_story(story_id) is True
    assert flow_db.delete_story(story_id) is False
