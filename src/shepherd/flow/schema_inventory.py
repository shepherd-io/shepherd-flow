"""跨载体 schema 清单 · Carrier schema inventory（doctor **F3b** 的唯一真源）。

为什么需要它
    ``flow.db`` 的表由 ``flow/db.py::ensure_schema()`` 自愈，doctor 的 F3 只盘
    这一本库。于是**跨载体**的漂移一路绿灯：迁移清单过去按 ``flow.db`` 编，
    ``audit.db.project_scope_events`` / ``runtime.db.cron_story_bindings`` /
    ``runtime.db.story_session_bindings`` 的列漏改，F3 看不出来 —— 直到写侧
    （审计/定时/会话绑定）一跑就 ``no such column``。

判据（本模块只读，绝不建库/写盘）
    · 扫 ``<data_dir>/*.db``，排除 ``*pre_restart*`` / ``*backup*`` / ``*.bak*``
      与 WAL 副文件（``*-wal`` / ``*-shm``）；
    · **任何**表仍有 ``story_id`` 列 ⇒ FAIL（``issue_id`` 已是唯一真名）；
    · 唯一已知例外 ``runtime.db.story_approvals``（0 行死表，审批已走 ``flow.db``
      的 ``issue_approvals`` / ``approval_requests``）⇒ 只 WARN，提示可评估删除；
    · 跨载体关键列缺失 ⇒ FAIL，报 ``<db>.<table>.<column>``；
    · 库/表不存在 ⇒ 「取不到」WARN（新鲜实例还没有库，不是「缺列」）。

单一真源
    ``flow.db`` 的必需表/列清单**不在这里重写**：直接引用
    ``shepherd.flow.db`` 的 :data:`RUNTIME_REQUIRED_TABLES` /
    :data:`RUNTIME_REQUIRED_COLUMNS`（F3 与 ``--check`` 用的同一份）。
"""

from __future__ import annotations

import glob
import os
import sqlite3
from typing import Any

from shepherd.flow.db import RUNTIME_REQUIRED_COLUMNS, RUNTIME_REQUIRED_TABLES
from shepherd.paths import get_data_dir

#: 迁移后**应当消失**的旧列名（story 时代）。拆开拼，避免批量改名脚本误伤本文件。
LEGACY_STORY_COLUMN = "story_" + "id"

#: flow.db 的库文件名（它的必需表/列清单唯一真源在 ``flow/db.py``）。
FLOW_DB_NAME = "flow.db"

#: 跨载体库的**关键列**清单 ``(库文件名, 表, 列)`` —— 缺 ⇒ FAIL。
#: 只收「写侧一跑就炸」的列：审计归属、定时绑定、会话绑定。
CARRIER_SCHEMA_REQUIREMENTS: tuple[tuple[str, str, str], ...] = (
    ("audit.db", "project_scope_events", "issue_id"),
    ("runtime.db", "cron_story_bindings", "issue_id"),
    ("runtime.db", "story_session_bindings", "issue_id"),
)

#: 各载体库的**必需列**（flow.db 的清单从 ``flow/db.py`` 派生，不另写一份）。
CARRIER_REQUIRED_COLUMNS: tuple[tuple[str, str, str], ...] = CARRIER_SCHEMA_REQUIREMENTS + tuple(
    ("flow.db", table, column) for table, column in RUNTIME_REQUIRED_COLUMNS
)

#: 各载体库的**必需表**（同上，flow.db 唯一真源在 ``flow/db.py``）。
CARRIER_REQUIRED_TABLES: dict[str, tuple[str, ...]] = {
    "flow.db": RUNTIME_REQUIRED_TABLES,
}

#: 已知例外：仍带 ``story_id`` 但**只 WARN**的 ``(库文件名, 表)`` → 说明。
CARRIER_LEGACY_ALLOWLIST: dict[tuple[str, str], str] = {
    ("runtime.db", "story_approvals"): (
        "死表 —— 审批已走 flow.db 的 issue_approvals / approval_requests，可评估删除"
    ),
}

#: 扫描时要跳过的文件名片段（备份 / 预重启副本 / WAL 副文件）。
SKIP_NAME_PATTERNS: tuple[str, ...] = ("pre_restart", "backup", ".bak")


def _is_skipped(name: str) -> bool:
    lowered = name.lower()
    if lowered.endswith(("-wal", "-shm")):
        return True
    return any(pat in lowered for pat in SKIP_NAME_PATTERNS)


def _connect(path: str) -> sqlite3.Connection:
    """**只读**连接：无 ``-wal`` ⇒ ``immutable=1``（零足迹）；有 ⇒ ``mode=ro``。"""
    uri = f"file:{path}?mode=ro"
    if not os.path.exists(f"{path}-wal"):
        uri += "&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    conn.execute("PRAGMA busy_timeout=2000")
    return conn


def _tables(conn: sqlite3.Connection) -> list[str]:
    return [
        str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    ]


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")')]


def _row_count(conn: sqlite3.Connection, table: str) -> int | None:
    try:
        return int(conn.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0])
    except sqlite3.Error:
        return None


