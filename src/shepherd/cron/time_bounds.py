"""任务级时间上限 ``until`` 的归一化与到期谓词 · Normalization + expiry predicate.

设计文档 · Design: docs/design/cron-time-bounds.md §二 / §四 4.1

本模块是 **``until`` 的唯一归一化点与唯一谓词**：

- :func:`normalize_until` —— 把用户输入（日期 / 分钟 / 秒 / ``T`` 分隔）归一化为
  存储形态 ``YYYY-MM-DD HH:MM:SS``（与 ``cron/storage.py::_TS_FMT`` 同一口径、
  **服务器本地朴素时间**）；空值 ⇒ ``None``（= 不限期）。
- :func:`ensure_future` —— 归一化值必须 **> 当前时间**（否则 ``until_in_past``）。
  要「立刻停」用 ``cron disable``，不要写一个已经过去的期限来冒充停用。
- :func:`is_expired` —— 单一谓词 ``until IS NOT NULL AND until < _fmt(now)``
  （含端点：``now <= until`` 仍允许运行）。调度侧的扫除 / 占位守卫 / 收尾与
  读取面共用它，**不在别处再写一遍**。

时区口径（§2.5）：全部按服务器本地朴素时间比较，与 cron 表达式同一坐标系。
**不接受**带时区偏移 / ``Z`` / 相对词（``today`` / ``3d``）的写法 —— 值为绝对期限，
会在审批卡等待期、进程重启之后被再次读取，排障时读不出「哪天停」。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from .storage import CronError

#: 存储形态（与 ``cron/storage.py::_TS_FMT`` 同一口径）· Stored form, server-local naive.
UNTIL_FMT = "%Y-%m-%d %H:%M:%S"

#: 拒绝码（稳定字符串；调用方据此给出 locales 文案）· Stable reject codes.
CODE_INVALID = "until_invalid"
CODE_IN_PAST = "until_in_past"

#: 输入形态提示（**唯一真源**）：locales 把它当占位符 ``{fmt}`` 注入 ——
#: zh 文案里不写拉丁字母（docs/design/i18n.md 运行时单语言检查）。
INPUT_FORMAT_HINT = "YYYY-MM-DD / YYYY-MM-DD HH:MM[:SS]"

#: 允许的四种输入形态：``YYYY-MM-DD`` / ``YYYY-MM-DD HH:MM`` / ``YYYY-MM-DD HH:MM:SS``
#: （空格或 ``T`` 分隔等价）。**不做**宽松解析 —— 带偏移量 / 相对词直接不匹配。
_INPUT_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2})(?::(\d{2}))?)?$"
)


class UntilError(CronError):
    """``until`` 输入 / 范围校验失败 · Invalid or out-of-range ``until``.

    ``code`` 是稳定拒绝码（:data:`CODE_INVALID` / :data:`CODE_IN_PAST`），
    工具层直接用它决定返回报文；**不落库**。
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _fmt(ts: datetime) -> str:
    return ts.strftime(UNTIL_FMT)


def normalize_until(value: Any) -> str | None:
    """归一化 ``until`` 输入 → 存储形态；空 ⇒ ``None``（不限期）。

    输入形态（§2.3，与 ``session_search`` 的 ``until`` 同语义 · 含端点）::

        2027-03-31          ⇒ 2027-03-31 23:59:59   只给日期 ⇒ 当天末尾
        2027-03-31 18:00    ⇒ 2027-03-31 18:00:59   分钟粒度 ⇒ 该分钟末尾
        2027-03-31 18:00:00 ⇒ 2027-03-31 18:00:00   原样
        2027-03-31T18:00:00 ⇒ 2027-03-31 18:00:00   ``T`` 分隔等价

    Raises:
        UntilError: 非法形态（``code='until_invalid'``）—— 不存在的日期、只有时间、
            带时区偏移 / ``Z``、相对词、其它格式。
    """
    raw = "" if value is None else str(value).strip()
    if not raw:
        return None
    match = _INPUT_RE.match(raw)
    if match is None:
        raise UntilError(
            CODE_INVALID,
            f"until 非法 · invalid until: {raw!r} "
            "(expects YYYY-MM-DD / YYYY-MM-DD HH:MM[:SS], local naive time; "
            "no timezone offset and no relative words)",
        )
    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    hour = match.group(4)
    minute = match.group(5)
    second = match.group(6)
    try:
        if hour is None:
            # 只给日期 ⇒ 当天末尾（含端点）
            stamp = datetime(year, month, day, 23, 59, 59)
        elif second is None:
            # 分钟粒度 ⇒ 该分钟末尾
            stamp = datetime(year, month, day, int(hour), int(minute), 59)
        else:
            stamp = datetime(year, month, day, int(hour), int(minute), int(second))
    except ValueError as exc:
        raise UntilError(CODE_INVALID, f"until 非法 · invalid until: {raw!r} ({exc})") from None
    return _fmt(stamp)


def ensure_future(until: str, *, now: datetime | None = None) -> str:
    """归一化值必须 **> 当前时间** · Reject a bound that is not in the future.

    ``now`` 可注入（测试钉死「现在」，判定不依赖测试机时区 / 当前秒）。

    Raises:
        UntilError: ``until <= now``（``code='until_in_past'``）。
    """
    moment = now or datetime.now()
    if until <= _fmt(moment):
        raise UntilError(
            CODE_IN_PAST,
            f"until 必须是未来时刻 · until must be in the future: "
            f"{until} <= {_fmt(moment)}（要立刻停用请用 cron disable）",
        )
    return until


def _until_of(job_or_until: Any) -> Any:
    """从任务行 / dict 或裸字符串取出 ``until`` 值 · Extract the bound from either shape."""
    if job_or_until is None or isinstance(job_or_until, str):
        return job_or_until
    if isinstance(job_or_until, Mapping):
        return job_or_until.get("until")
    try:
        return job_or_until["until"]
    except (KeyError, IndexError, TypeError):
        return getattr(job_or_until, "until", None)


def is_expired(job_or_until: Any, *, now: datetime | None = None) -> bool:
    """任务是否已过时间上限 · Single expiry predicate (§4.1).

    ``expired ⇔ until IS NOT NULL AND until < _fmt(now)`` —— **含端点**：
    ``now == until`` 仍允许运行，``now = until + 1s`` 才算到期。

    Args:
        job_or_until: 任务 dict / row（取 ``until`` 列）**或** 归一化的 ``until`` 字符串；
            ``None`` / 空串 ⇒ 不限期（恒 ``False``）。
        now: 可注入的当前时间（缺省 ``datetime.now()``，本地朴素时间）。
    """
    until = _until_of(job_or_until)
    if not until:
        return False
    moment = now or datetime.now()
    return str(until) < _fmt(moment)
