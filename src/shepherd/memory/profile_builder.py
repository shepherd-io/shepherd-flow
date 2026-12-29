"""辩证用户画像 — ProfileBuilder + ProfileCurator。

ProfileBuilder: 从 memories 表归纳结构化 traits → 写入 user_profiles。
ProfileCurator: 周期运行，检测共享层升级/降级条件。

Usage:
    from shepherd.memory.profile_builder import ProfileBuilder, ProfileCurator

    builder = ProfileBuilder(llm_callable, backend)
    traits = await builder.build_or_update(user_id, agent_profile)

    curator = ProfileCurator(backend)
    result = await curator.run(user_id)
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from ..memory_backend import MemoryBackend

logger = logging.getLogger(__name__)

# ── Constants ───────────────────────────────────

ALLOWED_TRAIT_KEYS = frozenset({
    "technical_level",
    "communication_style",
    "active_hours",
    "learning_style",
    "attention_span_minutes",
    "prefers_brevity",
    "patience_level",
    "domain_expertise",
})

PROFILE_BUILDER_PROMPT = """你正在构建用户画像。基于以下记忆，推断用户的结构化特征。

只能使用这些 trait_key（不要发明新的）：
- technical_level: novice | intermediate | advanced | expert
- communication_style: verbose | direct | minimal
- active_hours: morning | afternoon | evening | late_night
- learning_style: visual | textual | hands_on | auditory
- attention_span_minutes: 数字
- prefers_brevity: true | false
- patience_level: low | medium | high
- domain_expertise: 领域名（如 Python、前端、DevOps）

记忆列表中标注了 [长期记忆·long-term ★★] 的记忆权重翻倍——它们经过了严格验证，
应该优先采信。标注了 [衰减·decay] 的记忆权重正常。标注了 [短期·short] 的记忆最新，
但尚未充分验证，权重较低。

记忆列表：
{memories_text}

输出格式（每行一个）：
trait_key | trait_value | confidence | evidence_memory_ids

