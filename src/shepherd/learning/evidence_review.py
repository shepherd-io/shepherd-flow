"""主张验证、价值评分与「确定性检查优先」 · Evidence review (#134 · M2).

``docs/design/learning-review-evidence.md`` §4 / §5 / §6 判定顺序的**第一优先项** / §十一 M2。
输入是「信号 + 主张 + 证据引用」，输出是**提案候选**（尚未落库、未进收件箱）：

1. 🔴 **主张拆分**（§4.1）：``preference`` / ``design_intent``（人想要什么）与 ``behavioral``
   （现在实际怎样）是两类；一句话里混着两类就拆成两条。intent **只能由人的显式表述确认**：
   启发式只在看到意图标记时才敢判 intent，缺省保守判 ``behavioral``。
2. 🔴 **证据引用校验**（§4.2）：``evidence_ref.kind`` 闭集 + ``digest`` 必填 + ``authoritative``；
   命令类证据**必须**带「最小代表操作」（``operation``）与退出码，只有 ``--version`` 的命令
   不算权威，会话摘要 / 转述一律降级为非权威。
3. 🔴 **反例、版本、复查条件必填**（§4.2–§4.3）：未解决反例不得判 ``verified``；
   ``applicable_versions`` 空 = 未限定；``recheck_condition`` 至少一条，缺失 ⇒ 自动补
   ``manual`` + 缺省 TTL（并且始终有一个 ``expires_at`` 兜底）。
4. 🔴 **verification 四值推导**（§4.4）：
   ``verified``（≥1 权威 supports 且无未解决反例）/ ``contradicted``（≥1 权威 contradicts）/
   ``provisional``（无权威证据 / 只有摘要 / 只有版本查询 / 反例未解决）/ ``intent``
   （偏好 / 设计意图；与实现证据矛盾时**保留意图 + 标差异**，**不得升为现状事实**）。
5. 🔴 **价值评分只排序、不越权**（§5）：五维固定权重；``provisional`` 不得排在 ``verified``
   之前，``provisional`` 的证据质量维度封顶；缺证据（行为断言无任何证据引用）⇒ **不出提案**
   （分数不能补偿）。**确定性检查优先**：能被 preflight / 回归测试可靠防住的失败 ⇒
   ``destination=check`` 优先。

边界：归属判定（§6 全表）与「比较后再写」的六动作（§7）由 **M3** 在
:func:`resolve_destination` / :func:`review` 的 override 之上补齐 —— 本模块只做
「确定性检查优先」这一条 + 显式 override 透传，不搜索任何资产、不写库。

Design: docs/design/learning-review-evidence.md
"""

from __future__ import annotations

import datetime as _dt
import math
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .evidence_signals import (
    DEFAULT_MIN_OBSERVATIONS,
    DEFAULT_MIN_SESSIONS,
)
from .evidence_signals import (
    assess as assess_signal,
)
from .profile_scope import ProfileScopeError, clean_profile_id
from .proposal_store import (
    ACTIONS,
    CLAIM_KINDS,
    DESTINATIONS,
    LIMIT_CLAIM_TEXT,
    LIMIT_EXPECTED_CHANGE,
    LIMIT_PROPOSED_CHANGE,
    LIMIT_RATIONALE,
    LIMIT_REF,
    PROPOSAL_SOURCES,
    SCOPES,
    SIGNAL_KINDS,
    VERIFICATION_VALUES,
    claim_fingerprint_of,
    evidence_digest_of,
)

__all__ = [
    "CLAIM_INTENT_KINDS",
    "EVIDENCE_KINDS",
    "EVIDENCE_RESULTS",
    "RECHECK_TYPES",
    "VALUE_DIMENSIONS",
    "VALUE_WEIGHTS",
    "VERIFICATION_RANK",
    "Claim",
    "ClaimReview",
    "ReviewResult",
    "ValueScore",
    "build_candidate",
    "classify_claim_kind",
    "default_value_dims",
    "derive_verification",
    "evidence_quality_score",
    "normalize_counterexamples",
    "normalize_evidence",
    "normalize_recheck_condition",
    "normalize_versions",
    "prefers_deterministic_check",
    "rank_proposals",
    "resolve_destination",
    "review",
    "review_claim",
    "score_value",
    "split_claims",
    "validate_counterexample",
    "validate_evidence_ref",
]

# ── 闭集 · Closed sets（§4）─────────────────────────────────────────────

#: 证据引用类型（闭集）· The only evidence kinds.
EVIDENCE_KINDS: tuple[str, ...] = (
    "command",
    "file",
    "test",
    "api",
    "db",
    "kb",
    "skill",
    "memory",
    "conversation",
    "version",
)

#: 证据结果（闭集）· What the evidence says about the claim.
EVIDENCE_RESULTS: tuple[str, ...] = ("supports", "contradicts", "inconclusive")

#: 复查条件类型（闭集）· The only recheck condition types.
RECHECK_TYPES: tuple[str, ...] = (
    "version_changed",
    "content_changed",
    "expires_at",
    "before_apply",
    "manual",
)

#: 「人想要什么」的主张 · Claims that express human intent, never current-state facts.
CLAIM_INTENT_KINDS: tuple[str, ...] = ("preference", "design_intent")

#: ``applicable_versions`` 允许的槽位 · Version slots (empty = unconstrained).
VERSION_SLOTS: tuple[str, ...] = ("framework", "tool", "platform")

#: 缺省 TTL（天）· Default provisional / recheck TTL in days.
DEFAULT_TTL_DAYS = 30

# ── 五维评分（固定权重常量，v1 不做配置项）· Fixed value weights ─────────

VALUE_DIMENSIONS: tuple[str, ...] = (
    "reuse",
    "cost_of_error",
    "judgment_gain",
    "evidence_quality",
    "stability",
)

VALUE_WEIGHTS: dict[str, float] = {
    "reuse": 0.20,
    "cost_of_error": 0.25,
    "judgment_gain": 0.25,
    "evidence_quality": 0.20,
    "stability": 0.10,
}

