"""0.9.0 M7 · memory expiration（#538-b）测试。

设计 · Design: docs/design/memory-retrieval-governance.md §3.5 / §7.13

覆盖（验收 §6 / 卡面测试清单）：

- **到期归档**：``status='active' AND expires_at IS NOT NULL AND expires_at <= now``
  → 移入 ``memory_archive``（``archived_reason='expired'``）、副本保留 ``original_id``；
  memories 里不再有该行；``archived_expired`` 计数可观测；
- **未到期不归档**、**``expires_at IS NULL`` 行不变**（旧行不追溯、不按 tier 推算）；
- **重复 sweep 幂等**（已 archived 行不再选中，归档副本不重复）；
- **archive 可检索 / active 不再命中**（``memory_search(source='archive')`` 找得到，
  ``source='active'`` 找不到）；
- **失败隔离**：单条归档失败只记 ``errors``，其余行照常归档；
- **lineage 占位**：归档不删 ``memory_links`` 边、``cascade_candidates`` 记到数；M7 自己
  不级联归档子行 —— M8 落地后级联就挂在同一条 ``archive_to_external('expired')`` 路径上，
  真跑 sweep 时 ``category='pattern'`` 子行会被级联归档（reason ``parent_expired``，
  见 ``TestLineagePlaceholder``）；
- **旧库兼容**：ledger-015 老库（未自愈 ⇒ 缺列缺表）响亮报错不静默；自愈后老行不动；
- **配置**：``memory.expiration.enabled``（默认 true，live，agent）；关掉 ⇒ 等价 0.8.3 行为；
  schema / 事实表 / 消费者扫描（非死键）；
- **接线**：``CuratorReport.archived_expired`` / ``expiration_errors``、失败不入
  ``report.errors``、scheduler ``_run_curator`` 透传计数。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml

from shepherd import config_loader
from shepherd.config_schema import CONFIG_SCHEMA
from shepherd.cron.scheduler import CronScheduler
from shepherd.memory.curator import CuratorReport, MemoryCurator
from shepherd.memory.expiration import (
    EXPIRED_REASON,
    ExpirationResult,
    fetch_expired,
    mark_lineage,
    sweep_expired,
)
from shepherd.memory_backend import ImprintBackend, MemoryRecord
from shepherd.migration_runner import MEMORY_SCHEMA_MAX, MigrationRunner
from shepherd.tools import memory_search as MS

REPO = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = REPO / "src" / "shepherd" / "migrations"
FMT = "%Y-%m-%d %H:%M:%S"
PROFILE = "agent-a"
NOW = datetime(2026, 1, 1, 12, 0, 0)  # noqa: DTZ001 — 与库内时间列同款本地 naive


def _ts(delta_seconds: int, *, base: datetime = NOW) -> str:
    return (base + timedelta(seconds=delta_seconds)).strftime(FMT)


def _real_ts(delta_seconds: int) -> str:
    """相对**真实**当前时间的 ``expires_at``（``run_weekly`` / scheduler 不注入 now）。"""
    return (datetime.now() + timedelta(seconds=delta_seconds)).strftime(FMT)  # noqa: DTZ005


def _write_shared(home: Path, payload: dict) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "shared.yaml").write_text(yaml.safe_dump(payload), encoding="utf-8")


@pytest.fixture
def home(tmp_path, monkeypatch):
    """隔离的 SHEPHERD_HOME（shared.yaml 从零开始）。"""
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("SHEPHERD_HOME", str(h))
    return h


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "memory.db")


@pytest.fixture
def backend(db_path):
    return ImprintBackend(db_path=db_path)


@pytest.fixture
def curator(backend, db_path):
    return MemoryCurator(backend, db_path=db_path)


def _rows(db_path: str, sql: str, params: tuple = ()) -> list[dict]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


async def _seed(
    backend: ImprintBackend,
    *,
    predicate: str = "deploy_step",
    obj: str = "prod",
    expires_at: str | None = None,
    profile: str = PROFILE,
    scope: str = "agent",
    user_id: str | None = None,
    category: str = "lesson",
    tier: str = "long_term",
) -> int:
    """写一条记忆（``expires_at`` 原样落库 —— 走写入层校验的是 M2 的 remember）。"""
    rec = MemoryRecord(
        scope=scope,
        user_id=user_id if scope == "user" else None,
        agent_profile=profile,
        category=category,
        predicate=predicate,
        object=obj,
        confidence=0.9,
        source="agent",
        tier=tier,
        expires_at=expires_at,
    )
    return int(await backend.store(rec))


def _ids(db_path: str, sql: str, params: tuple = ()) -> list[int]:
    return [int(r["id"]) for r in _rows(db_path, sql, params)]


def _archives(db_path: str) -> list[dict]:
    return _rows(
        db_path,
        "SELECT original_id, archived_reason, agent_profile, predicate, archived_at"
        " FROM memory_archive ORDER BY original_id",
    )


# ═══════════════════════════════════════════════
# ① 到期 / 未到期 / NULL / 已归档
# ═══════════════════════════════════════════════


class TestSweepCore:

    async def test_expired_row_is_archived_with_reason(self, backend, db_path):
        rid = await _seed(backend, expires_at=_ts(-60))

        result = await sweep_expired(db_path, backend=backend, now=NOW)

        assert isinstance(result, ExpirationResult)
        assert result.archived_expired == 1
        assert result.errors == []
        # 行已移出 memories（不再参与 active 检索 / prefetch）
        assert _ids(db_path, "SELECT id FROM memories") == []
        # 归档副本可检索，reason='expired'，original_id 指回原行
        archives = _archives(db_path)
        assert [(a["original_id"], a["archived_reason"]) for a in archives] == [
            (rid, EXPIRED_REASON),
        ]
        assert archives[0]["archived_at"]

    async def test_not_yet_expired_row_stays_active(self, backend, db_path):
        rid = await _seed(backend, expires_at=_ts(3600))

        result = await sweep_expired(db_path, backend=backend, now=NOW)

        assert result.archived_expired == 0
        assert _ids(db_path, "SELECT id FROM memories WHERE status = 'active'") == [rid]
        assert _archives(db_path) == []

    async def test_null_expires_at_row_is_untouched(self, backend, db_path):
        rid = await _seed(backend, expires_at=None, predicate="old_fact")

        result = await sweep_expired(db_path, backend=backend, now=NOW)

        assert result.archived_expired == 0
        row = _rows(db_path, "SELECT * FROM memories WHERE id = ?", (rid,))[0]
        assert row["status"] == "active"
        assert row["expires_at"] is None
        assert row["predicate"] == "old_fact"
        assert _archives(db_path) == []

    async def test_boundary_expires_at_equal_to_now_is_expired(self, backend, db_path):
        """判据是 ``expires_at <= now``（恰好等于 now 也算到期）。"""
        await _seed(backend, expires_at=_ts(0))

        result = await sweep_expired(db_path, backend=backend, now=NOW)

        assert result.archived_expired == 1

    async def test_already_archived_row_is_not_selected(self, backend, db_path):
        rid = await _seed(backend, expires_at=_ts(-60))
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "UPDATE memories SET status = 'archived' WHERE id = ?", (rid,),
            )
            conn.commit()
        finally:
            conn.close()

        result = await sweep_expired(db_path, backend=backend, now=NOW)

        assert result.archived_expired == 0
        assert _archives(db_path) == []
        assert _ids(db_path, "SELECT id FROM memories") == [rid]

    async def test_repeated_sweep_is_idempotent(self, backend, db_path):
        await _seed(backend, expires_at=_ts(-120), predicate="a")
        await _seed(backend, expires_at=_ts(-60), predicate="b")

        first = await sweep_expired(db_path, backend=backend, now=NOW)
        second = await sweep_expired(db_path, backend=backend, now=NOW)

        assert (first.archived_expired, second.archived_expired) == (2, 0)
        assert len(_archives(db_path)) == 2  # 归档副本不重复堆叠
        assert second.errors == []

    async def test_sweep_does_not_touch_rows_without_tier_based_expiry(self, backend, db_path):
        """不按 tier 自动推算过期：老短期行（无 expires_at）不被扫走。"""
        short_id = await _seed(
            backend, expires_at=None, predicate="short_one", tier="short_term",
        )
        decay_id = await _seed(
            backend, expires_at=None, predicate="decay_one", tier="decay",
        )

        result = await sweep_expired(db_path, backend=backend, now=NOW)

        assert result.archived_expired == 0
        assert _ids(db_path, "SELECT id FROM memories ORDER BY id") == [short_id, decay_id]


# ═══════════════════════════════════════════════
# ② archive 可检索 / active 不再命中
# ═══════════════════════════════════════════════


class TestSearchVisibility:

    async def test_expired_row_moves_from_active_to_archive_search(self, backend, db_path):
        await _seed(backend, predicate="deploy_window", obj="freeze after 18:00",
                    expires_at=_ts(-60))

        parsed_active, err = MS.parse_search_args("deploy_window", scope="own")
        assert err is None and parsed_active is not None
        before_count, _ = MS.fetch_search_hits(db_path, PROFILE, parsed_active)
        assert before_count == 1

        await sweep_expired(db_path, backend=backend, now=NOW)

        # active 检索不再命中
        after_count, after_rows = MS.fetch_search_hits(db_path, PROFILE, parsed_active)
        assert (after_count, after_rows) == (0, [])

        # archive 检索找得到，且带 reason=expired / original_id
        parsed_archive, err = MS.parse_search_args(
            "deploy_window", scope="own", source="archive",
        )
        assert err is None and parsed_archive is not None
        arch_count, arch_rows = MS.fetch_search_hits(db_path, PROFILE, parsed_archive)
        assert arch_count == 1
        assert arch_rows[0]["archived_reason"] == EXPIRED_REASON
        assert arch_rows[0]["original_id"] is not None


# ═══════════════════════════════════════════════
# ③ 失败隔离
# ═══════════════════════════════════════════════


class _ExplodingBackend(ImprintBackend):
    """在指定的 record_id 上归档抛错，其余照常（验单条失败不阻塞）。"""

    def __init__(self, db_path: str, fail_ids: set[int]):
        super().__init__(db_path=db_path)
        self.fail_ids = set(fail_ids)

    async def archive_to_external(self, record_id: int, reason: str) -> None:
        if int(record_id) in self.fail_ids:
            raise sqlite3.OperationalError("forced failure")
        await super().archive_to_external(record_id, reason)


class TestFailureIsolation:

    async def test_one_row_failure_does_not_block_the_rest(self, db_path):
        healthy = ImprintBackend(db_path=db_path)
        first = await _seed(healthy, expires_at=_ts(-180), predicate="p1")
        second = await _seed(healthy, expires_at=_ts(-120), predicate="p2")
        third = await _seed(healthy, expires_at=_ts(-60), predicate="p3")
        flaky = _ExplodingBackend(db_path, fail_ids={second})

        result = await sweep_expired(db_path, backend=flaky, now=NOW)

        assert result.archived_expired == 2
        assert len(result.errors) == 1
        assert f"id={second}" in result.errors[0]
        assert "forced failure" in result.errors[0]
        # 成功的两条走完归档，失败的留在 memories 里（下次 sweep 再试）
        assert sorted(a["original_id"] for a in _archives(db_path)) == [first, third]
        assert _ids(db_path, "SELECT id FROM memories") == [second]

    async def test_failed_row_can_be_retried_on_next_sweep(self, db_path):
        healthy = ImprintBackend(db_path=db_path)
        rid = await _seed(healthy, expires_at=_ts(-60))
        flaky = _ExplodingBackend(db_path, fail_ids={rid})

        first = await sweep_expired(db_path, backend=flaky, now=NOW)
        again = await sweep_expired(db_path, backend=healthy, now=NOW)

        assert (first.archived_expired, len(first.errors)) == (0, 1)
        assert (again.archived_expired, again.errors) == (1, [])
        assert _ids(db_path, "SELECT id FROM memories") == []


# ═══════════════════════════════════════════════
# ④ lineage 占位（归档不删边 · 子行不由 M7 级联）
# ═══════════════════════════════════════════════


def _insert_link(db_path: str, child_id: int, parent_id: int, relation: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT OR IGNORE INTO memory_links (child_id, parent_id, relation)"
            " VALUES (?, ?, ?)",
            (child_id, parent_id, relation),
        )
        conn.commit()
    finally:
        conn.close()


def _links(db_path: str) -> list[dict]:
    return _rows(
        db_path,
        "SELECT child_id, parent_id, relation FROM memory_links"
        " ORDER BY child_id, parent_id, relation",
    )


class TestLineagePlaceholder:

    async def test_edges_survive_and_pattern_child_cascades_after_m8(self, backend, db_path):
        """父行过期：边保留；M8 合入后同一条归档路径触发级联 ⇒ pattern 子行随父归档。

        ⚠️ 契约变更（0.9.0 M7 + M8 合并后）：M7 单卡时本用例断言「pattern 子行仍 active」
        —— M7 自己不级联（判定条件与原因名归 M8）。M8 的级联恰好挂在同一条
        ``archive_to_external(reason='expired')`` 路径上，因此合并后 sweep 会让 pattern 子行
        被级联归档（``archived_reason='parent_expired'``）；边原样保留、不物理删除
        （归档副本仍在 ``memory_archive``）。
        """
        parent = await _seed(backend, expires_at=_ts(-60), predicate="obs.one")
        pattern = await _seed(
            backend, expires_at=None, predicate="pattern.obs", obj="归纳", category="pattern",
            tier="long_term",
        )
        _insert_link(db_path, pattern, parent, "derived_from")

        result = await sweep_expired(db_path, backend=backend, now=NOW)

        assert result.archived_expired == 1
        assert result.cascade_candidates == 1
        # 边仍在（归档不删边）
        assert _links(db_path) == [
            {"child_id": pattern, "parent_id": parent, "relation": "derived_from"},
        ]
        # M8 级联：父行 expired ⇒ pattern 子行也被归档（归档副本，不物理删）
        assert _rows(
            db_path, "SELECT * FROM memories WHERE id IN (?, ?)", (parent, pattern),
        ) == []
        archives = {r["original_id"]: r for r in _archives(db_path)}
        assert archives[parent]["archived_reason"] == EXPIRED_REASON
        assert archives[pattern]["archived_reason"] == "parent_expired"

    async def test_supersedes_edge_is_kept_and_counted(self, backend, db_path):
        old = await _seed(backend, expires_at=_ts(-60), predicate="p.old")
        new = await _seed(backend, expires_at=None, predicate="p.new")
        _insert_link(db_path, new, old, "supersedes")

        result = await sweep_expired(db_path, backend=backend, now=NOW)

        assert result.cascade_candidates == 1
        assert _links(db_path) == [
            {"child_id": new, "parent_id": old, "relation": "supersedes"},
        ]

    async def test_archived_child_is_not_counted_as_candidate(self, backend, db_path):
        parent = await _seed(backend, expires_at=_ts(-60), predicate="obs.two")
        child = await _seed(backend, expires_at=None, predicate="pattern.two",
                            category="pattern")
        _insert_link(db_path, child, parent, "derived_from")
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("UPDATE memories SET status = 'archived' WHERE id = ?", (child,))
            conn.commit()
        finally:
            conn.close()

        result = await sweep_expired(db_path, backend=backend, now=NOW)

        assert (result.archived_expired, result.cascade_candidates) == (1, 0)
        assert _links(db_path) == [
            {"child_id": child, "parent_id": parent, "relation": "derived_from"},
        ]

    async def test_mark_lineage_returns_active_children_and_is_idempotent(self, backend, db_path):
        parent = await _seed(backend, expires_at=None, predicate="obs.three")
        child = await _seed(backend, expires_at=None, predicate="pattern.three",
                            category="pattern")
        _insert_link(db_path, child, parent, "derived_from")

        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            assert mark_lineage(conn, parent) == [child]
            assert mark_lineage(conn, parent) == [child]
        finally:
            conn.close()
        assert _links(db_path) == [
            {"child_id": child, "parent_id": parent, "relation": "derived_from"},
        ]


# ═══════════════════════════════════════════════
# ④-bis 0.9.3 快修 · sweep 消费 LineageCascadeResult
# ═══════════════════════════════════════════════


class _ChildArchiveFailingBackend(ImprintBackend):
    """级联子行归档（``reason='parent_expired'``）在指定 id 上失败，父行与其余照常。"""

    def __init__(self, db_path: str, fail_ids: set[int]):
        super().__init__(db_path=db_path)
        self.fail_ids = set(fail_ids)

    async def archive_to_external(self, record_id: int, reason: str):
        if reason == "parent_expired" and int(record_id) in self.fail_ids:
            raise sqlite3.OperationalError("child archive forced failure")
        return await super().archive_to_external(record_id, reason)


class TestCascadeResultConsumption:
    """``sweep_expired`` 不再丢弃 ``archive_to_external`` 返回的级联结果。"""

    async def test_cascade_archived_counts_cascaded_pattern_children(self, backend, db_path):
        parent = await _seed(backend, expires_at=_ts(-60), predicate="obs.one")
        pattern = await _seed(
            backend, expires_at=None, predicate="pattern.obs", obj="归纳",
            category="pattern", tier="long_term",
        )
        lesson = await _seed(
            backend, expires_at=None, predicate="lesson.obs", obj="用户经验",
            category="lesson", tier="long_term",
        )
        _insert_link(db_path, pattern, parent, "derived_from")
        _insert_link(db_path, lesson, parent, "derived_from")

        result = await sweep_expired(db_path, backend=backend, now=NOW)

        assert (result.archived_expired, result.cascade_candidates) == (1, 2)
        assert result.cascade_archived == 1, "级联归档的 pattern 子行数要进结果"
        assert result.errors == []
        reasons = {a["original_id"]: a["archived_reason"] for a in _archives(db_path)}
        assert reasons == {parent: EXPIRED_REASON, pattern: "parent_expired"}
        # 用户经验（非 pattern）不级联，仍在 memories
        assert _ids(db_path, "SELECT id FROM memories WHERE status = 'active'") == [lesson]

    async def test_child_archive_failure_is_merged_with_parent_prefix(self, db_path):
        healthy = ImprintBackend(db_path=db_path)
        parent = await _seed(healthy, expires_at=_ts(-60), predicate="obs.bad")
        bad = await _seed(
            healthy, expires_at=None, predicate="pattern.bad", obj="归纳1",
            category="pattern", tier="long_term",
        )
        good = await _seed(
            healthy, expires_at=None, predicate="pattern.good", obj="归纳2",
            category="pattern", tier="long_term",
        )
        _insert_link(db_path, bad, parent, "derived_from")
        _insert_link(db_path, good, parent, "derived_from")
        backend = _ChildArchiveFailingBackend(db_path, fail_ids={bad})

        result = await sweep_expired(db_path, backend=backend, now=NOW)

        assert result.archived_expired == 1
        assert result.cascade_archived == 1, "失败的子行不计数，成功的照计"
        assert len(result.errors) == 1
        assert f"parent id={parent}" in result.errors[0], "必须带父 id 前缀（归因）"
        assert f"id={bad}" in result.errors[0], "子行错误原文保留（哪条子行）"
        assert "child archive forced failure" in result.errors[0]
        assert _ids(db_path, "SELECT id FROM memories WHERE status = 'active'") == [bad]

    async def test_cascade_exception_is_merged_with_parent_prefix(
        self, backend, db_path, monkeypatch,
    ):
        parent = await _seed(backend, expires_at=_ts(-60), predicate="obs.boom")
        pattern = await _seed(
            backend, expires_at=None, predicate="pattern.boom", obj="归纳",
            category="pattern", tier="long_term",
        )
        _insert_link(db_path, pattern, parent, "derived_from")

        async def boom(*a, **kw):
            raise RuntimeError("cascade exploded")

        monkeypatch.setattr("shepherd.memory.lineage.cascade_from_parent", boom)
        result = await sweep_expired(db_path, backend=backend, now=NOW)

        assert result.archived_expired == 1
        assert result.cascade_archived == 0
        assert len(result.errors) == 1
        assert result.errors[0].startswith(f"parent id={parent}: ")
        assert "cascade exploded" in result.errors[0]
        # 级联失败不阻塞主归档：父行已归档，子行原样 active
        assert [a["original_id"] for a in _archives(db_path)] == [parent]
        assert _ids(db_path, "SELECT id FROM memories WHERE status = 'active'") == [pattern]

    async def test_multi_parent_sweep_aggregates_cascade_counts(self, backend, db_path):
        p1 = await _seed(backend, expires_at=_ts(-120), predicate="obs.p1")
        p2 = await _seed(backend, expires_at=_ts(-60), predicate="obs.p2")
        c1 = await _seed(
            backend, expires_at=None, predicate="pattern.p1", obj="归纳1",
            category="pattern", tier="long_term",
        )
        c2 = await _seed(
            backend, expires_at=None, predicate="pattern.p2", obj="归纳2",
            category="pattern", tier="long_term",
        )
        _insert_link(db_path, c1, p1, "derived_from")
        _insert_link(db_path, c2, p2, "derived_from")

        result = await sweep_expired(db_path, backend=backend, now=NOW)

        assert (result.archived_expired, result.cascade_candidates) == (2, 2)
        assert result.cascade_archived == 2, "多条过期父行的级联计数要汇总"
        assert result.errors == []
        reasons = {a["original_id"]: a["archived_reason"] for a in _archives(db_path)}
        assert reasons == {
            p1: EXPIRED_REASON, p2: EXPIRED_REASON,
            c1: "parent_expired", c2: "parent_expired",
        }


# ═══════════════════════════════════════════════
# ⑤ 旧库兼容 / 缺列缺表
# ═══════════════════════════════════════════════


def _make_ledger015_db(db_path: str) -> None:
    """账本停在载体基线 015 的老库（未自愈：没有 expires_at / memory_links）。"""
    MigrationRunner(db_path, str(MIGRATIONS_DIR)).run_all(max_version=MEMORY_SCHEMA_MAX)
    conn = sqlite3.connect(db_path)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
        assert "expires_at" not in cols
    finally:
        conn.close()


class TestLegacyDb:

    async def test_ledger015_without_self_heal_raises_loudly(self, db_path):
        _make_ledger015_db(db_path)
        backend = ImprintBackend.__new__(ImprintBackend)  # 不构造 ⇒ 不触发自愈
        with pytest.raises(RuntimeError, match="expires_at"):
            await sweep_expired(db_path, backend=backend, now=NOW)

    async def test_ledger015_after_self_heal_keeps_old_rows(self, db_path):
        _make_ledger015_db(db_path)
        conn = sqlite3.connect(db_path)
        try:
            cur = conn.execute(
                "INSERT INTO memories (scope, user_id, agent_profile, category, predicate,"
                " object, source) VALUES ('agent', NULL, ?, 'fact', 'legacy_row', 'v1',"
                " 'stated')",
                (PROFILE,),
            )
            legacy_id = int(cur.lastrowid or 0)
            conn.commit()
        finally:
            conn.close()

        backend = ImprintBackend(db_path=db_path)  # 自愈：补列 / 补表 / 建 FTS
        result = await sweep_expired(db_path, backend=backend, now=NOW)

        assert result.archived_expired == 0
        row = _rows(db_path, "SELECT * FROM memories WHERE id = ?", (legacy_id,))[0]
        assert row["status"] == "active"
        assert row["expires_at"] is None
        assert _archives(db_path) == []

    async def test_missing_memory_db_raises(self, tmp_path):
        backend = ImprintBackend(db_path=str(tmp_path / "missing.db"))
        with pytest.raises(RuntimeError, match="memory.db 不存在"):
            await sweep_expired(str(tmp_path / "nope.db"), backend=backend, now=NOW)
        assert not (tmp_path / "nope.db").exists()  # 不因误用而建出空库

    async def test_fetch_expired_orders_by_expires_at_then_id(self, backend, db_path):
        late = await _seed(backend, expires_at=_ts(-10), predicate="late")
        early_a = await _seed(backend, expires_at=_ts(-300), predicate="early_a")
        early_b = await _seed(backend, expires_at=_ts(-300), predicate="early_b")
        future = await _seed(backend, expires_at=_ts(600), predicate="future")

        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            picked = [int(r["id"]) for r in fetch_expired(conn, _ts(0))]
        finally:
            conn.close()

        assert picked == [early_a, early_b, late]
        assert future not in picked


# ═══════════════════════════════════════════════
# ⑥  curator 接线 / 配置
# ═══════════════════════════════════════════════


class TestCuratorWiring:

    async def test_weekly_run_archives_expired_and_counts(self, home, backend, db_path,
                                                          curator):
        expired = await _seed(backend, expires_at=_real_ts(-60))
        alive = await _seed(backend, expires_at=_real_ts(3600), predicate="alive")

        report = await curator.run_weekly()

        assert report.archived_expired == 1
        assert report.expiration_errors == []
        assert report.errors == []
        assert _ids(db_path, "SELECT id FROM memories") == [alive]
        assert [a["original_id"] for a in _archives(db_path)] == [expired]

    async def test_weekly_run_is_noop_when_no_expired_rows(self, home, backend,
                                                           db_path, curator):
        """默认开启也不会动没有 expires_at 的老行（0.8.3 行为逐字不变）。"""
        old = await _seed(backend, expires_at=None)

        report = await curator.run_weekly()

        assert (report.archived_expired, report.expiration_errors) == (0, [])
        assert _ids(db_path, "SELECT id FROM memories") == [old]

    async def test_disabled_flag_skips_sweep(self, home, backend, db_path, curator):
        _write_shared(home, {"memory": {"expiration": {"enabled": False}}})
        rid = await _seed(backend, expires_at=_real_ts(-60))

        report = await curator.run_weekly()

        assert report.archived_expired == 0
        assert report.expiration_errors == []
        assert _ids(db_path, "SELECT id FROM memories") == [rid]
        assert _archives(db_path) == []

    async def test_stage_failure_is_isolated_from_other_steps(self, home, backend, db_path,
                                                              monkeypatch):
        """过期阶段整体失败（缺表）只 warning 进 expiration_errors，其余步骤照常。"""
        rid = await _seed(backend, expires_at=None)
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("DROP TABLE memory_links")
            conn.commit()
        finally:
            conn.close()

        report = await MemoryCurator(backend, db_path=db_path).run_weekly()

        assert report.archived_expired == 0
        assert any("memory_links" in e for e in report.expiration_errors)
        assert report.errors == []  # 不进 report.errors
        assert _ids(db_path, "SELECT id FROM memories") == [rid]

    async def test_report_defaults_are_zero(self):
        r = CuratorReport()
        assert r.archived_expired == 0
        assert r.expiration_errors == []

    async def test_scheduler_output_carries_expired_count(self, home, backend, db_path,
                                                          monkeypatch):
        await _seed(backend, expires_at=_real_ts(-60))
        monkeypatch.setenv("SHEPHERD_DB_PATH", backend.db_path)

        result = await CronScheduler()._run_curator({})

        assert result["status"] == "ok"
        assert result["archived_expired"] == 1
        assert result["expiration_errors"] == []
        assert _archives(db_path)


class TestConfig:

    def test_default_config_declares_expiration_enabled_true(self):
        memory = config_loader.DEFAULT_CONFIG["memory"]
        assert memory["expiration"] == {"enabled": True}

    def test_schema_declares_live_agent_bool_key(self):
        spec = CONFIG_SCHEMA["memory.expiration.enabled"]
        assert spec.types == ("bool",)
        assert spec.reload == "live"
        assert spec.writable_by == "agent"

    def test_key_is_not_dead(self):
        from shepherd.config_consumers import scan_consumers

        scan = scan_consumers(REPO)
        assert scan.refs_for("memory.expiration.enabled"), "配置键没有消费者 ⇒ 死键"

    def test_feature_flag_reads_profile_override(self, home):
        assert config_loader.load_feature_flag("memory.expiration.enabled") is True
        _write_shared(home, {"memory": {"expiration": {"enabled": False}}})
        assert config_loader.load_feature_flag("memory.expiration.enabled") is False
