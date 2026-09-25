"""卡片发送统一留痕（用户裁定 · 「但凡卡片发送也留痕，待排查」）。

六条验收（每条都有**实跑证据**，不是「看起来对」）:

  ① 任何卡片发出 ⇒ 有一行留痕（非本体消息卡片 + 汇报卡片 + 通道卡片 + 审批卡）
  ② 留痕含「卡片类型 + 卡片 id + 目标 + 来源署名 + 正文指纹 + 结果」
  ③ **失败也留痕**（含原因）—— 构造不出卡片 / 适配器不支持 / 发送失败
  ④ 可 grep 统计：前缀固定 ``[card]``，字段顺序固定（一条命令能数出张数与重复）
  ⑤ 不刷屏：同一次发送**只一行**（重试只在最终结果上留一行）
  ⑥ 不回归：形态 / 话题行为 / 投递路径逐字不变；本体消息**零留痕**

🔴 红线（本测试守护）:
  - 日志里**不落**真实会话 id（遮蔽成 ``oc_***#<短哈希>``）与正文全文
  - 留痕是**旁路**：留痕挂掉不得影响投递（消息照发、异常照旧）
"""

from __future__ import annotations

import ast
import asyncio
import re
from pathlib import Path

import pytest

from shepherd.gateway import card_topic
from shepherd.gateway import card_trace
from shepherd.gateway import non_self_card
from shepherd.gateway.adapter_base import SendResult
from shepherd.gateway.delivery import (
    KIND_FRAMEWORK_EVENT,
    KIND_RESPONSE,
    DeliveryEngine,
)
from shepherd.locales import LocaleManager

T = LocaleManager("zh").t

REPO = Path(__file__).resolve().parents[1]
#: ``run_feishu`` 模块级有重依赖（LLM / 监听器 / WS）——**不 import**，
#: 按本仓既有测试模式从源码里抽函数本体（见 ``tests/test_summary_mode.py``）。
RUN_FEISHU = REPO / "src/shepherd/gateway/run_feishu.py"

#: 中性测试署名（**不写任何真实实例名**）
BYLINE = "Host·3号"
#: 会话 id 用**合成**字符串（不是真实 id；同时验证「真实 id 不许进日志」的反面）
CHAT = "oc_TESTCHATPLACEHOLDER0000"
BODY = "① 做了什么：跑了一遍回归\n② 结果：全绿"

TRACE_RE = re.compile(r"^\[card\] ")


# ══════════════════════════════════════════════════════════════════════
# 假适配器（平台边界观察点）· Fake adapters
# ══════════════════════════════════════════════════════════════════════


class _CardAdapter:
    """支持卡片 + 话题回复的假适配器（= 网关接线后的形态）。"""

    def __init__(self, *, fail_times: int = 0, error: str = "") -> None:
        self.sent: list[dict] = []
        #: 前 N 次调用**抛异常**（模拟网络抖动 —— 触发投递层重试）
        self.fail_times = fail_times
        self.error = error or "boom"
        self.calls = 0

    async def send_message(self, target, content, msg_type="text", card_template=None):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise RuntimeError(self.error)
        self.sent.append({
            "target": target,
            "content": content,
            "msg_type": msg_type,
            "card_template": card_template,
        })
        return SendResult(success=True, message_id=f"om_card_{len(self.sent)}")

    async def reply_message(
        self, message_id, content, msg_type="text", *,
        card_template=None, reply_in_thread=True,
    ):
        self.sent.append({
            "message_id": message_id,
            "content": content,
            "msg_type": msg_type,
            "card_template": card_template,
            "reply_in_thread": reply_in_thread,
        })
        return SendResult(success=True, message_id=f"om_rep_{len(self.sent)}")