#: 排序分层：``provisional`` 永远排在 ``verified`` / ``contradicted`` 之后 · Rank tiers.
VERIFICATION_RANK: dict[str, int] = {
    "verified": 0,
    "contradicted": 0,
    "intent": 1,
    "provisional": 2,
}

#: ``provisional`` 的证据质量维度封顶 · Evidence-quality cap for provisional claims.
PROVISIONAL_EVIDENCE_QUALITY_CAP = 0.35

_VERSION_CONSTRAINT_RE = re.compile(r"^[0-9A-Za-z.*_+\-<>=!~^|,\s]+$")
_VERSION_QUERY_RE = re.compile(r"(^|\s)(--version|version|-v)(\s|$)", re.IGNORECASE)
_SENTENCE_SPLIT = re.compile(r"(?<=[。；;!?！？])\s*|\n+")
_CONTRAST_SPLIT = re.compile(
    r"(?:\s*[,，]?\s*)(?:但是|但|不过|然而|可是)"
    r"|\s*[,，]?\s*\b(?:but|however|yet)\b\s*",
    re.IGNORECASE,
)

#: 意图标记（保守：只有看到这些才敢判 intent）· Intent markers (conservative).
_INTENT_MARKERS: tuple[str, ...] = (
    "应该",
    "应当",
    "目标架构",
    "目标是",
    "约定",
    "以后都",
    "必须",
    "should",
    "ought to",
    "must ",
    "we want",
    "goal",
    "design intent",
    "target architecture",
)

#: 偏好标记 · Preference markers.
_PREFERENCE_MARKERS: tuple[str, ...] = (
    "我更喜欢",
    "更喜欢",
    "偏好",
    "宁愿",
    "喜欢用",
    "prefer",
    "would rather",
)


# ── 小工具 · Helpers ────────────────────────────────────────────────────


def _choice(name: str, value: Any, choices: Sequence[str]) -> str:
    text = str(value or "").strip().lower()
    if text not in choices:
        raise ValueError(f"invalid {name}: {value!r} (valid: {', '.join(choices)})")
    return text


def _clip(value: Any, limit: int) -> str:
    if value is None:
        return ""
    return str(value)[:limit]


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clamp01(value: Any) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(num):
        return 0.0
    return max(0.0, min(1.0, num))


def _as_ts(value: Any) -> float | None:
    """时间戳归一化（epoch 秒 / ISO8601）· Normalise an epoch or ISO timestamp."""
    if value is None or str(value).strip() == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    try:
        parsed = _dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.UTC)
    return parsed.timestamp()


def _iso_text(value: Any, *, field_name: str = "observed_at") -> str:
    """``observed_at`` 归一化为 ISO8601 文本；给了但解析不了 ⇒ ``ValueError``。"""
    if value is None or str(value).strip() == "":
        return ""
    ts = _as_ts(value)
    if ts is None:
        raise ValueError(f"invalid {field_name}: {value!r}")
    return _dt.datetime.fromtimestamp(ts, tz=_dt.UTC).isoformat()


# ── 适用版本 · Applicable versions ──────────────────────────────────────


def normalize_versions(versions: Any) -> dict[str, str]:
    """``applicable_versions`` 归一化（空 = 未限定）· Normalise version constraints.

    ``{framework: ">=0.8.0,<0.9.0", tool: "…", platform: "…"}``；未知槽位 ⇒ ``ValueError``。
    空串值忽略（= 该槽位未限定）；约束文本做轻量字符校验。
    """
    if versions is None:
        return {}
    if not isinstance(versions, Mapping):
        raise ValueError("applicable_versions must be a mapping")  # noqa: TRY004
    out: dict[str, str] = {}
    for raw_key, raw_value in versions.items():
        key = _choice("version slot", str(raw_key or "").strip().lower(), VERSION_SLOTS)
        text = " ".join(str(raw_value or "").split())
        if not text:
            continue
        if not _VERSION_CONSTRAINT_RE.match(text):
            raise ValueError(f"invalid version constraint for {key}: {raw_value!r}")
        out[key] = text[:LIMIT_REF]
    return out


# ── 证据引用 · Evidence refs（§4.2）──────────────────────────────────────


def _is_version_query(text: str) -> bool:
    return bool(_VERSION_QUERY_RE.search(f" {text} "))


def _command_ref_details(
    item: Mapping[str, Any], claimed: bool
) -> dict[str, Any]:
    """命令类证据：必须带最小代表操作 + 真实退出码（§4.2）· Validate a command ref."""
    operation = " ".join(str(item.get("operation") or "").split())
    if not operation:
        raise ValueError(
            "command evidence requires operation (the minimal representative operation, "
            "not just --version)"
        )
    raw_exit = item.get("exit_code")
    exit_code: int | None
    if isinstance(raw_exit, bool):
        exit_code = None
    elif isinstance(raw_exit, int):
        exit_code = raw_exit
    elif raw_exit is not None and str(raw_exit).strip() != "":
        exit_code = _as_int(str(raw_exit).strip(), -1)
        if exit_code == -1:
            exit_code = None
    else:
        exit_code = None
    version_only = _is_version_query(operation) or bool(item.get("version_only"))
    reasons: list[str] = []
    if version_only:
        reasons.append("version_query_only")
    if exit_code is None:
        reasons.append("missing_exit_code")
    authoritative = bool(claimed) and not reasons
    return {
        "operation": operation[:LIMIT_REF],
        "exit_code": exit_code,
        "version_only": version_only,
        "authoritative": authoritative,
        "authoritative_downgraded": bool(claimed) and bool(reasons),
        "downgrade_reasons": reasons,
    }


