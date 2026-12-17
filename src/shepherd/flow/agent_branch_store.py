"""子智能体分支与可恢复运行 · repository 层（迁移 044 · 0.3.0 S0）。

Design: docs/design/agent-branches.md
Contract: docs/contracts/api-v1.yaml（``AgentBranch`` / ``AgentBranchDetail`` / ``AgentBranchAudit``）

职责边界（S0）：

- **只做持久化**：分支 / run / attempt / checkpoint / effect / event / handoff / merge
  的读写封装。生命周期引擎（claim / lease 续租 / resume / 状态机迁移）是 S1 的事，
  本模块**不**提供「推进状态」的自动化 —— :func:`update_run` 等只做 CAS 写 + 白名单列。
- **状态写入是 CAS**：带 ``expected_version`` 时版本不匹配 ⇒ :class:`VersionConflict`；
  ``version`` 每次更新 +1（契约里 API 用它做乐观并发）。
- **时间一律毫秒整数**（``*_at_ms``），由调用方注入 ``now_ms`` 以便测试确定性。
- **JSON 列**（``*_json``）对外投影成**解码后的对象**（键名去掉 ``_json``），
  写入口传入 Python 对象。坏 JSON 读侧降级成默认值，不抛。
- **提交权**：写函数自己 ``conn.commit()``（与 ``gate_results.record_decision`` 同约定）；
  调用方要事务组合时传 ``commit=False``，自行提交/回滚。
- **旧库兼容**：所有读函数在表/列缺失时返回空结果（:mod:`_sqlite_guard` 纪律），
  绝不 ``OperationalError`` —— 044 之前的老库上读路径照常可用。
"""

from __future__ import annotations

import secrets
import sqlite3
from typing import Any, Iterable, Mapping

from shepherd.flow import _sqlite_guard as guard

# ── 枚举（与 044 DDL 的 CHECK 同真源；改一处要改两处） ────────────────────

BRANCH_STATES: tuple[str, ...] = (
    "open",
    "submitted",
    "changes_requested",
    "accepted",
    "conflicted",
    "merged",
    "discarded",
)
ACCEPTANCE_STATES: tuple[str, ...] = (
    "not_required",
    "pending",
    "accepted",
    "rejected",
    "superseded",
)
COORDINATION_MODES: tuple[str, ...] = ("solo", "team")
RUN_KINDS: tuple[str, ...] = ("cron", "subagent", "manual")
RUN_TRIGGER_KINDS: tuple[str, ...] = ("scheduled", "manual", "subagent", "retry", "resume")
RUN_MODES: tuple[str, ...] = ("live", "dry_run")
RUN_STATUSES: tuple[str, ...] = (
    "queued",
    "running",
    "waiting",
    "interrupted",
    "succeeded",
    "failed",
    "cancelled",
)
RUN_TERMINAL_STATUSES: tuple[str, ...] = ("succeeded", "failed", "cancelled")
WAITING_REASONS: tuple[str, ...] = ("", "needs_input", "approval", "budget_exhausted")
ESCALATION_STATES: tuple[str, ...] = ("off", "open", "resolved", "suppressed")
ROUTE_KINDS: tuple[str, ...] = ("", "builtin", "profile", "adhoc")
CONTEXT_MODES: tuple[str, ...] = ("", "spawn", "fork")
ATTEMPT_STATUSES: tuple[str, ...] = (
    "active",
    "succeeded",
    "failed",
    "interrupted",
    "stale",
    "cancelled",
)
ATTEMPT_TRIGGER_KINDS: tuple[str, ...] = ("start", "resume", "reclaim")
CHECKPOINT_KINDS: tuple[str, ...] = ("step", "effect", "manual", "dry_run")
CHECKPOINT_STATUSES: tuple[str, ...] = ("prepared", "verified", "invalid")
EFFECT_STATUSES: tuple[str, ...] = ("intent", "confirmed", "not_applied", "unknown")
#: 0.3.0 · S2c2 · run 指令消息的 kind / status（与迁移 047 的 CHECK 一致）。
MESSAGE_KINDS: tuple[str, ...] = ("instruction", "note")
MESSAGE_STATUSES: tuple[str, ...] = ("queued", "delivered", "acked")
MERGE_STATUSES: tuple[str, ...] = ("applied", "conflict", "failed", "revalidation_required")
HANDOFF_EVIDENCE_LEVELS: tuple[str, ...] = ("verified", "declared")
HANDOFF_STATES: tuple[str, ...] = (
    "submitted",
    "accepted",
    "rejected",
    "undecidable",
    "superseded",
)
ASSIGNEE_KINDS: tuple[str, ...] = ("", "human", "agent")
#: 验收任务自身状态（与 044 的 ``acceptance_tasks.state`` CHECK 一致）。
ACCEPTANCE_TASK_STATES: tuple[str, ...] = ("open", "in_review", "done", "cancelled", "superseded")
#: 045 · 分支环境状态（``baseline`` / ``pending`` / ``verified`` / ``failed`` / ``drift``）。
ENV_STATES: tuple[str, ...] = ("baseline", "pending", "verified", "failed", "drift")


class StoreError(ValueError):
    """repository 层入参 / 状态错误（接口层映射成 400 / 409）。"""


class VersionConflict(StoreError):
    """CAS 写冲突：``expected_version`` 与库里的 ``version`` 不一致。"""


class NotFound(StoreError):
    """目标行不存在。"""


# ── ID（``<prefix>_`` + 26 位 Crockford Base32 ULID） ─────────────────────

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_ID_PREFIXES: dict[str, str] = {
    "branch": "ab_",
    "run": "ar_",
    "attempt": "ara_",
    "checkpoint": "acp_",
    "effect": "aef_",
    "event": "aev_",
    "merge": "abm_",
    "wake": "awi_",
    "message": "arm_",
    "acceptance": "acc-",
}


def _ulid(prefix: str, now_ms: int) -> str:
    """48-bit 毫秒时间 + 80-bit 随机数 ⇒ 26 字符 ULID（时间有序，同 ms 内随机）。"""
    value = ((int(now_ms) & ((1 << 48) - 1)) << 80) | int.from_bytes(
        secrets.token_bytes(10), "big"
    )
    chars = [_CROCKFORD[value & 31]]
    value >>= 5
    # 26 位：低位在前填，最后反转 ⇒ 字典序 = 时间序
    for _ in range(25):
        chars.append(_CROCKFORD[value & 31])
        value >>= 5
    chars.reverse()
    return prefix + "".join(chars)


def _new_id(kind: str, now_ms: int) -> str:
    return _ulid(_ID_PREFIXES[kind], now_ms)


def new_branch_id(now_ms: int | None = None) -> str:
    return _new_id("branch", int(now_ms if now_ms is not None else guard.now_ms()))


def new_run_id(now_ms: int | None = None) -> str:
    return _new_id("run", int(now_ms if now_ms is not None else guard.now_ms()))


def new_attempt_id(now_ms: int | None = None) -> str:
    return _new_id("attempt", int(now_ms if now_ms is not None else guard.now_ms()))


def new_checkpoint_id(now_ms: int | None = None) -> str:
    return _new_id("checkpoint", int(now_ms if now_ms is not None else guard.now_ms()))


def new_effect_id(now_ms: int | None = None) -> str:
    return _new_id("effect", int(now_ms if now_ms is not None else guard.now_ms()))


def new_event_id(now_ms: int | None = None) -> str:
    return _new_id("event", int(now_ms if now_ms is not None else guard.now_ms()))


def new_merge_id(now_ms: int | None = None) -> str:
    return _new_id("merge", int(now_ms if now_ms is not None else guard.now_ms()))


def new_wake_id(now_ms: int | None = None) -> str:
    return _new_id("wake", int(now_ms if now_ms is not None else guard.now_ms()))


def new_message_id(now_ms: int | None = None) -> str:
    return _new_id("message", int(now_ms if now_ms is not None else guard.now_ms()))


def new_acceptance_id(now_ms: int | None = None) -> str:
    return _new_id("acceptance", int(now_ms if now_ms is not None else guard.now_ms()))


# ── 行 → 对外投影（键名去 ``_json``、值解码；缺列 ⇒ 默认值） ─────────────


def _keys(row: Any) -> set[str]:
    """行有哪些列。

    🔴 必须走 ``row.keys()``：``sqlite3.Row`` 的 ``in`` 判的是**值**不是列名
    （``"name" in row`` 为假 ⇒ 全部字段读成默认值），这是踩过的坑。
    """
    try:
        return set(row.keys())
    except Exception:
        return set(row)


def _has(row: Any, name: str) -> bool:
    return name in _keys(row)


def _text(row: Any, name: str, default: str = "") -> str:
    if not _has(row, name):
        return default
    value = row[name]
    return default if value is None else str(value)


def _opt_text(row: Any, name: str) -> str | None:
    if not _has(row, name):
        return None
    value = row[name]
    return None if value is None or str(value) == "" else str(value)


def _int(row: Any, name: str, default: int = 0) -> int:
    if not _has(row, name):
        return default
    try:
        return int(row[name] if row[name] is not None else default)
    except (TypeError, ValueError):
        return default


def _opt_int(row: Any, name: str) -> int | None:
    if not _has(row, name):
        return None
    value = row[name]
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _json(row: Any, name: str, default: Any) -> Any:
    """``<name>_json`` 列 → 解码对象；列缺失 / 坏 JSON ⇒ ``default``。"""
    column = f"{name}_json"
    if not _has(row, column):
        return default
    value = guard.loads(row[column], default)
    return value if value is not None else default


def branch_to_dict(row: Any) -> dict[str, Any]:
    """``agent_branches`` 行 → 契约 ``AgentBranch``。"""
    keys = _keys(row)
    text = row["branch_id"] if "branch_id" in keys else ""
    return {
        "branch_id": str(text or ""),
        "name": _text(row, "name"),
        "project_id": _opt_text(row, "project_id"),
        "base_branch_id": _opt_text(row, "base_branch_id"),
        "base_commit": _text(row, "base_commit"),
        "base_snapshot_commit": _text(row, "base_snapshot_commit"),
        "base_checkpoint_id": _opt_text(row, "base_checkpoint_id"),
        "base_context_digest": _text(row, "base_context_digest"),
        "base_preset_id": _text(row, "base_preset_id"),
        "preset_generation": _int(row, "preset_generation"),
        "profile_id": _opt_text(row, "profile_id"),
        "file_scope": _json(row, "file_scope", []),
        "workspace_ref": _text(row, "workspace_ref"),
        "state": _text(row, "state"),
        "current_run_id": _opt_text(row, "current_run_id"),
        "head_commit": _text(row, "head_commit"),
        "acceptance_state": _text(row, "acceptance_state", "not_required"),
        "accepted_head_commit": _text(row, "accepted_head_commit"),
        "accepted_patch_digest": _text(row, "accepted_patch_digest"),
        "merged_head_commit": _text(row, "merged_head_commit"),
        "merge_target_ref": _text(row, "merge_target_ref"),
        "coordination_mode": _text(row, "coordination_mode", "solo"),
        "issue_id": _opt_text(row, "issue_id"),
        "task_id": _opt_text(row, "task_id"),
        "env_recipe_ref": _text(row, "env_recipe_ref"),
        "env_fingerprint": _json(row, "env_fingerprint", {}),
        "env_state": _text(row, "env_state", "baseline"),
        "env_verified_at_ms": _opt_int(row, "env_verified_at_ms"),
        "created_by_uid": _text(row, "created_by_uid"),
        "created_by_run_id": _opt_text(row, "created_by_run_id"),
        "created_at_ms": _int(row, "created_at_ms"),
        "updated_at_ms": _int(row, "updated_at_ms"),
        "version": _int(row, "version", 1),
    }


