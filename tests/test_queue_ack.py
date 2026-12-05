"""排队中表情回执单测 · Unit tests for ``gateway/queue_ack.py``.

覆盖（设计 §1.5 / §1.7 验收 1-5）::

  ① 2.5s（此处用极短 delay 模拟）后出现 ``OneSecond``
  ② 等待不足 delay ⇒ 取消定时器，**不**出现表情（防闪烁）
  ③ 开跑 ⇒ 移除排队表情；收尾 ``note_finished`` 再兜底一次
  ④ 表情接口报错 / 返回失败 ⇒ 只吞掉，绝不抛给调用方
  ⑤ 移除失败 ⇒ 保留 handle，``note_finished`` 重试一次
  ⑥ LRU 上限（1024 默认，测试用小值）
  ⑦ 调用方不被阻塞（表情网络调用全在 worker 线程里）
  ⑧ 加表情途中被取消 ⇒ 加完立刻摘掉（不留孤儿表情）
"""

from __future__ import annotations

import asyncio
import threading
import time

from shepherd.gateway import queue_ack as queue_ack_module
from shepherd.gateway.adapter_base import SendResult
from shepherd.gateway.queue_ack import REACTION_QUEUED, QueueAck


def _wait(pred, timeout: float = 3.0) -> bool:
    """轮询等待条件成立（避免用固定 sleep 猜时序）."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.005)
    return bool(pred())


class _AsyncAdapter:
    """异步适配器桩（真实 ``FeishuAdapter`` 的接口形状）."""

    def __init__(
        self,
        *,
        send_ok: bool = True,
        remove_ok: bool = True,
        send_exc: Exception | None = None,
        remove_exc: Exception | None = None,
        gate: threading.Event | None = None,
    ) -> None:
        self.sent: list[tuple[str, str]] = []
        self.removed: list[tuple[str, str]] = []
        self._send_ok = send_ok
        self._remove_ok = remove_ok
        self._send_exc = send_exc
        self._remove_exc = remove_exc
        self._gate = gate
        self._seq = 0
        self._remove_attempts = 0

    async def send_reaction(self, message_id: str, emoji: str) -> SendResult:
        if self._gate is not None:
            # 让「加表情」悬停：测试在途取消
            await asyncio.get_running_loop().run_in_executor(None, self._gate.wait)
        if self._send_exc is not None:
            raise self._send_exc
        self._seq += 1
        self.sent.append((message_id, emoji))
        if not self._send_ok:
            return SendResult(success=False, error="simulated rejection")
        return SendResult(success=True, message_id=f"rid-{self._seq}")

    async def remove_reaction(self, message_id: str, reaction_id: str) -> bool:
        self._remove_attempts += 1
        if self._remove_exc is not None:
            raise self._remove_exc
        if not self._remove_ok and self._remove_attempts == 1:
            return False
        self.removed.append((message_id, reaction_id))
        return True


class _SyncAdapter:
    """同步适配器桩（无事件循环的实现也应支持）."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.removed: list[tuple[str, str]] = []

    def send_reaction(self, message_id: str, emoji: str) -> SendResult:
        self.sent.append((message_id, emoji))
        return SendResult(success=True, message_id="rid-sync")

    def remove_reaction(self, message_id: str, reaction_id: str) -> bool:
        self.removed.append((message_id, reaction_id))
        return True


# ── ① 到点才加表情 ────────────────────────────────────


def test_reaction_appears_only_after_the_delay():
    adapter = _AsyncAdapter()
    ack = QueueAck(delay=0.08)
    try:
        ack.note_queued("om_1", adapter, "oc_group")
        assert adapter.sent == [], "刚登记时不得加表情（防闪烁）"
        assert _wait(lambda: bool(adapter.sent)), "delay 之后必须出现排队表情"
        assert adapter.sent == [("om_1", REACTION_QUEUED)]
        assert adapter.sent[0][1] == "OneSecond", "emoji_type 大小写敏感"
        assert _wait(lambda: ack.state_of("om_1") == "reacted")
    finally:
        ack.reset()


# ── ② 等待不足 delay ⇒ 不出现表情 ─────────────────────


def test_short_wait_never_reacts():
    adapter = _AsyncAdapter()
    ack = QueueAck(delay=0.3)
    try:
        ack.note_queued("om_fast", adapter, "oc_group")
        ack.note_started("om_fast")  # 开跑远早于 delay
        time.sleep(0.45)  # 跨过 delay，确认定时器真的被取消
        assert adapter.sent == []
        assert adapter.removed == []
        assert len(ack) == 0, "终态登记项应被摘掉（表不无界增长）"
    finally:
        ack.reset()