def validate_evidence_ref(ref: Mapping[str, Any]) -> dict[str, Any]:
    """校验一条证据引用（kind 闭集 + ``ref`` + ``digest`` + ``authoritative``）· Validate one ref.

    只有「直接读源头」的结果才是 ``authoritative: true``；下面两类**强制降级**为非权威
    （``authoritative_downgraded=True``，原因写 ``downgrade_reasons``）：

    - ``command``：必须带最小代表操作 ``operation``（缺 ⇒ ``ValueError``）；只有
      ``--version`` / 缺退出码 ⇒ 降级；
    - ``conversation``：会话摘要 / 转述永远不是权威证据 ⇒ 降级。

    Raises:
        ValueError: 不是映射 / ``kind`` 不在闭集 / ``ref`` 或 ``digest`` 为空 /
            命令证据缺最小代表操作 / ``observed_at`` 或 ``version`` 形状非法。
    """
    if not isinstance(ref, Mapping):
        raise ValueError("evidence ref must be a mapping")  # noqa: TRY004
    kind = _choice("evidence kind", ref.get("kind"), EVIDENCE_KINDS)
    ref_text = " ".join(str(ref.get("ref") or "").split())
    if not ref_text:
        raise ValueError("evidence ref is required")
    result = _choice("evidence result", ref.get("result") or "inconclusive", EVIDENCE_RESULTS)
    digest = str(ref.get("digest") or "").strip()
    if not digest:
        raise ValueError("evidence digest is required (store a digest, never original text)")
    claimed = bool(ref.get("authoritative", False))
    normalized: dict[str, Any] = {
        "kind": kind,
        "ref": ref_text[:LIMIT_REF],
        "result": result,
        "digest": digest[:200],
        "observed_at": _iso_text(ref.get("observed_at")),
        "version": normalize_versions(ref.get("version")),
        "authoritative": claimed,
        "authoritative_downgraded": False,
        "downgrade_reasons": [],
    }
    if kind == "command":
        details = _command_ref_details(ref, claimed)
        reasons = list(details.pop("downgrade_reasons"))
        normalized.update(details)
        normalized["downgrade_reasons"] = reasons
    elif kind == "conversation":
        normalized["authoritative"] = False
        if claimed:
            normalized["authoritative_downgraded"] = True
            normalized["downgrade_reasons"] = ["conversation_is_not_authoritative"]
    elif kind == "version":
        normalized["version_only"] = True
    return normalized


def normalize_evidence(refs: Any) -> list[dict[str, Any]]:
    """校验证据引用列表 · Validate a list of evidence refs (mapping accepted as one)."""
    if refs is None:
        return []
    if isinstance(refs, Mapping):
        refs = [refs]
    if not isinstance(refs, (list, tuple)):
        raise ValueError("evidence must be a list of evidence refs")  # noqa: TRY004
    out: list[dict[str, Any]] = []
    for item in refs:
        if item is None:
            continue
        out.append(validate_evidence_ref(item))
    return out


def validate_counterexample(item: Mapping[str, Any]) -> dict[str, Any]:
    """校验一条反例（必须是 ``result='contradicts'``，带 ``resolved``）· Validate a counterexample."""
    data = validate_evidence_ref(item)
    if data["result"] != "contradicts":
        raise ValueError("counterexample must have result='contradicts'")
    if isinstance(item, Mapping):
        data["resolved"] = bool(item.get("resolved", False))
    else:  # pragma: no cover — validate_evidence_ref 已保证是映射
        data["resolved"] = False
    return data


def normalize_counterexamples(items: Any) -> list[dict[str, Any]]:
    """校验反例列表 · Validate a list of counterexamples."""
    if items is None:
        return []
    if isinstance(items, Mapping):
        items = [items]
    if not isinstance(items, (list, tuple)):
        raise ValueError("counterexamples must be a list")  # noqa: TRY004
    return [validate_counterexample(item) for item in items if item is not None]


# ── 复查条件 · Recheck condition（§4.3）──────────────────────────────────


def _normalize_condition(item: Any) -> dict[str, Any]:
    if isinstance(item, str):
        raw: Mapping[str, Any] = {"type": item}
    elif isinstance(item, Mapping):
        raw = item
    else:
        raise ValueError(f"invalid recheck condition: {item!r}")  # noqa: TRY004
    ctype = _choice("recheck type", raw.get("type"), RECHECK_TYPES)
    cond: dict[str, Any] = {"type": ctype}
    for key in ("path", "digest", "version", "versions", "note"):
        value = raw.get(key)
        if value:
            cond[key] = _clip(" ".join(str(value).split()), LIMIT_REF)
    if ctype == "expires_at":
        ts = _as_ts(raw.get("expires_at"))
        if ts is not None:
            cond["expires_at"] = ts
    return cond


def normalize_recheck_condition(
    condition: Any,
    *,
    now: float | None = None,
    ttl_days: Any = DEFAULT_TTL_DAYS,
    required: bool = True,
) -> dict[str, Any]:
    """复查条件必填 / 缺失自动补 ``manual`` + TTL，并始终带 ``expires_at`` 兜底.

    输入可以是字符串（一种类型）、条件字典、条件列表，或 ``{"conditions": [...]}`` /
    ``{"types": [...]}``。``required=False``（intent / 偏好主张）时允许为空。输出：

    ``{"types": [...], "conditions": [...], "expires_at": <epoch>, "ttl_days": 30,
    "auto_filled": bool}``

    Raises:
        ValueError: 条件类型不在闭集内，或形状非法。
    """
    base = time.time() if now is None else float(now)
    ttl = max(1, _as_int(ttl_days, DEFAULT_TTL_DAYS))
    raw_items: list[Any] = []
    if isinstance(condition, Mapping):
        if isinstance(condition.get("conditions"), (list, tuple)):
            raw_items = list(condition["conditions"])
        elif isinstance(condition.get("types"), (list, tuple)):
            raw_items = list(condition["types"])
        elif condition:
            raw_items = [condition]
    elif isinstance(condition, (list, tuple)):
        raw_items = list(condition)
    elif isinstance(condition, str) and condition.strip():
        raw_items = [condition]
    conditions: list[dict[str, Any]] = [
        _normalize_condition(item)
        for item in raw_items
        if item is not None and not (isinstance(item, str) and not item.strip())
    ]
    auto_filled = False
    if not conditions:
        if not required:
            return {
                "types": [],
                "conditions": [],
                "expires_at": None,
                "ttl_days": ttl,
                "auto_filled": False,
            }
        conditions = [{"type": "manual"}]
        auto_filled = True
    expires: list[float] = []
    for cond in conditions:
        if cond["type"] == "expires_at":
            if cond.get("expires_at") is None:
                cond["expires_at"] = base + ttl * 86400
            expires.append(float(cond["expires_at"]))
    if not expires:
        expires_at = base + ttl * 86400
        conditions.append({"type": "expires_at", "expires_at": expires_at})
    else:
        expires_at = min(expires)
    return {
        "types": [cond["type"] for cond in conditions],
        "conditions": conditions,
        "expires_at": expires_at,
        "ttl_days": ttl,
        "auto_filled": auto_filled,
    }


