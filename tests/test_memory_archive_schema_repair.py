"""``memory_archive.archived_at`` 修复 · the column must exist before 015's indexes.

问题 · Symptom
--------------
``015_tiered_memory.sql`` 用 ``CREATE TABLE IF NOT EXISTS memory_archive`` 建外存表，
而 **``CREATE TABLE IF NOT EXISTS`` 不会给已存在的表补列**。老库的
``memory_archive``（旧版 ``ImprintBackend._init_db()`` 的 DDL 没有 ``archived_at``）
因此缺这一列，紧随其后的 ``idx_ma_agent`` / ``idx_ma_user`` 直接
``no such column: archived_at``，整轮迁移中断 —— 库停在 014，015 之后的
新装/升级路径全断。

第二条路径 · The second path (why fixing 015 alone is not enough)
----------------------------------------------------------------
生产库**已有迁移账本**，而 ``bootstrap_memory_db()`` 对「有账本」的库运行期一条迁移
都不跑（账本在 ⇒ 结构归属已定）。所以「只改 015」对生产启动路径毫无作用：那条路
只有 ``ImprintBackend._init_db()`` 的幂等自愈能补列、补索引。

约定 · Contract under test
--------------------------
1. 015 对「表存在但缺列」的库补列后再建索引；二次执行幂等；
2. ``_init_db()`` 对「有账本」的老库同样自愈（补列 + 补齐 015 的两个索引），
   且**同名不同形**的旧索引（``idx_ma_user`` 曾在 ``(user_id, agent_profile)`` 上）
   会被改成 015 的形状；
3. **不伪造历史时间**：旧记录 ``archived_at`` 保持 ``NULL``；新写入由插入方
   显式给时间（老库那列没有 DEFAULT）。

跑法 · How to run
-----------------
``pytest tests/test_memory_archive_schema_repair.py -q``
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from shepherd.memory_backend import ImprintBackend
from shepherd.migration_runner import MEMORY_SCHEMA_MAX, Migration, MigrationRunner

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "src" / "shepherd" / "migrations"

#: 报错现场的 ``memories`` 形态（只有最基本的几列；015 的 7 条补列一条都还没上）。
_MINIMAL_MEMORIES_DDL = """
CREATE TABLE memories (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    content    TEXT,
    status     TEXT,
    confidence REAL
);
"""

#: 生产 ``memories`` 形态（015 的列都已存在）—— ``_init_db`` 不补 memories 的列，
#: 拿最小形态去跑它只会得到另一个无关的 ``no such column: tier``，掩盖本文件的主题。
_FULL_MEMORIES_DDL = """
CREATE TABLE memories (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    scope               TEXT NOT NULL,
    user_id             TEXT,
    agent_profile       TEXT NOT NULL,
    category            TEXT NOT NULL,
    predicate           TEXT NOT NULL,
    object              TEXT NOT NULL,
    confidence          REAL DEFAULT 0.5,
    source              TEXT NOT NULL,
    evidence_count      INTEGER DEFAULT 1,
    status              TEXT DEFAULT 'active',
    contradiction_flag  INTEGER DEFAULT 0,
    superseded_by       INTEGER,
    last_accessed       TEXT,
    tier                TEXT DEFAULT 'short_term',
    decay_started_at    TEXT,
    decay_stopped_at    TEXT,
    confirmed_by_user   INTEGER DEFAULT 0,
    confirmed_at        TEXT,
    is_shared           INTEGER DEFAULT 0,
    challenged          INTEGER DEFAULT 0,
    created_at          TEXT DEFAULT (datetime('now', 'localtime')),
    updated_at          TEXT DEFAULT (datetime('now', 'localtime'))
);
"""

#: 老库的 ``memory_archive``：列与 015 一致，**只缺 ``archived_at``**（旧版
#: ``_init_db`` 的 DDL 原样），外加那个建在 ``(user_id, agent_profile)`` 上的旧索引。
_LEGACY_ARCHIVE_DDL = """
CREATE TABLE memory_archive (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    original_id     INTEGER,
    scope           TEXT NOT NULL,
    user_id         TEXT,
    agent_profile   TEXT NOT NULL,
    category        TEXT,
    predicate       TEXT NOT NULL,
    object          TEXT NOT NULL,
    confidence      REAL,
    source          TEXT,
    evidence_count  INTEGER DEFAULT 1,
    tier            TEXT DEFAULT 'short_term',
    archived_reason TEXT NOT NULL,
    is_shared       INTEGER DEFAULT 0,
    created_at      TEXT DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX idx_ma_user ON memory_archive(user_id, agent_profile);
"""


# ── helpers ─────────────────────────────────────


def _make_ledgered_db(tmp_path, ledger_max: int, memories_ddl: str) -> Path:
    """造一个「账本已到 ``ledger_max``、``memory_archive`` 是老形态」的 memory.db。"""
    db = tmp_path / "memory.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE schema_version ("
        "version INTEGER PRIMARY KEY, applied_at TEXT, description TEXT)"
    )
    conn.executemany(
        "INSERT INTO schema_version (version, description) VALUES (?, ?)",
        [(v, f"legacy {v}") for v in range(1, ledger_max + 1)],
    )
    conn.executescript(memories_ddl)
    conn.executescript(_LEGACY_ARCHIVE_DDL)
    conn.execute(
        "INSERT INTO memory_archive "
        "(original_id, scope, agent_profile, predicate, object, archived_reason) "
        "VALUES (7, 'user', 'agent-a', 'likes', 'tea', 'manual')"
    )
    conn.commit()
    conn.close()
    return db


def _columns(db: Path, table: str) -> set[str]:
    conn = sqlite3.connect(db)
    try:
        return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
    finally:
        conn.close()


def _index_columns(db: Path, name: str) -> tuple[str, ...] | None:
    """索引的列序（不存在 ⇒ ``None``）。按**列**判定，不按名字 —— 同名不同形正是本 bug。"""
    conn = sqlite3.connect(db)
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?", (name,)
        ).fetchone()
        if exists is None:
            return None
        return tuple(row[2] for row in conn.execute(f'PRAGMA index_info("{name}")'))
    finally:
        conn.close()


def _archived_at_values(db: Path) -> list[str | None]:
    conn = sqlite3.connect(db)
    try:
        return [row[0] for row in conn.execute("SELECT archived_at FROM memory_archive")]
    finally:
        conn.close()


def _count(db: Path, table: str) -> int:
    conn = sqlite3.connect(db)
    try:
        return int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
    finally:
        conn.close()


def _schema_fingerprint(db: Path) -> list[tuple[str, str, str]]:
    conn = sqlite3.connect(db)
    try:
        return [
            (row[0], row[1], row[2] or "")
            for row in conn.execute(
                "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
            )
        ]
    finally:
        conn.close()


def _migration_015(runner: MigrationRunner) -> Migration:
    path = MIGRATIONS_DIR / "015_tiered_memory.sql"
    assert path.is_file(), path
    return Migration(
        version=15, name="tiered_memory", path=str(path), description="015 (re-applied)"
    )


# ── 1. 015 在「表已存在但缺列」的库上能跑完 ──────────────


class TestMigration015RepairsLegacyArchive:

    def test_pending_015_completes_on_legacy_archive(self, tmp_path):
        """复现原缺陷：账本到 014 + 老 archive 表 ⇒ 015 必须补列后建索引，不再抛。"""
        db = _make_ledgered_db(tmp_path, 14, _MINIMAL_MEMORIES_DDL)
        assert "archived_at" not in _columns(db, "memory_archive")

        runner = MigrationRunner(str(db))
        applied = runner.run_all(max_version=MEMORY_SCHEMA_MAX)

        assert [m.version for m in applied] == [15]
        assert "archived_at" in _columns(db, "memory_archive")
        assert _index_columns(db, "idx_ma_agent") == ("agent_profile", "archived_at")
        assert _index_columns(db, "idx_ma_user") == ("user_id", "archived_at")

    def test_old_rows_keep_null_and_are_preserved(self, tmp_path):
        """补列不伪造历史时间：旧行的 archived_at 保持 NULL，记录一条不少。"""
        db = _make_ledgered_db(tmp_path, 14, _MINIMAL_MEMORIES_DDL)
        MigrationRunner(str(db)).run_all(max_version=MEMORY_SCHEMA_MAX)

        assert _count(db, "memory_archive") == 1
        assert _archived_at_values(db) == [None]
        # 旧字段还在（补列不是重建表）
        assert {"archived_reason", "predicate", "object", "tier"} <= _columns(
            db, "memory_archive"
        )

    def test_second_run_is_idempotent(self, tmp_path):
        """015 第二次执行必须幂等：不再补列、不再重建索引、不改结构。"""
        db = _make_ledgered_db(tmp_path, 14, _MINIMAL_MEMORIES_DDL)
        runner = MigrationRunner(str(db))
        runner.run_all(max_version=MEMORY_SCHEMA_MAX)
        fingerprint = _schema_fingerprint(db)

        assert runner.run_all(max_version=MEMORY_SCHEMA_MAX) == []
        assert _schema_fingerprint(db) == fingerprint

    def test_direct_reapply_is_idempotent(self, tmp_path):
        """绕过账本直接重放 015（doctor / repair 场景）⇒ 不抛 duplicate column。"""
        db = _make_ledgered_db(tmp_path, 14, _MINIMAL_MEMORIES_DDL)
        runner = MigrationRunner(str(db))
        runner.run_all(max_version=MEMORY_SCHEMA_MAX)

        runner.apply(_migration_015(runner))  # 不得抛

        assert _index_columns(db, "idx_ma_agent") == ("agent_profile", "archived_at")
        assert _index_columns(db, "idx_ma_user") == ("user_id", "archived_at")
        assert _count(db, "memory_archive") == 1
        assert _archived_at_values(db) == [None]

    def test_fresh_install_keeps_timestamp_default(self, tmp_path):
        """新库的表由 015 的 CREATE TABLE 建出 ⇒ archived_at 仍有 DEFAULT（新行自动带时间）。"""
        db = tmp_path / "memory.db"
        MigrationRunner(str(db)).run_all(max_version=MEMORY_SCHEMA_MAX)

        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO memory_archive "
            "(scope, agent_profile, category, predicate, object, source, archived_reason) "
            "VALUES ('user', 'agent-a', 'fact', 'likes', 'tea', 'gate', 'manual')"
        )
        conn.commit()
        conn.close()

        assert _archived_at_values(db)[0], "新库里新行的 archived_at 不该是 NULL"


# ── 2. 生产路径：有账本 ⇒ 只有 _init_db 自愈能补 ─────────────


class TestInitDbSelfHealsLedgeredDb:

    def test_ledgered_legacy_db_is_healed_by_backend(self, tmp_path):
        """账本到 015（生产形态）+ 老 archive 表 ⇒ 构造 backend 即补齐列与两个索引。"""
        db = _make_ledgered_db(tmp_path, MEMORY_SCHEMA_MAX, _FULL_MEMORIES_DDL)
        assert "archived_at" not in _columns(db, "memory_archive")

        ImprintBackend(db_path=str(db))  # 生产启动路径：bootstrap 一条迁移都不跑

        assert "archived_at" in _columns(db, "memory_archive")
        assert _index_columns(db, "idx_ma_agent") == ("agent_profile", "archived_at")
        assert _index_columns(db, "idx_ma_user") == ("user_id", "archived_at")
        assert _count(db, "memory_archive") == 1
        assert _archived_at_values(db) == [None]

    def test_self_heal_is_idempotent(self, tmp_path):
        """再启动一次 ⇒ 结构指纹逐条不变（补列/索引重建都幂等）。"""
        db = _make_ledgered_db(tmp_path, MEMORY_SCHEMA_MAX, _FULL_MEMORIES_DDL)
        ImprintBackend(db_path=str(db))
        fingerprint = _schema_fingerprint(db)

        ImprintBackend(db_path=str(db))

        assert _schema_fingerprint(db) == fingerprint
        assert _count(db, "memory_archive") == 1

    def test_existing_timestamps_are_not_rewritten(self, tmp_path):
        """已有 archived_at 的库（新装形态）⇒ 自愈不改值、不重建数据。"""
        db = tmp_path / "memory.db"
        ImprintBackend(db_path=str(db))  # 新装：015 + 自愈
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO memory_archive "
            "(scope, agent_profile, category, predicate, object, source, "
            "archived_reason, archived_at) "
            "VALUES ('user', 'agent-a', 'fact', 'likes', 'tea', 'gate', "
            "'manual', '2026-01-02 03:04:05')"
        )
        conn.commit()
        conn.close()

        ImprintBackend(db_path=str(db))

        assert _archived_at_values(db) == ["2026-01-02 03:04:05"]

    def test_drifted_index_shape_is_rebuilt(self, tmp_path):
        """同名不同形的旧索引被改成 015 的形状（``CREATE INDEX IF NOT EXISTS`` 按名字跳过）。"""
        db = _make_ledgered_db(tmp_path, MEMORY_SCHEMA_MAX, _FULL_MEMORIES_DDL)
        assert _index_columns(db, "idx_ma_user") == ("user_id", "agent_profile")

        ImprintBackend(db_path=str(db))

        assert _index_columns(db, "idx_ma_user") == ("user_id", "archived_at")


# ── 3. 新写入的归档记录必须带时间 ────────────────────────


async def test_archiving_writes_explicit_archived_at(tmp_path):
    """老库那列没有 DEFAULT ⇒ 归档必须**显式**写时间，否则新记录落 NULL。"""
    db = _make_ledgered_db(tmp_path, MEMORY_SCHEMA_MAX, _FULL_MEMORIES_DDL)
    backend = ImprintBackend(db_path=str(db))

    conn = sqlite3.connect(db)
    cur = conn.execute(
        "INSERT INTO memories (scope, user_id, agent_profile, category, predicate, "
        "object, confidence, source, tier) "
        "VALUES ('user', 'u1', 'agent-a', 'fact', 'likes', 'coffee', 0.3, 'gate', 'decay')"
    )
    memory_id = int(cur.lastrowid or 0)
    conn.commit()
    conn.close()

    await backend.archive_to_external(memory_id, "decay_bottom")

    conn = sqlite3.connect(db)
    rows = conn.execute(
        "SELECT original_id, archived_reason, archived_at FROM memory_archive "
        "WHERE original_id = ?",
        (memory_id,),
    ).fetchall()
    memories_left = conn.execute(
        "SELECT COUNT(*) FROM memories WHERE id = ?", (memory_id,)
    ).fetchone()[0]
    conn.close()

    assert memories_left == 0
    assert len(rows) == 1
    original_id, reason, archived_at = rows[0]
    assert original_id == memory_id
    assert reason == "decay_bottom"
    assert archived_at, "老库补列没有 DEFAULT ⇒ 归档必须显式写 archived_at"
    datetime.strptime(archived_at, "%Y-%m-%d %H:%M:%S")  # 可解析的本地时间
