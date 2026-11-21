"""内核身份账本测试 · Identity ledger tests.

覆盖（对应卡片 §交付.5 与设计 §十）：
- 首次启动自动建表；二次启动幂等（不报错、不重复导入）
- uid 形状 / 唯一性 / 不可变
- 绑定：PK 三元组、软删、改绑默认拒绝、allow_move 后历史行仍在
- 未识别审计：同键累加 hits，不抛给调用方
- 持久化：关闭重开数据仍在
"""

from __future__ import annotations

import json
import os
import sqlite3

import pytest

from shepherd import identity, paths
from shepherd.identity_store import (
    BindingConflict,
    IdentityStore,
    IdentityStoreError,
    claim_scope,
    get_identity_db_path,
    import_agent_profiles,
)


@pytest.fixture(autouse=True)
def identity_db(tmp_path, monkeypatch):
    """每个用例一个独立身份库（绝不碰 ~/.shepherd/data/identity.db）."""
    path = tmp_path / "identity" / "identity.db"
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(path))
    return path


def _make_uid(store: IdentityStore, handle: str | None = None) -> str:
    return store.create_identity("human", handle=handle, display_name="t").uid


# ── 建表 / 幂等 / 路径 ────────────────────────────────────────────────


def test_first_start_creates_schema(identity_db):
    with IdentityStore() as store:
        tables = {
            row["name"]
            for row in store.connection.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'index')"
            )
        }
    assert "identities" in tables
    assert "account_bindings" in tables
    assert "identity_unresolved" in tables
    assert "account_binding_history" in tables
    assert "identity_legacy_aliases" in tables
    assert "idx_identities_handle" in tables
    assert os.path.exists(identity_db)


def test_second_start_is_idempotent(identity_db):
    with IdentityStore() as store:
        uid = _make_uid(store, "alice")
        store.bind("feishu", "union_id", "on_alice", uid)
    # 二次启动：不报错，既有数据不丢
    with IdentityStore() as store:
        assert store.get_identity(uid) is not None
        assert store.find_by_handle("alice").uid == uid
    with IdentityStore() as store:
        store.connection.execute("SELECT 1").fetchone()


def test_db_file_permissions_are_0600(identity_db):
    with IdentityStore() as store:
        _make_uid(store, "alice")
    assert oct(os.stat(identity_db).st_mode & 0o777) == "0o600"


def test_path_resolution(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("SHEPHERD_IDENTITY_DB", raising=False)
    assert get_identity_db_path() == str(tmp_path / "home" / "data" / "identity.db")
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "x.db"))
    assert get_identity_db_path() == str(tmp_path / "x.db")


def test_paths_module_is_source_of_truth(tmp_path, monkeypatch):
    """缺省路径必须走 paths 出口（不手拼 ~/.shepherd）."""
    monkeypatch.delenv("SHEPHERD_IDENTITY_DB", raising=False)
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "other"))
    assert get_identity_db_path().startswith(paths.get_data_dir())


# ── identities ────────────────────────────────────────────────────────


def test_uid_shape_and_uniqueness():
    with IdentityStore() as store:
        first = store.create_identity("human", handle="alice")
        assert identity.UID_PATTERN.match(first.uid)
        assert len(first.uid) == 16
        assert first.uid == first.uid.upper()
        assert first.kind == "human"
        assert first.status == "active"

        second = store.create_identity("agent", handle="bob", framework="shepherd")
        assert second.uid != first.uid

        # uid 是主键：同号再建 = 显式失败（不覆盖既有身份）
        with pytest.raises(IdentityStoreError, match="uid 已存在"):
            store.create_identity("human", uid=first.uid, handle="alice2")

        # handle 全局唯一（部分唯一索引：空 handle 不算占用）
        with pytest.raises(IdentityStoreError, match="handle 已被占用"):
            store.create_identity("human", handle="alice")

        bare1 = store.create_identity("human")  # 无 handle 合法
        bare2 = store.create_identity("human")
        assert bare1.uid != bare2.uid


def test_uid_immutable_across_upsert():
    with IdentityStore() as store:
        created = store.create_identity("agent", handle="sheep", display_name="旧名")
        again = store.upsert_identity(
            created.uid, kind="agent", handle="sheep", display_name="新名", framework="shepherd"
        )
        assert again.uid == created.uid
        assert again.display_name == "新名"
        assert again.uid == store.get_identity(created.uid).uid
        assert store.connection.execute("SELECT COUNT(*) c FROM identities").fetchone()["c"] == 1


