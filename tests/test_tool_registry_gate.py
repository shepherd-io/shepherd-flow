"""注册期硬校验 · The registration gate (fail-closed).

## 这道防线守什么

工具**必须**带 ``policy`` 声明才可能进注册表，且每个动作（含二级动作）的 ``risk``
必须是 ``tool_policy.RISK_VALUES`` 之一。缺失 / 非法 ⇒ ``register()`` **抛错**。

## 为什么它比任何名单都重要

名单可以腐坏（``allowed_tools`` 写完那天起就不再收录新工具，见
``tests/test_tool_visibility.py`` 的对拍用例）；注册入口不能放水。

改动前的失败方向是**静默扩权**：一个忘了写风险的写盘工具照样被装进注册表 ——
「它是只读的」这件事没有任何人说过，执行期也只会把判不出来的调用当成「没风险」。
本文件守的就是「这种情况现在装不进去，而且装不进去的原因说得清楚」。

## 判据（删掉任何一条都该报红）

1. 无 ``policy`` ⇒ 拒绝 + 错误信息点名工具与缺失项
2. ``policy`` 不是 dict / 没有动作 ⇒ 拒绝
3. 动作 ``risk`` 不在 ``RISK_VALUES`` 里（拼错 / 空）⇒ 拒绝，且**点名是哪个动作**
4. 合法声明 ⇒ 照旧注册（不误伤）
5. 二级动作（``owner.transfer`` 这类）也逐条校验 —— 只查外层等于放行内层
6. ``default_hidden()``：全 ``dangerous`` ⇒ 隐藏；含任一非 ``dangerous`` ⇒ 可见；
   读不出声明 ⇒ 隐藏（fail-closed）
7. 生产注册表（``build_registry``）逐条过闸 —— 27 个内置工具一个不漏
"""

from __future__ import annotations

import pytest

from shepherd.core.loop import build_registry
from shepherd.tools import tool_policy as TP
from shepherd.tools.registry import ToolRegistry


def _def(name: str, policy=None) -> dict:
    """最小工具定义（有/无策略声明两态）· Minimal tool definition."""
    tool = {
        "name": name,
        "description": f"probe {name}",
        "input_schema": {"type": "object", "properties": {}, "required": []},
        "handler": None,
    }
    if policy is not None:
        tool["policy"] = policy
    return tool


def _read_only(name: str) -> dict:
    return TP.declare(
        tool=name,
        sole={"risk": TP.RISK_READ_ONLY, "summary_turn": True, "class": TP.CLASS_READ},
        conditional=True,
    )


# ══════════════════════════════════════════════════════════════════════
# ①–④ 闸门本身
# ══════════════════════════════════════════════════════════════════════


class TestRegistrationGate:
    def test_tool_without_policy_is_refused(self):
        """缺声明 ⇒ 拒绝注册（不再默认当成只读放行）。"""
        registry = ToolRegistry()

        with pytest.raises(ValueError) as excinfo:
            registry.register(_def("forgetful"))

        message = str(excinfo.value)
        assert "forgetful" in message
        assert "policy" in message
        assert registry.tool_defs() == [], "被拒的工具绝不能留在注册表里"

    def test_policy_that_is_not_a_dict_is_refused(self):
        registry = ToolRegistry()

        with pytest.raises(ValueError):
            registry.register(_def("weird", policy="read_only"))

    def test_policy_without_actions_is_refused(self):
        """形状坏到读不出动作 ⇒ 拒绝（`declare()` 造不出这种，但手写 dict 能）。"""
        registry = ToolRegistry()

        with pytest.raises(ValueError):
            registry.register(_def("empty", policy={"tool": "empty", "actions": {}}))

    def test_unknown_risk_value_is_refused_and_named(self):
        """拼错的档位（``readonly``）不许通过 —— 且错误信息指出是哪个动作。"""
        decl = TP.declare(
            tool="typo_risk",
            sole={"risk": TP.RISK_READ_ONLY, "summary_turn": True},
            conditional=True,
        )
        decl["actions"][TP.SOLE_ACTION]["risk"] = "readonly"   # 人为造错
        registry = ToolRegistry()

        with pytest.raises(ValueError) as excinfo:
            registry.register(_def("typo_risk", policy=decl))

        message = str(excinfo.value)
        assert "typo_risk" in message
        assert "readonly" in message, "错误信息必须点名非法取值，否则现场只能猜"
        assert registry.tool_defs() == []

    def test_missing_risk_key_is_refused(self):
        decl = TP.declare(
            tool="no_risk",
            sole={"risk": TP.RISK_SAFE_WRITE, "summary_turn": True},
            conditional=True,
        )
        decl["actions"][TP.SOLE_ACTION].pop("risk")          # 人为造错
        registry = ToolRegistry()

        with pytest.raises(ValueError):
            registry.register(_def("no_risk", policy=decl))

    def test_valid_declaration_registers_normally(self):
        """闸门不是拦路虎：合法声明照旧装上（不误伤正常工具）。"""
        registry = ToolRegistry()
        registry.register(_def("ok_tool", policy=_read_only("ok_tool")))

        assert [t["name"] for t in registry.tool_defs()] == ["ok_tool"]
        assert [s["name"] for s in registry.get_schemas()] == ["ok_tool"]

    def test_every_risk_level_is_accepted(self):
        """四档风险都是合法值（闸门只认词表，不认某一档）。"""
        registry = ToolRegistry()
        for index, risk in enumerate(TP.RISK_VALUES):
            name = f"risk_{index}"
            registry.register(
                _def(
                    name,
                    policy=TP.declare(
                        tool=name,
                        sole={"risk": risk, "summary_turn": True},
                        conditional=True,
                    ),
                )
            )
        assert len(registry.tool_defs()) == len(TP.RISK_VALUES)

    def test_sub_action_risk_is_checked_too(self):
        """二级动作也要逐条校验：只查外层等于把内层静默放行。"""
        decl = TP.declare(
            tool="outer",
            actions={"owner": {"risk": TP.RISK_READ_ONLY, "summary_turn": True}},
            action_param="action",
            sub_actions={
                "owner": {
                    "action_param": "owner_action",
                    "actions": {"transfer": {"risk": TP.RISK_RISKY_WRITE, "summary_turn": False}},
                }
            },
            conditional=True,
        )
        decl["sub_actions"]["owner"]["actions"]["transfer"]["risk"] = "cheap-write"
        registry = ToolRegistry()

        with pytest.raises(ValueError) as excinfo:
            registry.register(_def("outer", policy=decl))

        assert "outer.owner.transfer" in str(excinfo.value)


