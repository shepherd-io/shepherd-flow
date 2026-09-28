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


def _default_audit_db_path() -> str:
    """审计库路径 —— 复用 SelfGuard 的单一真源。

    Audit DB path — reuse SelfGuard's single source of truth. 惰性导入
    （懒导入保持本模块 import 轻量），且**不**再平行硬编码第二份默认值。
    """
    try:
        from ..security.self_guard import audit_db_path as _sg_audit_db_path

        return _sg_audit_db_path()
    except Exception:  # noqa: BLE001 — 兜底不得让复盘崩
        return os.path.expanduser(
            os.environ.get("SHEPHERD_AUDIT_DB_PATH", "~/.shepherd/data/audit.db")
        )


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
        skills_dir: "str | list[str] | tuple[str, ...]",
        profile_id: str,
        *,
        idle_days: int = 30,
        archive_days: int = 60,
        runtime_db_path: str = "~/.shepherd/data/runtime.db",
        audit_db_path: str = "",
    ):
        self.backend = backend
        # 技能扫描根 · Skill scan roots —— 接受单个或多个目录（优先级顺序
        # L3 专属 → L2 共享 → L1 内置）。传单个字符串时行为与旧版逐字一致。
        # Accept one root or several, in priority order. A single string keeps
        # the exact legacy behaviour (back-compat).
        if isinstance(skills_dir, (list, tuple)):
            dirs = [Path(d) for d in skills_dir if d]
        else:
            dirs = [Path(skills_dir)] if skills_dir else []
        self.skills_dirs: list[Path] = dirs
        self.skills_dir = dirs[0] if dirs else Path("")  # 向后兼容 · back-compat
        self.profile_id = profile_id
        self.idle_days = idle_days
        self.archive_days = archive_days
        self.runtime_db_path = os.path.expanduser(runtime_db_path)
        # 使用量数据源 · Usage source —— 工具审计库（skill_view 调用留痕）。
        # 空 ⇒ 运行时解析（SHEPHERD_AUDIT_DB_PATH → ~/.shepherd/data/audit.db）。
        self.audit_db_path = (
            os.path.expanduser(audit_db_path) if audit_db_path else _default_audit_db_path()
        )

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

    def _iter_skill_dirs(self) -> list[Path]:
        """跨全部扫描根列出技能目录，按优先级去重（先到先得）。

        Skill dirs across **all** roots, deduped by name in priority order:
        L3 wins over L2 wins over L1 —— 与 ``skill_view`` 的遮蔽语义一致
        （同名的下层技能被上层遮蔽，只评估一次）。
        """
        seen: set[str] = set()
        found: list[Path] = []
        for root in self.skills_dirs:
            if not root.is_dir():
                continue
            for skill_dir in sorted(root.iterdir(), key=lambda p: p.name):
                if not skill_dir.is_dir():
                    continue
                if not (skill_dir / "SKILL.md").exists():
                    continue
                if skill_dir.name in seen:
                    continue
                seen.add(skill_dir.name)
                found.append(skill_dir)
        return found

    def _decide_recommendation(self, usage: dict, skill_md: Path) -> str:
        """闲置判定 —— **有数据才判，判不了就不判**。

        Idle decision — never assert on missing data. 旧实现把「查不到使用记录」
        当成「闲置」，源头是一张恒空的表；新实现要求数据源可用。

        判据 · Rules:
          - 数据源不可用 ⇒ ``keep``（不冤判）
          - 有调用且最近一次在 ``idle_days`` 内 ⇒ ``keep``
          - 有调用但最近一次已超 ``idle_days`` ⇒ ``idle``
          - 从未调用：以 ``SKILL.md`` 的 mtime 作年龄代理，超 ``idle_days`` ⇒
            ``idle``（刚新建、还没用过的技能不会被冤判）
        """
        if not usage.get("available", True):
            return "keep"

        now = datetime.now()
        if usage.get("total", 0) > 0:
            last_used = usage.get("last_used", "")
            if not last_used:
                return "keep"
            try:
                last_dt = datetime.fromisoformat(last_used)
            except ValueError:
                return "keep"
            return "idle" if (now - last_dt).days > self.idle_days else "keep"

        # 从未调用 —— 用技能文件年龄兜底 · Never called: fall back to file age.
        try:
            age_days = (now - datetime.fromtimestamp(skill_md.stat().st_mtime)).days
        except OSError:
            return "keep"
        return "idle" if age_days > self.idle_days else "keep"

    async def _evaluate_skills(self) -> list[SkillEvaluation]:
        """Evaluate each skill by usage and success rate."""
        evaluations: list[SkillEvaluation] = []

        for skill_dir in self._iter_skill_dirs():
            skill_md = skill_dir / "SKILL.md"
            name = skill_dir.name

            # Parse source_type from frontmatter
            source_type = self._parse_source_type(skill_md)

            # 使用量取自工具审计库 · Usage comes from the tool-audit DB
            usage = await self._count_skill_usage(name)

            evaluations.append(SkillEvaluation(
                skill_name=name,
                usage_count=usage["total"],
                success_rate=usage.get("success_rate", 1.0),
                recommendation=self._decide_recommendation(usage, skill_md),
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
        """Check activity of externally imported skills.

        跨全部扫描根（与技能评估同源）· Scans across **all** roots, same as
        ``_evaluate_skills`` —— 单一实现，避免两处口径漂移。
        """
        results: list[dict] = []
        for skill_dir in self._iter_skill_dirs():
            source_type = self._parse_source_type(skill_dir / "SKILL.md")
            if source_type in ("imported", "adapted"):
                usage = await self._count_skill_usage(skill_dir.name)
                if not usage.get("available", True):
                    status = "unknown"  # 数据源缺失 ⇒ 不判 dormant
                else:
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
        # 阈值取自配置（不再硬编码「30 天」）· Threshold from config, not hardcoded.
        idle = [e for e in report.skill_evaluations if e.recommendation == "idle"]
        if idle:
            names = ", ".join(f"`{e.skill_name}`" for e in idle[:3])
            suggestions.append(
                f"闲置技能（{self.idle_days}天未使用）：{names}，建议归档"
            )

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
        """统计技能使用 —— 查**工具审计库**（``skill_view`` 调用留痕）。

        Count skill usage from the tool-audit DB.

        🔴 修复 · Fix: 旧实现数的是 ``learning_events`` 里
        ``event_type='skill_generated'`` 的事件条数 —— 该事件**全代码库只读不写**
        （写入侧只写 ``reflection_run``），任何真实部署都恒为 0 ⇒ **每个技能一律被
        判「闲置」**；且 ``last_used`` 恒为空串，建议文案里的「30 天」纯属硬编码、
        没有任何数据来源。旧 docstring 自己写着 ``Placeholder``。

        新口径 · New definition:
          使用 = ``tool_audit`` 中 ``tool_name='skill_view'`` 且
          ``json_extract(params_json,'$.name') = skill_name`` 的调用次数；
          ``last_used`` = 最近一次调用的本地时间（ISO 字符串）。

        Returns:
            ``{"total": int, "success_rate": float, "last_used": str,
            "available": bool}`` —— ``available=False`` 表示数据源缺失/不可读，
            调用方**不得**据此判闲置（区别于「确实没用过」）。
        """
        path = self.audit_db_path
        if not path or not os.path.isfile(path):
            logger.debug("audit.db not found at %s — usage unknown", path)
            return {"total": 0, "success_rate": 1.0, "last_used": "", "available": False}

        try:
            # 只读打开：复盘绝不可写审计库（审计库是铁底线保护对象）。
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                row = conn.execute(
                    """SELECT COUNT(*) AS total, MAX(created_at) AS last_ts
                         FROM tool_audit
                        WHERE tool_name = 'skill_view'
                          AND json_valid(params_json)
                          AND json_extract(params_json, '$.name') = ?""",
                    (skill_name,),
                ).fetchone()
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 — 读不到就如实报「不知道」
            logger.warning("_count_skill_usage: audit query failed: %s", exc)
            return {"total": 0, "success_rate": 1.0, "last_used": "", "available": False}

        total = int(row[0] or 0) if row else 0

        # ``created_at`` 是 epoch 秒（REAL）· stored as epoch seconds.
        last_used = ""
        last_ts = row[1] if row else None
        if last_ts is not None:
            try:
                last_used = datetime.fromtimestamp(float(last_ts)).isoformat(
                    timespec="seconds"
                )
            except (TypeError, ValueError, OSError):
                last_used = ""

        return {
            "total": total,
            "success_rate": 1.0,
            "last_used": last_used,
            "available": True,
        }
