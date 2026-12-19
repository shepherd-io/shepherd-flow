"""SkillAutoCreator.

Scans execution trajectories to detect repeated tool-combination patterns
and auto-generates agentskills.io-compliant skill documents.

Output format (v2.5 alignment):
    Directory: <skill-name>/SKILL.md
    Frontmatter: name, description, compatibility (optional), metadata
    Default layer: L3 (Agent-specific), source_type: generated

Usage::

    creator = SkillAutoCreator(trajectory_db, llm_callable, output_dir)
    candidates = await creator.scan()
    for c in candidates:
        skill_doc = await creator.generate_skill(c)
        await creator.write_skill(c.name, skill_doc)
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger(__name__)


# ═══════════════════════════════════════════════
# Data Models
# ═══════════════════════════════════════════════

@dataclass
class SkillCandidate:
    """A detected pattern that may become a skill."""

    name: str = ""  # Lowercase hyphenated skill name
    tools: list[str] = field(default_factory=list)
    session_count: int = 0
    sample_contexts: list[str] = field(default_factory=list)
    description: str = ""
    # Pattern-candidate lineage (skill_candidates queue → generated skill).
    # 空值 ⇒ 与旧行为逐字一致（trajectory-based scan 不填这些字段）。
    title: str = ""
    trigger: str = ""
    source_pattern: str = ""
    evidence_digest: str = ""
    evidence_sessions: int = 0


@dataclass
class TrajectorySession:
    """A single session's execution record."""

    session_id: str
    profile_id: str
    tools_used: list[str] = field(default_factory=list)
    context_summary: str = ""
    created_at: str = ""


# ═══════════════════════════════════════════════
# SkillAutoCreator
# ═══════════════════════════════════════════════