class _LegacyAdapter:
    """**不支持**卡片的假适配器（只有老三参 ``send_message``）⇒ 回落。"""

    def __init__(self, *, ok: bool = True) -> None:
        self.sent: list[dict] = []
        self.ok = ok

    async def send_message(self, target, content, msg_type="text"):
        self.sent.append({"target": target, "content": content, "msg_type": msg_type})
        if not self.ok:
            return SendResult(success=False, error="Feishu IM error: code=99991672")
        return SendResult(success=True, message_id=f"om_{len(self.sent)}")


class _RejectingCardAdapter:
    """支持卡片但**平台拒绝**（应用层错误 ⇒ 投递层不重试）。"""

    async def send_message(self, target, content, msg_type="text", card_template=None):
        return SendResult(success=False, error="Feishu IM error: code=230002 msg=denied")


def _engine(**kw) -> DeliveryEngine:
    kw.setdefault("translator", T)
    kw.setdefault("agent", "demo-profile")
    return DeliveryEngine(**kw)


def _run(coro):
    return asyncio.run(coro)


def _lines(captured: str) -> list[str]:
    """从捕获的 stdout 里取**留痕行**（其它输出不算）。"""
    return [ln for ln in captured.splitlines() if TRACE_RE.match(ln)]


@pytest.fixture(autouse=True)
def _clean_anchor():
    card_topic.clear()
    yield
    card_topic.clear()


# ══════════════════════════════════════════════════════════════════════
# ④ 留痕的字段与红线（纯函数层）
# ══════════════════════════════════════════════════════════════════════


class TestTraceFields:
    def test_ok_line_has_all_fields_in_fixed_order(self, capsys):
        line = card_trace.note(
            kind=card_trace.KIND_NON_SELF,
            target=CHAT,
            card_id="om_x100b",
            topic=True,
            source=non_self_card.SOURCE_AVATAR,
            byline=BYLINE,
            body=BODY,
            result=card_trace.RESULT_OK,
            form="card",
            agent="demo-profile",
        )
        assert TRACE_RE.match(line)
        # 字段顺序固定 ⇒ 一条命令可比对（张数 / 重复 / 目标）
        order = ["[card] non_self", "已发出", "card=om_x100b", "→ chat=",
                 "topic=yes", "src=avatar", f"byline={BYLINE}",
                 f"digest={len(BODY)}@", "result=ok", "form=card",
                 "(agent=demo-profile)"]
        pos = -1
        for chunk in order:
            found = line.find(chunk)
            assert found > pos, f"字段顺序不对：{chunk} in {line}"
            pos = found
        assert capsys.readouterr().out.strip() == line

    def test_raw_chat_id_never_in_log(self, capsys):
        """🔴 红线：真实会话 id **不许**落进日志（遮蔽成 ``oc_***#…``）。"""
        line = card_trace.note(
            kind=card_trace.KIND_NON_SELF, target=CHAT, body=BODY,
        )
        assert CHAT not in line
        assert f"chat=oc_***#{card_trace.short_hash(CHAT)}" in line
        assert "chat=" in line

    def test_body_text_never_in_log(self, capsys):
        """🔴 正文**全文**不落日志（只落 长度@指纹 ⇒ 仍可判「是否重复」）。"""
        line = card_trace.note(
            kind=card_trace.KIND_NON_SELF, target=CHAT, body=BODY,
        )
        assert "做了什么" not in line
        assert card_trace.body_digest(BODY) in line
        # 指纹稳定 + 同内容可判重：同正文 ⇒ 同指纹；改一个字 ⇒ 变
        assert card_trace.body_digest(BODY) == card_trace.body_digest(BODY)
        assert card_trace.body_digest(BODY + "x") != card_trace.body_digest(BODY)
        assert card_trace.body_digest("").startswith("0@")

    def test_reason_is_sanitized(self, capsys):
        """失败原因：单行 + 会话 id 遮蔽 + 截断（不许把 id 泄进日志）。"""
        line = card_trace.note(
            kind=card_trace.KIND_NON_SELF, target=CHAT,
            result=card_trace.RESULT_FAIL,
            reason=f"send to {CHAT} failed:\n  code=230002 " + "x" * 400,
        )
        assert CHAT not in line
        assert "\n" not in line
        assert len(line) < 400
        assert card_trace.mask_id(CHAT) in line

    def test_fallback_line_keeps_reason_and_not_sent_verb(self, capsys):
        line = card_trace.note(
            kind=card_trace.KIND_NON_SELF, target=CHAT, body=BODY,
            result=card_trace.RESULT_FALLBACK, reason="adapter_no_card",
            form="markdown",
        )
        assert "未发出" in line
        assert "card=-" in line
        assert "result=fallback" in line
        assert "reason=adapter_no_card" in line
        assert "form=markdown" in line

    def test_message_id_of_accepts_both_shapes(self):
        assert card_trace.message_id_of({"data": {"message_id": "om_a"}}) == "om_a"
        assert card_trace.message_id_of({"message_id": "om_b"}) == "om_b"
        assert card_trace.message_id_of(SendResult(success=True, message_id="om_c")) == "om_c"
        assert card_trace.message_id_of(None) == ""
        assert card_trace.message_id_of({}) == ""

    def test_note_never_raises_on_broken_input(self):
        """旁路：再怎么畸形的输入，留痕也不许把投递拖下水。"""
        assert card_trace.note(kind=None, target=None, body=None, reason=None)  # type: ignore[arg-type]
        assert card_trace.note(kind="x", target=12345, body=b"bytes")  # type: ignore[arg-type]


