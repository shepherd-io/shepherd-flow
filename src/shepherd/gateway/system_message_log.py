"""系统消息登记表 · System-message registry (message_id ⇒ 它是不是网关发出的).

背景 · Why
----------
出站通道（``_deliver_out`` ⇒ 投递层 ⇒ 人类）与注入通道（⇒ 模型）是两条独立通道：
**网关发给人类的消息默认不进模型**。唯一例外是**人类显式引用**那条系统消息
（裁定：不是「系统往模型里塞内容」，而是「人类把系统消息作为讨论对象带回模型」）。

要判「被引用的那条消息是不是系统消息」，必须在**发出去的时候**记下它的
``message_id`` —— 飞书回复事件只给 ``parent_id``，不给内容：

- 写入点：投递层（``DeliveryEngine.deliver`` 成功后）· 只有网关发出的消息才在表里
  （人类消息是入站，不经投递层，天然不会被登记）。
- 读取点：入站解析（``parent_id`` 存在 ∧ 在表里 ⇒ 走引用注入；否则按普通回复处理）。
- 有效期 / 容量：``TTL`` 过期即失效，行数超 ``MAX_ROWS`` 淘汰最旧 —— 表不无限增长。

失败一律静默 · Fail-silent
--------------------------
登记/查询失败**绝不影响**投递与消息处理（投递是主链路，登记是旁路）。

Design: 卡片 TASK-0020（引用注入）· 上游 TASK-0004（通道分离）
"""

from __future__ import annotations

import os
import sqlite3
import time
from typing import Iterable, Optional

#: 数据库路径覆盖（测试隔离用；缺省 = 运行时库，见 :func:`_db_path`）
ENV_DB_PATH = "SHEPHERD_SYSTEM_MESSAGE_DB_PATH"

#: 登记有效期（秒）· 超过即视为「不在表里」⇒ 降级为普通回复，不报错
TTL_SECONDS = 7 * 24 * 3600

#: 行数上限 · 超出淘汰最旧（配合 TTL，保证表有界）
MAX_ROWS = 5000

#: 原文片段上限（入库截断）· 只用于引用注入时展示「被引用的是什么」
SNIPPET_LIMIT = 1000

#: 清理节流（秒）· 同进程内最多这么频繁地做一次 TTL/容量清理
PRUNE_INTERVAL_SECONDS = 3600

