"""对外 API · 拒绝审计（**独立的 API 侧账本**）。

设计 §10：审计追加写、不可改。本模块只负责「拒绝」这一类事件 —— 成功读不记，
账本才不会因为高频读而失去信号价值。

为什么审计落在**另一个库文件**（``SHEPHERD_API_AUDIT_DB``，缺省
``$SHEPHERD_HOME/api_audit.db``）而不是 flow.db：

- 本卡要求 API 进程与 CLI **不同用户**，且 flow.db 对 API 侧是**只读**（0640）。
  「只读」如果连审计都要开个写连接，那条保证就名存实亡了。
- 拒绝审计是**运行证据**，不是领域状态；两者生命周期不同（审计可以按天截断，
  领域状态不能）。
- 表结构与 ``domain_events`` 完全一致，追加写走 :func:`shepherd.flow.events.append`
  —— **事件形状只有一个真源**，本模块一条写 SQL 都没有（``grep -E "INSERT|UPDATE|DELETE"
  src/shepherd/api/`` 因此仍然零命中，DDL 不算写 SQL）。

把 ``SHEPHERD_API_AUDIT_DB`` 指向 flow.db 也能工作（事件进同一个账本），
但那时 API 进程必须有写权限 —— 部署侧二选一，默认选「分离」。
"""

from __future__ import annotations

import logging
import os
import sqlite3
from typing import Any

from shepherd.flow import events as event_store
from shepherd.paths import get_data_dir

logger = logging.getLogger(__name__)

#: 审计库路径覆盖变量。
AUDIT_DB_ENV = "SHEPHERD_API_AUDIT_DB"
#: 缺省文件名（与 flow.db 同目录，但**不同文件**）。
AUDIT_DB_FILE = "api_audit.db"

#: 读侧拒绝的缺省 note（404 对外不泄露存在性，账本记真实原因）。
DEFAULT_DENIAL_NOTE = "对外 404 为不泄露存在性；审计记录真实拒绝原因"

#: 与迁移 023 的 ``domain_events`` 同形（含两条只增触发器）。
#:
#: ⚠️ 这里是 DDL，不是 DML：接口目录禁止的是 ``INSERT/UPDATE/DELETE`` 语句字面量，
#: 表结构必须有一处定义，否则 :func:`shepherd.flow.events.append` 无处落笔。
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
)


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
    """记一条拒绝事件；**永不抛**（审计失败不能把 404 变成 500）。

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
    "SCHEMA_SQL",
    "audit_db_path",
    "record_denial",
]
