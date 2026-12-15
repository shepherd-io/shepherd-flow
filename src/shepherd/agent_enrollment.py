"""智能体自助注册 · 可信 issuer 断言（#93a）。

真源：``docs/design/agent-enrollment.md``、``docs/contracts/api-v1.yaml``。

Design: docs/design/agent-enrollment.md

职责边界（本模块是**纯校验**，不写库）：

- 读取 ``SHEPHERD_AGENT_ENROLLMENT_SECRETS``（``"<issuer>:<tenant>"`` → secret 或
  secret 列表；列表用于轮换）。未配置 ⇒ :class:`EnrollmentNotConfigured`
  （API 层映射 503 ``enrollment_not_configured``，整体 fail closed）。
- 用标准库 ``hmac`` / ``hashlib`` 验 HS256 compact JWT（**不引入 JWT 依赖**）。
- issuer / tenant 白名单复用 :mod:`shepherd.identity_lookup` 的登记表读取逻辑
  （``registered_issuers``），不另抄一份登记表。
- 进程内有界 TTL 重放拒绝：``jti`` 必填，验签与时间窗通过后才登记；
  跨进程边界见设计文档（本实现只覆盖单进程；多 worker 部署需在前面做
  会话粘滞或改用共享存储 —— **不是**静默忽略 jti）。
- 身份字段只从已验签断言取；本模块不读请求体。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from . import identity_lookup

logger = logging.getLogger(__name__)

#: 密钥配置：JSON 映射 ``"<issuer>:<tenant>" -> secret | [secret, ...]``。
SECRETS_ENV = "SHEPHERD_AGENT_ENROLLMENT_SECRETS"
#: 断言请求头（可信 issuer / integration service 携带 HS256 compact JWT）。
ASSERTION_HEADER = "X-Shepherd-Issuer-Assertion"
#: 唯一接受的签名算法。
JWT_ALG = "HS256"
#: 断言 TTL 上限（秒）与允许的时钟偏差（秒）。
MAX_TTL_SECONDS = 120
CLOCK_SKEW_SECONDS = 30
#: 必填 claims / 可选 claims。
REQUIRED_CLAIMS = ("iss", "tenant", "sub", "iat", "exp", "jti")
OPTIONAL_CLAIMS = ("display_name", "handle")
#: 字符串 claim 的长度上限（与身份账本字段上限一致）。
MAX_CLAIM_CHARS = 512
#: 进程内重放缓存的有界上限（超过先清过期，再按插入顺序淘汰最旧）。
MAX_REPLAY_ENTRIES = 4096

#: issuer / tenant 形状（与 ``identity_lookup`` 同一口径的登记名 slug）。
_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_B64URL_SEGMENT = re.compile(r"^[A-Za-z0-9_-]+$")


class EnrollmentError(RuntimeError):
    """注册校验失败基类 —— 子类各自对应一个明确的拒绝理由。"""


class EnrollmentNotConfigured(EnrollmentError):
    """未配置 enrollment 密钥（或该 issuer:tenant 没有密钥）⇒ 503 fail closed。"""


class InvalidAssertion(EnrollmentError):
    """断言形状 / claims / TTL 不合格 ⇒ 400（``reason`` 是稳定 token）。"""

    def __init__(self, reason: str, **details: Any) -> None:
        super().__init__(reason)
        self.reason = reason
        self.details = {key: value for key, value in details.items() if value not in (None, "")}


class AssertionUnauthorized(EnrollmentError):
    """签名不对 / 已过期 / 尚未生效 / 缺少断言 ⇒ 401（``reason`` 进 details）。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class AssertionReplayed(EnrollmentError):
    """同一 ``(iss, tenant, jti)`` 在有效窗口内被再次使用 ⇒ 409。"""


@dataclass(frozen=True)
class VerifiedAssertion:
    """一条已验签、已过白名单与重放检查的 issuer 断言（归一化后的身份事实）。"""

    issuer: str
    tenant: str
    sub: str
    jti: str
    iat: int
    exp: int
    display_name: str = ""
    handle: str = ""

    @property
    def channel(self) -> str:
        """绑定表渠道名：``<issuer>:<tenant>``（与查找侧同口径）。"""
        return f"{self.issuer}:{self.tenant}"


