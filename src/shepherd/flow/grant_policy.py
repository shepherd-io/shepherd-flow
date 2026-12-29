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

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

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

# #393 · 双向 acting_as：人类所有者以自己 active 绑定的智能体身份行动。
#
# 🔴 ``agent:<uid>`` **不是**第三个授权维度：它不改变「查哪一组授权」，而是把
# **生效身份**（effective identity）换成那个智能体 —— effective 自己的身份维度
# 固定 ``self``（不做嵌套，见 ``parse_acting_as`` 与 ``api/auth.py``）。
# 因此 ``ACTING_AS_VALUES``（self / owner）**不**加这一项：授权表里没有、也不该有
# 「以别人身份」这一列。

#: 人类以智能体身份行动的前缀（前缀大小写不敏感）。
ACTING_AS_AGENT_PREFIX = "agent:"
#: ``parse_acting_as`` 解析出的第三种取值（仅协议层；不进授权维度枚举）。
ACTING_AS_AGENT = "agent"


def parse_acting_as(value: object) -> tuple[str, str]:
    """解析 ``X-Shepherd-Acting-As`` 原始取值 ⇒ ``(维度, 目标 agent uid)``。

    合法取值（两端去空白）：
    - 空 / ``self``（大小写不敏感）⇒ ``(self, "")``
    - ``owner``（大小写不敏感）⇒ ``(owner, "")``
    - ``agent:<uid>`` ⇒ ``(agent, "<uid>")``：前缀大小写不敏感，``<uid>`` 去首尾
      空白、**不折叠大小写**（uid 按原样查身份账本）。
    其余（``agent:`` 空目标、``agent:a:b``、目标含空白）⇒ ``("", "")``，
    由调用方翻成 400 ``invalid_acting_as``（不默默当 self）。
    """
    raw = str(value or "").strip()
    if not raw:
        return ACTING_AS_SELF, ""
    lowered = raw.lower()
    if lowered == ACTING_AS_SELF:
        return ACTING_AS_SELF, ""
    if lowered == ACTING_AS_OWNER:
        return ACTING_AS_OWNER, ""
    if lowered.startswith(ACTING_AS_AGENT_PREFIX):
        target = raw[len(ACTING_AS_AGENT_PREFIX) :].strip()
        if not target or ":" in target or any(ch.isspace() for ch in target):
            return "", ""
        return ACTING_AS_AGENT, target
    return "", ""


