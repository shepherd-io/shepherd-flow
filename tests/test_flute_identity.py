"""牧笛身份对账：签发前核对 + 停用→吊销同步。

判据不是「函数没抛异常」，而是三件事：
  ① 只有 ``kind='agent' and status='active'`` 才放行（停用 / 人类账号 / 未注册都拒）
  ② 牧笛库读不动时**拒绝铸造**（不能因为对不上账就当成没问题）
  ③ 对账吊销只影响「牧笛侧已不可用」的 uid，其余一个字节不动
"""

from __future__ import annotations

import sqlite3

import pytest

from shepherd.flow import flute_identity as fi


def _flute_db(path, rows):
    conn = sqlite3.connect(str(path))
    conn.execute(
        """CREATE TABLE accounts (
               uid TEXT PRIMARY KEY,
               handle TEXT NOT NULL,
               kind TEXT NOT NULL DEFAULT 'agent',
               status TEXT NOT NULL DEFAULT 'active',
               owner_uid TEXT
           )"""
    )
    conn.executemany(
        "INSERT INTO accounts (uid, handle, kind, status, owner_uid) VALUES (?,?,?,?,?)",
        rows,
    )
    conn.commit()
    conn.close()
    return str(path)


@pytest.fixture()
def flute(tmp_path):
    return _flute_db(
        tmp_path / "flute.db",
        [
            ("AGENT-ACTIVE", "xingliu-dev-1", "agent", "active", "human-0001"),
            ("AGENT-OFF", "xingliu-dev-2", "agent", "suspended", ""),
            ("HUMAN-1", "mumu", "human", "active", ""),
        ],
    )


def test_active_agent_passes(flute):
    account = fi.require_usable("AGENT-ACTIVE", flute)
    assert account.usable
    assert account.owner_uid == "human-0001"


@pytest.mark.parametrize(
    "uid, needle",
    [
        ("AGENT-NOPE", "不在牧笛账本"),
        ("AGENT-OFF", "status=suspended"),
        ("HUMAN-1", "kind=human"),
    ],
)
def test_rejects_non_usable_accounts(flute, uid, needle):
    with pytest.raises(fi.FluteRejected) as exc:
        fi.require_usable(uid, flute)
    assert needle in str(exc.value)


def test_missing_ledger_is_a_rejection_not_a_pass(tmp_path):
    """库读不动 ⇒ 拒绝（fail closed），不能「查不到就当没事」。"""
    with pytest.raises(fi.FluteRejected) as exc:
        fi.require_usable("AGENT-ACTIVE", str(tmp_path / "nope.db"))
    assert "不可见" in str(exc.value)


def _identity_db(path, rows):
    conn = sqlite3.connect(str(path))
    conn.execute("""CREATE TABLE identities (uid TEXT PRIMARY KEY, kind TEXT, handle TEXT,
        display_name TEXT, status TEXT, framework TEXT, created_at TEXT, updated_at TEXT)""")
    conn.execute("""CREATE TABLE account_bindings (uid TEXT, channel TEXT, claim TEXT,
        external_id TEXT, scope TEXT, label TEXT, created_at TEXT, created_by TEXT,
        revoked_at TEXT, revoked_by TEXT)""")
    for uid, external in rows:
        conn.execute("INSERT INTO identities VALUES (?,?,?,?,?,?,?,?)",
                     (uid, "agent", "h", "d", "active", "flute", "now", "now"))
        conn.execute("INSERT INTO account_bindings (uid, channel, claim, external_id)"
                     " VALUES (?, 'flute', 'default', ?)", (uid, external))
    conn.commit()
    conn.close()
    return str(path)


def test_sync_keeps_healthy_bindings(flute, tmp_path):
    ident = _identity_db(tmp_path / "identity.db", [("K-1", "AGENT-ACTIVE")])
    flow = sqlite3.connect(str(tmp_path / "flow.db"))
    flow.execute("CREATE TABLE agent_keys (uid TEXT, revoked_at_ms INTEGER)")
    flow.execute("INSERT INTO agent_keys VALUES ('K-1', NULL)")
    report = fi.sync_bindings(flow, ident, flute, apply=False)
    assert report["kept"] == 1 and report["revoked"] == []
    flow.close()


def test_sync_unbinds_and_revokes_when_flute_suspended(flute, tmp_path):
    """严格联动：牧笛停用 ⇒ 解绑 + 吊销内核凭据（默认口径）。"""
    ident = _identity_db(tmp_path / "identity.db", [("K-2", "AGENT-OFF")])
    flow = sqlite3.connect(str(tmp_path / "flow.db"))
    flow.execute("CREATE TABLE agent_keys (uid TEXT, revoked_at_ms INTEGER)")
    flow.execute("INSERT INTO agent_keys VALUES ('K-2', NULL)")
    report = fi.sync_bindings(flow, ident, flute)
    flow.commit()
    assert report["revoked"] == ["K-2"]
    assert flow.execute("SELECT revoked_at_ms FROM agent_keys").fetchone()[0] is not None
    flow.close()


def test_sync_without_ledger_touches_nothing(tmp_path):
    ident = _identity_db(tmp_path / "identity.db", [("K-3", "AGENT-ACTIVE")])
    flow = sqlite3.connect(str(tmp_path / "flow.db"))
    flow.execute("CREATE TABLE agent_keys (uid TEXT, revoked_at_ms INTEGER)")
    flow.execute("INSERT INTO agent_keys VALUES ('K-3', NULL)")
    report = fi.sync_bindings(flow, ident, str(tmp_path / "missing.db"))
    assert report["revoked"] == [] and report.get("error") == "flute_db_unavailable"
    assert flow.execute("SELECT revoked_at_ms FROM agent_keys").fetchone()[0] is None
    flow.close()
