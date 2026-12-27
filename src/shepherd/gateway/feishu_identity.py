"""飞书入口身份解析 · Feishu ingress identity — claims → uid（**唯一解析链**）。

真源：``docs/design/unified-uid.md`` §五（解析流程）/ §六（渠道接入契约）

飞书给三个标识，稳定范围不同，职责也不同（§二）：

===========  ==========  ==================================================
claim        稳定范围    用途
===========  ==========  ==================================================
``union_id`` ``tenant``  **身份** —— 同一租户内跨应用稳定
``open_id``  ``app``     **路由** —— 回发 / 显示名缓存 / 审批授权白名单
``user_id``  ``tenant``  次要身份线索（事件里带就一并申报，排在 open_id 之后）
===========  ==========  ==================================================

纪律 · Discipline
-----------------
- **身份只认 uid**：解析成功 ⇒ 下游 ``user_id`` 是 16 位 uid（会话 / 记忆 / 绑定键）。
- **open_id 只做路由**：回发（chat 级由 chat_id 承担，DM 兜底）、``_display_name``
  缓存、``allowed_users`` 授权判定 —— 一律继续用 open_id。
- **解析失败不丢消息**：未识别 ⇒ :attr:`FeishuIdentity.user_id` 回落 open_id，
  仍是一条能路由 / 能回发的消息，同时 ``identity_unresolved`` 已由 UIDRes 记账。
- **开关**：``SHEPHERD_IDENTITY_LEGACY_FEISHU=1`` ⇒ 退回旧行为（``user_id = open_id``，
  不铸号、不碰账本）。双读期回滚靠它，不用改代码。

Design: ``docs/design/unified-uid.md`` §五 · §六
"""

from __future__ import annotations

import logging
import os
import threading
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..identity_store import get_identity_db_path, touch_last_seen
from ..uid_res import UIDRes

logger = logging.getLogger(__name__)

#: 渠道名（绑定表里的 ``channel`` 取值）· Binding channel name.
CHANNEL = "feishu"

#: 申报顺序：身份（tenant）→ 路由（app）→ 次要身份线索 · Claim order, strong → weak.
CLAIM_ORDER = ("union_id", "open_id", "user_id")

#: 退款开关：置 1 ⇒ 旧行为（身份 = open_id）· Kill switch back to legacy identity.
LEGACY_ENV = "SHEPHERD_IDENTITY_LEGACY_FEISHU"

#: 解析结果缓存上限（同一 sender 每消息会被 extract_message / extract_user 各问一次）
_CACHE_MAX = 2048

_CACHE: "OrderedDict[tuple[str, str, str], FeishuIdentity]" = OrderedDict()
_LOCK = threading.Lock()
_RESOLVER: UIDRes | None = None
_RESOLVER_DB = ""


@dataclass(frozen=True)
class FeishuIdentity:
    """一条飞书入站的身份视图 · Identity view of one Feishu inbound.

    ``uid`` 为空 = 未识别（已进 ``identity_unresolved``）；此时 :attr:`user_id`
    回落 ``open_id`` —— 消息照常路由，绝不丢。
    """

    uid: str = ""
    open_id: str = ""
    union_id: str = ""
    matched_by: str | None = None
    created: bool = False

    @property
    def user_id(self) -> str:
        """下游用户键：身份优先（uid），未识别回落路由键（open_id）。"""
        return self.uid or self.open_id

    @property
    def anonymous(self) -> bool:
        return not self.uid

    @property
    def legacy_ids(self) -> tuple[str, ...]:
        """双读期的旧键（历史会话 / 历史绑定按 open_id 存）。"""
        return (self.open_id,) if self.uid and self.open_id else ()


def enabled() -> bool:
    """统一身份是否生效 · Is unified identity on?

    默认 **开**；``SHEPHERD_IDENTITY_LEGACY_FEISHU=1`` 显式退回旧行为。
    """
    return os.environ.get(LEGACY_ENV, "").strip().lower() not in {
        "1",
        "true",
        "yes",
        "on",
    }


def claims_from_sender_id(sender_id: Mapping[str, Any] | None) -> list[tuple[str, str]]:
    """从 ``event.sender.sender_id`` 取 claims（按 :data:`CLAIM_ORDER`，空值跳过）."""
    if not isinstance(sender_id, Mapping):
        return []
    pairs: list[tuple[str, str]] = []
    for claim in CLAIM_ORDER:
        value = str(sender_id.get(claim, "") or "").strip()
        if value:
            pairs.append((claim, value))
    return pairs


def _get_resolver() -> UIDRes:
    """进程内复用一条解析链（同一 ``IdentityStore`` 连接）.

    路径在调用期解析：``SHEPHERD_IDENTITY_DB`` / ``SHEPHERD_HOME`` 变了就重建
    （测试与多实例切换靠它生效）。
    """
    global _RESOLVER, _RESOLVER_DB
    db_path = get_identity_db_path()
    if _RESOLVER is None or _RESOLVER_DB != db_path:
        if _RESOLVER is not None:
            try:
                _RESOLVER.close()
            except Exception:  # noqa: BLE001 - 换库失败不该挡住入站
                pass
        _RESOLVER = UIDRes(db_path=db_path)
        _RESOLVER_DB = db_path
    return _RESOLVER


