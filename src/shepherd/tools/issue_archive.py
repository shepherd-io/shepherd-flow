"""story_archive tool — 归档/恢复 Story · Archive/Reopen Story.

Story 生命周期（docs/design/flow-engine.md）：done ≠ archived。
- done     = 流程状态（目标达成），仍可对话（补充/复盘/微调）——焦点保持
- archived = 生命周期状态（话题终结），显式用户动作，归档后可 reopen

归档动作：标记 `archived` + 解绑会话焦点 + 记录归档时间。
恢复动作：按主 Flow 分两种落点（036 · 阶段 3.5）——
有 active 主 Flow ⇒ `archived → in_progress`（恢复既有工作）；
没有 ⇒ `archived → open`（恢复到待办，先绑主 Flow 才能开始）。

🔐 归档闸门（智能体发起时）· Archive gate (agent-initiated):
归档是**终结话题**的动作，不该被智能体随手用掉。状态按「是否已交接给下游」分两类
（0.4.1 / #305 —— 不再靠状态名硬判「未完成」）：

  ① ``unfinished``（:data:`UNFINISHED_STATUSES`：``open`` / ``assigned`` / ``in_progress`` /
     ``reopen``）——
     还没交付，凭什么归档（事故：``story-b483744f`` 建后 **4 秒** 被模型 turn 1 归档）。
     命中 ⇒ **必须人类授权**（走审批引擎发卡 + 等待；无审批通道 ⇒ **即时拒绝**）。
  ② ``handoff_pending``（:data:`HANDOFF_PENDING_STATUSES`：``resolved`` / ``reviewed`` /
     ``accepted``）—— 经办智能体已把工作交接给下游（Review / QA / 验收），焦点不在它手上。
     ⇒ **不发授权卡、不归档**，直接回报交接待办（见 :func:`_handoff_pending`）。
  ③ ``fresh``      目标为**本会话新建**（创建时间落在新鲜度窗口内）——
     正常生命周期是「建 ⇒ 做 ⇒ 完成 ⇒（**下次**对话）才谈得上归档」。
     已交接优先：``handoff_pending`` 不因新鲜度窗口弹卡。

判据只作用于**智能体发起**的调用（本工具由模型调用）；人类显式命令（``/archive``）
走网关的命令分支（``run_feishu`` 直接落库，不过本工具）⇒ 天然放行。

会话绑定回调由 Gateway 注入（与 ``story`` 工具同模式）：
set_archive_callbacks(bind_fn, unbind_fn, get_fn)
set_bind_context(chat_id, user_id)
审批依赖（引擎 + 适配器 + 会话上下文）由 Gateway 注入（与 story_delete 同模式）：
set_approval_deps(engine, adapter) / set_approval_context(chat_id, agent_profile)
"""

from __future__ import annotations

from . import tool_policy

from .tool_policy import CLASS_EXECUTE, RISK_RISKY_WRITE, declare

import json
from datetime import datetime
from typing import Any, Callable, Optional

from ..approval.guard import approval_guard
from ..flow.db import (
    ensure_schema,
    get_issue_opt,
    reopen_story_detail,
)
from ..locales import LocaleManager

# ── Gateway 注入 · Injected by Gateway at init ──
_bind_fn: Optional[Callable[[str], None]] = None
_unbind_fn: Optional[Callable[[], Optional[str]]] = None
_get_fn: Optional[Callable[[], Optional[str]]] = None
_chat_id: str = ""
_user_id: str = ""
_engine = None    # ApprovalEngine instance
_adapter = None   # FeishuApprovalAdapter (or any ApprovalAdapter)
_agent_profile: str = ""
_locales = LocaleManager()   # 默认 env SHEPHERD_LANGUAGE → en；Gateway 用 set_locale 对齐

#: 审批超时 TTL（秒）· Approval timeout TTL，与 story_delete / project_create 同一档
APPROVAL_TTL_SECONDS = 600

#: 审批动作名 · Approval action name（审计按它检索）
ACTION_ARCHIVE = "story.archive"

