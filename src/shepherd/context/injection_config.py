"""记忆注入数量配置解析 · Memory injection limits resolution.

唯一真源是 ``config_loader.DEFAULT_CONFIG["memory"]["injection"]``（6 个正整数键）：
``short_term`` / ``decay`` / ``shared_long_term`` / ``own_long_term`` /
``group_user`` / ``group_agent``。本模块只做两件事：

1. 从一份**已合并的配置**（L0–L4 由现有 loaders 完成）里取 ``memory.injection``；
2. 校验每个值都是正整数（``bool`` 不算整数），非法值 ``raise ValueError``。

🔴 为什么不做第二份默认值：默认数字只写在 ``DEFAULT_CONFIG``；这里的
   ``config is None`` 分支直接读它，代码里不出现任何数量字面量。

消费方：``context/builder.py``（构造期拿一份已解析的 limits 交给
``MemoryInjector`` / ``GroupAwareInjector``）；三个构造点在进程启动期
（或每次构建时）各调一次 ``resolve_injection_limits(merged_config)``。

Design: docs/design/memory-write-channel.md §5.1
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..config_loader import DEFAULT_CONFIG

#: 六个配置键的短名（同时也是点分路径的末段）· Short names of the six keys.
INJECTION_KEYS: tuple[str, ...] = (
    "short_term",
    "decay",
    "shared_long_term",
    "own_long_term",
    "group_user",
    "group_agent",
)


@dataclass(frozen=True)
class MemoryInjectionLimits:
    """一次解析后的注入上限（构造期快照，改配置需重启网关/网页端）。"""

    short_term: int
    decay: int
    shared_long_term: int
    own_long_term: int
    group_user: int
    group_agent: int


def _injection_block(cfg: Mapping[str, Any]) -> Mapping[str, Any]:
    """``cfg["memory"]["injection"]`` 子树 · The ``memory.injection`` subtree.

    🔴 有意写成「单参数 ⇒ 返回某配置子树」的形态：配置事实表的消费者扫描
    （``config_consumers._find_selectors``）靠它把 ``block.get("short_term")``
    解析回 ``memory.injection.short_term``。改成 ``_at(cfg, ...)`` 会让扫描看不见。
    """
    return (cfg.get("memory") or {}).get("injection") or {}


def require_positive_int(key: str, value: Any) -> int:
    """校验 ``memory.injection.<key>``：必须是正整数（``bool`` 不算整数）。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(
            f"memory.injection.{key} must be a positive integer, got {value!r}"
        )
    return value


def resolve_injection_limits(
    config: Mapping[str, Any] | None = None,
) -> MemoryInjectionLimits:
    """从合并配置解析注入上限；``config is None`` ⇒ 用内置默认（L0）。

    Raises:
        ValueError: 任一键缺失或不是正整数（不静默回退到某个默认值 ——
            配错了就是配错了，由调用方决定怎么处理）。
    """
    block = _injection_block(DEFAULT_CONFIG if config is None else config)
    return MemoryInjectionLimits(
        short_term=require_positive_int("short_term", block.get("short_term")),
        decay=require_positive_int("decay", block.get("decay")),
        shared_long_term=require_positive_int(
            "shared_long_term", block.get("shared_long_term")
        ),
        own_long_term=require_positive_int("own_long_term", block.get("own_long_term")),
        group_user=require_positive_int("group_user", block.get("group_user")),
        group_agent=require_positive_int("group_agent", block.get("group_agent")),
    )
