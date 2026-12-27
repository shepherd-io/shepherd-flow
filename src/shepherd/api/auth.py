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

``X-Shepherd-Acting-As``（#51 P5a）是**唯一**一个「声明身份维度」的 header：

- 取值只认 ``self`` / ``owner``（去空白、大小写不敏感；缺省 ``self``）；
- **只对智能体凭据有效** —— 人类 / app 本来就只有自己的身份，给它们一个可声明的
  owner 维度等于把「这个人是谁」变成请求参数；
- 它**不是**请求体字段：身份维度不许从 JSON 里来（同一条「身份只来自凭据」纪律）。

#393（0.5.3）起还认 ``agent:<uid>``：**只对 human 凭据有效** —— 人类所有者可以
以自己 active 绑定的智能体身份行动（见 :func:`derive_agent_credential`）。
那时 effective 身份是那个智能体（``uid``），真实操作者记在 ``actor_uid``。
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from typing import Any, Mapping

from shepherd.api import errors
from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import credentials as credential_store
from shepherd.flow import grant_policy
from shepherd.flow import subjects

#: 服务端受众（与铸凭据时的 ``aud`` 逐字相等才承认）。
AUDIENCE_ENV = "SHEPHERD_API_AUDIENCE"

#: 声明本次身份维度的 header（``self`` / ``owner``）。缺省不发送 ⇒ ``self``。
ACTING_AS_HEADER = "X-Shepherd-Acting-As"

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
    #: 本次调用的身份维度（``self`` / ``owner``，#51 P5a）。同样必须原样传给命令服务：
    #: 丢了它，owner 模式会被静默降级成 self 模式（判定方向反了）。
    acting_as: str = grant_policy.ACTING_AS_SELF
    #: 真实操作者（凭据持有人，#393）。人类所有者带 ``agent:<uid>`` 时 ``uid`` 是
    #: effective 智能体、``actor_uid`` 是那个人；空串 = 与 ``uid`` 同一人。
    actor_uid: str = ""

    @property
    def audit_actor_uid(self) -> str:
        """审计账本该记的操作者（空串 ⇒ 回落 effective uid）。"""
        return str(self.actor_uid or "").strip() or self.uid

    def to_dict(self) -> dict[str, Any]:
        return {
            "uid": self.uid,
            "actor_uid": self.audit_actor_uid,
            "key_label": self.key_label,
            "device_label": self.device_label,
            "aud": self.aud,
            "authz_epoch": self.authz_epoch,
            "owner_uid": self.owner_uid,
            "kind": self.kind,
            "authz_revision": int(self.authz_revision or 0),
            "acting_as": self.acting_as,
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


def acting_as_header(headers: Mapping[str, str] | None) -> str:
    """解析 ``X-Shepherd-Acting-As``（缺省 ``self``）。

    只做**形状**校验：取值必须是 ``self`` / ``owner`` / ``agent:<uid>``（去空白；
    前缀与 ``self``/``owner`` 大小写不敏感，``agent:`` 后的 uid **不折叠大小写**）。
    「这条凭据能不能用这个维度」不在这里判 —— 那要看主体种类（``kind``）与目标归属，
    归 :func:`authenticate` 与 ``flow/subjects`` 负责。

    Returns:
        归一化后的取值：``self`` / ``owner`` / ``agent:<uid>``（``agent:`` 前缀统一小写，
        uid 原样）。

    Raises:
        ApiError: 取值不认识 / ``agent:`` 空目标 / 多余分隔符 ⇒ 400 ``invalid_acting_as``
            （不放行成 self：把写错的值当默认值，等于让客户端以为它声明的维度生效了）。
    """
    raw = _header(headers, ACTING_AS_HEADER)
    if not raw:
        return grant_policy.ACTING_AS_SELF
    dimension, agent_uid = grant_policy.parse_acting_as(raw)
    if dimension == grant_policy.ACTING_AS_AGENT:
        return grant_policy.acting_as_agent_header_value(agent_uid)
    if dimension not in grant_policy.ACTING_AS_VALUES:
        raise errors.acting_as_invalid()
    return dimension


def resolve_credential(
    conn: sqlite3.Connection | None,
    token: str,
    *,
    audience: str | None = None,
    audiences: tuple[str, ...] | None = None,
    now_ms: int | None = None,
    acting_as: str = grant_policy.ACTING_AS_SELF,
) -> subjects.Credential:
    """凭据明文 ⇒ 已验签的 :class:`subjects.Credential`（1 级判定的输入）。

    读侧**只有一份投影**：``flow/credentials.read_credential()``（``CredentialRecord``）
    —— 本模块不再自己 ``SELECT *``，否则「老库缺列怎么兜底」会出现第二份口径。
    判定顺序不变（未知 / 吊销 / 过期 / 受众不符，reason 可区分）。

    ``acting_as`` 只是**随凭据一起**递进判定链的本次身份维度，不改变凭据本身的效力。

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
    if audiences is not None:
        # #93b · bootstrap 例外路由：接受一组受众（全局默认仍只有服务端受众）。
        # 仍是逐字相等比较（不认前缀、不折大小写）；不在集合里 ⇒ 同一码。
        allowed = {str(item or "").strip() for item in audiences}
        allowed.discard("")
        if record.aud not in allowed:
            raise errors.unauthorized("audience_mismatch")
    else:
        want = str(audience if audience is not None else expected_audience()).strip()
        if record.aud != want:
            # 刻意**不回显**两个 audience 值：受众字符串本身是部署内部信息。
            raise errors.unauthorized("audience_mismatch")
    return subjects.build_credential(
        uid=record.uid,
        key_label=record.label,
        device_label=record.label,
        authz_epoch=int(record.authz_epoch),
        verified=True,
        owner_uid=record.owner_uid,
        authz_revision=int(record.authz_revision or 0),
        acting_as=acting_as,
        cred_aud=record.aud,
    )


def authenticate(
    conn: sqlite3.Connection | None,
    headers: Mapping[str, str] | None,
    *,
    audience: str | None = None,
    audiences: tuple[str, ...] | None = None,
    project_id: str = "",
    action: str = "",
    task_id: str = "",
    now_ms: int | None = None,
    check_ownership: bool = True,
) -> Authenticated:
    """Header ⇒ 主体。逐级判定复用 :func:`shepherd.flow.subjects.verified_subject`。

    只传 ``project_id`` 时才做项目级；只传 ``task_id`` 时才做任务级。
    失败按**最靠前的那一级**返回（不合并、不复用错误码）。

    ``check_ownership=False`` 只关**归属级**（#28 P2a 的「申请归属」端点：未绑定的
    agent 必须先能发起申请）。凭据级 / 账号级照旧全判 —— 这个开关不是「放松鉴权」，
    它只是把「先有绑定才能申请绑定」这个死锁解开。

    ``X-Shepherd-Acting-As`` 在这里解析（:func:`acting_as_header`），并**先**按主体
    种类拦一道：非智能体带 ``owner`` ⇒ 400 ``acting_as_not_supported``。这一道刻意
    放在进判定链之前 —— 它是「这个请求对这类主体没有意义」，不是「权限不够」。

    0.5.3 · #393：``agent:<uid>`` 走另一条（反向）路径 —— 只要人类凭据；先验过真实
    调用者的凭据与账号，再核验「目标是不是调用者 active 绑定的智能体」
    （:func:`shepherd.flow.subjects.derive_agent_credential`，不成立一律 403
    ``not_owner``），然后把 effective 凭据交给**同一套**六级 gate 判。
    """
    acting_as = acting_as_header(headers)
    token = bearer_token(headers)
    dimension, agent_target = grant_policy.parse_acting_as(acting_as)
    credential = resolve_credential(
        conn,
        token,
        audience=audience,
        audiences=audiences,
        now_ms=now_ms,
        # ``agent:<uid>`` 不是第三个授权维度：effective 身份的维度固定 ``self``
        # （不做嵌套）。把 ``agent:<uid>`` 原样塞进凭据只会让它落到「未知维度 ⇒ self」。
        acting_as=(
            grant_policy.ACTING_AS_SELF
            if dimension == grant_policy.ACTING_AS_AGENT
            else acting_as
        ),
    )
    #: 0.7.3 · #425：``last_seen_at`` 只盖**凭据持有人** —— 必须在 ``agent:<uid>``
    #: 派生把 ``credential`` 换成 effective 身份**之前**捕获（代理调用记的是那次
    #: 露面的人；智能体没有出示自己的凭据）。
    holder_uid = str(credential.uid or "").strip()
    if dimension != grant_policy.ACTING_AS_SELF:
        account = subjects.resolve_account(credential.uid, conn=conn)
        kind = str(account.kind if account is not None else "").strip().lower()
        if dimension == grant_policy.ACTING_AS_AGENT:
            # 反向：``agent:<uid>`` 只对**人类**凭据有效 —— 智能体不能声明另一个
            # 智能体的身份（不做 agent → agent）。
            if kind != "human":
                raise errors.acting_as_not_supported(kind=kind or "unknown")
            # 真实调用者的凭据 / 账号照旧要过（凭据有效 ≠ 账号还活着）。
            actor_subject = subjects.verified_subject(
                credential, conn=conn, now_ms=now_ms, check_ownership=check_ownership
            )
            if not actor_subject.verified:
                raise errors.from_subject_code(
                    actor_subject.code or "unauthorized",
                    level=actor_subject.failed_level or subjects.LEVEL_AUTHENTICATED,
                    project_id=actor_subject.project_id,
                )
            derived = subjects.derive_agent_credential(
                conn, actor_uid=credential.uid, agent_uid=agent_target
            )
            if derived is None:
                # 未知 / 非智能体 / 不是调用者的 active 绑定 / 绑定已撤销 ⇒ 同一个码
                # （不区分，避免把「某个 uid 是不是 agent、归谁」变成可探测查询）。
                raise errors.acting_as_not_owner()
            credential = derived
        elif kind != "agent":
            raise errors.acting_as_not_supported(kind=kind or "unknown")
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
    if holder_uid:
        # 0.7.3 · #425：所有 bearer 路由（读 + 写）共用这一次盖章 —— 只盖已证明的
        # 凭据持有人；失败吞在 ``touch_last_seen`` 里（不许让认证变慢变会失败）。
        from shepherd import identity_store as identity_ledger

        identity_ledger.touch_last_seen(holder_uid)
    return Authenticated(
        uid=subject.uid,
        key_label=credential.key_label,
        device_label=credential.device_label,
        aud=(
            credential.aud
            or (expected_audience() if audience is None else str(audience))
        ),
        authz_epoch=credential.authz_epoch,
        owner_uid=subject.owner_uid,
        kind=subject.kind,
        authz_revision=int(credential.authz_revision or 0),
        acting_as=subject.acting_as,
        # #393：真实操作者（凭据持有人）；非代理调用时它等于 effective uid。
        actor_uid=credential.normalized_actor_uid,
    )


__all__ = [
    "ACTING_AS_HEADER",
    "AUDIENCE_ENV",
    "MAX_TOKEN_BYTES",
    "Authenticated",
    "acting_as_header",
    "authenticate",
    "bearer_token",
    "expected_audience",
    "resolve_credential",
]
