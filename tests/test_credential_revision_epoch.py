"""0.9.1 · B1 —— ``agent_ownership.credential_revision`` 凭据纪元 + 老库自愈 + 消费点

真源：``docs/design/agent-ownership.md`` / 0.9.1 身份开通 API 设计 §五（B1）。

两轴版本（本文件钉的就是这两句话）：

- ``revision``：归属关系与授权的 **CAS 版本**（``expected_revision`` 认它）。
- ``credential_revision``：**凭据纪元** —— 撤销 / 换绑 / owner 重置才抬；授权变更
  （``set_grants`` / ``set_default_authorization``）**不抬**。凭据侧（``mint_key`` /
  ``derive_agent_credential`` / ``profile_binding_facts`` / ``_check_ownership`` /
  agent-exchange）一律读 ``Ownership.effective_credential_revision``。

覆盖（设计 §8.1）：

1. 老 identity.db 无 ``credential_revision`` 列：写连接打开 ⇒ 加列并回填 ``= revision``；
   二次打开幂等；只读连接缺列仍能 ``binding_of`` / ``load_binding`` 且返回
   ``effective_credential_revision == revision``，**不 ALTER**；
2. 自愈并发撞 ``duplicate column name`` 吞掉，其他 DB 错误照抛；
3. 首次 confirm 写 1/1；``set_grants`` / ``set_default_authorization`` 只抬 ``revision``
   （幂等分支两轴都不抬）；``revoke`` / 换绑两轴都 +1；``expected_revision`` CAS 仍按
   ``revision`` 冲突；
4. 升级兼容：升级前有效（``authz_revision == revision``）的 key 仍通过，旧的 stale 仍
   stale；legacy 未绑定 ``authz_revision=0`` + 非空 owner 仍放行（原逻辑不变）；
5. 消费点：``mint_key`` / ``rotate_key`` / ``derive_agent_credential`` /
   ``profile_binding_facts`` / ``_check_ownership`` 都用凭据纪元，不是 CAS 版本。

纪律：身份库与 flow 库一律落 ``tmp_path``，uid / token 全是假值；不打印任何 key 明文。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import _flow_foundation_db as fx
import pytest

from shepherd import identity_ownership as ownership
from shepherd.flow import credentials, subjects
from shepherd.identity_ownership import (
    CODE_REVISION_CONFLICT,
    OwnershipError,
    OwnershipStore,
)
from shepherd.identity_store import IdentityStore

AGENT = "AGENT00000000001"
OWNER = "PERSN00000000001"
OTHER = "SECND00000000001"

#: 升级前（0.9.0）的 ``agent_ownership`` DDL —— **没有** ``credential_revision`` 列。
LEGACY_OWNERSHIP_DDL = """
CREATE TABLE agent_ownership (
    agent_uid    TEXT PRIMARY KEY,
    owner_uid    TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'active',
    revision     INTEGER NOT NULL DEFAULT 1,
    created_at   TEXT NOT NULL,
    confirmed_at TEXT NOT NULL DEFAULT '',
    revoked_at   TEXT NOT NULL DEFAULT '',
    updated_at   TEXT NOT NULL
)
"""


# ── 夹具 ────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def identity_db(tmp_path, monkeypatch) -> Path:
    """每个用例一个独立身份库（``SHEPHERD_IDENTITY_DB``，构造期解析）。"""
    path = tmp_path / "identity" / "identity.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(path))
    return path


@pytest.fixture()
def ledger() -> IdentityStore:
    store = IdentityStore()
    store.create_identity("agent", uid=AGENT, handle="agent-one")
    store.create_identity("human", uid=OWNER, handle="owner-one")
    store.create_identity("human", uid=OTHER, handle="owner-two")
    yield store
    store.close()


@pytest.fixture()
def flow_conn(tmp_path) -> sqlite3.Connection:
    """临时 flow 库（真 ``ensure_schema()`` 建库）+ agent / owner 两行账号。"""
    conn = fx.make_db(tmp_path / "flow-cred-epoch.db")
    fx.add_account(conn, AGENT, kind="agent", owner_uid=OWNER)
    fx.add_account(conn, OWNER, kind="human")
    fx.add_account(conn, OTHER, kind="human")
    yield conn
    conn.close()


def _bind(ledger: IdentityStore, *, owner: str = OWNER, key: str = "k-1"):
    with OwnershipStore(ledger) as store:
        request_id, _token = store.request_binding(AGENT, owner, idempotency_key=key)
        return store.confirm(request_id, owner)


def _table_columns(path: Path, table: str) -> set[str]:
    conn = sqlite3.connect(str(path))
    try:
        return {str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")')}
    finally:
        conn.close()


def _make_legacy_ledger(path: Path, *, revision: int = 3, status: str = "active") -> Path:
    """造一张**升级前**的身份库：``agent_ownership`` 没有 ``credential_revision`` 列。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(LEGACY_OWNERSHIP_DDL)
        conn.execute(
            "INSERT INTO agent_ownership"
            " (agent_uid, owner_uid, status, revision, created_at, confirmed_at,"
            "  revoked_at, updated_at)"
            " VALUES (?, ?, ?, ?, '2026-01-01 00:00:00', '2026-01-01 00:00:00', '',"
            "         '2026-01-01 00:00:00')",
            (AGENT, OWNER, status, int(revision)),
        )
        conn.commit()
    finally:
        conn.close()
    return path


