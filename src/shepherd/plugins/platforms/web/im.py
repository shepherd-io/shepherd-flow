"""网页聊天 · 牧笛 1:1 会话（设计 §6 B2）。

定位：网页**不是又一个网关客户端**，而是牧笛的一个**人类客户端** ——
浏览器用 cookie 登录，出去说话时一律带**这个账号自己的** ``device_key``
（``web-secrets/<username>.json``）。牧笛按凭据认人，``sender_uid`` 因此
是登录者本人，而不是 admin、不是用户名。

浏览器侧接口（cookie 会话 + CSRF，由 ``server._auth_mw`` 统一守）：

- ``GET  /api/im/contacts``                     联系人 = 活着的智能体
- ``GET  /api/im/conversations/{peer_uid}``      打开联系人 ⇒ 会话 + 最近历史
- ``GET  /api/im/messages?conversation_id=&after_seq=&limit=``   增量拉
- ``POST /api/im/messages``                      ``{to, content, client_msg_id}``

对牧笛上游一律走 ``/api/v1/*``（B1 已交付）：``agents`` / ``conversations`` /
``conversations/{cid}/messages`` / ``messages``。鉴权用该用户的 device_key，
**没有凭据就 503**，不回落到进程级 ``FLUTE_TOKEN``。
"""

from __future__ import annotations

import json
import os
import uuid
from typing import Any

from aiohttp import ClientSession, ClientTimeout, web

from .auth import load_flute_credential

__all__ = [
    "UNBOUND_ERROR",
    "contact_view",
    "credential_for",
    "message_view",
    "pick_conversation",
    "register",
    "secrets_dir",
]

#: 牧笛地址（只读/发送都走它）；默认本机生产实例。
FLUTE_URL = os.environ.get("FLUTE_URL", "http://127.0.0.1:8765").rstrip("/")
#: 单次上游调用的超时（秒）。轮询是 3 秒一次，卡住的上游不该把页面拖死。
UPSTREAM_TIMEOUT = 5.0
#: 消息正文上限，与飞书侧一致（20k）。
MAX_MESSAGE_CHARS = 20000
#: 一条会话一次最多拉多少条历史。
DEFAULT_HISTORY_LIMIT = 80

UNBOUND_ERROR = "该账号未绑定牧笛身份（缺 device_key）"

# 人能发的类型：request（要对方办/回）、query（一问一答）、chat（纯通知，不触发回复）
_HUMAN_MSG_TYPES = frozenset({"request", "query", "chat"})


def secrets_dir() -> str:
    """凭据目录：显式 ``WEB_SECRETS_DIR``，否则 ``<data_dir>/web-secrets``。"""
    explicit = os.environ.get("WEB_SECRETS_DIR", "").strip()
    if explicit:
        return explicit
    from shepherd.paths import get_data_dir

    return os.path.join(get_data_dir(), "web-secrets")


def credential_for(user: Any) -> str:
    """这个登录用户的牧笛凭据（device_key）。没有 ⇒ 空串。"""
    username = str(getattr(user, "username", "") or "")
    if not username:
        return ""
    return load_flute_credential(secrets_dir(), username)


# ── 上游调用 ────────────────────────────────────────────


async def flute_call(
    method: str,
    path: str,
    *,
    token: str,
    body: dict | None = None,
    timeout: float = UPSTREAM_TIMEOUT,
) -> tuple[int, Any]:
    """调牧笛一次，返回 ``(status, payload)``。

    网络层失败 ⇒ ``(502, {"error": ...})`` —— 调用方只需要一个可判读的状态，
    不必到处写 try/except。**不打印凭据**：异常信息里只出现类型与地址。
    """
    url = f"{FLUTE_URL}{path}"
    headers = {"Authorization": f"Bearer {token}"}
    try:
        async with ClientSession(timeout=ClientTimeout(total=timeout)) as session:
            async with session.request(method, url, json=body, headers=headers) as resp:
                status = resp.status
                try:
                    payload: Any = await resp.json(content_type=None)
                except (ValueError, json.JSONDecodeError):
                    payload = await resp.text()
                return status, payload
    except Exception as exc:  # noqa: BLE001 - 上游不可达要变成可判读的 502
        return 502, {"error": f"牧笛不可达：{type(exc).__name__}: {exc}"}