# ── 配置 · Secrets ─────────────────────────────────────────────────────


def _as_secret_list(value: Any) -> tuple[str, ...]:
    """一个配置值 ⇒ 非空密钥序列（str 单把 / list 多把轮换）."""
    if isinstance(value, str):
        values: list[Any] = [value]
    elif isinstance(value, (list, tuple)):
        values = list(value)
    else:
        return ()
    out: list[str] = []
    for item in values:
        if not isinstance(item, str):
            continue
        secret = item.strip()
        if secret and secret not in out:
            out.append(secret)
    return tuple(out)


def configured_secrets() -> dict[str, tuple[str, ...]]:
    """当前生效的 enrollment 密钥表（每次重算：改环境变量即生效，测试可注入）。

    缺失 / 坏 JSON / 顶层不是对象 ⇒ 空表（整体 fail closed ⇒ 503）。
    """
    raw = os.environ.get(SECRETS_ENV, "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning(
            "[enrollment][WARN] ⚠️ %s 不是合法 JSON（按未配置处理）：%s", SECRETS_ENV, exc
        )
        return {}
    if not isinstance(data, dict):
        logger.warning(
            "[enrollment][WARN] ⚠️ %s 必须是 JSON 对象（收到 %s）",
            SECRETS_ENV,
            type(data).__name__,
        )
        return {}
    out: dict[str, tuple[str, ...]] = {}
    for raw_key, raw_value in data.items():
        if not isinstance(raw_key, str) or ":" not in raw_key:
            logger.warning("[enrollment][WARN] ⚠️ 忽略不合法的密钥键（需要 issuer:tenant）")
            continue
        issuer_part, _, tenant_part = raw_key.partition(":")
        issuer = issuer_part.strip().lower()
        tenant = tenant_part.strip().lower()
        if not _NAME_PATTERN.match(issuer) or not _NAME_PATTERN.match(tenant):
            logger.warning("[enrollment][WARN] ⚠️ 忽略形状不合法的密钥键：%r", raw_key)
            continue
        secrets = _as_secret_list(raw_value)
        if secrets:
            out[f"{issuer}:{tenant}"] = secrets
    return out


def enrollment_configured() -> bool:
    """是否配置了任意一把 enrollment 密钥（为空 ⇒ 入口 503 fail closed）。"""
    return bool(configured_secrets())


# ── 重放缓存 · In-process replay guard ─────────────────────────────────

_REPLAY_LOCK = threading.Lock()
_REPLAY_SEEN: OrderedDict[str, float] = OrderedDict()


def reset_replay_cache() -> None:
    """清空进程内重放缓存（测试隔离用；生产不调用）。"""
    with _REPLAY_LOCK:
        _REPLAY_SEEN.clear()


def _consume_jti(issuer: str, tenant: str, jti: str, *, expires_at: float, now: float) -> bool:
    """登记一个 jti；已存在且未过期 ⇒ ``False``（重放）。调用方在锁外已做形状校验。"""
    key = f"{issuer}:{tenant}:{jti}"
    with _REPLAY_LOCK:
        stale = [item for item, expiry in _REPLAY_SEEN.items() if expiry <= now]
        for item in stale:
            _REPLAY_SEEN.pop(item, None)
        if key in _REPLAY_SEEN:
            return False
        _REPLAY_SEEN[key] = expires_at
        while len(_REPLAY_SEEN) > MAX_REPLAY_ENTRIES:
            _REPLAY_SEEN.popitem(last=False)
    return True


# ── JWT 解析与验签 · Compact HS256 ─────────────────────────────────────


