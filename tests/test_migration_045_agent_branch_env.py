"""迁移 045 · 子智能体分支环境配方 / 指纹（增量列）。

Design: docs/design/agent-branches.md §11
Contract: docs/contracts/api-v1.yaml（``AgentBranch.env_*``）

三条验收面：

1. **旧库上应用 045**：044 形态的 ``agent_branches`` 缺 3 个 env 列 →
   ``MigrationRunner.apply`` 补上；存量行默认 ``env_state='baseline'`` /
   ``env_fingerprint_json='{}'`` / ``env_verified_at_ms=NULL``。
2. **可重放**：再跑一遍不报错（补列预检把「列已在」的语句跳过）。
3. **运行时自愈**：``flow_db.ensure_schema()`` 在缺列的库上把 3 列补回来
   （生产 ``flow.db`` 不走 MigrationRunner）。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from shepherd.flow import db as flow_db
from shepherd.migration_runner import Migration, MigrationRunner

MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "shepherd"
    / "migrations"
    / "045_agent_branch_env.sql"
)

ENV_COLUMNS = {"env_state", "env_fingerprint_json", "env_verified_at_ms"}

PRE_045_AGENT_BRANCHES_DDL = """
CREATE TABLE agent_branches (
    branch_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'open',
    acceptance_state TEXT NOT NULL DEFAULT 'pending',
    coordination_mode TEXT NOT NULL DEFAULT 'solo',
    env_recipe_ref TEXT NOT NULL DEFAULT '',
    created_at_ms INTEGER NOT NULL DEFAULT 0,
    updated_at_ms INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 1
);
"""


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}


def _apply_045(path: Path) -> None:
    runner = MigrationRunner(str(path))
    runner.ensure_schema_version_table()
    runner.apply(
        Migration(
            version=45,
            name="agent_branch_env",
            path=str(MIGRATION_PATH),
            description="045",
        )
    )


def _backend_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(PRE_045_AGENT_BRANCHES_DDL)
        conn.execute(
            "INSERT INTO agent_branches (branch_id, project_id, name, env_recipe_ref)"
            " VALUES ('ab_legacy', 'prj-1', 'legacy', '')"
        )
        conn.commit()
    finally:
        conn.close()


def test_migration_045_adds_env_columns_with_defaults(tmp_path):
    path = tmp_path / "flow-045.db"
    _backend_db(path)
    assert not (ENV_COLUMNS & _columns(sqlite3.connect(str(path)), "agent_branches"))

    _apply_045(path)

    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        assert ENV_COLUMNS <= _columns(conn, "agent_branches")
        row = conn.execute(
            "SELECT * FROM agent_branches WHERE branch_id = 'ab_legacy'"
        ).fetchone()
        assert row["env_state"] == "baseline"
        assert row["env_fingerprint_json"] == "{}"
        assert row["env_verified_at_ms"] is None
        assert row["env_recipe_ref"] == ""
        # 新分支可写 env 列
        conn.execute(
            "UPDATE agent_branches SET env_state = 'verified',"
            " env_fingerprint_json = '{\"digest\":\"x\"}', env_verified_at_ms = 123"
            " WHERE branch_id = 'ab_legacy'"
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM agent_branches WHERE branch_id = 'ab_legacy'"
        ).fetchone()
        assert row["env_state"] == "verified"
        assert row["env_verified_at_ms"] == 123
    finally:
        conn.close()


def test_migration_045_replay_is_idempotent(tmp_path):
    path = tmp_path / "flow-045-replay.db"
    _backend_db(path)
    _apply_045(path)
    # 再跑一遍：迁移器的补列预检必须把「列已在」的语句跳过，不抛 duplicate column
    _apply_045(path)

    conn = sqlite3.connect(str(path))
    try:
        assert ENV_COLUMNS <= _columns(conn, "agent_branches")
    finally:
        conn.close()


def test_runtime_ensure_schema_self_heals_missing_env_columns(tmp_path):
    path = tmp_path / "flow.db"
    flow_db.ensure_schema(str(path))

    conn = sqlite3.connect(str(path))
    try:
        assert ENV_COLUMNS <= _columns(conn, "agent_branches")
        # 模拟 045 之前的表形态：只保留非 env 列
        kept = sorted(_columns(conn, "agent_branches") - ENV_COLUMNS)
        cols = ", ".join(kept)
        conn.execute(f"CREATE TABLE ab_pre045 AS SELECT {cols} FROM agent_branches")
        conn.execute("DROP TABLE agent_branches")
        conn.execute("ALTER TABLE ab_pre045 RENAME TO agent_branches")
        conn.commit()
        assert not (ENV_COLUMNS & _columns(conn, "agent_branches"))
    finally:
        conn.close()

    flow_db.ensure_schema(str(path))

    conn = sqlite3.connect(str(path))
    try:
        assert ENV_COLUMNS <= _columns(conn, "agent_branches")
    finally:
        conn.close()
