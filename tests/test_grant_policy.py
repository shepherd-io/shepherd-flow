"""``flow/grant_policy.py`` · 动作 → 作用域映射 + owner 天花板（#51 P5a）

真源：

- ``docs/design/agent-ownership.md`` §四（授权模型）/ §八（运行时判定）
- ``src/shepherd/flow/authz.py``（``ACTION_MIN_ROLE``：动作 → 项目角色）
- ``src/shepherd/identity_ownership.py``（``SELF_SCOPES`` / ``OWNER_SCOPES`` /
  ``DEFAULT_SELF_GRANTS`` / ``WRITE_IMPLIES_READ``）

本文件钉四件事：

1. **穷尽性**：``ACTION_GRANT_SCOPE`` 与 ``authz.ACTION_MIN_ROLE`` 的键集合必须相等 ——
   新增动作却忘了给授权映射，必须有一条测试红，而不是在生产里静默放行
   （用例 :func:`test_a_new_action_without_a_mapping_is_caught` 反证这条检查真的会红）。
2. **作用域名合法**：映射值必须出现在 ``SELF_SCOPES`` / ``OWNER_SCOPES`` 里
   （不发明作用域），且 ``:owner`` 变体的用法与「作用域自带身份维度」一致。
3. **角色表完备**：``SCOPE_MIN_ROLE`` 覆盖全部 self + owner 作用域，取值在 ``ROLE_ORDER``
   里；有动作映射的作用域，其角色必须等于「解锁它的动作里最低的那一档」。
4. **查询语义**：未知动作 / 未知作用域 / 身份维度不符一律 fail closed（``None`` / ``False``），
   「写隐含读」只在查 ``read`` 时生效。

纪律：本文件**只**读静态表与传进来的授权行，不碰数据库、不写库。
"""

from __future__ import annotations

import pytest

from shepherd import identity_ownership as ownership
from shepherd.flow import authz, grant_policy


def _unmapped(actions: dict[str, str], table: dict[str, str | None]) -> list[str]:
    """``actions`` 里有、``table`` 里没有的动作（穷尽性检查的可复用手法）。"""
    return sorted(set(actions) - set(table))


# ── 1. 穷尽性 ────────────────────────────────────────────────────────────


def test_every_action_has_a_self_grant_mapping():
    """``ACTION_MIN_ROLE`` 的每一个动作都必须有 self 侧映射（含显式 ``None``）。"""
    assert _unmapped(authz.ACTION_MIN_ROLE, grant_policy.ACTION_GRANT_SCOPE) == []


def test_every_action_has_an_owner_grant_mapping():
    assert _unmapped(authz.ACTION_MIN_ROLE, grant_policy.ACTION_OWNER_GRANT_SCOPE) == []


def test_mapping_does_not_invent_actions():
    """反过来也要对齐：表里不许留 ``ACTION_MIN_ROLE`` 已经删掉的动作（僵尸行）。"""
    assert sorted(set(grant_policy.ACTION_GRANT_SCOPE) - set(authz.ACTION_MIN_ROLE)) == []
    assert (
        sorted(set(grant_policy.ACTION_OWNER_GRANT_SCOPE) - set(authz.ACTION_MIN_ROLE)) == []
    )


def test_a_new_action_without_a_mapping_is_caught(monkeypatch):
    """反证：往 ``ACTION_MIN_ROLE`` 里加一个动作、却不给映射 ⇒ 上面的检查真的会红。

    没有这条用例，``assert _unmapped(...) == []`` 有可能只是「两边都空」的空转绿。
    """
    table = dict(authz.ACTION_MIN_ROLE)
    table["issue:brand_new"] = "developer"
    monkeypatch.setattr(authz, "ACTION_MIN_ROLE", table)

    assert _unmapped(authz.ACTION_MIN_ROLE, grant_policy.ACTION_GRANT_SCOPE) == [
        "issue:brand_new"
    ]


# ── 2. 作用域名合法 + owner 变体规则 ─────────────────────────────────────


def test_every_self_scope_is_a_known_self_scope():
    mapped = {scope for scope in grant_policy.ACTION_GRANT_SCOPE.values() if scope}
    assert mapped <= set(ownership.SELF_SCOPES)
    # 第一版清单里的 11 项，至少有这些被真的用上了（防止「映射全指向同一个作用域」）
    assert {"issue:read", "issue:write", "task:read_own", "task:work"} <= mapped


def test_every_owner_scope_is_a_known_scope():
    mapped = {scope for scope in grant_policy.ACTION_OWNER_GRANT_SCOPE.values() if scope}
    assert mapped <= set(ownership.OWNER_SCOPES) | set(ownership.SELF_SCOPES)


