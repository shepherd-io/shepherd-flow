"""0.3.1 S3-a · cron_run_log.run_id 与 agent_runs 索引 schema（纯 schema，不接执行逻辑）。

Design: docs/design/agent-branches.md（0.3.1 S3 扩展）
  · runtime.db ``cron_run_log`` 增 ``run_id TEXT``（可空）+ 唯一部分索引
    ``idx_crl_run ON cron_run_log(run_id) WHERE run_id IS NOT NULL``
  · ``migrations-runtime/035_cron_run_log_run_id.sql`` 与 ``cron/storage.py`` 自愈等价
  · flow.db 迁移 ``050_cron_run_source_job_index.sql`` 只加
    ``idx_ar_source_job ON agent_runs(source_job_id, created_at_ms)``，不改列

三条验收面：

1. **新库**：自愈 DDL 生成 ``run_id`` 列与唯一部分索引；同一 ``run_id`` 不能插两行，
   多个 NULL 可以共存。
2. **旧库**：先建旧 schema 的 ``cron_run_log`` + 旧数据，再跑自愈/迁移 → 幂等补列、
   旧行可读、``run_id`` 为 NULL、重跑不报错。
3. **迁移可重放**：runtime 035 / flow 050 重复执行不报错；ledger 行为符合现有约定。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from shepherd.cron import storage as ST
from shepherd.flow import db as flow_db
from shepherd.migration_runner import Migration, MigrationRunner

SRC = Path(__file__).resolve().parents[1] / "src" / "shepherd"
RUNTIME_MIGRATIONS_DIR = SRC / "migrations-runtime"
MIGRATION_050 = SRC / "migrations" / "050_cron_run_source_job_index.sql"
MIGRATION_035_CANDIDATES = sorted(RUNTIME_MIGRATIONS_DIR.glob("*_cron_run_log_run_id.sql"))
assert len(MIGRATION_035_CANDIDATES) == 1, MIGRATION_035_CANDIDATES
MIGRATION_035: Path = MIGRATION_035_CANDIDATES[0]

#: 0.3.1 之前的 cron_run_log 形态（没有 run_id）。
LEGACY_RUN_LOG_DDL = """
CREATE TABLE cron_run_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES cron_jobs(id),
    status TEXT NOT NULL,
    started_at TEXT DEFAULT (datetime('now', 'localtime')),
    completed_at TEXT,
    duration_ms INTEGER,
    error TEXT,
    output TEXT,
    trigger_kind TEXT NOT NULL DEFAULT 'scheduled'
);
"""

JOB_ID = "job-legacy"


# ── helpers ─────────────────────────────────────


def _columns(db: Path, table: str) -> set[str]:
    conn = sqlite3.connect(str(db))
    try:
        return {str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")')}
    finally:
        conn.close()


def _index_names(db: Path) -> set[str]:
    conn = sqlite3.connect(str(db))
    try:
        return {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_%'"
            )
        }
    finally:
        conn.close()


def _index_sql(db: Path, name: str) -> str | None:
    conn = sqlite3.connect(str(db))
    try:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?", (name,)
        ).fetchone()
        return str(row[0]) if row else None
    finally:
        conn.close()


def _index_columns(db: Path, name: str) -> tuple[str, ...]:
    conn = sqlite3.connect(str(db))
    try:
        return tuple(
            str(row[2]) for row in conn.execute(f'PRAGMA index_info("{name}")')
        )
    finally:
        conn.close()


def _make_legacy_runtime_db(db: Path) -> None:
    """自愈建全新 schema → 把 cron_run_log 换回旧形态并写入两条旧轮次。"""
    ST.ensure_schema()
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("DROP TABLE cron_run_log")
        conn.execute(LEGACY_RUN_LOG_DDL)
        conn.execute(
            "INSERT INTO cron_jobs (id, name, schedule, job_type, owner) "
            "VALUES (?, 'legacy job', '*/5 * * * *', 'script', 'agent-a')",
            (JOB_ID,),
        )
        conn.executemany(
            "INSERT INTO cron_run_log (job_id, status, started_at, completed_at, output) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (JOB_ID, "ok", "2026-12-01 10:00:00", "2026-12-01 10:00:05", "old-1"),
                (JOB_ID, "error", "2026-12-02 10:00:00", "2026-12-02 10:00:01", "old-2"),
            ],
        )
        conn.commit()
    finally:
        conn.close()


def _apply_migration(db: Path, path: Path, version: int) -> None:
    runner = MigrationRunner(str(db))
    runner.ensure_schema_version_table()
    runner.apply(
        Migration(
            version=version,
            name=path.stem,
            path=str(path),
            description=path.stem,
        )
    )


def _ledger_versions(db: Path) -> set[int]:
    conn = sqlite3.connect(str(db))
    try:
        return {int(row[0]) for row in conn.execute("SELECT version FROM schema_version")}
    finally:
        conn.close()


# ── 1. 新库 ─────────────────────────────────────


class TestFreshRuntimeDb:
    def test_selfheal_creates_run_id_and_unique_partial_index(self, tmp_path, monkeypatch):
        db = tmp_path / "runtime.db"
        monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(db))

        ST.ensure_schema()

        assert "run_id" in _columns(db, "cron_run_log")
        assert "idx_crl_run" in _index_names(db)
        assert _index_columns(db, "idx_crl_run") == ("run_id",)
        sql = _index_sql(db, "idx_crl_run") or ""
        assert "UNIQUE" in sql.upper()
        assert "WHERE run_id IS NOT NULL" in sql

    def test_unique_run_id_and_multiple_nulls(self, tmp_path, monkeypatch):
        db = tmp_path / "runtime.db"
        monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(db))
        ST.ensure_schema()

        conn = sqlite3.connect(str(db))
        try:
            conn.execute(
                "INSERT INTO cron_jobs (id, name, schedule, job_type, owner) "
                "VALUES ('j1', 'j1', '*/5 * * * *', 'script', 'agent-a')"
            )
            # 多个 NULL 可以共存（旧轮次/未接入 run 的执行）
            conn.executemany(
                "INSERT INTO cron_run_log (job_id, status, run_id) VALUES ('j1', 'ok', ?)",
                [(None,), (None,), (None,)],
            )
            conn.execute(
                "INSERT INTO cron_run_log (job_id, status, run_id) "
                "VALUES ('j1', 'ok', 'run-1')"
            )
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO cron_run_log (job_id, status, run_id) "
                    "VALUES ('j1', 'error', 'run-1')"
                )
        finally:
            conn.close()

    def test_repeated_ensure_schema_is_idempotent(self, tmp_path, monkeypatch):
        db = tmp_path / "runtime.db"
        monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(db))
        for _ in range(3):
            ST.ensure_schema()
        assert "run_id" in _columns(db, "cron_run_log")
        assert "idx_crl_run" in _index_names(db)


# ── 2. 旧库 ─────────────────────────────────────


class TestLegacyRuntimeDb:
    def test_selfheal_adds_column_and_keeps_old_rows(self, tmp_path, monkeypatch):
        db = tmp_path / "runtime.db"
        monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(db))
        _make_legacy_runtime_db(db)
        assert "run_id" not in _columns(db, "cron_run_log")

        ST.ensure_schema()
        ST.ensure_schema()  # 重跑不报错

        assert "run_id" in _columns(db, "cron_run_log")
        assert "idx_crl_run" in _index_names(db)

        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT status, output, run_id FROM cron_run_log ORDER BY id"
            ).fetchall()
        finally:
            conn.close()
        assert len(rows) == 2
        assert [r["output"] for r in rows] == ["old-1", "old-2"]
        assert all(r["run_id"] is None for r in rows)

        records = ST.list_run_records(job_id=JOB_ID)
        assert [r["output"] for r in records] == ["old-2", "old-1"]
        assert all(r["run_id"] is None for r in records)

    def test_old_insert_shape_still_works_after_upgrade(self, tmp_path, monkeypatch):
        """旧写入列清单（不含 run_id）照常插入 → run_id 默认 NULL。"""
        db = tmp_path / "runtime.db"
        monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(db))
        _make_legacy_runtime_db(db)
        ST.ensure_schema()

        conn = sqlite3.connect(str(db))
        try:
            conn.execute(
                "INSERT INTO cron_run_log (job_id, status, started_at, completed_at, "
                "duration_ms, error, output, trigger_kind) "
                "VALUES (?, 'ok', '2026-12-19 00:00:00', '2026-12-19 00:00:01', "
                "1000, NULL, 'new', 'scheduled')",
                (JOB_ID,),
            )
            conn.commit()
            row = conn.execute(
                "SELECT run_id FROM cron_run_log WHERE output = 'new'"
            ).fetchone()
        finally:
            conn.close()
        assert row[0] is None


# ── 3. runtime 迁移 035 ─────────────────────────


class TestRuntimeMigration035:
    def test_migration_declares_runtime_carrier_and_requires_table(self):
        migration = Migration(
            version=int(MIGRATION_035.name[:3]),
            name=MIGRATION_035.stem,
            path=str(MIGRATION_035),
            description=MIGRATION_035.stem,
        )
        assert MigrationRunner._declared_carrier(migration) == "runtime"
        assert "cron_run_log" in MigrationRunner._declared_required_tables(migration)

    def test_migration_on_legacy_db_and_replay(self, tmp_path, monkeypatch):
        db = tmp_path / "runtime.db"
        monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(db))
        _make_legacy_runtime_db(db)
        assert "run_id" not in _columns(db, "cron_run_log")

        _apply_migration(db, MIGRATION_035, 35)
        assert "run_id" in _columns(db, "cron_run_log")
        assert "idx_crl_run" in _index_names(db)
        assert 35 in _ledger_versions(db)

        conn = sqlite3.connect(str(db))
        try:
            rows = conn.execute("SELECT run_id FROM cron_run_log").fetchall()
        finally:
            conn.close()
        assert rows == [(None,), (None,)]

        # 迁移后自愈再跑也不报错；迁移重复 apply 也不报错（补列预检）
        ST.ensure_schema()
        _apply_migration(db, MIGRATION_035, 35)
        assert "idx_crl_run" in _index_names(db)
        assert 35 in _ledger_versions(db)

    def test_migration_skips_whole_file_when_table_missing(self, tmp_path):
        """requires-table：cron_run_log 不在本库 ⇒ 整文件跳过 + 照记账本。"""
        db = tmp_path / "runtime-sparse.db"
        _apply_migration(db, MIGRATION_035, 35)
        assert 35 in _ledger_versions(db)
        conn = sqlite3.connect(str(db))
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cron_run_log'"
            ).fetchone()
        finally:
            conn.close()
        assert exists is None

    def test_migration_skips_on_flow_db_carrier_mismatch(self, tmp_path):
        """载体错配（flow.db）⇒ 整文件跳过 + 照记账本，不碰 flow.db。"""
        db = tmp_path / "flow.db"
        flow_db.ensure_schema(str(db))
        assert "cron_run_log" not in {
            r[0]
            for r in sqlite3.connect(str(db)).execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        _apply_migration(db, MIGRATION_035, 35)
        assert 35 in _ledger_versions(db)
        assert "cron_run_log" not in {
            r[0]
            for r in sqlite3.connect(str(db)).execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }


# ── 4. flow 迁移 050 ────────────────────────────


class TestFlowMigration050:
    def test_migration_only_adds_index(self):
        sql = MIGRATION_050.read_text(encoding="utf-8")
        body = "\n".join(
            line for line in sql.splitlines() if not line.lstrip().startswith("--")
        )
        assert "CREATE INDEX IF NOT EXISTS idx_ar_source_job" in body
        assert "ALTER TABLE" not in body.upper()
        assert "ADD COLUMN" not in body.upper()

    def test_migration_adds_index_and_replay_is_idempotent(self, tmp_path):
        db = tmp_path / "flow.db"
        flow_db.ensure_schema(str(db))
        conn = sqlite3.connect(str(db))
        try:
            conn.execute("DROP INDEX IF EXISTS idx_ar_source_job")
            conn.commit()
            before_cols = {
                str(r[1]) for r in conn.execute("PRAGMA table_info(agent_runs)")
            }
        finally:
            conn.close()
        assert "idx_ar_source_job" not in _index_names(db)

        _apply_migration(db, MIGRATION_050, 50)

        assert "idx_ar_source_job" in _index_names(db)
        assert _index_columns(db, "idx_ar_source_job") == (
            "source_job_id",
            "created_at_ms",
        )
        assert 50 in _ledger_versions(db)
        assert _columns(db, "agent_runs") == before_cols  # 不改列、不新增列

        _apply_migration(db, MIGRATION_050, 50)  # 重放不报错
        assert "idx_ar_source_job" in _index_names(db)

    def test_flow_ensure_schema_self_heals_index(self, tmp_path):
        db = tmp_path / "flow.db"
        flow_db.ensure_schema(str(db))
        conn = sqlite3.connect(str(db))
        try:
            conn.execute("DROP INDEX IF EXISTS idx_ar_source_job")
            conn.commit()
        finally:
            conn.close()
        assert "idx_ar_source_job" not in _index_names(db)

        flow_db.ensure_schema(str(db))

        assert "idx_ar_source_job" in _index_names(db)
        assert _index_columns(db, "idx_ar_source_job") == (
            "source_job_id",
            "created_at_ms",
        )

    def test_migration_skips_when_agent_runs_missing(self, tmp_path):
        db = tmp_path / "flow-sparse.db"
        _apply_migration(db, MIGRATION_050, 50)
        assert 50 in _ledger_versions(db)
        conn = sqlite3.connect(str(db))
        try:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_runs'"
            ).fetchone()
        finally:
            conn.close()
        assert exists is None
