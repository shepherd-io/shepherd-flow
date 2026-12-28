"""owner-tier 项目动作的 API 审批请求（#110b）。

复用既有 ``approval_requests`` 表（不新增表 / 不新增迁移、不改工具审批语义）：
维护者（maintainer+）对 owner-only 项目动作发起审批请求，项目 active human owner
通过项目作用域审批 API 决定；批准时原动作**恰好执行一次**。

设计要点：

- **请求创建零业务副作用**：只写一条 ``approval_requests`` 行（status=pending）。
- **可见性**：owner 可见项目全部请求；其他项目成员只可见自己发起的请求。
- **决策人**：必须是项目 active human owner；没有可认证人类 owner 时返回稳定
  错误 ``approval_decider_unavailable``，不降级成 agent / requester 自批；显式
  禁止 requester 自批（``self_approval``）。
- **恰好一次**：决策在单个 ``BEGIN IMMEDIATE`` 事务里完成 —— 条件更新
  ``WHERE id = ? AND status = 'pending'`` + 原动作命令（以 SAVEPOINT 隔离）+
  审批状态落 approved；并发决定由写锁串行化，第二次读到终态后幂等返回或 409。
- **执行失败不伪装成功**：动作命令失败时回滚到 SAVEPOINT（不留半截业务变更），
  审批行落 ``status='failed'`` + ``context.execution_error``，返回 409
  ``approval_execution_failed``。
- **TTL**：默认 3600 秒（``APPROVAL_TTL_SECONDS``）；过期在决策时落
  ``status='expired'``，读侧按有效期投影。永不「永不过期」。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from shepherd.approval import engine as approval_engine
from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import authz, subjects

#: 审批请求默认有效期（秒）。写入契约；不得永不过期。
APPROVAL_TTL_SECONDS = 3600

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_EXPIRED = "expired"
STATUS_FAILED = "failed"

VALID_STATUSES: tuple[str, ...] = (
    STATUS_PENDING,
    STATUS_APPROVED,
    STATUS_REJECTED,
    STATUS_EXPIRED,
    STATUS_FAILED,
)

VALID_DECISIONS: tuple[str, ...] = ("approve", "reject")

#: owner-tier 动作集合：从 ``authz.ACTION_MIN_ROLE`` 推导，不手抄第二份动作表。
OWNER_TIER_ACTIONS: frozenset[str] = frozenset(
    action for action, role in authz.ACTION_MIN_ROLE.items() if role == "owner"
)

#: 当前 API 上已接线的 owner-tier 动作（执行分派表）。
_EXECUTABLE_ACTIONS: frozenset[str] = frozenset(
    {"project:delete", "issue:delete", "project:member_manage"}
)


class ApprovalError(Exception):
    """审批请求的稳定拒绝 / 失败（code 直接进 API 错误信封）。"""

    def __init__(
        self,
        code: str,
        http_status: int = 409,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.http_status = http_status
        self.details = dict(details or {})


def requires_owner_approval(action: str) -> bool:
    """该动作是否 owner-tier（可从 ACTION_MIN_ROLE 推导）。"""
    return str(action or "") in OWNER_TIER_ACTIONS


def _iso_utc(ms: int) -> str:
    return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _text_time(ms: int) -> str:
    """与 ``approval_engine._now()`` 同格式的本地时间文本。"""
    return datetime.fromtimestamp(int(ms) / 1000).strftime("%Y-%m-%d %H:%M:%S")


def _now_ms(now_ms: int | None = None) -> int:
    return int(now_ms if now_ms is not None else guard.now_ms())


def _connect_read(db_path: str) -> sqlite3.Connection | None:
    path = os.path.expanduser(str(db_path or ""))
    if not path or not os.path.exists(path):
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error:
        return None
    return conn


def _connect_write(db_path: str) -> sqlite3.Connection:
    path = os.path.expanduser(str(db_path or ""))
    conn = sqlite3.connect(path, timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _parse_context(row: sqlite3.Row) -> dict[str, Any]:
    raw = ""
    try:
        raw = str(row["context"] or "")
    except (KeyError, IndexError):
        raw = ""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _approval_rows_for_project(
    conn: sqlite3.Connection, project_id: str
) -> list[tuple[sqlite3.Row, dict[str, Any]]]:
    if not OWNER_TIER_ACTIONS:
        return []
    placeholders = ",".join("?" for _ in OWNER_TIER_ACTIONS)
    try:
        rows = conn.execute(
            f"SELECT * FROM approval_requests WHERE action IN ({placeholders})"
            " ORDER BY created_at, id",
            tuple(sorted(OWNER_TIER_ACTIONS)),
        ).fetchall()
    except sqlite3.Error:
        return []
    matched: list[tuple[sqlite3.Row, dict[str, Any]]] = []
    for row in rows:
        ctx = _parse_context(row)
        if str(ctx.get("project_id") or "") != project_id:
            continue
        matched.append((row, ctx))
    return matched


def _row_for_project(
    conn: sqlite3.Connection, project_id: str, approval_id: str
) -> tuple[sqlite3.Row, dict[str, Any]] | None:
    try:
        row = conn.execute(
            "SELECT * FROM approval_requests WHERE id = ?", (approval_id,)
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    if str(row["action"] or "") not in OWNER_TIER_ACTIONS:
        return None
    ctx = _parse_context(row)
    if str(ctx.get("project_id") or "") != project_id:
        return None
    return row, ctx


def _effective_status(row: sqlite3.Row, ctx: dict[str, Any], now_ms: int) -> str:
    status = str(row["status"] or "")
    if status == STATUS_PENDING:
        expires_at_ms = int(ctx.get("expires_at_ms") or 0)
        if expires_at_ms and now_ms >= expires_at_ms:
            return STATUS_EXPIRED
    return status


def _view(row: sqlite3.Row, ctx: dict[str, Any], now_ms: int) -> dict[str, Any]:
    """审批请求的对外投影（不含任何凭据材料）。"""
    status = _effective_status(row, ctx, now_ms)
    payload: dict[str, Any] = {
        "approval_id": str(row["id"]),
        "project_id": str(ctx.get("project_id") or ""),
        "action": str(row["action"] or ""),
        "status": status,
        "target": str(row["target"] or ""),
        "requester": str(row["requester"] or ""),
        "requested_by": str(ctx.get("requested_by") or row["requester"] or ""),
        "requested_by_name": str(ctx.get("requested_by_name") or ""),
        "decision": str(row["decision"] or ""),
        "decided_by": str(row["decided_by"] or ""),
        "decided_by_name": str(row["decided_by_name"] or ""),
        "decision_reason": str(ctx.get("decision_reason") or ""),
        "payload": ctx.get("payload") if isinstance(ctx.get("payload"), dict) else {},
        "diff": ctx.get("diff") if isinstance(ctx.get("diff"), dict) else {},
        "created_at": str(row["created_at"] or ""),
        "resolved_at": str(row["resolved_at"] or ""),
        "expires_at": str(ctx.get("expires_at") or ""),
        "expires_at_ms": int(ctx.get("expires_at_ms") or 0),
    }
    if isinstance(ctx.get("result"), dict):
        payload["result"] = ctx["result"]
    if isinstance(ctx.get("execution_error"), dict):
        payload["execution_error"] = ctx["execution_error"]
    return payload


# ── 读侧 ────────────────────────────────────────────────────────────────


def get_request(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    approval_id: str,
    now_ms: int | None = None,
) -> dict[str, Any] | None:
    """按 ID 取一条项目作用域的审批请求（项目不匹配 ⇒ None）。"""
    found = _row_for_project(conn, project_id, approval_id)
    if found is None:
        return None
    row, ctx = found
    return _view(row, ctx, _now_ms(now_ms))


def list_requests(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    viewer_uid: str,
    is_owner: bool,
    status: str = "",
    now_ms: int | None = None,
) -> list[dict[str, Any]]:
    """列项目审批请求：owner 全部，其他成员只看到自己发起的。"""
    now = _now_ms(now_ms)
    wanted = str(status or "").strip()
    items: list[dict[str, Any]] = []
    for row, ctx in _approval_rows_for_project(conn, project_id):
        if not is_owner and str(row["requester"] or "") != viewer_uid:
            continue
        view = _view(row, ctx, now)
        if wanted and view["status"] != wanted:
            continue
        items.append(view)
    return items


# ── 角色 / 决策人判定 ────────────────────────────────────────────────────


def requester_status(
    conn: sqlite3.Connection, *, project_id: str, uid: str
) -> str:
    """发起人的项目角色：非成员 / 低于 maintainer 返回空串。"""
    role = authz.role_of(uid, project_id, conn=conn)
    if role is None:
        return ""
    if authz.ROLE_ORDER.get(role, 0) < authz.ROLE_ORDER.get("maintainer", 3):
        return ""
    return role


def account_name(conn: sqlite3.Connection, uid: str) -> str:
    account = subjects.resolve_account(uid, conn=conn)
    if account is None:
        return str(uid or "")
    return str(account.handle or account.uid or uid or "")


def active_human_owner_uids(conn: sqlite3.Connection, project_id: str) -> list[str]:
    """项目内 active human owner 的 uid 列表（agent / 停用 owner 不算）。"""
    if not guard.has_table(conn, "project_members"):
        return []
    try:
        rows = conn.execute(
            "SELECT uid, role FROM project_members"
            " WHERE project_id = ? AND revoked_at_ms IS NULL"
            " ORDER BY granted_at_ms, uid",
            (project_id,),
        ).fetchall()
    except sqlite3.Error:
        return []
    owners: list[str] = []
    for row in rows:
        uid = str(row["uid"] or "").strip()
        if not uid or uid in owners:
            continue
        role = str(row["role"] or "").strip().lower()
        if role != "owner":
            continue
        account = subjects.resolve_account(uid, conn=conn)
        if account is None:
            continue
        if str(account.kind or "").strip().lower() != "human":
            continue
        if not account.active:
            continue
        owners.append(uid)
    return owners


def has_active_human_owner(conn: sqlite3.Connection, project_id: str) -> bool:
    return bool(active_human_owner_uids(conn, project_id))


def decider_check(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    actor_uid: str,
    requester_uid: str,
) -> dict[str, Any]:
    """决策资格判定（成员先在 API 层判过；这里给稳定结论）。

    返回 ``{"verdict": "ok"|"self_approval"|"approval_decider_unavailable"|
    "forbidden_role", "name": ...}``。
    """
    if requester_uid and subjects.same_human(actor_uid, requester_uid):
        return {"verdict": "self_approval", "reason": "self_approval"}
    human_owners = active_human_owner_uids(conn, project_id)
    if not human_owners:
        return {
            "verdict": "approval_decider_unavailable",
            "reason": "no_active_human_owner",
        }
    role = authz.role_of(actor_uid, project_id, conn=conn)
    account = subjects.resolve_account(actor_uid, conn=conn)
    if account is None:
        return {"verdict": "forbidden_role", "reason": "not_human_owner"}
    is_human = str(account.kind or "").strip().lower() == "human"
    is_active = bool(account.active)
    if not is_human or not is_active:
        return {"verdict": "forbidden_role", "reason": "not_human_owner"}
    if role != "owner" or actor_uid not in human_owners:
        return {"verdict": "forbidden_role", "reason": "not_project_owner"}
    return {
        "verdict": "ok",
        "name": str(account.handle or account.uid or actor_uid),
    }


# ── 请求快照（old → new diff）───────────────────────────────────────────


def build_snapshot(
    conn: sqlite3.Connection,
    *,
    action: str,
    project_id: str,
    payload: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """计算「target 可读文本 + old→new diff」（只读，不产生任何业务变更）。"""
    if action == "project:delete":
        return _snapshot_project_delete(conn, project_id)
    if action == "issue:delete":
        return _snapshot_issue_delete(conn, project_id, payload)
    if action == "project:member_manage":
        return _snapshot_member_manage(conn, project_id, payload)
    return f"project:{project_id}", {}


def _snapshot_project_delete(
    conn: sqlite3.Connection, project_id: str
) -> tuple[str, dict[str, Any]]:
    before: dict[str, Any] | None = None
    if guard.has_table(conn, "projects"):
        cols = guard.table_columns(conn, "projects")
        wanted = ["id", "name", "project_key"]
        for optional in ("display_name", "operating_mode"):
            if optional in cols:
                wanted.append(optional)
        try:
            row = conn.execute(
                f"SELECT {', '.join(wanted)} FROM projects WHERE id = ?",
                (project_id,),
            ).fetchone()
        except sqlite3.Error:
            row = None
        if row is not None:
            before = {name: row[name] for name in wanted}
            if guard.has_table(conn, "issues"):
                try:
                    before["issue_count"] = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM issues WHERE project_id = ?",
                            (project_id,),
                        ).fetchone()[0]
                        or 0
                    )
                except sqlite3.Error:
                    pass
    name = ""
    if isinstance(before, dict):
        name = str(before.get("name") or before.get("project_key") or "")
    target = f"project:{project_id}" + (f" ({name})" if name else "")
    diff = {"project": {"before": before, "after": None}}
    return target, diff


def _snapshot_issue_delete(
    conn: sqlite3.Connection, project_id: str, payload: dict[str, Any]
) -> tuple[str, dict[str, Any]]:
    active_ids: list[str] = []
    if guard.has_table(conn, "issues"):
        has_soft = "deleted_at_ms" in guard.table_columns(conn, "issues")
        where = " WHERE project_id = ?" + (
            " AND deleted_at_ms IS NULL" if has_soft else ""
        )
        try:
            rows = conn.execute(
                "SELECT id FROM issues" + where + " ORDER BY id", (project_id,)
            ).fetchall()
            active_ids = [str(row["id"]) for row in rows]
        except sqlite3.Error:
            active_ids = []
    if payload.get("all"):
        selected = list(active_ids)
        target = f"project:{project_id}/issues: all ({len(selected)} active)"
    else:
        active_set = set(active_ids)
        raw = payload.get("issue_ids") or []
        requested = [str(item) for item in raw] if isinstance(raw, list) else []
        selected = [item for item in requested if item in active_set]
        target = (
            f"project:{project_id}/issues: {len(selected)} selected"
            + (f" [{','.join(selected[:5])}]" if selected else "")
        )
    diff = {
        "issues": {"before": selected, "after": []},
        "active_issue_count_before": len(active_ids),
    }
    return target, diff


def _snapshot_member_manage(
    conn: sqlite3.Connection, project_id: str, payload: dict[str, Any]
) -> tuple[str, dict[str, Any]]:
    """成员变更快照：目标成员 + 变更前角色 → 变更后角色。"""
    subject_uid = str(payload.get("subject_uid") or "")
    operation = str(payload.get("operation") or "put").strip().lower()
    before: dict[str, Any] | None = None
    if guard.has_table(conn, "project_members"):
        try:
            row = conn.execute(
                "SELECT uid, role, granted_at_ms FROM project_members"
                " WHERE project_id = ? AND uid = ? AND revoked_at_ms IS NULL"
                " ORDER BY granted_at_ms DESC, id DESC LIMIT 1",
                (project_id, subject_uid),
            ).fetchone()
        except sqlite3.Error:
            row = None
        if row is not None:
            before = {
                "uid": str(row["uid"] or ""),
                "role": str(row["role"] or ""),
                "revision": int(row["granted_at_ms"] or 0),
            }
    if operation == "delete":
        after: dict[str, Any] | None = None
        target = f"project:{project_id}/members/{subject_uid} (revoke)"
    else:
        after = {"uid": subject_uid, "role": str(payload.get("role") or "")}
        target = (
            f"project:{project_id}/members/{subject_uid}"
            f" -> {str(payload.get('role') or '')}"
        )
    diff = {"member": {"subject_uid": subject_uid, "before": before, "after": after}}
    return target, diff


# ── 创建请求 ────────────────────────────────────────────────────────────


def _idempotency_fingerprint(project_id: str, action: str, payload: dict[str, Any]) -> str:
    """同一幂等键的请求体指纹：同键不同体必须 409，不能静默复用旧请求。"""
    canonical = json.dumps(
        {
            "project_id": str(project_id),
            "action": str(action),
            "payload": dict(payload or {}),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _request_by_idempotency(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    action: str,
    requester_uid: str,
    idempotency_key: str,
) -> tuple[sqlite3.Row, dict[str, Any]] | None:
    """按 ``(project, action, requester, key)`` 找已有审批请求（含终态）。"""
    try:
        rows = conn.execute(
            "SELECT * FROM approval_requests WHERE action = ? AND requester = ?"
            " ORDER BY created_at DESC, id DESC",
            (str(action), str(requester_uid)),
        ).fetchall()
    except sqlite3.Error:
        return None
    for row in rows:
        ctx = _parse_context(row)
        if str(ctx.get("project_id") or "") != str(project_id):
            continue
        if str(ctx.get("idempotency_key") or "") == str(idempotency_key):
            return row, ctx
    return None


def create_request(
    *,
    db_path: str,
    project_id: str,
    action: str,
    requester_uid: str,
    requester_name: str,
    payload: dict[str, Any],
    target: str,
    diff: dict[str, Any],
    now_ms: int | None = None,
    ttl_seconds: int = APPROVAL_TTL_SECONDS,
    idempotency_key: str = "",
) -> dict[str, Any]:
    """落一条 pending 审批请求（**只写 approval_requests 一行**）。

    带 ``idempotency_key`` 时按 ``(project_id, action, requester, key)`` 幂等：
    重试返回同一审批视图，不新增行；同键不同请求体返回 409 ``idempotency_mismatch``。
    """
    if action not in OWNER_TIER_ACTIONS:
        raise ApprovalError(
            "invalid_argument",
            400,
            {"reason": "not_owner_tier_action", "action": action},
        )
    if not project_id or not requester_uid:
        raise ApprovalError(
            "invalid_argument", 400, {"reason": "project_and_requester_required"}
        )
    ttl = int(ttl_seconds)
    if ttl <= 0:
        raise ApprovalError("invalid_argument", 400, {"reason": "invalid_ttl"})
    key = str(idempotency_key or "").strip()
    fingerprint = _idempotency_fingerprint(project_id, action, payload) if key else ""
    now = _now_ms(now_ms)
    expires_at_ms = now + ttl * 1000
    approval_id = f"apv-{uuid.uuid4().hex[:12]}"
    ctx = {
        "source": "project-action-approval",
        "project_id": str(project_id),
        "action": str(action),
        "payload": dict(payload or {}),
        "diff": dict(diff or {}),
        "requested_by": str(requester_uid),
        "requested_by_name": str(requester_name or requester_uid),
        "expires_at_ms": expires_at_ms,
        "expires_at": _iso_utc(expires_at_ms),
    }
    if key:
        ctx["idempotency_key"] = key
        ctx["idempotency_fingerprint"] = fingerprint
    conn = approval_engine._connect(db_path)
    try:
        approval_engine.ensure_schema_on(conn)
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        try:
            if key:
                existing = _request_by_idempotency(
                    conn,
                    project_id=str(project_id),
                    action=str(action),
                    requester_uid=str(requester_uid),
                    idempotency_key=key,
                )
                if existing is not None:
                    row, existing_ctx = existing
                    stored = str(existing_ctx.get("idempotency_fingerprint") or "")
                    if stored and stored != fingerprint:
                        conn.rollback()
                        raise ApprovalError(
                            "idempotency_mismatch",
                            409,
                            {
                                "reason": "idempotency_mismatch",
                                "approval_id": str(row["id"]),
                            },
                        )
                    view = _view(row, existing_ctx, now)
                    conn.commit()
                    return view
            conn.execute(
                "INSERT INTO approval_requests"
                " (id, action, target, risk_level, requester, chat_id, status, decision,"
                "  decided_by, decided_by_name, context, created_at)"
                " VALUES (?, ?, ?, 'P0', ?, '', 'pending', '', '', '', ?, ?)",
                (
                    approval_id,
                    str(action),
                    str(target or ""),
                    str(requester_uid),
                    json.dumps(ctx, ensure_ascii=False),
                    approval_engine._now(),
                ),
            )
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
    finally:
        guard.close_quietly(conn)

    read_conn = _connect_read(db_path)
    if read_conn is not None:
        try:
            view = get_request(
                read_conn,
                project_id=str(project_id),
                approval_id=approval_id,
                now_ms=now,
            )
            if view is not None:
                return view
        finally:
            guard.close_quietly(read_conn)
    # 读回失败时按刚写入的内容构造投影（不吞掉创建本身）
    return {
        "approval_id": approval_id,
        "project_id": str(project_id),
        "action": str(action),
        "status": STATUS_PENDING,
        "target": str(target or ""),
        "requester": str(requester_uid),
        "requested_by": str(requester_uid),
        "requested_by_name": str(requester_name or requester_uid),
        "decision": "",
        "decided_by": "",
        "decided_by_name": "",
        "decision_reason": "",
        "payload": dict(payload or {}),
        "diff": dict(diff or {}),
        "created_at": "",
        "resolved_at": "",
        "expires_at": ctx["expires_at"],
        "expires_at_ms": expires_at_ms,
    }


# ── 决策 ────────────────────────────────────────────────────────────────


def _execute_action(
    *,
    conn: sqlite3.Connection,
    credential: subjects.Credential,
    action: str,
    project_id: str,
    payload: dict[str, Any],
    approval_id: str,
    requested_by: str,
    approved_by: str,
    request_id: str,
    now_ms: int,
    db_path: str,
) -> Any:
    """在外部事务（conn）里执行原动作命令，返回 CommandResult。"""
    from shepherd.flow import commands as flow_commands

    meta = {
        "approval_id": approval_id,
        "requested_by": requested_by,
        "approved_by": approved_by,
    }
    if action == "project:delete":
        return flow_commands.delete_project(
            credential,
            project_id=project_id,
            reason=str(payload.get("reason") or ""),
            request_id=request_id,
            idempotency_key="",
            conn=conn,
            path=db_path,
            now_ms=now_ms,
            approval_meta=meta,
        )
    if action == "project:member_manage":
        operation = str(payload.get("operation") or "put").strip().lower()
        if operation == "delete":
            return flow_commands.delete_project_member(
                credential,
                project_id=project_id,
                subject_uid=str(payload.get("subject_uid") or ""),
                reason=str(payload.get("reason") or ""),
                expected_revision=payload.get("expected_revision"),
                request_id=request_id,
                idempotency_key="",
                conn=conn,
                path=db_path,
                now_ms=now_ms,
                approval_meta=meta,
            )
        return flow_commands.put_project_member(
            credential,
            project_id=project_id,
            subject_uid=str(payload.get("subject_uid") or ""),
            role=str(payload.get("role") or ""),
            reason=str(payload.get("reason") or ""),
            expected_revision=payload.get("expected_revision"),
            request_id=request_id,
            idempotency_key="",
            conn=conn,
            path=db_path,
            now_ms=now_ms,
            approval_meta=meta,
        )
    if action == "issue:delete":
        raw_ids = payload.get("issue_ids") or []
        issue_ids = [str(item) for item in raw_ids] if isinstance(raw_ids, list) else []
        expected_count = payload.get("expected_count")
        if isinstance(expected_count, bool) or not isinstance(expected_count, int):
            expected_count = None
        return flow_commands.batch_delete_issues(
            credential,
            project_id=project_id,
            issue_ids=issue_ids,
            all_issues=bool(payload.get("all")),
            expected_count=expected_count,
            reason=str(payload.get("reason") or ""),
            request_id=request_id,
            idempotency_key="",
            conn=conn,
            path=db_path,
            now_ms=now_ms,
            approval_meta=meta,
        )
    return flow_commands.CommandResult(
        False,
        flow_commands.CODE_INVALID_ARGUMENT,
        400,
        {"message": f"unsupported approval action: {action}"},
    )


def _decider_snapshot(actor: str) -> tuple[str, dict[str, Any]]:
    """HTTP 审批人（已认证 uid）→ canonical uid（跟随 active 链接，只读）+ 证据.

    ``decided_by_uid`` 是决策时快照（0.8.0 · #405）：只读身份账本；账本读不动 /
    链接断 ⇒ 空串（不写归属），决策本身照常落库。
    """
    from shepherd import identity as _identity
    from shepherd import identity_store as _identity_store

    raw = str(actor or "").strip()
    evidence: dict[str, Any] = {
        "raw": raw, "channel": "", "outcome": "", "via": "",
        "chat_uid": raw, "canonical_uid": "", "link_id": "", "detail": "",
    }
    if not raw:
        evidence["outcome"] = "machine_key"
        return "", evidence
    if not _identity.is_uid(raw):
        evidence["outcome"] = "invalid"
        evidence["detail"] = "actor_not_uid"
        return "", evidence
    try:
        lookup = _identity_store.canonical_human_uid(_identity.normalize_uid(raw))
    except Exception as exc:  # noqa: BLE001 - 账本故障 fail closed（不写归属）
        evidence["outcome"] = "unavailable"
        evidence["detail"] = str(exc)[:200]
        return "", evidence
    if lookup.outcome in ("self", "linked"):
        evidence["outcome"] = "resolved"
        evidence["via"] = "credential"
        evidence["canonical_uid"] = lookup.uid
        evidence["link_id"] = lookup.link_id
        return lookup.uid, evidence
    evidence["outcome"] = "unavailable" if lookup.outcome == "unavailable" else "invalid"
    evidence["link_id"] = lookup.link_id
    evidence["detail"] = lookup.detail
    return "", evidence


def _update_decision(
    conn: sqlite3.Connection,
    *,
    approval_id: str,
    status: str,
    decision: str,
    decided_by: str,
    decided_by_uid: str,
    decided_by_name: str,
    resolved_at: str,
    context: dict[str, Any],
) -> bool:
    cursor = conn.execute(
        "UPDATE approval_requests SET status = ?, decision = ?, decided_by = ?,"
        " decided_by_uid = ?, decided_by_name = ?, resolved_at = ?, context = ?"
        " WHERE id = ? AND status = 'pending'",
        (
            status,
            decision,
            decided_by,
            str(decided_by_uid or ""),
            decided_by_name,
            resolved_at,
            json.dumps(context, ensure_ascii=False),
            approval_id,
        ),
    )
    return int(cursor.rowcount or 0) == 1


def _reload_view(
    conn: sqlite3.Connection,
    approval_id: str,
    ctx: dict[str, Any],
    now_ms: int,
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM approval_requests WHERE id = ?", (approval_id,)
    ).fetchone()
    if row is None:
        raise ApprovalError("approval_not_found", 404, {"approval_id": approval_id})
    return _view(row, ctx, now_ms)


def decide_request(
    credential: subjects.Credential,
    *,
    db_path: str,
    project_id: str,
    approval_id: str,
    decision: str,
    reason: str = "",
    actor_uid: str = "",
    actor_name: str = "",
    request_id: str = "",
    now_ms: int | None = None,
) -> dict[str, Any]:
    """决定一条审批请求（approve 执行原动作恰好一次 / reject 不执行）。"""
    decision_s = str(decision or "").strip().lower()
    if decision_s not in VALID_DECISIONS:
        raise ApprovalError(
            "invalid_argument",
            400,
            {"reason": "decision_invalid", "field": "decision"},
        )
    now = _now_ms(now_ms)
    conn = _connect_write(db_path)
    try:
        approval_engine.ensure_schema_on(conn)
        conn.execute("BEGIN IMMEDIATE")
        found = _row_for_project(conn, project_id, approval_id)
        if found is None:
            raise ApprovalError(
                "approval_not_found",
                404,
                {"reason": "approval_not_found", "approval_id": approval_id},
            )
        row, ctx = found
        requester = str(row["requester"] or "")
        if actor_uid and subjects.same_human(actor_uid, requester):
            raise ApprovalError(
                "self_approval",
                403,
                {"reason": "self_approval", "approval_id": approval_id},
            )
        status = str(row["status"] or "")
        if status == STATUS_PENDING:
            expires_at_ms = int(ctx.get("expires_at_ms") or 0)
            if expires_at_ms and now >= expires_at_ms:
                conn.execute(
                    "UPDATE approval_requests SET status = 'expired', resolved_at = ?"
                    " WHERE id = ? AND status = 'pending'",
                    (_text_time(now), approval_id),
                )
                conn.execute("COMMIT")
                raise ApprovalError(
                    "approval_expired",
                    409,
                    {"reason": "approval_expired", "approval_id": approval_id, "status": "expired"},
                )
        elif status == STATUS_EXPIRED:
            raise ApprovalError(
                "approval_expired",
                409,
                {"reason": "approval_expired", "approval_id": approval_id, "status": "expired"},
            )

        if status in (STATUS_APPROVED, STATUS_REJECTED, STATUS_FAILED):
            stored_decision = str(row["decision"] or "")
            if status == STATUS_FAILED and stored_decision == decision_s:
                raise ApprovalError(
                    "approval_execution_failed",
                    409,
                    {
                        "reason": "approval_execution_failed",
                        "approval_id": approval_id,
                        "status": STATUS_FAILED,
                        "execution_error": ctx.get("execution_error") or {},
                    },
                )
            if status in (STATUS_APPROVED, STATUS_REJECTED) and stored_decision == decision_s:
                view = _view(row, ctx, now)
                conn.execute("ROLLBACK")
                return view
            raise ApprovalError(
                "approval_already_decided",
                409,
                {
                    "reason": "approval_already_decided",
                    "approval_id": approval_id,
                    "status": status,
                    "decision": stored_decision,
                },
            )

        if status != STATUS_PENDING:
            raise ApprovalError(
                "approval_already_decided",
                409,
                {
                    "reason": "approval_already_decided",
                    "approval_id": approval_id,
                    "status": status,
                },
            )

        actor = str(actor_uid or "")
        actor_label = str(actor_name or actor_uid or "")
        decided_by_uid, decided_evidence = _decider_snapshot(actor)
        if decision_s == "reject":
            new_ctx = dict(ctx)
            new_ctx["decided_identity"] = decided_evidence
            if reason:
                new_ctx["decision_reason"] = str(reason)
            changed = _update_decision(
                conn,
                approval_id=approval_id,
                status=STATUS_REJECTED,
                decision="reject",
                decided_by=actor,
                decided_by_uid=decided_by_uid,
                decided_by_name=actor_label,
                resolved_at=_text_time(now),
                context=new_ctx,
            )
            if not changed:
                raise ApprovalError(
                    "approval_already_decided",
                    409,
                    {"reason": "approval_already_decided", "approval_id": approval_id},
                )
            conn.execute("COMMIT")
            return _reload_view(conn, approval_id, new_ctx, now)

        # approve: SAVEPOINT 包住原动作，失败时回滚业务写入再记 failed
        action = str(row["action"] or "")
        raw_payload = ctx.get("payload")
        payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
        conn.execute("SAVEPOINT approval_exec")
        try:
            result = _execute_action(
                conn=conn,
                credential=credential,
                action=action,
                project_id=project_id,
                payload=payload,
                approval_id=approval_id,
                requested_by=requester,
                approved_by=actor,
                request_id=request_id,
                now_ms=now,
                db_path=db_path,
            )
        except Exception:
            conn.execute("ROLLBACK TO SAVEPOINT approval_exec")
            conn.execute("RELEASE SAVEPOINT approval_exec")
            raise

        if result.ok:
            new_ctx = dict(ctx)
            new_ctx["result"] = dict(result.data or {})
            new_ctx["decided_identity"] = decided_evidence
            changed = _update_decision(
                conn,
                approval_id=approval_id,
                status=STATUS_APPROVED,
                decision="approve",
                decided_by=actor,
                decided_by_uid=decided_by_uid,
                decided_by_name=actor_label,
                resolved_at=_text_time(now),
                context=new_ctx,
            )
            conn.execute("RELEASE SAVEPOINT approval_exec")
            if not changed:
                conn.execute("ROLLBACK")
                raise ApprovalError(
                    "approval_already_decided",
                    409,
                    {"reason": "approval_already_decided", "approval_id": approval_id},
                )
            conn.execute("COMMIT")
            return _reload_view(conn, approval_id, new_ctx, now)

        # 执行失败：回滚到 SAVEPOINT，不留半截业务变更；审批行落 failed
        conn.execute("ROLLBACK TO SAVEPOINT approval_exec")
        conn.execute("RELEASE SAVEPOINT approval_exec")
        error_info = {
            "code": str(result.code or "internal_error"),
            "http_status": int(result.http_status or 500),
        }
        new_ctx = dict(ctx)
        new_ctx["execution_error"] = error_info
        new_ctx["decision_reason"] = str(reason or "")
        new_ctx["decided_identity"] = decided_evidence
        _update_decision(
            conn,
            approval_id=approval_id,
            status=STATUS_FAILED,
            decision="approve",
            decided_by=actor,
            decided_by_uid=decided_by_uid,
            decided_by_name=actor_label,
            resolved_at=_text_time(now),
            context=new_ctx,
        )
        conn.execute("COMMIT")
        raise ApprovalError(
            "approval_execution_failed",
            409,
            {
                "reason": "approval_execution_failed",
                "approval_id": approval_id,
                "status": STATUS_FAILED,
                "cause_code": error_info["code"],
                "cause_http_status": error_info["http_status"],
            },
        )
    except ApprovalError:
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    except Exception:
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        guard.close_quietly(conn)
