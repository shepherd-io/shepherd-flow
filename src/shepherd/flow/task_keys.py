"""Task 标识（task_key）与项目级 Task 序列 · Kernel-issued human-readable task key.

设计依据 · Design: docs/design/work-item-status-and-roles.md §8.10
                 docs/contracts/api-v1.yaml（Task.task_key / projects.task_*_settings）

口径（0.4.0 · #246 + #283）：

- ``flow_tasks.task_key`` = 项目内可读编号，默认格式 ``<prefix>-<batch:02>-<seq:0N>``
  （默认 ``T-00-001``）。**分配即落库**（INSERT 同事务），编号不可变。
- 序列 = ``project_task_seq(project_id PK, next_value)``：**按项目**递增、永不复用。
  ``next_value`` 是「下一条将发出的号」；存量项目可显式 seed（见
  ``shepherd.cli project seed-task-seq``）。
- 进位：批次段开启时每批 999 号 —— ``T-00-001`` … ``T-00-999`` → ``T-01-001``。
- 057 · #359：项目设置 ``task_key_batch_segment``（默认 ON）。关闭时**没有批次段、
  不进位**：``{prefix}-{seq:0{padding}d}``（如 ``OR-483`` / ``OR-1000``）。
- 格式受约束（前缀 1–8 位大写字母/数字、padding 批次段开启时 1–6 / 关闭时 0–6），
  **没有**自由文本 ``external_task_key`` 列。
- 项目开关 ``task_key_mode``：``auto``（默认）每次建 Task 都发号；``off`` 只不发号
  （不建 sequence 行），**不影响建 Task**。
- 号一经写入不可改（触发器 ``trg_task_key_immutable`` 兜底）。
- 失败不消耗号：序列自增与 Task INSERT 在同一事务，整笔回滚时号也不涨。
"""

from __future__ import annotations

import re
import sqlite3

#: 项目开关：``auto`` = 每次建 Task 发号（默认 ON）；``off`` = 不发号、不建 sequence 行
TASK_KEY_MODE_AUTO = "auto"
TASK_KEY_MODE_OFF = "off"
VALID_TASK_KEY_MODES = (TASK_KEY_MODE_AUTO, TASK_KEY_MODE_OFF)
DEFAULT_TASK_KEY_MODE = TASK_KEY_MODE_AUTO

#: 编号前缀（项目设置）：默认 ``T``；1–8 位大写字母/数字（形状受约束，不收任意字符串）
DEFAULT_TASK_KEY_PREFIX = "T"
TASK_KEY_PREFIX_RE = re.compile(r"^[A-Z0-9]{1,8}$")

#: 编号是否带批次段（项目设置，057 · #359）：默认 True = 旧格式 ``T-00-001``；
#: False ⇒ ``{prefix}-{seq:0{padding}d}``（如 ``OR-483``），越过 999 继续递增、不进位。
DEFAULT_TASK_KEY_BATCH_SEGMENT = True

#: 序号补零宽度（项目设置）：默认 3；批次段开启时 1–6，关闭时 0–6（0 = 不补零）
DEFAULT_TASK_KEY_PADDING = 3
TASK_KEY_PADDING_MIN = 1
TASK_KEY_PADDING_MIN_WITHOUT_BATCH = 0
TASK_KEY_PADDING_MAX = 6

#: 每批号数：999 进位（``T-00-999`` → ``T-01-001``）
TASK_KEY_BATCH = 999

#: project_task_seq.next_value 的默认值（= 下一条将发出的号）
_FIRST_NUMBER = 1


class TaskKeyError(ValueError):
    """task_key 设置 / 格式不合法（写侧不静默回落默认值）。"""


def normalize_task_key_mode(value: object) -> str:
    """校验并归一项目开关 ``task_key_mode``；非法 ⇒ :class:`TaskKeyError`。"""
    raw = str(value or "").strip().lower()
    if raw not in VALID_TASK_KEY_MODES:
        raise TaskKeyError(
            f"task_key_mode 只能是 {' / '.join(VALID_TASK_KEY_MODES)}: {value!r}"
        )
    return raw


