"""Feishu (Lark) integration — tenant token and IM message delivery.

Reads FEISHU_APP_ID and FEISHU_APP_SECRET from environment variables.

Design: docs/design/gateway.md
"""

from __future__ import annotations

import os
from typing import Optional

import json as _json

import httpx

FEISHU_BASE = "https://open.feishu.cn/open-apis"


class FeishuError(Exception):
    """Raised when a Feishu API call fails."""


async def get_tenant_token() -> str:
    """Fetch a tenant_access_token from Feishu.

    Returns:
        The tenant_access_token string.

    Raises:
        FeishuError: If credentials are missing or the API call fails.
    """
    app_id = os.getenv("FEISHU_APP_ID")
    app_secret = os.getenv("FEISHU_APP_SECRET")

    if not app_id or not app_secret:
        raise FeishuError(
            "FEISHU_APP_ID and FEISHU_APP_SECRET must be set in environment"
        )

    url = f"{FEISHU_BASE}/auth/v3/tenant_access_token/internal"
    payload = {"app_id": app_id, "app_secret": app_secret}

    async with httpx.AsyncClient() as client:
        try:
            resp = await client.post(url, json=payload)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise FeishuError(f"Failed to fetch tenant token: {exc}") from exc

    data = resp.json()
    if data.get("code") != 0:
        raise FeishuError(
            f"Feishu auth error: code={data.get('code')} msg={data.get('msg')}"
        )

    return data["tenant_access_token"]


async def send_message(chat_id: str, text: str) -> dict:
    """Send a text message to a Feishu chat.

    Args:
        chat_id: The target chat_id (or open_id / user_id).
        text: The message body (plain text).

    Returns:
        The parsed JSON response from Feishu.

    Raises:
        FeishuError: If the API call fails.
    """
    token = await get_tenant_token()

    url = f"{FEISHU_BASE}/im/v1/messages"
    params = {"receive_id_type": "chat_id"}
    payload = {
        "receive_id": chat_id,
        "msg_type": "text",
        "content": _json.dumps({"text": text}),
    }
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient() as client:
        try:
            resp = await client.post(url, json=payload, headers=headers, params=params)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise FeishuError(f"Failed to send message: {exc}") from exc

    data = resp.json()
    if data.get("code") != 0:
        raise FeishuError(
            f"Feishu IM error: code={data.get('code')} msg={data.get('msg')}"
        )

    return data


async def send_interactive_card(chat_id: str, card_json: dict) -> dict:
    """Send an interactive card message to a Feishu chat.

    Args:
        chat_id: The target chat_id (or open_id / user_id).
        card_json: The card content dict (will be JSON-serialized).

    Returns:
        The parsed JSON response from Feishu.

    Raises:
        FeishuError: If the API call fails.
    """
    token = await get_tenant_token()

    url = f"{FEISHU_BASE}/im/v1/messages"
    params = {"receive_id_type": "chat_id"}
    payload = {
        "receive_id": chat_id,
        "msg_type": "interactive",
        "content": _json.dumps(card_json),
    }
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient() as client:
        try:
            resp = await client.post(url, json=payload, headers=headers, params=params)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise FeishuError(f"Failed to send interactive card: {exc}") from exc

    data = resp.json()
    if data.get("code") != 0:
        raise FeishuError(
            f"Feishu IM error: code={data.get('code')} msg={data.get('msg')}"
        )

    return data


async def send_approval_card(
    chat_id: str,
    title: str,
    body: str,
    actions: list[str],
    approval_id: str = "",
) -> dict:
    """Send a process approval card with action instructions.

    This uses text format with clear response codes rather than
    interactive card buttons (which require card.action.trigger event subscription).

    Args:
        chat_id: Target chat_id.
        title: Card title.
        body: Card body text.
        actions: List of action names (e.g. ['approve', 'reject', 'modify']).
        approval_id: The approval ID for response matching.

    Returns:
        Feishu API response.
    """
    action_lines = []
    for action in actions:
        if action == "approve":
            action_lines.append(f"• **Y-{approval_id}** — ✅ 批准")
        elif action == "reject":
            action_lines.append(f"• **N-{approval_id}** — ❌ 拒绝")
        elif action == "modify":
            action_lines.append(f"• **M-{approval_id}** — ✏️ 修改后继续")

    msg = (
        f"{title}\n\n"
        f"{body}\n\n"
        f"---\n"
        f"请回复以下代码来操作：\n"
        + "\n".join(action_lines) +
        f"\n\n⏰ 48小时后将再次提醒，72小时后自动标记为超时"
    )

    return await send_message(chat_id, msg)
