"""非本体消息卡片化落地测试（设计 §L2.9）。

六条验收（每条都有**实跑证据**，不是「看起来对」）:

  ① 卡片化：分身 / 系统 / 其他智能体消息 ⇒ **卡片**；本体消息 ⇒ **普通消息**
  ② 一眼可辨：卡片形态与本体消息形态**明显不同**（两类消息对照）
  ③ 话题回复：本体的回复 ⇒ 挂在**卡片的话题**里（主线不受污染）
  ④ 排队不打断：人类那一轮进行中 ⇒ 报表**等待**（贴时序）
  ⑤ 精简：报表卡片正文 = 结论**概要**（不是全文照搬）
  ⑥ 不回归：本体消息形态**逐字不变**；显式 ``msg_type`` 跳过卡片化；
     适配器不支持卡片 / 平台不支持话题 ⇒ **回落**（消息不丢）

设计约束（本测试守护的性质）:

  - 形态判定在**投递层**：调用方只传 ``source``（事实），不选 ``msg_type``
  - 三层开关**各自独立**（关掉 ⇒ 回到接线前的形态）
"""

from __future__ import annotations

import ast
import asyncio
import time
from pathlib import Path

import pytest

from shepherd.gateway import card_topic
from shepherd.gateway import card_trace
from shepherd.gateway import non_self_card
from shepherd.gateway.adapter_base import SendResult
from shepherd.gateway.delivery import (
    KIND_FRAMEWORK_EVENT,
    KIND_RESPONSE,
    KIND_TOOL_PROGRESS,
    DeliveryEngine,
)
from shepherd.locales import LocaleManager

T = LocaleManager("zh").t

#: ``run_feishu`` 模块级有重依赖（LLM / 监听器 / WS）——**不 import**，
#: 按本仓既有测试模式从源码里抽函数本体（见 ``tests/test_card_trace.py``）。
RUN_FEISHU = Path(__file__).resolve().parents[1] / "src/shepherd/gateway/run_feishu.py"

#: 中性测试署名（**不写任何真实实例名**）
BYLINE = "Host·3号"
BYLINE_ALT = "Host·4号"
CHAT = "oc_demo_chat"
BODY = "① 做了什么：跑了一遍回归\n② 结果：全绿"
CARD_ID = "om_card_1"
REPLY_ID = "om_reply_1"


# ══════════════════════════════════════════════════════════════════════
# 假适配器（平台边界观察点）· Fake adapters
# ══════════════════════════════════════════════════════════════════════


class _CardAdapter:
    """支持卡片 + 话题回复的假适配器（能力探测应判为「支持」）。"""

    def __init__(self, *, thread_error: str = "") -> None:
        self.sent: list[dict] = []
        self.replies: list[dict] = []
        #: 非空 ⇒ 第一次话题回复失败（用于验证「退一步回普通引用回复」）
        self.thread_error = thread_error

    async def send_message(self, target, content, msg_type="text", card_template=None):
        self.sent.append({
            "target": target,
            "content": content,
            "msg_type": msg_type,
            "card_template": card_template,
        })
        return SendResult(success=True, message_id=f"om_{len(self.sent)}")

    async def reply_message(
        self, message_id, content, msg_type="text", *,
        card_template=None, reply_in_thread=True,
    ):
        self.replies.append({
            "message_id": message_id,
            "content": content,
            "msg_type": msg_type,
            "card_template": card_template,
            "reply_in_thread": reply_in_thread,
        })
        if reply_in_thread and self.thread_error:
            return SendResult(success=False, error=self.thread_error)
        return SendResult(success=True, message_id=f"om_rep_{len(self.replies)}")


class _LegacyAdapter:
    """**不支持**卡片的假适配器（只有老三参 ``send_message``）。"""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_message(self, target, content, msg_type="text"):
        self.sent.append({"target": target, "content": content, "msg_type": msg_type})
        return SendResult(success=True, message_id=f"om_{len(self.sent)}")


def _engine(**kw) -> DeliveryEngine:
    """带渲染函数的引擎（= 网关接线后的形态）· Engine with a translator."""
    kw.setdefault("translator", T)
    return DeliveryEngine(**kw)


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _clean_anchor():
    """每条用例前后清锚点（进程级寄存器不串味）· Reset the topic anchor."""
    card_topic.clear()
    yield
    card_topic.clear()


