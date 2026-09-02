"""领域化 Bug 排查清单关联机制测试 — Domain checklist association.

设计: design-bug-checklist-domains v1.1 §3.1/4.2
覆盖:
- 主从绑定：主规则命中 bug-fix-flow 后从规则选清单注入
- 多领域词优先级：按映射表顺序取第一个 + 上下文注明可切换
- 无领域词兜底：骨架触发但不注入清单（Step 1 询问类型）
- 领域词不单独触发：主规则未命中时从规则不注入
- 现象即排查：纯领域现象词（接口 500）也触发骨架
- 清单指令构建：从 SKILL.md 加载正文 + companion_flow 声明
"""

from __future__ import annotations

from shepherd.gateway.flow_enforcer import (
    Action,
    FlowEnforcer,
    FlowRule,
    DomainChecklistRule,
    build_checklist_instruction,
    _BUG_FIX_DOMAIN_RULES,
)


def _find_bugfix(matches):
    """Return the bug-fix-flow FlowMatch (or None)."""
    for m in matches:
        if m.rule.target == "bug-fix-flow":
            return m
    return None


class TestMasterSlaveBinding:
    """主从绑定：主规则命中 → 从规则选清单注入。"""

    def test_backend_message_injects_backend_checklist(self):
        """「这个接口 500 了」→ bug-fix-flow + backend-debug-checklist。"""
        enforcer = FlowEnforcer()
        matches = enforcer.scan("这个接口 500 了")
        bf = _find_bugfix(matches)
        assert bf is not None
        assert bf.rule.action == Action.RUN_FLOW
        assert bf.companion_skills == ["backend-debug-checklist"]

    def test_frontend_message_injects_frontend_checklist(self):
        """「修复一下页面白屏」→ bug-fix-flow + frontend-debug-checklist。"""
        enforcer = FlowEnforcer()
        matches = enforcer.scan("修复一下页面白屏")
        bf = _find_bugfix(matches)
        assert bf is not None
        assert bf.companion_skills == ["frontend-debug-checklist"]

    def test_pure_domain_word_triggers_flow(self):
        """纯领域现象词（接口 500，无修复/排查词）也触发骨架（现象即排查）。"""
        enforcer = FlowEnforcer()
        matches = enforcer.scan("接口 500")
        bf = _find_bugfix(matches)
        assert bf is not None
        assert bf.companion_skills == ["backend-debug-checklist"]

    def test_all_five_domains_map_to_checklist(self):
        """5 个领域各命中对应清单（用强现象词表述，现象即排查）。"""
        enforcer = FlowEnforcer()
        cases = {
            "页面白屏了": "frontend-debug-checklist",
            "后端接口报错": "backend-debug-checklist",
            "性能太慢卡顿": "performance-debug-checklist",
            "并发死锁了": "concurrency-debug-checklist",
            "数据库查询出脏数据": "data-debug-checklist",
        }
        for msg, expected in cases.items():
            bf = _find_bugfix(enforcer.scan(msg))
            assert bf is not None, f"should trigger for {msg}"
            assert bf.companion_skills == [expected], f"domain map wrong for {msg}"


class TestCompanionOnlyAfterMaster:
    """从规则只在主规则命中后评估。"""

    def test_domain_word_alone_does_not_trigger_flow(self):
        """纯领域词（如只看日志）不触发 bug-fix-flow（领域词不单独触发流程）。"""
        enforcer = FlowEnforcer()
        matches = enforcer.scan("帮我看看日志")
        bf = _find_bugfix(matches)
        # 日志属于 backend 从规则词，但主规则未命中 → 不应触发 bug-fix-flow
        assert bf is None

    def test_domain_word_without_master_injects_nothing(self):
        """「数据库查询」单独出现：主规则未命中 → 从规则不注入清单。"""
        enforcer = FlowEnforcer()
        matches = enforcer.scan("帮我跑个数据库查询")
        bf = _find_bugfix(matches)
        assert bf is None

    def test_domain_word_is_not_independent_flow_rule(self):
        """从规则不是独立 FlowRule：bug-fix-flow 规则 companion_domains 非空，
        但没有独立的「日志 → RUN_FLOW」规则。"""
        enforcer = FlowEnforcer()
        # 扫描纯领域词，不出现 RUN_FLOW 到清单技能的匹配
        matches = enforcer.scan("日志")
        for m in matches:
            assert m.rule.target != "backend-debug-checklist"


