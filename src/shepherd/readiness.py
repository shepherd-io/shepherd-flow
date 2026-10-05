"""启动就绪播报 · Startup readiness notice.

「网关已重启完成」这条消息过去的语义只是「systemd 把进程拉起来了」：两侧都是
``ExecStartPost`` 里的外部脚本**直发**，既不等待网关就绪，平台状态也**写死**在
脚本里（牧笛那一项探的甚至只是牧笛总线可达性，不是「本网关是否已连上牧笛」）。
本模块把这条消息的语义改成「**网关已就绪**」，并给出两侧共用的三样东西：

1. **就绪判据** —— :class:`ReadinessTracker` 收集平台就绪信号（飞书 WS 已连 /
   牧笛已握手），**全部到齐**才算就绪，并把就绪时刻记进状态快照。
2. **就绪标记文件** —— 网关把状态快照原子地写进 profile 目录下的
   ``gateway.ready.json``；兜底脚本据此判断「主路径是否已经发过」，从而既不
   双发、也不误报。
3. **消息文案** —— :func:`render_ready` / :func:`render_timeout` 按 locales 渲染。
   主路径（网关自己发出）与兜底路径（脚本在超时后发出的告警）**同一套文案**，
   只有「就绪」与「未就绪」之别。

⚠️ 本模块只依赖标准库与 :mod:`shepherd.paths`：``scripts/startup_notify.py`` 以
**系统 Python**（不是网关 venv）导入它 —— 因此这里**不得** import
``shepherd.gateway``（那会连带拉起 ``lark_oapi``）。文案渲染由调用方传入
``LocaleManager``（与 i18n 双基准同一出口）。

Design: docs/design/gateway.md
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

# ── 公开常量 ──────────────────────────────────────────────────────────

#: 就绪标记文件名（写在 profile 目录下）· Ready marker filename.
MARKER_FILENAME = "gateway.ready.json"

#: 平台状态取值 · Platform state values.
STATE_READY = "ready"
STATE_PENDING = "pending"

#: 兜底等待上限（秒）· Default fallback wait (scripts poll up to this).
DEFAULT_TIMEOUT_SECONDS = 120.0

#: 标记文件的**新鲜度**上限（秒）—— 超过即视为上一次运行的残留，不作数。
#: 网关每次启动都会重写标记，故正常情形下它总是新鲜的。
DEFAULT_MARKER_MAX_AGE = 600.0

#: 未配 icon 时的回落图标（与旧脚本逐字一致）· Fallback icon when none configured.
DEFAULT_ICON = "🐑"

#: 飞书 SDK 日志器的名字（它自己的日志前缀就是 ``[Lark]``）。
LARK_LOGGER_NAME = "Lark"

__all__ = [
    "MARKER_FILENAME",
    "STATE_READY",
    "STATE_PENDING",
    "DEFAULT_TIMEOUT_SECONDS",
    "DEFAULT_MARKER_MAX_AGE",
    "DEFAULT_ICON",
    "LARK_LOGGER_NAME",
    "ReadinessTracker",
    "LarkConnectionWatcher",
    "is_lark_connected_line",
    "watch_lark_connection",
    "ready_marker_path",
    "read_marker",
    "write_marker",
    "is_fresh_marker",
    "poll_ready",
    "resolve_icon",
    "platform_states_text",
    "render_ready",
    "render_timeout",
]


# ── 标记文件 · Marker file ────────────────────────────────────────────


def ready_marker_path(profile_id: str, *, profile_dir: str | None = None) -> str:
    """就绪标记文件路径 · Path of the readiness marker.

    落在 profile 目录（``profile.yaml`` / ``profile.env`` 的同一层）—— 按 profile
    天然隔离，多实例不串味。路径解析走 :mod:`shepherd.paths`（调用方禁拼路径）。
    """
    if profile_dir is None:
        from shepherd.paths import get_profile_dir

        profile_dir = get_profile_dir(profile_id)
    return os.path.join(profile_dir, MARKER_FILENAME)


def write_marker(path: str, state: dict[str, Any]) -> bool:
    """原子写标记文件（先写临时文件再 ``os.replace``）· Atomic marker write.

    原子性不是洁癖：兜底脚本用**自己的时钟**轮询这个文件，读到半截 JSON 会把它
    判成「没有标记」⇒ 发出本不该发的超时告警。失败只返回 ``False`` —— 播报是
    旁路，**绝不**能因为写不了标记而影响网关启动。
    """
    try:
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        return True
    except Exception:  # noqa: BLE001 - 写标记失败绝不影响调用方
        return False


def read_marker(path: str) -> dict[str, Any] | None:
    """读标记文件；缺失 / 半截 / 类型不对 ⇒ ``None``（不抛）· Read the marker."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
    except Exception:  # noqa: BLE001 - 读不到就是「没有标记」
        return None
    return state if isinstance(state, dict) else None


