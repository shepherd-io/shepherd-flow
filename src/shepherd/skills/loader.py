"""SkillLoader — scan for agentskills.io-compliant skills with contract-based routing.

v1.1: shepherd_category is now a mandatory top-level field that controls
how each skill is loaded and injected:

    knowledge   → SkillLoader catalog (reference zone, lowest priority)
    capability  → SkillLoader catalog (enhancement zone)
    process     → Excluded from LLM catalog, registered to ProcessRegistry
    meta        → Framework-level injection, excluded from LLM catalog

Progressive disclosure:
    1. Catalog — name + description + category (~120 tokens per skill)
    2. Body — full SKILL.md loaded when skill is activated
    3. Resources — scripts/, references/, assets/ loaded on demand
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

import yaml

from ..paths import resolve_skill_dirs
from .contract_validator import ContractValidator, ValidationReport
from .flow_validator import FlowSkillValidator

logger = logging.getLogger(__name__)


# ── 启动预检：技能重名冲突检测 · Startup preflight: name conflict scan ──

_ARCHIVED_SEGMENT = "_archived"  # skill archive/rollback dir — never scanned
#（`skill` 工具的 archive 动作落点 · the archive action lands here）


def _is_archived_path(p: Path) -> bool:
    """True when any path segment is ``_archived`` (skill archive/rollback dir)."""
    return _ARCHIVED_SEGMENT in p.parts


#: 技能分层标签（高优先级在前），与 ``resolve_skill_dirs`` 的位次**一一对应**
#: · Skill layer labels (highest priority first), positionally paired with
#: ``resolve_skill_dirs``. 词表是全仓共用的那一套：业务线侧的引用闭合校验
#: （``flow/business_line.validate_reference_closure``）按同一套标签判「本层及更低层」。
SKILL_LAYER_LABELS: tuple[str, ...] = ("L3-profile", "L2-shared", "L1-builtin", "L1-engine")


def _iter_skill_mds(root: Path):
    """Yield ``SKILL.md`` under *root*, skipping ``_archived`` rollback dirs.

    Archive dirs hold retired skill copies (`skill(action="archive")` rollback path);
    they must never count as live skills — otherwise a re-published skill
    collides with its own archived copy and the gateway refuses to start.
    """
    if not root.is_dir():
        return
    for skill_md in sorted(root.rglob("SKILL.md")):
        if _is_archived_path(skill_md):
            continue
        yield skill_md


def validate_skill_conflicts(profile_id: str) -> list[str]:
    """扫描 L1/L2/L3 三层，返回跨层重名技能列表。

    Scan L1/L2/L3 skill layers; return cross-layer duplicate skill names.
    同一物理文件（如 L1 builtin 嵌套于 L1 主目录）只计一次——冲突仅指
    **不同物理路径上的同名技能**。同层不可能重名（目录即名）。

    Returns:
        Conflict descriptions like ``"my-skill（L2-shared vs L3-profile）"``.
        Empty list when no cross-layer duplicates exist.
    """
    conflicts: list[str] = []
    seen: dict[str, str] = {}      # name → first-seen layer label
    seen_phys: set[str] = set()    # resolved physical SKILL.md paths (dedup nesting)

    layer_dirs = [
        (label, Path(d))
        for label, d in zip(SKILL_LAYER_LABELS, resolve_skill_dirs(profile_id))
    ]
    # 每层只扫到本层自身子技能：主目录含 builtin 子目录时，物理去重避免误报。
    # L1-builtin 在 L1-engine 之前出现 → 同一文件先记 builtin，主目录再遇即跳过。
    for layer_name, layer_dir in layer_dirs:
        if not layer_dir.is_dir():
            continue
        for skill_md in _iter_skill_mds(layer_dir):
            phys = str(skill_md.resolve())
            if phys in seen_phys:
                continue  # 同一物理文件已被内层目录计过（builtin ⊂ 主目录）
            seen_phys.add(phys)
            name = skill_md.parent.name
            if name in seen:
                conflicts.append(f"{name}（{seen[name]} vs {layer_name}）")
            else:
                seen[name] = layer_name
    return conflicts


def skill_names_by_layer(profile_id: str) -> list[tuple[str, frozenset[str]]]:
    """按层返回技能名集合 · Skill names grouped by layer (highest priority first).

    返回 ``[(层标签, 本层技能名集合), ...]``，顺序与 :func:`resolve_skill_dirs` 的位次一致。

    **唯一一套技能枚举实现**：目录解析复用 ``resolve_skill_dirs``，扫描复用
    ``_iter_skill_mds``（含 ``_archived`` 跳过）—— 业务线侧的「引用是否存在」直接消费本
    函数，**不另写一套判定**。

    同一物理文件（L1 builtin ``<skills>/builtin`` 嵌套于 L1 主目录 ``<skills>``）只记一次：
    两目录是父子关系 ⇒ 同一物理文件在两趟遍历里的**路径字符串逐字相同**，用它判同一即可。
    此处**不做** ``resolve()``：技能目录数十个、本函数在装载路径上被反复调用，逐文件一次
    系统调用换不来更多信息（``validate_skill_conflicts`` 是启动期预检，那里用 ``resolve()``）。

    Args:
        profile_id: 运行身份（决定 L3 专属目录）。

    Returns:
        层标签 → 该层技能名（``SKILL.md`` 所在目录名）。
    """
    out: list[tuple[str, frozenset[str]]] = []
    seen_phys: set[str] = set()
    for layer_name, layer_dir in zip(SKILL_LAYER_LABELS, resolve_skill_dirs(profile_id)):
        names: set[str] = set()
        root = Path(layer_dir)
        if root.is_dir():
            for skill_md in _iter_skill_mds(root):
                phys = os.path.normpath(str(skill_md))
                if phys in seen_phys:
                    continue  # 同一物理文件已被内层目录计过（builtin ⊂ 主目录）
                seen_phys.add(phys)
                names.add(skill_md.parent.name)
        out.append((layer_name, frozenset(names)))
    return out


@dataclass
class Skill:
    """A loaded agentskills.io-compliant skill with Shepherd contract.

    Attributes:
        name: Unique identifier (must match parent directory name).
        description: What the skill does and when to use it.
        shepherd_category: knowledge | capability | process | meta.
        location: Absolute path to the skill directory.
        body: Full body content of SKILL.md (loaded on activation).
        license: Optional license name.
        compatibility: Optional environment requirements.
        metadata: Optional key-value map for extra Shepherd properties.
        contract: Type-specific contract dict (knowledge_contract /
            capability_contract / process_contract).
    """

    name: str
    description: str
    shepherd_category: str = "knowledge"
    location: Path = field(default_factory=Path)
    body: str = ""
    license: str | None = None
    compatibility: str | None = None
    metadata: dict[str, str] = field(default_factory=dict)
    contract: dict[str, Any] = field(default_factory=dict)
    created_by: str = "user"  # agent | user — 技能来源 · Skill origin
    auto_created: bool = False  # 自动创建标记 · Auto-creation marker

    # ── Category helpers ──────────────────────────

    @property
    def is_knowledge(self) -> bool:
        return self.shepherd_category == "knowledge"

    @property
    def is_capability(self) -> bool:
        return self.shepherd_category == "capability"

    @property
    def is_process(self) -> bool:
        return self.shepherd_category == "process"

    @property
    def is_meta(self) -> bool:
        return self.shepherd_category == "meta"

    @property
    def in_llm_catalog(self) -> bool:
        """Should this skill appear in the LLM-visible catalog?"""
        return self.shepherd_category in ("knowledge", "capability")

    @property
    def origin_marker(self) -> str:
        """返回来源标记 · Return origin marker."""
        if self.created_by == "agent":
            return "🤖"
        if self.created_by == "user":
            return "👤"
        return "📖"

    @property
    def origin_label(self) -> str:
        """返回来源标签 · Return origin label."""
        if self.created_by == "agent":
            return "智能体自动创建 · Agent-created"
        if self.created_by == "user":
            return "用户创建 · User-created"
        if self.created_by == "bundled":
            return "内置 · Bundled"
        return ""

    @property
    def edit_permission(self) -> str:
        """Agent edit permission for this skill.

        - direct: Agent can modify steps directly (内部工具流程)
        - reviewed: Agent modifications require human review (默认)
        - manual: Only humans can edit (高风险流程)
        """
        if not self.is_process:
            return "direct"  # knowledge/capability skills can always be edited
        return self.contract.get("edit_permission", "reviewed")

    @property
    def skill_md_path(self) -> Path:
        return self.location / "SKILL.md"

    @property
    def injection_zone(self) -> str:
        """Where this skill is injected in the system prompt."""
        zone_map = {
            "knowledge": "reference",
            "capability": "enhancement",
            "process": "process",       # injected by ProcessEngine, not catalog
            "meta": "framework",
        }
        return zone_map.get(self.shepherd_category, "reference")


class SkillLoader:
    """Discover and load skills with contract-based routing (v1.1).

    Scans for subdirectories containing ``SKILL.md`` files.
    Routes each skill by its ``shepherd_category`` frontmatter field:

    - knowledge / capability → LLM catalog (progressive disclosure)
    - process → excluded from catalog, registered to ProcessRegistry
    - meta → framework-only, excluded from catalog

    Usage::

        loader = SkillLoader("skills")
        loader.discover()

        # Only knowledge + capability skills (for LLM catalog)
        catalog = loader.get_catalog()

        # All skills (including process + meta)
        all_skills = loader.list_skills()

        # Process skills only (for ProcessRegistry)
        process_skills = loader.get_process_skills()
    """

    def __init__(
        self,
        skills_dir: str | Path,
        *,
        contract_mode: str = "strict",
        builtin_dirs: list[str | Path] | None = None,
    ) -> None:
        self._skills_dir = Path(skills_dir)
        self._contract_mode = contract_mode
        self._builtin_dirs = [Path(d) for d in (builtin_dirs or [])]

        # name → Path (catalog entries — not yet loaded)
        self._catalog: dict[str, Path] = {}
        # name → Skill (fully loaded)
        self._skills: dict[str, Skill] = {}

        # Validators
        self._contract_validator = ContractValidator(contract_mode=contract_mode)
        self._flow_validator = FlowSkillValidator()

        # Last validation report
        self._last_report: ValidationReport | None = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def discover(self) -> list[Skill]:
        """Scan ``skills_dir/**/SKILL.md`` and builtin dirs, build the catalog.

        Builtin skills are loaded first and have priority —
        profile skills with the same name are skipped (builtin wins).

        1. Parse frontmatter for all skills
        2. Validate contracts (strict mode: reject invalid skills)
        3. Route by shepherd_category

        Returns the list of skills that passed validation.
        """
        if not self._skills_dir.is_dir():
            return []

        self._catalog.clear()
        self._skills.clear()

        # ── Step 1: Scan builtin dirs first (priority) ──
        for builtin_dir in self._builtin_dirs:
            if builtin_dir.is_dir():
                for skill_md in _iter_skill_mds(builtin_dir):
                    skill = self._parse_frontmatter(skill_md)
                    if skill is not None:
                        self._catalog[skill.name] = skill_md.parent
                        self._skills[skill.name] = skill
                        logger.debug(
                            "SkillLoader: loaded builtin skill '%s' from %s",
                            skill.name, builtin_dir,
                        )

        # ── Step 2: Parse all skills from main dir ──
        for skill_md in _iter_skill_mds(self._skills_dir):
            # Skip skills that already exist from builtin dirs
            if skill_md.parent.name in self._skills:
                logger.debug(
                    "SkillLoader: skipping '%s' — already loaded from builtin",
                    skill_md.parent.name,
                )
                continue
            skill = self._parse_frontmatter(skill_md)
            if skill is not None:
                self._catalog[skill.name] = skill_md.parent
                self._skills[skill.name] = skill

        # ── Step 3: Validate contracts ──────────────
        report = self._contract_validator.validate_all(
            self._skills_dir,
            flow_validator=self._flow_validator,
        )
        self._last_report = report

        # Remove skills with errors (strict mode)
        error_names = {e.skill_name for e in report.errors}
        for name in list(self._skills):
            if name in error_names:
                logger.warning(
                    "SkillLoader: '%s' failed contract validation — removed", name
                )
                self._catalog.pop(name, None)
                self._skills.pop(name, None)

        # Log summary
        logger.info("SkillLoader: %s", report.summary())
        for w in report.warnings:
            logger.warning("SkillLoader: %s", w)

        return self.list_skills()

    def get_catalog(self) -> list[Skill]:
        """Return LLM-visible catalog (knowledge + capability only).

        Process and meta skills are excluded — they shouldn't
        appear in the LLM's tool/skill directory.
        """
        return sorted(
            [s for s in self._skills.values() if s.in_llm_catalog],
            key=lambda s: (s.shepherd_category, s.name),
        )

    def get_process_skills(self) -> list[Skill]:
        """Return process-type skills (for ProcessRegistry)."""
        return sorted(
            [s for s in self._skills.values() if s.is_process],
            key=lambda s: s.name,
        )

    def get_meta_skills(self) -> list[Skill]:
        """Return meta-type skills (framework-level)."""
        return sorted(
            [s for s in self._skills.values() if s.is_meta],
            key=lambda s: s.name,
        )

    def load_skill(self, name: str) -> Skill | None:
        """Load the full SKILL.md body for a skill (tier 2 activation)."""
        skill = self._skills.get(name)
        if skill is None:
            return None
        if skill.body:
            return skill  # cached

        path = skill.skill_md_path
        if not path.is_file():
            return None

        raw = path.read_text(encoding="utf-8")
        _, body = self._split_frontmatter(raw)
        skill.body = body
        return skill

    def list_skills(self) -> list[Skill]:
        """Return all discovered skills (sorted by category then name)."""
        return sorted(
            self._skills.values(),
            key=lambda s: (s.shepherd_category, s.name),
        )

    def restrict_to(self, names: Sequence[str]) -> "SkillLoader":
        """收窄为**技能白名单** · Narrow the loader to a name whitelist.

        用于按职责装配能力面（``core/kernel`` 的「技能白名单」维度）：发现与契约校验
        照常走完，之后把未列名的技能摘掉 —— **未列名 = 不可见**，而不是「列名才加装」，
        于是「本职责能用哪些技能」在装配处一眼可读。

        名单里的名字**不要求**存在：多写一个不存在的名字只意味着它没有生效，
        不该让整条职责装配失败（技能是能力面，不是身份）。
        """
        keep = {str(n) for n in names}
        self._skills = {k: v for k, v in self._skills.items() if k in keep}
        self._catalog = {k: v for k, v in self._catalog.items() if k in keep}
        return self

    @property
    def last_validation(self) -> ValidationReport | None:
        """The most recent contract validation report."""
        return self._last_report

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _parse_frontmatter(self, path: Path) -> Skill | None:
        """Parse the YAML frontmatter from a SKILL.md file.

        Returns None if required fields are missing or invalid.
        """
        raw = path.read_text(encoding="utf-8")
        fm_dict, _ = self._split_frontmatter(raw)
        if fm_dict is None or not isinstance(fm_dict, dict):
            return None

        name = str(fm_dict.get("name", "")).strip()
        description = str(fm_dict.get("description", "")).strip()

        if not name or not description:
            return None

        # Validate name matches directory name
        if name != path.parent.name:
            return None

        # Validate name format
        if not self._validate_name(name):
            return None

        # Extract shepherd_category — from top-level (v1.1) or metadata (v2.x fallback)
        category = fm_dict.get("shepherd_category", "")
        if not category and isinstance(fm_dict.get("metadata"), dict):
            category = fm_dict["metadata"].get("shepherd_category", "")
        if not category:
            category = "knowledge"  # lenient default; validator will flag in strict mode

        # Extract type-specific contract
        contract: dict[str, Any] = {}
        if category == "knowledge":
            contract = fm_dict.get("knowledge_contract", {})
        elif category == "capability":
            contract = fm_dict.get("capability_contract", {})
        elif category == "process":
            contract = fm_dict.get("process_contract", {})

        return Skill(
            name=name,
            description=description,
            shepherd_category=category,
            location=path.parent,
            license=fm_dict.get("license"),
            compatibility=fm_dict.get("compatibility"),
            metadata=fm_dict.get("metadata", {}),
            contract=contract,
            created_by=str(fm_dict.get("created_by", "user")).strip(),
            auto_created=bool(fm_dict.get("auto_created", False)),
        )

    @staticmethod
    def _split_frontmatter(raw: str) -> tuple[dict[str, Any] | None, str]:
        """Split raw SKILL.md into (frontmatter_dict, body)."""
        if not raw.startswith("---"):
            return None, raw
        parts = raw.split("---", 2)
        if len(parts) < 3:
            return None, raw
        try:
            fm: dict[str, Any] = yaml.safe_load(parts[1].strip())
        except yaml.YAMLError:
            return None, raw
        return fm, parts[2].strip()

    @staticmethod
    def _validate_name(name: str) -> bool:
        if not name or len(name) > 64:
            return False
        if name.startswith("-") or name.endswith("-"):
            return False
        if "--" in name:
            return False
        return bool(re.match(r"^[a-z0-9][a-z0-9-]*[a-z0-9]$", name))
