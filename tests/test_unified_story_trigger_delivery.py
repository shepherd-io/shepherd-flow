"""统一 Story 触发源 + 统一终态交付 — P2 / P3 / P4 / P5 验收测试。

设计来源：
- docs/design/flow-engine.md（统一抽象 A：StoryTrigger / trigger_story）
- docs/design/scheduling.md（统一抽象 B：Delivery / deliver + 通道适配与降级留痕）

覆盖：
- P2  统一抽象：来源字段落库、flow 两阶段绑定（1 / 0 / ≥2 命中）、绑定历史、幂等、审计
- P2  Delivery：五种终态、多目标去重、幂等、降级留痕、无目标留痕、状态是字段不是类型
- P2  共享能力提取：cron/delivery.py 再导出、CronDelivery 行为入口不变
- P3  request 接入：仅 request 建 Story；回复类类型一律绑既有 Story（绝不新建）
- P4  迁移与补齐：四个触发源 / 终态位置都走统一入口（机械验证）
- P5  联调：四源建 Story、五终态交付、多目标、幂等、降级、端到端 request → deliver
"""

from __future__ import annotations

import ast
import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src" / "shepherd"


def _run(coro):
    return asyncio.run(coro)


# 模块收集期捕获真实模块：防御其它测试模块把 sys.modules['shepherd.flow.db']
# 换成 fake（历史上有两个 fake_db fixture 直接赋值不恢复 → 「单文件跑通、全量
# setup error」）。本文件每个用例先把真实模块放回 sys.modules 再隔离 DB 路径。
_REAL_DB_MODULES = {
    name: sys.modules.get(name)
    for name in ("shepherd", "shepherd.flow", "shepherd.flow.db")
}


@pytest.fixture
def flow_env(tmp_path, monkeypatch):
    """临时 flow.db（隔离统一抽象用的 ``shepherd.flow.db``）。"""
    for name, real in _REAL_DB_MODULES.items():
        if real is not None and sys.modules.get(name) is not real:
            monkeypatch.setitem(sys.modules, name, real)
    import shepherd.flow.db as fdb

    path = str(tmp_path / "flow-unified.db")
    monkeypatch.setattr(fdb, "DB_PATH", path)
    monkeypatch.setattr(fdb, "FLOW_DB_PATH", path)
    fdb.ensure_schema()
    return fdb


@pytest.fixture
def quiet_matcher(monkeypatch):
    """把机械 flow 匹配器换成「无候选」（避免测试依赖扫描器与技能目录）。"""
    from shepherd.flow import trigger as st

    monkeypatch.setattr(st, "match_flows", lambda _text: [])
    return st


class _Transport:
    """可编排的假投递通道。"""

    def __init__(self, platform="feishu", supports_rich=True, rich_error=None, text_error=None):
        self.platform = platform
        self.supports_rich = supports_rich
        self.rich_error = rich_error
        self.text_error = text_error
        self.rich = []
        self.text = []

    async def send_rich(self, ident, form):
        if self.rich_error:
            raise RuntimeError(self.rich_error)
        # 通道协议收的是**意图**（RichForm，平台无关），不是渲染好的卡片 JSON
        # —— 「是什么形态」由平台适配器决定（Flute-7 出站路径统一）
        self.rich.append((ident, form))
        return {"ok": True}

    async def send_text(self, ident, text):
        if self.text_error:
            raise RuntimeError(self.text_error)
        self.text.append((ident, text))
        return {"ok": True}


def _channel(transports):
    """按平台分发的通道交付器（注入假通道，不打网络）。"""
    from shepherd.gateway.delivery_channels import ChannelDelivery

    def _factory(target):
        platform = target.split(":", 1)[0] if ":" in target else "feishu"
        transport = transports.get(platform)
        if transport is None:
            raise RuntimeError(f"no transport for platform {platform}")
        return transport

    return ChannelDelivery(transport_factory=_factory)


def _function_source(text, name):
    tree = ast.parse(text)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(text, node) or ""
    raise AssertionError(f"function {name} not found")


def _flute_msg(*, msg_type="request", content="需求正文", sender="peer-agent", conv="conv-1"):
    raw = {
        "_flute_original": {"type": msg_type, "sender": sender, "conversation_id": conv},
        "conversation_id": conv,
    }
    return SimpleNamespace(content=content, raw_payload=raw, user_id=sender)


# ══════════════════════════════════════════════════════════════
# P2 · 统一触发源（StoryTrigger / trigger_story）
# ══════════════════════════════════════════════════════════════


