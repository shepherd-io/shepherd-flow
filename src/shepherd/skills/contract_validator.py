"""ContractValidator — validates shepherd_category + contract fields on all skills.

Part of the Skill-Flow Contract Framework v1.1.
Runs at startup (SkillLoader.discover() calls validate_all()).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# ── Data types ────────────────────────────────────────

VALID_CATEGORIES = frozenset({"knowledge", "capability", "process", "meta"})


# ── Contract dataclasses (v1.2: 三层契约落地) ─────

@dataclass
class KnowledgeContract:
    """知识型技能契约：注入为参考上下文，触发词匹配。

    字段:
        triggers: 触发词列表（中文关键词）
        injection_zone: 注入分区（'reference' 固定）
        priority: 裁剪优先级（1=最先被移除，5=最后被移除）
    """
    triggers: list[str] = field(default_factory=list)
    injection_zone: str = "reference"
    priority: int = 1


@dataclass
class CapabilityContract:
    """能力型技能契约：注入为增强提示，工具组合建议。

    字段:
        triggers: 触发词列表
        injection_zone: 注入分区（'enhancement' 固定）
        tool_suggestions: 推荐的工具组合
        priority: 裁剪优先级
    """
    triggers: list[str] = field(default_factory=list)
    injection_zone: str = "enhancement"
    tool_suggestions: list[str] = field(default_factory=list)
    priority: int = 2


@dataclass
class ProcessContract:
    """流程型技能契约：引擎驱动，步骤执行 + checkpoint。

    字段:
        template: 流程模板名称
        version: 模板版本
        min_steps: 最低步数门槛
        edit_permission: 编辑权限（direct/reviewed/manual）
        tools_required: 必需工具列表
        estimated_duration: 预估执行时间
    """
    template: str = ""
    version: str = "0.0.0"
    min_steps: int = 4
    edit_permission: str = "reviewed"
    tools_required: list[str] = field(default_factory=list)
    estimated_duration: str = ""


@dataclass
class SkillUsageTracker:
    """D4 学习闭环：追踪技能使用次数，3次后触发自动创建。

    字段:
        skill_name: 技能名称
        execution_count: 累计执行次数
        last_executed_at: 最近执行时间
        session_ids: 最近3个执行会话ID
        auto_create_candidate: 是否已触发自动创建
    """
    skill_name: str
    execution_count: int = 0
    last_executed_at: str = ""
    session_ids: list[str] = field(default_factory=list)
    auto_create_candidate: bool = False

    def should_auto_create(self, threshold: int = 3) -> bool:
        """达到阈值且尚未触发自动创建。"""
        return self.execution_count >= threshold and not self.auto_create_candidate


@dataclass
class ValidationIssue:
    """A single validation finding."""

    level: str           # "error" | "warning"
    skill_name: str = ""
    message: str = ""

    def __str__(self) -> str:
        prefix = "🔴" if self.level == "error" else "🟡"
        return f"{prefix} [{self.skill_name}] {self.message}"


@dataclass
class ValidationReport:
    """Result of validating all skills."""

    skills_checked: int = 0
    errors: list[ValidationIssue] = field(default_factory=list)
    warnings: list[ValidationIssue] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return len(self.errors) == 0

    def summary(self) -> str:
        return (
            f"技能契约校验 · Contract check: "
            f"{self.skills_checked} checked, "
            f"{len(self.errors)} errors, "
            f"{len(self.warnings)} warnings"
        )


# ── ContractValidator ─────────────────────────────────

class ContractValidator:
    """Validate shepherd_category + contract fields for all skill types.

    Usage::

        validator = ContractValidator(contract_mode="strict")
        report = validator.validate_all(skills_dir, process_validator)
    """

    def __init__(self, contract_mode: str = "strict"):
        """
        Args:
            contract_mode: 'strict' — missing shepherd_category → error
                           'lenient' — missing → default 'knowledge' + warning
        """
        self.contract_mode = contract_mode

    def validate_all(
        self,
        skills_dir: str | Path,
        flow_validator: "FlowSkillValidator | None" = None,
    ) -> ValidationReport:
        """Scan all SKILL.md files under *skills_dir* and validate.

        Process-type skills are delegated to *flow_validator*.
        """
        report = ValidationReport()
        root = Path(skills_dir)
        if not root.is_dir():
            return report

        # Skip _archived rollback dirs — retired copies are not live skills.
        from .loader import _iter_skill_mds

        for skill_md in _iter_skill_mds(root):
            report.skills_checked += 1
            issues = self.validate_one(skill_md, flow_validator)
            for issue in issues:
                if issue.level == "error":
                    report.errors.append(issue)
                else:
                    report.warnings.append(issue)

        return report

    def validate_one(
        self,
        skill_path: Path,
        flow_validator: "FlowSkillValidator | None" = None,
    ) -> list[ValidationIssue]:
        """Validate a single SKILL.md file."""
        issues: list[ValidationIssue] = []
        skill_name = skill_path.parent.name

        # Read frontmatter
        raw = skill_path.read_text(encoding="utf-8")
        fm = self._parse_frontmatter(raw)
        category = fm.get("shepherd_category", "") if fm else ""

        # ── Rule 1: shepherd_category required ─────────
        if not category:
            if self.contract_mode == "strict":
                issues.append(ValidationIssue(
                    level="error",
                    skill_name=skill_name,
                    message="缺少 shepherd_category · missing shepherd_category — 拒绝加载",
                ))
                return issues
            else:
                issues.append(ValidationIssue(
                    level="warning",
                    skill_name=skill_name,
                    message="缺少 shepherd_category · missing, defaulting to knowledge",
                ))
                category = "knowledge"

        # ── Rule 2: valid enum ──────────────────────────
        if category not in VALID_CATEGORIES:
            issues.append(ValidationIssue(
                level="error",
                skill_name=skill_name,
                message=f"shepherd_category='{category}' 不合法 · invalid, must be one of {sorted(VALID_CATEGORIES)}",
            ))
            return issues

        # ── Rule 3: type-specific contract ──────────────
        issues.extend(self._check_contract(skill_name, fm, category))

        # ── Rule 4: delegate process to FlowSkillValidator ──
        if category == "process" and flow_validator:
            issues.extend(flow_validator.validate_one(skill_path, fm))

        return issues

    def _check_contract(
        self,
        skill_name: str,
        fm: dict[str, Any],
        category: str,
    ) -> list[ValidationIssue]:
        """Check type-specific contract fields."""
        issues: list[ValidationIssue] = []

        if category == "knowledge":
            if fm.get("knowledge_contract") is None:
                issues.append(ValidationIssue(
                    level="warning",
                    skill_name=skill_name,
                    message="知识型技能缺少 knowledge_contract · missing knowledge_contract",
                ))

        elif category == "capability":
            if fm.get("capability_contract") is None:
                issues.append(ValidationIssue(
                    level="warning",
                    skill_name=skill_name,
                    message="能力型技能缺少 capability_contract · missing capability_contract",
                ))

        elif category == "process":
            if fm.get("process_contract") is None:
                issues.append(ValidationIssue(
                    level="error",
                    skill_name=skill_name,
                    message="流程型技能缺少 process_contract · missing process_contract",
                ))

        return issues

    @staticmethod
    def _parse_frontmatter(raw: str) -> dict[str, Any]:
        """Extract YAML frontmatter from SKILL.md content.

        Also checks metadata.shepherd_category as a v2.x fallback:
        if top-level shepherd_category is missing but metadata has it,
        it's promoted to the top level for validation purposes.
        """
        if not raw.startswith("---"):
            return {}
        parts = raw.split("---", 2)
        if len(parts) < 3:
            return {}
        try:
            import yaml
            fm = yaml.safe_load(parts[1].strip())
            if not isinstance(fm, dict):
                return {}
            # v2.x fallback: metadata.shepherd_category → top-level
            if not fm.get("shepherd_category"):
                meta = fm.get("metadata", {})
                if isinstance(meta, dict) and meta.get("shepherd_category"):
                    fm["shepherd_category"] = meta["shepherd_category"]
            return fm
        except Exception:
            return {}
