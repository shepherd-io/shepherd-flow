"""db_query — 只读数据库查询工具 · Read-only database query tool.

设计文档 · Design: 工具纪律 (Tool Discipline) (§2.2)

替代终端裸 sqlite3 的只读查询工具：
  - 库名白名单（flow/memory/runtime/audit → ~/.shepherd/data/<db>.db；
    registry → $SHEPHERD_HOME/registry.db，与 registry.py 默认路径一致）
  - SQL 只读强制：必须以 SELECT/WITH 开头，UPDATE/DELETE/INSERT/DROP/ALTER 等拒绝；
    只读 PRAGMA（table_info / index_list / foreign_key_list 等）放行，写/危险 PRAGMA 拒绝
  - 安全：拒绝多语句（分号检查）、超时 5s、行数上限 100、总输出上限 8000 字符；
    单元格默认不截断，可用 max_col_width 按需限制（截断带可见省略标记）
  - 审计：不自写 tool_audit —— 每次查询经框架统一审计（ToolRegistry →
    AuditLogger.log_tool_call 写入 audit.db，含 params/duration/result_preview）。
    Auditing is handled by the framework registry (single unified tool_audit row).
  - 输出：表格格式（对齐 sqlite3 -header -column）

白名单库路径可用 SHEPHERD_DATA_DIR（data 库）与 SHEPHERD_HOME（registry）环境变量覆盖（测试隔离用）；
未设 SHEPHERD_DATA_DIR 时数据目录由 SHEPHERD_HOME 推导（paths.get_data_dir()）。
"""

from __future__ import annotations

from .tool_policy import CLASS_READ, RISK_READ_ONLY, declare

import asyncio
import os
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional

from ..paths import get_data_dir, get_shepherd_home

# ── 常量 · Constants ────────────────────────────────────────────────
DB_WHITELIST = {"flow", "memory", "runtime", "audit", "registry"}
_MAX_ROWS = 100
_TIMEOUT_SECONDS = 5.0
#: 单元格默认不截断（DDL 等长字段可读）；总输出上限依然兜底。
#: None = no per-cell clipping by default (long DDL stays readable);
#: the total output cap still bounds the response.
_MAX_COL_WIDTH: Optional[int] = None
_MAX_OUTPUT_CHARS = 8000

# 只读 PRAGMA 白名单 · Read-only PRAGMA allowlist（schema discovery）
_READ_ONLY_PRAGMAS = frozenset({
    "table_info",
    "table_xinfo",
    "table_list",
    "index_list",
    "index_info",
    "index_xinfo",
    "foreign_key_list",
    "database_list",
    "collation_list",
    "compile_options",
})

# PRAGMA 语句形态：PRAGMA [schema.]name [(arg)] —— 带 `=` 的赋值形态一律不匹配（写）。
_PRAGMA_STMT_RE = re.compile(
    r"^\s*PRAGMA\s+(?:(?P<schema>[A-Za-z_][\w]*)\s*\.\s*)?"
    r"(?P<name>[A-Za-z_][\w]*)\s*"
    r"(?:\(\s*(?P<arg>[^()]*)\s*\))?\s*$",
    re.IGNORECASE,
)

# 写操作关键字 · Write-operation keywords（任何位置出现即拒绝）
_WRITE_KEYWORDS = (
    "UPDATE", "DELETE", "INSERT", "DROP", "ALTER",
    "ATTACH", "DETACH", "VACUUM", "REINDEX", "CREATE", "REPLACE",
    "TRUNCATE", "GRANT", "REVOKE", "BEGIN", "COMMIT", "ROLLBACK",
)

_WRITE_OP_MESSAGE = "❌ 写操作请走对应业务工具 · Write operations must use business tools"

# 常驻线程池（超时不泄漏线程）· Resident pool (timeout doesn't leak threads)
_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="db_query")


