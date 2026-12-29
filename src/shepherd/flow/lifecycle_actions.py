"""生命周期动作 · Issue 完成确认 / 打回 / 归档守卫（037 卡 2）。

真源：``docs/design/work-item-status-and-roles.md``

- §3.2 状态迁移：``resolved -> done``（完成确认通过）/ ``resolved -> reopen``
  （完成确认发现问题，回到执行态）。
- §3.1 归档：**归档 = 收纳，不代表完成**。``archived`` 是历史兼容状态，
  终态（``done``）可自动归档；其它状态**提前归档需人类授权**，
  且归档路径复用与完成相同的完成条件判定，不再只走旧发布门禁。
  ``closed`` 是**不可达状态**（没有 refuse/close 写入口），不再进终态集合 ——
  见 :data:`STATUS_CLOSED`。
- §7 权限与错误码：``verifier_required`` / ``self_acceptance`` /
  ``human_confirmation_required`` / ``not_verifier`` / ``reason_required`` /
  ``already_terminal``。

## 三条硬口径

1. **``done`` 只有一个写入口** —— :func:`confirm_done`。它只接受
   ``resolved -> done``，并且按创建时快照的 ``completion_policy`` 判「谁有权确认」：
   ``independent``（协作模式）只认 ``issues.verifier_uid``，且必须过
   ``authz.acceptance_independence``（owner 级，不是角色级）；``human_confirm``
   （个人模式 / 未快照的历史行）只认**人类** Issue owner，owner 不是人类一律
   ``human_owner_required``，不回落项目 owner 或其他成员。
2. **打回（``resolved|reviewed|accepted -> reopen``）必须给原因**，落点是**独立**的
   ``reopen`` 状态（0.5.4 · #406 起，不再直接落 ``in_progress``），
   ``reopen_count + 1``；已经发生过的解决时间与结论（``resolved_at_ms``、
   ``domain_events``）一行都不改 —— 历史是历史。
3. **归档不回写 ``done``** —— :func:`archive_issue` 只写 ``status='archived'`` +
   ``archived_from_status`` / ``archive_reason`` / ``archived_by``。历史
   ``status='archived'`` 行（``archived_from_status`` 为空）读面标
   ``legacy_archived``，**不静默算成 ``done``**。

## 事务

三个函数都**不提交**：事务边界归调用方（命令层 / 接口层），与
:mod:`shepherd.flow.completion` 同一纪律。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from typing import Any, Callable, Mapping

from . import _sqlite_guard as guard
from . import authz
from . import events
from . import gate as _gate
from . import gate_results
from . import issue_gates
from . import lifecycle_policy
from . import status_policy
from . import subjects
from . import workflow_config

logger = logging.getLogger(__name__)

# ── 状态名（默认生命周期版本的 state_key；历史 done/archived 兼容）──────────

STATUS_OPEN = "open"
STATUS_IN_PROGRESS = "in_progress"
#: 0.5.4 · #406：**独立**的 ``reopen``（打回待返工）状态 —— Review / QA ``rework``、
#: 完成确认打回（reopen）、``append_task`` 自动重开的落点都是它。``reopen_count``
#: 语义不变（+1 让交付快照前进）；从 ``reopen`` 再 start ⇒ ``in_progress`` / resolve ⇒ ``resolved``。
STATUS_REOPEN = "reopen"
STATUS_RESOLVED = "resolved"
#: 0.4.0（054）· Issue 级 Review 门禁通过，等待 QA 门禁。
STATUS_REVIEWED = "reviewed"
#: 0.4.0（054）· Issue 级 QA 门禁通过（Review 已通过或按策略跳过），等待完成确认。
STATUS_ACCEPTED = "accepted"
STATUS_DONE = "done"
#: .. deprecated:: 0.1.4
#:     ``closed`` 是**不可达状态**（没有 refuse/close 写入口，状态语义字典也不列它），
#:     已从终态 / 自动归档集合移除。常量仅保留一版兼容旧引用，**不参与状态机**；
#:     0.2 删除。
STATUS_CLOSED = "closed"
STATUS_ARCHIVED = "archived"

#: 终态：对它们做常规迁移一律 ``already_terminal``（归档除外，见 §3.1）。
#: 只含 ``done`` —— 不可达的 ``closed`` 不再获得终态身份。
TERMINAL_STATUSES: tuple[str, ...] = (STATUS_DONE,)
#: 可以**自动归档**的状态：完成确认通过（``done``）。
AUTO_ARCHIVE_STATUSES: tuple[str, ...] = TERMINAL_STATUSES

# ── 稳定错误码（错误信封按 code 分支，不按文案匹配）──────────────────────

CODE_STORY_NOT_FOUND = "story_not_found"
CODE_INVALID_ARGUMENT = "invalid_argument"
#: 当前状态不允许这条迁移（含「跳过 resolved 直写 done」）。
CODE_INVALID_TRANSITION = "invalid_transition"
CODE_ALREADY_TERMINAL = "already_terminal"
CODE_VERSION_CONFLICT = "version_conflict"
CODE_VERIFIER_REQUIRED = "verifier_required"
CODE_NOT_VERIFIER = "not_verifier"
CODE_SELF_ACCEPTANCE = "self_acceptance"
CODE_HUMAN_CONFIRMATION_REQUIRED = "human_confirmation_required"
CODE_HUMAN_OWNER_REQUIRED = "human_owner_required"
CODE_REASON_REQUIRED = "reason_required"
#: 0.7.0 · #434 M5：状态纠错的目标状态不在项目当前有效状态目录里（或试图纠错到归档）。
CODE_INVALID_STATUS = "invalid_status"
#: 归属不可得（经办人没登记 / 验收任一方 owner 查不到）—— fail closed。
CODE_OWNER_UNKNOWN = "owner_unknown"
#: 非终态提前归档但没有人类授权（智能体不能自己收口未了结的工作项）。
CODE_HUMAN_AUTHORIZATION_REQUIRED = "human_authorization_required"

#: 证据引用上限（它是「引用」不是仓库；超限说明调用方在拿它当附件用）。
MAX_EVIDENCE_CHARS = 8192

#: 确认类事件的稳定名字（设计 §8.3）。
ACTION_DONE = "issue.done"
ACTION_REOPENED = "issue.reopened"
ACTION_STARTED = "issue.started"
#: 0.4.0（054）· 状态进入事件：`resolved -> reviewed` / `-> accepted`。
ACTION_REVIEWED = "issue.reviewed"
ACTION_ACCEPTED = "issue.accepted"
#: 0.7.0 · #434 M5 · 管理员状态纠错（maintainer+ 任意状态 → 项目有效状态；强制 reason + 审计）。
ACTION_STATUS_CORRECTED = "issue.status_corrected"
#: 0.8.3 · #434 M1 · done Issue 事后门禁 verdict 补记（late verdict）：
#: 只追加一条结论行（``verdict_origin='late'``）+ 本事件 + 一条同源结构化日志；
#: **不写** ``issue.reviewed`` / ``issue.accepted`` / ``issue.done``（状态没变）。
ACTION_GATE_VERDICT_BACKFILLED = "issue.gate_verdict_backfilled"
#: 状态纠错唯一授权的动作（maintainer 及以上；记进事件 payload 的 ``authz_action``）。
AUTHZ_CORRECT_STATUS = "issue:correct_status"

# ── 054（0.4.0）· Issue 级门禁拒绝码（转发 issue_gates 的字面量，一处定义）────
CODE_REVIEWER_UID_REQUIRED = issue_gates.CODE_REVIEWER_UID_REQUIRED
CODE_QA_UID_REQUIRED = issue_gates.CODE_QA_UID_REQUIRED
CODE_NOT_REVIEWER = issue_gates.CODE_NOT_REVIEWER
CODE_NOT_QA = issue_gates.CODE_NOT_QA
CODE_REVIEW_NOT_PASSED = issue_gates.CODE_REVIEW_NOT_PASSED
CODE_SELF_REVIEW = issue_gates.CODE_SELF_REVIEW
CODE_SELF_QA = issue_gates.CODE_SELF_QA
#: 归档事件沿用既有名字（commands.archive 一直写 story.archived），
#: 两个入口不能对同一件事各记一个名字。
ACTION_ARCHIVED = "story.archived"


class LifecycleError(Exception):
    """生命周期动作被拒 · A lifecycle transition was rejected.

    ``code`` 是稳定错误码；``detail`` 是机器可读上下文（不解析文案）。
    """

    def __init__(self, code: str, message: str = "", **detail: Any) -> None:
        super().__init__(message or code)
        self.code = code
        self.detail: dict[str, Any] = dict(detail)


# ── 读一行（老库缺列 ⇒ 给常量，不拼不存在的列）──────────────────────────

_ROW_COLUMNS: tuple[tuple[str, str], ...] = (
    # 055（0.4.0 · 卡 7）：门禁跳过判定（issue_gates.effective_gate）按 row["id"] 查
    #   当前快照的既有结论 —— 这一行必须带上 id，否则跳过记录永远读不到（已跳过的
    #   门禁会被重新判成「生效」）。
    ("id", "'' AS id"),
    ("status", "'' AS status"),
    ("revision", "0 AS revision"),
    ("assignee", "'' AS assignee"),
    ("owner", "'' AS owner"),
    ("user_id", "'' AS user_id"),
    ("project_id", "'' AS project_id"),
    # 062（0.6.0 · #407 M1a/M1b）：Issue 级迁移策略 key（老库缺列 ⇒ 空串 ⇒ 默认策略）
    ("workflow_policy_key", "'' AS workflow_policy_key"),
    ("completion_policy", "'' AS completion_policy"),
    ("verifier_uid", "'' AS verifier_uid"),
    # 054（0.4.0）：Issue 级 Review / QA 门禁槽位与策略覆盖（老库缺列 ⇒ 空串 / inherit）
    ("reviewer_uid", "'' AS reviewer_uid"),
    ("qa_uid", "'' AS qa_uid"),
    ("review_policy", "'inherit' AS review_policy"),
    ("qa_policy", "'inherit' AS qa_policy"),
    ("verified_at_ms", "0 AS verified_at_ms"),
    ("resolved_at_ms", "0 AS resolved_at_ms"),
    ("reopen_count", "0 AS reopen_count"),
    ("verification_evidence", "'' AS verification_evidence"),
    ("archived_at", "NULL AS archived_at"),
    ("archived_from_status", "'' AS archived_from_status"),
    ("archive_reason", "'' AS archive_reason"),
    ("archived_by", "'' AS archived_by"),
    ("deleted_at_ms", "NULL AS deleted_at_ms"),
)


def _read_row(conn: sqlite3.Connection, sid: str) -> sqlite3.Row | None:
    columns = guard.table_columns(conn, "issues")
    if not columns:
        return None
    select = ", ".join(
        name if name in columns else fallback for name, fallback in _ROW_COLUMNS
    )
    alive = " AND deleted_at_ms IS NULL" if "deleted_at_ms" in columns else ""
    return conn.execute(
        f"SELECT {select} FROM issues WHERE id = ?{alive}", (sid,)
    ).fetchone()


def _text(row: sqlite3.Row, name: str) -> str:
    try:
        return str(row[name] or "").strip()
    except (IndexError, KeyError):
        return ""


def _int(row: sqlite3.Row, name: str) -> int:
    try:
        return int(row[name] or 0)
    except (IndexError, KeyError, TypeError, ValueError):
        return 0


# ── 人/归属判定（只读，fail closed）───────────────────────────────────────

def is_human_uid(uid: str, *, conn: sqlite3.Connection | None = None) -> bool:
    """``uid`` 是不是人类主体（``accounts.kind='human'``）。

    查不到账号 / 表缺失 ⇒ ``False``（**未知不算人类**：个人模式的完成确认
    宁可拒绝也不能让智能体替人盖章）。
    """
    target = str(uid or "").strip()
    if not target:
        return False
    account = subjects.resolve_account(target, conn=conn)
    return bool(account and str(account.kind or "").strip().lower() == "human")


def _actor_is_human(
    uid: str, declared_kind: str, conn: sqlite3.Connection | None
) -> bool:
    """调用方（已验主体）是不是人类。

    已验主体自带的 ``kind`` 优先（那是核验那一刻的事实）；没带才回查账号。
    两边都拿不到 ⇒ ``False``。
    """
    kind = str(declared_kind or "").strip().lower()
    if kind:
        return kind == "human"
    return is_human_uid(uid, conn=conn)


def effective_completion_policy(row: sqlite3.Row | Mapping[str, Any]) -> str:
    """这一行**实际执行**的完成策略。

    快照合法就照用；空串（历史行 / 未登记）一律按 ``human_confirm`` 处理 ——
    解析不了就保守，绝不让智能体给自己盖章。
    """
    value = str(row["completion_policy"] or "").strip() if "completion_policy" in row.keys() else ""
    if lifecycle_policy.is_valid_completion_policy(value):
        return value
    return lifecycle_policy.COMPLETION_POLICY_HUMAN_CONFIRM


def _evidence_ref(evidence: Any) -> str:
    """证据引用 → 落库文本（'' = 没给）。超限显式拒绝，不静默截断。"""
    if evidence is None:
        return ""
    if isinstance(evidence, str):
        text = evidence.strip()
    else:
        try:
            text = json.dumps(
                evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
        except (TypeError, ValueError) as exc:
            raise LifecycleError(
                CODE_INVALID_ARGUMENT, f"证据引用不可序列化: {exc}"
            ) from exc
    if len(text) > MAX_EVIDENCE_CHARS:
        raise LifecycleError(
            CODE_INVALID_ARGUMENT,
            f"证据引用过长（{len(text)} > {MAX_EVIDENCE_CHARS}）；请传引用/摘要而不是全文",
            length=len(text),
            limit=MAX_EVIDENCE_CHARS,
        )
    return text


# ── 完成确认权的判定（done 与 reopen 共用）───────────────────────────────

def _resolve_human_confirmer_with(
    row: sqlite3.Row, human_of: Callable[[str], bool]
) -> str:
    """``_resolve_human_confirmer`` 的纯计算部分（人类判定由调用方提供）。"""
    for column in ("verifier_uid", "user_id", "owner"):
        if column not in row.keys():
            continue
        uid = _text(row, column)
        if uid and human_of(uid):
            return uid
    return ""


def _resolve_human_confirmer(row: sqlite3.Row, conn: sqlite3.Connection) -> str:
    """个人模式的**人类确认人**：显式 verifier → 提出者 user_id → 人类 owner。

    只认人类主体；agent 永远不能成为确认人。``owner`` 在这里是**兜底**，
    不是首选 —— 它通常就是执行这条 Story 的 agent。
    """
    return _resolve_human_confirmer_with(row, lambda uid: is_human_uid(uid, conn=conn))


def _authorize_confirmation(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    actor_uid: str,
    actor_owner_uid: str,
    actor_kind: str,
) -> tuple[str, str]:
    """判「这个人能不能做这条 Issue 的完成确认」。

    Returns:
        ``(policy, verifier_uid)`` —— 生效策略 + 本次确认人 uid。

    Raises:
        LifecycleError: ``verifier_required`` / ``not_verifier`` /
            ``self_acceptance`` / ``human_owner_required`` /
            ``human_confirmation_required`` / ``owner_unknown``。
    """
    policy = effective_completion_policy(row)
    if policy == lifecycle_policy.COMPLETION_POLICY_INDEPENDENT:
        verifier = _text(row, "verifier_uid")
        if not verifier:
            # 协作模式进入 resolved 时就该指定完成确认人；现在没有 = 没人有权确认
            raise LifecycleError(
                CODE_VERIFIER_REQUIRED,
                "协作模式：Issue 没有完成确认人（verifier_uid 为空）",
                story_id=_text(row, "id") if "id" in row.keys() else "",
                policy=policy,
            )
        if verifier != actor_uid:
            raise LifecycleError(
                CODE_NOT_VERIFIER,
                "只有完成确认人（verifier）能确认完成",
                verifier_uid=verifier,
            )
        # owner 级独立性：经办人与确认人必须**不同责任主体**（同一人开两个分身也不行）
        assignee_uid = _text(row, "assignee")
        if not assignee_uid:
            raise LifecycleError(
                CODE_OWNER_UNKNOWN,
                "Issue 没有经办人登记，无法证明完成确认的独立性",
                missing="assignee",
            )
        submitter_owner = authz.owner_uid_of(assignee_uid, conn=conn)
        verifier_owner = str(actor_owner_uid or "").strip() or authz.owner_uid_of(
            verifier, conn=conn
        )
        decision = authz.acceptance_independence(
            subjects.AuthzSubject(assignee_uid, submitter_owner),
            subjects.AuthzSubject(verifier, verifier_owner),
        )
        if not decision.allowed:
            code = (
                CODE_SELF_ACCEPTANCE
                if decision.code == authz.CODE_SELF_ACCEPTANCE_DENIED
                else CODE_OWNER_UNKNOWN
            )
            raise LifecycleError(
                code,
                "完成确认人与经办人必须是不同责任主体",
                assignee_uid=assignee_uid,
                verifier_uid=verifier,
                reason=decision.detail,
            )
        return policy, verifier

    # human_confirm：个人模式 / 历史未快照行
    #
    # 关键区分（2026-12-02）：``owner`` 是**执行责任方**（永远是本体 agent），
    # 不是人类验收人。个人模式的确认人按以下顺序解析：
    #   verifier_uid（显式指定）→ user_id（提出需求的人类）→ owner（仅当它是人类）
    # 不再要求 owner 必须是人类 —— 否则 agent 创建/接手的 Story 永远无法完成。
    confirmer = _resolve_human_confirmer(row, conn)
    if not confirmer:
        raise LifecycleError(
            CODE_HUMAN_OWNER_REQUIRED,
            "个人模式：Issue 没有绑定人类确认人（verifier_uid / user_id / owner 均非人类）",
            owner_uid=_text(row, "owner"),
            user_id=_text(row, "user_id"),
        )
    if not _actor_is_human(actor_uid, actor_kind, conn):
        raise LifecycleError(
            CODE_HUMAN_CONFIRMATION_REQUIRED,
            "个人模式：完成确认必须由人类执行，智能体不能代替",
            actor_uid=actor_uid,
        )
    if actor_uid != confirmer:
        raise LifecycleError(
            CODE_NOT_VERIFIER,
            "个人模式：只有 Issue 绑定的人类确认人能确认完成",
            confirmer_uid=confirmer,
        )
    return policy, confirmer


def _check_expected_revision(
    row: sqlite3.Row, expected_revision: int | None, *, sid: str
) -> int:
    current = _int(row, "revision")
    if expected_revision is not None and int(expected_revision) != current:
        raise LifecycleError(
            CODE_VERSION_CONFLICT,
            f"revision {expected_revision} != {current}",
            story_id=sid,
            current_revision=current,
            expected_revision=int(expected_revision),
        )
    return current


def _require_row(conn: sqlite3.Connection, sid: str) -> sqlite3.Row:
    row = _read_row(conn, sid)
    if row is None:
        raise LifecycleError(CODE_STORY_NOT_FOUND, f"Issue 不存在: {sid}", story_id=sid)
    return row


def _status_of(row: sqlite3.Row) -> str:
    return _text(row, "status").lower()


def _guard_not_terminal(row: sqlite3.Row, *, action: str) -> None:
    """终态（``done``）上的常规迁移 ⇒ ``already_terminal``。"""
    status = _status_of(row)
    if status in TERMINAL_STATUSES:
        raise LifecycleError(
            CODE_ALREADY_TERMINAL,
            f"{status} 是终态，不能再做 {action}（回归请新建工作项）",
            status=status,
            action=action,
        )


def _confirmed_by_from_done_event(conn: sqlite3.Connection, sid: str) -> str:
    """最近一条 ``issue.done`` 事件里记下的**真实确认人**（``payload.confirmed_by``）。

    责任身份分支（0.5.4 · #406）不伪造 ``verifier_uid``：槽位上可能仍是旧 Verifier
    （也可能为空）⇒ 想判「是不是同一个人确认的」只能读回确认那一刻的
    ``confirmed_by``（生效身份）。账本不存在 / 行缺失 / 载荷坏掉 ⇒ 返回空串
    （调用方按既有分支口径兜底，不当作命中）。
    """
    if not guard.has_table(conn, events.TABLE):
        return ""
    try:
        found = conn.execute(
            f"SELECT payload_json FROM {events.TABLE}"
            " WHERE resource_id = ? AND action = ? ORDER BY id DESC LIMIT 1",
            (sid, ACTION_DONE),
        ).fetchone()
    except sqlite3.Error:
        return ""
    if found is None:
        return ""
    payload = guard.loads(found["payload_json"], {})
    if not isinstance(payload, dict):
        return ""
    return str(payload.get("confirmed_by") or "").strip()


def _same_confirmation(
    conn: sqlite3.Connection,
    sid: str,
    row: sqlite3.Row,
    actor_uid: str,
    evidence: str,
    *,
    branch: str = "",
    effective_uid: str = "",
) -> bool:
    """已 done 的行是否就是**这一次**确认（幂等重放）。

    - 原 Verifier / 人类 owner 路径：``verifier_uid == actor_uid`` 严格比对（逐字不变）。
    - 责任身份分支（0.5.4 · #406）不伪造 ``verifier_uid``：那一路确认后槽位上可能仍是
      旧 Verifier（哪怕非空），也可能为空 ⇒ 「同一确认人」以最近一条 ``issue.done``
      事件的 ``confirmed_by`` 为准（比生效身份，``acting_as`` 时同样是那个人）。
      账本不可得时按既有分支口径兜底：``verifier_uid`` 为空 ⇒ 走了责任身份分支即算
      同一次确认；``verifier_uid`` 非空 ⇒ 仍按严格比对判否。
    """
    if _status_of(row) != STATUS_DONE or _text(row, "verification_evidence") != evidence:
        return False
    verifier = _text(row, "verifier_uid")
    if verifier and verifier == actor_uid:
        return True
    if not branch:
        return False
    confirmed_by = _confirmed_by_from_done_event(conn, sid)
    if confirmed_by:
        who = str(effective_uid or "").strip() or actor_uid
        return confirmed_by == who
    return not verifier


#: 0.5.4 · #406：完成确认的三条授权路径（记进事件 payload 的 ``authz_action``）。
AUTHZ_CONFIRM_VERIFIER = "issue:confirm_verifier"
AUTHZ_CONFIRM_OWNER = "issue:confirm_owner"
AUTHZ_CONFIRM_MAINTAINER = "issue:confirm_maintainer"
#: 0.5.4 · #406：打回的三条责任身份路径（同样记进 ``issue.reopened`` 事件的 ``authz_action``）。
AUTHZ_REOPEN_REVIEWER = "issue:reopen_reviewer"
AUTHZ_REOPEN_QA = "issue:reopen_qa"
AUTHZ_REOPEN_MAINTAINER = "issue:reopen_maintainer"

#: 「你不是这条确认链上的人」这一类拒绝码 —— 只有它们允许轮到责任身份分支兜底；
#: ``self_acceptance`` / ``owner_unknown`` 是独立性与可证明性的硬拒，不放宽。
_CONFIRM_IDENTITY_CODES: frozenset[str] = frozenset(
    {
        CODE_VERIFIER_REQUIRED,
        CODE_NOT_VERIFIER,
        CODE_HUMAN_OWNER_REQUIRED,
        CODE_HUMAN_CONFIRMATION_REQUIRED,
    }
)


def confirmation_responsibility(
    conn: sqlite3.Connection | None,
    row: sqlite3.Row,
    *,
    effective_uid: str,
    project_role: str,
    status: str = "",
) -> tuple[str, bool]:
    """完成确认的**责任身份**分支：返回 ``(authz_action, cross_gate)``，空串 = 不走这一支。

    判定读**唯一**的策略引擎（0.6.0 · #407 M1b）：默认矩阵逐项等于 0.5.4。

    - maintainer / owner 项目角色 → ``issue:confirm_maintainer``（``cross_gate=True``，
      不受责任身份与门禁顺序限制；不可配置关闭）；
    - developer 且是 ``issues.owner``（需求所有者）→ ``issue:confirm_owner``
      （``cross_gate=True``：0.5.4 既有路径，逐字保留）；
    - developer 且持有当前 confirm 迁移边配置的任一角色（``issue_roles`` 优先，兼容旧列
      / 活跃 claim；默认矩阵是 ``issue_owner`` / ``pm``）→ 角色命中的 ``authz_action``
      （``cross_gate=False``：**不越闸**，仍须过 ``_confirm_ready_statuses``）；
    - ``allow_any_developer=1`` 的 confirm 边同理（``cross_gate=False``，不越闸）；
    - 其余（含 reporter / 空 project_role）→ 空串：退回原 Verifier / 人类 owner 路径。
    """
    role = str(project_role or "").strip().lower()
    if authz.ROLE_ORDER.get(role, 0) >= authz.ROLE_ORDER["maintainer"]:
        return AUTHZ_CONFIRM_MAINTAINER, True
    if role != "developer":
        return "", False
    target = str(effective_uid or "").strip()
    if not target:
        return "", False
    owner = _text(row, "owner")
    if owner and owner == target:
        return AUTHZ_CONFIRM_OWNER, True
    current = str(status or _status_of(row)).strip().lower()
    transitions = status_policy.transitions_for_effect(conn, row, status_policy.EFFECT_CONFIRM)
    if current and current not in TERMINAL_STATUSES:
        matched = tuple(t for t in transitions if t.from_status == current)
        if matched:
            transitions = matched
    for transition in transitions:
        decision = status_policy.evaluate_transition(
            conn,
            row,
            transition,
            effective_uid=target,
            project_role=role,
            now_ms=guard.now_ms(),
        )
        if decision.allowed:
            return decision.authz_action, False
    return "", False


#: 完成确认可以打回（``-> reopen``）的三个**完成前**状态（0.4.0 · 054；
#: 0.5.4 · #406 起落点是独立的 ``reopen`` 状态）。
#: 门禁全部未生效时只有 ``resolved`` 可达；门禁生效后 ``reviewed`` / ``accepted``
#: 也可能被打回（Review / QA 判 rework 走 :func:`gate_decision`，完成确认打回走这里）。
_PRE_TERMINAL_STATUSES: tuple[str, ...] = (
    STATUS_RESOLVED,
    STATUS_REVIEWED,
    STATUS_ACCEPTED,
)
#: 公开别名（0.4.0 · 054）：同 `_PRE_TERMINAL_STATUSES`，跨模块（commands.append_task）引用。
PRE_TERMINAL_STATUSES: tuple[str, ...] = _PRE_TERMINAL_STATUSES


def _confirm_ready_statuses(conn: sqlite3.Connection, row: sqlite3.Row) -> tuple[str, ...]:
    """当前有效门禁策略下，**可以**做完成确认的前置状态（按顺序，先到先得）。

    - Review 生效 + QA 生效 ⇒ 只有 ``accepted``（``reviewed`` 还差 QA，``resolved``
      还差两道）。
    - 只有 Review 生效 ⇒ 只有 ``reviewed``（QA 未生效时完成确认从 ``reviewed`` 进 done）。
    - Review 未生效（关闭 / 跳过）+ QA 生效 ⇒ 只有 ``accepted``（QA 从 ``resolved``
      直接判 pass；跳过不进 ``reviewed``）。
    - 两道都不生效 ⇒ ``resolved`` 直接确认；已通过的 ``reviewed`` / ``accepted``
      是历史事实（动态关掉门禁不回溯），一并接受。
    """
    plan = issue_gates.gate_plan(conn, row)
    review_on = bool(plan[issue_gates.GATE_REVIEW]["required"])
    qa_on = bool(plan[issue_gates.GATE_QA]["required"])
    if review_on and qa_on:
        return (STATUS_ACCEPTED,)
    if review_on:
        return (STATUS_REVIEWED,)
    if qa_on:
        return (STATUS_ACCEPTED,)
    return _PRE_TERMINAL_STATUSES


# ── 写路径（不提交）──────────────────────────────────────────────────────

def _emit(
    conn: sqlite3.Connection,
    *,
    action: str,
    sid: str,
    actor_uid: str,
    actor_kind: str,
    owner_uid: str,
    project_id: str,
    before_rev: int,
    after_rev: int,
    payload: dict[str, Any],
    now_ms: int,
    audit_actor_uid: str = "",
) -> int | None:
    """写一条 Issue 级审计事件（不提交事务）。

    ``actor_uid`` 是**生效身份**（授权/任务条件的判定对象，0.5.3 · #393）；
    ``audit_actor_uid`` 是**真实操作者**（凭据持有人）。人类所有者带 ``agent:<uid>``
    时前者是智能体、后者是那个人 —— 审计列写后者，payload 加一格 ``effective_uid``，
    从一条事件就能还原「谁实际做的、以谁身份」。非代理调用时两者相同。
    """
    effective = str(actor_uid or "").strip()
    real = str(audit_actor_uid or "").strip()
    body = dict(payload)
    if real and real != effective:
        body.setdefault("effective_uid", effective)
    return events.append(
        events.DomainEvent(
            action=action,
            resource_type=events.RESOURCE_TYPE_ISSUE,
            resource_id=sid,
            actor_uid=real or effective,
            actor_agent=actor_kind,
            on_behalf=owner_uid,
            project_id=project_id,
            before_rev=before_rev,
            after_rev=after_rev,
            payload=body,
            occurred_at_ms=now_ms,
        ),
        conn=conn,
    )


# ── ⓪ 开始执行：open/assigned -> in_progress ─────────────────────────────

def start_issue(
    conn: sqlite3.Connection,
    story_id: str,
    *,
    actor_uid: str,
    actor_owner_uid: str = "",
    actor_kind: str = "",
    actor_audit_uid: str = "",
    expected_revision: int | None = None,
    surface: str = "lifecycle.start_issue",
    authz_action: str = "",
    now_ms: int | None = None,
) -> dict[str, Any]:
    """把 Issue 从待办推进到执行态（``open -> in_progress``）。

    这是「开始」的唯一写入者。调用方负责鉴权与事务；本函数只做状态判定与写入。
    ``start`` 不是「完成了第一个 Phase」的副作用 —— 它必须在执行开始时就能表达。
    不要求 active 主 Flow：Flow 是后续阶段推进的结构，不是「已开始」的准入闸。
    ``authz_action`` 是**哪条动作授权了这次开始**（``task:update_status`` 角色门槛，
    或 ``issue:start_own`` own/assignee 条件层），写进事件 payload 供审计。调用方
    没给就留空（只表达「未记录」）。

    Raises:
        LifecycleError: ``story_not_found`` / ``invalid_transition`` /
            ``version_conflict`` / ``invalid_argument``。
    """
    sid = str(story_id or "").strip()
    if not sid:
        raise LifecycleError(CODE_INVALID_ARGUMENT, "story_id 必填")
    actor = str(actor_uid or "").strip()
    if not actor:
        raise LifecycleError(CODE_INVALID_ARGUMENT, "actor_uid 必填（开始执行必须有主体）")

    row = _require_row(conn, sid)
    status = _status_of(row)
    try:
        transition = status_policy.require_transition(
            conn, row, effect=status_policy.EFFECT_START, to_status=STATUS_IN_PROGRESS
        )
    except status_policy.PolicyError as exc:
        raise LifecycleError(exc.code, str(exc), **exc.detail) from exc
    current_rev = _check_expected_revision(row, expected_revision, sid=sid)

    # 主 Flow 不是「开始」的前置条件；有就记进事件，没有就留空。
    from . import db as _db

    primary = _db.get_primary_flow(sid, conn=conn) or {}

    columns = guard.table_columns(conn, "issues")
    _apply_update(
        conn,
        sid,
        statement="UPDATE issues SET status = 'in_progress'",
        sets=[],
        params=[],
        expected_status=status,
        expected_revision=current_rev if "revision" in columns else None,
    )
    new_rev = current_rev + 1 if "revision" in columns else current_rev
    when = int(now_ms if now_ms is not None else guard.now_ms())
    _emit(
        conn,
        action=ACTION_STARTED,
        sid=sid,
        actor_uid=actor,
        actor_kind=actor_kind,
        owner_uid=str(actor_owner_uid or "").strip(),
        project_id=_text(row, "project_id"),
        before_rev=current_rev,
        after_rev=new_rev,
        payload={
            "previous_status": status,
            "to_status": STATUS_IN_PROGRESS,
            "primary_flow": str(primary.get("flow") or ""),
            "primary_binding_id": primary.get("id"),
            "authz_action": str(authz_action or ""),
            "policy_key": transition.policy_key,
            "transition_key": transition.transition_key,
        },
        now_ms=when,
        audit_actor_uid=actor_audit_uid,
    )
    return {
        "story_id": sid,
        "issue_id": sid,
        "status": STATUS_IN_PROGRESS,
        "previous_status": status,
        "changed": True,
        "revision": new_rev,
        "primary_flow": dict(primary),
    }


# ── ① 完成确认：resolved -> done ────────────────────────────────────────

def confirm_done(
    conn: sqlite3.Connection,
    story_id: str,
    *,
    actor_uid: str,
    actor_owner_uid: str = "",
    actor_kind: str = "",
    actor_audit_uid: str = "",
    project_role: str = "",
    effective_uid: str = "",
    evidence: Any = None,
    expected_revision: int | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """``resolved|reviewed|accepted -> done`` 完成确认（**``done`` 的唯一写入口**）。

    幂等：同一个人带同一份证据再确认一次 ⇒ ``changed=False``，不写库、不写事件。

    责任身份（0.5.4 · #406）：``project_role`` 是**生效身份**在该项目里的角色。
    授权顺序：**先原路径**（Verifier / 人类 owner，``issue:confirm_verifier``，逐字
    不变）；只有当它因「你不是这条确认链上的人」（``verifier_required`` /
    ``not_verifier`` / ``human_owner_required`` / ``human_confirmation_required``）
    拒绝时，才轮到责任身份分支兜底 —— maintainer / owner 项目角色
    （``issue:confirm_maintainer``）或 developer 且是 ``issues.owner``
    （``issue:confirm_owner``）。兜底分支覆盖门禁顺序：从 ``resolved`` /
    ``reviewed`` / ``accepted`` 任一完成前状态都能进 done，且**不强制** actor 等于
    ``verifier_uid``（该列按既有值保留，不伪造）。``open`` / ``in_progress`` 都不行
    （``invalid_transition``）；``self_acceptance`` / ``owner_unknown`` 也不放宽。

    Raises:
        LifecycleError: ``story_not_found`` / ``already_terminal`` /
            ``invalid_transition`` / ``version_conflict`` / ``verifier_required`` /
            ``not_verifier`` / ``self_acceptance`` / ``human_owner_required`` /
            ``human_confirmation_required`` / ``owner_unknown`` / ``invalid_argument``。
    """
    sid = str(story_id or "").strip()
    if not sid:
        raise LifecycleError(CODE_INVALID_ARGUMENT, "story_id 必填")
    actor = str(actor_uid or "").strip()
    if not actor:
        raise LifecycleError(CODE_INVALID_ARGUMENT, "actor_uid 必填（完成确认必须有主体）")

    row = _require_row(conn, sid)
    status = _status_of(row)
    evidence_ref = _evidence_ref(evidence)
    current_rev = _check_expected_revision(row, expected_revision, sid=sid)
    verified_at = int(now_ms if now_ms is not None else guard.now_ms())
    effective = str(effective_uid or "").strip() or actor
    try:
        branch, cross_gate = confirmation_responsibility(
            conn, row, effective_uid=effective, project_role=project_role, status=status
        )
    except status_policy.PolicyError as exc:
        raise LifecycleError(exc.code, str(exc), **exc.detail) from exc

    if status == STATUS_DONE:
        if _same_confirmation(
            conn, sid, row, actor, evidence_ref, branch=branch, effective_uid=effective
        ):
            return {
                "story_id": sid,
                "issue_id": sid,
                "status": STATUS_DONE,
                "previous_status": STATUS_DONE,
                "changed": False,
                "policy": effective_completion_policy(row),
                "verifier_uid": _text(row, "verifier_uid"),
                "verified_at_ms": _int(row, "verified_at_ms"),
                "evidence_ref": evidence_ref,
                "revision": current_rev,
                "authz_action": branch or AUTHZ_CONFIRM_VERIFIER,
            }
        raise LifecycleError(
            CODE_ALREADY_TERMINAL,
            "Issue 已经是 done（不是本次确认的结果）",
            status=status,
            action="done",
        )
    _guard_not_terminal(row, action="done")

    # 0.6.0 · #407 M1b：确认迁移边必须存在于该 Issue 的策略（默认矩阵与 0.5.4 一致：
    # resolved / reviewed / accepted 各有一条 confirm）。坏了 ⇒ fail closed。
    try:
        confirm_transition = status_policy.find_transition(
            conn, row, effect=status_policy.EFFECT_CONFIRM, to_status=STATUS_DONE
        )
    except status_policy.PolicyError as exc:
        raise LifecycleError(exc.code, str(exc), **exc.detail) from exc
    if confirm_transition is None and not (branch and cross_gate):
        raise LifecycleError(
            CODE_INVALID_TRANSITION,
            f"策略里当前状态 {status or '-'} 没有 confirm 迁移边",
            status=status,
            policy_key=status_policy.policy_key_of(row),
            effect=status_policy.EFFECT_CONFIRM,
        )

    # 授权顺序（0.5.4 · #406）：**先原路径**（Verifier / 人类 owner，语义逐字不变），
    # 被「你不是这个确认人」挡下时才用责任身份分支（owner / maintainer）兜底 ——
    # 与 commands._verify_role_or_own 的「角色档优先、条件层兜底」同一风格。
    ready = _confirm_ready_statuses(conn, row)
    policy = ""
    verifier = ""
    authz_action = AUTHZ_CONFIRM_VERIFIER
    if status in ready:
        try:
            policy, verifier = _authorize_confirmation(
                conn,
                row,
                actor_uid=actor,
                actor_owner_uid=actor_owner_uid,
                actor_kind=actor_kind,
            )
        except LifecycleError as exc:
            # 独立性 / 责任人未知这类硬拒不放宽：只有「你不在这条确认链上」才走责任身份。
            if not branch or exc.code not in _CONFIRM_IDENTITY_CODES:
                raise
            policy = effective_completion_policy(row)
            verifier = _text(row, "verifier_uid")
            authz_action = branch
    elif branch and cross_gate and status in _PRE_TERMINAL_STATUSES:
        # 责任身份分支覆盖门禁顺序：owner / maintainer 可直接从任一完成前状态进 done。
        # 0.6.0：跨门禁只给固定保留的 issue_owner / maintainer；配置来的角色（pm /
        # allow_any_developer）**不越闸**（cross_gate=False）。
        policy = effective_completion_policy(row)
        verifier = _text(row, "verifier_uid")
        authz_action = branch
    else:
        raise LifecycleError(
            CODE_INVALID_TRANSITION,
            f"只有 {'/'.join(ready)} 能确认完成（当前 {status or '-'}）：先按顺序过 Issue 级门禁",
            status=status,
            required_status=list(ready),
        )
    # 事件 actor / 跳过留痕记**实际执行人**：责任身份分支不伪造 ``verifier_uid``，
    # 槽位上可能还是旧确认人 ⇒ 不能拿它当 actor。原 Verifier / 人类 owner 路径
    # 上 ``verifier == actor``，行文与原先的 ``verifier or actor`` 逐字等价。
    event_actor = actor if authz_action != AUTHZ_CONFIRM_VERIFIER else (verifier or actor)

    columns = guard.table_columns(conn, "issues")
    new_rev = current_rev + 1 if "revision" in columns else current_rev
    # 门禁跳过留痕（0.4.0 · 卡 7）：完成确认 = 越过剩余门禁的那一刻。当前不生效、本快照
    # 尚未有任何结论的门禁补记 ``decision=skipped``（例如 resolve 之后才把门禁关掉 /
    # 把 Issue 覆盖改成 skip 的情形）；状态不进入对应 pass 状态（双关时停 resolved）。
    try:
        issue_gates.record_skips(
            conn,
            sid,
            row,
            actor_uid=event_actor,
            actor_kind=actor_kind,
            actor_owner_uid=str(actor_owner_uid or "").strip(),
            reason="gate not required at completion confirmation",
            now_ms=verified_at,
            before_rev=current_rev,
            after_rev=new_rev,
        )
    except issue_gates.IssueGateError as exc:
        raise LifecycleError(exc.code, str(exc), **exc.detail) from exc

    sets: list[str] = ["status = 'done'"]
    params: list[Any] = []
    # 责任身份分支不伪造 verifier：槽位上没人就留空（事件里 actor 才是真准确认人）。
    if "verifier_uid" in columns and (verifier or not branch):
        sets.append("verifier_uid = ?")
        params.append(verifier)
    if "verified_at_ms" in columns:
        sets.append("verified_at_ms = ?")
        params.append(verified_at)
    if "verification_evidence" in columns:
        sets.append("verification_evidence = ?")
        params.append(evidence_ref)
    sets.append("archived_at = NULL")
    _apply_update(
        conn,
        sid,
        # 字面量刻意留在这里：``tests/test_flow_reopen_guard.py`` 靠
        # ``UPDATE issues SET status\s*=`` 扫「谁能写 issues.status」，
        # 这一处必须能被扫到（done 的唯一写入者是本函数）。
        statement="UPDATE issues SET status = 'done'",
        sets=sets,
        params=params,
        expected_status=status,
        expected_revision=current_rev if "revision" in columns else None,
    )

    _emit(
        conn,
        action=ACTION_DONE,
        sid=sid,
        actor_uid=event_actor,
        actor_kind=actor_kind,
        owner_uid=str(actor_owner_uid or "").strip(),
        project_id=_text(row, "project_id"),
        before_rev=current_rev,
        after_rev=new_rev,
        payload={
            "previous_status": status,
            "policy": policy,
            "verifier_uid": verifier,
            "authz_action": authz_action,
            "confirmed_by": effective,
            "evidence_ref": evidence_ref,
            "verified_at_ms": verified_at,
            "snapshot_ref": issue_gates.snapshot_ref_of(row),
        },
        now_ms=verified_at,
        audit_actor_uid=actor_audit_uid,
    )
    return {
        "story_id": sid,
        "issue_id": sid,
        "status": STATUS_DONE,
        "previous_status": status,
        "changed": True,
        "policy": policy,
        "verifier_uid": verifier,
        "authz_action": authz_action,
        "verified_at_ms": verified_at,
        "evidence_ref": evidence_ref,
        "revision": new_rev,
    }


# ── ② 打回：resolved|reviewed|accepted -> reopen ────────────────────────

def reopen_responsibility(
    conn: sqlite3.Connection | None,
    row: sqlite3.Row,
    *,
    effective_uid: str,
    project_role: str,
    status: str,
) -> str:
    """打回（reopen）的**责任身份**分支：返回 authz_action，空串 = 不走这一支。

    判定读**唯一**的策略引擎（0.6.0 · #407 M1b），默认矩阵逐项等于 0.5.4：

    - ``accepted -> reopen``：**固定原路径**（不读取任何配置 —— 安全边界）；
    - maintainer / owner 项目角色 ⇒ ``issue:reopen_maintainer``（不受责任身份限制）；
    - ``resolved`` / ``reviewed`` 上 developer 按当前 ``reopen`` 迁移边配置的角色 OR
      匹配（默认：``resolved`` → ``reviewer``、``reviewed`` → ``qa``；``issue_roles``
      优先，兼容旧列 / 活跃 claim）。
    """
    if status == STATUS_ACCEPTED:
        return ""
    role = str(project_role or "").strip().lower()
    if authz.ROLE_ORDER.get(role, 0) >= authz.ROLE_ORDER["maintainer"]:
        return AUTHZ_REOPEN_MAINTAINER
    if role != "developer":
        return ""
    target = str(effective_uid or "").strip()
    if not target:
        return ""
    transition = status_policy.find_transition(
        conn,
        row,
        effect=status_policy.EFFECT_REOPEN,
        to_status=STATUS_REOPEN,
        from_status=status,
    )
    if transition is None:
        return ""
    decision = status_policy.evaluate_transition(
        conn,
        row,
        transition,
        effective_uid=target,
        project_role=role,
        now_ms=guard.now_ms(),
    )
    return decision.authz_action if decision.allowed else ""


def reopen_resolved(
    conn: sqlite3.Connection,
    story_id: str,
    *,
    actor_uid: str,
    actor_owner_uid: str = "",
    actor_kind: str = "",
    actor_audit_uid: str = "",
    project_role: str = "",
    effective_uid: str = "",
    reason: str,
    evidence: Any = None,
    expected_revision: int | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """完成确认打回：``resolved|reviewed|accepted -> reopen``（**必须给原因**）。

    保留历史结论：``resolved_at_ms`` 与已有 ``domain_events`` 一行都不改，
    只把状态推回执行态并 ``reopen_count + 1``。

    责任身份（0.5.4 · #406，先原路径后兜底，同 :func:`confirm_done`）：原 Verifier /
    人类 owner 路径（``issue:confirm_verifier``）先判；被「你不是这条确认链上的人」
    拒绝时，``resolved`` 上当前 ``reviewer_uid``（``issue:reopen_reviewer``）、
    ``reviewed`` 上当前 ``qa_uid``（``issue:reopen_qa``）、或 maintainer / owner
    （``issue:reopen_maintainer``，覆盖 resolved / reviewed）兜底。
    ``accepted -> reopen`` 不走责任身份分支（保持现状）。

    Raises:
        LifecycleError: ``reason_required`` / ``already_terminal`` /
            ``invalid_transition`` / 与 :func:`confirm_done` 相同的确认权错误。
    """
    sid = str(story_id or "").strip()
    if not sid:
        raise LifecycleError(CODE_INVALID_ARGUMENT, "story_id 必填")
    actor = str(actor_uid or "").strip()
    if not actor:
        raise LifecycleError(CODE_INVALID_ARGUMENT, "actor_uid 必填（打回必须有主体）")
    why = str(reason or "").strip()
    if not why:
        raise LifecycleError(CODE_REASON_REQUIRED, "打回必须给出原因（reason）")

    row = _require_row(conn, sid)
    status = _status_of(row)
    _guard_not_terminal(row, action="reopen")
    if status == STATUS_ACCEPTED:
        # ``accepted -> reopen``：固定原路径（不读取配置角色 / any_developer）。
        pass
    else:
        try:
            status_policy.require_transition(
                conn, row, effect=status_policy.EFFECT_REOPEN, to_status=STATUS_REOPEN
            )
        except status_policy.PolicyError as exc:
            raise LifecycleError(exc.code, str(exc), **exc.detail) from exc
    current_rev = _check_expected_revision(row, expected_revision, sid=sid)
    evidence_ref = _evidence_ref(evidence)
    when = int(now_ms if now_ms is not None else guard.now_ms())
    snapshot_before = issue_gates.snapshot_ref_of(row)

    effective = str(effective_uid or "").strip() or actor
    try:
        branch = reopen_responsibility(
            conn,
            row,
            effective_uid=effective,
            project_role=project_role,
            status=status,
        )
    except status_policy.PolicyError as exc:
        raise LifecycleError(exc.code, str(exc), **exc.detail) from exc
    authz_action = AUTHZ_CONFIRM_VERIFIER
    try:
        policy, verifier = _authorize_confirmation(
            conn,
            row,
            actor_uid=actor,
            actor_owner_uid=actor_owner_uid,
            actor_kind=actor_kind,
        )
    except LifecycleError as exc:
        if not branch or exc.code not in _CONFIRM_IDENTITY_CODES:
            raise
        # 责任身份兜底：不强制 actor 等于 verifier（列按既有值保留，不伪造）。
        policy = effective_completion_policy(row)
        verifier = _text(row, "verifier_uid")
        authz_action = branch
    # 同 confirm_done：责任身份分支的事件 actor 记实际执行人，原路径不变。
    event_actor = actor if authz_action != AUTHZ_CONFIRM_VERIFIER else (verifier or actor)

    columns = guard.table_columns(conn, "issues")
    sets: list[str] = ["archived_at = NULL"]
    params: list[Any] = []
    if "reopen_count" in columns:
        # 返工让交付快照前进（snapshot_ref = 交付轮次）⇒ 旧快照上的门禁 pass 全部失效。
        sets.append("reopen_count = reopen_count + 1")
    _apply_update(
        conn,
        sid,
        # 同上：打回落点也是「写 issues.status」的入口，必须进审计登记表。
        statement="UPDATE issues SET status = 'reopen'",
        sets=sets,
        params=params,
        expected_status=status,
        expected_revision=current_rev if "revision" in columns else None,
    )
    new_rev = current_rev + 1 if "revision" in columns else current_rev
    reopen_count = _int(row, "reopen_count") + (1 if "reopen_count" in columns else 0)

    _emit(
        conn,
        action=ACTION_REOPENED,
        sid=sid,
        actor_uid=event_actor,
        actor_kind=actor_kind,
        owner_uid=str(actor_owner_uid or "").strip(),
        project_id=_text(row, "project_id"),
        before_rev=current_rev,
        after_rev=new_rev,
        payload={
            "previous_status": status,
            "new_status": STATUS_REOPEN,
            "policy": policy,
            "authz_action": authz_action,
            "reopened_by": effective,
            "reason": why,
            "evidence_ref": evidence_ref,
            "reopen_count": reopen_count,
            "snapshot_before": snapshot_before,
            "snapshot_after": f"cycle:{reopen_count}",
            "gates_invalidated": True,
        },
        now_ms=when,
        audit_actor_uid=actor_audit_uid,
    )
    return {
        "story_id": sid,
        "issue_id": sid,
        "status": STATUS_REOPEN,
        "previous_status": status,
        "changed": True,
        "policy": policy,
        "verifier_uid": verifier,
        "authz_action": authz_action,
        "reason": why,
        "reopen_count": reopen_count,
        "snapshot_ref": f"cycle:{reopen_count}",
        "revision": new_rev,
    }


# ── ②b Issue 级门禁判定（0.4.0 · 054）────────────────────────────────────

def _is_maintainer_role(project_role: str) -> bool:
    """0.5.4 · #406：维护者及以上（maintainer / owner）不受责任身份限制。

    空 ``project_role`` ⇒ False（老调用点 / 无法确认角色 ⇒ 保守走责任人槽位比对）。
    """
    return authz.ROLE_ORDER.get(str(project_role or "").strip().lower(), 0) >= authz.ROLE_ORDER[
        "maintainer"
    ]


def _normalize_gate_key(gate_key: str) -> str:
    """门禁 key 规范化 + 合法性校验（未知门禁 ⇒ ``invalid_argument``）。"""
    key = str(gate_key or "").strip().lower()
    if key not in issue_gates.GATE_KEYS:
        raise LifecycleError(
            CODE_INVALID_ARGUMENT,
            f"未知门禁：{gate_key!r}",
            allowed=list(issue_gates.GATE_KEYS),
        )
    return key


def _gate_request_args(
    *,
    key: str,
    story_id: str,
    actor_uid: str,
    reason: str,
    authz_action: str,
) -> tuple[str, str, str, str, str]:
    """门禁写入口共用的入参清洗：返回 ``(sid, actor, why, act_authz, label)``。

    只做 id / 主体必填与字符串规范化；``reason`` 何时必填（rework / late 必填）
    由各入口自己判，错误文案也归各自入口。
    """
    sid = str(story_id or "").strip()
    if not sid:
        raise LifecycleError(CODE_INVALID_ARGUMENT, "story_id 必填")
    actor = str(actor_uid or "").strip()
    if not actor:
        raise LifecycleError(CODE_INVALID_ARGUMENT, "actor_uid 必填（门禁判定必须有主体）")
    why = str(reason or "").strip()
    act_authz = str(authz_action or "").strip()
    label = "Review" if key == issue_gates.GATE_REVIEW else "QA"
    return sid, actor, why, act_authz, label


def gate_decision(
    conn: sqlite3.Connection,
    story_id: str,
    *,
    gate_key: str,
    decision: str,
    actor_uid: str,
    actor_owner_uid: str = "",
    actor_kind: str = "",
    actor_audit_uid: str = "",
    project_role: str = "",
    effective_uid: str = "",
    authz_action: str = "",
    reason: str = "",
    evidence: Any = None,
    expected_revision: int | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Issue 级 Review / QA 门禁判定（``pass`` / ``rework``）—— 顺序门禁的唯一写入口。

    对象是**整个 Issue 交付**（当前交付快照 ``snapshot_ref = cycle:<reopen_count>``）：
    结论落 ``issue_gate_results``（只追加）并推进状态：``review pass`` ⇒ ``reviewed``；
    ``qa pass`` ⇒ ``accepted``；任一 ``rework`` ⇒ 打回 ``reopen``（``reopen_count
    + 1`` ⇒ 快照前进 ⇒ 旧快照上的 ``pass`` 全部失效，修复后必须重新按顺序过门）。

    责任身份（0.5.4 · #406，全局规则）：``project_role`` 给的是**生效身份**在该项目里
    的角色。**maintainer / owner** 不受责任身份限制（``maintainer_bypass``，不必是当前
    ``reviewer_uid`` / ``qa_uid``）；**developer** 必须是当前判定人（槽位比对不变）。
    槽位缺失（``*_uid_required``）、顺序门禁（``review_not_passed``）、自评
    （``self_review`` / ``self_qa``）与门禁策略都不变。不给 ``project_role``（直接调用
    生命周期服务的老调用点）⇒ 逐字保持旧口径：只认槽位持有人。

    Raises:
        LifecycleError: ``invalid_transition`` / ``review_not_passed`` /
            ``reason_required`` / ``version_conflict``，以及门禁权限与独立性码
            （``reviewer_uid_required`` / ``qa_uid_required`` / ``not_reviewer`` /
            ``not_qa`` / ``self_review`` / ``self_qa`` / ``owner_unknown``）。
    """
    key = _normalize_gate_key(gate_key)
    verdict = str(decision or "").strip().lower()
    if verdict not in (issue_gates.DECISION_PASS, issue_gates.DECISION_REWORK):
        raise LifecycleError(
            CODE_INVALID_ARGUMENT,
            f"门禁 decision 只能是 pass / rework，收到 {decision!r}",
        )
    sid, actor, why, act_authz, label = _gate_request_args(
        key=key,
        story_id=story_id,
        actor_uid=actor_uid,
        reason=reason,
        authz_action=authz_action,
    )
    if verdict == issue_gates.DECISION_REWORK and not why:
        raise LifecycleError(CODE_REASON_REQUIRED, f"{label} 判 rework 必须给出原因（reason）")

    row = _require_row(conn, sid)
    status = _status_of(row)
    _guard_not_terminal(row, action=key)
    plan = issue_gates.gate_plan(conn, row)
    info = plan[key]
    if not info["required"]:
        raise LifecycleError(
            CODE_INVALID_TRANSITION,
            f"{label} 门禁未生效（policy={info['policy']} source={info['source']}）：不能判",
            gate_key=key,
            policy=info["policy"],
            source=info["source"],
        )
    # 0.6.0 · #407 M1b：入口状态 / 目标状态都来自**策略引擎**（唯一判定面）。
    # 默认矩阵下逐项等价：review 只从 resolved 出发；qa 从 resolved / reviewed 出发。
    gate_effect = (
        status_policy.EFFECT_REVIEW_PASS if key == issue_gates.GATE_REVIEW else status_policy.EFFECT_QA_PASS
    )
    gate_target = STATUS_REVIEWED if key == issue_gates.GATE_REVIEW else STATUS_ACCEPTED
    try:
        transition = status_policy.require_transition(
            conn, row, effect=gate_effect, to_status=gate_target
        )
    except status_policy.PolicyError as exc:
        raise LifecycleError(exc.code, str(exc), **exc.detail) from exc
    if key == issue_gates.GATE_QA and status == STATUS_RESOLVED and plan["review"]["required"]:
        # 顺序门禁：Review 生效时不能跳过它直接判 QA（设计 §3.2 不允许的迁移）。
        raise LifecycleError(
            issue_gates.CODE_REVIEW_NOT_PASSED,
            "Review 门禁尚未 pass：QA 只能对已通过 Review 的交付判定",
            gate_key=key,
            review_decision=None,
        )

    current_rev = _check_expected_revision(row, expected_revision, sid=sid)
    when = int(now_ms if now_ms is not None else guard.now_ms())
    snapshot = plan["snapshot_ref"]

    try:
        # 责任身份比对的是**生效身份**（acting_as=owner ⇒ 归属人），审计 actor 仍是原主体。
        responder = str(effective_uid or "").strip() or actor
        role_authorized: bool | None = None
        if str(project_role or "").strip():
            access = status_policy.evaluate_transition(
                conn,
                row,
                transition,
                effective_uid=responder,
                project_role=project_role,
                now_ms=when,
            )
            if not access.allowed:
                deny_code = (
                    CODE_NOT_REVIEWER if key == issue_gates.GATE_REVIEW else CODE_NOT_QA
                )
                raise LifecycleError(
                    access.code or deny_code,
                    access.message or "当前 Issue 角色不允许这道门禁判定",
                    gate_key=key,
                    transition_key=transition.transition_key,
                    policy_key=transition.policy_key,
                    **access.detail,
                )
            role_authorized = True
            if not act_authz:
                act_authz = access.authz_action
            maintainer_bypass = access.via == "maintainer"
        else:
            # 老调用点（拿不到 project_role）：逐字保持 0.5.4 口径 —— 只认槽位持有人。
            maintainer_bypass = _is_maintainer_role(project_role)
        auth = issue_gates.authorize_decider(
            conn,
            row,
            key,
            actor_uid=responder,
            actor_owner_uid=actor_owner_uid,
            maintainer_bypass=maintainer_bypass,
            role_authorized=role_authorized,
        )
    except issue_gates.IssueGateError as exc:
        raise LifecycleError(exc.code, str(exc), **exc.detail) from exc
    # 0.8.3 · #510：实际下判人 + 判定人来源 / 策略模式 / 是否同一责任主体（审计留痕）。
    decider = str(auth.get("decider") or "")
    decider_source = str(auth.get("decider_source") or issue_gates.DECIDER_SOURCE_SLOT)
    decider_mode = str(auth.get("decider_mode") or status_policy.DECIDER_MODE_INDEPENDENT)
    self_decided = bool(auth.get("self_decided"))

    try:
        evidence_ref = issue_gates.serialize_evidence(evidence)
        pr_refs = issue_gates.extract_pr_refs(evidence)
        result_id = issue_gates.append_result(
            conn,
            sid,
            key,
            decision=verdict,
            decided_by=decider,
            reason=why,
            evidence=evidence,
            snapshot_ref=snapshot,
            now_ms=when,
            decider_source=decider_source,
            decider_mode=decider_mode,
            self_decided=self_decided,
        )
    except issue_gates.IssueGateError as exc:
        raise LifecycleError(exc.code, str(exc), **exc.detail) from exc

    columns = guard.table_columns(conn, "issues")
    gate_event = (
        issue_gates.ACTION_REVIEW_PASSED if key == issue_gates.GATE_REVIEW else issue_gates.ACTION_QA_PASSED
    ) if verdict == issue_gates.DECISION_PASS else (
        issue_gates.ACTION_REVIEW_REWORK if key == issue_gates.GATE_REVIEW else issue_gates.ACTION_QA_REWORK
    )

    if verdict == issue_gates.DECISION_PASS:
        target = (
            STATUS_REVIEWED if key == issue_gates.GATE_REVIEW else STATUS_ACCEPTED
        )
        if key == issue_gates.GATE_QA and status == STATUS_RESOLVED:
            # Review 在 resolve 之后才被关闭 / 跳过 ⇒ 本快照还没有 review 结论；
            # QA 直接判 pass 的这一刻补记 review=skipped（跳过不进 reviewed）。
            try:
                issue_gates.record_skips(
                    conn,
                    sid,
                    row,
                    actor_uid=actor,
                    actor_kind=actor_kind,
                    actor_owner_uid=str(actor_owner_uid or "").strip(),
                    reason="review gate not required when QA decided",
                    now_ms=when,
                    before_rev=current_rev,
                    after_rev=current_rev + 1 if "revision" in columns else current_rev,
                    gate_keys=(issue_gates.GATE_REVIEW,),
                )
            except issue_gates.IssueGateError as exc:
                raise LifecycleError(exc.code, str(exc), **exc.detail) from exc
        _apply_update(
            conn,
            sid,
            # 两个新状态各一条字面量写入口（``test_flow_reopen_guard`` 扫得到）。
            statement=(
                "UPDATE issues SET status = 'reviewed'"
                if target == STATUS_REVIEWED
                else "UPDATE issues SET status = 'accepted'"
            ),
            sets=[],
            params=[],
            expected_status=status,
            expected_revision=current_rev if "revision" in columns else None,
        )
        new_rev = current_rev + 1 if "revision" in columns else current_rev
        payload = {
            "gate_key": key,
            "decision": verdict,
            "decided_by": decider,
            "authz_action": act_authz,
            "snapshot_ref": snapshot,
            "reason": why,
            "evidence_ref": evidence_ref,
            "gate_result_id": result_id,
            "previous_status": status,
            "to_status": target,
            "pr_refs": pr_refs,
            "decider_source": decider_source,
            "decider_mode": decider_mode,
            "self_decided": self_decided,
        }
        _emit(
            conn,
            action=gate_event,
            sid=sid,
            actor_uid=actor,
            actor_kind=actor_kind,
            owner_uid=str(actor_owner_uid or "").strip(),
            project_id=_text(row, "project_id"),
            before_rev=current_rev,
            after_rev=new_rev,
            payload=payload,
            now_ms=when,
            audit_actor_uid=actor_audit_uid,
        )
        _emit(
            conn,
            action=ACTION_REVIEWED if target == STATUS_REVIEWED else ACTION_ACCEPTED,
            sid=sid,
            actor_uid=actor,
            actor_kind=actor_kind,
            owner_uid=str(actor_owner_uid or "").strip(),
            project_id=_text(row, "project_id"),
            before_rev=current_rev,
            after_rev=new_rev,
            payload=dict(payload),
            now_ms=when,
            audit_actor_uid=actor_audit_uid,
        )
        return {
            "story_id": sid,
            "issue_id": sid,
            "status": target,
            "previous_status": status,
            "changed": True,
            "gate_key": key,
            "decision": verdict,
            "decided_by": decider,
            "authz_action": act_authz,
            "snapshot_ref": snapshot,
            "gate_result_id": result_id,
            "decider_source": decider_source,
            "decider_mode": decider_mode,
            "self_decided": self_decided,
            "revision": new_rev,
        }

    # ── rework：打回执行态；旧快照上的 pass 全部失效（快照随 reopen_count 前进）──
    sets: list[str] = ["archived_at = NULL"]
    if "reopen_count" in columns:
        sets.append("reopen_count = reopen_count + 1")
    _apply_update(
        conn,
        sid,
        statement="UPDATE issues SET status = 'reopen'",
        sets=sets,
        params=[],
        expected_status=status,
        expected_revision=current_rev if "revision" in columns else None,
    )
    new_rev = current_rev + 1 if "revision" in columns else current_rev
    reopen_count = _int(row, "reopen_count") + (1 if "reopen_count" in columns else 0)
    payload = {
        "gate_key": key,
        "decision": verdict,
        "decided_by": decider,
        "authz_action": act_authz,
        "snapshot_ref": snapshot,
        "reason": why,
        "evidence_ref": evidence_ref,
        "gate_result_id": result_id,
        "previous_status": status,
        "to_status": STATUS_REOPEN,
        "reopen_count": reopen_count,
        "snapshot_before": snapshot,
        "snapshot_after": f"cycle:{reopen_count}",
        "gates_invalidated": True,
        "pr_refs": pr_refs,
        "decider_source": decider_source,
        "decider_mode": decider_mode,
        "self_decided": self_decided,
    }
    _emit(
        conn,
        action=gate_event,
        sid=sid,
        actor_uid=actor,
        actor_kind=actor_kind,
        owner_uid=str(actor_owner_uid or "").strip(),
        project_id=_text(row, "project_id"),
        before_rev=current_rev,
        after_rev=new_rev,
        payload=payload,
        now_ms=when,
        audit_actor_uid=actor_audit_uid,
    )
    _emit(
        conn,
        action=ACTION_REOPENED,
        sid=sid,
        actor_uid=actor,
        actor_kind=actor_kind,
        owner_uid=str(actor_owner_uid or "").strip(),
        project_id=_text(row, "project_id"),
        before_rev=current_rev,
        after_rev=new_rev,
        payload={
            "previous_status": status,
            "new_status": STATUS_REOPEN,
            "reason": f"{key}_rework",
            "detail_reason": why,
            "reopen_count": reopen_count,
            "snapshot_before": snapshot,
            "snapshot_after": f"cycle:{reopen_count}",
            "gates_invalidated": True,
            "gate_key": key,
            "gate_result_id": result_id,
        },
        now_ms=when,
        audit_actor_uid=actor_audit_uid,
    )
    return {
        "story_id": sid,
        "issue_id": sid,
        "status": STATUS_REOPEN,
        "previous_status": status,
        "changed": True,
        "gate_key": key,
        "decision": verdict,
        "decided_by": decider,
        "authz_action": act_authz,
        "snapshot_ref": snapshot,
        "gate_result_id": result_id,
        "reason": why,
        "reopen_count": reopen_count,
        "decider_source": decider_source,
        "decider_mode": decider_mode,
        "self_decided": self_decided,
        "revision": new_rev,
    }


