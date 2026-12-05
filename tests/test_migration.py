"""Tests for MigrationRunner."""

from __future__ import annotations

import logging
import os
import shutil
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


def expected_versions(migrations_dir: str) -> list[int]:
    """目录里的迁移版本号（按序）—— 不写死条数：加迁移不该让测试变成改数字。"""
    return sorted(
        int(name[:3])
        for name in os.listdir(migrations_dir)
        if len(name) > 4 and name[:3].isdigit() and name.endswith(".sql")
    )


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
        assert len(pending) == len(expected_versions(migrations_dir))
        assert [m.version for m in pending] == expected_versions(migrations_dir)


class TestMigrationExecution:

    def test_run_all_creates_all_tables(self, tmp_db, migrations_dir):
        """5. run_all 创建所有表。"""
        runner = make_runner(tmp_db, migrations_dir)
        applied = runner.run_all()
        assert len(applied) == len(expected_versions(migrations_dir))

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
            "business_lines",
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

        assert [r[0] for r in rows] == expected_versions(migrations_dir)

    def test_run_all_idempotent(self, tmp_db, migrations_dir):
        """7. 二次 run_all 不重复执行迁移。"""
        runner = make_runner(tmp_db, migrations_dir)
        first = runner.run_all()
        assert len(first) == len(expected_versions(migrations_dir))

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


class TestCronSchemaSelfHealCollision:
    """迁移账本 × 自愈补列 —— 两个 schema 写手写同一张 ``cron_jobs``，顺序不得决定成败。

    机制：``cron/storage.py::ensure_schema()`` 是生产 runtime.db 的幂等自愈写手
    （按 ``_ADDED_JOB_COLUMNS`` 补 017/018/019 的列），而为「新鲜安装与测试」写的
    版本化迁移文件里是**裸** ``ALTER TABLE … ADD COLUMN``。两个写手写同一张表时，
    自愈先跑、迁移后跑就会撞 ``duplicate column name``，把建库/迁移期直接抛。

    因此**顺序必须被用例钉住**（跑一遍碰运气不算验收）：两种顺序都必须绿。
    """

    @staticmethod
    def _ensure_cron_schema() -> None:
        from shepherd.cron.storage import ensure_schema

        ensure_schema()

    def _cron_job_columns(self, path: str) -> set[str]:
        conn = sqlite3.connect(path)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(cron_jobs)")}
        conn.close()
        return cols

    def _assert_columns_complete(self, path: str) -> None:
        from shepherd.cron.storage import _ADDED_JOB_COLUMNS

        columns = self._cron_job_columns(path)
        assert set(_ADDED_JOB_COLUMNS) <= columns, (
            "cron_jobs 缺列：" + ", ".join(sorted(set(_ADDED_JOB_COLUMNS) - columns))
        )
        assert "owner" in columns  # 018 由 profile 重命名而来

    def test_selfheal_then_migrate_is_green(self, tmp_db, migrations_dir, monkeypatch, caplog):
        """15. 先自愈补列 → 后跑迁移：不得抛 duplicate column，且跳过必须进日志。"""
        monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", tmp_db)
        self._ensure_cron_schema()

        runner = make_runner(tmp_db, migrations_dir)
        with caplog.at_level(logging.WARNING, logger="shepherd.migration_runner"):
            applied = runner.run_all()

        # 账本语义不削弱：已应用的仍记、未应用的仍补（一条不少）
        assert [m.version for m in applied] == expected_versions(migrations_dir)
        assert runner.get_applied_versions() == set(expected_versions(migrations_dir))
        self._assert_columns_complete(tmp_db)

        # 「跳过」这件事必须可见 —— 不许静默
        skipped = [r.getMessage() for r in caplog.records]
        assert any("cron_jobs.running_since" in msg for msg in skipped), skipped
        assert any("cron_jobs.flow" in msg for msg in skipped), skipped
        assert any("RENAME COLUMN" in msg for msg in skipped), skipped

    def test_migrate_then_selfheal_is_green(self, tmp_db, migrations_dir, monkeypatch):
        """16. 先跑迁移 → 后自愈补列：同样不得抛（自愈本身幂等）。"""
        monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", tmp_db)
        runner = make_runner(tmp_db, migrations_dir)
        assert len(runner.run_all()) == len(expected_versions(migrations_dir))

        self._ensure_cron_schema()  # 不得抛 duplicate column
        self._ensure_cron_schema()  # 重复自愈也幂等
        self._assert_columns_complete(tmp_db)

    def test_run_all_twice_after_selfheal(self, tmp_db, migrations_dir, monkeypatch):
        """17. 自愈 → 迁移 → 再迁移：第二次无新迁移（避免顺序敏感）。"""
        monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", tmp_db)
        self._ensure_cron_schema()
        runner = make_runner(tmp_db, migrations_dir)
        assert len(runner.run_all()) == len(expected_versions(migrations_dir))
        assert runner.run_all() == []
        self._assert_columns_complete(tmp_db)

    def test_real_errors_still_raise(self, tmp_db, tmp_path):
        """18. 预检只跳过「无事可做」的语句 —— 其余真错误照旧响亮（不靠 try/except 吞异常）。

        非「补列 / 重命名」形态的语句**不做任何形态识别**：表不存在就是项目缺迁移，
        必须抛（否则「漏跑建表迁移 / 拼错表名」会被静默吞掉）。补列迁移的表不存在是
        唯一的「无事可做」例外，判据见 ``TestAddColumnOnMissingTable``。
        """
        migrations = tmp_path / "migrations"
        migrations.mkdir()
        (migrations / "001_bogus.sql").write_text(
            "CREATE INDEX idx_bogus ON table_that_does_not_exist (x);\n",
            encoding="utf-8",
        )
        runner = make_runner(tmp_db, str(migrations))
        with pytest.raises(sqlite3.OperationalError):
            runner.run_all()

    def test_rename_with_missing_targets_still_raises(self, tmp_db, tmp_path):
        """19. 「旧列不在、新列也不在」的重命名不是「已满足」，必须照旧抛。"""
        migrations = tmp_path / "migrations"
        migrations.mkdir()
        (migrations / "001_rename.sql").write_text(
            "CREATE TABLE t (a TEXT);\n"
            "ALTER TABLE t RENAME COLUMN b TO c;\n",
            encoding="utf-8",
        )
        runner = make_runner(tmp_db, str(migrations))
        with pytest.raises(sqlite3.OperationalError):
            runner.run_all()


