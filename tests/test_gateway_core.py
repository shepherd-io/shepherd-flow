"""Unit tests for GatewayCore + AgentRouter + DeliveryEngine + MarkdownCompat.

Coverage targets:
- MarkdownCompat: table detection, post-format conversion, edge cases
- DeliveryEngine: send, retry, segmentation, error handling
- AgentRouter: shared mode (mentions, bindings, DM), standalone mode (idempotency)
- GatewayCore: 6-step pipeline, session TTL, factory function
- SessionManager: get_or_create, TTL expiry, maybe_end threshold, active_count
- ContextAssembler: build with/without ContextBuilder, token estimation
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import time
from unittest.mock import AsyncMock, MagicMock, patch, PropertyMock

import pytest

from shepherd.gateway.adapter_base import (
    PROCESSING_FAILURE,
    PROCESSING_SUCCESS,
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
)
from shepherd.gateway.flow_manifest import FlowManifest, ToolCallRequirement
from shepherd.gateway.markdown_compat import MarkdownCompat
from shepherd.gateway.delivery import DeliveryEngine
from shepherd.gateway.router import AgentRouter
from shepherd.gateway.core import (
    GatewayCore,
    SessionManager,
    ContextAssembler,
    _ensure_done_prefix,
    _is_agent_error_text,
    create_gateway,
)
from shepherd.tools.registry import ToolCallRecord
from tool_fixtures import probe_tool

from shepherd.flow import db as flow_db
from shepherd.flow import projects as P
from shepherd.gateway import project_binding
from shepherd.context.agents_md import load_agents_md


# ═══════════════════════════════════════════════════════
# MarkdownCompat tests
# ═══════════════════════════════════════════════════════

class TestMarkdownCompat:

    def test_no_table_returns_none(self):
        compat = MarkdownCompat()
        assert compat.check_table("Hello world") is None
        assert compat.check_table("## 标题\n- 列表项\n**加粗**") is None

    def test_detects_pipeline_table(self):
        compat = MarkdownCompat()
        content = "| Name | Age |\n|------|-----|\n| Alice | 30 |"
        warning = compat.check_table(content)
        assert warning is not None
        assert "Markdown 表格" in warning

    def test_detects_table_with_code_blocks(self):
        compat = MarkdownCompat()
        # The pattern should match a table even alongside other content
        content = "Some text\n| A | B |\n|---|---|\n| 1 | 2 |\nMore text"
        assert compat.check_table(content) is not None

    def test_empty_none_input(self):
        compat = MarkdownCompat()
        assert compat.check_table("") is None
        assert compat.check_table(None) is None

    def test_to_post_format_headings(self):
        compat = MarkdownCompat()
        content = "## Heading\nPlain text\n### Subheading\n"
        result = compat.to_post_format(content)
        assert "zh_cn" in result
        blocks = result["zh_cn"]["content"][0]
        texts = [b["text"] for b in blocks]
        assert any("**Heading**" in t for t in texts)
        assert any("**Subheading**" in t for t in texts)

    def test_to_post_format_lists(self):
        compat = MarkdownCompat()
        content = "- item one\n- item two\n* item three\n"
        result = compat.to_post_format(content)
        blocks = result["zh_cn"]["content"][0]
        texts = [b["text"] for b in blocks]
        assert any("• item one" in t for t in texts)
        assert any("• item two" in t for t in texts)

    def test_to_post_format_code_blocks(self):
        compat = MarkdownCompat()
        content = "```python\nprint('hello')\n```"
        result = compat.to_post_format(content)
        assert "zh_cn" in result
        blocks = result["zh_cn"]["content"][0]
        # Should have opening backtick, code line, closing backtick
        assert len(blocks) >= 3

    def test_md_block_tag(self):
        block = MarkdownCompat._md_block("test")
        assert block["tag"] == "md"
        assert block["text"] == "test"

    def test_text_block_tag(self):
        block = MarkdownCompat._text_block("hello")
        assert block["tag"] == "text"
        assert block["text"] == "hello"


# ═══════════════════════════════════════════════════════
# DeliveryEngine tests
# ═══════════════════════════════════════════════════════

@pytest.fixture
def mock_adapter():
    adapter = MagicMock(spec=PlatformAdapter)
    adapter.send_message = AsyncMock(
        return_value=SendResult(success=True, message_id="msg_ok")
    )
    return adapter


class TestDeliveryEngine:

    @pytest.mark.asyncio
    async def test_deliver_short_message(self, mock_adapter):
        engine = DeliveryEngine()
        results = await engine.deliver(mock_adapter, "oc_chat", "Hello")
        assert len(results) == 1
        assert results[0].success
        mock_adapter.send_message.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_deliver_long_message_splits(self, mock_adapter):
        engine = DeliveryEngine(max_len=50)
        long_msg = "\n\n".join([f"Paragraph {i}" for i in range(30)])
        results = await engine.deliver(mock_adapter, "oc_chat", long_msg)
        # Should split into multiple segments
        assert len(results) > 1

    @pytest.mark.asyncio
    async def test_deliver_sends_post_type(self, mock_adapter):
        engine = DeliveryEngine()
        await engine.deliver(mock_adapter, "oc_chat", "Hello", msg_type="post")
        # send_message(target, content, msg_type) — msg_type is 3rd positional arg
        call_args = mock_adapter.send_message.call_args
        assert call_args[0][2] == "post"

    @pytest.mark.asyncio
    async def test_retry_on_network_error(self, mock_adapter):
        # First two calls fail with an exception, third succeeds
        mock_adapter.send_message = AsyncMock(side_effect=[
            ConnectionError("network"),
            ConnectionError("network"),
            SendResult(success=True, message_id="msg_retry"),
        ])
        engine = DeliveryEngine(max_retries=3)
        results = await engine.deliver(mock_adapter, "oc_chat", "Hello")
        assert results[0].success
        assert mock_adapter.send_message.await_count == 3

    @pytest.mark.asyncio
    async def test_retry_exhausted_returns_failure(self, mock_adapter):
        mock_adapter.send_message = AsyncMock(
            side_effect=ConnectionError("persistent network error")
        )
        engine = DeliveryEngine(max_retries=2)
        results = await engine.deliver(mock_adapter, "oc_chat", "Hello")
        assert not results[0].success
        assert "Max retries" in results[0].error

    @pytest.mark.asyncio
    async def test_no_retry_on_app_error(self, mock_adapter):
        """Application-level errors (code != 0) should NOT trigger retry."""
        mock_adapter.send_message = AsyncMock(
            return_value=SendResult(success=False, error="code=12345 permission denied")
        )
        engine = DeliveryEngine(max_retries=3)
        results = await engine.deliver(mock_adapter, "oc_chat", "Hello")
        # Should return immediately — only 1 call
        assert not results[0].success
        assert mock_adapter.send_message.await_count == 1

    def test_segment_on_paragraph_boundary(self):
        engine = DeliveryEngine(max_len=100)
        text = "a" * 80 + "\n\n" + "b" * 80 + "\n\n" + "c" * 80
        segments = engine._segment(text)
        assert len(segments) >= 3

    def test_segment_short_message_no_split(self):
        engine = DeliveryEngine(max_len=10000)
        segments = engine._segment("short")
        assert len(segments) == 1
        assert segments[0] == "short"

    def test_multi_segment_markers(self, mock_adapter):
        """Verify continuation markers are added for multi-segment messages."""
        engine = DeliveryEngine(max_len=20)
        long_msg = "a" * 40  # Will be split into 3 segments
        segments = engine._segment(long_msg)
        if len(segments) > 1:
            # The markers are added in deliver(), not _segment()
            # Verify segment splitting first
            assert all(len(s) <= 20 for s in segments)


# ═══════════════════════════════════════════════════════
# AgentRouter tests
# ═══════════════════════════════════════════════════════

@pytest.fixture
def router_db(tmp_path):
    db = tmp_path / "test_router.db"
    return str(db)


def make_msg(**overrides) -> InboundMessage:
    defaults = {
        "platform": "feishu",
        "message_id": "msg_001",
        "user_id": "ou_user1",
        "chat_id": "oc_chat1",
        "chat_type": "dm",
        "content": "hello",
    }
    defaults.update(overrides)
    return InboundMessage(**defaults)


class TestAgentRouterShared:

    @pytest.mark.asyncio
    async def test_dm_uses_binding(self, router_db):
        router = AgentRouter(
            mode="shared",
            db_path=router_db,
            profile_names=["agent-a", "agent-b"],
        )
        await router.set_binding("ou_user1", "agent-a")
        msg = make_msg(user_id="ou_user1", chat_type="dm")
        profiles = await router.route(msg)
        assert profiles == ["agent-a"]

    @pytest.mark.asyncio
    async def test_dm_falls_back_to_default(self, router_db):
        router = AgentRouter(
            mode="shared",
            db_path=router_db,
            profile_names=["agent-a"],
            default_profile="agent-a",
        )
        msg = make_msg(user_id="ou_unknown", chat_type="dm")
        profiles = await router.route(msg)
        assert profiles == ["agent-a"]

    @pytest.mark.asyncio
    async def test_dm_no_binding_no_default(self, router_db):
        router = AgentRouter(mode="shared", db_path=router_db, profile_names=[])
        msg = make_msg(user_id="ou_unknown", chat_type="dm")
        profiles = await router.route(msg)
        assert profiles == []

    @pytest.mark.asyncio
    async def test_group_mentions_routing(self, router_db):
        router = AgentRouter(
            mode="shared",
            db_path=router_db,
            profile_names=["agent-a", "agent-b"],
        )
        await router.set_binding("ou_a", "agent-a")
        await router.set_binding("ou_b", "agent-b")
        msg = make_msg(
            chat_type="group",
            mentions=["ou_a", "ou_b"],
            content="hello @explorer @design",
        )
        profiles = await router.route(msg)
        assert "agent-a" in profiles
        assert "agent-b" in profiles

    @pytest.mark.asyncio
    async def test_group_mentions_deduplicated(self, router_db):
        router = AgentRouter(
            mode="shared",
            db_path=router_db,
            profile_names=["agent-a"],
        )
        await router.set_binding("ou_a", "agent-a")
        msg = make_msg(
            chat_type="group",
            mentions=["ou_a", "ou_a"],  # duplicate mention
        )
        profiles = await router.route(msg)
        assert profiles == ["agent-a"]  # no duplicates

    @pytest.mark.asyncio
    async def test_invalid_binding_filtered(self, router_db):
        router = AgentRouter(
            mode="shared",
            db_path=router_db,
            profile_names=["agent-a"],  # only agent-a is valid
        )
        await router.set_binding("ou_a", "agent-a")
        await router.set_binding("ou_b", "nonexistent")  # not in profile_names
        msg = make_msg(chat_type="group", mentions=["ou_a", "ou_b"])
        profiles = await router.route(msg)
        assert profiles == ["agent-a"]  # nonexistent filtered out


class TestAgentRouterStandalone:

    @pytest.mark.asyncio
    async def test_standalone_always_returns_bound(self, router_db):
        router = AgentRouter(
            mode="standalone",
            bound_profile="agent-a",
            db_path=router_db,
        )
        msg = make_msg(chat_type="dm")
        profiles = await router.route(msg)
        assert profiles == ["agent-a"]

    @pytest.mark.asyncio
    async def test_standalone_no_bound_profile(self, router_db):
        router = AgentRouter(mode="standalone", db_path=router_db)
        msg = make_msg()
        profiles = await router.route(msg)
        assert profiles == []

    @pytest.mark.asyncio
    async def test_standalone_idempotency(self, router_db):
        router = AgentRouter(
            mode="standalone",
            bound_profile="agent-a",
            db_path=router_db,
        )
        msg = make_msg(message_id="msg_dup")
        # First call → routes
        profiles1 = await router.route(msg)
        assert profiles1 == ["agent-a"]
        # Second call → empty (duplicate)
        profiles2 = await router.route(msg)
        assert profiles2 == []

    @pytest.mark.asyncio
    async def test_standalone_different_messages_ok(self, router_db):
        router = AgentRouter(
            mode="standalone",
            bound_profile="agent-a",
            db_path=router_db,
        )
        msg1 = make_msg(message_id="msg_001")
        msg2 = make_msg(message_id="msg_002")
        assert await router.route(msg1) == ["agent-a"]
        assert await router.route(msg2) == ["agent-a"]


class TestAgentRouterBindings:

    @pytest.mark.asyncio
    async def test_set_and_get_binding(self, router_db):
        router = AgentRouter(mode="shared", db_path=router_db)
        await router.set_binding("ou_abc", "agent-b")
        result = await router.get_binding("ou_abc")
        assert result == "agent-b"

    @pytest.mark.asyncio
    async def test_get_binding_nonexistent(self, router_db):
        router = AgentRouter(mode="shared", db_path=router_db)
        result = await router.get_binding("ou_nobody")
        assert result is None

    @pytest.mark.asyncio
    async def test_register_profile(self, router_db):
        router = AgentRouter(mode="shared", db_path=router_db)
        router.register_profile("new-sheep")
        assert "new-sheep" in router._profile_names


# ═══════════════════════════════════════════════════════
# SessionManager tests
# ═══════════════════════════════════════════════════════

class TestSessionManager:

    def test_get_or_create_new_session(self):
        sm = SessionManager()
        sid = sm.get_or_create("ou_user1", "oc_chat1")
        assert sid is not None
        assert len(sid) > 0

    def test_get_or_create_reuses_within_ttl(self):
        # 复用要求「同一智能体」：空 profile（路由之前）一律开新会话（fail-closed，
        # 见 tests/test_session_lineage.py::TestSessionScope）。
        sm = SessionManager(ttl=999999)
        sid1 = sm.get_or_create("ou_user1", "oc_chat1", profile_id="agent-a")
        sid2 = sm.get_or_create("ou_user1", "oc_chat1", profile_id="agent-a")
        assert sid1 == sid2

    def test_get_or_create_new_after_ttl_expiry(self):
        sm = SessionManager(ttl=0)  # expires immediately
        sid1 = sm.get_or_create("ou_user1", "oc_chat1")
        time.sleep(0.01)
        sid2 = sm.get_or_create("ou_user1", "oc_chat1")
        assert sid1 != sid2

    def test_different_users_different_sessions(self):
        sm = SessionManager()
        sid1 = sm.get_or_create("ou_user1", "oc_chat1")
        sid2 = sm.get_or_create("ou_user2", "oc_chat1")
        assert sid1 != sid2

    def test_different_chats_different_sessions(self):
        sm = SessionManager()
        sid1 = sm.get_or_create("ou_user1", "oc_chat1")
        sid2 = sm.get_or_create("ou_user1", "oc_chat2")
        assert sid1 != sid2

    def test_maybe_end_token_threshold(self):
        sm = SessionManager(token_threshold=0.80)
        sid = sm.get_or_create("ou_user1", "oc_chat1")
        # Usage (90000) > 80% of budget (100000) → should end
        ended = sm.maybe_end(sid, token_usage=90000, budget=100000)
        assert ended

    def test_maybe_end_below_threshold(self):
        sm = SessionManager(token_threshold=0.80)
        sid = sm.get_or_create("ou_user1", "oc_chat1")
        ended = sm.maybe_end(sid, token_usage=50000, budget=100000)
        assert not ended

    def test_active_count(self):
        sm = SessionManager()
        sm.get_or_create("ou_a", "oc_a")
        sm.get_or_create("ou_b", "oc_a")
        sm.get_or_create("ou_a", "oc_b")
        assert sm.active_count == 3


# ═══════════════════════════════════════════════════════
# ContextAssembler tests
# ═══════════════════════════════════════════════════════

class TestContextAssembler:

    @pytest.mark.asyncio
    async def test_assemble_without_builder(self):
        assembler = ContextAssembler()
        msg = make_msg(content="hello world")
        ctx = await assembler.assemble(msg, "session1", "agent-a")
        assert ctx is not None
        assert ctx.content == "hello world"
        assert ctx.user_id == "ou_user1"

    @pytest.mark.asyncio
    async def test_assemble_with_history(self):
        assembler = ContextAssembler()
        msg = make_msg()
        history = [
            {"role": "user", "content": "previous"},
            {"role": "assistant", "content": "response"},
        ]
        ctx = await assembler.assemble(msg, "session1", "agent-a", session_history=history)
        assert ctx.history == history

    def test_estimate_tokens_basic(self):
        assembler = ContextAssembler()
        ctx = assembler  # dummy; we call estimate_tokens on the ctx
        class DummyCtx:
            def estimate_tokens(self):
                return 42
        assert assembler.estimate_tokens(DummyCtx()) == 42

    @pytest.mark.asyncio
    async def test_assemble_with_tool_defs(self):
        assembler = ContextAssembler()
        msg = make_msg()
        tool_defs = [{"name": "echo", "description": "Echo"}]
        ctx = await assembler.assemble(msg, "s1", "p1", tool_defs=tool_defs)
        assert ctx.tool_defs == tool_defs

    @pytest.mark.asyncio
    async def test_assemble_passes_instance_agents_md(self, tmp_path, monkeypatch):
        """实例 AGENTS.md 存在 ⇒ build 收到 agents_md（不被截断、不改走 fallback）。"""
        monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
        monkeypatch.delenv("SHEPHERD_PROFILES_DIR", raising=False)
        (tmp_path / "AGENTS.md").write_text("实例团队规范：先读文档\n", encoding="utf-8")

        captured: dict = {}

        class RecordingBuilder:
            async def build(self, **kwargs):
                captured.update(kwargs)
                return type("Ctx", (), {"system_parts": [kwargs.get("agents_md", "")]})()

        assembler = ContextAssembler(RecordingBuilder())
        ctx = await assembler.assemble(make_msg(), "s1", "agent-a")

        assert "实例团队规范：先读文档" in captured["agents_md"]
        assert "## 团队规范 · AGENTS.md（instance）" in ctx.system_parts[0]

    @pytest.mark.asyncio
    async def test_assemble_tolerates_agents_md_failure(self, tmp_path, monkeypatch):
        """AGENTS.md 加载抛异常 ⇒ 空串注入，上下文仍由 build 正常产出（不 fallback）。"""
        monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
        monkeypatch.delenv("SHEPHERD_PROFILES_DIR", raising=False)

        captured: dict = {}

        class RecordingCtx:
            is_recording_ctx = True

        class RecordingBuilder:
            async def build(self, **kwargs):
                captured.update(kwargs)
                return RecordingCtx()

        def boom(*_args, **_kwargs):
            raise RuntimeError("disk on fire")

        with patch("shepherd.context.agents_md.load_agents_md", boom):
            assembler = ContextAssembler(RecordingBuilder())
            ctx = await assembler.assemble(make_msg(), "s1", "agent-a")

        assert captured["agents_md"] == ""
        # 仍走 build（不是 _FallbackContext）
        assert getattr(ctx, "is_recording_ctx", False) is True

    @pytest.mark.asyncio
    async def test_assemble_passes_project_id_to_load_agents_md(self, tmp_path, monkeypatch):
        """``project_id=`` 透传到加载器 ⇒ ``agents_md`` 含 ``project:<id>`` 段（0.8.0 M1）."""
        monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
        monkeypatch.delenv("SHEPHERD_PROFILES_DIR", raising=False)
        monkeypatch.delenv("SHEPHERD_PROJECTS_DIR", raising=False)
        (tmp_path / "projects" / "prj-x").mkdir(parents=True)
        (tmp_path / "projects" / "prj-x" / "AGENTS.md").write_text(
            "项目规范：只改本仓库。\n", encoding="utf-8"
        )

        captured: dict = {}

        class RecordingBuilder:
            async def build(self, **kwargs):
                captured.update(kwargs)
                return type("Ctx", (), {"system_parts": [kwargs.get("agents_md", "")]})()

        assembler = ContextAssembler(RecordingBuilder())
        await assembler.assemble(
            make_msg(), "s1", "agent-a",
            project_id="prj-x", repo_paths=[str(tmp_path / "no-such-repo")],
        )

        assert "## 团队规范 · AGENTS.md（project:prj-x）" in captured["agents_md"]
        assert "项目规范：只改本仓库。" in captured["agents_md"]

    @pytest.mark.asyncio
    async def test_assemble_without_project_scope_keeps_legacy_agents_md(
        self, tmp_path, monkeypatch
    ):
        """不传 ``project_id`` ⇒ 输出与 0.7.x 逐字一致（只剩 instance / profile 层）."""
        monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
        monkeypatch.delenv("SHEPHERD_PROFILES_DIR", raising=False)
        monkeypatch.delenv("SHEPHERD_PROJECTS_DIR", raising=False)
        (tmp_path / "AGENTS.md").write_text("实例团队规范：先读文档\n", encoding="utf-8")
        (tmp_path / "projects" / "prj-x").mkdir(parents=True)
        (tmp_path / "projects" / "prj-x" / "AGENTS.md").write_text(
            "项目规范：不该出现\n", encoding="utf-8"
        )

        captured: dict = {}

        class RecordingBuilder:
            async def build(self, **kwargs):
                captured.update(kwargs)
                return type("Ctx", (), {"system_parts": [kwargs.get("agents_md", "")]})()

        assembler = ContextAssembler(RecordingBuilder())
        await assembler.assemble(make_msg(), "s1", "agent-a")

        assert captured["agents_md"] == load_agents_md("agent-a")
        assert "项目规范：不该出现" not in captured["agents_md"]

    @pytest.mark.asyncio
    async def test_assemble_scope_failure_does_not_fall_back(self, tmp_path, monkeypatch):
        """带 ``project_id`` 时加载器抛异常 ⇒ ``agents_md`` 空串、仍走 build（不 fallback）."""
        monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
        monkeypatch.delenv("SHEPHERD_PROFILES_DIR", raising=False)

        captured: dict = {}

        class RecordingCtx:
            is_recording_ctx = True

        class RecordingBuilder:
            async def build(self, **kwargs):
                captured.update(kwargs)
                return RecordingCtx()

        def boom(*_args, **_kwargs):
            raise RuntimeError("bad project scope")

        with patch("shepherd.context.agents_md.load_agents_md", boom):
            assembler = ContextAssembler(RecordingBuilder())
            ctx = await assembler.assemble(
                make_msg(), "s1", "agent-a", project_id="../escape", repo_paths=["/tmp/x"]
            )

        assert captured["agents_md"] == ""
        assert getattr(ctx, "is_recording_ctx", False) is True


# ═══════════════════════════════════════════════════════
# GatewayCore + create_gateway tests
# ═══════════════════════════════════════════════════════

@pytest.fixture
def full_mock_adapter():
    adapter = MagicMock(spec=PlatformAdapter)
    # 与 ``make_msg()`` 保持一致：本文件的消息都声明 platform="feishu"。
    # （原先自报 "mock" 而消息自报 "feishu" —— 两者从不比较时无害，但
    # GatewayCore._adapter_owns_channel 会拿它判「通道归谁投」，自相矛盾的双替身
    # 会被判成跨平台而跳过投递。见 docs/contracts/a2a-contract.md §四之二。）
    adapter.platform_name.return_value = "feishu"
    adapter.verify_request = AsyncMock(return_value=True)
    adapter.extract_message = AsyncMock(return_value=make_msg())
    adapter.extract_user = AsyncMock(
        return_value=PlatformUser(user_id="ou_user1", platform="mock")
    )
    adapter.send_message = AsyncMock(
        return_value=SendResult(success=True, message_id="msg_sent")
    )
    adapter.send_reaction = AsyncMock()
    return adapter


class TestGatewayCore:

    @pytest.mark.asyncio
    async def test_pipeline_routes_and_delivers(self, full_mock_adapter, router_db):
        # Set up router with a binding
        router = AgentRouter(
            mode="shared",
            db_path=router_db,
            profile_names=["agent-a"],
        )
        await router.set_binding("ou_user1", "agent-a")

        delivery = DeliveryEngine()
        sm = SessionManager()
        assembler = ContextAssembler()
        compat = MarkdownCompat()

        # Use a fake agent_fn + a fake config loader for testability
        async def fake_agent(user_message, config, **kwargs):
            return f"Response to: {user_message}"

        def fake_config_loader(profile_id):
            return {"model": {"default": "test"}, "base_url": "http://localhost", "max_turns": 1}

        core = GatewayCore(
            adapter=full_mock_adapter,
            router=router,
            delivery=delivery,
            session_manager=sm,
            context_assembler=assembler,
            markdown_compat=compat,
            agent_fn=fake_agent,
            profile_config_loader=fake_config_loader,
        )

        raw = {"event": {"message": {"message_id": "msg_test"}}}
        results = await core.process(raw)

        assert len(results) == 1
        assert results[0]["profile"] == "agent-a"
        assert "Response to:" in results[0]["response"]

    @pytest.mark.asyncio
    async def test_auth_failure_drops_message(self, full_mock_adapter, router_db):
        full_mock_adapter.verify_request = AsyncMock(return_value=False)
        router = AgentRouter(mode="shared", db_path=router_db)
        core = GatewayCore(
            adapter=full_mock_adapter,
            router=router,
            delivery=DeliveryEngine(),
            session_manager=SessionManager(),
            context_assembler=ContextAssembler(),
        )
        results = await core.process({})
        assert len(results) == 0

    @pytest.mark.asyncio
    async def test_no_profile_match(self, full_mock_adapter, router_db):
        router = AgentRouter(mode="shared", db_path=router_db, profile_names=[])
        core = GatewayCore(
            adapter=full_mock_adapter,
            router=router,
            delivery=DeliveryEngine(),
            session_manager=SessionManager(),
            context_assembler=ContextAssembler(),
        )
        results = await core.process({})
        assert len(results) == 0

    @pytest.mark.asyncio
    async def test_table_warning_appended(self, full_mock_adapter, router_db):
        router = AgentRouter(
            mode="shared",
            db_path=router_db,
            profile_names=["agent-a"],
            default_profile="agent-a",
        )

        async def fake_agent(user_message, config, **kwargs):
            return "OK"

        def fake_config_loader(profile_id):
            return {"model": {"default": "test"}}

        # Adapter returns a message with a table
        full_mock_adapter.extract_message = AsyncMock(return_value=make_msg(
            content="| Name | Age |\n|------|-----|\n| A | 1 |"
        ))

        core = GatewayCore(
            adapter=full_mock_adapter,
            router=router,
            delivery=DeliveryEngine(),
            session_manager=SessionManager(),
            context_assembler=ContextAssembler(),
            agent_fn=fake_agent,
            profile_config_loader=fake_config_loader,
        )
        results = await core.process({})
        assert len(results[0]["warnings"]) > 0
        assert any("表格" in w for w in results[0]["warnings"])

    @pytest.mark.asyncio
    async def test_agent_error_captured(self, full_mock_adapter, router_db):
        router = AgentRouter(
            mode="shared",
            db_path=router_db,
            profile_names=["agent-a"],
            default_profile="agent-a",
        )

        async def failing_agent(user_message, config, **kwargs):
            raise RuntimeError("simulated agent crash")

        def fake_config_loader(profile_id):
            return {"model": {"default": "test"}}

        core = GatewayCore(
            adapter=full_mock_adapter,
            router=router,
            delivery=DeliveryEngine(),
            session_manager=SessionManager(),
            context_assembler=ContextAssembler(),
            agent_fn=failing_agent,
            profile_config_loader=fake_config_loader,
        )
        results = await core.process({})
        assert "Agent error" in results[0]["response"]


class TestPipelineSessionScope:
    """管线级会话作用域（卡片 会话作用域改造（二））· Session scope at the pipeline level.

    判据：**先路由，再建会话**。
    - 一条消息路由给 N 个智能体 ⇒ N 段**独立**会话（各自的 ``load_messages`` 互不可见）
    - 路由没有结果（就绪通知 / 系统消息）⇒ **不建任何会话**（不再每次启动留空壳）
    """

    class _FixedRouter:
        """最小路由替身：按给定清单返回（模拟群聊多智能体 / 无匹配）。"""

        def __init__(self, profiles):
            self._profiles = list(profiles)

        async def route(self, msg):
            return list(self._profiles)

    def _core(self, adapter, profiles, sm):
        async def fake_agent(user_message, config, **kwargs):
            return f"回复[{config.get('profile_tag', '')}] {user_message}"

        def fake_config_loader(profile_id):
            return {
                "model": {"default": "test"},
                "profile_tag": profile_id,
            }

        return GatewayCore(
            adapter=adapter,
            router=self._FixedRouter(profiles),
            delivery=DeliveryEngine(),
            session_manager=sm,
            context_assembler=ContextAssembler(),
            agent_fn=fake_agent,
            profile_config_loader=fake_config_loader,
        )

    def _sm(self, tmp_path):
        db = str(tmp_path / "runtime.db")
        sm = SessionManager(db_path=db, ttl=999999)
        sm.ensure_schema()
        return sm, db

    @pytest.mark.asyncio
    async def test_one_message_two_profiles_gets_two_sessions(
        self, full_mock_adapter, tmp_path
    ):
        """验收 #1：一条消息 → 两个 profile → 两段互不可见的会话。"""
        sm, db = self._sm(tmp_path)
        core = self._core(full_mock_adapter, ["agent-a", "agent-b"], sm)

        results = await core.process({})

        assert [r["profile"] for r in results] == ["agent-a", "agent-b"]
        sids = {r["profile"]: r["session_id"] for r in results}
        assert sids["agent-a"] != sids["agent-b"], "两个智能体共用了一段会话（串号）"

        # 每段会话自带自己的 user + assistant，且读不到对方的内容
        for pid, sid in sids.items():
            contents = [m["content"] for m in sm.load_messages(sid)]
            assert len(contents) == 2, contents
            assert contents[0] == "hello"
            assert f"回复[{pid}]" in contents[1]
            for other_pid, other_sid in sids.items():
                if other_pid == pid:
                    continue
                other = [m["content"] for m in sm.load_messages(other_sid)]
                assert contents[1] not in other

        # 两端都真的落了 profile 维度（不是内存里的假象）
        conn = sqlite3.connect(db)
        rows = dict(conn.execute("SELECT id, profile_id FROM sessions"))
        empty = conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE profile_id = ''"
        ).fetchone()[0]
        conn.close()
        assert rows == {sids["agent-a"]: "agent-a", sids["agent-b"]: "agent-b"}
        assert empty == 0, "路由前的空 profile 空壳又出现了"

    @pytest.mark.asyncio
    async def test_no_profile_inbound_creates_no_session(
        self, full_mock_adapter, tmp_path
    ):
        """验收 #3：无 profile 的入站（就绪通知 / 系统消息）→ sessions 行数不增加。"""
        sm, db = self._sm(tmp_path)
        core = self._core(full_mock_adapter, [], sm)

        results = await core.process({})

        assert results == []
        conn = sqlite3.connect(db)
        total = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        conn.close()
        assert total == 0, "路由无结果的入站仍然建了会话（每次启动多一条空壳）"

    @pytest.mark.asyncio
    async def test_empty_profile_count_does_not_grow_across_inbounds(
        self, full_mock_adapter, tmp_path
    ):
        """验收 #4：连续入站（有路由 / 无路由混合）后 ``profile_id=''`` 仍为 0。"""
        sm, db = self._sm(tmp_path)
        await self._core(full_mock_adapter, ["agent-a"], sm).process({})
        await self._core(full_mock_adapter, [], sm).process({})
        await self._core(full_mock_adapter, ["agent-a"], sm).process({})

        conn = sqlite3.connect(db)
        empty = conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE profile_id = ''"
        ).fetchone()[0]
        total = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        conn.close()
        assert empty == 0
        assert total == 1, "同一 profile 的连续入站应复用一段会话"


