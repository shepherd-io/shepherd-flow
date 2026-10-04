#!/usr/bin/env python3
"""P2.6 验收取证 · 非本体消息卡片化（设计 §L2.9）.

跑法（在 shepherd-flow 仓库根）::

    PYTHONPATH=src python3 scripts/verify-non-self-card-p26.py

零副作用：全程临时 SHEPHERD_HOME / flow.db / audit.db（**不碰**生产实例，
**不启动 / 不重启**任何服务，**不发**任何真实消息）。出站适配器换成**捕获替身**，
但它打印的是**飞书真正会收到的 payload** —— 形态转换走的是真函数
（``feishu_adapter._content_payload``，发消息与回复消息共用同一个）。

打印 7 段 —— 第 ①–⑥ 段与卡上 6 条验收标准逐条对应，第 ①b 段是
「卡片类型事实（kind）三分流对照」补充取证；每段都打**原文**（真实 payload /
时序 / 卡片正文）。任一项不成立 ⇒ 退出码 1。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

TMP = Path(tempfile.mkdtemp(prefix="p26-non-self-card-"))
os.environ["SHEPHERD_HOME"] = str(TMP / "shepherd-home")
os.environ["SHEPHERD_AUDIT_DB_PATH"] = str(TMP / "audit.db")
os.environ["SHEPHERD_FLOW_DB_PATH"] = str(TMP / "flow.db")
os.environ["SHEPHERD_WORKSPACE"] = str(TMP / "workspace")
(TMP / "shepherd-home" / "profiles").mkdir(parents=True, exist_ok=True)
(TMP / "workspace").mkdir(parents=True, exist_ok=True)

from shepherd.gateway import card_topic  # noqa: E402
from shepherd.gateway import card_trace  # noqa: E402
from shepherd.gateway import non_self_card as NCS  # noqa: E402
from shepherd.gateway import report_card  # noqa: E402
from shepherd.gateway.adapter_base import SendResult  # noqa: E402
from shepherd.gateway.delivery import (  # noqa: E402
    KIND_FRAMEWORK_EVENT,
    KIND_RESPONSE,
    DeliveryEngine,
)
from shepherd.gateway.feishu_adapter import _content_payload  # noqa: E402
from shepherd.locales import LocaleManager  # noqa: E402

T = LocaleManager("zh").t
HOST = "muyangren"           # 框架默认 profile id（公开设定，非内部实例名）
BYLINE = "Host·3号"          # 中性署名（红线纪律：不写真实实例名）
CHAT = "oc_demo"             # 占位 id（形如 oc_xxx 的示例值不算红线）
CARD_ID = "om_card_demo"
BODY = "① 做了什么：把 B 模块的回归跑了一遍\n② 结果：全绿，无残留\n③ 待办：无"

_OK: list[bool] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    _OK.append(bool(ok))
    print(f"  {'✅' if ok else '❌'} {label}" + (f" — {detail}" if detail else ""))


def rule(title: str) -> None:
    print(f"\n{'═' * 72}\n{title}\n{'═' * 72}")


def show(title: str, payload: object) -> None:
    print(f"\n── {title} ──")
    if isinstance(payload, str):
        print(payload)
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))


def run(coro):
    return asyncio.run(coro)


class _FeishuShapeAdapter:
    """捕获替身：把出站**翻译成飞书真正收到的 payload**（用真函数）。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def send_message(self, target, content, msg_type="text", card_template=None):
        payload, api_type = _content_payload(content, msg_type, card_template)
        self.calls.append({
            "api": "POST /im/v1/messages",
            "target": target,
            "msg_type": api_type,
            "requested_form": msg_type,
            "content": payload,
        })
        return SendResult(success=True, message_id=f"om_sent_{len(self.calls)}")

    async def reply_message(
        self, message_id, content, msg_type="text", *,
        card_template=None, reply_in_thread=True,
    ):
        payload, api_type = _content_payload(content, msg_type, card_template)
        self.calls.append({
            "api": f"POST /im/v1/messages/{message_id}/reply",
            "msg_type": api_type,
            "requested_form": msg_type,
            "reply_in_thread": reply_in_thread,
            "content": payload,
        })
        return SendResult(success=True, message_id=f"om_reply_{len(self.calls)}")


def engine() -> DeliveryEngine:
    """带渲染函数的投递层（= 网关接线后的形态）· Engine as wired by the gateway."""
    return DeliveryEngine(agent=HOST, translator=T)


# ══════════════════════════════════════════════════════════════════════
rule("① 卡片化：非本体消息 = 卡片；本体消息 = 普通消息")
# ══════════════════════════════════════════════════════════════════════

