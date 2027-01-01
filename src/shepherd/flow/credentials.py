"""API 凭据管理（**写侧**，管理员动作；对外接口层只读）。

依据：``docs/design/api-and-state-integrity.md`` §4.1 / §4.4，
``docs/design/account-identity.md`` §五（凭据 = 一机一把、只存哈希），
表结构见 ``migrations/025_api_keys.sql`` + ``migrations/030_agent_key_owner.sql``。

为什么写侧必须单独一个模块：接口目录（``shepherd/api/``）**禁止出现写 SQL 字面量**
（设计 §3.2，CI 规则 ``grep -E "INSERT|UPDATE|DELETE" src/shepherd/api/`` 零命中）。
铸凭据天然要写库，所以它住在 ``flow/`` 这侧，由管理员/运维显式调用，
API 进程永远只读。

用法（运维侧 · Python）::

    from shepherd.flow import credentials

    conn = credentials.connect_for_write()
    token = credentials.mint_key(conn, uid="ABC...", aud="shepherd-kernel-api",
                                 label="ci-runner-1", owner_uid="human-0001")
    credentials.revoke_key(conn, token)          # 或传 key_hash
    fresh = credentials.rotate_key(conn, token)  # 铸新 + 吊销旧（同一事务里）

用法（运维侧 · CLI）::

    python -m shepherd.flow.credentials mint   --uid agent-0001 --label ci-1
    python -m shepherd.flow.credentials rotate --key shepk_xxx
    python -m shepherd.flow.credentials revoke --key shepk_xxx
    python -m shepherd.flow.credentials list   --uid agent-0001

🔴 明文只在 :func:`mint_key` / :func:`rotate_key` 的返回值里出现一次：不落库、
不写日志、不进事件。

``owner_uid`` 与 ``authz_revision`` 是**归属的投影**，不是调用方的输入（#28 P1a）：

- 主体是智能体（身份账本 ``kind='agent'``）⇒ owner 从 ``agent_ownership`` 的 active
  绑定派生，``authz_revision`` 记下签发时的**凭据纪元**
  （``agent_ownership.credential_revision``，0.9.1 · B1）；没有绑定就**拒签**
  （``OwnershipRequired`` / ``agent_not_bound``）。
- 主体是人类 / app ⇒ 沿用「登记归属」的老路径（``--owner-uid``），运行时不判它的归属。

撤销 / 换绑 / owner 手动重置会让 ``agent_ownership.credential_revision += 1``；
旧凭据带着旧纪元，下一次请求即被判 ``authz_stale``（P1b）—— 不需要在撤销时批量吊销
该 agent 的所有 key。**授权变更**（``set_grants`` / ``set_default_authorization``）
只抬 ``agent_ownership.revision``（授权 CAS 版本），不动凭据纪元 ⇒ 长期 key 继续有效，
权限集合每请求实时读取（提权立即生效、回收立即拒绝）。
"""

from __future__ import annotations

import argparse
import json
import secrets
import sqlite3
import sys
import time
from dataclasses import dataclass
from typing import Any, Sequence

from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import flute_identity

#: 明文前缀：只为肉眼可辨与日志脱敏；**不参与**校验（校验只认整串哈希）。
API_KEY_PREFIX = "shepk_"

#: 默认受众：内核只读接口。服务端用 ``SHEPHERD_API_AUDIENCE`` 覆盖，两侧必须逐字相等。
AUDIENCE_KERNEL_API = "shepherd-kernel-api"
#: 专用受众：归属绑定完成前的 bootstrap 凭据（#93a）。只允许 enrollment 路径铸造；
#: 该受众只在归属申请 / exchange 等 bootstrap 例外路径被接受（见设计文档 §3.3）。
AUDIENCE_OWNERSHIP_BOOTSTRAP = "shepherd-ownership-bootstrap"
#: enrollment bootstrap 凭据的固定 label / TTL（秒，夹在 [60, 3600]）。
ENROLLMENT_LABEL = "enrollment"
ENROLLMENT_DEFAULT_TTL_SECONDS = 900
ENROLLMENT_MIN_TTL_SECONDS = 60
ENROLLMENT_MAX_TTL_SECONDS = 3600

TABLE = "agent_keys"
STATUS_ACTIVE = "active"
STATUS_REVOKED = "revoked"

#: 归属列（030 起）。旧库靠 :func:`ensure_schema` 幂等自愈补上。
OWNER_COLUMN = "owner_uid"
#: 授权版本列（040 起，0.9.1 · B1 起语义收窄为**凭据纪元**）：签发时读到的
#: ``agent_ownership.credential_revision``（缺列 / 0 时按 ``revision`` 兜底）。
#: 运行时 gate（P1b）比对它判「这把凭据是不是签发于当前凭据纪元」。
REVISION_COLUMN = "authz_revision"