# ══════════════════════════════════════════════════════════════════════
# ① 谁发的 ⇒ 什么形态
# ══════════════════════════════════════════════════════════════════════


class TestSourceResolvesForm:
    def test_self_message_stays_plain(self):
        """🔴 本体消息 ⇒ **普通消息**（不卡片化）—— 本卡第一红线。"""
        adapter = _CardAdapter()
        _run(_engine().deliver(
            adapter, CHAT, "**普通回复**", kind=KIND_RESPONSE, source=non_self_card.SOURCE_SELF,
        ))
        assert adapter.sent[-1]["msg_type"] == "markdown"
        assert adapter.sent[-1]["card_template"] is None
        print(f"\n[① 本体消息] msg_type={adapter.sent[-1]['msg_type']}（普通消息 ✅）")

    def test_byline_infers_avatar(self):
        """署名非空（有号）= 分身 —— 调用方**连 source 都不用传**。"""
        adapter = _CardAdapter()
        _run(_engine().deliver(
            adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT, sender=BYLINE,
        ))
        assert adapter.sent[-1]["msg_type"] == "card"
        assert adapter.sent[-1]["card_template"] is not None

    @pytest.mark.parametrize(
        "source",
        [
            non_self_card.SOURCE_AVATAR,
            non_self_card.SOURCE_SYSTEM,
            non_self_card.SOURCE_OTHER_AGENT,
        ],
    )
    def test_each_non_self_source_becomes_card(self, source):
        """分身 / 系统 / 其他智能体 —— **三种都卡片化**（不止汇报）。"""
        adapter = _CardAdapter()
        _run(_engine().deliver(adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT, source=source))
        assert adapter.sent[-1]["msg_type"] == "card"
        card = adapter.sent[-1]["card_template"]
        # 「类型」一行按来源不同 ⇒ 三种非本体来源**互相可辨**
        assert T(non_self_card.kind_key(source)) in str(card["elements"])
        print(f"\n[① 来源={source}] 类型行={T(non_self_card.kind_key(source))}")

    def test_unknown_source_is_treated_as_self(self):
        """未知来源 ⇒ 按本体处理（形态回落现状）—— 拿不准**不升级**形态。"""
        assert non_self_card.resolve_source("nonsense", byline="") == non_self_card.SOURCE_SELF
        assert non_self_card.resolve_source("nonsense", byline=BYLINE) == non_self_card.SOURCE_AVATAR
        assert non_self_card.is_non_self("") is False
        assert non_self_card.is_non_self(non_self_card.SOURCE_SELF) is False


# ══════════════════════════════════════════════════════════════════════
# ② 一眼可辨：卡片 vs 本体消息（对照）
# ══════════════════════════════════════════════════════════════════════


class TestVisuallyDistinct:
    def test_card_has_source_subject_boundary(self):
        """「邮件投递」三要素：**有来源 / 有标题 / 有边界**。"""
        adapter = _CardAdapter()
        _run(_engine().deliver(
            adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
            source=non_self_card.SOURCE_AVATAR, sender=BYLINE, title="跑了回归",
        ))
        card = adapter.sent[-1]["card_template"]
        flat = str(card)
        assert BYLINE in flat, "卡片缺「来源」"
        assert "跑了回归" in flat, "卡片缺「标题」"
        assert T("card.non_self_boundary") in flat, "卡片缺「边界」"
        assert card["header"]["title"]["content"].startswith("📨")
        print(f"\n[② 卡片] header={card['header']['title']['content']}")
        print(f"[② 卡片] elements={len(card['elements'])} 块 · 类型行={T('card.non_self_kind', kind='')}")

    def test_card_vs_plain_are_visibly_different(self):
        """两类消息**对照**：卡片的 msg_type 与结构都不同（本体消息没有卡片外壳）。"""
        adapter = _CardAdapter()
        _run(_engine().deliver(
            adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
            source=non_self_card.SOURCE_AVATAR, sender=BYLINE,
        ))
        _run(_engine().deliver(
            adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
            source=non_self_card.SOURCE_SELF, sender="",
        ))
        non_self_msg, self_msg = adapter.sent[-2], adapter.sent[-1]
        assert non_self_msg["msg_type"] == "card"
        assert self_msg["msg_type"] == "markdown"
        assert self_msg["card_template"] is None
        print(f"\n[② 对照] 非本体 → {non_self_msg['msg_type']}（有卡片外壳）")
        print(f"[② 对照] 本体   → {self_msg['msg_type']}（普通消息，无外壳）")
        assert str(non_self_msg) != str(self_msg)

    def test_non_self_header_differs_per_source(self):
        """三种非本体来源的**类型行 + 头部配色**各不相同 ⇒ 互相也能辨。"""
        adapter = _CardAdapter()
        seen: dict[str, str] = {}
        for source in non_self_card.NON_SELF_SOURCES:
            _run(_engine().deliver(
                adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT, source=source,
            ))
            card = adapter.sent[-1]["card_template"]
            seen[source] = card["header"]["template"]
            assert T(non_self_card.kind_key(source)) in str(card["elements"])
        assert len(set(seen.values())) == len(non_self_card.NON_SELF_SOURCES)
        print(f"\n[② 来源可辨] {seen}")


