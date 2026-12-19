"""子智能体 run 生命周期引擎（0.3.0 · S1a 生命周期 + S1b 恢复语义）。

Design: docs/design/agent-branches.md
Contract: docs/contracts/api-v1.yaml（``/v1/agent-runs`` 资源与 attempt 生命周期）

职责边界（S1a）：

- **只做判定与编排**：行读写全部经 :mod:`shepherd.flow.agent_branch_store`（repository
  层），本模块负责状态机迁移、租约判定、级联取消与 ``agent_events`` 编排。
- **不开事务、不 commit**：调用方（``flow/commands.py``）已经持有 ``BEGIN IMMEDIATE``
  事务；本模块的写全部 ``commit=False``，随调用方事务一起提交 / 回滚。
  🔴 业务失败抛 :class:`LifecycleError`，调用方**在事务内**捕获后返回失败结果
  （不把异常抛出 ``with _transaction``）—— 这样「惰性过期」这类已发生的写
  （旧 attempt 标 ``stale``、run 转 ``interrupted``）仍然会被提交，正是设计要的。
- **时间一律注入** ``now_ms``（测试确定性）；不读时钟以外环境。

状态机（设计 §18.2）：

- run：``queued → running → waiting | interrupted | succeeded | failed | cancelled``；
  ``waiting → cancelled``；``interrupted → running``（新 attempt，``reclaim``）。
  终态 = ``succeeded`` / ``failed`` / ``cancelled``，进入后任何旧 attempt 的写都是
  ``stale_attempt``，cancel 也不改终态（只追加 ``run.cancel_ignored`` 事件）。
- attempt：每 run 至多一个 ``active``（DDL 部分唯一索引兜底）；租约 **90s**，
  心跳周期 **30s**；``now_ms >= lease_expires_at_ms`` 即过期 ⇒ 旧 worker 的
  heartbeat / finish 一律 ``stale_attempt``，attempt 标 ``stale``、run 转
  ``interrupted`` 并可被重新 claim（``attempt_no`` 递增的新 attempt）。
- provider capability：0.3.0 只允许 ``provider=native``；create 与 claim 入口都做
  capability 闸门，非 ``native`` 一律 fail closed（``provider_unsupported``），
  **在 claim 之前**拒绝、不建 attempt。

不做的（切片边界）：branch / worktree / route / context（S2）；cron（S3）。

S1b 恢复语义（checkpoint / effect / pause / resume）：

- **checkpoint**：``step`` / ``effect`` / ``manual`` 边界落盘（``prepared``），verify 后才
  是 ``verified``；只有 ``verified`` 可 resume，``prepared`` / ``invalid`` 一律拒绝。
  ``(run_id, idempotency_key)`` 幂等；存 ``state_json`` / ``state_ref`` /
  ``state_digest`` / ``step_key``（current_step），**不存 CoT**。
- **effect**：先写 ``intent`` → 执行 → ``confirmed`` / ``not_applied`` / ``unknown``；
  ``effect_key`` 幂等；``confirmed`` 不重放；``not_applied`` 可重试；``unknown`` 必须先
  显式 reconcile，否则阻塞 resume / 完成（:func:`has_unknown_effect`）。
- **pause / resume**：``pause`` 只记请求（``paused_at_ms``），在下一个 checkpoint 边界
  生效（active attempt → ``interrupted``、run → ``interrupted``）；``resume`` 只能从
  ``verified`` checkpoint 起新 attempt（``trigger_kind=resume``，记录
  ``resume_from_checkpoint_id`` / ``resume_request_id``）；pause / resume 不级联；
  ``waiting`` + ``budget_exhausted`` 不判失败，resume 需显式授权。
- **恢复入口拒绝**：无 verified checkpoint、存在 unknown effect、run 已终态。
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NoReturn

from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import agent_branch_env as branch_env
from shepherd.flow import agent_branch_store as store
from shepherd.flow import agent_branch_workspace as workspace
from shepherd.flow import agent_run_context as context_sel
from shepherd.flow import agent_run_messages as run_messages
from shepherd.flow import agent_run_routes as route_sel
from shepherd.flow import agent_wake_inbox as wake_inbox

logger = logging.getLogger(__name__)

# ── 稳定错误码（与 ``flow/commands.py`` / ``api/errors.py`` 同一字面量）───────

CODE_RUN_NOT_FOUND = "agent_run_not_found"
CODE_STALE_ATTEMPT = "stale_attempt"
CODE_PROVIDER_UNSUPPORTED = "provider_unsupported"
CODE_ALREADY_CLAIMED = "already_claimed"
CODE_ALREADY_TERMINAL = "already_terminal"
#: 与 ``flow/lifecycle_actions.py::CODE_INVALID_TRANSITION`` 同字面量。
CODE_INVALID_TRANSITION = "invalid_transition"
CODE_INVALID_ARGUMENT = "invalid_argument"
#: S1b · checkpoint / effect / resume 拒绝码。
CODE_CHECKPOINT_NOT_FOUND = "checkpoint_not_found"
CODE_CHECKPOINT_NOT_VERIFIED = "checkpoint_not_verified"
CODE_NO_VERIFIED_CHECKPOINT = "no_verified_checkpoint"
CODE_EFFECT_NOT_FOUND = "effect_not_found"
CODE_EFFECT_ALREADY_CONFIRMED = "effect_already_confirmed"
CODE_EFFECT_UNKNOWN_REQUIRES_RECONCILE = "effect_unknown_requires_reconcile"
CODE_UNKNOWN_EFFECT = "unknown_effect"
#: S2a · route 选型拒绝码（真源在 ``flow/agent_run_routes``，这里只做同字面量转发）。
CODE_ROUTE_NOT_FOUND = route_sel.CODE_ROUTE_NOT_FOUND
CODE_ROUTE_NOT_AUTHORIZED = route_sel.CODE_ROUTE_NOT_AUTHORIZED
CODE_ROUTE_UNAVAILABLE = route_sel.CODE_ROUTE_UNAVAILABLE
CODE_MODEL_NOT_ALLOWED = route_sel.CODE_MODEL_NOT_ALLOWED
CODE_PERMISSION_ESCALATION = route_sel.CODE_PERMISSION_ESCALATION
#: S2b1 · context manifest 拒绝码（真源在 ``flow/agent_run_context``，这里只做同字面量转发；
#: checkpoint 族三个码复用 S1b 的同字面量）。
CODE_CONTEXT_FORK_REQUIRES_PARENT = context_sel.CODE_FORK_REQUIRES_PARENT
CODE_CONTEXT_CUT_INDEX_OUT_OF_RANGE = context_sel.CODE_CUT_INDEX_OUT_OF_RANGE
CODE_CONTEXT_CUT_INDEX_MISMATCH = context_sel.CODE_CUT_INDEX_MISMATCH
CODE_CONTEXT_SECRET_DETECTED = context_sel.CODE_SECRET_DETECTED
CODE_CONTEXT_PATH_TRAVERSAL = context_sel.CODE_PATH_TRAVERSAL
CODE_CONTEXT_MANIFEST_TAMPERED = context_sel.CODE_MANIFEST_TAMPERED
CODE_CONTEXT_MANIFEST_IMMUTABLE = context_sel.CODE_MANIFEST_IMMUTABLE
#: S2b2 · 分支 / file_scope 拒绝码（真源在 ``flow.agent_branch_workspace``）。
CODE_AGENT_BRANCH_NOT_FOUND = "agent_branch_not_found"
CODE_FILE_SCOPE_CONFLICT = workspace.CODE_FILE_SCOPE_CONFLICT
CODE_FILE_SCOPE_INVALID = workspace.CODE_FILE_SCOPE_INVALID
#: S2b3 · 分支环境闸门拒绝码（真源在 ``flow.agent_branch_env``）。
CODE_ENV_NOT_VERIFIED = branch_env.CODE_ENV_NOT_VERIFIED
CODE_ENV_FAILED = branch_env.CODE_ENV_FAILED
CODE_ENV_DRIFT = branch_env.CODE_ENV_DRIFT
CODE_ENV_RECIPE_NOT_FOUND = branch_env.CODE_ENV_RECIPE_NOT_FOUND
CODE_ENV_RECIPE_INVALID = branch_env.CODE_ENV_RECIPE_INVALID
CODE_ENV_FINGERPRINT_FAILED = branch_env.CODE_ENV_FINGERPRINT_FAILED
#: S2c1 · progress 摘要命中密钥 / 凭据模式。
CODE_PROGRESS_SECRET_DETECTED = "progress_secret_detected"
#: S3-d · subagent 生命周期拒绝码（设计：docs/design/agent-branches.md · #231）。
#: depth 超限（子 run 不能再派子 run）；同一父 run 下活跃子 run 超限（不入队）；
#: prompt 超长 / 缺失；首版只开放 ``spawn`` 上下文（``fork`` 明确拒绝）；成功但无结果。
CODE_SUBAGENT_DEPTH_EXCEEDED = "subagent_depth_exceeded"
CODE_SUBAGENT_CONCURRENCY_LIMIT = "subagent_concurrency_limit"
CODE_SUBAGENT_PROMPT_TOO_LONG = "subagent_prompt_too_long"
CODE_SUBAGENT_PROMPT_REQUIRED = "subagent_prompt_required"
CODE_SUBAGENT_CONTEXT_MODE_UNSUPPORTED = "subagent_context_mode_unsupported"
CODE_SUBAGENT_NO_RESULT = "subagent_no_result"
#: #231-c · executor 的 worktree 开关：开启但缺项目 / 建 worktree 失败。
#: 两条都 **fail closed**（绝不静默降级到共享工作区）；``details.reason`` 带原始归因。
CODE_SUBAGENT_WORKTREE_PROJECT_REQUIRED = "subagent_worktree_project_required"
CODE_WORKTREE_CREATE_FAILED = "worktree_create_failed"

# ── 租约 / capability 策略常量 ─────────────────────────────────────────────

#: 心跳周期 30s（设计 §18.2：心跳 30s、lease 90s）。
HEARTBEAT_INTERVAL_MS = 30_000
#: 租约长度 90s：claim / heartbeat 都把 ``lease_expires_at_ms`` 续到 ``now + 90s``。
LEASE_MS = 90_000
#: 0.3.0 的 provider 能力矩阵：只实现 native；其它一律 fail closed（§18.2）。
PROVIDERS_SUPPORTED: tuple[str, ...] = ("native",)
#: run 终态（进入后不可被覆盖）。
RUN_TERMINAL_STATUSES: tuple[str, ...] = ("succeeded", "failed", "cancelled")
#: S1a 允许被 claim 的非终态：``queued``（首发）与 ``interrupted``（租约过期后重领）。
RUN_CLAIMABLE_STATUSES: tuple[str, ...] = ("queued", "interrupted")
#: worker 回报的 run 目标状态（``waiting`` 必须带 ``waiting_reason``）。
FINISH_STATUSES: tuple[str, ...] = ("succeeded", "failed", "interrupted", "waiting")
#: worker 回报 → attempt 收尾状态（``waiting`` 没有自己的 attempt 状态，按
#: 「本次执行主动让出、没有 active attempt」记 ``interrupted``；见 §18.2）。
ATTEMPT_FINISH_STATUS: dict[str, str] = {
    "succeeded": "succeeded",
    "failed": "failed",
    "interrupted": "interrupted",
    "waiting": "interrupted",
}
WAITING_REASONS_REQUIRED: tuple[str, ...] = ("needs_input", "approval", "budget_exhausted")

#: 事件类型（``agent_events.event_type``；只增账本）。
EVENT_RUN_CREATED = "run.created"
EVENT_RUN_CLAIMED = "run.claimed"
EVENT_RUN_SUCCEEDED = "run.succeeded"
EVENT_RUN_FAILED = "run.failed"
EVENT_RUN_INTERRUPTED = "run.interrupted"
EVENT_RUN_WAITING = "run.waiting"
EVENT_RUN_CANCELLED = "run.cancelled"
EVENT_RUN_CANCEL_IGNORED = "run.cancel_ignored"
EVENT_ATTEMPT_STALE = "attempt.stale"
EVENT_CHECKPOINT_CREATED = "checkpoint.created"
EVENT_CHECKPOINT_VERIFIED = "checkpoint.verified"
EVENT_CHECKPOINT_INVALIDATED = "checkpoint.invalidated"
EVENT_EFFECT_INTENT = "effect.intent"
EVENT_EFFECT_RESOLVED = "effect.resolved"
EVENT_EFFECT_RECONCILED = "effect.reconciled"
EVENT_RUN_PAUSE_REQUESTED = "run.pause_requested"
EVENT_RUN_PAUSED = "run.paused"
EVENT_RUN_RESUMED = "run.resumed"
EVENT_CONTEXT_MANIFEST_CREATED = "context.manifest_created"
#: S2b2：run 挂到分支时写的事件（携带 branch_id / workspace_ref / head_commit）。
EVENT_BRANCH_LINKED = "branch.linked"
#: S2c1：worker 在步骤边界写进度（只进 append-only 事件，不写回 run.status）。
EVENT_RUN_PROGRESS = "run.progress"
#: subagent：任务输入（``run.prompt``）与最终结果（``run.result``）都走 append-only 事件。
#: 任务输入是子 run 唯一的上下文来源（``spawn`` 为 fresh，不带父对话）；结果只存
#: 最终回答摘要，不存完整对话 / CoT / 工具原始输出。
EVENT_RUN_PROMPT = "run.prompt"
EVENT_RUN_RESULT = "run.result"
#: #231-c：worktree 隔离的 run 成功收尾后，worktree 的处置结果
#: （payload ``{branch_id, outcome: "kept"|"reclaimed", head_commit, dirty}``）。
#: 不自动合并 —— 分支留给父 agent / 其它任务 review / merge。
EVENT_RUN_BRANCH_OUTCOME = "run.branch_outcome"

#: S2c1 · progress 摘要边界：步骤名 / 摘要截断上限（不存 CoT，不存完整对话）。
MAX_PROGRESS_STEP_LEN = 120
MAX_PROGRESS_SUMMARY_LEN = 500

#: subagent · 任务 prompt 上限（超限**直接拒绝**，绝不截断 —— 截断等于替调用方改任务）。
MAX_RUN_PROMPT_CHARS = 8000
#: subagent · 结果摘要上限（worker 写入时截断保存；读侧不再二次截断）。
MAX_RUN_RESULT_CHARS = 8000


@dataclass(frozen=True)
class LifecycleError(ValueError):
    """生命周期判定失败（``code`` 是稳定错误码；``details`` 进错误信封 details）。"""

    code: str
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:  # pragma: no cover - 仅调试可读
        return f"{self.code}: {self.message or self.code}"


def _raise(code: str, message: str = "", **details: Any) -> NoReturn:
    raise LifecycleError(code, message or code, dict(details))


# ── 小工具 ────────────────────────────────────────────────────────────────


def require_provider(provider: Any) -> str:
    """provider capability 闸门：0.3.0 只允许 ``native``，其它 fail closed。"""
    text = str(provider if provider is not None else "").strip() or "native"
    if text not in PROVIDERS_SUPPORTED:
        _raise(
            CODE_PROVIDER_UNSUPPORTED,
            f"provider={text} 不在 0.3.0 支持矩阵",
            provider=text,
            supported=list(PROVIDERS_SUPPORTED),
        )
    return text


def _visible(run: dict[str, Any], viewer_uid: str) -> bool:
    """owner 隔离判据：owner 本人或创建者本人可见（不因别人可见而扩权）。"""
    uid = str(viewer_uid or "")
    return uid != "" and (str(run.get("owner_uid") or "") == uid or str(run.get("created_by_uid") or "") == uid)


def _require_run(conn: sqlite3.Connection, run_id: str, viewer_uid: str) -> dict[str, Any]:
    """取一条 run 并做 owner 隔离；不可见与不存在同一条 :data:`CODE_RUN_NOT_FOUND`。"""
    run = store.get_run(conn, str(run_id or ""))
    if run is None or not _visible(run, viewer_uid):
        _raise(CODE_RUN_NOT_FOUND, f"agent_run_not_found:{run_id}")
    assert run is not None  # noqa: S101 - 上一行对 None 已 raise
    return run


def _lease_expired(attempt: dict[str, Any], now_ms: int) -> bool:
    lease = attempt.get("lease_expires_at_ms")
    if lease is None:
        return True
    return int(now_ms) >= int(lease)


def _find_by_request_id(
    conn: sqlite3.Connection, owner_uid: str, request_id: str
) -> dict[str, Any] | None:
    """同一 owner 下同 ``request_id`` 的既有 run（幂等创建的唯一判据）。"""
    if not guard.has_table(conn, "agent_runs"):
        return None
    row = conn.execute(
        "SELECT * FROM agent_runs WHERE owner_uid = ? AND request_id = ?"
        " ORDER BY created_at_ms ASC, run_id ASC LIMIT 1",
        (str(owner_uid), str(request_id)),
    ).fetchone()
    return store.run_to_dict(row) if row is not None else None


def _descendant_run_ids(conn: sqlite3.Connection, root_run_id: str) -> list[str]:
    """``parent_run_id`` 树的全部后代（BFS，逐层按创建顺序；防环用 seen 集合）。"""
    if not guard.has_table(conn, "agent_runs"):
        return []
    out: list[str] = []
    seen: set[str] = {str(root_run_id)}
    frontier: list[str] = [str(root_run_id)]
    while frontier:
        marks = ", ".join("?" for _ in frontier)
        rows = conn.execute(
            f"SELECT run_id FROM agent_runs WHERE parent_run_id IN ({marks})"
            " ORDER BY created_at_ms ASC, run_id ASC",
            tuple(frontier),
        ).fetchall()
        frontier = []
        for row in rows:
            rid = str(row["run_id"] or "")
            if not rid or rid in seen:
                continue
            seen.add(rid)
            out.append(rid)
            frontier.append(rid)
    return out


def _mark_stale(
    conn: sqlite3.Connection,
    run: dict[str, Any],
    attempt: dict[str, Any],
    *,
    now_ms: int,
    error_code: str = "lease_expired",
    error_summary: str = "attempt lease expired",
    reason: str = "lease_expired",
    ended_at_ms: int | None = None,
) -> dict[str, Any]:
    """租约过期的惰性收尾：attempt → ``stale``；运行中的 run → ``interrupted``。

    返回更新后的 run（终态 run 不动，只把 attempt 落成 ``stale``）。
    S3-c 僵尸对账传入 ``cron_zombie_reclaimed`` 作为 ``error_code`` / ``reason``
    （并补 ``ended_at_ms``）；默认值保持既有「惰性过期」语义。
    """
    attempt_id = str(attempt["attempt_id"])
    try:
        store.update_attempt(
            conn,
            attempt_id,
            expected_status="active",
            status="stale",
            ended_at_ms=int(now_ms),
            error_code=error_code,
            error_summary=error_summary,
            commit=False,
        )
    except store.VersionConflict:
        # 同一事务内刚读到 active —— 到这里说明行已被别处收尾；不再重复写。
        return run
    store.append_event(
        conn,
        run["run_id"],
        EVENT_ATTEMPT_STALE,
        payload={
            "attempt_id": attempt_id,
            "attempt_no": attempt.get("attempt_no"),
            "worker_id": attempt.get("worker_id", ""),
            "lease_expires_at_ms": attempt.get("lease_expires_at_ms"),
            "reason": reason,
        },
        now_ms=int(now_ms),
        commit=False,
    )
    status = str(run.get("status") or "")
    if status in RUN_TERMINAL_STATUSES:
        # 终态不可再改：只留 attempt 的 stale 事实。
        return run
    if status == "running":
        extra: dict[str, Any] = {"ended_at_ms": int(ended_at_ms)} if ended_at_ms is not None else {}
        run_after = store.update_run(
            conn,
            run["run_id"],
            expected_version=int(run["version"]),
            status="interrupted",
            active_attempt_id=None,
            error_code=error_code,
            error_summary=error_summary,
            commit=False,
            **extra,
        )
        store.append_event(
            conn,
            run["run_id"],
            EVENT_RUN_INTERRUPTED,
            payload={
                "previous_status": "running",
                "status": "interrupted",
                "reason": reason,
                "attempt_id": attempt_id,
            },
            now_ms=int(now_ms),
            commit=False,
        )
        return run_after
    if run.get("active_attempt_id") == attempt_id:
        return store.update_run(
            conn,
            run["run_id"],
            expected_version=int(run["version"]),
            active_attempt_id=None,
            commit=False,
        )
    return run


def _expire_if_due(
    conn: sqlite3.Connection, run: dict[str, Any], *, now_ms: int
) -> dict[str, Any] | None:
    """有 active attempt 且租约已过期 ⇒ 惰性收尾；返回更新后的 run（无变化 ⇒ ``None``）。"""
    if not run.get("active_attempt_id"):
        return None
    attempt = store.get_active_attempt(conn, run["run_id"])
    if attempt is None:
        return None
    if not _lease_expired(attempt, now_ms):
        return None
    return _mark_stale(conn, run, attempt, now_ms=now_ms)


def _require_live_attempt(
    conn: sqlite3.Connection,
    run: dict[str, Any],
    attempt_id: str,
    *,
    now_ms: int,
) -> dict[str, Any]:
    """worker 侧写（heartbeat / finish）的共同闸门：attempt 必须是本 run 的当前 active 且未过期。

    顺序即判据：存在 / 归属 → active → 终态 → 租约过期（触发惰性收尾）→ 当前 active。
    任何一关不过都是 :data:`CODE_STALE_ATTEMPT`（旧 worker / 旧 attempt 没有写权）。
    """
    aid = str(attempt_id or "").strip()
    if not aid:
        _raise(CODE_INVALID_ARGUMENT, "attempt_id_required", field="attempt_id")
    attempt = store.get_attempt(conn, aid)
    if attempt is None or str(attempt.get("run_id") or "") != run["run_id"]:
        _raise(
            CODE_STALE_ATTEMPT,
            f"attempt={aid} 不存在或不属于 run={run['run_id']}",
            attempt_id=aid,
            run_id=run["run_id"],
        )
    assert attempt is not None  # noqa: S101
    if attempt.get("status") != "active":
        _raise(
            CODE_STALE_ATTEMPT,
            f"attempt={aid} 不是 active（status={attempt.get('status')}）",
            attempt_id=aid,
            attempt_status=str(attempt.get("status") or ""),
        )
    if str(run.get("status") or "") in RUN_TERMINAL_STATUSES:
        _raise(
            CODE_STALE_ATTEMPT,
            f"run={run['run_id']} 已终态（{run.get('status')}）",
            attempt_id=aid,
            status=str(run.get("status") or ""),
        )
    if _lease_expired(attempt, now_ms):
        _mark_stale(conn, run, attempt, now_ms=now_ms)
        _raise(
            CODE_STALE_ATTEMPT,
            f"attempt={aid} 租约已过期",
            attempt_id=aid,
            lease_expires_at_ms=attempt.get("lease_expires_at_ms"),
        )
    if str(run.get("active_attempt_id") or "") != aid or str(run.get("status") or "") != "running":
        _raise(
            CODE_STALE_ATTEMPT,
            f"attempt={aid} 不是 run={run['run_id']} 的当前 active attempt",
            attempt_id=aid,
            active_attempt_id=run.get("active_attempt_id"),
            status=str(run.get("status") or ""),
        )
    return attempt


def require_live_attempt(
    conn: sqlite3.Connection,
    run: dict[str, Any],
    attempt_id: str,
    *,
    now_ms: int,
) -> dict[str, Any]:
    """公开的 active-attempt 闸门（:mod:`agent_run_messages` ack 复用同一判据）。"""
    return _require_live_attempt(conn, run, attempt_id, now_ms=now_ms)


def _child_append(conn: sqlite3.Connection, run_id: str, event_type: str, payload: dict[str, Any],
                  *, actor_uid: str, now_ms: int) -> dict[str, Any]:
    return store.append_event(
        conn, run_id, event_type, actor_uid=actor_uid, payload=payload,
        now_ms=int(now_ms), commit=False,
    )


def _context_event_payload(
    resolution: context_sel.ContextResolution, *, via: str
) -> dict[str, Any]:
    """``context.manifest_created`` 事件体（只放摘要事实，不放 ref 正文）。"""
    manifest = dict(resolution.manifest or {})
    refs = manifest.get("included_refs") or []
    return {
        "via": via,
        "mode": resolution.mode,
        "base_checkpoint_id": str(manifest.get("base_checkpoint_id") or ""),
        "cut_index": int(manifest.get("cut_index") or 0),
        "parent_run_id": str(manifest.get("parent_run_id") or ""),
        "digest": str(manifest.get("digest") or ""),
        "ref_count": len(refs) if isinstance(refs, list) else 0,
    }


def _require_context_valid(run: Mapping[str, Any]) -> None:
    """校验 run 上冻结的 manifest（被篡改 ⇒ ``context_manifest_tampered``）。"""
    try:
        context_sel.verify_run_manifest(run)
    except context_sel.ContextError as exc:
        _raise(exc.code, exc.message, **dict(exc.details or {}))


# ── 公开入口（全部在调用方事务内运行，不 commit）────────────────────────────


def _require_branch_for_run(
    conn: sqlite3.Connection,
    branch_id: str,
    viewer_uid: str,
    project_id: str | None,
) -> tuple[dict[str, Any], str | None]:
    """解析 run 要挂的分支（owner 隔离）；项目不一致 ⇒ 400，空项目继承分支项目。"""
    resolved_project = project_id
    branch = store.get_visible_branch(conn, branch_id, viewer_uid)
    if branch is None:
        _raise(
            CODE_AGENT_BRANCH_NOT_FOUND,
            f"branch={branch_id} 不存在或不可见",
            branch_id=branch_id,
        )
    branch_project = branch.get("project_id")
    if project_id and branch_project and str(project_id) != str(branch_project):
        _raise(
            CODE_INVALID_ARGUMENT,
            "branch_id 与 project_id 不一致",
            field="branch_id",
            reason="branch_project_mismatch",
            branch_id=branch_id,
        )
    if not resolved_project and branch_project:
        resolved_project = str(branch_project)
    return branch, resolved_project


def _enforce_claim_file_scope(conn: sqlite3.Connection, run: Mapping[str, Any]) -> None:
    """claim 时校验写 scope 冲突：重叠的活动分支 ⇒ 409 ``file_scope_conflict``。

    - 无 ``branch_id``（非工程 run）⇒ 不检查；
    - 只读角色（reviewer / merger / researcher）⇒ 不占写 scope（不检查也不阻塞）；
    - 空 scope = 独占整个项目（与任何活动分支重叠）；
    - ``merged`` / ``discarded`` 分支已释放 scope，不参与冲突。
    """
    branch_id = str(run.get("branch_id") or "").strip()
    if not branch_id:
        return
    if not workspace.run_occupies_write_scope(run.get("role")):
        return
    branch = store.get_branch(conn, branch_id)
    if branch is None:
        return
    conflicts = workspace.find_scope_conflicts(
        conn,
        project_id=str(branch.get("project_id") or ""),
        file_scope=branch.get("file_scope") or [],
        exclude_branch_id=branch_id,
    )
    if conflicts:
        _raise(
            CODE_FILE_SCOPE_CONFLICT,
            f"branch={branch_id} 的写 scope 与活动分支重叠",
            branch_id=branch_id,
            project_id=str(branch.get("project_id") or ""),
            file_scope=list(branch.get("file_scope") or []),
            conflicting_branch_ids=[item["branch_id"] for item in conflicts],
        )


def _enforce_claim_env(
    conn: sqlite3.Connection,
    run: Mapping[str, Any],
    *,
    now_ms: int,
    recipes_path: str | None = None,
) -> None:
    """claim / resume 前的 env 闸门（S2b3）：重算指纹 + env_state 判据。

    - 无 ``branch_id``（非工程 run）⇒ 不检查；
    - ``env_state`` 非 ``baseline`` / ``verified`` ⇒ 拒绝；
    - 重算指纹不一致 ⇒ 标 ``drift`` 并拒绝 ``env_drift``（在任何状态写之前）。
    """
    try:
        branch_env.ensure_claimable(
            conn,
            run,
            now_ms=int(now_ms),
            recipes_path=recipes_path,
        )
    except branch_env.EnvError as exc:
        _raise(exc.code, exc.message, **dict(exc.details or {}))


def create_run(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    project_id: str | None = None,
    parent_run_id: str | None = None,
    owner_profile: str = "",
    role: str = "executor",
    request_id: str = "",
    provider: str = "native",
    route_id: str = "",
    overrides: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
    branch_id: str = "",
    catalog: route_sel.RouteCatalog | None = None,
    viewer_owner_uid: str = "",
    now_ms: int,
    kind: str = "manual",
    trigger_kind: str = "manual",
    created_extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """创建 manual run（默认 ``kind=manual`` / ``trigger_kind=manual``），按 ``request_id`` 幂等。

    ``kind`` / ``trigger_kind`` 可参数化（默认仍是 ``manual`` —— 既有调用行为逐字不变）；
    subagent 生命周期入口 :func:`create_subagent_run` 复用本函数的事务 / route 解析 /
    context manifest，只把这两个值改成 ``subagent``。

    返回 ``{"run": <AgentRun>, "created": bool}``：重复 ``request_id`` ⇒ 返回同一 run
    且 ``created=False``（不再写新行、不再写事件）。父 run 必须存在且可见。

    S2a：在写库前做 route 解析（继承父 → 选 route → 合并 ad-hoc 覆盖 → 校验权限子集 /
    模型 allowlist → 冻结 ``route_snapshot_json``）；任何 route 拒绝码都在建 run 之前
    抛出（fail closed，不写半条 run）。``route_id`` / ``overrides`` 都为空且父无 route
    ⇒ 空解析（与 S1a 无 route run 行为一致）。

    S2b1：``context`` 在写库前解析为冻结的 context manifest（默认 ``spawn`` fresh，
    不复制父会话；``fork`` 只从父 run 的 verified checkpoint 前缀截取）；失败同样在
    建 run 之前抛出（不写半条 run）。manifest 一旦落库不可变（resume 复用原 manifest）。
    """
    require_provider(provider)
    uid = str(viewer_uid or "").strip()
    if not uid:
        _raise(CODE_INVALID_ARGUMENT, "owner_uid_required", field="owner_uid")
    req = str(request_id or "").strip()
    if req:
        existing = _find_by_request_id(conn, uid, req)
        if existing is not None:
            return {"run": existing, "created": False}
    parent_id = str(parent_run_id or "").strip() or None
    parent_run: dict[str, Any] | None = None
    if parent_id is not None:
        parent_run = _require_run(conn, parent_id, uid)
    # S2b2：可选 branch_id —— 分支必须存在且可见（owner 隔离）；项目可继承 / 必须一致。
    bid = str(branch_id or "").strip()
    branch: dict[str, Any] | None = None
    effective_project = str(project_id or "").strip() or None
    if bid:
        branch, effective_project = _require_branch_for_run(
            conn, bid, uid, effective_project
        )
    try:
        resolution = route_sel.resolve_route(
            catalog,
            viewer_uid=uid,
            viewer_owner_uid=str(viewer_owner_uid or "").strip(),
            parent_run=parent_run,
            owner_profile=str(owner_profile or "").strip(),
            route_id=route_id,
            overrides=overrides,
            now_ms=int(now_ms),
        )
    except route_sel.RouteError as exc:
        _raise(exc.code, exc.message, **dict(exc.details or {}))
    parent_checkpoints: list[dict[str, Any]] = []
    if parent_run is not None:
        parent_checkpoints = store.list_checkpoints(conn, str(parent_run["run_id"]))
    try:
        context_resolution = context_sel.resolve_context(
            context,
            parent_run=parent_run,
            parent_checkpoints=parent_checkpoints,
        )
    except context_sel.ContextError as exc:
        _raise(exc.code, exc.message, **dict(exc.details or {}))
    run_id = store.new_run_id(int(now_ms))
    if branch is not None:
        # 分支保存 current_run_id（CAS）；在插入 run 之前更新：失败时还没写 run 行。
        try:
            store.update_branch(
                conn,
                bid,
                expected_version=int(branch["version"]),
                current_run_id=run_id,
                now_ms=int(now_ms),
                commit=False,
            )
        except store.VersionConflict:
            _raise(
                CODE_INVALID_TRANSITION,
                "branch_version_conflict",
                branch_id=bid,
                reason="branch_version_conflict",
            )
    run = store.create_run(
        conn,
        run_id=run_id,
        kind=kind,
        trigger_kind=trigger_kind,
        parent_run_id=parent_id,
        owner_profile=str(owner_profile or "").strip(),
        owner_uid=uid,
        project_id=effective_project,
        role=str(role or "executor").strip() or "executor",
        branch_id=bid or None,
        route_id=resolution.route_id,
        route_kind=resolution.route_kind,
        route_snapshot=resolution.snapshot,
        overrides=resolution.overrides,
        llm_provider=resolution.llm_provider,
        llm_model=resolution.llm_model,
        context_mode=context_resolution.mode,
        context_manifest=context_resolution.manifest,
        created_by_uid=uid,
        request_id=req,
        now_ms=int(now_ms),
        commit=False,
    )
    _child_append(
        conn,
        run["run_id"],
        EVENT_RUN_CREATED,
        {
            "kind": run["kind"],
            "trigger_kind": run["trigger_kind"],
            "parent_run_id": parent_id,
            "root_run_id": run.get("root_run_id") or run["run_id"],
            "depth": int(run.get("depth") or 0),
            "project_id": run.get("project_id"),
            "request_id": req,
            "owner_uid": uid,
            "branch_id": bid or None,
            "route_id": resolution.route_id,
            "route_kind": resolution.route_kind,
            "llm_provider": resolution.llm_provider,
            "llm_model": resolution.llm_model,
            "context_mode": context_resolution.mode,
            "context_manifest_digest": context_resolution.manifest.get("digest", ""),
            # 调用方附加的**创建时请求事实**（如 subagent 的 request 块）；
            # 不能覆盖上面的核心字段。
            **{
                str(key): value
                for key, value in dict(created_extra or {}).items()
                if str(key)
                not in {
                    "kind",
                    "trigger_kind",
                    "parent_run_id",
                    "project_id",
                    "request_id",
                    "owner_uid",
                    "branch_id",
                    "route_id",
                    "route_kind",
                    "llm_provider",
                    "llm_model",
                    "context_mode",
                    "context_manifest_digest",
                }
            },
        },
        actor_uid=uid,
        now_ms=int(now_ms),
    )
    _child_append(
        conn,
        run["run_id"],
        EVENT_CONTEXT_MANIFEST_CREATED,
        _context_event_payload(context_resolution, via="create"),
        actor_uid=uid,
        now_ms=int(now_ms),
    )
    if branch is not None:
        _child_append(
            conn,
            run["run_id"],
            EVENT_BRANCH_LINKED,
            {
                "branch_id": bid,
                "project_id": branch.get("project_id"),
                "head_commit": branch.get("head_commit") or "",
                "base_snapshot_commit": branch.get("base_snapshot_commit") or "",
                "workspace_ref": branch.get("workspace_ref") or "",
                "file_scope": list(branch.get("file_scope") or []),
            },
            actor_uid=uid,
            now_ms=int(now_ms),
        )
    return {"run": run, "created": True}


# ══════════════════════════════════════════════════════════════════════════
# S3-d · subagent run 生命周期入口（#231-a：tool face + run 生命周期）
# ══════════════════════════════════════════════════════════════════════════
#
# Design: docs/design/agent-branches.md（子智能体 run / route / context 模型）
#
# 边界：本组入口**复用** :func:`create_run`（同一个 store 事务、同一个
# ``resolve_route``、同一个 ``resolve_context``），只额外做 subagent 专属的四道闸门
# （depth / 并发 / prompt / context_mode），且**全部在建 run 之前判完** —— 任何一道
# 不过都不留下 queued run（写全部 ``commit=False``，由调用方事务回滚）。
#
# 任务输入写 append-only ``run.prompt`` 事件（``{prompt, chars, context_mode}``，
# 上限 8000、超限**拒绝不截断**）；最终结果写 ``run.result``（``{summary, chars}``，
# 截断到 8000），供后续 worker 与父工具 ``wait`` / ``result`` 读取。
# 不新增表 / 列：表格结构与会话语义都不变，只多两种事件类型。
#
# 说明（#231-a 切片边界）：
#   - 首版只允许 ``reviewer`` / ``researcher``；``executor`` 报 ``route_unavailable``
#     （``details.reason='route_not_available'``），等 executor / worktree 切片打开。
#   - ``worktree_isolation`` / ``file_scope`` / ``project_id`` 只是**记录请求事实**
#     （进 ``run.created`` 的 ``request`` 块），本切片不建分支、不建 worktree。
#   - ``agent_runs`` 没有 ``parent_scene_id`` / ``root_scene_id`` 列（scene 属唤醒树
#     ``agent_wake_inbox`` 的字段，与 run 树不同源）⇒ 无可填之处，也不新增列；
#     深度与归属用 ``parent_run_id`` / ``root_run_id`` / ``depth`` 三列即可审计。

SUBAGENT_KIND = "subagent"
SUBAGENT_TRIGGER_KIND = "subagent"
#: 公共 route 名：只读 route（``reviewer`` / ``researcher``）+ ``executor``（#231-c 开放）。
SUBAGENT_ROUTE_EXECUTOR = "executor"
SUBAGENT_ROUTES: tuple[str, ...] = ("reviewer", "researcher", SUBAGENT_ROUTE_EXECUTOR)
#: 已知但**未开放**的公共 route 名 —— 明确报 ``route_unavailable``
#: （``details.reason = "route_not_available"``），而不是含糊的「未知 route」。
#: #231-c 起 ``executor`` 已开放 ⇒ 当前为空集（保留该常量与判定路径，供后续切片继续使用）。
SUBAGENT_ROUTES_PENDING: tuple[str, ...] = ()
#: 最大深度（根 run = 0）：子 run（depth=1）不能再派子 run。
SUBAGENT_MAX_DEPTH = 1
#: 同一父 run 下 ``queued + running + waiting`` 的子 run 上限；超限**不入队**。
SUBAGENT_MAX_ACTIVE_CHILDREN = 3
SUBAGENT_ACTIVE_STATUSES: tuple[str, ...] = ("queued", "running", "waiting")
#: 首版只开放 ``spawn``（fresh）—— ``fork`` 等 checkpoint 语义验证后再开。
SUBAGENT_CONTEXT_MODES: tuple[str, ...] = (context_sel.MODE_SPAWN,)
#: ``file_scope`` 请求形状上限（只做形状校验，建 worktree 属后续切片）。
SUBAGENT_FILE_SCOPE_MAX_ITEMS = 128


def _normalize_file_scope(file_scope: Any) -> list[str]:
    """``file_scope`` 请求形状校验 ⇒ 去重保序的路径列表（非法形状 fail closed）。"""
    if file_scope is None:
        return []
    if not isinstance(file_scope, (list, tuple)):
        _raise(CODE_INVALID_ARGUMENT, "file_scope_not_list", field="file_scope")
    out: list[str] = []
    for item in file_scope:
        if not isinstance(item, str) or not item.strip():
            _raise(CODE_INVALID_ARGUMENT, "file_scope_item_invalid", field="file_scope")
        path = item.strip()
        if path not in out:
            out.append(path)
    if len(out) > SUBAGENT_FILE_SCOPE_MAX_ITEMS:
        _raise(
            CODE_INVALID_ARGUMENT,
            f"file_scope_too_long:{len(out)}",
            field="file_scope",
            limit=SUBAGENT_FILE_SCOPE_MAX_ITEMS,
        )
    return out


def active_child_count(conn: sqlite3.Connection, parent_run_id: str) -> int:
    """同一父 run 下 ``queued / running / waiting`` 的子 run 数（并发闸门的判据）。"""
    if not guard.has_table(conn, "agent_runs"):
        return 0
    marks = ", ".join("?" for _ in SUBAGENT_ACTIVE_STATUSES)
    row = conn.execute(
        f"SELECT COUNT(*) AS n FROM agent_runs WHERE parent_run_id = ? AND status IN ({marks})",
        (str(parent_run_id), *SUBAGENT_ACTIVE_STATUSES),
    ).fetchone()
    return int(row["n"] if row is not None else 0)


def create_subagent_run(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    parent_run_id: str,
    route_name: str,
    prompt: str,
    context_mode: str = "spawn",
    owner_profile: str = "",
    project_id: str | None = None,
    file_scope: Sequence[str] | None = None,
    worktree_isolation: bool = False,
    viewer_owner_uid: str = "",
    catalog: route_sel.RouteCatalog | None = None,
    request_id: str = "",
    now_ms: int,
) -> dict[str, Any]:
    """创建一条 subagent 子 run（``kind=subagent`` / ``trigger_kind=subagent``）。

    复用 :func:`create_run` 的事务 / route 解析 / context manifest；前置四道闸门：

    1. **父 run** 必须存在且可见，且未到终态（终态父 run 不可再派子 run）。
    2. **depth**：父 run 的 ``depth >= SUBAGENT_MAX_DEPTH`` ⇒ ``subagent_depth_exceeded``
       （子 run 不能再派子 run；工具侧不可见 + 这里服务端校验双保险）。
    3. **并发**：同一父 run 下活跃子 run 已有 ``>= 3`` 个 ⇒ ``subagent_concurrency_limit``，
       **不入队**（不建 run 行）。
    4. **prompt / context_mode**：prompt 非空且 ≤ 8000 字符（超限拒绝不截断）；
       ``context_mode`` 首版只接受 ``spawn``（``fork`` ⇒
       ``subagent_context_mode_unsupported``）。

    route 只接受**公共名字**（``reviewer`` / ``researcher``）；``executor`` 报
    ``route_unavailable``（首版未开放），其它名字报 ``route_not_found``。不接受
    provider / model / permissions 覆盖（``overrides`` 恒为空）。

    返回 ``{"run": <AgentRun>, "created": True}``（事件：``run.created`` +
    ``context.manifest_created`` + ``run.prompt``）。
    """
    uid = str(viewer_uid or "").strip()
    if not uid:
        _raise(CODE_INVALID_ARGUMENT, "owner_uid_required", field="owner_uid")
    stamp = int(now_ms)
    parent_id = str(parent_run_id or "").strip()
    if not parent_id:
        _raise(CODE_INVALID_ARGUMENT, "parent_run_id_required", field="parent_run_id")
    parent_run = _require_run(conn, parent_id, uid)
    parent_status = str(parent_run.get("status") or "")
    if parent_status in RUN_TERMINAL_STATUSES:
        _raise(
            CODE_INVALID_TRANSITION,
            f"父 run={parent_id} 已终态（{parent_status}），不可再派子 run",
            reason="parent_run_not_active",
            parent_run_id=parent_id,
            parent_status=parent_status,
        )
    depth = int(parent_run.get("depth") or 0)
    if depth >= SUBAGENT_MAX_DEPTH:
        _raise(
            CODE_SUBAGENT_DEPTH_EXCEEDED,
            f"父 run depth={depth} 已达上限 {SUBAGENT_MAX_DEPTH}（子 run 不能再派子 run）",
            parent_run_id=parent_id,
            depth=depth,
            max_depth=SUBAGENT_MAX_DEPTH,
        )
    active_children = active_child_count(conn, parent_id)
    if active_children >= SUBAGENT_MAX_ACTIVE_CHILDREN:
        _raise(
            CODE_SUBAGENT_CONCURRENCY_LIMIT,
            f"父 run 下活跃子 run 已有 {active_children} 个（上限 {SUBAGENT_MAX_ACTIVE_CHILDREN}）",
            parent_run_id=parent_id,
            active_children=active_children,
            limit=SUBAGENT_MAX_ACTIVE_CHILDREN,
        )
    if not isinstance(prompt, str) or not prompt.strip():
        _raise(CODE_SUBAGENT_PROMPT_REQUIRED, "prompt_required", field="prompt")
    if len(prompt) > MAX_RUN_PROMPT_CHARS:
        _raise(
            CODE_SUBAGENT_PROMPT_TOO_LONG,
            f"prompt 长度 {len(prompt)} 超过上限 {MAX_RUN_PROMPT_CHARS}",
            field="prompt",
            chars=len(prompt),
            limit=MAX_RUN_PROMPT_CHARS,
        )
    mode = str(context_mode or "").strip() or context_sel.MODE_SPAWN
    if mode not in SUBAGENT_CONTEXT_MODES:
        if mode == context_sel.MODE_FORK:
            _raise(
                CODE_SUBAGENT_CONTEXT_MODE_UNSUPPORTED,
                "context_mode=fork 在首版不支持（只开放 spawn）",
                field="context_mode",
                context_mode=mode,
                allowed=list(SUBAGENT_CONTEXT_MODES),
            )
        _raise(
            CODE_INVALID_ARGUMENT,
            f"context_mode_invalid:{mode}",
            field="context_mode",
            allowed=list(SUBAGENT_CONTEXT_MODES),
        )
    if not isinstance(worktree_isolation, bool):
        _raise(CODE_INVALID_ARGUMENT, "worktree_isolation_not_bool", field="worktree_isolation")
    scope = _normalize_file_scope(file_scope)
    route = str(route_name or "").strip()
    if not route:
        _raise(CODE_INVALID_ARGUMENT, "route_required", field="route")
    if route in SUBAGENT_ROUTES_PENDING:
        _raise(
            CODE_ROUTE_UNAVAILABLE,
            f"route={route} 对 subagent 尚未开放（当前开放：{' / '.join(SUBAGENT_ROUTES)}）",
            field="route",
            route=route,
            reason="route_not_available",
            allowed=list(SUBAGENT_ROUTES),
        )
    if route not in SUBAGENT_ROUTES:
        _raise(
            CODE_ROUTE_NOT_FOUND,
            f"未知 subagent route：{route}",
            field="route",
            route=route,
            allowed=list(SUBAGENT_ROUTES),
        )
    effective_project = str(project_id or "").strip() or str(parent_run.get("project_id") or "").strip() or None
    effective_profile = str(owner_profile or "").strip() or str(parent_run.get("owner_profile") or "").strip()
    # #231-c · worktree 开关：只对 executor 生效；只读 route 忽略该参数（不创建分支）。
    branch_id = ""
    if worktree_isolation and route == SUBAGENT_ROUTE_EXECUTOR:
        if not effective_project:
            _raise(
                CODE_SUBAGENT_WORKTREE_PROJECT_REQUIRED,
                "worktree_isolation=true 需要项目（父 run 未绑定项目，spawn 也没传 project_id）",
                field="project_id",
                reason="worktree_project_required",
                parent_run_id=parent_id,
            )
        branch = _create_subagent_worktree(
            conn,
            viewer_uid=uid,
            parent_run_id=parent_id,
            project_id=str(effective_project),
            file_scope=scope,
            now_ms=stamp,
        )
        branch_id = str(branch.get("branch_id") or "")
    context: dict[str, Any] = {"mode": mode}
    try:
        outcome = create_run(
            conn,
            viewer_uid=uid,
            viewer_owner_uid=str(viewer_owner_uid or "").strip(),
            project_id=effective_project,
            parent_run_id=parent_id,
            owner_profile=effective_profile,
            role=route,
            request_id=str(request_id or "").strip(),
            route_id=f"builtin:{route}",
            overrides=None,
            context=context,
            branch_id=branch_id,
            catalog=catalog,
            now_ms=stamp,
            kind=SUBAGENT_KIND,
            trigger_kind=SUBAGENT_TRIGGER_KIND,
            created_extra={
                # #231-a：请求事实（#231-c 的 executor / worktree 切片读这里，不另建表列）
                "request": {
                    "worktree_isolation": bool(worktree_isolation),
                    "file_scope": list(scope),
                    "project_id": effective_project,
                }
            },
        )
    except BaseException:
        # 分支已建但 run 没建成 ⇒ best-effort 清理 worktree，不留孤儿
        # （分支行随调用方事务回滚；worktree 是磁盘上的东西，必须自己收）。
        if branch_id:
            _cleanup_orphan_worktree(conn, branch_id=branch_id)
        raise
    run = outcome["run"]
    _child_append(
        conn,
        run["run_id"],
        EVENT_RUN_PROMPT,
        {"prompt": prompt, "chars": len(prompt), "context_mode": mode},
        actor_uid=uid,
        now_ms=stamp,
    )
    return {"run": run, "created": True}


def _create_subagent_worktree(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    parent_run_id: str,
    project_id: str,
    file_scope: Sequence[str] | None,
    now_ms: int,
) -> dict[str, Any]:
    """为 ``worktree_isolation=true`` 的子 run 建独立分支 + worktree。

    复用 :func:`shepherd.flow.agent_branch_lifecycle.create_branch`（快照 / file_scope
    归一化 / worktree 创建 / env 指纹 / ``branch.created`` 事件全部同一实现）。
    **fail closed**：任何 :class:`BranchError`（不是 Git 仓库 / Git 不支持 worktree /
    管理型项目 / file_scope 非法 / 快照失败 …）一律折成稳定错误码
    :data:`CODE_WORKTREE_CREATE_FAILED`（``details.reason`` 带原始归因码），
    **绝不**静默降级到共享工作区。
    """
    from . import agent_branch_lifecycle as branch_lifecycle

    try:
        return branch_lifecycle.create_branch(
            conn,
            viewer_uid=viewer_uid,
            project_id=project_id,
            file_scope=list(file_scope or []) or None,
            created_by_run_id=parent_run_id,
            now_ms=int(now_ms),
        )
    except branch_lifecycle.BranchError as exc:
        _raise(
            CODE_WORKTREE_CREATE_FAILED,
            f"worktree 创建失败（{exc.code}）：{exc.message}",
            reason=str(exc.code or ""),
            cause_code=str(exc.code or ""),
            project_id=project_id,
        )


def _cleanup_orphan_worktree(conn: sqlite3.Connection, *, branch_id: str) -> None:
    """best-effort 清理「分支已建、run 没建成」留下的 worktree（失败只记日志）。

    DB 里的分支行由调用方事务回滚带走；这里是磁盘侧的收尾：``worktree remove`` +
    删 git 分支 + ``worktree prune``（复用 :func:`agent_branch_workspace.remove_worktree`）。
    """
    bid = str(branch_id or "").strip()
    if not bid:
        return
    try:
        branch = store.get_branch(conn, bid)
        if not branch:
            return
        workspace_ref = str(branch.get("workspace_ref") or "").strip()
        project_id = str(branch.get("project_id") or "").strip()
        if not workspace_ref or not project_id:
            return
        repo_root = workspace.git_repo_root(
            workspace.resolve_project_repo(conn, project_id)
        )
        workspace.remove_worktree(repo_root, workspace_ref, branch_id=bid)
    except Exception:  # noqa: BLE001 - best-effort：清理失败不得掩盖原始错误
        logger.warning(
            "subagent worktree cleanup failed for branch=%s", bid, exc_info=True
        )


def record_run_prompt(
    conn: sqlite3.Connection,
    run_id: str,
    prompt: str,
    *,
    context_mode: str = "spawn",
    actor_uid: str = "",
    now_ms: int,
) -> dict[str, Any]:
    """追加 ``run.prompt`` 事件（任务输入；上限 :data:`MAX_RUN_PROMPT_CHARS`，超限拒绝）。"""
    if not isinstance(prompt, str) or not prompt.strip():
        _raise(CODE_SUBAGENT_PROMPT_REQUIRED, "prompt_required", field="prompt")
    if len(prompt) > MAX_RUN_PROMPT_CHARS:
        _raise(
            CODE_SUBAGENT_PROMPT_TOO_LONG,
            f"prompt 长度 {len(prompt)} 超过上限 {MAX_RUN_PROMPT_CHARS}",
            field="prompt",
            chars=len(prompt),
            limit=MAX_RUN_PROMPT_CHARS,
        )
    return store.append_event(
        conn,
        str(run_id),
        EVENT_RUN_PROMPT,
        actor_uid=str(actor_uid or ""),
        payload={
            "prompt": prompt,
            "chars": len(prompt),
            "context_mode": str(context_mode or context_sel.MODE_SPAWN),
        },
        now_ms=int(now_ms),
        commit=False,
    )


def read_run_prompt(conn: sqlite3.Connection, run_id: str) -> dict[str, Any] | None:
    """最新的 ``run.prompt`` 事件 payload（无 ⇒ ``None``）。"""
    return _latest_run_event(conn, run_id, EVENT_RUN_PROMPT)


def record_run_result(
    conn: sqlite3.Connection,
    run_id: str,
    summary: str,
    *,
    actor_uid: str = "",
    now_ms: int,
) -> dict[str, Any]:
    """追加 ``run.result`` 事件（最终回答摘要；截断到 :data:`MAX_RUN_RESULT_CHARS`）。

    只存最终回答的摘要文本：不存完整对话、不存 CoT、不存工具原始输出。
    """
    text = str(summary if summary is not None else "")
    if len(text) > MAX_RUN_RESULT_CHARS:
        text = text[:MAX_RUN_RESULT_CHARS]
    return store.append_event(
        conn,
        str(run_id),
        EVENT_RUN_RESULT,
        actor_uid=str(actor_uid or ""),
        payload={"summary": text, "chars": len(text)},
        now_ms=int(now_ms),
        commit=False,
    )


def read_run_result(conn: sqlite3.Connection, run_id: str) -> dict[str, Any] | None:
    """最新的 ``run.result`` 事件 payload（无 ⇒ ``None``）。"""
    return _latest_run_event(conn, run_id, EVENT_RUN_RESULT)


def record_run_branch_outcome(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    branch_id: str,
    outcome: str,
    head_commit: str = "",
    dirty: bool = False,
    actor_uid: str = "",
    now_ms: int,
) -> dict[str, Any]:
    """追加 ``run.branch_outcome`` 事件（#231-c · worktree run 成功后的分支处置）。

    ``outcome``：``kept``（有改动，分支留给父 agent / 其它任务 review + merge）/
    ``reclaimed``（无新 commit 且工作树干净 ⇒ worktree 已回收、分支置 discarded）。
    不自动合并 —— 本事件只是把处置结果记成可审计的事实。
    """
    return store.append_event(
        conn,
        str(run_id),
        EVENT_RUN_BRANCH_OUTCOME,
        actor_uid=str(actor_uid or ""),
        payload={
            "branch_id": str(branch_id or ""),
            "outcome": str(outcome or ""),
            "head_commit": str(head_commit or ""),
            "dirty": bool(dirty),
        },
        now_ms=int(now_ms),
        commit=False,
    )


def read_run_branch_outcome(conn: sqlite3.Connection, run_id: str) -> dict[str, Any] | None:
    """最新的 ``run.branch_outcome`` 事件 payload（无 ⇒ ``None``）。"""
    return _latest_run_event(conn, run_id, EVENT_RUN_BRANCH_OUTCOME)


def _latest_run_event(
    conn: sqlite3.Connection, run_id: str, event_type: str
) -> dict[str, Any] | None:
    """某 run 上某类事件的最新一条 payload（按 ``seq`` 倒序取 1）。"""
    if not guard.has_table(conn, "agent_events"):
        return None
    row = conn.execute(
        "SELECT payload_json FROM agent_events WHERE run_id = ? AND event_type = ?"
        " ORDER BY seq DESC LIMIT 1",
        (str(run_id), str(event_type)),
    ).fetchone()
    if row is None:
        return None
    raw = row["payload_json"] if hasattr(row, "keys") else row[0]
    try:
        payload = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def preview_run(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    parent_run_id: str | None = None,
    owner_profile: str = "",
    route_id: str = "",
    overrides: Mapping[str, Any] | None = None,
    catalog: route_sel.RouteCatalog | None = None,
    viewer_owner_uid: str = "",
    now_ms: int,
) -> dict[str, Any]:
    """``preview`` —— 只解析不落库（**零写入**：不建 run、不写事件、不改任何行）。

    与 :func:`create_run` 共用同一个 :func:`agent_run_routes.resolve_route` 判据，
    所以「预览通过」⇔「按同样入参创建也会通过」。父 run 必须可见（否则同
    ``agent_run_not_found``）。
    """
    parent_id = str(parent_run_id or "").strip() or None
    parent_run: dict[str, Any] | None = None
    if parent_id is not None:
        parent_run = _require_run(conn, parent_id, viewer_uid)
    try:
        resolution = route_sel.resolve_route(
            catalog,
            viewer_uid=str(viewer_uid or "").strip(),
            viewer_owner_uid=str(viewer_owner_uid or "").strip(),
            parent_run=parent_run,
            owner_profile=str(owner_profile or "").strip(),
            route_id=route_id,
            overrides=overrides,
            now_ms=int(now_ms),
        )
    except route_sel.RouteError as exc:
        _raise(exc.code, exc.message, **dict(exc.details or {}))
    return resolution.to_preview()


def preview_context(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    parent_run_id: str | None = None,
    context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """``POST /v1/agent-runs/context-manifest:preview`` —— 只解析不落库（零写入）。

    与 ``create_run`` / ``attach_context`` 共用同一个 :func:`agent_run_context.resolve_context`
    判据：「预览通过」⇔「同入参创建 / attach 也会通过」。父 run 必须可见（否则同
    ``agent_run_not_found``；owner 隔离）。不写 run / 事件 / 幂等账本。
    """
    pid = str(parent_run_id or "").strip() or None
    parent_run: dict[str, Any] | None = None
    checkpoints: list[dict[str, Any]] = []
    if pid is not None:
        parent_run = _require_run(conn, pid, viewer_uid)
        checkpoints = store.list_checkpoints(conn, str(parent_run["run_id"]))
    try:
        resolution = context_sel.resolve_context(
            context,
            parent_run=parent_run,
            parent_checkpoints=checkpoints,
        )
    except context_sel.ContextError as exc:
        _raise(exc.code, exc.message, **dict(exc.details or {}))
    return resolution.to_preview()


def attach_context(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    run_id: str,
    context: Mapping[str, Any] | None = None,
    now_ms: int,
) -> dict[str, Any]:
    """把 context manifest 附着到一条尚无 manifest 的 run（**write-once**）。

    - 已有 ``context_mode`` / manifest ⇒ :data:`CODE_CONTEXT_MANIFEST_IMMUTABLE`（写入后不可变）；
    - 解析与 create 共用同一 :func:`resolve_context`（fork 用 run 自己的 ``parent_run_id``）；
    - 写 ``context_mode`` / ``context_manifest_json`` + ``context.manifest_created`` 事件。
    """
    stamp = int(now_ms)
    run = _require_run(conn, run_id, viewer_uid)
    run_id_s = str(run["run_id"])
    existing_mode = str(run.get("context_mode") or "")
    existing_manifest = run.get("context_manifest") or {}
    if existing_mode or existing_manifest:
        _raise(
            CODE_CONTEXT_MANIFEST_IMMUTABLE,
            f"run={run_id_s} 已有 context manifest，不可再次写入",
            run_id=run_id_s,
            context_mode=existing_mode,
            digest=str(existing_manifest.get("digest") or "") if isinstance(existing_manifest, Mapping) else "",
        )
    parent_id = str(run.get("parent_run_id") or "").strip() or None
    parent_run: dict[str, Any] | None = None
    checkpoints: list[dict[str, Any]] = []
    if parent_id is not None:
        parent_run = _require_run(conn, parent_id, viewer_uid)
        checkpoints = store.list_checkpoints(conn, str(parent_run["run_id"]))
    try:
        resolution = context_sel.resolve_context(
            context,
            parent_run=parent_run,
            parent_checkpoints=checkpoints,
        )
    except context_sel.ContextError as exc:
        _raise(exc.code, exc.message, **dict(exc.details or {}))
    run_after = store.update_run(
        conn,
        run_id_s,
        expected_version=int(run["version"]),
        context_mode=resolution.mode,
        context_manifest=resolution.manifest,
        commit=False,
    )
    _child_append(
        conn,
        run_id_s,
        EVENT_CONTEXT_MANIFEST_CREATED,
        _context_event_payload(resolution, via="attach"),
        actor_uid=str(viewer_uid),
        now_ms=stamp,
    )
    return {"run": run_after, "context_mode": resolution.mode, "context_manifest": resolution.manifest}


def claim_run(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    run_id: str,
    worker_id: str,
    provider: str = "native",
    now_ms: int,
    recipes_path: str | None = None,
) -> dict[str, Any]:
    """worker 领取 run：CAS + 唯一 active attempt，只允许一个 worker 成功。

    - provider capability 闸门在任何状态变更之前（fail closed）；
    - 租约已过期的 active attempt 先惰性收尾（``stale`` + run ``interrupted``），
      随后本次 claim 按 ``reclaim`` 建新 attempt（``attempt_no`` 递增）；
    - 已被别人持有（``running`` / active attempt）⇒ :data:`CODE_ALREADY_CLAIMED`；
      终态 ⇒ :data:`CODE_ALREADY_TERMINAL`；``waiting`` ⇒ ``invalid_transition``（resume 属 S1b）。
    """
    require_provider(provider)
    worker = str(worker_id or "").strip()
    if not worker:
        _raise(CODE_INVALID_ARGUMENT, "worker_id_required", field="worker_id")
    stamp = int(now_ms)
    run = _require_run(conn, run_id, viewer_uid)
    if str(run.get("status") or "") in RUN_TERMINAL_STATUSES:
        _raise(
            CODE_ALREADY_TERMINAL,
            f"run={run['run_id']} 已终态（{run.get('status')}）",
            run_id=run["run_id"],
            status=str(run.get("status") or ""),
        )
    # S2b2：写角色的 run 在 claim 时判 file_scope 冲突（重叠活动分支 ⇒ file_scope_conflict）；
    # 在任何状态写之前拒绝（不建 attempt、不改 run）。
    _enforce_claim_file_scope(conn, run)
    # S2b3：claim 前重算 env 指纹 + env_state 判据（drift / pending / failed ⇒ 拒绝）。
    _enforce_claim_env(conn, run, now_ms=stamp, recipes_path=recipes_path)
    expired = _expire_if_due(conn, run, now_ms=stamp)
    if expired is not None:
        run = expired
    previous = str(run.get("status") or "")
    if previous == "running":
        _raise(
            CODE_ALREADY_CLAIMED,
            f"run={run['run_id']} 已被领取",
            run_id=run["run_id"],
            active_attempt_id=run.get("active_attempt_id"),
            status=previous,
        )
    if previous not in RUN_CLAIMABLE_STATUSES:
        _raise(
            CODE_INVALID_TRANSITION,
            f"run={run['run_id']} 状态 {previous} 不可 claim",
            run_id=run["run_id"],
            previous_status=previous,
            status="running",
        )
    if previous == "interrupted" and run.get("paused_at_ms") is not None:
        # 暂停边界后必须走 resume（从 verified checkpoint 起 resume attempt），
        # 不能拿 claim 绕过 checkpoint / effect 闸门。
        _raise(
            CODE_INVALID_TRANSITION,
            f"run={run['run_id']} 已暂停，请用 resume",
            run_id=run["run_id"],
            previous_status=previous,
            status="running",
            reason="paused_use_resume",
        )
    trigger = "start" if previous == "queued" else "reclaim"
    lease_expires = stamp + LEASE_MS
    attempt_id = store.new_attempt_id(stamp)
    conn.execute("SAVEPOINT agent_run_claim")
    try:
        run_after = store.update_run(
            conn,
            run["run_id"],
            expected_version=int(run["version"]),
            status="running",
            active_attempt_id=attempt_id,
            started_at_ms=(int(run["started_at_ms"]) if run.get("started_at_ms") is not None else stamp),
            last_heartbeat_at_ms=stamp,
            waiting_reason="",
            error_code="",
            error_summary="",
            commit=False,
        )
        attempt = store.create_attempt(
            conn,
            run["run_id"],
            attempt_id=attempt_id,
            status="active",
            trigger_kind=trigger,
            worker_id=worker,
            lease_expires_at_ms=lease_expires,
            heartbeat_at_ms=stamp,
            started_at_ms=stamp,
            commit=False,
        )
        _child_append(
            conn,
            run["run_id"],
            EVENT_RUN_CLAIMED,
            {
                "previous_status": previous,
                "status": "running",
                "attempt_id": attempt_id,
                "attempt_no": attempt["attempt_no"],
                "trigger_kind": trigger,
                "worker_id": worker,
                "lease_expires_at_ms": lease_expires,
                # S2a：每次 attempt 记录**实际模型**（冻结快照投影，不重新解析）。
                "route_id": str(run.get("route_id") or ""),
                "llm_provider": str(run.get("llm_provider") or ""),
                "llm_model": str(run.get("llm_model") or ""),
            },
            actor_uid=str(viewer_uid),
            now_ms=stamp,
        )
    except (store.VersionConflict, sqlite3.IntegrityError) as exc:
        conn.execute("ROLLBACK TO SAVEPOINT agent_run_claim")
        conn.execute("RELEASE SAVEPOINT agent_run_claim")
        _raise(
            CODE_ALREADY_CLAIMED,
            f"run={run['run_id']} 已被领取（CAS / 唯一 active 约束）",
            run_id=run["run_id"],
            reason=type(exc).__name__,
        )
    conn.execute("RELEASE SAVEPOINT agent_run_claim")
    # S2c1：父崩溃恢复（reclaim / 首次启动）时补齐子 run 缺失的 wake 行，并消费本 run 的收件箱。
    wake_inbox.backfill_for_parent(conn, run["run_id"], now_ms=stamp, commit=False)
    wake_inbox.mark_consumed(conn, run["run_id"], now_ms=stamp, commit=False)
    return {"run": run_after, "attempt": attempt}


def heartbeat_run(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    run_id: str,
    attempt_id: str,
    now_ms: int,
) -> dict[str, Any]:
    """worker 报活 + 续租：attempt 必须仍是当前 active 且未过期。

    续租 = ``attempt.lease_expires_at_ms = now + 90s``（心跳周期 30s，设计 §18.2）。
    心跳不是状态迁移，不写 ``agent_events``（``attempt.heartbeat_at_ms`` 与
    ``run.last_heartbeat_at_ms`` 已是事实）。
    """
    stamp = int(now_ms)
    run = _require_run(conn, run_id, viewer_uid)
    attempt = _require_live_attempt(conn, run, attempt_id, now_ms=stamp)
    lease_expires = stamp + LEASE_MS
    attempt_after = store.update_attempt(
        conn,
        str(attempt["attempt_id"]),
        expected_status="active",
        heartbeat_at_ms=stamp,
        lease_expires_at_ms=lease_expires,
        commit=False,
    )
    run_after = store.update_run(
        conn,
        run["run_id"],
        expected_version=int(run["version"]),
        last_heartbeat_at_ms=stamp,
        commit=False,
    )
    return {
        "run": run_after,
        "attempt": attempt_after,
        "server_time_ms": stamp,
        "lease_expires_at_ms": lease_expires,
    }


def finish_attempt(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    run_id: str,
    attempt_id: str,
    status: str,
    waiting_reason: str = "",
    error_code: str = "",
    error_summary: str = "",
    now_ms: int,
) -> dict[str, Any]:
    """worker 写本次 attempt 的结果：``succeeded`` / ``failed`` / ``interrupted`` / ``waiting``。

    旧 attempt（非 active / 租约过期 / 非当前 active）一律 ``stale_attempt`` ——
    终态不可被覆盖。``waiting`` 必须带 ``waiting_reason``（``needs_input`` /
    ``approval`` / ``budget_exhausted``）；其 attempt 收尾记 ``interrupted``。
    """
    target = str(status or "").strip()
    if target not in FINISH_STATUSES:
        _raise(
            CODE_INVALID_ARGUMENT,
            f"invalid_status:{target}",
            field="status",
            allowed=list(FINISH_STATUSES),
        )
    reason = str(waiting_reason or "").strip()
    if target == "waiting":
        if reason not in WAITING_REASONS_REQUIRED:
            _raise(
                CODE_INVALID_ARGUMENT,
                "waiting_reason_required",
                field="waiting_reason",
                allowed=list(WAITING_REASONS_REQUIRED),
            )
    else:
        reason = ""
    code = str(error_code or "").strip()
    summary = str(error_summary or "").strip()
    stamp = int(now_ms)
    run = _require_run(conn, run_id, viewer_uid)
    attempt = _require_live_attempt(conn, run, attempt_id, now_ms=stamp)
    if target in ("succeeded", "failed") and has_unknown_effect(conn, run["run_id"]):
        # unknown effect 必须先显式 reconcile 才能完成（设计 §18.2）。
        _raise(
            CODE_UNKNOWN_EFFECT,
            f"run={run['run_id']} 存在 unknown effect，需先 reconcile",
            run_id=run["run_id"],
            reason="unknown_effect",
        )
    attempt_id_s = str(attempt["attempt_id"])
    attempt_status = ATTEMPT_FINISH_STATUS[target]
    terminal = target in RUN_TERMINAL_STATUSES
    attempt_after = store.update_attempt(
        conn,
        attempt_id_s,
        expected_status="active",
        status=attempt_status,
        ended_at_ms=stamp,
        error_code=code if target == "failed" else "",
        error_summary=summary if target == "failed" else "",
        commit=False,
    )
    run_after = store.update_run(
        conn,
        run["run_id"],
        expected_version=int(run["version"]),
        status=target,
        active_attempt_id=None,
        waiting_reason=reason if target == "waiting" else "",
        error_code=code if target == "failed" else "",
        error_summary=summary if target == "failed" else "",
        ended_at_ms=stamp if terminal else None,
        last_heartbeat_at_ms=stamp,
        commit=False,
    )
    payload: dict[str, Any] = {
        "previous_status": "running",
        "status": target,
        "attempt_id": attempt_id_s,
        "attempt_no": attempt.get("attempt_no"),
        "attempt_status": attempt_status,
    }
    if target == "waiting":
        payload["waiting_reason"] = reason
    if target == "failed":
        payload["error_code"] = code
    event = _child_append(
        conn,
        run["run_id"],
        f"run.{target}",
        payload,
        actor_uid=str(viewer_uid),
        now_ms=stamp,
    )
    # S2c1：子 run 到终态或可操作 waiting ⇒ 投递父 run wake inbox（去重；不级联）。
    if wake_inbox.is_wake_state(target, reason):
        wake_inbox.deliver_for_run(
            conn,
            run_after,
            event_id=str(event.get("event_id") or ""),
            kind=f"run.{target}",
            payload=payload,
            now_ms=stamp,
            commit=False,
        )
    return {"run": run_after, "attempt": attempt_after}


def cancel_run(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    run_id: str,
    cascade: bool = True,
    reason: str = "",
    now_ms: int,
) -> dict[str, Any]:
    """取消 run（默认级联 ``parent_run_id`` 子树）；终态不可再改，取消可审计。

    返回 ``{"run_id", "status", "cancelled_run_ids", "unchanged_run_ids"}``：
    ``cancelled_run_ids`` 是本次被取消的 run（含根），``unchanged_run_ids`` 是
    已在终态的 run（只追加 ``run.cancel_ignored`` 事件，状态 / version 不变）。
    """
    stamp = int(now_ms)
    note = str(reason or "").strip()
    root = _require_run(conn, run_id, viewer_uid)
    root_id = str(root["run_id"])
    targets: list[str] = [root_id]
    if cascade:
        targets.extend(_descendant_run_ids(conn, root_id))
    cancelled: list[str] = []
    unchanged: list[str] = []
    for rid in targets:
        run = store.get_run(conn, rid)
        if run is None:  # pragma: no cover - 子树刚查出，防御性跳过
            continue
        status = str(run.get("status") or "")
        if status in RUN_TERMINAL_STATUSES:
            _child_append(
                conn,
                rid,
                EVENT_RUN_CANCEL_IGNORED,
                {
                    "status": status,
                    "reason": "already_terminal",
                    "cascade": bool(cascade),
                    "note": note,
                },
                actor_uid=str(viewer_uid),
                now_ms=stamp,
            )
            unchanged.append(rid)
            continue
        active = store.get_active_attempt(conn, rid)
        active_id = str(active["attempt_id"]) if active is not None else None
        if active is not None:
            try:
                store.update_attempt(
                    conn,
                    str(active["attempt_id"]),
                    expected_status="active",
                    status="cancelled",
                    ended_at_ms=stamp,
                    error_code="cancelled",
                    error_summary=note or "cancelled",
                    commit=False,
                )
            except store.VersionConflict:  # pragma: no cover - 同事务内刚读到 active
                pass
        store.update_run(
            conn,
            rid,
            expected_version=int(run["version"]),
            status="cancelled",
            active_attempt_id=None,
            cancel_requested_at_ms=stamp,
            ended_at_ms=stamp,
            waiting_reason="",
            error_code="cancelled",
            error_summary=note or "cancelled",
            commit=False,
        )
        event = _child_append(
            conn,
            rid,
            EVENT_RUN_CANCELLED,
            {
                "previous_status": status,
                "status": "cancelled",
                "cascade": bool(cascade),
                "reason": note,
                "attempt_id": active_id,
                "parent_run_id": run.get("parent_run_id"),
            },
            actor_uid=str(viewer_uid),
            now_ms=stamp,
        )
        # S2c1：被取消的子 run 也到终态 ⇒ 投递父 run wake inbox（去重）。
        if str(run.get("parent_run_id") or "").strip():
            wake_inbox.deliver_for_run(
                conn,
                run,
                event_id=str(event.get("event_id") or ""),
                kind=EVENT_RUN_CANCELLED,
                payload={
                    "previous_status": status,
                    "status": "cancelled",
                    "cascade": bool(cascade),
                    "reason": note,
                    "parent_run_id": run.get("parent_run_id"),
                },
                now_ms=stamp,
                commit=False,
            )
        cancelled.append(rid)
    current = store.get_run(conn, root_id) or root
    return {
        "run_id": root_id,
        "status": str(current.get("status") or ""),
        "cancelled_run_ids": cancelled,
        "unchanged_run_ids": unchanged,
    }


# ══════════════════════════════════════════════════════════════════════════
# S3-b · cron run 生命周期入口（内部调用；不经过 API 权限 / 路由 / 分支 / 验收）
# ══════════════════════════════════════════════════════════════════════════
#
# Design: docs/design/scheduling.md（cron 执行 ↔ agent_runs 运行身份）
#
# 边界：cron 执行的服务主体是 ``cron:<job_id>``（不是某个用户 UID），所以这里不
# 复用 :func:`create_run` 的 route / context / 分支逻辑 —— 那套是 manual run 的
# 控制面入口。cron run 的字段映射是固定的（设计 §二）：
#
#   kind='cron' · trigger_kind='scheduled'|'manual' · source_job_id=job_id ·
#   owner_uid=created_by_uid='cron:<job_id>' · role='executor' · branch_id=NULL ·
#   acceptance_state='not_required' · mode='live' · project_id=NULL
#
# 所有写仍然 ``commit=False``（调用方事务边界）；失败用 :class:`LifecycleError`
# 抛出，不在写中途落半条 run。

#: cron run 的 ``trigger_kind`` 取值（与 ``agent_runs`` CHECK 同真源；cron 侧只这两种）。
CRON_TRIGGER_KINDS: tuple[str, ...] = ("scheduled", "manual")
#: cron 服务主体前缀：``owner_uid`` / ``created_by_uid`` 都是 ``cron:<job_id>``。
CRON_OWNER_UID_PREFIX = "cron:"
#: cron run 的终态**只允许**这两种（``waiting`` 在 0.3.1 不支持，按 failed 收尾）。
CRON_FINISH_STATUSES: tuple[str, ...] = ("succeeded", "failed")


def cron_owner_uid(job_id: str) -> str:
    """cron 服务主体 uid：``cron:<job_id>``（不是人类 UID，不参与 owner 隔离放宽）。"""
    jid = str(job_id or "").strip()
    if not jid:
        _raise(CODE_INVALID_ARGUMENT, "job_id_required", field="job_id")
    return f"{CRON_OWNER_UID_PREFIX}{jid}"


def cron_request_id(job_id: str, run_marker: str) -> str:
    """创建幂等键：``cron:<job_id>:<run_marker>``（同一轮重复创建返回同一 run）。"""
    jid = str(job_id or "").strip()
    marker = str(run_marker or "").strip()
    if not jid:
        _raise(CODE_INVALID_ARGUMENT, "job_id_required", field="job_id")
    if not marker:
        _raise(CODE_INVALID_ARGUMENT, "run_marker_required", field="run_marker")
    return f"{CRON_OWNER_UID_PREFIX}{jid}:{marker}"


def create_cron_run(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    owner_profile: str,
    trigger_kind: str,
    run_marker: str,
    now_ms: int,
    request_id: str = "",
) -> dict[str, Any]:
    """创建 cron run（``kind=cron`` / ``status=queued``），按 ``request_id`` 幂等。

    返回 ``{"run": <AgentRun>, "created": bool}``：同 ``owner_uid`` 下同
    ``request_id`` 已存在 ⇒ 返回原 run 且 ``created=False``（不写新行、不写事件）。

    ``owner_profile`` 必须非空（设计 §二：缺失则执行前失败，不落匿名 run）。
    不走 route / context / 分支 / 验收解析：这些字段留空，``role='executor'``，
    ``branch_id=NULL``，``acceptance_state='not_required'``。
    """
    jid = str(job_id or "").strip()
    owner = str(owner_profile or "").strip()
    trigger = str(trigger_kind or "").strip()
    if not jid:
        _raise(CODE_INVALID_ARGUMENT, "job_id_required", field="job_id")
    if not owner:
        _raise(CODE_INVALID_ARGUMENT, "owner_profile_required", field="owner_profile")
    if trigger not in CRON_TRIGGER_KINDS:
        _raise(
            CODE_INVALID_ARGUMENT,
            f"invalid_trigger_kind:{trigger}",
            field="trigger_kind",
            allowed=list(CRON_TRIGGER_KINDS),
        )
    stamp = int(now_ms)
    uid = cron_owner_uid(jid)
    req = str(request_id or "").strip() or cron_request_id(jid, run_marker)
    existing = _find_by_request_id(conn, uid, req)
    if existing is not None:
        return {"run": existing, "created": False}
    run_id = store.new_run_id(stamp)
    run = store.create_run(
        conn,
        run_id=run_id,
        kind="cron",
        trigger_kind=trigger,
        mode="live",
        owner_profile=owner,
        owner_uid=uid,
        source_job_id=jid,
        role="executor",
        branch_id=None,
        created_by_uid=uid,
        request_id=req,
        now_ms=stamp,
        commit=False,
    )
    _child_append(
        conn,
        run_id,
        EVENT_RUN_CREATED,
        {
            "kind": run["kind"],
            "trigger_kind": run["trigger_kind"],
            "source_job_id": jid,
            "owner_uid": uid,
            "owner_profile": owner,
            "request_id": req,
            "run_marker": str(run_marker or ""),
            "branch_id": None,
        },
        actor_uid=uid,
        now_ms=stamp,
    )
    return {"run": run, "created": True}


def claim_cron_run(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    run_id: str,
    now_ms: int,
    worker_id: str = "",
    provider: str = "native",
) -> dict[str, Any]:
    """以服务主体身份 claim cron run（建 active attempt，lease 90s）。

    与 :func:`claim_run` 同一判定（CAS + 唯一 active attempt）；``viewer_uid`` 用
    ``cron:<job_id>``。``worker_id`` 缺省即服务主体（调度器传入自己的租约持有者）。
    """
    uid = cron_owner_uid(job_id)
    worker = str(worker_id or "").strip() or uid
    return claim_run(
        conn,
        viewer_uid=uid,
        run_id=run_id,
        worker_id=worker,
        provider=provider,
        now_ms=int(now_ms),
    )


def heartbeat_cron_run(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    run_id: str,
    attempt_id: str,
    now_ms: int,
) -> dict[str, Any]:
    """cron run 心跳（续租 90s）；attempt 非 active / 租约过期 ⇒ ``stale_attempt``。"""
    return heartbeat_run(
        conn,
        viewer_uid=cron_owner_uid(job_id),
        run_id=run_id,
        attempt_id=attempt_id,
        now_ms=int(now_ms),
    )


def finish_cron_run(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    run_id: str,
    attempt_id: str,
    now_ms: int,
    status: str = "succeeded",
    error_code: str = "",
    error_summary: str = "",
) -> dict[str, Any]:
    """写 cron run / attempt 终态（``succeeded`` 或 ``failed``）。

    写 ``run.succeeded`` / ``run.failed`` 事件（:func:`finish_attempt`）；``waiting``
    不属于 cron 的终态（0.3.1 不支持，调用方按 ``failed`` 收尾）。
    """
    target = str(status or "").strip()
    if target not in CRON_FINISH_STATUSES:
        _raise(
            CODE_INVALID_ARGUMENT,
            f"invalid_status:{target}",
            field="status",
            allowed=list(CRON_FINISH_STATUSES),
        )
    return finish_attempt(
        conn,
        viewer_uid=cron_owner_uid(job_id),
        run_id=run_id,
        attempt_id=attempt_id,
        status=target,
        error_code=str(error_code or "").strip(),
        error_summary=str(error_summary or "").strip(),
        now_ms=int(now_ms),
    )


def cancel_cron_run(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    run_id: str,
    now_ms: int,
    reason: str = "",
) -> dict[str, Any]:
    """取消一个尚未执行的 cron run（claim 失败时释放 queued run；不级联）。"""
    return cancel_run(
        conn,
        viewer_uid=cron_owner_uid(job_id),
        run_id=run_id,
        cascade=False,
        reason=str(reason or "").strip(),
        now_ms=int(now_ms),
    )


# ── S3-c · cron 僵尸占位对账（设计 §六）────────────────────────────────────
#
# 对账**不是重放**：只把 run / attempt 的既有事实收敛到一致状态，绝不新建
# attempt、绝不重新 claim、绝不自动重跑。判定结果（``outcome``）稳定取值：
#
#   - ``active``        attempt 仍 active 且 lease 未过期（另一 worker 可能仍在跑）
#   - ``reclaimed``     lease 已过期 / 无 active attempt 的残留 ⇒ 已标 interrupted
#   - ``terminal``      run 已是终态（succeeded/failed/cancelled/interrupted）—— 原样返回
#   - ``undetermined``  断链（run 行缺失 / 归属不一致）/ 非 cron 运行态 ⇒ 不可判定
#
# 调用方（调度器）只按 outcome 修复日志占位并释放 ``running_since``；``undetermined``
# 与抛错都必须**保留占位**（下个 tick 重试），宁可卡住也不重复执行副作用。

#: 僵尸回收写入 run / attempt 的稳定错误码（设计 §四 / §六）。
CODE_ZOMBIE_RECLAIMED = "cron_zombie_reclaimed"
#: 对账判定结果（字符串常量，cron 侧按字面量转发）。
RECONCILE_ACTIVE = "active"
RECONCILE_RECLAIMED = "reclaimed"
RECONCILE_TERMINAL = "terminal"
RECONCILE_UNDETERMINED = "undetermined"
#: run 已经收敛（终态或已 interrupted）—— 对账不改也不重复写事件。
RECONCILE_SETTLED_STATUSES: tuple[str, ...] = (
    "succeeded",
    "failed",
    "cancelled",
    "interrupted",
)


def _reconcile_result(
    outcome: str,
    *,
    job_id: str,
    run_id: str,
    run: dict[str, Any] | None = None,
    attempt: dict[str, Any] | None = None,
    reason: str = "",
) -> dict[str, Any]:
    return {
        "outcome": outcome,
        "reason": reason,
        "job_id": job_id,
        "run_id": run_id,
        "run_status": str((run or {}).get("status") or ""),
        "run": run,
        "attempt": attempt,
    }


def _latest_attempt(conn: sqlite3.Connection, run_id: str) -> dict[str, Any] | None:
    attempts = store.list_attempts(conn, run_id)
    return attempts[-1] if attempts else None


def reconcile_cron_run(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    run_id: str,
    now_ms: int,
) -> dict[str, Any]:
    """对账一条僵尸占位指向的 cron run（S3-c；只读 + 条件写，不 commit）。

    返回 ``{"outcome", "reason", "job_id", "run_id", "run_status", "run", "attempt"}``：

    - run 行不存在 / 非 cron / ``source_job_id`` 不一致（断链）⇒ ``undetermined``，
      **不伪造 run、不改任何行**；
    - run 已是终态（含 ``interrupted``）⇒ ``terminal``，原样返回，不改 run、不写事件；
    - attempt 仍 active 且 lease 未过期 ⇒ ``active``（可能另一 worker 还在跑）；
    - attempt active 且 lease 已过期 ⇒ attempt ``stale``（``attempt.stale`` 事件）、
      run ``interrupted``（``error_code='cron_zombie_reclaimed'``，``run.interrupted``
      事件）⇒ ``reclaimed``；不建新 attempt、不重放；
    - run 仍 ``queued`` / ``running`` 但无 active attempt ⇒ 无有效 lease，保守标
      ``interrupted``（同样 ``cron_zombie_reclaimed``）⇒ ``reclaimed``；
    - 其它非终态且无 active attempt（如 ``waiting``）⇒ ``undetermined``，保留占位。
    """
    stamp = int(now_ms)
    jid = str(job_id or "").strip()
    rid = str(run_id or "").strip()
    if not jid:
        _raise(CODE_INVALID_ARGUMENT, "job_id_required", field="job_id")
    if not rid:
        _raise(CODE_INVALID_ARGUMENT, "run_id_required", field="run_id")

    run = store.get_run(conn, rid)
    if run is None:
        return _reconcile_result(
            RECONCILE_UNDETERMINED, job_id=jid, run_id=rid, reason="run_not_found"
        )
    if str(run.get("kind") or "") != "cron" or str(run.get("source_job_id") or "") != jid:
        return _reconcile_result(
            RECONCILE_UNDETERMINED,
            job_id=jid,
            run_id=rid,
            run=run,
            attempt=_latest_attempt(conn, rid),
            reason="run_job_mismatch",
        )
    status = str(run.get("status") or "")
    if status in RECONCILE_SETTLED_STATUSES:
        # 已收敛：不改 run、不写重复事件。
        return _reconcile_result(
            RECONCILE_TERMINAL,
            job_id=jid,
            run_id=rid,
            run=run,
            attempt=store.get_active_attempt(conn, rid) or _latest_attempt(conn, rid),
            reason="already_terminal",
        )
    active = store.get_active_attempt(conn, rid)
    if active is not None:
        if not _lease_expired(active, stamp):
            return _reconcile_result(
                RECONCILE_ACTIVE,
                job_id=jid,
                run_id=rid,
                run=run,
                attempt=active,
                reason="lease_valid",
            )
        if status not in ("running", "queued"):
            # waiting 等非 cron 运行态：不擅自迁移，交给人工 / 后续切片。
            return _reconcile_result(
                RECONCILE_UNDETERMINED,
                job_id=jid,
                run_id=rid,
                run=run,
                attempt=active,
                reason=f"status_not_reclaimable:{status}",
            )
        run_after = _mark_stale(
            conn,
            run,
            active,
            now_ms=stamp,
            error_code=CODE_ZOMBIE_RECLAIMED,
            error_summary="cron zombie reclaimed",
            reason=CODE_ZOMBIE_RECLAIMED,
            ended_at_ms=stamp,
        )
        if status == "queued" and str(run_after.get("status") or "") != "interrupted":
            # queued 却带 active attempt 的异常残留：_mark_stale 不迁 run 状态，
            # 这里显式补 interrupted（同样留事件）。
            run_after = store.update_run(
                conn,
                rid,
                expected_version=int(run_after["version"]),
                status="interrupted",
                active_attempt_id=None,
                error_code=CODE_ZOMBIE_RECLAIMED,
                error_summary="cron zombie reclaimed",
                ended_at_ms=stamp,
                commit=False,
            )
            store.append_event(
                conn,
                rid,
                EVENT_RUN_INTERRUPTED,
                payload={
                    "previous_status": status,
                    "status": "interrupted",
                    "reason": CODE_ZOMBIE_RECLAIMED,
                    "attempt_id": str(active["attempt_id"]),
                },
                now_ms=stamp,
                commit=False,
            )
        return _reconcile_result(
            RECONCILE_RECLAIMED,
            job_id=jid,
            run_id=rid,
            run=run_after,
            attempt=store.get_attempt(conn, str(active["attempt_id"])),
            reason="lease_expired",
        )
    latest = _latest_attempt(conn, rid)
    if status in ("queued", "running"):
        # run 未终态却没有 active attempt（异常残留）：无有效 lease ⇒ 保守标 interrupted。
        run_after = store.update_run(
            conn,
            rid,
            expected_version=int(run["version"]),
            status="interrupted",
            active_attempt_id=None,
            error_code=CODE_ZOMBIE_RECLAIMED,
            error_summary="cron zombie reclaimed",
            ended_at_ms=stamp,
            commit=False,
        )
        store.append_event(
            conn,
            rid,
            EVENT_RUN_INTERRUPTED,
            payload={
                "previous_status": status,
                "status": "interrupted",
                "reason": CODE_ZOMBIE_RECLAIMED,
                "attempt_id": None,
            },
            now_ms=stamp,
            commit=False,
        )
        return _reconcile_result(
            RECONCILE_RECLAIMED,
            job_id=jid,
            run_id=rid,
            run=run_after,
            attempt=latest,
            reason="no_active_attempt",
        )
    return _reconcile_result(
        RECONCILE_UNDETERMINED,
        job_id=jid,
        run_id=rid,
        run=run,
        attempt=latest,
        reason=f"status_without_active_attempt:{status}",
    )


# ══════════════════════════════════════════════════════════════════════════
# S1b · 恢复语义：checkpoint / effect / reconcile / pause / resume
# ══════════════════════════════════════════════════════════════════════════

CHECKPOINT_KINDS_ALLOWED: tuple[str, ...] = tuple(store.CHECKPOINT_KINDS)
EFFECT_RESOLVE_STATUSES: tuple[str, ...] = ("confirmed", "not_applied", "unknown")
EFFECT_RECONCILE_STATUSES: tuple[str, ...] = ("confirmed", "not_applied")
RUN_RESUMABLE_STATUSES: tuple[str, ...] = ("interrupted", "waiting")


def _state_digest(state: dict[str, Any]) -> str:
    """``state`` 的稳定摘要（排序键 + SHA-256）；用于审计与 resume 依据。"""
    blob = json.dumps(
        state, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def has_unknown_effect(conn: sqlite3.Connection, run_id: str) -> bool:
    """该 run 是否存在未对账的 ``unknown`` effect（恢复入口的拒绝依据）。"""
    return store.has_unknown_effect(conn, str(run_id))


def _require_checkpoint(
    conn: sqlite3.Connection, run_id: str, checkpoint_id: str
) -> dict[str, Any]:
    cp = store.get_checkpoint(conn, str(checkpoint_id or ""))
    if cp is None or str(cp.get("run_id") or "") != str(run_id):
        _raise(
            CODE_CHECKPOINT_NOT_FOUND,
            f"checkpoint_not_found:{checkpoint_id}",
            checkpoint_id=str(checkpoint_id or ""),
            run_id=str(run_id),
        )
    assert cp is not None  # noqa: S101
    return cp


def create_checkpoint(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    run_id: str,
    kind: str = "step",
    step_key: str = "",
    state: dict[str, Any] | None = None,
    state_ref: str = "",
    state_digest: str = "",
    definition_digest: str = "",
    idempotency_key: str = "",
    attempt_id: str = "",
    now_ms: int,
) -> dict[str, Any]:
    """落一个恢复边界（``prepared``）。``(run_id, idempotency_key)`` 幂等。

    - ``kind`` ∈ ``step`` / ``effect`` / ``manual`` / ``dry_run``；
    - 只存显式 ``state``（不抓 CoT）；缺 ``state_digest`` 时按规范 JSON 计算 SHA-256；
    - 若 run 已有 ``paused_at_ms``（pause 请求），**在本 checkpoint 边界生效**：
      active attempt → ``interrupted``、run → ``interrupted``（事件 ``run.paused``）。
    """
    stamp = int(now_ms)
    kind_s = str(kind or "step").strip() or "step"
    if kind_s not in CHECKPOINT_KINDS_ALLOWED:
        _raise(
            CODE_INVALID_ARGUMENT,
            f"invalid_kind:{kind_s}",
            field="kind",
            allowed=list(CHECKPOINT_KINDS_ALLOWED),
        )
    if state is not None and not isinstance(state, dict):
        _raise(CODE_INVALID_ARGUMENT, "state_not_object", field="state")
    run = _require_run(conn, run_id, viewer_uid)
    run_id_s = str(run["run_id"])
    key = str(idempotency_key or "").strip()
    if key:
        existing = store.get_checkpoint_by_idempotency_key(conn, run_id_s, key)
        if existing is not None:
            return {
                "checkpoint": existing,
                "run": run,
                "created": False,
                "paused": False,
                "messages": [],
            }
    if str(run.get("status") or "") in RUN_TERMINAL_STATUSES:
        _raise(
            CODE_ALREADY_TERMINAL,
            f"run={run_id_s} 已终态（{run.get('status')}）",
            run_id=run_id_s,
            status=str(run.get("status") or ""),
        )
    run = _expire_if_due(conn, run, now_ms=stamp) or run
    previous = str(run.get("status") or "")
    if previous == "running" and run.get("paused_at_ms") is not None:
        pass  # 本 checkpoint 就是暂停边界
    elif previous != "running":
        _raise(
            CODE_INVALID_TRANSITION,
            f"run={run_id_s} 状态 {previous} 不可落 checkpoint",
            run_id=run_id_s,
            previous_status=previous,
            status="running",
        )
    attempt_s = str(attempt_id or run.get("active_attempt_id") or "").strip()
    if attempt_s:
        attempt = store.get_attempt(conn, attempt_s)
        if (
            attempt is None
            or str(attempt.get("run_id") or "") != run_id_s
            or attempt.get("status") != "active"
        ):
            _raise(
                CODE_STALE_ATTEMPT,
                f"attempt={attempt_s} 不是 run={run_id_s} 的 active attempt",
                attempt_id=attempt_s,
                run_id=run_id_s,
            )
        assert attempt is not None  # noqa: S101
        if _lease_expired(attempt, stamp):
            _mark_stale(conn, run, attempt, now_ms=stamp)
            _raise(
                CODE_STALE_ATTEMPT,
                f"attempt={attempt_s} 租约已过期",
                attempt_id=attempt_s,
                lease_expires_at_ms=attempt.get("lease_expires_at_ms"),
            )
    payload_state = dict(state or {})
    digest = str(state_digest or "").strip() or (
        _state_digest(payload_state) if payload_state else ""
    )
    cp = store.create_checkpoint(
        conn,
        run_id_s,
        attempt_id=attempt_s,
        kind=kind_s,
        status="prepared",
        step_key=str(step_key or "").strip(),
        state=payload_state,
        state_ref=str(state_ref or ""),
        state_digest=digest,
        definition_digest=str(definition_digest or ""),
        idempotency_key=key,
        now_ms=stamp,
        commit=False,
    )
    _child_append(
        conn,
        run_id_s,
        EVENT_CHECKPOINT_CREATED,
        {
            "checkpoint_id": cp["checkpoint_id"],
            "seq": cp["seq"],
            "kind": cp["kind"],
            "step_key": cp["step_key"],
            "idempotency_key": key,
            "state_digest": cp["state_digest"],
            "attempt_id": attempt_s or None,
        },
        actor_uid=str(viewer_uid),
        now_ms=stamp,
    )
    paused = False
    run_after = run
    if run.get("paused_at_ms") is not None:
        active = store.get_active_attempt(conn, run_id_s)
        active_id = str(active["attempt_id"]) if active is not None else None
        if active is not None:
            store.update_attempt(
                conn,
                str(active["attempt_id"]),
                expected_status="active",
                status="interrupted",
                ended_at_ms=stamp,
                error_code="paused",
                error_summary="paused at checkpoint boundary",
                commit=False,
            )
        run_after = store.update_run(
            conn,
            run_id_s,
            expected_version=int(run["version"]),
            status="interrupted",
            active_attempt_id=None,
            last_heartbeat_at_ms=stamp,
            commit=False,
        )
        _child_append(
            conn,
            run_id_s,
            EVENT_RUN_PAUSED,
            {
                "previous_status": "running",
                "status": "interrupted",
                "checkpoint_id": cp["checkpoint_id"],
                "attempt_id": active_id,
                "paused_at_ms": run.get("paused_at_ms"),
                "effective_at_ms": stamp,
            },
            actor_uid=str(viewer_uid),
            now_ms=stamp,
        )
        paused = True
    # S2c2：指令消息只在 checkpoint 边界投递（step / effect / manual；dry_run 不投递）。
    delivered: list[dict[str, Any]] = []
    if kind_s != "dry_run":
        delivered = run_messages.deliver_pending(
            conn,
            run_id_s,
            checkpoint_id=str(cp["checkpoint_id"]),
            now_ms=stamp,
        )
    return {
        "checkpoint": cp,
        "run": run_after,
        "created": True,
        "paused": paused,
        "messages": delivered,
    }


def verify_checkpoint(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    run_id: str,
    checkpoint_id: str,
    now_ms: int,
) -> dict[str, Any]:
    """``prepared → verified``（只有 verified 可 resume；重复 verify 幂等）。"""
    stamp = int(now_ms)
    run = _require_run(conn, run_id, viewer_uid)
    run_id_s = str(run["run_id"])
    cp = _require_checkpoint(conn, run_id_s, checkpoint_id)
    if cp["status"] == "verified":
        return {"checkpoint": cp, "run": run, "verified": False}
    if cp["status"] != "prepared":
        _raise(
            CODE_INVALID_TRANSITION,
            f"checkpoint={cp['checkpoint_id']} 状态 {cp['status']} 不可 verify",
            checkpoint_id=cp["checkpoint_id"],
            checkpoint_status=str(cp["status"]),
        )
    cp_after = store.mark_checkpoint_verified(
        conn,
        cp["checkpoint_id"],
        verified_by_uid=str(viewer_uid),
        now_ms=stamp,
        commit=False,
    )
    run_after = run
    if str(run.get("status") or "") not in RUN_TERMINAL_STATUSES:
        run_after = store.update_run(
            conn,
            run_id_s,
            expected_version=int(run["version"]),
            current_checkpoint_id=cp["checkpoint_id"],
            commit=False,
        )
    _child_append(
        conn,
        run_id_s,
        EVENT_CHECKPOINT_VERIFIED,
        {
            "checkpoint_id": cp["checkpoint_id"],
            "seq": cp["seq"],
            "step_key": cp["step_key"],
            "state_digest": cp["state_digest"],
        },
        actor_uid=str(viewer_uid),
        now_ms=stamp,
    )
    return {"checkpoint": cp_after, "run": run_after, "verified": True}


def invalidate_checkpoint(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    run_id: str,
    checkpoint_id: str,
    reason: str = "",
    now_ms: int,
) -> dict[str, Any]:
    """``prepared → invalid``（仅审计；已 verified 不可再改）。"""
    stamp = int(now_ms)
    run = _require_run(conn, run_id, viewer_uid)
    run_id_s = str(run["run_id"])
    cp = _require_checkpoint(conn, run_id_s, checkpoint_id)
    if cp["status"] == "invalid":
        return {"checkpoint": cp, "run": run}
    if cp["status"] != "prepared":
        _raise(
            CODE_INVALID_TRANSITION,
            f"checkpoint={cp['checkpoint_id']} 状态 {cp['status']} 不可 invalidate",
            checkpoint_id=cp["checkpoint_id"],
            checkpoint_status=str(cp["status"]),
        )
    cp_after = store.mark_checkpoint_invalid(
        conn, cp["checkpoint_id"], now_ms=stamp, commit=False
    )
    run_after = run
    if str(run.get("current_checkpoint_id") or "") == str(cp["checkpoint_id"]) and str(
        run.get("status") or ""
    ) not in RUN_TERMINAL_STATUSES:
        run_after = store.update_run(
            conn,
            run_id_s,
            expected_version=int(run["version"]),
            current_checkpoint_id=None,
            commit=False,
        )
    _child_append(
        conn,
        run_id_s,
        EVENT_CHECKPOINT_INVALIDATED,
        {
            "checkpoint_id": cp["checkpoint_id"],
            "seq": cp["seq"],
            "reason": str(reason or ""),
        },
        actor_uid=str(viewer_uid),
        now_ms=stamp,
    )
    return {"checkpoint": cp_after, "run": run_after}


def record_effect_intent(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    run_id: str,
    effect_key: str,
    kind: str = "",
    target_ref: str = "",
    checkpoint_id: str | None = None,
    step_key: str = "",
    idempotency_key: str = "",
    now_ms: int,
) -> dict[str, Any]:
    """登记外部副作用意图（``intent``）；``(run_id, effect_key)`` 幂等。

    返回 ``{"effect", "created", "retryable", "requires_reconcile"}``：
    - 重复 ``effect_key`` ⇒ ``created=False`` 返回原行（不覆盖状态）；
    - ``confirmed`` 不重放（``retryable=False``）；
    - ``not_applied`` 才允许重试（``retryable=True``）；
    - ``unknown`` 必须显式 reconcile（``requires_reconcile=True``）。
    """
    stamp = int(now_ms)
    key = str(effect_key or "").strip()
    if not key:
        _raise(CODE_INVALID_ARGUMENT, "effect_key_required", field="effect_key")
    run = _require_run(conn, run_id, viewer_uid)
    run_id_s = str(run["run_id"])
    if str(run.get("status") or "") in RUN_TERMINAL_STATUSES:
        _raise(
            CODE_ALREADY_TERMINAL,
            f"run={run_id_s} 已终态（{run.get('status')}）",
            run_id=run_id_s,
            status=str(run.get("status") or ""),
        )
    existing = store.get_effect(conn, run_id_s, key)
    if existing is not None:
        status = str(existing.get("status") or "")
        return {
            "effect": existing,
            "created": False,
            "retryable": status == "not_applied",
            "requires_reconcile": status == "unknown",
        }
    effect, created = store.record_effect_intent(
        conn,
        run_id_s,
        key,
        kind=str(kind or ""),
        target_ref=str(target_ref or ""),
        checkpoint_id=(str(checkpoint_id).strip() or None) if checkpoint_id else None,
        step_key=str(step_key or ""),
        idempotency_key=str(idempotency_key or ""),
        now_ms=stamp,
        commit=False,
    )
    if created:
        _child_append(
            conn,
            run_id_s,
            EVENT_EFFECT_INTENT,
            {
                "effect_id": effect["effect_id"],
                "effect_key": key,
                "kind": effect.get("kind", ""),
                "target_ref": effect.get("target_ref", ""),
                "checkpoint_id": effect.get("checkpoint_id"),
                "step_key": effect.get("step_key", ""),
            },
            actor_uid=str(viewer_uid),
            now_ms=stamp,
        )
    return {
        "effect": effect,
        "created": created,
        "retryable": False,
        "requires_reconcile": False,
    }


def resolve_effect(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    run_id: str,
    effect_key: str,
    status: str,
    evidence_ref: str = "",
    checkpoint_id: str | None = None,
    now_ms: int,
) -> dict[str, Any]:
    """落 effect 结果（``confirmed`` / ``not_applied`` / ``unknown``）。

    ``confirmed`` 终态不可再改（不重放）；``unknown`` 只能走
    :func:`reconcile_effect`；``not_applied`` 可重试后再 resolve。
    """
    stamp = int(now_ms)
    value = str(status or "").strip()
    if value not in EFFECT_RESOLVE_STATUSES:
        _raise(
            CODE_INVALID_ARGUMENT,
            f"invalid_effect_status:{value}",
            field="status",
            allowed=list(EFFECT_RESOLVE_STATUSES),
        )
    run = _require_run(conn, run_id, viewer_uid)
    run_id_s = str(run["run_id"])
    key = str(effect_key or "").strip()
    existing = store.get_effect(conn, run_id_s, key)
    if existing is None:
        _raise(
            CODE_EFFECT_NOT_FOUND,
            f"effect_not_found:{run_id_s}:{key}",
            run_id=run_id_s,
            effect_key=key,
        )
    assert existing is not None  # noqa: S101
    previous = str(existing.get("status") or "")
    if previous == "confirmed":
        _raise(
            CODE_EFFECT_ALREADY_CONFIRMED,
            f"effect={key} 已 confirmed，不重放",
            run_id=run_id_s,
            effect_key=key,
            status=previous,
        )
    if previous == "unknown":
        _raise(
            CODE_EFFECT_UNKNOWN_REQUIRES_RECONCILE,
            f"effect={key} 处于 unknown，需显式 reconcile",
            run_id=run_id_s,
            effect_key=key,
            status=previous,
        )
    effect = store.resolve_effect(
        conn,
        run_id_s,
        key,
        status=value,
        evidence_ref=str(evidence_ref or ""),
        reconciled_by_uid=str(viewer_uid),
        checkpoint_id=(str(checkpoint_id).strip() or None) if checkpoint_id else None,
        now_ms=stamp,
        commit=False,
    )
    _child_append(
        conn,
        run_id_s,
        EVENT_EFFECT_RESOLVED,
        {
            "effect_id": effect["effect_id"],
            "effect_key": key,
            "previous_status": previous,
            "status": value,
            "evidence_ref": str(evidence_ref or ""),
        },
        actor_uid=str(viewer_uid),
        now_ms=stamp,
    )
    return {"effect": effect, "previous_status": previous}


def reconcile_effect(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    run_id: str,
    effect_key: str,
    status: str,
    evidence_ref: str = "",
    checkpoint_id: str | None = None,
    now_ms: int,
) -> dict[str, Any]:
    """显式对账 ``unknown`` effect → ``confirmed`` / ``not_applied``。"""
    stamp = int(now_ms)
    value = str(status or "").strip()
    if value not in EFFECT_RECONCILE_STATUSES:
        _raise(
            CODE_INVALID_ARGUMENT,
            f"invalid_reconcile_status:{value}",
            field="status",
            allowed=list(EFFECT_RECONCILE_STATUSES),
        )
    run = _require_run(conn, run_id, viewer_uid)
    run_id_s = str(run["run_id"])
    key = str(effect_key or "").strip()
    existing = store.get_effect(conn, run_id_s, key)
    if existing is None:
        _raise(
            CODE_EFFECT_NOT_FOUND,
            f"effect_not_found:{run_id_s}:{key}",
            run_id=run_id_s,
            effect_key=key,
        )
    assert existing is not None  # noqa: S101
    previous = str(existing.get("status") or "")
    if previous != "unknown":
        _raise(
            CODE_INVALID_TRANSITION,
            f"effect={key} 状态 {previous} 不是 unknown，无需 reconcile",
            run_id=run_id_s,
            effect_key=key,
            previous_status=previous,
            reason="effect_not_unknown",
        )
    effect = store.resolve_effect(
        conn,
        run_id_s,
        key,
        status=value,
        evidence_ref=str(evidence_ref or ""),
        reconciled_by_uid=str(viewer_uid),
        checkpoint_id=(str(checkpoint_id).strip() or None) if checkpoint_id else None,
        now_ms=stamp,
        commit=False,
    )
    _child_append(
        conn,
        run_id_s,
        EVENT_EFFECT_RECONCILED,
        {
            "effect_id": effect["effect_id"],
            "effect_key": key,
            "previous_status": "unknown",
            "status": value,
            "evidence_ref": str(evidence_ref or ""),
        },
        actor_uid=str(viewer_uid),
        now_ms=stamp,
    )
    return {"effect": effect, "previous_status": "unknown"}


def pause_run(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    run_id: str,
    reason: str = "",
    now_ms: int,
) -> dict[str, Any]:
    """请求暂停：只记 ``paused_at_ms``，在下一个 checkpoint 边界生效（不级联）。"""
    stamp = int(now_ms)
    run = _require_run(conn, run_id, viewer_uid)
    run_id_s = str(run["run_id"])
    if str(run.get("status") or "") in RUN_TERMINAL_STATUSES:
        _raise(
            CODE_ALREADY_TERMINAL,
            f"run={run_id_s} 已终态（{run.get('status')}）",
            run_id=run_id_s,
            status=str(run.get("status") or ""),
        )
    if run.get("paused_at_ms") is not None:
        return {"run": run, "newly_paused": False}
    run = _expire_if_due(conn, run, now_ms=stamp) or run
    previous = str(run.get("status") or "")
    if previous not in ("queued", "running", "waiting"):
        _raise(
            CODE_INVALID_TRANSITION,
            f"run={run_id_s} 状态 {previous} 不可 pause",
            run_id=run_id_s,
            previous_status=previous,
            reason="not_pauseable",
        )
    run_after = store.update_run(
        conn,
        run_id_s,
        expected_version=int(run["version"]),
        paused_at_ms=stamp,
        commit=False,
    )
    _child_append(
        conn,
        run_id_s,
        EVENT_RUN_PAUSE_REQUESTED,
        {
            "previous_status": previous,
            "status": previous,
            "paused_at_ms": stamp,
            "reason": str(reason or ""),
            "effective": "next_checkpoint_boundary",
        },
        actor_uid=str(viewer_uid),
        now_ms=stamp,
    )
    return {"run": run_after, "newly_paused": True}


def resume_run(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    run_id: str,
    checkpoint_id: str = "",
    worker_id: str = "",
    resume_request_id: str = "",
    authorization_ref: str = "",
    provider: str = "native",
    now_ms: int,
    recipes_path: str | None = None,
) -> dict[str, Any]:
    """从 verified checkpoint 起新 attempt（``trigger_kind=resume``）。

    拒绝：run 已终态、无 verified checkpoint（``prepared`` / ``invalid`` 同样拒绝）、
    存在 unknown effect、run 仍在 running；``waiting(budget_exhausted)`` 需
    ``authorization_ref``（预算耗尽转 waiting，不判 failed）。不级联子 run。
    """
    require_provider(provider)
    stamp = int(now_ms)
    run = _require_run(conn, run_id, viewer_uid)
    # S2b1：resume 复用原 manifest（不重建）—— 但先校验完整性：被篡改 / digest 不匹配 ⇒ 拒绝。
    _require_context_valid(run)
    run_id_s = str(run["run_id"])
    status = str(run.get("status") or "")
    if status in RUN_TERMINAL_STATUSES:
        _raise(
            CODE_ALREADY_TERMINAL,
            f"run={run_id_s} 已终态（{status}）",
            run_id=run_id_s,
            status=status,
        )
    expired = _expire_if_due(conn, run, now_ms=stamp)
    if expired is not None:
        run = expired
        status = str(run.get("status") or "")
    if status == "running":
        _raise(
            CODE_ALREADY_CLAIMED,
            f"run={run_id_s} 仍在运行",
            run_id=run_id_s,
            active_attempt_id=run.get("active_attempt_id"),
            status=status,
        )
    if status not in RUN_RESUMABLE_STATUSES:
        _raise(
            CODE_INVALID_TRANSITION,
            f"run={run_id_s} 状态 {status} 不可 resume",
            run_id=run_id_s,
            previous_status=status,
            status="running",
        )
    # S2b3：resume 前重算 env 指纹 + env_state 判据（drift / pending / failed ⇒ 拒绝）。
    _enforce_claim_env(conn, run, now_ms=stamp, recipes_path=recipes_path)
    waiting_reason = str(run.get("waiting_reason") or "")
    auth_ref = str(authorization_ref or "").strip()
    if status == "waiting" and waiting_reason == "budget_exhausted" and not auth_ref:
        _raise(
            CODE_INVALID_ARGUMENT,
            "authorization_ref_required",
            field="authorization_ref",
            reason="budget_exhausted_requires_authorization",
        )
    cp_id = str(checkpoint_id or run.get("current_checkpoint_id") or "").strip()
    if not cp_id:
        _raise(
            CODE_NO_VERIFIED_CHECKPOINT,
            f"run={run_id_s} 没有可用的 verified checkpoint",
            run_id=run_id_s,
            reason="no_verified_checkpoint",
        )
    cp = _require_checkpoint(conn, run_id_s, cp_id)
    if cp["status"] != "verified":
        _raise(
            CODE_CHECKPOINT_NOT_VERIFIED,
            f"checkpoint={cp_id} 状态 {cp['status']} 不可作为恢复点",
            run_id=run_id_s,
            checkpoint_id=cp_id,
            checkpoint_status=str(cp["status"]),
            reason="checkpoint_not_verified",
        )
    if has_unknown_effect(conn, run_id_s):
        _raise(
            CODE_UNKNOWN_EFFECT,
            f"run={run_id_s} 存在 unknown effect，需先 reconcile",
            run_id=run_id_s,
            reason="unknown_effect",
        )
    worker = str(worker_id or "").strip()
    attempt_id = store.new_attempt_id(stamp)
    lease_expires = stamp + LEASE_MS
    conn.execute("SAVEPOINT agent_run_resume")
    try:
        run_after = store.update_run(
            conn,
            run_id_s,
            expected_version=int(run["version"]),
            status="running",
            active_attempt_id=attempt_id,
            paused_at_ms=None,
            waiting_reason="",
            error_code="",
            error_summary="",
            current_checkpoint_id=cp_id,
            last_heartbeat_at_ms=stamp,
            started_at_ms=(
                int(run["started_at_ms"]) if run.get("started_at_ms") is not None else stamp
            ),
            commit=False,
        )
        attempt = store.create_attempt(
            conn,
            run_id_s,
            attempt_id=attempt_id,
            status="active",
            trigger_kind="resume",
            worker_id=worker,
            lease_expires_at_ms=lease_expires,
            heartbeat_at_ms=stamp,
            started_at_ms=stamp,
            resume_from_checkpoint_id=cp_id,
            resume_request_id=str(resume_request_id or ""),
            commit=False,
        )
    except (store.VersionConflict, sqlite3.IntegrityError) as exc:
        conn.execute("ROLLBACK TO SAVEPOINT agent_run_resume")
        conn.execute("RELEASE SAVEPOINT agent_run_resume")
        _raise(
            CODE_ALREADY_CLAIMED,
            f"run={run_id_s} 已被领取（CAS / 唯一 active 约束）",
            run_id=run_id_s,
            reason=type(exc).__name__,
        )
    conn.execute("RELEASE SAVEPOINT agent_run_resume")
    _child_append(
        conn,
        run_id_s,
        EVENT_RUN_RESUMED,
        {
            "previous_status": status,
            "status": "running",
            "attempt_id": attempt_id,
            "attempt_no": attempt["attempt_no"],
            "checkpoint_id": cp_id,
            "worker_id": worker,
            "resume_request_id": str(resume_request_id or ""),
            "waiting_reason": waiting_reason,
            "authorization_ref": auth_ref,
            # S2a：每次 attempt 记录实际模型（resume 不从请求改模型 ⇒ 与冻结快照一致）。
            "route_id": str(run.get("route_id") or ""),
            "llm_provider": str(run.get("llm_provider") or ""),
            "llm_model": str(run.get("llm_model") or ""),
            # S2b1：resume 复用原 context manifest（只记摘要，不重建）。
            "context_mode": str(run.get("context_mode") or ""),
            "context_manifest_digest": str(
                (run.get("context_manifest") or {}).get("digest") or ""
                if isinstance(run.get("context_manifest"), Mapping)
                else ""
            ),
        },
        actor_uid=str(viewer_uid),
        now_ms=stamp,
    )
    # S2c1：父崩溃恢复（resume）时按 parent 扫子 run 补齐缺失 wake 行，并消费本 run 的收件箱。
    wake_inbox.backfill_for_parent(conn, run_id_s, now_ms=stamp, commit=False)
    wake_inbox.mark_consumed(conn, run_id_s, now_ms=stamp, commit=False)
    # S2c2：resume 响应里一并返回待投递指令消息，并标记 delivered（绑恢复 checkpoint）。
    delivered = run_messages.deliver_pending(
        conn, run_id_s, checkpoint_id=cp_id, now_ms=stamp
    )
    return {
        "run": run_after,
        "attempt": attempt,
        "checkpoint": cp,
        "messages": delivered,
    }


# ══════════════════════════════════════════════════════════════════════════
# S2c1 · progress 事件（步骤边界；只写 append-only 事件，不写回 run.status）
# ══════════════════════════════════════════════════════════════════════════


def _progress_text(value: Any, *, field_name: str, max_len: int) -> tuple[str, bool]:
    """校验 + 截断一条进度文本（必填、非空、无密钥模式；超长截断）。"""
    if not isinstance(value, str):
        _raise(CODE_INVALID_ARGUMENT, f"{field_name}_not_string", field=field_name)
    text = value.strip()
    if not text:
        _raise(CODE_INVALID_ARGUMENT, f"{field_name}_required", field=field_name)
    hit = context_sel.detect_secret_pattern(text)
    if hit:
        _raise(
            CODE_PROGRESS_SECRET_DETECTED,
            f"{field_name} 命中密钥 / 凭据模式：{hit}",
            field=field_name,
            pattern=hit,
        )
    truncated = len(text) > max_len
    if truncated:
        text = text[:max_len]
    return text, truncated


def _progress_percent(value: Any) -> int | float | None:
    """``percent`` 可缺省；给了就必须是 [0, 100] 的数字（拒绝 bool / NaN / 字符串）。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _raise(CODE_INVALID_ARGUMENT, "percent_not_number", field="percent")
    number = float(value)
    if number != number or number < 0 or number > 100:
        _raise(CODE_INVALID_ARGUMENT, "percent_out_of_range", field="percent")
    if number.is_integer():
        return int(number)
    return round(number, 2)


