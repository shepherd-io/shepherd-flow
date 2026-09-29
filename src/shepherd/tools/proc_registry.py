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

三道防线（设计 §5.2 定位第 4 条 —— 既然**处理自己的进程不需要人类审批**，
「只管自己的进程」就从「辅助防线」升级为**唯一安全依据**，必须 100% 硬）：

  1. **句柄格式白名单**（``^proc_[0-9a-f]{6,}$``）＋ ``resolve()`` 之后仍在 ``proc_dir`` 内
     ⇒ 在**拼路径之前**就拒绝穿越形态（实测缺口：``proc_id="../../<别的实例>/data/proc/proc_x"``
     曾能真的读到对方的句柄文件内容，只被第二层「不在本进程内存」挡下）
  2. **归属校验**：只认**本化身**登记表里的句柄（:class:`HandleExpired` / :class:`UnknownHandle`）
  3. **杀前身份核对**：比对登记命令 / 启动时刻与 ``/proc`` 里的实际值
     ⇒ 防 **PID 复用**（旧句柄杀到新进程 = 不可逆误杀）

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
import re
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


class InvalidHandle(ProcHandleError):
    """句柄**形状**不合法（含路径穿越形态）· Malformed / traversal-shaped handle.

    这是第一道防线（§5.2 定位第 4 条的「句柄格式白名单」）：形状不对 ⇒ **当场拒绝**，
    绝不去拼路径、绝不去读那个文件。此前这里有一条**实测缺口** ——

        proc_id = "../../<别的实例>/data/proc/proc_deadbeef"

    ``proc_dir() / f"{proc_id}.json"`` 会真的读到**对方的句柄文件**（pid + 命令都出来了），
    当时只是被「不在本进程内存」挡下 —— 那是第二层的运气，不是第一层的防线。
    """


class IdentityMismatch(ProcHandleError):
    """杀之前核对身份不符（PID 复用）· Identity check failed before killing.

    登记是**过去时**：pid 在那个进程退出后会被内核**复用** ⇒ 不查就是「拿着旧句柄
    杀新进程」，而这种误杀**不可逆**（同一个 OS 用户下的六个实例，谁都可能是新进程）。
    """


class TooManyProcs(ProcHandleError):
    """并发后台进程数已达上限（防泄漏）· Concurrent background-process cap reached."""


#: 句柄格式白名单（**唯一放行形状**）· The only accepted handle shape.
#: 真实句柄 = ``proc_`` + ``uuid4().hex[:8]``；``{6,}`` 留出历史 / 外部登记表的余量。
_HANDLE_SHAPE = r"^proc_[0-9a-f]{6,}$"
_HANDLE_RE = re.compile(_HANDLE_SHAPE)

#: 杀前身份核对的启动时间容差（秒）· Tolerance when comparing process start time.
#: ``started_at`` 记于 ``Popen()`` 返回**之后**，而 ``/proc`` 里的启动时刻在 fork 那一刻
#: ⇒ 差异只有毫秒级；留 3s 覆盖高负载下的调度延迟。真正要抓的 PID 复用是**另一量级**
#: （原进程已退出 ⇒ 新进程至少晚一个调度周期），所以这个容差不会把复用放过去。
_IDENTITY_START_TOLERANCE = 3.0


def _handle_shape_refusal(proc_id: object) -> str:
    """形状不对的拒绝文案 —— 说清**期望形状**，且**不回显任何文件内容**."""
    return (
        f"❌ 句柄 {str(proc_id)[:120]!r} 形状不合法 —— 只接受 `terminal(background=True)` "
        f"返回的 `proc_<十六进制>`（`{_HANDLE_SHAPE}`）。\n"
        "   句柄是**标识**，不是路径：含 `/`、`..`、绝对路径、URL 编码的一律拒绝"
        "（本条的路径不会被拼出来，也**不会读任何文件**）。**本条未执行**。\n"
        '   用 `process(action="list")` 看本会话现有的句柄。'
    )


def _normalise_handle(proc_id: object) -> str:
    """句柄格式白名单校验 · Handle-format whitelist（拼路径**之前**的唯一入口）.

    Raises:
        InvalidHandle: 形状不合法（含相对 ``..`` / 绝对路径 / 内嵌 ``/`` 等穿越形态）。
    """
    key = str(proc_id or "").strip()
    if _HANDLE_RE.match(key):
        return key
    raise InvalidHandle(_handle_shape_refusal(proc_id))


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


def _norm_space(text: object) -> str:
    """折叠空白（比对 ``cmdline`` 用）· Collapse whitespace for cmdline comparison.

    ``/proc/<pid>/cmdline`` 里 NUL 分隔的参数被读成空格，而登记的命令可能带换行 /
    连续空格 ⇒ 直接 ``in`` 比对会**假报身份不符**（把正当的 kill 拒掉）。
    """
    return " ".join(str(text or "").split())