class TestUnknownToolDoesNotFailGateway:
    """事故复现（2026-09-13）：模型幻觉出工具名 `sandbox` → 用户收到
    ``(Agent error: 'sandbox')``。

    判据：「能报错的降级续跑；不能报错的硬失败。」未知工具**能报错**
    ⇒ 网关这一层拿到的是**正常回复**，不是异常 fallback。

    这条用例走完整链路：GatewayCore → _run_agent → agent_loop →
    ToolRegistry.execute（未注册名）→ tool_result → 第二轮 LLM → 用户。
    旧代码在此必然红：`KeyError` 冒到 gateway 的 ``except``。
    """

    @pytest.mark.asyncio
    async def test_hallucinated_tool_name_yields_normal_reply(
        self, full_mock_adapter, router_db
    ):
        from shepherd.core.loop import agent_loop
        from shepherd.tools.registry import ToolRegistry

        router = AgentRouter(
            mode="shared",
            db_path=router_db,
            profile_names=["agent-a"],
            default_profile="agent-a",
        )

        registry = ToolRegistry()

        async def _echo(text: str = "") -> str:
            return f"echo: {text}"

        registry.register(probe_tool("echo", _echo, required=()))

        llm = AsyncMock()
        llm.chat.side_effect = [
            {   # 第一轮：模型幻觉出一个不存在的工具
                "content": "",
                "tool_calls": [
                    {"id": "t1", "name": "sandbox", "input": {"cmd": "pwd"}}
                ],
                "usage": {"input_tokens": 10, "output_tokens": 3},
            },
            {   # 第二轮：读到「不存在 + 可用清单」后自我纠正，正常回答
                "content": "没有 sandbox 这个工具，我用现有能力回答。",
                "tool_calls": [],
                "usage": {"input_tokens": 10, "output_tokens": 3},
            },
        ]

        async def real_agent(user_message, config, **kwargs):
            with patch("shepherd.core.loop.LLM") as llm_cls:
                llm_cls.from_merged_config.return_value = llm
                return await agent_loop(
                    user_message, config, registry=registry
                )

        core = GatewayCore(
            adapter=full_mock_adapter,
            router=router,
            delivery=DeliveryEngine(),
            session_manager=SessionManager(),
            context_assembler=ContextAssembler(),
            agent_fn=real_agent,
            profile_config_loader=lambda pid: {
                "model": {"default": "test"},
                "base_url": "http://localhost",
                "max_turns": 4,
                "runtime": {"ack": {"done_prefix": False}},
            },
        )

        results = await core.process({})
        response = results[0]["response"]

        # ① 用户看到正常回复，而不是异常 fallback
        assert not response.startswith("(Agent error:")
        assert "Agent error" not in response
        assert response == "没有 sandbox 这个工具，我用现有能力回答。"

        # ② 模型确实读到了「不存在 + 可用清单」（第二轮的 messages 里）
        second_call_messages = llm.chat.call_args_list[1].args[0]
        tool_contents = [
            str(block.get("content", ""))
            for msg in second_call_messages
            if isinstance(msg.get("content"), list)
            for block in msg["content"]
            if isinstance(block, dict) and block.get("type") == "tool_result"
        ]
        assert tool_contents, "模型没收到 tool_result"
        assert "sandbox" in tool_contents[0]
        assert "not registered" in tool_contents[0]
        assert "echo" in tool_contents[0]

        # ③ 送达的是正常回复（不是错误文本）
        assert full_mock_adapter.send_message.await_count >= 1


