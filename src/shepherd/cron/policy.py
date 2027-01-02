"""cron 调度策略纯函数 — 误点（misfire）/ 重叠 / 抖动 / 命名资源锁名（0.10.0 · #123）。

设计文档 · Design: docs/design/scheduling.md（「误点策略、重叠、命名资源锁与调度抖动」）

本模块**不依赖数据库、不读时钟**（调用方传 ``now``）—— 便于穷举与复算：

- :func:`normalize_policy_fields` —— 校验枚举 / 范围 / 锁名；create / update / CLI / 工具共用；
- :func:`effective_policy` —— 把缺省 / 旧行归一成完整生效策略（``show`` / ``list`` /
  ``validate`` / ``dry_run`` 永远读它）；
- :func:`missed_slots` —— 从 ``due_at``（含）起按表达式**逐槽**回推到 ``now``（**不用除法**
  —— 月 / 日 / 5 / 6 段表达式用周期除法会错）；
- :func:`decide_misfire` —— 占领前的决策：``run``（补跑一次）/ ``skip``（放弃并推进）；
- :func:`jitter_offset` —— 确定性抖动（``sha256(f"{job_id}:{base_slot}")``，可复算）；
- :func:`next_run_with_policy` —— 基准槽 + 抖动；
- :func:`parse_resource_locks` —— 锁名规范化（去重、字典序）。

默认值逐项等于现状（``catch_up_once`` + 不限迟到 + ``queue`` + 0 抖动 + 无锁）——
未配置任何新字段的存量任务行为逐字不变。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta
from typing import Any

import croniter

from .storage import CronError, _TS_FMT

# ── 枚举取值 · Enumerations ──────────────────────────────────────────

#: 误点策略：补跑一次（默认，= 现状「只补跑一次」）/ 直接跳过。
MISFIRE_CATCH_UP_ONCE = "catch_up_once"
MISFIRE_SKIP = "skip"
MISFIRE_POLICIES: tuple[str, ...] = (MISFIRE_CATCH_UP_ONCE, MISFIRE_SKIP)

#: 重叠策略：排队（默认，= 现状「下个 tick 再试」）/ 放弃当前槽位并推进。
OVERLAP_QUEUE = "queue"
OVERLAP_SKIP = "skip"
OVERLAP_POLICIES: tuple[str, ...] = (OVERLAP_QUEUE, OVERLAP_SKIP)

# ── 边界 · Bounds ────────────────────────────────────────────────────

#: 最大迟到窗口上限（秒）= 30 天。
MAX_LATENESS_SECONDS_MAX = 2592000
#: 抖动上限（秒）。
MAX_JITTER_SECONDS_MAX = 300
#: 单条任务最多声明的命名锁数量。
MAX_RESOURCE_LOCKS = 8
#: 锁名形态：字母数字开头，其余字母数字与 ``._:-``，总长 ≤ 64。
RESOURCE_LOCK_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
#: ``missed_slots`` 的默认回溯上限（防长时间停机死循环）。
MISSED_SLOTS_CAP = 1000

# ── 跳过原因（``cron_run_log.skip_reason`` 的取值集合）· Skip reasons ────

REASON_MISFIRE_CATCH_UP = "misfire_catch_up"
REASON_MISFIRE_SKIP = "misfire_skip"
REASON_MISFIRE_WINDOW_EXCEEDED = "misfire_window_exceeded"
REASON_OVERLAP_SKIP = "overlap_skip"
REASON_LOCK_CONFLICT = "lock_conflict"
SKIP_REASONS: tuple[str, ...] = (
    REASON_MISFIRE_CATCH_UP,
    REASON_MISFIRE_SKIP,
    REASON_MISFIRE_WINDOW_EXCEEDED,
    REASON_OVERLAP_SKIP,
    REASON_LOCK_CONFLICT,
)

# ── 拒绝码（稳定字符串；调用方据此给出 locales 文案）· Stable reject codes ──

CODE_MISFIRE_POLICY_INVALID = "misfire_policy_invalid"
CODE_MAX_LATENESS_INVALID = "max_lateness_invalid"
CODE_OVERLAP_POLICY_INVALID = "overlap_policy_invalid"
CODE_MAX_JITTER_INVALID = "max_jitter_invalid"
CODE_RESOURCE_LOCKS_INVALID = "resource_locks_invalid"

#: 策略字段（``cron_jobs`` 列名）—— create / update / 审计共用同一组名字。
POLICY_FIELDS: tuple[str, ...] = (
    "misfire_policy",
    "max_lateness_seconds",
    "overlap_policy",
    "max_jitter_seconds",
    "resource_locks",
)

#: 默认值（唯一真源）—— 逐项等于现状。
DEFAULT_POLICY: dict[str, Any] = {
    "misfire_policy": MISFIRE_CATCH_UP_ONCE,
    "max_lateness_seconds": None,
    "overlap_policy": OVERLAP_QUEUE,
    "max_jitter_seconds": 0,
    "resource_locks": "[]",
}


class PolicyError(CronError):
    """策略字段校验失败 · Invalid policy field.

    ``code`` 是稳定拒绝码（:data:`CODE_MISFIRE_POLICY_INVALID` 等），工具层 / 预检
    直接用它决定返回报文；**不落库**。
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# ── 小工具 · Helpers ─────────────────────────────────────────────────