def acting_as_agent_header_value(agent_uid: str) -> str:
    """``agent:<uid>`` 的规范取值（仅用于回显 / 日志，不参与判定）。"""
    return f"{ACTING_AS_AGENT_PREFIX}{str(agent_uid or '').strip()}"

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
    # 0.7.2 · Sprint 读：与 version:read 同档（读 Sprint 归 project:read；
    # sprint:manage 管的是建 / 改 / 启动 / 关闭，不是读）。
    "sprint:read": "project:read",
    # 0.8.2 · #541 · 拒绝审计读面：只读项目元数据（账本本身），归 project:read
    "audit:read": "project:read",
    # ── developer 档：领活 / 交付 ──
    "task:read_own": "task:read_own",
    # 领任务与交交付都是「干活」本身
    "task:claim": "task:work",
    "delivery:submit": "task:work",
    # 分支创建是干活前的准备动作，与领活同一授权域
    "agent_branch:create": "task:work",
    # 0.3.0 S2b3：分支环境 verify / cleanup 同样是干活前的准备动作，同一授权域
    "agent_branch:env": "task:work",
    # 改的是 Issue 的计划归属（内容字段），与写 Issue 同域
    "issue:set_target_version": "issue:write",
    # 0.7.2 · Issue 关联 Sprint：与 issue:set_target_version 同域（改的是 Issue 的计划归属）
    "issue:set_sprint": "issue:write",
    # 编辑 Issue 的 title / content / type（#43 + #47）—— 改的是 Issue 自己写下的
    # 内容，与写入同域；创建者本人这条并集由命令层判（见 update_issue），
    # 不在这里开新作用域：多一个作用域就多一条要显式授给存量智能体的债。
    "issue:update": "issue:write",
    # own / assignee 条件动作（0.4.0 · #265）：干活动作，与领活同域（task:work）。
    # 条件是「这件事是不是你的」，不是更高授权档 ⇒ 作用域不另开新项。
    "issue:start_own": "task:work",
    "issue:resolve_own": "task:work",
    "issue:assign_own": "task:work",
    # 0.4.0 · #284：追加 Task / 取消 Task / 拒绝 Task 同属「干活的人改自己的活」，
    # 与领活同域（task:work）；条件是「是不是你的 Issue（或你正持有它的 claim）」。
    "issue:append_task_own": "task:work",
    "task:cancel_own": "task:work",
    "task:refuse_own": "task:work",
    # 0.5.3 · #401：改 Task 的 title 是「改自己的活」，与领活同域（task:work）
    "task:update_own": "task:work",
    # 0.5.4 · #406：Issue 级门禁判定的责任身份（当前 reviewer_uid / qa_uid）——
    # 判的是这道门禁归谁，不是更高授权档 ⇒ 与干活同域（task:work），不另开作用域。
    "issue:review_own": "task:work",
    "issue:qa_own": "task:work",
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
    # 0.7.2 · Sprint 管理：独立 grant 作用域（与 version:manage 同纪律：
    # 列入 SELF_SCOPES 但不在默认授予里，智能体需显式授予）。
    "sprint:manage": "sprint:manage",
    # 验收结论 / 联调 Gate / 绑定 Flow / 越闸都属于「管理任务流」的能力；
    # 它们不是人类专属的裁定权，而是 task:manage 这个显式授权的具体动作。
    # 把这几项直接写死 None 会静默收掉既有智能体的能力（P5a 只做「让授权生效」，
    # 不在这一步重新定义谁能验收/越闸；#110 起越闸与验收同档 maintainer）。
    "acceptance:accept": "task:manage",
    "acceptance:verdict": "task:manage",
    "issue:gate_decide": "task:manage",
    # 0.7.0 · #434 M5 · 管理员状态纠错：管理面动作，与 task:manage 同域（maintainer 档）
    "issue:correct_status": "task:manage",
    "issue:bind_flow": "task:manage",
    "story:override_gate": "task:manage",  # deprecated：新名 issue:override_gate
    "issue:override_gate": "task:manage",
    # ── maintainer 档：归档 / 项目设置 ──
    "story:archive": "issue:archive",  # deprecated：新名 issue:archive
    "issue:archive": "issue:archive",
    "project:update": "project:write",
    # 0.6.0 · #407 M1c · 全局工作流配置：管理面权限，与 task:manage 同域
    "workflow:manage": "task:manage",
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
    "agent_branch:create": "task:work:owner",
    # 0.3.0 S2b3：分支环境 verify / cleanup 与创建同域（有 owner 变体）
    "agent_branch:env": "task:work:owner",
    "issue:set_target_version": "issue:write:owner",
    # 0.7.2 · Issue 关联 Sprint：owner 变体与 self 同域（issue:write:owner）
    "issue:set_sprint": "issue:write:owner",
    # 编辑 Issue 内容：owner 变体与 self 同域（有 ``issue:write:owner`` 就够）
    "issue:update": "issue:write:owner",
    # own / assignee 条件动作：owner 变体与 self 同域（有 ``task:work:owner`` 就够）
    "issue:start_own": "task:work:owner",
    "issue:resolve_own": "task:work:owner",
    "issue:assign_own": "task:work:owner",
    "issue:append_task_own": "task:work:owner",
    "task:cancel_own": "task:work:owner",
    "task:refuse_own": "task:work:owner",
    # 0.5.3 · #401：owner 变体与 self 同域（task:work:owner）
    "task:update_own": "task:work:owner",
    # 0.5.4 · #406：门禁判定责任身份的 owner 变体（与 self 同域）
    "issue:review_own": "task:work:owner",
    "issue:qa_own": "task:work:owner",
    # 无 owner 变体 ⇒ 退回 self 作用域
    "project:read": "project:read",
    "version:read": "project:read",
    "sprint:read": "project:read",
    "audit:read": "project:read",
    "task:read": "task:manage",
    "task:dispatch": "task:manage",
    "issue:assign": "task:manage",
    "task:reassign": "task:manage",
    "task:update_status": "task:manage",
    "delivery:reject": "task:manage",
    "version:manage": "version:manage",
    "sprint:manage": "sprint:manage",
    "acceptance:accept": "task:manage",
    "acceptance:verdict": "task:manage",
    "issue:gate_decide": "task:manage",
    # 0.7.0 · #434 M5 · 状态纠错的 owner 身份维度（无 owner 变体 ⇒ 退回 self 作用域）
    "issue:correct_status": "task:manage",
    "issue:bind_flow": "task:manage",
    "story:override_gate": "task:manage",
    "issue:override_gate": "task:manage",
    "story:archive": "issue:archive",
    "issue:archive": "issue:archive",
    "project:update": "project:write",
    "workflow:manage": "task:manage",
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
    "sprint:manage": "maintainer",
    "project:write": "maintainer",
    "issue:archive": "maintainer",
    # owner 组（``ownership.OWNER_SCOPES`` 6 项）：与同名 self 作用域同档
    "issue:read:owner": "reporter",
    "issue:write:owner": "reporter",
    "task:read:owner": "developer",
    "task:work:owner": "developer",
    "file:read:owner": "reporter",
    "file:write:owner": "developer",
    # 开关型（#395 ``owner:delegate``）：它自己不映射任何 action，覆盖的是整张
    # ``ACTION_OWNER_GRANT_SCOPE`` 的非 None 项 —— 其中最低的一档是 reporter
    # （issue:read 类）。设置期按最低档粗筛：取最小值不会放宽任何一次实际调用，
    # 运行时仍按 action 逐条判，且项目角色按 owner 算（见 ``flow/subjects``）。
    "owner:delegate": "reporter",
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

    #395：``acting_as=owner`` 时再叠加**默认授权开关**（``owner:delegate``）——
    存在该行即视为覆盖 owner 映射表里全部非 ``None`` 项。永不授予在上面就已经
    ``scope is None`` 返回 ``False``，开关碰不到它；``self`` 维度不看这一行。
    """
    scope = scope_for_action(action, acting_as)
    if scope is None:
        return False
    rows = grants if grants is not None else ownership.grant_rows_of(agent_uid)
    if has_scope(agent_uid, scope, lookup_dimension(scope, acting_as), grants=rows):
        return True
    return owner_delegation_covers(rows, acting_as)


def owner_delegation_covers(
    grants: Iterable[ownership.Grant], acting_as: str = ACTING_AS_SELF
) -> bool:
    """默认授权开关是否覆盖这次动作的授权级（#395）。

    判据只有两条：**这次是 ``acting_as=owner``** ＋ **授权表里有 ``(owner:delegate,
    owner)`` 这一行**。后者用 :func:`identity_ownership.default_authorization_enabled`
    判（唯一真源，不在这里再比一次字符串）。

    它**只**覆盖 ``ACTION_OWNER_GRANT_SCOPE`` 的非 ``None`` 项（含退回 self 作用域的
    几项）：永不授予（显式 ``None``）在调用点之前就已拒绝，项目角色 / owner 天花板
    照旧逐条判，``self`` 维度永远不因这一行走近路。
    """
    if normalize_acting_as(acting_as) != ACTING_AS_OWNER:
        return False
    return ownership.default_authorization_enabled(grants)


# ── 角色 → 所需 self 作用域（#147）────────────────────────────────────────
#
# 唯一推导源：:data:`SCOPE_MIN_ROLE` 里 self 组（``ownership.SELF_SCOPES`` 11 项）
# 按角色档位取「最低角色 ≤ 当前角色」的全部作用域。**不手抄**任何 scope 名单 ——
# 改 ``SCOPE_MIN_ROLE`` 就能让提醒跟着变。
#
# 三条裁定（#147 卡片）：
#   * maintainer 档比默认 7 项多出的 4 项（``task:manage`` / ``version:manage`` /
#     ``project:write`` / ``issue:archive``）是 opt-in：提醒里点出来，**绝不自动授予**；
#   * reporter / developer 档的 required 是默认 7 项的子集（developer = 7 项整）——
#     默认凭据不产生噪音；
#   * owner 档不产生建议：owner 的能力来自项目角色本身，不靠自动授 self scope；
#     ``:owner`` 组永不混进 self 建议（只遍历 ``ownership.SELF_SCOPES``）。

#: 参与提醒推导的角色档位（低 → 高；owner 不在内：永不自动授予）
ROLE_SCOPE_HINT_TIERS: tuple[str, ...] = ("reporter", "developer", "maintainer")

#: 权限提示的四态口径（稳定字符串）
GRANTS_STATUS_OK = "ok"
GRANTS_STATUS_UNAVAILABLE = "unavailable"
GRANTS_STATUS_NOT_APPLICABLE = "not_applicable"


def _role_rank(role: str) -> int | None:
    """角色排序取 ``authz.ROLE_ORDER``（唯一排序真源；延迟导入避免环）。"""
    from shepherd.flow import authz

    return authz.ROLE_ORDER.get(str(role or "").strip().lower())


def role_meets_action(role: str, action: str) -> bool:
    """这个项目角色是否已达到该动作的最低要求（``authz.ACTION_MIN_ROLE``）。"""
    from shepherd.flow import authz

    need = authz.ACTION_MIN_ROLE.get(str(action or "").strip())
    if not need:
        return False
    have = _role_rank(role)
    if have is None:
        return False
    return have >= int(authz.ROLE_ORDER.get(str(need).strip().lower(), 999))


def required_scopes_for_role(role: str) -> tuple[str, ...]:
    """项目角色 → 该档位需要的**全部** self 作用域（排序去重；唯一推导源）。

    ``owner`` / 未知角色 ⇒ ``()``（不产出 grants 建议）。结果只含
    ``ownership.SELF_SCOPES``，永不包含 ``:owner`` 组。
    """
    normalized = str(role or "").strip().lower()
    if normalized not in ROLE_SCOPE_HINT_TIERS:
        return ()
    rank = _role_rank(normalized)
    if rank is None:
        return ()
    derived: list[str] = []
    for scope in ownership.SELF_SCOPES:
        min_role = SCOPE_MIN_ROLE.get(scope)
        if min_role is None:
            continue
        min_rank = _role_rank(min_role)
        if min_rank is None or min_rank > rank:
            continue
        derived.append(scope)
    return tuple(sorted(set(derived)))


def grants_set_command(agent_uid: str, actor_uid: str, scopes: Iterable[str]) -> str:
    """拼出可直接执行的 ``shepherd ownership grants set`` 命令（完整替换语义）。

    ``grants set`` 是**完整替换**（见 ``cli.py``）：所以命令里必须给出「现有全部 +
    要补的」并集，只写缺项会把默认 7 项一起清掉。``--actor`` 是目标 agent 的 owner
    （owner 天花板检查用），拿不到时留 ``<owner-uid>`` 占位。
    """
    scopes_s = sorted({str(scope).strip() for scope in scopes if str(scope or "").strip()})
    parts = [
        "shepherd ownership grants set",
        f"--agent {str(agent_uid or '').strip() or '<agent-uid>'}",
        f"--actor {str(actor_uid or '').strip() or '<owner-uid>'}",
    ]
    parts.extend(f"--grant {scope}" for scope in scopes_s)
    return " ".join(parts)


@dataclass(frozen=True)
class RoleScopeHint:
    """角色提升后的 grant scope 提示（只读；绝不写授权行）。

    ``missing_scopes is None`` 是 fail closed 的第三态：现有授权读不到时**不声称**
    ``all held``，也**不猜**缺哪些（``grants_status="unavailable"``）。
    """

    uid: str
    role: str
    applicable: bool = False
    required_scopes: tuple[str, ...] = ()
    missing_scopes: tuple[str, ...] | None = None
    all_held: bool = False
    next_step: str = ""
    grants_status: str = GRANTS_STATUS_NOT_APPLICABLE
    detail: str = ""

    def to_projection(self) -> dict[str, Any]:
        """HTTP / CLI 共用的稳定字段形状。"""
        return {
            "required_scopes": list(self.required_scopes),
            "missing_scopes": (
                None if self.missing_scopes is None else list(self.missing_scopes)
            ),
            "permission_hint": {
                "applicable": self.applicable,
                "all_held": self.all_held,
                "grants_status": self.grants_status,
                "next_step": self.next_step,
                "detail": self.detail,
            },
        }


def _grants_available_rows(uid: str) -> tuple[list[ownership.Grant] | None, str]:
    """读目标现有授权；账本 / 表读不到 ⇒ ``(None, "unavailable")``（fail closed）。"""
    from shepherd.flow import _sqlite_guard as guard

    conn = ownership.open_identity_db()
    if conn is None:
        return None, GRANTS_STATUS_UNAVAILABLE
    try:
        if not guard.has_table(conn, "agent_permission_grants"):
            return None, GRANTS_STATUS_UNAVAILABLE
        return ownership.load_grants(conn, str(uid or "").strip()), GRANTS_STATUS_OK
    except Exception:  # noqa: BLE001 - 读不到授权按 unavailable，不假装 all held
        return None, GRANTS_STATUS_UNAVAILABLE
    finally:
        guard.close_quietly(conn)


def role_scope_hint(
    uid: str,
    role: str,
    *,
    conn: Any = None,
    owner_uid: str = "",
    grants: list[ownership.Grant] | None = None,
    grants_status: str | None = None,
) -> RoleScopeHint:
    """角色提升后该提示什么（只读，不写授权行）· #147。

    - 非智能体目标（human / app / 查不到 kind）⇒ 不适用：空列表、无 ``next_step``；
    - 角色不属于 reporter/developer/maintainer（含 owner）⇒ 不适用；
    - 现有授权读不到 ⇒ ``grants_status="unavailable"`` / ``missing_scopes=None``；
    - 否则按 ``required_scopes_for_role`` 与（写隐含读生效后的）现有授权算缺项。
    """
    uid_s = str(uid or "").strip()
    role_s = str(role or "").strip().lower()
    required = required_scopes_for_role(role_s)
    if not required:
        return RoleScopeHint(
            uid_s,
            role_s,
            applicable=False,
            required_scopes=(),
            missing_scopes=(),
            detail=f"role={role_s or '-'} 不产出 self scope 建议（owner/未知角色不自动授权）",
        )
    try:
        kind = ownership.subject_facts(uid_s, conn=conn)[0]
    except Exception:  # noqa: BLE001 - 查不到 kind 按非智能体处理，不给误导建议
        kind = ""
    if kind != "agent":
        return RoleScopeHint(
            uid_s,
            role_s,
            applicable=False,
            required_scopes=(),
            missing_scopes=(),
            detail=f"目标 kind={kind or '-'} 非智能体：不输出 grants 建议",
        )
    if grants is None:
        rows, status = _grants_available_rows(uid_s)
    else:
        rows, status = grants, (grants_status or GRANTS_STATUS_OK)
    if rows is None or status != GRANTS_STATUS_OK:
        return RoleScopeHint(
            uid_s,
            role_s,
            applicable=True,
            required_scopes=required,
            missing_scopes=None,
            all_held=False,
            grants_status=GRANTS_STATUS_UNAVAILABLE,
            detail="现有授权读取失败（fail closed）：不声称 all held，请用 ownership show 复核",
        )
    missing = tuple(
        scope
        for scope in required
        if not has_scope(uid_s, scope, ACTING_AS_SELF, grants=rows)
    )
    if not missing:
        return RoleScopeHint(
            uid_s,
            role_s,
            applicable=True,
            required_scopes=required,
            missing_scopes=(),
            all_held=True,
            grants_status=GRANTS_STATUS_OK,
        )
    actor = str(owner_uid or "").strip()
    if not actor:
        try:
            binding = ownership.binding_of(uid_s)
            actor = str(binding.owner_uid or "") if binding is not None else ""
        except Exception:  # noqa: BLE001 - 拿不到 owner 留占位，不猜
            actor = ""
    next_step = grants_set_command(
        uid_s,
        actor,
        [str(g.scope) for g in rows] + list(required),
    )
    return RoleScopeHint(
        uid_s,
        role_s,
        applicable=True,
        required_scopes=required,
        missing_scopes=missing,
        all_held=False,
        next_step=next_step,
        grants_status=GRANTS_STATUS_OK,
    )


def missing_scopes_for_role(
    uid: str,
    role: str,
    *,
    conn: Any = None,
    owner_uid: str = "",
) -> tuple[str, ...]:
    """该 uid 在 ``role`` 档位缺哪些 self 作用域。

    不适用（非 agent / owner / 未知角色）或现有授权读不到时返回 ``()``；
    需要区分「都持有」与「读不到」时直接用 :func:`role_scope_hint`。
    """
    hint = role_scope_hint(uid, role, conn=conn, owner_uid=owner_uid)
    return tuple(hint.missing_scopes or ())


__all__ = [
    "ACTING_AS_AGENT",
    "ACTING_AS_AGENT_PREFIX",
    "ACTING_AS_OWNER",
    "ACTING_AS_SELF",
    "ACTING_AS_VALUES",
    "acting_as_agent_header_value",
    "ACTION_GRANT_SCOPE",
    "ACTION_OWNER_GRANT_SCOPE",
    "CODE_GRANT_MISSING",
    "CODE_OWNER_FORBIDDEN_ROLE",
    "GRANTS_STATUS_NOT_APPLICABLE",
    "GRANTS_STATUS_OK",
    "GRANTS_STATUS_UNAVAILABLE",
    "OWNER_SUFFIX",
    "OWNER_VARIANT_OF",
    "ROLE_SCOPE_HINT_TIERS",
    "RoleScopeHint",
    "SCOPE_MIN_ROLE",
    "SELF_OF_OWNER_VARIANT",
    "grants_set_command",
    "has_action_grant",
    "has_scope",
    "implied_probes",
    "lookup_dimension",
    "min_role_for_scope",
    "missing_scopes_for_role",
    "normalize_acting_as",
    "owner_delegation_covers",
    "parse_acting_as",
    "required_scopes_for_role",
    "role_meets_action",
    "role_scope_hint",
    "scope_for_action",
]
