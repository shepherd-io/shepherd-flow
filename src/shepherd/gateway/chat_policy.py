"""群聊/私聊行为开关 · Chat policy — single resolver for chat behaviour.

一个地方解析、运行期只读（Hermes 式 ``require_mention`` / ``group_rules`` /
``thread_sessions_per_user`` 的形状）。**禁止**在各处散读 env / YAML：散读的
结果是同一个开关有两个真相（改一处生效、另一处不生效）。

配置形状（profile.yaml）::

    gateway:
      chat:
        dm:
          enabled: true
          show_tool_progress: true
        group:
          enabled: true
          require_mention: true            # 群聊是否必须**直接** @bot
          at_all_counts_as_mention: false  # 仅 @所有人 不算；@all + @bot 仍算
          ignore_stickers: true            # sticker / emotion 不响应
          show_tool_progress: false        # 群聊不输出工具进度 / 心跳
          reply_in_thread: true            # 回复进话题（无话题则开一个）
          session_scope: topic             # topic | chat
          max_concurrency: 2               # 跨话题并发上限；同话题始终串行
          rules:
            oc_personal_group:             # 单群覆盖（只覆盖写到的键）
              require_mention: false
              show_tool_progress: true

解析优先级（first **non-None** wins，照 Hermes 口径）::

    1. gateway.chat.group.rules.<chat_id>.<key>
    2. gateway.chat.group.<key>
    3. DEFAULT_CONFIG 的安全默认值

``dm`` 只读 ``gateway.chat.dm``，**不受** ``group.rules`` 影响。

语义约束::

    · 布尔键「未设置 = 继承」，不用 ``False`` 冒充「没配」（``None`` 才是没配）。
    · 非法值 fail-safe：``require_mention`` 非法 ⇒ ``True``（安全侧：更严）；
      ``max_concurrency`` 越界 ⇒ 夹到 1..4；未知键 ⇒ warning 后忽略。
    · ``session_scope: topic`` ⇒ ``topic_id = thread_id 的根 / 本条 message_id``；
      ``chat`` ⇒ 整群一个会话。``reply_in_thread`` 与它**独立**（可以
      「进话题但共享会话」），默认一起开。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)

#: 安全默认值（缺省配置 = 群聊 mention-only / 无工具进度 / 进话题 / topic 会话 / 并发 2）
DEFAULT_CONFIG: dict[str, dict[str, Any]] = {
    "dm": {
        "enabled": True,
        "show_tool_progress": True,
    },
    "group": {
        "enabled": True,
        "require_mention": True,
        "at_all_counts_as_mention": False,
        "ignore_stickers": True,
        "show_tool_progress": False,
        "reply_in_thread": True,
        "session_scope": "topic",
        "max_concurrency": 2,
    },
}

#: 已知键（其余键 warning 后忽略 —— 打错字要能看见，但不能炸启动）
_KNOWN_KEYS: dict[str, frozenset[str]] = {
    "dm": frozenset({"enabled", "show_tool_progress"}),
    "group": frozenset(
        {
            "enabled",
            "require_mention",
            "at_all_counts_as_mention",
            "ignore_stickers",
            "show_tool_progress",
            "reply_in_thread",
            "session_scope",
            "max_concurrency",
            "rules",
        }
    ),
}

_TRUTHY = {"1", "true", "yes", "on", "y", "t"}
_FALSY = {"0", "false", "no", "off", "n", "f", ""}

_MIN_CONCURRENCY = 1
_MAX_CONCURRENCY = 4


@dataclass(frozen=True)
class ChatPolicy:
    """一个对话（某个群 / 私聊）的**生效**行为开关 · Effective policy for one chat."""

    chat_type: str = "dm"
    chat_id: str = ""
    enabled: bool = True
    require_mention: bool = True
    at_all_counts_as_mention: bool = False
    ignore_stickers: bool = True
    show_tool_progress: bool = False
    reply_in_thread: bool = True
    session_scope: str = "topic"
    max_concurrency: int = 2
    source: str = "default"
    """``rule`` / ``group`` / ``default`` —— 只用于排错（哪个层级定的）。"""

    @property
    def is_group(self) -> bool:
        return self.chat_type == "group"

    def as_dict(self) -> dict[str, Any]:
        """JSON 友好快照（状态页 / 排错）· JSON-friendly snapshot."""
        return {
            "chat_type": self.chat_type,
            "chat_id": self.chat_id,
            "enabled": self.enabled,
            "require_mention": self.require_mention,
            "at_all_counts_as_mention": self.at_all_counts_as_mention,
            "ignore_stickers": self.ignore_stickers,
            "show_tool_progress": self.show_tool_progress,
            "reply_in_thread": self.reply_in_thread,
            "session_scope": self.session_scope,
            "max_concurrency": self.max_concurrency,
            "source": self.source,
        }


# ── 配置装载 · Configure ────────────────────────────────────────────

_CONFIG: dict[str, Any] = {}
_CACHE: dict[tuple[str, str], ChatPolicy] = {}
_WARNED_KEYS: set[str] = set()


def configure(section: Optional[Mapping[str, Any]]) -> None:
    """装载 ``gateway.chat`` 段（启动时一次）· Load the ``gateway.chat`` section once.

    之后 ``for_chat`` 只读快照 —— 运行期不再碰 YAML（热路径不为一个开关读磁盘）。
    """
    global _CONFIG
    if isinstance(section, Mapping):
        _CONFIG = dict(section)
    else:
        _CONFIG = {}
    _CACHE.clear()


def configure_from_profile(profile_config: Optional[Mapping[str, Any]]) -> None:
    """从整份 profile 配置取 ``gateway.chat``（容忍 ``chat`` 直接挂在顶层）."""
    cfg = profile_config if isinstance(profile_config, Mapping) else {}
    gateway_raw = cfg.get("gateway")
    gateway_section = gateway_raw if isinstance(gateway_raw, Mapping) else {}
    section = gateway_section.get("chat")
    if not isinstance(section, Mapping):
        section = cfg.get("chat")
    configure(section if isinstance(section, Mapping) else None)


def reset() -> None:
    """恢复缺省（测试隔离 / 重新装载前）· Reset to built-in defaults."""
    global _CONFIG
    _CONFIG = {}
    _CACHE.clear()
    _WARNED_KEYS.clear()


def raw_config() -> dict[str, Any]:
    """当前装载的原始段（只读快照，排错用）· Loaded raw section."""
    return dict(_CONFIG)


# ── 取值与强转 · Value coercion ─────────────────────────────────────


def _as_bool(value: Any, default: bool) -> bool:
    """布尔强转（非法值 ⇒ ``default``）· Coerce to bool, fail-safe."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        token = value.strip().lower()
        if token in _TRUTHY:
            return True
        if token in _FALSY and token != "":
            return False
    return default


