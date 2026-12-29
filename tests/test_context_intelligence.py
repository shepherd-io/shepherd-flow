"""上下文智能增强测试：画像构建/整理 + 技能索引 + 关联感知压缩 + 分组感知注入.

Test coverage:
- ProfileBuilder: 画像归纳 + user_profiles 写入
- ProfileCurator: 升级/降级逻辑
- SkillIndexBuilder: 索引构建 + 格式化
- ModeClassifier: 4级优先级分类
- ContextCompressor: 关联感知压缩
- GroupAwareInjector: 群聊感知注入
- ContextBuilder: 二次重构集成
"""

import pytest
import sqlite3
import os
import tempfile
from unittest.mock import AsyncMock, MagicMock

from src.shepherd.context.budget import TokenBudget
from src.shepherd.context.injector import MemoryInjector
from src.shepherd.context.compressor import ContextCompressor, CompressionResult
from src.shepherd.context.builder import ContextBuilder, AgentContext
from src.shepherd.context.skill_index import SkillIndexBuilder, SkillIndexEntry
from src.shepherd.context.group_aware import GroupAwareInjector
from src.shepherd.memory.gate import MemoryGate
from src.shepherd.memory.capacity import CapacityManager
from src.shepherd.memory.profile_builder import (
    ProfileBuilder, ProfileCurator, CuratorResult, ProfileTrait,
)
from src.shepherd.memory_backend import ImprintBackend, MemoryRecord


# ═══════════════════════════════════════════════
# Fixtures
# ═══════════════════════════════════════════════

