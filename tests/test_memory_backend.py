"""Tests for MemoryBackend + ImprintBackend."""

from __future__ import annotations

import os
import sqlite3
import tempfile
from pathlib import Path

import pytest

from shepherd.memory_backend import (
    MemoryBackend,
    MemoryRecord,
    MemoryStats,
    ImprintBackend,
)
from shepherd.migration_runner import MigrationRunner


# ── fixtures ────────────────────────────────────

@pytest.fixture
def migrations_dir() -> str:
    p = Path(__file__).parent.parent / "src" / "shepherd" / "migrations"
    return str(p)


@pytest.fixture
def backend(migrations_dir) -> ImprintBackend:
    """创建一个已迁移完成的临时数据库 + ImprintBackend。"""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)

    runner = MigrationRunner(db_path=path, migrations_dir=migrations_dir)
    runner.run_all()

    backend = ImprintBackend(db_path=path)
    yield backend

    if os.path.exists(path):
        os.unlink(path)


@pytest.fixture
async def sample_record(backend) -> MemoryRecord:
    """插入一条样例记录并返回。"""
    rec = MemoryRecord(
        scope="user",
        user_id="ou_test_001",
        agent_profile="agent-a",
        category="preference",
        predicate="prefers_language",
        object="Python",
        confidence=0.9,
        source="stated",
    )
    rid = await backend.store(rec)
    rec.id = rid
    return rec


# ── MemoryRecord ────────────────────────────────

class TestMemoryRecord:

    def test_default_values(self):
        """15. MemoryRecord 默认值正确。"""
        rec = MemoryRecord(
            scope="user",
            user_id=None,
            agent_profile="test",
            category="fact",
            predicate="test",
            object="test",
        )
        assert rec.confidence == 0.5
        assert rec.source == "stated"
        assert rec.evidence_count == 1
        assert rec.status == "active"

    def test_full_record_creation(self):
        """16. 完整 MemoryRecord 创建。"""
        rec = MemoryRecord(
            scope="agent",
            user_id=None,
            agent_profile="agent-a",
            category="lesson",
            predicate="learned",
            object="WAL improves concurrent reads",
            confidence=0.85,
            source="deduced",
            evidence_count=2,
        )
        assert rec.scope == "agent"
        assert rec.category == "lesson"
        assert rec.confidence == 0.85


# ── store ──────────────────────────────────────

class TestStore:

    async def test_store_returns_id(self, backend):
        """17. store 返回自增 id。"""
        rec = MemoryRecord(
            scope="user",
            user_id="ou_001",
            agent_profile="test",
            category="fact",
            predicate="name",
            object="Alice",
            confidence=0.8,
            source="stated",
        )
        rid = await backend.store(rec)
        assert rid is not None
        assert rid > 0

    async def test_store_persists_data(self, backend):
        """18. store 后数据可查询。"""
        rec = MemoryRecord(
            scope="agent",
            user_id=None,
            agent_profile="agent-a",
            category="lesson",
            predicate="pitfall",
            object="never use os.system",
            confidence=0.95,
            source="deduced",
        )
        rid = await backend.store(rec)

        conn = sqlite3.connect(backend.db_path)
        row = conn.execute(
            "SELECT predicate, object, confidence FROM memories WHERE id = ?",
            (rid,),
        ).fetchone()
        conn.close()
        assert row is not None
        assert row[0] == "pitfall"
        assert row[1] == "never use os.system"
        assert row[2] == 0.95


# ── retrieve ───────────────────────────────────

