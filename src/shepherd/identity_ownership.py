"""智能体归属绑定 · Agent ownership (P0 · 数据与领域层)

真源：``docs/design/agent-ownership.md``（数据模型与状态机）

问题 · Why
----------
内核此前把「这个智能体归谁」记在 ``agent_keys.owner_uid`` 上 —— 那是**凭据属性**，
不是关系：凭据可轮换、可多把，owner 会随最后一次签发漂移；同一主体也没有
pending / rejected / revoked 的任何表达，更留不下「谁在什么时候同意了」。

于是「谁登记了这把钥匙」被当成了「谁同意了这个智能体归我」。本模块把归属收成
一张**独立表 + 一条请求状态机 + 一条追加审计线**：

========================  ==================================================
agent_ownership           agent → owner 的**当前事实**（单 owner，带 revision）
agent_ownership_requests  待确认 / 已决定 / 已过期的请求（**只存 token 哈希**）
agent_ownership_events    追加审计：request / confirm / reject / expire / revoke / grant
agent_permission_grants   授权天花板（scope × acting_as），与归属同库同事务
========================  ==================================================

状态机 · State machine
----------------------
``(none) --request--> pending --confirm--> active --revoke--> revoked``

``pending`` 还能走 ``reject`` / ``expire``；``revoked`` 之后**必须**重新
request + confirm（revision 继续递增），不存在「原地换绑」。

三类不变量（改坏就是安全缺陷）
------------------------------
1. **只有目标 owner 本人能确认**：``confirm`` / ``reject`` 都判
   ``actor_uid == request.target_owner_uid``；请求体里的 ``approved_by`` 之类字段
   永远不参与判定（P2 的 HTTP 层也不接收它）。
2. **token 只落哈希**：``request_binding`` 返回明文一次，库里只有 ``sha256``；
   幂等重放**不重发** token（拿不到明文比拿错强）。
3. **任何状态变更同时写事件**：状态与事件在**同一个** ``BEGIN IMMEDIATE`` 里提交，
   否则「谁在什么时候把绑定撤了」就无从回答。

纪律 · Discipline
-----------------
- 本模块只读写上面四张表，**不碰** ``identities`` / ``account_bindings`` / ``subjects``
  / ``agent_keys``（那是 P1 的运行时 gate）。
- 不做 HTTP：请求 / 确认 / 撤销的对外端点属 P2，actor 一律由调用方从凭据解析后传入。
- ``revision`` 是**归属关系与授权的 CAS 版本线**：撤销 +1、换绑再 +1、授权变更 +1，
  永不回退 —— ``expected_revision`` 与每个写方法的条件更新都认它。
- ``credential_revision``（0.9.1 · B1）是**凭据纪元**：只有撤销 / 换绑 / owner 手动
  重置才 +1；授权变更（:meth:`OwnershipStore.set_grants` /
  :meth:`set_default_authorization`）**不抬**它 —— 长期 key 在改授权后仍有效，
  权限集合每请求实时读取（提权立即生效、回收立即拒绝）。凭据侧统一消费
  :attr:`Ownership.effective_credential_revision`。
  每个写方法都在**事务内**读出现状、用 ``revision``（必要时再加 ``status``）做
  ``WHERE`` 条件更新，并检查命中行数：命中 0 行 ⇒ ``revision_conflict`` 且整笔回滚
  （一行不写、一条事件不写）。这条 CAS 是给「读后写之间被人插了一脚」留的显式失败，
  不靠线程时序（见 :func:`_require_single_row`）。
- 授权是**天花板**，不是 ACL 替代品：这里只回答「这个 agent 有没有这项授权」，
  「这个项目让不让它做」仍归 ``flow/authz``。

Design: ``docs/design/agent-ownership.md``
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import sqlite3
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Self

from . import identity
from .identity_store import (
    Identity,
    IdentityStore,
    IdentityStoreError,
    _now,
    get_identity_db_path,
)

logger = logging.getLogger(__name__)

#: 时间口径与身份账本一致（字符串可比较 ⇒ 惰性过期不需要定时任务）。
TIME_FMT = "%Y-%m-%d %H:%M:%S"
#: 请求有效期（秒）：设计定 600s（10 分钟）。
DEFAULT_TTL_SECONDS = 600
#: 归属状态 · Ownership statuses.
OWNERSHIP_STATUSES = ("active", "revoked")
#: 请求状态 · Request statuses（``cancelled`` 预留给运维手工作废）.
REQUEST_STATUSES = ("pending", "confirmed", "rejected", "expired", "cancelled")
#: 读面请求列表的过滤口径（#321）· Request list filters.
#: ``pending`` / ``expired`` 按 :meth:`OwnershipRequest.effective_status` 派生（与 #320
#: 同源）；``decided`` = confirmed / rejected；``all`` 不过滤。
REQUEST_STATUS_FILTERS = ("pending", "expired", "decided", "all")
#: 授权身份维度 · Acting-as dimensions.
ACTING_AS = ("self", "owner")
#: 调用方可声明的操作人种类 · Actor kinds callers may declare.
ACTOR_KINDS = ("agent", "human", "admin")
#: 惰性过期这类**没人按按钮**的状态变更用这个标记（只在审计里出现，不接受入参）。
SYSTEM_ACTOR_KIND = "system"
#: 审计动作（追加表，取值稳定）· Audit actions.
EVENT_ACTIONS = (
    "request",
    "confirm",
    "reject",
    "expire",
    "revoke",
    "grant",
    "regrant",
    # 0.9.1 · #593：人类 owner 直接开通（HTTP provisioning）——没有 request/confirm。
    "provision",
)

#: 以智能体身份（self）可选的全部授权（12 项）。
SELF_SCOPES = (
    "issue:read",
    "issue:write",
    "task:read_own",
    "task:work",
    "project:read",
    "file:read",
    "file:write",
    "task:manage",
    "version:manage",
    # 0.7.2 · Sprint 管理（独立作用域，与 version:manage 同纪律：不在 DEFAULT_SELF_GRANTS 里）
    "sprint:manage",
    "project:write",
    "issue:archive",
)
#: 代表 owner 行动的授权（第一版 6 项；``message:send:owner`` 与
#: ``memory:*:owner`` 第一版不做 —— 不是漏写，是设计裁定）。
OWNER_SCOPES = (
    "issue:read:owner",
    "issue:write:owner",
    "task:read:owner",
    "task:work:owner",
    "file:read:owner",
    "file:write:owner",
)
#: 绑定确认时**默认**写入的 self 授权（最小可用集合）。
DEFAULT_SELF_GRANTS = (
    "issue:read",
    "issue:write",
    "task:read_own",
    "task:work",
    "project:read",
    "file:read",
    "file:write",
)
#: 默认授权开关（#395）· Standing owner delegation switch.
#:
#: 它是一个**开关型**作用域（不属于任何单个 action）：存在这一行 ⇒ 智能体在
#: ``acting_as=owner`` 时视为已持有 ``ACTION_OWNER_GRANT_SCOPE`` 里全部非 ``None``
#: 的作用域（含退回 self 作用域的几项），不再逐项要求 ``:owner`` 授权。
#:
#: 三条边界（设计 ``design-0.5.3-default-owner-delegation``）：
#:
#: - 属于 ``owner`` 维度（``self`` 维度永远用不到它，也永远不因它放行）；
#: - 不覆盖永不授予（``ACTION_*_GRANT_SCOPE`` 里显式 ``None`` 的动作照拒）；
#: - 不进 ``DEFAULT_SELF_GRANTS``、也不自动授予 —— 只有 owner 显式打开才有。
OWNER_DELEGATE_SCOPE = "owner:delegate"

#: 全部**可授予**作用域：self 11 项 + owner 变体 6 项 + 开关型 1 项。
#: 唯一推导源（``SCOPE_MIN_ROLE`` 与两张映射表的自洽检查都读它，见
#: ``flow/grant_policy.py``）。
GRANTABLE_SCOPES = SELF_SCOPES + OWNER_SCOPES + (OWNER_DELEGATE_SCOPE,)
#: 永不授予智能体的作用域（管理员也不能通过本模块给出去）。
NEVER_GRANTABLE_SCOPES = (
    "ownership:manage",
    "credential:issue",
    "project:delete",
    "member:manage",
)
#: 永不授予的作用域前缀（任何 ``admin:*``）。
NEVER_GRANTABLE_PREFIXES = ("admin:",)
#: 「写隐含读」（设计 §三）：同资源域的 write 视同带 read。存储仍分开。
WRITE_IMPLIES_READ = {
    "issue:write": "issue:read",
    "file:write": "file:read",
    "project:write": "project:read",
    "issue:write:owner": "issue:read:owner",
    "file:write:owner": "file:read:owner",
}
#: 原因 / 摘要的长度上限（防把整段请求体写进审计）。
REASON_MAX = 512
#: 幂等键长度上限。
KEY_MAX = 200

# ── 稳定错误码（P2 的 HTTP 层据此映射状态码，别改字面量）──────────────
CODE_OWNERSHIP_EXISTS = "ownership_exists"
#: P3 · **条件更新（CAS）失败**：事务内读到了现状，等到写的时候那一行已经被别的
#: 事务改掉（``revision`` 不再是读到的值 / 状态不再是读到的状态）。
#:
#: 为什么值得一个独立码：它不是「业务前置没满足」（那是 ``agent_not_bound`` /
#: ``not_owner``），也不是「你重复调了一次」（那是幂等，照样返回现状），而是
#: **读后写之间被人插了一脚**。客户端的下一步只有一个：重新读绑定再决定
#: （重试是安全的，因为失败事务一行都没写）—— 与「参数错」重试也没用、「无权限」
#: 换个人才有用都不一样。详见 :func:`_require_single_row`。
CODE_REVISION_CONFLICT = "revision_conflict"
CODE_REQUEST_NOT_FOUND = "request_not_found"
CODE_REQUEST_EXPIRED = "request_expired"
CODE_NOT_TARGET_OWNER = "not_target_owner"
CODE_ALREADY_DECIDED = "already_decided"
CODE_AGENT_NOT_BOUND = "agent_not_bound"
#: 运行时归属级（#28 P1b · ``flow/subjects``）的另外四个码。它们不是
#: ``OwnershipStore`` 的写入失败，而是**核验结论**：绑定被撤、凭据过期于当前版本、
#: owner 与凭据登记的不一致、owner 主体没了。真源放这里（与 ``agent_not_bound``
#: 同一张表），是为了让「一个码只有一个字面量」在领域层成立；接口层只做映射。
CODE_BINDING_REVOKED = "binding_revoked"
CODE_AUTHZ_STALE = "authz_stale"
CODE_OWNER_MISMATCH = "owner_mismatch"
CODE_OWNER_INACTIVE = "owner_inactive"
CODE_NOT_OWNER = "not_owner"
CODE_UNKNOWN_SCOPE = "unknown_scope"
CODE_SCOPE_NOT_GRANTABLE = "scope_not_grantable"
CODE_ACTING_AS_MISMATCH = "acting_as_mismatch"
CODE_INVALID_ACTOR_KIND = "invalid_actor_kind"
CODE_INVALID_UID = "invalid_uid"
CODE_INVALID_TARGET_OWNER = "invalid_target_owner"
CODE_INVALID_TTL = "invalid_ttl"
CODE_INVALID_IDEMPOTENCY_KEY = "invalid_idempotency_key"
#: 默认授权开关（#395）的 ``enabled`` 不是布尔值。接口层已经先判一道 400，这里是第二道。
CODE_INVALID_ENABLED = "invalid_enabled"


class OwnershipError(IdentityStoreError):
    """归属层的显式失败。``code`` 稳定，``message`` 可直接给使用者看。"""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code


class OwnershipRequired(OwnershipError):
    """**签发 gate 的拒绝**：这个主体是智能体，却没有 active 归属绑定。

    为什么单独一个类：``flow/credentials.py::mint_key()`` 的调用方（运维 CLI、
    P2 的申请端点、测试夹具）需要**按类型**分支 —— 「没绑定」是可补救的业务前置
    （先 request + confirm 再来），不是参数错误，也不是库里坏了。``code`` 固定
    ``agent_not_bound``，与 :class:`OwnershipStore` 内部用的是同一个字面量
    （同一件事一个码，不另起名字）。
    """

    def __init__(self, agent_uid: str, message: str = "") -> None:
        detail = message or (
            f"智能体 {agent_uid} 没有 active 归属绑定，拒绝签发凭据"
            "（先 `shepherd ownership request --agent ... --owner ...` 再 confirm）"
        )
        super().__init__(CODE_AGENT_NOT_BOUND, detail)
        self.agent_uid = str(agent_uid or "").strip()


# ══════════════════════════════════════════════════════════════════
#  行对象
# ══════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class Ownership:
    """一条归属事实（``agent_ownership`` 一行）· One binding row.

    两轴版本（0.9.1 · B1）：

    - ``revision``：归属关系与授权的 CAS 版本（``expected_revision`` 认它）。
    - ``credential_revision``：**凭据纪元** —— 撤销 / 换绑 / owner 重置才抬；
      授权变更不抬。``0`` = 老库缺列或未回填，消费方一律读
      :attr:`effective_credential_revision`（= ``credential_revision or revision``）。
    """

    agent_uid: str
    owner_uid: str
    status: str
    revision: int
    created_at: str
    confirmed_at: str
    revoked_at: str
    updated_at: str
    #: 凭据纪元（0.9.1 · B1）。缺省 0 ⇒ 读面按 ``revision`` 兜底（老库只读路径）。
    credential_revision: int = 0

    @property
    def active(self) -> bool:
        return self.status == "active"

    @property
    def effective_credential_revision(self) -> int:
        """凭据侧该用的纪元：``credential_revision or revision``（缺列 / 0 兜底）。"""
        return int(self.credential_revision or self.revision or 0)


@dataclass(frozen=True)
class OwnershipRequest:
    """一条绑定请求 · One binding request row.

    ``token_hash`` 是**哈希**；明文只在 :meth:`OwnershipStore.request_binding`
    的返回值里出现一次，库里与日志里都没有。
    """

    request_id: str
    agent_uid: str
    target_owner_uid: str
    token_hash: str
    status: str
    revision: int
    idempotency_key: str
    created_at: str
    expires_at: str
    decided_at: str = ""
    decided_by: str = ""

    def expired(self, *, now: str | None = None) -> bool:
        """惰性过期判定（读时算）· Lazy expiry check."""
        if self.status != "pending" or not self.expires_at:
            return False
        return self.expires_at <= (now or _now())

    def effective_status(self, *, now: str | None = None) -> str:
        """读出该用的状态：过期的 ``pending`` 如实报 ``expired``（#320）。

        过期只有一条判据（:meth:`expired`）—— 读面派生与写路径的
        ``request_expired`` 因此永远同真值，消费方不必各自再判一次。
        """
        return "expired" if self.expired(now=now) else self.status


@dataclass(frozen=True)
class Grant:
    """一条授权 · One permission grant."""

    agent_uid: str
    scope: str
    acting_as: str
    granted_by: str
    granted_at: str


def _credential_revision_of_row(row: sqlite3.Row) -> int:
    """``credential_revision`` 列的安全读取（老库 ``SELECT *`` 行可能没有这列）。

    只读路径**不 ALTER**（:func:`load_binding` / :func:`bindings_of` /
    :func:`agents_of` 拿到的可能是升级前的账本）⇒ 缺列按 0，消费方再用
    :attr:`Ownership.effective_credential_revision` 以 ``revision`` 兜底。
    """
    try:
        raw = row["credential_revision"]
    except (IndexError, KeyError):
        return 0
    return int(raw or 0)


def _ownership_from_row(row: sqlite3.Row) -> Ownership:
    return Ownership(
        agent_uid=str(row["agent_uid"]),
        owner_uid=str(row["owner_uid"] or ""),
        status=str(row["status"] or ""),
        revision=int(row["revision"]),
        created_at=str(row["created_at"] or ""),
        confirmed_at=str(row["confirmed_at"] or ""),
        revoked_at=str(row["revoked_at"] or ""),
        updated_at=str(row["updated_at"] or ""),
        credential_revision=_credential_revision_of_row(row),
    )


def _request_from_row(row: sqlite3.Row) -> OwnershipRequest:
    return OwnershipRequest(
        request_id=str(row["request_id"]),
        agent_uid=str(row["agent_uid"] or ""),
        target_owner_uid=str(row["target_owner_uid"] or ""),
        token_hash=str(row["token_hash"] or ""),
        status=str(row["status"] or ""),
        revision=int(row["revision"]),
        idempotency_key=str(row["idempotency_key"] or ""),
        created_at=str(row["created_at"] or ""),
        expires_at=str(row["expires_at"] or ""),
        decided_at=str(row["decided_at"] or ""),
        decided_by=str(row["decided_by"] or ""),
    )


def _grant_from_row(row: sqlite3.Row) -> Grant:
    return Grant(
        agent_uid=str(row["agent_uid"]),
        scope=str(row["scope"]),
        acting_as=str(row["acting_as"]),
        granted_by=str(row["granted_by"] or ""),
        granted_at=str(row["granted_at"] or ""),
    )


# ══════════════════════════════════════════════════════════════════
#  只读取数 —— 签发 gate 用（P1a）
# ══════════════════════════════════════════════════════════════════
#
# 为什么单独放一层：``flow/credentials.py::mint_key()`` 每次铸凭据都要读两件事
# （「这是什么主体」+「它归谁」），但它**不能**构造 :class:`OwnershipStore` ——
# 那个构造会 ``CREATE TABLE``（在只读副本 / 只读挂载上直接炸）。写入口仍然只有
# :class:`OwnershipStore`，读入口是下面这几个无副作用函数，SQL 只有一份。

#: 账号事实可能落在两张表上，按顺序探测（都只读）。
ACCOUNT_TABLES: tuple[str, ...] = ("accounts", "identities")


def open_identity_db(path: str | None = None) -> sqlite3.Connection | None:
    """打开**已存在**的身份账本（只读，**绝不建库**）；不存在 ⇒ ``None``。"""
    from shepherd.flow import _sqlite_guard as guard

    return guard.connect_existing(path or get_identity_db_path())


def load_binding(conn: sqlite3.Connection, agent_uid: str) -> Ownership | None:
    """从**已有连接**读一条归属事实（任何状态都返回）。

    表不存在 ⇒ ``None``：老身份账本上「没有归属这个概念」，调用方按
    ``agent_not_bound`` fail closed，不猜。
    """
    from shepherd.flow import _sqlite_guard as guard

    if not guard.has_table(conn, "agent_ownership"):
        return None
    row = conn.execute(
        "SELECT * FROM agent_ownership WHERE agent_uid = ?",
        (str(agent_uid or "").strip(),),
    ).fetchone()
    return _ownership_from_row(row) if row is not None else None


def binding_of(agent_uid: str, *, path: str | None = None) -> Ownership | None:
    """按 uid 读归属事实（自己开只读账本）；账本不存在 / 读不到 ⇒ ``None``。

    ``None`` 的语义是「**没有可用的归属事实**」—— 调用方一律按
    ``agent_not_bound`` fail closed，不得把 ``None`` 当成「放行」。
    """
    from shepherd.flow import _sqlite_guard as guard

    conn = open_identity_db(path)
    if conn is None:
        return None
    try:
        return load_binding(conn, agent_uid)
    finally:
        guard.close_quietly(conn)


def bindings_of(
    agent_uids: Iterable[str],
    *,
    path: str | None = None,
) -> dict[str, Ownership]:
    """批量按 uid 读归属事实（任何状态都返回；**只读、不建库**）。

    #377：身份读面（``GET /v1/identities/{uid}`` / ``POST /v1/identities/resolve``）
    的 owner 字段来源。账本 / 表缺失 ⇒ ``{}``；查不到的 uid **不在结果里**，
    调用方投影空串，不伪造、不回退到 legacy ``agent_keys.owner_uid``。
    """
    from shepherd.flow import _sqlite_guard as guard

    wanted = sorted({str(uid or "").strip() for uid in agent_uids if str(uid or "").strip()})
    if not wanted:
        return {}
    conn = open_identity_db(path)
    if conn is None:
        return {}
    try:
        if not guard.has_table(conn, "agent_ownership"):
            return {}
        placeholders = ", ".join("?" for _ in wanted)
        try:
            rows = conn.execute(
                f"SELECT * FROM agent_ownership WHERE agent_uid IN ({placeholders})",
                tuple(wanted),
            ).fetchall()
        except sqlite3.Error:  # 脏表按「查不到」处理，不打断读面
            return {}
        return {str(row["agent_uid"]): _ownership_from_row(row) for row in rows}
    finally:
        guard.close_quietly(conn)


def agents_of(
    owner_uid: str,
    *,
    include_revoked: bool = False,
    path: str | None = None,
) -> list[Ownership]:
    """按 owner 列绑定（自己开只读账本）；账本 / 表不存在 ⇒ ``[]``。

    只读版本的 :meth:`OwnershipStore.list_agents_of` —— 运维 CLI 的 ``list``
    需要「查一下不建库」，而构造 Store 会 ``CREATE TABLE``。
    """
    from shepherd.flow import _sqlite_guard as guard

    owner = _uid(owner_uid, "owner_uid")
    conn = open_identity_db(path)
    if conn is None:
        return []
    try:
        if not guard.has_table(conn, "agent_ownership"):
            return []
        sql = "SELECT * FROM agent_ownership WHERE owner_uid = ?"
        if not include_revoked:
            sql += " AND status = 'active'"
        sql += " ORDER BY created_at, agent_uid"
        return [_ownership_from_row(row) for row in conn.execute(sql, (owner,))]
    finally:
        guard.close_quietly(conn)


def requests_of(
    owner_uid: str,
    *,
    status: str = "pending",
    now: str | None = None,
    path: str | None = None,
) -> list[OwnershipRequest]:
    """按目标 owner 列归属请求（自己开**只读**账本）；账本 / 表不存在 ⇒ ``[]``。

    #321：owner 侧请求列表的读函数。与 :func:`agents_of` 同一纪律 —— 只读、
    **不建库、不建表**、不触发惰性过期落账（不写 ``expire`` 事件、不改行状态，
    过期只在读面按 :meth:`OwnershipRequest.effective_status` 派生，与 #320 同源）。

    过滤口径（``REQUEST_STATUS_FILTERS``）：``pending`` / ``expired`` 取派生值，
    ``decided`` = confirmed / rejected，``all`` 不过滤。排序
    ``created_at DESC, request_id DESC``（新请求在前，同秒按 id 稳定）。
    """
    from shepherd.flow import _sqlite_guard as guard

    wanted = str(status or "pending").strip().lower()
    if wanted not in REQUEST_STATUS_FILTERS:
        raise ValueError(f"status 必须是 {'/'.join(REQUEST_STATUS_FILTERS)}")
    owner = str(owner_uid or "").strip()
    conn = open_identity_db(path)
    if conn is None:
        return []
    try:
        if not guard.has_table(conn, "agent_ownership_requests"):
            return []
        rows = conn.execute(
            "SELECT * FROM agent_ownership_requests WHERE target_owner_uid = ?"
            " ORDER BY created_at DESC, request_id DESC",
            (owner,),
        ).fetchall()
        stamp = now or _now()
        requests = [_request_from_row(row) for row in rows]
        return [item for item in requests if _request_matches_status(item, wanted, stamp)]
    finally:
        guard.close_quietly(conn)


def _request_matches_status(request: OwnershipRequest, wanted: str, now: str) -> bool:
    """过滤判据：``effective_status`` 派生值与 ``wanted`` 同一口径（``decided`` 两态）。"""
    if wanted == "all":
        return True
    effective = request.effective_status(now=now)
    if wanted == "decided":
        return effective in ("confirmed", "rejected")
    return effective == wanted


@dataclass(frozen=True)
class IdentityNames:
    """身份账本一行的两种展示名（``display_name`` + ``nickname``）。

    #397：身份投影要同时给 owner 的 ``display_name`` 与 ``nickname``，两者都来自
    ``identities`` 的**同一行** —— 一次查询取回，不为每个 agent 补读一次。
    空串 = 该列缺失 / 值未设置，调用方照原样投影，不伪造。
    """

    display_name: str = ""
    nickname: str = ""


def identity_names_of(
    uids: Iterable[str], *, path: str | None = None
) -> dict[str, IdentityNames]:
    """一批 uid 在身份账本里的 ``display_name`` + ``nickname``（只读；查不到的**不在结果里**）。

    #397：:func:`display_names_of` 的 sibling —— 仍是一条 ``SELECT uid, … FROM
    identities WHERE uid IN (…)``，只多读一列（不被调用的列不读）。列存在性逐列走
    ``guard.table_columns``：老库缺 ``nickname`` ⇒ 按空串读（不建列、不 ALTER）；
    账本 / 表 / 列 / uid 任一缺失都按「查不到」处理，调用方投影空串，**不伪造**。
    """
    from shepherd.flow import _sqlite_guard as guard

    wanted = sorted({str(uid or "").strip() for uid in uids if str(uid or "").strip()})
    if not wanted:
        return {}
    conn = open_identity_db(path)
    if conn is None:
        return {}
    try:
        columns = guard.table_columns(conn, "identities")
        if "uid" not in columns:
            return {}
        name_expr = "display_name" if "display_name" in columns else "''"
        nick_expr = "nickname" if "nickname" in columns else "''"
        placeholders = ", ".join("?" for _ in wanted)
        try:
            rows = conn.execute(
                f"SELECT uid, {name_expr} AS display_name, {nick_expr} AS nickname"
                f" FROM identities WHERE uid IN ({placeholders})",
                tuple(wanted),
            ).fetchall()
        except sqlite3.Error:  # 脏表按「查不到」处理，不打断读面
            return {}
        return {
            str(row["uid"]): IdentityNames(
                display_name=str(row["display_name"] or ""),
                nickname=str(row["nickname"] or ""),
            )
            for row in rows
        }
    finally:
        guard.close_quietly(conn)


def display_names_of(uids: Iterable[str], *, path: str | None = None) -> dict[str, str]:
    """一批 uid 在身份账本里的 ``identities.display_name``（只读；查不到的**不在结果里**）。

    #321：请求投影的 ``display_name`` 来源。只读且不建库 —— 账本 / 表 / 列 / uid
    任一缺失都按「查不到」处理，调用方投影空串，**不伪造**一个看起来像名字的值。

    #397：实现委托 :func:`identity_names_of`（同一次查询顺手读 ``nickname``），
    入参、返回形状与语义逐字不变。
    """
    return {
        uid: names.display_name
        for uid, names in identity_names_of(uids, path=path).items()
    }


def display_name_of(uid: str, *, path: str | None = None) -> str:
    """单个 uid 的 ``identities.display_name``（只读）；查不到 ⇒ 空串。"""
    target = str(uid or "").strip()
    if not target:
        return ""
    return display_names_of([target], path=path).get(target, "")


def grants_of(agent_uid: str, *, path: str | None = None) -> list[Grant]:
    """按 agent 列授权集合（自己开只读账本）；账本 / 表不存在 ⇒ ``[]``。

    与 :func:`agents_of` 同一理由：``show`` 是查询，不该有「顺手建了个库」的副作用。
    """
    from shepherd.flow import _sqlite_guard as guard

    agent = _uid(agent_uid, "agent_uid")
    conn = open_identity_db(path)
    if conn is None:
        return []
    try:
        return load_grants(conn, agent)
    finally:
        guard.close_quietly(conn)


def load_grants(conn: sqlite3.Connection, agent_uid: str) -> list[Grant]:
    """从**已有连接**读某 agent 的授权集合（**不做 uid 形状校验**）。

    与 :func:`load_binding` 同一口径、同一理由：运行时 gate（``flow/subjects``）
    拿到的 uid 是凭据里那一行字面值，可能是历史遗留的短名 —— 「形状不合格」不等于
    「没有授权」，但判定结果都是 fail closed（查不到就是 ``[]``），所以不在这里抛错。
    uid 形状校验留给写入口（:func:`normalize_grants` / :func:`_uid`）。
    """
    from shepherd.flow import _sqlite_guard as guard

    if not guard.has_table(conn, "agent_permission_grants"):
        return []
    rows = conn.execute(
        "SELECT * FROM agent_permission_grants WHERE agent_uid = ?"
        " ORDER BY acting_as, scope",
        (str(agent_uid or "").strip(),),
    )
    return [_grant_from_row(row) for row in rows]


def grant_rows_of(agent_uid: str, *, path: str | None = None) -> list[Grant]:
    """运行时 gate 用的授权读取（自己开**只读**账本；不建库、不校验 uid 形状）。

    与 :func:`grants_of` 的唯一差别就是最后那条：那个是运维 CLI 的入口（uid 由人输入，
    形状必须合法）；这个在**每一次受保护的请求**上跑，形状不合格只按「没有授权」处理。
    """
    from shepherd.flow import _sqlite_guard as guard

    conn = open_identity_db(path)
    if conn is None:
        return []
    try:
        return load_grants(conn, agent_uid)
    finally:
        guard.close_quietly(conn)


def subject_facts(uid: str, *, conn: sqlite3.Connection | None = None) -> tuple[str, str]:
    """某主体的 ``(kind, status)`` —— 先查给定连接，再查身份账本；查不到 ⇒ ``("", "")``。

    为什么归属层要读这个：签发 gate 只对 ``kind='agent'`` 生效，而「这是什么主体」
    的真相在身份账本（``identities.kind``；老库可能只有 ``accounts``）。查不到就
    返回空 —— 调用方**不得**把空当成任何一种 kind（人类 / app 的路径必须原样不变）。
    """
    from shepherd.flow import _sqlite_guard as guard

    target = str(uid or "").strip()
    if not target:
        return "", ""
    ledgers: list[sqlite3.Connection] = []
    if conn is not None:
        ledgers.append(conn)
    ledger = open_identity_db()
    if ledger is not None and ledger is not conn:
        ledgers.append(ledger)
    try:
        for db in ledgers:
            for table in ACCOUNT_TABLES:
                columns = guard.table_columns(db, table)
                if not columns or "uid" not in columns:
                    continue
                kind_expr = "kind" if "kind" in columns else "''"
                status_expr = "status" if "status" in columns else "''"
                try:
                    row = db.execute(
                        f"SELECT {kind_expr} AS kind, {status_expr} AS status"
                        f" FROM {table} WHERE uid = ?",
                        (target,),
                    ).fetchone()
                except sqlite3.Error:  # 脏表按「查不到」处理，不打断判定
                    continue
                if row is not None:
                    return (
                        str(row["kind"] or "").strip().lower(),
                        str(row["status"] or "").strip().lower(),
                    )
        return "", ""
    finally:
        if ledger is not None and ledger is not conn:
            guard.close_quietly(ledger)


def is_agent(uid: str, *, conn: sqlite3.Connection | None = None) -> bool:
    """``uid`` 在身份账本里是不是智能体（``kind='agent'``）。"""
    return subject_facts(uid, conn=conn)[0] == "agent"


# ══════════════════════════════════════════════════════════════════
#  参数归一化
# ══════════════════════════════════════════════════════════════════


def _uid(value: Any, field: str) -> str:
    """归一化 uid（形状不合格 ⇒ :class:`OwnershipError`，错误码稳定）。"""
    try:
        return identity.normalize_uid(value, source=field)
    except identity.IdentityError as exc:
        raise OwnershipError(CODE_INVALID_UID, f"{field} 不是合法 uid：{exc}") from exc


def scope_acting_as(scope: str) -> str:
    """作用域的**标准**身份维度（``self`` / ``owner``），未知作用域 ⇒ ``""``。

    ``owner:delegate``（#395）属于 ``owner`` 维度：它只描述「代表 owner 行动」时的
    默认授权，标成 ``self`` 会被 ``normalize_grants`` 按维度不符拒掉。
    """
    value = str(scope or "").strip()
    if value == OWNER_DELEGATE_SCOPE or value in OWNER_SCOPES:
        return "owner"
    if value in SELF_SCOPES:
        return "self"
    return ""


def default_authorization_enabled(grants: Iterable[Grant]) -> bool:
    """这组授权里有没有默认代理开关 · Whether the standing delegation is on.

    只看 **``(owner:delegate, owner)`` 这一行**：它存在 = 开关打开；其余授权不参与判断。
    """
    return any(
        str(grant.scope) == OWNER_DELEGATE_SCOPE and str(grant.acting_as) == "owner"
        for grant in grants
    )


def normalize_grants(
    grants: Iterable[str | Sequence[str]] | None,
) -> list[tuple[str, str]]:
    """归一化授权入参 ⇒ 排序去重的 ``[(scope, acting_as), ...]``。

    接受：``["issue:read", ...]``、``[("issue:read", "self"), ...]`` 及其混用。

    Raises:
        OwnershipError: 作用域不在清单里（``unknown_scope``）/ 属永不授予的项
            （``scope_not_grantable``）/ 显式 ``acting_as`` 与作用域的标准维度不符
            （``acting_as_mismatch``）—— 最后一条防的是「把 self 作用域当 owner 用」。
    """
    if grants is None:
        return []
    if isinstance(grants, (str, bytes)):
        raise OwnershipError(CODE_UNKNOWN_SCOPE, "grants 必须是作用域列表，不是字符串")
    normalized: set[tuple[str, str]] = set()
    for item in grants:
        if isinstance(item, (str, bytes)):
            scope, acting = str(item).strip(), ""
        else:
            pair = list(item)
            if len(pair) != 2:
                raise OwnershipError(
                    CODE_UNKNOWN_SCOPE, f"授权项必须是 scope 或 (scope, acting_as)：{item!r}"
                )
            scope, acting = str(pair[0] or "").strip(), str(pair[1] or "").strip().lower()
        if not scope:
            continue
        if scope in NEVER_GRANTABLE_SCOPES or scope.startswith(NEVER_GRANTABLE_PREFIXES):
            raise OwnershipError(
                CODE_SCOPE_NOT_GRANTABLE,
                f"{scope} 永不授予智能体（管理员也不能通过归属接口给出去）",
            )
        canonical = scope_acting_as(scope)
        if not canonical:
            raise OwnershipError(CODE_UNKNOWN_SCOPE, f"未知作用域：{scope!r}")
        acting = acting or canonical
        if acting not in ACTING_AS:
            raise OwnershipError(CODE_ACTING_AS_MISMATCH, f"acting_as 只能是 self/owner：{acting!r}")
        if acting != canonical:
            raise OwnershipError(
                CODE_ACTING_AS_MISMATCH,
                f"{scope} 的 acting_as 只能是 {canonical!r}（收到 {acting!r}）",
            )
        normalized.add((scope, acting))
    return sorted(normalized)


def hash_token(token: str) -> str:
    """claim token ⇒ 落库形态（sha256 十六进制）· One-way token digest."""
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def _ttl_seconds(value: Any) -> int:
    try:
        ttl = int(value)
    except (TypeError, ValueError) as exc:
        raise OwnershipError(CODE_INVALID_TTL, f"ttl_seconds 必须是整数：{value!r}") from exc
    if ttl < 0:
        raise OwnershipError(CODE_INVALID_TTL, "ttl_seconds 不能为负（0 = 立即可过期）")
    return ttl


def _expected_revision(value: Any) -> int | None:
    """归一化 ``expected_revision``（``None`` = 不做版本比对）。

    形状错（布尔 / 字符串 / 浮点）也归 ``revision_conflict``：领域层不替接口层判
    「请求形状」（那是 400 ``expected_revision_required`` 的事），它只保证**不会**拿一个
    非整数去和 ``revision`` 比较（那种比较永远不等，等于静默把每次写都判成冲突）。
    走到这里才报错的调用方说明它漏了形状校验 —— 失败方向仍然是「什么都没写」。
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise OwnershipError(
            CODE_REVISION_CONFLICT, f"expected_revision 必须是整数：{value!r}"
        )
    return int(value)