cards: dict[str, dict] = {}
for source in NCS.NON_SELF_SOURCES:
    adapter = _FeishuShapeAdapter()
    run(engine().deliver(
        adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
        source=source, sender=BYLINE if source == NCS.SOURCE_AVATAR else "",
    ))
    cards[source] = adapter.calls[-1]

plain = _FeishuShapeAdapter()
run(engine().deliver(
    plain, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT, source=NCS.SOURCE_SELF, sender="",
))

for source, call in cards.items():
    show(f"① {source} ⇒ 飞书实收 payload", call)
    check(f"① {source} 是卡片（interactive）", call["msg_type"] == "interactive")
    check(f"① {source} 卡片带来源 / 标题 / 边界",
          all(mark in call["content"] for mark in ("**来源**", "**类型**", T("card.non_self_boundary"))))

show("① 本体自己发的消息 ⇒ 飞书实收 payload（**不卡片化**）", plain.calls[-1])
check("① 本体消息 = 普通消息（post+md，无卡片外壳）",
      plain.calls[-1]["msg_type"] == "post" and plain.calls[-1]["requested_form"] == "markdown")


# ══════════════════════════════════════════════════════════════════════
rule("①b 卡片**类型事实**可辨：分身消息卡（non_self）vs 分身汇报卡（report）")
# ══════════════════════════════════════════════════════════════════════
# ``kind`` 是**事实**（``card_trace.KIND_*``，由调用方声明）⇒ 经投递层流进
# ``non_self_card.build_card``，决定**抬头 / 类型 / 脚注**三者。
# 两张卡的 ``source`` 都是 ``avatar`` ⇒ 单靠 source 永远分不开（用户裁定 R1）。


def _kind_parts(payload: dict) -> tuple[str, str, str]:
    """从飞书实收 payload 里取 (抬头, 类型行, 脚注) —— **逐字**。"""
    card = json.loads(payload["content"])
    head = card["header"]["title"]["content"]
    kind_line = card["elements"][0]["text"]["content"].split("\n")[-1]
    note = [e for e in card["elements"] if e.get("tag") == "note"][-1]
    return head, kind_line, note["elements"][0]["content"]


report_adapter = _FeishuShapeAdapter()
run(engine().deliver(
    report_adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
    source=NCS.SOURCE_AVATAR, sender=BYLINE, title="跑了回归",
    card_kind=card_trace.KIND_REPORT,
))
report_call = report_adapter.calls[-1]
plain_call = cards[NCS.SOURCE_AVATAR]
show("①b 分身汇报卡（kind=report）⇒ 飞书实收 payload", report_call)

r_head, r_kind, r_note = _kind_parts(report_call)
p_head, p_kind, p_note = _kind_parts(plain_call)

print("\n【三分流对照 · 同一个 source=avatar / 同一个署名】")
print(f"  抬头  非本体: {p_head}")
print(f"        汇报卡: {r_head}")
print(f"  类型  非本体: {p_kind}")
print(f"        汇报卡: {r_kind}")
print(f"  脚注  非本体: {p_note}")
print(f"        汇报卡: {r_note}")
check("①b 抬头可区分（N1）", r_head != p_head and r_head == T("card.non_self_header_report", by=BYLINE))
check("①b 类型可区分（N2）", r_kind != p_kind and T("card.non_self_kind_report") in r_kind)
check("①b 脚注可区分（N3）",
      r_note != p_note and r_note == T("card.non_self_boundary_report")
      and "这不是本体发的消息" not in r_note)
check("①b 汇报卡仍是卡片（形态未变）", report_call["msg_type"] == "interactive")

# kind 事实优先：source=system + kind=report ⇒ 仍出 report 三件套（N4）
sys_adapter = _FeishuShapeAdapter()
run(engine().deliver(
    sys_adapter, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
    source=NCS.SOURCE_SYSTEM, card_kind=card_trace.KIND_REPORT,
))
s_head, s_kind, s_note = _kind_parts(sys_adapter.calls[-1])
check("①b kind 事实优先（N4：source=system 也出 report 三件套）",
      s_head == T("card.non_self_header_report", by=T("card.non_self_from_unknown"))
      and T("card.non_self_kind_report") in s_kind
      and s_note == T("card.non_self_boundary_report"))

# 未声明 kind ⇒ 逐字回落现状（N5）
undeclared = _FeishuShapeAdapter()
run(engine().deliver(
    undeclared, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
    source=NCS.SOURCE_AVATAR, sender=BYLINE,
))
check("①b 未声明 kind ⇒ 逐字回落现状（N5）",
      _kind_parts(undeclared.calls[-1]) == (p_head, p_kind, p_note))

