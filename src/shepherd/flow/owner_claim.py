"""无活跃人类 owner 时的 break-glass 项目 owner 任命（#130）。

这是一个**本地受证明的管理动作**（``shepherd project owner claim``）—— 不是常设
权限，也不是平台管理员的审批豁免：

- **入口只在进程内**：操作者由 :func:`shepherd.profile_cli.operator.resolve_operator`
  证明（``profile.yaml`` 的 ``role: platform-admin`` + ``/proc/self/cgroup`` 单元
  证明）。**不新增 HTTP 端点** —— HTTP 凭据证明不了调用进程的 unit。
  ``--by`` 这类「用户自述身份」参数**不存在**：``granted_by`` 只取证明出来的 uid。
- **只在无活跃人类 owner 时可用**：判据复用
  :func:`shepherd.approval.project_actions.active_human_owner_uids`。只要项目里存在
  任一活跃人类 owner，入口即拒（``409 active_human_owner_exists``）—— 任命完成后
  该人类 owner 立即生效，这条入口自然关闭，不产生常设旁路。
- **目标必须是 active human**：没有账本账号 / 停用 / 智能体一律拒
  （``target_not_active_human``）。平台管理员是智能体时只能指定**另一个** active
  human（不能自设）；只有「已证明的平台管理员本身映射到同一 active human 账号」时
  才允许 ``--to`` 自己（``self_claim_forbidden`` 否则）。操作者身份映射不确定
  （``ambiguous`` / ``failed`` / 无权威映射）⇒ **fail closed**。
- **单事务**：BEGIN IMMEDIATE → 校验 → 受守卫写入 ``project_members``（复用
  :func:`shepherd.flow.authz._guarded_upsert_membership`，成为/提升为 owner，不撤销
  现有 agent owner）→ 写成员变更事件 + **专用审计事件**
  ``owner.breakglass_claimed``（operator profile/uid、unit 证明、target、reason、
  无活跃人类 owner 的证据、时间）。审计事件写不进去 ⇒ 整笔回滚，不留无痕任命。
- **零 schema 变更**：复用 ``project_members`` 与 ``domain_events``，不新增表/迁移
  （``066`` 保留给 #419）。不改 ``ROLE_ORDER``，不改普通 owner 授予规则。

设计边界：``docs/design/access-and-membership.md``（§一 break-glass owner claim）。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import authz, subjects
from shepherd.flow import events as flow_events

# ── 稳定错误码 · Stable error codes ──────────────────────────────────────

CODE_INVALID_ARGUMENT = "invalid_argument"
CODE_REASON_REQUIRED = "reason_required"
CODE_PLATFORM_ADMIN_REQUIRED = "platform_admin_required"
CODE_OPERATOR_IDENTITY_UNRESOLVED = "operator_identity_unresolved"
CODE_PROJECT_NOT_FOUND = "project_not_found"
CODE_ACTIVE_HUMAN_OWNER_EXISTS = "active_human_owner_exists"
CODE_TARGET_NOT_ACTIVE_HUMAN = "target_not_active_human"
CODE_SELF_CLAIM_FORBIDDEN = "self_claim_forbidden"
CODE_AUDIT_EVENT_UNAVAILABLE = "audit_event_unavailable"
CODE_MEMBERS_UNAVAILABLE = "project_members_unavailable"

#: 专用审计事件动作名 · Dedicated audit event action（**不是** member.granted）
EVENT_OWNER_BREAKGLASS_CLAIMED = "owner.breakglass_claimed"

#: 成员变更事件上的来源标签 · Source tag on the membership event
SOURCE_BREAKGLASS_CLAIM = "owner_breakglass_claim"

#: 允许进入本动作的操作者档位 · Only a proven platform-admin may claim
OPERATOR_KIND_ADMIN = "admin"
ROLE_PLATFORM_ADMIN = "platform-admin"

#: 退出码 · CLI exit codes（与 profile_cli.operator 同语义）
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = 2
EXIT_IDENTITY_UNKNOWN = 3


class OwnerClaimError(Exception):
    """break-glass owner 任命的稳定拒绝 / 失败（``code`` 直接进 CLI 报文）。"""

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        http_status: int = 409,
        details: dict[str, Any] | None = None,
        exit_code: int = EXIT_REFUSED,
    ) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.http_status = int(http_status)
        self.details = dict(details or {})
        self.exit_code = int(exit_code)


@dataclass(frozen=True)
class ClaimResult:
    """一次成功的 break-glass 任命 · Outcome of one claim."""

    project_id: str
    target_uid: str
    previous_role: str
    operator_profile: str
    operator_uid: str
    operator_unit: str
    event_id: int
    claimed_at_ms: int


def _text(value: Any) -> str:
    return str(value or "").strip()


def _account_is_active_human(account: subjects.Account | None) -> bool:
    if account is None:
        return False
    return (
        _text(account.kind).lower() == "human"
        and bool(account.status_known)
        and bool(account.active)
    )


def _project_exists(conn: sqlite3.Connection, project_id: str) -> bool:
    if not guard.has_table(conn, "projects"):
        return False
    try:
        row = conn.execute(
            "SELECT 1 FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


def _require_proven_admin(operator: Any) -> None:
    """操作者必须是**被证明**的 platform-admin（不是只看 role 字段）。"""
    kind = _text(getattr(operator, "kind", ""))
    proven = bool(getattr(operator, "proven", False))
    role = _text(getattr(operator, "role", ""))
    if kind != OPERATOR_KIND_ADMIN or not proven or role != ROLE_PLATFORM_ADMIN:
        detail = _text(getattr(operator, "detail", ""))
        raise OwnerClaimError(
            CODE_PLATFORM_ADMIN_REQUIRED,
            "break-glass owner claim 只接受已被证明的 platform-admin 操作者"
            + (f"（{detail}）" if detail else ""),
            http_status=403,
            exit_code=EXIT_REFUSED,
        )


def _resolve_operator_identity(
    conn: sqlite3.Connection, profile: str
) -> tuple[str, subjects.Account]:
    """操作者 profile → canonical uid → 账号事实（不确定 ⇒ fail closed）。"""
    resolution = subjects.resolve_identity(str(profile or ""), conn=conn)
    if not resolution.ok or not resolution.uid:
        raise OwnerClaimError(
            CODE_OPERATOR_IDENTITY_UNRESOLVED,
            "操作者身份映射不确定（fail closed）："
            f"profile={profile!r} status={resolution.status} via={resolution.via} "
            f"{resolution.detail}".strip(),
            http_status=403,
            exit_code=EXIT_IDENTITY_UNKNOWN,
            details={"resolution_status": resolution.status, "via": resolution.via},
        )
    account = subjects.resolve_account(resolution.uid, conn=conn)
    if account is None or not account.status_known:
        raise OwnerClaimError(
            CODE_OPERATOR_IDENTITY_UNRESOLVED,
            "操作者身份映射不确定（fail closed）："
            f"profile={profile!r} → uid={resolution.uid} 在账号账本里查不到状态"
            f"（via={resolution.via}）",
            http_status=403,
            exit_code=EXIT_IDENTITY_UNKNOWN,
            details={"resolution_status": resolution.status, "via": resolution.via},
        )
    return resolution.uid, account


def claim_owner_breakglass(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    target_uid: str,
    reason: str,
    operator: Any,
    now_ms: int | None = None,
) -> ClaimResult:
    """无活跃人类 owner 时的 break-glass owner 任命（单事务）。

    校验顺序：操作者档位 → 操作者身份映射 → 项目存在 → 无活跃人类 owner →
    目标解析（active human）→ 自设例外判定 → 受守卫写入 + 成员事件 + 专用审计
    事件 → COMMIT。任一步失败都回滚，不留半笔变更。
    """
    pid = _text(project_id)
    target_raw = _text(target_uid)
    why = _text(reason)

    # ① 参数与操作者档位（廉价拒绝先做，不碰库）
    if not pid or not target_raw:
        raise OwnerClaimError(
            CODE_INVALID_ARGUMENT,
            "project_id 与 target 必填",
            http_status=400,
            exit_code=EXIT_REFUSED,
        )
    if not why:
        raise OwnerClaimError(
            CODE_REASON_REQUIRED,
            "break-glass owner claim 必须给出非空 --reason（会写进专用审计事件）",
            http_status=400,
            exit_code=EXIT_REFUSED,
        )
    _require_proven_admin(operator)
    operator_profile = _text(getattr(operator, "profile", ""))
    operator_unit = _text(getattr(operator, "unit", ""))
    operator_detail = _text(getattr(operator, "detail", ""))

    if conn is None or not guard.has_table(conn, "project_members"):
        raise OwnerClaimError(
            CODE_MEMBERS_UNAVAILABLE,
            "project_members 表不存在（写路径不静默）",
            http_status=503,
            exit_code=EXIT_FAILED,
        )

    started = not conn.in_transaction
    if started:
        conn.execute("BEGIN IMMEDIATE")
    try:
        # ② 操作者身份映射（profile → uid → 账号事实）—— 不确定就 fail closed
        operator_uid, operator_account = _resolve_operator_identity(
            conn, operator_profile
        )
        operator_is_active_human = _account_is_active_human(operator_account)

        # ③ 项目存在
        if not _project_exists(conn, pid):
            raise OwnerClaimError(
                CODE_PROJECT_NOT_FOUND,
                f"项目不存在: {pid}",
                http_status=404,
                exit_code=EXIT_FAILED,
            )

        # ④ 只在没有活跃人类 owner 时可用（同一判据源：approval.project_actions）
        from shepherd.approval import project_actions

        human_owners = project_actions.active_human_owner_uids(conn, pid)
        if human_owners:
            raise OwnerClaimError(
                CODE_ACTIVE_HUMAN_OWNER_EXISTS,
                "项目已存在活跃人类 owner ⇒ break-glass 入口关闭"
                f"（active_human_owner_uids={human_owners}）",
                http_status=409,
                exit_code=EXIT_REFUSED,
                details={"active_human_owner_uids": human_owners},
            )

        # ⑤ 目标解析（写路径严版）+ 必须是 active human 账号
        resolution = subjects.resolve_member_identity(target_raw, conn=conn)
        if not resolution.ok or not resolution.uid:
            raise OwnerClaimError(
                CODE_TARGET_NOT_ACTIVE_HUMAN,
                "break-glass 目标解析失败（fail closed）："
                f"{target_raw!r} status={resolution.status} via={resolution.via} "
                f"{resolution.detail}".strip(),
                http_status=409,
                exit_code=EXIT_REFUSED,
                details={"resolution_status": resolution.status},
            )
        target = resolution.uid

        # ⑥ 自设判定：只有「已证明管理员本人映射到同一 active human 账号」才允许
        if target == operator_uid and not operator_is_active_human:
            raise OwnerClaimError(
                CODE_SELF_CLAIM_FORBIDDEN,
                "平台管理员不能把自己（非 active human 账号）设为 break-glass owner："
                f"operator_uid={operator_uid} kind={_text(operator_account.kind) or '?'}",
                http_status=403,
                exit_code=EXIT_REFUSED,
                details={"operator_uid": operator_uid, "target_uid": target},
            )

        target_account = subjects.resolve_account(target, conn=conn)
        if not _account_is_active_human(target_account):
            raise OwnerClaimError(
                CODE_TARGET_NOT_ACTIVE_HUMAN,
                "break-glass 目标必须是身份账本中的 active human 账号："
                f"{target} kind={_text(getattr(target_account, 'kind', '')) or '?'} "
                f"active={bool(getattr(target_account, 'active', False))}",
                http_status=409,
                exit_code=EXIT_REFUSED,
                details={"target_uid": target},
            )

        # ⑦ 写法：受守卫写入 + 成员事件 + 专用审计事件（同一事务）
        now = int(guard.now_ms() if now_ms is None else now_ms)
        previous_role = authz.role_of(target, pid, conn=conn) or ""
        granted_by = operator_uid
        authz._guarded_upsert_membership(conn, pid, target, "owner", granted_by)
        authz._emit_membership_change(
            conn,
            pid,
            target,
            previous_role or None,
            "owner",
            actor=granted_by,
            extra={
                "source": SOURCE_BREAKGLASS_CLAIM,
                "reason": why,
                "operator_profile": operator_profile,
            },
        )
        payload: dict[str, Any] = {
            "project_id": pid,
            "target_uid": target,
            "target_role": "owner",
            "previous_role": previous_role,
            "operator_profile": operator_profile,
            "operator_uid": operator_uid,
            "operator_role": ROLE_PLATFORM_ADMIN,
            "operator_account_kind": _text(operator_account.kind),
            "operator_unit": operator_unit,
            "operator_proven": True,
            "operator_proof": operator_detail,
            "self_claim": target == operator_uid,
            "reason": why,
            # 无活跃人类 owner 的证据（快照：校验时该列表为空）
            "active_human_owner_uids": list(human_owners),
            "claimed_at_ms": now,
        }
        event_id = flow_events.append(
            flow_events.DomainEvent(
                action=EVENT_OWNER_BREAKGLASS_CLAIMED,
                resource_type="project",
                resource_id=pid,
                project_id=pid,
                actor_uid=operator_uid,
                actor_agent=operator_profile,
                payload=payload,
                occurred_at_ms=now,
            ),
            conn=conn,
        )
        if event_id is None:
            # 无痕任命比拒掉更危险 ⇒ 整笔回滚
            raise OwnerClaimError(
                CODE_AUDIT_EVENT_UNAVAILABLE,
                "专用审计事件写不进去（domain_events 不可用）⇒ 回滚，不产生无痕任命",
                http_status=503,
                exit_code=EXIT_FAILED,
            )
        if started:
            conn.commit()
        return ClaimResult(
            project_id=pid,
            target_uid=target,
            previous_role=previous_role,
            operator_profile=operator_profile,
            operator_uid=operator_uid,
            operator_unit=operator_unit,
            event_id=int(event_id),
            claimed_at_ms=now,
        )
    except OwnerClaimError:
        if started and conn.in_transaction:
            conn.rollback()
        raise
    except Exception:
        if started and conn.in_transaction:
            conn.rollback()
        raise


__all__ = [
    "CODE_ACTIVE_HUMAN_OWNER_EXISTS",
    "CODE_AUDIT_EVENT_UNAVAILABLE",
    "CODE_INVALID_ARGUMENT",
    "CODE_MEMBERS_UNAVAILABLE",
    "CODE_OPERATOR_IDENTITY_UNRESOLVED",
    "CODE_PLATFORM_ADMIN_REQUIRED",
    "CODE_PROJECT_NOT_FOUND",
    "CODE_REASON_REQUIRED",
    "CODE_SELF_CLAIM_FORBIDDEN",
    "CODE_TARGET_NOT_ACTIVE_HUMAN",
    "EVENT_OWNER_BREAKGLASS_CLAIMED",
    "EXIT_FAILED",
    "EXIT_IDENTITY_UNKNOWN",
    "EXIT_OK",
    "EXIT_REFUSED",
    "ClaimResult",
    "OwnerClaimError",
    "claim_owner_breakglass",
]