class SkillAutoCreator:
    """Scan trajectories and auto-generate skills from repeated patterns.

    Attributes:
        pattern_threshold: Number of times a tool combination must appear
            before being promoted to a skill candidate (default 3).
        output_dir: Where generated skills are written (L3 profile dir).
    """

    def __init__(
        self,
        trajectory_db,  # Duck-typed — needs get_recent(limit) → list[TrajectorySession]
        llm_callable: Optional[Callable] = None,  # async fn(prompt: str) → str
        output_dir: str = "",
        *,
        pattern_threshold: int = 3,
    ):
        self.trajectory_db = trajectory_db
        self._llm = llm_callable
        self.output_dir = Path(output_dir)
        self.pattern_threshold = pattern_threshold

        # D4: 学习闭环 — 技能使用追踪 · Skill usage tracker
        self._usage: dict[str, int] = {}  # skill_name → execution_count

    def track_usage(self, skill_name: str) -> bool:
        """记录一次技能执行，返回是否已达到自动创建阈值。

        D4 学习闭环：同一技能使用 3 次 → 触发自动生成 draft 能力型技能。

        Args:
            skill_name: 被执行的技能名称

        Returns:
            True 如果达到阈值且应触发自动创建。
        """
        count = self._usage.get(skill_name, 0) + 1
        self._usage[skill_name] = count
        logger.debug(
            "SkillAutoCreator: '%s' 已使用 %d 次 · used %d times",
            skill_name, count, count,
        )
        return count >= self.pattern_threshold

    def get_usage_count(self, skill_name: str) -> int:
        """查询技能使用次数。"""
        return self._usage.get(skill_name, 0)

    def should_auto_create(self, skill_name: str) -> bool:
        """检查技能是否达到自动创建阈值且尚未创建。"""
        count = self._usage.get(skill_name, 0)
        return count >= self.pattern_threshold

    # ── Scanning ──────────────────────────────────

    async def scan(self, *, limit: int = 50) -> list[SkillCandidate]:
        """Scan recent sessions for repeated tool combinations.

        Args:
            limit: Number of recent sessions to scan.

        Returns:
            List of skill candidates (sorted by session_count desc).
        """
        recent: list[TrajectorySession] = await self.trajectory_db.get_recent(
            limit=limit
        )

        # Group sessions by sorted unique tool set
        patterns: dict[tuple[str, ...], list[TrajectorySession]] = defaultdict(list)
        for session in recent:
            key = tuple(sorted(set(session.tools_used)))
            if len(key) >= 2:  # At least 2 tools for a meaningful pattern
                patterns[key].append(session)

        candidates: list[SkillCandidate] = []
        for tools_tuple, sessions in patterns.items():
            if len(sessions) >= self.pattern_threshold:
                candidate = SkillCandidate(
                    name=self._derive_skill_name(list(tools_tuple)),
                    tools=list(tools_tuple),
                    session_count=len(sessions),
                    sample_contexts=[
                        s.context_summary for s in sessions[:3]
                    ],
                )
                candidates.append(candidate)

        # Sort by frequency (most frequent first)
        candidates.sort(key=lambda c: c.session_count, reverse=True)
        return candidates

    # ── Generation ────────────────────────────────

    async def generate_skill(self, candidate: SkillCandidate) -> str:
        """Generate an agentskills.io-compliant SKILL.md from a candidate.

        Args:
            candidate: The detected pattern to generate a skill for.

        Returns:
            Complete SKILL.md content as a string.
        """
        if self._llm:
            return await self._generate_with_llm(candidate)
        return self._generate_template(candidate)

    async def _generate_with_llm(self, candidate: SkillCandidate) -> str:
        """Use LLM to generate skill documentation from trajectory samples."""
        samples_text = "\n\n---\n\n".join(
            f"示例 {i+1}:\n{ctx[:500]}"
            for i, ctx in enumerate(candidate.sample_contexts)
        )
        lineage_lines = []
        if candidate.title:
            lineage_lines.append(f"技能标题：{candidate.title}")
        if candidate.trigger:
            lineage_lines.append(f"触发场景：{candidate.trigger}")
        if candidate.source_pattern:
            lineage_lines.append(f"来源候选模式：{candidate.source_pattern}")
        if candidate.evidence_digest:
            lineage_lines.append(f"证据摘要：{candidate.evidence_digest}")
        lineage_text = ("\n" + "\n".join(lineage_lines)) if lineage_lines else ""
        meta_extra = ""
        if candidate.source_pattern:
            meta_extra += f"  source_pattern: {candidate.source_pattern}\n"
        if candidate.evidence_digest:
            meta_extra += f"  evidence_digest: {candidate.evidence_digest}\n"
        if candidate.evidence_sessions:
            meta_extra += f"  evidence_sessions: {candidate.evidence_sessions}\n"

        prompt = f"""你是一个技能提取器。以下工具组合被使用了 {candidate.session_count} 次，
请将其抽象为一个能力型技能文档。

工具组合：{', '.join(candidate.tools)}{lineage_text}

示例使用场景：
{samples_text}

输出 agentskills.io 标准格式的技能文档：

目录结构: {candidate.name}/SKILL.md
目录名: 全小写+连字符（如 code-review-flow, lark-cli-guide）

Frontmatter:
---
name: {candidate.name}        # 必须等于目录名
description: >                # LLM 激活此技能的唯一依据
  What this skill does and when to use it.
  Include specific keywords and scenarios.
compatibility: ""              # 可选，如 "Requires lark-cli >= 1.0.60"
metadata:
  shepherd_category: capability  # knowledge|capability|process|meta
  source_type: generated
{meta_extra}---

# 技能标题

## 何时使用

## 步骤

## 常见陷阱
"""

        raw = await self._llm(prompt)
        return raw if isinstance(raw, str) else str(raw)

    @staticmethod
    def _generate_template(candidate: SkillCandidate) -> str:
        """Fallback: generate a template without LLM."""
        tools_list = "\n".join(f"- `{t}`" for t in candidate.tools)

        def _one_line(text: str, *, limit: int = 200) -> str:
            return " ".join(str(text or "").split())[:limit]

        title = _one_line(candidate.title) or candidate.name.replace("-", " ").title()
        trigger = _one_line(candidate.trigger)
        if not trigger:
            trigger = (
                "当你需要组合使用以下工具时：\n" + tools_list
                if candidate.tools
                else "遇到与上述模式相同的场景时"
            )
        if candidate.title or candidate.trigger:
            description = _one_line(
                f"{candidate.title or candidate.name}。"
                f"触发场景：{candidate.trigger}" if candidate.trigger else candidate.title
            ) or _one_line(candidate.name)
            description_block = f"  {description}"
        else:
            description_block = (
                f"  Auto-generated skill for the tool combination: "
                f"{', '.join(candidate.tools)}.\n"
                f"  Observed in {candidate.session_count} sessions. Use when working with\n"
                f"  these tools together."
            )
        meta_lines = [
            "  shepherd_category: capability",
            "  source_type: generated",
        ]
        if candidate.source_pattern:
            meta_lines.append(f"  source_pattern: {candidate.source_pattern}")
        if candidate.evidence_digest:
            meta_lines.append(f"  evidence_digest: {candidate.evidence_digest}")
        if candidate.evidence_sessions:
            meta_lines.append(f"  evidence_sessions: {candidate.evidence_sessions}")
        return f"""---
name: {candidate.name}
description: >
{description_block}
compatibility: ""
metadata:
{chr(10).join(meta_lines)}
---

# {title}

> Auto-generated from {candidate.session_count} observed sessions.

## 何时使用

{trigger}

## 步骤

1. 确定任务目标
2. 按顺序调用上述工具
3. 验证每个步骤的输出

## 常见陷阱

- 待补充（基于实际使用中的发现）
"""

    # ── Persistence ───────────────────────────────

    async def write_skill(self, name: str, content: str) -> Path:
        """Write the generated skill to disk.

        Creates: <output_dir>/<name>/SKILL.md

        Args:
            name: The skill name (must match directory name).
            content: The SKILL.md content.

        Returns:
            Path to the written SKILL.md file.
        """
        skill_dir = self.output_dir / name
        skill_dir.mkdir(parents=True, exist_ok=True)
        skill_path = skill_dir / "SKILL.md"
        skill_path.write_text(content, encoding="utf-8")
        logger.info("SkillAutoCreator: wrote %s (%d bytes)", skill_path, len(content))
        return skill_path

    # ── Helpers ───────────────────────────────────

    @staticmethod
    def _derive_skill_name(tools: list[str]) -> str:
        """Derive a skill name from tool names."""
        # Use the first two tool names, lowercase, hyphenated
        short = [t.replace("_", "-").lower() for t in tools[:2]]
        return "-".join(short) + "-workflow"


# ═══════════════════════════════════════════════
# TrajectoryStore — abstract interface
# ═══════════════════════════════════════════════

class TrajectoryStore:
    """Abstract store for agent session trajectories.

    Implementations can read from a database, file, or in-memory store.
    """

    async def get_recent(self, limit: int = 50) -> list[TrajectorySession]:
        """Return the *limit* most-recent sessions."""
        raise NotImplementedError

    async def record(
        self,
        session_id: str,
        tools_used: list[str],
        profile_id: str = "",
    ) -> None:
        """Record a completed session trajectory."""
        raise NotImplementedError
