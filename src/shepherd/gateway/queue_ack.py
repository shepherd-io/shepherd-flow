"""排队中回执（``OneSecond`` 表情）· Queue-ack reactions for queued messages.

为什么需要它 · Why::

    群聊并发上限（默认 2）之外的入站消息只躺在 lane 队列里 —— 不开线程、
    不加表情、不发回执。用户看到的是「发了没反应」，与机器人挂掉无法区分。
    :mod:`topic_lanes` 的 ``submit()`` 现在会把「这条是立刻开跑，还是排在后面」
    说出来（``started`` / ``running`` / ``waiting``），本模块负责把「排上了队」
    这件事**可见化**成一个表情。

    · 排队中 ⇒ ``OneSecond``（语义「稍等一下」）
    · 处理中 ⇒ ``Typing``（既有 ``FeishuAdapter.on_processing_start``，本模块不碰）
    · 失败　 ⇒ ``CrossMark``（既有 ``on_processing_complete``，本模块不碰）

为什么 2.5 秒才加 · Why the delay::

    很多「排队」只有几百毫秒。一提交就加、一开跑就删 ⇒ 表情闪一下，比没有更糟。
    所以：``note_queued`` 只起定时器；``delay`` 内 ``note_started`` 到达 ⇒ 取消，
    **什么都不加**。

线程模型 · Threading::

    note_queued()  ← 调用方线程（ws 事件线程 / 调度线程）：只登记 + 起 Timer
    Timer 到期      ← 只把「加表情」投进**本模块自己的**单线程 worker，随即退出
    worker          ← 串行执行全部表情调用（send/remove），顺序天然 = 投递顺序
    note_started()  ← lane 线程：只改状态 + 投递移除（**毫秒级返回**）

    🔴 纪律：表情接口的每一次网络调用都在 worker 线程里；调用方（lane / ws 事件
    循环）**从不**等待表情接口 —— 表情只是提示，绝不能卡住消息处理。

失败语义 · Failure semantics::

    · 加表情失败（频控 / 权限 / 网络）⇒ 只 warning，**绝不抛给调用方**
    · 移除失败 ⇒ 保留 handle（``note_finished`` 再试一次）；仍失败则放弃
    · 进程重启 ⇒ 内存表丢失，残留表情不会被清理。可接受：表情不是状态机。

设计全文：群聊排队反馈与共享会话改造 第 1 节。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import queue as _queue
import threading
from collections import OrderedDict
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

#: 排队中使用的飞书 ``emoji_type``（**大小写敏感**，不是 Unicode 字符）
REACTION_QUEUED = "OneSecond"

#: 排队多久之后才把「等一下」显示出来（防闪烁）
DEFAULT_DELAY = 2.5

#: 内存表上限（LRU）—— 长跑进程不能无界增长
MAX_ENTRIES = 1024

# 状态机（_:obj:`_Entry.state`）
_QUEUED = "queued"        # 已登记，定时器在跑
_ADDING = "adding"        # worker 正在加表情（期间可能被取消）
_REACTED = "reacted"      # 表情已加上，reaction_id 在手
_IDLE = "idle"            # 加表情失败 / 已移除
_STARTED = "started"      # 已开跑（排队表情该消失）
_FINISHED = "finished"    # 处理结束（兜底清理）


class _Entry:
    """一条排队消息的登记项（timer / reaction_id / state）."""

    __slots__ = ("timer", "reaction_id", "state", "adapter", "chat_id")

    def __init__(self, adapter: Any, chat_id: str) -> None:
        self.timer: Optional[threading.Timer] = None
        self.reaction_id: Optional[str] = None
        self.state: str = _QUEUED
        self.adapter = adapter
        self.chat_id = chat_id


class QueueAck:
    """排队中表情的登记表 + 单 worker 执行器 · Queue-ack registry + worker.

    Args:
        delay: 排队多久之后才加表情（秒）。单测传很小的值。
        max_entries: LRU 上限。
        name: worker 线程名前缀（排错用）。
    """

    def __init__(
        self,
        *,
        delay: float = DEFAULT_DELAY,
        max_entries: int = MAX_ENTRIES,
        name: str = "queue-ack",
    ) -> None:
        self.delay = float(delay)
        self.max_entries = max(1, int(max_entries))
        self._name = name
        self._lock = threading.Lock()
        self._entries: "OrderedDict[str, _Entry]" = OrderedDict()
        # 已开跑 / 已结束的消息墓碑：`submit()` 返回与 `note_queued()` 之间存在
        # 窗口，lane 可能先取走消息并调用 `note_started`。没有墓碑的话，随后
        # 的登记会为一条已经在处理的消息起定时器，2.5s 后挂上排队表情且无人
        # 移除。有界（与 LRU 同上限），只存 message_id。
        self._seen: "OrderedDict[str, None]" = OrderedDict()
        self._ops: "_queue.Queue[Callable[[], None]]" = _queue.Queue()
        self._worker: Optional[threading.Thread] = None
        self._worker_lock = threading.Lock()

    # ── 公开 API ────────────────────────────────────────

    def note_queued(self, message_id: str, adapter: Any, chat_id: str = "") -> None:
        """登记一条「排队中」的消息，起 ``delay`` 秒定时器 · Register a queued item.

        调用方**不会**被阻塞：这里只起一个守护 Timer。``delay`` 内若
        :meth:`note_started` 到达 ⇒ 定时器被取消，表情**不会**出现（防闪烁）。
        """
        mid = str(message_id or "")
        if not mid or adapter is None:
            return
        try:
            with self._lock:
                if mid in self._seen:
                    # 该条已经开跑 / 已结束（submit 返回与登记之间的窗口）⇒
                    # 不再起定时器，否则会给已处理的消息挂上排队表情
                    return
                old = self._entries.pop(mid, None)
                stale_rid = old.reaction_id if old is not None else None
                if old is not None:
                    if old.timer is not None:
                        old.timer.cancel()
                    if old.state == _ADDING:
                        # 旧条目的表情正在添加途中：标成终态，让 `_do_add` 拿到
                        # reaction_id 后自己摘掉（否则就是一个孤儿表情）
                        old.state = _FINISHED
                entry = _Entry(adapter, str(chat_id or ""))
                timer = threading.Timer(self.delay, self._on_timer, args=(mid, entry))
                timer.daemon = True
                entry.timer = timer
                self._entries[mid] = entry
                self._entries.move_to_end(mid)
                self._evict_locked()
            if stale_rid:
                # 同一条消息重复登记（极少见）：旧的排队表情交 worker 摘掉
                self._submit(self._do_remove, mid, old)
            timer.start()
        except Exception as exc:  # noqa: BLE001 - 回执失败绝不打断消息处理
            logger.warning("queue_ack: note_queued failed (%s): %s", mid, exc)

    def note_started(self, message_id: str) -> None:
        """该消息开跑 ⇒ 取消定时器，已加的表情交给 worker 移除 · Mark started."""
        self._stop(message_id, _STARTED)

    def note_finished(self, message_id: str) -> None:
        """兜底清理：处理结束后移除残留的排队表情 · Best-effort cleanup."""
        self._stop(message_id, _FINISHED)

    # 观测（测试 / 排错用）
    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def state_of(self, message_id: str) -> str:
        """当前登记状态（未登记 ⇒ 空串）."""
        with self._lock:
            entry = self._entries.get(str(message_id or ""))
            return entry.state if entry is not None else ""

    def reset(self) -> None:
        """清空登记表（取消定时器，不动已加的表情）—— 仅供测试 / 停机."""
        with self._lock:
            entries = list(self._entries.values())
            self._entries.clear()
            self._seen.clear()
        for entry in entries:
            if entry.timer is not None:
                entry.timer.cancel()

    # ── 内部：状态迁移 ──────────────────────────────────

    def _stop(self, message_id: str, state: str) -> None:
        """``started`` / ``finished`` 共用路径：取消定时器 + 排队移除."""
        mid = str(message_id or "")
        if not mid:
            return
        try:
            with self._lock:
                entry = self._entries.get(mid)
                if entry is None:
                    # 登记项不存在：可能是「先开跑、后登记」的窗口。留一条有界
                    # 墓碑，让随后到达的 note_queued 直接放弃
                    self._seen[mid] = None
                    self._seen.move_to_end(mid)
                    while len(self._seen) > self.max_entries:
                        self._seen.popitem(last=False)
                    return
                if entry.timer is not None:
                    entry.timer.cancel()
                # 正在「加表情」途中（网络调用已发出但还没拿到 reaction_id）⇒
                # 不能就此摘掉登记项：否则 rid 落地后无人保存、移除失败也无从重试
                # （孤儿 OneSecond）。保留到 `_do_add` 收尾时自行决定去留。
                adding = entry.state == _ADDING
                entry.state = state
                pending_rid = entry.reaction_id
                if not pending_rid and not adding:
                    # 没加过表情（且不会再加：_do_add 见到终态会自行放弃）
                    # ⇒ 登记项没有用处了，直接摘掉（表不无界增长）
                    self._entries.pop(mid, None)
            if pending_rid:
                self._submit(self._do_remove, mid, entry)
        except Exception as exc:  # noqa: BLE001
            logger.warning("queue_ack: note_%s failed (%s): %s", state, mid, exc)

    def _on_timer(self, mid: str, entry: _Entry) -> None:
        """Timer 到期：把「加表情」交给 worker（本线程随即退出，不碰网络）."""
        try:
            with self._lock:
                if self._entries.get(mid) is not entry:
                    return  # 已被 LRU 淘汰 / 重置
                if entry.state != _QUEUED:
                    return  # 已经开跑 / 已结束
            self._submit(self._do_add, mid, entry)
        except Exception as exc:  # noqa: BLE001
            logger.warning("queue_ack: timer failed (%s): %s", mid, exc)

    def _do_add(self, mid: str, entry: _Entry) -> None:
        """worker：加 ``OneSecond``（在网络调用前后各判一次状态）."""
        with self._lock:
            if self._entries.get(mid) is not entry or entry.state != _QUEUED:
                return  # 到期前已开跑 / 已结束 ⇒ 什么都不加（防闪烁）
            entry.state = _ADDING
            adapter = entry.adapter
        rid = self._safe_send(adapter, mid)
        with self._lock:
            owner = self._entries.get(mid) is entry
            entry.reaction_id = rid or None
            # 途中被取消（started/finished）**或**被 LRU 淘汰（登记项已不是我）
            superseded = entry.state != _ADDING or not owner
            if not superseded:
                entry.state = _REACTED if rid else _IDLE
            elif not rid and owner:
                # 途中被取消且根本没加上 ⇒ 登记项没有保留价值
                self._entries.pop(mid, None)
        if superseded and rid:
            # 加表情期间被取消 / 被淘汰 ⇒ 立刻摘掉，不留孤儿表情
            self._submit(self._do_remove, mid, entry)

    def _do_remove(self, mid: str, entry: _Entry) -> None:
        """worker：移除排队表情；终态下移不掉就放弃（非终态保留 handle 供重试）."""
        with self._lock:
            rid = entry.reaction_id
            adapter = entry.adapter
            state = entry.state
        if not rid:
            if state == _FINISHED:
                with self._lock:
                    if self._entries.get(mid) is entry:
                        self._entries.pop(mid, None)
            return
        ok = self._safe_remove(adapter, mid, rid)
        with self._lock:
            if entry.reaction_id == rid:
                entry.reaction_id = None if ok else rid
            if self._entries.get(mid) is entry:
                # 成功 ⇒ 摘掉；收尾（finished）时移不掉 ⇒ 放弃（不再留垃圾项）；
                # 只在「已开跑」这一非终态上保留 handle，等 note_finished 再试一次
                if ok or entry.state == _FINISHED:
                    self._entries.pop(mid, None)

    # ── 内部：执行器 ────────────────────────────────────

    def _submit(self, fn: Callable[..., None], *args: Any) -> None:
        """把一次表情调用投进 worker（非阻塞）."""
        self._ensure_worker()
        self._ops.put(lambda: fn(*args))

    def _ensure_worker(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        with self._worker_lock:
            if self._worker is not None and self._worker.is_alive():
                return
            self._worker = threading.Thread(
                target=self._worker_loop, daemon=True, name=f"{self._name}-worker"
            )
            self._worker.start()

    def _worker_loop(self) -> None:
        while True:
            op = self._ops.get()
            try:
                op()
            except Exception as exc:  # noqa: BLE001 - 一个操作失败不杀 worker
                logger.warning("queue_ack: worker op failed: %s", exc)

    # ── 内部：适配器调用（隔离一切异常）──────────────────

    def _safe_send(self, adapter: Any, mid: str) -> str:
        """加排队表情，返回 reaction_id（失败 ⇒ 空串，只 warning）."""
        fn = getattr(adapter, "send_reaction", None)
        if fn is None:
            return ""
        try:
            result = self._run(fn(mid, REACTION_QUEUED))
        except Exception as exc:  # noqa: BLE001
            logger.warning("queue_ack: send %s failed (%s): %s", REACTION_QUEUED, mid, exc)
            return ""
        if isinstance(result, bool):
            # 只有 True/False 的实现拿不到 reaction_id ⇒ 无法可靠移除，
            # 就当「没拿到 handle」（表情只是提示，留一个可接受的残留）
            return ""
        if not getattr(result, "success", False):
            logger.warning(
                "queue_ack: send %s rejected (%s): %s",
                REACTION_QUEUED,
                mid,
                getattr(result, "error", "") or "unknown",
            )
            return ""
        return str(getattr(result, "message_id", "") or "")

    def _safe_remove(self, adapter: Any, mid: str, rid: str) -> bool:
        """移除排队表情（失败 ⇒ False，只 warning）."""
        fn = getattr(adapter, "remove_reaction", None)
        if fn is None:
            return False
        try:
            return bool(self._run(fn(mid, rid)))
        except Exception as exc:  # noqa: BLE001
            logger.warning("queue_ack: remove reaction failed (%s): %s", mid, exc)
            return False

    @staticmethod
    def _run(value: Any) -> Any:
        """同步返回直接取；协程则在**本 worker 线程**里跑一个临时事件循环."""
        if inspect.iscoroutine(value):
            return asyncio.run(value)
        if inspect.isawaitable(value):

            async def _await(value: Any) -> Any:
                return await value

            return asyncio.run(_await(value))
        return value

    def _evict_locked(self) -> None:
        """LRU 淘汰（持锁调用）：取消定时器，丢弃登记（残留表情可接受）."""
        while len(self._entries) > self.max_entries:
            _old_mid, old_entry = self._entries.popitem(last=False)
            if old_entry.timer is not None:
                old_entry.timer.cancel()


# ── 模块级单例（run_feishu 的接线点）────────────────────
_ACK = QueueAck()


def note_queued(message_id: str, adapter: Any, chat_id: str = "") -> None:
    """登记「排队中」—— 非 ``started`` 的群聊条目调用（见 ``run_feishu._submit_msg``）."""
    _ACK.note_queued(message_id, adapter, chat_id)


def note_started(message_id: str) -> None:
    """lane 真正开跑 —— 先摘排队表情，再走原处理管线."""
    _ACK.note_started(message_id)


def note_finished(message_id: str) -> None:
    """处理收尾兜底清理."""
    _ACK.note_finished(message_id)


def get_ack() -> QueueAck:
    """取模块级单例（观测 / 测试用）."""
    return _ACK