class TestUnifiedStoryTrigger:
    def test_create_story_records_source_fields(self, flow_env):
        """2.2 create_story 增加 source_type / source_ref / reply_channel → 落库可查。"""
        s = flow_env.create_story(
            title="外部需求", content="正文", assignee="peer-agent", user_id="u1",
            source_type="flute-request", source_ref="peer-agent|conv-1", reply_channel="flute",
        )
        got = flow_env.get_story(s.id)
        assert (got.source_type, got.source_ref, got.reply_channel) == (
            "flute-request", "peer-agent|conv-1", "flute",
        )

    def test_four_trigger_sources_share_one_entry(self, flow_env):
        """5.1 四种触发源各走一次 → 都能建 Story，来源字段正确。"""
        from shepherd.flow import trigger as st

        story_ids = []
        for idx, source in enumerate(st.SOURCE_TYPES):
            result = st.trigger_story(st.StoryTrigger(
                source_type=source,
                title=f"来源 {source}",
                content=f"正文 {source}",
                source_ref=f"ref-{idx}",
                reply_channel="feishu",
                flow_matcher=lambda _t: [],
            ))
            assert result.created is True
            story = flow_env.get_story(result.story_id)
            assert story.source_type == source
            assert story.source_ref == f"ref-{idx}"
            assert story.reply_channel == "feishu"
            story_ids.append(result.story_id)
        assert len(set(story_ids)) == 4

    def test_flow_unique_candidate_auto_binds_mechanically(self, flow_env):
        """2.3 命中 1 个 → 自动绑定（机械，不调用模型）。"""
        from shepherd.flow import trigger as st

        seen = []
        result = st.trigger_story(st.StoryTrigger(
            source_type=st.SOURCE_HUMAN, title="帮我修 bug", content="帮我修 bug",
            flow_matcher=lambda text: (seen.append(text), ["bug-fix"])[1],
        ))
        assert result.flow_status == st.FLOW_STATUS_BOUND
        assert flow_env.get_story(result.story_id).flow == "bug-fix"
        history = flow_env.list_flow_bindings(result.story_id)
        assert len(history) == 1
        assert history[0]["source"] == st.BIND_SOURCE_AUTO
        assert seen, "匹配器必须被调用（机械匹配，不猜）"

    def test_flow_no_candidate_is_explicitly_unbound(self, flow_env):
        """2.3 命中 0 个 → 留空 + 显式标注「未绑定流程」（不猜）。"""
        from shepherd.flow import trigger as st

        result = st.trigger_story(st.StoryTrigger(
            source_type=st.SOURCE_HUMAN, title="随便聊聊", content="随便聊聊",
            flow_matcher=lambda _t: [],
        ))
        story = flow_env.get_story(result.story_id)
        assert story.flow == ""
        assert story.flow_status == st.FLOW_STATUS_UNBOUND
        assert result.flow_status == st.FLOW_STATUS_UNBOUND

    def test_flow_multi_candidate_awaits_human(self, flow_env):
        """2.3 命中 ≥2 个 → 交给人类决策（显式「等待 flow 选择」状态，不自己挑）。"""
        from shepherd.flow import trigger as st

        result = st.trigger_story(st.StoryTrigger(
            source_type=st.SOURCE_HUMAN, title="做个东西", content="做个东西",
            flow_matcher=lambda _t: ["coding-flow", "test-flow"],
        ))
        assert result.pending_flow_selection is True
        assert result.candidates == ["coding-flow", "test-flow"]
        story = flow_env.get_story(result.story_id)
        assert story.flow == ""
        assert story.flow_status == st.FLOW_STATUS_PENDING

    def test_explicit_flow_beats_matcher(self, flow_env):
        """2.3 ① 触发源显式指定 → 唯一候选（不再匹配；禁止 LLM 凭空生成 flow 名）。

        契约变更（R4/B3 来源口径）：``flow=`` 是**程序传入**的流程名，调用方未声明
        ``flow_source`` ⇒ 落 ``BIND_SOURCE_SCANNER``（机械来源），不再是 ``explicit``
        （``explicit`` 现在专指人类/操作者显式指定，见 ``flow.trigger`` 来源口径）。
        """
        from shepherd.flow import trigger as st

        def _must_not_run(_text):
            raise AssertionError("显式指定 flow 时不应再匹配")

        result = st.trigger_story(st.StoryTrigger(
            source_type=st.SOURCE_CRON, title="定时任务", content="x",
            flow="ops-flow", flow_matcher=_must_not_run,
        ))
        assert result.candidates == ["ops-flow"]
        assert result.flow_status == st.FLOW_STATUS_BOUND
        history = flow_env.list_flow_bindings(result.story_id)
        assert history[0]["source"] == st.BIND_SOURCE_SCANNER

    def test_declared_flow_source_is_recorded(self, flow_env):
        """2.3 ① 调用方**显式声明**来源 → 按声明落库（人类显式指定 = ``explicit``）。

        契约变更（R4/B3）：``StoryTrigger.flow_source`` 是来源口径的唯一开关 ——
        操作者经 CLI 配置的 cron job flow 走这里（``cron/story_carrier.py``）。
        """
        from shepherd.flow import trigger as st

        result = st.trigger_story(st.StoryTrigger(
            source_type=st.SOURCE_CRON, title="定时任务", content="x",
            flow="ops-flow", flow_source=st.BIND_SOURCE_EXPLICIT,
            flow_matcher=lambda _t: [],
        ))
        assert result.candidates == ["ops-flow"]
        history = flow_env.list_flow_bindings(result.story_id)
        assert history[0]["source"] == st.BIND_SOURCE_EXPLICIT

    def test_human_selection_is_written_mechanically_with_history(self, flow_env):
        """2.3 多候选 → 人选后机械写入 flow + 绑定历史（谁绑的 / 为什么）。"""
        from shepherd.flow import trigger as st

        result = st.trigger_story(st.StoryTrigger(
            source_type=st.SOURCE_HUMAN, title="多候选", content="多候选",
            flow_matcher=lambda _t: ["coding-flow", "test-flow"],
        ))
        assert result.pending_flow_selection

        st.bind_flow(result.story_id, "test-flow", by="operator", reason="选 2",
                     source=st.BIND_SOURCE_HUMAN)

        story = flow_env.get_story(result.story_id)
        assert story.flow == "test-flow"
        assert story.flow_status == st.FLOW_STATUS_BOUND
        history = flow_env.list_flow_bindings(result.story_id)
        assert history[-1]["bound_by"] == "operator"
        assert history[-1]["source"] == st.BIND_SOURCE_HUMAN

    def test_trigger_dedup_same_source_creates_once(self, flow_env):
        """3.4 幂等：同一来源重复触发不重复建 Story（重连补发场景）。"""
        from shepherd.flow import trigger as st

        kwargs = dict(
            source_type=st.SOURCE_FLUTE_REQUEST, title="需求", content="需求",
            source_ref="peer-agent|conv-9", reply_channel="flute", dedup=True,
        )
        first = st.trigger_story(st.StoryTrigger(**kwargs))
        second = st.trigger_story(st.StoryTrigger(**kwargs))
        assert first.created is True
        assert second.created is False and second.dedup_hit is True
        assert second.story_id == first.story_id
        found = flow_env.find_story_by_trigger(
            st.flute_request_dedup_key("peer-agent", "conv-9")
        )
        assert found is not None and found.id == first.story_id

    def test_human_message_dedup_is_off_by_default(self, flow_env):
        """同一个人在同一个会话里提第二个需求是正常的，不是重复。"""
        from shepherd.flow import trigger as st

        kwargs = dict(source_type=st.SOURCE_HUMAN, title="需求", content="需求", source_ref="c1|u1")
        first = st.trigger_story(st.StoryTrigger(**kwargs))
        second = st.trigger_story(st.StoryTrigger(**kwargs))
        assert second.created is True and second.story_id != first.story_id

    def test_binding_mode_reuses_existing_story(self, flow_env):
        """2.1 绑定模式：传 story_id → 复用既有 Story，不新建。"""
        from shepherd.flow import trigger as st

        base = st.trigger_story(st.StoryTrigger(source_type=st.SOURCE_HUMAN, title="原始"))
        again = st.trigger_story(st.StoryTrigger(
            source_type=st.SOURCE_HUMAN, title="复用", story_id=base.story_id,
        ))
        assert again.created is False and again.story_id == base.story_id
        assert flow_env.get_story(base.story_id).title == "原始"

    def test_story_title_truncated_content_kept(self, flow_env):
        """2.1 Title/Content 分离：title 摘要 ≤50，content 存完整原文。"""
        from shepherd.flow import trigger as st

        long_text = "完整需求原文" * 30
        result = st.trigger_story(st.StoryTrigger(
            source_type=st.SOURCE_HUMAN, title=long_text, content=long_text,
            flow_matcher=lambda _t: [],
        ))
        story = flow_env.get_story(result.story_id)
        assert len(story.title) == 50
        assert story.content == long_text

    def test_trigger_is_audited(self, flow_env):
        """2.1 审计：记录这条 Story 是被什么引发的（来源 / 回程 / 绑定键）。"""
        from shepherd.flow import trigger as st

        result = st.trigger_story(st.StoryTrigger(
            source_type=st.SOURCE_AGENT_TOOL, title="工具建", content="工具建",
            source_ref="sess-1", flow_matcher=lambda _t: [],
        ))
        conn = flow_env._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM story_triggers WHERE story_id = ?", (result.story_id,)
            ).fetchall()
        finally:
            conn.close()
        assert len(rows) == 1
        assert rows[0]["source_type"] == "agent-tool"
        assert rows[0]["source_ref"] == "sess-1"

    def test_matcher_failure_is_not_a_guess(self, flow_env):
        """2.3 匹配器异常 → 判为无候选（留空 + 标注），绝不猜一个 flow。"""
        from shepherd.flow import trigger as st

        def _boom(_text):
            raise RuntimeError("scanner down")

        result = st.trigger_story(st.StoryTrigger(
            source_type=st.SOURCE_HUMAN, title="异常", content="异常", flow_matcher=_boom,
        ))
        assert result.candidates == []
        assert result.flow_status == st.FLOW_STATUS_UNBOUND