def run_to_dict(row: Any) -> dict[str, Any]:
    """``agent_runs`` 行 → 契约 ``AgentRun``。"""
    return {
        "run_id": _text(row, "run_id"),
        "kind": _text(row, "kind"),
        "trigger_kind": _text(row, "trigger_kind"),
        "mode": _text(row, "mode", "live"),
        "parent_run_id": _opt_text(row, "parent_run_id"),
        "root_run_id": _text(row, "root_run_id"),
        "depth": _int(row, "depth"),
        "spawn_key": _opt_text(row, "spawn_key"),
        "owner_profile": _text(row, "owner_profile"),
        "owner_uid": _text(row, "owner_uid"),
        "project_id": _opt_text(row, "project_id"),
        "source_job_id": _opt_text(row, "source_job_id"),
        "source_task_id": _opt_text(row, "source_task_id"),
        "source_run_id": _opt_text(row, "source_run_id"),
        "status": _text(row, "status"),
        "version": _int(row, "version", 1),
        "active_attempt_id": _opt_text(row, "active_attempt_id"),
        "current_checkpoint_id": _opt_text(row, "current_checkpoint_id"),
        "definition_digest": _text(row, "definition_digest"),
        "budget": _json(row, "budget", {}),
        "used": _json(row, "used", {}),
        "acceptance_state": _text(row, "acceptance_state", "not_required"),
        "acceptance_ref": _text(row, "acceptance_ref"),
        "escalation_state": _text(row, "escalation_state", "off"),
        "escalation_issue_id": _text(row, "escalation_issue_id"),
        "cancel_requested_at_ms": _opt_int(row, "cancel_requested_at_ms"),
        "paused_at_ms": _opt_int(row, "paused_at_ms"),
        "waiting_reason": _text(row, "waiting_reason"),
        "last_heartbeat_at_ms": _opt_int(row, "last_heartbeat_at_ms"),
        "error_code": _text(row, "error_code"),
        "error_summary": _text(row, "error_summary"),
        "created_at_ms": _int(row, "created_at_ms"),
        "started_at_ms": _opt_int(row, "started_at_ms"),
        "ended_at_ms": _opt_int(row, "ended_at_ms"),
        "created_by_uid": _text(row, "created_by_uid"),
        "request_id": _text(row, "request_id"),
        "branch_id": _opt_text(row, "branch_id"),
        "role": _text(row, "role", "executor"),
        "review_of_branch_id": _opt_text(row, "review_of_branch_id"),
        "route_id": _text(row, "route_id"),
        "route_kind": _text(row, "route_kind"),
        "route_snapshot": _json(row, "route_snapshot", {}),
        "overrides": _json(row, "overrides", {}),
        "llm_provider": _text(row, "llm_provider"),
        "llm_model": _text(row, "llm_model"),
        "context_mode": _text(row, "context_mode"),
        "context_manifest": _json(row, "context_manifest", {}),
    }


def attempt_to_dict(row: Any) -> dict[str, Any]:
    return {
        "attempt_id": _text(row, "attempt_id"),
        "run_id": _text(row, "run_id"),
        "attempt_no": _int(row, "attempt_no"),
        "status": _text(row, "status"),
        "trigger_kind": _text(row, "trigger_kind"),
        "worker_id": _text(row, "worker_id"),
        "lease_expires_at_ms": _opt_int(row, "lease_expires_at_ms"),
        "heartbeat_at_ms": _opt_int(row, "heartbeat_at_ms"),
        "started_at_ms": _int(row, "started_at_ms"),
        "ended_at_ms": _opt_int(row, "ended_at_ms"),
        "resume_from_checkpoint_id": _opt_text(row, "resume_from_checkpoint_id"),
        "resume_request_id": _opt_text(row, "resume_request_id"),
        "error_code": _text(row, "error_code"),
        "error_summary": _text(row, "error_summary"),
    }


def checkpoint_to_dict(row: Any) -> dict[str, Any]:
    return {
        "checkpoint_id": _text(row, "checkpoint_id"),
        "run_id": _text(row, "run_id"),
        "attempt_id": _text(row, "attempt_id"),
        "seq": _int(row, "seq"),
        "step_key": _text(row, "step_key"),
        "kind": _text(row, "kind"),
        "status": _text(row, "status"),
        "state": _json(row, "state", {}),
        "state_ref": _text(row, "state_ref"),
        "state_digest": _text(row, "state_digest"),
        "definition_digest": _text(row, "definition_digest"),
        "idempotency_key": _text(row, "idempotency_key"),
        "created_at_ms": _int(row, "created_at_ms"),
        "verified_at_ms": _opt_int(row, "verified_at_ms"),
        "verified_by_uid": _text(row, "verified_by_uid"),
    }


def effect_to_dict(row: Any) -> dict[str, Any]:
    return {
        "effect_id": _text(row, "effect_id"),
        "run_id": _text(row, "run_id"),
        "checkpoint_id": _opt_text(row, "checkpoint_id"),
        "step_key": _text(row, "step_key"),
        "effect_key": _text(row, "effect_key"),
        "kind": _text(row, "kind"),
        "target_ref": _text(row, "target_ref"),
        "status": _text(row, "status"),
        "idempotency_key": _text(row, "idempotency_key"),
        "evidence_ref": _text(row, "evidence_ref"),
        "reconciled_by_uid": _text(row, "reconciled_by_uid"),
        "reconciled_at_ms": _opt_int(row, "reconciled_at_ms"),
        "created_at_ms": _int(row, "created_at_ms"),
        "updated_at_ms": _int(row, "updated_at_ms"),
    }


def event_to_dict(row: Any) -> dict[str, Any]:
    return {
        "event_id": _text(row, "event_id"),
        "run_id": _text(row, "run_id"),
        "seq": _int(row, "seq"),
        "event_type": _text(row, "event_type"),
        "actor_uid": _text(row, "actor_uid"),
        "payload": _json(row, "payload", {}),
        "created_at_ms": _int(row, "created_at_ms"),
    }


def wake_to_dict(row: Any) -> dict[str, Any]:
    return {
        "wake_id": _text(row, "wake_id"),
        "run_id": _text(row, "run_id"),
        "source_run_id": _text(row, "source_run_id"),
        "event_id": _text(row, "event_id"),
        "kind": _text(row, "kind"),
        "payload": _json(row, "payload", {}),
        "created_at_ms": _int(row, "created_at_ms"),
        "consumed_at_ms": _opt_int(row, "consumed_at_ms"),
        "acked_at_ms": _opt_int(row, "acked_at_ms"),
    }


def message_to_dict(row: Any) -> dict[str, Any]:
    return {
        "message_id": _text(row, "message_id"),
        "run_id": _text(row, "run_id"),
        "sender_uid": _text(row, "sender_uid"),
        "kind": _text(row, "kind", "instruction"),
        "body": _text(row, "body"),
        "status": _text(row, "status", "queued"),
        "request_id": _text(row, "request_id"),
        "created_at_ms": _int(row, "created_at_ms"),
        "delivered_at_ms": _opt_int(row, "delivered_at_ms"),
        "delivered_checkpoint_id": _opt_text(row, "delivered_checkpoint_id"),
        "acked_at_ms": _opt_int(row, "acked_at_ms"),
    }


def merge_to_dict(row: Any) -> dict[str, Any]:
    return {
        "merge_id": _text(row, "merge_id"),
        "branch_id": _text(row, "branch_id"),
        "target_ref": _text(row, "target_ref"),
        "target_old_commit": _text(row, "target_old_commit"),
        "target_new_commit": _text(row, "target_new_commit"),
        "base_commit": _text(row, "base_commit"),
        "pre_rebase_head": _text(row, "pre_rebase_head"),
        "rebased_head": _text(row, "rebased_head"),
        "strategy": _text(row, "strategy", "rebase"),
        "status": _text(row, "status"),
        "conflict_files": _json(row, "conflict_files", []),
        "post_rebase_verify_ref": _text(row, "post_rebase_verify_ref"),
        "acceptance_id": _text(row, "acceptance_id"),
        "actor_uid": _text(row, "actor_uid"),
        "request_id": _text(row, "request_id"),
        "created_at_ms": _int(row, "created_at_ms"),
    }


def handoff_to_dict(row: Any) -> dict[str, Any]:
    """``delivery_manifests`` 行的 agent-run 视图（旧 task 字段保留为缺省值）。"""
    return {
        "delivery_id": _text(row, "delivery_id"),
        "source_kind": _text(row, "source_kind", "task_delivery"),
        "task_id": _opt_text(row, "task_id"),
        "agent_run_id": _opt_text(row, "agent_run_id"),
        "branch_id": _opt_text(row, "branch_id"),
        "artifacts": _json(row, "artifacts", []),
        "env": _json(row, "env", {}),
        "commands": _json(row, "commands", []),
        "manifest_digest": _text(row, "manifest_digest"),
        "evidence_level": _text(row, "evidence_level", "verified"),
        "submitted_by_uid": _text(row, "submitted_by_uid"),
        "submitted_at_ms": _int(row, "submitted_at_ms"),
        "state": _text(row, "state"),
        "base_commit": _text(row, "base_commit"),
        "snapshot_commit": _text(row, "snapshot_commit"),
        "head_commit": _text(row, "head_commit"),
        "patch_digest": _text(row, "patch_digest"),
        "env_fingerprint": _json(row, "env_fingerprint", {}),
        "context_delta_ref": _text(row, "context_delta_ref"),
        "manifest": _json(row, "manifest", {}),
    }


def acceptance_to_dict(row: Any) -> dict[str, Any]:
    keys = _keys(row)
    state = _text(row, "state")
    kind = _text(row, "assignee_kind")
    return {
        "acceptance_id": _text(row, "acceptance_id"),
        "delivery_id": _text(row, "delivery_id"),
        "criteria_version": _text(row, "criteria_version"),
        "assignee_uid": _text(row, "assignee_uid"),
        "assignee_kind": kind,
        "assignee_ref": _text(row, "assignee_ref"),
        "grant": _json(row, "grant", {}),
        "state": state,
        "verdict": _opt_text(row, "verdict") if "verdict" in keys else None,
        "self_review": bool(_int(row, "self_review")),
        "evidence": _json(row, "evidence", {}),
        "created_at_ms": _int(row, "created_at_ms"),
        "decided_at_ms": _opt_int(row, "decided_at_ms"),
    }


