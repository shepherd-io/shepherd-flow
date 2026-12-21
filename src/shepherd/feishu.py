"""Feishu (Lark) integration — tenant token and IM message delivery.

Reads ``FEISHU_APP_ID`` / ``FEISHU_APP_SECRET`` from environment variables, and
``FEISHU_BASE_URL`` for the API **domain**（Lark 国际版 / 自建网关 —— 留空 = 官方
开放平台域名）。

设计：``docs/design/configuration.md`` §7.1「飞书域名」。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Optional

import json as _json

import httpx

from shepherd.providers.provider_dialect import normalize_base_url

#: 官方飞书开放平台域名（默认值）· Official Feishu OpenAPI base URL.
#: 🔴 本仓官方飞书域名的**唯一**字面量出处 —— 其它模块一律从这里取
#: （抄第二份 ⇒ 改一处漏一处，Lark 国际版就会「鉴权失败」得莫名其妙）。
FEISHU_BASE = "https://open.feishu.cn/open-apis"

#: 飞书域名覆盖的环境变量名 · Env var overriding the Feishu base URL.
#: 与模型端点（``SHEPHERD_BASE_URL``）**同构**：属实例配置，写进 ``profile.env``
#: （systemd ``EnvironmentFile=`` 加载），安装器只留键名（生效空行）、不写值。
FEISHU_BASE_ENV_VAR = "FEISHU_BASE_URL"


class FeishuError(Exception):
    """Raised when a Feishu API call fails."""


class FeishuConfigError(FeishuError):
    """``FEISHU_BASE_URL`` 取值非法 · The configured Feishu base URL is invalid.

    在**启动期**（构造适配器）或**首次出站前**抛出，**绝不**静默退回官方域名：
    Lark 国际版实例退回官方域名的现象是「鉴权失败」，与真正的原因
    （域名填错）隔着一层，反而更难查。
    """


def resolve_feishu_base(environ: Mapping[str, str] | None = None) -> str:
    """生效飞书域名（前缀）· Effective Feishu base URL.

    ``FEISHU_BASE_URL``（归一化 + 校验后）> :data:`FEISHU_BASE`（官方域名，留空时）。
    归一化 / 校验**复用** :func:`shepherd.providers.provider_dialect.normalize_base_url`
    —— http/https、必须有主机名、禁 URL 内嵌凭据 / query / fragment、去尾 ``/``。
    判据只写一份，doctor 与运行时不会漂移。

    Raises:
        FeishuConfigError: 取值非法（错误文案点明原因 + 改法），不静默退回默认值。
    """
    env = os.environ if environ is None else environ
    raw = str(env.get(FEISHU_BASE_ENV_VAR) or "").strip()
    if not raw:
        return FEISHU_BASE
    base, error = normalize_base_url(raw, label="飞书域名")
    if error:
        raise FeishuConfigError(
            f"{FEISHU_BASE_ENV_VAR} 取值非法：{error}"
            f"（留空 = 官方域名 {FEISHU_BASE}；"
            "Lark 国际版示例 https://open.larksuite.com/open-apis）"
        )
    return base


def _base_for(credentials: object | None = None) -> str:
    """凭据对象自带 ``base_url`` 时用它，否则按进程环境解析（历史口径）。"""
    override = str(getattr(credentials, "base_url", "") or "").strip()
    return override.rstrip("/") if override else resolve_feishu_base()


async def get_tenant_token(credentials: object | None = None) -> str:
    """Fetch a tenant_access_token from Feishu.

    Args:
        credentials: Optional credential object carrying ``app_id`` / ``app_secret``
            (e.g. :class:`shepherd.feishu_credentials.FeishuCredentials` resolved for
            the job owner). ``None`` ⇒ read ``FEISHU_APP_ID`` / ``FEISHU_APP_SECRET``
            from the **process** environment (historical behavior).

    Returns:
        The tenant_access_token string.

    Raises:
        FeishuError: If credentials are missing or the API call fails.
    """
    if credentials is None:
        app_id = os.getenv("FEISHU_APP_ID")
        app_secret = os.getenv("FEISHU_APP_SECRET")
    else:
        app_id = str(getattr(credentials, "app_id", "") or "").strip()
        app_secret = str(getattr(credentials, "app_secret", "") or "").strip()

    if not app_id or not app_secret:
        raise FeishuError(
            "FEISHU_APP_ID and FEISHU_APP_SECRET must be set in environment"
        )

    url = f"{_base_for(credentials)}/auth/v3/tenant_access_token/internal"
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


async def send_message(
    chat_id: str, text: str, *, credentials: object | None = None
) -> dict:
    """Send a text message to a Feishu chat.

    Args:
        chat_id: The target chat_id (or open_id / user_id).
        text: The message body (plain text).
        credentials: Optional credential object (owner-scoped delivery seam).
            ``None`` ⇒ process environment (historical behavior).

    Returns:
        The parsed JSON response from Feishu.

    Raises:
        FeishuError: If the API call fails.
    """
    token = await get_tenant_token(credentials)

    url = f"{_base_for(credentials)}/im/v1/messages"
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


async def send_interactive_card(
    chat_id: str, card_json: dict, *, credentials: object | None = None
) -> dict:
    """Send an interactive card message to a Feishu chat.

    Args:
        chat_id: The target chat_id (or open_id / user_id).
        card_json: The card content dict (will be JSON-serialized).
        credentials: Optional credential object (owner-scoped delivery seam).
            ``None`` ⇒ process environment (historical behavior).

    Returns:
        The parsed JSON response from Feishu.

    Raises:
        FeishuError: If the API call fails.
    """
    token = await get_tenant_token(credentials)

    url = f"{_base_for(credentials)}/im/v1/messages"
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


async def reply_interactive_card(
    message_id: str,
    card_json: dict,
    *,
    reply_in_thread: bool = True,
    credentials: object | None = None,
) -> dict:
    """Reply to a message with an interactive card (optionally in-thread).

    Used by lifecycle cards that must land in the same topic as the triggering
    message. The caller falls back to a normal card send if the reply fails.
    """
    token = await get_tenant_token(credentials)

    url = f"{_base_for(credentials)}/im/v1/messages/{message_id}/reply"
    payload = {
        "msg_type": "interactive",
        "content": _json.dumps(card_json),
        "reply_in_thread": bool(reply_in_thread),
    }
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient() as client:
        try:
            resp = await client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise FeishuError(f"Failed to reply interactive card: {exc}") from exc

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