# ══════════════════════════════════════════════════════════════════════
# ① 非本体消息卡片 ⇒ 一行留痕（投递层唯一出口）
# ══════════════════════════════════════════════════════════════════════


class TestNonSelfCardTraced:
    def test_avatar_card_one_line(self, capsys):
        adapter = _CardAdapter()
        results = _run(_engine().deliver(
            adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
            source=non_self_card.SOURCE_AVATAR, sender=BYLINE, title="跑了回归",
        ))
        # 形态不回归：仍走卡片
        assert adapter.sent[-1]["msg_type"] == "card"
        assert adapter.sent[-1]["card_template"] is not None
        lines = _lines(capsys.readouterr().out)
        assert len(lines) == 1
        line = lines[0]
        assert "non_self" in line
        assert f"card={results[0].message_id}" in line
        assert f"chat=oc_***#{card_trace.short_hash(CHAT)}" in line
        assert f"byline={BYLINE}" in line
        assert "src=avatar" in line
        assert card_trace.body_digest(adapter.sent[-1]["content"]) in line
        assert "result=ok" in line
        assert "(agent=demo-profile)" in line
        print(f"\n[非本体卡片] {line}")

    def test_each_non_self_source_is_traced(self, capsys):
        for source in non_self_card.NON_SELF_SOURCES:
            adapter = _CardAdapter()
            _run(_engine().deliver(
                adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT, source=source,
            ))
            line = _lines(capsys.readouterr().out)[0]
            assert f"src={source}" in line

    def test_self_message_leaves_no_trace(self, capsys):
        """🔴 本体消息 ⇒ **零留痕**（它不是卡片；日志形态 = 接线前）。"""
        adapter = _CardAdapter()
        _run(_engine().deliver(
            adapter, CHAT, "**普通回复**", kind=KIND_RESPONSE,
            source=non_self_card.SOURCE_SELF,
        ))
        assert adapter.sent[-1]["card_template"] is None
        assert _lines(capsys.readouterr().out) == []

    def test_topic_reply_card_marks_topic_yes(self, capsys):
        """带话题锚点出站的卡片 ⇒ ``topic=yes``（与投递路径同一判据）。"""
        adapter = _CardAdapter()
        card_topic.bind("om_anchor_1", CHAT)
        _run(_engine().deliver(
            adapter, CHAT, BODY, kind=KIND_RESPONSE, sender=BYLINE,
        ))
        out = capsys.readouterr().out
        assert "topic=yes" in out

    def test_segments_produce_one_line_each(self, capsys):
        """分段出站 = 多张卡片 ⇒ **每张一行**（各有自己的 card id）。"""
        engine = _engine()
        engine.max_len = 60
        adapter = _CardAdapter()
        results = _run(engine.deliver(
            adapter, CHAT, "第一段内容\n\n" + "长正文" * 60, kind=KIND_FRAMEWORK_EVENT,
            source=non_self_card.SOURCE_SYSTEM,
        ))
        lines = _lines(capsys.readouterr().out)
        assert len(results) > 1
        assert len(lines) == len(results)
        assert len({ln.split("card=")[1].split(" ")[0] for ln in lines}) == len(results)


