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

🔴 **形态由平台决定**（用户原则 2026-09-25）::

    上层只表达**意图**（:class:`~shepherd.message_form.RichForm`：“要富形态”、
    “语义状态是什么”、“按钮是什么”），**平台适配器**决定怎么实现 ——
    飞书富形态 = **交互卡片**（:mod:`shepherd.gateway.feishu_card` 渲染），
    其他平台**不一定是卡片**。

⇒ 本模块（**通道协议**层）**不持有**任何卡片 JSON / ``msg_type`` 名字：
   ``send_rich(ident, form)`` 收的是**意图**，渲染在飞书侧完成。

载体侧的统一入口（``Delivery`` / ``deliver``）在 ``shepherd/flow/delivery.py``；
``cron/delivery.py`` 重新导出本模块的符号以保持既有调用点行为不变。

Design: docs/design/scheduling.md, docs/design/gateway.md（出站分层 · 唯一投递层）
"""

from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, cast

from shepherd.gateway import card_trace
from shepherd.gateway.feishu_card import build_card  # noqa: F401 - 兼容再导出（结构在飞书侧）
from shepherd.message_form import RichForm
from shepherd.plugins import registry as plugin_registry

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


# ── 投递分类（#122 · 三阶段状态模型）────────────────────────────
#
# 「ok / 不 ok」表达不了「平台收下了但没回执」「请求发出后超时不知道到没到」。
# 三分类（+ confirmed）：
#   accepted  平台明确接受并返回 message_id（飞书上限 = provider_accepted）
#   confirmed 仅通道声明回执能力且响应带确认标记
#   rejected  确定的未发出/被拒（目标非法、凭据缺失、可判定的 4xx）
#   unknown   请求已发出后结果不可判定（超时、响应前断开、5xx）
# 铁律：**宁可 unknown，不冒充 failed**（unknown 误当 failed 会导致重复打扰）。
KIND_ACCEPTED = "accepted"
KIND_CONFIRMED = "confirmed"
KIND_REJECTED = "rejected"
KIND_UNKNOWN = "unknown"

# 明确的拒绝特征（文案面）：出现即「没发出去」
_REJECT_MARKERS = (
    "permission",
    "forbidden",
    "access denied",
    "invalid",
    "not allowed",
    "no delivery target",
    "missing target id",
    "transport unavailable",
    "credential",
    "no external target",
    "缺少",
    "不可用",
    "权限",
    "凭证",
)


def _is_unknown_error(exc: BaseException) -> bool:
    """异常是否属于「结果不可判定」（超时 / 断开 / 5xx / 连接类）。"""
    for mod_name in ("httpx",):
        mod = None
        try:
            import importlib

            mod = importlib.import_module(mod_name)
        except Exception:  # noqa: BLE001 - 可选依赖
            mod = None
        if mod is not None:
            timeout_cls = getattr(mod, "TimeoutException", None)
            transport_cls = getattr(mod, "TransportError", None)
            if timeout_cls is not None and isinstance(exc, timeout_cls):
                return True
            if transport_cls is not None and isinstance(exc, transport_cls):
                return True
            status_cls = getattr(mod, "HTTPStatusError", None)
            if status_cls is not None and isinstance(exc, status_cls):
                try:
                    return int(getattr(getattr(exc, "response", None), "status_code", 0)) >= 500
                except Exception:  # noqa: BLE001
                    return True
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    text = str(exc).lower()
    if any(m in text for m in ("timeout", "timed out", "connection reset", "broken pipe",
                               "remote end closed", "connection aborted", "temporarily unavailable")):
        return True
    # 异常链里任一环属于 unknown ⇒ 整体 unknown
    nxt = exc.__cause__ or exc.__context__
    if nxt is not None and nxt is not exc:
        return _is_unknown_error(nxt)
    return False


def classify_send_error(exc: BaseException) -> str:
    """发送异常 → 投递分类（``rejected`` / ``unknown``）。

    - 超时 / 连接断开 / 5xx ⇒ ``unknown``（请求可能已到达平台）
    - 明确的拒绝文案 / 飞书返回 code != 0 ⇒ ``rejected``
    - 其余无法判定的情况偏保守 ⇒ ``unknown``（宁可 unknown，不冒充 failed）
    """
    if _is_unknown_error(exc):
        return KIND_UNKNOWN
    text = str(exc).lower()
    if "feishu" in text and "code" in text:
        return KIND_REJECTED
    if any(m in text for m in _REJECT_MARKERS):
        return KIND_REJECTED
    return KIND_UNKNOWN


def _receipt_confirmed(transport: Any, resp: Any) -> bool:
    """是否拿到「已确认送达」回执 —— 仅通道声明 ``supports_receipt`` 才可能为真。

    飞书普通消息没有回执 ⇒ ``FeishuTransport.supports_receipt = False`` ⇒ 恒 False。
    """
    if not bool(getattr(transport, "supports_receipt", False)):
        return False
    if resp is None:
        return False
    if isinstance(resp, dict):
        for key in ("confirmed", "delivered", "receipt"):
            val = resp.get(key)
            if val is True:
                return True
            if isinstance(val, dict) and str(val.get("status") or "").lower() in (
                "delivered", "confirmed",
            ):
                return True
        return False
    return bool(getattr(resp, "confirmed", False) or getattr(resp, "delivered", False))


def _idem_kwargs(transport: Any, method: str, key: str) -> dict[str, Any]:
    """若通道方法接受 ``idempotency_key`` 则透传；否则返回空（能力记在结果里）。"""
    if not key:
        return {}
    fn = getattr(transport, method, None)
    if fn is None:
        return {}
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return {}
    if "idempotency_key" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    ):
        return {"idempotency_key": key}
    return {}


def _mark_accepted(result: "DeliveryResult", transport: Any, resp: Any) -> None:
    """成功响应 → 记 ``provider_message_id`` / ``confirmed`` / ``error_kind``。"""
    if not result.ok:
        return
    mid = ""
    try:
        mid = str(card_trace.message_id_of(resp) or "")
    except Exception:  # noqa: BLE001 - 响应结构异常不影响成功判定
        mid = ""
    result.provider_message_id = mid
    confirmed = _receipt_confirmed(transport, resp)
    result.confirmed = confirmed
    result.error_kind = KIND_CONFIRMED if confirmed else KIND_ACCEPTED


def parse_target(target: str) -> tuple[str, str]:
    """拆解投递目标 → ``(platform, id)``；无前缀视为飞书会话 id。"""
    raw = (target or "").strip()
    if ":" in raw:
        platform, _, ident = raw.partition(":")
        return platform.strip().lower(), ident.strip()
    return "feishu", raw


# ── 平台通道（§十 10.2）────────────────────────────────────────


class DeliveryTransport(Protocol):
    """平台投递通道：富形态 + 降级形态。

    ``send_rich`` 收的是**意图**（:class:`~shepherd.message_form.RichForm`）——
    「要富形态」，**平台自己决定实现成什么**（飞书 = 交互卡片；其他平台不一定）；
    历史调用方传已渲染好的 dict 也照样透传（见
    :func:`shepherd.gateway.feishu_card.render_rich`）。
    """

    platform: str
    supports_rich: bool
    #: 通道是否提供「已确认送达」回执（飞书普通消息 = False ⇒ 上限只是 accepted）
    supports_receipt: bool

    async def send_rich(self, ident: str, form: Any) -> dict[str, Any]: ...

    async def send_text(self, ident: str, text: str) -> dict[str, Any]: ...


class FeishuTransport:
    """飞书通道：富形态 = 交互卡片；降级形态 = 文本消息。

    卡片 JSON 的渲染**不在本模块**（通道协议层不持平台特有知识）——
    交给 :func:`shepherd.gateway.feishu_card.render_rich`（飞书侧唯一渲染点）。

    ``credentials``（可选）= 归属化投递接缝：由 :meth:`for_owner` 从**归属 profile**
    的凭据解析出来（``feishu_credentials.resolve_owner_credentials``），随每次
    富形态（卡片）/ 降级形态（文本）出站一起传给 ``feishu.send_*`` —— **不改进程级
    ``os.environ``**（同进程并发投递不会串 bot）。``None`` ⇒ 读进程环境（历史口径）。
    """

    platform = "feishu"
    supports_rich = True
    #: 飞书普通消息 / 卡片都**没有**送达回执 ⇒ 可确认的上限 = provider_accepted
    supports_receipt = False

    def __init__(self, credentials: object | None = None):
        self.credentials = credentials

    def for_owner(self, owner: str) -> FeishuTransport:
        """按归属 profile 解析凭据 → 新的通道（不改自身，不改进程环境）。

        Raises:
            CredentialError: 归属 profile 没有可用凭据（明确失败，不回退到执行进程
                的 bot —— 那正是 #302 wrong-bot 400 的根因）。
        """
        from ..feishu_credentials import resolve_owner_credentials

        return FeishuTransport(credentials=resolve_owner_credentials(owner))

    async def send_rich(self, ident: str, form: Any) -> dict[str, Any]:
        from ..feishu import send_interactive_card
        from .feishu_card import render_rich

        return await send_interactive_card(
            ident, render_rich(form), credentials=self.credentials
        )

    async def send_rich_reply(
        self, ident: str, form: Any, reply_to: str
    ) -> dict[str, Any]:
        """富形态按话题回复；回复失败回落到普通卡片发送（消息不丢）。"""
        from ..feishu import FeishuError, reply_interactive_card, send_interactive_card
        from .feishu_card import render_rich

        card = render_rich(form)
        try:
            return await reply_interactive_card(
                reply_to, card, credentials=self.credentials
            )
        except FeishuError:
            return await send_interactive_card(
                ident, card, credentials=self.credentials
            )

    async def send_text(self, ident: str, text: str) -> dict[str, Any]:
        from ..feishu import send_message

        return await send_message(ident, text, credentials=self.credentials)


def default_transport_factory(target: str) -> DeliveryTransport:
    """按平台选通道 —— **查表 + 老路径兜底**。

    先问注册表（平台插件登记的通道工厂）；**未登记**、或注册表**加载失败** ⇒
    ERROR 留痕 + 原样走下面的硬编码分支 —— 兜底分支**逐字保留**，因此「插件清单
    损坏 / 插件目录为空 / 注册表还没被用起来」三种情况下，出站选道都与改动前一致。

    🔴 F1（S2 复核发现，本卡修）：注册表发现过程会抛 :class:`PluginLoadError`
    （插件导入失败 / ``plugin.yaml`` 坏）—— 只捕获 ``UnregisteredPlatformError``
    会让异常**逃出本函数** ⇒ 一个插件清单的 YAML 错误就打掉**全平台**出站选道
    （含飞书人类回复）。改动前本函数**永不抛异常**，所以这里同时捕获并降级为
    「ERROR 日志 + 老路径」，绝不静默、绝不改道。

    🔴 登记侧只提供**通道工厂**，不提供直发句柄：出站仍必须经由投递层
    （``DeliveryEngine`` 是唯一出口）。
    """
    platform, _ = parse_target(target)
    try:
        entry = plugin_registry.get_platform(platform)
    except plugin_registry.PluginLoadError as exc:
        # 不静默：注册表坏了要能在日志里看见，且**不得**因此改变选道结果。
        logger.error(
            "平台插件加载失败，回落老路径选通道 · plugin load failed, falling back to legacy: %s",
            exc,
        )
    except plugin_registry.UnregisteredPlatformError:
        pass
    else:
        return entry.transport_factory()
    # ── 老路径兜底（逐字保留：尚未迁移的平台 + 注册表不可用时的生线索）──────
    if platform == "flute":
        # 牧笛通道已随本卡搬进插件目录（``plugins/platforms/flute/transport.py``）；
        # 注册表整体不可用时仍按老路径给出**牧笛**通道 —— 绝不改道（把牧笛会话 id
        # 交给飞书发送接口就是 400 ``invalid receive_id`` 事故）。延迟导入：正常
        # 路径（走注册表）不必付插件包的导入成本。
        from shepherd.plugins.platforms.flute.transport import FluteTransport

        return FluteTransport()
    return FeishuTransport()


@dataclass
class DeliveryResult:
    """一次交付的结果：形态 / 降级原因 / 成败（降级不静默）。

    #122 追加的投递分类字段（增量，默认值保持旧行为）：

    - ``provider_message_id``：平台 API 明确接受并返回的消息 id（飞书 = ``message_id``）。
      有 id 只说明**平台收下了**（``provider_accepted``），不宣称「已送达」。
    - ``confirmed``：仅当通道声明回执能力（``supports_receipt = True``）且响应里带
      确认标记时为真 —— 飞书普通消息**没有**回执，永远为 False。
    - ``error_kind``：``accepted`` / ``confirmed`` / ``rejected`` / ``unknown``。
      ``rejected`` = 确定的未发出（目标非法 / 凭据缺失 / 可判定的 4xx）；
      ``unknown`` = 请求已发出后结果不可判定（超时 / 响应前断开 / 5xx）。
      **宁可 unknown，不冒充 failed**。
    """

    ok: bool = False
    target: str = ""
    form: str = "markdown"
    degrade_reason: str = ""
    error: str = ""
    fields: dict[str, Any] = field(default_factory=dict)
    provider_message_id: str = ""
    confirmed: bool = False
    error_kind: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "target": self.target,
            "form": self.form,
            "degrade_reason": self.degrade_reason,
            "error": self.error,
            "provider_message_id": self.provider_message_id,
            "confirmed": self.confirmed,
            "error_kind": self.error_kind,
        }


class ChannelDelivery:
    """通道交付器：按平台适配形态，能力不足时降级为文本且记录原因。

    原先名为 ``CronDelivery``（在 ``cron/delivery.py`` 内）。提取为共享能力后
    ``cron/delivery.py`` 以 ``CronDelivery = ChannelDelivery`` 保持向后兼容，
    行为逐字不变（cron 回归 136 passed 是硬约束）。

    🔴 形态**不由本层拼装**：``deliver`` 只把**意图**（:class:`RichForm`：标题 /
    正文 / 字段 / 语义状态）交给通道，**由平台决定**渲染成什么（飞书 =
    :func:`shepherd.gateway.feishu_card.render_rich` 的交互卡片）——
    「我们所有的往飞书发的途径，必须是统一的」（用户原则 2026-09-25）。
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
        form: Any | None = None,
        reply_to: str = "",
        owner: str = "",
        idempotency_key: str = "",
    ) -> DeliveryResult:
        """按目标投递一次。

        ``idempotency_key``（#122）：稳定幂等键（cron = ``cron-delivery:<run_id>:<target>``）。
        通道签名接受 ``idempotency_key`` 就透传（平台侧 uuid / client_token）；不接受则
        把能力记在 ``result.fields["idempotency"] = "local_only"``，只依赖本地 attempt 闸门。
        """
        fields = fields or {}
        result = DeliveryResult(target=target)
        # 提前返回的三种情况都是「确定没发出去」⇒ rejected
        result.error_kind = KIND_REJECTED
        if not target:
            result.error = "无投递目标 · no delivery target"
            return result

        platform, ident = parse_target(target)
        if not ident:
            result.error = f"投递目标缺少会话标识 · missing target id: {target!r}"
            return result

        try:
            transport: DeliveryTransport = self.transport_factory(target)
            # 归属化投递接缝（#302 wrong-bot）：owner 非空且通道支持 ``for_owner`` ⇒
            # 用**归属 profile 自己**的凭据构造通道（卡片 + 降级文本两条路径都覆盖）。
            # 通道不支持 / owner 为空 ⇒ 行为与历史一致（自定义替身通道不受影响）。
            binder = getattr(transport, "for_owner", None)
            if owner and callable(binder):
                transport = cast(DeliveryTransport, binder(owner))
        except Exception as exc:  # noqa: BLE001
            result.error = f"投递通道不可用 · transport unavailable: {exc}"[:300]
            return result

        # 幂等键透传能力（#122）：通道签名接受就透传，否则记 local_only（只靠本地 attempt 闸门）
        if idempotency_key:
            supported = bool(
                _idem_kwargs(transport, "send_text", idempotency_key)
                or _idem_kwargs(transport, "send_rich", idempotency_key)
            )
            result.fields["idempotency"] = "supported" if supported else "local_only"

        # 富形态**意图**（平台无关）—— 渲染由平台侧完成（飞书 = 交互卡片）。
        # 调用方可传已完成语义化的 form（生命周期卡）；否则按交付字段现拼一个。
        if form is None:
            form = RichForm(title=title, body=markdown, fields=fields, status=status)

        # ① 优先富形态
        if transport.supports_rich:
            try:
                if reply_to and hasattr(transport, "send_rich_reply"):
                    resp = await transport.send_rich_reply(ident, form, reply_to)
                else:
                    resp = await transport.send_rich(
                        ident, form, **_idem_kwargs(transport, "send_rich", idempotency_key)
                    )
                result.ok, result.form = True, "card"
                _mark_accepted(result, transport, resp)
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
            resp = await transport.send_text(
                ident, f"{title}\n\n{markdown}"[:15000],
                **_idem_kwargs(transport, "send_text", idempotency_key),
            )
            result.ok, result.form = True, "markdown"
            _mark_accepted(result, transport, resp)
        except Exception as exc:  # noqa: BLE001
            result.error = f"文本投递失败 · markdown send failed: {exc}"[:300]
            # 分类：明确拒绝 ⇒ rejected；超时/断开/5xx ⇒ unknown（宁可 unknown 不冒充 failed）
            result.error_kind = classify_send_error(exc)
            logger.warning("降级投递同样失败 · markdown delivery failed: %s", exc)
            if transport.supports_rich:
                # 卡片路径存在、而最终**一条都没送到** ⇒ 必须留痕（绝不静默）
                _note_card_trace(
                    target=target, body=f"{title}\n{markdown}",
                    result=card_trace.RESULT_FAIL,
                    reason=result.degrade_reason or result.error, form="markdown",
                )
        return result
