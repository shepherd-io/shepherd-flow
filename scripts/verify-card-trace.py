#!/usr/bin/env python3
"""卡片发送统一留痕 · 验收取证（用户裁定：「但凡卡片发送也留痕，待排查」）.

跑法（在 shepherd-flow 仓库根）::

    PYTHONPATH=src python3 scripts/verify-card-trace.py

零副作用：全程临时 SHEPHERD_HOME / flow.db（**不碰**生产实例，**不启动 / 不重启**
任何服务，**不发**任何真实消息）。出站一律走**捕获替身**（平台边界观察点），
留痕是**真代码路径**打出来的（不是手工拼字符串）。

打印 6 段 —— 与卡上 6 条验收标准逐条对应；每段都贴**留痕原文**（从 stdout 抓）。
任一项不成立 ⇒ 退出码 1。
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
import re
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

TMP = Path(tempfile.mkdtemp(prefix="card-trace-verify-"))
os.environ["SHEPHERD_HOME"] = str(TMP / "shepherd-home")
os.environ["SHEPHERD_AUDIT_DB_PATH"] = str(TMP / "audit.db")
os.environ["SHEPHERD_FLOW_DB_PATH"] = str(TMP / "flow.db")
os.environ["SHEPHERD_WORKSPACE"] = str(TMP / "workspace")
(TMP / "shepherd-home" / "profiles").mkdir(parents=True, exist_ok=True)
(TMP / "workspace").mkdir(parents=True, exist_ok=True)

from shepherd.approval.adapters import FeishuApprovalAdapter  # noqa: E402
from shepherd.approval.engine import ApprovalRequest  # noqa: E402
from shepherd.gateway import card_topic  # noqa: E402
from shepherd.gateway import card_trace  # noqa: E402
from shepherd.gateway import non_self_card  # noqa: E402
from shepherd.gateway.adapter_base import SendResult  # noqa: E402
from shepherd.gateway.delivery import (  # noqa: E402
    KIND_FRAMEWORK_EVENT,
    KIND_RESPONSE,
    DeliveryEngine,
)
from shepherd.gateway.delivery_channels import ChannelDelivery  # noqa: E402
from shepherd.locales import LocaleManager  # noqa: E402

T = LocaleManager("zh").t

#: 中性测试署名（红线纪律：**不写**任何真实实例名）
BYLINE = "Host·3号"
#: 合成会话 id（不是真实 id —— 同时验证「真实 id 不许进日志」的反面）
CHAT = "oc_TESTCHATPLACEHOLDER0000"
#: 合成的卡片 id
CARD_ID = "om_card_demo1"
BODY = "① 做了什么：跑了一遍回归\n② 结果：全绿"

TRACE_RE = re.compile(r"^\[card\] ")
_OK: list[bool] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    _OK.append(bool(ok))
    print(f"  {'✅' if ok else '❌'} {label}" + (f" — {detail}" if detail else ""))


def rule(title: str) -> None:
    print(f"\n{'═' * 74}\n{title}\n{'═' * 74}")


def run(coro):
    return asyncio.run(coro)


def capture(fn):
    """跑 *fn*，返回 ``(留痕行列表, 全部 stdout)`` —— 留痕是真的从 stdout 抓的。"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        result = fn()
    out = buf.getvalue()
    return [ln for ln in out.splitlines() if TRACE_RE.match(ln)], out, result


def show_lines(title: str, lines: list[str]) -> None:
    print(f"\n── {title} ──")
    if not lines:
        print("  （无留痕）")
    for ln in lines:
        print(f"  {ln}")


# ── 平台边界替身 ────────────────────────────────────────────────────────


class _CardAdapter:
    """支持卡片 + 话题回复（= 网关接线后的形态）。"""

    def __init__(self, *, fail_times: int = 0, error: str = "") -> None:
        self.sent: list[dict] = []
        self.fail_times = fail_times
        self.error = error or "Network jitter: connection reset"
        self.calls = 0

    async def send_message(self, target, content, msg_type="text", card_template=None):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise RuntimeError(self.error)
        self.sent.append({"target": target, "content": content,
                          "msg_type": msg_type, "card_template": card_template})
        return SendResult(success=True, message_id=f"om_card_{len(self.sent)}")

    async def reply_message(self, message_id, content, msg_type="text", *,
                            card_template=None, reply_in_thread=True):
        self.sent.append({"message_id": message_id, "content": content,
                          "msg_type": msg_type, "card_template": card_template})
        return SendResult(success=True, message_id=f"om_rep_{len(self.sent)}")