def _data_dir() -> Path:
    """数据目录 · Data directory.

    显式 ``SHEPHERD_DATA_DIR`` 优先；未设置时回落到 ``paths.get_data_dir()``
    （由 ``SHEPHERD_HOME`` 推导，默认 ``~/.shepherd/data``）—— 与 flow/memory/
    runtime 库同一出口，避免 ``HOME`` 被覆盖（cron owner-env）后指向空目录。
    """
    override = os.environ.get("SHEPHERD_DATA_DIR")
    if override:
        return Path(override).expanduser()
    return Path(get_data_dir())


def _db_path(db: str) -> Path:
    """白名单库文件路径 · Path of a whitelisted DB file.

    ``registry`` 不在 data/ 下 —— 与 registry.py 默认 ``~/.shepherd/registry.db``
    （可被 ``SHEPHERD_HOME`` 覆盖）同一位置；其余库在数据目录下。
    """
    if db == "registry":
        return Path(get_shepherd_home()) / "registry.db"
    return _data_dir() / f"{db}.db"


def _strip_string_literals(sql: str) -> str:
    """剥掉 SQL 字符串字面量，避免分号/关键字误判 · Strip string literals."""
    return re.sub(r"'([^']|'')*'|\"([^\"]|\"\")*\"", "", sql)


def _validate_pragma(stripped: str) -> Optional[str]:
    """校验 PRAGMA 语句 · Validate a PRAGMA statement.

    只允许白名单内的只读 PRAGMA（schema discovery）；赋值形态（``=``）与
    白名单外的 PRAGMA 一律按写操作拒绝。
    """
    match = _PRAGMA_STMT_RE.match(stripped)
    if not match:
        return _WRITE_OP_MESSAGE
    if match.group("name").lower() not in _READ_ONLY_PRAGMAS:
        return _WRITE_OP_MESSAGE
    return None


def validate_sql(sql: str) -> Optional[str]:
    """校验 SQL 只读合法性 · Validate SQL is a single read-only statement.

    允许：SELECT/WITH 只读查询，以及白名单内的只读 PRAGMA（如 ``PRAGMA table_info(t)``）。
    拒绝：写 SQL、写/危险 PRAGMA、多语句、其他语句类型。

    Returns: 错误消息，合法返回 None.
    """
    if not sql or not sql.strip():
        return "❌ SQL 为空 · Empty SQL"
    stripped = sql.strip()

    # 多语句拒绝 · Reject multiple statements (semicolon outside strings)
    without_strings = _strip_string_literals(stripped)
    if ";" in without_strings:
        return "❌ 仅支持单条语句 · Multiple statements not allowed"

    first_word = re.match(r"[A-Za-z]+", stripped.lstrip())
    first = first_word.group(0).upper() if first_word else ""

    # 只读 PRAGMA 单列分支 · Read-only PRAGMA branch (write PRAGMAs rejected)
    if first == "PRAGMA":
        return _validate_pragma(stripped)

    # 写关键字 → 拒绝 · Any write keyword anywhere → reject
    upper = without_strings.upper()
    for kw in _WRITE_KEYWORDS:
        if re.search(rf"\b{kw}\b", upper):
            return _WRITE_OP_MESSAGE

    # 首词必须是 SELECT/WITH · First keyword must be SELECT or WITH
    if first not in ("SELECT", "WITH"):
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


def _truncate(value: str, width: Optional[int]) -> str:
    """按单元格宽度截断；截断处带可见省略标记 · Clip a cell with a visible marker."""
    if width is None or len(value) <= width:
        return value
    omitted = len(value) - width
    marker = f"…(+{omitted} chars)"
    if width <= len(marker):
        return value[: max(0, width - 1)] + "…"
    return value[: width - len(marker)] + marker


