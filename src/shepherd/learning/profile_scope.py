"""学习复盘的 profile 作用域 · Profile scope for the learning review.

个人复盘是 **per-profile** 的：它读的会话、读写的记忆、产出的结论都只能属于
本 profile。本模块把这条边界收敛成一处实现，避免各个查询/写操作各写一份
（漏一处就是跨 profile 泄漏 —— issue #89 的根因就是「调度 per-profile、输入
实例级、写路径全局」的混合态）。

三条规则（docs/design/learning-loop.md §6.1.1 · profile 作用域）：

1. **读路径严格限本 profile**：会话查询、记忆计数都带 ``profile_id`` /
   ``agent_profile`` 谓词；调用方没给 profile ⇒ **fail closed**（返回 0 / 空），
   绝不退回「全员聚合」。
2. **写路径强制带 profile 范围**：记忆归档/合并/写回只作用于当前 profile；
   缺失归属（``agent_profile IS NULL OR TRIM(agent_profile) = ''``）的旧数据
   **不归任何个人复盘自动清理** —— 需要 owner 显式处理。
3. **跨 profile 清理必须有显式授权入口**：只有 ``platform-admin`` 角色可以调用，
   且逐 profile 留审计痕（``learning_events`` 的 ``profile_scope_audit`` 行）。
   没有授权 ⇒ :class:`ProfileScopeError`（拒绝、不修改），**不是**静默跳过。

Design: docs/design/learning-loop.md
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Optional, Sequence

from ..security.roles import ROLE_PLATFORM_ADMIN, get_profile_role

logger = logging.getLogger(__name__)

#: 逐 profile 审计事件名（写在 ``learning_events.event_type``）· Per-profile audit event.
PROFILE_SCOPE_AUDIT_EVENT = "profile_scope_audit"

#: 跨 profile 动作名 · Cross-profile actions (audit ``action`` field).
ACTION_ARCHIVE_STALE = "archive_stale"
ACTION_ARCHIVE_LEGACY = "archive_legacy_unattributed"

#: 审计结果值 · Audit outcomes.
OUTCOME_AUTHORIZED = "authorized"
OUTCOME_APPLIED = "applied"
OUTCOME_DENIED = "denied"

#: 缺失归属的保守标记 · Conservative marker for rows without a profile owner.
LEGACY_UNATTRIBUTED = ""


class ProfileScopeError(PermissionError):
    """跨 profile 操作缺少显式授权 · Cross-profile operation without authorization.

    这是**拒绝**（fail closed），不是「跳过这一条」：调用方必须看到异常，
    不能把「没授权」静默降级成「实例级操作」。
    """


def clean_profile_id(profile_id: Any) -> str:
    """归一化 profile id（去空白）；空 / 非字符串 ⇒ 空串 · Normalise a profile id."""
    if profile_id is None:
        return ""
    return str(profile_id).strip()


def is_platform_admin(profile_id: Any) -> bool:
    """是否显式声明 ``platform-admin`` 角色的 profile · Explicit admin check.

    未声明 / 文件缺失 / 未知取值一律 ``False``（:func:`get_profile_role` 已 fail
    closed 为 ``standard``）。读取本身异常也按无权限处理。
    """
    pid = clean_profile_id(profile_id)
    if not pid:
        return False
    try:
        return get_profile_role(pid) == ROLE_PLATFORM_ADMIN
    except Exception as exc:  # noqa: BLE001 — 读不到角色 ⇒ 无权限
        logger.warning("profile_scope: role lookup failed for %r: %s", pid, exc)
        return False


# ═══════════════════════════════════════════════════
# 逐 profile 审计 · Per-profile audit trail
# ═══════════════════════════════════════════════════


def record_scope_audit(
    *,
    target_profile: str,
    actor: str,
    action: str,
    outcome: str,
    affected: int = 0,
    detail: Optional[dict] = None,
    db_path: str = "",
) -> bool:
    """写一条逐 profile 审计痕 · Append one per-profile audit row.

    复用 ``learning_events``（形状与迁移同构：``event_type`` / ``profile_id`` /
    ``summary_json`` / ``created_at``）—— 不新增表、不加列。``profile_id`` 是
    **被作用的目标 profile**（逐 profile 一行），``summary_json`` 记
    ``actor`` / ``action`` / ``outcome`` / ``affected`` / 额外 detail。

    写失败只记日志（返回 ``False``）—— 但授权关口在调用本函数**之前**已经
    fail closed，所以「审计写不进去」不会放宽授权判据。
    """
    try:
        from ..gateway.learning_task import (
            RUNTIME_DB_PATH,
            _ensure_review_clock_schema,
            _runtime_connect,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("profile_scope: audit import failed: %s", exc)
        return False

    path = os.path.expanduser(db_path) if db_path else RUNTIME_DB_PATH
    if not os.path.isfile(path):
        logger.warning("profile_scope: audit db not found at %s", path)
        return False

    payload: dict[str, Any] = {
        "actor": clean_profile_id(actor),
        "action": str(action),
        "outcome": str(outcome),
        "affected": int(affected or 0),
    }
    if detail:
        payload["detail"] = detail

    try:
        conn = _runtime_connect(path)
        try:
            _ensure_review_clock_schema(conn)
            conn.execute(
                "INSERT INTO learning_events"
                "(event_type, profile_id, summary_json, created_at) "
                "VALUES (?, ?, ?, datetime('now', 'localtime'))",
                (
                    PROFILE_SCOPE_AUDIT_EVENT,
                    clean_profile_id(target_profile),
                    json.dumps(payload, ensure_ascii=False),
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("profile_scope: audit write failed: %s", exc)
        return False


def list_scope_audits(
    target_profile: Optional[str] = None, *, db_path: str = ""
) -> list[dict]:
    """读审计痕（运维 / 测试用）· Read audit rows (optionally one profile)."""
    try:
        from ..gateway.learning_task import RUNTIME_DB_PATH, _runtime_connect
    except Exception:  # noqa: BLE001
        return []

    path = os.path.expanduser(db_path) if db_path else RUNTIME_DB_PATH
    if not os.path.isfile(path):
        return []

    sql = (
        "SELECT id, profile_id, summary_json, created_at FROM learning_events "
        "WHERE event_type = ?"
    )
    args: list[Any] = [PROFILE_SCOPE_AUDIT_EVENT]
    if target_profile is not None:
        sql += " AND profile_id = ?"
        args.append(clean_profile_id(target_profile))
    sql += " ORDER BY id ASC"
    try:
        conn = _runtime_connect(path)
        try:
            rows = conn.execute(sql, args).fetchall()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — 表还没建 / 库坏 ⇒ 无痕
        logger.debug("profile_scope: audit read failed: %s", exc)
        return []

    out: list[dict] = []
    for row in rows:
        try:
            summary = json.loads(row["summary_json"] or "{}")
        except Exception:  # noqa: BLE001
            summary = {}
        if not isinstance(summary, dict):
            summary = {}
        entry = dict(summary)
        entry.update(
            {
                "id": int(row["id"]),
                "target_profile": row["profile_id"] or "",
                "created_at": row["created_at"] or "",
            }
        )
        out.append(entry)
    return out


# ═══════════════════════════════════════════════════
# 显式授权关口 · Explicit cross-profile authorization gate
# ═══════════════════════════════════════════════════


def require_cross_profile_authorization(
    actor: Any,
    targets: Sequence[Any],
    *,
    action: str,
    db_path: str = "",
    legacy_unattributed: bool = False,
) -> list[str]:
    """跨 profile 操作的唯一授权关口 · The one cross-profile authorization gate.

    判据（全部满足才放行）：

    1. ``actor`` 非空 **且** 其 profile 显式声明 ``role: platform-admin``；
    2. 目标显式给出：逐个非空（``legacy_unattributed=True`` 时目标是缺失归属的
       旧数据，单独走 :data:`LEGACY_UNATTRIBUTED` 标记）。

    放行 ⇒ 为**每个目标**写一条 ``outcome=authorized`` 的审计行，返回清洗后的
    目标列表。不满足 ⇒ 为已给出的目标逐条写 ``outcome=denied``（并带原因），
    然后抛 :class:`ProfileScopeError` —— **拒绝且不修改**。
    """
    actor_id = clean_profile_id(actor)
    clean_targets = [clean_profile_id(t) for t in (targets or [])]
    authorized = bool(actor_id) and is_platform_admin(actor_id)

    targets_ok = bool(clean_targets) and all(clean_targets) and not legacy_unattributed
    if legacy_unattributed:
        targets_ok = True
        clean_targets = [LEGACY_UNATTRIBUTED]

    if authorized and targets_ok:
        for target in clean_targets:
            record_scope_audit(
                target_profile=target,
                actor=actor_id,
                action=action,
                outcome=OUTCOME_AUTHORIZED,
                detail={"legacy_unattributed": bool(legacy_unattributed)},
                db_path=db_path,
            )
        return clean_targets

    reason = (
        "actor is not platform-admin"
        if not authorized
        else "targets must be explicit non-empty profile ids"
    )
    audit_targets = clean_targets or [LEGACY_UNATTRIBUTED]
    for target in audit_targets:
        record_scope_audit(
            target_profile=target,
            actor=actor_id,
            action=action,
            outcome=OUTCOME_DENIED,
            detail={"reason": reason, "legacy_unattributed": bool(legacy_unattributed)},
            db_path=db_path,
        )
    raise ProfileScopeError(
        f"cross-profile {action} denied: {reason} "
        f"(actor={'<empty>' if not actor_id else actor_id})"
    )