@pytest.fixture
def tmp_db():
    """临时 SQLite 数据库（含完整 schema）。"""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    # memories
    conn.execute("""
        CREATE TABLE IF NOT EXISTS memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scope TEXT NOT NULL, user_id TEXT,
            agent_profile TEXT NOT NULL,
            category TEXT NOT NULL,
            predicate TEXT NOT NULL, object TEXT NOT NULL,
            confidence REAL DEFAULT 0.5, source TEXT NOT NULL DEFAULT 'stated',
            evidence_count INTEGER DEFAULT 1, status TEXT DEFAULT 'active',
            last_accessed TEXT,
            contradiction_flag INTEGER DEFAULT 0,
            superseded_by INTEGER REFERENCES memories(id),
            tier TEXT DEFAULT 'short_term',
            decay_started_at TEXT,
            decay_stopped_at TEXT,
            confirmed_by_user INTEGER DEFAULT 0,
            confirmed_at TEXT,
            is_shared INTEGER DEFAULT 0,
            challenged INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now', 'localtime')),
            updated_at TEXT DEFAULT (datetime('now', 'localtime'))
        )
    """)
    # user_profiles
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_profiles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL, layer TEXT NOT NULL,
            agent_profile TEXT, trait_key TEXT NOT NULL,
            trait_value TEXT NOT NULL, confidence REAL DEFAULT 0.5,
            evidence_ids TEXT,
            origin TEXT NOT NULL DEFAULT 'legacy',
            created_at TEXT DEFAULT (datetime('now', 'localtime')),
            updated_at TEXT DEFAULT (datetime('now', 'localtime'))
        )
    """)
    # requirement_tickets
    conn.execute("""
        CREATE TABLE IF NOT EXISTS requirement_tickets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
            profile_id TEXT NOT NULL, chat_id TEXT, user_id TEXT,
            status TEXT DEFAULT 'open', confidence REAL DEFAULT 0.0,
            metadata_json TEXT,
            created_at TEXT DEFAULT (datetime('now', 'localtime')),
            updated_at TEXT DEFAULT (datetime('now', 'localtime')),
            closed_at TEXT
        )
    """)
    conn.commit()
    conn.close()
    yield path
    os.unlink(path)


@pytest.fixture
def backend(tmp_db):
    """ImprintBackend 实例。"""
    return ImprintBackend(tmp_db)


@pytest.fixture
def mock_llm():
    """模拟 LLM callable。"""
    return AsyncMock(return_value="")


# ═══════════════════════════════════════════════
# 1. ProfileBuilder
# ═══════════════════════════════════════════════

class TestProfileBuilder:
    """辩证用户画像 — ProfileBuilder 测试。"""

    @pytest.mark.asyncio
    async def test_build_empty_memories(self, backend, mock_llm):
        """空记忆时返回空列表。"""
        builder = ProfileBuilder(mock_llm, backend)
        traits = await builder.build_or_update("ou_none", "test-agent")
        assert traits == []
        mock_llm.assert_not_called()

    @pytest.mark.asyncio
    async def test_build_with_memories(self, backend, mock_llm):
        """有记忆时调用 LLM 并写入 user_profiles。"""
        # Seed memories
        await backend.store(MemoryRecord(
            scope="user", user_id="ou_test", agent_profile="test-agent",
            category="preference", predicate="prefers_language",
            object="Python", confidence=0.9, source="stated",
        ))
        await backend.store(MemoryRecord(
            scope="user", user_id="ou_test", agent_profile="test-agent",
            category="fact", predicate="uses_tool",
            object="VSCode", confidence=0.8, source="observed",
        ))

        # 模拟 LLM 返回
        mock_llm.return_value = (
            "technical_level | advanced | 0.8 | 1,2\n"
            "communication_style | direct | 0.7 | 1\n"
        )

        builder = ProfileBuilder(mock_llm, backend)
        traits = await builder.build_or_update("ou_test", "test-agent")

        assert len(traits) == 2
        assert "technical_level" in traits
        assert "communication_style" in traits

        # 验证 DB 写入
        import json
        conn = sqlite3.connect(backend.db_path)
        rows = conn.execute(
            "SELECT * FROM user_profiles WHERE user_id = ?",
            ("ou_test",),
        ).fetchall()
        conn.close()
        assert len(rows) == 2

    @pytest.mark.asyncio
    async def test_parse_response_invalid_trait_key(self, backend, mock_llm):
        """过滤不在允许列表中的 trait_key。"""
        builder = ProfileBuilder(mock_llm, backend)
        traits = builder._parse_response(
            "favorite_color | blue | 0.9 | 1\n"
            "technical_level | advanced | 0.8 | 1\n"
            "unknown_key | value | 0.5 | 2\n"
        )
        assert len(traits) == 1
        assert traits[0].trait_key == "technical_level"

    @pytest.mark.asyncio
    async def test_parse_response_low_confidence(self, backend, mock_llm):
        """过滤低置信度 trait（< 0.5 由 Gate 处理，Builder 只过滤 < 0）。"""
        builder = ProfileBuilder(mock_llm, backend)
        traits = builder._parse_response(
            "prefers_brevity | true | -0.1 | 1\n"
        )
        assert len(traits) == 0

    @pytest.mark.asyncio
    async def test_llm_failure_graceful(self, backend, mock_llm):
        """LLM 调用失败时优雅返回。"""
        mock_llm.side_effect = RuntimeError("LLM down")
        # Seed a memory so that export is non-empty
        await backend.store(MemoryRecord(
            scope="user", user_id="ou_test", agent_profile="test-agent",
            category="fact", predicate="x", object="y",
            confidence=0.5, source="stated",
        ))
        builder = ProfileBuilder(mock_llm, backend)
        traits = await builder.build_or_update("ou_test", "test-agent")
        assert traits == []


# ═══════════════════════════════════════════════
# 2. ProfileCurator
# ═══════════════════════════════════════════════

class TestProfileCurator:
    """ProfileCurator 升级/降级测试。"""

    @pytest.mark.asyncio
    async def test_upgrade_two_facets(self, backend):
        """同一 trait 在 ≥2 切面出现 → 升级到共享层。"""
        import sqlite3
        conn = sqlite3.connect(backend.db_path)
        # 写入两个 agent_facet 条目
        conn.execute(
            """INSERT INTO user_profiles
               (user_id, layer, agent_profile, trait_key, trait_value, confidence, origin)
               VALUES (?, 'agent_facet', ?, ?, ?, ?, 'builder')""",
            ("ou_test", "agent-a", "technical_level", "advanced", 0.8),
        )
        conn.execute(
            """INSERT INTO user_profiles
               (user_id, layer, agent_profile, trait_key, trait_value, confidence, origin)
               VALUES (?, 'agent_facet', ?, ?, ?, ?, 'builder')""",
            ("ou_test", "agent-b", "technical_level", "advanced", 0.7),
        )
        conn.commit()
        conn.close()

        curator = ProfileCurator(backend, upgrade_threshold=2)
        result = await curator.run("ou_test")

        assert len(result.upgraded) == 1
        assert result.upgraded[0]["trait_key"] == "technical_level"
        assert result.upgraded[0]["from_facets"] == 2

        # 验证 agent_facet 被清除
        conn2 = sqlite3.connect(backend.db_path)
        conn2.row_factory = sqlite3.Row
        facet_rows = conn2.execute(
            "SELECT * FROM user_profiles WHERE user_id = ? AND layer = 'agent_facet'",
            ("ou_test",),
        ).fetchall()
        assert len(facet_rows) == 0

        shared_rows = conn2.execute(
            "SELECT * FROM user_profiles WHERE user_id = ? AND layer = 'shared'",
            ("ou_test",),
        ).fetchall()
        assert len(shared_rows) == 1
        assert shared_rows[0]["trait_key"] == "technical_level"
        conn2.close()

    @pytest.mark.asyncio
    async def test_no_upgrade_single_facet(self, backend):
        """只有 1 个切面 → 不升级。"""
        import sqlite3
        conn = sqlite3.connect(backend.db_path)
        conn.execute(
            "INSERT INTO user_profiles (user_id, layer, agent_profile, trait_key, trait_value, origin) VALUES (?, 'agent_facet', ?, ?, ?, 'builder')",
            ("ou_test", "agent-a", "prefers_brevity", "true"),
        )
        conn.commit()
        conn.close()

        curator = ProfileCurator(backend, upgrade_threshold=2)
        result = await curator.run("ou_test")
        assert len(result.upgraded) == 0

    @pytest.mark.asyncio
    async def test_downgrade_stale_shared(self, backend):
        """共享层 trait 过期且无多切面 evidence → 降级删除。"""
        import sqlite3
        conn = sqlite3.connect(backend.db_path)
        # 写入一个旧的 shared trait（手动设旧日期）
        conn.execute(
            """INSERT INTO user_profiles
               (user_id, layer, trait_key, trait_value, origin, updated_at)
               VALUES (?, 'shared', ?, ?, 'builder', datetime('now', '-100 days'))""",
            ("ou_test", "active_hours", "late_night"),
        )
        conn.commit()
        conn.close()

        curator = ProfileCurator(backend, downgrade_days=90)
        result = await curator.run("ou_test")

        assert len(result.downgraded) == 1
        assert result.downgraded[0]["trait_key"] == "active_hours"


# ═══════════════════════════════════════════════
# 3. SkillIndexBuilder
# ═══════════════════════════════════════════════

class TestSkillIndexBuilder:
    """渐进式技能索引测试。"""

    def test_build_index_empty_dir(self, tmp_db):
        """空目录返回空列表。"""
        builder = SkillIndexBuilder("/nonexistent/dir")
        entries = builder.build_index()
        assert entries == []

    def test_build_index_with_files(self, tmp_path):
        """有 SKILL.md 的目录返回条目列表。"""
        skills_dir = tmp_path / "skills" / "example-wiki-guide"
        skills_dir.mkdir(parents=True)
        (skills_dir / "SKILL.md").write_text("""---
