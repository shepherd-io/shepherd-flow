"""Phase 6 M3 — PerceptionScheduler 感知调度器。

管理 Agent 的三种感知时机：启动感知、会话空闲感知、定时感知。
根据信号类型路由到不同的处理管线。

Design: docs/design/perception.md
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

from .signals import (
    PerceptionSignal,
    SIGNAL_SHARED_MEMORY,
    SIGNAL_PROCESS_STEP,
    SIGNAL_NEW_SKILL,
    SIGNAL_DELIVERABLE,
)

logger = logging.getLogger(__name__)


# ── 感知调度器 ────────────────────────────────────────

class PerceptionScheduler:
    """管理 Agent 感知时机，信号路由。

    Args:
        perceiver: SharedContextPerceiver 实例
        idle_seconds: 会话空闲后触发增量感知的等待时间（默认 30s）
        poll_seconds: 后台定时轮询间隔（默认 60s）

    Design: §5.1 — 三种触发方式
    """

    def __init__(
        self,
        perceiver,
        idle_seconds: int = 30,
        poll_seconds: int = 60,
    ):
        self.perceiver = perceiver
        self.idle_seconds = idle_seconds
        self.poll_seconds = poll_seconds

        self.last_perceive_time: Optional[datetime] = None
        self._idle_since: Optional[datetime] = None
        self._timer_task: Optional[asyncio.Task] = None
        self._shutdown: bool = False

        # ── 信号处理回调（由引擎注入）─────────────────
        # 每种信号类型对应一个 async handler(signals: list[PerceptionSignal])
        self.handlers: dict[str, callable] = {}

    # ── 注册信号处理器 ────────────────────────────

    def on(self, signal_type: str, handler):
        """注册信号处理器。

        Args:
            signal_type: 信号类型常量
            handler: async callable(list[PerceptionSignal]) -> None
        """
        self.handlers[signal_type] = handler
        return self  # chainable

    # ── 触发 1：启动感知 ──────────────────────────

    async def on_startup(self) -> int:
        """Agent 启动时全量感知。

        扫描自上次感知以来的全部信号（since=None → epoch）。
        这是 Agent 启动后的第一件事。

        Returns:
            感知到的信号数量
        """
        logger.info("Startup perception for profile '%s'",
                    self.perceiver.profile)

        signals = await self.perceiver.perceive(since=None)
        await self._handle_signals(signals)
        self._update_last_perceive()

        logger.info("Startup perception complete: %d signals", len(signals))
        return len(signals)

    # ── 触发 2：会话空闲感知 ────────────────────────

    def mark_activity(self) -> None:
        """标记会话有活动（用户消息出现）。

        重置空闲计时器，阻止空闲感知触发。
        """
        self._idle_since = None

    def mark_idle(self) -> None:
        """标记会话进入空闲（用户消息处理完毕）。

        启动 30s 倒计时，到时触发增量感知。
        """
        self._idle_since = datetime.now(timezone.utc)

    async def on_session_idle(self) -> int:
        """会话空闲时触发增量感知。

        在自上次感知以来的空闲窗口内扫描新信号。

        Returns:
            感知到的信号数量
        """
        if self._idle_since is None:
            logger.debug("Session idle trigger skipped — not idle")
            return 0

        elapsed = datetime.now(timezone.utc) - self._idle_since
        if elapsed.total_seconds() < self.idle_seconds:
            logger.debug("Session idle trigger skipped — only %.1fs elapsed (< %ds)",
                         elapsed.total_seconds(), self.idle_seconds)
            return 0

        logger.info("Session idle perception triggered (%.1fs idle)", elapsed.total_seconds())

        signals = await self.perceiver.perceive(since=self.last_perceive_time)
        await self._handle_signals(signals)
        self._update_last_perceive()

        logger.info("Session idle perception complete: %d signals", len(signals))
        return len(signals)

    # ── 触发 3：定时感知（后台轮询）───────────────────

    async def start_timer(self) -> None:
        """启动后台定时感知任务。

        每 poll_seconds 秒轮询一次，不打断当前会话。
        """
        if self._timer_task is not None:
            logger.warning("Timer already running")
            return

        self._shutdown = False
        self._timer_task = asyncio.create_task(self._timer_loop())
        logger.info("Timer perception started (interval=%ds)", self.poll_seconds)

    async def stop_timer(self) -> None:
        """停止后台定时感知。"""
        self._shutdown = True
        if self._timer_task:
            self._timer_task.cancel()
            try:
                await self._timer_task
            except asyncio.CancelledError:
                pass
            self._timer_task = None
        logger.info("Timer perception stopped")

    async def _timer_loop(self) -> None:
        """定时轮询循环。"""
        while not self._shutdown:
            try:
                await asyncio.sleep(self.poll_seconds)
                if self._shutdown:
                    break

                signals = await self.perceiver.perceive(
                    since=self.last_perceive_time,
                    enable_l3=False,  # No LLM in timer — too expensive
                )
                if signals:
                    await self._handle_signals(signals)
                    logger.debug("Timer perception: %d new signals", len(signals))

                self._update_last_perceive()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Timer perception error: %s", exc)

    # ── 信号路由 ──────────────────────────────────

    async def _handle_signals(self, signals: list[PerceptionSignal]) -> None:
        """按信号类型路由到对应处理器。

        路由规则（Design §5.2）：
        - process_step  → ProcessEngine 执行队列
        - shared_memory  → 注入 context
        - new_skill      → 技能索引标记
        - deliverable    → 审查队列

        Args:
            signals: 过滤后的信号列表
        """
        if not signals:
            return

        # Group by type
        by_type: dict[str, list[PerceptionSignal]] = {}
        for sig in signals:
            by_type.setdefault(sig.type, []).append(sig)

        for sig_type, batch in by_type.items():
            handler = self.handlers.get(sig_type)
            if handler:
                try:
                    await handler(batch)
                except Exception as exc:
                    logger.error("Handler for '%s' failed: %s", sig_type, exc)
            else:
                logger.debug("No handler registered for signal type '%s' (%d signals)",
                             sig_type, len(batch))

    # ── 内部辅助 ──────────────────────────────────

    def get_recent_signals(self, limit: int = 5) -> list[PerceptionSignal]:
        """获取最近已感知的共享信号，供 ContextBuilder 注入上下文。

        只返回已感知（perceived_by 已标记当前 Agent）的信号，
        不返回未处理的原始信号。

        Args:
            limit: 最多返回的信号数量（默认 5）

        Returns:
            已感知信号列表（按时间倒序）
        """
        return self.perceiver.get_perceived_signals(limit=limit)

    def _update_last_perceive(self) -> None:
        self.last_perceive_time = datetime.now(timezone.utc)