# ── 可见性（owner 隔离 · 设计 §5：只返回 owner-scoped 数据） ──────────────


def branch_visibility_clause(alias: str = "b") -> tuple[str, tuple[Any, ...]]:
    """分支可见性 SQL 片段 + 参数（占位符 3 个，都是 viewer uid）。

    可见 ⇔ ``created_by_uid == viewer``，或该分支挂着一条
    ``owner_uid == viewer`` / ``created_by_uid == viewer`` 的 run。
    不因「看得到子分支」而扩权，也不提供跨 owner 全局列表。
    ``agent_runs`` 表缺失（044 之前的库）⇒ 子查询退化成恒假（外层没建表时压根不会查）。
    """
    sub = (
        f"EXISTS (SELECT 1 FROM agent_runs vr WHERE vr.branch_id = {alias}.branch_id"
        " AND (vr.owner_uid = ? OR vr.created_by_uid = ?))"
    )
    return f"({alias}.created_by_uid = ? OR {sub})", (None, None, None)


# ── 事务助手 ──────────────────────────────────────────────────────────────


def _commit(conn: sqlite3.Connection, commit: bool) -> None:
    if commit:
        conn.commit()


def _insert_row(conn: sqlite3.Connection, table: str, values: Mapping[str, Any]) -> None:
    """按 ``{列: 值}`` 组装 INSERT —— 列与占位符由同一份 dict 生成，不可能错位。"""
    columns = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    conn.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({marks})", tuple(values.values())
    )


def _require_table(conn: sqlite3.Connection, name: str, *, commit: bool = True) -> bool:
    """写前预检；表不存在 ⇒ ``StoreError``（旧库上写操作必须显式失败，不静默丢数据）。"""
    if guard.has_table(conn, name):
        return True
    raise StoreError(f"table_not_ready:{name}")


def _check_choice(field: str, value: Any, allowed: Iterable[str], *, allow_empty: bool = False) -> str:
    text = "" if value is None else str(value)
    options = tuple(allowed)
    if text == "" and allow_empty:
        return text
    if text not in options:
        raise StoreError(f"invalid_{field}:{text}")
    return text


# ═══════════════════════════════════════════════════════════════════════
# 分支（agent_branches）
# ═══════════════════════════════════════════════════════════════════════


