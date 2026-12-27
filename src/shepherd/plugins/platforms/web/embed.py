"""网页通道 · 可嵌入对话窗（第三方工作台接入）· P0 + P1

真源：``docs/design/embed-chat.md`` §4（身份模型）/ §6（服务端落点）/ §10（决定记录）
/ §12（P1：令牌续期 + 未读事件 + 高度自适应）

一段 iframe + 一枚短时签名令牌
------------------------------
对接方在自己的后端用**租户密钥**签一枚 HS256 JWT，塞进 ``<iframe src="…/embed?token=…">``。
我们校验令牌 → 把 ``(tenant, sub)`` 映射成内核 uid → 以**这个 uid 的身份**在牧笛里
收发（与网页聊天同一条链路，只是换了一个入口和一层鉴权）。

四条纪律 · Discipline
---------------------
- **身份由绑定推导**：请求里**没有** uid 参数，只有 ``sub``；uid 一律来自
  ``identity_store`` 的 ``(workbench:<tenant>, user_id, <sub>)`` 绑定，首次见到才铸
  （``kind=human``）。「撤销绑定 = 换人」是有意的行为，不是 bug。
- **失败不解释**：令牌不合规一律 403 + 一句话，具体原因（签名/过期/aud/未知租户）
  只进日志。否则错误文案就成了给攻击者的免费提示。
- **两套边界不混**：嵌入选项走 ``Authorization: Bearer <租户令牌>``，不读也不发
  cookie —— 网页聊天的登录会话与这里互不相干。
- **壳页零依赖**：``GET /embed`` 的 HTML 内联自己的 CSS/JS，不引用 ``/ui/*`` 或
  ``/app``；改壳不需要对接方发版，也不会因为壳仓升级而白屏。
- **事件只出不进**（P1）：壳页发 ``embed:ready`` / ``embed:resize`` / ``embed:unread`` /
  ``embed:need-token``，**只**收 ``embed:token``，且发送方 ``origin`` 必须在租户登记域名表里，
  否则一律丢弃（伪造令牌连解析都不做）。

路由 · Routes
-------------
- ``GET  /embed?token=…``                        iframe 壳页（HTML，403 页不含任何目录信息）
- ``POST /embed/api/session``                    ``{peer_uid, conversation_id, agent:{…}, last_seq, last_read_seq, unread}``
- ``GET  /embed/api/messages?conversation_id=&after_seq=|before_seq=``
- ``POST /embed/api/send``                       ``{conversation_id?, text, client_msg_id?}``
- ``POST /embed/api/receipts``                   ``{conversation_id, seq}`` ⇒ 读到 ``seq``（推进未读游标）

令牌 claim · Token claims
-------------------------
- 必需：``aud`` / ``tenant`` / ``sub`` / ``agent`` / ``exp``（``name`` 可选，只做展示）
- 可选（#18 MVP，见 ``shepherd/identity_invitations.py``）：
  ``email`` —— 门户断言的邮箱，内核用它匹配管理员**预置**的邀请；
  ``email_verified`` —— **只接受布尔 ``true``**（字符串 ``"true"`` 一律当未验证）。
  老令牌不带这两项 ⇒ 行为逐字不变（仍按 ``sub`` 铸号，邀请保持 pending）。
  有 pending 邀请但邮箱未验证 ⇒ ``email_verification_required``（不铸号 / 不绑 / 不激活）；
  同一邮箱已被别的 ``sub`` 认领 ⇒ ``identity_conflict``（不改绑，人工合并）。

配置 · Configuration（全部在调用期读环境变量，便于测试与多实例）
------------------------------------------------------------------------
- ``EMBED_TENANT_KEYS``       ``{"acme": "<secret>"}``（也可写成
  ``{"acme": {"key": "<secret>", "agents": [...], "origins": [...]}}``）
- ``EMBED_TENANT_AGENTS``     ``{"acme": ["agent-a"]}`` 或 ``{"acme": "*"}``；**缺省 = 全拒**
- ``EMBED_TENANT_ORIGINS``    ``{"acme": ["https://workbench.acme.com"]}``；缺省 =
  ``frame-ancestors 'none'``（配置错了就是嵌不进来，而不是「先放开再说」）
- ``EMBED_IDENTITY_DB``       身份库路径覆盖（缺省 ``SHEPHERD_IDENTITY_DB`` / data dir）
- ``EMBED_FLUTE_ADMIN_TOKEN`` / ``EMBED_FLUTE_ADMIN_TOKEN_FILE``
  首次为嵌入用户签发牧笛 ``device_key`` 用的运维令牌（**只在服务端**，不进页面）
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import html
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from aiohttp import web

from shepherd.identity_store import (
    BindingConflict,
    IdentityStore,
    IdentityStoreError,
)

from . import im
from .im import MAX_MESSAGE_CHARS, flute_call, message_view, pick_conversation

logger = logging.getLogger(__name__)

#: JWT 受众：令牌只能用于嵌入窗，不能拿去调别的接口。
AUDIENCE = "embed"
#: 映射三键（设计 §4 / §10）：channel = workbench:<tenant>、claim = user_id、scope = tenant
CHANNEL_PREFIX = "workbench:"
CLAIM = "user_id"
SCOPE = "tenant"
#: 落进绑定行的创建者（运维据此分辨「谁建的绑定」）。
CREATED_BY = "embed"
#: 令牌长度上限：正常 JWT 几百字节；超长的先挡在解析之前。
MAX_TOKEN_CHARS = 4096
#: ``sub`` / ``agent`` / ``name`` 的长度上限（绑定表字段上限是 512，这里留足余量）。
MAX_SUB_CHARS = 256
MAX_AGENT_CHARS = 128
MAX_NAME_CHARS = 128
#: 令牌里 ``email`` claim 的长度上限（RFC 5321 addr-spec 上限）；超长按「没有 email」处理。
MAX_EMAIL_CHARS = 254
#: 一次拉多少条历史（与网页首屏同口径）。
DEFAULT_HISTORY_LIMIT = 20
#: 壳页索要新令牌的提前量（秒）：``exp`` 前 60 秒发 ``embed:need-token``。
NEED_TOKEN_LEAD_SECONDS = 60
#: 壳页高度事件的节流下限（毫秒）：1 秒最多 5 次（验收要求 ≤ 6 次）。
RESIZE_MIN_INTERVAL_MS = 220
#: 一条消息里 ``meta`` 之类不该出现在嵌入窗的东西一律不转发（P0 只有纯文本）。
GENERIC_403 = "令牌无效或已过期，请让父页面重新获取令牌"


# ══════════════════════════════════════════════════════════════════
#  配置（调用期读，不在导入期）
# ══════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class TenantConfig:
    """一个租户的密钥、可聊智能体白名单与可嵌入域名。"""

    tenant: str
    secret: str
    agents: tuple[str, ...]
    allow_all_agents: bool
    origins: tuple[str, ...]


def _json_map(name: str) -> dict[str, Any]:
    """读一个 JSON 对象型环境变量；坏值 ⇒ 空表 + 告警（不抛）。"""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning("[embed][WARN] ⚠️ %s 不是合法 JSON（本次按空配置处理）：%s", name, exc)
        return {}
    if not isinstance(data, dict):
        logger.warning("[embed][WARN] ⚠️ %s 必须是 JSON 对象（收到 %s）", name, type(data).__name__)
        return {}
    return data


def _as_str_list(value: Any) -> list[str]:
    """``"a,b"`` / ``["a", "b"]`` ⇒ ``["a", "b"]``；其余 ⇒ 空表。"""
    if value is None:
        return []
    if isinstance(value, str):
        return [x.strip() for x in value.split(",") if x.strip()]
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if str(x).strip()]
    return []


def _lookup(mapping: dict[str, Any], tenant: str) -> Any:
    """按租户名取值：先精确、再小写（配置里写成 ``Acme`` 不该让整条链路静默失效）。"""
    if tenant in mapping:
        return mapping[tenant]
    return mapping.get(tenant.lower())


def _normalize_origin(value: str) -> str:
    """域名归一化：去尾斜杠、小写 scheme/host。``*`` 一律丢弃（设计 §4：不许放开全部）。"""
    origin = str(value or "").strip().rstrip("/")
    if not origin or origin == "*":
        return ""
    if not re.match(r"^https?://[^/\s]+$", origin, re.IGNORECASE):
        logger.warning("[embed][WARN] ⚠️ 忽略不合法的允许域名：%r（需要 http(s)://host[:port]）", value)
        return ""
    return origin.lower()


def tenants() -> dict[str, TenantConfig]:
    """当前生效的租户表（每次调用重算：改环境变量即生效，测试可注入）。"""
    keys = _json_map("EMBED_TENANT_KEYS")
    agents_cfg = _json_map("EMBED_TENANT_AGENTS")
    origins_cfg = _json_map("EMBED_TENANT_ORIGINS")

    out: dict[str, TenantConfig] = {}
    for raw_tenant, raw_value in keys.items():
        tenant = str(raw_tenant or "").strip().lower()
        if not tenant:
            continue
        extra: dict[str, Any] = {}
        if isinstance(raw_value, dict):
            extra = raw_value
            secret = str(raw_value.get("key") or raw_value.get("secret") or "").strip()
        else:
            secret = str(raw_value or "").strip()
        if not secret:
            # 没密钥的租户 = 不存在。**不**给默认密钥兜底（那样一个配置笔误就成了旁路）。
            logger.warning("[embed][WARN] ⚠️ 租户 %s 没有密钥，按「一律 403」处理", tenant)
            continue

        agents_value = _lookup(agents_cfg, tenant)
        if agents_value is None:
            agents_value = extra.get("agents")
        allow_all = isinstance(agents_value, str) and agents_value.strip() == "*"
        agents = () if allow_all else tuple(a.lower() for a in _as_str_list(agents_value))

        origins_value = _lookup(origins_cfg, tenant)
        if origins_value is None:
            origins_value = extra.get("origins")
        origins = tuple(
            origin for origin in (_normalize_origin(o) for o in _as_str_list(origins_value)) if origin
        )
        out[tenant] = TenantConfig(
            tenant=tenant,
            secret=secret,
            agents=agents,
            allow_all_agents=allow_all,
            origins=origins,
        )
    return out


def tenant_config(tenant: str) -> TenantConfig | None:
    return tenants().get(str(tenant or "").strip().lower())


def agent_allowed(tenant: str, agent: str) -> bool:
    """这个租户能不能跟这个智能体聊（handle / uid 两种写法都认，大小写不敏感）。"""
    cfg = tenant_config(tenant)
    if cfg is None:
        return False
    if cfg.allow_all_agents:
        return True
    wanted = str(agent or "").strip().lower()
    return bool(wanted) and wanted in cfg.agents


def frame_ancestors(tenant: str) -> str:
    """``frame-ancestors`` 指令值：只允许该租户登记的域名，缺省全拒。"""
    cfg = tenant_config(tenant)
    origins = cfg.origins if cfg else ()
    return " ".join(origins) if origins else "'none'"


# ══════════════════════════════════════════════════════════════════
#  令牌校验（HS256，手写：本仓不引 JWT 依赖，且只需认一种算法）
# ══════════════════════════════════════════════════════════════════


class EmbedAuthError(Exception):
    """令牌不合规。``reason`` **只进日志**，绝不进响应体。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class EmbedPrincipal:
    """一枚校验通过的令牌所声明的身份（租户视角）。

    ``email`` / ``email_verified`` 是 #18 MVP 新增的**可选** claim
    （见 ``identity_invitations``）：老令牌没有这两项时二者分别是空串 / ``False``，
    行为**逐字不变**（仍按 ``sub`` 铸号）。
    """

    tenant: str
    sub: str
    display_name: str
    agent: str
    exp: int
    email: str = ""
    email_verified: bool = False


