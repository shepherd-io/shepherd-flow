"""智能体身份开通服务 · Agent identity provisioning (0.9.1 · #593)

Design: docs/design/agent-ownership.md

``POST /v1/identities`` 与两个 owner key 端点（``POST /v1/agents/{agentUid}/keys``
/ ``.../keys/rotate``）的**服务层**落点：HTTP handler 只做认证 / 白名单校验 /
owner 断言 / 投影响应；编排在这里，SQL 归 :mod:`shepherd.identity_ownership` /
:mod:`shepherd.identity_store` / :mod:`shepherd.flow.credentials`
（``src/shepherd/api/`` 一条 SQL 都不写）。

跨库边界（设计 §4.3）：归属 / 授权在 ``identity.db``，``agent_keys`` 在 ``flow.db``
—— 两个库没有共同事务。owner 重置用「**先**抬凭据纪元（identity.db 提交）→
**再** flow.db 一个事务里撤销旧 key + 铸新 key」的 fail-safe 顺序：任何一步失败，
旧 key 都已经因纪元过期而不可用，owner 重试即可恢复。
"""

from __future__ import annotations

import sqlite3

from .flow import _sqlite_guard as guard
from .flow import credentials
from .identity_ownership import (
    CODE_NOT_OWNER,
    Ownership,
    OwnershipError,
    OwnershipStore,
)
from .identity_store import Identity

__all__ = [
    "FlowDbUnavailable",
    "mint_agent_key",
    "provision_agent_identity",
    "rotate_agent_key",
]


class FlowDbUnavailable(RuntimeError):
    """``flow.db`` 不存在 / 不可写 —— 接口层映射 500 ``flow_db_unavailable``。

    与 ``POST /v1/auth/agent-exchange`` 同一个码（不建库、不猜路径）：服务层不
    import ``shepherd.api``（那是上层），所以用类型把「库不可写」和「业务拒绝」
    分开 —— handler 只按类型翻成 HTTP 信封。
    """


def provision_agent_identity(
    owner_uid: str,
    *,
    display_name: str = "",
    framework: str = "",
) -> tuple[Identity, Ownership]:
    """开通一个新的 agent 身份并绑定到 ``owner_uid``（active owner）。

    一次 ``identity.db`` 事务内完成：``identities``（``kind='agent'``，内核铸 uid）
    → ``agent_ownership``（active、owner=``owner_uid``、``revision=1``、
    ``credential_revision=1``）→ 默认 self 七项授权（``granted_by=owner_uid``；
    不加 ``owner:delegate``）→ 一条 ``action='provision'`` 事件。任一步失败整笔回滚。

    Returns:
        ``(identity, ownership)``。

    Raises:
        OwnershipError: ``invalid_uid``（``owner_uid`` 形状不合格）。
        IdentityStoreError: 身份 / 归属写入失败（整笔已回滚）。
    """
    with OwnershipStore() as store:
        return store.provision_agent(
            owner_uid, display_name=display_name, framework=framework
        )


def _open_flow_db(flow_db_path: str | None) -> sqlite3.Connection:
    """打开**已存在**的 flow.db 写连接；打不开 ⇒ :class:`FlowDbUnavailable`。"""
    conn = credentials.connect_for_write(flow_db_path)
    if conn is None:
        raise FlowDbUnavailable(str(flow_db_path or ""))
    return conn


