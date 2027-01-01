"""智能体身份开通服务 · Agent identity provisioning (0.9.1 · #593)

Design: docs/design/agent-ownership.md

``POST /v1/identities`` 的**服务层**落点：HTTP handler 只做认证 / 白名单校验 /
owner 断言 / 投影响应；编排在这里，SQL 归 :mod:`shepherd.identity_ownership` /
:mod:`shepherd.identity_store`（``src/shepherd/api/`` 一条 SQL 都不写）。

0.9.1 的 M2 只做 provision；长期 kernel key 的 mint / rotate 由 M3 加进本模块
（``mint_agent_key`` / ``rotate_agent_key``，跨 ``identity.db`` 与 ``flow.db``）。
"""

from __future__ import annotations

from .identity_ownership import Ownership, OwnershipStore
from .identity_store import Identity

__all__ = ["provision_agent_identity"]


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
