"""db_query — 只读数据库查询工具 · Read-only database query tool.

设计文档 · Design: 工具纪律 (Tool Discipline) (§2.2)

替代终端裸 sqlite3 的只读查询工具：
  - 库名白名单（**裸名，不接受路径**）：flow / memory / runtime / audit / identity / web
    → 一律数据目录 `<db>.db`；`registry` 入口已移除（#102）：索引在
    `memory.db` 的表 `profile_registry`，真源是 `profiles/<id>/profile.yaml`
  - SQL 只读强制：必须以 SELECT/WITH 开头，UPDATE/DELETE/INSERT/DROP/ALTER 等拒绝；
    只读 PRAGMA（table_info / index_list / foreign_key_list / integrity_check 等）放行，
    写/危险 PRAGMA 拒绝
  - 安全：拒绝多语句（分号检查）、超时 5s、行数上限 100、总输出上限 8000 字符；
    单元格默认不截断，可用 max_col_width 按需限制（截断带可见省略标记）
  - 审计：不自写 tool_audit —— 每次查询经框架统一审计（ToolRegistry →
    AuditLogger.log_tool_call 写入 audit.db，含 params/duration/result_preview）。
    Auditing is handled by the framework registry (single unified tool_audit row).
  - 输出：表格格式（对齐 sqlite3 -header -column）

白名单库路径可用 SHEPHERD_DATA_DIR 环境变量覆盖（测试隔离用）；
未设 SHEPHERD_DATA_DIR 时数据目录由 SHEPHERD_HOME 推导（paths.get_data_dir()）。
"""

from __future__ import annotations

from .tool_policy import CLASS_READ, RISK_READ_ONLY, declare

import asyncio
import difflib
import os
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional

from ..paths import get_data_dir, get_shepherd_home

# ── 常量 · Constants ────────────────────────────────────────────────
#: 库名 → 用途（**唯一真源**）· DB name → one-line purpose.
#:
#: 🔴 ``DB_WHITELIST`` 由这里派生，Zone 2 的「数据库地图」（``db_map_block``）也
#: 渲染自这里 —— 加一个可查库只改这张表：白名单 / schema enum / 工具描述 /
#: 上下文地图自动一致（四处各写一遍是上一版 ``identity`` / ``web`` 漏登记的原因）。
DB_PURPOSES: dict[str, str] = {
    "flow": "需求单 / 项目 / 流程 · stories, projects, flow",
    "memory": (
        "刻印记忆与共享信号（含 profile_registry 派生索引）· "
        "memories, context_signals, profile_registry"
    ),
    "runtime": "会话与定时任务 · sessions, messages, cron_jobs",
    "audit": "工具调用与守卫审计 · tool_audit, self_guard_events",
    "identity": "身份账本 · identities, account_bindings, agent_ownership",
    "web": "网页通道账户与会话 · web_users, web_sessions",
}
DB_WHITELIST = set(DB_PURPOSES)
#: 已退役的库别名 → 专属迁移报文（#102 M3）。
#: **不保留伪别名**（一个库两个名字 = 又一份口径，设计 §十四 (f) 已否决）：
#: 命中即指路 ``db="memory"``，而不是笼统的「库名非法」。
_REGISTRY_ALIAS_REMOVED_MESSAGE = (
    "`registry` 入口已移除：profile 索引并入 `memory.db` 的表 `profile_registry`"
    '（派生投影，真源是 `profiles/<id>/profile.yaml`）—— 请用 `db="memory"`。'
)
#: 数据库文件后缀（路径 → 裸名映射用）· DB file suffixes for path → name mapping
_DB_FILE_SUFFIXES = frozenset({".db", ".sqlite", ".sqlite3", ".db3"})
_MAX_ROWS = 100
_TIMEOUT_SECONDS = 5.0
#: 单元格默认不截断（DDL 等长字段可读）；总输出上限依然兜底。
#: None = no per-cell clipping by default (long DDL stays readable);
#: the total output cap still bounds the response.
_MAX_COL_WIDTH: Optional[int] = None
_MAX_OUTPUT_CHARS = 8000