#: 「未完成」状态集 · Unfinished statuses（还没交付给下游 ⇒ 归档必须先经人类确认）
#: 0.4.1 / #305：``resolved`` **不在**这里 —— 它已交接给下游（Review / QA / 验收），
#: 不再是经办智能体的未完成工作项；撤销 037 卡 2 把 ``resolved`` 并入本集合的口径。
#: 0.5.4 · #406：新增独立的 ``reopen``（打回待返工）—— 工作回到经办人手上，属未完成档。
UNFINISHED_STATUSES: tuple[str, ...] = ("open", "assigned", "in_progress", "reopen")

#: 「已交接」状态集 · Handoff-pending statuses（经办已交付，焦点在下游）
#: 这些状态归档请求**不发授权卡、不归档** —— 直接回报交接待办（见 :func:`_handoff_pending`）。
HANDOFF_PENDING_STATUSES: tuple[str, ...] = ("resolved", "reviewed", "accepted")

#: 状态分类标签（归档语义）· Status classes for archiving
ARCHIVE_CLASS_UNFINISHED = "unfinished"
ARCHIVE_CLASS_HANDOFF = "handoff_pending"
ARCHIVE_CLASS_SETTLED = "settled"

#: 交接待办的对外状态（稳定字段，调用方按它分支）· Stable status label
STATUS_HANDOFF_PENDING = "handoff_pending"

#: 新鲜度窗口（分钟）—— 创建不足该时长 ⇒ 视为「本会话新建」⇒ 必须确认。
#: 「本会话创建」用创建时间窗口近似：同一会话内的创建必然落在窗口内。
FRESHNESS_MINUTES = 30

#: 闸门名（进返回值 / 授权卡 context / 测试断言）· Gate names
GATE_UNFINISHED = "unfinished"
GATE_FRESH = "fresh"


def set_archive_callbacks(
    bind_fn: Callable[[str], None],
    unbind_fn: Callable[[], Optional[str]],
    get_fn: Optional[Callable[[], Optional[str]]] = None,
) -> None:
    """注入会话绑定回调 · Inject session binding callbacks from Gateway."""
    global _bind_fn, _unbind_fn, _get_fn
    _bind_fn = bind_fn
    _unbind_fn = unbind_fn
    _get_fn = get_fn


def set_bind_context(chat_id: str, user_id: str) -> None:
    """设置当前会话上下文 · Set current session context for bindings."""
    global _chat_id, _user_id
    _chat_id = chat_id
    _user_id = user_id


def set_approval_deps(engine, adapter) -> None:
    """注入审批引擎 + 适配器 · Inject approval engine + adapter from Gateway.

    与 ``story_delete`` / ``project_create`` 同一条链路：未注入 ⇒ 闸门命中时
    **即时拒绝**（不挂 TTL、不静默执行）。
    """
    global _engine, _adapter
    _engine = engine
    _adapter = adapter


def set_approval_context(chat_id: str, agent_profile: str) -> None:
    """设置审批会话上下文 · Set approval context (where the card goes)."""
    global _chat_id, _agent_profile
    _chat_id = chat_id
    _agent_profile = agent_profile


def set_locale(lang: str) -> None:
    """设置语言 · Set locale (Gateway 调用，与 reporter locale 对齐)."""
    global _locales
    _locales = LocaleManager(lang)


# ── 闸门判据 · Gate criteria ────────────────────────────────────────────

