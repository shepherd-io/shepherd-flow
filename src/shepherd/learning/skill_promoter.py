"""技能候选消费服务 · Skill candidate promotion (candidates → personal L3 skills).

L1 / #105 的前半段：把刻印出口 B 写进 ``skill_candidates`` 队列的候选**真正消费掉**：

  按 profile 聚合达标候选 → 去重 / 幂等 → 生成 ``SKILL.md`` 落**本 profile 私有 L3**
  → 候选标记 ``promoted`` → 追加版本记录（source_type=generated）。

硬边界（docs/design/learning-loop.md）:

1. 🔴 **只接受显式 ``profile_id``**（空 profile fail closed：不读、不写、不生成）。
   L1 沿用 L0 的 profile 作用域语义：候选聚合只读本 profile 的 ``pending`` 行。
2. 🔴 **落点只能是当前 profile 的私有 L3 目录**（``profile_skills_dir``）——
   传入 L2 共享 / L1 内置 / 别的 profile 的目录一律拒绝（:class:`ProfileScopeError`）。
3. 🔴 **证据门槛**：跨 ``>= min_sessions`` 次**独立会话**才算模式（聚合接口已按
   门槛筛选 + 独立会话指纹去重）。单次尝试不得生成/提升。handoff 证据在 L3 卡
   之前只支持已有的 ``session_digests`` 证据。
4. 🔴 **去重 / 幂等**：
   - 同一 ``(profile_id, pattern)`` 已经生成过 ⇒ 不重复生成（消费台账幂等）；
   - 已 ``promoted`` 的候选不重复消费（聚合只读 ``pending``）；
   - **已有同名活跃技能时**（任何一层：L3 / L2 / L1，或目标目录已存在）⇒
     **跳过并记录**（候选标记 ``rejected`` + 追加一条 skipped 台账），不覆盖旧技能。
5. 🔴 **原子写 + 失败保持 pending**：先写同目录临时文件再 rename，失败不留半截技能；
   LLM 不可用 / 生成内容不合法 / 写盘失败 ⇒ 候选保持 ``pending`` 并记一条 failed
   台账（可查），不静默丢失候选。

Design: docs/design/learning-loop.md
"""

from __future__ import annotations

import hashlib
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .profile_scope import ProfileScopeError, clean_profile_id
from .skill_autocreator import SkillAutoCreator, SkillCandidate
from .skill_candidates import SkillCandidateQueue, SkillCandidateRecord
from .skill_revisions import (
    append_revision,
    atomic_write_text,
    content_digest,
    is_valid_skill_name,
    pattern_already_generated,
    record_promotion_attempt,
    resolve_profile_skills_dir,
    validate_skill_content,
)

logger = logging.getLogger(__name__)

#: 候选消费的结果取值 · Outcome values.
OUTCOME_GENERATED = "generated"
OUTCOME_SKIPPED = "skipped"
OUTCOME_FAILED = "failed"

#: 同名活跃技能冲突的跳过原因前缀 · Skip reason when an active skill exists.
REASON_ACTIVE_SKILL_EXISTS = "active-skill-exists"
REASON_ALREADY_GENERATED = "already-generated"


@dataclass
class PromotionOutcome:
    """一条候选的消费结果 · Outcome for one candidate."""

    pattern: str
    skill_name: str
    outcome: str                 # generated | skipped | failed
    reason: str = ""
    path: str = ""
    revision_id: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pattern": self.pattern,
            "skill_name": self.skill_name,
            "outcome": self.outcome,
            "reason": self.reason,
            "path": self.path,
            "revision_id": self.revision_id,
        }


@dataclass
class PromotionReport:
    """一轮候选消费的汇总 · Summary of one promotion round."""

    profile_id: str
    outcomes: list[PromotionOutcome] = field(default_factory=list)
    error: str = ""

    def _pick(self, outcome: str) -> list[PromotionOutcome]:
        return [o for o in self.outcomes if o.outcome == outcome]

    @property
    def generated(self) -> list[PromotionOutcome]:
        return self._pick(OUTCOME_GENERATED)

    @property
    def skipped(self) -> list[PromotionOutcome]:
        return self._pick(OUTCOME_SKIPPED)

    @property
    def failed(self) -> list[PromotionOutcome]:
        return self._pick(OUTCOME_FAILED)

    @property
    def counts(self) -> dict[str, int]:
        return {
            "generated": len(self.generated),
            "skipped": len(self.skipped),
            "failed": len(self.failed),
        }

    @property
    def generated_names(self) -> list[str]:
        return [o.skill_name for o in self.generated]

    @property
    def has_substantive(self) -> bool:
        """是否有值得写进复盘报告的实质内容（全 0 ⇒ 定时噪音，不发）."""
        return bool(self.generated or self.skipped or self.failed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "counts": self.counts,
            "outcomes": [o.to_dict() for o in self.outcomes],
            "error": self.error,
        }


