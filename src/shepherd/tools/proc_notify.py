"""后台任务的通知与事件限速 · Notifications & event rate limiting（设计 §5.2）。

「完成 / 失败看得见」是长任务的第 3 个承诺；「通知洪水」是它的对偶陷阱：
**洪水比不通知更糟** —— 人被淹了以后，连真通知也看不见。所以本模块把两件事
放在一起做，因为它们是同一个问题的两面：

  ① **完成通知必须必达**（纪律 2）：进程结束时主动推一条 —— 成功 / 失败 +
     退出码 + 尾部（截断）。失败**不许静默**：静默失败正是「丢了没人知道」的温床。
     它**不受**限速影响（一次任务只发一条，本来就不是洪水源）。
  ② **命中通知必须限速**（纪律 5）：关键字监听的逐条命中会随输出量线性增长
     （一条每秒打印一行的任务十秒就够刷爆聊天）⇒ 同一「任务 × 关键字」
     ``PROC_HIT_COOLDOWN`` 秒内只报一次；累计到 ``PROC_HIT_DEGRADE_AFTER``
     次 ⇒ **降级为「仅在结束时通知」**（只发一次降级通告，之后的命中只计数）。

投递走**既有投递层**（不另立通道）· Delivery reuses the existing layer:

  本模块**不**import 投递层、也**不**import 句柄层 —— 它只持有一个
  :func:`set_sink` 注入的 sink ``fn(kind, text, critical)``：

    · 网关注入 ⇒ 成功 / 命中进**工具消息组**（灰字进度形态），
      失败 / 失联走**必达通道**（``critical=True``）。
    · 未注入（CLI / 测试 / 单实例）⇒ 回落 ``stderr`` 一行
      ``[proc-notify] …`` —— **留痕不依赖接线**，绝不静默丢弃。

失败语义 · Fail-open 的反面——**fail-loud**：通知失败（sink 抛异常）会在
``stderr`` 留一行，然后继续；通知层**绝不**成为工具面上的新故障点。

Design: docs/design/tool-system.md §5.2（纪律 2 完成/失败必须可见 · 纪律 5 事件限速）
"""

from __future__ import annotations

import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .tool_limits import (
    proc_hit_cooldown,
    proc_hit_degrade_after,
)

# ── 通知种类 · Notification kinds ───────────────────────────────────────────
#: 任务结束（成功或失败）—— **必达**，一次任务只发一条
KIND_FINISH = "finish"
#: 关键字命中 —— **限速**（冷却 + 降级），可被丢弃
KIND_HIT = "hit"
#: 留痕（句柄失效等）—— 低可见度，但**必须留下痕迹**
KIND_TRACE = "trace"

#: sink 形参 · sink signature: ``fn(kind, text, critical) -> None``
Sink = Callable[[str, str, bool], None]

#: 模块级 sink（网关注入）· Module-level sink, injected by the gateway.
_SINK: Optional[Sink] = None

#: 未注入 sink 时的**兜底出厂口**（stderr ⇒ journald 可见）
_TRACE_PREFIX = "[proc-notify]"


def set_sink(fn: Optional[Sink]) -> None:
    """注入通知投递点 · Inject the notification sink（测试 / 网关启动时调用）。

    Args:
        fn: ``fn(kind, text, critical) -> None``；``None`` ⇒ 注销（回落到 stderr 留痕）。
    """
    global _SINK
    _SINK = fn


def get_sink() -> Optional[Sink]:
    """当前投递点（未注入 ⇒ ``None``）· Current sink, or ``None``."""
    return _SINK


def _stderr_trace(kind: str, text: str, critical: bool) -> None:
    """兜底留痕：一行，带前缀与种类 —— 接线缺失不等于**静默**。"""
    flag = "!" if critical else "-"
    print(f"{_TRACE_PREFIX}[{flag}][{kind}] {text}", file=sys.stderr, flush=True)