def create_branch(
    conn: sqlite3.Connection,
    *,
    name: str = "",
    project_id: str | None = None,
    base_branch_id: str | None = None,
    base_commit: str = "",
    base_snapshot_commit: str = "",
    base_checkpoint_id: str | None = None,
    base_context_digest: str = "",
    base_preset_id: str = "",
    preset_generation: int = 0,
    profile_id: str | None = None,
    file_scope: Iterable[str] | None = None,
    workspace_ref: str = "",
    coordination_mode: str = "solo",
    issue_id: str | None = None,
    task_id: str | None = None,
    env_recipe_ref: str = "",
    env_fingerprint: Mapping[str, Any] | None = None,
    env_state: str = "baseline",
    env_verified_at_ms: int | None = None,
    created_by_uid: str = "",
    created_by_run_id: str | None = None,
    state: str = "open",
    acceptance_state: str = "not_required",
    head_commit: str = "",
    branch_id: str | None = None,
    now_ms: int | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """新建分支（state 默认 ``open``，version=1）。"""
    _require_table(conn, "agent_branches")
    mode = _check_choice("coordination_mode", coordination_mode or "solo", COORDINATION_MODES)
    state_value = _check_choice("state", state or "open", BRANCH_STATES)
    acceptance = _check_choice(
        "acceptance_state", acceptance_state or "not_required", ACCEPTANCE_STATES
    )
    env_state_value = _check_choice("env_state", env_state or "baseline", ENV_STATES)
    stamp = int(now_ms if now_ms is not None else guard.now_ms())
    bid = branch_id or _new_id("branch", stamp)
    scope = [str(item) for item in (file_scope or [])]
    _insert_row(
        conn,
        "agent_branches",
        {
            "branch_id": bid,
            "name": name,
            "project_id": project_id or None,
            "base_branch_id": base_branch_id or None,
            "base_commit": base_commit,
            "base_snapshot_commit": base_snapshot_commit,
            "base_checkpoint_id": base_checkpoint_id or None,
            "base_context_digest": base_context_digest,
            "base_preset_id": base_preset_id,
            "preset_generation": int(preset_generation),
            "profile_id": profile_id or None,
            "file_scope_json": guard.dumps(scope),
            "workspace_ref": workspace_ref,
            "state": state_value,
            "head_commit": head_commit,
            "acceptance_state": acceptance,
            "accepted_head_commit": "",
            "accepted_patch_digest": "",
            "merged_head_commit": "",
            "merge_target_ref": "",
            "coordination_mode": mode,
            "issue_id": issue_id or None,
            "task_id": task_id or None,
            "env_recipe_ref": env_recipe_ref,
            "env_fingerprint_json": guard.dumps(dict(env_fingerprint or {})),
            "env_state": env_state_value,
            "env_verified_at_ms": env_verified_at_ms,
            "created_by_uid": created_by_uid,
            "created_by_run_id": created_by_run_id or None,
            "created_at_ms": stamp,
            "updated_at_ms": stamp,
            "version": 1,
        },
    )
    _commit(conn, commit)
    row = get_branch(conn, bid)
    assert row is not None  # 刚写入
    return row


def get_branch(conn: sqlite3.Connection, branch_id: str) -> dict[str, Any] | None:
    if not guard.has_table(conn, "agent_branches"):
        return None
    row = conn.execute(
        "SELECT * FROM agent_branches WHERE branch_id = ?", (str(branch_id or ""),)
    ).fetchone()
    return branch_to_dict(row) if row is not None else None


def get_visible_branch(
    conn: sqlite3.Connection, branch_id: str, viewer_uid: str
) -> dict[str, Any] | None:
    """按 owner 可见性取分支（不可见与不存在同路 ⇒ ``None``）。"""
    if not guard.has_table(conn, "agent_branches"):
        return None
    visibility, _ = branch_visibility_clause("b")
    row = conn.execute(
        f"SELECT b.* FROM agent_branches b WHERE b.branch_id = ? AND {visibility} LIMIT 1",
        (str(branch_id or ""), str(viewer_uid or ""), str(viewer_uid or ""), str(viewer_uid or "")),
    ).fetchone()
    return branch_to_dict(row) if row is not None else None


def list_branches(
    conn: sqlite3.Connection,
    *,
    owner_uid: str | None = None,
    state: str | None = None,
    project_id: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """平铺列表（新 → 旧）。``owner_uid`` 给了就套 owner 隔离。API 分页在 reads.py。"""
    if not guard.has_table(conn, "agent_branches"):
        return []
    clauses: list[str] = []
    params: list[Any] = []
    if owner_uid is not None:
        clause, _ = branch_visibility_clause("b")
        clauses.append(clause)
        params.extend([owner_uid, owner_uid, owner_uid])
    if state:
        clauses.append("b.state = ?")
        params.append(str(state))
    if project_id:
        clauses.append("b.project_id = ?")
        params.append(str(project_id))
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        "SELECT b.* FROM agent_branches b" + where
        + " ORDER BY b.created_at_ms DESC, b.branch_id DESC LIMIT ?",
        (*params, max(1, int(limit))),
    ).fetchall()
    return [branch_to_dict(row) for row in rows]


#: :func:`update_branch` 允许写的列（白名单；其余列一律拒绝，绝不拼进 SQL）。
_BRANCH_UPDATABLE: frozenset[str] = frozenset(
    {
        "name",
        "project_id",
        "base_commit",
        "base_snapshot_commit",
        "base_checkpoint_id",
        "base_context_digest",
        "workspace_ref",
        "state",
        "current_run_id",
        "head_commit",
        "acceptance_state",
        "accepted_head_commit",
        "accepted_patch_digest",
        "merged_head_commit",
        "merge_target_ref",
        "coordination_mode",
        "env_recipe_ref",
        "env_fingerprint",
        "env_state",
        "env_verified_at_ms",
    }
)
#: JSON 列编码：``file_scope`` 是字符串数组；``env_fingerprint`` 是对象。
_BRANCH_JSON_COLUMNS: frozenset[str] = frozenset({"file_scope", "env_fingerprint"})
_BRANCH_CHOICES: dict[str, tuple[tuple[str, ...], bool]] = {
    "state": (BRANCH_STATES, False),
    "acceptance_state": (ACCEPTANCE_STATES, False),
    "coordination_mode": (COORDINATION_MODES, False),
    "env_state": (ENV_STATES, False),
}


def update_branch(
    conn: sqlite3.Connection,
    branch_id: str,
    *,
    expected_version: int | None = None,
    now_ms: int | None = None,
    commit: bool = True,
    **fields: Any,
) -> dict[str, Any]:
    """CAS 更新分支（``version`` +1）。未知列 / 非法枚举 ⇒ :class:`StoreError`。"""
    _require_table(conn, "agent_branches")
    current = get_branch(conn, branch_id)
    if current is None:
        raise NotFound(f"branch_not_found:{branch_id}")
    if expected_version is not None and int(expected_version) != int(current["version"]):
        raise VersionConflict(
            f"branch_version_conflict:{branch_id}:{current['version']}"
        )
    sets: list[str] = []
    params: list[Any] = []
    for key, value in fields.items():
        if key in _BRANCH_JSON_COLUMNS:
            sets.append(f"{key}_json = ?")
            if key == "env_fingerprint":
                if value is not None and not isinstance(value, Mapping):
                    raise StoreError("invalid_env_fingerprint:object_required")
                params.append(guard.dumps(dict(value or {})))
            else:
                params.append(guard.dumps([str(item) for item in (value or [])]))
            continue
        if key not in _BRANCH_UPDATABLE:
            raise StoreError(f"unknown_branch_field:{key}")
        if key in _BRANCH_CHOICES:
            allowed, allow_empty = _BRANCH_CHOICES[key]
            value = _check_choice(key, value, allowed, allow_empty=allow_empty)
        sets.append(f"{key} = ?")
        params.append(value)
    stamp = int(now_ms if now_ms is not None else guard.now_ms())
    sets.append("updated_at_ms = ?")
    params.append(stamp)
    sets.append("version = version + 1")
    params.extend([str(branch_id), int(current["version"])])
    cursor = conn.execute(
        f"UPDATE agent_branches SET {', '.join(sets)} WHERE branch_id = ? AND version = ?",
        tuple(params),
    )
    if cursor.rowcount != 1:
        raise VersionConflict(f"branch_version_conflict:{branch_id}")
    _commit(conn, commit)
    row = get_branch(conn, branch_id)
    assert row is not None
    return row


# ═══════════════════════════════════════════════════════════════════════
# Run（agent_runs）
# ═══════════════════════════════════════════════════════════════════════


def create_run(
    conn: sqlite3.Connection,
    *,
    kind: str,
    trigger_kind: str,
    run_id: str | None = None,
    mode: str = "live",
    parent_run_id: str | None = None,
    root_run_id: str | None = None,
    depth: int | None = None,
    spawn_key: str | None = None,
    owner_profile: str = "",
    owner_uid: str = "",
    project_id: str | None = None,
    source_job_id: str | None = None,
    source_task_id: str | None = None,
    source_run_id: str | None = None,
    status: str = "queued",
    branch_id: str | None = None,
    role: str = "executor",
    review_of_branch_id: str | None = None,
    route_id: str = "",
    route_kind: str = "",
    route_snapshot: Mapping[str, Any] | None = None,
    overrides: Mapping[str, Any] | None = None,
    llm_provider: str = "",
    llm_model: str = "",
    context_mode: str = "",
    context_manifest: Mapping[str, Any] | None = None,
    definition_digest: str = "",
    budget: Mapping[str, Any] | None = None,
    used: Mapping[str, Any] | None = None,
    created_by_uid: str = "",
    request_id: str = "",
    now_ms: int | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """新建 run（``root_run_id`` 缺省 = 自己；子 run 未给则取父的 root）。"""
    _require_table(conn, "agent_runs")
    kind_value = _check_choice("kind", kind, RUN_KINDS)
    trigger_value = _check_choice("trigger_kind", trigger_kind, RUN_TRIGGER_KINDS)
    mode_value = _check_choice("mode", mode or "live", RUN_MODES)
    status_value = _check_choice("status", status or "queued", RUN_STATUSES)
    route_value = _check_choice("route_kind", route_kind, ROUTE_KINDS, allow_empty=True)
    context_value = _check_choice("context_mode", context_mode, CONTEXT_MODES, allow_empty=True)
    stamp = int(now_ms if now_ms is not None else guard.now_ms())
    rid = run_id or _new_id("run", stamp)
    root = root_run_id
    resolved_depth = depth
    if parent_run_id:
        parent = get_run(conn, parent_run_id) if (not root or resolved_depth is None) else None
        if parent is not None:
            root = root or str(parent["root_run_id"])
            if resolved_depth is None:
                resolved_depth = int(parent["depth"]) + 1
    if not root:
        root = rid
    if resolved_depth is None:
        resolved_depth = 0
    _insert_row(
        conn,
        "agent_runs",
        {
            "run_id": rid,
            "kind": kind_value,
            "trigger_kind": trigger_value,
            "mode": mode_value,
            "parent_run_id": parent_run_id or None,
            "root_run_id": root,
            "depth": int(resolved_depth),
            "spawn_key": spawn_key or None,
            "owner_profile": owner_profile,
            "owner_uid": owner_uid,
            "project_id": project_id or None,
            "source_job_id": source_job_id or None,
            "source_task_id": source_task_id or None,
            "source_run_id": source_run_id or None,
            "status": status_value,
            "version": 1,
            "definition_digest": definition_digest,
            "budget_json": guard.dumps(dict(budget or {})),
            "used_json": guard.dumps(dict(used or {})),
            "acceptance_state": "not_required",
            "acceptance_ref": "",
            "escalation_state": "off",
            "escalation_issue_id": "",
            "waiting_reason": "",
            "error_code": "",
            "error_summary": "",
            "created_at_ms": stamp,
            "created_by_uid": created_by_uid,
            "request_id": request_id,
            "branch_id": branch_id or None,
            "role": role or "executor",
            "review_of_branch_id": review_of_branch_id or None,
            "route_id": route_id,
            "route_kind": route_value,
            "route_snapshot_json": guard.dumps(dict(route_snapshot or {})),
            "overrides_json": guard.dumps(dict(overrides or {})),
            "llm_provider": llm_provider,
            "llm_model": llm_model,
            "context_mode": context_value,
            "context_manifest_json": guard.dumps(dict(context_manifest or {})),
        },
    )
    _commit(conn, commit)
    row = get_run(conn, rid)
    assert row is not None
    return row


def get_run(conn: sqlite3.Connection, run_id: str) -> dict[str, Any] | None:
    if not guard.has_table(conn, "agent_runs"):
        return None
    row = conn.execute(
        "SELECT * FROM agent_runs WHERE run_id = ?", (str(run_id or ""),)
    ).fetchone()
    return run_to_dict(row) if row is not None else None


def list_runs(
    conn: sqlite3.Connection,
    *,
    branch_id: str | None = None,
    parent_run_id: str | None = None,
    root_run_id: str | None = None,
    owner_uid: str | None = None,
    status: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """平铺列表（新 → 旧）。"""
    if not guard.has_table(conn, "agent_runs"):
        return []
    clauses: list[str] = []
    params: list[Any] = []
    for column, value in (
        ("branch_id", branch_id),
        ("parent_run_id", parent_run_id),
        ("root_run_id", root_run_id),
        ("owner_uid", owner_uid),
        ("status", status),
    ):
        if value is not None and str(value) != "":
            clauses.append(f"{column} = ?")
            params.append(str(value))
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        "SELECT * FROM agent_runs" + where
        + " ORDER BY created_at_ms DESC, run_id DESC LIMIT ?",
        (*params, max(1, int(limit))),
    ).fetchall()
    return [run_to_dict(row) for row in rows]


#: :func:`update_run` 白名单。
_RUN_UPDATABLE: frozenset[str] = frozenset(
    {
        "status",
        "active_attempt_id",
        "current_checkpoint_id",
        "definition_digest",
        "acceptance_state",
        "acceptance_ref",
        "escalation_state",
        "escalation_issue_id",
        "cancel_requested_at_ms",
        "paused_at_ms",
        "waiting_reason",
        "last_heartbeat_at_ms",
        "error_code",
        "error_summary",
        "started_at_ms",
        "ended_at_ms",
        "branch_id",
        "role",
        "route_id",
        "route_kind",
        "llm_provider",
        "llm_model",
        "context_mode",
    }
)
_RUN_JSON_COLUMNS: frozenset[str] = frozenset(
    {"budget", "used", "route_snapshot", "overrides", "context_manifest"}
)
_RUN_CHOICES: dict[str, tuple[tuple[str, ...], bool]] = {
    "status": (RUN_STATUSES, False),
    "acceptance_state": (ACCEPTANCE_STATES, False),
    "escalation_state": (ESCALATION_STATES, False),
    "waiting_reason": (WAITING_REASONS, True),
    "route_kind": (ROUTE_KINDS, True),
    "context_mode": (CONTEXT_MODES, True),
}


def update_run(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    expected_version: int | None = None,
    now_ms: int | None = None,
    commit: bool = True,
    **fields: Any,
) -> dict[str, Any]:
    """CAS 更新 run（``version`` +1）。``now_ms`` 留给调用方按需写时间列。"""
    _require_table(conn, "agent_runs")
    current = get_run(conn, run_id)
    if current is None:
        raise NotFound(f"run_not_found:{run_id}")
    if expected_version is not None and int(expected_version) != int(current["version"]):
        raise VersionConflict(f"run_version_conflict:{run_id}:{current['version']}")
    sets: list[str] = []
    params: list[Any] = []
    for key, value in fields.items():
        if key in _RUN_JSON_COLUMNS:
            sets.append(f"{key}_json = ?")
            params.append(guard.dumps(dict(value or {})))
            continue
        if key not in _RUN_UPDATABLE:
            raise StoreError(f"unknown_run_field:{key}")
        if key in _RUN_CHOICES:
            allowed, allow_empty = _RUN_CHOICES[key]
            value = _check_choice(key, value, allowed, allow_empty=allow_empty)
        sets.append(f"{key} = ?")
        params.append(value)
    sets.append("version = version + 1")
    params.extend([str(run_id), int(current["version"])])
    cursor = conn.execute(
        f"UPDATE agent_runs SET {', '.join(sets)} WHERE run_id = ? AND version = ?",
        tuple(params),
    )
    if cursor.rowcount != 1:
        raise VersionConflict(f"run_version_conflict:{run_id}")
    _commit(conn, commit)
    row = get_run(conn, run_id)
    assert row is not None
    return row


# ═══════════════════════════════════════════════════════════════════════
# Attempt（agent_attempts · append-only，每 run 至多一个 active）
# ═══════════════════════════════════════════════════════════════════════


def create_attempt(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    attempt_no: int | None = None,
    status: str = "active",
    trigger_kind: str = "start",
    worker_id: str = "",
    lease_expires_at_ms: int | None = None,
    heartbeat_at_ms: int | None = None,
    started_at_ms: int | None = None,
    resume_from_checkpoint_id: str | None = None,
    resume_request_id: str | None = None,
    attempt_id: str | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """追加一条 attempt；``attempt_no`` 缺省 = 该 run 已有序号最大值 + 1。"""
    _require_table(conn, "agent_attempts")
    status_value = _check_choice("status", status or "active", ATTEMPT_STATUSES)
    trigger_value = _check_choice("trigger_kind", trigger_kind or "start", ATTEMPT_TRIGGER_KINDS)
    stamp = int(started_at_ms if started_at_ms is not None else guard.now_ms())
    if attempt_no is None:
        row = conn.execute(
            "SELECT COALESCE(MAX(attempt_no), 0) FROM agent_attempts WHERE run_id = ?",
            (str(run_id),),
        ).fetchone()
        attempt_no = int(row[0] or 0) + 1
    aid = attempt_id or _new_id("attempt", stamp)
    _insert_row(
        conn,
        "agent_attempts",
        {
            "attempt_id": aid,
            "run_id": str(run_id),
            "attempt_no": int(attempt_no),
            "status": status_value,
            "trigger_kind": trigger_value,
            "worker_id": worker_id,
            "lease_expires_at_ms": lease_expires_at_ms,
            "heartbeat_at_ms": heartbeat_at_ms,
            "started_at_ms": stamp,
            "resume_from_checkpoint_id": resume_from_checkpoint_id or None,
            "resume_request_id": resume_request_id or None,
            "error_code": "",
            "error_summary": "",
        },
    )
    _commit(conn, commit)
    row = conn.execute(
        "SELECT * FROM agent_attempts WHERE attempt_id = ?", (aid,)
    ).fetchone()
    assert row is not None
    return attempt_to_dict(row)


def list_attempts(conn: sqlite3.Connection, run_id: str) -> list[dict[str, Any]]:
    """attempt 历史（升序）。"""
    if not guard.has_table(conn, "agent_attempts"):
        return []
    rows = conn.execute(
        "SELECT * FROM agent_attempts WHERE run_id = ? ORDER BY attempt_no",
        (str(run_id),),
    ).fetchall()
    return [attempt_to_dict(row) for row in rows]


def get_attempt(conn: sqlite3.Connection, attempt_id: str) -> dict[str, Any] | None:
    """按 ``attempt_id`` 取单条 attempt；缺表 / 不存在 ⇒ ``None``。"""
    if not guard.has_table(conn, "agent_attempts"):
        return None
    row = conn.execute(
        "SELECT * FROM agent_attempts WHERE attempt_id = ?", (str(attempt_id or ""),)
    ).fetchone()
    return attempt_to_dict(row) if row is not None else None


def get_active_attempt(conn: sqlite3.Connection, run_id: str) -> dict[str, Any] | None:
    if not guard.has_table(conn, "agent_attempts"):
        return None
    row = conn.execute(
        "SELECT * FROM agent_attempts WHERE run_id = ? AND status = 'active' LIMIT 1",
        (str(run_id),),
    ).fetchone()
    return attempt_to_dict(row) if row is not None else None


_ATTEMPT_UPDATABLE: frozenset[str] = frozenset(
    {
        "status",
        "worker_id",
        "lease_expires_at_ms",
        "heartbeat_at_ms",
        "ended_at_ms",
        "error_code",
        "error_summary",
    }
)


def update_attempt(
    conn: sqlite3.Connection,
    attempt_id: str,
    *,
    expected_status: str | None = None,
    commit: bool = True,
    **fields: Any,
) -> dict[str, Any]:
    """更新 attempt（只允许收尾 / 续租类列；``expected_status`` 做 CAS）。"""
    _require_table(conn, "agent_attempts")
    row = conn.execute(
        "SELECT * FROM agent_attempts WHERE attempt_id = ?", (str(attempt_id),)
    ).fetchone()
    if row is None:
        raise NotFound(f"attempt_not_found:{attempt_id}")
    current_status = str(row["status"] or "")
    if expected_status is not None and str(expected_status) != current_status:
        raise VersionConflict(f"attempt_status_conflict:{attempt_id}:{current_status}")
    sets: list[str] = []
    params: list[Any] = []
    for key, value in fields.items():
        if key not in _ATTEMPT_UPDATABLE:
            raise StoreError(f"unknown_attempt_field:{key}")
        if key == "status":
            value = _check_choice("status", value, ATTEMPT_STATUSES)
        sets.append(f"{key} = ?")
        params.append(value)
    if not sets:
        return attempt_to_dict(row)
    params.extend([str(attempt_id), current_status])
    cursor = conn.execute(
        f"UPDATE agent_attempts SET {', '.join(sets)}"
        " WHERE attempt_id = ? AND status = ?",
        tuple(params),
    )
    if cursor.rowcount != 1:
        raise VersionConflict(f"attempt_status_conflict:{attempt_id}")
    _commit(conn, commit)
    fresh = conn.execute(
        "SELECT * FROM agent_attempts WHERE attempt_id = ?", (str(attempt_id),)
    ).fetchone()
    assert fresh is not None
    return attempt_to_dict(fresh)


# ═══════════════════════════════════════════════════════════════════════
# Checkpoint（agent_checkpoints · 只有 verified 可 resume）
# ═══════════════════════════════════════════════════════════════════════


def create_checkpoint(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    seq: int | None = None,
    kind: str = "step",
    status: str = "prepared",
    attempt_id: str = "",
    step_key: str = "",
    state: Mapping[str, Any] | None = None,
    state_ref: str = "",
    state_digest: str = "",
    definition_digest: str = "",
    idempotency_key: str = "",
    checkpoint_id: str | None = None,
    now_ms: int | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """落一个 checkpoint（``seq`` 缺省 = 该 run 最大 seq + 1）。"""
    _require_table(conn, "agent_checkpoints")
    kind_value = _check_choice("kind", kind or "step", CHECKPOINT_KINDS)
    status_value = _check_choice("status", status or "prepared", CHECKPOINT_STATUSES)
    stamp = int(now_ms if now_ms is not None else guard.now_ms())
    if seq is None:
        row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM agent_checkpoints WHERE run_id = ?",
            (str(run_id),),
        ).fetchone()
        seq = int(row[0] or 0) + 1
    cid = checkpoint_id or _new_id("checkpoint", stamp)
    _insert_row(
        conn,
        "agent_checkpoints",
        {
            "checkpoint_id": cid,
            "run_id": str(run_id),
            "attempt_id": attempt_id,
            "seq": int(seq),
            "step_key": step_key,
            "kind": kind_value,
            "status": status_value,
            "state_json": guard.dumps(dict(state or {})),
            "state_ref": state_ref,
            "state_digest": state_digest,
            "definition_digest": definition_digest,
            "idempotency_key": idempotency_key,
            "created_at_ms": stamp,
            "verified_at_ms": None,
            "verified_by_uid": "",
        },
    )
    _commit(conn, commit)
    return get_checkpoint(conn, cid)  # type: ignore[return-value]


def get_checkpoint(conn: sqlite3.Connection, checkpoint_id: str) -> dict[str, Any] | None:
    if not guard.has_table(conn, "agent_checkpoints"):
        return None
    row = conn.execute(
        "SELECT * FROM agent_checkpoints WHERE checkpoint_id = ?", (str(checkpoint_id),)
    ).fetchone()
    return checkpoint_to_dict(row) if row is not None else None


def list_checkpoints(conn: sqlite3.Connection, run_id: str) -> list[dict[str, Any]]:
    if not guard.has_table(conn, "agent_checkpoints"):
        return []
    rows = conn.execute(
        "SELECT * FROM agent_checkpoints WHERE run_id = ? ORDER BY seq",
        (str(run_id),),
    ).fetchall()
    return [checkpoint_to_dict(row) for row in rows]


def get_checkpoint_by_idempotency_key(
    conn: sqlite3.Connection, run_id: str, idempotency_key: str
) -> dict[str, Any] | None:
    """按 ``(run_id, idempotency_key)`` 取已落盘的 checkpoint（重放幂等的唯一判据）。"""
    if not guard.has_table(conn, "agent_checkpoints"):
        return None
    key = str(idempotency_key or "")
    if not key:
        return None
    row = conn.execute(
        "SELECT * FROM agent_checkpoints WHERE run_id = ? AND idempotency_key = ?",
        (str(run_id), key),
    ).fetchone()
    return checkpoint_to_dict(row) if row is not None else None


def mark_checkpoint_verified(
    conn: sqlite3.Connection,
    checkpoint_id: str,
    *,
    verified_by_uid: str = "",
    now_ms: int | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """``prepared → verified``（只有 verified 可 resume；已 verified 幂等返回）。"""
    _require_table(conn, "agent_checkpoints")
    row = conn.execute(
        "SELECT * FROM agent_checkpoints WHERE checkpoint_id = ?", (str(checkpoint_id),)
    ).fetchone()
    if row is None:
        raise NotFound(f"checkpoint_not_found:{checkpoint_id}")
    if str(row["status"] or "") == "verified":
        return checkpoint_to_dict(row)
    stamp = int(now_ms if now_ms is not None else guard.now_ms())
    conn.execute(
        "UPDATE agent_checkpoints SET status = 'verified', verified_at_ms = ?,"
        " verified_by_uid = ? WHERE checkpoint_id = ? AND status = 'prepared'",
        (stamp, verified_by_uid, str(checkpoint_id)),
    )
    _commit(conn, commit)
    return get_checkpoint(conn, checkpoint_id)  # type: ignore[return-value]


def mark_checkpoint_invalid(
    conn: sqlite3.Connection,
    checkpoint_id: str,
    *,
    now_ms: int | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """``prepared → invalid``（仅供审计；已 verified 的 checkpoint 不可再改）。"""
    _require_table(conn, "agent_checkpoints")
    row = conn.execute(
        "SELECT * FROM agent_checkpoints WHERE checkpoint_id = ?", (str(checkpoint_id),)
    ).fetchone()
    if row is None:
        raise NotFound(f"checkpoint_not_found:{checkpoint_id}")
    if str(row["status"] or "") in ("verified", "invalid"):
        return checkpoint_to_dict(row)
    conn.execute(
        "UPDATE agent_checkpoints SET status = 'invalid'"
        " WHERE checkpoint_id = ? AND status = 'prepared'",
        (str(checkpoint_id),),
    )
    _commit(conn, commit)
    return get_checkpoint(conn, checkpoint_id)  # type: ignore[return-value]


# ═══════════════════════════════════════════════════════════════════════
# Effect（agent_effects · intent → confirmed / not_applied / unknown）
# ═══════════════════════════════════════════════════════════════════════


def record_effect_intent(
    conn: sqlite3.Connection,
    run_id: str,
    effect_key: str,
    *,
    kind: str = "",
    target_ref: str = "",
    checkpoint_id: str | None = None,
    step_key: str = "",
    idempotency_key: str = "",
    now_ms: int | None = None,
    commit: bool = True,
) -> tuple[dict[str, Any], bool]:
    """写 effect ``intent``（先写意图再执行）。返回 ``(row, created)``。

    同一 ``(run_id, effect_key)`` 已存在 ⇒ 返回原行且 ``created=False``（不覆盖状态）。
    """
    _require_table(conn, "agent_effects")
    key = str(effect_key or "").strip()
    if not key:
        raise StoreError("effect_key_required")
    existing = conn.execute(
        "SELECT * FROM agent_effects WHERE run_id = ? AND effect_key = ?",
        (str(run_id), key),
    ).fetchone()
    if existing is not None:
        return effect_to_dict(existing), False
    stamp = int(now_ms if now_ms is not None else guard.now_ms())
    eid = _new_id("effect", stamp)
    _insert_row(
        conn,
        "agent_effects",
        {
            "effect_id": eid,
            "run_id": str(run_id),
            "checkpoint_id": checkpoint_id or None,
            "step_key": step_key,
            "effect_key": key,
            "kind": kind,
            "target_ref": target_ref,
            "status": "intent",
            "idempotency_key": idempotency_key,
            "evidence_ref": "",
            "reconciled_by_uid": "",
            "reconciled_at_ms": None,
            "created_at_ms": stamp,
            "updated_at_ms": stamp,
        },
    )
    _commit(conn, commit)
    row = conn.execute(
        "SELECT * FROM agent_effects WHERE effect_id = ?", (eid,)
    ).fetchone()
    assert row is not None
    return effect_to_dict(row), True


def resolve_effect(
    conn: sqlite3.Connection,
    run_id: str,
    effect_key: str,
    *,
    status: str,
    evidence_ref: str = "",
    reconciled_by_uid: str = "",
    checkpoint_id: str | None = None,
    now_ms: int | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """落 effect 结果（``confirmed`` / ``not_applied`` / ``unknown``）。

    ``confirmed`` 不重放；``unknown`` 必须先对账（:func:`has_unknown_effect` 给 S1 用）。
    """
    _require_table(conn, "agent_effects")
    value = _check_choice("status", status, EFFECT_STATUSES)
    if value == "intent":
        raise StoreError("invalid_effect_status:intent")
    row = conn.execute(
        "SELECT * FROM agent_effects WHERE run_id = ? AND effect_key = ?",
        (str(run_id), str(effect_key or "")),
    ).fetchone()
    if row is None:
        raise NotFound(f"effect_not_found:{run_id}:{effect_key}")
    stamp = int(now_ms if now_ms is not None else guard.now_ms())
    conn.execute(
        "UPDATE agent_effects SET status = ?, evidence_ref = ?, reconciled_by_uid = ?,"
        " reconciled_at_ms = ?, checkpoint_id = COALESCE(?, checkpoint_id),"
        " updated_at_ms = ? WHERE effect_id = ?",
        (
            value,
            evidence_ref,
            reconciled_by_uid,
            stamp,
            checkpoint_id or None,
            stamp,
            str(row["effect_id"]),
        ),
    )
    _commit(conn, commit)
    fresh = conn.execute(
        "SELECT * FROM agent_effects WHERE effect_id = ?", (str(row["effect_id"]),)
    ).fetchone()
    assert fresh is not None
    return effect_to_dict(fresh)


def list_effects(conn: sqlite3.Connection, run_id: str) -> list[dict[str, Any]]:
    if not guard.has_table(conn, "agent_effects"):
        return []
    rows = conn.execute(
        "SELECT * FROM agent_effects WHERE run_id = ? ORDER BY created_at_ms, effect_id",
        (str(run_id),),
    ).fetchall()
    return [effect_to_dict(row) for row in rows]


def get_effect(
    conn: sqlite3.Connection, run_id: str, effect_key: str
) -> dict[str, Any] | None:
    """按 ``(run_id, effect_key)`` 取单条 effect；缺表 / 不存在 ⇒ ``None``。"""
    if not guard.has_table(conn, "agent_effects"):
        return None
    row = conn.execute(
        "SELECT * FROM agent_effects WHERE run_id = ? AND effect_key = ?",
        (str(run_id), str(effect_key or "")),
    ).fetchone()
    return effect_to_dict(row) if row is not None else None


def has_unknown_effect(conn: sqlite3.Connection, run_id: str) -> bool:
    """该 run 是否有 ``unknown`` 状态的 effect（有 ⇒ resume / merge 必须先对账）。"""
    if not guard.has_table(conn, "agent_effects"):
        return False
    row = conn.execute(
        "SELECT 1 FROM agent_effects WHERE run_id = ? AND status = 'unknown' LIMIT 1",
        (str(run_id),),
    ).fetchone()
    return row is not None


# ═══════════════════════════════════════════════════════════════════════
# Event（agent_events · append-only，seq 按 run 递增）
# ═══════════════════════════════════════════════════════════════════════


def append_event(
    conn: sqlite3.Connection,
    run_id: str,
    event_type: str,
    *,
    actor_uid: str = "",
    payload: Mapping[str, Any] | None = None,
    now_ms: int | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """追加一条 run 事件（``seq`` = 该 run 现有最大 + 1，事务内自增）。"""
    _require_table(conn, "agent_events")
    etype = str(event_type or "").strip()
    if not etype:
        raise StoreError("event_type_required")
    stamp = int(now_ms if now_ms is not None else guard.now_ms())
    row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) FROM agent_events WHERE run_id = ?", (str(run_id),)
    ).fetchone()
    seq = int(row[0] or 0) + 1
    eid = _new_id("event", stamp)
    _insert_row(
        conn,
        "agent_events",
        {
            "event_id": eid,
            "run_id": str(run_id),
            "seq": seq,
            "event_type": etype,
            "actor_uid": actor_uid,
            "payload_json": guard.dumps(dict(payload or {})),
            "created_at_ms": stamp,
        },
    )
    _commit(conn, commit)
    return {
        "event_id": eid,
        "run_id": str(run_id),
        "seq": seq,
        "event_type": etype,
        "actor_uid": actor_uid,
        "payload": dict(payload or {}),
        "created_at_ms": stamp,
    }


def list_events(
    conn: sqlite3.Connection, run_id: str, *, limit: int = 200
) -> list[dict[str, Any]]:
    if not guard.has_table(conn, "agent_events"):
        return []
    rows = conn.execute(
        "SELECT * FROM agent_events WHERE run_id = ? ORDER BY seq LIMIT ?",
        (str(run_id), max(1, int(limit))),
    ).fetchall()
    return [event_to_dict(row) for row in rows]


# ═══════════════════════════════════════════════════════════════════════
# Handoff（delivery_manifests 泛化 · source_kind='agent_run'）
# ═══════════════════════════════════════════════════════════════════════


def _handoff_columns(conn: sqlite3.Connection) -> set[str]:
    return guard.table_columns(conn, "delivery_manifests")


def submit_handoff(
    conn: sqlite3.Connection,
    *,
    agent_run_id: str,
    submitted_by_uid: str,
    manifest_digest: str,
    artifacts: Iterable[Mapping[str, Any]] | None = None,
    branch_id: str | None = None,
    base_commit: str = "",
    snapshot_commit: str = "",
    head_commit: str = "",
    patch_digest: str = "",
    env_fingerprint: Mapping[str, Any] | None = None,
    context_delta_ref: str = "",
    manifest: Mapping[str, Any] | None = None,
    env: Mapping[str, Any] | None = None,
    commands: Iterable[Any] | None = None,
    evidence_level: str = "verified",
    delivery_id: str | None = None,
    now_ms: int | None = None,
    commit: bool = True,
) -> tuple[dict[str, Any], bool]:
    """提交 agent run handoff（写入 ``delivery_manifests``，``source_kind='agent_run'``）。

    唯一性：``(agent_run_id, manifest_digest)``（``state != 'superseded'``）—— 重复提交
    同一 manifest 幂等返回原行（``dedup=True``），不撞唯一索引。
    非工程 run 的 handoff 同走本表，代码字段（commit / patch_digest）留空。
    """
    _require_table(conn, "delivery_manifests")
    cols = _handoff_columns(conn)
    if "agent_run_id" not in cols or "source_kind" not in cols:
        raise StoreError("handoff_schema_not_ready:delivery_manifests")
    run = str(agent_run_id or "").strip()
    digest = str(manifest_digest or "").strip()
    if not run:
        raise StoreError("agent_run_id_required")
    if not digest:
        raise StoreError("manifest_digest_required")
    level = _check_choice("evidence_level", evidence_level or "verified", HANDOFF_EVIDENCE_LEVELS)

    existing = _find_handoff(conn, run, digest)
    if existing is not None:
        return existing, True

    stamp = int(now_ms if now_ms is not None else guard.now_ms())
    did = delivery_id or f"dlv_{_new_id('run', stamp)[3:]}"
    try:
        _insert_row(
            conn,
            "delivery_manifests",
            {
                "delivery_id": did,
                "source_kind": "agent_run",
                "task_id": None,
                "run_id": "",
                "claim_id": "",
                "fence": 0,
                "artifacts_json": guard.dumps(list(artifacts or [])),
                "env_json": guard.dumps(dict(env or {})),
                "commands_json": guard.dumps(list(commands or [])),
                "manifest_digest": digest,
                "evidence_level": level,
                "submitted_by_uid": str(submitted_by_uid or ""),
                "submitted_at_ms": stamp,
                "state": "submitted",
                "agent_run_id": run,
                "branch_id": branch_id or None,
                "base_commit": base_commit,
                "snapshot_commit": snapshot_commit,
                "head_commit": head_commit,
                "patch_digest": patch_digest,
                "env_fingerprint_json": guard.dumps(dict(env_fingerprint or {})),
                "context_delta_ref": context_delta_ref,
                **(
                    {"manifest_json": guard.dumps(dict(manifest))}
                    if manifest is not None and "manifest_json" in cols
                    else {}
                ),
            },
        )
        _commit(conn, commit)
    except sqlite3.IntegrityError:
        # 并发提交同一 manifest：另一个连接先写进去了 ⇒ 读回那行（幂等）
        conn.rollback()
        raced = _find_handoff(conn, run, digest)
        if raced is None:
            raise
        return raced, True
    row = get_handoff(conn, did)
    assert row is not None
    return row, False


def _find_handoff(
    conn: sqlite3.Connection, agent_run_id: str, manifest_digest: str
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM delivery_manifests"
        " WHERE source_kind = 'agent_run' AND agent_run_id = ?"
        "   AND manifest_digest = ? AND state != 'superseded' LIMIT 1",
        (agent_run_id, manifest_digest),
    ).fetchone()
    return handoff_to_dict(row) if row is not None else None


def get_handoff(conn: sqlite3.Connection, delivery_id: str) -> dict[str, Any] | None:
    cols = _handoff_columns(conn)
    if "agent_run_id" not in cols:
        return None
    row = conn.execute(
        "SELECT * FROM delivery_manifests WHERE delivery_id = ?"
        "   AND source_kind = 'agent_run'",
        (str(delivery_id or ""),),
    ).fetchone()
    return handoff_to_dict(row) if row is not None else None


def list_handoffs(
    conn: sqlite3.Connection,
    *,
    agent_run_id: str | None = None,
    branch_id: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """agent run handoff 列表（新 → 旧）；老库（无 ``agent_run_id`` 列）⇒ 空。"""
    cols = _handoff_columns(conn)
    if not {"agent_run_id", "source_kind"}.issubset(cols):
        return []
    clauses = ["source_kind = 'agent_run'"]
    params: list[Any] = []
    if agent_run_id:
        clauses.append("agent_run_id = ?")
        params.append(str(agent_run_id))
    if branch_id and "branch_id" in cols:
        clauses.append("branch_id = ?")
        params.append(str(branch_id))
    rows = conn.execute(
        "SELECT * FROM delivery_manifests WHERE " + " AND ".join(clauses)
        + " ORDER BY submitted_at_ms DESC, delivery_id DESC LIMIT ?",
        (*params, max(1, int(limit))),
    ).fetchall()
    return [handoff_to_dict(row) for row in rows]


def list_acceptances(
    conn: sqlite3.Connection,
    *,
    branch_id: str = "",
    delivery_ids: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """验收任务（按 delivery 或 branch 关联的 handoff）。老库缺扩展列 ⇒ 空/默认值。"""
    if not guard.has_table(conn, "acceptance_tasks"):
        return []
    cols = guard.table_columns(conn, "acceptance_tasks")
    if "assignee_kind" not in cols:
        return []
    ids = [str(item) for item in (delivery_ids or []) if str(item or "").strip()]
    if not ids and branch_id:
        ids = [row["delivery_id"] for row in list_handoffs(conn, branch_id=branch_id)]
    if not ids:
        return []
    marks = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT * FROM acceptance_tasks WHERE delivery_id IN ({marks})"
        " ORDER BY created_at_ms, acceptance_id",
        tuple(ids),
    ).fetchall()
    return [acceptance_to_dict(row) for row in rows]


def get_acceptance(
    conn: sqlite3.Connection, acceptance_id: str
) -> dict[str, Any] | None:
    """单条验收任务（``acceptance_tasks``）；表缺失 / 不存在 ⇒ ``None``。"""
    if not guard.has_table(conn, "acceptance_tasks"):
        return None
    row = conn.execute(
        "SELECT * FROM acceptance_tasks WHERE acceptance_id = ?",
        (str(acceptance_id or ""),),
    ).fetchone()
    return acceptance_to_dict(row) if row is not None else None


def create_acceptance(
    conn: sqlite3.Connection,
    *,
    delivery_id: str,
    criteria_version: str,
    assignee_kind: str,
    assignee_ref: str = "",
    assignee_uid: str = "",
    grant: Mapping[str, Any] | None = None,
    state: str = "open",
    evidence: Mapping[str, Any] | None = None,
    acceptance_id: str | None = None,
    now_ms: int | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """新建一条验收任务（open；``verdict`` 为空，``self_review=0``）。

    agent 验收 ``assignee_uid`` 写空串（044 口径：新 agent 验收不占用旧 uid 列）；
    human 验收由调用方把 uid 同步写进 ``assignee_uid`` 以兼容旧读路径。
    """
    _require_table(conn, "acceptance_tasks")
    kind = _check_choice("assignee_kind", assignee_kind, ASSIGNEE_KINDS)
    task_state = _check_choice("state", state or "open", ACCEPTANCE_TASK_STATES)
    stamp = int(now_ms if now_ms is not None else guard.now_ms())
    aid = str(acceptance_id or new_acceptance_id(stamp))
    _insert_row(
        conn,
        "acceptance_tasks",
        {
            "acceptance_id": aid,
            "delivery_id": str(delivery_id),
            "criteria_version": str(criteria_version),
            "assignee_uid": str(assignee_uid or ""),
            "assignee_kind": kind,
            "assignee_ref": str(assignee_ref or ""),
            "grant_json": guard.dumps(dict(grant or {})),
            "state": task_state,
            "verdict": None,
            "self_review": 0,
            "evidence_json": guard.dumps(dict(evidence or {})),
            "created_at_ms": stamp,
            "decided_at_ms": None,
        },
    )
    _commit(conn, commit)
    row = get_acceptance(conn, aid)
    assert row is not None
    return row


def decide_acceptance(
    conn: sqlite3.Connection,
    acceptance_id: str,
    *,
    verdict: str,
    evidence: Mapping[str, Any] | None = None,
    decided_at_ms: int,
    commit: bool = True,
) -> dict[str, Any] | None:
    """给 open / in_review 验收落结论（CAS：仅当 ``verdict IS NULL``）。

    返回更新后的行；已 decided / 已关闭（行数 0）⇒ ``None``（调用方按幂等或 409 处理）。
    """
    _require_table(conn, "acceptance_tasks")
    cursor = conn.execute(
        "UPDATE acceptance_tasks"
        "   SET state = 'done', verdict = ?, evidence_json = ?, decided_at_ms = ?"
        " WHERE acceptance_id = ? AND verdict IS NULL"
        "   AND state IN ('open','in_review')",
        (
            str(verdict),
            guard.dumps(dict(evidence or {})),
            int(decided_at_ms),
            str(acceptance_id),
        ),
    )
    _commit(conn, commit)
    if cursor.rowcount != 1:
        return None
    return get_acceptance(conn, acceptance_id)


def update_handoff_state(
    conn: sqlite3.Connection,
    delivery_id: str,
    state: str,
    *,
    commit: bool = True,
) -> bool:
    """把 agent run handoff（``source_kind='agent_run'``）的交付状态推进到结论态。"""
    _require_table(conn, "delivery_manifests")
    value = _check_choice("state", state, HANDOFF_STATES)
    cursor = conn.execute(
        "UPDATE delivery_manifests SET state = ?"
        " WHERE delivery_id = ? AND source_kind = 'agent_run'",
        (value, str(delivery_id or "")),
    )
    _commit(conn, commit)
    return cursor.rowcount == 1


# ═══════════════════════════════════════════════════════════════════════
# Merge（agent_branch_merges · rebase 合回）
# ═══════════════════════════════════════════════════════════════════════


def record_merge(
    conn: sqlite3.Connection,
    *,
    branch_id: str,
    status: str,
    target_ref: str = "",
    target_old_commit: str = "",
    target_new_commit: str = "",
    base_commit: str = "",
    pre_rebase_head: str = "",
    rebased_head: str = "",
    conflict_files: Iterable[str] | None = None,
    post_rebase_verify_ref: str = "",
    acceptance_id: str = "",
    actor_uid: str = "",
    request_id: str = "",
    merge_id: str | None = None,
    now_ms: int | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """追加一次合回记录（``strategy`` 固定 ``rebase``）。"""
    _require_table(conn, "agent_branch_merges")
    value = _check_choice("status", status, MERGE_STATUSES)
    stamp = int(now_ms if now_ms is not None else guard.now_ms())
    mid = merge_id or _new_id("merge", stamp)
    _insert_row(
        conn,
        "agent_branch_merges",
        {
            "merge_id": mid,
            "branch_id": str(branch_id),
            "target_ref": target_ref,
            "target_old_commit": target_old_commit,
            "target_new_commit": target_new_commit,
            "base_commit": base_commit,
            "pre_rebase_head": pre_rebase_head,
            "rebased_head": rebased_head,
            "strategy": "rebase",
            "status": value,
            "conflict_files_json": guard.dumps([str(item) for item in (conflict_files or [])]),
            "post_rebase_verify_ref": post_rebase_verify_ref,
            "acceptance_id": acceptance_id,
            "actor_uid": actor_uid,
            "request_id": request_id,
            "created_at_ms": stamp,
        },
    )
    _commit(conn, commit)
    row = conn.execute(
        "SELECT * FROM agent_branch_merges WHERE merge_id = ?", (mid,)
    ).fetchone()
    assert row is not None
    return merge_to_dict(row)


def list_merges(conn: sqlite3.Connection, branch_id: str) -> list[dict[str, Any]]:
    if not guard.has_table(conn, "agent_branch_merges"):
        return []
    rows = conn.execute(
        "SELECT * FROM agent_branch_merges WHERE branch_id = ?"
        " ORDER BY created_at_ms, merge_id",
        (str(branch_id),),
    ).fetchall()
    return [merge_to_dict(row) for row in rows]


def find_merge_by_request_id(
    conn: sqlite3.Connection, branch_id: str, request_id: str
) -> dict[str, Any] | None:
    """按 ``request_id`` 找该分支已有的合回记录（0.3.0 · S2e1 幂等重放）。"""
    rid = str(request_id or "").strip()
    if not rid or not guard.has_table(conn, "agent_branch_merges"):
        return None
    row = conn.execute(
        "SELECT * FROM agent_branch_merges WHERE branch_id = ? AND request_id = ?"
        " ORDER BY created_at_ms, merge_id LIMIT 1",
        (str(branch_id), rid),
    ).fetchone()
    return merge_to_dict(row) if row is not None else None


# ═══════════════════════════════════════════════════════════════════════
# Wake inbox（agent_wake_inbox · 0.3.0 S2c）
# ═══════════════════════════════════════════════════════════════════════


def insert_wake(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    source_run_id: str,
    event_id: str,
    kind: str,
    payload: Mapping[str, Any] | None = None,
    now_ms: int | None = None,
    commit: bool = True,
) -> dict[str, Any] | None:
    """投递一条 wake（``(run_id, source_run_id, event_id)`` 去重）。

    重复（同一子 run 同一事件）⇒ ``INSERT OR IGNORE`` 不写行、返回 ``None``；
    新投递返回入库后的行（已解码）。
    """
    _require_table(conn, "agent_wake_inbox")
    stamp = int(now_ms if now_ms is not None else guard.now_ms())
    wake_id = new_wake_id(stamp)
    cursor = conn.execute(
        "INSERT OR IGNORE INTO agent_wake_inbox"
        " (wake_id, run_id, source_run_id, event_id, kind, payload_json,"
        "  created_at_ms, consumed_at_ms, acked_at_ms)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL)",
        (
            wake_id,
            str(run_id),
            str(source_run_id),
            str(event_id),
            str(kind),
            guard.dumps(dict(payload or {})),
            stamp,
        ),
    )
    inserted = int(cursor.rowcount or 0) > 0
    _commit(conn, commit)
    if not inserted:
        return None
    row = conn.execute(
        "SELECT * FROM agent_wake_inbox WHERE wake_id = ?", (wake_id,)
    ).fetchone()
    return wake_to_dict(row) if row is not None else None


def list_wake_inbox(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    include_consumed: bool = False,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """读取接收方 run 的收件箱。

    默认只返回**未 ack**（``acked_at_ms IS NULL``）；``include_consumed=True``
    返回全部（含已消费 / 已 ack）。按 ``(created_at_ms, wake_id)`` 升序。
    """
    if not guard.has_table(conn, "agent_wake_inbox"):
        return []
    clause = "" if include_consumed else " AND acked_at_ms IS NULL"
    rows = conn.execute(
        "SELECT * FROM agent_wake_inbox WHERE run_id = ?"
        + clause
        + " ORDER BY created_at_ms ASC, wake_id ASC LIMIT ?",
        (str(run_id), max(1, int(limit))),
    ).fetchall()
    return [wake_to_dict(row) for row in rows]


def count_pending_wake(conn: sqlite3.Connection, run_id: str) -> int:
    if not guard.has_table(conn, "agent_wake_inbox"):
        return 0
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM agent_wake_inbox"
        " WHERE run_id = ? AND acked_at_ms IS NULL",
        (str(run_id),),
    ).fetchone()
    return int(row["n"] or 0) if row is not None else 0


def mark_wake_consumed(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    now_ms: int,
    commit: bool = True,
) -> int:
    """接收方被 claim / resume 时消费收件箱：只给未消费行写 ``consumed_at_ms``。"""
    if not guard.has_table(conn, "agent_wake_inbox"):
        return 0
    cursor = conn.execute(
        "UPDATE agent_wake_inbox SET consumed_at_ms = ?"
        " WHERE run_id = ? AND consumed_at_ms IS NULL",
        (int(now_ms), str(run_id)),
    )
    _commit(conn, commit)
    return int(cursor.rowcount or 0)


def ack_wake_inbox(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    wake_ids: Iterable[str] | None = None,
    ack_all: bool = False,
    now_ms: int,
    commit: bool = True,
) -> dict[str, Any]:
    """按 wake_id 或全部 ack（只作用于 ``run_id`` 名下的行，跨 run 不越权）。

    幂等：已 ack 的不改 ``acked_at_ms``（首次 ack 时间保留），只回报
    ``already_acked_wake_ids``；不属于本 run 的 id 回报 ``missing_wake_ids``。
    """
    _require_table(conn, "agent_wake_inbox")
    stamp = int(now_ms)
    rows = conn.execute(
        "SELECT wake_id, acked_at_ms FROM agent_wake_inbox"
        " WHERE run_id = ? ORDER BY created_at_ms ASC, wake_id ASC",
        (str(run_id),),
    ).fetchall()
    by_id = {str(row["wake_id"]): row["acked_at_ms"] for row in rows}
    if ack_all:
        targets = list(by_id)
    else:
        targets = [str(item).strip() for item in (wake_ids or []) if str(item).strip()]
    acked: list[str] = []
    already: list[str] = []
    missing: list[str] = []
    seen: set[str] = set()
    for wake_id in targets:
        if wake_id in seen:
            continue
        seen.add(wake_id)
        if wake_id not in by_id:
            missing.append(wake_id)
            continue
        if by_id[wake_id] is not None:
            already.append(wake_id)
            continue
        conn.execute(
            "UPDATE agent_wake_inbox SET acked_at_ms = ?"
            " WHERE wake_id = ? AND run_id = ? AND acked_at_ms IS NULL",
            (stamp, wake_id, str(run_id)),
        )
        acked.append(wake_id)
    _commit(conn, commit)
    return {
        "acked_wake_ids": acked,
        "already_acked_wake_ids": already,
        "missing_wake_ids": missing,
        "pending_count": count_pending_wake(conn, run_id),
    }


# ═══════════════════════════════════════════════════════════════════════
# Run messages（agent_run_messages · 0.3.0 S2c2）
# ═══════════════════════════════════════════════════════════════════════


def insert_message(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    sender_uid: str,
    kind: str,
    body: str,
    request_id: str = "",
    now_ms: int | None = None,
    commit: bool = True,
) -> dict[str, Any] | None:
    """入队一条消息（``status=queued``）。同 run 非空 ``request_id`` 重复 ⇒ ``None``（幂等）。"""
    _require_table(conn, "agent_run_messages")
    stamp = int(now_ms if now_ms is not None else guard.now_ms())
    kind_s = _check_choice("kind", kind or "instruction", MESSAGE_KINDS)
    message_id = new_message_id(stamp)
    cursor = conn.execute(
        "INSERT OR IGNORE INTO agent_run_messages"
        " (message_id, run_id, sender_uid, kind, body, status, request_id,"
        "  created_at_ms, delivered_at_ms, delivered_checkpoint_id, acked_at_ms)"
        " VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, NULL, NULL, NULL)",
        (
            message_id,
            str(run_id),
            str(sender_uid or ""),
            kind_s,
            str(body),
            str(request_id or ""),
            stamp,
        ),
    )
    inserted = int(cursor.rowcount or 0) > 0
    _commit(conn, commit)
    if not inserted:
        return None
    row = conn.execute(
        "SELECT * FROM agent_run_messages WHERE message_id = ?", (message_id,)
    ).fetchone()
    return message_to_dict(row) if row is not None else None


def get_message(conn: sqlite3.Connection, message_id: str) -> dict[str, Any] | None:
    if not guard.has_table(conn, "agent_run_messages"):
        return None
    row = conn.execute(
        "SELECT * FROM agent_run_messages WHERE message_id = ?", (str(message_id or ""),)
    ).fetchone()
    return message_to_dict(row) if row is not None else None


def get_message_by_request_id(
    conn: sqlite3.Connection, run_id: str, request_id: str
) -> dict[str, Any] | None:
    if not guard.has_table(conn, "agent_run_messages"):
        return None
    rid = str(request_id or "").strip()
    if not rid:
        return None
    row = conn.execute(
        "SELECT * FROM agent_run_messages WHERE run_id = ? AND request_id = ?"
        " ORDER BY created_at_ms ASC, message_id ASC LIMIT 1",
        (str(run_id), rid),
    ).fetchone()
    return message_to_dict(row) if row is not None else None


def list_messages(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    statuses: Iterable[str] | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """列出 run 的消息（按 ``(created_at_ms, message_id)`` 升序）。``statuses`` 空 ⇒ 全部。"""
    if not guard.has_table(conn, "agent_run_messages"):
        return []
    options = [str(item) for item in (statuses or []) if str(item)]
    clause = ""
    params: list[Any] = [str(run_id)]
    if options:
        clause = f" AND status IN ({', '.join('?' for _ in options)})"
        params.extend(options)
    rows = conn.execute(
        "SELECT * FROM agent_run_messages WHERE run_id = ?"
        + clause
        + " ORDER BY created_at_ms ASC, message_id ASC LIMIT ?",
        (*params, max(1, int(limit))),
    ).fetchall()
    return [message_to_dict(row) for row in rows]


def count_messages_by_status(conn: sqlite3.Connection, run_id: str) -> dict[str, int]:
    counts = {"queued": 0, "delivered": 0, "acked": 0}
    if not guard.has_table(conn, "agent_run_messages"):
        return counts
    rows = conn.execute(
        "SELECT status, COUNT(*) AS n FROM agent_run_messages WHERE run_id = ? GROUP BY status",
        (str(run_id),),
    ).fetchall()
    for row in rows:
        key = str(row["status"] or "")
        if key in counts:
            counts[key] = int(row["n"] or 0)
    return counts


def mark_messages_delivered(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    checkpoint_id: str,
    now_ms: int,
    commit: bool = True,
) -> list[dict[str, Any]]:
    """把该 run 全部 ``queued`` 标记为 ``delivered``（绑定到本次 checkpoint 边界）。

    只更新 ``status='queued'`` 的行：同一 checkpoint 重复调用幂等（第二次无行可更新 ⇒ 空列表），
    已 delivered / acked 的行保持原状（不覆盖 ``delivered_checkpoint_id``）。
    """
    _require_table(conn, "agent_run_messages")
    stamp = int(now_ms)
    cp_id = str(checkpoint_id or "")
    rows = conn.execute(
        "SELECT message_id FROM agent_run_messages"
        " WHERE run_id = ? AND status = 'queued'"
        " ORDER BY created_at_ms ASC, message_id ASC",
        (str(run_id),),
    ).fetchall()
    ids = [str(row["message_id"]) for row in rows]
    for message_id in ids:
        conn.execute(
            "UPDATE agent_run_messages"
            " SET status = 'delivered', delivered_at_ms = ?, delivered_checkpoint_id = ?"
            " WHERE message_id = ? AND run_id = ? AND status = 'queued'",
            (stamp, cp_id, message_id, str(run_id)),
        )
    _commit(conn, commit)
    if not ids:
        return []
    marks = ", ".join("?" for _ in ids)
    updated = conn.execute(
        "SELECT * FROM agent_run_messages WHERE message_id IN (" + marks + ")"
        " ORDER BY created_at_ms ASC, message_id ASC",
        tuple(ids),
    ).fetchall()
    return [message_to_dict(row) for row in updated]


def ack_messages(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    message_ids: Iterable[str] | None = None,
    now_ms: int,
    commit: bool = True,
) -> dict[str, Any]:
    """ack 一批已投递（``delivered``）的消息（只作用于 ``run_id`` 名下的行）。

    幂等：已 acked 的保留首次 ``acked_at_ms`` ⇒ 回报 ``already_acked_message_ids``；
    不属于本 run 的 id ⇒ ``missing_message_ids``；仍是 ``queued`` 的 id ⇒
    ``not_delivered_message_ids``（不改任何行，由调用方决定拒绝）。
    """
    _require_table(conn, "agent_run_messages")
    stamp = int(now_ms)
    rows = conn.execute(
        "SELECT message_id, status, acked_at_ms FROM agent_run_messages"
        " WHERE run_id = ? ORDER BY created_at_ms ASC, message_id ASC",
        (str(run_id),),
    ).fetchall()
    state = {
        str(row["message_id"]): (str(row["status"] or ""), row["acked_at_ms"]) for row in rows
    }
    targets = [str(item).strip() for item in (message_ids or []) if str(item).strip()]
    acked: list[str] = []
    already: list[str] = []
    missing: list[str] = []
    not_delivered: list[str] = []
    seen: set[str] = set()
    for message_id in targets:
        if message_id in seen:
            continue
        seen.add(message_id)
        if message_id not in state:
            missing.append(message_id)
            continue
        status, acked_at = state[message_id]
        if status == "acked" or acked_at is not None:
            already.append(message_id)
            continue
        if status != "delivered":
            not_delivered.append(message_id)
            continue
        conn.execute(
            "UPDATE agent_run_messages SET status = 'acked', acked_at_ms = ?"
            " WHERE message_id = ? AND run_id = ? AND status = 'delivered'",
            (stamp, message_id, str(run_id)),
        )
        acked.append(message_id)
    _commit(conn, commit)
    return {
        "acked_message_ids": acked,
        "already_acked_message_ids": already,
        "missing_message_ids": missing,
        "not_delivered_message_ids": not_delivered,
        "counts": count_messages_by_status(conn, run_id),
    }


__all__ = [
    "ACCEPTANCE_STATES",
    "ASSIGNEE_KINDS",
    "ATTEMPT_STATUSES",
    "ATTEMPT_TRIGGER_KINDS",
    "BRANCH_STATES",
    "CHECKPOINT_KINDS",
    "CHECKPOINT_STATUSES",
    "CONTEXT_MODES",
    "COORDINATION_MODES",
    "EFFECT_STATUSES",
    "ESCALATION_STATES",
    "HANDOFF_EVIDENCE_LEVELS",
    "HANDOFF_STATES",
    "MERGE_STATUSES",
    "MESSAGE_KINDS",
    "MESSAGE_STATUSES",
    "NotFound",
    "ROUTE_KINDS",
    "RUN_KINDS",
    "RUN_MODES",
    "RUN_STATUSES",
    "RUN_TERMINAL_STATUSES",
    "RUN_TRIGGER_KINDS",
    "StoreError",
    "VersionConflict",
    "WAITING_REASONS",
    "acceptance_to_dict",
    "ack_messages",
    "ack_wake_inbox",
    "append_event",
    "attempt_to_dict",
    "branch_to_dict",
    "branch_visibility_clause",
    "checkpoint_to_dict",
    "count_messages_by_status",
    "count_pending_wake",
    "create_attempt",
    "create_branch",
    "create_checkpoint",
    "create_run",
    "effect_to_dict",
    "event_to_dict",
    "get_active_attempt",
    "get_branch",
    "get_checkpoint",
    "get_checkpoint_by_idempotency_key",
    "get_effect",
    "get_handoff",
    "get_message",
    "get_message_by_request_id",
    "get_run",
    "handoff_to_dict",
    "has_unknown_effect",
    "insert_message",
    "insert_wake",
    "list_acceptances",
    "list_attempts",
    "list_branches",
    "list_checkpoints",
    "list_effects",
    "list_events",
    "list_handoffs",
    "list_messages",
    "list_merges",
    "list_runs",
    "list_wake_inbox",
    "mark_checkpoint_invalid",
    "mark_checkpoint_verified",
    "mark_messages_delivered",
    "mark_wake_consumed",
    "merge_to_dict",
    "message_to_dict",
    "new_attempt_id",
    "new_branch_id",
    "new_checkpoint_id",
    "new_effect_id",
    "new_event_id",
    "new_merge_id",
    "new_message_id",
    "new_run_id",
    "new_wake_id",
    "record_effect_intent",
    "record_merge",
    "resolve_effect",
    "run_to_dict",
    "submit_handoff",
    "update_attempt",
    "update_branch",
    "update_run",
    "wake_to_dict",
]
