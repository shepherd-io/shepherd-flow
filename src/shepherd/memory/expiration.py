"""记忆过期（expiration）— 0.9.0 · #538-b（M7）。

扫描 ``status='active' AND expires_at IS NOT NULL AND expires_at <= now`` 的行，逐条
归档到 ``memory_archive``（``archived_reason='expired'``）。**不物理删除**（副本留在
``memory_archive``，``memory_search(source='archive')`` 可检索）、**不追溯旧行**。

纪律（docs/design/memory-retrieval-governance.md §3.5 / §7.13）：

- ``expires_at`` 的校验归写入层（M2 的 ``remember(add, expires_at=…)``：ISO-8601 且晚于
  当前时刻）；本模块**不重复校验** —— ``expires_at IS NULL`` 的行永远不选（旧行行为不变），
  残缺 / 非法字符串只有在**字典序不晚于 now** 时才会被当作到期（与 prefetch 的
  ``expires_at > datetime('now','localtime')`` 同一口径）。
- 归档走 :meth:`MemoryBackend.archive_to_external`（与 curator 既有 ``decay_bottom`` /
  ``capacity_overflow`` 同一条路径）⇒ ``memory_archive`` 有副本 + ``archived_reason='expired'``；
  行移出 ``memories`` ⇒ 不再参与 active 检索与 prefetch。
- **幂等**：候选判据带 ``status='active'``，已归档行不会再次被选中；重复 sweep 得 0。
- **单条失败不阻塞其余**：一条异常只记进 :attr:`ExpirationResult.errors`，继续下一条。
- **不改 ``memory_links``**（归档不删边）：lineage 边留在原处，归档副本保留 ``original_id``
  + ``archived_reason`` —— 这两样就是 M8 级联（``parent_expired``）所需的输入。M7 **不**自行
  级联归档子行（判定条件与原因名归 M8，见设计 §四）；本模块在归档前做一次「lineage 占位
  标记」（:func:`mark_lineage`）并把命中到的 active 子行数记进
  :attr:`ExpirationResult.cascade_candidates`，供 M8 接线时直接消费。
- **消费级联结果**（0.9.3 快修）：``archive_to_external('expired')`` 返回的
  ``LineageCascadeResult`` 不再丢弃 —— 级联归档的 ``archived`` 累计进
  :attr:`ExpirationResult.cascade_archived`，级联 ``errors`` 带父 id 前缀合并进
  :attr:`ExpirationResult.errors`（子归档失败与级联整体异常都可见，归因不会混在
  一条没有父行的报错里）。
"""

from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime

from ..memory_backend import MemoryBackend

logger = logging.getLogger(__name__)

#: ``memory_archive.archived_reason`` 的过期取值（设计 §一：与 ``capacity_overflow`` 并列）
EXPIRED_REASON = "expired"

#: ``memory_links.relation`` 里参与 lineage 级联的两种边（设计 §四）
LINEAGE_RELATIONS: tuple[str, ...] = ("derived_from", "supersedes")

#: 本地时间格式（与 ``ImprintBackend.store`` / ``compaction`` 同款；Sweep 判据按字符串比较）
_TIME_FMT = "%Y-%m-%d %H:%M:%S"


@dataclass
class ExpirationResult:
    """单次 sweep 的可观测结果。

    - ``archived_expired``：本轮归档（``reason='expired'``）的条数
    - ``cascade_archived``：本轮经 lineage 级联（``reason='parent_expired'``）被归档的
      ``category='pattern'`` 子行数（消费 ``archive_to_external`` 返回的
      ``LineageCascadeResult.archived``；0.9.3 起才消费，之前被丢弃）
    - ``cascade_candidates``：指向本轮过期父行的 **active** 子行数（M8 级联输入；M7 不动它们）
    - ``errors``：单条失败（每条形如 ``id=<id>: <异常>`` / ``parent id=<父id>: <级联错误>``），
      不影响其余行
    """

    archived_expired: int = 0
    cascade_archived: int = 0
    cascade_candidates: int = 0
    errors: list[str] = field(default_factory=list)


def _now_str(now: datetime | None) -> str:
    """时间锚点 → 本地时间串（缺省取当前本地时间；测试注入）。"""
    return (now or datetime.now()).strftime(_TIME_FMT)  # noqa: DTZ005 — 与其余时间列同款本地 naive