#: 比对时要抹掉的引号（**两侧都抹**）· Quotes stripped on BOTH sides before comparison.
#: 父进程登记的是 shell **源码**（``echo "a b"``），而内核里的 ``cmdline`` 有时已经是
#: shell 优化后的 **argv**（``echo a b`` —— 引号被 shell 消化掉了）。这是同一个进程，
#: 但逐字比对会**假报身份不符** ⇒ 把正当的 kill 拒掉。抹掉引号让两侧落在同一形态上；
#: 真正的 PID 复用（另一个进程）不会因为抹引号就变得「像」登记的那个。
_QUOTE_CHARS = str.maketrans("", "", "'\"")


def _norm_cmd(text: object) -> str:
    """命令比对用的归一（折叠空白 + 抹引号）· Normalise for cmdline comparison."""
    return _norm_space(str(text or "").translate(_QUOTE_CHARS))


def _cmdline_matches(record_command: object, actual_cmdline: object) -> bool:
    """登记命令与 ``/proc/<pid>/cmdline`` 是否指向**同一个**进程 · Same process?

    两种合法形状（都来自 ``terminal`` 的 ``shell=True``）：

      · **整串在内**：``/bin/sh -c <登记命令>`` —— shell 没优化，argv 里就是源码整串
      · **前缀被截**：``/bin/sh`` 优化掉了包装，``cmdline`` 只剩第一条简单命令的 argv
        （``echo "a b" && sleep 30`` ⇒ ``echo a b``）⇒ 实际值是登记值的**前缀**

    因此判据是「登记命令整套出现在实际值里 **或** 实际值是登记值的前缀」—— 不是
    「随便一个子串」：真 PID 复用（另一个进程）不会两者都撞上，而**误拒**（把正当的
    kill 拦下）才是这条防线最该避免的代价（这条路的存在意义就是收掉自己的进程）。
    """
    a, b = _norm_cmd(record_command), _norm_cmd(actual_cmdline)
    if not a or not b:
        return False
    return a in b or a.startswith(b)


def _read_cmdline(pid: int) -> str | None:
    """读 ``/proc/<pid>/cmdline``（进程不在了 / 读不到 ⇒ ``None``）· Actual cmdline.

    ``None`` 的语义是**不可核对**（进程已消失、非 Linux、权限不足）——
    不是「不符」。**不满足时不拒绝**：杀一个已经消失的 pid 本就是 ``already-gone``。
    """
    try:
        raw = Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except (OSError, ValueError, TypeError):
        return None
    text = raw.replace(b"\0", b" ").decode("utf-8", "replace").strip()
    return text or None


