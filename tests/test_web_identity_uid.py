"""网页入口改 uid · P2-B2 验收测试。

覆盖（卡片 §交付.5 / §验收）：

1. 新库自动带 ``web_users.uid`` 列（``NOT NULL DEFAULT ''``）
2. 老库迁移：``ALTER TABLE`` 后 ``uid`` 为空、不报错、存量行可读
3. 登录（``ensure_uid``）后：``uid`` 是 16 位、``web_users.uid`` 被写入、
   绑定存在（``feishu/union_id``、``feishu/open_id``、``web/username`` → 同一 uid）
4. 重复登录幂等：uid 不变、绑定不重复
5. 纯 Web 用户（``identity_id`` 为空）也能建号 —— 只建 ``web/username`` 一条绑定
6. ``convapi._principal`` 返回 uid；uid 为空时回落旧 ``identity_id``（双读）
7. ``local`` claim 不许被当成全局 uid（``binding_only``）
8. 写入只写 ``uid``：``identity_id`` / 用户名不被改写
9. 没有飞书凭据时 ``feishu_union_id`` 返回空串、不发请求、不抛
"""

from __future__ import annotations

import asyncio
import sqlite3

import pytest
from aiohttp.test_utils import make_mocked_request

from shepherd import identity
from shepherd.identity_store import IdentityStore
from shepherd.plugins.platforms.web import identity_link
from shepherd.plugins.platforms.web.auth import AuthStore, User
from shepherd.plugins.platforms.web.convapi import _principal
from shepherd.plugins.platforms.web.identity_link import ensure_uid, resolve_uid

OPEN_ID = "ou_test_user_a"
UNION_ID = "on_test_user_a"


@pytest.fixture(autouse=True)
def identity_db(tmp_path, monkeypatch):
    """每个用例一个独立身份库 + 空 profiles 目录（不读真实部署）。"""
    path = tmp_path / "identity" / "identity.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(path))
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    monkeypatch.setenv("SHEPHERD_PROFILES_DIR", str(profiles))
    identity_link._UNION_CACHE.clear()  # noqa: SLF001 - 测试隔离要清进程缓存
    return str(path)


@pytest.fixture()
def store(tmp_path):
    return AuthStore(str(tmp_path / "web.db"))


@pytest.fixture()
def no_feishu_network(monkeypatch):
    """把 union_id 中转钉成「拿不到」——测试绝不连真实飞书。"""

    async def _none(*_args, **_kwargs):
        return ""

    monkeypatch.setattr(identity_link, "feishu_union_id", _none)
    return _none


def _bindings(uid: str) -> set[tuple[str, str, str]]:
    with IdentityStore() as s:
        return {(b.channel, b.claim, b.external_id) for b in s.list_bindings(uid)}


def _uid_column(path: str) -> dict:
    conn = sqlite3.connect(path)
    try:
        # PRAGMA 返回 (cid, name, type, notnull, dflt_value, pk)
        return {r[1]: {"notnull": r[3], "default": r[4]} for r in conn.execute("PRAGMA table_info(web_users)")}
    finally:
        conn.close()


# ── 1. 新库自动加列 ────────────────────────────────────────────────────


def test_new_db_has_uid_column(store):
    columns = _uid_column(store.path)
    assert "uid" in columns
    assert columns["uid"]["notnull"] == 1
    assert str(columns["uid"]["default"]).strip("'\"") == ""


def test_new_user_starts_with_empty_uid(store):
    store.create_user("alice", "s3cret-pass")
    assert store.get_user("alice")["uid"] == ""


# ── 2. 老库迁移 ────────────────────────────────────────────────────────