def emit(kind: str, text: str, *, critical: bool = False, proc_id: str = "") -> None:
    """把一条通知投出去 · Deliver one notification（**永不抛异常**）。

    Args:
        kind: :data:`KIND_FINISH` / :data:`KIND_HIT` / :data:`KIND_TRACE`。
        text: 人类可读正文（多行允许）。
        critical: ``True`` ⇒ 投递层走**必达通道**（失败 / 失联 / 降级通告）；
            ``False`` ⇒ 走常规通道（工具消息组灰字）。
        proc_id: 关联句柄（仅用于留痕与排障，投递层可忽略）。

    Returns:
        ``None`` —— 投递失败也**不抛**：通知层不该成为工具面的新故障点。
        但失败会在 stderr 留一行（**fail-loud**，不是 fail-silent）。
    """
    sink = _SINK
    if sink is None:
        _stderr_trace(kind, text, critical)
        return
    try:
        sink(kind, text, critical)
    except Exception as exc:  # noqa: BLE001 - 投递异常绝不冒泡到工具面
        _stderr_trace(kind, f"{text}\n（投递失败：{exc}）", critical)


# ═══════════════════════════════════════════════════════
# 命中限速 · Hit rate limiting
# ═══════════════════════════════════════════════════════


@dataclass
class HitState:
    """一个「任务 × 关键字」的命中账本 · Ledger for one (task, pattern) pair."""

    #: 累计命中次数（**含被限速丢掉的** —— 限速是「不逐条报」，不是「没发生」）
    total: int = 0
    #: 上一次**真正报出去**的时刻（单调时钟）
    last_ts: float = 0.0
    #: 是否已降级为「仅在结束时通知」
    degraded: bool = False
    #: 被限速 / 降级丢掉的通知条数（结束时如实汇总，不许假装一次没发生）
    suppressed: int = 0
    #: 首次命中的那一行（结束时回顾用）
    first_line: str = ""

    def describe(self) -> str:
        """一行账本摘要 · One-line ledger summary."""
        if self.total == 0:
            return ""
        bits = [f"命中 {self.total} 次"]
        if self.suppressed:
            bits.append(f"{self.suppressed} 条被限速")
        if self.degraded:
            bits.append("已降级为仅在结束时通知")
        return "，".join(bits)


