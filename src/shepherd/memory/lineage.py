"""记忆血缘（lineage）级联 — 0.9.0 · #538-c（M8）。

父行因 ``expired`` 或 ``superseded`` 归档时，沿 ``memory_links`` 的 ``derived_from`` /
``supersedes`` 边向下找**仍 active 的子行**：

- 只归档 ``category='pattern'`` 的子行，且其**全部** ``derived_from`` 父行都非 active；
- 用户经验（非 pattern 行）**不**因父过期而自动归档 —— 只保留边（避免误删用户直写的事实）；
- 归档原因：``parent_expired``（父因 expired 归档）或 ``parent_superseded``（父因 superseded 归档）；
- 多跳用 ``visited`` 集合防环（``memory_links`` 正常写入已拒成环，这里只作数据侧兜底）；
- 单条失败不阻塞其余子行（错误只进 :attr:`LineageCascadeResult.errors`）；
- 归档走 :meth:`MemoryBackend.archive_to_external`（副本进 ``memory_archive``，**不物理删除**；
  ``memory_links`` 边原样保留）。

触发点（与 0.9.0 M6 / M7 的写入调用对齐）：

- ``ImprintBackend.archive_to_external(record_id, 'expired' | 'superseded')`` 成功后立刻调用
  :func:`cascade_from_parent` —— M7 的 expiration sweep 走的就是这条归档路径（它归档前
  ``mark_lineage`` 写好的边正好是本模块的输入），**无需改 M7 的代码**；
- ``remember`` 的「同 predicate 替换旧条」路径（旧条 ``status='archived'`` + ``supersedes`` 边）
  写边之后调用 :func:`cascade_from_parents`（父 `reason='superseded'`）。

重复执行**幂等**：已归档的子行不再是 active，第二轮直接 0 条。

Design: docs/design/memory-retrieval-governance.md §3.5 / §7.14。
"""

from __future__ import annotations

import logging
import os
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field

from ..memory_backend import MemoryBackend

logger = logging.getLogger(__name__)

#: 触发级联的父行归档原因 → 子行的归档原因（设计《记忆生命周期（#538）》§四）
CASCADE_REASON_FOR: dict[str, str] = {
    "expired": "parent_expired",
    "superseded": "parent_superseded",
}

#: 子行的两个认证归档原因（``memory_archive.archived_reason`` 新增取值）
PARENT_EXPIRED = "parent_expired"
PARENT_SUPERSEDED = "parent_superseded"

#: 参与向下遍历的边类型（``contradicts`` / ``relates_to`` 只作关系，不级联）
LINEAGE_RELATIONS: tuple[str, ...] = ("derived_from", "supersedes")


@dataclass
class LineageCascadeResult:
    """单次级联的可观测计数（设计 §四 / §六）。

    - ``archived`` / ``archived_ids``：本轮被级联归档的 ``category='pattern'`` 子行
    - ``skipped_non_pattern``：沿边找到但**不是** pattern 的 active 子行（用户经验，只保留边）
    - ``skipped_active_parents``：是 pattern，但仍有其它 active 的 ``derived_from`` 父行 ⇒ 不归档
    - ``errors``：单条失败（``id=<id>: <异常>``），不影响其余子行
    """

    archived: int = 0
    archived_ids: list[int] = field(default_factory=list)
    skipped_non_pattern: int = 0
    skipped_active_parents: int = 0
    errors: list[str] = field(default_factory=list)

    def merge(self, other: LineageCascadeResult) -> None:
        """把另一个结果并入本结果（多父行调用时用）。"""
        self.archived += other.archived
        self.archived_ids.extend(other.archived_ids)
        self.skipped_non_pattern += other.skipped_non_pattern
        self.skipped_active_parents += other.skipped_active_parents
        self.errors.extend(other.errors)


def child_reason_for(parent_reason: str) -> str:
    """父行归档原因 → 子行归档原因；不在 ``expired`` / ``superseded`` 内 ⇒ 响亮报错。"""
    try:
        return CASCADE_REASON_FOR[parent_reason]
    except KeyError:
        raise ValueError(
            f"unsupported parent archive reason: {parent_reason!r}"
            f"（仅支持 {'/'.join(sorted(CASCADE_REASON_FOR))}）"
        ) from None


def _require_links_table(conn: sqlite3.Connection) -> None:
    """缺 ``memory_links`` 表 ⇒ 响亮报错（不静默当作「没有子行」）。"""
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'memory_links'"
    ).fetchone()
    if row is None:
        raise RuntimeError(
            "memory_links 表缺失（迁移 077 未应用 / 未自愈）· memory_links table missing"
        )


def _parent_is_active(conn: sqlite3.Connection, parent_id: int) -> bool:
    """父行是否仍 active（在 ``memories`` 且 ``status='active'``）。

    已归档进 ``memory_archive`` 的行不在 ``memories`` ⇒ 非 active（可以级联）。
    """
    row = conn.execute(
        "SELECT status FROM memories WHERE id = ?", (parent_id,),
    ).fetchone()
    return bool(row is not None and str(row["status"] or "") == "active")


