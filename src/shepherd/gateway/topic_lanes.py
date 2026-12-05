"""话题 lane 调度器 · Topic lanes — same topic serial, different topics parallel.

为什么需要它::

    群聊里每个话题是一段独立会话。旧的 ``_MSG_QUEUE`` 是**单 FIFO + 单 worker**：
    A 话题跑一个长任务时，B 话题的 @ 只能干等 —— 群里两个人在各自话题里提问
    却要排队（用户在 B 话题里看不到任何回应，以为 bot 卡死）。

    本模块把群聊**按话题分 lane**：同一 lane 内严格串行（会话历史不能乱序），
    不同 lane 并行，并发上限**可配**（默认 2）—— 8 个网关同时放开并发会打爆内存
    （见本仓 09-25 两羊同秒 OOM 的教训），所以上限是硬约束而不是「尽量」。

与既有队列的关系::

    私聊 / 非群聊**完全不走这里**（``_MSG_QUEUE`` + 单 worker 逐字不变）；
    群聊 lane 是**旁挂**的独立调度，不改变旧队列的语义与测试。

线程模型（全守护线程）::

    submit(topic, item)  →  "started" | "running" | "waiting"（三态，见 submit 文档）
        └─ 入 lane 队列；lane 未运行 ⇒ 标记待调度
    调度线程（1 条）
        └─ 有空位（< max_concurrency）⇒ 取出一个待调度 lane，起 lane 线程
    lane 线程（每条 lane 一条，跑完即退）
        └─ 循环取本 lane 的下一条 item 交给 handler（handler 串行）
"""

from __future__ import annotations

import logging
import queue
import threading
from collections import OrderedDict
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

#: 单次 ``join`` 的默认轮询粒度（秒）—— 只用于测试 / 优雅停机
_JOIN_POLL = 0.02


