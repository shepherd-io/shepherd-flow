"""项目授权 · 四档角色与授予约束（批 0 · 纯函数模块，不接线）。

依据（唯一权威）：

- ``docs/design/api-and-state-integrity.md`` §4 身份模型、§5 项目与角色、§8.2 独立验收
- ``docs/contracts/api-v1.yaml``（错误码枚举）
- ``docs/contracts/state-integrity-schema.sql``（``project_members`` / ``pending_grants`` 表）

边界（批 0 硬约束）：

- **不接线**：本模块不被任何既有路径 import；只在单测里被调用。
- **不建表**：只读 ``project_members`` / ``pending_grants`` / ``agent_relations`` /
  ``accounts``；表不存在一律**降级**，绝不抛 ``sqlite3.OperationalError``。
- **不写生产库**：默认连接用 ``mode=rw`` 打开**已存在**的 flow.db。

四条硬约束（设计 §5，缺一条就会被绕过）：

1. 授予角色不超过自己的角色
2. 不可自我提权，不可授给自己的分身或子 agent
3. 验收独立性不能靠角色满足 —— 因此它**单独一个函数**
   :func:`acceptance_independence`，**不塞进** :func:`has_role` / :func:`may`；
   且 ``owner_uid`` 不可得时 **fail closed**（``owner_unknown``），
   不退回 uid 级比较、不取自身当默认值
4. 命名分开：项目 ``owner`` 与 ``issues.owner``（派发权归属）是两个概念

``owner`` 的授予必须人类二次确认：AI 只能 :func:`propose_grant`，
由人类 :func:`approve_grant` 生效，提议者不得自批。
"""

from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass
from typing import Any, Iterable

from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import claim_lease_expiry as claim_lease_store
from shepherd.flow import credentials as credential_store
from shepherd.flow import events as flow_events

# ── 角色 ──

#: 四档角色，值即权限高低（只比大小，不做集合运算）。
ROLE_ORDER: dict[str, int] = {
    "reporter": 1,
    "developer": 2,
    "maintainer": 3,
    "owner": 4,
}

#: 每 action 的**最低**角色（设计 §5 语义对齐常见代码托管模型：
#: reporter 读/建/评论；developer 领取/交付；maintainer 派发/验收/改状态/
#: 归档/越闸/改项目设置；owner 删 Issue/删项目/管成员）。动作名与
#: ``api-v1.yaml`` 的路径一一对应。分档调整见 #110 / ADR「owner-tier 分档」。
ACTION_MIN_ROLE: dict[str, str] = {
    # reporter
    "project:read": "reporter",
    "story:read": "reporter",       # deprecated：新名 issue:read
    "story:create": "reporter",     # deprecated：新名 issue:create
    "bug:create": "reporter",
    "story:comment": "reporter",    # deprecated：新名 issue:comment
    "issue:read": "reporter",
    "issue:create": "reporter",
    "issue:comment": "reporter",
    # 版本读：项目成员都能看目标版本与进度
    "version:read": "reporter",
    # 0.7.2 · Sprint 读（§8.7）：与 version:read 同档 —— 项目成员都能看 Sprint 与进度
    "sprint:read": "reporter",
    # developer
    "task:read_own": "developer",
    "task:claim": "developer",
    "delivery:submit": "developer",
    # 子智能体分支创建（0.3.0 S2b2）：与领活 / 交付同档（干活本身），走 task:work 授权
    "agent_branch:create": "developer",
    # 0.3.0 S2b3：分支环境 verify / cleanup（跑 recipe，仍是干活动作）—— 与创建同档
    "agent_branch:env": "developer",
    # Issue 关联目标版本：改的是工作项的计划归属，与交付同档
    "issue:set_target_version": "developer",
    # 0.7.2 · Issue 关联 Sprint（§8.7）：与 issue:set_target_version 同档
    "issue:set_sprint": "developer",
    # Issue 内容 / 类型编辑（#43 + #47）：创建 / 描述写错时**开发者自己能改**，
    # 不必删了重建（删了会丢编号、事件与绑定）。与「交付」同档而不是 maintainer：
    # 编辑的是自己写下的字，不是别人的活。换人仍是 ``issue:assign``（maintainer）。
    "issue:update": "developer",
    # own / assignee 条件层（0.4.0 · #265）：角色门槛 developer + :func:`own_condition`
    # 的业务条件双判（当前 Assignee / 活跃 Task claim）。维护者档的动作
    # （``task:update_status`` / ``issue:assign``）**保持原样**，命令层先走原动作，
    # 角色不足时才回落到这三个。
    "issue:start_own": "developer",
    "issue:resolve_own": "developer",
    "issue:assign_own": "developer",
    # 0.4.0 · #284：追加 Task / 取消 Task / 拒绝 Task（条件层同 issue:resolve_own：
    # 当前 Issue Assignee，或持有该 Issue 下任一活跃 Task claim；维护者走
    # ``task:update_status`` 原路径）。同样是 developer 档 + 条件，不新增权限档。
    "issue:append_task_own": "developer",
    "task:cancel_own": "developer",
    "task:refuse_own": "developer",
    # 0.5.3 · #401：改 Task 的 title（PATCH /v1/tasks/{taskId}）。同样「改自己的活」
    # 域（task:work）；条件是「这个 Task 是不是你的」（该 Task 的 assignee / 活跃 claim
    # 持有者 / Issue 经办人），维护者走 ``task:update_status`` 原路径。
    "task:update_own": "developer",
    # 0.5.4 · #406：Issue 级门禁判定的责任身份条件层 —— 条件是该 Issue 当前的
    # ``issues.reviewer_uid`` / ``issues.qa_uid``。维护者及以上走原动作
    # （``issue:gate_decide``，不受责任身份限制）；developer 只在是当前判定人时放行。
    "issue:review_own": "developer",
    "issue:qa_own": "developer",
    # maintainer
    "task:read": "maintainer",
    # 0.8.2 · #541 · 拒绝审计读面：与派发 / 验收同档（maintainer / owner）——
    # 账本里有 uid 与业务冲突细节，比「看板」更敏感，只给管理面角色。
    "audit:read": "maintainer",
    "task:dispatch": "maintainer",
    # Issue 负责人：与派发同档（换人 = 调度动作，不是编辑内容）
    "issue:assign": "maintainer",
    "task:reassign": "maintainer",
    "task:update_status": "maintainer",
    "delivery:reject": "maintainer",
    "acceptance:accept": "maintainer",
    "acceptance:verdict": "maintainer",
    # 版本创建 / 修改 / 启动 / 归档：与派发、验收同档
    "version:manage": "maintainer",
    # 0.7.2 · Sprint 建 / 改 / 启动 / 关闭：与 version:manage 同档（独立 grant 作用域）
    "sprint:manage": "maintainer",
    # 036 阶段 4 · 联调 Gate：Flow 角色上的 Integrator（**不是**完成确认人）。
    # 与验收同档（maintainer）：判的是「多角色产出能不能协同工作」，不是自己的活。
    "issue:gate_decide": "maintainer",
    # 0.7.0 · #434 M5 · 管理员状态纠错：任意来源状态 → 项目当前有效状态目录里的任意状态。
    # 与门禁判定同档（maintainer / owner，含持该角色的智能体）；不新增权限档，
    # 不给 own / developer 通道，也不开放给自动化（自动化窄表里没有它）。
    "issue:correct_status": "maintainer",
    # 绑定 / 停用 Flow：改的是工作结构（阶段树的来源），与派发同档。
    "issue:bind_flow": "maintainer",
    # 归档（可 reopen，未完成目标仍需人类授权）/ 越闸（与验收同档）/ 项目设置
    # （单字段可逆且带 old→new 审计）：#110 起与派发、验收同档（maintainer）。
    "story:archive": "maintainer",       # deprecated：新名 issue:archive
    "story:override_gate": "maintainer", # deprecated：新名 issue:override_gate
    "issue:archive": "maintainer",
    "issue:override_gate": "maintainer",
    "project:update": "maintainer",
    # 0.6.0 · #407 M1c · 全局工作流配置（状态 / 角色 / 策略 / 预设 / 项目绑定）。
    # 与派发、验收同档（maintainer / owner，含持有该角色的智能体）：改的是
    # 「工作流怎么走」，不是某一条活怎么干 —— 不新增权限档，也不降低
    # ``task:update_status``。
    "workflow:manage": "maintainer",
    # owner
    # 批量删除 Issue 是项目清理动作（删数据、非可逆展示字段）：仍为 owner。
    "issue:delete": "owner",
    # 删除项目（project_key 不可改，建错只能删了重建）：owner 才能执行。
    "project:delete": "owner",
    "project:member_manage": "owner",
}

#: own / assignee **条件动作**（0.4.0 · #265）：角色门槛见 ``ACTION_MIN_ROLE``，
#: 业务条件由 :func:`own_condition` 判。动作仍是「角色门槛 + 条件」双判 ——
#: 条件不是角色，不进入 ``ROLE_ORDER`` 比较模型。
OWN_CONDITION_ACTIONS: frozenset[str] = frozenset(
    {
        "issue:start_own",
        "issue:resolve_own",
        "issue:assign_own",
        # 0.4.0 · #284 Task 生命周期三动作（条件同 issue:resolve_own）
        "issue:append_task_own",
        "task:cancel_own",
        "task:refuse_own",
        # 0.5.3 · #401 Task 标题编辑（条件同 task:cancel_own，另加「该 Task 的 assignee」）
        "task:update_own",
        # 0.5.4 · #406 Issue 级门禁判定的责任身份（当前 reviewer_uid / qa_uid）
        "issue:review_own",
        "issue:qa_own",
    }
)