def _fmt(ts: datetime) -> str:
    return ts.strftime(_TS_FMT)


def _as_dt(value: Any) -> datetime | None:
    """接受 ``datetime`` 或本地时间字符串；解析不了 ⇒ ``None``。"""
    if isinstance(value, datetime):
        return value
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.strptime(text[:19], _TS_FMT)
    except ValueError:
        return None


def _as_int(value: Any) -> int | None:
    """严格整数（拒绝 ``bool`` 与带小数的字符串）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r"[+-]?\d+", text):
            return int(text)
    return None


def shift_slot(slot: str, seconds: int) -> str:
    """本地时间槽位字符串 + 秒数（``shift_slot("... 08:00:00", 30)``）。"""
    base = _as_dt(slot)
    if base is None:
        raise PolicyError(CODE_MAX_JITTER_INVALID, f"无法解析的槽位 · bad slot: {slot!r}")
    return _fmt(base + timedelta(seconds=int(seconds)))


# ── 资源锁名规范化 · Resource lock names ──────────────────────────────


def parse_resource_locks(value: Any) -> list[str]:
    """锁名规范化 —— 接受 JSON 数组 / 逗号串 / list；去重 + 字典序；空 ⇒ ``[]``。

    Raises:
        PolicyError: 类型非法 / 名字不合 :data:`RESOURCE_LOCK_NAME_RE` / 超过
            :data:`MAX_RESOURCE_LOCKS` 个（``code='resource_locks_invalid'``）。
    """
    if value is None:
        return []
    raw: Any = value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                raw = json.loads(text)
            except (ValueError, TypeError) as exc:
                raise PolicyError(
                    CODE_RESOURCE_LOCKS_INVALID,
                    f"资源锁列表不是合法 JSON 数组 · invalid resource_locks JSON: {exc}",
                ) from None
        else:
            raw = text.split(",")
    if not isinstance(raw, (list, tuple, set)):
        raise PolicyError(
            CODE_RESOURCE_LOCKS_INVALID,
            f"资源锁列表类型非法 · invalid resource_locks: {value!r}",
        )

    names: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise PolicyError(
                CODE_RESOURCE_LOCKS_INVALID,
                f"资源锁名必须是字符串 · resource lock name must be a string: {item!r}",
            )
        name = item.strip()
        if not name:
            continue
        if not RESOURCE_LOCK_NAME_RE.match(name):
            raise PolicyError(
                CODE_RESOURCE_LOCKS_INVALID,
                f"资源锁名非法 · invalid resource lock name: {name!r} "
                "(expects ^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$)",
            )
        names.append(name)
    unique = sorted(set(names))
    if len(unique) > MAX_RESOURCE_LOCKS:
        raise PolicyError(
            CODE_RESOURCE_LOCKS_INVALID,
            f"资源锁数量超限 · too many resource locks: {len(unique)} (max {MAX_RESOURCE_LOCKS})",
        )
    return unique


def locks_to_json(names: list[str]) -> str:
    """规范化锁名 → 存储形态（JSON 字符串数组，字典序）。"""
    return json.dumps(sorted(set(names)))


# ── 校验 · Normalize ─────────────────────────────────────────────────


def normalize_policy_fields(
    *,
    misfire_policy: Any = None,
    max_lateness_seconds: Any = None,
    overlap_policy: Any = None,
    max_jitter_seconds: Any = None,
    resource_locks: Any = None,
) -> dict[str, Any]:
    """校验并规范化**显式给出**的策略字段（``None`` = 未给出，不出现在返回里）。

    ``max_lateness_seconds=0`` 表示「不限迟到」⇒ 归一成 ``None``（清空窗口）。
    ``resource_locks`` 归一成存储形态（JSON 字符串数组）。

    Raises:
        PolicyError: 任一字段非法（``code`` 为稳定拒绝码）。
    """
    out: dict[str, Any] = {}

    if misfire_policy is not None:
        value = str(misfire_policy).strip().lower()
        if value not in MISFIRE_POLICIES:
            raise PolicyError(
                CODE_MISFIRE_POLICY_INVALID,
                f"未知误点策略 · invalid misfire_policy: {misfire_policy!r} "
                f"(valid: {', '.join(MISFIRE_POLICIES)})",
            )
        out["misfire_policy"] = value

    if max_lateness_seconds is not None:
        raw = str(max_lateness_seconds).strip() if isinstance(max_lateness_seconds, str) else max_lateness_seconds
        if raw == "":
            out["max_lateness_seconds"] = None
        else:
            seconds = _as_int(max_lateness_seconds)
            if seconds is None or seconds < 0 or seconds > MAX_LATENESS_SECONDS_MAX:
                raise PolicyError(
                    CODE_MAX_LATENESS_INVALID,
                    f"最大迟到窗口非法 · invalid max_lateness_seconds: {max_lateness_seconds!r} "
                    f"(expects 0..{MAX_LATENESS_SECONDS_MAX}, 0 = unlimited)",
                )
            out["max_lateness_seconds"] = None if seconds == 0 else seconds

    if overlap_policy is not None:
        value = str(overlap_policy).strip().lower()
        if value not in OVERLAP_POLICIES:
            raise PolicyError(
                CODE_OVERLAP_POLICY_INVALID,
                f"未知重叠策略 · invalid overlap_policy: {overlap_policy!r} "
                f"(valid: {', '.join(OVERLAP_POLICIES)})",
            )
        out["overlap_policy"] = value

    if max_jitter_seconds is not None:
        seconds = _as_int(max_jitter_seconds)
        if seconds is None or seconds < 0 or seconds > MAX_JITTER_SECONDS_MAX:
            raise PolicyError(
                CODE_MAX_JITTER_INVALID,
                f"最大抖动秒数非法 · invalid max_jitter_seconds: {max_jitter_seconds!r} "
                f"(expects 0..{MAX_JITTER_SECONDS_MAX})",
            )
        out["max_jitter_seconds"] = seconds

    if resource_locks is not None:
        out["resource_locks"] = locks_to_json(parse_resource_locks(resource_locks))

    return out


def effective_policy(job: dict[str, Any] | None) -> dict[str, Any]:
    """把缺省 / 旧行归一成完整生效策略（永远不是「没配置」）。

    返回键：``misfire_policy`` / ``max_lateness_seconds`` / ``overlap_policy`` /
    ``max_jitter_seconds`` / ``next_run_jitter_seconds`` / ``resource_locks``
    （``resource_locks`` 为 name 列表）。
    """
    data = job or {}

    misfire = str(data.get("misfire_policy") or "").strip().lower()
    if misfire not in MISFIRE_POLICIES:
        misfire = MISFIRE_CATCH_UP_ONCE

    overlap = str(data.get("overlap_policy") or "").strip().lower()
    if overlap not in OVERLAP_POLICIES:
        overlap = OVERLAP_QUEUE

    lateness = _as_int(data.get("max_lateness_seconds"))
    if lateness is None or lateness <= 0 or lateness > MAX_LATENESS_SECONDS_MAX:
        lateness = None

    max_jitter = _as_int(data.get("max_jitter_seconds")) or 0
    if max_jitter < 0:
        max_jitter = 0
    if max_jitter > MAX_JITTER_SECONDS_MAX:
        max_jitter = MAX_JITTER_SECONDS_MAX

    applied_jitter = _as_int(data.get("next_run_jitter_seconds")) or 0
    if applied_jitter < 0:
        applied_jitter = 0

    try:
        locks = parse_resource_locks(data.get("resource_locks"))
    except PolicyError:
        locks = []

    return {
        "misfire_policy": misfire,
        "max_lateness_seconds": lateness,
        "overlap_policy": overlap,
        "max_jitter_seconds": max_jitter,
        "next_run_jitter_seconds": applied_jitter,
        "resource_locks": locks,
    }


# ── 误点槽位回溯 · Missed slots ───────────────────────────────────────


def missed_slots(
    schedule: str,
    due_at: Any,
    now: Any,
    *,
    cap: int = MISSED_SLOTS_CAP,
) -> dict[str, Any]:
    """从 ``due_at``（含）起按表达式逐槽推进到 ``≤ now``；返回聚合计数。

    **不用除法**（月 / 日 / 5 / 6 段表达式用周期除法会错）。最老槽位就是 ``due_at``。

    Returns:
        ``{"missed_count", "first_missed_at", "last_missed_at", "capped"}``；
        ``due_at > now`` ⇒ ``missed_count=0``。超过 ``cap`` ⇒ ``missed_count=cap`` +
        ``capped=True``（不无限循环）。
    """
    due = _as_dt(due_at)
    moment = _as_dt(now)
    if due is None or moment is None:
        raise PolicyError(CODE_MISFIRE_POLICY_INVALID, "无法解析槽位 / 时刻 · bad due_at or now")
    if due > moment:
        return {
            "missed_count": 0,
            "first_missed_at": None,
            "last_missed_at": None,
            "capped": False,
        }

    expr = (schedule or "").strip()
    try:
        iterator = croniter.croniter(expr, due)
    except Exception:  # noqa: BLE001 - 非法表达式：按「只有 due_at 一个槽位」处理
        return {
            "missed_count": 1,
            "first_missed_at": _fmt(due),
            "last_missed_at": _fmt(due),
            "capped": False,
        }

    limit = max(1, int(cap))
    count = 1
    last = due
    capped = False
    while True:
        try:
            nxt = iterator.get_next(datetime)
        except Exception:  # noqa: BLE001 - 表达式走到尽头（如 2 月 31 日）⇒ 停止
            break
        if nxt > moment:
            break
        if count >= limit:
            capped = True
            break
        count += 1
        last = nxt
    return {
        "missed_count": count,
        "first_missed_at": _fmt(due),
        "last_missed_at": _fmt(last),
        "capped": capped,
    }


# ── 误点决策 · Misfire decision ────────────────────────────────────────


def decide_misfire(job: dict[str, Any], now: Any, due_at: Any = None) -> dict[str, Any]:
    """占位**之前**的到期决策：``run``（执行）/ ``skip``（不执行，推进 next_run）。

    - ``max_lateness_seconds`` 非空且 ``lateness > max_lateness_seconds`` ⇒ 跳过
      （``misfire_window_exceeded``，``skipped_count = missed_count``）；
    - ``misfire_policy=skip`` **且 ``missed_count > 1``** ⇒ 跳过（``misfire_skip``，
      ``skipped_count = missed_count``）；
    - 否则补跑一次（``misfire_catch_up``）：``skipped_count = missed_count - 1``。

    ``missed_count <= 1`` 是**正常按时到期**（``due_at`` 含在计数里）：不因
    ``misfire_policy=skip`` 跳过，仍受 ``max_lateness_seconds`` 窗口约束。
    ``missed_count <= 0`` 时按普通 exec 处理（``skipped_count=0``）。

    Returns:
        ``{"action", "skip_reason", "missed_count", "skipped_count", "scheduled_for",
        "lateness_seconds", "capped"}``。
    """
    moment = _as_dt(now)
    if moment is None:
        raise PolicyError(CODE_MISFIRE_POLICY_INVALID, "无法解析 now")
    slot = due_at if due_at is not None else job.get("next_run_at")
    due = _as_dt(slot)
    scheduled_for = _fmt(due) if due is not None else (str(slot) if slot else None)
    policy = effective_policy(job)

    if due is None:
        # 到期时刻读不出来（脏行）⇒ 按普通 exec，绝不无限跳过
        return {
            "action": "run",
            "skip_reason": None,
            "missed_count": 1,
            "skipped_count": 0,
            "scheduled_for": scheduled_for,
            "lateness_seconds": 0,
            "capped": False,
        }

    info = missed_slots(str(job.get("schedule") or ""), due, moment)
    missed = int(info["missed_count"])
    capped = bool(info["capped"])
    lateness = max(0, int((moment - due).total_seconds()))

    if missed <= 0:
        return {
            "action": "run",
            "skip_reason": None,
            "missed_count": missed,
            "skipped_count": 0,
            "scheduled_for": scheduled_for,
            "lateness_seconds": lateness,
            "capped": capped,
        }

    window = policy["max_lateness_seconds"]
    if window is not None and lateness > int(window):
        return {
            "action": "skip",
            "skip_reason": REASON_MISFIRE_WINDOW_EXCEEDED,
            "missed_count": missed,
            "skipped_count": missed,
            "scheduled_for": scheduled_for,
            "lateness_seconds": lateness,
            "capped": capped,
        }
    if policy["misfire_policy"] == MISFIRE_SKIP and missed > 1:
        # 只有**真的错过了后续槽位**才放弃；missed_count=1 是正常按时到期（due_at 含在计数里）
        return {
            "action": "skip",
            "skip_reason": REASON_MISFIRE_SKIP,
            "missed_count": missed,
            "skipped_count": missed,
            "scheduled_for": scheduled_for,
            "lateness_seconds": lateness,
            "capped": capped,
        }
    skipped = missed - 1
    return {
        "action": "run",
        "skip_reason": REASON_MISFIRE_CATCH_UP if skipped > 0 else None,
        "missed_count": missed,
        "skipped_count": skipped,
        "scheduled_for": scheduled_for,
        "lateness_seconds": lateness,
        "capped": capped,
    }


# ── 抖动 · Jitter ────────────────────────────────────────────────────


def jitter_offset(job_id: str, base_slot: str, max_jitter: int) -> int:
    """确定性抖动偏移（秒）：``sha256(f"{job_id}:{base_slot}")`` 前 4 字节取模。

    ``max_jitter <= 0`` ⇒ 恒 0；同一 job / 槽位可复算（``show`` 可复现）。
    """
    bound = _as_int(max_jitter) or 0
    if bound <= 0:
        return 0
    digest = hashlib.sha256(f"{job_id}:{base_slot}".encode("utf-8")).digest()
    value = int.from_bytes(digest[:4], "big")
    return value % (int(bound) + 1)


def next_run_with_policy(job: dict[str, Any], base: Any = None) -> tuple[str, int]:
    """基准槽（``compute_next_run``）+ 抖动偏移 → ``(next_run_at, jitter_seconds)``。

    默认 ``max_jitter_seconds=0`` ⇒ 与旧实现（``compute_next_run``）逐字相同。
    """
    from .scheduler import compute_next_run  # 迟导入：避免 policy ↔ scheduler 循环导入

    moment = _as_dt(base) or datetime.now()
    baseline = compute_next_run(str(job.get("schedule") or ""), base=moment)
    policy = effective_policy(job)
    job_id = str(job.get("id") or job.get("job_id") or "")
    offset = jitter_offset(job_id, baseline, policy["max_jitter_seconds"])
    if offset <= 0:
        return baseline, 0
    return shift_slot(baseline, offset), offset


__all__ = [
    "CODE_MAX_JITTER_INVALID",
    "CODE_MAX_LATENESS_INVALID",
    "CODE_MISFIRE_POLICY_INVALID",
    "CODE_OVERLAP_POLICY_INVALID",
    "CODE_RESOURCE_LOCKS_INVALID",
    "DEFAULT_POLICY",
    "MAX_JITTER_SECONDS_MAX",
    "MAX_LATENESS_SECONDS_MAX",
    "MAX_RESOURCE_LOCKS",
    "MISFIRE_CATCH_UP_ONCE",
    "MISFIRE_POLICIES",
    "MISFIRE_SKIP",
    "MISSED_SLOTS_CAP",
    "OVERLAP_POLICIES",
    "OVERLAP_QUEUE",
    "OVERLAP_SKIP",
    "POLICY_FIELDS",
    "PolicyError",
    "REASON_LOCK_CONFLICT",
    "REASON_MISFIRE_CATCH_UP",
    "REASON_MISFIRE_SKIP",
    "REASON_MISFIRE_WINDOW_EXCEEDED",
    "REASON_OVERLAP_SKIP",
    "RESOURCE_LOCK_NAME_RE",
    "SKIP_REASONS",
    "decide_misfire",
    "effective_policy",
    "jitter_offset",
    "locks_to_json",
    "missed_slots",
    "next_run_with_policy",
    "normalize_policy_fields",
    "parse_resource_locks",
    "shift_slot",
]