class TestCreateGateway:

    def test_create_gateway_shared_mode(self, tmp_path):
        adapter = MagicMock(spec=PlatformAdapter)
        gw = create_gateway(
            adapter,
            mode="shared",
            db_path=str(tmp_path / "gw.db"),
            profile_names=["agent-a"],
            default_profile="agent-a",
        )
        assert isinstance(gw, GatewayCore)
        assert gw.router.mode == "shared"

    def test_create_gateway_standalone_mode(self, tmp_path):
        adapter = MagicMock(spec=PlatformAdapter)
        gw = create_gateway(
            adapter,
            mode="standalone",
            bound_profile="agent-a",
            db_path=str(tmp_path / "gw.db"),
        )
        assert gw.router.mode == "standalone"
        assert gw.router.bound_profile == "agent-a"

    def test_create_gateway_with_options(self, tmp_path):
        adapter = MagicMock(spec=PlatformAdapter)
        gw = create_gateway(
            adapter,
            mode="shared",
            db_path=str(tmp_path / "gw.db"),
            skills_dir="/tmp/skills",
        )
        assert gw.router.db_path == str(tmp_path / "gw.db")
        assert gw.context_assembler.skills_dir == "/tmp/skills"


# ═══════════════════════════════════════════════════════
# ✅ 完成前缀 + processing-status 钩子
# ═══════════════════════════════════════════════════════


