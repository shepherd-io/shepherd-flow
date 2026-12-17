"""分支审计视图的脱敏投影 + 事件分页（0.3.0 · S2e2）。

Design: docs/design/agent-branches.md §17.4（审计还原与脱敏）
Contract: docs/contracts/api-v1.yaml ``AgentBranchAudit``

四条纪律：

1. **可还原**：审计视图覆盖 branch / runs / attempts / events / handoffs /
   acceptances / merges / discard / env_fingerprint / file_scope /
   context_manifests / budget_usage，事件流按 ``(created_at_ms, event_id)``
   keyset 分页（**禁止 offset**，游标作用域绑定 branch）。
2. **脱敏**：任何 payload 投影前过 :func:`sanitize` —— 密钥/凭据类键、endpoint/URL
   键、完整对话/正文键一律红action；URL 内嵌在字符串里也被替换；过长字符串截断。
   result 只给"有"与"digest/计数"，不给正文。
3. **旧库不 500**：缺表 / 缺列 ⇒ 对应数组为空 / 字段取默认值。
4. **只读**：本模块只有 SELECT。
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Mapping, Sequence
from typing import Any

from shepherd.api import errors
from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import pagination

#: 事件流默认页大小 / 上限（契约 Limit：1..200 默认 50；审计默认更大）。
EVENTS_LIMIT_DEFAULT = 100
EVENTS_LIMIT_MAX = pagination.LIMIT_MAX

#: 字符串字段最大长度（超出截断并标 ``…[truncated]``）。
MAX_STRING_LEN = 512
#: 嵌套深度上限（防病态结构）。
MAX_DEPTH = 8
#: 列表投影上限（超出截断并附 ``"[truncated]"``）。
MAX_LIST_ITEMS = 100

_REDACTED = "[redacted]"
_TRUNCATED = "…[truncated]"

#: 密钥 / 凭据类键（命中即整值红action）。
_SECRET_KEY_RE = re.compile(
    r"(api[_-]?key|secret|token|password|passwd|authorization|cookie|credential"
    r"|private[_-]?key|access[_-]?key|session[_-]?key|signature|client[_-]?secret"
    r"|bearer|x-api-key)",
    re.I,
)
#: endpoint / URL / host 类键（命中即整值红action）。
_ENDPOINT_KEY_RE = re.compile(
    r"(endpoint|base[_-]?url|url|uri|host|dsn|address|proxy)", re.I
)
#: 完整对话 / 消息正文类键（命中即整值红action）。
_CONVERSATION_KEYS = frozenset(
    {
        "messages",
        "message",
        "conversation",
        "conversations",
        "transcript",
        "transcripts",
        "chat_history",
        "turns",
        "prompt",
        "prompts",
        "completion",
        "completions",
        "output",
        "stdout",
        "stderr",
        "body",
        "content",
    }
)
#: 字符串内嵌 URL ⇒ 替换（``http(s)://...``）。
_INLINE_URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+")
#: 凭据样式串（``sk-...`` / ``ghp_...`` / ``xoxb-...`` / Bearer 值）⇒ 替换。
_INLINE_SECRET_RE = re.compile(
    r"(\b(?:sk|pk|ghp|gho|ghu|ghs|github_pat|xoxb|xoxp|eyJ)[-_A-Za-z0-9.]{12,}"
    r"|\bBearer\s+[A-Za-z0-9._\-~+/=]{8,})"
)


def _clip(value: str) -> str:
    if len(value) <= MAX_STRING_LEN:
        return value
    return value[:MAX_STRING_LEN] + _TRUNCATED


def sanitize(value: Any, *, depth: int = 0) -> Any:
    """递归脱敏投影（密钥 / endpoint / 对话正文 / 过长串 / 深嵌套 / 超长列表）。"""
    if depth > MAX_DEPTH:
        return _TRUNCATED
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        text = _INLINE_URL_RE.sub(_REDACTED, value)
        text = _INLINE_SECRET_RE.sub(_REDACTED, text)
        return _clip(text)
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for raw_key, item in value.items():
            key = str(raw_key)
            if _SECRET_KEY_RE.search(key) or _ENDPOINT_KEY_RE.search(key):
                out[key] = _REDACTED
                continue
            if key.lower() in _CONVERSATION_KEYS:
                out[key] = _REDACTED
                continue
            out[key] = sanitize(item, depth=depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        items = [sanitize(item, depth=depth + 1) for item in list(value)[:MAX_LIST_ITEMS]]
        if len(value) > MAX_LIST_ITEMS:
            items.append(_TRUNCATED)
        return items
    return _clip(str(value))


# ── 字段级白名单投影 ─────────────────────────────────────────────────────

_BRANCH_PROJECTION: tuple[str, ...] = (
    "branch_id",
    "project_id",
    "root_run_id",
    "current_run_id",
    "created_by_run_id",
    "created_by_uid",
    "state",
    "workspace_mode",
    "workspace_ref",
    "worktree_branch",
    "base_ref",
    "base_commit",
    "snapshot_commit",
    "target_ref",
    "merge_target_ref",
    "merged_head_commit",
    "file_scope",
    "workspace_path",
    "name",
    "title",
    "role",
    "version",
    "env_recipe_ref",
    "env_state",
    "env_fingerprint",
    "env_verified_at_ms",
    "env_cleaned_at_ms",
    "acceptance_state",
    "accepted_head_commit",
    "accepted_patch_digest",
    "acceptance_id",
    "created_at_ms",
    "updated_at_ms",
    "ended_at_ms",
)

_RUN_PROJECTION: tuple[str, ...] = (
    "run_id",
    "branch_id",
    "root_run_id",
    "parent_run_id",
    "current_run_id",
    "role",
    "status",
    "owner_uid",
    "created_by_uid",
    "created_by_agent",
    "route_id",
    "route_kind",
    "llm_provider",
    "llm_model",
    "overrides",
    "context_mode",
    "context_manifest",
    "attempt_no",
    "status_reason",
    "error_code",
    "error_summary",
    "waiting_reason",
    "progress",
    "budget",
    "used",
    "created_at_ms",
    "updated_at_ms",
    "started_at_ms",
    "ended_at_ms",
    "ended_reason",
    "cancelled_at_ms",
    "cancel_reason",
)

_ROUTE_SNAPSHOT_KEYS: tuple[str, ...] = (
    "route_id",
    "route_kind",
    "name",
    "description",
    "generation",
    "permissions",
    "llm_provider",
    "llm_model",
    "allowed_models",
    "inherited_from",
    "resolved_at_ms",
    "snapshot_digest",
)

_CONTEXT_MANIFEST_KEYS: tuple[str, ...] = (
    "version",
    "mode",
    "base_checkpoint_id",
    "cut_index",
    "parent_run_id",
    "included_refs",
    "digest",
)

_FINGERPRINT_KEYS: tuple[str, ...] = (
    "schema_version",
    "base_commit",
    "snapshot_commit",
    "head_commit",
    "recipe_ref",
    "recipe_version",
    "platform",
    "runtimes",
    "lockfiles",
    "env_present",
    "digest",
)

_HANDOFF_PROJECTION: tuple[str, ...] = (
    "delivery_id",
    "source_kind",
    "agent_run_id",
    "branch_id",
    "manifest_digest",
    "evidence_level",
    "submitted_by_uid",
    "submitted_at_ms",
    "state",
    "base_commit",
    "snapshot_commit",
    "head_commit",
    "patch_digest",
    "env_fingerprint",
    "context_delta_ref",
)


def _pick(
    source: Mapping[str, Any],
    keys: Sequence[str],
    *,
    defaults: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    defaults = defaults or {}
    return {
        key: source.get(key, defaults.get(key))
        for key in keys
        if key in source or key in defaults
    }


def sanitize_fingerprint(value: Any) -> dict[str, Any]:
    """env fingerprint 白名单投影（``env_present`` 只有存在性，无值）。"""
    if not isinstance(value, Mapping):
        return {}
    out = _pick(value, _FINGERPRINT_KEYS)
    for key in ("runtimes", "lockfiles", "env_present"):
        if key in out:
            out[key] = sanitize(out[key])
    return out


def sanitize_route_snapshot(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    return sanitize(_pick(value, _ROUTE_SNAPSHOT_KEYS))


def sanitize_context_manifest(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    return sanitize(_pick(value, _CONTEXT_MANIFEST_KEYS))


def audit_branch(branch: Mapping[str, Any]) -> dict[str, Any]:
    out = _pick(branch, _BRANCH_PROJECTION)
    # 未列入白名单的字段若存在且为标量也保留（避免丢新列）—— 但必须先脱敏
    for key, value in branch.items():
        if key in out:
            continue
        out[key] = sanitize(value)
    if "env_fingerprint" in out:
        out["env_fingerprint"] = sanitize_fingerprint(out["env_fingerprint"])
    if "file_scope" in out:
        out["file_scope"] = sanitize(out["file_scope"])
    return out


def audit_run(run: Mapping[str, Any]) -> dict[str, Any]:
    out = _pick(run, _RUN_PROJECTION)
    for key, value in run.items():
        if key in out:
            continue
        out[key] = sanitize(value)
    if "route_snapshot" in out:
        out["route_snapshot"] = sanitize_route_snapshot(out["route_snapshot"])
    if "context_manifest" in out:
        out["context_manifest"] = sanitize_context_manifest(out["context_manifest"])
    if "overrides" in out:
        out["overrides"] = sanitize(out["overrides"])
    return out


def audit_handoff(item: Mapping[str, Any]) -> dict[str, Any]:
    """handoff 元数据投影（**不展开** manifest 正文 / env / commands 原样）。"""
    out = _pick(item, _HANDOFF_PROJECTION)
    out["env_fingerprint"] = sanitize_fingerprint(item.get("env_fingerprint"))
    return out


def audit_acceptance(item: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(item)
    for key in ("evidence", "grant"):
        if key in out:
            out[key] = sanitize(out[key])
    return sanitize(out)


def audit_merge(item: Mapping[str, Any]) -> dict[str, Any]:
    return sanitize(dict(item))


def audit_event(event: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "event_id": str(event.get("event_id") or ""),
        "run_id": str(event.get("run_id") or ""),
        "seq": int(event.get("seq") or 0),
        "event_type": str(event.get("event_type") or ""),
        "actor_uid": str(event.get("actor_uid") or ""),
        "payload": sanitize(event.get("payload") or {}),
        "created_at_ms": int(event.get("created_at_ms") or 0),
    }


# ── 事件流分页 ───────────────────────────────────────────────────────────


def _decode_event_cursor(
    cursor: str | None, *, scope: str, secret: str | bytes | None
) -> list[Any]:
    if not cursor:
        return []
    try:
        payload = pagination.decode_cursor(cursor, secret=secret)
    except pagination.PageError as exc:
        raise errors.invalid_cursor(exc.code) from exc
    if str(payload.get("s") or "") != scope:
        raise errors.invalid_cursor("scope_mismatch")
    keys = payload.get("k")
    if not isinstance(keys, list) or len(keys) != 2:
        raise errors.invalid_cursor("keyset_shape")
    return keys


def _event_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def page_branch_events(
    conn: sqlite3.Connection,
    *,
    branch_id: str,
    limit: Any = EVENTS_LIMIT_DEFAULT,
    cursor: str | None = None,
    secret: str | bytes | None = None,
) -> dict[str, Any]:
    """分支下所有 run 的事件流（按 ``created_at_ms, event_id`` 升序 keyset 分页）。"""
    page_size = pagination.clamp_limit(
        limit if limit not in (None, "") else EVENTS_LIMIT_DEFAULT,
        default=EVENTS_LIMIT_DEFAULT,
        maximum=EVENTS_LIMIT_MAX,
    )
    scope = f"agent-branch-audit:{branch_id}"
    keys = _decode_event_cursor(cursor, scope=scope, secret=secret)
    if not (guard.has_table(conn, "agent_events") and guard.has_table(conn, "agent_runs")):
        return {"events": [], "next_cursor": None, "limit": page_size}
    params: list[Any] = [str(branch_id)]
    extra = ""
    if keys:
        extra = " AND (e.created_at_ms > ? OR (e.created_at_ms = ? AND e.event_id > ?))"
        params.extend([_event_int(keys[0]), _event_int(keys[0]), str(keys[1])])
    params.append(page_size + 1)
    rows = conn.execute(
        "SELECT e.event_id, e.run_id, e.seq, e.event_type, e.actor_uid,"
        " e.payload_json, e.created_at_ms"
        " FROM agent_events e JOIN agent_runs r ON r.run_id = e.run_id"
        " WHERE r.branch_id = ?" + extra +
        " ORDER BY e.created_at_ms ASC, e.event_id ASC LIMIT ?",
        tuple(params),
    ).fetchall()
    has_more = len(rows) > page_size
    kept = rows[:page_size]
    events = [
        audit_event(
            {
                "event_id": row["event_id"],
                "run_id": row["run_id"],
                "seq": row["seq"],
                "event_type": row["event_type"],
                "actor_uid": row["actor_uid"],
                "payload": guard.loads(row["payload_json"], {}),
                "created_at_ms": row["created_at_ms"],
            }
        )
        for row in kept
    ]
    next_cursor = None
    if has_more and kept:
        last = kept[-1]
        next_cursor = pagination.encode_cursor(
            {"k": [int(last["created_at_ms"] or 0), str(last["event_id"] or "")], "s": scope},
            secret=secret,
        )
    return {"events": events, "next_cursor": next_cursor, "limit": page_size}


def latest_discard_record(conn: sqlite3.Connection, branch_id: str) -> dict[str, Any] | None:
    """最近一次 discard 的完整 record（来自命令层 ``domain_events`` 审计）。"""
    if not guard.has_table(conn, "domain_events"):
        return None
    try:
        rows = conn.execute(
            "SELECT payload_json FROM domain_events"
            " WHERE action = 'agent_branch.discarded'"
            " AND resource_type = 'agent_branch' AND resource_id = ?"
            " ORDER BY id DESC LIMIT 20",
            (str(branch_id),),
        ).fetchall()
    except sqlite3.Error:  # pragma: no cover - 坏库降级
        return None
    for row in rows:
        payload = guard.loads(row["payload_json"], None)
        if isinstance(payload, Mapping) and isinstance(payload.get("discard"), Mapping):
            return sanitize(dict(payload["discard"]))
    return None


__all__ = [
    "EVENTS_LIMIT_DEFAULT",
    "audit_acceptance",
    "audit_branch",
    "audit_event",
    "audit_handoff",
    "audit_merge",
    "audit_run",
    "latest_discard_record",
    "page_branch_events",
    "sanitize",
    "sanitize_context_manifest",
    "sanitize_fingerprint",
    "sanitize_route_snapshot",
]
