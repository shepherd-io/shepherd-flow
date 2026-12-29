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
from . import status_policy
from . import subjects

# ── 门禁键 / 判定 / 策略 ──────────────────────────────────────────────────

GATE_REVIEW = "review"
GATE_QA = "qa"
GATE_KEYS: tuple[str, ...] = (GATE_REVIEW, GATE_QA)

#: 0.8.3 · #510：判定人来源（落 ``issue_gate_results.decider_source`` 与门禁事件）。
DECIDER_SOURCE_SLOT = "slot"
DECIDER_SOURCE_ASSIGNEE_FALLBACK = "assignee_fallback"
DECIDER_SOURCE_NONE = "none"
DECIDER_SOURCES: tuple[str, ...] = (
    DECIDER_SOURCE_SLOT,
    DECIDER_SOURCE_ASSIGNEE_FALLBACK,
    DECIDER_SOURCE_NONE,
)

DECISION_PASS = "pass"
DECISION_REWORK = "rework"
DECISION_SKIPPED = "skipped"
DECISIONS: tuple[str, ...] = (DECISION_PASS, DECISION_REWORK, DECISION_SKIPPED)

#: 0.8.3 · #434 M1：结论 provenance（落 ``issue_gate_results.verdict_origin``）。
#: ``gate`` = 门禁位置上的真实判定（含 ``skipped``）；``late`` = ``done`` 之后经
#: late-verdicts 端点补记的 ``pass``。老行缺列 / 脏值 fail closed ⇒ ``gate``。
VERDICT_ORIGIN_GATE = "gate"
VERDICT_ORIGIN_LATE = "late"
VERDICT_ORIGINS: tuple[str, ...] = (VERDICT_ORIGIN_GATE, VERDICT_ORIGIN_LATE)

#: 服务端注入的保留证据键（0.8.3 · #434 M1）：客户端不得自带（400），
#: 落库值只作审计补充 —— provenance 判定的唯一真源是 ``verdict_origin`` 列。
RESERVED_EVIDENCE_KEY = "late_verdict"

#: 0.8.3 · #434 M2：late 行审计标记里 ``previous_decision`` 的合法取值
#: （``none`` = 补记前该快照上无结论）。读面 ``late_previous_decision`` 只在这集合内取值。
LATE_PREVIOUS_DECISIONS: tuple[str, ...] = ("skipped", "none")

POLICY_INHERIT = "inherit"
POLICY_REQUIRE = "require"
POLICY_SKIP = "skip"
POLICIES: tuple[str, ...] = (POLICY_INHERIT, POLICY_REQUIRE, POLICY_SKIP)

#: 门禁 pass 之后进入的状态（设计 §3）。
STATUS_RESOLVED = "resolved"
STATUS_REVIEWED = "reviewed"
STATUS_ACCEPTED = "accepted"
#: 唯一终态（0.8.3 · #434 M2：只在 ``missing_verdict`` 派生里读，不写）。
STATUS_DONE = "done"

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
    """该门禁的判定人槽位（空串 = 未指定）。纯旧列读取（低层 / 兼容用）。

    0.8.3 · #510：判定与投影不再直接用它 —— 有效判定人走 :func:`effective_decider`
    （``issue_roles`` 优先 + ``self_ok`` 经办人兜底）。
    """
    return _text(row, slot_column(gate_key))


# ── 有效判定人（0.8.3 · #510，单一真源）──────────────────────────────────────

def decider_role_key(gate_key: str) -> str:
    """门禁 → Issue 级角色 key（``review``→``reviewer``，``qa``→``qa``）。"""
    return status_policy.ROLE_REVIEWER if gate_key == GATE_REVIEW else status_policy.ROLE_QA


def normalize_decider_mode(value: Any) -> str:
    """判定人模式归一（展示 / 投影用：缺值 / 脏值一律 ``independent``，绝不放宽）。"""
    text = str(value or "").strip()
    return text if text in status_policy.VALID_DECIDER_MODES else status_policy.DECIDER_MODE_INDEPENDENT


def _policy_gate_modes(conn: sqlite3.Connection | None, policy_key: str) -> dict[str, str]:
    """按策略 key 读两列判定人模式（**展示用容错读**：缺表 / 缺行 / 缺列 / 脏值 ⇒ ``independent``）。"""
    modes: dict[str, str] = {
        gate: status_policy.DECIDER_MODE_INDEPENDENT for gate in GATE_KEYS
    }
    if conn is None or not guard.has_table(conn, "workflow_policies"):
        return modes
    try:
        columns = guard.table_columns(conn, "workflow_policies")
        wanted = [
            (gate, status_policy.DECIDER_MODE_COLUMNS[gate])
            for gate in GATE_KEYS
            if status_policy.DECIDER_MODE_COLUMNS[gate] in columns
        ]
        if not wanted:
            return modes
        select = ", ".join(column for _gate, column in wanted)
        found = conn.execute(
            f"SELECT {select} FROM workflow_policies WHERE policy_key = ?",
            (str(policy_key or ""),),
        ).fetchone()
    except sqlite3.Error:
        return modes
    if found is None:
        return modes
    for index, (gate, _column) in enumerate(wanted):
        try:
            raw = str(found[index] or "").strip()
        except (IndexError, KeyError):
            raw = ""
        modes[gate] = normalize_decider_mode(raw)
    return modes