def _b64url_decode(part: str) -> bytes:
    """base64url 解码（补足 padding）；形状不对 ⇒ :class:`EmbedAuthError`。"""
    if not isinstance(part, str) or not part:
        raise EmbedAuthError("分段为空")
    try:
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
    except (binascii.Error, ValueError) as exc:
        raise EmbedAuthError(f"分段不是 base64url（{type(exc).__name__}）") from exc


def _json_segment(raw: bytes, name: str) -> dict[str, Any]:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EmbedAuthError(f"{name} 不是 JSON（{type(exc).__name__}）") from exc
    if not isinstance(data, dict):
        raise EmbedAuthError(f"{name} 顶层不是对象")
    return data


def sign_token(payload: dict[str, Any], secret: str) -> str:
    """签一枚令牌（**给对接方/单测用**，本模块自己不签）。

    对接方照着这里的三行就能在他们后端实现；我们这边只需要会验。
    """
    header = {"alg": "HS256", "typ": "JWT"}
    encoded_header = base64.urlsafe_b64encode(
        json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).rstrip(b"=")
    encoded_payload = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":"), ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).rstrip(b"=")
    signing_input = encoded_header + b"." + encoded_payload
    signature = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return (
        signing_input.decode("ascii")
        + "."
        + base64.urlsafe_b64encode(signature).rstrip(b"=").decode("ascii")
    )


def verify_token(token: str, *, now: int | None = None) -> EmbedPrincipal:
    """校验令牌并取出身份。任何不合规 ⇒ :class:`EmbedAuthError`（原因只进日志）。

    判据顺序是有讲究的：先按 ``tenant`` 选密钥（未验证的 payload 只用来**选密钥**，
    不承担任何鉴权决定），验签通过之后才看 ``aud`` / ``exp`` / ``agent``。
    """
    raw = str(token or "").strip()
    if not raw:
        raise EmbedAuthError("缺令牌")
    if len(raw) > MAX_TOKEN_CHARS:
        raise EmbedAuthError("令牌过长")
    parts = raw.split(".")
    if len(parts) != 3:
        raise EmbedAuthError("令牌形状不对（需要 header.payload.signature）")

    header = _json_segment(_b64url_decode(parts[0]), "header")
    alg = str(header.get("alg") or "")
    if alg != "HS256":
        # alg=none / RS256 之类一律拒绝：只认一种算法，才不会有人拿算法协商做花样。
        raise EmbedAuthError(f"alg 不是 HS256：{alg!r}")

    payload = _json_segment(_b64url_decode(parts[1]), "payload")
    tenant = str(payload.get("tenant") or "").strip().lower()
    cfg = tenant_config(tenant)
    if cfg is None:
        raise EmbedAuthError(f"未知租户：{tenant!r}（没有配置密钥）")

    expected = hmac.new(
        cfg.secret.encode("utf-8"),
        f"{parts[0]}.{parts[1]}".encode("ascii"),
        hashlib.sha256,
    ).digest()
    actual = _b64url_decode(parts[2])
    if not hmac.compare_digest(expected, actual):
        raise EmbedAuthError("签名不对")

    if str(payload.get("aud") or "") != AUDIENCE:
        raise EmbedAuthError(f"aud 不是 {AUDIENCE!r}：{payload.get('aud')!r}")

    exp_raw = payload.get("exp")
    if isinstance(exp_raw, bool) or not isinstance(exp_raw, (int, float)):
        raise EmbedAuthError("exp 缺失或不是数字")
    exp = int(exp_raw)
    if exp <= int(time.time() if now is None else now):
        raise EmbedAuthError("令牌已过期")

    sub = str(payload.get("sub") or "").strip()
    if not sub:
        raise EmbedAuthError("缺 sub")
    if len(sub) > MAX_SUB_CHARS:
        raise EmbedAuthError("sub 过长")
    agent = str(payload.get("agent") or "").strip()
    if not agent:
        raise EmbedAuthError("缺 agent（一个令牌只对一个智能体）")
    if len(agent) > MAX_AGENT_CHARS:
        raise EmbedAuthError("agent 过长")
    name = str(payload.get("name") or "").strip()[:MAX_NAME_CHARS]

    # ── 可选 claim：email / email_verified（#18 MVP）────────────────────
    # 老令牌没有这两项 ⇒ 空串 / False，行为与之前逐字一致。
    # ``email_verified`` **只认布尔 true**：字符串 "true" 有解析歧义，一律当未验证。
    email = str(payload.get("email") or "").strip()
    if email and len(email) > MAX_EMAIL_CHARS:
        logger.warning("[embed][WARN] ⚠️ 令牌里的 email claim 过长（%d 字符），按无邮箱处理", len(email))
        email = ""
    email_verified = payload.get("email_verified") is True
    if email and not email_verified and "email_verified" in payload:
        logger.warning(
            "[embed][WARN] ⚠️ email_verified 不是布尔 true（收到 %r）：按未验证处理",
            payload.get("email_verified"),
        )

    return EmbedPrincipal(
        tenant=tenant,
        sub=sub,
        display_name=name,
        agent=agent,
        exp=exp,
        email=email,
        email_verified=email_verified,
    )


# ══════════════════════════════════════════════════════════════════
#  身份映射：``(tenant, sub)`` → uid（绑定推导，绝不接受请求里的 uid）
# ══════════════════════════════════════════════════════════════════


class EmbedIdentityError(Exception):
    """映射失败（账本不可写 / 绑定冲突且查不到赢家）。"""


class EmbedEmailVerificationRequired(EmbedIdentityError):
    """令牌里的邮箱**未被可信签发方断言**，但该邮箱有 pending 邀请（#18 · D4）。

    调用方必须原样返回 ``email_verification_required``，并且
    **不铸号、不绑 sub、不激活** —— 否则同一个人会有两个身份。
    """

    code = "email_verification_required"


class EmbedIdentityConflict(EmbedIdentityError):
    """身份冲突（``sub`` 已属别人 / 邀请的 uid 已绑别的 ``sub``）。

    **不改绑、不授予**；账号合并只能人工做（#18 · D6）。
    """

    code = "identity_conflict"


def identity_db_path() -> str | None:
    """身份库路径覆盖（``EMBED_IDENTITY_DB``）；空 ⇒ 用内核缺省解析。"""
    explicit = os.environ.get("EMBED_IDENTITY_DB", "").strip()
    return os.path.expanduser(explicit) if explicit else None


def channel_for(tenant: str) -> str:
    return f"{CHANNEL_PREFIX}{tenant}"


def _display_name_for(principal: EmbedPrincipal) -> str:
    return principal.display_name or f"{principal.tenant}:{principal.sub}"


def _touch_display_name(store: IdentityStore, uid: str, name: str) -> None:
    """``name`` 只做展示、可变：变了就更新，失败不影响这次请求（Next 次再说）。"""
    if not name:
        return
    try:
        current = store.get_identity(uid)
        if current is not None and current.display_name != name:
            store.upsert_identity(uid, kind=current.kind or "human", display_name=name)
    except Exception as exc:  # noqa: BLE001 - 展示名写不进去不该挡会话
        logger.info("[embed] 更新展示名失败（不影响会话）：%s", exc)


