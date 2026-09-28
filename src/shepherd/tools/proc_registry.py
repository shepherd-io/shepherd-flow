"""后台进程句柄登记表 · Background-process handle registry（设计 §5.2）。

一次长任务（构建 / 测试 / 部署 / 巡检 / 批量重启）必须同时满足三条 ——
**不占前台预算**、**有可引用的句柄**、**完成 / 失败看得见**。缺任何一条，
长任务就退化成「人肉轮询」：用 shell 手工把监督功能拼出来 ——

    nohup <cmd> > /tmp/x.log 2>&1 &    # 自己起后台
    sleep 240; tail -35 /tmp/x.log     # 盲等 + 捞尾巴
    pgrep -f "<cmd>" && echo running   # 探活当完成判据

实测动因：某部署近 400 次 ``terminal`` 调用里 **24 次**用 ``sleep`` 撑时间
（声明合计 ≈22 分钟），其中 9 次 ``sleep >= 60s``，且绝大多数「等满了」——
不是在等条件，是在赌时间。代价：盲等赌时间 / 吃掉前台预算 / ``pgrep`` ≠ 完成
（刚起、僵尸、命中自己都会骗人）/ ``tail`` 丢头部（错误恰好在头部）/
**没有句柄 ⇒ 无法可靠 wait · kill** / **失败静默**。

本模块负责**句柄**这一层：登记 / 状态 / 退出码 / 有界读取 / 杀进程组；以及
「完成 / 失败看得见」的**触发点**（纪律 2）与「关键字命中限速」（纪律 5）——
通知的**生成与限速**在 :mod:`shepherd.tools.proc_notify`，**投递**走既有投递层
（网关注入 sink，不另立通道）。

三条硬纪律（``tests/test_process_tool.py`` 逐条覆盖）：

  1. 输出落盘走 :mod:`shepherd.paths` 的数据目录出口 —— **不得依赖 ``~``**
  2. 僵尸必收（每次句柄操作都 reap）＋ ``kill`` 杀**进程组**
     （``start_new_session=True`` ⇒ 孙进程一起收）
  3. 句柄**不跨进程重启** —— 读到别的化身留下的句柄必须**明确报错**，
     不许「看起来还在跑」

关于纪律 2 的边界（**完成通知版**）：本模块仍**不设常驻回收线程** ——
通知在「观察到状态迁移」的那一刻发出，观察点有三处：任何句柄交互
（``start`` / ``get`` / ``list`` / ``kill`` / ``wait``）、``wait`` 的轮询循环、
以及 :meth:`ProcRegistry.sweep`（Agent 循环每轮调用一次）。**通知只发一次**
（``ProcRecord.notified`` 挡重复）；进程提前消失（``lost``，拿不到退出码）
同样发一条 —— 禁止静默。

Design: docs/design/tool-system.md §5.2
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path

from .. import paths
from . import proc_notify
from .tool_limits import (
    PROC_LOG_DEFAULT_LIMIT,
    PROC_MAX_CONCURRENT_ENV,
    PROC_TAIL_LINES,
    proc_handle_ttl,
    proc_max_concurrent,
    proc_output_limit,
    proc_wait_max,
)

# ── 状态词表 · State vocabulary ─────────────────────────────────────────────
#: 在跑
STATE_RUNNING = "running"
#: 已结束且**由本句柄回收**（``exit_code`` 可用）
STATE_EXITED = "exited"
#: 已不可观测（进程对象丢了 + pid 也没了 ⇒ **拿不到退出码**）
#: 这一态存在的唯一理由：**禁止静默** —— 不许把它当成「还在跑」，也不许悄悄丢掉
STATE_LOST = "lost"

STATES = (STATE_RUNNING, STATE_EXITED, STATE_LOST)

_HANDLE_PREFIX = "proc_"
_POLL_INTERVAL = 0.05
_TERM_GRACE = 1.0


class ProcHandleError(Exception):
    """句柄层**可预期**的失败（回给调用方，不让框架死）· Expected handle-layer failure."""


class HandleExpired(ProcHandleError):
    """句柄来自**别的进程化身** —— 不跨重启（纪律 3）· Handle from another incarnation."""


class UnknownHandle(ProcHandleError):
    """本会话（本进程）从没登记过这个句柄 · Handle this session never created."""


class TooManyProcs(ProcHandleError):
    """并发后台进程数已达上限（防泄漏）· Concurrent background-process cap reached."""


def _pid_alive(pid: int) -> bool:
    """pid 还活着吗 · Is *pid* still alive? —— ``os.kill(pid, 0)`` 探针。

    这是**唯一**可信的探活方式（``pgrep -f`` 会命中自己 / 命令行片段，
    刚起与僵尸也都会被算成「活着」）。
    """
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:      # 存在但不属于我们 ⇒ 仍然算「活着」
        return True
    return True


def _truncate_keep_tail(text: str, limit_bytes: int) -> tuple[str, int]:
    """超上限时**保尾**截断 · Truncate keeping the TAIL → ``(文本, 丢掉字节数)``。

    为什么保尾不保头：日志的头是启动噪音，**尾是结论**（失败原因、退出前的最后一行）。
    """
    raw = text.encode("utf-8", "replace")
    if len(raw) <= limit_bytes:
        return text, 0
    dropped = len(raw) - limit_bytes
    # ``errors="ignore"``：别把一个多字节字符切成两半留下乱码
    return raw[-limit_bytes:].decode("utf-8", "ignore"), dropped


@dataclass
class ProcRecord:
    """一个后台任务句柄 · One background-task handle."""

    proc_id: str
    pid: int
    command: str
    started_at: float
    state: str = STATE_RUNNING
    exit_code: int | None = None
    ended_at: float | None = None
    workdir: str = ""
    note: str = ""
    #: 关键字监听清单（**字面子串匹配**，不是正则 —— 关键字是日志里的字面词，
    #: 让 `a+b` / `total: 10` 这类内容按正则解释只会骗人）· Watch patterns.
    watch: tuple[str, ...] = ()
    #: 已扫描过的日志行数（命中扫描的游标：只扫**新增**行）· Lines already scanned.
    hit_lines: int = 0
    #: 完成通知是否**已发**（挡重复：refresh 被高频调用，通知只该有一条）
    notified: bool = False

    def elapsed(self, now: float | None = None) -> float:
        """已跑（或跑到结束）秒数 · Seconds elapsed (frozen once ended)."""
        end = self.ended_at if self.ended_at is not None else (now or time.time())
        return max(0.0, end - self.started_at)

    def duration_text(self, now: float | None = None) -> str:
        """人类可读时长 · Human-readable duration, e.g. ``12s`` / ``2m03s``."""
        secs = int(self.elapsed(now))
        if secs < 60:
            return f"{secs}s"
        return f"{secs // 60}m{secs % 60:02d}s"

    def describe(self, now: float | None = None) -> str:
        """一行摘要（``list`` 用）· One-line summary for the ``list`` action."""
        parts = [self.proc_id, self.state]
        if self.exit_code is not None:
            parts.append(f"rc={self.exit_code}")
        parts.append(f"pid={self.pid}")
        parts.append(self.duration_text(now))
        line = "  ".join(parts) + f"  `{self.command}`"
        if self.watch:
            line += f"  watch={list(self.watch)}"
        if self.note:
            line += f"\n    ↳ {self.note}"
        return line


@dataclass
class LogSlice:
    """一次**有界**读取的结果 · Result of one bounded log read."""

    body: str
    next_offset: int
    total_lines: int
    dropped_bytes: int


class ProcRegistry:
    """一句柄一进程的登记表 · Handle table for one **process incarnation**.

    一个实例 = 一个化身：实例内 ``_records`` 里的句柄才有效。换个实例（新的
    :func:`get_registry` 之前先 :func:`reset_registry`，或进程真的重启过）
    ⇒ 旧句柄一律 :class:`HandleExpired`。这就是纪律 3 的落地方式：
    **有效性由「本化身登记过」决定，而不是「磁盘上还有没有文件」**。
    """

    def __init__(self, *, proc_dir: str | os.PathLike[str] | None = None) -> None:
        self._proc_dir = str(proc_dir) if proc_dir is not None else None
        self._records: dict[str, ProcRecord] = {}
        self._procs: dict[str, subprocess.Popen] = {}

    # ── 落盘出口（纪律 1：走 paths.py，不依赖 ~）────────────────────────────
    def proc_dir(self) -> Path:
        """句柄与日志目录 · ``<SHEPHERD_HOME>/data/proc``（唯一路径出口）。"""
        if self._proc_dir is not None:
            return Path(self._proc_dir)
        return Path(paths.get_data_dir()) / "proc"

    def log_path(self, proc_id: str) -> Path:
        """任务输出落盘位置 · ``<proc_dir>/<proc_id>.log``（stdout+stderr 合并）。"""
        return self.proc_dir() / f"{proc_id}.log"

    def record_path(self, proc_id: str) -> Path:
        """句柄登记文件 · ``<proc_dir>/<proc_id>.json``。

        它在磁盘上的**唯一用途**是让「上一次化身留下的句柄」可被识别出来
        （⇒ 明确报错），而不是假装还在跑。
        """
        return self.proc_dir() / f"{proc_id}.json"

    # ── 起任务 ────────────────────────────────────────────────────────────
    def start(
        self, command: str, workdir: str = "", watch: tuple[str, ...] | list[str] = ()
    ) -> ProcRecord:
        """起一个后台任务并登记句柄 · Spawn a background task, register its handle.

        Args:
            command: shell 命令。
            workdir: cwd（空 = 继承）。
            watch: 关键字监听清单（**字面子串**）；命中通知受
                ``PROC_HIT_COOLDOWN`` / ``PROC_HIT_DEGRADE_AFTER`` 限速
                （见 :mod:`shepherd.tools.proc_notify`）。

        Raises:
            ProcHandleError: 命令为空。
            TooManyProcs: 并发数已达上限（附「现在都在跑什么」）。
        """
        command = str(command or "").strip()
        if not command:
            raise ProcHandleError("命令为空 —— **本条未执行**。")

        self._reap_all()
        self._expire_finished()

        running = [r for r in self._records.values() if r.state == STATE_RUNNING]
        cap = proc_max_concurrent()
        if len(running) >= cap:
            listing = "；".join(
                f"{r.proc_id} `{r.command[:40]}`" for r in running
            )
            raise TooManyProcs(
                f"并发后台进程数已达上限 {cap}（`{PROC_MAX_CONCURRENT_ENV}` 可调）"
                f"—— 现在在跑：{listing}。\n"
                f"   先收掉再起：`process(action=\"wait\", proc_id=…)` 等它结束，"
                f"或 `process(action=\"kill\", proc_id=…)` 终止。**本条未执行**。"
            )

        proc_id = _HANDLE_PREFIX + uuid.uuid4().hex[:8]
        log = self.log_path(proc_id)
        log.parent.mkdir(parents=True, exist_ok=True)

        handle = open(log, "wb")                       # noqa: SIM115 - 立刻交给子进程
        try:
            popen = subprocess.Popen(
                command,
                shell=True,
                stdout=handle,
                stderr=subprocess.STDOUT,              # 合并：调用方只看一条时间线
                stdin=subprocess.DEVNULL,              # 不做交互式 stdin（设计「暂不做」）
                cwd=workdir or None,
                start_new_session=True,                # 自成进程组 ⇒ kill 能整组收
            )
        except OSError:
            log.unlink(missing_ok=True)       # 起不来就别留一个空日志（无痕的失败更难查）
            raise
        finally:
            # 子进程已 dup 到自己的 fd ⇒ 父进程这份可以马上放掉（不泄 fd）。
            # 它写入的是同一个文件，读日志直接读路径即可。
            handle.close()

        record = ProcRecord(
            proc_id=proc_id,
            pid=popen.pid,
            command=command,
            started_at=time.time(),
            workdir=workdir or "",
            watch=tuple(str(p) for p in (watch or ()) if str(p or "").strip()),
        )
        self._records[proc_id] = record
        self._procs[proc_id] = popen
        self._persist(record)
        return record

    # ── 读表 ──────────────────────────────────────────────────────────────
    def get(self, proc_id: str) -> ProcRecord:
        """取句柄并**当场刷新状态** · Fetch a handle, refreshing its state.

        Raises:
            UnknownHandle: 本化身没登记过它，磁盘上也没有痕迹。
            HandleExpired: 本化身没登记过，但磁盘上有 —— 来自上一次化身（纪律 3）。
        """
        key = str(proc_id or "").strip()
        record = self._records.get(key)
        if record is not None:
            return self.refresh(record)

        trace = self._read_record_file(key)
        if trace is not None:
            detail = (
                f"pid={trace.get('pid')} 起于 "
                f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(float(trace.get('started_at') or 0)))}"
                f" 命令 `{str(trace.get('command') or '')[:80]}`"
            )
            # 留痕（纪律 3 的对偶）：读旧句柄**必须**留下痕迹，不许只在返回值里
            # 说一句就完了 —— 调用方可能把这条错误吞掉，而「有人读了别的化身留下的
            # 句柄」这件事本身是排障时最想知道的那一类事实。
            proc_notify.note_trace(
                f"读到失效句柄 `{key}`（来自上一次化身）⇒ 已明确拒绝：{detail}",
                proc_id=key,
            )
            raise HandleExpired(
                f"句柄 {key} 已失效 —— 句柄**不跨进程重启**（设计 §5.2 纪律 1）。\n"
                f"   上一次运行的痕迹：{detail}\n"
                f"   现在读它只会得到失真信息，所以**明确报错**（本条未执行），"
                f"不假装它还在跑。要继续请重新发起："
                f"`terminal(command=…, background=True)`。"
            )
        raise UnknownHandle(
            f"未知句柄 {key} —— 本会话没有登记过它（句柄不跨进程重启，"
            f"过期句柄会被回收）。\n"
            f"   用 `terminal(command=…, background=True)` 起后台任务，"
            f"或 `process(action=\"list\")` 看本会话现有的句柄。**本条未执行**。"
        )

    def list_records(self) -> list[ProcRecord]:
        """本会话的全部句柄（含**已结束**的）· Every handle of this session.

        🔴 已结束的**仍然列出**（带退出码）—— 这就是「进程提前消失必须留痕」：
        悄悄从表里消失 = 调用方永远不知道它跑了什么、成没成。
        """
        self._reap_all()
        return sorted(self._records.values(), key=lambda r: r.started_at)

    def refresh(self, record: ProcRecord, *, collect: list[str] | None = None) -> ProcRecord:
        """刷新单条状态（收僵尸 + 扫新增命中 + 结束时发通知）· Refresh one record.

        三件事**同处一次刷新**，因为它们看的是同一份事实（进程对象 / pid /
        日志尾巴），分三处查会各查一遍、还可能查到互相矛盾的三份快照。

        Args:
            record: 句柄记录。
            collect: 非 ``None`` ⇒ 把本次**新产生**的通知文本追加进去（调用方
                可以据此同时注入模型上下文；投递给人类已在本方法内部完成）。
        """
        popen = self._procs.get(record.proc_id)
        if popen is not None:
            rc = popen.poll()                # poll() = 非阻塞 waitpid ⇒ 僵尸在此被收
            if rc is not None and record.state == STATE_RUNNING:
                record.state = STATE_EXITED
                record.exit_code = rc
                record.ended_at = time.time()
                self._persist(record)
        elif record.state == STATE_RUNNING and not _pid_alive(record.pid):
            # 拿不到进程对象、pid 也没了 ⇒ **不可观测**：退出码无从取得。
            # 绝不静默当作「还在跑」，也绝不悄悄丢弃 —— 留痕进 state/note（纪律 2 的对偶）。
            record.state = STATE_LOST
            record.ended_at = time.time()
            record.note = "进程已消失且未由本句柄回收（拿不到退出码）"
            self._persist(record)
        self.scan_hits(record, collect=collect)
        self._announce(record, collect=collect)
        return record

    # ── 关键字命中（限速）· Watch hits（rate-limited）──────────────────────
    def scan_hits(self, record: ProcRecord, *, collect: list[str] | None = None) -> list[str]:
        """扫**新增**输出行里的关键字，（按限速）报出去 · Scan new lines for watch hits.

        两处判据，缺一处就退化成通知洪水：

          · **游标只扫新增行**（``record.hit_lines``）—— ``wait`` 的轮询循环
            每 50ms 刷新一次，不设游标就会把同一行报上几百遍；
          · **限速**（冷却 + 降级）在 :mod:`shepherd.tools.proc_notify` ——
            任务自己刷屏时，逐条报等于让人类把聊天关掉。

        关键字是**字面子串**（不是正则）：日志里的关键字是字面词，
        ``total: 10`` / ``a+b`` 这种内容按正则解释只会骗人。

        Returns:
            本次真的报出去的文本列表（被限速的**不在此列**，但仍在账本里）。
        """
        if not record.watch:
            return []
        lines = self._log_lines(record.proc_id)
        if len(lines) <= record.hit_lines:
            return []
        fresh = lines[record.hit_lines:]
        record.hit_lines = len(lines)
        out: list[str] = []
        for line in fresh:
            for pattern in record.watch:
                # 字面子串匹配（**不是正则**）—— 命中判据在句柄层这一处，
                # 通知层只管「报不报」（限速），不管「算不算命中」。
                if pattern not in line:
                    continue
                text = proc_notify.note_hit(record.proc_id, pattern, line)
                if text is not None:
                    out.append(text)
        if collect is not None and out:
            collect.extend(out)
        return out

    # ── 完成通知（必达 · 只一次）· Completion notification（once, must-deliver）──
    def _announce(self, record: ProcRecord, *, collect: list[str] | None = None) -> str:
        """任务结束时投**一条**通知（成功 / 失败 + 退出码 + 尾部）· Announce once.

        纪律 2「完成 / 失败必须可见」的落地：

          · ``notified`` 挡重复 —— ``refresh`` 在 ``wait`` 里每 50ms 调一次，
            不挡就是「同一个任务报 N 遍」；
          · **不限速** —— 一次任务只发一条，它本来就不是洪水源（限速管的是
            关键字命中那种会随输出量增长的量）；
          · 失败（rc≠0）/ 失联（``lost``）⇒ ``critical`` ⇒ 投递层走**必达通道**，
            不许静默；成功 ⇒ 进工具消息组（灰字）。
          · ``lost`` 也走这里 —— 「进程提前消失」同样留痕，不静默丢弃。
        """
        if record.state == STATE_RUNNING or record.notified:
            return ""
        record.notified = True
        text, _critical = proc_notify.notify_finish(
            record, tail=self.tail(record.proc_id)
        )
        self._persist(record)
        if collect is not None:
            collect.append(text)
        return text

    # ── 主动推（Agent 循环每轮调一次）· Active sweep ──────────────────────
    def sweep(self) -> list[str]:
        """刷一遍全部句柄，返回本轮**新产生**的通知文本 · Sweep every handle.

        ``wait`` 是被动的（调用方得先来问）；``sweep`` 是**主动**的那一半 ——
        Agent 循环每轮边界调一次，于是「任务在后台结束了」不必等到下一次
        工具交互才可见。通知**两路同时出去**：人类（本方法内部经 sink 投递）
        ＋ 模型（返回值由调用方注入上下文）。

        Returns:
            本轮新产生的通知文本（**已投递过**；顺序 = 登记顺序）。
        """
        out: list[str] = []
        for record in list(self._records.values()):
            self.refresh(record, collect=out)
        return out

    # ── 读输出（有界）────────────────────────────────────────────────────
    def read_log(
        self, proc_id: str, offset: int = 0, limit: int | None = None
    ) -> LogSlice:
        """**有界**读日志 · Bounded log read → :class:`LogSlice`.

        ``offset`` = 跳过的行数，``limit`` = 最多返回的行数（默认
        ``PROC_LOG_DEFAULT_LIMIT``）。返回文本再按 ``PROC_OUTPUT_LIMIT``
        截断**保尾** —— 行数有界还不够，**单行超长**照样能炸上下文。
        """
        self.get(proc_id)          # 先校验句柄（失效 / 未知 ⇒ 明确报错，不静默空读）
        lines = self._log_lines(proc_id)
        total = len(lines)
        start = max(0, int(offset or 0))
        count = PROC_LOG_DEFAULT_LIMIT if limit is None else int(limit)
        chunk = lines[start:start + count]
        body, dropped = _truncate_keep_tail("\n".join(chunk), proc_output_limit())
        return LogSlice(
            body=body,
            next_offset=start + len(chunk),
            total_lines=total,
            dropped_bytes=dropped,
        )

    def tail(self, proc_id: str, lines: int = PROC_TAIL_LINES) -> str:
        """尾部若干行（``poll`` / ``wait`` 用）· Last *lines* lines of output."""
        all_lines = self._log_lines(proc_id)
        body, _dropped = _truncate_keep_tail(
            "\n".join(all_lines[-max(1, int(lines)):]), proc_output_limit()
        )
        return body

    def _log_lines(self, proc_id: str) -> list[str]:
        try:
            text = self.log_path(proc_id).read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return []
        return text.splitlines()

    # ── 等 / 杀 ───────────────────────────────────────────────────────────
    async def wait(
        self, proc_id: str, timeout: int | None = None
    ) -> tuple[ProcRecord, bool, float]:
        """**等它真结束** · Wait until the process ends (or the budget expires).

        Returns:
            ``(记录, 是否已结束, 实际等待秒数)``。``是否已结束=False`` ⇒ 仍在跑
            （调用方拿到的是「还没结束 + 尾部」，**不是**等满 ``timeout`` 的空答复）。

        轮询而非阻塞：``popen.wait()`` 会卡住事件循环，而这里 50ms 一跳 ——
        3s 的任务就是 3s 返回（验收判据），且期间不妨碍别的工具。
        """
        import asyncio

        budget = proc_wait_max() if timeout is None else min(int(timeout), proc_wait_max())
        started = time.monotonic()
        record = self.get(proc_id)
        while record.state == STATE_RUNNING:
            if time.monotonic() - started >= budget:
                break
            await asyncio.sleep(_POLL_INTERVAL)
            record = self.refresh(record)
        return record, record.state != STATE_RUNNING, time.monotonic() - started

    def kill(self, proc_id: str) -> str:
        """终止任务 —— **杀整个进程组** · Terminate, killing the whole process group.

        ``shell=True`` 下脚本自己起的进程是**孙进程**：只杀直接子进程会留下
        「脚本已死、副作用还在继续」的半执行残留（§5.1 的实测事故）。
        进程组由 ``start_new_session=True`` 建立，这里复用它。

        Returns:
            结束标签：``killed`` / ``terminated`` / ``already-gone``。
        """
        record = self.get(proc_id)
        popen = self._procs.get(proc_id)
        if popen is not None and popen.poll() is None:
            # 懒导入：`terminal` 反过来要用本模块的 `start`（后台分支）⇒ 顶层互导会成环
            from .terminal import _kill_process_group

            label = _kill_process_group(popen)
        else:
            label = self._kill_by_pid(record.pid)
        # 终止是**主动动作**（调用方要求的）⇒ 完成通知里要能看出来，
        # 否则 rc=-9 会被读成「任务自己崩了」。
        # 只在**本来还在跑**时写：对已结束的句柄调 kill 不该改写它既有的留痕
        # （那会把「进程自己消失」的 note 覆盖成「调用方终止」——同一条记录两种死因）。
        if record.state == STATE_RUNNING:
            record.note = f"已由调用方终止（{label}，杀整个进程组）"
        self.refresh(record)
        return label

    @staticmethod
    def _kill_by_pid(pid: int) -> str:
        """没有进程对象时按 pid 杀**进程组**（先 TERM，1s 不退再 KILL）· Group kill fallback."""
        try:
            pgid = os.getpgid(pid)
        except ProcessLookupError:
            return "already-gone"
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            return "already-gone"
        deadline = time.monotonic() + _TERM_GRACE
        while time.monotonic() < deadline and _pid_alive(pid):
            time.sleep(_POLL_INTERVAL)
        try:
            os.killpg(pgid, signal.SIGKILL)   # 组长走了，组里可能还有成员 ⇒ 补 KILL
        except ProcessLookupError:
            return "terminated"
        return "killed"

    # ── 内部：回收 / 落盘 ────────────────────────────────────────────────
    def _reap_all(self) -> None:
        """把全部在跑的句柄刷一遍（收僵尸 + 更新状态）· Reap every live child."""
        for record in list(self._records.values()):
            self.refresh(record)

    def _expire_finished(self) -> list[str]:
        """回收超过 TTL 的**已结束**句柄（连日志一起）· Reap finished handles past TTL.

        ⚠️ 只回收已结束的：在跑的句柄过期会被静默丢弃 —— 那正是最坏的一类失败
        （调用方以为「没跑过」）。要终止在跑的，只能显式 ``kill``。
        """
        ttl = proc_handle_ttl()
        now = time.time()
        gone: list[str] = []
        for key, record in list(self._records.items()):
            if record.state == STATE_RUNNING:
                continue
            if now - (record.ended_at or record.started_at) < ttl:
                continue
            self._records.pop(key, None)
            self._procs.pop(key, None)
            # 通知账本随句柄一起回收（否则「任务 × 关键字」的账本会无限增长）
            proc_notify.get_notifier().forget(key)
            for path in (self.record_path(key), self.log_path(key)):
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
            gone.append(key)
        if gone:
            print(
                f"[proc] expired {len(gone)} finished handle(s) past TTL ({ttl}s): "
                + ", ".join(gone),
                file=sys.stderr,
                flush=True,
            )
        return gone

    def _persist(self, record: ProcRecord) -> None:
        """把句柄落到磁盘（原子替换）· Persist the handle (atomic replace).

        落盘的**唯一目的**是纪律 3：让下一次化身能识别出「这是旧句柄 ⇒ 明确报错」。
        写失败绝不阻断任务（句柄仍然在本化身内存里有效）。
        """
        try:
            path = self.record_path(record.proc_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(asdict(record), ensure_ascii=False), encoding="utf-8"
            )
            tmp.replace(path)
        except OSError as exc:      # pragma: no cover - 磁盘问题不该拖垮工具面
            print(
                f"[proc] ⚠️ could not persist handle {record.proc_id}: {exc}",
                file=sys.stderr,
                flush=True,
            )

    def _read_record_file(self, proc_id: str) -> dict | None:
        """读磁盘上的句柄痕迹（不存在 / 坏掉 ⇒ ``None``）· Read the on-disk trace."""
        if not proc_id:
            return None
        try:
            raw = self.record_path(proc_id).read_text(encoding="utf-8")
        except (FileNotFoundError, OSError):
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None


# ── 本进程的化身 · The process-incarnation singleton ─────────────────────────
_REGISTRY: ProcRegistry | None = None


def get_registry() -> ProcRegistry:
    """取本进程的句柄登记表（惰性单例）· The handle table of **this** incarnation."""
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = ProcRegistry()
    return _REGISTRY


def set_registry(registry: ProcRegistry | None) -> None:
    """换掉本进程的登记表（测试 / 隔离用）· Swap the session registry."""
    global _REGISTRY
    _REGISTRY = registry


def reset_registry() -> None:
    """丢弃当前化身 —— 下一次 :func:`get_registry` 会拿到**全新的**表。

    这也正是**模拟进程重启**的等价物：新表不认识旧句柄 ⇒ 读旧句柄必须
    明确报错（:class:`HandleExpired`），而不是「看起来还在跑」。
    """
    set_registry(None)