def _active_lineage_children(conn: sqlite3.Connection, parent_id: int) -> list[tuple[int, str]]:
    """沿 ``derived_from`` / ``supersedes`` 指向 ``parent_id`` 的 **active** 子行 ``(id, category)``。"""
    rows = conn.execute(
        "SELECT l.child_id AS child_id, m.category AS category"
        "  FROM memory_links l"
        "  JOIN memories m ON m.id = l.child_id"
        " WHERE l.parent_id = ?"
        "   AND l.relation IN ('derived_from', 'supersedes')"
        "   AND m.status = 'active'"
        " ORDER BY l.child_id ASC",
        (parent_id,),
    ).fetchall()
    return [(int(r["child_id"]), str(r["category"] or "")) for r in rows]


def _has_active_derived_parent(conn: sqlite3.Connection, child_id: int) -> bool:
    """子行是否**还有** active 的 ``derived_from`` 父行（有 ⇒ 不级联归档）。"""
    row = conn.execute(
        "SELECT 1 FROM memory_links l"
        "  JOIN memories m ON m.id = l.parent_id"
        " WHERE l.child_id = ? AND l.relation = 'derived_from'"
        "   AND m.status = 'active' LIMIT 1",
        (child_id,),
    ).fetchone()
    return row is not None


async def cascade_from_parent(
    db_path: str,
    parent_id: int,
    *,
    parent_reason: str,
    backend: MemoryBackend,
) -> LineageCascadeResult:
    """父行 ``parent_id``（因 ``parent_reason`` 归档）的 lineage 级联。

    Args:
        db_path: ``memory.db`` 路径（``~`` 展开）
        parent_id: 已归档的父行 id
        parent_reason: ``'expired'`` | ``'superseded'``（子行原因派生为
            ``parent_expired`` / ``parent_superseded``）
        backend: 归档执行者（:meth:`MemoryBackend.archive_to_external`）

    Returns:
        :class:`LineageCascadeResult` —— 计数 + 单条错误。

    Raises:
        ValueError: 父行仍 active（误用：父行尚未归档不该级联）。
        RuntimeError: ``memory.db`` 不存在 / ``memory_links`` 表缺失。
    """
    child_reason = child_reason_for(parent_reason)
    result = LineageCascadeResult()
    path = os.path.expanduser(db_path)
    if not os.path.isfile(path):
        raise RuntimeError(f"memory.db 不存在 · not found: {path}")

    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        _require_links_table(conn)
        if _parent_is_active(conn, int(parent_id)):
            raise ValueError(
                f"parent_id={parent_id} 仍 active —— 先归档父行再级联"
                " · parent is still active"
            )

        visited: set[int] = {int(parent_id)}
        #: 被评估过但**未**归档的子行（去重计数）—— 不放进 visited：多父行场景里
        #: 「此刻还有 active 父行」的子行，等最后一个父行被级联归档后还要再评估一次
        skipped: dict[int, str] = {}
        queue: list[int] = [int(parent_id)]
        while queue:
            node = queue.pop(0)
            for child_id, category in _active_lineage_children(conn, node):
                if child_id in visited:
                    continue
                if category != "pattern":
                    # 用户经验（非 pattern）：不因父过期自动归档，只保留边
                    skipped[child_id] = "non_pattern"
                    continue
                if _has_active_derived_parent(conn, child_id):
                    # 还有别的 active derived_from 父行 ⇒ 支撑未断，不归档
                    skipped[child_id] = "active_parents"
                    continue
                try:
                    await backend.archive_to_external(child_id, child_reason)
                except Exception as exc:  # noqa: BLE001 — 单条失败不阻塞其余子行
                    message = f"id={child_id}: {type(exc).__name__}: {exc}"[:300]
                    logger.warning(
                        "lineage cascade: archive failed (%s) — 继续其余子行", message,
                    )
                    result.errors.append(message)
                    visited.add(child_id)
                    continue
                visited.add(child_id)
                skipped.pop(child_id, None)  # 后续评估里已归档 ⇒ 不计入 skipped
                result.archived += 1
                result.archived_ids.append(child_id)
                logger.info(
                    "lineage cascade: id=%d → memory_archive (reason=%s, parent=%d, %s)",
                    child_id, child_reason, node, parent_reason,
                )
                # 多跳：被级联归档的子行自己也可能是别的 pattern 的父行
                queue.append(child_id)
        result.skipped_non_pattern = sum(
            1 for kind in skipped.values() if kind == "non_pattern"
        )
        result.skipped_active_parents = sum(
            1 for kind in skipped.values() if kind == "active_parents"
        )
        return result
    finally:
        conn.close()


async def cascade_from_parents(
    db_path: str,
    parent_ids: Sequence[int],
    *,
    parent_reason: str,
    backend: MemoryBackend,
) -> LineageCascadeResult:
    """对多个已归档父行逐个跑级联（单父失败不阻塞其余）。"""
    result = LineageCascadeResult()
    child_reason_for(parent_reason)  # 先校验原因名（非法直接 ValueError）
    for parent_id in parent_ids:
        try:
            part = await cascade_from_parent(
                db_path, int(parent_id), parent_reason=parent_reason, backend=backend,
            )
        except Exception as exc:  # noqa: BLE001 — 单个父行失败不阻塞其余
            message = f"parent id={parent_id}: {type(exc).__name__}: {exc}"[:300]
            logger.warning("lineage cascade failed (%s) — 继续其余父行", message)
            result.errors.append(message)
            continue
        result.merge(part)
    return result
