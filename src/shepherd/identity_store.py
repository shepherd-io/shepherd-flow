"""内核身份账本 · Identity ledger — uid 的**唯一落账位置**。

真源：``docs/design/unified-uid.md`` §四（数据模型）/ §八（迁移第 1 档）

问题 · Why
----------
内核侧此前**没有任何身份表**：``runtime.db`` 只有 ``user_bindings`` /
``session_bindings``，两者存的是渠道 ID 字符串；智能体身份只在
``profiles/<p>/agent.json``（凭据快照），人类没有任何落账位置。

于是「同一个人在不同应用里是不同的人」成为结构性事实 —— 渠道标识被当成了身份。
本模块把「**这个人是谁**」（``identities.uid``）与「**怎么找到这个人**」
（``account_bindings``）彻底分开。

表 · Tables
------------
===============  ==========================================================
identities       uid 真源：``kind`` / ``handle`` / ``display_name`` / ``status``
account_bindings ``(channel, claim, external_id) → uid``，PK 三列；解绑软删
identity_unresolved 解析失败的审计行（不丢消息，按匿名来源处理）
account_binding_history 绑定行的**状态变迁留痕**（改绑 / 解绑）
identity_legacy_aliases ``<framework>:<profile>`` → uid 的存量别名
agent_ownership  agent → human 的**归属绑定**（单 owner，带 revision 版本线）
agent_ownership_requests 待确认 / 已决定 / 已过期的绑定请求（只存 token 哈希）
agent_ownership_events   归属每一步的追加审计（request/confirm/reject/expire/revoke/grant）
agent_permission_grants  授权天花板（scope × acting_as），与归属同库同事务
===============  ==========================================================

为什么多两张表（设计文档只列了三张）
------------------------------------
- ``account_binding_history``：设计文档 §十.6 要求「解绑后历史消息归属不变」，
  而 :func:`IdentityStore.bind` 的改绑（``allow_move=True``）必须**改**那一行
  （PK 是三元组，同一键不可能有两条活行）——旧归属只能进历史表，否则「改绑成功后
  历史行仍在」无法成立。
- ``identity_legacy_aliases``：设计文档 §五 第 4 步要求解析 ``<framework>:<profile>``
  别名。把它塞进 ``account_bindings``（``channel='legacy'``）会污染「渠道绑定」的
  语义，且会被 :func:`IdentityStore.list_bindings` 当成真实渠道回显。

纪律 · Discipline
-----------------
- **只做加法**：本模块只 ``CREATE TABLE IF NOT EXISTS`` 自己的表，不 ALTER 任何
  既有库（``runtime.db`` / ``memory.db`` / ``flute.db`` 一律不碰）。
- **路径在调用期解析**（:func:`get_identity_db_path`）：导入期读环境变量会让
  「测试换了临时目录、模块还指着生产库」这种半迁移状态复活（``paths.py`` §三）。
- **uid 不可变**：没有任何方法改写 ``identities.uid``；写入一律 ``INSERT`` 一次。
- **弱标识不自动合并**：``app`` / ``local`` 之间的合并必须人工确认 —— 本模块提供
  的是「拒绝 + 显式 ``allow_move``」，不是「猜一个最像的」。

Design: ``docs/design/unified-uid.md`` §四 · §五 · §八
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Self

from . import identity, paths

logger = logging.getLogger(__name__)

#: 库路径覆盖变量 · DB path override（缺省 ``$SHEPHERD_HOME/data/identity.db``）。
IDENTITY_DB_ENV = "SHEPHERD_IDENTITY_DB"
#: 缺省文件名 · Default file name under ``$SHEPHERD_HOME/data``.
IDENTITY_DB_FILE = "identity.db"
#: 合法的身份种类 · Allowed identity kinds.
KINDS = ("human", "agent", "app")  # app = 应用型主体（内置：内核通知、MCP 工具面）
#: 合法的账号状态 · Allowed statuses.
STATUSES = ("active", "disabled")
#: claim 的稳定范围（强 → 弱）· Claim stability scopes (strongest first).
CLAIM_SCOPES = ("global", "tenant", "app", "local")
#: 常见 claim 名 ⇒ 稳定范围 · Well-known claims → scope.
#: 未登记的 claim 按 ``app`` 处理（「某个应用里的标识」是最常见也最保守的假设）。
SCOPE_BY_CLAIM = {
    "user_id": "global",
    "uid": "global",
    "phone": "global",
    "email": "global",
    "union_id": "tenant",
    "open_id": "app",
    "openid": "app",
    "member_id": "tenant",
    "username": "local",
    "login": "local",
    "local_id": "local",
}
#: SQLite 忙等上限（毫秒）· Busy timeout for concurrent writers.
BUSY_TIMEOUT_MS = 5000
#: 单条字段的长度上限（防把整段响应体写进账本）· Field length guard.
_FIELD_MAX = 512
#: 用户自选展示名（``nickname``）的长度上限 · Max nickname length.
NICKNAME_MAX = 80


class IdentityStoreError(RuntimeError):
    """账本层的**显式**失败（参数不合格 / 身份不存在 / 冲突）。"""


class BindingConflict(IdentityStoreError):
    """同一 ``(channel, claim, external_id)`` 已指向另一个 uid（默认拒绝改绑）。"""


class EnrollmentRejected(IdentityStoreError):
    """外部 issuer 注册被显式拒绝（``code`` 是稳定理由，不复活、不改绑、不合并）。

    ``code`` 取值：``mapping_revoked`` / ``not_agent`` / ``disabled`` /
    ``handle_conflict`` / ``binding_dangling``。
    """

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = str(code or "")


def _now() -> str:
    """时间戳（与 flow 层同一口径）· Timestamp, local time."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def get_identity_db_path() -> str:
    """身份库路径：``SHEPHERD_IDENTITY_DB`` 覆盖，缺省 ``$SHEPHERD_HOME/data/identity.db``.

    **调用期解析**（不在模块导入期取）——测试 / 多实例切换靠它生效。
    """
    override = os.environ.get(IDENTITY_DB_ENV)
    if override:
        return os.path.expanduser(override)
    return os.path.join(paths.get_data_dir(), IDENTITY_DB_FILE)


def claim_scope(claim: str) -> str:
    """claim 名 ⇒ 稳定范围；未登记的一律 ``app``（保守：不拿它承担身份）."""
    return SCOPE_BY_CLAIM.get((claim or "").strip().lower(), "app")


def _clean(value: Any, *, field: str, required: bool = True) -> str:
    """归一化一个账本字段：``strip`` + 长度上限 + 必填校验。"""
    text = str(value or "").strip()
    if required and not text:
        raise IdentityStoreError(f"{field} 不能为空")
    if len(text) > _FIELD_MAX:
        raise IdentityStoreError(f"{field} 过长（>{_FIELD_MAX} 字符）")
    return text


def normalize_nickname(value: Any, *, uid: str = "") -> str:
    """归一化并校验用户自选展示名 · Validate a user-chosen nickname.

    ``strip`` 后允许空串（= 清除 nickname，展示回落 ``display_name``）；
    上限 ``NICKNAME_MAX`` 字符；不得含控制字符 / 换行；不得等于该身份的 uid。
    """
    if not isinstance(value, str):
        raise IdentityStoreError("nickname 必须是字符串")
    text = value.strip()
    if len(text) > NICKNAME_MAX:
        raise IdentityStoreError(f"nickname 过长（>{NICKNAME_MAX} 字符）")
    if any(ch in "\r\n" or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text):
        raise IdentityStoreError("nickname 不得含控制字符或换行")
    if uid and text.casefold() == uid.casefold():
        raise IdentityStoreError("nickname 不得等于 uid")
    return text


def _row_value(row: sqlite3.Row, key: str) -> Any:
    """老库可能没有新列：缺列按空串处理（只读路径不 ALTER）。

    ``sqlite3.Row`` 的 ``in`` 判的是**值**不是列名，必须查 ``keys()``。
    """
    if key in row.keys():  # noqa: SIM118
        return row[key]
    return ""


# ── 行对象 · Row objects ──────────────────────────────────────────────


@dataclass(frozen=True)
class Identity:
    """一条身份流水 · One identity row."""

    uid: str
    kind: str
    handle: str
    display_name: str
    status: str
    framework: str
    created_at: str
    updated_at: str
    #: 用户自选展示名（#386）：与 ``display_name`` 分开 —— 后者仍是 IdP / enrollment
    #: 真源，本列只由用户 / owner 通过 ``set_nickname`` 改写。空串 = 未设置。
    nickname: str = ""
    #: 最近一次露面（0.7.3 · #425）：本地时间串（``YYYY-MM-DD HH:MM:SS``），空串 =
    #: 从未记录（未知）。**只由** :func:`touch_last_seen` 写，覆盖式、无历史轨迹。
    last_seen_at: str = ""


@dataclass(frozen=True)
class Binding:
    """一条账号绑定 · One channel binding."""

    channel: str
    claim: str
    external_id: str
    uid: str
    scope: str
    label: str
    created_by: str
    created_at: str
    updated_at: str
    revoked_at: str = ""

    @property
    def revoked(self) -> bool:
        return bool(self.revoked_at)


@dataclass(frozen=True)
class EnrollmentResult:
    """一次外部 issuer 注册的结果：身份（新建或复用）+ 是否本次新建。"""

    identity: Identity
    created: bool


@dataclass(frozen=True)
class IdentityLink:
    """一条显式身份链接（alias → canonical）· One explicit identity link row.

    真源：``docs/design/approval-identity.md`` §四.1。M1 只有只读面
    （:func:`active_link_of` / :func:`canonical_human_uid`）；写入（link / unlink）
    由 M3 的 proven platform-admin CLI 负责。
    """

    link_id: str
    alias_uid: str
    canonical_uid: str
    status: str = "active"
    created_by: str = ""
    operator_profile: str = ""
    reason: str = ""
    created_at: str = ""
    updated_at: str = ""
    revoked_at: str = ""
    revoked_by: str = ""
    revoked_reason: str = ""


@dataclass(frozen=True)
class CanonicalLookup:
    """规范人类 uid 的只读查询结果 · Result of :func:`canonical_human_uid`.

    ``outcome`` 取值：

    - ``self``：没有任何 active 链接，``uid`` 原样（``via='self'``）；
    - ``linked``：跟随 active 链接到 ``canonical_uid``（``via='link'``）；
    - ``invalid``：链接断 / 成链 / 目标停用或非人类（**fail closed**，不回退 alias）；
    - ``unavailable``：账本读不动（IO / 缺表）。
    """

    uid: str
    via: str
    link_id: str = ""
    outcome: str = "self"
    detail: str = ""


def _link_from_row(row: sqlite3.Row) -> IdentityLink:
    return IdentityLink(
        link_id=str(row["link_id"] or ""),
        alias_uid=str(row["alias_uid"] or ""),
        canonical_uid=str(row["canonical_uid"] or ""),
        status=str(_row_value(row, "status") or ""),
        created_by=str(_row_value(row, "created_by") or ""),
        operator_profile=str(_row_value(row, "operator_profile") or ""),
        reason=str(_row_value(row, "reason") or ""),
        created_at=str(_row_value(row, "created_at") or ""),
        updated_at=str(_row_value(row, "updated_at") or ""),
        revoked_at=str(_row_value(row, "revoked_at") or ""),
        revoked_by=str(_row_value(row, "revoked_by") or ""),
        revoked_reason=str(_row_value(row, "revoked_reason") or ""),
    )


def _lookup_uid(value: Any) -> str:
    """归一化查询用 uid；形状不合格 ⇒ 空串（不抛错，按「查不到链接」处理）。"""
    try:
        return identity.normalize_uid(value)
    except identity.IdentityError:
        return ""


