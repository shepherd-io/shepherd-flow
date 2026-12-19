"""FeishuAdapter — Feishu (Lark) platform adapter.

Implements ``PlatformAdapter`` for Feishu's OpenAPI:
- WebSocket long-connection event ingestion (recommended)
- Webhook callback (backup)
- Message sending via IM v1 API
- Signature verification
- Group-chat @-mention extraction

Design: docs/design/gateway.md
Design: docs/design/ack-and-status.md
Feishu Bot Code Standards: 飞书机器人代码规范
"""

from __future__ import annotations

import asyncio
import hashlib
import json as _json
import os
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Optional

import re as _re

import httpx

from shepherd.feishu import resolve_feishu_base
from shepherd.gateway import feishu_identity
from shepherd.gateway import group_admission
from shepherd.gateway import group_topic
from shepherd.gateway.adapter_base import (
    PROCESSING_FAILURE,
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
)

# ── constants ─────────────────────────────────────────

#: 官方域名（默认值）的**唯一真源**在 :mod:`shepherd.feishu`（``FEISHU_BASE``）——
#: 适配器这里**不再**写第二份字面量；生效域名（``FEISHU_BASE_URL`` 覆盖）在
#: :meth:`FeishuAdapter.__init__` 解析一次（启动期校验 ⇒ 取值非法即启动失败）。

# LRU cache size for fetched message text (reply-to context)
_FEISHU_MESSAGE_TEXT_CACHE_SIZE = 512

# Reaction emoji_type keys (Feishu keys, not Unicode chars).
# emoji_type 取值：Typing / CrossMark / THUMBSUP（飞书原生 key）
_REACTION_IN_PROGRESS = "Typing"      # 正在输入 · in-progress ack
_REACTION_FAILURE = "CrossMark"       # 叉号 · failure ack
_REACTION_CACHE_MAX = 1024            # _pending_reactions LRU cap

# Post-content format error regex (for send_message fallback)
_POST_CONTENT_INVALID_RE = _re.compile(
    r"content format of the post type is incorrect", _re.IGNORECASE
)

# ── 消息编辑（PUT /im/v1/messages/:message_id）· Message editing ──────────
# 设计 docs/design/ack-and-status.md §2.8.2 ②④：编辑能力属适配器；失败**必须**
# 可归因且**必须**降级（调用方据此回落逐条发 —— 宁可条数回到逐条，也不丢内容）。
#: 尝试次数：首次 ＋ 重试 2 次（仅**瞬时**错误重试；永久错误首次即放弃）
EDIT_MAX_ATTEMPTS = 3
#: 重试前的短退避（秒）：0.2 / 0.4 …（线性，够用且不阻塞工具线太久）
EDIT_RETRY_BACKOFF_SEC = 0.2
#: 「永久失败」错误码 —— 重试**无意义**（首次即返回，避免白跑：
#: 一条消息第 21 次编辑、编辑窗口已过、消息类型不支持、非发送者、已被删、群已解散、
#: 消息 id 无效/不存在）
#: · Permanent edit errors — retrying cannot succeed.
#: ``99992354``（``not a valid {open_message_id} or not exists``）由本卡实测补入：
#: 同一个 id 重试多少次都一样（属「永久错误」而非瞬时错误），继续重试只是白等。
EDIT_PERMANENT_CODES = frozenset(
    {"230072", "230075", "230054", "230071", "230110", "232009", "99992354"}
)

#: 平台对**单条消息**的编辑次数**硬上限**（实测：第 1–20 次 ``200``，第 21 次
#: ``400/230072`` 且**永久失败**）—— 上报给上层（``edit_max_per_message``），
#: 让它在达到前**主动换组**，而不是撞上永久失败再降级。
#: · Hard cap on edits per message — the caller must rotate groups *before* hitting it.
FEISHU_EDIT_MAX_PER_MESSAGE = 20


def classify_edit_response(status: Any, data: dict) -> str:
    """编辑响应 ⇒ ``"ok"`` / ``"transient"`` / ``"permanent"`` · Edit outcome class.

    纯函数（便于单测）—— 判据与文档一致：飞书 **API 级**错误是 HTTP 200 + ``code``，
    频控是 **HTTP 400 + code 99991400**（不是 429、也没有 ``Retry-After``），
    网络/5xx 属瞬时错误。

    - ``ok``：``code == 0`` 且 HTTP < 400
    - ``permanent``：错误码 ∈ :data:`EDIT_PERMANENT_CODES` ⇒ 不重试
    - ``transient``：其余（频控 / 服务端 5xx / 响应体不可解析）⇒ 可重试
    """
    code = ""
    if isinstance(data, dict):
        code = str(data.get("code", "") or "")
    if isinstance(status, int) and status >= 500:
        return "transient"
    if isinstance(status, int) and status >= 400:
        return "permanent" if code in EDIT_PERMANENT_CODES else "transient"
    if code in ("", "0"):
        return "ok"
    return "permanent" if code in EDIT_PERMANENT_CODES else "transient"


def _edit_error_text(status: Any, data: dict) -> str:
    """编辑失败原因（**保留响应体原文** —— 失败必须可归因）· Failure reason."""
    if isinstance(data, dict) and data.get("code") not in (None, 0):
        return f"code={data.get('code')} msg={data.get('msg', '')}"
    return f"HTTP {status}"


def _cot_error_text(data: Any) -> str:
    """思考过程接口的失败原因（保留平台 code/msg）· CoT failure reason.

    与 :func:`_edit_error_text` 同一纪律：**保留响应体原文** ——
    「code=10001 content too long」这类信息是唯一能定位的线索，
    吞掉它就只能靠猜。
    """
    if isinstance(data, dict) and data.get("code") not in (None, 0):
        return f"code={data.get('code')} msg={data.get('msg', '')}"
    return f"unexpected response: {data!r}"[:200]

# Feishu token cache (module-level, refreshed on expiry)
_token_cache: dict = {"token": "", "expires_at": 0.0}


def _to_epoch_seconds(raw: Any) -> int:
    """时间戳归一化到**秒** · Normalize a Feishu timestamp to seconds.

    飞书不同接口给的时间戳**量级不一**（有的秒、有的毫秒，且都是字符串）——
    不猜，按量级判：≥ 12 位数字当毫秒，否则当秒。取不到 ⇒ 0。
    """
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if not digits:
        return 0
    value = int(digits)
    return value // 1000 if len(digits) >= 12 else value


def _normalize_message(item: dict[str, Any]) -> dict[str, Any]:
    """飞书消息对象 ⇒ **归一化只读视图** · Normalized read-only view of a message.

    只取排障/对账需要的字段，**不做判断、不做过滤**（判据留给上层）：
    时间戳统一到秒、正文按 ``msg_type`` 提取文本、``updated`` 原样带出。
    """
    body = item.get("body") or {}
    msg_type = str(item.get("msg_type") or "")
    sender = item.get("sender") or {}
    return {
        "message_id": str(item.get("message_id") or ""),
        "msg_type": msg_type,
        "create_time": _to_epoch_seconds(item.get("create_time")),
        "update_time": _to_epoch_seconds(item.get("update_time")),
        "updated": bool(item.get("updated")),
        "deleted": bool(item.get("deleted")),
        "sender_type": str(sender.get("sender_type") or ""),
        "sender_id": str(sender.get("id") or ""),
        "parent_id": str(item.get("parent_id") or ""),
        "thread_id": str(item.get("thread_id") or ""),
        "root_id": str(item.get("root_id") or ""),
        "text": _extract_text_from_content(str(body.get("content") or ""), msg_type) or "",
    }


def normalize_chat_type(raw: Any) -> str:
    """飞书 ``chat_type`` ⇒ 框架统一词汇（``dm`` / ``group``）· Inbound vocabulary.

    飞书原始载荷把一对一叫 ``p2p``（还有未专门支持的 ``topic_group``），
    而下层（``sessions.mode``、``session_bindings.chat_type``、CLI / Web / Flute
    适配器）只认 ``dm`` / ``group``。归一化只做在**入站边界**（本适配器）：
    ``group`` 保持 ``group``，其余（``p2p`` / ``topic_group`` / 缺失 / 未知）
    一律 ``dm`` —— 非群聊没有群语义（与 :func:`chat_policy.for_chat` 同口径）。
    """
    return "group" if str(raw or "").strip().lower() == "group" else "dm"


#: 权限/可见性问题：把话说到"该去开哪个权限"，别只丢一个数字码。
#: ``230027`` 是**群历史**的实测错误码（``Lack of necessary permissions``）：
#: 私聊 ``im:message:readonly`` 够用，群聊另需 ``im:message.group_msg``。
_PERMISSION_HINT_CODES = frozenset(
    {"99991672", "99991668", "230013", "230002", "230006", "230027"}
)
#: 群里缺 ``im:message.group_msg`` 的专属码 —— 提示文案单列一条。
_GROUP_HISTORY_HINT_CODE = "230027"

_HINT_PERMISSION_GENERIC = "（多半是权限或可见性：需要 im:message:readonly，且机器人须在该会话内）"
_HINT_PERMISSION_GROUP = (
    "（权限不足：私聊需要 im:message:readonly；"
    "群聊另需 im:message.group_msg，且机器人须在该群内）"
)


def _permission_hint(code: Any) -> str:
    """飞书错误码 ⇒ 权限提示（不在集合内 ⇒ 空串）.

    ``230027`` 单独一条：它**只**在群历史缺失 ``im:message.group_msg`` 时出现，
    混进「多半是没有 readonly」的泛化提示会把排障引到错的方向。
    """
    code_str = str(code)
    if code_str == _GROUP_HISTORY_HINT_CODE:
        return _HINT_PERMISSION_GROUP
    if code_str in _PERMISSION_HINT_CODES:
        return _HINT_PERMISSION_GENERIC
    return ""


async def _fetch_tenant_token(app_id: str, app_secret: str) -> str:
    """Obtain a tenant_access_token, with caching."""
    now = time.time()
    if _token_cache["token"] and _token_cache["expires_at"] > now + 60:
        return _token_cache["token"]

    url = f"{resolve_feishu_base()}/auth/v3/tenant_access_token/internal"
    payload = {"app_id": app_id, "app_secret": app_secret}

    async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
        resp = await client.post(url, json=payload)
        resp.raise_for_status()
        data = resp.json()

    if data.get("code") != 0:
        raise RuntimeError(
            f"Feishu auth error: code={data.get('code')} msg={data.get('msg')}"
        )

    token = data["tenant_access_token"]
    expires_in = data.get("expire", 7200)  # seconds
    _token_cache["token"] = token
    _token_cache["expires_at"] = now + expires_in - 300  # 5-min safety margin
    return token


