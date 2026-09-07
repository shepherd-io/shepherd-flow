"""Flow triggers 自声明引擎测试 — scanner / priority / validator / 派生投影。

L1/L2 规格：

验收对照：
- [x] 新增测试 flow（只写 SKILL.md + triggers，不碰代码）→ 能触发（test_frontmatter_trigger_hits）
- [x] 现有 14+ flow 触发词回归（test_flow_enforcer_triggers / domain / create_ops 全绿）
- [x] AUTO_STORY_FLOWS / FLOW_SELECTOR_OPTIONS 派生一致（test_derived_projections_follow_frontmatter）
- [x] 校验器能拦住非法 pattern / priority 冲突（TestTriggerValidator）
"""

from __future__ import annotations

from pathlib import Path

import pytest

from shepherd.gateway.flow_enforcer import Action, FlowEnforcer
from shepherd.skills.flow_scanner import FlowScanner, TriggerValidator
from shepherd.paths import get_skills_dir

L1_SKILLS = get_skills_dir()


# ── 临时技能构造 · Temp skill factories ──────────────────────────────

def _write_skill(skills_root: Path, name: str, extra_frontmatter: str, body: str = "正文 body\n") -> Path:
    """写一个最小合法技能（name/description 齐全）。"""
    skill_dir = skills_root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    fm = (
        "---\n"
        f"name: {name}\n"
        "description: 临时测试技能 — temp test skill for flow trigger self-declaration\n"
        "shepherd_category: process\n"
        f"{extra_frontmatter}\n"
        "---\n\n"
    )
    (skill_dir / "SKILL.md").write_text(fm + body, encoding="utf-8")
    return skill_dir


def _write_test_flow(
    skills_root: Path,
    name: str,
    patterns: list[str],
    *,
    priority: int = 10,
    auto_story: bool | None = None,
    trigger_id: str = "main",
) -> Path:
    auto_line = "" if auto_story is None else f"  auto_story: {str(auto_story).lower()}\n"
    patterns_yaml = "\n".join(f"        - \"{p}\"" for p in patterns)
    fm = (
        "process_contract:\n"
        "  generates_flow:\n"
        f"    template: {name}\n"
        "    version: \"1.0.0\"\n"
        f"{auto_line}"
        "  triggers:\n"
        f"    - id: {trigger_id}\n"
        "      patterns:\n"
        f"{patterns_yaml}\n"
        f"      priority: {priority}\n"
        "      domains: [test]\n"
    )
    return _write_skill(skills_root, name, fm)


@pytest.fixture
def skills_root(tmp_path) -> Path:
    """临时技能根（模拟 L2 用户技能目录）。"""
    return tmp_path / "skills"


@pytest.fixture
def scanner_for(skills_root: Path):
    """返回绑定了临时技能根的 FlowScanner 工厂（L2 临时在前 + L1 内置）。"""

    def _make():
        return FlowScanner(skill_dirs=[str(skills_root), L1_SKILLS])

    return _make


# ── 扫描器层 · 只写 SKILL.md + triggers → 能触发 ────────────────────

