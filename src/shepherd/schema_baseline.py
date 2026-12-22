"""flow.db 迁移支持基线检测 · Read-only schema baseline detection.

产品 schema 号 = ``src/shepherd/migrations/`` 的最大迁移号。0.3.1 的升级支持基线是
``MIN_SUPPORTED_SCHEMA = 43``（0.2.0 线）；最新版随迁移目录走（见
:func:`latest_schema_version`）。

⚠️ **不是** 各个库自己的 ``schema_version`` 账本：``memory.db`` 的账本是**载体基线**
（``migration_runner.MEMORY_SCHEMA_MAX``），不能拿它和产品 schema 号比较；
``flow.db`` 的生产库没有账本，靠 ``flow/db.py::ensure_schema()`` 幂等自愈。
升级支持窗口只对 flow.db 承载的业务 schema 落地硬门禁；``runtime.db`` /
``audit.db`` 继续用各自的自愈 DDL，``memory.db`` 继续 ``MEMORY_SCHEMA_MAX``。

本模块**只读**：只查 ``sqlite_master`` 与 ``PRAGMA table_info``，不建表、不补列、
不跑迁移、不为缺失的路径创建文件。四态语义见 :data:`FlowSchemaDetection`。

Design: docs/design/migration-baseline.md
"""

from __future__ import annotations

import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from shepherd.flow import _schema_cache
from shepherd.paths import get_flow_db_path

#: 升级支持窗口的下限：产品 schema 号（= migrations 最大迁移号）低于它即 unsupported。
MIN_SUPPORTED_SCHEMA: int = 43

#: 稳定错误码（与 ``api/errors.CODE_SCHEMA_UNSUPPORTED`` 同一字面量）。
CODE_SCHEMA_UNSUPPORTED = "schema_unsupported"

#: 可操作的升级提示（不含路径 / 凭据 / 内部栈信息）。
UPGRADE_HINT = "先升级到 0.2.0 再升级当前版本"
UPGRADE_HINT_UNKNOWN = (
    "先人工确认并修复 flow.db 结构（schema 无法判定）；若是 0.2.0 之前的旧库，"
    "先升级到 0.2.0 再升级当前版本"
)

# ── 四态 ──
STATE_FRESH = "fresh"
STATE_SUPPORTED = "supported"
STATE_UNSUPPORTED = "unsupported"
STATE_UNKNOWN = "unknown"

# ── reason（稳定机读码）──
REASON_DB_MISSING = "db_missing"
REASON_NO_BUSINESS_TABLES = "no_business_tables"
REASON_BASELINE_MARKERS_PRESENT = "baseline_markers_present"
REASON_AGENT_BRANCHES_PRESENT = "agent_branches_present"
REASON_BASELINE_MARKERS_MISSING = "baseline_markers_missing"
REASON_UNDETECTABLE = "schema_version_undetectable"

#: 0.2.0 基线结构标记（全部存在才算 supported）：
#: 041 ``projects.workspace_mode`` / 042 ``projects.display_name`` /
#: 043 ``approval_requests.decided_by_name``。
BASELINE_MARKERS: tuple[tuple[str, str], ...] = (
    ("projects", "display_name"),
    ("projects", "workspace_mode"),
    ("approval_requests", "decided_by_name"),
)

#: 0.3.x+ 结构标记：表存在即说明至少是 0.3.0 线，直接 supported。
NEXT_LINE_TABLES: tuple[str, ...] = ("agent_branches",)

#: flow 核心表：全部存在才认为「这是一个可判版本的 flow.db」；缺表 ⇒ unknown。
FLOW_CORE_TABLES: tuple[str, ...] = (
    "issues",
    "flow_phases",
    "flow_tasks",
    "projects",
    "approval_requests",
)

#: 核心表的最低结构完整性（「只建了一张空壳表」不得被当老库/新库）。
CORE_REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "issues": ("id", "title"),
    "flow_phases": ("id",),
    "flow_tasks": ("id",),
    "projects": ("id",),
    "approval_requests": ("id",),
}

#: 非业务表：SQLite 内部表与迁移账本（账本不参与产品版本判定）。
_INTERNAL_TABLE_PREFIX = "sqlite_"
_LEDGER_TABLES = frozenset({"schema_version"})

_MIGRATION_FILE_RE = re.compile(r"^(\d+)_.*\.sql$")
_MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