_last_prune: float = 0.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS system_message_log (
    message_id TEXT PRIMARY KEY,
    chat_id    TEXT NOT NULL DEFAULT '',
    kind       TEXT NOT NULL DEFAULT '',
    snippet    TEXT NOT NULL DEFAULT '',
    sent_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_system_message_log_sent_at
    ON system_message_log(sent_at);
"""


def _db_path(db_path: Optional[str] = None) -> str:
    """解析登记库路径 · Resolve the registry DB path (argument > env > runtime DB)."""
    if db_path:
        return os.path.expanduser(db_path)
    override = os.environ.get(ENV_DB_PATH)
    if override:
        return os.path.expanduser(override)
    try:
        from shepherd.paths import get_runtime_db_path

        return get_runtime_db_path()
    except Exception:
        return os.path.expanduser("~/.shepherd/data/runtime.db")


def _connect(db_path: Optional[str] = None) -> sqlite3.Connection:
    """建连（自动建目录 + WAL）· Short-lived connection, WAL, auto-created dir."""
    path = _db_path(db_path)
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except Exception:
        pass
    return conn


def ensure_schema(db_path: Optional[str] = None) -> None:
    """建表（幂等）· Create the registry table if missing."""
    conn = _connect(db_path)
    try:
        conn.executescript(_SCHEMA)
        conn.commit()
    finally:
        conn.close()


def _snippet(text: str) -> str:
    text = (text or "").strip()
    if len(text) <= SNIPPET_LIMIT:
        return text
    return text[:SNIPPET_LIMIT] + "…"


def record_outbound(
    chat_id: str,
    message_ids: Iterable[str],
    *,
    kind: str = "",
    text: str = "",
    db_path: Optional[str] = None,
    now: Optional[float] = None,
) -> int:
    """登记网关发出的消息 · Tag gateway-sent messages.

    Args:
        chat_id: 目标会话（飞书 ``oc_…`` / ``ou_…``）。
        message_ids: 投递层返回的 ``message_id`` 列表（空的/假的直接忽略）。
        kind: 出站分层（``framework_event`` / ``tool_progress`` / ``response``）。
        text: 出站正文（入库截断到 :data:`SNIPPET_LIMIT`，引用注入时回显）。

    Returns:
        实际写入行数；任何异常都返回 0（旁路，绝不影响投递）。
    """
    ids = [m for m in (message_ids or []) if m]
    if not ids:
        return 0
    stamp = time.time() if now is None else float(now)
    snippet = _snippet(text)
    try:
        conn = _connect(db_path)
        try:
            conn.executescript(_SCHEMA)
            conn.executemany(
                "INSERT OR REPLACE INTO system_message_log"
                " (message_id, chat_id, kind, snippet, sent_at) VALUES (?, ?, ?, ?, ?)",
                [(mid, chat_id or "", kind or "", snippet, stamp) for mid in ids],
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        return 0
    try:
        prune(db_path=db_path, now=stamp)
    except Exception:
        pass
    return len(ids)


def lookup(
    message_id: str,
    *,
    db_path: Optional[str] = None,
    now: Optional[float] = None,
) -> Optional[dict]:
    """查登记记录（含过期判定）· Look up a tagged message (None if absent/expired)."""
    if not message_id:
        return None
    stamp = time.time() if now is None else float(now)
    try:
        conn = _connect(db_path)
        try:
            conn.executescript(_SCHEMA)
            row = conn.execute(
                "SELECT message_id, chat_id, kind, snippet, sent_at"
                " FROM system_message_log WHERE message_id = ?",
                (message_id,),
            ).fetchone()
        finally:
            conn.close()
    except Exception:
        return None
    if row is None:
        return None
    sent_at = float(row["sent_at"] or 0.0)
    if stamp - sent_at > TTL_SECONDS:
        # 过期 ⇒ 「不在表里」：调用方据此降级为普通回复（不报错）
        return None
    return {
        "message_id": row["message_id"],
        "chat_id": row["chat_id"],
        "kind": row["kind"],
        "snippet": row["snippet"],
        "sent_at": sent_at,
    }


def is_system_message(
    message_id: str,
    *,
    db_path: Optional[str] = None,
    now: Optional[float] = None,
) -> bool:
    """网关发出的消息？（未过期才算）· Was this message sent by the gateway?"""
    return lookup(message_id, db_path=db_path, now=now) is not None


def prune(
    *,
    db_path: Optional[str] = None,
    now: Optional[float] = None,
    force: bool = False,
) -> int:
    """清理过期行 + 容量淘汰（节流）· TTL + capacity pruning.

    Returns:
        删除的行数；异常返回 0。
    """
    global _last_prune
    stamp = time.time() if now is None else float(now)
    if not force and (stamp - _last_prune) < PRUNE_INTERVAL_SECONDS:
        return 0
    _last_prune = stamp
    cutoff = stamp - TTL_SECONDS
    try:
        conn = _connect(db_path)
        try:
            conn.executescript(_SCHEMA)
            deleted = conn.execute(
                "DELETE FROM system_message_log WHERE sent_at < ?", (cutoff,)
            ).rowcount or 0
            # 容量上限：保留最新 MAX_ROWS 行，其余淘汰
            deleted += conn.execute(
                "DELETE FROM system_message_log WHERE message_id IN ("
                "  SELECT message_id FROM system_message_log"
                "  ORDER BY sent_at DESC, rowid DESC LIMIT -1 OFFSET ?)",
                (MAX_ROWS,),
            ).rowcount or 0
            conn.commit()
        finally:
            conn.close()
        return deleted
    except Exception:
        return 0


def count(*, db_path: Optional[str] = None) -> int:
    """当前登记行数（运维/测试用）· Current row count."""
    try:
        conn = _connect(db_path)
        try:
            conn.executescript(_SCHEMA)
            return int(
                conn.execute("SELECT COUNT(*) AS n FROM system_message_log").fetchone()["n"]
            )
        finally:
            conn.close()
    except Exception:
        return 0