@dataclass(frozen=True)
class CredentialRecord:
    """``agent_keys`` 一行的**读投影**（读侧的唯一形状；写侧只回明文）。

    为什么要有它：``api/auth.resolve_credential`` 与 P1b 的运行时 gate 需要同一组
    事实（谁、什么受众、还活着吗、签发时归属是谁、绑定版本），各处自己 ``SELECT *``
    就会各写一份「旧库缺列怎么兜底」。这里把口径收在一处：

    - ``authz_revision``：老行（040 之前签发）**如实为 0**，不猜 —— 0 与任何真实
      绑定版本都不相等，P1b 判 ``authz_stale``，reconcile 是重新铸一把。
    - ``owner_uid``：老行（030 之前）为空串 = 未登记，不猜一个人出来。
    """

    uid: str
    key_hash: str = ""
    label: str = ""
    owner_uid: str = ""
    aud: str = ""
    status: str = ""
    authz_epoch: int = 0
    authz_revision: int = 0
    created_at_ms: int | None = None
    expires_at_ms: int | None = None
    revoked_at_ms: int | None = None

    @property
    def active(self) -> bool:
        """``status='active'`` 且没有吊销时间戳（两个条件都要，脏数据只置一个）。"""
        return self.status == STATUS_ACTIVE and self.revoked_at_ms is None


def hash_api_key(token: str) -> str:
    """明文 ⇒ ``key_hash``（**哈希定义的唯一真源**：铸与验都走这里）。"""
    import hashlib

    return hashlib.sha256(str(token or "").strip().encode("utf-8")).hexdigest()


def connect_for_write(path: str | None = None) -> sqlite3.Connection | None:
    """打开可写的 flow.db（管理动作专用）；库不存在 ⇒ ``None``（**不建库**）。"""
    conn = guard.connect_existing(path)
    if conn is None:
        return None
    return conn


def ensure_schema(conn: sqlite3.Connection | None) -> bool:
    """幂等补齐 ``agent_keys`` 的归属列与授权版本列；补了任意一列 ⇒ ``True``。

    本仓约定 ``flow.db`` 的表由运行时**幂等自愈**，不指望生产库跑 MigrationRunner
    （见 ``flow/db.py::_ensure_state_integrity_schema``）。``flow/db.py`` 里已有一份
    同样的补列，这里是写侧的兜底：老库上直接用 CLI 铸令牌也能成，不必先跑别的命令。

    只补列、**不回填**：老行没有「归属」/「签发版本」这两个事实，ADD COLUMN 的默认值
    就是如实取值（``owner_uid=''`` = 未登记；``authz_revision=0`` = 签发于本列之前，
    运行时 gate 判 ``authz_stale``，reconcile 路径是重新申请绑定 + 重新铸造）。
    """
    if conn is None:  # 只读 / 打不开：没有可补的库（不建库）
        return False
    cols = guard.table_columns(conn, TABLE)
    if not cols:
        return False
    changed = False
    if OWNER_COLUMN not in cols:
        conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN {OWNER_COLUMN} TEXT NOT NULL DEFAULT ''")
        changed = True
    if REVISION_COLUMN not in cols:
        conn.execute(
            f"ALTER TABLE {TABLE} ADD COLUMN {REVISION_COLUMN} INTEGER NOT NULL DEFAULT 0"
        )
        changed = True
    return changed


def _derive_owner(subject: str, kind: str, requested: str) -> tuple[str, int]:
    """签发时的归属与纪元：智能体从绑定**派生**，人类/app 沿用登记值。

    这条规则就是「签发 gate」：凭据上的 ``owner_uid`` 不再是「谁铸了这把钥匙」，
    而是「这个 agent 当前归谁」（``agent_ownership`` 的 active 绑定）。没有 active
    绑定 ⇒ :class:`~shepherd.identity_ownership.OwnershipRequired`（``agent_not_bound``）。

    返回值第二项是**凭据纪元**（``Ownership.effective_credential_revision``）：它不是
    ``revision`` 的同义词 —— 授权变更只抬 ``revision``，不动纪元，所以改授权不会让
    已在跑的长期 key 失效；撤销 / 换绑 / owner 重置才抬纪元（0.9.1 · B1）。

    为什么智能体不接受调用方传 ``owner_uid``：那正是 #28 要消灭的形态 ——
    签发人随手写一个 owner，归属就成了自述。传了**且与绑定不一致** ⇒ ``ValueError``
    （不静默改写，也不静默采纳）。
    """
    from shepherd import identity_ownership as ownership

    wanted = str(requested or "").strip()
    if kind != "agent":
        # 人类 / app / 身份账本里查不到的主体：**原有路径不变**（登记值照旧落库，
        # 也没有绑定版本可记 ⇒ 0）。运行时 gate 只对 kind=agent 生效。
        return wanted, 0
    binding = ownership.binding_of(subject)
    if binding is None:
        raise ownership.OwnershipRequired(subject)
    if not binding.active:
        raise ownership.OwnershipRequired(
            subject,
            f"智能体 {subject} 的归属绑定已 {binding.status}（owner={binding.owner_uid}）；"
            " 重新绑定后再铸凭据（shepherd ownership request / confirm）",
        )
    if wanted and wanted != binding.owner_uid:
        raise ValueError(
            f"智能体 {subject} 的 owner 由归属绑定派生（{binding.owner_uid}），"
            f"不接受调用方指定 {wanted}"
        )
    return binding.owner_uid, binding.effective_credential_revision