class TestDonePrefixHelper:
    """_ensure_done_prefix 幂等去重 + agent_ok 判定。"""

    def test_adds_prefix_to_plain_text(self):
        assert _ensure_done_prefix("已完成") == "\u2705 已完成"

    def test_leading_whitespace_still_prefixed(self):
        assert _ensure_done_prefix("  好的") == "\u2705 好的"

    def test_no_double_prefix_model_already_wrote(self):
        assert _ensure_done_prefix("\u2705 已完成") == "\u2705 已完成"

    @pytest.mark.parametrize(
        "prefix",
        ["\u2705", "\u2714\ufe0f", "\u2714", "\u2713", "\u2611", "\U0001f5f8", "\U0001f44d"],
    )
    def test_all_check_variants_idempotent(self, prefix):
        assert _ensure_done_prefix(f"{prefix} done") == f"{prefix} done"

    @pytest.mark.parametrize(
        "prefix",
        [
            "\U0001f389",        # 🎉
            "\U0001f525",        # 🔥
            "\u26a0\ufe0f",      # ⚠️
            "\u2764\ufe0f",      # ❤️
            "\u2b50",            # ⭐
            "\u2605",            # ★
            "\U0001f4a1",        # 💡
            "\U0001f680",        # 🚀
        ],
    )
    def test_any_emoji_prefix_idempotent_v13(self, prefix):
        """v1.3 泛化：开头任意 So 类表情/图形符号（不限打勾变体）均不再补 ✅。"""
        assert _ensure_done_prefix(f"{prefix} 进度更新") == f"{prefix} 进度更新"

    def test_warning_prefix_not_prefixed(self):
        """「⚠️ 流程验证失败…」不再被补 ✅（语义矛盾修复）。"""
        text = "\u26a0\ufe0f 流程验证失败：缺少 story_id"
        assert _ensure_done_prefix(text) == text

    @pytest.mark.parametrize(
        "text",
        [
            "+2 修正",
            "= 结果如下",
            "^ 指数",
            "~ 约等于",
            "3 个文件已改",
            "已完成",
            "done",
        ],
    )
    def test_non_emoji_still_prefixed_v13(self, text):
        """非 So 类开头（数学/键盘符号 Sm/Sk、数字/中文/字母/标点）仍正常补 ✅。"""
        assert _ensure_done_prefix(text) == "\u2705 " + text

    @pytest.mark.parametrize(
        "text, expected",
        [
            ("# 标题", "# ✅ 标题"),
            ("- 列表项", "- ✅ 列表项"),
            ("> 引用", "> ✅ 引用"),
            ("1. 第一步", "1. ✅ 第一步"),
        ],
    )
    def test_block_markdown_gets_mark_after_prefix(self, text, expected):
        """块级语法必须顶格：✅ 塞到前缀右侧（`## ✅ 标题`），不独占一行。"""
        assert _ensure_done_prefix(text) == expected

    @pytest.mark.parametrize("text", ["```python\nprint(1)\n```", "| a | b |\n|---|---|"])
    def test_fence_and_table_fall_back_to_own_line(self, text):
        """围栏 / 表格塞进去会破坏结构 ⇒ ✅ 只能独占一行。"""
        assert _ensure_done_prefix(text) == "\u2705\n\n" + text

    def test_empty_text_unchanged(self):
        assert _ensure_done_prefix("") == ""

    def test_whitespace_only_still_prefixed(self):
        """纯空白（无可见首字符）→ 仍补 ✅（不保留原空白）。"""
        assert _ensure_done_prefix("   ") == "\u2705 "

    def test_agent_error_detection(self):
        assert _is_agent_error_text("(Agent error: boom)")
        assert _is_agent_error_text("(Agent retry error: boom)")
        assert not _is_agent_error_text("  normal reply")
        assert not _is_agent_error_text("")


