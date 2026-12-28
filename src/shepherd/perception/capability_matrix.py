"""CapabilityMatrix — automatic capability derivation and agent routing.

Builds a capability matrix from two sources:
1. Profile declarations (``profiles/<id>/profile.yaml`` 的
   ``capabilities.capability_domains``，经 ``load_config_value`` 读 —— 真源是配置)
2. Skill scanning (keyword-based domain extraction from skill directory names)

Provides match_step() for matching step descriptions to the best agent
based on keyword overlap with capability domains.

Design: docs/design/perception.md；声明源与写入约束见
docs/design/profile-registry.md §5.4
"""

from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .. import profile_files as fs
from ..config_loader import load_config_value
from ..paths import get_memory_db_path, get_profiles_dir

logger = logging.getLogger(__name__)

#: 能力域声明的点分键 · Dotted key of the declared capability domains.
#: 用**模块常量**（不是字面量，也不是类属性）：``config_consumers`` 的 AST 扫描认
#: 本模块内的字符串常量，类属性 ``self.X`` 解析不出来 ⇒ 会被误判成死键。
CAPABILITY_DOMAINS_KEY = "capabilities.capability_domains"


# ── Domain keyword map ────────────────────────────────────
# Maps skill directory name prefixes/keywords to capability domains.
# Used when scanning profile skills directories for auto-discovery.
SKILL_KEYWORD_MAP: dict[str, str] = {
    # Feishu/Lark operations
    "lark-": "feishu-operations",
    "feishu-": "feishu-operations",
    "hermes": "feishu-operations",
    # Code review
    "code-review": "code-review",
    "requesting-code-review": "code-review",
    "review": "code-review",
    "debugging": "code-review",
    "test-driven": "code-review",
    # ── 看板域已移除 · Kanban domain removed ──
    # 同 `lens.py`：本框架无可用看板能力，`kanban-*` 技能不存在了，
    # 不再为其派发/匹配能力域。不要重新登记。
    # API tooling
    "api-": "api-tooling",
    # Architecture / design
    "architecture-": "architecture-design",
    "design-qa": "architecture-design",
    "design-m": "architecture-design",
    "design": "architecture-design",
    "process-": "process-design",
    "workflow-": "process-design",
    # Teaching / education
    "english-": "english-teaching",
    "math-": "math-teaching",
    "history-": "history-teaching",
    "teaching": "teaching",
    "education": "teaching",
    # Content / promotion
    "promotion-": "content-creation",
    "content-": "content-creation",
    "article-": "content-creation",
    "blog-": "content-creation",
    "video-": "content-creation",
    "creative": "content-creation",
    "song": "content-creation",
    "spotify": "content-creation",
    "youtube": "content-creation",
    # DevOps
    "devops": "devops",
    "server-": "devops",
    "security-": "devops",
    "deploy-": "devops",
    "gateway-health": "devops",
    "cloud-server": "devops",
    "s6-": "devops",
    # General development
    "github": "code-review",
    "code-": "code-review",
    "debug-": "code-review",
    "test-": "code-review",
    "simplify-code": "code-review",
    "subagent-driven": "code-review",
    "spike": "code-review",
    "plan": "code-review",
    "writing-plans": "code-review",
}

# Step description → domain keywords for matching
STEP_DOMAIN_PATTERNS: dict[str, list[str]] = {
    "feishu-operations": [
        "飞书", "feishu", "lark", "bot", "机器人", "消息", "message",
        "应用", "app", "权限", "permission", "scope", "api",
    ],
    "code-review": [
        "代码", "code", "review", "审查", "bug", "fix", "修复",
        "测试", "test", "单元测试", "重构", "refactor",
    ],
    "architecture-design": [
        "架构", "architecture", "设计", "design", "方案", "系统",
        "结构", "模块", "组件", "component",
    ],
    "process-design": [
        "流程", "process", "workflow", "步骤", "step", "自动化",
        "编排", "orchestration",
    ],
    # 「看板/kanban/任务/task」不再映射到任何域（见 lens.py 同处说明）。
    "api-tooling": [
        "api", "接口", "工具", "tool", "封装", "wrap", "cli",
        "命令", "command",
    ],
    "teaching": [
        "教学", "teach", "学习", "learn", "课程", "course",
    ],
    "content-creation": [
        "文章", "article", "宣传", "promotion", "文案", "copy",
        "视频", "video", "内容", "content", "创作", "create",
    ],
    "devops": [
        "服务器", "server", "部署", "deploy", "安全", "security",
        "配置", "config", "运维", "ops", "监控", "monitor",
    ],
}


