"""网页聊天 · 牧笛 1:1 会话（设计 §6 B2）。

定位：网页**不是又一个网关客户端**，而是牧笛的一个**人类客户端** ——
浏览器用 cookie 登录，出去说话时一律带**这个账号自己的** ``device_key``
（``web-secrets/<username>.json``）。牧笛按凭据认人，``sender_uid`` 因此
是登录者本人，而不是 admin、不是用户名。

浏览器侧接口（cookie 会话 + CSRF，由 ``server._auth_mw`` 统一守）：

- ``GET  /api/im/contacts``                     联系人 = 活着的智能体
- ``GET  /api/im/conversations/{peer_uid}``      打开联系人 ⇒ 会话 + 最近 20 条历史
- ``GET  /api/im/messages?conversation_id=&after_seq=&limit=``   增量拉（补新）
- ``GET  /api/im/messages?conversation_id=&before_seq=&limit=``  上滑翻旧
- ``POST /api/im/receipts``                      ``{conversation_id, seq}`` 已读回执
- ``POST /api/im/messages``                      ``{to, content, client_msg_id}``
- ``GET  /api/im/events?conversation_id=&after_id=&limit=``     事件账本增量读
- ``GET  /api/im/stream?conversation_id=&after_id=``            事件流（SSE 透传）

对牧笛上游一律走 ``/api/v1/*``（B1 已交付）：``agents`` / ``conversations`` /
``conversations/{cid}/messages`` / ``messages`` / ``conversations/{cid}/events`` /
``conversations/{cid}/stream``。鉴权用该用户的 device_key，**没有凭据就 503**，
不回落到进程级 ``FLUTE_TOKEN``。
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from typing import Any
from urllib.parse import quote

from aiohttp import ClientSession, ClientTimeout, web

from .auth import load_flute_credential

__all__ = [
    "UNBOUND_ERROR",
    "contact_view",
    "credential_for",
    "events",
    "message_view",
    "pick_conversation",
    "register",
    "secrets_dir",
    "stream_events",
]

#: 牧笛地址（只读/发送都走它）；默认本机生产实例。
FLUTE_URL = os.environ.get("FLUTE_URL", "http://127.0.0.1:8765").rstrip("/")
#: 单次上游调用的超时（秒）。轮询是 3 秒一次，卡住的上游不该把页面拖死。
UPSTREAM_TIMEOUT = 5.0
#: 消息正文上限，与飞书侧一致（20k）。
MAX_MESSAGE_CHARS = 20000
#: 一条会话首屏多少条历史（设计 §14：够填满一屏半，打开即到底）。
#: 翻旧靠 ``before_seq`` 再取 20 条 —— 绝不一次拉全量。
DEFAULT_HISTORY_LIMIT = 20
#: 事件账本一页多少条（牧笛 MAX_LIMIT 也是 500，这里留默认 200）。
DEFAULT_EVENT_LIMIT = 200
#: 事件流是长连接：只限制**建连**，读不能设总超时（否则 5s 就被我们自己掐掉）。
STREAM_CONNECT_TIMEOUT = 10.0
#: 客户端断开的探测间隔（秒）。上游 15s 一个 ``: ping``，只靠写失败兜底太慢。
STREAM_DISCONNECT_PROBE = 1.0

#: app 上的关停信号键（SSE 长连接在 shutdown 时立刻收尾）
STREAM_STOP_KEY = "im_stream_stop"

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

    def _reactions(value: Any) -> list[dict]:
        """表情聚合原样透传：``[{emoji, count, mine, system}]``（设计 §7.3）。

        壳不认识表情也不该丢它们 —— 旧页面忽略这个字段即可（向前兼容）。
        """
        if not isinstance(value, list):
            return []
        return [item for item in value if isinstance(item, dict)]

    return {
        "id": _int(row.get("id")),
        "seq": _int(row.get("seq")),
        "msg_id": str(row.get("msg_id") or ""),
        "sender_uid": str(row.get("sender_uid") or ""),
        "sender_handle": str(row.get("sender_handle") or ""),
        "sender_kind": str(row.get("sender_kind") or ""),
        "msg_type": str(row.get("msg_type") or "chat"),
        "content": str(row.get("content") or ""),
        "created_at": str(row.get("created_at") or ""),
        "reactions": _reactions(row.get("reactions")),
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
                "last_read_seq": 0,
                "has_more": False,
                "messages": [],
            },
            dumps=lambda o: json.dumps(o, ensure_ascii=False),
        )

    summary = _conversation_summary(conv)
    cid = summary["conversation_id"]
    last_seq = summary["last_seq"]
    # 已读到哪：账号级回执里的 read_seq（网页是这个账号唯一的读回执写入方，
    # 所以它就是「这台设备的读游标」；从没读过就是 0）。页面拿它画未读分隔线。
    last_read_seq = max(_int(conv.get("read_seq")), 0)
    rows: list[dict] = []
    has_more = False
    if cid and last_seq > 0:
        # 首屏要的是**最近** limit 条：`before_seq=last_seq+1` 一步到位
        # （牧笛倒序取一页再翻回升序），不再像以前那样从头翻到底再截尾。
        status, page = await flute_call(
            "GET",
            f"/api/v1/conversations/{cid}/messages"
            f"?before_seq={last_seq + 1}&limit={limit}",
            token=token,
        )
        if status != 200 or not isinstance(page, dict):
            return _upstream_error(status, page)
        rows = [message_view(m) for m in (page.get("messages") or [])
                if isinstance(m, dict)]
        has_more = bool(page.get("has_more"))

    peer = conv.get("peer") or {}
    return web.json_response(
        {
            "ok": True,
            "peer_uid": peer_uid,
            "peer": contact_view({**peer, "kind": peer.get("kind") or "agent"}) or {},
            "conversation_id": cid,
            "last_seq": last_seq,
            "last_read_seq": last_read_seq,
            "has_more": has_more,
            "messages": rows,
        },
        dumps=lambda o: json.dumps(o, ensure_ascii=False),
    )


def _seq_cursor(value: Any, name: str) -> "int | None":
    """``after_seq`` / ``before_seq`` 解析：缺省 ``None``（= 没给这个方向）。

    非法 ⇒ ``ValueError``（由调用方翻成 400）。**不把脏游标当 0** —— 那会让
    「翻旧」悄悄退化成「从头补新」，页面看到的是彻底无关的一页。
    """
    if value is None or value == "":
        return None
    try:
        cursor = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 必须是非负整数，收到 {value!r}")
    if cursor < 0:
        raise ValueError(f"{name} 必须是非负整数，收到 {value!r}")
    return cursor


async def get_messages(request: web.Request) -> web.Response:
    """增量拉：``after_seq`` 之后的消息（页面可见时 3 秒一次，不全量重拉）。

    上滑翻旧走同一个入口的另一个方向：``before_seq``（当前最旧一条的 seq）。
    两个游标互斥 —— 同时给就 400，与牧笛同一口径。
    """
    _user, token, error = _need_user(request)
    if error is not None:
        return error

    cid = str(request.query.get("conversation_id", "")).strip()
    if not cid:
        return web.json_response({"ok": False, "error": "缺 conversation_id"}, status=400)
    try:
        after_seq = _seq_cursor(request.query.get("after_seq"), "after_seq")
        before_seq = _seq_cursor(request.query.get("before_seq"), "before_seq")
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    if after_seq is not None and before_seq is not None:
        return web.json_response(
            {"ok": False, "error": "after_seq 与 before_seq 互斥，只能给一个"}, status=400
        )
    limit = min(max(_int(request.query.get("limit"), 50), 1), 200)

    upstream = f"/api/v1/conversations/{quote(cid, safe='')}/messages"
    after_cursor = after_seq or 0
    if before_seq is not None:
        upstream += f"?before_seq={before_seq}&limit={limit}"
    else:
        upstream += f"?after_seq={after_cursor}&limit={limit}"

    status, page = await flute_call("GET", upstream, token=token)
    if status != 200 or not isinstance(page, dict):
        return _upstream_error(status, page)

    rows = [message_view(m) for m in (page.get("messages") or []) if isinstance(m, dict)]
    return web.json_response(
        {
            "ok": True,
            "conversation_id": cid,
            "after_seq": _int(page.get("after_seq"), after_cursor),
            "before_seq": _int(page.get("before_seq"), 0),
            "last_seq": _int(page.get("last_seq")),
            "has_more": bool(page.get("has_more")),
            "messages": rows,
        },
        dumps=lambda o: json.dumps(o, ensure_ascii=False),
    )


async def post_receipt(request: web.Request) -> web.Response:
    """``POST /api/im/receipts`` —— ``{conversation_id, seq}`` ⇒ 读到 ``seq``（设计 §14）。

    只在页面**停在底部**时调用：滚到中途不该替用户推进游标。state 由这里固定成
    ``read``（网页只有这一种回执语义，收到与否由读接口自己的 delivered 记账负责，
    见牧笛 ``_ack_http_pull``）。转发到 ``POST /api/v1/conversations/{id}/receipts``。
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

    cid = str(body.get("conversation_id") or "").strip()
    if not cid:
        return web.json_response({"ok": False, "error": "缺 conversation_id"}, status=400)
    seq = _int(body.get("seq"), -1)
    if seq < 0:
        return web.json_response({"ok": False, "error": "seq 必须是正整数"}, status=400)
    if seq <= 0:
        # seq=0 = 「这条会话我一条都还没读到」 —— 没有可推进的游标，成功但不动
        return web.json_response({"ok": True, "conversation_id": cid,
                                  "seq": 0, "read_seq": 0})

    status, result = await flute_call(
        "POST",
        f"/api/v1/conversations/{quote(cid, safe='')}/receipts",
        token=token,
        body={"seq": seq, "state": "read"},
        timeout=UPSTREAM_TIMEOUT,
    )
    if status != 200 or not isinstance(result, dict):
        return _upstream_error(status, result)
    out = {"ok": True, "conversation_id": cid}
    out.update(result)
    return web.json_response(out, dumps=lambda o: json.dumps(o, ensure_ascii=False))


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
    # 网页是 IM，不是 A2A：默认 chat。人发的 chat 在适配器侧按「对话」派发
    # （要回话），但不进 A2A 状态机；task/request/query 只留给智能体之间协作。
    msg_type = str(body.get("msg_type") or "chat").strip()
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


