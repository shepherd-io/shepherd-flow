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
- 号一经写入不可改（触发器 ``trg_task_key_immutable`` 兜底）；唯一的例外是**受审计的改号通道**
  （065 · #326）：``POST /v1/tasks/{taskId}/task-key`` → ``flow.commands.rekey_task``，
  在同一个事务里写守卫行 ``task_key_rekey_guard`` → UPDATE → 消费守卫行 → 记
  ``task.task_key_changed`` 事件。直接改表照旧 abort；清空为 NULL 一律拒绝。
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


#: 受审计改号时 ``task_key`` 文本的长度上限（``POST /v1/tasks/{taskId}/task-key``）。
TASK_KEY_VALUE_MAX_LEN = 64


def _task_key_pattern(prefix: str, padding: int, batch_segment: bool) -> re.Pattern[str]:
    """项目编号的形状正则（与 :func:`format_task_key` 同一套格式）。"""
    head = re.escape(prefix)
    if batch_segment:
        return re.compile(rf"^{head}-(\d{{2}})-(\d{{{padding}}})$")
    if padding == 0:
        return re.compile(rf"^{head}-(\d+)$")
    return re.compile(rf"^{head}-(\d{{{padding},}})$")


def validate_task_key_value(value: object, settings: dict[str, object]) -> str:
    """校验「要改成的新 task_key」是否符合项目编号格式；返回规范化后的 key。

    口径与 :func:`format_task_key` **同源**：先按项目设置（prefix / padding /
    batch_segment）做形状匹配，再按序号 round-trip 回 ``format_task_key`` 逐字比对 ——
    ``T-00-000``（序号 0）、``T-00-1000``（padding=3 容不下 4 位）、补零不规范
    （``T-00-1``）都会在 round-trip 处被拒。空串 / ``None`` 一律拒（本版不支持清空为
    NULL）。非法 ⇒ :class:`TaskKeyError`。
    """
    raw = str(value) if value is not None else ""
    if not raw:
        raise TaskKeyError("task_key 必填且不能为空（本版不支持清空为 NULL）")
    if len(raw) > TASK_KEY_VALUE_MAX_LEN:
        raise TaskKeyError(f"task_key 超过 {TASK_KEY_VALUE_MAX_LEN} 字符: {value!r}")
    prefix = str(settings.get("prefix", DEFAULT_TASK_KEY_PREFIX))
    try:
        padding = int(str(settings.get("padding", DEFAULT_TASK_KEY_PADDING)))
    except (TypeError, ValueError):
        padding = DEFAULT_TASK_KEY_PADDING
    batch_segment = bool(
        settings.get("batch_segment", DEFAULT_TASK_KEY_BATCH_SEGMENT)
    )
    match = _task_key_pattern(prefix, padding, batch_segment).match(raw)
    if match is None:
        raise TaskKeyError(
            f"task_key 不符合项目编号格式（prefix={prefix} / padding={padding} / "
            f"batch_segment={'on' if batch_segment else 'off'}）: {value!r}"
        )
    number = (
        int(match.group(1)) * TASK_KEY_BATCH + int(match.group(2))
        if batch_segment
        else int(match.group(1))
    )
    canonical = format_task_key(
        number, prefix=prefix, padding=padding, batch_segment=batch_segment
    )
    if canonical != raw:
        raise TaskKeyError(f"task_key 不是规范格式（应为 {canonical!r}）: {value!r}")
    return raw


def find_task_key_conflicts(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    task_key: str,
    exclude_task_id: str = "",
) -> list[dict[str, str]]:
    """同一命名空间里已占用该 key 的**其它** Task（项目内 + 遗留 ``project_id=''`` 命名空间）。

    唯一索引 ``idx_ft_task_key(project_id, task_key)`` 只约束同项目；052 没回填的遗留行
    ``project_id=''`` 与项目行互不冲突（索引含 project_id）⇒ 这里把遗留行按**全局命名空间**
    一起算（同一串在 ``_read_task`` 会解析不唯一）。返回 ``[{"task_id", "project_id"}]``。
    """
    rows = conn.execute(
        "SELECT id, project_id FROM flow_tasks"
        " WHERE task_key = ? AND id != ? AND (project_id = ? OR project_id = '')"
        " ORDER BY id",
        (str(task_key), str(exclude_task_id), str(project_id)),
    ).fetchall()
    return [{"task_id": str(row[0]), "project_id": str(row[1] or "")} for row in rows]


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


def current_next_value(conn: sqlite3.Connection, project_id: str) -> int:
    """项目序列当前「下一条将发出的号」。

    无序列行 / 脏值 ⇒ ``_FIRST_NUMBER``（1）：与 :func:`allocate_task_key` 首次发号
    的默认一致（第一次取号建行并发出 1）。只读，不建行。
    """
    try:
        row = conn.execute(
            "SELECT next_value FROM project_task_seq WHERE project_id = ?",
            (str(project_id),),
        ).fetchone()
    except sqlite3.Error:
        return _FIRST_NUMBER
    if row is None:
        return _FIRST_NUMBER
    try:
        number = int(row[0])
    except (TypeError, ValueError):
        return _FIRST_NUMBER
    return max(number, _FIRST_NUMBER)


def raise_next_value_to(conn: sqlite3.Connection, project_id: str, next_value: int) -> int:
    """把 ``project_task_seq.next_value`` 抬到**至少** ``next_value``（绝不回退）。

    批量回填用（0.6.1 · #312）：回填 ``from..from+n-1`` 之后把游标抬到 ``from+n``，
    后续 ``append_task`` 的 ``allocate_task_key`` 就不会再发出已回填的号；已有游标
    更高时原样保留（只抬不降）。返回落库后的 ``next_value``。
    """
    number = int(next_value)
    if number < _FIRST_NUMBER:
        raise TaskKeyError(f"next_value 必须 >= {_FIRST_NUMBER}: {next_value!r}")
    conn.execute(
        "INSERT INTO project_task_seq (project_id, next_value) VALUES (?, ?) "
        "ON CONFLICT(project_id) DO UPDATE SET next_value = "
        "CASE WHEN COALESCE(project_task_seq.next_value, 0) < excluded.next_value "
        "THEN excluded.next_value ELSE project_task_seq.next_value END",
        (str(project_id), number),
    )
    return current_next_value(conn, project_id)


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
