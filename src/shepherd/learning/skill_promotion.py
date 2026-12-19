"""L2 晋升提名 + owner 显式审批 · L2 skill promotion nomination & approval.

0.3.1 / L2：把个人 L3 技能升到共享 L2 的保守闭环。「绝不自动晋升」：

  显式提名（team review 或 owner）
      │  证据门槛：>= 2 个独立 profile 的成功使用证据，
      │            或 >= 2 条独立验收证据；无未解决反例；同 profile 重复只算一份
      ▼
  待审批请求（复用现有 approval 引擎：``approval/engine.py`` 的 ``approval_requests``）
      │  审批人仅 owner / 授权管理员（platform-admin / skill-admin / 显式 controller）
      │  被提名技能所属 profile 不能自批（除非它本身就是 owner 且显式操作）
      ▼
  审批通过 ⇒ 仅**复制**到共享 L2 目录（保留来源元数据/证据引用/版本摘要）
  个人 L3 原件保留；同名冲突拒绝并记录；拒绝/越权不改动 L2/L3

硬边界（docs/design/learning-loop.md §6.6）:

1. 🔴 **绝不自动晋升**：team review 只产生提名/摘要；任何晋升都必须经过显式的
   ``decide_promotion`` 决策。
2. 🔴 **证据必须显式提供**：本模块不从私有会话内容、私有记忆或私有收件箱抓取证据。
3. 🔴 **证据不足明确拒绝并留审计**：不满足门槛 / 存在未解决反例 / 证据格式非法
   ⇒ 明确拒绝（state=rejected_evidence）+ 追加式审计事件，不进入可审批状态。
4. 🔴 **任何路径都不物理删除技能**：批准只复制到 L2，拒绝/冲突不删不改。
5. 🔴 **同名冲突不静默覆盖**：L2 已存在同名技能 ⇒ 拒绝并记录 conflict。

存储：``memory.db`` 自愈建表（``CREATE TABLE IF NOT EXISTS``，只加不删），不改
``memory_schema_max``、不改 ``flow.db`` schema（审批记录复用既有
``approval_requests`` 表）。

Design: docs/design/learning-loop.md
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from .profile_scope import ProfileScopeError, clean_profile_id
from .skill_revisions import (
    atomic_write_text,
    content_digest,
    is_valid_skill_name,
    resolve_profile_skills_dir,
)

logger = logging.getLogger(__name__)

# ── 状态取值 · States ────────────────────────────────────────────────
STATE_NOMINATED = "nominated"
STATE_PENDING_APPROVAL = "pending_approval"
STATE_REJECTED_EVIDENCE = "rejected_evidence"
STATE_NOMINATION_FAILED = "nomination_failed"
STATE_APPROVED = "approved"
STATE_REJECTED = "rejected"
STATE_CONFLICT = "conflict"
STATE_PUBLISH_FAILED = "publish_failed"

# ── 审计事件取值 · Audit event names ─────────────────────────────────
EVENT_NOMINATION_REJECTED = "nomination_rejected"
EVENT_NOMINATION_CREATED = "nomination_created"
EVENT_APPROVAL_REQUESTED = "approval_requested"
EVENT_APPROVAL_REQUEST_FAILED = "approval_request_failed"
EVENT_APPROVED = "approved"
EVENT_PUBLISHED = "published"
EVENT_REJECTED = "rejected"
EVENT_CONFLICT = "conflict"
EVENT_PUBLISH_FAILED = "publish_failed"
EVENT_UNAUTHORIZED_APPROVAL = "unauthorized_approval"

# ── 提名来源 · Nomination sources ────────────────────────────────────
NOMINATION_TEAM_REVIEW = "team_review"
NOMINATION_OWNER_EXPLICIT = "owner_explicit"
VALID_NOMINATION_SOURCES = (NOMINATION_TEAM_REVIEW, NOMINATION_OWNER_EXPLICIT)

# ── 审批动作名（写在 approval_requests.action）──────────────────────
APPROVAL_ACTION = "skill.promote_l2"

#: 默认证据门槛（缺省 2）· Default evidence threshold.
DEFAULT_MIN_EVIDENCE = 2

#: L2 来源元数据文件名（写在共享 L2 技能目录里）· Provenance sidecar name.
PROMOTION_META_FILENAME = "promotion.json"

#: 自愈 DDL（只加不删）· Self-heal DDL (additive only).
_SCHEMA = """
CREATE TABLE IF NOT EXISTS skill_promotion_requests (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_name             TEXT    NOT NULL,
    source_profile         TEXT    NOT NULL,
    nomination_source      TEXT    NOT NULL DEFAULT '',
    evidence_json          TEXT    NOT NULL DEFAULT '[]',
    evidence_digest        TEXT    NOT NULL DEFAULT '',
    evidence_summary_json  TEXT    NOT NULL DEFAULT '{}',
    required_evidence      INTEGER NOT NULL DEFAULT 2,
    source_revision_digest TEXT    NOT NULL DEFAULT '',
    state                  TEXT    NOT NULL DEFAULT '',
    approval_id            TEXT    NOT NULL DEFAULT '',
    decided_by             TEXT    NOT NULL DEFAULT '',
    detail_json            TEXT    NOT NULL DEFAULT '{}',
    created_at             TEXT    NOT NULL DEFAULT '',
    updated_at             TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_skill_promotion_requests_lookup
    ON skill_promotion_requests(skill_name, source_profile, state);
CREATE TABLE IF NOT EXISTS skill_promotion_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id      INTEGER,
    skill_name      TEXT    NOT NULL DEFAULT '',
    source_profile  TEXT    NOT NULL DEFAULT '',
    event           TEXT    NOT NULL,
    actor           TEXT    NOT NULL DEFAULT '',
    detail_json     TEXT    NOT NULL DEFAULT '{}',
    created_at      TEXT    NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_skill_promotion_events_request
    ON skill_promotion_events(request_id, id);
"""


class PromotionError(RuntimeError):
    """晋升流程中的明确失败（不静默）。"""


def _now(now: Optional[datetime] = None) -> str:
    return (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")


def _default_memory_db() -> str:
    try:
        from ..paths import get_memory_db_path

        return get_memory_db_path()
    except Exception:  # noqa: BLE001
        return os.path.expanduser("~/.shepherd/data/memory.db")


def _default_flow_db() -> str:
    try:
        from ..paths import get_flow_db_path

        return get_flow_db_path()
    except Exception:  # noqa: BLE001
        return os.path.expanduser("~/.shepherd/data/flow.db")


def _connect(db_path: str = "") -> sqlite3.Connection:
    path = os.path.expanduser(db_path) if db_path else _default_memory_db()
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=10000")
        conn.executescript(_SCHEMA)
        conn.commit()
    except Exception:  # noqa: BLE001
        pass
    return conn


# ═══════════════════════════════════════════════════════════════
# 证据 · Evidence
# ═══════════════════════════════════════════════════════════════


@dataclass
class EvidenceItem:
    """一条**显式提供**的证据 · One explicitly supplied evidence item."""

    profile: str = ""
    verification_id: str = ""
    recorded_at: str = ""
    outcome: str = ""            # success | failure
    is_counterexample: bool = False
    resolved: bool = False
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "verification_id": self.verification_id,
            "recorded_at": self.recorded_at,
            "outcome": self.outcome,
            "is_counterexample": self.is_counterexample,
            "resolved": self.resolved,
            "note": self.note,
        }


@dataclass
class EvidenceVerdict:
    """证据门槛判定结果 · Evidence gate verdict."""

    ok: bool
    reason: str = ""
    independent_profiles: int = 0
    independent_verifications: int = 0
    unresolved_counterexamples: int = 0
    invalid_items: int = 0
    items: list[EvidenceItem] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {
            "independent_profiles": self.independent_profiles,
            "independent_verifications": self.independent_verifications,
            "unresolved_counterexamples": self.unresolved_counterexamples,
            "invalid_items": self.invalid_items,
            "ok": self.ok,
            "reason": self.reason,
        }


def normalize_evidence(raw: Any) -> tuple[list[EvidenceItem], int]:
    """把显式输入规范化成 :class:`EvidenceItem`（非法项计数）.

    证据必须是**显式提供**的结构化条目：每项含独立 profile 或验收标识、时间、
    结果（success / failure）与是否反例。缺字段 / 类型不对 ⇒ 计为非法项。
    """
    if raw is None:
        return [], 0
    if not isinstance(raw, (list, tuple)):
        return [], 1
    items: list[EvidenceItem] = []
    invalid = 0
    for entry in raw:
        if isinstance(entry, EvidenceItem):
            entry = entry.to_dict()
        if not isinstance(entry, dict):
            invalid += 1
            continue
        profile = clean_profile_id(entry.get("profile"))
        verification_id = str(entry.get("verification_id") or "").strip()
        recorded_at = str(entry.get("recorded_at") or "").strip()
        outcome = str(entry.get("outcome") or "").strip().lower()
        if not profile and not verification_id:
            invalid += 1
            continue
        if not recorded_at:
            invalid += 1
            continue
        if outcome not in ("success", "failure"):
            # 兼容布尔/语义化写法：显式 true/1 视为成功，其余视为非法
            if isinstance(entry.get("outcome"), bool):
                outcome = "success" if entry["outcome"] else "failure"
            else:
                invalid += 1
                continue
        items.append(
            EvidenceItem(
                profile=profile,
                verification_id=verification_id,
                recorded_at=recorded_at,
                outcome=outcome,
                is_counterexample=bool(entry.get("is_counterexample", False)),
                resolved=bool(entry.get("resolved", False)),
                note=str(entry.get("note") or "").strip(),
            )
        )
    return items, invalid


def validate_promotion_evidence(
    evidence: Any, *, min_evidence: int = DEFAULT_MIN_EVIDENCE
) -> EvidenceVerdict:
    """证据门槛判定（纯函数）· Gate: independent profile OR verification count.

    规则（docs/design/learning-loop.md §6.6）:

    - 门槛 ``>= min_evidence``（缺省 2）个**独立 profile** 的成功使用证据，或
      ``>= min_evidence`` 条**独立验收**证据；
    - 同一 profile 的重复成功证据只算一份；同一 verification_id 重复只算一条；
    - 存在**未解决反例**（is_counterexample 或 outcome=failure 且未 resolved）
      ⇒ 直接拒绝；
    - 证据格式非法 / 为空 ⇒ 明确拒绝。
    """
    try:
        threshold = int(min_evidence)
    except (TypeError, ValueError):
        threshold = DEFAULT_MIN_EVIDENCE
    if threshold < 1:
        threshold = DEFAULT_MIN_EVIDENCE

    items, invalid = normalize_evidence(evidence)
    unresolved = [
        it for it in items
        if (it.is_counterexample or it.outcome == "failure") and not it.resolved
    ]
    successes = [
        it for it in items
        if it.outcome == "success" and not it.is_counterexample
    ]
    profiles = {it.profile for it in successes if it.profile}
    verifications = {it.verification_id for it in successes if it.verification_id}

    verdict = EvidenceVerdict(
        ok=False,
        independent_profiles=len(profiles),
        independent_verifications=len(verifications),
        unresolved_counterexamples=len(unresolved),
        invalid_items=invalid,
        items=items,
    )
    if invalid:
        verdict.reason = "invalid-evidence"
        return verdict
    if not items:
        verdict.reason = "no-evidence"
        return verdict
    if unresolved:
        verdict.reason = "unresolved-counterexample"
        return verdict
    if len(profiles) >= threshold or len(verifications) >= threshold:
        verdict.ok = True
        verdict.reason = "ok"
        return verdict
    verdict.reason = "insufficient-evidence"
    return verdict


def _evidence_digest(items: list[EvidenceItem]) -> str:
    payload = json.dumps(
        [it.to_dict() for it in items], ensure_ascii=False, sort_keys=True
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


# ═══════════════════════════════════════════════════════════════
# 存储 · Persistence
# ═══════════════════════════════════════════════════════════════


def append_event(
    *,
    request_id: Optional[int],
    skill_name: str,
    source_profile: str,
    event: str,
    actor: str = "",
    detail: Optional[dict] = None,
    db_path: str = "",
    now: Optional[datetime] = None,
) -> None:
    """追加一条审计事件（只增不改）· Append one audit event."""
    try:
        conn = _connect(db_path)
        try:
            conn.execute(
                "INSERT INTO skill_promotion_events"
                "(request_id, skill_name, source_profile, event, actor, detail_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    request_id,
                    skill_name,
                    source_profile,
                    event,
                    actor,
                    json.dumps(detail or {}, ensure_ascii=False)[:4000],
                    _now(now),
                ),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("skill_promotion: append_event failed: %s", exc)


def list_events(
    *, request_id: Optional[int] = None, db_path: str = ""
) -> list[dict]:
    """读审计事件（运维 / 测试用）· Read audit events."""
    try:
        conn = _connect(db_path)
        try:
            if request_id is None:
                rows = conn.execute(
                    "SELECT * FROM skill_promotion_events ORDER BY id ASC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM skill_promotion_events WHERE request_id = ? ORDER BY id ASC",
                    (int(request_id),),
                ).fetchall()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return []
    out: list[dict] = []
    for row in rows:
        item = dict(row)
        try:
            item["detail"] = json.loads(item.pop("detail_json") or "{}")
        except Exception:  # noqa: BLE001
            item["detail"] = {}
        out.append(item)
    return out


def _row_to_request(row: sqlite3.Row) -> dict:
    item = dict(row)
    for key in ("evidence_json", "evidence_summary_json", "detail_json"):
        try:
            item[key.removesuffix("_json")] = json.loads(item.get(key) or "{}")
        except Exception:  # noqa: BLE001
            item[key.removesuffix("_json")] = {}
    return item


def list_promotion_requests(
    *,
    state: str = "",
    skill_name: str = "",
    source_profile: str = "",
    db_path: str = "",
) -> list[dict]:
    """列出晋升请求（支持按状态 / 技能 / 来源 profile 过滤）· List requests."""
    clauses: list[str] = []
    args: list[Any] = []
    if state:
        clauses.append("state = ?")
        args.append(state)
    if skill_name:
        clauses.append("skill_name = ?")
        args.append(skill_name)
    if source_profile:
        clauses.append("source_profile = ?")
        args.append(clean_profile_id(source_profile))
    sql = "SELECT * FROM skill_promotion_requests"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id ASC"
    try:
        conn = _connect(db_path)
        try:
            rows = conn.execute(sql, args).fetchall()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return []
    return [_row_to_request(r) for r in rows]


def get_promotion_request(request_id: int, *, db_path: str = "") -> Optional[dict]:
    try:
        conn = _connect(db_path)
        try:
            row = conn.execute(
                "SELECT * FROM skill_promotion_requests WHERE id = ?", (int(request_id),)
            ).fetchone()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return None
    return _row_to_request(row) if row is not None else None


def pending_promotions(*, db_path: str = "") -> list[dict]:
    """待审批的晋升提名（仅供团队复盘摘要 —— 只暴露元数据，不含私有数据）."""
    rows = list_promotion_requests(state=STATE_PENDING_APPROVAL, db_path=db_path)
    out: list[dict] = []
    for row in rows:
        summary = row.get("evidence_summary") or {}
        out.append(
            {
                "request_id": row.get("id"),
                "skill_name": row.get("skill_name", ""),
                "source_profile": row.get("source_profile", ""),
                "evidence_digest": row.get("evidence_digest", ""),
                "source_revision_digest": row.get("source_revision_digest", ""),
                "independent_profiles": summary.get("independent_profiles", 0),
                "independent_verifications": summary.get("independent_verifications", 0),
                "approval_id": row.get("approval_id", ""),
                "nomination_source": row.get("nomination_source", ""),
                "created_at": row.get("created_at", ""),
            }
        )
    return out


def _insert_request(
    *,
    skill_name: str,
    source_profile: str,
    nomination_source: str,
    evidence: list[EvidenceItem],
    verdict: EvidenceVerdict,
    required_evidence: int,
    source_revision_digest: str,
    state: str,
    detail: Optional[dict] = None,
    db_path: str = "",
    now: Optional[datetime] = None,
) -> int:
    conn = _connect(db_path)
    try:
        cur = conn.execute(
            "INSERT INTO skill_promotion_requests"
            "(skill_name, source_profile, nomination_source, evidence_json, "
            " evidence_digest, evidence_summary_json, required_evidence, "
            " source_revision_digest, state, detail_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                skill_name,
                source_profile,
                nomination_source,
                json.dumps([it.to_dict() for it in evidence], ensure_ascii=False),
                _evidence_digest(evidence),
                json.dumps(verdict.summary(), ensure_ascii=False),
                int(required_evidence),
                source_revision_digest,
                state,
                json.dumps(detail or {}, ensure_ascii=False)[:4000],
                _now(now),
                _now(now),
            ),
        )
        rid = int(cur.lastrowid or 0)
        conn.commit()
        return rid
    finally:
        conn.close()


def _update_request(
    request_id: int,
    *,
    state: str,
    approval_id: Optional[str] = None,
    decided_by: Optional[str] = None,
    detail: Optional[dict] = None,
    db_path: str = "",
    now: Optional[datetime] = None,
) -> None:
    sets = ["state = ?", "updated_at = ?"]
    args: list[Any] = [state, _now(now)]
    if approval_id is not None:
        sets.append("approval_id = ?")
        args.append(approval_id)
    if decided_by is not None:
        sets.append("decided_by = ?")
        args.append(decided_by)
    if detail is not None:
        sets.append("detail_json = ?")
        args.append(json.dumps(detail, ensure_ascii=False)[:4000])
    args.append(int(request_id))
    conn = _connect(db_path)
    try:
        conn.execute(
            f"UPDATE skill_promotion_requests SET {', '.join(sets)} WHERE id = ?", args
        )
        conn.commit()
    finally:
        conn.close()


# ═══════════════════════════════════════════════════════════════
# 配置 / 身份 · Config helpers
# ═══════════════════════════════════════════════════════════════


def configured_controller_profile(profile_id: str = "") -> str:
    """显式配置的团队复盘 controller profile（缺省空串 ⇒ fail closed）."""
    try:
        from ..config_loader import load_config_value

        value = load_config_value(
            "deployment.learning_review.team.controller_profile", agent=profile_id
        )
    except Exception:  # noqa: BLE001
        return ""
    return str(value or "").strip()


def configured_min_evidence(profile_id: str = "") -> int:
    """证据门槛（单一真源 DEFAULT_CONFIG，缺省 2）."""
    try:
        from ..config_loader import load_config_value

        value = load_config_value(
            "deployment.learning_review.team.min_evidence", agent=profile_id
        )
        threshold = int(value)
    except Exception:  # noqa: BLE001
        return DEFAULT_MIN_EVIDENCE
    return threshold if threshold >= 1 else DEFAULT_MIN_EVIDENCE


def is_approver(profile_id: Any, *, controller_profile: str = "") -> bool:
    """是否 owner / 授权管理员（唯一审批判据）· Authorized approver predicate.

    授权 = 显式声明管理员角色（``platform-admin`` / ``skill-admin``，经
    ``roles.can_publish_skills``）或显式配置的 controller profile。
    缺失 / 未知 / 读不到角色 ⇒ ``False``（fail closed）。
    """
    pid = clean_profile_id(profile_id)
    if not pid:
        return False
    try:
        from ..security.roles import can_publish_skills

        if can_publish_skills(pid):
            return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("skill_promotion: role lookup failed for %r: %s", pid, exc)
    controller = (controller_profile or "").strip()
    return bool(controller) and pid == controller


# ═══════════════════════════════════════════════════════════════
# 结果对象 · Outcome
# ═══════════════════════════════════════════════════════════════


@dataclass
class PromotionOutcome:
    request_id: Optional[int]
    skill_name: str
    source_profile: str
    state: str
    reason: str = ""
    approval_id: str = ""
    l2_path: str = ""
    evidence_summary: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.state == STATE_APPROVED

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "skill_name": self.skill_name,
            "source_profile": self.source_profile,
            "state": self.state,
            "reason": self.reason,
            "approval_id": self.approval_id,
            "l2_path": self.l2_path,
            "evidence_summary": self.evidence_summary,
        }


def _l2_skills_dir(l2_dir: str = "") -> Path:
    if l2_dir:
        return Path(os.path.expanduser(l2_dir))
    from ..paths import get_user_skills_dir

    return Path(get_user_skills_dir())


def _source_skill_dir(source_profile: str, skill_name: str) -> Path:
    return Path(resolve_profile_skills_dir(clean_profile_id(source_profile))) / skill_name


# ═══════════════════════════════════════════════════════════════
# 提名 · Nomination
# ═══════════════════════════════════════════════════════════════


async def nominate_promotion(
    skill_name: str,
    source_profile: str,
    evidence: Any,
    *,
    nomination_source: str = NOMINATION_TEAM_REVIEW,
    source_revision: str = "",
    min_evidence: Optional[int] = None,
    actor: str = "",
    db_path: str = "",
    flow_db_path: str = "",
    now: Optional[datetime] = None,
) -> PromotionOutcome:
    """显式提名一个个人 L3 技能升 L2（证据不足 ⇒ 拒绝 + 审计）.

    本函数**只做提名**：证据达标 ⇒ 落 ``pending_approval`` 并生成审批请求
    （复用 ``approval/engine.py``）；不复制任何文件 —— 复制只发生在
    :func:`decide_promotion` 明确批准之后。
    """
    name = str(skill_name or "").strip()
    source = clean_profile_id(source_profile)
    if not is_valid_skill_name(name):
        raise ValueError(f"invalid skill name: {skill_name!r}")
    if not source:
        raise ProfileScopeError("nominate_promotion: source_profile is required")
    src_kind = str(nomination_source or NOMINATION_TEAM_REVIEW).strip()
    if src_kind not in VALID_NOMINATION_SOURCES:
        src_kind = NOMINATION_TEAM_REVIEW

    threshold = (
        int(min_evidence)
        if min_evidence is not None
        else configured_min_evidence(source)
    )
    if threshold < 1:
        threshold = DEFAULT_MIN_EVIDENCE

    # 源技能必须在本 profile 私有 L3 存在（只读该技能自己的 SKILL.md）。
    skill_dir = _source_skill_dir(source, name)
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        rid = _insert_request(
            skill_name=name, source_profile=source, nomination_source=src_kind,
            evidence=[], verdict=EvidenceVerdict(False, "source-skill-missing"),
            required_evidence=threshold, source_revision_digest="",
            state=STATE_REJECTED_EVIDENCE, db_path=db_path, now=now,
        )
        append_event(
            request_id=rid, skill_name=name, source_profile=source,
            event=EVENT_NOMINATION_REJECTED, actor=clean_profile_id(actor) or source,
            detail={"reason": "source-skill-missing"}, db_path=db_path, now=now,
        )
        return PromotionOutcome(
            rid, name, source, STATE_REJECTED_EVIDENCE, "source-skill-missing"
        )

    actual_digest = content_digest(skill_md.read_text(encoding="utf-8"))
    given_revision = str(source_revision or "").strip()
    if given_revision and given_revision != actual_digest:
        rid = _insert_request(
            skill_name=name, source_profile=source, nomination_source=src_kind,
            evidence=[], verdict=EvidenceVerdict(False, "source-revision-mismatch"),
            required_evidence=threshold, source_revision_digest=actual_digest,
            state=STATE_REJECTED_EVIDENCE, db_path=db_path, now=now,
        )
        append_event(
            request_id=rid, skill_name=name, source_profile=source,
            event=EVENT_NOMINATION_REJECTED, actor=clean_profile_id(actor) or source,
            detail={"reason": "source-revision-mismatch"}, db_path=db_path, now=now,
        )
        return PromotionOutcome(
            rid, name, source, STATE_REJECTED_EVIDENCE, "source-revision-mismatch"
        )

    verdict = validate_promotion_evidence(evidence, min_evidence=threshold)
    if not verdict.ok:
        rid = _insert_request(
            skill_name=name, source_profile=source, nomination_source=src_kind,
            evidence=verdict.items, verdict=verdict, required_evidence=threshold,
            source_revision_digest=actual_digest, state=STATE_REJECTED_EVIDENCE,
            db_path=db_path, now=now,
        )
        append_event(
            request_id=rid, skill_name=name, source_profile=source,
            event=EVENT_NOMINATION_REJECTED, actor=clean_profile_id(actor) or source,
            detail={"reason": verdict.reason, **verdict.summary()},
            db_path=db_path, now=now,
        )
        return PromotionOutcome(
            rid, name, source, STATE_REJECTED_EVIDENCE, verdict.reason,
            evidence_summary=verdict.summary(),
        )

    # 幂等：同一 (skill_name, source_profile) 已有待审批请求 ⇒ 复用，不重复发请求。
    for existing in list_promotion_requests(
        state=STATE_PENDING_APPROVAL, skill_name=name, source_profile=source,
        db_path=db_path,
    ):
        return PromotionOutcome(
            existing.get("id"), name, source, STATE_PENDING_APPROVAL,
            "already-pending", approval_id=str(existing.get("approval_id") or ""),
            evidence_summary=existing.get("evidence_summary") or {},
        )

    rid = _insert_request(
        skill_name=name, source_profile=source, nomination_source=src_kind,
        evidence=verdict.items, verdict=verdict, required_evidence=threshold,
        source_revision_digest=actual_digest, state=STATE_NOMINATED,
        db_path=db_path, now=now,
    )
    append_event(
        request_id=rid, skill_name=name, source_profile=source,
        event=EVENT_NOMINATION_CREATED, actor=clean_profile_id(actor) or source,
        detail={"nomination_source": src_kind, **verdict.summary()},
        db_path=db_path, now=now,
    )

    # 生成待审批请求（复用现有 approval 引擎；不改 flow.db schema）。
    approval_id = ""
    try:
        from ..approval.engine import ApprovalEngine

        engine = ApprovalEngine(db_path=flow_db_path or _default_flow_db())
        req = await engine.open_request(
            APPROVAL_ACTION,
            f"L2:{name}",
            risk_level="P1",
            requester=source,
            chat_id="",
            context={
                "request_id": rid,
                "skill_name": name,
                "source_profile": source,
                "evidence_digest": _evidence_digest(verdict.items),
                "evidence_summary": verdict.summary(),
                "source_revision_digest": actual_digest,
                "nomination_source": src_kind,
            },
            timeout=0,
        )
        approval_id = str(getattr(req, "id", "") or "")
    except Exception as exc:  # noqa: BLE001
        logger.warning("skill_promotion: approval request failed: %s", exc)
        _update_request(
            rid, state=STATE_NOMINATION_FAILED,
            detail={"error": f"{type(exc).__name__}: {exc}"},
            db_path=db_path, now=now,
        )
        append_event(
            request_id=rid, skill_name=name, source_profile=source,
            event=EVENT_APPROVAL_REQUEST_FAILED, actor=clean_profile_id(actor) or source,
            detail={"error": f"{type(exc).__name__}: {exc}"},
            db_path=db_path, now=now,
        )
        return PromotionOutcome(
            rid, name, source, STATE_NOMINATION_FAILED, "approval-request-failed",
            evidence_summary=verdict.summary(),
        )

    _update_request(
        rid, state=STATE_PENDING_APPROVAL, approval_id=approval_id,
        db_path=db_path, now=now,
    )
    append_event(
        request_id=rid, skill_name=name, source_profile=source,
        event=EVENT_APPROVAL_REQUESTED, actor=clean_profile_id(actor) or source,
        detail={"approval_id": approval_id}, db_path=db_path, now=now,
    )
    return PromotionOutcome(
        rid, name, source, STATE_PENDING_APPROVAL, "pending-approval",
        approval_id=approval_id, evidence_summary=verdict.summary(),
    )


# ═══════════════════════════════════════════════════════════════
# 审批 · Explicit owner approval
# ═══════════════════════════════════════════════════════════════


def _copy_skill_to_l2(
    *,
    source_dir: Path,
    l2_dir: Path,
    skill_name: str,
    meta: dict,
) -> Path:
    """把个人 L3 技能**复制**到共享 L2（原子落位；不删原件）."""
    l2_dir.mkdir(parents=True, exist_ok=True)
    target = l2_dir / skill_name
    if target.exists():
        raise FileExistsError(f"L2 skill already exists: {target}")
    tmp = l2_dir / f".promote-{skill_name}-{uuid.uuid4().hex[:8]}"
    try:
        shutil.copytree(
            source_dir,
            tmp,
            ignore=shutil.ignore_patterns(PROMOTION_META_FILENAME, "__pycache__"),
        )
        atomic_write_text(
            tmp / PROMOTION_META_FILENAME,
            json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )
        os.rename(tmp, target)
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return target


async def decide_promotion(
    request_id: int,
    decision: str,
    *,
    decided_by: str,
    decided_by_name: str = "",
    db_path: str = "",
    flow_db_path: str = "",
    l2_dir: str = "",
    now: Optional[datetime] = None,
) -> PromotionOutcome:
    """显式审批决策（owner / 授权管理员）· Explicit approval decision.

    - ``decision`` ∈ ``approve`` | ``reject``；
    - 审批人必须显式给出且通过 :func:`is_approver`（越权 ⇒ 拒绝并留审计）；
    - 通过 ⇒ **仅复制**到共享 L2（保留 L3 原件）；
    - 同名 L2 技能已存在 ⇒ 拒绝并记录 ``conflict``（不静默覆盖）；
    - 拒绝 ⇒ 不改动 L2/L3。
    """
    dec = str(decision or "").strip().lower()
    if dec not in ("approve", "reject"):
        raise ValueError(f"invalid decision: {decision!r} (valid: approve, reject)")
    actor = clean_profile_id(decided_by)
    req = get_promotion_request(int(request_id), db_path=db_path)
    if req is None:
        raise LookupError(f"promotion request not found: {request_id}")
    name = str(req.get("skill_name") or "")
    source = str(req.get("source_profile") or "")
    approval_id = str(req.get("approval_id") or "")

    if not actor or not is_approver(
        actor, controller_profile=configured_controller_profile(actor)
    ):
        append_event(
            request_id=int(request_id), skill_name=name, source_profile=source,
            event=EVENT_UNAUTHORIZED_APPROVAL, actor=actor,
            detail={"reason": "unauthorized-approver", "decision": dec},
            db_path=db_path, now=now,
        )
        return PromotionOutcome(
            int(request_id), name, source, STATE_REJECTED,
            "unauthorized-approver", approval_id=approval_id,
            evidence_summary=req.get("evidence_summary") or {},
        )

    if req.get("state") != STATE_PENDING_APPROVAL:
        return PromotionOutcome(
            int(request_id), name, source, str(req.get("state") or ""),
            "not-pending", approval_id=approval_id,
            evidence_summary=req.get("evidence_summary") or {},
        )

    from ..approval.engine import ApprovalEngine

    engine = ApprovalEngine(db_path=flow_db_path or _default_flow_db())

    if dec == "reject":
        if approval_id:
            try:
                await engine.resolve(
                    approval_id, "reject", decided_by=actor,
                    decided_by_name=decided_by_name,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("skill_promotion: resolve(reject) failed: %s", exc)
        _update_request(
            int(request_id), state=STATE_REJECTED, decided_by=actor,
            detail={"reason": "rejected-by-approver"},
            db_path=db_path, now=now,
        )
        append_event(
            request_id=int(request_id), skill_name=name, source_profile=source,
            event=EVENT_REJECTED, actor=actor,
            detail={"approval_id": approval_id}, db_path=db_path, now=now,
        )
        return PromotionOutcome(
            int(request_id), name, source, STATE_REJECTED, "rejected",
            approval_id=approval_id,
            evidence_summary=req.get("evidence_summary") or {},
        )

    # ── approve：先检查 L2 同名冲突（不覆盖）───────────────────────
    l2 = _l2_skills_dir(l2_dir)
    target = l2 / name
    source_dir = _source_skill_dir(source, name)

    if target.exists():
        if approval_id:
            try:
                await engine.resolve(
                    approval_id, "reject", decided_by=actor,
                    decided_by_name=decided_by_name,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("skill_promotion: resolve(conflict) failed: %s", exc)
        _update_request(
            int(request_id), state=STATE_CONFLICT, decided_by=actor,
            detail={"reason": "l2-skill-exists", "l2_path": str(target)},
            db_path=db_path, now=now,
        )
        append_event(
            request_id=int(request_id), skill_name=name, source_profile=source,
            event=EVENT_CONFLICT, actor=actor,
            detail={"reason": "l2-skill-exists", "l2_path": str(target)},
            db_path=db_path, now=now,
        )
        return PromotionOutcome(
            int(request_id), name, source, STATE_CONFLICT, "l2-skill-exists",
            approval_id=approval_id,
            evidence_summary=req.get("evidence_summary") or {},
        )

    if not (source_dir / "SKILL.md").is_file():
        _update_request(
            int(request_id), state=STATE_CONFLICT, decided_by=actor,
            detail={"reason": "source-skill-missing"},
            db_path=db_path, now=now,
        )
        append_event(
            request_id=int(request_id), skill_name=name, source_profile=source,
            event=EVENT_CONFLICT, actor=actor,
            detail={"reason": "source-skill-missing"},
            db_path=db_path, now=now,
        )
        return PromotionOutcome(
            int(request_id), name, source, STATE_CONFLICT, "source-skill-missing",
            approval_id=approval_id,
            evidence_summary=req.get("evidence_summary") or {},
        )

    if approval_id:
        try:
            await engine.resolve(
                approval_id, "approve", decided_by=actor,
                decided_by_name=decided_by_name,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("skill_promotion: resolve(approve) failed: %s", exc)
    append_event(
        request_id=int(request_id), skill_name=name, source_profile=source,
        event=EVENT_APPROVED, actor=actor,
        detail={"approval_id": approval_id}, db_path=db_path, now=now,
    )

    meta = {
        "skill_name": name,
        "source_profile": source,
        "request_id": int(request_id),
        "approval_id": approval_id,
        "approved_by": actor,
        "nomination_source": req.get("nomination_source", ""),
        "evidence_digest": req.get("evidence_digest", ""),
        "evidence_summary": req.get("evidence_summary") or {},
        "source_revision_digest": req.get("source_revision_digest", ""),
        "published_at": _now(now),
    }
    try:
        written = _copy_skill_to_l2(
            source_dir=source_dir, l2_dir=l2, skill_name=name, meta=meta
        )
    except Exception as exc:  # noqa: BLE001
        _update_request(
            int(request_id), state=STATE_PUBLISH_FAILED, decided_by=actor,
            detail={"reason": "publish-failed", "error": f"{type(exc).__name__}: {exc}"},
            db_path=db_path, now=now,
        )
        append_event(
            request_id=int(request_id), skill_name=name, source_profile=source,
            event=EVENT_PUBLISH_FAILED, actor=actor,
            detail={"error": f"{type(exc).__name__}: {exc}"},
            db_path=db_path, now=now,
        )
        return PromotionOutcome(
            int(request_id), name, source, STATE_PUBLISH_FAILED, "publish-failed",
            approval_id=approval_id,
            evidence_summary=req.get("evidence_summary") or {},
        )

    _update_request(
        int(request_id), state=STATE_APPROVED, decided_by=actor,
        detail={"l2_path": str(written)},
        db_path=db_path, now=now,
    )
    append_event(
        request_id=int(request_id), skill_name=name, source_profile=source,
        event=EVENT_PUBLISHED, actor=actor,
        detail={"l2_path": str(written), "source_profile": source},
        db_path=db_path, now=now,
    )
    return PromotionOutcome(
        int(request_id), name, source, STATE_APPROVED, "published",
        approval_id=approval_id, l2_path=str(written),
        evidence_summary=req.get("evidence_summary") or {},
    )


__all__ = [
    "APPROVAL_ACTION",
    "EvidenceItem",
    "EvidenceVerdict",
    "NOMINATION_OWNER_EXPLICIT",
    "NOMINATION_TEAM_REVIEW",
    "PromotionOutcome",
    "STATE_APPROVED",
    "STATE_CONFLICT",
    "STATE_PENDING_APPROVAL",
    "STATE_REJECTED",
    "STATE_REJECTED_EVIDENCE",
    "append_event",
    "configured_controller_profile",
    "configured_min_evidence",
    "decide_promotion",
    "get_promotion_request",
    "is_approver",
    "list_events",
    "list_promotion_requests",
    "nominate_promotion",
    "normalize_evidence",
    "pending_promotions",
    "validate_promotion_evidence",
]
