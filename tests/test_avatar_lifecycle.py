"""C4 · 分身四层接线 · 验收单测 · Avatar lifecycle wiring (session == incarnation).

━━ **D2 修正（2026-09-14 · 卡 ``t_xxxxxxxx``）** ━━

本文件原按 C4的形态写成「**创建咽喉 = ``SessionManager``**」——
即**每个会话（含人类）都 acquire**。设计已收窄（v1.3 §二 / v1.6 §五 / v1.9 §三 D2）：

  · **人类通道**（本体）**不纳入**一次性具现管理 ⇒ **不记 / 不占 / 不入队 / 不发号**
  · **产生路径** = **具现模块的唤醒入口**（``flow/avatar_wake.py::wake``），
    由**系统调度入站**（牧笛）触发；网关**只调用**，不自造现场、不直接调 C4
  · 收尾路径**保留**（额度泄漏自检 / 历史记录 / 崩溃残留）

⇒ 下面标着「D2 修正版」的用例是**新的**判据；**本文件已没有**「人类会话会拿到号数」
   这类的断言（那是被修正的错）。

对应看板卡 ``t_xxxxxxxx``（C4）的 6 条验收标准（第 1 / 5 条已按 D2 更新）：

1. 单测：**产生路径真的调用 ``acquire``**（不是「函数存在」，是**有 caller**）
2. 单测：**超限 → 不启动但入队，且不丢**
3. ⭐ 单测：**三条结束路径（正常 / 挂起 / 失败）都释放额度**
4. ⭐ 单测：**异常结束不泄漏额度**（模拟抛异常 → 额度计数回到原值）
5. ⭐ **新增 grep 断言：生产代码里存在 caller** —— 防「孤儿能力」复发
6. 回归：**未超限行为完全不变** + 全量单测通过

设计依据 · Design:
  ``设计文档「本体身份与号数」`` 附录 C
  ``设计文档「批处理规模拆分」`` §三 C
  前序卡：C1 · C2 · C3

⚠️ 本文件的**第 5 条**是这次交付的重点：前三次「孤儿能力」都发生在
「模块做完了、测试全绿、但**没人调用**」——所以必须有**断言**盯着调用点，
而不是靠人记得。
"""

from __future__ import annotations

import ast
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from shepherd.flow import avatar as AV
from shepherd.flow import avatar_lifecycle as AL
from shepherd.flow import avatar_queue as AQ
from shepherd.flow import db as flow_db
from shepherd.flow import phase_approval as PA
from shepherd.gateway.adapter_base import (
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
)
from shepherd.gateway.core import (
    ContextAssembler,
    GatewayCore,
    SessionManager,
    create_gateway,
)
from shepherd.gateway.delivery import DeliveryEngine
from shepherd.gateway.markdown_compat import MarkdownCompat
from shepherd.gateway.router import AgentRouter
from shepherd.migration_runner import MigrationRunner

FRAMEWORK_ROOT = Path(AV.__file__).resolve().parents[3]
MIGRATIONS_DIR = str(FRAMEWORK_ROOT / "src" / "shepherd" / "migrations")
GATEWAY_CORE_PY = Path(AV.__file__).resolve().parents[1] / "gateway" / "core.py"
LIFECYCLE_PY = Path(AL.__file__)

HOST = "agent-a"


# ── helpers ──────────────────────────────────────────────────────────

def _limits(per_agent: int = 3, global_cap: int = 12, suspended: int = 20) -> AV.AvatarLimits:
    """显式上限（单测不依赖真实实例配置 · tests never touch the real instance）."""
    return AV.AvatarLimits(
        max_active_per_agent=per_agent,
        max_active_global=global_cap,
        max_suspended=suspended,
    )


