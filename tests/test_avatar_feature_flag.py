"""🛡️ 功能开关入口 + avatar 接线 · 验收单测 · Feature toggle for avatar governance.

对应看板卡 ``t_xxxxxxxx`` 的 6 条验收标准：

1. **关掉** → ``avatar_incarnations`` / ``avatar_queue`` 各 **0 行**、号数不推进
   （= 接线前的行为）
2. **开** → 行为与（C4 接线）一致
3. **Profile 层覆盖生效**（只对一只羊关，其他不受影响 = **灰度可用**）
4. ⭐ **变更对「新会话」生效，进行中会话行为不变**（每个会话读一次）
5. ⭐ **关闭时有日志 / 可查**（**绝不静默**）
6. 回归：**全量单测通过**

设计依据 · Design:
  ``设计文档「功能开关规范」``（v1.0）
  ``设计文档「本体身份与号数」`` 附录 C
  前序卡：C1 · C2 · C3 · C4

⚠️ 本文件的重点是**「关」的路径**：四层治理上线后**唯一的退出是回退代码**，
而回退本身是高风险动作。开关要解决的正是这个 ——
> 「能关掉」和「能修好」是两件事；出事时你需要的是前者，因为它**不需要先搞懂原因**。
"""

from __future__ import annotations

import inspect
import logging
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from shepherd import config_loader
from shepherd.flow import avatar as AV
from shepherd.flow import avatar_lifecycle as AL
from shepherd.flow import avatar_queue as AQ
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
)
from shepherd.gateway.delivery import DeliveryEngine
from shepherd.gateway.markdown_compat import MarkdownCompat
from shepherd.gateway.router import AgentRouter
from shepherd.migration_runner import MigrationRunner

FRAMEWORK_ROOT = Path(AV.__file__).resolve().parents[3]
MIGRATIONS_DIR = str(FRAMEWORK_ROOT / "src" / "shepherd" / "migrations")

HOST = "agent-a"
OTHER_HOST = "promo-sheep"
FLAG = "flow.avatar.enabled"

LOG = "shepherd.flow.avatar_lifecycle"


# ── helpers ──────────────────────────────────────────────────────────