def test_owner_variant_table_matches_the_scope_list():
    """变体表与 ``OWNER_SCOPES`` 一一对应（清单改了而变体表没跟上 ⇒ 红）。"""
    assert set(grant_policy.OWNER_VARIANT_OF.values()) == set(ownership.OWNER_SCOPES)
    assert set(grant_policy.OWNER_VARIANT_OF) <= set(ownership.SELF_SCOPES)
    assert grant_policy.SELF_OF_OWNER_VARIANT == {
        owner: self_scope for self_scope, owner in grant_policy.OWNER_VARIANT_OF.items()
    }


def test_owner_variant_is_used_whenever_it_exists():
    """有 owner 变体的作用域必须切到变体，没有的才退回 self 作用域。"""
    for action, self_scope in grant_policy.ACTION_GRANT_SCOPE.items():
        owner_scope = grant_policy.ACTION_OWNER_GRANT_SCOPE[action]
        if self_scope is None:
            assert owner_scope is None, f"{action}：self 侧永不授予，owner 侧也不能授予"
            continue
        expected = grant_policy.OWNER_VARIANT_OF.get(self_scope, self_scope)
        assert owner_scope == expected, f"{action} 的 owner 侧应为 {expected}"


def test_never_grantable_actions_are_explicit_none():
    """人类裁定类动作显式写 ``None`` —— 不靠「漏写」表达。

    删 Issue / 销毁项目 / 管成员：这些是人的判断，给智能体一条授权就等于把自证
    或越权合法化。验收 / 联调 Gate / 绑定 Flow / 越闸（#110 起与验收同档，
    maintainer）不在此列：它们由 ``task:manage`` 这个显式管理授权覆盖，
    不能因为 P5a 就把既有智能体能力静默收掉，也不能留下「动作降到 maintainer
    却永远授不出去」的漂移。
    """
    never = {
        "issue:delete",
        "project:delete",
        "project:member_manage",
    }
    for action in never:
        assert grant_policy.ACTION_GRANT_SCOPE[action] is None
        assert grant_policy.ACTION_OWNER_GRANT_SCOPE[action] is None
        assert grant_policy.scope_for_action(action) is None
        assert grant_policy.scope_for_action(action, "owner") is None

    for action in (
        "acceptance:accept",
        "acceptance:verdict",
        "issue:gate_decide",
        "issue:bind_flow",
        "issue:override_gate",
        "story:override_gate",
    ):
        assert grant_policy.scope_for_action(action) == "task:manage"
        assert grant_policy.scope_for_action(action, "owner") == "task:manage"

    # #110：归档 / 项目设置降到 maintainer 档，授权映射不变（可授予）。
    for action, scope in (
        ("issue:archive", "issue:archive"),
        ("story:archive", "issue:archive"),
        ("project:update", "project:write"),
    ):
        assert grant_policy.scope_for_action(action) == scope
        assert grant_policy.scope_for_action(action, "owner") == scope


def test_never_grantable_scopes_are_never_reachable():
    """``NEVER_GRANTABLE_SCOPES`` 一个都不能出现在映射表的值里。"""
    mapped = {
        scope
        for scope in list(grant_policy.ACTION_GRANT_SCOPE.values())
        + list(grant_policy.ACTION_OWNER_GRANT_SCOPE.values())
        if scope
    }
    assert mapped.isdisjoint(set(ownership.NEVER_GRANTABLE_SCOPES))


def test_reporter_and_developer_actions_always_have_a_scope():
    """低档动作不许「无声失效」：reporter / developer 档必须有作用域可授。

    这是「不把智能体的日常动作判成永不授予」的结构性保证 —— 永不给的那些必须都是
    maintainer / owner 档的人类裁定。
    """
    for action, role in authz.ACTION_MIN_ROLE.items():
        if authz.ROLE_ORDER[role] <= authz.ROLE_ORDER["developer"]:
            assert grant_policy.ACTION_GRANT_SCOPE[action] is not None, (
                f"{action}（{role}）必须可授予，否则智能体连日常动作都做不了"
            )


# ── 3. 角色表（owner 天花板）────────────────────────────────────────────


def test_scope_min_role_covers_every_scope():
    # #395：可授予作用域 = self 11 + owner 变体 6 + 开关型 1（``owner:delegate``）
    expected = set(ownership.GRANTABLE_SCOPES)
    assert set(grant_policy.SCOPE_MIN_ROLE) == expected


def test_scope_min_role_values_are_real_roles():
    assert set(grant_policy.SCOPE_MIN_ROLE.values()) <= set(authz.ROLE_ORDER)


