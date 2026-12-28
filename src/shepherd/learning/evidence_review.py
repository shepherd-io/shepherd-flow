"""主张验证、价值评分、归属判定与「比较后再写」 · Evidence review (#134 · M2 + M3 + M4).

``docs/design/learning-review-evidence.md`` §4 / §5 / §6 / §7 / §8.3 / §十一 M2–M4。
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
6. 🔴 **归属判定**（§6，M3）：稳定引用 ``ref`` 六种形态解析 / 校验（``memory:`` / ``skill:`` /
   ``kb:`` / ``task:`` / ``check:`` / ``proposal:``）；``destination`` 判定顺序
   （check → task_record → skill → memory → kb → none）——**瞬时进度永不进记忆 / 技能**。
7. 🔴 **比较后再写**（§7，M3）：只搜**调用者可见**材料（本 profile 记忆 / 技能 L3+L2+L1 /
   已绑定项目 KB / task record / 已存在检查）；空 profile 或无项目绑定 ⇒ 不搜不写（fail closed），
   跨 profile / 跨项目材料过滤掉，``scope_limited`` 时**不出 create**；六动作闭集
   （``create`` / ``update`` / ``merge`` / ``reference`` / ``supersede`` / ``decline``）+
   有界 ``proposed_change`` + ``requires_approval``（L3→L2 / 私有→项目 KB）；
   共享目的地只带脱敏摘要 + 稳定引用。
8. 🔴 **结果追踪、复查与抑制**（§4.3 / §11 M4）：``recheck_due`` 判定四条复查触发
   （``version_changed`` / ``content_changed`` / ``expires_at`` / ``before_apply``）；
   ``recheck`` 结果闭集 ``still_valid`` | ``stale`` | ``superseded``（provisional 只到期
   ⇒ 落 ``expired``；有新提案 ``supersedes_id`` 指向它 ⇒ ``superseded``）；
   ``retrieved`` / ``applied`` / ``outcome_recorded`` 三态分开记账（在 :mod:`proposal_store`）。

边界：本模块只产提案候选与复查结论，落库 / 事件在 M1 的 :mod:`proposal_store`，
接线与收件箱在 M5。

Design: docs/design/learning-review-evidence.md
"""

from __future__ import annotations

import datetime as _dt
import math
import re
import time
from collections.abc import Callable, Mapping, Sequence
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
    append_event,
    claim_fingerprint_of,
    evidence_digest_of,
    expire_proposal,
    get_proposal,
    list_proposals,
    mark_superseded,
)