def _as_concurrency(value: Any, default: int = 2) -> int:
    """整数强转 + 夹到 1..4（跨话题硬上限）· Coerce + clamp to 1..4."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(_MIN_CONCURRENCY, min(_MAX_CONCURRENCY, number))


def _as_scope(value: Any, default: str = "topic") -> str:
    token = str(value or "").strip().lower()
    return token if token in {"topic", "chat"} else default


def _warn_unknown(chat_type: str, keys: Mapping[str, Any]) -> None:
    for key in keys:
        if key in _KNOWN_KEYS[chat_type] or key in _WARNED_KEYS:
            continue
        _WARNED_KEYS.add(key)
        logger.warning(
            "chat policy: 未知键 gateway.chat.%s.%s 已忽略（已知：%s）",
            chat_type,
            key,
            ", ".join(sorted(_KNOWN_KEYS[chat_type])),
        )


def _pick_chained(
    chain: list[tuple[str, Mapping[str, Any]]], key: str, default: Any
) -> tuple[Any, str]:
    """按优先级取第一个**非 None** 的值，并告知来自哪一层."""
    for layer, mapping in chain:
        if not isinstance(mapping, Mapping):
            continue
        if key in mapping and mapping[key] is not None:
            return mapping[key], layer
    return default, "default"


def for_chat(chat_type: str, chat_id: str = "") -> ChatPolicy:
    """取某个对话的生效配置（缓存；启动后不变）· Effective policy for one chat.

    Args:
        chat_type: ``"group"`` / ``"dm"``（其他值按 ``dm`` 处理：非群聊都没有群语义）。
        chat_id: 群 id（单群覆盖要用）；私聊可留空。

    Returns:
        :class:`ChatPolicy`（frozen，可安全跨线程共享）。
    """
    kind = "group" if str(chat_type or "").strip().lower() == "group" else "dm"
    cid = str(chat_id or "").strip() if kind == "group" else ""
    cache_key = (kind, cid)
    hit = _CACHE.get(cache_key)
    if hit is not None:
        return hit

    defaults = DEFAULT_CONFIG[kind]
    section = _CONFIG.get(kind) if isinstance(_CONFIG.get(kind), Mapping) else {}
    _warn_unknown(kind, section or {})

    chain: list[tuple[str, Mapping[str, Any]]] = []
    if kind == "group" and cid:
        rules = (section or {}).get("rules")
        rule = rules.get(cid) if isinstance(rules, Mapping) else None
        if isinstance(rule, Mapping):
            _warn_unknown(kind, rule)
            chain.append(("rule", rule))
    chain.append((kind, section or {}))

    def _get(key: str) -> tuple[Any, str]:
        return _pick_chained(chain, key, defaults.get(key))

    enabled_raw, enabled_src = _get("enabled")
    policy = ChatPolicy(
        chat_type=kind,
        chat_id=cid,
        enabled=_as_bool(enabled_raw, bool(defaults["enabled"])),
        # 群聊专属开关（dm 用默认值占位，保证调用方可以无分支读）
        require_mention=_as_bool(_get("require_mention")[0], True),
        at_all_counts_as_mention=_as_bool(
            _get("at_all_counts_as_mention")[0], False
        ),
        ignore_stickers=_as_bool(_get("ignore_stickers")[0], True),
        show_tool_progress=_as_bool(
            _get("show_tool_progress")[0], bool(defaults["show_tool_progress"])
        ),
        reply_in_thread=_as_bool(_get("reply_in_thread")[0], True),
        session_scope=_as_scope(_get("session_scope")[0], "topic"),
        max_concurrency=_as_concurrency(
            _get("max_concurrency")[0], int(defaults.get("max_concurrency", 2))
        ),
        source=("rule" if len(chain) > 1 else ("group" if section else "default")),
    )
    _CACHE[cache_key] = policy
    return policy


def describe(chat_id: str = "") -> dict[str, Any]:
    """状态页快照 · Snapshot for the status page."""
    return {
        "dm": for_chat("dm").as_dict(),
        "group_default": for_chat("group").as_dict(),
        **({"group": for_chat("group", chat_id).as_dict()} if chat_id else {}),
    }