class _LegacyAdapter:
    """**不支持**卡片的假适配器（只有老三参 ``send_message``）⇒ 回落普通消息。"""

    async def send_message(self, target, content, msg_type="text"):
        return SendResult(success=True, message_id="om_legacy_1")


class _RejectingCardAdapter:
    """支持卡片但**平台拒绝**（应用层错误 ⇒ 投递层不重试）。"""

    async def send_message(self, target, content, msg_type="text", card_template=None):
        return SendResult(
            success=False,
            error=f"Feishu IM error: code=230002 msg=denied chat={CHAT}",
        )


class _FakeTransport:
    platform = "feishu"

    def __init__(self, *, rich_ok=True, text_ok=True, supports_rich=True):
        self.supports_rich = supports_rich
        self.rich_ok = rich_ok
        self.text_ok = text_ok

    async def send_rich(self, ident, card):
        if not self.rich_ok:
            raise RuntimeError(f"card api denied for {ident}")
        return {"code": 0, "data": {"message_id": "om_channel_1"}}

    async def send_text(self, ident, text):
        if not self.text_ok:
            raise RuntimeError("text api down")
        return {"code": 0, "data": {"message_id": "om_text_1"}}


def _engine(adapter_agent: str = "demo-profile", **kw) -> DeliveryEngine:
    kw.setdefault("translator", T)
    kw.setdefault("agent", adapter_agent)
    return DeliveryEngine(**kw)


def _approval_adapter(*, raise_exc: bool = False):
    async def send_message_fn(chat_id, content, msg_type="interactive"):
        if raise_exc:
            raise RuntimeError(f"denied for {chat_id}")
        return SendResult(success=True, message_id="om_approval_1")

    return FeishuApprovalAdapter(send_message_fn)


def _approval_req() -> ApprovalRequest:
    return ApprovalRequest(id="apv-demo1", action="story.delete", target="story-x",
                           risk_level="P1", status="pending", chat_id="", context="")


def _reset() -> None:
    card_topic.clear()


# ══════════════════════════════════════════════════════════════════════
rule("① 任何卡片发出 ⇒ 有一行留痕（四条出站路径各一例）")
# ══════════════════════════════════════════════════════════════════════

_reset()
_a = _CardAdapter()
_lines, _out, _res = capture(lambda: run(_engine().deliver(
    _a, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
    source=non_self_card.SOURCE_AVATAR, sender=BYLINE, title="跑了回归",
)))
show_lines("非本体消息卡片（分身署名 ⇒ 投递层升为卡片）", _lines)
check("非本体卡片 ⇒ **恰好一行**留痕", len(_lines) == 1, f"lines={len(_lines)}")
check("非本体卡片 ⇒ 以卡片形态发出（result=ok）",
      bool(_lines) and "result=ok" in _lines[0])
check("非本体卡片 ⇒ 类型标为 non_self", bool(_lines) and "non_self" in _lines[0])

_reset()
_b = _CardAdapter()
_lines, _out, _res = capture(lambda: run(_engine().deliver(
    _b, CHAT, "分身汇报正文", kind=KIND_RESPONSE, sender=BYLINE,
    card_kind=card_trace.KIND_REPORT,
)))
show_lines("汇报卡片（出站门声明类型事实 = report）", _lines)
check("汇报卡片 ⇒ 类型标为 **report**（与一般非本体卡片可分辨）",
      _lines and _lines[0].startswith("[card] report "))
check("汇报卡片 ⇒ 一行", len(_lines) == 1, f"lines={len(_lines)}")

_reset()
_c = _CardAdapter()
card_topic.bind(CARD_ID, CHAT)
_lines, _out, _res = capture(lambda: run(_engine().deliver(
    _c, CHAT, BODY, kind=KIND_RESPONSE,
    source=non_self_card.SOURCE_AVATAR, sender=BYLINE,
)))
show_lines("带话题锚点的卡片（本体的回复挂在这张卡片下 · topic=yes）", _lines)
check("话题卡片 ⇒ topic=yes（真的带锚点出站）",
      bool(_lines) and "topic=yes" in _lines[0], _lines[0] if _lines else "")