def decider_modes_for_row(
    conn: sqlite3.Connection | None,
    row: Any,
    *,
    cache: dict[str, dict[str, str]] | None = None,
) -> dict[str, str]:
    """该 Issue 所绑策略（``workflow_policy_key``，空 ⇒ ``default``）的两道门禁模式。

    ``cache``（关键字可选，按 ``policy_key`` 缓存，批量读面共用一份）给了就复用 ——
    绝不逐行 ``load_policy``（策略配置校验重）；容错读，缺列 / 脏值 ⇒ ``independent``。
    """
    key = status_policy.policy_key_of(row) or status_policy.DEFAULT_POLICY_KEY
    if cache is not None and key in cache:
        return cache[key]
    modes = _policy_gate_modes(conn, key)
    if cache is not None:
        cache[key] = modes
    return modes


def _decider_from_parts(
    row: Any, gate_key: str, *, mode: str, issue_role_uid: str = ""
) -> tuple[str, str]:
    """有效判定人的纯计算：``issue_roles`` 显式行 > 旧列 >（仅 ``self_ok``）经办人 > 空。"""
    slot = str(issue_role_uid or "").strip() or decider_of(row, gate_key)
    if slot:
        return slot, DECIDER_SOURCE_SLOT
    if normalize_decider_mode(mode) == status_policy.DECIDER_MODE_SELF_OK:
        assignee = _text(row, "assignee")
        if assignee:
            return assignee, DECIDER_SOURCE_ASSIGNEE_FALLBACK
    return "", DECIDER_SOURCE_NONE


def _issue_role_slots(
    conn: sqlite3.Connection | None, row: Any
) -> dict[str, str]:
    """两道门禁角色的**显式**负责人（``issue_roles`` 优先 → 旧列；不兜底）。"""
    iid = _text(row, "id")
    out: dict[str, str] = {}
    for gate_key in GATE_KEYS:
        role_key = decider_role_key(gate_key)
        out[role_key] = status_policy.explicit_role_assignee(
            conn, row, role_key, issue_id=iid
        )
    return out