def _identity_from_row(row: sqlite3.Row) -> Identity:
    return Identity(
        uid=row["uid"],
        kind=row["kind"],
        handle=row["handle"] or "",
        display_name=row["display_name"] or "",
        status=row["status"] or "",
        framework=row["framework"] or "",
        created_at=row["created_at"] or "",
        updated_at=row["updated_at"] or "",
        nickname=str(_row_value(row, "nickname") or ""),
        last_seen_at=str(_row_value(row, "last_seen_at") or ""),
    )


def _binding_from_row(row: sqlite3.Row) -> Binding:
    return Binding(
        channel=row["channel"],
        claim=row["claim"],
        external_id=row["external_id"],
        uid=row["uid"],
        scope=row["scope"] or "",
        label=row["label"] or "",
        created_by=row["created_by"] or "",
        created_at=row["created_at"] or "",
        updated_at=row["updated_at"] or "",
        revoked_at=row["revoked_at"] or "",
    )


# ── 只读取数（绝不建库）· Read-only lookups ────────────────────────────
#
# 读接口（``GET /v1/identities/{uid}`` / ``POST /v1/identities/resolve``）**只能读**：
# ``IdentityStore`` 的连接会 ``CREATE TABLE IF NOT EXISTS``，在路径缺失时甚至会建库。
# 下面几个函数走只读连接，账本 / 表缺失一律按「查不到」处理（调用方投影 exists:false）。


def open_ledger_readonly(path: str | None = None) -> sqlite3.Connection | None:
    """只读打开**已存在**的身份账本（绝不建库）；不存在 / 打不开 ⇒ ``None``。

    ``mode=ro`` 优先；WAL 边车缺失时回退 ``mode=rw`` + ``PRAGMA query_only=ON``
    （与 ``identity_lookup`` 同一做法）。连接由调用方 close。
    """
    resolved = os.path.abspath(os.path.expanduser(path or get_identity_db_path()))
    if not os.path.isfile(resolved):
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


def read_identities(
    conn: sqlite3.Connection | None, uids: Iterable[str]
) -> dict[str, Identity]:
    """按 uid 批量读身份行（只读；归一化后的 uid → ``Identity``）。

    与 :meth:`IdentityStore.get_identity` 同口径：形状不合格的输入跳过（不抛错），
    表缺失 / 查询失败 ⇒ 空字典（调用方按 ``exists:false`` 处理，不伪造）。
    """
    from shepherd.flow import _sqlite_guard as guard

    if conn is None or not guard.has_table(conn, "identities"):
        return {}
    wanted: dict[str, None] = {}
    for raw in uids:
        try:
            wanted[identity.normalize_uid(raw)] = None
        except identity.IdentityError:
            continue
    if not wanted:
        return {}
    placeholders = ", ".join("?" for _ in wanted)
    try:
        rows = conn.execute(
            f"SELECT * FROM identities WHERE uid IN ({placeholders})",
            tuple(wanted),
        ).fetchall()
    except sqlite3.Error:
        return {}
    return {str(row["uid"]): _identity_from_row(row) for row in rows}


def read_account_bindings(
    conn: sqlite3.Connection | None, uids: Iterable[str]
) -> dict[str, list[Binding]]:
    """按 uid 批量读**有效**账号绑定（``revoked_at IS NULL``；排序同 ``list_bindings``）。"""
    from shepherd.flow import _sqlite_guard as guard

    if conn is None or not guard.has_table(conn, "account_bindings"):
        return {}
    wanted: dict[str, None] = {}
    for raw in uids:
        try:
            wanted[identity.normalize_uid(raw)] = None
        except identity.IdentityError:
            continue
    if not wanted:
        return {}
    placeholders = ", ".join("?" for _ in wanted)
    try:
        rows = conn.execute(
            f"SELECT * FROM account_bindings WHERE uid IN ({placeholders})"
            " AND revoked_at IS NULL ORDER BY channel, claim, external_id",
            tuple(wanted),
        ).fetchall()
    except sqlite3.Error:
        return {}
    grouped: dict[str, list[Binding]] = {}
    for row in rows:
        grouped.setdefault(str(row["uid"]), []).append(_binding_from_row(row))
    return grouped


# ── 显式身份链接的只读查询（0.8.0 · #405）───────────────────────────────
# 只读：绝不建库 / 建表 / ALTER（走 open_ledger_readonly）；缺表 ⇒ 视为无链接。
# 语义真源：docs/design/approval-identity.md §四.1 / §5.2。

def _active_links_on(conn: sqlite3.Connection, alias_uid: str) -> list[IdentityLink]:
    """读某 alias 的全部 active 链接（最多一条由部分唯一索引保证；>1 = 损坏）。"""
    from shepherd.flow import _sqlite_guard as guard

    if not guard.has_table(conn, "identity_links"):
        return []
    rows = conn.execute(
        "SELECT * FROM identity_links WHERE alias_uid = ? AND status = 'active' "
        "ORDER BY created_at DESC, link_id DESC",
        (alias_uid,),
    ).fetchall()
    return [_link_from_row(row) for row in rows]


def _human_state_on(conn: sqlite3.Connection, uid: str) -> tuple[bool, str]:
    """账本里该 uid 是否 active human（只读）· ``(ok, detail)``."""
    from shepherd.flow import _sqlite_guard as guard

    if not guard.has_table(conn, "identities"):
        raise sqlite3.OperationalError("no such table: identities")
    row = conn.execute(
        "SELECT kind, status FROM identities WHERE uid = ?", (uid,)
    ).fetchone()
    if row is None:
        return False, "identity_missing"
    if str(row["kind"] or "") != "human":
        return False, "not_human"
    if str(row["status"] or "") != "active":
        return False, "not_active"
    return True, ""


def active_link_of(
    alias_uid: str, *, conn: sqlite3.Connection | None = None
) -> IdentityLink | None:
    """alias 的 active 身份链接（只读）· Active link for *alias_uid*, else ``None``.

    - 只读：``conn`` 省略时用 :func:`open_ledger_readonly`（绝不建库 / 建表）；
    - 账本不存在 / 缺 ``identity_links`` 表 ⇒ ``None``（视为无链接 —— 老库兼容）；
    - 其他 DB 错误（锁 / IO）**向上抛**，由调用方映射成 ``unavailable``。
    """
    uid = _lookup_uid(alias_uid)
    if not uid:
        return None
    owned = conn is None
    if owned:
        conn = open_ledger_readonly()
    if conn is None:
        return None
    try:
        links = _active_links_on(conn, uid)
    finally:
        if owned:
            conn.close()
    return links[0] if links else None


def canonical_human_uid(
    uid: str, *, conn: sqlite3.Connection | None = None
) -> CanonicalLookup:
    """解析规范人类 uid（跟随 active 链接，只读）· Canonical human uid (fail closed).

    规则（``docs/design/approval-identity.md`` §3.3 / §4.1）：

    - 无 active 链接 ⇒ 该 uid 自己就是规范身份（校验其仍是 active human；
      ``outcome='self'``，``via='self'``）；
    - 有 active 链接 ⇒ 复核 canonical：存在 / ``kind='human'`` / ``status='active'``
      / 本身**不是** alias（无链）；任一不满足 ⇒ ``outcome='invalid'``（**不回退
      alias**）；
    - 账本打不开 / 缺 ``identities`` 表 / 读失败 ⇒ ``outcome='unavailable'``；
    - 缺 ``identity_links`` 表（老库）⇒ 按「无链接」处理。
    """
    normalized = _lookup_uid(uid)
    if not normalized:
        return CanonicalLookup(uid="", via="", outcome="invalid", detail="invalid_uid")
    owned = conn is None
    if owned:
        conn = open_ledger_readonly()
    if conn is None:
        return CanonicalLookup(
            uid="", via="", outcome="unavailable", detail="ledger_unavailable"
        )
    try:
        links = _active_links_on(conn, normalized)
        if not links:
            ok, detail = _human_state_on(conn, normalized)
            if not ok:
                return CanonicalLookup(uid="", via="", outcome="invalid", detail=detail)
            return CanonicalLookup(uid=normalized, via="self", outcome="self")
        if len(links) > 1:
            # 部分唯一索引下不该发生；数据损坏 ⇒ fail closed，不挑「第一条」。
            return CanonicalLookup(
                uid="", via="", outcome="invalid", detail="multiple_active_links"
            )
        link = links[0]
        canonical = link.canonical_uid
        if not canonical or canonical == normalized:
            return CanonicalLookup(
                uid="", via="", link_id=link.link_id, outcome="invalid",
                detail="link_target_invalid",
            )
        ok, detail = _human_state_on(conn, canonical)
        if not ok:
            return CanonicalLookup(
                uid="", via="", link_id=link.link_id, outcome="invalid",
                detail=f"canonical_{detail}",
            )
        if _active_links_on(conn, canonical):
            return CanonicalLookup(
                uid="", via="", link_id=link.link_id, outcome="invalid",
                detail="link_chain",
            )
        return CanonicalLookup(
            uid=canonical, via="link", link_id=link.link_id, outcome="linked"
        )
    except sqlite3.Error as exc:
        return CanonicalLookup(
            uid="", via="", outcome="unavailable", detail=str(exc)[:200]
        )
    finally:
        if owned:
            conn.close()


# ── 显式身份链接的写操作（0.8.0 · #405 · M3）───────────────────────────
# 唯一写入口 = 进程内已证明的 platform-admin CLI（``shepherd identity link|unlink``）。
# 语义真源：docs/design/approval-identity.md §4.1–§4.6。
#
# 纪律：
#   - 全部前置校验（§4.2）在同一 ``BEGIN IMMEDIATE`` 事务内（``IdentityStore.transaction``）；
#   - 行只追加不复用：撤销 = ``status='revoked'``；重新链接新建一行；
#   - 一个 alias 至多一条 active 链接（部分唯一索引兜底并发）；
#   - 不改绑 ``account_bindings``、不合并 / 不停用 / 不删任何 uid；
#   - 跨库顺序（identity.db 行 ↔ flow.db 审计事件）：先 INSERT（未提交）→ 写 flow.db 的
#     ``identity.link_created`` / ``identity.link_revoked`` → 再 COMMIT identity.db。
#     事件写不进去 ⇒ ROLLBACK ⇒ **绝不出现无审计的 active link**。反过来的顺序（先写
#     事件再写行）会在 COMMIT 失败时留下「声称已建链接」的假审计，故不采用；本顺序的
#     残余窗口只剩「事件已提交而 identity COMMIT 失败」的孤儿事件（有痕无链接，可查无害）。

#: link_id 前缀 · link id prefix（§4.1）。
LINK_ID_PREFIX = "lnk_"
#: link_id 十六进制位数（``'lnk_' + 16 hex``）· hex chars in a link id.
LINK_ID_HEX_CHARS = 16
#: 登录侧绑定的 scope 闭集（§3.3）· Login-side binding scopes.
LOGIN_SIDE_SCOPES = ("tenant", "global")

#: 稳定码（直接进 CLI 报文）· Stable codes surfaced by the CLI.
CODE_LINK_INVALID_ARGUMENT = "invalid_argument"
CODE_LINK_REASON_REQUIRED = "reason_required"
CODE_LINK_SELF_LINK_NOT_ALLOWED = "self_link_not_allowed"
CODE_LINK_IDENTITY_NOT_FOUND = "identity_not_found"
CODE_LINK_NOT_HUMAN = "not_human"
CODE_LINK_NOT_ACTIVE = "not_active"
CODE_LINK_ALIAS_BINDING_MISSING = "alias_binding_missing"
CODE_LINK_CANONICAL_LOGIN_BINDING_MISSING = "canonical_login_binding_missing"
CODE_LINK_ALIAS_ALREADY_LINKED = "alias_already_linked"
CODE_LINK_CHAIN_NOT_ALLOWED = "link_chain_not_allowed"
CODE_LINK_OPERATOR_UNRESOLVED = "operator_identity_unresolved"
CODE_LINK_AUDIT_EVENT_UNAVAILABLE = "audit_event_unavailable"
CODE_LINK_WRITE_FAILED = "link_write_failed"
CODE_LINK_REVOKE_FAILED = "link_revoke_failed"
CODE_LINK_LEDGER_UNAVAILABLE = "ledger_unavailable"
CODE_LINK_LEDGER_CORRUPT = "ledger_corrupt"

