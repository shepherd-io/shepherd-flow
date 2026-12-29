"""对外 API · 拒绝审计（**独立的 API 侧账本**）。

设计 §10：审计追加写、不可改。本模块只负责「拒绝」这一类事件 —— 成功读不记，
账本才不会因为高频读而失去信号价值。

账本里有两张表，生命周期不同：

- ``domain_events`` —— 身份 / 角色族的拒绝（``read.denied`` / ``write.denied``），
  与 flow.db 的 ``domain_events`` 同形，带 ``trg_de_no_update`` / ``trg_de_no_delete``
  两条触发器（**删不掉**）；写入走 :func:`shepherd.flow.events.append`；
- ``api_rejections`` —— 业务冲突 4xx 的拒绝（设计 §2.3）：同一个库、**另一张表**，
  **没有** delete 触发器（TTL / 行上限清理要靠 DELETE 才做得成），按
  ``occurred_at_ms`` / ``code`` / ``actor_uid`` / ``request_id`` 建过滤索引。
  写入走 :func:`insert_rejection`（进程内缓存连接 + schema 只初始化一次），
  清理走 :func:`prune_rejections`，读面走 :func:`list_rejections`。

为什么审计落在**另一个库文件**（``SHEPHERD_API_AUDIT_DB``，缺省
``$SHEPHERD_HOME/api_audit.db``）而不是 flow.db：

- 本卡要求 API 进程与 CLI **不同用户**，且 flow.db 对 API 侧是**只读**（0640）。
  「只读」如果连审计都要开个写连接，那条保证就名存实亡了。
- 拒绝审计是**运行证据**，不是领域状态；两者生命周期不同（审计可以按天截断，
  领域状态不能）。

把 ``SHEPHERD_API_AUDIT_DB`` 指向 flow.db 也能工作（事件进同一个账本），
但那时 API 进程必须有写权限 —— 部署侧二选一，默认选「分离」。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Mapping
from typing import Any

from shepherd.api import errors
from shepherd.api import reads
from shepherd.flow import events as event_store
from shepherd.flow import pagination
from shepherd.paths import get_data_dir

logger = logging.getLogger(__name__)

#: 审计库路径覆盖变量。
AUDIT_DB_ENV = "SHEPHERD_API_AUDIT_DB"
#: 缺省文件名（与 flow.db 同目录，但**不同文件**）。
AUDIT_DB_FILE = "api_audit.db"

#: 读侧拒绝的缺省 note（404 对外不泄露存在性，账本记真实原因）。
DEFAULT_DENIAL_NOTE = "对外 404 为不泄露存在性；审计记录真实拒绝原因"

#: 与迁移 023 的 ``domain_events`` 同形（含两条只增触发器）；``api_rejections``
#: 是同一库里的第二张表（**无** delete 触发器，才能做 TTL 清理）。
#:
#: ⚠️ 这里是 DDL，不是 DML：表结构必须有一处定义，
#: 否则 :func:`shepherd.flow.events.append` / :func:`insert_rejection` 无处落笔。
SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS domain_events (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        occurred_at_ms  INTEGER NOT NULL,
        actor_uid       TEXT NOT NULL DEFAULT '',
        actor_agent     TEXT NOT NULL DEFAULT '',
        on_behalf       TEXT NOT NULL DEFAULT '',
        action          TEXT NOT NULL,
        resource_type   TEXT NOT NULL,
        resource_id     TEXT NOT NULL,
        project_id      TEXT NOT NULL DEFAULT '',
        before_rev      INTEGER,
        after_rev       INTEGER,
        fence           INTEGER,
        request_id      TEXT NOT NULL DEFAULT '',
        idempotency_key TEXT NOT NULL DEFAULT '',
        payload_json    TEXT NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_de_resource ON domain_events(resource_type, resource_id, id)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_de_no_update
    BEFORE UPDATE ON domain_events
    BEGIN SELECT RAISE(ABORT, 'domain_events is append-only'); END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_de_no_delete
    BEFORE DELETE ON domain_events
    BEGIN SELECT RAISE(ABORT, 'domain_events is append-only'); END
    """,
    # ── 业务冲突 4xx 拒绝（设计 §2.3）：**可清理**，所以没有 delete 触发器 ──
    """
    CREATE TABLE IF NOT EXISTS api_rejections (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        occurred_at_ms  INTEGER NOT NULL,
        request_id      TEXT NOT NULL DEFAULT '',
        method          TEXT NOT NULL DEFAULT '',
        endpoint        TEXT NOT NULL DEFAULT '',
        operation       TEXT NOT NULL DEFAULT '',
        actor_uid       TEXT NOT NULL DEFAULT '',
        actor_agent     TEXT NOT NULL DEFAULT '',
        project_id      TEXT NOT NULL DEFAULT '',
        resource_type   TEXT NOT NULL DEFAULT '',
        resource_id     TEXT NOT NULL DEFAULT '',
        response_status INTEGER NOT NULL DEFAULT 0,
        code            TEXT NOT NULL DEFAULT '',
        level           TEXT NOT NULL DEFAULT '',
        details_json    TEXT NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_rej_project_time
        ON api_rejections(project_id, occurred_at_ms, id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_rej_request ON api_rejections(request_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_rej_code
        ON api_rejections(project_id, code, occurred_at_ms)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_rej_actor
        ON api_rejections(project_id, actor_uid, occurred_at_ms)
    """,
)