def _idempotency_key(value: Any) -> str:
    key = str(value or "").strip()
    if len(key) > KEY_MAX:
        raise OwnershipError(
            CODE_INVALID_IDEMPOTENCY_KEY, f"idempotency_key 过长（>{KEY_MAX} 字符）"
        )
    return key


def _reason(value: Any) -> str:
    return str(value or "").strip()[:REASON_MAX]


def _request_id(value: Any) -> str:
    rid = str(value or "").strip()
    if not rid:
        raise OwnershipError(CODE_REQUEST_NOT_FOUND, "request_id 为空")
    return rid


def _scope_summary(grants: Sequence[tuple[str, str]]) -> str:
    """``self: a,b; owner: c`` —— 授权集合的审计摘要形态。"""
    self_scopes = [scope for scope, acting in grants if acting == "self"]
    owner_scopes = [scope for scope, acting in grants if acting == "owner"]
    parts = []
    if self_scopes:
        parts.append(f"self={','.join(self_scopes)}")
    if owner_scopes:
        parts.append(f"owner={','.join(owner_scopes)}")
    return _reason("; ".join(parts) or "none")


# ══════════════════════════════════════════════════════════════════
#  连接内的读写（事务由调用方持有）
# ══════════════════════════════════════════════════════════════════


def _event(
    conn: sqlite3.Connection,
    *,
    agent_uid: str,
    action: str,
    actor_uid: str,
    actor_kind: str,
    owner_uid: str = "",
    request_id: str = "",
    revision: int = 0,
    reason: str = "",
) -> None:
    """写一条审计事件（追加表，永不 UPDATE / DELETE）。"""
    conn.execute(
        "INSERT INTO agent_ownership_events"
        " (agent_uid, owner_uid, action, actor_uid, actor_kind, request_id, revision,"
        "  created_at, reason)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            agent_uid,
            str(owner_uid or ""),
            action,
            str(actor_uid or ""),
            str(actor_kind or ""),
            str(request_id or ""),
            int(revision),
            _now(),
            _reason(reason),
        ),
    )


