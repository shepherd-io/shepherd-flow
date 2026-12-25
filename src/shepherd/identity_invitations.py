"""邮箱预置与首次登录认领 · Email invitations (MVP · #18)

真源：``docs/design/email-invitations.md``（决策 D1–D8）

问题 · Why
----------
管理员要「**在没人登录过、也不存在 UID** 的情况下把人预置进项目」：按邮箱导入 →
预分配项目与角色（pending 邀请）→ 这个人第一次用企业 IAM 登录 → 内核解析出唯一人类
身份、校验邀请、自动激活成员资格。

现状（本模块落地前）：身份账本只有 ``account_bindings``，没有任何「待办邀请」，
门户令牌也不带 ``email``。于是「先建号再登录」这条路走不通。

三条路线纪律（照抄设计，不要自行发挥）
------------------------------------
1. **邮箱是 claim，不是身份列**（D1）：绑定键 ``(workbench:<tenant>, email,
   <email_norm>)``、``scope='tenant'`` —— 同一邮箱在两个租户是**两个 uid**，
   绝不写进 ``identities`` 表。
2. **导入时就铸 uid**（D2）：邀请行一出生就带稳定 uid，认领时只绑 ``sub``；
   未登录的人没有 ``project_members`` 行，因此没有任何访问权。
3. **认领是 saga，不是事务**（D3）：邀请行在 ``identity.db``，成员在 flow.db，
   两库不能一个事务提交。先在一个 ``BEGIN IMMEDIATE`` 里绑 ``sub`` + 置 ``claimed``，
   提交后逐条 ``authz.grant()``；失败置 ``failed`` / ``needs_approval``，
   由 :func:`reconcile` 重试（授予本身是幂等 upsert）。

安全边界
--------
- 只信**可信签发方**断言的 verified email（D4）：``email_verified`` 只接受布尔
  ``True``；门户没断言时**拒绝自动认领**（``email_verification_required``），
  **不**给这个 ``sub`` 另铸一个号 —— 否则同一个人会有两个身份。
- 角色天花板在**导入**和**认领**各校验一次（D5）：自查一次不够，
  邀请人可能在这期间被降权。``owner`` 一律拒绝，必须走
  :func:`shepherd.flow.authz.propose_grant` + 人类批准。
- 日志与报告里的邮箱**一律掩码**（D8）；CSV 原文件不落库。

Design: ``docs/design/email-invitations.md``
"""

from __future__ import annotations

import csv
import hashlib
import io
import logging
import os
import sqlite3
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .identity_store import IdentityStore, _now
from .uid_res import UIDRes

logger = logging.getLogger(__name__)

#: 绑定键（与 ``plugins/platforms/web/embed.py`` 同一套，聊天窗与邀请共用一条通道）。
CHANNEL_PREFIX = "workbench:"
#: 邮箱 claim 名（``SCOPE_BY_CLAIM`` 里登记为 ``global``，这里**必须**显式传 tenant）。
EMAIL_CLAIM = "email"
#: 嵌入登录的子主体 claim（``(channel, user_id, sub) → uid``）。
SUB_CLAIM = "user_id"
#: 邮箱绑定的稳定范围：**租户内**（D1 的核心，改坏就是跨租户串人）。
SCOPE = "tenant"
#: 邀请状态机：pending → claimed / revoked / expired（终态不再迁移）。
INVITE_STATES = ("pending", "claimed", "revoked", "expired")
#: 跨库授予（saga）状态：pending → applied / failed / needs_approval。
MEMBERSHIP_STATES = ("pending", "applied", "failed", "needs_approval")
#: 追加审计表的事件取值（D8）。
EVENT_NAMES = (
    "imported",
    "claimed",
    "claim_rejected",
    "revoked",
    "expired",
    "grant_applied",
    "grant_failed",
)
#: 邀请有效期（天）：``SHEPHERD_INVITATION_TTL_DAYS`` 覆盖，缺省 7 天（D8）。
TTL_ENV = "SHEPHERD_INVITATION_TTL_DAYS"
DEFAULT_TTL_DAYS = 7
#: 邮箱长度上限（RFC 5321 的 addr-spec 上限）· Max email length.
MAX_EMAIL_CHARS = 254
#: 时间口径与身份账本一致（字符串可比较 ⇒ 惰性过期不需要定时任务）。
TIME_FMT = "%Y-%m-%d %H:%M:%S"
#: CSV 列：``email`` 必填；其余按行覆盖命令行默认值。
CSV_REQUIRED = ("email",)
CSV_OPTIONAL = ("role", "project", "expires_at")
#: 绑定行的创建者标记（运维据此分辨「谁建的」）。
CREATED_BY = "invite"

# ── 稳定错误码（与 authz 的码同源，便于调用方按 code 分支）─────────────
CODE_INVALID_EMAIL = "invalid_email"
CODE_INVALID_ROLE = "invalid_role"
CODE_INVALID_EXPIRES = "invalid_expires"
CODE_INVALID_CSV = "invalid_csv"
CODE_MISSING_FIELD = "missing_field"
CODE_FORBIDDEN_PROJECT = "forbidden_project"
CODE_FORBIDDEN_ROLE = "forbidden_role"
CODE_PENDING_HUMAN_APPROVAL = "pending_human_approval"
CODE_SELF_ESCALATION = "self_escalation"
CODE_AUTHZ_UNAVAILABLE = "authz_unavailable"
CODE_IDENTITY_CONFLICT = "identity_conflict"
CODE_EMAIL_VERIFICATION_REQUIRED = "email_verification_required"
CODE_NOT_FOUND = "invitation_not_found"
CODE_ALREADY_CLOSED = "invitation_closed"
CODE_PROJECT_NOT_FOUND = "project_not_found"

#: 这些拒绝理由**不是**「重试就能过」，而是「要人类补一次授权」⇒ ``needs_approval``。
_APPROVAL_CODES = frozenset(
    {
        CODE_FORBIDDEN_PROJECT,
        CODE_FORBIDDEN_ROLE,
        CODE_PENDING_HUMAN_APPROVAL,
        CODE_SELF_ESCALATION,
        CODE_IDENTITY_CONFLICT,
        "grant_to_sub_agent",  # authz.CODE_GRANT_TO_SUB_AGENT
    }
)