# ── 主张拆分：intent vs behavioral（§4.1）────────────────────────────────


@dataclass(frozen=True)
class Claim:
    """一条主张 · One claim (kind + text)."""

    claim_kind: str
    text: str
    origin: str = "explicit"


def classify_claim_kind(text: Any) -> str:
    """确定性兜底分类（保守：看不见意图标记就判 ``behavioral``）· Rule-based claim kind.

    LLM 结构化输出给的 ``claim_kind`` 优先；本函数只用于把一段文本拆成主张时的兜底。
    """
    low = " ".join(str(text or "").lower().split())
    if not low:
        return "behavioral"
    if any(marker in low for marker in _PREFERENCE_MARKERS):
        return "preference"
    if any(marker in low for marker in _INTENT_MARKERS):
        return "design_intent"
    return "behavioral"


def _split_text_claims(text: str) -> list[Claim]:
    claims: list[Claim] = []
    for sentence in _SENTENCE_SPLIT.split(str(text or "")):
        sentence = sentence.strip(" \t\r\n。；;!?！？,，")
        if not sentence:
            continue
        clauses = [part.strip(" ,，") for part in _CONTRAST_SPLIT.split(sentence)]
        clauses = [part for part in clauses if part]
        if len(clauses) <= 1:
            claims.append(Claim(classify_claim_kind(sentence), sentence, "sentence"))
            continue
        for clause in clauses:
            claims.append(Claim(classify_claim_kind(clause), clause, "split"))
    return claims


def _claim_entries(
    claims: Sequence[Any], *, default_claim_kind: str = ""
) -> list[tuple[Claim, Mapping[str, Any]]]:
    """展开主张（explicit 直接信任；文本走句 / 转折拆分）· Expand claims with their source map."""
    default_kind = ""
    if str(default_claim_kind or "").strip():
        default_kind = _choice("claim_kind", default_claim_kind, CLAIM_KINDS)
    entries: list[tuple[Claim, Mapping[str, Any]]] = []
    for item in claims or []:
        if isinstance(item, Claim):
            kind = _choice("claim_kind", item.claim_kind, CLAIM_KINDS)
            text = str(item.text or "").strip()
            if text:
                entries.append((Claim(kind, text, item.origin), {}))
            continue
        if isinstance(item, Mapping):
            text = str(
                item.get("text") if item.get("text") is not None else item.get("claim_text") or ""
            ).strip()
            if not text:
                continue
            explicit = str(item.get("claim_kind") or "").strip().lower() or default_kind
            if explicit:
                kind = _choice("claim_kind", explicit, CLAIM_KINDS)
                entries.append((Claim(kind, text, "explicit"), item))
                continue
            for claim in _split_text_claims(text):
                entries.append((claim, item))
            continue
        if isinstance(item, str):
            if default_kind:
                if item.strip():
                    entries.append((Claim(default_kind, item.strip(), "explicit"), {}))
                continue
            for claim in _split_text_claims(item):
                entries.append((claim, {}))
            continue
        raise ValueError(f"unsupported claim item: {item!r}")
    return entries


def split_claims(
    claims: Sequence[Any], *, default_claim_kind: str = ""
) -> list[Claim]:
    """把主张输入拆成 ``Claim`` 列表（一句话混着两类 ⇒ 拆两条）· Split claims.

    输入项可以是 ``Claim`` / 字符串 / 字典（``{"claim_kind": ..., "text": ...}``，
    或完整 claim 字典，额外字段留给 :func:`review` 使用）。字典带显式 ``claim_kind``
    ⇒ 直接信任（LLM 结构化输出路径）；否则按句 / 转折词拆分并走保守分类。
    """
    return [claim for claim, _ in _claim_entries(claims, default_claim_kind=default_claim_kind)]


# ── 主张验证 · Claim review（§4.4）──────────────────────────────────────


@dataclass(frozen=True)
class ClaimReview:
    """一条主张的验证结论 · Review verdict of one claim."""

    claim_kind: str
    claim_text: str
    verification: str
    evidence: tuple[dict[str, Any], ...]
    counterexamples: tuple[dict[str, Any], ...]
    versions: dict[str, str]
    recheck_condition: dict[str, Any]
    implementation_status: str
    difference: str
    reasons: tuple[str, ...]
    authoritative_supports: int
    authoritative_contradicts: int
    unresolved_counterexamples: int
    is_current_fact: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_kind": self.claim_kind,
            "claim_text": self.claim_text,
            "verification": self.verification,
            "evidence": [dict(item) for item in self.evidence],
            "counterexamples": [dict(item) for item in self.counterexamples],
            "versions": dict(self.versions),
            "recheck_condition": dict(self.recheck_condition),
            "implementation_status": self.implementation_status,
            "difference": self.difference,
            "reasons": list(self.reasons),
            "authoritative_supports": self.authoritative_supports,
            "authoritative_contradicts": self.authoritative_contradicts,
            "unresolved_counterexamples": self.unresolved_counterexamples,
            "is_current_fact": self.is_current_fact,
        }