# ── 表情回应（设计 §七）：只是转发，聚合与真源都在牧笛 ──────────


def _reaction_ref(request: web.Request) -> str:
    """路径里的 ``{msg_id}``：ULID 或数值行号，牧笛两种都认。"""
    return str(request.match_info.get("msg_id") or "").strip()


def _reaction_response(status: int, payload: Any) -> web.Response:
    """把牧笛的表情回包如实转给页面（含 ``reactions`` 聚合）。

    ⚠️ 不套 :func:`_upstream_error` 的「401/403 ⇒ 未绑定」映射：表情接口的 403
    是**语义拒绝**（A2A 会话不给加表情），凭据本身是有效的。把它说成「未绑定」
    会让页面提示一条完全不相干的错误。
    """
    if status == 200 and isinstance(payload, dict):
        body = {"ok": True}
        body.update(payload)
        return web.json_response(body, dumps=lambda o: json.dumps(o, ensure_ascii=False))
    if status == 403 and isinstance(payload, dict):
        return web.json_response(
            {
                "ok": False,
                "error": str(payload.get("error") or "不允许这个操作"),
                "upstream_status": 403,
                "upstream_code": str(payload.get("code") or ""),
            },
            status=403,
            dumps=lambda o: json.dumps(o, ensure_ascii=False),
        )
    return _upstream_error(status, payload)


