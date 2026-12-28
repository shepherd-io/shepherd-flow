"""证据化学习决策的接线 · Evidence-based learning review wiring (#134 · M5).

设计 · Design: ``docs/design/learning-review-evidence.md`` §9.3 / §9.4 / §9.5 / §十一 M5。

把 M1–M4 的零件接上真实数据面（**只读采集 → 门槛 → 提案 → 收件箱**，不自动写任何长期资产）：

  - :func:`load_settings` —— 读 §9.3 五键（单一真源 ``config_loader.DEFAULT_CONFIG``，
    每次现读 ⇒ 开关 / 阈值 **live** 生效）
  - :func:`collect_signals` —— 读本 profile 的确定性信号（**只读**、**只本 profile**、
    **不落原文**：证据只带引用 + 摘要，会话只带 ``session_digest``）
  - :func:`run_evidence_step` —— 一轮 Step 2.7：观测入库 → :func:`evidence_review.review`
    → 落 ``learning_proposals`` → Top N 进 ``review_insight_inbox``（``kind='suggestion'``，
    ≤300 字）→ 到期复查扫描
  - :func:`record_review_agent_proposal` —— 审查智能体 opt-in：把「本来要直接写记忆 / 技能
    的发现」改为**先产提案**（``source='review_agent'``）

关掉开关（缺省）⇒ :func:`run_evidence_step` **一步不跑、不读额外数据**（返回
``{"enabled": False}``）。本模块不自行吞异常：调用方是旁路 ``try``（失败只留痕，
绝不影响复盘主链路，§9.5 旁路纪律）。
"""

from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, Sequence

from ..paths import (
    get_data_dir,
    get_flow_db_path,
    get_memory_db_path,
    get_runtime_db_path,
)
from . import evidence_review as er
from . import proposal_store as ps
from .evidence_signals import evidence_anchor_digest, observe_signal
from .profile_scope import ProfileScopeError, clean_profile_id
from .skill_candidates import session_digest

logger = logging.getLogger(__name__)

__all__ = [
    "EvidenceSettings",
    "collect_signals",
    "evidence_enabled",
    "load_settings",
    "record_review_agent_proposal",
    "run_evidence_step",
]

# ── 配置五键路径（§9.3 · 单一真源 DEFAULT_CONFIG）────────────────────────
EVIDENCE_ENABLED_KEY = "deployment.learning_review.evidence.enabled"
EVIDENCE_MAX_SUGGESTIONS_KEY = (
    "deployment.learning_review.evidence.max_suggestions_per_tick"
)
EVIDENCE_MIN_OBSERVATIONS_KEY = (
    "deployment.learning_review.evidence.min_observations"
)
EVIDENCE_PROVISIONAL_TTL_KEY = (
    "deployment.learning_review.evidence.provisional_ttl_days"
)
EVIDENCE_RECHECK_DEFAULT_KEY = (
    "deployment.learning_review.evidence.recheck_default_days"
)

#: 一轮的硬上限（有界读取：每来源最多几行 / 最多几个信号项 / 复查扫几条）
MAX_ROWS_PER_SOURCE = 200
MAX_VISIBLE_ROWS = 500
MAX_SIGNAL_ITEMS = 50
RECHECK_SWEEP_LIMIT = 200

#: 候选池倍数：``max_suggestions_per_tick * 这个倍数``（已提过的候选不占 Top N 名额）
CANDIDATE_POOL_FACTOR = 4

#: 收件箱建议文本上限（``review_insight_inbox.FIELD_LIMIT = 300``，留余量）
SUGGESTION_TEXT_LIMIT = 280

#: 复查扫描的状态集合（已终态的不再复查：rejected / expired / superseded / decided）
RECHECK_STATUSES: tuple[str, ...] = ("proposed", "accepted", "edited", "deferred")

#: 审批记录里的发起方前缀（``approval_requests.requester`` = ``agent:<profile>``）
_APPROVAL_REQUESTER_PREFIX = "agent:"

#: 来源标注（写进提案 ``source_ref`` 的稳定前缀，不含会话原文）
ACTOR = "evidence_wiring"


# ═══════════════════════════════════════════════════════════════
# 配置（§9.3 · 五键 · 每次现读 ⇒ live）
# ═══════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class EvidenceSettings:
    """§9.3 五键的生效值 · Effective values of the five evidence keys."""

    enabled: bool = False
    max_suggestions_per_tick: int = 3
    min_observations: int = 2
    provisional_ttl_days: int = 30
    recheck_default_days: int = 30