def _raw(db_path: str, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _fill_quota(agent: str = HOST, limits: AV.AvatarLimits | None = None) -> None:
    """把某本体的活跃额度占满（3/3）· Fill the per-agent active quota."""
    limits = limits or _limits()
    for i, sid in enumerate(("s1", "s2", "s3")):
        outcome = AL.on_session_start(sid, agent, limits=limits, emit=False)
        assert outcome.outcome == AL.START_APPLIED, f"seed #{i} not admitted"


def _calls_inside(path: Path, func_name: str, attr_name: str) -> bool:
    """``func_name`` 的函数体内是否**真的调用了** ``attr_name``（AST 级断言）.

    比字符串 grep 强：不会被注释/文档串里的同名文字骗过去。
    同时认两种调用形态：``x.name(...)``（属性）与 ``name(...)``（本模块函数）。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name != func_name:
            continue
        for inner in ast.walk(node):
            if not isinstance(inner, ast.Call):
                continue
            func = inner.func
            if isinstance(func, ast.Attribute) and func.attr == attr_name:
                return True
            if isinstance(func, ast.Name) and func.id == attr_name:
                return True
    return False


def _called_attrs(path: Path) -> set[str]:
    """文件里所有被调用的属性名（``x.y(...)`` 的 ``y``）."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            names.add(node.func.attr)
    return names


def _defined_funcs(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        node.name for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def make_msg(**overrides) -> InboundMessage:
    defaults: dict = {
        "platform": "feishu",
        "message_id": "msg_001",
        "user_id": "ou_user1",
        "chat_id": "oc_chat1",
        "chat_type": "dm",
        "content": "hello",
    }
    defaults.update(overrides)
    return InboundMessage(**defaults)


def _record(agent: str, number: int):
    """取一条分身记录（不存在则 fail loudly —— 断言里不想写 Optional 噪音）."""
    incarnation = AV.get(agent, number)
    assert incarnation is not None, f"avatar {agent}#{number} not found"
    return incarnation


# ── fixtures ─────────────────────────────────────────────────────────

@pytest.fixture
def env(tmp_path, monkeypatch):
    """临时 flow.db + 临时 memory.db + 临时**配置根**（不碰生产实例）."""
    flow_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", flow_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", flow_path)

    memory_path = str(tmp_path / "memory.db")
    monkeypatch.setenv("SHEPHERD_DB_PATH", memory_path)
    MigrationRunner(db_path=memory_path, migrations_dir=MIGRATIONS_DIR).run_all()

    home = tmp_path / "home"
    (home / "profiles").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_HOME", str(home))

    flow_db.ensure_schema()
    return SimpleNamespace(flow=flow_path, memory=memory_path, home=home, tmp=tmp_path)


@pytest.fixture
def gateway_env(env, tmp_path):
    """一个真跑 ``GatewayCore.process()`` 的最小网关（mock 适配器 + 真实路由/会话）."""
    runtime = str(tmp_path / "runtime.db")
    adapter = MagicMock(spec=PlatformAdapter)
    adapter.platform_name.return_value = "mock"
    adapter.verify_request = AsyncMock(return_value=True)
    adapter.extract_message = AsyncMock(return_value=make_msg())
    adapter.extract_user = AsyncMock(
        return_value=PlatformUser(user_id="ou_user1", platform="mock")
    )
    adapter.send_message = AsyncMock(
        return_value=SendResult(success=True, message_id="msg_sent")
    )
    adapter.send_reaction = AsyncMock()
    return SimpleNamespace(adapter=adapter, runtime=runtime, env=env)


def _flute_raw(orig: dict | None = None) -> dict:
    """牧笛入站载荷 —— 网关据此把入站判为**系统调度通道**（D2）.

    Flute inbound payload: marks the inbound as a **system-scheduled** wake
    (the only channel that produces one-shot incarnations).
    """
    return {
        "_flute_original": orig or {
            "type": "request",
            "sender": "agent-a",
            "conversation_id": "conv-1",
        }
    }


async def _run_pipeline(
    gateway_env,
    agent: str = "agent-a",
    message_id: str = "msg_001",
    raw_payload: dict | None = None,
    on_agent=None,
):
    """跑一次网关管线（返回 ``(core, session_id)``）· Drive one gateway pipeline.

    ``raw_payload`` 为空 = **人类通道**入站（飞书/mock）；传 :func:`_flute_raw`
    = **系统调度通道**入站（牧笛）。``on_agent`` 在智能体真被执行时回调一次
    （用于观察「处理期间分身是否真的活着」）。
    """
    router = AgentRouter(mode="shared", db_path=gateway_env.runtime, profile_names=[agent])
    await router.set_binding("ou_user1", agent)

    async def fake_agent(user_message, config, **kwargs):
        if on_agent is not None:
            on_agent()
        return f"Response to: {user_message}"

    gateway_env.adapter.extract_message = AsyncMock(
        return_value=make_msg(message_id=message_id, raw_payload=raw_payload or {})
    )
    session_manager = SessionManager(db_path=gateway_env.runtime)
    session_manager.ensure_schema()
    core = GatewayCore(
        adapter=gateway_env.adapter,
        router=router,
        delivery=DeliveryEngine(),
        session_manager=session_manager,
        context_assembler=ContextAssembler(),
        markdown_compat=MarkdownCompat(),
        agent_fn=fake_agent,
        profile_config_loader=lambda pid: {
            "model": {"default": "test"}, "base_url": "http://localhost", "max_turns": 1,
        },
    )
    await core.process({"event": {"message": {"message_id": message_id}}})
    session_id = core.session_manager.current_session_id("ou_user1", "oc_chat1")
    return core, session_id


# ══════════════════════════════════════════════════════════════════════
# 验收 1 · 创建路径**真的调用** acquire（有 caller，不是「函数存在」）
# ══════════════════════════════════════════════════════════════════════

class TestCriterion1CreationPathCallsAcquire:
    """⭐ 验收 1（**D2 修正版**）：产生路径**真的有 caller**，且只有系统调度通道有.

    🔴 D2 收窄 —— 旧版把这个验收写成「跑网关管线（人类会话也走它）→ 必然多一条」，
    那正是被修正的错：**人类会话是本体，无号**。
    现在：**系统调度入站**（牧笛）→ 唤醒 → 有具现；**人类入站** → 什么都没有。
    """

    @pytest.mark.asyncio
    async def test_system_inbound_really_wakes_an_incarnation(self, gateway_env, env):
        """⭐ 真跑一遍网关管线（牧笛入站）→ ``avatar_incarnations`` **真的多一条**.

        「有 caller」的运行时证据：不是 ``acquire`` 存在，而是**有人调了它**，
        且现场 id 是**唤醒入口**生成的（``flute:<uuid4>``）—— 见下面两条断言。
        """
        _core, gateway_session_id = await _run_pipeline(
            gateway_env, raw_payload=_flute_raw()
        )

        rows = _raw(env.flow, "SELECT * FROM avatar_incarnations")
        assert len(rows) == 1, "系统调度入站没有产生具现 —— 「孤儿能力」复发了"
        row = rows[0]
        assert row["agent"] == "agent-a"
        assert row["number"] == 1
        assert row["scope"] == AV.SCOPE_FLUTE
        # 🔑 现场 id 由**唤醒入口**生成，**不是**网关会话 id（接线点搬家的证据）
        assert row["session_id"].startswith("flute:"), row["session_id"]
        assert row["session_id"] != gateway_session_id

    @pytest.mark.asyncio
    async def test_human_inbound_produces_nothing(self, gateway_env, env):
        """🔴 人类入站（飞书/mock）→ **不记 incarnation / 不占额度 / 不入队 / 不发号**."""
        _core, gateway_session_id = await _run_pipeline(gateway_env)

        assert _raw(env.flow, "SELECT * FROM avatar_incarnations") == []
        assert _raw(env.flow, "SELECT * FROM avatar_queue") == []
        assert AV.count_active("agent-a") == 0
        assert gateway_session_id, "关闭治理 ≠ 关闭业务：会话照常建立"

    @pytest.mark.asyncio
    async def test_human_inbound_does_not_enqueue_even_when_quota_is_full(self, gateway_env, env):
        """人类入站**连队都不排**（不是「超限才不记」）—— 排除是**通道级**的."""
        limits = _limits()
        _fill_quota("agent-a", limits=limits)
        assert AV.count_active("agent-a") == limits.max_active_per_agent

        await _run_pipeline(gateway_env)

        assert _raw(env.flow, "SELECT * FROM avatar_queue") == []
        assert len(_raw(env.flow, "SELECT * FROM avatar_incarnations")) \
            == limits.max_active_per_agent

    @pytest.mark.asyncio
    async def test_each_system_inbound_is_one_fresh_wake(self, gateway_env, env, monkeypatch):
        """一次唤醒 = 一个具现：同一会话两次系统入站 → **两个现场 + 两个号数**.

        ⚠️ 这与旧语义「同一会话只 acquire 一次」**相反**，且是设计要求：
        「号数跟着**唤醒段**走，不跟着会话走」（术语表 §8；D1 的 ``cron:<job id>``
        那个错就是「一个 job 固定一个 id」）。
        """
        calls: list[str] = []
        real_acquire = AV.acquire

        def spy(agent, **kwargs):
            calls.append(str(kwargs.get("session_id") or ""))
            return real_acquire(agent, **kwargs)

        monkeypatch.setattr(AV, "acquire", spy)

        _core, gateway_session_id = await _run_pipeline(
            gateway_env, message_id="msg_001", raw_payload=_flute_raw()
        )
        await _run_pipeline(gateway_env, message_id="msg_002", raw_payload=_flute_raw())

        rows = _raw(env.flow, "SELECT * FROM avatar_incarnations ORDER BY number")
        assert [r["number"] for r in rows] == [1, 2]
        assert len({r["session_id"] for r in rows}) == 2, "现场 id 被复用了"
        assert all(r["session_id"].startswith("flute:") for r in rows)
        assert all(r["session_id"] != gateway_session_id for r in rows)
        assert calls == [r["session_id"] for r in rows], "acquire 收到的不是现场 id"
        assert AV.count_active("agent-a") == 0, "两次唤醒都已交付 → 活跃额度归零"

    @pytest.mark.asyncio
    async def test_wake_is_live_during_processing_and_delivered_after(self, gateway_env, env):
        """⭐ 唤醒段：**处理期间**分身真的活着 → 处理结束即**交付**（额度不泄漏）."""
        live: list[int] = []
        _core, _ = await _run_pipeline(
            gateway_env,
            raw_payload=_flute_raw(),
            on_agent=lambda: live.append(AV.count_active("agent-a")),
        )

        assert live == [1], "处理期间没有活着的分身 —— 唤醒没有真生效"
        assert AV.count_active("agent-a") == 0, "唤醒段没有交付 —— 额度泄漏"
        row = _raw(env.flow, "SELECT * FROM avatar_incarnations")[0]
        assert row["ended_at"], "交付后没记「止」"
        assert row["state"] == AV.STATE_RELEASED

    @pytest.mark.asyncio
    async def test_session_end_hook_still_closes_registered_records(self, gateway_env, env):
        """收尾层保留：以**该会话 id** 登记过的记录（历史 / 崩溃残留）封存时必须闭合."""
        core, session_id = await _run_pipeline(gateway_env)
        # 人类入站不产生具现（D2）—— 这里手工造一条「历史遗留」记录
        AL.on_session_start(session_id, "agent-a", limits=_limits(), emit=False)
        assert AV.count_active("agent-a") == 1

        assert core.session_manager.end_session("ou_user1", "oc_chat1") is True

        assert AV.count_active("agent-a") == 0
        row = _raw(env.flow, "SELECT * FROM avatar_incarnations")[0]
        assert row["ended_at"], "会话封了但分身没记「止」—— 额度泄漏"
        assert row["state"] == AV.STATE_RELEASED

    def test_lifecycle_bridge_calls_the_c1_c2_c3_apis(self):
        """接线层自己必须**真的调用** C1/C2/C3 的现成接口（不另起一套）."""
        called = _called_attrs(LIFECYCLE_PY)
        for api in ("acquire", "enqueue_deferred", "end_incarnation", "cancel", "release"):
            assert api in called, f"接线层没有调用 {api} —— 那它就不是接线层"


# ══════════════════════════════════════════════════════════════════════
# 验收 2 · 超限 → 不启动但入队，且不丢
# ══════════════════════════════════════════════════════════════════════

class TestCriterion2OverQuotaEnqueuesNotDropped:

    def test_over_quota_does_not_start_but_enqueues(self, env):
        """⭐ 超限 → **不启动**（无号数、活跃数不变）+ **入队**（持久、不丢）."""
        limits = _limits()
        _fill_quota(limits=limits)
        assert AV.count_active(HOST) == 3

        outcome = AL.on_session_start(
            "s-overflow", HOST, story_id="story-x", limits=limits, emit=False,
        )

        assert outcome.outcome == AL.START_DEFERRED
        assert not outcome.started
        assert outcome.deferred
        # 不启动：没有第 4 条记录，活跃数仍是 3
        assert AV.count_active(HOST) == 3
        assert AL.open_incarnations("s-overflow", agent=HOST) == []
        # 入队：队列项带着「是谁、哪条脉络、哪个具现」
        assert outcome.queued is not None
        assert outcome.queued.story_id == "story-x"
        assert outcome.queued.session_id == "s-overflow"
        assert outcome.queued.state == AQ.QUEUE_WAITING

    def test_deferred_entry_is_persisted_in_flow_db(self, env):
        """「不丢」的判据是**落库**，不是内存对象还在."""
        limits = _limits()
        _fill_quota(limits=limits)
        outcome = AL.on_session_start("s-overflow", HOST, limits=limits, emit=False)

        rows = _raw(env.flow, "SELECT * FROM avatar_queue WHERE id = ?", (outcome.queued.id,))
        assert len(rows) == 1
        assert rows[0]["state"] == AQ.QUEUE_WAITING
        assert rows[0]["deferred_reason"] == AV.DEFER_ACTIVE_PER_AGENT
        assert rows[0]["session_id"] == "s-overflow"

    def test_reentry_does_not_duplicate_queue_entry(self, env):
        """同一具现重复进入 → **不重复入队**（否则队列会被同一个任务灌满）."""
        limits = _limits()
        _fill_quota(limits=limits)

        first = AL.on_session_start("s-overflow", HOST, limits=limits, emit=False)
        second = AL.on_session_start("s-overflow", HOST, limits=limits, emit=False)
        third = AL.on_session_start("s-overflow", HOST, limits=limits, emit=False)

        assert first.outcome == second.outcome == third.outcome == AL.START_DEFERRED
        assert second.queued.id == first.queued.id
        assert AQ.count_waiting(HOST) == 1

    def test_full_quota_then_release_promotes_the_queued_session(self, env):
        """⭐ 端到端活性：超限入队 → 一个分身结束 → **队列头真的起来了**（不饿死）."""
        limits = _limits()
        _fill_quota(limits=limits)
        queued = AL.on_session_start(
            "s-overflow", HOST, story_id="story-x", limits=limits, emit=False,
        )
        assert queued.deferred

        AL.on_session_end("s1", reason="ttl", limits=limits, emit=False)

        assert AQ.count_waiting(HOST) == 0
        revived = AV.list_incarnations(HOST, active_only=True)
        by_session = {i.session_id: i for i in revived}
        assert "s-overflow" in by_session, "排了队却永远不执行 —— 饿死"
        assert by_session["s-overflow"].story_id == "story-x"


# ══════════════════════════════════════════════════════════════════════
# 验收 3 · ⭐ 三条结束路径（正常 / 挂起 / 失败）都释放额度
# ══════════════════════════════════════════════════════════════════════

class TestCriterion3ThreeEndPathsReleaseQuota:

    def test_normal_finish_releases_quota(self, env):
        AL.on_session_start("s1", HOST, limits=_limits(), emit=False)
        outcomes = AL.on_session_end("s1", reason="ttl", limits=_limits(), emit=False)

        assert len(outcomes) == 1 and outcomes[0].released
        assert AV.count_active(HOST) == 0
        record = _record(HOST, 1)
        assert record.state == AV.STATE_RELEASED
        assert record.end_reason == "ttl"

    def test_suspend_releases_active_quota_and_occupies_suspended(self, env):
        """挂起 = **让出活跃额度**、改占挂起上限（否则「挂着等审批」必然死锁）."""
        AL.on_session_start("s1", HOST, limits=_limits(), emit=False)
        AL.on_session_end(
            "s1", mode=AL.MODE_SUSPEND, note="等人类批复", limits=_limits(), emit=False,
        )

        assert AV.count_active(HOST) == 0
        assert AV.count_suspended(HOST) == 1
        record = _record(HOST, 1)
        assert record.state == AV.STATE_SUSPENDED
        assert record.ended_at == "", "挂起不是结束：记录仍未闭合"

    def test_failed_recovery_releases_quota(self, env):
        AL.on_session_start("s1", HOST, limits=_limits(), emit=False)
        outcomes = AL.on_session_failed("s1", error="boom", limits=_limits(), emit=False)

        assert len(outcomes) == 1 and outcomes[0].released
        assert AV.count_active(HOST) == 0
        assert _record(HOST, 1).end_reason == AL.END_REASON_FAILED

    def test_pending_approval_auto_suspends_instead_of_releasing(self, env):
        """⭐ 挂起判据：该具现所属 **Story 上有未决 B 类审批** → 挂起（不是结束）.

        这正是附录 C.3 ① 说的死锁场景：会话在等批复时若继续占活跃额度，
        3 个就把额度占满，而审批又在等额度 —— 谁都不动。
        """
        story = flow_db.create_story(title="等放行", content="等放行")
        PA.request_phase_approval(
            story.id, phase="", action=PA.ACTION_PHASE_GATE, reason="请放行", emit=False,
        )

        AL.on_session_start("s1", HOST, story_id=story.id, limits=_limits(), emit=False)
        outcomes = AL.on_session_end("s1", story_id=story.id, limits=_limits(), emit=False)

        assert outcomes and outcomes[0].mode == AL.MODE_SUSPEND
        assert AV.count_active(HOST) == 0
        assert AV.count_suspended(HOST) == 1

    def test_no_pending_approval_releases_by_default(self, env):
        """反面对照：没有未决审批 → 正常释放（挂起判据不能凭空成立）."""
        AL.on_session_start("s1", HOST, story_id="story-nobody", limits=_limits(), emit=False)
        outcomes = AL.on_session_end(
            "s1", story_id="story-nobody", limits=_limits(), emit=False,
        )

        assert outcomes and outcomes[0].mode == AL.MODE_RELEASE
        assert AV.count_active(HOST) == 0
        assert AV.count_suspended(HOST) == 0

    def test_all_incarnations_of_one_session_end_together(self, env):
        """同一会话承载多个本体的分身 → 结束时要**全部**释放（漏一条就是泄漏）."""
        limits = _limits()
        AL.on_session_start("s1", HOST, limits=limits, emit=False)
        AL.on_session_start("s1", "promo-sheep", limits=limits, emit=False)

        outcomes = AL.on_session_end("s1", limits=limits, emit=False)

        assert len(outcomes) == 2
        assert AV.count_active(HOST) == 0
        assert AV.count_active("promo-sheep") == 0


# ══════════════════════════════════════════════════════════════════════
# 验收 4 · ⭐ 异常结束不泄漏额度
# ══════════════════════════════════════════════════════════════════════

class TestCriterion4AbnormalEndDoesNotLeakQuota:

    def test_end_path_exception_still_releases(self, env, monkeypatch):
        """⭐ C3 结束路径抛异常 → 兜底释放，额度计数**回到原值**."""
        limits = _limits()
        AL.on_session_start("s1", HOST, limits=limits, emit=False)
        AL.on_session_start("s2", HOST, limits=limits, emit=False)
        assert AV.count_active(HOST) == 2

        def _dead(*_a, **_k):
            raise RuntimeError("simulated queue failure")

        monkeypatch.setattr(AQ, "end_incarnation", _dead)
        outcomes = AL.on_session_failed("s1", error="simulated", limits=limits, emit=False)

        assert outcomes and outcomes[0].released
        assert AV.count_active(HOST) == 1, "异常结束泄漏了额度"

    def test_promotion_exception_still_releases(self, env, monkeypatch):
        """提升（拉起队列头）坏了 ≠ 额度没释放 —— 两件事分开兜底."""
        limits = _limits()
        AL.on_session_start("s1", HOST, limits=limits, emit=False)

        def _dead(*_a, **_k):
            raise RuntimeError("simulated promotion failure")

        monkeypatch.setattr(AQ, "promote_next", _dead)
        outcomes = AL.on_session_end("s1", limits=limits, emit=False)

        assert outcomes and outcomes[0].released
        assert AV.count_active(HOST) == 0

    def test_bridge_never_raises_into_the_caller(self, env, monkeypatch):
        """接线层**永不抛进业务路径**（但要记 ERROR，不静默）."""
        limits = _limits()
        AL.on_session_start("s1", HOST, limits=limits, emit=False)

        monkeypatch.setattr(AQ, "end_incarnation", lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("boom")))
        monkeypatch.setattr(AV, "release", lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("boom too")))

        outcomes = AL.on_session_failed("s1", limits=limits, emit=False)  # 不抛
        assert len(outcomes) == 1
        assert outcomes[0].released is False  # 诚实报告：这次真的没释放成

    def test_scan_failure_does_not_raise(self, env, monkeypatch):
        """连「查记录」都坏了也不能抛：调用方是消息热路径."""
        monkeypatch.setattr(AV, "list_incarnations",
                            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("scan boom")))
        assert AL.on_session_end("s1", limits=_limits(), emit=False) == []

    def test_orphan_reclaim_releases_abandoned_incarnation(self, env):
        """⭐ 额度泄漏自检：会话已不在，但分身仍活跃 → 释放（不留永久占用）."""
        limits = _limits()
        AL.on_session_start("s-gone", HOST, limits=limits, emit=False)
        assert AV.count_active(HOST) == 1

        reclaimed = AL.reclaim_orphans(
            is_session_open=lambda sid: False, limits=limits, emit=False,
        )

        assert len(reclaimed) == 1 and reclaimed[0].released
        assert AV.count_active(HOST) == 0

    def test_orphan_reclaim_never_kills_a_live_session(self, env):
        """判定说「还活着」→ 一条都不许动（宁可漏判，不可误杀）."""
        limits = _limits()
        AL.on_session_start("s-live", HOST, limits=limits, emit=False)

        assert AL.reclaim_orphans(
            is_session_open=lambda sid: True, limits=limits, emit=False,
        ) == []
        assert AV.count_active(HOST) == 1

    def test_orphan_reclaim_skips_when_probe_fails(self, env):
        """探针抛异常 → 跳过该条（不误杀），也不抛给调用方."""
        limits = _limits()
        AL.on_session_start("s1", HOST, limits=limits, emit=False)

        def _boom(_sid):
            raise RuntimeError("probe exploded")

        assert AL.reclaim_orphans(is_session_open=_boom, limits=limits, emit=False) == []
        assert AV.count_active(HOST) == 1

    @pytest.mark.asyncio
    async def test_session_sealing_survives_bridge_failure(self, gateway_env, env, monkeypatch):
        """⭐ 治理层坏了**不能**让业务层停摆：会话照常封存."""
        core, session_id = await _run_pipeline(gateway_env)
        # 造一条「要收尾」的记录（历史遗留 / 长期登记），让收尾层真的干事
        AL.on_session_start(session_id, "agent-a", limits=_limits(), emit=False)
        assert AV.count_active("agent-a") == 1

        def _dead(*_a, **_k):
            raise RuntimeError("avatar layer down")

        monkeypatch.setattr(AL, "on_session_end", _dead)
        assert core.session_manager.end_session("ou_user1", "oc_chat1") is True