def test_invalid_uid_shape_is_loud():
    with IdentityStore() as store:
        with pytest.raises(identity.IdentityError):
            store.create_identity("human", uid="not-a-uid")
        with pytest.raises(IdentityStoreError, match="kind"):
            store.create_identity("robot")
        with pytest.raises(IdentityStoreError, match="status"):
            store.set_status("A" * 16, "gone")


# ── account_bindings ──────────────────────────────────────────────────


def test_bind_lookup_list_and_soft_delete():
    with IdentityStore() as store:
        uid = _make_uid(store, "alice")
        binding = store.bind("feishu", "union_id", "on_alice", uid, label="飞书")
        assert binding.uid == uid
        assert binding.scope == "tenant"
        assert binding.revoked is False

        assert store.lookup_binding("feishu", "union_id", "on_alice").uid == uid
        assert [b.external_id for b in store.list_bindings(uid)] == ["on_alice"]

        assert store.unbind("feishu", "union_id", "on_alice") is True
        assert store.unbind("feishu", "union_id", "on_alice") is False  # 已经是死的

        # 软删：查不到活行，但行还在（历史消息归属靠它）
        assert store.lookup_binding("feishu", "union_id", "on_alice") is None
        revoked = store.lookup_binding("feishu", "union_id", "on_alice", include_revoked=True)
        assert revoked.revoked is True and revoked.revoked_at
        assert store.list_bindings(uid) == []
        assert len(store.list_bindings(uid, include_revoked=True)) == 1


def test_bind_is_idempotent_for_same_uid():
    with IdentityStore() as store:
        uid = _make_uid(store, "alice")
        first = store.bind("feishu", "open_id", "ou_1", uid)
        second = store.bind("feishu", "open_id", "ou_1", uid)
        assert first.created_at == second.created_at
        assert (
            store.connection.execute("SELECT COUNT(*) c FROM account_bindings").fetchone()["c"] == 1
        )


def test_rebind_requires_allow_move_and_keeps_history():
    with IdentityStore() as store:
        alice = _make_uid(store, "alice")
        bob = _make_uid(store, "bob")
        store.bind("web", "username", "alice", alice)

        # 默认拒绝（弱标识不自动合并）
        with pytest.raises(BindingConflict, match="allow_move"):
            store.bind("web", "username", "alice", bob)
        # 拒绝时必须什么都没改
        assert store.lookup_binding("web", "username", "alice").uid == alice

        moved = store.bind("web", "username", "alice", bob, allow_move=True)
        assert moved.uid == bob
        assert store.lookup_binding("web", "username", "alice").uid == bob
        # 旧归属仍在：历史表有一行指向 alice
        history = store.binding_history("web", "username", "alice")
        assert len(history) == 1
        assert history[0]["uid"] == alice
        assert history[0]["reason"] == "move"
        # 活行仍只有一条（PK 决定同一键不可能有两条活行）
        rows = store.connection.execute(
            "SELECT COUNT(*) c FROM account_bindings"
            " WHERE channel='web' AND claim='username' AND external_id='alice'"
        ).fetchone()["c"]
        assert rows == 1


def test_unbind_then_same_uid_rebinds_without_move():
    with IdentityStore() as store:
        uid = _make_uid(store, "alice")
        store.bind("feishu", "open_id", "ou_1", uid)
        store.unbind("feishu", "open_id", "ou_1")
        again = store.bind("feishu", "open_id", "ou_1", uid)  # 不需 allow_move
        assert again.uid == uid and again.revoked is False


def test_bind_requires_existing_identity():
    with IdentityStore() as store, pytest.raises(IdentityStoreError, match="不在账本里"):
        store.bind("feishu", "open_id", "ou_x", "A" * 16)


def test_scope_defaults_by_claim():
    with IdentityStore() as store:
        uid = _make_uid(store, "alice")
        assert claim_scope("union_id") == "tenant"
        assert claim_scope("open_id") == "app"
        assert claim_scope("username") == "local"
        assert claim_scope("something_new") == "app"
        assert store.bind("feishu", "union_id", "on_1", uid).scope == "tenant"
        assert store.bind("web", "username", "alice", uid).scope == "local"
        with pytest.raises(IdentityStoreError, match="scope"):
            store.bind("web", "username", "alice2", uid, scope="galaxy")


