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


def test_sync_revokes_only_unusable_uids(flute, tmp_path):
    conn = sqlite3.connect(str(tmp_path / "flow.db"))
    conn.execute(
        "CREATE TABLE agent_keys (uid TEXT, revoked_at_ms INTEGER, label TEXT)"
    )
    conn.executemany(
        "INSERT INTO agent_keys (uid, revoked_at_ms, label) VALUES (?,NULL,?)",
        [("AGENT-ACTIVE", "a"), ("AGENT-OFF", "b"), ("AGENT-GONE", "c")],
    )
    conn.commit()

    report = fi.sync_revocations(conn, flute)
    conn.commit()

    assert set(report["revoked"]) == {"AGENT-OFF", "AGENT-GONE"}
    assert report["kept"] == 1
    alive = {row[0] for row in conn.execute(
        "SELECT uid FROM agent_keys WHERE revoked_at_ms IS NULL")}
    assert alive == {"AGENT-ACTIVE"}
    conn.close()


def test_sync_without_ledger_revokes_nobody(tmp_path):
    """牧笛不可达 ⇒ 一条都不吊销（宁可漏一轮，不把全员踢下线），并如实报告错误。"""
    conn = sqlite3.connect(str(tmp_path / "flow.db"))
    conn.execute("CREATE TABLE agent_keys (uid TEXT, revoked_at_ms INTEGER)")
    conn.execute("INSERT INTO agent_keys (uid, revoked_at_ms) VALUES ('AGENT-ACTIVE', NULL)")
    conn.commit()

    report = fi.sync_revocations(conn, str(tmp_path / "missing.db"))
    assert report["revoked"] == []
    assert report.get("error") == "flute_db_unavailable"
    assert conn.execute(
        "SELECT COUNT(*) FROM agent_keys WHERE revoked_at_ms IS NULL").fetchone()[0] == 1
    conn.close()


def test_default_path_ignores_profile_home(monkeypatch):
    """``HOME`` 被 Hermes profile 改写时，默认路径不能跟着跑偏。

    现场故障：框架会把 ``HOME`` 改到 **profile 私有目录**，``expanduser("~")`` 跟着跑偏，
    于是「牧笛账本不可见 / 账号不在账本里」，而真实账本好好地在系统家目录下。
    """
    monkeypatch.setenv("HOME", "/srv/agent-runtime/profiles/x/home")
    monkeypatch.delenv("SHEPHERD_FLUTE_DB", raising=False)
    path = fi._default_flute_db()
    assert ".hermes/profiles" not in path
    assert path.endswith("/.shepherd-flute/data/flute.db")


def test_env_override_wins(monkeypatch, tmp_path):
    monkeypatch.setenv("SHEPHERD_FLUTE_DB", str(tmp_path / "custom.db"))
    assert fi._default_flute_db() == str(tmp_path / "custom.db")
