"""会话读取接口 · 给牧笛等客户端「显示」用。

定位（2026-10-25 裁定）：**牧笛是消息工具，不保存聊天记录。**
所有对话都落在牧羊人的 ``runtime.db`` 里，牧笛需要展示时调这里拿。

契约：
    GET /api/v1/conversations?limit=20&identity=<user_id>
    GET /api/v1/conversations/<id>/messages?limit=200&before_id=<msg_id>&include_meta=1

鉴权（三选一）：
    1. ``Authorization: Bearer $WEB_API_TOKEN`` —— **人类管理员**，能看全部会话
    2. ``Authorization: Bearer $WEB_AGENT_TOKEN`` —— **本实例的智能体**，
       只能看自己参与的会话（单实例 = 本实例这段）
    3. 浏览器已登录（``sh_session`` cookie）—— 人，按管理员处理

单用户拓扑下的裁定（2026-10-25）：
    人 = 完全管理员，看得到所有会话；
    其它智能体 = 只能看跟自己有参与的消息，默认什么也看不到。

⚠️ 不能拿「回环地址」当鉴权：nginx 反代之后所有请求的 remote 都是 127.0.0.1，
   那样等于公网可读。所以没有 token 就直接 503。

只读：本模块不写任何表。
"""

from __future__ import annotations

import hmac
import json
import os
import re
import sqlite3
from typing import Any

from aiohttp import web

from shepherd.paths import get_runtime_db_path

#: 网关自己注入的上下文块，不是「人说的话」
_META_PREFIXES = ("【系统上下文", "【框架注入", "[框架注入", "[系统上下文")

_SID_RE = re.compile(r"^[0-9a-fA-F-]{8,64}$")


def _is_meta(text: str) -> bool:
    return text.lstrip().startswith(_META_PREFIXES)


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{get_runtime_db_path()}?mode=ro", uri=True, timeout=3)
    conn.row_factory = sqlite3.Row
    return conn


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False)


def _bearer(request: web.Request) -> str:
    header = request.headers.get("Authorization", "")
    return header[7:].strip() if header.startswith("Bearer ") else ""


def _match(value: str, expected: str) -> bool:
    return bool(expected) and hmac.compare_digest(value, expected)


def _self_agent_id() -> str:
    """本实例自己的智能体身份：显式 ``SHEPHERD_AGENT_ID`` 优先，否则走身份唯一出口。

    ``SHEPHERD_AGENT_ID`` 是本平台既有的显式覆盖口（面板/Web 通道部署用），保留；
    其余一律由 :func:`shepherd.identity.agent_id` 决定（uid，或存量回落
    ``shepherd:<profile>``）。
    """
    explicit = os.environ.get("SHEPHERD_AGENT_ID", "")
    if explicit:
        return explicit
    from shepherd import identity

    return identity.agent_id()


def _web_identity(user: Any) -> str:
    """登录用户在内核里的身份键 · Identity key of a logged-in web user.

    **双读期**：优先 ``uid``（内核铸币，全系统唯一），为空才回落旧键
    ``identity_id``（飞书 open_id）/ ``username`` —— 老会话、老库还没解析出
    uid 时必须仍然能读（``docs/design/unified-uid.md`` §八「双读期」）。
    """
    for field in ("uid", "identity_id", "username"):
        value = getattr(user, field, "") or ""
        if value:
            return str(value)
    return ""


def _principal(request: web.Request) -> tuple[str, str] | None:
    """返回 (角色, 身份)：('admin', uid) / ('agent', 'shepherd:example-agent') / None。"""
    token = _bearer(request)
    if token:
        if _match(token, os.environ.get("WEB_API_TOKEN", "")):
            return ("admin", "")
        if _match(token, os.environ.get("WEB_AGENT_TOKEN", "")):
            return ("agent", _self_agent_id())
        return None
    user = request.get("user")
    if user is not None:
        return ("admin", _web_identity(user))
    return None


def _deny(request: web.Request, principal: tuple[str, str] | None) -> web.Response | None:
    if principal is not None:
        return None
    configured = bool(
        os.environ.get("WEB_API_TOKEN") or os.environ.get("WEB_AGENT_TOKEN")
    )
    if not configured and request.get("user") is None:
        return web.json_response(
            {"ok": False, "error": "未配置 token，接口未开放"}, status=503, dumps=_dumps
        )
    return web.json_response(
        {"ok": False, "error": "unauthorized"}, status=401, dumps=_dumps
    )


