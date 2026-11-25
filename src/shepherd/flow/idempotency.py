"""接口幂等（批 0 · 不接线）。

依据：``docs/design/api-and-state-integrity.md`` §6.3（作用域
``(subject_uid, method, path, key)``、TTL 24 小时）与 §10；
表结构见 ``docs/contracts/state-integrity-schema.sql`` 的 ``idempotency_keys``。

为什么必须有它：没有幂等的「原子领取」，在客户端超时重试下就是
**原子地领取两次**。同一幂等键重放 5 次只能产生一次副作用（设计 §14 验收项 2）。

作用域与冲突判据：

- 作用域 ``(subject_uid, method, path, key)`` —— 同一个 key 在不同主体间互不影响。
- 同 key 但 ``method`` / ``path`` / ``body_hash`` 任一不同 ⇒ ``idempotency_mismatch``。
  「同一个键装两个不同的请求」是客户端 bug，不能当成两次独立操作放过。
- TTL 用**服务端**时间算，不用客户端时间（跨机时钟漂移，设计 §7.1）。

批次 0 边界：``idempotency_keys`` 由批次 1 的迁移创建。表不存在时
:func:`begin` 返回 ``state="unavailable"``（**不抛**、也不假装成功），
由调用方决定是否降级放行；批 0 不接线，因此没有生产影响。
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from typing import Any

from shepherd.flow import _sqlite_guard as guard

TABLE = "idempotency_keys"
TTL_SECONDS = 24 * 60 * 60

STATE_STARTED = "started"          # 首次请求：继续执行业务
STATE_REPLAY = "replay"            # 已完成：直接回放上次响应
STATE_IN_PROGRESS = "in_progress"  # 首次请求仍在执行中
STATE_MISMATCH = "idempotency_mismatch"
STATE_INVALID = "invalid_argument"
STATE_UNAVAILABLE = "unavailable"

CODE_IN_PROGRESS = "idempotency_in_progress"
CODE_MISMATCH = "idempotency_mismatch"
CODE_INVALID = "invalid_argument"
CODE_UNAVAILABLE = "idempotency_unavailable"

HTTP_MISMATCH = 409
HTTP_IN_PROGRESS = 409
HTTP_INVALID = 400


@dataclass(frozen=True)
class IdempotencyOutcome:
    """``begin`` / ``lookup`` 的返回值。调用方按 ``state`` 分支。"""

    state: str
    code: str = ""
    http_status: int = 0
    status_code: int = 0
    response: Any = None
    expires_at_ms: int = 0

    def proceed(self) -> bool:
        """是否应继续执行业务（只有首次请求为真）。"""
        return self.state == STATE_STARTED

    def replayable(self) -> bool:
        return self.state == STATE_REPLAY

    @property
    def degraded(self) -> bool:
        return self.state == STATE_UNAVAILABLE


def hash_body(body: Any) -> str:
    """请求体的稳定摘要（sha256 hex）。

    dict/list 走**排序后的紧凑 JSON**，保证字段顺序不同不产生两个摘要；
    str 按 utf-8 编码；bytes 直接用。序列化失败退化为 ``repr`` 的摘要
    （宁可摘要不稳定，也不让幂等检查抛异常打断请求）。
    """
    if isinstance(body, bytes):
        raw = body
    elif isinstance(body, str):
        raw = body.encode("utf-8")
    elif body is None:
        raw = b""
    else:
        raw = guard.dumps(body).encode("utf-8")
        if raw == b"{}" and body not in ({}, [], ""):
            raw = repr(body).encode("utf-8", "replace")
    return hashlib.sha256(raw).hexdigest()


def _subject_uid(subject: Any) -> str:
    if subject is None:
        return ""
    if isinstance(subject, str):
        return subject.strip()
    return str(getattr(subject, "uid", "") or "").strip()


def _conn_or_none(conn: sqlite3.Connection | None) -> tuple[sqlite3.Connection | None, bool]:
    if conn is not None:
        return conn, False
    return guard.connect_existing(), True


def _row_to_outcome(row: sqlite3.Row) -> IdempotencyOutcome:
    status_code = int(row["status_code"] or 0)
    response = guard.loads(row["response_json"], None) if row["response_json"] else None
    return IdempotencyOutcome(
        state=STATE_REPLAY if status_code else STATE_IN_PROGRESS,
        code="" if status_code else CODE_IN_PROGRESS,
        http_status=status_code or HTTP_IN_PROGRESS,
        status_code=status_code,
        response=response,
        expires_at_ms=int(row["expires_at_ms"] or 0),
    )


def begin(
    key: str,
    subject: Any,
    method: str,
    path: str,
    body_hash: str,
    *,
    ttl_seconds: int = TTL_SECONDS,
    now_ms: int | None = None,
    conn: sqlite3.Connection | None = None,
) -> IdempotencyOutcome:
    """登记/检查幂等键。四种结果：``started`` / ``replay`` / ``in_progress`` /
    ``idempotency_mismatch``（另加 ``invalid_argument`` / ``unavailable`` 两种降级）。

    ``started`` 才表示「可以执行业务」；执行完必须调 :func:`finish` 写回响应，
    否则重试会一直看到 ``in_progress``。
    """
    key_s = str(key or "").strip()
    subject_uid = _subject_uid(subject)
    method_s = str(method or "").strip().upper()
    path_s = str(path or "").strip()
    hash_s = str(body_hash or "").strip()
    if not key_s or not subject_uid or not method_s or not path_s or not hash_s:
        return IdempotencyOutcome(STATE_INVALID, CODE_INVALID, HTTP_INVALID)

    conn, owned = _conn_or_none(conn)
    try:
        if conn is None or not guard.has_table(conn, TABLE):
            return IdempotencyOutcome(STATE_UNAVAILABLE, CODE_UNAVAILABLE, 503)

        now = int(now_ms if now_ms is not None else guard.now_ms())
        row = conn.execute(
            "SELECT method, path, body_hash, status_code, response_json, expires_at_ms "
            f"FROM {TABLE} WHERE key = ? AND subject_uid = ?",
            (key_s, subject_uid),
        ).fetchone()

        if row is not None and int(row["expires_at_ms"] or 0) > now:
            stored_method = str(row["method"] or "").upper()
            stored_path = str(row["path"] or "")
            stored_hash = str(row["body_hash"] or "")
            if stored_method != method_s or stored_path != path_s or stored_hash != hash_s:
                return IdempotencyOutcome(
                    STATE_MISMATCH, CODE_MISMATCH, HTTP_MISMATCH
                )
            outcome = _row_to_outcome(row)
            return outcome

        expires_at = now + max(1, int(ttl_seconds)) * 1000
        if row is None:
            conn.execute(
                f"INSERT INTO {TABLE} (key, subject_uid, method, path, body_hash, "
                "status_code, response_json, created_at_ms, expires_at_ms) "
                "VALUES (?,?,?,?,?,0,'',?,?)",
                (key_s, subject_uid, method_s, path_s, hash_s, now, expires_at),
            )
        else:
            # 过期即失效：TTL 到了就可以当作新请求重新占用这个键
            conn.execute(
                f"UPDATE {TABLE} SET method = ?, path = ?, body_hash = ?, status_code = 0, "
                "response_json = '', created_at_ms = ?, expires_at_ms = ? "
                "WHERE key = ? AND subject_uid = ?",
                (method_s, path_s, hash_s, now, expires_at, key_s, subject_uid),
            )
        if owned:
            conn.commit()
        return IdempotencyOutcome(STATE_STARTED, "", 0, 0, None, expires_at)
    except Exception:
        return IdempotencyOutcome(STATE_UNAVAILABLE, CODE_UNAVAILABLE, 503)
    finally:
        if owned:
            guard.close_quietly(conn)


def finish(
    key: str,
    status_code: int,
    response: Any = None,
    *,
    subject_uid: str = "",
    conn: sqlite3.Connection | None = None,
) -> bool:
    """写回首次请求的结果（状态码 + 响应体）。

    返回是否真的落到一行。``subject_uid`` 为空时按 ``key`` 更新（调用方
    应尽量传 —— 表主键是 ``(key, subject_uid)``）。
    """
    key_s = str(key or "").strip()
    if not key_s:
        return False
    try:
        code_int = int(status_code)
    except (TypeError, ValueError):
        return False

    conn, owned = _conn_or_none(conn)
    try:
        if conn is None or not guard.has_table(conn, TABLE):
            return False
        where = "key = ? AND status_code = 0"
        params: list[Any] = [code_int, guard.dumps(response), key_s]
        if subject_uid:
            where = "key = ? AND subject_uid = ? AND status_code = 0"
            params = [code_int, guard.dumps(response), key_s, str(subject_uid)]
        cursor = conn.execute(
            f"UPDATE {TABLE} SET status_code = ?, response_json = ? WHERE {where}",
            tuple(params),
        )
        if owned:
            conn.commit()
        return int(cursor.rowcount or 0) > 0
    except Exception:
        return False
    finally:
        if owned:
            guard.close_quietly(conn)


def lookup(
    key: str, *, subject_uid: str = "", conn: sqlite3.Connection | None = None
) -> IdempotencyOutcome | None:
    """只读查询。表不存在 / 无记录 ⇒ ``None``。"""
    key_s = str(key or "").strip()
    if not key_s:
        return None
    conn, owned = _conn_or_none(conn)
    try:
        if conn is None or not guard.has_table(conn, TABLE):
            return None
        sql = (
            "SELECT method, path, body_hash, status_code, response_json, expires_at_ms "
            f"FROM {TABLE} WHERE key = ?"
        )
        params: tuple[Any, ...] = (key_s,)
        if subject_uid:
            sql += " AND subject_uid = ?"
            params = (key_s, str(subject_uid))
        row = conn.execute(sql, params).fetchone()
        return None if row is None else _row_to_outcome(row)
    except Exception:
        return None
    finally:
        if owned:
            guard.close_quietly(conn)


def purge_expired(*, now_ms: int | None = None, conn: sqlite3.Connection | None = None) -> int:
    """清理过期行，返回删除条数。表不存在 ⇒ ``0``（不抛）。"""
    conn, owned = _conn_or_none(conn)
    try:
        if conn is None or not guard.has_table(conn, TABLE):
            return 0
        now = int(now_ms if now_ms is not None else guard.now_ms())
        cursor = conn.execute(f"DELETE FROM {TABLE} WHERE expires_at_ms <= ?", (now,))
        if owned:
            conn.commit()
        return int(cursor.rowcount or 0)
    except Exception:
        return 0
    finally:
        if owned:
            guard.close_quietly(conn)


__all__ = [
    "STATE_INVALID",
    "STATE_IN_PROGRESS",
    "STATE_MISMATCH",
    "STATE_REPLAY",
    "STATE_STARTED",
    "STATE_UNAVAILABLE",
    "TABLE",
    "TTL_SECONDS",
    "IdempotencyOutcome",
    "begin",
    "finish",
    "hash_body",
    "lookup",
    "purge_expired",
]
