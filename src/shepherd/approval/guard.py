"""审批守卫 · Approval Guard — @approval_guard 装饰器 / 异步上下文管理器.

牧羊人审批层重构（阶段二）· Shepherd approval layer refactor (Phase 2):
- P0/P1 → 通过审批引擎申请（发卡 + 等待决策；拒绝/超时 fail-closed）
- P2   → 仅审计记录（engine.record_audit，不阻塞、不发卡）
- 供 story.delete 及其他未来敏感行为复用（config.modify / skill.delete / ...）

用法 · Usage:

    1) 异步上下文（推荐，可在审批后分支执行）:
        async with approval_guard(
            action="story.delete", target=f"Story {story_id}", risk_level="P0",
            engine=_engine, adapter=_adapter,
        ) as req:
            if req.approved():
                await do_delete()
            # rejected / timeout → 不执行（fail-closed）

    2) 装饰器（P0/P1 未通过 → 抛 ApprovalDenied，函数体不执行）:
        @approval_guard(action="config.modify", target="{path}", risk_level="P0")
        async def update_config(path, value): ...

    3) P2 审计不阻塞:
        async with approval_guard(action="tool.call", target=..., risk_level="P2") as req:
            ...  # req.approved() 恒真（audit 记录），直接执行

引擎/适配器注入：
- 显式传参 engine=/adapter= 优先（story_delete 用 gateway 单例）
- 未传时回退 configure() 配置的默认引擎（懒创建 ApprovalEngine()）
"""

from __future__ import annotations

import inspect
from functools import wraps
from typing import Any, Callable, Optional

from .engine import ApprovalEngine, ApprovalRequest

__all__ = [
    "ApprovalDenied",
    "approval_guard",
    "configure",
]

# ── 默认引擎 / 适配器（configure() 配置，供未显式传参的调用方使用） ──
_DEFAULT_ENGINE: Optional[ApprovalEngine] = None
_DEFAULT_ADAPTER: Any = None


def configure(engine: Optional[ApprovalEngine] = None, adapter: Any = None) -> None:
    """配置默认引擎 / 适配器 · Configure default engine/adapter (gateway 启动时调用)."""
    global _DEFAULT_ENGINE, _DEFAULT_ADAPTER
    if engine is not None:
        _DEFAULT_ENGINE = engine
    if adapter is not None:
        _DEFAULT_ADAPTER = adapter


def _default_engine() -> ApprovalEngine:
    """返回默认引擎（未配置则懒创建）· Get default engine (lazy create)."""
    global _DEFAULT_ENGINE
    if _DEFAULT_ENGINE is None:
        _DEFAULT_ENGINE = ApprovalEngine()
    return _DEFAULT_ENGINE


class ApprovalDenied(Exception):
    """审批未通过（拒绝或超时）· Approval not granted (rejected or timed out).

    装饰器形式在 P0/P1 未通过时抛出；调用方可捕获后优雅降级。
    """


class approval_guard:
    """审批守卫 · Approval guard — 装饰器（__call__）+ 异步上下文管理器（__aenter__/__aexit__）.

    借鉴 contextlib.ContextDecorator 模式：同一对象两种用法。
    async with 形态返回 ApprovalRequest（调用方分支判断）；
    装饰器形态在未通过时抛 ApprovalDenied（fail-closed，函数体不执行）。
    """

    def __init__(
        self,
        action: str,
        target: str,
        *,
        risk_level: str = "P1",
        requester: str = "",
        chat_id: str = "",
        context: dict | None = None,
        timeout: int | float = 600,
        engine: Optional[ApprovalEngine] = None,
        adapter: Any = None,
    ) -> None:
        self.action = action
        self.target = target
        self.risk_level = risk_level
        self.requester = requester
        self.chat_id = chat_id
        self.context = context
        self.timeout = timeout
        self._engine = engine or _default_engine()
        self._adapter = adapter if adapter is not None else _DEFAULT_ADAPTER
        self.req: Optional[ApprovalRequest] = None

    # ── 异步上下文管理器 · Async context manager ──

    async def __aenter__(self) -> ApprovalRequest:
        if self.risk_level == "P2":
            # 仅审计 · Audit-only: 落库即放行，不等待
            self.req = self._engine.record_audit(
                self.action,
                self.target,
                risk_level="P2",
                requester=self.requester,
                chat_id=self.chat_id,
                context=self.context,
            )
            return self.req
        # P0/P1 · 申请审批并等待决策（拒绝/超时 → fail-closed）
        self.req = await self._engine.request(
            self.action,
            self.target,
            risk_level=self.risk_level,
            requester=self.requester,
            chat_id=self.chat_id,
            context=self.context,
            timeout=self.timeout,
            adapter=self._adapter,
        )
        return self.req

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False  # 不吞异常 · Do not suppress exceptions

    def approved(self) -> bool:
        return bool(self.req and self.req.approved())

    # ── 装饰器 · Decorator ──

    def __call__(self, fn: Callable):
        """装饰器形态：包装函数，P0/P1 未通过时抛 ApprovalDenied，函数体不执行."""
        action = self.action
        risk_level = self.risk_level
        requester = self.requester
        chat_id = self.chat_id
        context = self.context
        timeout = self.timeout
        engine = self._engine
        adapter = self._adapter
        target_template = self.target

        @wraps(fn)
        async def wrapper(*args, **kwargs):
            guard = approval_guard(
                action,
                _format_target(target_template, fn, args, kwargs),
                risk_level=risk_level,
                requester=requester,
                chat_id=chat_id,
                context=context,
                timeout=timeout,
                engine=engine,
                adapter=adapter,
            )
            async with guard as req:
                if not req.approved():
                    raise ApprovalDenied(
                        f"{req.action} {req.target or ''}: {req.status} — approval not granted"
                    )
                return await fn(*args, **kwargs)

        return wrapper


def _format_target(template: str, fn: Callable, args: tuple, kwargs: dict) -> str:
    """装饰器 target 模板格式化（target="{path}" → 实际参数值）· Format target template."""
    if "{" not in template:
        return template
    ns: dict[str, Any] = dict(kwargs)
    try:
        params = list(inspect.signature(fn).parameters.values())
    except (ValueError, TypeError):
        params = []
    for i, a in enumerate(args):
        if i < len(params):
            ns[params[i].name] = a
    try:
        return template.format_map(ns)
    except (KeyError, IndexError, ValueError):
        return template