#: 0.5.4 · #406：**责任槽位**条件动作 —— 动作 → ``issues`` 上承载责任身份的列。
#:
#: 与 ``CLAIM_GRANTED_ACTIONS`` / ``TASK_ASSIGNEE_GRANTED_ACTIONS`` 都不同：这里不看
#: 经办人、不看 Task claim，只看「这条 Issue 当前把这道门禁 / 这一步交给谁」。
#: 维护者及以上不受这张表约束（走各自的原动作，如 ``issue:gate_decide``）。
SLOT_RESPONSIBILITY_ACTIONS: dict[str, str] = {
    "issue:review_own": "reviewer_uid",
    "issue:qa_own": "qa_uid",
}

#: 条件口径：这些动作额外接受「持有该 Issue 下任一活跃 Task claim」的人；
#: ``issue:assign_own`` 只认当前 Assignee（转交）。
CLAIM_GRANTED_ACTIONS: frozenset[str] = frozenset(
    {
        "issue:start_own",
        "issue:resolve_own",
        "issue:append_task_own",
        "task:cancel_own",
        "task:refuse_own",
        "task:update_own",
    }
)

#: 还能由「**该 Task 自己的 assignee**」满足条件的动作（0.5.3 · #401）。
#:
#: 与 ``CLAIM_GRANTED_ACTIONS`` 分开列：那条说的是 Issue 级身份（Issue 经办人 /
#: 活跃 claim 持有者），这一条说的是 Task 级身份（``flow_tasks.assignee == 我``）。
#: 只对标题编辑开放 —— 改一行字是「改自己的活」，取消别人的 Task 不该因此放宽。
TASK_ASSIGNEE_GRANTED_ACTIONS: frozenset[str] = frozenset({"task:update_own"})

# ── 稳定错误码（Decision.code / AuthzError.code，不可复用）──

CODE_FORBIDDEN_PROJECT = "forbidden_project"
CODE_FORBIDDEN_ROLE = "forbidden_role"
CODE_UNKNOWN_ACTION = "unknown_action"
CODE_PENDING_HUMAN_APPROVAL = "pending_human_approval"
CODE_SELF_ACCEPTANCE_DENIED = "self_acceptance_denied"
CODE_SELF_ESCALATION = "self_escalation"
CODE_GRANT_TO_SUB_AGENT = "grant_to_sub_agent"
CODE_INVALID_ROLE = "invalid_role"
CODE_INVALID_ARGUMENT = "invalid_argument"
CODE_GRANT_NOT_FOUND = "grant_not_found"
CODE_GRANT_CLOSED = "grant_closed"
CODE_SELF_APPROVAL = "self_approval"
CODE_AUTHZ_UNAVAILABLE = "authz_unavailable"
CODE_ALREADY_INITIALIZED = "already_initialized"
CODE_LAST_OWNER = "last_owner"
#: 判定所需的 ``owner_uid`` 不可得（输入未携带 / 无法解析）—— 一律拒，不给默认值。
#: 与 ``agent_without_owner``（账号数据事实：确实没有归属）不同：本码说的是
#: 「判定当场拿不到归属」，属于 fail-closed 的拒绝理由。
CODE_OWNER_UNKNOWN = "owner_unknown"
#: #354 · 项目角色天花板：给 agent subject 请求的项目角色**高于其人类 owner 在该项目里
#: 的角色** ⇒ 403。与 ``grant_exceeds_owner``（作用域维度）不同坐标 —— 这个说的是
#: 「项目角色本身」，不是授权作用域清单。
CODE_ROLE_EXCEEDS_OWNER = "role_exceeds_owner"
#: owner repair 只允许处置当前 active owner 中的不可认证账号（``cli:`` / 非 active）。
#: 正常 owner 不得被 repair 覆盖。
CODE_REPAIR_FORBIDDEN = "repair_forbidden"
#: repair 的新 owner 必须是身份账本里的 active 账号。
CODE_TARGET_NOT_ACTIVE = "target_not_active"

# ── 成员变更审计事件名（``domain_events.action``）──
EVENT_MEMBER_GRANTED = "member.granted"
EVENT_MEMBER_ROLE_CHANGED = "member.role_changed"
EVENT_MEMBER_REVOKED = "member.revoked"
EVENT_MEMBER_PROPOSED = "member.proposed"
EVENT_MEMBER_APPROVED = "member.approved"


def _emit_member_event(
    conn: sqlite3.Connection | None,
    action: str,
    project_id: str,
    *,
    actor: str,
    payload: dict[str, Any],
) -> None:
    """在同一连接/事务里追加一条成员变更事件。

    ``flow_events.append`` 自带降级语义：表不存在 / 写失败返回 ``None``，不抛，
    因此审计事件永远不会破坏成员写入本身。正常路径（表在）事件与成员写同事务提交。
    """
    if conn is None:
        return
    flow_events.append(
        flow_events.DomainEvent(
            action=action,
            resource_type="project",
            resource_id=str(project_id),
            project_id=str(project_id),
            actor_uid=str(actor or ""),
            payload=dict(payload),
        ),
        conn=conn,
    )


def _emit_membership_change(
    conn: sqlite3.Connection | None,
    project_id: str,
    subject_uid: str,
    old_role: str | None,
    new_role: str,
    *,
    actor: str,
    extra: dict[str, Any] | None = None,
) -> None:
    """新成员 → ``member.granted``；已有成员改角色 → ``member.role_changed``。"""
    extra_payload = dict(extra or {})
    if old_role is None:
        payload = {
            "subject_uid": str(subject_uid),
            "uid": str(subject_uid),
            "role": str(new_role),
            "granted_by": str(actor or ""),
        }
        payload.update(extra_payload)
        _emit_member_event(
            conn, EVENT_MEMBER_GRANTED, project_id, actor=actor, payload=payload
        )
        return
    if old_role == new_role:
        return  # 角色未变：幂等授予，不伪造一次「变更」
    payload = {
        "subject_uid": str(subject_uid),
        "uid": str(subject_uid),
        "from_role": str(old_role),
        "to_role": str(new_role),
        "granted_by": str(actor or ""),
    }
    payload.update(extra_payload)
    _emit_member_event(
        conn, EVENT_MEMBER_ROLE_CHANGED, project_id, actor=actor, payload=payload
    )


class AuthzError(Exception):
    """显式拒绝（**不是**降级）。调用方按 ``code`` 分支，不按 message 匹配。

    与「表不存在」的区别：表不存在 ⇒ ``code=authz_unavailable``，
    也是本异常，因为写权限的静默失败比抛错更危险。读路径
    （:func:`role_of` / :func:`may` / :func:`acceptance_independence`）
    一律 fail closed 且**不抛**。
    """

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code


@dataclass(frozen=True)
class Decision:
    """判定结果。``code`` 为稳定枚举；允许时为空串。"""

    allowed: bool
    code: str
    role: str
    detail: str = ""

    def __bool__(self) -> bool:  # 便于 `if may(...):`
        return self.allowed


# ── 内部：连接与读表 ──

def _conn_or_none(conn: sqlite3.Connection | None) -> tuple[sqlite3.Connection | None, bool]:
    """返回 ``(连接, 是否本函数开出来的)``。"""
    if conn is not None:
        return conn, False
    return guard.connect_existing(), True


def _query_one(conn: sqlite3.Connection | None, sql: str, params: tuple[Any, ...]) -> Any:
    if conn is None:
        return None
    try:
        return conn.execute(sql, params).fetchone()
    except Exception:
        return None


def _active_role(
    conn: sqlite3.Connection | None, project_id: str, uid: str
) -> tuple[str | None, bool]:
    """读有效成员角色。返回 ``(role, table_present)``。

    ``revoked_at_ms IS NULL`` 才是有效成员；撤权即失效（设计 §4.4）。
    """
    if not guard.has_table(conn, "project_members"):
        return None, False
    row = _query_one(
        conn,
        "SELECT role FROM project_members "
        "WHERE project_id = ? AND uid = ? AND revoked_at_ms IS NULL "
        "ORDER BY granted_at_ms DESC LIMIT 1",
        (project_id, uid),
    )
    if row is None:
        return None, True
    role = str(row[0] or "").strip().lower()
    if role not in ROLE_ORDER:  # 脏数据不信任
        return None, True
    return role, True


def _canonical_member_uid(value: str, conn: sqlite3.Connection | None) -> str:
    """成员行 / 目标标识 → canonical UID；解析不了 ⇒ 空串（只读、不写库）。"""
    from . import subjects as _subjects

    try:
        return _subjects.canonical_uid(str(value or ""), conn=conn)
    except Exception:  # noqa: BLE001 - 读路径 fail closed
        return ""


def _canonical_or_raw(value: str, conn: sqlite3.Connection | None) -> str:
    """比对用的 canonical（解析不了就退回原串，仅供 actor 比较，不写库）。"""
    text = str(value or "").strip()
    if not text:
        return ""
    return _canonical_member_uid(text, conn) or text


