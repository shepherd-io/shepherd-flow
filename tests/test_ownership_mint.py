"""归属 P1a · 迁移 + 签发 gate（shepherd-flow#28 P1a）

真源：``docs/design/agent-ownership.md`` §三（revision）/ §六（签发 gate）

本卡只验三件事，**不验**运行时判定（P1b 才判 `subjects`）：

1. ``agent_keys.authz_revision`` 落地：新库带列、老库自愈补列且**存量行 = 0**、
   迁移文件与运行时 DDL 同口径、重复执行幂等；
2. ``mint_key()`` 的**签发 gate**：智能体没有 active 归属绑定 ⇒ 拒签
   （``OwnershipRequired`` / ``agent_not_bound``）；有绑定 ⇒ owner 与
   ``authz_revision`` 都从绑定**派生**，不接受调用方自述；
3. 人类 / app 凭据路径**零回归**：``owner_uid`` 照旧落库、``authz_revision`` 恒 0。

纪律：身份库与 flow 库一律落 ``tmp_path``（``SHEPHERD_IDENTITY_DB`` + 打补丁的
``flow_db.DB_PATH``），绝不碰 ``$SHEPHERD_HOME`` 里的生产库；uid / token 全是假值。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from shepherd.flow import credentials
from shepherd.flow import db as flow_db
from shepherd.identity_ownership import (
    CODE_AGENT_NOT_BOUND,
    OwnershipRequired,
    OwnershipStore,
)
from shepherd.identity_store import IdentityStore

REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATION_PATH = REPO_ROOT / "src" / "shepherd" / "migrations" / "040_agent_key_authz_revision.sql"

AGENT = "AGENT00000000001"
OWNER = "PERSN00000000001"
HUMAN = "PERSN00000000002"

#: 老库（030 之前）的 ``agent_keys`` —— 既没有 owner_uid 也没有 authz_revision。
LEGACY_AGENT_KEYS_DDL = """
CREATE TABLE agent_keys (
  key_hash      TEXT PRIMARY KEY,
  uid           TEXT NOT NULL,
  label         TEXT NOT NULL DEFAULT '',
  aud           TEXT NOT NULL,
  status        TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active','revoked')),
  authz_epoch   INTEGER NOT NULL DEFAULT 0,
  created_at_ms INTEGER NOT NULL,
  expires_at_ms INTEGER,
  revoked_at_ms INTEGER
);
"""


# ── 夹具 ────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def identity_db(tmp_path, monkeypatch) -> Path:
    """每个用例一个独立身份库（路径在构造期解析，不在导入期）。"""
    path = tmp_path / "identity" / "identity.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(path))
    return path


@pytest.fixture()
def flow_conn(tmp_path, monkeypatch) -> sqlite3.Connection:
    """一张**只经 ensure_schema() 建出来**的 flow.db（= 生产形态）。"""
    path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", path)
    flow_db.ensure_schema()
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


@pytest.fixture()
def ledger() -> IdentityStore:
    store = IdentityStore()
    store.create_identity("agent", uid=AGENT, handle="agent-one")
    store.create_identity("human", uid=OWNER, handle="owner-one")
    store.create_identity("human", uid=HUMAN, handle="human-two")
    yield store
    store.close()


def _bind(ledger: IdentityStore, *, owner: str = OWNER, key: str = "k-1"):
    """申请 + 确认（真源写的表，不手抄 DDL），返回绑定对象。"""
    with OwnershipStore(ledger) as store:
        request_id, _token = store.request_binding(AGENT, owner, idempotency_key=key)
        return store.confirm(request_id, owner)


def _revoke(ledger: IdentityStore, *, owner: str = OWNER, reason: str = "转手") -> None:
    with OwnershipStore(ledger) as store:
        store.revoke(AGENT, owner, "human", reason=reason)


def _columns(conn: sqlite3.Connection, table: str = "agent_keys") -> dict[str, tuple]:
    return {str(row[1]): tuple(row) for row in conn.execute(f'PRAGMA table_info("{table}")')}


def _count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM agent_keys").fetchone()[0])


# ── 1. 迁移：新库 / 老库 / 幂等 ──────────────────────────────────────


def test_new_db_has_revision_column_with_default_zero(flow_conn):
    """新库：列在、``NOT NULL``、默认 0（不靠「先跑一次迁移」）。"""
    info = _columns(flow_conn)["authz_revision"]
    # PRAGMA table_info ⇒ (cid, name, type, notnull, dflt_value, pk)
    assert info[2].upper() == "INTEGER"
    assert info[3] == 1
    assert str(info[4]) == "0"


def test_legacy_db_self_heals_and_keeps_rows(tmp_path, monkeypatch):
    """老库：补列**不回填**（存量行如实 0），跑三次幂等，原有行不丢。"""
    path = str(tmp_path / "legacy.db")
    monkeypatch.setattr(flow_db, "DB_PATH", path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(LEGACY_AGENT_KEYS_DDL)
    conn.execute(
        "INSERT INTO agent_keys (key_hash, uid, label, aud, status, created_at_ms)"
        " VALUES (?, 'agent-legacy', 'box-1', ?, 'active', 1)",
        (credentials.hash_api_key("shepk_legacy"), credentials.AUDIENCE_KERNEL_API),
    )
    conn.commit()

    assert "authz_revision" not in _columns(conn)
    assert credentials.ensure_schema(conn) is True  # 补了列
    conn.commit()
    assert credentials.ensure_schema(conn) is False  # 第二次：无变化
    assert credentials.ensure_schema(conn) is False  # 第三次：仍然幂等

    row = conn.execute(
        "SELECT uid, owner_uid, authz_revision FROM agent_keys WHERE key_hash = ?",
        (credentials.hash_api_key("shepk_legacy"),),
    ).fetchone()
    assert row["uid"] == "agent-legacy"  # 存量行还在
    assert row["owner_uid"] == ""  # 030 的列也一并补上，如实空串
    assert row["authz_revision"] == 0  # 不回填：没有可信的签发版本

    # 运行时自愈入口（生产 flow.db 不跑 MigrationRunner）同样补得回来
    conn.close()
    flow_db.ensure_schema(check_baseline=False)
    reopened = sqlite3.connect(path)
    try:
        assert "authz_revision" in _columns(reopened)
    finally:
        reopened.close()


def test_migration_file_matches_runtime_ddl(tmp_path):
    """迁移文件与运行时 DDL 同口径（列名 / 类型 / NOT NULL / 默认值）。"""
    conn = sqlite3.connect(str(tmp_path / "migrated.db"))
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(LEGACY_AGENT_KEYS_DDL)
        conn.executescript(MIGRATION_PATH.read_text(encoding="utf-8"))
        migrated = _columns(conn)["authz_revision"]
        assert migrated[2].upper() == "INTEGER"
        assert migrated[3] == 1
        assert str(migrated[4]) == "0"

        # 同一份 DDL 跑两次 ⇒ 库自己会 duplicate column，说明「先查列再 ALTER」是必须的
        with pytest.raises(sqlite3.OperationalError):
            conn.executescript(MIGRATION_PATH.read_text(encoding="utf-8"))
    finally:
        conn.close()


# ── 2. 签发 gate：智能体 ────────────────────────────────────────────


def test_agent_without_binding_is_refused(flow_conn, ledger):
    """没有归属绑定的智能体：拒签，且**一行都不写**。"""
    with pytest.raises(OwnershipRequired) as excinfo:
        credentials.mint_key(flow_conn, AGENT, label="box-1")
    assert excinfo.value.code == CODE_AGENT_NOT_BOUND
    assert excinfo.value.agent_uid == AGENT
    assert _count(flow_conn) == 0


def test_agent_with_binding_derives_owner_and_revision(flow_conn, ledger):
    """有绑定：owner 与 authz_revision 都从绑定派生（不是调用方自述）。"""
    binding = _bind(ledger)
    token = credentials.mint_key(flow_conn, AGENT, label="box-1")
    record = credentials.read_credential(flow_conn, token)
    assert record is not None
    assert record.uid == AGENT
    assert record.owner_uid == binding.owner_uid
    assert record.authz_revision == binding.revision == 1
    assert record.label == "box-1"
    assert record.active is True


def test_agent_owner_must_match_binding(flow_conn, ledger):
    """调用方给智能体指定 owner：与绑定一致 ⇒ 放行；不一致 ⇒ 拒（不静默改写）。"""
    binding = _bind(ledger)
    same = credentials.mint_key(flow_conn, AGENT, owner_uid=binding.owner_uid)
    assert credentials.read_credential(flow_conn, same).authz_revision == binding.revision

    with pytest.raises(ValueError):
        credentials.mint_key(flow_conn, AGENT, owner_uid=HUMAN)


def test_revoked_binding_refuses_then_rebind_bumps_revision(flow_conn, ledger):
    """撤销后拒签；重新绑定后 revision 前进，新凭据带新版本。"""
    first = _bind(ledger)
    old_token = credentials.mint_key(flow_conn, AGENT)
    assert credentials.read_credential(flow_conn, old_token).authz_revision == first.revision

    _revoke(ledger)
    with pytest.raises(OwnershipRequired) as excinfo:
        credentials.mint_key(flow_conn, AGENT)
    assert excinfo.value.code == CODE_AGENT_NOT_BOUND

    second = _bind(ledger, key="k-2")
    assert second.revision > first.revision
    fresh = credentials.mint_key(flow_conn, AGENT)
    record = credentials.read_credential(flow_conn, fresh)
    assert record.authz_revision == second.revision
    assert record.owner_uid == second.owner_uid


def test_rotate_rederives_current_binding(flow_conn, ledger):
    """轮换不继承旧 owner/revision：按**当前**绑定重新派生。"""
    first = _bind(ledger)
    old_token = credentials.mint_key(flow_conn, AGENT, label="box-1")
    assert credentials.read_credential(flow_conn, old_token).authz_revision == first.revision

    _revoke(ledger)
    second = _bind(ledger, key="k-2")

    fresh = credentials.rotate_key(flow_conn, old_token)
    record = credentials.read_credential(flow_conn, fresh)
    assert record.authz_revision == second.revision
    assert record.owner_uid == second.owner_uid
    assert credentials.read_credential(flow_conn, old_token).active is False  # 旧的已吊销

    # 绑定再撤销 ⇒ 拿不到新凭据（轮换不是续命通道）
    _revoke(ledger)
    with pytest.raises(OwnershipRequired):
        credentials.rotate_key(flow_conn, fresh)


# ── 3. 人类 / app：零回归 ──────────────────────────────────────────


def test_human_credential_path_unchanged(flow_conn, ledger):
    """人类主体：``owner_uid`` 照旧落库，``authz_revision`` 恒 0（不判绑定）。"""
    token = credentials.mint_key(flow_conn, HUMAN, owner_uid=HUMAN, label="desktop")
    record = credentials.read_credential(flow_conn, token)
    assert record.owner_uid == HUMAN
    assert record.authz_revision == 0

    # 人类「顺手指定别人」也不拦：老路径本来就不校验这一层
    other = credentials.mint_key(flow_conn, HUMAN, owner_uid=OWNER)
    assert credentials.read_credential(flow_conn, other).owner_uid == OWNER


def test_unknown_subject_keeps_legacy_path(flow_conn, ledger):
    """身份账本里查不到的主体：**不**当成智能体（空 kind ≠ agent），路径原样。"""
    token = credentials.mint_key(flow_conn, "NOT-IN-LEDGER-0001", owner_uid=OWNER)
    record = credentials.read_credential(flow_conn, token)
    assert record.owner_uid == OWNER
    assert record.authz_revision == 0


def test_list_keys_exposes_revision(flow_conn, ledger):
    """列元数据也带版本列（运维排查时要看「这把是不是签发于旧绑定」）。"""
    binding = _bind(ledger)
    credentials.mint_key(flow_conn, AGENT, label="box-1")
    rows = credentials.list_keys(flow_conn, AGENT)
    assert len(rows) == 1
    assert rows[0]["authz_revision"] == binding.revision
