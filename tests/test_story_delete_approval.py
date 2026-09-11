"""story_delete 迁移单测 · Unit tests for story_delete via approval engine (Phase 2).

背景 · Background:
  story_delete 从「直接建卡 + 回调处理」迁移到审批引擎
  （action='story.delete', risk_level='P0'）。
  覆盖 handler 全流程：
  - approve → 执行删除，审批记录落 approval_requests（可审计）
  - reject  → 不删除（fail-closed）
  - timeout → 不删除（fail-closed）
  - 防重复申请 / Story 不存在 / 引擎未注入

注意：handler 阻塞等待用户决策，测试必须用 create_task 启动 + 外部 resolve。
本文件 import src.shepherd.tools.story_delete（独立模块树），
与 test_run_feishu_card_action 的 sys.modules['shepherd.flow.db'] 污染隔离，
可与全量套件一起跑。
"""

import asyncio
import json
from types import SimpleNamespace

import pytest

from src.shepherd.approval.engine import ApprovalEngine
import src.shepherd.tools.story_delete as sd


class FakeStory:
    def __init__(self, title="Test Story"):
        self.title = title


class FakeAdapter:
    """记录发送的审批卡；不自动决策（由测试 resolve）."""

    def __init__(self):
        self.sent = []

    async def send_approval_request(self, chat_id, req):
        self.sent.append((chat_id, req))
        return True

    async def send_approval_resolved(self, chat_id, req):
        pass


@pytest.fixture
def env(tmp_path, monkeypatch):
    """注入隔离的引擎 + 适配器 + fake flow.db 函数."""
    engine = ApprovalEngine(db_path=str(tmp_path / "flow.db"))
    adapter = FakeAdapter()
    deleted = []

    monkeypatch.setattr(sd, "_engine", engine)
    monkeypatch.setattr(sd, "_adapter", adapter)
    monkeypatch.setattr(sd, "_chat_id", "oc_1")
    monkeypatch.setattr(sd, "_agent_profile", "muyangren")
    monkeypatch.setattr(sd, "ensure_schema", lambda: None)

    def _get_story(sid):
        return FakeStory(f"Story {sid}")

    def _delete_story(sid):
        deleted.append(sid)
        return True

    monkeypatch.setattr(sd, "get_story", _get_story)
    monkeypatch.setattr(sd, "delete_story", _delete_story)
    return SimpleNamespace(engine=engine, adapter=adapter, deleted=deleted)


async def _wait_card(env):
    """等 handler 发送审批卡 · Wait for the approval card to be sent."""
    for _ in range(100):
        if env.adapter.sent:
            return env.adapter.sent[0][1].id
        await asyncio.sleep(0.01)
    raise AssertionError("approval card was not sent")


async def _resolve_sent(env, decision):
    """等发卡，然后外部决策 · Wait for card, then resolve with decision."""
    approval_id = await _wait_card(env)
    ok = await env.engine.resolve(approval_id, decision, decided_by="ou_user")
    return approval_id, ok


# ── 主流程 · Main flow ──

class TestHandlerFlow:
    @pytest.mark.asyncio
    async def test_approve_deletes_story(self, env):
        task = asyncio.create_task(sd.handler("story-001", "cleanup"))
        approval_id, ok = await _resolve_sent(env, "approve")
        assert ok is True
        result = json.loads(await task)

        assert result["status"] == "deleted"
        assert result["story_id"] == "story-001"
        assert env.deleted == ["story-001"]

        # 审批记录落 approval_requests（action='story.delete', P0）· auditable
        req = env.engine.get(result["approval_id"])
        assert req is not None
        assert req.action == "story.delete"
        assert req.risk_level == "P0"
        assert req.status == "approved"
        assert req.decision == "approve"
        assert req.decided_by == "ou_user"
        assert req.chat_id == "oc_1"
        assert req.requester == "muyangren"
        assert req.context_dict() == {
            "story_id": "story-001",
            "story_title": "Story story-001",
            "reason": "cleanup",
        }

    @pytest.mark.asyncio
    async def test_reject_does_not_delete(self, env):
        task = asyncio.create_task(sd.handler("story-002", "oops"))
        approval_id, ok = await _resolve_sent(env, "reject")
        assert ok is False
        result = json.loads(await task)

        assert result["status"] == "rejected"
        assert env.deleted == []  # fail-closed：不删除

        req = env.engine.get(result["approval_id"])
        assert req.status == "rejected"
        assert req.decision == "reject"

    @pytest.mark.asyncio
    async def test_timeout_does_not_delete(self, env, monkeypatch):
        # 缩短 TTL 使测试不等待 600s
        monkeypatch.setattr(sd, "APPROVAL_TTL_SECONDS", 0.2)
        result = json.loads(await sd.handler("story-003"))
        assert result["status"] == "timeout"
        assert env.deleted == []  # fail-closed：不删除

        req = env.engine.get(result["approval_id"])
        assert req.status == "timeout"
        assert env.adapter.sent, "card was sent but nobody decided"