# ══════════════════════════════════════════════════════════════════════
# ③ 失败 / 回落也留痕（含原因）
# ══════════════════════════════════════════════════════════════════════


class TestFailureAlsoTraced:
    def test_platform_reject_leaves_fail_line(self, capsys):
        """平台拒绝（应用层错误）⇒ ``result=fail`` + 原因（绝不静默）。"""
        _run(_engine().deliver(
            _RejectingCardAdapter(), CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
            source=non_self_card.SOURCE_AVATAR, sender=BYLINE,
        ))
        lines = _lines(capsys.readouterr().out)
        assert len(lines) == 1
        assert "result=fail" in lines[0]
        assert "reason=" in lines[0]
        assert "230002" in lines[0]
        print(f"\n[发出失败] {lines[0]}")

    def test_adapter_without_card_support_leaves_fallback_line(self, capsys):
        """适配器不支持卡片 ⇒ ``result=fallback reason=adapter_no_card``。"""
        adapter = _LegacyAdapter()
        _run(_engine().deliver(
            adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
            source=non_self_card.SOURCE_AVATAR, sender=BYLINE,
        ))
        assert adapter.sent, "回落路径必须照旧把消息发出去（消息不丢）"
        lines = _lines(capsys.readouterr().out)
        assert len(lines) == 1
        assert "result=fallback" in lines[0]
        assert "reason=adapter_no_card" in lines[0]
        assert "card=-" in lines[0]
        assert "form=markdown" in lines[0]

    def test_no_template_leaves_fallback_line(self, capsys):
        """构造不出卡片（无渲染函数）⇒ 也留痕（原因 ``no_template``）。"""
        engine = DeliveryEngine()  # 未接 translator ⇒ build_card 返回 None
        adapter = _CardAdapter()
        _run(engine.deliver(
            adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
            source=non_self_card.SOURCE_AVATAR, sender=BYLINE,
        ))
        assert adapter.sent[-1]["card_template"] is None
        lines = _lines(capsys.readouterr().out)
        assert len(lines) == 1
        assert "result=fallback" in lines[0]
        assert "reason=no_template" in lines[0]

    def test_fallback_form_failure_also_traced(self, capsys):
        """连回落形态都发失败（消息真丢了）⇒ 追加一条 ``result=fail``。"""
        _run(_engine().deliver(
            _LegacyAdapter(ok=False), CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
            source=non_self_card.SOURCE_AVATAR, sender=BYLINE,
        ))
        lines = _lines(capsys.readouterr().out)
        assert len(lines) == 2
        assert "result=fallback" in lines[0]
        assert "result=fail" in lines[1]
        assert "99991672" in lines[1]


# ══════════════════════════════════════════════════════════════════════
# ⑤ 不刷屏（重试只在最终结果上留一行）
# ══════════════════════════════════════════════════════════════════════


