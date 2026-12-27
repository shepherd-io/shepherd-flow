"""D2 · C4 接线收窄 · 验收单测 · Narrowing the avatar wiring（卡 ``t_xxxxxxxx``）.

依据 · Design:
  ``设计文档「具现线程模型」`` §二 —— 两条平行通道，**不交叉**
  ``设计文档「具现线程模型」`` §五 4 —— 「``SessionManager`` 只服务长期具现」
  ``设计文档「具现线程模型」`` §三 **D2**
  术语表 ``设计文档「具现术语表」`` §6 / §7 / §9

修的是什么（卡上原文）:

  已落地的 C4把 ``on_session_start`` 接在 ``SessionManager`` 上 ——
  **每一个会话创建都会 ``acquire``**（分号 + 占额度）。三个后果：

    ① 人类会话被纳入了一次性具现管理（**不该**）
    ② 与既有决策「**本体无号、分身有号**」冲突 —— 人类会话也会拿到号数
    ③ **真正该管的「系统调度路径」反而没接**

三条验收标准:

  1. 人类会话（``get_or_create`` 路径）**不产生** ``avatar_incarnations`` 记录、**不占**额度
  2. **唤醒路径真的产生记录**（真跑管线，不是「函数存在」）；
     且 ⭐ **AST 级 caller 断言**：**接线点在唤醒入口的调用链上**
  3. 回归：全量单测通过

⚠️ 本文件的 AST 断言不是字符串 grep：注释 / 文档串里的同名文字不算数，
   「定义了同名函数」也不算数 —— 必须**在真实方法的函数体里被调用**。
"""

from __future__ import annotations

import ast
import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from shepherd.flow import avatar as AV
from shepherd.flow import avatar_lifecycle as AL
from shepherd.flow import avatar_queue as AQ
from shepherd.flow import avatar_wake as AW
from shepherd.flow import db as flow_db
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
    _inbound_channel,
    _system_waker,
)
from shepherd.gateway.delivery import DeliveryEngine
from shepherd.gateway.markdown_compat import MarkdownCompat
from shepherd.gateway.router import AgentRouter
from shepherd.migration_runner import MigrationRunner

FRAMEWORK_ROOT = Path(AV.__file__).resolve().parents[3]
MIGRATIONS_DIR = str(FRAMEWORK_ROOT / "src" / "shepherd" / "migrations")
GATEWAY_CORE_PY = Path(AV.__file__).resolve().parents[1] / "gateway" / "core.py"
LIFECYCLE_PY = Path(AL.__file__)
WAKER_PY = Path(AW.__file__)

HOST = "agent-a"

#: 现场 id 里「唤醒源前缀」的形态：``<唤醒源>:<uuid4>``。
#: 🔴 网关**不许**自己拼这个串（造现场是具现模块的职责）—— 见验收 2 的第三条断言。
_SCENE_LITERAL = re.compile(r"^(thread|cron|delegation|flute):")


# ── helpers ──────────────────────────────────────────────────────────