# ── 边界 · Edge cases ──

class TestHandlerEdge:
    @pytest.mark.asyncio
    async def test_story_not_found(self, env, monkeypatch):
        def _raise(sid):
            raise KeyError(sid)

        monkeypatch.setattr(sd, "get_story", _raise)
        result = json.loads(await sd.handler("ghost"))
        assert "error" in result
        assert "Story not found" in result["error"]
        assert env.deleted == []
        assert env.adapter.sent == []

    @pytest.mark.asyncio
    async def test_engine_not_configured(self, env, monkeypatch):
        monkeypatch.setattr(sd, "_engine", None)
        result = json.loads(await sd.handler("story-001"))
        assert "error" in result
        assert "engine" in result["error"]
        assert env.deleted == []

    @pytest.mark.asyncio
    async def test_adapter_not_configured(self, env, monkeypatch):
        monkeypatch.setattr(sd, "_adapter", None)
        result = json.loads(await sd.handler("story-001"))
        assert "error" in result
        assert "adapter" in result["error"]
        assert env.deleted == []

    @pytest.mark.asyncio
    async def test_duplicate_pending_rejected(self, env):
        # 第一次申请挂起 → 第二次拒绝（防重复）；handler 默认 en locale（docs/design/i18n.md）
        t1 = asyncio.create_task(sd.handler("story-dup"))
        approval_id = await _wait_card(env)

        result2 = json.loads(await sd.handler("story-dup"))
        try:
            assert "pending" in result2["error"].lower()
            assert env.deleted == []  # 重复申请被拒，尚未删除
        finally:
            # 清理：总是决策第一个，避免断言失败时悬挂任务导致 asyncio 清理挂起
            await env.engine.resolve(approval_id, "approve", decided_by="ou")
            r1 = json.loads(await t1)
        assert r1["status"] == "deleted"

    @pytest.mark.asyncio
    async def test_delete_failure_reported(self, env, monkeypatch):
        def _fail_delete(sid):
            raise RuntimeError("db locked")

        monkeypatch.setattr(sd, "delete_story", _fail_delete)
        task = asyncio.create_task(sd.handler("story-004"))
        await _resolve_sent(env, "approve")
        result = json.loads(await task)
        assert result["status"] == "delete_failed"
        assert "db locked" in result["error"]

    @pytest.mark.asyncio
    async def test_deleted_message_from_locales(self, env):
        """迁移回归：deleted 返回消息来自 locales 目录（非硬编码）."""
        task = asyncio.create_task(sd.handler("story-001"))
        await _resolve_sent(env, "approve")
        result = json.loads(await task)
        assert result["message"] == sd._locales.t("story.deleted")

    @pytest.mark.asyncio
    async def test_set_locale_updates_messages(self, env):
        """set_locale 生效：注入 zh 后 handler 返回 zh.yaml 文案."""
        sd.set_locale("zh")
        try:
            task = asyncio.create_task(sd.handler("story-001"))
            await _resolve_sent(env, "approve")
            result = json.loads(await task)
            assert result["message"] == sd._locales.t("story.deleted")
            assert "已删除" in result["message"]
        finally:
            sd.set_locale("en")  # 还原，避免污染其他测试