_lines, _out, _res = capture(lambda: run(
    ChannelDelivery(transport_factory=lambda _t: _FakeTransport()).deliver(
        "feishu:" + CHAT, title="任务完成", markdown="正文")))
show_lines("通道卡片（终态 / Story 完成通知 · 富形态）", _lines)
check("通道卡片 ⇒ 恰好一行、类型标为 channel",
      len(_lines) == 1 and _lines[0].startswith("[card] channel "),
      f"lines={len(_lines)}")
check("通道卡片 ⇒ 带卡片 id（om_channel_1）",
      bool(_lines) and "card=om_channel_1" in _lines[0])

_lines, _out, _res = capture(lambda: run(
    _approval_adapter().send_approval_request(CHAT, _approval_req())))
show_lines("审批卡片（另一条直调出口 :interactive）", _lines)
check("审批卡 ⇒ 恰好一行、类型标为 approval",
      len(_lines) == 1 and _lines[0].startswith("[card] approval "),
      f"lines={len(_lines)}")
check("审批卡 ⇒ 带卡片 id（om_approval_1）",
      bool(_lines) and "card=om_approval_1" in _lines[0])

# ══════════════════════════════════════════════════════════════════════
rule("② 留痕含「卡片类型 + 卡片 id + 目标 + 来源署名 + 正文指纹 + 结果」")
# ══════════════════════════════════════════════════════════════════════

_reset()
_d = _CardAdapter()
card_topic.bind(CARD_ID, CHAT)
_lines, _out, _res = capture(lambda: run(_engine().deliver(
    _d, CHAT, BODY, kind=KIND_RESPONSE,
    source=non_self_card.SOURCE_AVATAR, sender=BYLINE, title="跑了回归",
)))
SAMPLE = _lines[0] if _lines else ""
print("\n── 留痕样例（原文 · 一行的字段全在这里，供对照）──")
print(f"  {SAMPLE}")

for _field in ("non_self", "card=om_", "→ chat=oc_***#", "topic=yes",
               "src=avatar", "byline=Host·3号", "digest=", "result=ok",
               "(agent=demo-profile)"):
    check(f"字段在位：{_field}", _field in SAMPLE)

_digest = [p for p in SAMPLE.split() if p.startswith("digest=")]
print(f"\n  → 正文指纹 = {_digest[0] if _digest else '-'}"
      f"（长度@短哈希 ⇒ 比较这两位即可判「是否重复内容」，日志里**不需要**正文全文）")

# 同一段正文 ⇒ 同一指纹；改一个字 ⇒ 指纹变（可判重复）
_h1 = card_trace.body_digest(BODY)
_h2 = card_trace.body_digest(BODY)
_h3 = card_trace.body_digest(BODY + "。")
print(f"  → 同内容两次 = {_h1} / {_h2} ⇒ 相同（可判重）")
print(f"  → 改一字      = {_h3} ⇒ 不同")
check("同一正文 ⇒ 指纹相同（可判「是否重复内容」）", _h1 == _h2)
check("不同正文 ⇒ 指纹不同", _h1 != _h3)

# ══════════════════════════════════════════════════════════════════════
rule("③ 失败也留痕（含原因）—— 不得静默")
# ══════════════════════════════════════════════════════════════════════

_reset()
_lines, _out, _res = capture(lambda: run(_engine().deliver(
    _RejectingCardAdapter(), CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
    source=non_self_card.SOURCE_AVATAR, sender=BYLINE,
)))
show_lines("平台拒绝（应用层错误 ⇒ 不重试）", _lines)
check("发送失败 ⇒ result=fail **且** 带 reason=",
      bool(_lines) and "result=fail" in _lines[0] and "reason=" in _lines[0])
check("🔴 原因里的会话 id 已被遮蔽（不落真实 id）",
      _lines and CHAT not in _lines[0],
      f"oc_TESTCHAT… in log: {bool(_lines and CHAT in _lines[0])}")