def mint_key(
    conn: sqlite3.Connection,
    uid: str,
    *,
    aud: str = AUDIENCE_KERNEL_API,
    label: str = "",
    owner_uid: str = "",
    ttl_seconds: int | None = None,
    authz_epoch: int = 0,
    now_ms: int | None = None,
) -> str:
    """铸一把凭据，返回**明文**（只此一次）。

    Args:
        conn: 可写连接（事务边界归调用方：本函数只执行两条语句，不 commit）
        uid: 凭据所属主体 —— 它才是身份来源；token 文本里**不含** uid
        aud: 受众；API 侧按 ``SHEPHERD_API_AUDIENCE`` 精确比较
        label: 机器标识（一机一把）
        owner_uid: 责任主体 —— **只有人类 / app 主体**沿用这个登记值；
            智能体（身份账本 ``kind='agent'``）一律从 active 归属绑定派生，
            传了与绑定不一致的值 ⇒ ``ValueError``（见 :func:`_derive_owner`）。
        ttl_seconds: 有效秒数；``None`` = 不过期
        authz_epoch: 签发时的授权纪元（账号侧抬高后这把自动失效 ⇒ ``token_expired``）

    Raises:
        OwnershipRequired: 主体是智能体但没有 active 归属绑定（``agent_not_bound``）。
        ValueError: uid / aud 为空，ttl 非法，或试图给智能体指定 owner。
        sqlite3.IntegrityError: 极小概率的哈希碰撞（重试即可，绝不覆盖既有行）。
    """
    subject = str(uid or "").strip()
    audience = str(aud or "").strip()
    if not subject:
        raise ValueError("uid 不能为空（凭据必须指向一个主体）")
    if not audience:
        raise ValueError("aud 不能为空（受众必须与服务端精确匹配）")
    if ttl_seconds is not None and int(ttl_seconds) <= 0:
        raise ValueError("ttl_seconds 必须为正（不要用 0 表达『不过期』，请传 None）")

    ensure_schema(conn)  # 老库：先补归属/版本列，否则下面的 INSERT 会 no such column
    from shepherd import identity_ownership as ownership

    kind, _status = ownership.subject_facts(subject, conn=conn)
    resolved_owner, revision = _derive_owner(subject, kind, owner_uid)
    token, _expires = _insert_key(
        conn,
        subject,
        aud=audience,
        label=label,
        owner_uid=resolved_owner,
        authz_epoch=authz_epoch,
        revision=revision,
        ttl_seconds=ttl_seconds,
        now_ms=now_ms,
    )
    return token


def _insert_key(
    conn: sqlite3.Connection,
    subject: str,
    *,
    aud: str,
    label: str,
    owner_uid: str,
    authz_epoch: int,
    revision: int,
    ttl_seconds: int | None,
    now_ms: int | None = None,
) -> tuple[str, int | None]:
    """写入一把凭据行，返回 ``(明文, expires_at_ms)``（**不 commit**，事务归调用方）。"""
    token = API_KEY_PREFIX + secrets.token_urlsafe(32)
    created = int(now_ms if now_ms is not None else time.time() * 1000)
    expires = None if ttl_seconds is None else created + int(ttl_seconds) * 1000
    conn.execute(
        f"INSERT INTO {TABLE} (key_hash, uid, label, {OWNER_COLUMN}, aud, status,"
        f" authz_epoch, created_at_ms, expires_at_ms, revoked_at_ms, {REVISION_COLUMN})"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)",
        (
            hash_api_key(token),
            subject,
            str(label or "").strip(),
            owner_uid,
            aud,
            STATUS_ACTIVE,
            int(authz_epoch or 0),
            created,
            expires,
            int(revision),
        ),
    )
    return token, expires


def mint_enrollment_key(
    conn: sqlite3.Connection,
    uid: str,
    *,
    ttl_seconds: int | None = None,
    now_ms: int | None = None,
) -> tuple[str, int]:
    """铸一把**绑定前 bootstrap 凭据**（#93a · 专用受众 ``shepherd-ownership-bootstrap``）。

    🔴 只允许 enrollment 路径调用：它显式写 ``label='enrollment'`` /
    ``owner_uid=''`` / ``authz_revision=0`` / ``authz_epoch=0``，**绕过**普通
    :func:`mint_key` 的归属派生（未绑定 agent 在 ``mint_key`` 上仍抛
    ``OwnershipRequired``，行为一字不改）。

    有效期：``ttl_seconds`` 缺省 900，夹在 ``[60, 3600]`` 秒。
    Returns: ``(明文, expires_at_ms)``；明文只出现这一次，不落库、不写日志。
    """
    subject = str(uid or "").strip()
    if not subject:
        raise ValueError("uid 不能为空（凭据必须指向一个主体）")
    requested = ENROLLMENT_DEFAULT_TTL_SECONDS if ttl_seconds is None else int(ttl_seconds)
    ttl = max(ENROLLMENT_MIN_TTL_SECONDS, min(requested, ENROLLMENT_MAX_TTL_SECONDS))
    ensure_schema(conn)
    token, expires = _insert_key(
        conn,
        subject,
        aud=AUDIENCE_OWNERSHIP_BOOTSTRAP,
        label=ENROLLMENT_LABEL,
        owner_uid="",
        authz_epoch=0,
        revision=0,
        ttl_seconds=ttl,
        now_ms=now_ms,
    )
    return token, int(expires or 0)


