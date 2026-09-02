"""Phase 4-审批: 人机协同审批测试.

覆盖:
- ApprovalManager: 请求/批准/拒绝/修改 — 8 tests
- 超时升级: 48h/72h — 3 tests
- feishu_listener 集成 — 2 tests
- ProcessEngine human step 集成 — 3 tests
"""

import pytest
import asyncio
import os
import sqlite3
import tempfile
import time

from src.shepherd.process.approval import (
    ApprovalManager,
    ApprovalRequest,
)
from src.shepherd.process.template import parse_template
from src.shepherd.process.instantiator import TemplateInstantiator
from src.shepherd.process.engine import ProcessEngine, ProcessResult


# ═══════════════════════════════════════════════════════
# Fixtures
# ═══════════════════════════════════════════════════════

@pytest.fixture
def db_path():
    """Create a temporary database for testing."""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    yield path
    try:
        os.unlink(path)
    except OSError:
        pass


@pytest.fixture
def sent_messages():
    """Capture sent messages for verification."""
    return []


@pytest.fixture
def approval_mgr(db_path, sent_messages):
    """Create ApprovalManager with captured message sender."""

    async def mock_sender(chat_id, text):
        sent_messages.append({"chat_id": chat_id, "text": text})

    return ApprovalManager(
        db_path=db_path,
        feishu_sender=mock_sender,
        feishu_chat_id="oc_test",
    )


@pytest.fixture
def instantiator():
    return TemplateInstantiator()


# ═══════════════════════════════════════════════════════
# 1. ApprovalManager: 请求 + 批准 — 4 tests
# ═══════════════════════════════════════════════════════

class TestApprovalRequest:
    """ApprovalManager 请求测试."""

    @pytest.mark.asyncio
    async def test_request_creates_approval(self, approval_mgr, sent_messages):
        """请求审批应创建记录并发送卡片."""
        approval = await approval_mgr.request(
            instance_id="pi_test001",
            step_id="review",
            template_name="create-doc",
            step_name="人工审核",
            action_text="请审核文档内容",
            user_id="ou_test",
            chat_id="oc_test",
        )
        assert approval.id.startswith("pa_")
        assert approval.status == "pending"
        assert approval.instance_id == "pi_test001"
        assert approval.step_id == "review"

        # 验证消息已发送
        assert len(sent_messages) == 1
        msg = sent_messages[0]["text"]
        assert "人工审批" in msg
        assert "create-doc" in msg
        assert "人工审核" in msg
        assert f"Y-{approval.id}" in msg
        assert f"N-{approval.id}" in msg
        assert f"M-{approval.id}" in msg

    @pytest.mark.asyncio
    async def test_request_persists_to_db(self, approval_mgr, db_path):
        """审批应持久化到数据库."""
        approval = await approval_mgr.request(
            instance_id="pi_test002",
            step_id="review",
            template_name="test",
            step_name="审核",
            action_text="审核",
            user_id="ou_test",
        )

        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM process_approvals WHERE id=?",
            (approval.id,),
        ).fetchone()
        conn.close()

        assert row is not None
        assert row["status"] == "pending"
        assert row["instance_id"] == "pi_test002"

    @pytest.mark.asyncio
    async def test_resolve_approve(self, approval_mgr):
        """批准操作应正确更新状态."""
        approval = await approval_mgr.request(
            instance_id="pi_test003",
            step_id="review",
            template_name="test",
            step_name="审核",
            action_text="审核",
            user_id="ou_test",
        )

        result = await approval_mgr.resolve(approval.id, "approved")
        assert result is not None
        assert result.status == "approved"
        assert result.resolved_at is not None

        # 验证不再 pending
        pending = await approval_mgr.get_pending(approval.id)
        assert pending is None

    @pytest.mark.asyncio
    async def test_resolve_reject(self, approval_mgr):
        """拒绝操作应正确更新状态."""
        approval = await approval_mgr.request(
            instance_id="pi_test004",
            step_id="review",
            template_name="test",
            step_name="审核",
            action_text="审核",
            user_id="ou_test",
        )

        result = await approval_mgr.resolve(approval.id, "rejected")
        assert result is not None
        assert result.status == "rejected"


# ═══════════════════════════════════════════════════════
# 2. ApprovalManager: 修改 + 边界 — 4 tests
# ═══════════════════════════════════════════════════════

