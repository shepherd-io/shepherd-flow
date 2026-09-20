"""CuratorReflector.

Enhanced Curator — goes beyond cleaning to learning:
- Analyzes session patterns
- Evaluates skill effectiveness
- Detects memory contradictions
- Generates improvement suggestions

Includes v2.5 additions:
- source_type distribution (generated vs imported vs adapted)
- External skill activity monitoring
- Skill duplication detection

Usage::

    reflector = CuratorReflector(backend, skills_dir, profile_id)
    report = await reflector.reflect()
    print(report.to_markdown())
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from ..memory_backend import MemoryBackend

logger = logging.getLogger(__name__)


# ═══════════════════════════════════════════════
# Data Models
# ═══════════════════════════════════════════════

@dataclass
class SessionPattern:
    """Aggregated session patterns for a reporting period."""

    total_sessions: int = 0
    avg_turns: float = 0.0
    top_topics: list[tuple[str, int]] = field(default_factory=list)  # (topic, count)


@dataclass
class SkillEvaluation:
    """Evaluation of a single skill's effectiveness."""

    skill_name: str
    usage_count: int = 0
    success_rate: float = 0.0
    recommendation: str = "keep"  # 'keep' | 'idle' | 'improve' | 'archive'
    source_type: str = "unknown"  # 'generated' | 'imported' | 'adapted'
    last_used: str = ""
    notes: str = ""


@dataclass
class DuplicateGroup:
    """A group of skills with overlapping functionality."""

    skills: list[str] = field(default_factory=list)
    overlap_reason: str = ""


@dataclass
class ReflectionReport:
    """Complete Curator reflection report."""

    profile_id: str = ""
    generated_at: str = ""
    period: str = ""  # e.g., "2026-W27"

    session_patterns: Optional[SessionPattern] = None
    skill_evaluations: list[SkillEvaluation] = field(default_factory=list)
    contradictions_detected: int = 0
    stale_items: int = 0
    suggestions: list[str] = field(default_factory=list)

    # v2.5 additions
    source_type_distribution: dict[str, int] = field(default_factory=dict)
    external_skills_activity: list[dict] = field(default_factory=list)
    duplicate_groups: list[DuplicateGroup] = field(default_factory=list)

    def to_markdown(self) -> str:
        """Render the report as Markdown."""
        lines = [
            f"## Curator 周报 — {self.profile_id} ({self.period})",
            "",
            "### 会话模式",
        ]
        if self.session_patterns:
            lines.append(
                f"- 本周 {self.session_patterns.total_sessions} 次会话，"
                f"平均 {self.session_patterns.avg_turns:.1f} 轮/次"
            )
            if self.session_patterns.top_topics:
                topics = ", ".join(
                    f"{t} ({n})" for t, n in self.session_patterns.top_topics
                )
                lines.append(f"- 高频主题：{topics}")
        lines.append("")

        lines.append("### 技能有效性")
        for ev in self.skill_evaluations:
            icon = "✅" if ev.recommendation == "keep" else "⚠️" if ev.recommendation == "improve" else "💤"
            lines.append(
                f"- `{ev.skill_name}`：使用 {ev.usage_count} 次，"
                f"成功率 {ev.success_rate:.0%} {icon}"
            )
        lines.append("")

        # v2.5: source_type distribution
        if self.source_type_distribution:
            lines.append("### 技能来源分布")
            for st, count in self.source_type_distribution.items():
                lines.append(f"- {st}: {count}")
            lines.append("")

        # v2.5: external skills activity
        if self.external_skills_activity:
            lines.append("### 外部技能活跃度")
            for item in self.external_skills_activity:
                lines.append(f"- `{item['name']}`: {item['status']}")
            lines.append("")

        # v2.5: duplicates
        if self.duplicate_groups:
            lines.append("### 技能重复度")
            for dg in self.duplicate_groups:
                names = ", ".join(f"`{n}`" for n in dg.skills)
                lines.append(f"- {names}: {dg.overlap_reason}")
            lines.append("")

        lines.append("### 记忆矛盾")
        lines.append(f"- 检测到 {self.contradictions_detected} 处矛盾")
        lines.append(f"- 标记了 {self.stale_items} 条过时内容")
        lines.append("")

        if self.suggestions:
            lines.append("### 改进建议")
            for s in self.suggestions:
                lines.append(f"- {s}")

        return "\n".join(lines)