def _evidence_digest(candidate: SkillCandidateRecord) -> str:
    """证据摘要：独立会话指纹的集合哈希（不存会话原文）."""
    digests = sorted({str(d) for d in (candidate.session_digests or []) if d})
    if not digests:
        return ""
    return hashlib.sha256("|".join(digests).encode("utf-8")).hexdigest()[:16]


def _distinct_session_count(candidate: SkillCandidateRecord) -> int:
    return len({str(d) for d in (candidate.session_digests or []) if d})


class SkillPromoter:
    """消费本 profile 达标候选 ⇒ 生成个人 L3 技能 · Promote candidates to L3.

    Args:
        profile_id: 必填（空 ⇒ 公开入口 fail closed）。
        db_path: 记忆库路径（与 ``skill_candidates`` 同库不同表；缺省走 paths）。
        profile_skills_dir: 可选；必须等于本 profile 的 L3 目录，否则拒绝。
        queue: 既有 ``SkillCandidateQueue``（缺省自建，按库内门槛读）。
        llm_callable: 可选生成用 LLM（``async fn(prompt) -> str``）；
            缺省走 ``SkillAutoCreator`` 的模板路径。
        min_sessions: 证据门槛覆盖（缺省取队列配置）。
    """

    def __init__(
        self,
        profile_id: str,
        db_path: str = "",
        *,
        profile_skills_dir: str = "",
        queue: Optional[SkillCandidateQueue] = None,
        llm_callable: Optional[Any] = None,
        min_sessions: Optional[int] = None,
    ):
        self.profile_id = clean_profile_id(profile_id)
        if db_path:
            resolved_db = os.path.expanduser(db_path)
        else:
            from ..paths import get_memory_db_path

            resolved_db = get_memory_db_path()
        self.db_path = resolved_db
        self.profile_skills_dir = profile_skills_dir or ""
        self.llm_callable = llm_callable
        if queue is not None:
            self.queue = queue
        else:
            kwargs: dict[str, Any] = {}
            if min_sessions is not None:
                kwargs["min_sessions"] = int(min_sessions)
            self.queue = SkillCandidateQueue(self.db_path, **kwargs)
        self.min_sessions = (
            int(min_sessions) if min_sessions is not None else self.queue.min_sessions
        )

    # ── 路径解析 ──────────────────────────────────────────────

    def _resolve_l3(self) -> Path:
        """校验落点是本 profile 私有 L3（不接受 L2/共享/别人的目录）."""
        canonical = os.path.normpath(
            os.path.abspath(resolve_profile_skills_dir(self.profile_id))
        )
        if not self.profile_skills_dir.strip():
            return Path(canonical)
        given = os.path.normpath(
            os.path.abspath(os.path.expanduser(self.profile_skills_dir))
        )
        if os.path.realpath(given) != os.path.realpath(canonical):
            raise ProfileScopeError(
                "promotion target must be the profile's private L3 skills dir"
            )
        return Path(canonical)

    # ── 主流程 ────────────────────────────────────────────────

    async def promote_pending(
        self, *, limit: int = 20, review_run: str = ""
    ) -> PromotionReport:
        """消费本 profile 达标候选（一轮）· Consume eligible candidates once.

        Args:
            limit: 本轮最多处理多少条候选。
            review_run: 复盘 run 标识（写进版本记录 / 台账）。

        Returns:
            :class:`PromotionReport`。空 profile ⇒ 空报告（不读不写，fail closed）。
            单条候选失败只记在该条的 outcome 上，不影响同轮其它候选。
        """
        if not self.profile_id:
            logger.warning(
                "SkillPromoter.promote_pending: empty profile_id — refusing to run"
            )
            return PromotionReport(profile_id="")

        l3 = self._resolve_l3()
        candidates = self.queue.aggregate(profile_id=self.profile_id)
        report = PromotionReport(profile_id=self.profile_id)
        for candidate in candidates[: max(0, int(limit))]:
            try:
                outcome = await self._promote_one(candidate, l3, review_run=review_run)
            except Exception as exc:  # noqa: BLE001 — 单条失败不拖垮同轮
                logger.warning(
                    "SkillPromoter: candidate %r failed: %s",
                    candidate.pattern, exc,
                )
                outcome = PromotionOutcome(
                    pattern=candidate.pattern,
                    skill_name=candidate.pattern,
                    outcome=OUTCOME_FAILED,
                    reason=f"{type(exc).__name__}: {exc}",
                )
                self._record_attempt(candidate, outcome, l3)
            report.outcomes.append(outcome)
        if report.has_substantive:
            logger.info(
                "SkillPromoter: profile=%s generated=%d skipped=%d failed=%d",
                self.profile_id, len(report.generated), len(report.skipped),
                len(report.failed),
            )
        return report

    async def _promote_one(
        self,
        candidate: SkillCandidateRecord,
        l3: Path,
        *,
        review_run: str,
    ) -> PromotionOutcome:
        pattern = str(candidate.pattern or "").strip()
        skill_name = pattern

        if not skill_name or not is_valid_skill_name(skill_name):
            outcome = PromotionOutcome(
                pattern=pattern, skill_name=skill_name, outcome=OUTCOME_SKIPPED,
                reason="invalid-skill-name",
            )
            self._mark_candidate(candidate, "rejected")
            self._record_attempt(candidate, outcome, l3)
            return outcome

        # 证据门槛（聚合已按 session_count 过滤；这里再核对独立会话指纹数，
        # 防止历史行 count 虚高）。
        if candidate.session_count < self.min_sessions or (
            _distinct_session_count(candidate) < self.min_sessions
            and candidate.session_digests
        ):
            return PromotionOutcome(
                pattern=pattern, skill_name=skill_name, outcome=OUTCOME_SKIPPED,
                reason="insufficient-evidence",
            )

        evidence_digest = _evidence_digest(candidate)

        # 幂等：同一 (profile_id, pattern) 已经生成过 ⇒ 不重复生成。
        if pattern_already_generated(
            self.profile_id, pattern, db_path=self.db_path
        ):
            outcome = PromotionOutcome(
                pattern=pattern, skill_name=skill_name, outcome=OUTCOME_SKIPPED,
                reason=REASON_ALREADY_GENERATED,
            )
            self._mark_candidate(candidate, "promoted")
            self._record_attempt(candidate, outcome, l3,
                                 evidence_digest=evidence_digest)
            return outcome

        # 同名活跃技能（任何一层）⇒ 跳过并记录，不覆盖。
        if self._active_skill_exists(skill_name, l3):
            outcome = PromotionOutcome(
                pattern=pattern, skill_name=skill_name, outcome=OUTCOME_SKIPPED,
                reason=f"{REASON_ACTIVE_SKILL_EXISTS}:{skill_name}",
            )
            self._mark_candidate(candidate, "rejected")
            self._record_attempt(candidate, outcome, l3,
                                 evidence_digest=evidence_digest)
            return outcome

        # 生成（复用 SkillAutoCreator 的格式与 LLM / 模板路径）。
        skill_doc = await self._generate(candidate, skill_name, evidence_digest)
        problem = validate_skill_content(skill_doc, skill_name)
        if problem:
            outcome = PromotionOutcome(
                pattern=pattern, skill_name=skill_name, outcome=OUTCOME_FAILED,
                reason=f"invalid-generated-content:{problem}",
            )
            self._record_attempt(candidate, outcome, l3,
                                 evidence_digest=evidence_digest)
            return outcome

        # 原子写：本 profile L3/<skill>/SKILL.md（失败不留半截技能）。
        skill_dir = l3 / skill_name
        skill_md = skill_dir / "SKILL.md"
        created_dir = not skill_dir.exists()
        try:
            skill_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_text(skill_md, skill_doc)
        except OSError as exc:
            if created_dir:
                try:
                    skill_dir.rmdir()
                except OSError:
                    pass
            outcome = PromotionOutcome(
                pattern=pattern, skill_name=skill_name, outcome=OUTCOME_FAILED,
                reason=f"write-failed:{type(exc).__name__}: {exc}",
            )
            self._record_attempt(candidate, outcome, l3,
                                 evidence_digest=evidence_digest)
            return outcome

        after_digest = content_digest(skill_doc)
        revision_id = append_revision(
            profile_id=self.profile_id,
            skill_name=skill_name,
            action="generate",
            source="skill_promoter",
            review_run=review_run,
            candidate_pattern=pattern,
            evidence_digest=evidence_digest,
            before_digest="",
            after_digest=after_digest,
            content_snapshot=skill_doc,
            detail={
                "title": candidate.title,
                "trigger": candidate.trigger,
                "confidence": candidate.confidence,
                "session_count": candidate.session_count,
                "user_id": candidate.user_id,
            },
            db_path=self.db_path,
        )
        self._mark_candidate(candidate, "promoted")
        outcome = PromotionOutcome(
            pattern=pattern, skill_name=skill_name, outcome=OUTCOME_GENERATED,
            path=str(skill_md), revision_id=revision_id,
        )
        self._record_attempt(
            candidate, outcome, l3, evidence_digest=evidence_digest,
            revision_id=revision_id, after_digest=after_digest,
        )
        return outcome

    # ── 辅助 ──────────────────────────────────────────────────

    def _active_skill_exists(self, skill_name: str, l3: Path) -> bool:
        """同名活跃技能是否已存在（本层目录 / 任何可解析技能层）."""
        if (l3 / skill_name).exists():
            return True
        try:
            from ..paths import resolve_skill_dirs
            from ..skills.loader import _iter_skill_mds

            for root in resolve_skill_dirs(self.profile_id):
                root_path = Path(root)
                if not root_path.is_dir():
                    continue
                for skill_md in _iter_skill_mds(root_path):
                    if skill_md.parent.name == skill_name:
                        return True
        except Exception as exc:  # noqa: BLE001 — 查不到层级就退回只看 L3 目录
            logger.debug("SkillPromoter: layer scan failed: %s", exc)
        return False

    async def _generate(
        self,
        candidate: SkillCandidateRecord,
        skill_name: str,
        evidence_digest: str,
    ) -> str:
        """调用既有生成能力（SkillAutoCreator）产出 SKILL.md 文本."""
        creator = SkillAutoCreator(
            trajectory_db=None,
            llm_callable=self.llm_callable,
            output_dir=str(self._resolve_l3()),
        )
        draft = SkillCandidate(
            name=skill_name,
            tools=[],
            session_count=candidate.session_count,
            description=candidate.title or candidate.trigger,
            title=candidate.title,
            trigger=candidate.trigger,
            source_pattern=candidate.pattern,
            evidence_digest=evidence_digest,
            evidence_sessions=candidate.session_count,
        )
        return await creator.generate_skill(draft)

    def _mark_candidate(self, candidate: SkillCandidateRecord, status: str) -> None:
        try:
            self.queue.mark_status(
                candidate.pattern, status,
                profile_id=self.profile_id, user_id=candidate.user_id,
            )
        except Exception as exc:  # noqa: BLE001 — 状态标记失败只记日志
            logger.warning(
                "SkillPromoter: mark_status(%s) failed for %r: %s",
                status, candidate.pattern, exc,
            )

    def _record_attempt(
        self,
        candidate: SkillCandidateRecord,
        outcome: PromotionOutcome,
        l3: Path,
        *,
        evidence_digest: str = "",
        revision_id: Optional[int] = None,
        after_digest: str = "",
    ) -> None:
        """追加一条候选消费台账（生成 / 跳过 / 失败都要可查）."""
        try:
            record_promotion_attempt(
                profile_id=self.profile_id,
                pattern=candidate.pattern,
                skill_name=outcome.skill_name,
                status=outcome.outcome,
                reason=outcome.reason,
                evidence_digest=evidence_digest or _evidence_digest(candidate),
                revision_id=revision_id,
                detail={
                    "session_count": candidate.session_count,
                    "confidence": candidate.confidence,
                    "skill_path": outcome.path,
                    "after_digest": after_digest,
                    "target_dir": str(l3),
                },
                db_path=self.db_path,
            )
        except Exception as exc:  # noqa: BLE001 — 台账失败不影响结果返回
            logger.warning("SkillPromoter: attempt ledger write failed: %s", exc)
