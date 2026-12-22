"""静态 schema introspection 缓存（进程内 · 只读 · 线程安全）。

为什么要缓存（#353）
    读接口**每请求一条只读连接**，``/ready`` 与认证读（``/v1/issues/{id}``）每次都对着
    同一份 schema 重跑 ``PRAGMA table_info`` / ``sqlite_master`` / 基线检测。schema 只在
    **迁移**（DDL）或**换库文件**时变 —— 它是静态事实，重复内省换来的是 CPU/GIL 争用：
    并发一高，吞吐不升反降。

缓存键
    ``(db_path, st_dev, st_ino, PRAGMA schema_version, 迁移账本指纹)``：

    - ``schema_version``：SQLite 每次 DDL 自增（同一连接、未提交也立刻可见），迁移即失效；
    - ``st_dev`` / ``st_ino``：认库文件本身 —— 换库（rename / 复制新库到同路径）即换 inode；
    - 迁移账本指纹：``schema_version`` 表里的版本号集合（账本推进也进键）。

    三者任一变化 ⇒ 指纹变了，旧 entry 自然不再被命中（有上限的 LRU，避免无界增长）。

不进缓存的
    **动态数据一律每次照旧查库**：凭据归属、门禁开关、行数/状态、就绪判定的业务投影。
    缓存只覆盖「schema 长什么样」这类静态事实，绝不缓存任何业务行 —— 所以
    ``agent_key_owner`` / ``warnings`` / ``readiness`` 的语义不会因缓存变旧或误报 ready。

线程安全
    - 全局表用一把 ``threading.Lock`` 保护，且**不跨 sqlite 查询持有**；
    - 同一指纹的构建用 per-key 锁串行化 ⇒ 并发冷启动不会 cache stampede（只构建一次）；
    - 每个 entry 自带 ``RLock`` 保护惰性列构建（同一张表并发只跑一次 ``PRAGMA table_info``）；
    - 取出的集合都是**副本**，调用方改不到缓存；
    - 每条连接在本线程记一份「路径/inode/账本」备忘，每次调用只重读一次
      ``PRAGMA schema_version`` 对账 ⇒ 连接跑过 DDL 立刻失效重算。

不可缓存的情形（返回 ``None``，调用方回退直接查询，行为与缓存前一致）
    - 内存库（``PRAGMA database_list`` 的 main 文件为空）；
    - 连接**处于事务中**（``in_transaction``）：未提交 DDL 回滚后会复用 schema cookie，
      缓存可能把「没生效的表」带出去 —— 直接不进缓存，宁可慢一点；
    - 假连接 / 读不到路径 / 文件已不可 stat / 库不可读。
"""

from __future__ import annotations

import os
import threading
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

#: 最多保留多少个 schema 指纹的 entry（每个 entry 只存表名 + 被问到的列名）。
_MAX_ENTRIES = 16

#: 一条线程最多惦记多少条连接的指纹备忘（有界，避免长期持有连接）。
_MAX_CONN_MEMO = 8

_LOCK = threading.Lock()
_ENTRIES: OrderedDict[tuple[Any, ...], _Surface] = OrderedDict()
_BUILDING: dict[tuple[Any, ...], threading.Lock] = {}
_TLS = threading.local()
_STATS = {"hits": 0, "misses": 0, "builds": 0}


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


class _Surface:
    """某个 schema 指纹下的静态事实：表名集合 + 惰性列名集合。"""

    __slots__ = ("_columns", "_lock", "_values", "fingerprint", "tables")

    def __init__(self, fingerprint: tuple[Any, ...], tables: frozenset[str]) -> None:
        self.fingerprint = fingerprint
        self.tables = tables
        self._columns: dict[str, frozenset[str]] = {}
        self._values: dict[Any, Any] = {}
        self._lock = threading.RLock()

    def has_table(self, name: str) -> bool:
        return name in self.tables

    def columns(self, conn, table: str) -> frozenset[str]:
        """该表的列名集合（``PRAGMA table_info`` 只跑一次；表不存在 ⇒ 空集）。"""
        cols = self._columns.get(table)
        if cols is not None:
            return cols
        with self._lock:
            cols = self._columns.get(table)
            if cols is not None:
                return cols
            if table not in self.tables:
                return frozenset()
            rows = conn.execute(f"PRAGMA table_info({_quote_ident(table)})").fetchall()
            cols = frozenset(str(row[1]) for row in rows)
            self._columns[table] = cols
            return cols

    def value(self, key: Any, builder: Callable[[], Any]) -> Any:
        """按 key 缓存一个由 ``builder`` 算出的静态值（并发只算一次）。"""
        with self._lock:
            if key in self._values:
                return self._values[key]
            result = builder()
            self._values[key] = result
            return result


# ── 指纹 ────────────────────────────────────────────────────────────────


def _conn_memo() -> dict[int, tuple[Any, ...]]:
    memo = getattr(_TLS, "memo", None)
    if memo is None:
        memo = _TLS.memo = {}
    return memo


def _main_path(conn) -> str:
    rows = conn.execute("PRAGMA database_list").fetchall()
    for row in rows:
        if str(row[1] or "") == "main":
            return str(row[2] or "")
    return ""


def _ledger_digest(conn) -> tuple[int, ...] | None:
    """迁移账本（``schema_version`` 表）里的版本号集合；表/列不存在 ⇒ ``None``。"""
    try:
        rows = conn.execute("SELECT version FROM schema_version").fetchall()
    except Exception:  # noqa: BLE001 - 表不存在/驱动报错都按「账本不可得」处理
        return None
    out: list[int] = []
    for row in rows:
        try:
            out.append(int(row[0]))
        except (TypeError, ValueError):
            continue
    return tuple(sorted(out))