def _b64url_decode(segment: str) -> bytes:
    """严格 base64url 解码：拒绝空串 / 非 url 字符 / 显式 padding。"""
    if not isinstance(segment, str) or not _B64URL_SEGMENT.match(segment):
        raise ValueError("segment shape")
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _decode_json_object(segment: str, *, reason: str) -> dict[str, Any]:
    try:
        decoded = _b64url_decode(segment)
        parsed = json.loads(decoded.decode("utf-8"))
    except (ValueError, binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InvalidAssertion(reason) from exc
    if not isinstance(parsed, dict):
        raise InvalidAssertion(reason)
    return parsed


def _claim_text(payload: Mapping[str, Any], name: str) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not value.strip():
        raise InvalidAssertion("claim_missing" if value in (None, "") else "claim_shape", claim=name)
    text = value.strip()
    if len(text) > MAX_CLAIM_CHARS:
        raise InvalidAssertion("claim_too_long", claim=name)
    return text


def _claim_time(payload: Mapping[str, Any], name: str) -> int:
    value = payload.get(name)
    if value is None:
        raise InvalidAssertion("claim_missing", claim=name)
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidAssertion("claim_shape", claim=name)
    return int(value)


def _claim_optional_text(payload: Mapping[str, Any], name: str) -> str:
    if name not in payload or payload[name] is None:
        return ""
    value = payload[name]
    if not isinstance(value, str):
        raise InvalidAssertion("claim_shape", claim=name)
    text = value.strip()
    if len(text) > MAX_CLAIM_CHARS:
        raise InvalidAssertion("claim_too_long", claim=name)
    return text


def _verify_signature(signing_input: bytes, signature: bytes, secrets: tuple[str, ...]) -> bool:
    for secret in secrets:
        expected = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
        if hmac.compare_digest(expected, signature):
            return True
    return False


def verify_assertion(
    token: str,
    *,
    now_ms: int | None = None,
    secrets: Mapping[str, tuple[str, ...]] | None = None,
    issuers: Mapping[str, tuple[str, ...]] | None = None,
    replay_cache: bool = True,
) -> VerifiedAssertion:
    """验证一条 ``X-Shepherd-Issuer-Assertion`` HS256 JWT。

    Args:
        token: compact JWT（``header.payload.signature``）。
        now_ms: 当前时间（毫秒，缺省系统时间；测试可注入）。
        secrets: 密钥表（缺省每次重读 ``SHEPHERD_AGENT_ENROLLMENT_SECRETS``）。
        issuers: 登记表（缺省每次重读 ``SHEPHERD_IDENTITY_ISSUERS``）。
        replay_cache: 是否做进程内 jti 重放拒绝（缺省开；仅测试内部用）。

    Raises:
        EnrollmentNotConfigured / InvalidAssertion / AssertionUnauthorized /
        AssertionReplayed / identity_lookup.UnknownIssuer / TenantNotAllowed.
    """
    secrets_map = configured_secrets() if secrets is None else dict(secrets)
    if not secrets_map:
        raise EnrollmentNotConfigured("SHEPHERD_AGENT_ENROLLMENT_SECRETS 未配置")
    if not isinstance(token, str) or not token.strip():
        raise AssertionUnauthorized("assertion_missing")
    parts = token.strip().split(".")
    if len(parts) != 3 or any(not part for part in parts):
        raise InvalidAssertion("assertion_malformed")
    header_segment, payload_segment, signature_segment = parts

    header = _decode_json_object(header_segment, reason="assertion_malformed")
    if header.get("alg") != JWT_ALG:
        raise InvalidAssertion("assertion_alg_unsupported")
    payload = _decode_json_object(payload_segment, reason="assertion_malformed")

    raw_iss = payload.get("iss")
    raw_tenant = payload.get("tenant")
    raw_sub = payload.get("sub")
    if not isinstance(raw_iss, str) or not raw_iss.strip():
        raise InvalidAssertion("claim_missing" if raw_iss in (None, "") else "claim_shape", claim="iss")
    if not isinstance(raw_tenant, str) or not raw_tenant.strip():
        raise InvalidAssertion(
            "claim_missing" if raw_tenant in (None, "") else "claim_shape", claim="tenant"
        )
    if not isinstance(raw_sub, str) or not raw_sub.strip():
        raise InvalidAssertion("claim_missing" if raw_sub in (None, "") else "claim_shape", claim="sub")
    jti = _claim_text(payload, "jti")
    iat = _claim_time(payload, "iat")
    exp = _claim_time(payload, "exp")
    display_name = _claim_optional_text(payload, "display_name")
    handle = _claim_optional_text(payload, "handle")

    if exp <= iat:
        raise InvalidAssertion("ttl_invalid")
    ttl = exp - iat
    if ttl > MAX_TTL_SECONDS:
        raise InvalidAssertion("ttl_too_long", max_ttl_seconds=MAX_TTL_SECONDS)

    try:
        key = identity_lookup.normalize_key(raw_iss, raw_tenant, raw_sub)
    except identity_lookup.InvalidExternalKey as exc:
        raise InvalidAssertion(f"{exc.field}_{exc.reason}", claim=exc.field) from exc

    registry = identity_lookup.registered_issuers() if issuers is None else issuers
    allowed = registry.get(key.issuer)
    if allowed is None:
        raise identity_lookup.UnknownIssuer("issuer 未登记")
    if key.tenant not in allowed:
        raise identity_lookup.TenantNotAllowed("租户不在该 issuer 的登记表里")

    candidates = secrets_map.get(key.channel, ())
    if not candidates:
        raise EnrollmentNotConfigured(f"{key.channel} 没有配置 enrollment 密钥")

    try:
        signature = _b64url_decode(signature_segment)
    except (ValueError, binascii.Error) as exc:
        raise InvalidAssertion("assertion_malformed") from exc
    signing_input = f"{header_segment}.{payload_segment}".encode("ascii")
    if not _verify_signature(signing_input, signature, tuple(candidates)):
        raise AssertionUnauthorized("assertion_signature_invalid")

    now_seconds = (now_ms if now_ms is not None else int(time.time() * 1000)) / 1000.0
    if now_seconds > exp + CLOCK_SKEW_SECONDS:
        raise AssertionUnauthorized("assertion_expired")
    if iat - CLOCK_SKEW_SECONDS > now_seconds:
        raise AssertionUnauthorized("assertion_not_yet_valid")

    if replay_cache:
        replay_until = min(float(exp), now_seconds + MAX_TTL_SECONDS) + CLOCK_SKEW_SECONDS
        if not _consume_jti(key.issuer, key.tenant, jti, expires_at=replay_until, now=now_seconds):
            raise AssertionReplayed("jti 已在有效窗口内使用")

    return VerifiedAssertion(
        issuer=key.issuer,
        tenant=key.tenant,
        sub=key.sub,
        jti=jti,
        iat=iat,
        exp=exp,
        display_name=display_name,
        handle=handle,
    )


def encode_assertion(header: Mapping[str, Any], payload: Mapping[str, Any], secret: str) -> str:
    """构造 HS256 compact JWT（测试 / 集成方参考实现；仅标准库）。"""
    header_segment = _b64url_encode(
        json.dumps(dict(header), separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    payload_segment = _b64url_encode(
        json.dumps(dict(payload), separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    signing_input = f"{header_segment}.{payload_segment}".encode("ascii")
    signature = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header_segment}.{payload_segment}.{_b64url_encode(signature)}"


__all__ = [
    "ASSERTION_HEADER",
    "CLOCK_SKEW_SECONDS",
    "JWT_ALG",
    "MAX_CLAIM_CHARS",
    "MAX_REPLAY_ENTRIES",
    "MAX_TTL_SECONDS",
    "OPTIONAL_CLAIMS",
    "REQUIRED_CLAIMS",
    "SECRETS_ENV",
    "AssertionReplayed",
    "AssertionUnauthorized",
    "EnrollmentError",
    "EnrollmentNotConfigured",
    "InvalidAssertion",
    "VerifiedAssertion",
    "configured_secrets",
    "encode_assertion",
    "enrollment_configured",
    "reset_replay_cache",
    "verify_assertion",
]