def is_fresh_marker(
    state: dict[str, Any] | None,
    *,
    now: float | None = None,
    max_age: float = DEFAULT_MARKER_MAX_AGE,
    pid_alive: Callable[[int], bool] | None = None,
) -> bool:
    """这份标记是不是**本次**运行写的 · Is this marker from the current run?

    两条判据（都过才算）：

    - ``started_at`` 足够新（``max_age`` 以内）—— 挡「上一次运行留下的残留」；
    - 记的 ``pid`` 还活着 —— 挡「残留标记 + 进程已死」。

    没有这一层，一次残留的 ``ready: true`` 会让兜底脚本**静默退出**：人类以为
    「网关好了」，其实什么也没发。
    """
    if not isinstance(state, dict):
        return False
    probe = pid_alive or _pid_alive
    try:
        pid = int(state.get("pid") or 0)
        started_at = float(state.get("started_at") or 0.0)
    except (TypeError, ValueError):
        return False
    if pid <= 0 or started_at <= 0:
        return False
    clock = time.time() if now is None else now
    if started_at < clock - max_age:
        return False
    return probe(pid)


def _pid_alive(pid: int) -> bool:
    """进程是否存活（``os.kill(pid, 0)`` 探活）· Is the process alive?"""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # 存在但不属于本用户 ⇒ 活着
        return True
    except Exception:  # noqa: BLE001 - 判不出来按活着（宁可少发一次告警）
        return True
    return True


# ── 进程启动时刻 · Process start time ─────────────────────────────────


def process_start_time() -> float | None:
    """进程启动时刻（UNIX 秒，best-effort）· Process start time.

    「启动用时」要有意义，起算点只能是**进程启动**而不是「本模块被 import 的
    时刻」——实测网关 import 期就要 9 秒上下，从 import 起算会把这段吃掉。
    读 ``/proc/self/stat`` 的 ``starttime``（自开机起的时钟滴答）＋ ``/proc/uptime``
    换算；取不到（非 Linux / 受限环境）⇒ ``None``，调用方回落本模块初始化时刻。
    """
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as fh:
            uptime = float(fh.read().split()[0])
        with open("/proc/self/stat", "r", encoding="utf-8") as fh:
            raw = fh.read()
        # comm（第 2 字段）可能含空格与右括号 ⇒ 从**最后一个** ')' 之后切；
        # 其后第 1 个是 state（第 3 字段）⇒ starttime（第 22 字段）落在索引 19。
        fields = raw.rsplit(")", 1)[1].split()
        ticks = os.sysconf("SC_CLK_TCK")
        return time.time() - uptime + int(fields[19]) / ticks
    except Exception:  # noqa: BLE001 - 拿不到就算了，调用方有回落
        return None


# ── 就绪聚合 · Readiness aggregation ──────────────────────────────────


