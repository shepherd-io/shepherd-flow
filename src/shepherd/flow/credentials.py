"""API 凭据管理（**写侧**，管理员动作；对外接口层只读）。

依据：``docs/design/api-and-state-integrity.md`` §4.1 / §4.4，
``docs/design/account-identity.md`` §五（凭据 = 一机一把、只存哈希），
表结构见 ``migrations/025_api_keys.sql``。

为什么写侧必须单独一个模块：接口目录（``shepherd/api/``）**禁止出现写 SQL 字面量**
（设计 §3.2，CI 规则 ``grep -E "INSERT|UPDATE|DELETE" src/shepherd/api/`` 零命中）。
铸凭据天然要写库，所以它住在 ``flow/`` 这侧，由管理员/运维显式调用，
API 进程永远只读。

用法（运维侧）::

    from shepherd.flow import credentials

    conn = credentials.connect_for_write()
    token = credentials.mint_key(conn, uid="ABC...", aud="shepherd-kernel-api",
                                 label="ci-runner-1")
    credentials.revoke_key(conn, token)          # 或传 key_hash

🔴 明文只在 :func:`mint_key` 的返回值里出现一次：不落库、不写日志、不进事件。
"""

from __future__ import annotations

import secrets
import sqlite3
import time
from typing import Any

from shepherd.flow import _sqlite_guard as guard

#: 明文前缀：只为肉眼可辨与日志脱敏；**不参与**校验（校验只认整串哈希）。
API_KEY_PREFIX = "shepk_"

#: 默认受众：内核只读接口。服务端用 ``SHEPHERD_API_AUDIENCE`` 覆盖，两侧必须逐字相等。
AUDIENCE_KERNEL_API = "shepherd-kernel-api"

TABLE = "agent_keys"
STATUS_ACTIVE = "active"
STATUS_REVOKED = "revoked"


def hash_api_key(token: str) -> str:
    """明文 ⇒ ``key_hash``（**哈希定义的唯一真源**：铸与验都走这里）。"""
    import hashlib

    return hashlib.sha256(str(token or "").strip().encode("utf-8")).hexdigest()


def connect_for_write(path: str | None = None) -> sqlite3.Connection | None:
    """打开可写的 flow.db（管理动作专用）；库不存在 ⇒ ``None``（**不建库**）。"""
    conn = guard.connect_existing(path)
    if conn is None:
        return None
    return conn


def mint_key(
    conn: sqlite3.Connection,
    uid: str,
    *,
    aud: str = AUDIENCE_KERNEL_API,
    label: str = "",
    ttl_seconds: int | None = None,
    authz_epoch: int = 0,
    now_ms: int | None = None,
) -> str:
    """铸一把凭据，返回**明文**（只此一次）。

    Args:
        conn: 可写连接（事务边界归调用方：本函数只执行两条语句，不 commit）
        uid: 凭据所属主体 —— 它才是身份来源；token 文本里**不含** uid
        aud: 受众；API 侧按 ``SHEPHERD_API_AUDIENCE`` 精确比较
        label: 机器标识（一机一把）
        ttl_seconds: 有效秒数；``None`` = 不过期
        authz_epoch: 签发时的授权纪元（账号侧抬高后这把自动失效 ⇒ ``token_expired``）

    Raises:
        ValueError: uid / aud 为空，或 ttl 非法。
        sqlite3.IntegrityError: 极小概率的哈希碰撞（重试即可，绝不覆盖既有行）。
    """
    subject = str(uid or "").strip()
    audience = str(aud or "").strip()
    if not subject:
        raise ValueError("uid 不能为空（凭据必须指向一个主体）")
    if not audience:
        raise ValueError("aud 不能为空（受众必须与服务端精确匹配）")
    if ttl_seconds is not None and int(ttl_seconds) <= 0:
        raise ValueError("ttl_seconds 必须为正（不要用 0 表达『不过期』，请传 None）")

    token = API_KEY_PREFIX + secrets.token_urlsafe(32)
    created = int(now_ms if now_ms is not None else time.time() * 1000)
    expires = None if ttl_seconds is None else created + int(ttl_seconds) * 1000
    conn.execute(
        f"INSERT INTO {TABLE} (key_hash, uid, label, aud, status, authz_epoch,"
        " created_at_ms, expires_at_ms, revoked_at_ms)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)",
        (
            hash_api_key(token),
            subject,
            str(label or "").strip(),
            audience,
            STATUS_ACTIVE,
            int(authz_epoch or 0),
            created,
            expires,
        ),
    )
    return token


def revoke_key(
    conn: sqlite3.Connection,
    token_or_hash: str,
    *,
    now_ms: int | None = None,
) -> bool:
    """吊销一把凭据（只置状态 + 时间，**不删行** —— 审计要留痕）。"""
    raw = str(token_or_hash or "").strip()
    if not raw:
        return False
    digest = raw if len(raw) == 64 and all(c in "0123456789abcdef" for c in raw) else hash_api_key(raw)
    cursor = conn.execute(
        f"UPDATE {TABLE} SET status = ?, revoked_at_ms = ?"
        " WHERE key_hash = ? AND revoked_at_ms IS NULL",
        (STATUS_REVOKED, int(now_ms if now_ms is not None else time.time() * 1000), digest),
    )
    return cursor.rowcount > 0


def list_keys(conn: sqlite3.Connection, uid: str = "") -> list[dict[str, Any]]:
    """列凭据元数据（**没有**明文，也没有哈希 —— 哈希不是给人看的）。"""
    sql = (
        f"SELECT uid, label, aud, status, authz_epoch, created_at_ms,"
        f" expires_at_ms, revoked_at_ms FROM {TABLE}"
    )
    params: tuple[Any, ...] = ()
    if uid:
        sql += " WHERE uid = ?"
        params = (str(uid).strip(),)
    sql += " ORDER BY created_at_ms, uid"
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


__all__ = [
    "API_KEY_PREFIX",
    "AUDIENCE_KERNEL_API",
    "STATUS_ACTIVE",
    "STATUS_REVOKED",
    "TABLE",
    "connect_for_write",
    "hash_api_key",
    "list_keys",
    "mint_key",
    "revoke_key",
]