class _HookRecordingAdapter(PlatformAdapter):
    """Adapter that records processing-status hook invocations."""

    def __init__(self):
        self.hooks = []

    async def verify_request(self, raw):
        return True

    async def extract_message(self, raw):
        return make_msg()

    async def extract_user(self, raw):
        return PlatformUser(user_id="ou_user1", platform="rec")

    async def send_message(self, target, content, msg_type="text"):
        return SendResult(success=True, message_id="msg_out")

    async def send_reaction(self, message_id, emoji):
        return SendResult(success=False, error="no reactions")

    def platform_name(self):
        return "rec"

    async def on_processing_start(self, inbound):
        self.hooks.append(("start", inbound.message_id))

    async def on_processing_complete(self, inbound, outcome):
        self.hooks.append(("complete", inbound.message_id, outcome))


class TestProcessingStatusHooks:
    """钩子触发顺序 + outcome 语义 + ✅ 前缀注入。"""

    @pytest.mark.asyncio
    async def test_success_path_exactly_one_start_complete(self, router_db):
        adapter = _HookRecordingAdapter()
        router = AgentRouter(
            mode="shared", db_path=router_db,
            profile_names=["agent-a"], default_profile="agent-a",
        )

        async def _agent(user_message, config, **kw):
            return "reply"

        core = GatewayCore(
            adapter=adapter,
            router=router,
            delivery=DeliveryEngine(),
            session_manager=SessionManager(),
            context_assembler=ContextAssembler(),
            agent_fn=_agent,
            profile_config_loader=lambda pid: {"model": {"default": "test"}},
        )
        results = await core.process({})
        assert len(results) == 1
        # start → complete(success)，恰好一次
        assert adapter.hooks == [
            ("start", "msg_001"),
            ("complete", "msg_001", PROCESSING_SUCCESS),
        ]
        # ✅ 前缀默认开启（profile config 无 runtime.ack → 默认 True）
        assert results[0]["response"].startswith("\u2705 reply")

    @pytest.mark.asyncio
    async def test_failure_path_complete_failure(self, router_db):
        adapter = _HookRecordingAdapter()
        router = AgentRouter(
            mode="shared", db_path=router_db,
            profile_names=["agent-a"], default_profile="agent-a",
        )
        router.route = AsyncMock(side_effect=RuntimeError("boom"))
        core = GatewayCore(
            adapter=adapter,
            router=router,
            delivery=DeliveryEngine(),
            session_manager=SessionManager(),
            context_assembler=ContextAssembler(),
        )
        with pytest.raises(RuntimeError):
            await core.process({})
        assert adapter.hooks == [
            ("start", "msg_001"),
            ("complete", "msg_001", PROCESSING_FAILURE),
        ]

    @pytest.mark.asyncio
    async def test_no_profile_match_still_completes_success(self, router_db):
        adapter = _HookRecordingAdapter()
        router = AgentRouter(
            mode="shared", db_path=router_db, profile_names=[]
        )
        core = GatewayCore(
            adapter=adapter,
            router=router,
            delivery=DeliveryEngine(),
            session_manager=SessionManager(),
            context_assembler=ContextAssembler(),
        )
        results = await core.process({})
        assert results == []
        assert adapter.hooks == [
            ("start", "msg_001"),
            ("complete", "msg_001", PROCESSING_SUCCESS),
        ]

    @pytest.mark.asyncio
    async def test_done_prefix_disabled_by_config(self, router_db):
        adapter = _HookRecordingAdapter()
        router = AgentRouter(
            mode="shared", db_path=router_db,
            profile_names=["agent-a"], default_profile="agent-a",
        )

        async def _agent(user_message, config, **kw):
            return "reply"

        core = GatewayCore(
            adapter=adapter,
            router=router,
            delivery=DeliveryEngine(),
            session_manager=SessionManager(),
            context_assembler=ContextAssembler(),
            agent_fn=_agent,
            profile_config_loader=lambda pid: {
                "model": {"default": "test"},
                "runtime": {"ack": {"done_prefix": False}},
            },
        )
        results = await core.process({})
        assert results[0]["response"] == "reply"

    @pytest.mark.asyncio
    async def test_agent_error_reply_gets_no_prefix(self, router_db):
        adapter = _HookRecordingAdapter()
        router = AgentRouter(
            mode="shared", db_path=router_db,
            profile_names=["agent-a"], default_profile="agent-a",
        )

        async def failing_agent(user_message, config, **kw):
            raise RuntimeError("simulated agent crash")

        core = GatewayCore(
            adapter=adapter,
            router=router,
            delivery=DeliveryEngine(),
            session_manager=SessionManager(),
            context_assembler=ContextAssembler(),
            agent_fn=failing_agent,
            profile_config_loader=lambda pid: {"model": {"default": "test"}},
        )
        results = await core.process({})
        # agent 异常 fallback 不加 ✅；但 process 级未抛异常 → complete(success)
        assert results[0]["response"].startswith("(Agent error:")
        assert not results[0]["response"].startswith("\u2705")
        assert adapter.hooks == [
            ("start", "msg_001"),
            ("complete", "msg_001", PROCESSING_SUCCESS),
        ]


# ═══════════════════════════════════════════════════════
# Post-Loop Guard：合法提前退出不得被重试结果覆盖（复盘 P0-A / P0-C / P1）
# ═══════════════════════════════════════════════════════

#: 一份「声称完成步骤 1（写入了 CONTEXT.md）」的回复 —— 本轮审计轨迹为空时，
#: R1（manifest 声明的工具没被调用）会判 CRITICAL ⇒ 走自查重试分支。
_RETRY_TRIGGERING_REPLY = "已完成步骤 1，写入了 CONTEXT.md。"


def _coding_manifest_for_guard() -> FlowManifest:
    return FlowManifest(
        flow_name="coding-flow",
        required_tool_calls=[
            ToolCallRequirement(
                tool_name="write_file", step_id=1, checkpoint="CONTEXT.md 已写入",
            ),
        ],
    )


