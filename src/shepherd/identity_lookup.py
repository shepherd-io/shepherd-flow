"""外部身份只读解析 · External identity lookup — ``(issuer, tenant, sub)`` → uid。

真源：``docs/design/access-and-membership.md`` §三（身份只读）/ §三.1（外部身份解析）
/ ``docs/design/identity-federation.md`` §零（账本只有一个 owner）

为什么要有这一层 · Why
----------------------
门户拿着外部身份提供方给的 ``(issuer, tenant, sub)``，要知道「这个人在内核里开通了没有」。
答案只能来自**内核身份账本**（``identity.db`` 的 ``identities`` + ``account_bindings``）——
门户的会话缓存会过期，牧笛侧的绑定只是同一份映射的**只读投影**（见 identity-federation
§零：内核铸的身份是唯一权威）。所以解析落在这里，且**只读**：入口侧写绑定，查询侧只读绑定。

键空间与写入方同口径 · Key space
--------------------------------
外部身份的绑定行由各入口自己写（嵌入窗写 ``channel='workbench:<tenant>'`` /
``claim='user_id'`` / ``scope='tenant'``）。本模块读的是**同一套键**：

    channel = "<issuer>:<tenant>"      claim 不限定      external_id = sub

``claim`` 刻意不限定：同一 ``external_id`` 挂在两个 claim 下、指向**不同** uid
⇒ 这是歧义（不是「第一个匹配」），必须明确拒绝。

纪律 · Discipline
-----------------
- **纯读**：不建号、不写绑定、不写 ``identity_unresolved``、不碰会话。连接优先
  ``mode=ro``（文件系统层就写不动）；只有 WAL 副文件缺失（``-shm`` 建不出来）时
  才回退 ``mode=rw`` + ``PRAGMA query_only=ON``，与 :mod:`shepherd.api.db` 同一现实边界。
- **未开通 ≠ 读不到**：账本里没有这个映射 ⇒ ``status='never_provisioned'``（200 的正常结果）；
  账本不存在 / 表缺失 / 打不开 ⇒ :class:`LedgerUnavailable`（503）。把「读不了」说成
  「没开通」会让门户把一个**基础设施故障**当成「这个人不该有账号」——那是最坏的降级方向。
- **不猜**：未知 issuer / 租户不匹配 / 已停用 / 非人类 / 歧义绑定一律显式拒绝，
  不按显示名、昵称、手机号模糊匹配，也不回落到「第一个匹配」。
- **sub 不进日志**：日志只出现 issuer / tenant 与 sub 的哈希前 8 位（sub 可能是邮箱、手机号）。

Design: docs/design/access-and-membership.md
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from typing import Any

from .identity_store import get_identity_db_path

logger = logging.getLogger(__name__)

#: 登记表环境变量（JSON 对象：``{"<issuer>": ["<tenant>", ...]}``）·
#: Issuer registry. ``{"issuer": {"tenants": [...]}}`` 的写法同样接受。
ISSUERS_ENV = "SHEPHERD_IDENTITY_ISSUERS"
#: 能承担身份的最小稳定范围（``app`` / ``local`` 只能承担路由）·
#: 与 ``unified-uid.md`` §二 同口径：tenant / global 才能承担身份。
IDENTITY_SCOPES = ("tenant", "global")
#: issuer / tenant 的形状：登记名（**不是 URL**），必须是 slug ——
#: 分隔符 ``:`` 只会有一个，渠道名才不会被 issuer 里的冒号切坏。
_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
#: ``sub`` 的长度上限（与绑定表字段上限一致）· Length guard for ``sub``.
MAX_SUB_CHARS = 512
#: 一条查询最多接受多少条活绑定（防病态数据把响应撑大）· Row cap.
MAX_BINDING_ROWS = 32


class ExternalIdentityError(RuntimeError):
    """解析失败基类 —— 子类各自对应一个**明确**的拒绝理由（不合并成一句话）。"""


class InvalidExternalKey(ExternalIdentityError):
    """入参形状不合格 ⇒ 400。

    ``field`` / ``reason`` 是**稳定 token**（进 ``details``）：``issuer_empty`` /
    ``tenant_shape`` / ``sub_too_long`` …… 客户端的下一步就是改那个参数。
    """

    def __init__(self, field: str, reason: str) -> None:
        super().__init__(f"{field} {reason}")
        self.field = field
        self.reason = reason


class UnknownIssuer(ExternalIdentityError):
    """issuer 没有登记 ⇒ 403（不是「未开通」：连这个提供方都不认）。"""


class TenantNotAllowed(ExternalIdentityError):
    """issuer 已登记，但这个租户不在它的登记表里 ⇒ 403（跨租户不许探测）。"""


class IdentityDisabled(ExternalIdentityError):
    """映射指向的身份已停用 ⇒ 403（停用不回收，uid 永不复用）。"""


class NotHuman(ExternalIdentityError):
    """映射指向的不是人类（智能体 / 应用）⇒ 403：本接口只答「人类是谁」。"""


class AmbiguousBinding(ExternalIdentityError):
    """同一 ``external_id`` 在多个 claim 下指向不同 uid ⇒ 409（不选「第一个」）。"""


class DanglingBinding(ExternalIdentityError):
    """映射指向账本里不存在的 uid ⇒ 409（数据损坏：绑定表外键本该挡住它）。"""


class LedgerUnavailable(ExternalIdentityError):
    """账本本身读不动 / 没建表 ⇒ 503（**不是**未开通）。"""


@dataclass(frozen=True)
class ExternalKey:
    """一条归一化后的外部身份三键。"""

    issuer: str
    tenant: str
    sub: str

    @property
    def channel(self) -> str:
        """绑定表里的渠道名（与写入方同口径）· Channel name in ``account_bindings``."""
        return f"{self.issuer}:{self.tenant}"


@dataclass(frozen=True)
class ExternalIdentityLookup:
    """一次解析的结果（未开通时 ``uid`` 为空串、状态为 ``never_provisioned``）."""

    key: ExternalKey
    uid: str = ""
    kind: str = ""
    handle: str = ""
    display_name: str = ""
    status: str = "never_provisioned"

    @property
    def found(self) -> bool:
        return bool(self.uid)

    def to_payload(self) -> dict[str, Any]:
        """对外的**最小必要**投影（不含 claim / scope / 绑定值之外的任何东西）."""
        payload: dict[str, Any] = {
            "issuer": self.key.issuer,
            "tenant": self.key.tenant,
            "exists": self.found,
            "status": self.status,
        }
        if self.found:
            payload.update(
                {
                    "uid": self.uid,
                    "kind": self.kind,
                    "handle": self.handle,
                    "display_name": self.display_name,
                }
            )
        else:
            payload["uid"] = None
        return payload


# ── 登记表 · Issuer registry ──────────────────────────────────────────


def _as_tenants(value: Any) -> tuple[str, ...]:
    """登记表里一个 issuer 的取值 ⇒ 租户序列（``[]`` / ``{"tenants": [...]}``）."""
    if isinstance(value, dict):
        value = value.get("tenants")
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return ()
    seen: dict[str, None] = {}
    for item in value:
        tenant = str(item or "").strip().lower()
        if tenant and _NAME_PATTERN.match(tenant):
            seen.setdefault(tenant, None)
    return tuple(seen)


def registered_issuers() -> dict[str, tuple[str, ...]]:
    """当前生效的登记表（每次调用重算：改环境变量即生效，测试可注入）.

    ``SHEPHERD_IDENTITY_ISSUERS`` 缺失 / 坏 JSON / 顶层不是对象 ⇒ **空表**，
    即「一个 issuer 都不认」（fail closed）。这不是静默降级：空表的后果是
    ``unknown_issuer`` 明确拒绝，而不是放行。
    """
    raw = os.environ.get(ISSUERS_ENV, "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning("[identity][WARN] ⚠️ %s 不是合法 JSON（按空表处理）：%s", ISSUERS_ENV, exc)
        return {}
    if not isinstance(data, dict):
        logger.warning(
            "[identity][WARN] ⚠️ %s 必须是 JSON 对象（收到 %s）", ISSUERS_ENV, type(data).__name__
        )
        return {}
    out: dict[str, tuple[str, ...]] = {}
    for raw_issuer, raw_tenants in data.items():
        issuer = str(raw_issuer or "").strip().lower()
        if not issuer:
            continue
        if not _NAME_PATTERN.match(issuer):
            logger.warning("[identity][WARN] ⚠️ 忽略不合法的 issuer 登记名：%r", raw_issuer)
            continue
        out[issuer] = _as_tenants(raw_tenants)
    return out


def _sub_fingerprint(sub: str) -> str:
    """sub 的短指纹（日志用）· Short hash of ``sub`` for logs."""
    return hashlib.sha256(sub.encode("utf-8")).hexdigest()[:8]


def normalize_key(issuer: str, tenant: str, sub: str) -> ExternalKey:
    """归一化并校验三键：issuer / tenant 小写 slug，``sub`` 原样（不折大小写）.

    Raises:
        InvalidExternalKey: 任一为空 / issuer·tenant 不是 slug / sub 超长。
    """
    issuer_value = str(issuer or "").strip().lower()
    tenant_value = str(tenant or "").strip().lower()
    sub_value = str(sub or "").strip()
    if not issuer_value:
        raise InvalidExternalKey("issuer", "empty")
    if not _NAME_PATTERN.match(issuer_value):
        raise InvalidExternalKey("issuer", "shape")
    if not tenant_value:
        raise InvalidExternalKey("tenant", "empty")
    if not _NAME_PATTERN.match(tenant_value):
        raise InvalidExternalKey("tenant", "shape")
    if not sub_value:
        raise InvalidExternalKey("sub", "empty")
    if len(sub_value) > MAX_SUB_CHARS:
        raise InvalidExternalKey("sub", "too_long")
    return ExternalKey(issuer=issuer_value, tenant=tenant_value, sub=sub_value)


# ── 只读连接 · Read-only connection ──────────────────────────────────


def _connect_readonly(path: str) -> sqlite3.Connection | None:
    """以**只读**方式打开已存在的身份库；打不开 ⇒ ``None``（绝不建库）.

    优先 ``mode=ro``（进程在文件系统层就写不动）。WAL 库没有 ``-wal`` / ``-shm``
    副文件时只读打开会失败 —— 这时才回退 ``mode=rw`` + ``PRAGMA query_only=ON``
    （SQL 层仍不能写；与 :func:`shepherd.api.db.connect_readonly` 同一现实边界）。
    """
    if not path or not os.path.isfile(path):
        return None
    for mode in ("ro", "rw"):
        try:
            conn = sqlite3.connect(f"file:{path}?mode={mode}", uri=True, timeout=5.0)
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


# ── 解析 · Resolve ───────────────────────────────────────────────────


def _live_bindings(conn: sqlite3.Connection, key: ExternalKey) -> list[sqlite3.Row]:
    """取 ``(channel, external_id=sub)`` 的**活**绑定行（解绑 = 未开通，不泄露前任）.

    Raises:
        LedgerUnavailable: 表缺失 / 查询失败（账本形状不对，不是「没人开通」）。
    """
    try:
        rows = conn.execute(
            "SELECT claim, uid, scope FROM account_bindings"
            " WHERE channel = ? AND external_id = ?"
            "   AND (revoked_at IS NULL OR revoked_at = '')"
            " LIMIT ?",
            (key.channel, key.sub, MAX_BINDING_ROWS),
        ).fetchall()
    except sqlite3.Error as exc:
        raise LedgerUnavailable(f"account_bindings 读不动：{type(exc).__name__}") from exc
    return list(rows)


def _load_identity(conn: sqlite3.Connection, uid: str) -> sqlite3.Row | None:
    """按 uid 取身份行；表缺失 / 读失败 ⇒ :class:`LedgerUnavailable`."""
    try:
        return conn.execute(
            "SELECT uid, kind, handle, display_name, status FROM identities WHERE uid = ?",
            (uid,),
        ).fetchone()
    except sqlite3.Error as exc:
        raise LedgerUnavailable(f"identities 读不动：{type(exc).__name__}") from exc


def _resolve_with(conn: sqlite3.Connection, key: ExternalKey) -> ExternalIdentityLookup:
    """在一条只读连接上完成解析（登记表校验由调用方负责）."""
    eligible = [row for row in _live_bindings(conn, key) if str(row["scope"] or "") in IDENTITY_SCOPES]
    if not eligible:
        # 没有活绑定，或者只有 app / local 级绑定（那两级只能承担路由，不能承担身份）
        return ExternalIdentityLookup(key=key)

    uids = {str(row["uid"] or "") for row in eligible}
    if len(uids) > 1:
        # 同一外部标识在多个 claim 下指向不同 uid：这是歧义，不选「第一个匹配」
        raise AmbiguousBinding(f"{len(uids)} 个 uid 同时认领同一个外部标识")
    uid = next(iter(uids))

    row = _load_identity(conn, uid)
    if row is None:
        raise DanglingBinding("绑定指向的 uid 不在身份账本里")
    kind = str(row["kind"] or "").strip().lower()
    status = str(row["status"] or "").strip().lower()
    if kind != "human":
        raise NotHuman(f"uid 的 kind={kind or '-'}，本接口只解析人类")
    if status != "active":
        raise IdentityDisabled(f"uid 的 status={status or '-'}")
    return ExternalIdentityLookup(
        key=key,
        uid=uid,
        kind=kind,
        handle=str(row["handle"] or ""),
        display_name=str(row["display_name"] or ""),
        status=status,
    )


def resolve_external_identity(
    issuer: str,
    tenant: str,
    sub: str,
    *,
    db_path: str | None = None,
    issuers: dict[str, tuple[str, ...]] | None = None,
) -> ExternalIdentityLookup:
    """``(issuer, tenant, sub)`` → 已开通的内核 uid；**纯读**，零副作用.

    Args:
        issuer: 登记名（``SHEPHERD_IDENTITY_ISSUERS`` 的键）。
        tenant: 该 issuer 下已登记的租户。
        sub: 外部主体标识（原样匹配，不折大小写）。
        db_path: 身份库路径（缺省 ``SHEPHERD_IDENTITY_DB`` / data dir）。
        issuers: 登记表（缺省每次重读环境变量；测试可注入）。

    Returns:
        :class:`ExternalIdentityLookup`；``found=False`` 即 ``never_provisioned``。

    Raises:
        InvalidExternalKey: 入参形状不合格。
        UnknownIssuer: issuer 未登记。
        TenantNotAllowed: 租户不在该 issuer 的登记表里。
        IdentityDisabled / NotHuman: 映射指向的主体不能用。
        AmbiguousBinding / DanglingBinding: 绑定数据本身有歧义 / 损坏。
        LedgerUnavailable: 账本读不动 / 没建表。
    """
    key = normalize_key(issuer, tenant, sub)
    registry = registered_issuers() if issuers is None else issuers
    allowed = registry.get(key.issuer)
    if allowed is None:
        raise UnknownIssuer("issuer 未登记")
    if key.tenant not in allowed:
        raise TenantNotAllowed("租户不在该 issuer 的登记表里")

    conn = _connect_readonly(db_path or get_identity_db_path())
    if conn is None:
        raise LedgerUnavailable("身份账本不存在或打不开")
    try:
        result = _resolve_with(conn, key)
    finally:
        conn.close()

    if not result.found:
        logger.debug(
            "[identity] 外部身份未开通 issuer=%s tenant=%s sub=%s",
            key.issuer,
            key.tenant,
            _sub_fingerprint(key.sub),
        )
    return result


def issuer_hint() -> str:
    """运维提示：当前登记了哪些 issuer（不含 sub / 绑定数据）· Registered issuers."""
    registry = registered_issuers()
    if not registry:
        return f"未登记任何 issuer（{ISSUERS_ENV} 为空）"
    return "已登记 issuer：" + ", ".join(f"{name}({len(tenants)} 租户)" for name, tenants in registry.items())


__all__ = [
    "IDENTITY_SCOPES",
    "ISSUERS_ENV",
    "MAX_SUB_CHARS",
    "AmbiguousBinding",
    "DanglingBinding",
    "ExternalIdentityError",
    "ExternalIdentityLookup",
    "ExternalKey",
    "IdentityDisabled",
    "InvalidExternalKey",
    "LedgerUnavailable",
    "NotHuman",
    "TenantNotAllowed",
    "UnknownIssuer",
    "issuer_hint",
    "normalize_key",
    "registered_issuers",
    "resolve_external_identity",
]
