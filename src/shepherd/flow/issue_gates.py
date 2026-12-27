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
from typing import Any, Callable, Mapping

from . import _sqlite_guard as guard
from . import authz
from . import events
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
#: 策略变更事件（设计 §3.5 · 卡 7）：actor、old/new、reason、effective policy。
ACTION_GATE_POLICY_CHANGED = "issue.gate_policy_changed"
ACTION_PROJECT_GATE_POLICY_CHANGED = "project.gate_policy_changed"

#: 证据引用上限（与 ``lifecycle_actions.MAX_EVIDENCE_CHARS`` 同一口径）。
MAX_EVIDENCE_CHARS = 8192

#: 集成 PR 证据的结构化键（设计 lifecycle-and-execution-flow.md §3.6）：
#: PR 是 Issue 级集成产物，不是 Task / Flow 步骤 / 门禁状态；PR 引用挂在门禁结论的
#: ``evidence`` 上（``evidence.pr`` 单条 / ``evidence.prs`` 多条）。
PR_REF_FIELDS: tuple[str, ...] = (
    "repository",
    "number",
    "url",
    "head_sha",
    "base_ref",
    "merge_commit",
    "merged_at_ms",
    "state",
)
#: 单次门禁结论里允许的最大 PR 引用条数（多 PR 仍以 Issue 为整体单位过门）。
MAX_PR_REFS = 10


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


