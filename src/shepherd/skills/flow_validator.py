"""FlowSkillValidator — validates process-type skills' step structure.

Part of the Skill-Flow Contract Framework v1.1.
Validates:
  - PROCESS_STEPS markers exist
  - Step count meets min_steps
  - Each step has action + checkpoint
  - Input/output references are valid
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .contract_validator import ValidationIssue


PROCESS_BEGIN = "<!-- PROCESS_STEPS_BEGIN -->"
PROCESS_END = "<!-- PROCESS_STEPS_END -->"


class FlowSkillValidator:
    """Validates process (流程型) skills' embedded step structure.

    Usage::

        validator = FlowSkillValidator()
        issues = validator.validate_one(skill_path, frontmatter)
    """

    def validate_all(
        self,
        skills_dir: str | Path,
        process_skills: list[tuple[Path, dict[str, Any]]],
    ) -> list[ValidationIssue]:
        """Validate all process-type skills."""
        issues: list[ValidationIssue] = []
        for skill_path, fm in process_skills:
            issues.extend(self.validate_one(skill_path, fm))
        return issues

    def validate_one(
        self,
        skill_path: Path,
        fm: dict[str, Any],
    ) -> list[ValidationIssue]:
        """Validate a single process-type SKILL.md."""
        issues: list[ValidationIssue] = []
        skill_name = skill_path.parent.name
        content = skill_path.read_text(encoding="utf-8")

        pc = fm.get("process_contract", {})
        if not pc:
            return issues  # already caught by ContractValidator

        # ── Rule 1: PROCESS_STEPS markers ───────────────
        has_begin = PROCESS_BEGIN in content
        has_end = PROCESS_END in content
        if not has_begin:
            issues.append(ValidationIssue(
                level="error",
                skill_name=skill_name,
                message=f"缺少 {PROCESS_BEGIN} 标记 · missing PROCESS_STEPS marker",
            ))
        if not has_end:
            issues.append(ValidationIssue(
                level="error",
                skill_name=skill_name,
                message=f"缺少 {PROCESS_END} 标记 · missing PROCESS_STEPS marker",
            ))

        if not has_begin or not has_end:
            return issues  # can't parse steps without markers

        # ── Rule 2: parse and check steps ───────────────
        steps = self._parse_process_steps(content)
        min_steps = pc.get("min_steps", 4)

        if len(steps) < min_steps:
            issues.append(ValidationIssue(
                level="warning",
                skill_name=skill_name,
                message=(
                    f"仅 {len(steps)} 步 · only {len(steps)} steps, "
                    f"建议 ≥{min_steps} 步的流程使用能力型技能"
                ),
            ))

        # ── Rule 3: step structure completeness ──────────
        for step in steps:
            missing = []
            if not step.get("action"):
                missing.append("动作/action")
            if not step.get("checkpoint"):
                missing.append("检查点/checkpoint")
            if missing:
                issues.append(ValidationIssue(
                    level="error",
                    skill_name=skill_name,
                    message=(
                        f"Step {step['number']} ({step.get('title', '?')}): "
                        f"缺少 {', '.join(missing)} · missing fields"
                    ),
                ))

        # ── Rule 4: input/output reference check ────────
        for step in steps:
            input_spec = step.get("input", "")
            for other in steps:
                if other["number"] < step["number"]:
                    if f"Step {other['number']}" in input_spec:
                        break  # valid reference
            # If input references a step that doesn't exist or is after
            refs = re.findall(r"Step (\d+)", input_spec)
            for ref_num_str in refs:
                ref_num = int(ref_num_str)
                if ref_num >= step["number"]:
                    issues.append(ValidationIssue(
                        level="warning",
                        skill_name=skill_name,
                        message=(
                            f"Step {step['number']} 引用 Step {ref_num} 但 "
                            f"Step {ref_num} ≥ 当前步骤。输入应引用前序步骤的输出 "
                            f"· Step {step['number']} references Step {ref_num} "
                            f"which is not a previous step"
                        ),
                    ))

        # ── Rule 5: edit_permission ─────────────────────
        permission = pc.get("edit_permission", "reviewed")
        valid_permissions = {"direct", "reviewed", "manual"}
        if permission not in valid_permissions:
            issues.append(ValidationIssue(
                level="warning",
                skill_name=skill_name,
                message=(
                    f"edit_permission='{permission}' 不合法 · invalid, "
                    f"must be one of {sorted(valid_permissions)}，已回退为 reviewed"
                ),
            ))

        return issues

    # ── Step parsing ───────────────────────────────────

    @staticmethod
    def _parse_process_steps(content: str) -> list[dict[str, Any]]:
        """Parse embedded process steps from SKILL.md content.

        Extracts the block between PROCESS_STEPS_BEGIN and PROCESS_STEPS_END,
        splits by ``### Step N:`` headers, and extracts structured fields.
        """
        # Extract the marked block
        pattern = rf"{re.escape(PROCESS_BEGIN)}\s*(.*?)\s*{re.escape(PROCESS_END)}"
        match = re.search(pattern, content, re.DOTALL)
        if not match:
            return []

        steps_md = match.group(1)

        # Split by step headers
        step_blocks = re.split(r"(?=### Step \d+:)", steps_md)
        steps: list[dict[str, Any]] = []

        for block in step_blocks:
            block = block.strip()
            if not block:
                continue

            # Parse header
            header_match = re.match(r"### Step (\d+): (.+)", block)
            if not header_match:
                continue

            number = int(header_match.group(1))
            title = header_match.group(2).strip()

            step = {
                "number": number,
                "title": title,
                "action": FlowSkillValidator._extract_field(block, "动作") or "",
                "input": FlowSkillValidator._extract_field(block, "输入") or "",
                "output": FlowSkillValidator._extract_field(block, "输出") or "",
                "checkpoint": FlowSkillValidator._extract_field(block, "检查点") or "",
                "exceptions": FlowSkillValidator._extract_exceptions(block),
                "is_complete": "**完成**" in block,
            }
            steps.append(step)

        return steps

    @staticmethod
    def _extract_field(block: str, field_name: str) -> str | None:
        """Extract a bold-labeled field from a step block.

        Matches ``**字段名**：value`` or ``**field**: value``
        """
        pattern = rf"\*\*{field_name}\*\*[：:]\s*(.+?)(?=\n\*\*|\n###|\n<!--|\Z)"
        match = re.search(pattern, block, re.DOTALL)
        return match.group(1).strip() if match else None

    @staticmethod
    def _extract_exceptions(block: str) -> list[dict[str, str]]:
        """Extract exception handlers from a step block."""
        exceptions: list[dict[str, str]] = []
        exceptions_text = FlowSkillValidator._extract_field(block, "异常")
        if not exceptions_text:
            return exceptions

        for line in exceptions_text.strip().split("\n"):
            line = line.strip("- ").strip()
            if "→" in line:
                condition, handler = line.split("→", 1)
                exceptions.append({
                    "condition": condition.strip(),
                    "handler": handler.strip(),
                })
        return exceptions