def _ownership_row(conn: sqlite3.Connection, agent_uid: str) -> Ownership | None:
    row = conn.execute(
        "SELECT * FROM agent_ownership WHERE agent_uid = ?", (agent_uid,)
    ).fetchone()
    return _ownership_from_row(row) if row is not None else None


def _require_single_row(
    cursor: sqlite3.Cursor,
    *,
    agent_uid: str,
    revision: int,
    action: str,
) -> None:
    """条件更新必须**恰好**命中一行，否则整笔事务作废 · CAS guard.

    为什么明知 ``BEGIN IMMEDIATE`` 已经串行化了写者还要这一层：

    * ``BEGIN IMMEDIATE`` 保证的是**本模块的**读-改-写在事务内自洽，它靠的是
      「所有写者都从这一条 ``transaction()`` 进来」这个前提。前提一旦被绕过
      （将来有人在事务外读、读到的行拿去当参数、或某次重构把 ``SELECT`` 挪出
      事务），锁就替我们兜不住了 —— 而这类回归**不会报错**，只会静默覆盖：
      撤销之后又被别的写路径改回 active，审计里就出现「撤销了但旧凭据还能过
      gate」。这一层是给那种回归留的**显式失败**。
    * 命中 0 行说明「读到的那一版已经不在了」，此时**不能**当作成功继续写事件：
      事件与状态必须一一对应（``revision`` 只增、事件不重复），所以直接抛错让
      整笔事务回滚 —— 一行都不写，重试才是安全的。

    Args:
        cursor: 刚执行的 ``UPDATE`` 游标（``rowcount`` 是判据）。
        agent_uid: 只用于错误文案（对外接口层不搬运这条 message）。
        revision: 事务内**读到**的旧 revision（写进文案，便于排障）。
        action: 中文动作名（撤销 / 修改授权 / 换绑）。

    Raises:
        OwnershipError: 恒为 :data:`CODE_REVISION_CONFLICT`。
    """
    if cursor.rowcount == 1:
        return
    raise OwnershipError(
        CODE_REVISION_CONFLICT,
        f"{action}时绑定已被别的事务改动（读到的修订号 revision={revision} 已不匹配，"
        f"agent={agent_uid}）：本笔事务已回滚，未写任何事件；请重新读取绑定后再试",
    )


