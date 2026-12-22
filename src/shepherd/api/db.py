"""对外 API · 数据访问层（**只读**连接 + 时间列换算 + 就绪探针）。

为什么单独一层：接口目录里**不允许出现写 SQL**（``grep -E "INSERT|UPDATE|DELETE"``
必须零命中，设计 §3.2）。把「怎么连库」和「连上之后查什么」分开，写的那一半
根本进不来 —— 连接本身就以 ``mode=ro`` 打开并置 ``PRAGMA query_only=1``。

三条纪律：

1. **绝不建库**：路径不存在 ⇒ 返回 ``None``，由调用方给 503/500，不在磁盘上留空库。
2. **每请求一条连接**：``sqlite3`` 连接不跨线程共享（``ThreadingHTTPServer`` 每请求
   一个线程）；读只有短事务，开销可忽略。schema 的**静态内省结果**（表/列/基线/迁移
   目录清单）按「DB 路径 + inode + ``PRAGMA schema_version`` + 迁移账本指纹」进程内
   缓存（:mod:`shepherd.flow._schema_cache`，见 #353）—— 不再每请求
   ``PRAGMA table_info``；动态数据（凭据归属、警告、就绪判定）照旧每请求现查。
3. **WAL 只读的现实边界**（实测，非推测）：``mode=ro`` 能读 WAL 库的前提是
   ``-shm`` 已存在（写过一次就会留下）。若库里从未写过、``-shm`` 无法创建，
   只读打开会 ``attempt to write a readonly database`` —— 这时才回退
   ``mode=rw`` + ``PRAGMA query_only=1``，并在 ``/ready`` 里如实标出
   ``readonly: false``。**不静默降级**。
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from shepherd import schema_baseline
from shepherd.flow import _sqlite_guard as guard

#: 就绪探针要求存在的表（API 读面 + 鉴权面）。缺任一张 ⇒ 迁移没跑完。
REQUIRED_TABLES: tuple[str, ...] = (
    "projects",
    "project_members",
    "issues",
    "flow_phases",
    "flow_tasks",
    "domain_events",
)

#: 就绪探针要求存在的列（023 加的扩展列 —— 少了它们读出来就是错的值）。
REQUIRED_COLUMNS: tuple[tuple[str, str], ...] = (
    ("issues", "revision"),
    ("issues", "project_id"),
    ("flow_tasks", "revision"),
    ("flow_tasks", "metadata"),
    ("flow_tasks", "verified_delivery_id"),
)

#: 迁移账本表名（``shepherd/migration_runner.py`` 的单一真源）。
LEDGER_TABLE = "schema_version"

#: 本包发布时携带的最大迁移号（读目录不用写死：由 :func:`shipped_migration_versions` 算）。
_MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"

#: 迁移目录清单的进程内缓存（静态事实；键 = 目录路径 + inode + mtime）。
_SHIPPED_LOCK = threading.Lock()
_SHIPPED_CACHE: dict[tuple[Any, ...], tuple[int, ...]] = {}


def _parse_local_ts(text: str) -> int:
    """库里的本地时间字符串 ⇒ UTC epoch 毫秒；坏值 ⇒ ``0``（不抛）。

    现有列（``issues.created_at`` 等）写的是 ``datetime('now','localtime')``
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
    """本包携带的迁移版本号（升序）。目录不可读 ⇒ ``[]``。

    目录内容属静态事实：按「目录路径 + inode + mtime」进程内缓存，不每请求 listdir。
    """
    target = Path(directory) if directory else _MIGRATIONS_DIR
    key: tuple[Any, ...] | None = None
    try:
        st = os.stat(target)
        key = (str(target), int(st.st_ino), int(st.st_mtime_ns))
    except OSError:
        key = None
    if key is not None:
        with _SHIPPED_LOCK:
            cached = _SHIPPED_CACHE.get(key)
        if cached is not None:
            return list(cached)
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
    versions.sort()
    if key is not None:
        with _SHIPPED_LOCK:
            if len(_SHIPPED_CACHE) >= 8:
                _SHIPPED_CACHE.clear()
            _SHIPPED_CACHE[key] = tuple(versions)
    return versions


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