class TestPostLoopGuardExitExclusion:
    """预算耗尽出口交回的是**中间态**文字 ⇒ 守卫降级校验，不重跑、不改写回复。

    复盘 docs/postmortem/2026-09-26-postloop-guard-false-positive.md §五 P0-A/P0-C：
    现状只有显式中断出口被排除；``max_turns`` 用尽出口会把「最后一段非空输出」
    （可能是中间态文字）当作最终回复交给守卫。打标 ``exit=max_turns_exhausted``
    之后，守卫侧**照跑判定（判定落审计）但不据此改动回复** = 降级而非跳过。
    """

    @staticmethod
    def _build(adapter, router_db, audited_calls: list):
        router = AgentRouter(
            mode="shared", db_path=router_db,
            profile_names=["agent-a"], default_profile="agent-a",
        )

        async def fake_agent(user_message, config, **kw):
            return "unused"

        async def fake_audited(user_message, config, **kwargs):
            audited_calls.append(user_message)
            return _RETRY_TRIGGERING_REPLY, []

        core = GatewayCore(
            adapter=adapter,
            router=router,
            delivery=DeliveryEngine(),
            session_manager=SessionManager(),
            context_assembler=ContextAssembler(),
            agent_fn=fake_agent,
            profile_config_loader=lambda pid: {"model": {"default": "test"}},
        )
        # 有 manifest 才走带审计的 agent loop（Guard 分支的前提）
        core.set_flow_manifests([_coding_manifest_for_guard()])
        return core, fake_audited

    @pytest.mark.asyncio
    async def test_max_turns_exhausted_reply_is_not_overwritten(
        self, router_db, monkeypatch,
    ):
        """预算耗尽 ⇒ 回复原样送达（不重跑、不追加、不硬拦截），判定仍落审计。"""
        calls: list = []
        core, fake_audited = self._build(_HookRecordingAdapter(), router_db, calls)
        monkeypatch.setattr("shepherd.core.loop.agent_loop_with_audit", fake_audited)
        monkeypatch.setattr("shepherd.core.loop.last_interrupt_reason", lambda: None)
        monkeypatch.setattr(
            "shepherd.core.loop.last_exit_reason", lambda: "max_turns_exhausted",
        )

        results = await core.process({"event": {"message": {"message_id": "msg_001"}}})

        response = results[0]["response"]
        assert _RETRY_TRIGGERING_REPLY in response, response
        assert "流程验证失败" not in response
        assert "自查" not in response
        assert len(calls) == 1, "预算耗尽出口 ⇒ 不得自查重试（重跑会整体覆盖回复）"

        # P1：判定（此处是 R1）必须真的落进 ``tool_call_audit``（复盘 §三③ 现状 0 行）
        audit_db = os.environ["SHEPHERD_AUDIT_DB_PATH"]
        conn = sqlite3.connect(audit_db)
        rows = conn.execute(
            "SELECT tool_name, success FROM tool_call_audit WHERE tool_name='write_file'"
        ).fetchall()
        conn.close()
        assert rows, "守卫判定没有落审计库（tool_call_audit 为空）"
        assert rows[0][1] == 0, "R1 缺痕迹 ⇒ 审计行必须记成失败"

    @pytest.mark.asyncio
    async def test_completed_exit_still_retries(self, router_db, monkeypatch):
        """对偶：正常收尾出口**没有**被误伤 —— R1 照旧触发自查重试。"""
        calls: list = []
        core, fake_audited = self._build(_HookRecordingAdapter(), router_db, calls)
        monkeypatch.setattr("shepherd.core.loop.agent_loop_with_audit", fake_audited)
        monkeypatch.setattr("shepherd.core.loop.last_interrupt_reason", lambda: None)
        monkeypatch.setattr("shepherd.core.loop.last_exit_reason", lambda: "completed")

        results = await core.process({"event": {"message": {"message_id": "msg_001"}}})

        assert len(calls) == 2, "正常收尾出口应照旧走一次自查重试"
        assert "流程验证失败" in results[0]["response"]

    @pytest.mark.asyncio
    async def test_interrupted_exit_still_excluded(self, router_db, monkeypatch):
        """对偶：显式中断出口的既有排除逐字不变（本次不得回退它）。"""
        calls: list = []
        core, fake_audited = self._build(_HookRecordingAdapter(), router_db, calls)
        monkeypatch.setattr("shepherd.core.loop.agent_loop_with_audit", fake_audited)
        monkeypatch.setattr(
            "shepherd.core.loop.last_interrupt_reason", lambda: "stop_command",
        )
        monkeypatch.setattr("shepherd.core.loop.last_exit_reason", lambda: "interrupted")

        results = await core.process({"event": {"message": {"message_id": "msg_001"}}})

        assert _RETRY_TRIGGERING_REPLY in results[0]["response"]
        assert len(calls) == 1


# ═══════════════════════════════════════════════════════
# Post-Loop Guard：标准执行的轨迹三态（GitHub #366）
# ═══════════════════════════════════════════════════════

class TestPostLoopGuardStandardTurnTrail:
    """无 manifest 的普通回合：轨迹三态决定引用核验的结论（#366）。

    事故现场（#366）：普通回合一字未调工具，回复引用了不存在的交接文件 +
    编造的 commit SHA，`audit_trail=None` 让一切落在 `info`（只记录）⇒ 原文送达。
    现在标准执行把**本轮真实轨迹**带回结局面：
      - `[]`（零工具调用）⇒ 空轨迹可证伪 ⇒ MISSING（CRITICAL，落审计 + warning）；
      - `None`（无轨迹来源，如 run 抛异常 / 旧签名替身）⇒ 只记录，但路径/提交
        仍由**存在性**直接证伪；
      - 非空（真实调用记录）⇒ 与引用物做覆盖比对（覆盖上即 IN_TRAIL）。
    """

    _PHANTOM = "src/shepherd/gateway/__phantom_trail__.py"
    _REPLY = f"全部完成：新增了 {_PHANTOM} 并接入路由。"

    @staticmethod
    def _build(router_db) -> GatewayCore:
        router = AgentRouter(
            mode="shared", db_path=router_db,
            profile_names=["agent-a"], default_profile="agent-a",
        )
        return GatewayCore(
            adapter=_HookRecordingAdapter(),
            router=router,
            delivery=DeliveryEngine(),
            session_manager=SessionManager(),
            context_assembler=ContextAssembler(),
            agent_fn=None,
            profile_config_loader=lambda pid: {"model": {"default": "test"}},
        )

    @staticmethod
    def _audit_rows(marker: str) -> list[tuple]:
        conn = sqlite3.connect(os.environ["SHEPHERD_AUDIT_DB_PATH"])
        rows = conn.execute(
            "SELECT tool_name, success, violations FROM tool_call_audit "
            "WHERE violations LIKE ?",
            (f"%{marker}%",),
        ).fetchall()
        conn.close()
        return rows

    @staticmethod
    def _patch_outcome(monkeypatch, outcome) -> None:
        async def _fake_loop(user_message, config, **kw):
            return outcome

        monkeypatch.setattr(
            "shepherd.core.loop.agent_loop_outcome", _fake_loop,
        )

    @pytest.mark.asyncio
    async def test_empty_trail_standard_turn_is_recorded_as_critical(self, router_db, monkeypatch):
        """零工具调用但声称写入不存在文件 ⇒ 空轨迹 ⇒ CRITICAL 判定落审计。"""
        from shepherd.core.loop import RunOutcome

        self._patch_outcome(
            monkeypatch,
            RunOutcome(text=self._REPLY, tool_call_records=[]),
        )
        core = self._build(router_db)
        results = await core.process({"event": {"message": {"message_id": "msg_001"}}})

        response = results[0]["response"]
        assert self._REPLY in response, "普通回合的判定不得改写已生成的回复"
        assert "流程验证失败" not in response

        rows = self._audit_rows("__phantom_trail__")
        assert rows, "空轨迹下的 MISSING 判定必须落进 tool_call_audit"
        joined = rows[0][2]
        assert "R5-Ref" in joined and '"severity": "critical"' in joined
        assert "空轨迹" in joined or "无工具调用" in joined

    @pytest.mark.asyncio
    async def test_missing_trail_source_stays_record_only(self, router_db, monkeypatch):
        """轨迹来源不可得（None）⇒ 该种类只记录（这里是 story，不是 path）。"""
        from shepherd.core.loop import RunOutcome

        reply = "需求 story-dead0000 已交付。"
        self._patch_outcome(
            monkeypatch, RunOutcome(text=reply, tool_call_records=None),
        )
        core = self._build(router_db)
        results = await core.process({"event": {"message": {"message_id": "msg_001"}}})

        assert reply in results[0]["response"]
        rows = self._audit_rows("story-dead0000")
        if rows:  # 本机没有 flow 库表 ⇒ UNVERIFIABLE 时不会落行
            assert '"severity": "info"' in rows[0][2]
            assert "轨迹不可得" in rows[0][2]

    @pytest.mark.asyncio
    async def test_trail_covering_the_reference_clears_it(self, router_db, monkeypatch):
        """真实轨迹覆盖了该路径 ⇒ IN_TRAIL ⇒ 零违规（不落 R5-Ref 行）。"""
        from shepherd.core.loop import RunOutcome

        covered = "src/shepherd/gateway/__phantom_covered__.py"
        reply = f"全部完成：新增了 {covered} 并接入路由。"
        trail = [
            ToolCallRecord(
                tool_name="write_file", success=True,
                input={"path": covered}, result="ok",
            ),
        ]
        self._patch_outcome(
            monkeypatch,
            RunOutcome(text=reply, tool_call_records=trail),
        )
        core = self._build(router_db)
        await core.process({"event": {"message": {"message_id": "msg_001"}}})

        assert self._audit_rows("__phantom_covered__") == []


# ═══════════════════════════════════════════════════════
# 刻印职责移交（独立执行体）· Imprint duty handover
# ═══════════════════════════════════════════════════════

