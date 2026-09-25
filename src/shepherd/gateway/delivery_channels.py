"""通道适配 · 降级留痕 — 从 ``cron/delivery.py`` 提取的共享能力。

为什么提取：交付（终态通知）原先只服务 cron 任务，通道适配与降级逻辑写死在
``cron/delivery.py`` 里。统一抽象要求「任务 / Story / request 三种载体共用同一套
交付」，若各自实现一遍，就会出现「有的降级留痕、有的静默降级」的审计盲区。

本模块只负责**平台侧**的能力协商与降级：

1. 目标串解析：``platform:id``（默认平台 = 飞书）
2. 通道协议：富形态 ``send_rich`` + 降级形态 ``send_text``
3. 降级链：支持富形态 → 发富形态；失败/不支持 → 降级为文本，**原因必须记录**
   （``DEGRADE_PLATFORM`` / ``DEGRADE_PERMISSION`` / ``DEGRADE_SEND_FAILED``）
4. 卡片留痕：富形态（= 卡片）发出 ⇒ 一行 ``[card] channel …``（卡片的另一条出口
   也要可排查）；富形态失败回落 ⇒ ``result=fallback``；连文本也失败 ⇒ ``result=fail``。
   只做**加法**（见 :mod:`shepherd.gateway.card_trace`）。

载体侧的统一入口（``Delivery`` / ``deliver``）在 ``shepherd/flow/delivery.py``；
``cron/delivery.py`` 重新导出本模块的符号以保持既有调用点行为不变。

Design: docs/design/scheduling.md
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from shepherd.gateway import card_trace

logger = logging.getLogger(__name__)

# 富形态不可用时的降级原因前缀（降级不得静默 —— scheduling.md §十 10.2）
DEGRADE_PLATFORM = "平台不支持富形态 · platform has no rich form"
DEGRADE_PERMISSION = "权限不足 · permission denied"
DEGRADE_SEND_FAILED = "富形态发送失败 · rich send failed"


def _note_card_trace(
    *,
    target: str,
    body: str,
    result: str,
    card_id: str = "",
    reason: str = "",
    form: str = "card",
) -> None:
    """卡片发送留痕（终态 / 通道交付）· Card-send trace for channel deliveries.

    「但凡卡片发送也留痕」：富形态发出 ⇒ ``result=ok``（带卡片 id）；
    富形态失败回落文本 ⇒ ``result=fallback``（**信息不丢**，含原因）；
    连文本也失败 ⇒ ``result=fail``（含原因，绝不静默）。

    只做**加法**（不动交付行为）；留痕自身失败不得拖垮交付。
    """
    try:
        card_trace.note(
            kind=card_trace.KIND_CHANNEL,
            target=target,
            card_id=card_id,
            source="system",
            body=body,
            result=result,
            reason=reason,
            form=form,
            agent=card_trace.current_agent(),
        )
    except Exception as exc:  # noqa: BLE001 - 留痕绝不拖垮交付
        logger.debug("card trace failed: %s", exc)


# 权限类错误特征（飞书缺卡片发送权限会返回这些 code / 文案）
_PERMISSION_MARKERS = (
    "99991672",  # no permission
    "99991663",
    "permission",
    "forbidden",
    "access denied",
    "403",
)


def is_permission_error(exc: BaseException | str) -> bool:
    """判断异常是否属于「权限不足」（决定降级原因标签）。"""
    text = str(exc).lower()
    return any(m in text for m in _PERMISSION_MARKERS)


def parse_target(target: str) -> tuple[str, str]:
    """拆解投递目标 → ``(platform, id)``；无前缀视为飞书会话 id。"""
    raw = (target or "").strip()
    if ":" in raw:
        platform, _, ident = raw.partition(":")
        return platform.strip().lower(), ident.strip()
    return "feishu", raw


# ── 平台通道（§十 10.2）────────────────────────────────────────


class DeliveryTransport(Protocol):
    """平台投递通道：富形态 + 降级形态。"""

    platform: str
    supports_rich: bool

    async def send_rich(self, ident: str, card: dict[str, Any]) -> dict[str, Any]: ...

    async def send_text(self, ident: str, text: str) -> dict[str, Any]: ...


class FeishuTransport:
    """飞书通道：富形态 = 交互卡片；降级形态 = 文本消息。"""

    platform = "feishu"
    supports_rich = True

    async def send_rich(self, ident: str, card: dict[str, Any]) -> dict[str, Any]:
        from ..feishu import send_interactive_card

        return await send_interactive_card(ident, card)

    async def send_text(self, ident: str, text: str) -> dict[str, Any]:
        from ..feishu import send_message

        return await send_message(ident, text)


class FluteTransport:
    """牧笛通道：A2A 消息只支持文本形态（富形态能力不足 → 降级并留痕）。"""

    platform = "flute"
    supports_rich = False

    def __init__(self, endpoint: str | None = None):
        self.endpoint = endpoint or os.environ.get(
            "SHEPHERD_FLUTE_ENDPOINT", "http://localhost:8765/api/v1"
        )

    async def send_rich(self, ident: str, card: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError("flute 无富形态 · no rich form on flute")

    async def send_text(self, ident: str, text: str) -> dict[str, Any]:
        import httpx

        sender = f"shepherd:{os.environ.get('SHEPHERD_PROFILE', 'muyangren')}"
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"{self.endpoint}/messages/to",
                json={"sender": sender, "target": ident, "content": text, "msg_type": "chat"},
            )
            resp.raise_for_status()
            return resp.json()


def default_transport_factory(target: str) -> DeliveryTransport:
    platform, _ = parse_target(target)
    if platform == "flute":
        return FluteTransport()
    return FeishuTransport()


@dataclass
class DeliveryResult:
    """一次交付的结果：形态 / 降级原因 / 成败（降级不静默）。"""

    ok: bool = False
    target: str = ""
    form: str = "markdown"
    degrade_reason: str = ""
    error: str = ""
    fields: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "target": self.target,
            "form": self.form,
            "degrade_reason": self.degrade_reason,
            "error": self.error,
        }


def build_card(title: str, markdown: str, fields: dict[str, Any], status: str) -> dict[str, Any]:
    """飞书交互卡片（富形态）：状态标识 + 结构化字段 + 正文。"""
    colors = {
        "ok": "green",
        "completed": "green",
        "error": "red",
        "failed": "red",
        "timeout": "red",
        "blocked": "orange",
        "suspended": "orange",
        "cancelled": "grey",
        "escalated": "red",
    }
    elements: list[dict[str, Any]] = []
    if markdown:
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": markdown[:3000]}})
    if fields:
        elements.append({"tag": "hr"})
        elements.append({
            "tag": "div",
            "fields": [
                {
                    "is_short": True,
                    "text": {"tag": "lark_md", "content": f"**{k}**\n{v}"},
                }
                for k, v in list(fields.items())[:10]
            ],
        })
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": colors.get(status, "blue"),
            "title": {"tag": "plain_text", "content": title[:120]},
        },
        "elements": elements or [{"tag": "div", "text": {"tag": "lark_md", "content": title}}],
    }


class ChannelDelivery:
    """通道交付器：按平台适配形态，能力不足时降级为文本且记录原因。

    原先名为 ``CronDelivery``（在 ``cron/delivery.py`` 内）。提取为共享能力后
    ``cron/delivery.py`` 以 ``CronDelivery = ChannelDelivery`` 保持向后兼容，
    行为逐字不变（cron 回归 136 passed 是硬约束）。
    """

    def __init__(self, transport_factory: Callable[[str], DeliveryTransport] | None = None):
        self.transport_factory = transport_factory or default_transport_factory

    async def deliver(
        self,
        target: str,
        *,
        title: str,
        markdown: str,
        fields: dict[str, Any] | None = None,
        status: str = "ok",
    ) -> DeliveryResult:
        fields = fields or {}
        result = DeliveryResult(target=target)
        if not target:
            result.error = "无投递目标 · no delivery target"
            return result

        platform, ident = parse_target(target)
        if not ident:
            result.error = f"投递目标缺少会话标识 · missing target id: {target!r}"
            return result

        try:
            transport = self.transport_factory(target)
        except Exception as exc:  # noqa: BLE001
            result.error = f"投递通道不可用 · transport unavailable: {exc}"[:300]
            return result

        # ① 优先富形态
        if transport.supports_rich:
            try:
                resp = await transport.send_rich(
                    ident, build_card(title, markdown, fields, status)
                )
                result.ok, result.form = True, "card"
                _note_card_trace(
                    target=target, card_id=card_trace.message_id_of(resp),
                    body=f"{title}\n{markdown}", result=card_trace.RESULT_OK,
                )
                return result
            except Exception as exc:  # noqa: BLE001 - 富形态失败 → 降级，不硬失败
                result.degrade_reason = (
                    f"{DEGRADE_PERMISSION}: {exc}" if is_permission_error(exc)
                    else f"{DEGRADE_SEND_FAILED}: {exc}"
                )[:300]
                logger.warning("富形态投递失败，降级为文本 · rich form failed → markdown: %s", exc)
                # 卡片没发出去 ⇒ **留痕**（含原因；消息随后降级发出，信息不丢）
                _note_card_trace(
                    target=target, body=f"{title}\n{markdown}",
                    result=card_trace.RESULT_FALLBACK,
                    reason=result.degrade_reason, form="markdown",
                )
        else:
            result.degrade_reason = f"{DEGRADE_PLATFORM}: {transport.platform}"

        # ② 降级为 Markdown 文本（信息不丢）
        try:
            await transport.send_text(ident, f"{title}\n\n{markdown}"[:15000])
            result.ok, result.form = True, "markdown"
        except Exception as exc:  # noqa: BLE001
            result.error = f"文本投递失败 · markdown send failed: {exc}"[:300]
            logger.warning("降级投递同样失败 · markdown delivery failed: %s", exc)
            if transport.supports_rich:
                # 卡片路径存在、而最终**一条都没送到** ⇒ 必须留痕（绝不静默）
                _note_card_trace(
                    target=target, body=f"{title}\n{markdown}",
                    result=card_trace.RESULT_FAIL,
                    reason=result.degrade_reason or result.error, form="markdown",
                )
        return result