# N11 表格现状取证：正文里的 Markdown 表格按**原始文本**进卡片（方案 A 未改正文）
table = "| 场景 | 工具行 |\n|---|---|\n| on | 3 |\n| off | 0 |"
table_adapter = _FeishuShapeAdapter()
run(engine().deliver(
    table_adapter, CHAT, table, kind=KIND_FRAMEWORK_EVENT,
    source=NCS.SOURCE_AVATAR, sender=BYLINE, card_kind=card_trace.KIND_REPORT,
))
table_card = json.loads(table_adapter.calls[-1]["content"])
table_divs = [e["text"]["content"] for e in table_card["elements"] if e.get("tag") == "div"]
check("①b 正文表格逐字保留（N11：方案 A 未动正文）", any(d == table for d in table_divs))
print(f"\n[N11] 汇报卡正文（逐字，飞书卡片 JSON 1.0 不渲染表格）:\n{table}")


# ══════════════════════════════════════════════════════════════════════
rule("② 一眼可辨：卡片 vs 本体消息（两类 payload 对照）")
# ══════════════════════════════════════════════════════════════════════

avatar_call = cards[NCS.SOURCE_AVATAR]
print("\n【对照表 · 同一个正文，两种来源】")
print(f"  非本体（分身）: msg_type={avatar_call['msg_type']:>11} · 有卡片外壳=是 · 头部=📨")
print(f"  本体          : msg_type={plain.calls[-1]['msg_type']:>11} · 有卡片外壳=否 · 头部=无")
check("② 两者 msg_type 不同", avatar_call["msg_type"] != plain.calls[-1]["msg_type"])
check("② 只有非本体那条带卡片外壳", "header" in avatar_call["content"] and "header" not in plain.calls[-1]["content"])
check("② 卡片里出现署名（人类一眼知道「这是几号」）", BYLINE in avatar_call["content"])
check("② 三种非本体来源各自可辨（头部配色不同）",
      len({json.loads(c["content"])["header"]["template"] for c in cards.values()}) == 3)


# ══════════════════════════════════════════════════════════════════════
rule("③ 话题回复：本体的总结挂在该卡片话题里（主线不受污染）")
# ══════════════════════════════════════════════════════════════════════

card_topic.clear()
adapter = _FeishuShapeAdapter()
run(engine().deliver(adapter, CHAT, "这一轮我看了，B 模块可以收尾。", kind=KIND_RESPONSE))
print("\n未置锚点（对照）:")
show("③ 未置锚点 ⇒ 回复走主线", adapter.calls[-1])
check("③ 未置锚点 ⇒ 走主线发送", adapter.calls[-1]["api"] == "POST /im/v1/messages")

card_topic.bind(CARD_ID, CHAT)
threaded = _FeishuShapeAdapter()
run(engine().deliver(threaded, CHAT, "这一轮我看了，B 模块可以收尾。", kind=KIND_RESPONSE))
show("③ 置锚点 ⇒ 回复挂卡片话题（飞书实收 payload）", threaded.calls[-1])
check("③ 回复走 reply 接口且 reply_in_thread=true",
      threaded.calls[-1]["api"].endswith("/reply") and threaded.calls[-1]["reply_in_thread"] is True)
check("③ 主线**零污染**（一个字节都没往主线发）", len(threaded.calls) == 1)

# 框架事件与工具进度不因锚点在位而改道（逐字保持现状）
fe = _FeishuShapeAdapter()
run(engine().deliver(fe, CHAT, "🗂️ 已归档需求", kind=KIND_FRAMEWORK_EVENT, source=NCS.SOURCE_SELF))
check("③ 框架事件**不进**话题（形态只升回复/总结这一类）",
      fe.calls[-1]["api"] == "POST /im/v1/messages")

# 平台不支持话题 ⇒ 退一步普通引用回复（仍在该卡片底下）
class _NoThreadAdapter(_FeishuShapeAdapter):
    async def reply_message(self, message_id, content, msg_type="text", *,
                            card_template=None, reply_in_thread=True):
        if reply_in_thread:
            self.calls.append({"api": f"POST /im/v1/messages/{message_id}/reply",
                               "reply_in_thread": True, "error": "code=230071"})
            return SendResult(success=False, error="Feishu reply error: code=230071 msg=不支持")
        return await super().reply_message(message_id, content, msg_type,
                                           card_template=card_template, reply_in_thread=False)

