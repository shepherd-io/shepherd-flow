"""Tests for MigrationRunner."""

from __future__ import annotations

import os
import sqlite3
import tempfile
from pathlib import Path

import pytest

from shepherd.migration_runner import MigrationRunner, Migration

# ── helpers ─────────────────────────────────────

@pytest.fixture
def migrations_dir() -> str:
    """Path to the real migrations directory."""
    p = Path(__file__).parent.parent / "src" / "shepherd" / "migrations"
    assert p.is_dir(), f"Migrations dir not found: {p}"
    return str(p)


@pytest.fixture
def tmp_db() -> str:
    """Temp db path that auto-cleans."""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    yield path
    if os.path.exists(path):
        os.unlink(path)


def make_runner(db_path: str, migrations_dir: str) -> MigrationRunner:
    return MigrationRunner(db_path=db_path, migrations_dir=migrations_dir)


# ── tests ───────────────────────────────────────

class TestSchemaVersionTable:

    def test_creates_schema_version_on_empty_db(self, tmp_db, migrations_dir):
        """1. schema_version 表在空数据库上自动创建。"""
        runner = make_runner(tmp_db, migrations_dir)
        runner.ensure_schema_version_table()
        conn = sqlite3.connect(tmp_db)
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
        conn.close()
        assert ("schema_version",) in tables

    def test_idempotent_create(self, tmp_db, migrations_dir):
        """2. 重复调用 ensure_schema_version_table 不报错。"""
        runner = make_runner(tmp_db, migrations_dir)
        runner.ensure_schema_version_table()
        runner.ensure_schema_version_table()  # 不应抛异常


class TestMigrationDiscovery:

    def test_parses_migration_filenames(self, tmp_db, migrations_dir):
        """3. 正确解析迁移文件名。"""
        runner = make_runner(tmp_db, migrations_dir)
        # 001_initial_schema.sql → version=1
        parsed = runner._parse_migration_filename("001_initial_schema.sql")
        assert parsed is not None
        assert parsed[0] == 1
        assert parsed[1] == "initial_schema"

    def test_all_pending_on_empty_db(self, tmp_db, migrations_dir):
        """4. 空数据库上所有迁移都是 pending。"""
        runner = make_runner(tmp_db, migrations_dir)
        pending = runner.get_pending_migrations()
        assert len(pending) == 20
        assert [m.version for m in pending] == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20]


class TestMigrationExecution:

    def test_run_all_creates_all_tables(self, tmp_db, migrations_dir):
        """5. run_all 创建所有表。"""
        runner = make_runner(tmp_db, migrations_dir)
        applied = runner.run_all()
        assert len(applied) == 20

        conn = sqlite3.connect(tmp_db)
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        table_names = [t[0] for t in tables]
        conn.close()

        for expected in [
            "sessions", "messages", "memories", "user_profiles",
            "context_blocks", "session_injections", "compression_archives",
            "token_budget", "profile_registry", "schema_version",
            "kanban_tasks", "kanban_task_parents", "kanban_comments",
            "cron_jobs", "cron_run_log", "learning_events",
            "context_signals", "capability_matrix", "requirement_logs", "process_executions",
            "story_session_bindings",
            "execution_body_slots",
        ]:
            assert expected in table_names, f"Missing table: {expected}"

    def test_run_all_records_versions(self, tmp_db, migrations_dir):
        """6. run_all 在 schema_version 表中记录版本。"""
        runner = make_runner(tmp_db, migrations_dir)
        runner.run_all()

        conn = sqlite3.connect(tmp_db)
        rows = conn.execute(
            "SELECT version FROM schema_version ORDER BY version"
        ).fetchall()
        conn.close()

        assert [r[0] for r in rows] == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20]

    def test_run_all_idempotent(self, tmp_db, migrations_dir):
        """7. 二次 run_all 不重复执行迁移。"""
        runner = make_runner(tmp_db, migrations_dir)
        first = runner.run_all()
        assert len(first) == 20

        second = runner.run_all()
        assert len(second) == 0  # 无新迁移

    def test_apply_single_migration(self, tmp_db, migrations_dir):
        """8. 手动 apply 单个迁移。"""
        runner = make_runner(tmp_db, migrations_dir)
        runner.ensure_schema_version_table()

        mig = runner.get_pending_migrations()[0]  # version 1
        runner.apply(mig)

        applied = runner.get_applied_versions()
        assert 1 in applied