# ══════════════════════════════════════════════════════════════
# P2 · 统一终态交付（Delivery / deliver）
# ══════════════════════════════════════════════════════════════


class TestUnifiedDelivery:
    def _delivery(self, hub, **kwargs):
        base = dict(
            subject_type=hub.SUBJECT_STORY,
            subject_id="story-x1",
            subject_title="需求 X",
            final_status=hub.STATUS_COMPLETED,
            summary="做完了",
            pointer="story(action='view', story_id='story-x1')",
        )
        base.update(kwargs)
        return hub.Delivery(**base)

    def test_five_final_statuses_all_delivered(self, flow_env):
        """5.2 五种终态各交付一次 → 都送达，内容带 final_status。"""
        from shepherd.flow import delivery as hub

        transport = _Transport("feishu")
        channel = _channel({"feishu": transport})
        for status in hub.FINAL_STATUSES:
            d = self._delivery(hub, subject_id=f"story-{status}", final_status=status,
                               targets=["feishu:oc_demo"])
            out = _run(hub.deliver(d, channel=channel))
            assert out.delivered is True, status
            assert out.final_status == status

        assert len(transport.rich) == 5
        # 通道协议收到的是**意图**（RichForm）—— 断言「正文 / 字段里带 final_status」，
        # 而不是渲染后的卡片 JSON（形态由平台适配器决定，Flute-7）
        intents_text = json.dumps(
            [
                {"title": form.title, "body": form.body, "fields": form.fields}
                for _ident, form in transport.rich
            ],
            ensure_ascii=False,
        )
        for status in hub.FINAL_STATUSES:
            assert f"`{status}`" in intents_text

    def test_multi_target_dedup_and_both_receive(self, flow_env):
        """5.3 多目标交付：任务 owner + 外部提出者都收到；同目标去重保序。"""
        from shepherd.flow import delivery as hub

        feishu = _Transport("feishu")
        flute = _Transport("flute", supports_rich=False)
        channel = _channel({"feishu": feishu, "flute": flute})
        d = self._delivery(hub, subject_id="story-multi",
                           targets=["flute:peer-agent", "feishu:oc_owner", "feishu:oc_owner"])
        out = _run(hub.deliver(d, channel=channel))

        assert out.targets == ["flute:peer-agent", "feishu:oc_owner"]
        assert out.delivered is True and len(out.results) == 2
        assert [ident for ident, _t in flute.text] == ["peer-agent"]
        assert [ident for ident, _c in feishu.rich] == ["oc_owner"]

    def test_resolve_targets_from_source_channel_assignee(self, flow_env, monkeypatch):
        """2.6 source_type + reply_channel + assignee → 目标列表（多目标）。"""
        from shepherd.cron import delivery as cron_delivery
        from shepherd.flow import delivery as hub

        monkeypatch.setattr(cron_delivery, "owner_home_target", lambda owner: f"feishu:oc_{owner}")
        targets = hub.resolve_targets(
            source_type="flute-request", source_ref="peer-agent|conv-3",
            reply_channel="flute", assignee="owner-agent",
        )
        assert targets == ["flute:peer-agent", "feishu:oc_owner-agent"]

    def test_session_internal_source_produces_no_external_target(self, flow_env):
        """会话内来源（reply_channel=none）不产生外部目标 —— 结果本来就在对话里。"""
        from shepherd.flow import delivery as hub

        assert hub.resolve_targets(
            source_type="agent-tool", source_ref="sess-1", reply_channel="none",
        ) == []

    def test_delivery_idempotent(self, flow_env):
        """5.4 幂等：同一终态重复触发 → 只交付一次。"""
        from shepherd.flow import delivery as hub

        transport = _Transport("feishu")
        channel = _channel({"feishu": transport})
        d = self._delivery(hub, subject_id="story-idem", targets=["feishu:oc_demo"])

        first = _run(hub.deliver(d, channel=channel))
        second = _run(hub.deliver(d, channel=channel))

        assert first.delivered is True
        assert second.duplicate is True and second.delivered is False
        assert len(transport.rich) == 1
        assert hub.find_delivery(hub.delivery_dedup_key(d)) is not None

    def test_degrade_by_platform_records_reason(self, flow_env):
        """5.5 降级留痕：富形态不可用 → 降级为文本，且降级原因被记录。"""
        from shepherd.flow import delivery as hub

        flute = _Transport("flute", supports_rich=False)
        channel = _channel({"flute": flute})
        d = self._delivery(hub, subject_id="story-degrade", targets=["flute:peer-agent"])
        out = _run(hub.deliver(d, channel=channel))

        assert out.delivered is True and out.forms == ["markdown"]
        assert "平台不支持富形态" in out.as_dict()["degrade_reason"]
        assert flute.text and not flute.rich
        record = hub.find_delivery(hub.delivery_dedup_key(d))
        assert "平台不支持富形态" in record["degrade"]

    def test_degrade_by_send_failure_records_reason(self, flow_env):
        """5.5 富形态发送失败 → 同样降级为文本并留痕。"""
        from shepherd.flow import delivery as hub

        transport = _Transport("feishu", supports_rich=True, rich_error="boom")
        channel = _channel({"feishu": transport})
        d = self._delivery(hub, subject_id="story-degrade2", targets=["feishu:oc_demo"])
        out = _run(hub.deliver(d, channel=channel))

        assert out.delivered is True and out.forms == ["markdown"]
        assert "富形态发送失败" in out.as_dict()["degrade_reason"]

    def test_no_target_leaves_trace(self, flow_env):
        """2.6 无外部目标不算投递失败，但要留痕（不静默）。"""
        from shepherd.flow import delivery as hub

        d = self._delivery(hub, subject_id="story-notarget", reply_channel="none",
                           source_ref="sess-1")
        out = _run(hub.deliver(d))
        assert out.delivered is False
        assert "无外部投递目标" in out.error
        assert hub.find_delivery(hub.delivery_dedup_key(d)) is not None

    def test_delivery_proceeds_when_trace_unavailable(self, flow_env, tmp_path, monkeypatch):
        """留痕不可用（DB 打不开）**不影响投递** —— 留痕是下游，不是前置条件。"""
        from shepherd.flow import delivery as hub

        monkeypatch.setattr(flow_env, "DB_PATH", str(tmp_path / "gone" / "flow.db"))
        with pytest.raises(sqlite3.OperationalError):
            flow_env._connect()  # 前提成立：留痕库确实不可用

        transport = _Transport("feishu", supports_rich=True, rich_error="403 permission denied")
        channel = _channel({"feishu": transport})
        d = self._delivery(hub, subject_id="story-trace-down", targets=["feishu:oc_demo"])
        out = _run(hub.deliver(d, channel=channel))

        assert out.delivered is True                      # 投递照做
        assert out.forms == ["markdown"]                  # 富形态失败 → 降级
        assert "权限不足" in out.as_dict()["degrade_reason"]  # 降级原因照记
        assert transport.text and not transport.rich      # 文本真的发出去了
        assert "unable to open database file" in out.trace_error   # 留痕失败可见
        # 交付结果本身没被留痕问题污染
        assert out.error == "" and out.duplicate is False

    def test_trace_unavailable_keeps_delivering_on_repeat(self, flow_env, tmp_path, monkeypatch):
        """留痕不可用时无法判幂等 → **宁可重复投递，也不可漏投**（且不抛异常）。"""
        from shepherd.flow import delivery as hub

        monkeypatch.setattr(flow_env, "DB_PATH", str(tmp_path / "gone2" / "flow.db"))
        transport = _Transport("feishu")
        channel = _channel({"feishu": transport})
        d = self._delivery(hub, subject_id="story-trace-down-2", targets=["feishu:oc_demo"])

        first = _run(hub.deliver(d, channel=channel))
        second = _run(hub.deliver(d, channel=channel))

        assert first.delivered is True and second.delivered is True
        assert len(transport.rich) == 2                 # 投递优先，不因留痕缺失而漏
        assert "unable to open database file" in second.trace_error

    def test_status_is_field_not_message_type(self, flow_env):
        """7 final_status 取值 completed/failed/blocked/cancelled/timeout；未知明确报错。"""
        from shepherd.flow import delivery as hub

        assert hub.FINAL_STATUSES == ("completed", "failed", "blocked", "cancelled", "timeout")
        assert hub.normalize_status("done") == hub.STATUS_COMPLETED
        assert hub.normalize_status("escalated") == hub.STATUS_BLOCKED
        assert hub.normalize_status("timed_out") == hub.STATUS_TIMEOUT
        with pytest.raises(ValueError):
            hub.normalize_status("whatever")

    def test_flow_pending_state_is_delivered_as_blocked(self, flow_env):
        """2.3 「等待 flow 选择」这个状态本身也要能交付出去（否则卡住但不说话）。"""
        from shepherd.flow import delivery as hub
        from shepherd.flow import trigger as st

        result = st.trigger_story(st.StoryTrigger(
            source_type=st.SOURCE_FLUTE_REQUEST, title="多候选需求", content="多候选需求",
            source_ref="peer-agent|conv-7", reply_channel="flute",
            flow_matcher=lambda _t: ["coding-flow", "ops-flow"],
        ))
        assert result.pending_flow_selection

        flute = _Transport("flute", supports_rich=False)
        channel = _channel({"flute": flute})
        d = hub.flow_pending_delivery(
            result.story, result.candidates,
            asker="flute:peer-agent", target="flute:peer-agent",
        )
        out = _run(hub.deliver(d, channel=channel))

        assert out.delivered is True
        assert out.final_status == hub.STATUS_BLOCKED
        text = flute.text[0][1]
        assert "coding-flow" in text and "ops-flow" in text

    def test_story_delivery_infers_targets_from_story(self, flow_env):
        """2.6 由 Story 的来源与回程信息构造交付（request → 提出方）。"""
        from shepherd.flow import delivery as hub
        from shepherd.flow import trigger as st

        result = st.trigger_story(st.StoryTrigger(
            source_type=st.SOURCE_FLUTE_REQUEST, title="外部需求", content="外部需求",
            source_ref="peer-agent|conv-8", reply_channel="flute", flow_matcher=lambda _t: [],
        ))
        d = hub.story_delivery(result.story, final_status=hub.STATUS_COMPLETED, summary="完成")
        assert d.subject_id == result.story_id
        assert hub.resolve_targets(**{
            "source_type": d.source_type, "source_ref": d.source_ref,
            "reply_channel": d.reply_channel, "assignee": d.assignee,
        }) == ["flute:peer-agent"]