def effective_decider(
    conn: sqlite3.Connection | None,
    row: Any,
    gate_key: str,
    *,
    modes: Mapping[str, str] | None = None,
    role_slots: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """该门禁的**有效**判定人 ``(uid, source)``（0.8.3 · #510 单一真源）。

    解析顺序（设计 §4.1）：

    1. ``issue_roles`` 对应角色行（非空）⇒ ``(uid, "slot")``；
    2. 旧列 ``issues.reviewer_uid`` / ``qa_uid``（非空）⇒ ``(uid, "slot")``；
    3. 两者都空、且策略该门禁 ``mode == self_ok``、且 ``issues.assignee`` 非空
       ⇒ ``(assignee, "assignee_fallback")``；
    4. 否则 ``("", "none")``。

    ``modes`` / ``role_slots``（关键字可选）：调用方（``gate_plan`` / 批量读面）已备好
    的缓存，避免逐行查库；不给 ⇒ 按 Issue 行现读。
    """
    key = str(gate_key or "").strip().lower()
    if key not in GATE_KEYS:
        return "", DECIDER_SOURCE_NONE
    mode_map = modes if modes is not None else decider_modes_for_row(conn, row)
    mode = normalize_decider_mode(mode_map.get(key))
    role_key = decider_role_key(key)
    if role_slots is not None:
        issue_role_uid = str(role_slots.get(role_key) or "").strip()
    else:
        issue_role_uid = status_policy.explicit_role_assignee(
            conn, row, role_key, issue_id=_text(row, "id")
        )
    return _decider_from_parts(row, key, mode=mode, issue_role_uid=issue_role_uid)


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


def configured_required(
    row: Any, gate_key: str, *, switch_on: Callable[[str], bool]
) -> tuple[bool, str, str]:
    """该门禁**配置层**是否生效 → ``(required, policy, source)``（0.8.3 · #434 M1）。

    只看策略：``require`` ⇒ 生效（source=issue）；``skip`` ⇒ 不生效（source=issue）；
    ``inherit`` ⇒ 取项目开关（source=project）。**不看** skipped 历史覆盖 ——
    「当前快照上已 skipped」是历史事实（:func:`effective_gate` 的 ``required``
    会被它覆盖成 False），而 late verdict 的准入判的是「这道门现在还被要求吗」。
    """
    policy = policy_of(row, gate_key)
    if policy == POLICY_REQUIRE:
        return True, policy, "issue"
    if policy == POLICY_SKIP:
        return False, policy, "issue"
    return bool(switch_on(gate_key)), policy, "project"


def _effective_gate_from(
    row: Any,
    gate_key: str,
    *,
    switch_on: Callable[[str], bool],
    latest: Mapping[str, Any] | None,
    decider_uid: str = "",
    decider_source: str = DECIDER_SOURCE_NONE,
    decider_mode: str = status_policy.DECIDER_MODE_INDEPENDENT,
) -> dict[str, Any]:
    """``effective_gate`` 的纯计算部分（数据由调用方备好：批量读面复用同一份口径）。

    0.8.3 · #510：每道门禁 info 同时带**有效判定人**三字段（``decider_uid`` /
    ``decider_source`` / ``decider_mode``）—— 读面与判定同源，不再各自调 ``decider_of``。
    """
    is_required, policy, source = configured_required(row, gate_key, switch_on=switch_on)
    info: dict[str, Any] = {
        "gate_key": gate_key,
        "required": is_required,
        "source": source,
        "policy": policy,
        # 0.8.3 · #434 M2：**配置层**是否生效（`require`，或 `inherit` + 项目开关）——
        # 纯策略口径，不看 skipped 历史覆盖（`required` 仍含覆盖，语义一字不变）。
        "configured_required": is_required,
    }
    info["skipped"] = False
    if latest is not None and latest.get("decision") == DECISION_SKIPPED:
        info["required"] = False
        info["skipped"] = True
        info["skip_reason"] = str(latest.get("reason") or "")
    info["decider_uid"] = str(decider_uid or "")
    info["decider_source"] = str(decider_source or DECIDER_SOURCE_NONE)
    info["decider_mode"] = normalize_decider_mode(decider_mode)
    return info


def effective_gate(
    conn: sqlite3.Connection,
    row: Any,
    gate_key: str,
    *,
    modes: Mapping[str, str] | None = None,
    role_slots: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """这一道门禁**现在**是否生效 + 来源（``issue`` / ``project``）+ 有效判定人。

    ``require`` ⇒ 生效；``skip`` ⇒ 不生效；``inherit`` ⇒ 取项目开关。

    🔴 **已跳过的门禁是历史事实**（设计 §3.5 规则 1 / 4）：当前交付快照上已有
    ``decision=skipped`` ⇒ 该门禁对本快照不再生效 —— 后续把项目开关打开、把 Issue
    覆盖改成 ``require`` 都**不追溯**（只对新 Issue 或显式 reopen 之后的快照生效）。
    ``skipped`` 标记由 :func:`record_skips` 写入（门禁被越过的那一刻）。

    ``modes`` / ``role_slots``（关键字可选）：调用方批量复用时的缓存（见
    :func:`decider_modes_for_row` / :func:`_issue_role_slots`）。
    """
    issue_id = _text(row, "id")
    latest: dict[str, Any] | None = None
    if issue_id and _has_table(conn):
        latest = current_decision(conn, issue_id, gate_key, snapshot_ref_of(row))
    key = str(gate_key or "").strip().lower()
    mode_map = modes if modes is not None else decider_modes_for_row(conn, row)
    mode = normalize_decider_mode(mode_map.get(key))
    uid, source = effective_decider(
        conn, row, key, modes=mode_map, role_slots=role_slots
    )
    return _effective_gate_from(
        row,
        gate_key,
        switch_on=lambda g: project_switch_on(conn, _text(row, "project_id"), g),
        latest=latest,
        decider_uid=uid,
        decider_source=source,
        decider_mode=mode,
    )


def _gate_plan_from(
    row: Any,
    *,
    switch_on_of: Callable[[str], bool],
    latest_of: Callable[[str], Mapping[str, Any] | None],
    modes: Mapping[str, str] | None = None,
    role_slots: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """``gate_plan`` 的纯计算部分：项目开关 / 快照结论 / 策略模式由调用方备好。"""
    mode_map = modes or {}
    slots = role_slots or {}
    plan: dict[str, Any] = {"snapshot_ref": snapshot_ref_of(row)}
    for gate_key in GATE_KEYS:
        mode = normalize_decider_mode(mode_map.get(gate_key))
        uid, source = _decider_from_parts(
            row,
            gate_key,
            mode=mode,
            issue_role_uid=str(slots.get(decider_role_key(gate_key)) or ""),
        )
        plan[gate_key] = _effective_gate_from(
            row,
            gate_key,
            switch_on=switch_on_of,
            latest=latest_of(gate_key),
            decider_uid=uid,
            decider_source=source,
            decider_mode=mode,
        )
    return plan


def gate_plan(conn: sqlite3.Connection, row: Any) -> dict[str, Any]:
    """两道门禁的有效策略 + 当前交付快照 + 有效判定人（读面 / 判定同一真源）。"""
    issue_id = _text(row, "id")
    table_ok = bool(issue_id and _has_table(conn))
    snapshot = snapshot_ref_of(row)
    modes = decider_modes_for_row(conn, row)
    role_slots = _issue_role_slots(conn, row)
    return _gate_plan_from(
        row,
        switch_on_of=lambda key: project_switch_on(conn, _text(row, "project_id"), key),
        latest_of=lambda key: (
            current_decision(conn, issue_id, key, snapshot) if table_ok else None
        ),
        modes=modes,
        role_slots=role_slots,
    )


def require_deciders(conn: sqlite3.Connection, row: Any) -> None:
    """``in_progress -> resolved`` 的前置：生效的门禁必须有**有效**判定人。

    0.8.3 · #510：判据从「槽位非空」改为「:func:`effective_decider` 非空」——
    ``self_ok`` 且经办人非空时由经办人兜底，不再报 ``*_uid_required``。

    Raises:
        IssueGateError: ``reviewer_uid_required`` / ``qa_uid_required``
            （details 带 ``decider_mode`` 与 ``assignee_present``）。
    """
    modes = decider_modes_for_row(conn, row)
    role_slots = _issue_role_slots(conn, row)
    for gate_key in GATE_KEYS:
        info = effective_gate(conn, row, gate_key, modes=modes, role_slots=role_slots)
        if not info["required"]:
            continue
        if info.get("decider_uid"):
            continue
        code = CODE_REVIEWER_UID_REQUIRED if gate_key == GATE_REVIEW else CODE_QA_UID_REQUIRED
        label = "Review" if gate_key == GATE_REVIEW else "QA"
        raise IssueGateError(
            code,
            f"{label} 门禁生效但没有指定判定人（{slot_column(gate_key)} 为空）",
            gate_key=gate_key,
            snapshot_ref=snapshot_ref_of(row),
            decider_mode=info.get("decider_mode", status_policy.DECIDER_MODE_INDEPENDENT),
            assignee_present=bool(_text(row, "assignee")),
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
) -> dict[str, Any]:
    """判「这个人能不能判这道门禁」；返回本次判定事实（0.8.3 · #510）。

    ``maintainer_bypass``（0.5.4 · #406）：调用方已确认 actor 在项目里是
    **maintainer / owner 角色** —— 门禁判定的责任身份对维护者及以上不设限
    （不必是当前 ``reviewer_uid`` / ``qa_uid``）；此时 ``decided_by`` 记 actor 本人，
    **不**冒用槽位上那个人的身份。槽位本身仍必须存在（``*_uid_required`` 不变），
    与经办人的独立性判据（``self_review`` / ``self_qa``）也不变。

    ``role_authorized``（0.6.0 · #407 M1b）：调用方（``status_policy`` 策略引擎）
    已判过**角色矩阵**（``issue_roles`` 的 OR 匹配 / ``allow_any_developer`` /
    maintainer 旁路）。给 ``None`` = 没有策略上下文（直接调用生命周期服务的老
    调用点）⇒ 逐字保持 0.5.4 口径：只认槽位持有人（或 ``maintainer_bypass``）。

    0.8.3 · #510 判定人模式（``workflow_policies.gate_deciders``）：

    - 判定人槽位走 :func:`effective_decider`（``issue_roles`` > 旧列 > （仅
      ``self_ok``）经办人 > 空）；空 ⇒ ``*_uid_required``（details 带
      ``decider_mode`` / ``assignee_present``）。
    - ``independent``（默认）：逐字保持既有独立性判据 —— ``authz.acceptance_independence``
      （owner 级）不通过 ⇒ ``self_review`` / ``self_qa`` 或 ``owner_unknown``。
    - ``self_ok``：**显式解析**双方 ``owner_uid``（不调 ``acceptance_independence``，
      避免它的「同 uid 先返回 denied」短路把 ``owner_unknown`` 吞掉）；任一方解析不出
      ⇒ ``owner_unknown``（与 ``independent`` 同判、不放宽）；都解析得出 ⇒ 免除「同一
      责任主体」拒绝，``self_decided = (decider == assignee) or (owner 相同)``。
    - 项目角色门槛（``>= developer``）、maintainer 旁路、``decided_by`` 记实际下判人
      全部不变。

    Returns:
        ``{"decider": str, "decider_source": "slot" | "assignee_fallback",
        "decider_mode": "independent" | "self_ok", "self_decided": bool}``
        —— ``decider`` 是实际下判人（= ``decided_by`` 落库值）。

    Raises:
        IssueGateError: ``reviewer_uid_required`` / ``qa_uid_required`` /
            ``not_reviewer`` / ``not_qa`` / ``self_review`` / ``self_qa`` /
            ``owner_unknown``。
    """
    actor = str(actor_uid or "").strip()
    key = str(gate_key or "").strip().lower()
    mode = status_policy.DECIDER_MODE_INDEPENDENT
    source = DECIDER_SOURCE_NONE
    slot = ""
    if key in GATE_KEYS:
        mode = normalize_decider_mode(decider_modes_for_row(conn, row).get(key))
        slot, source = effective_decider(conn, row, key)
    if not slot:
        code = CODE_REVIEWER_UID_REQUIRED if gate_key == GATE_REVIEW else CODE_QA_UID_REQUIRED
        raise IssueGateError(
            code,
            f"门禁没有指定判定人（{slot_column(gate_key)} 为空）",
            gate_key=gate_key,
            decider_mode=mode,
            assignee_present=bool(_text(row, "assignee")),
        )
    if role_authorized is None:
        allowed = bool(maintainer_bypass) or slot == actor
    else:
        allowed = bool(role_authorized) or bool(maintainer_bypass)
    if not allowed:
        code = CODE_NOT_REVIEWER if gate_key == GATE_REVIEW else CODE_NOT_QA
        label = "Review" if gate_key == GATE_REVIEW else "QA"
        raise IssueGateError(
            code,
            f"只有当前 {label} 判定人能判这道门禁",
            gate_key=gate_key,
            decider_uid=slot,
            decider_mode=mode,
            decider_source=source,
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
            decider_mode=mode,
            decider_source=source,
        )
    submitter_owner = authz.owner_uid_of(assignee_uid, conn=conn)
    decider_owner = str(actor_owner_uid or "").strip() or authz.owner_uid_of(decider, conn=conn)

    if mode == status_policy.DECIDER_MODE_SELF_OK:
        # 身份可证明性硬失败（与 independent 同判）：显式解析，绝不被同 uid 短路吞掉。
        if not submitter_owner or not decider_owner:
            missing = [
                f"{label}={uid}"
                for label, uid, owner in (
                    ("assignee", assignee_uid, submitter_owner),
                    ("decider", decider, decider_owner),
                )
                if not owner
            ]
            raise IssueGateError(
                CODE_OWNER_UNKNOWN,
                "无法解析经办人或判定人的责任主体，独立性不可证明",
                gate_key=gate_key,
                assignee_uid=assignee_uid,
                decider_uid=decider,
                decider_mode=mode,
                decider_source=source,
                reason="owner_uid 不可得: " + ",".join(missing),
            )
        self_decided = (decider == assignee_uid) or (submitter_owner == decider_owner)
        return {
            "decider": decider,
            "decider_source": source,
            "decider_mode": mode,
            "self_decided": bool(self_decided),
        }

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
            decider_mode=mode,
            decider_source=source,
            reason=decision.detail,
        )
    return {
        "decider": decider,
        "decider_source": source,
        "decider_mode": mode,
        "self_decided": False,
    }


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


def reject_reserved_evidence_key(evidence: Any) -> None:
    """客户端 evidence 不得自带服务端保留键 ``late_verdict``（0.8.3 · #434 M1）。

    provenance 的判定真源是 ``issue_gate_results.verdict_origin`` 列；``late_verdict``
    只是服务端写入的审计补充。客户端自带该键 ⇒ 400 ``invalid_argument``
    （``reason=reserved_evidence_key``）—— 不允许伪造 provenance。
    """
    payload: Any = evidence
    if isinstance(evidence, str) and evidence.strip():
        try:
            payload = json.loads(evidence.strip())
        except (TypeError, ValueError):
            payload = None
    if isinstance(payload, Mapping) and RESERVED_EVIDENCE_KEY in payload:
        raise IssueGateError(
            CODE_INVALID_ARGUMENT,
            f"evidence 不能自带保留键 {RESERVED_EVIDENCE_KEY}（由服务端注入）",
            field="evidence",
            reason="reserved_evidence_key",
        )


def require_evidence(evidence: Any) -> None:
    """late verdict 的 ``evidence`` 必填非空（对象非空 / 字符串非空白）。

    Raises:
        IssueGateError: ``invalid_argument``（``field=evidence`` /
            ``reason=evidence_required``）。
    """
    if isinstance(evidence, Mapping):
        if evidence:
            return
    elif isinstance(evidence, str) and evidence.strip():
        return
    raise IssueGateError(
        CODE_INVALID_ARGUMENT,
        "late verdict 必须给出 evidence（PR / URL / 说明引用，不能空口盖章）",
        field="evidence",
        reason="evidence_required",
    )


def attach_late_marker(evidence: Any, marker: Mapping[str, Any]) -> dict[str, Any]:
    """把服务端 ``late_verdict`` 审计标记合入证据对象（不改调用方对象）。"""
    base: dict[str, Any] = {}
    if isinstance(evidence, Mapping):
        base = dict(evidence)
    elif isinstance(evidence, str) and evidence.strip():
        text = evidence.strip()
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            parsed = None
        base = dict(parsed) if isinstance(parsed, dict) else {"ref": text}
    base[RESERVED_EVIDENCE_KEY] = dict(marker)
    return base


def normalize_verdict_origin(value: Any) -> str:
    """provenance 归一（缺值 / 脏值一律 ``gate`` —— fail closed，绝不当成 late）。"""
    text = str(value or "").strip().lower()
    return text if text in VERDICT_ORIGINS else VERDICT_ORIGIN_GATE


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
    decider_source: str = DECIDER_SOURCE_SLOT,
    decider_mode: str = status_policy.DECIDER_MODE_INDEPENDENT,
    self_decided: bool | int = False,
    verdict_origin: str = VERDICT_ORIGIN_GATE,
) -> str:
    """追加一条门禁结论（**只 INSERT**）；返回 ``gate_result_id``。

    库层触发器拒 UPDATE / DELETE（应用层不假设触发器在，触发器也不假设应用层先查过）。

    0.8.3 · #510 审计三列（默认 = 老行为，老调用点不破）：
    ``decider_source``（``slot`` | ``assignee_fallback``）、
    ``decider_mode``（``independent`` | ``self_ok``）、``self_decided``（0/1）。

    0.8.3 · #434 M1：``verdict_origin``（``gate`` | ``late``，默认 ``gate``）——
    正常门禁判定与 ``record_skips`` 保持 ``gate``；late-verdicts 端点写 ``late``。
    """
    key = str(gate_key or "").strip().lower()
    if key not in GATE_KEYS:
        raise IssueGateError(CODE_INVALID_ARGUMENT, f"未知门禁键：{gate_key!r}", allowed=list(GATE_KEYS))
    verdict = str(decision or "").strip().lower()
    if verdict not in DECISIONS:
        raise IssueGateError(
            CODE_INVALID_ARGUMENT, f"门禁判定只能是 {list(DECISIONS)}，收到 {decision!r}"
        )
    origin = str(verdict_origin or VERDICT_ORIGIN_GATE).strip().lower()
    if origin not in VERDICT_ORIGINS:
        raise IssueGateError(
            CODE_INVALID_ARGUMENT,
            f"verdict_origin 只能是 {list(VERDICT_ORIGINS)}，收到 {verdict_origin!r}",
        )
    if not _has_table(conn):
        raise IssueGateError(
            CODE_INVALID_ARGUMENT,
            "当前库没有 issue_gate_results 表（先跑迁移 054 / ensure_schema）",
            gate_key=key,
        )
    rid = str(gate_result_id or "").strip() or f"igr-{uuid.uuid4().hex[:16]}"
    source = str(decider_source or DECIDER_SOURCE_SLOT).strip()
    if source not in DECIDER_SOURCES:
        source = DECIDER_SOURCE_SLOT
    mode = normalize_decider_mode(decider_mode)
    conn.execute(
        "INSERT INTO issue_gate_results (gate_result_id, issue_id, gate_key, decision,"
        " decided_by, reason, evidence_json, snapshot_ref, created_at_ms,"
        " decider_source, decider_mode, self_decided, verdict_origin)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
            source,
            mode,
            1 if self_decided else 0,
            origin,
        ),
    )
    return rid


