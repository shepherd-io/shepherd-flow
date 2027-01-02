"""消息加工管线: Gate + 容量管理 + 注入 + 压缩 + Token 预算 + Context Builder 测试."""

import pytest
import sqlite3
import os
import tempfile

from src.shepherd.context.budget import TokenBudget, BudgetSnapshot
from src.shepherd.context.injector import MemoryInjector
from src.shepherd.context.compressor import ContextCompressor, CompressionResult
from src.shepherd.context.builder import ContextBuilder, AgentContext
from src.shepherd.memory.gate import (
    MemoryGate, GateCandidate, GateResult, GATE_SYSTEM_PROMPT,
)
from src.shepherd.memory.capacity import CapacityManager
from src.shepherd.memory_backend import ImprintBackend, MemoryRecord


# ═══════════════════════════════════════════════
# Fixtures
# ═══════════════════════════════════════════════

@pytest.fixture
def tmp_db():
    """临时 SQLite 数据库（含完整 schema）。"""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    # 创建基础表
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scope TEXT NOT NULL,
            user_id TEXT,
            agent_profile TEXT NOT NULL,
            category TEXT NOT NULL,
            predicate TEXT NOT NULL,
            object TEXT NOT NULL,
            confidence REAL DEFAULT 0.5,
            source TEXT NOT NULL DEFAULT 'stated',
            evidence_count INTEGER DEFAULT 1,
            status TEXT DEFAULT 'active',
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
    conn.execute("""
        CREATE TABLE IF NOT EXISTS compression_archives (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            compression_id TEXT NOT NULL,
            turn_range TEXT NOT NULL,
            original_tokens INTEGER,
            compressed_tokens INTEGER,
            compression_ratio REAL,
            summary TEXT NOT NULL,
            original_message_ids TEXT,
            created_at TEXT DEFAULT (datetime('now', 'localtime'))
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS token_budget (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            snapshot_at TEXT DEFAULT (datetime('now', 'localtime')),
            total_budget INTEGER,
            system_tokens INTEGER,
            tool_defs_tokens INTEGER,
            dialogue_tokens INTEGER,
            memory_tokens INTEGER,
            skill_tokens INTEGER,
            buffer_tokens INTEGER,
            compression_triggered INTEGER DEFAULT 0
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


# ═══════════════════════════════════════════════
# TokenBudget
# ═══════════════════════════════════════════════

class TestTokenBudget:
    """Token 预算管理测试。"""

    def test_estimate_tokens_empty(self):
        assert TokenBudget.estimate_tokens("") == 1

    def test_estimate_tokens_english(self):
        # "hello world" = 11 chars → ceil(11/4) = 3（旧 len//4 = 2，向上取整差 1）
        assert TokenBudget.estimate_tokens("hello world") == 3

    def test_should_compress_below_threshold(self):
        budget = TokenBudget(context_limit=262144, threshold=0.50)
        # 小窗口（≤512 KiB）生效阈值 raise-only 上调到 0.70：
        # 触发点 = (262144 − 4096) × 0.70 = 180633（**不是** 131072，也不是旧的 0.75 值）
        assert budget.effective_threshold == 0.70
        assert budget.threshold_tokens == 180633
        assert budget.should_compress(180633) is False

    def test_should_compress_above_threshold(self):
        budget = TokenBudget(context_limit=262144, threshold=0.50)
        assert budget.should_compress(180634) is True

    def test_should_compress_disabled_never_fires(self):
        budget = TokenBudget(context_limit=262144, threshold=0.50, compression_enabled=False)
        assert budget.should_compress(262144 * 10) is False

    def test_can_add_skill_with_room(self):
        budget = TokenBudget(context_limit=262144)
        # 85% of 262144 = 222822；100000 + 5000 = 105000 < 222822
        assert budget.can_add_skill(100000, 5000) is True

    def test_can_add_skill_no_room(self):
        budget = TokenBudget(context_limit=262144)
        # 200000 + 30000 = 230000 > 222822
        assert budget.can_add_skill(200000, 30000) is False

    def test_cutting_priority_order(self):
        budget = TokenBudget(context_limit=262144)
        priority = budget.cutting_priority()
        assert priority[0] == "skill_documents"    # 最先裁剪
        assert priority[-1] == "recent_dialogue"    # 最后裁剪

    def test_build_snapshot_basic(self):
        budget = TokenBudget(context_limit=1000)
        snap = budget.build_snapshot(
            session_id="s_001",
            system_texts=["hello world " * 20],  # ~240 chars → ~60 tokens
            dialogue=[{"role": "user", "content": "hello" * 20}],  # ~100 chars → ~25 tokens
        )
        assert snap.session_id == "s_001"
        assert snap.total_budget == 1000
        assert snap.system_tokens > 0
        assert snap.dialogue_tokens > 0
        assert snap.buffer_tokens > 0
        # buffer = total - system - tool_defs - dialogue - memory - skills
        used = snap.system_tokens + snap.tool_defs_tokens + snap.dialogue_tokens + snap.memory_tokens + snap.skill_tokens
        assert snap.buffer_tokens == 1000 - used

    def test_build_snapshot_triggers_compression(self):
        budget = TokenBudget(context_limit=1000, threshold=0.10)  # low threshold
        big_text = "x" * 4000  # ~1000 tokens
        snap = budget.build_snapshot(
            session_id="s_002",
            system_texts=[big_text],
        )
        assert snap.compression_triggered is True


# ═══════════════════════════════════════════════
# ContextBuilder
# ═══════════════════════════════════════════════

class TestContextBuilder:
    """Context Builder 重构测试。"""

    @pytest.mark.asyncio
    async def test_build_minimal(self, backend):
        builder = ContextBuilder(backend)
        ctx = await builder.build(
            soul_md="You are a helpful assistant.",
            agent_profile="agent-a",
        )
        assert isinstance(ctx, AgentContext)
        assert len(ctx.system_parts) >= 1
        assert "You are a helpful assistant." in ctx.system_parts[0]

    @pytest.mark.asyncio
    async def test_build_with_tool_defs(self, backend):
        builder = ContextBuilder(backend)
        tools = [
            {"name": "read_file", "description": "Read a file"},
            {"name": "write_file", "description": "Write a file"},
        ]
        ctx = await builder.build(
            soul_md="soul",
            tool_defs=tools,
            agent_profile="test",
        )
        all_text = "\n".join(ctx.system_parts)
        assert "read_file" in all_text
        assert "write_file" in all_text

    @pytest.mark.asyncio
    async def test_build_with_history(self, backend):
        builder = ContextBuilder(backend)
        history = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi there"},
        ]
        ctx = await builder.build(
            soul_md="soul",
            history=history,
            agent_profile="test",
        )
        assert len(ctx.messages) == 2

    @pytest.mark.asyncio
    async def test_build_has_budget_snapshot(self, backend):
        # 窗口是模型属性 ⇒ 测试显式声明，不依赖兜底数字
        builder = ContextBuilder(backend, context_limit=262_144)
        ctx = await builder.build(
            soul_md="soul",
            agent_profile="test",
        )
        assert ctx.budget is not None
        assert ctx.budget.total_budget == 262_144

    @pytest.mark.asyncio
    async def test_build_with_memories(self, backend):
        # Seed some memories
        await backend.store(MemoryRecord(
            scope="user", user_id="ou_test", agent_profile="test",
            category="preference", predicate="prefers", object="Python",
            confidence=0.9, source="stated",
        ))
        await backend.store(MemoryRecord(
            scope="user", user_id="ou_test", agent_profile="test",
            category="fact", predicate="works_at", object="ACME Corp",
            confidence=0.8, source="stated",
        ))

        builder = ContextBuilder(backend)
        ctx = await builder.build(
            soul_md="soul",
            user_id="ou_test",
            agent_profile="test",
        )
        # 检查 system_parts 中是否有记忆注入块
        all_text = "\n".join(ctx.system_parts)
        assert "用户记忆" in all_text or "prefers" in all_text.lower()

    def test_estimate_tokens(self, backend):
        builder = ContextBuilder(backend)
        ctx = AgentContext()
        ctx.system_parts = ["hello world " * 50]  # ~600 chars → ~150 tokens
        tokens = ctx.estimate_tokens()
        assert tokens > 0
        assert tokens >= 100

    @pytest.mark.asyncio
    async def test_reasoning_policy_disabled_skips_compressor_and_rewrite(self, backend):
        """policy.enabled=False ⇒ 不调用 compressor、不改写 history（reasoning replay 保护）。"""
        from src.shepherd.context.window import compression_policy

        policy = compression_policy(
            {
                "model": {"default": "deepseek-flash"},
                "context": {"compression": {"preserve_reasoning_history": True}},
            },
            declared_paths=None,
        )
        assert policy.enabled is False

        async def _fake_llm(*_a, **_kw):  # pragma: no cover - 不应被调用
            raise AssertionError("compressor invoked while policy disabled")

        builder = ContextBuilder(backend, llm_callable=_fake_llm, compression=policy)
        calls = []

        class _ProbeCompressor:
            async def compress_with_relevance(self, messages, latest_message=""):
                calls.append(messages)
                raise AssertionError("compressor called")

        builder._compressor = _ProbeCompressor()
        history = [
            {"role": "user", "content": "x" * 4000},
            {"role": "assistant", "content": "y" * 4000},
        ] * 80
        ctx = await builder.build(
            soul_md="soul",
            history=history,
            agent_profile="test",
        )
        assert calls == []
        assert len(ctx.messages) == len(history)


# ═══════════════════════════════════════════════
# MemoryGate
# ═══════════════════════════════════════════════

class TestMemoryGateParse:
    """Gate 解析测试（不依赖 LLM）。"""

    def test_parse_single_valid_line(self):
        text = "prefers_language | Python | preference | 0.9"
        candidates = MemoryGate._parse_response(text)
        assert len(candidates) == 1
        assert candidates[0].predicate == "prefers_language"
        assert candidates[0].object == "Python"
        assert candidates[0].category == "preference"
        assert candidates[0].confidence == 0.9

    def test_parse_multiple_lines(self):
        text = (
            "prefers_language | Python | preference | 0.9\n"
            "dislikes | meetings | preference | 0.7\n"
            "works_at | ACME | fact | 0.85\n"
        )
        candidates = MemoryGate._parse_response(text)
        assert len(candidates) == 3

    def test_parse_filters_low_confidence(self):
        text = "prefers_language | Python | preference | 0.3"
        candidates = MemoryGate._parse_response(text)
        assert len(candidates) == 1  # Parser doesn't filter, Gate does

    def test_parse_invalid_confidence(self):
        text = "prefers_language | Python | preference | not_a_number"
        candidates = MemoryGate._parse_response(text)
        assert len(candidates) == 0

    def test_parse_invalid_category(self):
        text = "prefers_language | Python | emotion | 0.9"
        candidates = MemoryGate._parse_response(text)
        assert len(candidates) == 0

    def test_parse_confidence_out_of_range(self):
        text = "prefers_language | Python | preference | 1.5"
        candidates = MemoryGate._parse_response(text)
        assert len(candidates) == 0

    def test_parse_empty(self):
        assert MemoryGate._parse_response("") == []

    def test_parse_whitespace_only(self):
        assert MemoryGate._parse_response("   \n  \n  ") == []

    def test_parse_malformed_line(self):
        text = "just two | parts"
        candidates = MemoryGate._parse_response(text)
        assert len(candidates) == 0


class TestMemoryGateFormat:
    """Gate 对话格式化测试。"""

    def test_format_dialogue_basic(self):
        messages = [
            {"role": "user", "content": "I like Python"},
            {"role": "assistant", "content": "Python is great!"},
        ]
        result = MemoryGate._format_dialogue(messages)
        assert "[user]" in result
        assert "[assistant]" in result
        assert "I like Python" in result

    def test_format_dialogue_content_blocks(self):
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "hello"},
                ],
            },
        ]
        result = MemoryGate._format_dialogue(messages)
        assert "hello" in result


class TestMemoryGateExtract:
    """Gate 端到端提取测试（mock LLM）。"""

    @pytest.mark.asyncio
    async def test_extract_insufficient_messages(self, backend):
        async def mock_llm(messages, system=None):
            return ""

        gate = MemoryGate(mock_llm, backend)
        result = await gate.extract(
            session_id="s_001",
            messages=[{"role": "user", "content": "hi"}],
            profile_id="test",
            user_id="ou_test",
        )
        assert result.error is not None
        assert result.stored == 0

    @pytest.mark.asyncio
    async def test_extract_with_valid_response(self, backend):
        async def mock_llm(messages, system=None):
            return "prefers_language | Python | preference | 0.9"

        gate = MemoryGate(mock_llm, backend)
        result = await gate.extract(
            session_id="s_001",
            messages=[
                {"role": "user", "content": "I like Python"},
                {"role": "assistant", "content": "Python is great!"},
            ],
            profile_id="agent-a",
            user_id="ou_test",
        )
        assert result.stored == 1
        assert result.duplicates == 0

    @pytest.mark.asyncio
    async def test_extract_filters_low_confidence(self, backend):
        async def mock_llm(messages, system=None):
            return "prefers_language | Python | preference | 0.3"

        gate = MemoryGate(mock_llm, backend)
        result = await gate.extract(
            session_id="s_001",
            messages=[
                {"role": "user", "content": "I like Python"},
                {"role": "assistant", "content": "Python is great!"},
            ],
            profile_id="agent-a",
            user_id="ou_test",
        )
        assert result.filtered == 1
        assert result.stored == 0

    @pytest.mark.asyncio
    async def test_extract_deduplication(self, backend):
        """重复提取应递增 evidence_count 而非新增记录。"""
        # 先写入一条
        await backend.store(MemoryRecord(
            scope="user", user_id="ou_test", agent_profile="agent-a",
            category="preference", predicate="prefers_language", object="Python",
            confidence=0.9, source="stated",
        ))

        async def mock_llm(messages, system=None):
            return "prefers_language | Python | preference | 0.85"

        gate = MemoryGate(mock_llm, backend)
        result = await gate.extract(
            session_id="s_002",
            messages=[
                # 规则前置筛（零 LLM）要求会话至少两轮、且带显式信号才过门；
                # 本用例测的是「去重」，故补一轮记忆指令让会话过门。
                {"role": "user", "content": "记住：我一直用 Python"},
                {"role": "assistant", "content": "Noted!"},
                {"role": "user", "content": "I still like Python"},
                {"role": "assistant", "content": "Python is still great!"},
            ],
            profile_id="agent-a",
            user_id="ou_test",
        )
        assert result.duplicates == 1
        assert result.stored == 0

        # 验证 evidence_count 已递增
        existing = await backend.retrieve("ou_test", "user", limit=1)
        assert len(existing) == 1
        assert existing[0].evidence_count >= 2

    @pytest.mark.asyncio
    async def test_extract_llm_call_error(self, backend):
        async def mock_llm(messages, system=None):
            raise RuntimeError("LLM unavailable")

        gate = MemoryGate(mock_llm, backend)
        result = await gate.extract(
            session_id="s_003",
            messages=[
                {"role": "user", "content": "I like Python"},
                {"role": "assistant", "content": "Python is great!"},
            ],
            profile_id="agent-a",
            user_id="ou_test",
        )
        assert result.error is not None
        assert "LLM" in result.error or "unavailable" in result.error.lower()


# ═══════════════════════════════════════════════
# CapacityManager
# ═══════════════════════════════════════════════

class TestCapacityManager:
    """容量管理测试。"""

    @pytest.mark.asyncio
    async def test_no_eviction_below_threshold(self, backend):
        mgr = CapacityManager(backend, user_max=100)
        archived = await mgr.check_and_evict(user_id="ou_x", scope="user")
        assert archived == 0

    @pytest.mark.asyncio
    async def test_eviction_above_threshold(self, backend):
        """填满 90% 阈值以上 → 触发归档。"""
        mgr = CapacityManager(backend, user_max=10, overflow_fraction=0.3)

        # 插入 10 条记忆（达到上限）
        for i in range(10):
            await backend.store(MemoryRecord(
                scope="user", user_id="ou_busy", agent_profile="test",
                category="fact", predicate=f"item_{i}", object=f"object_{i}",
                confidence=0.5 + i * 0.04,  # 0.50, 0.54, 0.58, ...
            ))

        archived = await mgr.check_and_evict(user_id="ou_busy", scope="user")
        # 10 条 > 90% of 10 = 9 → 触发归档 overflow_fraction * 10 = 3
        assert archived > 0

    @pytest.mark.asyncio
    async def test_get_limit(self, backend):
        mgr = CapacityManager(backend, user_max=100, agent_max=50)
        assert mgr.get_limit("user") == 100
        assert mgr.get_limit("agent") == 50


# ═══════════════════════════════════════════════
# ContextCompressor
# ═══════════════════════════════════════════════

class TestContextCompressor:
    """上下文压缩测试。"""

    async def _mock_llm(self, messages, system=None):
        return "## Summary\nUser discussed Python preferences and project setup."

    @pytest.mark.asyncio
    async def test_compress_too_short(self):
        """少于 protected_recent_turns 轮 → 不压缩。"""
        comp = ContextCompressor(self._mock_llm, protected_recent_turns=5)
        # 只有 2 轮
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
        ]
        result = await comp.compress(messages)
        assert result.original_tokens == 0  # 太短不压缩
        assert "(too short" in result.summary

    @pytest.mark.asyncio
    async def test_compress_long_conversation(self):
        """长对话 → 压缩旧轮次，保留最近 N 轮。"""
        comp = ContextCompressor(self._mock_llm, protected_recent_turns=2)

        # 构建 8 轮对话
        messages = []
        for i in range(8):
            messages.append({"role": "user", "content": f"question {i}"})
            messages.append({"role": "assistant", "content": f"answer {i}"})

        result = await comp.compress(messages, session_id="s_001")
        assert isinstance(result, CompressionResult)
        assert result.compression_id.startswith("cmp_")
        assert result.original_tokens > 0
        assert result.compressed_tokens > 0
        assert result.compression_ratio > 0
        assert result.compression_ratio <= 1.0

    @pytest.mark.asyncio
    async def test_compress_returns_structured_result(self):
        comp = ContextCompressor(self._mock_llm, protected_recent_turns=1)
        messages = [
            {"role": "user", "content": "hello " * 20},
            {"role": "assistant", "content": "world " * 20},
            {"role": "user", "content": "how are you " * 20},
            {"role": "assistant", "content": "fine " * 20},
        ]
        result = await comp.compress(
            messages,
            session_id="s_002",
            turn_range=(1, 2),
            message_ids=[1, 2, 3, 4],
        )
        assert result.turn_range == "1-2"
        assert result.original_message_ids == [1, 2, 3, 4]
        assert "python" in result.summary.lower() or "summary" in result.summary.lower()


# ═══════════════════════════════════════════════
# MemoryInjector
# ═══════════════════════════════════════════════

class TestMemoryInjector:
    """记忆注入器测试。"""

    @pytest.mark.asyncio
    async def test_empty_injection(self, backend):
        injector = MemoryInjector(backend)
        block = await injector.build_injection("ou_nonexistent", "test")
        assert block == ""

    @pytest.mark.asyncio
    async def test_user_memories_injection(self, backend):
        await backend.store(MemoryRecord(
            scope="user", user_id="ou_test", agent_profile="test",
            category="preference", predicate="prefers", object="Python",
            confidence=0.9, source="stated",
        ))
        await backend.store(MemoryRecord(
            scope="user", user_id="ou_test", agent_profile="test",
            category="fact", predicate="works_at", object="ACME",
            confidence=0.8, source="stated",
        ))

        injector = MemoryInjector(backend)
        block = await injector.build_injection("ou_test", "test")
        assert "📝 短期记忆" in block
        assert "Python" in block
        assert "ACME" in block

    @pytest.mark.asyncio
    async def test_agent_memories_injection(self, backend):
        await backend.store(MemoryRecord(
            scope="agent", user_id=None, agent_profile="agent-a",
            category="lesson", predicate="learned", object="DeepSeek JSON mode unstable",
            confidence=0.7, source="observed",
        ))

        injector = MemoryInjector(backend)
        block = await injector.build_injection(None, "agent-a")
        assert "📝 短期记忆" in block
        assert "DeepSeek" in block

    @pytest.mark.asyncio
    async def test_mixed_injection(self, backend):
        """用户 + Agent 记忆同时注入。"""
        await backend.store(MemoryRecord(
            scope="user", user_id="ou_mixed", agent_profile="test",
            category="preference", predicate="likes", object="dark mode",
            confidence=0.9, source="stated",
        ))
        await backend.store(MemoryRecord(
            scope="agent", user_id=None, agent_profile="test",
            category="lesson", predicate="pitfall", object="wsl paths",
            confidence=0.6, source="observed",
        ))

        injector = MemoryInjector(backend)
        block = await injector.build_injection("ou_mixed", "test")
        assert "dark mode" in block
        assert "wsl paths" in block

    @pytest.mark.asyncio
    async def test_respects_limits(self, backend):
        """注入数量不超过配置限制。"""
        for i in range(10):
            await backend.store(MemoryRecord(
                scope="user", user_id="ou_limit", agent_profile="test",
                category="fact", predicate=f"item_{i}", object=f"val_{i}",
                confidence=0.5, source="stated",
            ))

        injector = MemoryInjector(backend)
        block = await injector.build_injection("ou_limit", "test")
        # 应该只注入 top-3
        lines = [l for l in block.split("\n") if l.startswith("- ") and ":" in l]
        assert len(lines) <= 3


# ═══════════════════════════════════════════════
# Integration smoke tests
# ═══════════════════════════════════════════════

class TestIntegration:
    """集成冒烟测试。"""

    @pytest.mark.asyncio
    async def test_gate_to_injector_flow(self, backend):
        """Gate 写入 → Injector 检索 → ContextBuilder 注入。"""
        async def mock_llm(messages, system=None):
            return "prefers | concise_responses | preference | 0.9"

        # 1. Gate 提取
        gate = MemoryGate(mock_llm, backend)
        result = await gate.extract(
            session_id="s_flow",
            messages=[
                {"role": "user", "content": "I prefer concise responses"},
                {"role": "assistant", "content": "Noted!"},
            ],
            profile_id="test",
            user_id="ou_flow",
        )
        assert result.stored == 1

        # 2. Builder 注入
        builder = ContextBuilder(backend)
        ctx = await builder.build(
            soul_md="You are helpful.",
            user_id="ou_flow",
            agent_profile="test",
        )
        all_text = "\n".join(ctx.system_parts)
        assert "concise_responses" in all_text

    @pytest.mark.asyncio
    async def test_capacity_then_gate(self, backend):
        """容量管理 + Gate 协同。"""
        mgr = CapacityManager(backend, user_max=5, overflow_fraction=0.4)

        # 填满 5 条
        for i in range(5):
            await backend.store(MemoryRecord(
                scope="user", user_id="ou_cap", agent_profile="test",
                category="fact", predicate=f"item_{i}", object=f"obj_{i}",
                confidence=0.5 + i * 0.1,
            ))

        # 容量检查 → 归档 2 条低置信度
        archived = await mgr.check_and_evict("ou_cap", "user")
        assert archived == 2  # 5 * 0.4 = 2

        # 剩余 3 条 active
        stats = await backend.stats("ou_cap")
        assert stats.active_count == 3