class TestNoSpam:
    def test_retry_then_success_is_one_line(self, capsys):
        adapter = _CardAdapter(fail_times=1)  # 第一次抛异常 ⇒ 投递层重试一次
        _run(_engine(max_retries=3).deliver(
            adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
            source=non_self_card.SOURCE_AVATAR, sender=BYLINE,
        ))
        assert adapter.calls == 2
        lines = _lines(capsys.readouterr().out)
        assert len(lines) == 1
        assert "result=ok" in lines[0]

    def test_retry_exhausted_is_one_fail_line(self, capsys):
        adapter = _CardAdapter(fail_times=99, error="network down")
        _run(_engine(max_retries=2).deliver(
            adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
            source=non_self_card.SOURCE_AVATAR, sender=BYLINE,
        ))
        assert adapter.calls == 2
        lines = _lines(capsys.readouterr().out)
        assert len(lines) == 1
        assert "result=fail" in lines[0]
        assert "network down" in lines[0]

    def test_one_command_can_count_cards(self, capsys):
        """④ 可 grep 统计：``grep '\\[card\\]' | wc -l`` = 卡片张数；重复内容指纹相同。"""
        adapter = _CardAdapter()
        engine = _engine()
        for _ in range(3):
            _run(engine.deliver(
                adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
                source=non_self_card.SOURCE_AVATAR, sender=BYLINE,
            ))
        _run(engine.deliver(
            adapter, CHAT, BODY + "（另一条）", kind=KIND_FRAMEWORK_EVENT,
            source=non_self_card.SOURCE_AVATAR, sender=BYLINE,
        ))
        lines = _lines(capsys.readouterr().out)
        assert len(lines) == 4
        digests = [ln.split("digest=")[1].split(" ")[0] for ln in lines]
        # 同一条内容发了 3 次 ⇒ 指纹相同 ⇒ 一条命令即可看出「重复了 3 张」
        assert digests.count(digests[0]) == 3
        assert len(set(digests)) == 2


# ══════════════════════════════════════════════════════════════════════
# ① 汇报卡片（``_deliver_report_card`` = 生产出站门）⇒ 类型 ``report``
# ══════════════════════════════════════════════════════════════════════


def _report_egress_namespace(recorder: dict):
    """从 ``run_feishu.py`` 抽 ``_deliver_report_card`` 本体（不 import 重模块）。"""
    tree = ast.parse(RUN_FEISHU.read_text(encoding="utf-8"))
    node = next(
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "_deliver_report_card"
    )
    module = ast.Module(body=[node], type_ignores=[])
    ns: dict = {
        "_run_async": lambda _awaitable: [
            SendResult(success=True, message_id="om_report_1")
        ],
        "_deliver_out_async": lambda *a, **kw: recorder.update(call=(a, kw)),
        "KIND_FRAMEWORK_EVENT": KIND_FRAMEWORK_EVENT,
        "card_trace": card_trace,
        "Any": object,
    }
    exec(compile(module, str(RUN_FEISHU), "exec"), ns)  # noqa: S102 - 本仓既有测试手法
    return ns["_deliver_report_card"]


class TestReportCardTraced:
    def test_report_egress_declares_report_kind(self):
        """🔴 生产出站门**真的**把类型事实 ``report`` 交给投递层（不是文档里说说）。"""
        recorder: dict = {}
        func = _report_egress_namespace(recorder)
        card_id = func("结论正文", chat_id=CHAT, source="avatar", sender=BYLINE, title="跑了回归")
        assert card_id == "om_report_1"
        args, kwargs = recorder["call"]
        assert args == (CHAT, "结论正文")
        assert kwargs["card_kind"] == card_trace.KIND_REPORT == "report"
        assert kwargs["source"] == "avatar"
        assert kwargs["sender"] == BYLINE
        assert kwargs["title"] == "跑了回归"
        print(f"\n[汇报卡片出站门] card_kind={kwargs['card_kind']}")

    def test_report_card_line_is_labelled_report(self, capsys):
        """投递层收到 ``card_kind='report'`` ⇒ 留痕首字段就是 ``report``。"""
        adapter = _CardAdapter()
        _run(_engine().deliver(
            adapter, CHAT, "结论正文", kind=KIND_FRAMEWORK_EVENT,
            source=non_self_card.SOURCE_AVATAR, sender=BYLINE, title="跑了回归",
            card_kind=card_trace.KIND_REPORT,
        ))
        line = _lines(capsys.readouterr().out)[0]
        assert line.startswith("[card] report ")
        assert "result=ok" in line
        print(f"\n[汇报卡片] {line}")

    def test_unknown_kind_still_traced(self, capsys):
        """没声明类型 ⇒ 默认 ``non_self``（**绝不因为没名字就不留痕**）。"""
        adapter = _CardAdapter()
        _run(_engine().deliver(
            adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
            source=non_self_card.SOURCE_AVATAR, sender=BYLINE,
        ))
        assert _lines(capsys.readouterr().out)[0].startswith("[card] non_self ")