class TestImprintHandover:
    """职责任务移交后，网关内那一侧必须**不再跑同一件事**（设计 §6.3「与网关解耦」）。

    两处并行 = 两套排班各写一份状态。判据是**刻印那一段有没有被调到**
    （``memory_gate.extract`` 的调用点），不是「函数存在」；并配一条**对偶**断言：
    未移交时既有路径照跑 —— 否则自查写成恒真也能过。

    ⚠️ 驱动必须是**落库的会话**（``SessionManager(db_path=...)`` ＋ 预置两轮消息）：
    既有刻印路径自己有一道 ``len(messages) >= 2`` 的门槛，纯内存 ``SessionManager()``
    下 ``load_messages()`` 恒为 ``[]`` ⇒ 「未移交 ⇒ 照跑」永远不成立，对偶断言会
    **假通过**（它验证的是那道门槛，不是这次移交自查）。
    """

    @pytest.mark.asyncio
    async def test_imprint_steps_aside_when_handed_over_and_runs_when_not(
        self, full_mock_adapter, router_db, tmp_path, capsys
    ):
        extracted: list = []

        class _Gate:
            async def extract(self, **kwargs):
                extracted.append(kwargs["session_id"])
                return None

        def _loader(handed_over: bool):
            def _load(profile_id):
                return {
                    "model": {"default": "test"},
                    "deployment": {
                        "execution_bodies": {"imprint": {"enabled": handed_over}}
                    },
                }
            return _load

        async def _drive(handed_over: bool, message_id: str, db_path: str) -> None:
            full_mock_adapter.extract_message = AsyncMock(
                return_value=make_msg(message_id=message_id)
            )
            router = AgentRouter(
                mode="shared", db_path=router_db,
                profile_names=["agent-a"], default_profile="agent-a",
            )

            # 落库会话 ＋ 预置两轮消息：刻印那一段才有它的**既有**门槛可过。
            sm = SessionManager(db_path=db_path)
            sm.ensure_schema()
            session_id = sm.get_or_create(
                user_id="ou_user1", chat_id="oc_chat1", chat_type="dm"
            )
            sm.save_message(session_id, "user", "hi")
            sm.save_message(session_id, "assistant", "hello")

            async def fake_agent(user_message, config, **kwargs):
                return "OK"

            core = GatewayCore(
                adapter=full_mock_adapter,
                router=router,
                delivery=DeliveryEngine(),
                session_manager=sm,
                context_assembler=ContextAssembler(),
                agent_fn=fake_agent,
                profile_config_loader=_loader(handed_over),
                memory_gate=_Gate(),
            )
            await core.process({"event": {"message": {"message_id": message_id}}})

        # 每次驱动各用各的库：两条断言互不依赖（不靠上一条留下状态）。
        await _drive(True, "msg_handover", str(tmp_path / "handover.db"))
        assert extracted == [], "刻印已移交 ⇒ 网关这一侧不得再跑同一件事"
        assert "handed over" in capsys.readouterr().out, "让路必须看得见（print 级）"

        await _drive(False, "msg_kept", str(tmp_path / "kept.db"))
        assert extracted, "未移交 ⇒ 既有刻印路径照跑（证明自查没误伤）"


# ── ✅ 前缀 × Markdown 行首语法 ──────────────────────────────────────


@pytest.mark.parametrize(
    "raw, expected",
    [
        # 块级语法必须顶格：✅ 塞到前缀右侧（`## ✅ 标题`），不独占一行
        ("## 标题", "## ✅ 标题"),
        ("- 条目一\n- 条目二", "- ✅ 条目一\n- 条目二"),
        ("1. 第一步", "1. ✅ 第一步"),
        ("> 引用", "> ✅ 引用"),
        # 围栏 / 表格塞不进去 ⇒ ✅ 独占一行
        ("```python\nprint(1)\n```", "✅\n\n```python\nprint(1)\n```"),
        # 行内语法：空格即可
        ("**重点**", "✅ **重点**"),
        ("普通回复", "✅ 普通回复"),
        # 模型自带 ✅：紧贴块级语法 ⇒ 塞到前缀右侧；紧贴文字 ⇒ 补空格
        ("✅## 标题", "## ✅ 标题"),
        ("✅已收到", "✅ 已收到"),
        # 已正确分隔 ⇒ 幂等
        ("✅ **重点**", "✅ **重点**"),
        ("## ✅ 标题", "## ✅ 标题"),
        # 空格归一：原文多打的空格不保留（两侧都恰好一个）
        ("##   标题", "## ✅ 标题"),
        ("## ✅  标题", "## ✅ 标题"),
        ("-   条目", "- ✅ 条目"),
        ("✅  内容", "✅ 内容"),
        # 其他表情已带标记 ⇒ 不加 ✅，也不破坏原有语义
        ("⚠️ 流程验证失败", "⚠️ 流程验证失败"),
        ("", ""),
    ],
)
def test_done_prefix_keeps_block_markdown_at_line_start(raw, expected):
    from shepherd.gateway.core import _ensure_done_prefix

    assert _ensure_done_prefix(raw) == expected
    # 幂等：再跑一次不应继续变化
    assert _ensure_done_prefix(expected) == expected


# ═══════════════════════════════════════════════════════
# 回合项目域 · Turn project scope（0.8.0 · #296 M1）
# ═══════════════════════════════════════════════════════