def _upstream_error(status: int, payload: Any) -> web.Response:
    """把上游的失败如实转成一个可判读的响应（不吞、不伪装成成功）。"""
    if isinstance(payload, dict):
        detail = str(payload.get("error") or payload.get("message") or "").strip()
        code = payload.get("code")
    else:
        detail = str(payload or "").strip()
        code = None
    if status in (401, 403):
        # 上游不认这枚 device_key ⇒ 对使用者而言就是「没绑定」
        return web.json_response(
            {"ok": False, "error": UNBOUND_ERROR, "upstream_status": status},
            status=503,
        )
    out = {"ok": False, "error": detail or f"牧笛返回 {status}", "upstream_status": status}
    if code:
        out["upstream_code"] = code
    return web.json_response(out, status=status if 400 <= status < 600 else 502)


def _unbound() -> web.Response:
    return web.json_response({"ok": False, "error": UNBOUND_ERROR}, status=503)


def _need_user(request: web.Request) -> tuple[Any, str, web.Response | None]:
    """``(user, device_key, error_response)``：登录 + 凭据，两道都过才放行。"""
    user = request.get("user")
    if user is None:
        return None, "", web.json_response({"ok": False, "error": "未登录"}, status=401)
    token = credential_for(user)
    if not token:
        return user, "", _unbound()
    return user, token, None


# ── 形状转换 ────────────────────────────────────────────


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def contact_view(agent: dict) -> dict | None:
    """一条牧笛目录行 ⇒ 联系人。没有 uid 的存量行不列（无法建 1:1 会话）。"""
    if not isinstance(agent, dict):
        return None
    uid = str(agent.get("uid") or "").strip()
    if not uid:
        return None
    handle = str(agent.get("handle") or "").strip()
    name = str(agent.get("display_name") or "").strip()
    return {
        "uid": uid,
        "handle": handle,
        "display_name": name or handle or uid,
        "kind": str(agent.get("kind") or "agent"),
        "agent_id": str(agent.get("agent_id") or ""),
        "online": bool(agent.get("online")),
    }


def message_view(row: dict) -> dict:
    """一条牧笛消息 ⇒ 页面气泡需要的字段（uid 是身份，handle 只作显示）。"""
    return {
        "seq": _int(row.get("seq")),
        "msg_id": str(row.get("msg_id") or ""),
        "sender_uid": str(row.get("sender_uid") or ""),
        "sender_handle": str(row.get("sender_handle") or ""),
        "sender_kind": str(row.get("sender_kind") or ""),
        "msg_type": str(row.get("msg_type") or "chat"),
        "content": str(row.get("content") or ""),
        "created_at": str(row.get("created_at") or ""),
    }


def pick_conversation(conversations: Any, peer_uid: str) -> dict | None:
    """从「我的会话」里挑出与 ``peer_uid`` 的那一条（1:1 会话唯一）。"""
    if not isinstance(conversations, list):
        return None
    for item in conversations:
        if not isinstance(item, dict):
            continue
        peer = item.get("peer") or {}
        if str(peer.get("uid") or "") == peer_uid:
            return item
    return None


def _conversation_summary(conv: dict) -> dict:
    last = conv.get("last_message") or {}
    return {
        "conversation_id": str(conv.get("conversation_id") or ""),
        "peer_uid": str((conv.get("peer") or {}).get("uid") or ""),
        "last_seq": _int(conv.get("last_seq")),
        "last_at": str(conv.get("last_message_at") or ""),
        "last_text": str(last.get("content") or ""),
        "last_sender_uid": str(last.get("sender_uid") or ""),
    }


# ── 处理器 ──────────────────────────────────────────────


def _hidden_agents() -> set[str]:
    """``WEB_IM_AGENT_HIDDEN``：逗号分隔的 handle / uid / agent_id。

    联系人列表是「能聊的人」，不是「库里有几行账号」—— 测试机器人、占位账号
    不该出现在人的通讯录里。隐藏名单是**配置**，不是写死的名字。
    """
    raw = os.environ.get("WEB_IM_AGENT_HIDDEN", "")
    return {x.strip().lower() for x in raw.split(",") if x.strip()}


def agent_visible(agent: dict) -> bool:
    """这个账号该不该出现在联系人列表里。"""
    hidden = _hidden_agents()
    keys = {
        str(agent.get("handle") or "").lower(),
        str(agent.get("uid") or "").lower(),
        str(agent.get("agent_id") or "").lower(),
    }
    if keys & hidden:
        return False
    return bool(str(agent.get("display_name") or "").strip())