# ══════════════════════════════════════════════════════════════════════
# ① 通道交付（cron / Story 终态卡）+ 审批卡 ⇒ 同样一行
# ══════════════════════════════════════════════════════════════════════


class _FakeTransport:
    platform = "feishu"

    def __init__(self, *, rich_ok: bool = True, text_ok: bool = True, supports_rich=True):
        self.supports_rich = supports_rich
        self.rich_ok = rich_ok
        self.text_ok = text_ok
        self.rich_sent: list[dict] = []
        self.text_sent: list[str] = []

    async def send_rich(self, ident, card):
        if not self.rich_ok:
            raise RuntimeError(f"card api denied for {ident}")
        self.rich_sent.append(card)
        return {"code": 0, "data": {"message_id": "om_channel_1"}}

    async def send_text(self, ident, text):
        if not self.text_ok:
            raise RuntimeError("text api down")
        self.text_sent.append(text)
        return {"code": 0, "data": {"message_id": "om_text_1"}}


class TestChannelCardTraced:
    def test_rich_card_one_line(self, capsys):
        from shepherd.gateway.delivery_channels import ChannelDelivery

        transport = _FakeTransport()
        hub = ChannelDelivery(transport_factory=lambda _t: transport)
        result = _run(hub.deliver("feishu:" + CHAT, title="任务完成", markdown="正文"))
        assert result.ok and result.form == "card"
        lines = _lines(capsys.readouterr().out)
        assert len(lines) == 1
        assert lines[0].startswith("[card] channel ")
        assert "card=om_channel_1" in lines[0]
        assert "result=ok" in lines[0]
        assert CHAT not in lines[0]
        print(f"\n[通道卡片] {lines[0]}")

    def test_rich_failure_falls_back_and_is_traced(self, capsys):
        from shepherd.gateway.delivery_channels import ChannelDelivery

        transport = _FakeTransport(rich_ok=False)
        hub = ChannelDelivery(transport_factory=lambda _t: transport)
        result = _run(hub.deliver("feishu:" + CHAT, title="任务完成", markdown="正文"))
        assert result.ok and result.form == "markdown" and transport.text_sent
        lines = _lines(capsys.readouterr().out)
        assert len(lines) == 1
        assert "result=fallback" in lines[0]
        assert "reason=" in lines[0]
        assert "[card] channel " in lines[0]

    def test_rich_and_text_both_failing_is_fail_line(self, capsys):
        from shepherd.gateway.delivery_channels import ChannelDelivery

        transport = _FakeTransport(rich_ok=False, text_ok=False)
        hub = ChannelDelivery(transport_factory=lambda _t: transport)
        result = _run(hub.deliver("feishu:" + CHAT, title="任务完成", markdown="正文"))
        assert not result.ok
        lines = _lines(capsys.readouterr().out)
        assert len(lines) == 2
        assert "result=fallback" in lines[0]
        assert "result=fail" in lines[1]

    def test_platform_without_rich_form_is_not_traced(self, capsys):
        """平台本就没有富形态（牧笛文本）⇒ **不算卡片** ⇒ 不留痕（不刷屏）。"""
        from shepherd.gateway.delivery_channels import ChannelDelivery

        transport = _FakeTransport(supports_rich=False)
        hub = ChannelDelivery(transport_factory=lambda _t: transport)
        result = _run(hub.deliver("feishu:" + CHAT, title="任务完成", markdown="正文"))
        assert result.ok and result.form == "markdown"
        assert _lines(capsys.readouterr().out) == []
        assert "platform has no rich form" in result.degrade_reason