async def post_reaction(request: web.Request) -> web.Response:
    """``POST /api/im/messages/{msg_id}/reactions`` —— ``{emoji}`` 加一个表情。

    壳不做聚合、不做校验：白名单、会话参与者、A2A 门禁全在牧笛侧 ——
    两边各判一次就会出现「页面能加、真源没有」的分裂。
    """
    _user, token, error = _need_user(request)
    if error is not None:
        return error

    ref = _reaction_ref(request)
    if not ref:
        return web.json_response({"ok": False, "error": "缺 msg_id"}, status=400)
    try:
        body = await request.json()
    except (ValueError, json.JSONDecodeError):
        return web.json_response({"ok": False, "error": "JSON 无效"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"ok": False, "error": "请求体必须是对象"}, status=400)

    status, payload = await flute_call(
        "POST",
        f"/api/v1/messages/{quote(ref, safe='')}/reactions",
        token=token,
        body={"emoji": body.get("emoji")},
    )
    return _reaction_response(status, payload)


async def delete_reaction(request: web.Request) -> web.Response:
    """``DELETE /api/im/messages/{msg_id}/reactions/{emoji}`` —— 取消自己加的表情。"""
    _user, token, error = _need_user(request)
    if error is not None:
        return error

    ref = _reaction_ref(request)
    emoji = str(request.match_info.get("emoji") or "").strip()
    if not ref or not emoji:
        return web.json_response({"ok": False, "error": "缺 msg_id 或 emoji"}, status=400)

    status, payload = await flute_call(
        "DELETE",
        f"/api/v1/messages/{quote(ref, safe='')}/reactions/{quote(emoji, safe='')}",
        token=token,
    )
    return _reaction_response(status, payload)