no_thread = _NoThreadAdapter()
run(engine().deliver(no_thread, CHAT, "总结", kind=KIND_RESPONSE))
check("③ 平台不支持话题 ⇒ 退一步普通引用回复（**仍在该卡片底下**）",
      [c["reply_in_thread"] for c in no_thread.calls] == [True, False])

card_topic.clear()


# ══════════════════════════════════════════════════════════════════════
rule("④ 排队不打断：人类那一轮进行中 ⇒ 报表等待（贴时序）")
# ══════════════════════════════════════════════════════════════════════

order: list[str] = []
busy_rounds = {"n": 3}
timeline: list[str] = []


def _pending() -> bool:
    """人类那一轮还在跑吗（前 3 次答「在」，之后答「跑完了」）。"""
    timeline.append(f"t={time.time() - t0:6.3f}s 人类那一轮={'进行中' if busy_rounds['n'] > 0 else '已结束'}")
    if busy_rounds["n"] > 0:
        busy_rounds["n"] -= 1
        return True
    return False


def _deliver(text, *, chat_id, source, sender="", title=""):
    order.append("card")
    return CARD_ID


t0 = time.time()
_real_pending = report_card._WAIT_PENDING  # noqa: SLF001 - 取证脚本：临时替换判据
_real_deliver = report_card._DELIVER  # noqa: SLF001
_real_step = report_card._POLL_STEP_SECONDS  # noqa: SLF001
try:
    report_card.set_sinks(deliver=_deliver, wait_pending=_pending, translator=T, agent=HOST)
    report_card._POLL_STEP_SECONDS = 0.01  # noqa: SLF001 - 取证：把轮询步长调快
    waited = report_card.wait_for_turn_end(agent=HOST)
finally:
    report_card._POLL_STEP_SECONDS = _real_step  # noqa: SLF001
    report_card.set_sinks(translator=T, agent=HOST)

print("\n【时序】" + "\n".join(f"  {line}" for line in timeline))
print(f"  ⇒ 实际等待 {waited:.3f}s（人类那一轮跑完才放行）")
check("④ 人类那一轮进行中 ⇒ **等待**（不是插队）", waited > 0 and busy_rounds["n"] == 0)
check("④ 判据问过「进行中」再问「已结束」（时序可查）",
      timeline[0].endswith("进行中") and timeline[-1].endswith("已结束"))

off = None
_real_flag = NCS.queue_reports_enabled
try:
    NCS.queue_reports_enabled = lambda agent="": False
    busy_rounds["n"] = 5
    off = report_card.wait_for_turn_end(agent=HOST)
finally:
    NCS.queue_reports_enabled = _real_flag
check("④ 开关关掉 ⇒ 到达即处理（接线前形态）", off == 0.0)

bounded = None
try:
    NCS.queue_max_wait_seconds = lambda agent="": 1
    report_card._POLL_STEP_SECONDS = 0.01  # noqa: SLF001
    report_card.set_sinks(wait_pending=lambda: True, translator=T, agent=HOST)
    _t = time.time()
    bounded = report_card.wait_for_turn_end(agent=HOST)
    print(f"\n【上限兜底】人类那一轮永不结束 ⇒ 等 {bounded:.2f}s 后按到达处理（结论**不丢**）")
finally:
    report_card._POLL_STEP_SECONDS = _real_step  # noqa: SLF001
    report_card.set_sinks(translator=T, agent=HOST)
check("④ 有上限（不会永远等不到）", bounded is not None and 0 < bounded < 5)


# ══════════════════════════════════════════════════════════════════════
rule("⑤ 精简概要：卡片正文 = 结论概要（不是长篇全文）")
# ══════════════════════════════════════════════════════════════════════

record = {
    "id": 42,
    "owner": HOST,
    "by": BYLINE,
    "waker": "human",
    "scene_id": "conv-demo",
    "did": "把 B 模块的回归跑了一遍\n（日志略）",
    "result": "全绿",
    "todo": "无",
    "summary": BODY,
    "story_id": "story-demo",
}

title = report_card.report_title(record)
body = report_card.report_body(record)
show("⑤ 卡片标题（= 结论里「做了什么」的一行摘要）", title)
show("⑤ 卡片正文（= 结论概要与冒号后原文一致）", body)

try:
    from shepherd.flow import avatar_handoff

    full = avatar_handoff.build_continuation(record, home_channel=CHAT)
    print(f"\n【对照】给**本体**看的那段（框架注入 · {len(full)} 字）里含四类处置长篇:")
    print("  " + full.splitlines()[2][:60] + " …")
    check("⑤ 卡片正文是**概要**，不是接续全文", body in record["summary"] and body != full)
    check("⑤ 卡片正文里没有注入长篇（四类处置/框架注入字样）",
          "四类处置" not in body and "框架注入" not in body)