class TestMergeRegistry:

    def test_merge_no_registry_file(self, tmp_db, migrations_dir):
        """9. registry.db 不存在时 merge 返回 0。"""
        runner = make_runner(tmp_db, migrations_dir)
        runner.run_all()
        count = runner.merge_registry_if_exists(
            "/tmp/nonexistent_registry.db"
        )
        assert count == 0

    def test_merge_with_data(self, tmp_db, migrations_dir):
        """10. 有 registry.db 时正确合并。"""
        # 先创建 registry.db
        fd, reg_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            src = sqlite3.connect(reg_path)
            src.execute("""
                CREATE TABLE profile_registry (
                    id TEXT PRIMARY KEY, name TEXT, icon TEXT,
                    description TEXT, status TEXT, inherits TEXT,
                    model TEXT, gateway_mode TEXT,
                    created_at TEXT, updated_at TEXT,
                    config_hash TEXT, soul_hash TEXT
                )
            """)
            src.execute(
                "INSERT INTO profile_registry (id, name, model) VALUES (?, ?, ?)",
                ("test-profile", "Test", "deepseek-v4"),
            )
            src.commit()
            src.close()

            runner = make_runner(tmp_db, migrations_dir)
            runner.run_all()
            count = runner.merge_registry_if_exists(reg_path)
            assert count == 1

            # 验证合并 — 使用 WAL 模式连接
            conn = sqlite3.connect(tmp_db)
            conn.execute("PRAGMA journal_mode=WAL")
            row = conn.execute(
                "SELECT id, name FROM profile_registry WHERE id = ?",
                ("test-profile",),
            ).fetchone()
            conn.close()
            assert row is not None
            assert row[1] == "Test"
        finally:
            if os.path.exists(reg_path):
                os.unlink(reg_path)


class TestMigrationContent:

    def test_sessions_table_columns(self, tmp_db, migrations_dir):
        """11. sessions 表包含所有必需列。"""
        runner = make_runner(tmp_db, migrations_dir)
        runner.run_all()

        conn = sqlite3.connect(tmp_db)
        cols = conn.execute("PRAGMA table_info(sessions)").fetchall()
        col_names = [c[1] for c in cols]
        conn.close()

        for expected in ["id", "profile_id", "user_id", "platform", "mode",
                          "title", "message_count", "token_count",
                          "compression_count", "created_at", "updated_at", "ended_at",
                          "root_session_id", "parent_session_id", "end_reason"]:
            assert expected in col_names, f"Missing column: {expected}"

    def test_memories_table_columns(self, tmp_db, migrations_dir):
        """12. memories 表包含所有必需列。"""
        runner = make_runner(tmp_db, migrations_dir)
        runner.run_all()

        conn = sqlite3.connect(tmp_db)
        cols = conn.execute("PRAGMA table_info(memories)").fetchall()
        col_names = [c[1] for c in cols]
        conn.close()

        for expected in ["id", "scope", "user_id", "agent_profile", "category",
                          "predicate", "object", "confidence", "source",
                          "evidence_count", "status", "last_accessed",
                          "created_at", "updated_at"]:
            assert expected in col_names, f"Missing column: {expected}"

    def test_wal_mode_enabled(self, tmp_db, migrations_dir):
        """13. 001 migration 启用 WAL 模式。"""
        runner = make_runner(tmp_db, migrations_dir)
        runner.run_all()

        conn = sqlite3.connect(tmp_db)
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        conn.close()
        assert mode.lower() == "wal"


class TestEmptyMigrationsDir:

    def test_empty_dir_no_pending(self, tmp_db):
        """14. 空 migrations 目录无 pending。"""
        empty_dir = tempfile.mkdtemp()
        runner = make_runner(tmp_db, empty_dir)
        pending = runner.get_pending_migrations()
        assert len(pending) == 0