# ── 事件账本 / 事件流（P0-B：把牧笛的过程面接进网页）─────────


def _event_cursor(value: Any) -> int:
    """``after_id`` 解析：缺省 0；非法 ⇒ ``ValueError``（由调用方翻成 400）。

    与牧笛 ``im_events.parse_cursor`` 同口径 —— 两个入口对同一个游标给出同一种判读，
    不然「网页说 400、牧笛说 200」会让人以为是两条不同的账本。
    """
    if value is None or value == "":
        return 0
    try:
        cursor = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"after_id 必须是非负整数，收到 {value!r}")
    if cursor < 0:
        raise ValueError(f"after_id 必须是非负整数，收到 {value!r}")
    return cursor


def _conversation_id(request: web.Request) -> str:
    return str(request.query.get("conversation_id", "")).strip()


async def events(request: web.Request) -> web.Response:
    """``GET /api/im/events`` —— 事件账本的增量读（转发牧笛，不在这里另存一份）。

    ``after_id`` 是**事件 id**（单调递增），不是消息 ``seq``：靠它断线补齐，
    重连时给同一个游标就不会漏、也不会重复。
    """
    _user, token, error = _need_user(request)
    if error is not None:
        return error

    cid = _conversation_id(request)
    if not cid:
        return web.json_response({"ok": False, "error": "缺 conversation_id"}, status=400)
    try:
        after_id = _event_cursor(request.query.get("after_id"))
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    limit = min(max(_int(request.query.get("limit"), DEFAULT_EVENT_LIMIT), 1), 500)

    status, page = await flute_call(
        "GET",
        f"/api/v1/conversations/{quote(cid, safe='')}/events"
        f"?after_id={after_id}&limit={limit}",
        token=token,
    )
    if status != 200 or not isinstance(page, dict):
        return _upstream_error(status, page)

    body = {"ok": True}
    body.update(page)
    return web.json_response(body, dumps=lambda o: json.dumps(o, ensure_ascii=False))


def _sse_response() -> web.StreamResponse:
    """SSE 响应头：与牧笛侧同口径（``X-Accel-Buffering`` 让 nginx 不攒帧）。"""
    return web.StreamResponse(
        headers={
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        }
    )


async def _client_gone(request: web.Request) -> None:
    """轮询浏览器这一端还在不在：断了就返回，让转发立刻收尾。

    只靠 ``resp.write`` 抛 ``ConnectionResetError`` 也能收尾，但要等到下一次写 ——
    上游心跳 15s 一次，于是「用户关页面」到「牧笛退订」最坏滞后 15s。1s 探测把
    订阅泄漏的窗口压到一个探针周期。
    """
    while True:
        await asyncio.sleep(STREAM_DISCONNECT_PROBE)
        transport = request.transport
        if transport is None or transport.is_closing():
            return