def _assess_behavioral(
    evidence: Sequence[Mapping[str, Any]],
    counterexamples: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """行为断言的验证结论 · Verification verdict of a behavioral claim.

    规则（§4.4）：

    - 有任何权威 ``contradicts`` ⇒ ``contradicted``；
    - 否则有权威 ``supports``：有未解决反例 ⇒ ``provisional``；只有版本查询类支持
      （``kind='version'``）⇒ ``provisional``；否则 ``verified``；
    - 没有权威证据 ⇒ ``provisional``（重复摘要 / 转述不提升）。
    """
    auth_supports = [
        ref for ref in evidence if ref["authoritative"] and ref["result"] == "supports"
    ]
    auth_contradicts = [
        ref for ref in evidence if ref["authoritative"] and ref["result"] == "contradicts"
    ]
    unresolved = [item for item in counterexamples if not item.get("resolved")]
    reasons: list[str] = []
    if auth_contradicts:
        verification = "contradicted"
        reasons.append("authoritative_contradicts")
    elif auth_supports:
        non_version = [ref for ref in auth_supports if ref["kind"] != "version"]
        if unresolved:
            verification = "provisional"
            reasons.append("unresolved_counterexample")
        elif not non_version:
            verification = "provisional"
            reasons.append("version_query_only")
        else:
            verification = "verified"
            reasons.append("authoritative_supports")
    else:
        verification = "provisional"
        reasons.append("no_authoritative_evidence" if evidence else "no_evidence")
        if unresolved:
            reasons.append("unresolved_counterexample")
    return {
        "verification": verification,
        "reasons": reasons,
        "authoritative_supports": len(auth_supports),
        "authoritative_contradicts": len(auth_contradicts),
        "unresolved_counterexamples": len(unresolved),
    }


def derive_verification(
    claim_kind: Any,
    evidence: Any = (),
    counterexamples: Any = (),
) -> str:
    """推导 ``verification`` 四值（只看主张类别 + 证据 / 反例）· Derive the verdict.

    ``preference`` / ``design_intent`` ⇒ ``intent``；``behavioral`` ⇒ 见
    :func:`_assess_behavioral`（``verified`` / ``contradicted`` / ``provisional``）。
    """
    kind = _choice("claim_kind", claim_kind, CLAIM_KINDS)
    refs = normalize_evidence(evidence)
    cex = normalize_counterexamples(counterexamples)
    if kind in CLAIM_INTENT_KINDS:
        return "intent"
    return str(_assess_behavioral(refs, cex)["verification"])


def _coerce_claim(claim: Any) -> Claim:
    if isinstance(claim, Claim):
        return claim
    if isinstance(claim, Mapping):
        kind = str(claim.get("claim_kind") or "").strip().lower()
        if not kind:
            raise ValueError("claim_kind is required in a claim mapping")
        raw_text = claim.get("text") if claim.get("text") is not None else claim.get("claim_text")
        return Claim(kind, str(raw_text or "").strip(), str(claim.get("origin") or "explicit"))
    if isinstance(claim, str):
        return Claim(classify_claim_kind(claim), claim.strip(), "sentence")
    raise ValueError(f"unsupported claim: {claim!r}")


def _difference_text(evidence: Sequence[Mapping[str, Any]]) -> str:
    hints = [
        f"{ref['kind']}:{ref['ref']}"
        for ref in evidence
        if ref["authoritative"] and ref["result"] == "contradicts"
    ]
    body = "; ".join(hints[:3])
    return _clip(f"意图与当前实现证据存在差异（{body}）", LIMIT_CLAIM_TEXT)


def review_claim(
    claim: Claim | Mapping[str, Any] | str,
    *,
    evidence: Any = (),
    counterexamples: Any = (),
    versions: Any = None,
    recheck_condition: Any = None,
    now: float | None = None,
    ttl_days: Any = DEFAULT_TTL_DAYS,
) -> ClaimReview:
    """验证一条主张（intent 保留意图 + 标差异；behavioral 按权威证据核）· Review one claim.

    **intent 不得升为现状事实**：``verification='intent'`` + ``is_current_fact=False``；
    若实现证据权威地反驳了它，``implementation_status='contradicted'`` 且
    ``difference`` 写明差异（意图原样保留，不改写成现状）。

    Raises:
        ValueError: 主张 / 证据 / 反例 / 版本 / 复查条件形状非法，或 ``claim_text`` 为空。
    """
    coerced = _coerce_claim(claim)
    kind = _choice("claim_kind", coerced.claim_kind, CLAIM_KINDS)
    text = _clip(" ".join(str(coerced.text or "").split()), LIMIT_CLAIM_TEXT)
    if not text:
        raise ValueError("claim text is required")
    refs = normalize_evidence(evidence)
    cex = normalize_counterexamples(counterexamples)
    ver_map = normalize_versions(versions)
    is_intent = kind in CLAIM_INTENT_KINDS
    recheck = normalize_recheck_condition(
        recheck_condition, now=now, ttl_days=ttl_days, required=not is_intent
    )
    assessment = _assess_behavioral(refs, cex)
    if is_intent:
        verification = "intent"
        if assessment["verification"] == "contradicted":
            implementation_status = "contradicted"
            difference = _difference_text(refs)
            reasons = ("intent_marked_difference", *assessment["reasons"])
        elif assessment["verification"] == "verified":
            implementation_status = "consistent"
            difference = ""
            reasons = ("intent", *assessment["reasons"])
        else:
            implementation_status = "unverified" if not refs else "provisional"
            difference = ""
            reasons = ("intent", *assessment["reasons"])
        is_fact = False
    else:
        verification = str(assessment["verification"])
        implementation_status = verification
        difference = ""
        reasons = tuple(assessment["reasons"])
        is_fact = verification == "verified"
    return ClaimReview(
        claim_kind=kind,
        claim_text=text,
        verification=verification,
        evidence=tuple(dict(ref) for ref in refs),
        counterexamples=tuple(dict(item) for item in cex),
        versions=ver_map,
        recheck_condition=recheck,
        implementation_status=implementation_status,
        difference=difference,
        reasons=tuple(reasons),
        authoritative_supports=int(assessment["authoritative_supports"]),
        authoritative_contradicts=int(assessment["authoritative_contradicts"]),
        unresolved_counterexamples=int(assessment["unresolved_counterexamples"]),
        is_current_fact=is_fact,
    )


# ── 价值评估：只排序、不越权（§5）────────────────────────────────────────


@dataclass(frozen=True)
class ValueScore:
    """五维价值评分结果 · Five-dimension value score (ranking heuristic only)."""

    score: float
    dims: dict[str, float]
    weights: dict[str, float]

    def to_dict(self) -> dict[str, Any]:
        return {"score": self.score, "dims": dict(self.dims), "weights": dict(self.weights)}


def evidence_quality_score(verification: Any, *, authoritative_evidence: int = 0) -> float:
    """按 verification 给证据质量维度（缺证据不提升）· Evidence-quality dimension."""
    ver = _choice("verification", verification, VERIFICATION_VALUES)
    if ver in ("verified", "contradicted"):
        return 0.9 if int(authoritative_evidence or 0) > 0 else 0.25
    if ver == "intent":
        return 0.6
    return 0.3


def default_value_dims(
    *,
    signal_kind: Any,
    verification: Any,
    destination: str = "",
    authoritative_evidence: int = 0,
    version_limited: bool = False,
) -> dict[str, float]:
    """按信号 / 结论 / 落点给出默认五维打分（调用方可用显式 ``value`` 覆盖）."""
    kind = _choice("signal_kind", signal_kind, SIGNAL_KINDS)
    ver = _choice("verification", verification, VERIFICATION_VALUES)
    reuse = {
        "repeated_failure": 0.70,
        "successful_method": 0.70,
        "correction": 0.55,
        "contradictory_guidance": 0.50,
        "obsolete_assumption": 0.45,
        "high_impact_incident": 0.50,
    }.get(kind, 0.50)
    cost = {
        "high_impact_incident": 0.90,
        "repeated_failure": 0.65,
        "correction": 0.60,
        "contradictory_guidance": 0.55,
        "obsolete_assumption": 0.40,
        "successful_method": 0.35,
    }.get(kind, 0.50)
    if destination == "check":
        gain = 0.60
    elif ver in ("verified", "contradicted"):
        gain = 0.55
    else:
        gain = 0.40
    return {
        "reuse": reuse,
        "cost_of_error": cost,
        "judgment_gain": gain,
        "evidence_quality": evidence_quality_score(
            ver, authoritative_evidence=authoritative_evidence
        ),
        "stability": 0.35 if version_limited else 0.55,
    }


def score_value(dims: Mapping[str, Any], *, verification: Any = "provisional") -> ValueScore:
    """五维加权求和（固定权重）· Weighted sum of the five dimensions.

    ``provisional`` 的证据质量维度封顶 ``PROVISIONAL_EVIDENCE_QUALITY_CAP`` —— 重复摘要
    不能靠「次数多」把分数抬上去。
    """
    ver = _choice("verification", verification, VERIFICATION_VALUES)
    resolved: dict[str, float] = {}
    for dim in VALUE_DIMENSIONS:
        raw = dims.get(dim)
        if raw is None and dim == "evidence_quality":
            raw = evidence_quality_score(ver)
        resolved[dim] = _clamp01(raw)
    if ver == "provisional":
        resolved["evidence_quality"] = min(
            resolved["evidence_quality"], PROVISIONAL_EVIDENCE_QUALITY_CAP
        )
    total = round(
        sum(VALUE_WEIGHTS[dim] * resolved[dim] for dim in VALUE_DIMENSIONS), 4
    )
    return ValueScore(score=total, dims=resolved, weights=dict(VALUE_WEIGHTS))


# ── 确定性检查优先 + 落点 / 动作（§5.1 / §6 ①）──────────────────────────


def prefers_deterministic_check(
    *,
    signal_kind: Any,
    verification: Any,
    checkable: Any = None,
    check_ref: str = "",
) -> bool:
    """这条失败能被确定性检查（preflight / 回归测试）可靠防住吗？· Check-first rule.

    - 已经指定了 ``check_ref``（``check:<path>::<name>``）⇒ 是；
    - 调用方显式 ``checkable=False`` ⇒ 否，``True`` ⇒ 是；
    - 否则：``high_impact_incident`` / ``repeated_failure`` 这类「会复现的失败」默认
      优先 ``check``（「可自动防错」优先于记忆提醒）。
    """
    kind = _choice("signal_kind", signal_kind, SIGNAL_KINDS)
    _choice("verification", verification, VERIFICATION_VALUES)
    if str(check_ref or "").strip():
        return True
    if checkable is False:
        return False
    if checkable is True:
        return True
    return kind in ("high_impact_incident", "repeated_failure")


def resolve_destination(
    *,
    claim_kind: Any,
    signal_kind: Any,
    verification: Any,
    checkable: Any = None,
    check_ref: str = "",
    override: str = "",
) -> tuple[str, str]:
    """初步落点 + 动作（M2 只做确定性检查优先；M3 的归属判定 / 六动作会覆盖）.

    返回 ``(destination, action)``：

    - 显式 ``override``（:mod:`proposal_store` 闭集）⇒ 直接用；``none`` ⇒ ``decline``；
    - 行为断言 + 确定性检查优先 ⇒ ``("check", "create")``；
    - intent / 偏好 ⇒ ``("memory", "create")``（意图作为稳定决策前提，不是现状事实）；
    - 其余 ⇒ ``("kb", "create")``（案例 / 理由 / 证据的缺省落点）。

    Raises:
        ValueError: 闭集字段非法。
    """
    kind = _choice("claim_kind", claim_kind, CLAIM_KINDS)
    if str(override or "").strip():
        dest = _choice("destination", override, DESTINATIONS)
        return dest, ("decline" if dest == "none" else "create")
    if kind == "behavioral" and prefers_deterministic_check(
        signal_kind=signal_kind,
        verification=verification,
        checkable=checkable,
        check_ref=check_ref,
    ):
        return "check", "create"
    if kind in CLAIM_INTENT_KINDS:
        return "memory", "create"
    return "kb", "create"


# ── 提案候选 · Proposal candidates ──────────────────────────────────────


def build_candidate(
    profile_id: Any,
    *,
    signal_kind: Any,
    review: ClaimReview,
    destination: str,
    action: str,
    source: str = "learning_review",
    project_id: str = "",
    source_ref: str = "",
    target_ref: str = "",
    target_refs: Sequence[str] | None = None,
    rationale: str = "",
    expected_change: str = "",
    proposed_change: str = "",
    value: ValueScore | Mapping[str, Any] | None = None,
    value_score: float | None = None,
    risk: str = "low",
    requires_approval: bool = False,
    requested_scope: str = "private",
) -> dict[str, Any]:
    """组装一条提案候选（字段形状与 ``proposal_store.create_proposal`` 对齐）.

    有界截断沿用 :mod:`proposal_store` 的上限；证据只带引用 + 摘要。本函数**不写库**。

    Raises:
        ProfileScopeError: ``profile_id`` 为空。
        ValueError: 闭集字段非法。
    """
    pid = clean_profile_id(profile_id)
    if not pid:
        raise ProfileScopeError("profile_id is required to build a learning proposal")
    src = _choice("source", source, PROPOSAL_SOURCES)
    sig = _choice("signal_kind", signal_kind, SIGNAL_KINDS)
    dest = _choice("destination", destination, DESTINATIONS)
    act = _choice("action", action, ACTIONS)
    scope = _choice("requested_scope", requested_scope, SCOPES)
    if isinstance(value, ValueScore):
        scoring = value
    else:
        scoring = score_value(dict(value or {}), verification=review.verification)
    score = scoring.score if value_score is None else _clamp01(value_score)
    return {
        "profile_id": pid,
        "project_id": _clip(project_id, LIMIT_REF),
        "source": src,
        "source_ref": _clip(source_ref, LIMIT_REF),
        "signal_kind": sig,
        "claim_kind": review.claim_kind,
        "claim_text": review.claim_text,
        "expected_change": _clip(expected_change, LIMIT_EXPECTED_CHANGE),
        "verification": review.verification,
        "destination": dest,
        "action": act,
        "target_ref": _clip(target_ref, LIMIT_REF),
        "target_refs": [str(ref) for ref in (target_refs or ())],
        "evidence": [dict(item) for item in review.evidence],
        "counterexamples": [dict(item) for item in review.counterexamples],
        "versions": dict(review.versions),
        "recheck_condition": dict(review.recheck_condition),
        "rationale": _clip(rationale, LIMIT_RATIONALE),
        "proposed_change": _clip(proposed_change, LIMIT_PROPOSED_CHANGE),
        "value_score": round(float(score), 4),
        "value": scoring.to_dict(),
        "risk": _clip(risk or "low", 32),
        "requires_approval": bool(requires_approval),
        "requested_scope": scope,
        "claim_fingerprint": claim_fingerprint_of(review.claim_kind, review.claim_text),
        "evidence_digest": evidence_digest_of(list(review.evidence)),
        "difference": review.difference,
        "implementation_status": review.implementation_status,
        "is_current_fact": review.is_current_fact,
        "reasons": list(review.reasons),
    }


# ── 排序与 Top N（只排序、不越权）· Ranking and top-N ───────────────────


def rank_proposals(
    candidates: Sequence[Mapping[str, Any]], *, max_suggestions: Any = 3
) -> list[dict[str, Any]]:
    """按 (验证分层, 价值分, 原顺序) 排序并取 Top N · Rank and cap proposals.

    ``provisional`` 不得排在 ``verified`` / ``contradicted`` 之前 —— 分数只在同一层内
    起作用，不能补偿证据不足。``max_suggestions`` = 本轮最多进收件箱的条数。
    """
    items = [dict(item) for item in (candidates or [])]
    ordered = sorted(
        enumerate(items),
        key=lambda pair: (
            VERIFICATION_RANK.get(str(pair[1].get("verification") or "provisional"), 2),
            -_clamp01(pair[1].get("value_score")),
            pair[0],
        ),
    )
    limit = max(0, _as_int(max_suggestions, 3))
    return [item for _, item in ordered[:limit]]


# ── 一轮复盘（纯函数：信号 → 提案候选）· One review pass ─────────────────


@dataclass(frozen=True)
class ReviewResult:
    """一轮证据化复盘的结果 · Outcome of one evidence review pass (no I/O)."""

    proposals: tuple[dict[str, Any], ...]
    declined: tuple[dict[str, Any], ...]
    gated: tuple[dict[str, Any], ...]
    suppressed_by_cap: int = 0
    quiet: bool = True
    counts: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposals": [dict(item) for item in self.proposals],
            "declined": [dict(item) for item in self.declined],
            "gated": [dict(item) for item in self.gated],
            "suppressed_by_cap": self.suppressed_by_cap,
            "quiet": self.quiet,
            "counts": dict(self.counts),
        }


