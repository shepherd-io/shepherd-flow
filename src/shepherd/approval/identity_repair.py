"""旧审批归属清点与修复 · Inventory + repair of approval-minted ownership (0.8.0 · #405).

真源：``docs/design/approval-identity.md`` §七。

职责 · Why
----------
0.8.0 之前 ``project_create`` 审批路径把聊天侧 uid（alias）写成
``projects.created_by`` 与 ``project_members.role='owner'``。显式身份链接（§四）建立后，
归属仍留在 alias 上。本模块提供：

1. :func:`inventory` —— **只读**清点两个库（``flow.db`` / ``identity.db``），
   绝不建库 / 绝不建表 / 绝不 ALTER；
2. :func:`repair_approval_ownership` —— 只修「可证明」的审批误铸指纹：
   active link ``alias A → canonical B`` + ``projects.created_by = A`` +
   A 的 active owner 行 + B 是 active human 且不是 alias + 无 pending_grants 指向 A。
   rename（B 不是 active 成员）或 merge（B 已是 active 成员：先提 owner 再撤 A）。

纪律 · Discipline
-----------------
- 默认 dry-run：只读、零写入、零建库；可反复跑。
- ``apply=True`` 才写：先强制 SQLite Backup API 备份（失败即中止），再单事务
  （``BEGIN IMMEDIATE`` + busy_timeout）写 ``project_members`` / ``projects`` /
  ``domain_events``；任何一步失败整笔回滚。
- 绝不改：``approval_requests``（含 ``decided_by_uid``）、``domain_events`` 老行、
  revoked 成员行、``identity_links``、``cron_grants``、``agent_ownership``、``project_paths``。
- 幂等：修完后 ``created_by=B`` 且成员行 uid=B ⇒ 二次跑 0 候选。
- 不猜：无 active link ⇒ 0 候选；只有 revoked link / 目标非法 ⇒ 只报告不修。

报告结构 · Report shape
-----------------------
``applied``（apply 实际写入）/ ``would_apply``（dry-run 预览）/ ``skipped``（全部未修项，
带 reason 枚举）/ ``ambiguous``（``skipped`` 中需要人裁定的子集：``not_approval_minted`` /
``pending_grant_on_alias`` / ``multiple_owner_aliases`` / ``canonical_not_active_human`` /
``link_revoked``）/ ``warnings``（``approval_unmatched`` 只警告不阻止）/ ``counts`` /
``backup_dir`` / ``inventory``。

Design: docs/design/approval-identity.md
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from datetime import UTC, datetime
from typing import Any

from .. import identity, identity_store
from ..flow import _sqlite_guard as guard
from ..flow import events as flow_events
from ..paths import get_flow_db_path, get_shepherd_home

#: 修复审计事件名（§7.3）· Repair audit action.
ACTION_OWNERSHIP_REPAIRED = "ownership.decider_repaired"
#: merge 提权时的成员角色事件（§7.4，复用既有事件名）· Existing role-change event.
ACTION_MEMBER_ROLE_CHANGED = "member.role_changed"

#: 退出码（§7.3）· Exit codes.
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = 2
EXIT_OPERATOR = 3

#: 稳定错误码 · Stable error codes.
CODE_REASON_REQUIRED = "reason_required"
CODE_INVALID_ALIAS = "invalid_alias_uid"
CODE_OPERATOR_REQUIRED = "operator_identity_unresolved"
CODE_BACKUP_FAILED = "backup_failed"
CODE_TRANSACTION_FAILED = "repair_transaction_failed"
CODE_REPORT_FAILED = "report_write_failed"

#: 跳过 / 歧义原因枚举（§7.2 / §7.5）· Skip / ambiguity reasons.
REASON_NOT_APPROVAL_MINTED = "not_approval_minted"
REASON_PENDING_GRANT_ON_ALIAS = "pending_grant_on_alias"
REASON_MULTIPLE_OWNER_ALIASES = "multiple_owner_aliases"
REASON_CANONICAL_NOT_ACTIVE_HUMAN = "canonical_not_active_human"
REASON_LINK_REVOKED = "link_revoked"
REASON_APPROVAL_UNMATCHED = "approval_unmatched"
#: 防御性：active link 的 alias 本身已停用 / 非人类 / 缺失（M3 校验下不该出现）。
REASON_ALIAS_NOT_ACTIVE_HUMAN = "alias_not_active_human"
#: apply 时护栏未通过（§7.4）· Owner guard failed during apply.
REASON_OWNER_GUARD = "owner_guard"

AMBIGUITY_REASONS: frozenset[str] = frozenset(
    {
        REASON_NOT_APPROVAL_MINTED,
        REASON_PENDING_GRANT_ON_ALIAS,
        REASON_MULTIPLE_OWNER_ALIASES,
        REASON_CANONICAL_NOT_ACTIVE_HUMAN,
        REASON_LINK_REVOKED,
    }
)

_LINKIN_SCOPES = frozenset({"tenant", "global"})
_BACKUP_PREFIX = "repair-approval-identity-"


class RepairError(RuntimeError):
    """显式拒绝 / 失败（带稳定 code 与退出码）· Explicit refusal / failure."""

    def __init__(self, code: str, message: str = "", exit_code: int = EXIT_FAILED) -> None:
        super().__init__(message or code)
        self.code = str(code or "")
        self.exit_code = int(exit_code)


class _OwnerGuardError(RuntimeError):
    """单个项目在 apply 时的护栏不满足（回滚到 savepoint，转 skip）。"""


class _EventWriteError(RuntimeError):
    """审计事件写不进当前事务（整体回滚，不留无痕修改）。"""


# ── 路径 / 连接 ───────────────────────────────────────────────────────


def _resolve_flow_path(path: str | None = None) -> str:
    return os.path.abspath(os.path.expanduser(str(path or get_flow_db_path())))


def _resolve_identity_path(path: str | None = None) -> str:
    return os.path.abspath(
        os.path.expanduser(str(path or identity_store.get_identity_db_path()))
    )


def _open_readonly(path: str) -> sqlite3.Connection | None:
    """只读打开已存在的 sqlite 库（绝不建库）；不存在 / 打不开 ⇒ ``None``.

    ``mode=ro`` 优先；WAL 边车缺失导致只读打不开时回退 ``mode=rw`` + ``query_only=ON``。
    """
    resolved = os.path.abspath(os.path.expanduser(str(path or "")))
    if not resolved or not os.path.isfile(resolved):
        return None
    for mode in ("ro", "rw"):
        try:
            conn = sqlite3.connect(f"file:{resolved}?mode={mode}", uri=True, timeout=5.0)
        except sqlite3.Error:
            continue
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only=ON")
        except sqlite3.Error:
            conn.close()
            return None
        return conn
    return None


def _open_write(path: str) -> sqlite3.Connection:
    """打开 flow.db 写连接（不做 DDL / 不建表）。调用方负责 BEGIN IMMEDIATE。"""
    conn = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _close_quietly(conn: sqlite3.Connection | None) -> None:
    guard.close_quietly(conn)


def _row_get(row: sqlite3.Row | dict[str, Any] | None, key: str, default: Any = "") -> Any:
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key] if key in row.keys() else default  # noqa: SIM118
    except Exception:  # noqa: BLE001 - 老库缺列按默认值处理
        return default


# ── 身份账本模型（只读）· Read-only identity ledger model ────────────────


def _load_model(conn: sqlite3.Connection | None) -> dict[str, Any]:
    """把身份账本读成内存模型（identities / active bindings / links）。"""
    identities: dict[str, dict[str, Any]] = {}
    bindings: dict[str, list[dict[str, Any]]] = {}
    links: list[dict[str, Any]] = []

    if conn is not None and guard.has_table(conn, "identities"):
        for row in conn.execute(
            "SELECT uid, kind, handle, display_name, status FROM identities ORDER BY uid"
        ):
            uid = str(_row_get(row, "uid", ""))
            if not uid:
                continue
            identities[uid] = {
                "uid": uid,
                "kind": str(_row_get(row, "kind", "")),
                "handle": str(_row_get(row, "handle", "") or ""),
                "display_name": str(_row_get(row, "display_name", "") or ""),
                "status": str(_row_get(row, "status", "")),
            }

    if conn is not None and guard.has_table(conn, "account_bindings"):
        for row in conn.execute(
            "SELECT channel, claim, external_id, uid, scope, label, revoked_at"
            " FROM account_bindings ORDER BY channel, claim, external_id"
        ):
            if str(_row_get(row, "revoked_at", "") or ""):
                continue
            uid = str(_row_get(row, "uid", ""))
            bindings.setdefault(uid, []).append(
                {
                    "channel": str(_row_get(row, "channel", "")),
                    "claim": str(_row_get(row, "claim", "")),
                    "external_id": str(_row_get(row, "external_id", "")),
                    "uid": uid,
                    "scope": str(_row_get(row, "scope", "") or ""),
                    "label": str(_row_get(row, "label", "") or ""),
                }
            )

    if conn is not None and guard.has_table(conn, "identity_links"):
        for row in conn.execute(
            "SELECT * FROM identity_links ORDER BY created_at, link_id"
        ):
            links.append(
                {
                    "link_id": str(_row_get(row, "link_id", "")),
                    "alias_uid": str(_row_get(row, "alias_uid", "")),
                    "canonical_uid": str(_row_get(row, "canonical_uid", "")),
                    "status": str(_row_get(row, "status", "active")),
                    "created_by": str(_row_get(row, "created_by", "")),
                    "operator_profile": str(_row_get(row, "operator_profile", "")),
                    "reason": str(_row_get(row, "reason", "")),
                    "created_at": str(_row_get(row, "created_at", "")),
                    "updated_at": str(_row_get(row, "updated_at", "")),
                    "revoked_at": str(_row_get(row, "revoked_at", "")),
                    "revoked_by": str(_row_get(row, "revoked_by", "")),
                    "revoked_reason": str(_row_get(row, "revoked_reason", "")),
                }
            )

    active_links = [link for link in links if link["status"] == "active"]
    active_by_alias: dict[str, list[dict[str, Any]]] = {}
    for link in active_links:
        active_by_alias.setdefault(link["alias_uid"], []).append(link)
    active_alias_uids = set(active_by_alias)
    revoked_alias_uids = {
        link["alias_uid"] for link in links if link["status"] == "revoked"
    }
    return {
        "identities": identities,
        "bindings": bindings,
        "links": links,
        "active_links": active_links,
        "active_links_by_alias": active_by_alias,
        "active_alias_uids": active_alias_uids,
        "revoked_alias_uids": revoked_alias_uids,
        "known_alias_uids": active_alias_uids | revoked_alias_uids,
    }


def _identity_brief(model: dict[str, Any], uid: str) -> dict[str, Any]:
    ident = model["identities"].get(uid)
    if ident is None:
        return {"exists": False, "kind": "", "status": "", "display_name": ""}
    return {
        "exists": True,
        "kind": ident["kind"],
        "status": ident["status"],
        "display_name": ident["display_name"],
    }


def _canonical_check(model: dict[str, Any], alias_uid: str, canonical_uid: str) -> tuple[bool, str]:
    """B 必须是 active human、不是 alias（无链）、且不同于 A（§7.2）。"""
    if not canonical_uid or canonical_uid == alias_uid:
        return False, "link_target_invalid"
    ident = model["identities"].get(canonical_uid)
    if ident is None:
        return False, "identity_missing"
    if ident["kind"] != "human":
        return False, "not_human"
    if ident["status"] != "active":
        return False, "not_active"
    if model["active_links_by_alias"].get(canonical_uid):
        return False, "link_chain"
    return True, ""


def _alias_check(model: dict[str, Any], alias_uid: str) -> tuple[bool, str]:
    ident = model["identities"].get(alias_uid)
    if ident is None:
        return False, "identity_missing"
    if ident["kind"] != "human":
        return False, "not_human"
    if ident["status"] != "active":
        return False, "not_active"
    return True, ""


# ── 清点 · Inventory (read-only) ───────────────────────────────────────


def _is_channel_key(value: Any) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    if text.startswith(("audit:", "system:", "agent:")):
        return False
    return not identity.is_uid(text)


def _load_approval_rows(conn: sqlite3.Connection | None) -> list[dict[str, Any]]:
    """读全部 ``action='project.create' AND status='approved'`` 审批行（只读）。"""
    if conn is None or not guard.has_table(conn, "approval_requests"):
        return []
    columns = guard.table_columns(conn, "approval_requests")
    wanted = [
        "id",
        "action",
        "target",
        "requester",
        "status",
        "decided_by",
        "decided_by_name",
        "context",
        "created_at",
        "resolved_at",
    ]
    if "decided_by_uid" in columns:
        wanted.append("decided_by_uid")
    select = ", ".join(wanted)
    try:
        rows = conn.execute(
            f"SELECT {select} FROM approval_requests"
            " WHERE action = 'project.create' AND status = 'approved'"
            " ORDER BY COALESCE(resolved_at, created_at) DESC, id DESC"
        ).fetchall()
    except sqlite3.Error:
        return []
    result: list[dict[str, Any]] = []
    for row in rows:
        context_raw = str(_row_get(row, "context", "") or "")
        context_name = ""
        context_key = ""
        try:
            parsed = json.loads(context_raw) if context_raw else {}
        except (TypeError, ValueError):
            parsed = {}
        if isinstance(parsed, dict):
            context_name = str(parsed.get("name") or "")
            context_key = str(parsed.get("project_key") or "")
        result.append(
            {
                "id": str(_row_get(row, "id", "")),
                "action": str(_row_get(row, "action", "")),
                "target": str(_row_get(row, "target", "")),
                "requester": str(_row_get(row, "requester", "")),
                "status": str(_row_get(row, "status", "")),
                "decided_by": str(_row_get(row, "decided_by", "")),
                "decided_by_name": str(_row_get(row, "decided_by_name", "")),
                "decided_by_uid": str(_row_get(row, "decided_by_uid", "") or ""),
                "context_name": context_name,
                "context_project_key": context_key,
                "created_at": str(_row_get(row, "created_at", "")),
                "resolved_at": str(_row_get(row, "resolved_at", "") or ""),
            }
        )
    return result


def _build_inventory(
    flow_conn: sqlite3.Connection | None,
    identity_conn: sqlite3.Connection | None,
    flow_path: str,
    identity_path: str,
    model: dict[str, Any],
) -> dict[str, Any]:
    """两库只读清点（§7.1）。绝不建库 / 建表 / ALTER。"""
    link_entries: list[dict[str, Any]] = []
    candidate_links: list[dict[str, Any]] = []
    for link in model["links"]:
        canon_ok, canon_detail = _canonical_check(
            model, link["alias_uid"], link["canonical_uid"]
        )
        entry = dict(link)
        entry["alias"] = _identity_brief(model, link["alias_uid"])
        entry["canonical"] = _identity_brief(model, link["canonical_uid"])
        entry["canonical_valid"] = canon_ok
        entry["canonical_detail"] = canon_detail
        link_entries.append(entry)
        if link["status"] == "active" and canon_ok:
            candidate_links.append(
                {
                    "link_id": link["link_id"],
                    "alias_uid": link["alias_uid"],
                    "canonical_uid": link["canonical_uid"],
                }
            )

    nameless: list[dict[str, Any]] = []
    named_candidates: list[dict[str, Any]] = []
    for uid, ident in model["identities"].items():
        if ident["kind"] != "human" or ident["status"] != "active":
            continue
        uid_bindings = model["bindings"].get(uid, [])
        brief = {
            "uid": uid,
            "display_name": ident["display_name"],
            "bindings": [dict(item) for item in uid_bindings],
        }
        if not ident["display_name"].strip():
            nameless.append(brief)
            continue
        has_login_binding = any(
            item["scope"] in _LINKIN_SCOPES and ":" in item["channel"]
            for item in uid_bindings
        )
        if has_login_binding:
            named_candidates.append(brief)

    approvals = _load_approval_rows(flow_conn)
    legacy_approval_rows = [
        {
            "id": row["id"],
            "target": row["target"],
            "decided_by": row["decided_by"],
            "decided_by_name": row["decided_by_name"],
            "decided_by_uid": row["decided_by_uid"],
            "context_name": row["context_name"],
            "context_project_key": row["context_project_key"],
            "created_at": row["created_at"],
            "resolved_at": row["resolved_at"],
        }
        for row in approvals
        if not row["decided_by_uid"] and _is_channel_key(row["decided_by"])
    ]

    known_aliases = sorted(model["known_alias_uids"])
    projects_total = 0
    projects_by_alias: list[dict[str, Any]] = []
    if flow_conn is not None and guard.has_table(flow_conn, "projects"):
        projects_total = int(
            (flow_conn.execute("SELECT COUNT(*) FROM projects").fetchone() or [0])[0]
        )
        if known_aliases:
            marks = ",".join("?" for _ in known_aliases)
            columns = guard.table_columns(flow_conn, "projects")
            key_expr = "project_key" if "project_key" in columns else "'' AS project_key"
            for row in flow_conn.execute(
                f"SELECT id, name, {key_expr}, created_by FROM projects"
                f" WHERE created_by IN ({marks}) ORDER BY id",
                tuple(known_aliases),
            ):
                projects_by_alias.append(
                    {
                        "id": str(_row_get(row, "id", "")),
                        "name": str(_row_get(row, "name", "")),
                        "project_key": str(_row_get(row, "project_key", "") or ""),
                        "created_by": str(_row_get(row, "created_by", "")),
                    }
                )

    members_active_total = 0
    members_active_by_role: dict[str, int] = {}
    alias_active_by_role: dict[str, int] = {}
    alias_active_rows: list[dict[str, Any]] = []
    if flow_conn is not None and guard.has_table(flow_conn, "project_members"):
        for row in flow_conn.execute(
            "SELECT project_id, uid, role FROM project_members"
            " WHERE revoked_at_ms IS NULL"
        ):
            role = str(_row_get(row, "role", ""))
            uid = str(_row_get(row, "uid", ""))
            members_active_total += 1
            members_active_by_role[role] = members_active_by_role.get(role, 0) + 1
            if uid in model["known_alias_uids"]:
                alias_active_by_role[role] = alias_active_by_role.get(role, 0) + 1
                alias_active_rows.append(
                    {
                        "project_id": str(_row_get(row, "project_id", "")),
                        "uid": uid,
                        "role": role,
                    }
                )

    pending_total = 0
    pending_on_alias: list[dict[str, Any]] = []
    if flow_conn is not None and guard.has_table(flow_conn, "pending_grants"):
        for row in flow_conn.execute(
            "SELECT id, project_id, subject_uid, target_role, state FROM pending_grants"
            " WHERE state = 'pending' ORDER BY id"
        ):
            pending_total += 1
            uid = str(_row_get(row, "subject_uid", ""))
            if uid in model["known_alias_uids"]:
                pending_on_alias.append(
                    {
                        "id": str(_row_get(row, "id", "")),
                        "project_id": str(_row_get(row, "project_id", "")),
                        "subject_uid": uid,
                        "target_role": str(_row_get(row, "target_role", "")),
                    }
                )

    domain_event_alias_count = 0
    if flow_conn is not None and guard.has_table(flow_conn, "domain_events") and known_aliases:
        marks = ",".join("?" for _ in known_aliases)
        domain_event_alias_count = int(
            (
                flow_conn.execute(
                    f"SELECT COUNT(*) FROM domain_events WHERE actor_uid IN ({marks})",
                    tuple(known_aliases),
                ).fetchone()
                or [0]
            )[0]
        )

    agent_ownership_alias_rows: list[dict[str, Any]] = []
    if (
        identity_conn is not None
        and guard.has_table(identity_conn, "agent_ownership")
        and known_aliases
    ):
        marks = ",".join("?" for _ in known_aliases)
        for row in identity_conn.execute(
            "SELECT agent_uid, owner_uid, status FROM agent_ownership"
            f" WHERE owner_uid IN ({marks}) ORDER BY agent_uid",
            tuple(known_aliases),
        ):
            agent_ownership_alias_rows.append(
                {
                    "agent_uid": str(_row_get(row, "agent_uid", "")),
                    "owner_uid": str(_row_get(row, "owner_uid", "")),
                    "status": str(_row_get(row, "status", "")),
                }
            )

    return {
        "flow_db": flow_path,
        "identity_db": identity_path,
        "flow_db_exists": bool(flow_path and os.path.isfile(flow_path)),
        "identity_db_exists": bool(identity_path and os.path.isfile(identity_path)),
        "identity_links": link_entries,
        "candidate_links": candidate_links,
        "suspicious_identities": {
            "nameless_active_humans": nameless,
            "named_login_candidates": named_candidates,
        },
        "approval_rows": legacy_approval_rows,
        "projects": {"total": projects_total, "created_by_alias": projects_by_alias},
        "project_members": {
            "active_total": members_active_total,
            "active_by_role": members_active_by_role,
            "alias_active_by_role": alias_active_by_role,
            "alias_active_rows": alias_active_rows,
        },
        "pending_grants": {
            "pending_total": pending_total,
            "pending_on_alias": pending_on_alias,
        },
        "domain_events": {"actor_alias_count": domain_event_alias_count},
        "agent_ownership": {"owner_alias_rows": agent_ownership_alias_rows},
    }


def inventory(
    flow_db_path: str | None = None,
    identity_db_path: str | None = None,
) -> dict[str, Any]:
    """只读清点（公开入口；绝不建库 / 建表）。"""
    flow_path = _resolve_flow_path(flow_db_path)
    identity_path = _resolve_identity_path(identity_db_path)
    flow_conn = _open_readonly(flow_path)
    identity_conn = _open_readonly(identity_path)
    try:
        model = _load_model(identity_conn)
        return _build_inventory(flow_conn, identity_conn, flow_path, identity_path, model)
    finally:
        _close_quietly(flow_conn)
        _close_quietly(identity_conn)


# ── 评估（只读）· Read-only candidate evaluation ────────────────────────


def _projects_created_by(conn: sqlite3.Connection | None, uid: str) -> list[dict[str, str]]:
    if conn is None or not guard.has_table(conn, "projects"):
        return []
    columns = guard.table_columns(conn, "projects")
    key_expr = "project_key" if "project_key" in columns else "'' AS project_key"
    try:
        rows = conn.execute(
            f"SELECT id, name, {key_expr}, created_by FROM projects"
            " WHERE created_by = ? ORDER BY id",
            (uid,),
        ).fetchall()
    except sqlite3.Error:
        return []
    return [
        {
            "id": str(_row_get(row, "id", "")),
            "name": str(_row_get(row, "name", "")),
            "project_key": str(_row_get(row, "project_key", "") or ""),
            "created_by": str(_row_get(row, "created_by", "")),
        }
        for row in rows
    ]


def _active_member(
    conn: sqlite3.Connection | None, project_id: str, uid: str
) -> dict[str, Any] | None:
    if conn is None or not guard.has_table(conn, "project_members"):
        return None
    row = conn.execute(
        "SELECT id, project_id, uid, role, granted_by, granted_at_ms"
        " FROM project_members WHERE project_id = ? AND uid = ?"
        " AND revoked_at_ms IS NULL",
        (project_id, uid),
    ).fetchone()
    if row is None:
        return None
    return {
        "id": int(_row_get(row, "id", 0)),
        "project_id": str(_row_get(row, "project_id", "")),
        "uid": str(_row_get(row, "uid", "")),
        "role": str(_row_get(row, "role", "")),
        "granted_by": str(_row_get(row, "granted_by", "")),
        "granted_at_ms": int(_row_get(row, "granted_at_ms", 0)),
    }


def _has_pending_grant(
    conn: sqlite3.Connection | None, project_id: str, alias_uid: str
) -> bool:
    if conn is None or not guard.has_table(conn, "pending_grants"):
        return False
    row = conn.execute(
        "SELECT 1 FROM pending_grants WHERE project_id = ? AND subject_uid = ?"
        " AND state = 'pending' LIMIT 1",
        (project_id, alias_uid),
    ).fetchone()
    return row is not None


def _active_owner_uids(conn: sqlite3.Connection | None, project_id: str) -> list[str]:
    if conn is None or not guard.has_table(conn, "project_members"):
        return []
    rows = conn.execute(
        "SELECT uid FROM project_members WHERE project_id = ? AND role = 'owner'"
        " AND revoked_at_ms IS NULL ORDER BY uid",
        (project_id,),
    ).fetchall()
    return [str(_row_get(row, "uid", "")) for row in rows if _row_get(row, "uid", "")]


def _snapshot(
    conn: sqlite3.Connection | None, project_id: str, alias_uid: str, canonical_uid: str
) -> dict[str, Any]:
    """项目归属快照（写进报告 / 事件 payload 的 before / after）。"""
    created_by = ""
    if conn is not None and guard.has_table(conn, "projects"):
        row = conn.execute("SELECT created_by FROM projects WHERE id = ?", (project_id,)).fetchone()
        if row is not None:
            created_by = str(_row_get(row, "created_by", ""))
    members: list[dict[str, str]] = []
    if conn is not None and guard.has_table(conn, "project_members"):
        for row in conn.execute(
            "SELECT uid, role FROM project_members"
            " WHERE project_id = ? AND revoked_at_ms IS NULL ORDER BY uid",
            (project_id,),
        ):
            members.append(
                {"uid": str(_row_get(row, "uid", "")), "role": str(_row_get(row, "role", ""))}
            )
    alias_role = next((m["role"] for m in members if m["uid"] == alias_uid), "")
    canonical_role = next((m["role"] for m in members if m["uid"] == canonical_uid), "")
    return {
        "created_by": created_by,
        "active_members": members,
        "alias_role": alias_role,
        "canonical_role": canonical_role,
    }


def _predict_after(
    before: dict[str, Any], action: str, alias_uid: str, canonical_uid: str
) -> dict[str, Any]:
    """dry-run 预览的 after 预测（仅用于 would_apply 展示）。"""
    members = [
        dict(item) for item in before["active_members"] if item["uid"] != alias_uid
    ]
    if action == "rename":
        members.append({"uid": canonical_uid, "role": before["alias_role"] or "owner"})
    else:
        for item in members:
            if item["uid"] == canonical_uid:
                item["role"] = "owner"
    members.sort(key=lambda item: item["uid"])
    canonical_role = next(
        (m["role"] for m in members if m["uid"] == canonical_uid), ""
    )
    return {
        "created_by": canonical_uid,
        "active_members": members,
        "alias_role": "",
        "canonical_role": canonical_role,
    }


def _match_approval(
    project: dict[str, str], approvals: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """按 context 的名字 / 项目键（或 target 文案）核对 project.create 审批行。"""
    name = str(project.get("name") or "")
    project_key = str(project.get("project_key") or "")
    for row in approvals:
        if row.get("target") == f"Project {name}":
            return row
        if name and row.get("context_name") == name:
            return row
        if project_key and row.get("context_project_key") == project_key:
            return row
    return None


def _evaluate(
    flow_conn: sqlite3.Connection | None,
    model: dict[str, Any],
    alias_filter: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """评估全部 active links / revoked-only aliases，返回 ``(planned, skipped, ambiguous, warnings)``."""
    planned: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    ambiguous: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    approvals = _load_approval_rows(flow_conn)

    def _skip(base: dict[str, Any], reason: str, detail: str = "") -> None:
        entry = dict(base)
        entry["reason"] = reason
        entry["detail"] = detail
        skipped.append(entry)
        if reason in AMBIGUITY_REASONS:
            ambiguous.append(entry)

    active_links = sorted(
        model["active_links"], key=lambda item: (item["alias_uid"], item["link_id"])
    )
    if alias_filter:
        active_links = [l for l in active_links if l["alias_uid"] == alias_filter]

    for link in active_links:
        alias_uid = link["alias_uid"]
        canonical_uid = link["canonical_uid"]
        link_id = link["link_id"]
        alias_ok, alias_detail = _alias_check(model, alias_uid)
        canon_ok, canon_detail = _canonical_check(model, alias_uid, canonical_uid)
        for project in _projects_created_by(flow_conn, alias_uid):
            base: dict[str, Any] = {
                "project_id": project["id"],
                "project_name": project["name"],
                "alias_uid": alias_uid,
                "canonical_uid": canonical_uid,
                "link_id": link_id,
            }
            owner_row = _active_member(flow_conn, project["id"], alias_uid)
            if owner_row is None or owner_row["role"] != "owner":
                _skip(
                    base,
                    REASON_NOT_APPROVAL_MINTED,
                    "created_by=alias but no active owner row for alias",
                )
                continue
            if not alias_ok:
                _skip(base, REASON_ALIAS_NOT_ACTIVE_HUMAN, alias_detail)
                continue
            if not canon_ok:
                _skip(base, REASON_CANONICAL_NOT_ACTIVE_HUMAN, canon_detail)
                continue
            if _has_pending_grant(flow_conn, project["id"], alias_uid):
                _skip(
                    base,
                    REASON_PENDING_GRANT_ON_ALIAS,
                    "pending_grants points to alias in this project",
                )
                continue
            owner_uids = _active_owner_uids(flow_conn, project["id"])
            alias_owners = sorted(
                {uid for uid in owner_uids if uid in model["known_alias_uids"]}
            )
            if len(alias_owners) > 1:
                _skip(
                    base,
                    REASON_MULTIPLE_OWNER_ALIASES,
                    f"active owner alias uids={alias_owners}",
                )
                continue
            canonical_member = _active_member(flow_conn, project["id"], canonical_uid)
            action = "merge" if canonical_member is not None else "rename"
            approval = _match_approval(project, approvals)
            warnings_for_item: list[str] = []
            if approval is None:
                warnings_for_item.append(REASON_APPROVAL_UNMATCHED)
                warning_entry = dict(base)
                warning_entry["reason"] = REASON_APPROVAL_UNMATCHED
                warning_entry["detail"] = (
                    "no project.create approved row matched by context name/key"
                )
                warnings.append(warning_entry)
            before = _snapshot(flow_conn, project["id"], alias_uid, canonical_uid)
            planned.append(
                {
                    **base,
                    "action": action,
                    "approval_id": approval["id"] if approval else "",
                    "warnings": warnings_for_item,
                    "before": before,
                    "after": _predict_after(before, action, alias_uid, canonical_uid),
                }
            )

    # 只有 revoked 链接的 alias ⇒ 不修，只报告（§7.5 link_revoked）
    revoked_only = sorted(
        model["revoked_alias_uids"] - model["active_alias_uids"]
    )
    if alias_filter:
        revoked_only = [uid for uid in revoked_only if uid == alias_filter]
    for alias_uid in revoked_only:
        link = next(
            (
                item
                for item in reversed(model["links"])
                if item["alias_uid"] == alias_uid and item["status"] == "revoked"
            ),
            None,
        )
        if link is None:
            continue
        for project in _projects_created_by(flow_conn, alias_uid):
            owner_row = _active_member(flow_conn, project["id"], alias_uid)
            if owner_row is None or owner_row["role"] != "owner":
                continue
            base = {
                "project_id": project["id"],
                "project_name": project["name"],
                "alias_uid": alias_uid,
                "canonical_uid": link["canonical_uid"],
                "link_id": link["link_id"],
            }
            _skip(
                base,
                REASON_LINK_REVOKED,
                "only revoked identity link(s) exist for this alias — not repaired",
            )

    return planned, skipped, ambiguous, warnings


# ── 备份 · Forced SQLite Backup API snapshot ────────────────────────────


def _backup_sqlite_file(src_path: str, dst_path: str) -> None:
    if not os.path.isfile(src_path):
        raise RepairError(
            CODE_BACKUP_FAILED,
            f"source database missing for backup: {src_path}",
            EXIT_FAILED,
        )
    src = _open_readonly(src_path)
    if src is None:
        raise RepairError(
            CODE_BACKUP_FAILED, f"cannot open source database: {src_path}", EXIT_FAILED
        )
    dst: sqlite3.Connection | None = None
    try:
        dst = sqlite3.connect(dst_path)
        src.backup(dst)
        dst.commit()
        check = dst.execute("PRAGMA quick_check").fetchone()
        if check is None or str(check[0]).lower() != "ok":
            raise sqlite3.DatabaseError(f"backup quick_check failed: {check!r}")
    except RepairError:
        raise
    except Exception as exc:
        raise RepairError(
            CODE_BACKUP_FAILED, f"backup failed for {src_path}: {exc}", EXIT_FAILED
        ) from exc
    finally:
        _close_quietly(src)
        _close_quietly(dst)


def _create_backup(
    flow_path: str,
    identity_path: str,
    *,
    backup_root: str | None = None,
    now: datetime | None = None,
) -> str:
    """强制备份 flow.db / identity.db 到 ``$SHEPHERD_HOME/backups/repair-approval-identity-<UTC>/``.

    备份失败 ⇒ 抛 ``RepairError(backup_failed)``（调用方尚未写任何一字节）。
    """
    root = backup_root or os.path.join(get_shepherd_home(), "backups")
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    base = os.path.join(root, f"{_BACKUP_PREFIX}{stamp}")
    target = base
    suffix = 1
    try:
        os.makedirs(root, exist_ok=True)
    except OSError as exc:
        raise RepairError(
            CODE_BACKUP_FAILED, f"cannot create backup root {root}: {exc}", EXIT_FAILED
        ) from exc
    while True:
        try:
            os.makedirs(target, exist_ok=False)
            break
        except FileExistsError:
            suffix += 1
            target = f"{base}-{suffix}"
        except OSError as exc:
            raise RepairError(
                CODE_BACKUP_FAILED, f"cannot create backup dir {target}: {exc}", EXIT_FAILED
            ) from exc
    try:
        _backup_sqlite_file(flow_path, os.path.join(target, "flow.db"))
        _backup_sqlite_file(identity_path, os.path.join(target, "identity.db"))
    except RepairError:
        shutil.rmtree(target, ignore_errors=True)
        raise
    return target


# ── 落地（单事务）· Apply inside one BEGIN IMMEDIATE transaction ────────


def _apply_plan(
    conn: sqlite3.Connection,
    planned: list[dict[str, Any]],
    *,
    operator_uid: str,
    reason: str,
    now_ms: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """在已开启的事务里执行 plan；每项目一个 savepoint，护栏失败转 skip。"""
    applied: list[dict[str, Any]] = []
    guard_skips: list[dict[str, Any]] = []

    for item in planned:
        project_id = item["project_id"]
        alias_uid = item["alias_uid"]
        canonical_uid = item["canonical_uid"]
        action = item["action"]
        conn.execute("SAVEPOINT repair_project")
        try:
            before = _snapshot(conn, project_id, alias_uid, canonical_uid)
            if action == "rename":
                if _active_member(conn, project_id, canonical_uid) is not None:
                    raise _OwnerGuardError("canonical became an active member before rename")
                cur = conn.execute(
                    "UPDATE project_members SET uid = ?"
                    " WHERE project_id = ? AND uid = ? AND revoked_at_ms IS NULL",
                    (canonical_uid, project_id, alias_uid),
                )
                if cur.rowcount != 1:
                    raise _OwnerGuardError(
                        f"rename expected 1 active alias member row, updated {cur.rowcount}"
                    )
            else:
                canonical_row = _active_member(conn, project_id, canonical_uid)
                if canonical_row is None:
                    raise _OwnerGuardError("canonical is no longer an active member")
                if canonical_row["role"] != "owner":
                    cur = conn.execute(
                        "UPDATE project_members SET role = 'owner', granted_by = ?,"
                        " granted_at_ms = ? WHERE id = ? AND revoked_at_ms IS NULL",
                        (operator_uid, now_ms, canonical_row["id"]),
                    )
                    if cur.rowcount != 1:
                        raise _OwnerGuardError("promote canonical to owner failed")
                    event_id = flow_events.append(
                        flow_events.DomainEvent(
                            action=ACTION_MEMBER_ROLE_CHANGED,
                            resource_type="project",
                            resource_id=project_id,
                            actor_uid=operator_uid,
                            project_id=project_id,
                            payload={
                                "subject_uid": canonical_uid,
                                "uid": canonical_uid,
                                "from_role": canonical_row["role"],
                                "to_role": "owner",
                                "granted_by": operator_uid,
                            },
                            occurred_at_ms=now_ms,
                        ),
                        conn=conn,
                    )
                    if event_id is None:
                        raise _EventWriteError("member.role_changed event not written")
                cur = conn.execute(
                    "UPDATE project_members SET revoked_at_ms = ?, revoked_by = ?"
                    " WHERE project_id = ? AND uid = ? AND revoked_at_ms IS NULL",
                    (now_ms, f"repair:{operator_uid}", project_id, alias_uid),
                )
                if cur.rowcount != 1:
                    raise _OwnerGuardError(
                        f"merge expected 1 active alias member row to revoke, updated {cur.rowcount}"
                    )
            owners = _active_owner_uids(conn, project_id)
            if not owners or canonical_uid not in owners:
                raise _OwnerGuardError("owner guard: canonical is not an active owner")
            cur = conn.execute(
                "UPDATE projects SET created_by = ? WHERE id = ? AND created_by = ?",
                (canonical_uid, project_id, alias_uid),
            )
            if cur.rowcount != 1:
                raise _OwnerGuardError(
                    f"created_by CAS failed (updated {cur.rowcount})"
                )
            after = _snapshot(conn, project_id, alias_uid, canonical_uid)
            payload = {
                "alias_uid": alias_uid,
                "canonical_uid": canonical_uid,
                "link_id": item["link_id"],
                "before": before,
                "after": after,
                "action": action,
                "approval_id": item.get("approval_id", ""),
                "reason": reason,
            }
            event_id = flow_events.append(
                flow_events.DomainEvent(
                    action=ACTION_OWNERSHIP_REPAIRED,
                    resource_type="project",
                    resource_id=project_id,
                    actor_uid=operator_uid,
                    project_id=project_id,
                    payload=payload,
                    occurred_at_ms=now_ms,
                ),
                conn=conn,
            )
            if event_id is None:
                raise _EventWriteError("ownership.decider_repaired event not written")
            conn.execute("RELEASE SAVEPOINT repair_project")
            applied.append(
                {
                    "project_id": project_id,
                    "project_name": item["project_name"],
                    "alias_uid": alias_uid,
                    "canonical_uid": canonical_uid,
                    "link_id": item["link_id"],
                    "action": action,
                    "approval_id": item.get("approval_id", ""),
                    "warnings": list(item.get("warnings") or []),
                    "before": before,
                    "after": after,
                    "event_id": event_id,
                }
            )
        except _OwnerGuardError as exc:
            conn.execute("ROLLBACK TO SAVEPOINT repair_project")
            conn.execute("RELEASE SAVEPOINT repair_project")
            guard_skips.append(
                {
                    "project_id": project_id,
                    "project_name": item["project_name"],
                    "alias_uid": alias_uid,
                    "canonical_uid": canonical_uid,
                    "link_id": item["link_id"],
                    "reason": REASON_OWNER_GUARD,
                    "detail": str(exc),
                }
            )
        except _EventWriteError:
            raise
        except sqlite3.Error as exc:
            raise _EventWriteError(f"repair write failed for {project_id}: {exc}") from exc
    return applied, guard_skips


# ── 参数 / 操作者校验 ───────────────────────────────────────────────────


def _normalize_alias_filter(alias_uid: str) -> str:
    text = str(alias_uid or "").strip()
    if not text:
        return ""
    try:
        return identity.normalize_uid(text)
    except identity.IdentityError as exc:
        raise RepairError(CODE_INVALID_ALIAS, str(exc), EXIT_REFUSED) from exc


def _validate_operator(operator: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(operator, dict):
        raise RepairError(
            CODE_OPERATOR_REQUIRED, "operator proof required for --apply", EXIT_OPERATOR
        )
    raw_uid = str(operator.get("operator_uid") or "").strip()
    if not raw_uid:
        raise RepairError(
            CODE_OPERATOR_REQUIRED, "operator canonical uid missing", EXIT_OPERATOR
        )
    try:
        uid = identity.normalize_uid(raw_uid)
    except identity.IdentityError as exc:
        raise RepairError(CODE_OPERATOR_REQUIRED, str(exc), EXIT_OPERATOR) from exc
    if not operator.get("operator_proven"):
        raise RepairError(
            CODE_OPERATOR_REQUIRED, "operator is not a proven platform-admin", EXIT_OPERATOR
        )
    return {
        "operator_uid": uid,
        "operator_profile": str(operator.get("operator_profile") or ""),
        "operator_proven": True,
        "operator_proof": str(operator.get("operator_proof") or ""),
    }


def _build_report(
    *,
    mode: str,
    reason: str,
    operator: dict[str, Any] | None,
    inventory_data: dict[str, Any],
    applied: list[dict[str, Any]],
    would_apply: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    backup_dir: str,
) -> dict[str, Any]:
    ambiguous = [item for item in skipped if item.get("reason") in AMBIGUITY_REASONS]
    effective = applied if mode == "apply" else would_apply
    link_rows = inventory_data.get("identity_links") or []
    counts = {
        "links_total": len(link_rows),
        "active_links": sum(1 for item in link_rows if item.get("status") == "active"),
        "candidate_links": len(inventory_data.get("candidate_links") or []),
        "projects_total": int((inventory_data.get("projects") or {}).get("total", 0)),
        "members_active": int(
            (inventory_data.get("project_members") or {}).get("active_total", 0)
        ),
        "pending_grants_pending": int(
            (inventory_data.get("pending_grants") or {}).get("pending_total", 0)
        ),
        "planned": len(effective),
        "applied": len(applied),
        "would_apply": len(would_apply),
        "skipped": len(skipped),
        "ambiguous": len(ambiguous),
        "warnings": len(warnings),
        "renamed": sum(1 for item in effective if item.get("action") == "rename"),
        "merged": sum(1 for item in effective if item.get("action") == "merge"),
    }
    return {
        "ok": True,
        "mode": mode,
        "dry_run": mode != "apply",
        "reason": reason,
        "operator": operator,
        "applied": applied,
        "would_apply": would_apply,
        "skipped": skipped,
        "ambiguous": ambiguous,
        "warnings": warnings,
        "counts": counts,
        "backup_dir": backup_dir,
        "inventory": inventory_data,
    }


def _write_report(backup_dir: str, report: dict[str, Any]) -> None:
    path = os.path.join(backup_dir, "report.json")
    try:
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except OSError as exc:
        raise RepairError(
            CODE_REPORT_FAILED, f"cannot write {path}: {exc}", EXIT_FAILED
        ) from exc


# ── 公开入口 · Public entry ─────────────────────────────────────────────


def repair_approval_ownership(
    *,
    alias_uid: str = "",
    apply: bool = False,
    reason: str = "",
    operator: dict[str, Any] | None = None,
    flow_db_path: str | None = None,
    identity_db_path: str | None = None,
    backup_root: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """清点并修复旧审批归属（§7.2–§7.4）。

    - 默认 dry-run：只读、零写入、零建库；返回 ``would_apply`` 预览。
    - ``apply=True``：需非空 ``reason`` 与已证明操作者；先强制备份，再单事务写入。
    """
    flow_path = _resolve_flow_path(flow_db_path)
    identity_path = _resolve_identity_path(identity_db_path)
    alias_filter = _normalize_alias_filter(alias_uid)
    reason_text = str(reason or "").strip()

    if apply:
        if not reason_text:
            raise RepairError(
                CODE_REASON_REQUIRED, "--reason is required with --apply", EXIT_REFUSED
            )
        operator_info = _validate_operator(operator)
    else:
        operator_info = None

    if not apply:
        flow_conn = _open_readonly(flow_path)
        identity_conn = _open_readonly(identity_path)
        try:
            model = _load_model(identity_conn)
            inventory_data = _build_inventory(
                flow_conn, identity_conn, flow_path, identity_path, model
            )
            planned, skipped, _ambiguous, warnings = _evaluate(
                flow_conn, model, alias_filter
            )
            return _build_report(
                mode="dry-run",
                reason="",
                operator=None,
                inventory_data=inventory_data,
                applied=[],
                would_apply=planned,
                skipped=skipped,
                warnings=warnings,
                backup_dir="",
            )
        finally:
            _close_quietly(flow_conn)
            _close_quietly(identity_conn)

    backup_dir = _create_backup(flow_path, identity_path, backup_root=backup_root, now=now)
    now_ms = guard.now_ms()
    conn: sqlite3.Connection | None = None
    identity_conn = None
    applied: list[dict[str, Any]] = []
    guard_skips: list[dict[str, Any]] = []
    try:
        conn = _open_write(flow_path)
        conn.execute("BEGIN IMMEDIATE")
        identity_conn = _open_readonly(identity_path)
        model = _load_model(identity_conn)
        inventory_data = _build_inventory(conn, identity_conn, flow_path, identity_path, model)
        planned, skipped, _ambiguous, warnings = _evaluate(conn, model, alias_filter)
        assert isinstance(operator_info, dict)
        applied, guard_skips = _apply_plan(
            conn,
            planned,
            operator_uid=operator_info["operator_uid"],
            reason=reason_text,
            now_ms=now_ms,
        )
        conn.execute("COMMIT")
    except RepairError:
        if conn is not None:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    except _EventWriteError as exc:
        if conn is not None:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise RepairError(CODE_TRANSACTION_FAILED, str(exc), EXIT_FAILED) from exc
    except Exception as exc:
        if conn is not None:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise RepairError(CODE_TRANSACTION_FAILED, str(exc), EXIT_FAILED) from exc
    finally:
        _close_quietly(identity_conn)
        _close_quietly(conn)

    report = _build_report(
        mode="apply",
        reason=reason_text,
        operator=operator_info,
        inventory_data=inventory_data,
        applied=applied,
        would_apply=[],
        skipped=skipped + guard_skips,
        warnings=warnings,
        backup_dir=backup_dir,
    )
    _write_report(backup_dir, report)
    return report


__all__ = [
    "ACTION_MEMBER_ROLE_CHANGED",
    "ACTION_OWNERSHIP_REPAIRED",
    "AMBIGUITY_REASONS",
    "RepairError",
    "inventory",
    "repair_approval_ownership",
]