async def _relay(
    upstream: Any, resp: web.StreamResponse, request: web.Request, stop: Any = None
) -> None:
    """把上游 SSE 的**字节原样**搬到浏览器，任意一侧断开就结束。

    为什么原样搬：上游已经按 ``id:`` / ``event:`` / ``data:`` 分好帧了。在这里
    重新分帧只会引入两种错误 —— 把多字节 UTF-8 切在中间，或把 ``event:`` 丢掉
    导致 ``kind=typing`` 之类的事件退化成默认 message。
    """

    async def _pump() -> None:
        async for chunk in upstream.content.iter_any():
            await resp.write(chunk)

    tasks = {
        asyncio.create_task(_pump(), name="im-sse-pump"),
        asyncio.create_task(_client_gone(request), name="im-sse-probe"),
    }
    if stop is not None:
        # 服务关停信号：长连接不等 shutdown_timeout（默认 60s），立刻收尾
        tasks.add(asyncio.create_task(stop.wait(), name="im-sse-stop"))
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        for task in done:
            task.result()          # 真实异常（客户端断开 / 上游断）交给调用方
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def stream_events(request: web.Request) -> web.StreamResponse:
    """``GET /api/im/stream`` —— 代理牧笛 ``/stream``，逐块透传 ``text/event-stream``。

    三条纪律（与上游同构）：

    1. **鉴权在发头之前** —— 头一旦发出去，失败就只能断流，浏览器拿不到原因。
    2. **不做缓冲** —— ``StreamResponse`` + 逐块 ``write``；攒一攒就等于把 SSE
       退化成「慢轮询」。
    3. **客户端断开必须关掉上游** —— ``finally`` 里关闭响应与 session，否则牧笛侧
       的订阅队列常驻（A 卡的 ``im_stream_subscribers`` 会一直不落）。
    """
    _user, token, error = _need_user(request)
    if error is not None:
        return error

    cid = _conversation_id(request)
    if not cid:
        return web.json_response({"ok": False, "error": "缺 conversation_id"}, status=400)
    try:
        after_id = _event_cursor(request.query.get("after_id"))
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)

    url = (
        f"{FLUTE_URL}/api/v1/conversations/{quote(cid, safe='')}/stream"
        f"?after_id={after_id}"
    )
    timeout = ClientTimeout(total=None, connect=STREAM_CONNECT_TIMEOUT)
    session = ClientSession(timeout=timeout)
    try:
        upstream = await session.get(
            url,
            headers={"Authorization": f"Bearer {token}", "Accept": "text/event-stream"},
        )
    except Exception as exc:  # noqa: BLE001 - 上游不可达要变成可判读的 502
        await session.close()
        return web.json_response(
            {"ok": False, "error": f"牧笛不可达：{type(exc).__name__}: {exc}"}, status=502
        )

    if upstream.status != 200:
        # 头还没发出去 ⇒ 能如实回 JSON（浏览器 EventSource 会据此降级）
        upstream_status = upstream.status
        try:
            payload: Any = await upstream.json(content_type=None)
        except (ValueError, json.JSONDecodeError):
            payload = await upstream.text()
        upstream.close()
        await session.close()
        return _upstream_error(upstream_status, payload)

    resp = _sse_response()
    try:
        await resp.prepare(request)
        await _relay(upstream, resp, request, request.app.get(STREAM_STOP_KEY))
    except (ConnectionResetError, asyncio.CancelledError):
        pass                        # 浏览器关了页面 / 连接被掐：正常收尾
    finally:
        upstream.close()
        await session.close()
    return resp


def register(app: web.Application) -> None:
    # 关停信号：长连接（SSE）必须能被 shutdown 唤醒，否则 aiohttp 会等满
    # shutdown_timeout（默认 60s）才强杀 —— 重启看起来像卡死。
    stop = asyncio.Event()
    app[STREAM_STOP_KEY] = stop

    async def _stop_streams(_app: web.Application) -> None:
        stop.set()

    app.on_shutdown.append(_stop_streams)

    app.router.add_get("/api/im/contacts", get_contacts)
    app.router.add_get("/api/im/conversations/{peer_uid}", open_conversation)
    app.router.add_get("/api/im/messages", get_messages)
    app.router.add_post("/api/im/messages", post_message)
    # 已读回执（设计 §14）：页面停在底部时推进 read_seq
    app.router.add_post("/api/im/receipts", post_receipt)
    # 表情回应（设计 §七）：转发到牧笛，聚合真源在那边
    app.router.add_post("/api/im/messages/{msg_id}/reactions", post_reaction)
    app.router.add_delete(
        "/api/im/messages/{msg_id}/reactions/{emoji}", delete_reaction
    )
    app.router.add_get("/api/im/events", events)
    app.router.add_get("/api/im/stream", stream_events)