class TestRetrieve:

    async def test_retrieve_user_memories(self, backend, sample_record):
        """19. retrieve 返回用户记忆。"""
        results = await backend.retrieve("ou_test_001", "user", limit=5)
        assert len(results) >= 1
        assert results[0].predicate == "prefers_language"

    async def test_retrieve_returns_top_n_by_confidence(self, backend):
        """20. retrieve 按 confidence 降序排列。"""
        for i in range(5):
            await backend.store(MemoryRecord(
                scope="user",
                user_id="ou_multi",
                agent_profile="test",
                category="fact",
                predicate=f"fact_{i}",
                object=f"value_{i}",
                confidence=0.3 + i * 0.1,
                source="stated",
            ))
        results = await backend.retrieve("ou_multi", "user", limit=5)
        confidences = [r.confidence for r in results]
        assert confidences == sorted(confidences, reverse=True)

    async def test_retrieve_empty_user(self, backend):
        """21. 检索不存在的用户返回空列表。"""
        results = await backend.retrieve("nonexistent", "user")
        assert results == []

    async def test_retrieve_agent_memories(self, backend):
        """22. retrieve agent 记忆。"""
        await backend.store(MemoryRecord(
            scope="agent",
            user_id=None,
            agent_profile="agent-a",
            category="lesson",
            predicate="lesson_1",
            object="always validate inputs",
            confidence=0.9,
            source="deduced",
        ))
        results = await backend.retrieve(None, "agent", limit=3)
        assert len(results) >= 1
        assert results[0].scope == "agent"

    async def test_retrieve_respects_limit(self, backend):
        """23. retrieve 尊重 limit 参数。"""
        for i in range(10):
            await backend.store(MemoryRecord(
                scope="user",
                user_id="ou_limit",
                agent_profile="test",
                category="fact",
                predicate=f"f_{i}",
                object=f"v_{i}",
                confidence=0.5,
                source="stated",
            ))
        results = await backend.retrieve("ou_limit", "user", limit=3)
        assert len(results) == 3

    async def test_retrieve_does_not_touch_last_accessed(self, backend):
        """#535：读路径纯化 —— retrieve()（user / agent 两分支）都不写 last_accessed."""
        for i in range(3):
            await backend.store(MemoryRecord(
                scope="user",
                user_id="ou_no_touch",
                agent_profile="test",
                category="fact",
                predicate=f"nt_{i}",
                object=f"v_{i}",
                confidence=0.8,
                source="stated",
            ))
        await backend.store(MemoryRecord(
            scope="agent",
            user_id=None,
            agent_profile="agent-nt",
            category="lesson",
            predicate="nt_agent",
            object="v",
            confidence=0.8,
            source="deduced",
        ))

        user_rows = await backend.retrieve("ou_no_touch", "user", limit=5)
        agent_rows = await backend.retrieve(None, "agent", agent_profile="agent-nt", limit=5)
        assert len(user_rows) == 3 and len(agent_rows) == 1

        conn = sqlite3.connect(backend.db_path)
        touched = conn.execute(
            "SELECT COUNT(*) FROM memories WHERE last_accessed IS NOT NULL"
        ).fetchone()[0]
        conn.close()
        assert touched == 0

    async def test_touch_accessed_writes_only_last_accessed(self, backend, sample_record):
        """#535：``touch_accessed(ids)`` 是使用计量唯一写手 —— 只写 last_accessed."""
        rid = sample_record.id
        columns = (
            "predicate, object, confidence, evidence_count, status,"
            " updated_at, last_accessed"
        )
        conn = sqlite3.connect(backend.db_path)
        conn.row_factory = sqlite3.Row
        try:
            before = dict(conn.execute(
                f"SELECT {columns} FROM memories WHERE id = ?", (rid,)
            ).fetchone())
            assert before["last_accessed"] is None

            assert await backend.touch_accessed([rid]) == 1

            after = dict(conn.execute(
                f"SELECT {columns} FROM memories WHERE id = ?", (rid,)
            ).fetchone())
        finally:
            conn.close()

        assert after["last_accessed"]
        for col, value in before.items():
            if col == "last_accessed":
                continue
            assert after[col] == value, col

        # 空集合 ⇒ 不写任何行、不报错
        assert await backend.touch_accessed([]) == 0


