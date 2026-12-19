"""分支验收任务、复核结论与返工（0.3.0 · S2d2）。

Design: docs/design/agent-branches.md §15（Acceptance / Review / Rework）
Contract: docs/contracts/api-v1.yaml（``/v1/agent-branches/{branchId}/acceptance-tasks``、
``/review``、``/rework``）

职责边界：

- **验收任务**：只在 branch ``submitted`` 且存在有效 handoff 时创建 ``acceptance_tasks``
  （复用 044 的 ``assignee_kind`` / ``assignee_ref`` / ``grant_json`` / ``delivery_id``），
  owner 隔离；禁止把 producer run 设为 assignee（``self_acceptance_forbidden``）；
  同一 delivery 只允许一个当前 ``open`` / ``in_review`` 任务。
- **复核结论**：只接受 acceptance 的 assignee（agent 匹配 ``reviewer_run_id`` /
  ``assignee_ref``；human 匹配 uid）或 solo 分支 owner；producer run 永远拒绝
  （``self_acceptance_forbidden``，即使 owner 也不行）。复核时校验 handoff 的
  ``head_commit`` / ``patch_digest`` 仍是当前值（不一致 ⇒ ``acceptance_stale``）；
  已 decided 的任务不可重复决定（同 verdict 幂等返回原结论，不同 verdict ⇒ 409
  ``acceptance_closed``）。
- **返工**：仅在 ``changes_requested`` / ``conflicted`` 后、同一 branch 起新 executor run
  （复用 ``agent_run_lifecycle.create_run`` 语义；不新建 branch、保留旧 run / handoff /
  acceptance）；重复 ``request_id`` 幂等；新 run 成功后需重新 handoff / 验收。
  ``conflicted`` 来自 rebase 合回冲突（S2e1），返工后可继续重试合并。
  **创建新 run 前自动 rebaseline**（0.3.0 · F1 · #208）：分支提交推进了 worktree
  ``head_commit``，冻结指纹必然 drift；rework 先按当前 head 重算指纹（有 recipe 跑
  ``prepare`` → ``verify``），失败 ⇒ 409 ``env_drift`` 且不创建 run / 不改指纹。
- **不做**：merge / rebase / discard（S2e1/S2e2）、audit 视图、MCP 工具注册。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NoReturn

from shepherd.flow import agent_branch_env as branch_env
from shepherd.flow import agent_branch_store as store
from shepherd.flow import agent_branch_workspace as workspace
from shepherd.flow import agent_run_handoff as handoff_mod
from shepherd.flow import agent_run_lifecycle as lifecycle

# ── 稳定错误码（与 ``flow/commands.py`` / ``api/errors.py`` 同一字面量）───────

CODE_AGENT_BRANCH_NOT_FOUND = "agent_branch_not_found"
CODE_AGENT_RUN_NOT_FOUND = "agent_run_not_found"
CODE_ACCEPTANCE_NOT_FOUND = "acceptance_not_found"
CODE_ACCEPTANCE_CLOSED = "acceptance_closed"
CODE_ACCEPTANCE_ALREADY_OPEN = "acceptance_already_open"
CODE_ACCEPTANCE_STALE = "acceptance_stale"
CODE_SELF_ACCEPTANCE_FORBIDDEN = "self_acceptance_forbidden"
CODE_NOT_ACCEPTANCE_ASSIGNEE = "not_acceptance_assignee"
CODE_HANDOFF_MISSING = "handoff_missing"
CODE_REWORK_NOT_ALLOWED = "rework_not_allowed"
CODE_BRANCH_NOT_ACTIVE = "branch_not_active"
CODE_INVALID_ARGUMENT = "invalid_argument"
CODE_VERSION_CONFLICT = "version_conflict"

#: 验收任务的 assignee 类型（与 044 的 CHECK 同字面量）。
ASSIGNEE_KINDS: tuple[str, ...] = ("agent", "human")
#: 复核结论枚举。
REVIEW_VERDICTS: tuple[str, ...] = ("pass", "reject", "undecidable")
#: 非 producer 的 run 角色（只读 / 合并角色不占用写 scope，也不是交付生产者）。
NON_PRODUCER_ROLES: tuple[str, ...] = ("reviewer", "merger")

#: 上限（超限整条拒绝，不截断）。
MAX_ASSIGNEE_REF_LEN = 200
MAX_CRITERIA_VERSION_LEN = 100
MAX_REASON_LEN = 2000
MAX_REASONS = 50
MAX_GRANT_BYTES = 16384
MAX_EVIDENCE_BYTES = 32768
MAX_REWORK_REASON_LEN = 2000

#: agent_events 事件类型。
EVENT_ACCEPTANCE_CREATED = "acceptance.created"
EVENT_ACCEPTANCE_REVIEWED = "acceptance.reviewed"
EVENT_REWORK_REQUESTED = "branch.rework_requested"
#: 0.3.1 · L3：验收通过后 candidate delta 入沉淀队列的结果（enqueued / skipped / failed）。
EVENT_CANDIDATE_DELTA = "handoff.candidate_delta"

#: candidate delta 入队结果的状态字面量（与 ``learning.handoff_candidate_delta`` 同源）。
CANDIDATE_DELTA_ENQUEUED = "enqueued"
CANDIDATE_DELTA_SKIPPED = "skipped"
CANDIDATE_DELTA_FAILED = "failed"

#: 复核结论 ⇒ handoff / branch 状态映射。
_HANDOFF_STATE_BY_VERDICT = {
    "pass": "accepted",
    "reject": "rejected",
    "undecidable": "undecidable",
}


@dataclass(frozen=True)
class AcceptanceError(ValueError):
    """验收 / 复核 / 返工领域拒绝（``code`` 稳定；``details`` 进错误信封）。"""

    code: str
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:  # pragma: no cover - 仅调试可读
        return f"{self.code}: {self.message or self.code}"


def _raise(code: str, message: str = "", **details: Any) -> NoReturn:
    raise AcceptanceError(code, message or code, dict(details))


def _text_field(raw: Any, name: str, *, required: bool = False, max_len: int = 200) -> str:
    if raw is None:
        value = ""
    elif isinstance(raw, str):
        value = raw.strip()
    else:
        _raise(
            CODE_INVALID_ARGUMENT,
            f"{name} 必须是字符串",
            field=name,
            reason="invalid_type",
        )
    if required and not value:
        _raise(
            CODE_INVALID_ARGUMENT,
            f"{name} 必填且非空",
            field=name,
            reason="missing_field",
        )
    if len(value) > max_len:
        _raise(
            CODE_INVALID_ARGUMENT,
            f"{name} 超过长度上限（{max_len}）",
            field=name,
            reason="too_long",
            max_len=max_len,
            length=len(value),
        )
    if "\x00" in value:
        _raise(
            CODE_INVALID_ARGUMENT,
            f"{name} 含 NUL 字符",
            field=name,
            reason="invalid_value",
        )
    return value


def _mapping_field(raw: Any, name: str, *, max_bytes: int) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        _raise(
            CODE_INVALID_ARGUMENT,
            f"{name} 必须是对象",
            field=name,
            reason="invalid_type",
        )
    value = dict(raw)
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode(
        "utf-8"
    )
    if len(encoded) > max_bytes:
        _raise(
            CODE_INVALID_ARGUMENT,
            f"{name} 超过大小上限（{max_bytes} 字节）",
            field=name,
            reason="too_long",
            max_bytes=max_bytes,
            length=len(encoded),
        )
    return value


def _normalize_reasons(raw: Any) -> list[str]:
    """``reasons`` 接受字符串或字符串数组；统一成非空字符串列表。"""
    if raw is None:
        _raise(
            CODE_INVALID_ARGUMENT,
            "reasons 必填",
            field="reasons",
            reason="missing_field",
        )
    if isinstance(raw, str):
        items: list[Any] = [raw]
    elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        items = list(raw)
    else:
        _raise(
            CODE_INVALID_ARGUMENT,
            "reasons 必须是字符串或字符串数组",
            field="reasons",
            reason="invalid_type",
        )
    out: list[str] = []
    for index, item in enumerate(items):
        field_name = f"reasons[{index}]"
        if not isinstance(item, str):
            _raise(
                CODE_INVALID_ARGUMENT,
                f"{field_name} 必须是字符串",
                field=field_name,
                reason="invalid_type",
            )
        text = item.strip()
        if not text:
            _raise(
                CODE_INVALID_ARGUMENT,
                f"{field_name} 不能为空",
                field=field_name,
                reason="missing_field",
            )
        if len(text) > MAX_REASON_LEN:
            _raise(
                CODE_INVALID_ARGUMENT,
                f"{field_name} 超过长度上限（{MAX_REASON_LEN}）",
                field=field_name,
                reason="too_long",
                max_len=MAX_REASON_LEN,
                length=len(text),
            )
        out.append(text)
    if len(out) > MAX_REASONS:
        _raise(
            CODE_INVALID_ARGUMENT,
            f"reasons 超过条目上限（{MAX_REASONS}）",
            field="reasons",
            reason="too_many",
            max_items=MAX_REASONS,
            count=len(out),
        )
    if not out:
        _raise(
            CODE_INVALID_ARGUMENT,
            "reasons 至少需要一条",
            field="reasons",
            reason="missing_field",
        )
    return out


# ═══════════════════════════════════════════════════════════════════════
# 共享判定
# ═══════════════════════════════════════════════════════════════════════


def resolve_branch(
    conn: sqlite3.Connection, *, viewer_uid: str, branch_id: str
) -> dict[str, Any]:
    """owner 隔离取分支；不可见与不存在同码 404 ``agent_branch_not_found``。"""
    branch_id_s = str(branch_id or "").strip()
    branch = store.get_visible_branch(conn, branch_id_s, viewer_uid)
    if branch is None:
        _raise(
            CODE_AGENT_BRANCH_NOT_FOUND,
            f"branch={branch_id_s} 不存在或不可见",
            branch_id=branch_id_s,
        )
    return branch


def _pick_handoff(
    conn: sqlite3.Connection, branch: dict[str, Any]
) -> dict[str, Any] | None:
    """该分支当前验收对应的 handoff：优先 current_run 的那条，否则最新一条。"""
    handoffs = store.list_handoffs(conn, branch_id=str(branch["branch_id"]))
    if not handoffs:
        return None
    current_run_id = str(branch.get("current_run_id") or "").strip()
    if current_run_id:
        for item in handoffs:
            if str(item.get("agent_run_id") or "") == current_run_id:
                return item
    return handoffs[0]


def producer_run_ids(
    conn: sqlite3.Connection, branch: dict[str, Any]
) -> set[str]:
    """producer run 集合：分支上的执行者 run（排除 reviewer / merger）+ 提交过 handoff 的 run。"""
    branch_id_s = str(branch["branch_id"])
    out: set[str] = set()
    roles: dict[str, str] = {}
    for run in store.list_runs(conn, branch_id=branch_id_s, limit=1000):
        run_id = str(run.get("run_id") or "")
        role = str(run.get("role") or "executor")
        roles[run_id] = role
        if role not in NON_PRODUCER_ROLES:
            out.add(run_id)
    for item in store.list_handoffs(conn, branch_id=branch_id_s):
        rid = str(item.get("agent_run_id") or "")
        if rid:
            out.add(rid)
    current = str(branch.get("current_run_id") or "").strip()
    if current and roles.get(current, "executor") not in NON_PRODUCER_ROLES:
        out.add(current)
    out.discard("")
    return out


def _visible_run(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    viewer_uid: str,
    branch_id: str,
) -> dict[str, Any] | None:
    run = store.get_run(conn, str(run_id))
    if run is None:
        return None
    uid = str(viewer_uid or "")
    if uid and uid in (
        str(run.get("owner_uid") or ""),
        str(run.get("created_by_uid") or ""),
    ):
        return run
    if str(run.get("branch_id") or "") == str(branch_id):
        return run
    return None


# ═══════════════════════════════════════════════════════════════════════
# 验收任务（acceptance-tasks）
# ═══════════════════════════════════════════════════════════════════════


def list_acceptance_tasks(
    conn: sqlite3.Connection, *, viewer_uid: str, branch_id: str
) -> dict[str, Any] | None:
    """``GET /v1/agent-branches/{branchId}/acceptance-tasks``（owner 隔离读）。

    不可见 / 不存在 ⇒ ``None``（调用方回 404）。返回全部历史验收任务（含已 decided）。
    """
    branch = store.get_visible_branch(conn, str(branch_id or ""), viewer_uid)
    if branch is None:
        return None
    branch_id_s = str(branch["branch_id"])
    return {
        "branch_id": branch_id_s,
        "items": store.list_acceptances(conn, branch_id=branch_id_s),
    }


def create_acceptance_task(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    branch_id: str,
    assignee_kind: str = "",
    assignee_ref: str = "",
    criteria_version: str = "",
    grant: Any = None,
    now_ms: int,
) -> dict[str, Any]:
    """``POST /v1/agent-branches/{branchId}/acceptance-tasks`` 的主体。"""
    branch = resolve_branch(conn, viewer_uid=viewer_uid, branch_id=branch_id)
    branch_id_s = str(branch["branch_id"])
    kind = str(assignee_kind or "").strip()
    if kind not in ASSIGNEE_KINDS:
        _raise(
            CODE_INVALID_ARGUMENT,
            "assignee_kind 只能是 agent 或 human",
            field="assignee_kind",
            reason="invalid_value",
        )
    ref = _text_field(
        assignee_ref, "assignee_ref", required=True, max_len=MAX_ASSIGNEE_REF_LEN
    )
    version = _text_field(
        criteria_version,
        "criteria_version",
        required=True,
        max_len=MAX_CRITERIA_VERSION_LEN,
    )
    grant_obj = _mapping_field(grant, "grant_json", max_bytes=MAX_GRANT_BYTES)

    state = str(branch.get("state") or "")
    if state != "submitted":
        _raise(
            CODE_BRANCH_NOT_ACTIVE,
            f"branch={branch_id_s} 状态为 {state}，只有 submitted 才能建验收任务",
            branch_id=branch_id_s,
            state=state,
        )

    handoff = _pick_handoff(conn, branch)
    if (
        handoff is None
        or not str(handoff.get("delivery_id") or "").strip()
        or not str(handoff.get("head_commit") or "").strip()
        or not str(handoff.get("patch_digest") or "").strip()
    ):
        _raise(
            CODE_HANDOFF_MISSING,
            f"branch={branch_id_s} 没有有效 handoff，不能建验收任务",
            branch_id=branch_id_s,
        )
    delivery_id = str(handoff["delivery_id"])

    producers = producer_run_ids(conn, branch)
    if kind == "agent" and ref in producers:
        _raise(
            CODE_SELF_ACCEPTANCE_FORBIDDEN,
            "producer run 不能作为验收任务 assignee（禁止自验收）",
            branch_id=branch_id_s,
            assignee_ref=ref,
            reason="producer_as_assignee",
        )

    existing = store.list_acceptances(conn, delivery_ids=[delivery_id])
    for item in existing:
        if str(item.get("state") or "") in ("open", "in_review"):
            _raise(
                CODE_ACCEPTANCE_ALREADY_OPEN,
                f"delivery={delivery_id} 已有未决验收任务",
                branch_id=branch_id_s,
                delivery_id=delivery_id,
                acceptance_id=str(item.get("acceptance_id") or ""),
            )

    stamp = int(now_ms)
    acceptance = store.create_acceptance(
        conn,
        delivery_id=delivery_id,
        criteria_version=version,
        assignee_kind=kind,
        assignee_ref=ref,
        assignee_uid=ref if kind == "human" else "",
        grant=grant_obj,
        state="open",
        now_ms=stamp,
        commit=False,
    )

    branch_after = branch
    if str(branch.get("acceptance_state") or "") != "pending":
        try:
            branch_after = store.update_branch(
                conn,
                branch_id_s,
                expected_version=int(branch["version"]),
                acceptance_state="pending",
                now_ms=stamp,
                commit=False,
            )
        except store.VersionConflict:
            _raise(
                CODE_VERSION_CONFLICT,
                "branch 版本冲突（并发修改）；请重读后重试",
                branch_id=branch_id_s,
                reason="branch_version_conflict",
            )

    producer_run_id = str(handoff.get("agent_run_id") or "")
    if producer_run_id:
        store.append_event(
            conn,
            producer_run_id,
            EVENT_ACCEPTANCE_CREATED,
            actor_uid=str(viewer_uid or ""),
            payload={
                "acceptance_id": acceptance["acceptance_id"],
                "delivery_id": delivery_id,
                "branch_id": branch_id_s,
                "assignee_kind": kind,
                "assignee_ref": ref,
                "criteria_version": version,
                "state": "open",
            },
            now_ms=stamp,
            commit=False,
        )

    return {"branch": branch_after, "acceptance": acceptance}


# ═══════════════════════════════════════════════════════════════════════
# 复核结论（review）
# ═══════════════════════════════════════════════════════════════════════


def _assert_reviewer_allowed(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    branch: dict[str, Any],
    acceptance: Mapping[str, Any],
    reviewer_run: Mapping[str, Any] | None,
    reviewer_run_id: str,
    producers: set[str],
) -> None:
    """复核主体判定：producer 永远拒绝；assignee 或 solo 分支 owner 放行。"""
    if reviewer_run_id and reviewer_run_id in producers:
        _raise(
            CODE_SELF_ACCEPTANCE_FORBIDDEN,
            "producer run 不能提交复核结论（禁止自验收，即使分支 owner 也不行）",
            branch_id=str(branch["branch_id"]),
            reviewer_run_id=reviewer_run_id,
            reason="producer_self_review",
        )
    kind = str(acceptance.get("assignee_kind") or "")
    ref = str(acceptance.get("assignee_ref") or "")
    assignee_uid = str(acceptance.get("assignee_uid") or "")
    assignee_ok = False
    if kind == "human":
        assignee_ok = bool(viewer_uid) and viewer_uid in (ref, assignee_uid)
    elif kind == "agent":
        if reviewer_run_id and reviewer_run_id == ref:
            assignee_ok = True
        elif viewer_uid and viewer_uid == ref:
            assignee_ok = True
        elif reviewer_run is not None and ref in (
            str(reviewer_run.get("owner_uid") or ""),
            str(reviewer_run.get("created_by_uid") or ""),
            str(reviewer_run.get("owner_profile") or ""),
        ):
            assignee_ok = True
    owner_ok = False
    if str(branch.get("coordination_mode") or "solo") == "solo":
        branch_id_s = str(branch["branch_id"])
        owners = {str(branch.get("created_by_uid") or "")}
        for run in store.list_runs(conn, branch_id=branch_id_s, limit=1000):
            owners.add(str(run.get("owner_uid") or ""))
            owners.add(str(run.get("created_by_uid") or ""))
        owner_ok = bool(viewer_uid) and viewer_uid in owners
    if not (assignee_ok or owner_ok):
        _raise(
            CODE_NOT_ACCEPTANCE_ASSIGNEE,
            "只有验收任务 assignee 或（solo）分支 owner 可提交复核结论",
            branch_id=str(branch["branch_id"]),
            acceptance_id=str(acceptance.get("acceptance_id") or ""),
            assignee_kind=kind,
        )


def _candidate_delta_outcome(
    status: str, reason: str = "", *, profile_id: str = ""
) -> dict[str, Any]:
    """candidate delta 入队结果的统一形状（进回执与 trace 事件，稳定字段）。"""
    return {
        "status": status,
        "reason": reason,
        "profile_id": str(profile_id or ""),
        "skills": 0,
        "memories": 0,
        "experiences": 0,
        "deduplicated": False,
    }


def _enqueue_candidate_delta(
    *,
    handoff: Mapping[str, Any],
    owner_profile: str,
    branch_id: str,
    acceptance_id: str,
    now_ms: int,
    memory_db_path: str | None = None,
) -> dict[str, Any]:
    """验收通过后把 handoff 的 candidate delta 写进 owner profile 的沉淀队列。

    - 只取 ``run.owner_profile``（空 ⇒ 学习层 fail closed，返回 ``failed``）；
    - **不抛异常**：任何失败都折叠成 ``failed`` 结果（入队失败不回滚验收）；
    - 入队幂等由学习层台账保证（同一 ``(profile_id, delivery_id)`` 只入一次）。
    """
    manifest = handoff.get("manifest")
    delta = manifest.get("candidate_delta") if isinstance(manifest, Mapping) else None
    if delta is None:
        return _candidate_delta_outcome(
            CANDIDATE_DELTA_SKIPPED, "no_candidate_delta", profile_id=owner_profile
        )
    try:
        from ..learning.handoff_candidate_delta import enqueue_handoff_delta
    except Exception as exc:  # noqa: BLE001 - 学习层不可用 ⇒ failed（不影响验收）
        return _candidate_delta_outcome(
            CANDIDATE_DELTA_FAILED, f"enqueue_unavailable: {exc}", profile_id=owner_profile
        )
    try:
        outcome = enqueue_handoff_delta(
            owner_profile=owner_profile,
            delta=delta,
            delivery_id=str(handoff.get("delivery_id") or ""),
            run_id=str(handoff.get("agent_run_id") or ""),
            branch_id=str(branch_id or ""),
            acceptance_id=str(acceptance_id or ""),
            db_path=str(memory_db_path or ""),
            now_ms=int(now_ms),
        )
    except Exception as exc:  # noqa: BLE001 - 防御性兜底：绝不冒泡、绝不回滚验收
        return _candidate_delta_outcome(
            CANDIDATE_DELTA_FAILED, f"enqueue_error: {exc}", profile_id=owner_profile
        )
    status = str(outcome.get("status") or CANDIDATE_DELTA_FAILED)
    if status not in (
        CANDIDATE_DELTA_ENQUEUED,
        CANDIDATE_DELTA_SKIPPED,
        CANDIDATE_DELTA_FAILED,
    ):
        status = CANDIDATE_DELTA_FAILED
    return {
        "status": status,
        "reason": str(outcome.get("reason") or ""),
        "profile_id": str(outcome.get("profile_id") or owner_profile),
        "skills": int(outcome.get("skills") or 0),
        "memories": int(outcome.get("memories") or 0),
        "experiences": int(outcome.get("experiences") or 0),
        "deduplicated": bool(outcome.get("deduplicated")),
    }


def _verify_handoff_fresh(
    conn: sqlite3.Connection,
    *,
    branch: Mapping[str, Any],
    handoff: Mapping[str, Any],
) -> None:
    """复核时校验 handoff 的 head / patch_digest 仍是当前值（否则 ``acceptance_stale``）。"""
    branch_id_s = str(branch["branch_id"])
    handoff_head = str(handoff.get("head_commit") or "")
    handoff_patch = str(handoff.get("patch_digest") or "")
    snapshot = str(handoff.get("snapshot_commit") or "")
    branch_head = str(branch.get("head_commit") or "")
    if not handoff_head or not handoff_patch or not snapshot:
        _raise(
            CODE_ACCEPTANCE_STALE,
            "handoff 缺少提交或摘要字段，验收已失效",
            branch_id=branch_id_s,
            reason="handoff_incomplete",
        )
    current_run_id = str(branch.get("current_run_id") or "").strip()
    if current_run_id and str(handoff.get("agent_run_id") or "") != current_run_id:
        _raise(
            CODE_ACCEPTANCE_STALE,
            "handoff 不是分支当前 run 的交付，验收已失效",
            branch_id=branch_id_s,
            reason="not_current_run",
            current_run_id=current_run_id,
            handoff_run_id=str(handoff.get("agent_run_id") or ""),
        )
    if branch_head != handoff_head:
        _raise(
            CODE_ACCEPTANCE_STALE,
            "分支 head_commit 已变化，验收结论失效",
            branch_id=branch_id_s,
            reason="branch_head_mismatch",
            head_commit_expected=handoff_head,
            head_commit_actual=branch_head,
        )
    worktree = str(branch.get("workspace_ref") or "").strip()
    actual_head = workspace.current_head(worktree) if worktree else ""
    if not actual_head or actual_head != handoff_head:
        _raise(
            CODE_ACCEPTANCE_STALE,
            "分支 worktree 当前提交已变化，验收结论失效",
            branch_id=branch_id_s,
            reason="worktree_head_mismatch",
            head_commit_expected=handoff_head,
            head_commit_actual=actual_head or None,
        )
    try:
        computed = handoff_mod.compute_patch_digest(worktree, snapshot, handoff_head)
    except handoff_mod.HandoffError as exc:
        _raise(
            CODE_ACCEPTANCE_STALE,
            "无法重新计算 patch_digest，验收结论失效",
            branch_id=branch_id_s,
            reason="patch_digest_unavailable",
            detail=str(exc),
        )
    if computed != handoff_patch:
        _raise(
            CODE_ACCEPTANCE_STALE,
            "patch_digest 与当前提交区间不一致，验收结论失效",
            branch_id=branch_id_s,
            reason="patch_digest_mismatch",
            patch_digest_expected=handoff_patch,
            patch_digest_actual=computed,
        )


def record_review(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    branch_id: str,
    acceptance_id: str,
    verdict: str = "",
    reasons: Any = None,
    evidence: Any = None,
    reviewer_run_id: str = "",
    now_ms: int,
    candidate_db_path: str | None = None,
) -> dict[str, Any]:
    """``POST /v1/agent-branches/{branchId}/review`` 的主体。

    0.3.1 · L3：``verdict=pass`` 即 **accepted** ⇒ 把 handoff manifest 里的
    ``candidate_delta`` 写进 ``run.owner_profile`` 的沉淀队列（``candidate_db_path``
    是记忆库路径覆盖，缺省走 ``paths.get_memory_db_path()``）；入队结果进回执
    ``candidate_delta`` 并追加 ``handoff.candidate_delta`` 事件（enqueued / skipped /
    failed）。入队失败**不**回滚验收；被拒 / 返工 / 未验收的 handoff 永不入队。
    """
    branch = resolve_branch(conn, viewer_uid=viewer_uid, branch_id=branch_id)
    branch_id_s = str(branch["branch_id"])
    verdict_s = str(verdict or "").strip()
    if verdict_s not in REVIEW_VERDICTS:
        _raise(
            CODE_INVALID_ARGUMENT,
            "verdict 只能是 pass / reject / undecidable",
            field="verdict",
            reason="invalid_value",
        )
    reasons_list = _normalize_reasons(reasons)
    evidence_obj = _mapping_field(evidence, "evidence_json", max_bytes=MAX_EVIDENCE_BYTES)
    acceptance_id_s = str(acceptance_id or "").strip()
    if not acceptance_id_s:
        _raise(
            CODE_INVALID_ARGUMENT,
            "acceptance_id 必填",
            field="acceptance_id",
            reason="missing_field",
        )
    reviewer_id = str(reviewer_run_id or "").strip()

    acceptance = store.get_acceptance(conn, acceptance_id_s)
    if acceptance is None:
        _raise(
            CODE_ACCEPTANCE_NOT_FOUND,
            f"acceptance={acceptance_id_s} 不存在",
            acceptance_id=acceptance_id_s,
        )
    handoff = store.get_handoff(conn, str(acceptance.get("delivery_id") or ""))
    if handoff is None or str(handoff.get("branch_id") or "") != branch_id_s:
        _raise(
            CODE_ACCEPTANCE_NOT_FOUND,
            f"acceptance={acceptance_id_s} 不属于 branch={branch_id_s}",
            acceptance_id=acceptance_id_s,
            branch_id=branch_id_s,
        )

    reviewer_run: Mapping[str, Any] | None = None
    if reviewer_id:
        reviewer_run = _visible_run(
            conn,
            reviewer_id,
            viewer_uid=str(viewer_uid or ""),
            branch_id=branch_id_s,
        )
        if reviewer_run is None:
            _raise(
                CODE_AGENT_RUN_NOT_FOUND,
                f"run={reviewer_id} 不存在或不可见",
                run_id=reviewer_id,
            )

    producers = producer_run_ids(conn, branch)
    _assert_reviewer_allowed(
        conn,
        viewer_uid=str(viewer_uid or ""),
        branch=branch,
        acceptance=acceptance,
        reviewer_run=reviewer_run,
        reviewer_run_id=reviewer_id,
        producers=producers,
    )
    if (
        str(acceptance.get("assignee_kind") or "") == "agent"
        and str(acceptance.get("assignee_ref") or "") in producers
    ):
        _raise(
            CODE_SELF_ACCEPTANCE_FORBIDDEN,
            "验收任务 assignee 是 producer run，禁止自验收",
            branch_id=branch_id_s,
            acceptance_id=acceptance_id_s,
        )

    acceptance_state = str(acceptance.get("state") or "")
    if acceptance_state == "done":
        existing_verdict = str(acceptance.get("verdict") or "")
        if existing_verdict == verdict_s:
            return {
                "branch": branch,
                "acceptance": acceptance,
                "deduplicated": True,
                "candidate_delta": _candidate_delta_outcome(
                    CANDIDATE_DELTA_SKIPPED, "deduplicated"
                ),
            }
        _raise(
            CODE_ACCEPTANCE_CLOSED,
            "该验收任务已有不同结论，不得覆盖（verdict 不可变）",
            acceptance_id=acceptance_id_s,
            state=acceptance_state,
            existing_verdict=existing_verdict,
            reason="already_decided",
        )
    if acceptance_state in ("cancelled", "superseded"):
        _raise(
            CODE_ACCEPTANCE_CLOSED,
            f"验收任务已关闭（{acceptance_state}），不能再落结论",
            acceptance_id=acceptance_id_s,
            state=acceptance_state,
            reason="closed",
        )
    branch_state = str(branch.get("state") or "")
    if branch_state != "submitted":
        _raise(
            CODE_BRANCH_NOT_ACTIVE,
            f"branch={branch_id_s} 状态为 {branch_state}，只有 submitted 才能提交复核",
            branch_id=branch_id_s,
            state=branch_state,
        )

    _verify_handoff_fresh(conn, branch=branch, handoff=handoff)

    stamp = int(now_ms)
    merged_evidence = {
        "reasons": list(reasons_list),
        "reviewed_by_uid": str(viewer_uid or ""),
        "reviewer_run_id": reviewer_id,
        "evidence": evidence_obj,
    }
    decided = store.decide_acceptance(
        conn,
        acceptance_id_s,
        verdict=verdict_s,
        evidence=merged_evidence,
        decided_at_ms=stamp,
        commit=False,
    )
    if decided is None:
        latest = store.get_acceptance(conn, acceptance_id_s)
        if latest is not None and str(latest.get("verdict") or "") == verdict_s:
            return {
                "branch": branch,
                "acceptance": latest,
                "deduplicated": True,
                "candidate_delta": _candidate_delta_outcome(
                    CANDIDATE_DELTA_SKIPPED, "deduplicated"
                ),
            }
        _raise(
            CODE_ACCEPTANCE_CLOSED,
            "验收任务已被并发判定，不能重复落结论",
            acceptance_id=acceptance_id_s,
            state=str((latest or {}).get("state") or ""),
            reason="already_decided",
        )

    head_commit = str(handoff.get("head_commit") or "")
    patch_digest = str(handoff.get("patch_digest") or "")
    branch_fields: dict[str, Any]
    if verdict_s == "pass":
        branch_fields = {
            "state": "accepted",
            "acceptance_state": "accepted",
            "accepted_head_commit": head_commit,
            "accepted_patch_digest": patch_digest,
        }
    elif verdict_s == "reject":
        branch_fields = {
            "state": "changes_requested",
            "acceptance_state": "rejected",
        }
    else:
        branch_fields = {"state": "submitted", "acceptance_state": "pending"}
    try:
        branch_after = store.update_branch(
            conn,
            branch_id_s,
            expected_version=int(branch["version"]),
            now_ms=stamp,
            commit=False,
            **branch_fields,
        )
    except store.VersionConflict:
        _raise(
            CODE_VERSION_CONFLICT,
            "branch 版本冲突（并发修改）；请重读后重试",
            branch_id=branch_id_s,
            reason="branch_version_conflict",
        )

    store.update_handoff_state(
        conn,
        str(acceptance.get("delivery_id") or ""),
        _HANDOFF_STATE_BY_VERDICT[verdict_s],
        commit=False,
    )

    producer_run_id = str(handoff.get("agent_run_id") or "")
    if producer_run_id:
        store.append_event(
            conn,
            producer_run_id,
            EVENT_ACCEPTANCE_REVIEWED,
            actor_uid=str(viewer_uid or ""),
            payload={
                "acceptance_id": acceptance_id_s,
                "branch_id": branch_id_s,
                "delivery_id": str(acceptance.get("delivery_id") or ""),
                "verdict": verdict_s,
                "reviewer_uid": str(viewer_uid or ""),
                "reviewer_run_id": reviewer_id,
                "reasons_count": len(reasons_list),
                "branch_state": str(branch_after.get("state") or ""),
                "acceptance_state": str(branch_after.get("acceptance_state") or ""),
                "accepted_head_commit": str(branch_after.get("accepted_head_commit") or ""),
                "accepted_patch_digest": str(
                    branch_after.get("accepted_patch_digest") or ""
                ),
            },
            now_ms=stamp,
            commit=False,
        )

    # ── 0.3.1 · L3：验收通过（accepted）才把 candidate delta 入 owner 沉淀队列 ──
    candidate_delta = _candidate_delta_outcome(
        CANDIDATE_DELTA_SKIPPED, "verdict_not_accepted"
    )
    if verdict_s == "pass":
        owner_profile = ""
        if producer_run_id:
            producer_run = store.get_run(conn, producer_run_id)
            owner_profile = str((producer_run or {}).get("owner_profile") or "").strip()
        candidate_delta = _enqueue_candidate_delta(
            handoff=handoff,
            owner_profile=owner_profile,
            branch_id=branch_id_s,
            acceptance_id=acceptance_id_s,
            now_ms=stamp,
            memory_db_path=candidate_db_path,
        )
        if producer_run_id:
            store.append_event(
                conn,
                producer_run_id,
                EVENT_CANDIDATE_DELTA,
                actor_uid=str(viewer_uid or ""),
                payload={
                    "status": candidate_delta["status"],
                    "reason": candidate_delta["reason"],
                    "delivery_id": str(acceptance.get("delivery_id") or ""),
                    "branch_id": branch_id_s,
                    "acceptance_id": acceptance_id_s,
                    "profile_id": candidate_delta["profile_id"],
                    "skills": candidate_delta["skills"],
                    "memories": candidate_delta["memories"],
                    "experiences": candidate_delta["experiences"],
                    "deduplicated": candidate_delta["deduplicated"],
                    "retryable": candidate_delta["status"] == CANDIDATE_DELTA_FAILED,
                },
                now_ms=stamp,
                commit=False,
            )

    return {
        "branch": branch_after,
        "acceptance": decided,
        "deduplicated": False,
        "candidate_delta": candidate_delta,
    }


# ═══════════════════════════════════════════════════════════════════════
# 返工（rework）
# ═══════════════════════════════════════════════════════════════════════


def request_rework(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    viewer_owner_uid: str = "",
    branch_id: str,
    reason: str = "",
    rework_request_id: str = "",
    now_ms: int,
    recipes_path: str | None = None,
) -> dict[str, Any]:
    """``POST /v1/agent-branches/{branchId}/rework`` 的主体。

    0.3.0 · F1 · #208：创建新 run 前自动 rebaseline（按当前 worktree head 重算指纹；
    有 recipe ⇒ ``prepare`` → ``verify``；无 recipe ⇒ baseline 校验）。rebaseline
    失败 ⇒ 409 ``env_drift``，**不创建 run、不改分支指纹 / 状态**（SAVEPOINT 回滚）。
    ``request_id`` 重放幂等（不重复 rebaseline、不新建 run）。
    """
    branch = resolve_branch(conn, viewer_uid=viewer_uid, branch_id=branch_id)
    branch_id_s = str(branch["branch_id"])
    state = str(branch.get("state") or "")
    req_early = str(rework_request_id or "").strip()
    if req_early:
        # 幂等重放先于状态判定与 rebaseline：返工成功会把 branch 拉回 open，重放仍应
        # 返回原 run，且不重复执行 rebaseline。
        for item in store.list_runs(conn, branch_id=branch_id_s, limit=1000):
            if str(item.get("request_id") or "") != req_early:
                continue
            if str(viewer_uid or "") not in (
                str(item.get("owner_uid") or ""),
                str(item.get("created_by_uid") or ""),
            ):
                continue
            return {
                "branch": branch,
                "run": item,
                "created": False,
                "parent_run_id": item.get("parent_run_id"),
                "env_rebaseline": None,
            }
    if state not in ("changes_requested", "conflicted"):
        _raise(
            CODE_REWORK_NOT_ALLOWED,
            f"branch={branch_id_s} 状态为 {state}，只有 changes_requested / conflicted 才能返工",
            branch_id=branch_id_s,
            state=state,
        )
    reason_text = _text_field(
        reason, "reason", required=False, max_len=MAX_REWORK_REASON_LEN
    )

    runs = store.list_runs(conn, branch_id=branch_id_s, limit=1000)
    by_id = {str(run["run_id"]): run for run in runs}
    current_id = str(branch.get("current_run_id") or "").strip()
    previous_run = by_id.get(current_id) if current_id else None
    if previous_run is None and runs:
        previous_run = runs[0]
    parent_run_id: str | None = None
    parent_owner_profile = ""
    if previous_run is not None:
        run_id_text = str(previous_run["run_id"])
        owner_ok = str(viewer_uid or "") in (
            str(previous_run.get("owner_uid") or ""),
            str(previous_run.get("created_by_uid") or ""),
        )
        if owner_ok:
            parent_run_id = run_id_text
            parent_owner_profile = str(previous_run.get("owner_profile") or "")

    stamp = int(now_ms)
    conn.execute("SAVEPOINT agent_branch_rework")
    try:
        # ── 1. rebaseline 计算（先于建 run：失败 ⇒ 不建 run / 不写回分支指纹）──
        try:
            plan = branch_env.compute_rebaseline_plan(
                branch, recipes_path=recipes_path
            )
        except branch_env.EnvError as exc:
            details = dict(exc.details or {})
            details.update(
                {
                    "branch_id": branch_id_s,
                    "reason": "env_rebaseline_failed",
                    "rebaseline_code": exc.code,
                }
            )
            _raise(
                branch_env.CODE_ENV_DRIFT,
                exc.message or f"env rebaseline failed: {exc.code}",
                **details,
            )

        # ── 2. 创建新 executor run（同一 branch）────────────────────────────
        try:
            outcome = lifecycle.create_run(
                conn,
                viewer_uid=str(viewer_uid or ""),
                viewer_owner_uid=str(viewer_owner_uid or ""),
                project_id=str(branch.get("project_id") or "") or None,
                parent_run_id=parent_run_id,
                owner_profile=parent_owner_profile,
                role="executor",
                request_id=str(rework_request_id or ""),
                branch_id=branch_id_s,
                now_ms=stamp,
            )
        except lifecycle.LifecycleError as exc:
            _raise(exc.code, exc.message, **dict(exc.details or {}))

        run = dict(outcome["run"])
        run_id = str(run["run_id"])
        created = bool(outcome["created"])
        env_rebaseline: dict[str, Any] | None = None
        if created:
            # ── 3. 落库 rebaseline（与建 run 同一事务；create_run 已推进 version）──
            fresh = store.get_branch(conn, branch_id_s) or branch
            applied = branch_env.apply_rebaseline_plan(
                conn,
                fresh,
                plan,
                now_ms=stamp,
                actor_uid=str(viewer_uid or ""),
                reason=reason_text,
                request_id=str(rework_request_id or ""),
            )
            branch_after = dict(applied["branch"])
            env_rebaseline = dict(applied["outcome"])
            try:
                branch_after = store.update_branch(
                    conn,
                    branch_id_s,
                    expected_version=int(branch_after["version"]),
                    state="open",
                    now_ms=stamp,
                    commit=False,
                )
            except store.VersionConflict:
                _raise(
                    CODE_VERSION_CONFLICT,
                    "branch 版本冲突（并发修改）；请重读后重试",
                    branch_id=branch_id_s,
                    reason="branch_version_conflict",
                )
            store.append_event(
                conn,
                run_id,
                EVENT_REWORK_REQUESTED,
                actor_uid=str(viewer_uid or ""),
                payload={
                    "branch_id": branch_id_s,
                    "run_id": run_id,
                    "parent_run_id": run.get("parent_run_id"),
                    "previous_run_id": (
                        str(previous_run["run_id"]) if previous_run is not None else None
                    ),
                    "reason": reason_text,
                    "request_id": str(rework_request_id or ""),
                },
                now_ms=stamp,
                commit=False,
            )
        else:
            branch_after = store.get_branch(conn, branch_id_s) or branch
    except BaseException:
        conn.execute("ROLLBACK TO SAVEPOINT agent_branch_rework")
        conn.execute("RELEASE SAVEPOINT agent_branch_rework")
        raise
    conn.execute("RELEASE SAVEPOINT agent_branch_rework")
    return {
        "branch": branch_after,
        "run": run,
        "created": created,
        "parent_run_id": run.get("parent_run_id"),
        "env_rebaseline": env_rebaseline,
    }


__all__ = [
    "ASSIGNEE_KINDS",
    "CANDIDATE_DELTA_ENQUEUED",
    "CANDIDATE_DELTA_FAILED",
    "CANDIDATE_DELTA_SKIPPED",
    "CODE_ACCEPTANCE_ALREADY_OPEN",
    "CODE_ACCEPTANCE_CLOSED",
    "CODE_ACCEPTANCE_NOT_FOUND",
    "CODE_ACCEPTANCE_STALE",
    "CODE_AGENT_BRANCH_NOT_FOUND",
    "CODE_AGENT_RUN_NOT_FOUND",
    "CODE_BRANCH_NOT_ACTIVE",
    "CODE_HANDOFF_MISSING",
    "CODE_INVALID_ARGUMENT",
    "CODE_NOT_ACCEPTANCE_ASSIGNEE",
    "CODE_REWORK_NOT_ALLOWED",
    "CODE_SELF_ACCEPTANCE_FORBIDDEN",
    "CODE_VERSION_CONFLICT",
    "EVENT_ACCEPTANCE_CREATED",
    "EVENT_ACCEPTANCE_REVIEWED",
    "EVENT_CANDIDATE_DELTA",
    "EVENT_REWORK_REQUESTED",
    "NON_PRODUCER_ROLES",
    "REVIEW_VERDICTS",
    "AcceptanceError",
    "create_acceptance_task",
    "list_acceptance_tasks",
    "producer_run_ids",
    "record_review",
    "request_rework",
    "resolve_branch",
]
