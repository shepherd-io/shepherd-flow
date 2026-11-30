"""群聊准入与 bot 自身身份 · Group admission gate + bot identity resolution.

群聊止血的**准入判据**：一条群消息只有在「**直接 @ 本 bot**」时才进入处理管线。

判据（**只看「有没有直接 @ 本 bot」**）::

    · 直接 @ 本 bot（mentions 里有本 bot 的 open_id / user_id / name）⇒ **处理**
    · 没有直接 @ 本 bot ⇒ 丢弃（只是 ``@所有人`` 广播也算「没 @ 我」）
    · ``@所有人`` **且**直接 @ 本 bot ⇒ **照常处理**（用户口径 2026-11-30：
      「@所有人 与 @bot 同时出现时必须响应」—— 广播里点名找你，就是找你）
    · 表情消息（``sticker`` / ``emotion``）⇒ 丢弃

为什么这件事必须在**入队之前**做（``run_feishu.on_msg``）::

    standalone 模式下 ``AgentRouter._route_standalone()`` 对所有群消息都返回绑定
    profile ⇒ 未 @ 也会进模型、也会回复。等到管线里再判，钱已经花了（模型调用）、
    上下文已经脏了（群里每句话都进会话）。所以判据落在**入队前**，「不满足就不排队」。

fail-closed（拿不到 bot 自身身份时）::

    「本 bot 的 open_id 未知」**不等于**「任何消息都在 @ 本 bot」。认不出身份时
    **丢弃群消息 + 一次性 warning**（可发现、可修），绝不退化成「任何群消息都回」
    —— 那正是这张卡要治的病。

身份来源（优先级）::

    ① ``GET /open-apis/bot/v3/info`` 的 ``bot.open_id``（权威；带缓存，进程内一次）
    ② 注入的 fallback（``FEISHU_BOT_OPEN_ID`` / profile 配置里的 bot open_id）
    ③ 都没有 ⇒ ``BotIdentity.known == False`` ⇒ 群聊 fail-closed

本模块**不联网**：默认 fetcher 由 :func:`resolve_bot_identity` 注入（生产是飞书
HTTP 调用，测试是假函数），保证判据本身可以脱离平台单测。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional

logger = logging.getLogger(__name__)

#: 行为开关的**单一解析器**（本模块不读 env / YAML）
from shepherd.gateway import chat_policy  # noqa: E402  （放在 logger 之后避免循环导入）

#: 消息类型白名单之外一律丢弃的「表情类」消息（飞书 ``sticker`` 官方 / 别名 ``emotion``）
STICKER_TYPES = ("sticker", "emotion")

#: 身份缓存：成功一次即可长期用（bot open_id 不会变）；失败快速重试（自愈）
_IDENTITY_TTL_OK = 86400.0
_IDENTITY_TTL_FAIL = 60.0

#: 丢弃原因（可断言；日志一行一个原因）
REASON_OK = "ok"
REASON_STICKER = "sticker"
REASON_MENTION_ALL = "mention_all"
REASON_BOT_IDENTITY_UNKNOWN = "bot_identity_unknown"
REASON_NOT_MENTIONED = "not_mentioned"
REASON_NOT_GROUP = "not_group"
REASON_DISABLED = "chat_disabled"


@dataclass(frozen=True)
class BotIdentity:
    """本 bot 自身的身份（判「有没有 @ 我」的唯一依据）· Who this bot is."""

    open_id: str = ""
    user_id: str = ""
    names: tuple[str, ...] = ()
    source: str = ""
    """``api`` / ``env`` / ``config`` / ``""``（未知）—— 只用于排错留痕。"""

    @property
    def known(self) -> bool:
        """是否拿到了**可用于判据**的身份（任一维度即可）· Do we know who we are?"""
        return bool(self.open_id or self.user_id or self.names)


@dataclass(frozen=True)
class MentionFacts:
    """一条消息里的 @ 事实（从 ``event.mentions`` 抽出来）· What was @-tagged."""

    open_ids: tuple[str, ...] = ()
    user_ids: tuple[str, ...] = ()
    names: tuple[str, ...] = ()
    mention_all: bool = False
    """是否含 ``@_all``（@所有人）。

    **不是**一票否决：``@所有人 + 直接 @ 本 bot`` 必须响应（用户口径 2026-11-30）。
    它只在「没有直接 @ 本 bot」时用来把丢弃原因说准（``mention_all`` /
    ``not_mentioned``），便于排错。
    """

    def matches(self, bot: BotIdentity) -> bool:
        """mentions 里有没有**本 bot**（open_id / user_id / 名字，任一命中）."""
        if not bot.known:
            return False
        if bot.open_id and bot.open_id in self.open_ids:
            return True
        if bot.user_id and bot.user_id in self.user_ids:
            return True
        if bot.names:
            _names = {n.strip() for n in self.names if n and n.strip()}
            for name in bot.names:
                if name and name.strip() in _names:
                    return True
        return False


@dataclass(frozen=True)
class AdmissionDecision:
    """准入结论 · Admission verdict."""

    allowed: bool
    reason: str = REASON_OK
    facts: MentionFacts = field(default_factory=MentionFacts)

    def __bool__(self) -> bool:  # 便于 `if decision:`
        return self.allowed


# ── 事实抽取 · Fact extraction ───────────────────────────────────────


def extract_mention_facts(event: Mapping[str, Any]) -> MentionFacts:
    """从飞书事件里抽 @ 事实（``event.mentions`` + 正文里的 ``@_all``）.

    ``event.mentions[]`` 形如::

        {"key": "@_user_1", "id": {"open_id": "ou_x", "user_id": "on_x"},
         "name": "某某"}

    ``@所有人`` 是 ``{"key": "@_all"}``（无 ``id``）。正文里也可能直接出现
    ``@_all`` 占位符（富文本 post）⇒ 两处都看。
    """
    ev = event if isinstance(event, Mapping) else {}
    open_ids: list[str] = []
    user_ids: list[str] = []
    names: list[str] = []
    mention_all = False

    raw_mentions = ev.get("mentions") or []
    if not raw_mentions:
        # 防御：飞书官方 schema 把 mentions 放在 ``event.message.mentions``；
        # 本仓既有代码读 ``event.mentions``（生产载荷是这一层）⇒ 两处都看，
        # 否则换一版载荷就会「所有群消息都没 @ 我」= 群里彻底不理人。
        message_block = ev.get("message") or {}
        if isinstance(message_block, Mapping):
            raw_mentions = message_block.get("mentions") or []
    if isinstance(raw_mentions, list):
        for m in raw_mentions:
            if not isinstance(m, Mapping):
                continue
            key = str(m.get("key") or "")
            if key == "@_all":
                mention_all = True
                continue
            id_block = m.get("id") or {}
            if isinstance(id_block, Mapping):
                oid = str(id_block.get("open_id") or "").strip()
                uid = str(id_block.get("user_id") or "").strip()
                if oid:
                    open_ids.append(oid)
                if uid:
                    user_ids.append(uid)
            name = str(m.get("name") or "").strip()
            if name:
                names.append(name)

    # 正文占位符（text / post 两种载荷都可能出现）
    message = ev.get("message") or {}
    if isinstance(message, Mapping) and "@_all" in str(message.get("content") or ""):
        mention_all = True

    return MentionFacts(
        open_ids=tuple(open_ids),
        user_ids=tuple(user_ids),
        names=tuple(names),
        mention_all=mention_all,
    )


# ── 准入判据 · Admission ─────────────────────────────────────────────


def admit_group_event(
    event: Mapping[str, Any],
    *,
    bot: Optional[BotIdentity],
    policy: Optional[Any] = None,
) -> AdmissionDecision:
    """群消息准入判据（纯函数）· Should this group message be processed?

    🔴 默认判据**只有一条**：mentions 里有没有**直接 @ 本 bot**（``require_mention``）。

    * ``@所有人`` 只是**广播**，不构成「找我」；**但**它和「直接 @ 本 bot」同时出现
      时，处理（用户口径 2026-11-30：``@所有人 + @bot`` 必须响应）。
      所以 ``mention_all`` **不是**一票否决 —— 它只在「没有直接 @ 我」时用来把
      丢弃原因说准（``mention_all`` vs ``not_mentioned``），便于排错。
    * 开关全部来自 :mod:`shepherd.gateway.chat_policy`（**单一解析器**，本模块不读
      env / YAML）：``require_mention`` / ``at_all_counts_as_mention`` /
      ``ignore_stickers``；``require_mention: false``（如私人群覆盖）⇒ 不要求 @，
      也就不需要 bot 身份。
    * 表情消息（sticker / emotion）先挡：那不是一句话（``ignore_stickers`` 关掉则放行）。

    Args:
        event: 飞书 ``event`` 字典（含 ``message`` / ``mentions``）。
        bot: 本 bot 身份；``None`` 或 ``known == False`` ⇒ **fail-closed**。
        policy: 该群的生效配置（:class:`chat_policy.ChatPolicy`）；``None`` ⇒
            用缺省（= mention-only / 无工具进度 / 进话题 / topic 会话 / 并发 2）。

    Returns:
        :class:`AdmissionDecision`；``allowed=False`` 时 ``reason`` 说明为什么。
    """
    ev = event if isinstance(event, Mapping) else {}
    message = ev.get("message") or {}
    chat_type = str(message.get("chat_type") or ("group" if message else ""))
    if chat_type != "group":
        # 私聊逐字不变（本判据只服务群聊；调用方也不会在这里拦 DM）
        return AdmissionDecision(True, REASON_NOT_GROUP)

    facts = extract_mention_facts(ev)
    if policy is None:
        policy = chat_policy.for_chat("group", str(message.get("chat_id") or ""))
    if not getattr(policy, "enabled", True):
        return AdmissionDecision(False, REASON_DISABLED, facts)

    # ① 表情消息（sticker / emotion）—— 不是「对我说话」，挡掉
    msg_type = str(message.get("message_type") or message.get("msg_type") or "text")
    if getattr(policy, "ignore_stickers", True) and msg_type in STICKER_TYPES:
        return AdmissionDecision(False, REASON_STICKER, facts)

    # ② 不要求 @（私人群覆盖）⇒ 直接放行，也不需要 bot 身份
    if not getattr(policy, "require_mention", True):
        return AdmissionDecision(True, REASON_OK, facts)

    # ③ 身份未知 ⇒ fail-closed（**绝不**退化成「群消息都回」）
    if bot is None or not bot.known:
        return AdmissionDecision(False, REASON_BOT_IDENTITY_UNKNOWN, facts)

    # ④ 没有直接 @ 本 bot ⇒ 丢弃。
    #    `@所有人` 只在**这一条**里参与判定：用来把原因说准
    #    （广播 ≠ 找我；但「广播 + 点名找我」已经在 ⑤ 放行了）。
    if not facts.matches(bot):
        if facts.mention_all and getattr(policy, "at_all_counts_as_mention", False):
            return AdmissionDecision(True, REASON_OK, facts)
        reason = REASON_MENTION_ALL if facts.mention_all else REASON_NOT_MENTIONED
        return AdmissionDecision(False, reason, facts)

    # ⑤ 直接 @ 本 bot ⇒ 处理（``@所有人`` 同时出现也**不影响**）
    return AdmissionDecision(True, REASON_OK, facts)


# ── 身份解析（含缓存）· Identity resolution + cache ─────────────────


def bot_identity_from_env(environ: Optional[Mapping[str, str]] = None) -> BotIdentity:
    """从环境变量取 bot 身份（兜底路径）· Bot identity from env vars.

    认这三个键（任一即可）：``FEISHU_BOT_OPEN_ID`` / ``FEISHU_BOT_USER_ID`` /
    ``FEISHU_BOT_NAME``（逗号分隔多个名字）。
    """
    env = environ if environ is not None else os.environ
    open_id = str(env.get("FEISHU_BOT_OPEN_ID") or "").strip()
    user_id = str(env.get("FEISHU_BOT_USER_ID") or "").strip()
    names = tuple(
        n.strip() for n in str(env.get("FEISHU_BOT_NAME") or "").split(",") if n.strip()
    )
    if not (open_id or user_id or names):
        return BotIdentity()
    return BotIdentity(open_id=open_id, user_id=user_id, names=names, source="env")


def bot_identity_from_config(section: Any) -> BotIdentity:
    """从 profile 配置取 bot 身份（第二兜底）· Bot identity from profile config.

    认 ``deployment.feishu_bot_open_id`` / ``feishu_bot_user_id`` /
    ``feishu_bot_name``（``name`` 可用逗号分隔或字符串）。
    """
    if not isinstance(section, Mapping):
        return BotIdentity()
    open_id = str(section.get("feishu_bot_open_id") or "").strip()
    user_id = str(section.get("feishu_bot_user_id") or "").strip()
    raw_name = section.get("feishu_bot_name") or ""
    if isinstance(raw_name, (list, tuple)):
        names = tuple(str(n).strip() for n in raw_name if str(n).strip())
    else:
        names = tuple(n.strip() for n in str(raw_name).split(",") if n.strip())
    if not (open_id or user_id or names):
        return BotIdentity()
    return BotIdentity(open_id=open_id, user_id=user_id, names=names, source="config")


#: ``app_id → (identity, expires_at)`` —— 成功长期用，失败 60s 后重试
_IDENTITY_CACHE: dict[str, tuple[BotIdentity, float]] = {}
_IDENTITY_LOCK = threading.Lock()
_WARNED: set[str] = set()


def warn_unknown_identity_once(app_id: str) -> None:
    """「拿不到 bot 身份，群聊 fail-closed」只警告一次（可发现、不刷屏）."""
    with _IDENTITY_LOCK:
        if app_id in _WARNED:
            return
        _WARNED.add(app_id)
    print(
        "[group] ⚠️ 拿不到 bot 自身身份（GET /bot/v3/info 失败且无 "
        "FEISHU_BOT_OPEN_ID / profile 兜底）⇒ 群聊消息 fail-closed（全部丢弃，"
        "私聊不受影响）。修法：给应用加「获取应用信息」权限，或在 .env 里设 "
        "FEISHU_BOT_OPEN_ID=ou_xxx。",
        flush=True,
    )
    logger.warning(
        "group admission: bot identity unknown for app=%s ⇒ group messages dropped",
        app_id,
    )


def resolve_bot_identity(
    app_id: str,
    app_secret: str = "",
    *,
    base_url: str = "",
    fallback: Optional[BotIdentity] = None,
    fetcher: Optional[Callable[[str, str, str], Optional[Mapping[str, Any]]]] = None,
    now: Optional[float] = None,
    cache: Optional[dict] = None,
) -> BotIdentity:
    """解析本 bot 身份（带缓存）· Resolve this bot's identity, cached.

    优先级：API（``GET /open-apis/bot/v3/info``）→ ``fallback`` → 未知。

    Args:
        app_id / app_secret / base_url: 飞书应用凭据与 open-api 基址
            （缺省取 :func:`shepherd.feishu.resolve_feishu_base` —— 官方域名只有
            一个真源，不在本模块写字面量）。
        fallback: API 不可用时的兜底身份（env / profile 配置）。
        fetcher: ``(app_id, app_secret, base_url) -> {"open_id":…}``；``None`` ⇒ 真实
            HTTP（测试注入假函数，本模块默认不联网）。
        now / cache: 时钟与缓存字典（测试注入；默认用模块级缓存）。

    Returns:
        :class:`BotIdentity`；``known == False`` 表示「认不出自己」⇒ 调用方 fail-closed。
    """
    _cache = cache if cache is not None else _IDENTITY_CACHE
    _now = time.time() if now is None else now
    key = (app_id or "").strip()

    with _IDENTITY_LOCK:
        hit = _cache.get(key)
    if hit and hit[1] > _now:
        return hit[0]

    identity = BotIdentity()
    if app_id:
        _fetch = fetcher or _default_fetch_bot_info
        try:
            info = _fetch(app_id, app_secret, base_url)
        except Exception as exc:  # noqa: BLE001 - 取身份失败不得挡住入站（fail-closed 由判据兜）
            logger.debug("group admission: bot info fetch failed: %s", exc)
            info = None
        if isinstance(info, Mapping):
            open_id = str(info.get("open_id") or "").strip()
            user_id = str(info.get("user_id") or "").strip()
            name = str(info.get("app_name") or info.get("name") or "").strip()
            names = (name,) if name else ()
            if open_id or user_id or names:
                identity = BotIdentity(
                    open_id=open_id, user_id=user_id, names=names, source="api"
                )

    if not identity.known and fallback is not None and fallback.known:
        identity = fallback

    ttl = _IDENTITY_TTL_OK if identity.known else _IDENTITY_TTL_FAIL
    with _IDENTITY_LOCK:
        _cache[key] = (identity, _now + ttl)
    return identity


def _default_fetch_bot_info(
    app_id: str, app_secret: str, base_url: str
) -> Optional[Mapping[str, Any]]:
    """真实 HTTP：先换 tenant_access_token，再取 ``/bot/v3/info``（同步，短超时）。

    只在**群聊准入**这条冷路径上调用（结果缓存）—— 不进入消息主链路的异步池。
    """
    import httpx

    base = (base_url or "").rstrip("/")
    if not base:
        # 官方域名的**唯一真源**在 shepherd.feishu（含 FEISHU_BASE_URL 覆盖）
        from shepherd.feishu import resolve_feishu_base

        base = resolve_feishu_base().rstrip("/")
    with httpx.Client(timeout=httpx.Timeout(8.0)) as client:
        resp = client.post(
            f"{base}/auth/v3/tenant_access_token/internal",
            json={"app_id": app_id, "app_secret": app_secret},
        )
        auth = resp.json()
        if auth.get("code") != 0:
            return None
        token = str(auth.get("tenant_access_token") or "")
        if not token:
            return None
        resp2 = client.get(
            f"{base}/bot/v3/info",
            headers={"Authorization": f"Bearer {token}"},
        )
        data = resp2.json()
    if data.get("code") != 0:
        return None
    bot = data.get("bot") or {}
    if not isinstance(bot, Mapping):
        return None
    return {
        "open_id": bot.get("open_id") or "",
        "user_id": bot.get("user_id") or "",
        "app_name": bot.get("app_name") or "",
    }


def reset_identity_cache() -> None:
    """清空身份缓存与「已警告」标记（测试隔离 / 换应用后重试）· Reset caches."""
    with _IDENTITY_LOCK:
        _IDENTITY_CACHE.clear()
        _WARNED.clear()