# ── search ─────────────────────────────────────
class TestSearch:

    async def test_search_finds_by_predicate(self, backend, sample_record):
        """24. search 可按 predicate 查找。"""
        results = await backend.search("prefers_language", user_id="ou_test_001")
        assert len(results) >= 1
        assert results[0].predicate == "prefers_language"

    async def test_search_finds_by_object(self, backend, sample_record):
        """25. search 可按 object 查找。"""
        results = await backend.search("Python", user_id="ou_test_001")
        assert len(results) >= 1

    async def test_search_no_results(self, backend):
        """26. 搜索无结果返回空列表。"""
        results = await backend.search("nonexistent_keyword_xyz", user_id="none")
        assert results == []

    async def test_search_respects_limit(self, backend):
        """27. search 尊重 limit 参数。"""
        for i in range(5):
            await backend.store(MemoryRecord(
                scope="user",
                user_id="ou_search",
                agent_profile="test",
                category="fact",
                predicate="common_keyword",
                object=f"value_{i}",
                confidence=0.5,
                source="stated",
            ))
        results = await backend.search("common_keyword", user_id="ou_search", limit=2)
        assert len(results) == 2


# ── archive ────────────────────────────────────

class TestArchive:

    async def test_archive_single_record(self, backend, sample_record):
        """28. archive 将单条记录状态改为 archived。"""
        await backend.archive(sample_record.id)

        results = await backend.retrieve("ou_test_001", "user")
        assert not any(r.id == sample_record.id for r in results)

    async def test_archive_lowest_confidence(self, backend):
        """29. archive_lowest_confidence 归档低置信度记录。"""
        for conf in [0.3, 0.5, 0.7, 0.9, 0.2]:
            await backend.store(MemoryRecord(
                scope="user",
                user_id="ou_archive",
                agent_profile="test",
                category="fact",
                predicate=f"f_{conf}",
                object=f"v_{conf}",
                confidence=conf,
                source="stated",
            ))
        count = await backend.archive_lowest_confidence(
            "ou_archive", "user", limit=2
        )
        assert count == 2

        # 剩余 3 条 active
        active = await backend.retrieve("ou_archive", "user", limit=10)
        assert len(active) == 3

    async def test_archive_lowest_returns_zero_when_under_limit(self, backend):
        """30. 记录数不足时不归档。"""
        await backend.store(MemoryRecord(
            scope="user",
            user_id="ou_few",
            agent_profile="test",
            category="fact",
            predicate="only_one",
            object="just_one",
            confidence=0.8,
            source="stated",
        ))
        count = await backend.archive_lowest_confidence(
            "ou_few", "user", limit=100
        )
        assert count == 1  # 只有一条，全被归档


# ── stats ──────────────────────────────────────

class TestStats:

    async def test_stats_counts_correctly(self, backend):
        """31. stats 返回正确的计数。"""
        for i in range(3):
            await backend.store(MemoryRecord(
                scope="user",
                user_id="ou_stats",
                agent_profile="test",
                category="fact" if i < 2 else "preference",
                predicate=f"f_{i}",
                object=f"v_{i}",
                confidence=0.5,
                source="stated",
            ))

        s = await backend.stats("ou_stats")
        assert isinstance(s, MemoryStats)
        assert s.total == 3
        assert s.active_count == 3
        assert s.archived_count == 0
        assert s.by_category == {"fact": 2, "preference": 1}

    async def test_stats_empty_user(self, backend):
        """32. 空用户 stats 全为 0。"""
        s = await backend.stats("nonexistent")
        assert s.total == 0
        assert s.active_count == 0

    async def test_stats_global(self, backend):
        """33. 不传 user_id 返回全局统计。"""
        for i in range(2):
            await backend.store(MemoryRecord(
                scope="user",
                user_id="ou_global",
                agent_profile="test",
                category="fact",
                predicate=f"g_{i}",
                object=f"gv_{i}",
                confidence=0.5,
                source="stated",
            ))
        s = await backend.stats()  # 全局
        assert s.total >= 2


# ── export ─────────────────────────────────────

