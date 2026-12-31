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
    # ── 用户画像阶段（#537）────────────────────────────
    profile_calls: int = 0           # 实际发生的 LLM 归纳调用数（按 user×profile）
    profiles_built: int = 0          # 成功写入画像的 user×profile 数
    profiles_skipped: int = 0        # 无变化 / 无产出 跳过的 user×profile 数
    profiles_failed: int = 0         # LLM / 写入失败的 user×profile 数
    profiles_upgraded: int = 0       # 升级为 shared 的 trait 数
    profiles_downgraded: int = 0     # 90 天降级的 shared trait 数
    profile_errors: list[str] = field(default_factory=list)
    # ── 记忆压缩阶段（#538-a · 0.9.0 M6）─────────────────
    compaction_created: int = 0      # 新插入的 curator pattern 行数
    compaction_updated: int = 0      # 原地更新的 active curator pattern 数
    compaction_skipped: int = 0      # 未达阈值 / 内容未变的簇数
    compaction_errors: list[str] = field(default_factory=list)
    # ── 记忆过期阶段（#538-b · 0.9.0 M7）─────────────────
    archived_expired: int = 0        # 到期归档数（移入 memory_archive · reason='expired'）
    expiration_errors: list[str] = field(default_factory=list)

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
    0. 记忆过期（#538-b · 0.9.0 M7）：仅 ``memory.expiration.enabled=true``（默认 **开**）时
       扫 ``status='active' AND expires_at IS NOT NULL AND expires_at <= now`` → 逐条
       ``archive_to_external(reason='expired')``（移入 ``memory_archive`` 副本；不物理删除）。
       只处理显式 ``expires_at``，``NULL`` 行行为不变；**放最前** ⇒ 到期行不再参与本轮衰减 /
       晋升；失败只进 ``report.expiration_errors``，不阻塞其余步骤。
    1. 短期→衰减 晋升 (>7天 + confidence > 0.3)
    2. 短期记忆衰减 (>7天 → ×0.70)
    3. 衰减记忆衰减 (>14天 → ×0.85)
    4. 衰减→长期 自动稳定 (evidence≥5 + 30天≥0.8 + 流程来源共享标记 is_shared)
    5. 衰减到底归档 (confidence < 0.2)
    6. 容量溢出归档 (active memories > 100 per user)
    7. 用户画像重建 (#537)：本周有变化的 user×profile → ProfileBuilder →
       ProfileCurator 升级/降级（LLM callable 未注入或开关关闭 ⇒ 跳过）
    8. compaction（#538-a · 0.9.0 M6）：仅 ``memory.compaction.enabled=true`` 时执行；
       把短期 / 衰减观测按 ``(agent_profile, scope, user_id, predicate 根段, category)``
       簇归纳成 ``category='pattern'`` + ``source='curator'`` +
       ``predicate='pattern.<category>.<root>'`` 的长期行（幂等更新 + ``derived_from`` 边）。
       **放在画像阶段之后**，避免同一轮 profile 读取刚生成的 pattern；失败只进
       ``report.compaction_errors``。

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

    # 容量限制
    MAX_ACTIVE_PER_USER = 100

    def __init__(
        self,
        backend: MemoryBackend,
        db_path: str = "~/.shepherd/data/memory.db",
        llm_callable=None,
    ):
        self.backend = backend
        self.db_path: str = db_path
        # 用户画像阶段（#537）用的 LLM callable；None ⇒ 该阶段跳过（记忆整理照常）。
        self._llm = llm_callable

    async def run_weekly(self) -> CuratorReport:
        """执行一次完整的每周整理。返回报告。"""
        report = CuratorReport()

        # 0. 记忆过期（#538-b · 0.9.0 M7）：默认开启，只处理显式 expires_at 的行；
        #    放最前 ⇒ 到期行不再参与本轮衰减 / 晋升；失败只进 expiration_errors。
        try:
            await self._run_expiration_stage(report)
        except Exception as e:  # noqa: BLE001 — 过期阶段整体失败也不阻塞其余步骤
            logger.warning("Curator expiration stage failed: %s", e)
            report.expiration_errors.append(f"{type(e).__name__}: {e}"[:300])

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

        # 7. 用户画像阶段（#537）：失败只进 profile_errors，不阻塞上面的记忆整理
        try:
            await self._run_profile_stage(report)
        except Exception as e:  # noqa: BLE001 — 画像阶段整体失败也不阻塞
            logger.warning("Curator profile stage failed: %s", e)
            report.profile_errors.append(f"{type(e).__name__}: {e}"[:300])

        # 8. compaction（#538-a）：仅在 memory.compaction.enabled=true 时执行；
        #    放在 profile 更新之后（避免同轮反馈）；失败只进 compaction_errors，
        #    不影响上面的记忆整理 / 画像结果。
        try:
            await self._run_compaction_stage(report)
        except Exception as e:  # noqa: BLE001 — compaction 失败只 warning，不阻塞其余步骤
            logger.warning("Curator compaction stage failed: %s", e)
            report.compaction_errors.append(f"{type(e).__name__}: {e}"[:300])

        logger.info(
            "Curator weekly: short→decay=%d decay→long=%d "
            "short_decayed=%d decay_decayed=%d archived_bottom=%d archived_overflow=%d "
            "profile_calls=%d profiles_built=%d profiles_skipped=%d profiles_failed=%d "
            "compaction_created=%d compaction_updated=%d compaction_skipped=%d "
            "archived_expired=%d expired_errors=%d",
            report.short_to_decay, report.decay_to_long,
            report.short_decayed, report.decay_decayed,
            report.archived_bottom, report.archived_overflow,
            report.profile_calls, report.profiles_built,
            report.profiles_skipped, report.profiles_failed,
            report.compaction_created, report.compaction_updated,
            report.compaction_skipped,
            report.archived_expired, len(report.expiration_errors),
        )
        return report

    # ── 0. 记忆过期阶段（#538-b · 0.9.0 M7）───────────────

    async def _run_expiration_stage(self, report: CuratorReport) -> None:
        """把到期的 active 行归档到 ``memory_archive``（``reason='expired'``）。

        纪律（设计《记忆生命周期（#538）》§三 / docs §3.5 / §7.13）：

        - 开关 ``memory.expiration.enabled``（默认 **true**）每轮经 ``config_loader`` 现读
          ⇒ 改配置即生效（不重启）；关 ⇒ 不扫任何行（等价 0.8.3 行为）。
        - **只处理显式 ``expires_at``**：``NULL`` 不选、旧行不追溯；不按 tier 推算寿命
          （短 / 衰减仍走既有 decay / promote）。
        - 走 ``archive_to_external(reason='expired')``：副本进 ``memory_archive``
          （``memory_search(source='archive')`` 可检索）、**不物理删除**；行移出 ``memories``
          ⇒ 不再参与 active 检索 / prefetch。
        - 单条失败只进 ``report.expiration_errors`` + warning：不入 ``report.errors``，
          不阻塞其余行与其余 curator 步骤。
        - **不级联归档子行**：lineage 边保留，级联（``parent_expired``）归 M8。
        """
        from .. import config_loader

        if not config_loader.load_feature_flag("memory.expiration.enabled"):
            return

        from .expiration import sweep_expired

        result = await sweep_expired(self.db_path, backend=self.backend)
        report.archived_expired += result.archived_expired
        report.expiration_errors.extend(result.errors)
        if result.errors:
            logger.warning(
                "Curator expiration: %d row(s) failed (first: %s)",
                len(result.errors), result.errors[0],
            )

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
        - confidence ≥ 0.8
        - decay_started_at / created_at 距今 > 30 天（稳定窗口）
        - ``is_shared = 1``：**流程来源的共享标记**（``gate.extract_process`` 在新流程
          记忆写入时打的标），**不是**「已由 ≥2 个 agent 验证过」的证据
          （docs/design/memory-retrieval-governance.md §3.3）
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
            # is_shared 是「流程来源的共享标记」（gate.extract_process 写入时打的标），
            # 与「被几个 agent 验证过」无关 —— 这里只按该标记放行，与既有行为一致。
            if not m.is_shared:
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

    # ── 7. 用户画像阶段（#537）────────────────────

    async def _run_profile_stage(self, report: CuratorReport) -> None:
        """为「本周有变化的 (user_id, agent_profile)」重建画像并做 shared 升级/降级。

        纪律（docs/design/session-and-memory.md §4.8）：
        - 开关 ``memory.profile.enabled``（默认 true）；每轮 LLM 归纳调用上限
          ``memory.profile.max_llm_calls``（默认 3，按 user×profile 计，0 = 不调用）。
          两者都经 ``config_loader`` 读，改配置即生效（不重启）。
        - **无变化的 (user×profile) 跳过**：该用户记忆的 ``MAX(updated_at)`` 不晚于
          该 profile 画像行的 ``MAX(updated_at)`` ⇒ 不调 LLM。
        - LLM / 写入失败只记 ``report.profiles_failed`` + ``report.profile_errors``，
          不影响 `run_weekly` 的记忆整理（也不进 ``report.errors``）。
        - 构建完对同一 user 调 ``ProfileCurator.run(user_id)``：≥2 个 agent_profile
          共识的 ``agent_facet`` 升级为 shared（agent_profile=NULL）；90 天不新鲜的
          shared trait 且新鲜 facet < 2 才降级。**全程带 user_id，不跨用户**。
        """
        if self._llm is None:
            return
        from .. import config_loader

        if not config_loader.load_feature_flag("memory.profile.enabled"):
            return
        raw_max = config_loader.load_config_value("memory.profile.max_llm_calls")
        try:
            max_calls = int(raw_max)
        except (TypeError, ValueError):
            logger.warning("memory.profile.max_llm_calls 非整数（%r）⇒ 跳过画像", raw_max)
            return
        if max_calls <= 0:
            return

        from .profile_builder import ProfileBuilder, ProfileCurator

        built_users: set[str] = set()
        for user_id, agent_profile, mem_updated, profile_updated in self._profile_candidates():
            # 无变化：画像已是最新（且该 profile 有画像行）⇒ 不花 LLM
            if profile_updated and profile_updated >= mem_updated:
                report.profiles_skipped += 1
                continue
            if report.profile_calls >= max_calls:
                break
            report.profile_calls += 1
            builder = ProfileBuilder(self._llm, self.backend)
            try:
                written = await builder.build_or_update(user_id, agent_profile)
            except Exception as exc:  # noqa: BLE001 — 单个 user×profile 失败不拖垮整轮
                report.profiles_failed += 1
                report.profile_errors.append(
                    f"{user_id}/{agent_profile}: {type(exc).__name__}: {exc}"[:300]
                )
                continue
            if builder.last_error:
                report.profiles_failed += 1
                report.profile_errors.append(
                    f"{user_id}/{agent_profile}: {builder.last_error}"[:300]
                )
                continue
            if written:
                report.profiles_built += 1
                built_users.add(user_id)
            else:
                report.profiles_skipped += 1

        for user_id in sorted(built_users):
            try:
                result = await ProfileCurator(self.backend).run(user_id)
            except Exception as exc:  # noqa: BLE001
                report.profile_errors.append(
                    f"curator/{user_id}: {type(exc).__name__}: {exc}"[:300]
                )
                continue
            report.profiles_upgraded += len(result.upgraded)
            report.profiles_downgraded += len(result.downgraded)

    def _profile_candidates(self) -> list[tuple[str, str, str, str]]:
        """返回 ``(user_id, agent_profile, 记忆最新更新时间, 画像最新更新时间)``。

        候选取自 ``memories``：``scope='user'`` + active + 非 signal + 有 user_id 与
        agent_profile；按记忆最新更新时间倒序（新近活跃的优先占 LLM 名额），时间并列
        再按 user_id / agent_profile 排序（确定性）。
        """
        import os
        import sqlite3

        conn = sqlite3.connect(os.path.expanduser(self.db_path))
        try:
            rows = conn.execute(
                """SELECT m.user_id, m.agent_profile, MAX(m.updated_at) AS mem_u
                   FROM memories m
                   WHERE m.scope = 'user'
                     AND m.status = 'active'
                     AND m.category <> 'signal'
                     AND m.user_id IS NOT NULL AND m.user_id <> ''
                     AND m.agent_profile IS NOT NULL AND m.agent_profile <> ''
                   GROUP BY m.user_id, m.agent_profile
                   ORDER BY mem_u DESC, m.user_id, m.agent_profile"""
            ).fetchall()
            out: list[tuple[str, str, str, str]] = []
            for uid, prof, mem_u in rows:
                row = conn.execute(
                    "SELECT MAX(updated_at) FROM user_profiles "
                    "WHERE user_id = ? AND agent_profile = ?",
                    (uid, prof),
                ).fetchone()
                out.append((uid, prof, mem_u or "", (row[0] if row else None) or ""))
            return out
        finally:
            conn.close()

    # ── 8. 记忆压缩阶段（#538-a · 0.9.0 M6）────────────

    async def _run_compaction_stage(self, report: CuratorReport) -> None:
        """把短期 / 衰减观测按簇归纳成 curator pattern 行（docs §二 / §3.5 / §7.11）。

        纪律：
        - 开关 ``memory.compaction.enabled``（默认 **false**，灰度）与阈值
          ``memory.compaction.min_observations``（默认 3，最小 2）、
          ``memory.compaction.window_days``（默认 28）每轮经 ``config_loader`` 现读 ⇒
          改配置即生效（不重启）；开关关 ⇒ 本阶段直接返回，0.8.3 行为逐字不变。
        - 放在画像阶段**之后**：同轮 profile 不读本轮刚生成的 pattern（避免反馈环）。
        - v1 不做 LLM 生成：object 是成员 object 按频次去重拼接（``memory/compaction.py``），
          **不把 LLM 反思写回记忆**（``learning/curator_reflector.py`` 仍只出报告）。
        - 失败只进 ``report.compaction_errors`` + warning：不入 ``report.errors``、
          不影响上面的记忆整理 / 画像阶段。
        """
        from .. import config_loader

        if not config_loader.load_feature_flag("memory.compaction.enabled"):
            return

        defaults = ((config_loader.DEFAULT_CONFIG.get("memory") or {}).get("compaction") or {})
        min_observations = self._int_setting(
            "memory.compaction.min_observations",
            defaults.get("min_observations", 3),
            minimum=2,
            report=report,
        )
        window_days = self._int_setting(
            "memory.compaction.window_days",
            defaults.get("window_days", 28),
            minimum=1,
            report=report,
        )

        from .compaction import compact_patterns

        result = await compact_patterns(
            self.db_path,
            min_observations=min_observations,
            window_days=window_days,
        )
        report.compaction_created += result.created
        report.compaction_updated += result.updated
        report.compaction_skipped += result.skipped
        report.compaction_errors.extend(result.errors)
        if result.errors:
            logger.warning(
                "Curator compaction: %d cluster(s) failed (first: %s)",
                len(result.errors), result.errors[0],
            )

    @staticmethod
    def _int_setting(path: str, default: int, *, minimum: int, report: CuratorReport) -> int:
        """读非负整数配置；非法 / 过小 ⇒ 回落默认值 + warning（不失败）。"""
        from .. import config_loader

        try:
            raw = config_loader.load_config_value(path)
        except Exception as exc:  # noqa: BLE001 — 读配置失败不影响其余步骤
            logger.warning("%s 读取失败（%s）⇒ 用默认值 %r", path, exc, default)
            report.compaction_errors.append(f"{path}: {type(exc).__name__}: {exc}"[:300])
            return int(default)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            logger.warning("%s 非整数（%r）⇒ 用默认值 %r", path, raw, default)
            report.compaction_errors.append(f"{path}: not an int ({raw!r})"[:300])
            return int(default)
        if isinstance(raw, bool) or value < minimum:
            logger.warning("%s=%r 低于下限 %d ⇒ 用默认值 %r", path, raw, minimum, default)
            report.compaction_errors.append(f"{path}: {raw!r} < {minimum}"[:300])
            return int(default)
        return value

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