def normalize_project_switch(value: Any, *, field: str = "") -> bool:
    """项目级门禁开关归一（``bool`` / ``0`` / ``1``）；其余 ⇒ ``invalid_argument``。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise IssueGateError(
        CODE_INVALID_ARGUMENT,
        f"{field or '门禁开关'} 只能是 true / false，收到 {value!r}",
        field=field,
    )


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


def project_switch_of(row: Any, gate_key: str) -> bool:
    """读侧：项目行上的门禁开关值（缺列 / 脏值 ⇒ ``False`` = 关）。"""
    column = "review_required" if gate_key == GATE_REVIEW else "qa_required"
    return bool(_int(row, column)) if column in _keys(row) else False


def _effective_gate_from(
    row: Any,
    gate_key: str,
    *,
    switch_on: Callable[[str], bool],
    latest: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """``effective_gate`` 的纯计算部分（数据由调用方备好：批量读面复用同一份口径）。"""
    policy = policy_of(row, gate_key)
    if policy == POLICY_REQUIRE:
        info: dict[str, Any] = {
            "gate_key": gate_key, "required": True, "source": "issue", "policy": policy,
        }
    elif policy == POLICY_SKIP:
        info = {"gate_key": gate_key, "required": False, "source": "issue", "policy": policy}
    else:
        on = bool(switch_on(gate_key))
        info = {"gate_key": gate_key, "required": on, "source": "project", "policy": policy}
    info["skipped"] = False
    if latest is not None and latest.get("decision") == DECISION_SKIPPED:
        info["required"] = False
        info["skipped"] = True
        info["skip_reason"] = str(latest.get("reason") or "")
    return info


def effective_gate(conn: sqlite3.Connection, row: Any, gate_key: str) -> dict[str, Any]:
    """这一道门禁**现在**是否生效 + 来源（``issue`` / ``project``）。

    ``require`` ⇒ 生效；``skip`` ⇒ 不生效；``inherit`` ⇒ 取项目开关。

    🔴 **已跳过的门禁是历史事实**（设计 §3.5 规则 1 / 4）：当前交付快照上已有
    ``decision=skipped`` ⇒ 该门禁对本快照不再生效 —— 后续把项目开关打开、把 Issue
    覆盖改成 ``require`` 都**不追溯**（只对新 Issue 或显式 reopen 之后的快照生效）。
    ``skipped`` 标记由 :func:`record_skips` 写入（门禁被越过的那一刻）。
    """
    issue_id = _text(row, "id")
    latest: dict[str, Any] | None = None
    if issue_id and _has_table(conn):
        latest = current_decision(conn, issue_id, gate_key, snapshot_ref_of(row))
    return _effective_gate_from(
        row,
        gate_key,
        switch_on=lambda key: project_switch_on(conn, _text(row, "project_id"), key),
        latest=latest,
    )


def _gate_plan_from(
    row: Any,
    *,
    switch_on_of: Callable[[str], bool],
    latest_of: Callable[[str], Mapping[str, Any] | None],
) -> dict[str, Any]:
    """``gate_plan`` 的纯计算部分：项目开关与快照结论由调用方提供。"""
    return {
        "snapshot_ref": snapshot_ref_of(row),
        "review": _effective_gate_from(
            row, GATE_REVIEW, switch_on=switch_on_of, latest=latest_of(GATE_REVIEW)
        ),
        "qa": _effective_gate_from(
            row, GATE_QA, switch_on=switch_on_of, latest=latest_of(GATE_QA)
        ),
    }


def gate_plan(conn: sqlite3.Connection, row: Any) -> dict[str, Any]:
    """两道门禁的有效策略 + 当前交付快照。"""
    issue_id = _text(row, "id")
    table_ok = bool(issue_id and _has_table(conn))
    snapshot = snapshot_ref_of(row)
    return _gate_plan_from(
        row,
        switch_on_of=lambda key: project_switch_on(conn, _text(row, "project_id"), key),
        latest_of=lambda key: (
            current_decision(conn, issue_id, key, snapshot) if table_ok else None
        ),
    )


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
    maintainer_bypass: bool = False,
    role_authorized: bool | None = None,
) -> str:
    """判「这个人能不能判这道门禁」；返回该门禁的判定人 uid。

    ``maintainer_bypass``（0.5.4 · #406）：调用方已确认 actor 在项目里是
    **maintainer / owner 角色** —— 门禁判定的责任身份对维护者及以上不设限
    （不必是当前 ``reviewer_uid`` / ``qa_uid``）；此时 ``decided_by`` 记 actor 本人，
    **不**冒用槽位上那个人的身份。槽位本身仍必须存在（``*_uid_required`` 不变），
    与经办人的独立性判据（``self_review`` / ``self_qa``）也不变。

    ``role_authorized``（0.6.0 · #407 M1b）：调用方（``status_policy`` 策略引擎）
    已判过**角色矩阵**（``issue_roles`` 的 OR 匹配 / ``allow_any_developer`` /
    maintainer 旁路）。给 ``None`` = 没有策略上下文（直接调用生命周期服务的老
    调用点）⇒ 逐字保持 0.5.4 口径：只认槽位持有人（或 ``maintainer_bypass``）。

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
    if role_authorized is None:
        allowed = bool(maintainer_bypass) or slot == actor
    else:
        allowed = bool(role_authorized) or bool(maintainer_bypass)
    if not allowed:
        code = CODE_NOT_REVIEWER if gate_key == GATE_REVIEW else CODE_NOT_QA
        label = "Review" if gate_key == GATE_REVIEW else "QA"
        raise IssueGateError(
            code, f"只有当前 {label} 判定人能判这道门禁", gate_key=gate_key, decider_uid=slot
        )
    # 谁在判：策略引擎放行（角色持有人 / 维护者旁路）记 actor 本人 —— 默认矩阵里
    # 角色持有人就是槽位持有人，与 0.5.4 的 ``slot`` 逐字相同；不冒用别人的身份。
    decider = actor if (maintainer_bypass or role_authorized is not None) else slot

    assignee_uid = _text(row, "assignee")
    if not assignee_uid:
        raise IssueGateError(
            CODE_OWNER_UNKNOWN,
            "Issue 没有经办人登记，无法证明门禁判定的独立性",
            gate_key=gate_key,
            missing="assignee",
        )
    submitter_owner = authz.owner_uid_of(assignee_uid, conn=conn)
    decider_owner = str(actor_owner_uid or "").strip() or authz.owner_uid_of(decider, conn=conn)
    decision = authz.acceptance_independence(
        subjects.AuthzSubject(assignee_uid, submitter_owner),
        subjects.AuthzSubject(decider, decider_owner),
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
            decider_uid=decider,
            reason=decision.detail,
        )
    return decider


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


def _results_item(row: sqlite3.Row) -> dict[str, Any]:
    """``issue_gate_results`` 一行的投影（单条与批量读面共用同一解析）。"""
    try:
        evidence = json.loads(row["evidence_json"] or "{}")
    except (TypeError, ValueError):
        evidence = {}
    return {
        "gate_result_id": str(row["gate_result_id"] or ""),
        "gate_key": str(row["gate_key"] or ""),
        "decision": str(row["decision"] or ""),
        "decided_by": str(row["decided_by"] or ""),
        "reason": str(row["reason"] or ""),
        "evidence": evidence,
        "snapshot_ref": str(row["snapshot_ref"] or ""),
        "created_at_ms": _int(row, "created_at_ms"),
    }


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
    return [_results_item(row) for row in rows]


def current_decision(
    conn: sqlite3.Connection, issue_id: str, gate_key: str, snapshot_ref: str
) -> dict[str, Any] | None:
    """当前快照上该门禁的**最新**结论（没有 ⇒ ``None``；旧快照的 pass 不算）。"""
    for item in results_for(conn, issue_id, gate_key):
        if item["snapshot_ref"] == snapshot_ref:
            return item
    return None


