"""项目级 claim 身份策略（0.5.1 · #378 · 设计 D3）。

每个项目一个 ``claim_identity`` 设置（``projects.claim_identity``，迁移 060）：

- ``agent``（**默认**）—— 任务责任单位是领取的智能体凭据 uid。既有语义逐字不变：
  claim 只接受 ``flow_tasks.assignee == subject.uid``，``task_claims.uid`` 与
  ``flow_tasks.assignee`` / ``issues.first_owner_uid`` 都是智能体 uid，
  ``task_claims.on_behalf_uid`` 为空串。
- ``owner`` —— 任务责任单位是智能体的**责任主体**（active 归属绑定的 owner）。
  ``claim.uid`` 仍是智能体凭据 uid（租约 / fence / 接管 / ``start_run`` gate 3 都按它判）；
  ``task_claims.on_behalf_uid`` 记录责任 owner 快照；``flow_tasks.assignee`` 与
  ``issues.first_owner_uid`` 写 owner uid（看板显示人）。
  同一 owner 下任意 **active 绑定**的智能体都可代领 / 代完成（D3）；
  legacy / 未绑定 / owner 不一致一律 fail closed。

任何读侧缺列 / 脏值 / 未知项目一律回落 ``agent``（= 旧行为，不猜 owner）。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from shepherd.flow import _sqlite_guard as guard

#: 任务责任单位 = 领取的智能体凭据 uid（默认，旧行为）。
CLAIM_IDENTITY_AGENT = "agent"
#: 任务责任单位 = 智能体的责任主体（owner 代领）。
CLAIM_IDENTITY_OWNER = "owner"
#: 合法取值（读侧兜底与写侧校验共用这一份）。
CLAIM_IDENTITIES: tuple[str, ...] = (CLAIM_IDENTITY_AGENT, CLAIM_IDENTITY_OWNER)
#: 默认值（缺列 / 脏值 / 未知项目 ⇒ 旧行为）。
DEFAULT_CLAIM_IDENTITY = CLAIM_IDENTITY_AGENT


class ClaimIdentityError(ValueError):
    """``claim_identity`` 写入值非法（命令层翻成 400 ``invalid_task_settings``）。"""


def normalize_claim_identity(value: Any) -> str:
    """写侧校验：只接受 ``agent`` / ``owner``（大小写 / 空白归一）。"""
    raw = str(value if value is not None else "").strip().lower()
    if raw not in CLAIM_IDENTITIES:
        raise ClaimIdentityError(
            f"claim_identity 必须是 agent / owner（收到 {value!r}）"
        )
    return raw


def claim_identity_of(row: Any) -> str:
    """读一行（缺列 / 脏值 ⇒ 默认 ``agent``）的 ``claim_identity``。"""
    keys = row.keys() if hasattr(row, "keys") else ()
    if "claim_identity" not in keys:
        return DEFAULT_CLAIM_IDENTITY
    try:
        raw = str(row["claim_identity"] or "").strip().lower()
    except (IndexError, KeyError, TypeError):
        return DEFAULT_CLAIM_IDENTITY
    return raw if raw in CLAIM_IDENTITIES else DEFAULT_CLAIM_IDENTITY


def project_claim_identity(conn: sqlite3.Connection, project_id: str) -> str:
    """按项目 id 读 ``claim_identity``；未知项目 / 缺列 / 脏值一律默认 ``agent``。"""
    pid = str(project_id or "").strip()
    if not pid:
        return DEFAULT_CLAIM_IDENTITY
    try:
        if not guard.has_table(conn, "projects"):
            return DEFAULT_CLAIM_IDENTITY
        row = conn.execute(
            "SELECT claim_identity FROM projects WHERE id = ?", (pid,)
        ).fetchone()
    except sqlite3.Error:
        return DEFAULT_CLAIM_IDENTITY
    if row is None:
        return DEFAULT_CLAIM_IDENTITY
    return claim_identity_of(row)