#: 退出码（§4.4）· CLI exit codes（与 ``profile_cli.operator`` 同语义）.
EXIT_LINK_OK = 0
EXIT_LINK_FAILED = 1
EXIT_LINK_REFUSED = 2
EXIT_LINK_IDENTITY_UNKNOWN = 3


class LinkError(IdentityStoreError):
    """显式身份链接的**稳定拒绝 / 失败**（``code`` 直接进 CLI 报文 + 退出码）。"""

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        exit_code: int = EXIT_LINK_REFUSED,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message or code)
        self.code = str(code or "")
        self.exit_code = int(exit_code)
        self.details = dict(details or {})


@dataclass(frozen=True)
class LinkOutcome:
    """一次 link / unlink 的结论（dry-run 与 apply 同形，``applied`` / ``changed`` 区分）。"""

    action: str  # 'link' | 'unlink'
    applied: bool
    would_write: bool
    changed: bool
    idempotent: bool
    alias_uid: str
    canonical_uid: str = ""
    link_id: str = ""
    link: IdentityLink | None = None
    alias_bindings: tuple[Binding, ...] = ()
    canonical_login_bindings: tuple[Binding, ...] = ()
    event_id: int = 0
    created_at: str = ""


def link_to_dict(link: IdentityLink) -> dict[str, Any]:
    """一条链接的 JSON 投影（``identity links --json``）· JSON projection of one link."""
    return {
        "link_id": link.link_id,
        "alias_uid": link.alias_uid,
        "canonical_uid": link.canonical_uid,
        "status": link.status,
        "created_by": link.created_by,
        "operator_profile": link.operator_profile,
        "reason": link.reason,
        "created_at": link.created_at,
        "updated_at": link.updated_at,
        "revoked_at": link.revoked_at,
        "revoked_by": link.revoked_by,
        "revoked_reason": link.revoked_reason,
    }


def _binding_summary(binding: Binding) -> dict[str, Any]:
    return {
        "channel": binding.channel,
        "claim": binding.claim,
        "external_id": binding.external_id,
        "scope": binding.scope,
    }


def outcome_to_dict(outcome: LinkOutcome) -> dict[str, Any]:
    """一次 link / unlink 结果的 JSON 投影（CLI ``--json``）· JSON projection of an outcome."""
    data: dict[str, Any] = {
        "action": outcome.action,
        "applied": outcome.applied,
        "would_write": outcome.would_write,
        "changed": outcome.changed,
        "idempotent": outcome.idempotent,
        "alias_uid": outcome.alias_uid,
        "canonical_uid": outcome.canonical_uid,
        "link_id": outcome.link_id,
        "alias_bindings": [_binding_summary(b) for b in outcome.alias_bindings],
        "canonical_login_bindings": [
            _binding_summary(b) for b in outcome.canonical_login_bindings
        ],
        "event_id": outcome.event_id,
    }
    if outcome.created_at:
        data["created_at"] = outcome.created_at
    if outcome.link is not None and outcome.action == "unlink" and outcome.applied:
        data["revoked_at"] = outcome.link.revoked_at
    return data


def mint_link_id() -> str:
    """铸一个 link_id：``'lnk_' + 16 位十六进制``（§4.1）。"""
    return LINK_ID_PREFIX + secrets.token_hex(LINK_ID_HEX_CHARS // 2)


def is_login_side_binding(binding: Binding) -> bool:
    """登录侧绑定资格（§3.3）：``scope ∈ {tenant, global}`` 且 ``channel`` 形如 ``<issuer>:<tenant>``.

    纯 ``open_id``（app）/ ``local`` 绑定、以及飞书 ``union_id``（tenant 但不是 issuer 渠道）
    都不能单独把一个人升格为 canonical —— 这是「IdP / 登录侧身份」的机器判据。
    """
    return (binding.scope or "") in LOGIN_SIDE_SCOPES and ":" in (binding.channel or "")


def _bindings_on(conn: sqlite3.Connection, uid: str) -> list[Binding]:
    """某 uid 的 active 绑定（事务内用；与 :meth:`IdentityStore.list_bindings` 同序）。"""
    rows = conn.execute(
        "SELECT * FROM account_bindings WHERE uid = ? AND revoked_at IS NULL"
        " ORDER BY channel, claim, external_id",
        (uid,),
    ).fetchall()
    return [_binding_from_row(row) for row in rows]


def _is_active_canonical_on(conn: sqlite3.Connection, uid: str) -> bool:
    """uid 是否是某条 active 链接的 ``canonical_uid``（「无链」校验的一半）。"""
    row = conn.execute(
        "SELECT 1 FROM identity_links WHERE canonical_uid = ? AND status = 'active' LIMIT 1",
        (uid,),
    ).fetchone()
    return row is not None


def _emit_link_audit(
    audit: Callable[[IdentityLink], int | None] | None, link: IdentityLink
) -> int:
    """调审计回调；缺回调 / 抛错 / 返回空 ⇒ ``audit_event_unavailable``（调用方事务随之回滚）。"""
    if audit is None:
        raise LinkError(
            CODE_LINK_AUDIT_EVENT_UNAVAILABLE,
            "apply 必须提供审计回调（禁止无审计的 active link）⇒ 整笔回滚",
            exit_code=EXIT_LINK_FAILED,
        )
    try:
        event_id = audit(link)
    except LinkError:
        raise
    except Exception as exc:  # 任何异常都按「事件写不进去」处理
        raise LinkError(
            CODE_LINK_AUDIT_EVENT_UNAVAILABLE,
            f"审计事件写入失败 ⇒ 整笔回滚（不留无痕链接）：{exc}",
            exit_code=EXIT_LINK_FAILED,
        ) from exc
    if not event_id:
        raise LinkError(
            CODE_LINK_AUDIT_EVENT_UNAVAILABLE,
            "审计事件写不进去（domain_events 不可用）⇒ 整笔回滚，不留无痕链接",
            exit_code=EXIT_LINK_FAILED,
        )
    return int(event_id)


def _ledger_path(path: str | None) -> str:
    """账本文件绝对路径（与 :class:`IdentityStore` 同口径）· Ledger file path."""
    return os.path.abspath(os.path.expanduser(path or get_identity_db_path()))


def link_identity(
    alias_uid: str,
    canonical_uid: str,
    *,
    reason: str,
    created_by: str = "",
    operator_profile: str = "",
    apply: bool = False,
    audit: Callable[[IdentityLink], int | None] | None = None,
    path: str | None = None,
    now: str = "",
) -> LinkOutcome:
    """建立显式身份链接 ``alias_uid → canonical_uid``（§4.2 前置校验 / 幂等 / 审计）。

    - ``apply=False``（默认）= dry-run：跑完全部前置校验并返回将被写入的形状，**不写一行**；
    - ``apply=True`` 需要 ``created_by``（操作者规范 uid）与 ``audit`` 回调：先 INSERT
      （未提交）→ ``audit(link)`` 写 flow.db 审计事件 → COMMIT；事件失败 ⇒ 回滚
      （``audit_event_unavailable``）—— 绝不出现「无审计的 active link」；
    - 幂等（§4.5）：alias 已 active 链接**同一** canonical ⇒ 不新行、不新事件、
      ``idempotent=True``；链接到别的 canonical ⇒ ``alias_already_linked``（必须先 unlink）。

    前置校验（§4.2，全部 fail closed）：同 uid / 两者 active human / alias 有 active 绑定 /
    canonical 有 active 登录侧绑定 / alias 无 active 链接 / 无链 / reason 非空。
    """
    alias = _lookup_uid(alias_uid)
    if not alias:
        raise LinkError(CODE_LINK_INVALID_ARGUMENT, f"alias_uid 不是合法 uid：{alias_uid!r}")
    canonical = _lookup_uid(canonical_uid)
    if not canonical:
        raise LinkError(
            CODE_LINK_INVALID_ARGUMENT, f"canonical_uid 不是合法 uid：{canonical_uid!r}"
        )
    if alias == canonical:
        raise LinkError(
            CODE_LINK_SELF_LINK_NOT_ALLOWED, f"alias_uid 与 canonical_uid 不能相同：{alias}"
        )
    why = str(reason or "").strip()
    if not why:
        raise LinkError(CODE_LINK_REASON_REQUIRED, "--reason 必填且非空（会写进审计事件）")
    actor = str(created_by or "").strip()
    if apply and not actor:
        raise LinkError(
            CODE_LINK_OPERATOR_UNRESOLVED,
            "apply 需要操作者规范 uid（created_by）",
            exit_code=EXIT_LINK_IDENTITY_UNKNOWN,
        )
    if not os.path.exists(_ledger_path(path)):
        # 账本不存在 ⇒ 没有任何身份；且 dry-run 只读、绝不建空库（§4.1 只读纪律）
        raise LinkError(
            CODE_LINK_IDENTITY_NOT_FOUND, f"身份账本不存在，alias 不在账本：{alias}"
        )

    store = IdentityStore(path=path)
    try:
        with store.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM identities WHERE uid IN (?, ?)", (alias, canonical)
            ).fetchall()
            found = {str(row["uid"]): _identity_from_row(row) for row in rows}
            for role, uid in (("alias", alias), ("canonical", canonical)):
                ident = found.get(uid)
                if ident is None:
                    raise LinkError(CODE_LINK_IDENTITY_NOT_FOUND, f"{role} 不在身份账本：{uid}")
                if str(ident.kind or "").lower() != "human":
                    raise LinkError(
                        CODE_LINK_NOT_HUMAN,
                        f"{role} 不是人类身份（kind={ident.kind}）：{uid}",
                    )
                if str(ident.status or "").lower() != "active":
                    raise LinkError(
                        CODE_LINK_NOT_ACTIVE,
                        f"{role} 不是 active（status={ident.status}）：{uid}",
                    )

            alias_bindings = _bindings_on(conn, alias)
            if not alias_bindings:
                raise LinkError(
                    CODE_LINK_ALIAS_BINDING_MISSING,
                    f"alias 没有任何 active 绑定（不是可达的渠道身份）：{alias}",
                )
            canonical_bindings = [
                binding
                for binding in _bindings_on(conn, canonical)
                if is_login_side_binding(binding)
            ]
            if not canonical_bindings:
                raise LinkError(
                    CODE_LINK_CANONICAL_LOGIN_BINDING_MISSING,
                    "canonical 没有 active 登录侧绑定"
                    "（需 scope ∈ {tenant, global} 且 channel 形如 <issuer>:<tenant>）："
                    f"{canonical}",
                )

            # ⑤ alias 已有 active 链接：同一对 ⇒ 幂等 no-op；不同对 ⇒ 拒绝
            existing = _active_links_on(conn, alias)
            if len(existing) > 1:
                raise LinkError(
                    CODE_LINK_LEDGER_CORRUPT,
                    f"alias 有多条 active 链接（数据损坏）：{alias}",
                    exit_code=EXIT_LINK_FAILED,
                )
            if existing:
                current = existing[0]
                if current.canonical_uid != canonical:
                    raise LinkError(
                        CODE_LINK_ALIAS_ALREADY_LINKED,
                        f"alias 已链接到 {current.canonical_uid}"
                        f"（link_id={current.link_id}）⇒ 先 unlink 再 link（不允许热切换）",
                        details={
                            "existing_canonical_uid": current.canonical_uid,
                            "existing_link_id": current.link_id,
                        },
                    )
                return LinkOutcome(
                    action="link",
                    applied=bool(apply),
                    would_write=False,
                    changed=False,
                    idempotent=True,
                    alias_uid=alias,
                    canonical_uid=canonical,
                    link_id=current.link_id,
                    link=current,
                    alias_bindings=tuple(alias_bindings),
                    canonical_login_bindings=tuple(canonical_bindings),
                    created_at=current.created_at,
                )

            # ⑥ 无链：canonical 不得是任何 active 链接的 alias；alias 不得是任何 active 链接的 canonical
            if _active_links_on(conn, canonical):
                raise LinkError(
                    CODE_LINK_CHAIN_NOT_ALLOWED,
                    f"canonical 本身已是某条 active 链接的 alias（成链不允许）：{canonical}",
                )
            if _is_active_canonical_on(conn, alias):
                raise LinkError(
                    CODE_LINK_CHAIN_NOT_ALLOWED,
                    f"alias 本身已是某条 active 链接的 canonical（成链不允许）：{alias}",
                )

            stamp = str(now or "").strip() or _now()
            if not apply:
                return LinkOutcome(
                    action="link",
                    applied=False,
                    would_write=True,
                    changed=False,
                    idempotent=False,
                    alias_uid=alias,
                    canonical_uid=canonical,
                    alias_bindings=tuple(alias_bindings),
                    canonical_login_bindings=tuple(canonical_bindings),
                )

            link = IdentityLink(
                link_id=mint_link_id(),
                alias_uid=alias,
                canonical_uid=canonical,
                status="active",
                created_by=actor,
                operator_profile=str(operator_profile or ""),
                reason=why,
                created_at=stamp,
                updated_at=stamp,
            )
            conn.execute(
                "INSERT INTO identity_links (link_id, alias_uid, canonical_uid, status,"
                " created_by, operator_profile, reason, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    link.link_id,
                    link.alias_uid,
                    link.canonical_uid,
                    link.status,
                    link.created_by,
                    link.operator_profile,
                    link.reason,
                    link.created_at,
                    link.updated_at,
                ),
            )
            # 审计事件写进 flow.db（独立连接、自带提交）；失败 ⇒ 本事务 ROLLBACK。
            event_id = _emit_link_audit(audit, link)
            return LinkOutcome(
                action="link",
                applied=True,
                would_write=True,
                changed=True,
                idempotent=False,
                alias_uid=alias,
                canonical_uid=canonical,
                link_id=link.link_id,
                link=link,
                alias_bindings=tuple(alias_bindings),
                canonical_login_bindings=tuple(canonical_bindings),
                event_id=event_id,
                created_at=stamp,
            )
    except LinkError:
        raise
    except sqlite3.IntegrityError as exc:
        if "identity_link" in str(exc).lower():
            raise LinkError(
                CODE_LINK_ALIAS_ALREADY_LINKED,
                f"并发写入：alias 已有 active 链接：{alias}",
            ) from exc
        raise LinkError(
            CODE_LINK_WRITE_FAILED, f"写 identity_links 失败：{exc}", exit_code=EXIT_LINK_FAILED
        ) from exc
    except sqlite3.Error as exc:
        raise LinkError(
            CODE_LINK_LEDGER_UNAVAILABLE, f"身份账本不可用：{exc}", exit_code=EXIT_LINK_FAILED
        ) from exc
    finally:
        store.close()


