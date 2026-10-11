"""业务线登记表 · Business line registry (``business_lines`` in flow.db)。

分工（设计 §三.2 存储与版本）：

- **定义**（``flow/business_lines/*.yaml``）落仓库 —— 可审阅、可 diff，是内容权威。
- **本表**是运行期**登记 + 版本**面 —— 每次改动产生**新版本号**，事件模型的
  ``rule_version`` / 验证期「改动前后窗口比对」都要靠它。

写入是**幂等**的：内容未变 ⇒ 不递增版本（重复登记不刷版本号）。内容一变 ⇒ 版本 +1、
``updated_at`` 刷新，``created_at`` 保留首次登记时间。

⚠️ 落库 **flow.db**（与 ``flow_stories`` 同库，业务线是 Story 的类型层容器）。
表结构由 ``flow/db.py::ensure_schema()`` 幂等自愈（flow.db 的表不走 MigrationRunner；
版本化 ``migrations/021_business_lines.sql`` 是新鲜安装与测试的权威，两处 DDL 逐列一致）。

Design: docs/design/business-line.md
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from . import db as _flow_db
from .business_line import BusinessLine, load_all

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BusinessLineRecord:
    """登记表一行。"""

    key: str
    name: str
    definition: dict[str, Any]
    version: int
    created_by: str
    created_at: str
    updated_at: str


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_flow_db.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _ensure_schema() -> None:
    """确保 flow.db（含 ``business_lines``）就绪（幂等自愈）。"""
    try:
        _flow_db.ensure_schema()
    except Exception as exc:  # noqa: BLE001 - schema 失败不静默：调用方据此报错
        logger.warning("business_line_store: ensure_schema failed: %s", exc)


def _row_to_record(row: sqlite3.Row) -> BusinessLineRecord:
    try:
        definition = json.loads(row["definition_json"] or "{}")
    except (ValueError, TypeError):
        definition = {}
    if not isinstance(definition, dict):
        definition = {}
    return BusinessLineRecord(
        key=row["key"],
        name=row["name"] or "",
        definition=definition,
        version=int(row["version"] or 1),
        created_by=row["created_by"] or "",
        created_at=row["created_at"] or "",
        updated_at=row["updated_at"] or "",
    )


def _dump_definition(definition: dict[str, Any]) -> str:
    """定义快照的规范化 JSON（键序固定 ⇒ 内容相同则字符串相同 ⇒ 幂等判定可靠）。"""
    return json.dumps(definition, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


# ── CRUD ─────────────────────────────────────────────────────────


def upsert(
    key: str,
    name: str,
    definition_json: str,
    *,
    created_by: str = "",
) -> int:
    """登记/更新一条业务线（幂等）· Register or update.

    - 首次登记 ⇒ ``version=1``，``created_at = updated_at = now``
    - 内容未变（``name`` 与 ``definition_json`` 均同）⇒ **不递增**，原样返回当前版本
    - 内容有变 ⇒ ``version += 1``，``updated_at = now``，``created_at`` 保留

    Returns:
        生效后的版本号。
    """
    k = (key or "").strip()
    if not k:
        raise ValueError("business_line_store.upsert: key 不能为空 · key must be non-empty")
    _ensure_schema()
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM business_lines WHERE key = ?", (k,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO business_lines "
                "(key, name, definition_json, version, created_by, created_at, updated_at) "
                "VALUES (?, ?, ?, 1, ?, datetime('now','localtime'), datetime('now','localtime'))",
                (k, name or "", definition_json or "{}", created_by or ""),
            )
            conn.commit()
            return 1
        if (row["name"] or "") == (name or "") and (row["definition_json"] or "{}") == (
            definition_json or "{}"
        ):
            return int(row["version"] or 1)  # 幂等：内容未变不刷版本
        next_version = int(row["version"] or 1) + 1
        conn.execute(
            "UPDATE business_lines SET name = ?, definition_json = ?, version = ?, "
            "created_by = ?, updated_at = datetime('now','localtime') WHERE key = ?",
            (name or "", definition_json or "{}", next_version, created_by or "", k),
        )
        conn.commit()
        return next_version
    finally:
        conn.close()


def register(definition: BusinessLine, *, created_by: str = "") -> int:
    """把一条**已加载的定义**登记进实体表（``to_dict`` 快照 + 幂等版本）。

    Returns:
        生效后的版本号。
    """
    if not isinstance(definition, BusinessLine):
        raise TypeError("register 需要 BusinessLine · expected BusinessLine")
    return upsert(
        definition.key,
        definition.name,
        _dump_definition(definition.to_dict()),
        created_by=created_by,
    )


def register_all(*, dirs: Optional[Iterable[str]] = None, created_by: str = "") -> dict[str, int]:
    """把仓库里的全部定义登记进实体表，返回 ``key → 版本号``（幂等，可重复跑）。"""
    return {
        key: register(line, created_by=created_by)
        for key, line in load_all(dirs=dirs).items()
    }


def get(key: str) -> Optional[BusinessLineRecord]:
    """按 key 读取登记行；不存在 ⇒ ``None``。"""
    _ensure_schema()
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM business_lines WHERE key = ?", ((key or "").strip(),)
        ).fetchone()
        return _row_to_record(row) if row is not None else None
    finally:
        conn.close()


def list_all() -> list[BusinessLineRecord]:
    """全部登记行（按 key 升序，确定性）。"""
    _ensure_schema()
    conn = _connect()
    try:
        rows = conn.execute("SELECT * FROM business_lines ORDER BY key").fetchall()
        return [_row_to_record(r) for r in rows]
    finally:
        conn.close()


def delete(key: str) -> bool:
    """删除登记行；返回是否确有删除。"""
    _ensure_schema()
    conn = _connect()
    try:
        cur = conn.execute("DELETE FROM business_lines WHERE key = ?", ((key or "").strip(),))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()
