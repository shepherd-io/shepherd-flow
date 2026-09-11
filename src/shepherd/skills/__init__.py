"""Skills system — load, match, and inject skill content into agent context.

Design: docs/design/skills.md
"""

from __future__ import annotations

from .loader import Skill, SkillLoader
from .injector import inject_skills
from .discoverer import (
    DiscoveryReport, DiscoverySource, DuplicateLevel, DuplicationReport,
    SkillAdapter, SkillCandidate, SkillDiscoverer, SkillDuplicationDetector,
    SkillFormat, SkillFormatDetector, SourceType,
    build_default_sources, discover_all,
    scan_anthropic_skills, scan_clawhub, scan_local_profiles,
)

__all__ = [
    "Skill", "SkillLoader", "inject_skills",
    "DiscoveryReport", "DiscoverySource", "DuplicateLevel", "DuplicationReport",
    "SkillAdapter", "SkillCandidate", "SkillDiscoverer", "SkillDuplicationDetector",
    "SkillFormat", "SkillFormatDetector", "SourceType",
    "build_default_sources", "discover_all",
    "scan_anthropic_skills", "scan_clawhub", "scan_local_profiles",
]
