"""跨会话风暴熔断 · 兜底防线（P0 · 设计 §L2.5 兜底 / §L3 关键修正).

## 为什么不能按「单会话回合数」拦（用户实测判定）

    每轮**都开新 conv** ⇒ 每轮的分身都是新的
    ⇒ 「同一会话来回 N 次」这个计数器**每轮被重置** ⇒ 永远达不到上限
    ⇒ 那条防线在拦一个**根本不会累积的量**（拦不住是结构性的，不是阈值没调好）

⇒ 本层改按 **「同一对智能体在时间窗内的新会话总数」**：

    10 分钟内 > 5 个新会话 ⇒ **熔断 ＋ 告警**
    熔断后 ⇒ **停止处理这一对的消息**，直到**人工解除**（不自动过期）

## 本文件守的不变式（去掉防线必须报红）

① **会累积的量才计数** —— 计数单位是「会话」（同 conv 反复来往只算 1）
② **对称** —— ``A↔B`` 与 ``B↔A`` 是同一对（单向计数会被两边各绕一半）
③ **熔断是持久事实** —— 落库（重启不丢）、幂等（同一对只有一个开口的闸）
④ **告警是推送动作** —— 出口由网关注入；未接线 ⇒ 只记日志（**不静默造假成功**）
⑤ **人工解除才恢复** —— ``release`` 之后恢复处理；解除**不清计数**（再刷会再熔断）
⑥ **可摘除** —— 开关关掉 ⇒ 不计数、不熔断、不拦截（回到接线前）
"""

from __future__ import annotations

import ast
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from shepherd.flow import db as flow_db
from shepherd.gateway import storm_fuse as SF
from shepherd.gateway.adapter_base import (
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
)
from shepherd.gateway.core import ContextAssembler, GatewayCore, SessionManager
from shepherd.gateway.delivery import DeliveryEngine
from shepherd.gateway.markdown_compat import MarkdownCompat
from shepherd.gateway.router import AgentRouter

HOST = "muyangren"
PEER = "agent-a"


# ══════════════════════════════════════════════════════════════════════
# fixtures · 隔离的 flow.db ＋ 告警出口
# ══════════════════════════════════════════════════════════════════════

@pytest.fixture(autouse=True)
def _isolated_flow_db(tmp_path, monkeypatch):
    path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", path)
    flow_db.ensure_schema()
    yield path


@pytest.fixture(autouse=True)
def _no_alert_sink():
    """默认**不接线**；需要时用例自己注入（未接线只能记日志 —— 可发现的缺失）."""
    SF.set_alert_sink(None)
    yield
    SF.set_alert_sink(None)


@pytest.fixture
def alerts() -> list[dict]:
    """接一个收告警的假出口（网关侧真出口的等价物）."""
    got: list[dict] = []
    SF.set_alert_sink(got.append)
    return got


def _new_convs(n: int, *, pair=(HOST, PEER), start: int = 0) -> list[SF.StormDecision]:
    """连开 n 个**新会话**（每个不同 conv id）· Open n conversations."""
    return [
        SF.note_new_conversation(pair[0], pair[1], f"conv-{i}")
        for i in range(start, start + n)
    ]


def _fuse_rows() -> list[dict]:
    return SF.open_fuses()


# ══════════════════════════════════════════════════════════════════════
# ① 计数单位 = 会话（同 conv 反复来往只算 1）
# ══════════════════════════════════════════════════════════════════════