class InvitationError(Exception):
    """显式失败（参数不合格 / 权限不足 / 状态不对）。``code`` 稳定，文案可给使用者看。"""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code


class EmailVerificationRequired(InvitationError):
    """令牌里的邮箱**未被可信签发方断言**，但该邮箱有 pending 邀请（D4）。

    调用方必须原样把 ``email_verification_required`` 交回使用者，并且
    **不铸号、不绑 sub、不激活**。
    """

    def __init__(self, email_masked: str, invitations: Sequence[str] = ()) -> None:
        super().__init__(
            CODE_EMAIL_VERIFICATION_REQUIRED,
            f"邮箱 {email_masked} 尚未通过可信渠道验证，无法自动认领邀请",
        )
        self.invitations = tuple(invitations)


class IdentityClaimConflict(InvitationError):
    """绑定冲突：``sub`` 已属于别人、或邀请的 uid 已绑了别的 ``sub``。

    **不改绑、不授予** —— 账号合并只能人工做（D6）。
    """


# ══════════════════════════════════════════════════════════════════
#  邮箱 / 时间 归一化（D7）
# ══════════════════════════════════════════════════════════════════


def normalize_email(raw: Any) -> str:
    """规范化邮箱用于**匹配**：``strip()`` + 整体 ``lower()``（D7）。

    Raises:
        InvitationError: 空 / 超长 / 含空白 / ``@`` 不是恰好一个 / 本地部分或域名为空。

    纪律：**不**去点号、**不**剥 plus tag、**不**做 provider 特定规则 ——
    那些规则只对部分邮箱成立，会把两个不同的人合并成一个。
    """
    text = str(raw or "").strip()
    if not text:
        raise InvitationError(CODE_INVALID_EMAIL, "邮箱为空")
    if len(text) > MAX_EMAIL_CHARS:
        raise InvitationError(CODE_INVALID_EMAIL, f"邮箱过长（>{MAX_EMAIL_CHARS} 字符）")
    if any(ch.isspace() for ch in text):
        raise InvitationError(CODE_INVALID_EMAIL, "邮箱里含空白")
    if text.count("@") != 1:
        raise InvitationError(CODE_INVALID_EMAIL, "邮箱必须恰好含一个 @")
    local, _, domain = text.partition("@")
    if not local.strip() or not domain.strip():
        raise InvitationError(CODE_INVALID_EMAIL, "邮箱的本地部分或域名不能为空")
    return text.lower()


def mask_email(value: Any) -> str:
    """邮箱掩码（``a***@example.com``）—— 日志与报告只准出现这个形态（D8）。"""
    text = str(value or "").strip()
    if not text:
        return ""
    local, sep, domain = text.partition("@")
    if not sep:
        return "***"
    return f"{local[:1]}***@{domain}"


def default_ttl_days() -> int:
    """邀请默认有效期（天）：``SHEPHERD_INVITATION_TTL_DAYS``，坏值回落 7 天。"""
    raw = os.environ.get(TTL_ENV, "").strip()
    if not raw:
        return DEFAULT_TTL_DAYS
    try:
        days = int(raw)
    except ValueError:
        logger.warning("[invite][WARN] ⚠️ %s=%r 不是整数，按 %d 天处理", TTL_ENV, raw, DEFAULT_TTL_DAYS)
        return DEFAULT_TTL_DAYS
    return days if days > 0 else DEFAULT_TTL_DAYS


def parse_expires(raw: Any, *, now: datetime | None = None, default_days: int | None = None) -> str:
    """把 ``--expires`` / CSV 的 ``expires_at`` 解析成规范时间串。

    接受：``2026-12-24``（当天 23:59:59）、``2026-12-24 18:00``、
    ``2026-12-24T18:00:00``、``2026-12-24 18:00:00``、``7d`` / ``7``（相对天数）、
    空串（⇒ ``default_days`` 天后，缺省见 :func:`default_ttl_days`）。

    Raises:
        InvitationError: 无法解析。
    """
    # 本地时间口径与身份账本 ``_now()`` 一致（字符串可比较 ⇒ 惰性过期不需要定时任务）。
    base = now or datetime.now()  # noqa: DTZ005
    text = str(raw or "").strip()
    if not text:
        days = default_ttl_days() if default_days is None else int(default_days)
        return (base + timedelta(days=days)).strftime(TIME_FMT)

    lowered = text.lower()
    if lowered.endswith("d") and lowered[:-1].strip().isdigit():
        return (base + timedelta(days=int(lowered[:-1].strip()))).strftime(TIME_FMT)
    if lowered.isdigit():  # 纯数字 = 相对天数（脚本里比日期好用）
        return (base + timedelta(days=int(lowered))).strftime(TIME_FMT)

    normalized = text.replace("T", " ").strip()
    for fmt, patch_end_of_day in (
        (TIME_FMT, False),
        ("%Y-%m-%d %H:%M", False),
        ("%Y-%m-%d", True),
    ):
        try:
            parsed = datetime.strptime(normalized, fmt)  # noqa: DTZ007 - 与账本同一本地口径
        except ValueError:
            continue
        if patch_end_of_day:
            parsed = parsed.replace(hour=23, minute=59, second=59)
        return parsed.strftime(TIME_FMT)
    raise InvitationError(
        CODE_INVALID_EXPIRES,
        f"有效期无法解析：{text!r}（要 YYYY-MM-DD / YYYY-MM-DD HH:MM:SS / Nd / 留空取默认）",
    )


def channel_for(tenant: str) -> str:
    """``tenant`` → 绑定通道名 ``workbench:<tenant>``。"""
    return f"{CHANNEL_PREFIX}{str(tenant or '').strip().lower()}"


# ══════════════════════════════════════════════════════════════════
#  行对象
# ══════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class Invitation:
    """一条邀请 · One invitation row."""

    id: str
    tenant: str
    email_norm: str
    email_raw: str
    uid: str
    project_id: str
    role: str
    invited_by: str
    state: str
    membership_state: str
    idempotency_key: str
    expires_at: str
    created_at: str
    updated_at: str
    claimed_at: str = ""
    claimed_sub: str = ""
    claim_issuer: str = ""
    revoked_at: str = ""
    revoked_by: str = ""
    revoke_reason: str = ""

    @property
    def email_masked(self) -> str:
        return mask_email(self.email_norm or self.email_raw)

    def expired(self, *, now: str | None = None) -> bool:
        """惰性过期判定（读时算，不依赖定时任务）· Lazy expiry check."""
        if self.state != "pending" or not self.expires_at:
            return False
        return self.expires_at <= (now or _now())