class ReadinessTracker:
    """收集平台就绪信号，**全部到齐**触发一次就绪回调 · Aggregates readiness.

    线程安全：信号来自不同线程（牧笛适配器的连接线程 / 飞书 SDK 的事件循环线程），
    回调在**锁外**触发（它要起发送线程，不该被持锁等待）。

    就绪标记随状态变化**立即落盘**（含「刚起来、还没就绪」的初始态）—— 初始态也
    要写，正是它让兜底脚本能区分「网关在启动中」与「压根没有网关」。
    """

    def __init__(
        self,
        *,
        profile: str,
        platforms: list[str] | tuple[str, ...],
        marker_path: str | None = None,
        on_ready: Callable[[dict[str, Any]], None] | None = None,
        clock: Callable[[], float] = time.time,
        start_time: float | None = None,
        write_marker_file: bool = True,
    ) -> None:
        self.profile = profile
        self.platforms = [str(p) for p in platforms]
        self.marker_path = marker_path or ready_marker_path(profile)
        self._on_ready = on_ready
        self._clock = clock
        self._write_enabled = write_marker_file
        started = process_start_time() if start_time is None else start_time
        self._started_at = float(started if started is not None else clock())
        self._pid = os.getpid()
        self._lock = threading.RLock()
        self._states: dict[str, str] = {p: STATE_PENDING for p in self.platforms}
        self._ready_at = 0.0
        self._notice_sent = False
        self._fired = False
        self._write()

    # ── 状态查询 ──

    @property
    def is_ready(self) -> bool:
        """是否**全部**平台就绪（无平台 ⇒ 永不就绪，不制造假成功）."""
        with self._lock:
            if not self._states:
                return False
            return all(v == STATE_READY for v in self._states.values())

    def snapshot(self) -> dict[str, Any]:
        """状态快照（= 标记文件的内容）· Current state snapshot."""
        with self._lock:
            ready = bool(self._states) and all(
                v == STATE_READY for v in self._states.values()
            )
            elapsed = (self._ready_at - self._started_at) if ready else 0.0
            return {
                "profile": self.profile,
                "pid": self._pid,
                "started_at": round(self._started_at, 3),
                "updated_at": round(self._clock(), 3),
                "ready": ready,
                "ready_at": round(self._ready_at, 3) if ready else 0.0,
                "ready_seconds": round(elapsed, 1) if ready else 0.0,
                "expected": list(self.platforms),
                "platforms": dict(self._states),
                "notice_sent": self._notice_sent,
            }

    # ── 信号入口 ──

    def mark_ready(self, platform: str) -> bool:
        """标记某平台就绪 · Mark one platform ready.

        Returns:
            ``True`` 表示**本次调用**让全部平台凑齐（首次就绪）；其余情况 ``False``。
            就绪回调**至多触发一次**：既靠状态迁移，也靠 ``_fired`` 闸 —— 飞书消息
            重投 / 重复握手都可能把同一个信号送进来两次。
        """
        fire = False
        with self._lock:
            if platform not in self._states:
                # 未声明的平台信号：不计入判据（不因「多了一个信号」把集合判歪）
                return False
            if self._states[platform] == STATE_READY:
                return False
            self._states[platform] = STATE_READY
            if (
                all(v == STATE_READY for v in self._states.values())
                and not self._ready_at
            ):
                self._ready_at = self._clock()
                if not self._fired:
                    self._fired = True
                    fire = True
            state = self.snapshot()
            self._write(state)
        if fire and self._on_ready is not None:
            try:
                self._on_ready(state)
            except Exception as exc:  # noqa: BLE001 - 播报失败绝不掀翻启动
                print(f"[readiness] on_ready 回调异常（已吞掉）: {exc}", flush=True)
        return fire

    def note_notice_sent(self, sent: bool) -> None:
        """记录播报是否真的发出去了（**只在成功后才置真**）· Record notice delivery.

        失败时**不**置真：标记里的 ``notice_sent=false`` 是运维判断「为什么人类没
        收到」的唯一现场，把失败写成成功等于把现场抹掉。
        """
        with self._lock:
            self._notice_sent = bool(sent)
            self._write(self.snapshot())

    # ── 内部 ──

    def _write(self, state: dict[str, Any] | None = None) -> None:
        if not self._write_enabled:
            return
        write_marker(self.marker_path, state if state is not None else self.snapshot())


# ── 飞书 WS 就绪探针 · Feishu WS readiness probe ──────────────────────


def is_lark_connected_line(message: str) -> bool:
    """这条 SDK 日志是不是「飞书长连接已建立」· Is this the WS-connected log line?

    飞书长连接归 SDK 持有（``lark_oapi.ws.Client``），而它**第一次**连上时**没有**
    任何回调（``on_reconnected`` 只在重连成功后触发）⇒ 唯一可观测的就绪信号就是
    它自己那条 ``connected to <url>`` 日志。

    🔴 必须先排除 ``disconnected to <url>``：它是同一句话的**否定**形态，判成就绪
    会得出「刚断线 = 已就绪」的反向结论（子串包含，不排除就中招）。
    """
    if not message:
        return False
    if "disconnected" in message:
        return False
    return "connected to " in message


class LarkConnectionWatcher(logging.Handler):
    """挂在 SDK 日志上的「飞书 WS 已连」探针 · Probe on the SDK's own log line."""

    def __init__(self, on_connected: Callable[[], None]) -> None:
        super().__init__(level=logging.INFO)
        self._on_connected = on_connected

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if is_lark_connected_line(record.getMessage()):
                self._on_connected()
        except Exception:  # noqa: BLE001 - 探针绝不反噬 SDK 的日志链路
            pass


def watch_lark_connection(
    on_connected: Callable[[], None], *, logger_name: str = LARK_LOGGER_NAME
) -> LarkConnectionWatcher:
    """给飞书 SDK 的日志器挂上探针，返回它（启动路径只挂一次）· Install the probe."""
    watcher = LarkConnectionWatcher(on_connected)
    logging.getLogger(logger_name).addHandler(watcher)
    return watcher


# ── 兜底轮询 · Fallback polling ───────────────────────────────────────


