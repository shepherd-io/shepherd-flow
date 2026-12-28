"""审批作用域授权存储（0.8.0 · #213 · M2）· Approval grant store.

设计 · Design: docs/design/approval-scope.md §6 / §7.

两张表三种作用域，落点各不相同 · Where each scope lives:

- ``once``    —— 不落任何表（一次调用用完即弃，今天的行为）。
- ``session`` —— **进程内**内存表 ``_SESSION_GRANTS``（``(profile, session_id) →
  {pattern_key: Grant}``）；换会话 / 会话重置 / 网关重启 ⇒ 自然 miss（§3.2）。
- ``always``  —— ``flow.db::approval_grants`` 一行（``(profile_id, pattern_key)``
  唯一索引 + 30 天 TTL + 可撤销）；**不跨 profile**（§3.3 / §6.1）。

纪律 · Discipline:
- 键里没有命令正文（I7）：``pattern_key`` 由 ``approval/pattern.py`` 派生。
- 行只改不删（过期 / 撤销靠列；``prune`` 是显式清理）。
- 内存表有界：每 ``(profile, session)`` 至多 64 个 pattern、会话数至多 128
  （超了按最久未用逐出）；``threading.Lock`` 保护。
- **不写任何审计行**：复用 / 授予 / 撤销的 ``self_guard_events`` 由调用方
  （``security/self_guard.py`` / 引擎 ``resolve`` / CLI）落 —— 本模块只管存储。
"""

from __future__ import annotations

import os
import sqlite3
import threading
import uuid
from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Optional

__all__ = [
    "APPROVAL_GRANT_TTL_DAYS",
    "DEFAULT_PRUNE_DAYS",
    "SESSION_GRANTS_MAX_PATTERNS",
    "SESSION_GRANTS_MAX_SESSIONS",
    "SCOPE_ALWAYS",
    "SCOPE_ONCE",
    "SCOPE_SESSION",
    "SCOPES",
    "Grant",
    "add_always",
    "clear_session_grants",
    "ensure_schema",
    "forget_session",
    "grant_usage_by_scope",
    "list_active",
    "list_by_use_count",
    "lookup",
    "prune",
    "revoke",
    "session_add",
    "session_grant_count",
    "session_lookup",
    "touch_session",
]

# ── 常量 · Constants ────────────────────────────────────────────────────────

#: ``always`` 授权的寿命（常量，**不设配置键** · 设计 §3.1 / §7.3）。
APPROVAL_GRANT_TTL_DAYS = 30

#: ``prune`` 的默认阈值（只删 ``expires_at`` 早于 N 天前的行）。
DEFAULT_PRUNE_DAYS = 90

#: 作用域闭集（与 ``approval/engine.py::VALID_SCOPES`` 同一份口径）。
SCOPE_ONCE = "once"
SCOPE_SESSION = "session"
SCOPE_ALWAYS = "always"
SCOPES = (SCOPE_ONCE, SCOPE_SESSION, SCOPE_ALWAYS)

#: 进程内 session 表上限（§6.3：内存有界）。
SESSION_GRANTS_MAX_PATTERNS = 64
SESSION_GRANTS_MAX_SESSIONS = 128

#: 时间戳格式（与 SQLite ``datetime('now','localtime')`` 同形，字符串可直接比大小）。
_TS_FMT = "%Y-%m-%d %H:%M:%S"