def _latest_in(results: list[dict[str, Any]], snapshot_ref: str) -> dict[str, Any] | None:
    """``current_decision`` 的纯计算部分：结论列表已由调用方备好。"""
    for item in results:
        if item["snapshot_ref"] == snapshot_ref:
            return item
    return None


def extract_pr_refs(evidence: Any) -> list[dict[str, Any]]:
    """从门禁结论的 ``evidence`` 里提取**集成 PR 引用**（设计 §3.6）。

    PR 是 Issue 级集成产物（不是 Task / Flow 步骤 / 门禁状态），PR 引用挂在证据上：
    ``evidence.pr``（单条）或 ``evidence.prs``（多条，允许一 Issue 多 PR，仍以 Issue
    为整体单位过 Review / QA）。规范键见 :data:`PR_REF_FIELDS`。

    本函数只做**形状校验 + 规范提取**（不联网、不调仓库 API）—— 实际 PR 托管 API
    （合并 / 查状态）不在门禁内核范围。非法形状 ⇒ ``invalid_argument``（不静默忽略）。
    """
    if not isinstance(evidence, Mapping):
        return []
    raw: list[Any] = []
    single = evidence.get("pr")
    if single is not None:
        raw.append(single)
    many = evidence.get("prs")
    if many is not None:
        if not isinstance(many, (list, tuple)):
            raise IssueGateError(
                CODE_INVALID_ARGUMENT, "evidence.prs 必须是数组", field="evidence"
            )
        raw.extend(many)
    if not raw:
        return []
    if len(raw) > MAX_PR_REFS:
        raise IssueGateError(
            CODE_INVALID_ARGUMENT,
            f"evidence 里的 PR 引用最多 {MAX_PR_REFS} 条（收到 {len(raw)}）",
            field="evidence",
            limit=MAX_PR_REFS,
        )
    refs: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise IssueGateError(
                CODE_INVALID_ARGUMENT, "evidence.pr / evidence.prs[] 必须是对象", field="evidence"
            )
        ref: dict[str, Any] = {}
        for key in PR_REF_FIELDS:
            if key not in item or item[key] is None:
                continue
            value = item[key]
            ref[key] = value if isinstance(value, (int, bool)) else str(value)
        if not ref:
            raise IssueGateError(
                CODE_INVALID_ARGUMENT,
                f"PR 引用至少要有 {list(PR_REF_FIELDS)} 之一（url / number / merge_commit …）",
                field="evidence",
            )
        refs.append(ref)
    return refs


def _gate_at_position(status: str, gate_key: str, plan: Mapping[str, Any]) -> bool:
    """该门禁此刻是否处在「待判位置」（状态已走到它这一步、还没有结论）。

    - ``review``：``resolved``；
    - ``qa``：``reviewed``，或 ``resolved`` 且 Review 不生效（跳过 / 关闭）。
    """
    if gate_key == GATE_REVIEW:
        return status == STATUS_RESOLVED
    if status == STATUS_REVIEWED:
        return True
    return status == STATUS_RESOLVED and not bool(plan[GATE_REVIEW]["required"])