def _require_lifecycle_schema(conn: sqlite3.Connection) -> None:
    """缺列 / 缺表 ⇒ 响亮报错（不静默当作「没有过期行」）。

    置身前提出：迁移 077 已应用或 ``ImprintBackend._init_db()`` 自愈跑过。
    """
    columns = {r["name"] for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
    if "expires_at" not in columns:
        raise RuntimeError(
            "memories.expires_at 列缺失（迁移 077 未应用 / 未自愈）· "
            "expires_at column missing"
        )
    tables = {
        r["name"]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    for table in ("memory_archive", "memory_links"):
        if table not in tables:
            raise RuntimeError(
                f"{table} 表缺失（迁移 077 未应用 / 未自愈）· {table} table missing"
            )


def fetch_expired(
    conn: sqlite3.Connection, now_str: str, limit: int | None = 200,
) -> list[sqlite3.Row]:
    """到期候选行（``expires_at <= now_str``，按 ``expires_at`` / ``id`` 升序）。

    判据逐字对齐设计 §三：``status='active' AND expires_at IS NOT NULL AND
    expires_at <= now``。``expires_at IS NULL`` 的行不在候选内（旧行行为不变）；已归档行
    也不选（``status='active'`` ⇒ 重复 sweep 幂等）。``limit`` 为 ``None`` 时不设上限。
    """
    sql = (
        "SELECT id, expires_at, scope, agent_profile, category, predicate"
        "  FROM memories"
        " WHERE status = 'active'"
        "   AND expires_at IS NOT NULL"
        "   AND expires_at <= ?"
        " ORDER BY expires_at ASC, id ASC"
    )
    params: tuple = (now_str,)
    if limit is not None:
        sql += " LIMIT ?"
        params = (now_str, max(1, int(limit)))
    return conn.execute(sql, params).fetchall()


def mark_lineage(conn: sqlite3.Connection, parent_id: int) -> list[int]:
    """归档前写 lineage 占位标记 —— 返回指向该父行的 **active** 子行 id 列表。

    「父行因 expired 归档」在 M8 的级联契约里需要的只有两样（不新增迁移）：

    1. **边**：``memory_links(child_id → parent_id)`` 的 ``derived_from`` / ``supersedes``
       边留在原处（本函数幂等重写一遍 ``INSERT OR IGNORE``，归档路径本身也不删边）；
    2. **归档副本**：``memory_archive.original_id`` + ``archived_reason='expired'``
       （由随后的 ``archive_to_external`` 写入）⇒ M8 据此判 ``reason='parent_expired'``。

    **不归档子行**、不改子行状态（级联归 M8：仅 ``category='pattern'`` 子行、且其全部
    ``derived_from`` 父行均非 active 才归档）。
    """
    rows = conn.execute(
        "SELECT l.child_id, l.parent_id, l.relation"
        "  FROM memory_links l"
        "  JOIN memories m ON m.id = l.child_id"
        " WHERE l.parent_id = ?"
        "   AND l.relation IN ('derived_from', 'supersedes')"
        "   AND m.status = 'active'"
        " ORDER BY l.child_id ASC, l.relation ASC",
        (parent_id,),
    ).fetchall()
    for row in rows:
        conn.execute(
            "INSERT OR IGNORE INTO memory_links (child_id, parent_id, relation)"
            " VALUES (?, ?, ?)",
            (int(row["child_id"]), int(row["parent_id"]), str(row["relation"])),
        )
    if rows:
        conn.commit()
    return sorted({int(r["child_id"]) for r in rows})


def _consume_cascade_result(
    parent_id: int, cascade: object | None,
) -> tuple[int, list[str]]:
    """消费 ``archive_to_external`` 返回的 ``LineageCascadeResult``（其余 reason ⇒ ``None``）。

    - **计数**：``cascade.archived`` —— 本轮因该父行过期被级联归档的 ``pattern`` 子行数；
      返回值缺失 / ``None`` / 非整数 ⇒ 按 0（不因为「级联没返回」而把整条算失败）。
    - **错误**：``cascade.errors`` 逐条加 ``parent id=<父id>: `` 前缀 —— 子归档失败只带子 id
      （``id=<child>: …``），级联整体异常只带原因，不前缀就分不清是哪条过期父行的事件。
      每条都落 warning，供现网日志核对。
    """
    if cascade is None:
        return 0, []
    try:
        count = max(0, int(getattr(cascade, "archived", 0) or 0))
    except (TypeError, ValueError):
        count = 0
    errors: list[str] = []
    for raw in getattr(cascade, "errors", ()) or ():
        message = f"parent id={parent_id}: {raw}"[:300]
        logger.warning("expiration: lineage cascade error (%s)", message)
        errors.append(message)
    return count, errors


async def sweep_expired(
    db_path: str,
    *,
    backend: MemoryBackend,
    now: datetime | None = None,
    limit: int | None = 200,
) -> ExpirationResult:
    """跑一轮过期 sweep（逐个候选行归档；失败隔离；幂等）。

    Args:
        db_path: ``memory.db`` 路径（``~`` 展开）
        backend: 归档执行者（:meth:`MemoryBackend.archive_to_external`）
        now: 时间锚点（测试注入；缺省当前本地时间）
        limit: 本轮最多处理多少条（缺省 200，与 curator 其余步骤同量级；``None`` 不限）

    Returns:
        :class:`ExpirationResult` —— ``archived_expired`` / ``cascade_archived`` /
        ``cascade_candidates`` / ``errors``。
    """
    result = ExpirationResult()
    path = os.path.expanduser(db_path)
    if not os.path.isfile(path):
        raise RuntimeError(f"memory.db 不存在 · not found: {path}")

    now_str = _now_str(now)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        _require_lifecycle_schema(conn)
        rows: list[sqlite3.Row] = fetch_expired(conn, now_str, limit)
        for row in rows:
            record_id = int(row["id"])
            try:
                children = mark_lineage(conn, record_id)
                cascade = await backend.archive_to_external(record_id, EXPIRED_REASON)
            except Exception as exc:  # noqa: BLE001 — 单条失败不阻塞其余行
                message = f"id={record_id}: {type(exc).__name__}: {exc}"[:300]
                logger.warning(
                    "expiration: archive failed (%s) — 继续其余行", message,
                )
                result.errors.append(message)
                continue
            result.archived_expired += 1
            result.cascade_candidates += len(children)
            cascaded, cascade_errors = _consume_cascade_result(record_id, cascade)
            result.cascade_archived += cascaded
            result.errors.extend(cascade_errors)
            logger.info(
                "expired: id=%d expires_at=%s → memory_archive (reason=%s)"
                " · active_children=%d cascade_archived=%d",
                record_id, row["expires_at"], EXPIRED_REASON, len(children), cascaded,
            )
        return result
    finally:
        conn.close()