def _limits(per_agent: int = 3, global_cap: int = 12, suspended: int = 20) -> AV.AvatarLimits:
    """显式上限（单测不依赖真实实例配置）· Explicit limits. tests never touch the real instance."""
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


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _funcs(path: Path) -> list:
    return [
        node for node in ast.walk(_parse(path))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _calls_inside(path: Path, func_name: str, attr_name: str) -> bool:
    """``func_name`` 的函数体内是否**真的调用了** ``attr_name``（AST 级）."""
    for node in _funcs(path):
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
    names: set[str] = set()
    for node in ast.walk(_parse(path)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            names.add(node.func.attr)
    return names


def _call_kwargs(path: Path, func_name: str, attr_name: str) -> list[set[str]]:
    """``func_name`` 体内每一处 ``attr_name(...)`` 调用所带的**关键字参数名**."""
    found: list[set[str]] = []
    for node in _funcs(path):
        if node.name != func_name:
            continue
        for inner in ast.walk(node):
            if not isinstance(inner, ast.Call):
                continue
            func = inner.func
            hit = (
                (isinstance(func, ast.Attribute) and func.attr == attr_name)
                or (isinstance(func, ast.Name) and func.id == attr_name)
            )
            if hit:
                found.append({kw.arg for kw in inner.keywords if kw.arg})
    return found


def _string_constants(path: Path, func_name: str) -> list[str]:
    """``func_name`` 体内的字符串字面量（用于查「自造现场 id」这类硬编码）."""
    out: list[str] = []
    for node in _funcs(path):
        if node.name != func_name:
            continue
        for inner in ast.walk(node):
            if isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                out.append(inner.value)
    return out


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


def _flute_raw(conv: str = "conv-1") -> dict:
    """牧笛入站载荷 = **系统调度通道**（唯一会产生具现的入站）."""
    return {
        "_flute_original": {
            "type": "request",
            "sender": "agent-a",
            "conversation_id": conv,
        }
    }


# ── fixtures ─────────────────────────────────────────────────────────

@pytest.fixture
def env(tmp_path, monkeypatch):
    """临时 flow.db + 临时 memory.db + 临时配置根（不碰生产实例）."""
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


async def _run_pipeline(
    gateway_env,
    raw_payload: dict | None = None,
    message_id: str = "msg_001",
    on_agent=None,
):
    """跑一次网关管线（返回 ``(core, 网关会话 id)``）.

    ``raw_payload`` 空 = **人类通道**入站；传 :func:`_flute_raw` = **系统调度通道**入站。
    """
    router = AgentRouter(mode="shared", db_path=gateway_env.runtime, profile_names=[HOST])
    await router.set_binding("ou_user1", HOST)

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
    return core, session_manager.current_session_id("ou_user1", "oc_chat1")


# ══════════════════════════════════════════════════════════════════════
# 验收 1 · 人类会话排除在一次性具现管理之外
#     —— 不记 incarnation / 不占额度 / 不入队 / 不发号
# ══════════════════════════════════════════════════════════════════════

class TestCriterion1HumanChannelExcluded:

    def test_only_the_system_channel_is_managed(self):
        """通道取值表：**只有系统调度通道**纳管；未知通道默认**不**纳管."""
        assert AL.CHANNEL_HUMAN in AL.CHANNELS
        assert AL.CHANNEL_SYSTEM in AL.CHANNELS
        assert AL.MANAGED_CHANNELS == (AL.CHANNEL_SYSTEM,)
        assert AL.is_managed_channel(AL.CHANNEL_SYSTEM) is True
        assert AL.is_managed_channel(AL.CHANNEL_HUMAN) is False
        assert AL.is_managed_channel("some-new-platform") is False, \
            "未知通道默认纳管 ⇒ 新平台会被静默套上号数"

    def test_human_channel_has_no_waker_in_the_closed_set(self):
        """「人类通道不在唤醒源里」是**取值层面**的事实（术语表 §7）.

        ⇒ 人类入站**拿不到合法 waker** ⇒ 不唤醒。排除不是靠调用方记得少写一行。
        """
        assert "human" not in AW.VALID_WAKERS
        assert AW.VALID_WAKERS == ("thread", "cron", "delegation", "flute")

    def test_classifier_splits_inbound_by_channel(self):
        """分类器：牧笛入站 = 系统调度通道；飞书/mock 入站 = 人类通道（无唤醒源）."""
        assert _inbound_channel(make_msg(raw_payload=_flute_raw())) == AL.CHANNEL_SYSTEM
        assert _system_waker(make_msg(raw_payload=_flute_raw())) == AW.WAKER_FLUTE
        assert _inbound_channel(make_msg()) == AL.CHANNEL_HUMAN
        assert _system_waker(make_msg()) == ""

    def test_classifier_asks_the_shared_vocabulary(self):
        """⭐ 分类器必须问**共享的通道取值表**，不能自己写一套等价判断.

        （架构建模最恨的形态：每个模块自己发明一份「谁纳管」的判定。）
        """
        assert _calls_inside(GATEWAY_CORE_PY, "_system_waker", "is_managed_channel")
        assert _calls_inside(GATEWAY_CORE_PY, "_system_waker", "_inbound_channel")
        assert _calls_inside(
            GATEWAY_CORE_PY, "_wake_avatar_incarnation", "_system_waker"
        ), "唤醒前没有问通道 ⇒ 人类入站也会被唤醒"

    @pytest.mark.asyncio
    async def test_human_inbound_produces_no_record_and_no_quota(self, gateway_env, env):
        """⭐ 真跑管线（人类入站）→ **0 条记录 / 0 占额 / 0 排队**，会话照常建立."""
        _core, session_id = await _run_pipeline(gateway_env)

        assert _raw(env.flow, "SELECT * FROM avatar_incarnations") == []
        assert _raw(env.flow, "SELECT * FROM avatar_queue") == []
        assert AV.count_active(HOST) == 0
        assert session_id, "人类侧行为不变：会话照常建立"

    @pytest.mark.asyncio
    async def test_human_inbound_is_not_enqueued_even_when_quota_full(self, gateway_env, env):
        """人类入站**连队都不排** —— 排除是**通道级**的，不是「超限才不记」."""
        limits = _limits()
        for sid in ("s1", "s2", "s3"):
            assert AL.on_session_start(sid, HOST, limits=limits, emit=False).started
        assert AV.count_active(HOST) == 3

        await _run_pipeline(gateway_env)

        assert _raw(env.flow, "SELECT * FROM avatar_queue") == []
        assert len(_raw(env.flow, "SELECT * FROM avatar_incarnations")) == 3

    def test_session_manager_path_produces_no_incarnation(self, env, tmp_path):
        """🔴 直击卡上的措辞：``SessionManager.get_or_create`` 路径**不产生**记录。

        （旧接线正是挂在这里 ⇒ 建会话即 acquire。）
        """
        sm = SessionManager(db_path=str(tmp_path / "rt.db"))
        sm.ensure_schema()
        sid = sm.get_or_create("ou_a", "oc_a", "dm", profile_id=HOST)
        sm.update_session_profile(sid, HOST)

        assert AV.count_active(HOST) == 0
        assert _raw(env.flow, "SELECT * FROM avatar_incarnations") == []

        assert sm.end_session("ou_a", "oc_a") is True
        assert _raw(env.flow, "SELECT * FROM avatar_incarnations") == []

    def test_gateway_never_calls_c4_start_directly(self):
        """🔴 收窄的结构性证据：网关里**不再有** ``on_session_start`` 这个调用点.

        产生路径必须经过唤醒入口 —— 否则「接线点」就没搬。
        """
        assert "on_session_start" not in _called_attrs(GATEWAY_CORE_PY)
        assert not _calls_inside(
            GATEWAY_CORE_PY, "_run_processing_pipeline", "on_session_start"
        )


# ══════════════════════════════════════════════════════════════════════
# 验收 2 · 唤醒路径真的产生记录 + ⭐ 接线点在唤醒入口的调用链上
# ══════════════════════════════════════════════════════════════════════

class TestCriterion2WiringPointIsTheWakeEntry:

    def test_wake_entry_is_the_one_that_calls_c4_start(self):
        """⭐ 接线点 = **唤醒入口的调用链上**：``avatar_wake.wake`` 体内调用
        ``on_session_start``（且现场 id 由 ``new_scene_id`` 在这里生成）。"""
        assert _calls_inside(WAKER_PY, "wake", "on_session_start")
        assert _calls_inside(WAKER_PY, "wake", "new_scene_id")
        # 网关里没有 ``on_session_start`` 调用点（上一条验收已断言），而它在这里 ⇒
        # **唯一的生产接线点就在唤醒入口内**。

    def test_gateway_reaches_c4_only_through_the_wake_entry(self):
        """⭐ 调用链：管线 → ``_wake_avatar_incarnation`` → ``wake``；

        且**交付**走 ``avatar_wake.deliver``（唤醒对的另一半，不另起一套收尾）。
        """
        assert _calls_inside(
            GATEWAY_CORE_PY, "_run_processing_pipeline", "_wake_avatar_incarnation"
        )
        assert _calls_inside(GATEWAY_CORE_PY, "_wake_avatar_incarnation", "wake")
        assert _calls_inside(
            GATEWAY_CORE_PY, "_deliver_avatar_incarnation", "deliver"
        )
        assert _calls_inside(
            GATEWAY_CORE_PY, "_run_processing_pipeline", "_deliver_avatar_incarnation"
        ), "唤醒了却没交付 ⇒ 额度会被永久占住"

    def test_wake_call_carries_no_caller_made_scene_id(self):
        """🔴 调用方**不该、也不能**自己造现场 id（D1 的模块注释原话）.

        ⇒ 断言：网关调 ``wake`` 时**没有** ``session_id`` / ``scene*`` 这类现场参数，
          且函数体里**没有** ``<唤醒源>:`` 形态的硬编码串。

        ⚠️ 口径修正（0.7.2 · #461-A）：``gateway_session_id`` 是**真实 runtime 会话 id**
        （不是现场 id），网关**必须**显式把它传给唤醒入口并落库 —— 因此它从「禁名清单」
        里精确豁免，其余含 ``session_id`` / ``scene`` 的关键字名一律仍被挡住；
        它的**取值来源**另由下一条用例钉住（= 网关自己的 ``session_id`` 变量）。
        """
        kwargs = _call_kwargs(GATEWAY_CORE_PY, "_wake_avatar_incarnation", "wake")
        assert kwargs, "没有找到唤醒调用 —— 断言失效（不能静默通过）"
        for names in kwargs:
            for name in names:
                if name == "gateway_session_id":
                    continue  # 真实 runtime 会话 id（不是现场 id）—— 见下条用例
                assert "session_id" not in name, "调用方在给唤醒入口塞现场 id（越权）"
                assert "scene" not in name
        for literal in _string_constants(GATEWAY_CORE_PY, "_wake_avatar_incarnation"):
            assert not _SCENE_LITERAL.match(literal), f"网关自造现场 id 字面量：{literal!r}"

    def test_wake_call_forwards_the_gateway_session_id(self):
        """#461-A · 网关把**自己的会话 id** 显式交给 ``wake``（真实 runtime 会话关联）.

        判据落在**实参 AST** 上：``wake(..., gateway_session_id=session_id)`` ——
        不是「有这个名字的 kwarg 就行」，取值必须来自网关方法自身的 ``session_id`` 形参
        （防有人塞空串 / 常量 / 自造 id）。
        """
        targets: list[ast.expr] = []
        for node in _funcs(GATEWAY_CORE_PY):
            if node.name != "_wake_avatar_incarnation":
                continue
            for inner in ast.walk(node):
                if not isinstance(inner, ast.Call):
                    continue
                func = inner.func
                hit = (
                    (isinstance(func, ast.Attribute) and func.attr == "wake")
                    or (isinstance(func, ast.Name) and func.id == "wake")
                )
                if not hit:
                    continue
                for kw in inner.keywords:
                    if kw.arg == "gateway_session_id":
                        targets.append(kw.value)
        assert targets, "网关没把 gateway_session_id 传给 wake —— 写入链断了"
        assert len(targets) == 1
        value = targets[0]
        assert isinstance(value, ast.Name) and value.id == "session_id", (
            "gateway_session_id 的实参必须来自网关自己的 session_id，"
            f"实际是 {ast.dump(value)}"
        )

    def test_deliver_is_always_attempted(self):
        """交付的形态：``deliver(..., failed=...)`` —— **失败也是交付**（术语表 §9）."""
        kwargs = _call_kwargs(GATEWAY_CORE_PY, "_deliver_avatar_incarnation", "deliver")
        assert kwargs
        assert any("failed" in names for names in kwargs), \
            "交付没有区分失败 ⇒ 异常出口会漏掉额度"

    @pytest.mark.asyncio
    async def test_system_inbound_really_produces_a_record(self, gateway_env, env):
        """⭐ **真跑管线**（系统调度入站）→ ``avatar_incarnations`` 真的多一条.

        不是「函数存在」：现场 id 与号数都是唤醒入口**运行时**生成的。
        """
        _core, gateway_session_id = await _run_pipeline(
            gateway_env, raw_payload=_flute_raw()
        )

        rows = _raw(env.flow, "SELECT * FROM avatar_incarnations")
        assert len(rows) == 1, "唤醒路径没有产生记录 —— 「孤儿能力」复发"
        row = rows[0]
        assert row["agent"] == HOST
        assert row["number"] == 1
        assert row["scope"] == AV.SCOPE_FLUTE
        assert row["session_id"].startswith("flute:"), row["session_id"]
        assert row["session_id"] != gateway_session_id, \
            "现场 id == 网关会话 id ⇒ 接线点没搬家（还是老形态）"
        # #461-A：两个指针分别落库 —— 现场 id 在上，**真实 runtime 会话 id** 在下
        assert row["gateway_session_id"] == gateway_session_id, \
            "网关会话 id 没有落到 avatar_incarnations.gateway_session_id"

    @pytest.mark.asyncio
    async def test_wake_is_live_during_the_run_and_delivered_at_the_end(self, gateway_env, env):
        """⭐ 唤醒段真的活着（处理期间占额度）→ 结束即交付（额度归零，不泄漏）."""
        live: list[int] = []
        await _run_pipeline(
            gateway_env,
            raw_payload=_flute_raw(),
            on_agent=lambda: live.append(AV.count_active(HOST)),
        )

        assert live == [1], "处理期间没有活着的具现 —— 唤醒没真生效"
        assert AV.count_active(HOST) == 0, "唤醒段没有交付 —— 额度泄漏"
        row = _raw(env.flow, "SELECT * FROM avatar_incarnations")[0]
        assert row["ended_at"], "交付后没记「止」"
        assert row["state"] == AV.STATE_RELEASED

    @pytest.mark.asyncio
    async def test_each_wake_is_a_fresh_scene_and_a_fresh_number(self, gateway_env, env):
        """一次唤醒 = 一个具现：两次系统入站 → 两个现场 + 两个号数（不继承状态）."""
        await _run_pipeline(gateway_env, message_id="msg_001", raw_payload=_flute_raw("c1"))
        await _run_pipeline(gateway_env, message_id="msg_002", raw_payload=_flute_raw("c2"))

        rows = _raw(env.flow, "SELECT * FROM avatar_incarnations ORDER BY number")
        assert [r["number"] for r in rows] == [1, 2]
        assert len({r["session_id"] for r in rows}) == 2
        assert AV.count_active(HOST) == 0

    @pytest.mark.asyncio
    async def test_over_quota_defers_the_wake_but_keeps_the_message_flowing(
        self, gateway_env, env
    ):
        """超限：**不启动**（无号数）+ 任务落持久队列（**不丢**）；消息照常处理.

        ⚠️ 与 C4 的判定语义一致（D2 只搬家，不改额度逻辑）。
        额度用**网关同一份配置**读到的默认值（每本体 3）—— 所以这里占满 3 个。

        ⚠️ 留痕的终态是 ``cancelled``（不是 ``waiting``）：唤醒段结束时 C4 会取消该具现
        的等待凭据（「任务的身份在脉络上，不在具现上」）—— 因为消息**已经照常处理**了
        （C4 的既有判断：「丢消息」比「超限」更重）。所以这里断言的是
        「**超限这件事有持久留痕、且不悬空**」，不是「永远排在那里」。
        """
        # 按网关的口径占满额度（不注入 limits ⇒ 与唤醒路径读同一份配置）
        for sid in ("s1", "s2", "s3"):
            assert AL.on_session_start(sid, HOST, emit=False).started
        full = AV.count_active(HOST)
        assert full >= 3

        core, _sid = await _run_pipeline(gateway_env, raw_payload=_flute_raw())

        assert core is not None, "超限不得阻断业务：消息照常处理"
        assert AV.count_active(HOST) == full, "超限却启动了具现"
        queued = _raw(env.flow, "SELECT * FROM avatar_queue")
        assert len(queued) == 1, "超限但任务没留下任何记录 ⇒ 静默丢失"
        entry = queued[0]
        assert str(entry["session_id"]).startswith("flute:"), "现场 id 应由唤醒入口生成"
        assert entry["deferred_reason"] == AV.DEFER_ACTIVE_PER_AGENT
        assert entry["state"] in (AQ.QUEUE_WAITING, AQ.QUEUE_CANCELLED)


# ══════════════════════════════════════════════════════════════════════
# 验收 3 · 回归（未超限路径行为不变；全量单测见交付报告）
# ══════════════════════════════════════════════════════════════════════

class TestCriterion3Regression:

    def test_end_without_any_record_is_a_noop(self, env):
        """收尾层对「未登记」的会话是**幂等空操作** —— 绝不凭空造记录."""
        assert AL.on_session_end("never-seen", limits=_limits(), emit=False) == []
        assert _raw(env.flow, "SELECT * FROM avatar_incarnations") == []

    def test_end_still_closes_records_of_any_session_id(self, env):
        """但**已有**记录的闭合不能丢（历史 / 崩溃残留）—— 漏一条就是永久泄漏."""
        assert AL.on_session_start("legacy-session", HOST, limits=_limits(), emit=False).started
        assert AV.count_active(HOST) == 1

        ended = AL.on_session_end("legacy-session", limits=_limits(), emit=False)

        assert ended
        assert AV.count_active(HOST) == 0
        assert _raw(env.flow, "SELECT * FROM avatar_incarnations")[0]["ended_at"]
