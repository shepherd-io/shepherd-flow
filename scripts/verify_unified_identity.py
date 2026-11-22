#!/usr/bin/env python3
"""统一身份端到端体检 · Unified identity end-to-end verification.

真源：``docs/design/unified-uid.md`` §八（迁移与兼容）· §十（验收）
Design: docs/design/unified-uid.md
Runbook：``docs/runbooks/identity-uid-cutover.md``

只读默认 · Read-only by default
------------------------------
所有库都以 ``file:…?mode=ro`` 打开，并额外 ``PRAGMA query_only=ON``：**默认一个
字节都不改**。唯一的写操作（建账本表 + 导入存量智能体身份）必须显式 ``--apply``。

三件事 · What it answers
------------------------
1. **账本现状** —— ``identities`` 按 ``kind``、``account_bindings`` 按
   ``(channel, claim)``（含 scope / 活行 / 已解绑）；牧笛侧同口径
2. **跨渠道同一人** —— 同一 uid 名下多条 ``open_id``（多应用）是否指向同一 uid，
   以及这些 uid 有没有 ``tenant`` 级 claim（``union_id``）作证（无证 = 人工合并嫌疑）
3. **双读收敛** —— ``sessions`` / ``memories`` / ``session_bindings`` 等表里旧键
   （``ou_`` / ``oc_`` / ``shepherd:``）的行数、按天新增，以及「旧格式写入连续
   N 天为 0」这条移除旧键的判据

退出码 · Exit codes
-------------------
    0  体检跑完，无硬错误（结论可能是「未就绪」「尚需观察」）
    1  发现数据不一致（悬挂绑定 / 牧笛绑定指向不存在的账号）
    2  参数或路径错误（显式指定的库不存在 / ``--apply`` 失败）
    3  ``--strict`` 且未达到「可以移除旧键」

用法 · Usage
------------
    python3 scripts/verify_unified_identity.py                 # 只读体检
    python3 scripts/verify_unified_identity.py --days 14 --json
    python3 scripts/verify_unified_identity.py --apply         # 建表 + 导入存量身份

    # 演练（指到副本，不碰现网）
    python3 scripts/verify_unified_identity.py --identity-db /tmp/ih/identity.db \\
        --runtime-db /tmp/ih/runtime.db --memory-db /tmp/ih/memory.db \\
        --web-db /tmp/ih/web.db --flute-db /tmp/ih/flute.db

不依赖第三方包（与服务端其余脚本一致）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Iterable

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from shepherd import identity, paths  # noqa: E402

# ══════════════════════════════════════════════════════════════════════
# 口径 · Value classes
# ══════════════════════════════════════════════════════════════════════

#: 新格式（内核 uid，16 位 Crockford Base32）
CLS_UID = "uid"
#: uid 形状但库里是小写 —— 解析器会 ``upper()`` 归一，属「格式不一致」待清理
CLS_UID_LOWER = "uid_lower"
#: 飞书「人」的标识（``ou_`` open_id / ``on_`` union_id / ``un_`` user_id）
CLS_FEISHU = "legacy_feishu"
#: 飞书群会话键（``oc_`` chat_id）—— 群不映射到个人（设计 §九），**不要求收敛**
CLS_CHAT = "legacy_chat"
#: ``<framework>:<profile>`` 存量别名（``shepherd:example-agent`` / ``hermes:example-agent``）
CLS_ALIAS = "legacy_alias"
#: 其它（测试账号、手工写入的名字等）—— 既不是 uid 也不是已知旧键
CLS_OTHER = "other"
#: 空值（NULL / 空串）—— 例如还没解析的 ``web_users.uid``
CLS_EMPTY = "empty"

CLS_LABEL = {
    CLS_UID: "uid（新格式）",
    CLS_UID_LOWER: "uid（小写，待归一）",
    CLS_FEISHU: "飞书人键（ou_/on_/un_）",
    CLS_CHAT: "飞书群键（oc_，不要求收敛）",
    CLS_ALIAS: "框架别名（framework:profile）",
    CLS_OTHER: "其它（测试 / 手工）",
    CLS_EMPTY: "空值（未解析）",
}
#: 什么算「旧键」（移除旧键的判据只看这两类；``uid_lower`` 是格式问题不是旧键，
#: ``oc_`` 是群会话键 —— 群本来就不映射到个人，逼它变 uid 等于编造归属）
LEGACY_CLASSES = (CLS_FEISHU, CLS_ALIAS)

_FEISHU_RE = re.compile(r"^(?:ou|on|un|om)_[0-9a-zA-Z_-]{4,}$")
_CHAT_RE = re.compile(r"^oc_[0-9a-zA-Z_-]{4,}$")
_ALIAS_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,31}:[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

#: 需要反查旧键的「人是键」表 · Tables whose user-key column must converge on uid.
#: ``(db 标签, 表名, 键列, 创建时间列, 更新时间列)``
USER_KEY_TABLES: tuple[tuple[str, str, str, str | None, str | None], ...] = (
    ("runtime", "sessions", "user_id", "created_at", "updated_at"),
    ("runtime", "session_bindings", "user_id", None, "updated_at"),
    ("runtime", "story_session_bindings", "user_id", "bound_at", None),
    ("runtime", "user_bindings", "user_id", None, None),
    ("memory", "memories", "user_id", "created_at", "updated_at"),
    ("memory", "user_profiles", "user_id", "created_at", "updated_at"),
    ("memory", "skill_candidates", "user_id", "created_at", "updated_at"),
)

#: 移除旧键的观察窗口（天）· Design §八: 连续 7 天旧格式写入为 0
RETIRE_DAYS = 7


# ══════════════════════════════════════════════════════════════════════
# 值分类 · Classify one user key
# ══════════════════════════════════════════════════════════════════════


def classify(value: Any) -> str:
    """把一个 user_id 值归类（形状判断，不查库）· Shape-based classification."""
    if value is None:
        return CLS_EMPTY
    text = str(value).strip()
    if not text:
        return CLS_EMPTY
    if identity.is_uid(text):
        return CLS_UID if text == text.upper() else CLS_UID_LOWER
    if _CHAT_RE.match(text):
        return CLS_CHAT
    if _FEISHU_RE.match(text):
        return CLS_FEISHU
    if _ALIAS_RE.match(text):
        return CLS_ALIAS
    return CLS_OTHER


# ══════════════════════════════════════════════════════════════════════
# 只读连接 · Read-only connection
# ══════════════════════════════════════════════════════════════════════


class MissingDB(Exception):
    """库文件不存在（只读模式下**不建空库**，否则「体检」会把库建出来）。"""


def connect_ro(path: str) -> sqlite3.Connection:
    """只读打开一个库：``mode=ro`` + ``PRAGMA query_only=ON``，写不进任何东西."""
    resolved = os.path.abspath(os.path.expanduser(path))
    if not os.path.exists(resolved):
        raise MissingDB(resolved)
    conn = sqlite3.connect(f"file:{resolved}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return row is not None


def columns(conn: sqlite3.Connection, table: str) -> list[str]:
    if not table_exists(conn, table):
        return []
    return [str(r["name"]) for r in conn.execute(f"PRAGMA table_info('{table}')")]


def column_types(conn: sqlite3.Connection, table: str) -> dict[str, str]:
    if not table_exists(conn, table):
        return {}
    return {str(r["name"]): str(r["type"] or "").upper() for r in conn.execute(f"PRAGMA table_info('{table}')")}


def primary_key(conn: sqlite3.Connection, table: str) -> list[str]:
    if not table_exists(conn, table):
        return []
    rows = [r for r in conn.execute(f"PRAGMA table_info('{table}')") if int(r["pk"] or 0) > 0]
    return [str(r["name"]) for r in sorted(rows, key=lambda r: int(r["pk"]))]


def count(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> int:
    row = conn.execute(sql, tuple(params)).fetchone()
    return int(row[0] or 0) if row else 0


# ══════════════════════════════════════════════════════════════════════
# 时间窗口 · Time window
# ══════════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class Window:
    """近 N 天（含今天），从 ``start_date`` 00:00 起算 · Last N calendar days."""

    days: int
    start_date: date

    @classmethod
    def last(cls, days: int) -> "Window":
        today = datetime.now().date()
        return cls(days=days, start_date=today - timedelta(days=days))

    @property
    def since_text(self) -> str:
        """文本时间戳（``YYYY-MM-DD HH:MM:SS``）的下界 —— 字符串比较即可."""
        return self.start_date.strftime("%Y-%m-%d")

    @property
    def since_epoch(self) -> float:
        """``REAL`` 时间戳（``web_users.created_at``）的下界."""
        return datetime.combine(self.start_date, time.min).timestamp()

    def day(self, raw: Any, *, numeric: bool) -> str:
        """时间戳 ⇒ ``YYYY-MM-DD``；解析不了返回空串（不计入任何一天）."""
        if raw is None or raw == "":
            return ""
        try:
            moment = (
                datetime.fromtimestamp(float(raw))
                if numeric
                else datetime.strptime(str(raw)[:19], "%Y-%m-%d %H:%M:%S")
            )
        except (TypeError, ValueError, OSError):
            return ""
        return moment.strftime("%Y-%m-%d")

    def bounded(self, value: float) -> float:
        return max(value, self.since_epoch)


# ══════════════════════════════════════════════════════════════════════
# 内核账本 · Kernel ledger
# ══════════════════════════════════════════════════════════════════════


@dataclass
class LedgerReport:
    path: str
    exists: bool = False
    error: str = ""
    tables: list[str] = field(default_factory=list)
    identities_total: int = 0
    identities_by_kind: dict[str, int] = field(default_factory=dict)
    identities_without_handle: int = 0
    identities_disabled: int = 0
    bindings_total: int = 0
    bindings_active: int = 0
    bindings_revoked: int = 0
    bindings_by_claim: dict[str, int] = field(default_factory=dict)
    bindings_by_scope: dict[str, int] = field(default_factory=dict)
    scope_mismatch: int = 0
    dangling_bindings: int = 0
    history_rows: int = 0
    history_by_reason: dict[str, int] = field(default_factory=dict)
    alias_rows: int = 0
    unresolved_rows: int = 0
    unresolved_hits: int = 0
    unresolved_new: int = 0
    unresolved_top: list[dict[str, Any]] = field(default_factory=list)
    # 跨渠道同一人的证据链 · Cross-channel identity evidence
    persons_total: int = 0
    persons_multi_channel: int = 0
    samples_multi_channel: list[dict[str, Any]] = field(default_factory=list)
    multi_open_ids: int = 0
    multi_open_ids_with_tenant: int = 0
    multi_open_id_samples: list[dict[str, Any]] = field(default_factory=list)
    open_id_without_tenant: int = 0
    identities_without_binding: int = 0


def inspect_ledger(path: str, window: Window) -> LedgerReport:
    """只读盘点内核身份账本（``identity.db``）."""
    report = LedgerReport(path=path)
    try:
        conn = connect_ro(path)
    except MissingDB:
        report.error = "库文件不存在（账本未建表）"
        return report
    try:
        report.exists = True
        report.tables = [
            str(r["name"])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            )
        ]
        if "identities" not in report.tables:
            report.error = "identities 表不存在（账本未建表）"
            return report

        report.identities_total = count(conn, "SELECT count(*) FROM identities")
        for row in conn.execute("SELECT kind, count(*) AS n FROM identities GROUP BY kind"):
            report.identities_by_kind[str(row["kind"])] = int(row["n"])
        report.identities_without_handle = count(
            conn, "SELECT count(*) FROM identities WHERE handle IS NULL OR handle = ''"
        )
        report.identities_disabled = count(
            conn, "SELECT count(*) FROM identities WHERE status <> 'active'"
        )

        if "account_bindings" in report.tables:
            report.bindings_total = count(conn, "SELECT count(*) FROM account_bindings")
            report.bindings_revoked = count(
                conn, "SELECT count(*) FROM account_bindings WHERE revoked_at IS NOT NULL"
            )
            report.bindings_active = report.bindings_total - report.bindings_revoked
            for row in conn.execute(
                "SELECT channel, claim, count(*) AS n FROM account_bindings"
                " GROUP BY channel, claim ORDER BY n DESC, channel, claim"
            ):
                report.bindings_by_claim[f"{row['channel']}/{row['claim']}"] = int(row["n"])
            for row in conn.execute(
                "SELECT scope, count(*) AS n FROM account_bindings GROUP BY scope"
            ):
                report.bindings_by_scope[str(row["scope"])] = int(row["n"])
            report.dangling_bindings = count(
                conn,
                "SELECT count(*) FROM account_bindings b"
                " LEFT JOIN identities i ON i.uid = b.uid WHERE i.uid IS NULL",
            )
            report.identities_without_binding = count(
                conn,
                "SELECT count(*) FROM identities i WHERE NOT EXISTS"
                " (SELECT 1 FROM account_bindings b WHERE b.uid = i.uid"
                "  AND b.revoked_at IS NULL)",
            )
            _inspect_persons(conn, report)
            _inspect_scopes(conn, report)
        else:
            report.error = report.error or "account_bindings 表不存在"

        if "account_binding_history" in report.tables:
            report.history_rows = count(conn, "SELECT count(*) FROM account_binding_history")
            for row in conn.execute(
                "SELECT reason, count(*) AS n FROM account_binding_history GROUP BY reason"
            ):
                report.history_by_reason[str(row["reason"] or "")] = int(row["n"])

        if "identity_legacy_aliases" in report.tables:
            report.alias_rows = count(conn, "SELECT count(*) FROM identity_legacy_aliases")

        if "identity_unresolved" in report.tables:
            report.unresolved_rows = count(conn, "SELECT count(*) FROM identity_unresolved")
            report.unresolved_hits = count(
                conn, "SELECT coalesce(sum(hits), 0) FROM identity_unresolved"
            )
            report.unresolved_new = count(
                conn,
                "SELECT count(*) FROM identity_unresolved WHERE first_seen >= ?",
                (window.since_text,),
            )
            report.unresolved_top = [
                dict(row)
                for row in conn.execute(
                    "SELECT channel, claim, external_id, first_seen, last_seen, hits"
                    " FROM identity_unresolved ORDER BY hits DESC, last_seen DESC LIMIT 10"
                )
            ]
        return report
    finally:
        conn.close()


def _inspect_persons(conn: sqlite3.Connection, report: LedgerReport) -> None:
    """跨渠道同一人：一个 uid 名下有哪些 claim；多 ``open_id`` 有没有 tenant 级作证."""
    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT channel, claim, external_id, uid, scope FROM account_bindings"
            " WHERE revoked_at IS NULL ORDER BY uid, channel, claim"
        )
    ]
    by_uid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_uid[str(row["uid"])].append(row)
    report.persons_total = len(by_uid)

    multi_channel = {uid: items for uid, items in by_uid.items() if len({i["channel"] for i in items}) > 1}
    report.persons_multi_channel = len(multi_channel)
    for uid, items in list(multi_channel.items())[:5]:
        report.samples_multi_channel.append(
            {"uid": uid, "claims": [f"{i['channel']}/{i['claim']}" for i in items]}
        )

    for uid, items in by_uid.items():
        opened = [i for i in items if i["channel"] == "feishu" and i["claim"] == "open_id"]
        tenanted = [i for i in items if i["channel"] == "feishu" and i["claim"] == "union_id"]
        if opened and not tenanted:
            report.open_id_without_tenant += 1
        if len(opened) >= 2:
            report.multi_open_ids += 1
            if tenanted:
                report.multi_open_ids_with_tenant += 1
            if len(report.multi_open_id_samples) < 5:
                report.multi_open_id_samples.append(
                    {
                        "uid": uid,
                        "open_ids": [i["external_id"] for i in opened],
                        "union_id": tenanted[0]["external_id"] if tenanted else "",
                        "same_uid": True,
                    }
                )


def _inspect_scopes(conn: sqlite3.Connection, report: LedgerReport) -> None:
    """``scope`` 列是否等于 claim 的登记范围（不许「弱 claim 当强身份」）."""
    from shepherd.identity_store import claim_scope  # 延迟导入：只读路径也可用

    for row in conn.execute("SELECT claim, scope, count(*) AS n FROM account_bindings GROUP BY claim, scope"):
        expected = claim_scope(str(row["claim"]))
        if str(row["scope"] or "").lower() != expected:
            report.scope_mismatch += int(row["n"])


# ══════════════════════════════════════════════════════════════════════
# 牧笛侧 · Flute ledger
# ══════════════════════════════════════════════════════════════════════


@dataclass
class FluteReport:
    path: str
    exists: bool = False
    error: str = ""
    accounts_total: int = 0
    accounts_by_kind: dict[str, int] = field(default_factory=dict)
    accounts_by_framework: dict[str, int] = field(default_factory=dict)
    bindings_table: bool = False
    bindings_columns: list[str] = field(default_factory=list)
    bindings_pk: list[str] = field(default_factory=list)
    bindings_upgraded: bool = False
    bindings_total: int = 0
    bindings_by_claim: dict[str, int] = field(default_factory=dict)
    dangling_bindings: int = 0
    unresolved_table: bool = False
    unresolved_rows: int = 0
    unresolved_hits: int = 0
    uids: list[str] = field(default_factory=list)


def inspect_flute(path: str) -> FluteReport:
    """只读盘点牧笛库（``flute.db``）—— 绑定表是否升到 ``(channel, claim, external_id)``."""
    report = FluteReport(path=path)
    try:
        conn = connect_ro(path)
    except MissingDB:
        report.error = "库文件不存在（牧笛未安装 / 未启动过）"
        return report
    try:
        report.exists = True
        if not table_exists(conn, "accounts"):
            report.error = "accounts 表不存在"
            return report
        report.accounts_total = count(conn, "SELECT count(*) FROM accounts")
        for row in conn.execute("SELECT kind, count(*) AS n FROM accounts GROUP BY kind"):
            report.accounts_by_kind[str(row["kind"])] = int(row["n"])
        for row in conn.execute("SELECT framework, count(*) AS n FROM accounts GROUP BY framework"):
            report.accounts_by_framework[str(row["framework"] or "")] = int(row["n"])
        report.uids = [str(r["uid"]) for r in conn.execute("SELECT uid FROM accounts")]

        report.bindings_table = table_exists(conn, "account_bindings")
        if report.bindings_table:
            report.bindings_columns = columns(conn, "account_bindings")
            report.bindings_pk = primary_key(conn, "account_bindings")
            report.bindings_upgraded = (
                "claim" in report.bindings_columns
                and report.bindings_pk == ["channel", "claim", "external_id"]
            )
            report.bindings_total = count(conn, "SELECT count(*) FROM account_bindings")
            claim_expr = "claim" if "claim" in report.bindings_columns else "''"
            for row in conn.execute(
                f"SELECT channel, {claim_expr} AS claim, count(*) AS n"
                " FROM account_bindings GROUP BY channel, claim ORDER BY n DESC"
            ):
                key = f"{row['channel']}/{row['claim'] or '（无 claim）'}"
                report.bindings_by_claim[key] = int(row["n"])
            report.dangling_bindings = count(
                conn,
                "SELECT count(*) FROM account_bindings b"
                " LEFT JOIN accounts a ON a.uid = b.uid WHERE a.uid IS NULL",
            )
        report.unresolved_table = table_exists(conn, "identity_unresolved")
        if report.unresolved_table:
            report.unresolved_rows = count(conn, "SELECT count(*) FROM identity_unresolved")
            report.unresolved_hits = count(
                conn, "SELECT coalesce(sum(hits), 0) FROM identity_unresolved"
            )
        return report
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════
# 旧键反查 · Legacy user-key scan
# ══════════════════════════════════════════════════════════════════════


@dataclass
class TableScan:
    db: str
    table: str
    column: str
    exists: bool = False
    total: int = 0
    by_class: dict[str, int] = field(default_factory=dict)
    legacy_keys: list[tuple[str, int]] = field(default_factory=list)
    window_created: dict[str, int] = field(default_factory=dict)
    window_touched: dict[str, int] = field(default_factory=dict)
    legacy_days: dict[str, int] = field(default_factory=dict)
    uid_days: dict[str, int] = field(default_factory=dict)

    @property
    def legacy_total(self) -> int:
        return sum(self.by_class.get(cls, 0) for cls in LEGACY_CLASSES)

    @property
    def chat_total(self) -> int:
        """群会话键（``oc_``）—— 单列，不参与「旧键必须归零」的判据."""
        return self.by_class.get(CLS_CHAT, 0)

    @property
    def legacy_created_in_window(self) -> int:
        return sum(self.window_created.get(cls, 0) for cls in LEGACY_CLASSES)

    @property
    def uid_created_in_window(self) -> int:
        return self.window_created.get(CLS_UID, 0) + self.window_created.get(CLS_UID_LOWER, 0)

    @property
    def legacy_touched_in_window(self) -> int:
        return sum(self.window_touched.get(cls, 0) for cls in LEGACY_CLASSES)


def scan_user_keys(
    conn: sqlite3.Connection,
    db_label: str,
    table: str,
    column: str,
    created_col: str | None,
    updated_col: str | None,
    window: Window,
) -> TableScan:
    """统计一张表的 user 键分布 + 近 N 天新增 / 更新（按值形状分类）."""
    scan = TableScan(db=db_label, table=table, column=column)
    cols = columns(conn, table)
    if not cols or column not in cols:
        return scan
    scan.exists = True
    types = column_types(conn, table)

    counter: Counter[str] = Counter()
    keys: Counter[str] = Counter()
    for row in conn.execute(f"SELECT {column} AS k, count(*) AS n FROM {table} GROUP BY {column}"):
        cls = classify(row["k"])
        counter[cls] += int(row["n"])
        if cls in (CLS_FEISHU, CLS_ALIAS):
            keys[str(row["k"])] += int(row["n"])
    scan.total = sum(counter.values())
    scan.by_class = dict(counter)
    scan.legacy_keys = keys.most_common(10)

    def numeric(column_name: str) -> bool:
        return any(token in types.get(column_name, "") for token in ("REAL", "INT", "NUM"))

    for column_name, bucket in ((created_col, "created"), (updated_col, "touched")):
        if not column_name or column_name not in cols:
            continue
        is_numeric = numeric(column_name)
        lower = window.since_epoch if is_numeric else window.since_text
        per_class: Counter[str] = Counter()
        for row in conn.execute(
            f"SELECT {column} AS k, {column_name} AS ts FROM {table} WHERE {column_name} IS NOT NULL"
            " AND {col} >= ?".format(col=column_name),
            (lower,),
        ):
            cls = classify(row["k"])
            per_class[cls] += 1
            day = window.day(row["ts"], numeric=is_numeric)
            if not day:
                continue
            if bucket == "created" and cls in LEGACY_CLASSES:
                scan.legacy_days[day] = scan.legacy_days.get(day, 0) + 1
            if bucket == "created" and cls in (CLS_UID, CLS_UID_LOWER):
                scan.uid_days[day] = scan.uid_days.get(day, 0) + 1
        if bucket == "created":
            scan.window_created = dict(per_class)
        else:
            scan.window_touched = dict(per_class)
    return scan


# ══════════════════════════════════════════════════════════════════════
# Web 入口 · Web user backlog
# ══════════════════════════════════════════════════════════════════════


@dataclass
class WebReport:
    path: str
    exists: bool = False
    error: str = ""
    table: bool = False
    has_uid_column: bool = False
    total: int = 0
    uid_filled: int = 0
    uid_empty: int = 0
    identity_id_filled: int = 0
    identity_id_classes: dict[str, int] = field(default_factory=dict)


def inspect_web(path: str) -> WebReport:
    """Web 入口：``web_users.uid`` 是否已回填（空 = 双读期还没解析到身份）."""
    report = WebReport(path=path)
    try:
        conn = connect_ro(path)
    except MissingDB:
        report.error = "库文件不存在（Web 入口未使用 / 尚未启动过）"
        return report
    try:
        report.exists = True
        cols = columns(conn, "web_users")
        if not cols:
            report.error = "web_users 表不存在"
            return report
        report.table = True
        report.has_uid_column = "uid" in cols
        report.total = count(conn, "SELECT count(*) FROM web_users")
        if report.has_uid_column:
            report.uid_empty = count(conn, "SELECT count(*) FROM web_users WHERE uid IS NULL OR uid = ''")
            report.uid_filled = report.total - report.uid_empty
        if "identity_id" in cols:
            classes: Counter[str] = Counter()
            for row in conn.execute("SELECT identity_id AS k, count(*) AS n FROM web_users GROUP BY identity_id"):
                cls = classify(row["k"])
                classes[cls] += int(row["n"])
                if cls != CLS_EMPTY:
                    report.identity_id_filled += int(row["n"])
            report.identity_id_classes = dict(classes)
        return report
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════
# 判据 · Verdict
# ══════════════════════════════════════════════════════════════════════


@dataclass
class Criterion:
    key: str
    title: str
    status: str  # pass | fail | pending | unknown
    detail: str


def judge(
    ledger: LedgerReport,
    flute: FluteReport,
    scans: list[TableScan],
    web: WebReport,
    window: Window,
) -> tuple[list[Criterion], str]:
    """把观测结果压成判据清单 + 结论（结论只有四种取值）."""
    criteria: list[Criterion] = []

    # 1. 账本就绪：表在 + 有人类身份 + 有渠道绑定
    humans = ledger.identities_by_kind.get("human", 0)
    if not ledger.exists or not ledger.identities_total:
        criteria.append(Criterion("ledger", "内核账本已建表并导入身份", "pending", ledger.error or "identities 为空"))
    elif not humans or not ledger.bindings_active:
        criteria.append(
            Criterion(
                "ledger",
                "内核账本已建表并导入身份",
                "pending",
                f"identities={ledger.identities_total}（human={humans}）"
                f" 活绑定={ledger.bindings_active} —— 还没有人类渠道绑定",
            )
        )
    else:
        criteria.append(
            Criterion(
                "ledger",
                "内核账本已建表并导入身份",
                "pass",
                f"identities={ledger.identities_total}（human={humans}/agent={ledger.identities_by_kind.get('agent', 0)}）"
                f" 活绑定={ledger.bindings_active}",
            )
        )

    # 2. 牧笛绑定表升级
    if not flute.exists:
        criteria.append(Criterion("flute", "牧笛绑定表升到 (channel, claim, external_id)", "pending", flute.error))
    elif not flute.bindings_table:
        criteria.append(Criterion("flute", "牧笛绑定表升到 (channel, claim, external_id)", "pending", "account_bindings 表不存在"))
    elif flute.bindings_upgraded:
        criteria.append(
            Criterion(
                "flute",
                "牧笛绑定表升到 (channel, claim, external_id)",
                "pass",
                f"主键 ({', '.join(flute.bindings_pk)})，审计表={'有' if flute.unresolved_table else '无'}",
            )
        )
    else:
        criteria.append(
            Criterion(
                "flute",
                "牧笛绑定表升到 (channel, claim, external_id)",
                "pending",
                f"仍是旧主键 ({', '.join(flute.bindings_pk) or '无'})，缺 claim 列"
                " —— 跑 牧笛仓 scripts/migrate_bindings_claim.py",
            )
        )

    # 3. 双读期确实在写 uid（否则「旧键为 0」是空转的绿）
    uid_created = sum(s.uid_created_in_window for s in scans)
    if uid_created == 0:
        criteria.append(
            Criterion(
                "uid_writes",
                f"近 {window.days} 天有新写入的 uid 行",
                "pending",
                "窗口内 0 条 uid 写入 —— 双读期还没真的开始（或近期无流量）",
            )
        )
    else:
        criteria.append(Criterion("uid_writes", f"近 {window.days} 天有新写入的 uid 行", "pass", f"{uid_created} 条"))

    # 4. 旧键新增为 0（移除旧键的核心判据）
    legacy_created = sum(s.legacy_created_in_window for s in scans)
    if legacy_created and uid_created:
        worst = sorted(
            (s for s in scans if s.legacy_created_in_window),
            key=lambda s: s.legacy_created_in_window,
            reverse=True,
        )[:3]
        detail = "；".join(f"{s.table}+{s.legacy_created_in_window}" for s in worst)
        criteria.append(
            Criterion(
                "legacy_writes",
                f"近 {window.days} 天旧格式新增行数 = 0",
                "fail",
                f"仍有 {legacy_created} 条（{detail}）—— uid 与旧键在同时写，入口没完全切过来",
            )
        )
    elif legacy_created:
        worst = sorted(
            (s for s in scans if s.legacy_created_in_window),
            key=lambda s: s.legacy_created_in_window,
            reverse=True,
        )[:3]
        detail = "；".join(f"{s.table}+{s.legacy_created_in_window}" for s in worst)
        criteria.append(
            Criterion(
                "legacy_writes",
                f"近 {window.days} 天旧格式新增行数 = 0",
                "pending",
                f"仍有 {legacy_created} 条（{detail}）—— 但窗口内一条 uid 都没写，说明入口还没切（不是回归）",
            )
        )
    else:
        criteria.append(
            Criterion("legacy_writes", f"近 {window.days} 天旧格式新增行数 = 0", "pass", "0 条")
        )

    # 5. 旧键行不再被更新（活跃会话仍挂在旧键上 = 读路径还在回落）
    legacy_touched = sum(s.legacy_touched_in_window for s in scans)
    criteria.append(
        Criterion(
            "legacy_touch",
            f"近 {window.days} 天旧键行没有被更新",
            "pass" if legacy_touched == 0 else "pending",
            "0 条" if legacy_touched == 0 else f"{legacy_touched} 条仍在更新（读路径回落中）",
        )
    )

    # 6. Web 入口回填
    if not web.exists or not web.table:
        criteria.append(Criterion("web", "Web 用户已回填 uid", "pending", web.error or "web_users 不存在"))
    elif not web.has_uid_column:
        criteria.append(Criterion("web", "Web 用户已回填 uid", "pending", "web_users 还没有 uid 列（Web 服务未用新代码启动过）"))
    elif web.uid_empty:
        criteria.append(
            Criterion("web", "Web 用户已回填 uid", "pending", f"{web.uid_empty}/{web.total} 个用户待回填（下次登录时解析）")
        )
    else:
        criteria.append(Criterion("web", "Web 用户已回填 uid", "pass", f"{web.uid_filled}/{web.total}"))

    # 7. 未识别审计（advisory：不为 0 说明有入站没认出来）
    if ledger.exists and ledger.unresolved_new:
        criteria.append(
            Criterion("unresolved", "近 N 天没有新的未识别入站", "pending", f"{ledger.unresolved_new} 个新键未识别")
        )
    elif ledger.exists:
        criteria.append(Criterion("unresolved", "近 N 天没有新的未识别入站", "pass", "0 条"))

    # 8. 硬错误：悬挂绑定
    dangling = ledger.dangling_bindings + flute.dangling_bindings
    criteria.append(
        Criterion(
            "dangling",
            "没有悬挂绑定（绑定指向不存在的 uid）",
            "pass" if dangling == 0 else "fail",
            "0 条" if dangling == 0 else f"内核 {ledger.dangling_bindings} + 牧笛 {flute.dangling_bindings}",
        )
    )

    if any(c.status == "fail" for c in criteria) and dangling:
        return criteria, "数据不一致"
    if any(c.key == "ledger" and c.status == "pending" for c in criteria):
        return criteria, "未就绪"
    # 牧笛在跑但绑定表没升级 ⇒ 收敛无法完成（核心侧单跑不算阻塞：库里没牧笛）
    if flute.exists and not flute.bindings_upgraded:
        return criteria, "未就绪"
    if any(c.key in {"legacy_writes", "uid_writes"} and c.status == "pending" for c in criteria):
        return criteria, "尚需观察"
    blocking = [c for c in criteria if c.status in {"fail", "unknown"}]
    if blocking:
        return criteria, "数据不足" if any(c.status == "unknown" for c in blocking) else "尚需观察"
    return criteria, "可以移除旧键"


# ══════════════════════════════════════════════════════════════════════
# 输出 · Rendering
# ══════════════════════════════════════════════════════════════════════

_MARK = {"pass": "✓", "fail": "✗", "pending": "·", "unknown": "?"}


def render(report: dict[str, Any]) -> str:
    """人话报告（一行一件事；顺序 = 账本 → 跨渠道 → 旧键 → 判据）."""
    out: list[str] = []
    window = report["window"]
    out.append(f"统一身份体检 · {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    out.append(f"观察窗口 · 近 {window['days']} 天（{window['since']} 00:00 起）")
    out.append("")

    ledger = report["ledger"]
    out.append("── 一、内核账本 identities / account_bindings ───────────────")
    out.append(f"  库文件        {ledger['path']}")
    if not ledger["exists"]:
        out.append(f"  状态          未建表 —— {ledger['error']}")
        out.append("                上线第一步（runbook 步 2）：本脚本加 --apply 建表并导入存量身份")
    else:
        kinds = " / ".join(f"{k}={v}" for k, v in sorted(ledger["identities_by_kind"].items())) or "空"
        out.append(f"  identities    {ledger['identities_total']}（{kinds}）")
        out.append(
            f"                handle 为空 {ledger['identities_without_handle']}，"
            f"停用 {ledger['identities_disabled']}，无活绑定 {ledger['identities_without_binding']}"
        )
        out.append(
            f"  account_bindings {ledger['bindings_total']}"
            f"（活 {ledger['bindings_active']} / 已解绑 {ledger['bindings_revoked']}）"
        )
        if ledger["bindings_by_claim"]:
            for key, value in ledger["bindings_by_claim"].items():
                out.append(f"                (channel, claim) = {key}  →  {value}")
        else:
            out.append("                （还没有任何渠道绑定）")
        if ledger["bindings_by_scope"]:
            scopes = " / ".join(f"{k}={v}" for k, v in sorted(ledger["bindings_by_scope"].items()))
            out.append(f"                scope 分布：{scopes}（与 claim 登记范围不符 {ledger['scope_mismatch']} 条）")
        out.append(
            f"  绑定历史      {ledger['history_rows']} 行"
            + (f"（{ledger['history_by_reason']}）" if ledger["history_by_reason"] else "")
            + f"；存量别名 {ledger['alias_rows']} 行"
        )
        out.append(
            f"  未识别审计    {ledger['unresolved_rows']} 键 / {ledger['unresolved_hits']} 次"
            f"（近 {window['days']} 天新增 {ledger['unresolved_new']}）"
        )
        for row in ledger["unresolved_top"][:5]:
            out.append(
                f"                {row['channel']}/{row['claim']} {row['external_id']}"
                f"  hits={row['hits']}  last={row['last_seen']}"
            )
    out.append("")

    out.append("── 二、跨渠道同一人（同一 union_id 的多条 open_id）──────────")
    if not ledger["exists"] or not ledger["bindings_active"]:
        out.append("  样本          无（账本未建 / 无活绑定）")
    else:
        out.append(f"  有绑定的 uid  {ledger['persons_total']}，跨 ≥2 渠道的 {ledger['persons_multi_channel']}")
        out.append(
            f"  多 open_id    {ledger['multi_open_ids']} 个 uid 名下 ≥2 条 open_id，"
            f"其中有 union_id 作证的 {ledger['multi_open_ids_with_tenant']}"
        )
        out.append(f"  只有 open_id 无 union_id 的 uid：{ledger['open_id_without_tenant']}（app 级标识，不能证明跨应用同一人）")
        for sample in ledger["multi_open_id_samples"]:
            verdict = "PASS（同一 uid）" if sample["same_uid"] else "FAIL"
            tenant = sample["union_id"] or "（无 union_id —— 人工合并，需确认）"
            out.append(f"                {verdict} uid={sample['uid']} union_id={tenant}")
            out.append(f"                        open_ids={', '.join(sample['open_ids'])}")
        for sample in ledger["samples_multi_channel"]:
            out.append(f"                跨渠道样例 uid={sample['uid']} ← {', '.join(sample['claims'])}")
    out.append("")

    flute = report["flute"]
    out.append("── 三、牧笛侧 accounts / account_bindings ──────────────────")
    out.append(f"  库文件        {flute['path']}")
    if not flute["exists"]:
        out.append(f"  状态          不可读 —— {flute['error']}")
    else:
        kinds = " / ".join(f"{k}={v}" for k, v in sorted(flute["accounts_by_kind"].items())) or "空"
        out.append(f"  accounts      {flute['accounts_total']}（{kinds}）")
        if flute["accounts_by_framework"]:
            out.append("                框架：" + " / ".join(f"{k or '空'}={v}" for k, v in flute["accounts_by_framework"].items()))
        if not flute["bindings_table"]:
            out.append("  account_bindings 不存在")
        else:
            out.append(
                f"  account_bindings {flute['bindings_total']} 行；"
                f"主键 ({', '.join(flute['bindings_pk']) or '无'})；"
                f"升级={'是' if flute['bindings_upgraded'] else '否'}"
            )
            for key, value in list(flute["bindings_by_claim"].items())[:10]:
                out.append(f"                {key}  →  {value}")
            if flute["dangling_bindings"]:
                out.append(f"                ✗ 悬挂绑定 {flute['dangling_bindings']} 条（指向不存在的账号）")
        out.append(
            f"  未识别审计    {'有' if flute['unresolved_table'] else '无'}"
            + (f"，{flute['unresolved_rows']} 键 / {flute['unresolved_hits']} 次" if flute["unresolved_table"] else "")
        )
    out.append("")

    out.append(f"── 四、旧格式反查（sessions / memories 等）· 近 {window['days']} 天 ─────")
    if not report["scans"]:
        out.append("  无可扫描的库")
    for scan in report["scans"]:
        if not scan["exists"]:
            out.append(f"  {scan['db']}/{scan['table']:<24} 跳过（表或列不存在）")
            continue
        out.append(
            f"  {scan['db']}/{scan['table']:<24} 共 {scan['total']}："
            f"uid {scan['uid']}，旧键 {scan['legacy']}，群键 {scan['chat']}，"
            f"其它 {scan['other']}，空 {scan['empty']}"
        )
        if scan["legacy_keys"]:
            worst = "，".join(f"{k}({v})" for k, v in scan["legacy_keys"][:4])
            out.append(f"      旧键 TOP：{worst}")
        if scan["created_col"]:
            out.append(
                f"      窗口内新增：uid {scan['uid_created']}，旧键 {scan['legacy_created']}；"
                f"窗口内更新：旧键 {scan['legacy_touched']}"
            )
        days = scan["days"]
        if days:
            rendered = "  ".join(f"{d[5:]} 旧{v['legacy']}/新{v['uid']}" for d, v in sorted(days.items()))
            out.append(f"      按天（旧/新）：{rendered}")
    out.append("")

    web = report["web"]
    out.append("── 五、Web 入口 web_users ─────────────────────────────────")
    out.append(f"  库文件        {web['path']}")
    if not web["exists"]:
        out.append(f"  状态          不可读 —— {web['error']}")
        out.append("                若 Web 通道用 WEB_DB 指到了别处（见 systemd unit），用 --web-db 或 WEB_DB=… 指过去")
    elif not web["table"]:
        out.append(f"  状态          {web['error']}")
    elif not web["has_uid_column"]:
        out.append(f"  状态          无 uid 列（{web['total']} 个用户；Web 服务未用新代码启动过）")
    else:
        out.append(f"  用户          共 {web['total']}，已回填 uid {web['uid_filled']}，待回填 {web['uid_empty']}")
        if web["identity_id_classes"]:
            dist = " / ".join(f"{CLS_LABEL.get(k, k)}={v}" for k, v in web["identity_id_classes"].items())
            out.append(f"  identity_id 分布：{dist}")
    out.append("")

    out.append("── 六、判据 · 移除旧键 ──────────────────────────────────")
    for criterion in report["criteria"]:
        out.append(
            f"  {_MARK.get(criterion['status'], '·')} {criterion['title']}：{criterion['detail']}"
        )
    out.append("")
    out.append(f"结论：{report['verdict']}")
    if report["verdict"] == "可以移除旧键":
        out.append("      → 按 runbook 步 6 收敛：删读路径的旧键回落分支（历史行保持只读，不批量改写）")
    elif report["verdict"] == "未就绪":
        out.append("      → 按 runbook 步 2/3/4 上线三处，再回来观察")
    elif report["verdict"] == "尚需观察":
        out.append(f"      → 旧键写入必须连续 {RETIRE_DAYS} 天为 0，且期间确有 uid 写入")
    elif report["verdict"] == "数据不足":
        out.append("      → 窗口内没有足够写入可判；加 --days 或等有流量后再跑")
    else:
        out.append("      → 先修数据不一致（见 ✗ 行），否则收敛等于猜")
    return "\n".join(out)


# ══════════════════════════════════════════════════════════════════════
# --apply · 建表 + 导入存量身份（唯一写操作）
# ══════════════════════════════════════════════════════════════════════


def apply_ledger(identity_db: str, profiles_dir: str | None) -> dict[str, Any]:
    """显式建账本表并导入存量智能体身份（幂等）· The only write path."""
    from shepherd.identity_store import import_agent_profiles

    resolved = os.path.abspath(os.path.expanduser(identity_db))
    existed = os.path.exists(resolved)
    report = import_agent_profiles(profiles_dir, db_path=resolved)
    report["db"] = resolved
    report["created"] = not existed
    return report


# ══════════════════════════════════════════════════════════════════════
# 主流程 · Main
# ══════════════════════════════════════════════════════════════════════


def build_report(args: argparse.Namespace) -> dict[str, Any]:
    window = Window.last(args.days)
    identity_db = args.identity_db or os.environ.get("SHEPHERD_IDENTITY_DB") or os.path.join(
        paths.get_data_dir(), "identity.db"
    )
    runtime_db = args.runtime_db or paths.get_runtime_db_path()
    memory_db = args.memory_db or paths.get_memory_db_path()
    web_db = args.web_db or os.environ.get("WEB_DB") or os.path.join(paths.get_data_dir(), "web.db")
    flute_db = args.flute_db or paths.get_flute_db_path()

    ledger = inspect_ledger(identity_db, window)
    flute = inspect_flute(flute_db)
    web = inspect_web(web_db)

    conns: dict[str, sqlite3.Connection] = {}
    scans: list[TableScan] = []
    missing: dict[str, str] = {}
    try:
        for db_label, path in (("runtime", runtime_db), ("memory", memory_db)):
            if db_label not in conns:
                try:
                    conns[db_label] = connect_ro(path)
                except MissingDB:
                    missing[db_label] = path
        for db_label, table, column, created_col, updated_col in USER_KEY_TABLES:
            conn = conns.get(db_label)
            if conn is None:
                continue
            scans.append(
                scan_user_keys(conn, db_label, table, column, created_col, updated_col, window)
            )
    finally:
        for conn in conns.values():
            conn.close()

    criteria, verdict = judge(ledger, flute, scans, web, window)

    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "window": {"days": window.days, "since": window.since_text},
        "paths": {
            "identity_db": os.path.abspath(os.path.expanduser(identity_db)),
            "runtime_db": runtime_db,
            "memory_db": memory_db,
            "web_db": web_db,
            "flute_db": flute_db,
        },
        "missing_dbs": missing,
        "ledger": ledger.__dict__,
        "flute": flute.__dict__,
        "web": web.__dict__,
        "scans": [
            {
                "db": s.db,
                "table": s.table,
                "column": s.column,
                "exists": s.exists,
                "total": s.total,
                "by_class": s.by_class,
                "uid": s.by_class.get(CLS_UID, 0) + s.by_class.get(CLS_UID_LOWER, 0),
                "legacy": s.legacy_total,
                "chat": s.chat_total,
                "other": s.by_class.get(CLS_OTHER, 0),
                "empty": s.by_class.get(CLS_EMPTY, 0),
                "legacy_keys": s.legacy_keys,
                "created_col": bool(s.window_created),
                "uid_created": s.uid_created_in_window,
                "legacy_created": s.legacy_created_in_window,
                "legacy_touched": s.legacy_touched_in_window,
                "days": {
                    day: {"legacy": s.legacy_days.get(day, 0), "uid": s.uid_days.get(day, 0)}
                    for day in sorted(set(s.legacy_days) | set(s.uid_days))
                },
            }
            for s in scans
        ],
        "criteria": [c.__dict__ for c in criteria],
        "verdict": verdict,
        "hard_errors": [c.__dict__ for c in criteria if c.status == "fail" and c.key == "dangling"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="统一身份端到端体检：账本计数 / 跨渠道同一人 / 旧键收敛判据（默认只读）"
    )
    parser.add_argument("--days", type=int, default=RETIRE_DAYS, help="观察窗口天数（默认 7）")
    parser.add_argument("--identity-db", default=None, help="内核账本路径（默认 SHEPHERD_IDENTITY_DB / $SHEPHERD_HOME/data/identity.db）")
    parser.add_argument("--runtime-db", default=None, help="runtime.db 路径")
    parser.add_argument("--memory-db", default=None, help="memory.db 路径")
    parser.add_argument("--web-db", default=None, help="web.db 路径（默认 WEB_DB / $SHEPHERD_HOME/data/web.db）")
    parser.add_argument("--flute-db", default=None, help="flute.db 路径（默认 SHEPHERD_FLUTE_DB / ~/.shepherd-flute/data/flute.db）")
    parser.add_argument("--profiles-dir", default=None, help="--apply 导入身份时扫描的 profiles 目录（默认 $SHEPHERD_HOME/profiles）")
    parser.add_argument("--apply", action="store_true", help="建账本表 + 导入存量智能体身份（唯一写操作，幂等）")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出（脚本/日报用）")
    parser.add_argument("--strict", action="store_true", help="未达到「可以移除旧键」时返回 3")
    args = parser.parse_args(argv)

    if args.days < 1:
        print("✗ --days 必须 ≥ 1", file=sys.stderr)
        return 2

    if args.apply:
        identity_db = args.identity_db or os.environ.get("SHEPHERD_IDENTITY_DB") or os.path.join(
            paths.get_data_dir(), "identity.db"
        )
        try:
            applied = apply_ledger(identity_db, args.profiles_dir)
        except Exception as exc:  # noqa: BLE001 - 写入失败要把原因原样给运维
            print(f"✗ 建表 / 导入失败：{exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(applied, ensure_ascii=False, indent=2, default=str))
        else:
            print(f"✓ 账本已就绪：{applied['db']}")
            print(f"  本次{'新建' if applied['created'] else '复用'}库文件；导入身份 {applied['identities']} 条、"
                  f"别名 {applied['aliases']} 条；跳过 {len(applied['skipped'])} 条")
            for entry, reason in applied["skipped"][:10]:
                print(f"    · 跳过 {entry}：{reason}")
        print("")

    report = build_report(args)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    else:
        print(render(report))

    if report["hard_errors"]:
        return 1
    if args.strict and report["verdict"] != "可以移除旧键":
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