# ══════════════════════════════════════════════════════════════
# P2 · 共享能力提取自 cron/delivery.py
# ══════════════════════════════════════════════════════════════


class TestSharedChannelCapability:
    def test_cron_delivery_reexports_shared_module(self):
        """2.5 提取共享能力后既有符号仍可导入（cron 行为不变）。"""
        from shepherd.cron import delivery as cron_delivery
        from shepherd.gateway import delivery_channels as shared

        assert cron_delivery.CronDelivery is shared.ChannelDelivery
        for name in (
            "DeliveryResult", "build_card", "parse_target", "is_permission_error",
            "FeishuTransport", "FluteTransport", "default_transport_factory",
            "DEGRADE_PLATFORM", "DEGRADE_PERMISSION", "DEGRADE_SEND_FAILED",
        ):
            assert hasattr(cron_delivery, name), name

    def test_flute_has_no_rich_form(self, flow_env):
        """牧笛只支持文本 → 通道能力协商返回「降级 + 原因」。"""
        from shepherd.plugins.platforms.flute.transport import FluteTransport
        from shepherd.gateway.delivery_channels import parse_target

        assert parse_target("flute:peer-agent") == ("flute", "peer-agent")
        assert FluteTransport().supports_rich is False

    def test_cron_terminal_paths_go_through_hub(self):
        """2.5 cron 的三处终态投递（结果 / 升级 / 暂停）都经统一入口。"""
        text = (SRC / "cron" / "delivery.py").read_text(encoding="utf-8")
        assert "from ..flow import delivery as hub" in text
        assert text.count("await _hub_deliver(") >= 3