def record_skips(
    conn: sqlite3.Connection,
    issue_id: str,
    row: Any,
    *,
    actor_uid: str = "",
    actor_kind: str = "",
    actor_owner_uid: str = "",
    audit_actor_uid: str = "",
    reason: str = "",
    now_ms: int = 0,
    before_rev: int = 0,
    after_rev: int = 0,
    only_at_position: bool = False,
    gate_keys: tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """给**当前不生效**且尚未判定的门禁写 ``decision=skipped`` 结论 + ``issue.gate_skipped``。

    调用点是「门禁被越过的那一刻」：``in_progress -> resolved`` 之后 / 完成确认之前 /
    改 Issue 门禁策略之后（``only_at_position=True``）/ QA 从 ``resolved`` 直接 pass 时。
    ``skipped`` 记录 actor、reason 与当时有效策略来源（``project`` / ``issue``），
    状态**不**进入对应 pass 状态（设计 §3.5 规则 3）。

    幂等：``required`` 为真的跳过；本快照已有任何结论（pass / rework / skipped）的跳过
    —— 结论只追加、不回溯改写。
    """
    if not _has_table(conn):
        return []
    sid = str(issue_id or "").strip()
    if not sid:
        return []
    when = int(now_ms or guard.now_ms())
    snapshot = snapshot_ref_of(row)
    status = _text(row, "status").lower()
    plan = gate_plan(conn, row)
    keys = tuple(gate_keys) if gate_keys else GATE_KEYS
    recorded: list[dict[str, Any]] = []
    for gate_key in keys:
        if gate_key not in GATE_KEYS:
            continue
        info = plan[gate_key]
        if info["required"] or info.get("skipped"):
            continue
        if current_decision(conn, sid, gate_key, snapshot) is not None:
            continue
        if only_at_position and not _gate_at_position(status, gate_key, plan):
            continue
        source = str(info["source"] or "")
        policy = str(info["policy"] or "")
        why = str(reason or "").strip() or (
            f"gate not required (policy={policy}, source={source})"
        )
        evidence = {"policy": policy, "source": source}
        rid = append_result(
            conn,
            sid,
            gate_key,
            decision=DECISION_SKIPPED,
            decided_by=str(actor_uid or ""),
            reason=why,
            evidence=evidence,
            snapshot_ref=snapshot,
            now_ms=when,
        )
        effective = str(actor_uid or "").strip()
        real = str(audit_actor_uid or "").strip()
        payload: dict[str, Any] = {
            "gate_key": gate_key,
            "decision": DECISION_SKIPPED,
            "decided_by": effective,
            "snapshot_ref": snapshot,
            "reason": why,
            "source": source,
            "policy": policy,
            "gate_result_id": rid,
        }
        # #393：代理调用（人类以自己绑定的智能体身份）时，审计列记真实操作者，
        # effective 身份另记一格，事件单条自解释。
        if real and real != effective:
            payload["effective_uid"] = effective
        events.append(
            events.DomainEvent(
                action=ACTION_GATE_SKIPPED,
                resource_type=events.RESOURCE_TYPE_ISSUE,
                resource_id=sid,
                actor_uid=real or effective,
                actor_agent=str(actor_kind or ""),
                on_behalf=str(actor_owner_uid or ""),
                project_id=_text(row, "project_id"),
                before_rev=int(before_rev or 0),
                after_rev=int(after_rev or 0),
                payload=payload,
                occurred_at_ms=when,
            ),
            conn=conn,
        )
        recorded.append(
            {
                "gate_key": gate_key,
                "gate_result_id": rid,
                "decision": DECISION_SKIPPED,
                "reason": why,
                "source": source,
                "policy": policy,
            }
        )
    return recorded


def _projection_from_plan(
    row: Any,
    plan: Mapping[str, Any],
    *,
    latest_of: Callable[[str], Mapping[str, Any] | None],
    history_of: Callable[[str], int],
) -> dict[str, Any]:
    """``gate_projection`` 的纯计算部分（单条与批量读面共用同一投影形状）。"""
    snapshot = str(plan["snapshot_ref"])
    policy: dict[str, Any] = {}
    gates: dict[str, Any] = {}
    for gate_key in GATE_KEYS:
        info = plan[gate_key]
        policy[gate_key] = {
            "required": bool(info["required"]),
            "source": info["source"],
            "policy": info["policy"],
            "skipped": bool(info.get("skipped")),
            "decider_uid": decider_of(row, gate_key),
        }
        latest = latest_of(gate_key)
        gates[gate_key] = {
            "required": bool(info["required"]),
            "snapshot_ref": snapshot,
            "decision": (latest or {}).get("decision"),
            "decided_by": (latest or {}).get("decided_by", ""),
            "reason": (latest or {}).get("reason", ""),
            "decided_at_ms": (latest or {}).get("created_at_ms", 0),
            "evidence": (latest or {}).get("evidence", {}) if latest else {},
            "history": history_of(gate_key),
        }
    return {
        "snapshot_ref": snapshot,
        "gate_policy": policy,
        "issue_gates": gates,
    }


def gate_projection(conn: sqlite3.Connection, issue_id: str, row: Any) -> dict[str, Any]:
    """读面投影：``gate_policy``（有效策略 + 来源）与 ``issue_gates``（当前结论）。"""
    plan = gate_plan(conn, row)
    snapshot = plan["snapshot_ref"]
    results = {gate_key: results_for(conn, issue_id, gate_key) for gate_key in GATE_KEYS}
    return _projection_from_plan(
        row,
        plan,
        latest_of=lambda gate_key: _latest_in(results[gate_key], snapshot),
        history_of=lambda gate_key: len(results[gate_key]),
    )


def _batch_gate_inputs(
    conn: sqlite3.Connection, rows: list[Any]
) -> tuple[dict[str, dict[str, bool]], dict[str, dict[str, list[dict[str, Any]]]]]:
    """整批预取：项目门禁开关（1 条 SQL）+ 整批门禁结论（1 条 SQL）。"""
    project_ids: list[str] = []
    seen_projects: set[str] = set()
    issue_ids: list[str] = []
    seen_issues: set[str] = set()
    for row in rows:
        pid = _text(row, "project_id")
        if pid and pid not in seen_projects:
            seen_projects.add(pid)
            project_ids.append(pid)
        issue_id = _text(row, "id")
        if issue_id and issue_id not in seen_issues:
            seen_issues.add(issue_id)
            issue_ids.append(issue_id)

    switches: dict[str, dict[str, bool]] = {}
    if project_ids and guard.has_table(conn, "projects"):
        columns = guard.table_columns(conn, "projects")
        wanted = [name for name in ("review_required", "qa_required") if name in columns]
        if wanted:
            marks = ",".join("?" for _ in project_ids)
            select = ", ".join(["id", *wanted])
            try:
                for raw in conn.execute(
                    f"SELECT {select} FROM projects WHERE id IN ({marks})",
                    tuple(project_ids),
                ).fetchall():
                    pid = str(raw["id"] or "")
                    switches[pid] = {
                        GATE_REVIEW: bool(_int(raw, "review_required")),
                        GATE_QA: bool(_int(raw, "qa_required")),
                    }
            except sqlite3.Error:
                switches = {}

    results: dict[str, dict[str, list[dict[str, Any]]]] = {}
    if issue_ids and _has_table(conn):
        marks = ",".join("?" for _ in issue_ids)
        try:
            raw_rows = conn.execute(
                "SELECT gate_result_id, issue_id, gate_key, decision, decided_by, reason,"
                " evidence_json, snapshot_ref, created_at_ms FROM issue_gate_results"
                f" WHERE issue_id IN ({marks})"
                " ORDER BY created_at_ms DESC, rowid DESC",
                tuple(issue_ids),
            ).fetchall()
        except sqlite3.Error:
            raw_rows = []
        for raw in raw_rows:
            iid = str(raw["issue_id"] or "")
            gate_key = str(raw["gate_key"] or "")
            results.setdefault(iid, {}).setdefault(gate_key, []).append(_results_item(raw))
    return switches, results


def batch_gate_projections(
    conn: sqlite3.Connection, rows: list[Any]
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """整批 ``gate_projection``（同形状）+ 有效策略计划（供 ``current_responsible`` 复用）。

    查询次数不随 Issue 条数增长：项目开关 1 条 SQL + 门禁结论 1 条 SQL（两条都按
    整批 id 列表 ``IN`` 一次取全）。缺表 / 缺列 / 脏库 ⇒ 与单条读面同一口径（空结论、
    开关按关）。
    """
    switches, results = _batch_gate_inputs(conn, list(rows))
    plans: dict[str, dict[str, Any]] = {}
    projections: dict[str, dict[str, Any]] = {}
    for row in rows:
        issue_id = _text(row, "id")
        project_id = _text(row, "project_id")
        found = results.get(issue_id, {})
        snapshot = snapshot_ref_of(row)
        plan = _gate_plan_from(
            row,
            switch_on_of=lambda gate_key, _pid=project_id: bool(
                switches.get(_pid, {}).get(gate_key, False)
            ),
            latest_of=lambda gate_key, _found=found, _snapshot=snapshot: _latest_in(
                _found.get(gate_key, []), _snapshot
            ),
        )
        plans[issue_id] = plan
        projections[issue_id] = _projection_from_plan(
            row,
            plan,
            latest_of=lambda gate_key, _found=found, _snapshot=snapshot: _latest_in(
                _found.get(gate_key, []), _snapshot
            ),
            history_of=lambda gate_key, _found=found: len(_found.get(gate_key, [])),
        )
    return plans, projections


__all__ = [
    "ACTION_GATE_POLICY_CHANGED",
    "ACTION_GATE_SKIPPED",
    "ACTION_PROJECT_GATE_POLICY_CHANGED",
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
    "MAX_EVIDENCE_CHARS",
    "MAX_PR_REFS",
    "POLICIES",
    "POLICY_INHERIT",
    "POLICY_REQUIRE",
    "POLICY_SKIP",
    "PR_REF_FIELDS",
    "STATUS_ACCEPTED",
    "STATUS_RESOLVED",
    "STATUS_REVIEWED",
    "append_result",
    "authorize_decider",
    "batch_gate_projections",
    "current_decision",
    "decider_of",
    "effective_gate",
    "extract_pr_refs",
    "gate_plan",
    "gate_projection",
    "normalize_policy",
    "normalize_project_switch",
    "policy_of",
    "project_switch_of",
    "project_switch_on",
    "record_skips",
    "require_deciders",
    "results_for",
    "serialize_evidence",
    "snapshot_ref_of",
]