def record_progress(
    conn: sqlite3.Connection,
    *,
    viewer_uid: str,
    run_id: str,
    attempt_id: str,
    step: Any,
    summary: Any,
    percent: Any = None,
    now_ms: int,
) -> dict[str, Any]:
    """``POST /v1/agent-runs/{runId}/progress`` —— worker 在步骤边界写进度事件。

    - 只允许**当前 active attempt** 的授权 worker 写（旧 / 过期 attempt ⇒
      ``stale_attempt``；owner 隔离 ⇒ ``agent_run_not_found``）；
    - append-only 写 ``agent_events``（``run.progress``）；**不**改 ``run.status`` /
      ``version``（进度不是状态迁移）；
    - 只收步骤摘要（``step`` / ``percent?`` / ``summary``），**不存 CoT / 完整对话**；
      摘要截断到 :data:`MAX_PROGRESS_SUMMARY_LEN`，命中密钥模式一律 400
      ``progress_secret_detected``。
    """
    stamp = int(now_ms)
    step_text, step_truncated = _progress_text(
        step, field_name="step", max_len=MAX_PROGRESS_STEP_LEN
    )
    summary_text, summary_truncated = _progress_text(
        summary, field_name="summary", max_len=MAX_PROGRESS_SUMMARY_LEN
    )
    pct = _progress_percent(percent)
    run = _require_run(conn, run_id, viewer_uid)
    attempt = _require_live_attempt(conn, run, attempt_id, now_ms=stamp)
    truncated = bool(step_truncated or summary_truncated)
    payload: dict[str, Any] = {
        "step": step_text,
        "percent": pct,
        "summary": summary_text,
        "attempt_id": str(attempt["attempt_id"]),
        "attempt_no": attempt.get("attempt_no"),
        "truncated": truncated,
    }
    event = store.append_event(
        conn,
        run["run_id"],
        EVENT_RUN_PROGRESS,
        actor_uid=str(viewer_uid),
        payload=payload,
        now_ms=stamp,
        commit=False,
    )
    return {
        "event": event,
        "run_id": str(run["run_id"]),
        "step": step_text,
        "percent": pct,
        "summary": summary_text,
        "truncated": truncated,
    }


