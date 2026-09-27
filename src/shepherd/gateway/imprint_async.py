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

可单独关掉：``memory.imprint.enabled: false`` ⇒ 回到同步等待的旧路径
（既有流程逐字不变）。

配置（默认值单一真源 = ``config_loader.DEFAULT_CONFIG``）：
``memory.imprint.{enabled, model, skill_candidates, min_sessions,
min_confidence, max_candidates, grace_seconds, timeout_seconds}``

Design: docs/design/learning-loop.md
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Optional

from shepherd.config_loader import DEFAULT_CONFIG

logger = logging.getLogger(__name__)

# ── 配置路径 · Config paths ─────────────────────────────────
# 开关命名遵循「功能开关规范」：``<域>.<功能>.enabled``（可用
# ``config_loader.load_feature_flag`` 直接查同一棵树）。
IMPRINT_CONFIG_SECTION = ("memory", "imprint")
IMPRINT_ASYNC_FLAG = "memory.imprint.enabled"
IMPRINT_EXIT_B_FLAG = "memory.imprint.skill_candidates"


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


def imprint_config(config: Optional[dict] = None) -> dict[str, Any]:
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


def _load_flag(path: str, agent: str = "") -> bool:
    """经 ``load_feature_flag`` 读开关（未声明 / 非布尔 ⇒ 报错，不静默换状态）。"""
    from shepherd.config_loader import load_feature_flag

    return bool(load_feature_flag(path, agent=agent or ""))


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
        # 后台任务的强引用（防止被 GC 提前回收 —— 事件循环只持弱引用）
        self._background: set[asyncio.Task] = set()

    @classmethod
    def from_profile_config(cls, config: Optional[dict]) -> "ImprintDispatcher":
        """按 profile 配置构造 · Build from the merged profile config."""
        cfg = imprint_config(config)
        return cls(
            enabled=cfg["enabled"],
            grace_seconds=cfg["grace_seconds"],
            timeout_seconds=cfg["timeout_seconds"],
        )

    async def run(self, work: _Work, *, what: str = "imprint") -> Any:
        """跑一段刻印工作 · Run one unit of imprint work.

        Returns:
            宽限期内完成 ⇒ 工作结果；转后台 / 失败 / 超时 ⇒ ``None``。
            **本方法绝不抛**（``enabled=False`` 时是纯 ``await work()``，
            异常语义与接线前一致）。
        """
        if not self.enabled:
            # 关掉异步 = 旧路径（异常照旧上抛，由调用方既有的 try/except 处理）
            return await work()

        task = asyncio.ensure_future(self._guarded(work, what))
        done, _pending = await asyncio.wait({task}, timeout=self.grace_seconds)

        if task in done:
            return task.result()

        # 慢 ⇒ 放它自己在后台跑完；本段立即返回（会话不被阻塞）
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        print(
            f"[imprint] {what}: 未在宽限期 {self.grace_seconds:.2f}s 内完成 "
            f"⇒ 转后台继续（会话不被阻塞）",
            flush=True,
        )
        return None

    async def _guarded(self, work: _Work, what: str) -> Any:
        """跑工作 + 兜住一切失败 · Run with timeout and total failure isolation."""
        try:
            if self.timeout_seconds and self.timeout_seconds > 0:
                return await asyncio.wait_for(work(), timeout=self.timeout_seconds)
            return await work()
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
                f"本轮**未产出**（既非成功也非失败）",
                flush=True,
            )
            raise
        except (asyncio.TimeoutError, TimeoutError):
            logger.warning(
                "[imprint] %s 超时（>%.0fs）⇒ 静默降级，会话不受影响",
                what, self.timeout_seconds,
            )
            # 可见留痕：降级 ≠ 没发生（logger 那一行在生产 journald 里看不见）
            print(
                f"[imprint] {what}: 超时（>{self.timeout_seconds:.0f}s）⇒ 静默降级 — "
                f"本轮**未产出**（非成功 · timeout, degraded）",
                flush=True,
            )
            return None
        except Exception as exc:  # noqa: BLE001 - 刻印问题绝不掀翻会话
            logger.warning(
                "[imprint] %s 失败 ⇒ 静默降级，会话不受影响: %s", what, exc
            )
            print(
                f"[imprint] {what}: 失败 ⇒ 静默降级 — 本轮**未产出**"
                f"（非成功 · failed: {type(exc).__name__}: {exc}）",
                flush=True,
            )
            return None

    def pending_background(self) -> int:
        """仍在后台跑的刻印数（可观测性 · 自检用）· Background tasks still running."""
        return len(self._background)