# ── 保留 / 清理口径（设计 §2.3）────────────────────────────────────────────

#: TTL 天数覆盖变量（默认 14，夹在 1–90）。
REJECTION_TTL_DAYS_ENV = "SHEPHERD_API_AUDIT_REJECTION_TTL_DAYS"
REJECTION_TTL_DAYS_DEFAULT = 14
REJECTION_TTL_DAYS_MIN = 1
REJECTION_TTL_DAYS_MAX = 90
#: 表行数上限（超了按 id 从旧到新删）。
REJECTION_MAX_ROWS = 100_000
#: 写入路径每 N 次顺带 prune 一次（摊销；显式清理走 CLI / prune_rejections）。
REJECTION_PRUNE_EVERY = 200
#: 读端点缺省回看窗口（天）。
REJECTION_READ_SINCE_DAYS = 7

#: ``details_json`` 只收**标量白名单**（设计 §2.7：不存请求体 / 凭据 / 响应体）。
REJECTION_DETAIL_KEYS: tuple[str, ...] = (
    "reason",
    "field",
    "expected_revision",
    "current_revision",
    "current_fence",
    "task_id",
    "issue_id",
    "allowed",
    "hint",
)
#: 序列化后的 ``details_json`` 上限（超了截断并加 ``truncated: true``）。
REJECTION_DETAILS_MAX_CHARS = 1024

_MS_PER_DAY = 86_400_000

