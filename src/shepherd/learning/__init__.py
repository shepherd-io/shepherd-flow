"""学习闭环 — Agent 自进化。

Modules:
    conflict_detector — 事实冲突检测 + 裁决
    skill_autocreator — 技能自动创建（agentskills.io 格式）
    curator_reflector — Curator 反思增强
    contradiction_detector — 跨切面矛盾检测

Design: docs/architecture.md
"""

from .conflict_detector import ConflictDetector, ConflictResolver, Conflict, Resolution
from .skill_autocreator import SkillAutoCreator, SkillCandidate
from .curator_reflector import CuratorReflector, ReflectionReport
from .contradiction_detector import ContradictionDetector, Contradiction
from .business_line_analyzer import (
    AnalysisReport,
    Finding,
    Metrics,
    Suggestion,
    Verification,
    analyze,
    analyze_log,
    apply_suggestion,
    format_report,
    read_trail,
)

__all__ = [
    "ConflictDetector",
    "ConflictResolver",
    "Conflict",
    "Resolution",
    "SkillAutoCreator",
    "SkillCandidate",
    "CuratorReflector",
    "ReflectionReport",
    "ContradictionDetector",
    "Contradiction",
    "AnalysisReport",
    "Finding",
    "Metrics",
    "Suggestion",
    "Verification",
    "analyze",
    "analyze_log",
    "apply_suggestion",
    "format_report",
    "read_trail",
]
