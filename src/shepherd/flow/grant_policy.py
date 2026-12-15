"""授权策略 · action → 作用域映射 + 作用域最低角色（#51 P5a）。

依据（唯一权威）：

- ``docs/design/agent-ownership.md`` §四（授权模型）/ §八（运行时判定）
- ``src/shepherd/flow/authz.py``（``ACTION_MIN_ROLE``：动作 → 项目角色）
- ``src/shepherd/identity_ownership.py``（``SELF_SCOPES`` / ``OWNER_SCOPES``：作用域清单）

为什么单独一个模块：授权（scope）与项目角色（role）是两套坐标，运行时 gate 要同时问
两个问题 ——「这个智能体有没有这项授权」和「它代表的那个人在目标项目里够不够格」。
把这两张**静态**映射收在一处，才能让「新加一个 action 却忘了给授权」在测试里立刻红，
而不是在生产里静默放行（:data:`ACTION_GRANT_SCOPE` 必须对 ``ACTION_MIN_ROLE`` 穷尽）。

三条口径：

1. **授权是天花板，不替代项目 ACL**：这里只回答「有没有这项授权」「这个作用域要什么
   角色」，项目成员与角色仍由 :func:`shepherd.flow.authz.may` 判定。
2. **``None`` = 永不授予智能体**：显式写出来，不靠「漏写」表达 —— 漏写与「刻意不给」
   在代码里长得一样，事故时无从分辨。
3. **作用域自带身份维度**：``:owner`` 后缀只能以 ``owner`` 身份使用（见
   :data:`ACTION_OWNER_GRANT_SCOPE`），把 self 作用域当 owner 用会被
   ``identity_ownership.normalize_grants`` 拒掉。
"""

from __future__ import annotations

from shepherd import identity_ownership as ownership

# ── 稳定错误码（真源在本模块；``flow/subjects`` 与 ``api/errors`` 都引它）──────

#: 绑定有效、但**这项授权没给**（或者这个动作压根不授予智能体）。
CODE_GRANT_MISSING = "grant_missing"
#: 智能体有授权，但它的 owner 在目标项目里的角色不够做这个动作
#: （= 授权天花板被人挡住了：owner 自己都做不了的事，不该由它的分身代做）。
CODE_OWNER_FORBIDDEN_ROLE = "owner_forbidden_role"

# ── 身份维度 ────────────────────────────────────────────────────────────

ACTING_AS_SELF = "self"
ACTING_AS_OWNER = "owner"
#: 合法取值（真源是 ``identity_ownership.ACTING_AS``，这里只起别名，不另写一份）。
ACTING_AS_VALUES: tuple[str, ...] = tuple(ownership.ACTING_AS)

#: ``:owner`` 后缀：作用域的身份维度由名字本身决定（设计 §四）。
OWNER_SUFFIX = ":owner"

#: self 作用域 → 它的 owner 变体（第一版 6 项，与 ``ownership.OWNER_SCOPES`` 一一对应）。
#:
#: 为什么是一张显式的表而不是「拼个后缀」：``task:read_own`` 的 owner 变体是
#: ``task:read:owner``（不是 ``task:read_own:owner``）—— 身份换了，「读自己的」就变成
#: 「读 owner 的」，名字本身也换。靠字符串规则推，只会推出一个不存在的作用域。
OWNER_VARIANT_OF: dict[str, str] = {
    "issue:read": "issue:read:owner",
    "issue:write": "issue:write:owner",
    "task:read_own": "task:read:owner",
    "task:work": "task:work:owner",
    "file:read": "file:read:owner",
    "file:write": "file:write:owner",
}

#: owner 变体 → 它对应的 self 作用域（上面那张表的逆表，给「同档」检查用）。
SELF_OF_OWNER_VARIANT: dict[str, str] = {
    owner: self_scope for self_scope, owner in OWNER_VARIANT_OF.items()
}


