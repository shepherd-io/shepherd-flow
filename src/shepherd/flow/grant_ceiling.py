"""授权天花板 · 谁有资格把作用域写进账本（#51 P5b）。

依据（唯一权威）：

- ``docs/design/agent-ownership.md`` §四（授权模型）/ §六（端点）/ §八（运行时判定）
- ``src/shepherd/flow/authz.py``（``ROLE_ORDER`` / ``ROLE_ORDER`` 比大小的口径）
- ``src/shepherd/flow/grant_policy.py``（``SCOPE_MIN_ROLE``：作用域 → 最低项目角色）
- ``src/shepherd/identity_ownership.py``（``DEFAULT_SELF_GRANTS``：无条件基线）

为什么单独一个模块（而不是塞进 ``grant_policy``）：

``grant_policy`` 是两张**静态**映射（无 I/O，导入即用，穷尽性由测试直接比键集合）；
本模块要读 ``project_members``（flow.db）。混在一起会让「纯函数策略」变成「带数据库
依赖的策略」—— 那样穷尽性测试也得先造库才能跑。分层保持：映射在 policy，数据在 ceiling。

三条口径：

1. **天花板是设置期粗筛**：真正的硬边界是运行时按 action 逐条判（P5a 的第四级 gate +
   owner 角色）。这里只回答「这个人有没有资格把这项授权写进账本」，不回答「智能体现在
   能不能做这件事」。
2. **共享项目 = 双方都有有效成员行的项目**（``revoked_at_ms IS NULL``）。一个项目都不
   共享时，只允许 ``DEFAULT_SELF_GRANTS``：基线不靠项目存在性（否则「先确认绑定、再拉
   进项目」这条正常顺序会在确认那一刻就撞 403）。
3. **角色取「在任一共享项目里够格」**，不是「每个共享项目都够格」。授权是全局的；运行时
   会再按目标项目折算 —— owner 在一个项目里是 owner，不代表它在另一个项目里也是。
   「一个项目的角色不能授权另一个项目」这条由运行时保证，不在这里重复实现。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable

from shepherd import identity_ownership as ownership
from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import authz
from shepherd.flow.grant_policy import SCOPE_MIN_ROLE

# ── 稳定错误码（真源在本模块；``api/errors`` 登记同名常量并做状态映射）──────────

#: 请求里的某个作用域**超出 owner 自己的项目角色**：owner 在没有任何共享项目里够格授予
#: 它。与 ``grant_missing``（运行时：智能体没这项授权）不同档 —— 这个错在**写入那一刻**
#: 就出现，下一步是「让 owner 自己提角色，或者别要这项」。
CODE_GRANT_EXCEEDS_OWNER = "grant_exceeds_owner"


class GrantExceedsOwner(ownership.OwnershipError):
    """越权授予 · 某个作用域超出 owner 自己的项目角色。

    单独一个类（而不是只给 ``OwnershipError.code``）是因为接口层要把**是哪个作用域**
    越权写进 ``details.scope`` —— 客户端据此改请求；只给 code 的话它得挨个试。
    """

    def __init__(self, scope: str, *, owner_uid: str = "", agent_uid: str = "") -> None:
        detail = (
            f"作用域 {scope!r} 超出 owner 自己的项目角色（agent={agent_uid or '?'}，"
            f"owner={owner_uid or '?'}）：owner 需要在与智能体共享的任一项目里达到"
            f" {SCOPE_MIN_ROLE.get(str(scope or '').strip(), '?')}（或该作用域属于默认基线）"
        )
        super().__init__(CODE_GRANT_EXCEEDS_OWNER, detail)
        self.scope = str(scope or "").strip()


# ── 共享项目 ────────────────────────────────────────────────────────────


def shared_projects(
    owner_uid: str,
    agent_uid: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> dict[str, str]:
    """``{project_id: owner_role}`` —— 双方都有**有效**成员行的项目。

    只读；``project_members`` 表不存在 / 连接拿不到 ⇒ 空字典（降级，不抛异常）。
    空字典的语义是「没有共享项目」，调用方据此退回 ``DEFAULT_SELF_GRANTS`` 基线。
    """
    owner = str(owner_uid or "").strip()
    agent = str(agent_uid or "").strip()
    if not owner or not agent:
        return {}
    target, owned = _conn_or_none(conn)
    try:
        if not guard.has_table(target, "project_members"):
            return {}
        try:
            rows = target.execute(  # type: ignore[union-attr]
                "SELECT pm_owner.project_id AS project_id, pm_owner.role AS role"
                " FROM project_members AS pm_owner"
                " JOIN project_members AS pm_agent"
                "   ON pm_agent.project_id = pm_owner.project_id"
                "  AND pm_agent.uid = ?"
                "  AND pm_agent.revoked_at_ms IS NULL"
                " WHERE pm_owner.uid = ? AND pm_owner.revoked_at_ms IS NULL"
                " ORDER BY pm_owner.project_id",
                (agent, owner),
            ).fetchall()
        except Exception:  # noqa: BLE001 - 读表失败按「没有共享项目」降级（fail closed）
            return {}
        return {
            str(row[0]): str(row[1] or "").strip().lower()
            for row in rows
            if str(row[0] or "").strip()
        }
    finally:
        if owned:
            guard.close_quietly(target)


def owner_role_rank(
    owner_uid: str,
    agent_uid: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> int:
    """owner 在共享项目里的**最高**角色档位；没有共享项目 ⇒ ``0``。

    ``authz.ROLE_ORDER`` 的取值从 reporter=1 起，所以 ``0`` 天然表示「一个项目都不够」。
    """
    best = 0
    for role in shared_projects(owner_uid, agent_uid, conn=conn).values():
        best = max(best, authz.ROLE_ORDER.get(role, 0))
    return best


def owner_can_grant_in_project(
    owner_uid: str,
    project_id: str,
    scope: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> bool:
    """owner 在该项目里够不够格授予这个作用域（**单项目**口径）。

    这是 :func:`shared_projects` 的逐项目切片：给「一个项目的角色不能授权另一个项目」
    这条边界一个可断言的形状（运行时仍由 grant gate 保证）。默认基线与未知作用域同
    :func:`first_scope_above_owner` 一致：基线恒可，未知作用域恒不可。
    """
    value = str(scope or "").strip()
    if not value:
        return False
    if value in ownership.DEFAULT_SELF_GRANTS:
        return True
    need = SCOPE_MIN_ROLE.get(value)
    if need is None:
        return False
    role = authz.role_of(str(owner_uid or "").strip(), str(project_id or "").strip(), conn=conn)
    if role is None:
        return False
    return authz.ROLE_ORDER.get(role, 0) >= authz.ROLE_ORDER.get(need, 99)


# ── 判定 ────────────────────────────────────────────────────────────────


def first_scope_above_owner(
    owner_uid: str,
    agent_uid: str,
    scopes: Iterable[str],
    *,
    conn: sqlite3.Connection | None = None,
) -> str:
    """返回**第一个**超出 owner 天花的 ``scope``；全部够格 ⇒ 空串。

    规则（逐条对应设计 §八）：

    - ``DEFAULT_SELF_GRANTS`` 是**无条件基线**：确认绑定本来就照抄这七项，所以把集合
      重置回基线永远不会因为「owner 还没被拉进项目」而被拦（先确认、再进项目是正常顺序）。
    - 其余作用域按 ``SCOPE_MIN_ROLE`` 取最低角色；owner 必须在**至少一个共享项目**里
      达到它。
    - 没有共享项目 ⇒ 除基线外一律越权（``grant_exceeds_owner``）。
    - 未知作用域（``SCOPE_MIN_ROLE`` 里没有）⇒ 越权（fail closed；正常路径上
      ``normalize_grants`` 已经先把它当 400 拒掉，这里是第二道）。
    """
    wanted = [str(scope or "").strip() for scope in scopes]
    wanted = [scope for scope in wanted if scope]
    if not wanted:
        return ""
    rank = owner_role_rank(owner_uid, agent_uid, conn=conn)
    shared = rank > 0
    for scope in wanted:
        if scope in ownership.DEFAULT_SELF_GRANTS:
            continue
        need = SCOPE_MIN_ROLE.get(scope)
        if need is None:
            return scope
        if not shared:
            return scope
        if rank < authz.ROLE_ORDER.get(need, 99):
            return scope
    return ""


def may_grant(
    owner_uid: str,
    agent_uid: str,
    scope: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> bool:
    """单条判据（给 CLI 预检 / 测试用）：这个作用域授得出去吗。"""
    return not first_scope_above_owner(owner_uid, agent_uid, [scope], conn=conn)


def enforce_owner_ceiling(
    owner_uid: str,
    agent_uid: str,
    scopes: Iterable[str],
    *,
    conn: sqlite3.Connection | None = None,
) -> None:
    """越权就抛 :class:`GrantExceedsOwner`（带上越权的那个作用域）。

    Raises:
        GrantExceedsOwner: 某个作用域超出 owner 自己的项目角色。
    """
    offending = first_scope_above_owner(owner_uid, agent_uid, scopes, conn=conn)
    if offending:
        raise GrantExceedsOwner(offending, owner_uid=owner_uid, agent_uid=agent_uid)


def _conn_or_none(
    conn: sqlite3.Connection | None,
) -> tuple[sqlite3.Connection | None, bool]:
    """``(连接, 是否本函数开出来的)`` —— 与 ``authz`` 同一套降级口径。"""
    if conn is not None:
        return conn, False
    return guard.connect_existing(), True


__all__ = [
    "CODE_GRANT_EXCEEDS_OWNER",
    "GrantExceedsOwner",
    "enforce_owner_ceiling",
    "first_scope_above_owner",
    "may_grant",
    "owner_can_grant_in_project",
    "owner_role_rank",
    "shared_projects",
]