class Notifier:
    """通知限速器 · Rate limiter for hit notifications（**完成通知不受它管**）.

    时限判定用**单调时钟**（``time.monotonic``）：墙上时钟被 NTP 校正过就会
    出现「冷却窗口变成负的」这类脏数据，而冷却窗口不该受对时影响。
    ``clock`` 可注入 ⇒ 判据不必真等 15 秒（否则测试只能靠 ``sleep`` —— 那是
    本卡正在消灭的东西）。
    """

    def __init__(
        self,
        *,
        cooldown: int | None = None,
        degrade_after: int | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cooldown = cooldown
        self._degrade_after = degrade_after
        self._clock = clock
        self._hits: dict[tuple[str, str], HitState] = {}
        #: 已经报过「降级通告」的任务（通告只发一次，之后的命中只计数）
        self._announced: set[str] = set()

    # ── 生效边界（现读，便于 env 热调）· Effective limits, read live ──
    @property
    def cooldown(self) -> int:
        return proc_hit_cooldown() if self._cooldown is None else int(self._cooldown)

    @property
    def degrade_after(self) -> int:
        return proc_hit_degrade_after() if self._degrade_after is None else int(self._degrade_after)

    # ── 账本 · Ledger ───────────────────────────────────────────────────
    def state(self, proc_id: str, pattern: str) -> HitState:
        """取（必要时建）某一对「任务 × 关键字」的账本 · Get-or-create a ledger."""
        key = (str(proc_id or ""), str(pattern or ""))
        st = self._hits.get(key)
        if st is None:
            st = HitState()
            self._hits[key] = st
        return st

    def states_for(self, proc_id: str) -> dict[str, HitState]:
        """某任务下**全部**关键字的账本 · All ledgers of one task."""
        pid = str(proc_id or "")
        return {pat: st for (p, pat), st in self._hits.items() if p == pid}

    def forget(self, proc_id: str) -> None:
        """丢掉某任务的账本（句柄回收时同批调用，防内存泄漏）· Drop a task's ledgers."""
        pid = str(proc_id or "")
        for key in [k for k in self._hits if k[0] == pid]:
            self._hits.pop(key, None)
        self._announced.discard(pid)

    def reset(self) -> None:
        """清空全部账本（测试 / 换实例）· Clear every ledger."""
        self._hits.clear()
        self._announced.clear()

    # ── 命中 · Note a hit ───────────────────────────────────────────────
    def note_hit(
        self, proc_id: str, pattern: str, line: str = "", *, now: float | None = None
    ) -> Optional[str]:
        """记一次命中，返回**该报的文本**（不报 ⇒ ``None``）· Note a hit.

        判定顺序（顺序本身是判据 —— 换了顺序条数就不同）：

          1. 已降级 ⇒ 只计数、``None``
          2. 累计命中达到 ``degrade_after`` ⇒ **现在就降级**：发一次降级通告
             （``None`` 之前的那一条 —— 通告不是命中通知，是**状态变更**）
          3. 距上次**真正报出**不足 ``cooldown`` ⇒ 只计数、``None``
          4. 其余 ⇒ 报出去，刷新 ``last_ts``

        Args:
            proc_id: 句柄。
            pattern: 关键字。
            line: 命中的那一行原文（会截断后附在通知里）。
            now: 注入时钟（缺省用 ``self._clock()``）。

        Returns:
            要投递的文本；``None`` ⇒ 本次被限速（**账本仍记着**，结束时会汇总）。
        """
        pid = str(proc_id or "")
        pat = str(pattern or "")
        if not pid or not pat:
            return None
        st = self.state(pid, pat)
        st.total += 1
        if not st.first_line:
            st.first_line = _clip(line)

        # 1. 已降级 ⇒ 只计数
        if st.degraded:
            st.suppressed += 1
            return None

        # 2. 到达降级阈值 ⇒ 发**唯一一条**降级通告
        if st.total >= self.degrade_after:
            st.degraded = True
            st.suppressed += 1
            if pid not in self._announced:
                self._announced.add(pid)
                return self.degrade_text(pid, pat, st)
            return None

        # 3. 冷却窗口内 ⇒ 只计数（**不丢事实**）
        ts = self._clock() if now is None else now
        if ts - st.last_ts < self.cooldown:
            st.suppressed += 1
            return None

        # 4. 报出去
        st.last_ts = ts
        return self.hit_text(pid, pat, st, line)

    # ── 文案 · Copy ─────────────────────────────────────────────────────
    def hit_text(self, proc_id: str, pattern: str, st: HitState, line: str) -> str:
        """命中通知文案 · Hit-notification copy."""
        return (
            f"🔔 关键字命中 · `{proc_id}` ← `{pattern}`"
            f"（第 {st.total} 次）\n{_clip(line)}"
        )

    def degrade_text(self, proc_id: str, pattern: str, st: HitState) -> str:
        """降级通告文案 · Degradation notice（**必要**：不然「怎么不报了」无从解释）."""
        return (
            f"🔇 命中通知降级 · `{proc_id}` ← `{pattern}` 已累计 {st.total} 次"
            f"（阈值 {self.degrade_after}）⇒ **此后只在任务结束时通知**，"
            f"不再逐条打扰。要逐条看输出请用 `process(action=\"log\", …)`。"
        )

    def summary(self, proc_id: str) -> str:
        """某任务的命中账本一行汇总（完成通知里带上）· One-line hit summary."""
        parts = [
            f"`{pat}` {st.describe()}"
            for pat, st in sorted(self.states_for(proc_id).items())
            if st.total
        ]
        if not parts:
            return ""
        return "命中账本 · hits: " + "；".join(parts)

    def suppressed_total(self, proc_id: str) -> int:
        """某任务被限速 / 降级丢掉的通知总条数 · Suppressed notification count."""
        return sum(st.suppressed for st in self.states_for(proc_id).values())


def _clip(text: str, limit: int = 200) -> str:
    """命中行截断（单行超长也不炸上下文）· Clip a hit line."""
    one = " ".join(str(text or "").split())
    return one if len(one) <= limit else one[: limit - 1] + "…"


# ═══════════════════════════════════════════════════════
# 完成通知 · Completion notification
# ═══════════════════════════════════════════════════════

#: 状态词表（与句柄层同词 —— 这里**不复写**一份真源，只做呈现映射）
_STATE_LABEL = {
    "running": "在跑",
    "exited": "已结束",
    "lost": "已消失（拿不到退出码）",
}


def finish_notification(
    record: Any,
    *,
    tail: str = "",
    hit_summary: str = "",
    state_labels: dict[str, str] | None = None,
) -> tuple[str, bool]:
    """组装「任务结束」通知 · Build the completion notification.

    Args:
        record: **鸭子类型**的句柄记录（``proc_id`` / ``state`` / ``exit_code`` /
            ``pid`` / ``command`` / ``note`` / ``elapsed()``）—— 本模块刻意
            **不**import 句柄层（否则成环）。
        tail: 尾部输出（截断已在句柄层完成）。
        hit_summary: 命中账本汇总行（:meth:`Notifier.summary`）。
        state_labels: 状态词表覆盖（缺省用本模块的呈现映射）。

    Returns:
        ``(文本, 是否 critical)``。**rc ≠ 0 或 lost ⇒ critical** —— 失败 / 失联
        必须走必达通道；成功进工具消息组即可。
    """
    labels = state_labels or _STATE_LABEL
    state = str(getattr(record, "state", "") or "")
    rc = getattr(record, "exit_code", None)
    lost = state == "lost"
    critical = lost or (rc not in (None, 0))

    elapsed = ""
    try:
        elapsed = f" · 用时 {record.elapsed():.1f}s"
    except Exception:  # noqa: BLE001 - 呈现层缺字段不该影响通知本身
        elapsed = ""

    icon = "⚠️" if lost else ("❌" if critical else "✅")
    head = (
        f"{icon} 后台任务{'失联' if lost else ('失败' if critical else '完成')}"
        f" · `{getattr(record, 'proc_id', '')}`"
        f" · {labels.get(state, state)}"
        f"{f' · rc={rc}' if rc is not None else ''}"
        f" · pid={getattr(record, 'pid', '')}"
        f"{elapsed}"
    )
    lines = [head, f"命令 · command: `{getattr(record, 'command', '')}`"]
    note = str(getattr(record, "note", "") or "")
    if note:
        lines.append(f"↳ {note}")
    if hit_summary:
        lines.append(hit_summary)
    if lost:
        lines.append(
            "（进程提前消失且未由本句柄回收 —— **保留在表里**，不当作「还在跑」，"
            "也不悄悄丢掉）"
        )
    shown = len(tail.splitlines()) if tail.strip() else 0
    lines.append(f"── 尾部 {shown} 行 · last {shown} lines ──")
    lines.append(tail if tail.strip() else "(没有输出)")
    return "\n".join(lines), critical


# ═══════════════════════════════════════════════════════
# 本进程的单例 · The process-wide singleton
# ═══════════════════════════════════════════════════════

_NOTIFIER: Optional[Notifier] = None


def get_notifier() -> Notifier:
    """取本进程的通知限速器（惰性单例）· The notifier of **this** incarnation."""
    global _NOTIFIER
    if _NOTIFIER is None:
        _NOTIFIER = Notifier()
    return _NOTIFIER


def set_notifier(notifier: Optional[Notifier]) -> None:
    """换掉限速器（测试 / 隔离用）· Swap the notifier."""
    global _NOTIFIER
    _NOTIFIER = notifier


def reset_notifier() -> None:
    """丢弃当前限速器 —— 下一次 :func:`get_notifier` 拿到全新的（= 进程重启等价物）."""
    set_notifier(None)


def note_hit(proc_id: str, pattern: str, line: str = "", *, now: float | None = None) -> Optional[str]:
    """记一次命中并（按限速规则）投递 · Note a hit and deliver it if allowed.

    Returns:
        投递出去的文本；``None`` ⇒ 被限速 / 降级（**只是没报，事实仍在账本里**）。
    """
    text = get_notifier().note_hit(proc_id, pattern, line, now=now)
    if text is None:
        return None
    # 命中通告在降级那一条上是**状态变更**（≠ 命中通知）⇒ 走必达通道，
    # 否则「为什么不再报了」正好会被同样这条冷却窗口吞掉。
    critical = text.startswith("🔇")
    emit(KIND_HIT, text, critical=critical, proc_id=proc_id)
    return text


def notify_finish(record: Any, *, tail: str = "") -> tuple[str, bool]:
    """投递「任务结束」通知并返回文本 · Deliver the completion notification.

    **不受限速**：一次任务只发一条，本来就是必达的那一条（纪律 2）。
    """
    hits = get_notifier().summary(getattr(record, "proc_id", ""))
    text, critical = finish_notification(record, tail=tail, hit_summary=hits)
    emit(KIND_FINISH, text, critical=critical, proc_id=getattr(record, "proc_id", ""))
    return text, critical


def note_trace(text: str, proc_id: str = "") -> None:
    """留痕一条（不留痕的失败最难查）· Leave a durable trace."""
    emit(KIND_TRACE, text, critical=False, proc_id=proc_id)
