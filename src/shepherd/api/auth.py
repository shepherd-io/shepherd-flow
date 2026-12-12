"""对外 API · 认证（凭据 → 主体，**只认 Authorization**）。

依据：``docs/contracts/api-v1.yaml``（``bearerAuth``）、
``docs/design/api-and-state-integrity.md`` §4.3（四级判定逐级返回）、
``docs/design/account-identity.md`` §五（凭据只存哈希）。

六条硬规矩（每条都有对应测试）：

1. **身份只来自凭据行**：``uid`` 取自 ``agent_keys.uid``。token 文本里的任何
   前后缀、请求体里的 ``uid`` / ``user``、普通 Header 里的 ``X-User-Id`` 一律**不读**。
2. **``aud`` 精确匹配**：整体字符串相等（不认前缀、不认大小写折叠）。
3. **拒绝要能说出卡在哪一级**：缺凭据 / 形状不对 / 未知凭据 / 已吊销 / 已过期 /
   受众不符 / 账号停用，各自 code + ``details.reason`` 可区分。
4. **失败即停**：先凭据（1 级）后账号（2 级），不把两级失败混成一句。
5. **不制造旁路**：本模块既不读 query，也不读 body —— 它的入参只有 header 映射。
6. **凭据材料不进错误**：message / details 里不出现 token 与哈希的任何片段。
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from typing import Any, Mapping

from shepherd.api import errors
from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import credentials as credential_store
from shepherd.flow import subjects

#: 服务端受众（与铸凭据时的 ``aud`` 逐字相等才承认）。
AUDIENCE_ENV = "SHEPHERD_API_AUDIENCE"

#: 凭据明文长度上限：超长直接拒（避免把巨串送进哈希与索引）。
MAX_TOKEN_BYTES = 4096


@dataclass(frozen=True)
class Authenticated:
    """认证通过之后**唯一**该往下传的身份事实。"""

    uid: str
    key_label: str = ""
    device_label: str = ""
    aud: str = ""
    authz_epoch: int = 0
    owner_uid: str = ""
    kind: str = ""
    #: 签发时的归属版本（``agent_keys.authz_revision``，040）。命令服务重新核验
    #: （``_credential_of`` → ``verified_subject``）必须原样带回去 —— 拿 0 去比绑定
    #: 版本会让**所有**智能体凭据被判 ``authz_stale``。
    authz_revision: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "uid": self.uid,
            "key_label": self.key_label,
            "device_label": self.device_label,
            "aud": self.aud,
            "authz_epoch": self.authz_epoch,
            "owner_uid": self.owner_uid,
            "kind": self.kind,
            "authz_revision": int(self.authz_revision or 0),
        }


def expected_audience() -> str:
    """本服务承认的受众；可用 ``SHEPHERD_API_AUDIENCE`` 覆盖。"""
    value = os.environ.get(AUDIENCE_ENV, "").strip()
    return value or credential_store.AUDIENCE_KERNEL_API


def _header(headers: Mapping[str, str] | None, name: str) -> str:
    """大小写不敏感取单个 header（只取 ``Authorization``，别的什么都不看）。"""
    if not headers:
        return ""
    target = name.lower()
    for key, value in headers.items():
        if str(key).lower() == target:
            return str(value or "").strip()
    return ""


def bearer_token(headers: Mapping[str, str] | None) -> str:
    """``Authorization: Bearer <token>`` ⇒ token。

    Raises:
        ApiError: 缺头 ⇒ ``unauthorized/missing_credentials``；
            方案不是 Bearer 或 token 为空/超长 ⇒ ``unauthorized/malformed_authorization``。
    """
    raw = _header(headers, "authorization")
    if not raw:
        raise errors.unauthorized("missing_credentials")
    scheme, _, token = raw.partition(" ")
    if scheme.strip().lower() != "bearer":
        raise errors.unauthorized("malformed_authorization")
    token = token.strip()
    if not token or len(token.encode("utf-8")) > MAX_TOKEN_BYTES:
        raise errors.unauthorized("malformed_authorization")
    return token


def resolve_credential(
    conn: sqlite3.Connection | None,
    token: str,
    *,
    audience: str | None = None,
    now_ms: int | None = None,
) -> subjects.Credential:
    """凭据明文 ⇒ 已验签的 :class:`subjects.Credential`（1 级判定的输入）。

    读侧**只有一份投影**：``flow/credentials.read_credential()``（``CredentialRecord``）
    —— 本模块不再自己 ``SELECT *``，否则「老库缺列怎么兜底」会出现第二份口径。
    判定顺序不变（未知 / 吊销 / 过期 / 受众不符，reason 可区分）。

    Raises:
        ApiError: 未知凭据 / 已吊销 / 已过期 / 受众不符（401，reason 可区分）。
    """
    if conn is None:
        raise errors.internal_error("flow_db_unavailable")
    record = credential_store.read_credential(conn, token)
    if record is None or not record.uid:
        raise errors.unauthorized("unknown_key")
    if not record.active:
        raise errors.unauthorized("key_revoked")
    now = int(now_ms if now_ms is not None else guard.now_ms())
    if record.expires_at_ms is not None and record.expires_at_ms <= now:
        raise errors.token_expired("expired")
    want = str(audience if audience is not None else expected_audience()).strip()
    if record.aud != want:
        # 刻意**不回显**两个 audience 值：受众字符串本身是部署内部信息。
        raise errors.unauthorized("audience_mismatch")
    return subjects.Credential(
        uid=record.uid,
        key_label=record.label,
        device_label=record.label,
        authz_epoch=int(record.authz_epoch),
        verified=True,
        owner_uid=record.owner_uid,
        authz_revision=int(record.authz_revision or 0),
    )


def authenticate(
    conn: sqlite3.Connection | None,
    headers: Mapping[str, str] | None,
    *,
    audience: str | None = None,
    project_id: str = "",
    action: str = "",
    task_id: str = "",
    now_ms: int | None = None,
    check_ownership: bool = True,
) -> Authenticated:
    """Header ⇒ 主体。四级判定复用 :func:`shepherd.flow.subjects.verified_subject`。

    只传 ``project_id`` 时才做第 3 级；只传 ``task_id`` 时才做第 4 级。
    失败按**最靠前的那一级**返回（不合并、不复用错误码）。

    ``check_ownership=False`` 只关**归属级**（#28 P2a 的「申请归属」端点：未绑定的
    agent 必须先能发起申请）。凭据级 / 账号级照旧全判 —— 这个开关不是「放松鉴权」，
    它只是把「先有绑定才能申请绑定」这个死锁解开。
    """
    token = bearer_token(headers)
    credential = resolve_credential(conn, token, audience=audience, now_ms=now_ms)
    subject = subjects.verified_subject(
        credential,
        conn=conn,
        project_id=project_id,
        action=action,
        task_id=task_id,
        now_ms=now_ms,
        check_ownership=check_ownership,
    )
    if not subject.verified:
        raise errors.from_subject_code(
            subject.code or "unauthorized",
            level=subject.failed_level or subjects.LEVEL_AUTHENTICATED,
            project_id=subject.project_id,
        )
    return Authenticated(
        uid=subject.uid,
        key_label=credential.key_label,
        device_label=credential.device_label,
        aud=expected_audience() if audience is None else str(audience),
        authz_epoch=credential.authz_epoch,
        owner_uid=subject.owner_uid,
        kind=subject.kind,
        authz_revision=int(credential.authz_revision or 0),
    )


__all__ = [
    "AUDIENCE_ENV",
    "MAX_TOKEN_BYTES",
    "Authenticated",
    "authenticate",
    "bearer_token",
    "expected_audience",
    "resolve_credential",
]