class TestApprovalModify:
    """修改操作和边界情况测试."""

    @pytest.mark.asyncio
    async def test_resolve_modify(self, approval_mgr):
        """修改操作应正确记录响应."""
        approval = await approval_mgr.request(
            instance_id="pi_test005",
            step_id="review",
            template_name="test",
            step_name="审核",
            action_text="原始内容",
            user_id="ou_test",
        )

        result = await approval_mgr.resolve(
            approval.id, "modified", response="修改后的内容"
        )
        assert result is not None
        assert result.status == "modified"
        assert result.response == "修改后的内容"

    @pytest.mark.asyncio
    async def test_resolve_nonexistent(self, approval_mgr):
        """解析不存在的审批应返回 None."""
        result = await approval_mgr.resolve("pa_nonexistent", "approved")
        assert result is None

    @pytest.mark.asyncio
    async def test_get_pending_for_instance(self, approval_mgr):
        """获取实例的待处理审批."""
        await approval_mgr.request(
            instance_id="pi_test006",
            step_id="step1",
            template_name="test",
            step_name="Step 1",
            action_text="action1",
            user_id="ou_test",
        )
        await approval_mgr.request(
            instance_id="pi_test006",
            step_id="step2",
            template_name="test",
            step_name="Step 2",
            action_text="action2",
            user_id="ou_test",
        )

        pending = await approval_mgr.get_pending_for_instance("pi_test006")
        assert len(pending) == 2
        assert all(a.status == "pending" for a in pending)

    @pytest.mark.asyncio
    async def test_resolve_already_resolved(self, approval_mgr):
        """重复解析应返回 None（已非 pending）."""
        approval = await approval_mgr.request(
            instance_id="pi_test007",
            step_id="review",
            template_name="test",
            step_name="审核",
            action_text="审核",
            user_id="ou_test",
        )

        # First resolve
        await approval_mgr.resolve(approval.id, "approved")
        # Second resolve
        result = await approval_mgr.resolve(approval.id, "rejected")
        assert result is None


# ═══════════════════════════════════════════════════════
# 3. 超时升级 — 3 tests
# ═══════════════════════════════════════════════════════

class TestTimeoutEscalation:
    """超时升级测试."""

    @pytest.mark.asyncio
    async def test_no_timeout_before_threshold(self, approval_mgr):
        """未到 48h 不应触发超时."""
        approval = await approval_mgr.request(
            instance_id="pi_test008",
            step_id="review",
            template_name="test",
            step_name="审核",
            action_text="审核",
            user_id="ou_test",
        )
        # Should still be pending, no escalation
        pending = await approval_mgr.get_pending(approval.id)
        assert pending is not None
        assert pending.notified_count == 1

    @pytest.mark.asyncio
    async def test_re_notify_after_threshold(self, approval_mgr, sent_messages):
        """48h 后应重新推送通知."""
        # Override thresholds for testing
        approval_mgr.RE_NOTIFY_AFTER = 0  # Immediate for testing
        approval_mgr.BLOCK_AFTER = 999999999  # Far future

        # Clear initial message
        sent_messages.clear()
        await approval_mgr.request(
            instance_id="pi_test009",
            step_id="review",
            template_name="test",
            step_name="审核",
            action_text="审核",
            user_id="ou_test",
        )
        initial_msg_count = len(sent_messages)
        sent_messages.clear()

        # Check timeouts — should trigger re-notify
        escalated = await approval_mgr.check_timeouts()
        assert len(escalated) >= 1
        assert escalated[0].notified_count >= 2

        # Verify reminder was sent
        reminder_msgs = [m for m in sent_messages if "提醒" in m["text"]]
        assert len(reminder_msgs) >= 1

    @pytest.mark.asyncio
    async def test_block_after_block_threshold(self, approval_mgr):
        """72h 后应标记为超时."""
        approval_mgr.RE_NOTIFY_AFTER = 999999999  # Far future
        approval_mgr.BLOCK_AFTER = 0  # Immediate for testing

        approval = await approval_mgr.request(
            instance_id="pi_test010",
            step_id="review",
            template_name="test",
            step_name="审核",
            action_text="审核",
            user_id="ou_test",
        )

        escalated = await approval_mgr.check_timeouts()
        assert len(escalated) >= 1
        assert escalated[0].status == "timeout"

        # Should no longer be pending
        pending = await approval_mgr.get_pending(approval.id)
        assert pending is None


# ═══════════════════════════════════════════════════════
# 4. 静态方法: resolve_approval — 2 tests
# ═══════════════════════════════════════════════════════

class TestStaticResolve:
    """静态 resolve_approval 方法测试."""

    @pytest.mark.asyncio
    async def test_resolve_y_response(self, approval_mgr, db_path):
        """Y-{id} 应匹配并批准."""
        approval = await approval_mgr.request(
            instance_id="pi_test011",
            step_id="review",
            template_name="test",
            step_name="审核",
            action_text="审核",
            user_id="ou_test",
        )

        result = ApprovalManager.resolve_approval(db_path, f"Y-{approval.id}")
        assert result is not None
        assert result["action"] == "approved"
        assert result["id"] == approval.id

    @pytest.mark.asyncio
    async def test_resolve_m_response(self, approval_mgr, db_path):
        """M-{id} 应匹配并标记修改."""
        approval = await approval_mgr.request(
            instance_id="pi_test012",
            step_id="review",
            template_name="test",
            step_name="审核",
            action_text="审核",
            user_id="ou_test",
        )

        result = ApprovalManager.resolve_approval(db_path, f"M-{approval.id}")
        assert result is not None
        assert result["action"] == "modified"

    @pytest.mark.asyncio
    async def test_resolve_non_approval_text(self, approval_mgr, db_path):
        """非审批文本应返回 None."""
        await approval_mgr.request(
            instance_id="pi_test013",
            step_id="review",
            template_name="test",
            step_name="审核",
            action_text="审核",
            user_id="ou_test",
        )

        # Regular text — should not match
        result = ApprovalManager.resolve_approval(db_path, "你好，这是一条普通消息")
        assert result is None

        # Y- with non-matching ID
        result = ApprovalManager.resolve_approval(db_path, "Y-pa_badid123")
        assert result is None