def unlink_identity(
    alias_uid: str,
    *,
    reason: str,
    revoked_by: str = "",
    operator_profile: str = "",
    apply: bool = False,
    audit: Callable[[IdentityLink], int | None] | None = None,
    path: str | None = None,
    now: str = "",
) -> LinkOutcome:
    """撤销 alias 的 active 链接（§4.5；幂等：无 active 链接 ⇒ 成功 no-op）。

    只把 ``status`` 置 ``revoked`` 并记 ``revoked_at`` / ``revoked_by`` / ``revoked_reason``
    / ``updated_at``（历史行保留；重新链接 = 新建一行）。``apply=False`` 只预览。
    跨库顺序与 :func:`link_identity` 相同：UPDATE（未提交）→ 审计事件 → COMMIT。
    """
    alias = _lookup_uid(alias_uid)
    if not alias:
        raise LinkError(CODE_LINK_INVALID_ARGUMENT, f"alias_uid 不是合法 uid：{alias_uid!r}")
    why = str(reason or "").strip()
    if not why:
        raise LinkError(CODE_LINK_REASON_REQUIRED, "--reason 必填且非空（会写进审计事件）")
    actor = str(revoked_by or "").strip()
    if apply and not actor:
        raise LinkError(
            CODE_LINK_OPERATOR_UNRESOLVED,
            "apply 需要操作者规范 uid（revoked_by）",
            exit_code=EXIT_LINK_IDENTITY_UNKNOWN,
        )
    if not os.path.exists(_ledger_path(path)):
        # 账本不存在 ⇒ 没有链接可撤销（幂等 no-op），且绝不建空库
        return LinkOutcome(
            action="unlink",
            applied=False,
            would_write=False,
            changed=False,
            idempotent=True,
            alias_uid=alias,
        )

    store = IdentityStore(path=path)
    try:
        with store.transaction() as conn:
            links = _active_links_on(conn, alias)
            if len(links) > 1:
                raise LinkError(
                    CODE_LINK_LEDGER_CORRUPT,
                    f"alias 有多条 active 链接（数据损坏）：{alias}",
                    exit_code=EXIT_LINK_FAILED,
                )
            if not links:
                # 幂等：已撤销 / 从未链接 ⇒ 成功 no-op（不新行、不新事件）
                return LinkOutcome(
                    action="unlink",
                    applied=bool(apply),
                    would_write=False,
                    changed=False,
                    idempotent=True,
                    alias_uid=alias,
                )
            current = links[0]
            if not apply:
                return LinkOutcome(
                    action="unlink",
                    applied=False,
                    would_write=True,
                    changed=False,
                    idempotent=False,
                    alias_uid=alias,
                    canonical_uid=current.canonical_uid,
                    link_id=current.link_id,
                    link=current,
                    created_at=current.created_at,
                )
            stamp = str(now or "").strip() or _now()
            cursor = conn.execute(
                "UPDATE identity_links SET status = 'revoked', revoked_at = ?, revoked_by = ?,"
                " revoked_reason = ?, updated_at = ? WHERE link_id = ? AND status = 'active'",
                (stamp, actor, why, stamp, current.link_id),
            )
            if int(cursor.rowcount or 0) != 1:
                raise LinkError(
                    CODE_LINK_REVOKE_FAILED,
                    f"撤销链接失败（并发变更）：link_id={current.link_id}",
                    exit_code=EXIT_LINK_FAILED,
                )
            revoked = replace(
                current,
                status="revoked",
                revoked_at=stamp,
                revoked_by=actor,
                revoked_reason=why,
                updated_at=stamp,
            )
            event_id = _emit_link_audit(audit, revoked)
            return LinkOutcome(
                action="unlink",
                applied=True,
                would_write=True,
                changed=True,
                idempotent=False,
                alias_uid=alias,
                canonical_uid=revoked.canonical_uid,
                link_id=revoked.link_id,
                link=revoked,
                event_id=event_id,
                created_at=revoked.created_at,
            )
    except LinkError:
        raise
    except sqlite3.Error as exc:
        raise LinkError(
            CODE_LINK_LEDGER_UNAVAILABLE, f"身份账本不可用：{exc}", exit_code=EXIT_LINK_FAILED
        ) from exc
    finally:
        store.close()


def list_links(
    *, include_revoked: bool = False, path: str | None = None
) -> list[IdentityLink]:
    """列出显式身份链接（只读；默认只看 active）· List identity links (read-only).

    只读打开（``open_ledger_readonly``）：账本 / 表缺失 ⇒ ``[]``，绝不建表。
    """
    from shepherd.flow import _sqlite_guard as guard

    conn = open_ledger_readonly(path)
    if conn is None:
        return []
    try:
        if not guard.has_table(conn, "identity_links"):
            return []
        sql = "SELECT * FROM identity_links"
        if not include_revoked:
            sql += " WHERE status = 'active'"
        sql += " ORDER BY created_at DESC, link_id DESC"
        rows = conn.execute(sql).fetchall()
    except sqlite3.Error as exc:
        raise LinkError(
            CODE_LINK_LEDGER_UNAVAILABLE, f"读 identity_links 失败：{exc}", exit_code=EXIT_LINK_FAILED
        ) from exc
    finally:
        conn.close()
    return [_link_from_row(row) for row in rows]


# ── 最近露面 · last_seen_at（0.7.3 · #425）────────────────────────────
#
# 语义（``docs/design/account-identity.md`` §6.4）：该 uid **最近一次通过认证 / 被解析
# 成身份**的时刻，best-effort 记录，**不是**在线状态，也不是「最后一次业务动作」。
# 唯一数据源 = ``identities.last_seen_at`` 一列（本地时间串，空串 = 未知）；
# 唯一写入口 = :func:`touch_last_seen`（HTTP / 渠道入口只在成功之后调它）。
#
# 两道限频（缺一不可）：
#   1. 进程内合并（本模块的 ``_LAST_SEEN_MEMO``）：同一进程 300 秒内同一 uid 只**尝试**
#      写一次 —— 命中直接返回，连 sqlite 连接都不开（认证热路径的主要保护）；
#   2. 条件 ``UPDATE``（跨进程 / 多实例兜底）：节流窗内 ``rowcount`` 为 0。
# 失败一律吞（改 debug 日志）：presence 是 best-effort 事实，绝不让认证 / 消息处理失败。

#: 同一 uid 两次落账的最小间隔（秒）。模块常量 —— 不设配置键、无环境变量。
LAST_SEEN_THROTTLE_SECONDS = 300
#: 进程内合并表上限（LRU 淘汰）。
_LAST_SEEN_MEMO_MAX = 4096

_LAST_SEEN_MEMO: "OrderedDict[str, float]" = OrderedDict()
_LAST_SEEN_MEMO_LOCK = threading.Lock()


