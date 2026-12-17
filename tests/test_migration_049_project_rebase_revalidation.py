"""迁移 049 · 项目级 post-rebase 复核策略（projects.rebase_revalidation）。

Design: docs/design/agent-branches.md §16
Contract: docs/contracts/api-v1.yaml（项目创建 / 更新 ``rebase_revalidation``）

三条验收面：

1. **旧库上应用 049**：``projects`` 缺 ``rebase_revalidation`` →
   ``MigrationRunner.apply`` 补上；存量行默认 ``'required'``（fail closed：
   没配置就必须复核）。
2. **可重放**：再跑一遍不报错（补列预检把「列已在」的语句跳过）。
3. **运行时自愈**：``flow_db.ensure_schema()`` 在缺列的库上把该列补回来
   （生产 ``flow.db`` 不走 MigrationRunner；049 与 ``flow/db.py`` 双真源）。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from shepherd.flow import db as flow_db
from shepherd.flow import projects as flow_projects
from shepherd.migration_runner import Migration, MigrationRunner

MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "shepherd"
    / "migrations"
    / "049_project_rebase_revalidation.sql"
)

PRE_049_PROJECTS_DDL = """
CREATE TABLE projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    created_at_ms INTEGER NOT NULL DEFAULT 0
);
"""


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}


def _apply_049(path: Path) -> None:
    runner = MigrationRunner(str(path))
    runner.ensure_schema_version_table()
    runner.apply(
        Migration(
            version=49,
            name="project_rebase_revalidation",
            path=str(MIGRATION_PATH),
            description="049",
        )
    )


def _backend_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(PRE_049_PROJECTS_DDL)
        conn.execute(
            "INSERT INTO projects (id, name) VALUES ('prj-legacy', 'legacy')"
        )
        conn.commit()
    finally:
        conn.close()


def test_migration_049_adds_rebase_revalidation_default_required(tmp_path):
    path = tmp_path / "flow-049.db"
    _backend_db(path)
    conn = sqlite3.connect(str(path))
    try:
        assert "rebase_revalidation" not in _columns(conn, "projects")
    finally:
        conn.close()

    _apply_049(path)

    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        assert "rebase_revalidation" in _columns(conn, "projects")
        row = conn.execute(
            "SELECT * FROM projects WHERE id = 'prj-legacy'"
        ).fetchone()
        assert row["rebase_revalidation"] == "required"
        assert flow_projects.rebase_revalidation_of(row) == "required"
        # 策略可显式设 off；读侧对非法值兜底 required（fail closed）
        conn.execute(
            "UPDATE projects SET rebase_revalidation = 'off' WHERE id = 'prj-legacy'"
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM projects WHERE id = 'prj-legacy'"
        ).fetchone()
        assert flow_projects.rebase_revalidation_of(row) == "off"
        conn.execute(
            "UPDATE projects SET rebase_revalidation = 'bogus' WHERE id = 'prj-legacy'"
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM projects WHERE id = 'prj-legacy'"
        ).fetchone()
        assert flow_projects.rebase_revalidation_of(row) == "required"
    finally:
        conn.close()


def test_migration_049_replay_is_idempotent(tmp_path):
    path = tmp_path / "flow-049-replay.db"
    _backend_db(path)
    _apply_049(path)
    # 再跑一遍：迁移器的补列预检必须把「列已在」的语句跳过，不抛 duplicate column
    _apply_049(path)

    conn = sqlite3.connect(str(path))
    try:
        assert "rebase_revalidation" in _columns(conn, "projects")
    finally:
        conn.close()


def test_runtime_ensure_schema_self_heals_missing_rebase_revalidation(tmp_path):
    path = tmp_path / "flow.db"
    flow_db.ensure_schema(str(path))

    conn = sqlite3.connect(str(path))
    try:
        assert "rebase_revalidation" in _columns(conn, "projects")
        # 模拟 049 之前的表形态：只保留非 rebase_revalidation 列
        kept = sorted(_columns(conn, "projects") - {"rebase_revalidation"})
        cols = ", ".join(kept)
        conn.execute(f"CREATE TABLE projects_pre049 AS SELECT {cols} FROM projects")
        conn.execute("DROP TABLE projects")
        conn.execute("ALTER TABLE projects_pre049 RENAME TO projects")
        conn.commit()
        assert "rebase_revalidation" not in _columns(conn, "projects")
    finally:
        conn.close()

    flow_db.ensure_schema(str(path))

    conn = sqlite3.connect(str(path))
    try:
        assert "rebase_revalidation" in _columns(conn, "projects")
    finally:
        conn.close()