name: example-wiki-guide
version: 1.0.0
description: Wiki editing guideline
type: knowledge
---

# Wiki Guide
Content here.
""")

        builder = SkillIndexBuilder(str(tmp_path / "skills"))
        entries = builder.build_index()
        assert len(entries) == 1
        assert entries[0].name == "example-wiki-guide"
        assert "Wiki editing guideline" in entries[0].description

    def test_format_for_context(self):
        """验证格式化输出。"""
        entries = [
            SkillIndexEntry(
                name="example-wiki-guide",
                description="Wiki editing guideline",
            ),
        ]
        builder = SkillIndexBuilder()
        text = builder.format_for_context(entries, loaded_skills={"example-wiki-guide"})
        assert "## 可用技能（索引）" in text
        assert "example-wiki-guide" in text
        assert "已加载" in text  # 标记为已加载
        assert "✅" in text

    def test_estimate_tokens(self):
        """估算 token 数在合理范围。"""
        entries = [SkillIndexEntry(
            name=f"skill-{i}",
            description=f"Description {i}",
        ) for i in range(5)]
        tokens = SkillIndexBuilder.estimate_tokens(entries)
        # 5 entries × ~100 chars + overhead → ~25 tokens each
        assert 20 <= tokens <= 200

    def test_format_for_context_empty(self):
        """空列表返回空字符串但含提示。"""
        builder = SkillIndexBuilder()
        text = builder.format_for_context([])
        assert "## 可用技能（索引）" in text
        # 空列表也应显示提示


# ═══════════════════════════════════════════════
# 5. ContextCompressor — 关联感知
# ═══════════════════════════════════════════════

class TestCompressorRelevance:
    """ContextCompressor 关联感知压缩测试。"""

    async def test_compress_with_relevance_short(self, mock_llm):
        """对话太短时无需压缩。"""
        comp = ContextCompressor(mock_llm, protected_recent_turns=5)
        messages = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
        ]
        result = await comp.compress_with_relevance(
            messages, latest_message="hello"
        )
        assert "(too short to compress)" in result.summary

    async def test_assess_relevance_extracts_number(self, mock_llm):
        """_assess_relevance 从 LLM 输出提取数字。"""
        mock_llm.return_value = "0.85"
        comp = ContextCompressor(mock_llm)
        score = await comp._assess_relevance("some turn text", "latest message")
        assert score == 0.85

    async def test_assess_relevance_handles_text(self, mock_llm):
        """_assess_relevance 从混合文本中提取数字。"""
        mock_llm.return_value = "I think this is about 0.42 relevant"
        comp = ContextCompressor(mock_llm)
        score = await comp._assess_relevance("turn text", "latest message")
        assert score == 0.42

    async def test_assess_relevance_no_number(self, mock_llm):
        """无数字时返回 0.0。"""
        mock_llm.return_value = "not sure"
        comp = ContextCompressor(mock_llm)
        score = await comp._assess_relevance("turn text", "latest message")
        assert score == 0.0


# ═══════════════════════════════════════════════
# 6. GroupAwareInjector
# ═══════════════════════════════════════════════

class TestGroupAwareInjector:
    """群聊感知注入器测试。"""

    @pytest.mark.asyncio
    async def test_inject_no_mentions(self, backend):
        """无人 @ → 仅注入 Agent 本体记忆。"""
        # Seed agent memory
        await backend.store(MemoryRecord(
            scope="agent", user_id=None, agent_profile="test-agent",
            category="lesson", predicate="learned", object="something",
            confidence=0.9, source="observed",
        ))

        injector = GroupAwareInjector(backend)
        block = await injector.inject_for_mentions([], "test-agent")
        assert "## Agent 记忆" in block
        assert "learned" in block

    @pytest.mark.asyncio
    async def test_inject_single_mention(self, backend):
        """@ 1 个用户 → 注入该用户记忆 + Agent 记忆。"""
        # Seed user memory
        await backend.store(MemoryRecord(
            scope="user", user_id="ou_abc", agent_profile="test-agent",
            category="preference", predicate="prefers", object="Python",
            confidence=0.9, source="stated",
        ))
        # Seed agent memory
        await backend.store(MemoryRecord(
            scope="agent", user_id=None, agent_profile="test-agent",
            category="lesson", predicate="learned", object="X",
            confidence=0.8, source="observed",
        ))

        injector = GroupAwareInjector(backend)
        block = await injector.inject_for_mentions(["ou_abc"], "test-agent")
        assert "Python" in block
        assert "## Agent 记忆" in block

    @pytest.mark.asyncio
    async def test_inject_multiple_mentions_privacy(self, backend):
        """多用户 @ → 记忆按人分组，不混淆。"""
        # User A
        await backend.store(MemoryRecord(
            scope="user", user_id="ou_aaa", agent_profile="test-agent",
            category="preference", predicate="prefers", object="Python_A",
            confidence=0.9, source="stated",
        ))
        # User B
        await backend.store(MemoryRecord(
            scope="user", user_id="ou_bbb", agent_profile="test-agent",
            category="preference", predicate="prefers", object="Python_B",
            confidence=0.9, source="stated",
        ))

        injector = GroupAwareInjector(backend)
        block = await injector.inject_for_mentions(
            ["ou_aaa", "ou_bbb"], "test-agent"
        )

        # A 的记忆存在
        assert "Python_A" in block
        # B 的记忆也存在
        assert "Python_B" in block
        # 各自独立分组（按 user_id 分组，各含各自记忆）
        assert "## 用户 ou_aaa 的记忆" in block
        assert "## 用户 ou_bbb 的记忆" in block

    @pytest.mark.asyncio
    async def test_inject_shared_only(self, backend):
        """shared_only 模式仅注入 Agent 记忆。"""
        await backend.store(MemoryRecord(
            scope="agent", user_id=None, agent_profile="test-agent",
            category="fact", predicate="knows", object="Y",
            confidence=0.8, source="observed",
        ))

        injector = GroupAwareInjector(backend)
        block = await injector.inject_shared_only("test-agent")
        assert "## Agent 记忆" in block
        assert "knows" in block

    @pytest.mark.asyncio
    async def test_group_injection_does_not_touch_last_accessed(self, backend):
        """#535：群聊注入是「看到」不是「被使用」—— 注入后 last_accessed 仍为 NULL.

        写手语义：读路径（``retrieve()``）不再自动 touch；使用计量只由
        ``memory_search`` 命中后的 ``touch_accessed`` 写入。
        """
        await backend.store(MemoryRecord(
            scope="user", user_id="ou_readonly", agent_profile="test-agent",
            category="preference", predicate="prefers", object="Python",
            confidence=0.9, source="stated",
        ))
        await backend.store(MemoryRecord(
            scope="agent", user_id=None, agent_profile="test-agent",
            category="lesson", predicate="learned", object="X",
            confidence=0.8, source="observed",
        ))

        block = await GroupAwareInjector(backend).inject_for_mentions(
            ["ou_readonly"], "test-agent",
        )
        assert "Python" in block and "## Agent 记忆" in block

        conn = sqlite3.connect(backend.db_path)
        try:
            touched = conn.execute(
                "SELECT COUNT(*) FROM memories WHERE last_accessed IS NOT NULL"
            ).fetchone()[0]
        finally:
            conn.close()
        assert touched == 0


# ═══════════════════════════════════════════════
# 7. ContextBuilder — 二次重构集成
# ═══════════════════════════════════════════════

class TestContextBuilderIntelligence:
    """ContextBuilder 重构集成测试。"""

    @pytest.mark.asyncio
    async def test_build_minimal(self, backend):
        """最小构建集成了 skill_index。"""
        builder = ContextBuilder(backend, skills_dir="/nonexistent")
        ctx = await builder.build(
            soul_md="You are a helper.",
            agent_profile="test",
        )
        assert isinstance(ctx, AgentContext)
        assert "You are a helper." in ctx.system_parts[0]

    @pytest.mark.asyncio
    async def test_build_with_skill_index(self, backend, tmp_path):
        """有技能目录时注入索引。"""
        skills_dir = tmp_path / "skills" / "test-skill"
        skills_dir.mkdir(parents=True)
        (skills_dir / "SKILL.md").write_text("""---
