"""Gateway Knock Consumer — knock 信号的真实消费者：**空闲时唤醒本体**（#243）.

背景（#243）
------------
knock = 「**留个话，再敲一下门**」。此前：

* 工具发的 knock 落 ``memories``，框架发的 knock 落 ``shared_memories`` ⇒ 消费者只看
  得到一半（现在统一到 ``shared_memories``，见 ``memory/knock.py``）；
* 本模块的 ``run_knock_poller`` **全仓零调用点**（死代码）—— 门永远没人敲；
* 就算跑起来，旧实现是往人类会话**发一条出站文本消息**：不产生 turn、不唤醒任何人，
  还把 knock 当成「已处理」删掉了（假成功）。

现在的语义（design owner 裁定 · 三种情形）
------------------------------------------
========  ==========================================  ==========================
情形       条件                                        行为
========  ==========================================  ==========================
**A**     目标正在跑（worker 忙 / 队列非空）            **不唤醒**；下一轮由共享记忆
                                                       注入交付（游标越过本行）
**B**     目标空闲 + ``target_agent`` 非空（定向）        **唤醒 host（本体）**：一条
                                                       合成入站进本体管线，跑一轮
                                                       正常 turn（无号/不占额度/
                                                       不入分身队列）
**C**     ``target_agent`` 为空（广播 · ``scope=team``） **不唤醒**；各智能体下一轮
                                                       各自游标读到（一次）
========  ==========================================  ==========================

**不重复消费**：情形 B 的唤醒**先认领**（``knock_claimed``，不进共享记忆注入），
唤醒成功后删行 —— 同一 knock 既不会被再写成一条「📨 共享记忆」行，也不会被唤醒第二次。

生命周期（退出 / 重连 / 租约）
------------------------------
* **线程**：由网关（``gateway/run_feishu.py::_start_knock_consumer``）起 daemon 线程，
  线程里 ``asyncio.run(run_knock_poller(...))``；随网关进程生灭。
* **退出**：``stop`` 事件置位即跳出循环（测试 / 优雅收尾）；``CancelledError`` 记日志
  后向外传播（不吞）。
* **重连**：本模块**不持有长连接** —— 每一轮 poll 现开现关 SQLite 连接（``list_knocks`` /
  ``claim_knock`` / ``consume_knock``）。库暂时不可用 ⇒ 记 ``errors`` + 日志，下一轮重试；
  轮询循环**永不被单次异常终止**（与 ``HandoffInboxPoller.run`` 同纪律）。
* **租约**：认领是一次 CAS（``UPDATE … WHERE predicate='knock'``，唯一赢家）。
  唤醒失败 ⇒ 立即放回 ``knock``（下轮重试）；进程崩溃 ⇒ 认领行留在库里，
  ``lease_seconds`` 过期后 ``reclaim_stale_claims`` 放回 ``knock`` 重新投递（**不丢**）。
  唤醒节流 ``cooldown``：一次唤醒尝试之后至少隔 ``cooldown`` 秒再试（防风暴 /
  失败重试刷屏），此间只做清理（已投递行 GC）。

Design: docs/contracts/a2a-contract.md §九
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..memory.cursor import UnreadCursor
from ..memory.knock import (
    already_delivered,
    claim_knock,
    consume_knock,
    list_knocks,
    reclaim_stale_claims,
    release_knock,
)

logger = logging.getLogger(__name__)

# Poll interval (seconds)
POLL_SECONDS = 30

# How long to wait between knock wake attempts (prevent spam)
COOLDOWN_SECONDS = 120

#: 认领租约（秒）—— 认领后这么久还没被消费（崩溃 / 卡住）⇒ 放回重投
CLAIM_LEASE_SECONDS = 300


async def _has_knocks(db_path: str, agent_profile: str) -> list[dict]:
    """（历史名 · 测试/诊断用）本智能体**定向**的待消费 knock 信封.

    实现委托 :func:`shepherd.memory.knock.list_knocks` —— 只读
    ``scope='agent:<profile>'`` 的 pending 行（广播不在唤醒面内）。
    """
    return list_knocks(db_path, agent_profile)


@dataclass
class KnockPoller:
    """knock 消费者（单 profile）· Per-profile knock consumer.

    ``wake`` 由宿主注入：收到一条（已认领的）knock 信封后**唤醒本体**的回调
    （网关侧 = 合成入站进本体管线）。回调抛异常 ⇒ 认领放回、下轮重试。
    ``is_busy`` 由宿主注入：目标智能体是否正在跑一轮（情形 A 的判据）。
    """

    agent_profile: str
    db_path: str
    wake: Callable[[dict[str, Any]], Any]
    is_busy: Callable[[], bool] | None = None
    claimer: str = ""
    interval: float = POLL_SECONDS
    cooldown: float = COOLDOWN_SECONDS
    lease_seconds: float = CLAIM_LEASE_SECONDS
    limit: int = 10

    #: 计数器（运维 / 测试）
    woken: int = field(default=0, init=False)
    deferred: int = field(default=0, init=False)
    collected: int = field(default=0, init=False)
    errors: int = field(default=0, init=False)
    _last_attempt_at: float = field(default=0.0, init=False)

    def __post_init__(self) -> None:
        if not self.claimer:
            self.claimer = f"gateway:{self.agent_profile}"

    # ── 判据 ────────────────────────────────────────────────

    def _target_busy(self) -> bool:
        """目标是否正在跑（情形 A）· Is a turn in flight?

        判不出来 ⇒ **按忙处理**（不唤醒）：「多等一轮」的代价远小于「插进一轮正在跑
        的对话里」—— 那一条 knock 照样会在下一轮被共享记忆注入读到。
        """
        if self.is_busy is None:
            return False
        try:
            return bool(self.is_busy())
        except Exception as exc:  # noqa: BLE001 - 判据坏掉 ⇒ 保守不唤醒
            self.errors += 1
            logger.warning(
                "KnockPoller: busy 判据故障，本次按「忙」处理（不唤醒）: %s", exc
            )
            return True

    def _in_cooldown(self) -> bool:
        return bool(self._last_attempt_at) and (
            (time.time() - self._last_attempt_at) < self.cooldown
        )

    # ── 一轮 ────────────────────────────────────────────────

    async def poll_once(self) -> int:
        """扫一轮：清理已投递行 → 必要时唤醒一次（返回本轮唤醒次数）."""
        # ① 崩溃恢复：租约过期的认领行放回 pending（不丢）
        try:
            reclaimed = reclaim_stale_claims(
                self.db_path, self.agent_profile, ttl_seconds=self.lease_seconds
            )
            if reclaimed:
                logger.info("KnockPoller: reclaimed %d stale claim(s)", reclaimed)
        except Exception as exc:  # noqa: BLE001 - 收尾失败不拖垮本轮
            self.errors += 1
            logger.warning("KnockPoller: reclaim_stale_claims failed: %s", exc)

        # ② 游标 = 共享记忆注入的进度（越过本行 ⇒ 已在下一轮投过 = 情形 A）
        try:
            cursor = UnreadCursor(self.db_path).get_state(self.agent_profile)
        except Exception as exc:  # noqa: BLE001 - 读不到游标 ⇒ 当作「都没投过」
            self.errors += 1
            logger.warning("KnockPoller: 游标读取失败（按未投递处理）: %s", exc)
            cursor = ("1970-01-01 00:00:00", "")

        knocks = list_knocks(self.db_path, self.agent_profile, limit=self.limit)
        woken = 0
        for knock in knocks:
            memory_id = str(knock.get("_memory_id") or "")
            if not memory_id:
                continue

            # ③ 已被共享记忆注入消费 ⇒ 只收尾删除，**不再唤醒**（不重复投递）
            if already_delivered(knock, cursor):
                if consume_knock(self.db_path, memory_id):
                    self.collected += 1
                    logger.info(
                        "KnockPoller: knock already delivered to the next turn, "
                        "collected id=%s event=%s (no wake)",
                        memory_id, knock.get("event"),
                    )
                continue

            # ④ 情形 A：目标正在跑 ⇒ 不唤醒（下一轮注入会交付它）
            if self._target_busy():
                self.deferred += 1
                logger.info(
                    "KnockPoller: target busy → defer knock id=%s event=%s "
                    "(delivered on next turn, no wake)",
                    memory_id, knock.get("event"),
                )
                break

            # ⑤ 冷却（一次唤醒尝试后至少隔 cooldown 秒）
            if self._in_cooldown():
                break

            # ⑥ 认领（CAS 唯一赢家）—— 认领态不进共享记忆注入
            claimed = claim_knock(self.db_path, memory_id, claimer=self.claimer)
            if claimed is None:
                continue  # 已被别的消费者拿走 / 状态已变 ⇒ 不重复唤醒
            self._last_attempt_at = time.time()

            # ⑦ 唤醒本体；失败 ⇒ 放回 pending（下轮重试，不丢）
            try:
                result = self.wake(claimed)
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:  # noqa: BLE001 - 单条失败不拖垮循环
                self.errors += 1
                logger.warning(
                    "KnockPoller: wake failed id=%s event=%s → released for retry: %s",
                    memory_id, knock.get("event"), exc,
                )
                try:
                    release_knock(self.db_path, memory_id)
                except Exception as rel_exc:  # noqa: BLE001 - 放回失败由租约兜底
                    logger.warning(
                        "KnockPoller: release failed id=%s（租约到期后自动重投）: %s",
                        memory_id, rel_exc,
                    )
                continue

            # ⑧ 唤醒已交付 ⇒ 消费（删行）：不会再被当共享记忆行投一次
            consume_knock(self.db_path, memory_id)
            self.woken += 1
            woken += 1
            logger.info(
                "KnockPoller: woke host for knock id=%s event=%s from=%s",
                memory_id, claimed.get("event"), claimed.get("from_agent"),
            )
            # 一条 knock 一次唤醒；下一条等下一轮（冷却之后）
            break
        return woken

    async def run(self, stop: Any = None) -> None:
        """循环消费（``stop`` 为 ``asyncio.Event`` 时按其停止）· Run the loop."""
        logger.info(
            "KnockPoller started: profile=%s interval=%ss claimer=%s",
            self.agent_profile, self.interval, self.claimer,
        )
        while True:
            if stop is not None and getattr(stop, "is_set", lambda: False)():
                break
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                logger.info("KnockPoller: cancelled")
                raise
            except Exception:
                self.errors += 1
                logger.exception("KnockPoller: poll error（本轮跳过，下轮重试）")
            if stop is not None and getattr(stop, "is_set", lambda: False)():
                break
            await asyncio.sleep(self._sleep_seconds())

    def _sleep_seconds(self) -> float:
        """本轮结束后睡多久：间隔，或冷却剩余（取大）."""
        base = max(1.0, float(self.interval))
        if self._last_attempt_at:
            remaining = float(self.cooldown) - (time.time() - self._last_attempt_at)
            if remaining > base:
                return remaining
        return base


async def run_knock_poller(
    *,
    db_path: str,
    agent_profile: str,
    wake: Callable[[dict[str, Any]], Any],
    is_busy: Callable[[], bool] | None = None,
    claimer: str = "",
    interval: float = POLL_SECONDS,
    cooldown: float = COOLDOWN_SECONDS,
    lease_seconds: float = CLAIM_LEASE_SECONDS,
    limit: int = 10,
    stop: Any = None,
) -> None:
    """knock 消费循环（**网关生命周期入口** · ``run_feishu._start_knock_consumer``）.

    永不返回（除非 ``stop`` 置位 / 任务被取消）。唤醒成功与否都不抛出 —— 单条失败
    放回 pending、轮询异常记日志后继续（见模块头「生命周期」）。
    """
    poller = KnockPoller(
        agent_profile=agent_profile,
        db_path=db_path,
        wake=wake,
        is_busy=is_busy,
        claimer=claimer,
        interval=interval,
        cooldown=cooldown,
        lease_seconds=lease_seconds,
        limit=limit,
    )
    await poller.run(stop=stop)
