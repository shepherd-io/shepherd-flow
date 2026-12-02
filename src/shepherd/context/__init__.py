"""Context management — Builder, Budget, Compressor, Injector, SkillIndex,
GroupAware.

🔴 **惰性再导出（PEP 562）—— 别再改回 eager。**

    ``shepherd.context`` 是**门面**，不是「一 import 就把全家装进来」的入口。
    eager 时代任何一个消费者（``locales`` → ``context.comparator``、启动播报、
    配置校验）都会连带导入 budget / compressor / builder / window —— 而
    ``window`` → ``providers.model_catalog`` → ``providers/__init__`` 曾把
    ``httpx`` 一起拉进来，在没有 httpx 的解释器上直接炸掉整个 import
    （2026-12-03 ``ExecStartPost`` 事故，见 docs/design/configuration.md §7.2）。

    现在：名字在首次访问时才导入对应子模块；``__all__`` / ``dir()`` /
    ``from shepherd.context import X`` 的对外契约不变。

Design: docs/design/session-and-memory.md
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from shepherd._lazy import lazy_getattr

#: 名字 → 提供它的子模块。子模块名自身也登记（`pkg.window` 属性访问与 eager 时代一致）。
_EXPORTS: dict[str, str] = {}


def _register(module: str, *names: str) -> None:
    for name in names:
        _EXPORTS[name] = module


_register("shepherd.context.budget", "TokenBudget", "BudgetSnapshot")
_register("shepherd.context.compressor", "ContextCompressor", "CompressionResult")
_register("shepherd.context.injector", "MemoryInjector")
_register("shepherd.context.builder", "ContextBuilder", "AgentContext")
_register("shepherd.context.skill_index", "SkillIndexBuilder", "SkillIndexEntry")
_register("shepherd.context.group_aware", "GroupAwareInjector")
_register(
    "shepherd.context.window",
    "CompressionPolicy",
    "WindowResolution",
    "compression_policy",
    "effective_threshold",
    "resolve_context_window",
    "trigger_tokens",
)
# 子模块名：属性访问（`shepherd.context.window`）不因「还没人 import 过」而消失。
_register("shepherd.context.budget", "budget")
_register("shepherd.context.compressor", "compressor")
_register("shepherd.context.injector", "injector")
_register("shepherd.context.builder", "builder")
_register("shepherd.context.skill_index", "skill_index")
_register("shepherd.context.group_aware", "group_aware")
_register("shepherd.context.window", "window")

__getattr__ = lazy_getattr(__name__, _EXPORTS)

__all__ = [
    "TokenBudget",
    "BudgetSnapshot",
    "ContextCompressor",
    "CompressionResult",
    "MemoryInjector",
    "ContextBuilder",
    "AgentContext",
    "SkillIndexBuilder",
    "SkillIndexEntry",
    "GroupAwareInjector",
    "CompressionPolicy",
    "WindowResolution",
    "compression_policy",
    "effective_threshold",
    "resolve_context_window",
    "trigger_tokens",
]

if TYPE_CHECKING:  # pragma: no cover - 只给类型检查器 / IDE，运行期不导入
    from shepherd.context.budget import BudgetSnapshot, TokenBudget
    from shepherd.context.builder import AgentContext, ContextBuilder
    from shepherd.context.compressor import CompressionResult, ContextCompressor
    from shepherd.context.group_aware import GroupAwareInjector
    from shepherd.context.injector import MemoryInjector
    from shepherd.context.skill_index import SkillIndexBuilder, SkillIndexEntry
    from shepherd.context.window import (
        CompressionPolicy,
        WindowResolution,
        compression_policy,
        effective_threshold,
        resolve_context_window,
        trigger_tokens,
    )