name: test-skill
version: 0.1.0
description: A test skill
type: capability
shepherd_category: capability
---
Body
""")

        builder = ContextBuilder(backend, skills_dir=str(tmp_path / "skills"))
        ctx = await builder.build(
            soul_md="soul", agent_profile="test",
        )
        # 应在某处包含技能索引（capability → enhancement zone）
        all_text = "\n".join(ctx.system_parts)
        assert "## 能力技能 · Capability Skills" in all_text
        assert "test-skill" in all_text

    @pytest.mark.asyncio
    async def test_build_loads_memories(self, backend):
        """私聊时注入用户记忆。"""
        await backend.store(MemoryRecord(
            scope="user", user_id="ou_test", agent_profile="test",
            category="preference", predicate="prefers", object="Rust",
            confidence=0.9, source="stated",
        ))

        builder = ContextBuilder(backend, skills_dir="")
        ctx = await builder.build(
            soul_md="soul", agent_profile="test", user_id="ou_test",
        )
        all_text = "\n".join(ctx.system_parts)
        assert "Rust" in all_text

    @pytest.mark.asyncio
    async def test_estimate_tokens(self, backend):
        """estimate_tokens 包含所有部分。"""
        builder = ContextBuilder(backend, skills_dir="")
        ctx = await builder.build(
            soul_md="x" * 100,
            agent_profile="test",
        )
        tokens = ctx.estimate_tokens()
        assert tokens > 0

    @pytest.mark.asyncio
    async def test_agents_md_injected_between_boundaries_and_zone2(self, backend):
        """``agents_md`` 注入在边界规则之后、Zone 2 分隔之前；不传则没有该段。

        位置即语义：团队规范是**身份层**（与 SOUL 同级），不是环境层 ——
        它必须落在边界规则之后、`Zone 2` 分隔之前（design/agents-md.md）。
        """
        builder = ContextBuilder(backend, skills_dir="")
        ctx = await builder.build(
            soul_md="soul",
            agent_profile="test",
            agents_md="## 团队规范 · AGENTS.md（instance）\n- 先读文档再动手",
        )
        parts = ctx.system_parts
        i_boundary = next(
            i for i, p in enumerate(parts) if "## 边界 · Boundaries（生产模式）" in p
        )
        i_agents = next(i for i, p in enumerate(parts) if "先读文档再动手" in p)
        i_zone2 = next(i for i, p in enumerate(parts) if "Zone 2: 你在什么环境" in p)
        assert i_boundary < i_agents < i_zone2

        # 不传 / 传空串 ⇒ 一个字节都不加（与"没有这份文件"完全等价）
        baseline = await builder.build(soul_md="soul", agent_profile="test")
        for empty in ("", "   "):
            plain = await builder.build(
                soul_md="soul", agent_profile="test", agents_md=empty,
            )
            assert "团队规范" not in "\n".join(plain.system_parts)
            assert plain.system_parts == baseline.system_parts

    @pytest.mark.asyncio
    async def test_zone2_carries_db_map(self, backend):
        """Zone 2 注入「数据库地图」：裸名 / 用途 / 数据目录 / 别用 terminal 直连（#282）.

        位置即语义：地图说的是「你现在在什么环境里」（数据目录 + 能查哪些库），
        故落在 Zone 2（Zone 2 分隔之后、Zone 3 分隔之前），且与
        ``tools/db_query.py::db_map_block`` 同源（同一份文本，不另抄一份）。
        """
        from shepherd.tools.db_query import DB_WHITELIST, db_map_block

        builder = ContextBuilder(backend, skills_dir="")
        ctx = await builder.build(soul_md="soul", agent_profile="test")
        parts = ctx.system_parts
        i_zone2 = next(i for i, p in enumerate(parts) if "Zone 2: 你在什么环境" in p)
        i_map = next(i for i, p in enumerate(parts) if "数据库地图 · DB map" in p)
        i_zone3 = next(i for i, p in enumerate(parts) if "Zone 3: 你要做什么" in p)
        assert i_zone2 < i_map < i_zone3

        block = parts[i_map]
        assert block == db_map_block()
        for name in sorted(DB_WHITELIST):
            assert f"`{name}`" in block, name
        assert 'db_query(db="<裸名>"' in block
        assert "不接受路径" in block
        assert "保护目录" in block and "审批卡" in block