# ── SQL 错误附带 schema 提示（#308）· schema hints appended to SQL errors ──
#: 提示上限 —— 防超大 schema 把错误 payload 撑爆（仍受 _MAX_OUTPUT_CHARS 语义约束）
_SCHEMA_HINT_MAX_TABLES = 40
_SCHEMA_HINT_MAX_COLUMNS = 30
_SCHEMA_HINT_MAX_CHARS = 1200
_NO_SUCH_TABLE_RE = re.compile(r"no such table:\s*([^\s'\"]+)", re.IGNORECASE)
_NO_SUCH_COLUMN_RE = re.compile(r"no such column:\s*([^\s'\"]+)", re.IGNORECASE)
#: SQL 里引用的表（FROM / JOIN 后的裸名或带引号名）—— 「最近表」候选来源
_TABLE_REF_RE = re.compile(
    r"\b(?:FROM|JOIN)\s+[\"`\[]?(?P<name>[A-Za-z_][\w]*)[\"`\]]?", re.IGNORECASE
)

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
    # 完整性 / 一致性自检（只读扫描，不改库）· read-only integrity checks (#282 defect 5)
    "integrity_check",
    "quick_check",
    "foreign_key_check",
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

    所有白名单库（flow / memory / runtime / audit / identity / web）一律走
    **同一个数据目录出口** ``_data_dir()``：``SHEPHERD_DATA_DIR`` 优先，未设时
    回落 ``paths.get_data_dir()``（由 ``SHEPHERD_HOME`` 推导）—— 不按库各拼一条
    路径（``registry`` 的 ``$SHEPHERD_HOME/registry.db`` 特判已随别名一起移除）。
    """
    return _data_dir() / f"{db}.db"


def db_name_for_path(path: str | os.PathLike[str]) -> str | None:
    """库文件路径 → 白名单裸名 · Map a DB file path to its whitelist bare name.

    ``<data_dir>/memory.db`` → ``"memory"``。给 ``None`` 的三种情况（**不猜**）：

    - 不是数据库后缀；
    - 文件名不在白名单（如 ``notify.db``，含已退役的 ``registry.db``）；
    - 同名但**父目录不是数据目录**（项目自己的 ``flow.db`` 不能被指成框架的
      ``flow`` 库 —— 猜错库名比不说话更糟）。

    零 IO：只看路径与环境变量（read_file 第 3 层的拒绝路径要求零读取）。
    """
    try:
        p = Path(path).expanduser()
    except (TypeError, ValueError):
        return None
    if p.suffix.lower() not in _DB_FILE_SUFFIXES:
        return None
    name = p.stem
    if name not in DB_WHITELIST:
        return None
    try:
        parent = p.parent.resolve()
        expected = _data_dir().resolve()
    except OSError:
        return None
    return name if parent == expected else None


def is_framework_db_location(path: str | os.PathLike[str]) -> bool:
    """路径是否落在框架数据目录 / 实例根下 · Is the path a framework-managed DB location?

    只做路径比较（零 IO）。数据目录是 SelfGuard 保护目录；``$SHEPHERD_HOME``
    根下已退役的 ``registry.db`` 同样不该由模型绕过 ``db_query`` 直连（它已不在
    白名单里，没有只读工具入口）。给引导判「能不能建议直接 ``sqlite3``」用 ——
    保护目录里的一句 ``sqlite3 "<path>"`` 就是一张审批卡（#282）。
    """
    try:
        target = Path(path).expanduser().resolve()
    except (TypeError, ValueError, OSError):
        return False
    for base in (_data_dir(), Path(get_shepherd_home())):
        try:
            base_resolved = base.resolve()
        except OSError:
            continue
        if target == base_resolved or base_resolved in target.parents:
            return True
    return False


def db_map_block() -> str:
    """Zone 2 的「数据库地图」块 · Minimal DB map injected in Zone 2.

    四件事，一次说清（#282 defect 4）：数据目录在哪、``db_query`` **只吃裸名**、
    每个库存什么、以及用 ``terminal`` + ``sqlite3`` / ``python3 -c`` 直连这些 ``.db``
    会撞 SelfGuard 保护目录（硬拒 / P0 审批卡）。渲染自 ``DB_PURPOSES``（唯一真源）。
    """
    data_dir = _data_dir()
    lines = [
        "## 数据库地图 · DB map",
        "",
        f"- 数据目录 · Data dir: `{data_dir}`",
        (
            "- 读库用 `db_query(db=\"<裸名>\", sql=\"…\")` —— **只吃裸名，不接受路径** · "
            "bare names only, never a path:"
        ),
    ]
    for name in sorted(DB_PURPOSES):
        lines.append(f"  - `{name}` —— {DB_PURPOSES[name]}")
    lines.append(
        "- ⚠️ 不要用 `terminal`（`sqlite3` / `python3 -c` / heredoc）直连数据目录下的 `.db`："
        "命中 SelfGuard 保护目录 ⇒ 硬拒 / P0 审批卡 —— 只读查询也走 `db_query` · "
        "never open these DBs from terminal: the data dir is protected"
    )
    return "\n".join(lines)


def _invalid_db_hint(db: str) -> str:
    """非法库名时的「该怎么传」提示 · Hint for an invalid db name (#282 defect 2).

    最常见的错法是把**路径**当库名传（旧提示就是这么教模型的）：认出路径后
    把问号先指回正确的裸名；裸名未知就只说「不接受路径」。非路径的错名不给提示。
    """
    text = (db or "").strip().strip("\"'")
    if not (
        "/" in text
        or "\\" in text
        or text.lower().endswith(tuple(_DB_FILE_SUFFIXES))
    ):
        return ""
    stem = Path(text).stem
    if stem in DB_WHITELIST:
        return (
            f"看起来像路径？· Looks like a path? → 用 db=\"{stem}\""
            f"（裸名，不是路径 · bare name, not a path）"
        )
    return "只接受白名单裸名，不接受路径 · bare whitelisted names only, no paths"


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


# ── SQL 错误附带 schema 提示（#308）· schema hints on SQL errors ───────


def _quote_ident(name: str) -> str:
    """把表名按 SQLite 双引号标识符转义 · Quote an identifier for PRAGMA."""
    return '"' + name.replace('"', '""') + '"'


def _join_capped(items: list[str], cap: int) -> str:
    """逗号列表 + 超限可见标记 · join items, mark the overflow."""
    shown = ", ".join(items[:cap])
    if len(items) > cap:
        shown += f" …(+{len(items) - cap} more)"
    return shown


def _schema_hint_sync(db: str, db_file: Path, exc_text: str, sql: str) -> str:
    """从**当前白名单库**读真实 schema，拼出可操作的错误提示（#308）.

    安全边界 · Safety:
      - 只打开已经过白名单校验的 ``db_file``，连接先设 ``PRAGMA query_only = ON``；
      - 只读 ``sqlite_master`` 与 ``PRAGMA table_info``（元数据，不碰业务数据行）；
      - 输出有上限（表 / 列 / 总字符），不泄露其他库的信息。

    返回空串 = 不是 schema 类错误 / 读不到 schema（调用方保持原错误文案逐字不变）。
    """
    exc_text = exc_text or ""
    want_table = ""
    m = _NO_SUCH_TABLE_RE.search(exc_text)
    if m:
        want_table = m.group(1).strip().strip("\"'`[]").split(".")[-1].strip("\"'`[]")
    raw_column = ""
    column_qualifier = ""
    m = _NO_SUCH_COLUMN_RE.search(exc_text)
    if m:
        raw_column = m.group(1).strip().strip("\"'`[]")
        if "." in raw_column:
            column_qualifier, _, raw_column = raw_column.rpartition(".")
            column_qualifier = column_qualifier.strip("\"'`[]")
    want_column = raw_column
    if not want_table and not want_column:
        return ""

    conn = sqlite3.connect(str(db_file), timeout=2)
    try:
        conn.execute("PRAGMA query_only = ON")
        tables = [
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view') "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
        if not tables:
            return ""
        table_set = set(tables)

        def columns_of(name: str) -> list[str]:
            try:
                return [
                    str(r[1])
                    for r in conn.execute(
                        f"PRAGMA table_info({_quote_ident(name)})"
                    ).fetchall()
                ]
            except sqlite3.Error:
                return []

        lines: list[str] = []
        table_line = (
            f"   · 可用表 · Tables ({len(tables)}): "
            f"{_join_capped(tables, _SCHEMA_HINT_MAX_TABLES)}"
        )
        if want_table:
            # cutoff 0.6：过松会把完全不相干的表名（如 stories → issue_triggers）说成「最近似」
            close = difflib.get_close_matches(want_table, tables, n=1, cutoff=0.6)
            if close:
                cols = columns_of(close[0])
                lines.append(
                    f"   · 最近似表 · Closest table: {close[0]} —— 列 · columns: "
                    f"{_join_capped(cols, _SCHEMA_HINT_MAX_COLUMNS)}"
                )
            lines.append(table_line)
        else:
            # no such column: 「最近表」= SQL 里实际引用且存在的表（或别名限定的表）
            refs: list[str] = []
            for ref in _TABLE_REF_RE.finditer(_strip_string_literals(sql or "")):
                name = ref.group("name")
                if name in table_set and name not in refs:
                    refs.append(name)
            if column_qualifier in table_set and column_qualifier not in refs:
                refs.append(column_qualifier)
            if refs:
                for name in refs[:2]:
                    cols = columns_of(name)
                    lines.append(
                        f"   · 表 {name} 的列 · columns of {name}: "
                        f"{_join_capped(cols, _SCHEMA_HINT_MAX_COLUMNS)}"
                    )
                    close_cols = difflib.get_close_matches(
                        want_column, cols, n=3, cutoff=0.5
                    )
                    if close_cols:
                        lines.append(
                            f"   · 列 {want_column} 可能指 · did you mean: "
                            f"{', '.join(close_cols)}"
                        )
            else:
                hosts: list[str] = []
                for name in tables[:_SCHEMA_HINT_MAX_TABLES]:
                    cols = columns_of(name)
                    if any(want_column.lower() == c.lower() for c in cols):
                        hosts.append(name)
                if hosts:
                    lines.append(
                        f"   · 列 {want_column} 存在于表 · column found in: "
                        f"{', '.join(hosts[:5])}"
                    )
                lines.append(table_line)
        if not lines:
            return ""
        hint = "\n".join(
            [
                f"💡 schema 提示 · Schema hint (db={db}):",
                *lines,
                f'   · 查列 · Inspect: db_query(db="{db}", '
                + 'sql="PRAGMA table_info(<table>)")',
            ]
        )
        if len(hint) > _SCHEMA_HINT_MAX_CHARS:
            hint = hint[:_SCHEMA_HINT_MAX_CHARS] + "\n   …（提示截断 · hint truncated）"
        return hint
    finally:
        conn.close()


async def _schema_hint(db: str, db_file: Path, exc_text: str, sql: str) -> str:
    """线程池里生成 schema 提示；任何失败都静默返回空串（不遮蔽原错误）."""
    loop = asyncio.get_running_loop()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(
                _EXECUTOR, _schema_hint_sync, db, db_file, exc_text, sql
            ),
            timeout=_TIMEOUT_SECONDS,
        )
    except Exception:  # noqa: BLE001 - hint 是增强，绝不让它替代原错误
        return ""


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
        db: 库名（**裸名**，白名单 · bare whitelisted name）:
            flow/memory/runtime/audit/identity/web（`registry` 入口已移除，指路
            `memory` 的 `profile_registry` 表）。
        sql: 只读 SQL（SELECT/WITH 开头，或只读 PRAGMA）·
            Read-only SQL (SELECT/WITH, or a read-only PRAGMA).
        max_col_width: 可选单元格宽度上限；None 表示不按单元格截断（默认）。
            Optional per-cell char cap; None = no per-cell clipping (default).

    Returns:
        Bilingual table output or error message.
    """

    # 1. 库名白名单 · DB whitelist（只吃裸名，不接受路径 —— 传路径时给「该用哪个裸名」）
    #    `registry` 不再是白名单库（#102 M3）：专属迁移报文，不是「库名非法」。
    if (db or "").strip().strip("\"'") == "registry":
        return _REGISTRY_ALIAS_REMOVED_MESSAGE
    if db not in DB_WHITELIST:
        allowed = ", ".join(sorted(DB_WHITELIST))
        hint = _invalid_db_hint(db)
        return (
            f"❌ 非法数据库名 · Invalid db name: {db}\n"
            f"   白名单 · Whitelist: {allowed}"
            + (f"\n   {hint}" if hint else "")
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
        base = f"❌ SQL 执行失败 · SQL error: {exc}"
        hint = await _schema_hint(db, db_file, str(exc), sql)
        return f"{base}\n{hint}" if hint else base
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
        "databases (flow/memory/runtime/audit/identity/web; bare names only — "
        "never a path; all live under the data dir; memory holds the derived "
        "profile_registry index; pass a path and the error tells you the bare "
        "name to use). The retired `registry` name returns a migration error "
        "pointing at db=\"memory\". "
        "SQL must be a single SELECT/WITH statement or a read-only PRAGMA "
        "(table_info/table_xinfo/table_list/index_list/index_info/index_xinfo/"
        "foreign_key_list/database_list/collation_list/compile_options/"
        "integrity_check/quick_check/foreign_key_check); "
        "write SQL and write/dangerous PRAGMAs are rejected. "
        "Returns a table formatted like sqlite3 -header -column. "
        "On `no such table` / `no such column`, the error is followed by a schema hint "
        "from THIS db only (table list from sqlite_master, columns from PRAGMA "
        "table_info, capped) — fix the name in one call instead of guessing. "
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
                    "库名 · Database name (bare name, whitelist): "
                    "flow/memory/runtime/audit/identity/web. "
                    "只接受裸名，不接受路径 · bare name only, never a path."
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