def test_scope_min_role_is_the_lowest_role_that_unlocks_it():
    """有动作映射的作用域：角色 = 「解锁它的动作里最低的那一档」。

    为什么取最低：设置期的天花板是**粗筛**，运行时仍按 action 逐条判
    （``authz.ACTION_MIN_ROLE`` + owner 天花板）。取最高会让 reporter owner 连
    ``issue:write``（评论 / 建单）都授不出去，而那不是安全收益，只是不可用。
    """
    for scope, declared in grant_policy.SCOPE_MIN_ROLE.items():
        roles = [
            authz.ACTION_MIN_ROLE[action]
            for action, mapped in grant_policy.ACTION_GRANT_SCOPE.items()
            if mapped == scope
        ]
        if not roles:
            continue  # 文件类作用域（file:read / file:write）没有对应动作，角色单列
        lowest = min(roles, key=lambda role: authz.ROLE_ORDER[role])
        assert declared == lowest, f"{scope}：声明 {declared}，动作里最低的是 {lowest}"


def test_file_scopes_are_the_only_ones_without_actions():
    """没有动作映射的作用域只能是文件类 + 默认授权开关（它们由工具层 / 运行时开关用）。

    #395 的 ``owner:delegate`` 也刻意不映射任何 action：它不是「某个动作的授权」，
    而是「acting_as=owner 时覆盖整张 owner 映射表」的开关 —— 所以它落在孤儿集里是
    设计裁定，不是漏写。
    """
    mapped = {scope for scope in grant_policy.ACTION_GRANT_SCOPE.values() if scope}
    mapped |= {scope for scope in grant_policy.ACTION_OWNER_GRANT_SCOPE.values() if scope}
    orphan = set(grant_policy.SCOPE_MIN_ROLE) - mapped
    assert orphan == {
        "file:read",
        "file:write",
        "file:read:owner",
        "file:write:owner",
        ownership.OWNER_DELEGATE_SCOPE,
    }


def test_owner_scopes_mirror_their_self_role():
    """``:owner`` 变体与它对应的 self 作用域同档（读=reporter，写=developer）。"""
    for owner_scope, self_scope in grant_policy.SELF_OF_OWNER_VARIANT.items():
        assert grant_policy.SCOPE_MIN_ROLE[owner_scope] == grant_policy.SCOPE_MIN_ROLE[self_scope]


# ── 4. 查询语义（fail closed + 写隐含读）───────────────────────────────


def test_unknown_action_has_no_scope():
    assert grant_policy.scope_for_action("issue:brand_new") is None
    assert grant_policy.scope_for_action("") is None
    assert grant_policy.scope_for_action("TASK:CLAIM") is None  # 动作名逐字匹配，不做大小写折叠


def test_acting_as_is_normalized_and_unknown_falls_back_to_self_lookup():
    """``scope_for_action`` 的维度参数：``owner``（任意大小写/空白）走 owner 表，其余走 self 表。

    「其余」包括乱写的值 —— 这里只回答「查哪张表」，**合法性**由
    ``subjects`` / ``api.auth`` 判（非法值是 400，不是静默降级）。
    """
    assert (
        grant_policy.scope_for_action("issue:read", "OWNER")
        == grant_policy.scope_for_action("issue:read", " owner ")
        == "issue:read:owner"
    )
    assert grant_policy.scope_for_action("issue:read", "self") == "issue:read"
    assert grant_policy.scope_for_action("issue:read", "") == "issue:read"


def test_min_role_for_unknown_scope_is_none():
    assert grant_policy.min_role_for_scope("issue:read") == "reporter"
    assert grant_policy.min_role_for_scope("task:manage") == "maintainer"
    assert grant_policy.min_role_for_scope("ownership:manage") is None


def test_write_implies_read_only_in_one_direction():
    """问 ``read`` 时同域的 ``write`` 也算；问 ``write`` 时只认 ``write``。"""
    rows = [ownership.Grant("AGENT", "issue:write", "self", "t", "t")]
    assert grant_policy.has_scope("AGENT", "issue:read", grants=rows) is True
    assert grant_policy.has_scope("AGENT", "issue:write", grants=rows) is True

    only_read = [ownership.Grant("AGENT", "issue:read", "self", "t", "t")]
    assert grant_policy.has_scope("AGENT", "issue:read", grants=only_read) is True
    assert grant_policy.has_scope("AGENT", "issue:write", grants=only_read) is False


def test_acting_as_must_match_the_scope_dimension():
    """拿 self 授权当 owner 用 ⇒ 不算有（作用域自带身份维度）。"""
    self_rows = [ownership.Grant("AGENT", "issue:read", "self", "t", "t")]
    assert grant_policy.has_scope("AGENT", "issue:read", "owner", grants=self_rows) is False
    # 反之亦然：owner 作用域不能当 self 用
    owner_rows = [ownership.Grant("AGENT", "issue:read:owner", "owner", "t", "t")]
    assert grant_policy.has_scope("AGENT", "issue:read:owner", "self", grants=owner_rows) is False
    assert grant_policy.has_scope("AGENT", "issue:read:owner", "owner", grants=owner_rows) is True