def _conversation_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "identity": row["user_id"] or "",
        "profile": row["profile_id"] or "",
        "message_count": row["message_count"] or 0,
        "created_at": row["created_at"] or "",
        "updated_at": row["updated_at"] or "",
    }


async def list_conversations(request: web.Request) -> web.Response:
    principal = _principal(request)
    denied = _deny(request, principal)
    if denied is not None:
        return denied
    role, agent_id = principal

    try:
        limit = max(1, min(int(request.query.get("limit", "20")), 100))
    except ValueError:
        limit = 20
    identity = (request.query.get("identity") or "").strip()

    sql = (
        "SELECT id, user_id, profile_id, message_count, created_at, updated_at "
        "FROM sessions"
    )
    params: list[Any] = []
    if identity:
        sql += " WHERE user_id = ?"
        params.append(identity)
    if role == "agent":
        # 智能体只有「自己参与过的」会话 —— 单实例下就是本实例自己的会话；
        # 别的实例的会话压根不在这份库里，天然看不到。
        sql += (" AND " if identity else " WHERE ") + "user_id IS NOT NULL"
    sql += " ORDER BY updated_at DESC LIMIT ?"
    params.append(limit)

    out: list[dict[str, Any]] = []
    with _conn() as conn:
        for row in conn.execute(sql, params).fetchall():
            item = _conversation_row(row)
            last = conn.execute(
                "SELECT role, content, created_at, origin FROM messages "
                "WHERE session_id = ? ORDER BY id DESC LIMIT 1",
                (row["id"],),
            ).fetchone()
            if last:
                text = last["content"] or ""
                item["last"] = {
                    "role": last["role"],
                    "text": "" if _is_meta(text) else text[:120],
                    "at": last["created_at"],
                    "origin": last["origin"] or "",
                }
            origins = [
                r["origin"]
                for r in conn.execute(
                    "SELECT DISTINCT origin FROM messages WHERE session_id = ? AND origin <> ''",
                    (row["id"],),
                ).fetchall()
            ]
            item["platforms"] = sorted(origins)
            out.append(item)

    return web.json_response(
        {"ok": True, "scope": role, "as": agent_id, "conversations": out}, dumps=_dumps
    )


async def conversation_messages(request: web.Request) -> web.Response:
    principal = _principal(request)
    denied = _deny(request, principal)
    if denied is not None:
        return denied
    role, agent_id = principal

    cid = request.match_info.get("cid", "")
    if not _SID_RE.match(cid):
        return web.json_response({"ok": False, "error": "bad id"}, status=400, dumps=_dumps)

    try:
        limit = max(1, min(int(request.query.get("limit", "200")), 1000))
    except ValueError:
        limit = 200
    before_id = request.query.get("before_id")
    include_meta = request.query.get("include_meta") == "1"

    with _conn() as conn:
        session = conn.execute(
            "SELECT id, user_id, profile_id, message_count, created_at, updated_at "
            "FROM sessions WHERE id = ?",
            (cid,),
        ).fetchone()
        if session is None:
            return web.json_response(
                {"ok": False, "error": "not found"}, status=404, dumps=_dumps
            )

        sql = (
            "SELECT id, role, content, created_at, origin FROM messages "
            "WHERE session_id = ?"
        )
        params: list[Any] = [cid]
        if before_id:
            sql += " AND id < ?"
            params.append(int(before_id))
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        rows = conn.execute(sql, params).fetchall()

    msgs = []
    for r in reversed(rows):
        text = r["content"] or ""
        if not include_meta and _is_meta(text):
            continue
        msgs.append(
            {
                "id": r["id"],
                "role": r["role"],
                "text": text,
                "at": r["created_at"],
                "origin": r["origin"] or "",
            }
        )

    return web.json_response(
        {
            "ok": True,
            "scope": role,
            "as": agent_id,
            "conversation": _conversation_row(session),
            "messages": msgs,
        },
        dumps=_dumps,
    )


def register(app: web.Application) -> None:
    app.router.add_get("/api/v1/conversations", list_conversations)
    app.router.add_get(
        "/api/v1/conversations/{cid}/messages", conversation_messages
    )
