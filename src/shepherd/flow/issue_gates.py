"""Issue 级 Review / QA 门禁 · Issue-level sequential gates (0.4.0 · #262/#263).

真源：``docs/design/work-item-status-and-roles.md`` §2.2 / §3.2.1 / §3.5 / §8.7

三条硬口径
==========

1. **门禁属于生命周期层，不是 Flow 角色。** Flow 的 ``assignee_role``（含名为 QA 的
   步骤角色）只管该步骤内的局部检查；Issue 级 Review / QA 只认两个**显式槽位**
   ``issues.reviewer_uid`` / ``issues.qa_uid`` —— 不引入通用 ``issue_roles`` 表，
   不进 ``ROLE_ORDER``，不授予任何项目权限。

2. **顺序不可跳过。** ``resolved``（执行完成）→ ``reviewed``（Review pass）→
   ``accepted``（QA pass）→ ``done``（完成确认）。Review 生效时不能直接判 QA
   （``review_not_passed``）；门禁生效时缺判定人不能进 ``resolved``
   （``reviewer_uid_required`` / ``qa_uid_required``）；越权判门禁
   （``not_reviewer`` / ``not_qa``）与自评（``self_review`` / ``self_qa``，owner 级
   独立性，与完成确认同一判据）一律拒绝。

3. **结论只追加，且只对当前交付快照有效。** ``issue_gate_results`` 一行一次判定；
   结论绑定 ``snapshot_ref``（= 交付轮次 ``reopen_count``）。任何返工 / 重开让
   ``reopen_count + 1`` ⇒ 快照前进 ⇒ 旧快照上的 ``pass`` 全部失效（不删行，只不再
   参与判定）；修复后必须重新按 Review → QA 顺序过门。

开关接入点（卡 7 的缝）
======================

有效门禁策略 = Issue 覆盖（``require`` / ``skip``）非 ``inherit`` 时取覆盖值，否则取
**项目开关**。项目开关列的读写由卡 7 落地；本模块的 :func:`project_switch_on` 已经
按「列存在就读、缺列即关」的口径接好 —— 卡 7 加列与改策略接口时**不需要**改状态机。

今天（卡 6）：策略默认 ``inherit`` + 项目开关缺列 = 两道门禁都**不生效** ⇒ 既有
``resolved -> done`` 直接完成确认的行为一字不变；把 ``review_policy`` /
``qa_policy`` 置为 ``require``（或卡 7 打开项目开关）即走完整十态链。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any, Mapping

from . import _sqlite_guard as guard
from . import authz
from . import subjects

# ── 门禁键 / 判定 / 策略 ──────────────────────────────────────────────────

GATE_REVIEW = "review"
GATE_QA = "qa"
GATE_KEYS: tuple[str, ...] = (GATE_REVIEW, GATE_QA)

DECISION_PASS = "pass"
DECISION_REWORK = "rework"
DECISION_SKIPPED = "skipped"
DECISIONS: tuple[str, ...] = (DECISION_PASS, DECISION_REWORK, DECISION_SKIPPED)

POLICY_INHERIT = "inherit"
POLICY_REQUIRE = "require"
POLICY_SKIP = "skip"
POLICIES: tuple[str, ...] = (POLICY_INHERIT, POLICY_REQUIRE, POLICY_SKIP)

#: 门禁 pass 之后进入的状态（设计 §3）。
STATUS_RESOLVED = "resolved"
STATUS_REVIEWED = "reviewed"
STATUS_ACCEPTED = "accepted"

#: 门禁判定能出现的前置状态（判定入口的 ``invalid_transition`` 判据）。
GATE_ENTRY_STATUSES: dict[str, tuple[str, ...]] = {
    GATE_REVIEW: (STATUS_RESOLVED,),
    GATE_QA: (STATUS_REVIEWED, STATUS_RESOLVED),
}

# ── 稳定错误码（错误信封按 code 分支，不按文案匹配）──────────────────────

CODE_INVALID_ARGUMENT = "invalid_argument"
CODE_REVIEWER_UID_REQUIRED = "reviewer_uid_required"
CODE_QA_UID_REQUIRED = "qa_uid_required"
CODE_NOT_REVIEWER = "not_reviewer"
CODE_NOT_QA = "not_qa"
CODE_REVIEW_NOT_PASSED = "review_not_passed"
CODE_SELF_REVIEW = "self_review"
CODE_SELF_QA = "self_qa"
CODE_OWNER_UNKNOWN = "owner_unknown"

#: 门禁事件（设计 §8.3）。
ACTION_REVIEW_PASSED = "issue.review_passed"
ACTION_REVIEW_REWORK = "issue.review_rework"
ACTION_QA_PASSED = "issue.qa_passed"
ACTION_QA_REWORK = "issue.qa_rework"
ACTION_GATE_SKIPPED = "issue.gate_skipped"

#: 证据引用上限（与 ``lifecycle_actions.MAX_EVIDENCE_CHARS`` 同一口径）。
MAX_EVIDENCE_CHARS = 8192


class IssueGateError(Exception):
    """门禁判定被拒 · An issue-level gate decision was rejected."""

    def __init__(self, code: str, message: str = "", **detail: Any) -> None:
        super().__init__(message or code)
        self.code = code
        self.detail: dict[str, Any] = dict(detail)


def normalize_policy(value: Any) -> str:
    """Isssue 级门禁策略归一；非法值 ⇒ ``invalid_argument``（不静默降级）。"""
    text = str(value or "").strip().lower()
    if text not in POLICIES:
        raise IssueGateError(
            CODE_INVALID_ARGUMENT,
            f"门禁策略只能是 {list(POLICIES)}，收到 {value!r}",
            allowed=list(POLICIES),
        )
    return text


# ── 行读取（老库缺列 ⇒ 默认值，不拼不存在的列）────────────────────────────

def _keys(row: Any) -> set[str]:
    try:
        return set(row.keys())
    except AttributeError:
        return set()


def _text(row: Any, name: str) -> str:
    try:
        return str(row[name] or "").strip()
    except (IndexError, KeyError):
        return ""


def _int(row: Any, name: str) -> int:
    try:
        return int(row[name] or 0)
    except (IndexError, KeyError, TypeError, ValueError):
        return 0


def policy_column(gate_key: str) -> str:
    return "review_policy" if gate_key == GATE_REVIEW else "qa_policy"


def slot_column(gate_key: str) -> str:
    return "reviewer_uid" if gate_key == GATE_REVIEW else "qa_uid"


def policy_of(row: Any, gate_key: str) -> str:
    """Issue 级策略覆盖（缺列 / 脏值 ⇒ ``inherit``，不猜成 require）。"""
    value = _text(row, policy_column(gate_key)).lower()
    return value if value in POLICIES else POLICY_INHERIT


def decider_of(row: Any, gate_key: str) -> str:
    """该门禁的判定人槽位（空串 = 未指定）。"""
    return _text(row, slot_column(gate_key))


def snapshot_ref_of(row: Any) -> str:
    """当前交付快照标识 = 交付轮次（``reopen_count``）。

    返工 / 重开让 ``reopen_count + 1`` ⇒ 快照前进 ⇒ 旧快照上的 ``pass`` 失效。
    不用 ``revision``：每一次门禁判定本身都会让 revision +1，用 revision 会把
    「Review pass 之后的 QA」判成另一个快照。
    """
    return f"cycle:{_int(row, 'reopen_count')}"


# ── 有效策略（Issue 覆盖 → 项目开关；卡 7 的接缝）──────────────────────────

def project_switch_on(conn: sqlite3.Connection, project_id: str, gate_key: str) -> bool:
    """项目级门禁开关（``projects.review_required`` / ``qa_required``）。

    🔴 **卡 7 的接缝**：卡 7 之前这两列不存在 ⇒ 恒 ``False``（门禁关闭，与既有
    「resolved 直接完成确认」行为一致）。卡 7 加了列之后**不用改这里**：列在就按值读，
    脏值 / 缺列一律按关（保守，不把「读不出来」当成「开着」）。
    """
    pid = str(project_id or "").strip()
    if not pid or not guard.has_table(conn, "projects"):
        return False
    columns = guard.table_columns(conn, "projects")
    column = "review_required" if gate_key == GATE_REVIEW else "qa_required"
    if column not in columns:
        return False
    try:
        row = conn.execute(
            f"SELECT {column} AS v FROM projects WHERE id = ?", (pid,)
        ).fetchone()
    except sqlite3.Error:
        return False
    if row is None:
        return False
    try:
        return bool(int(row["v"] or 0))
    except (TypeError, ValueError):
        return False


def effective_gate(conn: sqlite3.Connection, row: Any, gate_key: str) -> dict[str, Any]:
    """这一道门禁**现在**是否生效 + 来源（``issue`` / ``project``）。

    ``require`` ⇒ 生效；``skip`` ⇒ 不生效（卡 7 才写 ``skipped`` 结论行）；``inherit``
    ⇒ 取项目开关。
    """
    policy = policy_of(row, gate_key)
    if policy == POLICY_REQUIRE:
        return {"gate_key": gate_key, "required": True, "source": "issue", "policy": policy}
    if policy == POLICY_SKIP:
        return {"gate_key": gate_key, "required": False, "source": "issue", "policy": policy}
    on = project_switch_on(conn, _text(row, "project_id"), gate_key)
    return {"gate_key": gate_key, "required": on, "source": "project", "policy": policy}


def gate_plan(conn: sqlite3.Connection, row: Any) -> dict[str, Any]:
    """两道门禁的有效策略 + 当前交付快照。"""
    return {
        "snapshot_ref": snapshot_ref_of(row),
        "review": effective_gate(conn, row, GATE_REVIEW),
        "qa": effective_gate(conn, row, GATE_QA),
    }


def require_deciders(conn: sqlite3.Connection, row: Any) -> None:
    """``in_progress -> resolved`` 的前置：生效的门禁必须有判定人。

    Raises:
        IssueGateError: ``reviewer_uid_required`` / ``qa_uid_required``。
    """
    for gate_key in GATE_KEYS:
        info = effective_gate(conn, row, gate_key)
        if not info["required"]:
            continue
        if decider_of(row, gate_key):
            continue
        code = CODE_REVIEWER_UID_REQUIRED if gate_key == GATE_REVIEW else CODE_QA_UID_REQUIRED
        label = "Review" if gate_key == GATE_REVIEW else "QA"
        raise IssueGateError(
            code,
            f"{label} 门禁生效但没有指定判定人（{slot_column(gate_key)} 为空）",
            gate_key=gate_key,
            snapshot_ref=snapshot_ref_of(row),
        )


# ── 独立性（owner 级，与完成确认同一判据）────────────────────────────────

def authorize_decider(
    conn: sqlite3.Connection,
    row: Any,
    gate_key: str,
    *,
    actor_uid: str,
    actor_owner_uid: str = "",
) -> str:
    """判「这个人能不能判这道门禁」；返回该门禁的判定人 uid。

    Raises:
        IssueGateError: ``reviewer_uid_required`` / ``qa_uid_required`` /
            ``not_reviewer`` / ``not_qa`` / ``self_review`` / ``self_qa`` /
            ``owner_unknown``。
    """
    actor = str(actor_uid or "").strip()
    slot = decider_of(row, gate_key)
    if not slot:
        code = CODE_REVIEWER_UID_REQUIRED if gate_key == GATE_REVIEW else CODE_QA_UID_REQUIRED
        raise IssueGateError(
            code,
            f"门禁没有指定判定人（{slot_column(gate_key)} 为空）",
            gate_key=gate_key,
        )
    if slot != actor:
        code = CODE_NOT_REVIEWER if gate_key == GATE_REVIEW else CODE_NOT_QA
        label = "Review" if gate_key == GATE_REVIEW else "QA"
        raise IssueGateError(
            code, f"只有当前 {label} 判定人能判这道门禁", gate_key=gate_key, decider_uid=slot
        )

    assignee_uid = _text(row, "assignee")
    if not assignee_uid:
        raise IssueGateError(
            CODE_OWNER_UNKNOWN,
            "Issue 没有经办人登记，无法证明门禁判定的独立性",
            gate_key=gate_key,
            missing="assignee",
        )
    submitter_owner = authz.owner_uid_of(assignee_uid, conn=conn)
    decider_owner = str(actor_owner_uid or "").strip() or authz.owner_uid_of(slot, conn=conn)
    decision = authz.acceptance_independence(
        subjects.AuthzSubject(assignee_uid, submitter_owner),
        subjects.AuthzSubject(slot, decider_owner),
    )
    if not decision.allowed:
        if decision.code == authz.CODE_SELF_ACCEPTANCE_DENIED:
            code = CODE_SELF_REVIEW if gate_key == GATE_REVIEW else CODE_SELF_QA
            message = "门禁判定人与经办人必须是不同责任主体"
        else:
            code = CODE_OWNER_UNKNOWN
            message = "无法解析经办人或判定人的责任主体，独立性不可证明"
        raise IssueGateError(
            code,
            message,
            gate_key=gate_key,
            assignee_uid=assignee_uid,
            decider_uid=slot,
            reason=decision.detail,
        )
    return slot


# ── 结论存储（只追加）────────────────────────────────────────────────────

def _has_table(conn: sqlite3.Connection) -> bool:
    return guard.has_table(conn, "issue_gate_results")


def _evidence_json(evidence: Any) -> str:
    """证据引用 → 落库 JSON 文本（'' / None ⇒ ``{}``）。超限显式拒绝。"""
    if evidence is None or evidence == "":
        return "{}"
    if isinstance(evidence, str):
        text = evidence.strip()
        if len(text) > MAX_EVIDENCE_CHARS:
            raise IssueGateError(
                CODE_INVALID_ARGUMENT,
                f"证据引用过长（{len(text)} > {MAX_EVIDENCE_CHARS}）；请传引用/摘要而不是全文",
                length=len(text),
                limit=MAX_EVIDENCE_CHARS,
            )
        # 不是合法 JSON 就包一层（保留原文，不猜结构）。
        try:
            json.loads(text)
            return text
        except (TypeError, ValueError):
            return json.dumps({"ref": text}, ensure_ascii=False, sort_keys=True)
    try:
        text = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise IssueGateError(CODE_INVALID_ARGUMENT, f"证据引用不可序列化: {exc}") from exc
    if len(text) > MAX_EVIDENCE_CHARS:
        raise IssueGateError(
            CODE_INVALID_ARGUMENT,
            f"证据引用过长（{len(text)} > {MAX_EVIDENCE_CHARS}）；请传引用/摘要而不是全文",
            length=len(text),
            limit=MAX_EVIDENCE_CHARS,
        )
    return text


def serialize_evidence(evidence: Any) -> str:
    """证据引用 → 落库 JSON 文本（公开别名：事件 payload 与结论行用同一份序列化）。"""
    return _evidence_json(evidence)


def append_result(
    conn: sqlite3.Connection,
    issue_id: str,
    gate_key: str,
    *,
    decision: str,
    decided_by: str = "",
    reason: str = "",
    evidence: Any = None,
    snapshot_ref: str = "",
    now_ms: int = 0,
    gate_result_id: str = "",
) -> str:
    """追加一条门禁结论（**只 INSERT**）；返回 ``gate_result_id``。

    库层触发器拒 UPDATE / DELETE（应用层不假设触发器在，触发器也不假设应用层先查过）。
    """
    key = str(gate_key or "").strip().lower()
    if key not in GATE_KEYS:
        raise IssueGateError(CODE_INVALID_ARGUMENT, f"未知门禁键：{gate_key!r}", allowed=list(GATE_KEYS))
    verdict = str(decision or "").strip().lower()
    if verdict not in DECISIONS:
        raise IssueGateError(
            CODE_INVALID_ARGUMENT, f"门禁判定只能是 {list(DECISIONS)}，收到 {decision!r}"
        )
    if not _has_table(conn):
        raise IssueGateError(
            CODE_INVALID_ARGUMENT,
            "当前库没有 issue_gate_results 表（先跑迁移 054 / ensure_schema）",
            gate_key=key,
        )
    rid = str(gate_result_id or "").strip() or f"igr-{uuid.uuid4().hex[:16]}"
    conn.execute(
        "INSERT INTO issue_gate_results (gate_result_id, issue_id, gate_key, decision,"
        " decided_by, reason, evidence_json, snapshot_ref, created_at_ms)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            rid,
            str(issue_id or ""),
            key,
            verdict,
            str(decided_by or ""),
            str(reason or ""),
            _evidence_json(evidence),
            str(snapshot_ref or ""),
            int(now_ms or guard.now_ms()),
        ),
    )
    return rid


def results_for(
    conn: sqlite3.Connection, issue_id: str, gate_key: str | None = None
) -> list[dict[str, Any]]:
    """该 Issue 的门禁结论历史（**倒序**：最新在前）；表不在 ⇒ 空表。"""
    if not _has_table(conn):
        return []
    sql = (
        "SELECT gate_result_id, issue_id, gate_key, decision, decided_by, reason,"
        " evidence_json, snapshot_ref, created_at_ms FROM issue_gate_results"
        " WHERE issue_id = ?"
    )
    params: list[Any] = [str(issue_id or "")]
    if gate_key:
        sql += " AND gate_key = ?"
        params.append(str(gate_key))
    sql += " ORDER BY created_at_ms DESC, rowid DESC"
    rows = conn.execute(sql, params).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            evidence = json.loads(row["evidence_json"] or "{}")
        except (TypeError, ValueError):
            evidence = {}
        out.append(
            {
                "gate_result_id": str(row["gate_result_id"] or ""),
                "gate_key": str(row["gate_key"] or ""),
                "decision": str(row["decision"] or ""),
                "decided_by": str(row["decided_by"] or ""),
                "reason": str(row["reason"] or ""),
                "evidence": evidence,
                "snapshot_ref": str(row["snapshot_ref"] or ""),
                "created_at_ms": _int(row, "created_at_ms"),
            }
        )
    return out


def current_decision(
    conn: sqlite3.Connection, issue_id: str, gate_key: str, snapshot_ref: str
) -> dict[str, Any] | None:
    """当前快照上该门禁的**最新**结论（没有 ⇒ ``None``；旧快照的 pass 不算）。"""
    for item in results_for(conn, issue_id, gate_key):
        if item["snapshot_ref"] == snapshot_ref:
            return item
    return None


def gate_projection(conn: sqlite3.Connection, issue_id: str, row: Any) -> dict[str, Any]:
    """读面投影：``gate_policy``（有效策略 + 来源）与 ``issue_gates``（当前结论）。"""
    plan = gate_plan(conn, row)
    snapshot = plan["snapshot_ref"]
    policy: dict[str, Any] = {}
    gates: dict[str, Any] = {}
    for gate_key in GATE_KEYS:
        info = plan[gate_key]
        policy[gate_key] = {
            "required": bool(info["required"]),
            "source": info["source"],
            "policy": info["policy"],
            "decider_uid": decider_of(row, gate_key),
        }
        latest = current_decision(conn, issue_id, gate_key, snapshot)
        gates[gate_key] = {
            "required": bool(info["required"]),
            "snapshot_ref": snapshot,
            "decision": (latest or {}).get("decision"),
            "decided_by": (latest or {}).get("decided_by", ""),
            "reason": (latest or {}).get("reason", ""),
            "decided_at_ms": (latest or {}).get("created_at_ms", 0),
            "evidence": (latest or {}).get("evidence", {}) if latest else {},
            "history": len(results_for(conn, issue_id, gate_key)),
        }
    return {
        "snapshot_ref": snapshot,
        "gate_policy": policy,
        "issue_gates": gates,
    }


__all__ = [
    "ACTION_GATE_SKIPPED",
    "ACTION_QA_PASSED",
    "ACTION_QA_REWORK",
    "ACTION_REVIEW_PASSED",
    "ACTION_REVIEW_REWORK",
    "CODE_INVALID_ARGUMENT",
    "CODE_NOT_QA",
    "CODE_NOT_REVIEWER",
    "CODE_OWNER_UNKNOWN",
    "CODE_QA_UID_REQUIRED",
    "CODE_REVIEWER_UID_REQUIRED",
    "CODE_REVIEW_NOT_PASSED",
    "CODE_SELF_QA",
    "CODE_SELF_REVIEW",
    "DECISIONS",
    "DECISION_PASS",
    "DECISION_REWORK",
    "DECISION_SKIPPED",
    "GATE_ENTRY_STATUSES",
    "GATE_KEYS",
    "GATE_QA",
    "GATE_REVIEW",
    "IssueGateError",
    "POLICIES",
    "POLICY_INHERIT",
    "POLICY_REQUIRE",
    "POLICY_SKIP",
    "STATUS_ACCEPTED",
    "STATUS_RESOLVED",
    "STATUS_REVIEWED",
    "append_result",
    "authorize_decider",
    "current_decision",
    "decider_of",
    "effective_gate",
    "gate_plan",
    "gate_projection",
    "normalize_policy",
    "policy_of",
    "project_switch_on",
    "require_deciders",
    "results_for",
    "serialize_evidence",
    "snapshot_ref_of",
]