# ── 入站资源引用与下载 · Inbound resource refs & download (#240) ──────────
# 飞书把「文字 + 图片」的消息以 ``post`` 送达（``{"tag": "img", "image_key": ...}``），
# 纯图片消息是 ``msg_type=image``（``{"image_key": ...}``）。两者都只带 key，
# 以前被渲染成 ``[图片]`` / ``[图片 / Image]``，key 被丢掉 ⇒ agent 拿不到附件。
#
# 两道防线：
#   ① 文本层保留**可操作引用** ``[图片 image_key=<key>]``（下载失败也还在）；
#   ② 入站（``extract_message``）按引用下载到工作区临时区，把**本地路径**
#     以清单块附在消息末尾交给 agent。
#
# 引用为什么是纯文本标记：网关的前缀注入（``_prepend_user_message``）会把 post
# 重写成 text 再交给 ``extract_message`` —— 只有文本形态能**穿过**那次重写。
# 回读用同一形态的正则（单一真源，见 ``_INBOUND_IMAGE_REF_RE``）。

#: 合法资源 key 的字符集（飞书 key 形如 ``img_v3_…`` / ``file_…``）。
_KEY_CHARS = r"[0-9A-Za-z_\-]+"
_RESOURCE_KEY_RE = _re.compile(rf"^{_KEY_CHARS}$")
#: 入站图片的可操作引用：``[图片 image_key=<key>]``。
_INBOUND_IMAGE_REF_FMT = "[图片 image_key={key}]"
_INBOUND_IMAGE_REF_RE = _re.compile(rf"\[图片 image_key=({_KEY_CHARS})\]")

#: 单张入站图片的**大小上限**（字节）· Max bytes per inbound image download.
#: 飞书「获取消息中的资源文件」对 ``type=image`` 支持 <100 MB；这里取 20 MB：
#: 入站下载在消息处理前**同步等待**，超限宁可明确失败并保留引用。
INBOUND_IMAGE_MAX_BYTES = 20 * 1024 * 1024

#: 单张图片的下载**总**耗时上限（秒）· Total wall-clock budget per image.
INBOUND_IMAGE_TIMEOUT_SEC = 10.0

#: 单条消息全部图片下载的**总**耗时上限（秒）· Batch budget per message.
INBOUND_BATCH_BUDGET_SEC = 20.0

#: httpx 连接/单次读超时（秒）· Per-phase IO timeout.
INBOUND_IMAGE_IO_TIMEOUT_SEC = 5.0

#: 单条消息最多下载的图片数 · Max images downloaded per inbound message.
INBOUND_MAX_IMAGES_PER_MESSAGE = 10

#: Content-Type ⇒ 扩展名（资源文件接口只回 Content-Type，不回文件名）。
_IMAGE_EXT_BY_CONTENT_TYPE = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/tiff": ".tiff",
    "image/heic": ".heic",
}

#: 入站附件的落盘根（相对工作区；见 ``inbound_attachment_dir``）。
_INBOUND_ATTACHMENTS_SUBDIR = Path("scratch") / "inbound-attachments" / "feishu"


def _clean_resource_key(raw: Any) -> str:
    """入站资源 key 归一 · Normalize a resource key (non-whitelisted ⇒ "")."""
    if not isinstance(raw, str):
        return ""
    key = raw.strip()
    return key if key and _RESOURCE_KEY_RE.match(key) else ""


def _render_inbound_image_ref(image_key: Any) -> str:
    """渲染一张入站图片的可操作引用 · Render an actionable inbound image ref.

    无合法 key ⇒ 旧占位符 ``[图片]``（逐字保持既有行为）。
    """
    key = _clean_resource_key(image_key)
    return _INBOUND_IMAGE_REF_FMT.format(key=key) if key else "[图片]"


def _safe_path_segment(raw: Any, fallback: str = "unknown") -> str:
    """路径段清洗（只留字母数字与 ``._-``；拒绝空段 / ``..``）."""
    text = _re.sub(r"[^0-9A-Za-z._-]+", "-", str(raw or "").strip()).strip("-._")
    return text or fallback


def _human_bytes(num_bytes: int) -> str:
    """人类可读大小（用于清单块与失败原因）."""
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


def inbound_attachment_dir(message_id: str) -> Path:
    """单条消息的入站附件目录 · Per-message landing dir for inbound attachments.

    ``<workspace>/scratch/inbound-attachments/feishu/<message_id>/``：
    属**网关管理的**临时区（不是任何任务/智能体 owner 的 scratch）——
    24h TTL 清扫会把它移进隔离区，**不会**卡住智能体自己的完成闸门。
    """
    from shepherd.paths import get_workspace_path

    root = Path(get_workspace_path()) / _INBOUND_ATTACHMENTS_SUBDIR
    return root / _safe_path_segment(message_id, "unknown-message")


def _error_detail(exc: BaseException, limit: int = 160) -> str:
    """异常 ⇒ 安全短描述（类型 + 截断文本；不含请求头 / 凭据）."""
    name = type(exc).__name__
    text = " ".join(str(exc).split())
    return f"{name}: {text[:limit]}" if text else name


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _cleanup_partials(dest_dir: Path, image_key: str) -> None:
    """清掉某张图的半成品（``<key>.<ext>.part``；超时/异常后的收尾）."""
    try:
        for stale in dest_dir.glob(f"{image_key}.*.part"):
            _safe_unlink(stale)
    except OSError:
        pass


async def _read_error_body(resp: Any, limit: int = 2048) -> str:
    """读限长错误响应体 ⇒ ``": code=… msg=…"`` 短后缀（不读全文，防被大包拖住）."""
    chunks: list[bytes] = []
    total = 0
    try:
        async for chunk in resp.aiter_bytes():
            if not chunk:
                continue
            chunks.append(chunk[: max(0, limit - total)])
            total += len(chunk)
            if total >= limit:
                break
    except Exception:  # noqa: BLE001 - 读错误体失败 ⇒ 没有细节可报
        return ""
    raw = b"".join(chunks).decode("utf-8", "replace").strip()
    if not raw:
        return ""
    try:
        data = _json.loads(raw)
    except Exception:  # noqa: BLE001 - 非 JSON 错误体 ⇒ 原文截断
        return f": {' '.join(raw.split())[:160]}"
    if isinstance(data, dict) and ("code" in data or "msg" in data):
        return f": code={data.get('code')} msg={' '.join(str(data.get('msg', '')).split())[:160]}"
    return f": {' '.join(raw.split())[:160]}"


# ── Content Extraction Helpers (v2.0) ──────────────────


def _extract_text_from_content(content_str: str, msg_type: str,
                              mentions_map: dict | None = None) -> str:
    """Extract plain text from Feishu content JSON.

    Handles all msg_type variants and returns unified plain text.

    Args:
        content_str: Raw ``content`` field from the message event.
        msg_type: ``message_type`` (text, post, image, file, audio, …).
        mentions_map: Optional ``{key → {name,...}}`` map for resolving
            ``@_user_N`` placeholders.
    """
    if not content_str:
        return ""

    try:
        parsed = _json.loads(content_str)
    except _json.JSONDecodeError:
        return content_str

    # ── text format — the common case ──
    if msg_type == "text":
        text = parsed.get("text", "")
        if text and "@_user_" in text and mentions_map:
            text = _normalize_feishu_text(text, mentions_map)
        return text

    # ── post (rich text) format ──
    if msg_type == "post":
        return _extract_post_text(parsed)

    # ── image — keep the image_key as an actionable reference (#240) ──
    if msg_type == "image":
        key = _clean_resource_key(parsed.get("image_key"))
        if key:
            return _INBOUND_IMAGE_REF_FMT.format(key=key)
        alt = parsed.get("text", "") or parsed.get("alt", "")
        return alt or "[图片 / Image]"

    # ── file / audio / media — include file_name + file_key when present ──
    if msg_type in ("file", "audio", "media"):
        file_name = parsed.get("file_name", "")
        labels = {"file": "文件", "audio": "语音", "media": "媒体"}
        label = labels.get(msg_type, "附件")
        file_key = _clean_resource_key(parsed.get("file_key"))
        key_ref = f" (file_key={file_key})" if file_key else ""
        if file_name:
            return f"[{label}: {file_name}{key_ref}]"
        return f"[{label}{key_ref}]"

    # ── sticker ──
    if msg_type == "sticker":
        return "[表情 / Sticker]"

    # ── interactive (card callbacks) ──
    if msg_type == "interactive":
        action = parsed.get("action", {})
        value = action.get("value", {}) or action.get("form_value", {})
        if value:
            return _json.dumps(value, ensure_ascii=False)
        return _extract_interactive_text(parsed)

    # ── merge_forward (merged forward messages) ──
    if msg_type == "merge_forward":
        title = parsed.get("title", "") or parsed.get("summary", "")
        entries: list[str] = []
        msg_list = parsed.get("message_list", [])
        for msg in msg_list[:8]:
            sender = msg.get("sender_name", "")
            preview = (msg.get("content", "") or "")[:80]
            entries.append(f"{sender}: {preview}")
        text = "\n".join([title] + entries) if title else "\n".join(entries)
        return text or "[合并转发消息 / Merged forward]"

    # ── share_chat (shared chat card) ──
    if msg_type == "share_chat":
        chat_name = parsed.get("chat_name", "") or parsed.get("name", "")
        share_id = parsed.get("chat_id", "") or parsed.get("share_chat_id", "")
        parts: list[str] = []
        if chat_name:
            parts.append(f"Shared chat: {chat_name}")
        if share_id:
            parts.append(f"Chat ID: {share_id}")
        return "\n".join(parts) or "[分享群聊 / Shared chat]"

    # ── system messages ──
    if msg_type == "system":
        return "[系统消息 / System message]"

    # ── fallback ──
    return parsed.get("text", "") or parsed.get("title", "") or ""


# ── post element rendering (inbound) ────────────────────

# Static post tags → their textual rendering (must not be silently dropped).
_STATIC_POST_TAGS = {
    "br": "\n",
    "hr": "\n\n---\n\n",
    "divider": "\n\n---\n\n",
}