def mint_agent_key(
    agent_uid: str,
    *,
    owner_uid: str,
    label: str = "",
    flow_db_path: str | None = None,
    aud: str | None = None,
) -> str:
    """owner 为自有 agent 追加铸造一把长期 kernel key，返回**明文**（只此一次）。

    追加语义：不撤销该 agent 已有的 key（要「全部作废再换一把」用
    :func:`rotate_agent_key`）。``ttl_seconds`` 恒为 ``None``（不过期）、``aud``
    由服务端给（默认内核 API 受众；HTTP 层传本服务配置的受众），请求体不参与。

    写入在 flow.db 一笔 ``BEGIN IMMEDIATE`` 里（``credentials.mint_key`` 自己会
    从 ``identity.db`` 重新派生 owner 与**凭据纪元**）：

    - 检查之后绑定被撤销 ⇒ ``OwnershipRequired``（``agent_not_bound`` → 接口层 404）；
    - 检查之后 owner 换成了别人 ⇒ ``mint_key`` 的 `ValueError` ⇒ 这里翻成
      :class:`OwnershipError`（``not_owner`` → 接口层 403）—— **不签出属于别人的 key**。

    Raises:
        FlowDbUnavailable: flow.db 不存在 / 不可写（接口层 500 ``flow_db_unavailable``）。
        OwnershipRequired: 没有 active 归属绑定（或 owner 已被换走）。
        OwnershipError: ``not_owner``（``owner_uid`` 与当前绑定不一致）。
        ValueError: 参数非法（uid / aud 为空等；正常路径不会出现）。
    """
    conn = _open_flow_db(flow_db_path)
    audience = str(aud or "").strip() or credentials.AUDIENCE_KERNEL_API
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            token = credentials.mint_key(
                conn,
                agent_uid,
                aud=audience,
                label=label,
                owner_uid=owner_uid,
                ttl_seconds=None,
            )
        except ValueError as exc:
            # ``mint_key`` 只在「传进来的 owner 与绑定派生的不一致」时对 agent 抛
            # ValueError（uid / aud / ttl 都在本函数的固定入参上，不可能触发）。
            raise OwnershipError(CODE_NOT_OWNER, str(exc)) from exc
        conn.commit()
        return token
    except Exception:
        conn.rollback()
        raise
    finally:
        guard.close_quietly(conn)


def rotate_agent_key(
    agent_uid: str,
    *,
    owner_uid: str,
    label: str = "",
    flow_db_path: str | None = None,
    aud: str | None = None,
) -> str:
    """owner 重置 / 重新生成（**lost-key reset**）：旧 key 全部作废 + 铸一把新的。

    **不需要旧 key**。顺序（设计 §4.3，跨库无分布式事务，刻意 fail-safe）：

    1. ``identity.db`` 单事务：``OwnershipStore.rotate_credential_revision`` ——
       校验 active 绑定 + owner 仍是 ``owner_uid``，``credential_revision += 1``
       并提交（不动 ``revision`` / grants、不写归属事件）。提交后旧凭据立即过期。
    2. ``flow.db`` 一笔 ``BEGIN IMMEDIATE``：``credentials.revoke_agent_keys``
       撤销该 uid 名下**全部** active key（不区分 aud / label，含 enrollment
       bootstrap 与换票短票；不 commit）→ ``credentials.mint_key``（读到的是新纪元）
       → commit。

    任一步失败：步骤 1 已提交时旧 key 已经 stale；步骤 2 回滚恢复旧 key 行（仍因
    纪元已抬而不可用）⇒ owner 再调一次本函数即可恢复，**任何失败都不会让旧 key
    继续可用**。没有 active key 时也成功（撤销 0 行，仍铸一把新的）。

    Returns:
        新 key 明文（只在这里出现一次；不落库、不写日志）。

    Raises:
        FlowDbUnavailable: flow.db 不存在 / 不可写（接口层 500 ``flow_db_unavailable``）。
        OwnershipError: ``agent_not_bound``（无 active 绑定）/ ``not_owner`` /
            ``revision_conflict``（并发改绑：步骤 1 整笔回滚，未抬纪元）。
        ValueError: 参数非法（正常路径不会出现）。
    """
    with OwnershipStore() as store:
        store.rotate_credential_revision(agent_uid, owner_uid)

    conn = _open_flow_db(flow_db_path)
    audience = str(aud or "").strip() or credentials.AUDIENCE_KERNEL_API
    try:
        conn.execute("BEGIN IMMEDIATE")
        credentials.revoke_agent_keys(conn, agent_uid)
        try:
            token = credentials.mint_key(
                conn,
                agent_uid,
                aud=audience,
                label=label,
                owner_uid=owner_uid,
                ttl_seconds=None,
            )
        except ValueError as exc:
            raise OwnershipError(CODE_NOT_OWNER, str(exc)) from exc
        conn.commit()
        return token
    except Exception:
        conn.rollback()
        raise
    finally:
        guard.close_quietly(conn)
