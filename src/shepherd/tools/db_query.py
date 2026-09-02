"""db_query — 只读数据库查询工具 · Read-only database query tool.

设计文档 · Design: 工具纪律 (Tool Discipline) (§2.2)

替代终端裸 sqlite3 的只读查询工具：
  - 库名白名单（flow/memory/runtime/audit/registry → ~/.shepherd/data/<db>.db）
  - SQL 只读强制：必须以 SELECT/WITH 开头，UPDATE/DELETE/INSERT/DROP/ALTER 等拒绝
  - 安全：拒绝多语句（分号检查）、超时 5s、行数上限 100、列宽/总输出截断
  - 审计：每次查询写 audit.db 的 tool_audit（db/sql/行数/耗时）
  - 输出：表格格式（对齐 sqlite3 -header -column）

白名单库路径可用 SHEPHERD_DATA_DIR 环境变量覆盖（测试隔离用）。
审计库路径用 SHEPHERD_AUDIT_DB_PATH（与 self_guard 一致）。
"""

from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional

# ── 常量 · Constants ────────────────────────────────────────────────
DB_WHITELIST = {"flow", "memory", "runtime", "audit", "registry"}
_MAX_ROWS = 100
_TIMEOUT_SECONDS = 5.0
_MAX_COL_WIDTH = 80
_MAX_OUTPUT_CHARS = 8000

# 写操作关键字 · Write-operation keywords（任何位置出现即拒绝）
_WRITE_KEYWORDS = (
    "UPDATE", "DELETE", "INSERT", "DROP", "ALTER", "PRAGMA",
    "ATTACH", "DETACH", "VACUUM", "REINDEX", "CREATE", "REPLACE",
    "TRUNCATE", "GRANT", "REVOKE", "BEGIN", "COMMIT", "ROLLBACK",
)

# 常驻线程池（超时不泄漏线程）· Resident pool (timeout doesn't leak threads)
_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="db_query")


def _data_dir() -> Path:
    """数据目录 · Data directory (SHEPHERD_DATA_DIR or ~/.shepherd/data)."""
    return Path(
        os.environ.get("SHEPHERD_DATA_DIR", "~/.shepherd/data")
    ).expanduser()


def _db_path(db: str) -> Path:
    return _data_dir() / f"{db}.db"


def _strip_string_literals(sql: str) -> str:
    """剥掉 SQL 字符串字面量，避免分号/关键字误判 · Strip string literals."""
    return re.sub(r"'([^']|'')*'|\"([^\"]|\"\")*\"", "", sql)


def validate_sql(sql: str) -> Optional[str]:
    """校验 SQL 只读合法性 · Validate SQL is a single read-only statement.

    Returns: 错误消息，合法返回 None.
    """
    if not sql or not sql.strip():
        return "❌ SQL 为空 · Empty SQL"
    stripped = sql.strip()

    # 多语句拒绝 · Reject multiple statements (semicolon outside strings)
    without_strings = _strip_string_literals(stripped)
    if ";" in without_strings:
        return "❌ 仅支持单条语句 · Multiple statements not allowed"

    # 写关键字 → 拒绝 · Any write keyword anywhere → reject (checked first so
    # UPDATE/DELETE/INSERT/PRAGMA return the write-op message, not generic)
    upper = without_strings.upper()
    for kw in _WRITE_KEYWORDS:
        if re.search(rf"\b{kw}\b", upper):
            return "❌ 写操作请走对应业务工具 · Write operations must use business tools"

    # 首词必须是 SELECT/WITH · First keyword must be SELECT or WITH
    first_word = re.match(r"[A-Za-z]+", stripped.lstrip())
    if not first_word or first_word.group(0).upper() not in ("SELECT", "WITH"):
        return "❌ 仅支持只读查询（SELECT/WITH）· Read-only SELECT/WITH only"

    return None


# ── 执行 · Execution ────────────────────────────────────────────────


def _run_query_sync(db_file: Path, sql: str) -> tuple[list[str], list[tuple], bool]:
    """同步执行查询（在线程池中运行）· Run query synchronously (in pool)."""
    conn = sqlite3.connect(str(db_file), timeout=2)
    try:
        conn.row_factory = sqlite3.Row
        cur = conn.execute(sql)
        columns = [d[0] for d in cur.description] if cur.description else []
        fetched = cur.fetchmany(_MAX_ROWS + 1)
        truncated = len(fetched) > _MAX_ROWS
        rows = [tuple(r) for r in fetched[:_MAX_ROWS]]
        return columns, rows, truncated
    finally:
        conn.close()