def task_key_mode_of(row: sqlite3.Row) -> str:
    """读侧兜底：缺列 / 非法存量值 ⇒ ``auto``（默认 ON）。"""
    keys = row.keys() if hasattr(row, "keys") else ()
    raw = str(row["task_key_mode"] or "").strip().lower() if "task_key_mode" in keys else ""
    return raw if raw in VALID_TASK_KEY_MODES else DEFAULT_TASK_KEY_MODE


def normalize_task_key_prefix(value: object) -> str:
    """校验并归一编号前缀（1–8 位大写字母/数字）；非法 ⇒ :class:`TaskKeyError`。"""
    raw = str(value or "").strip()
    if not TASK_KEY_PREFIX_RE.match(raw):
        raise TaskKeyError(
            f"task_key_prefix 只能是 1–8 位大写字母/数字（如 T）: {value!r}"
        )
    return raw


def task_key_prefix_of(row: sqlite3.Row) -> str:
    """读侧兜底：缺列 / 非法存量值 ⇒ ``T``。"""
    keys = row.keys() if hasattr(row, "keys") else ()
    raw = str(row["task_key_prefix"] or "").strip() if "task_key_prefix" in keys else ""
    return raw if TASK_KEY_PREFIX_RE.match(raw) else DEFAULT_TASK_KEY_PREFIX


def normalize_task_key_padding(value: object, *, batch_segment: bool = True) -> int:
    """校验并归一并列宽度；非法 ⇒ :class:`TaskKeyError`。

    批次段开启（默认）时 1–6（0 非法）；关闭时 0–6（0 = 不补零）。
    """
    if isinstance(value, bool):
        raise TaskKeyError(f"task_key_padding 必须是整数: {value!r}")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise TaskKeyError(f"task_key_padding 必须是整数: {value!r}") from exc
    low = TASK_KEY_PADDING_MIN if batch_segment else TASK_KEY_PADDING_MIN_WITHOUT_BATCH
    if not low <= number <= TASK_KEY_PADDING_MAX:
        hint = "" if batch_segment else "（批次段开启时为 1..6）"
        raise TaskKeyError(
            f"task_key_padding 必须在 {low}..{TASK_KEY_PADDING_MAX} 之间{hint}: {value!r}"
        )
    return number


def task_key_padding_of(row: sqlite3.Row, *, batch_segment: bool = True) -> int:
    """读侧兜底：缺列 / 非法存量值 ⇒ 3。

    批次段关闭时 0 是合法值（0 = 不补零）；其他越界值 / 缺列仍回落默认 3。
    """
    keys = row.keys() if hasattr(row, "keys") else ()
    raw = row["task_key_padding"] if "task_key_padding" in keys else None
    try:
        number = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_TASK_KEY_PADDING
    low = TASK_KEY_PADDING_MIN if batch_segment else TASK_KEY_PADDING_MIN_WITHOUT_BATCH
    if low <= number <= TASK_KEY_PADDING_MAX:
        return number
    return DEFAULT_TASK_KEY_PADDING


def normalize_task_key_batch_segment(value: object) -> bool:
    """校验并归一开关 ``task_key_batch_segment``（bool / 0 / 1）；非法 ⇒ :class:`TaskKeyError`。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raw = str(value if value is not None else "").strip().lower()
    if raw in ("1", "true", "on", "yes"):
        return True
    if raw in ("0", "false", "off", "no"):
        return False
    raise TaskKeyError(f"task_key_batch_segment 只能是 true / false: {value!r}")


def task_key_batch_segment_of(row: sqlite3.Row) -> bool:
    """读侧兜底：缺列 / 非法存量值 ⇒ ``True``（默认带批次段 = 旧格式 ``T-00-001``）。"""
    keys = row.keys() if hasattr(row, "keys") else ()
    if "task_key_batch_segment" not in keys:
        return DEFAULT_TASK_KEY_BATCH_SEGMENT
    try:
        number = int(row["task_key_batch_segment"])
    except (TypeError, ValueError):
        return DEFAULT_TASK_KEY_BATCH_SEGMENT
    if number not in (0, 1):
        return DEFAULT_TASK_KEY_BATCH_SEGMENT
    return bool(number)


def validate_task_key_format_combo(batch_segment: bool, padding: int) -> None:
    """组合校验：``batch_segment=True`` 时 ``padding`` 必须是 1–6；关闭时 0–6。

    切回开启而当前 ``padding=0`` ⇒ 明确提示先改回 1–6（同一请求同时改也接受）。
    """
    try:
        number = int(padding)
    except (TypeError, ValueError) as exc:
        raise TaskKeyError(f"task_key_padding 必须是整数: {padding!r}") from exc
    if batch_segment and number == 0:
        raise TaskKeyError(
            "task_key_batch_segment=true 时 task_key_padding 必须在 1..6 之间（当前 0）："
            "请先把 task_key_padding 改回 1..6（可在同一请求一并设置）再开启批次段"
        )
    normalize_task_key_padding(number, batch_segment=batch_segment)


def normalize_task_required(value: object) -> bool:
    """校验并归一开关 ``task_required``（bool / 0 / 1）；非法 ⇒ :class:`TaskKeyError`。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raw = str(value if value is not None else "").strip().lower()
    if raw in ("1", "true", "on", "yes"):
        return True
    if raw in ("0", "false", "off", "no"):
        return False
    raise TaskKeyError(f"task_required 只能是 true / false: {value!r}")