class TestFrontmatterTriggerScan:
    def test_scanner_discovers_frontmatter_trigger(self, skills_root, scanner_for):
        """扫描器从 frontmatter 读出 pattern/priority/domains/auto_story。"""
        _write_test_flow(skills_root, "hello-flow", ["量子泡茶机|茶博士"], priority=42, auto_story=False)
        report = scanner_for().scan()
        rules = [r for r in report.rules if r.skill == "hello-flow"]
        assert len(rules) == 1
        assert rules[0].patterns == ["量子泡茶机|茶博士"]
        assert rules[0].priority == 42
        assert rules[0].auto_story is False
        assert rules[0].domains == ["test"]

    def test_frontmatter_trigger_hits_without_code_change(self, skills_root):
        """验收：只写 SKILL.md + triggers → 新 flow 直接可触发（不碰引擎代码）。"""
        _write_test_flow(skills_root, "hello-flow", ["量子泡茶机|茶博士"], auto_story=False)
        enforcer = FlowEnforcer(skill_dirs=[str(skills_root), L1_SKILLS])
        matches = [m for m in enforcer.scan("我想买一台量子泡茶机") if m.rule.action == Action.RUN_FLOW]
        assert [m.rule.target for m in matches] == ["hello-flow"]

    def test_auto_story_default_true_when_omitted(self, skills_root):
        """：auto_story 未声明 → 默认 true。"""
        _write_test_flow(skills_root, "tea-flow", ["茶博士"], auto_story=None)
        enforcer = FlowEnforcer(skill_dirs=[str(skills_root), L1_SKILLS])
        assert "tea-flow" in enforcer.auto_story_flows

    def test_auto_story_false_excluded_from_story_flows(self, skills_root):
        """auto_story: false → 不进 AUTO_STORY 投影。"""
        _write_test_flow(skills_root, "tool-flow", ["一键清理"], auto_story=False)
        enforcer = FlowEnforcer(skill_dirs=[str(skills_root), L1_SKILLS])
        assert "tool-flow" not in enforcer.auto_story_flows

    def test_multiple_trigger_groups_dedupe_single_match(self, skills_root):
        """同一 flow 多 trigger 组都命中 → 只返回一条（高 priority 组），不自造多命中。"""
        fm = (
            "process_contract:\n"
            "  generates_flow:\n"
            "    template: space-flow\n"
            "    version: \"1.0.0\"\n"
            "  triggers:\n"
            "    - id: low\n"
            "      patterns:\n"
            "        - \"星舰\"\n"
            "      priority: 30\n"
            "    - id: high\n"
            "      patterns:\n"
            "        - \"曲率引擎\"\n"
            "      priority: 50\n"
        )
        _write_skill(skills_root, "space-flow", fm)
        enforcer = FlowEnforcer(skill_dirs=[str(skills_root), L1_SKILLS])
        matches = [m for m in enforcer.scan("曲率引擎驱动星舰") if m.rule.action == Action.RUN_FLOW]
        assert len(matches) == 1
        assert matches[0].rule.target == "space-flow"
        assert matches[0].rule.priority == 50

    def test_frontmatter_overrides_legacy_same_target(self, skills_root):
        """同 target frontmatter 声明 → 覆盖内置回退表规则（过渡期去重语义）。"""
        _write_test_flow(skills_root, "coding-flow", ["宇宙飞船制造计划"], priority=95)
        enforcer = FlowEnforcer(skill_dirs=[str(skills_root), L1_SKILLS])
        # frontmatter 的 coding-flow 只认专属词——旧宽泛词不再命中（legacy 已让位）
        assert "coding-flow" not in [m.rule.target for m in enforcer.scan("写一个 Python 脚本")]
        # 专属词命中 → 该 target 规则来自 frontmatter
        hits = [m for m in enforcer.scan("执行宇宙飞船制造计划") if m.rule.action == Action.RUN_FLOW]
        assert [m.rule.target for m in hits] == ["coding-flow"]
        assert hits[0].rule.source == "frontmatter"

    def test_legacy_unchanged_when_no_frontmatter(self):
        """无 frontmatter 声明时回退表照常工作（14+ flow 回归由其他测试覆盖）。"""
        enforcer = FlowEnforcer()
        targets = {r.target for r in enforcer.rules}
        assert len(targets) >= 14
        assert "coding-flow" in targets and "bug-fix-flow" in targets


# ── 派生投影 · Derived projections follow frontmatter（无手工同步）──

class TestDerivedProjectionsFollowFrontmatter:
    def test_auto_story_and_selector_derived_from_rules(self, skills_root):
        """新声明 flow 自动进入 AUTO_STORY/selector 投影；工具型（auto_story=false）不进。"""
        _write_test_flow(skills_root, "galaxy-flow", ["银河系漫游指南"], priority=80)
        _write_test_flow(skills_root, "wipe-flow", ["清扫行星"], priority=9, auto_story=False)
        enforcer = FlowEnforcer(skill_dirs=[str(skills_root), L1_SKILLS])
        assert "galaxy-flow" in enforcer.auto_story_flows
        assert "wipe-flow" not in enforcer.auto_story_flows
        opts = enforcer.build_flow_selector_options()
        assert "galaxy-flow" in opts
        assert "wipe-flow" not in opts

    def test_legacy_tool_flows_excluded_from_selector(self):
        """内置工具型 RUN_FLOW 不进 selector；分析型 architecture-review 保留。"""
        enforcer = FlowEnforcer(skill_dirs=[L1_SKILLS])
        opts = enforcer.build_flow_selector_options()
        for tool in ["shared-memory-write-flow", "create-feishu-doc-flow", "code-review-flow"]:
            assert tool not in opts, f"{tool} should not be offered as story flow"
        assert "architecture-review-flow" in opts
        # 7 个主流程都在
        for flow in [
            "coding-flow", "ops-flow", "create-flow", "prototype-flow",
            "architecture-review-flow", "test-flow", "bug-fix-flow",
        ]:
            assert flow in opts

    def test_auto_story_set_from_frontmatter(self):
        """frontmatter 声明的流程型 AUTO_STORY 集合 = 8 个流程型 flow（含 create/migrate-agent）。

        存量 flow 从 _RULES 迁入 frontmatter；create-agent-flow /
        migrate-agent-flow 拆分后补声明 triggers（auto_story=True，长流程需 Story 跟踪）。
        工具型 RUN_FLOW（auto_story=false）与 INJECT_SKILL 不进集合。
        """
        enforcer = FlowEnforcer(skill_dirs=[L1_SKILLS])
        assert enforcer.auto_story_flows == frozenset({
            "coding-flow", "ops-flow", "create-flow",
            "bug-fix-flow", "test-flow", "prototype-flow",
            "create-agent-flow", "migrate-agent-flow",
        })