def test_old_db_migration_adds_uid_without_error(tmp_path):
    """P2-B2 之前的库：没有 uid 列。打开时只加列，存量行 uid 为空。"""
    path = str(tmp_path / "old" / "web.db")
    (tmp_path / "old").mkdir()
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE web_users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            pw_salt TEXT NOT NULL,
            pw_hash TEXT NOT NULL,
            flute_agent TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            disabled INTEGER NOT NULL DEFAULT 0,
            must_set_password INTEGER NOT NULL DEFAULT 0,
            setup_hash TEXT NOT NULL DEFAULT '',
            identity_id TEXT NOT NULL DEFAULT ''
        );
        """
    )
    conn.execute(
        "INSERT INTO web_users(username, pw_salt, pw_hash, created_at, identity_id) "
        "VALUES ('legacy', 'aa', 'bb', 1.0, ?)",
        (OPEN_ID,),
    )
    conn.commit()
    conn.close()

    store = AuthStore(path)  # 迁移在这里发生；不应抛错

    columns = _uid_column(path)
    assert "uid" in columns
    row = store.get_user("legacy")
    assert row is not None
    assert row["uid"] == ""
    assert row["identity_id"] == OPEN_ID  # 旧数据不动


# ── 3/4. 登录解析 + 幂等 ───────────────────────────────────────────────


def test_login_writes_uid_and_bindings(store, monkeypatch):
    async def _union(_open_id, **_kwargs):
        return UNION_ID

    monkeypatch.setattr(identity_link, "feishu_union_id", _union)
    store.create_user("mumuian", "s3cret-pass")
    store.set_identity("mumuian", OPEN_ID)

    uid = asyncio.run(ensure_uid(store, "mumuian"))

    assert identity.is_uid(uid) and len(uid) == 16
    assert store.get_user("mumuian")["uid"] == uid
    # 同一个人：union_id（tenant）与 open_id（app）都指向同一个 uid
    assert _bindings(uid) == {
        ("feishu", "union_id", UNION_ID),
        ("feishu", "open_id", OPEN_ID),
        ("web", "username", "mumuian"),
    }


def test_repeat_login_is_idempotent(store, monkeypatch):
    calls = []

    async def _union(open_id, **_kwargs):
        calls.append(open_id)
        return UNION_ID

    monkeypatch.setattr(identity_link, "feishu_union_id", _union)
    store.create_user("mumuian", "s3cret-pass")
    store.set_identity("mumuian", OPEN_ID)

    first = asyncio.run(ensure_uid(store, "mumuian"))
    second = asyncio.run(ensure_uid(store, "mumuian"))

    assert first == second
    assert len(calls) == 1  # 第二次直接读 uid，不再解析
    assert len(_bindings(first)) == 3  # 绑定不重复


def test_login_through_verify_sees_uid(store):
    """登录读路径（AuthStore.verify / get_session）带回 uid。"""
    store.create_user("alice", "s3cret-pass")
    uid = identity.mint_uid()
    assert store.set_uid("alice", uid) is True

    user = store.verify("alice", "s3cret-pass")
    assert user is not None and user.uid == uid
    assert user.identity_key == uid

    token = store.new_session(user.id)
    session_user = store.get_session(token)
    assert session_user is not None and session_user.uid == uid


# ── 5. 纯 Web 用户（无飞书） ───────────────────────────────────────────


def test_pure_web_user_gets_uid(store, no_feishu_network):
    store.create_user("bob", "s3cret-pass")

    uid = asyncio.run(ensure_uid(store, "bob"))

    assert identity.is_uid(uid) and len(uid) == 16
    assert store.get_user("bob")["uid"] == uid
    assert _bindings(uid) == {("web", "username", "bob")}


def test_pure_web_user_without_network_call(store, monkeypatch):
    """``identity_id`` 为空 ⇒ 不去飞书换 union_id。"""
    called = []

    async def _union(*_a, **_kw):
        called.append(1)
        return ""

    monkeypatch.setattr(identity_link, "feishu_union_id", _union)
    store.create_user("carol", "s3cret-pass")
    asyncio.run(ensure_uid(store, "carol"))
    assert called == []


# ── 6. principal ──────────────────────────────────────────────────────


def test_principal_returns_uid():
    uid = identity.mint_uid()
    request = make_mocked_request("GET", "/api/v1/conversations")
    request["user"] = User(id=1, username="mumuian", identity_id=OPEN_ID, uid=uid)

    assert _principal(request) == ("admin", uid)


def test_principal_falls_back_to_legacy_identity():
    """双读：uid 还没解析出来的老会话仍按旧键认。顺序 uid → identity_id → username。"""
    request = make_mocked_request("GET", "/api/v1/conversations")
    request["user"] = User(id=1, username="mumuian", identity_id=OPEN_ID, uid="")
    assert _principal(request) == ("admin", OPEN_ID)

    request["user"] = User(id=2, username="bob", identity_id="", uid="")
    assert _principal(request) == ("admin", "bob")


def test_anonymous_principal_is_none():
    assert _principal(make_mocked_request("GET", "/api/v1/conversations")) is None


# ── 7. local claim 不直通全局命名空间 ─────────────────────────────────


def test_username_that_looks_like_uid_is_not_passthrough(store, no_feishu_network):
    """用户名恰好是 16 位 Crockford Base32 ⇒ 也必须建自己的号，不能直通。"""
    looks_like_uid = identity.mint_uid()
    store.create_user(looks_like_uid, "s3cret-pass")

    uid = resolve_uid(looks_like_uid)

    assert identity.is_uid(uid)
    assert uid != looks_like_uid
    assert _bindings(uid) == {("web", "username", looks_like_uid)}


# ── 8. 写入只写 uid ───────────────────────────────────────────────────


def test_set_uid_leaves_legacy_columns_alone(store):
    store.create_user("dave", "s3cret-pass")
    store.set_identity("dave", OPEN_ID)
    uid = identity.mint_uid()

    assert store.set_uid("dave", uid) is True
    assert store.set_uid("dave", "   ") is False     # 空 uid 拒绝（不许抹掉归属）
    assert store.set_uid("nobody", uid) is False

    row = store.get_user("dave")
    assert row["username"] == "dave"
    assert row["identity_id"] == OPEN_ID


# ── 9. union_id 中转失败也不挡登录 ────────────────────────────────────


def test_feishu_union_id_without_credentials_returns_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.delenv("SHEPHERD_PROFILE", raising=False)
    monkeypatch.delenv("FEISHU_APP_ID", raising=False)
    monkeypatch.delenv("FEISHU_APP_SECRET", raising=False)

    assert asyncio.run(identity_link.feishu_union_id(OPEN_ID)) == ""
    assert asyncio.run(identity_link.feishu_union_id("on_not_an_open_id")) == ""


def test_login_survives_union_lookup_failure(store, no_feishu_network):
    """union_id 拿不到 ⇒ 用 open_id 建号，登录照常拿到 uid。"""
    store.create_user("erin", "s3cret-pass")
    store.set_identity("erin", OPEN_ID)

    uid = asyncio.run(ensure_uid(store, "erin"))

    assert identity.is_uid(uid)
    assert store.get_user("erin")["uid"] == uid
    assert _bindings(uid) == {
        ("feishu", "open_id", OPEN_ID),
        ("web", "username", "erin"),
    }


# ── 10. 上行/读路：Web 写 uid，旧键只做双读别名 ─────────────────────────


def test_say_payload_writes_uid_and_carries_legacy_aliases():
    """上行写 uid（同一人经 Web / 飞书 ⇒ 同一段会话），旧键只进别名。"""
    from shepherd.plugins.platforms.web.server import _say_payload

    uid = identity.mint_uid()
    raw = _say_payload(
        User(id=1, username="mumuian", identity_id=OPEN_ID, uid=uid),
        "你好",
        "shepherd",
        "shepherd",
    )
    assert raw["user_id"] == uid
    assert raw["identity_aliases"] == [OPEN_ID, "mumuian"]
    assert raw["content"] == "你好" and raw["tab"] == "shepherd"


def test_say_payload_falls_back_when_uid_missing():
    """uid 还没解析出来的老账户：still works，写旧键（双读期兼容分支）。"""
    from shepherd.plugins.platforms.web.server import _say_payload

    raw = _say_payload(User(id=1, username="bob", identity_id="", uid=""), "hi", "s", "s")
    assert raw["user_id"] == "bob"
    assert raw["identity_aliases"] == []


def test_identity_keys_order():
    from shepherd.plugins.platforms.web.server import _canonical_user, _identity_keys

    uid = identity.mint_uid()
    assert _identity_keys(User(id=1, username="mumuian", identity_id=OPEN_ID, uid=uid)) == [
        uid,
        OPEN_ID,
        "mumuian",
    ]
    # 重复值不重复（identity_id 恰好等于用户名时）
    assert _identity_keys(User(id=2, username="same", identity_id="same", uid="")) == ["same"]
    assert _canonical_user(None) == ""
    assert _canonical_user(User(id=3, username="bob", identity_id="", uid="")) == "bob"


def test_web_adapter_carries_aliases_into_inbound_message():
    from shepherd.plugins.platforms.web.adapter import WebAdapter

    uid = identity.mint_uid()
    msg = asyncio.run(
        WebAdapter().extract_message(
            {
                "content": "你好",
                "session": "shepherd",
                "user_id": uid,
                "identity_aliases": [OPEN_ID, "mumuian"],
            }
        )
    )
    assert msg.user_id == uid
    assert msg.identity_aliases == [OPEN_ID, "mumuian"]


def test_agent_history_double_reads_legacy_session(monkeypatch):
    """uid 查不到会话 ⇒ 回落旧 open_id 的历史会话（老 6 条 Web 消息仍可读）。"""
    from shepherd.plugins.platforms.web import server as web_server

    class _FakeSM:
        def __init__(self) -> None:
            self.bound = {OPEN_ID: "sess-old"}
            self.loaded: list[str] = []

        def bound_session(self, user):
            return self.bound.get(user, "")

        def current_session_id(self, user, chat_id):
            return ""

        def load_messages(self, sid, limit):
            self.loaded.append(sid)
            return [{"role": "user", "content": "老消息", "origin": "web"}]

    class _FakeGateway:
        def __init__(self) -> None:
            self.session_manager = _FakeSM()

    # 不碰真实 runtime.db
    monkeypatch.setattr(web_server, "_latest_web_session_id", lambda _u: "")

    uid = identity.mint_uid()
    gw = _FakeGateway()
    msgs = asyncio.run(
        web_server._agent_history(gw, uid, "web:shepherd", 10, None, legacy_users=(OPEN_ID,))
    )
    assert [m["content"] for m in msgs] == ["老消息"]
    assert gw.session_manager.loaded == ["sess-old"]