def revoke_enrollment_keys(
    conn: sqlite3.Connection,
    uid: str,
    *,
    now_ms: int | None = None,
) -> int:
    """吊销某 uid 名下未过期的 enrollment bootstrap 凭据（#93b 撤销回收）。

    归属撤销时调用：避免「撤销 → 重新绑定」后旧的 bootstrap 再次被 `POST
    /v1/auth/agent-exchange` 兑换成业务短票。只动 ``label='enrollment'`` 且
    ``aud='shepherd-ownership-bootstrap'`` 的行 —— 普通业务凭据不受影响
    （它们靠 ``authz_revision`` 的单调递增在运行时被 ``authz_stale`` 拦住）。

    Returns: 本次实际吊销的条数（不 commit；事务归调用方）。
    """
    subject = str(uid or "").strip()
    if not subject:
        return 0
    ensure_schema(conn)
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    cursor = conn.execute(
        f"UPDATE {TABLE} SET status = ?, revoked_at_ms = ?"
        f" WHERE uid = ? AND label = ? AND aud = ? AND status = ?"
        " AND revoked_at_ms IS NULL"
        " AND (expires_at_ms IS NULL OR expires_at_ms > ?)",
        (
            STATUS_REVOKED,
            now,
            subject,
            ENROLLMENT_LABEL,
            AUDIENCE_OWNERSHIP_BOOTSTRAP,
            STATUS_ACTIVE,
            now,
        ),
    )
    return int(cursor.rowcount or 0)


def revoke_agent_keys(
    conn: sqlite3.Connection,
    uid: str,
    *,
    now_ms: int | None = None,
) -> int:
    """吊销某 agent 名下**全部** active 的业务凭据（owner 重置 · lost-key reset）。

    与 :func:`revoke_enrollment_keys` 的分工：那一个只收 ``label='enrollment'`` 的
    bootstrap（归属撤销时用），本函数按 **agent 维度**收干净 —— 不区分 ``aud`` /
    ``label``（enrollment bootstrap、换票短票、其它长期 key 都在内），因为「owner
    重置」的语义就是「让我手里所有旧凭据立刻作废」（否则丢了 key 的人还留着旧票）。

    - 只动 ``status='active'`` 且未吊销的行；**排除已过期**的行（它们本来就过不去）。
    - 只置状态与时间（``revoked_at_ms``），**不删行** —— 审计要留痕。
    - 不 commit；事务归调用方（与 :func:`mint_key` 同一笔 ``BEGIN IMMEDIATE``）。
    - 现有的 :func:`rotate_key` / :func:`revoke_key` / :func:`revoke_enrollment_keys`
      行为不变：它们各自按旧凭据或按 enrollment 那一档收，不碰别的行。

    Returns: 本次实际吊销的条数（0 = 该 uid 名下没有仍有效的凭据）。
    """
    subject = str(uid or "").strip()
    if not subject:
        return 0
    ensure_schema(conn)
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    cursor = conn.execute(
        f"UPDATE {TABLE} SET status = ?, revoked_at_ms = ?"
        " WHERE uid = ? AND status = ? AND revoked_at_ms IS NULL"
        " AND (expires_at_ms IS NULL OR expires_at_ms > ?)",
        (STATUS_REVOKED, now, subject, STATUS_ACTIVE, now),
    )
    return int(cursor.rowcount or 0)


def consume_enrollment_key(
    conn: sqlite3.Connection,
    token_or_hash: str,
    *,
    now_ms: int | None = None,
) -> bool:
    """**原子消费**一把 enrollment bootstrap 凭据（#93b · exchange 单次使用）。

    条件更新：只有当它仍是 ``active`` 且未吊销、且确实是 enrollment bootstrap
    时才置吊销并返回 ``True``。并发出示同一把凭据时只有一个调用者能赢。

    不 commit；事务归调用方（与铸短路票在同一事务里）。
    """
    raw = str(token_or_hash or "").strip()
    if not raw:
        return False
    digest = (
        raw if len(raw) == 64 and all(c in "0123456789abcdef" for c in raw)
        else hash_api_key(raw)
    )
    ensure_schema(conn)
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    cursor = conn.execute(
        f"UPDATE {TABLE} SET status = ?, revoked_at_ms = ?"
        " WHERE key_hash = ? AND aud = ? AND label = ? AND status = ?"
        " AND revoked_at_ms IS NULL",
        (
            STATUS_REVOKED,
            now,
            digest,
            AUDIENCE_OWNERSHIP_BOOTSTRAP,
            ENROLLMENT_LABEL,
            STATUS_ACTIVE,
        ),
    )
    return cursor.rowcount > 0