@dataclass
class CapabilityEntry:
    """A single capability matrix entry."""
    domain: str
    profile_id: str
    confidence: float
    source: str  # 'profile_declared', 'skill_derived', 'manual'


@dataclass
class MatchResult:
    """Result of matching a step to an agent."""
    profile_id: str
    domain: str
    confidence: float
    candidates: list[tuple[str, str, float]]  # [(profile_id, domain, confidence), ...]


# ── CapabilityMatrix ──────────────────────────────────────

class CapabilityMatrix:
    """Automatic capability derivation and agent routing.

    Builds a capability → profile mapping from:
    1. Profile declarations: ``profiles/<id>/profile.yaml`` 的
       ``capabilities.capability_domains``（经 :func:`load_config_value` 读；真源 = 配置）
    2. Skill scanning: keyword-based extraction from profile skill directories

    Caches results in the capability_matrix table for fast lookups.

    Args:
        db_path: Path to memory.db (default: ~/.shepherd/data/memory.db).
        profiles_dir: Path to profiles directory (default: $SHEPHERD_PROFILES_DIR / $SHEPHERD_HOME/profiles).
    """

    def __init__(
        self,
        db_path: str = "",
        profiles_dir: str = "",
    ):
        self.db_path: str = os.path.expanduser(db_path or get_memory_db_path())
        self.profiles_dir: str = os.path.expanduser(profiles_dir or get_profiles_dir())

    @property
    def _instance_home(self) -> str:
        """实例根（``<home>/profiles`` 的上一级）· Instance home for ``base_dir=``.

        ``profile_files.identity_dirs(base_dir=...)`` 与
        ``load_config_value(base_dir=...)`` 的口径都是**实例根**
        （``<home>/profiles/<id>/profile.yaml``），而本类持有的是 ``profiles`` 目录。
        """
        return str(Path(self.profiles_dir).parent)

    # ── Connection ─────────────────────────────────────

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    # ── Build ──────────────────────────────────────────

    def build(self) -> dict[str, list[str]]:
        """Build the capability matrix from profile declarations + skill scanning.

        Returns a dict mapping domain → list of profile_ids.
        Results are also written to the capability_matrix table.
        """
        entries: list[CapabilityEntry] = []

        # Source 1: Profile declarations
        entries.extend(self._build_from_declarations())

        # Source 2: Skill scanning
        entries.extend(self._build_from_skills())

        # Deduplicate by (domain, profile_id) — keep highest confidence
        deduped: dict[tuple[str, str], CapabilityEntry] = {}
        for e in entries:
            key = (e.domain, e.profile_id)
            if key not in deduped or e.confidence > deduped[key].confidence:
                deduped[key] = e

        # Write to DB
        self._write_entries(list(deduped.values()))

        # Build return dict
        result: dict[str, list[str]] = {}
        for e in deduped.values():
            result.setdefault(e.domain, []).append(e.profile_id)

        logger.info(
            "CapabilityMatrix built: %d domains, %d entries",
            len(result), len(deduped),
        )
        return result

    def _build_from_declarations(self) -> list[CapabilityEntry]:
        """读各 Profile **配置里**声明的能力域（真源 = ``profile.yaml``）.

        对每个身份（:func:`profile_files.identity_dirs`：真有 ``profile.yaml`` 的目录）
        调 :func:`load_config_value` —— 声明只从配置读，**不读派生索引**
        （``memory.db::profile_registry.capability_domains`` 只是同一份声明的投影，
        经过它读等于让投影反过来当事实来源）。

        形态坏掉的声明（非 ``list`` / 含非字符串）在这里跳过；``validate`` 另有
        ``CAPABILITY_DOMAINS_INVALID`` warning（设计 §5.4）。
        """
        entries: list[CapabilityEntry] = []
        home = self._instance_home
        for identity in fs.identity_dirs(home):
            if identity.error:
                logger.warning(
                    "capability_matrix: profile %r 的 profile.yaml 读不了（%s）—— 跳过能力域声明",
                    identity.id, identity.error,
                )
                continue
            try:
                raw = load_config_value(
                    CAPABILITY_DOMAINS_KEY, agent=identity.id, base_dir=home,
                )
            except (ValueError, OSError) as exc:
                logger.warning(
                    "capability_matrix: profile %r 的 %s 读不出来（%s）—— 按无声明处理",
                    identity.id, CAPABILITY_DOMAINS_KEY, exc,
                )
                continue
            if not isinstance(raw, list):
                logger.warning(
                    "capability_matrix: profile %r 的 %s 不是字符串列表（%r）—— 按无声明处理",
                    identity.id, CAPABILITY_DOMAINS_KEY, raw,
                )
                continue
            for domain in raw:
                if isinstance(domain, str) and domain.strip():
                    entries.append(CapabilityEntry(
                        domain=domain.strip(),
                        profile_id=identity.id,
                        confidence=0.9,
                        source="profile_declared",
                    ))
        return entries

    def _build_from_skills(self) -> list[CapabilityEntry]:
        """Extract capabilities by scanning profile skill directories.

        Only scans non-symlinked skill directories to avoid attributing
        shared (default) skills to every profile.
        """
        entries: list[CapabilityEntry] = []
        profiles_path = Path(self.profiles_dir)
        if not profiles_path.is_dir():
            return entries

        for profile_dir in sorted(profiles_path.iterdir()):
            if not profile_dir.is_dir():
                continue

            profile_id = profile_dir.name
            skills_dir = profile_dir / "skills"
            if not skills_dir.is_dir():
                continue

            # Scan only profile-specific (non-symlinked) skill dirs
            domains = self._scan_skill_dirs(skills_dir)
            for domain, confidence in domains.items():
                entries.append(CapabilityEntry(
                    domain=domain,
                    profile_id=profile_id,
                    confidence=confidence,
                    source="skill_derived",
                ))

        return entries

    def _scan_skill_dirs(self, skills_dir: Path) -> dict[str, float]:
        """Scan a skills directory recursively for domain keywords.

        Scans all subdirectories (any depth) that contain SKILL.md files.
        Returns dict of domain → confidence (0.0–1.0, scaled by keyword specificity).
        """
        domains: dict[str, float] = {}
        if not skills_dir.is_dir():
            return domains

        # Find all SKILL.md files and use their parent directory name.
        # Skip paths that go through symlinked directories — they're shared skills.
        for skill_md in skills_dir.rglob("SKILL.md"):
            skill_dir = skill_md.parent
            # Check if any ancestor directory is a symlink
            if self._has_symlink_ancestor(skill_dir, skills_dir):
                continue
            skill_name = skill_dir.name.lower()

            # Try longest keywords first for more specific matches
            for keyword, domain in sorted(
                SKILL_KEYWORD_MAP.items(), key=lambda x: -len(x[0])
            ):
                if keyword in skill_name:
                    # Longer keyword = more specific = higher confidence
                    specificity = len(keyword) / max(len(skill_name), 1)
                    confidence = 0.5 + (specificity * 0.4)  # 0.5–0.9 range
                    if domain not in domains or confidence > domains[domain]:
                        domains[domain] = confidence
                    break  # First (longest) match wins per skill

        return domains

    @staticmethod
    def _has_symlink_ancestor(path: Path, root: Path) -> bool:
        """Check if any directory between root and path is a symlink.

        Uses the non-resolved path to detect symlink ancestry.
        """
        # Walk up from path to root using original (non-resolved) paths
        current = path
        while current != root and current != current.parent:
            if current.is_symlink():
                return True
            current = current.parent
        return False

    def _write_entries(self, entries: list[CapabilityEntry]) -> None:
        """写 ``capability_matrix`` 缓存行（**只写这张表**）· Cache rows only.

        索引里没有的 profile ⇒ **跳过**它的缓存行（FK 指向
        ``profile_registry(id)``：硬写要么被拦、要么得造假行）+ 一条汇总 WARN
        ``profile_index_missing``。**不重试、不写索引** —— 索引只有一个写手
        （``shepherd profile registry rebuild``），这里不兼职登记。
        ``build()`` 的返回值不受影响：答案在内存里已从真源算出。
        """
        if not entries:
            return
        with self._connect() as conn:
            try:
                indexed = {
                    row[0] for row in conn.execute("SELECT id FROM profile_registry").fetchall()
                }
            except sqlite3.OperationalError:
                logger.warning(
                    "profile_index_missing: profile_registry 在 %s 不存在 —— 跳过全部缓存行"
                    "（先跑 `shepherd profile registry rebuild --apply`）",
                    self.db_path,
                )
                return

            missing = sorted({e.profile_id for e in entries} - indexed)
            if missing:
                logger.warning(
                    "profile_index_missing: %d 个 profile 不在派生索引里（%s）—— 跳过它们的 "
                    "capability_matrix 缓存行；先跑 `shepherd profile registry rebuild --apply`",
                    len(missing), ", ".join(missing),
                )

            conn.execute("DELETE FROM capability_matrix WHERE source != 'manual'")
            conn.executemany(
                """INSERT OR REPLACE INTO capability_matrix
                   (domain, profile_id, confidence, source)
                   VALUES (?, ?, ?, ?)""",
                [
                    (e.domain, e.profile_id, e.confidence, e.source)
                    for e in entries if e.profile_id in indexed
                ],
            )
            conn.commit()

    # ── Match ───────────────────────────────────────────

    def match_step(self, step_description: str) -> MatchResult | None:
        """Match a step description to the best agent.

        Algorithm:
        1. Tokenize the step description
        2. For each capability domain, compute keyword overlap score
        3. For domains with score > 0, look up profiles in capability_matrix
        4. Return the profile with highest combined (domain_score * confidence)

        Args:
            step_description: Natural language description of the step.

        Returns:
            MatchResult with best profile_id, or None if no match found.
        """
        # Compute domain scores from step description
        domain_scores: dict[str, float] = self._score_domains(step_description)
        if not domain_scores:
            return None

        # Look up profiles for matched domains
        candidates: list[tuple[str, str, float]] = []
        try:
            with self._connect() as conn:
                for domain, domain_score in domain_scores.items():
                    rows = conn.execute(
                        """SELECT profile_id, confidence FROM capability_matrix
                           WHERE domain = ? ORDER BY confidence DESC""",
                        (domain,),
                    ).fetchall()
                    for row in rows:
                        if row["profile_id"] == "default":
                            continue  # Skip base profile — not a real agent
                        combined = domain_score * row["confidence"]
                        candidates.append((row["profile_id"], domain, combined))
        except sqlite3.OperationalError:
            logger.warning("capability_matrix table not accessible")
            return None

        if not candidates:
            return None

        # Sort by combined score descending
        candidates.sort(key=lambda x: -x[2])
        best = candidates[0]

        return MatchResult(
            profile_id=best[0],
            domain=best[1],
            confidence=best[2],
            candidates=candidates[:5],
        )

    def _score_domains(self, description: str) -> dict[str, float]:
        """Score each capability domain based on keyword overlap with description.

        Returns dict of domain → score (0.0–1.0).
        """
        desc_lower = description.lower()
        scores: dict[str, float] = {}

        for domain, keywords in STEP_DOMAIN_PATTERNS.items():
            matched = 0
            for kw in keywords:
                if kw.lower() in desc_lower:
                    matched += 1
            if matched > 0:
                # More matched keywords = higher score, capped at 1.0
                scores[domain] = min(1.0, matched / max(len(keywords), 1) * 2.0)

        return scores

    # ── Query helpers ──────────────────────────────────

    def list_domains(self) -> list[str]:
        """List all known capability domains."""
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT DISTINCT domain FROM capability_matrix ORDER BY domain"
                ).fetchall()
            return [r["domain"] for r in rows]
        except sqlite3.OperationalError:
            return []

    def list_profiles_for_domain(self, domain: str) -> list[tuple[str, float]]:
        """List profiles capable in a given domain, with confidence scores."""
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    """SELECT profile_id, confidence FROM capability_matrix
                       WHERE domain = ? ORDER BY confidence DESC""",
                    (domain,),
                ).fetchall()
            return [(r["profile_id"], r["confidence"]) for r in rows]
        except sqlite3.OperationalError:
            return []

    def invalidate_profile(self, profile_id: str) -> None:
        """Invalidate skill-derived cache entries for a profile (on skill change).

        Profile-declared entries are preserved — they don't change with skill updates.
        """
        try:
            with self._connect() as conn:
                conn.execute(
                    "DELETE FROM capability_matrix WHERE profile_id = ? AND source = 'skill_derived'",
                    (profile_id,),
                )
                conn.commit()
            logger.info("Invalidated skill-derived cache for profile '%s'", profile_id)
        except sqlite3.OperationalError:
            logger.warning("Failed to invalidate cache for profile '%s'", profile_id)