def _parse_created_at(value: str) -> Optional[datetime]:
    """解析 Story 的 ``created_at``（库内形态: ``YYYY-MM-DD HH:MM:SS``）· Parse timestamp."""
    raw = (value or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def story_age_minutes(created_at: str) -> Optional[float]:
    """Story 创建至今的分钟数 · Age in minutes（解析不了 ⇒ ``None`` = 未知）."""
    ts = _parse_created_at(created_at)
    if ts is None:
        return None
    return (datetime.now() - ts).total_seconds() / 60.0


def archive_status_class(status: str) -> str:
    """这个状态在归档语义里属于哪一类 · Which class a status falls in for archiving.

    - :data:`ARCHIVE_CLASS_UNFINISHED`（``open`` / ``assigned`` / ``in_progress`` /
      ``reopen``）
      ⇒ 还没交付 ⇒ 人类授权闸门；
    - :data:`ARCHIVE_CLASS_HANDOFF`（``resolved`` / ``reviewed`` / ``accepted``）
      ⇒ 已交接给下游 ⇒ 不发卡、不归档，回报交接待办；
    - :data:`ARCHIVE_CLASS_SETTLED`（``done`` / ``closed`` / ``archived`` …）
      ⇒ 既有归档语义（``done`` 自动归档，其余走既有判定）。
    """
    value = str(status or "").strip().lower()
    if value in UNFINISHED_STATUSES:
        return ARCHIVE_CLASS_UNFINISHED
    if value in HANDOFF_PENDING_STATUSES:
        return ARCHIVE_CLASS_HANDOFF
    return ARCHIVE_CLASS_SETTLED


def archive_gate(story) -> list[str]:
    """归档前的人类确认判据 · Human-confirmation criteria before archiving.

    Returns:
        命中的闸门名列表（**空 = 放行**）：
        ``unfinished`` 未完成（``open`` / ``assigned`` / ``in_progress`` / ``reopen``）；
        ``fresh``      本会话新建（创建时间在 :data:`FRESHNESS_MINUTES` 窗口内）。
        已交接（:data:`HANDOFF_PENDING_STATUSES`）**不走闸门** —— 归档请求由
        :func:`_handoff_pending` 直接回报「交接待办」（既不发卡也不归档）。
    """
    if archive_status_class(getattr(story, "status", "")) == ARCHIVE_CLASS_HANDOFF:
        return []
    reasons: list[str] = []
    status = (getattr(story, "status", "") or "").strip()
    if status in UNFINISHED_STATUSES:
        reasons.append(GATE_UNFINISHED)
    age = story_age_minutes(getattr(story, "created_at", "") or "")
    # 未知（解析不了）⇒ 保守 —— 「不得自动执行」优先于「别打扰人类」
    if age is None or age < FRESHNESS_MINUTES:
        reasons.append(GATE_FRESH)
    return reasons


def _gate_reason(story, gate: list[str]) -> str:
    """闸门原因（人可读，进授权卡 context）· Human-readable gate reason."""
    parts: list[str] = []
    status = (getattr(story, "status", "") or "").strip()
    if GATE_UNFINISHED in gate:
        parts.append(_locales.t("story.archive_reason_unfinished", status=status))
    if GATE_FRESH in gate:
        age = story_age_minutes(getattr(story, "created_at", "") or "")
        if age is None:
            parts.append(_locales.t("story.archive_reason_fresh_unknown"))
        else:
            parts.append(_locales.t("story.archive_reason_fresh", minutes=int(age)))
    return " ／ ".join(parts)


# ── 已交接（handoff_pending）· Handed-off statuses ──────────────────────

#: 负责人投影 role → locale key（归档请求当时「谁在接手」的可读文案）
_ROLE_LOCALE_KEYS: dict[str, str] = {
    "reviewer": "story.archive_role_reviewer",
    "qa": "story.archive_role_qa",
    "verifier": "story.archive_role_verifier",
    "human_owner": "story.archive_role_human_owner",
}


def _current_responsible(story_id: str) -> dict[str, Any]:
    """归档请求当时的「当前负责人」投影 · Current responsible at request time.

    读 ``issue_gates`` 现有口径（:func:`lifecycle_actions.current_responsible`）：
    ``resolved`` 且 Review 生效 ⇒ reviewer（``reviewer_uid``）；``reviewed`` 且 QA 生效
    ⇒ QA（``qa_uid``）；没有生效门禁 ⇒ 完成确认人 / 人类验收人。读不到 ⇒ ``{"kind": "none"}``
    —— **不编造**下游角色。
    """
    from ..flow import db as flow_db
    from ..flow import lifecycle_actions as lifecycle

    try:
        conn = flow_db._connect()
    except Exception:
        return {"kind": "none"}
    try:
        return lifecycle.current_responsible_for(story_id, conn=conn)
    except Exception:
        return {"kind": "none"}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _responsible_text(projection: dict[str, Any]) -> str:
    """负责人投影 → 人可读文案 · Human-readable responsible description."""
    data = projection or {}
    kind = str(data.get("kind") or "")
    if kind == "none":
        return _locales.t("story.archive_responsible_none")
    role = str(data.get("role") or "")
    key = _ROLE_LOCALE_KEYS.get(role, "")
    label = _locales.t(key) if key else (role or "-")
    if kind == "user":
        return _locales.t(
            "story.archive_responsible_user", role=label, uid=str(data.get("uid") or "")
        )
    return _locales.t("story.archive_responsible_role", role=label)


def _handoff_pending(story, story_id: str) -> str:
    """已交接状态的归档请求 ⇒ 交接待办（**不发卡、不归档**）· Handoff-pending result.

    0.4.1 / #305：``resolved`` / ``reviewed`` / ``accepted`` 已交付给下游（Review / QA /
    验收），归档它不再弹 P0 授权卡、也不写任何归档字段 —— 只如实回报「当前在谁手上」。
    已交接优先于 ``fresh`` 窗口（不因新建就弹卡）。
    """
    status = (getattr(story, "status", "") or "").strip()
    responsible = _current_responsible(story_id)
    payload: dict[str, Any] = {
        "status": STATUS_HANDOFF_PENDING,
        "archived": False,
        "story_id": story_id,
        "story_title": getattr(story, "title", ""),
        "story_status": status,
        "current_responsible": responsible,
        "message": _locales.t(
            "story.archive_handoff_pending",
            status=status,
            responsible=_responsible_text(responsible),
        ),
        "hint": _locales.t("story.archive_handoff_pending_hint", story_id=story_id),
    }
    return json.dumps(payload, ensure_ascii=False)


# ── 归档落库 · Execute the archive ──────────────────────────────────────

def _archive_now(
    story,
    story_id: str,
    *,
    gate: Optional[list[str]] = None,
    approval_id: str = "",
    approved_by: str = "",
) -> str:
    """执行归档（授权通过 / 无需授权）· Perform the archive.

    🚪 门禁（**阻断态**）在 ``archive_story`` 里统一问（唯一归档写入者）。已开闸项目
    不通过时抛 :class:`shepherd.flow.gate.GateBlocked` ⇒ 这里返回 ``status='blocked'``：
    **智能体路径不给覆盖口子**（覆盖是人类的动作：飞书 ``/archive <id> <原因>``）。

    🔴 037 卡 2：归档 = 收纳，不代表完成。归档判定走
    :func:`shepherd.flow.lifecycle_actions.archive_issue`：

    - ``done`` / ``closed`` ⇒ 可自动归档；
    - 其它状态 ⇒ 必须**人类授权**（本工具里 = 授权卡已批准），
      否则 ``human_authorization_required``；原因可选，给了就永久留痕。

    授权卡批准本身就是人类授权，所以 ``approval_id`` 非空时传 ``human_authorized=True``；
    原因用授权卡上的闸门说明（人类看到的正是这句话）。
    """
    from ..flow import lifecycle_actions as lifecycle
    from ..flow.gate import GateBlocked

    why = _gate_reason(story, gate) if gate else ""
    try:
        archived = lifecycle.archive_issue(
            story_id,
            actor_uid=_agent_profile or "agent:unknown",
            actor_kind="agent",
            reason=why if gate else "",
            human_authorized=bool(approval_id),
            surface="tools.issue_archive",
        )
    except lifecycle.LifecycleError as exc:
        payload = {
            "status": "denied",
            "error": exc.code,
            "story_id": story_id,
            "story_title": getattr(story, "title", ""),
            "message": _locales.t("story.archive_gate_blocked"),
            "detail": dict(exc.detail),
        }
        if exc.code == lifecycle.CODE_HUMAN_AUTHORIZATION_REQUIRED:
            payload["hint"] = (
                "A human must authorize archiving an unfinished item: "
                "/archive <story_id> <reason>. AI cannot archive it on its own."
            )
        return json.dumps(payload, ensure_ascii=False)
    except GateBlocked as blocked:
        result = blocked.result
        return json.dumps({
            "status": "blocked",
            "error": "gate_blocked",
            "story_id": story_id,
            "story_title": getattr(story, "title", ""),
            "blocker_codes": list(result.codes),
            "blockers": [b.to_dict() for b in result.blockers],
            "can_override": bool(result.can_override),
            "approval_id": approval_id,
            "message": _locales.t("story.archive_gate_blocked"),
            "hint": (
                "A human can override explicitly: /archive <story_id> <reason> "
                "(reason is recorded and shown on the Story). AI cannot override."
            ),
        }, ensure_ascii=False)
    if not archived.get("changed"):
        if not archived.get("legacy_archived") and str(getattr(story, "status", "")) != "archived":
            return json.dumps({
                "status": "not_found",
                "story_id": story_id,
                "message": _locales.t("story.already_gone"),
            }, ensure_ascii=False)
    # 解绑会话焦点（若当前焦点就是该 Story）· Unbind if it is the current focus
    unbound = False
    if _get_fn is not None:
        current = _get_fn() or ""
        if current == story_id and _unbind_fn is not None:
            try:
                _unbind_fn()
                unbound = True
            except Exception:
                pass
    fresh = get_issue_opt(story_id)
    payload: dict[str, Any] = {
        "status": "archived",
        "story_id": story_id,
        "story_title": story.title,
        "archived_at": fresh.archived_at if fresh else "",
        "archived_from_status": str(archived.get("archived_from_status") or ""),
        "archive_reason": str(archived.get("archive_reason") or ""),
        "focus_unbound": unbound,
        "message": _locales.t("story.archived"),
        "hint": "Reopen anytime with /continue <story_id> or story_archive(action='reopen').",
    }
    if gate:
        payload["gate"] = list(gate)
    if approval_id:
        payload["approval_id"] = approval_id
        payload["approved_by"] = approved_by or ""
    return json.dumps(payload, ensure_ascii=False)


# ── 智能体发起的归档 ⇒ 人类授权 · Agent-initiated archive ⇒ approval ────

def _denied_no_channel(story, story_id: str, gate: list[str]) -> str:
    """无审批通道 ⇒ 即时拒绝（未曾发卡）· No approval channel ⇒ immediate deny."""
    return json.dumps({
        "status": "denied",
        "error": "no_approval_channel",
        "story_id": story_id,
        "story_status": (getattr(story, "status", "") or "").strip(),
        "gate": list(gate),
        "card_sent": False,
        "waited": False,
        "message": _locales.t("story.archive_denied_no_channel"),
    }, ensure_ascii=False)


async def _request_archive_approval(story, story_id: str, gate: list[str]) -> str:
    """闸门命中 ⇒ 申请人类授权（阻塞等待决策，fail-closed）· Request approval."""
    if _engine is None or _adapter is None or not (_chat_id or "").strip():
        return _denied_no_channel(story, story_id, gate)

    target = f"Story {story_id}"
    try:
        if _engine.has_pending(ACTION_ARCHIVE, target):
            return json.dumps({
                "status": "rejected",
                "error": "duplicate_pending",
                "story_id": story_id,
                "message": _locales.t("story.archive_duplicate_pending"),
            }, ensure_ascii=False)
    except Exception:
        pass  # 探测失败不阻断申请（库侧仍有约束兜底）

    async with approval_guard(
        action=ACTION_ARCHIVE,
        target=target,
        # 🔴 同 story_delete：档位来自声明。archive / reopen 共用这一条申请路径、
        #    当时分不出是哪个动作 ⇒ 用**工具级**问法（全部动作同档才算得出）。
        risk_level=tool_policy.approval_level_any("story_archive"),
        requester=_agent_profile or "agent:unknown",
        chat_id=_chat_id,
        context={
            "story_id": story_id,
            "story_title": getattr(story, "title", ""),
            "story_status": (getattr(story, "status", "") or "").strip(),
            "gate": ", ".join(gate),
            "reason": _gate_reason(story, gate),
        },
        timeout=APPROVAL_TTL_SECONDS,
        engine=_engine,
        adapter=_adapter,
    ) as req:
        if req.approved():
            # #405 · 0.8.0：归档回执 approved_by 写**规范人类 uid**（仅回执；
            # ``_archive_now`` 不写归属列）。解析不到 ⇒ 留空（不回显原始渠道键）。
            from ..approval.decider_identity import resolve_approval_actor

            actor = resolve_approval_actor(req)
            return _archive_now(
                story, story_id, gate=gate,
                approval_id=req.id,
                approved_by=actor.uid if actor.ok else "",
            )
        if req.rejected():
            return json.dumps({
                "status": "rejected",
                "error": "user_rejected",
                "story_id": story_id,
                "approval_id": req.id,
                "message": _locales.t("story.archive_rejected"),
            }, ensure_ascii=False)
        # 超时 → fail-closed 不归档 · Timeout ⇒ do NOT archive
        return json.dumps({
            "status": "timeout",
            "error": "approval_timeout",
            "story_id": story_id,
            "approval_id": req.id,
            "message": _locales.t("story.archive_timeout"),
        }, ensure_ascii=False)

    # 不可达 · Unreachable — defensive fallback（所有分支已返回）
    return json.dumps({
        "status": "error",
        "message": _locales.t("story.unexpected_state"),
    }, ensure_ascii=False)


async def handler(story_id: str = "", action: str = "archive") -> str:
    """归档/恢复 Story · Archive or reopen a Story.

    Args:
        story_id: Story ID（空 = 当前会话焦点 Story）
        action: 'archive'（归档）或 'reopen'（恢复：有主 Flow ⇒ in_progress；无 ⇒ open）

    Returns:
        JSON: 归档/恢复结果（归档闸门命中而未授权 ⇒ ``denied`` / ``rejected`` / ``timeout``）
    """
    try:
        ensure_schema()
    except Exception:
        pass

    action = action.lower().strip()
    if action not in ("archive", "reopen"):
        return json.dumps({
            "error": f"Unknown action: '{action}'. Must be 'archive' or 'reopen'.",
        }, ensure_ascii=False)

    # ── 解析 story_id：显式指定或当前焦点 ──
    if not story_id:
        if _get_fn is not None:
            story_id = _get_fn() or ""
        if not story_id:
            return json.dumps({
                "error": _locales.t("story.no_focus"),
                "hint": "Pass story_id explicitly or bind a Story to this session first.",
            }, ensure_ascii=False)

    # ── 验证 Story 存在 · Validate Story exists ──
    story = get_issue_opt(story_id)
    if story is None:
        from ..flow import db as flow_db

        detail = flow_db.issue_ref_missing_detail(story_id, flow_db.ISSUE_REF_NOT_FOUND)
        return json.dumps(
            {"error": _locales.t("story.not_found", story_id=detail)},
            ensure_ascii=False,
        )
    # 统一解析：story_id 可以是内部 id 或 KEY-123 ⇒ 之后一律用规范内部 id。
    story_id = str(getattr(story, "id", "") or story_id)

    if action == "archive":
        if story.status == "archived":
            return json.dumps({
                "status": "already_archived",
                "story_id": story_id,
                "archived_at": story.archived_at or "",
                "message": _locales.t("story.archived_already"),
            }, ensure_ascii=False)
        # 📦 已交接（resolved / reviewed / accepted）⇒ 交接待办：
        #    不发授权卡、不归档、不因 fresh 弹卡（已交接优先）—— 直接回报当前负责方。
        if archive_status_class(story.status) == ARCHIVE_CLASS_HANDOFF:
            return _handoff_pending(story, story_id)
        # 🔐 归档闸门：未完成 / 本会话新建 ⇒ 必须人类授权（无通道 ⇒ 即时拒绝）
        gate = archive_gate(story)
        if gate:
            return await _request_archive_approval(story, story_id, gate)
        return _archive_now(story, story_id)

    # action == "reopen"
    if story.status != "archived":
        return json.dumps({
            "error": _locales.t("story.reopen_not_archived", story_id=story_id, status=story.status),
            "story_id": story_id,
            "status": story.status,
        }, ensure_ascii=False)
    # 🔀 两种落点（036 · 阶段 3.5）：有 active 主 Flow ⇒ in_progress；
    #    没有 ⇒ 只恢复到 open（不得借 reopen 绕开启动守卫）。落点由 db 层决定，
    #    这里只如实回报，并补一句「先绑主 Flow」的下一步。
    detail = reopen_story_detail(story_id)
    if not detail["reopened"]:
        return json.dumps({
            "error": _locales.t("story.reopen_failed", story_id=story_id),
            "story_id": story_id,
        }, ensure_ascii=False)
    new_status = str(detail.get("new_status") or "")
    requires_primary = bool(detail.get("primary_flow_required"))
    primary = detail.get("primary_flow") or {}
    # 恢复后重新绑定会话焦点 · Re-bind session focus on reopen
    bound = False
    if _bind_fn is not None:
        try:
            _bind_fn(story_id)
            bound = True
        except Exception:
            pass
    payload: dict[str, Any] = {
        "status": "reopened",
        "story_id": story_id,
        "story_title": story.title,
        "new_status": new_status,
        "primary_flow": primary.get("flow", "") if primary else "",
        "primary_flow_required": requires_primary,
        "focus_bound": bound,
        "message": _locales.t(
            "story.reopened_to_open"
            if requires_primary
            else "story.reopened"
        ),
    }
    if requires_primary:
        # 只到待办：明确告诉调用方下一步该做什么（不是失败，是「还没法开始」）
        payload["hint"] = (
            "Restored to 'open' (not in_progress): bind a primary flow first — "
            "story(action='flow_bind', flow='<name>') or create_issue(flow=...) — "
            "then story_flow(action='advance') can start execution."
        )
    return json.dumps(payload, ensure_ascii=False)


STORY_ARCHIVE_TOOL_DEF: dict[str, Any] = {
    "name": "story_archive",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 两个动作（archive / reopen）**同风险、同审批档** ⇒ 一起声明。
    # 🔴 归档要人类点头（P0）—— 审批与否由**本声明**决定（工具不再自己写死）。
    "policy": declare(
        tool="story_archive",
        action_param="action",
        hint="archive-or-reopen",
        actions={
            "archive": {
                "risk": RISK_RISKY_WRITE, "approval": "P0", "summary_turn": False,
                "class": CLASS_EXECUTE,
            },
            "reopen": {
                "risk": RISK_RISKY_WRITE, "approval": "P0", "summary_turn": False,
                "class": CLASS_EXECUTE,
            },
        },
    ),
    "description": (
        "归档/恢复 Story · Archive or reopen a Story.\\n"
        "归档（action='archive'）：标记 archived + 解绑会话焦点 + 记录归档时间 —— "
        "话题真正终结时用，done 之后仍可继续对话（补充/复盘），只有归档才结束话题。\\n"
        "⚠️ 归档闸门：目标未完成（open / assigned / in_progress）或为本会话新建时，"
        "归档需人类授权 —— 调用后发授权卡等待确认；无授权通道则即时拒绝（不静默执行）。\\n"
        "📦 已交接（resolved / reviewed / accepted）：已交付给下游（Review / QA / 验收），"
        "本工具**不发授权卡、不归档**，只返回 status='handoff_pending' + current_responsible"
        "（谁在接手）；归档已交接的 Story 是人类的显式动作：/archive <id> <原因>。\\n"
        "恢复（action='reopen'）：有 active 主 Flow ⇒ 进行中；没有 ⇒ 待办（先绑主 Flow 才能开始），重新绑定会话焦点。\\n"
        "story_id 缺省时取当前会话焦点 Story。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "story_id": {
                "type": "string",
                "description": (
                    "Story ID 或 ``KEY-123``（空 = 当前会话焦点 Story；统一解析成内部 id）"
                ),
            },
            "action": {
                "type": "string",
                "enum": ["archive", "reopen"],
                "description": "操作：archive（归档，默认）或 reopen（恢复）",
                "default": "archive",
            },
        },
        "required": [],
    },
    "handler": handler,
}
