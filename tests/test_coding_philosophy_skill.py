"""写码哲学技能 + 查重护栏接线测试 · Coding-philosophy skill & guardrail wiring tests.

设计文档 · Design: docs/design/coding-flow.md
  - §2.2 触发机制（双通道：description 触发条件 + coding-flow Step 1 浓缩提示语）
  - §2.3 技能内容（四层蒸馏法）
  - §四 coding-flow 唯一改动（Step 1 动作行开头加提示语，骨架零变化）
  - §3.4 code-review-flow 加重复检查项

覆盖 · Coverage:
  - coding-philosophy frontmatter：name/shepherd_category/description 触发条件/capability_contract
  - 新技能无内部信息（开源合规）
  - coding-flow Step 1 动作含触发提示语 + 原有提问动作保留（模板解析路径）
  - coding-flow 结构零变化：仍 5 步、min_steps=5、checkpoint 完整
  - Flow Enforcer 注入路径（build_flow_instruction）产物含提示语
  - code-review-flow Step 4 含「该复用的有没有复用」查重项
"""

from __future__ import annotations

from pathlib import Path

from shepherd.gateway.flow_enforcer import build_flow_instruction
from shepherd.paths import get_framework_root
from shepherd.process.template import parse_template_from_skill_md

ROOT = Path(get_framework_root())
SKILLS = ROOT / "src" / "shepherd" / "skills"

CODING_PHILOSOPHY = SKILLS / "coding-philosophy" / "SKILL.md"
CODING_FLOW = SKILLS / "coding-flow" / "SKILL.md"
CODE_REVIEW_FLOW = SKILLS / "code-review-flow" / "SKILL.md"

# 内部信息红线（开源合规）：不得出现在新技能/生成器里
# NOTE: 使用通用示例标识而非真实内部名——仓库开源后所有字符串都公开可见。
_INTERNAL_MARKERS = [
    "internal-agent-alpha",
    "internal-agent-beta",
    "internal-agent-gamma",
    "internal-identity-name",
    "internal-team-brand",
    "internal-user-prefix_",
    "internal-abs-path-home",
    "internal-task-id",
]


def _frontmatter(path: Path) -> dict:
    import yaml
    content = path.read_text(encoding="utf-8")
    parts = content.split("---", 2)
    assert len(parts) >= 3, f"missing frontmatter in {path}"
    fm = yaml.safe_load(parts[1])
    assert isinstance(fm, dict)
    return fm


# ── coding-philosophy 技能本体 ────────────────────────────────────────

class TestCodingPhilosophySkill:
    def test_frontmatter_identity(self):
        fm = _frontmatter(CODING_PHILOSOPHY)
        assert fm["name"] == "coding-philosophy"
        assert fm["shepherd_category"] == "capability"
        assert "capability_contract" in fm

    def test_description_has_trigger_conditions(self):
        """双通道触发之一：description 在技能索引中每轮可见，须写清触发条件。"""
        fm = _frontmatter(CODING_PHILOSOPHY)
        desc = fm["description"]
        assert "coding-flow" in desc
        assert "等价实现" in desc          # Step 1 提示「可能已有等价实现」→ 加载
        assert "新增函数/模块/工具" in desc or "新增" in desc
        assert "决策树" in desc
        assert "复用优先" in desc or "基准测试" in desc

    def test_no_internal_info(self):
        text = CODING_PHILOSOPHY.read_text(encoding="utf-8")
        for marker in _INTERNAL_MARKERS:
            assert marker not in text, f"internal marker leaked: {marker}"

    def test_four_layers_present(self):
        """四层蒸馏法结构：元原则/决策树/动作习惯/仲裁机制/违规红线。"""
        text = CODING_PHILOSOPHY.read_text(encoding="utf-8")
        assert "元原则" in text
        assert "最小惊讶原则" in text
        assert "决策树" in text
        assert "业务交付" in text
        assert "动作习惯" in text
        assert "仲裁机制" in text
        assert "违规红线" in text


