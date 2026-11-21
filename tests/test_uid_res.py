"""UIDRes 统一解析测试 · Unified identity resolution tests.

覆盖（卡片 §交付.5，设计 §十）：
- 七条解析路径：uid / handle / 强 claim / 弱 claim / legacy 别名 / 未识别 / 创建
- 同一人两条 claim ⇒ 同一 uid；弱 claim 不自动合并（两个 local claim ⇒ 两个 uid）
- 未识别 ⇒ 消息不丢（返回 None 不抛错）+ unresolved 累加 hits
- allow_create 幂等（并发同 claim 只建一个 uid）
- 关闭 DB 重开数据仍在
"""

from __future__ import annotations

import json
import os
import threading

import pytest

from shepherd import identity
from shepherd.identity_store import IdentityStore
from shepherd.uid_res import ResolveResult, UIDRes, resolve


@pytest.fixture(autouse=True)
def identity_db(tmp_path, monkeypatch):
    """每个用例一个独立身份库 + 空 profiles 目录（不读真实部署）."""
    path = tmp_path / "identity" / "identity.db"
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(path))
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    monkeypatch.setenv("SHEPHERD_PROFILES_DIR", str(profiles))
    return str(path)


def _seed(human_handle: str = "alice") -> str:
    with IdentityStore() as store:
        return store.create_identity("human", handle=human_handle).uid


# ── 七条路径 ──────────────────────────────────────────────────────────


def test_uid_passthrough():
    uid = _seed()
    result = resolve("feishu", [("open_id", uid)])
    assert result.matched_by == "uid"
    assert result.uid == uid
    assert result.created is False
    assert result.channel == "feishu"
    assert result.claim == "open_id"
    assert result.external_id == uid


def test_resolve_by_handle():
    uid = _seed("alice")
    result = resolve("web", [("username", "alice")])
    assert (result.uid, result.matched_by, result.claim) == (uid, "handle", "username")


def test_resolve_by_strong_claim_then_weak_claim_same_person():
    """同一人：union_id（tenant）与 open_id（app）都绑到同一个 uid."""
    with IdentityStore() as store:
        uid = store.create_identity("human", handle="alice").uid
        store.bind("feishu", "union_id", "on_alice", uid)
        store.bind("feishu", "open_id", "ou_alice", uid)

    strong = resolve("feishu", [("union_id", "on_alice"), ("open_id", "ou_alice")])
    assert (strong.uid, strong.matched_by, strong.claim) == (uid, "binding", "union_id")

    # 换了个应用 ⇒ 只有 open_id，也解析到同一个人
    weak = resolve("feishu", [("open_id", "ou_alice")])
    assert (weak.uid, weak.matched_by, weak.claim) == (uid, "binding", "open_id")


def test_strong_claim_wins_over_weak_even_if_weak_points_elsewhere():
    """强 claim 命中即停：弱 claim 不会盖掉强 claim 的归属."""
    with IdentityStore() as store:
        alice = store.create_identity("human", handle="alice").uid
        bob = store.create_identity("human", handle="bob").uid
        store.bind("feishu", "union_id", "on_alice", alice)
        store.bind("feishu", "open_id", "ou_stale", bob)
    result = resolve("feishu", [("union_id", "on_alice"), ("open_id", "ou_stale")])
    assert result.uid == alice


def test_weak_claims_do_not_auto_merge():
    """两个 local claim（不同用户名）⇒ 两个 uid，绝不自动合并."""
    first = resolve("web", [("username", "alice")], allow_create=True)
    second = resolve("web", [("username", "alice2")], allow_create=True)
    assert first.created and second.created
    assert first.uid != second.uid
    assert resolve("web", [("username", "alice")]).uid == first.uid
    assert resolve("web", [("username", "alice2")]).uid == second.uid


def test_legacy_alias_path(tmp_path):
    profiles = tmp_path / "profiles"
    os.makedirs(profiles / "alpha")
    uid = identity.mint_uid()
    with open(profiles / "alpha" / identity.AGENT_FILE_NAME, "w", encoding="utf-8") as fh:
        json.dump({"uid": uid, "handle": "alpha-a"}, fh)
    with IdentityStore() as store:
        store.import_agent_profiles(str(profiles))
    result = resolve("flute", [("agent_id", "shepherd:alpha")])
    assert (result.uid, result.matched_by) == (uid, "legacy_alias")
    assert result.external_id == "shepherd:alpha"


def test_unresolved_returns_none_and_accumulates_hits():
    first = resolve("feishu", [("open_id", "ou_ghost")])
    second = resolve("feishu", [("open_id", "ou_ghost")])
    # 消息不丢：不抛错，返回「匿名」结果，调用方继续处理
    assert first.uid is None and first.anonymous is True
    assert second.uid is None and second.matched_by is None
    assert first.external_id == "ou_ghost"
    with IdentityStore() as store:
        rows = store.list_unresolved()
        assert len(rows) == 1
        assert rows[0]["hits"] == 2


def test_unresolved_does_not_mint_without_allow_create():
    result = resolve("feishu", [("open_id", "ou_new")])
    assert result.uid is None
    with IdentityStore() as store:
        assert store.list_identities() == []