def _resolve_member_subject(
    value: str, conn: sqlite3.Connection | None, *, field: str = "subject_uid"
) -> str:
    """成员写路径唯一解析入口（#149）：标识 → canonical UID。

    走 :func:`shepherd.flow.subjects.resolve_identity`（不另起解析器）：
    profile ID / ``human:<external_id>`` / legacy 别名 / uid 都归一到 canonical UID；
    未知 / 歧义 / 停用 / 解析失败分别抛 :class:`AuthzError` 的稳定解析码，
    绝不当成「查无成员」或静默写 legacy。
    """
    from . import subjects as _subjects

    raw = str(value or "").strip()
    if not raw:
        raise AuthzError(CODE_INVALID_ARGUMENT, f"{field} 必填")
    try:
        resolution = _subjects.resolve_member_identity(raw, conn=conn)
    except Exception as exc:  # noqa: BLE001 - 解析异常单独成码，不降级
        raise AuthzError(
            _subjects.CODE_IDENTITY_RESOLUTION_FAILED, str(exc)
        ) from exc
    if not resolution.ok:
        raise AuthzError(
            resolution.code, resolution.detail or f"无法解析成员身份：{raw}"
        )
    return resolution.uid


def _active_member_rows_for(
    conn: sqlite3.Connection | None, project_id: str, target_uid: str
) -> list[sqlite3.Row]:
    """本项目 active 成员行里 canonical UID ≡ ``target_uid`` 的行（exact 优先）。

    第 0 列 ``id``、第 1 列 ``uid``（行上存储的原串）、第 2 列 ``role``、
    第 3 列 ``granted_by``、第 4 列 ``granted_at_ms``。
    """
    if conn is None or not target_uid:
        return []
    try:
        rows = conn.execute(
            "SELECT id, uid, role, granted_by, granted_at_ms FROM project_members"
            " WHERE project_id = ? AND revoked_at_ms IS NULL"
            " ORDER BY granted_at_ms DESC, id DESC",
            (str(project_id),),
        ).fetchall()
    except Exception:  # noqa: BLE001 - 脏表按无成员（fail closed）
        return []
    exact: list[sqlite3.Row] = []
    legacy: list[sqlite3.Row] = []
    for row in rows:
        row_uid = str(row[1] or "").strip()
        if not row_uid:
            continue
        if row_uid == target_uid:
            exact.append(row)
        elif _canonical_member_uid(row_uid, conn) == target_uid:
            legacy.append(row)
    return exact + legacy


def _active_role_resolved(
    conn: sqlite3.Connection | None, project_id: str, uid: str
) -> tuple[str | None, bool]:
    """读有效成员角色，成员行与目标按 canonical UID 等价比较（#141 读侧兼容）。

    先走精确 uid 查询（快路径，行为不变）；未命中时扫描本项目有效成员行，
    把两边都归一到 canonical UID 再比。只认权威映射（agent.json / legacy
    别名 / account_bindings / 账本 handle），**不做**随意字符串相等；
    已撤销行（``revoked_at_ms IS NOT NULL``）不参与，非成员仍返回 ``None``。
    **纯读**：不写成员行、不补 grant。
    """
    role, present = _active_role(conn, project_id, uid)
    if role is not None or not present or conn is None:
        return role, present
    target = _canonical_member_uid(uid, conn)
    if not target:
        return None, present
    try:
        rows = conn.execute(
            "SELECT uid, role, granted_at_ms FROM project_members "
            "WHERE project_id = ? AND revoked_at_ms IS NULL",
            (project_id,),
        ).fetchall()
    except Exception:  # noqa: BLE001 - 脏表按无成员（fail closed）
        return None, present
    best_role: str | None = None
    best_rank = -1
    best_ts = -1
    for row in rows:
        row_uid = str(row[0] or "").strip()
        if not row_uid or row_uid == str(uid):
            continue
        if _canonical_member_uid(row_uid, conn) != target:
            continue
        row_role = str(row[1] or "").strip().lower()
        if row_role not in ROLE_ORDER:
            continue
        rank = ROLE_ORDER[row_role]
        try:
            granted = int(row[2] or 0)
        except (TypeError, ValueError):
            granted = 0
        if rank > best_rank or (rank == best_rank and granted > best_ts):
            best_role, best_rank, best_ts = row_role, rank, granted
    return best_role, present


def _owner_uid(conn: sqlite3.Connection | None, uid: str) -> str | None:
    """``accounts.owner_uid``（归属关系，**不参与鉴权**）。表缺失 ⇒ ``None``。"""
    cols = guard.table_columns(conn, "accounts")
    if "owner_uid" not in cols:
        return None
    row = _query_one(conn, "SELECT owner_uid FROM accounts WHERE uid = ?", (uid,))
    if row is None:
        return None
    value = str(row[0] or "").strip()
    return value or None


def _relation_parent_cols(conn: sqlite3.Connection | None) -> tuple[str, str] | None:
    """``agent_relations`` 的 (父, 子) 列名；表缺失 ⇒ ``None``。

    设计文档假设该表已在（``agent_relations`` 已有父子边），但仓库内目前
    **没有**这张表 —— 因此这里按列名探测，两种常见命名都认，都没有就降级。
    """
    cols = guard.table_columns(conn, "agent_relations")
    if not cols:
        return None
    for parent, child in (
        ("parent_uid", "child_uid"),
        ("parent", "child"),
        ("owner_uid", "agent_uid"),
    ):
        if parent in cols and child in cols:
            return parent, child
    return None


def _is_human(conn: sqlite3.Connection | None, uid: str) -> bool | None:
    """是否人类账号（``accounts`` → 身份账本 ``identities``）。查无此人 ⇒ ``None``。

    生产 ``flow.db`` 通常没有 ``accounts`` 表，人类身份在内核身份账本
    ``identities`` 里 —— 复用 :func:`subjects.resolve_account` 同一取数口径
    （不另造一份判断）。停用的人类账号不算有效审批人（``False``）。
    """
    from .subjects import resolve_account

    try:
        account = resolve_account(str(uid), conn=conn)
    except Exception:  # noqa: BLE001 - 账本读不动按未知（fail closed）
        return None
    if account is None:
        return None
    if str(account.kind or "").strip().lower() != "human":
        return False
    if account.status_known and not account.active:
        return False
    return True


# ── 读路径 ──

def role_of(
    uid: str, project_id: str, *, conn: sqlite3.Connection | None = None
) -> str | None:
    """主体在该项目的有效角色；无成员关系 / 已撤权 / 表缺失 ⇒ ``None``。"""
    if not uid or not project_id:
        return None
    conn, owned = _conn_or_none(conn)
    try:
        role, _ = _active_role_resolved(conn, project_id, str(uid))
        return role
    finally:
        if owned:
            guard.close_quietly(conn)