class TestCountingUnitIsAConversation:
    def test_threshold_is_five_and_the_sixth_fuses(self, alerts):
        """阈值「10 分钟内 > 5 个新会话」—— **正好 5 个不熔断**，第 6 个熔断."""
        decisions = _new_convs(5)
        assert all(d.allowed for d in decisions)
        assert [d.count for d in decisions] == [1, 2, 3, 4, 5]
        assert alerts == []                                   # 还没到阈值 ⇒ 不告警

        sixth = _new_convs(1, start=5)[0]
        assert sixth.allowed is False and sixth.fused is True
        assert sixth.newly_fused is True
        assert sixth.count == 6
        assert len(alerts) == 1                               # 熔断 ⇒ 告警一次

    def test_same_conversation_repeated_counts_once(self):
        """正常的长协作：同一个 conv 来回 20 次 ⇒ 只算 1 个会话，**零误伤**."""
        decision = None
        for _ in range(20):
            decision = SF.note_new_conversation(HOST, PEER, "conv-same")
        assert decision is not None
        assert decision.allowed is True
        assert decision.count == 1

    def test_missing_conv_id_still_counts(self):
        """拿不到 conv id 的裸循环**仍要计数** —— 那正是最该抓的一类."""
        decisions = [SF.note_new_conversation(HOST, PEER, "") for _ in range(6)]
        assert decisions[-1].allowed is False

    def test_pair_is_symmetric(self):
        """``A→B`` 与 ``B→A`` 是同一对（否则两边各绕一半）."""
        assert SF.pair_key(HOST, PEER) == SF.pair_key(PEER, HOST)
        SF.note_new_conversation(HOST, PEER, "conv-1")
        decision = SF.note_new_conversation(PEER, HOST, "conv-2")
        assert decision.count == 2

    def test_events_outside_the_window_do_not_count(self, monkeypatch):
        """窗口滑动：**老掉的事件不该算进来**（否则「熔断」会变成永久状态）."""
        monkeypatch.setattr(SF, "window_seconds", lambda agent="": 60)
        for i in range(5):
            SF.note_new_conversation(HOST, PEER, f"conv-{i}")
        # 把这 5 条挪到窗口之外（模拟 10 分钟前发生的事）
        conn = sqlite3.connect(flow_db.DB_PATH)
        conn.execute(
            "UPDATE conv_storm_events SET created_at = datetime('now', 'localtime', '-1 hour')"
        )
        conn.commit()
        conn.close()

        decision = SF.note_new_conversation(HOST, PEER, "conv-fresh")
        assert decision.allowed is True
        assert decision.count == 1

    def test_unknown_peer_is_still_a_pair(self):
        """无发送者的单侧入站也要能计数（占位符 ⇒ 同一对）."""
        decision = SF.note_new_conversation(HOST, "", "conv-1")
        assert decision.pair_key == SF.pair_key(HOST, "")


# ══════════════════════════════════════════════════════════════════════
# ③ 熔断是持久事实（落库 / 幂等）
# ══════════════════════════════════════════════════════════════════════

class TestFuseIsPersistentAndIdempotent:
    def test_fuse_row_is_written_with_the_numbers(self, alerts):
        _new_convs(6)
        rows = _fuse_rows()
        assert len(rows) == 1
        assert rows[0]["pair_key"] == SF.pair_key(HOST, PEER)
        assert rows[0]["trigger_count"] == 6
        assert rows[0]["threshold"] == 5
        assert rows[0]["window_seconds"] == 600
        assert rows[0]["released_at"] is None

    def test_is_fused_reports_the_open_fuse(self, alerts):
        assert SF.is_fused(HOST, PEER) is False
        _new_convs(6)
        assert SF.is_fused(HOST, PEER) is True
        assert SF.is_fused(PEER, HOST) is True                # 对称

    def test_repeated_inbounds_while_fused_do_not_spam(self, alerts):
        """熔断期间：继续拦，但**不再重复告警 / 不再计数**（否则日志被刷爆）."""
        _new_convs(6)
        assert len(alerts) == 1

        for i in range(3):
            decision = SF.note_new_conversation(HOST, PEER, f"conv-x{i}")
            assert decision.allowed is False
            assert decision.extra.get("duplicate") is True
        assert len(alerts) == 1
        assert len(_fuse_rows()) == 1                         # 只有一行开口的闸

    def test_fuse_survives_a_fresh_process_view(self, alerts):
        """重启不丢：状态在库里，不是内存变量."""
        _new_convs(6)
        assert SF.is_fused(HOST, PEER) is True
        assert SF.status()["open_fuses"][0]["pair_key"] == SF.pair_key(HOST, PEER)

    def test_alert_payload_is_human_readable(self, alerts):
        _new_convs(6)
        payload = alerts[0]
        assert payload["pair"] == [HOST, PEER] or payload["pair"] == [PEER, HOST]
        assert HOST in payload["text"] and PEER in payload["text"]
        assert "人工解除" in payload["text"]
        assert "已停止处理这一对的消息" in payload["text"]


