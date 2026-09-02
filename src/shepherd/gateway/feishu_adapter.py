"""FeishuAdapter — Feishu (Lark) platform adapter.

Implements ``PlatformAdapter`` for Feishu's OpenAPI:
- WebSocket long-connection event ingestion (recommended)
- Webhook callback (backup)
- Message sending via IM v1 API
- Signature verification
- Group-chat @-mention extraction

Design: Phase 2 Gateway 架构 §3
Feishu Bot Code Standards: 飞书机器人代码规范
"""

from __future__ import annotations

import asyncio
import hashlib
import json as _json
import os
import time
from collections import OrderedDict
from typing import Any, Optional

import re as _re

import httpx

from shepherd.gateway.adapter_base import (
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
)

# ── constants ─────────────────────────────────────────

FEISHU_BASE = "https://open.feishu.cn/open-apis"

# LRU cache size for fetched message text (reply-to context)
_FEISHU_MESSAGE_TEXT_CACHE_SIZE = 512

# Post-content format error regex (for send_message fallback)
_POST_CONTENT_INVALID_RE = _re.compile(
    r"content format of the post type is incorrect", _re.IGNORECASE
)

# Feishu token cache (module-level, refreshed on expiry)
_token_cache: dict = {"token": "", "expires_at": 0.0}


async def _fetch_tenant_token(app_id: str, app_secret: str) -> str:
    """Obtain a tenant_access_token, with caching."""
    now = time.time()
    if _token_cache["token"] and _token_cache["expires_at"] > now + 60:
        return _token_cache["token"]

    url = f"{FEISHU_BASE}/auth/v3/tenant_access_token/internal"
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

    # ── image — try alt text first ──
    if msg_type == "image":
        alt = parsed.get("text", "") or parsed.get("alt", "")
        return alt or "[图片 / Image]"

    # ── file / audio / media — include file_name when present ──
    if msg_type in ("file", "audio", "media"):
        file_name = parsed.get("file_name", "")
        labels = {"file": "文件", "audio": "语音", "media": "媒体"}
        label = labels.get(msg_type, "附件")
        if file_name:
            return f"[{label}: {file_name}]"
        return f"[{label}]"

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
            ],
            [...]  # more paragraphs
          ]
        }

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
                parts.append("[图片]")
            elif tag == "media":
                parts.append("[媒体]")
            elif tag == "emotion":
                parts.append("[表情]")
            # ignore other tags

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

    def __init__(self, app_id: str, app_secret: str):
        self.app_id = app_id
        self.app_secret = app_secret
        self._message_text_cache: OrderedDict[str, Optional[str]] = OrderedDict()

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
            url = f"{FEISHU_BASE}/im/v1/messages/{message_id}"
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
        chat_type = msg.get("chat_type", "dm")
        sender_id = sender.get("sender_id", {}).get("open_id", "")

        # Parse content — v2.1 unified extraction with @mention resolution
        content_str = msg.get("content", "")
        content_type = msg.get("message_type", "text")
        mentions_map = _build_mentions_map(event)
        text_content = _extract_text_from_content(content_str, content_type, mentions_map)

        # Parse mentions (group chat only)
        mentions: list[str] = []
        if chat_type == "group":
            for mention in event.get("mentions", []):
                mid = mention.get("id", {}).get("open_id", "")
                if mid:
                    mentions.append(mid)

        # Extract reply context — fetch quoted message text · 获取引用消息原文
        reply_to: Optional[str] = None
        reply_to_text: Optional[str] = None
        parent_id = msg.get("parent_id", "")
        if parent_id:
            reply_to = parent_id
            reply_to_text = await self._fetch_message_text(parent_id)

        # Inject quoted message text if replying · 注入引用消息原文
        if reply_to_text:
            snippet = reply_to_text[:500]
            text_content = f'[引用] {snippet}\n---\n{text_content}'

        return InboundMessage(
            platform="feishu",
            message_id=message_id,
            user_id=sender_id,
            chat_id=chat_id,
            chat_type=chat_type,
            content=text_content,
            content_type=content_type,
            mentions=mentions,
            reply_to=reply_to,
            reply_to_text=reply_to_text,
            raw_payload=event_data,
            timestamp=float(msg.get("create_time", "0")) / 1000.0
            if msg.get("create_time")
            else time.time(),
        )

    async def extract_user(self, raw: dict) -> PlatformUser:
        """Extract sender identity from a Feishu event.

        Uses ``event.sender.sender_id.open_id`` as the canonical user ID.
        """
        # Marshal SDK objects if needed
        try:
            from lark_oapi.core.json import JSON as LarkJSON
            event_data = _json.loads(LarkJSON.marshal(raw))
        except (ImportError, TypeError, _json.JSONDecodeError):
            event_data = raw if isinstance(raw, dict) else {}

        sender = event_data.get("event", {}).get("sender", {})
        sender_id = sender.get("sender_id", {})

        user_id = sender_id.get("open_id", "")
        display_name = sender_id.get("name", "")

        return PlatformUser(
            user_id=user_id,
            display_name=display_name,
            platform="feishu",
            raw=sender,
        )

    # ── egress ────────────────────────────────────────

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
        if msg_type == "text":
            content_payload = _json.dumps({"text": content})
            api_msg_type = "text"

        elif msg_type == "markdown":
            # Hermes-style: use `post` + `md` elements.
            # Renders inline in the chat stream — no card wrapper.
            content_payload = _build_markdown_post_payload(content)
            api_msg_type = "post"

        elif msg_type == "post":
            # content is expected to be a complete post JSON string
            content_payload = content
            api_msg_type = "post"

        elif msg_type == "card" and card_template:
            content_payload = _json.dumps(card_template, ensure_ascii=False)
            api_msg_type = "interactive"

        elif msg_type == "interactive":
            # Passthrough — content is the complete card JSON
            content_payload = content
            api_msg_type = "interactive"

        else:
            # Fallback: plain text
            content_payload = _json.dumps({"text": content})
            api_msg_type = "text"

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

        url = f"{FEISHU_BASE}/im/v1/messages"
        params = {"receive_id_type": receive_id_type}

        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
                resp = await client.post(
                    url, json=payload, headers=headers, params=params
                )
                resp.raise_for_status()
                data = resp.json()
        except httpx.HTTPError as exc:
            return SendResult(success=False, error=f"HTTP error: {exc}")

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

    async def send_reaction(self, message_id: str, emoji: str) -> None:
        """Add an emoji reaction to a message.

        Note: Feishu OpenAPI does not have a native reaction endpoint.
        This is a no-op for now; reactions can be sent via the IM
        message API if needed in the future.
        """
        # Feishu IM API currently has no reaction endpoint.
        # Placeholder for future implementation.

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

    def platform_name(self) -> str:
        return "feishu"
