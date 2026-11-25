"""对外 API · 数据访问层（**只读**连接 + 时间列换算 + 就绪探针）。

为什么单独一层：接口目录里**不允许出现写 SQL**（``grep -E "INSERT|UPDATE|DELETE"``
必须零命中，设计 §3.2）。把「怎么连库」和「连上之后查什么」分开，写的那一半
根本进不来 —— 连接本身就以 ``mode=ro`` 打开并置 ``PRAGMA query_only=1``。

三条纪律：

1. **绝不建库**：路径不存在 ⇒ 返回 ``None``，由调用方给 503/500，不在磁盘上留空库。
2. **每请求一条连接**：``sqlite3`` 连接不跨线程共享（``ThreadingHTTPServer`` 每请求
   一个线程）；读只有短事务，开销可忽略。
3. **WAL 只读的现实边界**（实测，非推测）：``mode=ro`` 能读 WAL 库的前提是
   ``-shm`` 已存在（写过一次就会留下）。若库里从未写过、``-shm`` 无法创建，
   只读打开会 ``attempt to write a readonly database`` —— 这时才回退
   ``mode=rw`` + ``PRAGMA query_only=1``，并在 ``/ready`` 里如实标出
   ``readonly: false``。**不静默降级**。
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from shepherd.flow import _sqlite_guard as guard

#: 就绪探针要求存在的表（API 读面 + 鉴权面）。缺任一张 ⇒ 迁移没跑完。
REQUIRED_TABLES: tuple[str, ...] = (
    "projects",
    "project_members",
    "flow_stories",
    "flow_phases",
    "flow_tasks",
    "story_project_bindings",
    "domain_events",
)

#: 就绪探针要求存在的列（023 加的扩展列 —— 少了它们读出来就是错的值）。
REQUIRED_COLUMNS: tuple[tuple[str, str], ...] = (
    ("flow_stories", "revision"),
    ("flow_stories", "project_id"),
    ("flow_tasks", "revision"),
    ("flow_tasks", "metadata"),
    ("flow_tasks", "verified_delivery_id"),
)

#: 迁移账本表名（``shepherd/migration_runner.py`` 的单一真源）。
LEDGER_TABLE = "schema_version"

#: 本包发布时携带的最大迁移号（读目录不用写死：由 :func:`shipped_migration_versions` 算）。
_MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"


def _parse_local_ts(text: str) -> int:
    """库里的本地时间字符串 ⇒ UTC epoch 毫秒；坏值 ⇒ ``0``（不抛）。

    现有列（``flow_stories.created_at`` 等）写的是 ``datetime('now','localtime')``
    的文本形态。契约要求 ``*_at_ms``，换算只能在**读**这一侧做（不改存量写入）。
    """
    raw = str(text or "").strip()
    if not raw:
        return 0
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return int(datetime.strptime(raw, fmt).timestamp() * 1000)
        except ValueError:
            continue
    return 0


def local_ms(value: str | None) -> int:
    """SQLite 自定义函数 ``local_ms(x)`` 的实现（可在 SQL 里直接换算时间列）。"""
    return _parse_local_ts(value or "")


def _prepare(conn: sqlite3.Connection) -> sqlite3.Connection:
    conn.row_factory = sqlite3.Row
    conn.create_function("local_ms", 1, local_ms, deterministic=True)
    try:
        conn.execute("PRAGMA query_only=1")
    except sqlite3.Error:  # pragma: no cover - 只读连接上 PRAGMA 也可能被拒
        pass
    return conn


def connect_readonly(path: str | None) -> tuple[sqlite3.Connection | None, bool]:
    """打开**已存在**的库，返回 ``(连接, 是否严格只读)``；打不开 ⇒ ``(None, False)``。

    ``严格只读`` = 以 ``mode=ro`` 打开（进程在文件系统层就无法写）；回退路径
    ``mode=rw`` + ``query_only`` 只保证 SQL 层不写，故不算严格。
    """
    resolved = str(path or "").strip()
    if not resolved or not Path(resolved).exists():
        return None, False
    try:
        conn = sqlite3.connect(f"file:{resolved}?mode=ro", uri=True, timeout=5.0)
        return _prepare(conn), True
    except sqlite3.Error:
        pass
    try:
        conn = sqlite3.connect(f"file:{resolved}?mode=rw", uri=True, timeout=5.0)
        return _prepare(conn), False
    except sqlite3.Error:
        return None, False


def close_quietly(conn: sqlite3.Connection | None) -> None:
    guard.close_quietly(conn)


def missing_surface(conn: sqlite3.Connection | None) -> list[str]:
    """缺什么（表/列），空列表 = 读面齐全。用于 ``/ready`` 与启动自检。"""
    if conn is None:
        return ["database"]
    missing = [f"table:{name}" for name in REQUIRED_TABLES if not guard.has_table(conn, name)]
    for table, column in REQUIRED_COLUMNS:
        if table in {m.split(":", 1)[1] for m in missing if m.startswith("table:")}:
            continue
        if column not in guard.table_columns(conn, table):
            missing.append(f"column:{table}.{column}")
    return missing


def shipped_migration_versions(directory: str | Path | None = None) -> list[int]:
    """本包携带的迁移版本号（升序）。目录不可读 ⇒ ``[]``。"""
    target = Path(directory) if directory else _MIGRATIONS_DIR
    versions: list[int] = []
    try:
        for name in sorted(os.listdir(target)):
            if not name.endswith(".sql"):
                continue
            head = name.split("_", 1)[0]
            if head.isdigit():
                versions.append(int(head))
    except OSError:
        return []
    return sorted(versions)


def applied_versions(conn: sqlite3.Connection | None) -> set[int] | None:
    """已应用的迁移版本；**账本表不存在 ⇒ ``None``**（区别于「账本存在但没有行」）。"""
    if conn is None:
        return None
    columns = guard.table_columns(conn, LEDGER_TABLE)
    if "version" not in columns:
        return None
    try:
        rows = conn.execute(f"SELECT version FROM {LEDGER_TABLE}").fetchall()
    except sqlite3.Error:
        return None
    applied: set[int] = set()
    for row in rows:
        try:
            applied.add(int(row[0]))
        except (TypeError, ValueError):
            continue
    return applied


def readiness(
    conn: sqlite3.Connection | None,
    *,
    strict_readonly: bool,
    directory: str | Path | None = None,
) -> dict[str, Any]:
    """就绪判据：**读面齐全 + 迁移已应用**（两件事都如实回报，不做「大概齐」）。

    账本表不存在时按**读面**判定（仓储内 ``ensure_schema()`` 路径从不写账本，
    拿账本缺失当不健康会给出假阴性），但响应里 ``basis`` 必须写明是 ``surface``。
    """
    report: dict[str, Any] = {
        "database": bool(conn is not None),
        "readonly": bool(strict_readonly),
        "basis": "ledger",
        "missing": [],
        "missing_migrations": [],
    }
    missing = missing_surface(conn)
    report["missing"] = missing
    if conn is None:
        return report

    shipped = shipped_migration_versions(directory)
    applied = applied_versions(conn)
    if applied is None:
        report["basis"] = "surface"
        report["ready"] = not missing
        return report

    report["applied_migrations"] = sorted(applied)
    # 只对账本里已出现过的「上一个」版本起算：全新库只跑到 022 也算没过读面检查。
    required = [v for v in shipped if v >= 23]
    report["missing_migrations"] = [v for v in required if v not in applied]
    report["ready"] = not missing and not report["missing_migrations"]
    return report


__all__ = [
    "LEDGER_TABLE",
    "REQUIRED_COLUMNS",
    "REQUIRED_TABLES",
    "applied_versions",
    "close_quietly",
    "connect_readonly",
    "local_ms",
    "missing_surface",
    "readiness",
    "shipped_migration_versions",
]