def resolve_uid(principal: EmbedPrincipal, *, db_path: str | None = None) -> str:
    """``(workbench:<tenant>, user_id, sub)`` → uid；没有就铸一个 ``human`` 并落绑定。

    整段在 ``BEGIN IMMEDIATE`` 里：并发首个入站只会有一个 uid（另一个重查到赢家）。
    这也是「撤销绑定 = 换人」的实现底座 —— 解绑后再来会重新铸号，历史归旧 uid。

    **#18 认领先行**：没有 ``sub`` 绑定时，先看该租户该邮箱有没有 pending 邀请
    （管理员预置的人）。命中 ⇒ 认领导入时铸好的 uid 并激活成员，**不另铸号**；
    未命中 ⇒ 走原有铸号路径（行为逐字不变）。

    Raises:
        EmbedEmailVerificationRequired: 有 pending 邀请但邮箱未验证（不铸号 / 不绑 / 不激活）。
        EmbedIdentityConflict: ``sub`` / ``uid`` 绑定冲突（不改绑、不授予）。
        EmbedIdentityError: 账本不可写等其它失败。
    """
    channel = channel_for(principal.tenant)
    name = _display_name_for(principal)
    label = f"{principal.tenant}/{principal.sub}"[:200]

    with IdentityStore(db_path or identity_db_path()) as store:
        existing = store.lookup_binding(channel, CLAIM, principal.sub)
        if existing is not None:
            _touch_display_name(store, existing.uid, name)
            return existing.uid

        claimed_uid = _claim_invitations(store, principal)
        if claimed_uid:
            _touch_display_name(store, claimed_uid, name)
            return claimed_uid

        try:
            with store.transaction():
                winner = store.lookup_binding(channel, CLAIM, principal.sub)
                if winner is not None:      # 并发赢家已经建好了
                    return winner.uid
                record = store.create_identity("human", display_name=name)
                store.bind(
                    channel,
                    CLAIM,
                    principal.sub,
                    record.uid,
                    scope=SCOPE,
                    label=label,
                    created_by=CREATED_BY,
                )
                logger.info(
                    "[embed] 已为租户 %s 的用户铸号 uid=%s（sub 哈希 %s）",
                    principal.tenant,
                    record.uid,
                    hashlib.sha256(principal.sub.encode("utf-8")).hexdigest()[:8],
                )
                return record.uid
        except (BindingConflict, IdentityStoreError) as exc:
            # 唯一约束兜底：冲突 ⇒ 重查赢家（幂等），查不到才是真失败
            winner = store.lookup_binding(channel, CLAIM, principal.sub)
            if winner is not None:
                return winner.uid
            raise EmbedIdentityError(str(exc)) from exc


def _claim_invitations(store: IdentityStore, principal: EmbedPrincipal) -> str:
    """试走「邮箱预置 → 首次登录认领」（#18）。未命中/无邮箱 ⇒ ``""``（走原路径）。"""
    if not principal.email:
        return ""
    from shepherd import identity_invitations as invitations

    try:
        result = invitations.claim_invitations(
            store,
            tenant=principal.tenant,
            sub=principal.sub,
            email=principal.email,
            email_verified=principal.email_verified,
            claim_issuer=f"embed:{principal.tenant}",
        )
    except invitations.EmailVerificationRequired as exc:
        logger.info("[embed] 拒绝认领（%s）：%s", principal.tenant, exc.message)
        raise EmbedEmailVerificationRequired(exc.message) from exc
    except invitations.IdentityClaimConflict as exc:
        logger.warning("[embed][WARN] ⚠️ 认领冲突（%s）：%s", principal.tenant, exc.message)
        raise EmbedIdentityConflict(exc.message) from exc
    except invitations.InvitationError as exc:
        logger.warning("[embed][WARN] ⚠️ 认领失败（%s）：%s", principal.tenant, exc.message)
        raise EmbedIdentityError(exc.message) from exc

    if result is None:
        return ""
    logger.info(
        "[embed] 认领成功 uid=%s 租户=%s 激活项目=%s 待批准=%s",
        result.uid,
        result.tenant,
        list(result.applied),
        list(result.needs_approval),
    )
    return result.uid


# ══════════════════════════════════════════════════════════════════
#  牧笛凭据：嵌入用户也是「牧笛的人类客户端」，但账号由我们代签
# ══════════════════════════════════════════════════════════════════


class EmbedProvisionError(Exception):
    """签发牧笛凭据失败（缺运维令牌 / 上游拒绝）。文案可给使用者看（不含内部细节）。"""


def secrets_root() -> str:
    """凭据目录：与网页账号同一根（``WEB_SECRETS_DIR``），嵌入凭据放 ``embed/`` 子目录。"""
    explicit = os.environ.get("WEB_SECRETS_DIR", "").strip()
    if explicit:
        return explicit
    from shepherd.paths import get_data_dir

    return os.path.join(get_data_dir(), "web-secrets")


def credential_path(tenant: str, sub: str) -> str:
    """凭据文件路径：``<secrets>/embed/<tenant>/<sha256(sub)[:32]>.json``。

    文件名用 ``sub`` 的哈希而不是原值：``sub`` 可能是邮箱 / 手机号一类的标识，
    直接写进文件名等于把租户的用户目录摊在磁盘上。
    """
    slug = re.sub(r"[^a-z0-9_.-]+", "_", str(tenant or "").lower())[:32].strip("._-") or "tenant"
    digest = hashlib.sha256(str(sub or "").encode("utf-8")).hexdigest()[:32]
    return os.path.join(secrets_root(), "embed", slug, f"{digest}.json")


def embed_handle(tenant: str, sub: str) -> str:
    """生成一个合法的牧笛 handle（``^[a-z0-9][a-z0-9-]{2,31}$``）。

    形状要求来自牧笛的 ``identity.normalize_handle``：小写字母/数字/连字符，
    3–32 位。用 ``wb-<tenant>-<sub哈希8>``：可读、可追溯、不与真人 handle 抢名额。
    """
    slug = re.sub(r"[^a-z0-9]+", "-", f"{tenant}-{sub}".lower()).strip("-")
    digest = hashlib.sha256(str(sub or "").encode("utf-8")).hexdigest()[:8]
    handle = f"wb-{slug[:20].strip('-')}-{digest}"
    handle = handle[:32].strip("-")
    return handle if len(handle) >= 3 else f"wb-{digest}"


def load_credential(tenant: str, sub: str, uid: str) -> str:
    """读已落盘的 ``device_key``；uid 对不上（换了人）⇒ 空串。**0600 之外的权限一律不读**。"""
    path = credential_path(tenant, sub)
    try:
        if os.stat(path).st_mode & 0o077:      # 权限松了：不读（宁可重签，也不留隐患）
            logger.warning("[embed][WARN] ⚠️ %s 权限不是 0600，忽略并要求重签", path)
            return ""
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict) or str(data.get("uid") or "") != uid:
        return ""
    return str(data.get("device_key") or "")


def _save_credential(tenant: str, sub: str, record: dict[str, Any]) -> None:
    """原子写凭据文件（目录 0700 / 文件 0600，先临时文件再 ``os.replace``）。"""
    path = credential_path(tenant, sub)
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:  # pragma: no cover - 权限收不紧不阻断（文件本身仍是 0600）
        pass
    tmp = f"{path}.tmp-{uuid.uuid4().hex}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(record, fh, ensure_ascii=False)
    os.replace(tmp, path)


def _drop_credential(tenant: str, sub: str) -> None:
    try:
        os.remove(credential_path(tenant, sub))
    except OSError:
        pass


def _admin_token() -> str:
    """签发凭据用的运维令牌：环境变量优先，其次文件。**只留服务端**。"""
    token = os.environ.get("EMBED_FLUTE_ADMIN_TOKEN", "").strip()
    if token:
        return token
    path = os.environ.get("EMBED_FLUTE_ADMIN_TOKEN_FILE", "").strip()
    if not path:
        return ""
    try:
        return Path(os.path.expanduser(path)).read_text(encoding="utf-8").strip()
    except OSError as exc:
        logger.warning("[embed][WARN] ⚠️ 读不到运维令牌文件（%s）：%s", path, exc)
        return ""


async def ensure_credential(principal: EmbedPrincipal, uid: str) -> str:
    """拿到这个嵌入用户在牧笛里的 ``device_key``（没有就代签一枚并落盘 0600）。

    人不是在我们这套体系里登录的，所以账号只能由我们代建：先按内核 uid 注册
    ``kind=human``（牧笛只是身份的投影，见 ``account-identity.md``），再签一枚不过期的
    ``device_key`` 存进凭据目录 —— 之后每次请求复用，不重复签。
    """
    cached = load_credential(principal.tenant, principal.sub, uid)
    if cached:
        return cached

    admin = _admin_token()
    if not admin:
        raise EmbedProvisionError("嵌入用户还没有可用的对话通道（服务端未配置签发令牌）")

    display_name = _display_name_for(principal)
    status, payload = await flute_call(
        "POST",
        "/api/v1/accounts",
        token=admin,
        body={
            "kind": "human",
            "uid": uid,
            "handle": embed_handle(principal.tenant, principal.sub),
            "display_name": display_name,
        },
    )
    if status not in (200, 201):
        detail = str((payload or {}).get("error") if isinstance(payload, dict) else "")
        logger.warning("[embed][WARN] ⚠️ 注册嵌入用户失败：%s %s", status, detail)
        raise EmbedProvisionError("嵌入用户还没有可用的对话通道（注册失败）")

    status, issued = await flute_call(
        "POST",
        f"/api/v1/accounts/{quote(uid, safe='')}/device-keys",
        token=admin,
        body={"label": f"embed:{principal.tenant}"[:64], "ttl_days": 0},
    )
    device_key = ""
    if isinstance(issued, dict):
        device_key = str(issued.get("device_key") or "").strip()
    if status != 201 or not device_key:
        logger.warning("[embed][WARN] ⚠️ 签发嵌入凭据失败：%s", status)
        raise EmbedProvisionError("嵌入用户还没有可用的对话通道（签发失败）")

    _save_credential(
        principal.tenant,
        principal.sub,
        {
            "device_key": device_key,
            "uid": uid,
            "label": f"embed:{principal.tenant}"[:64],
            "key_id": str(issued.get("key_id") or ""),
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        },
    )
    logger.info("[embed] 已为 uid=%s（租户 %s）签发牧笛凭据", uid, principal.tenant)
    return device_key