def audit_carrier_schema(data_dir: str | None = None) -> dict[str, Any]:
    """只读盘点 ``<data_dir>/*.db``：残留旧列 + 关键列缺失。

    Args:
        data_dir: 数据目录；缺省与 doctor 同口径（``$SHEPHERD_HOME/data``）。

    Returns:
        ``{"data_dir", "scanned", "legacy", "exceptions", "missing_columns",
        "missing_tables", "unreachable", "errors"}`` —— 清单项都是字符串路径
        （``db`` / ``db.table`` / ``db.table.column``），便于 doctor 直接打印。
    """
    directory = str(data_dir or get_data_dir())
    report: dict[str, Any] = {
        "data_dir": directory,
        "scanned": [],
        "legacy": [],  # [{"db","table","rows"}]
        "exceptions": [],  # [{"db","table","rows","note"}]
        "missing_columns": [],  # ["db.table.column"]
        "missing_tables": [],  # ["db.table"]
        "unreachable": [],  # ["db"] / ["db.table"]
        "errors": [],  # ["db: message"]
    }
    paths = [
        p
        for p in sorted(glob.glob(os.path.join(directory, "*.db")))
        if os.path.isfile(p) and not _is_skipped(os.path.basename(p))
    ]
    if not paths:
        return report

    present: dict[str, dict[str, list[str]]] = {}
    for path in paths:
        name = os.path.basename(path)
        report["scanned"].append(name)
        try:
            conn = _connect(path)
        except sqlite3.Error as exc:
            report["errors"].append(f"{name}: {exc}")
            report["unreachable"].append(name)
            continue
        try:
            schema: dict[str, list[str]] = {}
            for table in _tables(conn):
                columns = _columns(conn, table)
                schema[table] = columns
                if LEGACY_STORY_COLUMN in columns:
                    rows = _row_count(conn, table)
                    note = CARRIER_LEGACY_ALLOWLIST.get((name, table))
                    if note is None:
                        report["legacy"].append({"db": name, "table": table, "rows": rows})
                    else:
                        report["exceptions"].append(
                            {"db": name, "table": table, "rows": rows, "note": note}
                        )
            present[name] = schema
        except sqlite3.Error as exc:
            report["errors"].append(f"{name}: {exc}")
            report["unreachable"].append(name)
        finally:
            conn.close()

    for db_name in sorted(
        set(CARRIER_REQUIRED_TABLES) | {d for d, _, _ in CARRIER_REQUIRED_COLUMNS}
    ):
        if db_name not in present:
            report["unreachable"].append(db_name)
            continue
        schema = present[db_name]
        for table in CARRIER_REQUIRED_TABLES.get(db_name, ()):
            if table not in schema:
                report["missing_tables"].append(f"{db_name}.{table}")
        for db, table, column in CARRIER_REQUIRED_COLUMNS:
            if db != db_name:
                continue
            if table not in schema:
                continue  # 表缺失已在 missing_tables / unreachable 里报过，不重复
            if column not in schema[table]:
                report["missing_columns"].append(f"{db}.{table}.{column}")
    return report


def carrier_schema_state(report: dict[str, Any]) -> str:
    """把盘点结果压成 doctor 的三种状态：``ok`` / ``warn`` / ``fail``。

    一个库都没扫到 ⇒ ``warn``（「取不到」不是「齐全」—— 没看见的东西不能判绿）。
    """
    if report.get("legacy") or report.get("missing_columns"):
        return "fail"
    if not report.get("scanned"):
        return "warn"
    if (
        report.get("exceptions")
        or report.get("missing_tables")
        or report.get("unreachable")
        or report.get("errors")
    ):
        return "warn"
    return "ok"


def carrier_schema_summary(report: dict[str, Any]) -> str:
    """一行人类可读结论（doctor 的第二行）。

    只在 ``fail`` 时列全部硬伤；``warn`` 时列「取不到 / 已知例外」；``ok`` 时报扫描面。
    ``flow.db`` 的必需表/列缺口**只报条数、明细交给 F3** —— 同一份清单两处展开
    只会把一行输出刷成两屏，读的人反而分不清哪条是本项的新信号。
    """
    parts: list[str] = []
    legacy = [
        f"{item['db']}.{item['table']}.{LEGACY_STORY_COLUMN}" for item in report.get("legacy") or []
    ]
    if legacy:
        parts.append("残留旧列 " + ", ".join(legacy))

    def _split_flow(items: list[str]) -> tuple[list[str], int]:
        flow = [i for i in items if i.startswith(FLOW_DB_NAME + ".")]
        return [i for i in items if not i.startswith(FLOW_DB_NAME + ".")], len(flow)

    others, flow_cols = _split_flow(list(report.get("missing_columns") or []))
    if others:
        parts.append("缺关键列 " + ", ".join(others))
    if flow_cols:
        parts.append(f"{FLOW_DB_NAME} 缺本版本必需列 {flow_cols} 项（明细见 F3）")
    others_t, flow_tables = _split_flow(list(report.get("missing_tables") or []))
    if others_t:
        parts.append("缺必需表 " + ", ".join(others_t))
    if flow_tables:
        parts.append(f"{FLOW_DB_NAME} 缺本版本必需表 {flow_tables} 项（明细见 F3）")
    unreachable = list(report.get("unreachable") or [])
    if unreachable:
        parts.append("取不到（库/表不存在）: " + ", ".join(unreachable))
    errors = list(report.get("errors") or [])
    if errors:
        parts.append("读不出: " + "; ".join(errors))
    for item in report.get("exceptions") or []:
        rows = item.get("rows")
        rows_text = "行数未知" if rows is None else f"{rows} 行"
        parts.append(
            f"已知例外 {item['db']}.{item['table']}.{LEGACY_STORY_COLUMN}"
            f"（{rows_text}；{item['note']}）"
        )

    if parts:
        return "；".join(parts)
    scanned = list(report.get("scanned") or [])
    if not scanned:
        return f"{report.get('data_dir')} 下没有 *.db（取不到）"
    return f"{len(scanned)} 个库（{', '.join(scanned)}）无残留旧列，跨载体关键列齐全"