# ══════════════════════════════════════════════════════════════════════
# ②b 卡片**类型事实**可辨：分身消息卡（non_self）vs 分身汇报卡（report）
# ══════════════════════════════════════════════════════════════════════

def _card_of(card_kind: str, *, source: str = non_self_card.SOURCE_AVATAR,
             title: str = "跑了回归") -> dict:
    """跑一遍**真**投递层，取回真实构造出的卡片 JSON（kind 事实经投递层流入）。"""
    adapter = _CardAdapter()
    _run(_engine().deliver(
        adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
        source=source, sender=BYLINE if source == non_self_card.SOURCE_AVATAR else "",
        title=title, card_kind=card_kind,
    ))
    return adapter.sent[-1]["card_template"]


def _kind_line(card: dict) -> str:
    """卡片内「类型」行（= 第一个 div：来源行 + 类型行，取最后一行）。"""
    return card["elements"][0]["text"]["content"].split("\n")[-1]


def _note(card: dict) -> str:
    """卡片脚注（最后一个 note 元素的纯文本）。"""
    note = [e for e in card["elements"] if e.get("tag") == "note"][-1]
    return note["elements"][0]["content"]


def _report_egress_into(adapter, engine):
    """抽 ``_deliver_report_card`` + ``_deliver_out_async`` **真**本体（不 import 重模块）。

    只把平台出口换成捕获适配器 + 投递层换成带渲染函数的真
    :class:`DeliveryEngine` ⇒ 调生产出站门时卡片**真的**被构造出来
    （``card_kind=report`` 经投递层流到 ``build_card``）。
    """
    tree = ast.parse(RUN_FEISHU.read_text(encoding="utf-8"))
    wanted = ("_deliver_report_card", "_deliver_out_async")
    nodes = [
        n for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in wanted
    ]
    assert len(nodes) == len(wanted), f"run_feishu 里应有两个出站门函数：{[n.name for n in nodes]}"
    module = ast.Module(body=nodes, type_ignores=[])
    sentinel = object()
    ns: dict = {
        "_run_async": asyncio.run,
        "KIND_FRAMEWORK_EVENT": KIND_FRAMEWORK_EVENT,
        "KIND_RESPONSE": KIND_RESPONSE,
        "KIND_TOOL_PROGRESS": KIND_TOOL_PROGRESS,
        "card_trace": card_trace,
        "Any": object,
        "_ADAPTER_UNSET": sentinel,
        "adapter": adapter,
        "_DELIVERY_ENGINE": engine,
    }
    exec(compile(module, str(RUN_FEISHU), "exec"), ns)  # noqa: S102 - 本仓既有测试手法
    return ns["_deliver_report_card"]