#: 新表 DDL（幂等）· The ``approval_grants`` table + unique index.
#: 🔴 与 ``migrations/072_approval_grants.sql`` 逐列一致（改一处要改两处）。
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS approval_grants (
    grant_id           TEXT PRIMARY KEY,
    profile_id         TEXT NOT NULL,
    pattern_key        TEXT NOT NULL,
    pattern_label      TEXT NOT NULL DEFAULT '',
    category           TEXT NOT NULL DEFAULT '',
    verb               TEXT NOT NULL DEFAULT '',
    form               TEXT NOT NULL DEFAULT '',
    target             TEXT NOT NULL DEFAULT '',
    evidence           TEXT NOT NULL DEFAULT '',
    source_approval_id TEXT NOT NULL DEFAULT '',
    granted_by         TEXT NOT NULL DEFAULT '',
    granted_by_name    TEXT NOT NULL DEFAULT '',
    granted_by_uid     TEXT NOT NULL DEFAULT '',
    granted_at         TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    expires_at         TEXT NOT NULL DEFAULT '',
    revoked_at         TEXT NOT NULL DEFAULT '',
    revoked_by         TEXT NOT NULL DEFAULT '',
    revoke_reason      TEXT NOT NULL DEFAULT '',
    use_count          INTEGER NOT NULL DEFAULT 0,
    last_used_at       TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_approval_grants_key
    ON approval_grants(profile_id, pattern_key);
"""


# ── 数据对象 · Data object ──────────────────────────────────────────────────


@dataclass(frozen=True)
class Grant:
    """一条授权（``always`` 来自 ``flow.db``；``session`` 来自进程内表）.

    ``scope`` / ``session_id`` 不是列：``scope`` 标明这一条从哪张表读出来
    （``always`` / ``session``），``session_id`` 只在 session grant 上有值。
    ``grant_id`` 是审计引用（``decided_by='grant:<grant_id>'``）—— ``always`` 用
    ``agr-<8 hex>``，进程内 session grant 用 ``ags-<8 hex>``（CLI 撤不了）。
    """

    grant_id: str
    profile_id: str
    pattern_key: str
    pattern_label: str = ""
    category: str = ""
    verb: str = ""
    form: str = ""
    target: str = ""
    evidence: str = ""
    source_approval_id: str = ""
    granted_by: str = ""
    granted_by_name: str = ""
    granted_by_uid: str = ""
    granted_at: str = ""
    expires_at: str = ""
    revoked_at: str = ""
    revoked_by: str = ""
    revoke_reason: str = ""
    use_count: int = 0
    last_used_at: str = ""
    # 非列字段（读侧上下文）· Non-column context fields.
    scope: str = SCOPE_ALWAYS
    session_id: str = ""

    def is_session(self) -> bool:
        return self.scope == SCOPE_SESSION


# ── 时间助手 · Time helpers ─────────────────────────────────────────────────


def _now_dt(now: datetime | str | None = None) -> datetime:
    """归一化 ``now``（None ⇒ 本地当前时间）· Coerce ``now`` to a datetime."""
    if now is None:
        return datetime.now()
    if isinstance(now, datetime):
        return now
    text = str(now).strip()
    try:
        return datetime.strptime(text, _TS_FMT)
    except ValueError:
        return datetime.fromisoformat(text)


def _fmt(dt: datetime) -> str:
    return dt.strftime(_TS_FMT)


def _now_str(now: datetime | str | None = None) -> str:
    return _fmt(_now_dt(now))


# ── 连接 / schema ───────────────────────────────────────────────────────────


def _connect(db_path: str | None = None) -> sqlite3.Connection:
    """打开授权表所在库（默认与审批库同库 = flow.db）· Open the grant store DB."""
    if db_path is None:
        from .engine import default_db_path

        db_path = default_db_path()
    path = os.path.expanduser(db_path)
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, mode=0o700, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    """幂等落地 ``approval_grants`` 表 + 唯一索引 · Idempotent DDL.

    调用点：``approval/engine.py::_ensure_schema_on``（引擎 ``__init__`` 与
    ``flow/db.py::ensure_schema()`` 都会走到）。
    ⚠️ ``executescript`` 会**先 COMMIT 当前事务** ⇒ 不要在别人的事务中间调它
    （``add_always(conn=…)`` 因此不调 ``ensure_schema``）。
    """
    conn.executescript(SCHEMA_SQL)


# ── always：持久授权 · Persisted grants (flow.db) ───────────────────────────


def _row_to_grant(row: sqlite3.Row) -> Grant:
    return Grant(
        grant_id=row["grant_id"],
        profile_id=row["profile_id"],
        pattern_key=row["pattern_key"],
        pattern_label=row["pattern_label"] or "",
        category=row["category"] or "",
        verb=row["verb"] or "",
        form=row["form"] or "",
        target=row["target"] or "",
        evidence=row["evidence"] or "",
        source_approval_id=row["source_approval_id"] or "",
        granted_by=row["granted_by"] or "",
        granted_by_name=row["granted_by_name"] or "",
        granted_by_uid=row["granted_by_uid"] or "",
        granted_at=row["granted_at"] or "",
        expires_at=row["expires_at"] or "",
        revoked_at=row["revoked_at"] or "",
        revoked_by=row["revoked_by"] or "",
        revoke_reason=row["revoke_reason"] or "",
        use_count=int(row["use_count"] or 0),
        last_used_at=row["last_used_at"] or "",
        scope=SCOPE_ALWAYS,
        session_id="",
    )


def _begin_immediate(conn: sqlite3.Connection) -> None:
    """``BEGIN IMMEDIATE`` 串行化写者（并发授予 / 并发撤销）· Serialize writers."""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


def add_always(
    profile_id: str,
    pattern_key: str,
    *,
    pattern_label: str = "",
    category: str = "",
    verb: str = "",
    form: str = "",
    target: str = "",
    evidence: str = "",
    source_approval_id: str = "",
    granted_by: str = "",
    granted_by_name: str = "",
    granted_by_uid: str = "",
    now: datetime | str | None = None,
    ttl_days: int = APPROVAL_GRANT_TTL_DAYS,
    conn: sqlite3.Connection | None = None,
    db_path: str | None = None,
) -> Grant:
    """授予 / 刷新一条 ``always`` 授权（``(profile_id, pattern_key)`` upsert）.

    - **幂等**：再次授予同一 ``(profile_id, pattern_key)`` ⇒ 同一行（``grant_id``
      不变，历史审计引用继续有效），刷新 ``expires_at`` / ``granted_*`` /
      ``pattern_label`` 等并**清掉** ``revoked_at`` / ``revoked_by`` /
      ``revoke_reason``；行数恒为 1。
    - ``conn`` 传入时**不接管事务、不 commit**（引擎 ``resolve`` 用它把授权与
      审批状态写进同一笔事务）；``conn=None`` 时自己开库并在
      ``BEGIN IMMEDIATE`` 里落库、提交。
    - ``granted_by_uid == ''`` **不阻止授予**（#405 §9.3：grant 不铸造归属，
      解析不到就如实记空串，绝不猜）。
    """
    pid = str(profile_id or "").strip()
    key = str(pattern_key or "").strip()
    if not pid:
        raise ValueError("profile_id is required")
    if not key:
        raise ValueError("pattern_key is required")
    if ttl_days <= 0:
        raise ValueError("ttl_days must be positive")

    now_dt = _now_dt(now)
    granted_at = _fmt(now_dt)
    expires_at = _fmt(now_dt + timedelta(days=int(ttl_days)))

    own = conn is None
    if own:
        conn = _connect(db_path)
        ensure_schema(conn)
        _begin_immediate(conn)
    try:
        conn.execute(
            "INSERT INTO approval_grants ("
            " grant_id, profile_id, pattern_key, pattern_label, category, verb, form,"
            " target, evidence, source_approval_id, granted_by, granted_by_name,"
            " granted_by_uid, granted_at, expires_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(profile_id, pattern_key) DO UPDATE SET"
            " pattern_label = excluded.pattern_label,"
            " category = excluded.category,"
            " verb = excluded.verb,"
            " form = excluded.form,"
            " target = excluded.target,"
            " evidence = excluded.evidence,"
            " source_approval_id = excluded.source_approval_id,"
            " granted_by = excluded.granted_by,"
            " granted_by_name = excluded.granted_by_name,"
            " granted_by_uid = excluded.granted_by_uid,"
            " granted_at = excluded.granted_at,"
            " expires_at = excluded.expires_at,"
            " revoked_at = '',"
            " revoked_by = '',"
            " revoke_reason = ''",
            (
                f"agr-{uuid.uuid4().hex[:8]}",
                pid,
                key,
                str(pattern_label or ""),
                str(category or ""),
                str(verb or ""),
                str(form or ""),
                str(target or ""),
                str(evidence or ""),
                str(source_approval_id or ""),
                str(granted_by or ""),
                str(granted_by_name or ""),
                str(granted_by_uid or ""),
                granted_at,
                expires_at,
            ),
        )
        row = conn.execute(
            "SELECT * FROM approval_grants WHERE profile_id = ? AND pattern_key = ?",
            (pid, key),
        ).fetchone()
        if own:
            conn.commit()
    except Exception:
        if own:
            conn.rollback()
        raise
    finally:
        if own:
            conn.close()
    return _row_to_grant(row)


def lookup(
    profile_id: str,
    pattern_key: str,
    session_id: str = "",
    *,
    conn: sqlite3.Connection | None = None,
    db_path: str | None = None,
    now: datetime | str | None = None,
) -> Optional[Grant]:
    """查一条有效授权（先 session，后 always）· Look up an active grant.

    次序（§3.4 ④）：④a 进程内 session 表（``(profile, session_id, pattern_key)``）
    → ④b ``approval_grants``（``revoked_at = ''`` 且 ``expires_at > now``）。
    都没命中 ⇒ ``None``（照常发卡）。

    ⚠️ 读失败（库坏 / 缺表 / 锁超时）**不在这里吞**：调用方按 §10.1 当「没有
    grant」处理并打日志 —— 绝不因为读不到而自动放行。
    """
    if not profile_id or not pattern_key:
        return None
    if session_id:
        hit = session_lookup(profile_id, session_id, pattern_key)
        if hit is not None:
            return hit
    now_s = _now_str(now)
    own = conn is None
    if own:
        conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM approval_grants WHERE profile_id = ? AND pattern_key = ? "
            "AND revoked_at = '' AND expires_at > ?",
            (str(profile_id).strip(), str(pattern_key).strip(), now_s),
        ).fetchone()
    finally:
        if own:
            conn.close()
    return _row_to_grant(row) if row is not None else None


def revoke(
    grant_id: str,
    by: str = "",
    reason: str = "",
    *,
    conn: sqlite3.Connection | None = None,
    db_path: str | None = None,
    now: datetime | str | None = None,
) -> bool:
    """撤销一条 ``always`` 授权（写列，不删行）· Revoke a persisted grant.

    Returns: 是否真的改到了行（已撤销 / 不存在 ⇒ ``False``）。
    """
    gid = str(grant_id or "").strip()
    if not gid:
        return False
    own = conn is None
    if own:
        conn = _connect(db_path)
        _begin_immediate(conn)
    try:
        cur = conn.execute(
            "UPDATE approval_grants SET revoked_at = ?, revoked_by = ?, revoke_reason = ? "
            "WHERE grant_id = ? AND revoked_at = ''",
            (_now_str(now), str(by or ""), str(reason or ""), gid),
        )
        changed = cur.rowcount > 0
        if own:
            conn.commit()
    except Exception:
        if own:
            conn.rollback()
        raise
    finally:
        if own:
            conn.close()
    return changed


def list_active(
    profile_id: str | None = None,
    *,
    conn: sqlite3.Connection | None = None,
    db_path: str | None = None,
    now: datetime | str | None = None,
) -> list[Grant]:
    """当前有效的 ``always`` 授权（CLI ``list`` 的读面）· Active grants, newest first."""
    now_s = _now_str(now)
    own = conn is None
    if own:
        conn = _connect(db_path)
    try:
        if profile_id:
            rows = conn.execute(
                "SELECT * FROM approval_grants WHERE revoked_at = '' AND expires_at > ? "
                "AND profile_id = ? ORDER BY granted_at DESC, grant_id DESC",
                (now_s, str(profile_id).strip()),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM approval_grants WHERE revoked_at = '' AND expires_at > ? "
                "ORDER BY granted_at DESC, grant_id DESC",
                (now_s,),
            ).fetchall()
    finally:
        if own:
            conn.close()
    return [_row_to_grant(row) for row in rows]


def list_by_use_count(
    *,
    conn: sqlite3.Connection | None = None,
    db_path: str | None = None,
) -> list[Grant]:
    """每条 ``always`` 授权的实际收益（§7.4 第 3 条 SQL）· Every grant by reuse count.

    ``SELECT grant_id, profile_id, pattern_key, use_count, last_used_at
       FROM approval_grants ORDER BY use_count DESC``

    **不过滤**过期 / 已撤销：收益读数要能看见「这条授权曾经省掉多少张卡」。
    """
    own = conn is None
    if own:
        conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM approval_grants "
            "ORDER BY use_count DESC, granted_at DESC, grant_id DESC"
        ).fetchall()
    finally:
        if own:
            conn.close()
    return [_row_to_grant(row) for row in rows]


def grant_usage_by_scope(
    days: int = 7,
    *,
    conn: sqlite3.Connection | None = None,
    db_path: str | None = None,
    now: datetime | str | None = None,
) -> dict[str, int]:
    """被 grant 省掉的卡按作用域计数（§7.4 第 2 条 SQL）· Grant-covered cards by scope.

    ``SELECT scope, COUNT(*) FROM approval_requests
       WHERE decided_by LIKE 'grant:%' AND created_at >= now - N days
       GROUP BY scope``

    返回 ``{scope: n}``（只含命中行；窗口内没有覆盖 ⇒ ``{}``）。读的是
    ``approval_requests`` —— 与授权表同库（flow.db）。``days`` 窗口按**本地时间**
    字符串比较（与 ``created_at`` 的 ``datetime('now','localtime')`` 同形）。
    """
    window = int(days)
    if window < 0:
        raise ValueError("days must be >= 0")
    cutoff = _fmt(_now_dt(now) - timedelta(days=window))
    own = conn is None
    if own:
        conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT scope, COUNT(*) FROM approval_requests "
            "WHERE decided_by LIKE 'grant:%' AND created_at >= ? GROUP BY scope",
            (cutoff,),
        ).fetchall()
    finally:
        if own:
            conn.close()
    return {str(row[0] or ""): int(row[1] or 0) for row in rows}


def prune(
    older_than_days: int = DEFAULT_PRUNE_DAYS,
    *,
    conn: sqlite3.Connection | None = None,
    db_path: str | None = None,
    now: datetime | str | None = None,
) -> int:
    """显式清理：只删 ``expires_at`` 早于 N 天前的行 · Delete long-expired rows.

    Returns: 删除的行数。过期但未超阈值的行留在表里（审计可见）。
    """
    days = int(older_than_days)
    if days < 0:
        raise ValueError("older_than_days must be >= 0")
    cutoff = _fmt(_now_dt(now) - timedelta(days=days))
    own = conn is None
    if own:
        conn = _connect(db_path)
        _begin_immediate(conn)
    try:
        cur = conn.execute(
            "DELETE FROM approval_grants WHERE expires_at != '' AND expires_at < ?",
            (cutoff,),
        )
        deleted = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        if own:
            conn.commit()
    except Exception:
        if own:
            conn.rollback()
        raise
    finally:
        if own:
            conn.close()
    return deleted


# ── session：进程内授权 · In-process session grants ─────────────────────────

#: ``(profile_id, session_id) → {pattern_key: Grant}``（OrderedDict = LRU 序）。
_SESSION_GRANTS: "OrderedDict[tuple[str, str], OrderedDict[str, Grant]]" = OrderedDict()
_SESSION_LOCK = threading.Lock()


def _new_session_grant(
    profile_id: str,
    session_id: str,
    pattern_key: str,
    *,
    pattern_label: str,
    category: str,
    verb: str,
    form: str,
    target: str,
    evidence: str,
    granted_by: str,
    granted_by_name: str,
    granted_by_uid: str,
    granted_at: str,
    source_approval_id: str,
) -> Grant:
    return Grant(
        grant_id=f"ags-{uuid.uuid4().hex[:8]}",
        profile_id=profile_id,
        pattern_key=pattern_key,
        pattern_label=pattern_label,
        category=category,
        verb=verb,
        form=form,
        target=target,
        evidence=evidence,
        source_approval_id=source_approval_id,
        granted_by=granted_by,
        granted_by_name=granted_by_name,
        granted_by_uid=granted_by_uid,
        granted_at=granted_at,
        expires_at="",
        scope=SCOPE_SESSION,
        session_id=session_id,
    )


def session_add(
    profile_id: str,
    session_id: str,
    pattern_key: str,
    *,
    pattern_label: str = "",
    category: str = "",
    verb: str = "",
    form: str = "",
    target: str = "",
    evidence: str = "",
    source_approval_id: str = "",
    granted_by: str = "",
    granted_by_name: str = "",
    granted_by_uid: str = "",
    now: datetime | str | None = None,
) -> Optional[Grant]:
    """记一条 ``session`` 授权（进程内；``session_id`` 为空 ⇒ 不建 · fail-closed）.

    返回建立的 :class:`Grant`；``profile_id`` / ``session_id`` / ``pattern_key``
    任一为空 ⇒ ``None``（§5.4 X7：会话 id 未知时不建 session grant）。
    上限：每 ``(profile, session)`` 64 个 pattern（超了逐出最久未用）；会话数
    128（超了逐出最久未用的会话）。
    """
    pid = str(profile_id or "").strip()
    sid = str(session_id or "").strip()
    key = str(pattern_key or "").strip()
    if not pid or not sid or not key:
        return None

    grant = _new_session_grant(
        pid,
        sid,
        key,
        pattern_label=str(pattern_label or ""),
        category=str(category or ""),
        verb=str(verb or ""),
        form=str(form or ""),
        target=str(target or ""),
        evidence=str(evidence or ""),
        granted_by=str(granted_by or ""),
        granted_by_name=str(granted_by_name or ""),
        granted_by_uid=str(granted_by_uid or ""),
        granted_at=_now_str(now),
        source_approval_id=str(source_approval_id or ""),
    )
    with _SESSION_LOCK:
        bucket_key = (pid, sid)
        bucket = _SESSION_GRANTS.get(bucket_key)
        if bucket is None:
            while len(_SESSION_GRANTS) >= SESSION_GRANTS_MAX_SESSIONS:
                _SESSION_GRANTS.popitem(last=False)  # 逐出最久未用的会话
            bucket = OrderedDict()
            _SESSION_GRANTS[bucket_key] = bucket
        existing = bucket.get(key)
        if existing is not None:
            # 重复授予：保留原 grant_id（审计引用稳定），刷新快照。
            grant = replace(existing, **{
                k: getattr(grant, k)
                for k in (
                    "pattern_label", "category", "verb", "form", "target", "evidence",
                    "source_approval_id", "granted_by", "granted_by_name",
                    "granted_by_uid", "granted_at",
                )
            })
        while key not in bucket and len(bucket) >= SESSION_GRANTS_MAX_PATTERNS:
            bucket.popitem(last=False)  # 逐出本会话最久未用的 pattern
        bucket[key] = grant
        bucket.move_to_end(key)
        _SESSION_GRANTS.move_to_end(bucket_key)
    return grant


def session_lookup(profile_id: str, session_id: str, pattern_key: str) -> Optional[Grant]:
    """查进程内 session 授权（精确匹配 ``(profile, session_id, pattern_key)``）."""
    pid = str(profile_id or "").strip()
    sid = str(session_id or "").strip()
    key = str(pattern_key or "").strip()
    if not pid or not sid or not key:
        return None
    with _SESSION_LOCK:
        bucket_key = (pid, sid)
        bucket = _SESSION_GRANTS.get(bucket_key)
        if bucket is None:
            return None
        grant = bucket.get(key)
        if grant is not None:
            bucket.move_to_end(key)
            _SESSION_GRANTS.move_to_end(bucket_key)
        return grant


def touch_session(
    profile_id: str,
    session_id: str,
    pattern_key: str,
    *,
    now: datetime | str | None = None,
) -> bool:
    """记一次复用（``use_count += 1`` / ``last_used_at``）· Bump in-memory usage."""
    pid = str(profile_id or "").strip()
    sid = str(session_id or "").strip()
    key = str(pattern_key or "").strip()
    if not pid or not sid or not key:
        return False
    with _SESSION_LOCK:
        bucket = _SESSION_GRANTS.get((pid, sid))
        if bucket is None:
            return False
        grant = bucket.get(key)
        if grant is None:
            return False
        bucket[key] = replace(
            grant,
            use_count=grant.use_count + 1,
            last_used_at=_now_str(now),
        )
        bucket.move_to_end(key)
        _SESSION_GRANTS.move_to_end((pid, sid))
        return True


def forget_session(session_id: str, *, profile_id: str | None = None) -> int:
    """释放某个会话的进程内授权（``/new`` / 会话重置时的可选优化）.

    Returns: 清掉的 pattern 条数。不传 ``profile_id`` ⇒ 清该 ``session_id`` 的全部
    profile 条目（session id 全局唯一，按它清是安全的）。
    """
    sid = str(session_id or "").strip()
    if not sid:
        return 0
    removed = 0
    with _SESSION_LOCK:
        for bucket_key in list(_SESSION_GRANTS.keys()):
            b_pid, b_sid = bucket_key
            if b_sid != sid:
                continue
            if profile_id and b_pid != str(profile_id).strip():
                continue
            removed += len(_SESSION_GRANTS.pop(bucket_key))
    return removed


def clear_session_grants() -> None:
    """清空进程内 session 表（模拟网关重启 / 测试用）· Drop all session grants."""
    with _SESSION_LOCK:
        _SESSION_GRANTS.clear()


def session_grant_count() -> dict[str, Any]:
    """进程内表规模（调试 / 测试读数）· In-process table stats."""
    with _SESSION_LOCK:
        return {
            "sessions": len(_SESSION_GRANTS),
            "patterns": sum(len(b) for b in _SESSION_GRANTS.values()),
        }