def _results_item(row: sqlite3.Row) -> dict[str, Any]:
    """``issue_gate_results`` 一行的投影（单条与批量读面共用同一解析）。

    0.8.3 · #510：带 ``decider_source`` / ``decider_mode`` / ``self_decided``；
    老行（074 之前）读回 ``slot`` / ``independent`` / ``false``。

    0.8.3 · #434 M1：带 ``verdict_origin``（``gate`` | ``late``；老行缺列 / 脏值
    读回 ``gate``，绝不当成 late）与派生 ``late`` 布尔。

    0.8.3 · #434 M2：带 ``late_previous_decision``（``skipped`` | ``none``；非 late
    行 / 老行 / 缺标记 ⇒ ``""``）—— ``late`` 只认 ``verdict_origin`` **列**（不解析
    evidence），标记里的 ``previous_decision`` 只在这行确实是 late 时才读。
    """
    try:
        evidence = json.loads(row["evidence_json"] or "{}")
    except (TypeError, ValueError):
        evidence = {}
    source = _text(row, "decider_source") or DECIDER_SOURCE_SLOT
    if source not in DECIDER_SOURCES:
        source = DECIDER_SOURCE_SLOT
    origin = normalize_verdict_origin(_text(row, "verdict_origin"))
    item = {
        "gate_result_id": str(row["gate_result_id"] or ""),
        "gate_key": str(row["gate_key"] or ""),
        "decision": str(row["decision"] or ""),
        "decided_by": str(row["decided_by"] or ""),
        "reason": str(row["reason"] or ""),
        "evidence": evidence,
        "snapshot_ref": str(row["snapshot_ref"] or ""),
        "created_at_ms": _int(row, "created_at_ms"),
        "decider_source": source,
        "decider_mode": normalize_decider_mode(_text(row, "decider_mode")),
        "self_decided": bool(_int(row, "self_decided")),
        "verdict_origin": origin,
        "late": origin == VERDICT_ORIGIN_LATE,
    }
    item["late_previous_decision"] = late_previous_decision_of(item)
    return item


