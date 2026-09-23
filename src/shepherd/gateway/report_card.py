"""报表呈现层 · Report presentation —— 分身回报「卡片 + 话题 + 排队」三件事。

设计 §L2.9 的三条（用户裁定）· Three rules:

  ① **非本体**的消息 ⇒ 以**卡片**发送（「邮件投递」样式：有来源 / 有标题 / 有边界）
  ② 本体对该类消息的**回复 / 总结** ⇒ 挂回**该卡片的话题**（不污染主线会话）
  ③ 报表**排队**：在「人类与本体的一轮对话之后」出现（**不打断人类**）

本模块负责把**分身回报**（:mod:`shepherd.flow.avatar_handoff` 的记录）按这三条
呈现出来；①②的具体形态由**投递层**决定（:mod:`shepherd.gateway.delivery`），
这里只做「什么时候发、发哪一条、锚点绑给谁」。

  ① 形态 = **事实（source=分身）交给投递层** ⇒ 本模块**不自选** ``msg_type``。
  ② 锚点 = 卡片发出去后拿 ``message_id`` 立刻 :func:`card_topic.bind`；
     由 ``_consume_handoff`` 在本体那一轮结束时 :func:`card_topic.clear`。
  ③ 排队 = 等「人类那一轮跑完」，**有上限**（超时按到达处理，**绝不丢**）。

为什么排队是**等**而不是**塞进队列**· Why wait, not requeue:

  队列里的条目各有自己的 dedup / 会话键语义，把一条「框架产出的合成入站」塞进去，
  等于给它伪造一份人类消息的身份（与「不伪造 open_id」同一条纪律）。
  而 A1「单上下文单线程」保证**只有一条**在跑 ⇒ 等它跑完就是「一轮对话之后」的
  准确定义（比按时间猜准）。上限兜底防「永远等不到」。

失败语义 · Fail-soft but loud:

  出口未接线 / 卡片发不出去 / 锚点拿不到 ⇒ **如实打印 + 继续接续**
  （人类的结论**不能**因为呈现层坏掉而丢失）；但绝不静默 ——
  「这条回报没以卡片出现」必须可定位。

Design: 设计 §L2.9（**用户已审定**）
        Design: docs/design/gateway.md（唯一投递层）
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, Mapping, Optional

from shepherd.gateway import card_topic
from shepherd.gateway import non_self_card

logger = logging.getLogger(__name__)

#: 轮询「人类那一轮是否跑完」的间隔（秒）—— 小步轮询，改动**立即**可见
_POLL_STEP_SECONDS = 0.5

# ── 出口注入 · Injected sinks（由网关接线；未接线 ⇒ 只打印，不静默）────────
#: ``deliver(text, chat_id=…, source=…, sender=…, title=…) -> message_id``
_DELIVER: Optional[Callable[..., str]] = None
#: ``wait_pending() -> bool`` —— 「人类那一轮还没跑完吗」（True = 还得等）
_WAIT_PENDING: Optional[Callable[[], bool]] = None
#: 渲染函数（``LocaleManager.t`` 同形）；未接线 ⇒ 不卡片化（回落接线前形态）
_TRANSLATOR: Optional[Callable[..., str]] = None
#: 开关读取用的 agent（空 = 实例层）
_AGENT = ""


def set_sinks(
    *,
    deliver: Optional[Callable[..., str]] = None,
    wait_pending: Optional[Callable[[], bool]] = None,
    translator: Optional[Callable[..., str]] = None,
    agent: str = "",
) -> None:
    """接线本层的三个出口（与既有 ``set_*_sink`` 同一形态）· Wire the sinks.

    摘除 = 再调一次、传 ``None``（回到「呈现层未接线」：
    **一条也不多发**，接续照旧 —— 与接线前逐字一致）。

    Args:
        deliver: 出站出口（**必须**走投递层 —— 形态由它决定）
        wait_pending: ③ 排队判据（人类那一轮还没跑完 ⇒ True）
        translator: 渲染函数（卡片文案走 ``locales``，不硬编码在代码里）
        agent: 开关读取用的 profile（支持按本体灰度）
    """
    global _DELIVER, _WAIT_PENDING, _TRANSLATOR, _AGENT
    _DELIVER = deliver
    _WAIT_PENDING = wait_pending
    _TRANSLATOR = translator
    _AGENT = (agent or "").strip()


def sinks_wired() -> bool:
    """出口是否已接线（测试 / 排错用）· Are the sinks wired?"""
    return _DELIVER is not None


# ══════════════════════════════════════════════════════════════════════
# ③ 排队 · Queue behind the human's turn
# ══════════════════════════════════════════════════════════════════════

def wait_for_turn_end(*, agent: str = "") -> float:
    """③ 等「人类那一轮对话」跑完再放行 · Wait for the human turn to end.

    🔴 **不得插队打断人类那一轮**（用户裁定）。判据由网关注入
    （``_is_busy() or 队列非空``）—— 「还有人类的消息没跑完」就是「一轮对话进行中」。

    上限 :func:`non_self_card.queue_max_wait_seconds`：超过 ⇒ **按到达处理**
    （打印实测等待时长，绝不静默丢）。

    Returns:
        实际等待的秒数（``0.0`` = 没等：本来就空闲 / 排队层关掉 / 未接线）。
    """
    if _WAIT_PENDING is None:
        return 0.0
    if not non_self_card.queue_reports_enabled(agent):
        return 0.0
    try:
        budget = float(non_self_card.queue_max_wait_seconds(agent))
    except Exception as exc:  # noqa: BLE001 - 上限读不出来 ⇒ 用兜底（不因配置坏掉丢结论）
        print(f"[report-card] ⚠️ 排队上限不可用 ⇒ 用兜底: {exc}", flush=True)
        budget = float(non_self_card._FALLBACK_QUEUE_MAX_WAIT)  # noqa: SLF001

    started = time.time()
    waiting_logged = False
    while True:
        try:
            pending = bool(_WAIT_PENDING())
        except Exception as exc:  # noqa: BLE001 - 判据坏掉 ⇒ 不等（按到达处理）
            print(f"[report-card] ⚠️ 排队判据不可用 ⇒ 按到达处理: {exc}", flush=True)
            return 0.0
        if not pending:
            break
        if not waiting_logged:
            print(
                "[report-card] ⏳ 人类那一轮仍在跑 ⇒ 本次报表**排队等待**"
                "（不打断人类）",
                flush=True,
            )
            waiting_logged = True
        if time.time() - started >= budget:
            print(
                f"[report-card] ⚠️ 排队已等满上限 {budget:.0f}s —— 按到达处理"
                f"（**不丢**，但这一条不再等人类那一轮）",
                flush=True,
            )
            break
        time.sleep(_POLL_STEP_SECONDS)

    waited = time.time() - started
    if waited >= _POLL_STEP_SECONDS:
        print(
            f"[report-card] ▶️ 人类那一轮已结束 ⇒ 报表继续出站"
            f"（等待 {waited:.1f}s）",
            flush=True,
        )
    return waited


# ══════════════════════════════════════════════════════════════════════
# ① ② 呈现 · Present（卡片 + 锚点）
# ══════════════════════════════════════════════════════════════════════

def report_title(record: Mapping[str, Any]) -> str:
    """标题 = 结论里「做了什么」的**一行摘要**（空 = 不出现标题行）· Report subject.

    「邮件投递」要**有标题**：取分身自己写的「做了什么」首行 —— 这是**事实**，
    不是再加工出来的文案（不另写一句「分身回报」之类的话，那会与来源行重复）。
    """
    raw = str(record.get("did") or "").strip()
    if not raw:
        return ""
    first = raw.splitlines()[0].strip()
    return first[:60] + ("…" if len(first) > 60 else "")


def report_body(record: Mapping[str, Any]) -> str:
    """正文 = 结论的**人类可读**形态（四要素 + 锚点 + 来源）· Report body.

    优先用**写入时**已落库的 ``summary``（与本体看到的是同一份事实）；
    缺失 ⇒ 由 ``avatar_handoff.build_summary`` 现场拼（**同一条生成路径**，
    不在这里另抄一份四要素）。
    """
    body = str(record.get("summary") or "").strip()
    if body:
        return body
    try:
        from shepherd.flow import avatar_handoff as _handoff

        return _handoff.build_summary(record)
    except Exception as exc:  # noqa: BLE001 - 拼不出来 ⇒ 用最小事实（不挡住呈现）
        logger.warning("报表正文拼装失败（id=%s）: %s", record.get("id"), exc)
        return ""


def present_report(
    record: Mapping[str, Any],
    *,
    chat_id: str,
    agent: str = "",
) -> str:
    """把一条**分身回报**按 §L2.9 呈现出来 · Present one handoff report.

    顺序（**不可换**）:

      ③ 先排队（等人类那一轮跑完）⇒ ① 发卡片（非本体 ⇒ 由投递层卡片化）
      ⇒ ② 绑定话题锚点（本轮本体的回复就挂在这张卡片下）

    Args:
        record: 回注记录（``avatar_handoff`` 的一行）
        chat_id: 出站落点（**已**由调用方按回落链算好；空 ⇒ 不动）
        agent: 开关读取用的 profile

    Returns:
        卡片的 ``message_id``（``""`` = 这一条没发卡片：未接线 / 开关关 / 发送失败）。
        调用方据此在**本轮结束**时 :func:`card_topic.clear`。
    """
    if not chat_id:
        return ""
    if not non_self_card.enabled(agent or _AGENT):
        print("[report-card] 卡片化已关闭 ⇒ 按接线前形态呈现（不发卡片）", flush=True)
        return ""
    if _DELIVER is None:
        # 出口未接线 = **可发现的缺失**（不是「静默地什么都不做」）
        print(
            "[report-card] ⚠️ 出站出口未接线 ⇒ 本次不呈现卡片"
            "（接续照旧继续，结论不丢）",
            flush=True,
        )
        return ""

    # ③ 排队：不打断人类那一轮
    wait_for_turn_end(agent=agent or _AGENT)

    byline = str(record.get("by") or "").strip()
    title = report_title(record)
    body = report_body(record)
    hid = record.get("id")
    if not body.strip():
        print(
            f"[report-card] ⚠️ id={hid} 结论正文为空 ⇒ 仍发卡片（只有来源与边界）",
            flush=True,
        )

    # ① 卡片形态由**投递层**决定：这里只声明事实（来源 = 分身 + 署名）
    try:
        card_id = _DELIVER(
            body,
            chat_id=chat_id,
            source=non_self_card.SOURCE_AVATAR,
            sender=byline,
            title=title,
        ) or ""
    except Exception as exc:  # noqa: BLE001 - 投递失败不得拖垮接续（结论仍在收件箱）
        print(f"[report-card] ⚠️ id={hid} 卡片出站失败: {exc}", flush=True)
        return ""

    if not card_id:
        print(
            f"[report-card] ⚠️ id={hid} 卡片出站未拿到 message_id ⇒ "
            "② 话题锚点不置位（本体的回复落在主线，接线前形态）",
            flush=True,
        )
        return ""

    # ② 锚点：本体这一轮的回复/总结挂回这张卡片的话题
    if non_self_card.topic_reply_enabled(agent or _AGENT):
        card_topic.bind(card_id, chat_id)
        print(
            f"[report-card] 📨 id={hid} 报表卡片已发出 card={card_id} "
            f"⇒ 话题锚点已置位（本体本轮的回复挂该卡片下）",
            flush=True,
        )
    else:
        print(
            f"[report-card] 📨 id={hid} 报表卡片已发出 card={card_id} "
            "（话题回复已关闭 ⇒ 本体回复走主线）",
            flush=True,
        )
    return card_id
