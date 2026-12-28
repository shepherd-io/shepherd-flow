"""学习提案存储 · Learning proposal store (#134 · M1).

``docs/design/learning-review-evidence.md`` §9.1 / §十一 M1 的存储层。三张表落在
``memory.db`` 的自愈 DDL（``CREATE TABLE IF NOT EXISTS``，只加不删）：

  - ``learning_signal_observations``  观测去重 —— 同一观测在同一独立会话只计一次
  - ``learning_proposals``            一条建议一行 —— ``fingerprint``（主张 + 证据）唯一
  - ``learning_proposal_events``      追加式事件 —— 只增不改（触发器兜底）

五条硬边界：

1. 🔴 **profile 必填**：空 ``profile_id`` 的写一律 :class:`ProfileScopeError`（拒绝），
   读返回空 / 0 / ``False``（fail closed）。跨 profile 读不到、也改不到。
2. 🔴 **同证据不重提**：``fingerprint = f(claim_fingerprint, evidence_digest)`` 唯一；
   同指纹再次出现 ⇒ 不新建行，只写一条 ``suppressed`` 事件。证据变了 ⇒ 新指纹 ⇒
   可重开，并把 ``supersedes_id`` 挂到同主张的旧提案上（旧行保留，不物理删除）。
3. 🔴 **事件只增不改**：``learning_proposal_events`` 上的 UPDATE / DELETE 被触发器拒绝。
4. 🔴 **只加不改**：本模块**不动** ``MEMORY_SCHEMA_MAX``、不改 ``flow.db`` schema、
   不新增迁移文件；也不需要 ``bootstrap_memory_db`` —— 与 ``skill_revisions`` /
   ``skill_promotions`` / ``skill_candidates`` 同款自愈建表。
5. 🔴 **不写长期资产、不落原文**：证据只存引用 + 摘要（JSON 列），不存会话正文；
   v1 只产提案与决策留痕，正式写入仍走既有通道。

Design: docs/design/learning-review-evidence.md
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .profile_scope import ProfileScopeError, clean_profile_id

logger = logging.getLogger(__name__)

# ── 闭集 · Closed sets（§3.1 / §4 / §6 / §7 / §8 / §9.1）────────────────

#: 六类信号（闭集）· The only six signal kinds.
SIGNAL_KINDS: tuple[str, ...] = (
    "correction",
    "repeated_failure",
    "high_impact_incident",
    "contradictory_guidance",
    "obsolete_assumption",
    "successful_method",
)

#: 观测主体（闭集）· The only subject kinds.
SUBJECT_KINDS: tuple[str, ...] = (
    "tool",
    "command",
    "path",
    "skill",
    "memory",
    "kb_doc",
    "issue",
    "approval",
    "version",
)

#: 提案来源（闭集）· The only proposal sources.
PROPOSAL_SOURCES: tuple[str, ...] = (
    "imprint",
    "skill_candidate",
    "learning_review",
    "review_agent",
    "owner",
)

#: 主张类别（闭集）· The only claim kinds.
CLAIM_KINDS: tuple[str, ...] = ("preference", "design_intent", "behavioral")

#: 验证结论（闭集）· The only verification verdicts.
VERIFICATION_VALUES: tuple[str, ...] = (
    "verified",
    "contradicted",
    "provisional",
    "intent",
)

#: 归属目的地（闭集）· The only destinations (check is the preferred one).
DESTINATIONS: tuple[str, ...] = (
    "check",
    "memory",
    "skill",
    "kb",
    "task_record",
    "none",
)

#: 六个动作（闭集）· The only six actions.
ACTIONS: tuple[str, ...] = (
    "create",
    "update",
    "merge",
    "reference",
    "supersede",
    "decline",
)

#: 提案状态（闭集）· The only proposal statuses.
PROPOSAL_STATUSES: tuple[str, ...] = (
    "proposed",
    "accepted",
    "edited",
    "rejected",
    "deferred",
    "superseded",
    "expired",
)

#: 事件类型（闭集，追加式）· The only event types.
EVENT_TYPES: tuple[str, ...] = (
    "proposed",
    "suppressed",
    "compared",
    "accepted",
    "edited",
    "rejected",
    "deferred",
    "applied",
    "outcome_recorded",
    "rechecked",
    "expired",
    "superseded",
)

#: 可见范围（闭集）· The only visibility scopes.
SCOPES: tuple[str, ...] = ("private", "project", "shared", "audit")

#: 决定 → 状态（接受 CLI 的 ``--accept`` 形态与状态名两种写法）· Decision aliases.
_DECISION_STATUS: dict[str, str] = {
    "accept": "accepted",
    "accepted": "accepted",
    "edit": "edited",
    "edited": "edited",
    "reject": "rejected",
    "rejected": "rejected",
    "defer": "deferred",
    "deferred": "deferred",
}

#: 字段上限（服务端截断，与 ``review_insight_inbox.FIELD_LIMIT`` 同风格）· Field caps.
LIMIT_CLAIM_TEXT = 300
LIMIT_EXPECTED_CHANGE = 500
LIMIT_RATIONALE = 500
LIMIT_PROPOSED_CHANGE = 500
LIMIT_REF = 300
LIMIT_ACTOR = 120
LIMIT_NOTE = 1000
LIMIT_PAYLOAD = 4000

# ── 自愈 DDL（只加不删）· Self-heal DDL (additive only) ────────────────

_SCHEMA = """
CREATE TABLE IF NOT EXISTS learning_signal_observations (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id       TEXT NOT NULL,
    observation_key  TEXT NOT NULL,
    signal_kind      TEXT NOT NULL,
    subject_kind     TEXT NOT NULL,
    subject_ref      TEXT NOT NULL DEFAULT '',
    session_digest   TEXT NOT NULL,
    evidence_digest  TEXT NOT NULL,
    first_seen_at    REAL NOT NULL,
    last_seen_at     REAL NOT NULL,
    UNIQUE(profile_id, observation_key, session_digest)
);