def format_table(
    columns: list[str],
    rows: list[tuple],
    truncated: bool,
    max_col_width: Optional[int] = _MAX_COL_WIDTH,
) -> str:
    """格式化表格 · Format query result as a table.

    对齐 sqlite3 -header -column：header + 数据左对齐，列间两个空格。
    ``max_col_width`` 为 None 时不做单元格截断（DDL 等长字段完整可读，
    仍受 ``_MAX_OUTPUT_CHARS`` 总输出上限约束）；给定宽度时截断带可见
    ``…(+N chars)`` 标记。
    """
    if not columns:
        return "(无结果 · no result)"

    clip = max_col_width if (max_col_width is None or max_col_width > 0) else None
    headers = [_truncate(c, clip) for c in columns]
    str_rows = [
        [_truncate(str(v), clip) for v in row]
        for row in rows
    ]

    widths: list[int] = []
    for i, h in enumerate(headers):
        col_max = len(h)
        for r in str_rows:
            if i < len(r):
                col_max = max(col_max, len(r[i]))
        widths.append(col_max if clip is None else min(col_max, clip))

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
        omitted = len(out) - _MAX_OUTPUT_CHARS
        out = (
            out[:_MAX_OUTPUT_CHARS]
            + f"\n…（输出截断 · output truncated：省略 {omitted} 字符 · {omitted} chars omitted）"
        )
    return out


# ── handler ─────────────────────────────────────────────────────────


async def db_query(
    db: str, sql: str, max_col_width: Optional[int] = None
) -> str:
    """只读数据库查询 · Read-only database query.

    审计不自写：查询执行路径经 ToolRegistry → AuditLogger.log_tool_call
    统一写入 tool_audit（params/duration/result_preview），避免双写。
    Auditing is handled by the framework registry (no self-write).

    Args:
        db: 库名（白名单 · whitelist）: flow/memory/runtime/audit/registry.
        sql: 只读 SQL（SELECT/WITH 开头，或只读 PRAGMA）·
            Read-only SQL (SELECT/WITH, or a read-only PRAGMA).
        max_col_width: 可选单元格宽度上限；None 表示不按单元格截断（默认）。
            Optional per-cell char cap; None = no per-cell clipping (default).

    Returns:
        Bilingual table output or error message.
    """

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

    # 5. 表格输出 · Table output
    table = format_table(columns, rows, truncated, max_col_width=max_col_width)

    return table


# ── tool definition ─────────────────────────────────────────────────


db_query_tool: dict[str, Any] = {
    "name": "db_query",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 单动作 · 只读查询运行库：汇总回合可用（收窄回合也要能读事实）。
    "policy": declare(
        tool="db_query",
        sole={"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ},
    ),
    "description": (
        "Use this instead of sqlite3 in terminal. "
        "只读数据库查询 · Read-only SQLite query against whitelisted framework "
        "databases (flow/memory/runtime/audit/registry; registry lives at "
        "$SHEPHERD_HOME/registry.db, the others under the data dir). "
        "SQL must be a single SELECT/WITH statement or a read-only PRAGMA "
        "(table_info/table_xinfo/table_list/index_list/index_info/index_xinfo/"
        "foreign_key_list/database_list/collation_list/compile_options); "
        "write SQL and write/dangerous PRAGMAs are rejected. "
        "Returns a table formatted like sqlite3 -header -column. "
        "Results are capped at 100 rows and 8000 chars; cells are NOT clipped "
        "by default (pass max_col_width to bound cell width — clipped cells end "
        "with a visible …(+N chars) marker). "
        "Every query is audited once via the unified framework tool_audit pipeline "
        "(ToolRegistry → AuditLogger, records params/duration/result_preview)."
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
                    "只读 SQL 语句（SELECT/WITH 开头，或只读 PRAGMA，单条）· "
                    "Read-only SQL (single SELECT/WITH statement or a read-only PRAGMA)."
                ),
            },
            "max_col_width": {
                "type": "integer",
                "minimum": 1,
                "description": (
                    "可选：单元格字符上限 · Optional per-cell character cap. "
                    "Omit for no per-cell clipping (default; total output still "
                    "capped at 8000 chars). Clipped cells end with …(+N chars)."
                ),
            },
        },
        "required": ["db", "sql"],
    },
    "handler": db_query,
}
