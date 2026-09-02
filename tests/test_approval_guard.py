"""审批守卫单测 · Unit tests for @approval_guard (approval/guard.py).

覆盖 · Coverage:
- 异步上下文 P0：approve → 放行执行；reject → 不放行；timeout → fail-closed
- P2：仅审计不阻塞（不发卡、立即放行、落库 decision='audit'）
- 装饰器：approve → 执行；reject → 抛 ApprovalDenied；P2 → 直接执行
- 装饰器 target 模板格式化（target="{path}"）
"""

import asyncio

import pytest

from src.shepherd.approval.engine import ApprovalEngine
from src.shepherd.approval.guard import ApprovalDenied, approval_guard


@pytest.fixture
def engine(tmp_path):
    return ApprovalEngine(db_path=str(tmp_path / "guard.db"))


class FakeAdapter:
    """记录发送的审批卡；不自动决策（由测试 resolve）· Records sent cards."""

    def __init__(self):
        self.sent = []

    async def send_approval_request(self, chat_id, req):
        self.sent.append((chat_id, req))
        return True

    async def send_approval_resolved(self, chat_id, req):
        pass


# ── 异步上下文 · Async context manager ──

class TestAsyncWithP0:
    @pytest.mark.asyncio
    async def test_approve_executes_body(self, engine):
        adapter = FakeAdapter()
        executed = []

        async def guarded():
            async with approval_guard(
                action="story.delete", target="Story abc", risk_level="P0",
                engine=engine, adapter=adapter, timeout=30,
            ) as req:
                if req.approved():
                    executed.append("ran")
                    return "approved-path"
                return f"not-approved:{req.status}"

        task = asyncio.create_task(guarded())
        await asyncio.sleep(0.05)
        assert adapter.sent, "approval card should have been sent"
        approval_id = adapter.sent[0][1].id

        await engine.resolve(approval_id, "approve", decided_by="ou_user")
        result = await task
        assert result == "approved-path"
        assert executed == ["ran"]

        # 审批记录可审计
        req = engine.get(approval_id)
        assert req.status == "approved"
        assert req.action == "story.delete"
        assert req.risk_level == "P0"

    @pytest.mark.asyncio
    async def test_reject_skips_body(self, engine):
        adapter = FakeAdapter()
        executed = []

        async def guarded():
            async with approval_guard(
                action="story.delete", target="Story abc", risk_level="P0",
                engine=engine, adapter=adapter, timeout=30,
            ) as req:
                if req.approved():
                    executed.append("ran")
                    return "approved-path"
                return f"not-approved:{req.status}"

        task = asyncio.create_task(guarded())
        await asyncio.sleep(0.05)
        approval_id = adapter.sent[0][1].id

        await engine.resolve(approval_id, "reject", decided_by="ou_user")
        result = await task
        assert result == "not-approved:rejected"
        assert executed == []  # 主体未执行（fail-closed）

    @pytest.mark.asyncio
    async def test_timeout_fail_closed(self, engine):
        adapter = FakeAdapter()

        async def guarded():
            async with approval_guard(
                action="story.delete", target="Story x", risk_level="P0",
                engine=engine, adapter=adapter, timeout=0.2,
            ) as req:
                return req.status

        result = await guarded()
        assert result == "timeout"
        assert adapter.sent, "card was sent but nobody decided"


class TestAsyncWithP2:
    @pytest.mark.asyncio
    async def test_p2_audit_only_no_block_no_card(self, engine):
        adapter = FakeAdapter()
        executed = []

        async def guarded():
            async with approval_guard(
                action="tool.call", target="read-only-op", risk_level="P2",
                engine=engine, adapter=adapter,
            ) as req:
                executed.append((req.status, req.decision))
                return req.id

        result = await guarded()  # 不阻塞，立即返回
        assert executed == [("approved", "audit")]
        assert adapter.sent == []  # 不发审批卡

        # 审计记录落库
        req = engine.get(result)
        assert req is not None
        assert req.status == "approved"
        assert req.decision == "audit"
        assert req.decided_by == "audit:P2"
        assert req.risk_level == "P2"


# ── 装饰器 · Decorator ──

class TestDecorator:
    @pytest.mark.asyncio
    async def test_approved_runs_function(self, engine):
        adapter = FakeAdapter()
        ran = []

        @approval_guard(
            action="config.modify", target="{path}", risk_level="P0",
            engine=engine, adapter=adapter, timeout=30,
        )
        async def update(path, value):
            ran.append((path, value))
            return f"updated:{path}:{value}"

        task = asyncio.create_task(update("config.yaml", "new"))
        await asyncio.sleep(0.05)
        approval_id = adapter.sent[0][1].id
        await engine.resolve(approval_id, "approve", decided_by="ou")

        result = await task
        assert result == "updated:config.yaml:new"
        assert ran == [("config.yaml", "new")]
        # target 模板按参数格式化
        assert engine.get(approval_id).target == "config.yaml"

    @pytest.mark.asyncio
    async def test_rejected_raises_denied(self, engine):
        adapter = FakeAdapter()

        @approval_guard(
            action="config.modify", target="{path}", risk_level="P0",
            engine=engine, adapter=adapter, timeout=30,
        )
        async def update(path, value):
            raise AssertionError("function body must NOT run on rejection")

        task = asyncio.create_task(update("config.yaml", "new"))
        await asyncio.sleep(0.05)
        approval_id = adapter.sent[0][1].id
        await engine.resolve(approval_id, "reject", decided_by="ou")

        with pytest.raises(ApprovalDenied):
            await task

    @pytest.mark.asyncio
    async def test_p2_decorator_runs_without_blocking(self, engine):
        adapter = FakeAdapter()
        ran = []

        @approval_guard(
            action="tool.call", target="stats", risk_level="P2",
            engine=engine, adapter=adapter,
        )
        async def collect():
            ran.append(1)
            return "ok"

        result = await collect()
        assert result == "ok"
        assert ran == [1]
        assert adapter.sent == []
        # 审计记录存在
        assert len(engine.list_pending()) == 0
        import sqlite3
        conn = sqlite3.connect(engine._db_path)
        try:
            row = conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()
        finally:
            conn.close()
        assert row[0] == 1