CREATE TABLE IF NOT EXISTS learning_proposals (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_id             TEXT NOT NULL,
    project_id             TEXT NOT NULL DEFAULT '',
    source                 TEXT NOT NULL,
    source_ref             TEXT NOT NULL DEFAULT '',
    signal_kind            TEXT NOT NULL,
    claim_kind             TEXT NOT NULL,
    claim_text             TEXT NOT NULL,
    expected_change        TEXT NOT NULL DEFAULT '',
    verification           TEXT NOT NULL,
    destination            TEXT NOT NULL,
    action                 TEXT NOT NULL,
    target_ref             TEXT NOT NULL DEFAULT '',
    target_refs_json       TEXT NOT NULL DEFAULT '[]',
    evidence_json          TEXT NOT NULL DEFAULT '[]',
    counterexamples_json   TEXT NOT NULL DEFAULT '[]',
    versions_json          TEXT NOT NULL DEFAULT '{}',
    recheck_condition_json TEXT NOT NULL DEFAULT '{}',
    rationale              TEXT NOT NULL DEFAULT '',
    proposed_change        TEXT NOT NULL DEFAULT '',
    value_score            REAL NOT NULL DEFAULT 0.0,
    value_json             TEXT NOT NULL DEFAULT '{}',
    risk                   TEXT NOT NULL DEFAULT 'low',
    requires_approval      INTEGER NOT NULL DEFAULT 0,
    requested_scope        TEXT NOT NULL DEFAULT 'private',
    claim_fingerprint      TEXT NOT NULL,
    evidence_digest        TEXT NOT NULL,
    fingerprint            TEXT NOT NULL,
    status                 TEXT NOT NULL DEFAULT 'proposed',
    supersedes_id          INTEGER DEFAULT NULL,
    created_at             REAL NOT NULL,
    updated_at             REAL NOT NULL,
    decided_at             REAL DEFAULT NULL,
    decided_by             TEXT NOT NULL DEFAULT '',
    decision_note          TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_learning_proposals_fp
    ON learning_proposals(profile_id, fingerprint);
CREATE INDEX IF NOT EXISTS idx_learning_proposals_profile_status
    ON learning_proposals(profile_id, status, updated_at);
CREATE INDEX IF NOT EXISTS idx_learning_proposals_claim
    ON learning_proposals(profile_id, claim_fingerprint, id);

CREATE TABLE IF NOT EXISTS learning_proposal_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id  INTEGER NOT NULL,
    profile_id   TEXT NOT NULL,
    event_type   TEXT NOT NULL,
    actor        TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_learning_proposal_events_profile
    ON learning_proposal_events(profile_id, proposal_id, id);
CREATE TRIGGER IF NOT EXISTS trg_learning_proposal_events_no_update
BEFORE UPDATE ON learning_proposal_events
BEGIN SELECT RAISE(ABORT, 'learning_proposal_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_learning_proposal_events_no_delete
BEFORE DELETE ON learning_proposal_events
BEGIN SELECT RAISE(ABORT, 'learning_proposal_events is append-only'); END;
"""


# ── 连接与自愈 · Connection & schema ───────────────────────────────────


def _default_db_path() -> str:
    try:
        from ..paths import get_memory_db_path

        return get_memory_db_path()
    except Exception:  # noqa: BLE001 — 路径解析失败时退回约定默认位置
        return os.path.expanduser("~/.shepherd/data/memory.db")


def _resolve_db_path(db_path: str = "") -> str:
    if str(db_path or "").strip():
        return os.path.expanduser(str(db_path))
    return _default_db_path()


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(_SCHEMA)


def ensure_schema(db_path: str = "") -> None:
    """建三张学习提案表（幂等自愈）· Create the three tables if missing.

    只动给定 ``db_path``（缺省 = 默认 ``memory.db``）；不写 ``schema_version``、
    不动 ``MEMORY_SCHEMA_MAX``、不碰 ``flow.db``、不建迁移文件。
    """
    conn = _connect(db_path)
    try:
        conn.commit()
    finally:
        conn.close()


def _connect(db_path: str = "") -> sqlite3.Connection:
    path = _resolve_db_path(db_path)
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=10000")
        _ensure_schema(conn)
        conn.commit()
    except Exception as exc:  # noqa: BLE001 — 读路径也能先跑；写路径会再次触发建表
        logger.warning("proposal_store: schema ensure failed for %s: %s", path, exc)
    return conn


# ── 小工具 · Helpers ────────────────────────────────────────────────────


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _clip(value: Any, limit: int) -> str:
    if value is None:
        return ""
    return str(value)[:limit]


def _require_profile(profile_id: Any) -> str:
    """写路径的 profile 必填（fail closed）· Writes refuse an empty profile."""
    pid = clean_profile_id(profile_id)
    if not pid:
        raise ProfileScopeError("profile_id is required for learning proposals")
    return pid


def _require_choice(name: str, value: Any, choices: Sequence[str]) -> str:
    value_str = str(value or "").strip()
    if value_str not in choices:
        raise ValueError(
            f"invalid {name}: {value!r} (valid: {', '.join(choices)})"
        )
    return value_str


def _json_text(value: Any, default: Any) -> str:
    payload = default if value is None else value
    try:
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return json.dumps(default, ensure_ascii=False, sort_keys=True)


def _now(ts: float | None = None) -> float:
    return float(ts) if ts is not None else time.time()


def claim_fingerprint_of(claim_kind: str, claim_text: str) -> str:
    """「同一主张」的指纹 · Fingerprint of the same claim (kind + normalised text).

    归一化 = 小写 + 折叠空白；**不做语义近似**（释义改写本来就是另一条主张）。
    缺 ``claim_kind`` 或正文 ⇒ 空串。
    """
    kind = str(claim_kind or "").strip().lower()
    text = " ".join(str(claim_text or "").split()).lower()
    if not kind or not text:
        return ""
    return _digest(f"{kind}|{text}")


def evidence_digest_of(evidence: Any) -> str:
    """证据引用列表的摘要 · Digest of the evidence references (no original text)."""
    return _digest(_json_text(list(evidence or []), []))


def proposal_fingerprint_of(claim_fp: str, evidence_digest: str) -> str:
    """提案指纹 = 主张指纹 + 证据摘要 · Suppression key of a proposal."""
    return _digest(f"{claim_fp}|{evidence_digest}")


# ═══════════════════════════════════════════════════════════════
# 观测去重 · Observations
# ═══════════════════════════════════════════════════════════════


def record_observation(
    profile_id: Any,
    observation_key: str,
    signal_kind: str,
    subject_kind: str,
    session_digest: str,
    evidence_digest: str,
    *,
    subject_ref: str = "",
    observed_at: float | None = None,
    db_path: str = "",
) -> bool:
    """记录一条观测（同 ``(profile_id, observation_key, session_digest)`` 幂等）.

    同会话里的重复摘要只算一次观测；重复到来只刷新 ``last_seen_at``（不增加计数），
    首次证据摘要保留（``evidence_digest`` 变了本应是新的 ``observation_key``）。

    Returns:
        ``True`` = 新观测；``False`` = 重复（同会话已记过）。

    Raises:
        ProfileScopeError: ``profile_id`` 为空。
        ValueError: ``observation_key`` / ``session_digest`` / ``evidence_digest`` 为空，
            或 ``signal_kind`` / ``subject_kind`` 不在闭集内。
    """
    pid = _require_profile(profile_id)
    key = str(observation_key or "").strip()
    sig = _require_choice("signal_kind", signal_kind, SIGNAL_KINDS)
    subj = _require_choice("subject_kind", subject_kind, SUBJECT_KINDS)
    sess = str(session_digest or "").strip()
    ev = str(evidence_digest or "").strip()
    if not key:
        raise ValueError("observation_key is required")
    if not sess:
        raise ValueError("session_digest is required")
    if not ev:
        raise ValueError("evidence_digest is required")
    now = _now(observed_at)
    conn = _connect(db_path)
    try:
        cur = conn.execute(
            "INSERT OR IGNORE INTO learning_signal_observations ("
            "profile_id, observation_key, signal_kind, subject_kind, subject_ref,"
            " session_digest, evidence_digest, first_seen_at, last_seen_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (pid, key, sig, subj, _clip(subject_ref, LIMIT_REF), sess, ev, now, now),
        )
        is_new = cur.rowcount > 0
        if not is_new:
            conn.execute(
                "UPDATE learning_signal_observations"
                " SET last_seen_at = MAX(last_seen_at, ?)"
                " WHERE profile_id = ? AND observation_key = ? AND session_digest = ?",
                (now, pid, key, sess),
            )
        conn.commit()
        return is_new
    finally:
        conn.close()


def count_observations(
    profile_id: Any, observation_key: str, *, db_path: str = ""
) -> int:
    """独立观测数 = 不同 ``session_digest`` 的行数 · Distinct independent sessions.

    空 ``profile_id`` 或空 ``observation_key`` ⇒ 0（fail closed）。
    """
    pid = clean_profile_id(profile_id)
    key = str(observation_key or "").strip()
    if not pid or not key:
        return 0
    try:
        conn = _connect(db_path)
        try:
            row = conn.execute(
                "SELECT COUNT(DISTINCT session_digest) AS n"
                " FROM learning_signal_observations"
                " WHERE profile_id = ? AND observation_key = ?",
                (pid, key),
            ).fetchone()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — 读路径 fail closed
        logger.warning("proposal_store: count_observations failed: %s", exc)
        return 0
    return int(row["n"] or 0) if row is not None else 0


# ═══════════════════════════════════════════════════════════════
# 提案 · Proposals
# ═══════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class ProposalResult:
    """``create_proposal`` 的结果 · Outcome of a create attempt."""

    proposal_id: int
    created: bool
    suppressed: bool
    fingerprint: str
    status: str = ""
    supersedes_id: int | None = None


def _row_to_proposal(row: sqlite3.Row) -> dict[str, Any]:
    """行 → 字典（保留 ``*_json`` 原列，并加解析后的同义键）· Row to dict."""
    item = dict(row)
    for key, default in (
        ("target_refs_json", []),
        ("evidence_json", []),
        ("counterexamples_json", []),
        ("versions_json", {}),
        ("recheck_condition_json", {}),
        ("value_json", {}),
    ):
        raw = item.get(key)
        try:
            parsed = json.loads(raw) if raw else default
        except (TypeError, ValueError):
            parsed = default
        item[key.removesuffix("_json")] = parsed
    item["requires_approval"] = bool(item.get("requires_approval"))
    return item


def _insert_event(
    conn: sqlite3.Connection,
    proposal_id: int,
    profile_id: str,
    event_type: str,
    actor: Any,
    payload: Mapping[str, Any],
    created_at: float,
) -> int:
    cur = conn.execute(
        "INSERT INTO learning_proposal_events ("
        "proposal_id, profile_id, event_type, actor, payload_json, created_at"
        ") VALUES (?, ?, ?, ?, ?, ?)",
        (
            int(proposal_id),
            profile_id,
            event_type,
            _clip(actor, LIMIT_ACTOR),
            _json_text(dict(payload or {}), {})[:LIMIT_PAYLOAD],
            float(created_at),
        ),
    )
    return int(cur.lastrowid or 0)


def create_proposal(
    profile_id: Any,
    *,
    source: str,
    signal_kind: str,
    claim_kind: str,
    claim_text: str,
    verification: str,
    destination: str,
    action: str,
    claim_fingerprint: str = "",
    evidence_digest: str = "",
    evidence: Sequence[Mapping[str, Any]] | None = None,
    counterexamples: Sequence[Mapping[str, Any]] | None = None,
    project_id: str = "",
    source_ref: str = "",
    expected_change: str = "",
    target_ref: str = "",
    target_refs: Sequence[str] | None = None,
    versions: Mapping[str, Any] | None = None,
    recheck_condition: Any = None,
    rationale: str = "",
    proposed_change: str = "",
    value_score: float = 0.0,
    value: Mapping[str, Any] | None = None,
    risk: str = "low",
    requires_approval: bool = False,
    requested_scope: str = "private",
    supersedes_id: int | None = None,
    fingerprint: str = "",
    created_at: float | None = None,
    actor: str = "",
    db_path: str = "",
) -> ProposalResult:
    """新建一条学习提案（同指纹 ⇒ 抑制，不新建行）· Create or suppress a proposal.

    ``fingerprint`` = ``f(claim_fingerprint, evidence_digest)``；两者缺省时由
    ``claim_kind + claim_text`` / ``evidence`` 列表导出（见 :func:`claim_fingerprint_of`
    / :func:`evidence_digest_of`）。

    同 ``(profile_id, fingerprint)`` 已存在 ⇒ **不新建行**，只追加一条 ``suppressed``
    事件（不打扰），返回 ``created=False, suppressed=True``。证据变了（``evidence_digest``
    变）⇒ 新指纹 ⇒ 新建行，并把 ``supersedes_id`` 自动挂到同主张的最近一条旧提案上
    （旧行原样保留）。

    Raises:
        ProfileScopeError: ``profile_id`` 为空。
        ValueError: 闭集字段非法 / ``claim_text`` 为空。
    """
    pid = _require_profile(profile_id)
    src = _require_choice("source", source, PROPOSAL_SOURCES)
    sig = _require_choice("signal_kind", signal_kind, SIGNAL_KINDS)
    claim = _require_choice("claim_kind", claim_kind, CLAIM_KINDS)
    ver = _require_choice("verification", verification, VERIFICATION_VALUES)
    dest = _require_choice("destination", destination, DESTINATIONS)
    act = _require_choice("action", action, ACTIONS)
    scope = _require_choice("requested_scope", requested_scope, SCOPES)

    text = _clip(str(claim_text or "").strip(), LIMIT_CLAIM_TEXT)
    if not text:
        raise ValueError("claim_text is required")

    evidence_list = [dict(item) for item in (evidence or [])]
    cex_list = [dict(item) for item in (counterexamples or [])]
    refs_list = [str(ref) for ref in (target_refs or [])]

    c_fp = str(claim_fingerprint or "").strip() or claim_fingerprint_of(claim, text)
    ev_digest = str(evidence_digest or "").strip() or evidence_digest_of(evidence_list)
    fp = str(fingerprint or "").strip() or proposal_fingerprint_of(c_fp, ev_digest)
    now = _now(created_at)

    row = {
        "profile_id": pid,
        "project_id": _clip(project_id, LIMIT_REF),
        "source": src,
        "source_ref": _clip(source_ref, LIMIT_REF),
        "signal_kind": sig,
        "claim_kind": claim,
        "claim_text": text,
        "expected_change": _clip(expected_change, LIMIT_EXPECTED_CHANGE),
        "verification": ver,
        "destination": dest,
        "action": act,
        "target_ref": _clip(target_ref, LIMIT_REF),
        "target_refs_json": _json_text(refs_list, []),
        "evidence_json": _json_text(evidence_list, []),
        "counterexamples_json": _json_text(cex_list, []),
        "versions_json": _json_text(versions, {}),
        "recheck_condition_json": _json_text(recheck_condition, {}),
        "rationale": _clip(rationale, LIMIT_RATIONALE),
        "proposed_change": _clip(proposed_change, LIMIT_PROPOSED_CHANGE),
        "value_score": float(value_score or 0.0),
        "value_json": _json_text(value, {}),
        "risk": _clip(risk or "low", 32),
        "requires_approval": 1 if requires_approval else 0,
        "requested_scope": scope,
        "claim_fingerprint": c_fp,
        "evidence_digest": ev_digest,
        "fingerprint": fp,
        "status": "proposed",
        "supersedes_id": supersedes_id,
        "created_at": now,
        "updated_at": now,
        "decided_at": None,
        "decided_by": "",
        "decision_note": "",
    }

    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT id, status FROM learning_proposals"
            " WHERE profile_id = ? AND fingerprint = ?",
            (pid, fp),
        ).fetchone()
        if existing is not None:
            _insert_event(
                conn,
                int(existing["id"]),
                pid,
                "suppressed",
                actor,
                {
                    "fingerprint": fp,
                    "claim_fingerprint": c_fp,
                    "evidence_digest": ev_digest,
                    "existing_status": str(existing["status"] or ""),
                },
                now,
            )
            conn.commit()
            return ProposalResult(
                proposal_id=int(existing["id"]),
                created=False,
                suppressed=True,
                fingerprint=fp,
                status=str(existing["status"] or ""),
            )

        if row["supersedes_id"] is None:
            prior = conn.execute(
                "SELECT id FROM learning_proposals"
                " WHERE profile_id = ? AND claim_fingerprint = ?"
                " ORDER BY id DESC LIMIT 1",
                (pid, c_fp),
            ).fetchone()
            if prior is not None:
                row["supersedes_id"] = int(prior["id"])

        columns = ", ".join(row)
        placeholders = ", ".join("?" for _ in row)
        cur = conn.execute(
            f"INSERT INTO learning_proposals ({columns}) VALUES ({placeholders})",
            list(row.values()),
        )
        new_id = int(cur.lastrowid or 0)
        _insert_event(
            conn,
            new_id,
            pid,
            "proposed",
            actor,
            {
                "fingerprint": fp,
                "claim_fingerprint": c_fp,
                "evidence_digest": ev_digest,
                "source": src,
                "action": act,
                "destination": dest,
                "verification": ver,
                "supersedes_id": row["supersedes_id"],
            },
            now,
        )
        conn.commit()
        return ProposalResult(
            proposal_id=new_id,
            created=True,
            suppressed=False,
            fingerprint=fp,
            status="proposed",
            supersedes_id=row["supersedes_id"],
        )
    except sqlite3.IntegrityError:
        # 并发竞态：另一连接刚插入同一指纹 ⇒ 按「同指纹抑制」处理，不新建行。
        conn.rollback()
        existing = conn.execute(
            "SELECT id, status FROM learning_proposals"
            " WHERE profile_id = ? AND fingerprint = ?",
            (pid, fp),
        ).fetchone()
        if existing is None:
            raise
        _insert_event(
            conn,
            int(existing["id"]),
            pid,
            "suppressed",
            actor,
            {
                "fingerprint": fp,
                "claim_fingerprint": c_fp,
                "evidence_digest": ev_digest,
                "existing_status": str(existing["status"] or ""),
            },
            now,
        )
        conn.commit()
        return ProposalResult(
            proposal_id=int(existing["id"]),
            created=False,
            suppressed=True,
            fingerprint=fp,
            status=str(existing["status"] or ""),
        )
    finally:
        conn.close()


def get_proposal(
    profile_id: Any, proposal_id: Any, *, db_path: str = ""
) -> dict[str, Any] | None:
    """按 id 取一条提案（限本 profile；空 profile / 不存在 / 别人的 ⇒ ``None``）。"""
    pid = clean_profile_id(profile_id)
    if not pid or proposal_id is None:
        return None
    try:
        ident = int(proposal_id)
    except (TypeError, ValueError):
        return None
    try:
        conn = _connect(db_path)
        try:
            row = conn.execute(
                "SELECT * FROM learning_proposals WHERE id = ? AND profile_id = ?",
                (ident, pid),
            ).fetchone()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — 读路径 fail closed
        logger.warning("proposal_store: get_proposal failed: %s", exc)
        return None
    return _row_to_proposal(row) if row is not None else None


def list_proposals(
    profile_id: Any,
    *,
    status: str = "",
    limit: int = 50,
    db_path: str = "",
) -> list[dict[str, Any]]:
    """列出本 profile 的提案（按 ``updated_at`` 倒序，``id`` 兜底）· List proposals.

    空 ``profile_id`` ⇒ ``[]``（fail closed）；``status`` 给了就必须在闭集内。
    """
    pid = clean_profile_id(profile_id)
    if not pid:
        return []
    state = str(status or "").strip()
    if state:
        _require_choice("status", state, PROPOSAL_STATUSES)
    try:
        lim = max(1, min(int(limit or 50), 500))
    except (TypeError, ValueError):
        lim = 50
    sql = "SELECT * FROM learning_proposals WHERE profile_id = ?"
    args: list[Any] = [pid]
    if state:
        sql += " AND status = ?"
        args.append(state)
    sql += " ORDER BY updated_at DESC, id DESC LIMIT ?"
    args.append(lim)
    try:
        conn = _connect(db_path)
        try:
            rows = conn.execute(sql, args).fetchall()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — 读路径 fail closed
        logger.warning("proposal_store: list_proposals failed: %s", exc)
        return []
    return [_row_to_proposal(row) for row in rows]


def decide(
    profile_id: Any,
    proposal_id: Any,
    decision: str,
    *,
    note: str = "",
    actor: str = "",
    edited_digest: str = "",
    decided_at: float | None = None,
    db_path: str = "",
) -> dict[str, Any]:
    """记录一个决定（只改提案状态 + 追加事件，**不**改任何记忆 / 技能 / KB）.

    ``decision`` ∈ ``accept`` / ``edit`` / ``reject`` / ``defer``（也接受对应过去式
    状态名）。``edit`` 只把**编辑后的内容摘要**写进事件 payload（``edited_digest``），
    **不覆盖** ``claim_text`` 原件。

    Raises:
        ProfileScopeError: ``profile_id`` 为空。
        ValueError: ``decision`` 非法。
        LookupError: 提案不存在或不属于该 profile（跨 profile 一律拒）。
    """
    pid = _require_profile(profile_id)
    raw = str(decision or "").strip().lower()
    state = _DECISION_STATUS.get(raw)
    if state is None:
        raise ValueError(
            f"invalid decision: {decision!r} (valid: accept, edit, reject, defer)"
        )
    ident = int(proposal_id)
    now = _now(decided_at)
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id, status FROM learning_proposals WHERE id = ? AND profile_id = ?",
            (ident, pid),
        ).fetchone()
        if row is None:
            conn.rollback()
            raise LookupError(f"learning proposal not found: {ident}")
        note_text = _clip(note, LIMIT_NOTE)
        conn.execute(
            "UPDATE learning_proposals SET status = ?, updated_at = ?, decided_at = ?,"
            " decided_by = ?, decision_note = ? WHERE id = ? AND profile_id = ?",
            (state, now, now, _clip(actor, LIMIT_ACTOR), note_text, ident, pid),
        )
        payload: dict[str, Any] = {
            "decision": raw,
            "status": state,
            "previous_status": str(row["status"] or ""),
            "note": note_text,
        }
        if edited_digest:
            payload["edited_digest"] = _clip(edited_digest, LIMIT_ACTOR)
        _insert_event(conn, ident, pid, state, actor, payload, now)
        updated = conn.execute(
            "SELECT * FROM learning_proposals WHERE id = ? AND profile_id = ?",
            (ident, pid),
        ).fetchone()
        conn.commit()
    finally:
        conn.close()
    return _row_to_proposal(updated)


def append_event(
    profile_id: Any,
    proposal_id: Any,
    event_type: str,
    *,
    actor: str = "",
    payload: Mapping[str, Any] | None = None,
    created_at: float | None = None,
    db_path: str = "",
) -> int:
    """追加一条提案事件（只增不改）· Append one event; returns the event id.

    payload 只放摘要 / 计数 / 引用（不落原文）。

    Raises:
        ProfileScopeError: ``profile_id`` 为空。
        ValueError: ``event_type`` 不在闭集内。
        LookupError: 提案不存在或不属于该 profile。
    """
    pid = _require_profile(profile_id)
    etype = _require_choice("event_type", event_type, EVENT_TYPES)
    ident = int(proposal_id)
    now = _now(created_at)
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id FROM learning_proposals WHERE id = ? AND profile_id = ?",
            (ident, pid),
        ).fetchone()
        if row is None:
            conn.rollback()
            raise LookupError(f"learning proposal not found: {ident}")
        event_id = _insert_event(conn, ident, pid, etype, actor, payload or {}, now)
        conn.commit()
        return event_id
    finally:
        conn.close()


def list_events(
    profile_id: Any,
    proposal_id: Any = None,
    *,
    limit: int | None = None,
    db_path: str = "",
) -> list[dict[str, Any]]:
    """读事件（按 ``id`` 升序 = 发生顺序；只读）· Read events.

    空 ``profile_id`` ⇒ ``[]``；``proposal_id`` 缺省 = 本 profile 的全部事件。
    """
    pid = clean_profile_id(profile_id)
    if not pid:
        return []
    sql = "SELECT * FROM learning_proposal_events WHERE profile_id = ?"
    args: list[Any] = [pid]
    if proposal_id is not None:
        try:
            args.append(int(proposal_id))
        except (TypeError, ValueError):
            return []
        sql += " AND proposal_id = ?"
    sql += " ORDER BY id ASC"
    if limit is not None:
        try:
            sql += " LIMIT ?"
            args.append(max(1, int(limit)))
        except (TypeError, ValueError):
            pass
    try:
        conn = _connect(db_path)
        try:
            rows = conn.execute(sql, args).fetchall()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — 读路径 fail closed
        logger.warning("proposal_store: list_events failed: %s", exc)
        return []
    events: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        try:
            item["payload"] = json.loads(item.get("payload_json") or "{}")
        except (TypeError, ValueError):
            item["payload"] = {}
        events.append(item)
    return events


# ═══════════════════════════════════════════════════════════════
# 抑制查询 · Suppression lookup
# ═══════════════════════════════════════════════════════════════


def suppression_lookup(
    profile_id: Any,
    claim_fingerprint: str,
    evidence_digest: str,
    *,
    db_path: str = "",
) -> dict[str, Any]:
    """同证据抑制 / 证据变化后重开 · Is this claim already proposed with this evidence?

    只读。返回字典：

      - ``suppressed``       同 ``(profile_id, claim(fingerprint), evidence)`` 已存在 ⇒ True
      - ``proposal_id``      被抑制时命中的那条提案 id（否则 ``None``）
      - ``status``           命中提案的状态（或无命中时同主张最近一条的状态）
      - ``supersedes_id``    证据变了 ⇒ 应挂在哪个旧提案后面（同主张最近一条的 id）
      - ``prior_proposal_id`` 同 ``supersedes_id``（可直接读取的别名）
      - ``reason``           ``same_evidence`` | ``new_evidence`` | ``no_prior`` | ``no_profile``
      - ``fingerprint``      本次查询的提案指纹

    空 profile / 空 ``claim_fingerprint`` / 空 ``evidence_digest`` ⇒ 不抑制（fail closed）。
    """
    pid = clean_profile_id(profile_id)
    c_fp = str(claim_fingerprint or "").strip()
    ev = str(evidence_digest or "").strip()
    result: dict[str, Any] = {
        "suppressed": False,
        "proposal_id": None,
        "status": "",
        "supersedes_id": None,
        "prior_proposal_id": None,
        "reason": "no_profile",
        "fingerprint": "",
    }
    if not pid or not c_fp or not ev:
        return result
    fp = proposal_fingerprint_of(c_fp, ev)
    result["fingerprint"] = fp
    try:
        conn = _connect(db_path)
        try:
            same = conn.execute(
                "SELECT id, status FROM learning_proposals"
                " WHERE profile_id = ? AND fingerprint = ?",
                (pid, fp),
            ).fetchone()
            if same is not None:
                result.update(
                    suppressed=True,
                    proposal_id=int(same["id"]),
                    status=str(same["status"] or ""),
                    reason="same_evidence",
                )
                return result
            prior = conn.execute(
                "SELECT id, status FROM learning_proposals"
                " WHERE profile_id = ? AND claim_fingerprint = ?"
                " ORDER BY id DESC LIMIT 1",
                (pid, c_fp),
            ).fetchone()
            if prior is not None:
                result.update(
                    supersedes_id=int(prior["id"]),
                    prior_proposal_id=int(prior["id"]),
                    status=str(prior["status"] or ""),
                    reason="new_evidence",
                )
            else:
                result["reason"] = "no_prior"
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — 读路径 fail closed
        logger.warning("proposal_store: suppression_lookup failed: %s", exc)
    return result