# ══════════════════════════════════════════════════════════════
# P3 · request 接入
# ══════════════════════════════════════════════════════════════


class TestFluteRequestIntake:
    def test_request_creates_story_with_flute_reply_channel(self, flow_env, quiet_matcher):
        """3.1/3.3 入站 request → 建 Story（source_type=flute-request, reply_channel=flute）。"""
        from shepherd.gateway import core as gw

        prompt = _run(gw._flute_request_intake(_flute_msg()))

        assert prompt, "request 必须产出吸入提示"
        story = flow_env.find_story_by_trigger(
            quiet_matcher.flute_request_dedup_key("peer-agent", "conv-1")
        )
        assert story is not None
        assert story.source_type == "flute-request"
        assert story.reply_channel == "flute"
        assert story.source_ref == "peer-agent|conv-1"
        assert story.flow_status == quiet_matcher.FLOW_STATUS_UNBOUND
        assert story.id in prompt

    def test_request_prompt_demands_convergent_breakdown(self, flow_env, quiet_matcher):
        """3.5 需求 → 任务收敛式拆解（不是把 request 内容直接当任务执行）。"""
        from shepherd.gateway import core as gw

        prompt = _run(gw._flute_request_intake(_flute_msg(content="帮我做一个报表系统")))
        assert "收敛式拆解" in prompt
        assert "不要把需求正文直接当作一个任务执行" in prompt
        assert "帮我做一个报表系统" in prompt

    def test_reply_types_never_create_story(self, flow_env, quiet_matcher):
        """3.2 回复类类型（deliver/done/feedback/reply/answer）一律不新建 Story。"""
        from shepherd.gateway import core as gw

        for msg_type in ("deliver", "done", "feedback", "reply", "answer"):
            assert _run(gw._flute_request_intake(_flute_msg(msg_type=msg_type))) == ""

        conn = flow_env._connect()
        try:
            count = conn.execute("SELECT COUNT(*) AS c FROM flow_stories").fetchone()["c"]
        finally:
            conn.close()
        assert count == 0

    def test_reply_types_bind_existing_story(self, flow_env, quiet_matcher):
        """3.2 回复类类型绑到**既有** Story（按请求会话键反查，不新建）。"""
        from shepherd.gateway import core as gw

        _run(gw._flute_request_intake(_flute_msg(conv="conv-bind")))
        story_id = gw._lookup_story_for_conversation("peer-agent", "conv-bind")
        assert story_id.startswith("story-")
        assert gw._lookup_story_for_conversation("peer-agent", "conv-unknown") == ""

    def test_request_idempotent_by_conversation(self, flow_env, quiet_matcher):
        """3.4 幂等：同一 conversation_id 重复 request 不重复建 Story（重连补发）。"""
        from shepherd.gateway import core as gw

        first = _run(gw._flute_request_intake(_flute_msg(conv="conv-replay")))
        second = _run(gw._flute_request_intake(_flute_msg(conv="conv-replay")))

        conn = flow_env._connect()
        try:
            count = conn.execute("SELECT COUNT(*) AS c FROM flow_stories").fetchone()["c"]
        finally:
            conn.close()
        assert count == 1
        assert "重复" in second and "不要重复建 Story" in second
        story_id = flow_env.find_story_by_trigger(
            quiet_matcher.flute_request_dedup_key("peer-agent", "conv-replay")
        ).id
        assert story_id in first

    def test_non_flute_message_is_untouched(self, flow_env):
        """非牧笛消息 / 无原始负载 → 不介入（返回空提示）。"""
        from shepherd.gateway import core as gw

        plain = SimpleNamespace(content="普通消息", raw_payload={}, user_id="u1")
        assert _run(gw._flute_request_intake(plain)) == ""

    def test_multi_candidate_request_delivers_pending_question(self, flow_env, monkeypatch):
        """3.3 多候选 → 交付「请求输入」给提出方，并在提示里带上候选与询问。"""
        from shepherd.gateway import core as gw
        from shepherd.flow import trigger as st

        monkeypatch.setattr(st, "match_flows", lambda _t: ["coding-flow", "ops-flow"])
        logged = {}

        async def _fake_deliver(d):
            logged["delivery"] = d
            from shepherd.flow import delivery as hub

            return hub.DeliveryOutcome(delivered=True, final_status=d.final_status,
                                       targets=list(d.targets))

        from shepherd.flow import delivery as hub

        monkeypatch.setattr(hub, "deliver", _fake_deliver)
        prompt = _run(gw._flute_request_intake(_flute_msg(conv="conv-multi")))

        assert logged["delivery"].final_status == "blocked"
        assert logged["delivery"].targets == ["flute:peer-agent"]
        assert "coding-flow" in prompt and "ops-flow" in prompt


