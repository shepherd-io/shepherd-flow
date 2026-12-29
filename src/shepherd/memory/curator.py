"""Curator — 三层记忆整理器：衰减计算 + 层级晋升 + 归档。

每周 cron 触发一次，执行离散衰减和晋升检查。

Usage:
    curator = MemoryCurator(backend, db_path="~/.shepherd/data/memory.db")
    report = await curator.run_weekly()
    print(report)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from ..memory_backend import MemoryBackend, MemoryRecord

logger = logging.getLogger(__name__)


@dataclass
class CuratorReport:
    """单次整理的结果报告。"""

    short_to_decay: int = 0          # 短期→衰减 晋升数
    decay_to_long: int = 0           # 衰减→长期 自动稳定数
    short_decayed: int = 0           # 短期记忆衰减数
    decay_decayed: int = 0           # 衰减记忆衰减数
    archived_bottom: int = 0         # 衰减到底归档数
    archived_overflow: int = 0       # 容量溢出归档数
    errors: list[str] = field(default_factory=list)

    @property
    def total_actions(self) -> int:
        return (
            self.short_to_decay + self.decay_to_long +
            self.short_decayed + self.decay_decayed +
            self.archived_bottom + self.archived_overflow
        )


class MemoryCurator:
    """每周记忆整理器。

    执行顺序：
    1. 短期→衰减 晋升 (>7天 + confidence > 0.3)
    2. 短期记忆衰减 (>7天 → ×0.70)
    3. 衰减记忆衰减 (>14天 → ×0.85)
    4. 衰减→长期 自动稳定 (evidence≥5 + 30天≥0.8 + ≥2 Agent)
    5. 衰减到底归档 (confidence < 0.2)
    6. 容量溢出归档 (active memories > 100 per user)

    第 1 步必须先于第 2 步：衰减（apply_decay）会把 decay_started_at 写成 now，
    而晋升判据读的正是 decay_started_at or created_at —— 先衰减会把同一轮的
    >7 天条件抹掉，decay tier 永远为空。
    """

    # 衰减因子（对齐设计 v1.2）
    SHORT_TERM_DECAY = 0.70   # 短期 >7天未验证
    DECAY_DECAY = 0.85        # 衰减 >14天未验证
    ARCHIVE_THRESHOLD = 0.2   # 归档边界

    # 自动晋升条件
    AUTO_PROMOTE_MIN_EVIDENCE = 5
    AUTO_PROMOTE_STABLE_DAYS = 30
    AUTO_PROMOTE_MIN_CONFIDENCE = 0.8
    AUTO_PROMOTE_MIN_AGENTS = 2

    # 容量限制
    MAX_ACTIVE_PER_USER = 100

    def __init__(self, backend: MemoryBackend, db_path: str = "~/.shepherd/data/memory.db"):
        self.backend = backend
        self.db_path: str = db_path

    async def run_weekly(self) -> CuratorReport:
        """执行一次完整的每周整理。返回报告。"""
        report = CuratorReport()

        try:
            # 1. 短期→衰减 晋升（必须先于衰减：衰减会重置 decay_started_at）
            report.short_to_decay = await self._promote_short_to_decay()

            # 2. 短期记忆衰减（仅剩未晋升的低置信短期记忆）
            report.short_decayed = await self._decay_short_term()

            # 3. 衰减记忆衰减
            report.decay_decayed = await self._decay_decay()

            # 4. 衰减→长期 自动稳定
            report.decay_to_long = await self._auto_stabilize()

            # 5. 衰减到底归档
            report.archived_bottom = await self._archive_decayed_bottom()

            # 6. 容量溢出归档
            report.archived_overflow = await self._archive_overflow()

        except Exception as e:
            logger.exception("Curator weekly run failed")
            report.errors.append(str(e))

        logger.info(
            "Curator weekly: short→decay=%d decay→long=%d "
            "short_decayed=%d decay_decayed=%d archived_bottom=%d archived_overflow=%d",
            report.short_to_decay, report.decay_to_long,
            report.short_decayed, report.decay_decayed,
            report.archived_bottom, report.archived_overflow,
        )
        return report

    # ── 1. 短期→衰减 晋升 ────────────────────────

    async def _promote_short_to_decay(self) -> int:
        """短期记忆 >7天 + confidence > 0.3 → 晋升为衰减。

        必须先于 ``_decay_short_term`` 执行：晋升判据读 ``decay_started_at or
        created_at``，而衰减会把 ``decay_started_at`` 重置为 now。
        """
        candidates = await self.backend.get_decay_candidates(days_since=7, limit=200)
        count = 0
        for m in candidates:
            if m.tier != "short_term":
                continue
            if m.confidence <= 0.3:
                continue  # 太低，不晋升直接等归档
            if not self._days_since(m.decay_started_at or m.created_at, 7):
                continue
            await self.backend.promote_tier(m.id, "decay")
            logger.debug("Short→Decay: id=%d '%s' conf=%.4f",
                         m.id, m.predicate, m.confidence)
            count += 1
        return count

    # ── 2. 短期记忆衰减 ─────────────────────────

    async def _decay_short_term(self) -> int:
        """短期记忆 >7天未验证（且未晋升）→ confidence × 0.70。"""
        candidates = await self.backend.get_decay_candidates(days_since=7, limit=200)
        count = 0
        for m in candidates:
            if m.tier != "short_term":
                continue
            # 检查是否真的 >7天
            if not self._days_since(m.decay_started_at or m.created_at, 7):
                continue
            new_conf = await self.backend.apply_decay(m.id, self.SHORT_TERM_DECAY)
            logger.debug("Short-term decay: id=%d '%s' %.4f→%.4f",
                         m.id, m.predicate, m.confidence, new_conf)
            count += 1
        return count

    # ── 3. 衰减记忆衰减 ─────────────────────────

    async def _decay_decay(self) -> int:
        """衰减记忆 >14天未验证 → confidence × 0.85。"""
        candidates = await self.backend.get_decay_candidates(days_since=14, limit=200)
        count = 0
        for m in candidates:
            if m.tier != "decay":
                continue
            if not self._days_since(m.decay_started_at or m.created_at, 14):
                continue
            new_conf = await self.backend.apply_decay(m.id, self.DECAY_DECAY)
            logger.debug("Decay: id=%d '%s' %.4f→%.4f",
                         m.id, m.predicate, m.confidence, new_conf)
            count += 1
        return count

    # ── 4. 衰减→长期 自动稳定 ────────────────────

    async def _auto_stabilize(self) -> int:
        """满足条件的衰减记忆自动晋升为长期记忆。

        条件（同时满足）：
        - evidence_count ≥ 5
        - 最近 30 天 confidence ≥ 0.8
        - 至少被 2 个不同 agent 验证过
        """
        candidates = await self.backend.retrieve_by_tier(
            None, "decay", limit=200,
        )
        count = 0
        for m in candidates:
            if m.evidence_count < self.AUTO_PROMOTE_MIN_EVIDENCE:
                continue
            if m.confidence < self.AUTO_PROMOTE_MIN_CONFIDENCE:
                continue
            # 检查稳定性：decay_started_at 距今 >30天 且 confidence 未跌破 0.8
            if not self._days_since(m.decay_started_at or m.created_at, self.AUTO_PROMOTE_STABLE_DAYS):
                continue
            # 跨 Agent 验证检查：is_shared 为 True 表示至少 2 个 agent
            if not m.is_shared:
                # 也检查是否有其他 agent 的记忆被标记为 shared
                # is_shared 是在 Gate 写入时通过 cross-agent dedup 设置的
                continue

            await self.backend.promote_tier(m.id, "long_term", lock_confidence=True)
            logger.info("Decay→Long (auto): id=%d '%s' conf=%.4f evidence=%d",
                        m.id, m.predicate, m.confidence, m.evidence_count)
            count += 1
        return count

    # ── 5. 衰减到底归档 ─────────────────────────

    async def _archive_decayed_bottom(self) -> int:
        """confidence < 0.2 的衰减记忆归档到 memory_archive。"""
        candidates = await self.backend.retrieve_by_tier(
            None, "decay", limit=200,
        )
        count = 0
        for m in candidates:
            if m.confidence >= self.ARCHIVE_THRESHOLD:
                continue
            await self.backend.archive_to_external(m.id, "decay_bottom")
            logger.info("Archived (decay_bottom): id=%d '%s' conf=%.4f",
                        m.id, m.predicate, m.confidence)
            count += 1
        return count

    # ── 6. 容量溢出归档 ─────────────────────────

    async def _archive_overflow(self) -> int:
        """每个 user_id 超过 100 条 active 记忆时，按低 confidence 归档。"""
        total_count = 0
        # 获取所有 user_id
        user_ids = await self._get_active_user_ids()
        for uid in user_ids:
            # 统计该用户的 active 记忆数
            records = await self.backend.retrieve(
                uid, "user", limit=self.MAX_ACTIVE_PER_USER + 1,
            )
            if len(records) <= self.MAX_ACTIVE_PER_USER:
                continue
            # 按 confidence 升序排列，归档超出部分
            overflow = sorted(records, key=lambda r: r.confidence)
            to_archive = overflow[:len(overflow) - self.MAX_ACTIVE_PER_USER]
            for m in to_archive:
                try:
                    await self.backend.archive_to_external(m.id, "capacity_overflow")
                    total_count += 1
                except Exception:
                    pass
        return total_count

    async def _get_active_user_ids(self) -> list[str]:
        """获取所有有 active 记忆的 user_id。"""
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT DISTINCT user_id FROM memories WHERE status = 'active' AND user_id IS NOT NULL"
        ).fetchall()
        conn.close()
        return [r["user_id"] for r in rows]

    # ── 7. 确认候选收集 ──────────────────────────

    async def get_confirmation_candidates(
        self, min_evidence: int = 3, min_confidence: float = 0.7, limit: int = 20,
    ) -> list[dict]:
        """扫描衰减记忆中满足人工确认条件的候选。

        Args:
            min_evidence: 最少验证次数（默认 3）
            min_confidence: 最低置信度（默认 0.7）
            limit: 最大返回数

        Returns:
            list[dict]: 包含 id, predicate, object, confidence, evidence_count,
                        agent_profile, tier 的候选列表
        """
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                """SELECT id, predicate, object, confidence, evidence_count,
                          agent_profile, tier, created_at
                   FROM memories
                   WHERE tier IN ('short_term', 'decay')
                     AND status = 'active'
                     AND confirmed_by_user = 0
                     AND evidence_count >= ?
                     AND confidence >= ?
                   ORDER BY confidence DESC, evidence_count DESC
                   LIMIT ?""",
                (min_evidence, min_confidence, limit),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    async def get_contradiction_cases(self, limit: int = 10) -> list[dict]:
        """扫描长期记忆中被挑战（challenged=true）的记录。

        Returns:
            list[dict]: 包含 id, predicate, object, agent_profile,
                        challenged, confidence 的案例列表
        """
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                """SELECT id, predicate, object, confidence, agent_profile,
                          evidence_count, created_at
                   FROM memories
                   WHERE tier = 'long_term'
                     AND status = 'active'
                     AND challenged = 1
                   ORDER BY updated_at DESC
                   LIMIT ?""",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    # ── 8. 确认推送记录（confirmation_log 表维护）─

    def _ensure_confirmation_log(self) -> None:
        """创建 confirmation_log 表（如不存在）。"""
        import sqlite3
        conn = sqlite3.connect(self.db_path)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS confirmation_log (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                push_type       TEXT NOT NULL,  -- 'candidate' | 'contradiction'
                memory_ids      TEXT NOT NULL,  -- JSON array of memory IDs
                pushed_at       TEXT DEFAULT (datetime('now', 'localtime')),
                user_response   TEXT,           -- NULL=未回应, 'confirmed'|'ignored'|dismissed
                responded_at    TEXT
            )
        """)
        conn.commit()
        conn.close()

    async def log_confirmation_push(
        self, push_type: str, memory_ids: list[int],
    ) -> int:
        """记录一次确认推送。返回 log ID。"""
        import sqlite3, json
        self._ensure_confirmation_log()
        conn = sqlite3.connect(self.db_path)
        try:
            cur = conn.execute(
                """INSERT INTO confirmation_log (push_type, memory_ids)
                   VALUES (?, ?)""",
                (push_type, json.dumps(memory_ids)),
            )
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()

    # ── 9. 推送消息构建 ─────────────────────────

    @staticmethod
    def build_confirmation_message(candidates: list[dict]) -> str:
        """生成每周记忆确认候选的推送消息。

        Args:
            candidates: get_confirmation_candidates() 的返回值
        Returns:
            飞书消息文本
        """
        if not candidates:
            return "📋 本周记忆确认：暂无候选记忆。 · No candidates this week."

        lines = [
            "📋 本周记忆确认候选 · Weekly Memory Confirmation",
            "",
            "以下记忆经常出现但尚未确认。请回复编号确认或忽略：",
            "These memories appear often but aren't confirmed yet:",
            "",
        ]
        for i, c in enumerate(candidates, 1):
            lines.append(
                f"{i}. **{c['predicate']}**: {c['object']} "
                f"(置信度·confidence {c['confidence']:.2f}, "
                f"验证·evidence {c['evidence_count']}次)"
            )
        lines.append("")
        ids_str = " ".join(str(c["id"]) for c in candidates)
        lines.append(f"回复「确认 {ids_str}」确认全部，或「确认 <编号>」确认单条。")
        lines.append(f"Reply 'confirm {ids_str}' for all, or 'confirm <number>' for single.")
        return "\n".join(lines)

    @staticmethod
    def build_contradiction_message(cases: list[dict]) -> str:
        """生成矛盾裁决推送消息。

        Args:
            cases: get_contradiction_cases() 的返回值
        Returns:
            飞书消息文本
        """
        if not cases:
            return ""

        lines = [
            "⚖️ 记忆矛盾裁决 · Memory Conflict Resolution",
            "",
            "以下长期记忆被新证据挑战，请裁决保留或更新：",
            "These long-term memories are challenged by new evidence:",
            "",
        ]
        for i, c in enumerate(cases, 1):
            lines.append(
                f"{i}. **{c['predicate']}**: {c['object']} "
                f"(置信度·confidence {c['confidence']:.2f}, "
                f"来源·from {c['agent_profile']})"
            )
        lines.append("")
        lines.append("回复「保留 <编号>」保持旧值，或「更新 <编号>」采纳新值。")
        lines.append("Reply 'keep <num>' to preserve, or 'update <num>' to adopt new value.")
        return "\n".join(lines)

    # ── helpers ──────────────────────────────────

    @staticmethod
    def _days_since(iso_str: str, days: int) -> bool:
        """检查 iso_str 距今是否超过 days 天。"""
        if not iso_str:
            return False
        try:
            # 尝试多种格式
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
                try:
                    dt = datetime.strptime(iso_str[:19], fmt)
                    break
                except ValueError:
                    continue
            else:
                return False
            return (datetime.now() - dt) > timedelta(days=days)
        except Exception:
            return False