def task_required_of(row: sqlite3.Row) -> bool:
    """读侧兜底：缺列 / 非法存量值 ⇒ ``True``（默认 ON）。"""
    keys = row.keys() if hasattr(row, "keys") else ()
    if "task_required" not in keys:
        return True
    try:
        return bool(int(row["task_required"]))
    except (TypeError, ValueError):
        return True


def format_task_key(
    number: int,
    *,
    prefix: str = DEFAULT_TASK_KEY_PREFIX,
    padding: int = DEFAULT_TASK_KEY_PADDING,
    batch_segment: bool = DEFAULT_TASK_KEY_BATCH_SEGMENT,
) -> str:
    """序号 → 可读编号。

    ``batch_segment=True``（默认，旧格式）：999 进位、批号两位 ——
    ``1`` → ``T-00-001``；``999`` → ``T-00-999``；``1000`` → ``T-01-001``。

    ``batch_segment=False``（057 · #359）：无批次段、不进位 ——
    ``1`` → ``OR-001``（padding=3）/ ``OR-1``（padding=0）；``483`` → ``OR-483``；
    ``1000`` → ``OR-1000``。非法组合（开启时 padding=0、越界 padding）⇒ TaskKeyError。
    """
    segment = bool(batch_segment)
    n = int(number)
    if n < 1:
        raise TaskKeyError(f"task_key 序号必须 >= 1: {number!r}")
    width = normalize_task_key_padding(padding, batch_segment=segment)
    if not segment:
        seq_text = str(n) if width == 0 else f"{n:0{width}d}"
        return f"{prefix}-{seq_text}"
    batch = (n - 1) // TASK_KEY_BATCH
    seq = (n - 1) % TASK_KEY_BATCH + 1
    return f"{prefix}-{batch:02d}-{seq:0{width}d}"


def project_task_settings(conn: sqlite3.Connection, project_id: str) -> dict[str, object]:
    """读项目级 Task 编号设置（缺列 / 非法存量值走读侧兜底，不抛）。"""
    try:
        row = conn.execute(
            "SELECT * FROM projects WHERE id = ?", (str(project_id),)
        ).fetchone()
    except sqlite3.Error:
        row = None
    if row is None:
        return {
            "mode": DEFAULT_TASK_KEY_MODE,
            "prefix": DEFAULT_TASK_KEY_PREFIX,
            "padding": DEFAULT_TASK_KEY_PADDING,
            "batch_segment": DEFAULT_TASK_KEY_BATCH_SEGMENT,
        }
    batch_segment = task_key_batch_segment_of(row)
    return {
        "mode": task_key_mode_of(row),
        "prefix": task_key_prefix_of(row),
        "padding": task_key_padding_of(row, batch_segment=batch_segment),
        "batch_segment": batch_segment,
    }


