"""批 0 地基四模块共用的 SQLite 安全降级助手（**私有**）。

为什么单独一个文件：``authz`` / ``events`` / ``idempotency`` 三个模块都需要
「打开**已存在**的 flow.db」与「表存在性预检」，各写一份会形成三份复制
（CI 有 jscpd 新克隆门禁）。这里只放**无业务语义**的底座函数，
对外仍以四个模块为唯一 API。

三条纪律（批 0 全体模块共用）：

1. **绝不创建数据库** —— 用 ``mode=rw`` 打开，路径不存在直接返回 ``None``。
   批 0 不建表、不执行 schema，绝不能在磁盘上留一个新库。
2. **表不存在 ⇒ 降级，不抛异常** —— 调用方拿到空结果或显式状态，
   而不是 ``sqlite3.OperationalError``。
3. **事务边界归调用方** —— 自己开的连接自己 commit；外部传入的连接不动它。
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from . import _schema_cache


def flow_db_path() -> str | None:
    """框架统一出口；导入失败时返回 ``None``（降级，不抛）。"""
    try:
        from shepherd.paths import get_flow_db_path

        return get_flow_db_path()
    except Exception:  # pragma: no cover - 仅防御极端 import 环
        return None


def connect_existing(path: str | None = None) -> sqlite3.Connection | None:
    """打开**已存在**的 flow.db；不存在 / 打不开 ⇒ ``None``。

    刻意不用 ``sqlite3.connect(path)`` 默认行为：那会在路径缺失时**创建空库**，
    等于批 0 违反了「不建表、不写生产库」。
    """
    resolved = path or flow_db_path()
    if not resolved:
        return None
    try:
        if not Path(resolved).exists():
            return None
        conn = sqlite3.connect(f"file:{resolved}?mode=rw", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn
    except Exception:
        return None


def has_table(conn: sqlite3.Connection | None, name: str) -> bool:
    """表存在性预检。``conn`` 为 ``None`` 或查询失败 ⇒ ``False``。

    静态 schema 事实走 :mod:`shepherd.flow._schema_cache` 的进程内缓存（#353）：
    缓存不可用（内存库 / 事务中 / 假连接）时回退到直接查询，语义不变。
    """
    if conn is None or not name:
        return False
    cached = _schema_cache.has_table(conn, name)
    if cached is not None:
        return cached
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        return row is not None
    except Exception:
        return False


def table_columns(conn: sqlite3.Connection | None, name: str) -> set[str]:
    """读列名集合；表不存在 / 读失败 ⇒ 空集合（静态结果进程内缓存，见 #353）。"""
    if conn is None or not name:
        return set()
    cached = _schema_cache.table_columns(conn, name)
    if cached is not None:
        return cached
    if not has_table(conn, name):
        return set()
    try:
        rows = conn.execute(f"PRAGMA table_info({name})").fetchall()
        return {str(row[1]) for row in rows}
    except Exception:
        return set()


def now_ms() -> int:
    """UTC epoch 毫秒（设计约定：时间一律 ``*_at_ms``）。"""
    return int(time.time() * 1000)


def dumps(value: Any) -> str:
    """稳定 JSON 序列化；不可序列化对象降级为 ``str``，整体失败返回 ``{}``。"""
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        return "{}"


def loads(text: str | bytes | None, default: Any = None) -> Any:
    """容错反序列化；空值 / 坏 JSON ⇒ ``default``。"""
    if not text:
        return default
    try:
        if isinstance(text, bytes):
            text = text.decode("utf-8", "replace")
        return json.loads(text)
    except Exception:
        return default


def close_quietly(conn: sqlite3.Connection | None) -> None:
    if conn is None:
        return
    try:
        conn.close()
    except Exception:
        pass