@dataclass(frozen=True)
class FlowSchemaDetection:
    """flow.db 基线检测结果（纯值对象，不含路径/凭据）。

    - ``state == fresh``：库不存在 / 没有任何业务表 ⇒ 允许建库到 latest。
    - ``state == supported``：命中 0.2.0 基线标记或 0.3.x 新结构 ⇒ 允许走既有
      ``ensure_schema()`` / 升级迁移。
    - ``state == unsupported``：已有 flow 核心表但 0.2.0 基线标记缺失 ⇒ 必须先升级到
      0.2.0 再升级当前版本（启动闸门在 B0-b 接线，本模块不抛错、不改表）。
    - ``state == unknown``：库可打开但结构不完整 / 损坏 / 无法判定 ⇒
      ``reason == schema_version_undetectable``，同样拒绝自动改表。
    """

    state: str
    reason: str
    missing_markers: tuple[str, ...] = ()
    detail: str = ""

    @property
    def upgradable(self) -> bool:
        """是否允许进入既有 migrations / ``ensure_schema()`` 流程。"""
        return self.state in (STATE_FRESH, STATE_SUPPORTED)


def latest_schema_version(migrations_dir: str | os.PathLike[str] | None = None) -> int:
    """仓库迁移目录的最大迁移号（产品 schema 号，当前 057）。"""
    directory = Path(migrations_dir) if migrations_dir is not None else _MIGRATIONS_DIR
    versions = [
        int(match.group(1))
        for path in directory.glob("*.sql")
        if (match := _MIGRATION_FILE_RE.match(path.name))
    ]
    if not versions:
        raise ValueError(f"no numbered migration files under {directory}")
    return max(versions)


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def connection_main_path(conn: sqlite3.Connection) -> str:
    """已打开连接的主库文件路径；内存库 / 读不到 ⇒ ``""``（只读 PRAGMA，无副作用）。"""
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
    except sqlite3.Error:
        return ""
    for row in rows:
        if str(row[1] or "") == "main":
            return str(row[2] or "")
    return ""


def _read_schema(
    path: str,
    column_tables: set[str] | None = None,
    conn: sqlite3.Connection | None = None,
) -> tuple[set[str], dict[str, set[str]]]:
    """只读打开 ``path``，返回（全部表名，指定业务表 → 列名集合）。写操作无从发生。

    ``column_tables`` 省略时取全部非内部业务表；传入后只对关心的表跑
    ``PRAGMA table_info``（检测路径只关心 flow 核心表 —— 健康库上少几十次查询）。

    ``conn`` 省略时自己只读打开并负责关闭；调用方已有指向同一库的连接时传进来
    （省掉一次连接 + 一次 schema 解析 —— 但**只读**由调用方保证，这里仍只发
    SELECT / PRAGMA）。
    """
    if conn is not None:
        tables = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        columns: dict[str, set[str]] = {}
        for table in tables:
            if table.startswith(_INTERNAL_TABLE_PREFIX):
                continue
            if column_tables is not None and table not in column_tables:
                continue
            columns[table] = {
                str(row[1])
                for row in conn.execute(f"PRAGMA table_info({_quote_ident(table)})")
            }
        return tables, columns
    uri = Path(path).resolve().as_uri()
    owned = sqlite3.connect(f"{uri}?mode=ro", uri=True)
    try:
        return _read_schema(path, column_tables, conn=owned)
    finally:
        owned.close()


def detect_flow_schema(
    path: str | os.PathLike[str] | None = None,
    *,
    conn: sqlite3.Connection | None = None,
) -> FlowSchemaDetection:
    """只读判定 flow.db 的基线状态（四态 + reason）。

    ``path`` 省略时取 :func:`shepherd.paths.get_flow_db_path`。
    路径不存在 ⇒ ``fresh`` / ``db_missing``（**不创建文件**）；读取失败不会被吞成
    ``fresh`` —— 统一判 ``unknown`` / ``schema_version_undetectable``。

    ``conn`` 可选：调用方手上已有指向同一库的只读连接时传进来，检测结果就按
    「库路径 + inode + ``PRAGMA schema_version`` + 迁移账本指纹」进程内缓存
    （:mod:`shepherd.flow._schema_cache`，见 #353）—— 热路径上不再每请求重跑
    ``sqlite_master`` + ``PRAGMA table_info``；指纹一变（迁移 / 换库）立刻失效重算。
    不传 ``conn``（CLI / 写侧闸门）或连接不可缓存时走原路：每次现读 schema。
    """
    db_path = os.path.expanduser(str(path)) if path is not None else get_flow_db_path()
    if not os.path.exists(db_path):
        return FlowSchemaDetection(STATE_FRESH, REASON_DB_MISSING)
    if conn is not None and _conn_is_for_path(conn, db_path):
        return _schema_cache.cached_value(
            conn, "flow_schema_baseline", "", lambda: _detect(db_path, conn)
        )
    return _detect(db_path)


def _conn_is_for_path(conn: sqlite3.Connection, db_path: str) -> bool:
    """该连接的主库文件是否就是 ``db_path``（路径不同 ⇒ 不能用它的指纹缓存）。"""
    try:
        same = os.path.realpath(connection_main_path(conn)) == os.path.realpath(db_path)
    except OSError:  # pragma: no cover - 路径不可解析就不缓存
        return False
    return same


