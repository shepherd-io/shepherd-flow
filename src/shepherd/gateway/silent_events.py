"""未实现的平台事件 ⇒ 静默忽略 · Silent ignore for unimplemented platform events

问题（F7 · 2026-09-24 实测）· Why:

  飞书 App 后台默认订阅了若干**本网关并不处理**的事件
  （``im.chat.access_event.bot_p2p_chat_entered_v1`` /
  ``im.message.message_read_v1`` /
  ``im.message.reaction.created_v1`` / ``im.message.reaction.deleted_v1`` …）。
  lark_oapi 的 WS 长连接客户端收到
  **未注册处理器**的事件时，走 ``dispatcher_handler`` 的
  ``do_without_validation()``（新版为 ``_do_without_validation()``）⇒ 抛
  ``EventException("processor not found, type: …")``
  ⇒ ``ws/client.py`` 以 ``logger.error("handle message failed …")`` 收尾。

  ⇒ 日志被 ERROR 刷屏（实测某实例 1220 条），**真问题被淹没** ——
    这正是「噪声把信号吃掉」的那类故障。

⇒ 本层只做**加**法 · Additive only:

  给**配置清单里显式声明**的事件类型挂一个静默接收器（真的解析事件正文，
  只是**什么都不做**）。

  - 清单**外**的事件 ⇒ 行为**逐字不变**（照旧 ERROR）—— 本层**不掩盖真问题**；
  - 总开关关掉 / 整个模块摘除 ⇒ 回到**接线前**（全部照旧 ERROR）。

判据是**清单**，不是猜测 · The judgement is a list, not a guess:

  「哪些事件可以静默」是**部署事实**（取决于飞书 App 后台订阅了哪些事件），
  所以它是**配置**（:data:`CONFIG_TYPES`），不是代码里的字面量。
  ⚠️ 清单里写错一个类型名 ⇒ 那类事件继续 ERROR（**方向安全**：
     错成「不静默」只是吵，错成「静默了该处理的事件」才会丢消息 ——
     而静默层只对**显式列出的**类型生效，且**已有真实处理器时绝不覆盖**）。

失败语义 · Fail-open:

  配置读不到 / 挂载失败 / handler 结构不符 ⇒ **回落到接线前**（ERROR 照旧）——
  「静默层坏了」绝不等于「事件被吞了」。

Design: ``docs/design/message-reliability.md`` 附录 §三 · F7
"""

from __future__ import annotations

import logging
from typing import Any, Sequence

logger = logging.getLogger(__name__)

# ── 配置（默认值**只**写在 config_loader.DEFAULT_CONFIG）────────────────
#: 总开关（关 ⇒ 整层摘除，回到接线前）
CONFIG_FLAG = "gateway.silent_events.enabled"
#: 静默清单（事件类型名，不带 ``p2.`` 前缀）
CONFIG_TYPES = "gateway.silent_events.types"

#: 兜底默认清单 —— **只在配置整个读不到时**用；单一真源在
#: ``config_loader.DEFAULT_CONFIG``（这里的字面量不是第二条真源）。
_FALLBACK_TYPES: tuple[str, ...] = (
    "im.chat.access_event.bot_p2p_chat_entered_v1",
    "im.message.message_read_v1",
    "im.message.reaction.created_v1",
    "im.message.reaction.deleted_v1",
)

#: lark_oapi 事件分发用的键前缀（``<schema>.<event_type>``，schema 恒为 p2）
EVENT_KEY_PREFIX = "p2."


class SilentEventData:
    """事件正文的无字段载体 —— 本层**不消费**任何字段。

    lark_oapi 的 ``JSON.unmarshal(str, cls)`` 就是 ``cls(dict)``，
    所以这里只需要一个能吃掉 dict 的壳。
    """

    __slots__ = ("raw",)

    def __init__(self, raw: Any = None) -> None:
        self.raw = raw


class SilentEventProcessor:
    """静默接收器：与真实处理器同形（``type()`` / ``do()``），但 ``do()`` 不做事。

    形态必须与 lark_oapi 的 ``IEventProcessor`` 一致 —— 分发器会调用
    ``processor.type()`` 反序列化、再调 ``processor.do(data)``。
    """

    __slots__ = ("event_type",)

    def __init__(self, event_type: str) -> None:
        self.event_type = event_type

    def type(self):  # noqa: A003 - 与 lark_oapi 处理器接口同名
        return SilentEventData

    def do(self, data: Any) -> None:  # noqa: ARG002 - 静默：刻意不做事
        return None

    def __repr__(self) -> str:  # pragma: no cover - 仅用于排错
        return f"<SilentEventProcessor {self.event_type}>"


