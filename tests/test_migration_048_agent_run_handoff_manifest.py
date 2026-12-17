"""迁移 048 · handoff manifest 结构化正文（delivery_manifests.manifest_json）。

Design: docs/design/agent-branches.md §14
Contract: docs/contracts/api-v1.yaml（``AgentRunHandoffManifest``）

三条验收面：

1. **旧库上应用 048**：``delivery_manifests`` 缺 ``manifest_json`` →
   ``MigrationRunner.apply`` 补上；存量行默认 ``'{}'``（048 之前未存正文）。
2. **可重放**：再跑一遍不报错（补列预检把「列已在」的语句跳过）。
3. **运行时自愈**：``flow_db.ensure_schema()`` 在缺列的库上把该列补回来
   （生产 ``flow.db`` 不走 MigrationRunner；048 与 ``flow/db.py`` 双真源）。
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
    / "048_agent_run_handoff_manifest.sql"
)

PRE_048_DELIVERY_MANIFESTS_DDL = """
CREATE TABLE delivery_manifests (
    delivery_manifest_id TEXT PRIMARY KEY,
    source_kind TEXT NOT NULL DEFAULT '',
    agent_run_id TEXT NOT NULL DEFAULT '',
    branch_id TEXT NOT NULL DEFAULT '',
    manifest_digest TEXT NOT NULL DEFAULT '',
    created_at_ms INTEGER NOT NULL DEFAULT 0
);
"""


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}


def _apply_048(path: Path) -> None:
    runner = MigrationRunner(str(path))
    runner.ensure_schema_version_table()
    runner.apply(
        Migration(
            version=48,
            name="agent_run_handoff_manifest",
            path=str(MIGRATION_PATH),
            description="048",
        )
    )


def _backend_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(PRE_048_DELIVERY_MANIFESTS_DDL)
        conn.execute(
            "INSERT INTO delivery_manifests (delivery_manifest_id, source_kind, agent_run_id)"
            " VALUES ('dm_legacy', 'agent_run', 'run-1')"
        )
        conn.commit()
    finally:
        conn.close()


def test_migration_048_adds_manifest_json_with_default(tmp_path):
    path = tmp_path / "flow-048.db"
    _backend_db(path)
    conn = sqlite3.connect(str(path))
    try:
        assert "manifest_json" not in _columns(conn, "delivery_manifests")
    finally:
        conn.close()

    _apply_048(path)

    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        assert "manifest_json" in _columns(conn, "delivery_manifests")
        row = conn.execute(
            "SELECT * FROM delivery_manifests WHERE delivery_manifest_id = 'dm_legacy'"
        ).fetchone()
        assert row["manifest_json"] == "{}"
        # 新行可写结构化正文
        conn.execute(
            "INSERT INTO delivery_manifests"
            " (delivery_manifest_id, source_kind, manifest_json)"
            " VALUES ('dm_new', 'agent_run', '{\"version\":1,\"summary\":\"ok\"}')"
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM delivery_manifests WHERE delivery_manifest_id = 'dm_new'"
        ).fetchone()
        assert row["manifest_json"] == '{"version":1,"summary":"ok"}'
    finally:
        conn.close()


def test_migration_048_replay_is_idempotent(tmp_path):
    path = tmp_path / "flow-048-replay.db"
    _backend_db(path)
    _apply_048(path)
    # 再跑一遍：迁移器的补列预检必须把「列已在」的语句跳过，不抛 duplicate column
    _apply_048(path)

    conn = sqlite3.connect(str(path))
    try:
        assert "manifest_json" in _columns(conn, "delivery_manifests")
    finally:
        conn.close()


def test_runtime_ensure_schema_self_heals_missing_manifest_json(tmp_path):
    path = tmp_path / "flow.db"
    flow_db.ensure_schema(str(path))

    conn = sqlite3.connect(str(path))
    try:
        assert "manifest_json" in _columns(conn, "delivery_manifests")
        # 模拟 048 之前的表形态：去掉 manifest_json 列
        conn.execute("ALTER TABLE delivery_manifests DROP COLUMN manifest_json")
        conn.commit()
        assert "manifest_json" not in _columns(conn, "delivery_manifests")
    finally:
        conn.close()

    flow_db.ensure_schema(str(path))

    conn = sqlite3.connect(str(path))
    try:
        assert "manifest_json" in _columns(conn, "delivery_manifests")
    finally:
        conn.close()