class TestKindDistinguishable:
    """``kind`` 是**事实**：``report`` 与 ``non_self`` 的抬头 / 类型 / 脚注**各不同**。

    两张卡的 ``source`` 都是 ``avatar`` ⇒ 单靠 source 永远分不开
    （用户裁定 R1 抬头 + 类型 + 脚注三分流，判据 = 调用方声明的 kind 事实）。
    """

    def test_report_header_differs_from_non_self(self):
        """N1 抬头可区分：同 source、同署名下两张卡 ``header.title`` **不相等**。"""
        report = _card_of(card_trace.KIND_REPORT)
        plain = _card_of("")
        report_head = report["header"]["title"]["content"]
        plain_head = plain["header"]["title"]["content"]
        assert report_head != plain_head
        assert report_head == T("card.non_self_header_report", by=BYLINE)
        assert plain_head == T("card.non_self_header", by=BYLINE)
        print(f"\n[N1] report={report_head!r}\n     non_self={plain_head!r}")

    def test_report_kind_line_differs_and_reads_as_report(self):
        """N2 类型可区分：卡内「类型」行不同，且分别对应各自语义。"""
        report = _kind_line(_card_of(card_trace.KIND_REPORT))
        plain = _kind_line(_card_of(""))
        assert report != plain
        assert T("card.non_self_kind_report") in report
        assert T("card.non_self_kind_avatar") in plain
        print(f"\n[N2] report={report!r}\n     non_self={plain!r}")

    def test_report_note_differs_and_is_not_the_non_self_note(self):
        """N3 脚注可区分：``note`` 文本不同；report 脚注**不含**「这不是本体发的消息」。"""
        report = _note(_card_of(card_trace.KIND_REPORT))
        plain = _note(_card_of(""))
        assert report != plain
        assert report == T("card.non_self_boundary_report")
        assert plain == T("card.non_self_boundary")
        assert "这不是本体发的消息" in plain
        assert "这不是本体发的消息" not in report
        print(f"\n[N3] report={report!r}\n     non_self={plain!r}")

    def test_kind_fact_beats_source(self):
        """N4 kind 事实优先：``kind=report`` + ``source=system`` ⇒ 仍出 report 三件套。"""
        card = _card_of(card_trace.KIND_REPORT, source=non_self_card.SOURCE_SYSTEM)
        assert card["header"]["title"]["content"] == T(
            "card.non_self_header_report", by=T("card.non_self_from_unknown"),
        )
        assert T("card.non_self_kind_report") in _kind_line(card)
        assert _note(card) == T("card.non_self_boundary_report")
        print(f"\n[N4] source=system + kind=report ⇒ 抬头={card['header']['title']['content']!r}")

    @pytest.mark.parametrize("kind", ["", "non_self", "channel", "approval", "未知值"])
    def test_undeclared_or_unregistered_kind_falls_back_verbatim(self, kind):
        """N5 未声明 / 未登记的 kind ⇒ 落 ``non_self``，三者**与改造前逐字一致**。"""
        card = _card_of(kind, title="")
        assert card["header"]["title"]["content"] == T("card.non_self_header", by=BYLINE)
        assert _kind_line(card) == T(
            "card.non_self_kind", kind=T("card.non_self_kind_avatar"),
        )
        assert _note(card) == T("card.non_self_boundary")

    def test_report_egress_end_to_end_reaches_build_card(self):
        """N7 事实贯通端到端：``_deliver_report_card`` → ``build_card`` ⇒ report 抬头。"""
        adapter = _CardAdapter()
        report_egress = _report_egress_into(adapter, _engine())
        card_id = report_egress(
            "结论正文", chat_id=CHAT, source=non_self_card.SOURCE_AVATAR,
            sender=BYLINE, title="跑了回归",
        )
        assert card_id == "om_1"
        card = adapter.sent[-1]["card_template"]
        assert card["header"]["title"]["content"] == T(
            "card.non_self_header_report", by=BYLINE,
        )
        assert T("card.non_self_kind_report") in _kind_line(card)
        assert _note(card) == T("card.non_self_boundary_report")
        assert "结论正文" in str(card)
        print(f"\n[N7] 出站门 → 卡片抬头={card['header']['title']['content']!r}")

    def test_report_card_body_keeps_markdown_table_verbatim(self):
        """N11 表格现状取证：正文里的 Markdown 表格**按原始文本**进卡片（方案 A）。"""
        table = "| 场景 | 工具行 |\n|---|---|\n| on | 3 |\n| off | 0 |"
        adapter = _CardAdapter()
        _run(_engine().deliver(
            adapter, CHAT, table, kind=KIND_FRAMEWORK_EVENT,
            source=non_self_card.SOURCE_AVATAR, sender=BYLINE,
            title="", card_kind=card_trace.KIND_REPORT,
        ))
        card = adapter.sent[-1]["card_template"]
        divs = [e["text"]["content"] for e in card["elements"] if e.get("tag") == "div"]
        assert any(div == table for div in divs), f"表格未被逐字保留：{divs}"
        print(f"\n[N11] report 卡正文（逐字）:\n{table}")