# ══════════════════════════════════════════════════════════════
# P4 · 迁移与补齐（机械验证）
# ══════════════════════════════════════════════════════════════

TRIGGER_SITES = (
    "gateway/run_feishu.py",
    "gateway/core.py",
    "cron/story_carrier.py",
    "tools/story.py",
)

DELIVERY_SITES = (
    "gateway/run_feishu.py",
    "cron/delivery.py",
    "kanban/tools.py",
    "kanban/worker.py",
)


class TestMigrationNoResidue:
    @pytest.mark.parametrize("rel", TRIGGER_SITES)
    def test_trigger_sources_use_unified_entry(self, rel):
        """4.3/4.4/4.5 + 3.3 四个触发源都经统一入口建 Story。"""
        text = (SRC / rel).read_text(encoding="utf-8")
        assert "flow import trigger" in text, rel
        assert "trigger_issue(" in text, rel

    @pytest.mark.parametrize("rel", DELIVERY_SITES)
    def test_terminal_sites_use_unified_entry(self, rel):
        """4.6 终态位置都经统一交付入口（自己发消息的地方 = 0）。

        `kanban/worker.py` 走看板侧的统一交付封装 `_deliver_task_terminal`
        （它内部再调 `flow.delivery.deliver`），因此接受两种等价接法。
        """
        text = (SRC / rel).read_text(encoding="utf-8")
        assert ("flow import delivery" in text) or ("_deliver_task_terminal" in text), rel

    def test_ensure_story_no_longer_writes_db_directly(self):
        """4.3 人类消息路径：`_ensure_story` 不再自己落库，全部委托统一入口。"""
        text = (SRC / "gateway" / "run_feishu.py").read_text(encoding="utf-8")
        body = _function_source(text, "_ensure_story")
        assert "trigger_issue(" in body
        assert "create_issue(" not in body
        assert "create_phases_for_flow(" not in body

    def test_story_completed_notify_goes_through_delivery(self):
        """4.6 完成通知不再自己发消息 —— 交给 `_deliver_story_terminal`。"""
        text = (SRC / "gateway" / "run_feishu.py").read_text(encoding="utf-8")
        body = _function_source(text, "_send_story_advance_notify")
        assert "_deliver_story_terminal(" in body
        marker = '\n        if kind == "completed":'   # 独立 if（不是 elif）
        start = body.index(marker)
        completed_branch = body[start:body.index("return", start) + len("return")]
        assert "_deliver_story_terminal(" in completed_branch
        assert "send_message" not in completed_branch

    def test_kanban_block_carries_need_and_delivers(self, flow_env, monkeypatch):
        """4.1 看板 blocked 必须携带「我需要什么」投递出去（不是静默等待）。"""
        from shepherd.flow import delivery as hub
        from shepherd.kanban import tools as kanban_tools

        captured = {}

        async def _fake_deliver(d, *, channel=None):
            captured["delivery"] = d
            return hub.DeliveryOutcome(delivered=True, final_status=d.final_status,
                                       targets=list(d.targets))

        monkeypatch.setattr(hub, "deliver", _fake_deliver)
        task = SimpleNamespace(id="t_x", title="卡住的任务", created_by="", assignee="")
        outcome = _run(kanban_tools._deliver_task_terminal(
            task, final_status="blocked", summary="需要输入",
            detail="我需要什么 · Need: 缺少飞书应用密钥",
        ))

        assert captured["delivery"].final_status == "blocked"
        assert "缺少飞书应用密钥" in captured["delivery"].detail
        assert captured["delivery"].subject_type == "task"
        assert outcome["delivered"] is True

    def test_cron_suspended_is_status_notice_not_request(self):
        """4.2 cron suspended：暂停通知（状态）与「请求输入」分开（不同 final_status）。"""
        text = (SRC / "cron" / "delivery.py").read_text(encoding="utf-8")
        body = _function_source(text, "notify_suspended")
        assert 'final_status="cancelled"' in body
        assert "非求助" in body