async def _run_query(db_file: Path, sql: str) -> tuple[list[str], list[tuple], bool]:
    """带超时执行查询 · Execute query with timeout."""
    loop = asyncio.get_running_loop()
    future = loop.run_in_executor(_EXECUTOR, _run_query_sync, db_file, sql)
    try:
        return await asyncio.wait_for(future, timeout=_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        raise TimeoutError(f"查询超时（>{int(_TIMEOUT_SECONDS)}s）· Query timed out")


# ── 表格输出 · Table formatting (sqlite3 -header -column style) ────


def _truncate(value: str, width: int) -> str:
    if len(value) <= width:
        return value
    return value[: width - 1] + "…"


def format_table(columns: list[str], rows: list[tuple], truncated: bool) -> str:
    """格式化表格 · Format query result as a table.

    对齐 sqlite3 -header -column：header + 数据左对齐，列间两个空格。
    """
    if not columns:
        return "(无结果 · no result)"

    headers = [_truncate(c, _MAX_COL_WIDTH) for c in columns]
    str_rows = [
        [_truncate(str(v), _MAX_COL_WIDTH) for v in row]
        for row in rows
    ]

    widths: list[int] = []
    for i, h in enumerate(headers):
        col_max = len(h)
        for r in str_rows:
            if i < len(r):
                col_max = max(col_max, len(r[i]))
        widths.append(min(col_max, _MAX_COL_WIDTH))

    lines: list[str] = []
    lines.append("  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)))
    lines.append("  ".join("-" * widths[i] for i in range(len(headers))))
    for r in str_rows:
        cells = []
        for i in range(len(headers)):
            val = r[i] if i < len(r) else ""
            cells.append(val.ljust(widths[i]))
        lines.append("  ".join(cells))

    if truncated:
        lines.append(f"…（结果截断 · truncated at {_MAX_ROWS} rows）")

    out = "\n".join(lines)
    if len(out) > _MAX_OUTPUT_CHARS:
        out = out[:_MAX_OUTPUT_CHARS] + "\n…（输出截断 · output truncated）"
    return out


# ── 审计 · Audit ────────────────────────────────────────────────────


def _audit_query(db: str, sql: str, row_count: int, duration_ms: float) -> None:
    """写 audit.db 的 tool_audit（db/sql/行数/耗时）· Record audit entry.

    审计失败不阻断查询 · Audit failures never block the query.
    """
    try:
        from ..security.audit import create_audit_logger

        logger = create_audit_logger()
        logger.log_tool_call(
            tool_name="db_query",
            params={"db": db, "sql": sql},
            risk_level="read_only",
            approved=True,
            approved_by="auto",
            duration_ms=round(duration_ms, 1),
            result_preview=f"{row_count} rows · {sql[:200]}",
        )
    except Exception:
        pass


# ── handler ─────────────────────────────────────────────────────────


async def db_query(db: str, sql: str) -> str:
    """只读数据库查询 · Read-only database query.

    Args:
        db: 库名（白名单 · whitelist）: flow/memory/runtime/audit/registry.
        sql: 只读 SQL（SELECT/WITH 开头）· Read-only SQL (starts with SELECT/WITH).

    Returns:
        Bilingual table output or error message.
    """
    start = time.time()

    # 1. 库名白名单 · DB whitelist
    if db not in DB_WHITELIST:
        allowed = ", ".join(sorted(DB_WHITELIST))
        return (
            f"❌ 非法数据库名 · Invalid db name: {db}\n"
            f"   白名单 · Whitelist: {allowed}"
        )

    # 2. SQL 只读校验 · Read-only SQL validation
    err = validate_sql(sql)
    if err:
        return err

    # 3. 库文件存在性 · DB file existence
    db_file = _db_path(db)
    if not db_file.exists():
        return f"❌ 数据库不存在 · Database not found: {db_file}"

    # 4. 执行查询（超时 + 行数上限）· Execute (timeout + row cap)
    try:
        columns, rows, truncated = await _run_query(db_file, sql)
    except TimeoutError as exc:
        return f"❌ {exc}"
    except sqlite3.Error as exc:
        return f"❌ SQL 执行失败 · SQL error: {exc}"
    except Exception as exc:
        return f"❌ 查询失败 · Query error: {exc}"

    duration_ms = (time.time() - start) * 1000

    # 5. 表格输出 · Table output
    table = format_table(columns, rows, truncated)

    # 6. 审计 · Audit (non-blocking)
    _audit_query(db, sql, len(rows), duration_ms)

    return table


# ── tool definition ─────────────────────────────────────────────────


db_query_tool: dict[str, Any] = {
    "name": "db_query",
    "description": (
        "Use this instead of sqlite3 in terminal. "
        "只读数据库查询 · Read-only SQLite query against whitelisted framework "
        "databases (flow/memory/runtime/audit/registry). "
        "SQL must start with SELECT/WITH; write operations are rejected. "
        "Returns a table formatted like sqlite3 -header -column. "
        "Every query is audited to audit.db."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "db": {
                "type": "string",
                "enum": sorted(DB_WHITELIST),
                "description": (
                    "库名 · Database name (whitelist): "
                    "flow/memory/runtime/audit/registry."
                ),
            },
            "sql": {
                "type": "string",
                "description": (
                    "只读 SQL 语句（SELECT/WITH 开头，单条）· Read-only SQL "
                    "(starts with SELECT/WITH, single statement)."
                ),
            },
        },
        "required": ["db", "sql"],
    },
    "handler": db_query,
}