# ── 1. 老库自愈：写连接加列 + 回填 ───────────────────────────────────


def test_old_ledger_write_open_adds_column_and_backfills(identity_db):
    _make_legacy_ledger(identity_db, revision=3)
    assert "credential_revision" not in _table_columns(identity_db, "agent_ownership")

    store = IdentityStore()
    try:
        _ = store.connection  # 写连接打开 ⇒ _ensure_schema 自愈
    finally:
        store.close()

    assert "credential_revision" in _table_columns(identity_db, "agent_ownership")
    conn = sqlite3.connect(str(identity_db))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT revision, credential_revision FROM agent_ownership WHERE agent_uid = ?",
            (AGENT,),
        ).fetchone()
    finally:
        conn.close()
    assert (int(row["revision"]), int(row["credential_revision"])) == (3, 3)


def test_self_heal_is_idempotent_and_never_overwrites_a_bumped_epoch(identity_db):
    """二次打开幂等；回填只碰 0，不覆盖已经前进过的凭据纪元。"""
    _make_legacy_ledger(identity_db, revision=2)

    first = IdentityStore()
    try:
        _ = first.connection
        # 模拟「已经升过级、纪元被 revoke 抬到 5」的库
        first.connection.execute(
            "UPDATE agent_ownership SET credential_revision = 5 WHERE agent_uid = ?", (AGENT,)
        )
    finally:
        first.close()

    second = IdentityStore()
    try:
        _ = second.connection  # 再跑一遍 _ensure_schema
        row = second.connection.execute(
            "SELECT revision, credential_revision FROM agent_ownership WHERE agent_uid = ?",
            (AGENT,),
        ).fetchone()
    finally:
        second.close()
    assert (int(row["revision"]), int(row["credential_revision"])) == (2, 5)


# ── 2. 只读路径：缺列兜底，不 ALTER ──────────────────────────────────


def test_readonly_path_falls_back_to_revision_without_alter(identity_db):
    _make_legacy_ledger(identity_db, revision=3)

    binding = ownership.binding_of(AGENT, path=str(identity_db))

    assert binding is not None
    assert binding.revision == 3
    assert binding.credential_revision == 0  # 缺列 ⇒ 0
    assert binding.effective_credential_revision == 3  # 兜底成 revision

    # 批量读面同一口径
    batch = ownership.bindings_of([AGENT], path=str(identity_db))
    assert batch[AGENT].effective_credential_revision == 3

    # 只读连接（真 ro）直接调 load_binding 同样不炸
    ro = sqlite3.connect(f"file:{identity_db}?mode=ro", uri=True)
    ro.row_factory = sqlite3.Row
    try:
        loaded = ownership.load_binding(ro, AGENT)
    finally:
        ro.close()
    assert loaded is not None
    assert loaded.effective_credential_revision == 3

    # 🔴 读面不 ALTER：列依然不在
    assert "credential_revision" not in _table_columns(identity_db, "agent_ownership")