def reset_cache() -> None:
    """清缓存并关掉解析链（测试用）· Drop the cache and the shared resolver."""
    global _RESOLVER, _RESOLVER_DB
    with _LOCK:
        _CACHE.clear()
        if _RESOLVER is not None:
            try:
                _RESOLVER.close()
            except Exception:  # noqa: BLE001
                pass
        _RESOLVER = None
        _RESOLVER_DB = ""


def _cache_key(pairs: Sequence[tuple[str, str]]) -> tuple[str, str, str]:
    values = dict(pairs)
    return (
        values.get("union_id", ""),
        values.get("open_id", ""),
        values.get("user_id", ""),
    )


def _cached(key: tuple[str, str, str]) -> FeishuIdentity | None:
    with _LOCK:
        hit = _CACHE.get(key)
        if hit is not None:
            _CACHE.move_to_end(key)
        return hit


def _remember(key: tuple[str, str, str], identity: FeishuIdentity) -> None:
    with _LOCK:
        _CACHE[key] = identity
        _CACHE.move_to_end(key)
        while len(_CACHE) > _CACHE_MAX:
            _CACHE.popitem(last=False)


def resolve_sender_id(
    sender_id: Mapping[str, Any] | None,
    *,
    display_name: str = "",
    allow_create: bool = True,
) -> FeishuIdentity:
    """``sender.sender_id`` ⇒ :class:`FeishuIdentity`（命中缓存则不打库）.

    Args:
        sender_id: ``event.sender.sender_id``（同时带 union_id / open_id / user_id）。
        display_name: 新建身份时的展示名（允许重名，不参与寻址）。
        allow_create: 人类首次出现即铸号（默认开）。机器入站应显式关掉。

    Returns:
        解析成功 ⇒ ``uid`` 为 16 位 uid；未识别 ⇒ ``uid`` 为空、``user_id``
        回落 ``open_id``（消息不丢）。
    """
    if not isinstance(sender_id, Mapping):
        return FeishuIdentity()

    open_id = str(sender_id.get("open_id", "") or "").strip()
    union_id = str(sender_id.get("union_id", "") or "").strip()

    if not enabled():
        # 旧行为：身份 = open_id（不建账本、不查绑定）
        return FeishuIdentity(open_id=open_id, union_id=union_id, matched_by="legacy")

    pairs = claims_from_sender_id(sender_id)
    if not pairs:
        return FeishuIdentity(open_id=open_id, union_id=union_id)

    key = _cache_key(pairs)
    cached = _cached(key)
    if cached is not None:
        # 0.7.3 · #425：**缓存命中**也要盖戳 —— 否则高频对话里第二次起再也不更新
        # （``resolve_sender_id`` 的两个「uid 非空」出口都要写 ``last_seen_at``）。
        if cached.uid:
            touch_last_seen(cached.uid)
        return cached

    try:
        with _LOCK:  # 单连接 —— 进程内串行，避免嵌套事务互相踩
            result = _get_resolver().resolve(
                CHANNEL,
                pairs,
                allow_create=allow_create,
                kind="human",
                display_name=display_name,
                created_by="feishu-gateway",
            )
    except Exception as exc:  # noqa: BLE001 - 解析链坏掉也不得丢消息
        logger.warning(
            "[feishu_identity][WARN] ⚠️ 身份解析失败，本次按未识别处理（消息照常处理）：%s", exc
        )
        return FeishuIdentity(open_id=open_id, union_id=union_id)

    identity = FeishuIdentity(
        uid=result.uid or "",
        open_id=open_id,
        union_id=union_id,
        matched_by=result.matched_by,
        created=result.created,
    )
    if identity.uid:
        _remember(key, identity)
        # 0.7.3 · #425：飞书入站解析出 uid = 这个人露面，盖戳（失败吞在写入口里）。
        touch_last_seen(identity.uid)
        if identity.created:
            logger.info(
                "[feishu_identity] 首次出现 ⇒ 铸号 uid=%s（union_id=%s open_id=%s）",
                identity.uid,
                bool(union_id),
                bool(open_id),
            )
    else:
        logger.warning(
            "[feishu_identity] ⚠️ 未识别（已记 identity_unresolved）：union_id=%s open_id=%s "
            "⇒ 本次按匿名来源处理（user_id 回落 open_id，消息不丢）",
            bool(union_id),
            bool(open_id),
        )
    return identity


def resolve_sender(
    sender: Mapping[str, Any] | None,
    *,
    allow_create: bool = True,
) -> FeishuIdentity:
    """``event.sender`` ⇒ :class:`FeishuIdentity`（取 ``sender_id`` + 显示名）."""
    if not isinstance(sender, Mapping):
        return FeishuIdentity()
    sender_id = sender.get("sender_id", {}) or {}
    name = str(sender.get("name", "") or (sender_id.get("name", "") if isinstance(sender_id, Mapping) else "") or "")
    return resolve_sender_id(sender_id, display_name=name, allow_create=allow_create)


__all__ = [
    "CHANNEL",
    "CLAIM_ORDER",
    "LEGACY_ENV",
    "FeishuIdentity",
    "claims_from_sender_id",
    "enabled",
    "reset_cache",
    "resolve_sender",
    "resolve_sender_id",
]
