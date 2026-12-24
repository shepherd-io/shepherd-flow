"""跨 profile cron 注册的审批门禁 · Approval-gated cross-profile cron registration（#173）.

背景 · Why
----------
归属边界（docs/design/scheduling.md §3.3）：智能体不得登记「以其他智能体身份执行」的
任务 —— 那等于借用他人的持续执行权。在补上本模块之前，跨 profile 注册在三个层面都
无路可走：工具层 ``owner`` 恒为调用者、调度层 ``_validate_ownership`` 拒绝
``created_by=agent:<caller>`` 且 ``owner != creator``、SelfGuard 硬拒
``shepherd cron create/update/remove`` 的原始 CLI 形态（``cron_bypass``）。

于是「把继承下来的排班登记到目标 profile 名下」这类正当 admin 工作只能由人开终端跑
一次性脚本 —— 变更审计库里什么都没有，比有一条受审的路径**更弱**。本模块把这条路径
补成受审的审批门禁，边界一条不削弱：

  1. **工具层**（``tools/cron_tool.py``）：``cron(action=create, owner=<profile>)`` 且
     ``owner != caller`` ⇒ 走既有 P0 人类审批（``approval_guard`` →
     ``approval_requests``，``action='cron.create.cross_owner'``）；拒绝 / 超时
     fail-closed，**不落库**。
  2. **调度层**（``cron/scheduler.py::_validate_ownership``）：**没有**审批证明时继续
     拒绝跨 owner 的 ``created_by=agent:<caller>``（行为不变）；带证明 ⇒ 由本模块
     校验它（存在 / 动作对得上 / 已批准 / 决策人是人（不能自批）/ 目标 owner 与发起者
     对得上 / 未被消费过），通过才放行。
  3. **原始 CLI 通道**：SelfGuard ``cron_bypass`` 仍然硬拒绝（不开放绕过后门）。

一次性凭证 · One-shot credential
--------------------------------
审批单 id 是一次性凭证：消费记录写在既有 cron 变更审计（``cron_job_audit``）里 ——
``field='(cross-owner approval)'`` / ``new_value=<approval_id>``，与任务落库**同一事务**
（要么都成、要么都不成）。重复使用同一 approval id ⇒ ``already consumed`` 拒绝（重放）。

审计 · Audit（actor / effective / reason / approval id）::

    changed_by = agent:<caller>        # actor：发起这次登记的智能体
    new_value  = <approval_id>         # 一次性凭据（同时是重放判据）
    reason     = actor=… · effective=owner:<owner> · approved_by=<决策人> · approval=<id> · reason=<人给的理由>

另在 ``(created)`` 审计行的 ``new_value`` 追加 ``/approval=<id>``，与本次登记绑定。

Design: docs/design/scheduling.md §3.3 / §九
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from typing import Any

from .storage import CronError, _fmt, _now, _tx, ensure_schema

#: 审批动作名（审批卡 / 审批单靠它区分「这是跨归属注册」）· Approval action name.
CROSS_OWNER_APPROVAL_ACTION = "cron.create.cross_owner"

#: 审批权限档 —— 与 ``cron.remove`` 同档（P0：发卡等人；**不新增权限档**）.
CROSS_OWNER_RISK_LEVEL = "P0"

#: 变更审计里承载一次性凭证的字段名 · Audit field holding the consumed approval id.
CROSS_OWNER_AUDIT_FIELD = "(cross-owner approval)"

#: 非人决策的机器身份前缀（审批引擎的审计直放 / 智能体自批）· Non-human identity prefixes.
_NON_HUMAN_PREFIXES = ("agent:", "audit:")

#: 归属 profile 名口径（与 ``tools/session_search.py::_PROFILE_RE`` 同一写法）：
#: 字母数字开头 + 字母数字 / 点 / 下划线 / 连字符，禁路径穿越 —— 跨归属登记是**新增**的
#: 可达路径，入参必须先过这一关（卡上的 owner 要能对应到真实 profile，不得含 ``..``）。
_PROFILE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
OWNER_NAME_MAX = 64


def is_valid_owner(name: str) -> bool:
    """归属 profile 名是否合法 · Is this a syntactically valid owner profile name?"""
    text = (name or "").strip()
    return (
        bool(text)
        and len(text) <= OWNER_NAME_MAX
        and ".." not in text
        and bool(_PROFILE_RE.match(text))
    )


class CrossOwnerApprovalError(CronError):
    """跨归属注册的审批证明不可用 / 不合格（fail-closed）。

    继承 :class:`CronError`：调度层所有归属拒绝都走同一异常类型，调用方
    （``cron_tool``）按既有 ``except CronError`` 如实回报、不静默。
    """


def approval_target(name: str, owner: str) -> str:
    """审批卡的目标串（也是防重复申请的键）· Stable card target for cross-owner creation."""
    return f"cron job {name} (owner={owner})"


# ── 审批单读取（只读、走单一路径出口）· Read-only approval lookup ──────

def _parse_context(raw: Any) -> dict[str, Any]:
    """审批单 context JSON → dict（脏值 ⇒ 空 dict，不抛）· Parse approval context."""
    if isinstance(raw, dict):
        return dict(raw)
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _load_approval(approval_id: str) -> dict[str, Any] | None:
    """按 approval id 读审批单（**只读**连接；库/表不存在 ⇒ None）。

    审批库与流程库同一文件（路径只从 ``approval.engine.default_db_path`` 取，
    不在本模块手拼路径）；这里只读不巡检 schema —— 校验失败一律 fail-closed。
    """
    from ..approval.engine import default_db_path

    aid = (approval_id or "").strip()
    if not aid:
        return None
    path = os.path.expanduser(default_db_path())
    if not os.path.exists(path):
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM approval_requests WHERE id = ?", (aid,)
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return dict(row) if row else None


# ── 校验与消费 · Verification & one-shot consumption ────────────────

def verify_approval(approval_id: str, *, owner: str, caller: str) -> dict[str, str]:
    """校验跨归属注册的审批证明（调度层唯一入口）· Verify a cross-owner approval proof.

    Args:
        approval_id: 审批单 id（``cron_tool`` 在人类批准后拿到的 ``req.id``）。
        owner: 目标归属（即将被写入 ``cron_jobs.owner`` 的 profile）。
        caller: 发起登记的智能体（``created_by = agent:<caller>``）。

    Returns:
        proof dict（写审计用）: ``approval_id`` / ``owner`` / ``caller`` / ``requester`` /
        ``decided_by`` / ``decided_by_name``。

    Raises:
        CrossOwnerApprovalError: 不存在 / 动作不对 / 未批准 / 非人决策（自批）/
            目标不一致 / 已被消费过。
    """
    aid = (approval_id or "").strip()
    row = _load_approval(aid)
    if row is None:
        raise CrossOwnerApprovalError(
            f"跨归属注册的审批单不存在 · cross-owner approval not found: {aid!r}"
        )
    if not is_valid_owner(owner):
        raise CrossOwnerApprovalError(
            f"归属名非法 · invalid owner profile name: {owner!r}"
        )

    action = str(row.get("action") or "")
    if action != CROSS_OWNER_APPROVAL_ACTION:
        raise CrossOwnerApprovalError(
            f"审批单的动作不是跨归属注册 · approval {aid!r} has action={action!r} "
            f"(expected {CROSS_OWNER_APPROVAL_ACTION!r})"
        )

    status = str(row.get("status") or "")
    decision = str(row.get("decision") or "")
    if status != "approved" or decision != "approve":
        raise CrossOwnerApprovalError(
            f"跨归属注册的审批单未获批准 · cross-owner approval {aid!r} is not approved "
            f"(status={status or '-'}, decision={decision or '-'})"
        )

    decided_by = str(row.get("decided_by") or "").strip()
    if not decided_by or decided_by.startswith(_NON_HUMAN_PREFIXES):
        raise CrossOwnerApprovalError(
            f"跨归属注册的审批必须由人决策，不能自批 · cross-owner approval {aid!r} "
            f"was not decided by a human (decided_by={decided_by or '-'!r})"
        )

    ctx = _parse_context(row.get("context"))
    requester = str(row.get("requester") or "")
    ctx_owner = str(ctx.get("owner") or "")
    ctx_caller = str(ctx.get("caller") or "")
    if ctx_owner != owner or ctx_caller != caller or requester != f"agent:{caller}":
        raise CrossOwnerApprovalError(
            f"跨归属注册的审批单与本次登记不匹配 · approval {aid!r} covers "
            f"owner={ctx_owner!r}/caller={ctx_caller!r} (requester={requester!r}), "
            f"not owner={owner!r}/caller={caller!r}"
        )

    used_by = is_consumed(aid)
    if used_by:
        raise CrossOwnerApprovalError(
            f"跨归属注册的审批单已被使用过 · cross-owner approval {aid!r} was already "
            f"consumed by job {used_by!r}（重放拒绝 · replay denied）"
        )

    return {
        "approval_id": aid,
        "owner": owner,
        "caller": caller,
        "requester": requester,
        "decided_by": decided_by,
        "decided_by_name": str(row.get("decided_by_name") or ""),
    }


def _consumed_by(conn: sqlite3.Connection, approval_id: str) -> str | None:
    row = conn.execute(
        "SELECT job_id FROM cron_job_audit WHERE field = ? AND new_value = ? LIMIT 1",
        (CROSS_OWNER_AUDIT_FIELD, approval_id),
    ).fetchone()
    return str(row["job_id"]) if row else None


def is_consumed(approval_id: str) -> str | None:
    """该审批单已被哪条任务消费（未消费 ⇒ None）· Which job consumed this approval."""
    ensure_schema()
    with _tx() as conn:
        return _consumed_by(conn, approval_id)


def consume_approval(
    conn: sqlite3.Connection,
    *,
    proof: dict[str, str],
    job_id: str,
    owner: str,
    caller: str,
    reason: str | None = None,
) -> None:
    """在**调用方的事务里**记一次性消费 + 审计（与任务落库同生共死）.

    重放（同一 approval id 已被消费）⇒ 抛 :class:`CrossOwnerApprovalError`；
    调用方事务回滚 ⇒ 任务与消费记录都不落库。
    """
    aid = str(proof.get("approval_id") or "")
    used_by = _consumed_by(conn, aid)
    if used_by:
        raise CrossOwnerApprovalError(
            f"跨归属注册的审批单已被使用过 · cross-owner approval {aid!r} was already "
            f"consumed by job {used_by!r}（重放拒绝 · replay denied）"
        )
    approver = proof.get("decided_by_name") or proof.get("decided_by") or "-"
    audit_reason = (
        f"actor=agent:{caller} · effective=owner:{owner}/created_by=agent:{caller} · "
        f"approved_by={approver} ({proof.get('decided_by') or '-'}) · approval={aid}"
        + (f" · reason={reason}" if reason else "")
    )
    conn.execute(
        """INSERT INTO cron_job_audit
           (job_id, changed_at, changed_by, field, old_value, new_value, reason)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (
            job_id,
            _fmt(_now()),
            f"agent:{caller}",
            CROSS_OWNER_AUDIT_FIELD,
            None,
            aid,
            audit_reason,
        ),
    )