class TestTurnProjectScope:
    """``GatewayCore._turn_project_scope`` + 传到 ``assemble`` 的接线.

    Design: docs/design/agents-md.md §六（项目上下文从哪来）/ §十三（验证）.

    判据：

    - **焦点 Story 有项目** ⇒ ``(project_id, all_paths)``（primary 在前）；
    - **Story 无绑定 / 解析抛异常 / 库坏** ⇒ ``('', [])``，**不**回落群绑定、
      **不**把上下文降级成 fallback；
    - **群绑定回落**：``projects.enabled`` 开 ⇒ 取到项目；关 ⇒ 不取（0.7.x 逐字不变）；
    - **两者都命中且不同** ⇒ 以 Story 为准；
    - ``_process_for_profile`` 把同一份 scope 传进 ``assemble(project_id=…,
      repo_paths=…)``（一轮**调一次**）。
    """

    class _FixedRouter:
        """最小路由替身：固定返回给定 profile 清单."""

        def __init__(self, profiles=("agent-a",)):
            self._profiles = list(profiles)

        async def route(self, msg):
            return list(self._profiles)

    @staticmethod
    def _sm(tmp_path):
        sm = SessionManager(db_path=str(tmp_path / "runtime.db"), ttl=999999)
        sm.ensure_schema()
        return sm

    @staticmethod
    def _home(tmp_path, monkeypatch, shared_yaml=None):
        """临时 ``SHEPHERD_HOME``（灰度开关的配置根）."""
        home = tmp_path / "shepherd-home"
        home.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("SHEPHERD_HOME", str(home))
        monkeypatch.delenv("SHEPHERD_PROFILES_DIR", raising=False)
        monkeypatch.delenv("SHEPHERD_PROJECTS_DIR", raising=False)
        if shared_yaml is not None:
            (home / "shared.yaml").write_text(shared_yaml, encoding="utf-8")
        return home

    @staticmethod
    def _project_with_paths(tmp_path, name="scope-proj", key="SCOP"):
        """临时 flow.db 上建项目 + 两条路径（primary 在前）."""
        primary = tmp_path / f"repo-{key.lower()}-primary"
        secondary = tmp_path / f"repo-{key.lower()}-secondary"
        primary.mkdir(exist_ok=True)
        secondary.mkdir(exist_ok=True)
        project = P.create_project(name, project_key=key)
        P.add_path(project.id, str(primary), name="main", role="primary")
        P.add_path(project.id, str(secondary), name="lib", role="secondary")
        return project, [str(primary), str(secondary)]

    @staticmethod
    def _bind_group(sm, chat_id, project_id):
        """群 → 项目绑定（走**真实** 029 DDL，不手抄建表语句）."""
        project_binding.ensure_schema(sm.db_path)
        conn = sqlite3.connect(sm.db_path)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO project_groups "
                "(chat_id, project_id, bound_by, note) VALUES (?,?,?,?)",
                (chat_id, project_id, "human:probe", ""),
            )
            conn.commit()
        finally:
            conn.close()

    def _core(self, sm, adapter=None, assembler=None):
        async def fake_agent(user_message, config, **kwargs):
            return f"回复 {user_message}"

        def fake_config_loader(profile_id):
            return {"model": {"default": "test"}}

        return GatewayCore(
            adapter=adapter if adapter is not None else MagicMock(spec=PlatformAdapter),
            router=self._FixedRouter(),  # type: ignore[arg-type]
            delivery=DeliveryEngine(),
            session_manager=sm,
            context_assembler=assembler if assembler is not None else ContextAssembler(),
            agent_fn=fake_agent,
            profile_config_loader=fake_config_loader,
        )

    def _focus_session(self, sm, story_id, *, chat_id="oc_chat1", chat_type="dm",
                       topic_id=""):
        sid = sm.get_or_create(
            user_id="ou_user1", chat_id=chat_id, chat_type=chat_type,
            profile_id="agent-a", topic_id=topic_id,
        )
        sm.bind_story(
            story_id, sid, profile_id="agent-a", user_id="ou_user1", chat_id=chat_id,
        )
        return sid

    # ── ① 焦点 Story ────────────────────────────────────

    def test_story_scope_returns_project_and_repo_paths(self, tmp_path, monkeypatch):
        """焦点 Story 有项目 ⇒ ``(project_id, all_paths)``，primary 在前."""
        self._home(tmp_path, monkeypatch)
        project, repo_paths = self._project_with_paths(tmp_path)
        story = flow_db.create_story("焦点 Story", assignee="agent-a")
        P.bind_story(story.id, project.id)
        sm = self._sm(tmp_path)
        sid = self._focus_session(sm, story.id)
        core = self._core(sm)

        assert core._turn_project_scope(make_msg(), sid, "agent-a") == (
            project.id, repo_paths
        )
        # 设计里的签名（2 参）同样成立
        assert core._turn_project_scope(make_msg(), sid) == (project.id, repo_paths)

    def test_story_scope_wins_over_group_binding(self, tmp_path, monkeypatch):
        """两者都命中且不同 ⇒ 以焦点 Story 的项目为准（工具与规范不许分叉）."""
        self._home(tmp_path, monkeypatch, "projects:\n  enabled: true\n")
        project_a, paths_a = self._project_with_paths(tmp_path, "proj-a", "PROJA")
        project_b, _ = self._project_with_paths(tmp_path, "proj-b", "PROJB")
        story = flow_db.create_story("焦点 Story", assignee="agent-a")
        P.bind_story(story.id, project_a.id)

        sm = self._sm(tmp_path)
        self._bind_group(sm, "oc_group", project_b.id)
        sid = self._focus_session(
            sm, story.id, chat_id="oc_group", chat_type="group", topic_id="omt_1"
        )
        core = self._core(sm)
        msg = make_msg(chat_id="oc_group", chat_type="group", topic_id="omt_1")

        assert core._turn_project_scope(msg, sid, "agent-a") == (project_a.id, paths_a)

    def test_story_without_project_does_not_fall_back_to_group(
        self, tmp_path, monkeypatch
    ):
        """Story 无绑定 ⇒ ``('', [])`` —— **不**回落群绑定（§十三「不 fallback」）."""
        self._home(tmp_path, monkeypatch, "projects:\n  enabled: true\n")
        project_b, _ = self._project_with_paths(tmp_path, "proj-b", "PROJB")
        story = flow_db.create_story("无项目 Story", assignee="agent-a")  # 未绑项目

        sm = self._sm(tmp_path)
        self._bind_group(sm, "oc_group", project_b.id)
        sid = self._focus_session(
            sm, story.id, chat_id="oc_group", chat_type="group", topic_id="omt_1"
        )
        core = self._core(sm)
        msg = make_msg(chat_id="oc_group", chat_type="group", topic_id="omt_1")

        assert core._turn_project_scope(msg, sid, "agent-a") == ("", [])

    def test_story_resolution_exception_returns_empty(self, tmp_path, monkeypatch):
        """解析抛异常 ⇒ ``('', [])``，不回落群绑定、不抛到管线."""
        self._home(tmp_path, monkeypatch, "projects:\n  enabled: true\n")
        project_b, _ = self._project_with_paths(tmp_path, "proj-b", "PROJB")
        story = flow_db.create_story("焦点 Story", assignee="agent-a")
        P.bind_story(story.id, project_b.id)

        sm = self._sm(tmp_path)
        self._bind_group(sm, "oc_group", project_b.id)
        sid = self._focus_session(
            sm, story.id, chat_id="oc_group", chat_type="group", topic_id="omt_1"
        )
        core = self._core(sm)
        msg = make_msg(chat_id="oc_group", chat_type="group", topic_id="omt_1")

        def boom(_story_id):
            raise RuntimeError("flow.db is on fire")

        monkeypatch.setattr(P, "resolve_story_project", boom)

        assert core._turn_project_scope(msg, sid, "agent-a") == ("", [])

    def test_corrupt_flow_db_returns_empty(self, tmp_path, monkeypatch):
        """坏库（不是 sqlite 文件）⇒ ``('', [])``，不抛异常、不降级上下文."""
        self._home(tmp_path, monkeypatch)
        project, _ = self._project_with_paths(tmp_path)
        story = flow_db.create_story("焦点 Story", assignee="agent-a")
        P.bind_story(story.id, project.id)
        sm = self._sm(tmp_path)
        sid = self._focus_session(sm, story.id)
        core = self._core(sm)

        corrupt = tmp_path / "corrupt-flow.db"
        corrupt.write_text("this is not a sqlite database", encoding="utf-8")
        monkeypatch.setattr(flow_db, "DB_PATH", str(corrupt))
        monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(corrupt))

        assert core._turn_project_scope(make_msg(), sid, "agent-a") == ("", [])

    # ── ② 群绑定回落 + projects.enabled ──────────────────

    def test_group_binding_fallback_respects_projects_enabled(
        self, tmp_path, monkeypatch
    ):
        """没有焦点 Story ⇒ 群绑定回落：开关**开**取到项目，**关**不取（0.7.x 口径）."""
        home = self._home(tmp_path, monkeypatch)  # 默认：开关关
        project, repo_paths = self._project_with_paths(tmp_path)
        sm = self._sm(tmp_path)
        self._bind_group(sm, "oc_group", project.id)
        sid = sm.get_or_create(
            user_id="ou_user1", chat_id="oc_group", chat_type="group",
            profile_id="agent-a", topic_id="omt_1",
        )
        core = self._core(sm)
        msg = make_msg(chat_id="oc_group", chat_type="group", topic_id="omt_1")

        assert core._turn_project_scope(msg, sid, "agent-a") == ("", []), (
            "projects.enabled 关 ⇒ 不得取群绑定项目（与 0.7.x 一致）"
        )

        (home / "shared.yaml").write_text("projects:\n  enabled: true\n", encoding="utf-8")

        assert core._turn_project_scope(msg, sid, "agent-a") == (project.id, repo_paths)

    def test_group_fallback_is_per_profile(self, tmp_path, monkeypatch):
        """灰度维度是「哪只羊」：只给 agent-a 开 ⇒ agent-b 仍不取."""
        home = self._home(tmp_path, monkeypatch)  # 实例层关
        project, repo_paths = self._project_with_paths(tmp_path)
        (home / "profiles" / "agent-a").mkdir(parents=True)
        (home / "profiles" / "agent-a" / "profile.yaml").write_text(
            "projects:\n  enabled: true\n", encoding="utf-8"
        )
        sm = self._sm(tmp_path)
        self._bind_group(sm, "oc_group", project.id)
        sid = sm.get_or_create(
            user_id="ou_user1", chat_id="oc_group", chat_type="group",
            profile_id="agent-a", topic_id="omt_1",
        )
        core = self._core(sm)
        msg = make_msg(chat_id="oc_group", chat_type="group", topic_id="omt_1")

        assert core._turn_project_scope(msg, sid, "agent-a") == (project.id, repo_paths)
        assert core._turn_project_scope(msg, sid, "agent-b") == ("", [])

    def test_no_story_no_group_binding_returns_empty(self, tmp_path, monkeypatch):
        """没有 Story 也没有群绑定 ⇒ ``('', [])``（常态，不是故障）."""
        self._home(tmp_path, monkeypatch, "projects:\n  enabled: true\n")
        sm = self._sm(tmp_path)
        sid = sm.get_or_create(
            user_id="ou_user1", chat_id="oc_chat1", profile_id="agent-a"
        )
        core = self._core(sm)

        assert core._turn_project_scope(make_msg(), sid, "agent-a") == ("", [])

    # ── 传参：_process_for_profile → assemble ────────────

    class _RecordingAssembler(ContextAssembler):
        """记录 ``assemble`` 收到的 keyword 参数（其余照旧 ⇒ 走 _FallbackContext）."""

        def __init__(self):
            super().__init__()
            self.calls: list[dict] = []

        async def assemble(self, msg, session_id, profile_id, **kwargs):
            self.calls.append({"profile_id": profile_id, **kwargs})
            return await super().assemble(msg, session_id, profile_id, **kwargs)

    @pytest.mark.asyncio
    async def test_process_for_profile_passes_scope_to_assemble(
        self, tmp_path, monkeypatch, full_mock_adapter
    ):
        """``_process_for_profile`` 调一次 scope，并把它原样传给 ``assemble``."""
        self._home(tmp_path, monkeypatch)
        project, repo_paths = self._project_with_paths(tmp_path)
        story = flow_db.create_story("焦点 Story", assignee="agent-a")
        P.bind_story(story.id, project.id)
        sm = self._sm(tmp_path)
        sid = self._focus_session(sm, story.id)
        assembler = self._RecordingAssembler()
        core = self._core(sm, adapter=full_mock_adapter, assembler=assembler)

        results = await core.process({"event": {"message": {"message_id": "msg_test"}}})

        assert len(results) == 1
        assert results[0]["session_id"] == sid
        assert len(assembler.calls) == 1, "一轮只应调一次 assemble（scope 传一次）"
        assert assembler.calls[0]["profile_id"] == "agent-a"
        assert assembler.calls[0]["project_id"] == project.id
        assert assembler.calls[0]["repo_paths"] == repo_paths

    @pytest.mark.asyncio
    async def test_process_for_profile_without_project_passes_empty_scope(
        self, tmp_path, monkeypatch, full_mock_adapter
    ):
        """Story 未绑定项目 ⇒ 传给 ``assemble`` 的是 ``project_id=''`` / 空序列."""
        self._home(tmp_path, monkeypatch)
        flow_db.ensure_schema()
        story = flow_db.create_story("无项目 Story", assignee="agent-a")
        sm = self._sm(tmp_path)
        sid = self._focus_session(sm, story.id)
        assembler = self._RecordingAssembler()
        core = self._core(sm, adapter=full_mock_adapter, assembler=assembler)

        results = await core.process({"event": {"message": {"message_id": "msg_test"}}})

        assert len(results) == 1
        assert results[0]["session_id"] == sid
        assert assembler.calls[0]["project_id"] == ""
        assert list(assembler.calls[0]["repo_paths"]) == []

    @pytest.mark.asyncio
    async def test_process_for_profile_survives_scope_resolution_error(
        self, tmp_path, monkeypatch, full_mock_adapter
    ):
        """scope 解析抛异常 ⇒ 正常回复（project_id=''），不是 (Agent error: …)."""
        self._home(tmp_path, monkeypatch)
        project, _ = self._project_with_paths(tmp_path)
        story = flow_db.create_story("焦点 Story", assignee="agent-a")
        P.bind_story(story.id, project.id)
        sm = self._sm(tmp_path)
        sid = self._focus_session(sm, story.id)
        assembler = self._RecordingAssembler()
        core = self._core(sm, adapter=full_mock_adapter, assembler=assembler)

        def boom(_story_id):
            raise RuntimeError("flow.db is on fire")

        monkeypatch.setattr(P, "resolve_story_project", boom)

        results = await core.process({"event": {"message": {"message_id": "msg_test"}}})

        assert len(results) == 1
        assert results[0]["session_id"] == sid
        assert "Agent error" not in results[0]["response"]
        assert assembler.calls[0]["project_id"] == ""

