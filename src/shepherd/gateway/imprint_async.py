"""刻印异步化 · Imprint asynchrony — keep the session path free.

接线前：刻印（记忆闸门 / 审查）挂在**会话同步路径**上 —— 它调用 LLM，
LLM 慢或挂住，**用户这一轮就被拖住**。

本模块把刻印从会话路径上摘下来，两条纪律：

1. 🔴 **绝不阻塞会话** —— 宽限期（``grace_seconds``）内跑完 ⇒
   按原样把结果交回（回执时序与接线前一致）；超出 ⇒ **转后台继续跑**，
   会话这一段立即返回。宽限期是「快路径保序」的机制，**不是**等待刻印完成。
2. 🔴 **失败降级** —— 刻印失败 / 超时 ⇒ **静默降级**（一行 WARNING + 返回
   ``None``），**绝不**因刻印问题中断或拖慢用户对话。
3. 🔴 **取消留痕** —— 关停 / 取消 ⇒ 如实传播（``CancelledError`` 照旧上抛），
   但**必须留下**一行可见痕迹：CPython 的 ``_cancel_all_tasks`` 对已取消的任务
   不打任何日志 ⇒ 不留痕就等于「什么都没发生」（曾因此 6 天没被发现）。
4. 🔴 **成功也要留痕（四结局可区分）** —— 只有「取消」留痕是不够的：
   日志里查不出「刻印到底成没成、成了几条」，修没修好下次仍然看不出。
   每条结局行都带一个**稳定标签**（``[outcome=done|cancelled|failed|timeout]``），
   供 journal 精确计数（``grep 完成`` 会命中「未在宽限期内完成」这句里的词 = 假阳性）。
   ``done`` 行必须带上**产出条数 + 落盘位置**。
5. 🔴 **转后台 ≠ 丢**（本模块的**常驻监督循环**）—— 网关上每条消息都在
   **一次性事件循环**里处理（``run_feishu._run_async`` → 新线程 + ``asyncio.run``）。
   超宽限的后台工作若还挂在那个循环上，``asyncio.run`` 收尾的 ``_cancel_all_tasks``
   会**当场**掐掉它（实测「转后台」与「被取消」落在**同一秒**，近 7 天 45/45 次）
   ⇒ 「会话不阻塞」做到了，「本轮不丢」没有。修法：后台工作交给
   :class:`_ImprintSupervisor`（进程级常驻事件循环，独立守护线程），会话循环关不关
   与它无关；会话侧只「观察」完成（宽限期内等一等），等不到就放手走人**且不取消**。
   进程关停是唯一收尾点 —— :func:`drain_imprint_jobs` 给有界窗口：窗口内跑完 ⇒
   落盘（``outcome=done``）；跑不完 ⇒ 取消并留痕（``outcome=cancelled`` 带 ``ref``，
   可据此补跑）。**绝不静默丢弃**。

可单独关掉：``memory.imprint.enabled: false`` ⇒ 回到同步等待的旧路径
（既有流程逐字不变）。

配置（默认值单一真源 = ``config_loader.DEFAULT_CONFIG``）：
``memory.imprint.{enabled, model, skill_candidates, min_sessions,
min_confidence, max_candidates, grace_seconds, timeout_seconds}``

Design: docs/design/learning-loop.md
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import threading
import time
from typing import Any, Awaitable, Callable

from shepherd.config_loader import DEFAULT_CONFIG

logger = logging.getLogger(__name__)

# ── 配置路径 · Config paths ─────────────────────────────────
# 开关命名遵循「功能开关规范」：``<域>.<功能>.enabled``（可用
# ``config_loader.load_feature_flag`` 直接查同一棵树）。
IMPRINT_CONFIG_SECTION = ("memory", "imprint")
IMPRINT_ASYNC_FLAG = "memory.imprint.enabled"
IMPRINT_EXIT_B_FLAG = "memory.imprint.skill_candidates"
#: A2A（Flute 入站 / 对端是智能体）回合是否照常刻印（issue #108 · 默认 off）
IMPRINT_ON_A2A_FLAG = "memory.imprint.on_a2a"


def imprint_defaults() -> dict[str, Any]:
    """内置缺省值 · Built-in defaults.

    🔴 **唯一真源** = ``config_loader.DEFAULT_CONFIG['memory']['imprint']`` ——
    本函数只做读取与归一化，**不另抄一份数字**（改默认值只改那一处）。
    """
    section: Any = DEFAULT_CONFIG
    for part in IMPRINT_CONFIG_SECTION:
        section = (section or {}).get(part) if isinstance(section, dict) else None
    return dict(section) if isinstance(section, dict) else {}


# 模块常量（供独立使用本模块的调用方取默认）：从单一真源派生，不写死。
DEFAULT_GRACE_SECONDS: float = float(imprint_defaults()["grace_seconds"])
DEFAULT_TIMEOUT_SECONDS: float = float(imprint_defaults()["timeout_seconds"])

_Work = Callable[[], Awaitable[Any]]


def imprint_config(config: dict | None = None) -> dict[str, Any]:
    """读 ``memory.imprint`` 配置块 · Normalised imprint config block.

    缺省即「全默认」（异步开 / 宽限 0.25s / 出口 B 开 / 模式门槛 3 次会话 /
    抽取模型与主模型同源）—— 不写配置的部署行为与设计一致。
    缺省值一律来自 :func:`imprint_defaults`（= ``DEFAULT_CONFIG``）。
    """
    defaults = imprint_defaults()
    block: Any = (config or {}).get("memory") or {}
    block = block.get("imprint") if isinstance(block, dict) else None
    if not isinstance(block, dict):
        block = {}

    def pick(key: str) -> Any:
        # 缺 key ⇒ **报错**（不静默换一个状态）：缺省值必须在单一真源里声明。
        if key not in defaults:
            raise KeyError(
                f"imprint default {'.'.join(IMPRINT_CONFIG_SECTION)}.{key!r} "
                f"is not declared in DEFAULT_CONFIG (config_loader)"
            )
        return block.get(key, defaults[key])

    return {
        "enabled": bool(pick("enabled")),
        "model": str(pick("model") or ""),
        "skill_candidates": bool(pick("skill_candidates")),
        "on_a2a": bool(pick("on_a2a")),
        "min_sessions": int(pick("min_sessions")),
        "min_confidence": float(pick("min_confidence")),
        "max_candidates": int(pick("max_candidates")),
        "grace_seconds": float(pick("grace_seconds")),
        "timeout_seconds": float(pick("timeout_seconds")),
    }


def imprint_async_enabled(agent: str = "") -> bool:
    """开关：刻印异步化 · Is imprint asynchrony on?（走统一入口）"""
    return _load_flag(IMPRINT_ASYNC_FLAG, agent)


def imprint_exit_b_enabled(agent: str = "") -> bool:
    """开关：刻印出口 B（技能候选）· Is imprint exit B on?（走统一入口）"""
    return _load_flag(IMPRINT_EXIT_B_FLAG, agent)


def imprint_on_a2a_enabled(agent: str = "") -> bool:
    """开关：A2A 回合照常刻印（默认关）· Does an A2A turn imprint?（走统一入口）"""
    return _load_flag(IMPRINT_ON_A2A_FLAG, agent)


def _load_flag(path: str, agent: str = "") -> bool:
    """经 ``load_feature_flag`` 读开关（未声明 / 非布尔 ⇒ 报错，不静默换状态）。"""
    from shepherd.config_loader import load_feature_flag

    return bool(load_feature_flag(path, agent=agent or ""))


# ── 常驻监督循环 · The resident supervisor loop ────────────────────────────
#
# 为什么需要：网关每条消息都在**一次性事件循环**里处理
# （``run_feishu._run_async`` → 新线程 + ``asyncio.run``）。超宽限的后台工作若
# 还挂在那个循环上，``asyncio.run`` 收尾的 ``_cancel_all_tasks`` 会**当场**掐掉它
# ——「转后台」与「被取消」因此落在同一秒（近 7 天 45/45 次）。
# ⇒ 后台工作跑在**本进程的常驻循环**上：会话循环关不关，与它无关。
#
# 进程关停（唯一收尾点）走 :func:`drain_imprint_jobs`：有界窗口内跑完 ⇒ 落盘；
# 跑不完 ⇒ 取消并留痕（工作侧打 ``outcome=cancelled``）。


class _Job:
    """一次刻印作业的句柄 · Handle for one imprint job on the resident loop.

    ``future`` 是 ``concurrent.futures.Future``（跨线程可等）；
    ``settled`` 在**工作侧**（含四结局留痕）真正跑完之后置位 —— 收尾方据此
    等「留痕已经打出来」，否则「被取消 · 未产出」那一行可能晚于进程退出
    （证据丢失，等于又回到「静默」）。
    """

    __slots__ = ("future", "settled")

    def __init__(
        self, future: concurrent.futures.Future, settled: threading.Event
    ) -> None:
        self.future = future
        self.settled = settled

    def done(self) -> bool:
        return self.future.done()


class _ImprintSupervisor:
    """进程级常驻事件循环 · A resident loop that outlives one session loop.

    独立守护线程 + 自己的事件循环。作业以 ``run_coroutine_threadsafe`` 投进去，
    返回 :class:`_Job`（**跨线程可等**，且**脱离**调用方的循环 —— 调用方的循环
    关掉不会波及它）。
    """

    THREAD_NAME = "imprint-supervisor"

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._jobs: set[_Job] = set()
        self._jobs_lock = threading.Lock()

    # ── 启停 ──────────────────────────────────────────────
    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        """拿到常驻循环（没有就起）· Get the resident loop, starting it if needed."""
        with self._start_lock:
            if (
                self._loop is not None
                and not self._loop.is_closed()
                and self._thread is not None
                and self._thread.is_alive()
            ):
                return self._loop

            loop = asyncio.new_event_loop()

            def _serve() -> None:
                asyncio.set_event_loop(loop)
                try:
                    loop.run_forever()
                finally:  # 收尾（best effort：此线程即将退出）
                    try:
                        loop.run_until_complete(loop.shutdown_asyncgens())
                    except Exception:  # noqa: BLE001, S110 - 收尾失败不影响退出
                        pass
                    loop.close()

            thread = threading.Thread(
                target=_serve, name=self.THREAD_NAME, daemon=True
            )
            thread.start()
            self._loop, self._thread = loop, thread
            return loop

    # ── 投递 / 观察 ────────────────────────────────────────
    def submit(self, coro: Awaitable[Any]) -> _Job:
        """把一段工作投到常驻循环 · Hand one unit of work to the resident loop."""
        loop = self._ensure_loop()
        settled = threading.Event()

        async def _tracked() -> Any:
            try:
                return await coro
            finally:
                # 工作侧（含四结局留痕）已经跑完 ⇒ 置位，供收尾方等证据落盘。
                settled.set()

        fut = asyncio.run_coroutine_threadsafe(_tracked(), loop)
        job = _Job(fut, settled)
        with self._jobs_lock:
            self._jobs.add(job)
        fut.add_done_callback(lambda _f: self._forget(job))
        return job

    def _forget(self, job: _Job) -> None:
        with self._jobs_lock:
            self._jobs.discard(job)

    def snapshot(self) -> list[_Job]:
        with self._jobs_lock:
            return list(self._jobs)

    def pending(self) -> int:
        return sum(1 for job in self.snapshot() if not job.done())

    def drain(self, seconds: float) -> list[_Job]:
        """有界收尾窗口 · Bounded hand-off window.

        等到 ``seconds`` 为止（全局一个 deadline，不是每个作业各等一份）；
        返回窗口结束仍**未完成**的作业（空 = 全部落盘）。
        """
        deadline = time.monotonic() + max(0.0, float(seconds))
        while True:
            waiting = [job for job in self.snapshot() if not job.done()]
            if not waiting:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            concurrent.futures.wait(
                [job.future for job in waiting], timeout=remaining
            )
        return [job for job in self.snapshot() if not job.done()]

    def cancel(self, jobs: list[_Job]) -> int:
        """取消残余作业 · Cancel what is still in flight.

        取消 = 让工作侧拿到 ``CancelledError`` ⇒ 它自己打「被取消 · 未产出」留痕
        （这正是取消留痕唯一合法的触发路径）。随后**等工作侧真的收尾**
        （``settled`` 置位）—— 否则那一行可能晚于进程退出，证据丢失。
        """
        cancelled = 0
        for job in jobs:
            try:
                if job.future.cancel():
                    cancelled += 1
            except Exception:  # noqa: BLE001, S110 - 取消失败不该影响收尾
                pass
        deadline = time.monotonic() + 2.0
        for job in jobs:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            job.settled.wait(remaining)
        return cancelled


_SUPERVISOR: _ImprintSupervisor | None = None
_SUPERVISOR_LOCK = threading.Lock()


def _supervisor() -> _ImprintSupervisor:
    """进程级单例 · Process-wide singleton."""
    global _SUPERVISOR
    with _SUPERVISOR_LOCK:
        if _SUPERVISOR is None:
            _SUPERVISOR = _ImprintSupervisor()
        return _SUPERVISOR


def drain_imprint_jobs(grace_seconds: float = 2.0, *, cancel_residual: bool = True) -> int:
    """关停收尾：给在跑的刻印一个有界窗口 · Bounded drain before the process stops.

    Args:
        grace_seconds: 收尾窗口（窗口内跑完 ⇒ 落盘 + ``outcome=done``）。
        cancel_residual: 窗口外仍在跑 ⇒ 取消（工作侧打 ``outcome=cancelled`` 留痕）。

    Returns:
        窗口结束仍**未完成**的作业数（0 = 全部落盘）。
        ``>0``  ⇒ 日志里必有对应条数的「被取消 · 未产出」痕迹 + ``ref``（可补跑）。
    """
    sup = _supervisor()
    residual = sup.drain(grace_seconds)
    if residual and cancel_residual:
        sup.cancel(residual)
    return len(residual)


def pending_imprint_jobs() -> int:
    """仍在常驻循环上跑的刻印数（可观测性 · 自检用）· Jobs still in flight."""
    return _supervisor().pending()


def _ref_suffix(ref: str) -> str:
    """留痕里的归属片段 · `` · ref=<id>`` when the caller knows one.

    用途：**未产出**的那一行必须能定位到「是哪一次」（会话 / 作业 id），
    否则「本卡修没修好」无从查起 —— 也无法据此补跑。
    """
    return f" · ref={ref}" if ref else ""


def _describe(result: Any, outcome: Callable[[Any], str] | None) -> str:
    """把工作结果翻成一句「产出」· Human-readable outcome detail for the trace."""
    if outcome is not None:
        try:
            text = outcome(result)
        except Exception as exc:  # noqa: BLE001 - 描述失败不许影响留痕本身
            return f"(产出描述失败：{type(exc).__name__}: {exc})"
        if text:
            return str(text).replace("\n", " ")
    if result is None:
        return "无（该轮无沉淀 / 未达门槛）"
    return str(result).replace("\n", " ")[:120]


class ImprintDispatcher:
    """刻印派发器 · Dispatches imprint work off the session path.

    Args:
        enabled: ``False`` ⇒ :meth:`run` 退化为 ``await work()``（旧路径）。
        grace_seconds: 同步等待上限；超出即转后台。
        timeout_seconds: 后台任务的硬超时；超出 ⇒ 取消 + 静默降级。
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        grace_seconds: float = DEFAULT_GRACE_SECONDS,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ):
        self.enabled = bool(enabled)
        self.grace_seconds = max(0.0, float(grace_seconds))
        self.timeout_seconds = float(timeout_seconds)
        # 转后台的作业强引用（防止被 GC 提前回收；常驻循环只持弱引用）。
        # 元素是 ``concurrent.futures.Future``（常驻循环上的作业句柄），
        # 不是 ``asyncio.Task`` —— 后台工作**不在**会话这一次性循环上。
        self._background: set[Any] = set()

    @classmethod
    def from_profile_config(cls, config: dict | None) -> "ImprintDispatcher":
        """按 profile 配置构造 · Build from the merged profile config."""
        cfg = imprint_config(config)
        return cls(
            enabled=cfg["enabled"],
            grace_seconds=cfg["grace_seconds"],
            timeout_seconds=cfg["timeout_seconds"],
        )

    async def run(
        self,
        work: _Work,
        *,
        what: str = "imprint",
        outcome: Callable[[Any], str] | None = None,
        ref: str = "",
    ) -> Any:
        """跑一段刻印工作 · Run one unit of imprint work.

        Args:
            work: 要跑的协程工厂。
            what: 留痕用的名字。
            outcome: 成功时把工作结果翻成「产出几条 / 落到哪」的人类可读描述
                （``outcome=done`` 那一行的正文；不传则退回结果的截断）。
            ref: 归属标识（会话 / 作业 id）—— 「未产出」的留痕据此**可补跑**。

        Returns:
            宽限期内完成 ⇒ 工作结果；转后台 / 失败 / 超时 ⇒ ``None``。
            **本方法绝不抛**（``enabled=False`` 时是纯 ``await work()``，
            异常语义与接线前一致）。
        """
        if not self.enabled:
            # 关掉异步 = 旧路径（异常照旧上抛，由调用方既有的 try/except 处理）
            return await work()

        # 🔴 后台工作投到**常驻循环**（不是会话这一次性循环）—— 见模块头第 5 条：
        #    会话循环关停时 ``_cancel_all_tasks`` 掐不到它，所以「转后台」≠「丢」。
        job = _supervisor().submit(
            self._guarded(work, what, outcome=outcome, ref=ref)
        )
        watcher = asyncio.wrap_future(job.future)

        # 宽限期：**只观察**（shield ⇒ 超时**不取消**后台工作；否则又变成「当场掐掉」）。
        try:
            return await asyncio.wait_for(
                asyncio.shield(watcher), timeout=self.grace_seconds
            )
        except TimeoutError:
            pass

        # 慢 ⇒ 放它自己在后台跑完；本段立即返回（会话不被阻塞）
        self._background.add(job)
        job.future.add_done_callback(lambda _f: self._background.discard(job))
        print(
            f"[imprint] {what}: 未在宽限期 {self.grace_seconds:.2f}s 内完成 "
            f"⇒ 转后台继续（会话不被阻塞）{_ref_suffix(ref)} [phase=handoff]",
            flush=True,
        )
        return None

    async def _guarded(
        self,
        work: _Work,
        what: str,
        *,
        outcome: Callable[[Any], str] | None = None,
        ref: str = "",
    ) -> Any:
        """跑工作 + 兜住一切失败 + **四种结局各留一行痕** · Run, isolate, and trace."""
        tail = _ref_suffix(ref)
        try:
            if self.timeout_seconds and self.timeout_seconds > 0:
                result = await asyncio.wait_for(work(), timeout=self.timeout_seconds)
            else:
                result = await work()
        except asyncio.CancelledError:  # 关停 / 取消 ⇒ 如实传播（但**必须留痕**）
            # 🔴 「被取消」必须看得见：CPython 的 ``_cancel_all_tasks`` 对**已取消**的任务
            # 是 ``if task.cancelled(): continue`` —— 不调异常处理器、不打任何日志。
            # 于是关停时被掐掉的刻印**完全静默**（曾因此 6 天没被发现：看不出
            # 「没跑」是没料还是被取消）。
            # ⚠️ print 级而不是 ``logger.*``：本仓网关不调 ``logging.basicConfig``，
            # 只靠 logger 的痕迹在生产（journald）看不见 —— 团队约定见
            # ``shepherd/gateway/storm_fuse.py`` 的模块注释。
            print(
                f"[imprint] {what}: 被取消 · cancelled — 宿主循环关闭 / 关停，"
                f"本轮**未产出**（既非成功也非失败）{tail} [outcome=cancelled]",
                flush=True,
            )
            raise
        except TimeoutError:
            logger.warning(
                "[imprint] %s 超时（>%.0fs）⇒ 静默降级，会话不受影响",
                what, self.timeout_seconds,
            )
            # 可见留痕：降级 ≠ 没发生（logger 那一行在生产 journald 里看不见）
            print(
                f"[imprint] {what}: 超时（>{self.timeout_seconds:.0f}s）⇒ 静默降级 — "
                f"本轮**未产出**（非成功 · timeout, degraded）{tail} [outcome=timeout]",
                flush=True,
            )
            return None
        except Exception as exc:  # noqa: BLE001 - 刻印问题绝不掀翻会话
            logger.warning(
                "[imprint] %s 失败 ⇒ 静默降级，会话不受影响: %s", what, exc
            )
            print(
                f"[imprint] {what}: 失败 ⇒ 静默降级 — 本轮**未产出**"
                f"（非成功 · failed: {type(exc).__name__}: {exc}）{tail} [outcome=failed]",
                flush=True,
            )
            return None

        # 🔴 **成功留痕**（本卡补的可观测性缺口）：旧日志只有「取消」一条痕迹 ⇒
        #    「刻印到底成没成、成了几条、落到哪」在生产里根本查不出来
        #    （``grep 完成`` 会命中「未在宽限期内完成」那句里的词 = 假阳性）。
        print(
            f"[imprint] {what}: 完成 · done — 产出 {_describe(result, outcome)}"
            f"{tail} [outcome=done]",
            flush=True,
        )
        return result

    def pending_background(self) -> int:
        """仍在后台跑的刻印数（可观测性 · 自检用）· Background tasks still running."""
        return len(self._background)