@dataclass(frozen=True)
class ClaimResult:
    """一次认领的结果（灌进日志与响应体用）."""

    uid: str
    tenant: str
    sub: str
    invitations: tuple[str, ...] = ()
    applied: tuple[str, ...] = ()
    needs_approval: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()

    @property
    def activated_projects(self) -> tuple[str, ...]:
        return self.applied


def _invitation_from_row(row: sqlite3.Row) -> Invitation:
    return Invitation(
        id=str(row["id"]),
        tenant=str(row["tenant"] or ""),
        email_norm=str(row["email_norm"] or ""),
        email_raw=str(row["email_raw"] or ""),
        uid=str(row["uid"] or ""),
        project_id=str(row["project_id"] or ""),
        role=str(row["role"] or ""),
        invited_by=str(row["invited_by"] or ""),
        state=str(row["state"] or ""),
        membership_state=str(row["membership_state"] or ""),
        idempotency_key=str(row["idempotency_key"] or ""),
        expires_at=str(row["expires_at"] or ""),
        created_at=str(row["created_at"] or ""),
        updated_at=str(row["updated_at"] or ""),
        claimed_at=str(row["claimed_at"] or ""),
        claimed_sub=str(row["claimed_sub"] or ""),
        claim_issuer=str(row["claim_issuer"] or ""),
        revoked_at=str(row["revoked_at"] or ""),
        revoked_by=str(row["revoked_by"] or ""),
        revoke_reason=str(row["revoke_reason"] or ""),
    )


# ══════════════════════════════════════════════════════════════════
#  底层读写（全部在调用方给的事务 / 连接里，不自开事务）
# ══════════════════════════════════════════════════════════════════


def _event(
    conn: sqlite3.Connection, invitation_id: str, event: str, *, actor: str = "", detail: str = ""
) -> None:
    """写一条审计事件（追加表，永不 UPDATE / DELETE）。"""
    conn.execute(
        "INSERT INTO identity_invitation_events (invitation_id, event, actor, detail, at)"
        " VALUES (?, ?, ?, ?, ?)",
        (invitation_id, event, str(actor or ""), str(detail or "")[:DETAIL_MAX], _now()),
    )


#: 审计 detail 的长度上限（防把整段响应体写进账本）。
DETAIL_MAX = 512


def _row_by_id(conn: sqlite3.Connection, invitation_id: str) -> Invitation | None:
    row = conn.execute(
        "SELECT * FROM identity_invitations WHERE id = ?", (str(invitation_id or ""),)
    ).fetchone()
    return _invitation_from_row(row) if row is not None else None


def _pending_rows(
    conn: sqlite3.Connection, tenant: str, email_norm: str, *, now: str | None = None
) -> list[Invitation]:
    """该租户该邮箱**未过期**的 pending 邀请（按创建顺序）。"""
    now_ts = now or _now()
    rows = conn.execute(
        "SELECT * FROM identity_invitations"
        " WHERE tenant = ? AND email_norm = ? AND state = 'pending'"
        "   AND (expires_at = '' OR expires_at > ?)"
        " ORDER BY created_at, id",
        (tenant, email_norm, now_ts),
    ).fetchall()
    return [_invitation_from_row(r) for r in rows]


def _expire_stale_rows(
    conn: sqlite3.Connection, tenant: str, email_norm: str, *, now: str | None = None
) -> list[Invitation]:
    """在**调用方已持有的写事务**里把该邮箱已过期的 pending 行置 ``expired`` 并留痕。

    与 :func:`_expire_stale` / :func:`_pending_rows` 同一判据（``expires_at <= now``）。
    导入路径必须先过期再找 pending：部分唯一索引 ``idx_identity_invitations_pending``
    只看 ``state='pending'``、不看 ``expires_at``，过期但尚未被惰性判定的行仍占着索引，
    直接 INSERT 新邀请会撞 UNIQUE。
    """
    now_ts = now or _now()
    rows = conn.execute(
        "SELECT * FROM identity_invitations"
        " WHERE tenant = ? AND email_norm = ? AND state = 'pending'"
        "   AND expires_at <> '' AND expires_at <= ?",
        (tenant, email_norm, now_ts),
    ).fetchall()
    expired: list[Invitation] = []
    for row in rows:
        invitation = _invitation_from_row(row)
        conn.execute(
            "UPDATE identity_invitations SET state = 'expired', updated_at = ?"
            " WHERE id = ? AND state = 'pending'",
            (now_ts, invitation.id),
        )
        _event(conn, invitation.id, "expired", detail=f"expires_at={invitation.expires_at}")
        expired.append(invitation)
    return expired


def _expire_stale(store: IdentityStore, tenant: str, email_norm: str) -> list[Invitation]:
    """惰性过期：把该邮箱已过期的 pending 行置 ``expired`` 并留痕。

    「读时判定」而不是定时任务：没有 cron 的部署也必须正确拒绝（D8）。
    先做**只读**探测再开写事务 —— 每次登录都会走这条路径，绝大多数请求没有过期行，
    不该因此拿一次写锁。
    """
    now = _now()
    conn = store.connection
    stale = conn.execute(
        "SELECT id FROM identity_invitations"
        " WHERE tenant = ? AND email_norm = ? AND state = 'pending'"
        "   AND expires_at <> '' AND expires_at <= ?",
        (tenant, email_norm, now),
    ).fetchall()
    if not stale:
        return []
    with store.transaction() as tx:
        expired = _expire_stale_rows(tx, tenant, email_norm, now=now)
    if expired:
        logger.info(
            "[invite] %d 条邀请已过期（%s / %s）",
            len(expired),
            tenant,
            mask_email(email_norm),
        )
    return expired


def _free_idempotency_key(conn: sqlite3.Connection, base: str, *, own_id: str = "") -> str:
    """同参重复导入不会撞唯一索引：撞了就加序号（``#2`` / ``#3`` …）。"""
    key = base
    suffix = 1
    while True:
        row = conn.execute(
            "SELECT id FROM identity_invitations WHERE idempotency_key = ?", (key,)
        ).fetchone()
        if row is None or str(row["id"]) == own_id:
            return key
        suffix += 1
        key = f"{base}#{suffix}"