def late_previous_decision_of(item: Mapping[str, Any] | None) -> str:
    """结论行「补记前该快照上该门禁的结论」：``skipped`` | ``none``（其余 ⇒ ``""``）。

    只认 **late 行**（``late=True``，来源是 ``verdict_origin`` 列）里服务端注入的
    ``evidence.late_verdict.previous_decision``；普通门禁结论 / 老行 / 缺标记一律
    ``""`` —— evidence 里的同名键不是 provenance 判据。
    """
    if not item or not item.get("late"):
        return ""
    evidence = item.get("evidence")
    if not isinstance(evidence, Mapping):
        return ""
    marker = evidence.get(RESERVED_EVIDENCE_KEY)
    if not isinstance(marker, Mapping):
        return ""
    value = str(marker.get("previous_decision") or "").strip().lower()
    return value if value in LATE_PREVIOUS_DECISIONS else ""


def _result_extra_columns(conn: sqlite3.Connection) -> str:
    """结论行读面共用的追加列（``results_for`` / 批量读面同源）：缺列 ⇒ 常量默认值。

    ``decider_*`` / ``self_decided`` 是 074（#510）的审计列，``verdict_origin`` 是
    075（#434 M1）的 provenance 列 —— 老库读回 ``slot`` / ``independent`` / ``0`` /
    ``gate``（绝不把缺列当成 late）。
    """
    columns = guard.table_columns(conn, "issue_gate_results")
    extra = [
        name if name in columns else f"'' AS {name}"
        for name in ("decider_source", "decider_mode", "verdict_origin")
    ]
    extra.append("self_decided" if "self_decided" in columns else "0 AS self_decided")
    return ", ".join(extra)