# ── 动作 → 作用域 ────────────────────────────────────────────────────────
#
# 🔴 穷尽性：本表必须覆盖 ``authz.ACTION_MIN_ROLE`` 的**每一个** action（测试
# ``tests/test_grant_policy.py`` 直接比对两个键集合）。新增动作时两张表要一起改：
# 只加 ``ACTION_MIN_ROLE`` 会让「有项目角色但没有授权」变成一条静默放行路径。
#
# 取值只有两种：
#   * 作用域名（必须出现在 ``ownership.SELF_SCOPES`` 里）
#   * ``None`` —— 该动作**永不授予**智能体（人类专属的销毁项目 / 删 Issue /
#     管成员）。``None`` 是显式裁定，不是漏写。
#     越闸（override_gate）/ 验收结论 / 联调 Gate / 绑定 Flow 走 ``task:manage``：
#     #110 起越闸与验收同档（maintainer），它们是管理任务流的具体动作，
#     不是人类身份本身。
ACTION_GRANT_SCOPE: dict[str, str | None] = {
    # ── reporter 档：读 / 建 / 评论 ──
    "project:read": "project:read",
    "story:read": "issue:read",  # deprecated：新名 issue:read
    "story:create": "issue:write",  # deprecated：新名 issue:create
    "bug:create": "issue:write",
    "story:comment": "issue:write",  # deprecated：新名 issue:comment
    "issue:read": "issue:read",
    "issue:create": "issue:write",
    "issue:comment": "issue:write",
    # 版本是项目元数据：没有独立的 version:read 作用域，读版本归 project:read
    # （version:manage 管的是创建/启动/归档，不是读）。
    "version:read": "project:read",
    # ── developer 档：领活 / 交付 ──
    "task:read_own": "task:read_own",
    # 领任务与交交付都是「干活」本身
    "task:claim": "task:work",
    "delivery:submit": "task:work",
    # 改的是 Issue 的计划归属（内容字段），与写 Issue 同域
    "issue:set_target_version": "issue:write",
    # 编辑 Issue 的 title / content / type（#43 + #47）—— 改的是 Issue 自己写下的
    # 内容，与写入同域；创建者本人这条并集由命令层判（见 update_issue），
    # 不在这里开新作用域：多一个作用域就多一条要显式授给存量智能体的债。
    "issue:update": "issue:write",
    # ── maintainer 档：调度 / 改状态 / 版本管理 ──
    # 读全项目任务（不是自己的那些）需要 task:manage —— 与派发同域：
    # 「能看整张板」本身就是管理面权限，不是 read_own。
    "task:read": "task:manage",
    "task:dispatch": "task:manage",
    "issue:assign": "task:manage",
    "task:reassign": "task:manage",
    "task:update_status": "task:manage",
    "delivery:reject": "task:manage",
    "version:manage": "version:manage",
    # 验收结论 / 联调 Gate / 绑定 Flow / 越闸都属于「管理任务流」的能力；
    # 它们不是人类专属的裁定权，而是 task:manage 这个显式授权的具体动作。
    # 把这几项直接写死 None 会静默收掉既有智能体的能力（P5a 只做「让授权生效」，
    # 不在这一步重新定义谁能验收/越闸；#110 起越闸与验收同档 maintainer）。
    "acceptance:accept": "task:manage",
    "acceptance:verdict": "task:manage",
    "issue:gate_decide": "task:manage",
    "issue:bind_flow": "task:manage",
    "story:override_gate": "task:manage",  # deprecated：新名 issue:override_gate
    "issue:override_gate": "task:manage",
    # ── maintainer 档：归档 / 项目设置 ──
    "story:archive": "issue:archive",  # deprecated：新名 issue:archive
    "issue:archive": "issue:archive",
    "project:update": "project:write",
    # ── owner 档 / 永不授予（销毁项目 / 删 Issue / 管成员）──
    "issue:delete": None,
    # 永不授予清单（``identity_ownership.NEVER_GRANTABLE_SCOPES``）里就有这两项：
    # 销毁项目 / 管成员在数据层就写不进去，这里如实标 None。
    "project:delete": None,
    "project:member_manage": None,
}