def schema_fingerprint(conn) -> tuple[Any, ...] | None:
    """当前连接的 schema 指纹；不可缓存 ⇒ ``None``（调用方回退直接查询）。

    指纹 = ``(db_path, st_dev, st_ino, schema_version, 迁移账本指纹)``。
    路径/inode/账本按连接记一次备忘；**schema_version 每次重读**对账（DDL 后立刻失效）。
    """
    if conn is None:
        return None
    if getattr(conn, "in_transaction", False):
        return None
    memo = _conn_memo()
    key = id(conn)
    hit = memo.get(key)
    try:
        version = int(conn.execute("PRAGMA schema_version").fetchone()[0])
    except Exception:  # noqa: BLE001 - 假连接/坏连接 ⇒ 不可缓存
        memo.pop(key, None)
        return None
    if hit is not None and hit[0] is conn and hit[5] == version:
        return (hit[1], hit[2], hit[3], version, hit[4])
    try:
        path = _main_path(conn)
        if not path:
            memo.pop(key, None)
            return None
        st = os.stat(path)
        ledger = _ledger_digest(conn)
    except Exception:  # noqa: BLE001 - 路径/stat 失败（库被删）⇒ 不可缓存
        memo.pop(key, None)
        return None
    memo[key] = (conn, path, int(st.st_dev), int(st.st_ino), ledger, version)
    if len(memo) > _MAX_CONN_MEMO:
        for stale in list(memo)[: len(memo) - _MAX_CONN_MEMO]:
            memo.pop(stale, None)
    return (path, int(st.st_dev), int(st.st_ino), version, ledger)


# ── entry 存取 ──────────────────────────────────────────────────────────


def _surface_for(conn, fingerprint: tuple[Any, ...]) -> _Surface | None:
    """取（或构建）指纹对应的 entry；库不可读 ⇒ ``None``。"""
    with _LOCK:
        surface = _ENTRIES.get(fingerprint)
        if surface is not None:
            _ENTRIES.move_to_end(fingerprint)
            _STATS["hits"] += 1
            return surface
        build_lock = _BUILDING.get(fingerprint)
        if build_lock is None:
            build_lock = _BUILDING[fingerprint] = threading.Lock()
    with build_lock:
        with _LOCK:
            surface = _ENTRIES.get(fingerprint)
            if surface is not None:
                _ENTRIES.move_to_end(fingerprint)
                _STATS["hits"] += 1
                return surface
        try:
            rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            tables = frozenset(str(row[0]) for row in rows if row[0])
        except Exception:  # noqa: BLE001 - 读表清单失败 ⇒ 不可缓存
            with _LOCK:
                _BUILDING.pop(fingerprint, None)
            return None
        surface = _Surface(fingerprint, tables)
        with _LOCK:
            _ENTRIES[fingerprint] = surface
            while len(_ENTRIES) > _MAX_ENTRIES:
                _ENTRIES.popitem(last=False)
            _BUILDING.pop(fingerprint, None)
            _STATS["misses"] += 1
            _STATS["builds"] += 1
        return surface


# ── 对外 API（guard / api / schema_baseline 共用）────────────────────────


def table_names(conn) -> frozenset[str] | None:
    """当前连接对应库的全部表名；不可缓存 ⇒ ``None``。"""
    fingerprint = schema_fingerprint(conn)
    if fingerprint is None:
        return None
    surface = _surface_for(conn, fingerprint)
    if surface is None:
        return None
    return surface.tables


def has_table(conn, name: str) -> bool | None:
    """表是否存在（缓存）；不可缓存 ⇒ ``None``（调用方回退直接查询）。"""
    if not name:
        return None
    tables = table_names(conn)
    if tables is None:
        return None
    return name in tables


def table_columns(conn, table: str) -> set[str] | None:
    """表的列名集合副本（缓存）；不可缓存 ⇒ ``None``。"""
    if not table:
        return None
    fingerprint = schema_fingerprint(conn)
    if fingerprint is None:
        return None
    surface = _surface_for(conn, fingerprint)
    if surface is None:
        return None
    try:
        return set(surface.columns(conn, table))
    except Exception:  # noqa: BLE001 - PRAGMA table_info 失败 ⇒ 不可缓存
        return None


def cached_value(conn, bucket: Any, key: Any, builder: Callable[[], Any]) -> Any:
    """按「当前连接指纹 + bucket/key」缓存 ``builder`` 的静态结果；不可缓存 ⇒ 现算。"""
    fingerprint = schema_fingerprint(conn)
    if fingerprint is None:
        return builder()
    surface = _surface_for(conn, fingerprint)
    if surface is None:
        return builder()
    return surface.value((bucket, key), builder)


def clear_cache() -> None:
    """清空进程内缓存（测试用；生产无需调用 —— 指纹变化即失效）。"""
    with _LOCK:
        _ENTRIES.clear()
        _BUILDING.clear()
    memo = getattr(_TLS, "memo", None)
    if isinstance(memo, dict):
        memo.clear()


def cache_stats() -> dict[str, int]:
    """命中/未命中/构建计数（测试与观测用）。"""
    with _LOCK:
        return dict(_STATS)


__all__ = [
    "cache_stats",
    "cached_value",
    "clear_cache",
    "has_table",
    "schema_fingerprint",
    "table_columns",
    "table_names",
]