# ══════════════════════════════════════════════════════════════════════
# ③ 话题回复：本体的总结挂卡片下
# ══════════════════════════════════════════════════════════════════════


class TestTopicReply:
    def test_bound_anchor_routes_reply_into_thread(self):
        """锚点已置位 ⇒ 本体的回复走**该卡片的话题**（不污染主线）。"""
        adapter = _CardAdapter()
        card_topic.bind(CARD_ID, CHAT)
        _run(_engine().deliver(adapter, CHAT, "总结", kind=KIND_RESPONSE))
        assert adapter.sent == [], "进了话题就**不该**再往主线发一条"
        assert adapter.replies[-1]["message_id"] == CARD_ID
        assert adapter.replies[-1]["reply_in_thread"] is True
        print(f"\n[③ 话题] reply_to={adapter.replies[-1]['message_id']} "
              f"thread={adapter.replies[-1]['reply_in_thread']} 主线发送={len(adapter.sent)} 条")

    def test_no_anchor_stays_in_main_line(self):
        """没有锚点 ⇒ 逐字走主线（**接线前行为不变**）。"""
        adapter = _CardAdapter()
        _run(_engine().deliver(adapter, CHAT, "总结", kind=KIND_RESPONSE))
        assert adapter.replies == []
        assert len(adapter.sent) == 1

    def test_framework_events_also_go_into_thread_when_anchored(self):
        """分身唤醒那一轮：**过程也进话题**，不只结论。

        用户裁定 2026-09-27：飞书话题**不是**会话切割方案、只是显示模式 ——
        人类对话保持原样（见 ``test_human_turn_keeps_process_in_main_line``）；
        分身场景才是要区隔的，所以结论既然进话题，过程（框架事件 / 工具行）
        也必须跟着进去，否则过程仍与人类会话混在一起。
        """
        adapter = _CardAdapter()
        card_topic.bind(CARD_ID, CHAT)
        _run(_engine().deliver(
            adapter, CHAT, "🗂️ 已归档", kind=KIND_FRAMEWORK_EVENT, source=non_self_card.SOURCE_SELF,
        ))
        assert adapter.sent == [], "进了话题就**不该**再往主线发一条"
        assert adapter.replies[-1]["message_id"] == CARD_ID
        assert adapter.replies[-1]["reply_in_thread"] is True

    def test_human_turn_keeps_process_in_main_line(self):
        """人类对话（锚点为空）⇒ 过程与结论都留主线 —— **逐字保持现状**。"""
        adapter = _CardAdapter()
        _run(_engine().deliver(
            adapter, CHAT, "🗂️ 已归档", kind=KIND_FRAMEWORK_EVENT, source=non_self_card.SOURCE_SELF,
        ))
        assert adapter.replies == []
        assert adapter.sent[-1]["msg_type"] == "markdown"

    def test_thread_unsupported_falls_back_to_plain_reply(self):
        """平台不支持话题（230071）⇒ 退一步**普通引用回复**（仍在该卡片底下）。"""
        adapter = _CardAdapter(thread_error="Feishu reply error: code=230071 msg=…")
        card_topic.bind(CARD_ID, CHAT)
        _run(_engine().deliver(adapter, CHAT, "总结", kind=KIND_RESPONSE))
        assert [r["reply_in_thread"] for r in adapter.replies] == [True, False]
        assert adapter.replies[-1]["message_id"] == CARD_ID
        assert adapter.sent == []

    def test_other_reply_errors_are_not_silently_downgraded(self):
        """**别的**失败不降级（把真问题伪装成「已处理」才是最坏的）· no silent downgrade."""
        adapter = _CardAdapter(thread_error="Feishu reply error: code=230001 msg=invalid id")
        card_topic.bind(CARD_ID, CHAT)
        results = _run(_engine().deliver(adapter, CHAT, "总结", kind=KIND_RESPONSE))
        assert len(adapter.replies) == 1
        assert results[-1].success is False

    def test_topic_toggle_off_keeps_main_line(self, monkeypatch):
        """② 开关关掉 ⇒ 明确回到主线（可单独关，不必回退代码）。"""
        monkeypatch.setattr(non_self_card, "topic_reply_enabled", lambda agent="": False)
        adapter = _CardAdapter()
        card_topic.bind(CARD_ID, CHAT)
        _run(_engine().deliver(adapter, CHAT, "总结", kind=KIND_RESPONSE))
        assert adapter.replies == []
        assert len(adapter.sent) == 1

    def test_explicit_empty_reply_to_skips_thread(self):
        """显式 ``reply_to=""`` ⇒ 明确「不进话题」（哨兵语义）。"""
        adapter = _CardAdapter()
        card_topic.bind(CARD_ID, CHAT)
        _run(_engine().deliver(adapter, CHAT, "总结", kind=KIND_RESPONSE, reply_to=""))
        assert adapter.replies == []
        assert len(adapter.sent) == 1

    def test_register_lifecycle(self):
        """清锚点 ⇒ 下一条回复回到主线（**反向污染**也要防）· lifecycle."""
        assert card_topic.bound() is False
        card_topic.bind(CARD_ID, CHAT)
        assert card_topic.current() == CARD_ID and card_topic.chat_id() == CHAT
        card_topic.clear()
        assert card_topic.bound() is False and card_topic.current() == ""
        assert card_topic.bind("") == "", "空 id ⇒ 不置位（不假造锚点）"