#: 代表 owner 行动时该查的作用域。有 ``:owner`` 变体的换成变体；没有的退回 self 作用域
#: （``project:read`` / ``task:manage`` / ``version:manage`` / ``project:write`` /
#: ``issue:archive`` 第一版没有 owner 变体）。逐条显式写出 —— 改一项就看得见一项，
#: 「哪一项有 owner 变体」不藏在推导式里。
ACTION_OWNER_GRANT_SCOPE: dict[str, str | None] = {
    # 有 owner 变体的六项（``ownership.OWNER_SCOPES``）
    "story:read": "issue:read:owner",
    "story:create": "issue:write:owner",
    "bug:create": "issue:write:owner",
    "story:comment": "issue:write:owner",
    "issue:read": "issue:read:owner",
    "issue:create": "issue:write:owner",
    "issue:comment": "issue:write:owner",
    "task:read_own": "task:read:owner",
    "task:claim": "task:work:owner",
    "delivery:submit": "task:work:owner",
    "issue:set_target_version": "issue:write:owner",
    # 编辑 Issue 内容：owner 变体与 self 同域（有 ``issue:write:owner`` 就够）
    "issue:update": "issue:write:owner",
    # 无 owner 变体 ⇒ 退回 self 作用域
    "project:read": "project:read",
    "version:read": "project:read",
    "task:read": "task:manage",
    "task:dispatch": "task:manage",
    "issue:assign": "task:manage",
    "task:reassign": "task:manage",
    "task:update_status": "task:manage",
    "delivery:reject": "task:manage",
    "version:manage": "version:manage",
    "acceptance:accept": "task:manage",
    "acceptance:verdict": "task:manage",
    "issue:gate_decide": "task:manage",
    "issue:bind_flow": "task:manage",
    "story:override_gate": "task:manage",
    "issue:override_gate": "task:manage",
    "story:archive": "issue:archive",
    "issue:archive": "issue:archive",
    "project:update": "project:write",
    # 永不授予（与 self 表同判：换身份不能把人类裁定变成智能体授权）
    "issue:delete": None,
    "project:delete": None,
    "project:member_manage": None,
}

# ── 作用域 → 最低角色（owner 天花板用）──────────────────────────────────
#
# 语义：**授予**这个作用域的人，自己至少要在（与智能体共享的）某个项目里达到这个角色。
# 取值是「解锁该作用域的动作里最低的那一档」—— 它是**设置期**的粗筛；
# 真正的硬边界是运行时按 action 逐条判（``ACTION_MIN_ROLE`` + owner 天花板），
# 所以这里取最小值不会放宽任何一次实际调用。
SCOPE_MIN_ROLE: dict[str, str] = {
    # self 组（``ownership.SELF_SCOPES`` 11 项）
    "issue:read": "reporter",
    "issue:write": "reporter",
    "task:read_own": "developer",
    "task:work": "developer",
    "project:read": "reporter",
    "file:read": "reporter",
    "file:write": "developer",
    "task:manage": "maintainer",
    "version:manage": "maintainer",
    "project:write": "maintainer",
    "issue:archive": "maintainer",
    # owner 组（``ownership.OWNER_SCOPES`` 6 项）：与同名 self 作用域同档
    "issue:read:owner": "reporter",
    "issue:write:owner": "reporter",
    "task:read:owner": "developer",
    "task:work:owner": "developer",
    "file:read:owner": "reporter",
    "file:write:owner": "developer",
}


# ── 查询 ────────────────────────────────────────────────────────────────


def normalize_acting_as(value: object) -> str:
    """归一化身份维度（大小写不敏感、去空白）；未知取值 ⇒ 空串（调用方自己拒）。"""
    return str(value or "").strip().lower()


def scope_for_action(action: str, acting_as: str = ACTING_AS_SELF) -> str | None:
    """某动作在该身份维度下需要的作用域；``None`` = 永不授予。

    **未知动作也返回 ``None``**（fail closed）：调用方无法区分「未知动作」与
    「永不授予」时，两者的处理都是拒绝，而拒绝时用哪个码由调用方按
    ``authz.ACTION_MIN_ROLE`` 是否认识这个动作决定。
    """
    act = str(action or "").strip()
    if not act or act not in ACTION_GRANT_SCOPE:
        return None
    table = (
        ACTION_OWNER_GRANT_SCOPE
        if normalize_acting_as(acting_as) == ACTING_AS_OWNER
        else ACTION_GRANT_SCOPE
    )
    return table.get(act)