# ══════════════════════════════════════════════════════════════════════
# 验收 5 · ⭐ grep 断言：**生产代码里存在 caller** —— 防「孤儿能力」复发
# ══════════════════════════════════════════════════════════════════════

class TestCriterion5ProductionCallersExist:
    """前三次「孤儿能力」的病根都是**没人调用** —— 所以必须有断言盯着调用点.

    断言用 AST（不是字符串 grep）：注释/文档串里的同名文字不算数，
    「定义了同名函数」也不算数 —— 必须**在真实方法的函数体里被调用**。
    """

    def test_creation_path_goes_through_the_wake_entry(self):
        """🔴 **D2 的接线点**：产生路径 = 管线 → ``_wake_avatar_incarnation`` →
        **唤醒入口**（``avatar_wake.wake``），而**不是**网关直接调 C4。

        （旧断言是 ``_run_processing_pipeline → _start_avatar_incarnation →
        on_session_start``，那正是被收窄掉的错位接线。）
        """
        assert _calls_inside(GATEWAY_CORE_PY, "_run_processing_pipeline",
                             "_wake_avatar_incarnation")
        assert _calls_inside(GATEWAY_CORE_PY, "_wake_avatar_incarnation", "wake")
        assert _calls_inside(GATEWAY_CORE_PY, "_deliver_avatar_incarnation", "deliver")
        # 网关里**不再有**对 C4 产生接口的直接调用（接线点已搬到唤醒入口）
        assert "on_session_start" not in _called_attrs(GATEWAY_CORE_PY)

    def test_end_path_calls_on_session_end_in_every_end_point(self):
        """结束的每个咽喉都要接：自动封存 / 显式封存 / 遗弃回收."""
        for func in ("_seal_record", "end_session", "_end_avatar_incarnation"):
            assert _calls_inside(GATEWAY_CORE_PY, func, "_end_avatar_incarnation") \
                or func == "_end_avatar_incarnation", f"{func} 没接结束路径"
        assert "on_session_end" in _called_attrs(GATEWAY_CORE_PY)

    def test_crash_recovery_path_releases_abandoned_incarnations(self):
        assert _calls_inside(GATEWAY_CORE_PY, "get_or_create", "_end_avatar_incarnation")

    def test_startup_self_check_is_wired_not_just_defined(self):
        """③ 额度泄漏自检必须在**启动路径**上被调用（不能只是存在）."""
        assert _calls_inside(GATEWAY_CORE_PY, "create_gateway", "_reclaim_avatar_orphans")
        assert "reclaim_orphans" in _called_attrs(GATEWAY_CORE_PY)

    def test_wiring_is_a_call_not_a_local_stub(self):
        """网关里不能自己定义一份同名实现 —— 那等于又造了一份「能力」.

        含 **D2**：网关也**不许自己造现场 id**（``wake`` / ``deliver`` /
        ``new_scene_id`` 都属具现模块）—— 只调用，不重写。
        """
        defined = _defined_funcs(GATEWAY_CORE_PY)
        assert "on_session_start" not in defined
        assert "on_session_end" not in defined
        assert "reclaim_orphans" not in defined
        assert "wake" not in defined
        assert "deliver" not in defined
        assert "new_scene_id" not in defined
        assert "new_scene_id" not in _called_attrs(GATEWAY_CORE_PY)