# ══════════════════════════════════════════════════════════════════════
# ④ 排队：不打断人类那一轮
# ══════════════════════════════════════════════════════════════════════


class TestQueueBehindHumanTurn:
    def test_waits_until_human_turn_ends(self):
        """人类那一轮进行中 ⇒ 报表**等待**；结束后才放行（含时序证据）。"""
        from shepherd.gateway import report_card

        pending = {"n": 3}
        marks: list[str] = []

        def _pending() -> bool:
            if pending["n"] > 0:
                pending["n"] -= 1
                marks.append(f"busy@{time.time():.3f}")
                return True
            marks.append(f"idle@{time.time():.3f}")
            return False

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(report_card, "_WAIT_PENDING", _pending)
        monkeypatch.setattr(report_card, "_POLL_STEP_SECONDS", 0.01)
        try:
            waited = report_card.wait_for_turn_end()
        finally:
            monkeypatch.undo()
        assert waited > 0
        assert marks[0].startswith("busy@") and marks[-1].startswith("idle@")
        print(f"\n[④ 排队] 等待 {waited:.3f}s · 时序={marks}")

    def test_queue_toggle_off_does_not_wait(self):
        """③ 开关关掉 ⇒ 到达即处理（接线前形态）。"""
        from shepherd.gateway import report_card

        monkeypatch = pytest.MonkeyPatch()
        called = {"n": 0}

        def _pending() -> bool:
            called["n"] += 1
            return True

        monkeypatch.setattr(report_card, "_WAIT_PENDING", _pending)
        monkeypatch.setattr(non_self_card, "queue_reports_enabled", lambda agent="": False)
        try:
            waited = report_card.wait_for_turn_end()
        finally:
            monkeypatch.undo()
        assert waited == 0.0
        assert called["n"] == 0, "关掉后**不该**去看判据"

    def test_wait_is_bounded(self):
        """🔴 上限兜底：人类那一轮永远不结束 ⇒ 到点**按到达处理**（绝不丢）。"""
        from shepherd.gateway import report_card

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(report_card, "_WAIT_PENDING", lambda: True)
        monkeypatch.setattr(report_card, "_POLL_STEP_SECONDS", 0.01)
        monkeypatch.setattr(non_self_card, "queue_max_wait_seconds", lambda agent="": 1)
        try:
            waited = report_card.wait_for_turn_end()
        finally:
            monkeypatch.undo()
        assert 0 < waited < 5, f"应有界等待，实际 {waited}"

    def test_broken_judge_does_not_block(self):
        """判据自己坏掉 ⇒ 不等（宁可早一点，也不卡住不出现）。"""
        from shepherd.gateway import report_card

        def _boom() -> bool:
            raise RuntimeError("judge down")

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(report_card, "_WAIT_PENDING", _boom)
        try:
            waited = report_card.wait_for_turn_end()
        finally:
            monkeypatch.undo()
        assert waited == 0.0


# ══════════════════════════════════════════════════════════════════════
# ⑤ 报表呈现：概要 + 顺序（排队 → 卡片 → 锚点）
# ══════════════════════════════════════════════════════════════════════