def revoke_key(
    conn: sqlite3.Connection,
    token_or_hash: str,
    *,
    now_ms: int | None = None,
) -> bool:
    """吊销一把凭据（只置状态 + 时间，**不删行** —— 审计要留痕）。"""
    raw = str(token_or_hash or "").strip()
    if not raw:
        return False
    digest = raw if len(raw) == 64 and all(c in "0123456789abcdef" for c in raw) else hash_api_key(raw)
    cursor = conn.execute(
        f"UPDATE {TABLE} SET status = ?, revoked_at_ms = ?"
        " WHERE key_hash = ? AND revoked_at_ms IS NULL",
        (STATUS_REVOKED, int(now_ms if now_ms is not None else time.time() * 1000), digest),
    )
    return cursor.rowcount > 0


def _key_row(conn: sqlite3.Connection, token_or_hash: str) -> sqlite3.Row | None:
    """按明文或哈希取凭据行（含归属列与授权版本列；老库列缺失时**按默认值投影**）。

    🔴 为什么列是「动态投影」而不是硬写进 SELECT：本函数给**读侧**（
    ``api/auth.resolve_credential``）复用，而读侧拿到的是 ``mode=ro`` 连接 ——
    ``ensure_schema`` 的 ``ALTER TABLE`` 在只读连接上会抛 ``readonly database``。
    所以：补列尽力而为（失败不抛），缺列就用 ``''`` / ``0`` 兜底，
    与「老行如实为 0」的口径一致（不猜、不回填）。
    """
    raw = str(token_or_hash or "").strip()
    if not raw:
        return None
    digest = (
        raw if len(raw) == 64 and all(c in "0123456789abcdef" for c in raw)
        else hash_api_key(raw)
    )
    try:
        ensure_schema(conn)
    except sqlite3.Error:  # 只读连接补不了列：下面的投影已经兜住缺列
        pass
    columns = guard.table_columns(conn, TABLE)
    if not columns:
        return None
    owner_expr = OWNER_COLUMN if OWNER_COLUMN in columns else f"'' AS {OWNER_COLUMN}"
    revision_expr = (
        REVISION_COLUMN if REVISION_COLUMN in columns else f"0 AS {REVISION_COLUMN}"
    )
    return conn.execute(
        f"SELECT key_hash, uid, label, {owner_expr}, aud, status, authz_epoch,"
        f" expires_at_ms, revoked_at_ms, {revision_expr} FROM {TABLE} WHERE key_hash = ?",
        (digest,),
    ).fetchone()


def read_credential(
    conn: sqlite3.Connection | None, token_or_hash: str
) -> CredentialRecord | None:
    """凭据明文 / 哈希 ⇒ :class:`CredentialRecord`（读侧的**唯一**投影）；查不到 ⇒ ``None``。

    只读、不建库、不写库：老库上 ``ensure_schema`` 会补列（``ALTER TABLE`` 属 DDL，
    不进事务判定），但**不回填** —— 老行 ``authz_revision=0`` 是如实取值。

    🔴 本函数**不判**吊销 / 过期 / 受众：那是 ``api/auth.resolve_credential`` 的
    四级判定（P1b 会在它后面加 ``authz_revision`` 比对）。这里只给事实。
    """
    if conn is None:
        return None
    row = _key_row(conn, token_or_hash)
    if row is None:
        return None
    keys = set(row.keys())

    def number(name: str) -> int | None:
        if name not in keys or row[name] is None:
            return None
        try:
            return int(row[name])
        except (TypeError, ValueError):
            return None

    def text(name: str) -> str:
        return str(row[name] or "").strip() if name in keys else ""

    return CredentialRecord(
        uid=text("uid"),
        key_hash=text("key_hash"),
        label=text("label"),
        owner_uid=text(OWNER_COLUMN),
        aud=text("aud"),
        status=text("status"),
        authz_epoch=number("authz_epoch") or 0,
        authz_revision=number(REVISION_COLUMN) or 0,
        created_at_ms=number("created_at_ms"),
        expires_at_ms=number("expires_at_ms"),
        revoked_at_ms=number("revoked_at_ms"),
    )