# ── 校验器 · Validator guards illegal pattern / priority conflicts ──

class TestTriggerValidator:
    def test_invalid_regex_rejected(self, skills_root, scanner_for):
        """非法正则 → error 且该 flow 不触发（不阻塞其他）。"""
        fm = (
            "process_contract:\n"
            "  generates_flow:\n"
            "    template: broken-flow\n"
            "    version: \"1.0.0\"\n"
            "  triggers:\n"
            "    - id: main\n"
            "      patterns:\n"
            "        - \"(未闭合\"\n"
            "      priority: 10\n"
        )
        _write_skill(skills_root, "broken-flow", fm)
        report = scanner_for().scan()
        assert any("invalid regex" in i.message for i in report.errors)
        assert all(r.skill != "broken-flow" for r in report.rules)

    def test_priority_out_of_range_rejected(self, skills_root, scanner_for):
        fm = (
            "process_contract:\n"
            "  generates_flow:\n"
            "    template: hot-flow\n"
            "    version: \"1.0.0\"\n"
            "  triggers:\n"
            "    - id: main\n"
            "      patterns:\n"
            "        - \"热力学\"\n"
            "      priority: 1000\n"
        )
        _write_skill(skills_root, "hot-flow", fm)
        report = scanner_for().scan()
        assert any("越界" in i.message for i in report.errors)
        assert all(r.skill != "hot-flow" for r in report.rules)

    def test_non_int_priority_rejected(self, skills_root, scanner_for):
        fm = (
            "process_contract:\n"
            "  generates_flow:\n"
            "    template: weird-flow\n"
            "    version: \"1.0.0\"\n"
            "  triggers:\n"
            "    - id: main\n"
            "      patterns:\n"
            "        - \"怪东西\"\n"
            "      priority: high\n"
        )
        _write_skill(skills_root, "weird-flow", fm)
        report = scanner_for().scan()
        assert any("priority 必须是整数" in i.message for i in report.errors)
        assert all(r.skill != "weird-flow" for r in report.rules)

    def test_duplicate_trigger_id_rejected(self, skills_root, scanner_for):
        """同技能重复 trigger id → error。"""
        fm = (
            "process_contract:\n"
            "  generates_flow:\n"
            "    template: dup-flow\n"
            "    version: \"1.0.0\"\n"
            "  triggers:\n"
            "    - id: main\n"
            "      patterns:\n"
            "        - \"第一组\"\n"
            "      priority: 10\n"
            "    - id: main\n"
            "      patterns:\n"
            "        - \"第二组\"\n"
            "      priority: 20\n"
        )
        _write_skill(skills_root, "dup-flow", fm)
        report = scanner_for().scan()
        assert any("trigger id 重复" in i.message for i in report.errors)

    def test_cross_skill_same_priority_conflict_warns(self, skills_root, scanner_for):
        """跨技能同 priority 相同 pattern → warning（冲突提示不阻塞）。"""
        _write_test_flow(skills_root, "flow-a", ["同样的词"], priority=10)
        _write_test_flow(skills_root, "flow-b", ["同样的词"], priority=10)
        report = scanner_for().scan()
        assert any("同 priority" in i.message for i in report.warnings)
        assert len(report.rules) >= 2

    def test_guardrail_duplicate_warns(self):
        """pattern 与内置护栏原样重复 → warning。"""
        legacy_pat = "代码审查|code review|review.*代码|审查.*代码|检查.*代码.*质量"
        validator = TriggerValidator(legacy_raw_patterns=[legacy_pat])
        triggers, issues = validator.validate("new-code-review", {
            "auto_story": False,
            "triggers": [{
                "id": "main",
                "patterns": [legacy_pat],
                "priority": 10,
            }],
        })
        assert triggers
        assert any("护栏规则" in i.message or "legacy guardrail" in i.message for i in issues)