def _read_started_at(pid: int) -> float | None:
    """把 ``/proc/<pid>/stat`` 的 starttime 换算成**墙钟秒**（读不到 ⇒ ``None``）.

    starttime 是「自开机以来的 clock ticks」（field 22）。换算：
    ``boot = now - uptime``；``started = boot + ticks/hz``。
    ⚠️ 解析必须**从最后一个右括号之后**切 —— ``comm`` 字段里可以有空格和括号。
    """
    try:
        stat_text = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8", errors="replace")
        tail = stat_text.rsplit(")", 1)[1].split()
        ticks = int(tail[19])                       # field 22（1-based）· starttime
        hz = os.sysconf("SC_CLK_TCK")
        uptime = float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
    except (OSError, ValueError, TypeError, IndexError):
        return None
    if not isinstance(hz, int) or hz <= 0:          # pragma: no cover - 平台异常
        return None
    return (time.time() - uptime) + ticks / hz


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

    def _path_in_dir(self, name: str) -> Path:
        """``<proc_dir>/<name>`` —— resolve() 之后**必须仍在 proc_dir 之内**.

        第二道防线（§5.2 定位第 4 条）：句柄形状白名单是第一道，但白名单只认
        ``proc_<hex>``；真正拼出路径之后还要再确认一次 —— **绝对路径 / ``..`` /
        软链**都不许把读取带出 ``proc_dir``（软链是白名单管不到的那一档：
        ``proc_dir/proc_deadbeef.json`` 本身形状合法，但它可能是个指向别处的链接）。
        """
        base = self.proc_dir()
        path = base / name
        try:
            root = base.resolve()
            resolved = path.resolve()
        except OSError as exc:                      # pragma: no cover - fail-closed
            raise InvalidHandle(
                f"❌ 句柄路径无法解析（{exc!r}）—— **本条未执行**（fail-closed）。"
            )
        if resolved != root and root not in resolved.parents:
            raise InvalidHandle(
                f"❌ 句柄路径解析后**逃出了 proc_dir**（{name!r} → {resolved}）—— "
                "只接受本实例 ``<SHEPHERD_HOME>/data/proc/`` 下的句柄。**本条未执行**。"
            )
        return path

    def log_path(self, proc_id: str) -> Path:
        """任务输出落盘位置 · ``<proc_dir>/<proc_id>.log``（stdout+stderr 合并）。"""
        return self._path_in_dir(f"{_normalise_handle(proc_id)}.log")

    def record_path(self, proc_id: str) -> Path:
        """句柄登记文件 · ``<proc_dir>/<proc_id>.json``。

        它在磁盘上的**唯一用途**是让「上一次化身留下的句柄」可被识别出来
        （⇒ 明确报错），而不是假装还在跑。
        """
        return self._path_in_dir(f"{_normalise_handle(proc_id)}.json")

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
            InvalidHandle: 句柄**形状**不合法（含穿越形态）—— 在**拼路径之前**就拒绝，
                不去读任何文件（防「读到别人的句柄文件」）。
            UnknownHandle: 本化身没登记过它，磁盘上也没有痕迹。
            HandleExpired: 本化身没登记过，但磁盘上有 —— 来自上一次化身（纪律 3）。
        """
        key = _normalise_handle(proc_id)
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

    def _verify_identity(self, record: ProcRecord) -> None:
        """杀之前核对进程身份 · Verify the process identity **before** killing.

        登记是**过去时**：``record.pid`` 在那个进程退出后会被内核**复用** ⇒ 不核对
        就是「拿着旧句柄杀新进程」。误杀不可逆，而同一个 OS 用户下跑着六个实例 ——
        谁都可能是那个「新进程」。

        判据（两条，任一不符 ⇒ 拒绝）：
          1. 登记命令是否仍出现在 ``/proc/<pid>/cmdline`` 里（折叠空白后比较）
          2. ``/proc/<pid>/stat`` 的启动时刻是否与 ``record.started_at`` 一致
             （容差 :data:`_IDENTITY_START_TOLERANCE`）

        **核对不了**（进程已消失 / 非 Linux / 权限不足）⇒ 不拒绝：那时
        ``_kill_by_pid`` 会如实返回 ``already-gone``，没有误杀风险。

        Raises:
            IdentityMismatch: 两条判据有一条不符（留痕 + 拒绝，**本条未执行**）。
        """
        reasons: list[str] = []
        cmdline = _read_cmdline(record.pid)
        if cmdline is not None and not _cmdline_matches(record.command, cmdline):
            reasons.append(
                f"cmdline 与登记不符（登记 `{_norm_space(record.command)[:80]}` / "
                f"实际 `{cmdline[:80]}`）"
            )
        started = _read_started_at(record.pid)
        if started is not None and abs(started - float(record.started_at)) > _IDENTITY_START_TOLERANCE:
            reasons.append(
                f"启动时刻与登记不符（登记 {time.strftime('%H:%M:%S', time.localtime(record.started_at))}"
                f" / 实际 {time.strftime('%H:%M:%S', time.localtime(started))}）"
            )
        if not reasons:
            return
        detail = "；".join(reasons)
        # 留痕（与「读到旧化身句柄」同一纪律）：调用方可能把这条错误吞掉，而
        # 「有人差一点误杀了无关进程」本身就是排障时最想知道的那一类事实。
        proc_notify.note_trace(
            f"杀前身份核对失败 `{record.proc_id}`（pid={record.pid}）⇒ 已拒绝：{detail}",
            proc_id=record.proc_id,
        )
        raise IdentityMismatch(
            f"❌ 句柄 {record.proc_id} 的 pid（{record.pid}）**当前不是登记的那个进程** —— "
            f"已拒绝终止。\n   依据：{detail}\n"
            "   这是 PID 复用（登记过期）：那个进程早已退出，pid 被内核分给了别人 ⇒"
            " 拿旧句柄杀它等于误杀无关进程。**本条未执行**（也没发任何信号）。\n"
            "   要收掉现有后台任务：`process(action=\"list\")` 看本会话的句柄；"
            "要起新的：`terminal(command=…, background=True)`。"
        )

    def kill(self, proc_id: str) -> str:
        """终止任务 —— **杀整个进程组** · Terminate, killing the whole process group.

        ``shell=True`` 下脚本自己起的进程是**孙进程**：只杀直接子进程会留下
        「脚本已死、副作用还在继续」的半执行残留（§5.1 的实测事故）。
        进程组由 ``start_new_session=True`` 建立，这里复用它。

        第三道防线（§5.2 定位第 4 条）：走**裸 pid 兜底**路径时，杀之前必须
        :meth:`_verify_identity` 核对身份（防 PID 复用误杀无关进程）。

        Returns:
            结束标签：``killed`` / ``terminated`` / ``already-gone``。

        Raises:
            IdentityMismatch: pid 当前的持有者**不是**登记的那个进程（拒绝 + 留痕）。
        """
        record = self.get(proc_id)
        popen = self._procs.get(proc_id)
        if popen is not None and popen.poll() is None:
            # 懒导入：`terminal` 反过来要用本模块的 `start`（后台分支）⇒ 顶层互导会成环
            from .terminal import _kill_process_group

            # 活着的进程对象 ⇒ 内核还没回收这个 pid ⇒ 不可能被复用
            # （``poll() is None`` 意味着它既没退出、也没被别人 reap）⇒ 无需核对身份。
            label = _kill_process_group(popen)
        else:
            self._verify_identity(record)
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