def test_row_without_column_or_with_zero_falls_back_to_revision():
    """真 ``sqlite3.Row`` 两形态：缺列 / 列值为 0 ⇒ 都按 ``revision`` 兜底。"""
    from shepherd.identity_ownership import _ownership_from_row

    def _row(columns: str, values: tuple) -> sqlite3.Row:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(f"CREATE TABLE agent_ownership ({columns})")
        marks = ", ".join("?" for _ in values)
        conn.execute(f"INSERT INTO agent_ownership VALUES ({marks})", values)
        return conn.execute("SELECT * FROM agent_ownership").fetchone()

    base_cols = (
        "agent_uid TEXT, owner_uid TEXT, status TEXT, revision INTEGER,"
        " created_at TEXT, confirmed_at TEXT, revoked_at TEXT, updated_at TEXT"
    )
    base_vals = (
        AGENT,
        OWNER,
        "active",
        4,
        "2026-01-01 00:00:00",
        "2026-01-01 00:00:00",
        "",
        "2026-01-01 00:00:00",
    )

    missing = _ownership_from_row(_row(base_cols, base_vals))
    assert (missing.credential_revision, missing.effective_credential_revision) == (0, 4)

    zero = _ownership_from_row(_row(base_cols + ", credential_revision INTEGER", base_vals + (0,)))
    assert (zero.credential_revision, zero.effective_credential_revision) == (0, 4)


# ── 3. 自愈并发 / 其他 DB 错误 ───────────────────────────────────────


class _RacingConnection:
    """包一层连接：在 ALTER 之前先把列加好（模拟两个写连接同时首次打开老库）。"""

    def __init__(self, inner: sqlite3.Connection) -> None:
        self._inner = inner
        self.alter_seen = 0

    def execute(self, sql, *params):  # noqa: ANN001 - sqlite3 签名
        if "ALTER TABLE agent_ownership" in sql:
            self.alter_seen += 1
            self._inner.execute(
                "ALTER TABLE agent_ownership ADD COLUMN"
                " credential_revision INTEGER NOT NULL DEFAULT 0"
            )
        return self._inner.execute(sql, *params)

    def __getattr__(self, name):  # noqa: ANN001
        return getattr(self._inner, name)


def test_duplicate_column_from_concurrent_heal_is_swallowed_and_backfilled(identity_db):
    _make_legacy_ledger(identity_db, revision=4)
    conn = sqlite3.connect(str(identity_db))
    conn.row_factory = sqlite3.Row
    racing = _RacingConnection(conn)
    try:
        IdentityStore._ensure_schema(racing)  # type: ignore[arg-type]
        row = conn.execute(
            "SELECT revision, credential_revision FROM agent_ownership WHERE agent_uid = ?",
            (AGENT,),
        ).fetchone()
    finally:
        conn.close()

    assert racing.alter_seen == 1
    assert (int(row["revision"]), int(row["credential_revision"])) == (4, 4)


def test_non_duplicate_sqlite_error_is_not_swallowed(identity_db):
    """其他 DB 错误（只读库 / 锁超时 / 磁盘满）照抛，不吞。"""
    _make_legacy_ledger(identity_db, revision=2)
    ro = sqlite3.connect(f"file:{identity_db}?mode=ro", uri=True)
    try:
        with pytest.raises(sqlite3.OperationalError) as excinfo:
            IdentityStore._ensure_schema(ro)
    finally:
        ro.close()
    assert "duplicate column name" not in str(excinfo.value).lower()


# ── 4. 版本抬升矩阵 ─────────────────────────────────────────────────


def test_first_confirm_writes_revision_one_and_epoch_one(ledger):
    binding = _bind(ledger)

    assert (binding.revision, binding.credential_revision) == (1, 1)
    assert binding.effective_credential_revision == 1