def _request_row(conn: sqlite3.Connection, request_id: str) -> OwnershipRequest | None:
    row = conn.execute(
        "SELECT * FROM agent_ownership_requests WHERE request_id = ?", (request_id,)
    ).fetchone()
    return _request_from_row(row) if row is not None else None


def _request_by_key(
    conn: sqlite3.Connection, agent_uid: str, idempotency_key: str
) -> OwnershipRequest | None:
    row = conn.execute(
        "SELECT * FROM agent_ownership_requests WHERE agent_uid = ? AND idempotency_key = ?",
        (agent_uid, idempotency_key),
    ).fetchone()
    return _request_from_row(row) if row is not None else None


def _expire_pending_request(
    conn: sqlite3.Connection,
    request: OwnershipRequest,
    *,
    superseded_by: str = "",
) -> bool:
    """惰性过期落账：``pending`` → ``expired`` + 一条 ``expire`` 事件（同事务）。

    调用于 confirm / reject / 同键重签三条写路径（#320）。只在行仍是 ``pending``
    时落账，返回是否真的写了事件 —— 已是终态的行不写第二条事件。
    """
    now = _now()
    cursor = conn.execute(
        "UPDATE agent_ownership_requests"
        " SET status = 'expired', decided_at = ?, decided_by = ''"
        " WHERE request_id = ? AND status = 'pending'",
        (now, request.request_id),
    )
    if cursor.rowcount != 1:
        return False
    reason = f"expires_at={request.expires_at}"
    if superseded_by:
        reason += f"; superseded_by={superseded_by}"
    _event(
        conn,
        agent_uid=request.agent_uid,
        owner_uid=request.target_owner_uid,
        action="expire",
        actor_uid="",
        actor_kind=SYSTEM_ACTOR_KIND,
        request_id=request.request_id,
        revision=request.revision,
        reason=reason,
    )
    return True


def _release_idempotency_key(conn: sqlite3.Connection, request: OwnershipRequest) -> None:
    """让出幂等键（``(agent_uid, idempotency_key)`` 唯一索引）并保留原键可追溯。

    过期请求占着键 ⇒ 同键的新请求插不进去（唯一索引会把它当成并发重放）。
    让键的做法：旧行保留原键 + ``#expired-<request_id 前 8 位>`` 后缀（审计里
    仍看得出它原本来自哪个键），空键的行按 schema 不参与幂等互斥。
    """
    if not request.idempotency_key:
        return
    base = f"{request.idempotency_key}#expired-{request.request_id[:8]}"
    candidate = base
    suffix = 1
    while conn.execute(
        "SELECT 1 FROM agent_ownership_requests"
        " WHERE agent_uid = ? AND idempotency_key = ?",
        (request.agent_uid, candidate),
    ).fetchone() is not None:
        suffix += 1
        candidate = f"{base}-{suffix}"
    conn.execute(
        "UPDATE agent_ownership_requests SET idempotency_key = ?"
        " WHERE request_id = ? AND idempotency_key = ?",
        (candidate, request.request_id, request.idempotency_key),
    )


def _replace_grants(
    conn: sqlite3.Connection,
    agent_uid: str,
    grants: Sequence[tuple[str, str]],
    *,
    granted_by: str,
    now: str,
) -> None:
    """**完整替换**该 agent 的授权集合（先删后插，同一事务）。"""
    conn.execute("DELETE FROM agent_permission_grants WHERE agent_uid = ?", (agent_uid,))
    for scope, acting in grants:
        conn.execute(
            "INSERT INTO agent_permission_grants"
            " (agent_uid, scope, acting_as, granted_by, granted_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (agent_uid, scope, acting, granted_by, now),
        )


