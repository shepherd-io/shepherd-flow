"""#536 M1 · 归一化去重、gate 冲突仲裁、来源档位与 provenance 落库.

覆盖的四层：

1. ``norm()`` 只做 strip + casefold + 空白折叠，**只用于比较、不改写原文**；
2. 闸门写入前的归一化判重（大小写 / 空白变体判重、按 id 增证据、重置衰减钟、同批判重）；
3. 同 profile 冲突仲裁三分支（置信度差 / 来源档 / 平票）的 status · superseded_by ·
   contradiction_flag 精确断言；跨 profile 只报告不改别人的行；
4. ``SOURCE_RANK`` 全表 + 未登记来源 warning + 写手 source 全覆盖；``Resolution.apply``
   拒绝 ``superseded_by=0`` / ``loser_id=-1``。

Design: docs/design/memory-retrieval-governance.md §3.4.2；
docs/design/memory-write-channel.md §6
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import tempfile
from pathlib import Path

import pytest

from shepherd.learning.conflict_detector import ConflictResolver, Resolution
from shepherd.memory.gate import MemoryGate
from shepherd.memory_backend import ImprintBackend, MemoryRecord, norm

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "shepherd"


# ═══════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════

@pytest.fixture
def backend():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    db = ImprintBackend(path)
    yield db
    try:
        os.unlink(path)
        for suffix in ("-wal", "-shm"):
            if os.path.exists(path + suffix):
                os.unlink(path + suffix)
    except OSError:
        pass


def _user_record(
    *,
    predicate: str = "prefers_language",
    object: str = "Python",
    confidence: float = 0.9,
    source: str = "stated",
    agent_profile: str = "agent-a",
    user_id: str = "ou_a",
    category: str = "preference",
    status: str = "active",
    **kw,
) -> MemoryRecord:
    return MemoryRecord(
        scope="user",
        user_id=user_id,
        agent_profile=agent_profile,
        category=category,
        predicate=predicate,
        object=object,
        confidence=confidence,
        source=source,
        status=status,
        **kw,
    )


def _gate(backend, lines: str, *, min_confidence: float = 0.7) -> MemoryGate:
    """闸门 + 固定输出的 mock LLM（关掉规则前置筛，隔离被测层）。"""
    async def mock_llm(messages, system=None):
        return lines

    return MemoryGate(
        mock_llm, backend, min_confidence=min_confidence, prefilter_enabled=False,
    )


async def _extract(gate, *, profile_id="agent-a", user_id="ou_a"):
    return await gate.extract(
        session_id="s_dedup",
        messages=[
            {"role": "user", "content": "我偏好用某个语言"},
            {"role": "assistant", "content": "记住了"},
        ],
        profile_id=profile_id,
        user_id=user_id,
    )


def _rows(backend, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    with backend._connect() as conn:
        return conn.execute(sql, params).fetchall()


def _all_rows(backend, user_id: str = "ou_a") -> dict[int, sqlite3.Row]:
    rows = _rows(
        backend,
        "SELECT * FROM memories WHERE user_id = ? ORDER BY id ASC", (user_id,),
    )
    return {r["id"]: r for r in rows}


def _assert_superseded_refs_valid(backend) -> None:
    """禁止 superseded_by=0 / 悬空引用：非 NULL 的 superseded_by 必须指向**真实存在的行**。"""
    rows = _rows(
        backend,
        """SELECT m.id, m.superseded_by FROM memories m
            WHERE m.superseded_by IS NOT NULL""",
    )
    all_ids = {r["id"] for r in _rows(backend, "SELECT id FROM memories")}
    for r in rows:
        assert r["superseded_by"] != 0, "superseded_by=0 是坏数据（禁止）"
        assert r["superseded_by"] in all_ids, (
            f"superseded_by={r['superseded_by']} 悬空（row id={r['id']}）"
        )


# ═══════════════════════════════════════════════
# 1. norm() —— 保守三件，只用于比较
# ═══════════════════════════════════════════════

class TestNorm:

    def test_strip_casefold_and_whitespace_collapse(self):
        assert norm("  Prefers   Language \t") == "prefers language"
        assert norm("Python") == "python"
        assert norm("A\tB\n C") == "a b c"
        assert norm("") == ""
        assert norm(None) == ""

    def test_no_punctuation_or_synonym_normalisation(self):
        # 不做标点归一
        assert norm("likes Python!") != norm("likes Python")
        assert norm("a,b") != norm("a b")
        # 不做同义词 / 语义归一
        assert norm("likes python") != norm("loves python")
        assert norm("Python") != norm("Rust")


# ═══════════════════════════════════════════════
# 2. 闸门写入前的归一化判重
# ═══════════════════════════════════════════════

class TestGateNormalisedDedup:

    @pytest.mark.asyncio
    async def test_case_variant_is_duplicate_and_original_text_untouched(
        self, backend,
    ):
        """大小写变体判重；库里**原文不改写**，只增 evidence。"""
        await backend.store(_user_record(
            predicate="prefers_language", object="Python",
            decay_started_at="2020-01-01 00:00:00",
        ))
        before = _all_rows(backend)
        original = next(iter(before.values()))

        result = await _extract(_gate(
            backend, "PREFERS_LANGUAGE | python | preference | 0.9",
        ))

        assert (result.stored, result.duplicates, result.conflicts) == (0, 1, 0)
        after = _all_rows(backend)
        assert len(after) == 1, "变体判重 ⇒ 不新增行"
        row = after[original["id"]]
        assert row["predicate"] == "prefers_language", "落库原文不被改写"
        assert row["object"] == "Python", "落库原文不被改写"
        assert row["evidence_count"] == original["evidence_count"] + 1

    @pytest.mark.asyncio
    async def test_exact_update_photo_would_miss_so_by_id_entry_is_used(
        self, backend,
    ):
        """精确 UPDATE 对大小写变体打空（0 行）⇒ 判重命中必须走按 id 的入口。"""
        rid = await backend.store(_user_record(
            predicate="prefers_language", object="Python",
        ))
        # 精确匹配打空（原文是 Python，候选是 python）—— 这就是要按 id 的原因
        assert await backend.update_evidence(
            "prefers_language", "python", user_id="ou_a",
        ) == 0
        assert await backend.update_evidence_by_id(rid) == 1
        assert await backend.update_evidence_by_id(999999) == 0  # 不存在 ⇒ 0 行

        result = await _extract(_gate(
            backend, "prefers_language | python | preference | 0.9",
        ))
        assert result.duplicates == 1 and result.stored == 0
        assert _all_rows(backend)[rid]["evidence_count"] == 3

    @pytest.mark.asyncio
    async def test_whitespace_collapse_variant_is_duplicate(self, backend):
        await backend.store(_user_record(
            predicate="city", object="New York", category="fact",
        ))
        result = await _extract(_gate(
            backend, "city | new    york | fact | 0.9",
        ))
        assert (result.stored, result.duplicates) == (0, 1)
        rows = _all_rows(backend)
        assert len(rows) == 1
        assert next(iter(rows.values()))["object"] == "New York"

    @pytest.mark.asyncio
    async def test_duplicate_resets_decay_clock(self, backend):
        rid = await backend.store(_user_record(
            predicate="prefers_language", object="Python",
            decay_started_at="2020-01-01 00:00:00",
        ))
        result = await _extract(_gate(
            backend, "Prefers_Language | Python | preference | 0.9",
        ))
        assert result.duplicates == 1
        row = _all_rows(backend)[rid]
        assert row["decay_started_at"] != "2020-01-01 00:00:00", "衰减钟必须重置"
        assert row["decay_started_at"] > "2024-01-01 00:00:00"

    @pytest.mark.asyncio
    async def test_duplicate_within_same_batch(self, backend):
        """同一次抽取里出现大小写变体 ⇒ 第二条被判重（复用本批已落库的行）。"""
        result = await _extract(_gate(
            backend,
            "city | Berlin | fact | 0.9\n"
            "  CITY  |  berlin  | fact | 0.9\n",
        ))
        assert (result.stored, result.duplicates) == (1, 1)
        rows = _all_rows(backend)
        assert len(rows) == 1
        assert next(iter(rows.values()))["evidence_count"] == 2


# ═══════════════════════════════════════════════
# 3. 同 profile 冲突仲裁三分支
# ═══════════════════════════════════════════════

class TestGateConflictArbitration:

    @pytest.mark.asyncio
    async def test_new_wins_by_confidence_gap(self, backend):
        """置信度差 > 0.3 且新条更高 ⇒ 新条 active，旧条 archived + superseded_by。"""
        old_id = await backend.store(_user_record(
            predicate="prefers_language", object="Python",
            confidence=0.6, source="stated",
        ))
        result = await _extract(_gate(
            backend, "prefers_language | Rust | preference | 0.95",
        ))
        assert (result.stored, result.conflicts, result.superseded) == (1, 1, 1)
        assert result.duplicates == 0

        rows = _all_rows(backend)
        assert len(rows) == 2, "不物理删除：旧条仍在表里（archived）"
        new_id = next(i for i in rows if i != old_id)
        assert rows[new_id]["status"] == "active"
        assert rows[new_id]["object"] == "Rust"
        assert rows[new_id]["contradiction_flag"] == 0
        assert rows[old_id]["status"] == "archived"
        assert rows[old_id]["superseded_by"] == new_id
        _assert_superseded_refs_valid(backend)

    @pytest.mark.asyncio
    async def test_old_wins_by_confidence_gap(self, backend):
        """置信度差 > 0.3 且旧条更高 ⇒ 旧条 active，新条 archived + superseded_by。

        注：默认闸门 ``MIN_CONFIDENCE=0.7`` 时「新条 ≥ 0.7 且旧条高出 > 0.3」需要旧条 > 1.0
        —— 生产上到不了；这里把闸门阈值放到 0.5 才能造出「旧条靠置信度赢」的候选。
        """
        old_id = await backend.store(_user_record(
            predicate="prefers_language", object="Python",
            confidence=0.99, source="stated",
        ))
        result = await _extract(_gate(
            backend, "prefers_language | Rust | preference | 0.6",
            min_confidence=0.5,
        ))
        assert (result.stored, result.conflicts, result.superseded) == (1, 1, 1)

        rows = _all_rows(backend)
        new_id = next(i for i in rows if i != old_id)
        assert rows[old_id]["status"] == "active"
        assert rows[old_id]["superseded_by"] is None
        assert rows[new_id]["status"] == "archived"
        assert rows[new_id]["superseded_by"] == old_id
        assert rows[new_id]["contradiction_flag"] == 0, "置信度决出胜负 ⇒ 不是平票"
        _assert_superseded_refs_valid(backend)

    @pytest.mark.asyncio
    async def test_new_wins_by_source_rank(self, backend):
        """置信度打平 ⇒ 按 SOURCE_RANK：stated(3) 胜 deduced(1)。"""
        old_id = await backend.store(_user_record(
            predicate="prefers_language", object="Python",
            confidence=0.85, source="deduced",
        ))
        result = await _extract(_gate(
            backend, "prefers_language | Rust | preference | 0.8",
        ))
        assert (result.conflicts, result.superseded) == (1, 1)

        rows = _all_rows(backend)
        new_id = next(i for i in rows if i != old_id)
        assert rows[new_id]["status"] == "active"
        assert rows[new_id]["contradiction_flag"] == 0
        assert rows[old_id]["status"] == "archived"
        assert rows[old_id]["superseded_by"] == new_id
        _assert_superseded_refs_valid(backend)

    @pytest.mark.asyncio
    async def test_old_wins_by_source_rank_without_contradiction_flag(
        self, backend,
    ):
        """旧条来源档位更高 ⇒ 旧条胜（不是平票），新条不标矛盾。"""
        from shepherd.memory.gate import GateCandidate, GateResult

        old_id = await backend.store(_user_record(
            predicate="prefers_language", object="Python",
            confidence=0.85, source="stated",
        ))
        rows = await backend.list_active(scope="user", user_id="ou_a")
        result = GateResult(session_id="s_rank_old_win", candidates=[])
        outcome = await _gate(backend, "")._write_candidate(
            GateCandidate(
                predicate="prefers_language", object="Rust",
                category="preference", confidence=0.8, source="deduced",
            ),
            profile_id="agent-a",
            user_id="ou_a",
            rows=rows,
            result=result,
        )
        assert outcome == "superseded_by_old"
        assert (result.stored, result.conflicts, result.superseded) == (1, 1, 1)

        all_rows = _all_rows(backend)
        new_id = next(i for i in all_rows if i != old_id)
        assert all_rows[old_id]["status"] == "active"
        assert all_rows[old_id]["superseded_by"] is None
        assert all_rows[new_id]["status"] == "archived"
        assert all_rows[new_id]["superseded_by"] == old_id
        assert all_rows[new_id]["contradiction_flag"] == 0, "来源决出胜负 ⇒ 不是平票"
        _assert_superseded_refs_valid(backend)

    @pytest.mark.asyncio
    async def test_tie_keeps_old_and_flags_contradiction(self, backend):
        """平票（置信度差 ≤ 0.3 且来源档位相同）⇒ 保留旧条 + 新条 contradiction_flag=1。"""
        old_id = await backend.store(_user_record(
            predicate="prefers_language", object="Python",
            confidence=0.8, source="stated",
        ))
        result = await _extract(_gate(
            backend, "prefers_language | Rust | preference | 0.75",
        ))
        assert (result.stored, result.conflicts, result.superseded) == (1, 1, 1)

        rows = _all_rows(backend)
        new_id = next(i for i in rows if i != old_id)
        assert rows[old_id]["status"] == "active", "平票保留旧条"
        assert rows[old_id]["superseded_by"] is None
        assert rows[new_id]["status"] == "archived"
        assert rows[new_id]["superseded_by"] == old_id
        assert rows[new_id]["contradiction_flag"] == 1, "平票标志矛盾"
        _assert_superseded_refs_valid(backend)

    @pytest.mark.asyncio
    async def test_conflict_with_archived_old_row_is_not_arbitrated(self, backend):
        """已归档的旧条不参与仲裁 ⇒ 直接写入新条（active）。"""
        old_id = await backend.store(_user_record(
            predicate="prefers_language", object="Python", confidence=0.99,
        ))
        await backend.archive(old_id)
        result = await _extract(_gate(
            backend, "prefers_language | Rust | preference | 0.8",
        ))
        assert (result.stored, result.conflicts, result.superseded) == (1, 0, 0)
        rows = _all_rows(backend)
        assert rows[old_id]["status"] == "archived"
        active = [r for r in rows.values() if r["status"] == "active"]
        assert [r["object"] for r in active] == ["Rust"]

    @pytest.mark.asyncio
    async def test_cross_profile_divergence_reported_not_modified(
        self, backend, caplog,
    ):
        """跨 profile 分歧只报告：别人 profile 的行原样保留，本 profile 正常写入。"""
        other_id = await backend.store(_user_record(
            predicate="prefers_language", object="Python",
            confidence=0.9, agent_profile="agent-b",
        ))
        with caplog.at_level(logging.WARNING, logger="shepherd.memory.gate"):
            result = await _extract(
                _gate(backend, "prefers_language | Rust | preference | 0.9"),
                profile_id="agent-a",
            )

        assert result.stored == 1
        assert result.conflicts == 0, "跨 profile 不自动仲裁"
        assert result.superseded == 0
        assert result.cross_profile_conflicts == 1
        assert any("跨 profile 分歧" in rec.getMessage() for rec in caplog.records)

        rows = _all_rows(backend)
        assert rows[other_id]["status"] == "active", "不许归档别人的记忆"
        assert rows[other_id]["superseded_by"] is None
        assert rows[other_id]["contradiction_flag"] == 0
        assert rows[other_id]["object"] == "Python"
        active = [r for r in rows.values() if r["status"] == "active"]
        assert sorted(r["agent_profile"] for r in active) == ["agent-a", "agent-b"]
        _assert_superseded_refs_valid(backend)

    @pytest.mark.asyncio
    async def test_process_extraction_arbitrates_with_process_execution_source(
        self, backend,
    ):
        """extract_process 走的也是同一条仲裁路径（process_execution 有档位）。"""
        old_id = await backend.store(_user_record(
            predicate="deploy.s1.result", object="failed", category="lesson",
            confidence=0.9, source="process_execution",
        ))
        gate = MemoryGate(lambda *a, **k: None, backend, prefilter_enabled=False)
        result = await gate.extract_process(
            process_name="deploy",
            process_version="1",
            step_results={"s1": {"ok": True, "output": {"result": "ok"}}},
            profile_id="agent-a",
            user_id="ou_a",
        )
        # 新条（deploy.s1.result = ok，0.8）与旧条（failed，0.9）同档同源 ⇒ 平票 → 旧条胜
        rows = _all_rows(backend)
        new_id = next(
            i for i, r in rows.items()
            if i != old_id and r["predicate"] == "deploy.s1.result"
        )
        assert rows[old_id]["status"] == "active"
        assert rows[new_id]["status"] == "archived"
        assert rows[new_id]["superseded_by"] == old_id
        assert rows[new_id]["contradiction_flag"] == 1
        assert rows[new_id]["source"] == "process_execution"
        assert result.stored >= 1 and result.superseded >= 1
        _assert_superseded_refs_valid(backend)


# ═══════════════════════════════════════════════
# 4. SOURCE_RANK 全表 + 写手 source 覆盖
# ═══════════════════════════════════════════════

class TestSourceRank:

    def test_rank_table_completed(self):
        assert ConflictResolver.SOURCE_RANK == {
            "stated": 3,
            "agent": 3,
            "observed": 2,
            "inbound": 2,
            "deduced": 1,
            "process_execution": 1,
            "curator": 0,
        }

    def test_every_memory_gate_writer_source_has_a_rank(self):
        """闸门 / remember 这两个写手实际会写的 source 全部有档位（静态扫源码字面量）。"""
        pattern = re.compile(r'source(?::\s*str)?\s*=\s*"([a-z_]+)"')
        seen: set[tuple[str, str]] = set()
        for rel in (
            "memory/gate.py",          # GateCandidate 默认 stated + extract_process
            "tools/remember.py",       # Agent 自写长期记忆
        ):
            text = (SRC_ROOT / rel).read_text(encoding="utf-8")
            for match in pattern.finditer(text):
                seen.add((rel, match.group(1)))
        assert seen, "静态扫描必须真的扫到写手的 source 字面量"
        missing = [
            f"{rel}:{src}" for rel, src in sorted(seen)
            if src not in ConflictResolver.SOURCE_RANK
        ]
        assert missing == [], f"写手会写但 SOURCE_RANK 没登记的来源：{missing}"

    def test_unknown_source_warns_and_ranks_zero(self, caplog):
        resolver = ConflictResolver()
        with caplog.at_level(logging.WARNING, logger="shepherd.learning.conflict_detector"):
            assert resolver.source_rank("mystery_source") == 0
        assert any("未登记的 memory source" in rec.getMessage() for rec in caplog.records)

    def test_review_memory_tool_source_is_unranked_and_warns(self, caplog):
        """审查智能体的 ``memory`` 工具写 ``source='review_agent'`` —— 不在档位表里，
        走 warning + 0（与最低档并列），不静默当高可信；这是书面记录的有意取舍。"""
        assert "review_agent" not in ConflictResolver.SOURCE_RANK
        resolver = ConflictResolver()
        with caplog.at_level(logging.WARNING, logger="shepherd.learning.conflict_detector"):
            assert resolver.source_rank("review_agent") == 0
        assert caplog.records


# ═══════════════════════════════════════════════
# 5. Resolution.apply 的 id 护栏 + 后端查询面
# ═══════════════════════════════════════════════

class TestResolutionGuards:

    @pytest.mark.asyncio
    async def test_apply_rejects_unresolved_loser_id(self, backend):
        winner = _user_record(predicate="lang", object="Python", id=1)
        with pytest.raises(ValueError, match="loser_id"):
            await Resolution(
                action="replace", winner=winner, loser_id=-1, reason="x",
            ).apply(backend)

    @pytest.mark.asyncio
    async def test_apply_rejects_winner_without_id(self, backend):
        winner = _user_record(predicate="lang", object="Python")  # id is None
        with pytest.raises(ValueError, match="winner"):
            await Resolution(
                action="replace", winner=winner, loser_id=1, reason="x",
            ).apply(backend)

    @pytest.mark.asyncio
    async def test_apply_rejects_unknown_action(self, backend):
        winner = _user_record(predicate="lang", object="Python", id=1)
        with pytest.raises(ValueError, match="action"):
            await Resolution(
                action="flag_only", winner=winner, loser_id=1, reason="x",
            ).apply(backend)


class TestBackendQuerySurface:

    @pytest.mark.asyncio
    async def test_search_by_predicate_is_single_definition_with_profile_narrowing(
        self, backend,
    ):
        assert callable(ImprintBackend.search_by_predicate)
        a = await backend.store(_user_record(
            predicate="lang", object="Python", agent_profile="agent-a",
        ))
        b = await backend.store(_user_record(
            predicate="lang", object="Rust", agent_profile="agent-b",
        ))

        all_hits = await backend.search_by_predicate("lang", user_id="ou_a")
        assert {r.id for r in all_hits} == {a, b}

        narrowed = await backend.search_by_predicate(
            "lang", user_id="ou_a", agent_profile="agent-a",
        )
        assert [r.id for r in narrowed] == [a]

        limited = await backend.search_by_predicate("lang", user_id="ou_a", limit=1)
        assert len(limited) == 1

    @pytest.mark.asyncio
    async def test_list_active_filters_scope_user_profile_and_status(self, backend):
        keep = await backend.store(_user_record(predicate="p", object="o"))
        archived = await backend.store(_user_record(predicate="p2", object="o2"))
        await backend.archive(archived)
        other_user = await backend.store(_user_record(
            predicate="p3", object="o3", user_id="ou_other",
        ))
        other_profile = await backend.store(_user_record(
            predicate="p4", object="o4", agent_profile="agent-b",
        ))

        all_user_a = {r.id for r in await backend.list_active("user", user_id="ou_a")}
        assert all_user_a == {keep, other_profile}

        narrowed = {
            r.id for r in await backend.list_active(
                "user", user_id="ou_a", agent_profile="agent-a",
            )
        }
        assert narrowed == {keep}
        assert other_user not in all_user_a