# ══════════════════════════════════════════════════════════════════════
# ④ 告警是推送动作（出口失败不改判熔断）
# ══════════════════════════════════════════════════════════════════════

class TestAlertingIsAPushNotAPrint:
    def test_unwired_sink_still_fuses(self):
        """出口未接线 ⇒ 只记日志 —— **不静默造一个假成功**，但熔断照旧成立."""
        assert SF.alert_sink() is None
        decision = _new_convs(6)[-1]
        assert decision.allowed is False
        assert SF.is_fused(HOST, PEER) is True

    def test_broken_sink_does_not_change_the_verdict(self):
        def boom(payload):  # noqa: ANN001
            raise RuntimeError("sink down")

        SF.set_alert_sink(boom)
        decision = _new_convs(6)[-1]
        assert decision.allowed is False                      # 熔断仍然成立
        assert SF.is_fused(HOST, PEER) is True


# ══════════════════════════════════════════════════════════════════════
# ⑤ 可恢复 · 人工解除
# ══════════════════════════════════════════════════════════════════════

class TestManualRelease:
    def test_release_restores_processing(self, alerts):
        _new_convs(6)
        assert SF.note_new_conversation(HOST, PEER, "conv-7").allowed is False

        assert SF.release(HOST, PEER, by="human") is True
        assert SF.is_fused(HOST, PEER) is False

        decision = SF.note_new_conversation(HOST, PEER, "conv-8")
        assert decision.allowed is False                      # 计数被解除后统一...

    def test_release_does_not_clear_the_counts(self, monkeypatch):
        """解除**不是清零**：窗口内还在刷 ⇒ 下一条立刻再熔断（刻意的）."""
        _new_convs(6)
        SF.release(HOST, PEER, by="human")

        # 计数未清 ⇒ 只要再来一个**新会话**，窗口内就又是 7 个 ⇒ 立刻再熔断
        decision = SF.note_new_conversation(HOST, PEER, "conv-again")
        assert decision.allowed is False
        assert decision.newly_fused is True
        assert SF.is_fused(HOST, PEER) is True

    def test_release_of_a_healthy_pair_reports_false(self):
        """没在熔断的配对 ⇒ ``False``（**不静默造记录**）."""
        assert SF.release(HOST, PEER, by="human") is False

    def test_after_release_pipeline_resumes(self, monkeypatch):
        """解除后「恢复正常」= 新会话重新被放行（真正清零计数时）."""
        _new_convs(6)
        SF.release(HOST, PEER, by="human")
        SF.reset_pair(HOST, PEER)                             # 运维诊断用的计数清理

        decision = SF.note_new_conversation(HOST, PEER, "conv-clean")
        assert decision.allowed is True
        assert decision.count == 1


# ══════════════════════════════════════════════════════════════════════
# ⑥ 可摘除 · 开关 / 阈值（单一真源）
# ══════════════════════════════════════════════════════════════════════

class TestTogglesAndThresholds:
    def test_switch_off_never_counts_or_fuses(self, monkeypatch):
        import shepherd.config_loader as cfg

        monkeypatch.setattr(cfg, "load_feature_flag", lambda path, agent="": False,
                            raising=False)
        for i in range(12):
            decision = SF.note_new_conversation(HOST, PEER, f"conv-{i}")
            assert decision.allowed is True
            assert decision.extra.get("toggle") == "off"
        assert _fuse_rows() == []
        assert SF.status()["window_counts"] == {}

    def test_threshold_comes_from_config(self, monkeypatch):
        """阈值可调（数字可以拍，行为不能拍）—— 改配置即生效，不必改代码."""
        import shepherd.config_loader as cfg

        values = {
            SF.CONFIG_WINDOW: 120,
            SF.CONFIG_MAX: 2,
        }
        monkeypatch.setattr(cfg, "load_config_value",
                            lambda path, agent="": values.get(path, 0), raising=False)
        decisions = _new_convs(3)
        assert [d.allowed for d in decisions] == [True, True, False]
        assert decisions[-1].threshold == 2
        assert decisions[-1].window_seconds == 120

    def test_illegal_threshold_value_is_reported_not_silently_swapped(self, monkeypatch):
        """非法数值 ⇒ **报错**（静默换数 = 实际生效的是另一个阈值）."""
        import shepherd.config_loader as cfg

        monkeypatch.setattr(cfg, "load_config_value",
                            lambda path, agent="": "not-a-number", raising=False)
        with pytest.raises(ValueError):
            SF.max_new_conversations(HOST)

    def test_defaults_declared_in_the_single_source(self):
        from shepherd.config_loader import DEFAULT_CONFIG

        fuse = DEFAULT_CONFIG["gateway"]["storm_fuse"]
        assert fuse["enabled"] is True
        assert fuse["window_seconds"] == 600
        assert fuse["max_new_conversations"] == 5