def test_foreign_key_guard_rejects_dangling_binding():
    with IdentityStore() as store:
        uid = _make_uid(store, "alice")
        with pytest.raises(sqlite3.IntegrityError):
            store.connection.execute(
                "INSERT INTO account_bindings"
                " (channel, claim, external_id, uid, scope, label, created_by,"
                "  created_at, updated_at, revoked_at)"
                " VALUES ('feishu','open_id','ou_zzz','ZZZZZZZZZZZZZZZZ','app','','',"
                "         'now','now',NULL)"
            )
        assert store.list_bindings(uid) == []


# ── identity_unresolved ───────────────────────────────────────────────


def test_unresolved_hits_accumulate():
    with IdentityStore() as store:
        assert store.record_unresolved("feishu", "open_id", "ou_ghost") == 1
        assert store.record_unresolved("feishu", "open_id", "ou_ghost") == 2
        assert store.record_unresolved("feishu", "open_id", "ou_ghost") == 3
        rows = store.list_unresolved()
        assert len(rows) == 1
        assert rows[0]["hits"] == 3
        assert rows[0]["first_seen"] and rows[0]["last_seen"]


# ── 存量导入 ──────────────────────────────────────────────────────────


def _write_profile(root, name: str, payload: dict | None) -> None:
    directory = os.path.join(root, name)
    os.makedirs(directory, exist_ok=True)
    if payload is None:
        return
    with open(os.path.join(directory, identity.AGENT_FILE_NAME), "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)


def test_import_agent_profiles_is_idempotent(tmp_path, monkeypatch):
    profiles = tmp_path / "profiles"
    uid_a = identity.mint_uid()
    uid_b = identity.mint_uid()
    _write_profile(profiles, "alpha", {"uid": uid_a, "handle": "alpha-a", "display_name": "甲"})
    _write_profile(profiles, "beta", {"uid": uid_b, "handle": "beta-b", "framework": "flute"})
    _write_profile(profiles, "gamma", None)  # 未注册：没有 agent.json
    _write_profile(profiles, "delta", {"handle": "delta-d"})  # 无 uid
    monkeypatch.setenv("SHEPHERD_PROFILES_DIR", str(profiles))

    report = import_agent_profiles(str(profiles))
    assert report["identities"] == 2
    assert report["aliases"] == 2
    assert {why for _, why in report["skipped"]} == {"未注册（无 uid）"}

    with IdentityStore() as store:
        assert store.get_identity(uid_a).handle == "alpha-a"
        assert store.get_identity(uid_b).framework == "flute"
        assert store.lookup_legacy_alias("shepherd", "alpha") == uid_a
        assert store.lookup_legacy_alias("flute", "beta") == uid_b
        counts = store.connection.execute("SELECT COUNT(*) c FROM identities").fetchone()["c"]
        aliases = store.connection.execute(
            "SELECT COUNT(*) c FROM identity_legacy_aliases"
        ).fetchone()["c"]
    assert counts == 2 and aliases == 2

    # 重复执行：不新增行、不报错
    second = import_agent_profiles(str(profiles))
    assert second["identities"] == 2
    with IdentityStore() as store:
        assert store.connection.execute("SELECT COUNT(*) c FROM identities").fetchone()["c"] == 2
        assert (
            store.connection.execute("SELECT COUNT(*) c FROM identity_legacy_aliases").fetchone()[
                "c"
            ]
            == 2
        )


def test_import_tolerates_broken_agent_json(tmp_path):
    profiles = tmp_path / "profiles"
    _write_profile(profiles, "broken", None)
    with open(os.path.join(profiles, "broken", identity.AGENT_FILE_NAME), "w") as fh:
        fh.write("{not json")
    report = import_agent_profiles(str(profiles))
    assert report["identities"] == 0
    assert "读不了" in report["skipped"][0][1]


# ── 持久化 ────────────────────────────────────────────────────────────


def test_data_survives_close_and_reopen(identity_db):
    with IdentityStore() as store:
        uid = store.create_identity("human", handle="alice").uid
        store.bind("feishu", "union_id", "on_alice", uid)
        store.record_unresolved("web", "username", "ghost")
    with IdentityStore() as store:
        assert store.get_identity(uid).handle == "alice"
        assert store.lookup_binding("feishu", "union_id", "on_alice").uid == uid
        assert store.list_unresolved()[0]["hits"] == 1