class TestAddColumnOnMissingTable:
    """补列迁移在「表还没建出来」的库上 = 无事可做 ⇒ 跳过，不是炸。

    场景来自一条真实回归：``tests/test_session_lineage.py`` 的「v15 旧库」fixture 手写
    ignore 名单漏了 022，于是 022 在没有 021 建表语句的库上执行 ⇒ ``no such table:
    business_lines``（只在跑全量时才暴露）。补列语句的语义是「保证该列存在」，表由
    建表者**连同列一起**创建 ⇒ 补列先到时**还没轮到**，跳过（见 docs/ADR.md 2026-10-12 条）。
    """

    REAL_021 = "021_business_lines.sql"
    REAL_022 = "022_business_line_effective_layer.sql"
    NEW_COLUMNS = {"effective_layer", "owner_profile"}

    @staticmethod
    def _partial_dir(tmp_path, names: list[str], migrations_dir: str) -> str:
        """只把指定的真实迁移文件拷进临时目录 —— 造一个「只跑了部分迁移」的库。"""
        dst = tmp_path / "migrations-partial"
        dst.mkdir(exist_ok=True)
        for name in names:
            shutil.copy2(Path(migrations_dir) / name, dst / name)
        return str(dst)

    @staticmethod
    def _columns(db: str, table: str) -> set[str]:
        conn = sqlite3.connect(db)
        cols = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
        conn.close()
        return cols

    def test_022_on_empty_db_skips_instead_of_raising(
        self, tmp_db, tmp_path, migrations_dir, caplog
    ):
        """20. 没有 business_lines 表的库上应用 022 ⇒ 跳过 + WARN，不抛，账本仍记。"""
        runner = make_runner(
            tmp_db, self._partial_dir(tmp_path, [self.REAL_022], migrations_dir)
        )
        with caplog.at_level(logging.WARNING, logger="shepherd.migration_runner"):
            applied = runner.run_all()

        assert [m.version for m in applied] == [22]
        assert runner.get_applied_versions() == {22}
        msgs = [r.getMessage() for r in caplog.records]
        assert any("business_lines" in m and "does not exist" in m for m in msgs), msgs

        conn = sqlite3.connect(tmp_db)
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        conn.close()
        assert "business_lines" not in tables  # 补列迁移不代建表

    def test_022_on_021_database_adds_both_columns(
        self, tmp_db, tmp_path, migrations_dir
    ):
        """21. 正常路径不退化：021 建表 + 022 补列 ⇒ 两列齐全。"""
        runner = make_runner(
            tmp_db,
            self._partial_dir(tmp_path, [self.REAL_021, self.REAL_022], migrations_dir),
        )
        assert [m.version for m in runner.run_all()] == [21, 22]
        assert self.NEW_COLUMNS <= self._columns(tmp_db, "business_lines")

    def test_022_reapplied_skips_already_existing_columns(
        self, tmp_db, tmp_path, migrations_dir, caplog
    ):
        """22. 原有预检没被改坏：022 再跑一遍 ⇒ 两列「已存在」各跳一次。"""
        runner = make_runner(
            tmp_db,
            self._partial_dir(tmp_path, [self.REAL_021, self.REAL_022], migrations_dir),
        )
        runner.run_all()

        again = Migration(
            version=22,
            name="business_line_effective_layer",
            path=os.path.join(runner.migrations_dir, self.REAL_022),
            description="022 (re-applied)",
        )
        with caplog.at_level(logging.WARNING, logger="shepherd.migration_runner"):
            runner.apply(again)

        skipped = [r.getMessage() for r in caplog.records if "already exists" in r.getMessage()]
        assert len(skipped) == 2, skipped
        assert self.NEW_COLUMNS <= self._columns(tmp_db, "business_lines")