def _rotate_owner(
    conn: sqlite3.Connection, uid: str, override: str | None, row: sqlite3.Row
) -> str:
    """轮换时新凭据的 ``owner_uid``：显式覆盖 > 智能体派生（空串让 mint 派生）> 继承。

    智能体**不继承**旧行的 owner：归属的真相在绑定表，轮换顺手把版本抬到当前值 ——
    「撤销 → 重新绑定 → 轮换」是唯一能拿到可用凭据的路径（不必先记住旧值）。
    """
    from shepherd import identity_ownership as ownership

    if override is not None:
        return str(override).strip()
    if ownership.is_agent(uid, conn=conn):
        return ""
    return str(row[OWNER_COLUMN] or "").strip()


def rotate_key(
    conn: sqlite3.Connection,
    token_or_hash: str,
    *,
    label: str | None = None,
    aud: str | None = None,
    owner_uid: str | None = None,
    ttl_seconds: int | None = None,
    now_ms: int | None = None,
) -> str:
    """**轮换 = 铸新 + 吊销旧**，返回新明文（只此一次）。

    继承规则（默认值都来自旧凭据行，显式参数才覆盖）：

    - ``uid`` / ``authz_epoch`` / ``aud`` 一律继承（换人就该重新铸，不是轮换）；
    - ``owner_uid`` 继承（未登记归属的旧令牌轮换后仍然是「未登记」，**不猜**）；
      智能体不继承 —— 轮换即重新派生当前绑定（顺手把 ``authz_revision`` 抬到当前
      **凭据纪元**，所以「撤销 → 重新绑定 → 轮换」就能拿到一把可用凭据）；绑定已撤销 ⇒ 拒签。
    - ``label`` 继承，可覆盖（换机器时用 ``label`` 区分，便于定点吊销）；
    - **有效期继承剩余时长**：旧令牌有 ``expires_at_ms`` 而没显式给 ``ttl_seconds``
      ⇒ 新令牌不因轮换而变长（轮换不能悄悄续命）；旧令牌已过期 ⇒ ``ValueError``
      （过期了就没有「剩余时长」可继承，请重新铸一把）。旧令牌不过期 ⇒ 新令牌也不过期。

    🔴 两条写语句在调用方的事务里，**先铸后吊销**：吊销失败时调用方 rollback，
    不会出现「旧的没了、新的也没建成」。旧行已吊销/不存在 ⇒ ``ValueError``。

    Raises:
        ValueError: 凭据不存在、已吊销、已过期，或继承参数非法。
    """
    row = _key_row(conn, token_or_hash)
    if row is None:
        raise ValueError("凭据不存在（明文与 key_hash 都查不到）")
    old_status = str(row["status"] or "")
    if old_status != STATUS_ACTIVE or row["revoked_at_ms"] is not None:
        raise ValueError(f"凭据已吊销（status={old_status or '-'}），不能轮换")

    now = int(now_ms if now_ms is not None else time.time() * 1000)
    old_expires = row["expires_at_ms"]
    effective_ttl = ttl_seconds
    if effective_ttl is None and old_expires is not None:
        remaining = int(old_expires) - now
        if remaining <= 0:
            raise ValueError("旧凭据已过期，没有可继承的有效期：请 mint 一把新的")
        effective_ttl = max(1, remaining // 1000)

    new_token = mint_key(
        conn,
        str(row["uid"]),
        aud=str(row["aud"]) if aud is None else aud,
        label=str(row["label"] or "") if label is None else label,
        owner_uid=_rotate_owner(conn, str(row["uid"]), owner_uid, row),
        ttl_seconds=effective_ttl,
        authz_epoch=int(row["authz_epoch"] or 0),
        now_ms=now,
    )
    revoked = revoke_key(conn, str(row["key_hash"]), now_ms=now)
    if not revoked:  # 事务里理论上不会发生；真发生了就别让调用方以为轮换成功
        raise ValueError("旧凭据吊销失败（并发已吊销？），已回滚新凭据的期望由调用方决定")
    return new_token


def owner_uid_for(conn: sqlite3.Connection | None, uid: str) -> str:
    """某主体的**登记归属**（``agent_keys.owner_uid``）；查不到 ⇒ 空串。

    语义与 ``accounts.owner_uid`` 相同，是生产 ``flow.db`` 里**唯一**可用的归属载体
    （账号表在牧笛侧，内核库里没有）。取该 uid 最新一条 active 且归属非空的凭据行：
    同一主体多把令牌时，以最近一次登记为准。

    🔴 空串就是「不可得」，不给默认值 —— 调用方必须自己 fail closed（``owner_unknown``）。
    """
    target = str(uid or "").strip()
    if not conn or not target:
        return ""
    if OWNER_COLUMN not in guard.table_columns(conn, TABLE):
        return ""
    try:
        row = conn.execute(
            f"SELECT {OWNER_COLUMN} FROM {TABLE}"
            f" WHERE uid = ? AND status = ? AND {OWNER_COLUMN} != ''"
            " ORDER BY created_at_ms DESC LIMIT 1",
            (target, STATUS_ACTIVE),
        ).fetchone()
    except sqlite3.Error:  # 脏表不打断判定，按「查不到」处理
        return ""
    return str(row[0] or "").strip() if row is not None else ""


def list_keys(conn: sqlite3.Connection, uid: str = "") -> list[dict[str, Any]]:
    """列凭据元数据（**没有**明文，也没有哈希 —— 哈希不是给人看的）。"""
    ensure_schema(conn)
    sql = (
        f"SELECT uid, label, {OWNER_COLUMN}, aud, status, authz_epoch, created_at_ms,"
        f" expires_at_ms, revoked_at_ms, {REVISION_COLUMN} FROM {TABLE}"
    )
    params: tuple[Any, ...] = ()
    if uid:
        sql += " WHERE uid = ?"
        params = (str(uid).strip(),)
    sql += " ORDER BY created_at_ms, uid"
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


# ══════════════════════════════════════════════════════════════════════════
# CLI（运维侧）—— 明文只打到 stdout 一次；`list` 不打印哈希
# ══════════════════════════════════════════════════════════════════════════


PORTAL_DEFAULT_TTL_SECONDS = 900
PORTAL_MAX_TTL_SECONDS = 3600


def mint_for_portal(
    uid: str,
    *,
    ttl_seconds: int = PORTAL_DEFAULT_TTL_SECONDS,
    label: str = "portal",
    aud: str = AUDIENCE_KERNEL_API,
) -> tuple[str, int]:
    """可信门户为**已存在**的主体换一把短票据（不建身份、不铸号）。

    身份是否存在由调用方先验（API 层只读身份账本）；这里只负责铸凭据，
    并把有效期夹在 ``[60, PORTAL_MAX_TTL_SECONDS]``。

    ``owner_uid``（#162）：**已登记则沿用，未登记则自承担** ——
    ``owner_uid_for(conn, uid) or uid``。门户换票的人类缺省就是自己负责
    （否则验收一律 ``403 owner_unknown``，新装实例开箱不可用）；但运营
    手工登记过的非空归属（例如组织代管）不会被每次登录悄悄覆盖。
    这条规则只在门户路径显式给值，``mint_key`` / ``_derive_owner`` 对
    人类「不猜、空就是空」的签发纪律不变。
    """
    ttl = max(60, min(int(ttl_seconds or PORTAL_DEFAULT_TTL_SECONDS), PORTAL_MAX_TTL_SECONDS))
    conn = connect_for_write()
    if conn is None:
        raise RuntimeError("flow_db_unavailable")
    try:
        owner_uid = owner_uid_for(conn, uid) or str(uid or "").strip()
        token = mint_key(
            conn, uid, aud=aud, label=label, owner_uid=owner_uid, ttl_seconds=ttl
        )
        conn.commit()
        return token, ttl
    finally:
        conn.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m shepherd.flow.credentials",
        description="Shepherd API 凭据运维（mint / rotate / revoke / list）",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--db", default="", help="flow.db 路径（默认走 SHEPHERD_HOME / paths 解析）"
    )

    mint = sub.add_parser("mint", parents=[common], help="铸一把凭据（明文只输出一次）")
    mint.add_argument("--uid", required=True, help="凭据所属主体（身份唯一来源）")
    mint.add_argument(
        "--owner-uid", default="",
        help="责任主体：仅人类 / app 主体生效；智能体（kind=agent）的 owner 由归属绑定派生，"
             "无需也不应指定（与绑定不一致 ⇒ 拒签）",
    )
    mint.add_argument("--aud", default=AUDIENCE_KERNEL_API, help="受众，须与服务端逐字相等")
    mint.add_argument("--label", default="", help="机器标识（一机一把）")
    mint.add_argument("--ttl-seconds", type=int, default=None, help="有效秒数；不给 = 不过期")
    mint.add_argument("--verify-flute", action="store_true",
                      help="铸造前额外核对牧笛账本（**可选**：内核身份是权威，牧笛不可用不该挡住发凭据）")
    mint.add_argument("--flute-db", default="", help="牧笛账本路径（配合 --verify-flute）")

    rotate = sub.add_parser("rotate", parents=[common], help="轮换：铸新 + 吊销旧（事务内）")
    rotate.add_argument("--key", required=True, help="旧明文或 key_hash")
    rotate.add_argument("--label", default=None, help="新机器标识（默认继承）")
    rotate.add_argument("--owner-uid", default=None, help="责任主体（默认继承旧值）")
    rotate.add_argument("--aud", default=None, help="受众（默认继承）")
    rotate.add_argument("--ttl-seconds", type=int, default=None, help="新有效期秒数（默认继承剩余时长）")

    bind = sub.add_parser("bind-flute", parents=[common],
                          help="一次性映射：牧笛 uid → 内核 uid（内核身份是权威）")
    bind.add_argument("--uid", required=True, help="内核 uid（identities 里已存在）")
    bind.add_argument("--flute-uid", required=True, help="该智能体在牧笛的 uid")
    bind.add_argument("--claim", default="default", help="映射作用域（默认 default）")
    bind.add_argument("--flute-db", default="", help="牧笛账本路径（默认 ~/.shepherd-flute/data/flute.db）")
    bind.add_argument("--skip-flute-check", action="store_true",
                      help="牧笛此刻不可达时仍建映射（事后用 sync-flute 对账）")

    sync = sub.add_parser("sync-flute", parents=[common], help="对账：牧笛停用 ⇒ 解绑 + 吊销凭据")
    sync.add_argument("--flute-db", default="", help="牧笛账本路径（默认 ~/.shepherd-flute/data/flute.db）")
    sync.add_argument("--dry-run", action="store_true", help="只报告，不写库")

    revoke = sub.add_parser("revoke", parents=[common], help="吊销（置 revoked，不删行）")
    revoke.add_argument("--key", required=True, help="明文或 key_hash")

    listing = sub.add_parser("list", parents=[common], help="列凭据元数据（无明文、无哈希）")
    listing.add_argument("--uid", default="", help="只看某个主体")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 入口：成功 0；「没找到 / 不能轮换」1；环境不对（库打不开）2。"""
    args = build_parser().parse_args(argv)
    from shepherd import identity_ownership as ownership

    conn = connect_for_write(args.db or None)
    if conn is None:
        print(
            f"flow.db 不存在或打不开：{args.db or guard.flow_db_path() or '-'}（本命令绝不建库）",
            file=sys.stderr,
        )
        return 2
    try:
        ensure_schema(conn)
        if args.action == "mint":
            owner_uid = args.owner_uid
            label = args.label
            if getattr(args, "verify_flute", False):
                account = flute_identity.require_usable(args.uid, args.flute_db)
                if not owner_uid and account.owner_uid:
                    owner_uid = account.owner_uid
            token = mint_key(
                conn,
                args.uid,
                aud=args.aud,
                label=label,
                owner_uid=owner_uid,
                ttl_seconds=args.ttl_seconds,
            )
            conn.commit()
            print(token)
            return 0
        if args.action == "rotate":
            token = rotate_key(
                conn,
                args.key,
                label=args.label,
                aud=args.aud,
                owner_uid=args.owner_uid,
                ttl_seconds=args.ttl_seconds,
            )
            conn.commit()
            print(token)
            return 0
        if args.action == "revoke":
            revoked = revoke_key(conn, args.key)
            conn.commit()
            print("revoked" if revoked else "not_found")
            return 0 if revoked else 1
        if args.action == "bind-flute":
            if not getattr(args, "skip_flute_check", False):
                flute_identity.require_usable(args.flute_uid, args.flute_db)
            from shepherd.identity_store import IdentityStore, get_identity_db_path

            store = IdentityStore(get_identity_db_path())
            binding = store.bind("flute", args.claim, args.flute_uid, args.uid,
                                 label="one-time mapping", created_by="credentials")
            conn.commit()
            print(json.dumps({"uid": binding.uid, "external_id": binding.external_id,
                              "claim": binding.claim, "channel": binding.channel},
                             ensure_ascii=False, sort_keys=True))
            return 0
        if args.action == "sync-flute":
            from shepherd.identity_store import get_identity_db_path

            dry = bool(getattr(args, "dry_run", False))
            report = flute_identity.sync_bindings(
                conn, get_identity_db_path(), args.flute_db, apply=not dry
            )
            conn.commit() if not dry else conn.rollback()
            print(json.dumps(report, ensure_ascii=False, sort_keys=True))
            return 0
        if args.action == "list":
            rows = list_keys(conn, args.uid)
            print(json.dumps(rows, ensure_ascii=False, sort_keys=True))
            return 0
        return 2  # pragma: no cover - argparse 已挡住未知动作
    except (ValueError, sqlite3.Error, ownership.OwnershipError) as exc:
        conn.rollback()
        print(f"{args.action} 失败：{exc}", file=sys.stderr)
        return 1
    finally:
        guard.close_quietly(conn)


if __name__ == "__main__":  # pragma: no cover - CLI 直跑
    raise SystemExit(main())


__all__ = [
    "API_KEY_PREFIX",
    "AUDIENCE_KERNEL_API",
    "AUDIENCE_OWNERSHIP_BOOTSTRAP",
    "ENROLLMENT_DEFAULT_TTL_SECONDS",
    "ENROLLMENT_LABEL",
    "ENROLLMENT_MAX_TTL_SECONDS",
    "ENROLLMENT_MIN_TTL_SECONDS",
    "OWNER_COLUMN",
    "REVISION_COLUMN",
    "STATUS_ACTIVE",
    "STATUS_REVOKED",
    "TABLE",
    "CredentialRecord",
    "build_parser",
    "connect_for_write",
    "consume_enrollment_key",
    "ensure_schema",
    "hash_api_key",
    "list_keys",
    "main",
    "mint_enrollment_key",
    "mint_key",
    "owner_uid_for",
    "read_credential",
    "revoke_agent_keys",
    "revoke_enrollment_keys",
    "revoke_key",
    "rotate_key",
]