# ── coding-flow 触发接线 ──────────────────────────────────────────────

class TestCodingFlowWiring:
    def test_step1_action_contains_trigger_prompt(self):
        """模板解析路径：Step 1 动作（注入文本的事实源）含浓缩提示语。"""
        tpl = parse_template_from_skill_md(str(CODING_FLOW))
        step1 = tpl.steps[0]
        assert "写码哲学触发规则" in step1.action
        assert "coding-philosophy" in step1.action
        assert "复用还是新增" in step1.action
        # 原有动作文本仍在（提示语是前置，不是替换）
        assert "在回复中向用户提问需求" in step1.action
        assert "search_files" in step1.action

    def test_flow_instruction_injection_contains_prompt(self):
        """Flow Enforcer 注入路径：模型实际收到的指令含提示语。"""
        instruction = build_flow_instruction("coding-flow", workspace_path="")
        assert "写码哲学触发规则" in instruction
        assert "coding-philosophy" in instruction

    def test_structural_zero_change(self):
        """骨架零变化：仍 5 步、min_steps=5、Step 1 检查点存在。"""
        tpl = parse_template_from_skill_md(str(CODING_FLOW))
        assert len(tpl.steps) == 5
        fm = _frontmatter(CODING_FLOW)
        assert fm["process_contract"]["min_steps"] == 5
        assert tpl.steps[0].checkpoint is not None  # 检查点未被破坏


# ── inventory 代码地图注入（护栏一 · §3.1.4 注入点）────────────────────

class TestInventoryInjection:
    def test_coding_flow_instruction_contains_code_map(self):
        """coding-flow 触发时 inventory 摘要随流程指令注入（不靠模型自觉 cat）。"""
        instruction = build_flow_instruction("coding-flow", workspace_path="")
        assert "代码地图" in instruction
        assert "Code Inventory" in instruction
        # 模块清单摘要：至少能定位 gateway / context / tools 三个关键模块
        assert "- gateway —" in instruction
        assert "- context —" in instruction
        assert "- tools —" in instruction
        # 原有流程步骤仍在（注入是前置拼接，不是替换）
        assert "写码哲学触发规则" in instruction
        assert "### Step step1:" in instruction

    def test_coding_flow_code_map_live_has_no_stale_marker(self):
        """注入的是实时现算摘要：头部不出现 git/hash/时间戳等快照标识。"""
        instruction = build_flow_instruction("coding-flow", workspace_path="")
        assert "git:" not in instruction
        assert "生成时间" not in instruction

    def test_non_coding_flows_have_no_code_map(self):
        """代码地图只随 coding-flow 注入（框架开发场景），不污染其他流程。"""
        for flow in ("ops-flow", "bug-fix-flow", "create-flow"):
            instruction = build_flow_instruction(flow, workspace_path="")
            assert "代码地图" not in instruction, f"{flow} 不应注入代码地图"
            assert "Code Inventory" not in instruction

    def test_no_identity_leak_in_code_map(self):
        """注入文本守身份红线：无羊名/内部代号。

        注：footer 会含运行时框架根绝对路径（与 build_flow_instruction 注入
        workspace_path 同理，属部署环境信息，非代码仓库硬编码的身份泄露）。
        """
        identity_markers = [m for m in _INTERNAL_MARKERS if m != "internal-abs-path-home"]
        instruction = build_flow_instruction("coding-flow", workspace_path="")
        for marker in identity_markers:
            assert marker not in instruction, f"identity marker leaked: {marker}"

class TestCodeReviewDedupItem:
    def test_step4_action_contains_reuse_check(self):
        tpl = parse_template_from_skill_md(str(CODE_REVIEW_FLOW))
        step4 = tpl.steps[3]
        assert "该复用的有没有复用" in step4.action
        assert "search_files" in step4.action

    def test_focus_area_mentions_duplicate_detection(self):
        text = CODE_REVIEW_FLOW.read_text(encoding="utf-8")
        assert "重复实现" in text
        assert "语义级查重" in text