def has_role(
    uid: str,
    project_id: str,
    min_role: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> bool:
    """是否达到 ``min_role``。

    ⚠️ 验收独立性**不在**这里（设计 §5 约束 3）。角色够 ≠ 可以验收自己的交付 ——
    那是 :func:`acceptance_independence` 的判定。
    """
    need = ROLE_ORDER.get((min_role or "").strip().lower())
    if need is None:
        return False
    role = role_of(uid, project_id, conn=conn)
    if role is None:
        return False
    return ROLE_ORDER[role] >= need


def may(
    uid: str,
    project_id: str,
    action: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> Decision:
    """四级判定里的第 3 级：``project_authorized``（角色够不够）。

    非成员 ⇒ ``forbidden_project``（接口层按 404 呈现，避免探测）；
    角色不足 ⇒ ``forbidden_role``；未知 action ⇒ ``unknown_action``（fail closed）。
    表不存在 ⇒ ``authz_unavailable``，同样拒绝（鉴权 fail closed）。
    """
    act = (action or "").strip()
    if not uid or not project_id or not act:
        return Decision(False, CODE_INVALID_ARGUMENT, "")
    need_role = ACTION_MIN_ROLE.get(act)
    if need_role is None:
        return Decision(False, CODE_UNKNOWN_ACTION, "")

    conn, owned = _conn_or_none(conn)
    try:
        role, present = _active_role_resolved(conn, str(project_id), str(uid))
        if not present:
            return Decision(False, CODE_AUTHZ_UNAVAILABLE, "", f"action={act}")
        if role is None:
            return Decision(False, CODE_FORBIDDEN_PROJECT, "", f"action={act}")
        if ROLE_ORDER[role] < ROLE_ORDER[need_role]:
            return Decision(
                False, CODE_FORBIDDEN_ROLE, role, f"action={act} need={need_role}"
            )
        return Decision(True, "", role, f"action={act}")
    finally:
        if owned:
            guard.close_quietly(conn)


# ── own / assignee 条件层（0.4.0 · #265）─────────────────────────────────
#
# 很薄的一层：角色门槛之外再问一句「这件事是不是你的」。条件只读、不写库、
# fail closed（表缺失 / Issue 不在 / 归属读不到 ⇒ 拒）。拒绝码沿用
# ``forbidden_role``（403）—— 对外与「角色不够」同形，不泄露「这条单归谁」。


def _issue_assignee(
    conn: sqlite3.Connection | None, issue_id: str, project_id: str
) -> tuple[bool, str]:
    """读 Issue 的当前经办人。返回 ``(Issue 可见且属于该项目, assignee)``。"""
    if conn is None or not issue_id or not guard.has_table(conn, "issues"):
        return False, ""
    columns = guard.table_columns(conn, "issues")
    alive = " AND deleted_at_ms IS NULL" if "deleted_at_ms" in columns else ""
    row = _query_one(
        conn,
        f"SELECT assignee, project_id FROM issues WHERE id = ?{alive}",
        (str(issue_id),),
    )
    if row is None:
        return False, ""
    owner_project = str(row[1] or "").strip()
    if project_id and owner_project != str(project_id):
        return False, ""
    return True, str(row[0] or "").strip()


def _holds_active_claim(
    conn: sqlite3.Connection | None, issue_id: str, uid: str, now_ms: int
) -> bool:
    """``uid`` 是否持有该 Issue 下任一**活跃** Task claim（租约未过期）。

    与 :func:`shepherd.flow.subjects.active_claim` 同一口径（同一份 SQL 片段
    :func:`shepherd.flow.claim_lease_expiry.active_claim_where`）：``state='active'``，
    ``claim_lease_expiry='lazy'`` 时还要 ``lease_expires_at_ms > now``；
    ``off``（默认）时租约不参与判定。
    """
    if conn is None or not issue_id or not uid:
        return False
    if not guard.has_table(conn, "task_claims") or not guard.has_table(conn, "flow_tasks"):
        return False
    try:
        lazy = claim_lease_store.issue_lease_expires_implicitly(conn, str(issue_id))
        clause, clause_args = claim_lease_store.active_claim_where(
            lazy=lazy, alias="c", now_ms=int(now_ms)
        )
        row = conn.execute(
            "SELECT 1 FROM task_claims c JOIN flow_tasks t ON t.id = c.task_id "
            f"WHERE t.issue_id = ? AND c.uid = ? AND {clause} LIMIT 1",
            (str(issue_id), str(uid), *clause_args),
        ).fetchone()
    except Exception:  # noqa: BLE001 - 脏表按「没有有效 claim」（fail closed）
        return False
    return row is not None


#: 公开别名（0.6.0 · #407 M1b）：``controller`` 的 ``handler`` 角色判定复用同一口径。
holds_active_claim = _holds_active_claim


def _is_task_assignee(
    conn: sqlite3.Connection | None, task_id: str, issue_id: str, uid: str
) -> bool:
    """``uid`` 是不是 ``task_id`` 那条 Task 的当前 ``assignee``（0.5.3 · #401）。

    三条 fail closed 纪律：

    * ``task_id`` 空 / 表缺失 / 查询异常 ⇒ ``False``（不猜「大概是你的」）；
    * Task 必须**属于 ``issue_id`` 那条 Issue** —— 传错 issue 时不能被别的 Issue
      下的同 uid assignee 满足条件（条件判定要落到同一个对象上）；
    * ``assignee`` 空串（未派 / 已 decline）与「派给了别人」同判：都不是你。
    """
    if conn is None or not task_id or not issue_id or not uid:
        return False
    if not guard.has_table(conn, "flow_tasks"):
        return False
    row = _query_one(
        conn,
        "SELECT assignee, issue_id FROM flow_tasks WHERE id = ?",
        (str(task_id),),
    )
    if row is None:
        return False
    if str(row[1] or "").strip() != str(issue_id).strip():
        return False
    assignee = str(row[0] or "").strip()
    return bool(assignee) and assignee == str(uid).strip()


def _issue_slot_uid(
    conn: sqlite3.Connection | None,
    issue_id: str,
    project_id: str,
    column: str,
) -> str:
    """读 Issue 上的一个**责任槽位**（``reviewer_uid`` / ``qa_uid`` / ``owner``）。

    三条 fail closed 纪律（与 :func:`own_condition` 同一口径）：槽位列不存在 /
    Issue 不存在 / Issue 不在 ``project_id`` 里 ⇒ 返回空串（判「不是你的」，
    不猜「大概是你」）。``column`` 只允许来自 :data:`SLOT_RESPONSIBILITY_ACTIONS`
    的取值，不接调用方自由文本。
    """
    if conn is None or not issue_id or not column:
        return ""
    if not guard.has_table(conn, "issues"):
        return ""
    columns = guard.table_columns(conn, "issues")
    if column not in columns:
        return ""
    alive = " AND deleted_at_ms IS NULL" if "deleted_at_ms" in columns else ""
    row = _query_one(
        conn,
        f"SELECT {column}, project_id FROM issues WHERE id = ?{alive}",
        (str(issue_id),),
    )
    if row is None:
        return ""
    if project_id and str(row[1] or "").strip() != str(project_id):
        return ""
    return str(row[0] or "").strip()


def own_condition(
    uid: str,
    project_id: str,
    action: str,
    *,
    issue_id: str,
    task_id: str = "",
    conn: sqlite3.Connection | None = None,
    now_ms: int | None = None,
) -> Decision:
    """own / assignee **条件检查**（角色门槛之外的第二个判据）。

    条件口径（``docs/design/work-item-status-and-roles.md`` §七）：

    - ``issue:start_own`` / ``issue:resolve_own``：当前 Issue Assignee，
      或持有该 Issue 下任一活跃 Task claim；
    - ``issue:append_task_own`` / ``task:cancel_own`` / ``task:refuse_own``
      （0.4.0 · #284）：同上（当前 Issue Assignee 或活跃 Task claim holder）；
    - ``task:update_own``（0.5.3 · #401，改 Task 的 title）：同上，**另加**
      「``task_id`` 那条 Task 的当前 assignee」（``TASK_ASSIGNEE_GRANTED_ACTIONS``）——
      派给自己的活自己改字，不必等 Issue 经办人换人；
    - ``issue:review_own`` / ``issue:qa_own``（0.5.4 · #406）：只看**责任槽位** ——
      当前 ``issues.reviewer_uid`` / ``issues.qa_uid`` 是不是我（``SLOT_RESPONSIBILITY_ACTIONS``）。
      不看经办人、不看 Task claim（维护者及以上不走这里，走 ``issue:gate_decide``）；
    - ``issue:assign_own``：当前 Issue Assignee（转交）。

    只判条件，不判角色（角色门槛由 :func:`may` / ``ACTION_MIN_ROLE`` 判，
    组合入口见 :func:`may_own`）。``issue:assign_own`` **不**接受 claim 持有人；
    未登记的 action 一律 :data:`CODE_UNKNOWN_ACTION`（fail closed）。
    ``task_id`` 缺省 = 不查 Task 级身份（老调用点行为逐字不变）。
    """
    act = str(action or "").strip()
    if act not in OWN_CONDITION_ACTIONS:
        return Decision(False, CODE_UNKNOWN_ACTION, "", f"action={act}")
    target = str(uid or "").strip()
    issue_s = str(issue_id or "").strip()
    if not target or not issue_s:
        return Decision(False, CODE_INVALID_ARGUMENT, "", f"action={act}")

    conn, owned = _conn_or_none(conn)
    try:
        visible, assignee = _issue_assignee(conn, issue_s, str(project_id or ""))
        if not visible:
            return Decision(
                False, CODE_FORBIDDEN_ROLE, "", f"action={act} issue 不在该项目"
            )
        slot_column = SLOT_RESPONSIBILITY_ACTIONS.get(act)
        if slot_column is not None:
            holder = _issue_slot_uid(conn, issue_s, str(project_id or ""), slot_column)
            if holder and holder == target:
                return Decision(True, "", "", f"action={act} {slot_column}")
            return Decision(
                False,
                CODE_FORBIDDEN_ROLE,
                "",
                f"action={act} 非当前 {slot_column}",
            )
        if assignee and assignee == target:
            return Decision(True, "", "", f"action={act} assignee")
        if act in TASK_ASSIGNEE_GRANTED_ACTIONS and _is_task_assignee(
            conn, str(task_id or "").strip(), issue_s, target
        ):
            return Decision(True, "", "", f"action={act} task_assignee")
        if act not in CLAIM_GRANTED_ACTIONS:
            return Decision(
                False, CODE_FORBIDDEN_ROLE, "", f"action={act} 非当前经办人"
            )
        now = int(now_ms if now_ms is not None else guard.now_ms())
        if _holds_active_claim(conn, issue_s, target, now):
            return Decision(True, "", "", f"action={act} active_claim")
        return Decision(
            False,
            CODE_FORBIDDEN_ROLE,
            "",
            f"action={act} 非经办人且无活跃 claim",
        )
    finally:
        if owned:
            guard.close_quietly(conn)


def may_own(
    uid: str,
    project_id: str,
    action: str,
    *,
    issue_id: str,
    task_id: str = "",
    conn: sqlite3.Connection | None = None,
    now_ms: int | None = None,
) -> Decision:
    """条件动作的完整双判：``may``（角色门槛）**且** :func:`own_condition`。

    ``role`` 字段带回角色判定的结果；任一关不过即拒（拒绝码原样透出）。
    """
    role_decision = may(uid, project_id, action, conn=conn)
    if not role_decision.allowed:
        return role_decision
    condition = own_condition(
        uid, project_id, action, issue_id=issue_id, task_id=task_id, conn=conn,
        now_ms=now_ms,
    )
    return Decision(
        condition.allowed,
        condition.code,
        role_decision.role,
        condition.detail,
    )


def owner_uid_of(uid: str, *, conn: sqlite3.Connection | None = None) -> str:
    """责任主体 uid；查不到 ⇒ **空串**（不取自身做默认值）。

    取数优先级（两条证据链，都是只读）：

    1. ``accounts.owner_uid`` —— 显式账号归属（牧笛侧身份账本，若可见）；
    2. ``agent_keys.owner_uid`` —— **凭据登记归属**（030 起；生产 ``flow.db``
       没有 ``accounts`` 表，这是唯一可用的那一份）。

    **不给默认值** —— 空串就是「归属不可得」，调用方必须自己 fail closed
    （:func:`acceptance_independence` 的严格路径即如此）。老令牌没登记归属 ⇒ 空串，
    绝不退化成 uid 级比较。
    """
    if not uid:
        return ""
    conn, owned = _conn_or_none(conn)
    try:
        account_owner = _owner_uid(conn, str(uid)) or ""
        if account_owner:
            return account_owner
        return credential_store.owner_uid_for(conn, str(uid))
    finally:
        if owned:
            guard.close_quietly(conn)


def is_sub_agent(
    granter_uid: str,
    subject_uid: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> bool:
    """``subject`` 是否是 ``granter`` 的子 agent（含传递闭包）。

    取数优先级：

    1. ``agent_relations``（设计假设已有的父子边）—— 逐层下钻，深度封顶 32
    2. 退而用 ``accounts.owner_uid``：被 granter 拥有的主体即其下属
    3. 两者都读不到 ⇒ ``False``（不知道就不拦，但这是**已知缺口**，
       写进 :func:`grant` 的审计 detail）
    """
    if not granter_uid or not subject_uid:
        return False

    conn, owned = _conn_or_none(conn)
    try:
        cols = _relation_parent_cols(conn)
        if cols is not None:
            parent_col, child_col = cols
            seen: set[str] = set()
            frontier = [str(granter_uid)]
            for _ in range(32):
                if not frontier:
                    break
                placeholders = ",".join("?" for _ in frontier)
                rows = []
                try:
                    rows = conn.execute(  # type: ignore[union-attr]
                        f"SELECT {child_col} FROM agent_relations "
                        f"WHERE {parent_col} IN ({placeholders})",
                        tuple(frontier),
                    ).fetchall()
                except Exception:
                    rows = []
                nxt: list[str] = []
                for row in rows:
                    child = str(row[0] or "").strip()
                    if not child or child in seen:
                        continue
                    if child == str(subject_uid):
                        return True
                    seen.add(child)
                    nxt.append(child)
                frontier = nxt

        # 关系表没有边 ≠ 不是子 agent：归属关系（accounts.owner_uid）是第二条证据链。
        # 设计文档假设 agent_relations 已有父子边，但仓库内目前没有这张表，
        # 因此这条兜底不是可选项。
        owner = _owner_uid(conn, str(subject_uid))
        return bool(owner) and owner == str(granter_uid)
    finally:
        if owned:
            guard.close_quietly(conn)


# ── 项目角色维度：归属判定与天花板（#354）────────────────────────────────


def owns_agent(
    actor_uid: str,
    subject_uid: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> bool:
    """``subject_uid`` 是否是 ``actor_uid`` 拥有的智能体（**归属关系**，不是子 agent 边）。

    #354：项目成员可以给自己拥有的智能体授不超过自身角色、也不超过其人类 owner 在
    本项目角色的项目角色。这里只回答「这个智能体的责任主体是不是调用者本人」——
    口径与 :func:`owner_uid_of` 一致（``accounts.owner_uid`` → ``agent_keys.owner_uid``），
    不取自身做默认值；查不到归属 ⇒ ``False``（fail closed，走既有拒绝路径）。
    """
    actor = str(actor_uid or "").strip()
    target = str(subject_uid or "").strip()
    if not actor or not target:
        return False
    conn, owned = _conn_or_none(conn)
    try:
        actor_c = _canonical_or_raw(actor, conn)
        target_c = _canonical_or_raw(target, conn)
        if not actor_c or not target_c or actor_c == target_c:
            return False
        owner = owner_uid_of(target_c, conn=conn)
        if not owner:
            return False
        return _canonical_or_raw(owner, conn) == actor_c
    finally:
        if owned:
            guard.close_quietly(conn)


def role_exceeds_owner(
    project_id: str,
    subject_uid: str,
    role: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> dict[str, str] | None:
    """项目角色天花板（#354）：agent subject 的请求角色不得超过其人类 owner 在本项目的角色。

    返回违规详情（``owner_uid`` / ``owner_role`` / ``requested_role`` / ``project_id``）；
    合规或不适用 ⇒ ``None``。边界与既有 owner ceiling（``subjects._check_project``）一致：

    - 人类 owner 在该项目**没有有效成员行** ⇒ 不设上限（没有可施加的上限）；
    - ``owner_uid_of`` 查不到归属（人类主体 / 老数据无归属）⇒ 不设上限。

    判据只看「agent 的归属主体是谁、他在本项目什么角色」，不依赖调用者是谁 ——
    任何调用者（含 owner 本人）把 agent 授到高于其人类 owner 的角色都会被拦。
    """
    normalized = str(role or "").strip().lower()
    rank = ROLE_ORDER.get(normalized)
    if rank is None:
        return None
    conn, owned = _conn_or_none(conn)
    try:
        owner = owner_uid_of(str(subject_uid or ""), conn=conn)
        if not owner:
            return None
        owner_role = role_of(owner, str(project_id or ""), conn=conn)
        if owner_role is None:
            return None
        if rank > ROLE_ORDER.get(owner_role, 0):
            return {
                "owner_uid": str(owner),
                "owner_role": str(owner_role),
                "requested_role": normalized,
                "project_id": str(project_id or ""),
            }
        return None
    finally:
        if owned:
            guard.close_quietly(conn)


# ── 验收独立性（单独一个函数，设计 §5 约束 3 / §8.2）──

def _subject_parts(subject: Any) -> tuple[str, str | None]:
    """接受 ``str`` 或任意带 ``uid`` / ``owner_uid`` 属性的对象。

    返回 ``(uid, owner_uid)``。``str`` 不携带归属 ⇒ ``owner_uid`` 恒为 ``None``
    （「不可得」，**不是**「等于 uid」）。
    """
    if subject is None:
        return "", None
    if isinstance(subject, str):
        return subject.strip(), None
    uid = str(getattr(subject, "uid", "") or "").strip()
    owner = getattr(subject, "owner_uid", None)
    owner_s = str(owner).strip() if owner else None
    return uid, owner_s


def acceptance_independence(
    submitter: Any,
    acceptor: Any,
    *,
    conn: sqlite3.Connection | None = None,
    allow_degraded: bool = False,
) -> Decision:
    """验收独立性判据 —— **owner 级**，不是角色级。

    判据（设计 §8.2）：验收人 uid ≠ 交付人 uid，**且** 两者 ``owner_uid`` 不同。

    只比 uid 不够：一个人可以开两个智能体，A 交付、B 验收，uid 不同但责任主体
    相同，等于自己验自己。因此这条判定**独立于角色** —— maintainer 有验收权，
    但若与交付人同 owner 仍然拒绝（``self_acceptance_denied``）。

    **fail-closed（批 1 收口）**：

    - 主体必须**自带** ``owner_uid``。``str`` 入参不携带归属 ⇒ 直接拒
      （``owner_unknown``）—— 不再「传字符串就静默退化成 uid 比较」。
    - 任一方 ``owner_uid`` 不可得 ⇒ 拒（``owner_unknown``），**不**取自身当默认值，
      **不**退化成 uid 级比较。
    - 严格路径**不查库**：``accounts`` 表在牧笛库，``flow.db`` 里通常没有；
      查库兜底只会把「不可得」伪装成「查过了」。归属由调用方（已验主体，
      见 ``flow/subjects.py``）解析后随主体传入。

    ``allow_degraded=True`` **仅供单元测试与离线分析**；生产路径禁止传 True。
    它允许用 ``accounts.owner_uid`` 查库补全，仍补不全时按 uid 级比较放行 ——
    这正是本批要关掉的 fail-open，留这个开关只为让旧行为的对照实验可复现
    （``Decision.detail`` 会写死降级标记）。
    """
    submitter_uid, submitter_owner = _subject_parts(submitter)
    acceptor_uid, acceptor_owner = _subject_parts(acceptor)
    if not submitter_uid or not acceptor_uid:
        return Decision(False, CODE_INVALID_ARGUMENT, "")
    if submitter_uid == acceptor_uid:
        return Decision(False, CODE_SELF_ACCEPTANCE_DENIED, "", "same uid")

    if not allow_degraded:
        missing = [
            f"{label}={uid}"
            for label, uid, owner in (
                ("submitter", submitter_uid, submitter_owner),
                ("acceptor", acceptor_uid, acceptor_owner),
            )
            if not owner
        ]
        if missing:
            return Decision(
                False, CODE_OWNER_UNKNOWN, "", "owner_uid 不可得: " + ",".join(missing)
            )
        if submitter_owner == acceptor_owner:
            return Decision(
                False,
                CODE_SELF_ACCEPTANCE_DENIED,
                "",
                f"same owner_uid={submitter_owner}",
            )
        return Decision(True, "", "", "owner level ok")

    # ── 以下为显式 opt-in 的 degraded 路径（仅测试 / 离线分析）──
    conn, owned = _conn_or_none(conn)
    try:
        if not submitter_owner:
            submitter_owner = _owner_uid(conn, submitter_uid)
        if not acceptor_owner:
            acceptor_owner = _owner_uid(conn, acceptor_uid)
        if submitter_owner and acceptor_owner:
            if submitter_owner == acceptor_owner:
                return Decision(
                    False,
                    CODE_SELF_ACCEPTANCE_DENIED,
                    "",
                    f"same owner_uid={submitter_owner}（degraded）",
                )
            return Decision(
                True, "", "", "owner level ok（degraded：owner_uid 由 accounts 补全）"
            )
        # 补不全 ⇒ 按 uid 级比较（uid 已确认不同）⇒ 放行，但降级标记写死在 detail 里。
        return Decision(
            True, "", "", "（degraded：owner_uid 不可得，退化为 uid 级比较）"
        )
    finally:
        if owned:
            guard.close_quietly(conn)


# ── 写路径（授予 / 提议 / 批准）──

def _require_params(project_id: str, subject_uid: str, role: str, actor: str) -> str:
    if not project_id or not subject_uid or not role or not actor:
        raise AuthzError(CODE_INVALID_ARGUMENT, "project_id/subject_uid/role/actor 必填")
    normalized = role.strip().lower()
    if normalized not in ROLE_ORDER:
        raise AuthzError(CODE_INVALID_ROLE, f"unknown role={role!r}")
    return normalized


def _guarded_upsert_membership(
    conn: sqlite3.Connection, project_id: str, subject_uid: str, role: str, granted_by: str
) -> None:
    """有效成员记录存在则改角色，否则插新行（撤权的旧行保留，作为历史）。

    #149：``subject_uid`` 已由调用方归一到 canonical UID。命中 legacy active 行
    （行上存的是旧标识、canonical 归一到同一 uid）时**原地 canonical 化**：
    保留 member id（不另插一条 canonical 行、也不留下 active legacy 行）；
    若 canonical 行已存在，则更新它并把 legacy 副本撤销（合并，避免重复 active 行）。
    """
    rows = _active_member_rows_for(conn, str(project_id), str(subject_uid))
    exact = next(
        (r for r in rows if str(r[1] or "").strip() == str(subject_uid)), None
    )
    legacy = [
        r for r in rows if str(r[1] or "").strip() != str(subject_uid)
    ]
    # 版本单调：``granted_at_ms`` 是对外成员投影的 ``revision``（条件写入 /
    # If-Match 的比对值）。同毫秒内连续两次变更若共用同一个时间戳，客户端拿
    # 上一次的 revision 就会误判为「没过期」。因此新值至少比历史最大值大 1。
    hist = _query_one(
        conn,
        "SELECT MAX(granted_at_ms) FROM project_members "
        "WHERE project_id = ? AND uid = ?",
        (str(project_id), str(subject_uid)),
    )
    prev_max = int(hist[0]) if hist is not None and hist[0] is not None else 0
    for item in rows:
        prev_max = max(prev_max, int(item[4] or 0))
    ts = max(guard.now_ms(), prev_max + 1)
    if exact is not None:
        conn.execute(
            "UPDATE project_members SET role = ?, granted_by = ?, granted_at_ms = ? WHERE id = ?",
            (role, granted_by, ts, int(exact[0])),
        )
        for item in legacy:
            conn.execute(
                "UPDATE project_members SET revoked_at_ms = ?, revoked_by = ? WHERE id = ?",
                (ts, granted_by, int(item[0])),
            )
        return
    if legacy:
        # 多条 legacy 副本归一后指向同一个人：保留角色最高（并列取最近授予）的一条原地升级
        keep = max(
            legacy,
            key=lambda r: (
                ROLE_ORDER.get(str(r[2] or "").strip().lower(), 0),
                int(r[4] or 0),
            ),
        )
        conn.execute(
            "UPDATE project_members SET uid = ?, role = ?, granted_by = ?, "
            "granted_at_ms = ? WHERE id = ?",
            (str(subject_uid), role, granted_by, ts, int(keep[0])),
        )
        for item in legacy:
            if int(item[0]) == int(keep[0]):
                continue
            conn.execute(
                "UPDATE project_members SET revoked_at_ms = ?, revoked_by = ? WHERE id = ?",
                (ts, granted_by, int(item[0])),
            )
        return
    conn.execute(
        "INSERT INTO project_members (project_id, uid, role, granted_by, granted_at_ms, "
        "revoked_at_ms, revoked_by) VALUES (?, ?, ?, ?, ?, NULL, '')",
        (str(project_id), str(subject_uid), role, granted_by, ts),
    )


def permitted_actions_for_role(role: str) -> list[str]:
    """该角色当前允许的动作名（从 ``ACTION_MIN_ROLE`` 推导，供成员投影使用）。"""
    rank = ROLE_ORDER.get(str(role or "").strip().lower())
    if rank is None:
        return []
    return sorted(
        action
        for action, need in ACTION_MIN_ROLE.items()
        if ROLE_ORDER.get(str(need), 999) <= rank
    )


def list_members(project_id: str, *, conn: sqlite3.Connection | None = None) -> list[dict]:
    """项目当前有效成员（撤销历史不返回）。"""
    conn, owned = _conn_or_none(conn)
    try:
        if conn is None or not guard.has_table(conn, "project_members"):
            raise AuthzError(CODE_AUTHZ_UNAVAILABLE, "project_members 表不存在")
        rows = conn.execute(
            "SELECT uid, role, granted_by, granted_at_ms FROM project_members"
            " WHERE project_id = ? AND revoked_at_ms IS NULL ORDER BY granted_at_ms",
            (str(project_id),),
        ).fetchall()
        return [
            {"uid": str(r[0]), "role": str(r[1]), "granted_by": str(r[2]),
             "granted_at_ms": int(r[3])}
            for r in rows
        ]
    finally:
        if owned:
            guard.close_quietly(conn)


def revoke_member(
    project_id: str, subject_uid: str, *, revoked_by: str,
    conn: sqlite3.Connection | None = None,
    event_extra: dict[str, Any] | None = None,
) -> bool:
    """撤销成员资格（保留历史行）。最后一个 owner 不许撤 —— 否则项目再也没人能授权。"""
    if not project_id or not subject_uid or not revoked_by:
        raise AuthzError(CODE_INVALID_ARGUMENT, "project_id/subject_uid/revoked_by 必填")
    conn, owned = _conn_or_none(conn)
    try:
        if conn is None or not guard.has_table(conn, "project_members"):
            raise AuthzError(CODE_AUTHZ_UNAVAILABLE, "project_members 表不存在")
        target = _resolve_member_subject(subject_uid, conn)
        rows = _active_member_rows_for(conn, str(project_id), target)
        row = rows[0] if rows else None
        if row is None:
            return False
        old_role = str(row[2] or "")
        if old_role == "owner":
            # 同一 canonical 目标的 legacy 副本不算「另一个人」——按 canonical 排除
            other_owners = conn.execute(
                "SELECT id, uid FROM project_members WHERE project_id = ?"
                " AND role = 'owner' AND revoked_at_ms IS NULL",
                (str(project_id),),
            ).fetchall()
            others = [
                r
                for r in other_owners
                if int(r[0]) != int(row[0])
                and _canonical_member_uid(str(r[1] or ""), conn) != target
            ]
            if not others:
                raise AuthzError(CODE_LAST_OWNER, "不能撤销最后一个 owner（项目会失去授权能力）")
        conn.execute(
            "UPDATE project_members SET revoked_at_ms = ?, revoked_by = ? WHERE id = ?",
            (guard.now_ms(), str(revoked_by), int(row[0])),
        )
        revoked_payload: dict[str, Any] = {
            "subject_uid": str(target),
            "uid": str(target),
            "role": old_role,
            "revoked_by": str(revoked_by),
        }
        if event_extra:
            revoked_payload.update(event_extra)
        _emit_member_event(
            conn,
            EVENT_MEMBER_REVOKED,
            project_id,
            actor=str(revoked_by),
            payload=revoked_payload,
        )
        if owned:
            conn.commit()
        return True
    finally:
        if owned:
            guard.close_quietly(conn)


def bootstrap_members(
    project_id: str,
    members: Iterable[tuple[str, str]],
    *,
    granted_by: str = "bootstrap",
    conn: sqlite3.Connection | None = None,
) -> None:
    """**建项目时的一次性成员初始化**：仅当项目当前没有任何有效成员时可用。

    为什么需要「绕过 grant」：grant 有两条前提 —— 授予者必须是成员、不可授给
    自己的子 agent。新建项目两条都不成立（还没有成员；AI 往往是批准人的子 agent），
    于是「谁来当第一个 owner」无人可判。这里把**创建动作本身**当作凭据：
    项目刚被创建，创建者即 owner，同时可写入创建它的 AI（maintainer）。

    成员一旦存在，就必须走 :func:`grant` / :func:`propose_grant` + 人类批准。
    """
    rows = [(str(uid).strip(), str(role).strip().lower()) for uid, role in members]
    if not project_id or not rows:
        raise AuthzError(CODE_INVALID_ARGUMENT, "project_id/members 必填")
    for uid, role in rows:
        if not uid:
            raise AuthzError(CODE_INVALID_ARGUMENT, "成员 uid 不能为空")
        if role not in ROLE_ORDER:
            raise AuthzError(CODE_INVALID_ROLE, f"unknown role={role!r}")

    conn, owned = _conn_or_none(conn)
    try:
        if conn is None or not guard.has_table(conn, "project_members"):
            raise AuthzError(CODE_AUTHZ_UNAVAILABLE, "project_members 表不存在")
        count = conn.execute(
            "SELECT COUNT(*) FROM project_members WHERE project_id = ? AND revoked_at_ms IS NULL",
            (str(project_id),),
        ).fetchone()[0]
        if int(count) > 0:
            raise AuthzError(
                CODE_ALREADY_INITIALIZED,
                "项目已有成员，不能再走初始化；请用 grant",
            )
        # #149：成员标识先归一到 canonical UID（owner / 代建 AI 同一条路）。
        # 归一后撞到同一个人的，合并成一行（保留较高角色），不留重复 active 行。
        merged: dict[str, str] = {}
        order: list[str] = []
        for raw_uid, role in rows:
            canonical = _resolve_member_subject(raw_uid, conn)
            if canonical not in merged:
                merged[canonical] = role
                order.append(canonical)
                continue
            if ROLE_ORDER[role] > ROLE_ORDER[merged[canonical]]:
                merged[canonical] = role
        ts = guard.now_ms()
        for uid in order:
            role = merged[uid]
            conn.execute(
                "INSERT INTO project_members (project_id, uid, role, granted_by, granted_at_ms,"
                " revoked_at_ms, revoked_by) VALUES (?, ?, ?, ?, ?, NULL, '')",
                (str(project_id), uid, role, str(granted_by), ts),
            )
            _emit_member_event(
                conn,
                EVENT_MEMBER_GRANTED,
                project_id,
                actor=str(granted_by),
                payload={
                    "subject_uid": uid,
                    "uid": uid,
                    "role": role,
                    "granted_by": str(granted_by),
                    "source": "bootstrap",
                },
            )
        if owned:
            conn.commit()  # type: ignore[union-attr]
    finally:
        if owned:
            guard.close_quietly(conn)


def bootstrap_owner(
    project_id: str, subject_uid: str, *, granted_by: str = "bootstrap",
    conn: sqlite3.Connection | None = None,
) -> None:
    """**首个 owner 初始化**：仅当项目当前没有任何有效成员时可用。

    这是「先把钥匙交出去」的一次性动作，绕过 grant 的「授予者必须是成员」前提；
    但只在空项目上成立 —— 成员一旦存在，就必须走 grant / propose+approve。
    """
    bootstrap_members(
        project_id, [(subject_uid, "owner")], granted_by=granted_by, conn=conn
    )


def grant(
    project_id: str,
    subject_uid: str,
    role: str,
    *,
    granted_by: str,
    conn: sqlite3.Connection | None = None,
    event_extra: dict[str, Any] | None = None,
    allow_own_agent: bool = False,
) -> None:
    """授予（或改）项目角色。四条硬约束在这里落地。

    拒绝一律抛 :class:`AuthzError`（``code`` 稳定）：

    - ``forbidden_role`` —— 授予角色高于自己的角色
    - ``self_escalation`` —— 授给自己
    - ``grant_to_sub_agent`` —— 授给自己的子 agent（复用 ``agent_relations``，
      缺表时退用 ``accounts.owner_uid``）
    - ``pending_human_approval`` —— ``owner`` 只能走
      :func:`propose_grant` + 人类 :func:`approve_grant`
    - ``authz_unavailable`` —— ``project_members`` 表不存在（写路径不静默）

    ``allow_own_agent=True``（#354）只给「成员给自己拥有的智能体授项目角色」这一条
    受天花板约束的成员写路径用：调用方已确认目标是调用者拥有的智能体、请求角色不超过
    调用者角色。默认 ``False`` —— 其余调用点（CLI / 邀请等）逐字不变。
    """
    target_role = _require_params(project_id, subject_uid, role, granted_by)
    if target_role == "owner":
        raise AuthzError(
            CODE_PENDING_HUMAN_APPROVAL,
            "owner 授予需人类二次确认：先 propose_grant，再由人类 approve_grant",
        )

    conn, owned = _conn_or_none(conn)
    try:
        if conn is None or not guard.has_table(conn, "project_members"):
            raise AuthzError(CODE_AUTHZ_UNAVAILABLE, "project_members 表不存在")
        target = _resolve_member_subject(subject_uid, conn)
        actor = str(granted_by)
        actor_canonical = _canonical_or_raw(actor, conn)
        if target == actor_canonical:
            raise AuthzError(CODE_SELF_ESCALATION, "不可自我提权")

        granter_role, _ = _active_role_resolved(conn, str(project_id), actor)
        if granter_role is None:
            raise AuthzError(CODE_FORBIDDEN_PROJECT, "授予者不是该项目成员")
        if ROLE_ORDER[granter_role] < ROLE_ORDER[target_role]:
            raise AuthzError(
                CODE_FORBIDDEN_ROLE,
                f"授予角色 {target_role} 高于自己的角色 {granter_role}",
            )
        if not allow_own_agent and is_sub_agent(actor_canonical, target, conn=conn):
            raise AuthzError(CODE_GRANT_TO_SUB_AGENT, "不可授给自己的子 agent")

        old_role, _ = _active_role_resolved(conn, str(project_id), target)
        _guarded_upsert_membership(
            conn, str(project_id), target, target_role, actor
        )
        _emit_membership_change(
            conn,
            str(project_id),
            target,
            old_role,
            target_role,
            actor=actor,
            extra=event_extra,
        )
        if owned:
            conn.commit()  # type: ignore[union-attr]
    finally:
        if owned:
            guard.close_quietly(conn)


def propose_grant(
    project_id: str,
    subject_uid: str,
    role: str,
    *,
    proposed_by: str,
    reason: str = "",
    conn: sqlite3.Connection | None = None,
    allow_own_agent: bool = False,
) -> str:
    """提议授予（``owner`` 的必经路径）。返回 ``pending_grants.id``。

    约束与 :func:`grant` 相同（不超过自己 / 不授自己 / 不授子 agent），
    但**不落成员表** —— 只有人类批准后才生效。
    ``pending_grants`` 表不存在 ⇒ ``AuthzError(authz_unavailable)``。
    ``allow_own_agent=True``（#354）同 :func:`grant`：只给成员给自己拥有的智能体
    授项目角色的受天花板约束路径用，默认 ``False``（既有行为不变）。
    """
    target_role = _require_params(project_id, subject_uid, role, proposed_by)
    conn, owned = _conn_or_none(conn)
    try:
        if conn is None or not guard.has_table(conn, "pending_grants"):
            raise AuthzError(CODE_AUTHZ_UNAVAILABLE, "pending_grants 表不存在")
        target = _resolve_member_subject(subject_uid, conn)
        proposer_canonical = _canonical_or_raw(str(proposed_by), conn)
        if target == proposer_canonical:
            raise AuthzError(CODE_SELF_ESCALATION, "不可自我提权")

        proposer_role, present = _active_role_resolved(
            conn, str(project_id), str(proposed_by)
        )
        if not present:
            raise AuthzError(CODE_AUTHZ_UNAVAILABLE, "project_members 表不存在")
        if proposer_role is None:
            raise AuthzError(CODE_FORBIDDEN_PROJECT, "提议者不是该项目成员")
        # ``owner`` 可由 maintainer（以及 owner）提议 —— 审批边界仍是人类
        # （``approve_grant`` 要求 active human 且不得自批）。其余角色受角色天花板约束。
        ceiling_role = "maintainer" if target_role == "owner" else target_role
        if ROLE_ORDER[proposer_role] < ROLE_ORDER[ceiling_role]:
            raise AuthzError(
                CODE_FORBIDDEN_ROLE,
                f"提议角色 {target_role} 高于自己的角色 {proposer_role}",
            )
        if not allow_own_agent and is_sub_agent(proposer_canonical, target, conn=conn):
            raise AuthzError(CODE_GRANT_TO_SUB_AGENT, "不可提议授予自己的子 agent")

        grant_id = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO pending_grants (id, project_id, subject_uid, target_role, "
            "proposed_by, reason, state, created_at_ms, decided_at_ms, decided_by) "
            "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, NULL, '')",
            (
                grant_id,
                str(project_id),
                target,
                target_role,
                str(proposed_by),
                str(reason or ""),
                guard.now_ms(),
            ),
        )
        _emit_member_event(
            conn,
            EVENT_MEMBER_PROPOSED,
            project_id,
            actor=str(proposed_by),
            payload={
                "grant_id": grant_id,
                "subject_uid": target,
                "uid": target,
                "role": target_role,
                "proposed_by": str(proposed_by),
                "reason": str(reason or ""),
            },
        )
        if owned:
            conn.commit()  # type: ignore[union-attr]
        return grant_id
    finally:
        if owned:
            guard.close_quietly(conn)


def approve_grant(
    grant_id: str,
    *,
    approved_by: str,
    conn: sqlite3.Connection | None = None,
    event_extra: dict[str, Any] | None = None,
) -> None:
    """人类批准一条 pending 授予并落地为成员角色。

    拒绝码：``grant_not_found`` / ``grant_closed`` / ``self_approval``
    （提议者不得自批）/ ``pending_human_approval``（``owner`` 必须人类批准，
    身份不可知时 fail closed）。

    ``owner`` 的批准**不受角色天花板限制**（人类可能不是项目成员），
    但仍禁止自批与授给子 agent。
    """
    if not grant_id or not approved_by:
        raise AuthzError(CODE_INVALID_ARGUMENT, "grant_id/approved_by 必填")
    conn, owned = _conn_or_none(conn)
    try:
        if conn is None or not guard.has_table(conn, "pending_grants"):
            raise AuthzError(CODE_AUTHZ_UNAVAILABLE, "pending_grants 表不存在")
        row = _query_one(
            conn,
            "SELECT project_id, subject_uid, target_role, proposed_by, state "
            "FROM pending_grants WHERE id = ?",
            (str(grant_id),),
        )
        if row is None:
            raise AuthzError(CODE_GRANT_NOT_FOUND, f"grant_id={grant_id}")
        project_id, subject_uid, target_role, proposed_by, state = (
            str(row[0]),
            str(row[1]),
            str(row[2]),
            str(row[3]),
            str(row[4]),
        )
        if state != "pending":
            raise AuthzError(CODE_GRANT_CLOSED, f"state={state}")
        raw_approver = str(approved_by)
        approver_canonical = _canonical_or_raw(raw_approver, conn)
        proposer_canonical = _canonical_or_raw(proposed_by, conn)
        from . import subjects as _subjects

        if (
            raw_approver == proposed_by
            or approver_canonical == proposer_canonical
            or _subjects.same_human(approver_canonical, proposer_canonical)
        ):
            raise AuthzError(CODE_SELF_APPROVAL, "提议者不得自批")

        target = _resolve_member_subject(subject_uid, conn)
        old_role, _ = _active_role_resolved(conn, project_id, target)
        if target_role == "owner":
            if not _is_human(conn, approver_canonical):
                raise AuthzError(
                    CODE_PENDING_HUMAN_APPROVAL,
                    "owner 授予必须由人类账号批准（身份不可知时 fail closed）",
                )
            _guarded_upsert_membership(
                conn, project_id, target, target_role, str(approved_by)
            )
            # owner 分支不走 grant()：这里补成员变更事件（带 grant_id），
            # 只订阅 member.granted / member.role_changed 的消费者不会漏掉 owner 批准。
            owner_extra = {
                "grant_id": str(grant_id),
                "proposed_by": proposed_by,
                "approved_by": str(approved_by),
            }
            if event_extra:
                owner_extra.update(event_extra)
            _emit_membership_change(
                conn,
                project_id,
                target,
                old_role,
                target_role,
                actor=str(approved_by),
                extra=owner_extra,
            )
        else:
            # 非 owner：按常规四条约束落地（grant 自己发成员变更事件，不重复发）
            grant_extra = {
                "grant_id": str(grant_id),
                "proposed_by": proposed_by,
                "approved_by": str(approved_by),
            }
            if event_extra:
                grant_extra.update(event_extra)
            grant(
                project_id,
                target,
                target_role,
                granted_by=str(approved_by),
                conn=conn,
                event_extra=grant_extra,
            )

        conn.execute(  # type: ignore[union-attr]
            "UPDATE pending_grants SET state = 'approved', decided_at_ms = ?, "
            "decided_by = ? WHERE id = ? AND state = 'pending'",
            (guard.now_ms(), str(approved_by), str(grant_id)),
        )
        _emit_member_event(
            conn,
            EVENT_MEMBER_APPROVED,
            project_id,
            actor=str(approved_by),
            payload={
                "grant_id": str(grant_id),
                "subject_uid": target,
                "uid": target,
                "role": target_role,
                "from_role": str(old_role or ""),
                "to_role": target_role,
                "proposed_by": proposed_by,
                "approved_by": str(approved_by),
            },
        )
        if owned:
            conn.commit()  # type: ignore[union-attr]
    finally:
        if owned:
            guard.close_quietly(conn)


def _is_unrecognized_owner(conn: sqlite3.Connection, uid: str) -> bool:
    """当前 owner 是否「不可认证」：``cli:`` 前缀，或身份账本里查不到 / 非 active。"""
    if str(uid or "").strip().startswith("cli:"):
        return True
    from .subjects import resolve_account

    try:
        account = resolve_account(str(uid), conn=conn)
    except Exception:  # noqa: BLE001 - 账本读不动按不可认证
        return True
    if account is None:
        return True
    if not account.status_known or not account.active:
        return True
    return False


def _require_active_human(conn: sqlite3.Connection, uid: str, *, action: str) -> None:
    """owner 级操作的人类审批边界：必须在账本里且是 active human。"""
    from .subjects import resolve_account

    try:
        account = resolve_account(str(uid), conn=conn)
    except Exception as exc:  # noqa: BLE001 - 账本读不动 fail closed
        raise AuthzError(
            CODE_PENDING_HUMAN_APPROVAL,
            f"{action} 必须由身份账本中的 active human 执行（账本不可读）",
        ) from exc
    if (
        account is None
        or str(account.kind or "").strip().lower() != "human"
        or not account.status_known
        or not account.active
    ):
        raise AuthzError(
            CODE_PENDING_HUMAN_APPROVAL,
            f"{action} 必须由身份账本中的 active human 执行（agent / 未知账号 / cli: 都不算）",
        )


def repair_owner(
    project_id: str,
    stale_owner_uid: str,
    new_owner_uid: str,
    *,
    repaired_by: str,
    conn: sqlite3.Connection | None = None,
) -> None:
    """处置不可认证的历史 owner（``cli:<OS user>`` / 非 active 账号）。

    只在同一事务里撤销旧 owner 并授予新 owner，并写 ``member.revoked`` +
    ``member.granted``（新成员）或 ``member.role_changed``（已是成员）事件。

    边界（缺一条都会被绕过）：

    - ``repaired_by`` 必须是身份账本里的 active human（``cli:`` owner 不算人类审批人）；
    - ``new_owner_uid`` 必须是身份账本里的 active 账号；
    - 只允许修复**当前 active owner** 中的不可认证账号：正常 owner 不得被任意覆盖。
    """
    stale = str(stale_owner_uid or "").strip()
    new = str(new_owner_uid or "").strip()
    by = str(repaired_by or "").strip()
    if not project_id or not stale or not new or not by:
        raise AuthzError(
            CODE_INVALID_ARGUMENT, "project_id/from/to/by 必填"
        )
    if stale == new:
        raise AuthzError(CODE_INVALID_ARGUMENT, "from 与 to 不能是同一个 uid")
    conn, owned = _conn_or_none(conn)
    try:
        if conn is None or not guard.has_table(conn, "project_members"):
            raise AuthzError(CODE_AUTHZ_UNAVAILABLE, "project_members 表不存在")
        _require_active_human(conn, by, action="owner repair")

        from .subjects import resolve_account

        try:
            target_account = resolve_account(new, conn=conn)
        except Exception:  # noqa: BLE001 - 账本读不动 fail closed
            target_account = None
        if (
            target_account is None
            or not target_account.status_known
            or not target_account.active
        ):
            raise AuthzError(
                CODE_TARGET_NOT_ACTIVE,
                f"新 owner 必须是身份账本中的 active 账号: {new}",
            )

        row = conn.execute(
            "SELECT id, role FROM project_members WHERE project_id = ? AND uid = ?"
            " AND revoked_at_ms IS NULL ORDER BY granted_at_ms DESC LIMIT 1",
            (str(project_id), stale),
        ).fetchone()
        if row is None or str(row[1]) != "owner":
            raise AuthzError(
                CODE_REPAIR_FORBIDDEN,
                f"{stale} 不是该项目当前 active owner",
            )
        if not _is_unrecognized_owner(conn, stale):
            raise AuthzError(
                CODE_REPAIR_FORBIDDEN,
                f"{stale} 是正常可认证 owner，不得被 repair 覆盖",
            )

        old_target_role, _ = _active_role_resolved(conn, str(project_id), new)
        now = guard.now_ms()
        conn.execute(
            "UPDATE project_members SET revoked_at_ms = ?, revoked_by = ? WHERE id = ?",
            (now, by, int(row[0])),
        )
        _emit_member_event(
            conn,
            EVENT_MEMBER_REVOKED,
            project_id,
            actor=by,
            payload={
                "subject_uid": stale,
                "uid": stale,
                "role": "owner",
                "revoked_by": by,
                "reason": "owner_repair",
                "replaced_by": new,
            },
        )
        _guarded_upsert_membership(conn, str(project_id), new, "owner", by)
        _emit_membership_change(
            conn,
            str(project_id),
            new,
            old_target_role,
            "owner",
            actor=by,
            extra={"reason": "owner_repair", "replaces": stale},
        )
        if owned:
            conn.commit()  # type: ignore[union-attr]
    finally:
        if owned:
            guard.close_quietly(conn)


__all__ = [
    "ACTION_MIN_ROLE",
    "CLAIM_GRANTED_ACTIONS",
    "OWN_CONDITION_ACTIONS",
    "SLOT_RESPONSIBILITY_ACTIONS",
    "TASK_ASSIGNEE_GRANTED_ACTIONS",
    "ROLE_ORDER",
    "AuthzError",
    "Decision",
    "acceptance_independence",
    "approve_grant",
    "bootstrap_owner",
    "list_members",
    "revoke_member",
    "grant",
    "has_role",
    "is_sub_agent",
    "may",
    "may_own",
    "own_condition",
    "owner_uid_of",
    "owns_agent",
    "propose_grant",
    "repair_owner",
    "role_exceeds_owner",
    "role_of",
]