def agent_key_owner_report(
    conn: sqlite3.Connection | None, *, now_ms: int | None = None
) -> dict[str, Any]:
    """``agent_keys`` 的归属体检（**只读**，不打印哈希）。

    为什么放在就绪报告里：生产 ``flow.db`` 没有 ``accounts`` 表，责任主体只记在
    凭据行（``agent_keys.owner_uid``，030 起）。owner 为空的 active 行**仍然能认证**，
    但需要归属的判定（验收独立性）会按 ``owner_unknown`` fail closed —— 这是
    「服务能起但业务走不通」的形态，必须让人在启动前看得见，所以是 WARN。

    「缺失」的判定口径（#162，与 :func:`shepherd.flow.credentials.owner_uid_for`
    对齐 —— 归属取「同 uid 最新一条 active 且非空的凭据行」）：

    - 只算 ``status='active'`` 且**未过期**的行（``expires_at_ms IS NULL OR > now_ms``；
      过期是认证时惰性判定的，过期的门户短票行已无危害，不该永久告警）；
    - 同 uid 只要**存在**任何 active 且 owner 非空的行，就不算缺失
      （``owner_uid_for`` 已经能找到归属；新铸的空行不会毒化判定）。

    ``active_keys`` 仍是 ``status='active'`` 的行数（含已过期 —— 清理/计数口径
    另开 issue，不在这里改）。

    Returns:
        ``{"checked", "column_present", "active_keys", "missing_owner_uids", "error"}``。
        表不存在 ⇒ ``checked=False``（没有凭据面，不是归属缺口）。
    """
    report: dict[str, Any] = {
        "checked": False,
        "column_present": False,
        "active_keys": 0,
        "missing_owner_uids": [],
        "error": "",
    }
    if conn is None or not guard.has_table(conn, "agent_keys"):
        return report
    report["checked"] = True
    report["column_present"] = "owner_uid" in guard.table_columns(conn, "agent_keys")
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    try:
        report["active_keys"] = int(
            conn.execute("SELECT COUNT(*) FROM agent_keys WHERE status = 'active'").fetchone()[0]
        )
        if report["column_present"]:
            rows = conn.execute(
                "SELECT DISTINCT k.uid FROM agent_keys k"
                " WHERE k.status = 'active'"
                " AND (k.owner_uid IS NULL OR k.owner_uid = '')"
                " AND (k.expires_at_ms IS NULL OR k.expires_at_ms > ?)"
                " AND NOT EXISTS ("
                "   SELECT 1 FROM agent_keys o"
                "    WHERE o.uid = k.uid AND o.status = 'active' AND o.owner_uid != ''"
                " )"
                " ORDER BY k.uid",
                (now,),
            ).fetchall()
        else:
            # 列还没补（老库 + 没跑过 ensure_schema）⇒ 所有未过期的 active 行都「归属不可得」。
            rows = conn.execute(
                "SELECT DISTINCT uid FROM agent_keys"
                " WHERE status = 'active'"
                " AND (expires_at_ms IS NULL OR expires_at_ms > ?)"
                " ORDER BY uid",
                (now,),
            ).fetchall()
    except sqlite3.Error as exc:  # 脏表不打断就绪探针，如实报错误
        report["error"] = str(exc)
        return report
    report["missing_owner_uids"] = [str(row[0] or "") for row in rows if str(row[0] or "")]
    return report