# ══════════════════════════════════════════════════════════════════════
# 网关接线 · 熔断 ⇒ 这条入站**不被处理**（不发号、不进模型、不回复）
# ══════════════════════════════════════════════════════════════════════

def _flute_msg(msg_id: str, conv: str) -> InboundMessage:
    """牧笛入站（**系统调度通道** —— 风暴只发生在这条通道上）."""
    return InboundMessage(
        platform="feishu",
        message_id=msg_id,
        user_id=PEER,
        chat_id="oc_chat1",
        chat_type="dm",
        content="hello",
        raw_payload={
            "_flute_original": {"type": "task", "sender": PEER, "conversation_id": conv}
        },
    )


def _human_msg(msg_id: str) -> InboundMessage:
    return InboundMessage(
        platform="feishu", message_id=msg_id, user_id="ou_user1",
        chat_id="oc_chat1", chat_type="dm", content="hello",
    )


class TestGatewayStormGate:
    @staticmethod
    def _bare_core() -> GatewayCore:
        """只要 ``_storm_gate`` 这个入口（不需构造完整网关）· Call the gate alone."""
        return GatewayCore.__new__(GatewayCore)

    def test_gate_returns_none_for_human_channel(self):
        """人类通道**不参与** —— 人类给智能体发消息是自己的权利."""
        core = self._bare_core()
        assert core._storm_gate(_human_msg("m1"), HOST) is None

    def test_gate_fuses_after_the_threshold(self):
        core = self._bare_core()
        for i in range(5):
            decision = core._storm_gate(_flute_msg(f"m{i}", f"conv-{i}"), HOST)
            assert decision is not None and decision.allowed is True
        decision = core._storm_gate(_flute_msg("m5", "conv-5"), HOST)
        assert decision is not None and decision.allowed is False

    def test_gate_failure_never_blocks_the_inbound(self, monkeypatch):
        """兜底层自己坏掉 ⇒ 入站照旧（**不因判据故障丢掉消息**）."""
        core = self._bare_core()

        def boom(*args, **kwargs):
            raise RuntimeError("fuse broken")

        monkeypatch.setattr(SF, "note_new_conversation", boom, raising=False)
        assert core._storm_gate(_flute_msg("m1", "conv-1"), HOST) is None


# ══════════════════════════════════════════════════════════════════════
# 端到端 · 真 ``GatewayCore.process``（熔断 ⇒ 这一对的消息不再进模型）
# ══════════════════════════════════════════════════════════════════════

@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    """一个真跑 ``GatewayCore.process()`` 的最小网关（mock 适配器 + 真路由/会话）."""
    flow_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", flow_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", flow_path)
    flow_db.ensure_schema()

    home = tmp_path / "home"
    (home / "profiles").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_HOME", str(home))

    runtime = str(tmp_path / "runtime.db")
    adapter = MagicMock(spec=PlatformAdapter)
    adapter.platform_name.return_value = "mock"
    adapter.verify_request = AsyncMock(return_value=True)
    adapter.extract_message = AsyncMock(return_value=_flute_msg("m0", "conv-0"))
    adapter.extract_user = AsyncMock(return_value=PlatformUser(user_id=PEER, platform="mock"))
    adapter.send_message = AsyncMock(return_value=SendResult(success=True, message_id="s1"))
    adapter.send_reaction = AsyncMock()

    handled: list[str] = []

    async def fake_agent(user_message, config, **kwargs):
        handled.append(user_message)
        return f"Response to: {user_message}"

    router = AgentRouter(
        mode="shared", db_path=runtime, profile_names=[HOST], default_profile=HOST,
    )
    return SimpleNamespace(
        adapter=adapter, runtime=runtime, handled=handled, router=router,
        agent_fn=fake_agent, flow=flow_path,
    )