def min_role_for_scope(scope: str) -> str | None:
    """授予该作用域所需的最低项目角色；未知作用域 ⇒ ``None``（fail closed）。"""
    return SCOPE_MIN_ROLE.get(str(scope or "").strip())


def lookup_dimension(scope: str, acting_as: str = ACTING_AS_SELF) -> str:
    """查这条作用域时该用哪个身份维度。

    规则：**作用域自带维度优先**（``:owner`` ⇒ ``owner``，其余 ⇒ ``self``）。
    ``owner`` 模式下撞上没有 owner 变体的作用域（``task:manage`` / ``project:read`` /
    ``version:manage`` / ``project:write`` / ``issue:archive``），映射表按设计**退回**
    那条 self 作用域 —— 退回后仍按它自己的维度查（``self`` 行），否则「退回」会变成
    「永远查不到」，owner 模式在这些动作上直接不可用。
    """
    canonical = ownership.scope_acting_as(scope)
    if canonical:
        return canonical
    return normalize_acting_as(acting_as) or ACTING_AS_SELF


def implied_probes(scope: str, acting_as: str = ACTING_AS_SELF) -> tuple[str, ...]:
    """查这个作用域时真正要比对的授权行（含「写隐含读」）。

    问 ``read`` 时同域的 ``write`` 也算有；问 ``write`` 时只认 ``write``
    （设计 §四）。身份维度必须与作用域自带的维度一致，否则返回空元组。
    """
    value = str(scope or "").strip()
    acting = normalize_acting_as(acting_as) or ACTING_AS_SELF
    if not value or ownership.scope_acting_as(value) != acting:
        return ()
    probes = [value]
    for write, read in ownership.WRITE_IMPLIES_READ.items():
        if read == value and ownership.scope_acting_as(write) == acting:
            probes.append(write)
    return tuple(probes)


def _granted(grants: list[ownership.Grant]) -> set[tuple[str, str]]:
    return {(str(g.scope), str(g.acting_as)) for g in grants}


def has_scope(
    agent_uid: str,
    scope: str,
    acting_as: str = ACTING_AS_SELF,
    *,
    grants: list[ownership.Grant] | None = None,
) -> bool:
    """这个智能体有没有这项授权（只看授权表，不判绑定状态）。

    ``grants`` 由调用方批量读好传进来时不再重复读库（运行时 gate 每次请求只读一次）。
    未知作用域 / 身份维度不符 / 账本读不到 ⇒ ``False``（fail closed）。
    """
    rows = grants if grants is not None else ownership.grant_rows_of(agent_uid)
    granted = _granted(rows)
    acting = normalize_acting_as(acting_as) or ACTING_AS_SELF
    for probe in implied_probes(scope, acting):
        if (probe, acting) in granted:
            return True
    return False


def has_action_grant(
    agent_uid: str,
    action: str,
    acting_as: str = ACTING_AS_SELF,
    *,
    grants: list[ownership.Grant] | None = None,
) -> bool:
    """某动作在该身份维度下**有没有被授权**（``None`` 映射天然返回 ``False``）。

    两步都是唯一口径：先按映射取作用域（``scope_for_action``），再按作用域自带的
    身份维度查授权行（``lookup_dimension``）—— 与运行时 gate 用的是同一条路径。
    """
    scope = scope_for_action(action, acting_as)
    if scope is None:
        return False
    return has_scope(agent_uid, scope, lookup_dimension(scope, acting_as), grants=grants)


__all__ = [
    "ACTING_AS_OWNER",
    "ACTING_AS_SELF",
    "ACTING_AS_VALUES",
    "ACTION_GRANT_SCOPE",
    "ACTION_OWNER_GRANT_SCOPE",
    "CODE_GRANT_MISSING",
    "CODE_OWNER_FORBIDDEN_ROLE",
    "OWNER_SUFFIX",
    "OWNER_VARIANT_OF",
    "SCOPE_MIN_ROLE",
    "SELF_OF_OWNER_VARIANT",
    "has_action_grant",
    "has_scope",
    "implied_probes",
    "lookup_dimension",
    "min_role_for_scope",
    "normalize_acting_as",
    "scope_for_action",
]