async def _call(
    method: str,
    path: str,
    *,
    principal: EmbedPrincipal,
    uid: str,
    body: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    """以嵌入用户身份调牧笛一次；401 时丢缓存重签**一次**（凭据被吊销/过期）。

    签发凭据失败（服务端没配运维令牌 / 牧笛拒绝注册）⇒ ``503``，**不是 500**：
    这是「通道还没准备好」的事实，页面应当能读出一句人话，而不是一张崩掉的栈。
    """
    try:
        token = await ensure_credential(principal, uid)
    except EmbedProvisionError as exc:
        logger.warning("[embed][WARN] ⚠️ 嵌入用户凭据不可用（uid=%s）：%s", uid, exc)
        return 503, {"error": "嵌入用户还没有可用的对话通道"}
    status, payload = await flute_call(method, path, token=token, body=body)
    if status != 401:
        return status, payload
    _drop_credential(principal.tenant, principal.sub)
    try:
        token = await ensure_credential(principal, uid)
    except EmbedProvisionError as exc:
        logger.warning("[embed][WARN] ⚠️ 重签嵌入凭据失败（uid=%s）：%s", uid, exc)
        return 503, {"error": "嵌入用户还没有可用的对话通道"}
    return await flute_call(method, path, token=token, body=body)


# ══════════════════════════════════════════════════════════════════
#  会话读数：未读口径 = ``last_seq - last_read_seq``
# ══════════════════════════════════════════════════════════════════


def _as_int(value: Any, default: int = 0) -> int:
    """宽容转 int：``None`` / 脏值 / bool 一律走 ``default``（不让上游脏数据抛 500）。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def last_read_seq_of(conv: Any) -> int:
    """这条会话读到哪了（牧笛 peek 会话的 ``read_seq``，即该账号的读游标）。

    牧笛的 ``unread_count`` 就是 ``last_seq - read_seq``；它把回执记在账号级
    ``receipts.read_seq``，网页是该账号唯一的读回执写入方，所以它就是这台设备的
    「读游标」（多设备 ``device_cursors.last_read_seq`` 目前没有 HTTP 读口）。
    """
    if not isinstance(conv, dict):
        return 0
    return max(0, _as_int(conv.get("read_seq")))


def unread_of(conv: Any) -> int:
    """未读数：优先用牧笛算好的 ``unread_count``，没有再自己减；负数归零。"""
    if not isinstance(conv, dict):
        return 0
    if conv.get("unread_count") is not None:
        return max(0, _as_int(conv.get("unread_count")))
    return max(0, _as_int(conv.get("last_seq")) - last_read_seq_of(conv))


def _seq_cursor(value: Any, name: str) -> int | None:
    """``after_seq`` / ``before_seq`` 解析：缺省 ``None``（= 没给这个方向）。

    非法 ⇒ ``ValueError``（由调用方翻成 400）。**不把脏游标当 0** —— 那会让
    「翻旧」悄悄退化成「从头补新」，页面看到的是彻底无关的一页（与网页聊天同口径）。
    """
    if value is None or value == "":
        return None
    try:
        cursor = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 必须是非负整数，收到 {value!r}") from None
    if cursor < 0:
        raise ValueError(f"{name} 必须是非负整数，收到 {value!r}")
    return cursor


# ══════════════════════════════════════════════════════════════════
#  响应
# ══════════════════════════════════════════════════════════════════


def _forbidden() -> web.Response:
    """统一的 403：一句话，**不带**任何原因细节。"""
    return web.json_response(
        {"ok": False, "error": GENERIC_403}, status=403, dumps=_dumps
    )


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _not_found(what: str) -> web.Response:
    return web.json_response(
        {"ok": False, "error": what}, status=404, dumps=_dumps
    )


def _upstream_error(status: int, payload: Any) -> web.Response:
    """把上游失败翻成可判读的响应（不回显上游原文里的内部细节）。"""
    if status in (401, 403):
        return web.json_response(
            {"ok": False, "error": "对话通道暂不可用（凭据未被接受）"}, status=503, dumps=_dumps
        )
    if status == 400:
        return web.json_response({"ok": False, "error": "请求不合法"}, status=400, dumps=_dumps)
    if status == 404:
        return _not_found("会话不存在")
    if status == 413:
        return web.json_response({"ok": False, "error": "消息过长"}, status=413, dumps=_dumps)
    if status == 429:
        return web.json_response({"ok": False, "error": "太频繁，请稍后再试"}, status=429, dumps=_dumps)
    detail = ""
    if isinstance(payload, dict):
        detail = str(payload.get("error") or "").strip()
    logger.info("[embed] 上游返回 %s：%s", status, detail)
    return web.json_response(
        {"ok": False, "error": "对话服务暂时不可用，请稍后重试"}, status=502, dumps=_dumps
    )


def _approval_error(status: int, payload: Any) -> web.Response:
    """授权接口的失败：**状态码原样透传**（403 / 404 / 409 / 410），文案自己给。

    页面靠这三个码把卡片就地改成「已决议 / 已过期」，所以不能像
    :func:`_upstream_error` 那样把 403 折成 503。嵌入窗面向第三方 ⇒ 只回一句
    中文，**不回显**上游原文（原文进日志）。
    """
    if status == 401:
        return _upstream_error(status, payload)      # 凭据不被接受 ⇒ 503，与其余接口同口径
    messages = {
        400: "请求不合法",
        403: "无权处理这条授权",
        404: "授权不存在",
        409: "这条授权已经处理过",
        410: "这条授权已过期",
    }
    body = payload if isinstance(payload, dict) else {}
    out: dict[str, Any] = {
        "ok": False,
        "error": messages.get(status, "授权服务暂时不可用，请稍后重试"),
        "upstream_status": status,
    }
    # `status` 这里指**授权状态**（approved / denied / expired），不是 HTTP 码
    for key in ("status", "choice", "decided_by", "approval_id"):
        value = body.get(key)
        if isinstance(value, str) and value:
            out[key] = value
    logger.info("[embed] 授权接口上游返回 %s：%s", status,
                str(body.get("error") or "")[:200])
    return web.json_response(
        out, status=status if 400 <= status < 600 else 502, dumps=_dumps
    )


def _html_response(html: str, *, tenant: str, status: int = 200) -> web.Response:
    """壳页响应：自带 CSP（frame-ancestors 按租户白名单）+ 不发 cookie。"""
    csp = (
        "default-src 'none'; "
        "img-src 'self' data:; "
        "style-src 'unsafe-inline'; "
        # 壳页的 CSS/JS 全内联（设计 §6：不依赖 /app 资源），因此必须放行内联；
        # 页面本身不含任何服务端拼进来的变量（令牌由 JS 从 location 读），
        # 所以「内联」不等于「可注入」。
        "script-src 'unsafe-inline'; "
        "connect-src 'self'; "
        "base-uri 'none'; "
        "form-action 'none'; "
        f"frame-ancestors {frame_ancestors(tenant)}"
    )
    resp = web.Response(text=html, content_type="text/html", status=status)
    resp.headers["Content-Security-Policy"] = csp
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


# ══════════════════════════════════════════════════════════════════
#  请求 → 身份
# ══════════════════════════════════════════════════════════════════


def _bearer(request: web.Request) -> str:
    header = request.headers.get("Authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return ""


def _principal(request: web.Request) -> tuple[EmbedPrincipal | None, web.Response | None]:
    """从请求头取令牌并校验；失败一律 403（原因只进日志）。"""
    try:
        return verify_token(_bearer(request)), None
    except EmbedAuthError as exc:
        logger.info("[embed] 拒绝 %s %s：%s", request.method, request.path, exc.reason)
        return None, _forbidden()


def _resolve_or_error(
    principal: EmbedPrincipal,
) -> tuple[str, web.Response | None]:
    try:
        uid = resolve_uid(principal)
        if uid:
            # 0.7.3 · #425：嵌入窗请求级入口 —— 解析出 uid = 这个人露面，盖 last_seen_at。
            from shepherd.identity_store import touch_last_seen

            touch_last_seen(uid)
        return uid, None
    except EmbedEmailVerificationRequired as exc:
        # 邮箱未验证：**不铸号、不绑 sub、不激活**，把原因原样交回门户（D4）。
        logger.info("[embed] 邮箱未验证（租户 %s）：%s", principal.tenant, exc)
        return "", web.json_response(
            {"ok": False, "error": "email_verification_required", "detail": str(exc)},
            status=403,
            dumps=_dumps,
        )
    except EmbedIdentityConflict as exc:
        # 绑定冲突：不改绑、不授予；账号合并只能人工做（D6）。
        logger.warning("[embed][WARN] ⚠️ 身份冲突（租户 %s）：%s", principal.tenant, exc)
        return "", web.json_response(
            {"ok": False, "error": "identity_conflict", "detail": str(exc)},
            status=409,
            dumps=_dumps,
        )
    except EmbedIdentityError as exc:
        logger.warning("[embed][WARN] ⚠️ 身份映射失败（租户 %s）：%s", principal.tenant, exc)
        return "", web.json_response(
            {"ok": False, "error": "身份服务暂时不可用，请稍后重试"}, status=503, dumps=_dumps
        )


async def _agent(
    principal: EmbedPrincipal, uid: str
) -> tuple[dict | None, web.Response | None]:
    """令牌里的 ``agent`` → 牧笛目录里的那个智能体（含白名单复核）。"""
    if not agent_allowed(principal.tenant, principal.agent):
        logger.info(
            "[embed] 越权：租户 %s 请求了白名单外的智能体（%s）",
            principal.tenant,
            principal.agent,
        )
        return None, _forbidden()

    status, payload = await _call(
        "GET", "/api/v1/agents", principal=principal, uid=uid
    )
    if status != 200 or not isinstance(payload, list):
        return None, _upstream_error(status, payload)

    wanted = principal.agent.strip().lower()
    for row in payload:
        contact = im.contact_view(row) if isinstance(row, dict) else None
        if not contact:
            continue
        if wanted not in (contact["uid"].lower(), contact["handle"].lower()):
            continue
        # 白名单可能写的是 uid 也可能写的是 handle —— 两种写法都认，复核用解析出的
        # 真实身份再做一次（令牌里的 ``agent`` 只是一个名字）。
        if not (
            agent_allowed(principal.tenant, contact["uid"])
            or agent_allowed(principal.tenant, contact["handle"])
        ):
            return None, _forbidden()
        return contact, None
    return None, _not_found("智能体不在目录里")


async def _own_conversation(
    principal: EmbedPrincipal, uid: str, agent: dict, cid: str
) -> tuple[dict | None, web.Response | None]:
    """会话必须是「本 uid ↔ 令牌里那个智能体」的那一条（与消息/回执同一条判据）。

    牧笛自己也会按参与者鉴权，但两处都判一次才对得上「越权不许存在性探测」。
    """
    status, conv = await _call(
        "GET", f"/api/v1/conversations/{quote(cid, safe='')}", principal=principal, uid=uid
    )
    if status != 200 or not isinstance(conv, dict):
        return None, _upstream_error(status, conv)
    if str((conv.get("peer") or {}).get("uid") or "") != agent["uid"]:
        logger.info("[embed] 越权：会话 %s 的对端不是令牌里的智能体", cid)
        return None, _forbidden()
    return conv, None


# ══════════════════════════════════════════════════════════════════
#  处理器
# ══════════════════════════════════════════════════════════════════


async def get_page(request: web.Request) -> web.StreamResponse:
    """``GET /embed?token=…`` —— iframe 壳页（非法令牌 ⇒ 403 页，不泄露任何信息）。"""
    try:
        principal = verify_token(request.query.get("token", ""))
    except EmbedAuthError as exc:
        logger.info("[embed] 拒绝壳页请求：%s", exc.reason)
        return _html_response(_ERROR_HTML, tenant="", status=403)
    if tenant_config(principal.tenant) is None:      # 双重保险：验签已保证存在
        return _html_response(_ERROR_HTML, tenant="", status=403)
    return _html_response(_shell_html(principal.tenant), tenant=principal.tenant)


async def post_session(request: web.Request) -> web.Response:
    """``POST /embed/api/session`` —— 打开窗口：我是谁、跟谁聊、会话到哪了。

    会话不存在时**不建**（``conversation_id`` 为空）：牧笛的会话 id 是首次发送时分配
    的服务端 id，网页/嵌入都不在本地造 id。
    """
    principal, error = _principal(request)
    if principal is None:
        return error if error is not None else _forbidden()
    uid, error = _resolve_or_error(principal)
    if error is not None:
        return error
    agent, error = await _agent(principal, uid)
    if agent is None:
        return error if error is not None else _not_found("智能体不在目录里")

    status, convs = await _call("GET", "/api/v1/conversations", principal=principal, uid=uid)
    if status != 200 or not isinstance(convs, dict):
        return _upstream_error(status, convs)

    conv = pick_conversation(convs.get("conversations"), agent["uid"])
    return web.json_response(
        {
            "ok": True,
            "tenant": principal.tenant,
            "uid": uid,
            "peer_uid": agent["uid"],
            "conversation_id": str((conv or {}).get("conversation_id") or ""),
            "agent": {
                "handle": agent["handle"],
                "name": agent["display_name"],
                "online": bool(agent.get("online")),
            },
            "last_seq": int((conv or {}).get("last_seq") or 0),
            "last_read_seq": last_read_seq_of(conv),
            "unread": unread_of(conv),
        },
        dumps=_dumps,
    )


async def get_messages(request: web.Request) -> web.Response:
    """``GET /embed/api/messages`` —— 增量拉（``after_seq`` 之后）或翻最近一页（``before_seq``）。

    两个游标互斥（与牧笛、网页聊天同一口径）：``after_seq`` = 「补新」，``before_seq`` =
    「取 ``seq < before_seq`` 的最近 ``limit`` 条」（首屏用 ``last_seq + 1`` 一次拿到最新一页，
    不必从头翻到底）。

    归属校验是**这一层**的事：会话必须是「本 uid ↔ 令牌里那个 agent」的那一条。
    牧笛自己也会按参与者鉴权，但两处都判一次才对得上「越权不许存在性探测」。
    """
    principal, error = _principal(request)
    if principal is None:
        return error if error is not None else _forbidden()
    uid, error = _resolve_or_error(principal)
    if error is not None:
        return error
    agent, error = await _agent(principal, uid)
    if agent is None:
        return error if error is not None else _not_found("智能体不在目录里")

    cid = str(request.query.get("conversation_id") or "").strip()
    try:
        after_seq = _seq_cursor(request.query.get("after_seq"), "after_seq")
        before_seq = _seq_cursor(request.query.get("before_seq"), "before_seq")
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400, dumps=_dumps)
    if after_seq is not None and before_seq is not None:
        return web.json_response(
            {"ok": False, "error": "after_seq 与 before_seq 互斥，只能给一个"},
            status=400,
            dumps=_dumps,
        )
    limit = min(max(_as_int(request.query.get("limit"), DEFAULT_HISTORY_LIMIT), 1), 200)

    if not cid:      # 还没有会话：空线程，不是错误
        return web.json_response(
            {
                "ok": True,
                "conversation_id": "",
                "after_seq": 0,
                "before_seq": 0,
                "last_seq": 0,
                "last_read_seq": 0,
                "unread": 0,
                "has_more": False,
                "messages": [],
            },
            dumps=_dumps,
        )

    status, conv = await _call(
        "GET", f"/api/v1/conversations/{quote(cid, safe='')}", principal=principal, uid=uid
    )
    if status != 200 or not isinstance(conv, dict):
        return _upstream_error(status, conv)
    peer_uid = str((conv.get("peer") or {}).get("uid") or "")
    if peer_uid != agent["uid"]:
        logger.info("[embed] 越权：会话 %s 的对端不是令牌里的智能体", cid)
        return _forbidden()

    upstream = f"/api/v1/conversations/{quote(cid, safe='')}/messages"
    if before_seq is not None:
        upstream += f"?before_seq={before_seq}&limit={limit}"
    else:
        upstream += f"?after_seq={after_seq or 0}&limit={limit}"
    status, page = await _call("GET", upstream, principal=principal, uid=uid)
    if status != 200 or not isinstance(page, dict):
        return _upstream_error(status, page)

    rows = [message_view(m) for m in (page.get("messages") or []) if isinstance(m, dict)]
    return web.json_response(
        {
            "ok": True,
            "conversation_id": cid,
            "after_seq": int(page.get("after_seq") or after_seq or 0),
            "before_seq": int(page.get("before_seq") or before_seq or 0),
            "last_seq": int(page.get("last_seq") or 0),
            "last_read_seq": last_read_seq_of(conv),
            "unread": unread_of(conv),
            "has_more": bool(page.get("has_more")),
            "messages": rows,
        },
        dumps=_dumps,
    )


async def post_send(request: web.Request) -> web.Response:
    """``POST /embed/api/send`` —— 以该 uid 的身份发一条（``msg_type=chat``，与网页同一条链路）。"""
    principal, error = _principal(request)
    if principal is None:
        return error if error is not None else _forbidden()
    uid, error = _resolve_or_error(principal)
    if error is not None:
        return error
    agent, error = await _agent(principal, uid)
    if agent is None:
        return error if error is not None else _not_found("智能体不在目录里")

    try:
        body = await request.json()
    except (ValueError, json.JSONDecodeError):
        return web.json_response({"ok": False, "error": "JSON 无效"}, status=400, dumps=_dumps)
    if not isinstance(body, dict):
        return web.json_response(
            {"ok": False, "error": "请求体必须是对象"}, status=400, dumps=_dumps
        )

    text = str(body.get("text") or "")
    if not text.strip():
        return web.json_response(
            {"ok": False, "error": "text 不能为空"}, status=400, dumps=_dumps
        )
    if len(text) > MAX_MESSAGE_CHARS:
        return web.json_response({"ok": False, "error": "消息过长"}, status=413, dumps=_dumps)

    client_msg_id = str(body.get("client_msg_id") or "").strip()[:128] or uuid.uuid4().hex
    payload: dict[str, Any] = {
        "to": agent["uid"],
        "msg_type": "chat",     # 人发的 chat：要回话，但不进 A2A 状态机
        "content": text,
        "msg_id": client_msg_id,
    }
    conversation_id = str(body.get("conversation_id") or "").strip()
    if conversation_id:
        payload["conversation_id"] = conversation_id

    status, result = await _call(
        "POST", "/api/v1/messages", principal=principal, uid=uid, body=payload
    )
    if status not in (200, 201) or not isinstance(result, dict):
        return _upstream_error(status, result)

    message = {
        "seq": int(result.get("seq") or 0),
        "msg_id": str(result.get("msg_id") or client_msg_id),
        "sender_uid": str(result.get("sender_uid") or uid),
        "sender_handle": str(result.get("sender_handle") or ""),
        "sender_kind": "human",
        "msg_type": str(result.get("msg_type") or "chat"),
        "content": text,
        "created_at": str(result.get("created_at") or ""),
        "meta": {},
    }
    return web.json_response(
        {
            "ok": True,
            "duplicate": bool(result.get("duplicate")),
            "conversation_id": str(result.get("conversation_id") or conversation_id),
            "message": message,
        },
        status=201 if status == 201 else 200,
        dumps=_dumps,
    )


async def post_receipt(request: web.Request) -> web.Response:
    """``POST /embed/api/receipts`` —— 读到 ``seq``：推进未读游标（``state=read``）。

    壳页**停在底部且可见**时才调用（与网页聊天 §14 同一语义）：滚在中途不该替用户
    推进游标。未读口径复用牧笛会话的 ``last_seq - last_read_seq``，回执成功后把新的
    ``unread`` 一并带回，壳页据此把父页红点清零。
    """
    principal, error = _principal(request)
    if principal is None:
        return error if error is not None else _forbidden()
    uid, error = _resolve_or_error(principal)
    if error is not None:
        return error
    agent, error = await _agent(principal, uid)
    if agent is None:
        return error if error is not None else _not_found("智能体不在目录里")

    try:
        body = await request.json()
    except (ValueError, json.JSONDecodeError):
        return web.json_response({"ok": False, "error": "JSON 无效"}, status=400, dumps=_dumps)
    if not isinstance(body, dict):
        return web.json_response(
            {"ok": False, "error": "请求体必须是对象"}, status=400, dumps=_dumps
        )

    cid = str(body.get("conversation_id") or "").strip()
    if not cid:
        return web.json_response({"ok": False, "error": "缺 conversation_id"}, status=400, dumps=_dumps)
    seq = _as_int(body.get("seq"), -1)
    if seq <= 0:
        return web.json_response(
            {"ok": False, "error": "seq 必须是正整数"}, status=400, dumps=_dumps
        )

    # 归属校验（与拉消息同一条判据）：会话必须是「本 uid ↔ 令牌里那个 agent」的那一条。
    status, conv = await _call(
        "GET", f"/api/v1/conversations/{quote(cid, safe='')}", principal=principal, uid=uid
    )
    if status != 200 or not isinstance(conv, dict):
        return _upstream_error(status, conv)
    if str((conv.get("peer") or {}).get("uid") or "") != agent["uid"]:
        logger.info("[embed] 越权：会话 %s 的对端不是令牌里的智能体", cid)
        return _forbidden()

    status, result = await _call(
        "POST",
        f"/api/v1/conversations/{quote(cid, safe='')}/receipts",
        principal=principal,
        uid=uid,
        body={"seq": seq, "state": "read"},
    )
    if status != 200 or not isinstance(result, dict):
        return _upstream_error(status, result)

    read_seq = max(0, _as_int(result.get("read_seq"), seq))
    last_seq = max(_as_int(conv.get("last_seq")), read_seq)
    return web.json_response(
        {
            "ok": True,
            "conversation_id": cid,
            "seq": seq,
            "read_seq": read_seq,
            "last_seq": last_seq,
            "unread": max(0, last_seq - read_seq),
        },
        dumps=_dumps,
    )


async def get_approvals(request: web.Request) -> web.Response:
    """``GET /embed/api/approvals?conversation_id=&status=`` —— 授权卡片的数据源。

    与消息同一条归属判据（会话必须是「本 uid ↔ 令牌里那个 agent」）：嵌入窗只认
    令牌里的那一个智能体，别的会话一律 403，不做存在性探测。还没有会话 ⇒ 空表
    （不是错误，与 ``/embed/api/messages`` 同口径）。
    """
    principal, error = _principal(request)
    if principal is None:
        return error if error is not None else _forbidden()
    uid, error = _resolve_or_error(principal)
    if error is not None:
        return error
    agent, error = await _agent(principal, uid)
    if agent is None:
        return error if error is not None else _not_found("智能体不在目录里")

    cid = str(request.query.get("conversation_id") or "").strip()
    wanted = str(request.query.get("status") or "").strip()
    if wanted and wanted not in im.APPROVAL_STATUSES:
        return web.json_response(
            {"ok": False, "error": "status 不合法"}, status=400, dumps=_dumps
        )
    if not cid:
        return web.json_response(
            {"ok": True, "conversation_id": "", "status": wanted, "count": 0,
             "server_now": time.strftime("%Y-%m-%d %H:%M:%S"), "approvals": []},
            dumps=_dumps,
        )

    _conv, error = await _own_conversation(principal, uid, agent, cid)
    if error is not None:
        return error

    upstream = f"/api/v1/conversations/{quote(cid, safe='')}/approvals"
    if wanted:
        upstream += f"?status={quote(wanted, safe='')}"
    status, page = await _call("GET", upstream, principal=principal, uid=uid)
    if status != 200 or not isinstance(page, dict):
        return _approval_error(status, page)

    items = []
    for row in page.get("approvals") or []:
        view = im.approval_view(row) if isinstance(row, dict) else None
        if view:
            items.append(view)
    return web.json_response(
        {
            "ok": True,
            "conversation_id": cid,
            "status": wanted,
            "count": len(items),
            "server_now": time.strftime("%Y-%m-%d %H:%M:%S"),
            "approvals": items,
        },
        dumps=_dumps,
    )


async def post_approval_resolve(request: web.Request) -> web.Response:
    """``POST /embed/api/approvals/resolve`` —— 嵌入窗里的决策（走 device_key 身份）。

    与网页那条代理**同一套语义**：状态码原样透传（409 已决议 / 410 已过期），页面
    据此就地改卡片；文案用我们自己的（嵌入窗面向第三方，不回显上游原文）。
    """
    principal, error = _principal(request)
    if principal is None:
        return error if error is not None else _forbidden()
    uid, error = _resolve_or_error(principal)
    if error is not None:
        return error
    agent, error = await _agent(principal, uid)
    if agent is None:
        return error if error is not None else _not_found("智能体不在目录里")

    try:
        body = await request.json()
    except (ValueError, json.JSONDecodeError):
        return web.json_response({"ok": False, "error": "JSON 无效"}, status=400, dumps=_dumps)
    if not isinstance(body, dict):
        return web.json_response(
            {"ok": False, "error": "请求体必须是对象"}, status=400, dumps=_dumps
        )

    cid = str(body.get("conversation_id") or "").strip()[:128]
    approval_id = str(body.get("approval_id") or "").strip()[:64]
    choice = str(body.get("choice") or "").strip()[:64]
    if not cid or not approval_id or not choice:
        return web.json_response(
            {"ok": False, "error": "缺 conversation_id / approval_id / choice"},
            status=400,
            dumps=_dumps,
        )

    _conv, error = await _own_conversation(principal, uid, agent, cid)
    if error is not None:
        return error

    status, payload = await _call(
        "POST",
        f"/api/v1/conversations/{quote(cid, safe='')}"
        f"/approvals/{quote(approval_id, safe='')}/resolve",
        principal=principal,
        uid=uid,
        body={"choice": choice},
    )
    if status != 200 or not isinstance(payload, dict):
        return _approval_error(status, payload)

    return web.json_response(
        {
            "ok": True,
            "approval_id": str(payload.get("approval_id") or approval_id),
            "conversation_id": str(payload.get("conversation_id") or cid),
            "status": str(payload.get("status") or ""),
            "choice": str(payload.get("choice") or choice),
            "decided_by": str(payload.get("decided_by") or ""),
            "decided_at": str(payload.get("decided_at") or ""),
            "server_now": time.strftime("%Y-%m-%d %H:%M:%S"),
        },
        dumps=_dumps,
    )


def register(app: web.Application) -> None:
    """挂上嵌入窗的入口（鉴权与 CSP 都由本模块自己负责）。"""
    app.router.add_get("/embed", get_page)
    app.router.add_post("/embed/api/session", post_session)
    app.router.add_get("/embed/api/messages", get_messages)
    app.router.add_post("/embed/api/send", post_send)
    app.router.add_post("/embed/api/receipts", post_receipt)
    # 授权卡片（设计 §11.4）：只读数据 + 人的决策；agent 只能申请，不走这两条
    app.router.add_get("/embed/api/approvals", get_approvals)
    app.router.add_post("/embed/api/approvals/resolve", post_approval_resolve)


# ══════════════════════════════════════════════════════════════════
#  壳页（内联 CSS/JS，不依赖 /ui、/app）
# ══════════════════════════════════════════════════════════════════


#: 共用组件的源码缓存（读一次就够；读不到 ⇒ 空串，壳页照常可用）
_APPROVAL_CARD_JS: "str | None" = None


def _approval_card_js() -> str:
    """授权卡片的渲染/决策逻辑：与网页壳**同一份文件**（``static/approval-card.js``）。

    壳页刻意不依赖 ``/ui``、``/app``（设计 §6：内联 CSS/JS），所以这里把源码内联
    进页面 —— 逻辑只有一份，两个壳不会各写一套、各修一遍。
    读不到文件 ⇒ 空串（卡片不出现，聊天/未读/续期一切照旧）。
    """
    global _APPROVAL_CARD_JS
    if _APPROVAL_CARD_JS is None:
        try:
            _APPROVAL_CARD_JS = (
                Path(__file__).parent / "static" / "approval-card.js"
            ).read_text(encoding="utf-8")
        except OSError:
            logger.warning("[embed] 读不到 static/approval-card.js：授权卡片不可用")
            _APPROVAL_CARD_JS = ""
    return _APPROVAL_CARD_JS


def _shell_html(tenant: str) -> str:
    """壳页 HTML：把该租户的登记域名（与 ``frame-ancestors`` 同一份）与两个节流常量注进去。

    域名走 ``<meta name="embed-origins">`` 而不是 JS 字面量：``content`` 属性由
    :func:`html.escape` 转义，配置里就算混进怪字符也只会变成一段无害文本。
    壳页拿它做两件事 —— ``postMessage`` 的 ``targetOrigin``（**绝不写 ``*``**）和
    收消息时的 origin 白名单。
    """
    cfg = tenant_config(tenant)
    origins = cfg.origins if cfg else ()
    return (
        _SHELL_HTML.replace("__APPROVAL_CARD_JS__", _approval_card_js())
        .replace("__EMBED_ORIGINS__", html.escape(" ".join(origins), quote=True))
        .replace("__NEED_TOKEN_LEAD_MS__", str(NEED_TOKEN_LEAD_SECONDS * 1000))
        .replace("__RESIZE_MIN_INTERVAL_MS__", str(RESIZE_MIN_INTERVAL_MS))
    )


_ERROR_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>对话窗</title>
<style>
  html,body{height:100%;margin:0;background:#f5f6f8;color:#3c4043;
    font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
  .wrap{height:100%;display:flex;align-items:center;justify-content:center;padding:24px;text-align:center}
  .tip{max-width:22em;color:#8a8f98}
</style></head>
<body><div class="wrap"><p class="tip">对话窗暂不可用（链接可能已失效，请刷新页面重试）。</p></div></body>
</html>"""

_SHELL_HTML = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="embed-origins" content="__EMBED_ORIGINS__">
<title>对话窗</title>
<style>
  :root{--bg:#fff;--muted:#8a8f98;--line:#eceef1;--me:#2f7cf6;--them:#f2f3f5;--err:#d93025;--panel:#fff;--badge-bg:#f1f3f4}
  *{box-sizing:border-box}
  html,body{height:100%;margin:0}
  body{display:flex;flex-direction:column;background:var(--bg);color:#202124;
    font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
  header{display:flex;align-items:center;gap:8px;padding:10px 14px;border-bottom:1px solid var(--line);flex:0 0 auto}
  .dot{width:8px;height:8px;border-radius:50%;background:#c4c7cc;flex:0 0 auto}
  .dot.on{background:#34a853}
  h1{font-size:14px;font-weight:600;margin:0;flex:1 1 auto;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .who{color:var(--muted);font-size:12px}
  main{flex:1 1 auto;overflow-y:auto;padding:14px;display:flex;flex-direction:column;gap:8px}
  .row{display:flex}
  .row.me{justify-content:flex-end}
  .bubble{max-width:78%;padding:8px 12px;border-radius:12px;background:var(--them);
    white-space:pre-wrap;word-break:break-word}
  .row.me .bubble{background:var(--me);color:#fff}
  .meta{font-size:11px;color:var(--muted);margin:0 4px 2px}
  .row.me .meta{text-align:right}
  footer{flex:0 0 auto;border-top:1px solid var(--line);padding:10px;display:flex;gap:8px;align-items:flex-end}
  textarea{flex:1 1 auto;resize:none;min-height:38px;max-height:120px;padding:9px 10px;border:1px solid var(--line);
    border-radius:10px;font:inherit;outline:none}
  textarea:focus{border-color:#c6d4ef}
  button{flex:0 0 auto;height:38px;padding:0 14px;border:0;border-radius:10px;background:var(--me);color:#fff;
    font:inherit;cursor:pointer}
  button:disabled{opacity:.45;cursor:default}
  .hint{padding:6px 14px;color:var(--err);font-size:12px;display:none}
  .empty{margin:auto;color:var(--muted);text-align:center;font-size:13px}
  /* 授权卡片（设计 approval.md §11.4）：与网页壳同一套类名，窄容器不溢出 */
  .approval-card{align-self:stretch;max-width:100%;min-width:0;padding:10px 12px;
    border:1px solid var(--line);border-radius:12px;background:var(--panel);
    display:flex;flex-direction:column;gap:8px}
  .approval-card.decided{border-color:var(--line);color:var(--muted)}
  .ap-head{display:flex;align-items:center;gap:8px;flex-wrap:wrap;min-width:0}
  .ap-title{flex:1 1 auto;min-width:0;font-weight:600;overflow:hidden;
    text-overflow:ellipsis;white-space:nowrap}
  .ap-risk{flex:0 0 auto;font-size:11px;line-height:1.6;padding:1px 8px;border-radius:999px;
    background:#fdecea;border:1px solid #f6cfcb;color:#c5221f}
  .approval-card.decided .ap-risk{background:var(--badge-bg);border-color:transparent;color:var(--muted)}
  .ap-body{font-size:13px;line-height:1.55;white-space:pre-wrap;word-break:break-word;
    overflow-wrap:anywhere}
  .ap-body.ap-folded{display:-webkit-box;-webkit-line-clamp:4;-webkit-box-orient:vertical;
    overflow:hidden}
  .ap-more{align-self:flex-start;padding:0;border:0;background:none;color:var(--me);
    font:inherit;font-size:12px;cursor:pointer}
  .ap-actions{display:flex;gap:8px;flex-wrap:wrap}
  .ap-btn{flex:1 1 auto;min-width:0;padding:8px 12px;border:1px solid var(--line);
    border-radius:9px;background:var(--panel);color:inherit;font:inherit;font-size:13px;
    cursor:pointer;white-space:normal;word-break:break-word}
  .ap-btn-primary{background:var(--me);border-color:var(--me);color:#fff}
  .ap-btn-danger{border-color:#e0b4b0;color:#c5221f}
  .ap-btn:disabled{opacity:.5;cursor:default}
  .ap-foot{display:flex;gap:8px;flex-wrap:wrap;font-size:12px;color:var(--muted)}
  .ap-countdown{font-variant-numeric:tabular-nums}
  .ap-state{font-size:12px;color:var(--muted)}
</style></head>
<body>
<header>
  <span class="dot" id="dot"></span>
  <h1 id="name">对话</h1>
  <span class="who" id="who"></span>
</header>
<main id="list"><div class="empty" id="empty">正在连接…</div></main>
<div class="hint" id="hint"></div>
<footer>
  <textarea id="input" rows="1" placeholder="说点什么…（Enter 发送，Shift+Enter 换行）"></textarea>
  <button id="send" disabled>发送</button>
</footer>
<script>
/* ── 纯函数区（无 DOM 依赖）─────────────────────────────────────
   两个验收判据都在这里：令牌续期的触发时机、origin 白名单（精确匹配）。
   单测用 node 直接跑这一段（见 tests/test_web_embed.py）。 */
(function(g){
  "use strict";
  var NEED_TOKEN_LEAD_MS = __NEED_TOKEN_LEAD_MS__;
  var RESIZE_MIN_INTERVAL_MS = __RESIZE_MIN_INTERVAL_MS__;
  var NEED_TOKEN_MIN_GAP_MS = 5000;

  function num(value){ var n = Number(value); return isFinite(n) ? n : 0; }

  g.__embedPure = {
    NEED_TOKEN_LEAD_MS: NEED_TOKEN_LEAD_MS,
    RESIZE_MIN_INTERVAL_MS: RESIZE_MIN_INTERVAL_MS,
    NEED_TOKEN_MIN_GAP_MS: NEED_TOKEN_MIN_GAP_MS,

    /* 令牌里的过期时刻（秒）：只解码不验签（验签是服务端的事）；读不出 ⇒ 0 */
    tokenExp: function(jwt){
      try {
        var part = String(jwt || "").split(".")[1] || "";
        if (!part) { return 0; }
        var b64 = part.replace(/-/g, "+").replace(/_/g, "/");
        while (b64.length % 4) { b64 += "="; }
        var payload = JSON.parse(g.atob(b64));
        var exp = num(payload && payload.exp);
        return exp > 0 ? exp : 0;
      } catch (e) { return 0; }
    },

    /* 距「该向父页索要新令牌」还有多少毫秒：<0 = 不排期，0 = 现在就发 */
    needTokenDelayMs: function(expSec, nowMs){
      var exp = num(expSec);
      if (exp <= 0) { return -1; }
      var delay = exp * 1000 - NEED_TOKEN_LEAD_MS - num(nowMs);
      return delay > 0 ? delay : 0;
    },

    /* 只认租户登记域名：精确匹配（不做前缀、不做通配、不用反查） */
    originAllowed: function(origin, allowed){
      if (typeof origin !== "string" || !origin) { return false; }
      var list = allowed || [];
      for (var i = 0; i < list.length; i++) {
        if (list[i] === origin) { return true; }
      }
      return false;
    },

    /* 高度事件的最小间隔（毫秒）：保证 1 秒内不超过 5 次 */
    resizeWaitMs: function(lastSentAt, nowMs){
      var wait = RESIZE_MIN_INTERVAL_MS - (num(nowMs) - num(lastSentAt));
      return wait > 0 ? wait : 0;
    }
  };
})(window);
</script>
<script>
__APPROVAL_CARD_JS__
</script>
<script>
(function(){
  "use strict";
  var P = window.__embedPure;
  var TOKEN_KEY = "embed.token";

  var token = "";
  var convId = "";
  var lastSeq = 0;
  var lastReadSeq = 0;
  var peerUid = "";
  var seen = Object.create(null);
  var polling = false;
  var timer = null;
  var tokenTimer = null;
  var needTokenAt = 0;
  var lastUnread = -1;
  var tokensAdopted = 0;
  var droppedMessages = 0;
  var resizeTimer = null;
  var resizeSentAt = 0;
  var lastHeight = 0;

  var $ = function(id){ return document.getElementById(id); };
  var list = $("list"), hint = $("hint"), input = $("input"), sendBtn = $("send");
  var approvals = null;      // 授权卡片（共用组件；没有会话时不动）
  var selfUid = "";          // 本 uid：把 decided_by 显示成「我」

  /* 租户登记域名（与本页 CSP 的 frame-ancestors 同一份配置） */
  var origins = (function(){
    var meta = document.querySelector('meta[name="embed-origins"]');
    var raw = meta ? String(meta.getAttribute("content") || "") : "";
    return raw.split(/\s+/).filter(function(item){ return !!item; });
  })();

  function post(msg){
    /* 只发给租户登记域名：targetOrigin 精确匹配，绝不写 "*" */
    for (var i = 0; i < origins.length; i++) {
      try { window.parent.postMessage(msg, origins[i]); } catch (e) {}
    }
  }

  /* ── 令牌：排期索要 / 换新（换新不刷新页面） ─────────────── */

  function requestToken(){
    var now = Date.now();
    if (needTokenAt && now - needTokenAt < P.NEED_TOKEN_MIN_GAP_MS) { return; }
    needTokenAt = now;
    post({type: "embed:need-token"});
  }

  function scheduleToken(){
    if (tokenTimer) { clearTimeout(tokenTimer); tokenTimer = null; }
    var delay = P.needTokenDelayMs(P.tokenExp(token), Date.now());
    if (delay < 0) { return; }
    if (delay === 0) { requestToken(); return; }
    tokenTimer = setTimeout(requestToken, delay);
  }

  function adoptToken(value){
    if (typeof value !== "string" || !value || value === token) { return false; }
    token = value;
    try { sessionStorage.setItem(TOKEN_KEY, value); } catch (e) {}
    tokensAdopted += 1;
    hint.style.display = "none";        /* 旧令牌 403 的提示，换到新令牌就该撤 */
    scheduleToken();
    if (!timer) { open(); }             /* 从没打开成功过：用新令牌重试 */
    return true;
  }

  window.addEventListener("message", function(ev){
    /* 只认租户登记域名；其余（含伪造的 embed:token）一律丢弃，连解析都不做 */
    if (!P.originAllowed(ev.origin, origins)) {
      droppedMessages += 1;
      try { console.warn("[embed] 丢弃非白名单 origin 的消息：" + ev.origin); } catch (e) {}
      return;
    }
    var data = ev.data || {};
    if (data && data.type === "embed:token") { adoptToken(data.token); }
  });

  /* 令牌只留在内存 / sessionStorage：地址栏里的那一份用完就抹掉，
     免得进浏览器历史、Referer 或截图。 */
  var urlToken = new URLSearchParams(location.search).get("token") || "";
  if (urlToken) {
    try { sessionStorage.setItem(TOKEN_KEY, urlToken); } catch (e) {}
    token = urlToken;
    try { history.replaceState(null, "", location.pathname); } catch (e) {}
  } else {
    try { token = sessionStorage.getItem(TOKEN_KEY) || ""; } catch (e) { token = ""; }
  }

  /* ── 与后端的唯一通道 ─────────────────────────────────── */

  function fail(msg){
    hint.textContent = msg;
    hint.style.display = "block";
    scheduleResize();
  }

  function noteError(err){
    if (err && err.auth) {
      /* 令牌过期：绝不清空已渲染的消息，只是要一枚新的 */
      fail("令牌已过期，正在向页面申请新令牌…");
      requestToken();
      return;
    }
    fail((err && err.message) || "请求失败");
  }

  function api(path, options){
    options = options || {};
    options.headers = Object.assign({
      "Authorization": "Bearer " + token,
      "Accept": "application/json"
    }, options.body ? {"Content-Type": "application/json"} : {}, options.headers || {});
    return fetch(path, options).then(function(resp){
      return resp.json().catch(function(){ return {}; }).then(function(data){
        if (resp.status === 403) {
          var err = new Error(data.error || "令牌已失效");
          err.auth = true;
          throw err;
        }
        if (!resp.ok) { throw new Error(data.error || ("请求失败（" + resp.status + "）")); }
        return data;
      });
    });
  }

  /* ── 渲染 ────────────────────────────────────────────── */

  function bubble(row){
    var wrap = document.createElement("div");
    wrap.className = "row" + (row.sender_uid && row.sender_uid !== peerUid ? " me" : "");
    var box = document.createElement("div");
    var meta = document.createElement("div");
    meta.className = "meta";
    meta.textContent = row.sender_uid && row.sender_uid !== peerUid ? "我" : ($("name").textContent || "");
    var body = document.createElement("div");
    body.className = "bubble";
    body.textContent = row.content || "";
    box.appendChild(meta);
    box.appendChild(body);
    wrap.appendChild(box);
    return wrap;
  }

  function append(rows){
    var added = 0;
    rows.forEach(function(row){
      var key = String(row.seq || row.id || "");
      if (key && seen[key]) { return; }
      if (key) { seen[key] = true; }
      var empty = $("empty");
      if (empty) { empty.remove(); }
      list.appendChild(bubble(row));
      if (row.seq) { lastSeq = Math.max(lastSeq, row.seq); }
      added += 1;
    });
    if (added) { list.scrollTop = list.scrollHeight; }
    if (added) { scheduleResize(); }
  }

  /* ── 高度自适应：内容高度报给父页（节流 ≥ 220ms） ────────── */

  function contentHeight(){
    var header = document.querySelector("header");
    var footer = document.querySelector("footer");
    var h = (header ? header.offsetHeight : 0) + (footer ? footer.offsetHeight : 0);
    h += list ? list.scrollHeight : 0;
    if (hint && hint.style.display !== "none") { h += hint.offsetHeight; }
    h = Math.ceil(h);
    if (!isFinite(h) || h <= 0) { return 0; }
    return Math.min(Math.max(h, 160), 4096);
  }

  function flushResize(){
    resizeTimer = null;
    var height = contentHeight();
    if (!height || height === lastHeight) { return; }
    resizeSentAt = Date.now();
    lastHeight = height;
    post({type: "embed:resize", height: height});
  }

  function scheduleResize(){
    if (resizeTimer) { return; }        /* 已排队：合并成一次（节流） */
    resizeTimer = setTimeout(flushResize, P.resizeWaitMs(resizeSentAt, Date.now()));
  }

  /* ── 未读：口径 = last_seq - last_read_seq（服务端算，壳页只转发） ── */

  function setUnread(value){
    var count = Math.max(0, Number(value) || 0);
    if (count === lastUnread) { return; }
    lastUnread = count;
    post({type: "embed:unread", count: count});
  }

  function visible(){ return document.visibilityState !== "hidden"; }

  function atBottom(){
    if (!list) { return true; }
    if (!list.scrollHeight) { return true; }
    return (list.scrollHeight - list.scrollTop - list.clientHeight) <= 48;
  }

  /* 停在底部且可见 ⇒ 推进读游标（滚在中途不替用户做主） */
  function markRead(){
    if (!convId || !visible() || !lastSeq || lastSeq <= lastReadSeq) { return Promise.resolve(); }
    if (!atBottom()) { return Promise.resolve(); }
    var seq = lastSeq;
    return api("/embed/api/receipts", {
      method: "POST",
      body: JSON.stringify({conversation_id: convId, seq: seq})
    }).then(function(data){
      lastReadSeq = Math.max(lastReadSeq, Number(data.read_seq || seq));
      setUnread(Number(data.unread || 0));
    }).catch(function(err){
      if (err && err.auth) { requestToken(); }   /* 换了令牌下次再推，不打扰用户 */
    });
  }

  /* ── 拉取 ────────────────────────────────────────────── */

  /* 首屏：一次拿最新一页（before_seq = last_seq + 1），长会话也不从旧消息开始 */
  function loadRecent(){
    if (!convId) { return Promise.resolve(); }
    return api("/embed/api/messages?conversation_id=" + encodeURIComponent(convId) +
               "&before_seq=" + (Number(lastSeq) + 1) + "&limit=20")
      .then(function(data){
        if (data.messages && data.messages.length) { append(data.messages); }
        if (typeof data.last_read_seq === "number") {
          lastReadSeq = Math.max(lastReadSeq, data.last_read_seq);
        }
        setUnread(Number(data.unread || 0));
      })
      .catch(noteError);
  }

  /* 增量：after_seq 之后，一次最多补三页（避免 20 条上限把积压吃掉一段） */
  function pull(pagesLeft){
    return api("/embed/api/messages?conversation_id=" + encodeURIComponent(convId) +
               "&after_seq=" + lastSeq)
      .then(function(data){
        if (data.messages && data.messages.length) { append(data.messages); }
        if (data.has_more && pagesLeft > 1) { return pull(pagesLeft - 1); }
        return data;
      });
  }

  function loadNew(){
    if (!convId || polling) { return Promise.resolve(); }
    polling = true;
    return pull(3).then(function(data){
      if (!data) { return; }
      if (approvals) { approvals.refresh(); }    // 新申请 / 别处决策都要跟上
      if (visible() && atBottom()) { return markRead(); }
      setUnread(Number(data.unread || 0));
    }).catch(noteError).then(function(){ polling = false; });
  }

  /* 授权卡片：宿主只给容器 + 两个地址 + 请求头；状态判断与渲染都在组件里 */
  function startApprovals(){
    if (!window.ShellApprovals) { return; }      // 组件没内联进来：聊天照常，不报错
    if (!approvals) {
      approvals = window.ShellApprovals.create({
        mount: list,
        viewerUid: function(){ return selfUid; },
        listUrl: function(cid){
          return "/embed/api/approvals?conversation_id=" + encodeURIComponent(cid);
        },
        resolveUrl: "/embed/api/approvals/resolve",
        headers: function(){ return {"Authorization": "Bearer " + token}; },
        onError: fail,
        onLayout: scheduleResize
      });
    }
    approvals.setConversation(convId);
  }

  /* ── 打开 ────────────────────────────────────────────── */

  function open(){
    if (!token) { fail("缺少令牌，请让父页面重新打开对话窗"); return; }
    api("/embed/api/session", {method: "POST"}).then(function(data){
      peerUid = data.peer_uid || "";
      convId = data.conversation_id || "";
      lastSeq = Number(data.last_seq || 0);
      lastReadSeq = Number(data.last_read_seq || 0);
      var agent = data.agent || {};
      $("name").textContent = agent.name || agent.handle || "对话";
      selfUid = String(data.uid || "");
      $("who").textContent = agent.online ? "在线" : "离线";
      if (agent.online) { $("dot").classList.add("on"); }
      hint.style.display = "none";
      sendBtn.disabled = false;
      var empty = $("empty");
      if (empty) { empty.textContent = "还没有消息，先说句话吧"; }
      setUnread(Number(data.unread || 0));
      /* boot = 本文档的 timeOrigin：父页据此判断「换令牌有没有刷新页面」 */
      post({type: "embed:ready",
            boot: (window.performance && window.performance.timeOrigin) || Date.now()});
      scheduleResize();
      startApprovals();
      return loadRecent();
    }).then(function(){
      if (!timer) { timer = setInterval(loadNew, 3000); }
      if (visible() && atBottom()) { return markRead(); }
    }).catch(noteError);
  }

  function submit(){
    var text = input.value.trim();
    if (!text || sendBtn.disabled) { return; }
    sendBtn.disabled = true;
    input.value = "";
    scheduleResize();
    api("/embed/api/send", {
      method: "POST",
      body: JSON.stringify({conversation_id: convId, text: text,
                            client_msg_id: "embed-" + Date.now() + "-" + Math.random().toString(36).slice(2)})
    }).then(function(data){
      convId = data.conversation_id || convId;
      if (data.message) { append([data.message]); }
      return markRead();
    }).then(function(){ return loadNew(); })
      .catch(function(err){ input.value = text; noteError(err); })
      .then(function(){ sendBtn.disabled = false; input.focus(); });
  }

  sendBtn.addEventListener("click", submit);
  input.addEventListener("keydown", function(ev){
    if (ev.key === "Enter" && !ev.shiftKey) { ev.preventDefault(); submit(); }
  });
  input.addEventListener("input", function(){
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, 120) + "px";
    scheduleResize();
  });
  window.addEventListener("resize", scheduleResize);

  /* 回到前台：立即补一次（隐藏期间浏览器会把定时器降频），再决定是否推进已读 */
  document.addEventListener("visibilitychange", function(){
    if (!visible()) { return; }
    loadNew().then(function(){ return markRead(); });
    scheduleResize();
  });

  /* 同源诊断口（跨域父页拿不到）：自动化与嵌入方排查用 */
  window.__embedState = function(){
    return {
      boot: (window.performance && window.performance.timeOrigin) || 0,
      convId: convId,
      lastSeq: lastSeq,
      lastReadSeq: lastReadSeq,
      tokens: tokensAdopted,
      dropped: droppedMessages,
      unread: lastUnread,
      exp: P.tokenExp(token),
      origins: origins.slice()
    };
  };

  scheduleToken();   /* exp 已在 60 秒内 ⇒ 立刻要新令牌，不等第一次请求 403 */
  open();
})();
</script>
</body></html>"""