def results_for(
    conn: sqlite3.Connection, issue_id: str, gate_key: str | None = None
) -> list[dict[str, Any]]:
    """该 Issue 的门禁结论历史（**倒序**：最新在前）；表不在 ⇒ 空表。"""
    if not _has_table(conn):
        return []
    sql = (
        "SELECT gate_result_id, issue_id, gate_key, decision, decided_by, reason,"
        " evidence_json, snapshot_ref, created_at_ms, " + _result_extra_columns(conn)
        + " FROM issue_gate_results WHERE issue_id = ?"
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
    """``gate_projection`` 的纯计算部分（单条与批量读面共用同一投影形状）。

    0.8.3 · #434 M2：派生读面加法（既有字段语义一字不变）——

    - ``gate_policy[gate].configured_required``：**配置层**是否生效（``require``，或
      ``inherit`` + 项目开关；不看 skipped 历史覆盖）。``required`` 仍含 skipped 覆盖。
    - ``issue_gates[gate].late`` / ``late_previous_decision``：当前快照最新结论是不是
      事后补记（``late`` 只认 ``verdict_origin`` 列）。
    - ``issue_gates[gate].missing_verdict``：``done`` 未归档 + 配置层生效 + 当前快照
      无任何结论 —— 只读派生，用来发现「门禁事后开启但还没人补判」的缺口。
    """
    snapshot = str(plan["snapshot_ref"])
    unsettled_done = (
        _text(row, "status").lower() == STATUS_DONE and not _text(row, "archived_at")
    )
    policy: dict[str, Any] = {}
    gates: dict[str, Any] = {}
    for gate_key in GATE_KEYS:
        info = plan[gate_key]
        configured = bool(info.get("configured_required", info["required"]))
        policy[gate_key] = {
            "required": bool(info["required"]),
            "source": info["source"],
            "policy": info["policy"],
            "skipped": bool(info.get("skipped")),
            "configured_required": configured,
            # 0.8.3 · #510：有效判定人（Issue 级角色 > 旧列 > self_ok 经办人 > 空）
            # 与它的来源 / 策略模式；全部取自 plan，不再各自调 decider_of。
            "decider_uid": str(info.get("decider_uid") or ""),
            "decider_source": str(info.get("decider_source") or DECIDER_SOURCE_NONE),
            "decider_mode": normalize_decider_mode(info.get("decider_mode")),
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
            "late": bool((latest or {}).get("late")),
            "late_previous_decision": late_previous_decision_of(latest),
            "missing_verdict": bool(unsettled_done and configured and latest is None),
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
) -> dict[str, Any]:
    """整批预取（每条都只 1 条 SQL，不随 Issue 条数增长）：

    - 项目门禁开关（``projects``）；
    - 整批门禁结论（``issue_gate_results``）；
    - 策略门禁判定人模式（``workflow_policies``，按 ``workflow_policy_key``）；
    - Issue 级显式门禁角色（``issue_roles`` 的 ``reviewer`` / ``qa`` 行）。

    0.8.3 · #510：后两项供 :func:`_gate_plan_from` 计算有效判定人（与单条
    ``gate_plan`` 同源），绝不逐行 ``load_policy``；缺表 / 缺列 / 脏值 ⇒ 与单条读面
    同一口径（模式按 ``independent``、角色按旧列）。
    """
    project_ids: list[str] = []
    seen_projects: set[str] = set()
    issue_ids: list[str] = []
    seen_issues: set[str] = set()
    policy_keys: list[str] = []
    seen_policies: set[str] = set()
    for row in rows:
        pid = _text(row, "project_id")
        if pid and pid not in seen_projects:
            seen_projects.add(pid)
            project_ids.append(pid)
        issue_id = _text(row, "id")
        if issue_id and issue_id not in seen_issues:
            seen_issues.add(issue_id)
            issue_ids.append(issue_id)
        policy_key = status_policy.policy_key_of(row) or status_policy.DEFAULT_POLICY_KEY
        if policy_key not in seen_policies:
            seen_policies.add(policy_key)
            policy_keys.append(policy_key)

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
                " evidence_json, snapshot_ref, created_at_ms, " + _result_extra_columns(conn)
                + f" FROM issue_gate_results WHERE issue_id IN ({marks})"
                " ORDER BY created_at_ms DESC, rowid DESC",
                tuple(issue_ids),
            ).fetchall()
        except sqlite3.Error:
            raw_rows = []
        for raw in raw_rows:
            iid = str(raw["issue_id"] or "")
            gate_key = str(raw["gate_key"] or "")
            results.setdefault(iid, {}).setdefault(gate_key, []).append(_results_item(raw))

    modes: dict[str, dict[str, str]] = {
        key: {gate: status_policy.DECIDER_MODE_INDEPENDENT for gate in GATE_KEYS}
        for key in policy_keys
    }
    if policy_keys and guard.has_table(conn, "workflow_policies"):
        try:
            columns = guard.table_columns(conn, "workflow_policies")
            wanted_modes = [
                (gate, status_policy.DECIDER_MODE_COLUMNS[gate])
                for gate in GATE_KEYS
                if status_policy.DECIDER_MODE_COLUMNS[gate] in columns
            ]
            if wanted_modes:
                marks = ",".join("?" for _ in policy_keys)
                select = ", ".join(["policy_key", *(column for _g, column in wanted_modes)])
                for raw in conn.execute(
                    f"SELECT {select} FROM workflow_policies WHERE policy_key IN ({marks})",
                    tuple(policy_keys),
                ).fetchall():
                    key = str(raw[0] or "")
                    modes[key] = {
                        gate: normalize_decider_mode(raw[index + 1])
                        for index, (gate, _column) in enumerate(wanted_modes)
                    }
        except sqlite3.Error:
            pass

    role_slots: dict[str, dict[str, str]] = {}
    if issue_ids and guard.has_table(conn, "issue_roles"):
        marks = ",".join("?" for _ in issue_ids)
        try:
            for raw in conn.execute(
                "SELECT issue_id, role_key, assignee_uid FROM issue_roles"
                f" WHERE issue_id IN ({marks}) AND role_key IN (?, ?)",
                (*issue_ids, status_policy.ROLE_REVIEWER, status_policy.ROLE_QA),
            ).fetchall():
                iid = str(raw[0] or "")
                role_key = str(raw[1] or "")
                uid = str(raw[2] or "").strip()
                if iid and role_key and uid:
                    role_slots.setdefault(iid, {})[role_key] = uid
        except sqlite3.Error:
            role_slots = {}

    return {
        "switches": switches,
        "results": results,
        "modes": modes,
        "role_slots": role_slots,
    }