def _last_seen_cutoff(now_value: str) -> str:
    """条件 ``UPDATE`` 的第三参：``now_value - LAST_SEEN_THROTTLE_SECONDS`` 的本地时间串。"""
    try:
        base = datetime.strptime(now_value, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        base = datetime.strptime(_now(), "%Y-%m-%d %H:%M:%S")
    return (base - timedelta(seconds=LAST_SEEN_THROTTLE_SECONDS)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def _last_seen_recently_attempted(uid: str, *, stamp: float) -> bool:
    """进程内合并：该 uid 在节流窗内已尝试过写 ⇒ 直接返回（不打库）。"""
    with _LAST_SEEN_MEMO_LOCK:
        seen = _LAST_SEEN_MEMO.get(uid)
        if seen is None or stamp - seen >= LAST_SEEN_THROTTLE_SECONDS:
            return False
        _LAST_SEEN_MEMO.move_to_end(uid)
        return True


def _remember_last_seen_attempt(uid: str, stamp: float) -> None:
    with _LAST_SEEN_MEMO_LOCK:
        _LAST_SEEN_MEMO[uid] = stamp
        _LAST_SEEN_MEMO.move_to_end(uid)
        while len(_LAST_SEEN_MEMO) > _LAST_SEEN_MEMO_MAX:
            _LAST_SEEN_MEMO.popitem(last=False)


def touch_last_seen(uid: str, *, now: str = "") -> bool:
    """把 ``identities.last_seen_at`` 盖成 ``now``（唯一写入口；best-effort）。

    只写 ``last_seen_at`` 一列：**不动** ``updated_at``、不写事件、不写绑定历史。

    纪律：

    - 形状不合格的 uid ⇒ ``False``（不抛）；uid 不在账本里 ⇒ ``UPDATE`` 0 行 ⇒ ``False``；
    - **不建库、不建表、不 ALTER**：账本文件不存在 ⇒ ``False``；``mode=rw`` 只开已存在
      的库（``busy_timeout`` 200ms）；老库缺列 ⇒ 捕获 ``sqlite3.OperationalError`` ⇒
      ``False``（补列归写侧 :meth:`IdentityStore._ensure_schema`）；
    - 进程内 300 秒合并 ⇒ 命中连连接都不开；条件 ``UPDATE``（``last_seen_at = ''``
      或早于 ``now - 300s``）⇒ 窗内 0 行更新；
    - 失败（``sqlite3.Error`` / ``OSError``）一律吞掉只记 debug —— 认证不许因此失败。

    Returns:
        ``True`` = 真的更新了账本那一行；``False`` = 被节流 / 未知 uid / 账本不可写。
    """
    text = str(uid or "").strip()
    if not text:
        return False
    try:
        normalized = identity.normalize_uid(text)
    except identity.IdentityError:
        return False

    stamp = time.monotonic()
    if _last_seen_recently_attempted(normalized, stamp=stamp):
        return False

    path = os.path.abspath(os.path.expanduser(get_identity_db_path()))
    if not os.path.isfile(path):
        return False

    now_value = str(now or "").strip() or _now()
    cutoff = _last_seen_cutoff(now_value)
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=rw", uri=True, timeout=0.2)
        conn.execute("PRAGMA busy_timeout=200")
        cursor = conn.execute(
            "UPDATE identities SET last_seen_at = ?"
            " WHERE uid = ? AND (last_seen_at = '' OR last_seen_at < ?)",
            (now_value, normalized, cutoff),
        )
        conn.commit()
        wrote = int(cursor.rowcount or 0) > 0
    except (sqlite3.Error, OSError) as exc:
        logger.debug("[identity] last_seen_at 写失败（忽略）：uid=%s err=%s", normalized, exc)
        wrote = False
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
    # 只有真的尝试过写库才记进程内合并（账本还没建 / 路径不对时不占位，
    # 否则账本刚建好的那 300 秒里该 uid 会一直盖不上）。
    _remember_last_seen_attempt(normalized, stamp)
    return wrote


# ── Schema ────────────────────────────────────────────────────────────

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS identities (
        uid          TEXT PRIMARY KEY,
        kind         TEXT NOT NULL DEFAULT 'human',
        handle       TEXT,
        display_name TEXT NOT NULL DEFAULT '',
        status       TEXT NOT NULL DEFAULT 'active',
        framework    TEXT NOT NULL DEFAULT '',
        created_at   TEXT NOT NULL,
        updated_at   TEXT NOT NULL,
        nickname     TEXT NOT NULL DEFAULT '',
        last_seen_at TEXT NOT NULL DEFAULT ''
    )
    """,
    # handle 唯一 —— 但「没有 handle」是合法状态（人类可能只有 uid）。
    # 用**部分唯一索引**而不是列级 UNIQUE：列级 UNIQUE 会把空串当成一个值，
    # 第二个无 handle 的身份就撞「唯一」了。
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_identities_handle
        ON identities(handle)
        WHERE handle IS NOT NULL AND handle <> ''
    """,
    """
    CREATE TABLE IF NOT EXISTS account_bindings (
        channel     TEXT NOT NULL,
        claim       TEXT NOT NULL,
        external_id TEXT NOT NULL,
        uid         TEXT NOT NULL,
        scope       TEXT NOT NULL DEFAULT 'app',
        label       TEXT NOT NULL DEFAULT '',
        created_by  TEXT NOT NULL DEFAULT '',
        created_at  TEXT NOT NULL,
        updated_at  TEXT NOT NULL,
        revoked_at  TEXT,
        PRIMARY KEY (channel, claim, external_id),
        -- 悬挂绑定（指向账本里没有的 uid）是数据损坏：宁可写不进去。
        FOREIGN KEY (uid) REFERENCES identities(uid)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_account_bindings_uid
        ON account_bindings(uid)
    """,
    """
    CREATE TABLE IF NOT EXISTS identity_unresolved (
        channel     TEXT NOT NULL,
        claim       TEXT NOT NULL,
        external_id TEXT NOT NULL,
        first_seen  TEXT NOT NULL,
        last_seen   TEXT NOT NULL,
        hits        INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY (channel, claim, external_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS account_binding_history (
        history_id  INTEGER PRIMARY KEY AUTOINCREMENT,
        channel     TEXT NOT NULL,
        claim       TEXT NOT NULL,
        external_id TEXT NOT NULL,
        uid         TEXT NOT NULL,
        scope       TEXT NOT NULL DEFAULT '',
        label       TEXT NOT NULL DEFAULT '',
        created_by  TEXT NOT NULL DEFAULT '',
        created_at  TEXT NOT NULL DEFAULT '',
        updated_at  TEXT NOT NULL DEFAULT '',
        revoked_at  TEXT,
        recorded_at TEXT NOT NULL,
        reason      TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_binding_history_key
        ON account_binding_history(channel, claim, external_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS identity_legacy_aliases (
        framework  TEXT NOT NULL,
        profile    TEXT NOT NULL,
        uid        TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (framework, profile)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS app_profiles (
        uid         TEXT PRIMARY KEY,
        owner_uid   TEXT NOT NULL DEFAULT '',
        scopes      TEXT NOT NULL DEFAULT '',
        builtin     INTEGER NOT NULL DEFAULT 0,
        created_at  TEXT NOT NULL,
        updated_at  TEXT NOT NULL
    )
    """,
    # ── 邮箱邀请（#18 MVP）· Email invitations ─────────────────────────
    # 「把人预置进项目」的待办行：管理员按邮箱导入 → 首次可信登录认领。
    # 语义与纪律见 ``identity_invitations.py`` 与 ``docs/design/email-invitations.md``：
    #   - uid 在**导入时**就铸好（D2），认领时只绑 ``sub``，不再铸号；
    #   - ``state``（邀请本身）与 ``membership_state``（跨库授予的 saga 进度）**分开**，
    #     因为 ``project_members`` 在 flow.db，两库不是一个事务（D3）。
    """
    CREATE TABLE IF NOT EXISTS identity_invitations (
        id               TEXT PRIMARY KEY,
        tenant           TEXT NOT NULL,
        email_norm       TEXT NOT NULL,
        email_raw        TEXT NOT NULL DEFAULT '',
        uid              TEXT NOT NULL,
        project_id       TEXT NOT NULL DEFAULT '',
        role             TEXT NOT NULL DEFAULT 'developer',
        invited_by       TEXT NOT NULL DEFAULT '',
        state            TEXT NOT NULL DEFAULT 'pending',
        membership_state TEXT NOT NULL DEFAULT 'pending',
        idempotency_key  TEXT NOT NULL DEFAULT '',
        expires_at       TEXT NOT NULL DEFAULT '',
        created_at       TEXT NOT NULL,
        updated_at       TEXT NOT NULL,
        claimed_at       TEXT,
        claimed_sub      TEXT NOT NULL DEFAULT '',
        claim_issuer     TEXT NOT NULL DEFAULT '',
        revoked_at       TEXT,
        revoked_by       TEXT NOT NULL DEFAULT '',
        revoke_reason    TEXT NOT NULL DEFAULT '',
        FOREIGN KEY (uid) REFERENCES identities(uid)
    )
    """,
    # 同一 (租户, 邮箱, 项目) 同时只能有**一条** pending —— 重复导入是更新不是长新行。
    # 用部分唯一索引：撤销 / 过期 / 已认领的历史行必须能与新邀请并存（撤销后重新邀请）。
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_identity_invitations_pending
        ON identity_invitations(tenant, email_norm, project_id)
        WHERE state = 'pending'
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_identity_invitations_lookup
        ON identity_invitations(tenant, email_norm, state)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_identity_invitations_uid
        ON identity_invitations(uid)
    """,
    # 幂等键（非空时唯一）：批量重试不会重复建邀请。
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_identity_invitations_idem
        ON identity_invitations(idempotency_key)
        WHERE idempotency_key IS NOT NULL AND idempotency_key <> ''
    """,
    # 追加表：邀请生命周期与跨库授予的每一步留痕（不 UPDATE 旧行、不 DELETE）。
    """
    CREATE TABLE IF NOT EXISTS identity_invitation_events (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        invitation_id TEXT NOT NULL,
        event         TEXT NOT NULL,
        actor         TEXT NOT NULL DEFAULT '',
        detail        TEXT NOT NULL DEFAULT '',
        at            TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_identity_invitation_events
        ON identity_invitation_events(invitation_id, id)
    """,
    # ── 智能体归属绑定（#28 P0）· Agent ownership ─────────────────────
    # 真源：``docs/design/agent-ownership.md``。四张表同库同事务，
    # 与既有表走**同一个** ``_ensure_schema`` 入口 ⇒ 老库重复执行即自愈。
    #
    # 为什么单独一张表而不是继续用 ``agent_keys.owner_uid``：凭据可轮换、可多把，
    # owner 会随最后一次签发漂移，且无法表达 pending / revoked 与审计历史。
    """
    CREATE TABLE IF NOT EXISTS agent_ownership (
        agent_uid    TEXT PRIMARY KEY,
        owner_uid    TEXT NOT NULL,
        status       TEXT NOT NULL DEFAULT 'active',
        revision     INTEGER NOT NULL DEFAULT 1,
        credential_revision INTEGER NOT NULL DEFAULT 1,
        created_at   TEXT NOT NULL,
        confirmed_at TEXT NOT NULL DEFAULT '',
        revoked_at   TEXT NOT NULL DEFAULT '',
        updated_at   TEXT NOT NULL
    )
    """,
    # 一个人类可以有多个 agent（反查入口），故按 (owner_uid, status) 建索引。
    """
    CREATE INDEX IF NOT EXISTS idx_agent_ownership_owner
        ON agent_ownership(owner_uid, status)
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_ownership_requests (
        request_id       TEXT PRIMARY KEY,
        agent_uid        TEXT NOT NULL,
        target_owner_uid TEXT NOT NULL,
        token_hash       TEXT NOT NULL,
        status           TEXT NOT NULL,
        revision         INTEGER NOT NULL DEFAULT 1,
        idempotency_key  TEXT NOT NULL DEFAULT '',
        created_at       TEXT NOT NULL,
        expires_at       TEXT NOT NULL,
        decided_at       TEXT NOT NULL DEFAULT '',
        decided_by       TEXT NOT NULL DEFAULT ''
    )
    """,
    # 幂等键的部分唯一索引：只有**带键**的请求才互斥（空键 = 不做幂等，允许并存）。
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_aor_idem
        ON agent_ownership_requests(agent_uid, idempotency_key)
        WHERE idempotency_key <> ''
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_aor_agent
        ON agent_ownership_requests(agent_uid, status)
    """,
    # 追加表：归属的每一步（request / confirm / reject / expire / revoke / grant）
    # 只 INSERT，不 UPDATE、不 DELETE。「任何状态变更必须同时写事件」靠它判据。
    # ``reason`` 不在设计文档的初版 DDL 里：撤销（owner/admin 带理由）与授权替换
    # 没有地方落理由就成了「只记动作不记原因」的审计，故本实现补一列默认空串。
    """
    CREATE TABLE IF NOT EXISTS agent_ownership_events (
        event_id   INTEGER PRIMARY KEY AUTOINCREMENT,
        agent_uid  TEXT NOT NULL,
        owner_uid  TEXT NOT NULL DEFAULT '',
        action     TEXT NOT NULL,
        actor_uid  TEXT NOT NULL,
        actor_kind TEXT NOT NULL,
        request_id TEXT NOT NULL DEFAULT '',
        revision   INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        reason     TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_agent_ownership_events
        ON agent_ownership_events(agent_uid, event_id)
    """,
    # 授权（天花板）：一条 = (做什么, 以谁的身份)。作用域白名单在
    # ``identity_ownership`` 里校验（永不授予的 5 项在这里也进不来）。
    """
    CREATE TABLE IF NOT EXISTS agent_permission_grants (
        agent_uid  TEXT NOT NULL,
        scope      TEXT NOT NULL,
        acting_as  TEXT NOT NULL,
        granted_by TEXT NOT NULL,
        granted_at TEXT NOT NULL,
        PRIMARY KEY (agent_uid, scope, acting_as)
    )
    """,
    # ── 显式身份链接（0.8.0 · #405）· Explicit identity links ─────────────
    # 真源：``docs/design/approval-identity.md`` §四。
    # ``alias_uid → canonical_uid``：唯一合法的「两个人是同一人」证据 —— 只能由
    # 已证明的 platform-admin 建立 / 撤销（M3 CLI 落地），不自动合并。
    # 本表纯加表、**不占 flow 迁移号**（identity.db 走 ``_ensure_schema`` 的
    # ``CREATE TABLE IF NOT EXISTS`` 自愈；只读路径缺表 ⇒ 视为无链接）。
    # 行只追加不复用：撤销是 ``status='revoked'``；一个 alias 至多一条 active
    # 链接（部分唯一索引），一个 canonical 可接收多条 alias。
    """
    CREATE TABLE IF NOT EXISTS identity_links (
        link_id          TEXT PRIMARY KEY,
        alias_uid        TEXT NOT NULL,
        canonical_uid    TEXT NOT NULL,
        status           TEXT NOT NULL DEFAULT 'active',
        created_by       TEXT NOT NULL,
        operator_profile TEXT NOT NULL DEFAULT '',
        reason           TEXT NOT NULL,
        created_at       TEXT NOT NULL,
        updated_at       TEXT NOT NULL,
        revoked_at       TEXT NOT NULL DEFAULT '',
        revoked_by       TEXT NOT NULL DEFAULT '',
        revoked_reason   TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_identity_link_active_alias
        ON identity_links(alias_uid)
        WHERE status = 'active'
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_identity_link_canonical
        ON identity_links(canonical_uid, status)
    """,
)


class IdentityStore:
    """内核身份账本 · Kernel identity ledger.

    线程/进程安全：每次 :meth:`bind` / :meth:`unbind` / :meth:`record_unresolved`
    都在 ``BEGIN IMMEDIATE`` 里完成 —— 同一 claim 的并发建号只有一个赢家，
    输家重查绑定后拿赢家的 uid（见 :meth:`uid_res.UIDRes.resolve`）。

    Usage::

        store = IdentityStore()          # 缺省 $SHEPHERD_HOME/data/identity.db
        store.create_identity("human", handle="alice")
        store.bind("feishu", "union_id", "on_xxx", uid)
        store.close()
    """

    def __init__(
        self,
        path: str | None = None,
        *,
        busy_timeout_ms: int = BUSY_TIMEOUT_MS,
    ) -> None:
        # 路径**在构造期**解析（调用期 = 测试/多实例可切），不是模块导入期。
        self.path = os.path.abspath(os.path.expanduser(path or get_identity_db_path()))
        self.busy_timeout_ms = int(busy_timeout_ms)
        self._conn: sqlite3.Connection | None = None
        self._depth = 0  # 显式事务嵌套深度（内层不重复 BEGIN）

    # ── 连接 ──────────────────────────────────────────────────────

    def _make_connection(self) -> sqlite3.Connection:
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, mode=0o700, exist_ok=True)
        conn = sqlite3.connect(
            self.path,
            timeout=self.busy_timeout_ms / 1000.0,
            isolation_level=None,  # 事务由 _transaction() 显式管
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        self._restrict_permissions()
        return conn

    def _restrict_permissions(self) -> None:
        """库文件 0600（WAL/SHM 边车同样收口）——身份账本不对外可读。"""
        for suffix in ("", "-wal", "-shm"):
            candidate = self.path + suffix
            if not os.path.exists(candidate):
                continue
            try:
                os.chmod(candidate, 0o600)
            except OSError as exc:  # 权限收不紧不阻断启动，只告警
                logger.warning("[identity][WARN] ⚠️ 收不紧 %s 的权限：%s", candidate, exc)

    @property
    def connection(self) -> sqlite3.Connection:
        """懒连接（首次访问即建表）· Lazy connection with schema bootstrap."""
        if self._conn is None:
            self._conn = self._make_connection()
            self._ensure_schema(self._conn)
        return self._conn

    @staticmethod
    def _ensure_schema(conn: sqlite3.Connection) -> None:
        for statement in _SCHEMA:
            conn.execute(statement)
        # 老库自愈（#386 / 0.7.3 · #425）：身份账本没有 flow 迁移号 —— 新列只能在这里按
        # 列存在性幂等补。只读路径（``open_ledger_readonly`` / ``read_identities``）不经过
        # 本函数，因此永远不会建库 / 建表 / ALTER。
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(identities)")}
        for column, definition in (
            ("nickname", "nickname TEXT NOT NULL DEFAULT ''"),
            ("last_seen_at", "last_seen_at TEXT NOT NULL DEFAULT ''"),
        ):
            if column in columns:
                continue
            try:
                conn.execute(f"ALTER TABLE identities ADD COLUMN {definition}")
            except sqlite3.OperationalError as exc:
                # 并发自愈（#386）：「查列 → 加列」不在同一把写锁里，两个写连接同时
                # 首次打开老库时，后到者会撞 ``duplicate column name: <列>``
                # —— 列已被对方加好，等价成功。
                # 其他 DB 错误（锁超时 / 磁盘满 / 只读库）照旧抛出，不吞。
                if "duplicate column name" not in str(exc).lower():
                    raise
        # 老库自愈（0.9.1 · B1）：``agent_ownership`` 的**凭据纪元**列。
        # ``revision`` 是归属关系与授权的 CAS 版本（``expected_revision`` 继续用它）；
        # ``credential_revision`` 只表达「哪些凭据还有效」—— 授权变更不抬它，撤销 /
        # 换绑 / owner 重置才抬。老库缺列 ⇒ 按默认值 0 加列，再把 0 回填成当前
        # ``revision``（升级前按旧规则仍然有效的 key 升级后照样有效）。
        ownership_columns = {
            str(row[1]) for row in conn.execute("PRAGMA table_info(agent_ownership)")
        }
        if "credential_revision" not in ownership_columns:
            try:
                conn.execute(
                    "ALTER TABLE agent_ownership ADD COLUMN"
                    " credential_revision INTEGER NOT NULL DEFAULT 0"
                )
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise
        # 回填幂等（只补 0，不覆盖既有纪元）；重复执行是空操作。
        conn.execute(
            "UPDATE agent_ownership SET credential_revision = revision"
            " WHERE credential_revision = 0"
        )

    def close(self) -> None:
        """关闭连接（数据已落盘，重开仍在）· Close & flush."""
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None
                self._depth = 0

    def __enter__(self) -> Self:
        _ = self.connection  # 触发建库 + 建表（首次启动自动建表）
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """``BEGIN IMMEDIATE`` 事务（可嵌套：内层是空操作）.

        为什么是 IMMEDIATE：并发解析时先拿写锁再「查有无绑定 → 建号 → 写绑定」，
        否则两个进程会同时看到「没有」并各铸一个 uid（双铸币）。
        """
        conn = self.connection
        if self._depth:
            self._depth += 1
            try:
                yield conn
            finally:
                self._depth -= 1
            return
        conn.execute("BEGIN IMMEDIATE")
        self._depth = 1
        try:
            yield conn
        except BaseException:
            self._depth = 0
            conn.execute("ROLLBACK")
            raise
        else:
            self._depth = 0
            conn.execute("COMMIT")

    # ── identities ────────────────────────────────────────────────

    @staticmethod
    def _check_kind(kind: str) -> str:
        value = (kind or "").strip().lower()
        if value not in KINDS:
            raise IdentityStoreError(f"kind 必须是 {'/'.join(KINDS)}（收到 {kind!r}）")
        return value

    @staticmethod
    def _check_status(status: str) -> str:
        value = (status or "").strip().lower()
        if value not in STATUSES:
            raise IdentityStoreError(f"status 必须是 {'/'.join(STATUSES)}（收到 {status!r}）")
        return value

    def create_identity(
        self,
        kind: str = "human",
        *,
        uid: str | None = None,
        handle: str | None = None,
        display_name: str = "",
        framework: str = "",
        status: str = "active",
        nickname: str = "",
    ) -> Identity:
        """新建一条身份（uid 缺省由内核铸造）· Insert a new identity.

        uid **不可变**：本方法只 ``INSERT``，同 uid 再建一律报错（不覆盖既有身份）。

        Raises:
            IdentityStoreError: uid 形状不合格 / 已存在 / handle 被占用 / 参数非法。
        """
        resolved_uid = identity.mint_uid() if uid is None else identity.normalize_uid(uid)
        kind_value = self._check_kind(kind)
        status_value = self._check_status(status)
        handle_value = _clean(handle, field="handle", required=False) or None
        display_value = _clean(display_name, field="display_name", required=False)
        framework_value = _clean(framework, field="framework", required=False)
        nickname_value = normalize_nickname(nickname, uid=resolved_uid)
        now = _now()
        with self.transaction() as conn:
            try:
                conn.execute(
                    "INSERT INTO identities"
                    " (uid, kind, handle, display_name, status, framework, created_at,"
                    "  updated_at, nickname)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        resolved_uid,
                        kind_value,
                        handle_value,
                        display_value,
                        status_value,
                        framework_value,
                        now,
                        now,
                        nickname_value,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                detail = str(exc)
                if "identities.handle" in detail or "idx_identities_handle" in detail:
                    raise IdentityStoreError(
                        f"handle 已被占用：{handle_value!r}（handle 全局唯一）"
                    ) from exc
                raise IdentityStoreError(
                    f"uid 已存在：{resolved_uid}（uid 不可变，不覆盖既有身份）"
                ) from exc
        logger.debug(
            "[identity] 新建身份 uid=%s kind=%s handle=%s", resolved_uid, kind_value, handle_value
        )
        return self.get_identity(resolved_uid)  # type: ignore[return-value]

    def get_identity(self, uid: str) -> Identity | None:
        """按 uid 取身份（形状不合格 ⇒ ``None``，不抛错）· Lookup by uid."""
        try:
            normalized = identity.normalize_uid(uid)
        except identity.IdentityError:
            return None
        row = self.connection.execute(
            "SELECT * FROM identities WHERE uid = ?", (normalized,)
        ).fetchone()
        return _identity_from_row(row) if row else None

    def find_by_handle(self, handle: str) -> Identity | None:
        """按 handle 取身份（大小写不敏感：handle 是小写地址）· Lookup by handle."""
        value = str(handle or "").strip().lower()
        if not value:
            return None
        row = self.connection.execute(
            "SELECT * FROM identities WHERE handle = ?", (value,)
        ).fetchone()
        return _identity_from_row(row) if row else None

    def list_identities(self, *, kind: str = "", status: str = "") -> list[Identity]:
        """列身份（可按 kind / status 过滤）· List identities."""
        sql = "SELECT * FROM identities WHERE 1=1"
        params: list[Any] = []
        if kind:
            sql += " AND kind = ?"
            params.append(self._check_kind(kind))
        if status:
            sql += " AND status = ?"
            params.append(self._check_status(status))
        sql += " ORDER BY created_at, uid"
        return [_identity_from_row(r) for r in self.connection.execute(sql, params)]

    def upsert_app(
        self,
        uid: str,
        *,
        kind: str = "app",
        handle: str | None = None,
        display_name: str = "",
        owner_uid: str = "",
        scopes: tuple[str, ...] | list[str] = (),
        builtin: bool = True,
    ):
        """登记一个**应用型主体**（内置应用：内核通知、MCP 工具面等）。

        应用是「资质 + 凭据 + 权限范围」的载体，不发言、不干活；发言由它的机器人身份承担。
        这里只落账：``identities.kind='app'`` + ``app_profiles``（owner / scopes / builtin）。
        """
        identity_row = self.upsert_identity(
            uid, kind=kind, handle=handle, display_name=display_name, framework="shepherd"
        )
        now = _now()
        conn = self.connection
        try:
            conn.execute(
                "INSERT INTO app_profiles(uid, owner_uid, scopes, builtin, created_at, updated_at)"
                " VALUES(?,?,?,?,?,?)"
                " ON CONFLICT(uid) DO UPDATE SET owner_uid=excluded.owner_uid,"
                " scopes=excluded.scopes, builtin=excluded.builtin, updated_at=excluded.updated_at",
                (identity_row.uid, owner_uid, ",".join(scopes), 1 if builtin else 0, now, now),
            )
            conn.commit()
        finally:
            conn.close()
        return identity_row

    def upsert_identity(
        self,
        uid: str,
        *,
        kind: str = "human",
        handle: str | None = None,
        display_name: str = "",
        framework: str = "",
        nickname: str = "",
    ) -> Identity:
        """幂等导入一条存量身份 · Idempotent import of an existing identity.

        - uid 不存在 ⇒ 新建
        - uid 已存在 ⇒ **只补空字段**（不改 uid、不抢别人占用的 handle）
        - 重复执行不新增行（:func:`import_agent_profiles` 的幂等基准）
        - ``nickname`` **绝不覆盖回空**（#386）：用户自选展示名属于用户，重复导入 /
          enrollment 不得把它清掉；非空新值才写。

        Raises:
            IdentityStoreError: uid 形状不合格。
        """
        resolved_uid = identity.normalize_uid(uid)
        nickname_value = normalize_nickname(nickname, uid=resolved_uid)
        existing = self.get_identity(resolved_uid)
        if existing is None:
            try:
                return self.create_identity(
                    kind,
                    uid=resolved_uid,
                    handle=handle,
                    display_name=display_name,
                    framework=framework,
                    nickname=nickname_value,
                )
            except IdentityStoreError as exc:
                # handle 被别人占用：身份本身仍要落账（handle 不是真源），
                # 只是不抢 —— 这是「重复执行」与「两个 profile 撞名」的分界。
                if "handle 已被占用" not in str(exc):
                    raise
                logger.warning(
                    "[identity][WARN] ⚠️ uid=%s 的 handle %r 已被占用，身份照落账但不写 handle",
                    resolved_uid,
                    handle,
                )
                return self.create_identity(
                    kind,
                    uid=resolved_uid,
                    display_name=display_name,
                    framework=framework,
                    nickname=nickname_value,
                )
        handle_value = (handle or "").strip().lower()
        if handle_value and not existing.handle:
            owner = self.find_by_handle(handle_value)
            if owner is None:
                self.connection.execute(
                    "UPDATE identities SET handle = ?, updated_at = ? WHERE uid = ?",
                    (handle_value, _now(), resolved_uid),
                )
        display_value = str(display_name or "").strip()
        framework_value = str(framework or "").strip()
        if display_value and display_value != existing.display_name:
            self.connection.execute(
                "UPDATE identities SET display_name = ?, updated_at = ? WHERE uid = ?",
                (display_value, _now(), resolved_uid),
            )
        if framework_value and framework_value != existing.framework:
            self.connection.execute(
                "UPDATE identities SET framework = ?, updated_at = ? WHERE uid = ?",
                (framework_value, _now(), resolved_uid),
            )
        # #386：nickname 只增不空 —— 非空新值才写，空值永远不覆盖用户已选的名字。
        if nickname_value and nickname_value != existing.nickname:
            self.connection.execute(
                "UPDATE identities SET nickname = ?, updated_at = ? WHERE uid = ?",
                (nickname_value, _now(), resolved_uid),
            )
        return self.get_identity(resolved_uid)  # type: ignore[return-value]

    def set_nickname(self, uid: str, nickname: str) -> bool:
        """改用户自选展示名（只碰 ``nickname`` + ``updated_at``）· Set nickname only.

        ``display_name`` / ``handle`` / ``kind`` / ``status`` 一律不动 ——
        ``display_name`` 仍是 IdP / enrollment 真源。``""`` 表示清除 nickname
        （展示侧回落 ``display_name``）。
        """
        normalized = identity.normalize_uid(uid)
        value = normalize_nickname(nickname, uid=normalized)
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE identities SET nickname = ?, updated_at = ? WHERE uid = ?",
                (value, _now(), normalized),
            )
        return cur.rowcount > 0

    def set_status(self, uid: str, status: str) -> bool:
        """改状态（停用不回收，uid 永不复用）· Update status."""
        normalized = identity.normalize_uid(uid)
        value = self._check_status(status)
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE identities SET status = ?, updated_at = ? WHERE uid = ?",
                (value, _now(), normalized),
            )
        return cur.rowcount > 0

    # ── account_bindings ──────────────────────────────────────────

    def lookup_binding(
        self,
        channel: str,
        claim: str,
        external_id: str,
        *,
        include_revoked: bool = False,
    ) -> Binding | None:
        """按三元组取一条绑定（缺省只看活行）· Lookup one binding."""
        row = self.connection.execute(
            "SELECT * FROM account_bindings WHERE channel = ? AND claim = ? AND external_id = ?",
            (
                _clean(channel, field="channel"),
                _clean(claim, field="claim"),
                _clean(external_id, field="external_id"),
            ),
        ).fetchone()
        if row is None:
            return None
        binding = _binding_from_row(row)
        if binding.revoked and not include_revoked:
            return None
        return binding

    def list_bindings(self, uid: str, *, include_revoked: bool = False) -> list[Binding]:
        """列某 uid 的全部绑定（缺省不含已解绑）· List bindings of a uid."""
        normalized = identity.normalize_uid(uid)
        sql = "SELECT * FROM account_bindings WHERE uid = ?"
        if not include_revoked:
            sql += " AND revoked_at IS NULL"
        sql += " ORDER BY channel, claim, external_id"
        return [_binding_from_row(r) for r in self.connection.execute(sql, (normalized,))]

    def bind(
        self,
        channel: str,
        claim: str,
        external_id: str,
        uid: str,
        *,
        scope: str | None = None,
        label: str = "",
        created_by: str = "",
        allow_move: bool = False,
    ) -> Binding:
        """把一条渠道标识绑到 uid · Bind a channel claim to a uid.

        状态机（同一三元组只有一行，PK 决定）：

        - 无行 ⇒ 新建
        - 活行、同 uid ⇒ 幂等（只刷新 label / scope 等元数据）
        - 已解绑、同 uid ⇒ 复用（清 ``revoked_at``）
        - 指向**另一个** uid ⇒ 默认 :class:`BindingConflict`；
          ``allow_move=True`` 才改绑，且旧状态先写进 ``account_binding_history``

        Raises:
            BindingConflict: 该三元组已指向另一 uid 而 ``allow_move=False``。
            IdentityStoreError: uid 不存在 / 参数非法（空串、超长）。
        """
        channel_value = _clean(channel, field="channel")
        claim_value = _clean(claim, field="claim")
        external_value = _clean(external_id, field="external_id")
        target = identity.normalize_uid(uid)
        if self.get_identity(target) is None:
            raise IdentityStoreError(
                f"绑定目标 uid 不在账本里：{target}（先 create_identity 再 bind）"
            )
        scope_value = (scope or claim_scope(claim_value)).strip().lower()
        if scope_value not in CLAIM_SCOPES:
            raise IdentityStoreError(f"scope 必须是 {'/'.join(CLAIM_SCOPES)}（收到 {scope!r}）")
        label_value = _clean(label, field="label", required=False)
        by_value = _clean(created_by, field="created_by", required=False)
        now = _now()

        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM account_bindings"
                " WHERE channel = ? AND claim = ? AND external_id = ?",
                (channel_value, claim_value, external_value),
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO account_bindings"
                    " (channel, claim, external_id, uid, scope, label, created_by,"
                    "  created_at, updated_at, revoked_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                    (
                        channel_value,
                        claim_value,
                        external_value,
                        target,
                        scope_value,
                        label_value,
                        by_value,
                        now,
                        now,
                    ),
                )
            else:
                current = _binding_from_row(row)
                if current.uid != target and not allow_move:
                    raise BindingConflict(
                        f"绑定冲突：{channel_value}/ {claim_value}/{external_value}"
                        f" 已指向 {current.uid}，本次请求 {target}。"
                        " 改绑必须显式传 allow_move=True（弱标识不自动合并）。"
                    )
                if current.uid != target:
                    # 改绑：旧归属进历史表（PK 决定这一行只能有一个 uid）
                    self._archive(conn, current, reason="move", now=now)
                    conn.execute(
                        "UPDATE account_bindings"
                        " SET uid = ?, scope = ?, label = ?, updated_at = ?, revoked_at = NULL"
                        " WHERE channel = ? AND claim = ? AND external_id = ?",
                        (
                            target,
                            scope_value,
                            label_value,
                            now,
                            channel_value,
                            claim_value,
                            external_value,
                        ),
                    )
                elif current.revoked:
                    # 解绑后原主重新接入 ⇒ 复用这一行（不新建，历史不重写）
                    conn.execute(
                        "UPDATE account_bindings"
                        " SET revoked_at = NULL, scope = ?, label = ?, updated_at = ?"
                        " WHERE channel = ? AND claim = ? AND external_id = ?",
                        (
                            scope_value,
                            label_value,
                            now,
                            channel_value,
                            claim_value,
                            external_value,
                        ),
                    )
                elif scope_value != current.scope or label_value != current.label:
                    conn.execute(
                        "UPDATE account_bindings SET scope = ?, label = ?, updated_at = ?"
                        " WHERE channel = ? AND claim = ? AND external_id = ?",
                        (
                            scope_value,
                            label_value,
                            now,
                            channel_value,
                            claim_value,
                            external_value,
                        ),
                    )
        return self.lookup_binding(channel_value, claim_value, external_value, include_revoked=True)  # type: ignore[return-value]

    def enroll_external_agent(
        self,
        *,
        issuer: str,
        tenant: str,
        sub: str,
        handle: str | None = None,
        display_name: str = "",
        framework: str = "",
        label: str = "agent enrollment",
        created_by: str = "agent-enrollment",
    ) -> EnrollmentResult:
        """外部 issuer 断言注册智能体：同一 ``BEGIN IMMEDIATE`` 事务完成「查映射 → 建身份 → 建映射」。

        键固定 ``channel = "<issuer>:<tenant>"`` / ``claim = "agent"`` /
        ``external_id = sub`` / ``scope = "tenant"``。

        - 命中 active 映射且指向 active 的 ``kind=agent`` 身份 ⇒ 复用同一 uid
          （不新建身份、不改绑、不动绑定元数据）。
        - 命中映射但映射已撤销 / 指向非 agent / 身份已停用 / 目标不存在 ⇒
          :class:`EnrollmentRejected`（不复活、不改绑、不按 handle / 显示名合并）。
        - 无映射 ⇒ 新建 ``kind=agent`` 身份 + 绑定同一事务；失败整笔回滚，
          不留下没有映射的孤儿身份。
        - handle 被其他身份占用 ⇒ ``EnrollmentRejected("handle_conflict")``。

        Raises:
            EnrollmentRejected: 显式拒绝（``code`` 见类文档）。
            IdentityStoreError: 参数形状等非注册语义的错误。
            identity.IdentityError: uid 生成异常（极少见）。
        """
        from . import identity_lookup

        key = identity_lookup.normalize_key(issuer, tenant, sub)
        handle_value = str(handle or "").strip().lower() or None
        display_value = str(display_name or "").strip()
        framework_value = str(framework or "").strip()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM account_bindings"
                " WHERE channel = ? AND claim = 'agent' AND external_id = ?",
                (key.channel, key.sub),
            ).fetchone()
            if row is not None:
                binding = _binding_from_row(row)
                if binding.revoked:
                    raise EnrollmentRejected(
                        "mapping_revoked", f"映射已撤销：{key.channel}/{key.sub}"
                    )
                existing = self.get_identity(binding.uid)
                if existing is None:
                    raise EnrollmentRejected(
                        "binding_dangling", f"映射指向不存在的 uid：{binding.uid}"
                    )
                if str(existing.kind or "").strip().lower() != "agent":
                    raise EnrollmentRejected(
                        "not_agent", f"映射指向非 agent 身份：{existing.uid}"
                    )
                if str(existing.status or "").strip().lower() != "active":
                    raise EnrollmentRejected(
                        "disabled", f"智能体身份已停用：{existing.uid}"
                    )
                return EnrollmentResult(identity=existing, created=False)

            try:
                created = self.create_identity(
                    "agent",
                    handle=handle_value,
                    display_name=display_value,
                    framework=framework_value,
                )
            except IdentityStoreError as exc:
                if "handle 已被占用" in str(exc):
                    raise EnrollmentRejected(
                        "handle_conflict", f"handle 已被占用：{handle_value!r}"
                    ) from exc
                raise
            self.bind(
                key.channel,
                "agent",
                key.sub,
                created.uid,
                scope="tenant",
                label=label,
                created_by=created_by,
            )
        logger.debug(
            "[identity] 外部注册智能体 channel=%s uid=%s created=%s",
            key.channel,
            created.uid,
            True,
        )
        return EnrollmentResult(identity=created, created=True)

    def unbind(self, channel: str, claim: str, external_id: str) -> bool:
        """解绑（**软删**：写 ``revoked_at``，不删行）· Revoke a binding.

        Returns:
            ``True`` = 本次确实解绑了一条活行；``False`` = 本来就没有活行。

        历史消息的归属靠这一行保留（设计 §十.6），所以这里**永不 DELETE**。
        """
        channel_value = _clean(channel, field="channel")
        claim_value = _clean(claim, field="claim")
        external_value = _clean(external_id, field="external_id")
        now = _now()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM account_bindings"
                " WHERE channel = ? AND claim = ? AND external_id = ?"
                "   AND revoked_at IS NULL",
                (channel_value, claim_value, external_value),
            ).fetchone()
            if row is None:
                return False
            self._archive(conn, _binding_from_row(row), reason="unbind", now=now)
            conn.execute(
                "UPDATE account_bindings SET revoked_at = ?, updated_at = ?"
                " WHERE channel = ? AND claim = ? AND external_id = ?",
                (now, now, channel_value, claim_value, external_value),
            )
        return True

    @staticmethod
    def _archive(conn: sqlite3.Connection, binding: Binding, *, reason: str, now: str) -> None:
        """把一行绑定的**当前状态**留痕进 ``account_binding_history``."""
        conn.execute(
            "INSERT INTO account_binding_history"
            " (channel, claim, external_id, uid, scope, label, created_by,"
            "  created_at, updated_at, revoked_at, recorded_at, reason)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                binding.channel,
                binding.claim,
                binding.external_id,
                binding.uid,
                binding.scope,
                binding.label,
                binding.created_by,
                binding.created_at,
                binding.updated_at,
                binding.revoked_at or None,
                now,
                reason,
            ),
        )

    def binding_history(
        self, channel: str = "", claim: str = "", external_id: str = ""
    ) -> list[dict[str, Any]]:
        """绑定历史（改绑 / 解绑留痕）· Binding change history."""
        sql = "SELECT * FROM account_binding_history WHERE 1=1"
        params: list[Any] = []
        for column, value in (
            ("channel", channel),
            ("claim", claim),
            ("external_id", external_id),
        ):
            if value:
                sql += f" AND {column} = ?"
                params.append(_clean(value, field=column))
        sql += " ORDER BY history_id"
        return [dict(r) for r in self.connection.execute(sql, params)]

    # ── identity_unresolved ───────────────────────────────────────

    def record_unresolved(self, channel: str, claim: str, external_id: str) -> int:
        """记一条「认不出」的入站（同键累加 hits）· Record an unresolved claim.

        Returns:
            该键当前累计命中次数。

        入站解析失败**不丢消息**：调用方按匿名来源继续处理，这里只做运维线索
        （设计 §4.3）。因此本方法不抛错以外的副作用都不会打断消息流。
        """
        channel_value = _clean(channel, field="channel")
        claim_value = _clean(claim, field="claim")
        external_value = _clean(external_id, field="external_id")
        now = _now()
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO identity_unresolved"
                " (channel, claim, external_id, first_seen, last_seen, hits)"
                " VALUES (?, ?, ?, ?, ?, 1)"
                " ON CONFLICT(channel, claim, external_id)"
                " DO UPDATE SET last_seen = excluded.last_seen, hits = hits + 1",
                (channel_value, claim_value, external_value, now, now),
            )
            row = conn.execute(
                "SELECT hits FROM identity_unresolved"
                " WHERE channel = ? AND claim = ? AND external_id = ?",
                (channel_value, claim_value, external_value),
            ).fetchone()
        return int(row["hits"]) if row else 1

    def list_unresolved(self, limit: int = 100) -> list[dict[str, Any]]:
        """列未识别审计行（按最近出现倒序）· Unresolved audit rows."""
        rows = self.connection.execute(
            "SELECT * FROM identity_unresolved ORDER BY last_seen DESC LIMIT ?",
            (max(1, int(limit)),),
        )
        return [dict(r) for r in rows]

    # ── legacy 别名 · Legacy aliases ──────────────────────────────

    def set_legacy_alias(self, framework: str, profile: str, uid: str) -> None:
        """登记 ``<framework>:<profile>`` → uid（存量别名，幂等）· Set alias."""
        framework_value = _clean(framework, field="framework")
        profile_value = _clean(profile, field="profile")
        target = identity.normalize_uid(uid)
        if self.get_identity(target) is None:
            raise IdentityStoreError(f"别名目标 uid 不在账本里：{target}")
        now = _now()
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO identity_legacy_aliases"
                " (framework, profile, uid, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(framework, profile) DO UPDATE SET"
                "   uid = excluded.uid, updated_at = excluded.updated_at",
                (framework_value, profile_value, target, now, now),
            )

    def lookup_legacy_alias(self, framework: str, profile: str) -> str:
        """按 ``<framework>:<profile>`` 取 uid（无 ⇒ ``""``）· Lookup alias."""
        row = self.connection.execute(
            "SELECT uid FROM identity_legacy_aliases WHERE framework = ? AND profile = ?",
            (
                str(framework or "").strip(),
                str(profile or "").strip(),
            ),
        ).fetchone()
        return str(row["uid"]) if row else ""

    # ── 存量导入 · Import existing agents ─────────────────────────

    def import_agent_profiles(self, profiles_dir: str | None = None) -> dict[str, Any]:
        """把 ``profiles/*/agent.json`` 的存量身份导入账本 · Import existing agents.

        幂等：重复执行**不新增**行（uid 是主键，handle / display_name 只补空）。
        无 ``agent.json`` / 未注册（无 uid）的 profile 跳过并计入报告 —— 静默跳过
        会让「为什么这个 agent 不在账本里」无从回答。

        Returns:
            ``{"profiles": 扫描到几个身份文件, "identities": 落账几个,
            "aliases": 登记几个别名, "skipped": [(profile, 原因), ...]}``
        """
        root = os.path.abspath(os.path.expanduser(profiles_dir or paths.get_profiles_dir()))
        report: dict[str, Any] = {"profiles": 0, "identities": 0, "aliases": 0, "skipped": []}
        if not os.path.isdir(root):
            report["skipped"].append((root, "profile 目录不存在"))
            return report
        for entry in sorted(os.listdir(root)):
            path = os.path.join(root, entry, identity.AGENT_FILE_NAME)
            if not os.path.isfile(path):
                continue
            report["profiles"] += 1
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
            except (OSError, json.JSONDecodeError) as exc:
                report["skipped"].append((entry, f"identity 文件读不了：{exc}"))
                continue
            if not isinstance(data, dict):
                report["skipped"].append((entry, "identity 文件顶层不是对象"))
                continue
            raw_uid = str(data.get("uid") or "").strip()
            if not raw_uid:
                report["skipped"].append((entry, "未注册（无 uid）"))
                continue
            try:
                record = self.upsert_identity(
                    raw_uid,
                    kind="agent",
                    handle=str(data.get("handle") or "").strip() or None,
                    display_name=str(data.get("display_name") or "").strip(),
                    framework=str(data.get("framework") or "").strip()
                    or identity.DEFAULT_FRAMEWORK,
                )
            except (IdentityStoreError, identity.IdentityError) as exc:
                report["skipped"].append((entry, f"身份不合格：{exc}"))
                continue
            report["identities"] += 1
            self.set_legacy_alias(record.framework or identity.DEFAULT_FRAMEWORK, entry, record.uid)
            report["aliases"] += 1
        return report


# ── 便捷入口 · Convenience ────────────────────────────────────────────


def import_agent_profiles(
    profiles_dir: str | None = None, *, db_path: str | None = None
) -> dict[str, Any]:
    """一次性导入存量智能体身份（脚本 / 首次启动调用）· One-shot import."""
    with IdentityStore(db_path) as store:
        return store.import_agent_profiles(profiles_dir)


def split_claims(claims: Sequence[Any]) -> list[tuple[str, str]]:
    """归一化 claims 入参：``[(claim, value), ...]``，丢掉空值、保序.

    接受 ``[(claim, value)]`` / ``[[claim, value]]``；其它形状 = 调用方写错了，
    响亮报错（安静地当成「没有 claim」会让未识别审计里查不到原因）。
    """
    if claims is None:
        raise IdentityStoreError("claims 不能为空（至少一条 (claim, value)）")
    if isinstance(claims, (str, bytes)):
        raise IdentityStoreError("claims 必须是 [(claim, value), ...]，不是字符串")
    normalized: list[tuple[str, str]] = []
    for item in claims:
        if not isinstance(item, Iterable) or isinstance(item, (str, bytes)):
            raise IdentityStoreError(f"claims 的元素必须是 (claim, value) 二元组：{item!r}")
        pair = list(item)
        if len(pair) != 2:
            raise IdentityStoreError(f"claims 的元素必须是二元组：{item!r}")
        claim, value = _clean(pair[0], field="claim"), str(pair[1] or "").strip()
        if not value:
            continue
        normalized.append((claim, value))
    if not normalized:
        raise IdentityStoreError("claims 里没有非空值")
    return normalized


__all__ = [
    "CLAIM_SCOPES",
    "IDENTITY_DB_ENV",
    "NICKNAME_MAX",
    "SCOPE_BY_CLAIM",
    "Binding",
    "BindingConflict",
    "EnrollmentRejected",
    "EnrollmentResult",
    "Identity",
    "IdentityStore",
    "IdentityStoreError",
    "claim_scope",
    "get_identity_db_path",
    "import_agent_profiles",
    "normalize_nickname",
    "split_claims",
]