# ══════════════════════════════════════════════════════════════
# P5 · 联调：端到端
# ══════════════════════════════════════════════════════════════


class TestEndToEnd:
    def test_request_to_delivery_success_and_failure(self, flow_env, quiet_matcher):
        """26 端到端：外部 request → 建 Story → 交付回提出方（成功 + 失败各一次）。"""
        from shepherd.flow import delivery as hub
        from shepherd.gateway import core as gw

        flute = _Transport("flute", supports_rich=False)
        channel = _channel({"flute": flute})

        # ── 成功 ──
        _run(gw._flute_request_intake(_flute_msg(content="做一个周报汇总", conv="conv-ok")))
        story_ok = flow_env.find_story_by_trigger(
            quiet_matcher.flute_request_dedup_key("peer-agent", "conv-ok")
        )
        out_ok = _run(hub.deliver(
            hub.story_delivery(story_ok, final_status=hub.STATUS_COMPLETED, summary="周报已产出"),
            channel=channel,
        ))

        # ── 失败 ──
        _run(gw._flute_request_intake(_flute_msg(content="做一个数据迁移", conv="conv-bad")))
        story_bad = flow_env.find_story_by_trigger(
            quiet_matcher.flute_request_dedup_key("peer-agent", "conv-bad")
        )
        out_bad = _run(hub.deliver(
            hub.story_delivery(story_bad, final_status=hub.STATUS_FAILED,
                               summary="迁移失败", detail="目标库不可写"),
            channel=channel,
        ))

        assert out_ok.delivered is True and out_bad.delivered is True
        assert out_ok.targets == ["flute:peer-agent"]
        assert out_bad.targets == ["flute:peer-agent"]
        texts = [text for _ident, text in flute.text]
        assert any("completed" in t and "周报已产出" in t for t in texts)
        assert any("failed" in t and "目标库不可写" in t for t in texts)
        # 交付不会反过来建 Story（回声防护：交付后 Story 数不变）
        conn = flow_env._connect()
        try:
            count = conn.execute("SELECT COUNT(*) AS c FROM flow_stories").fetchone()["c"]
        finally:
            conn.close()
        assert count == 2

    def test_delivery_does_not_feed_back_into_new_story(self, flow_env):
        """5.7 回声防护：交付消息（deliver 类型）不触发新建 Story。"""
        from shepherd.gateway import core as gw
        from shepherd.flow import trigger as st

        # 先有既有 Story（request 建的）
        from shepherd.gateway import core as gw_mod  # noqa: F401

        st.trigger_story(st.StoryTrigger(
            source_type=st.SOURCE_FLUTE_REQUEST, title="原需求", content="原需求",
            source_ref="peer-agent|conv-echo", reply_channel="flute", dedup=True,
            flow_matcher=lambda _t: [],
        ))
        # 交付消息回流（同一 conversation_id）→ 不新建
        assert _run(gw._flute_request_intake(_flute_msg(msg_type="deliver", conv="conv-echo"))) == ""
        conn = flow_env._connect()
        try:
            count = conn.execute("SELECT COUNT(*) AS c FROM flow_stories").fetchone()["c"]
        finally:
            conn.close()
        assert count == 1
