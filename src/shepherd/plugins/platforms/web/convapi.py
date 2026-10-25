"""会话读取接口 · 给牧笛等客户端「显示」用。

定位（2026-10-25 裁定）：**牧笛是消息工具，不保存聊天记录。**
所有对话都落在牧羊人的 ``runtime.db`` 里，牧笛需要展示时调这里拿。

契约：
    GET /api/v1/conversations?limit=20&identity=<user_id>
    GET /api/v1/conversations/<id>/messages?limit=200&before_id=<msg_id>&include_meta=1

鉴权（二选一）：
    1. ``Authorization: Bearer $WEB_API_TOKEN`` —— 给牧笛这类服务用
    2. 浏览器已登录（``sh_session`` cookie）—— 给网页自己用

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


def _token_ok(request: web.Request) -> bool:
    token = os.environ.get("WEB_API_TOKEN", "")
    if not token:
        return False
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return False
    return hmac.compare_digest(header[7:].strip(), token)


def _authorized(request: web.Request) -> bool:
    return _token_ok(request) or request.get("user") is not None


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
    if not os.environ.get("WEB_API_TOKEN") and request.get("user") is None:
        return web.json_response(
            {"ok": False, "error": "未配置 WEB_API_TOKEN，接口未开放"}, status=503, dumps=_dumps
        )
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401, dumps=_dumps)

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

    return web.json_response({"ok": True, "conversations": out}, dumps=_dumps)


async def conversation_messages(request: web.Request) -> web.Response:
    if not os.environ.get("WEB_API_TOKEN") and request.get("user") is None:
        return web.json_response(
            {"ok": False, "error": "未配置 WEB_API_TOKEN，接口未开放"}, status=503, dumps=_dumps
        )
    if not _authorized(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401, dumps=_dumps)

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
        {"ok": True, "conversation": _conversation_row(session), "messages": msgs},
        dumps=_dumps,
    )


def register(app: web.Application) -> None:
    app.router.add_get("/api/v1/conversations", list_conversations)
    app.router.add_get(
        "/api/v1/conversations/{cid}/messages", conversation_messages
    )
