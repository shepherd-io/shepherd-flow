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
from typing import Optional, Sequence, TYPE_CHECKING, cast

from .profile_scope import (
    ACTION_ARCHIVE_LEGACY,
    ACTION_ARCHIVE_STALE,
    LEGACY_UNATTRIBUTED,
    OUTCOME_APPLIED,
    ProfileScopeError,
    clean_profile_id,
    require_cross_profile_authorization,
    record_scope_audit,
)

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


def _default_usage_json_path() -> str:
    """隐式加载 sidecar 路径 —— 复用 UsageTracker 的单一真源。

    Implicit-load sidecar path. **实例级归属**（不是按单个 agent）：该文件位于
    ``$SHEPHERD_HOME/skills/.usage.json`` —— L2 共享技能根，同实例的所有 profile
    共用一份统计。复盘按 profile 跑，但技能活跃度是**整实例**的事实，故共用一份
    即可（用户裁决：按整个实例归属判断，不必按单个智能体分片）。
    """
    try:
        from ..paths import get_user_skills_dir

        return os.path.join(get_user_skills_dir(), ".usage.json")
    except Exception:  # noqa: BLE001
        return os.path.expanduser(
            os.environ.get("SHEPHERD_HOME", "~/.shepherd") + "/skills/.usage.json"
        )


def _to_naive_local(ts: str) -> datetime | None:
    """把两种来源的时间串统一成**本地朴素** datetime 以便比较。

    两个数据源的时间格式不同：审计库出的是 ``YYYY-MM-DDTHH:MM:SS``（无时区，
    本地时间），``.usage.json`` 出的是 ``...+0800``（带偏移）。直接比较字符串
    或做 aware/naive 相减都会错/炸 —— 先归一到本地朴素时间。
    """
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone().replace(tzinfo=None)
    return dt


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
    """Evaluation of a single skill's effectiveness.

    ``evidence_scope`` 记录使用量数据的**来源口径**（``instance`` = 整实例共享
    的审计库 / ``.usage.json``，没有 profile 维度）。个人复盘不得拿实例级指标
    作判断依据 —— 见 :data:`REVIEW_SCOPE_PERSONAL`。
    """

    skill_name: str
    usage_count: int = 0
    success_rate: float = 0.0
    recommendation: str = "keep"  # 'keep' | 'idle' | 'improve' | 'archive'
    source_type: str = "unknown"  # 'generated' | 'imported' | 'adapted'
    last_used: str = ""
    notes: str = ""
    evidence_scope: str = "instance"  # 'instance' | 'profile'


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
    review_scope: str = "instance"  # 'instance' | 'personal'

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

#: 「会话窗口未指定」哨兵 · Sentinel for「caller did not pass a window」——
#: 与显式 ``None``（= 确实没有任何历史水位线）区分开：
#: 未指定 ⇒ 自己去读持久化复盘时钟；显式 ``None`` ⇒ 这一轮没有素材窗口。
#: （类型上假装是 ``datetime``：运行期就是本对象的身份，判据一律用 ``is``。）
_UNSET_WINDOW: datetime = cast(datetime, object())

#: 复盘作用域 · Review scope.
#: ``personal`` = per-profile 个人复盘：读/写严格限本 profile；技能评估只看本
#: profile 私有目录，且**不拿实例级指标出判定**（审计库 / ``.usage.json`` 没有
#: profile 维度 ⇒ 不能作为个人复盘判断依据）。
#: ``instance`` = 保留既有口径（整实例评估；直接构造本类的既有调用方与测试）。
REVIEW_SCOPE_INSTANCE = "instance"
REVIEW_SCOPE_PERSONAL = "personal"
REVIEW_SCOPES: tuple[str, ...] = (REVIEW_SCOPE_INSTANCE, REVIEW_SCOPE_PERSONAL)

#: 个人复盘不拿实例级使用量做判定的说明 · Why no verdict in personal scope.
_PERSONAL_SCOPE_NO_VERDICT_NOTE = (
    "usage metrics are instance-scoped (no profile dimension); "
    "personal review does not issue a verdict"
)