_reset()
_lines, _out, _res = capture(lambda: run(_engine().deliver(
    _LegacyAdapter(), CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
    source=non_self_card.SOURCE_AVATAR, sender=BYLINE,
)))
show_lines("适配器不支持卡片 ⇒ 回落普通消息（**消息不丢**）", _lines)
check("未按卡片形态发出 ⇒ result=fallback + reason=adapter_no_card",
      bool(_lines) and "result=fallback" in _lines[0] and "adapter_no_card" in _lines[0])

_lines, _out, _res = capture(lambda: run(
    ChannelDelivery(transport_factory=lambda _t: _FakeTransport(rich_ok=False)).deliver(
        "feishu:" + CHAT, title="任务完成", markdown="正文")))
show_lines("通道卡片富形态失败 ⇒ 降级文本（留痕 result=fallback）", _lines)
check("通道回落 ⇒ result=fallback 且带原因",
      bool(_lines) and "result=fallback" in _lines[0] and "reason=" in _lines[0])

_lines, _out, _res = capture(lambda: run(
    ChannelDelivery(
        transport_factory=lambda _t: _FakeTransport(rich_ok=False, text_ok=False)
    ).deliver("feishu:" + CHAT, title="任务完成", markdown="正文")))
show_lines("通道富形态 + 文本**都**失败 ⇒ 消息没送到（留痕 result=fail）", _lines)
check("连文本也失败 ⇒ 有一条 result=fail（含原因）",
      any("result=fail" in ln for ln in _lines),
      f"lines={len(_lines)}")

def _approval_boom() -> tuple[list[str], str, BaseException | None]:
    """跑审批卡发送并**吞掉异常**（异常照旧抛出这本身要被断言）。"""
    buf = io.StringIO()
    exc: BaseException | None = None
    with contextlib.redirect_stdout(buf):
        try:
            run(_approval_adapter(raise_exc=True).send_approval_request(
                CHAT, _approval_req()))
        except BaseException as caught:  # noqa: BLE001 - 取证要看异常有没有抛
            exc = caught
    out = buf.getvalue()
    return [ln for ln in out.splitlines() if TRACE_RE.match(ln)], out, exc


_lines, _out, _exc = _approval_boom()
show_lines("审批卡发送抛异常 ⇒ 留痕 result=fail", _lines)
check("审批失败 ⇒ result=fail 含原因（且异常仍抛出 ⇒ 审批语义不变）",
      bool(_lines) and "result=fail" in _lines[0] and isinstance(_exc, RuntimeError),
      f"lines={len(_lines)} raised={type(_exc).__name__}")

# ══════════════════════════════════════════════════════════════════════
rule("④ 可 grep 统计 —— 前缀固定、字段顺序固定")
# ══════════════════════════════════════════════════════════════════════

_reset()
card_topic.clear()
_collected: list[str] = []
for _i in range(3):
    _e = _CardAdapter()
    _n, _o, _r = capture(lambda i=_i, a=_e: run(_engine().deliver(
        a, CHAT, f"分身汇报第 {i + 1} 段", kind=KIND_FRAMEWORK_EVENT,
        source=non_self_card.SOURCE_AVATAR, sender=BYLINE,
    )))
    _collected.extend(_n)
ALL = "\n".join(_collected)

print("\n── 一条命令能数出「张数 / 重复」──")
print("  $  journalctl -u <网关单元> --since \"-1h\" | grep '\\[card\\]'")
print("  $  journalctl -u <网关单元> --since \"-1h\" | grep '\\[card\\]' | grep -c 'result=ok'")
print("  $  journalctl -u <网关单元> --since \"-1h\" \\")
print("       | grep -o '^\\[card\\] [a-z_]* .*digest=[0-9]*@[0-9a-f]*' | sort | uniq -c | sort -rn")
print("\n── 本次会话的三行留痕（模拟上面 grep 的输入）──")
for ln in ALL.splitlines():
    print(f"  {ln}")

check("前缀唯一、可 grep（全部留痕行都以 [card] 开头）",
      all(TRACE_RE.match(ln) for ln in ALL.splitlines()))
check("字段顺序固定 ⇒ 一条命令可统计张数", len(ALL.splitlines()) == 3,
      f"lines={len(ALL.splitlines())}")