async def fetch_contacts(token: str) -> tuple[int, list[dict] | None, dict[str, dict]]:
    """联系人 + 「与每个联系人的会话摘要」。返回 ``(status, contacts, by_peer)``。

    失败时 ``contacts`` 为 ``None``，调用方用 :func:`_upstream_error` 把上游的
    状态如实转出去（``status`` 就是上游那个数）。
    """
    status, agents = await flute_call("GET", "/api/v1/agents", token=token)
    if status != 200 or not isinstance(agents, list):
        return status, None, {}

    contacts = [
        c for c in (contact_view(a) for a in agents if agent_visible(a)) if c
    ]

    # 最后一条消息：一次会话列表就够（不要每个联系人各拉一次）
    status, convs = await flute_call("GET", "/api/v1/conversations", token=token)
    by_peer: dict[str, dict] = {}
    if status == 200 and isinstance(convs, dict):
        for item in convs.get("conversations") or []:
            if isinstance(item, dict):
                summary = _conversation_summary(item)
                if summary["peer_uid"]:
                    by_peer[summary["peer_uid"]] = summary

    for c in contacts:
        summary = by_peer.get(c["uid"]) or {}
        c["conversation_id"] = summary.get("conversation_id", "")
        c["last_seq"] = summary.get("last_seq", 0)
        c["last_text"] = summary.get("last_text", "")
        c["last_at"] = summary.get("last_at", "")
    return status, contacts, by_peer


async def get_contacts(request: web.Request) -> web.Response:
    """联系人 = 牧笛里活着的智能体；附在线状态与最后一条消息。"""
    _user, token, error = _need_user(request)
    if error is not None:
        return error

    status, contacts, by_peer = await fetch_contacts(token)
    if contacts is None:
        return _upstream_error(status, {"error": ""})

    return web.json_response(
        {
            "ok": True,
            "count": len(contacts),
            "contacts": contacts,
            "conversations": list(by_peer.values()),
        },
        dumps=lambda o: json.dumps(o, ensure_ascii=False),
    )


def _peer_from_path(value: str) -> str:
    return str(value or "").strip()


async def open_conversation(request: web.Request) -> web.Response:
    """打开联系人：有没有都回一条会话的形状（没有就 ``conversation_id`` 为空）。

    设计写的是「GET conversations/{agent_uid}（没有就建）」。牧笛的会话 id 是
    发送时分配的服务端 id，网页不在本地造 id —— 所以这里只**找**：找到就连
    历史一起给，找不到就给空线程，第一次发送时由 ``POST /api/im/messages``
    建出来并把 ``conversation_id`` 带回来。
    """
    _user, token, error = _need_user(request)
    if error is not None:
        return error

    peer_uid = _peer_from_path(request.match_info.get("peer_uid", ""))
    if not peer_uid:
        return web.json_response({"ok": False, "error": "缺联系人 uid"}, status=400)

    limit = min(max(_int(request.query.get("limit"), DEFAULT_HISTORY_LIMIT), 1), 200)

    status, convs = await flute_call("GET", "/api/v1/conversations", token=token)
    if status != 200 or not isinstance(convs, dict):
        return _upstream_error(status, convs)

    conv = pick_conversation(convs.get("conversations"), peer_uid)
    if conv is None:
        return web.json_response(
            {
                "ok": True,
                "peer_uid": peer_uid,
                "conversation_id": "",
                "last_seq": 0,
                "messages": [],
            },
            dumps=lambda o: json.dumps(o, ensure_ascii=False),
        )

    summary = _conversation_summary(conv)
    cid = summary["conversation_id"]
    rows: list[dict] = []
    if cid:
        status, page = await flute_call(
            "GET",
            f"/api/v1/conversations/{cid}/messages?limit={limit}",
            token=token,
        )
        if status != 200 or not isinstance(page, dict):
            return _upstream_error(status, page)
        rows = [message_view(m) for m in (page.get("messages") or []) if isinstance(m, dict)]

    peer = conv.get("peer") or {}
    return web.json_response(
        {
            "ok": True,
            "peer_uid": peer_uid,
            "peer": contact_view({**peer, "kind": peer.get("kind") or "agent"}) or {},
            "conversation_id": cid,
            "last_seq": summary["last_seq"],
            "messages": rows,
        },
        dumps=lambda o: json.dumps(o, ensure_ascii=False),
    )