# ── ③ 开跑移除 / 收尾兜底 ─────────────────────────────


def test_started_removes_the_queue_reaction():
    adapter = _AsyncAdapter()
    ack = QueueAck(delay=0.02)
    try:
        ack.note_queued("om_2", adapter, "oc_group")
        assert _wait(lambda: bool(adapter.sent))
        ack.note_started("om_2")
        assert _wait(lambda: adapter.removed == [("om_2", "rid-1")])
        assert _wait(lambda: len(ack) == 0)
    finally:
        ack.reset()


def test_finished_is_a_safety_net_when_started_removal_was_missed():
    adapter = _AsyncAdapter()
    ack = QueueAck(delay=0.02)
    try:
        ack.note_queued("om_3", adapter, "oc_group")
        assert _wait(lambda: bool(adapter.sent))
        # 跳过 note_started，直接收尾 ⇒ 残留表情必须被摘掉
        ack.note_finished("om_3")
        assert _wait(lambda: adapter.removed == [("om_3", "rid-1")])
    finally:
        ack.reset()


# ── ④ 异常 / 失败结果一律不外抛 ──────────────────────


def test_send_exception_is_swallowed():
    adapter = _AsyncAdapter(send_exc=RuntimeError("feishu down"))
    ack = QueueAck(delay=0.02)
    try:
        ack.note_queued("om_err", adapter, "oc_group")
        time.sleep(0.15)
        # 没有异常逃出去；状态落在 idle（不会永远停在 adding）
        assert ack.state_of("om_err") in ("idle", "reacted")
        ack.note_started("om_err")  # 也不许抛
        ack.note_finished("om_err")
    finally:
        ack.reset()


def test_rejected_send_result_is_swallowed():
    adapter = _AsyncAdapter(send_ok=False)
    ack = QueueAck(delay=0.02)
    try:
        ack.note_queued("om_rej", adapter, "oc_group")
        assert _wait(lambda: ack.state_of("om_rej") == "idle")
        assert adapter.sent == [("om_rej", REACTION_QUEUED)]
        ack.note_started("om_rej")
        assert adapter.removed == [], "没拿到 reaction_id 时无从移除"
    finally:
        ack.reset()


def test_remove_exception_is_swallowed():
    adapter = _AsyncAdapter(remove_exc=RuntimeError("boom"))
    ack = QueueAck(delay=0.02)
    try:
        ack.note_queued("om_rm_err", adapter, "oc_group")
        assert _wait(lambda: bool(adapter.sent))
        ack.note_started("om_rm_err")
        ack.note_finished("om_rm_err")  # 都不许抛
    finally:
        ack.reset()


# ── ⑤ 移除失败 ⇒ note_finished 重试一次 ───────────────


def test_remove_failure_keeps_handle_for_finished_retry():
    adapter = _AsyncAdapter(remove_ok=False)  # 第一次移除失败，之后成功
    ack = QueueAck(delay=0.02)
    try:
        ack.note_queued("om_retry", adapter, "oc_group")
        assert _wait(lambda: ack.state_of("om_retry") == "reacted")
        ack.note_started("om_retry")
        assert _wait(lambda: adapter._remove_attempts == 1)
        assert ack.state_of("om_retry") == "started", "移不掉 ⇒ 保留 handle 等兜底"
        ack.note_finished("om_retry")
        assert _wait(lambda: adapter.removed == [("om_retry", "rid-1")])
        assert adapter._remove_attempts == 2
        assert _wait(lambda: len(ack) == 0)
    finally:
        ack.reset()


# ── ⑥ LRU 上限 ───────────────────────────────────────


def test_lru_cap_bounds_the_registry():
    adapter = _AsyncAdapter()
    ack = QueueAck(delay=60.0, max_entries=8)
    try:
        for i in range(20):
            ack.note_queued(f"om_{i}", adapter, "oc_group")
        assert len(ack) == 8
        assert ack.state_of("om_0") == "", "最老的应被淘汰"
        assert ack.state_of("om_19") == "queued"
    finally:
        ack.reset()


# ── ⑦ 调用方不被阻塞 ─────────────────────────────────


