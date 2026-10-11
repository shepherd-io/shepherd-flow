"""业务线命中事件日志 —— append-only JSONL（设计 §6.2 采集 / §6.8 运行位置与开关）。

机制（为什么是这份形态）：

- **字段同源**：一行一条消息，键集**直接取** ``BusinessLineHit.to_dict()``（同源 ⇒
  不存在「命中 A、采集到 B」的第二次真相）。本模块**不定义字段**，只负责落盘。
- **语料全量**：含 ``msg`` 消息原文，**不截断、不设时间窗口** —— 挖掘「别名候选」
  必须知道用户原话（设计 §6.2 两条字段纪律）。保留策略是**配置项**
  （:class:`Retention`），默认 = 全量（什么都不裁）。
- **只追加**：``O_APPEND`` 单行写入 + ``flock`` 跨进程串行（多网关共用一份语料）。
- **静默降级**：写失败 / 锁超时一律不抛异常 —— 统计是附加数据，绝不能阻塞主流程。
  但**采集与分析解耦**（设计 §6.8）：分析器关掉采集照常跑，所以本模块**没有开关**。
- **读的腿**：:meth:`BusinessLineEventLog.read_all` 供批次 3 的分析器与测试消费 ——
  「只写不读」正是本机制此前失效的形态。

Design: docs/design/business-line.md §6.2 / §6.8
"""

from __future__ import annotations

import fcntl
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from ..paths import get_data_dir
from .business_line import BusinessLineHit

#: 缺省文件名（运行时数据目录下）· Default file name under ``$SHEPHERD_HOME/data``.
EVENTS_FILENAME = "business_line_events.jsonl"

#: 路径覆盖环境变量 · Path override env var（测试 / 多部署）。
EVENTS_PATH_ENV = "SHEPHERD_BUSINESS_LINE_EVENTS"

#: 单次写锁等待上限 · Lock acquisition deadline（秒）。
_LOCK_TIMEOUT = 1.0


def hit_keys() -> tuple[str, ...]:
    """事件的权威键集 —— 取自 ``BusinessLineHit.to_dict()``（**唯一真源**）。

    「字段非哑」的可测判据：落盘的一行里每个键都必须出现在这里，且每个键都能被
    读取方消费（批次 3 分析器按同一键集解析）。
    """
    return tuple(BusinessLineHit().to_dict().keys())


@dataclass(frozen=True)
class Retention:
    """保留策略（**配置项**，默认全量）· Retention policy (opt-in, default full).

    设计 §6.2 / §十：语料当前**全量保留**（含原文）；时间窗口与体积上限**留作配置项**，
    部署侧自行评估合规要求。⇒ 默认 ``None`` = 不裁；显式配了它才发生裁剪。

    Attributes:
        max_bytes: 文件体积上限（字节）。``None`` = 无上限。
        max_age_days: 保留天数（按行内 ``ts`` 判定）。``None`` = 不按时间裁。
    """

    max_bytes: Optional[int] = None
    max_age_days: Optional[int] = None

    @property
    def enabled(self) -> bool:
        """是否启用裁剪（两项都未配 ⇒ 全量保留，什么都不做）。"""
        return self.max_bytes is not None or self.max_age_days is not None


def default_events_path() -> str:
    """缺省落盘路径 · Default path —— ``$SHEPHERD_HOME/data/business_line_events.jsonl``。

    可用 ``SHEPHERD_BUSINESS_LINE_EVENTS`` 覆盖（测试 / 多部署）；路径解析集中在
    :mod:`shepherd.paths`，不在调用方手拼 ``~/.shepherd/...``。
    """
    override = os.environ.get(EVENTS_PATH_ENV, "").strip()
    if override:
        return os.path.expanduser(override)
    return os.path.join(get_data_dir(), EVENTS_FILENAME)