def poll_ready(
    marker_path: str,
    *,
    timeout: float,
    interval: float = 1.0,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    accept: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any] | None:
    """轮询就绪标记，直到**就绪**或超时 · Poll the marker until ready or deadline.

    Returns:
        就绪时的状态快照；超时 ⇒ ``None``（调用方再用 :func:`read_marker` 取
        「最后阶段」的状态去发超时告警 —— 已经拿到的部分进度不能丢）。
    """
    deadline = clock() + max(0.0, float(timeout))
    while True:
        state = read_marker(marker_path)
        if state is not None and (accept is None or accept(state)) and state.get("ready"):
            return state
        if clock() >= deadline:
            return None
        sleep(interval)


# ── 文案渲染 · Rendering ──────────────────────────────────────────────


def resolve_icon(icon: str | None) -> str:
    """图标解析：配了就用它自己的，未配回落默认羊图标 · Resolve the notice icon.

    规则来自用户裁定：**配了 icon ⇒ 只用它自己的图标**（不再叠加固定图标）；
    未配 ⇒ 回落默认羊图标。主路径与兜底路径共用本函数，两侧图标形态一致。
    """
    return icon or DEFAULT_ICON


def platform_states_text(state: dict[str, Any], t: Any) -> str:
    """把平台状态渲染成一行 · Render the platform status line.

    逐平台取「平台名 + 状态」文案（locale 里按平台登记，未登记的平台回落到通用
    的「已就绪 / 未就绪」）—— 状态来自**快照**，不是探测脚本的猜测。
    """
    platforms = state.get("platforms") or {}
    expected = list(state.get("expected") or platforms.keys())
    parts: list[str] = []
    for name in expected:
        if not name:
            continue
        ready = platforms.get(str(name)) == STATE_READY
        label = t.t_or_none(f"gateway.platform_{name}") or str(name)
        text = t.t_or_none(
            f"gateway.platform_{name}_{'ready' if ready else 'pending'}"
        )
        if text is None:
            text = t.t(
                "gateway.platform_ready" if ready else "gateway.platform_pending",
                platform=label,
            )
        parts.append(text)
    return t.t("gateway.platform_sep").join(parts)


def _elapsed_text(state: dict[str, Any]) -> str:
    """启动用时文案（值层）· Elapsed startup time.

    值里带 ``s``：它是**度量**而不是文案，两种语言下同一形态（与「第 3/50 轮」
    同类 —— 占位符的值不进语言检测）。
    """
    try:
        seconds = float(state.get("ready_seconds") or 0.0)
    except (TypeError, ValueError):
        seconds = 0.0
    return f"{seconds:.1f}s"


def _pid_text(state: dict[str, Any]) -> str:
    try:
        return str(int(state.get("pid") or 0))
    except (TypeError, ValueError):
        return "?"


#: 北京时间（播报里给人类对表用）· Beijing time for the notice's timestamp.
_CST = timezone(timedelta(hours=8))


def _time_text(state: dict[str, Any]) -> str:
    """就绪时刻（北京时间）· Ready timestamp in CST.

    取快照里的 ``ready_at``：人类对表要的是**就绪那一刻**，不是脚本/网关发消息那一刻
    （两者可能差几秒，混用会让 journal 与消息对不上）。拿不到就回落当前时刻。
    """
    try:
        stamp = float(state.get("ready_at") or 0.0)
    except (TypeError, ValueError):
        stamp = 0.0
    moment = datetime.fromtimestamp(stamp, tz=_CST) if stamp > 0 else datetime.now(_CST)
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def render_ready(
    state: dict[str, Any], t: Any, *, name: str = "", icon: str | None = ""
) -> str:
    """渲染「网关已重启完成（就绪）」消息 · Render the ready notice（走 locales 双基准）.

    形态（用户裁定 · 恢复旧格式）：头部带启动用时，正文三行 —— 档案 / 平台 / 时间。
    平台的**就绪**措辞是「正常」（状态来自快照，只在真就绪时才这么说）。
    """
    return t.t(
        "gateway.ready",
        icon=resolve_icon(icon),
        name=name or state.get("profile") or "",
        profile=state.get("profile") or "",
        platforms=platform_states_text(state, t),
        elapsed=_elapsed_text(state),
        time=_time_text(state),
        pid=_pid_text(state),
    )


def render_timeout(
    state: dict[str, Any],
    t: Any,
    *,
    name: str = "",
    icon: str | None = "",
    limit: float = DEFAULT_TIMEOUT_SECONDS,
) -> str:
    """渲染「启动超时」告警 · Render the timeout alarm.

    「最后阶段」取快照里**已经拿到**的平台状态 —— 告警必须指出卡在哪一步，否则
    运维还得自己去翻日志（这正是旧脚本「写死平台状态」的反面）。
    """
    return t.t(
        "gateway.ready_timeout",
        icon=resolve_icon(icon),
        name=name or state.get("profile") or "",
        profile=state.get("profile") or "",
        platforms=platform_states_text(state, t),
        limit=int(limit),
        pid=_pid_text(state),
    )