# Tags whose body is a code block rendered as a Markdown fenced block.
_CODE_BLOCK_TAGS = {"code_block", "pre"}

# Characters allowed in a fence info string (language token).
_CODE_LANG_DISALLOWED_RE = _re.compile(r"[^A-Za-z0-9_+#.\-]")


def _sanitize_code_language(raw: Any) -> str:
    """Sanitize a post code block's ``language`` for a Markdown fence.

    The language is never guessed: missing / empty / non-string stays empty
    (bare ```` ``` ````). Backticks, whitespace and control characters that
    would break the fence info string are dropped.
    """
    if not isinstance(raw, str):
        return ""
    stripped = raw.strip()
    if not stripped:
        return ""
    token = stripped.split()[0]
    token = _CODE_LANG_DISALLOWED_RE.sub("", token)
    return token[:32]


def _render_post_code_block(elem: dict) -> str:
    """Render a ``code_block`` / ``pre`` element as a fenced code block.

    Body comes from ``text`` with ``content`` as fallback; ``\\r\\n`` (and
    lone ``\\r``) are normalised to ``\\n`` before fencing.
    """
    code = elem.get("text")
    if not isinstance(code, str) or code == "":
        fallback = elem.get("content")
        code = fallback if isinstance(fallback, str) else ""
    code = code.replace("\r\n", "\n").replace("\r", "\n").rstrip()
    language = _sanitize_code_language(elem.get("language"))
    return f"```{language}\n{code}\n```"


def _extract_post_text(parsed: dict) -> str:
    """Extract plain text from a Feishu post-format content block.

    post structure::

        {
          "title": "Optional title",
          "content": [
            [  # paragraph 1
              {"tag":"text","text":"域名 "},
              {"tag":"a","text":"example.com","href":"https://example.com"},
              {"tag":"text","text":" 申请成功！"},
              {"tag":"at","user_id":"ou_xxx","user_name":"user"},
              {"tag":"code_block","language":"json","text":"{}"},
            ],
            [...]  # more paragraphs
          ]
        }

    Element rendering:

    - ``text`` / ``a`` / ``at`` / ``img`` / ``media`` / ``emotion`` — inline
      text as before.
    - ``code_block`` / ``pre`` — Markdown fenced block (``text`` fallback
      ``content``, ``\\r\\n`` normalised, sanitised language, fence kept).
    - ``br`` → newline; ``hr`` / ``divider`` → horizontal rule.
    - Any other non-empty tag emits a ``[未支持的块: <tag>]`` marker so
      content loss is never silent.

    Also handles i18n-nested payloads via ``_resolve_post_payload``
    (zh_cn / en_us / post-wrapped formats).
    """
    # Resolve i18n nesting first (v2.1)
    resolved = _resolve_post_payload(parsed)

    parts: list[str] = []

    # title
    title = resolved.get("title", "")
    if title:
        parts.append(title)

    # body: content is a 2D array [[paragraph elements], ...]
    content = resolved.get("content", [])
    for paragraph in content:
        if not isinstance(paragraph, list):
            continue
        for elem in paragraph:
            if not isinstance(elem, dict):
                continue
            tag = elem.get("tag", "")

            if tag == "text":
                parts.append(elem.get("text", ""))
            elif tag == "a":
                link_text = elem.get("text", "")
                href = elem.get("href", "")
                if href:
                    parts.append(f"{link_text}({href})")
                else:
                    parts.append(link_text)
            elif tag == "at":
                user_name = elem.get("user_name", "")
                parts.append(f"@{user_name}" if user_name else "@某人")
            elif tag == "img":
                parts.append(_render_inbound_image_ref(elem.get("image_key")))
            elif tag == "media":
                parts.append("[媒体]")
            elif tag == "emotion":
                parts.append("[表情]")
            elif tag in _CODE_BLOCK_TAGS:
                parts.append(_render_post_code_block(elem))
            elif tag in _STATIC_POST_TAGS:
                parts.append(_STATIC_POST_TAGS[tag])
            elif tag:
                # Unknown tag — surface it instead of silently dropping content.
                parts.append(f"[未支持的块: {tag}]")

    return "".join(parts)



# ── Hermes-style Markdown detection (post + md element) ──

# Detect Markdown features in a text.  Used to decide whether to send as
# Feishu post+md (rendered) or plain text.  Modeled on Hermes'
# _MARKDOWN_HINT_RE — 15 patterns covering headings, lists, code, links, etc.
_MARKDOWN_HINT_RE = _re.compile(
    r"(^#{1,6}\s)|(^\s*[-*]\s)|(^\s*\d+\.\s)|(^\s*---+\s*$)|(```)|(`[^`\n]+`)|"
    r"(\*\*[^*\n].+?\*\*)|(~~[^~\n].+?~~)|(<u>.+?</u>)|"
    r"(\*[^*\n]+\*)|(\[[^\]]+\]\([^)]+\))|(^>\s)",
    _re.MULTILINE,
)

_FENCE_OPEN_RE = _re.compile(r"^```([^\n`]*)\s*$")
_FENCE_CLOSE_RE = _re.compile(r"^```\s*$")


def _content_payload(
    content: str, msg_type: str, card_template: Optional[dict] = None
) -> tuple[str, str]:
    """形态 ⇒ ``(content JSON, 飞书 msg_type)`` · Form → (payload, api msg_type).

    出站形态的**唯一**翻译点（发消息与回复消息共用）—— 两份实现会漂移，
    而漂移的表现是「同一个 msg_type 在两条路径上渲染不一样」那种最难查的 bug。

    - ``text``        ⇒ ``{"text": …}``（原样，逐字不变）
    - ``markdown``    ⇒ ``post`` + ``md``（Hermes 风格，内联渲染，无卡片外壳）
    - ``post``        ⇒ content 本身就是完整 post JSON
    - ``card``        ⇒ ``interactive``（需 ``card_template``；**设计 §L2.9 ①**
      的「非本体消息 = 卡片」走这条）
    - ``interactive`` ⇒ 原样透传（审批卡等）
    - 其它 / 缺 ``card_template`` ⇒ **回落纯文本**（绝不因形态问题丢消息）
    """
    if msg_type == "text":
        return _json.dumps({"text": content}), "text"
    if msg_type == "markdown":
        # Hermes-style: use `post` + `md` elements.
        # Renders inline in the chat stream — no card wrapper.
        return _build_markdown_post_payload(content), "post"
    if msg_type == "post":
        # content is expected to be a complete post JSON string
        return content, "post"
    if msg_type == "card" and card_template:
        return _json.dumps(card_template, ensure_ascii=False), "interactive"
    if msg_type == "interactive":
        # Passthrough — content is the complete card JSON
        return content, "interactive"
    # Fallback: plain text
    return _json.dumps({"text": content}), "text"


def _build_markdown_post_payload(content: str) -> str:
    """Build Feishu post payload with ``md`` elements (Hermes-style).

    Uses ``post`` msg_type with ``{"tag": "md"}`` elements — rendered
    inline in the chat stream, no card wrapper.  Fenced code blocks are
    split into separate rows to work around a Feishu rendering quirk.

    Returns a JSON string ready for the ``content`` field of the send API.
    """
    rows = _build_markdown_post_rows(content)
    return _json.dumps(
        {"zh_cn": {"content": rows}},
        ensure_ascii=False,
    )


def _build_markdown_post_rows(content: str) -> list[list[dict[str, str]]]:
    """Split Markdown into Feishu post rows, isolating code blocks.

    When a fenced code block appears inside a single ``md`` element,
    Feishu can swallow trailing content.  Splitting at fences ensures
    prose before and after code renders correctly.
    """
    if not content:
        return [[{"tag": "md", "text": ""}]]
    if "```" not in content:
        return [[{"tag": "md", "text": content}]]

    rows: list[list[dict[str, str]]] = []
    current: list[str] = []
    in_code = False

    def _flush() -> None:
        nonlocal current
        if not current:
            return
        segment = "\n".join(current)
        if segment.strip():
            rows.append([{"tag": "md", "text": segment}])
        current.clear()

    for line in content.splitlines():
        stripped = line.strip()
        is_fence = bool(
            _FENCE_CLOSE_RE.match(stripped)
            if in_code
            else _FENCE_OPEN_RE.match(stripped)
        )
        if is_fence:
            if not in_code:
                _flush()
            current.append(line)
            in_code = not in_code
            if not in_code:
                _flush()
            continue
        current.append(line)

    _flush()
    return rows or [[{"tag": "md", "text": content}]]


def _build_markdown_card(markdown_text: str) -> str:
    """Wrap Markdown text as a Feishu interactive card.

    Feishu has no native 'markdown' msg_type; the closest equivalent is
    an interactive card with a ``markdown`` element.

    Limit: Feishu card ``markdown`` elements cap at ~30 KB.
    """
    MAX_LEN = 28000  # leave ~2 KB for JSON structure overhead
    if len(markdown_text) > MAX_LEN:
        markdown_text = markdown_text[:MAX_LEN] + "\n\n...(内容过长已截断 / content truncated)"

    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "blue",
            "title": {"content": "🐑 牧羊人 / Shepherd", "tag": "plain_text"},
        },
        "elements": [
            {"tag": "markdown", "content": markdown_text},
        ],
    }

    return _json.dumps(card, ensure_ascii=False)


# ── v2.1 additions (Hermes comparison supplement) ─────


def _resolve_post_payload(parsed: dict) -> dict:
    """Resolve nested i18n structures in post content JSON.

    Feishu post messages may arrive in three nesting layouts:

    1. Direct format (WebSocket events, most common)::

         {"title": "", "content": [[...]]}

    2. Locale-wrapped (some Feishu versions)::

         {"zh_cn": {"title": "", "content": [[...]]}}

    3. Double-wrapped (REST API history fetch)::

         {"post": {"zh_cn": {"content": [[...]]}}}

    Returns a unified ``{"title": "...", "content": [[...]]}`` dict.
    """
    # 1. Direct format — already has content list
    if isinstance(parsed.get("content"), list):
        return {"title": parsed.get("title", ""), "content": parsed["content"]}

    # 2. Unwrap "post" envelope
    if isinstance(parsed.get("post"), dict):
        return _resolve_post_payload(parsed["post"])

    # 3. Fall back by locale priority
    for locale in ("zh_cn", "en_us"):
        locale_data = parsed.get(locale)
        if isinstance(locale_data, dict) and isinstance(locale_data.get("content"), list):
            return {"title": locale_data.get("title", ""), "content": locale_data["content"]}

    # 4. Last resort — scan all values
    for value in parsed.values():
        if isinstance(value, dict) and isinstance(value.get("content"), list):
            return {"title": value.get("title", ""), "content": value["content"]}

    return {"title": "", "content": []}