class TestReportPresentation:
    @staticmethod
    def _record() -> dict:
        return {
            "id": 42,
            "owner": "host",
            "by": BYLINE,
            "did": "跑了一遍回归\n（细节略）",
            "summary": "① 做了什么：跑了一遍回归\n② 结果：全绿",
            "story_id": "story-demo",
        }

    def test_present_order_wait_then_card_then_anchor(self):
        """顺序不可换：③ 排队 ⇒ ① 卡片 ⇒ ② 锚点。"""
        from shepherd.gateway import report_card

        order: list[str] = []
        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(report_card, "wait_for_turn_end",
                            lambda agent="": (order.append("wait"), 0.1)[1])
        sent: list[dict] = []

        def _deliver(text, *, chat_id, source, sender="", title=""):
            order.append("card")
            sent.append({"text": text, "chat_id": chat_id, "source": source,
                         "sender": sender, "title": title})
            return CARD_ID

        monkeypatch.setattr(report_card, "_DELIVER", _deliver)
        try:
            card_id = report_card.present_report(self._record(), chat_id=CHAT)
        finally:
            monkeypatch.undo()
        assert order == ["wait", "card"]
        assert card_id == CARD_ID
        assert card_topic.current() == CARD_ID, "卡片发出 ⇒ 锚点必须置位"
        assert sent[0]["source"] == non_self_card.SOURCE_AVATAR
        assert sent[0]["sender"] == BYLINE
        print(f"\n[⑤ 呈现] 顺序={order} card={card_id} 锚点={card_topic.current()}")
        print(f"[⑤ 摘要] 标题={sent[0]['title']!r}")
        print(f"[⑤ 摘要] 正文={sent[0]['text']!r}")

    def test_body_is_the_summary_not_the_whole_thing(self):
        """⑤ 精简：正文 = 结论概要（**不是**接续注入的那一大段四类处置全文）。"""
        from shepherd.gateway import report_card

        rec = self._record()
        body = report_card.report_body(rec)
        assert body == rec["summary"]
        assert "四类处置" not in body and "框架注入" not in body
        assert report_card.report_title(rec) == "跑了一遍回归"

    def test_no_sinks_is_a_discoverable_absence(self):
        """出口未接线 ⇒ 不呈现（**但不静默**：打印 + 返回空，接续照旧）。"""
        from shepherd.gateway import report_card

        assert report_card.sinks_wired() is False
        assert report_card.present_report(self._record(), chat_id=CHAT) == ""

    def test_empty_body_still_presents(self, capsys):
        """正文拼不出来 ⇒ 仍发卡片（只有来源与边界）—— 呈现不因缺正文消失。"""
        from shepherd.gateway import report_card

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(report_card, "_DELIVER",
                            lambda text, **kw: CARD_ID)
        try:
            assert report_card.present_report({"id": 7, "by": BYLINE}, chat_id=CHAT) == CARD_ID
        finally:
            monkeypatch.undo()

    def test_card_toggle_off_presents_nothing(self, monkeypatch):
        """① 开关关掉 ⇒ 一条也不多发（回到接线前）。"""
        from shepherd.gateway import report_card

        monkeypatch.setattr(non_self_card, "enabled", lambda agent="": False)
        monkeypatch.setattr(report_card, "_DELIVER", lambda text, **kw: CARD_ID)
        assert report_card.present_report(self._record(), chat_id=CHAT) == ""


# ══════════════════════════════════════════════════════════════════════
# ⑥ 不回归：回落链
# ══════════════════════════════════════════════════════════════════════