# ── ②b2 管理员状态纠错（0.7.0 · #434 M5）──────────────────────────────────

def valid_status_catalog(conn: sqlite3.Connection | None) -> tuple[str, ...]:
    """当前有效状态目录的 key 列表（内置 7 个 + 未软删的自定义状态）。

    真源是 :func:`workflow_config.list_statuses`（老库缺表 ⇒ 内置 7 个）；
    这里只投影 key，并**显式去掉 ``archived``** —— 归档不是纠错的目标状态
    （归档 / 恢复走既有 archive / reopen 语义）。``closed`` 不在目录里，自然被拒。
    """
    try:
        rows = workflow_config.list_statuses(conn)
    except sqlite3.Error:
        rows = []
    keys = [str(item.get("key") or "").strip().lower() for item in rows]
    return tuple(key for key in keys if key and key != STATUS_ARCHIVED)


def correct_status(
    conn: sqlite3.Connection,
    story_id: str,
    *,
    target_status: str,
    reason: str,
    actor_uid: str,
    actor_owner_uid: str = "",
    actor_kind: str = "",
    actor_audit_uid: str = "",
    project_role: str = "",
    effective_uid: str = "",
    evidence: Any = None,
    expected_revision: int | None = None,
    authz_action: str = AUTHZ_CORRECT_STATUS,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """管理员状态纠错：**任意来源状态 → 项目当前有效的任意状态**（0.7.0 · #434 M5）。

    纠错不是 ``reopen``：它不按状态迁移矩阵走，也不复用任何正常迁移入口。
    它是**唯一**新增的管理员覆盖入口，固定 ``maintainer`` 及以上、强制 ``reason``、
    强制审计（只追加 ``domain_events``，事件动作 :data:`ACTION_STATUS_CORRECTED`）。

    语义（设计《#434 状态纠错方案 v3》§三）：

    - 来源状态任意：含 ``done``，以及 ``status='archived'`` 的归档行（离开归档时清
      ``archived_at``，``archived_from_status`` / ``archive_reason`` 等审计字段保留）；
    - 目标状态必须是项目当前有效状态目录里的 key（内置 7 个 + 未软删自定义状态）；
      ``archived`` 永远不是目标；合法但等于当前状态 ⇒ ``changed=False``（不写库、
      不写事件、不前进快照）；
    - 状态真的变化时：``status = target_status``、``reopen_count += 1``（交付快照
      ``cycle:N -> cycle:N+1``，避免旧 ``skipped`` / ``pass`` 套到新状态上）、
      ``revision += 1``；不清空 / 不回填 ``resolved_at_ms`` / ``verified_at_ms``；
    - 不写 ``issue_gate_results``、不伪造 pass / rework、不自动补 reviewer / qa、
      不改写 Task / Flow / 版本 —— 纠正到 ``resolved`` 之后由正常流程与读面按真实
      门禁结论展示。

    Raises:
        LifecycleError: ``story_not_found`` / ``invalid_argument`` /
            ``reason_required`` / ``invalid_status`` / ``forbidden_role`` /
            ``version_conflict``。
    """
    sid = str(story_id or "").strip()
    if not sid:
        raise LifecycleError(CODE_INVALID_ARGUMENT, "story_id 必填")
    actor = str(actor_uid or "").strip()
    if not actor:
        raise LifecycleError(CODE_INVALID_ARGUMENT, "actor_uid 必填（状态纠错必须有主体）")
    target = str(target_status or "").strip().lower()
    if not target:
        raise LifecycleError(CODE_INVALID_ARGUMENT, "target_status 必填")
    why = str(reason or "").strip()
    if not why:
        raise LifecycleError(CODE_REASON_REQUIRED, "状态纠错必须给出原因（reason）")
    if not _is_maintainer_role(project_role):
        raise LifecycleError(
            authz.CODE_FORBIDDEN_ROLE,
            "状态纠错只对项目 maintainer 及以上开放",
            project_role=str(project_role or ""),
            required_role="maintainer",
        )

    row = _require_row(conn, sid)
    status = _status_of(row)
    catalog = valid_status_catalog(conn)
    if target not in catalog:
        raise LifecycleError(
            CODE_INVALID_STATUS,
            f"目标状态不在当前有效状态目录里：{target!r}",
            target_status=target,
            allowed=list(catalog),
        )
    current_rev = _check_expected_revision(row, expected_revision, sid=sid)
    reopen_before = _int(row, "reopen_count")
    snapshot_before = issue_gates.snapshot_ref_of(row)
    effective = str(effective_uid or "").strip() or actor
    when = int(now_ms if now_ms is not None else guard.now_ms())

    if target == status:
        return {
            "story_id": sid,
            "issue_id": sid,
            "status": status,
            "from_status": status,
            "to_status": target,
            "previous_status": status,
            "changed": False,
            "reason": why,
            "evidence_ref": "",
            "corrected_by": effective,
            "authz_action": str(authz_action or AUTHZ_CORRECT_STATUS),
            "reopen_count": reopen_before,
            "reopen_count_before": reopen_before,
            "reopen_count_after": reopen_before,
            "snapshot_before": snapshot_before,
            "snapshot_ref": snapshot_before,
            "revision": current_rev,
        }

    evidence_ref = _evidence_ref(evidence)

    columns = guard.table_columns(conn, "issues")
    sets: list[str] = []
    params: list[Any] = [target]
    if "archived_at" in columns:
        # 离开归档：清 archived_at；归档审计字段（archived_from_status 等）保留。
        sets.append("archived_at = NULL")
    if "reopen_count" in columns:
        # 状态变化 ⇒ 交付快照前进（旧 skipped / pass 不套到纠错后的状态上）。
        sets.append("reopen_count = reopen_count + 1")
    _apply_update(
        conn,
        sid,
        # 状态字面量写的是占位符：目标是数据（项目状态目录里的任意 key），
        # 不是固定落点。这条语句仍是「写 issues.status」的入口，登记在
        # tests/test_flow_reopen_guard.py::ISSUE_STATUS_WRITERS。
        statement="UPDATE issues SET status = ?",
        sets=sets,
        params=params,
        expected_status=status,
        expected_revision=current_rev if "revision" in columns else None,
    )
    new_rev = current_rev + 1 if "revision" in columns else current_rev
    reopen_after = reopen_before + (1 if "reopen_count" in columns else 0)
    snapshot_after = f"cycle:{reopen_after}"
    event_id = _emit(
        conn,
        action=ACTION_STATUS_CORRECTED,
        sid=sid,
        actor_uid=effective,
        actor_kind=actor_kind,
        owner_uid=str(actor_owner_uid or "").strip(),
        project_id=_text(row, "project_id"),
        before_rev=current_rev,
        after_rev=new_rev,
        payload={
            "from_status": status,
            "to_status": target,
            "reason": why,
            "evidence_ref": evidence_ref,
            "corrected_by": effective,
            "authz_action": str(authz_action or AUTHZ_CORRECT_STATUS),
            "previous_revision": current_rev,
            "revision": new_rev,
            "reopen_count_before": reopen_before,
            "reopen_count_after": reopen_after,
            "snapshot_before": snapshot_before,
            "snapshot_after": snapshot_after,
            "correction": True,
        },
        now_ms=when,
        audit_actor_uid=actor_audit_uid,
    )
    # 结构化应用日志（运维检索用）：一条 JSON 行，字段与事件 payload 同源。
    logger.info(
        "issue.status_corrected %s",
        json.dumps(
            {
                "action": ACTION_STATUS_CORRECTED,
                "issue_id": sid,
                "project_id": _text(row, "project_id"),
                "from_status": status,
                "to_status": target,
                "reason": why,
                "evidence_ref": evidence_ref,
                "corrected_by": effective,
                "authz_action": str(authz_action or AUTHZ_CORRECT_STATUS),
                "previous_revision": current_rev,
                "revision": new_rev,
                "reopen_count_before": reopen_before,
                "reopen_count_after": reopen_after,
                "snapshot_before": snapshot_before,
                "snapshot_after": snapshot_after,
                "correction": True,
                "event_id": event_id,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ),
    )
    return {
        "story_id": sid,
        "issue_id": sid,
        "status": target,
        "from_status": status,
        "to_status": target,
        "previous_status": status,
        "changed": True,
        "reason": why,
        "evidence_ref": evidence_ref,
        "corrected_by": effective,
        "authz_action": str(authz_action or AUTHZ_CORRECT_STATUS),
        "reopen_count": reopen_after,
        "reopen_count_before": reopen_before,
        "reopen_count_after": reopen_after,
        "snapshot_before": snapshot_before,
        "snapshot_ref": snapshot_after,
        "snapshot_after": snapshot_after,
        "event_id": event_id,
        "revision": new_rev,
    }


# ── ②b3 done Issue 事后门禁 verdict 补记（0.8.3 · #434 M1）─────────────────

def _late_previous_of(item: Mapping[str, Any] | None) -> str:
    """已有结论行里服务端注入的 ``late_verdict.previous_decision``（没有 ⇒ 空串）。"""
    if not item:
        return ""
    evidence = item.get("evidence")
    if not isinstance(evidence, Mapping):
        return ""
    marker = evidence.get(issue_gates.RESERVED_EVIDENCE_KEY)
    if not isinstance(marker, Mapping):
        return ""
    return str(marker.get("previous_decision") or "")


def backfill_gate_verdict(
    conn: sqlite3.Connection,
    story_id: str,
    *,
    gate_key: str,
    decision: str = issue_gates.DECISION_PASS,
    reason: str = "",
    evidence: Any = None,
    actor_uid: str,
    actor_owner_uid: str = "",
    actor_kind: str = "",
    actor_audit_uid: str = "",
    project_role: str = "",
    effective_uid: str = "",
    authz_action: str = "",
    expected_revision: int | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """**事后门禁判定（late verdict）**：对已冻结的 ``done`` 交付快照现在做一次判定。

    0.8.3 · #434 M1 的唯一写入口（HTTP：``POST /v1/issues/{issueId}/gates/{gateKey}/late-verdicts``）。
    它是「迟到但真实的判定」，**不是**把 pass 倒签回过去，也不改状态：

    - 只允许 ``decision=pass``（``rework`` 走状态纠错 + 正常门禁；``skipped`` 只由策略跳过写）；
    - 只允许 ``status='done'`` 且未归档（``archived`` 历史冻结，先 ``status-corrections`` 离开）；
    - 门禁**配置层**生效（:func:`issue_gates.configured_required`；**忽略** skipped 历史覆盖）
      才可补 —— 「开关事后打开不追溯」仍成立，只有持判定权的人显式提交才产生新结论；
    - QA 顺序：review 当前配置层生效时，当前快照 review 必须已 ``pass``（否则 ``review_not_passed``）；
    - 当前快照最新已 ``pass`` ⇒ ``changed=False``（零写入 / 零事件 / 不涨 revision）；
    - 权限与 :func:`gate_decision` 对称（maintainer 旁路 / developer 槽位 / 槽位存在性 /
      owner 级独立性），``decided_by`` 记实际下判人；
    - 落库：新结论行 ``decision=pass`` + ``verdict_origin='late'`` + ``created_at_ms=now`` +
      ``snapshot_ref`` 当前快照 + 服务端注入 ``evidence.late_verdict`` 审计标记；
    - 事务内 ``revision + 1`` CAS（``WHERE … AND status='done'``）与 append / 事件同事务；
    - **不**改 ``status`` / ``reopen_count`` / 快照 / 时间戳；**不**写 ``issue.reviewed`` /
      ``issue.accepted`` / ``issue.done``；只写一条 ``issue.gate_verdict_backfilled`` +
      一条同源结构化日志。

    Raises:
        LifecycleError: ``story_not_found`` / ``invalid_argument`` / ``reason_required`` /
            ``invalid_transition`` / ``review_not_passed`` / ``version_conflict``，以及
            门禁权限与独立性码（``reviewer_uid_required`` / ``qa_uid_required`` /
            ``not_reviewer`` / ``not_qa`` / ``self_review`` / ``self_qa`` / ``owner_unknown``）。
    """
    key = _normalize_gate_key(gate_key)
    verdict = str(decision or "").strip().lower()
    if verdict != issue_gates.DECISION_PASS:
        raise LifecycleError(
            CODE_INVALID_ARGUMENT,
            f"late verdict 只允许 decision=pass，收到 {decision!r}",
            allowed=[issue_gates.DECISION_PASS],
        )
    sid, actor, why, act_authz, label = _gate_request_args(
        key=key,
        story_id=story_id,
        actor_uid=actor_uid,
        reason=reason,
        authz_action=authz_action,
    )
    if not why:
        raise LifecycleError(CODE_REASON_REQUIRED, f"{label} late verdict 必须给出原因（reason）")
    try:
        issue_gates.reject_reserved_evidence_key(evidence)
        issue_gates.require_evidence(evidence)
        pr_refs = issue_gates.extract_pr_refs(evidence)
    except issue_gates.IssueGateError as exc:
        raise LifecycleError(exc.code, str(exc), **exc.detail) from exc

    row = _require_row(conn, sid)
    status = _status_of(row)
    if status != STATUS_DONE or _text(row, "archived_at"):
        raise LifecycleError(
            CODE_INVALID_TRANSITION,
            f"late verdict 只能对未归档的 done Issue 使用（当前 status={status or '-'}）",
            gate_key=key,
            status=status,
            required_status=[STATUS_DONE],
        )
    project_id = _text(row, "project_id")
    is_required, policy, source = issue_gates.configured_required(
        row, key, switch_on=lambda g: issue_gates.project_switch_on(conn, project_id, g)
    )
    if not is_required:
        raise LifecycleError(
            CODE_INVALID_TRANSITION,
            f"{label} 门禁未生效（policy={policy} source={source}）：没有可补的判定",
            gate_key=key,
            policy=policy,
            source=source,
        )
    snapshot = issue_gates.snapshot_ref_of(row)
    if key == issue_gates.GATE_QA:
        review_on, _review_policy, _review_source = issue_gates.configured_required(
            row,
            issue_gates.GATE_REVIEW,
            switch_on=lambda g: issue_gates.project_switch_on(conn, project_id, g),
        )
        if review_on:
            review_latest = issue_gates.current_decision(
                conn, sid, issue_gates.GATE_REVIEW, snapshot
            )
            if (review_latest or {}).get("decision") != issue_gates.DECISION_PASS:
                raise LifecycleError(
                    issue_gates.CODE_REVIEW_NOT_PASSED,
                    "Review 门禁尚未 pass：QA 只能对已通过 Review 的交付判定",
                    gate_key=key,
                    review_decision=(review_latest or {}).get("decision"),
                )

    latest = issue_gates.current_decision(conn, sid, key, snapshot)
    current_rev = _check_expected_revision(row, expected_revision, sid=sid)
    when = int(now_ms if now_ms is not None else guard.now_ms())

    if latest is not None and latest.get("decision") == issue_gates.DECISION_PASS:
        # 自然幂等：当前快照最新已 pass ⇒ 200 changed=false（零写入 / 零事件 / 不涨 revision）。
        return {
            "story_id": sid,
            "issue_id": sid,
            "status": status,
            "previous_status": status,
            "changed": False,
            "gate_key": key,
            "decision": issue_gates.DECISION_PASS,
            "decided_by": str(latest.get("decided_by") or ""),
            "authz_action": act_authz,
            "snapshot_ref": snapshot,
            "gate_result_id": str(latest.get("gate_result_id") or ""),
            "reason": why,
            "late": bool(latest.get("late")),
            "previous_decision": _late_previous_of(latest),
            "verdict_origin": str(
                latest.get("verdict_origin") or issue_gates.VERDICT_ORIGIN_GATE
            ),
            "decider_source": str(
                latest.get("decider_source") or issue_gates.DECIDER_SOURCE_SLOT
            ),
            "decider_mode": str(
                latest.get("decider_mode") or status_policy.DECIDER_MODE_INDEPENDENT
            ),
            "self_decided": bool(latest.get("self_decided")),
            "reopen_count": _int(row, "reopen_count"),
            "revision": current_rev,
        }
    if latest is not None and latest.get("decision") != issue_gates.DECISION_SKIPPED:
        raise LifecycleError(
            CODE_INVALID_TRANSITION,
            f"当前快照上该门禁已有结论 {latest.get('decision')!r}：不能再补记",
            gate_key=key,
            decision=str(latest.get("decision") or ""),
        )
    previous_decision = "skipped" if latest is not None else "none"

    gate_effect = (
        status_policy.EFFECT_REVIEW_PASS
        if key == issue_gates.GATE_REVIEW
        else status_policy.EFFECT_QA_PASS
    )
    gate_target = STATUS_REVIEWED if key == issue_gates.GATE_REVIEW else STATUS_ACCEPTED
    try:
        # 责任身份比对的是**生效身份**（acting_as=owner ⇒ 归属人），审计 actor 仍是原主体。
        responder = str(effective_uid or "").strip() or actor
        role_authorized: bool | None = None
        maintainer_bypass = False
        if str(project_role or "").strip():
            # done 上没有该 effect 的迁移边 ⇒ union_on_missing 按同 effect 边并集判角色矩阵
            # （坏策略 fail closed ``workflow_config_invalid``）。
            try:
                access = status_policy.decide_developer(
                    conn,
                    row,
                    effect=gate_effect,
                    to_status=gate_target,
                    effective_uid=responder,
                    project_role=project_role,
                    now_ms=when,
                    union_on_missing=True,
                )
            except status_policy.PolicyError as exc:
                raise LifecycleError(exc.code, str(exc), **exc.detail) from exc
            if not access.allowed:
                deny_code = (
                    CODE_NOT_REVIEWER if key == issue_gates.GATE_REVIEW else CODE_NOT_QA
                )
                raise LifecycleError(
                    access.code or deny_code,
                    access.message or "当前 Issue 角色不允许这道门禁判定",
                    gate_key=key,
                    **access.detail,
                )
            role_authorized = True
            if not act_authz:
                act_authz = access.authz_action
            maintainer_bypass = access.via == "maintainer"
        auth = issue_gates.authorize_decider(
            conn,
            row,
            key,
            actor_uid=responder,
            actor_owner_uid=actor_owner_uid,
            maintainer_bypass=maintainer_bypass,
            role_authorized=role_authorized,
        )
    except issue_gates.IssueGateError as exc:
        raise LifecycleError(exc.code, str(exc), **exc.detail) from exc
    decider = str(auth.get("decider") or "")
    decider_source = str(auth.get("decider_source") or issue_gates.DECIDER_SOURCE_SLOT)
    decider_mode = str(auth.get("decider_mode") or status_policy.DECIDER_MODE_INDEPENDENT)
    self_decided = bool(auth.get("self_decided"))

    marker = {
        "recorded_at_status": status,
        "previous_decision": previous_decision,
        "policy": policy,
        "source": source,
        "configured_required": True,
    }
    try:
        merged = issue_gates.attach_late_marker(evidence, marker)
        evidence_ref = issue_gates.serialize_evidence(merged)
    except issue_gates.IssueGateError as exc:
        raise LifecycleError(exc.code, str(exc), **exc.detail) from exc

    columns = guard.table_columns(conn, "issues")
    new_rev = current_rev + 1 if "revision" in columns else current_rev
    if "revision" in columns:
        # 只涨 revision（不写 status / reopen_count / 快照 / 时间戳）：CAS 谓词自带
        # status = done（绑定参数，不写字面量 —— 字面量会命中「done 唯一写入者」守卫
        # tests/test_flow_completion_service.py::_DONE_WRITE），0 行 ⇒ 并发冲突。
        # 语句不匹配 UPDATE issues SET status 的写入口扫描 ⇒ ISSUE_STATUS_WRITERS 不新增条目。
        statement = (
            "UPDATE issues SET revision = revision + 1,"
            " updated_at = datetime('now', 'localtime')"
            " WHERE id = ? AND revision = ? AND status = ?"
        )
        values: list[Any] = [sid, current_rev, STATUS_DONE]
        if "deleted_at_ms" in columns:
            statement += " AND deleted_at_ms IS NULL"
        if int(conn.execute(statement, values).rowcount or 0) == 0:
            raise LifecycleError(
                CODE_VERSION_CONFLICT,
                "Issue 在判定期间被改动，请重读后重试",
                story_id=sid,
            )

    try:
        result_id = issue_gates.append_result(
            conn,
            sid,
            key,
            decision=issue_gates.DECISION_PASS,
            decided_by=decider,
            reason=why,
            evidence=merged,
            snapshot_ref=snapshot,
            now_ms=when,
            decider_source=decider_source,
            decider_mode=decider_mode,
            self_decided=self_decided,
            verdict_origin=issue_gates.VERDICT_ORIGIN_LATE,
        )
    except issue_gates.IssueGateError as exc:
        raise LifecycleError(exc.code, str(exc), **exc.detail) from exc

    payload = {
        "gate_key": key,
        "decision": issue_gates.DECISION_PASS,
        "decided_by": decider,
        "authz_action": act_authz,
        "snapshot_ref": snapshot,
        "reason": why,
        "evidence_ref": evidence_ref,
        "gate_result_id": result_id,
        "previous_decision": previous_decision,
        "late_verdict": True,
        "status": status,
        "policy": {"policy": policy, "source": source, "configured_required": True},
        "revision": new_rev,
        "previous_revision": current_rev,
        "decider_source": decider_source,
        "decider_mode": decider_mode,
        "self_decided": self_decided,
        "verdict_origin": issue_gates.VERDICT_ORIGIN_LATE,
    }
    event_id = _emit(
        conn,
        action=ACTION_GATE_VERDICT_BACKFILLED,
        sid=sid,
        actor_uid=actor,
        actor_kind=actor_kind,
        owner_uid=str(actor_owner_uid or "").strip(),
        project_id=project_id,
        before_rev=current_rev,
        after_rev=new_rev,
        payload=payload,
        now_ms=when,
        audit_actor_uid=actor_audit_uid,
    )
    # 结构化应用日志（运维检索用）：一条 JSON 行，字段与事件 payload 同源。
    logger.info(
        "%s %s",
        ACTION_GATE_VERDICT_BACKFILLED,
        json.dumps(
            {
                "action": ACTION_GATE_VERDICT_BACKFILLED,
                "issue_id": sid,
                "project_id": project_id,
                **payload,
                "pr_refs": pr_refs,
                "event_id": event_id,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ),
    )
    return {
        "story_id": sid,
        "issue_id": sid,
        "status": status,
        "previous_status": status,
        "changed": True,
        "gate_key": key,
        "decision": issue_gates.DECISION_PASS,
        "decided_by": decider,
        "authz_action": act_authz,
        "snapshot_ref": snapshot,
        "gate_result_id": result_id,
        "reason": why,
        "late": True,
        "previous_decision": previous_decision,
        "verdict_origin": issue_gates.VERDICT_ORIGIN_LATE,
        "reopen_count": _int(row, "reopen_count"),
        "decider_source": decider_source,
        "decider_mode": decider_mode,
        "self_decided": self_decided,
        "revision": new_rev,
        "event_id": event_id,
    }


# ── ②c 当前负责人（只读投影，不落独立表）──────────────────────────────────

def _slot_projection(uid: str, role: str) -> dict[str, Any]:
    """槽位投影：有人 ⇒ ``user``；空 ⇒ ``role``（同构于未指定 owner 的 open）。"""
    target = str(uid or "").strip()
    if target:
        return {"kind": "user", "uid": target, "role": role}
    return {"kind": "role", "role": role}


def _verifier_projection_from(
    row: Any, human_of: Callable[[str], bool]
) -> dict[str, Any]:
    """完成确认人投影（人类判定由调用方提供：批量读面一次判完整批）。"""
    policy = effective_completion_policy(row)
    if policy == lifecycle_policy.COMPLETION_POLICY_INDEPENDENT:
        return _slot_projection(_text(row, "verifier_uid"), "verifier")
    uid = _resolve_human_confirmer_with(row, human_of)
    return _slot_projection(uid, "human_owner")


def _verifier_projection(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    """完成确认人投影：协作模式 ⇒ ``verifier``（verifier_uid）；个人模式 ⇒ ``human_owner``。"""
    return _verifier_projection_from(row, lambda uid: is_human_uid(uid, conn=conn))


def _plan_decider_uid(row: Any, gate_info: Mapping[str, Any], gate_key: str) -> str:
    """``gate_plan`` 里的**有效**判定人（0.8.3 · #510）。

    0.8.3 · #510：``current_responsible`` 不再自己调 ``decider_of`` —— 有效判定人
    （含 ``self_ok`` 经办人兜底）取自 plan；手工构造、缺该字段的 plan 回落显式槽位
    （与 0.8.2 及之前逐字同形）。
    """
    uid = str(gate_info.get("decider_uid") or "").strip()
    return uid or issue_gates.decider_of(row, gate_key)


def current_responsible_from(
    row: Any,
    *,
    gate_plan_of: Callable[[Any], Mapping[str, Any]],
    human_of: Callable[[str], bool],
) -> dict[str, Any]:
    """``current_responsible`` 的纯计算部分：门禁计划与人类判定由调用方提供。"""
    status = _status_of(row)
    if status in (STATUS_DONE, "closed", "archived"):
        return {"kind": "none"}
    if status == STATUS_OPEN:
        owner = _text(row, "owner")
        if owner:
            return {"kind": "user", "uid": owner, "role": "owner"}
        return {"kind": "role", "role": "maintainer"}
    if status in (STATUS_IN_PROGRESS, "assigned", "reopen"):
        return _slot_projection(_text(row, "assignee"), "assignee")
    if status == STATUS_RESOLVED:
        plan = gate_plan_of(row)
        if plan[issue_gates.GATE_REVIEW]["required"]:
            return _slot_projection(
                _plan_decider_uid(row, plan[issue_gates.GATE_REVIEW], issue_gates.GATE_REVIEW),
                "reviewer",
            )
        if plan[issue_gates.GATE_QA]["required"]:
            return _slot_projection(
                _plan_decider_uid(row, plan[issue_gates.GATE_QA], issue_gates.GATE_QA),
                "qa",
            )
        return _verifier_projection_from(row, human_of)
    if status == STATUS_REVIEWED:
        plan = gate_plan_of(row)
        if plan[issue_gates.GATE_QA]["required"]:
            return _slot_projection(
                _plan_decider_uid(row, plan[issue_gates.GATE_QA], issue_gates.GATE_QA),
                "qa",
            )
        return _verifier_projection_from(row, human_of)
    if status in (STATUS_ACCEPTED, "refused"):
        return _verifier_projection_from(row, human_of)
    return {"kind": "none"}


def current_responsible(conn: sqlite3.Connection, row: Any) -> dict[str, Any]:
    """「当前负责人」只读投影（设计 §四 · 三种固定形状）。

    - ``resolved``：下一道尚未判定且生效的门禁判定人 —— Review 生效 ⇒ ``reviewer``；
      否则 QA 生效 ⇒ ``qa``；都不生效 ⇒ 完成确认人。
    - ``reviewed``：QA 生效 ⇒ ``qa``；否则完成确认人。
    - ``accepted`` / ``refused``：完成确认人（个人模式投影为 ``human_owner``）。
    - ``done`` / ``closed`` / ``archived``：``none``。
    """
    return current_responsible_from(
        row,
        gate_plan_of=lambda current: issue_gates.gate_plan(conn, current),
        human_of=lambda uid: is_human_uid(uid, conn=conn),
    )


def current_responsible_for(
    issue_id: str, *, conn: sqlite3.Connection | None = None
) -> dict[str, Any]:
    """按 Issue id 读现行后给「当前负责人」投影（归档请求当时的口径）.

    有效门禁开关 / 判定人读**此刻**的库（:func:`issue_gates.gate_plan`：Issue 覆盖 →
    项目开关 → 本快照已跳过记录）。查不到行 / 空 id ⇒ ``{"kind": "none"}``
    （**不编造**下游角色）。``conn`` 不给 ⇒ 自己开库并关闭。
    """
    sid = str(issue_id or "").strip()
    if not sid:
        return {"kind": "none"}
    if conn is None:
        from . import db as flow_db

        opened = flow_db._connect()
        try:
            row = _read_row(opened, sid)
            if row is None:
                return {"kind": "none"}
            return current_responsible(opened, row)
        finally:
            try:
                opened.close()
            except sqlite3.Error:
                pass
    row = _read_row(conn, sid)
    if row is None:
        return {"kind": "none"}
    return current_responsible(conn, row)


# ── ③ 归档：只收纳，不代表完成 ──────────────────────────────────────────

def legacy_archived(row: sqlite3.Row | Mapping[str, Any]) -> bool:
    """历史归档行（``status='archived'`` 且没有 ``archived_from_status``）。

    迁移前的归档**不猜**它是 done 还是 closed —— 读面标 ``legacy_archived``，
    而不是静默算成完成。
    """
    keys = row.keys() if hasattr(row, "keys") else ()
    status = str(row["status"] or "").strip().lower()
    source = str(row["archived_from_status"] or "").strip() if "archived_from_status" in keys else ""
    return status == STATUS_ARCHIVED and not source


def archive_issue(
    story_id: str,
    *,
    conn: sqlite3.Connection | None = None,
    actor_uid: str = "",
    actor_kind: str = "",
    actor_audit_uid: str = "",
    reason: str = "",
    human_authorized: bool = False,
    emit_event: bool = True,
    surface: str = "lifecycle.archive_issue",
    now_ms: int | None = None,
) -> dict[str, Any]:
    """把 Issue 收进归档（**不写 ``done``**）。

    规则（§3.1）：

    - 已归档 ⇒ ``changed=False``；``legacy_archived`` 如实回报。
    - ``done``（终态）⇒ **自动归档**，无需人类授权。
    - 其它状态（``resolved`` 也算）⇒ **提前归档**：必须人类授权（智能体不能自己
      收口）；原因可选，给了就永久留痕。同时复用与完成相同的完成条件判定
      （Task + 联调 Gate），把 readiness 如实记进事件，**不**把未完成说成完成。

    ``conn`` 不给 ⇒ 自己开库、成功后提交、失败回滚（与 ``completion.resolve_issue``
    同一纪律）；给了就**事务归调用方**（不提交、不关闭）。

    Raises:
        LifecycleError: ``story_not_found`` / ``human_authorization_required`` /
            ``invalid_argument``。
        gate.GateBlocked: 旧发布门禁不通过（唯一归档写入者 ``db.archive_story`` 里的既有判据）。
    """
    sid = str(story_id or "").strip()
    if not sid:
        raise LifecycleError(CODE_INVALID_ARGUMENT, "story_id 必填")
    if conn is not None:
        return _archive_body(
            conn,
            sid,
            actor_uid=actor_uid,
            actor_kind=actor_kind,
            reason=reason,
            human_authorized=human_authorized,
            emit_event=emit_event,
            surface=surface,
            now_ms=now_ms,
            actor_audit_uid=actor_audit_uid,
        )

    from . import db as flow_db

    if not flow_db.DB_PATH or not os.path.exists(flow_db.DB_PATH):
        # 库不存在 ⇒ 不是「查不到这条 Issue」的降级，而是这个实例还没初始化；
        # 用同一个错误码表达，但绝不顺手在磁盘上创建一个空库。
        raise LifecycleError(
            CODE_STORY_NOT_FOUND,
            f"flow.db 不存在或不可用: {flow_db.DB_PATH or '-'}",
            story_id=sid,
        )
    own = flow_db._connect()  # noqa: SLF001 - flow.db 的连接口径唯一（PRAGMA/路径）
    try:
        result = _archive_body(
            own,
            sid,
            actor_uid=actor_uid,
            actor_kind=actor_kind,
            reason=reason,
            human_authorized=human_authorized,
            emit_event=emit_event,
            surface=surface,
            now_ms=now_ms,
            actor_audit_uid=actor_audit_uid,
        )
        own.commit()
        return result
    except Exception:
        own.rollback()
        raise
    finally:
        own.close()


def _archive_body(
    conn: sqlite3.Connection,
    sid: str,
    *,
    actor_uid: str,
    actor_kind: str,
    reason: str,
    human_authorized: bool,
    emit_event: bool,
    surface: str,
    now_ms: int | None,
    actor_audit_uid: str = "",
) -> dict[str, Any]:
    row = _require_row(conn, sid)
    status = _status_of(row)
    when = int(now_ms if now_ms is not None else guard.now_ms())

    if status == STATUS_ARCHIVED:
        return {
            "story_id": sid,
            "issue_id": sid,
            "status": STATUS_ARCHIVED,
            "changed": False,
            "archived_from_status": _text(row, "archived_from_status"),
            "archive_reason": _text(row, "archive_reason"),
            "archived_by": _text(row, "archived_by"),
            "archived_at": _text(row, "archived_at"),
            "legacy_archived": legacy_archived(row),
        }

    why = str(reason or "").strip()
    auto = status in AUTO_ARCHIVE_STATUSES
    if auto:
        human_authorized = True
        why = why or f"auto:{status}"
    elif not human_authorized:
        # 提前归档（含 resolved 待完成确认）：只能由人类发起。**原因不是硬门槛**
        # （设计 §7 的 ``reason_required`` 只覆盖关闭/拒绝/打回），但给了就永久留痕。
        raise LifecycleError(
            CODE_HUMAN_AUTHORIZATION_REQUIRED,
            "非终态工作项提前归档需要人类显式授权（智能体不能自己收口）",
            status=status,
        )

    # 归档路径复用同一套完成条件：只做**如实记录**，不用它来伪装完成。
    try:
        readiness = gate_results.resolution_projection(conn, sid)
    except sqlite3.Error:
        # 老库可能还没有 flow_tasks / flow_gate_results —— 判不出来就说判不出来，
        # 不伪造一个 ready=True，也不因此挡住（人类已经授权了这次归档）。
        readiness = {
            "ready": False,
            "unavailable": True,
            "pending_tasks": [],
            "missing_gates": [],
            "failed_gates": [],
        }

    from . import db as flow_db

    archived_by = str(actor_uid or "").strip() or "framework"
    existed = flow_db.archive_story(
        sid,
        conn=conn,
        surface=f"{surface}:{actor_kind or 'unknown'}",
        reason=why,
        archived_by=archived_by,
    )
    if not existed:
        raise LifecycleError(CODE_STORY_NOT_FOUND, f"Issue 不存在: {sid}", story_id=sid)

    columns = guard.table_columns(conn, "issues")
    new_rev = _int(row, "revision") + (1 if "revision" in columns else 0)

    if emit_event:
        _emit(
            conn,
            action=ACTION_ARCHIVED,
            sid=sid,
            actor_uid=str(actor_uid or "").strip(),
            actor_kind=actor_kind,
            owner_uid="",
            project_id=_text(row, "project_id"),
            before_rev=_int(row, "revision"),
            after_rev=new_rev,
            payload={
                "archived_from_status": status,
                "archive_reason": why,
                "archived_by": archived_by,
                "auto": auto,
                "human_authorized": bool(human_authorized),
                "completion_ready": bool(readiness.get("ready")),
                "pending_tasks": readiness.get("pending_tasks", []),
                "missing_gates": readiness.get("missing_gates", []),
                "failed_gates": readiness.get("failed_gates", []),
            },
            now_ms=when,
            audit_actor_uid=actor_audit_uid,
        )
    return {
        "story_id": sid,
        "issue_id": sid,
        "status": STATUS_ARCHIVED,
        "previous_status": status,
        "changed": True,
        "archived_from_status": status,
        "archive_reason": why,
        "archived_by": archived_by,
        "archived_at": "",
        "legacy_archived": False,
        "auto": auto,
        "human_authorized": bool(human_authorized),
        "completion_ready": bool(readiness.get("ready")),
        "revision": new_rev,
    }


def _apply_update(
    conn: sqlite3.Connection,
    sid: str,
    *,
    statement: str,
    sets: list[str],
    params: list[Any],
    expected_status: str,
    expected_revision: int | None,
) -> int:
    """按「判定时看到的 status/revision」做一次乐观更新（0 行 ⇒ 版本冲突）。

    ``statement`` 是**带状态翻转的语句前缀**（如 ``UPDATE issues SET status = 'done'``），
    由调用方以字面量传入 —— 既让审计扫得到写入口，也让每条路径翻到哪个状态一目了然。
    """
    columns = guard.table_columns(conn, "issues")
    assignments = list(sets)
    values = list(params)
    if "revision" in columns:
        assignments.append("revision = revision + 1")
    assignments.append("updated_at = datetime('now', 'localtime')")
    sql = statement + ", " + ", ".join(assignments) + " WHERE id = ? AND status = ?"
    values.extend([sid, expected_status])
    if "revision" in columns and expected_revision is not None:
        sql += " AND revision = ?"
        values.append(int(expected_revision))
    if "deleted_at_ms" in columns:
        sql += " AND deleted_at_ms IS NULL"
    rowcount = conn.execute(sql, values).rowcount
    if int(rowcount or 0) == 0:
        raise LifecycleError(
            CODE_VERSION_CONFLICT,
            "Issue 在判定期间被改动，请重读后重试",
            story_id=sid,
        )
    return int(rowcount or 0)


__all__ = [
    "ACTION_ACCEPTED",
    "ACTION_ARCHIVED",
    "ACTION_DONE",
    "ACTION_GATE_VERDICT_BACKFILLED",
    "ACTION_REOPENED",
    "ACTION_REVIEWED",
    "ACTION_STARTED",
    "ACTION_STATUS_CORRECTED",
    "AUTHZ_CORRECT_STATUS",
    "AUTO_ARCHIVE_STATUSES",
    "CODE_ALREADY_TERMINAL",
    "CODE_HUMAN_AUTHORIZATION_REQUIRED",
    "CODE_HUMAN_CONFIRMATION_REQUIRED",
    "CODE_HUMAN_OWNER_REQUIRED",
    "CODE_INVALID_ARGUMENT",
    "CODE_INVALID_STATUS",
    "CODE_INVALID_TRANSITION",
    "CODE_NOT_VERIFIER",
    "CODE_OWNER_UNKNOWN",
    "CODE_REASON_REQUIRED",
    "CODE_SELF_ACCEPTANCE",
    "CODE_STORY_NOT_FOUND",
    "CODE_VERSION_CONFLICT",
    "CODE_VERIFIER_REQUIRED",
    "LifecycleError",
    "MAX_EVIDENCE_CHARS",
    "STATUS_ACCEPTED",
    "STATUS_ARCHIVED",
    "STATUS_CLOSED",  # deprecated（0.1.4）：不可达状态，仅兼容旧引用，不参与状态机
    "STATUS_DONE",
    "STATUS_IN_PROGRESS",
    "STATUS_REOPEN",
    "STATUS_OPEN",
    "STATUS_RESOLVED",
    "STATUS_REVIEWED",
    "TERMINAL_STATUSES",
    "archive_issue",
    "backfill_gate_verdict",
    "confirm_done",
    "correct_status",
    "current_responsible",
    "current_responsible_for",
    "effective_completion_policy",
    "gate_decision",
    "is_human_uid",
    "legacy_archived",
    "PRE_TERMINAL_STATUSES",
    "reopen_resolved",
    "start_issue",
    "valid_status_catalog",
]
