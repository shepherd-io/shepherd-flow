"""外部身份只读解析 · 模块级验收（``shepherd.identity_lookup``）。

真源：``docs/design/access-and-membership.md`` §三.1（外部身份解析）。

API 层的行为在 ``tests/test_api_identity_lookup.py``；这里只验三件**模块自己**的事：

1. 登记表解析（两种写法、坏值 fail closed）—— 判据是「登记表决定谁能被解析」
2. 三键归一化（issuer/tenant 折小写、**sub 原样**、形状不合格给出稳定 token）
3. 只读：写保护（0400）的账本也能解析；账本缺失 / 没建表 ⇒ ``LedgerUnavailable``
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from shepherd import identity_lookup
from shepherd.identity_store import IdentityStore

ISSUER = "workbench"
TENANT = "acme"
SUB = "user-42"
UID_A = "AAAA1111BBBB2222"


@pytest.fixture(autouse=True)
def ledger(tmp_path, monkeypatch):
    """独立身份库 + 登记表（不碰真实 ``~/.shepherd``）。"""
    path = tmp_path / "identity" / "identity.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(path))
    monkeypatch.setenv(identity_lookup.ISSUERS_ENV, json.dumps({ISSUER: [TENANT]}))
    with IdentityStore(str(path)):
        pass
    return str(path)


def provision(uid: str = UID_A, *, sub: str = SUB, tenant: str = TENANT) -> None:
    with IdentityStore() as store:
        if store.get_identity(uid) is None:
            store.create_identity("human", uid=uid, display_name="Alice")
        store.bind(f"{ISSUER}:{tenant}", "user_id", sub, uid, scope="tenant", created_by="test")


# ── 1. 登记表 ────────────────────────────────────────────────────────


def test_registry_accepts_both_declared_shapes(monkeypatch):
    monkeypatch.setenv(
        identity_lookup.ISSUERS_ENV,
        json.dumps({"Workbench": ["Acme", "globex"], "idp-b": {"tenants": ["t-1"]}}),
    )

    registry = identity_lookup.registered_issuers()

    assert registry == {"workbench": ("acme", "globex"), "idp-b": ("t-1",)}


def test_registry_drops_invalid_issuer_names(monkeypatch, caplog):
    monkeypatch.setenv(
        identity_lookup.ISSUERS_ENV,
        json.dumps({"https://idp.example.com": ["acme"], "ok-issuer": ["acme"]}),
    )

    assert identity_lookup.registered_issuers() == {"ok-issuer": ("acme",)}
    assert "忽略不合法的 issuer" in caplog.text


@pytest.mark.parametrize("raw", ["", "not json", '["workbench"]', "{}"])
def test_registry_fails_closed_on_missing_or_bad_value(monkeypatch, raw):
    if raw:
        monkeypatch.setenv(identity_lookup.ISSUERS_ENV, raw)
    else:
        monkeypatch.delenv(identity_lookup.ISSUERS_ENV, raising=False)

    assert identity_lookup.registered_issuers() == {}


# ── 2. 三键归一化 ────────────────────────────────────────────────────


def test_key_normalization_lowercases_names_but_not_sub():
    key = identity_lookup.normalize_key(" WorkBench ", "ACME", "User-42")

    assert key == identity_lookup.ExternalKey(issuer="workbench", tenant="acme", sub="User-42")
    assert key.channel == "workbench:acme"


@pytest.mark.parametrize(
    "args, field, reason",
    [
        (("", TENANT, SUB), "issuer", "empty"),
        (("https://idp.example.com", TENANT, SUB), "issuer", "shape"),
        ((ISSUER, "", SUB), "tenant", "empty"),
        ((ISSUER, "acme inc", SUB), "tenant", "shape"),
        ((ISSUER, TENANT, ""), "sub", "empty"),
        ((ISSUER, TENANT, "x" * (identity_lookup.MAX_SUB_CHARS + 1)), "sub", "too_long"),
    ],
)
def test_invalid_key_reports_the_field_and_reason(args, field, reason):
    with pytest.raises(identity_lookup.InvalidExternalKey) as excinfo:
        identity_lookup.normalize_key(*args)

    assert (excinfo.value.field, excinfo.value.reason) == (field, reason)


# ── 3. 只读 / 账本不可读 ─────────────────────────────────────────────


def test_write_protected_ledger_still_resolves(ledger):
    """账本文件 0400 ⇒ 只有 ``mode=ro`` 能打开；解析仍成功（证明没有写路径）。"""
    provision()
    os.chmod(ledger, 0o400)
    try:
        result = identity_lookup.resolve_external_identity(ISSUER, TENANT, SUB)
    finally:
        os.chmod(ledger, 0o600)

    assert result.uid == UID_A
    assert result.status == "active"


def test_absent_ledger_is_ledger_unavailable(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent" / "identity.db"))

    with pytest.raises(identity_lookup.LedgerUnavailable):
        identity_lookup.resolve_external_identity(ISSUER, TENANT, SUB)


def test_ledger_without_tables_is_ledger_unavailable(tmp_path):
    """库在、但没建表 ⇒ 「读不懂账本」，不是「没人开通」。"""
    empty = tmp_path / "empty.db"
    sqlite3.connect(str(empty)).close()

    with pytest.raises(identity_lookup.LedgerUnavailable):
        identity_lookup.resolve_external_identity(ISSUER, TENANT, SUB, db_path=str(empty))


def test_resolution_does_not_touch_unresolved_audit(ledger):
    """未开通只回结果：不写 ``identity_unresolved``（那是入站解析的账，不是查询的账）。"""
    identity_lookup.resolve_external_identity(ISSUER, TENANT, "nobody")

    conn = sqlite3.connect(f"file:{ledger}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT COUNT(*) FROM identity_unresolved").fetchone()[0]
    finally:
        conn.close()
    assert rows == 0
    assert Path(ledger).exists()