def _as_min_one(value: Any, default: int) -> int:
    """正整数（下限 1）· Positive int, floor 1 (never a zero threshold)."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number >= 1 else 1


def load_settings(profile_id: str = "", *, base_dir: str | None = None) -> EvidenceSettings:
    """读 §9.3 五键（**每次现读** · live；默认值来自 DEFAULT_CONFIG）.

    Raises:
        ValueError: 键未在 DEFAULT_CONFIG 声明（拼错的键名不静默回退）。
    """
    from ..config_loader import load_config_value, load_feature_flag

    agent = (profile_id or "").strip()
    defaults = EvidenceSettings()
    enabled = load_feature_flag(EVIDENCE_ENABLED_KEY, agent=agent, base_dir=base_dir)
    return EvidenceSettings(
        enabled=bool(enabled),
        max_suggestions_per_tick=_as_min_one(
            load_config_value(
                EVIDENCE_MAX_SUGGESTIONS_KEY, agent=agent, base_dir=base_dir
            ),
            defaults.max_suggestions_per_tick,
        ),
        min_observations=_as_min_one(
            load_config_value(
                EVIDENCE_MIN_OBSERVATIONS_KEY, agent=agent, base_dir=base_dir
            ),
            defaults.min_observations,
        ),
        provisional_ttl_days=_as_min_one(
            load_config_value(
                EVIDENCE_PROVISIONAL_TTL_KEY, agent=agent, base_dir=base_dir
            ),
            defaults.provisional_ttl_days,
        ),
        recheck_default_days=_as_min_one(
            load_config_value(
                EVIDENCE_RECHECK_DEFAULT_KEY, agent=agent, base_dir=base_dir
            ),
            defaults.recheck_default_days,
        ),
    )


def evidence_enabled(profile_id: str = "", *, base_dir: str | None = None) -> bool:
    """开关（每次现读 · live）。读不到 ⇒ ``False``（fail closed，不猜）."""
    try:
        from ..config_loader import load_feature_flag

        return bool(
            load_feature_flag(
                EVIDENCE_ENABLED_KEY, agent=(profile_id or "").strip(), base_dir=base_dir
            )
        )
    except Exception as exc:  # noqa: BLE001 - 开关读不到 = 关（不猜）
        logger.debug("evidence_wiring: flag read failed (treated as off): %s", exc)
        return False


# ═══════════════════════════════════════════════════════════════
# 小工具：摘要 / 时间 / 只读连接
# ═══════════════════════════════════════════════════════════════


def _digest_hex(text: str, size: int = 16) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()[:size]


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _parse_ts(value: Any) -> Optional[float]:
    """时间戳归一化（epoch / ISO8601 / ``YYYY-MM-DD HH:MM:SS``）· Parsed epoch."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _since_epoch(since: Any) -> Optional[float]:
    """``since`` 归一化为 epoch 秒（``datetime`` / epoch / ISO / ``None``）."""
    if since is None:
        return None
    if isinstance(since, datetime):
        return since.timestamp()
    return _parse_ts(since)