class TestMultiDomainPriority:
    """多领域词同时命中 → 按映射表顺序取第一个 + 注明可切换。"""

    def test_multiple_domains_take_first_by_map_order(self):
        """「页面卡顿」命中 frontend + performance → 取 frontend（映射表第一个）。"""
        enforcer = FlowEnforcer()
        matches = enforcer.scan("页面卡顿，接口也超时")
        bf = _find_bugfix(matches)
        assert bf is not None
        assert bf.companion_skills == ["frontend-debug-checklist"]
        assert "检测到多个领域词" in bf.companion_note
        assert "backend-debug-checklist" in bf.companion_note  # 注明其他候选

    def test_single_domain_note_plain(self):
        """单领域词命中 → note 为普通选用说明。"""
        enforcer = FlowEnforcer()
        matches = enforcer.scan("这个接口 500 了")
        bf = _find_bugfix(matches)
        assert bf is not None
        assert "已根据领域词选用" in bf.companion_note
        assert "检测到多个领域词" not in bf.companion_note


class TestNoDomainWordFallback:
    """无领域词 → 骨架触发但不注入清单（Step 1 询问类型）。"""

    def test_no_domain_word_triggers_flow_without_checklist(self):
        """「帮我查个 bug」→ 触发 bug-fix-flow，companion_skills 为空。"""
        enforcer = FlowEnforcer()
        matches = enforcer.scan("帮我查个 bug")
        bf = _find_bugfix(matches)
        assert bf is not None
        assert bf.companion_skills == []

    def test_generic_fix_word_no_domain(self):
        """「修一下这个」→ 触发骨架，无清单。"""
        enforcer = FlowEnforcer()
        matches = enforcer.scan("修一下这个")
        bf = _find_bugfix(matches)
        assert bf is not None
        assert bf.companion_skills == []


class TestChecklistInstruction:
    """清单指令构建：加载 SKILL.md 正文 + companion_flow 声明。"""

    def test_build_instruction_contains_body_and_flow(self):
        """backend 清单指令包含正文要点 + 配套流程声明。"""
        instr = build_checklist_instruction("backend-debug-checklist")
        assert "Backend Debug Checklist" in instr
        assert "配合 bug-fix-flow 使用" in instr
        assert "复现要点" in instr

    def test_build_instruction_note_appended(self):
        """多领域词说明追加到指令。"""
        instr = build_checklist_instruction(
            "backend-debug-checklist", note="检测到多个领域词，已按优先级选用"
        )
        assert "检测到多个领域词" in instr

    def test_missing_skill_graceful_degrade(self):
        """技能缺失 → 降级提示不抛异常。"""
        instr = build_checklist_instruction("nonexistent-checklist")
        assert "未找到" in instr

    def test_flow_mismatch_warns(self):
        """frontmatter 声明与期望不一致 → 警告。"""
        instr = build_checklist_instruction(
            "backend-debug-checklist", companion_flow="coding-flow"
        )
        assert "不一致" in instr


class TestScanWithManifestCompatibility:
    """scan_with_manifest 兼容：主从规则链不破坏 manifest 生成。"""

    def test_manifest_still_built(self):
        enforcer = FlowEnforcer()
        matches, manifests = enforcer.scan_with_manifest("这个接口 500 了")
        bf = _find_bugfix(matches)
        assert bf is not None
        assert bf.companion_skills == ["backend-debug-checklist"]
        assert any(m.flow_name == "bug-fix-flow" for m in manifests)


