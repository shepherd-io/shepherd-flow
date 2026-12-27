"""网页入口 · 把网页账号接到内核身份账本（uid）。

真源：``docs/design/unified-uid.md`` §六「渠道接入契约」/ §八「迁移与兼容」。

为什么网页账号要改 uid
----------------------
用户名是 ``local`` 稳定范围（只在**本实例**内唯一，可改可重名）——按设计
§二「稳定范围决定职责」，它只能承担**登录路由**，不能承担身份。此前 Web 直接
拿用户名（或 ``identity_id`` 里的飞书 ``open_id``）当身份键，于是「同一个人经
Web 与飞书进入」会得到两段会话、两份记忆。本模块把网页入口接到内核铸币上：

    登录 / 首次使用
      → identity_id（ou_…，飞书 open_id）换出 union_id（on_…，tenant 级）
      → uid_res.resolve("feishu", [union_id, open_id], allow_create=True)
      → 没解析到 ⇒ uid_res.resolve("web", [("username", …)], allow_create=True,
                                   binding_only=True)
      → bind("web", "username", <username>, uid)   # 用户名只做登录路由
      → 写回 web_users.uid（只写 uid，旧列只读）

纪律 · Discipline
-----------------
- **不挡登录**：解析失败一律返回空串并记日志。身份是加值，不是登录的前置条件
  （§十.4「未识别不丢消息」的同一取向）。
- **幂等**：``web_users.uid`` 已有值就直接返回，不重复解析、不重复建号。
- **弱标识不自动合并**：用户名已绑到另一个 uid ⇒ 只记 WARNING，不改绑
  （``allow_move=True`` 必须人工确认）。
- **union_id 只是优化**：拿不到（应用没有 ``contact:user.base:readonly`` 权限、
  网络抖动、凭据缺失）就只用 ``open_id`` 建号 —— Web 先落地，等飞书入口用
  ``union_id`` 命中同一条绑定时自动收敛。
"""

from __future__ import annotations

import logging
import os
from typing import Any

from shepherd.feishu import resolve_feishu_base
from shepherd.feishu_credentials import resolve_feishu_credentials
from shepherd.identity_store import BindingConflict, IdentityStore, touch_last_seen
from shepherd.uid_res import UIDRes

logger = logging.getLogger(__name__)

#: 取 union_id 的总超时（秒）。登录路径上的网络调用不许久等。
UNION_ID_TIMEOUT = 3.0

#: 进程内缓存：``open_id → union_id``（只缓存命中的结果）。
_UNION_CACHE: dict[str, str] = {}

#: ``created_by`` 落进绑定表，运维据此分辨「谁建的绑定」。
CREATED_BY = "web-login"


async def feishu_union_id(
    open_id: str,
    *,
    profile: str | None = None,
    timeout: float = UNION_ID_TIMEOUT,
) -> str:
    """飞书 ``open_id`` → ``union_id``（**尽力而为**，失败返回空串，不抛）。

    走 OpenAPI ``GET /contact/v3/users/:user_id?user_id_type=open_id``；需要应用
    具备「获取用户基本信息」（``contact:user.base:readonly``）权限。权限不足 /
    用户不在应用可见范围 / 凭据缺失 ⇒ 返回空串，调用方回落 ``open_id``。

    凭据走单一真源 :func:`shepherd.feishu_credentials.resolve_feishu_credentials`
    （``FEISHU_APP_ID``/``_SECRET`` 环境变量 → per-profile JSON → 全局 JSON）。
    """
    open_id = (open_id or "").strip()
    # 只接受 open_id 形状：ou_… 才是应用内标识；on_… 已经是 union_id。
    if not open_id.startswith("ou_"):
        return ""
    cached = _UNION_CACHE.get(open_id)
    if cached:
        return cached

    try:
        app_id, app_secret = resolve_feishu_credentials(
            profile or os.environ.get("SHEPHERD_PROFILE") or None
        )
    except Exception as exc:  # noqa: BLE001 - 缺凭据不该让登录失败
        logger.info("[web-identity] 无飞书凭据，跳过 union_id 中转：%s", exc)
        return ""

    base = resolve_feishu_base()
    token = ""
    try:
        import aiohttp

        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=timeout)
        ) as session:
            async with session.post(
                f"{base}/auth/v3/tenant_access_token/internal",
                json={"app_id": app_id, "app_secret": app_secret},
            ) as resp:
                auth = await resp.json(content_type=None)
            token = str((auth or {}).get("tenant_access_token") or "")
            if not token:
                logger.warning(
                    "[web-identity][WARN] ⚠️ 取 tenant_access_token 失败"
                    "（code=%s），回落 open_id",
                    (auth or {}).get("code"),
                )
                return ""

            async with session.get(
                f"{base}/contact/v3/users/{open_id}",
                params={"user_id_type": "open_id"},
                headers={"Authorization": f"Bearer {token}"},
            ) as resp:
                data = await resp.json(content_type=None)
    except Exception as exc:  # noqa: BLE001 - 网络问题同样不该挡登录
        logger.warning(
            "[web-identity][WARN] ⚠️ 取 union_id 失败（%s），回落 open_id",
            type(exc).__name__,
        )
        return ""

    if (data or {}).get("code") != 0:
        logger.info(
            "[web-identity] union_id 不可得（code=%s，需 contact:user.base:readonly），"
            "回落 open_id",
            (data or {}).get("code"),
        )
        return ""

    union_id = str(
        (((data or {}).get("data") or {}).get("user") or {}).get("union_id") or ""
    ).strip()
    if union_id:
        _UNION_CACHE[open_id] = union_id
    return union_id


