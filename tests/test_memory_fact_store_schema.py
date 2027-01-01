"""0.9.0 M1 · memory 载体：事实检索 FTS5 + Fact Store 基础结构（schema / 自愈 / 触发器）。

设计：``docs/design/memory-retrieval-governance.md`` §2.5.1（FTS5 与载体迁移）、§3.5
      （记忆生命周期共用契约）；``docs/design/session-and-memory.md`` §4.9。
迁移：``077_memory_fact_store.sql``（``carrier-db: memory`` / ``requires-table: memories``）。

本文件钉住：

① 迁移 077：载体 / 表级依赖声明；在 temp 库上建出 ``memories`` 三列 + 六张旁表 +
   索引 + ``memories_fts`` 与三只同步触发器；**缺 ``memories`` 表 ⇒ 整文件跳过**、
   **跑在别的载体（flow.db）上 ⇒ 载体错配跳过**。
② 两条初始化路径同构：**fresh**（只构造 backend，不手跑 runner）与 **ledger-015**
   （账本停在载体基线 015 的老库）都得到同一套新列 / 表 / 触发器。
③ 二次初始化幂等（结构指纹逐条不变；行不重复、账本不变）。
④ ``memories_fts`` 触发器 insert / update / delete：改过的 predicate / object /
   keywords 不留陈旧索引项；``integrity-check`` 通过。
⑤ 旧字段读：老库存量行照旧可读、新列取默认值；``store()`` 旧调用（不传新列）照常落库。
⑥ 迁移 SQL 与 ``memory_backend.MEMORY_FACT_STORE_DDL`` **逐句一致**（两处同改）。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from shepherd.memory_backend import (
    MEMORY_FACT_STORE_COLUMNS,
    MEMORY_FACT_STORE_DDL,
    MEMORY_FTS_REBUILD_SQL,
    ImprintBackend,
    MemoryRecord,
)
from shepherd.migration_runner import (
    MEMORY_SCHEMA_MAX,
    Migration,
    MigrationRunner,
    _split_statements,
    _strip_sql_comments,
)

REPO = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = REPO / "src" / "shepherd" / "migrations"
MIGRATION_077 = MIGRATIONS_DIR / "077_memory_fact_store.sql"

#: 迁移 077 新建的表（承载对象；FTS5 影子表是索引实现细节，不在此列）。
NEW_TABLES = (
    "memory_entities",
    "memory_entity_aliases",
    "memory_entity_links",
    "memory_links",
    "memory_feedback",
    "memory_keyword_candidates",
)
NEW_COLUMNS = ("keywords", "trust_score", "expires_at")
NEW_TRIGGERS = ("memories_ai", "memories_ad", "memories_au")


# ── helpers ─────────────────────────────────────────────────────────────


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _tables(db_path: str) -> set[str]:
    conn = _connect(db_path)
    try:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        conn.close()


def _columns(db_path: str, table: str) -> list[str]:
    conn = _connect(db_path)
    try:
        return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
    finally:
        conn.close()


def _triggers(db_path: str) -> set[str]:
    conn = _connect(db_path)
    try:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
    finally:
        conn.close()


def _trigger_sql(db_path: str, name: str) -> str:
    """``sqlite_master`` 里该触发器的**实际**定义（SQLite 落盘会去掉 ``IF NOT EXISTS``）。"""
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = ?", (name,),
        ).fetchone()
    finally:
        conn.close()
    return row[0] if row else ""


def _update_changes(db_path: str, sql: str, params: tuple = ()) -> int:
    """跑一条 UPDATE 的 ``total_changes`` 增量。

    触发器体内的写入也计入 ``total_changes`` ⇒ 「触发器有没有真跑」一眼可见：
    只改 ``memories`` 一行 = 1；``memories_au`` 真跑了（写 FTS5 虚表及其影子表）会明显
    大于 1（本机实测 9 —— 具体数字随 FTS5 内部写入形状变，判据只用 ``== 1`` / ``> 1``）。
    """
    conn = _connect(db_path)
    try:
        before = conn.total_changes
        conn.execute(sql, params)
        conn.commit()
        return conn.total_changes - before
    finally:
        conn.close()


def _fingerprint(db_path: str) -> list[tuple[str, str, str]]:
    """库结构指纹（类型 / 名字 / DDL，含索引与触发器）—— 用来断言「0 变更」。"""
    conn = _connect(db_path)
    try:
        return [
            (r[0], r[1], r[2] or "")
            for r in conn.execute(
                "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
            )
        ]
    finally:
        conn.close()


def _match(db_path: str, term: str) -> list[int]:
    conn = _connect(db_path)
    try:
        return [
            r[0]
            for r in conn.execute(
                "SELECT rowid FROM memories_fts WHERE memories_fts MATCH ? ORDER BY rowid",
                (term,),
            )
        ]
    finally:
        conn.close()


def _fts_integrity_ok(db_path: str) -> None:
    """FTS5 外部内容表的索引一致性检查（不一致会直接抛 OperationalError）。"""
    conn = _connect(db_path)
    try:
        conn.execute("INSERT INTO memories_fts(memories_fts) VALUES ('integrity-check')")
    finally:
        conn.close()


def _insert_memory(
    db_path: str,
    *,
    predicate: str = "prefers_tea",
    object_: str = "oolong",
    agent_profile: str = "agent-a",
    category: str = "fact",
    keywords: str | None = None,
) -> int:
    """插一行 ``memories``；``keywords=None`` ⇒ 不写该列（ledger-015 老库还没有这一列）。"""
    conn = _connect(db_path)
    try:
        if keywords is None:
            cur = conn.execute(
                "INSERT INTO memories (scope, user_id, agent_profile, category, predicate, object, "
                "source) VALUES ('agent', NULL, ?, ?, ?, ?, 'stated')",
                (agent_profile, category, predicate, object_),
            )
        else:
            cur = conn.execute(
                "INSERT INTO memories (scope, user_id, agent_profile, category, predicate, object, "
                "source, keywords) VALUES ('agent', NULL, ?, ?, ?, ?, 'stated', ?)",
                (agent_profile, category, predicate, object_, keywords),
            )
        conn.commit()
        return int(cur.lastrowid or 0)
    finally:
        conn.close()


def _make_ledger015_db(db_path: str) -> None:
    """造一个「账本停在载体基线 015」的老库（生产 memory.db 的真实形态）。"""
    MigrationRunner(db_path, str(MIGRATIONS_DIR)).run_all(max_version=MEMORY_SCHEMA_MAX)
    assert _columns(db_path, "memories"), "基线建库失败：memories 应当已存在"
    assert "keywords" not in _columns(db_path, "memories")


def _migration_077():
    """直接按路径造出迁移 077 的 ``Migration`` 对象（不开库、不落临时文件）。"""
    return Migration(
        version=77,
        name="memory_fact_store",
        path=str(MIGRATION_077),
        description="Memory fact store schema",
    )


# ── ① 迁移 077 声明与作用域 ────────────────────────────────────────────


class TestMigration077:

    def test_declares_memory_carrier_and_requires_memories(self):
        mig = _migration_077()
        assert MigrationRunner._declared_carrier(mig) == "memory"
        assert "memories" in MigrationRunner._declared_required_tables(mig)

    def test_applies_on_ledger015_db(self, tmp_path):
        """temp 库（非已知载体名 ⇒ 不拦）+ 已跑完 001..015 ⇒ 077 建出全部新对象。"""
        db = str(tmp_path / "memory.db")
        _make_ledger015_db(db)
        old_id = _insert_memory(db, predicate="prefers_tea", object_="oolong")

        runner = MigrationRunner(db, str(MIGRATIONS_DIR))
        mig = _migration_077()
        runner.apply(mig)

        cols = _columns(db, "memories")
        for column in NEW_COLUMNS:
            assert column in cols, column
        tables = _tables(db)
        for table in NEW_TABLES:
            assert table in tables, table
        assert "memories_fts" in tables
        assert set(NEW_TRIGGERS) <= _triggers(db)
        # 账本记上 077；存量行仍在，且被 'rebuild' 进了 FTS 索引
        assert 77 in runner.get_applied_versions()
        assert _match(db, "oolong") == [old_id]
        _fts_integrity_ok(db)

    def test_skips_when_memories_table_is_absent(self, tmp_path):
        """缺 ``memories`` 表（别的载体 / 空库）⇒ 整文件跳过 + 仍记账本，一条 DDL 不落。"""
        db = str(tmp_path / "memory.db")
        runner = MigrationRunner(db, str(MIGRATIONS_DIR))
        runner.ensure_schema_version_table()
        mig = _migration_077()
        before = _fingerprint(db)

        runner.apply(mig)

        assert _fingerprint(db) == before, "跳过的文件不得留下任何 DDL"
        assert 77 in runner.get_applied_versions()

    def test_skips_on_other_carrier(self, tmp_path):
        """跑在 flow.db（别的载体）上 ⇒ 载体错配整文件跳过，不建 memory 表。"""
        db = str(tmp_path / "flow.db")
        runner = MigrationRunner(db, str(MIGRATIONS_DIR))
        runner.ensure_schema_version_table()
        mig = _migration_077()
        before = _fingerprint(db)

        runner.apply(mig)

        assert _fingerprint(db) == before
        assert "memory_entities" not in _tables(db)
        assert 77 in runner.get_applied_versions()


# ── ② fresh 路径 ───────────────────────────────────────────────────────


class TestFreshInstall:

    def test_backend_construction_alone_builds_the_fact_store_schema(self, tmp_path):
        """fresh：只构造 backend（不手跑 runner）⇒ 新列 / 新表 / 触发器齐。"""
        db = str(tmp_path / "memory.db")
        ImprintBackend(db_path=db)

        cols = _columns(db, "memories")
        for column in NEW_COLUMNS:
            assert column in cols, column
        tables = _tables(db)
        for table in NEW_TABLES:
            assert table in tables, table
        assert "memories_fts" in tables
        assert set(NEW_TRIGGERS) <= _triggers(db)

    def test_fresh_init_is_idempotent(self, tmp_path):
        db = str(tmp_path / "memory.db")
        ImprintBackend(db_path=db)
        before = _fingerprint(db)

        ImprintBackend(db_path=db)

        assert _fingerprint(db) == before
        # 载体基线未变：运行期不记 016+（包括 077）
        conn = _connect(db)
        try:
            versions = [r[0] for r in conn.execute("SELECT version FROM schema_version")]
        finally:
            conn.close()
        assert versions == list(range(1, MEMORY_SCHEMA_MAX + 1))

    def test_new_columns_default_on_fresh_table(self, tmp_path):
        """新列默认值：keywords '' / trust_score 0.5 / expires_at NULL（存量语义）。"""
        db = str(tmp_path / "memory.db")
        ImprintBackend(db_path=db)
        _insert_memory(db)

        conn = _connect(db)
        try:
            row = conn.execute("SELECT keywords, trust_score, expires_at FROM memories").fetchone()
        finally:
            conn.close()
        assert row["keywords"] == ""
        assert row["trust_score"] == pytest.approx(0.5)
        assert row["expires_at"] is None


# ── ③ ledger-015 路径（生产 memory.db 的形态）───────────────────────────


class TestLedger015SelfHeal:

    def test_ledger015_gains_columns_tables_and_triggers(self, tmp_path):
        db = str(tmp_path / "memory.db")
        _make_ledger015_db(db)
        mem_id = _insert_memory(db, predicate="likes_coffee", object_="latte")

        ImprintBackend(db_path=db)  # 自愈

        cols = _columns(db, "memories")
        for column in NEW_COLUMNS:
            assert column in cols, column
        tables = _tables(db)
        for table in NEW_TABLES:
            assert table in tables, table
        assert "memories_fts" in tables
        assert set(NEW_TRIGGERS) <= _triggers(db)
        # ledger-015 老库（原本没有触发器）自愈出来的 au 已是限定列的新定义
        assert "AFTER UPDATE OF " in " ".join(_trigger_sql(db, "memories_au").split())
        # 存量行原样保留（不补列改写、不重启行），新列取默认值
        conn = _connect(db)
        try:
            row = conn.execute(
                "SELECT id, predicate, object, keywords, trust_score, expires_at FROM memories"
            ).fetchone()
            max_version = conn.execute("SELECT max(version) FROM schema_version").fetchone()[0]
        finally:
            conn.close()
        assert row["id"] == mem_id and row["predicate"] == "likes_coffee"
        assert row["object"] == "latte"
        assert row["keywords"] == ""
        assert row["trust_score"] == pytest.approx(0.5)
        assert row["expires_at"] is None
        assert max_version == MEMORY_SCHEMA_MAX, "运行期不回跑 016+，账本不动"

    def test_ledger015_existing_rows_are_indexed(self, tmp_path):
        """老库已有存量行 ⇒ 新建的 FTS 索引必须重建一遍（否则永远搜不到旧记忆）。"""
        db = str(tmp_path / "memory.db")
        _make_ledger015_db(db)
        tea = _insert_memory(db, predicate="prefers_tea", object_="oolong")
        coffee = _insert_memory(db, predicate="likes_coffee", object_="latte")

        ImprintBackend(db_path=db)

        assert _match(db, "oolong") == [tea]
        assert _match(db, "prefers_tea") == [tea]
        assert _match(db, "latte") == [coffee]
        _fts_integrity_ok(db)

    def test_ledger015_self_heal_is_idempotent(self, tmp_path):
        db = str(tmp_path / "memory.db")
        _make_ledger015_db(db)
        _insert_memory(db, predicate="prefers_tea", object_="oolong")
        ImprintBackend(db_path=db)
        before = _fingerprint(db)

        ImprintBackend(db_path=db)

        assert _fingerprint(db) == before
        conn = _connect(db)
        try:
            assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 1
        finally:
            conn.close()
        assert _match(db, "oolong") == [1]
        _fts_integrity_ok(db)


# ── ④ memories_fts 触发器（insert / update / delete）───────────────────


class TestMemoriesFtsTriggers:

    @pytest.fixture
    def db(self, tmp_path) -> str:
        db_path = str(tmp_path / "memory.db")
        ImprintBackend(db_path=db_path)
        return db_path

    def test_insert_is_searchable(self, db):
        mem_id = _insert_memory(
            db, predicate="works_on_game", object_="pixel art", keywords="像素画 美术"
        )
        assert _match(db, "pixel") == [mem_id]
        assert _match(db, "works_on_game") == [mem_id]
        assert _match(db, "像素画") == [mem_id]        # keywords 列进索引
        assert _match(db, "美术") == [mem_id]

    def test_update_replaces_the_index_entry(self, db):
        """UPDATE 改过的列必须**先删旧值再插新值**：旧词不再命中、新词能命中。"""
        mem_id = _insert_memory(db, predicate="prefers_tea", object_="oolong", keywords="茶 饮品")
        assert _match(db, "oolong") == [mem_id]

        conn = _connect(db)
        try:
            conn.execute(
                "UPDATE memories SET object = ?, keywords = ? WHERE id = ?",
                ("matcha", "抹茶", mem_id),
            )
            conn.commit()
        finally:
            conn.close()

        assert _match(db, "matcha") == [mem_id]
        assert _match(db, "抹茶") == [mem_id]
        assert _match(db, "oolong") == []            # 旧值不留陈旧索引项
        assert _match(db, "饮品") == []
        _fts_integrity_ok(db)

    def test_update_without_touching_indexed_columns_keeps_the_entry(self, db):
        """只改非索引列（如 last_accessed）⇒ 条目仍在、仍可命中。"""
        mem_id = _insert_memory(db, predicate="prefers_tea", object_="oolong")
        conn = _connect(db)
        try:
            conn.execute("UPDATE memories SET last_accessed = '2026-12-31 10:00:00' WHERE id = ?",
                         (mem_id,))
            conn.commit()
        finally:
            conn.close()

        assert _match(db, "oolong") == [mem_id]
        _fts_integrity_ok(db)

    def test_delete_removes_the_index_entry(self, db):
        mem_id = _insert_memory(db, predicate="prefers_tea", object_="oolong")
        keep = _insert_memory(db, predicate="likes_coffee", object_="latte")

        conn = _connect(db)
        try:
            conn.execute("DELETE FROM memories WHERE id = ?", (mem_id,))
            conn.commit()
        finally:
            conn.close()

        assert _match(db, "oolong") == []
        assert _match(db, "latte") == [keep]
        _fts_integrity_ok(db)


# ── ④-bis memories_au 只随可索引列变化重建（0.9.3 快修）────────────────


class TestMemoriesAuTriggerScoping:
    """``memories_au`` 限定列：非索引列 UPDATE（``last_accessed`` 等）不再重建 FTS。

    0.9.0 的 ``memories_au AFTER UPDATE ON memories`` 对**任意列**都 delete+insert 一次
    FTS —— ``memory_search`` / prefetch 的 ``touch_accessed``、``apply_decay``、
    ``record_feedback`` 都要 UPDATE 整行 ⇒ 写放大 + 拿写锁。
    """

    @pytest.fixture
    def db(self, tmp_path) -> str:
        db_path = str(tmp_path / "memory.db")
        ImprintBackend(db_path=db_path)
        return db_path

    def test_trigger_is_scoped_to_exactly_the_fts_columns(self, db):
        sql = " ".join(_trigger_sql(db, "memories_au").split())
        assert "AFTER UPDATE OF " in sql, "au 必须限定列，而不是任意列 UPDATE"
        scoped = sql.split("AFTER UPDATE OF ", 1)[1].split(" ON memories", 1)[0]
        scoped_cols = {c.strip() for c in scoped.split(",")}
        conn = _connect(db)
        try:
            fts_cols = {r[1] for r in conn.execute("PRAGMA table_info(memories_fts)")}
        finally:
            conn.close()
        assert scoped_cols == fts_cols, "按 FTS 列为准，一列都不能漏"

    @pytest.mark.parametrize(
        ("column", "value"),
        [
            ("last_accessed", "'2026-12-31 10:00:00'"),
            ("trust_score", "0.9"),
            ("confidence", "0.8"),
            ("updated_at", "'2026-12-31 10:00:00'"),
        ],
    )
    def test_non_indexed_column_update_does_not_fire_the_fts_trigger(self, db, column, value):
        mem_id = _insert_memory(db, predicate="prefers_tea", object_="oolong")

        delta = _update_changes(
            db, f"UPDATE memories SET {column} = {value} WHERE id = ?", (mem_id,),
        )

        assert delta == 1, "非索引列 UPDATE 不得触发 memories_au（否则就是 delete+insert FTS）"
        assert _match(db, "oolong") == [mem_id]
        _fts_integrity_ok(db)

    @pytest.mark.parametrize(
        ("column", "old", "new"),
        [
            ("predicate", "predold", "prednew"),
            ("object", "objold", "objnew"),
            ("keywords", "kwold", "kwnew"),
            ("category", "catold", "catnew"),
            ("agent_profile", "profone", "proftwo"),
        ],
    )
    def test_indexed_column_update_still_rebuilds_the_fts_entry(self, db, column, old, new):
        mem_id = _insert_memory(
            db, predicate="predold", object_="objold", keywords="kwold",
            category="catold", agent_profile="profone",
        )
        assert _match(db, old) == [mem_id]

        delta = _update_changes(
            db, f"UPDATE memories SET {column} = ? WHERE id = ?", (new, mem_id),
        )

        assert delta > 1, "索引列 UPDATE 仍要触发 memories_au（FTS 被 delete+insert）"
        assert _match(db, new) == [mem_id]
        assert _match(db, old) == [], "旧值不留陈旧索引项"
        _fts_integrity_ok(db)

    def test_legacy_trigger_definition_is_replaced_when_the_db_is_opened(self, tmp_path):
        """老库（0.9.0 的 ``memories_au AFTER UPDATE``）打开后必须已被替换成新定义。"""
        db = str(tmp_path / "memory.db")
        ImprintBackend(db_path=db)
        conn = _connect(db)
        try:  # 模拟老库：把 memories_au 换回不限列的旧定义
            conn.execute("DROP TRIGGER memories_au")
            conn.execute(
                "CREATE TRIGGER memories_au AFTER UPDATE ON memories BEGIN"
                " INSERT INTO memories_fts(memories_fts, rowid, predicate, object, keywords,"
                " category, agent_profile) VALUES ('delete', old.id, old.predicate,"
                " old.object, old.keywords, old.category, old.agent_profile);"
                " INSERT INTO memories_fts(rowid, predicate, object, keywords, category,"
                " agent_profile) VALUES (new.id, new.predicate, new.object, new.keywords,"
                " new.category, new.agent_profile);"
                " END"
            )
            conn.commit()
        finally:
            conn.close()
        mem_id = _insert_memory(db, predicate="prefers_tea", object_="oolong")
        # 旧定义确实生效（反证）：非索引列 UPDATE 也写 FTS ⇒ 增量 > 1（只改 memories 才是 1）
        assert _update_changes(
            db, "UPDATE memories SET last_accessed = ? WHERE id = ?",
            ("2026-12-31 10:00:00", mem_id),
        ) > 1

        ImprintBackend(db_path=db)  # 重新打开 ⇒ 自愈校准触发器定义（drop + recreate）

        sql = " ".join(_trigger_sql(db, "memories_au").split())
        assert "AFTER UPDATE OF " in sql, "sqlite_master 里必须已是新定义"
        assert "AFTER UPDATE ON memories" not in sql
        assert _update_changes(
            db, "UPDATE memories SET last_accessed = ? WHERE id = ?",
            ("2026-12-31 11:00:00", mem_id),
        ) == 1
        assert _match(db, "oolong") == [mem_id]
        _fts_integrity_ok(db)
        # 已对齐后再次打开 ⇒ 结构指纹不变（幂等，不发多余 DDL）
        before = _fingerprint(db)
        ImprintBackend(db_path=db)
        assert _fingerprint(db) == before


# ── ⑤ 旧字段读 / 旧调用兼容 ────────────────────────────────────────────


class TestOldColumnsStillReadable:

    @pytest.mark.asyncio
    async def test_store_without_new_columns_still_works(self, tmp_path):
        """旧调用形态（``store()`` 不传新列）照常落库，新列取默认值。"""
        db = str(tmp_path / "memory.db")
        backend = ImprintBackend(db_path=db)

        mem_id = await backend.store(
            MemoryRecord(
                scope="agent",
                user_id=None,
                agent_profile="agent-a",
                category="fact",
                predicate="prefers_tea",
                object="oolong",
                source="stated",
            )
        )
        assert mem_id

        conn = _connect(db)
        try:
            row = conn.execute(
                "SELECT predicate, object, keywords, trust_score, expires_at FROM memories "
                "WHERE id = ?",
                (mem_id,),
            ).fetchone()
        finally:
            conn.close()
        assert row["predicate"] == "prefers_tea" and row["object"] == "oolong"
        assert row["keywords"] == "" and row["trust_score"] == pytest.approx(0.5)
        assert row["expires_at"] is None
        assert _match(db, "oolong") == [mem_id]

    @pytest.mark.asyncio
    async def test_ledger015_rows_are_readable_through_the_old_read_path(self, tmp_path):
        """老库存量行（迁移前写入）经旧读路径照旧可读，新列不参与旧语义。"""
        db = str(tmp_path / "memory.db")
        _make_ledger015_db(db)
        old_id = _insert_memory(db, predicate="prefers_tea", object_="oolong")

        backend = ImprintBackend(db_path=db)  # 自愈新列 / 新表

        rows = await backend.retrieve(None, "agent", agent_profile="agent-a", limit=5)
        assert [r.id for r in rows] == [old_id]
        assert rows[0].predicate == "prefers_tea" and rows[0].object == "oolong"
        assert rows[0].confidence == pytest.approx(0.5)
        assert rows[0].source == "stated"
        # 新列存在但不改旧字段
        conn = _connect(db)
        try:
            row = conn.execute(
                "SELECT keywords, trust_score, expires_at FROM memories WHERE id = ?", (old_id,)
            ).fetchone()
        finally:
            conn.close()
        assert row["keywords"] == "" and row["trust_score"] == pytest.approx(0.5)
        assert row["expires_at"] is None


# ── ⑥ 迁移 SQL 与自愈 DDL 逐句一致（两处同改）──────────────────────────


def _normalized(statement: str) -> str:
    return " ".join(statement.split())


def _migration_statements() -> list[str]:
    out: list[str] = []
    for raw in _split_statements(MIGRATION_077.read_text(encoding="utf-8")):
        clean = _strip_sql_comments(raw)
        if clean:
            out.append(_normalized(clean))
    return out


def _self_heal_statements() -> list[str]:
    out = [
        _normalized(f"ALTER TABLE memories ADD COLUMN {ddl}")
        for _column, ddl in MEMORY_FACT_STORE_COLUMNS
    ]
    out += [_normalized(statement) for statement in MEMORY_FACT_STORE_DDL]
    out.append(_normalized(MEMORY_FTS_REBUILD_SQL))
    return out


def test_migration_sql_matches_self_heal_constants():
    """迁移 077 的语句清单 == 自愈常量（列 / 旁表 / 索引 / 触发器 / 重建），逐句逐字。"""
    assert _migration_statements() == _self_heal_statements()