def enabled(agent: str = "") -> bool:
    """静默层是否启用（现读，不缓存）。

    Args:
        agent: 空 = 实例层（全局默认）；非空 = 实例层 + 该 Profile 覆盖
            ⇒ **可按本体灰度**。

    Returns:
        生效的布尔值。读取失败 ⇒ ``False``（**回落到接线前**：照旧 ERROR，
        而不是「开关坏了就把事件吞了」）。
    """
    try:
        from shepherd.config_loader import load_feature_flag

        return bool(load_feature_flag(CONFIG_FLAG, agent=agent or ""))
    except Exception as exc:  # noqa: BLE001 - 开关读取绝不拖垮网关启动
        logger.warning(
            "静默事件开关读取失败（%s agent=%s）⇒ 按「关」处理（照旧 ERROR）: %s",
            CONFIG_FLAG, agent or "-", exc,
        )
        return False


def silent_types(agent: str = "") -> tuple[str, ...]:
    """生效的静默清单（事件类型名，已去重、已剔空）。

    读取失败 / 值非法（不是字符串序列）⇒ 回落 :data:`_FALLBACK_TYPES`。
    """
    try:
        from shepherd.config_loader import load_config_value

        raw = load_config_value(CONFIG_TYPES, agent=agent or "")
    except Exception as exc:  # noqa: BLE001 - 清单坏了不拖垮网关
        logger.warning(
            "静默事件清单读取失败（%s agent=%s）⇒ 用兜底清单: %s",
            CONFIG_TYPES, agent or "-", exc,
        )
        raw = list(_FALLBACK_TYPES)

    return _normalize_types(raw)


def _normalize_types(raw: Any) -> tuple[str, ...]:
    """把配置值收成「去重、去空、去前缀」的类型名元组。

    只接受**字符串 / 字符串序列**（``list`` / ``tuple`` / ``set``）；
    ``dict`` / 数字 / ``None`` 等一律视为非法 ⇒ 回落 :data:`_FALLBACK_TYPES`。
    """
    if isinstance(raw, str):
        raw = [line for line in raw.replace(",", "\n").splitlines()]
    if isinstance(raw, dict) or not isinstance(raw, (list, tuple, set, frozenset)):
        return _FALLBACK_TYPES

    out: list[str] = []
    for item in raw:
        name = str(item or "").strip()
        if name.startswith(EVENT_KEY_PREFIX):
            name = name[len(EVENT_KEY_PREFIX):]
        if name and name not in out:
            out.append(name)
    return tuple(out)


def install(handler: Any, agent: str = "") -> list[str]:
    """给未实现的事件类型挂静默接收器；返回**本次真正挂上**的类型清单。

    幂等：真实处理器已存在（``p2.<type>`` 已在 ``_processorMap`` 里）⇒
    **绝不覆盖**（先注册者赢 —— 真实处理器永远优先于静默层）。

    Args:
        handler: ``lark_oapi`` 的 ``EventDispatcherHandler`` 实例。
        agent: Profile 名（用于灰度覆盖），空 = 实例层。

    Returns:
        本次挂上的类型名列表。未启用 / 失败 ⇒ ``[]``（= 接线前行为）。
    """
    try:
        if not enabled(agent):
            return []

        processor_map = getattr(handler, "_processorMap", None)
        if not isinstance(processor_map, dict):
            logger.warning(
                "静默事件接线失败：handler 无可用的 _processorMap（跳过，照旧 ERROR）"
            )
            return []

        installed: list[str] = []
        for event_type in silent_types(agent):
            key = f"{EVENT_KEY_PREFIX}{event_type}"
            if key in processor_map:
                # 已有真实处理器（或已挂过静默器）⇒ 不覆盖
                continue
            processor_map[key] = SilentEventProcessor(event_type)
            installed.append(event_type)
        return installed
    except Exception as exc:  # noqa: BLE001 - 接线失败只降级，绝不让网关起不来
        logger.warning("静默事件接线失败（照旧 ERROR）: %s", exc)
        return []


def describe(installed: Sequence[str]) -> str:
    """给人看的一行摘要（启动横幅用）。"""
    return "、".join(installed) if installed else "关"