def review(
    *,
    profile_id: Any,
    signals: Sequence[Mapping[str, Any]],
    source: str = "learning_review",
    project_id: str = "",
    min_observations: Any = DEFAULT_MIN_OBSERVATIONS,
    min_sessions: Any = DEFAULT_MIN_SESSIONS,
    ttl_days: Any = DEFAULT_TTL_DAYS,
    max_suggestions: Any = 3,
    now: float | None = None,
) -> ReviewResult:
    """一轮证据化复盘：门槛 → 拆主张 → 验证据 → 评分 → 落点 → 排序（纯函数，不写库）.

    输入 ``signals`` 逐项：

    ``{"signal_kind", "observations" (int | 摘要列表), "subject_kind"?, "subject_key"?,
    "claims": [str | {"claim_kind"?, "text", "evidence"?, "counterexamples"?,
    "versions"?, "recheck_condition"?, "rationale"?, "proposed_change"?,
    "destination"?, "action"?, "value"?, "checkable"?, "check_ref"?, ...}],
    "evidence"?, "counterexamples"?, "versions"?, "recheck_condition"?, ...}``

    - 信号不在闭集 / 未达门槛 / 无主张 ⇒ **安静**（进 ``gated``，不出提案）；
    - 行为断言**没有任何证据引用** ⇒ 门在前（进 ``gated``，分数不能补偿）；
    - 其余逐条 :func:`review_claim` → 评分 → :func:`resolve_destination` →
      :func:`build_candidate`；``action='decline'`` 进 ``declined``（拒绝也是结果），
      其余按 :func:`rank_proposals` 取 Top N 进 ``proposals``；超出上限的只记计数。
    - ``quiet=True`` ⇔ 本轮没有任何提案（``proposals`` / ``declined`` 都空）。

    Raises:
        ProfileScopeError: ``profile_id`` 为空（fail closed）。
        ValueError: ``source`` / 信号项形状非法。
    """
    pid = clean_profile_id(profile_id)
    if not pid:
        raise ProfileScopeError("profile_id is required for an evidence review")
    _choice("source", source, PROPOSAL_SOURCES)
    base_now = time.time() if now is None else float(now)
    candidates: list[dict[str, Any]] = []
    declined: list[dict[str, Any]] = []
    gated: list[dict[str, Any]] = []
    eligible_signals = 0
    for signal in signals or []:
        if not isinstance(signal, Mapping):
            raise ValueError("each signal must be a mapping")  # noqa: TRY004
        raw_kind = str(signal.get("signal_kind") or "").strip().lower()
        verdict = assess_signal(
            raw_kind,
            signal.get("observations", 0),
            min_observations=min_observations,
            min_sessions=min_sessions,
        )
        if verdict.reason == "unrecognized":
            gated.append({"signal_kind": raw_kind, "reason": "unrecognized_signal"})
            continue
        if not verdict.eligible:
            gated.append(
                {
                    "signal_kind": verdict.signal_kind,
                    "reason": "below_threshold",
                    "count": verdict.count,
                    "threshold": verdict.threshold,
                }
            )
            continue
        eligible_signals += 1
        entries = _claim_entries(
            signal.get("claims") or (),
            default_claim_kind=str(signal.get("claim_kind") or ""),
        )
        if not entries:
            gated.append({"signal_kind": verdict.signal_kind, "reason": "no_claims"})
            continue
        for claim, claim_map in entries:
            try:
                reviewed = review_claim(
                    claim,
                    evidence=claim_map.get("evidence", signal.get("evidence", ())),
                    counterexamples=claim_map.get(
                        "counterexamples", signal.get("counterexamples", ())
                    ),
                    versions=claim_map.get("versions", signal.get("versions", {})),
                    recheck_condition=claim_map.get(
                        "recheck_condition", signal.get("recheck_condition")
                    ),
                    now=base_now,
                    ttl_days=ttl_days,
                )
            except ValueError as exc:
                gated.append(
                    {
                        "signal_kind": verdict.signal_kind,
                        "reason": "invalid_claim",
                        "detail": _clip(str(exc), 160),
                    }
                )
                continue
            if reviewed.claim_kind == "behavioral" and not reviewed.evidence:
                gated.append(
                    {
                        "signal_kind": verdict.signal_kind,
                        "reason": "no_evidence",
                        "claim_kind": reviewed.claim_kind,
                    }
                )
                continue
            check_ref = str(
                claim_map.get("check_ref") or signal.get("check_ref") or ""
            ).strip()
            dest, act = resolve_destination(
                claim_kind=reviewed.claim_kind,
                signal_kind=verdict.signal_kind,
                verification=reviewed.verification,
                checkable=claim_map.get("checkable", signal.get("checkable")),
                check_ref=check_ref,
                override=str(
                    claim_map.get("destination") or signal.get("destination") or ""
                ),
            )
            action_override = str(
                claim_map.get("action") or signal.get("action") or ""
            ).strip()
            if action_override:
                act = _choice("action", action_override, ACTIONS)
            dims: dict[str, Any] = {}
            for layer in (signal.get("value"), claim_map.get("value")):
                if isinstance(layer, Mapping):
                    dims.update(layer)
            dims = {
                **default_value_dims(
                    signal_kind=verdict.signal_kind,
                    verification=reviewed.verification,
                    destination=dest,
                    authoritative_evidence=(
                        reviewed.authoritative_supports + reviewed.authoritative_contradicts
                    ),
                    version_limited=bool(reviewed.versions),
                ),
                **dims,
            }
            scoring = score_value(dims, verification=reviewed.verification)
            rationale = str(claim_map.get("rationale") or signal.get("rationale") or "")
            if not rationale:
                rationale = f"{verdict.signal_kind} · {reviewed.verification} · {dest}"
            proposed_change = str(
                claim_map.get("proposed_change") or signal.get("proposed_change") or ""
            )
            if not proposed_change:
                if dest == "check":
                    proposed_change = f"add a deterministic check to cover: {reviewed.claim_text}"
                elif dest == "memory":
                    proposed_change = reviewed.claim_text
            candidate = build_candidate(
                pid,
                source=source,
                signal_kind=verdict.signal_kind,
                review=reviewed,
                destination=dest,
                action=act,
                project_id=project_id,
                source_ref=str(claim_map.get("source_ref") or signal.get("source_ref") or ""),
                target_ref=str(claim_map.get("target_ref") or signal.get("target_ref") or ""),
                target_refs=claim_map.get("target_refs") or signal.get("target_refs") or (),
                rationale=rationale,
                expected_change=str(
                    claim_map.get("expected_change") or signal.get("expected_change") or ""
                ),
                proposed_change=proposed_change,
                value=scoring,
                risk=str(claim_map.get("risk") or signal.get("risk") or "low"),
                requires_approval=bool(
                    claim_map.get(
                        "requires_approval", signal.get("requires_approval", False)
                    )
                ),
                requested_scope=str(
                    claim_map.get("requested_scope")
                    or signal.get("requested_scope")
                    or "private"
                ),
            )
            candidate["check_ref"] = check_ref
            if act == "decline":
                declined.append(candidate)
            else:
                candidates.append(candidate)
    top = rank_proposals(candidates, max_suggestions=max_suggestions)
    counts = {
        "signals": len(signals or []),
        "eligible_signals": eligible_signals,
        "proposals": len(top),
        "declined": len(declined),
        "gated": len(gated),
        "suppressed_by_cap": max(0, len(candidates) - len(top)),
    }
    return ReviewResult(
        proposals=tuple(top),
        declined=tuple(declined),
        gated=tuple(gated),
        suppressed_by_cap=counts["suppressed_by_cap"],
        quiet=not top and not declined,
        counts=counts,
    )