def _write_yaml(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        yaml.safe_dump(data, f, allow_unicode=True)


def _set_instance_flag(home: Path, value) -> None:
    """实例层（全局默认）改开关 · Instance-level toggle."""
    _write_yaml(home / "shared.yaml", {"flow": {"avatar": {"enabled": value}}})


def _set_profile_flag(home: Path, agent: str, value) -> None:
    """Profile 层（按本体覆盖 → 灰度）· Per-agent override."""
    _write_yaml(
        home / "profiles" / agent / "profile.yaml",
        {"flow": {"avatar": {"enabled": value}}},
    )


def _rows(db_path: str, table: str) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(f"SELECT * FROM {table}").fetchall()
    finally:
        conn.close()


def _limits(per_agent: int = 3, global_cap: int = 12, suspended: int = 20) -> AV.AvatarLimits:
    """显式上限（单测不依赖真实实例配置 · tests never touch the real instance）."""
    return AV.AvatarLimits(
        max_active_per_agent=per_agent,
        max_active_global=global_cap,
        max_suspended=suspended,
    )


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


# ── fixtures ─────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolate_toggle_freeze():
    """会话级开关冻结是**模块级全局** → 用例之间必须清空.

    ⚠️ 不清空会**污染其他用例**：会话 id（``s1`` 等）在多个测试文件里复用，
    残留的冻结值会让下一个用例拿到「上一个用例那时的开关」。
    """
    AL.clear_toggle_freeze()
    yield
    AL.clear_toggle_freeze()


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
    return SimpleNamespace(
        flow=flow_path, memory=memory_path, home=home, tmp=tmp_path,
    )


# ══════════════════════════════════════════════════════════════════════
# 验收 0 · 开关本身：单一真源 + 只读查询 + 默认开
# ══════════════════════════════════════════════════════════════════════

class TestToggleEntryPoint:

    def test_default_is_declared_in_default_config_and_is_on(self, env):
        """默认值写在 ``DEFAULT_CONFIG``（**单一真源**）—— 代码不另抄一份."""
        assert config_loader.DEFAULT_CONFIG["flow"]["avatar"]["enabled"] is True
        assert AV.FEATURE_FLAG_PATH == FLAG, "命名规范 <域>.<功能>.enabled"

        # 只读查询：实例层 / Profile 层两条口径都给得出「当前开关状态」
        assert AV.load_enabled(HOST) is True
        assert AV.load_enabled() is True
        assert config_loader.load_feature_flag(FLAG) is True

    def test_readonly_query_follows_config_layers(self, env):
        """改配置 → **立刻**查得到（不缓存）；Profile 层可覆盖实例层."""
        assert AV.load_enabled(HOST) is True

        _set_instance_flag(env.home, False)
        assert AV.load_enabled(HOST) is False, "实例层=关 → 全体关"

        _set_profile_flag(env.home, HOST, True)
        assert AV.load_enabled(HOST) is True, "Profile 层可覆盖实例层（灰度）"

    def test_undeclared_flag_and_bad_type_fail_loudly(self, env):
        """未声明 / 类型错 → **报错**，不静默当某个值用（静默失败是要消灭的病）."""
        with pytest.raises(ValueError) as e1:
            config_loader.load_feature_flag("flow.avatar.nope")
        assert "flow.avatar.nope" in str(e1.value)

        with pytest.raises(ValueError):
            config_loader.load_feature_flag("")

        # 字符串 "false" 不是布尔 → 报错（否则「我明明关了」永远查不出来）
        _set_instance_flag(env.home, "false")
        with pytest.raises(ValueError) as e2:
            AV.load_enabled()
        assert FLAG in str(e2.value)


# ══════════════════════════════════════════════════════════════════════
# 验收 1 · 关掉 → 一行都不写、号数不推进（等于接线前）
# ══════════════════════════════════════════════════════════════════════

class TestCriterion1DisabledWritesNothing:

    def test_disabled_writes_no_rows_and_no_number(self, env):
        """关闭 → 两张表各 0 行；重新打开后号数**仍从 1 开始**（没被偷偷消耗）."""
        _set_instance_flag(env.home, False)
        limits = _limits()

        started = AL.on_session_start("s1", HOST, limits=limits, emit=False)
        assert started.outcome == AL.START_DISABLED
        assert started.started is False
        assert started.incarnation is None, "关闭时不得留下「已启动」的实体"

        # 结束路径同样无事可做（没有任何记录 = 无需收尾）
        assert AL.on_session_end("s1", agent=HOST, limits=limits, emit=False) == []
        assert AL.on_session_failed("s1", agent=HOST, limits=limits, emit=False) == []

        assert _rows(env.flow, "avatar_incarnations") == []
        assert _rows(env.flow, "avatar_queue") == []
        assert AV.count_active(HOST) == 0
        assert AQ.count_waiting(HOST) == 0

        # 号数不推进：打开后第一个分身仍是 1 号（关闭期间没占号）
        _set_instance_flag(env.home, True)
        AL.clear_toggle_freeze()  # 新会话本就会重新求值；这里保证与用例语义一致
        fresh = AL.on_session_start("s2", HOST, limits=limits, emit=False)
        assert fresh.outcome == AL.START_APPLIED
        assert fresh.incarnation.number == 1, "号数用完即弃 ≠ 可以偷偷推进"

    def test_disabled_never_touches_c_layer_functions(self, env, monkeypatch):
        """关闭 = **那段代码不存在**：C1/C2/C3 的函数**一次都不许被调到**."""
        _set_instance_flag(env.home, False)

        def _boom(*_a, **_k):
            raise AssertionError("关闭时不得触达 C 层（不分配号数 / 不入队）")

        monkeypatch.setattr(AV, "acquire", _boom)
        monkeypatch.setattr(AV, "allocate", _boom)
        monkeypatch.setattr(AQ, "enqueue_deferred", _boom)

        outcome = AL.on_session_start("s1", HOST, emit=False)
        assert outcome.outcome == AL.START_DISABLED
        assert AL.on_session_end("s1", agent=HOST, emit=False) == []

    def test_all_four_entries_are_gated_when_disabled(self, env):
        """四个入口**各一个判断**：关闭 + 无既有记录 → 四条路径都是「无事可做」."""
        _set_instance_flag(env.home, False)
        limits = _limits()

        assert AL.on_session_start("s-nobody", HOST, limits=limits).outcome \
            == AL.START_DISABLED                                    # ① 创建
        assert AL.on_session_end("s-nobody", agent=HOST, limits=limits) == []   # ② 结束
        assert AL.on_session_failed("s-nobody", agent=HOST, limits=limits) == []  # ③ 失败
        assert AL.reclaim_orphans(                                # ④ 启动巡检
            is_session_open=lambda _sid: False, limits=limits,
        ) == []

        assert _rows(env.flow, "avatar_incarnations") == []
        assert _rows(env.flow, "avatar_queue") == []

    def test_every_entry_is_statically_guarded(self):
        """静态断言：四个入口的**函数体里**都读得到开关判断（防「改一处漏一处」）.

        ``on_session_failed`` 复用 :func:`on_session_end` 的同一个判断
        （同一判断只写一遍）—— 因此它的标记是委托目标，而不是重复的开关名。
        """
        markers = {
            AL.on_session_start: "session_enabled",
            AL.on_session_end: "_end_targets",
            AL.on_session_failed: "on_session_end",
            AL.reclaim_orphans: "read_toggle",
        }
        for func, marker in markers.items():
            src = inspect.getsource(func)
            assert marker in src, f"{func.__name__} 没有开关判断（应有 {marker}）"


# ══════════════════════════════════════════════════════════════════════
# 验收 2 · 开 → 行为与 15f6d52（C4 接线）一致
# ══════════════════════════════════════════════════════════════════════

class TestCriterion2EnabledBehavesAsWired:

    def test_default_and_explicit_true_behave_identically(self, env):
        """默认（不写配置）与显式 ``true`` → 行为**完全一致**（都是接线后的行为）."""
        limits = _limits()

        default = AL.on_session_start("s-default", HOST, limits=limits, emit=False)
        assert default.outcome == AL.START_APPLIED

        _set_instance_flag(env.home, True)
        explicit = AL.on_session_start("s-explicit", HOST, limits=limits, emit=False)
        assert explicit.outcome == AL.START_APPLIED

        assert [r.number for r in AV.list_incarnations(HOST)] == [1, 2]
        assert AV.count_active(HOST) == 2
        assert _rows(env.flow, "avatar_queue") == []

    def test_enabled_still_defers_and_queues(self, env):
        """开启时「超限 → 不启动但入队」的既有语义**不变**（开关不改变治理行为）."""
        _set_instance_flag(env.home, True)
        limits = _limits(per_agent=1)

        assert AL.on_session_start("s1", HOST, limits=limits, emit=False).outcome \
            == AL.START_APPLIED
        deferred = AL.on_session_start("s2", HOST, limits=limits, emit=False)
        assert deferred.outcome == AL.START_DEFERRED
        assert deferred.queued is not None
        assert AQ.count_waiting(HOST) == 1, "关闭才不写队列；开启时照写"

    def test_enabled_end_path_releases_quota(self, env):
        """开启时正常结束 → 记录闭合、额度释放（与接线后一致）."""
        limits = _limits()
        AL.on_session_start("s1", HOST, limits=limits, emit=False)
        outcomes = AL.on_session_end("s1", agent=HOST, limits=limits, emit=False)

        assert len(outcomes) == 1 and outcomes[0].released is True
        assert AV.count_active(HOST) == 0


# ══════════════════════════════════════════════════════════════════════
# 验收 3 · Profile 层覆盖生效 = 灰度可用（只对一只羊关）
# ══════════════════════════════════════════════════════════════════════

class TestCriterion3GreyRelease:

    def test_only_the_configured_agent_is_off(self, env):
        """全局开 + 只对一只羊关 → 那只羊不记分身，其他照常（**灰度**）."""
        limits = _limits()
        _set_profile_flag(env.home, HOST, False)

        assert AV.load_enabled(HOST) is False
        assert AV.load_enabled(OTHER_HOST) is True

        off = AL.on_session_start("s-off", HOST, limits=limits, emit=False)
        on = AL.on_session_start("s-on", OTHER_HOST, limits=limits, emit=False)

        assert off.outcome == AL.START_DISABLED
        assert on.outcome == AL.START_APPLIED

        rows = _rows(env.flow, "avatar_incarnations")
        assert [(r["agent"], r["number"]) for r in rows] == [(OTHER_HOST, 1)]
        assert AV.count_active(HOST) == 0
        assert AV.count_active(OTHER_HOST) == 1

    def test_instance_off_profile_on_is_also_supported(self, env):
        """反向灰度同样支持（全局关、只对一只羊开）—— 观察期常用."""
        limits = _limits()
        _set_instance_flag(env.home, False)
        _set_profile_flag(env.home, HOST, True)

        assert AL.on_session_start("s-host", HOST, limits=limits, emit=False).outcome \
            == AL.START_APPLIED
        assert AL.on_session_start("s-other", OTHER_HOST, limits=limits, emit=False).outcome \
            == AL.START_DISABLED


# ══════════════════════════════════════════════════════════════════════
# 验收 4 · 变更对「新会话」生效；**进行中的会话行为不变**
# ══════════════════════════════════════════════════════════════════════

class TestCriterion4PerSessionFreeze:

    def test_off_then_on_does_not_pull_a_running_session_in(self, env):
        """会话在**关闭期**开始 → 之后打开开关，这条会话**仍不记分身**."""
        limits = _limits()
        _set_instance_flag(env.home, False)
        assert AL.on_session_start("s1", HOST, limits=limits, emit=False).outcome \
            == AL.START_DISABLED

        _set_instance_flag(env.home, True)

        again = AL.on_session_start("s1", HOST, limits=limits, emit=False)
        assert again.outcome == AL.START_DISABLED, "进行中的会话不得中途进入治理"

        # 新会话立刻生效
        fresh = AL.on_session_start("s-new", HOST, limits=limits, emit=False)
        assert fresh.outcome == AL.START_APPLIED

    def test_on_then_off_does_not_evict_a_running_session(self, env):
        """会话在**开启期**开始 → 之后关掉开关，这条会话**照常收尾**（不泄漏额度）."""
        limits = _limits()
        first = AL.on_session_start("s1", HOST, limits=limits, emit=False)
        assert first.outcome == AL.START_APPLIED

        _set_instance_flag(env.home, False)

        again = AL.on_session_start("s1", HOST, limits=limits, emit=False)
        assert again.outcome == AL.START_EXISTING, "进行中的会话不得中途掉出治理"

        outcomes = AL.on_session_end("s1", agent=HOST, limits=limits, emit=False)
        assert len(outcomes) == 1 and outcomes[0].released is True
        assert AV.count_active(HOST) == 0, "关闭后仍必须把既有额度放掉"

        # 新会话不再进入治理
        assert AL.on_session_start("s-new", HOST, limits=limits, emit=False).outcome \
            == AL.START_DISABLED

    def test_freeze_is_per_agent_too(self, env):
        """冻结按「本体 × 会话」—— 共享会话里的另一只羊不受这只羊的开关影响."""
        limits = _limits()
        _set_profile_flag(env.home, HOST, False)

        assert AL.on_session_start("shared-session", HOST, limits=limits, emit=False).outcome \
            == AL.START_DISABLED
        assert AL.on_session_start("shared-session", OTHER_HOST, limits=limits,
                                   emit=False).outcome == AL.START_APPLIED

    def test_restart_loses_freeze_but_end_path_still_cleans_up(self, env):
        """进程重启（冻结表丢失）+ 开关已关 → 结束路径**仍收尾**既有记录（防泄漏）."""
        limits = _limits()
        assert AL.on_session_start("s1", HOST, limits=limits, emit=False).outcome \
            == AL.START_APPLIED
        _set_instance_flag(env.home, False)
        AL.clear_toggle_freeze()  # 模拟重启后冻结表为空

        outcomes = AL.on_session_end("s1", agent=HOST, limits=limits, emit=False)
        assert len(outcomes) == 1 and outcomes[0].released is True
        assert AV.count_active(HOST) == 0, "重启 + 关闭 ≠ 可以泄漏额度"


# ══════════════════════════════════════════════════════════════════════
# 验收 5 · 关闭必须留痕 —— **绝不静默**
# ══════════════════════════════════════════════════════════════════════

class TestCriterion5NeverSilent:

    def test_disabled_is_logged_with_the_flag_name(self, env, caplog):
        """关闭时记日志，且日志里**点得出是哪个开关**（否则永远查不出来）."""
        _set_instance_flag(env.home, False)

        with caplog.at_level(logging.INFO, logger=LOG):
            AL.on_session_start("s1", HOST, emit=False)
            AL.on_session_end("s1", agent=HOST)
            AL.on_session_failed("s1", agent=HOST)
            AL.reclaim_orphans(is_session_open=lambda _sid: False)

        assert FLAG in caplog.text, "日志必须点名开关"
        assert "不登记分身" in caplog.text
        assert "跳过巡检" in caplog.text

    def test_cleanup_of_leftovers_is_logged(self, env, caplog):
        """关闭后收尾既有记录也要留痕（说明「为什么这条会话被闭合了」）."""
        limits = _limits()
        AL.on_session_start("s1", HOST, limits=limits, emit=False)
        _set_instance_flag(env.home, False)
        AL.clear_toggle_freeze()

        with caplog.at_level(logging.INFO, logger=LOG):
            AL.on_session_end("s1", agent=HOST, limits=limits, emit=False)

        assert "收尾" in caplog.text

    def test_reclaim_logs_status_on_every_startup(self, env, caplog):
        """开启时启动巡检也记一次状态 —— 关/开**都能从日志看出来**."""
        with caplog.at_level(logging.INFO, logger=LOG):
            AL.reclaim_orphans(is_session_open=lambda _sid: True)

        assert FLAG in caplog.text and "巡检开始" in caplog.text

    def test_unreadable_config_is_loud_but_keeps_governance_on(self, env, caplog):
        """配置读不到 → 记 ERROR 但**按默认（开）继续**（§二③ 只有显式 false 才关闭）.

        若把「读不到」当成关闭，一个无关的 YAML 错就会静默停掉治理 ——
        那正是本设计最恨的失败形态。所以这里：**出声，但不关门**。
        """
        _set_instance_flag(env.home, "false")  # 字符串 → 非法

        with caplog.at_level(logging.ERROR, logger=LOG):
            outcome = AL.on_session_start("s1", HOST, limits=_limits(), emit=False)

        assert "按默认（开）继续" in caplog.text
        assert outcome.outcome == AL.START_APPLIED
        assert AV.count_active(HOST) == 1


# ══════════════════════════════════════════════════════════════════════
# 端到端 · 网关真实路径（关闭 = 业务照常，只是不记分身）
# ══════════════════════════════════════════════════════════════════════

async def _run_pipeline(env, runtime: str, user_id: str, agent: str = "agent-a",
                        raw_payload: dict | None = None):
    """跑一次真实网关管线（返回 ``core``）· Drive one gateway pipeline.

    ⚠️ **D2**：只有**系统调度入站**（``raw_payload`` 带 ``_flute_original``）才产生具现；
    不给载荷 = 人类通道（本体），**任何开关状态下都不会有记录**。
    """
    adapter = MagicMock(spec=PlatformAdapter)
    adapter.platform_name.return_value = "mock"
    adapter.verify_request = AsyncMock(return_value=True)
    adapter.extract_message = AsyncMock(
        return_value=make_msg(user_id=user_id, content="hello", raw_payload=raw_payload or {})
    )
    adapter.extract_user = AsyncMock(
        return_value=PlatformUser(user_id=user_id, platform="mock")
    )
    adapter.send_message = AsyncMock(
        return_value=SendResult(success=True, message_id="msg_sent")
    )
    adapter.send_reaction = AsyncMock()

    router = AgentRouter(mode="shared", db_path=runtime, profile_names=[agent])
    await router.set_binding(user_id, agent)

    async def fake_agent(user_message, config, **kwargs):
        return f"Response to: {user_message}"

    session_manager = SessionManager(db_path=runtime)
    session_manager.ensure_schema()
    core = GatewayCore(
        adapter=adapter,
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
    await core.process({"event": {"message": {"message_id": "msg_001"}}})
    return core


#: **系统调度入站**载荷（牧笛）—— D2 起只有它会产生具现。
#: 不给载荷 = 人类通道（本体）= 无号。
_FLUTE_RAW = {
    "_flute_original": {
        "type": "request",
        "sender": "agent-a",
        "conversation_id": "conv-1",
    }
}


class TestEndToEndGatewayPath:
    """端到端：**系统调度入站**（D2 起，只有它产生具现）."""

    async def test_disabled_gateway_records_nothing_and_keeps_working(self, env):
        """⭐ 观察期用法（§四）：先关掉 → 跑**系统调度入站** → **建表为 0 行**，业务照常."""
        _set_instance_flag(env.home, False)
        runtime = str(env.tmp / "runtime.db")

        core = await _run_pipeline(env, runtime, "ou_user1", raw_payload=_FLUTE_RAW)
        session_id = core.session_manager.current_session_id("ou_user1", "oc_chat1")

        assert session_id, "关闭治理 ≠ 关闭业务：会话照常建立"
        assert _rows(env.flow, "avatar_incarnations") == []
        assert _rows(env.flow, "avatar_queue") == []

    async def test_enabled_gateway_records_the_incarnation(self, env):
        """对照：默认（开）→ 同一路径下**唤醒真的产生具现**（证明开关是唯一变量）."""
        runtime = str(env.tmp / "runtime.db")

        core = await _run_pipeline(env, runtime, "ou_user2", raw_payload=_FLUTE_RAW)
        session_id = core.session_manager.current_session_id("ou_user2", "oc_chat1")

        rows = _rows(env.flow, "avatar_incarnations")
        assert len(rows) == 1
        assert rows[0]["agent"] == "agent-a"
        assert rows[0]["number"] == 1
        # 🔑 D2：现场 id 由**唤醒入口**生成 —— 不是网关会话 id
        assert rows[0]["session_id"].startswith("flute:")
        assert rows[0]["session_id"] != session_id

    async def test_human_channel_never_records(self, env):
        """🔴 D2：**人类通道**（拿不到唤醒源）在两个开关状态下都**不产生具现**."""
        runtime = str(env.tmp / "runtime.db")

        await _run_pipeline(env, runtime, "ou_user3")          # 开关默认 = 开
        assert _rows(env.flow, "avatar_incarnations") == []

        _set_instance_flag(env.home, False)
        await _run_pipeline(env, runtime, "ou_user4")          # 关
        assert _rows(env.flow, "avatar_incarnations") == []
        assert _rows(env.flow, "avatar_queue") == []