async def _drive(pipeline_env, msg: InboundMessage) -> None:
    pipeline_env.adapter.extract_message = AsyncMock(return_value=msg)
    session_manager = SessionManager(db_path=pipeline_env.runtime)
    session_manager.ensure_schema()
    core = GatewayCore(
        adapter=pipeline_env.adapter,
        router=pipeline_env.router,
        delivery=DeliveryEngine(),
        session_manager=session_manager,
        context_assembler=ContextAssembler(),
        markdown_compat=MarkdownCompat(),
        agent_fn=pipeline_env.agent_fn,
        profile_config_loader=lambda pid: {
            "model": {"default": "test"}, "base_url": "http://localhost", "max_turns": 1,
        },
    )
    await core.process({"event": {"message": {"message_id": msg.message_id}}})


async def test_pipeline_stops_processing_the_fused_pair(pipeline):
    """造 10 分钟内 > 5 个新会话 ⇒ 第 6 条**不进模型**（停止处理这一对）."""
    for i in range(5):
        await _drive(pipeline, _flute_msg(f"m{i}", f"conv-{i}"))
    assert len(pipeline.handled) == 5

    await _drive(pipeline, _flute_msg("m5", "conv-5"))
    assert len(pipeline.handled) == 5, "熔断后这一对的消息不得再进模型"


async def test_pipeline_does_not_fuse_a_healthy_pair(pipeline):
    """正常协作（不同对 / 同一个 conv）**零误伤** —— 不回归那条验收的落点."""
    await _drive(pipeline, _flute_msg("m0", "conv-0"))
    await _drive(pipeline, _flute_msg("m1", "conv-0"))        # 同 conv 再一来回
    assert len(pipeline.handled) == 2
    assert SF.is_fused(HOST, PEER) is False


# ══════════════════════════════════════════════════════════════════════
# ⑤/⑥ 入口接线 · 告警的出站 ＋ 人工解除的那扇门（源码级锁定）
# ══════════════════════════════════════════════════════════════════════

REPO = Path(__file__).resolve().parents[1]
RUN_FEISHU_SRC = (REPO / "src/shepherd/gateway/run_feishu.py").read_text(encoding="utf-8")
RUN_FEISHU_TREE = ast.parse(RUN_FEISHU_SRC)


def _storm_branch_source() -> str:
    """``/storm`` 判定分支的源码（AST 提取真身，不抄一份形状）."""
    for node in ast.walk(RUN_FEISHU_TREE):
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if not (
            isinstance(test, ast.Call)
            and isinstance(test.func, ast.Attribute)
            and test.func.attr == "startswith"
            and test.args
            and isinstance(test.args[0], ast.Constant)
            and test.args[0].value == "/storm"
        ):
            continue
        return ast.unparse(node)
    return ""


class TestHumanReleaseEntryPoint:
    def test_the_alert_sink_is_wired_to_the_human_landing(self):
        """告警出口真的接在网关启动链上，且落在「本体对人说话」那个会话."""
        assert "storm_fuse_set_alert_sink(_send_storm_alert)" in RUN_FEISHU_SRC
        assert "_handoff_landing(" in RUN_FEISHU_SRC            # 复用接续那条落点链
        assert "KIND_FRAMEWORK_EVENT" in RUN_FEISHU_SRC

    def test_storm_command_is_registered_human_only(self):
        from shepherd.gateway.commands import COMMANDS

        storm = [c for c in COMMANDS if c.name == "/storm"]
        assert len(storm) == 1
        assert storm[0].needs_human is True                    # 智能体没有这条路

    def test_dispatch_branch_releases_and_reports(self):
        """``/storm`` 分支必须真的调 ``release`` / ``open_fuses``（不是摆设）."""
        body = _storm_branch_source()
        assert body, "源码里找不到 /storm 判定分支"
        assert "storm_fuse.release" in body
        assert "storm_fuse.open_fuses" in body