def _owner_warnings(owner_report: dict[str, Any]) -> list[str]:
    """归属体检 ⇒ WARN 文案（不出现哈希；uid 本来就是运维要看的东西）。"""
    if not owner_report.get("checked"):
        return []
    warnings: list[str] = []
    if not owner_report.get("column_present"):
        warnings.append(
            "agent_keys_owner_column_missing: 该列还没补（跑 ensure_schema / 迁移 030）"
        )
    uids = list(owner_report.get("missing_owner_uids") or [])
    if uids:
        warnings.append(
            "agent_keys_owner_missing: "
            f"{len(uids)} 个 active uid 的凭据未登记归属（验收会 403 owner_unknown）："
            + ", ".join(uids)
            + "  ⇒ 用 `python -m shepherd.flow.credentials mint/rotate --owner-uid` 补登记"
        )
    return warnings


def gate_report(conn: sqlite3.Connection | None) -> dict[str, Any]:
    """门禁开关现状（**只读**；判据与运行期同一个 :func:`gate.policy_snapshot`）。

    为什么进就绪报告：``gate_policy`` 是**数据行**开关 —— 0 行时门禁形同不存在，
    完成/归档一概不拦。这件事必须在上线自检里看得见，否则「门禁已装」与「门禁
    生效」会被混为一谈（10 个 blocker 静默失效就是从这个混淆开始的）。

    ``summary`` 是给人看的一行：**0 个项目时明说「门禁未启用，完成/归档不会被拦」**。
    """
    from shepherd.flow import gate as gate_mod  # 惰性：门禁层缺失不该拖垮 --check

    try:
        snap = gate_mod.policy_snapshot(conn=conn)
    except Exception as exc:  # noqa: BLE001 - 自检不因单格失败而崩
        return {
            "state": "unknown",
            "enforced_projects": [],
            "enabled_count": 0,
            "summary": f"门禁状态取不到（{type(exc).__name__}）：无法确认是否开闸",
        }

    state = str(snap.get("state") or "unknown")
    projects = [str(item) for item in (snap.get("enforced_projects") or [])]
    count = len(projects)
    if state == "not_installed":
        summary = "门禁未启用（未装门禁层：gate_policy 不存在）⇒ 完成/归档不会被拦"
    elif state == "absent":
        summary = "门禁未启用（还没有 flow.db）⇒ 完成/归档不会被拦"
    elif state == "unreadable":
        summary = "门禁状态取不到（unreadable）⇒ 无法确认是否开闸"
    elif count == 0:
        summary = (
            "门禁未启用（gate_policy 无 enforce=1 行）⇒ 完成/归档不会被拦"
            "（行为与未装门禁层一致）"
        )
    else:
        summary = (
            f"门禁已启用 {count} 个项目行：{'、'.join(projects)} ⇒ "
            "任一检查求值失败即以 check_error 拦下（判不了 = 不放行）"
        )
    return {
        "state": state,
        "enforced_projects": projects,
        "enabled_count": count,
        "summary": summary,
    }


def _detect_baseline(
    conn: sqlite3.Connection | None, db_path: str | Path | None = None
) -> schema_baseline.FlowSchemaDetection | None:
    """flow.db 迁移支持基线检测（只读）。无可检测路径（内存库）⇒ ``None``。

    ``conn`` 一并传给 :func:`schema_baseline.detect_flow_schema`：同一库的检测结果按
    「路径 + inode + schema_version + 迁移账本指纹」进程内缓存（#353），
    ``/ready`` 不再每请求现读 schema。
    """
    path = str(db_path or "").strip()
    if not path and conn is not None:
        path = schema_baseline.connection_main_path(conn)
    if not path:
        return None
    return schema_baseline.detect_flow_schema(path, conn=conn)


def _baseline_summary(detection: schema_baseline.FlowSchemaDetection | None) -> dict[str, Any] | None:
    """``/ready`` 里的安全摘要（不含库路径/凭据）。"""
    if detection is None:
        return None
    summary: dict[str, Any] = {
        "state": detection.state,
        "reason": detection.reason,
        "baseline_version": schema_baseline.MIN_SUPPORTED_SCHEMA,
        "upgradable": detection.upgradable,
    }
    if detection.missing_markers:
        summary["missing_markers"] = list(detection.missing_markers)
    return summary