def _idempotency_base(
    tenant: str, email_norm: str, project_id: str, role: str, expires_at: str
) -> str:
    raw = f"{tenant}|{email_norm}|{project_id}|{role}|{expires_at}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


# ══════════════════════════════════════════════════════════════════
#  角色天花板（导入 + 认领各校验一次 · D5）
# ══════════════════════════════════════════════════════════════════


def validate_grant_ceiling(project_id: str, invited_by: str, role: str) -> None:
    """校验「邀请人能不能把这个角色给出去」。

    Raises:
        InvitationError: ``pending_human_approval``（owner 只能走 propose_grant）/
            ``forbidden_project``（邀请人不是有效成员）/ ``forbidden_role``（角色过高）/
            ``authz_unavailable``（flow.db 或成员表不可用）。

    为什么不用 ``authz.grant`` 顺手校验：grant 会**落成员行**。导入阶段只允许
    「检查」，成员行必须等认领成功后才出现（非目标：不做「邀请即授予」）。
    """
    from .flow import authz

    target = str(role or "").strip().lower()
    if target not in authz.ROLE_ORDER:
        raise InvitationError(CODE_INVALID_ROLE, f"角色不合法：{role!r}")
    if target == "owner":
        raise InvitationError(
            CODE_PENDING_HUMAN_APPROVAL,
            "owner 不能通过邀请授予：请走 project owner propose（propose_grant）加人类批准",
        )
    if not str(project_id or "").strip():
        raise InvitationError(CODE_MISSING_FIELD, "缺少 project")
    if not str(invited_by or "").strip():
        raise InvitationError(CODE_MISSING_FIELD, "缺少邀请人（--by）")

    try:
        members = authz.list_members(project_id)
    except authz.AuthzError as exc:
        raise InvitationError(CODE_AUTHZ_UNAVAILABLE, f"授权表不可用：{exc.message}") from exc

    granter_role = ""
    for member in members:
        if str(member.get("uid") or "") == str(invited_by):
            granter_role = str(member.get("role") or "")
            break
    if not granter_role:
        raise InvitationError(
            CODE_FORBIDDEN_PROJECT, f"邀请人 {invited_by} 不是项目 {project_id} 的有效成员"
        )
    if authz.ROLE_ORDER[granter_role] < authz.ROLE_ORDER[target]:
        raise InvitationError(
            CODE_FORBIDDEN_ROLE,
            f"邀请角色 {target} 高于邀请人自己的角色 {granter_role}",
        )


# ══════════════════════════════════════════════════════════════════
#  导入（CSV → pending 邀请）
# ══════════════════════════════════════════════════════════════════