# Card text keys (priority order) and keys to skip
_SUPPORTED_CARD_TEXT_KEYS = (
    "title", "text", "content", "label", "value",
    "name", "summary", "subtitle", "description",
    "placeholder", "hint",
)
_SKIP_TEXT_KEYS = {
    "tag", "type", "msg_type", "message_type",
    "chat_id", "open_chat_id", "share_chat_id",
    "file_key", "image_key",
    "user_id", "open_id", "union_id",
    "url", "href", "link", "token",
    "template", "locale",
}


def _extract_interactive_text(parsed: dict) -> str:
    """Recursively extract human-readable text from card/interactive JSON.

    Card button callbacks arrive as ``interactive`` msg_type.  The JSON
    has a deep nested structure; this walks it and collects all text
    values matching known text-bearing keys.
    """
    parts: list[str] = []

    def _walk(obj: Any, depth: int = 0) -> None:
        if depth > 8:
            return
        if isinstance(obj, str):
            stripped = obj.strip()
            if stripped and len(stripped) > 1:
                parts.append(stripped)
        elif isinstance(obj, dict):
            for key in _SUPPORTED_CARD_TEXT_KEYS:
                if key in obj:
                    _walk(obj[key], depth + 1)
            for k, v in obj.items():
                if k not in _SUPPORTED_CARD_TEXT_KEYS and k not in _SKIP_TEXT_KEYS:
                    _walk(v, depth + 1)
        elif isinstance(obj, list):
            for item in obj[:8]:  # limit to 8 items
                _walk(item, depth + 1)

    _walk(parsed)
    return "\n".join(parts[:12]) or "[交互卡片 / Interactive card]"


def _build_mentions_map(event: dict) -> dict:
    """Build ``{placeholder_key → mention_info}`` map from ``event.mentions``.

    Used by ``_normalize_feishu_text`` to replace ``@_user_N``
    placeholders with actual display names.
    """
    mentions_map: dict = {}
    for m in event.get("mentions", []):
        key = m.get("key", "")
        if not key:
            continue
        if key == "@_all":
            mentions_map[key] = {"name": "all", "is_all": True}
            continue
        name = m.get("name", "")
        id_block = m.get("id") or {}
        open_id = id_block.get("open_id", "") if isinstance(id_block, dict) else ""
        mentions_map[key] = {"name": name, "open_id": open_id, "is_all": False}
    return mentions_map


def _is_gateway_system_message(message_id: str) -> bool:
    """被引用的是网关发出的**系统消息**？· Was the quoted id sent by the gateway?

    是 ⇒ 适配器**不再裸拼** ``[引用] <原文>``：网关侧会走**注入通道**给出
    **带角色标记**的引用段（``inject.quote_*``，见
    ``run_feishu._build_quoted_system_injection``）。裸拼的无标记副本紧贴用户原文，
    正是「模型把系统消息读成用户自己的话/系统指令」的形态（「建后 4 秒被归档」事故）。

    查不到（登记表不存在 / 未登记 / 已过期）⇒ ``False`` ⇒ 保持既有行为（逐字不变）。
    """
    if not message_id:
        return False
    try:
        from shepherd.gateway.system_message_log import is_system_message

        return bool(is_system_message(message_id))
    except Exception:
        return False


def _normalize_feishu_text(text: str, mentions_map: dict | None = None) -> str:
    """Replace ``@_user_N`` placeholders with ``@username``.

    When ``mentions_map`` is omitted or empty the raw placeholders are
    preserved as-is.
    """
    if not mentions_map:
        return text

    import re as _re

    def _sub(match: _re.Match) -> str:
        key = match.group(0)
        ref = mentions_map.get(key, {})
        name = ref.get("name", "") or ref.get("open_id", "") or "user"
        return f"@{name}"

    cleaned = _re.sub(r"@_user_\d+", _sub, text)
    cleaned = cleaned.replace("@_all", "@all")
    return cleaned.strip()


# ── FeishuAdapter ─────────────────────────────────────