只输出有足够证据的 trait。不确定就不要输出。每行不超过 200 字符。"""


@dataclass
class ProfileTrait:
    """一条从记忆归纳出的用户特征。"""

    trait_key: str
    trait_value: str
    confidence: float
    evidence_ids: list[int] = field(default_factory=list)


@dataclass
class CuratorResult:
    """一次 Curator 运行的输出。"""

    upgraded: list[dict] = field(default_factory=list)
    downgraded: list[dict] = field(default_factory=list)
    unchanged: int = 0


# ═══════════════════════════════════════════════
# Profile Builder
# ═══════════════════════════════════════════════

class ProfileBuilder:
    """从离散记忆归纳 user_profiles 表的结构化画像。

    Usage::

        builder = ProfileBuilder(llm_callable, backend)
        traits = await builder.build_or_update("ou_xxx", "<agent-profile>")
    """

    def __init__(self, llm_callable: Callable | None, backend: MemoryBackend):
        self._llm = llm_callable
        self.backend = backend
        #: 最近一次 build_or_update 的失败原因（成功 / 无变化 ⇒ None）。
        #: 读路径（get_profile_injection）不需要 LLM，构建方据它区分「失败」与「没产出」。
        self.last_error: str | None = None

    async def build_or_update(
        self,
        user_id: str,
        agent_profile: str,
    ) -> list[str]:
        """扫描 user×profile 的用户记忆 → LLM 归纳 → upsert ``user_profiles``。

        读源头（docs/design/session-and-memory.md §4.8）：
        - **只读** ``scope='user'`` + 同 ``user_id`` + 同 ``agent_profile`` + active +
          ``category<>'signal'`` 的记忆；
        - 不读 ``scope='agent'`` 的 Agent 自身记忆，不跨 user、不跨 profile。

        写入：
        - ``agent_facet`` 用 upsert（``ON CONFLICT … DO UPDATE``），**只更新
          ``origin='builder'`` 的行**；legacy / manual 行只读保留、不覆盖、不删除；
        - 事务写入；返回**实际写入**的 trait_key 列表；失败写 warning + 记
          :attr:`last_error` 并返回 ``[]``（不谎报成功）。
        """
        self.last_error = None
        if not self._llm:
            self.last_error = "no LLM callable injected"
            return []

        # 1. 只取该 user × 该 profile 的用户记忆（不读自身记忆 / 不跨 user / 不跨 profile）
        memories = await self.backend.export(
            user_id,
            scope="user",
            agent_profile=agent_profile,
            exclude_category="signal",
        )
        if not memories:
            return []

        # 2. 格式化记忆文本
        memories_text = self._format_memories(memories)

        # 3. 调用 LLM 归纳
        try:
            raw = await self._llm(
                [{"role": "user", "content": PROFILE_BUILDER_PROMPT.format(
                    memories_text=memories_text
                )}],
                system="你是用户画像分析引擎。只输出有证据支持的结论。",
            )
        except Exception as exc:
            self.last_error = f"LLM call failed: {type(exc).__name__}: {exc}"
            logger.warning("ProfileBuilder LLM call failed: %s", exc)
            return []

        # 4. 解析
        traits = self._parse_response(raw if isinstance(raw, str) else str(raw))
        if not traits:
            return []

        # 5. 事务 upsert user_profiles（只动 origin='builder' 的行）
        return self._upsert_traits(user_id, agent_profile, traits)

    def _upsert_traits(
        self, user_id: str, agent_profile: str, traits: list[ProfileTrait],
    ) -> list[str]:
        """在单个事务里 upsert ``agent_facet`` 行；返回实际写入的 trait_key。

        - 冲突目标必须带部分唯一索引的谓词（``WHERE layer = 'agent_facet'``），
          否则 SQLite 匹配不到 ``idx_up_unique``；
        - ``DO UPDATE … WHERE user_profiles.origin = 'builder'`` 是第二道防线：
          即便漏了前置判读，legacy / manual 行也不会被覆盖；
        - 任何一步失败 ⇒ 事务整体回滚、返回 ``[]``、``last_error`` 记录原因。
        """
        import sqlite3

        written: list[str] = []
        conn = sqlite3.connect(self.backend.db_path)
        try:
            with conn:  # 事务：全成或全回滚
                for t in traits:
                    existing = conn.execute(
                        """SELECT origin FROM user_profiles
                           WHERE user_id = ? AND layer = 'agent_facet'
                             AND agent_profile = ? AND trait_key = ?""",
                        (user_id, agent_profile, t.trait_key),
                    ).fetchone()
                    if existing is not None and (existing[0] or "legacy") != "builder":
                        logger.info(
                            "ProfileBuilder 跳过非 builder 行 · skip trait_key=%s "
                            "(user=%s, profile=%s, origin=%s)",
                            t.trait_key, user_id, agent_profile, existing[0],
                        )
                        continue
                    conn.execute(
                        """INSERT INTO user_profiles
                           (user_id, layer, agent_profile, trait_key, trait_value,
                            confidence, evidence_ids, origin, updated_at)
                           VALUES (?, 'agent_facet', ?, ?, ?, ?, ?, 'builder',
                                   datetime('now', 'localtime'))
                           ON CONFLICT (user_id, layer, agent_profile, trait_key)
                           WHERE layer = 'agent_facet'
                           DO UPDATE SET
                               trait_value = excluded.trait_value,
                               confidence = excluded.confidence,
                               evidence_ids = excluded.evidence_ids,
                               origin = 'builder',
                               updated_at = datetime('now', 'localtime')
                           WHERE user_profiles.origin = 'builder'""",
                        (
                            user_id,
                            agent_profile,
                            t.trait_key,
                            t.trait_value,
                            t.confidence,
                            json.dumps(t.evidence_ids),
                        ),
                    )
                    written.append(t.trait_key)
        except Exception as exc:
            self.last_error = f"DB write failed: {type(exc).__name__}: {exc}"
            logger.warning("ProfileBuilder DB write failed: %s", exc)
            return []
        finally:
            conn.close()

        return written

    # ── C3: 画像注入优化（共享层 + Agent切面）──

    async def get_profile_injection(
        self, user_id: str, agent_profile: str,
    ) -> str:
        """获取优化的画像注入块：共享层 trait 优先 + 当前 Agent 切面 trait。

        设计 v1.2 §八.2：注入时共享层 trait + 当前 Agent 切面 trait，
        让 Agent 既了解用户跨羊共识画像，也了解自己的切面理解。

        Returns:
            Markdown 格式的画像块，或空字符串
        """
        import sqlite3
        conn = sqlite3.connect(self.backend.db_path)
        conn.row_factory = sqlite3.Row
        try:
            # 共享层 traits（跨羊共识）
            shared = conn.execute(
                """SELECT trait_key, trait_value, confidence
                   FROM user_profiles
                   WHERE user_id = ? AND layer = 'shared'
                     AND (updated_at IS NULL
                          OR julianday('now') - julianday(updated_at) <= 90)
                   ORDER BY confidence DESC
                   LIMIT 10""",
                (user_id,),
            ).fetchall()

            # 当前 Agent 切面 traits
            facet = conn.execute(
                """SELECT trait_key, trait_value, confidence
                   FROM user_profiles
                   WHERE user_id = ? AND layer = 'agent_facet'
                     AND agent_profile = ?
                     AND (updated_at IS NULL
                          OR julianday('now') - julianday(updated_at) <= 90)
                   ORDER BY confidence DESC
                   LIMIT 5""",
                (user_id, agent_profile),
            ).fetchall()
        finally:
            conn.close()

        if not shared and not facet:
            return ""

        lines = ["## 👤 用户画像 · User Profile", ""]

        if shared:
            lines.append("### 🔗 共享层 · Shared (cross-agent consensus)")
            for r in shared:
                lines.append(
                    f"- **{r['trait_key']}**: {r['trait_value']} "
                    f"(置信度·confidence {r['confidence']:.1f})"
                )
            lines.append("")

        if facet:
            lines.append("### 🎯 本羊切面 · Agent Facet")
            for r in facet:
                lines.append(
                    f"- **{r['trait_key']}**: {r['trait_value']} "
                    f"(置信度·confidence {r['confidence']:.1f})"
                )
            lines.append("")

        return "\n".join(lines)

    # ── helpers ──────────────────────────────

    @staticmethod
    def _format_memories(memories) -> str:
        lines: list[str] = []
        for m in memories:
            tier_tag = ""
            tier = getattr(m, 'tier', 'short_term')
            if tier == 'long_term':
                tier_tag = " [长期记忆·long-term ★★]"
            elif tier == 'decay':
                tier_tag = " [衰减·decay]"
            else:
                tier_tag = " [短期·short]"
            lines.append(
                f"  [{m.category}]{tier_tag} {m.predicate}: {m.object} "
                f"(置信度 {m.confidence:.1f}, id={m.id})"
            )
        return "\n".join(lines)

    @staticmethod
    def _parse_response(text: str) -> list[ProfileTrait]:
        traits: list[ProfileTrait] = []
        for line in text.strip().split("\n"):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split("|")]
            if len(parts) < 3:
                continue
            try:
                key = parts[0]
                value = parts[1]
                confidence = float(parts[2])
                evidence_str = parts[3] if len(parts) >= 4 else ""
                evidence_ids = (
                    [int(x.strip()) for x in evidence_str.split(",") if x.strip().isdigit()]
                    if evidence_str else []
                )
            except (ValueError, IndexError):
                continue

            if key not in ALLOWED_TRAIT_KEYS:
                continue
            if not (-0.01 <= confidence <= 1.01):
                continue

            traits.append(ProfileTrait(
                trait_key=key,
                trait_value=value,
                confidence=confidence,
                evidence_ids=evidence_ids,
            ))
        return traits


# ═══════════════════════════════════════════════
# Profile Curator
# ═══════════════════════════════════════════════

class ProfileCurator:
    """周期运行：检测共享层升级/降级条件。

    Usage::

        curator = ProfileCurator(backend)
        result = await curator.run("ou_xxx")
    """

    def __init__(
        self,
        backend: MemoryBackend,
        upgrade_threshold: int = 2,
        downgrade_days: int = 90,
    ):
        self.backend = backend
        self.upgrade_threshold = upgrade_threshold
        self.downgrade_days = downgrade_days

    async def run(self, user_id: str) -> CuratorResult:
        """扫描 user_profiles 表，执行升级/降级。"""
        result = CuratorResult()

        upgraded = self._check_upgrade(user_id)
        downgraded = self._check_downgrade(user_id)

        result.upgraded = upgraded
        result.downgraded = downgraded
        result.unchanged = 0  # approximate
        return result

    def _check_upgrade(self, user_id: str) -> list[dict]:
        """检测可升级到共享层的 traits（同一 user 内 ≥2 切面有 same trait）。

        只统计 / 只删除 ``origin='builder'`` 的切面行：legacy / manual 行只读保留
        （#537 纪律：写路径只动 builder 产出的行），也不参与「共识」计数。
        """
        import sqlite3

        conn = sqlite3.connect(self.backend.db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                """SELECT trait_key, trait_value, COUNT(DISTINCT agent_profile) as cnt
                   FROM user_profiles
                   WHERE user_id = ? AND layer = 'agent_facet'
                     AND origin = 'builder'
                   GROUP BY trait_key, trait_value
                   HAVING cnt >= ?""",
                (user_id, self.upgrade_threshold),
            ).fetchall()

            upgraded: list[dict] = []
            for row in rows:
                key, value, cnt = row["trait_key"], row["trait_value"], row["cnt"]
                # 升级：删除 builder 的 agent_facet 条目，写入 shared 条目
                conn.execute(
                    """DELETE FROM user_profiles
                       WHERE user_id = ? AND layer = 'agent_facet'
                         AND origin = 'builder'
                         AND trait_key = ? AND trait_value = ?""",
                    (user_id, key, value),
                )
                conn.execute(
                    """INSERT OR REPLACE INTO user_profiles
                       (user_id, layer, agent_profile, trait_key, trait_value,
                        confidence, evidence_ids, origin, updated_at)
                       VALUES (?, 'shared', NULL, ?, ?, 0.8, '[]', 'builder',
                               datetime('now', 'localtime'))""",
                    (user_id, key, value),
                )
                upgraded.append({"trait_key": key, "trait_value": value, "from_facets": cnt})

            conn.commit()
            return upgraded
        finally:
            conn.close()

    def _check_downgrade(self, user_id: str) -> list[dict]:
        """检测共享层中 stale 的 traits（90天仅 <2 切面有新证据 → 降级删除）。

        只降级 ``origin='builder'`` 的 shared 行；legacy / manual 行只读保留。
        """
        import sqlite3

        conn = sqlite3.connect(self.backend.db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                """SELECT * FROM user_profiles
                   WHERE user_id = ? AND layer = 'shared'
                     AND origin = 'builder'
                     AND (julianday('now') - julianday(updated_at)) > ?""",
                (user_id, self.downgrade_days),
            ).fetchall()

            downgraded: list[dict] = []
            for row in rows:
                key = row["trait_key"]
                value = row["trait_value"]

                # 检查是否有 ≥2 agent_facet 条目近期有 evidence
                fresh_count = conn.execute(
                    """SELECT COUNT(DISTINCT agent_profile) as cnt
                       FROM user_profiles
                       WHERE user_id = ? AND layer = 'agent_facet'
                         AND origin = 'builder'
                         AND trait_key = ?
                         AND (julianday('now') - julianday(updated_at)) <= ?""",
                    (user_id, key, self.downgrade_days),
                ).fetchone()["cnt"]

                if fresh_count < 2:
                    # 降级：删除 shared，不自动创建 agent_facet
                    # （让下一次 ProfileBuilder 重新归纳）
                    conn.execute(
                        "DELETE FROM user_profiles WHERE id = ?",
                        (row["id"],),
                    )
                    downgraded.append({
                        "trait_key": key,
                        "trait_value": value,
                        "fresh_facets": fresh_count,
                    })

            conn.commit()
            return downgraded
        finally:
            conn.close()
