"""0.9.0 M2 · 事实关键词双通道 + remember 扩展 · 契约测试。

设计依据：docs/design/memory-retrieval-governance.md §二·补 / §7.8、
docs/design/memory-write-channel.md §3.1 / §3.3、
docs/design/memory-lifecycle（#538）§一（``expires_at``）。

必测项（对应 0.9.0 M2 卡片）：

1. 旧 4 段输出解析不回归；第 5 段 keywords 解析（中英文逗号、去重、上限 6、坏词丢弃）
2. 刻印双通道：首次只进观察层（``seen_count=1``、``promoted=0``、不进 FTS）；
   重复命中 → ``seen_count=2`` 转正进 ``memories.keywords`` 且只转正一次
3. ``seen_count`` 与 ``evidence_count`` 各自准确（互不串台）
4. 显式 keywords 立即生效（``source='explicit'`` / ``promoted=1``）、可删除、可再补；
   上限 ``memory.keywords.max`` 生效（超限进 rejected，不静默丢）；
   **显式删除是 sticky 的**：``source='explicit'`` 的行只由 ``confirm_explicit_keywords``
   改写 ``promoted`` / ``memories.keywords``，刻印自动转正对它们不生效
5. 非法 keywords / entities / expires_at 直接拒绝且不落库
6. 替换旧条写 ``supersedes`` 边；``forget`` 语义不变
7. ``MemoryRecord`` / ``ImprintBackend.store`` 新列默认值兼容旧调用
8. 配置键 ``memory.keywords.auto_promote_after`` / ``memory.keywords.max`` 生效
9. ``memory_links`` 防环 / 幂等；实体按 profile 隔离
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from shepherd.config_loader import DEFAULT_CONFIG
from shepherd.config_schema import CONFIG_SCHEMA
from shepherd.memory.gate import (
    GATE_KEYWORDS_MAX,
    GATE_SYSTEM_PROMPT,
    MemoryGate,
    parse_keywords_segment,
)
from shepherd.memory_backend import (
    KEYWORD_MAX_CHARS,
    ImprintBackend,
    MemoryRecord,
    keyword_policy_defaults,
    normalize_expires_at,
    validate_entities,
    validate_keywords,
)
from shepherd.paths import get_memory_db_path
from shepherd.tools.remember import create_remember_tool

AGENT_A = "agent-a"
AGENT_B = "agent-b"
USER = "ou_user_1"
PREDICATE = "deploy_style"
CONTENT = "用 Helm 发布到集群"


# ── fixtures ────────────────────────────────────


@pytest.fixture(autouse=True)
def _isolated_config(tmp_path, monkeypatch):
    """把配置根钉到临时目录 ⇒ ``load_config_value`` 只见 DEFAULT_CONFIG（不读真实例）。"""
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "shepherd-home"))


@pytest.fixture
def memory_db(tmp_path, monkeypatch) -> str:
    path = str(tmp_path / "memory.db")
    monkeypatch.setenv("SHEPHERD_DB_PATH", path)
    return path


@pytest.fixture
def backend(memory_db) -> ImprintBackend:
    return ImprintBackend(db_path=get_memory_db_path())


def _connect(db: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    return conn


def _fts_hits(db: str, term: str) -> list[int]:
    conn = _connect(db)
    try:
        rows = conn.execute(
            "SELECT rowid FROM memories_fts WHERE memories_fts MATCH ?", (term,),
        ).fetchall()
    finally:
        conn.close()
    return [int(r["rowid"]) for r in rows]


def _handler(backend, agent_profile: str = AGENT_A):
    return create_remember_tool(lambda: backend, agent_profile)["handler"]


MESSAGES = [
    {"role": "user", "content": "我的服务都跑在 k8s 上，发布走 helm"},
    {"role": "assistant", "content": "知道了，k8s + helm。"},
]


def _gate(backend, llm_outputs: list[str], **kwargs) -> MemoryGate:
    outputs = list(llm_outputs)

    async def _llm(messages, system=None):  # noqa: ARG001 - 契约签名
        return outputs.pop(0) if outputs else ""

    return MemoryGate(_llm, backend, prefilter_enabled=False, **kwargs)


async def _extract(gate: MemoryGate, session_id: str = "s1"):
    return await gate.extract(
        session_id=session_id,
        messages=MESSAGES,
        profile_id=AGENT_A,
        user_id=USER,
    )


# ═══════════════════════════════════════════════
# 1. 解析：旧 4 段不回归 + 第 5 段 keywords
# ═══════════════════════════════════════════════


class TestKeywordSegmentParsing:
    def test_legacy_four_segment_line_still_parses(self):
        """旧 4 段输出逐字不回归：keywords 为空列表、不算格式不合法。"""
        candidates, dropped = MemoryGate._parse_response_with_drops(
            "prefers_language | Python | preference | 0.9"
        )
        assert dropped == 0
        assert len(candidates) == 1
        c = candidates[0]
        assert (c.predicate, c.object, c.category) == (
            "prefers_language", "Python", "preference",
        )
        assert c.confidence == pytest.approx(0.9)
        assert c.keywords == []

    def test_fifth_segment_is_parsed(self):
        candidates, dropped = MemoryGate._parse_response_with_drops(
            "deploy_style | 用 Helm 发布到集群 | fact | 0.9 | kube,rollout"
        )
        assert dropped == 0
        assert candidates[0].keywords == ["kube", "rollout"]

    def test_fifth_segment_fullwidth_comma_and_dedupe(self):
        terms = parse_keywords_segment("部署，Kube, kube ，上线")
        assert terms == ["部署", "Kube", "上线"], "按 norm 去重（大小写不敏感）且保留首次形态"

    def test_fifth_segment_drops_invalid_terms_and_caps(self):
        long_term = "x" * (KEYWORD_MAX_CHARS + 1)
        terms = parse_keywords_segment(
            f"a b, {long_term}, , ok, t1, t2, t3, t4, t5, t6, t7"
        )
        # 含空白的短语 / 超长词 / 空项都丢；最多 6 个（GATE_KEYWORDS_MAX）
        assert "a b" not in terms and long_term not in terms
        assert terms == ["ok", "t1", "t2", "t3", "t4", "t5"]
        assert len(terms) == GATE_KEYWORDS_MAX

    def test_empty_fifth_segment_yields_no_keywords(self):
        candidates, dropped = MemoryGate._parse_response_with_drops(
            "deploy_style | 用 Helm 发布 | fact | 0.9 | "
        )
        assert dropped == 0
        assert candidates[0].keywords == []

    def test_prompt_carries_optional_fifth_segment(self):
        assert "keywords" in GATE_SYSTEM_PROMPT
        assert "predicate | object | category | confidence | keywords" in GATE_SYSTEM_PROMPT
        # 旧契约（置信度阈值单一真源）不被改写
        assert "低于 0.7 的不要输出" in GATE_SYSTEM_PROMPT


# ═══════════════════════════════════════════════
# 2. 刻印双通道：候选 → observed → promoted
# ═══════════════════════════════════════════════


class TestImprintKeywordCandidates:
    @pytest.mark.asyncio
    async def test_first_sighting_stays_in_observation_layer(self, backend, memory_db):
        gate = _gate(
            backend,
            ["deploy_style | 用 Helm 发布到集群 | fact | 0.9 | kube,rollout"],
        )
        result = await _extract(gate)
        assert result.stored == 1
        assert result.keyword_candidates == 2
        assert result.keywords_promoted == 0

        rows = await backend.list_active("user", user_id=USER)
        mid = rows[0].id
        # 观察层：两个词 seen_count=1 / promoted=0
        cands = await backend.list_keyword_candidates(mid)
        assert {c["term"] for c in cands} == {"kube", "rollout"}
        assert all(c["seen_count"] == 1 and c["promoted"] is False for c in cands)
        assert all(c["source"] == "imprint" for c in cands)
        # 未转正不进 memories.keywords、不进 FTS
        assert rows[0].keywords == ""
        assert _fts_hits(memory_db, "kube") == []

    @pytest.mark.asyncio
    async def test_second_sighting_promotes_exactly_once(self, backend, memory_db):
        line = "deploy_style | 用 Helm 发布到集群 | fact | 0.9 | kube,rollout"
        gate = _gate(backend, [line, line, line])

        first = await _extract(gate)
        assert first.stored == 1 and first.keywords_promoted == 0

        second = await _extract(gate)
        assert second.duplicates == 1 and second.stored == 0
        assert second.keywords_promoted == 2, "重复命中累加候选 ⇒ 达阈值转正（各一次）"

        third = await _extract(gate)
        assert third.duplicates == 1
        assert third.keywords_promoted == 0, "已转正的词不再重复转正"

        rows = await backend.list_active("user", user_id=USER)
        assert len(rows) == 1
        rec = rows[0]
        assert rec.keywords == "kube rollout"
        # 转正一次：每个词只有一条候选行，promoted=1，seen_count=3
        cands = await backend.list_keyword_candidates(rec.id)
        assert len(cands) == 2
        assert all(c["promoted"] is True and c["seen_count"] == 3 for c in cands)
        # 转正后的词进入 FTS
        assert _fts_hits(memory_db, "kube") == [rec.id]

    @pytest.mark.asyncio
    async def test_seen_count_and_evidence_count_are_independent(
        self, backend, memory_db,
    ):
        line = "deploy_style | 用 Helm 发布到集群 | fact | 0.9 | kube"
        gate = _gate(backend, [line, line])
        await _extract(gate)
        await _extract(gate)

        conn = _connect(memory_db)
        try:
            row = conn.execute("SELECT * FROM memories WHERE status = 'active'").fetchone()
            cand = conn.execute(
                "SELECT seen_count FROM memory_keyword_candidates WHERE memory_id = ?",
                (row["id"],),
            ).fetchone()
        finally:
            conn.close()
        assert row["evidence_count"] == 2, "重复命中 ⇒ evidence_count 累加"
        assert cand["seen_count"] == 2, "seen_count 只跟关键词观测走"
        assert row["keywords"] == "kube"

    @pytest.mark.asyncio
    async def test_threshold_and_cap_are_configurable(self, backend, memory_db):
        line = "deploy_style | 用 Helm 发布到集群 | fact | 0.9 | kube"
        gate = _gate(backend, [line, line, line, line, line],
                     keyword_auto_promote_after=3, keyword_max=1)
        # 1、2 次：未达 3 次阈值
        for _ in range(2):
            r = await _extract(gate)
            assert r.keywords_promoted == 0
        r3 = await _extract(gate)
        assert r3.keywords_promoted == 1
        rows = await backend.list_active("user", user_id=USER)
        assert rows[0].keywords == "kube"

    @pytest.mark.asyncio
    async def test_cap_keeps_extra_candidates_in_observation_layer(
        self, backend, memory_db,
    ):
        """``memory.keywords.max`` 满时新词留在观察层（不丢、不溢出）。"""
        line = "deploy_style | 用 Helm 发布到集群 | fact | 0.9 | alpha,beta"
        gate = _gate(backend, [line, line], keyword_max=1)
        await _extract(gate)
        await _extract(gate)
        rows = await backend.list_active("user", user_id=USER)
        assert rows[0].keywords == "alpha", "上限 1 ⇒ 只转正首个词"
        cands = {c["term"]: c for c in await backend.list_keyword_candidates(rows[0].id)}
        assert cands["alpha"]["promoted"] is True
        assert cands["beta"]["promoted"] is False and cands["beta"]["seen_count"] == 2

    @pytest.mark.asyncio
    async def test_legacy_four_segment_output_writes_no_candidates(
        self, backend, memory_db,
    ):
        gate = _gate(backend, ["deploy_style | 用 Helm 发布到集群 | fact | 0.9"])
        result = await _extract(gate)
        assert result.stored == 1
        assert result.keyword_candidates == 0
        rows = await backend.list_active("user", user_id=USER)
        assert await backend.list_keyword_candidates(rows[0].id) == []
        assert rows[0].keywords == ""

    def test_gate_reads_keyword_policy_from_profile_config(self, backend):
        gate = MemoryGate.from_profile_config(
            lambda *a, **k: None, backend,
            {"memory": {"keywords": {"auto_promote_after": 4, "max": 7}}},
        )
        assert gate.keyword_auto_promote_after == 4
        assert gate.keyword_max == 7
        default_gate = MemoryGate(lambda *a, **k: None, backend, prefilter_enabled=False)
        assert (default_gate.keyword_auto_promote_after, default_gate.keyword_max) == (2, 12)


# ═══════════════════════════════════════════════
# 3. 显式确认 / 删除（remember(add, keywords=...)）
# ═══════════════════════════════════════════════


class TestExplicitKeywords:
    @pytest.mark.asyncio
    async def test_explicit_keywords_take_effect_immediately(self, backend, memory_db):
        handler = _handler(backend)
        out = await handler("add", PREDICATE, CONTENT, keywords=["部署", "Canary"])
        assert "已新增" in out and "keywords=" in out, out

        rows = await backend.list_active("agent", agent_profile=AGENT_A)
        assert len(rows) == 1
        rec = rows[0]
        assert rec.keywords == "部署 Canary"
        assert rec.keywords  # 显式立即生效，不等刻印重复
        cands = await backend.list_keyword_candidates(rec.id)
        assert {c["term"] for c in cands} == {"部署", "Canary"}
        assert all(
            c["source"] == "explicit" and c["promoted"] is True and c["seen_count"] == 1
            for c in cands
        )
        # 立即进 FTS（promoted → memories.keywords → memories_au 触发器）
        assert _fts_hits(memory_db, "canary") == [rec.id]

    @pytest.mark.asyncio
    async def test_explicit_keyword_can_be_removed_and_re_added(self, backend, memory_db):
        handler = _handler(backend)
        await handler("add", PREDICATE, CONTENT, keywords=["部署", "kube"])
        rec = (await backend.list_active("agent", agent_profile=AGENT_A))[0]

        removed = await backend.confirm_explicit_keywords(rec.id, remove=["kube"])
        assert removed["removed"] == ["kube"]
        assert removed["keywords"] == ["部署"]
        after = (await backend.list_active("agent", agent_profile=AGENT_A))[0]
        assert after.keywords == "部署"
        assert _fts_hits(memory_db, "kube") == []
        # 候选行保留，只把 promoted 置 0（seen_count 不归零）
        cand = {
            c["term_norm"]: c for c in await backend.list_keyword_candidates(rec.id)
        }["kube"]
        assert cand["promoted"] is False and cand["seen_count"] == 1

        # 再补回来：立即生效
        readded = await backend.confirm_explicit_keywords(rec.id, add=["kube"])
        assert readded["keywords"] == ["部署", "kube"]
        assert _fts_hits(memory_db, "kube") == [rec.id]

    @pytest.mark.asyncio
    async def test_explicit_cap_rejects_overflow_without_silent_drop(
        self, backend, memory_db,
    ):
        handler = _handler(backend)
        await handler("add", PREDICATE, CONTENT, keywords=["one", "two"])
        rec = (await backend.list_active("agent", agent_profile=AGENT_A))[0]
        res = await backend.confirm_explicit_keywords(rec.id, add=["three"], max_keywords=2)
        assert res["rejected"] == ["three"]
        assert res["keywords"] == ["one", "two"]
        assert (await backend.list_active("agent", agent_profile=AGENT_A))[0].keywords == "one two"

    @pytest.mark.asyncio
    async def test_explicit_keywords_dedupe_case_insensitively(self, backend):
        handler = _handler(backend)
        out = await handler("add", PREDICATE, CONTENT, keywords=["Deploy", "deploy", "DEPLOY"])
        assert "已新增" in out, out
        rec = (await backend.list_active("agent", agent_profile=AGENT_A))[0]
        assert rec.keywords == "Deploy"

    @pytest.mark.asyncio
    async def test_twelve_keywords_are_accepted(self, backend):
        terms = [f"term{i}" for i in range(12)]
        handler = _handler(backend)
        out = await handler("add", PREDICATE, CONTENT, keywords=terms)
        assert "已新增" in out, out
        rec = (await backend.list_active("agent", agent_profile=AGENT_A))[0]
        assert rec.keywords.split() == terms


class TestExplicitDeletionIsSticky:
    """显式优先级的硬约束：``source='explicit'`` 的行只由 ``confirm_explicit_keywords`` 改写。

    回归点（0.9.0 M2 review）：显式 add → 显式 remove 之后候选行停在
    ``source='explicit' / promoted=0``，而 ``record_keyword_candidates`` 的阈值分支
    （``seen_count >= auto_promote_after``）会把它**重新自动转正** ⇒
    「显式删除的关键词被刻印加回来」。显式删除必须是 sticky 的，只有再次显式 add 才恢复。
    """

    LINE = "deploy_style | 用 Helm 发布到集群 | fact | 0.9 | kube"

    async def _seed_with_removed_explicit(
        self, backend, gate,
    ) -> tuple[int, int]:
        """刻印首见 → 显式 add(kube) → 显式 remove(kube)。返回 (memory_id, seen_count)。"""
        await _extract(gate)
        rec = (await backend.list_active("user", user_id=USER))[0]
        assert await backend.confirm_explicit_keywords(rec.id, add=["kube"]) == {
            "keywords": ["kube"], "added": ["kube"], "removed": [], "rejected": [],
        }
        removed = await backend.confirm_explicit_keywords(rec.id, remove=["kube"])
        assert removed["keywords"] == [] and removed["removed"] == ["kube"]
        cand = {
            c["term_norm"]: c for c in await backend.list_keyword_candidates(rec.id)
        }["kube"]
        assert cand["source"] == "explicit" and cand["promoted"] is False
        return rec.id, int(cand["seen_count"])

    @pytest.mark.asyncio
    async def test_explicit_removal_is_not_undone_by_repeated_imprint(
        self, backend, memory_db,
    ):
        gate = _gate(backend, [self.LINE] * 4)
        rec_id, seen_before = await self._seed_with_removed_explicit(backend, gate)

        # 刻印再看到 3 次：seen_count 一路涨过默认阈值 2，但不得自动转正
        for i in range(3):
            result = await _extract(gate)
            assert result.duplicates == 1 and result.stored == 0
            assert result.keywords_promoted == 0, f"第 {i + 2} 次刻印仍不得自动转正显式行"

        after = (await backend.list_active("user", user_id=USER))[0]
        assert after.id == rec_id
        assert after.keywords == "", "memories.keywords 不得被刻印自己加回来"
        assert _fts_hits(memory_db, "kube") == [], "未转正 ⇒ 不进 FTS"
        cand = {
            c["term_norm"]: c for c in await backend.list_keyword_candidates(rec_id)
        }["kube"]
        assert cand["promoted"] is False and cand["source"] == "explicit"
        assert cand["seen_count"] == seen_before + 3, "seen_count 照旧累加（观察计量只增不减）"

    @pytest.mark.asyncio
    async def test_explicit_readd_restores_removed_keyword_immediately(
        self, backend, memory_db,
    ):
        gate = _gate(backend, [self.LINE] * 3)
        rec_id, _ = await self._seed_with_removed_explicit(backend, gate)
        await _extract(gate)                      # 刻印又看到一次，仍不转正
        assert (await backend.list_active("user", user_id=USER))[0].keywords == ""

        readded = await backend.confirm_explicit_keywords(rec_id, add=["kube"])
        assert readded["added"] == ["kube"] and readded["keywords"] == ["kube"]
        after = (await backend.list_active("user", user_id=USER))[0]
        assert after.keywords == "kube", "显式 add 立即恢复，不等刻印阈值"
        assert _fts_hits(memory_db, "kube") == [rec_id]
        cand = {
            c["term_norm"]: c for c in await backend.list_keyword_candidates(rec_id)
        }["kube"]
        assert cand["promoted"] is True and cand["source"] == "explicit"

    @pytest.mark.asyncio
    async def test_imprint_siblings_still_promote_while_explicit_removed_stays_out(
        self, backend, memory_db,
    ):
        """同一条记忆里：imprint 旁支照旧自动转正，显式删除的那一个不受影响。"""
        line = "deploy_style | 用 Helm 发布到集群 | fact | 0.9 | kube,helm"
        gate = _gate(backend, [line, line, line])
        await _extract(gate)                      # kube/helm 首见（均 imprint/promoted=0）
        rec = (await backend.list_active("user", user_id=USER))[0]
        await backend.confirm_explicit_keywords(rec.id, add=["kube"])
        await backend.confirm_explicit_keywords(rec.id, remove=["kube"])

        second = await _extract(gate)             # kube seen=3(explicit) · helm seen=2(imprint)
        assert second.keywords_promoted == 1, "只转正 imprint 旁支 helm"
        third = await _extract(gate)
        assert third.keywords_promoted == 0

        row = (await backend.list_active("user", user_id=USER))[0]
        assert row.keywords == "helm"
        cands = {
            c["term_norm"]: c for c in await backend.list_keyword_candidates(rec.id)
        }
        assert cands["helm"]["promoted"] is True and cands["helm"]["source"] == "imprint"
        assert cands["kube"]["promoted"] is False and cands["kube"]["source"] == "explicit"
        assert _fts_hits(memory_db, "helm") == [row.id]
        assert _fts_hits(memory_db, "kube") == []

    @pytest.mark.asyncio
    async def test_backend_explicit_candidate_never_auto_promotes(self, backend):
        """后端层契约：``source='explicit'`` 的候选行即使阈值=1 也不自动转正。"""
        rec_id = await backend.store(MemoryRecord(
            scope="agent",
            user_id=None,
            agent_profile=AGENT_A,
            category="fact",
            predicate="p_kw_sticky",
            object="o",
            source="stated",
        ))
        await backend.confirm_explicit_keywords(rec_id, add=["kube"])
        await backend.confirm_explicit_keywords(rec_id, remove=["kube"])

        out = await backend.record_keyword_candidates(
            rec_id, ["kube"], auto_promote_after=1,
        )
        assert out["promoted"] == [] and out["keywords"] == []
        cand = out["candidates"][0]
        assert cand["promoted"] is False and cand["source"] == "explicit"
        assert cand["seen_count"] == 2, "显式 add 记 1 次 + 本次刻印 1 次"
        row = (await backend.list_active("agent", agent_profile=AGENT_A))[0]
        assert row.keywords == ""


# ═══════════════════════════════════════════════
# 4. 非法输入：直接拒绝，不落库
# ═══════════════════════════════════════════════


class TestRejection:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "bad",
        [
            "not-a-list",
            [],
            [""],
            ["   "],
            ["two words"],
            ["x" * (KEYWORD_MAX_CHARS + 1)],
            [123],
            [f"k{i}" for i in range(13)],
        ],
    )
    async def test_invalid_keywords_rejected(self, backend, memory_db, bad):
        handler = _handler(backend)
        out = await handler("add", PREDICATE, CONTENT, keywords=bad)
        assert "❌ keywords 非法" in out, out
        assert backend.list_active is not None
        rows = await backend.list_active("agent", agent_profile=AGENT_A)
        assert rows == [], "拒绝时不得落库"

    def test_validate_keywords_accepts_boundaries(self):
        assert validate_keywords(["a" * KEYWORD_MAX_CHARS]) == ["a" * KEYWORD_MAX_CHARS]
        assert len(validate_keywords([f"k{i}" for i in range(12)], max_keywords=12)) == 12
        with pytest.raises(ValueError):
            validate_keywords([f"k{i}" for i in range(13)], max_keywords=12)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad", ["", "not-a-date", 12345, [], {}])
    async def test_invalid_expires_at_rejected(self, backend, bad):
        handler = _handler(backend)
        out = await handler("add", PREDICATE, CONTENT, expires_at=bad)
        assert "❌ expires_at 非法" in out, out
        assert await backend.list_active("agent", agent_profile=AGENT_A) == []

    @pytest.mark.asyncio
    async def test_past_expires_at_rejected(self, backend):
        past = (datetime.now() - timedelta(days=1)).isoformat()
        handler = _handler(backend)
        out = await handler("add", PREDICATE, CONTENT, expires_at=past)
        assert "❌ expires_at 非法" in out and "晚于当前时间" in out, out
        assert await backend.list_active("agent", agent_profile=AGENT_A) == []

    def test_normalize_expires_at_accepts_iso_variants(self):
        now = datetime.now().astimezone()
        future = now + timedelta(days=30)
        # 本地带时区 ISO
        assert normalize_expires_at(future.isoformat(), now=now)
        # UTC『Z』形式
        assert normalize_expires_at(
            future.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            now=now,
        )
        # 落库形态 = 本地 "%Y-%m-%d %H:%M:%S"
        stored = normalize_expires_at(future.isoformat(), now=now)
        assert datetime.strptime(stored, "%Y-%m-%d %H:%M:%S") > now.replace(tzinfo=None)
        with pytest.raises(ValueError):
            normalize_expires_at("2026-13-45", now=now)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad", ["nope", [], [""], ["x" * 101], [f"e{i}" for i in range(13)], [3]])
    async def test_invalid_entities_rejected(self, backend, bad):
        handler = _handler(backend)
        out = await handler("add", PREDICATE, CONTENT, entities=bad)
        assert "❌ entities 非法" in out, out
        assert await backend.list_active("agent", agent_profile=AGENT_A) == []

    def test_validate_entities_boundaries(self):
        assert validate_entities(["a" * 100]) == ["a" * 100]
        assert validate_entities(["A  B ", "a b"]) == ["A B"], "空白折叠 + 按 norm 去重"


# ═══════════════════════════════════════════════
# 5. expires_at 合法值落库
# ═══════════════════════════════════════════════


class TestExpiresAt:
    @pytest.mark.asyncio
    async def test_expires_at_is_stored_normalized(self, backend, memory_db):
        handler = _handler(backend)
        future = datetime.now().astimezone() + timedelta(days=7)
        out = await handler("add", PREDICATE, CONTENT, expires_at=future.isoformat())
        assert "已新增" in out and "expires_at=" in out, out
        rec = (await backend.list_active("agent", agent_profile=AGENT_A))[0]
        assert rec.expires_at is not None
        assert datetime.strptime(rec.expires_at, "%Y-%m-%d %H:%M:%S")
        conn = _connect(memory_db)
        try:
            row = conn.execute(
                "SELECT expires_at FROM memories WHERE id = ?", (rec.id,),
            ).fetchone()
        finally:
            conn.close()
        assert row["expires_at"] == rec.expires_at

    @pytest.mark.asyncio
    async def test_expires_at_naive_iso_is_read_as_local(self, backend):
        """无时区的 ISO 串按本地时间解释；仍必须晚于当前时刻。"""
        handler = _handler(backend)
        naive_future = (datetime.now() + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%S")
        out = await handler("add", PREDICATE, CONTENT, expires_at=naive_future)
        assert "已新增" in out, out
        rec = (await backend.list_active("agent", agent_profile=AGENT_A))[0]
        assert rec.expires_at == datetime.strptime(
            naive_future, "%Y-%m-%dT%H:%M:%S",
        ).strftime("%Y-%m-%d %H:%M:%S")

    @pytest.mark.asyncio
    async def test_absent_new_params_keep_old_behavior(self, backend):
        """旧调用形态（只传 4 个参数）落库契约逐字不变。"""
        handler = _handler(backend)
        out = await handler("add", PREDICATE, CONTENT, 0.9)
        assert "已新增" in out
        assert "keywords=" not in out and "entities=" not in out and "expires_at=" not in out
        rec = (await backend.list_active("agent", agent_profile=AGENT_A))[0]
        assert rec.keywords == "" and rec.expires_at is None
        assert rec.trust_score == pytest.approx(0.5)


# ═══════════════════════════════════════════════
# 6. 替换旧条写 supersedes 边；forget 语义不变
# ═══════════════════════════════════════════════


class TestSupersedesLink:
    @pytest.mark.asyncio
    async def test_replace_writes_supersedes_edge(self, backend, memory_db):
        handler = _handler(backend)
        await handler("add", PREDICATE, "旧结论")
        old = (await backend.list_active("agent", agent_profile=AGENT_A))[0]
        await handler("add", PREDICATE, "新结论")
        new = [r for r in await backend.list_active("agent", agent_profile=AGENT_A)]
        assert len(new) == 1 and new[0].id != old.id

        conn = _connect(memory_db)
        try:
            links = conn.execute(
                "SELECT child_id, parent_id, relation FROM memory_links"
            ).fetchall()
            old_row = conn.execute(
                "SELECT status, superseded_by FROM memories WHERE id = ?", (old.id,),
            ).fetchone()
        finally:
            conn.close()
        assert [(r["child_id"], r["parent_id"], r["relation"]) for r in links] == [
            (new[0].id, old.id, "supersedes")
        ]
        assert old_row["status"] == "archived"
        assert old_row["superseded_by"] is None, "supersedes 边走 memory_links，不动旧语义列"

    @pytest.mark.asyncio
    async def test_forget_semantics_unchanged(self, backend, memory_db):
        handler = _handler(backend)
        await handler("add", PREDICATE, CONTENT, keywords=["kube"])
        out = await handler("forget", PREDICATE)
        assert "已归档 1 条" in out, out
        assert await backend.list_active("agent", agent_profile=AGENT_A) == []
        conn = _connect(memory_db)
        try:
            n_links = conn.execute("SELECT COUNT(*) AS n FROM memory_links").fetchone()["n"]
            status = conn.execute(
                "SELECT status FROM memories WHERE predicate = ?", (PREDICATE,),
            ).fetchone()["status"]
        finally:
            conn.close()
        assert status == "archived"
        assert n_links == 0, "forget 不写关系边"


# ═══════════════════════════════════════════════
# 7. 实体：解析 / 创建 / profile 隔离 / 幂等
# ═══════════════════════════════════════════════


class TestEntities:
    @pytest.mark.asyncio
    async def test_entities_are_linked_and_normalized(self, backend, memory_db):
        handler = _handler(backend)
        out = await handler("add", PREDICATE, CONTENT, entities=["muMu  Studio", "k8s"])
        assert "已新增" in out and "entities=" in out, out
        rec = (await backend.list_active("agent", agent_profile=AGENT_A))[0]
        conn = _connect(memory_db)
        try:
            entities = conn.execute(
                "SELECT entity_id, canonical_name, norm_name, agent_profile "
                "FROM memory_entities ORDER BY entity_id"
            ).fetchall()
            links = conn.execute(
                "SELECT memory_id, entity_id, relation FROM memory_entity_links"
            ).fetchall()
        finally:
            conn.close()
        assert [e["canonical_name"] for e in entities] == ["muMu Studio", "k8s"]
        assert all(e["agent_profile"] == AGENT_A for e in entities)
        assert {(l["memory_id"], l["relation"]) for l in links} == {(rec.id, "about")}
        assert {l["entity_id"] for l in links} == {e["entity_id"] for e in entities}

    @pytest.mark.asyncio
    async def test_entity_is_reused_and_profile_isolated(self, backend, memory_db):
        handler_a = _handler(backend, AGENT_A)
        handler_b = _handler(backend, AGENT_B)
        await handler_a("add", "p_one", "c", entities=["K8s"])
        await handler_a("add", "p_two", "c", entities=["k8s"])  # 大小写变体同一条
        await handler_b("add", "p_one", "c", entities=["k8s"])

        conn = _connect(memory_db)
        try:
            entities = conn.execute(
                "SELECT entity_id, agent_profile, norm_name FROM memory_entities "
                "ORDER BY entity_id"
            ).fetchall()
        finally:
            conn.close()
        assert [(e["agent_profile"], e["norm_name"]) for e in entities] == [
            (AGENT_A, "k8s"), (AGENT_B, "k8s"),
        ], "实体按 profile 隔离，不跨 profile 合并"


# ═══════════════════════════════════════════════
# 8. memory_links 防环 / 幂等
# ═══════════════════════════════════════════════


class TestMemoryLinks:
    @pytest.mark.asyncio
    async def test_link_guards(self, backend):
        assert await backend.add_memory_link(1, 1, "supersedes") is False, "拒绝自环"
        assert await backend.add_memory_link(1, 2, "bogus") is False, "拒绝非法 relation"
        assert await backend.add_memory_link(3, 2, "supersedes") is True
        assert await backend.add_memory_link(2, 3, "supersedes") is False, "拒绝成环"
        # 幂等：同一条边再写一次仍然 True 且不重复
        assert await backend.add_memory_link(3, 2, "supersedes") is True
        conn = _connect(backend.db_path)
        try:
            n = conn.execute("SELECT COUNT(*) AS n FROM memory_links").fetchone()["n"]
        finally:
            conn.close()
        assert n == 1

    @pytest.mark.asyncio
    async def test_chain_without_cycle_is_allowed(self, backend):
        assert await backend.add_memory_link(3, 2, "supersedes") is True
        assert await backend.add_memory_link(2, 4, "supersedes") is True
        assert await backend.add_memory_link(3, 4, "relates_to") is True


# ═══════════════════════════════════════════════
# 9. 后端新列 + 旧调用兼容
# ═══════════════════════════════════════════════


class TestBackendColumns:
    @pytest.mark.asyncio
    async def test_store_with_new_columns_round_trips(self, backend):
        rec_id = await backend.store(MemoryRecord(
            scope="agent",
            user_id=None,
            agent_profile=AGENT_A,
            category="fact",
            predicate="prefers_tea",
            object="oolong",
            source="stated",
            keywords="茶 oolong",
            trust_score=0.8,
            expires_at="2030-01-01 00:00:00",
        ))
        rows = await backend.list_active("agent", agent_profile=AGENT_A)
        got = [r for r in rows if r.id == rec_id][0]
        assert got.keywords == "茶 oolong"
        assert got.trust_score == pytest.approx(0.8)
        assert got.expires_at == "2030-01-01 00:00:00"

    @pytest.mark.asyncio
    async def test_store_defaults_for_old_call_shape(self, backend, memory_db):
        rec_id = await backend.store(MemoryRecord(
            scope="agent",
            user_id=None,
            agent_profile=AGENT_A,
            category="fact",
            predicate="p_old",
            object="o",
            source="stated",
        ))
        conn = _connect(memory_db)
        try:
            row = conn.execute(
                "SELECT keywords, trust_score, expires_at FROM memories WHERE id = ?",
                (rec_id,),
            ).fetchone()
        finally:
            conn.close()
        assert row["keywords"] == ""
        assert row["trust_score"] == pytest.approx(0.5)
        assert row["expires_at"] is None

    @pytest.mark.asyncio
    async def test_record_keyword_candidates_ignores_missing_memory(self, backend):
        res = await backend.record_keyword_candidates(999999, ["x"])
        assert res == {"keywords": [], "promoted": [], "candidates": []}


# ═══════════════════════════════════════════════
# 10. 配置键（单一真源 DEFAULT_CONFIG + schema）
# ═══════════════════════════════════════════════


class TestConfigKeys:
    def test_defaults_and_schema_declared(self):
        block = DEFAULT_CONFIG["memory"]["keywords"]
        assert block == {"auto_promote_after": 2, "max": 12}
        assert keyword_policy_defaults() == (2, 12)
        for key in ("memory.keywords.auto_promote_after", "memory.keywords.max"):
            spec = CONFIG_SCHEMA[key]
            assert spec.type == "int" and spec.min == 1
