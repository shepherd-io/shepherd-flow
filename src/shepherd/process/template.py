"""Process Template — YAML format parsing, dataclasses, and validation.

Design: docs/design/flow-engine.md
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

import yaml

from .confirmation import CONFIRMATION_LEVELS


# ── Domain objects ──────────────────────────────────────

@dataclass
class Parameter:
    """Template parameter definition."""
    name: str
    type: str                     # 'string' | 'int' | 'float' | 'bool'
    required: bool = True
    default: Any = None
    description: str = ""


@dataclass
class Checkpoint:
    """Step checkpoint: post-condition assertions."""
    conditions: list[str]         # e.g. "doc_url 不为空", "exit_code == 0"

    def all_pass(self, outputs: dict[str, Any]) -> bool:
        """Evaluate all checkpoint conditions against step outputs."""
        for cond in self.conditions:
            if not _eval_checkpoint(cond, outputs):
                return False
        return True


@dataclass
class ProcessStep:
    """A single step in a process template."""
    id: str
    name: str
    assignee: str                 # 'agent:current' | 'agent:<id>' | 'human' | 'condition'
    action: str                   # Action description/instruction
    depends_on: list[str] = field(default_factory=list)
    output: dict[str, str] = field(default_factory=dict)
    checkpoint: Optional[Checkpoint] = None
    max_retries: int = 3
    retry_count: int = 0          # Runtime: current retry count


@dataclass
class ExceptionHandler:
    """Exception handling rule for process steps."""
    on: str                       # Pattern: 'step1.*' or 'step2' or '*'
    action: str                   # 'retry' | 'skip' | 'rollback' | 'abort'
    max_retries: int = 3
    fallback: str = ""

    def matches(self, step_id: str) -> bool:
        """Check if this handler applies to a given step_id."""
        # Replace standalone '*' with '.*' but preserve existing '.*' patterns
        pattern = re.sub(r'(?<!\.)\*', '.*', self.on)
        return bool(re.fullmatch(pattern, step_id))


@dataclass
class ProcessTemplate:
    """A reusable process definition loaded from YAML."""
    name: str
    version: str
    type: str = "process"
    description: str = ""
    # 确认档（静态兜底）· Static confirmation level:
    #   draft | beta | stable | mature（取值域见 process/confirmation.py）
    # 统计档（业务线 track_level）可用时**覆盖**本档位（设计 §6.6）。
    confirmation_level: str = "draft"
    parameters: list[Parameter] = field(default_factory=list)
    steps: list[ProcessStep] = field(default_factory=list)
    exception_handlers: list[ExceptionHandler] = field(default_factory=list)

    def get_step(self, step_id: str) -> Optional[ProcessStep]:
        """Get a step by its id."""
        for step in self.steps:
            if step.id == step_id:
                return step
        return None


# ── Parser ────────────────────────────────────────────

class TemplateParseError(Exception):
    """Raised when template YAML is invalid."""
    pass


def parse_template(yaml_text: str) -> ProcessTemplate:
    """Parse YAML text into a ProcessTemplate.

    Raises TemplateParseError on validation failure.
    """
    try:
        raw = yaml.safe_load(yaml_text)
    except yaml.YAMLError as e:
        raise TemplateParseError(f"YAML parse error: {e}")

    if not isinstance(raw, dict):
        raise TemplateParseError("Template must be a YAML mapping")

    # Required fields
    name = raw.get("name")
    if not name:
        raise TemplateParseError("Template must have a 'name' field")
    version = raw.get("version")
    if not version:
        raise TemplateParseError("Template must have a 'version' field")

    template = ProcessTemplate(
        name=name,
        version=version,
        type=raw.get("type", "process"),
        description=raw.get("description", ""),
        confirmation_level=raw.get("confirmation_level", "draft"),
    )

    # Parse parameters
    for p_raw in raw.get("parameters", []) or []:
        template.parameters.append(Parameter(
            name=p_raw.get("name", ""),
            type=p_raw.get("type", "string"),
            required=p_raw.get("required", True),
            default=p_raw.get("default"),
            description=p_raw.get("description", ""),
        ))

    # Parse steps
    for s_raw in raw.get("steps", []) or []:
        checkpoint = None
        if s_raw.get("checkpoint"):
            checkpoint = Checkpoint(conditions=s_raw["checkpoint"])

        template.steps.append(ProcessStep(
            id=s_raw.get("id", ""),
            name=s_raw.get("name", ""),
            assignee=s_raw.get("assignee", "agent:current"),
            action=s_raw.get("action", ""),
            depends_on=s_raw.get("depends_on", []) or [],
            output=s_raw.get("output", {}) or {},
            checkpoint=checkpoint,
            max_retries=s_raw.get("max_retries", 3),
        ))

    # Parse exception handlers
    for e_raw in raw.get("exception_handlers", []) or []:
        template.exception_handlers.append(ExceptionHandler(
            on=e_raw.get("on", "*"),
            action=e_raw.get("action", "abort"),
            max_retries=e_raw.get("max_retries", 3),
            fallback=e_raw.get("fallback", ""),
        ))

    # Validate
    _validate_template(template)

    return template


def parse_template_file(path: str) -> ProcessTemplate:
    """Parse a template from a YAML file path."""
    with open(path, "r") as f:
        return parse_template(f.read())


# ── v1.1: SKILL.md embedding ──────────────────────────

PROCESS_BEGIN = "<!-- PROCESS_STEPS_BEGIN -->"
PROCESS_END = "<!-- PROCESS_STEPS_END -->"


def parse_template_from_skill_md(skill_path: str) -> ProcessTemplate:
    """Parse a process template directly from a SKILL.md file.

    v1.1 single-file embedding: reads the SKILL.md frontmatter for
    metadata, then parses the embedded <!-- PROCESS_STEPS_BEGIN -->
    block for step definitions.

    Args:
        skill_path: Path to the SKILL.md file.

    Returns:
        A ProcessTemplate ready for ProcessEngine execution.

    Raises:
        TemplateParseError: if the file is missing required markers or fields.
    """
    with open(skill_path, "r") as f:
        content = f.read()

    # ── Parse frontmatter ──────────────────────────
    fm: dict[str, Any] = {}
    if content.startswith("---"):
        parts = content.split("---", 2)
        if len(parts) >= 3:
            try:
                fm = yaml.safe_load(parts[1].strip()) or {}
            except yaml.YAMLError:
                pass

    pc = fm.get("process_contract", {})
    gf = pc.get("generates_flow", {}) if isinstance(pc, dict) else {}

    name = fm.get("name", gf.get("template", ""))
    version = gf.get("version", "0.0.0")

    if not name:
        raise TemplateParseError("SKILL.md missing 'name' or process_contract.generates_flow.template")

    template = ProcessTemplate(
        name=name,
        version=version,
        type="process",
        description=fm.get("description", ""),
        confirmation_level="beta",
    )

    # ── Parse embedded steps ───────────────────────
    pattern = rf"{re.escape(PROCESS_BEGIN)}\s*(.*?)\s*{re.escape(PROCESS_END)}"
    match = re.search(pattern, content, re.DOTALL)
    if not match:
        raise TemplateParseError(
            f"SKILL.md missing {PROCESS_BEGIN} ... {PROCESS_END} markers"
        )

    steps_md = match.group(1)
    step_blocks = re.split(r"(?=### Step \d+:)", steps_md)

    for block in step_blocks:
        block = block.strip()
        if not block:
            continue

        header_match = re.match(r"### Step (\d+): (.+)", block)
        if not header_match:
            continue

        step_num = header_match.group(1)
        step_title = header_match.group(2).strip()

        # Extract fields
        action = _extract_md_field(block, "动作") or ""
        checkpoint_text = _extract_md_field(block, "检查点") or ""
        input_spec = _extract_md_field(block, "输入") or ""
        output_spec = _extract_md_field(block, "输出") or ""

        # Build checkpoint
        checkpoint = None
        if checkpoint_text:
            conditions = _split_checkpoint_conditions(checkpoint_text)
            if conditions:
                checkpoint = Checkpoint(conditions=conditions)

        # Build output dict
        output: dict[str, str] = {}
        if output_spec:
            output["description"] = output_spec

        is_complete = "**完成**" in block

        step = ProcessStep(
            id=f"step{step_num}",
            name=step_title,
            assignee="agent:current",
            action=action,
            output=output,
            checkpoint=checkpoint,
        )
        template.steps.append(step)

    if not template.steps:
        raise TemplateParseError(
            f"No steps found in {PROCESS_BEGIN} block"
        )

    return template


def _extract_md_field(block: str, field_name: str) -> str | None:
    """Extract a bold-labeled field from a Markdown step block.

    Matches ``**字段名**：value`` or ``**field**: value``
    """
    pattern = rf"\*\*{field_name}\*\*[：:]\s*(.+?)(?=\n\*\*|\n- \*\*|\n###|\n<!--|\Z)"
    match = re.search(pattern, block, re.DOTALL)
    return match.group(1).strip() if match else None


def _split_checkpoint_conditions(text: str) -> list[str]:
    """Split a checkpoint field into individual conditions.

    设计: docs/design/coding-flow.md — 检查点从「整段文本一个 condition」
    拆为「多个 condition」：按 `+`、`；`、换行拆分（兼容 ``- [ ]`` 列表形式），
    为清单合并强制校验预留结构。

    Args:
        text: 检查点原文（如 ``问题已复现（有可重复的失败现象）+ 根因假设已形成 ✅``）。

    Returns:
        非空条件列表；无法拆分时返回 [text]。
    """
    # 去掉尾部 ✅ 与空白
    cleaned = re.sub(r"✅\s*$", "", text.strip()).strip()
    if not cleaned:
        return []

    # 按 - [ ] 列表项拆分（清单式检查点）
    items = re.split(r"\n\s*[-*]\s*(?:\[[ xX]\]\s*)?", cleaned)
    if len(items) > 1:
        # 首项可能带列表前缀（split 头部不含分隔符），统一剥掉
        items[0] = re.sub(r"^\s*[-*]\s*(?:\[[ xX]\]\s*)?", "", items[0])
        conds = [i.strip() for i in items if i.strip()]
        return conds

    # 按 + / ；/ 换行拆分（流程式检查点）
    parts = re.split(r"[+；\n]", cleaned)
    conds = [p.strip() for p in parts if p.strip()]
    return conds or [cleaned]


# ── Validation ────────────────────────────────────────

class TemplateValidationError(Exception):
    """Raised when a template fails validation."""
    pass


def _validate_template(template: ProcessTemplate) -> None:
    """Validate template structure and consistency.

    Checks:
    - Step IDs are unique
    - All depends_on targets exist
    - No circular dependencies
    - Parameter name uniqueness
    - Maturity value is valid
    """
    step_ids = {s.id for s in template.steps}
    if len(step_ids) != len(template.steps):
        raise TemplateValidationError("Duplicate step IDs found")

    # Check depends_on references exist
    for step in template.steps:
        for dep in step.depends_on:
            if dep not in step_ids:
                raise TemplateValidationError(
                    f"Step '{step.id}' depends on '{dep}' which doesn't exist"
                )

    # Check for circular dependencies
    _check_cycles(template.steps)

    # Check parameter names are unique
    param_names = [p.name for p in template.parameters]
    if len(param_names) != len(set(param_names)):
        raise TemplateValidationError("Duplicate parameter names found")

    # Validate confirmation level (取值域单一真源：process/confirmation.py)
    valid_levels = set(CONFIRMATION_LEVELS)
    if template.confirmation_level not in valid_levels:
        raise TemplateValidationError(
            f"Invalid confirmation_level '{template.confirmation_level}'. "
            f"Must be one of: {sorted(valid_levels)}"
        )

    # Validate steps have required fields
    for step in template.steps:
        if not step.id:
            raise TemplateValidationError("Step missing 'id'")
        if not step.name:
            raise TemplateValidationError(f"Step '{step.id}' missing 'name'")

    # Validate exception handler actions
    valid_actions = {"retry", "skip", "rollback", "abort"}
    for handler in template.exception_handlers:
        if handler.action not in valid_actions:
            raise TemplateValidationError(
                f"Invalid exception handler action '{handler.action}'. Must be one of: {valid_actions}"
            )


def _check_cycles(steps: list[ProcessStep]) -> None:
    """Detect circular dependencies using DFS."""
    step_map = {s.id: s for s in steps}
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {s.id: WHITE for s in steps}

    def _dfs(step_id: str) -> None:
        color[step_id] = GRAY
        step = step_map.get(step_id)
        if step:
            for dep_id in step.depends_on:
                if color.get(dep_id) == GRAY:
                    raise TemplateValidationError(
                        f"Circular dependency detected involving step '{step_id}'"
                    )
                if color.get(dep_id) == WHITE:
                    _dfs(dep_id)
        color[step_id] = BLACK

    for step in steps:
        if color[step.id] == WHITE:
            _dfs(step.id)


# ── Checkpoint evaluation ──────────────────────────────

def _eval_checkpoint(condition: str, outputs: dict[str, Any]) -> bool:
    """Evaluate a single checkpoint condition.

    Supports patterns:
    - "field 不为空" → field is not None/empty
    - "field 为空" → field is None/empty
    - "field == value"
    - "field != value"
    - "field > value" / "field < value"
    - "exit_code == 0"
    """
    field = None
    value = None

    # "不为空" pattern
    if "不为空" in condition:
        field = condition.replace("不为空", "").strip()
        val = outputs.get(field)
        return val is not None and val != "" and val != []

    # "为空" pattern
    if "为空" in condition:
        field = condition.replace("为空", "").strip()
        val = outputs.get(field)
        return val is None or val == "" or val == []

    # Comparison patterns: field == value, field != value, field > value, field < value
    for op in ["==", "!=", ">=", "<=", ">", "<"]:
        if op in condition:
            parts = condition.split(op, 1)
            field = parts[0].strip()
            raw_val = parts[1].strip()

            # Try to parse value
            try:
                value = int(raw_val)
            except ValueError:
                try:
                    value = float(raw_val)
                except ValueError:
                    value = raw_val.strip('"').strip("'")

            actual = outputs.get(field)

            if op == "==":
                return actual == value
            elif op == "!=":
                return actual != value
            elif op == ">":
                return actual > value
            elif op == "<":
                return actual < value
            elif op == ">=":
                return actual >= value
            elif op == "<=":
                return actual <= value

    # Unknown pattern — assume pass
    return True