except Exception as exc:  # noqa: BLE001 - 对照失败不算失分，但要说出来
    print(f"  ⚠️ 对照取全文失败（不影响主判据）: {exc}")
    check("⑤ 卡片正文是概要（对照不可用，按正文判定）", body == record["summary"])

sent: list[dict] = []
try:
    report_card.set_sinks(
        deliver=lambda text, *, chat_id, source, sender="", title="": (
            sent.append({"text": text, "title": title, "source": source, "sender": sender})
        ) or CARD_ID,
        wait_pending=lambda: False,
        translator=T,
        agent=HOST,
    )
    card_id = report_card.present_report(record, chat_id=CHAT)
    print(f"\n【呈现顺序】wait → card（source={sent[0]['source']} · sender={sent[0]['sender']}）"
          f" ⇒ card={card_id} · 锚点={card_topic.current()}")
finally:
    report_card.set_sinks(translator=T, agent=HOST)
    card_topic.clear()
check("⑤ 呈现 = 概要（标题 + 正文都对得上）",
      bool(sent) and sent[0]["text"] == record["summary"]
      and sent[0]["title"] == title and card_id == CARD_ID)


# ══════════════════════════════════════════════════════════════════════
rule("⑥ 不回归：本体消息逐字不变 + 回落链（形态问题绝不等于消息丢了）")
# ══════════════════════════════════════════════════════════════════════

verbatim = _FeishuShapeAdapter()
run(engine().deliver(verbatim, CHAT, "- 一行\n- 两行", kind=KIND_RESPONSE, source=NCS.SOURCE_SELF))
payload = json.loads(verbatim.calls[-1]["content"])
got = payload["zh_cn"]["content"][0][0]["text"]
show("⑥ 本体消息实收正文（与原文逐字对照）", got)
check("⑥ 本体消息正文**逐字不变**", got == "- 一行\n- 两行")


class _LegacyAdapter:
    """**不支持**卡片的适配器（只有老三参 send_message）· Legacy adapter."""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_message(self, target, content, msg_type="text"):
        self.sent.append({"msg_type": msg_type, "content": content})
        return SendResult(success=True, message_id="om_legacy")


legacy = _LegacyAdapter()
run(engine().deliver(legacy, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT, source=NCS.SOURCE_AVATAR))
check("⑥ 适配器不支持卡片 ⇒ 回落 post+md（**消息不丢**）", legacy.sent[-1]["msg_type"] == "markdown")

no_translator = _FeishuShapeAdapter()
run(DeliveryEngine().deliver(
    no_translator, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT, source=NCS.SOURCE_AVATAR))
check("⑥ 拿不到渲染文案（未接线）⇒ 回落接线前形态",
      no_translator.calls[-1]["requested_form"] == "markdown")

explicit = _FeishuShapeAdapter()
run(engine().deliver(
    explicit, CHAT, "{}", msg_type="interactive",
    kind=KIND_FRAMEWORK_EVENT, source=NCS.SOURCE_AVATAR))
check("⑥ 显式 msg_type（审批卡等）⇒ 投递层**不覆盖**它", explicit.calls[-1]["requested_form"] == "interactive")

print("\n【开关默认值（单一真源 = config_loader.DEFAULT_CONFIG）】")
for path, reader in (
    (NCS.CONFIG_FLAG, NCS.enabled),
    (NCS.CONFIG_TOPIC_REPLY, NCS.topic_reply_enabled),
    (NCS.CONFIG_QUEUE_REPORTS, NCS.queue_reports_enabled),
):
    print(f"  {path} = {reader(HOST)}")
print(f"  {NCS.CONFIG_QUEUE_MAX_WAIT} = {NCS.queue_max_wait_seconds(HOST)}")
check("⑥ 三个开关各自独立、默认开（可单独关 ⇒ 回落现状）",
      NCS.enabled(HOST) and NCS.topic_reply_enabled(HOST) and NCS.queue_reports_enabled(HOST))
check("⑥ 排队上限可配且为正整数", NCS.queue_max_wait_seconds(HOST) > 0)


# ══════════════════════════════════════════════════════════════════════
print(f"\n{'═' * 72}")
passed = sum(1 for ok in _OK if ok)
print(f"结果 · RESULT: {passed}/{len(_OK)} 项通过"
      + ("  ✅ 全部通过" if passed == len(_OK) else "  ❌ 有未通过项"))
print(f"临时目录（用完即弃）: {TMP}")
print("═" * 72)
sys.exit(0 if passed == len(_OK) else 1)