def test_caller_is_never_blocked_by_reaction_io():
    gate = threading.Event()  # 加表情永远悬停在这里
    adapter = _AsyncAdapter(gate=gate)
    ack = QueueAck(delay=0.0)
    try:
        t0 = time.monotonic()
        ack.note_queued("om_block", adapter, "oc_group")
        time.sleep(0.05)  # 让 worker 真的走进网络调用
        ack.note_started("om_block")
        ack.note_finished("om_block")
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5, f"表情调用卡住了调用方（{elapsed:.2f}s）"
    finally:
        gate.set()
        ack.reset()


# ── ⑧ 加表情途中被取消 ⇒ 不留孤儿表情 ────────────────


def test_cancel_while_adding_removes_the_orphan_reaction():
    gate = threading.Event()
    adapter = _AsyncAdapter(gate=gate)
    ack = QueueAck(delay=0.0)
    try:
        ack.note_queued("om_race", adapter, "oc_group")
        assert _wait(lambda: ack.state_of("om_race") == "adding"), (
            "worker 应已进入「加表情」阶段"
        )
        ack.note_started("om_race")  # 此时还没拿到 reaction_id
        gate.set()  # 加表情完成 ⇒ 应该立刻被摘掉
        assert _wait(lambda: adapter.removed == [("om_race", "rid-1")])
    finally:
        gate.set()
        ack.reset()


# ── ⑨ 同步适配器 / 模块级单例 ────────────────────────


def test_requeue_same_message_replaces_the_stale_reaction():
    """同一条消息重复登记（极少见）⇒ 旧表情交 worker 摘掉，不留两个排队徽章."""
    adapter = _AsyncAdapter()
    ack = QueueAck(delay=0.02)
    try:
        ack.note_queued("om_dup", adapter, "oc_group")
        assert _wait(lambda: len(adapter.sent) == 1)
        ack.note_queued("om_dup", adapter, "oc_group")
        assert _wait(lambda: adapter.removed == [("om_dup", "rid-1")])
        assert _wait(lambda: len(adapter.sent) == 2), "重复登记应重新走定时器"
        ack.note_started("om_dup")
        assert _wait(lambda: adapter.removed[-1] == ("om_dup", "rid-2"))
    finally:
        ack.reset()


def test_sync_adapter_is_supported():
    adapter = _SyncAdapter()
    ack = QueueAck(delay=0.02)
    try:
        ack.note_queued("om_sync", adapter, "oc_group")
        assert _wait(lambda: bool(adapter.sent))
        ack.note_started("om_sync")
        assert _wait(lambda: adapter.removed == [("om_sync", "rid-sync")])
    finally:
        ack.reset()


def test_module_level_helpers_delegate_to_the_singleton():
    adapter = _SyncAdapter()
    singleton = queue_ack_module.get_ack()
    assert isinstance(singleton, QueueAck)
    try:
        queue_ack_module.note_queued("om_mod", adapter, "oc_group")
        queue_ack_module.note_started("om_mod")
        queue_ack_module.note_finished("om_mod")
    finally:
        singleton.reset()
        assert len(singleton) == 0


def test_start_before_queue_does_not_leave_a_stale_reaction():
    """先开跑、后登记（submit 返回与 note_queued 之间的窗口）⇒ 不得再挂表情."""
    adapter = _AsyncAdapter()
    ack = QueueAck(delay=0.02)
    try:
        ack.note_started("om_race")
        ack.note_queued("om_race", adapter, "oc_group")
        time.sleep(0.12)
        assert adapter.sent == [], "已开跑的消息不应再出现排队表情"
        assert ack.state_of("om_race") == ""
    finally:
        ack.reset()


def test_evicted_while_adding_removes_the_orphan():
    """加表情途中被 LRU 淘汰 ⇒ 拿到 reaction_id 后立刻摘掉，不留孤儿."""
    gate = threading.Event()
    adapter = _AsyncAdapter(gate=gate)
    ack = QueueAck(delay=0.01, max_entries=1)
    try:
        ack.note_queued("om_A", adapter, "oc_group")
        assert _wait(lambda: ack.state_of("om_A") == "adding"), ack.state_of("om_A")
        ack.note_queued("om_B", adapter, "oc_group")  # 挤出 om_A
        gate.set()
        assert _wait(lambda: any(m == "om_A" for m, _ in adapter.removed)), adapter.removed
    finally:
        gate.set()
        ack.reset()