_INSERT_REJECTION_SQL = (
    "INSERT INTO api_rejections ("
    "occurred_at_ms, request_id, method, endpoint, operation, actor_uid, actor_agent, "
    "project_id, resource_type, resource_id, response_status, code, level, details_json"
    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


# ── 连接与缓存 ─────────────────────────────────────────────────────────────


def audit_db_path() -> str:
    """审计库路径（调用期解析，测试可换）。"""
    override = os.environ.get(AUDIT_DB_ENV, "").strip()
    if override:
        return os.path.expanduser(override)
    return os.path.join(get_data_dir(), AUDIT_DB_FILE)


def _connect(path: str) -> sqlite3.Connection:
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, mode=0o750, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    for statement in SCHEMA_SQL:
        conn.execute(statement)
    conn.commit()
    try:
        os.chmod(path, 0o600)  # 审计里有 uid，不对全员可读
    except OSError:
        pass
    return conn


#: 进程内缓存：每个 resolved path **一个**连接（``check_same_thread=False`` + 锁），
#: schema 只初始化一次 —— 拒绝路径的同步写预算 ≤ 0.5 ms/次（设计 §2.8）。
_REJECTION_LOCK = threading.Lock()
_REJECTION_CONNS: dict[str, sqlite3.Connection] = {}
_REJECTION_WRITES: dict[str, int] = {}


def _rejection_connection(target: str) -> sqlite3.Connection:
    """取（必要时建）该 path 的缓存连接：只建一次连接、只跑一次 DDL。"""
    conn = _REJECTION_CONNS.get(target)
    if conn is not None:
        return conn
    directory = os.path.dirname(target)
    if directory:
        os.makedirs(directory, mode=0o750, exist_ok=True)
    conn = sqlite3.connect(target, timeout=5.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    for statement in SCHEMA_SQL:
        conn.execute(statement)
    conn.commit()
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    _REJECTION_CONNS[target] = conn
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


# ── 保留 / 清理 ────────────────────────────────────────────────────────────


def rejection_ttl_days() -> int:
    """TTL 天数（env 可配，夹在 1–90；非法值回落默认 14）。"""
    raw = os.environ.get(REJECTION_TTL_DAYS_ENV, "").strip()
    if not raw:
        return REJECTION_TTL_DAYS_DEFAULT
    try:
        value = int(raw)
    except ValueError:
        return REJECTION_TTL_DAYS_DEFAULT
    return max(REJECTION_TTL_DAYS_MIN, min(REJECTION_TTL_DAYS_MAX, value))


def _prune_on(
    conn: sqlite3.Connection,
    *,
    days: int | None = None,
    max_rows: int | None = None,
    now_ms: int | None = None,
) -> dict[str, int]:
    """在给定连接上执行一次清理：先按 TTL 删过期行，再按行上限删最旧的行。"""
    now = int(now_ms) if now_ms is not None else int(time.time() * 1000)
    ttl_days = rejection_ttl_days() if days is None else int(days)
    ttl_days = max(REJECTION_TTL_DAYS_MIN, min(REJECTION_TTL_DAYS_MAX, ttl_days))
    limit_rows = REJECTION_MAX_ROWS if max_rows is None else max(0, int(max_rows))
    cutoff = now - ttl_days * _MS_PER_DAY
    by_age = conn.execute(
        "DELETE FROM api_rejections WHERE occurred_at_ms < ?", (cutoff,)
    ).rowcount or 0
    total = int(conn.execute("SELECT COUNT(*) FROM api_rejections").fetchone()[0] or 0)
    excess = max(0, total - limit_rows)
    by_rows = 0
    if excess:
        by_rows = (
            conn.execute(
                "DELETE FROM api_rejections WHERE id IN ("
                "SELECT id FROM api_rejections ORDER BY id ASC LIMIT ?)",
                (excess,),
            ).rowcount
            or 0
        )
    conn.commit()
    return {
        "deleted_by_age": int(by_age),
        "deleted_by_rows": int(by_rows),
        "remaining": max(0, total - int(by_rows)),
    }


def prune_rejections(
    *,
    days: int | None = None,
    max_rows: int | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> dict[str, int]:
    """显式清理（CLI / 测试）：过 TTL 的行删掉，超 ``max_rows`` 的按 id 从旧到新删。

    Returns:
        ``{"deleted_by_age": n, "deleted_by_rows": m, "remaining": k}``；
        库或表不存在 ⇒ 全零（没有东西要清，不建空库）。
    """
    target = path or audit_db_path()
    empty = {"deleted_by_age": 0, "deleted_by_rows": 0, "remaining": 0}
    if not os.path.exists(target):
        return empty
    conn = sqlite3.connect(target, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        if not _table_exists(conn, "api_rejections"):
            return empty
        return _prune_on(conn, days=days, max_rows=max_rows, now_ms=now_ms)
    finally:
        conn.close()


# ── 写入 ───────────────────────────────────────────────────────────────────


def _scalar_detail(value: Any) -> Any:
    """白名单字段的取值只收标量（bool / int / float / str）；其余一律丢弃。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, str)):
        return value
    return None


def sanitize_rejection_details(details: Mapping[str, Any] | None) -> dict[str, Any]:
    """按白名单挑出标量详情（不进请求体 / 不存凭据）。"""
    picked: dict[str, Any] = {}
    source = details or {}
    for key in REJECTION_DETAIL_KEYS:
        if key not in source:
            continue
        value = _scalar_detail(source[key])
        if value is None:
            continue
        picked[key] = value
    return picked


def dumps_rejection_details(details: Mapping[str, Any] | None) -> str:
    """白名单详情 ⇒ JSON 文本；超过 1024 字符 ⇒ 截断并加 ``truncated: true``。"""
    picked = sanitize_rejection_details(details)
    text = json.dumps(picked, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(text) <= REJECTION_DETAILS_MAX_CHARS:
        return text
    truncated = dict(picked)
    marker = '"truncated":true'
    budget = REJECTION_DETAILS_MAX_CHARS - len(marker) - 1  # 逗号
    for _ in range(64):
        text = json.dumps(truncated, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if len(text) <= budget:
            break
        strings = [key for key, value in truncated.items() if isinstance(value, str) and value]
        if strings:
            longest = max(strings, key=lambda key: len(truncated[key]))
            truncated[longest] = truncated[longest][: len(truncated[longest]) // 2]
            continue
        if len(truncated) > 1:
            # 没有可截的字符串：丢一个最长的键（保留结构合法）
            drop = max(
                truncated,
                key=lambda key: len(json.dumps(truncated[key], ensure_ascii=False)),
            )
            truncated.pop(drop)
            continue
        break
    truncated["truncated"] = True
    text = json.dumps(truncated, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(text) > REJECTION_DETAILS_MAX_CHARS:
        return '{"truncated":true}'
    return text


def _rejection_row(
    *,
    occurred_at_ms: int,
    request_id: str,
    method: str,
    endpoint: str,
    operation: str,
    actor_uid: str,
    actor_agent: str,
    project_id: str,
    resource_type: str,
    resource_id: str,
    response_status: int,
    code: str,
    level: str,
    details: Mapping[str, Any] | None,
) -> tuple[Any, ...]:
    return (
        int(occurred_at_ms),
        str(request_id or ""),
        str(method or ""),
        str(endpoint or ""),
        str(operation or ""),
        str(actor_uid or ""),
        str(actor_agent or ""),
        str(project_id or ""),
        str(resource_type or ""),
        str(resource_id or ""),
        int(response_status or 0),
        str(code or ""),
        str(level or ""),
        dumps_rejection_details(details),
    )


def insert_rejection(
    *,
    occurred_at_ms: int | None = None,
    request_id: str = "",
    method: str = "",
    endpoint: str = "",
    operation: str = "",
    actor_uid: str = "",
    actor_agent: str = "",
    project_id: str = "",
    resource_type: str = "",
    resource_id: str = "",
    response_status: int = 0,
    code: str = "",
    level: str = "",
    details: Mapping[str, Any] | None = None,
    path: str | None = None,
) -> int | None:
    """记一条业务 4xx 拒绝；**永不抛**（审计失败不得把 409 变成 500）。

    复用进程内缓存连接（schema 只初始化一次）：1 条 INSERT + commit。
    每 :data:`REJECTION_PRUNE_EVERY` 次顺带 prune 一次（按 TTL + 行上限）。
    缓存连接失败 ⇒ 回落「新建连接写一次」（同 :func:`record_denial` 的老路），仍不抛。

    Returns:
        新行 id；写不进去（磁盘只读 / 无权限）⇒ ``None`` 且留 WARNING 日志。
    """
    target = path or audit_db_path()
    now = int(occurred_at_ms) if occurred_at_ms is not None else int(time.time() * 1000)
    row = _rejection_row(
        occurred_at_ms=now,
        request_id=request_id,
        method=method,
        endpoint=endpoint,
        operation=operation,
        actor_uid=actor_uid,
        actor_agent=actor_agent,
        project_id=project_id,
        resource_type=resource_type,
        resource_id=resource_id,
        response_status=response_status,
        code=code,
        level=level,
        details=details,
    )
    try:
        with _REJECTION_LOCK:
            conn = _rejection_connection(target)
            cursor = conn.execute(_INSERT_REJECTION_SQL, row)
            conn.commit()
            new_id = int(cursor.lastrowid or 0)
            writes = _REJECTION_WRITES.get(target, 0) + 1
            _REJECTION_WRITES[target] = writes
            if writes % REJECTION_PRUNE_EVERY == 0:
                try:
                    _prune_on(conn, now_ms=now)
                except Exception as exc:  # noqa: BLE001 - 清理失败不影响本条写入
                    logger.warning("[api][audit][WARN] 拒绝记录清理失败：%s", exc)
            return new_id
    except Exception as exc:  # noqa: BLE001 - 审计失败必须降级
        logger.warning("[api][audit][WARN] 拒绝记录未能落账（缓存连接）：%s", exc)
        _REJECTION_CONNS.pop(target, None)
    try:
        conn = _connect(target)
        try:
            cursor = conn.execute(_INSERT_REJECTION_SQL, row)
            conn.commit()
            return int(cursor.lastrowid or 0)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - 审计失败必须降级
        logger.warning("[api][audit][WARN] 拒绝记录未能落账：%s", exc)
        return None


# ── 读面（总账本，只读连接；与 domain_events 无关）─────────────────────────

#: 读面返回的列（``details_json`` 解析成 ``details`` 对象，不外泄原文键名）。
REJECTION_COLUMNS: tuple[str, ...] = (
    "id",
    "occurred_at_ms",
    "request_id",
    "method",
    "endpoint",
    "operation",
    "actor_uid",
    "actor_agent",
    "project_id",
    "resource_type",
    "resource_id",
    "response_status",
    "code",
    "level",
)


def _rejection_item(row: sqlite3.Row) -> dict[str, Any]:
    item = {name: row[name] for name in REJECTION_COLUMNS}
    try:
        parsed = json.loads(row["details_json"] or "{}")
    except (TypeError, ValueError):
        parsed = {}
    item["details"] = parsed if isinstance(parsed, dict) else {}
    return item


def _rejection_scope(
    *,
    project_id: str,
    since_ms: int,
    until_ms: int | None,
    code: str,
    actor_uid: str,
    resource_type: str,
    resource_id: str,
    request_id: str,
) -> str:
    parts = (
        project_id,
        str(since_ms),
        "" if until_ms is None else str(until_ms),
        code,
        actor_uid,
        resource_type,
        resource_id,
        request_id,
    )
    return "audit.rejections|" + "|".join(parts)


def list_rejections(
    *,
    project_id: str,
    since_ms: int = 0,
    until_ms: int | None = None,
    code: str = "",
    actor_uid: str = "",
    resource_type: str = "",
    resource_id: str = "",
    request_id: str = "",
    cursor: str = "",
    limit: Any = pagination.LIMIT_DEFAULT,
    secret: str | bytes | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    """项目内的业务拒绝（**只读**打开 ``api_audit.db``；不碰 flow.db）。

    ``occurred_at_ms DESC, id DESC`` + keyset 游标；库 / 表不存在 ⇒ 空页（不建库）。
    返回 ``{"items": [...], "next_cursor": str | None}``，item 是列 + ``details`` 对象。
    """
    target = path or audit_db_path()
    empty: dict[str, Any] = {"items": [], "next_cursor": None}
    if not os.path.exists(target):
        return empty
    scope = _rejection_scope(
        project_id=project_id,
        since_ms=since_ms,
        until_ms=until_ms,
        code=code,
        actor_uid=actor_uid,
        resource_type=resource_type,
        resource_id=resource_id,
        request_id=request_id,
    )
    keyset = reads.decode_keyset(cursor, scope=scope, secret=secret)
    page_size = pagination.clamp_limit(limit)
    where: list[str] = ["occurred_at_ms >= ?"]
    params: list[Any] = [int(since_ms)]
    if project_id:
        # ``project_id=""`` ⇒ 不过滤项目（CLI ``audit rejections list`` 全项目视角）；
        # HTTP 读面总是带路径里的项目 id，不会落到这一支。
        where.insert(0, "project_id = ?")
        params.insert(0, project_id)
    if until_ms is not None:
        where.append("occurred_at_ms <= ?")
        params.append(int(until_ms))
    for column, value in (
        ("code", code),
        ("actor_uid", actor_uid),
        ("resource_type", resource_type),
        ("resource_id", resource_id),
        ("request_id", request_id),
    ):
        if value:
            where.append(f"{column} = ?")
            params.append(value)
    if keyset:
        try:
            last_t, last_id = int(keyset[0]), int(keyset[1])
        except (TypeError, ValueError) as exc:
            raise errors.invalid_cursor("keyset_shape") from exc
        where.append("(occurred_at_ms < ? OR (occurred_at_ms = ? AND id < ?))")
        params.extend([last_t, last_t, last_id])
    sql = (
        "SELECT * FROM api_rejections WHERE "
        + " AND ".join(where)
        + " ORDER BY occurred_at_ms DESC, id DESC LIMIT ?"
    )
    params.append(page_size + 1)
    conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        if not _table_exists(conn, "api_rejections"):
            return empty
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    has_more = len(rows) > page_size
    kept = rows[:page_size]
    items = [_rejection_item(row) for row in kept]
    next_cursor = None
    if has_more and kept:
        last = kept[-1]
        next_cursor = pagination.encode_cursor(
            {"k": [int(last["occurred_at_ms"]), int(last["id"])], "s": scope},
            secret=secret,
        )
    return {"items": items, "next_cursor": next_cursor}


# ── 身份 / 角色族拒绝（domain_events，追加写，不可删）─────────────────────


def record_denial(
    *,
    action: str,
    resource_type: str,
    resource_id: str,
    actor_uid: str,
    project_id: str = "",
    request_id: str = "",
    code: str = "",
    endpoint: str = "",
    method: str = "GET",
    http_status: int = 404,
    audit_status: int = 403,
    level: str = "",
    note: str = "",
    path: str | None = None,
) -> int | None:
    """记一条身份 / 角色族拒绝事件；**永不抛**（审计失败不能把 404 变成 500）。

    ``note`` 由调用点按口径填（404 不泄露存在性 / 403 角色不足），缺省用读侧那句
    —— 账本要能自解释，读账的人不该去翻代码猜「这个 404 是哪一族」。

    Returns:
        新事件 id；写不进去（磁盘只读 / 无权限）⇒ ``None`` 且留 WARNING 日志。
    """
    payload: dict[str, Any] = {
        "code": code,
        "level": level,
        "method": method,
        "endpoint": endpoint,
        "response_status": int(http_status),
        "audit_status": int(audit_status),
        "note": note or DEFAULT_DENIAL_NOTE,
    }
    event = {
        "action": action,
        "resource_type": resource_type,
        "resource_id": resource_id,
        "actor_uid": actor_uid,
        "project_id": project_id,
        "request_id": request_id,
        "payload": payload,
    }
    target = path or audit_db_path()
    conn: sqlite3.Connection | None = None
    try:
        conn = _connect(target)
        event_id = event_store.append(event, conn=conn)
        conn.commit()
        return event_id
    except Exception as exc:  # noqa: BLE001 - 审计失败必须降级
        logger.warning("[api][audit][WARN] 拒绝事件未能落账：%s", exc)
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 - 关不上不影响响应
                pass


__all__ = [
    "AUDIT_DB_ENV",
    "AUDIT_DB_FILE",
    "DEFAULT_DENIAL_NOTE",
    "REJECTION_COLUMNS",
    "REJECTION_DETAILS_MAX_CHARS",
    "REJECTION_DETAIL_KEYS",
    "REJECTION_MAX_ROWS",
    "REJECTION_PRUNE_EVERY",
    "REJECTION_READ_SINCE_DAYS",
    "REJECTION_TTL_DAYS_DEFAULT",
    "REJECTION_TTL_DAYS_ENV",
    "REJECTION_TTL_DAYS_MAX",
    "REJECTION_TTL_DAYS_MIN",
    "SCHEMA_SQL",
    "audit_db_path",
    "dumps_rejection_details",
    "insert_rejection",
    "list_rejections",
    "prune_rejections",
    "record_denial",
    "rejection_ttl_days",
    "sanitize_rejection_details",
]