class FeishuAdapter(PlatformAdapter):
    """Platform adapter for Feishu (Lark) messaging.

    Uses the Feishu OpenAPI to:
    - Receive events via WebSocket (primary) or webhook (fallback)
    - Send text / post / interactive messages
    - React to messages with emojis
    - Parse group-chat @-mentions

    Args:
        app_id: Feishu application ID.
        app_secret: Feishu application secret.
    """

    #: 平台事实：单条消息的编辑次数硬上限（实测 20 次）—— 上层据此**在达到前
    #: 主动换组**（设计 §2.8.2 ③ 第 7 类封组事件），而不是撞上 ``400/230072``
    #: 的永久失败再降级。
    edit_max_per_message: int = FEISHU_EDIT_MAX_PER_MESSAGE

    def __init__(self, app_id: str, app_secret: str):
        self.app_id = app_id
        self.app_secret = app_secret
        #: 生效飞书域名（``FEISHU_BASE_URL`` > 官方域名）—— 在这里解析**一次**：
        #: 取值非法 ⇒ :class:`shepherd.feishu.FeishuConfigError` 直接从构造期抛出
        #: ⇒ 网关**启动即失败**（而不是带着错域名跑起来、到出站时才「鉴权失败」）。
        self.base_url: str = resolve_feishu_base()
        self._message_text_cache: OrderedDict[str, Optional[str]] = OrderedDict()
        # message_id → reaction_id for in-progress (Typing) reactions.
        # LRU-capped so a failed removal can never grow unbounded.
        self._pending_reactions: OrderedDict[str, str] = OrderedDict()
        #: 最近一次编辑失败的原因（``""`` = 上次成功 / 尚未编辑过）—— 状态层「留痕 +
        #: 归因」据此写日志（平台错误码在**适配器**里翻成人话，上层不需要懂飞书）。
        self.last_edit_error: str = ""
        #: 最近一次思考过程（CoT）调用失败的原因（同 ``last_edit_error`` 的纪律：
        #: 平台错误码在这一层翻成人话，上层只留日志 / 决定回落，不需要懂飞书）。
        self.last_cot_error: str = ""

    # ── ingress ───────────────────────────────────────

    async def verify_request(self, raw: dict) -> bool:
        """Verify a Feishu event via request-signature validation.

        Checks ``X-Lark-Signature`` (header) against
        ``timestamp + nonce + body``.

        Feishu sends the signature as a hex-encoded SHA-1 of the
        concatenation of timestamp, nonce, encrypt_key, and body.
        """
        headers = raw.get("_headers", {})
        timestamp = headers.get("x-lark-request-timestamp", "")
        nonce = headers.get("x-lark-request-nonce", "")
        signature = headers.get("x-lark-signature", "")

        if not timestamp or not nonce or not signature:
            # WebSocket events don't carry these headers; treat as trusted
            # because the WebSocket connection itself is authenticated.
            return True

        # Build the signature string and compare
        body_str = raw.get("_body", "")
        if isinstance(body_str, dict):
            body_str = _json.dumps(body_str, separators=(",", ":"))

        sign_str = f"{timestamp}{nonce}{self.app_secret}{body_str}"
        expected = hashlib.sha1(sign_str.encode()).hexdigest()

        return signature == expected

    async def _fetch_message_text(self, message_id: str) -> Optional[str]:
        """获取被引用消息的文本内容 · Fetch quoted message text.

        Calls ``GET /im/v1/messages/{message_id}`` to retrieve the original
        message body, then extracts plain text via ``_extract_text_from_content``.

        Uses an LRU cache to avoid repeated API calls for the same message.
        """
        if not message_id:
            return None

        # 1. Check cache
        if message_id in self._message_text_cache:
            self._message_text_cache.move_to_end(message_id)
            return self._message_text_cache[message_id]

        # 2. Call API
        try:
            token = await _fetch_tenant_token(self.app_id, self.app_secret)
            url = f"{self.base_url}/im/v1/messages/{message_id}"
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=utf-8",
            }
            async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
                resp = await client.get(url, headers=headers)
                resp.raise_for_status()
                data = resp.json()
        except Exception:
            return None

        if data.get("code") != 0:
            return None

        # 3. Extract text from message body
        items = data.get("data", {}).get("items", [])
        if not items:
            return None

        msg = items[0]
        msg_type = msg.get("msg_type", "text")
        raw_content = msg.get("body", {}).get("content", "")
        text = _extract_text_from_content(raw_content, msg_type)

        # 4. Write to cache + LRU eviction
        self._message_text_cache[message_id] = text
        while len(self._message_text_cache) > _FEISHU_MESSAGE_TEXT_CACHE_SIZE:
            self._message_text_cache.popitem(last=False)

        return text

    async def list_messages(
        self,
        chat_id: str,
        *,
        start_time: int | None = None,
        end_time: int | None = None,
        page_size: int = 50,
        max_pages: int = 3,
    ) -> list[dict[str, Any]]:
        """列会话历史消息 · List chat messages — **只读，不改动任何东西**.

        ``GET /open-apis/im/v1/messages``（``container_id_type=chat``）。官方口径：
        私聊需要 ``im:message:readonly``（或 ``im:message``）；**群聊另需
        ``im:message.group_msg``**（实测缺它返回 ``230027``），且机器人须在会话内；
        只能读到机器人可见范围内的消息。话题内非根消息要走
        ``container_id_type=thread``（见 ``gateway/feishu_thread.py``）。

        为什么把能力放在这里（而不是写死在某个脚本里）：「**发到飞书的那条消息到底
        长什么样、有没有被改写过**」是排障与对账的第一手证据，用到的地方不止一处 ——
        例：客户端那个「已编辑」灰标，靠 ``updated`` / ``update_time`` 就能**客观判定**
        （不必靠肉眼）；工具进度消息的条数/切分也能据实核对。脚本只做壳。

        Args:
            chat_id: 会话 id（``oc_…``）。
            start_time / end_time: **秒级** Unix 时间戳（None ⇒ 不限）。
            page_size: 每页条数（飞书上限 50，越界会被夹住）。
            max_pages: 最多翻几页（防手滑把整段历史拉下来）。

        Returns:
            归一化记录列表（顺序 = 飞书返回顺序，默认新 → 旧）：
            ``message_id / msg_type / create_time / update_time / updated / deleted /
            sender_type / sender_id / parent_id / thread_id / root_id / text``。
            **不做过滤、不做判断**（判据留给上层）。

        Raises:
            RuntimeError: 取 token 失败或接口返回非 0 ⇒ **带上飞书原始 code/msg**
                （诊断工具最怕静默失败：看不见原因等于没有工具）。
        """
        if not chat_id:
            raise RuntimeError("chat_id 为空")
        token = await _fetch_tenant_token(self.app_id, self.app_secret)
        if not token:
            raise RuntimeError("取 tenant_access_token 失败（检查 app_id / app_secret）")

        params: dict[str, Any] = {
            "container_id_type": "chat",
            "container_id": chat_id,
            "sort_type": "ByCreateTimeDesc",
            "page_size": max(1, min(int(page_size), 50)),
        }
        if start_time:
            params["start_time"] = str(int(start_time))
        if end_time:
            params["end_time"] = str(int(end_time))

        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        }

        out: list[dict[str, Any]] = []
        page_token = ""
        for _ in range(max(1, int(max_pages))):
            if page_token:
                params["page_token"] = page_token
            async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as client:
                resp = await client.get(
                    f"{self.base_url}/im/v1/messages", params=params, headers=headers
                )
                data = resp.json()
            code = data.get("code")
            if code != 0:
                hint = _permission_hint(code)
                raise RuntimeError(f"飞书返回 code={code} msg={data.get('msg')}{hint}")
            body = data.get("data") or {}
            for item in body.get("items") or []:
                out.append(_normalize_message(item))
            if not body.get("has_more"):
                break
            page_token = str(body.get("page_token") or "")
            if not page_token:
                break
        return out

    # ── ingress：入站图片下载（#240）────────────────────────────────────

    async def _inbound_image_token(self) -> tuple[str, str]:
        """取下载用 token · Fetch tenant token for inbound resource download.

        Returns ``(token, error)`` —— 失败**不抛**（附件是增强，不能挡住消息）。
        """
        try:
            token = await _fetch_tenant_token(self.app_id, self.app_secret)
        except Exception as exc:  # noqa: BLE001 - 鉴权失败只是「这一张下载失败」
            return "", f"获取 tenant_access_token 失败: {_error_detail(exc)}"
        if not token:
            return "", "获取 tenant_access_token 失败: 空 token"
        return str(token), ""

    async def _fetch_inbound_image(
        self, message_id: str, image_key: str, token: str, dest_dir: Path
    ) -> dict[str, Any]:
        """下载单张图片并存盘 · Download one image and store it under ``dest_dir``.

        ``GET /im/v1/messages/{message_id}/resources/{image_key}?type=image``
        （权限：``im:message:readonly`` / ``im:message``，与 ``list_messages`` 同档）。
        返回 ``{"ok", "path", "bytes", "content_type", "error"}``；失败**不抛**。
        """
        result: dict[str, Any] = {
            "ok": False, "path": "", "bytes": 0, "content_type": "", "error": "",
        }
        url = f"{self.base_url}/im/v1/messages/{message_id}/resources/{image_key}"
        headers = {"Authorization": f"Bearer {token}"}
        timeout = httpx.Timeout(INBOUND_IMAGE_IO_TIMEOUT_SEC)
        async with (
            httpx.AsyncClient(timeout=timeout) as client,
            client.stream("GET", url, params={"type": "image"}, headers=headers) as resp,
        ):
            if resp.status_code != 200:
                detail = await _read_error_body(resp)
                result["error"] = f"HTTP {resp.status_code}{detail}"
                return result
            ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            if not ctype.startswith("image/"):
                # 正常：200 = 二进制流；200 却回 JSON/text ⇒ 业务错误塞进了成功码
                detail = await _read_error_body(resp)
                result["error"] = f"返回非图片响应 ({ctype or 'unknown'}){detail}"
                return result
            declared = (resp.headers.get("content-length") or "").strip()
            if declared.isdigit() and int(declared) > INBOUND_IMAGE_MAX_BYTES:
                result["error"] = (
                    f"图片大小 {_human_bytes(int(declared))} 超过上限 "
                    f"{_human_bytes(INBOUND_IMAGE_MAX_BYTES)}"
                )
                return result
            ext = _IMAGE_EXT_BY_CONTENT_TYPE.get(ctype, ".bin")
            # 边读边计数（内存有界：上限 20 MB）—— 超限即停，不落盘
            chunks: list[bytes] = []
            size = 0
            async for chunk in resp.aiter_bytes(64 * 1024):
                if not chunk:
                    continue
                size += len(chunk)
                if size > INBOUND_IMAGE_MAX_BYTES:
                    result["error"] = (
                        f"图片超过大小上限 {_human_bytes(INBOUND_IMAGE_MAX_BYTES)}"
                    )
                    return result
                chunks.append(chunk)
            if size == 0:
                result["error"] = "空响应（0 字节）"
                return result
            dest_dir.mkdir(parents=True, exist_ok=True)
            final = dest_dir / f"{image_key}{ext}"
            part = dest_dir / f"{image_key}{ext}.part"
            await asyncio.to_thread(part.write_bytes, b"".join(chunks))
            os.replace(part, final)
            result.update(ok=True, path=str(final), bytes=size, content_type=ctype)
            return result

    async def _download_inbound_image(
        self, message_id: str, image_key: str, token: str, *, timeout: float
    ) -> dict[str, Any]:
        """下载单张入站图片（总超时 / 已落盘复用 / 失败兜底）· Download w/ guards."""
        result: dict[str, Any] = {"ok": False, "path": "", "bytes": 0, "error": ""}
        try:
            dest_dir = inbound_attachment_dir(message_id)
        except Exception as exc:  # noqa: BLE001 - 工作区不可解析不得挡住入站
            result["error"] = f"解析附件目录失败: {type(exc).__name__}"
            return result
        # 同一消息重投（硬超时后重处理 / 平台重投）⇒ 已落盘的直接复用，不重下
        try:
            if dest_dir.is_dir():
                for existing in sorted(dest_dir.glob(f"{image_key}.*")):
                    if existing.suffix == ".part" or not existing.is_file():
                        continue
                    size = existing.stat().st_size
                    if size > 0:
                        result.update(ok=True, path=str(existing), bytes=size)
                        return result
        except OSError:
            pass
        budget = max(0.1, float(timeout))
        try:
            return await asyncio.wait_for(
                self._fetch_inbound_image(message_id, image_key, token, dest_dir),
                timeout=budget,
            )
        except TimeoutError:
            _cleanup_partials(dest_dir, image_key)
            result["error"] = f"下载超时（>{budget:g}s）"
            return result
        except Exception as exc:  # noqa: BLE001 - 附件是增强：异常不能丢消息
            _cleanup_partials(dest_dir, image_key)
            result["error"] = f"下载异常: {_error_detail(exc)}"
            return result

    async def _inbound_image_manifest(self, message_id: str, text: str) -> str:
        """入站图片引用 ⇒ 逐张下载 ⇒ 给 agent 看的附件清单（#240）.

        返回空串 = 文本里没有入站图片引用（不改动任何内容）。失败 / 超限 /
        超预算都写进清单（**绝不抛**，绝不丢整条消息）。
        """
        keys: list[str] = []
        for match in _INBOUND_IMAGE_REF_RE.finditer(text or ""):
            key = match.group(1)
            if key and key not in keys:
                keys.append(key)
        if not keys:
            return ""
        lines = ["[入站图片附件 / Inbound image attachments]"]
        if not message_id:
            lines.append(f"- 共 {len(keys)} 张图片 → 获取失败: 缺少 message_id")
            lines.append("- image_key: " + ", ".join(keys))
            return "\n".join(lines)

        token, token_error = await self._inbound_image_token()
        if not token:
            if len(keys) == 1:
                lines.append(f"- image_key={keys[0]} → 获取失败: {token_error}")
            else:
                lines.append(f"- 共 {len(keys)} 张图片 → 获取失败: {token_error}")
                lines.append("- image_key: " + ", ".join(keys))
            return "\n".join(lines)

        to_fetch = keys[:INBOUND_MAX_IMAGES_PER_MESSAGE]
        skipped = keys[INBOUND_MAX_IMAGES_PER_MESSAGE:]
        deadline = time.monotonic() + INBOUND_BATCH_BUDGET_SEC
        for key in to_fetch:
            remaining = deadline - time.monotonic()
            if remaining <= 0.5:
                lines.append(
                    f"- image_key={key} → 未下载: 超过本条消息总预算 "
                    f"({INBOUND_BATCH_BUDGET_SEC:g}s)"
                )
                continue
            outcome = await self._download_inbound_image(
                message_id, key, token, timeout=min(INBOUND_IMAGE_TIMEOUT_SEC, remaining)
            )
            if outcome.get("ok"):
                lines.append(
                    f"- image_key={key} → 已下载: {outcome['path']} "
                    f"({_human_bytes(int(outcome.get('bytes') or 0))})"
                )
            else:
                lines.append(
                    f"- image_key={key} → 获取失败: {outcome.get('error') or '未知错误'}"
                )
        if skipped:
            lines.append(
                f"- 未下载（单条消息上限 {INBOUND_MAX_IMAGES_PER_MESSAGE} 张）: "
                + ", ".join(skipped)
            )
        return "\n".join(lines)

    async def extract_message(self, raw: dict) -> InboundMessage:
        """Parse a ``P2ImMessageReceiveV1`` event into an ``InboundMessage``.

        Handles both SDK object callbacks (via ``LarkJSON.marshal``) and
        raw dict payloads.

        **Important**: SDK objects must be serialized with
        ``LarkJSON.marshal()`` — never ``json.dumps()``.
        """
        # If the raw payload came through an SDK callback, it may be
        # a typed object rather than a plain dict.  Marshal it first.
        try:
            from lark_oapi.core.json import JSON as LarkJSON
            event_data = _json.loads(LarkJSON.marshal(raw))
        except (ImportError, TypeError, _json.JSONDecodeError):
            # Fall back to assuming raw is already a dict
            event_data = raw if isinstance(raw, dict) else {}

        event = event_data.get("event", {})
        msg = event.get("message", {})
        sender = event.get("sender", {})

        message_id = msg.get("message_id", "")
        chat_id = msg.get("chat_id", "")
        # 边界归一：飞书原始 ``p2p`` ⇒ ``dm``（下层只认 dm / group，见 normalize_chat_type）
        chat_type = normalize_chat_type(msg.get("chat_type"))
        # 身份 = uid（union_id 强 claim 解析）；open_id 只做路由（docs/design/unified-uid.md §六）
        identity = feishu_identity.resolve_sender(sender)
        user_id = identity.user_id
        sender_id = identity.open_id

        # Parse content — v2.1 unified extraction with @mention resolution
        content_str = msg.get("content", "")
        content_type = msg.get("message_type", "text")
        mentions_map = _build_mentions_map(event)
        text_content = _extract_text_from_content(content_str, content_type, mentions_map)

        # 入站图片（#240）：按文本里的 ``[图片 image_key=…]`` 引用下载到工作区临时区。
        # 在引用注入**之前**按原始提取文本找引用：被引用消息里的图片 key 不属于
        # 这条消息的资源（拿当前 message_id 去取会 404）。失败只写清单，不丢消息。
        inbound_image_block = ""
        try:
            inbound_image_block = await self._inbound_image_manifest(
                message_id, text_content
            )
        except Exception:  # noqa: BLE001 - 附件是增强：绝不能挡住入站消息
            inbound_image_block = ""

        # Parse mentions (group chat only)
        mentions: list[str] = []
        if chat_type == "group":
            for mention in event.get("mentions", []):
                mid = mention.get("id", {}).get("open_id", "")
                if mid:
                    mentions.append(mid)

        # @ 事实（open_id / user_id / 名字 / @所有人）—— 群聊准入判据要用三维
        # 一起试：bot 自身身份来自 /bot/v3/info 的 open_id，而历史载荷里可能只有
        # user_id 或名字。私聊不填（逐字保持接线前形态）。
        mention_user_ids: list[str] = []
        mention_names: list[str] = []
        mention_all = False
        if chat_type == "group":
            _facts = group_admission.extract_mention_facts(event)
            mention_user_ids = list(_facts.user_ids)
            mention_names = list(_facts.names)
            mention_all = _facts.mention_all

        # 话题：会话隔离 + 回复落回原话题（唯一判据在 group_topic 里）
        thread_id = str(msg.get("thread_id") or "")
        topic_id = group_topic.topic_id_from_message(msg, chat_type)

        # Extract reply context — fetch quoted message text · 获取引用消息原文
        reply_to: Optional[str] = None
        reply_to_text: Optional[str] = None
        parent_id = msg.get("parent_id", "")
        if parent_id:
            reply_to = parent_id
            reply_to_text = await self._fetch_message_text(parent_id)

        # Inject quoted message text if replying · 注入引用消息原文
        # ⚠️ 例外：被引用的是**网关发出的系统消息** ⇒ **不在这里裸拼** ——
        #    网关侧会走注入通道给**带角色标记**的引用段（inject.quote_*，
        #    见 run_feishu._build_quoted_system_injection）；此处再拼一份无标记副本，
        #    紧贴用户原文 ⇒ 模型会把系统消息读成用户说的话（事故形态）。
        if reply_to_text and not _is_gateway_system_message(parent_id):
            snippet = reply_to_text[:500]
            text_content = f'[引用] {snippet}\n---\n{text_content}'
        if inbound_image_block:
            text_content = (
                f"{text_content}\n\n{inbound_image_block}"
                if text_content
                else inbound_image_block
            )

        return InboundMessage(
            platform="feishu",
            message_id=message_id,
            user_id=user_id,
            identity_aliases=list(identity.legacy_ids),
            chat_id=chat_id,
            chat_type=chat_type,
            content=text_content,
            content_type=content_type,
            mentions=mentions,
            mention_all=mention_all,
            mention_user_ids=mention_user_ids,
            mention_names=mention_names,
            thread_id=thread_id,
            topic_id=topic_id,
            reply_to=reply_to,
            reply_to_text=reply_to_text,
            raw_payload=event_data,
            timestamp=float(msg.get("create_time", "0")) / 1000.0
            if msg.get("create_time")
            else time.time(),
            # 发言人（迁移 030）：共享的群话题会话只能靠它认人。
            # 平台不保证给名字（消息事件通常只有 id）⇒ 名字能取就取，取不到留空。
            sender_id=sender_id or "",
            sender_name=str(
                sender.get("name")
                or (sender.get("sender_id") or {}).get("name")
                or ""
            ),
            sender_type=str(sender.get("sender_type") or "user"),
        )

    async def extract_user(self, raw: dict) -> PlatformUser:
        """Extract sender identity from a Feishu event.

        身份用 ``union_id``（tenant 级）解析成 uid —— 同一自然人在多个自建应用里
        得到**同一个** user_id；``open_id``（app 级）只做路由 / 显示名缓存。解析
        失败 ⇒ 回落 ``open_id``（消息不丢，账本已记 ``identity_unresolved``）。

        Design: ``docs/design/unified-uid.md`` §六
        """
        # Marshal SDK objects if needed
        try:
            from lark_oapi.core.json import JSON as LarkJSON
            event_data = _json.loads(LarkJSON.marshal(raw))
        except (ImportError, TypeError, _json.JSONDecodeError):
            event_data = raw if isinstance(raw, dict) else {}

        sender = event_data.get("event", {}).get("sender", {})
        sender_id = sender.get("sender_id", {}) or {}

        identity = feishu_identity.resolve_sender(sender)
        display_name = sender_id.get("name", "")

        return PlatformUser(
            user_id=identity.user_id,
            display_name=display_name,
            platform="feishu",
            raw=sender,
        )

    # ── egress ────────────────────────────────────────

    async def send_rich(
        self,
        target: str,
        form: Any,
        *,
        reply_to: str = "",
        reply_in_thread: bool = True,
    ) -> SendResult:
        """富形态（**意图**）—— 飞书这里的决定是：**交互卡片** · Rich form → card.

        「上层只说**要富形态**，由**飞书适配器**决定**是不是卡片**」（用户原则
        2026-09-25）—— 本方法就是飞书的那个决定：

        - 渲染：:func:`shepherd.gateway.feishu_card.render_rich`（卡片 JSON 的
          **唯一**落脚点；终态卡 / 审批卡 / 非本体卡都在那里）
        - 发送：``msg_type='interactive'``（飞书 API 的富形态名 —— 只在飞书侧出现）

        ``form`` 是**意图**（:class:`shepherd.message_form.RichForm`）或已渲染好的
        卡片 dict（历史调用方）；返回值与 :meth:`send_message` 同形（``SendResult``，
        失败**不抛** —— 审批等上层据此判定成败）。

        ``reply_to``（可选）⇒ 作为该消息的**话题回复**发出（审批卡跟随本轮群话题）。
        话题回复失败 ⇒ **回落普通发送**（审批卡必须让人类看见，绝不因话题失败丢卡）。

        其他平台**不一定**是卡片：见 :meth:`PlatformAdapter.send_rich` 的默认实现
        （无富形态 ⇒ 回落文本，消息绝不丢）。
        """
        from .feishu_card import FEISHU_RICH_MSG_TYPE, render_rich

        card = render_rich(form)
        content = _json.dumps(card, ensure_ascii=False)
        if reply_to:
            replied = await self.reply_message(
                reply_to,
                content,
                msg_type=FEISHU_RICH_MSG_TYPE,
                reply_in_thread=reply_in_thread,
            )
            if getattr(replied, "success", False):
                return replied
            # 话题不可用 / 回复失败 ⇒ 回落普通发送（不丢审批卡）
        return await self.send_message(
            target, content, msg_type=FEISHU_RICH_MSG_TYPE
        )

    async def send_message(
        self, target: str, content: str, msg_type: str = "text",
        card_template: Optional[dict] = None,
    ) -> SendResult:
        """Send a message to a Feishu chat or user.

        Args:
            target: Feishu ``chat_id`` or ``open_id``.
            content: Message body.
            msg_type: Message format
                - ``'text'``       → plain text (default, unchanged)
                - ``'markdown'``   → wrapped as interactive card with
                                     ``markdown`` element
                - ``'post'``       → rich post format (content as JSON string)
                - ``'card'``       → interactive card (requires
                                     ``card_template``)
            card_template: JSON dict for ``msg_type='card'``.

        Returns:
            ``SendResult`` with the Feishu ``message_id`` on success.
        """
        try:
            token = await _fetch_tenant_token(self.app_id, self.app_secret)
        except Exception as exc:
            return SendResult(success=False, error=f"Auth failed: {exc}")

        # ── Build content payload per msg_type ──
        content_payload, api_msg_type = _content_payload(content, msg_type, card_template)

        payload: dict[str, Any] = {
            "receive_id": target,
            "msg_type": api_msg_type,
            "content": content_payload,
        }

        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        }

        # Determine receive_id_type
        if target.startswith("oc_"):
            receive_id_type = "chat_id"
        elif target.startswith("ou_"):
            receive_id_type = "open_id"
        else:
            receive_id_type = "chat_id"

        url = f"{self.base_url}/im/v1/messages"
        params = {"receive_id_type": receive_id_type}

        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
                resp = await client.post(
                    url, json=payload, headers=headers, params=params
                )
        except httpx.HTTPError as exc:
            return SendResult(success=False, error=f"HTTP error: {exc}")

        # ⚠️ 不要用 resp.raise_for_status()：非 2xx 时 httpx 的异常串里**只有**
        # "Client error '400 Bad Request' for url …"，飞书返回的 code/msg 全被丢掉，
        # 投递失败无法归因（2026-09-20 事故 docs/contracts/a2a-contract.md §四之二：日志只留下 400 的 URL，
        # 真实原因是 code=230001 invalid receive_id，查了两轮才定位）。
        # 这里把**响应体原文**带进 error，代价是错误串长一点，收益是可归因。
        # 注意：飞书 API 级错误（如 post 内容非法）是 HTTP 200 + code != 0 ⇒ 仍走
        # 下面的 code 分支与 post→text 兜底，本次改动不改变该路径。
        # 注意：status_code 必须是**真的 int** 才判定 —— httpx.Response 恒为 int；
        # 非 int（测试替身 / 非 httpx 响应对象）表示「判不出状态码」，按旧行为
        # 继续走 code 分支，不做任何新的失败判定（旧代码的 raise_for_status()
        # 对这些对象同样是 no-op）。
        status = getattr(resp, "status_code", None)
        if isinstance(status, int) and status >= 400:
            return SendResult(
                success=False,
                error=f"HTTP {status}: {str(getattr(resp, 'text', ''))[:500]}",
            )
        try:
            data = resp.json()
        except Exception as exc:  # noqa: BLE001 - 非 JSON 响应体
            return SendResult(
                success=False,
                error=f"HTTP {status}: invalid JSON body: {exc}",
            )

        if data.get("code") != 0:
            error_msg = f"Feishu IM error: code={data.get('code')} msg={data.get('msg')}"
            # ── post → text fallback (v2.1) ──
            # When Feishu rejects a malformed post payload, retry as plain text.
            if api_msg_type == "post" and _POST_CONTENT_INVALID_RE.search(
                data.get("msg", "")
            ):
                fallback_payload: dict[str, Any] = {
                    "receive_id": target,
                    "msg_type": "text",
                    "content": _json.dumps({"text": content}),
                }
                try:
                    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client2:
                        fb_resp = await client2.post(
                            url, json=fallback_payload, headers=headers, params=params
                        )
                        fb_resp.raise_for_status()
                        fb_data = fb_resp.json()
                except httpx.HTTPError as fb_exc:
                    return SendResult(
                        success=False,
                        error=f"Post→text fallback failed: {fb_exc} (original: {error_msg})",
                        raw=data,
                    )
                if fb_data.get("code") != 0:
                    return SendResult(
                        success=False,
                        error=f"Post→text fallback also failed: code={fb_data.get('code')} msg={fb_data.get('msg')} (original: {error_msg})",
                        raw=fb_data,
                    )
                return SendResult(
                    success=True,
                    message_id=fb_data.get("data", {}).get("message_id", ""),
                    raw=fb_data,
                )
            return SendResult(
                success=False,
                error=error_msg,
                raw=data,
            )

        return SendResult(
            success=True,
            message_id=data.get("data", {}).get("message_id", ""),
            raw=data,
        )

    async def reply_message(
        self,
        message_id: str,
        content: str,
        msg_type: str = "text",
        *,
        card_template: Optional[dict] = None,
        reply_in_thread: bool = True,
    ) -> SendResult:
        """回复指定消息（可**以话题形式**回复）· Reply to a message, optionally in a thread.

        ``POST /open-apis/im/v1/messages/{message_id}/reply``

        为什么要它（设计 §L2.9 ②）::

            本体对**非本体卡片**的回复 / 总结 ⇒ 挂在**该卡片的话题**里
            ⇒ **不污染主线会话**（人类可选择展开看，不强制打扰）。

        Args:
            message_id: 被回复的消息（本卡场景 = 非本体卡片的 ``message_id``）
            content: 正文（语义与 :meth:`send_message` 的 ``content`` 一致）
            msg_type: 同 :meth:`send_message`（``text`` / ``markdown`` / ``card`` …）
            card_template: ``msg_type='card'`` 时的卡片 JSON
            reply_in_thread: 是否以**话题**形式回复（默认是）

        Returns:
            ``SendResult`` —— 成功带**新消息**的 ``message_id``。

        ⚠️ 平台可能**不支持话题**（群未开话题 ``230071`` / 已聚合消息 ``230072``）：
            本方法**如实返回失败**（错误串里保留飞书原始 code/msg），
            由投递层退一步改成普通引用回复 —— 适配器**不替调用方猜**，
            也不静默降级（静默降级会把「话题没开」变成一件没人知道的事）。
        """
        if not message_id:
            return SendResult(success=False, error="missing message_id")
        try:
            token = await _fetch_tenant_token(self.app_id, self.app_secret)
        except Exception as exc:
            return SendResult(success=False, error=f"Auth failed: {exc}")

        content_payload, api_msg_type = _content_payload(content, msg_type, card_template)
        payload: dict[str, Any] = {
            "content": content_payload,
            "msg_type": api_msg_type,
            "reply_in_thread": bool(reply_in_thread),
        }
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        }
        url = f"{self.base_url}/im/v1/messages/{message_id}/reply"

        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
                resp = await client.post(url, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            return SendResult(success=False, error=f"HTTP error: {exc}")

        # 与 send_message 同一纪律：**不**用 raise_for_status —— 它会把飞书的
        # code/msg 全丢掉，失败无法归因（2026-09-20 事故的教训）。
        status = getattr(resp, "status_code", None)
        if isinstance(status, int) and status >= 400:
            return SendResult(
                success=False,
                error=f"HTTP {status}: {str(getattr(resp, 'text', ''))[:500]}",
            )
        try:
            data = resp.json()
        except Exception as exc:  # noqa: BLE001 - 非 JSON 响应体
            return SendResult(
                success=False,
                error=f"HTTP {status}: invalid JSON body: {exc}",
            )
        if data.get("code") != 0:
            return SendResult(
                success=False,
                error=f"Feishu reply error: code={data.get('code')} msg={data.get('msg')}",
                raw=data,
            )
        return SendResult(
            success=True,
            message_id=data.get("data", {}).get("message_id", ""),
            raw=data,
        )

    # ── reactions ──────────────────────────────────────

    async def send_reaction(self, message_id: str, emoji: str) -> SendResult:
        """Add an emoji reaction to a message.

        Calls ``POST /open-apis/im/v1/messages/{message_id}/reactions``
        with ``{"reaction_type": {"emoji_type": emoji}}``.

        Note: ``emoji`` is the Feishu *emoji_type key* (e.g. ``Typing``,
        ``CrossMark``, ``THUMBSUP``), **not** a Unicode character.  Feishu
        returns a ``reaction_id`` which is stored in ``SendResult.message_id``
        and must be passed to ``remove_reaction`` later.

        Returns:
            ``SendResult`` — success=True + ``reaction_id`` on success;
            success=False + error description otherwise.
        """
        if not message_id:
            return SendResult(success=False, error="missing message_id")
        try:
            token = await _fetch_tenant_token(self.app_id, self.app_secret)
        except Exception as exc:
            return SendResult(success=False, error=f"Auth failed: {exc}")

        url = f"{self.base_url}/im/v1/messages/{message_id}/reactions"
        payload = {"reaction_type": {"emoji_type": emoji}}
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        }

        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
                resp = await client.post(url, json=payload, headers=headers)
                resp.raise_for_status()
                data = resp.json()
        except httpx.HTTPError as exc:
            return SendResult(success=False, error=f"HTTP error: {exc}")

        if data.get("code") != 0:
            return SendResult(
                success=False,
                error=(
                    f"Feishu reaction error: code={data.get('code')} "
                    f"msg={data.get('msg')}"
                ),
                raw=data,
            )
        return SendResult(
            success=True,
            message_id=(data.get("data") or {}).get("reaction_id", ""),
            raw=data,
        )

    async def remove_reaction(self, message_id: str, reaction_id: str) -> bool:
        """Remove a previously-added reaction.

        Calls ``DELETE /open-apis/im/v1/messages/{message_id}/reactions/{reaction_id}``.

        Failures (expired reaction_id, recalled message, …) are silent —
        the caller must never have this raise into the main message flow.
        """
        if not message_id or not reaction_id:
            return False
        try:
            token = await _fetch_tenant_token(self.app_id, self.app_secret)
        except Exception:
            return False

        url = (
            f"{self.base_url}/im/v1/messages/{message_id}"
            f"/reactions/{reaction_id}"
        )
        headers = {"Authorization": f"Bearer {token}"}

        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
                resp = await client.delete(url, headers=headers)
                resp.raise_for_status()
                data = resp.json()
        except httpx.HTTPError:
            return False

        return data.get("code") == 0

    # ── processing-status hooks ────────────────────────

    async def on_processing_start(self, inbound: InboundMessage) -> None:
        """收到用户消息 → 在用户原消息上加「正在输入」reaction 回执。

        幂等：message_id 已在 ``_pending_reactions``（如 run_feishu 探测
        路径已加过）则跳过，防止双触发。
        """
        if not inbound.message_id:
            return
        if inbound.message_id in self._pending_reactions:
            return
        result = await self.send_reaction(
            inbound.message_id, _REACTION_IN_PROGRESS
        )
        if result.success and result.message_id:
            self._pending_reactions[inbound.message_id] = result.message_id
            while len(self._pending_reactions) > _REACTION_CACHE_MAX:
                self._pending_reactions.popitem(last=False)

    async def on_processing_complete(
        self, inbound: InboundMessage, outcome: str
    ) -> None:
        """消息处理结束 → 移除「正在输入」reaction；失败时补叉号徽章。

        移除失败时**保留** handle 并直接 return（可重试路径）：既避免 UI
        同时呈现「处理中」与「完成/失败」的矛盾状态，也让残留的 Typing
        徽章在后续同 message_id 触发 complete 时仍有机会被清掉。
        保留 handle 还有第二个好处：``on_processing_start`` 的幂等判断按
        message_id 命中（仍在 ``_pending_reactions``）→ 重投重试场景不叠
        第二个 Typing，正是期望行为。
        """
        reaction_id = self._pending_reactions.get(inbound.message_id)
        if reaction_id:
            ok = await self.remove_reaction(inbound.message_id, reaction_id)
            if not ok:
                return  # Typing 未能移除 → 保留 handle（LRU 兜底）且不叠 CrossMark
            self._pending_reactions.pop(inbound.message_id, None)
        if outcome == PROCESSING_FAILURE:
            await self.send_reaction(inbound.message_id, _REACTION_FAILURE)

    # ── metadata ──────────────────────────────────────

    def send_message_sync(self, target: str, content: str, msg_type: str = "text") -> None:
        """Synchronous wrapper for send_message (used by StatusReporter).

        Creates a temporary event loop in a new thread — safe to call from
        any context (sync callback, async handler, etc.).
        """
        import concurrent.futures
        def _run():
            return asyncio.run(self.send_message(target, content, msg_type))
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(_run).result(timeout=15)

    # ── 消息编辑 · Message editing（可选能力，能力探测判据在 adapter_base）──

    def edit_message(self, message_id: str, content: str, *, msg_type: str = "text") -> bool:
        """就地编辑既有消息 · Edit an already-sent message in place.

        底层 = **飞书「更新消息」接口**：
        ``PUT /open-apis/im/v1/messages/:message_id``，body
        ``{"msg_type": <形态>, "content": "<该形态对应的 JSON 串>"}``。形态翻译复用
        :func:`_content_payload`（与发送同**一个**翻译点 —— 两份实现必然漂移）。

        ⚠️ **PUT，不是 PATCH**：PATCH 是**卡片**更新接口，对 text 消息返回
        ``400/230001 … This message is NOT a card``。
        ⚠️ ``msg_type`` **必填**且必须与 ``content`` 结构匹配（缺 ⇒ ``400/99992402``，
        错配 ⇒ ``400/230001``）。

        尝试策略（设计 docs/design/ack-and-status.md §2.8.2 ④）：

        - **首次 ＋ 重试 2 次**（共 :data:`EDIT_MAX_ATTEMPTS` 次），短退避
        - **永久错误**（:data:`EDIT_PERMANENT_CODES`）**首次即放弃** —— 重试不可能成功，
          白跑只会让调用方更晚降级（实测：一条消息最多编辑 20 次，第 21 次永久失败）
        - **不抛异常**：失败返回 ``False``，原因留在 :attr:`last_edit_error`，
          **降级由调用方决定**（本层不越权替它决定策略）

        注意：**同一条消息必须串行编辑**（实测 20–30 并发编辑同一消息触发
        ``HTTP 500/code 2200`` 服务端竞态）—— 调用方负责串行化。

        Returns:
            ``True`` = 已就地编辑（消息 id 与位置不变）；``False`` = 失败（调用方须降级）。
        """
        if not message_id:
            self.last_edit_error = "empty message_id"
            return False

        import concurrent.futures

        def _run() -> bool:
            return asyncio.run(
                self._edit_message_async(message_id, content, msg_type=msg_type)
            )

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                return bool(pool.submit(_run).result(timeout=30))
        except Exception as exc:  # noqa: BLE001 - 编辑失败一律降级，绝不抛给调用方
            self.last_edit_error = f"edit call failed: {exc}"
            return False

    async def _edit_message_async(
        self, message_id: str, content: str, *, msg_type: str = "text"
    ) -> bool:
        """编辑接口的异步实现（含重试分类）· Async core of :meth:`edit_message`."""
        try:
            token = await _fetch_tenant_token(self.app_id, self.app_secret)
        except Exception as exc:  # noqa: BLE001 - 认证失败 ⇒ 降级（不重试）
            self.last_edit_error = f"auth failed: {exc}"
            return False

        content_payload, api_msg_type = _content_payload(content, msg_type)
        payload: dict[str, Any] = {"msg_type": api_msg_type, "content": content_payload}
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        }
        url = f"{self.base_url}/im/v1/messages/{message_id}"

        for attempt in range(EDIT_MAX_ATTEMPTS):
            outcome = "transient"
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
                    resp = await client.put(url, json=payload, headers=headers)
            except httpx.HTTPError as exc:
                # 网络层失败 ⇒ 瞬时（可重试）；原因照样留痕
                self.last_edit_error = f"HTTP error: {exc}"
            else:
                # 与 send_message 同一纪律：**不用 raise_for_status()** —— 否则
                # 飞书返回的 code/msg 全被丢掉，编辑失败无法归因。
                status = getattr(resp, "status_code", None)
                try:
                    data = resp.json()
                except Exception:  # noqa: BLE001 - 响应体不可解析：判不出成功 ⇒ 保守重试
                    self.last_edit_error = f"HTTP {status}: invalid JSON body"
                else:
                    outcome = classify_edit_response(status, data)
                    if outcome == "ok":
                        self.last_edit_error = ""
                        return True
                    self.last_edit_error = _edit_error_text(status, data)
            if outcome == "permanent":
                return False
            if attempt < EDIT_MAX_ATTEMPTS - 1:
                await asyncio.sleep(EDIT_RETRY_BACKOFF_SEC * (attempt + 1))
        return False

    def platform_name(self) -> str:
        return "feishu"

    # ── 原生思考过程 · Native CoT（``im/v1/message_cot``）──────────────
    #
    # 生命周期（设计 `ack-and-status.md` §2.13）：
    #   POST /im/v1/message_cot                     建气泡 → {cot_id, message_id}
    #   PUT  /im/v1/message_cot                     追加事件（单批 ≤50，增量）
    #   POST /im/v1/message_cot/complete/{cot_id}   收尾（客户端不再 Working）
    #
    # 🔴 三个接口**都不是**消息发送：不发 ``msg_type``、不产生聊天消息正文。
    #    它们是「这条回复的思考过程」这一独立面 ⇒ 生命周期与编排全在
    #    :mod:`shepherd.gateway.feishu_cot`，本层只做 HTTP + 错误归因。
    # 🔴 **不抛异常**：失败返回 ``False`` / ``None``，原因留在 ``last_cot_error``
    #    —— 调用方（状态层）据此回落，绝不让 CoT 失败影响工具执行与最终回复。

    async def cot_create(
        self, chat_id: str, *, origin_message_id: str = ""
    ) -> Optional[dict]:
        """建一条思考过程气泡 · Create a CoT message.

        Args:
            chat_id: 目标会话（``receive_id_type`` **只能是** ``chat_id``）。
            origin_message_id: 可选，气泡挂在某条消息的话题下（留空 = 会话主线）。

        Returns:
            ``{"cot_id": …, "message_id": …}``；失败 ⇒ ``None``（原因见
            :attr:`last_cot_error`）。
        """
        if not chat_id:
            self.last_cot_error = "empty chat_id"
            return None
        try:
            token = await _fetch_tenant_token(self.app_id, self.app_secret)
        except Exception as exc:  # noqa: BLE001 - 认证失败 ⇒ 降级（不重试）
            self.last_cot_error = f"auth failed: {exc}"
            return None
        body: dict[str, Any] = {
            "receive_id": chat_id,
            "cot_hidden": False,
            "enable_badge": False,
            "update_feed_rank": False,
        }
        if origin_message_id:
            body["origin_message_id"] = origin_message_id
        url = f"{self.base_url}/im/v1/message_cot"
        params = {"receive_id_type": "chat_id"}
        headers = self._json_headers(token)
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
                resp = await client.post(url, params=params, json=body, headers=headers)
                data = resp.json()
        except Exception as exc:  # noqa: BLE001 - 网络 / 解析失败一律降级
            self.last_cot_error = f"HTTP error: {exc}"
            return None
        if not isinstance(data, dict) or data.get("code") not in (0, None):
            self.last_cot_error = _cot_error_text(data)
            return None
        payload = data.get("data") or {}
        cot_id = str(payload.get("cot_id") or "")
        message_id = str(payload.get("message_id") or "")
        if not cot_id:
            self.last_cot_error = f"create returned no cot_id: {payload!r}"
            return None
        self.last_cot_error = ""
        return {"cot_id": cot_id, "message_id": message_id}

    async def cot_write(
        self, cot_id: str, message_id: str, events: list[dict]
    ) -> bool:
        """追加一批事件（增量；单批 ≤50，由调用方保证）· Append events."""
        if not cot_id or not events:
            self.last_cot_error = "empty cot_id or events"
            return False
        try:
            token = await _fetch_tenant_token(self.app_id, self.app_secret)
        except Exception as exc:  # noqa: BLE001
            self.last_cot_error = f"auth failed: {exc}"
            return False
        body = {"cot_id": cot_id, "message_id": message_id, "events": list(events)}
        headers = self._json_headers(token)
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
                resp = await client.put(
                    f"{self.base_url}/im/v1/message_cot", json=body, headers=headers
                )
                data = resp.json()
        except Exception as exc:  # noqa: BLE001
            self.last_cot_error = f"HTTP error: {exc}"
            return False
        if isinstance(data, dict) and data.get("code") in (0, None):
            self.last_cot_error = ""
            return True
        self.last_cot_error = _cot_error_text(data)
        return False

    async def cot_complete(
        self, cot_id: str, message_id: str, *, reason: str = "done"
    ) -> bool:
        """收尾（客户端据此停止「Working」）· Complete the CoT message."""
        if not cot_id:
            self.last_cot_error = "empty cot_id"
            return False
        try:
            token = await _fetch_tenant_token(self.app_id, self.app_secret)
        except Exception as exc:  # noqa: BLE001
            self.last_cot_error = f"auth failed: {exc}"
            return False
        url = f"{self.base_url}/im/v1/message_cot/complete/{cot_id}"
        params = {"message_id": message_id, "reason": reason}
        headers = self._json_headers(token)
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(10.0)) as client:
                resp = await client.post(url, params=params, headers=headers)
                data = resp.json()
        except Exception as exc:  # noqa: BLE001
            self.last_cot_error = f"HTTP error: {exc}"
            return False
        if isinstance(data, dict) and data.get("code") in (0, None):
            self.last_cot_error = ""
            return True
        self.last_cot_error = _cot_error_text(data)
        return False

    # ── CoT 同步包装 · Sync wrappers（状态层在同步上下文里调用）──────────

    def cot_create_sync(self, chat_id: str, *, origin_message_id: str = "") -> Optional[dict]:
        """同步版 :meth:`cot_create`（任何上下文可调；失败 ⇒ ``None``）."""
        return self._cot_sync(
            lambda: self.cot_create(chat_id, origin_message_id=origin_message_id),
            default=None,
        )

    def cot_write_sync(self, cot_id: str, message_id: str, events: list[dict]) -> bool:
        """同步版 :meth:`cot_write`（失败 ⇒ ``False``）."""
        return bool(self._cot_sync(
            lambda: self.cot_write(cot_id, message_id, events), default=False
        ))

    def cot_complete_sync(
        self, cot_id: str, message_id: str, *, reason: str = "done"
    ) -> bool:
        """同步版 :meth:`cot_complete`（失败 ⇒ ``False``）."""
        return bool(self._cot_sync(
            lambda: self.cot_complete(cot_id, message_id, reason=reason),
            default=False,
        ))

    def _cot_sync(self, factory: Any, *, default: Any, timeout: float = 15.0) -> Any:
        """在新线程里跑一个协程（与 ``send_message_sync`` 同一手法）· Run sync.

        为什么另起线程 + ``asyncio.run``：状态层（工具回调）可能已在事件循环
        线程 / 普通线程里，两种上下文都不能直接 ``run_until_complete``。
        """
        import concurrent.futures

        def _run() -> Any:
            return asyncio.run(factory())

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(_run).result(timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - 超时 / 线程失败 ⇒ 降级
            self.last_cot_error = f"cot sync call failed: {exc}"
            return default

    @staticmethod
    def _json_headers(token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        }