def _ro_connect(path: str) -> Optional[sqlite3.Connection]:
    """只读连接（**绝不建库**：文件不存在 / 打不开 ⇒ ``None``）."""
    if not path:
        return None
    full = os.path.expanduser(path)
    if not os.path.isfile(full):
        return None
    try:
        conn = sqlite3.connect(f"file:{full}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return None
    conn.row_factory = sqlite3.Row
    return conn


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def _audit_db_path() -> str:
    """审批/工具审计库路径（``SHEPHERD_AUDIT_DB_PATH`` > 数据目录/audit.db）."""
    override = os.environ.get("SHEPHERD_AUDIT_DB_PATH")
    if override:
        return override
    return os.path.join(get_data_dir(), "audit.db")


def _approval_db_path() -> str:
    """审批请求库路径（与 flow.db 同一文件，单一出口）."""
    return get_flow_db_path()


# ═══════════════════════════════════════════════════════════════
# 信号采集（只读 · 只本 profile · 无原文）
# ═══════════════════════════════════════════════════════════════
#
# 每个信号项（dict）→ 一次 ``observe_signal`` 记账（按 ``session_digest`` 幂等）
# + 一条 ``evidence_review.review`` 的输入信号：
#
#   {"signal_kind", "subject_kind", "subject_key", "subject_ref",
#    "session_digests": [..], "evidence_anchor", "evidence_digest",
#    "claim_text", "evidence": [ref..], "destination", "rationale", "source_ref"}


def _memory_signals(
    profile_id: str,
    *,
    memory_db_path: str,
    since_ts: Optional[float],
    now_ts: float,
) -> list[dict[str, Any]]:
    """记忆表信号：矛盾标记 ⇒ ``contradictory_guidance``；已被取代 ⇒ ``obsolete_assumption``."""
    conn = _ro_connect(memory_db_path)
    if conn is None:
        return []
    out: list[dict[str, Any]] = []
    try:
        if not _has_table(conn, "memories"):
            return []
        rows = conn.execute(
            "SELECT id, agent_profile, scope, predicate, object, status,"
            " contradiction_flag, superseded_by, updated_at"
            " FROM memories WHERE agent_profile = ?"
            " AND (contradiction_flag = 1 OR superseded_by IS NOT NULL)"
            " ORDER BY id DESC LIMIT ?",
            (profile_id, MAX_ROWS_PER_SOURCE),
        ).fetchall()
    except sqlite3.Error as exc:
        logger.debug("evidence_wiring: memories read failed: %s", exc)
        return []
    finally:
        conn.close()

    for row in rows:
        updated = _parse_ts(row["updated_at"])
        if since_ts is not None and updated is not None and updated < since_ts:
            continue
        ident = str(row["id"]).strip()
        predicate = str(row["predicate"] or "").strip()[:80] or "-"
        status = str(row["status"] or "").strip().lower() or "active"
        ref_digest = _digest_hex(f"memory|{ident}|{predicate}|{status}|{row['updated_at']}")
        # ``observed_at`` = 证据本身的时间（memory.updated_at），**不是**本轮 now ——
        # 否则同一份证据每轮 observed_at 都变 ⇒ 证据摘要变 ⇒ 指纹变 ⇒ 每 tick 重提。
        observed_at = updated if updated is not None else now_ts
        evidence = [
            {
                "kind": "memory",
                "ref": f"memories.id={ident} predicate={predicate}",
                "result": "supports",
                "authoritative": True,
                "observed_at": _iso(observed_at),
                "digest": ref_digest,
            }
        ]
        sess = session_digest(f"memory:{ident}", profile_id)
        if bool(row["contradiction_flag"]):
            kind = "contradictory_guidance"
            claim = (
                f"记忆 memory:{ident}（predicate: {predicate}）存在互相矛盾的记录，"
                "需要核对并归并"
            )
            anchor = evidence_anchor_digest("memory-contradiction", ident, predicate)
        else:
            kind = "obsolete_assumption"
            claim = (
                f"记忆 memory:{ident}（predicate: {predicate}）已被取代，"
                "基于它的旧做法可能已过时"
            )
            anchor = evidence_anchor_digest("memory-superseded", ident, predicate)
        out.append(
            {
                "signal_kind": kind,
                "subject_kind": "memory",
                "subject_key": ident,
                "subject_ref": er.memory_ref(ident),
                "session_digests": [sess],
                "evidence_anchor": anchor,
                "evidence_digest": ref_digest,
                "claim_text": claim,
                "evidence": evidence,
                "destination": "memory",
                "rationale": "记忆矛盾 / 过时 —— 归属 memory（先核对再改）",
                "source_ref": f"memories.id={ident}",
            }
        )
    return out


def _approval_signals(
    profile_id: str,
    *,
    approval_db_path: str,
    since_ts: Optional[float],
    now_ts: float,
) -> list[dict[str, Any]]:
    """审批记录信号：被拒 ⇒ ``high_impact_incident``；超时 ⇒ ``repeated_failure``."""
    conn = _ro_connect(approval_db_path)
    if conn is None:
        return []
    try:
        if not _has_table(conn, "approval_requests"):
            return []
        rows = conn.execute(
            "SELECT id, action, status, created_at, resolved_at"
            " FROM approval_requests"
            " WHERE requester = ? AND status IN ('rejected', 'timeout')"
            " ORDER BY id DESC LIMIT ?",
            (_APPROVAL_REQUESTER_PREFIX + profile_id, MAX_ROWS_PER_SOURCE),
        ).fetchall()
    except sqlite3.Error as exc:
        logger.debug("evidence_wiring: approval_requests read failed: %s", exc)
        return []
    finally:
        conn.close()

    grouped: dict[tuple[str, str], list[sqlite3.Row]] = {}
    for row in rows:
        ts = _parse_ts(row["resolved_at"]) or _parse_ts(row["created_at"])
        if since_ts is not None and ts is not None and ts < since_ts:
            continue
        action = str(row["action"] or "").strip() or "unknown"
        status = str(row["status"] or "").strip().lower()
        grouped.setdefault((action, status), []).append(row)

    out: list[dict[str, Any]] = []
    for (action, status), group in sorted(grouped.items()):
        ids = sorted(str(item["id"]) for item in group)
        # 证据时间 = 该组最新一条记录的时间（稳定 ⇒ 同证据同指纹）
        group_ts = max(
            (
                _parse_ts(item["resolved_at"]) or _parse_ts(item["created_at"]) or now_ts
                for item in group
            ),
            default=now_ts,
        )
        if status == "rejected":
            kind = "high_impact_incident"
            claim = f"审批动作 {action} 近期被拒绝，说明该类操作容易越权或该先做检查"
            anchor = evidence_anchor_digest("approval-rejected", action)
            rationale = "审批被拒 —— 孤立高代价失败；先给确定性检查建议"
        else:
            kind = "repeated_failure"
            claim = f"审批动作 {action} 近期反复超时未获批，流程可能缺少前置检查"
            anchor = evidence_anchor_digest("approval-timeout", action)
            rationale = "审批超时反复出现 —— 重复失败；先给确定性检查建议"
        digest = _digest_hex(f"approval|{action}|{status}|{'|'.join(ids)}")
        out.append(
            {
                "signal_kind": kind,
                "subject_kind": "approval",
                "subject_key": action,
                "subject_ref": action,
                "session_digests": [
                    session_digest(f"approval:{ident}", profile_id) for ident in ids
                ],
                "evidence_anchor": anchor,
                "evidence_digest": digest,
                "claim_text": claim,
                "evidence": [
                    {
                        "kind": "db",
                        "ref": f"approval_requests action={action} status={status}",
                        "result": "supports",
                        "authoritative": True,
                        "observed_at": _iso(group_ts),
                        "digest": digest,
                    }
                ],
                "destination": "check",
                "rationale": rationale,
                "source_ref": f"approval_requests action={action}",
            }
        )
    return out


def _tool_failure_signals(
    profile_id: str,
    *,
    audit_db_path: str,
    runtime_db_path: str,
    since_ts: Optional[float],
    now_ts: float,
) -> list[dict[str, Any]]:
    """工具审计信号：本 profile 会话里失败的工具调用（按 工具 + 错误类别 归并）."""
    rt = _ro_connect(runtime_db_path)
    if rt is None:
        return []
    try:
        if not _has_table(rt, "sessions"):
            return []
        session_ids = [
            str(row["id"])
            for row in rt.execute(
                "SELECT id FROM sessions WHERE profile_id = ? LIMIT ?",
                (profile_id, MAX_VISIBLE_ROWS),
            ).fetchall()
            if str(row["id"] or "").strip()
        ]
    except sqlite3.Error as exc:
        logger.debug("evidence_wiring: sessions read failed: %s", exc)
        return []
    finally:
        rt.close()
    if not session_ids:
        return []

    audit = _ro_connect(audit_db_path)
    if audit is None:
        return []
    try:
        if not _has_table(audit, "tool_audit"):
            return []
        placeholders = ",".join("?" for _ in session_ids)
        params: list[Any] = list(session_ids)
        sql = (
            "SELECT id, session_id, tool_name, error_msg, created_at FROM tool_audit"
            " WHERE session_id IN (" + placeholders + ")"
            " AND error_msg IS NOT NULL AND error_msg != ''"
        )
        if since_ts is not None:
            sql += " AND created_at >= ?"
            params.append(since_ts)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(MAX_ROWS_PER_SOURCE)
        rows = audit.execute(sql, params).fetchall()
    except sqlite3.Error as exc:
        logger.debug("evidence_wiring: tool_audit read failed: %s", exc)
        return []
    finally:
        audit.close()

    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        tool = str(row["tool_name"] or "").strip() or "unknown"
        # 错误类别 = 错误原文的摘要（不落原文，只落类别）
        error_class = _digest_hex(str(row["error_msg"] or ""), 8)
        key = (tool, error_class)
        slot = grouped.setdefault(
            key, {"sessions": set(), "ids": [], "last_ts": None}
        )
        sess_id = str(row["session_id"] or "").strip()
        if sess_id:
            slot["sessions"].add(session_digest(sess_id, profile_id))
        slot["ids"].append(str(row["id"]))
        ts = _parse_ts(row["created_at"])
        if ts is not None and (slot["last_ts"] is None or ts > slot["last_ts"]):
            slot["last_ts"] = ts

    out: list[dict[str, Any]] = []
    for (tool, error_class), slot in sorted(grouped.items()):
        anchor = evidence_anchor_digest("tool-failure", tool, error_class)
        digest = _digest_hex(f"tool|{tool}|{error_class}")
        out.append(
            {
                "signal_kind": "repeated_failure",
                "subject_kind": "tool",
                "subject_key": tool,
                "subject_ref": tool,
                "session_digests": sorted(slot["sessions"]),
                "evidence_anchor": anchor,
                "evidence_digest": digest,
                "claim_text": (
                    f"工具 {tool} 在独立会话中重复失败（错误类别 {error_class}），"
                    "需要一条确定性检查兜底"
                ),
                "evidence": [
                    {
                        "kind": "db",
                        "ref": f"tool_audit tool={tool} error_class={error_class}",
                        "result": "supports",
                        "authoritative": True,
                        "observed_at": _iso(slot["last_ts"] or now_ts),
                        "digest": digest,
                    }
                ],
                "destination": "check",
                "rationale": "同一工具 + 错误类别在多个会话重复失败 —— 归属 check（优先项）",
                "source_ref": f"tool_audit tool={tool}",
            }
        )
    return out


def collect_signals(
    profile_id: Any,
    *,
    since: Any = None,
    now: float | None = None,
    memory_db_path: str = "",
    runtime_db_path: str = "",
    audit_db_path: str = "",
    flow_db_path: str = "",
    limit: int = MAX_SIGNAL_ITEMS,
) -> list[dict[str, Any]]:
    """读本 profile 的确定性信号（**只读**；不建库、不建表、不写）.

    来源（§3.3，全部已按本 profile 限定）：

      - ``memories``：``contradiction_flag = 1`` ⇒ ``contradictory_guidance``；
        ``superseded_by IS NOT NULL`` ⇒ ``obsolete_assumption``
      - ``approval_requests``（requester = ``agent:<profile>``）：被拒 ⇒
        ``high_impact_incident``；超时 ⇒ ``repeated_failure``
      - ``tool_audit``（只本 profile 的会话）：按 工具 + 错误类别归并 ⇒ ``repeated_failure``

    Args:
        profile_id: 必填（空 ⇒ :class:`ProfileScopeError`）。
        since: 窗口下界（``datetime`` / epoch / ISO / ``None`` = 不限）。
        now: 时间戳（测试注入）。
        memory_db_path / runtime_db_path / audit_db_path / flow_db_path:
            覆盖库路径（缺省走 ``paths`` 出口）。
        limit: 最多返回几个信号项（有界）。

    Raises:
        ProfileScopeError: ``profile_id`` 为空。
    """
    pid = clean_profile_id(profile_id)
    if not pid:
        raise ProfileScopeError("profile_id is required to collect evidence signals")
    now_ts = time.time() if now is None else float(now)
    since_ts = _since_epoch(since)

    mem_path = memory_db_path or get_memory_db_path()
    rt_path = runtime_db_path or get_runtime_db_path()
    audit_path = audit_db_path or _audit_db_path()
    flow_path = flow_db_path or _approval_db_path()

    items: list[dict[str, Any]] = []
    items.extend(
        _memory_signals(pid, memory_db_path=mem_path, since_ts=since_ts, now_ts=now_ts)
    )
    items.extend(
        _approval_signals(pid, approval_db_path=flow_path, since_ts=since_ts, now_ts=now_ts)
    )
    items.extend(
        _tool_failure_signals(
            pid,
            audit_db_path=audit_path,
            runtime_db_path=rt_path,
            since_ts=since_ts,
            now_ts=now_ts,
        )
    )
    if limit and len(items) > max(0, int(limit)):
        items = items[: max(0, int(limit))]
    return items


# ═══════════════════════════════════════════════════════════════
# 可见材料索引（M3 compare 的输入）
# ═══════════════════════════════════════════════════════════════


def _visible_index(profile_id: str, memory_db_path: str) -> er.VisibleIndex:
    """本 profile 的可见材料快照（只本 profile 记忆；技能 / KB / task 未接入 ⇒ 不搜）."""
    conn = _ro_connect(memory_db_path)
    rows: list[dict[str, Any]] = []
    if conn is not None:
        try:
            if _has_table(conn, "memories"):
                rows = [
                    dict(row)
                    for row in conn.execute(
                        "SELECT id, agent_profile, scope, predicate, object, status"
                        " FROM memories WHERE agent_profile = ?"
                        " ORDER BY id DESC LIMIT ?",
                        (profile_id, MAX_VISIBLE_ROWS),
                    ).fetchall()
                ]
        except sqlite3.Error as exc:
            logger.debug("evidence_wiring: visible memories read failed: %s", exc)
        finally:
            conn.close()
    return er.make_visible_index(profile_id, memories=rows)


# ═══════════════════════════════════════════════════════════════
# 收件箱建议文本（≤300 字：提案短标识 + 归属 + rationale）
# ═══════════════════════════════════════════════════════════════


def _locale(lang: str | None = None):
    from ..locales import LocaleManager

    return LocaleManager(lang)


def suggestion_text(proposal: Mapping[str, Any], *, lang: str | None = None) -> str:
    """一条提案的收件箱建议文本（``kind='suggestion'`` 的 ``text``，≤300 字）."""
    raw_id = proposal.get("id")
    ident = "?" if raw_id is None else str(raw_id)
    text = _locale(lang).t(
        "learning.proposal_suggestion",
        id=ident,
        destination=str(proposal.get("destination") or "-"),
        claim=str(proposal.get("claim_text") or ""),
        rationale=str(proposal.get("rationale") or ""),
    )
    text = " ".join(text.split())
    return text[:SUGGESTION_TEXT_LIMIT]


# ═══════════════════════════════════════════════════════════════
# Step 2.7 · 一轮证据化学习决策
# ═══════════════════════════════════════════════════════════════

#: 候选 dict → ``proposal_store.create_proposal`` 的字段（其余只在内存里，不进库）
_CANDIDATE_FIELDS: tuple[str, ...] = (
    "source",
    "source_ref",
    "project_id",
    "signal_kind",
    "claim_kind",
    "claim_text",
    "expected_change",
    "verification",
    "destination",
    "action",
    "target_ref",
    "target_refs",
    "evidence",
    "counterexamples",
    "versions",
    "recheck_condition",
    "rationale",
    "proposed_change",
    "value_score",
    "value",
    "risk",
    "requires_approval",
    "requested_scope",
    "claim_fingerprint",
    "evidence_digest",
)


def _observe_and_count(
    profile_id: str,
    items: Sequence[Mapping[str, Any]],
    *,
    memory_db_path: str,
    now_ts: float,
    min_observations: int,
) -> tuple[list[dict[str, Any]], int, int]:
    """逐项记观测（按 ``session_digest`` 幂等）→ 返回 (信号输入, 新观测数, eligible 数)."""
    signals: list[dict[str, Any]] = []
    new_observations = 0
    eligible = 0
    for item in items:
        count = 0
        for sess in item.get("session_digests") or ():
            record = observe_signal(
                profile_id,
                signal_kind=item["signal_kind"],
                subject_kind=item["subject_kind"],
                subject_key=item["subject_key"],
                session_digest=sess,
                evidence_anchor=item["evidence_anchor"],
                evidence_digest=item.get("evidence_digest", ""),
                subject_ref=item.get("subject_ref", ""),
                observed_at=now_ts,
                persist=True,
                min_observations=min_observations,
                db_path=memory_db_path,
            )
            if record.is_new:
                new_observations += 1
            count = max(count, record.count)
        if count >= 1:
            eligible += 1
        signals.append(
            {
                "signal_kind": item["signal_kind"],
                "observations": count,
                "subject_kind": item["subject_kind"],
                "subject_key": item["subject_key"],
                "destination": item.get("destination", ""),
                "source_ref": item.get("source_ref", ""),
                "claims": [
                    {
                        "claim_kind": "behavioral",
                        "text": item["claim_text"],
                        "evidence": list(item.get("evidence") or []),
                        "rationale": item.get("rationale", ""),
                    }
                ],
            }
        )
    return signals, new_observations, eligible


def _persist_candidates(
    profile_id: str,
    candidates: Sequence[Mapping[str, Any]],
    *,
    memory_db_path: str,
    now_ts: float,
    limit: int,
) -> tuple[list[dict[str, Any]], int]:
    """落库候选（按排序取前 ``limit`` 条**新建**提案）→ (新建的提案行, 被抑制条数).

    已提过的（同指纹 ⇒ ``create_proposal`` 抑制，只追加 ``suppressed`` 事件）**不占**
    本 tick 的 Top N 名额 —— 名额留给后面还没提过的候选；否则第一名永远占着名额，
    后面的信号永远轮不到（实测：N=1 时余下信号被卡死）。
    """
    created: list[dict[str, Any]] = []
    suppressed = 0
    cap = max(0, int(limit))
    for cand in candidates:
        if len(created) >= cap:
            break
        kwargs = {key: cand[key] for key in _CANDIDATE_FIELDS if key in cand}
        result = ps.create_proposal(
            profile_id,
            **kwargs,
            created_at=now_ts,
            actor=ACTOR,
            db_path=memory_db_path,
        )
        if result.created:
            row = ps.get_proposal(profile_id, result.proposal_id, db_path=memory_db_path)
            if row is not None:
                created.append(row)
        else:
            suppressed += 1
    return created, suppressed


def _recheck_sweep(
    profile_id: str,
    *,
    memory_db_path: str,
    now_ts: float,
) -> dict[str, int]:
    """到期复查扫描：命中 ``recheck_due`` 的旧提案走 ``recheck``（§9.5 ①）."""
    counts = {"rechecks": 0, "expired": 0, "superseded": 0, "stale": 0}
    for proposal in ps.list_proposals(
        profile_id, limit=RECHECK_SWEEP_LIMIT, db_path=memory_db_path
    ):
        if str(proposal.get("status") or "") not in RECHECK_STATUSES:
            continue
        due = er.recheck_due(proposal, now=now_ts)
        if not due.due:
            continue
        outcome = er.recheck(
            profile_id,
            int(proposal["id"]),
            now=now_ts,
            actor=ACTOR,
            db_path=memory_db_path,
        )
        counts["rechecks"] += 1
        if outcome.get("expired"):
            counts["expired"] += 1
        if outcome.get("result") == "superseded":
            counts["superseded"] += 1
        elif outcome.get("result") == "stale":
            counts["stale"] += 1
    return counts


def run_evidence_step(
    profile_id: Any,
    *,
    since: Any = None,
    now: float | None = None,
    memory_db_path: str = "",
    runtime_db_path: str = "",
    audit_db_path: str = "",
    flow_db_path: str = "",
    inbox_db_path: str = "",
    base_dir: str | None = None,
    lang: str | None = None,
) -> dict[str, Any]:
    """Step 2.7 —— 一轮证据化学习决策（opt-in；关 ⇒ 一步不跑）.

    流程（§9.5）：
      ① 读本轮信号（:func:`collect_signals`）+ 到期复查扫描
      ② 观测入库（``learning_signal_observations``，按 session 幂等）
      ③ :func:`evidence_review.review`（门槛 → 验证 → 评分 → 可见材料比较 → Top N）
      ④ 逐条 :func:`proposal_store.create_proposal`（同指纹 ⇒ 抑制，不新建）
      ⑤ Top N 新建提案 → ``review_insight_inbox``（``kind='suggestion'``，≤300 字）
         → 记 ``retrieved`` 事件（提案进了收件箱）

    Args:
        profile_id: 必填（空 ⇒ :class:`ProfileScopeError`）。
        since: 本轮窗口下界（``datetime`` / epoch / ISO / ``None``）。
        now: 时间戳（测试注入）。
        memory_db_path / runtime_db_path / audit_db_path / flow_db_path / inbox_db_path:
            覆盖库路径。
        base_dir: 覆盖配置根（测试隔离）。
        lang: ``locales`` 语言（缺省 ``SHEPHERD_LANGUAGE`` / ``en``）。

    Returns:
        ``{"enabled": bool, "quiet": bool, ...计数}``。开关关 ⇒ ``{"enabled": False}``
        （不读库、不写库、不建表）。

    Raises:
        ProfileScopeError: ``profile_id`` 为空。
    """
    pid = clean_profile_id(profile_id)
    if not pid:
        raise ProfileScopeError("profile_id is required for the evidence step")
    settings = load_settings(pid, base_dir=base_dir)
    if not settings.enabled:
        return {"enabled": False}

    from ..gateway import review_insight_inbox as ri

    now_ts = time.time() if now is None else float(now)
    mem_path = memory_db_path or get_memory_db_path()

    items = collect_signals(
        pid,
        since=since,
        now=now_ts,
        memory_db_path=mem_path,
        runtime_db_path=runtime_db_path,
        audit_db_path=audit_db_path,
        flow_db_path=flow_db_path,
    )
    ps.ensure_schema(mem_path)

    signals, new_observations, eligible = _observe_and_count(
        pid,
        items,
        memory_db_path=mem_path,
        now_ts=now_ts,
        min_observations=settings.min_observations,
    )

    created: list[dict[str, Any]] = []
    suppressed = 0
    counts_extra: dict[str, Any] = {}
    if signals:
        index = _visible_index(pid, mem_path)
        # 候选池 > Top N：已提过的候选（同指纹）不占本 tick 的 Top N 名额
        pool = min(
            MAX_SIGNAL_ITEMS,
            settings.max_suggestions_per_tick * CANDIDATE_POOL_FACTOR,
        )
        result = er.review(
            profile_id=pid,
            signals=signals,
            source="learning_review",
            min_observations=settings.min_observations,
            ttl_days=settings.provisional_ttl_days,
            max_suggestions=pool,
            now=now_ts,
            index=index,
        )
        counts_extra = dict(result.counts)
        created, suppressed = _persist_candidates(
            pid,
            result.proposals,
            memory_db_path=mem_path,
            now_ts=now_ts,
            limit=settings.max_suggestions_per_tick,
        )

    # Top N 进收件箱（review 已按 max_suggestions 截断 = Top N；只投**新建**提案）
    inbox_row = 0
    inbox_items = 0
    if created:
        batch = [
            {"kind": "suggestion", "text": suggestion_text(row, lang=lang)}
            for row in created
        ]
        inbox_row = int(
            ri.deliver(
                pid,
                batch,
                source=f"evidence:{int(now_ts)}",
                db_path=inbox_db_path or None,
                now=now_ts,
            )
            or 0
        )
        if inbox_row:
            for row in created:
                ps.mark_retrieved(
                    pid,
                    int(row["id"]),
                    actor=ACTOR,
                    channel="review_insight_inbox",
                    retrieved_at=now_ts,
                    db_path=mem_path,
                )
            inbox_items = len(batch)

    rechecks = _recheck_sweep(pid, memory_db_path=mem_path, now_ts=now_ts)

    return {
        "enabled": True,
        "quiet": not created,
        "signals": len(items),
        "eligible": eligible,
        "observations_new": new_observations,
        "proposals_created": len(created),
        "proposals_suppressed": suppressed,
        "inbox_items": inbox_items,
        "inbox_row": inbox_row,
        "rechecks": rechecks["rechecks"],
        "expired": rechecks["expired"],
        "superseded": rechecks["superseded"],
        "review_counts": counts_extra,
    }


# ═══════════════════════════════════════════════════════════════
# 审查智能体 opt-in（review_agent.py）：先产提案，不直接写
# ═══════════════════════════════════════════════════════════════

_MEMORY_ACTION_MAP = {"add": "create", "update": "update", "remove": "supersede"}
_SKILL_ACTION_MAP = {
    "create": "create",
    "patch": "update",
    "write_file": "update",
    "archive": "supersede",
}


def _session_observed_iso(session_id: str) -> str:
    """会话证据的观察时间：运行时库里该会话的 ``created_at``（同会话稳定）.

    查不到（无库 / 无表 / 无行 / 解析失败）⇒ ``""`` —— **不**回退到本轮 ``now``：
    否则同一会话里重复产同一条主张时 ``observed_at`` 每轮都变 ⇒ 证据摘要变 ⇒
    指纹变 ⇒ 抑制失效（同一提案反复入队）。
    """
    if not session_id:
        return ""
    try:
        conn = _ro_connect(get_runtime_db_path())
    except Exception:  # noqa: BLE001 - 读不到 = 没时间，不是错误
        return ""
    if conn is None:
        return ""
    try:
        if not _has_table(conn, "sessions"):
            return ""
        row = conn.execute(
            "SELECT created_at FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
    except Exception:  # noqa: BLE001
        return ""
    finally:
        conn.close()
    if row is None:
        return ""
    ts = _parse_ts(row[0])
    return _iso(ts) if ts is not None else ""


def record_review_agent_proposal(
    profile_id: Any,
    *,
    tool_name: str,
    arguments: Mapping[str, Any],
    session_id: str = "",
    now: float | None = None,
    db_path: str = "",
) -> dict[str, Any]:
    """审查智能体的发现 → **提案**（``source='review_agent'``；不写任何资产）.

    ``tool_name`` ∈ ``memory`` / ``skill_manage``（审查智能体注册表里本就只有这两个
    工具；evidence 开时换成「只记提案」的同名工具）。

    证据是**会话引用**（``kind='conversation'``，``authoritative=False``）⇒ 结论
    只能是 ``provisional`` / ``intent``（§4.4 / I2：摘要不是权威证据）。

    Returns:
        ``{"created": bool, "suppressed": bool, "proposal_id": int, "status": str}``.
    """
    pid = clean_profile_id(profile_id)
    if not pid:
        raise ProfileScopeError("profile_id is required to record a review proposal")
    args = dict(arguments or {})
    now_ts = time.time() if now is None else float(now)
    sess = session_digest(str(session_id or "review-agent"), pid)

    if tool_name == "memory":
        action_raw = str(args.get("action") or "add").strip().lower()
        target = str(args.get("target") or "memory").strip().lower()
        entry = str(args.get("entry") or args.get("old_text") or "").strip()
        claim_kind = "preference" if target == "user" else "behavioral"
        claim_text = f"审查发现值得记住的内容：{entry or '(未提供)'}"
        signal_kind = "correction"
        destination = "memory"
        action = _MEMORY_ACTION_MAP.get(action_raw, "create")
        proposed_change = entry
    elif tool_name == "skill_manage":
        action_raw = str(args.get("action") or "create").strip().lower()
        name = str(args.get("name") or "").strip() or "(unnamed)"
        content = str(args.get("content") or "").strip()
        claim_kind = "behavioral"
        claim_text = f"审查发现值得沉淀的技能 {name}：{content or '(仅登记操作)'}"
        signal_kind = "successful_method"
        destination = "skill"
        action = _SKILL_ACTION_MAP.get(action_raw, "create")
        proposed_change = content
    else:
        raise ValueError(f"unsupported review-agent tool: {tool_name!r}")

    claim_text = " ".join(claim_text.split())[:300]
    conversation_ref = {
        "kind": "conversation",
        "ref": f"session:{sess} review_agent:{tool_name}",
        "result": "supports",
        "authoritative": False,
        # ``observed_at`` 必须**同会话稳定**（否则每轮 now 都变 ⇒ 证据摘要变 ⇒
        # 指纹变 ⇒ 「同一主张不重复提」失效）。取运行时库里该会话的 ``created_at``；
        # 查不到就不写（空串），**绝不**回退到本轮 now。
        "observed_at": _session_observed_iso(str(session_id or "")),
        "digest": _digest_hex(f"{tool_name}|{action}|{claim_text}"),
    }
    try:
        ttl_days = load_settings(pid).provisional_ttl_days
    except Exception:  # noqa: BLE001 - 配置读不到 ⇒ 走内置缺省 TTL，不因配置问题丢提案
        ttl_days = EvidenceSettings().provisional_ttl_days
    reviewed = er.review_claim(
        er.Claim(claim_kind, claim_text, "review_agent"),
        evidence=[conversation_ref],
        now=now_ts,
        ttl_days=ttl_days,
    )
    evidence_list = [dict(item) for item in reviewed.evidence]
    value = er.default_value_dims(
        signal_kind=signal_kind,
        verification=reviewed.verification,
        destination=destination,
        authoritative_evidence=0,
    )
    scoring = er.score_value(value, verification=reviewed.verification)
    result = ps.create_proposal(
        pid,
        source="review_agent",
        source_ref=f"review_agent:{sess}",
        signal_kind=signal_kind,
        claim_kind=reviewed.claim_kind,
        claim_text=reviewed.claim_text,
        verification=reviewed.verification,
        destination=destination,
        action=action,
        evidence=evidence_list,
        counterexamples=[dict(item) for item in reviewed.counterexamples],
        versions=dict(reviewed.versions),
        recheck_condition=dict(reviewed.recheck_condition),
        rationale="review_agent · opt-in evidence mode（先建议，不直接写）",
        proposed_change=proposed_change[:500],
        value_score=scoring.score,
        value=scoring.to_dict(),
        requires_approval=False,
        requested_scope="private",
        claim_fingerprint=ps.claim_fingerprint_of(reviewed.claim_kind, reviewed.claim_text),
        evidence_digest=ps.evidence_digest_of(evidence_list),
        created_at=now_ts,
        actor=ACTOR,
        db_path=db_path,
    )
    return {
        "created": result.created,
        "suppressed": result.suppressed,
        "proposal_id": result.proposal_id,
        "status": result.status,
    }