class TestApprovalCardTraced:
    def _adapter(self, *, ok: bool = True, raise_exc: bool = False):
        from shepherd.approval.adapters import FeishuApprovalAdapter

        calls: list[dict] = []

        async def send_rich_fn(chat_id, form):
            # 通道协议 · 富形态：审批层给的是**意图**（平台决定渲染成什么），
            # 不是卡片 JSON —— 形态知识只在飞书侧（Flute-7）
            calls.append({"chat_id": chat_id, "form": form})
            if raise_exc:
                raise RuntimeError(f"denied for {chat_id}")
            if not ok:
                return None
            return SendResult(success=True, message_id="om_approval_1")

        return FeishuApprovalAdapter(send_rich_fn), calls

    def _req(self):
        from shepherd.approval.engine import ApprovalRequest

        return ApprovalRequest(id="apv-test1", action="story.delete", target="story-x",
                               risk_level="P1", status="pending", chat_id="", context="")

    def test_approval_card_one_line(self, capsys):
        adapter, calls = self._adapter()
        assert _run(adapter.send_approval_request(CHAT, self._req())) is True
        from shepherd.message_form import RichForm

        assert calls and isinstance(calls[0]["form"], RichForm)
        assert calls[0]["form"].kind == "approval"
        assert [a.action for a in calls[0]["form"].actions] == ["approve", "reject"]
        lines = _lines(capsys.readouterr().out)
        assert len(lines) == 1
        assert lines[0].startswith("[card] approval ")
        assert "card=om_approval_1" in lines[0]
        assert CHAT not in lines[0]
        assert "src=system" in lines[0]
        print(f"\n[审批卡] {lines[0]}")

    def test_approval_failure_traced_and_exception_still_raised(self, capsys):
        adapter, _calls = self._adapter(raise_exc=True)
        with pytest.raises(RuntimeError):
            _run(adapter.send_approval_request(CHAT, self._req()))
        lines = _lines(capsys.readouterr().out)
        assert len(lines) == 1
        assert "result=fail" in lines[0]
        assert "reason=" in lines[0]


# ══════════════════════════════════════════════════════════════════════
# ⑥ 不回归：留痕是**旁路**（挂了也不影响投递）+ 形态逐字不变
# ══════════════════════════════════════════════════════════════════════


class TestNoRegression:
    def test_trace_crash_does_not_break_delivery(self, capsys, monkeypatch):
        """留痕实现整个坏掉 ⇒ 消息**照发**（形态 / 返回值不受影响）。"""
        def _boom(**_kw):
            raise RuntimeError("trace broken")

        monkeypatch.setattr(card_trace, "note", _boom)
        adapter = _CardAdapter()
        results = _run(_engine().deliver(
            adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
            source=non_self_card.SOURCE_AVATAR, sender=BYLINE,
        ))
        assert adapter.sent[-1]["msg_type"] == "card"
        assert results[0].success
        assert _lines(capsys.readouterr().out) == []

    def test_body_and_form_unchanged_by_trace(self, capsys):
        """形态与正文**逐字**不变：留痕不改投递出去的任何一个字节。"""
        adapter = _CardAdapter()
        _run(_engine().deliver(
            adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
            source=non_self_card.SOURCE_AVATAR, sender=BYLINE, title="跑了回归",
        ))
        captured = capsys.readouterr().out
        sent = adapter.sent[-1]
        assert sent["msg_type"] == "card"
        assert sent["content"].endswith(BODY)  # 署名前缀 + 正文（正文逐字）
        # 留痕里**不出现**卡片正文（正文只在投递路径里流动）
        assert BODY.splitlines()[0] not in captured