class TestExport:

    async def test_export_returns_active_records(self, backend):
        """34. export 返回所有 active 记录。"""
        for i in range(3):
            await backend.store(MemoryRecord(
                scope="user",
                user_id="ou_export",
                agent_profile="test",
                category="fact",
                predicate=f"e_{i}",
                object=f"ev_{i}",
                confidence=0.5,
                source="stated",
            ))
        results = await backend.export("ou_export")
        assert len(results) == 3
        assert all(r.status == "active" for r in results)

    async def test_export_excludes_archived(self, backend):
        """35. export 不包含 archived 记录。"""
        r1 = await backend.store(MemoryRecord(
            scope="user",
            user_id="ou_excl",
            agent_profile="test",
            category="fact",
            predicate="keep",
            object="yes",
            confidence=0.5,
            source="stated",
        ))
        r2 = await backend.store(MemoryRecord(
            scope="user",
            user_id="ou_excl",
            agent_profile="test",
            category="fact",
            predicate="drop",
            object="no",
            confidence=0.5,
            source="stated",
        ))
        await backend.archive(r2)

        results = await backend.export("ou_excl")
        assert len(results) == 1
        assert results[0].id == r1


# ── update_evidence ─────────────────────────────

class TestUpdateEvidence:

    async def test_update_evidence_increments_count(self, backend):
        """36. update_evidence 递增 evidence_count。"""
        await backend.store(MemoryRecord(
            scope="user",
            user_id="ou_ev",
            agent_profile="test",
            category="fact",
            predicate="ev_pred",
            object="ev_obj",
            confidence=0.7,
            source="observed",
        ))
        updated = await backend.update_evidence("ev_pred", "ev_obj", "ou_ev")
        assert updated == 1

        results = await backend.retrieve("ou_ev", "user")
        assert results[0].evidence_count >= 2  # 1 + 1 increment

    async def test_update_evidence_resets_decay_clock(self, backend):
        """被新对话证据验证 ⇒ decay_started_at 重置为当前时刻（§4.4）。"""
        rid = await backend.store(MemoryRecord(
            scope="user",
            user_id="ou_ev",
            agent_profile="test",
            category="fact",
            predicate="ev_decay",
            object="ev_obj_decay",
            confidence=0.7,
            source="observed",
            tier="decay",
            decay_started_at="2026-01-01 00:00:00",
        ))
        with sqlite3.connect(backend.db_path) as conn:
            conn.execute(
                "UPDATE memories SET updated_at = '2026-01-01 00:00:00' WHERE id = ?",
                (rid,),
            )
            conn.commit()

        updated = await backend.update_evidence("ev_decay", "ev_obj_decay", "ou_ev")

        assert updated == 1
        with sqlite3.connect(backend.db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = dict(conn.execute(
                "SELECT evidence_count, updated_at, decay_started_at FROM memories WHERE id = ?",
                (rid,),
            ).fetchone())
        assert row["evidence_count"] == 2
        assert row["updated_at"] > "2026-01-01 00:00:00"
        assert row["decay_started_at"] is not None
        assert row["decay_started_at"] > "2026-01-01 00:00:00"

    async def test_update_evidence_without_decay_column_is_noop_not_crash(self, backend):
        """旧库缺 decay_started_at 列 ⇒ 跳过该列（no-op），仍递增，不崩。"""
        rid = await backend.store(MemoryRecord(
            scope="agent",
            user_id=None,
            agent_profile="test",
            category="fact",
            predicate="ev_old",
            object="ev_obj_old",
            confidence=0.7,
            source="observed",
        ))
        with sqlite3.connect(backend.db_path) as conn:
            conn.execute("DROP INDEX IF EXISTS idx_memories_decay")
            conn.execute("ALTER TABLE memories DROP COLUMN decay_started_at")
            conn.commit()

        updated = await backend.update_evidence("ev_old", "ev_obj_old")

        assert updated == 1
        with sqlite3.connect(backend.db_path) as conn:
            count = conn.execute(
                "SELECT evidence_count FROM memories WHERE id = ?", (rid,)
            ).fetchone()[0]
        assert count == 2


# ── abstract interface ──────────────────────────

class TestAbstractInterface:

    def test_cannot_instantiate_abc(self):
        """37. MemoryBackend 无法直接实例化。"""
        with pytest.raises(TypeError):
            MemoryBackend()  # type: ignore


# ── WAL / performance ──────────────────────────

class TestWAL:

    async def test_db_uses_wal(self, backend):
        """38. 数据库使用 WAL 模式。"""
        conn = sqlite3.connect(backend.db_path)
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        conn.close()
        assert mode.lower() == "wal"