def _detect(db_path: str, conn: sqlite3.Connection | None = None) -> FlowSchemaDetection:
    """真正读 schema 的那一段（不缓存；指纹命中与否由调用方决定）。"""
    if not os.path.exists(db_path):  # 缓存构建期间被删掉
        return FlowSchemaDetection(STATE_FRESH, REASON_DB_MISSING)

    try:
        tables, columns = _read_schema(db_path, set(FLOW_CORE_TABLES), conn=conn)
    except (sqlite3.Error, OSError) as exc:
        return FlowSchemaDetection(
            STATE_UNKNOWN,
            REASON_UNDETECTABLE,
            detail=f"unreadable:{type(exc).__name__}",
        )

    business = {
        table
        for table in tables
        if not table.startswith(_INTERNAL_TABLE_PREFIX) and table not in _LEDGER_TABLES
    }
    if not business:
        return FlowSchemaDetection(STATE_FRESH, REASON_NO_BUSINESS_TABLES)

    if any(table in business for table in NEXT_LINE_TABLES):
        return FlowSchemaDetection(STATE_SUPPORTED, REASON_AGENT_BRANCHES_PRESENT)

    missing_core = [table for table in FLOW_CORE_TABLES if table not in business]
    if missing_core:
        return FlowSchemaDetection(
            STATE_UNKNOWN,
            REASON_UNDETECTABLE,
            detail="missing_core_tables:" + ",".join(missing_core),
        )

    for table, required in CORE_REQUIRED_COLUMNS.items():
        missing_cols = [col for col in required if col not in columns.get(table, set())]
        if missing_cols:
            return FlowSchemaDetection(
                STATE_UNKNOWN,
                REASON_UNDETECTABLE,
                detail=f"incomplete_core_shape:{table}." + ",".join(missing_cols),
            )

    missing_markers = tuple(
        f"{table}.{column}"
        for table, column in BASELINE_MARKERS
        if column not in columns.get(table, set())
    )
    if not missing_markers:
        return FlowSchemaDetection(STATE_SUPPORTED, REASON_BASELINE_MARKERS_PRESENT)

    return FlowSchemaDetection(
        STATE_UNSUPPORTED,
        REASON_BASELINE_MARKERS_MISSING,
        missing_markers=missing_markers,
    )


def schema_unsupported_details(detection: FlowSchemaDetection) -> dict[str, Any]:
    """``schema_unsupported`` 的安全 details（只有可操作事实；无路径 / 凭据 / 栈）。"""
    body: dict[str, Any] = {
        "baseline_version": MIN_SUPPORTED_SCHEMA,
        "detected": detection.state,
        "reason": detection.reason,
        "upgrade_hint": (
            UPGRADE_HINT if detection.state == STATE_UNSUPPORTED else UPGRADE_HINT_UNKNOWN
        ),
    }
    if detection.missing_markers:
        body["missing_markers"] = list(detection.missing_markers)
    return body


class SchemaUnsupportedError(RuntimeError):
    """flow.db schema 低于支持基线或无法判定 ⇒ 拒绝任何 DDL（fail closed）。

    只在**检测之后、任何 DDL 之前**抛出：调用方（``flow/db.py::ensure_schema`` /
    ``approval/engine.py::ensure_schema``）拿到它时库 schema 一个字节都没变。``details()`` 只带可操作事实，
    不含库路径、凭据或内部细节（``FlowSchemaDetection.detail`` 也不进 details）。
    """

    code = CODE_SCHEMA_UNSUPPORTED

    def __init__(self, detection: FlowSchemaDetection):
        if detection.upgradable:
            raise ValueError("SchemaUnsupportedError requires unsupported/unknown detection")
        self.detection = detection
        self.baseline_version = MIN_SUPPORTED_SCHEMA
        self.detected = detection.state
        self.reason = detection.reason
        self.upgrade_hint = (
            UPGRADE_HINT if detection.state == STATE_UNSUPPORTED else UPGRADE_HINT_UNKNOWN
        )
        super().__init__(f"{CODE_SCHEMA_UNSUPPORTED}: {detection.state} ({detection.reason})")

    def to_details(self) -> dict[str, Any]:
        return schema_unsupported_details(self.detection)


def check_flow_schema_supported(
    path: str | os.PathLike[str] | None = None,
) -> FlowSchemaDetection:
    """只读检测 + fail closed：``unsupported`` / ``unknown`` ⇒ 抛 :class:`SchemaUnsupportedError`。

    ``fresh`` / ``supported`` 原样返回检测结果。调用方必须在**任何 DDL 之前**调用。
    """
    detection = detect_flow_schema(path)
    if not detection.upgradable:
        raise SchemaUnsupportedError(detection)
    return detection