def _grant_pairs(conn: sqlite3.Connection, agent_uid: str) -> list[tuple[str, str]]:
    """事务内读授权集合 ⇒ ``sorted([(scope, acting_as), ...])``。

    排序与 :func:`normalize_grants` 的返回值**同一口径**（``sorted`` 默认按元组逐位比），
    否则「集合没变」会被判成「变了」—— 那样 PUT 的幂等性就成了摆设。
    """
    rows = conn.execute(
        "SELECT scope, acting_as FROM agent_permission_grants WHERE agent_uid = ?",
        (agent_uid,),
    ).fetchall()
    return sorted({(str(row[0]), str(row[1])) for row in rows})


# ══════════════════════════════════════════════════════════════════
#  Store
# ══════════════════════════════════════════════════════════════════


class OwnershipStore:
    """归属绑定的唯一写入口 · Single write entry for agent ownership.

    用法::

        store = OwnershipStore()                  # 缺省 $SHEPHERD_HOME/data/identity.db
        request_id, token = store.request_binding(agent_uid, owner_uid,
                                                  idempotency_key="k-1")
        binding = store.confirm(request_id, owner_uid)      # 只允许目标 owner 本人
        store.revoke(agent_uid, owner_uid, "human", reason="转手")

    线程/进程安全：写方法都在 :meth:`IdentityStore.transaction`（``BEGIN IMMEDIATE``）
    里完成 —— 同一 agent 的并发确认只有一个赢家，输家看到的是赢家的现状。
    """

    def __init__(self, store: IdentityStore | None = None, *, path: str | None = None) -> None:
        self.store = store if store is not None else IdentityStore(path)

    # ── 生命周期 ──────────────────────────────────────────────────

    def close(self) -> None:
        self.store.close()

    def __enter__(self) -> Self:
        _ = self.store.connection  # 触发建库 + 建表
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ── 开通（HTTP provisioning，0.9.1 · #593）────────────────────

    def provision_agent(
        self,
        owner_uid: str,
        *,
        display_name: str = "",
        framework: str = "",
    ) -> tuple[Identity, Ownership]:
        """人类 owner 直接开通一个 agent 身份 · Provision a new agent identity.

        同一个 ``identity.db`` 事务（``IdentityStore.transaction``，``BEGIN IMMEDIATE``）
        里写四件事，任一步失败整笔回滚（不留无绑定 agent）：

        1. ``identities``：``kind='agent'``；uid 由内核 ``mint_uid()`` 铸造（不接受指定）。
        2. ``agent_ownership``：active、``owner_uid=owner_uid``、``revision=1``、
           ``credential_revision=1``。
        3. ``agent_permission_grants``：默认 self 七项（``DEFAULT_SELF_GRANTS``；
           **不**加 ``owner:delegate``），``granted_by=owner_uid``。
        4. ``agent_ownership_events``：``action='provision'``、actor human=``owner_uid``、
           ``request_id=''``、``revision=1``、``reason=_scope_summary(grants)``。

        不建 Flute / ``account_bindings`` / 凭据（长期 key 走 M3 的 owner key 端点）。

        Returns:
            ``(identity, ownership)``：新建的身份行与 active 绑定。

        Raises:
            OwnershipError: ``invalid_uid``（``owner_uid`` 形状不合格）。
            IdentityStoreError: 身份行写不进去（字段超长 / 存储错误）—— 整笔已回滚。
        """
        owner = _uid(owner_uid, "owner_uid")
        with self.store.transaction() as conn:
            identity_row = self.store.create_identity(
                kind="agent",
                uid=None,
                display_name=display_name,
                framework=framework,
            )
            now = _now()
            conn.execute(
                "INSERT INTO agent_ownership"
                " (agent_uid, owner_uid, status, revision, credential_revision,"
                "  created_at, confirmed_at, revoked_at, updated_at)"
                " VALUES (?, ?, 'active', 1, 1, ?, ?, '', ?)",
                (identity_row.uid, owner, now, now, now),
            )
            grants = normalize_grants(DEFAULT_SELF_GRANTS)
            _replace_grants(conn, identity_row.uid, grants, granted_by=owner, now=now)
            _event(
                conn,
                agent_uid=identity_row.uid,
                owner_uid=owner,
                action="provision",
                actor_uid=owner,
                actor_kind="human",
                request_id="",
                revision=1,
                reason=_scope_summary(grants),
            )
            binding = _ownership_row(conn, identity_row.uid)
        assert binding is not None
        logger.info(
            "[ownership] 已开通 agent=%s owner=%s grants=%d",
            identity_row.uid,
            owner,
            len(grants),
        )
        return identity_row, binding

    # ── owner 重置凭据纪元（0.9.1 · #593 · M3）────────────────────

    def rotate_credential_revision(self, agent_uid: str, owner_uid: str) -> int:
        """当前 owner 手动重置该 agent 的凭据纪元 · Bump the credential epoch.

        只动 ``identity.db``（单事务 ``BEGIN IMMEDIATE``）：校验 active 绑定且
        ``owner_uid`` 仍是传入的那个 owner，然后把 ``credential_revision`` 抬一
        （``effective_credential_revision + 1``）+ 盖 ``updated_at``；CAS
        （``WHERE agent_uid=? AND status='active' AND credential_revision=?``）必须
        恰好命中一行，否则整笔回滚（:func:`_require_single_row` ⇒ ``revision_conflict``）。

        三条**不做**（「owner 手动重置」不是归属 / 授权变更）：

        - 不抬 ``revision``（``expected_revision`` 的 CAS 版本不变，客户端不用重读）；
        - 不改 grants（授权集合原样保留）；
        - 不写 ``agent_ownership_events``（key 层面的操作不留归属事件）。

        提交后旧凭据在下一次业务请求即 ``authz_stale`` —— 真正的撤销在 ``flow.db``
        由调用方（``identity_provisioning.rotate_agent_key``）完成；本函数先抬纪元
        是刻意的 fail-safe 顺序：任何后续失败都不会让旧 key 继续可用。

        Args:
            agent_uid: 被重置的智能体。
            owner_uid: 服务端从认证身份得到的期望 owner（不是请求体值）。

        Returns:
            新的凭据纪元（``credential_revision`` 的新值）。

        Raises:
            OwnershipError: ``agent_not_bound``（没有 active 绑定）/
                ``not_owner``（绑定在、但 owner 不是传入的这个）/ ``revision_conflict``
                （读到的那一版在写之前被别的事务改掉了；整笔回滚）。
        """
        agent = _uid(agent_uid, "agent_uid")
        owner = _uid(owner_uid, "owner_uid")
        with self.store.transaction() as conn:
            current = _ownership_row(conn, agent)
            if current is None or current.status != "active":
                raise OwnershipError(CODE_AGENT_NOT_BOUND, f"智能体 {agent} 没有 active 归属绑定")
            if current.owner_uid != owner:
                raise OwnershipError(
                    CODE_NOT_OWNER,
                    f"凭据重置只允许绑定的 owner 本人（{current.owner_uid}）触发",
                )
            now = _now()
            expected = current.effective_credential_revision
            revision = int(expected) + 1
            cursor = conn.execute(
                "UPDATE agent_ownership SET credential_revision = ?, updated_at = ?"
                " WHERE agent_uid = ? AND status = 'active' AND credential_revision = ?",
                (revision, now, agent, int(expected)),
            )
            _require_single_row(
                cursor, agent_uid=agent, revision=int(expected), action="重置凭据"
            )
        logger.info(
            "[ownership] 凭据纪元已重置 agent=%s credential_revision=%s",
            agent,
            revision,
        )
        return revision

    # ── 请求 / 确认 / 拒绝 ────────────────────────────────────────

    def request_binding(
        self,
        agent_uid: str,
        target_owner_uid: str,
        *,
        idempotency_key: str,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
    ) -> tuple[str, str]:
        """智能体发起归属请求 · Agent asks to be owned by a human.

        Args:
            agent_uid: 发起方（智能体自己的 uid，P2 从 agent 凭据解析）。
            target_owner_uid: 目标 owner（人类 uid）。
            idempotency_key: 幂等键；同 ``(agent_uid, key)`` 重复提交返回**同一**
                request。空串 = 不做幂等（每次都是新请求）。
            ttl_seconds: 有效期（秒）。``0`` = 立即可过期（运维 / 测试用）。

        Returns:
            ``(request_id, claim_token)``。**token 只在这里出现一次**；
            幂等重放时 ``claim_token`` 为 ``""``（库里只有哈希，重发不出来）。

        Raises:
            OwnershipError: ``ownership_exists``（已有 active 绑定，换绑必须先 revoke）、
                ``invalid_uid``、``invalid_target_owner``（自己认领自己）、``invalid_ttl``。
        """
        agent = _uid(agent_uid, "agent_uid")
        owner = _uid(target_owner_uid, "target_owner_uid")
        if agent == owner:
            raise OwnershipError(CODE_INVALID_TARGET_OWNER, "智能体不能把自己认领成 owner")
        key = _idempotency_key(idempotency_key)
        ttl = _ttl_seconds(ttl_seconds)

        token = secrets.token_urlsafe(32)
        token_hash = hash_token(token)
        request_id = uuid.uuid4().hex
        created_at = _now()
        expires_at = (datetime.now() + timedelta(seconds=ttl)).strftime(TIME_FMT)  # noqa: DTZ005

        failure: OwnershipError | None = None
        replay_id = ""
        with self.store.transaction() as conn:
            active = _ownership_row(conn, agent)
            if active is not None and active.status == "active":
                failure = OwnershipError(
                    CODE_OWNERSHIP_EXISTS,
                    f"智能体 {agent} 已绑定 owner {active.owner_uid}（revision={active.revision}）；"
                    " 换绑必须先 revoke 再重新申请",
                )
            else:
                if key:
                    existing = _request_by_key(conn, agent, key)
                    if existing is not None:
                        if existing.expired() or existing.status == "expired":
                            # #320：键指向一条**已过期**的请求 ⇒ 它不是活请求，不能原样
                            # 重放（死请求：owner confirm 410、agent 换票永远等不到）。
                            # 先按惰性语义落成终态并让出幂等键，再签一条新的（新 id /
                            # 新 expires_at / 新 claim_token），下一步的 confirm / exchange
                            # 才能走通。**未过期**的重放语义不变（同 id + 空 token）。
                            _expire_pending_request(conn, existing, superseded_by=request_id)
                            _release_idempotency_key(conn, existing)
                        else:
                            replay_id = existing.request_id
                if not replay_id:
                    try:
                        conn.execute(
                            "INSERT INTO agent_ownership_requests"
                            " (request_id, agent_uid, target_owner_uid, token_hash, status,"
                            "  revision, idempotency_key, created_at, expires_at,"
                            "  decided_at, decided_by)"
                            " VALUES (?, ?, ?, ?, 'pending', 1, ?, ?, ?, '', '')",
                            (
                                request_id,
                                agent,
                                owner,
                                token_hash,
                                key,
                                created_at,
                                expires_at,
                            ),
                        )
                    except sqlite3.IntegrityError:
                        # 并发同键：唯一索引替我们裁决，输家读赢家那一行。
                        winner = _request_by_key(conn, agent, key) if key else None
                        if winner is None:
                            raise
                        replay_id = winner.request_id
                    else:
                        _event(
                            conn,
                            agent_uid=agent,
                            owner_uid=owner,
                            action="request",
                            actor_uid=agent,
                            actor_kind="agent",
                            request_id=request_id,
                            revision=1,
                            reason=f"expires_at={expires_at}",
                        )

        if failure is not None:
            raise failure
        if replay_id:
            logger.info("[ownership] 绑定请求幂等重放 agent=%s request=%s", agent, replay_id)
            return replay_id, ""
        logger.info(
            "[ownership] 绑定请求已创建 agent=%s request=%s expires_at=%s",
            agent,
            request_id,
            expires_at,
        )
        return request_id, token

    def confirm(
        self,
        request_id: str,
        actor_uid: str,
        *,
        initial_grants: Iterable[str | Sequence[str]] | None = None,
    ) -> Ownership:
        """目标 owner 本人确认绑定 · The target human confirms the binding.

        同一事务里写三件事：``agent_ownership``（active）+ 授权集合
        （默认 self 七项 ∪ ``initial_grants``）+ 审计事件。

        Args:
            request_id: 请求 id。
            actor_uid: 操作人 uid（**必须**等于请求里的 ``target_owner_uid``）。
            initial_grants: 确认时一并授予的作用域（可含 owner 组）。

        Returns:
            确认后的归属事实（``revision`` 为新的版本号）。

        Raises:
            OwnershipError: ``request_not_found`` / ``not_target_owner`` /
                ``request_expired``（同事务里把该请求标 ``expired`` 并留痕）/
                ``already_decided``（已 rejected / cancelled）/
                ``ownership_exists``（该 agent 已有别的 active 绑定）/
                ``revision_conflict``（换绑那一刻原行被别的事务改掉了；
                整笔回滚 —— 绑定、授权、请求状态与事件一条都不写）。

        重复 confirm 幂等：请求已 ``confirmed`` 且绑定仍是同一 owner ⇒ 原样返回现状，
        **不写事件、不动 revision**。
        """
        rid = _request_id(request_id)
        actor = _uid(actor_uid, "actor_uid")
        requested = normalize_grants(initial_grants)  # 参数先校验（早失败、不进事务）

        binding: Ownership | None = None
        failure: OwnershipError | None = None
        with self.store.transaction() as conn:
            request = _request_row(conn, rid)
            if request is None:
                failure = OwnershipError(CODE_REQUEST_NOT_FOUND, f"绑定请求不存在：{rid}")
            elif request.status == "confirmed":
                current = _ownership_row(conn, request.agent_uid)
                if current is not None and current.owner_uid == request.target_owner_uid:
                    binding = current
                else:
                    failure = OwnershipError(
                        CODE_ALREADY_DECIDED,
                        f"请求已确认，但当前绑定与请求不一致（{request.agent_uid}）",
                    )
            elif request.status != "pending":
                failure = OwnershipError(CODE_ALREADY_DECIDED, f"请求已是终态：{request.status}")
            elif actor != request.target_owner_uid:
                failure = OwnershipError(
                    CODE_NOT_TARGET_OWNER,
                    "只有请求里指定的目标 owner 本人能确认绑定",
                )
            elif request.expires_at and request.expires_at <= _now():
                # 惰性过期：先把「为什么没成」落账，**再**报错。
                # 报错在 with 之外抛出，否则这条 UPDATE 会被 ROLLBACK 掉。
                _expire_pending_request(conn, request)
                failure = OwnershipError(
                    CODE_REQUEST_EXPIRED, f"绑定请求已过期（{request.expires_at}）"
                )
            else:
                binding, failure = self._activate(conn, request, actor, requested)

        if failure is not None:
            raise failure
        assert binding is not None  # 供类型检查器：上面两条分支必有一条赋值
        return binding

    def _activate(
        self,
        conn: sqlite3.Connection,
        request: OwnershipRequest,
        actor: str,
        requested: Sequence[tuple[str, str]],
    ) -> tuple[Ownership | None, OwnershipError | None]:
        """在**已有事务**里把一条 pending 请求落成 active 绑定。"""
        now = _now()
        current = _ownership_row(conn, request.agent_uid)
        if current is not None and current.status == "active":
            return None, OwnershipError(
                CODE_OWNERSHIP_EXISTS,
                f"智能体 {request.agent_uid} 已绑定 owner {current.owner_uid}",
            )

        if current is None:
            revision = 1
            conn.execute(
                "INSERT INTO agent_ownership"
                " (agent_uid, owner_uid, status, revision, credential_revision,"
                "  created_at, confirmed_at, revoked_at, updated_at)"
                " VALUES (?, ?, 'active', ?, ?, ?, ?, '', ?)",
                (
                    request.agent_uid,
                    request.target_owner_uid,
                    revision,
                    revision,
                    now,
                    now,
                    now,
                ),
            )
            action = "confirm"
        else:
            # 换绑：撤销后再确认。revision 与 credential_revision **都只增不减** ——
            # 撤销前的旧凭据记着老纪元，永远追不上新值（旧 key 全部失效）。
            revision = int(current.revision) + 1
            credential_revision = current.effective_credential_revision + 1
            # 条件更新（CAS）：状态与版本都取**事务内读到的值**。这条 UPDATE 是
            # 本分支的第一笔写，命中 0 行 ⇒ 抛错让整笔事务回滚（授权行、请求状态、
            # 事件一条都不写）。
            cursor = conn.execute(
                "UPDATE agent_ownership"
                " SET owner_uid = ?, status = 'active', revision = ?,"
                "     credential_revision = ?, confirmed_at = ?,"
                "     revoked_at = '', updated_at = ?"
                " WHERE agent_uid = ? AND status = ? AND revision = ?",
                (
                    request.target_owner_uid,
                    revision,
                    credential_revision,
                    now,
                    now,
                    request.agent_uid,
                    current.status,
                    current.revision,
                ),
            )
            _require_single_row(
                cursor, agent_uid=request.agent_uid, revision=current.revision, action="换绑"
            )
            action = "regrant"

        # 授权集合同事务写入：默认 self 七项 ∪ 确认时勾选 —— 换绑时**重置**成
        # 这套基线（不静默继承上一次绑定给的 owner 组权限）。
        grants = sorted(set(normalize_grants(DEFAULT_SELF_GRANTS)) | set(requested))
        _replace_grants(conn, request.agent_uid, grants, granted_by=actor, now=now)

        conn.execute(
            "UPDATE agent_ownership_requests"
            " SET status = 'confirmed', revision = ?, decided_at = ?, decided_by = ?"
            " WHERE request_id = ? AND status = 'pending'",
            (revision, now, actor, request.request_id),
        )
        _event(
            conn,
            agent_uid=request.agent_uid,
            owner_uid=request.target_owner_uid,
            action=action,
            actor_uid=actor,
            actor_kind="human",
            request_id=request.request_id,
            revision=revision,
            reason=_scope_summary(grants),
        )
        logger.info(
            "[ownership] 绑定已确认 agent=%s owner=%s revision=%d grants=%d",
            request.agent_uid,
            request.target_owner_uid,
            revision,
            len(grants),
        )
        return _ownership_row(conn, request.agent_uid), None

    def reject(self, request_id: str, actor_uid: str) -> OwnershipRequest:
        """目标 owner 本人拒绝请求 · The target human declines.

        Raises:
            OwnershipError: ``request_not_found`` / ``not_target_owner`` /
                ``request_expired``（同事务里标 expired）/ ``already_decided``。

        重复 reject 幂等：已 ``rejected`` ⇒ 原样返回，不写第二遍事件。
        """
        rid = _request_id(request_id)
        actor = _uid(actor_uid, "actor_uid")

        result: OwnershipRequest | None = None
        failure: OwnershipError | None = None
        with self.store.transaction() as conn:
            request = _request_row(conn, rid)
            if request is None:
                failure = OwnershipError(CODE_REQUEST_NOT_FOUND, f"绑定请求不存在：{rid}")
            elif request.status == "rejected":
                result = request
            elif request.status != "pending":
                failure = OwnershipError(CODE_ALREADY_DECIDED, f"请求已是终态：{request.status}")
            elif actor != request.target_owner_uid:
                failure = OwnershipError(
                    CODE_NOT_TARGET_OWNER, "只有请求里指定的目标 owner 本人能拒绝绑定"
                )
            elif request.expires_at and request.expires_at <= _now():
                _expire_pending_request(conn, request)
                failure = OwnershipError(
                    CODE_REQUEST_EXPIRED, f"绑定请求已过期（{request.expires_at}）"
                )
            else:
                now = _now()
                conn.execute(
                    "UPDATE agent_ownership_requests"
                    " SET status = 'rejected', decided_at = ?, decided_by = ?"
                    " WHERE request_id = ? AND status = 'pending'",
                    (now, actor, rid),
                )
                _event(
                    conn,
                    agent_uid=request.agent_uid,
                    owner_uid=request.target_owner_uid,
                    action="reject",
                    actor_uid=actor,
                    actor_kind="human",
                    request_id=rid,
                    revision=request.revision,
                )
                result = _request_row(conn, rid)

        if failure is not None:
            raise failure
        assert result is not None
        return result

    # ── 撤销 ──────────────────────────────────────────────────────

    def revoke(
        self,
        agent_uid: str,
        actor_uid: str,
        actor_kind: str = "human",
        *,
        reason: str = "",
    ) -> Ownership:
        """撤销归属绑定 · Revoke a binding.

        撤销权：**owner 本人** 或 ``actor_kind='admin'``（管理员只能撤销，不能建立
        绑定或授予权限）。``revision += 1`` 且 ``credential_revision += 1`` ⇒
        旧纪元的凭据下一次请求即失败（``binding_revoked`` / ``authz_stale``）。

        Raises:
            OwnershipError: ``agent_not_bound``（没有绑定）/
                ``invalid_actor_kind`` / ``not_owner``（既不是 owner 也不是 admin）/
                ``revision_conflict``（读到的那一版在写之前被别的事务改掉了；
                整笔回滚、未写事件，重读后重试即可）。

        幂等：已是 ``revoked`` ⇒ 原样返回（不写第二遍事件、不再加 revision）。
        """
        agent = _uid(agent_uid, "agent_uid")
        actor = _uid(actor_uid, "actor_uid")
        kind = str(actor_kind or "").strip().lower()
        if kind not in ACTOR_KINDS:
            raise OwnershipError(
                CODE_INVALID_ACTOR_KIND, f"actor_kind 必须是 {'/'.join(ACTOR_KINDS)}"
            )

        with self.store.transaction() as conn:
            current = _ownership_row(conn, agent)
            if current is None:
                raise OwnershipError(CODE_AGENT_NOT_BOUND, f"智能体 {agent} 没有归属绑定")
            if current.status == "revoked":
                return current
            self._require_owner_or_admin(current, actor, kind, action="撤销")
            now = _now()
            revision = int(current.revision) + 1
            credential_revision = current.effective_credential_revision + 1
            # 条件更新（CAS）：``status`` / ``revision`` 都是**事务内读到的值** ——
            # 两者一起进 WHERE，才谈得上「撤销的是我刚判断过的那一版」。
            cursor = conn.execute(
                "UPDATE agent_ownership"
                " SET status = 'revoked', revision = ?, credential_revision = ?,"
                "     revoked_at = ?, updated_at = ?"
                " WHERE agent_uid = ? AND status = 'active' AND revision = ?",
                (revision, credential_revision, now, now, agent, current.revision),
            )
            # 命中 0 行 ⇒ 事务回滚（事件也不写）：见 :func:`_require_single_row`。
            _require_single_row(
                cursor, agent_uid=agent, revision=current.revision, action="撤销"
            )
            _event(
                conn,
                agent_uid=agent,
                owner_uid=current.owner_uid,
                action="revoke",
                actor_uid=actor,
                actor_kind=kind,
                revision=revision,
                reason=reason,
            )
            updated = _ownership_row(conn, agent)
        logger.info(
            "[ownership] 绑定已撤销 agent=%s owner=%s actor_kind=%s revision=%s",
            agent,
            updated.owner_uid if updated else "",
            kind,
            updated.revision if updated else "",
        )
        assert updated is not None
        return updated

    @staticmethod
    def _require_owner_or_admin(
        current: Ownership, actor: str, kind: str, *, action: str
    ) -> None:
        if kind == "admin":
            return
        if kind == "agent":
            raise OwnershipError(
                CODE_NOT_OWNER, f"智能体不能{action}自己的绑定（只有 owner 本人或管理员）"
            )
        if actor != current.owner_uid:
            raise OwnershipError(
                CODE_NOT_OWNER, f"{action}只允许绑定的 owner 本人（{current.owner_uid}）或管理员"
            )

    # ── 查询 ──────────────────────────────────────────────────────

    def get_binding(self, agent_uid: str) -> Ownership | None:
        """取归属事实（**任何状态**都返回；调用方自己判 ``status``）. """
        agent = _uid(agent_uid, "agent_uid")
        return _ownership_row(self.store.connection, agent)

    def list_agents_of(self, owner_uid: str, *, include_revoked: bool = False) -> list[Ownership]:
        """列某个人的智能体（缺省只看 active）· Agents owned by a human."""
        owner = _uid(owner_uid, "owner_uid")
        sql = "SELECT * FROM agent_ownership WHERE owner_uid = ?"
        if not include_revoked:
            sql += " AND status = 'active'"
        sql += " ORDER BY created_at, agent_uid"
        rows = self.store.connection.execute(sql, (owner,))
        return [_ownership_from_row(row) for row in rows]

    def get_request(self, request_id: str) -> OwnershipRequest | None:
        """取一条请求（含已决定 / 已过期的历史行）. """
        rid = str(request_id or "").strip()
        if not rid:
            return None
        return _request_row(self.store.connection, rid)

    def list_events(self, agent_uid: str) -> list[dict[str, Any]]:
        """某 agent 的审计轨迹（追加表原样返回，按写入顺序）. """
        agent = _uid(agent_uid, "agent_uid")
        rows = self.store.connection.execute(
            "SELECT * FROM agent_ownership_events WHERE agent_uid = ? ORDER BY event_id",
            (agent,),
        )
        return [dict(row) for row in rows]

    # ── 授权 ──────────────────────────────────────────────────────

    def set_grants(
        self,
        agent_uid: str,
        actor_uid: str,
        grants: Iterable[str | Sequence[str]] | None,
        *,
        actor_kind: str = "human",
        expected_revision: int | None = None,
        reason: str = "",
    ) -> Ownership:
        """**完整替换**授权集合 · Replace the whole grant set.

        为什么是完整集合而不是增量：增量在并发勾选时会丢权限，也难做审计快照
        （设计 §六）。改动时 ``revision += 1``（授权 CAS 版本；``credential_revision``
        **不抬** —— 长期凭据继续有效，权限集合每请求实时读取）。

        **幂等（#51 P5b）**：新集合与现状**逐条相同** ⇒ 原样返回现状，不抬
        ``revision``、不写事件。HTTP 侧是 ``PUT``：同一份请求重复发不该有副作用 ——
        抬版本会让调用方的 ``expected_revision`` 立刻作废，一次重复提交不该有这种代价。

        **条件更新（CAS，P3 + P5b）**：

        * ``expected_revision`` 给了就必须等于**事务内读到**的 ``revision``，否则
          ``revision_conflict``（丢失更新防护：调用方以为的版本已被别人改过）；
        * 写之前仍按「事务内读到的 revision」做条件更新（:func:`_require_single_row`），
          两条一起表达「改的是我刚判断过的那一版」。

        Args:
            expected_revision: 调用方读到的版本号（``None`` = 不做版本比对）。
            reason: 可选说明（落进 ``grant`` 事件，与作用域摘要拼在一起）。

        Raises:
            OwnershipError: ``agent_not_bound``（没有 active 绑定）/ ``not_owner`` /
                ``invalid_actor_kind`` / ``unknown_scope`` / ``scope_not_grantable`` /
                ``acting_as_mismatch`` /
                ``revision_conflict``（``expected_revision`` 与现状不符，或读到的那一版
                在写之前被别的事务改掉了；整笔回滚 —— 授权表与事件都不写，重读后重试即可）。

        不校验「owner 自己在项目里有没有这个权限」—— 那是设置期的天花板检查
        （``flow/grant_ceiling``，由接口层 / CLI 在**调用本方法之前**做）与运行时的
        项目 ACL（``flow/authz``）。本层只管身份账本，不读 flow.db。
        """
        agent = _uid(agent_uid, "agent_uid")
        actor = _uid(actor_uid, "actor_uid")
        kind = str(actor_kind or "").strip().lower()
        if kind not in ACTOR_KINDS:
            raise OwnershipError(
                CODE_INVALID_ACTOR_KIND, f"actor_kind 必须是 {'/'.join(ACTOR_KINDS)}"
            )
        expected = _expected_revision(expected_revision)
        normalized = normalize_grants(grants)
        note = _reason(reason)

        with self.store.transaction() as conn:
            current = _ownership_row(conn, agent)
            if current is None or current.status != "active":
                raise OwnershipError(CODE_AGENT_NOT_BOUND, f"智能体 {agent} 没有 active 归属绑定")
            self._require_owner_or_admin(current, actor, kind, action="修改授权")
            # 丢失更新防护先于幂等判定：调用方说「我认为版本是 N」，而现状已是 N+1，
            # 哪怕授权集合碰巧相同，它的前提也已经不成立（它读到的世界过期了）。
            if expected is not None and expected != int(current.revision):
                raise OwnershipError(
                    CODE_REVISION_CONFLICT,
                    f"expected_revision={expected} 与当前 revision={current.revision} 不一致"
                    f"（agent={agent}）：本次未写任何事件、未改 revision",
                )
            existing = _grant_pairs(conn, agent)
            if existing == normalized:
                logger.info(
                    "[ownership] 授权未变（幂等）agent=%s revision=%s grants=%d",
                    agent,
                    current.revision,
                    len(normalized),
                )
                return current
            updated = self._commit_grant_change(
                conn,
                current,
                agent=agent,
                actor=actor,
                kind=kind,
                normalized=normalized,
                note=note,
            )
        logger.info(
            "[ownership] 授权已替换 agent=%s revision=%d grants=%d",
            agent,
            updated.revision,
            len(normalized),
        )
        return updated

    def _commit_grant_change(
        self,
        conn: sqlite3.Connection,
        current: Ownership,
        *,
        agent: str,
        actor: str,
        kind: str,
        normalized: Sequence[tuple[str, str]],
        note: str,
    ) -> Ownership:
        """授权集合**真的变了**：抬 revision（CAS）→ 换授权行 → 写一条 ``grant`` 事件。

        ``set_grants`` 与 ``set_default_authorization`` 的**唯一**共同尾部 —— 版本线、
        条件更新、事件形状必须逐字同源（两条入口各写一份，迟早会在其中一条上漂）。
        调用方持有事务，并负责权限、``expected_revision`` 与幂等判定。

        只抬 ``revision``（授权 CAS 版本）；``credential_revision``（凭据纪元）不动 ⇒
        长期凭据继续有效，新增 / 回收的权限在下一次请求的实时授权判定里立刻生效。
        """
        revision = int(current.revision) + 1
        now = _now()
        # 🔴 顺序：**先** CAS 命中原行，**再**换授权行。反过来就会在「命中 0 行」
        # 时留下半笔写入（授权被换了、绑定没加版本），而 ROLLBACK 只救得了
        # 抛错之前没提交的东西 —— 早失败才是干净失败。
        cursor = conn.execute(
            "UPDATE agent_ownership SET revision = ?, updated_at = ?"
            " WHERE agent_uid = ? AND status = 'active' AND revision = ?",
            (revision, now, agent, current.revision),
        )
        _require_single_row(
            cursor, agent_uid=agent, revision=current.revision, action="修改授权"
        )
        _replace_grants(conn, agent, normalized, granted_by=actor, now=now)
        event_reason = _scope_summary(normalized)
        if note:
            event_reason = f"{event_reason} | {note}"
        _event(
            conn,
            agent_uid=agent,
            owner_uid=current.owner_uid,
            action="grant",
            actor_uid=actor,
            actor_kind=kind,
            revision=revision,
            reason=event_reason,
        )
        updated = _ownership_row(conn, agent)
        assert updated is not None
        return updated

    def set_default_authorization(
        self,
        agent_uid: str,
        actor_uid: str,
        *,
        enabled: bool,
        actor_kind: str = "human",
        expected_revision: int | None = None,
        reason: str = "",
    ) -> Ownership:
        """默认授权开关（#395）· Toggle the standing owner delegation for one agent.

        ``enabled=True`` = 给该 agent 加 ``(owner:delegate, owner)`` 这一行；
        ``enabled=False`` = **只**删这一行。其余授权（含 self 七项与已有的 `:owner`
        变体）原样保留 —— 开关不复制、也不清理逐项授权。

        **幂等**：开关状态已经是目标值 ⇒ 原样返回现状，不抬 ``revision``、不写事件
        （与 :meth:`set_grants` 同一条 PUT 语义：重复提交不该让调用方的
        ``expected_revision`` 无端作废）。

        状态真变了 ⇒ 按**现有 grant 变更规则**走：``revision += 1`` + 一条 ``grant``
        事件（``actor_uid`` 是切换的人、``actor_kind`` 记 ``human``，``reason`` 里
        带授权摘要与 ``default_authorization=enabled|disabled`` 说明）。``credential_revision``
        不抬 —— 关掉开关只是回收授权，权限判定每请求实时读取，长期凭据照常有效。

        Args:
            enabled: 目标开关状态（布尔值；别的类型 ⇒ ``invalid_enabled``）。
            expected_revision: 调用方读到的版本号（``None`` = 不做版本比对）。
            reason: 可选说明（拼在事件 ``reason`` 摘要之后）。

        Raises:
            OwnershipError: ``agent_not_bound``（没有 active 绑定）/ ``not_owner`` /
                ``invalid_actor_kind`` / ``invalid_enabled`` /
                ``revision_conflict``（``expected_revision`` 与现状不符，或读到的那一版
                在写之前被别的事务改掉了；整笔回滚）。
        """
        agent = _uid(agent_uid, "agent_uid")
        actor = _uid(actor_uid, "actor_uid")
        kind = str(actor_kind or "").strip().lower()
        if kind not in ACTOR_KINDS:
            raise OwnershipError(
                CODE_INVALID_ACTOR_KIND, f"actor_kind 必须是 {'/'.join(ACTOR_KINDS)}"
            )
        if not isinstance(enabled, bool):
            raise OwnershipError(CODE_INVALID_ENABLED, "enabled 必须是布尔值 true / false")
        expected = _expected_revision(expected_revision)
        note = _reason(f"default_authorization={'enabled' if enabled else 'disabled'}")
        if reason:
            note = f"{note} | {_reason(reason)}"
        delegate = (OWNER_DELEGATE_SCOPE, "owner")

        with self.store.transaction() as conn:
            current = _ownership_row(conn, agent)
            if current is None or current.status != "active":
                raise OwnershipError(CODE_AGENT_NOT_BOUND, f"智能体 {agent} 没有 active 归属绑定")
            self._require_owner_or_admin(current, actor, kind, action="修改授权")
            if expected is not None and expected != int(current.revision):
                raise OwnershipError(
                    CODE_REVISION_CONFLICT,
                    f"expected_revision={expected} 与当前 revision={current.revision} 不一致"
                    f"（agent={agent}）：本次未写任何事件、未改 revision",
                )
            existing = set(_grant_pairs(conn, agent))
            desired = (existing | {delegate}) if enabled else (existing - {delegate})
            normalized = sorted(desired)
            if normalized == sorted(existing):
                logger.info(
                    "[ownership] 默认授权未变（幂等）agent=%s revision=%s enabled=%s",
                    agent,
                    current.revision,
                    enabled,
                )
                return current
            updated = self._commit_grant_change(
                conn,
                current,
                agent=agent,
                actor=actor,
                kind=kind,
                normalized=normalized,
                note=note,
            )
        logger.info(
            "[ownership] 默认授权%s agent=%s revision=%d",
            "已开启" if enabled else "已关闭",
            agent,
            updated.revision,
        )
        return updated

    def list_grants(self, agent_uid: str) -> list[Grant]:
        """列某 agent 的授权集合（按 scope, acting_as 排序）. """
        agent = _uid(agent_uid, "agent_uid")
        rows = self.store.connection.execute(
            "SELECT * FROM agent_permission_grants WHERE agent_uid = ?"
            " ORDER BY acting_as, scope",
            (agent,),
        )
        return [_grant_from_row(row) for row in rows]

    def backfill_default_grants(
        self,
        *,
        actor_uid: str = "",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """给「有 active 绑定、但一条授权都没有」的智能体补上默认 self 七项。

        为什么需要它：``#51 P5a`` 起授权变成**运行时**判据 —— 绑定有效但没有授权行的
        智能体，下一次受保护调用就会 ``grant_missing``。P5a 之前建立的绑定里有一批
        正是这种形态（``confirm`` 之外的路径直接写表：部署脚本、离线修复、测试夹具），
        不回填就会在升级当天把在跑的智能体按在地上。

        🔴 四条边界（每条都有对应用例）：

        1. **只补默认 self 七项**（``DEFAULT_SELF_GRANTS``）：**不推断** owner 组授权 ——
           「代表 owner 行动」是 owner 的显式决定，不能由一次回填代劳。
        2. **只碰 active 绑定**：``revoked`` 的绑定一行都不动（它下次要重新 request +
           confirm，届时按当时的授权基线重写）。
        3. **只补「零授权」的**：已有任何一行授权的 agent 一律跳过 —— 空集合与
           「被刻意收窄到一个子集」在库里看起来一样，但后者是人的决定，不该被覆盖。
        4. **不动 revision / credential_revision**：回填不是授权变更（不是
           ``set_grants``），也不该让任何在跑的凭据失效 —— 那正好是这次升级要避免的事故。
           审计照样写一条 ``grant`` 事件（``actor_kind=system``），带当前 revision。

        幂等：``INSERT OR IGNORE`` + 「零授权才补」两条一起保证重复执行不新增行、
        不重复写事件（第二次跑时这些 agent 已有授权 ⇒ 进 skipped）。

        Args:
            actor_uid: 记进审计的操作人（离线运维留空即 ``system``）。
            dry_run: 只报告要补谁，**一个字节都不写**。

        Returns:
            ``{"dry_run", "scanned", "backfilled", "skipped", "scopes"}`` ——
            ``backfilled`` / ``skipped`` 是排好序的 uid 列表（可审计、可对照）。
        """
        actor = str(actor_uid or "").strip()
        defaults = normalize_grants(DEFAULT_SELF_GRANTS)
        scopes = [scope for scope, _acting in defaults]

        def _probe(conn: sqlite3.Connection) -> tuple[list[str], list[str]]:
            rows = conn.execute(
                "SELECT * FROM agent_ownership WHERE status = 'active' ORDER BY agent_uid"
            ).fetchall()
            todo: list[str] = []
            done: list[str] = []
            for row in rows:
                binding = _ownership_from_row(row)
                granted = conn.execute(
                    "SELECT 1 FROM agent_permission_grants WHERE agent_uid = ? LIMIT 1",
                    (binding.agent_uid,),
                ).fetchone()
                (done if granted is not None else todo).append(binding.agent_uid)
            return todo, done

        if dry_run:
            todo, done = _probe(self.store.connection)
            return {
                "dry_run": True,
                "scanned": len(todo) + len(done),
                "backfilled": todo,
                "skipped": done,
                "scopes": scopes,
            }

        todo: list[str] = []
        done: list[str] = []
        with self.store.transaction() as conn:
            todo, done = _probe(conn)
            now = _now()
            for agent in todo:
                for scope, acting in defaults:
                    conn.execute(
                        "INSERT OR IGNORE INTO agent_permission_grants"
                        " (agent_uid, scope, acting_as, granted_by, granted_at)"
                        " VALUES (?, ?, ?, ?, ?)",
                        (agent, scope, acting, actor or SYSTEM_ACTOR_KIND, now),
                    )
                binding = _ownership_row(conn, agent)
                _event(
                    conn,
                    agent_uid=agent,
                    owner_uid=binding.owner_uid if binding is not None else "",
                    action="grant",
                    actor_uid=actor,
                    actor_kind=SYSTEM_ACTOR_KIND,
                    revision=int(binding.revision) if binding is not None else 0,
                    reason=f"backfill: {_scope_summary(defaults)}",
                )
        if todo:
            logger.info(
                "[ownership] 默认授权回填 agent=%d skipped=%d scopes=%d",
                len(todo),
                len(done),
                len(defaults),
            )
        return {
            "dry_run": False,
            "scanned": len(todo) + len(done),
            "backfilled": todo,
            "skipped": done,
            "scopes": scopes,
        }

    def has_grant(
        self,
        agent_uid: str,
        scope: str,
        acting_as: str = "self",
        *,
        imply_write: bool = True,
    ) -> bool:
        """这个 agent 有没有这项授权 · Does the agent hold this grant.

        Args:
            scope: 作用域名（未知作用域 ⇒ ``False``，不抛错）。
            acting_as: ``self`` / ``owner``。
            imply_write: 缺省 ``True`` —— 「写隐含读」（设计 §三）。

        注意：**只看授权表**，不判绑定状态；绑定有效性由运行时 gate（P1）叠加，
        两者缺一不可（``生效 = 绑定有效 ∧ 有授权 ∧ ACL 允许``）。
        """
        try:
            agent = _uid(agent_uid, "agent_uid")
        except OwnershipError:
            return False
        value = str(scope or "").strip()
        acting = str(acting_as or "").strip().lower()
        canonical = scope_acting_as(value)
        if not canonical or acting != canonical:
            return False
        probes = [(value, acting)]
        if imply_write:
            # 「写隐含读」⇒ 问 read 时，持有同域的 write 也算有；问 write 时只看 write。
            probes.extend(
                (write, acting) for write, read in WRITE_IMPLIES_READ.items() if read == value
            )
        for probe_scope, probe_acting in probes:
            row = self.store.connection.execute(
                "SELECT 1 FROM agent_permission_grants"
                " WHERE agent_uid = ? AND scope = ? AND acting_as = ?",
                (agent, probe_scope, probe_acting),
            ).fetchone()
            if row is not None:
                return True
        return False


__all__ = [
    "ACCOUNT_TABLES",
    "ACTING_AS",
    "ACTOR_KINDS",
    "CODE_ACTING_AS_MISMATCH",
    "CODE_AGENT_NOT_BOUND",
    "CODE_ALREADY_DECIDED",
    "CODE_AUTHZ_STALE",
    "CODE_BINDING_REVOKED",
    "CODE_INVALID_ACTOR_KIND",
    "CODE_INVALID_ENABLED",
    "CODE_INVALID_IDEMPOTENCY_KEY",
    "CODE_INVALID_TARGET_OWNER",
    "CODE_INVALID_TTL",
    "CODE_INVALID_UID",
    "CODE_NOT_OWNER",
    "CODE_NOT_TARGET_OWNER",
    "CODE_OWNER_INACTIVE",
    "CODE_OWNER_MISMATCH",
    "CODE_OWNERSHIP_EXISTS",
    "CODE_REQUEST_EXPIRED",
    "CODE_REQUEST_NOT_FOUND",
    "CODE_REVISION_CONFLICT",
    "CODE_SCOPE_NOT_GRANTABLE",
    "CODE_UNKNOWN_SCOPE",
    "DEFAULT_SELF_GRANTS",
    "DEFAULT_TTL_SECONDS",
    "EVENT_ACTIONS",
    "GRANTABLE_SCOPES",
    "NEVER_GRANTABLE_SCOPES",
    "OWNERSHIP_STATUSES",
    "OWNER_DELEGATE_SCOPE",
    "OWNER_SCOPES",
    "REQUEST_STATUSES",
    "REQUEST_STATUS_FILTERS",
    "SELF_SCOPES",
    "SYSTEM_ACTOR_KIND",
    "WRITE_IMPLIES_READ",
    "Grant",
    "IdentityNames",
    "Ownership",
    "OwnershipError",
    "OwnershipRequest",
    "OwnershipRequired",
    "OwnershipStore",
    "agents_of",
    "binding_of",
    "default_authorization_enabled",
    "display_name_of",
    "display_names_of",
    "grant_rows_of",
    "grants_of",
    "hash_token",
    "identity_names_of",
    "is_agent",
    "load_binding",
    "load_grants",
    "normalize_grants",
    "open_identity_db",
    "requests_of",
    "scope_acting_as",
    "subject_facts",
]