def next_task_number(conn: sqlite3.Connection, project_id: str) -> int:
    """项目内下一个 Task 序号（事务内原子递增；失败随事务回滚不占号）。

    ``project_task_seq.next_value`` = **下一条将发出的号**：第一次取号建行
    （默认 1）并返回 1；之后每次 ``+1`` 返回新值。seed 成 ``93`` 时下一条就是 93。
    """
    row = conn.execute(
        "INSERT INTO project_task_seq (project_id, next_value) VALUES (?, ?) "
        "ON CONFLICT(project_id) DO UPDATE SET next_value = next_value + 1 "
        "RETURNING next_value",
        (str(project_id), _FIRST_NUMBER + 1),
    ).fetchone()
    return int(row[0]) - 1


def allocate_task_key(conn: sqlite3.Connection, project_id: str) -> str:
    """为**即将 INSERT 的** Task 分配编号。

    ``task_key_mode='off'`` ⇒ 返回空串且**不建 sequence 行**（仍可建 Task）。
    必须在调用方事务内调用 —— 取号与 INSERT 同事务，失败不占号。
    """
    settings = project_task_settings(conn, project_id)
    if settings["mode"] == TASK_KEY_MODE_OFF:
        return ""
    number = next_task_number(conn, project_id)
    return format_task_key(
        number,
        prefix=str(settings["prefix"]),
        padding=int(settings["padding"]),
        batch_segment=bool(settings["batch_segment"]),
    )


def task_key_of(row: sqlite3.Row) -> str:
    """从行里读 ``task_key``（缺列 / NULL ⇒ 空串，不猜不补）。"""
    keys = row.keys() if hasattr(row, "keys") else ()
    if "task_key" not in keys:
        return ""
    return str(row["task_key"] or "")


def seed_next_value(conn: sqlite3.Connection, project_id: str, next_value: int) -> int:
    """一次性 seed/backfill：显式设置项目序列的下一个将发出的号。

    存量手工编号项目（例如已有 92 条 ``T-00-001..092``）传 ``next_value=93``；
    现有行的 ``task_key`` 保持 NULL（不追溯回填）。返回落库后的 ``next_value``。
    """
    number = int(next_value)
    if number < 1:
        raise TaskKeyError(f"next_value 必须 >= 1: {next_value!r}")
    conn.execute(
        "INSERT INTO project_task_seq (project_id, next_value) VALUES (?, ?) "
        "ON CONFLICT(project_id) DO UPDATE SET next_value = excluded.next_value",
        (str(project_id), number),
    )
    return number


def seed_project_next_value(project_id: str, next_value: int) -> dict[str, object]:
    """CLI 用的一次性 seed：给项目序列设 ``next_value``，并回报现场计数。

    现有行的 ``task_key`` 保持 NULL（**不追溯回填**）。返回
    ``{"project_id", "next_value", "next_task_key", "existing_keys", "total_tasks"}``。
    """
    from . import db as flow_db

    pid = str(project_id or "").strip()
    if not pid:
        raise TaskKeyError("project_id 必填")
    number = int(next_value)
    if number < 1:
        raise TaskKeyError(f"next_value 必须 >= 1: {next_value!r}")
    flow_db.ensure_schema()
    conn = flow_db._connect()
    try:
        flow_db.ensure_task_key_columns(conn)
        seed_next_value(conn, pid, number)
        conn.commit()
        settings = project_task_settings(conn, pid)
        stored = conn.execute(
            "SELECT next_value FROM project_task_seq WHERE project_id = ?", (pid,)
        ).fetchone()
        row = conn.execute(
            "SELECT * FROM projects WHERE id = ?", (pid,)
        ).fetchone()
        existing = conn.execute(
            "SELECT COUNT(*) FROM flow_tasks WHERE project_id = ? AND task_key IS NOT NULL",
            (pid,),
        ).fetchone()[0]
        total = conn.execute(
            "SELECT COUNT(*) FROM flow_tasks t JOIN issues i ON i.id = t.issue_id"
            " WHERE i.project_id = ?",
            (pid,),
        ).fetchone()[0]
    finally:
        conn.close()
    return {
        "project_id": pid,
        "next_value": int(stored[0]) if stored is not None else number,
        "next_task_key": format_task_key(
            number,
            prefix=str(settings["prefix"]),
            padding=int(settings["padding"]),
            batch_segment=bool(settings["batch_segment"]),
        ),
        "mode": str(settings["mode"]),
        "existing_keys": int(existing or 0),
        "total_tasks": int(total or 0),
        "stage": "ok" if row is not None else "project_missing",
    }