class TestFallbacksNoRegression:
    def test_adapter_without_card_support_falls_back(self):
        """适配器不支持卡片 ⇒ 回落 ``kind`` 形态（**消息不丢**）。"""
        adapter = _LegacyAdapter()
        _run(_engine().deliver(
            adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT, source=non_self_card.SOURCE_AVATAR,
        ))
        assert adapter.sent[-1]["msg_type"] == "markdown"

    def test_no_translator_falls_back(self):
        """拿不到渲染文案（未接线）⇒ 不卡片化（回落接线前形态）。"""
        adapter = _CardAdapter()
        _run(DeliveryEngine().deliver(
            adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT, source=non_self_card.SOURCE_AVATAR,
        ))
        assert adapter.sent[-1]["msg_type"] == "markdown"
        assert adapter.sent[-1]["card_template"] is None

    def test_card_toggle_off_falls_back(self, monkeypatch):
        """① 开关关掉 ⇒ 非本体消息也回到普通形态（接线前逐字一致）。"""
        monkeypatch.setattr(non_self_card, "enabled", lambda agent="": False)
        adapter = _CardAdapter()
        _run(_engine().deliver(
            adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT, source=non_self_card.SOURCE_AVATAR,
        ))
        assert adapter.sent[-1]["msg_type"] == "markdown"
        assert adapter.sent[-1]["card_template"] is None

    def test_explicit_msg_type_skips_carding(self):
        """显式 ``msg_type``（审批卡等非三类形态）⇒ 投递层**不覆盖**它。"""
        adapter = _CardAdapter()
        _run(_engine().deliver(
            adapter, CHAT, "{}", msg_type="interactive",
            kind=KIND_FRAMEWORK_EVENT, source=non_self_card.SOURCE_AVATAR,
        ))
        assert adapter.sent[-1]["msg_type"] == "interactive"

    def test_self_message_text_verbatim(self):
        """🔴 本体消息**逐字不变**（正文一字不差，只有既有身份前缀行为）。"""
        adapter = _CardAdapter()
        _run(_engine().deliver(
            adapter, CHAT, "- 一行\n- 两行", kind=KIND_RESPONSE, source=non_self_card.SOURCE_SELF,
        ))
        assert adapter.sent[-1]["content"] == "- 一行\n- 两行"

    def test_byline_prefix_unchanged(self):
        """既有署名前缀行为**逐字保持**（卡片化不改它）。"""
        adapter = _CardAdapter()
        _run(_engine().deliver(adapter, CHAT, "正文", kind=KIND_RESPONSE, sender=BYLINE))
        assert adapter.sent[-1]["content"].splitlines()[0] == BYLINE

    def test_new_self_message_is_not_reply_in_thread(self):
        """本体自己发的新消息**不是**话题回复（reply_to 空 ⇒ 走主线）。"""
        adapter = _CardAdapter()
        _run(_engine().deliver(adapter, CHAT, "新话题", kind=KIND_RESPONSE, reply_to=""))
        assert adapter.replies == []


# ══════════════════════════════════════════════════════════════════════
# 配置：默认值在单一真源 · Flags declared in DEFAULT_CONFIG
# ══════════════════════════════════════════════════════════════════════


class TestConfigSingleSource:
    def test_flags_declared_in_default_config(self):
        from shepherd.config_loader import DEFAULT_CONFIG, load_feature_flag

        block = DEFAULT_CONFIG["gateway"]["non_self_card"]
        assert block["enabled"] is True
        assert block["topic_reply"] is True
        assert block["queue_reports"] is True
        assert isinstance(block["queue_max_wait_seconds"], int)
        for path in (
            non_self_card.CONFIG_FLAG,
            non_self_card.CONFIG_TOPIC_REPLY,
            non_self_card.CONFIG_QUEUE_REPORTS,
        ):
            assert load_feature_flag(path) is True, path
        assert non_self_card.queue_max_wait_seconds() > 0

    def test_locale_card_copy_complete_and_single_language(self):
        """卡片文案齐全（中英并轨由 ``locales check`` 守，这里守「不返回 key」）。"""
        for key in (
            "card.non_self_header",
            "card.non_self_from",
            "card.non_self_from_unknown",
            "card.non_self_kind",
            "card.non_self_kind_avatar",
            "card.non_self_kind_system",
            "card.non_self_kind_agent",
            "card.non_self_title",
            "card.non_self_boundary",
            "card.non_self_header_report",
            "card.non_self_kind_report",
            "card.non_self_boundary_report",
        ):
            assert T(key) != key, f"缺文案：{key}"

    def test_body_verbatim_in_card(self):
        """卡片正文 = 原始正文**逐字**（改形态不改内容）。"""
        adapter = _CardAdapter()
        _run(_engine().deliver(
            adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT, source=non_self_card.SOURCE_SYSTEM,
        ))
        card = adapter.sent[-1]["card_template"]
        divs = [e["text"]["content"] for e in card["elements"] if e.get("tag") == "div"]
        assert BODY in divs, f"卡片正文不是逐字：{divs}"