def test_implied_probes_reject_mismatched_dimension():
    # 查 read ⇒ 同域的 write 也进探测集（写隐含读）
    assert set(grant_policy.implied_probes("issue:read", "self")) == {"issue:read", "issue:write"}
    # 查 write ⇒ 只认 write 自己
    assert grant_policy.implied_probes("issue:write", "self") == ("issue:write",)
    # 维度不符 / 空作用域 ⇒ 空探测集（fail closed）
    assert grant_policy.implied_probes("issue:read", "owner") == ()
    assert grant_policy.implied_probes("", "self") == ()


def test_has_action_grant_follows_the_mapping():
    """授权按**映射后的作用域**查：``task:claim`` ⇒ ``task:work``。"""
    rows = [ownership.Grant("AGENT", "task:work", "self", "t", "t")]
    assert grant_policy.has_action_grant("AGENT", "task:claim", grants=rows) is True
    assert grant_policy.has_action_grant("AGENT", "task:dispatch", grants=rows) is False
    assert grant_policy.has_action_grant("AGENT", "acceptance:accept", grants=rows) is False


def test_default_self_grants_only_cover_low_level_actions():
    """默认七项只覆盖日常动作：维护者 / owner 档一个都不能落在默认集合里。"""
    for scope in ownership.DEFAULT_SELF_GRANTS:
        assert grant_policy.SCOPE_MIN_ROLE[scope] in ("reporter", "developer")


@pytest.mark.parametrize("scope", ownership.SELF_SCOPES)
def test_self_scope_role_exists(scope):
    assert scope in grant_policy.SCOPE_MIN_ROLE


# ── #395 · 默认授权开关（owner:delegate）的覆盖口径 ─────────────────────


def _delegate_rows(*extra: ownership.Grant) -> list[ownership.Grant]:
    return [ownership.Grant("AGENT", "owner:delegate", "owner", "t", "t"), *extra]


def test_delegate_satisfies_every_non_none_owner_action():
    """开关一开：``ACTION_OWNER_GRANT_SCOPE`` 里所有非 ``None`` 的 action 都算已授权。"""
    rows = _delegate_rows()
    for action, scope in grant_policy.ACTION_OWNER_GRANT_SCOPE.items():
        if scope is None:
            continue
        assert grant_policy.has_action_grant("AGENT", action, "owner", grants=rows) is True, action


def test_delegate_never_covers_the_never_grantable_actions():
    """永不授予（显式 ``None``）动作：开关开得再大也照拒。"""
    rows = _delegate_rows()
    for action, scope in grant_policy.ACTION_OWNER_GRANT_SCOPE.items():
        if scope is not None:
            continue
        assert grant_policy.has_action_grant("AGENT", action, "owner", grants=rows) is False, action


def test_delegate_is_not_a_self_grant():
    """``self`` 维度永远不因开关放行：开关只管 ``acting_as=owner``。"""
    rows = _delegate_rows()
    # 只有开关一行时，连 self 的默认动作也不算有授权
    assert grant_policy.has_action_grant("AGENT", "task:claim", "self", grants=rows) is False
    # 开关 + 默认 self 七项：self 行为与从前逐条一致（默认给到的照旧，没给的照旧没有）
    rows_with_defaults = _delegate_rows(
        *[
            ownership.Grant("AGENT", scope, "self", "t", "t")
            for scope in ownership.DEFAULT_SELF_GRANTS
        ]
    )
    assert grant_policy.has_action_grant("AGENT", "task:claim", "self", grants=rows_with_defaults)
    assert not grant_policy.has_action_grant(
        "AGENT", "task:dispatch", "self", grants=rows_with_defaults
    )
    assert grant_policy.owner_delegation_covers(rows, "self") is False
    assert grant_policy.owner_delegation_covers(rows, "owner") is True


def test_delegate_requires_the_exact_owner_dimension_row():
    """开关只认 ``(owner:delegate, owner)`` 这一行 —— 少一行、换维度都不算。"""
    assert grant_policy.owner_delegation_covers([], "owner") is False
    wrong_dimension = [ownership.Grant("AGENT", "owner:delegate", "self", "t", "t")]
    assert grant_policy.owner_delegation_covers(wrong_dimension, "owner") is False
    assert grant_policy.has_action_grant("AGENT", "issue:read", "owner", grants=wrong_dimension) is False


def test_delegate_keeps_the_never_grant_scope_behaviour_of_the_mapping():
    """映射表本身没被开关改写：``issue:delete`` 依旧没有作用域（不能拿 delegate 当万能）。"""
    assert grant_policy.scope_for_action("issue:delete", "owner") is None
    assert grant_policy.ACTION_OWNER_GRANT_SCOPE["issue:delete"] is None