# ══════════════════════════════════════════════════════════════════════
# ⑤ default_hidden：默认可见性由**工具自己的声明**决定
# ══════════════════════════════════════════════════════════════════════


class TestDefaultHidden:
    def test_all_dangerous_is_hidden(self):
        assert TP.default_hidden(
            _def(
                "destroyer",
                policy=TP.declare(
                    tool="destroyer",
                    sole={"risk": TP.RISK_DANGEROUS, "summary_turn": False},
                    conditional=True,
                ),
            )
        )

    def test_one_non_dangerous_action_keeps_it_visible(self):
        """``process`` 的形态：有 ``kill``（dangerous）也有 ``list``（只读）⇒ 可见。"""
        defn = _def(
            "mixed",
            policy=TP.declare(
                tool="mixed",
                actions={
                    "list": {"risk": TP.RISK_READ_ONLY, "summary_turn": True},
                    "kill": {"risk": TP.RISK_DANGEROUS, "summary_turn": False},
                },
                conditional=True,
            ),
        )
        assert TP.default_hidden(defn) is False

    def test_risky_write_is_visible_by_default(self):
        defn = _def(
            "sender",
            policy=TP.declare(
                tool="sender",
                sole={"risk": TP.RISK_RISKY_WRITE, "summary_turn": False},
                conditional=True,
            ),
        )
        assert TP.default_hidden(defn) is False

    def test_missing_declaration_is_hidden(self):
        """读不出来 ⇒ 隐藏（fail-closed：不替它说「没风险」）。"""
        assert TP.default_hidden(_def("undeclared"))
        assert TP.default_hidden({})

    def test_production_registry_only_hides_the_two_delete_tools(self):
        """现状快照：全 dangerous 的内置工具就是这两把删除刀（新增会立刻显形）。"""
        registry = build_registry()
        hidden = sorted(t["name"] for t in registry.tool_defs() if TP.default_hidden(t))

        assert hidden == ["issue_delete", "story_delete"]


# ══════════════════════════════════════════════════════════════════════
# ⑥ 生产注册表逐条过闸（一个都不许漏声明）
# ══════════════════════════════════════════════════════════════════════


class TestProductionToolsPassTheGate:
    def test_every_builtin_tool_has_a_valid_declaration(self):
        """``build_registry()`` 真跑一遍：内置工具全部带合法声明。

        ⚠️ 这条用例是**结构性**的：改动后如果谁新增工具又忘了声明，注册期就会抛错
        ⇒ 这里先红（比等到调用期被 fail-closed 拒掉早得多）。
        🔴 不钉「恰好 27 个」：那是每加一个工具就假红的变更探测器。要钉的是
           「名字不重复」＋「关键工具的面还在」。
        """
        registry = build_registry()

        problems = {
            t["name"]: TP.registration_problem(t) for t in registry.tool_defs()
        }
        assert {k: v for k, v in problems.items() if v} == {}
        names = [t["name"] for t in registry.tool_defs()]
        assert len(names) == len(set(names)), f"工具重名: {names}"
        assert {
            "read_file",
            "terminal",
            "issue",
            "project_create",
            "project_list",
            "bind_project",
        } <= set(names)

    def test_alias_keeps_the_base_declaration(self):
        """``issue_*`` 是 ``story_*`` 的别名：别名工具的策略声明来自同一份。"""
        registry = build_registry()
        defs = {t["name"]: t for t in registry.tool_defs()}

        for alias, base in TP.TOOL_ALIASES.items():
            if alias not in defs or base not in defs:
                continue
            assert defs[alias].get("alias_of") == base
            assert TP.registration_problem(defs[alias]) is None
            # 动作面同源（动作名与风险档一致；路径前缀按各自工具名，故只比档位）
            assert [risk for _p, risk in TP.declared_risks(defs[alias]["policy"])] == [
                risk for _p, risk in TP.declared_risks(defs[base]["policy"])
            ]

    def test_review_side_tools_are_registrable(self):
        """review agent 自己的注册表（``memory`` / ``skill_manage``）也必须过闸。

        改动前 ``skill_manage`` 刻意不声明（会制造假漂移）；fail-closed 之后
        「不声明」= 装不上 ⇒ 它必须带声明，且必须标 ``conditional``。
        """
        from shepherd.tools.memory import create_memory_tool
        from shepherd.tools.skill_manage import create_skill_manage_tool

        registry = ToolRegistry()
        registry.register(create_memory_tool(lambda: None))
        registry.register(create_skill_manage_tool(lambda: None))

        assert sorted(t["name"] for t in registry.tool_defs()) == ["memory", "skill_manage"]
        # 守卫要同时看到**全部**注册表的定义（否则「声明存在但基座没有」是假漂移）
        assert TP.validate(list(build_registry().tool_defs()) + list(registry.tool_defs())) == []