# ═══════════════════════════════════════════════
# CuratorReflector
# ═══════════════════════════════════════════════

class CuratorReflector:
    """Periodic reflection: analyze, evaluate, suggest.

    Designed to run via Cron (weekly, e.g., Sunday 3:00 AM).
    """

    def __init__(
        self,
        backend: "MemoryBackend",
        skills_dir: str,
        profile_id: str,
        *,
        idle_days: int = 30,
        archive_days: int = 60,
        runtime_db_path: str = "~/.shepherd/data/runtime.db",
    ):
        self.backend = backend
        self.skills_dir = Path(skills_dir)
        self.profile_id = profile_id
        self.idle_days = idle_days
        self.archive_days = archive_days
        self.runtime_db_path = os.path.expanduser(runtime_db_path)

    async def reflect(self, *, period: str = "") -> ReflectionReport:
        """Run a full reflection cycle.

        Args:
            period: ISO week string (e.g., "2026-W27"). Auto-detected if empty.

        Returns:
            Complete ReflectionReport.
        """
        if not period:
            period = self._current_week()

        report = ReflectionReport(
            profile_id=self.profile_id,
            generated_at=datetime.now().isoformat(),
            period=period,
        )

        # 1. Session patterns
        report.session_patterns = await self._analyze_sessions()

        # Empty session guard: skip deep analysis when no new sessions
        if report.session_patterns.total_sessions == 0:
            logger.info(
                "CuratorReflector: no sessions since last review, skipping deep analysis"
            )
            return report  # skill_evaluations stays empty list

        # 2. Skill evaluations (with v2.5 enhancements)
        report.skill_evaluations = await self._evaluate_skills()
        report.source_type_distribution = self._compute_source_distribution(
            report.skill_evaluations
        )
        report.duplicate_groups = await self._detect_duplicates(
            report.skill_evaluations
        )
        report.external_skills_activity = await self._check_external_activity()

        # 3. Memory contradictions
        report.contradictions_detected = await self._count_contradictions()

        # 4. Stale items
        report.stale_items = await self._mark_stale()

        # 5. Suggestions
        report.suggestions = await self._generate_suggestions(report)

        logger.info(
            "CuratorReflector: %d skills, %d contradictions, %d stale",
            len(report.skill_evaluations),
            report.contradictions_detected,
            report.stale_items,
        )

        return report

    # ── Session Analysis ──────────────────────────

    async def _analyze_sessions(self) -> SessionPattern:
        """Analyze recent session patterns from runtime.db sessions table.

        Counts sessions created since the last learning review completed,
        or falls back to the last 6 hours on first run.

        ``avg_turns`` 口径 · Definition of a turn:
        **轮 = 一次用户输入**，即 ``messages`` 表里 ``role='user'`` 的行数
        （与 ``gateway/review_agent.py`` 的 ``count_turn`` 同口径）。
        写入点 = gateway 落 ``messages`` 时写 ``role``（``SessionManager``）；
        读取点 = 本函数的聚合查询。

        ⚠️ 此前 ``avg_turns`` 是**写死的 0.0**（有写入点、无读取点）⇒ 报告里
        「平均 0.0 轮/次」恒定不变。不是 turns 没被记录，是从来没人读。
        """
        runtime_db = self.runtime_db_path
        if not os.path.isfile(runtime_db):
            logger.debug("runtime.db not found at %s, returning zero sessions", runtime_db)
            return SessionPattern(total_sessions=0, avg_turns=0.0, top_topics=[])

        conn = sqlite3.connect(runtime_db)
        conn.row_factory = sqlite3.Row
        try:
            # Try to find the last completed review time from cron_run_log
            last = conn.execute(
                "SELECT completed_at FROM cron_run_log "
                "WHERE job_id='sys-curator' AND status='ok' "
                "ORDER BY completed_at DESC LIMIT 1"
            ).fetchone()
            since = last["completed_at"] if last else None

            if since:
                window_sql = "created_at > ?"
                window_args: tuple = (since,)
            else:
                # First run — no cron_run_log record yet, fallback to last 6 hours
                window_sql = "created_at > datetime('now', '-6 hours', 'localtime')"
                window_args = ()

            row = conn.execute(
                f"SELECT COUNT(*) as cnt FROM sessions WHERE {window_sql}",
                window_args,
            ).fetchone()
            total = row["cnt"] if row else 0

            # avg_turns 与 total_sessions 取**同一个窗口、同一批会话**（两个数字
            # 同源，不分叉）：LEFT JOIN 让「窗口内的每个会话」都恰好贡献一项，
            # 没有用户消息的会话记 0 轮。
            avg_turns = 0.0
            if total:
                agg = conn.execute(
                    f"""SELECT AVG(COALESCE(u.turns, 0)) AS avg_turns
                          FROM sessions s
                          LEFT JOIN (
                              SELECT session_id, COUNT(*) AS turns
                                FROM messages
                               WHERE role = 'user'
                               GROUP BY session_id
                          ) u ON u.session_id = s.id
                         WHERE s.{window_sql}""",
                    window_args,
                ).fetchone()
                if agg and agg["avg_turns"] is not None:
                    avg_turns = float(agg["avg_turns"])

            return SessionPattern(
                total_sessions=total, avg_turns=avg_turns, top_topics=[]
            )
        except Exception as exc:
            logger.warning("_analyze_sessions: query failed: %s", exc)
            return SessionPattern(total_sessions=0, avg_turns=0.0, top_topics=[])
        finally:
            conn.close()

    # ── Skill Evaluation (v2.5 enhanced) ──────────

    async def _evaluate_skills(self) -> list[SkillEvaluation]:
        """Evaluate each skill by usage and success rate."""
        evaluations: list[SkillEvaluation] = []

        if not self.skills_dir.is_dir():
            return evaluations

        for skill_dir in self.skills_dir.iterdir():
            if not skill_dir.is_dir():
                continue
            skill_md = skill_dir / "SKILL.md"
            if not skill_md.exists():
                continue

            name = skill_dir.name

            # Parse source_type from frontmatter
            source_type = self._parse_source_type(skill_md)

            # Count usage (placeholder — real impl queries trajectory DB)
            usage = await self._count_skill_usage(name)

            recommendation = "keep"
            if usage["total"] == 0:
                recommendation = "idle"

            evaluations.append(SkillEvaluation(
                skill_name=name,
                usage_count=usage["total"],
                success_rate=usage.get("success_rate", 1.0),
                recommendation=recommendation,
                source_type=source_type,
                last_used=usage.get("last_used", ""),
            ))

        return evaluations

    def _compute_source_distribution(
        self, evaluations: list[SkillEvaluation]
    ) -> dict[str, int]:
        """Count skills by source_type."""
        counts: dict[str, int] = Counter()
        for ev in evaluations:
            counts[ev.source_type] += 1
        return dict(counts)

    async def _detect_duplicates(
        self, evaluations: list[SkillEvaluation]
    ) -> list[DuplicateGroup]:
        """Detect skills with potentially overlapping functionality.

        Simple heuristic: skills with similar names (prefix match).
        In production, this could use embedding similarity.
        """
        groups: list[DuplicateGroup] = []
        seen: set[str] = set()

        for i, ev_a in enumerate(evaluations):
            for ev_b in evaluations[i + 1 :]:
                # Simple prefix overlap check
                a_parts = set(ev_a.skill_name.split("-"))
                b_parts = set(ev_b.skill_name.split("-"))
                overlap = a_parts & b_parts
                if len(overlap) >= 2 and len(overlap) / max(len(a_parts), len(b_parts)) > 0.5:
                    key = tuple(sorted([ev_a.skill_name, ev_b.skill_name]))
                    if key not in seen:
                        seen.add(key)
                        groups.append(DuplicateGroup(
                            skills=list(key),
                            overlap_reason=f"共享词根: {', '.join(overlap)}",
                        ))

        return groups

    async def _check_external_activity(self) -> list[dict]:
        """Check activity of externally imported skills."""
        results: list[dict] = []
        for skill_dir in self.skills_dir.iterdir():
            if not skill_dir.is_dir():
                continue
            skill_md = skill_dir / "SKILL.md"
            if not skill_md.exists():
                continue
            source_type = self._parse_source_type(skill_md)
            if source_type in ("imported", "adapted"):
                usage = await self._count_skill_usage(skill_dir.name)
                status = "active" if usage["total"] > 0 else "dormant"
                results.append({
                    "name": skill_dir.name,
                    "source_type": source_type,
                    "status": status,
                    "usage_count": usage["total"],
                })
        return results

    # ── Contradictions ────────────────────────────

    async def _count_contradictions(self) -> int:
        """Count memories flagged as contradictory."""
        # Query the DB for contradiction_flag=1
        with self.backend._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM memories WHERE contradiction_flag = 1"
            ).fetchone()
            return row[0] if row else 0

    # ── Stale Items ───────────────────────────────

    async def _mark_stale(self) -> int:
        """Archive items that haven't been accessed in archive_days."""
        cutoff = (datetime.now() - timedelta(days=self.archive_days)).isoformat()
        with self.backend._connect() as conn:
            cur = conn.execute(
                """UPDATE memories
                   SET status = 'archived', updated_at = datetime('now', 'localtime')
                   WHERE status = 'active'
                     AND last_accessed < ?""",
                (cutoff,),
            )
            return cur.rowcount

    # ── Suggestions ───────────────────────────────

    async def _generate_suggestions(self, report: ReflectionReport) -> list[str]:
        """Generate actionable improvement suggestions."""
        suggestions: list[str] = []

        # Idle skills → suggest review
        idle = [e for e in report.skill_evaluations if e.recommendation == "idle"]
        if idle:
            names = ", ".join(f"`{e.skill_name}`" for e in idle[:3])
            suggestions.append(f"闲置技能（30天未使用）：{names}，建议归档")

        # Contradictions → suggest review
        if report.contradictions_detected > 0:
            suggestions.append(
                f"检测到 {report.contradictions_detected} 处记忆矛盾，建议审查"
            )

        # Duplicates → suggest merge
        if report.duplicate_groups:
            suggestions.append(
                f"发现 {len(report.duplicate_groups)} 组可能重复的技能，建议合并"
            )

        # Dormant external → suggest update check
        dormant = [
            item for item in report.external_skills_activity
            if item["status"] == "dormant"
        ]
        if dormant:
            names = ", ".join(f"`{d['name']}`" for d in dormant[:3])
            suggestions.append(f"外部技能长期未使用：{names}，建议检查是否需要更新源")

        return suggestions

    # ── Helpers ───────────────────────────────────

    @staticmethod
    def _current_week() -> str:
        """Return current ISO week string like '2026-W27'."""
        now = datetime.now()
        iso = now.isocalendar()
        return f"{iso[0]}-W{iso[1]:02d}"

    @staticmethod
    def _parse_source_type(skill_md_path: Path) -> str:
        """Parse source_type from skill frontmatter."""
        try:
            content = skill_md_path.read_text(encoding="utf-8")
            for line in content.split("\n"):
                if "source_type:" in line:
                    return line.split(":", 1)[1].strip().strip('"').strip("'")
        except Exception:
            pass
        return "unknown"

    async def _count_skill_usage(self, skill_name: str) -> dict:
        """Count skill usage from learning_events table.

        Placeholder — in production, queries trajectory/cache DB.
        """
        try:
            with self.backend._connect() as conn:
                # Check if learning_events table exists
                tables = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='learning_events'"
                ).fetchall()
                if not tables:
                    return {"total": 0, "success_rate": 1.0, "last_used": ""}

                row = conn.execute(
                    """SELECT COUNT(*) as total
                       FROM learning_events
                       WHERE event_type = 'skill_generated'
                         AND summary_json LIKE ?""",
                    (f"%{skill_name}%",),
                ).fetchone()
                return {
                    "total": row[0] if row else 0,
                    "success_rate": 1.0,
                    "last_used": "",
                }
        except Exception:
            return {"total": 0, "success_rate": 1.0, "last_used": ""}