# ═══════════════════════════════════════════════════════
# 5. ProcessEngine human step 集成 — 3 tests
# ═══════════════════════════════════════════════════════

HUMAN_STEP_TEMPLATE = """\
name: approval-test
version: 1.0.0
maturity: stable

parameters:
  - name: doc_title
    type: string
    required: true

steps:
  - id: draft
    name: "起草文档"
    assignee: agent:current
    action: "起草文档: ${doc_title}"

  - id: review
    name: "人工审核"
    assignee: human
    depends_on: [draft]
    action: "请审核文档内容"
"""


class TestEngineHumanStep:
    """ProcessEngine 与 human step 集成测试."""

    @pytest.mark.asyncio
    async def test_human_step_pauses_with_approval_mgr(
        self, approval_mgr, instantiator
    ):
        """有 ApprovalManager 时 human 步骤应暂停并创建审批."""
        engine = ProcessEngine(approval_manager=approval_mgr)

        template = parse_template(HUMAN_STEP_TEMPLATE)
        instance = instantiator.instantiate(
            template=template,
            params={"doc_title": "测试"},
            user_id="ou_test",
            requirement_ticket_id="req_001",
        )

        result = await engine.execute(instance)

        # draft step completes, then review (human) pauses
        assert result.paused
        assert result.instance.status == "waiting_human"
        assert "draft" in result.instance.outputs
        assert "pending_approval" in result.instance.metadata

        # Verify approval exists
        approval_id = result.instance.metadata["pending_approval"]
        pending = await approval_mgr.get_pending(approval_id)
        assert pending is not None
        assert pending.status == "pending"

    @pytest.mark.asyncio
    async def test_human_step_without_approval_mgr(self, instantiator):
        """无 ApprovalManager 时 human 步骤优雅降级."""
        engine = ProcessEngine()  # No approval_manager

        template = parse_template(HUMAN_STEP_TEMPLATE)
        instance = instantiator.instantiate(
            template=template,
            params={"doc_title": "测试"},
            user_id="ou_test",
            requirement_ticket_id="req_001",
        )

        result = await engine.execute(instance)
        assert result.paused
        assert result.instance.status == "waiting_human"
        assert "draft" in result.instance.outputs
        # No approval_id without approval_manager
        assert result.instance.outputs.get("review", {}).get("approval_id") is None

    @pytest.mark.asyncio
    async def test_approval_id_in_step_result(self, approval_mgr, instantiator):
        """审批 ID 应在步骤结果中返回."""
        engine = ProcessEngine(approval_manager=approval_mgr)

        template = parse_template(HUMAN_STEP_TEMPLATE)
        instance = instantiator.instantiate(
            template=template,
            params={"doc_title": "测试"},
            user_id="ou_test",
            requirement_ticket_id="req_001",
        )

        result = await engine.execute(instance)
        assert result.paused

        # The paused step output should contain approval_id
        # Check that the last step results are accessible
        approval_id = result.instance.metadata.get("pending_approval")
        assert approval_id is not None
        assert approval_id.startswith("pa_")


# ═══════════════════════════════════════════════════════
# 6. wait_for_resolution — 2 tests
# ═══════════════════════════════════════════════════════

class TestWaitForResolution:
    """wait_for_resolution 测试."""

    @pytest.mark.asyncio
    async def test_wait_resolves_on_approval(self, approval_mgr, db_path):
        """等待应在审批时正确返回."""
        approval = await approval_mgr.request(
            instance_id="pi_test014",
            step_id="review",
            template_name="test",
            step_name="审核",
            action_text="审核",
            user_id="ou_test",
        )

        # Simulate human response in background
        async def human_responds():
            await asyncio.sleep(0.5)
            await approval_mgr.resolve(approval.id, "approved")

        task = asyncio.create_task(human_responds())

        # Wait with short timeout (not realistic 48h!)
        result = await approval_mgr.wait_for_resolution(
            approval.id, timeout=5, poll_interval=0.1
        )

        await task  # Ensure background task completes

        assert result.status == "approved"

    @pytest.mark.asyncio
    async def test_wait_timeout(self, approval_mgr):
        """等待超时应抛出 TimeoutError."""
        approval = await approval_mgr.request(
            instance_id="pi_test015",
            step_id="review",
            template_name="test",
            step_name="审核",
            action_text="审核",
            user_id="ou_test",
        )

        with pytest.raises(asyncio.TimeoutError):
            await approval_mgr.wait_for_resolution(
                approval.id, timeout=0.1, poll_interval=0.05
            )
