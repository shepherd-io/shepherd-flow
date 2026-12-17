"""授权自举、门户换票、身份只读查询、就绪错误分类（2026-11 接入缺口）。"""

from __future__ import annotations

import sqlite3

import pytest

from shepherd.api import db as api_db
from shepherd.flow import authz
from shepherd.flow import credentials


def _flow_db(path):
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT DEFAULT '',
            created_by TEXT DEFAULT '', created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '');
        CREATE TABLE project_members (id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL,
            uid TEXT NOT NULL, role TEXT NOT NULL CHECK (role IN ('reporter','developer','maintainer','owner')),
            granted_by TEXT NOT NULL, granted_at_ms INTEGER NOT NULL, revoked_at_ms INTEGER,
            revoked_by TEXT NOT NULL DEFAULT '');
        CREATE TABLE agent_keys (key_hash TEXT PRIMARY KEY, uid TEXT NOT NULL,
            label TEXT NOT NULL DEFAULT '', owner_uid TEXT NOT NULL DEFAULT '',
            aud TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active','revoked')),
            authz_epoch INTEGER NOT NULL DEFAULT 0, created_at_ms INTEGER NOT NULL,
            expires_at_ms INTEGER, revoked_at_ms INTEGER);
        CREATE TABLE accounts (uid TEXT PRIMARY KEY, kind TEXT NOT NULL DEFAULT 'human',
            status TEXT NOT NULL DEFAULT 'active', owner_uid TEXT NOT NULL DEFAULT '',
            authz_epoch INTEGER NOT NULL DEFAULT 0);
        """
    )
    conn.execute("INSERT INTO projects (id, name) VALUES ('P-1', 'p1')")
    # #149：成员写路径走 canonical 解析 ⇒ 测试里的 uid 需在账号表可解析
    for uid in ("U-OWNER", "U-OTHER", "U-DEV", "U-OUTSIDER"):
        conn.execute("INSERT INTO accounts (uid, kind) VALUES (?, 'human')", (uid,))
    conn.commit()
    conn.close()
    return str(path)


def test_first_owner_bootstraps_only_when_empty(tmp_path):
    db = _flow_db(tmp_path / "flow.db")
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        authz.bootstrap_owner("P-1", "U-OWNER", conn=conn)
        conn.commit()
        assert [m["uid"] for m in authz.list_members("P-1", conn=conn)] == ["U-OWNER"]
        with pytest.raises(authz.AuthzError) as exc:
            authz.bootstrap_owner("P-1", "U-OTHER", conn=conn)
        assert exc.value.code == authz.CODE_ALREADY_INITIALIZED


def test_member_grant_and_last_owner_protection(tmp_path):
    db = _flow_db(tmp_path / "flow.db")
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        authz.bootstrap_owner("P-1", "U-OWNER", conn=conn)
        authz.grant("P-1", "U-DEV", "developer", granted_by="U-OWNER", conn=conn)
        assert {m["uid"] for m in authz.list_members("P-1", conn=conn)} == {"U-OWNER", "U-DEV"}
        with pytest.raises(authz.AuthzError) as exc:
            authz.revoke_member("P-1", "U-OWNER", revoked_by="U-OWNER", conn=conn)
        assert exc.value.code == authz.CODE_LAST_OWNER
        assert authz.revoke_member("P-1", "U-DEV", revoked_by="U-OWNER", conn=conn) is True
        conn.commit()
        assert [m["uid"] for m in authz.list_members("P-1", conn=conn)] == ["U-OWNER"]


def test_member_grant_requires_member_granter(tmp_path):
    db = _flow_db(tmp_path / "flow.db")
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        authz.bootstrap_owner("P-1", "U-OWNER", conn=conn)
        with pytest.raises(authz.AuthzError) as exc:
            authz.grant("P-1", "U-DEV", "developer", granted_by="U-OUTSIDER", conn=conn)
        assert exc.value.code == authz.CODE_FORBIDDEN_PROJECT


def test_portal_mint_is_short_lived_and_clamped(tmp_path, monkeypatch):
    db = _flow_db(tmp_path / "flow.db")
    credentials.ensure_schema(sqlite3.connect(db))
    monkeypatch.setattr(credentials, "connect_for_write", lambda path=None: sqlite3.connect(db))
    token, ttl = credentials.mint_for_portal("U-HUMAN", ttl_seconds=10_000)
    assert token.startswith("shepk_")
    assert ttl == credentials.PORTAL_MAX_TTL_SECONDS
    token2, ttl2 = credentials.mint_for_portal("U-HUMAN", ttl_seconds=5)
    assert ttl2 == 60 and token2 != token
    # #162：门户换票的人类凭据自带归属（未登记 ⇒ 自承担），否则验收一律 owner_unknown
    conn = sqlite3.connect(db)
    try:
        assert credentials.owner_uid_for(conn, "U-HUMAN") == "U-HUMAN"
    finally:
        conn.close()


def test_portal_mint_keeps_existing_registered_owner(tmp_path, monkeypatch):
    """#162 选项 B：已登记非空归属（如组织代管）不被门户登录悄悄覆盖。"""
    db = _flow_db(tmp_path / "flow.db")
    conn = sqlite3.connect(db)
    try:
        credentials.ensure_schema(conn)
        credentials.mint_key(
            conn,
            "U-HUMAN",
            aud=credentials.AUDIENCE_KERNEL_API,
            label="ops-registered",
            owner_uid="ORG-X",
        )
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setattr(credentials, "connect_for_write", lambda path=None: sqlite3.connect(db))
    credentials.mint_for_portal("U-HUMAN", ttl_seconds=120)
    conn = sqlite3.connect(db)
    try:
        assert credentials.owner_uid_for(conn, "U-HUMAN") == "ORG-X"
    finally:
        conn.close()


def test_readiness_distinguishes_io_error_from_missing_schema():
    report = api_db.readiness(None, strict_readonly=False, error="disk I/O error")
    assert report["missing"] == ["database"]
    assert report["missing_basis"] == "io_error"
    assert report["error"] == "disk I/O error"