#: 过时记忆归档窗口默认值（天）· Default archive window (days).
DEFAULT_ARCHIVE_DAYS = 60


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
        archive_days: int = DEFAULT_ARCHIVE_DAYS,
        runtime_db_path: str = "~/.shepherd/data/runtime.db",
        audit_db_path: str = "",
        usage_json_path: str = "",
        window_since: "datetime | None | object" = _UNSET_WINDOW,
        review_scope: str = REVIEW_SCOPE_INSTANCE,
        profile_skills_dir: str = "",
    ):
        self.backend = backend
        # 技能扫描根 · Skill scan roots —— 接受单个或多个目录（优先级顺序
        # L3 专属 → L2 共享 → L1 内置）。传单个字符串时行为与旧版逐字一致。
        # Accept one root or several, in priority order. A single string keeps
        # the exact legacy behaviour (back-compat).
        if review_scope not in REVIEW_SCOPES:
            raise ValueError(f"unknown review_scope: {review_scope!r}")
        self.review_scope = review_scope
        if isinstance(skills_dir, (list, tuple)):
            dirs = [Path(d) for d in skills_dir if d]
        else:
            dirs = [Path(skills_dir)] if skills_dir else []
        # 个人复盘只评估**本 profile 的私有目录**：共享 L2/L1 技能的使用指标是
        # 实例级的（别的 profile 也会用），拿来给个人复盘做判定 = 跨 profile 混读。
        if review_scope == REVIEW_SCOPE_PERSONAL:
            personal_dir = profile_skills_dir or (str(dirs[0]) if dirs else "")
            dirs = [Path(personal_dir)] if personal_dir else []
        self.skills_dirs: list[Path] = dirs
        self.skills_dir = dirs[0] if dirs else Path("")  # 向后兼容 · back-compat
        self.profile_id = profile_id
        self.idle_days = idle_days
        self.archive_days = archive_days
        self.runtime_db_path = os.path.expanduser(runtime_db_path)
        # 使用量数据源 · Usage sources —— 两条腿，缺一不可：
        #   ① 显式调用：工具审计库 ``skill``（``action="view"``）留痕（agent 主动读技能）
        #   ② 隐式加载：``.usage.json`` 的 ``load_count``（框架把正文注入上下文）
        # 只认其中一条会漏计（旧实现只认 ①，且连 ① 都没查对表）。
        # 空 ⇒ 运行时解析（SHEPHERD_AUDIT_DB_PATH / $SHEPHERD_HOME/skills/.usage.json）。
        self.audit_db_path = (
            os.path.expanduser(audit_db_path) if audit_db_path else _default_audit_db_path()
        )
        self.usage_json_path = (
            os.path.expanduser(usage_json_path) if usage_json_path else _default_usage_json_path()
        )
        # 会话窗口起点（水位线）· Session window start —— ``_UNSET_WINDOW``
        # ⇒ 运行时自取（见 ``_analyze_sessions``）；显式 ``None`` ⇒ 无水位线。
        self.window_since = window_since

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
            review_scope=self.review_scope,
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

        窗口 = 自**上次复盘**以来（水位线，与 ``gateway/learning_task`` 的触发判据
        同源同口径），没有水位线 ⇒ 0 会话。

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

        # 读路径严格限本 profile：没给 profile ⇒ fail closed（0 会话），
        # 绝不退回「全员会话聚合」（issue #89 的形态）。
        profile_id = clean_profile_id(self.profile_id)
        if not profile_id:
            logger.warning(
                "_analyze_sessions: empty profile_id — refusing to count instance-wide"
            )
            return SessionPattern(total_sessions=0, avg_turns=0.0, top_topics=[])

        since = self.window_since
        if since is _UNSET_WINDOW:
            # 水位线只有一处实现（``learning_task.review_watermark_at``，函数内
            # 导入避免 learning → gateway 的模块级环）。旧实现读
            # ``cron_run_log.sys-curator`` —— 旧 cron 回路的遗迹，旧回路停摆后
            # 窗口冻死 ⇒「会话 N 次」永远停在同一批会话上。
            from ..gateway.learning_task import review_watermark_at

            since = review_watermark_at(self.profile_id, db_path=runtime_db)

        if since is None:
            # 首次运行 / 没有任何历史水位线 ⇒ 静默 0：宁可这一轮报空，
            # 也不用「最近 6 小时」这种滑动窗口（每轮都看见同一批会话）。
            return SessionPattern(total_sessions=0, avg_turns=0.0, top_topics=[])

        conn = sqlite3.connect(runtime_db)
        conn.row_factory = sqlite3.Row
        try:
            # 计数口径与触发判据**同源**（只数根会话、排除执行体会话）：
            # 两个「新会话数」各算一套 = 统计行与判据对不上。
            from ..gateway.learning_task import session_count_clause

            exclude = session_count_clause(conn)
            since_text = since.strftime("%Y-%m-%d %H:%M:%S")
            window_sql = "created_at > ? AND profile_id = ?"
            window_args: tuple = (since_text, profile_id)
            if exclude:
                window_sql += " AND " + exclude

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
                agg_sql = (
                    "SELECT AVG(COALESCE(u.turns, 0)) AS avg_turns "
                    "FROM sessions s "
                    "LEFT JOIN ("
                    "  SELECT session_id, COUNT(*) AS turns FROM messages "
                    "   WHERE role = 'user' GROUP BY session_id"
                    ") u ON u.session_id = s.id "
                    "WHERE s.created_at > ? AND s.profile_id = ?"
                )
                if exclude:
                    agg_sql += " AND " + exclude
                agg = conn.execute(agg_sql, window_args).fetchone()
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
        L3 wins over L2 wins over L1 —— 与 ``skill``（``action="view"``）的遮蔽语义一致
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
          - 有使用（显式读技能 ∪ 隐式加载）且最近一次在 ``idle_days`` 内
            ⇒ ``keep``
          - 有使用但最近一次已超 ``idle_days`` ⇒ ``idle``
          - 从未使用：以 ``SKILL.md`` 的 mtime 作年龄代理，超 ``idle_days`` ⇒
            ``idle``（刚新建、还没用过的技能不会被冤判）
        """
        if not usage.get("available", True):
            return "keep"

        now = datetime.now()
        if usage.get("total", 0) > 0:
            last_used = usage.get("last_used", "")
            if not last_used:
                return "keep"
            # 归一成本地朴素时间再比：两来源时区表示不同（审计库无偏移、
            # .usage.json 带 +0800），直接相减可能 aware/naive 混算 ⇒ TypeError。
            last_dt = _to_naive_local(last_used)
            if last_dt is None:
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

            if self.review_scope == REVIEW_SCOPE_PERSONAL:
                # 实例级使用量指标不能作为个人复盘的判断依据（没有 profile 维度）：
                # 个人复盘只如实带出统计，不出「闲置 ⇒ 建议归档」这类判定。
                recommendation = "keep"
                notes = _PERSONAL_SCOPE_NO_VERDICT_NOTE
            else:
                recommendation = self._decide_recommendation(usage, skill_md)
                notes = ""

            evaluations.append(SkillEvaluation(
                skill_name=name,
                usage_count=usage["total"],
                success_rate=usage.get("success_rate", 1.0),
                recommendation=recommendation,
                source_type=source_type,
                last_used=usage.get("last_used", ""),
                notes=notes,
                evidence_scope="instance",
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
                if self.review_scope == REVIEW_SCOPE_PERSONAL:
                    # 个人复盘不拿实例级指标判「活跃 / 休眠」
                    status = "unknown"
                elif not usage.get("available", True):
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
        """Count memories flagged as contradictory (**本 profile 的**).

        写/读路径强制带 profile 范围：只数 ``agent_profile`` = 本 profile 的行。
        没给 profile ⇒ fail closed（0），缺失归属的旧数据不归任何个人复盘。
        """
        profile_id = clean_profile_id(self.profile_id)
        if not profile_id:
            logger.warning(
                "_count_contradictions: empty profile_id — refusing instance-wide count"
            )
            return 0
        with self.backend._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM memories "
                "WHERE contradiction_flag = 1 AND agent_profile = ?",
                (profile_id,),
            ).fetchone()
            return int(row[0]) if row else 0

    # ── Stale Items ───────────────────────────────

    async def _mark_stale(self) -> int:
        """Archive **本 profile 的** items that haven't been accessed in archive_days.

        写路径强制带 profile 范围（fail closed）：

        - 只更新 ``agent_profile = 本 profile`` 的行 —— 一个 profile 的复盘
          绝不能归档别的 profile 的记忆（issue #89 的写路径根因）；
        - ``profile_id`` 为空 ⇒ 拒绝写（返回 0），不退回「全员归档」；
        - 缺失归属的旧数据（``agent_profile IS NULL`` / 空串）**不在这里清理**，
          需 owner 显式走 :func:`archive_legacy_unattributed_memories`。
        """
        profile_id = clean_profile_id(self.profile_id)
        if not profile_id:
            logger.warning(
                "_mark_stale: empty profile_id — refusing instance-wide archive"
            )
            return 0
        cutoff = (datetime.now() - timedelta(days=self.archive_days)).isoformat()
        with self.backend._connect() as conn:
            return archive_stale_memories_for_profile(conn, profile_id, cutoff)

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
        """统计技能使用 —— **两条腿合并**：显式调用 ∪ 隐式加载。

        Count skill usage from **both** sources.

        🔴 修复史 · Fix history（两次，别只记住后一次）:

        1. 旧实现数的是 ``learning_events`` 里 ``event_type='skill_generated'``
           的事件条数 —— 该事件**全代码库只读不写**（写入侧只写
           ``reflection_run``），任何真实部署都恒为 0 ⇒ **每个技能一律被判
           「闲置」**；且 ``last_used`` 恒为空串，文案里的「30 天」纯属硬编码。
        2. 上一版改查 ``tool_audit`` 的技能读痕（当时工具名是 ``skill_view``）——
           对了，但只覆盖**显式调用**；框架**隐式加载**（流程步骤注入 / 领域清单
           注入）不留痕 ⇒ 靠流程触发的技能仍被冤判闲置。

        当前口径 · Current definition::

            total     = skill(action="view") 次数（显式） + load_count（隐式加载）
            last_used = 两者较晚的那个（归一成本地时间后比较）

        ``available`` 语义（严格 · strict）：**所有**数据源都可读才 ``True``。
        任一条腿不可读 ⇒ ``False`` ⇒ 调用方**不得**判闲置。为什么不是「任一可读
        即可」：``total == 0`` 的结论是「**从未使用**」——只要有一路的数据是
        「不知道」（审计库被删/换库、sidecar 损坏），「从未」就不成立 ⇒ 必须
        保守。宁可漏判闲置，不可冤判「闲置」把在用的技能归档掉。

        Returns:
            ``{"total": int, "success_rate": float, "last_used": str,
            "available": bool, "explicit": int, "implicit": int}``
        """
        explicit = self._count_explicit_views(skill_name)
        implicit = self._count_implicit_loads(skill_name)

        available = bool(explicit["available"] and implicit["available"])
        total = int(explicit["total"]) + int(implicit["total"])

        dt_ex = _to_naive_local(explicit["last_used"])
        dt_im = _to_naive_local(implicit["last_used"])
        latest = max((d for d in (dt_ex, dt_im) if d is not None), default=None)

        return {
            "total": total,
            "success_rate": 1.0,
            "last_used": latest.isoformat(timespec="seconds") if latest else "",
            "available": available,
            "explicit": int(explicit["total"]),
            "implicit": int(implicit["total"]),
        }

    def _count_explicit_views(self, skill_name: str) -> dict:
        """显式调用来源 —— ``tool_audit`` 里 ``skill``（``action="view"``）的次数。

        只读打开：复盘绝不可写审计库（审计库是铁底线保护对象）。

        ⚠️ 旧工具名 ``skill_view`` 的**历史审计行仍然算数**：三工具合并成
        ``skill`` 后，升级前的读痕若被排除，在用的技能会被从「有使用」掉回
        「从未使用」⇒ 冤判闲置（正是本函数要防的那类错误）。

        两条来路的形状**不同**，SQL 必须分别认（差一个条件就会静默漏计）：

        - 历史行：``tool_name='skill_view'``，参数里**没有** ``action``
          （读技能本来就是它的全部语义）
        - 合并后：``tool_name='skill'``，``{"action": "view", "name": …}``
          ⇒ 必须显式要求 ``action='view'``，否则 ``create`` / ``patch`` /
          ``archive`` 会被当成「读过这个技能」（写操作不是使用）
        """
        path = self.audit_db_path
        if not path or not os.path.isfile(path):
            logger.debug("audit.db not found at %s — explicit usage unknown", path)
            return {"total": 0, "last_used": "", "available": False}

        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                row = conn.execute(
                    """SELECT COUNT(*) AS total, MAX(created_at) AS last_ts
                         FROM tool_audit
                        WHERE json_valid(params_json)
                          AND json_extract(params_json, '$.name') = ?
                          AND (
                                tool_name = 'skill_view'
                                OR (tool_name = 'skill'
                                    AND json_extract(params_json, '$.action') = 'view')
                              )""",
                    (skill_name,),
                ).fetchone()
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 — 读不到就如实报「不知道」
            logger.warning("_count_explicit_views: audit query failed: %s", exc)
            return {"total": 0, "last_used": "", "available": False}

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

        return {"total": total, "last_used": last_used, "available": True}

    def _count_implicit_loads(self, skill_name: str) -> dict:
        """隐式加载来源 —— ``.usage.json`` 的 ``load_count``（框架注入正文）。

        只读、只认 ``load_count``：**不认** ``hit_count``（scan 命中 ≠ 加载 ——
        「被触发词扫到 / 被列进候选清单」不算用过，用户口径裁决）。文件缺失或
        解析失败 ⇒ ``available=False``（不知道 ≠ 没用过）。
        """
        path = self.usage_json_path
        if not path or not os.path.isfile(path):
            logger.debug("usage sidecar not found at %s — implicit usage unknown", path)
            return {"total": 0, "last_used": "", "available": False}

        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return {"total": 0, "last_used": "", "available": False}
            entry = data.get(skill_name)
            if not isinstance(entry, dict):
                # 文件可读、技能无条目 ⇒ **确实**没有隐式加载记录（≠ 不知道）
                return {"total": 0, "last_used": "", "available": True}
            return {
                "total": int(entry.get("load_count", 0) or 0),
                "last_used": str(entry.get("last_loaded_at", "") or ""),
                "available": True,
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("_count_implicit_loads: read failed: %s", exc)
            return {"total": 0, "last_used": "", "available": False}


# ═══════════════════════════════════════════════
# 记忆写回：profile 限域 + 显式授权的跨 profile 入口
# ═══════════════════════════════════════════════


def archive_stale_memories_for_profile(
    conn: sqlite3.Connection, profile_id: str, cutoff: str
) -> int:
    """归档**单个 profile** 的过时记忆 · Archive stale memories of ONE profile.

    这是复盘写路径的唯一实现（个人复盘与「显式授权跨 profile」路径共用）：
    谓词里**强制**带 ``agent_profile = ?``，因此：

    - 别的 profile 的行永远不被触碰（A 的复盘不能改 B）；
    - 缺失归属的旧数据（``agent_profile IS NULL`` / 空串）不命中；
    - ``profile_id`` 为空 ⇒ 直接返回 0（fail closed，绝不退回全表归档）。
    """
    pid = clean_profile_id(profile_id)
    if not pid:
        return 0
    cur = conn.execute(
        """UPDATE memories
              SET status = 'archived', updated_at = datetime('now', 'localtime')
            WHERE status = 'active'
              AND agent_profile = ?
              AND last_accessed < ?""",
        (pid, cutoff),
    )
    return int(cur.rowcount or 0)


def archive_stale_memories_cross_profile(
    backend: "MemoryBackend",
    *,
    profiles: Sequence[str],
    actor: str,
    archive_days: int = DEFAULT_ARCHIVE_DAYS,
    runtime_db_path: str = "",
    dry_run: bool = False,
) -> dict[str, int]:
    """**显式授权**的跨 profile 归档 · Explicitly-authorized cross-profile archive.

    这是个人复盘**之外**的唯一合法跨 profile 清理想入口：

    - 只有显式声明 ``role: platform-admin`` 的 ``actor`` 可以调用（授权判据见
      :func:`profile_scope.require_cross_profile_authorization`）；
    - 目标必须逐个显式列出，不支持通配 / 空串 / 实例级；
    - 授权与执行结果**逐 profile 留审计痕**（``profile_scope_audit``）；
    - 未授权 ⇒ :class:`ProfileScopeError`（拒绝、不修改），**不是**静默跳过。

    Args:
        backend: 记忆后端（提供 ``_connect``）。
        profiles: 要归档的目标 profile 列表（逐个显式）。
        actor: 发起授权的 profile（其 profile.yaml 必须声明 platform-admin）。
        archive_days: 归档窗口（天）。
        runtime_db_path: 审计库路径覆盖（缺省 = runtime.db）。
        dry_run: 只数不写。

    Returns:
        ``{profile_id: 受影响（或 dry_run 下将受影响）的行数}``。
    """
    targets = require_cross_profile_authorization(
        actor, profiles, action=ACTION_ARCHIVE_STALE, db_path=runtime_db_path
    )
    cutoff = (datetime.now() - timedelta(days=int(archive_days))).isoformat()
    results: dict[str, int] = {}
    with backend._connect() as conn:
        for target in targets:
            if dry_run:
                row = conn.execute(
                    "SELECT COUNT(*) FROM memories WHERE status = 'active' "
                    "AND agent_profile = ? AND last_accessed < ?",
                    (target, cutoff),
                ).fetchone()
                results[target] = int(row[0] or 0) if row else 0
            else:
                results[target] = archive_stale_memories_for_profile(
                    conn, target, cutoff
                )
    # 审计写在数据库提交之后（只记录**真的发生**的事）
    for target, affected in results.items():
        record_scope_audit(
            target_profile=target,
            actor=actor,
            action=ACTION_ARCHIVE_STALE,
            outcome=OUTCOME_APPLIED,
            affected=affected,
            detail={"archive_days": int(archive_days), "dry_run": bool(dry_run)},
            db_path=runtime_db_path,
        )
    return results


def archive_legacy_unattributed_memories(
    backend: "MemoryBackend",
    *,
    actor: str,
    archive_days: int = DEFAULT_ARCHIVE_DAYS,
    runtime_db_path: str = "",
    dry_run: bool = False,
) -> int:
    """**owner 显式处理**缺失归属旧数据 · Owner-explicit cleanup of unattributed rows.

    缺失归属（``agent_profile IS NULL`` / 空串）的记忆**不归任何个人复盘自动
    清理**（保守语义）：个人复盘的写路径命中不了它们。需要 owner 显式处理时走
    本入口 —— 同样要求 platform-admin 授权（否则 :class:`ProfileScopeError`），
    并留一条 ``profile_id=''`` 的审计痕（目标是「缺失归属旧数据」本身）。
    """
    require_cross_profile_authorization(
        actor,
        [],
        action=ACTION_ARCHIVE_LEGACY,
        db_path=runtime_db_path,
        legacy_unattributed=True,
    )
    cutoff = (datetime.now() - timedelta(days=int(archive_days))).isoformat()
    with backend._connect() as conn:
        if dry_run:
            row = conn.execute(
                "SELECT COUNT(*) FROM memories WHERE status = 'active' "
                "AND (agent_profile IS NULL OR TRIM(agent_profile) = '') "
                "AND last_accessed < ?",
                (cutoff,),
            ).fetchone()
            affected = int(row[0] or 0) if row else 0
        else:
            cur = conn.execute(
                "UPDATE memories "
                "   SET status = 'archived', updated_at = datetime('now', 'localtime') "
                " WHERE status = 'active' "
                "   AND (agent_profile IS NULL OR TRIM(agent_profile) = '') "
                "   AND last_accessed < ?",
                (cutoff,),
            )
            affected = int(cur.rowcount or 0)
    record_scope_audit(
        target_profile=LEGACY_UNATTRIBUTED,
        actor=actor,
        action=ACTION_ARCHIVE_LEGACY,
        outcome=OUTCOME_APPLIED,
        affected=affected,
        detail={
            "legacy_unattributed": True,
            "archive_days": int(archive_days),
            "dry_run": bool(dry_run),
        },
        db_path=runtime_db_path,
    )
    return affected