async def get_messages(request: web.Request) -> web.Response:
    """增量拉：``after_seq`` 之后的消息（页面可见时 3 秒一次，不全量重拉）。"""
    _user, token, error = _need_user(request)
    if error is not None:
        return error

    cid = str(request.query.get("conversation_id", "")).strip()
    if not cid:
        return web.json_response({"ok": False, "error": "缺 conversation_id"}, status=400)
    after_seq = max(_int(request.query.get("after_seq"), 0), 0)
    limit = min(max(_int(request.query.get("limit"), 50), 1), 200)

    status, page = await flute_call(
        "GET",
        f"/api/v1/conversations/{cid}/messages?after_seq={after_seq}&limit={limit}",
        token=token,
    )
    if status != 200 or not isinstance(page, dict):
        return _upstream_error(status, page)

    rows = [message_view(m) for m in (page.get("messages") or []) if isinstance(m, dict)]
    return web.json_response(
        {
            "ok": True,
            "conversation_id": cid,
            "after_seq": after_seq,
            "last_seq": _int(page.get("last_seq")),
            "has_more": bool(page.get("has_more")),
            "messages": rows,
        },
        dumps=lambda o: json.dumps(o, ensure_ascii=False),
    )


async def post_message(request: web.Request) -> web.Response:
    """发一条：``{to: <agent uid/handle>, content, client_msg_id?}``。

    ``client_msg_id`` 是页面的幂等键（重试不会发第二条）。缺了就现造一枚 ——
    宁可要一条能发出去的消息，也不要因为前端偷懒而 400。
    """
    _user, token, error = _need_user(request)
    if error is not None:
        return error

    try:
        body = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"ok": False, "error": "JSON 无效"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"ok": False, "error": "请求体必须是对象"}, status=400)

    to = str(body.get("to") or "").strip()
    content = str(body.get("content") or "")
    if not to:
        return web.json_response({"ok": False, "error": "to 必填（智能体 uid）"}, status=400)
    if not content.strip():
        return web.json_response({"ok": False, "error": "content 不能为空"}, status=400)
    if len(content) > MAX_MESSAGE_CHARS:
        return web.json_response({"ok": False, "error": "消息过长"}, status=413)

    client_msg_id = str(body.get("client_msg_id") or "").strip() or uuid.uuid4().hex
    # 网页默认 request：chat 是「通知/闲聊」，按协议**不触发回复**（`chat` 不参与状态机），
    # 一个要对话的窗口必须发 request（接收方纳入调度，回 feedback / deliver）。
    msg_type = str(body.get("msg_type") or "request").strip()
    if msg_type not in _HUMAN_MSG_TYPES:
        return web.json_response(
            {"ok": False, "error": f"msg_type 只能是 {'/'.join(sorted(_HUMAN_MSG_TYPES))}"},
            status=400,
        )
    payload: dict[str, Any] = {
        "to": to,
        "msg_type": msg_type,
        "content": content,
        "msg_id": client_msg_id,
    }
    conversation_id = str(body.get("conversation_id") or "").strip()
    if conversation_id:
        payload["conversation_id"] = conversation_id

    status, result = await flute_call(
        "POST", "/api/v1/messages", token=token, body=payload
    )
    if status not in (200, 201) or not isinstance(result, dict):
        return _upstream_error(status, result)

    message = {
        "seq": _int(result.get("seq")),
        "msg_id": str(result.get("msg_id") or client_msg_id),
        "sender_uid": str(result.get("sender_uid") or ""),
        "sender_handle": "",
        "sender_kind": "human",
        "msg_type": str(result.get("msg_type") or "chat"),
        "content": content,
        "created_at": str(result.get("created_at") or ""),
    }
    return web.json_response(
        {
            "ok": True,
            "duplicate": bool(result.get("duplicate")),
            "conversation_id": str(result.get("conversation_id") or conversation_id),
            "message": message,
        },
        status=201 if status == 201 else 200,
        dumps=lambda o: json.dumps(o, ensure_ascii=False),
    )


def register(app: web.Application) -> None:
    app.router.add_get("/api/im/contacts", get_contacts)
    app.router.add_get("/api/im/conversations/{peer_uid}", open_conversation)
    app.router.add_get("/api/im/messages", get_messages)
    app.router.add_post("/api/im/messages", post_message)