check("同一口径遮住会话 id ⇒ 可安全对外贴日志",
      CHAT not in ALL)

# ══════════════════════════════════════════════════════════════════════
rule("⑤ 不刷屏 —— 同一次发送只一行（重试只记最终结果一次）")
# ══════════════════════════════════════════════════════════════════════

_reset()
_retry = _CardAdapter(fail_times=1)
_lines, _out, _res = capture(lambda: run(_engine().deliver(
    _retry, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
    source=non_self_card.SOURCE_AVATAR, sender=BYLINE,
)))
show_lines("第一次抛异常（模拟网络抖动）⇒ 重试后成功", _lines)
check("重试后成功 ⇒ **只一行**（不是每试一次打一行）",
      len(_lines) == 1 and "result=ok" in _lines[0],
      f"calls={_retry.calls} lines={len(_lines)}")

_reset()
_lines, _out, _res = capture(lambda: run(_engine().deliver(
    _RejectingCardAdapter(), CHAT, f"另一段内容 {BODY}",
    kind=KIND_FRAMEWORK_EVENT,
    source=non_self_card.SOURCE_AVATAR, sender=BYLINE,
)))
check("失败重试耗尽 ⇒ 只留一行 result=fail",
      len(_lines) == 1 and "result=fail" in _lines[0],
      f"lines={len(_lines)}")

# ══════════════════════════════════════════════════════════════════════
rule("⑥ 不回归 —— 形态 / 话题行为 / 投递路径逐字不变；本体消息**零留痕**")
# ══════════════════════════════════════════════════════════════════════

_reset()
_self = _CardAdapter()
_lines, _out, _res = capture(lambda: run(_engine().deliver(
    _self, CHAT, "本体结论正文", kind=KIND_RESPONSE,
)))
show_lines("本体消息（不带署名 ⇒ 本体）", _lines)
check("本体消息 ⇒ **零留痕**（接线前长什么样，日志就长什么样）",
      _lines == [], f"lines={len(_lines)}")
check("本体消息 ⇒ 形态逐字不变（仍是 text，未被卡片化）",
      _self.sent and _self.sent[-1]["msg_type"] == "text",
      f"msg_type={_self.sent[-1]['msg_type'] if _self.sent else '-'}")

_reset()
_flat = _CardAdapter()
_run = run(_engine().deliver(
    _flat, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
    source=non_self_card.SOURCE_AVATAR, sender=BYLINE, title="跑了回归",
))
check("卡片正文**逐字**不变（留痕不改投递出去的任何一个字节）",
      _flat.sent and _flat.sent[-1]["content"].endswith(BODY))
check("卡片形态来自真源（msg_type='card'）",
      _flat.sent and _flat.sent[-1]["msg_type"] == non_self_card.CARD_MSG_TYPE)

print("\n── 留痕是**旁路**：留痕层整个炸掉 ⇒ 消息照发、返回值不变 ──")
_orig_note = card_trace.note


def _boom(**_kw):
    raise RuntimeError("trace layer exploded")


card_trace.note = _boom
_reset()
_bypass = _CardAdapter()
try:
    _bres = None
    _n, _o, _bres = capture(lambda: run(_engine().deliver(
        _bypass, CHAT, BODY, kind=KIND_FRAMEWORK_EVENT,
        source=non_self_card.SOURCE_AVATAR, sender=BYLINE,
    )))
    check("留痕炸了 ⇒ 消息仍以卡片形态发出（旁路纪律）",
          bool(_bypass.sent) and _bypass.sent[-1]["msg_type"] == "card")
    check("留痕炸了 ⇒ 投递返回成功（不影响调用方契约）",
          bool(_bres) and all(r.success for r in _bres))
finally:
    card_trace.note = _orig_note

# ══════════════════════════════════════════════════════════════════════
rule("汇总")
# ══════════════════════════════════════════════════════════════════════

_bad = _OK.count(False)
print(f"  通过 {_OK.count(True)} / {len(_OK)} 项" + (f"，**失败 {_bad} 项**" if _bad else ""))
print(f"  临时目录（零副作用，可删）: {TMP}")
sys.exit(1 if _bad else 0)
