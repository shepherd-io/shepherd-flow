"""审批作用域授权存储（0.8.0 · #213 · M2）· grant store unit tests.

设计文档 · Design: docs/design/approval-scope.md §6 / §7.

覆盖 · Coverage:
  - ``approval_grants`` 表 + 唯一索引 DDL（幂等）与 ``approval_requests.scope`` 补列；
  - ``add_always``：30 天 TTL 常量、upsert 幂等（同一 ``(profile_id, pattern_key)``
    一行、``grant_id`` 稳定、刷新 ``expires_at`` / ``granted_*``、清撤销列）；
  - ``lookup``：session → always、过期 / 撤销 / 别的 profile 都不命中、边界（``> now``）；
  - ``revoke`` / ``list_active`` / ``prune``（只删超阈值的过期行，不物理删普通行）；
  - ``session_add / session_lookup / forget_session / touch_session``：进程内、
    空 session id 不建、每会话 64 / 全局 128 上限（LRU 逐出）、模拟重启清空。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

import pytest

from shepherd.approval import grants
from shepherd.approval.engine import ApprovalEngine

PROFILE_A = "profile-a"
PROFILE_B = "profile-b"
KEY = "self_modify|python3|c|~/.shepherd/data|select"
KEY_B = "self_modify|sqlite3|cli|~/.shepherd/data/runtime.db|select"
T0 = datetime(2026, 12, 1, 10, 0, 0)
TS0 = "2026-12-01 10:00:00"


@pytest.fixture(autouse=True)
def _clean_session_table():
    """进程内 session 表是模块级全局 —— 用例前后都清干净."""
    grants.clear_session_grants()
    yield
    grants.clear_session_grants()


# ── schema ──────────────────────────────────────────────────────────────────


def test_engine_creates_grants_table_and_scope_column(tmp_path):
    """引擎 ``ensure_schema`` 同时落地 ``approval_grants`` 与 ``scope`` 列（新库）。"""
    db_path = str(tmp_path / "flow.db")
    ApprovalEngine(db_path=db_path)
    conn = sqlite3.connect(db_path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "approval_grants" in tables
        assert "approval_requests" in tables
        cols = [r[1] for r in conn.execute("PRAGMA table_info(approval_requests)")]
        assert cols[-1] == "scope"  # 纯追加列（列序与老库 ALTER 对齐）
        gcols = [r[1] for r in conn.execute("PRAGMA table_info(approval_grants)")]
        assert gcols == [
            "grant_id", "profile_id", "pattern_key", "pattern_label", "category",
            "verb", "form", "target", "evidence", "source_approval_id",
            "granted_by", "granted_by_name", "granted_by_uid", "granted_at",
            "expires_at", "revoked_at", "revoked_by", "revoke_reason",
            "use_count", "last_used_at",
        ]
        idx = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name = 'idx_approval_grants_key'"
        ).fetchone()
        assert idx is not None
        # scope 默认 'once'
        conn.execute(
            "INSERT INTO approval_requests (id, action) VALUES ('apr-1', 'code.modify')"
        )
        assert conn.execute(
            "SELECT scope FROM approval_requests WHERE id = 'apr-1'"
        ).fetchone()[0] == "once"
    finally:
        conn.close()


def test_ensure_schema_is_idempotent(tmp_path):
    """重复跑 DDL 不报错、不丢行."""
    db_path = str(tmp_path / "flow.db")
    ApprovalEngine(db_path=db_path)
    conn = sqlite3.connect(db_path)
    try:
        grants.ensure_schema(conn)
        grants.ensure_schema(conn)
    finally:
        conn.close()
    grants.add_always(PROFILE_A, KEY, db_path=db_path, now=T0)
    conn = sqlite3.connect(db_path)
    try:
        grants.ensure_schema(conn)
    finally:
        conn.close()
    assert grants.lookup(PROFILE_A, KEY, db_path=db_path, now=T0) is not None


def test_old_approval_db_self_heals_grants_table_and_scope(tmp_path):
    """老审批库（无 grants 表 / 无 scope 列）⇒ 引擎幂等补表补列，存量行不动."""
    db_path = str(tmp_path / "old.db")
    ApprovalEngine(db_path=db_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO approval_requests (id, action, status, decided_by_name) "
            "VALUES ('apr-old', 'code.modify', 'approved', 'Legacy')"
        )
        conn.commit()
        # 退化成「072 之前」的形态：没有 approval_grants、approval_requests 没有 scope。
        conn.execute("DROP TABLE approval_grants")
        conn.execute("ALTER TABLE approval_requests DROP COLUMN scope")
        conn.commit()
    finally:
        conn.close()
    approvals = ApprovalEngine(db_path=db_path)
    conn = sqlite3.connect(db_path)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(approval_requests)")}
        assert "scope" in cols
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='approval_grants'"
        ).fetchone() is not None
        assert conn.execute(
            "SELECT scope, decided_by_name FROM approval_requests WHERE id = 'apr-old'"
        ).fetchone() == ("once", "Legacy")
    finally:
        conn.close()
    assert approvals.get("apr-old").scope == "once"


# ── add_always / upsert / TTL ───────────────────────────────────────────────


def test_add_always_sets_30_day_ttl_and_snapshot_fields(tmp_path):
    """``expires_at = granted_at + 30 天``（常量，不设配置键）+ 三键快照."""
    db_path = str(tmp_path / "flow.db")
    ApprovalEngine(db_path=db_path)
    assert grants.APPROVAL_GRANT_TTL_DAYS == 30

    g = grants.add_always(
        PROFILE_A, KEY, db_path=db_path, now=T0,
        pattern_label="python3 c · ~/.shepherd/data · SELECT",
        category="self_modify", verb="python3", form="c",
        target="~/.shepherd/data", evidence="select",
        source_approval_id="apv-12345678",
        granted_by="ou_human", granted_by_name="张三", granted_by_uid="u-0001",
    )
    assert g.grant_id.startswith("agr-")
    assert g.granted_at == TS0
    assert g.expires_at == "2026-12-31 10:00:00"
    assert (g.profile_id, g.pattern_key) == (PROFILE_A, KEY)
    assert g.scope == grants.SCOPE_ALWAYS
    assert (g.granted_by, g.granted_by_name, g.granted_by_uid) == (
        "ou_human", "张三", "u-0001",
    )
    assert (g.category, g.verb, g.form, g.target, g.evidence) == (
        "self_modify", "python3", "c", "~/.shepherd/data", "select",
    )
    assert (g.use_count, g.revoked_at) == (0, "")


def test_empty_granted_by_uid_does_not_block_granting(tmp_path):
    """``granted_by_uid=''`` 不阻止授予（不猜、如实记空串 · 设计 §9.3）."""
    db_path = str(tmp_path / "flow.db")
    ApprovalEngine(db_path=db_path)
    g = grants.add_always(PROFILE_A, KEY, db_path=db_path, now=T0, granted_by="ou_x")
    assert g.granted_by_uid == ""
    assert grants.lookup(PROFILE_A, KEY, db_path=db_path, now=T0) is not None


def test_add_always_upsert_keeps_one_row_and_refreshes(tmp_path):
    """同一 ``(profile, pattern_key)`` 授予两次 ⇒ 仍 1 行，``grant_id`` 稳定，刷新到期."""
    db_path = str(tmp_path / "flow.db")
    ApprovalEngine(db_path=db_path)
    first = grants.add_always(PROFILE_A, KEY, db_path=db_path, now=T0, granted_by="ou_1")
    later = T0 + timedelta(days=10)
    grants.revoke(first.grant_id, by="cli:ubuntu", reason="老理由", db_path=db_path, now=later)
    second = grants.add_always(
        PROFILE_A, KEY, db_path=db_path, now=later,
        pattern_label="新标签", granted_by="ou_2", granted_by_name="李四",
    )
    assert second.grant_id == first.grant_id
    assert second.granted_at == "2026-12-11 10:00:00"
    assert second.expires_at == "2027-01-10 10:00:00"
    assert second.pattern_label == "新标签"
    assert (second.granted_by, second.granted_by_name) == ("ou_2", "李四")
    assert (second.revoked_at, second.revoked_by, second.revoke_reason) == ("", "", "")

    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT count(*) FROM approval_grants").fetchone()[0] == 1
    finally:
        conn.close()


def test_add_always_validates_required_fields(tmp_path):
    db_path = str(tmp_path / "flow.db")
    ApprovalEngine(db_path=db_path)
    with pytest.raises(ValueError):
        grants.add_always("", KEY, db_path=db_path)
    with pytest.raises(ValueError):
        grants.add_always(PROFILE_A, "", db_path=db_path)
    with pytest.raises(ValueError):
        grants.add_always(PROFILE_A, KEY, ttl_days=0, db_path=db_path)


# ── lookup ──────────────────────────────────────────────────────────────────


def test_lookup_expired_and_boundary(tmp_path):
    """过期即失效；``expires_at == now`` 也不算有效（严格 ``>``）."""
    db_path = str(tmp_path / "flow.db")
    ApprovalEngine(db_path=db_path)
    g = grants.add_always(PROFILE_A, KEY, db_path=db_path, now=T0)
    expires = datetime.strptime(g.expires_at, "%Y-%m-%d %H:%M:%S")
    assert grants.lookup(PROFILE_A, KEY, db_path=db_path, now=expires - timedelta(seconds=1))
    assert grants.lookup(PROFILE_A, KEY, db_path=db_path, now=expires) is None
    assert grants.lookup(PROFILE_A, KEY, db_path=db_path, now=expires + timedelta(days=1)) is None


def test_lookup_revoked_is_miss_and_row_is_kept(tmp_path):
    db_path = str(tmp_path / "flow.db")
    ApprovalEngine(db_path=db_path)
    g = grants.add_always(PROFILE_A, KEY, db_path=db_path, now=T0)
    assert grants.revoke(g.grant_id, by="cli:ubuntu", reason="不再需要", db_path=db_path, now=T0)
    assert grants.lookup(PROFILE_A, KEY, db_path=db_path, now=T0) is None
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT revoked_by, revoke_reason FROM approval_grants WHERE grant_id = ?",
            (g.grant_id,),
        ).fetchone()
    finally:
        conn.close()
    assert row == ("cli:ubuntu", "不再需要")
    # 重复撤销 ⇒ False（已经撤过）
    assert grants.revoke(g.grant_id, by="cli:ubuntu", db_path=db_path, now=T0) is False
    assert grants.revoke("agr-doesnotexist", by="cli:ubuntu", db_path=db_path, now=T0) is False


def test_lookup_never_crosses_profile(tmp_path):
    """不跨 profile：A 的 always grant 对 B 的同键查询必须 miss（I4）."""
    db_path = str(tmp_path / "flow.db")
    ApprovalEngine(db_path=db_path)
    grants.add_always(PROFILE_A, KEY, db_path=db_path, now=T0)
    assert grants.lookup(PROFILE_A, KEY, db_path=db_path, now=T0) is not None
    assert grants.lookup(PROFILE_B, KEY, db_path=db_path, now=T0) is None
    assert grants.lookup(PROFILE_A, KEY_B, db_path=db_path, now=T0) is None


def test_lookup_prefers_session_grant_then_always(tmp_path):
    db_path = str(tmp_path / "flow.db")
    ApprovalEngine(db_path=db_path)
    always = grants.add_always(PROFILE_A, KEY, db_path=db_path, now=T0)
    assert grants.lookup(PROFILE_A, KEY, "ses-1", db_path=db_path, now=T0).grant_id == always.grant_id

    ses = grants.session_add(PROFILE_A, "ses-1", KEY, now=T0, granted_by="ou_h")
    hit = grants.lookup(PROFILE_A, KEY, "ses-1", db_path=db_path, now=T0)
    assert hit.grant_id == ses.grant_id
    assert hit.scope == grants.SCOPE_SESSION
    # 别的会话看不到这条 session grant（落到 always）
    other = grants.lookup(PROFILE_A, KEY, "ses-2", db_path=db_path, now=T0)
    assert other.grant_id == always.grant_id
    assert other.scope == grants.SCOPE_ALWAYS


def test_list_active_filters_expired_and_revoked(tmp_path):
    db_path = str(tmp_path / "flow.db")
    ApprovalEngine(db_path=db_path)
    g1 = grants.add_always(PROFILE_A, KEY, db_path=db_path, now=T0)
    g2 = grants.add_always(PROFILE_B, KEY, db_path=db_path, now=T0 + timedelta(days=1))
    g3 = grants.add_always(PROFILE_A, KEY_B, db_path=db_path, now=T0)
    grants.revoke(g3.grant_id, by="cli:ubuntu", db_path=db_path, now=T0)

    active = grants.list_active(db_path=db_path, now=T0 + timedelta(days=2))
    assert {g.grant_id for g in active} == {g1.grant_id, g2.grant_id}
    assert [g.grant_id for g in active] == [g2.grant_id, g1.grant_id]  # newest first
    only_a = grants.list_active(PROFILE_A, db_path=db_path, now=T0 + timedelta(days=2))
    assert [g.grant_id for g in only_a] == [g1.grant_id]
    # 30 天后全部过期
    assert grants.list_active(db_path=db_path, now=T0 + timedelta(days=40)) == []


def test_prune_deletes_only_rows_older_than_threshold(tmp_path):
    """``prune`` 只删 ``expires_at`` 早于阈值的行；过期但未超阈值 / 有效行都留着."""
    db_path = str(tmp_path / "flow.db")
    ApprovalEngine(db_path=db_path)
    old = grants.add_always(PROFILE_A, KEY, db_path=db_path, now=T0)  # expires 12-31
    recent = grants.add_always(PROFILE_B, KEY, db_path=db_path, now=T0 + timedelta(days=50))
    now = T0 + timedelta(days=125)  # 阈值 = now - 90d = 2027-01-05
    deleted = grants.prune(older_than_days=90, db_path=db_path, now=now)
    assert deleted == 1
    conn = sqlite3.connect(db_path)
    try:
        ids = {r[0] for r in conn.execute("SELECT grant_id FROM approval_grants")}
    finally:
        conn.close()
    assert old.grant_id not in ids
    assert recent.grant_id in ids


# ── session 进程内表 ────────────────────────────────────────────────────────


def test_session_add_requires_session_id(tmp_path):
    """session id / profile / pattern_key 任一为空 ⇒ 不建（fail-closed · X7）."""
    assert grants.session_add(PROFILE_A, "", KEY) is None
    assert grants.session_add("", "ses-1", KEY) is None
    assert grants.session_add(PROFILE_A, "ses-1", "") is None
    assert grants.session_lookup(PROFILE_A, "", KEY) is None
    assert grants.session_grant_count() == {"sessions": 0, "patterns": 0}


def test_session_add_is_per_profile_and_session():
    grants.session_add(PROFILE_A, "ses-1", KEY, now=T0, granted_by_name="张三")
    assert grants.session_lookup(PROFILE_A, "ses-1", KEY) is not None
    assert grants.session_lookup(PROFILE_B, "ses-1", KEY) is None
    assert grants.session_lookup(PROFILE_A, "ses-2", KEY) is None
    assert grants.session_lookup(PROFILE_A, "ses-1", KEY_B) is None


def test_session_add_twice_keeps_grant_id_and_refreshes():
    first = grants.session_add(PROFILE_A, "ses-1", KEY, now=T0, granted_by_name="张三")
    second = grants.session_add(
        PROFILE_A, "ses-1", KEY, now=T0 + timedelta(hours=1), granted_by_name="李四",
    )
    assert second.grant_id == first.grant_id
    assert second.granted_by_name == "李四"
    assert second.granted_at == "2026-12-01 11:00:00"
    assert grants.session_grant_count() == {"sessions": 1, "patterns": 1}


def test_session_cap_64_patterns_evicts_oldest():
    """每个 ``(profile, session)`` 至多 64 个 pattern（4096 行一逐出最久未用）."""
    for i in range(grants.SESSION_GRANTS_MAX_PATTERNS + 1):
        grants.session_add(PROFILE_A, "ses-1", f"self_modify|python3|c|~/.shepherd/data|k{i:02d}")
    assert grants.session_grant_count()["patterns"] == grants.SESSION_GRANTS_MAX_PATTERNS
    assert grants.session_lookup(PROFILE_A, "ses-1", "self_modify|python3|c|~/.shepherd/data|k00") is None
    assert grants.session_lookup(PROFILE_A, "ses-1", "self_modify|python3|c|~/.shepherd/data|k01") is not None
    assert grants.session_lookup(
        PROFILE_A, "ses-1",
        f"self_modify|python3|c|~/.shepherd/data|k{grants.SESSION_GRANTS_MAX_PATTERNS:02d}",
    ) is not None


def test_session_cap_128_sessions_evicts_oldest():
    key = "self_modify|python3|c|~/.shepherd/data|select"
    for i in range(grants.SESSION_GRANTS_MAX_SESSIONS + 1):
        grants.session_add(PROFILE_A, f"ses-{i:03d}", key)
    assert grants.session_grant_count()["sessions"] == grants.SESSION_GRANTS_MAX_SESSIONS
    assert grants.session_lookup(PROFILE_A, "ses-000", key) is None
    assert grants.session_lookup(PROFILE_A, "ses-001", key) is not None
    assert grants.session_lookup(
        PROFILE_A, f"ses-{grants.SESSION_GRANTS_MAX_SESSIONS:03d}", key
    ) is not None


def test_touch_session_bumps_use_count_and_last_used():
    grants.session_add(PROFILE_A, "ses-1", KEY, now=T0)
    assert grants.touch_session(PROFILE_A, "ses-1", KEY, now=T0 + timedelta(minutes=5))
    g = grants.session_lookup(PROFILE_A, "ses-1", KEY)
    assert g.use_count == 1 and g.last_used_at == "2026-12-01 10:05:00"
    assert grants.touch_session(PROFILE_A, "ses-1", KEY_B) is False
    assert grants.touch_session(PROFILE_B, "ses-1", KEY) is False


def test_forget_session_releases_only_that_session():
    grants.session_add(PROFILE_A, "ses-1", KEY)
    grants.session_add(PROFILE_A, "ses-1", KEY_B)
    grants.session_add(PROFILE_A, "ses-2", KEY)
    assert grants.forget_session("ses-1") == 2
    assert grants.session_lookup(PROFILE_A, "ses-1", KEY) is None
    assert grants.session_lookup(PROFILE_A, "ses-2", KEY) is not None
    assert grants.forget_session("") == 0
    assert grants.forget_session("ses-unknown") == 0


def test_session_lookup_exact_profile_filter_in_forget():
    grants.session_add(PROFILE_A, "ses-1", KEY)
    grants.session_add(PROFILE_B, "ses-1", KEY)
    assert grants.forget_session("ses-1", profile_id=PROFILE_A) == 1
    assert grants.session_lookup(PROFILE_A, "ses-1", KEY) is None
    assert grants.session_lookup(PROFILE_B, "ses-1", KEY) is not None