__all__ = [
    "ATTEMPT_FINISH_STATUS",
    "CHECKPOINT_KINDS_ALLOWED",
    "CODE_CONTEXT_CUT_INDEX_MISMATCH",
    "CODE_CONTEXT_CUT_INDEX_OUT_OF_RANGE",
    "CODE_CONTEXT_FORK_REQUIRES_PARENT",
    "CODE_CONTEXT_MANIFEST_IMMUTABLE",
    "CODE_CONTEXT_MANIFEST_TAMPERED",
    "CODE_CONTEXT_PATH_TRAVERSAL",
    "CODE_CONTEXT_SECRET_DETECTED",
    "CODE_ENV_FINGERPRINT_FAILED",
    "CODE_PROGRESS_SECRET_DETECTED",
    "EVENT_ATTEMPT_STALE",
    "EVENT_CHECKPOINT_CREATED",
    "EVENT_CHECKPOINT_INVALIDATED",
    "EVENT_CHECKPOINT_VERIFIED",
    "EVENT_CONTEXT_MANIFEST_CREATED",
    "EVENT_EFFECT_INTENT",
    "EVENT_EFFECT_RECONCILED",
    "EVENT_EFFECT_RESOLVED",
    "EVENT_RUN_CANCEL_IGNORED",
    "EVENT_RUN_CANCELLED",
    "EVENT_RUN_CLAIMED",
    "EVENT_RUN_CREATED",
    "EVENT_RUN_FAILED",
    "EVENT_RUN_INTERRUPTED",
    "EVENT_RUN_PAUSED",
    "EVENT_RUN_PAUSE_REQUESTED",
    "EVENT_RUN_PROGRESS",
    "EVENT_RUN_RESUMED",
    "EVENT_RUN_SUCCEEDED",
    "EVENT_RUN_WAITING",
    "FINISH_STATUSES",
    "HEARTBEAT_INTERVAL_MS",
    "LEASE_MS",
    "LifecycleError",
    "MAX_PROGRESS_STEP_LEN",
    "MAX_PROGRESS_SUMMARY_LEN",
    "PROVIDERS_SUPPORTED",
    "RUN_CLAIMABLE_STATUSES",
    "RUN_RESUMABLE_STATUSES",
    "RUN_TERMINAL_STATUSES",
    "WAITING_REASONS_REQUIRED",
    "attach_context",
    "cancel_run",
    "claim_run",
    "create_checkpoint",
    "create_run",
    "finish_attempt",
    "has_unknown_effect",
    "heartbeat_run",
    "invalidate_checkpoint",
    "pause_run",
    "preview_context",
    "reconcile_effect",
    "record_effect_intent",
    "record_progress",
    "require_provider",
    "resolve_effect",
    "resume_run",
    "verify_checkpoint",
]