def resolve_uid(
    username: str,
    identity_id: str = "",
    *,
    union_id: str = "",
    db_path: str | None = None,
) -> str:
    """解析网页账号在内核里的 uid（含建号与绑定）。失败返回空串，不抛。

    Args:
        username: 网页登录名（**只做登录路由**，``local`` 级 claim）。
        identity_id: 账户上申报的另一个通道身份（飞书 ``open_id``），可为空。
        union_id: 由 :func:`feishu_union_id` 换出的 tenant 级标识，可为空。
        db_path: 身份库路径（缺省走 ``SHEPHERD_IDENTITY_DB`` / ``$SHEPHERD_HOME``）。
    """
    username = (username or "").strip()
    if not username:
        return ""
    identity_id = (identity_id or "").strip()
    union_id = (union_id or "").strip()

    try:
        with UIDRes(db_path=db_path) as resolver:
            uid = ""
            if identity_id:
                # 强 → 弱：union_id(tenant) 在 open_id(app) 之前，命中即停。
                claims: list[tuple[str, str]] = []
                if union_id:
                    claims.append(("union_id", union_id))
                claims.append(("open_id", identity_id))
                hit = resolver.resolve(
                    "feishu",
                    claims,
                    allow_create=True,
                    display_name=username,
                    created_by=CREATED_BY,
                )
                uid = hit.uid or ""

            if not uid:
                # 纯 Web 用户（没绑飞书）：username 是 local claim，
                # binding_only ⇒ 不许被当成全局 uid / handle。
                hit = resolver.resolve(
                    "web",
                    [("username", username)],
                    allow_create=True,
                    display_name=username,
                    created_by=CREATED_BY,
                    binding_only=True,
                )
                return hit.uid or ""

            _bind_web_username(resolver.store, username, uid)
            return uid
    except Exception as exc:  # noqa: BLE001 - 身份解析失败不许挡登录
        logger.warning("[web-identity][WARN] ⚠️ 解析 uid 失败（本次不写 uid）：%s", exc)
        return ""


def _bind_web_username(store: IdentityStore, username: str, uid: str) -> None:
    """把 ``web/username`` 绑到 uid（幂等）。冲突只记日志，**不改绑**。"""
    try:
        store.bind("web", "username", username, uid, created_by=CREATED_BY)
    except BindingConflict:
        bound = store.lookup_binding("web", "username", username)
        logger.warning(
            "[web-identity][WARN] ⚠️ 网页用户名 %s 已绑定到 uid=%s，本次身份是 uid=%s；"
            "不改绑（弱标识不自动合并，需人工确认）",
            username,
            bound.uid if bound else "?",
            uid,
        )


async def ensure_uid(
    store: Any,
    username: str,
    *,
    profile: str | None = None,
) -> str:
    """登录 / 首次使用时把账户接到 uid（幂等，永不抛）。

    ``web_users.uid`` 已有值 ⇒ 直接返回（重复登录不重复解析、不重复建号）。
    否则解析并**只写 uid 列**（:meth:`AuthStore.set_uid`）。

    Args:
        store: :class:`shepherd.plugins.platforms.web.auth.AuthStore`。
        username: 网页登录名。
        profile: 飞书凭据所属 profile（缺省取 ``SHEPHERD_PROFILE``）。
    """
    try:
        row = store.get_user(username)
        if row is None:
            return ""
        current = str(row["uid"] or "")
        if current:
            # 0.7.3 · #425：已有 uid 的登录照旧要盖 last_seen_at（幂等返回不等于不露面）。
            touch_last_seen(current)
            return current

        identity_id = str(row["identity_id"] or "")
        union_id = await feishu_union_id(identity_id, profile=profile) if identity_id else ""
        uid = resolve_uid(username, identity_id, union_id=union_id)
        if not uid:
            logger.info("[web-identity] %s 未解析到 uid（本次不写）", username)
            return ""
        if store.set_uid(username, uid):
            logger.info(
                "[web-identity] %s → uid=%s（identity_id=%s，union_id=%s）",
                username,
                uid,
                "有" if identity_id else "无",
                "有" if union_id else "无",
            )
        # 0.7.3 · #425：拿到 uid = 这个人露面，盖 last_seen_at（与是否本次写入列无关）。
        touch_last_seen(uid)
        return uid
    except Exception as exc:  # noqa: BLE001 - 身份解析失败不许挡登录
        logger.warning(
            "[web-identity][WARN] ⚠️ 登录身份解析失败（不挡登录）：%s",
            type(exc).__name__,
        )
        return ""


def web_binding_uid(username: str, *, db_path: str | None = None) -> str:
    """只读：``web/username`` 当前指向的 uid（没有绑定 ⇒ 空串）。运维排查用。"""
    from shepherd.identity_store import IdentityStore as _Store

    try:
        with _Store(db_path) as store:
            binding = store.lookup_binding("web", "username", (username or "").strip())
    except Exception:  # noqa: BLE001 - 诊断口不抛
        return ""
    return binding.uid if binding else ""


__all__ = [
    "CREATED_BY",
    "UNION_ID_TIMEOUT",
    "ensure_uid",
    "feishu_union_id",
    "resolve_uid",
    "web_binding_uid",
]