__all__ = [
    "CLAIM_INTENT_KINDS",
    "DECLINE_REASONS",
    "DESTINATION_ORDER",
    "EQUIVALENT_THRESHOLD",
    "EVIDENCE_KINDS",
    "EVIDENCE_RESULTS",
    "PRIVATE_EVIDENCE_KINDS",
    "PROJECT_SCOPED_DESTINATIONS",
    "RECHECK_REASON_ORDER",
    "RECHECK_RESULTS",
    "RECHECK_TYPES",
    "REF_KINDS",
    "SIMILARITY_THRESHOLD",
    "SKILL_LAYERS",
    "VALUE_DIMENSIONS",
    "VALUE_WEIGHTS",
    "VERIFICATION_RANK",
    "Claim",
    "ClaimReview",
    "Comparison",
    "Match",
    "RecheckDue",
    "RecheckOutcome",
    "Ref",
    "ReviewResult",
    "ValueScore",
    "VisibleIndex",
    "build_candidate",
    "check_ref_for",
    "choose_canonical",
    "classify_claim_kind",
    "collect_visible",
    "compare",
    "default_value_dims",
    "derive_verification",
    "evaluate_recheck",
    "evidence_quality_score",
    "find_matches",
    "infer_destination",
    "kb_ref",
    "lexical_similarity",
    "lexical_tokens",
    "make_visible_index",
    "memory_ref",
    "normalize_counterexamples",
    "normalize_evidence",
    "normalize_recheck_condition",
    "normalize_versions",
    "parse_ref",
    "prefers_deterministic_check",
    "proposal_ref",
    "public_evidence_item",
    "rank_proposals",
    "recheck",
    "recheck_due",
    "redact_for_shared",
    "resolve_destination",
    "review",
    "review_claim",
    "score_value",
    "skill_ref",
    "split_claims",
    "task_ref",
    "validate_counterexample",
    "validate_evidence_ref",
    "validate_ref",
    "version_satisfies",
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

#: 复查触发原因的固定顺序（``manual`` 不会自动触发）· Canonical order of trigger reasons.
RECHECK_REASON_ORDER: tuple[str, ...] = (
    "version_changed",
    "content_changed",
    "expires_at",
    "before_apply",
)

#: 复查结论（闭集，§11 M4）· The only recheck outcomes.
RECHECK_RESULTS: tuple[str, ...] = ("still_valid", "stale", "superseded")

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
    index: VisibleIndex | None = None,
) -> ReviewResult:
    """一轮证据化复盘：门槛 → 拆主张 → 验证据 → 评分 → 落点 → 排序（纯函数，不写库）.

    输入 ``signals`` 逐项：

    ``{"signal_kind", "observations" (int | 摘要列表), "subject_kind"?, "subject_key"?,
    "claims": [str | {"claim_kind"?, "text", "evidence"?, "counterexamples"?,
    "versions"?, "recheck_condition"?, "rationale"?, "proposed_change"?,
    "destination"?, "action"?, "value"?, "checkable"?, "check_ref"?, ...}],
    "evidence"?, "counterexamples"?, "versions"?, "recheck_condition"?, ...}``

    ``index``（M3）：调用者可见材料快照（:func:`collect_visible` / :func:`make_visible_index`）。
    给了 ⇒ 逐条走 :func:`compare`（归属判定 + 六动作 + 审批标记 + 共享目的地脱敏）；
    不给 ⇒ 行为与 M2 逐字一致（只做确定性检查优先 + 显式 override）。

    - 信号不在闭集 / 未达门槛 / 无主张 ⇒ **安静**（进 ``gated``，不出提案）；
    - 行为断言**没有任何证据引用** ⇒ 门在前（进 ``gated``，分数不能补偿）；
    - 其余逐条 :func:`review_claim` → 评分 → :func:`resolve_destination` /
      :func:`compare` → :func:`build_candidate`；``action='decline'`` 进 ``declined``
      （拒绝也是结果），其余按 :func:`rank_proposals` 取 Top N 进 ``proposals``；
      超出上限的只记计数。
    - ``quiet=True`` ⇔ 本轮没有任何提案（``proposals`` / ``declined`` 都空）。

    Raises:
        ProfileScopeError: ``profile_id`` 为空（fail closed）或索引属于别的 profile。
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
            action_override = str(
                claim_map.get("action") or signal.get("action") or ""
            ).strip()
            destination_override = str(
                claim_map.get("destination") or signal.get("destination") or ""
            )
            requested_scope = str(
                claim_map.get("requested_scope") or signal.get("requested_scope") or ""
            )
            proposed_change = str(
                claim_map.get("proposed_change") or signal.get("proposed_change") or ""
            )
            comparison: Comparison | None = None
            if index is not None:
                try:
                    comparison = compare(
                        profile_id=pid,
                        review=reviewed,
                        signal_kind=verdict.signal_kind,
                        index=index,
                        destination=destination_override,
                        action=action_override,
                        checkable=claim_map.get("checkable", signal.get("checkable")),
                        check_ref=check_ref,
                        procedure=claim_map.get("procedure", signal.get("procedure")),
                        decision_premise=claim_map.get(
                            "decision_premise", signal.get("decision_premise")
                        ),
                        case_based=claim_map.get("case_based", signal.get("case_based")),
                        transient=claim_map.get("transient", signal.get("transient")),
                        explicit_remember=bool(
                            claim_map.get(
                                "explicit_remember", signal.get("explicit_remember", False)
                            )
                        ),
                        requested_scope=requested_scope,
                        proposed_change=proposed_change,
                        summary=str(claim_map.get("summary") or signal.get("summary") or ""),
                        rationale=str(claim_map.get("rationale") or signal.get("rationale") or ""),
                        target_ref=str(
                            claim_map.get("target_ref") or signal.get("target_ref") or ""
                        ),
                    )
                except ProfileScopeError:
                    raise
                except ValueError as exc:
                    gated.append(
                        {
                            "signal_kind": verdict.signal_kind,
                            "reason": "invalid_comparison",
                            "detail": _clip(str(exc), 160),
                        }
                    )
                    continue
                dest, act = comparison.destination, comparison.action
            else:
                dest, act = resolve_destination(
                    claim_kind=reviewed.claim_kind,
                    signal_kind=verdict.signal_kind,
                    verification=reviewed.verification,
                    checkable=claim_map.get("checkable", signal.get("checkable")),
                    check_ref=check_ref,
                    override=destination_override,
                )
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
                    version_limited=bool(comparison.versions if comparison else reviewed.versions),
                ),
                **dims,
            }
            scoring = score_value(dims, verification=reviewed.verification)
            rationale = str(claim_map.get("rationale") or signal.get("rationale") or "")
            if comparison is not None:
                rationale = comparison.rationale or rationale
            if not rationale:
                rationale = f"{verdict.signal_kind} · {reviewed.verification} · {dest}"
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
                target_ref=str(
                    (comparison.target_ref if comparison else "")
                    or claim_map.get("target_ref")
                    or signal.get("target_ref")
                    or ""
                ),
                target_refs=(comparison.target_refs if comparison else ())
                or claim_map.get("target_refs")
                or signal.get("target_refs")
                or (),
                rationale=rationale,
                expected_change=str(
                    claim_map.get("expected_change") or signal.get("expected_change") or ""
                ),
                proposed_change=(
                    comparison.proposed_change if comparison is not None else ""
                )
                or proposed_change,
                value=scoring,
                risk=str(claim_map.get("risk") or signal.get("risk") or "low"),
                requires_approval=bool(
                    comparison.requires_approval
                    if comparison is not None
                    else claim_map.get(
                        "requires_approval", signal.get("requires_approval", False)
                    )
                ),
                requested_scope=(
                    comparison.requested_scope
                    if comparison is not None
                    else str(
                        claim_map.get("requested_scope")
                        or signal.get("requested_scope")
                        or "private"
                    )
                ),
            )
            candidate["check_ref"] = check_ref
            if comparison is not None:
                if comparison.versions:
                    candidate["versions"] = dict(comparison.versions)
                candidate["references"] = list(comparison.references)
                candidate["scope_limited"] = comparison.scope_limited
                candidate["approval_kind"] = comparison.approval_kind
                candidate["sanitized"] = comparison.sanitized
                candidate["comparison"] = comparison.to_dict()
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


# ═══════════════════════════════════════════════════════════════════════
# M3 · 归属判定与「比较后再写」（§6 / §7 / §十一 M3）
# ═══════════════════════════════════════════════════════════════════════
#
# 三段式：① 稳定引用 ``ref`` 解析 / 校验（§6 表下六行）；② 四类长期资产 + 一个优先项的
# ``destination`` 判定（§6 的判定顺序）；③ 只搜**调用者可见**材料的「比较后再写」——
# 六动作闭集 + ``proposed_change``（有界）+ ``requires_approval``（L3→L2 / 私有→项目 KB）。
#
# 硬边界（§7.1 / §8.2）：
#   - 空 ``profile_id`` ⇒ fail closed（不搜、不写，``scope_limited=True``）；
#   - 无项目绑定 ⇒ KB 不搜（``decline`` + ``no_project_binding``）；
#   - 跨 profile / 跨项目材料一律过滤掉（读不到），过滤到过就记 ``scope_limited``；
#   - ``scope_limited`` 且搜不到等价物 ⇒ **不出 create**（``decline`` + 原因）；
#   - 共享目的地（``kb`` / ``skill`` 非私有）只带**脱敏摘要 + 稳定引用**，私有证据降级成
#     ``private:<digest8>`` 引用，不带原文。

#: 稳定引用的种类（闭集）· The only stable ref kinds (§6).
REF_KINDS: tuple[str, ...] = ("memory", "skill", "kb", "task", "check", "proposal")

#: 技能分层（高优先级在前）· Skill layers, positionally paired with ``resolve_skill_dirs``.
SKILL_LAYERS: tuple[str, ...] = ("L3-profile", "L2-shared", "L1-builtin", "L1-engine")

#: 只有归属 profile 自己看得见的证据类型 · Evidence kinds that are private to the profile.
PRIVATE_EVIDENCE_KINDS: tuple[str, ...] = ("memory", "conversation")

#: 私有目的地（不进共享层）· Destinations that stay profile-private by default.
PROJECT_SCOPED_DESTINATIONS: tuple[str, ...] = ("kb", "task_record")

#: ``decline`` 的原因（闭集）· The only decline reasons (§7.2).
DECLINE_REASONS: tuple[str, ...] = (
    "no_evidence",
    "equivalent_exists",
    "duplicate",
    "scope_limited",
    "no_project_binding",
    "no_value",
    "unclear_destination",
    "not_actionable",
)

#: 词面匹配门槛（重叠系数，不引向量）· Lexical match thresholds (overlap coefficient).
SIMILARITY_THRESHOLD = 0.5
EQUIVALENT_THRESHOLD = 0.75

#: 技能分层排序：canonical 首选共享层（可编辑、受众广），L1 只读排最后。
_LAYER_RANK: dict[str, int] = {
    "L2-shared": 0,
    "L3-profile": 1,
    "L1-builtin": 2,
    "L1-engine": 2,
}

_REF_ID_RE = re.compile(r"^[0-9]{1,20}$")
_REF_TASK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")
_REF_PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")
_REF_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9\-]{0,62}[a-z0-9]$")
_REF_DIGEST_RE = re.compile(r"^[0-9a-f]{6,64}$")
_REF_PATH_RE = re.compile(r"^[A-Za-z0-9._/+\-@$]{1,300}$")
_REF_CHECK_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,120}$")


@dataclass(frozen=True)
class Ref:
    """解析后的稳定引用 · A parsed stable ref (§6)."""

    kind: str
    raw: str
    id: str = ""
    name: str = ""
    revision: str = ""
    project_id: str = ""
    path: str = ""
    line: int | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"kind": self.kind, "raw": self.raw}
        for key in ("id", "name", "revision", "project_id", "path"):
            value = getattr(self, key)
            if value:
                out[key] = value
        if self.line is not None:
            out["line"] = self.line
        return out


def _ref_text(value: Any) -> str:
    return " ".join(str(value or "").split())


def _check_ref_path(path: Any) -> str:
    text = _ref_text(path)
    if not text or not _REF_PATH_RE.match(text):
        raise ValueError(f"invalid ref path: {path!r}")
    return text


def memory_ref(memory_id: Any) -> str:
    """``memory:<id>``（同一 profile 内）· Build a memory ref."""
    text = str(memory_id if memory_id is not None else "").strip()
    if not _REF_ID_RE.match(text):
        raise ValueError(f"invalid memory id: {memory_id!r}")
    return f"memory:{text}"


def skill_ref(name: Any, revision_digest: Any) -> str:
    """``skill:<name>@<revision_digest>`` · Build a skill ref."""
    skill_name = str(name or "").strip()
    digest = str(revision_digest or "").strip().lower()
    if not _REF_SKILL_NAME_RE.match(skill_name):
        raise ValueError(f"invalid skill name: {name!r}")
    if not _REF_DIGEST_RE.match(digest):
        raise ValueError(f"invalid skill revision digest: {revision_digest!r}")
    return f"skill:{skill_name}@{digest}"


def kb_ref(project_id: Any, path: Any, line: Any = None) -> str:
    """``kb:<project_id>:<path>[:line]`` · Build a KB ref."""
    project = str(project_id or "").strip()
    rel_path = str(path or "").strip()
    if not _REF_PROJECT_RE.match(project):
        raise ValueError(f"invalid project id: {project_id!r}")
    if not rel_path or not _REF_PATH_RE.match(rel_path):
        raise ValueError(f"invalid kb path: {path!r}")
    if line in (None, ""):
        return f"kb:{project}:{rel_path}"
    line_no = _as_int(line, -1)
    if line_no <= 0:
        raise ValueError(f"invalid kb line: {line!r}")
    return f"kb:{project}:{rel_path}:{line_no}"


def task_ref(task_id: Any) -> str:
    """``task:<issue_id>`` / ``task:<task_id>`` · Build a task ref."""
    text = str(task_id or "").strip()
    if not _REF_TASK_RE.match(text):
        raise ValueError(f"invalid task id: {task_id!r}")
    return f"task:{text}"


def check_ref_for(path: Any, name: Any) -> str:
    """``check:<path>::<test_or_check_name>`` · Build a check ref."""
    rel_path = _check_ref_path(path)
    check_name = str(name or "").strip()
    if not _REF_CHECK_NAME_RE.match(check_name):
        raise ValueError(f"invalid check name: {name!r}")
    return f"check:{rel_path}::{check_name}"


def proposal_ref(proposal_id: Any) -> str:
    """``proposal:<id>`` · Build a proposal ref."""
    text = str(proposal_id if proposal_id is not None else "").strip()
    if not _REF_ID_RE.match(text):
        raise ValueError(f"invalid proposal id: {proposal_id!r}")
    return f"proposal:{text}"


def parse_ref(ref: Any) -> Ref:
    """解析稳定引用（六种闭集形态）· Parse one stable ref.

    Raises:
        ValueError: 形态非法 / 种类不在闭集 / 缺字段 / 超长。
    """
    text = _ref_text(ref)
    if not text:
        raise ValueError("ref is required")
    if len(text) > LIMIT_REF:
        raise ValueError(f"ref too long: {len(text)} > {LIMIT_REF}")
    kind, sep, rest = text.partition(":")
    if not sep:
        raise ValueError(f"invalid ref (missing kind prefix): {ref!r}")
    kind = kind.strip().lower()
    if kind not in REF_KINDS:
        raise ValueError(f"invalid ref kind: {kind!r} (valid: {', '.join(REF_KINDS)})")
    if not rest:
        raise ValueError(f"invalid ref (empty body): {ref!r}")
    if kind in ("memory", "proposal"):
        if not _REF_ID_RE.match(rest):
            raise ValueError(f"invalid {kind} ref id: {ref!r}")
        return Ref(kind=kind, raw=f"{kind}:{rest}", id=rest)
    if kind == "task":
        if not _REF_TASK_RE.match(rest):
            raise ValueError(f"invalid task ref: {ref!r}")
        return Ref(kind=kind, raw=f"task:{rest}", id=rest)
    if kind == "skill":
        name, at, digest = rest.partition("@")
        if not at or not digest:
            raise ValueError(f"skill ref must be skill:<name>@<revision_digest>: {ref!r}")
        if not _REF_SKILL_NAME_RE.match(name):
            raise ValueError(f"invalid skill name in ref: {ref!r}")
        if not _REF_DIGEST_RE.match(digest.lower()):
            raise ValueError(f"invalid skill revision digest in ref: {ref!r}")
        return Ref(kind="skill", raw=f"skill:{name}@{digest.lower()}", name=name, revision=digest.lower())
    if kind == "kb":
        project, psep, remainder = rest.partition(":")
        if not psep or not remainder:
            raise ValueError(f"kb ref must be kb:<project_id>:<path>[:line]: {ref!r}")
        if not _REF_PROJECT_RE.match(project):
            raise ValueError(f"invalid project id in kb ref: {ref!r}")
        rel_path, line = remainder, None
        head, lsep, tail = remainder.rpartition(":")
        if lsep and _REF_ID_RE.match(tail):
            rel_path, line = head, int(tail)
            if line <= 0:
                raise ValueError(f"invalid kb line in ref: {ref!r}")
        if not rel_path or not _REF_PATH_RE.match(rel_path):
            raise ValueError(f"invalid kb path in ref: {ref!r}")
        normalized = f"kb:{project}:{rel_path}"
        if line is not None:
            normalized += f":{line}"
        return Ref(kind="kb", raw=normalized, project_id=project, path=rel_path, line=line)
    # kind == "check"
    rel_path, csep, name = rest.partition("::")
    if not csep or not name:
        raise ValueError(f"check ref must be check:<path>::<name>: {ref!r}")
    if not _REF_PATH_RE.match(rel_path):
        raise ValueError(f"invalid check path in ref: {ref!r}")
    if not _REF_CHECK_NAME_RE.match(name):
        raise ValueError(f"invalid check name in ref: {ref!r}")
    return Ref(kind="check", raw=f"check:{rel_path}::{name}", path=rel_path, name=name)


def validate_ref(ref: Any) -> str:
    """校验并归一化一条稳定引用，返回规范化文本 · Validate one stable ref.

    Raises:
        ValueError: 形态非法（见 :func:`parse_ref`）。
    """
    return parse_ref(ref).raw


# ── 归属判定（§6 判定顺序）· Destination resolution ───────────────────────

#: 判定顺序（先便宜后昂贵、先确定性后文本）· Judgement order (§6).
DESTINATION_ORDER: tuple[str, ...] = (
    "check",
    "task_record",
    "skill",
    "memory",
    "kb",
    "none",
)

#: 可复用程序标记 · Reusable-procedure markers.
_PROCEDURE_MARKERS: tuple[str, ...] = (
    "步骤",
    "流程",
    "分支",
    "停止条件",
    "验证步骤",
    "复核步骤",
    "按序",
    "preflight",
    "checklist",
    "step-by-step",
    "procedure",
    "workflow",
    "fallback",
    "if ",
    " otherwise",
)
_PROCEDURE_SEQUENCE_RE = re.compile(r"先.{1,40}再")

#: 瞬时进度 / 本轮结果标记 · Transient progress markers.
_TRANSIENT_MARKERS: tuple[str, ...] = (
    "刚刚",
    "刚才",
    "本轮",
    "本次任务",
    "这次任务",
    "当前任务",
    "进度",
    "已完成",
    "已完成一半",
    "待办",
    "剩余",
    "下一步",
    "in progress",
    "next step",
    "currently",
    "wip",
    "%",
)

#: 稳定决策前提标记 · Stable decision-premise markers.
_PREMISE_MARKERS: tuple[str, ...] = (
    "偏好",
    "更喜欢",
    "不要用",
    "别再",
    "以后都",
    "长期约束",
    "约定",
    "一律",
    "prefer",
    "always use",
    "never use",
    "by convention",
)


def _looks_procedure(text: str) -> bool:
    low = " ".join(str(text or "").lower().split())
    if any(marker in low for marker in _PROCEDURE_MARKERS):
        return True
    return bool(_PROCEDURE_SEQUENCE_RE.search(low))


def _looks_transient(text: str) -> bool:
    low = " ".join(str(text or "").lower().split())
    return any(marker in low for marker in _TRANSIENT_MARKERS)


def _looks_premise(text: str) -> bool:
    low = " ".join(str(text or "").lower().split())
    return any(marker in low for marker in _PREMISE_MARKERS)


def infer_destination(
    *,
    claim_kind: Any = "behavioral",
    signal_kind: Any = "correction",
    verification: Any = "provisional",
    checkable: Any = None,
    check_ref: str = "",
    procedure: Any = None,
    decision_premise: Any = None,
    case_based: Any = None,
    transient: Any = None,
    text: str = "",
) -> str:
    """按 §6 判定顺序定 ``destination`` · Resolve the destination in §6 order.

    判定顺序（先便宜后昂贵、先确定性后文本）::

        ① 能被确定性检查可靠防住？      → check（除非已有等价 check → reference，由 compare 做）
        ② 只是本轮进度 / 结果？          → task_record（**永不**进记忆 / 技能）
        ③ 可复用程序（分支 / 停止 / 验证）→ skill
        ④ 稳定、短、跨回合的前提（意图 / 偏好 / 约定）→ memory
        ⑤ 案例 / 理由 / 被否决假设 / 证据 → kb
        ⑥ 以上都不是 / 无价值            → none（decline，留痕）

    ``procedure`` / ``decision_premise`` / ``case_based`` / ``transient`` 显式给出时优先；
    否则按文本做保守的确定性启发式。``case_based=False`` 是「以上都不是」的显式信号 ⇒ ``none``。

    Raises:
        ValueError: ``claim_kind`` / ``signal_kind`` / ``verification`` 不在闭集内。
    """
    kind = _choice("claim_kind", claim_kind, CLAIM_KINDS)
    sig = _choice("signal_kind", signal_kind, SIGNAL_KINDS)
    ver = _choice("verification", verification, VERIFICATION_VALUES)
    body = str(text or "")
    if str(check_ref or "").strip():
        return "check"
    if kind == "behavioral" and prefers_deterministic_check(
        signal_kind=sig,
        verification=ver,
        checkable=checkable,
        check_ref=check_ref,
    ):
        return "check"
    is_transient = _looks_transient(body) if transient is None else bool(transient)
    if is_transient:
        return "task_record"
    is_procedure = _looks_procedure(body) if procedure is None else bool(procedure)
    if is_procedure:
        return "skill"
    if kind in CLAIM_INTENT_KINDS:
        return "memory"
    is_premise = _looks_premise(body) if decision_premise is None else bool(decision_premise)
    if is_premise:
        return "memory"
    is_case = True if case_based is None else bool(case_based)
    if not is_case:
        return "none"
    if not body.strip():
        return "none"
    return "kb"


# ── 可见材料索引（§7.1）· Visible index ──────────────────────────────────


def _normalize_project_ids(project_ids: Sequence[Any] | None) -> tuple[str, ...]:
    out: list[str] = []
    for raw in project_ids or ():
        text = str(raw or "").strip()
        if text and text not in out:
            out.append(text)
    return tuple(out)


def _visible_memory_row(row: Mapping[str, Any], profile_id: str) -> dict[str, Any] | None:
    """本 profile 的一条记忆；别的 profile ⇒ ``None``（读不到）."""
    owner = clean_profile_id(row.get("profile_id") or row.get("agent_profile"))
    if owner != profile_id:
        return None
    raw_id = row.get("id")
    if raw_id is None or str(raw_id).strip() == "":
        return None
    mem_id = str(raw_id).strip()
    if not _REF_ID_RE.match(mem_id):
        return None
    return {
        "id": mem_id,
        "ref": f"memory:{mem_id}",
        "predicate": str(row.get("predicate") or "").strip()[:120],
        "object": str(row.get("object") or "").strip()[:200],
        "text": str(row.get("text") or "").strip()[:300],
        "scope": str(row.get("scope") or "agent").strip().lower(),
        "status": str(row.get("status") or "active").strip().lower(),
    }


def _visible_skill_row(row: Mapping[str, Any], profile_id: str) -> dict[str, Any] | None:
    """本 profile 可见的一条技能（L3 私有 / L2 共享 / L1 内置只读）."""
    layer = str(row.get("layer") or "").strip()
    if layer not in SKILL_LAYERS:
        raise ValueError(f"invalid skill layer: {row.get('layer')!r} (valid: {', '.join(SKILL_LAYERS)})")
    owner = clean_profile_id(row.get("profile_id"))
    # 只有 L3 私有层受归属 profile 限制；L2 共享 / L1 内置是各 profile 都能读的只读面
    if layer == "L3-profile" and owner and owner != profile_id:
        return None
    name = str(row.get("name") or "").strip()
    digest = str(row.get("revision_digest") or row.get("digest") or "").strip().lower()
    if not name:
        raise ValueError("skill row requires name")
    if not _REF_DIGEST_RE.match(digest):
        raise ValueError(f"skill row {name!r} requires revision_digest")
    summary = str(row.get("summary") or row.get("description") or "").strip()
    triggers = [str(item) for item in (row.get("triggers") or ()) if str(item).strip()]
    steps = [str(item) for item in (row.get("steps") or ()) if str(item).strip()]
    return {
        "name": name,
        "layer": layer,
        "ref": f"skill:{name}@{digest}",
        "summary": summary[:300],
        "triggers": tuple(triggers),
        "steps": tuple(steps),
        "revision_digest": digest,
        "versions": normalize_versions(row.get("versions") or row.get("applicable_versions") or {}),
        "status": str(row.get("status") or "active").strip().lower(),
    }


def _visible_kb_hit(hit: Mapping[str, Any], project_ids: tuple[str, ...]) -> dict[str, Any] | None:
    """已绑定项目的一条 KB 命中；别的项目 ⇒ ``None``（跨项目读不到）."""
    project = str(hit.get("project_id") or "").strip()
    path = str(hit.get("path") or "").strip()
    if not project or project not in project_ids or not path:
        return None
    line = hit.get("line")
    line_no = _as_int(line, 0) if line not in (None, "") else 0
    ref = f"kb:{project}:{path}" + (f":{line_no}" if line_no > 0 else "")
    return {
        "project_id": project,
        "path": path,
        "line": line_no if line_no > 0 else None,
        "ref": ref,
        "text": str(hit.get("text") or hit.get("snippet") or hit.get("title") or "").strip()[:300],
        "updated_at": hit.get("updated_at") or "",
    }


def _visible_task_row(task: Mapping[str, Any], profile_id: str, project_ids: tuple[str, ...]) -> dict[str, Any] | None:
    """当前任务 / 已绑定项目的任务记录；其他 ⇒ ``None``."""
    raw_id = task.get("task_id") or task.get("issue_id") or task.get("id")
    ref = str(task.get("ref") or "").strip()
    if not ref:
        if raw_id in (None, ""):
            return None
        ref = f"task:{str(raw_id).strip()}"
    if not _REF_TASK_RE.match(ref.partition(":")[2]):
        return None
    project = str(task.get("project_id") or "").strip()
    owner = clean_profile_id(task.get("profile_id"))
    visible = bool(project and project in project_ids) or (not project and owner == profile_id)
    if not visible:
        return None
    return {
        "task_id": str(raw_id or ref).strip(),
        "ref": ref,
        "project_id": project,
        "text": str(task.get("summary") or task.get("text") or task.get("comment") or "").strip()[:300],
        "status": str(task.get("status") or "").strip().lower(),
    }


def _visible_check_row(check: Mapping[str, Any]) -> dict[str, Any] | None:
    """一条可引用的确定性检查（测试 / preflight）."""
    ref = str(check.get("ref") or "").strip()
    if not ref:
        path = check.get("path")
        name = check.get("name")
        if not path or not name:
            return None
        ref = check_ref_for(path, name)
    parsed = parse_ref(ref)
    if parsed.kind != "check":
        raise ValueError(f"check entry must use a check: ref, got {ref!r}")
    return {
        "ref": parsed.raw,
        "path": parsed.path,
        "name": parsed.name,
        "text": str(check.get("summary") or check.get("text") or "").strip()[:300],
    }


@dataclass(frozen=True)
class VisibleIndex:
    """调用者可见材料快照（只带引用 + 短摘要，无原文）· Visible materials snapshot."""

    profile_id: str
    project_ids: tuple[str, ...] = ()
    memories: tuple[dict[str, Any], ...] = ()
    skills: tuple[dict[str, Any], ...] = ()
    kb_hits: tuple[dict[str, Any], ...] = ()
    tasks: tuple[dict[str, Any], ...] = ()
    checks: tuple[dict[str, Any], ...] = ()
    scope_limited: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "project_ids": list(self.project_ids),
            "memories": [dict(m) for m in self.memories],
            "skills": [dict(s) for s in self.skills],
            "kb_hits": [dict(h) for h in self.kb_hits],
            "tasks": [dict(t) for t in self.tasks],
            "checks": [dict(c) for c in self.checks],
            "scope_limited": self.scope_limited,
        }


def make_visible_index(
    profile_id: Any,
    *,
    project_ids: Sequence[Any] = (),
    memories: Sequence[Mapping[str, Any]] = (),
    skills: Sequence[Mapping[str, Any]] = (),
    kb_hits: Sequence[Mapping[str, Any]] = (),
    tasks: Sequence[Mapping[str, Any]] = (),
    checks: Sequence[Mapping[str, Any]] = (),
    scope_limited: bool = False,
) -> VisibleIndex:
    """把原材料行过滤成「调用者可见」索引（纯函数）· Filter rows into a visible index.

    - 空 ``profile_id`` ⇒ 什么都不看得见（``scope_limited=True``，fail closed）；
    - 记忆 / L3 技能只留本 profile 的；KB 只留已绑定项目的；task 只留已绑定项目 / 本 profile 的；
    - 过滤掉过任何别处材料 ⇒ ``scope_limited=True``（「可能已有、但对调用者不可见」）。
    """
    pid = clean_profile_id(profile_id)
    if not pid:
        return VisibleIndex(profile_id="", scope_limited=True)
    projects = _normalize_project_ids(project_ids)
    dropped = 0
    visible_memories: list[dict[str, Any]] = []
    for row in memories or ():
        entry = _visible_memory_row(row, pid)
        if entry is None:
            dropped += 1
        else:
            visible_memories.append(entry)
    visible_skills: list[dict[str, Any]] = []
    for row in skills or ():
        entry = _visible_skill_row(row, pid)
        if entry is None:
            dropped += 1
        else:
            visible_skills.append(entry)
    visible_kb: list[dict[str, Any]] = []
    for hit in kb_hits or ():
        entry = _visible_kb_hit(hit, projects)
        if entry is None:
            dropped += 1
        else:
            visible_kb.append(entry)
    visible_tasks: list[dict[str, Any]] = []
    for task in tasks or ():
        entry = _visible_task_row(task, pid, projects)
        if entry is None:
            dropped += 1
        else:
            visible_tasks.append(entry)
    visible_checks: list[dict[str, Any]] = []
    for check in checks or ():
        entry = _visible_check_row(check)
        if entry is None:
            dropped += 1
        else:
            visible_checks.append(entry)
    return VisibleIndex(
        profile_id=pid,
        project_ids=projects,
        memories=tuple(visible_memories),
        skills=tuple(visible_skills),
        kb_hits=tuple(visible_kb),
        tasks=tuple(visible_tasks),
        checks=tuple(visible_checks),
        scope_limited=bool(scope_limited) or dropped > 0,
    )


def collect_visible(
    profile_id: Any,
    *,
    query: str = "",
    project_ids: Sequence[Any] = (),
    memories: Sequence[Mapping[str, Any]] = (),
    skills: Sequence[Mapping[str, Any]] = (),
    kb_hits: Sequence[Mapping[str, Any]] = (),
    tasks: Sequence[Mapping[str, Any]] = (),
    checks: Sequence[Mapping[str, Any]] = (),
    scope_limited: bool = False,
    searchers: Mapping[str, Callable[[str], Sequence[Mapping[str, Any]]]] | None = None,
) -> VisibleIndex:
    """可见搜索：调用方给的行 + 可选 ``searchers`` 回调，统一过 :func:`make_visible_index`.

    ``searchers`` 键闭集 ``memory | skills | kb | tasks | checks``，签名 ``fn(query) -> rows``。
    **空 profile ⇒ 一个 searcher 都不调**（fail closed）；**无项目绑定 ⇒
    ``kb`` / ``tasks`` / ``checks`` 的 searcher 不调**（不搜不写）。
    """
    pid = clean_profile_id(profile_id)
    if not pid:
        return VisibleIndex(profile_id="", scope_limited=True)
    projects = _normalize_project_ids(project_ids)
    extra_memories = list(memories or ())
    extra_skills = list(skills or ())
    extra_kb = list(kb_hits or ())
    extra_tasks = list(tasks or ())
    extra_checks = list(checks or ())
    hooks = dict(searchers or {})
    unknown = set(hooks) - {"memory", "skills", "kb", "tasks", "checks"}
    if unknown:
        raise ValueError(f"unknown searcher(s): {', '.join(sorted(unknown))}")
    if "memory" in hooks:
        extra_memories.extend(hooks["memory"](query) or ())
    if "skills" in hooks:
        extra_skills.extend(hooks["skills"](query) or ())
    if projects:
        if "kb" in hooks:
            extra_kb.extend(hooks["kb"](query) or ())
        if "tasks" in hooks:
            extra_tasks.extend(hooks["tasks"](query) or ())
        if "checks" in hooks:
            extra_checks.extend(hooks["checks"](query) or ())
    return make_visible_index(
        pid,
        project_ids=projects,
        memories=extra_memories,
        skills=extra_skills,
        kb_hits=extra_kb,
        tasks=extra_tasks,
        checks=extra_checks,
        scope_limited=scope_limited,
    )


# ── 词面匹配（廉价、不引向量 / 不引新依赖）· Lexical matching ─────────────

_ASCII_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_\-]{1,}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")

_LEXICAL_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "you", "your", "this", "that", "are", "was",
        "were", "not", "but", "into", "from", "have", "has", "had", "will", "shall",
        "should", "can", "could", "then", "than", "them", "they", "its", "our",
        "out", "use", "using", "when", "what", "which", "who", "how", "all", "any",
        "each", "one", "two", "via", "per", "no", "yes", "过", "的",
    }
)

_CJK_STOP_BIGRAMS: frozenset[str] = frozenset(
    {
        "我们", "你们", "他们", "这个", "那个", "一个", "以及", "或者", "但是",
        "如果", "因为", "所以", "可以", "需要", "应该", "已经", "还是", "并且",
        "然后", "就是", "不是", "没有", "什么", "怎么", "这样", "那样",
    }
)


def lexical_tokens(text: Any) -> frozenset[str]:
    """词面 token 集：ASCII 词 + 中文二元组（不保留原文，只作匹配）."""
    raw = str(text or "").lower()
    tokens: set[str] = set()
    for tok in _ASCII_TOKEN_RE.findall(raw):
        if tok not in _LEXICAL_STOPWORDS:
            tokens.add(tok)
    for run in _CJK_RUN_RE.findall(raw):
        if len(run) == 1:
            tokens.add(run)
            continue
        for i in range(len(run) - 1):
            bigram = run[i : i + 2]
            if bigram not in _CJK_STOP_BIGRAMS:
                tokens.add(bigram)
    return frozenset(tokens)


def lexical_similarity(left: Any, right: Any) -> float:
    """词面重叠系数（``|A∩B| / min(|A|,|B|)``）· Overlap coefficient, cheap and deterministic."""
    a = left if isinstance(left, frozenset) else lexical_tokens(left)
    b = right if isinstance(right, frozenset) else lexical_tokens(right)
    if not a or not b:
        return 0.0
    overlap = len(a & b)
    if not overlap:
        return 0.0
    return round(overlap / min(len(a), len(b)), 4)


def _skill_entry_text(row: Mapping[str, Any]) -> str:
    parts = [
        str(row.get("name") or "").replace("-", " "),
        str(row.get("summary") or ""),
        " ".join(str(item) for item in (row.get("triggers") or ())),
        " ".join(str(item) for item in (row.get("steps") or ())),
    ]
    return " ".join(part for part in parts if part)


def _memory_entry_text(row: Mapping[str, Any]) -> str:
    parts = [str(row.get("predicate") or ""), str(row.get("object") or ""), str(row.get("text") or "")]
    return " ".join(part for part in parts if part)


def _kb_entry_text(hit: Mapping[str, Any]) -> str:
    parts = [str(hit.get("path") or "").replace("/", " ").replace(".md", " "), str(hit.get("text") or "")]
    return " ".join(part for part in parts if part)


def _task_entry_text(task: Mapping[str, Any]) -> str:
    parts = [str(task.get("ref") or ""), str(task.get("text") or "")]
    return " ".join(part for part in parts if part)


def _check_entry_text(check: Mapping[str, Any]) -> str:
    parts = [
        str(check.get("name") or "").replace("_", " ").replace("-", " "),
        str(check.get("path") or "").replace("/", " "),
        str(check.get("text") or ""),
    ]
    return " ".join(part for part in parts if part)


@dataclass(frozen=True)
class Match:
    """一条可见材料命中 · One visible-material match."""

    kind: str
    ref: str
    score: float
    name: str = ""
    layer: str = ""
    summary: str = ""
    status: str = "active"
    versions: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "ref": self.ref,
            "score": self.score,
            "name": self.name,
            "layer": self.layer,
            "summary": self.summary,
            "status": self.status,
            "versions": dict(self.versions),
        }


def _iter_candidates(
    index: VisibleIndex, kinds: Sequence[str]
) -> list[tuple[str, str, str, Mapping[str, Any]]]:
    rows: list[tuple[str, str, str, Mapping[str, Any]]] = []
    if "memory" in kinds:
        for row in index.memories:
            rows.append(("memory", row["ref"], _memory_entry_text(row), row))
    if "skill" in kinds:
        for row in index.skills:
            rows.append(("skill", row["ref"], _skill_entry_text(row), row))
    if "kb" in kinds:
        for hit in index.kb_hits:
            rows.append(("kb", hit["ref"], _kb_entry_text(hit), hit))
    if "task" in kinds:
        for task in index.tasks:
            rows.append(("task", task["ref"], _task_entry_text(task), task))
    if "check" in kinds:
        for check in index.checks:
            rows.append(("check", check["ref"], _check_entry_text(check), check))
    return rows


def find_matches(
    index: VisibleIndex,
    *,
    claim_text: str,
    kinds: Sequence[str] = ("memory", "skill", "kb", "task", "check"),
    threshold: float = SIMILARITY_THRESHOLD,
) -> list[Match]:
    """在可见材料里找词面近重复（按分数降序）· Lexical near-duplicate search.

    只返回 ``score >= threshold`` 的命中；没有向量、没有新依赖 —— 释义可能漏检
    （代价是多一条提案，而不是引一个外部依赖，见 §十二）。
    """
    if not isinstance(index, VisibleIndex):
        raise ValueError("index must be a VisibleIndex")  # noqa: TRY004
    query = lexical_tokens(claim_text)
    if not query:
        return []
    out: list[Match] = []
    for kind, ref, text, row in _iter_candidates(index, kinds):
        score = lexical_similarity(query, lexical_tokens(text))
        if score < threshold:
            continue
        if kind == "memory":
            summary = f"{row.get('predicate') or ''}={row.get('object') or ''}".strip("=")
            out.append(
                Match(
                    kind="memory",
                    ref=ref,
                    score=score,
                    name=str(row.get("predicate") or ""),
                    summary=_clip(summary, 120),
                    status=str(row.get("status") or "active"),
                )
            )
        elif kind == "skill":
            out.append(
                Match(
                    kind="skill",
                    ref=ref,
                    score=score,
                    name=str(row.get("name") or ""),
                    layer=str(row.get("layer") or ""),
                    summary=_clip(str(row.get("summary") or ""), 120),
                    status=str(row.get("status") or "active"),
                    versions=dict(row.get("versions") or {}),
                )
            )
        elif kind == "kb":
            out.append(
                Match(
                    kind="kb",
                    ref=ref,
                    score=score,
                    name=str(row.get("path") or ""),
                    summary=_clip(f"{row.get('path')}:{row.get('line') or 1}", 120),
                    status="active",
                )
            )
        elif kind == "task":
            out.append(
                Match(
                    kind="task",
                    ref=ref,
                    score=score,
                    name=str(row.get("task_id") or ""),
                    summary=_clip(str(row.get("text") or ""), 120),
                    status=str(row.get("status") or "active"),
                )
            )
        else:  # check
            out.append(
                Match(
                    kind="check",
                    ref=ref,
                    score=score,
                    name=str(row.get("name") or ""),
                    summary=_clip(str(row.get("text") or ""), 120),
                    status="active",
                )
            )
    out.sort(key=lambda item: (-item.score, REF_KINDS.index(item.kind) if item.kind in REF_KINDS else 9, item.ref))
    return out


def _canonical_key(match: Match) -> tuple[Any, ...]:
    """canonical 选择序：通用（无版本限定）优先 → 共享层优先 → 高分 → 引用字典序."""
    return (
        1 if match.versions else 0,
        _LAYER_RANK.get(match.layer, 9),
        -match.score,
        match.ref,
    )


def choose_canonical(matches: Sequence[Match]) -> tuple[Match, list[Match]]:
    """挑 canonical 与「改为引用 / 待合并」的其余项 · Pick the canonical match."""
    ordered = sorted(matches, key=_canonical_key)
    if not ordered:
        raise ValueError("choose_canonical requires at least one match")
    return ordered[0], ordered[1:]


# ── 共享目的地脱敏（§8.2）· Redaction for shared destinations ────────────

_FENCE_RE = re.compile(r"```.*?(?:```|$)", re.DOTALL)
_LONG_EXCERPT_RE = re.compile(r"「[^」]{40,}」|“[^”]{40,}”")
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"sk-[A-Za-z0-9_\-]{6,}"), "<secret>"),
    (
        re.compile(r"(?i)\b(bearer|token|secret|password|passwd|api[_-]?key)\b\s*[:=]\s*\S+"),
        r"\1=<redacted>",
    ),
    (re.compile(r"\b[A-Fa-f0-9]{24,}\b"), "<hex>"),
    (re.compile(r"\b[A-Za-z0-9+/]{32,}={0,2}"), "<token>"),
)


def redact_for_shared(text: Any) -> str:
    """把一段文本脱敏成「可进共享目的地」的摘要（去代码块 / 长引用 / 密钥形态）."""
    raw = _FENCE_RE.sub(" ", str(text or ""))
    raw = _LONG_EXCERPT_RE.sub("<excerpt>", raw)
    for pattern, replacement in _SECRET_PATTERNS:
        raw = pattern.sub(replacement, raw)
    return _clip(" ".join(raw.split()), LIMIT_PROPOSED_CHANGE)


def public_evidence_item(ref: Mapping[str, Any]) -> dict[str, Any]:
    """共享目的地用的证据条：只留引用 + 摘要，私有证据降级成 ``private:<digest8>``."""
    kind = str(ref.get("kind") or "")
    digest = str(ref.get("digest") or "")[:200]
    item: dict[str, Any] = {
        "kind": kind,
        "result": str(ref.get("result") or "inconclusive"),
        "authoritative": bool(ref.get("authoritative")),
        "digest": digest,
    }
    observed_at = ref.get("observed_at")
    if observed_at:
        item["observed_at"] = str(observed_at)
    version = ref.get("version")
    if isinstance(version, Mapping) and version:
        item["version"] = dict(version)
    if kind in PRIVATE_EVIDENCE_KINDS:
        item["kind"] = "private"
        item["ref"] = f"private:{digest[:8]}"
        return item
    item["ref"] = str(ref.get("ref") or "")[:LIMIT_REF]
    if kind == "command":
        item["operation"] = str(ref.get("operation") or "")[:LIMIT_REF]
        item["exit_code"] = ref.get("exit_code")
    return item


def _approval_requirement(
    destination: str,
    requested_scope: str,
    evidence: Sequence[Mapping[str, Any]],
) -> tuple[bool, str]:
    """扩权必须明示（§7.2 / I6）：返回 ``(requires_approval, approval_kind)``."""
    has_private = any(str(ref.get("kind") or "") in PRIVATE_EVIDENCE_KINDS for ref in evidence or ())
    if destination == "skill" and requested_scope in ("shared", "project"):
        return True, "skill_promotion"  # L3 → L2：owner 显式审批
    if destination == "kb" and (requested_scope in ("project", "shared") or has_private):
        return True, "kb_inbox"  # 私有 → 项目 KB：KB 收件箱 + 整理者
    if requested_scope == "shared":
        return True, "shared_layer"  # 共享层不在本通道开口子
    if requested_scope == "audit":
        return True, "platform_admin"
    return False, ""


# ── 比较结论 · Comparison result ─────────────────────────────────────────


@dataclass(frozen=True)
class Comparison:
    """「比较后再写」的结论 · The outcome of compare-then-write (§7)."""

    action: str
    destination: str
    target_ref: str
    target_refs: tuple[str, ...]
    references: tuple[str, ...]
    rationale: str
    proposed_change: str
    requires_approval: bool
    approval_kind: str
    requested_scope: str
    scope_limited: bool
    reason: str
    versions: dict[str, str]
    matches: tuple[Match, ...]
    sanitized: bool
    shared: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "destination": self.destination,
            "target_ref": self.target_ref,
            "target_refs": list(self.target_refs),
            "references": list(self.references),
            "rationale": self.rationale,
            "proposed_change": self.proposed_change,
            "requires_approval": self.requires_approval,
            "approval_kind": self.approval_kind,
            "requested_scope": self.requested_scope,
            "scope_limited": self.scope_limited,
            "reason": self.reason,
            "versions": dict(self.versions),
            "matches": [match.to_dict() for match in self.matches],
            "sanitized": self.sanitized,
            "shared": dict(self.shared),
        }


def _scope_for(destination: str, requested_scope: Any) -> str:
    text = str(requested_scope or "").strip().lower()
    if text:
        return _choice("requested_scope", text, SCOPES)
    return "project" if destination in PROJECT_SCOPED_DESTINATIONS else "private"


def _finish_comparison(
    *,
    review: ClaimReview,
    destination: str,
    action: str,
    requested_scope: str,
    scope_limited: bool,
    target_ref: str = "",
    target_refs: Sequence[str] = (),
    references: Sequence[str] = (),
    rationale: str,
    proposed_change: str = "",
    reason: str = "",
    versions: Mapping[str, str] | None = None,
    matches: Sequence[Match] = (),
    summary: str = "",
) -> Comparison:
    """收口一条比较结论（有界截断 + 审批标记 + 共享目的地脱敏）."""
    dest = _choice("destination", destination, DESTINATIONS)
    act = _choice("action", action, ACTIONS)
    scope = _choice("requested_scope", requested_scope, SCOPES)
    requires_approval, approval_kind = _approval_requirement(dest, scope, review.evidence)
    if act == "decline":
        # 拒绝不产生任何写入 ⇒ 没有要批的扩权
        requires_approval, approval_kind = False, ""
    change = _clip(proposed_change, LIMIT_PROPOSED_CHANGE)
    why = _clip(rationale, LIMIT_RATIONALE)
    shared_payload: dict[str, Any] = {}
    sanitized = False
    shared_destination = (
        act != "decline"
        and dest in ("kb", "skill")
        and (requires_approval or scope in ("project", "shared"))
    )
    if shared_destination:
        sanitized = True
        basis = summary or change or review.claim_text
        change = redact_for_shared(change) if change else ""
        why = redact_for_shared(why)
        shared_payload = {
            "summary": redact_for_shared(basis),
            "evidence": [public_evidence_item(ref) for ref in review.evidence],
            "refs": [ref for ref in [target_ref, *target_refs] if ref],
            "versions": dict(versions or {}),
        }
    return Comparison(
        action=act,
        destination=dest,
        target_ref=_clip(str(target_ref or ""), LIMIT_REF),
        target_refs=tuple(str(ref) for ref in target_refs if ref),
        references=tuple(str(ref) for ref in references if ref),
        rationale=why,
        proposed_change=change,
        requires_approval=requires_approval,
        approval_kind=approval_kind,
        requested_scope=scope,
        scope_limited=bool(scope_limited),
        reason=str(reason or ""),
        versions=dict(versions or {}),
        matches=tuple(matches),
        sanitized=sanitized,
        shared=shared_payload,
    )


def compare(
    *,
    profile_id: Any,
    review: ClaimReview | Mapping[str, Any],
    signal_kind: Any,
    index: VisibleIndex | None = None,
    destination: str = "",
    action: str = "",
    checkable: Any = None,
    check_ref: str = "",
    procedure: Any = None,
    decision_premise: Any = None,
    case_based: Any = None,
    transient: Any = None,
    explicit_remember: bool = False,
    requested_scope: str = "",
    proposed_change: str = "",
    summary: str = "",
    rationale: str = "",
    target_ref: str = "",
) -> Comparison:
    """比较可见材料后选六动作之一（§7.2 / §7.3）· Compare visible materials, then decide.

    规则（§7.3 比较优先级）::

        ① 同一条程序已有 canonical skill？ → merge / update / reference（绝不 create 第二份）
        ② 已有等价的确定性检查？            → reference / update（比记忆更可靠）
        ③ 已有资产被新证据证伪？            → supersede / update
        ④ 与现有资产不冲突、归属清楚？      → create（或按 §6 判定为 none → decline）
        ⑤ 只是重复 / 可见性受限 / 无证据？  → decline（带闭集原因）

    ``scope_limited=True`` 且搜不到等价物 ⇒ **不出 create**（decline + ``scope_limited``）。

    Raises:
        ProfileScopeError: ``profile_id`` 为空 / 索引属于别的 profile（跨 profile 读被拒）。
        ValueError: 闭集字段 / 引用形态非法。
    """
    pid = clean_profile_id(profile_id)
    if not pid:
        raise ProfileScopeError("profile_id is required to compare visible materials")
    if isinstance(review, Mapping):
        review = _coerce_review_map(review)
    if not isinstance(review, ClaimReview):
        raise ValueError("review must be a ClaimReview")  # noqa: TRY004
    sig = _choice("signal_kind", signal_kind, SIGNAL_KINDS)
    idx = index if index is not None else VisibleIndex(profile_id=pid)
    if not isinstance(idx, VisibleIndex):
        raise ValueError("index must be a VisibleIndex")  # noqa: TRY004
    if idx.profile_id and idx.profile_id != pid:
        raise ProfileScopeError("visible index belongs to another profile (cross-profile read refused)")
    if not idx.profile_id:
        idx = VisibleIndex(profile_id=pid, scope_limited=True)
    text = review.claim_text
    explicit_action = str(action or "").strip().lower()
    if explicit_action:
        _choice("action", explicit_action, ACTIONS)
    dest = str(destination or "").strip().lower()
    if dest:
        dest = _choice("destination", dest, DESTINATIONS)
    else:
        dest = infer_destination(
            claim_kind=review.claim_kind,
            signal_kind=sig,
            verification=review.verification,
            checkable=checkable,
            check_ref=check_ref,
            procedure=procedure,
            decision_premise=decision_premise,
            case_based=case_based,
            transient=transient,
            text=text,
        )
    scope = _scope_for(dest, requested_scope)
    scope_limited = idx.scope_limited
    change = str(proposed_change or "").strip()
    explicit_target = str(target_ref or "").strip()
    if explicit_target:
        explicit_target = validate_ref(explicit_target)

    def done(**kwargs: Any) -> Comparison:
        payload = {
            "review": review,
            "destination": dest,
            "requested_scope": scope,
            "scope_limited": scope_limited,
            "rationale": rationale or "",
            "proposed_change": change,
        }
        payload.update(kwargs)
        if explicit_action:
            payload["action"] = explicit_action
        if rationale:
            payload["rationale"] = rationale
        if summary:
            payload["summary"] = summary
        return _finish_comparison(**payload)

    # 门 0：行为断言没有任何证据引用 ⇒ 门在前（分数不能补偿）
    if review.claim_kind == "behavioral" and not review.evidence:
        return done(
            action="decline",
            reason="no_evidence",
            rationale="行为断言没有任何证据引用 —— 不出提案",
        )

    # 显式「记住 X」：先看可见材料 / 检查是否**已有等价物** ⇒ decline + reference
    if explicit_remember:
        equivalents = find_matches(
            idx, claim_text=text, kinds=("check", "kb", "skill", "memory")
        )
        if equivalents and equivalents[0].score >= EQUIVALENT_THRESHOLD:
            best = equivalents[0]
            refs = tuple(dict.fromkeys(match.ref for match in equivalents))
            return done(
                action="decline",
                reason="equivalent_exists",
                target_ref=best.ref,
                target_refs=refs,
                references=refs,
                matches=equivalents,
                rationale=(
                    f"用户显式要求记住，但可见材料里已有等价 {best.kind}：{best.ref}"
                    " —— 改为引用该资产，不新建第二份"
                ),
            )

    # ① none：没有值得写的资产（留痕）
    if dest == "none":
        return done(
            action="decline",
            reason="no_value",
            rationale="归属判定为 none —— 没有值得写的长期资产，只留决策记录",
        )

    # ② task_record：瞬时进度 / 本轮结果（永不进记忆或技能）
    if dest == "task_record":
        return done(
            action="create",
            target_ref=explicit_target,
            rationale="瞬时进度 / 本轮结果只进 task record —— 不进记忆，也不进技能",
            proposed_change=change or f"record task progress: {text}",
        )

    # ③ check：确定性检查优先（已有等价 check ⇒ reference；部分覆盖 ⇒ update）
    if dest == "check":
        explicit_check = validate_ref(check_ref) if str(check_ref or "").strip() else ""
        matches = find_matches(idx, claim_text=text, kinds=("check",))
        if explicit_check and any(match.ref == explicit_check for match in matches):
            best = next(match for match in matches if match.ref == explicit_check)
            return done(
                action="reference",
                target_ref=explicit_check,
                target_refs=(explicit_check,),
                references=(explicit_check,),
                matches=matches,
                rationale=f"等价确定性检查已存在：{explicit_check} —— 改为引用，不新建",
            )
        if matches:
            best = matches[0]
            refs = tuple(match.ref for match in matches)
            if best.score >= EQUIVALENT_THRESHOLD:
                return done(
                    action="reference",
                    target_ref=best.ref,
                    target_refs=refs,
                    references=(best.ref,),
                    matches=matches,
                    rationale=f"已有等价确定性检查 {best.ref} —— 改为引用，不新建",
                )
            return done(
                action="update",
                target_ref=best.ref,
                target_refs=refs,
                matches=matches,
                rationale=f"已有部分覆盖的检查 {best.ref} —— 补强同一条检查，不新建",
                proposed_change=change or f"extend check {best.ref}: {text}",
            )
        if scope_limited:
            return done(
                action="decline",
                reason="scope_limited",
                rationale="可见范围内搜不到等价检查，但可能已有对调用者不可见的检查（scope_limited）—— 不出 create",
            )
        return done(
            action="create",
            target_ref=explicit_target or explicit_check,
            rationale="可被确定性检查可靠防住 —— 归属 check（优先项）",
            proposed_change=change or f"add a deterministic check to cover: {text}",
        )

    # ④ skill：同程序已有 canonical ⇒ merge / update / reference（绝不 create 第二份）
    if dest == "skill":
        skill_matches = find_matches(idx, claim_text=text, kinds=("skill",))
        check_matches = find_matches(idx, claim_text=text, kinds=("check",))
        if not skill_matches and check_matches and check_matches[0].score >= EQUIVALENT_THRESHOLD:
            best = check_matches[0]
            return done(
                action="reference",
                target_ref=best.ref,
                target_refs=(best.ref,),
                references=(best.ref,),
                matches=check_matches,
                rationale=f"等价确定性检查 {best.ref} 已覆盖同一程序 —— 比技能更可靠，改为引用",
            )
        if len(skill_matches) >= 2:
            canonical, others = choose_canonical(skill_matches)
            variant_versions: dict[str, str] = {}
            for match in skill_matches:
                if match.versions:
                    variant_versions.update(match.versions)
            refs = tuple(match.ref for match in skill_matches)
            versions = dict(review.versions) or variant_versions
            keep = ""
            if variant_versions and canonical.versions:
                keep = f"（版本限定保留在 applicable_versions: {variant_versions}）"
            elif variant_versions:
                keep = f"（版本特例保留 applicable_versions: {variant_versions}，不扩散为通用规则）"
            return done(
                action="merge",
                target_ref=canonical.ref,
                target_refs=refs,
                references=tuple(match.ref for match in others),
                matches=skill_matches,
                versions=versions,
                rationale=(
                    f"{len(skill_matches)} 个技能描述同一程序 —— 以 {canonical.ref} 为 canonical，"
                    f"其余改为引用{keep}"
                ),
                proposed_change=change
                or (
                    f"merge {', '.join(match.ref for match in others)} into {canonical.ref}; "
                    "merged entries become reference"
                ),
            )
        if skill_matches:
            best = skill_matches[0]
            versions = dict(review.versions) or dict(best.versions)
            if review.verification == "contradicted" or sig == "obsolete_assumption":
                return done(
                    action="supersede",
                    target_ref=best.ref,
                    target_refs=(best.ref,),
                    matches=skill_matches,
                    versions=versions,
                    rationale=f"{best.ref} 被新证据证伪 / 假设过时 —— 提议取代（保留旧记录）",
                    proposed_change=change or f"supersede {best.ref} with: {text}",
                )
            if best.score >= EQUIVALENT_THRESHOLD and not change:
                return done(
                    action="reference",
                    target_ref=best.ref,
                    target_refs=(best.ref,),
                    references=(best.ref,),
                    matches=skill_matches,
                    versions=versions,
                    rationale=f"已有等价技能 {best.ref} —— 改为引用，不新建",
                )
            keep = ""
            if best.versions:
                keep = f"（保留版本限定 applicable_versions: {best.versions}）"
            return done(
                action="update",
                target_ref=best.ref,
                target_refs=(best.ref,),
                matches=skill_matches,
                versions=versions,
                rationale=f"已有技能 {best.ref} 需更新 —— 更新同一处 canonical{keep}",
                proposed_change=change or f"update {best.ref}: {text}",
            )
        if scope_limited:
            return done(
                action="decline",
                reason="scope_limited",
                rationale="可见范围内搜不到等价技能，但可能已有对调用者不可见的技能（scope_limited）—— 不出 create",
            )
        return done(
            action="create",
            target_ref=explicit_target,
            rationale="可复用程序（步骤 / 分支 / 停止条件 / 验证）—— 归属 skill 新建",
            proposed_change=change or f"create skill for: {text}",
        )

    # ⑤ kb：只对已绑定项目搜；无绑定 ⇒ 不搜不写（fail closed）
    if dest == "kb":
        if not idx.project_ids:
            return done(
                action="decline",
                reason="no_project_binding",
                scope_limited=True,
                rationale="无已绑定项目 —— KB 不搜不写（fail closed）",
            )
        kb_matches = find_matches(idx, claim_text=text, kinds=("kb",))
        if kb_matches:
            best = kb_matches[0]
            refs = tuple(match.ref for match in kb_matches)
            if review.verification == "contradicted" or sig == "obsolete_assumption":
                return done(
                    action="supersede",
                    target_ref=best.ref,
                    target_refs=refs,
                    matches=kb_matches,
                    rationale=f"KB 条目 {best.ref} 已过时 / 被证伪 —— 提议取代（保留旧记录）",
                    proposed_change=change or f"supersede {best.ref} with: {text}",
                )
            if best.score >= EQUIVALENT_THRESHOLD and not change:
                return done(
                    action="reference",
                    target_ref=best.ref,
                    target_refs=refs,
                    references=(best.ref,),
                    matches=kb_matches,
                    rationale=f"已有等价 KB 条目 {best.ref} —— 改为引用，不新建",
                )
            return done(
                action="update",
                target_ref=best.ref,
                target_refs=refs,
                matches=kb_matches,
                rationale=f"已有 KB 条目 {best.ref} 需更新 —— 更新同一处",
                proposed_change=change or f"update {best.ref}: {text}",
            )
        if scope_limited:
            return done(
                action="decline",
                reason="scope_limited",
                rationale="可见范围内搜不到等价 KB 条目，但可能已有对调用者不可见的内容（scope_limited）—— 不出 create",
            )
        return done(
            action="create",
            target_ref=explicit_target,
            rationale="案例 / 理由 / 被否决假设 / 证据 —— 归属已绑定项目的 KB",
            proposed_change=change or f"add kb note for: {text}",
        )

    # ⑥ memory：稳定决策前提（含 intent / 偏好）
    memory_matches = find_matches(idx, claim_text=text, kinds=("memory",))
    if memory_matches:
        best = memory_matches[0]
        refs = tuple(match.ref for match in memory_matches)
        if best.status in ("superseded", "archived"):
            if scope_limited:
                return done(
                    action="decline",
                    reason="scope_limited",
                    matches=memory_matches,
                    rationale="旧记忆已退役，但可见性受限（scope_limited）—— 不出 create",
                )
            return done(
                action="create",
                target_ref=explicit_target,
                matches=memory_matches,
                rationale=f"旧记忆 {best.ref} 已退役（{best.status}）—— 新建稳定前提",
                proposed_change=change or f"create memory: {text}",
            )
        if review.verification == "contradicted" or sig == "obsolete_assumption":
            return done(
                action="supersede",
                target_ref=best.ref,
                target_refs=refs,
                matches=memory_matches,
                rationale=f"记忆 {best.ref} 被新证据证伪 / 假设过时 —— 提议取代（保留旧记录）",
                proposed_change=change or f"supersede {best.ref} with: {text}",
            )
        if best.score >= EQUIVALENT_THRESHOLD and not change:
            return done(
                action="reference",
                target_ref=best.ref,
                target_refs=refs,
                references=(best.ref,),
                matches=memory_matches,
                rationale=f"已有等价记忆 {best.ref} —— 改为引用，不新建",
            )
        return done(
            action="update",
            target_ref=best.ref,
            target_refs=refs,
            matches=memory_matches,
            rationale=f"已有记忆 {best.ref} 需更新 —— 更新同一条，不新建",
            proposed_change=change or f"update {best.ref}: {text}",
        )
    if scope_limited:
        return done(
            action="decline",
            reason="scope_limited",
            rationale="可见范围内搜不到等价记忆，但可能已有对调用者不可见的条目（scope_limited）—— 不出 create",
        )
    return done(
        action="create",
        target_ref=explicit_target,
        rationale="稳定的决策前提（意图 / 偏好 / 约定）—— 归属 memory",
        proposed_change=change or f"remember: {text}",
    )


def _coerce_review_map(data: Mapping[str, Any]) -> ClaimReview:
    """把 ``review_claim`` 的字典形态还原成 :class:`ClaimReview`（便于跨进程传递）."""
    claim_kind = _choice("claim_kind", data.get("claim_kind") or "behavioral", CLAIM_KINDS)
    text = _clip(str(data.get("claim_text") or data.get("text") or ""), LIMIT_CLAIM_TEXT)
    if not text:
        raise ValueError("claim text is required")
    refs = normalize_evidence(data.get("evidence") or ())
    cex = normalize_counterexamples(data.get("counterexamples") or ())
    verification = str(data.get("verification") or "").strip().lower()
    if verification:
        verification = _choice("verification", verification, VERIFICATION_VALUES)
    else:
        verification = "intent" if claim_kind in CLAIM_INTENT_KINDS else "provisional"
    assessment = _assess_behavioral(refs, cex)
    return ClaimReview(
        claim_kind=claim_kind,
        claim_text=text,
        verification=verification,
        evidence=tuple(dict(ref) for ref in refs),
        counterexamples=tuple(dict(item) for item in cex),
        versions=normalize_versions(data.get("versions") or {}),
        recheck_condition=normalize_recheck_condition(
            data.get("recheck_condition"),
            ttl_days=data.get("ttl_days", DEFAULT_TTL_DAYS),
            required=claim_kind not in CLAIM_INTENT_KINDS,
        ),
        implementation_status=str(data.get("implementation_status") or verification),
        difference=str(data.get("difference") or ""),
        reasons=tuple(str(item) for item in (data.get("reasons") or ())),
        authoritative_supports=_as_int(
            data.get("authoritative_supports"), int(assessment["authoritative_supports"])
        ),
        authoritative_contradicts=_as_int(
            data.get("authoritative_contradicts"), int(assessment["authoritative_contradicts"])
        ),
        unresolved_counterexamples=_as_int(
            data.get("unresolved_counterexamples"), int(assessment["unresolved_counterexamples"])
        ),
        is_current_fact=bool(data.get("is_current_fact", verification == "verified")),
    )


# ═══════════════════════════════════════════════════════════════
# 结果追踪与复查 · Recheck（§4.3 / §11 M4）
# ═══════════════════════════════════════════════════════════════

_VERSION_PART_RE = re.compile(r"^(>=|<=|!=|==|=|>|<)?\s*(.+)$")


def _version_tuple(text: Any) -> tuple[int, ...]:
    nums = re.findall(r"\d+", str(text or ""))
    return tuple(int(item) for item in nums[:6])


def _compare_versions(left: Any, right: Any) -> int:
    a = _version_tuple(left)
    b = _version_tuple(right)
    width = max(len(a), len(b), 1)
    a = a + (0,) * (width - len(a))
    b = b + (0,) * (width - len(b))
    if a > b:
        return 1
    if a < b:
        return -1
    return 0


def version_satisfies(version: Any, constraint: Any) -> bool:
    """版本是否落在 ``applicable_versions`` 约束里 · Does a version satisfy a constraint?

    务实子集：``>=0.7.0,<0.8.0`` / ``0.8.0`` / ``0.8.*`` / ``!=0.8.1`` / ``*``（空 = 未限定）。
    支持 ``>=`` ``>`` ``<=`` ``<`` ``==`` ``=`` ``!=``；逗号 = AND。**解析不了的约束 ⇒ False**
    （保守：宁可触发一次重验，也别漏检）。
    """
    raw = str(constraint or "").strip()
    if not raw or raw == "*":
        return True
    current = str(version or "").strip().lstrip("vV")
    if not current:
        return False
    for part in (chunk.strip() for chunk in raw.split(",")):
        if not part or part == "*":
            continue
        matched = _VERSION_PART_RE.match(part)
        if not matched:
            return False
        op = matched.group(1) or "=="
        target = matched.group(2).strip().lstrip("vV")
        if not target:
            return False
        if "*" in target:
            prefix = target.split("*", 1)[0]
            hits = current.startswith(prefix) if prefix else True
            if op in (">=", "<=", "==", "="):
                if not hits:
                    return False
            elif op == "!=":
                if hits:
                    return False
            else:
                return False
            continue
        cmp = _compare_versions(current, target)
        if op == ">=" and cmp < 0:
            return False
        if op == ">" and cmp <= 0:
            return False
        if op == "<=" and cmp > 0:
            return False
        if op == "<" and cmp >= 0:
            return False
        if op in ("==", "=") and cmp != 0:
            return False
        if op == "!=" and cmp == 0:
            return False
    return True


@dataclass(frozen=True)
class RecheckDue:
    """复查是否到期 + 命中的触发原因 · Whether a proposal needs a recheck."""

    due: bool
    reasons: tuple[str, ...] = ()
    conditions: tuple[str, ...] = ()
    expires_at: float | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "due": self.due,
            "reasons": list(self.reasons),
            "conditions": list(self.conditions),
            "expires_at": self.expires_at,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class RecheckOutcome:
    """一次复查的结论（三值闭集）· Verdict of a recheck: still_valid | stale | superseded."""

    result: str
    reasons: tuple[str, ...]
    due: RecheckDue
    verification: str = ""
    superseded_by: int | None = None
    expires: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "result": self.result,
            "reasons": list(self.reasons),
            "due": self.due.due,
            "verification": self.verification,
            "superseded_by": self.superseded_by,
            "expires": self.expires,
        }


def _proposal_conditions(
    proposal: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], float | None]:
    """抽出提案的复查条件（已归一化）与到期时间 · Conditions + expires_at of a proposal."""
    raw = proposal.get("recheck_condition")
    items: list[Any] = []
    if isinstance(raw, Mapping):
        if isinstance(raw.get("conditions"), (list, tuple)):
            items = list(raw["conditions"])
        elif isinstance(raw.get("types"), (list, tuple)):
            items = list(raw["types"])
        elif raw:
            items = [raw]
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    elif isinstance(raw, str) and raw.strip():
        items = [raw]
    conditions: list[dict[str, Any]] = []
    for item in items:
        if item is None or (isinstance(item, str) and not item.strip()):
            continue
        try:
            conditions.append(_normalize_condition(item))
        except ValueError:
            continue
    expires: float | None = None
    for cond in conditions:
        if cond["type"] == "expires_at" and cond.get("expires_at") is not None:
            ts = float(cond["expires_at"])
            expires = ts if expires is None else min(expires, ts)
    if expires is None and isinstance(raw, Mapping):
        top = _as_ts(raw.get("expires_at"))
        if top is not None:
            expires = top
    return conditions, expires


def recheck_due(
    proposal: Mapping[str, Any],
    *,
    now: float | None = None,
    current_versions: Mapping[str, Any] | None = None,
    current_digests: Mapping[str, Any] | None = None,
    before_apply: bool = False,
) -> RecheckDue:
    """按 ``recheck_condition`` 判定要不要重验（§4.3）· Is a recheck due?

    四条自动触发（原因闭集，按 :data:`RECHECK_REASON_ORDER` 排序）：

      - ``version_changed``：当前版本（``current_versions``）离开提案的
        ``applicable_versions``；未限定的槽位 / 没给当前版本 ⇒ 不触发；
      - ``content_changed``：条件里 ``path`` + ``digest``，与 ``current_digests[path]``
        不一致 ⇒ 触发；
      - ``expires_at``：``now >= expires_at``；
      - ``before_apply``：真正应用之前当场重验（调用方给 ``before_apply=True`` 且条件里
        有 ``before_apply``）。

    ``manual`` 只能显式触发，不会自动到期。空条件 / 不认识的形状 ⇒ ``due=False``。
    """
    if not isinstance(proposal, Mapping):
        raise ValueError("proposal must be a mapping")  # noqa: TRY004
    base = time.time() if now is None else float(now)
    conditions, expires_at = _proposal_conditions(proposal)
    types = {cond["type"] for cond in conditions}
    current_versions = dict(current_versions or {})
    current_digests = dict(current_digests or {})
    try:
        applicable = normalize_versions(proposal.get("versions") or {})
    except ValueError:
        applicable = {}
    details: dict[str, Any] = {}

    hits: dict[str, Any] = {}

    if "version_changed" in types and applicable:
        moved: list[dict[str, str]] = []
        for slot, constraint in applicable.items():
            current = current_versions.get(slot)
            if current is None or not str(current).strip():
                continue
            if not version_satisfies(current, constraint):
                moved.append(
                    {
                        "slot": slot,
                        "constraint": _clip(constraint, LIMIT_REF),
                        "current": _clip(str(current).strip(), LIMIT_REF),
                    }
                )
        if moved:
            hits["version_changed"] = moved

    if "content_changed" in types and current_digests:
        changed: list[dict[str, str]] = []
        for cond in conditions:
            if cond["type"] != "content_changed":
                continue
            path = str(cond.get("path") or "").strip()
            expected = str(cond.get("digest") or "").strip()
            if not path or not expected or path not in current_digests:
                continue
            actual = str(current_digests.get(path) or "").strip()
            if actual != expected:
                changed.append(
                    {
                        "path": _clip(path, LIMIT_REF),
                        "expected": _clip(expected, LIMIT_REF),
                        "current": _clip(actual, LIMIT_REF),
                    }
                )
        if changed:
            hits["content_changed"] = changed

    if expires_at is not None and base >= expires_at:
        hits["expires_at"] = {"expires_at": expires_at, "now": base}

    if before_apply and "before_apply" in types:
        hits["before_apply"] = {"requested": True}

    reasons = tuple(reason for reason in RECHECK_REASON_ORDER if reason in hits)
    for reason in RECHECK_REASON_ORDER:
        if reason in hits:
            details[reason] = hits[reason]
    return RecheckDue(
        due=bool(reasons),
        reasons=reasons,
        conditions=tuple(cond["type"] for cond in conditions),
        expires_at=expires_at,
        details=details,
    )


def evaluate_recheck(
    proposal: Mapping[str, Any],
    *,
    superseded_by: Any = None,
    now: float | None = None,
    current_versions: Mapping[str, Any] | None = None,
    current_digests: Mapping[str, Any] | None = None,
    before_apply: bool = False,
) -> RecheckOutcome:
    """复查结论（纯函数）· Verdict: ``still_valid`` | ``stale`` | ``superseded``.

    - 已被新提案取代（``superseded_by`` 给了，或自身 ``status == "superseded"``）
      ⇒ ``superseded``（最高优先：取代了就不用再谈有效与否）；
    - 否则 :func:`recheck_due` 到期 ⇒ ``stale``；**provisional 且只到期**
      ⇒ ``expires=True``（没有新证据 ⇒ 落 ``expired``，§十二）；
    - 否则 ⇒ ``still_valid``。
    """
    if not isinstance(proposal, Mapping):
        raise ValueError("proposal must be a mapping")  # noqa: TRY004
    status = str(proposal.get("status") or "")
    verification = str(proposal.get("verification") or "provisional")
    replacement: int | None = None
    if superseded_by is not None:
        try:
            replacement = int(superseded_by)
        except (TypeError, ValueError):
            replacement = None
    due = recheck_due(
        proposal,
        now=now,
        current_versions=current_versions,
        current_digests=current_digests,
        before_apply=before_apply,
    )
    if replacement is not None or status == "superseded":
        return RecheckOutcome(
            result="superseded",
            reasons=(),
            due=due,
            verification=verification,
            superseded_by=replacement,
            expires=False,
        )
    if not due.due:
        return RecheckOutcome(
            result="still_valid",
            reasons=(),
            due=due,
            verification=verification,
            superseded_by=None,
            expires=False,
        )
    expires = verification == "provisional" and set(due.reasons) <= {"expires_at"}
    return RecheckOutcome(
        result="stale",
        reasons=due.reasons,
        due=due,
        verification=verification,
        superseded_by=None,
        expires=expires,
    )


def recheck(
    profile_id: Any,
    proposal_id: Any,
    *,
    now: float | None = None,
    current_versions: Mapping[str, Any] | None = None,
    current_digests: Mapping[str, Any] | None = None,
    before_apply: bool = False,
    actor: str = "",
    note: str = "",
    db_path: str = "",
) -> dict[str, Any]:
    """按 ``recheck_condition`` 复查一条已落库提案，并追加 ``rechecked`` 事件（§9.5）.

    - 有新提案的 ``supersedes_id`` 指向它 ⇒ ``result=superseded``（并把旧提案标
      ``superseded``，替代链保留）；
    - provisional 且只 TTL 到期、没有新证据 ⇒ ``result=stale`` + 落 ``expired``（状态改
      ``expired``）；
    - 其余到期 ⇒ ``result=stale``（状态不动，等重验 / 新证据）；
    - 未到期 ⇒ ``result=still_valid``。

    返回 ``{"proposal_id", "result", "reasons", "due", "expired", "superseded_by",
    "status", "rechecked_at"}``。

    Raises:
        ProfileScopeError: ``profile_id`` 为空。
        LookupError: 提案不存在或不属于该 profile。
    """
    pid = clean_profile_id(profile_id)
    if not pid:
        raise ProfileScopeError("profile_id is required for a recheck")
    proposal = get_proposal(pid, proposal_id, db_path=db_path)
    if proposal is None:
        raise LookupError(f"learning proposal not found: {proposal_id}")
    ident = int(proposal["id"])
    replacement: int | None = None
    for row in list_proposals(pid, limit=500, db_path=db_path):
        if int(row.get("id") or 0) == ident:
            continue
        if row.get("supersedes_id") == ident:
            other = int(row["id"])
            replacement = other if replacement is None else min(replacement, other)
    ts = time.time() if now is None else float(now)
    outcome = evaluate_recheck(
        proposal,
        superseded_by=replacement,
        now=ts,
        current_versions=current_versions,
        current_digests=current_digests,
        before_apply=before_apply,
    )
    append_event(
        pid,
        ident,
        "rechecked",
        actor=actor,
        payload={
            "result": outcome.result,
            "reasons": list(outcome.reasons),
            "due": outcome.due.due,
            "expires_at": outcome.due.expires_at,
            "superseded_by": replacement,
            "note": _clip(note, LIMIT_REF),
            "before_apply": bool(before_apply),
        },
        created_at=ts,
        db_path=db_path,
    )
    status = str(proposal.get("status") or "")
    if outcome.result == "superseded":
        if status not in ("superseded", "expired"):
            updated = mark_superseded(
                pid,
                ident,
                superseded_by=replacement,
                actor=actor,
                note=note,
                created_at=ts,
                db_path=db_path,
            )
            status = str(updated.get("status") or "")
    elif outcome.expires and status != "expired":
        updated = expire_proposal(
            pid,
            ident,
            reason="expires_at",
            actor=actor,
            note=note,
            created_at=ts,
            db_path=db_path,
        )
        status = str(updated.get("status") or "")
    return {
        "proposal_id": ident,
        "result": outcome.result,
        "reasons": list(outcome.reasons),
        "due": outcome.due.due,
        "expired": outcome.expires,
        "superseded_by": outcome.superseded_by,
        "status": status,
        "rechecked_at": ts,
    }