class TestDomainRuleTable:
    """从规则表定义正确。"""

    def test_five_domains_in_order(self):
        domains = [r.domain for r in _BUG_FIX_DOMAIN_RULES]
        assert domains == ["frontend", "backend", "performance", "concurrency", "data"]

    def test_each_domain_has_checklist_skill(self):
        for r in _BUG_FIX_DOMAIN_RULES:
            assert r.checklist_skill.endswith("-debug-checklist")
            assert r.checklist_skill.startswith(r.domain)


class TestStatusCode500Boundary:
    """500 词边界：HTTP 状态码需上下文词组合触发（user 拍板，t_xxxxxxxx）。

    设计裁定：数字不适合直接作词边界，需要上下文词辅助——
    只有「错误 500」「Code 500」「接口 500」「500 报错」这类代表 HTTP
    状态码含义的组合才触发 bug-fix-flow；「500 行代码」「500 元」等不触发。
    """

    def test_context_word_plus_500_triggers(self):
        """上下文词 + 500 → 触发 bug-fix-flow + backend 清单（HTTP 状态码=后端）。"""
        enforcer = FlowEnforcer()
        cases = [
            "错误 500",
            "Code 500",
            "code 500",
            "接口 500",
            "API 500",          # 接口的英文对等（bilingual parity）
            "HTTP 500",
            "状态码 500",
            "返回 500",
            "接口返回 500",
            "接口:500",
            "接口：500",
        ]
        for msg in cases:
            bf = _find_bugfix(enforcer.scan(msg))
            assert bf is not None, f"should trigger bug-fix-flow for {msg!r}"
            assert bf.companion_skills == ["backend-debug-checklist"], (
                f"backend checklist map wrong for {msg!r}"
            )

    def test_500_plus_suffix_triggers(self):
        """500 + 后缀词 → 触发 bug-fix-flow + backend 清单。"""
        enforcer = FlowEnforcer()
        for msg in ["500 报错", "500 错误", "500 了"]:
            bf = _find_bugfix(enforcer.scan(msg))
            assert bf is not None, f"should trigger bug-fix-flow for {msg!r}"
            assert bf.companion_skills == ["backend-debug-checklist"], (
                f"backend checklist map wrong for {msg!r}"
            )

    def test_bare_500_does_not_trigger(self):
        """裸 500 / 数量用法 → 不触发 bug-fix-flow（也不注入任何清单）。"""
        enforcer = FlowEnforcer()
        for msg in ["500", "500 行代码", "500 元", "500 个用户"]:
            matches = enforcer.scan(msg)
            assert _find_bugfix(matches) is None, (
                f"should NOT trigger bug-fix-flow for {msg!r}"
            )

    def test_embedded_500_in_larger_number_does_not_trigger(self):
        """数字边界：1500/2500 等大数字里嵌的 500 不误触发。

        注意：不用「报错 2500」作用例——报错本身是裸触发词（bug 症状词），
        会因报错触发而非 500 组合，属正确行为。这里用 状态码/错误/了 这些
        只在组合里出现的词验证数字边界。
        """
        enforcer = FlowEnforcer()
        for msg in ["错误 1500", "1500 了", "1500 行代码", "状态码 2500", "2500"]:
            bf = _find_bugfix(enforcer.scan(msg))
            assert bf is None, f"should NOT trigger bug-fix-flow for {msg!r}"

    def test_500_lines_of_code_does_not_select_backend(self):
        """「修复这 500 行代码」经「修复」触发骨架，但不因 500 误选 backend 清单。"""
        enforcer = FlowEnforcer()
        matches = enforcer.scan("修复一下这 500 行代码")
        bf = _find_bugfix(matches)
        assert bf is not None            # 修复 触发骨架
        assert bf.companion_skills == []  # 500 行代码 不再是 backend 领域词

    def test_main_rule_keeps_bare_error_words(self):
        """主规则保留原有裸 报错/异常/故障 宽泛词（不带 500 也触发）。"""
        enforcer = FlowEnforcer()
        for msg in ["页面报错", "运行异常", "系统故障"]:
            bf = _find_bugfix(enforcer.scan(msg))
            assert bf is not None, f"bare word should still trigger for {msg!r}"
