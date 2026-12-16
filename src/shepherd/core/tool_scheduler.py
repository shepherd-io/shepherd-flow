"""宿主级工具调用调度器 · Host-side tool-call scheduler helpers.

设计 · Design: docs/design/tool-call-scheduling.md

两个可独立测试的部件（``core/loop.py`` 只做接线）：

  * :func:`plan_tool_groups` —— 纯函数：按 ``tool_calls`` 模型顺序切段。
    连续「并发安全（classifier 返回 ``True``）」的调用组成一个 ``parallel`` 组；
    其余每个调用是 ``single`` 组（单例）+ 顺序屏障；组之间严格串行。
  * :class:`ToolCallSequencer` —— 组内**模型顺序围栏**：审批/审计/落痕/pre 与
    post hooks 仍按模型顺序串行；**只有 dispatch + 工具主体**落在围栏之外
    真正重叠（滚动池按模型顺序启动，完成一个补一个）。

围栏是「分阶段游标」模型（四个阶段，全部按模型顺序推进）：

    STAGE_PRE_HOOK   0  pre hook + on_start 播报
    STAGE_PRE_EXEC   1  前置门禁（未知工具/未知参数/策略/审批 + 其落痕）
    STAGE_POST_EXEC  2  审计 + ToolCallRecord 落痕
    STAGE_POST_HOOK  3  post hook

每次调用在每个阶段：``await seq.wait(stage, i)`` 等到前面所有调用越过该阶段 →
执行阶段内容 → ``await seq.done(stage, i)`` 放开后一个调用。阶段之间的空隙就是
可以并发的工具主体（handler）。独占组不走调度器（``sequencer=None``），
行为与改造前逐字一致。

失败/取消语义：异常路径由 ``loop`` 侧调用 :meth:`abort` 把未经过的阶段标成
已完成，避免后面排队的调用永久等待；调度器绝不伪造任何未执行调用的结果。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

__all__ = [
    "STAGE_PRE_HOOK",
    "STAGE_PRE_EXEC",
    "STAGE_POST_EXEC",
    "STAGE_POST_HOOK",
    "STAGES",
    "ToolCallGroup",
    "plan_tool_groups",
    "ToolCallSequencer",
]

#: 阶段编号（组内模型顺序游标）· Stage ids for the per-group order cursors.
STAGE_PRE_HOOK = 0
STAGE_PRE_EXEC = 1
STAGE_POST_EXEC = 2
STAGE_POST_HOOK = 3
STAGES = 4


@dataclass(frozen=True)
class ToolCallGroup:
    """调度组 · One scheduling group.

    Attributes:
        kind: ``"parallel"``（连续并发安全调用，可重叠工具主体）或
              ``"single"``（独占调用/屏障，单例，池容量 1）。
        indices: 组内调用在 ``tool_calls`` 中的原下标（模型顺序，升序）。
    """

    kind: str
    indices: tuple[int, ...]


def plan_tool_groups(
    tool_calls: Sequence[Mapping[str, Any]],
    is_safe: Callable[[Mapping[str, Any]], bool],
) -> list[ToolCallGroup]:
    """按模型顺序切段 · Split ``tool_calls`` into parallel / single groups.

    Args:
        tool_calls: 模型返回的 tool_calls（模型原顺序；只读不修改）。
        is_safe: 一元判定 ``is_safe(tool_call) -> bool``；内部读的是
            ``ToolRegistry.is_concurrency_safe(name, input)``（fail-closed）。
            它自己抛异常时这里也兜底成 ``False``（独占）。

    Returns:
        组列表：连续的 safe 调用合并为一个 ``parallel`` 组；每个不安全调用单独
        一个 ``single`` 组（顺序屏障）；组之间严格串行，不合并跨屏障调用。
    """
    groups: list[ToolCallGroup] = []
    pending: list[int] = []
    for index, call in enumerate(tool_calls):
        try:
            safe = bool(is_safe(call))
        except Exception:  # noqa: BLE001 - 分类器坏了 ⇒ 独占（fail-closed）
            safe = False
        if safe:
            pending.append(index)
            continue
        if pending:
            groups.append(ToolCallGroup("parallel", tuple(pending)))
            pending = []
        groups.append(ToolCallGroup("single", (index,)))
    if pending:
        groups.append(ToolCallGroup("parallel", tuple(pending)))
    return groups


class ToolCallSequencer:
    """组内模型顺序围栏（分阶段游标）· Per-group, per-stage order fence.

    ``size`` 个调用（``index`` = 0..size-1，模型顺序）。用于并行组：每个调用在
    每个阶段先 :meth:`wait` 再 :meth:`done`；未进入某阶段的调用必须用
    :meth:`abort` 收尾，否则排在它后面的调用会在该阶段永久等待。

    线程/协程模型：只在单个事件循环里使用（``asyncio.Condition``）。
    """

    def __init__(self, size: int, *, stages: int = STAGES) -> None:
        self._size = max(0, int(size))
        self._stages = max(1, int(stages))
        self._done: list[set[int]] = [set() for _ in range(self._stages)]
        self._cursor: list[int] = [0] * self._stages
        self._closed = False
        self._cond = asyncio.Condition()

    @property
    def size(self) -> int:
        return self._size

    def _advance(self, stage: int) -> None:
        done = self._done[stage]
        cur = self._cursor[stage]
        while cur in done:
            cur += 1
        self._cursor[stage] = cur

    async def wait(self, stage: int, index: int) -> None:
        """等到 ``index`` 之前的调用都越过了 ``stage``（永不早于模型顺序）。"""
        if index <= 0:
            return
        async with self._cond:
            await self._cond.wait_for(lambda: self._cursor[stage] >= index)

    async def done(self, stage: int, index: int) -> None:
        """标记 ``(stage, index)`` 已越过；推进游标并唤醒等待者（幂等）。"""
        async with self._cond:
            self._done[stage].add(index)
            self._advance(stage)
            self._cond.notify_all()

    async def abort(self, index: int) -> None:
        """异常/未执行路径收尾：把 ``index`` 的所有未过阶段标成已完成。

        只用于「该调用不会再经过这些阶段」（blocked / 输入非法 / 抛异常）。
        不伪造任何工具结果 —— 只解开顺序游标，防止后续调用死等。
        """
        async with self._cond:
            for stage in range(self._stages):
                self._done[stage].add(index)
                self._advance(stage)
            self._cond.notify_all()


class RegistryOrderFence:
    """:class:`ToolCallSequencer` → ``ToolRegistry.execute(order_fence=...)`` 适配器.

    ``execute`` 只认识五个方法（见 registry.execute 的 Keyword Args）：
    ``wait_pre`` / ``finish_pre`` / ``wait_post`` / ``finish_post`` / ``skip_post``。
    它们分别对应 STAGE_PRE_EXEC 与 STAGE_POST_EXEC 两个阶段。
    """

    __slots__ = ("_seq", "_index")

    def __init__(self, sequencer: ToolCallSequencer, index: int) -> None:
        self._seq = sequencer
        self._index = int(index)

    async def wait_pre(self) -> None:
        await self._seq.wait(STAGE_PRE_EXEC, self._index)

    async def finish_pre(self) -> None:
        await self._seq.done(STAGE_PRE_EXEC, self._index)

    async def wait_post(self) -> None:
        await self._seq.wait(STAGE_POST_EXEC, self._index)

    async def finish_post(self) -> None:
        await self._seq.done(STAGE_POST_EXEC, self._index)

    async def skip_post(self) -> None:
        await self._seq.done(STAGE_POST_EXEC, self._index)