def _apply_baseline_gate(
    report: dict[str, Any], detection: schema_baseline.FlowSchemaDetection | None
) -> None:
    """``unsupported`` / ``unknown`` ⇒ 强制 not ready + 稳定错误码 + 安全 details。"""
    if detection is None or detection.upgradable:
        return
    report["ready"] = False
    report["error_code"] = schema_baseline.CODE_SCHEMA_UNSUPPORTED
    report["details"] = schema_baseline.schema_unsupported_details(detection)
    report["warnings"].append(
        f"{schema_baseline.CODE_SCHEMA_UNSUPPORTED}: "
        f"{detection.state}/{detection.reason}；{report['details']['upgrade_hint']}"
    )


def readiness(
    conn: sqlite3.Connection | None,
    *,
    strict_readonly: bool,
    directory: str | Path | None = None,
    error: str = "",
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """就绪判据：**读面齐全 + 迁移已应用 + schema 在支持基线内**（不做「大概齐」）。

    账本表不存在时按**读面**判定（仓储内 ``ensure_schema()`` 路径从不写账本，
    拿账本缺失当不健康会给出假阴性），但响应里 ``basis`` 必须写明是 ``surface``。

    ``unsupported`` / ``unknown`` 基线状态（见 ``shepherd.schema_baseline``）⇒
    ``ready=False`` + ``error_code=schema_unsupported`` + 安全 ``details``
    （``baseline_version`` / ``detected`` / ``reason`` / ``upgrade_hint``，
    不含路径与凭据）；即便读面齐全也不会判就绪。

    另附**归属体检**（``agent_key_owner`` + ``warnings``）：``agent_keys`` 里 owner 为空的
    active 行**不影响就绪**（认证照旧），但会让验收独立性按 ``owner_unknown`` 全拒 ——
    所以它是 WARN，不是 FAIL；只列 uid，**不打印哈希**。
    """
    report: dict[str, Any] = {
        "database": bool(conn is not None),
        "readonly": bool(strict_readonly),
        "basis": "ledger",
        "missing": [],
        "missing_basis": "",
        "error": str(error or ""),
        "missing_migrations": [],
        "agent_key_owner": agent_key_owner_report(conn),
        "warnings": [],
        "error_code": "",
        "details": {},
    }
    report["warnings"] = _owner_warnings(report["agent_key_owner"])
    report["gate"] = gate_report(conn)
    baseline = _detect_baseline(conn, db_path)
    report["schema_baseline"] = _baseline_summary(baseline)
    missing = missing_surface(conn)
    report["missing"] = missing
    if conn is None:
        # 「打不开」不是「缺表」：别把 I/O / 权限 / WAL 问题引导成跑迁移
        report["missing_basis"] = "io_error" if report["error"] else "database"
        report["ready"] = False
        _apply_baseline_gate(report, baseline)
        return report
    report["missing_basis"] = "schema" if missing else ""

    shipped = shipped_migration_versions(directory)
    applied = applied_versions(conn)
    if applied is None:
        report["basis"] = "surface"
        report["ready"] = not missing
        _apply_baseline_gate(report, baseline)
        return report

    report["applied_migrations"] = sorted(applied)
    # 只对账本里已出现过的「上一个」版本起算：全新库只跑到 022 也算没过读面检查。
    required = [v for v in shipped if v >= 23]
    report["missing_migrations"] = [v for v in required if v not in applied]
    report["ready"] = not missing and not report["missing_migrations"]
    _apply_baseline_gate(report, baseline)
    return report


__all__ = [
    "LEDGER_TABLE",
    "REQUIRED_COLUMNS",
    "REQUIRED_TABLES",
    "agent_key_owner_report",
    "applied_versions",
    "close_quietly",
    "connect_readonly",
    "gate_report",
    "local_ms",
    "missing_surface",
    "readiness",
    "shipped_migration_versions",
]
