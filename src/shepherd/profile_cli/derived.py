"""派生事实 · Derived facts —— 不是配置里的键，但**必须能查**。

为什么单列一块（``docs/design/configuration.md`` §2.3）
--------------------------------------------------------
``threshold`` / ``effective_threshold`` / ``threshold_tokens`` 是三个数，但只有第一个
写在配置里 —— 另外两个是**算出来的**（窗口 × 声明阈值，再扣输出预算）。

只显示 ``0.5`` 而实际按 ``0.70`` 触发，就是在制造下一个「看起来对、其实不对」的配置。
所以派生值必须与配置值**并列可查**，而且必须标出来源（哪个窗口、哪个来源层）。

🔴 这里不发明任何数字：窗口来自 :func:`shepherd.context.window.resolve_context_window`，
   阈值 / 触发点来自 :func:`shepherd.context.window.compression_policy` —— 与运行时同一份实现。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from ..context.window import (
    DISABLED_REASON_REASONING_REPLAY,
    compression_policy,
    resolve_context_window,
)


@dataclass(frozen=True)
class DerivedFact:
    """一条派生事实 · One derived fact.

    Attributes:
        key: 展示用的点分键（可能不是配置里真实存在的键）。
        value: 生效值。
        note: 来源说明（一句话：为什么是这个数）。
    """

    key: str
    value: Any
    note: str = ""

    def human_line(self) -> str:
        """一行上屏 · One line for humans."""
        suffix = f" —— {self.note}" if self.note else ""
        return f"{self.key} = {_format(self.value)}（派生）{suffix}"


def _format(value: Any) -> str:
    """派生值的人类可读格式 · Human format for a derived value."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return f"{value:.2f}"
    if isinstance(value, int):
        return f"{value:,}"
    if value is None:
        return "null"
    return str(value)


def derived_facts(
    merged: Mapping[str, Any] | None,
    declared_paths: Iterable[str] | None = None,
) -> list[DerivedFact]:
    """算出当前配置的派生事实 · Compute the derived facts for a config.

    窗口解析的兜底告警在这里**静音**（``profile get`` 是只读查询，不该在别人的
    日志里放一次性告警；真正要提醒的地方是 ``validate`` 与网关启动）。

    ``declared_paths`` 是「配置文件里**真的写了**哪些键」：``enabled: false`` 与调参键
    并存时运行时**保守保持压缩开**，这条事实只有知道声明面才说得准 —— 不传就按
    字面 ``enabled`` 报，会与运行时相反（假绿）。
    """
    config: Mapping[str, Any] = merged or {}
    window = resolve_context_window(config, warn=lambda _msg: None)
    policy = compression_policy(config, window=window, declared_paths=declared_paths)

    rows: list[DerivedFact] = []
    # 窗口行只在**没有显式声明**时出现：显式声明的那个数就是配置键本人
    # （`get <id> model.context_length` 已经完整回答「值 + 来源层」），再来一行
    # 同名的派生行只会让人以为有两个窗口。未声明时这一行才补上「解析出来的窗口 +
    # 它从哪来」（名单 / 族表 / 兜底）。
    declared_window = (config.get("model") or {}).get("context_length")
    if declared_window is None:
        rows.append(
            DerivedFact(
                "model.context_length",
                window.context_length,
                f"生效窗口（未声明 ⇒ 解析）· 来源 {window.describe()}",
            )
        )
    rows.append(
        DerivedFact(
            "context.compression.effective_threshold",
            policy.effective_threshold,
            f"声明 {policy.threshold:.2f} · 窗口 ≤512K（512,000）时 raise-only 上调到 0.70",
        )
    )
    rows.append(
        DerivedFact(
            "context.compression.threshold_tokens",
            policy.threshold_tokens,
            f"= ({window.context_length:,} − {policy.max_tokens:,}) × "
            f"{policy.effective_threshold:.2f}，下限 64,000 / 封顶 85%",
        )
    )
    if not policy.enabled:
        if policy.disabled_reason == DISABLED_REASON_REASONING_REPLAY:
            note = (
                "已显式开启 context.compression.preserve_reasoning_history："
                "reasoning replay 模型跳过历史重写（保护 reasoning 项 / prefix cache）；"
                "移除该 flag 或显式声明 context.compression.enabled: true 可启用"
            )
        else:
            note = "完全不压缩（任何用量都不触发）"
        rows.append(DerivedFact("context.compression.enabled", False, note))
    elif policy.conservative:
        rows.append(
            DerivedFact(
                "context.compression.enabled",
                True,
                "enabled:false 与调参键并存 ⇒ 保守保持开（validate 报 COMPRESSION_CONFLICT）",
            )
        )
    return rows


def find_derived(
    merged: Mapping[str, Any] | None,
    key: str,
    declared_paths: Iterable[str] | None = None,
) -> DerivedFact | None:
    """按点分键找一条派生事实（找不到 ⇒ ``None``）· Look up one derived fact."""
    wanted = str(key or "").strip()
    for fact in derived_facts(merged, declared_paths):
        if fact.key == wanted:
            return fact
    return None


def derived_under(
    merged: Mapping[str, Any] | None,
    prefix: str,
    declared_paths: Iterable[str] | None = None,
) -> list[DerivedFact]:
    """``prefix`` 之下的派生事实（含前缀本身）· Derived facts under a prefix."""
    head = str(prefix or "").strip()
    if not head:
        return []
    return [
        fact
        for fact in derived_facts(merged, declared_paths)
        if fact.key == head or fact.key.startswith(head + ".")
    ]


__all__ = ["DerivedFact", "derived_facts", "derived_under", "find_derived"]