def _decode_csv(raw: bytes) -> str:
    """CSV 解码：UTF-8(含 BOM) 优先，Windows 中文环境常见的 GBK 兜底。"""
    for encoding in ("utf-8-sig", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise InvitationError(CODE_INVALID_CSV, "CSV 编码不是 UTF-8 / GBK，无法读取")


def read_people_csv(path: str) -> tuple[list[dict[str, str]], list[str]]:
    """读人员 CSV（**不落库**）· Parse a people CSV.

    Returns:
        ``(rows, unknown_columns)`` —— 未知列只报告、不报错（设计 §六）。

    Raises:
        InvitationError: 文件读不到 / 没有表头 / 缺 ``email`` 列。
    """
    expanded = os.path.expanduser(str(path or ""))
    try:
        with open(expanded, "rb") as fh:
            text = _decode_csv(fh.read())
    except OSError as exc:
        raise InvitationError(CODE_INVALID_CSV, f"读不到 CSV：{exc}") from exc

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise InvitationError(CODE_INVALID_CSV, "CSV 没有表头行")
    fields = [str(name or "").strip() for name in reader.fieldnames]
    missing = [name for name in CSV_REQUIRED if name not in fields]
    if missing:
        raise InvitationError(CODE_INVALID_CSV, f"CSV 缺必填列：{','.join(missing)}")
    unknown = [name for name in fields if name and name not in CSV_REQUIRED + CSV_OPTIONAL]

    rows: list[dict[str, str]] = []
    for raw_row in reader:
        clean: dict[str, str] = {}
        for key, value in raw_row.items():
            if key is None:  # 多出来的列：csv 把余下的塞进 None 键
                continue
            clean[str(key).strip()] = (value or "").strip() if isinstance(value, str) else ""
        if not any(clean.values()):  # 全空行（Excel 常见）跳过
            continue
        rows.append(clean)
    return rows, unknown


def _identity_display_name(invitation_email: str) -> str:
    """导入时铸的号只带掩码名（真名等本人登录后由门户 ``name`` 覆盖）。"""
    return mask_email(invitation_email)


def resolve_email_uid(store: IdentityStore, *, tenant: str, email_norm: str) -> str:
    """``(tenant, email)`` → uid；没有就铸号 + 落租户级邮箱绑定（D2）。

    用 ``binding_only=True``：邮箱不是全局地址，绝不能按 handle / uid 直通匹配。
    失败（DB 故障 / 该标识已被解绑）⇒ :class:`InvitationError`。
    """
    channel = channel_for(tenant)
    with UIDRes(store) as resolver:
        result = resolver.resolve(
            channel,
            [(EMAIL_CLAIM, email_norm)],
            allow_create=True,
            kind="human",
            display_name=_identity_display_name(email_norm),
            created_by=CREATED_BY,
            binding_only=True,
            scope=SCOPE,
        )
    if result.uid is None:
        raise InvitationError(
            CODE_IDENTITY_CONFLICT,
            f"邮箱 {mask_email(email_norm)} 无法解析成内核身份（可能已被解绑，需人工确认）",
        )
    # 老绑定可能是 ``global`` 范围（早期写入）：就地收紧成 tenant，避免跨租户串人；
    # label 留空（``uid_res`` 铸号时不带标签）也在这里补上掩码邮箱，便于运维检索。
    binding = store.lookup_binding(channel, EMAIL_CLAIM, email_norm)
    if binding is not None and (binding.scope != SCOPE or not binding.label):
        store.bind(
            channel,
            EMAIL_CLAIM,
            email_norm,
            result.uid,
            scope=SCOPE,
            label=mask_email(email_norm),
            created_by=CREATED_BY,
        )
    return result.uid


def import_invitations(
    store: IdentityStore,
    *,
    tenant: str,
    invited_by: str,
    project_id: str = "",
    role: str = "developer",
    expires_at: str = "",
    rows: Iterable[dict[str, Any]],
    dry_run: bool = False,
    resolve_project: Callable[[str], str | None] | None = None,
    unknown_columns: Sequence[str] = (),
    now: datetime | None = None,
) -> dict[str, Any]:
    """批量导入邀请（CLI ``project invite import`` 的唯一实现）。

    Args:
        store: 身份账本（邀请行落这里）。
        tenant: 租户名（小写归一）。
        invited_by: 邀请人 uid（**必须是项目有效成员**，角色不低于目标角色）。
        project_id: 默认项目 id；CSV 的 ``project`` 列可按行覆盖。
        role: 默认角色（CSV 的 ``role`` 列可按行覆盖）。
        expires_at: 默认有效期（CSV 的 ``expires_at`` 列可按行覆盖）。
        rows: 已解析的 CSV 行（``{列名: 值}``）。
        dry_run: ``True`` ⇒ 全部校验照做、**一行不写**（savepoint 回滚）。
        resolve_project: 把 ``project`` 引用（名 / id）解析成项目 id；缺省按 id 直用。
        unknown_columns: CSV 里不认识的列（只报告）。
        now: 注入时钟（测试用）。

    Returns:
        ``{"rows", "created", "updated", "skipped_duplicate", "invalid",
        "conflict", "unknown_columns", "dry_run", ...}``；每项条目带
        ``email``（**掩码**）/ ``reason`` / ``invitation_id``。
    """
    from .flow import authz

    tenant_v = str(tenant or "").strip().lower()
    if not tenant_v:
        raise InvitationError(CODE_MISSING_FIELD, "缺少 --tenant")
    by = str(invited_by or "").strip()
    if not by:
        raise InvitationError(CODE_MISSING_FIELD, "缺少 --by（邀请人 uid）")

    resolver = resolve_project or (lambda ref: str(ref or "").strip() or None)
    default_project = str(project_id or "").strip()
    default_role = str(role or "").strip().lower() or "developer"
    default_expires = parse_expires(expires_at, now=now)

    report: dict[str, Any] = {
        "tenant": tenant_v,
        "invited_by": by,
        "dry_run": bool(dry_run),
        "rows": 0,
        "created": [],
        "updated": [],
        "skipped_duplicate": [],
        "invalid": [],
        "conflict": [],
        "unknown_columns": list(unknown_columns),
    }

    with store.transaction() as conn:
        savepoint = "invite_dry_run" if dry_run else ""
        ceiling_cache: dict[tuple[str, str], InvitationError | None] = {}
        if savepoint:
            conn.execute(f"SAVEPOINT {savepoint}")
        try:
            for raw_row in rows:
                report["rows"] += 1
                entry = _import_one(
                    store,
                    conn,
                    row=raw_row,
                    tenant=tenant_v,
                    invited_by=by,
                    default_project=default_project,
                    default_role=default_role,
                    default_expires=default_expires,
                    resolve_project=resolver,
                    roles=authz.ROLE_ORDER,
                    dry_run=dry_run,
                    ceiling_cache=ceiling_cache,
                    now=now,
                )
                bucket = entry.pop("bucket")
                report[bucket].append(entry)
        finally:
            if savepoint:
                conn.execute(f"ROLLBACK TO {savepoint}")
                conn.execute(f"RELEASE {savepoint}")

    logger.info(
        "[invite] 导入完成 tenant=%s by=%s created=%d updated=%d dup=%d invalid=%d conflict=%d%s",
        tenant_v,
        by,
        len(report["created"]),
        len(report["updated"]),
        len(report["skipped_duplicate"]),
        len(report["invalid"]),
        len(report["conflict"]),
        "（dry-run：未落库）" if dry_run else "",
    )
    return report


def _import_one(
    store: IdentityStore,
    conn: sqlite3.Connection,
    *,
    row: dict[str, Any],
    tenant: str,
    invited_by: str,
    default_project: str,
    default_role: str,
    default_expires: str,
    resolve_project: Callable[[str], str | None],
    roles: dict[str, int],
    dry_run: bool,
    ceiling_cache: dict[tuple[str, str], InvitationError | None] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """处理一行：解析 → 校验 → （非 dry-run）落库。返回带 ``bucket`` 的条目。"""
    raw_email = row.get("email")
    try:
        email_norm = normalize_email(raw_email)
    except InvitationError as exc:
        return {
            "bucket": "invalid",
            "email": mask_email(raw_email),
            "reason": exc.message,
            "invitation_id": "",
        }

    label = mask_email(email_norm)

    def _invalid(reason: str) -> dict[str, Any]:
        return {"bucket": "invalid", "email": label, "reason": reason, "invitation_id": ""}

    def _conflict(reason: str, code: str = "") -> dict[str, Any]:
        return {
            "bucket": "conflict",
            "email": label,
            "reason": f"[{code}] {reason}" if code else reason,
            "invitation_id": "",
        }

    row_role = str(row.get("role") or "").strip().lower() or default_role
    if row_role not in roles:
        return _invalid(f"角色不合法：{row_role!r}")

    project_ref = str(row.get("project") or "").strip() or default_project
    if not project_ref:
        return _invalid("缺少 project（命令行 --project 或 CSV 的 project 列）")
    project = resolve_project(project_ref)
    if not project:
        return _invalid(f"项目不存在：{project_ref!r}")

    try:
        row_expires = parse_expires(
            str(row.get("expires_at") or "").strip() or default_expires, now=now
        )
    except InvitationError as exc:
        return _invalid(exc.message)

    # 角色天花板（D5，第一次校验：导入时）。
    # 一次批量导入通常几百行同 (项目, 角色)，缓存住结论 —— 否则每行都要开一次 flow.db。
    key = (project, row_role)
    if ceiling_cache is None or key not in ceiling_cache:
        try:
            validate_grant_ceiling(project, invited_by, row_role)
            verdict: InvitationError | None = None
        except InvitationError as exc:
            verdict = exc
        if ceiling_cache is not None:
            ceiling_cache[key] = verdict
    else:
        verdict = ceiling_cache[key]
    if verdict is not None:
        return _conflict(verdict.message, verdict.code)

    try:
        uid = resolve_email_uid(store, tenant=tenant, email_norm=email_norm)
    except InvitationError as exc:
        return _conflict(exc.message, exc.code)

    if uid == invited_by:  # authz.grant 的自提权约束：导入阶段就拦（别等到认领）
        return _conflict("不能邀请自己（authz：不可自我提权）", CODE_SELF_ESCALATION)

    # 注入时钟（测试用）统一到时间串口径；``None`` ⇒ 当前墙钟。
    now_ts = now.strftime(TIME_FMT) if now is not None else _now()

    # 先惰性过期再找 pending（与登录认领同一判据）：部分唯一索引只看 ``state='pending'``、
    # 不看 ``expires_at``，过期但尚未判定成 expired 的行仍占着索引；不先置 expired，
    # 新邀请的 INSERT 会撞 UNIQUE(tenant, email_norm, project_id)。
    # 过期是终态、不复活（与撤销后重新邀请同一语义）⇒ 旧行留痕 expired，长一条新 pending。
    # dry-run 走 SAVEPOINT，这部分写会被回滚，不留痕。
    _expire_stale_rows(conn, tenant, email_norm, now=now_ts)

    # 已有一条 pending ⇒ 更新角色 / 有效期，不长新行（D6）
    pending = _pending_rows(conn, tenant, email_norm, now=now_ts)
    existing = next((item for item in pending if item.project_id == project), None)
    if existing is not None:
        if existing.role == row_role and existing.expires_at == row_expires:
            if not dry_run:
                _event(
                    conn,
                    existing.id,
                    "imported",
                    actor=invited_by,
                    detail="replay: unchanged",
                )
            return {
                "bucket": "skipped_duplicate",
                "email": label,
                "reason": "已有同参数的 pending 邀请（未变更）",
                "invitation_id": existing.id,
            }
        if dry_run:
            return {
                "bucket": "updated",
                "email": label,
                "reason": f"role {existing.role}→{row_role}；dry-run 未写",
                "invitation_id": existing.id,
            }
        conn.execute(
            "UPDATE identity_invitations"
            " SET role = ?, expires_at = ?, invited_by = ?, idempotency_key = ?,"
            "     updated_at = ?"
            " WHERE id = ? AND state = 'pending'",
            (
                row_role,
                row_expires,
                invited_by,
                _free_idempotency_key(
                    conn,
                    _idempotency_base(tenant, email_norm, project, row_role, row_expires),
                    own_id=existing.id,
                ),
                now_ts,
                existing.id,
            ),
        )
        _event(
            conn,
            existing.id,
            "imported",
            actor=invited_by,
            detail=f"updated role={row_role} expires_at={row_expires}",
        )
        return {
            "bucket": "updated",
            "email": label,
            "reason": f"更新为 role={row_role} expires_at={row_expires}",
            "invitation_id": existing.id,
        }

    invitation_id = uuid.uuid4().hex
    if not dry_run:
        conn.execute(
            "INSERT INTO identity_invitations"
            " (id, tenant, email_norm, email_raw, uid, project_id, role, invited_by,"
            "  state, membership_state, idempotency_key, expires_at, created_at, updated_at,"
            "  claimed_at, claimed_sub, claim_issuer, revoked_at, revoked_by, revoke_reason)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'pending', ?, ?, ?, ?,"
            "         NULL, '', '', NULL, '', '')",
            (
                invitation_id,
                tenant,
                email_norm,
                str(raw_email or "").strip(),  # 原样保留：展示与审计用
                uid,
                project,
                row_role,
                invited_by,
                _free_idempotency_key(
                    conn, _idempotency_base(tenant, email_norm, project, row_role, row_expires)
                ),
                row_expires,
                now_ts,
                now_ts,
            ),
        )
        _event(
            conn,
            invitation_id,
            "imported",
            actor=invited_by,
            detail=f"project={project} role={row_role} expires_at={row_expires}",
        )
    return {
        "bucket": "created",
        "email": label,
        "reason": f"project={project} role={row_role} expires_at={row_expires}",
        "invitation_id": invitation_id,
    }


# ══════════════════════════════════════════════════════════════════
#  查询 / 撤销
# ══════════════════════════════════════════════════════════════════


def list_invitations(
    store: IdentityStore,
    *,
    tenant: str,
    project_id: str = "",
    state: str = "",
    email: str = "",
) -> list[Invitation]:
    """列邀请（含历史状态；``state`` 不在白名单 ⇒ 空表，不猜）。"""
    tenant_v = str(tenant or "").strip().lower()
    sql = "SELECT * FROM identity_invitations WHERE tenant = ?"
    params: list[Any] = [tenant_v]
    if project_id:
        sql += " AND project_id = ?"
        params.append(str(project_id))
    if state:
        if state not in INVITE_STATES:
            return []
        sql += " AND state = ?"
        params.append(state)
    if email:
        try:
            sql += " AND email_norm = ?"
            params.append(normalize_email(email))
        except InvitationError:
            return []
    sql += " ORDER BY created_at, id"
    return [_invitation_from_row(r) for r in store.connection.execute(sql, params)]


def pending_for_email(store: IdentityStore, *, tenant: str, email: str) -> list[Invitation]:
    """该租户该邮箱的 pending 且未过期邀请（先做惰性过期）。"""
    tenant_v = str(tenant or "").strip().lower()
    try:
        email_norm = normalize_email(email)
    except InvitationError:
        return []
    _expire_stale(store, tenant_v, email_norm)
    return _pending_rows(store.connection, tenant_v, email_norm)


def revoke(
    store: IdentityStore, invitation_id: str, *, by: str, reason: str = ""
) -> Invitation:
    """撤销一条 pending 邀请（**软删**：置 revoked，不 DELETE）。

    Raises:
        InvitationError: ``invitation_not_found`` / ``invitation_closed``（已终态）。
    """
    actor = str(by or "").strip()
    if not actor:
        raise InvitationError(CODE_MISSING_FIELD, "缺少 --by（操作人 uid）")
    with store.transaction() as conn:
        invitation = _row_by_id(conn, invitation_id)
        if invitation is None:
            raise InvitationError(CODE_NOT_FOUND, f"邀请不存在：{invitation_id}")
        if invitation.state != "pending":
            raise InvitationError(CODE_ALREADY_CLOSED, f"邀请已是终态：{invitation.state}")
        now = _now()
        conn.execute(
            "UPDATE identity_invitations"
            " SET state = 'revoked', revoked_at = ?, revoked_by = ?, revoke_reason = ?,"
            "     updated_at = ?"
            " WHERE id = ? AND state = 'pending'",
            (now, actor, str(reason or "")[:DETAIL_MAX], now, invitation.id),
        )
        _event(conn, invitation.id, "revoked", actor=actor, detail=str(reason or "")[:DETAIL_MAX])
        updated = _row_by_id(conn, invitation.id)
    logger.info(
        "[invite] 已撤销邀请 %s（%s，操作人 %s）",
        invitation.id,
        mask_email(invitation.email_norm),
        actor,
    )
    return updated or invitation


# ══════════════════════════════════════════════════════════════════
#  认领（首次可信登录）
# ══════════════════════════════════════════════════════════════════


def _active_sub_bindings(store: IdentityStore, uid: str, channel: str) -> list[str]:
    """该 uid 在该通道上已绑的 ``sub`` 列表（活行）。"""
    return [
        binding.external_id
        for binding in store.list_bindings(uid)
        if binding.channel == channel and binding.claim == SUB_CLAIM
    ]


def _bind_sub_in_tx(
    store: IdentityStore, conn: sqlite3.Connection, *, channel: str, sub: str, uid: str
) -> None:
    """在**已有事务**里绑 ``sub``（``store.bind`` 会嵌套复用同一事务）。"""
    store.bind(
        channel,
        SUB_CLAIM,
        sub,
        uid,
        scope=SCOPE,
        label=f"{channel}:{sub}"[:200],
        created_by=f"claim:{CREATED_BY}",
    )
    _ = conn  # 事务由调用方持有，这里只是声明「不另开事务」


def claim_invitations(
    store: IdentityStore,
    *,
    tenant: str,
    sub: str,
    email: str,
    email_verified: bool,
    claim_issuer: str = "",
    now: datetime | None = None,
) -> ClaimResult | None:
    """首次登录认领：``(tenant, sub, email)`` → 激活已预置的项目成员。

    Returns:
        ``None`` ⇒ 该邮箱没有 pending 邀请（调用方走**原有**铸号逻辑，行为逐字不变）。
        :class:`ClaimResult` ⇒ 已认领：``uid`` 是导入时铸好的那个 uid，
        ``applied`` 是本次真正授予成功的项目。

    Raises:
        EmailVerificationRequired: 有 pending 邀请但邮箱未被可信渠道断言
            （**不铸号、不绑 sub、不激活**）。
        IdentityClaimConflict: ``sub`` / ``uid`` 绑定冲突（不改绑、不授予）。
    """
    from .flow import authz  # 局部导入：身份层只在需要授予时碰 flow 层

    tenant_v = str(tenant or "").strip().lower()
    sub_v = str(sub or "").strip()
    if not tenant_v or not sub_v:
        return None
    try:
        email_norm = normalize_email(email)
    except InvitationError:
        # 令牌里的 email 只是**可选线索**：形状不对就当没有（老流程照走）。
        if str(email or "").strip():
            logger.warning("[invite] 忽略形状不合法 email claim（%s）", mask_email(email))
        return None

    channel = channel_for(tenant_v)
    _expire_stale(store, tenant_v, email_norm)
    pending = _pending_rows(store.connection, tenant_v, email_norm)
    if not pending:
        # 重复回调：``sub`` 已经绑过号 ⇒ 原样返回同一个 uid（幂等，绝不另铸）。
        # 登录入口（``embed.resolve_uid``）会先查绑定、根本走不到这里；
        # 这一支是给「直接调用本函数」的脚本与测试兜底的。
        bound = store.lookup_binding(channel, SUB_CLAIM, sub_v)
        if bound is not None:
            return ClaimResult(uid=bound.uid, tenant=tenant_v, sub=sub_v)
        return None

    if email_verified is not True:  # D4：只认布尔 true
        with store.transaction() as conn:
            for invitation in pending:
                _event(
                    conn,
                    invitation.id,
                    "claim_rejected",
                    actor=sub_v,
                    detail="email_verification_required",
                )
        logger.info(
            "[invite] 拒绝认领：邮箱 %s 未验证（租户 %s，sub=%s…）",
            mask_email(email_norm),
            tenant_v,
            sub_v[:6],
        )
        raise EmailVerificationRequired(
            mask_email(email_norm), [invitation.id for invitation in pending]
        )

    claimed: list[Invitation] = []
    with store.transaction() as conn:
        # 事务内**先**看 sub 绑定：并发的同一个 sub 只能有一个铸/绑赢家，
        # 后来的那个拿到的是同一个 uid（否则会重复绑、重复授予）。
        winner = store.lookup_binding(channel, SUB_CLAIM, sub_v)
        if winner is not None:
            return ClaimResult(uid=winner.uid, tenant=tenant_v, sub=sub_v)
        # 再重读邀请：并发赢家可能已经把 pending 全部认领掉了
        fresh = _pending_rows(conn, tenant_v, email_norm)
        if not fresh:
            return None

        uids = {invitation.uid for invitation in fresh}
        if len(uids) != 1:
            raise IdentityClaimConflict(
                f"邮箱 {mask_email(email_norm)} 的 pending 邀请指向多个 uid（{sorted(uids)}），需人工确认"
            )
        uid = next(iter(uids))
        if store.get_identity(uid) is None:
            raise IdentityClaimConflict(f"邀请指向的 uid {uid} 不在身份账本里，需人工确认")

        # 该 uid 已经绑了**别的** sub ⇒ 同一个人被两个门户身份认领：冲突，不改绑
        others = [item for item in _active_sub_bindings(store, uid, channel) if item != sub_v]
        if others:
            raise IdentityClaimConflict(
                f"uid {uid} 已绑定其他 sub（{others[0][:6]}…），同一邮箱只能属于一个登录身份"
            )

        # 邮箱绑定缺失（账本漂移）⇒ 按邀请行补齐；被解绑过且指向别人 ⇒ 冲突
        email_binding = store.lookup_binding(channel, EMAIL_CLAIM, email_norm)
        archived = store.lookup_binding(channel, EMAIL_CLAIM, email_norm, include_revoked=True)
        if email_binding is None:
            if archived is not None and archived.uid != uid:
                raise IdentityClaimConflict(
                    f"邮箱 {mask_email(email_norm)} 的绑定已解绑且原属另一 uid，需人工确认"
                )
            store.bind(
                channel,
                EMAIL_CLAIM,
                email_norm,
                uid,
                scope=SCOPE,
                label=mask_email(email_norm),
                created_by=CREATED_BY,
            )
        elif email_binding.uid != uid:
            raise IdentityClaimConflict(
                f"邮箱 {mask_email(email_norm)} 已绑定到另一 uid（{email_binding.uid}），需人工确认"
            )

        _bind_sub_in_tx(store, conn, channel=channel, sub=sub_v, uid=uid)

        now_ts = _now()
        for invitation in fresh:
            conn.execute(
                "UPDATE identity_invitations"
                " SET state = 'claimed', claimed_at = ?, claimed_sub = ?, claim_issuer = ?,"
                "     updated_at = ?"
                " WHERE id = ? AND state = 'pending'",
                (now_ts, sub_v, str(claim_issuer or CREATED_BY), now_ts, invitation.id),
            )
            _event(
                conn,
                invitation.id,
                "claimed",
                actor=sub_v,
                detail=f"issuer={claim_issuer or CREATED_BY} project={invitation.project_id}",
            )
            claimed.append(invitation)

    logger.info(
        "[invite] 已认领邀请 uid=%s 租户=%s 项目数=%d",
        uid,
        tenant_v,
        len(claimed),
    )

    # ── 提交之后：跨库授予（saga 的第二段）──
    applied: list[str] = []
    needs_approval: list[str] = []
    failed: list[str] = []
    for invitation in claimed:
        state = apply_membership(store, invitation, roles=authz.ROLE_ORDER)
        if state == "applied":
            applied.append(invitation.project_id)
        elif state == "needs_approval":
            needs_approval.append(invitation.project_id)
        else:
            failed.append(invitation.project_id)

    return ClaimResult(
        uid=uid,
        tenant=tenant_v,
        sub=sub_v,
        invitations=tuple(invitation.id for invitation in claimed),
        applied=tuple(applied),
        needs_approval=tuple(needs_approval),
        failed=tuple(failed),
    )


def apply_membership(
    store: IdentityStore, invitation: Invitation, *, roles: dict[str, int] | None = None
) -> str:
    """把一条**已认领**的邀请落成成员行（幂等；失败只改状态，不回滚认领）。

    Returns:
        ``applied`` / ``needs_approval`` / ``failed``（同时写回 ``membership_state``）。
    """
    from .flow import authz

    _ = roles
    state = "failed"
    detail = ""
    try:
        # D5 第二次校验：邀请人可能在这期间被降权 / 撤权 ⇒ 不静默授予
        validate_grant_ceiling(invitation.project_id, invitation.invited_by, invitation.role)
        authz.grant(
            invitation.project_id,
            invitation.uid,
            invitation.role,
            granted_by=invitation.invited_by,
        )
    except InvitationError as exc:
        state = "needs_approval" if exc.code in _APPROVAL_CODES else "failed"
        detail = f"{exc.code}: {exc.message}"
    except authz.AuthzError as exc:
        state = "needs_approval" if exc.code in _APPROVAL_CODES else "failed"
        detail = f"{exc.code}: {exc.message}"
    else:
        state = "applied"
        detail = f"role={invitation.role} project={invitation.project_id}"

    with store.transaction() as conn:
        conn.execute(
            "UPDATE identity_invitations SET membership_state = ?, updated_at = ? WHERE id = ?",
            (state, _now(), invitation.id),
        )
        _event(
            conn,
            invitation.id,
            "grant_applied" if state == "applied" else "grant_failed",
            actor=invitation.invited_by,
            detail=detail,
        )
    if state != "applied":
        logger.warning(
            "[invite][WARN] ⚠️ 授予失败 %s（%s）：%s",
            invitation.id,
            mask_email(invitation.email_norm),
            detail,
        )
    return state


def reconcile(store: IdentityStore, *, limit: int = 100) -> dict[str, Any]:
    """补偿：重试「已认领但成员未落地」的邀请（崩在中间 / 邀请人失权后补齐）。

    Returns:
        ``{"retried", "applied", "needs_approval", "failed", "invitation_ids"}``
    """
    with store.transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM identity_invitations"
            " WHERE state = 'claimed' AND membership_state IN ('pending', 'failed', 'needs_approval')"
            " ORDER BY updated_at, id LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
        todo = [_invitation_from_row(row) for row in rows]

    report: dict[str, Any] = {
        "retried": len(todo),
        "applied": 0,
        "needs_approval": 0,
        "failed": 0,
        "invitation_ids": [],
    }
    for invitation in todo:
        state = apply_membership(store, invitation)
        report[state] = int(report.get(state, 0)) + 1
        report["invitation_ids"].append(invitation.id)
    if todo:
        logger.info(
            "[invite] reconcile 重试 %d 条：applied=%d needs_approval=%d failed=%d",
            report["retried"],
            report["applied"],
            report["needs_approval"],
            report["failed"],
        )
    return report


def events_for(store: IdentityStore, invitation_id: str) -> list[dict[str, Any]]:
    """某条邀请的审计轨迹（追加表原样返回）。"""
    rows = store.connection.execute(
        "SELECT * FROM identity_invitation_events WHERE invitation_id = ? ORDER BY id",
        (str(invitation_id or ""),),
    )
    return [dict(row) for row in rows]


__all__ = [
    "CHANNEL_PREFIX",
    "CSV_OPTIONAL",
    "CSV_REQUIRED",
    "DEFAULT_TTL_DAYS",
    "EMAIL_CLAIM",
    "EVENT_NAMES",
    "INVITE_STATES",
    "MEMBERSHIP_STATES",
    "SCOPE",
    "TTL_ENV",
    "ClaimResult",
    "EmailVerificationRequired",
    "IdentityClaimConflict",
    "Invitation",
    "InvitationError",
    "apply_membership",
    "channel_for",
    "claim_invitations",
    "default_ttl_days",
    "events_for",
    "import_invitations",
    "list_invitations",
    "mask_email",
    "normalize_email",
    "parse_expires",
    "pending_for_email",
    "read_people_csv",
    "reconcile",
    "resolve_email_uid",
    "revoke",
    "validate_grant_ceiling",
]