def test_allow_create_mints_uid_and_binds_primary_claim():
    result = resolve("feishu", [("union_id", "on_new"), ("open_id", "ou_new")], allow_create=True)
    assert result.created is True
    assert result.matched_by == "created"
    assert identity.UID_PATTERN.match(result.uid)
    with IdentityStore() as store:
        assert store.get_identity(result.uid).kind == "human"
        assert store.lookup_binding("feishu", "union_id", "on_new").uid == result.uid
        # 同一次事件里的次级 claim 也落账（换应用仍认得出）
        assert store.lookup_binding("feishu", "open_id", "ou_new").uid == result.uid


def test_allow_create_is_idempotent():
    first = resolve("feishu", [("union_id", "on_x")], allow_create=True)
    second = resolve("feishu", [("union_id", "on_x")], allow_create=True)
    assert first.created is True
    assert second.created is False
    assert second.matched_by == "binding"
    assert first.uid == second.uid
    with IdentityStore() as store:
        assert store.connection.execute("SELECT COUNT(*) c FROM identities").fetchone()["c"] == 1
        assert (
            store.connection.execute("SELECT COUNT(*) c FROM account_bindings").fetchone()["c"] == 1
        )


def test_allow_create_does_not_steal_existing_secondary_claim():
    """次级 claim 已解绑 ⇒ 不自动重建（弱标识不自动合并）."""
    with IdentityStore() as store:
        other = store.create_identity("human", handle="other").uid
        store.bind("feishu", "open_id", "ou_taken", other)
        store.unbind("feishu", "open_id", "ou_taken")
    result = resolve(
        "feishu", [("union_id", "on_fresh"), ("open_id", "ou_taken")], allow_create=True
    )
    assert result.created is True
    with IdentityStore() as store:
        assert store.lookup_binding("feishu", "union_id", "on_fresh").uid == result.uid
        # ou_taken 仍是「已解绑」状态，没被新号悄悄抢走
        assert store.lookup_binding("feishu", "open_id", "ou_taken") is None
        archived = store.lookup_binding("feishu", "open_id", "ou_taken", include_revoked=True)
        assert archived.uid == other and archived.revoked is True


def test_allow_create_refuses_revoked_primary_claim():
    """主 claim 已解绑 ⇒ 不自动建号（还是一条未识别 + 审计行，等人工确认）."""
    with IdentityStore() as store:
        other = store.create_identity("human", handle="other").uid
        store.bind("web", "username", "alice", other)
        store.unbind("web", "username", "alice")
    result = resolve("web", [("username", "alice")], allow_create=True)
    assert result.uid is None
    assert result.created is False
    assert result.anonymous is True
    with IdentityStore() as store:
        assert len(store.list_identities()) == 1  # 没有铸第二个号
        assert len(store.binding_history("web", "username", "alice")) == 1
        assert store.list_unresolved()[0]["hits"] == 1


def test_allow_create_with_taken_handle_falls_back_to_no_handle():
    _seed("alice")
    result = resolve("web", [("username", "someone")], allow_create=True, handle="alice")
    assert result.uid is not None and result.created is True
    with IdentityStore() as store:
        assert store.get_identity(result.uid).handle == ""


# ── 并发 ──────────────────────────────────────────────────────────────


def test_concurrent_allow_create_single_uid(identity_db):
    """并发同 claim：只建一个 uid（单铸币权 + BEGIN IMMEDIATE）."""
    with IdentityStore(identity_db):  # 先把表建好，避免并发 DDL 相撞
        pass

    workers = 8
    barrier = threading.Barrier(workers)
    results: list[ResolveResult] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def run() -> None:
        try:
            with UIDRes(db_path=identity_db, busy_timeout_ms=15000) as resolver:
                barrier.wait(timeout=10)
                outcome = resolver.resolve("feishu", [("union_id", "on_race")], allow_create=True)
                with lock:
                    results.append(outcome)
        except BaseException as exc:  # noqa: BLE001 - 线程里捕获后主线程断言
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=run, daemon=True) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert not errors, errors
    assert len(results) == workers
    assert {r.uid for r in results} == {results[0].uid}
    # 恰好一个赢家建了号
    assert sum(1 for r in results if r.created) == 1
    with IdentityStore(identity_db) as store:
        assert store.connection.execute("SELECT COUNT(*) c FROM identities").fetchone()["c"] == 1
        assert (
            store.connection.execute("SELECT COUNT(*) c FROM account_bindings").fetchone()["c"] == 1
        )


# ── 持久化 / 入参 ─────────────────────────────────────────────────────


def test_resolution_survives_reopen(identity_db):
    created = resolve("feishu", [("union_id", "on_persist")], allow_create=True)
    with IdentityStore(identity_db):
        pass  # 触发一次冷启动的建表路径
    again = resolve("feishu", [("union_id", "on_persist")])
    assert again.uid == created.uid and again.matched_by == "binding"


def test_claims_validation_is_loud():
    with UIDRes() as resolver:
        with pytest.raises(Exception, match="claims"):
            resolver.resolve("feishu", [])
        with pytest.raises(Exception, match="claims"):
            resolver.resolve("feishu", "ou_1")
        with pytest.raises(Exception, match="二元组"):
            resolver.resolve("feishu", [("open_id", "ou_1", "extra")])
        with pytest.raises(Exception, match="channel"):
            resolver.resolve("", [("open_id", "ou_1")])


def test_empty_claim_values_are_skipped():
    uid = _seed()
    result = resolve("feishu", [("union_id", ""), ("open_id", uid)])
    assert (result.uid, result.claim) == (uid, "open_id")