class BusinessLineEventLog:
    """append-only JSONL 事件日志（线程/进程安全，失败静默）。

    所有 public 写方法：加 ``flock`` → 追加一行 → 失败吞掉（``record`` 返回 ``False``）。
    """

    def __init__(
        self,
        path: Optional[str] = None,
        *,
        retention: Optional[Retention] = None,
        lock_timeout: float = _LOCK_TIMEOUT,
    ) -> None:
        self._path = Path(path or default_events_path())
        self._lock_path = Path(str(self._path) + ".lock")
        self._retention = retention or Retention()
        self._lock_timeout = lock_timeout

    # ── 只读面 ──────────────────────────────────────────────

    @property
    def path(self) -> str:
        return str(self._path)

    @property
    def retention(self) -> Retention:
        return self._retention

    def read_all(self) -> list[dict[str, Any]]:
        """读全部事件（无锁 —— 供分析器 / 测试；写走 :meth:`record` 加锁）。

        坏行（半截写 / 人工编辑）**跳过并保留其余** —— 一行坏不该让整份语料读不出来。
        """
        try:
            if not self._path.is_file():
                return []
            out: list[dict[str, Any]] = []
            with open(self._path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(row, dict):
                        out.append(row)
            return out
        except Exception:  # noqa: BLE001 - 读失败 ⇒ 视作空（统计不阻塞主流程）
            return []

    # ── 写入面 ──────────────────────────────────────────────

    def record(self, hit: BusinessLineHit | dict[str, Any]) -> bool:
        """追加一条事件（一行）。返回是否写入成功；任何失败静默返回 ``False``。

        入参接受 :class:`BusinessLineHit` 或等价的 dict（分析器回放 / 测试）。
        dict 只做一次浅规范化：**键集由调用方保证来自 ``hit_keys()``**（本模块不定义字段）。
        """
        try:
            row = hit.to_dict() if isinstance(hit, BusinessLineHit) else dict(hit)
            line = json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
        except Exception:  # noqa: BLE001 - 序列化失败（畸形对象）⇒ 静默跳过
            return False
        return self._append_line(line)

    def _append_line(self, line: str) -> bool:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o644)
            try:
                deadline = time.monotonic() + self._lock_timeout
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except (BlockingIOError, OSError):
                        if time.monotonic() >= deadline:
                            return False  # 锁超时 ⇒ 静默跳过（不阻塞主流程）
                        time.sleep(0.01)
                try:
                    if self._retention.enabled:
                        self._prune_locked()
                    data = line.encode("utf-8")
                    wfd = os.open(self._path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o644)
                    try:
                        os.write(wfd, data)
                        os.fsync(wfd)
                    finally:
                        os.close(wfd)
                    return True
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        except Exception:  # noqa: BLE001 - 附加数据，绝不阻塞主流程
            return False

    # ── 保留策略（仅在显式配置时生效）────────────────────────

    def _prune_locked(self) -> None:
        """按配置裁剪旧事件（调用方已持锁）。

        ⚠️ 只在 :class:`Retention` 显式配置时走到这里 —— 默认全量 ⇒ 本方法不被调用。
        裁剪是**重写**（保留最新行），所以它天然与「只追加」互斥：全量模式下一次
        也不会发生；配置模式下的裁剪**必须在写出新行之前**做，否则刚写的那行会被裁掉。
        """
        r = self._retention
        try:
            if not self._path.is_file():
                return
            rows = self.read_all()
            kept = rows
            if r.max_age_days is not None:
                cutoff = time.time() - r.max_age_days * 86400
                kept = [row for row in kept if ts_epoch(row.get("ts", "")) >= cutoff]
            if r.max_bytes is not None:
                size = 0
                tail: list[dict[str, Any]] = []
                for row in reversed(kept):
                    size += len(json.dumps(row, ensure_ascii=False).encode("utf-8")) + 1
                    if size > r.max_bytes:
                        break
                    tail.append(row)
                kept = list(reversed(tail))
            if len(kept) == len(rows) and all(a is b for a, b in zip(kept, rows)):
                return
            tmp = str(self._path) + ".prune.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                for row in kept:
                    f.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self._path)
        except Exception:  # noqa: BLE001 - 裁剪失败 ⇒ 保留原文件（宁可多留，不可丢）
            pass


def ts_epoch(ts: Any) -> float:
    """解析事件 ``ts``（``%Y-%m-%dT%H:%M:%S%z`` 或 epoch 数字）→ epoch 秒。

    解析不出来 ⇒ 返回 ``inf``（**保留**该行：宁可多留，不可因时间戳畸形丢语料）。

    **公开**（批次 4 起）：调度侧的「自上次分析以来有几条新事件」按同一份解析实现
    计数 —— 事件时间戳只有一个解析来源（保留策略与到点判据共用本函数）。
    """
    if isinstance(ts, (int, float)):
        return float(ts)
    s = str(ts or "").strip()
    if not s:
        return float("inf")
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return time.mktime(time.strptime(s, fmt))
        except Exception:  # noqa: BLE001 - 换下一个格式
            continue
    return float("inf")


# ── 缺省单例（网关共用一份语料）· Default singleton ──────────────────────

_default_log: Optional[BusinessLineEventLog] = None


def default_log() -> BusinessLineEventLog:
    """缺省单例（路径按 :func:`default_events_path` 解析一次）。"""
    global _default_log
    if _default_log is None:
        _default_log = BusinessLineEventLog()
    return _default_log


def record_hit(
    hit: BusinessLineHit | dict[str, Any],
    *,
    log: Optional[BusinessLineEventLog] = None,
) -> bool:
    """落一条业务线命中事件（缺省走单例；测试可传独立 ``log``）。"""
    return (log or default_log()).record(hit)