# ══════════════════════════════════════════════════════════════════════
# 验收 6 · 回归：未超限行为完全不变
# ══════════════════════════════════════════════════════════════════════

class TestCriterion6Regression:

    def test_under_quota_behaves_exactly_as_before(self, env):
        """未超限：正常启动、号数从 1 开始、**不排队不落库**."""
        outcome = AL.on_session_start("s1", HOST, limits=_limits(), emit=False)

        assert outcome.outcome == AL.START_APPLIED
        assert outcome.queued is None
        assert outcome.incarnation.number == 1
        assert _raw(env.flow, "SELECT * FROM avatar_queue") == []

    def test_end_without_incarnation_is_a_noop(self, env):
        """没有登记过分身的会话结束 → 什么都不发生（不凭空造记录）."""
        assert AL.on_session_end("never-seen", limits=_limits(), emit=False) == []
        assert _raw(env.flow, "SELECT * FROM avatar_incarnations") == []

    def test_start_without_identity_is_skipped_not_crashed(self, env):
        """缺 agent（未路由成功 / 纯内存模式）→ 跳过并记日志，不抛不写."""
        outcome = AL.on_session_start("s1", "", limits=_limits(), emit=False)
        assert outcome.outcome == AL.START_SKIPPED
        assert _raw(env.flow, "SELECT * FROM avatar_incarnations") == []

    def test_session_manager_without_recoverable_session_still_works(self, env, tmp_path):
        """会话管理器的原有语义不变（返回 id / 复用 / 封存），只是多了一次记账.

        ⚠️ 复用现在要求「同一智能体」：空 profile 的入站（路由之前）一律开新会话
        （fail-closed，见 test_session_lineage.TestSessionScope）。所以这里按同一
        profile 调用 —— 被测的是会话管理器语义，不是跨 profile 串号。
        """
        runtime = str(tmp_path / "rt.db")
        sm = SessionManager(db_path=runtime, ttl=999999)
        sm.ensure_schema()
        first = sm.get_or_create("ou_a", "oc_a", "dm", profile_id="agent-a")
        assert sm.get_or_create("ou_a", "oc_a", "dm", profile_id="agent-a") == first
        assert sm.active_count == 1
        assert sm.maybe_end(first, token_usage=0, budget=100000) is False

    def test_crash_recovery_releases_abandoned_and_keeps_creating(self, env, tmp_path):
        """⭐ 崩溃后被遗弃的具现：下次 ``get_or_create`` 顺手封存 + **释放额度**.

        「遗弃」= 未封存且**已过恢复窗口**（``INTERRUPTED_MAX_AGE``，48h）——
        它们不会被复活（"can't be mis-revived"），必须当场封存并释放分身。
        """
        runtime = str(tmp_path / "rt.db")
        sm = SessionManager(db_path=runtime)
        sm.ensure_schema()
        stale = sm.get_or_create("ou_a", "oc_a", "dm", profile_id=HOST)
        sm.update_session_profile(stale, HOST)
        # 该具现登记了分身，然后「进程崩了」——没人走到结束路径
        AL.on_session_start(stale, HOST, limits=_limits(), emit=False)
        assert AV.count_active(HOST) == 1

        sm._sessions.clear()  # 模拟重启：内存缓存没了
        # 做旧到恢复窗口之外（> 48h）→ 判定为「不该复活的遗弃会话」
        with sm._db_connect() as conn:
            conn.execute(
                "UPDATE sessions SET updated_at = datetime('now','localtime','-3 days') "
                "WHERE id = ?",
                (stale,),
            )
        fresh = sm.get_or_create("ou_a", "oc_a", "dm", profile_id=HOST)

        assert fresh != stale
        assert AV.count_active(HOST) == 0, "遗弃的具现没有释放额度 —— 永久泄漏"

    def test_create_gateway_reclaims_orphans_at_startup(self, gateway_env, env):
        """启动自愈：会话早已不在，但分身仍活跃 → 上线即回收."""
        orphan_session = "session-that-never-existed"
        AL.on_session_start(orphan_session, HOST, limits=_limits(), emit=False)
        assert AV.count_active(HOST) == 1

        create_gateway(
            gateway_env.adapter,
            db_path=str(env.memory),
            runtime_db_path=str(gateway_env.runtime),
        )

        assert AV.count_active(HOST) == 0