def test_grant_changes_bump_cas_revision_only(ledger):
    _bind(ledger)
    with OwnershipStore(ledger) as store:
        after_grants = store.set_grants(AGENT, OWNER, ["issue:read"], expected_revision=1)
        assert (after_grants.revision, after_grants.credential_revision) == (2, 1)

        # 幂等分支：两轴都不抬
        same_grants = store.set_grants(AGENT, OWNER, ["issue:read"], expected_revision=2)
        assert (same_grants.revision, same_grants.credential_revision) == (2, 1)

        after_default = store.set_default_authorization(
            AGENT, OWNER, enabled=True, expected_revision=2
        )
        assert (after_default.revision, after_default.credential_revision) == (3, 1)

        same_default = store.set_default_authorization(
            AGENT, OWNER, enabled=True, expected_revision=3
        )
        assert (same_default.revision, same_default.credential_revision) == (3, 1)
        assert same_default.effective_credential_revision == 1


def test_revoke_and_rebind_bump_both_axes(ledger):
    _bind(ledger)
    with OwnershipStore(ledger) as store:
        store.set_grants(AGENT, OWNER, ["issue:read"], expected_revision=1)  # (2, 1)

        revoked = store.revoke(AGENT, OWNER, "human", reason="回收")
        assert (revoked.revision, revoked.credential_revision) == (3, 2)

        # 已 revoked 的 revoke 幂等：两轴都不再动
        again = store.revoke(AGENT, OWNER, "human", reason="回收")
        assert (again.revision, again.credential_revision) == (3, 2)

        request_id, _token = store.request_binding(AGENT, OTHER, idempotency_key="k-rebind")
        rebound = store.confirm(request_id, OTHER)
        assert (rebound.revision, rebound.credential_revision) == (4, 3)
        assert rebound.effective_credential_revision == 3


def test_expected_revision_cas_still_compares_the_cas_revision(ledger):
    """``expected_revision`` 语义不变：授权变更抬的是 ``revision``，旧期望值必须 409。"""
    _bind(ledger)
    with OwnershipStore(ledger) as store:
        store.set_grants(AGENT, OWNER, ["issue:read"], expected_revision=1)  # rev 2 · epoch 1
        with pytest.raises(OwnershipError) as excinfo:
            store.set_grants(
                AGENT, OWNER, ["issue:read", "file:read"], expected_revision=1
            )
        assert excinfo.value.code == CODE_REVISION_CONFLICT
        current = store.get_binding(AGENT)
        assert current is not None
        assert (current.revision, current.credential_revision) == (2, 1)


# ── 5. 升级兼容（老 key 仍有效 / 仍 stale）─────────────────────────────


def test_upgraded_ledger_keeps_pre_upgrade_valid_keys_and_stales_old_ones(identity_db, flow_conn):
    _make_legacy_ledger(identity_db, revision=3)
    store = IdentityStore()
    try:
        _ = store.connection  # 写打开 ⇒ 回填 credential_revision = 3
    finally:
        store.close()

    valid = subjects.Credential(AGENT, key_label="k", owner_uid=OWNER, authz_revision=3)
    assert subjects.verified_subject(valid, conn=flow_conn).verified is True

    stale = subjects.Credential(AGENT, key_label="k", owner_uid=OWNER, authz_revision=2)
    stale_subject = subjects.verified_subject(stale, conn=flow_conn)
    assert stale_subject.verified is False
    assert stale_subject.code == subjects.CODE_AUTHZ_STALE


def test_legacy_unbound_credentials_still_pass(ledger, flow_conn, monkeypatch, tmp_path):
    """没有绑定时 ``authz_revision=0`` + 非空 owner 仍然 legacy 放行（原逻辑不变）。"""
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "nowhere" / "identity.db"))
    monkeypatch.setattr(subjects, "_legacy_warned_at", {})

    legacy = subjects.Credential(AGENT, key_label="k", owner_uid=OWNER, authz_revision=0)
    subject = subjects.verified_subject(legacy, conn=flow_conn)

    assert subject.verified is True
    assert subject.legacy_unbound is True