class TopicLanes:
    """同话题串行、不同话题并行的 lane 调度器 · Per-topic serial scheduler.

    Args:
        handler: ``handler(item)`` —— 处理单个队列条目（在 lane 线程里执行）。
            handler 抛异常**不会**杀死 lane：记 traceback 后继续下一条。
        max_concurrency: 同时运行的 lane 上限（``<1`` 归一成 1，即串行）。
        name: 线程名前缀（排错用）。
    """

    def __init__(
        self,
        handler: Callable[[Any], None],
        *,
        max_concurrency: int = 2,
        name: str = "topic-lane",
    ) -> None:
        self._handler = handler
        self.max_concurrency = max(1, int(max_concurrency or 1))
        self._name = name

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        #: topic → 待处理条目（FIFO）
        self._queues: "OrderedDict[str, queue.Queue]" = OrderedDict()
        #: 待调度的 topic（有积压但还没有 lane 线程）
        self._pending: "OrderedDict[str, None]" = OrderedDict()
        #: 正在跑的 topic
        self._running: set[str] = set()
        #: 累计调度过的 lane 数（观测 / 测试用）
        self._started = 0
        self._dispatcher: Optional[threading.Thread] = None
        self._closed = False

    # ── 公开 API ────────────────────────────────────────

    def submit(self, topic: str, item: Any) -> str:
        """投递一条消息到 ``topic`` 的 lane（同话题保序）· Enqueue into a lane.

        Returns:
            三态字符串（**判定与入队同一临界区**，不额外加锁）:

            - ``"started"`` —— 该话题没在跑（也没有待调度 lane），且当前有空位
            - ``"running"`` —— 该话题的 lane 已在跑 / 已在等调度，本条排在它后面
            - ``"waiting"`` —— 该话题没在跑，但没有空位，等别人让出名额

            调用方（``run_feishu._submit_msg``）据此决定要不要给「排队中」一个
            可见回执；调度语义本身**逐字不变**（返回值只是把已有状态说出来）。
        """
        key = (topic or "").strip() or "__default__"
        with self._cond:
            if self._closed:
                logger.warning("TopicLanes: closed — dropping item for topic %s", key)
                # 已停机 ⇒ 这条永远不会开跑；报「等待」而不是「开跑」，
                # 让调用方按「未开始」处理（不再谎称 started）。
                return "waiting"
            lane_q = self._queues.get(key)
            if lane_q is None:
                lane_q = queue.Queue()
                self._queues[key] = lane_q
            lane_q.put(item)
            if key in self._running or key in self._pending:
                # 该话题的 lane 已经在跑 / 已经排上调度 ⇒ 本条只能排在它后面
                state = "running"
            elif len(self._running) < self.max_concurrency:
                # 话题空闲 + 有空位 ⇒ 调度线程下一拍就会起 lane
                state = "started"
            else:
                state = "waiting"
            if key not in self._running:
                self._pending[key] = None
                self._pending.move_to_end(key)
            self._ensure_dispatcher()
            self._cond.notify_all()
            return state

    def active(self) -> int:
        """正在运行的 lane 数 · How many lanes are running right now."""
        with self._lock:
            return len(self._running)

    def pending(self) -> int:
        """有积压但还没开跑的 lane 数 · Lanes waiting for a slot."""
        with self._lock:
            return len(self._pending)

    def backlog(self) -> int:
        """全部 lane 里未处理的条目数 · Total queued items across lanes."""
        with self._lock:
            lanes = list(self._queues.values())
        return sum(lane_q.qsize() for lane_q in lanes)

    def idle(self) -> bool:
        """是否全部处理完（无积压、无运行 lane）· Fully drained?"""
        with self._lock:
            return not self._running and not self._pending

    def join(self, timeout: Optional[float] = None) -> bool:
        """等全部 lane 处理完 · Wait until every lane is drained.

        Returns:
            ``True`` = 已排空；``False`` = 超时（仍有积压）。
        """
        import time as _time

        deadline = None if timeout is None else _time.monotonic() + timeout
        while True:
            if self.idle():
                return True
            if deadline is not None and _time.monotonic() >= deadline:
                return False
            _time.sleep(_JOIN_POLL)

    def shutdown(self, wait: bool = True, timeout: Optional[float] = None) -> bool:
        """停止接收新任务，等已有任务收尾（进程退出 / 测试清理用）."""
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        if not wait:
            return True
        return self.join(timeout=timeout)

    # ── 内部：调度 ──────────────────────────────────────

    def _ensure_dispatcher(self) -> None:
        """确保调度线程在跑（持有 ``self._cond`` 时调用）."""
        if self._dispatcher is not None and self._dispatcher.is_alive():
            return
        self._dispatcher = threading.Thread(
            target=self._dispatch_loop, daemon=True, name=f"{self._name}-dispatch"
        )
        self._dispatcher.start()

    def _dispatch_loop(self) -> None:
        while True:
            with self._cond:
                while True:
                    if self._closed and not self._pending:
                        return
                    if self._pending and len(self._running) < self.max_concurrency:
                        topic = next(iter(self._pending))
                        self._pending.pop(topic, None)
                        self._running.add(topic)
                        self._started += 1
                        break
                    if self._closed and not self._running:
                        return
                    self._cond.wait(timeout=0.5)
                thread = threading.Thread(
                    target=self._run_lane,
                    args=(topic,),
                    daemon=True,
                    name=f"{self._name}-{self._started}",
                )
                thread.start()

    def _run_lane(self, topic: str) -> None:
        """一条 lane 的串行执行体（跑完即退）· Serial body of one lane.

        名额释放与「是否有积压」的判定**只在 finally 里做一次**（同一把锁）：
        队列空 ⇒ 释放名额并摘掉空 lane；仍有积压（异常退出，或恰在本 lane 判定
        空之后又来了新条目）⇒ 把该 topic 重新登记成待调度 ——
        「有积压但没人跑」是卡死，比「多起一条线程」严重得多。

        为什么不会同话题双开：``_running`` 里有这个 topic 时 ``submit`` 不会把它
        登记成 pending，而 finally 里的「释放名额 + 登记 pending」是同一段临界区
        ⇒ 调度器看不到「running 与 pending 同时含该 topic」的中间态。
        """
        try:
            while True:
                with self._lock:
                    lane_q = self._queues.get(topic)
                    if lane_q is None or lane_q.empty():
                        return
                    item = lane_q.get_nowait()
                try:
                    self._handler(item)
                except Exception:  # noqa: BLE001 - 单条失败不杀 lane
                    print(f"[topic-lane] unhandled error (topic={topic})", flush=True)
                    import traceback

                    traceback.print_exc()
        finally:
            with self._lock:
                remaining = self._queues.get(topic)
                has_more = bool(remaining is not None and not remaining.empty())
                if remaining is not None and not has_more:
                    # 摘掉空 lane：长跑之后 topic 表不无界增长
                    self._queues.pop(topic, None)
                self._running.discard(topic)
                if has_more and not self._closed:
                    self._pending[topic] = None
                self._cond.notify_all()