def batch_gate_projections(
    conn: sqlite3.Connection, rows: list[Any]
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """整批 ``gate_projection``（同形状）+ 有效策略计划（供 ``current_responsible`` 复用）。

    查询次数不随 Issue 条数增长：项目开关 / 门禁结论 / 策略模式 / 门禁角色 各 1 条
    ``IN`` SQL 一次取全。缺表 / 缺列 / 脏库 ⇒ 与单条读面同一口径（空结论、开关按关、
    模式按 ``independent``）。
    """
    batch = _batch_gate_inputs(conn, list(rows))
    switches = batch["switches"]
    results = batch["results"]
    modes_by_key = batch["modes"]
    role_slots_by_issue = batch["role_slots"]
    plans: dict[str, dict[str, Any]] = {}
    projections: dict[str, dict[str, Any]] = {}
    for row in rows:
        issue_id = _text(row, "id")
        project_id = _text(row, "project_id")
        found = results.get(issue_id, {})
        snapshot = snapshot_ref_of(row)
        policy_key = status_policy.policy_key_of(row) or status_policy.DEFAULT_POLICY_KEY
        row_modes = modes_by_key.get(policy_key) or {
            gate: status_policy.DECIDER_MODE_INDEPENDENT for gate in GATE_KEYS
        }
        row_slots = role_slots_by_issue.get(issue_id, {})
        plan = _gate_plan_from(
            row,
            switch_on_of=lambda gate_key, _pid=project_id: bool(
                switches.get(_pid, {}).get(gate_key, False)
            ),
            latest_of=lambda gate_key, _found=found, _snapshot=snapshot: _latest_in(
                _found.get(gate_key, []), _snapshot
            ),
            modes=row_modes,
            role_slots=row_slots,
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
    "DECIDER_SOURCES",
    "DECIDER_SOURCE_ASSIGNEE_FALLBACK",
    "DECIDER_SOURCE_NONE",
    "DECIDER_SOURCE_SLOT",
    "DECISIONS",
    "DECISION_PASS",
    "DECISION_REWORK",
    "DECISION_SKIPPED",
    "RESERVED_EVIDENCE_KEY",
    "VERDICT_ORIGINS",
    "VERDICT_ORIGIN_GATE",
    "VERDICT_ORIGIN_LATE",
    "append_result",
    "attach_late_marker",
    "configured_required",
    "normalize_verdict_origin",
    "reject_reserved_evidence_key",
    "require_evidence",
    "GATE_ENTRY_STATUSES",
    "GATE_KEYS",
    "GATE_QA",
    "GATE_REVIEW",
    "IssueGateError",
    "LATE_PREVIOUS_DECISIONS",
    "late_previous_decision_of",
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
    "decider_modes_for_row",
    "decider_of",
    "decider_role_key",
    "effective_decider",
    "effective_gate",
    "extract_pr_refs",
    "gate_plan",
    "gate_projection",
    "normalize_decider_mode",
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