# ── 载体归属 · Carrier scope ────────────────────────────────

RUNTIME_MIGRATIONS_DIR = Path(__file__).parent.parent / "src" / "shepherd" / "migrations-runtime"


def runtime_migration_versions() -> list[int]:
    """``migrations-runtime/`` 里全部迁移版本号（升序）· 唯一真源 = 目录本身.

    不用硬编码 ``[27, 28]``：那是「改动即红」的变更探测器 —— 新加一条运行时迁移
    就假失败，而真正要断言的行为是「这个目录里的文件全部被按载体规则处理」。
    """
    return [int(p.name[:3]) for p in sorted(RUNTIME_MIGRATIONS_DIR.glob("*.sql"))]


class TestCarrierScope:
    """运行时库（``runtime.db``）专属迁移不得在 flow.db / memory.db 上落地。

    来由：``027_session_scope.sql`` / ``028_binding_chat_type.sql`` 讲的是 ``sessions`` /
    ``session_bindings``（运行时库的表），原先却放在 ``migrations/``（迁移账本库的基线）。
    于是手工 ``MigrationRunner(flow.db).run_all()`` 会在 027 的
    ``CREATE INDEX … ON sessions`` 上炸（表不在本库），而 028 的 ``CREATE TABLE``
    更糟 —— 它会在 flow.db 里**建出**运行时表。现在两条纪律：

    1. 文件搬家 —— 载体专属迁移住 ``migrations-runtime/``，默认目录（flow/memory 基线）
       不再看得到它们；
    2. 文件头 ``-- carrier-db: runtime`` —— 万一有人拿着 runtime 目录去跑别的库，
       ``MigrationRunner`` 按「声明载体 ≠ 目标载体」整文件跳过 + WARN（ADR 2026-11-26）。
    """

    @staticmethod
    def _tables(db: Path) -> set[str]:
        conn = sqlite3.connect(str(db))
        try:
            return {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        finally:
            conn.close()

    @staticmethod
    def _columns(db: Path, table: str) -> set[str]:
        conn = sqlite3.connect(str(db))
        try:
            return {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
        finally:
            conn.close()

    @staticmethod
    def _make_flow_db(path: Path) -> None:
        """造一个 **flow.db 形状**的库：用真实的 ``flow/db.py::ensure_schema()``（不手抄 DDL）。"""
        from shepherd.flow import db as flow_db

        old = (flow_db.DB_PATH, flow_db.FLOW_DB_PATH)
        flow_db.DB_PATH = flow_db.FLOW_DB_PATH = str(path)
        try:
            flow_db.ensure_schema()
        finally:
            flow_db.DB_PATH, flow_db.FLOW_DB_PATH = old

    @staticmethod
    def _make_runtime_db(path: Path) -> None:
        """造一个 **runtime.db 形状**的库（老结构：sessions 没有 chat_id、无 session_bindings）。"""
        conn = sqlite3.connect(str(path))
        try:
            conn.executescript(
                """
                CREATE TABLE sessions (
                    id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL,
                    user_id TEXT,
                    platform TEXT DEFAULT 'feishu',
                    mode TEXT DEFAULT 'daily',
                    title TEXT,
                    message_count INTEGER DEFAULT 0,
                    token_count INTEGER DEFAULT 0,
                    compression_count INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now','localtime')),
                    updated_at TEXT DEFAULT (datetime('now','localtime')),
                    ended_at TEXT
                );
                CREATE TABLE messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT DEFAULT (datetime('now','localtime'))
                );
                """
            )
            conn.commit()
        finally:
            conn.close()

    def test_flow_db_copy_runs_default_dir_without_error(self, tmp_path, migrations_dir):
        """23. 默认迁移目录在 flow.db 副本上跑完不抛（027/028 已迁出 ⇒ 不再炸）。"""
        db = tmp_path / "flow.db"
        self._make_flow_db(db)

        runner = make_runner(str(db), migrations_dir)
        applied = runner.run_all()

        assert [m.version for m in applied] == expected_versions(migrations_dir)
        # 「运行时迁移没有混进 flow.db」按**迁移名**判，不按版本号：两个目录各自的
        # 编号序列会重号（默认目录有 029_acceptance_superseded，运行时目录有
        # 029_project_groups）—— 拿数字比会把「别人家的 29」误认成同一条迁移。
        runtime_names = {p.stem for p in RUNTIME_MIGRATIONS_DIR.glob("*.sql")}
        assert not ({m.name for m in applied} & runtime_names)
        assert "session_bindings" not in self._tables(db)  # 没有运行时表混进来

    def test_runtime_dir_on_flow_db_skips_both_with_warn(self, tmp_path, caplog):
        """24. 载体错配 ⇒ 该目录全部文件整文件跳过：不建表、不炸、账本照记、WARN 点名载体。"""
        db = tmp_path / "flow.db"
        self._make_flow_db(db)
        runner = make_runner(str(db), str(RUNTIME_MIGRATIONS_DIR))

        with caplog.at_level(logging.WARNING, logger="shepherd.migration_runner"):
            applied = runner.run_all()

        expected = runtime_migration_versions()
        assert [m.version for m in applied] == expected
        assert runner.get_applied_versions() == set(expected)  # 账本语义不削弱
        assert "session_bindings" not in self._tables(db)

        warns = [r.getMessage() for r in caplog.records]
        carrier_warns = [m for m in warns if "载体库不匹配" in m]
        assert len(carrier_warns) == len(expected), warns
        assert all("runtime" in m and "flow" in m for m in carrier_warns), carrier_warns

    def test_runtime_dir_on_runtime_db_applies_both(self, tmp_path):
        """25. 载体匹配 ⇒ 原语义不变：sessions 补 chat_id + session_bindings 三列主键。"""
        db = tmp_path / "runtime.db"
        self._make_runtime_db(db)
        runner = make_runner(str(db), str(RUNTIME_MIGRATIONS_DIR))

        assert [m.version for m in runner.run_all()] == runtime_migration_versions()
        assert "chat_id" in self._columns(db, "sessions")
        assert {"profile_id", "user_id", "chat_type"} <= self._columns(db, "session_bindings")
        # 029（群 → 项目绑定）也在本载体：迁移跑完表就该在
        assert "project_groups" in self._tables(db)
        # 二次运行不重复执行（账本生效）
        assert runner.run_all() == []

    def test_unknown_db_name_is_not_blocked(self, tmp_path):
        """26. 认不出的库名（测试临时库 / 手工副本）⇒ 不参与载体判定，照跑。

        取舍：误杀一条本该应用的迁移，比误放一条代价更大 —— 临时库本来就该跑全部迁移。
        """
        db = tmp_path / "tmpab12cd.db"
        self._make_runtime_db(db)
        runner = make_runner(str(db), str(RUNTIME_MIGRATIONS_DIR))
        assert [m.version for m in runner.run_all()] == runtime_migration_versions()

    def test_every_runtime_migration_declares_its_carrier(self):
        """27. 静态守卫：``migrations-runtime/`` 里每个文件都必须声明 ``carrier-db``。

        没有这条断言，「新加运行时迁移忘了写载体」会让上一条纪律静默失效
        （文件照样会被拿到错的库上去跑）。
        """
        assert RUNTIME_MIGRATIONS_DIR.is_dir()
        files = sorted(RUNTIME_MIGRATIONS_DIR.glob("*.sql"))
        assert files, "migrations-runtime/ 不该为空（否则本类断言恒真）"

        missing = []
        for path in files:
            migration = Migration(
                version=int(path.name[:3]),
                name=path.stem,
                path=str(path),
                description=path.stem,
            )
            if MigrationRunner._declared_carrier(migration) != "runtime":
                missing.append(path.name)
        assert not missing, f"缺 `-- carrier-db: runtime` 声明: {missing}"

