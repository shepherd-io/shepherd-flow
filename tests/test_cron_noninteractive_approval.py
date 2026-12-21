"""cron 智能体轮次：非交互审批（立即 fail-closed）+ requester 归因（#302）。

缺陷（事故现场 · GitHub #302）::

    cron 唤起的智能体轮次触发了 SelfGuard P0（``code.modify``）：
    审批引擎发卡并同步等待 600s，而 cron 任务超时也是 600s ⇒ 任务必被
    自己的审批等死（kernel trace ``status=cancelled``），审批单在任务死后
    28s 才超时。同一张审批单的 ``requester`` 还是 ``agent:unknown``。

本文件把卡片验收机检化 · Acceptance:

    1. cron 智能体轮次触发危险工具（P0 审批）时**不发审批卡**、**立即拒绝**
       （fail-closed），approval 表无新增 pending，任务不因审批挂起；
    2. ``requester`` = 任务归属 profile（kernel 路径也设置会话归因），
       不再是 ``agent:unknown``；
    3. 作用域成对还原（外层已有的会话上下文不被污染）。
"""

from __future__ import annotations

import asyncio
import time

import pytest

from shepherd.approval.adapters import FeishuApprovalAdapter
from shepherd.approval.engine import ApprovalEngine
from shepherd.cron import executor as ex
from shepherd.security import self_guard as sg

OWNER = "cron-owner"
OUTER_CHAT = "oc_TEST_OUTER_SESSION"
OUTER_PROFILE = "outer-agent"
HOME_CHAT = "oc_TEST_HOME_CHAT"
HUMAN = "ou_TEST_HUMAN"


class _Wake:
    """唤醒替身：现场 id 由具现模块生成（runner 只读它）。"""

    session_id = "cron:wake-session-1"
    queued = None


class _CardRecorder:
    """假富形态出口：记录 (target, form) —— 用例据此断言「没发卡」。"""

    def __init__(self) -> None:
        self.sent: list[tuple[str, object]] = []

    async def __call__(self, target, form):
        self.sent.append((target, form))
        return {"code": 0, "data": {"message_id": "om_rec1"}}


def _guard_result() -> sg.GuardResult:
    """一个「框架源码修改」判据结果（触发 code.modify P0 审批的形态）。"""
    return sg.GuardResult(
        blocked=True,
        category="self_modify",
        decision="approval",
        reason="target path hits protected dir: src",
        matched="src/shepherd/x.py",
        mode=sg._MODE_PRODUCTION,
        operator=OWNER,
        operator_role="standard",
        target_class="other",
    )


def _job() -> dict:
    return {"id": "job-302", "name": "cron 审批回归", "owner": OWNER, "prompt": "go"}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """每例独立审批库 / 会话上下文 / 审批依赖 + 唤醒替身（不碰生产数据）。"""
    engine = ApprovalEngine(db_path=str(tmp_path / "approval.db"))
    rec = _CardRecorder()
    adapter = FeishuApprovalAdapter(rec, locale="zh", home_channel_fn=lambda: HOME_CHAT)
    saved = (sg._engine, sg._adapter, sg.APPROVAL_TTL_SECONDS)
    sg.set_approval_deps(engine, adapter)
    sg.set_session("", "")
    monkeypatch.setattr("shepherd.flow.avatar_wake.wake", lambda *a, **kw: _Wake())
    monkeypatch.setattr("shepherd.flow.avatar_wake.deliver", lambda *a, **kw: None)
    yield engine, rec
    sg._engine, sg._adapter, sg.APPROVAL_TTL_SECONDS = saved
    sg.set_session("", "")


# ══════════════════════════════════════════════════════════════════════
# 1 · cron 智能体轮次：P0 审批立即 fail-closed（不发卡 / 不等 / 不落 pending）
# ══════════════════════════════════════════════════════════════════════


async def test_cron_agent_run_denies_p0_immediately_without_card(monkeypatch, _isolated):
    """cron 轮次里触发 P0 审批：立即拒绝、不发卡、approval 表无新增 pending。"""
    engine, rec = _isolated
    # 事故口径：审批 TTL 600s == cron 默认 timeout 600s ⇒ 任何卡都会被等死。
    # 用例里把 TTL 缩到 3s（被抑制路径根本不读它）：真正的判据是「不得等待」——
    # 若回归，下面的 2s 上限先触发 ⇒ 立刻红，且不留下 600s 的等待线程拖住退出。
    monkeypatch.setattr(sg, "APPROVAL_TTL_SECONDS", 3)
    seen: dict = {}

    import shepherd.core.loop as loop_mod

    async def _fake_loop(prompt, config, **kwargs):
        seen["suppressed"] = sg.approval_requests_suppressed()
        seen["profile"] = sg.session_agent_profile()
        seen["chat"] = sg.session_chat_id()
        started = time.monotonic()
        # 工具层（terminal / write_file / patch）在判据 decision=approval 时
        # 走的就是这一个入口。
        seen["approved"] = await asyncio.wait_for(
            sg.request_code_modify_approval("terminal", "rm -rf /tmp/probe", _guard_result()),
            timeout=2.0,
        )
        seen["elapsed"] = time.monotonic() - started
        return "denied; moved on"

    monkeypatch.setattr(loop_mod, "agent_loop", _fake_loop)
    env = ex.OwnerEnvironment(owner=OWNER, config={"max_turns": 3})
    text = await ex.default_agent_runner(_job(), None, env=env)

    assert text == "denied; moved on", "任务必须继续收尾（不因审批挂起）"
    assert seen["suppressed"] is True, "cron 轮次必须处于「停用审批请求」作用域"
    assert seen["approved"] is False, "P0 必须立即 fail-closed"
    assert seen["elapsed"] < 1.0, "不得等待审批（事故里等了 600s）"
    assert engine.list_pending() == [], "approval 表不得新增 pending"
    assert rec.sent == [], "不得给人类发审批卡"
    assert (seen["profile"], seen["chat"]) == (OWNER, ""), (
        "会话归因 = 任务归属 profile（cron 无来源会话）；修前两者都是空 ⇒ agent:unknown"
    )
    assert sg.approval_requests_suppressed() is False, "作用域退出后必须还原"
    assert sg.session_agent_profile() == "", "作用域退出后必须还原"


