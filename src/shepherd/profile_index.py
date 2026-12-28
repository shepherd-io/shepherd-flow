"""Profile 派生索引 —— ``memory.db::profile_registry`` 的**唯一**写手与比对口径.

设计: docs/design/profile-registry.md §四（派生索引）/ §5.6（``registry.py`` 退役）。

口径（四条，别在这里加第五条）：

1. **真源是文件**：``profiles/<id>/profile.yaml`` 是唯一真源；本模块只做**投影**
   （:func:`derive`）—— 不读 ``defaults.yaml`` / ``shared.yaml``（**不合并**），不猜缺省，
   不补默认名，不读 ``profile.id``（身份 = 目录名），不算 hash，不写任何东西。
2. **索引可整表重建**：:func:`rebuild_index` 的唯一输入是 :func:`derive` 的结果；
   不依赖旧行（不「合并」、不「保留」）。重建 = 归档快照 → 删子表 → 删父行 → upsert。
3. **唯一写手**：只有 :func:`rebuild_index` 写 ``profile_registry``；``profile create`` /
   ``profile set`` / ``capability_matrix`` 都不写它（运行期没有「顺手同步」）。
4. **缺文件兜底**：没有 ``profile.yaml`` ⇒ 不是身份；YAML 读不了 ⇒ 进 ``unreadable``，
   ``rebuild`` fail-closed（要么等于文件，要么保持原样）。**不建库、不建表、不补表**。

列形状钉死在 006（12 列）+ 013（``capability_domains``）；**不加列、不加表、不加迁移**。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import paths
from . import profile_files as fs

logger = logging.getLogger(__name__)

#: 索引所在文件名（``$SHEPHERD_HOME/data/memory.db``）· File holding the derived index.
DB_NAME = "memory.db"

#: 索引表名 · Derived index table.
TABLE = "profile_registry"

#: 子表名（013 的 ``profile_id`` 声明了 ``REFERENCES profile_registry(id)``）· Child table.
CHILD_TABLE = "capability_matrix"

#: 索引的**内容列** —— 陈旧判定只比这几列（时间戳 / hash 不是「内容」）.
CONTENT_COLUMNS: tuple[str, ...] = (
    "name",
    "icon",
    "description",
    "status",
    "inherits",
    "model",
    "gateway_mode",
    "capability_domains",
)

#: 索引的列清单（006 的 12 列 + 013 的 ``capability_domains``）· All index columns.
INDEX_COLUMNS: tuple[str, ...] = (
    "id",
    *CONTENT_COLUMNS,
    "created_at",
    "updated_at",
    "config_hash",
    "soul_hash",
)

#: 索引行的 ``status`` 恒为这个派生常量（「有 ``profile.yaml`` = 在用」；状态机已退场）.
ACTIVE_STATUS = "active"

#: 归档快照的 schema 版本 · Archive payload schema.
ARCHIVE_SCHEMA = 1

#: ``memory.db`` 写事务的等锁上限（秒）· Busy timeout for the apply transaction.
WRITE_TIMEOUT_SECONDS = 5.0

# ── 路径 ─────────────────────────────────────────────────────────────


def memory_db_path(base_dir: str | None = None) -> Path:
    """``memory.db`` 的路径 · Path of ``memory.db``.

    显式 ``base_dir`` ⇒ ``<base_dir>/data/memory.db``（调用方说了算，含测试与工具）；
    缺省 ⇒ :func:`shepherd.paths.get_memory_db_path`（``SHEPHERD_DB_PATH`` 的唯一出口，
    不在这里二次推导）。
    """
    if base_dir:
        return fs.resolve_home(base_dir) / "data" / DB_NAME
    return Path(paths.get_memory_db_path())


def archive_dir(base_dir: str | None = None) -> Path:
    """归档快照目录 · Directory of the archive snapshots."""
    return fs.resolve_home(base_dir) / "data" / "backups"


# ── 投影（纯函数）· derive ────────────────────────────────────────────


@dataclass(frozen=True)
class IndexRow:
    """一份 ``profile.yaml`` 的索引投影（一行 ``profile_registry``）· One projected row.

    缺省一律是空串 / ``NULL``（**不猜缺省**：这里回答的是「这一份文件声明了什么」）。
    ``updated_at`` 的语义是「这一行由哪次 rebuild 写入」，不是 profile 的修改时间；
    ``created_at`` 留空（索引行没有「profile 建于何时」这个事实）。
    """

    id: str
    name: str = ""
    icon: str = ""
    description: str = ""
    status: str = ACTIVE_STATUS
    inherits: str = ""
    model: str = ""
    gateway_mode: str = ""
    capability_domains: str | None = None
    created_at: str = ""
    updated_at: str = ""
    config_hash: str | None = None
    soul_hash: str | None = None

    def content(self) -> dict[str, Any]:
        """内容列（陈旧判定 / upsert 比较的字段集）· Content columns only."""
        return {column: getattr(self, column) for column in CONTENT_COLUMNS}

    def insert_params(self, updated_at: str) -> tuple[Any, ...]:
        """按 :data:`INDEX_COLUMNS` 顺序的 INSERT 参数（``updated_at`` 由写手给定）."""
        values: dict[str, Any] = {
            "id": self.id,
            **self.content(),
            "created_at": self.created_at,
            "updated_at": updated_at,
            "config_hash": self.config_hash,
            "soul_hash": self.soul_hash,
        }
        return tuple(values[column] for column in INDEX_COLUMNS)


@dataclass(frozen=True)
class DeriveResult:
    """:func:`derive` 的结果 · What the files declare.

    - ``rows``：按 id 升序的投影行（每个身份一行）
    - ``identities``：有 ``profile.yaml`` 的目录名（**含** unreadable 的）
    - ``unreadable``：有 ``profile.yaml`` 但读不了（YAML 坏 / 顶层非对象 / OSError）
    """

    rows: list[IndexRow] = field(default_factory=list)
    identities: list[str] = field(default_factory=list)
    unreadable: list[tuple[str, str]] = field(default_factory=list)


def _capability_domains_json(config: dict[str, Any]) -> str | None:
    """``capabilities.capability_domains`` → JSON 字符串（否则 ``NULL``）· Project capability list.

    缺省 / 空 / 非 ``list`` / 含非字符串 ⇒ ``NULL``（形态问题由 ``validate`` 报 warning，
    见设计 §5.4；索引侧不猜）。
    """
    capabilities = config.get("capabilities")
    if not isinstance(capabilities, dict):
        return None
    raw = capabilities.get("capability_domains")
    if not isinstance(raw, list) or not raw:
        return None
    if any(not isinstance(item, str) for item in raw):
        return None
    return json.dumps(raw, ensure_ascii=False)


def _row_from_config(profile_id: str, config: dict[str, Any]) -> IndexRow:
    """一份已解析的 ``profile.yaml`` → 一行索引投影 · Project one parsed config."""
    ident = fs.ProfileIdentity.from_config(profile_id, config)
    return IndexRow(
        id=profile_id,
        name=ident.name,
        icon=ident.icon,
        description=ident.description,
        status=ACTIVE_STATUS,
        inherits=ident.inherits,
        model=ident.model,
        gateway_mode=ident.gateway_mode,
        capability_domains=_capability_domains_json(config),
    )


def derive(profiles_dir: str | os.PathLike[str]) -> DeriveResult:
    """``derive(profiles/*/profile.yaml)`` —— 纯函数（只读文件，无写副作用）· Project the files.

    只看目录：有 ``profile.yaml`` ⇒ 身份；只有 ``device_id`` ⇒ 设备目录（不是身份）；
    两者皆无 ⇒ 忽略（不是身份，也不进 orphans）。结果按 id 升序。
    """
    root = Path(os.fspath(profiles_dir))
    if not root.is_dir():
        return DeriveResult()
    rows: list[IndexRow] = []
    identities: list[str] = []
    unreadable: list[tuple[str, str]] = []
    for entry in sorted(root.iterdir(), key=lambda item: item.name):
        if not entry.is_dir():
            continue
        config_file = entry / fs.PROFILE_CONFIG_NAME
        if not config_file.is_file():
            continue  # 设备目录 / 空目录：不是身份，也不进 orphans
        identities.append(entry.name)
        config, error = fs.read_yaml_file(config_file)
        if error or config is None:
            unreadable.append((entry.name, error or "profile.yaml 读不了"))
            continue
        rows.append(_row_from_config(entry.name, config))
    return DeriveResult(rows=rows, identities=identities, unreadable=unreadable)


# ── 读索引（只读快照）· read_index ────────────────────────────────────


def _table_columns(conn: sqlite3.Connection, table: str) -> list[str] | None:
    """表的列名清单（表不存在 ⇒ ``None``）· Column list of a table, or ``None``."""
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return [str(row[1]) for row in rows] if rows else None


def read_index(base_dir: str | None = None) -> dict[str, dict] | None:
    """只读地读派生索引（**不建库、不补表、不写行**）· Read the derived index snapshot.

    返回 ``{id: row}``；库不存在 / 没有表 ⇒ ``{}``；库坏 ⇒ ``None``。
    """
    db_path = memory_db_path(base_dir)
    if not db_path.is_file():
        return {}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        conn.row_factory = sqlite3.Row
        columns = _table_columns(conn, TABLE)
        if columns is None:
            return {}  # 表还没有（迁移 006 没跑）⇒ 还没投影过任何东西
        wanted = [column for column in INDEX_COLUMNS if column in columns]
        rows = conn.execute(f"SELECT {', '.join(wanted)} FROM {TABLE}").fetchall()
        return {row["id"]: dict(row) for row in rows}
    except sqlite3.Error as exc:
        logger.debug("profile_index: 读不了索引 %s：%s", db_path, exc)
        return None
    finally:
        conn.close()


# ── 陈旧判定 · staleness ─────────────────────────────────────────────


@dataclass(frozen=True)
class StaleReport:
    """索引与文件的偏差 · Drift between the derived index and the files.

    - ``orphans``：索引有、文件没有（有登记无配置）
    - ``unmanaged``：文件有、索引没有（有配置无登记）
    - ``drifted``：两边都有、内容列不全等（不新增列即可判定：逐列比较 :func:`derive`）
    """

    orphans: list[str]
    unmanaged: list[str]
    drifted: list[str]
    records: dict[str, dict]
    readable: bool


def same_content(row: IndexRow, record: dict[str, Any]) -> bool:
    """索引行与投影行的内容列是否逐列相等（缺列按 ``None``）· Content equality."""
    expected = row.content()
    return all(record.get(column) == value for column, value in expected.items())


def staleness(base_dir: str | None = None) -> StaleReport:
    """比对「文件里的身份」与「索引里的行」· Compute index drift (read-only)."""
    derived = derive(fs.profiles_root(base_dir))
    records = read_index(base_dir)
    if records is None:
        return StaleReport(orphans=[], unmanaged=[], drifted=[], records={}, readable=False)
    identity_ids = set(derived.identities)
    orphans = sorted(rid for rid in records if rid not in identity_ids)
    unmanaged = sorted(rid for rid in derived.identities if rid not in records)
    drifted = sorted(
        row.id
        for row in derived.rows
        if row.id in records and not same_content(row, records[row.id])
    )
    return StaleReport(
        orphans=orphans,
        unmanaged=unmanaged,
        drifted=drifted,
        records=records,
        readable=True,
    )


# ── 重建计划 · plan ──────────────────────────────────────────────────


@dataclass(frozen=True)
class RebuildPlan:
    """一次重建要做什么（**零写入**）· What a rebuild would do."""

    inserts: list[IndexRow] = field(default_factory=list)
    updates: list[IndexRow] = field(default_factory=list)
    deletes: list[str] = field(default_factory=list)
    capability_purge: list[dict] = field(default_factory=list)
    capability_total: int = 0
    index_total: int = 0
    index_rows: list[dict] = field(default_factory=list)
    derived: DeriveResult = field(default_factory=DeriveResult)

    @property
    def drifted(self) -> list[str]:
        """``update`` 的 id 清单（卫生段的 ``drifted`` 就是它）."""
        return [row.id for row in self.updates]


@dataclass(frozen=True)
class RebuildResult:
    """一次重建的结果 · Outcome of :func:`rebuild_index`.

    ``error`` 非空 ⇒ 退出码 2（用法 / 读文件 / 归档 / 无表 / 锁冲突），且**没有落盘**。
    """

    plan: RebuildPlan
    applied: bool = False
    inserted: int = 0
    updated: int = 0
    deleted: int = 0
    capability_purged: int = 0
    archive_path: str | None = None
    error: str | None = None


def _read_state(
    db_path: Path,
) -> tuple[list[dict], list[dict], bool, list[str] | None, str | None]:
    """读当前索引 + 子表快照 · Read the index snapshot + capability rows (read-only).

    Returns:
        ``(index_rows, capability_rows, has_child_table, columns, error)``
    """
    if not db_path.is_file():
        return [], [], False, None, (
            f"memory.db 未初始化（{db_path} 不存在）—— 先跑首次启动 / 迁移再 rebuild"
            "（rebuild 不建库、不建表）"
        )
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        return [], [], False, None, f"读不了 memory.db（{db_path}）：{exc}"
    try:
        conn.row_factory = sqlite3.Row
        columns = _table_columns(conn, TABLE)
        if columns is None:
            return [], [], False, None, (
                f"memory.db 未初始化（{db_path} 没有 {TABLE} 表）—— 先跑首次启动 / 迁移再 rebuild"
                "（rebuild 不建库、不建表）"
            )
        index_rows = [
            dict(row)
            for row in conn.execute(f"SELECT {', '.join(INDEX_COLUMNS)} FROM {TABLE}").fetchall()
        ]
        has_child = _table_columns(conn, CHILD_TABLE) is not None
        capability_rows: list[dict] = []
        if has_child:
            capability_rows = [
                dict(row) for row in conn.execute(f"SELECT * FROM {CHILD_TABLE}").fetchall()
            ]
    except sqlite3.Error as exc:
        return [], [], False, None, f"读不了 memory.db（{db_path}）：{exc}"
    finally:
        conn.close()
    return index_rows, capability_rows, has_child, columns, None


def plan_rebuild(base_dir: str | None = None) -> tuple[RebuildPlan, str | None]:
    """算出重建计划（**零写入**）· Compute the rebuild plan without writing.

    Returns:
        ``(plan, error)`` —— ``error`` 非空 ⇒ 无法规划（``memory.db`` 未初始化 / 读不了）。
    """
    derived = derive(fs.profiles_root(base_dir))
    index_rows, capability_rows, _has_child, _columns, error = _read_state(
        memory_db_path(base_dir)
    )
    if error is not None:
        return RebuildPlan(derived=derived), error

    records = {str(row.get("id")): row for row in index_rows}
    new_ids = {row.id for row in derived.rows}
    inserts = [row for row in derived.rows if row.id not in records]
    updates = [
        row for row in derived.rows
        if row.id in records and not same_content(row, records[row.id])
    ]
    deletes = sorted(rid for rid in records if rid not in new_ids)
    purge = [row for row in capability_rows if str(row.get("profile_id")) not in new_ids]
    return (
        RebuildPlan(
            inserts=inserts,
            updates=updates,
            deletes=deletes,
            capability_purge=purge,
            capability_total=len(capability_rows),
            index_total=len(index_rows),
            index_rows=index_rows,
            derived=derived,
        ),
        None,
    )


# ── 归档快照 · archive ───────────────────────────────────────────────


def _utc_stamp() -> str:
    """``YYYYMMDDTHHMMSSZ``（归档文件名）· UTC stamp for archive filenames."""
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def _read_legacy_registry(base_dir: str | None) -> dict[str, Any]:
    """读旧的 ``registry.db``（**只进归档，不做任何决定**）· Read legacy rows for the archive."""
    legacy = _instance_home(base_dir) / "registry.db"
    if not legacy.is_file():
        return {"present": False, "rows": []}
    try:
        conn = sqlite3.connect(f"file:{legacy}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        return {"present": False, "rows": [], "error": str(exc)}
    try:
        conn.row_factory = sqlite3.Row
        rows = [
            dict(row)
            for row in conn.execute(f"SELECT * FROM {TABLE}").fetchall()
        ]
        return {"present": True, "rows": rows}
    except sqlite3.Error as exc:
        return {"present": False, "rows": [], "error": str(exc)}
    finally:
        conn.close()


def _instance_home(base_dir: str | None) -> Path:
    """实例根（旧文件判据用）· Instance home for legacy-file lookups."""
    return fs.resolve_home(base_dir)


#: 已退役的旧文件（相对实例根）· Retired legacy files, relative to the instance home.
#: 顺序即提示顺序（``registry.db`` 在前，其余是它的边车与 v0.3.1 前的遗留）。
RETIRED_FILES: tuple[str, ...] = (
    "registry.db",
    "registry.db-wal",
    "registry.db-shm",
    "data/registry.db",
)


@dataclass(frozen=True)
class RetiredFile:
    """一份仍在磁盘上的已退役旧文件（只读探测结果）· A retired legacy file still on disk."""

    path: str
    relative: str
    rows: int | None = None
    size: int = 0
    detail: str = ""


def retired_legacy_files(base_dir: str | None = None) -> list[RetiredFile]:
    """探测已退役的旧文件（**只读、不删、不改**；设计 §7.4）· Retired legacy files on disk.

    返回空列表 = 四份旧文件都不在了。``registry.db`` 能读出行数就带上（读不了 ⇒
    ``rows=None`` + ``detail``）；其余只报字节数（``data/registry.db`` 是 v0.3.1 前的
    遗留：0 字节、无表）。本函数不决定任何事 —— 提示由调用方渲染。
    """
    home = _instance_home(base_dir)
    found: list[RetiredFile] = []
    for relative in RETIRED_FILES:
        path = home / relative
        if not path.is_file():
            continue
        if relative == "registry.db":
            probe = _read_legacy_registry(base_dir)
            present = bool(probe.get("present"))
            found.append(
                RetiredFile(
                    path=str(path),
                    relative=relative,
                    rows=len(probe["rows"]) if present else None,
                    size=path.stat().st_size,
                    detail="" if present else str(probe.get("error") or ""),
                )
            )
        else:
            found.append(
                RetiredFile(path=str(path), relative=relative, size=path.stat().st_size)
            )
    return found


def build_archive_payload(base_dir: str | None, plan: RebuildPlan) -> dict[str, Any]:
    """归档快照的内容（§7.2 的 ``schema: 1``）· Archive payload (no IO)."""
    return {
        "schema": ARCHIVE_SCHEMA,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "shepherd_home": str(_instance_home(base_dir)),
        "pending": {
            "insert": [row.id for row in plan.inserts],
            "update": [row.id for row in plan.updates],
            "delete": list(plan.deletes),
            "drifted": plan.drifted,
        },
        "sources": {
            "memory_db_profile_registry": list(plan.index_rows),
            "legacy_registry_db": _read_legacy_registry(base_dir),
        },
        "capability_matrix": {
            "total": plan.capability_total,
            "purge": list(plan.capability_purge),
        },
    }


def write_archive(base_dir: str | None, payload: dict[str, Any]) -> Path:
    """写归档快照（目录 0700 / 文件 0600；同名已存在 ⇒ 失败、不覆盖）· Write the archive.

    Raises:
        OSError: 写不了 / 同名文件已存在（调用方据此 fail-closed：不落盘）。
    """
    directory = archive_dir(base_dir)
    existed = directory.is_dir()
    directory.mkdir(parents=True, exist_ok=True)
    if not existed:
        os.chmod(directory, 0o700)
    path = directory / f"profile-registry-{_utc_stamp()}.json"
    # O_EXCL：同名已存在 ⇒ FileExistsError（不覆盖旧快照）
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
    except OSError:
        path.unlink(missing_ok=True)
        raise
    return path


# ── 重建（唯一写手）· rebuild_index ───────────────────────────────────


def _local_now() -> str:
    """本地时间 ``YYYY-MM-DD HH:MM:SS``（与 SQLite ``datetime('now','localtime')`` 同口径）."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")  # noqa: DTZ005 - 与 datetime('now','localtime') 同口径


def _placeholders(count: int) -> str:
    return ", ".join("?" * count)


def _apply_plan(db_path: Path, plan: RebuildPlan) -> tuple[int, int, int, int]:
    """单事务落盘 · Apply the plan in one transaction.

    Returns:
        ``(inserted, updated, deleted, capability_purged)``

    Raises:
        sqlite3.OperationalError: 拿不到写锁 / 无表（调用方转成 exit 2）。
    """
    new_ids = [row.id for row in plan.derived.rows]
    inserted = updated = deleted = capability_purged = 0
    now = _local_now()
    conn = sqlite3.connect(str(db_path), timeout=WRITE_TIMEOUT_SECONDS, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        try:
            # ① 先删子表：013 的 FK 是默认 NO ACTION，先删父行会被 FK 拦
            if _table_columns(conn, CHILD_TABLE) is not None:
                if new_ids:
                    cursor = conn.execute(
                        f"DELETE FROM {CHILD_TABLE} WHERE profile_id NOT IN ({_placeholders(len(new_ids))})",
                        new_ids,
                    )
                else:
                    cursor = conn.execute(f"DELETE FROM {CHILD_TABLE}")
                capability_purged = max(cursor.rowcount, 0)
            # ② 再删父行（索引有、文件没有）
            if new_ids:
                cursor = conn.execute(
                    f"DELETE FROM {TABLE} WHERE id NOT IN ({_placeholders(len(new_ids))})",
                    new_ids,
                )
            else:
                cursor = conn.execute(f"DELETE FROM {TABLE}")
            deleted = max(cursor.rowcount, 0)
            # ③ 逐行 upsert（内容列全等的已在计划阶段跳过）
            insert_sql = (
                f"INSERT INTO {TABLE} ({', '.join(INDEX_COLUMNS)}) "
                f"VALUES ({_placeholders(len(INDEX_COLUMNS))})"
            )
            update_sql = (
                f"UPDATE {TABLE} SET "
                + ", ".join(f"{column} = ?" for column in CONTENT_COLUMNS)
                + ", created_at = '', updated_at = ?, config_hash = NULL, soul_hash = NULL "
                "WHERE id = ?"
            )
            for row in plan.inserts:
                conn.execute(insert_sql, row.insert_params(now))
                inserted += 1
            for row in plan.updates:
                conn.execute(
                    update_sql,
                    tuple(row.content()[column] for column in CONTENT_COLUMNS) + (now, row.id),
                )
                updated += 1
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return inserted, updated, deleted, capability_purged


def rebuild_index(base_dir: str | None = None, *, apply: bool = False) -> RebuildResult:
    """重建派生索引（``--dry-run`` 缺省 / ``--apply`` 落盘）· Rebuild the derived index.

    顺序即契约（设计 §4.4）：``derive`` → ``unreadable`` 检查 → 归档快照 → 单事务
    （删子表 → 删父行 → upsert）→ COMMIT。任何一步失败都**不落盘**，``result.error`` 非空。
    """
    plan, error = plan_rebuild(base_dir)
    if error is not None:
        return RebuildResult(plan=plan, error=error)
    if plan.derived.unreadable:
        detail = "；".join(f"{pid}（{reason}）" for pid, reason in plan.derived.unreadable)
        return RebuildResult(plan=plan, error=f"profile.yaml 读不了 ⇒ 不落盘：{detail}")

    if not apply:
        return RebuildResult(
            plan=plan,
            applied=False,
            inserted=len(plan.inserts),
            updated=len(plan.updates),
            deleted=len(plan.deletes),
            capability_purged=len(plan.capability_purge),
        )

    # 归档快照只在**真有计划**时写：没变化就没有要保护的数据（否则「紧接着再跑一次
    # --apply」会因为同名快照已存在而在同一秒失败，幂等被快照的文件名粒度卡住）。
    has_changes = bool(plan.inserts or plan.updates or plan.deletes or plan.capability_purge)
    archive_path: Path | None = None
    if has_changes:
        try:
            payload = build_archive_payload(base_dir, plan)
            archive_path = write_archive(base_dir, payload)
        except OSError as exc:
            return RebuildResult(plan=plan, error=f"归档快照写不了 ⇒ 不落盘：{exc}")
    db_path = memory_db_path(base_dir)
    try:
        inserted, updated, deleted, capability_purged = _apply_plan(db_path, plan)
    except sqlite3.OperationalError as exc:
        message = str(exc)
        if "locked" in message or "busy" in message:
            reason = "memory.db 正被另一个写者占用（拿不到写锁）—— 未写入，稍后重试"
        else:
            reason = f"写 memory.db 失败：{exc}"
        return RebuildResult(
            plan=plan,
            archive_path=str(archive_path) if archive_path else None,
            error=reason,
        )
    except sqlite3.Error as exc:
        return RebuildResult(
            plan=plan,
            archive_path=str(archive_path) if archive_path else None,
            error=f"写 memory.db 失败：{exc}",
        )
    return RebuildResult(
        plan=plan,
        applied=True,
        inserted=inserted,
        updated=updated,
        deleted=deleted,
        capability_purged=capability_purged,
        archive_path=str(archive_path) if archive_path else None,
    )