def test_credential_zero_with_binding_is_still_stale(ledger, flow_conn):
    _bind(ledger)

    zero = subjects.Credential(AGENT, key_label="k", owner_uid=OWNER, authz_revision=0)
    subject = subjects.verified_subject(zero, conn=flow_conn)

    assert subject.verified is False
    assert subject.code == subjects.CODE_AUTHZ_STALE


# ── 6. 消费点：全部改用凭据纪元 ──────────────────────────────────────


def _grant_changed_binding(ledger: IdentityStore) -> None:
    """绑定 + 一次授权变更 ⇒ ``revision=2``（CAS）、``credential_revision=1``（纪元）。"""
    _bind(ledger)
    with OwnershipStore(ledger) as store:
        store.set_grants(AGENT, OWNER, ["issue:read"], expected_revision=1)


def test_mint_key_records_credential_epoch_not_cas_revision(ledger, flow_conn):
    _grant_changed_binding(ledger)

    token = credentials.mint_key(flow_conn, AGENT, label="epoch")
    flow_conn.commit()

    record = credentials.read_credential(flow_conn, token)
    assert record is not None
    assert (record.owner_uid, record.authz_revision) == (OWNER, 1)


def test_rotate_key_inherits_the_credential_epoch(ledger, flow_conn):
    """CLI ``rotate_key`` 行为不变：新 token 的 ``authz_revision`` 仍是当前纪元（1）。"""
    _grant_changed_binding(ledger)

    old_token = credentials.mint_key(flow_conn, AGENT, label="old")
    flow_conn.commit()
    fresh_token = credentials.rotate_key(flow_conn, old_token)
    flow_conn.commit()

    fresh = credentials.read_credential(flow_conn, fresh_token)
    assert fresh is not None
    assert (fresh.owner_uid, fresh.authz_revision) == (OWNER, 1)
    old_record = credentials.read_credential(flow_conn, old_token)
    assert old_record is not None and old_record.status == "revoked"


def test_derive_agent_credential_uses_credential_epoch(ledger, flow_conn):
    _grant_changed_binding(ledger)

    credential = subjects.derive_agent_credential(flow_conn, actor_uid=OWNER, agent_uid=AGENT)

    assert credential is not None
    assert (credential.owner_uid, credential.authz_revision) == (OWNER, 1)


def test_profile_binding_facts_returns_credential_epoch(ledger):
    _grant_changed_binding(ledger)

    uid, owner_uid, revision = subjects.profile_binding_facts(AGENT)

    assert (uid, owner_uid, revision) == (AGENT, OWNER, 1)


def test_ownership_gate_passes_with_credential_epoch_after_grant_change(ledger, flow_conn):
    _grant_changed_binding(ledger)

    epoch = subjects.Credential(AGENT, key_label="k", owner_uid=OWNER, authz_revision=1)
    assert subjects.verified_subject(epoch, conn=flow_conn).verified is True

    # 拿 CAS 版本（2）当凭据版本 ⇒ 不对（凭据侧认的是纪元 1）
    cas_revision = subjects.Credential(AGENT, key_label="k", owner_uid=OWNER, authz_revision=2)
    subject = subjects.verified_subject(cas_revision, conn=flow_conn)
    assert subject.verified is False
    assert subject.code == subjects.CODE_AUTHZ_STALE


def test_revoked_binding_stales_old_epoch_credentials(ledger, flow_conn):
    _bind(ledger)
    with OwnershipStore(ledger) as store:
        revoked = store.revoke(AGENT, OWNER, "human", reason="回收")
    assert (revoked.revision, revoked.credential_revision) == (2, 2)

    old = subjects.Credential(AGENT, key_label="k", owner_uid=OWNER, authz_revision=1)
    subject = subjects.verified_subject(old, conn=flow_conn)

    assert subject.verified is False
    assert subject.code == subjects.CODE_BINDING_REVOKED