# ══════════════════════════════════════════════════════════════════════
# 2 · requester = 归属 profile（kernel 路径也设置会话归因）
# ══════════════════════════════════════════════════════════════════════


async def test_cron_agent_run_records_owner_as_approval_requester(monkeypatch, _isolated):
    """审批落库的 ``requester`` = 任务归属 profile（不再是 ``agent:unknown``）。

    审批请求在 cron 作用域内已被停用（用例 1），所以这里在该作用域里**临时**
    解除抑制、走一遍真实审批落库路径，只读 ``requester`` / ``chat_id`` 两个
    字段后立即批准收尾 —— 验证的是「发生审批时归因是谁」，与用例 1 不冲突。
    """
    engine, rec = _isolated
    monkeypatch.setattr(sg, "APPROVAL_TTL_SECONDS", 20)
    seen: dict = {}

    import shepherd.core.loop as loop_mod

    async def _fake_loop(prompt, config, **kwargs):
        token = sg._APPROVAL_REQUESTS_SUPPRESSED.set(False)
        try:
            task = asyncio.create_task(
                sg.request_code_modify_approval("terminal", "git push --force", _guard_result())
            )
            deadline = time.monotonic() + 5
            pending: list = []
            while time.monotonic() < deadline and not pending:
                pending = engine.list_pending()
                await asyncio.sleep(0.02)
            assert pending, "审批单未落库（审批引擎 / 适配器未接通）"
            req = pending[0]
            seen["requester"] = req.requester
            seen["chat_id"] = req.chat_id
            seen["action"] = req.action
            assert await engine.resolve(req.id, "approve", decided_by=HUMAN) is True
            seen["approved"] = await asyncio.wait_for(task, timeout=5)
        finally:
            sg._APPROVAL_REQUESTS_SUPPRESSED.reset(token)
        return "ok"

    monkeypatch.setattr(loop_mod, "agent_loop", _fake_loop)
    env = ex.OwnerEnvironment(owner=OWNER, config={"max_turns": 3})
    assert await ex.default_agent_runner(_job(), None, env=env) == "ok"

    assert seen["requester"] == OWNER, (
        "审批 requester 必须是归属 profile（与网关路径同口径：裸 profile id）；"
        "修前 session 上下文为空 ⇒ 落库为 agent:unknown"
    )
    assert seen["requester"] != "agent:unknown"
    assert seen["chat_id"] == "", "cron 没有来源会话（不把卡片投进别人的会话）"
    assert seen["action"] == "code.modify"
    assert seen["approved"] is True


# ══════════════════════════════════════════════════════════════════════
# 3 · 作用域成对还原：外层已有的会话上下文不被污染
# ══════════════════════════════════════════════════════════════════════


async def test_cron_scope_restores_outer_session_context(monkeypatch):
    """外层会话上下文（如 run-once 由会话内工具触发）在 cron 作用域退出后原样还原。"""
    seen: dict = {}

    import shepherd.core.loop as loop_mod

    async def _fake_loop(prompt, config, **kwargs):
        seen["inside"] = (
            sg.session_agent_profile(),
            sg.session_chat_id(),
            sg.approval_requests_suppressed(),
        )
        return "ok"

    monkeypatch.setattr(loop_mod, "agent_loop", _fake_loop)
    sg.set_session(OUTER_CHAT, OUTER_PROFILE)  # 模拟外层会话上下文
    env = ex.OwnerEnvironment(owner=OWNER, config={"max_turns": 3})
    await ex.default_agent_runner(_job(), None, env=env)

    assert seen["inside"] == (OWNER, "", True), "作用域内：归因 = 归属 profile + 停用审批"
    assert (
        sg.session_agent_profile(),
        sg.session_chat_id(),
        sg.approval_requests_suppressed(),
    ) == (OUTER_PROFILE, OUTER_CHAT, False), "作用域退出后：外层上下文原样还原"
