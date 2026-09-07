"""create-flow / ops-flow 实现测试。

设计文档: create-flow 标准流程
覆盖:
- create-flow SKILL.md 解析（parse_template_from_skill_md，6 步齐全）
- create-flow / ops-flow 契约校验（flow_validator + contract_validator）
- ops-flow 触发（维护类词 → ops-flow；不误触发 bug-fix/coding）
- coding-flow 去裸「做」（「做一次巡检」「做一下维护」仅 ops-flow，无双 Flow 冲突）
- create-flow 触发（新建流程词 → create-flow；不与 coding 冲突）
- 规则顺序（bug-fix < ops < create < coding）
- SelfGuard 流程模式映射（create-flow → DEVELOPMENT）
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from shepherd.process.template import parse_template_from_skill_md
from shepherd.skills.contract_validator import ContractValidator
from shepherd.skills.flow_validator import FlowSkillValidator
from shepherd.gateway.flow_enforcer import (
    Action,
    FlowEnforcer,
    build_flow_instruction,
)
from shepherd.security.self_guard import (
    FlowMode,
    determine_flow_mode,
    set_flow_mode,
    reset_flow_mode,
)

from shepherd.paths import get_skills_dir

SKILLS_DIR = Path(get_skills_dir())


def _find(matches, target: str):
    """Return the FlowMatch for a target (or None)."""
    for m in matches:
        if m.rule.target == target:
            return m
    return None


def _run_flow_targets(text: str) -> list[str]:
    enforcer = FlowEnforcer()
    return [m.rule.target for m in enforcer.scan(text) if m.rule.action == Action.RUN_FLOW]


# ── create-flow 解析 · Parse ────────────────────────────────────────

class TestCreateFlowParse:
    def test_parse_six_steps(self):
        t = parse_template_from_skill_md(str(SKILLS_DIR / "create-flow" / "SKILL.md"))
        assert t.name == "create-flow"
        assert len(t.steps) == 6

    def test_each_step_has_action_output_checkpoint(self):
        t = parse_template_from_skill_md(str(SKILLS_DIR / "create-flow" / "SKILL.md"))
        for s in t.steps:
            assert s.action, f"step {s.id} missing action"
            assert s.output, f"step {s.id} missing output"
            assert s.checkpoint and s.checkpoint.conditions, f"step {s.id} missing checkpoint"

    def test_last_step_marked_complete(self):
        content = (SKILLS_DIR / "create-flow" / "SKILL.md").read_text(encoding="utf-8")
        assert "**完成** ✅" in content

    def test_step1_contains_experiment_hint(self):
        """Step 1 含「试验提示」：建议先手动 Phase/Task 验证想法。"""
        content = (SKILLS_DIR / "create-flow" / "SKILL.md").read_text(encoding="utf-8")
        assert "story_create(entity='phase'/'task')" in content
        assert "试验" in content


# ── 契约校验 · Contract validation ───────────────────────────────────

class TestCreateFlowContract:
    def test_contract_validation_passes(self):
        cv = ContractValidator(contract_mode="strict")
        fv = FlowSkillValidator()
        report = cv.validate_all(SKILLS_DIR, flow_validator=fv)
        assert report.ok, f"contract errors: {[str(e) for e in report.errors]}"

    def test_create_flow_contract_fields_complete(self):
        """process_contract 六字段齐全。"""
        raw = (SKILLS_DIR / "create-flow" / "SKILL.md").read_text(encoding="utf-8")
        assert "generates_flow" in raw
        assert "steps_embed_mode" in raw
        assert "tools_required" in raw
        assert "min_steps" in raw
        assert "edit_permission" in raw
        assert "shepherd_category: process" in raw


# ── ops-flow 解析 + 契约 · Ops flow parse & contract ────────────────

class TestOpsFlowParse:
    def test_parse_three_steps(self):
        t = parse_template_from_skill_md(str(SKILLS_DIR / "ops-flow" / "SKILL.md"))
        assert t.name == "ops-flow"
        assert len(t.steps) == 3

    def test_each_step_has_action_checkpoint(self):
        t = parse_template_from_skill_md(str(SKILLS_DIR / "ops-flow" / "SKILL.md"))
        for s in t.steps:
            assert s.action, f"step {s.id} missing action"
            assert s.checkpoint and s.checkpoint.conditions, f"step {s.id} missing checkpoint"

    def test_last_step_marked_complete(self):
        content = (SKILLS_DIR / "ops-flow" / "SKILL.md").read_text(encoding="utf-8")
        assert "**完成** ✅" in content


# ── ops-flow 触发 · Trigger ──────────────────────────────────────────

class TestOpsFlowTrigger:
    @pytest.mark.parametrize("msg", [
        "删除废弃的 Story",
        "清理一下临时文件",
        "维护一下系统",
        "运维任务",
        "处理掉线告警",
        "批量清理旧数据",
        "批量删除废弃记录",
        "例行维护检查",
        "跑个 ops 任务",
    ])
    def test_maintenance_words_trigger_ops_flow(self, msg):
        assert _run_flow_targets(msg) == ["ops-flow"], f"wrong triggers for {msg!r}"

    @pytest.mark.parametrize("msg", [
        "删除废弃的 Story",
        "清理一下临时文件",
        "维护一下系统",
        "处理掉线告警",
    ])
    def test_ops_words_do_not_trigger_coding_or_bugfix(self, msg):
        """维护类词不误触发 coding-flow / bug-fix-flow（唯一命中 ops-flow）。"""
        targets = _run_flow_targets(msg)
        assert "coding-flow" not in targets
        assert "bug-fix-flow" not in targets
        assert targets == ["ops-flow"]

    @pytest.mark.parametrize("msg", [
        "帮我写个新功能",
        "修一下这个 bug",
        "做一个小工具",
    ])
    def test_dev_words_do_not_trigger_ops_flow(self, msg):
        """开发/bug 场景不误触发 ops-flow。"""
        assert "ops-flow" not in _run_flow_targets(msg)


# ── ops-flow 触发补全 · Expanded trigger ─────────
# 用户确认清单 5 类：清理 / 掉线服务 / 告警日志 / 磁盘 / 例行维护
# 验收：每个运维场景 RUN_FLOW 命中恰好 1 个（无多 Flow 冲突）

class TestOpsFlowExpandedTrigger:
    @pytest.mark.parametrize("msg", [
        "删除废弃的 Story",        # 清理类
        "处理一下掉线问题",        # 间隔词修复：处理.*掉线（处理一下掉线）
        "检查一下服务状态",        # 服务.*状态
        "磁盘空间不足了",          # 磁盘 / 空间不足
        "帮我清理一下遗留数据",    # 清理.*遗留
        "网关掉线了",              # 网关.*掉线
        "查看日志",                # 查看.*日志
        "告警了",                  # 告警
        "巡检一下系统",            # 巡检（architecture-review-flow 已让位，无双触发）
        "备份数据库",              # 备份
        "归档旧文档",              # 归档
        "处理掉线告警",            # 兼容原连续词
    ])
    def test_expanded_scenarios_single_run_flow(self, msg):
        """每个运维场景 RUN_FLOW 命中恰好 1 个且为 ops-flow（无冲突）。"""
        assert _run_flow_targets(msg) == ["ops-flow"], f"conflict for {msg!r}"

    @pytest.mark.parametrize("msg", [
        "修复这个接口 500",
        "开发一个功能",
        "创建 Story",
        "create story",
        "检查一下代码",
    ])
    def test_boundary_no_ops_flow(self, msg):
        """边界：裸「检查」「修复」「开发」「创建」不误触发 ops-flow。"""
        assert "ops-flow" not in _run_flow_targets(msg)

    def test_create_story_no_run_flow(self):
        """「创建 Story」→ 仅 shepherd-story 注入，无 RUN_FLOW（coding-flow 前瞻让位）。"""
        enforcer = FlowEnforcer()
        matches = enforcer.scan("创建 Story")
        runflows = [m.rule.target for m in matches if m.rule.action == Action.RUN_FLOW]
        injects = [m.rule.target for m in matches if m.rule.action == Action.INJECT_SKILL]
        assert runflows == []
        assert "shepherd-story" in injects

    def test_fix_interface_500_keeps_backend_checklist(self):
        """对照组：修复接口 500 → 仅 bug-fix-flow + backend checklist（ops 不抢）。"""
        enforcer = FlowEnforcer()
        matches = enforcer.scan("修复这个接口 500")
        targets = [m.rule.target for m in matches if m.rule.action == Action.RUN_FLOW]
        assert targets == ["bug-fix-flow"]
        bf = next(m for m in matches if m.rule.target == "bug-fix-flow")
        assert bf.companion_skills == ["backend-debug-checklist"]

    def test_check_code_no_flow(self):
        """「检查一下代码」→ 不触发任何 RUN_FLOW（裸「检查」不加）。"""
        assert _run_flow_targets("检查一下代码") == []


# ── coding-flow 去裸「做」· No bare 做 in coding-flow ──
# 「做」太泛：「做一次巡检」「做一下维护」「做什么」会同时命中 coding-flow（裸做）+
# ops-flow → 双 RUN_FLOW 冲突。去掉裸「做」，保留「做一个/写一个」具体模式。

class TestCodingFlowNoBareZuo:
    @pytest.mark.parametrize("msg", [
        "做一次巡检",   # 巡检 → ops-flow
        "做一下维护",   # 维护 → ops-flow
        "做什么",       # 无运维/开发词 → 不触发
    ])
    def test_bare_zuo_no_coding_conflict(self, msg):
        """「做X」非开发场景：RUN_FLOW 命中恰好 1 个（做一次巡检/做一下维护 → ops-flow），
        绝不命中 coding-flow（无双 Flow 冲突）。"""
        targets = _run_flow_targets(msg)
        assert "coding-flow" not in targets, f"bare 做 still hits coding-flow for {msg!r}"
        assert len(targets) <= 1, f"multi RUN_FLOW conflict for {msg!r}: {targets}"

    @pytest.mark.parametrize("msg", [
        "做一次巡检",
        "做一下维护",
    ])
    def test_ops_scenarios_single_run_flow(self, msg):
        """「做一次巡检」「做一下维护」→ 仅 ops-flow（RUN_FLOW 命中数 = 1，无冲突）。"""
        assert _run_flow_targets(msg) == ["ops-flow"], f"conflict for {msg!r}"

    @pytest.mark.parametrize("msg", [
        "做一个网站",     # 做一个 → coding-flow
        "开发一个功能",   # 开发 → coding-flow
        "做一个小工具",   # 做一个 → coding-flow
        "写一个脚本",     # 写一个 → coding-flow
    ])
    def test_concrete_patterns_still_trigger_coding(self, msg):
        """「做一个/写一个/开发」具体模式 → coding-flow 仍触发。"""
        assert _run_flow_targets(msg) == ["coding-flow"], f"wrong triggers for {msg!r}"


# ── create-flow 触发 · Trigger ───────────────────────────────────────

class TestCreateFlowTrigger:
    @pytest.mark.parametrize("msg", [
        "新建一个流程",
        "新建流程",
        "新建一个 flow",
        "新流程模板",
        "流程固化",
        "固化这个流程",
        "new-flow",
        "添加一个流程",
        "注册新流程",
    ])
    def test_new_flow_words_trigger_create_flow(self, msg):
        assert _run_flow_targets(msg) == ["create-flow"], f"wrong triggers for {msg!r}"

    @pytest.mark.parametrize("msg", [
        "新建一个流程",
        "流程固化",
        "new-flow",
        "新建一个 flow",
    ])
    def test_create_flow_words_do_not_trigger_coding(self, msg):
        """create-flow 专属词不误触发 coding-flow（避免多命中反问）。"""
        targets = _run_flow_targets(msg)
        assert "coding-flow" not in targets
        assert targets == ["create-flow"]

    @pytest.mark.parametrize("msg", [
        "创建一个新功能",   # 创建 → coding-flow
        "写代码实现需求",   # 写代码 → coding-flow
        "帮我做个小工具",   # 做 → coding-flow
    ])
    def test_coding_words_do_not_trigger_create_flow(self, msg):
        """纯 coding 场景不误触发 create-flow。"""
        assert "create-flow" not in _run_flow_targets(msg)


# ── 规则顺序 · Rule order（priority 语义）─────────────────────────────
# 规则顺序 = priority 数值（越大越先匹配），替代旧数组顺序（design ）。
# 核心内置 flow 90-100 / 一般 10-20 / 第三方 <10。

class TestRuleOrder:
    def _targets(self):
        enforcer = FlowEnforcer()
        return [r.target for r in enforcer.rules]

    def test_rules_sorted_by_priority_desc(self):
        """enforcer.rules 按 priority 降序（同 priority 保持定义序）。"""
        enforcer = FlowEnforcer()
        prios = [r.priority for r in enforcer.rules]
        assert prios == sorted(prios, reverse=True)

    def test_core_flows_precede_general_flows(self):
        """核心（test/bug-fix/ops/coding/prototype）在一般档（create/tools）之前。"""
        order = self._targets()
        core = ["test-flow", "bug-fix-flow", "ops-flow", "coding-flow", "prototype-flow"]
        core_max = max(order.index(f) for f in core)
        for general in ["create-flow", "shared-memory-write-flow", "code-review-flow"]:
            assert order.index(general) > core_max, (
                f"general flow {general} should rank below core flows"
            )

    def test_bugfix_ops_coding_keep_precedence(self):
        """bug-fix-flow 在 ops-flow 前，ops-flow 在 coding-flow 前（语义不变）。"""
        order = self._targets()
        assert order.index("bug-fix-flow") < order.index("ops-flow")
        assert order.index("ops-flow") < order.index("coding-flow")


# ── 指令加载 · Instruction building ──────────────────────────────────

class TestInstructionBuilding:
    def test_ops_flow_instruction_loaded_from_skill_md(self):
        instr = build_flow_instruction("ops-flow")
        assert "ProcessEngine" in instr
        assert "Step step1" in instr
        assert "Step step3" in instr

    def test_create_flow_instruction_loaded_from_skill_md(self):
        instr = build_flow_instruction("create-flow")
        assert "ProcessEngine" in instr
        assert "Step step1" in instr
        assert "Step step6" in instr


# ── SelfGuard 流程模式 · Flow mode mapping ───────────────────────────

class TestFlowModeMapping:
    def teardown_method(self):
        reset_flow_mode()
        os.environ.pop("SHEPHERD_FLOW_MODE", None)

    def test_coding_flow_maps_development(self):
        assert determine_flow_mode(["coding-flow"]) == FlowMode.DEVELOPMENT

    def test_create_flow_maps_development(self):
        """create-flow 需写框架 src（技能 + 触发注册）→ DEVELOPMENT。"""
        assert determine_flow_mode(["create-flow"]) == FlowMode.DEVELOPMENT

    def test_ops_flow_maps_business(self):
        """ops-flow 是维护操作 → BUSINESS（改框架代码直接拒绝）。"""
        assert determine_flow_mode(["ops-flow"]) == FlowMode.BUSINESS

    def test_bugfix_maps_business(self):
        assert determine_flow_mode(["bug-fix-flow"]) == FlowMode.BUSINESS
