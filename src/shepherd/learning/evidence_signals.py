"""信号识别、观测指纹与门槛 · Signal identification, observation keys and thresholds (#134 · M2).

``docs/design/learning-review-evidence.md`` §3 / §十一 M2 的第一块。做三件事：

1. 🔴 **六类信号闭集**：``correction`` / ``repeated_failure`` / ``high_impact_incident`` /
   ``contradictory_guidance`` / ``obsolete_assumption`` / ``successful_method`` —— 关闭集之外
   一律**不识别**（:func:`normalize_signal_kind` 抛 ``ValueError``；:func:`assess` 给
   ``reason="unrecognized"`` 且 ``eligible=False``）。
2. 🔴 **观测指纹是纯函数**：``observation_key = digest(profile_id | signal_kind | subject_kind |
   subject_key | evidence_anchor_digest)`` —— 同一观测在同一会话只算一次观测；指纹只含摘要，
   **不含正文**。
3. 🔴 **门槛与安静复盘**：``correction`` / ``high_impact_incident`` / ``contradictory_guidance`` /
   ``obsolete_assumption`` 一次即可；``repeated_failure`` ≥ ``min_observations``（缺省 2）；
   ``successful_method`` ≥ ``max(min_observations, min_sessions)``（沿用刻印候选的 3）。
   未达门槛 ⇒ **安静**（``eligible=False`` / ``quiet=True``）：不出提案、不发通知，只留计数。
   **不设零门槛**：门槛下限为 1（零门槛 = 回到逐事件写资产的老问题）。

与 :mod:`.proposal_store` 的关系：闭集（``SIGNAL_KINDS`` / ``SUBJECT_KINDS``）与指纹口径
是同一套 —— 直接复用，不复制；本模块只负责「识别 / 指纹 / 门槛」，落库走
:func:`observe_signal`（对 ``record_observation`` 的薄封装，派生 ``observation_key`` 后再写）。

Design: docs/design/learning-review-evidence.md
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .profile_scope import ProfileScopeError, clean_profile_id
from .proposal_store import (
    SIGNAL_KINDS,
    SUBJECT_KINDS,
    count_observations,
    record_observation,
)

__all__ = [
    "DEFAULT_MIN_OBSERVATIONS",
    "DEFAULT_MIN_SESSIONS",
    "ONE_SHOT_SIGNAL_KINDS",
    "SIGNAL_KINDS",
    "SUBJECT_KINDS",
    "THRESHOLDED_SIGNAL_KINDS",
    "SignalObservation",
    "SignalVerdict",
    "assess",
    "evidence_anchor_digest",
    "normalize_signal_kind",
    "normalize_subject_kind",
    "observation_key",
    "observation_key_for",
    "observe_signal",
    "threshold_for",
]

#: ``repeated_failure`` 的缺省独立观测门槛 · Default independent-observation gate.
DEFAULT_MIN_OBSERVATIONS = 2

#: ``successful_method`` 的缺省会话门槛（沿用刻印候选的 ``min_sessions``）· Session gate.
DEFAULT_MIN_SESSIONS = 3

#: 一次即可进入验证的信号（§3.2）· Signals that are enough to be reviewed after one observation.
ONE_SHOT_SIGNAL_KINDS: tuple[str, ...] = (
    "correction",
    "high_impact_incident",
    "contradictory_guidance",
    "obsolete_assumption",
)

#: 需要跨独立观测 / 跨独立会话重复才进入验证的信号 · Signals gated on repetition.
THRESHOLDED_SIGNAL_KINDS: tuple[str, ...] = (
    "repeated_failure",
    "successful_method",
)

if (set(ONE_SHOT_SIGNAL_KINDS) | set(THRESHOLDED_SIGNAL_KINDS)) != set(SIGNAL_KINDS):
    raise RuntimeError("evidence_signals: signal partition drifted from SIGNAL_KINDS")


# ── 归一化 · Normalisation ──────────────────────────────────────────────


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def normalize_signal_kind(signal_kind: Any) -> str:
    """校验信号类别（闭集）· Validate a signal kind against the closed set.

    Raises:
        ValueError: 不在六类闭集内。
    """
    kind = str(signal_kind or "").strip().lower()
    if kind not in SIGNAL_KINDS:
        raise ValueError(
            f"invalid signal_kind: {signal_kind!r} (valid: {', '.join(SIGNAL_KINDS)})"
        )
    return kind


def normalize_subject_kind(subject_kind: Any) -> str:
    """校验观测主体类别（闭集）· Validate a subject kind against the closed set.

    Raises:
        ValueError: 不在 ``SUBJECT_KINDS`` 闭集内。
    """
    subj = str(subject_kind or "").strip().lower()
    if subj not in SUBJECT_KINDS:
        raise ValueError(
            f"invalid subject_kind: {subject_kind!r} (valid: {', '.join(SUBJECT_KINDS)})"
        )
    return subj


# ── 观测指纹（纯函数）· Observation fingerprints (pure) ──────────────────


def evidence_anchor_digest(*tokens: Any) -> str:
    """证据锚的摘要（纯函数，不含正文）· Digest of the evidence anchor tokens.

    典型输入：工具名 + 错误类别 / 路径 + 内容摘要 / memory id。空 token 忽略；
    全空 ⇒ 空串（调用方据此判缺锚）。

    >>> evidence_anchor_digest("bash", "exit=127")
    """
    parts = [" ".join(str(token or "").split()) for token in tokens]
    if not any(parts):
        return ""
    return _digest("|".join(parts))


def observation_key(
    profile_id: Any,
    signal_kind: Any,
    subject_kind: Any,
    subject_key: Any,
    evidence_anchor: Any,
) -> str:
    """观测指纹（纯函数）· Pure ``observation_key`` derivation (§3.2).

    ``digest(profile_id | signal_kind | subject_kind | subject_key |
    evidence_anchor_digest)`` —— 同一会话 / 同一任务里的重复摘要落到同一把钥匙；
    证据变了（锚变）才是新观测。

    Args:
        profile_id: 必填；空 ⇒ :class:`ProfileScopeError`（fail closed）。
        signal_kind: 六类信号闭集之一。
        subject_kind: 观测主体闭集之一。
        subject_key: 主体键（工具名 / 命令类别 / 路径 / 技能名 …）。
        evidence_anchor: 证据锚摘要（通常来自 :func:`evidence_anchor_digest`）。

    Raises:
        ProfileScopeError: ``profile_id`` 为空。
        ValueError: 闭集字段非法，或 ``subject_key`` / ``evidence_anchor`` 为空。
    """
    pid = clean_profile_id(profile_id)
    if not pid:
        raise ProfileScopeError("profile_id is required for an observation key")
    sig = normalize_signal_kind(signal_kind)
    subj = normalize_subject_kind(subject_kind)
    key = " ".join(str(subject_key or "").split())
    anchor = " ".join(str(evidence_anchor or "").split())
    if not key:
        raise ValueError("subject_key is required for an observation key")
    if not anchor:
        raise ValueError("evidence_anchor is required for an observation key")
    return _digest(f"{pid}|{sig}|{subj}|{key}|{anchor}")


def observation_key_for(
    profile_id: Any,
    signal_kind: Any,
    subject_kind: Any,
    subject_key: Any,
    *anchor_tokens: Any,
) -> str:
    """一步派生：原始锚 token → 锚摘要 → ``observation_key`` · Anchor tokens to key."""
    return observation_key(
        profile_id,
        signal_kind,
        subject_kind,
        subject_key,
        evidence_anchor_digest(*anchor_tokens),
    )


# ── 门槛与安静复盘 · Thresholds and quiet review ────────────────────────


def threshold_for(
    signal_kind: Any,
    *,
    min_observations: Any = DEFAULT_MIN_OBSERVATIONS,
    min_sessions: Any = DEFAULT_MIN_SESSIONS,
) -> int:
    """该类信号的独立观测门槛（下限 1，不设零门槛）· Independent-observation gate.

    - ``repeated_failure`` ⇒ ``min_observations``（缺省 2）
    - ``successful_method`` ⇒ ``max(min_observations, min_sessions)``（缺省 3）
    - 其余四类 ⇒ 1（一次即可进入验证）

    Raises:
        ValueError: ``signal_kind`` 不在闭集内。
    """
    kind = normalize_signal_kind(signal_kind)
    floor = max(1, _as_int(min_observations, DEFAULT_MIN_OBSERVATIONS))
    sessions = max(1, _as_int(min_sessions, DEFAULT_MIN_SESSIONS))
    if kind == "repeated_failure":
        return floor
    if kind == "successful_method":
        return max(floor, sessions)
    return 1


@dataclass(frozen=True)
class SignalVerdict:
    """门槛判定结果 · Gate verdict for one signal.

    ``eligible=False`` 就是**安静复盘**：不出提案、不发通知，只留计数。
    """

    signal_kind: str
    count: int
    threshold: int
    eligible: bool
    reason: str = "eligible"

    @property
    def quiet(self) -> bool:
        """未达门槛 / 不识别 ⇒ 安静（无提案）· Quiet means no proposal is produced."""
        return not self.eligible

    def to_dict(self) -> dict[str, Any]:
        return {
            "signal_kind": self.signal_kind,
            "count": self.count,
            "threshold": self.threshold,
            "eligible": self.eligible,
            "reason": self.reason,
            "quiet": self.quiet,
        }


def _observation_count(observations: Any) -> int:
    """独立观测数 · Count distinct observations from an int or a sequence of digests."""
    if isinstance(observations, (list, tuple, set, frozenset)):
        cleaned = {str(item).strip() for item in observations if str(item).strip()}
        return len(cleaned)
    return max(0, _as_int(observations, 0))


def assess(
    signal_kind: Any,
    observations: Any = 0,
    *,
    min_observations: Any = DEFAULT_MIN_OBSERVATIONS,
    min_sessions: Any = DEFAULT_MIN_SESSIONS,
) -> SignalVerdict:
    """按门槛判定一个信号是否可进入验证 · Gate one signal by its own threshold.

    关闭集之外（闲聊 / 一次性瞬态报错 / 本轮进度）**不识别**：返回
    ``eligible=False, reason="unrecognized"``（不是异常 —— 噪声本来就会被看见）。

    Args:
        signal_kind: 六类闭集之一；之外 ⇒ ``unrecognized``。
        observations: 独立观测数，或独立观测 / 会话摘要的序列（按去重后的条数计）。
    """
    raw = str(signal_kind or "").strip().lower()
    count = _observation_count(observations)
    if raw not in SIGNAL_KINDS:
        return SignalVerdict(
            signal_kind=raw,
            count=count,
            threshold=0,
            eligible=False,
            reason="unrecognized",
        )
    threshold = threshold_for(
        raw, min_observations=min_observations, min_sessions=min_sessions
    )
    eligible = count >= threshold
    return SignalVerdict(
        signal_kind=raw,
        count=count,
        threshold=threshold,
        eligible=eligible,
        reason="eligible" if eligible else "below_threshold",
    )


# ── 薄封装：记一条观测 + 判门槛 · Record one observation, then gate ──────


@dataclass(frozen=True)
class SignalObservation:
    """``observe_signal`` 的结果 · Outcome of recording one signal observation."""

    observation_key: str
    is_new: bool
    verdict: SignalVerdict

    @property
    def count(self) -> int:
        return self.verdict.count

    @property
    def eligible(self) -> bool:
        return self.verdict.eligible

    @property
    def quiet(self) -> bool:
        return self.verdict.quiet

    @property
    def reason(self) -> str:
        return self.verdict.reason

    def to_dict(self) -> dict[str, Any]:
        payload = self.verdict.to_dict()
        payload["observation_key"] = self.observation_key
        payload["is_new"] = self.is_new
        return payload


def observe_signal(
    profile_id: Any,
    *,
    signal_kind: Any,
    subject_kind: Any,
    subject_key: str,
    session_digest: str,
    evidence_anchor: str,
    evidence_digest: str = "",
    subject_ref: str = "",
    observed_at: float | None = None,
    persist: bool = True,
    min_observations: Any = DEFAULT_MIN_OBSERVATIONS,
    min_sessions: Any = DEFAULT_MIN_SESSIONS,
    db_path: str = "",
) -> SignalObservation:
    """记一条信号观测并按门槛判定（写路径 fail closed）· Record + gate one observation.

    同一 ``(profile_id, observation_key, session_digest)`` 幂等 —— 同一会话里的重复摘要
    只算一次观测（:func:`~shepherd.learning.proposal_store.record_observation` 的唯一约束）；
    观测计数 = 不同 ``session_digest`` 的条数。

    Args:
        profile_id: 必填；空 ⇒ :class:`ProfileScopeError`。
        evidence_anchor: 证据锚摘要（通常来自 :func:`evidence_anchor_digest`）。
        evidence_digest: 证据摘要；缺省沿用锚摘要。
        persist: ``False`` ⇒ 只算指纹 + 当前计数（干跑），不写库。

    Raises:
        ProfileScopeError: ``profile_id`` 为空。
        ValueError: 闭集字段非法，或缺 ``subject_key`` / ``evidence_anchor`` /
            ``session_digest``（写入路径）。
    """
    pid = clean_profile_id(profile_id)
    if not pid:
        raise ProfileScopeError("profile_id is required to record an observation")
    kind = normalize_signal_kind(signal_kind)
    subj = normalize_subject_kind(subject_kind)
    anchor = " ".join(str(evidence_anchor or "").split())
    sess = str(session_digest or "").strip()
    if not sess:
        raise ValueError("session_digest is required to record an observation")
    key = observation_key(pid, kind, subj, subject_key, anchor)
    ev_digest = str(evidence_digest or "").strip() or anchor
    is_new = False
    if persist:
        is_new = record_observation(
            pid,
            key,
            kind,
            subj,
            sess,
            ev_digest,
            subject_ref=subject_ref,
            observed_at=observed_at,
            db_path=db_path,
        )
    count = count_observations(pid, key, db_path=db_path)
    verdict = assess(
        kind,
        count,
        min_observations=min_observations,
        min_sessions=min_sessions,
    )
    return SignalObservation(observation_key=key, is_new=is_new, verdict=verdict)


def outcome_dicts(observations: Sequence[SignalObservation | Mapping[str, Any]]) -> list[dict]:
    """把一组观测结果转成字典（计数事件用）· Plain dicts for counter events."""
    out: list[dict[str, Any]] = []
    for item in observations or []:
        if isinstance(item, SignalObservation):
            out.append(item.to_dict())
        elif isinstance(item, Mapping):
            out.append(dict(item))
    return out
