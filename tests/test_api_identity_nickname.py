"""#386 · 身份可写占位展示名（nickname）+ 读面投影 + ``PATCH /v1/identities/{uid}``。

真源：``docs/contracts/api-v1.yaml``、``docs/design/unified-uid.md``、
``docs/design/agent-ownership.md``、``docs/ADR.md``。

验收面：

1. ``PATCH /v1/identities/{uid}``：本人改自己 / active owner 改自己的 agent；
   非 owner、其他 agent、被拒（403）；未知 / 形状不对 / 账本缺失 ⇒ 404
   ``identity_not_found``（不创建身份）；未认证 401。
2. 校验：只认 ``{"nickname": str}``（未知字段 400）；trim；≤80 字符；不得含
   控制字符 / 换行；不得等于 uid；``""`` 清除。失败一律 400 ``invalid_argument``。
3. 持久化只写 ``identities.nickname``（+ ``updated_at``）：``display_name`` /
   ``handle`` / ``kind`` / ``status`` 与归属关系一律不动；``upsert_identity``
   不会把 nickname 覆盖回空。
4. 读面：``GET /v1/identities/{uid}`` 与 ``POST /v1/identities/resolve`` 每项都带
   ``nickname``（含 ``exists:false`` 最小投影），``owner_uid`` /
   ``owner_display_name`` / ``display_name`` / ``handle`` 不回归。
5. 老库（缺 ``nickname`` 列）：只读路由不建库 / 不 ALTER（读到空串）；写路由自愈
   加列后读写正确。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, cast

import pytest
from _api_world import World

from shepherd.identity_store import IdentityStore, get_identity_db_path, normalize_nickname

AGENT = "AGENTA0000000001"
AGENT2 = "AGENTB0000000001"
OWNER = "MASTER0000000001"
OTHER_HUMAN = "RANGER0000000001"
HUMAN = "PERSNA0000000001"
UNKNOWN = "GHSTYA0000000001"


# ── fixtures ──────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def identity_db(tmp_path, monkeypatch):
    """每个用例一个独立身份账本（绝不落进真实 ``~/.shepherd``）。"""
    path = tmp_path / "identity" / "identity.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(path))
    with IdentityStore(str(path)):
        pass
    return str(path)


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path / "world")
    try:
        yield w
    finally:
        w.close()


# ── helpers ───────────────────────────────────────────────────────────


def _human_token(world: World, uid: str = OTHER_HUMAN) -> str:
    return world.mint(uid, kind="human")


def _agent_token(world: World, uid: str = AGENT, *, owner: str = OWNER) -> str:
    return world.mint(uid, kind="agent", binding_owner=owner)


def _ensure_identity(uid: str, kind: str, display_name: str = "", handle: str = "") -> None:
    with IdentityStore() as store:
        if store.get_identity(uid) is None:
            store.create_identity(kind, uid=uid, display_name=display_name, handle=handle)


def _set_display_name(uid: str, name: str) -> None:
    conn = sqlite3.connect(get_identity_db_path())
    try:
        conn.execute("UPDATE identities SET display_name = ? WHERE uid = ?", (name, uid))
        conn.commit()
    finally:
        conn.close()


def _detail(world: World, uid: str, token: str):
    return world.get(f"/v1/identities/{uid}", token=token)


def _resolve(world: World, token: str, uids: list[str]):
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
    }
    return world.app.handle(
        "POST",
        "/v1/identities/resolve",
        headers,
        json.dumps({"uids": uids}, ensure_ascii=False).encode("utf-8"),
    )


def _patch(
    world: World,
    uid: str,
    token: str | None,
    *,
    body: Any = None,
    raw_body: bytes | None = None,
):
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if raw_body is not None:
        payload = raw_body
    else:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    return world.app.handle("PATCH", f"/v1/identities/{uid}", headers, payload)


def _row(uid: str) -> sqlite3.Row:
    conn = sqlite3.connect(get_identity_db_path())
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM identities WHERE uid = ?", (uid,)).fetchone()
    finally:
        conn.close()


def _columns() -> set[str]:
    conn = sqlite3.connect(get_identity_db_path())
    try:
        return {str(row[1]) for row in conn.execute("PRAGMA table_info(identities)")}
    finally:
        conn.close()


# ── 1. PATCH：本人 / owner / 被拒 / 未知 ─────────────────────────────────


def test_human_can_set_own_nickname_and_display_name_stays(world: World):
    token = _human_token(world, HUMAN)
    _ensure_identity(HUMAN, "human", display_name="IdP Name", handle="person@example.com")

    response = _patch(world, HUMAN, token, body={"nickname": "小胡"})

    assert response.status == 200, response.payload
    payload = response.payload
    assert payload["uid"] == HUMAN
    assert payload["nickname"] == "小胡"
    # display_name 是 IdP / enrollment 真源，本接口不改写它
    assert payload["display_name"] == "IdP Name"
    assert payload["handle"] == "person@example.com"
    row = _row(HUMAN)
    assert row["display_name"] == "IdP Name"
    assert row["handle"] == "person@example.com"
    assert row["nickname"] == "小胡"


def test_active_owner_can_rename_owned_agent(world: World):
    _agent_token(world, AGENT, owner=OWNER)
    _ensure_identity(OWNER, "human", display_name="Owner Display")
    _set_display_name(AGENT, "Agent Display")
    _set_display_name(OWNER, "Owner Display")
    owner_token = _human_token(world, OWNER)

    response = _patch(world, AGENT, owner_token, body={"nickname": "小工具"})

    assert response.status == 200, response.payload
    payload = response.payload
    assert payload["nickname"] == "小工具"
    assert payload["display_name"] == "Agent Display"
    # 归属字段不受影响
    assert payload["owner_uid"] == OWNER
    assert payload["owner_display_name"] == "Owner Display"


def test_non_owner_human_is_forbidden(world: World):
    _ensure_identity(AGENT, "agent", display_name="Agent Display")
    _agent_token(world, AGENT, owner=OWNER)
    stranger = _human_token(world, OTHER_HUMAN)

    response = _patch(world, AGENT, stranger, body={"nickname": "抢改名"})

    assert response.status == 403, response.payload
    assert response.payload["code"] == "forbidden"
    assert response.payload["details"]["reason"] == "identity_nickname_forbidden"
    assert _row(AGENT)["nickname"] == ""


def test_revoked_owner_binding_cannot_rename(world: World):
    _ensure_identity(AGENT, "agent", display_name="Agent Display")
    _agent_token(world, AGENT, owner=OWNER)
    world.bind_agent(AGENT, OWNER, status="revoked", revision=2)
    owner_token = _human_token(world, OWNER)

    response = _patch(world, AGENT, owner_token, body={"nickname": "Revoked"})

    assert response.status == 403, response.payload
    assert response.payload["details"]["reason"] == "identity_nickname_forbidden"
    assert _row(AGENT)["nickname"] == ""


def test_other_agent_and_human_default_to_self_only(world: World):
    _ensure_identity(AGENT, "agent", display_name="Agent Display")
    _ensure_identity(AGENT2, "agent", display_name="Other Agent")
    _agent_token(world, AGENT, owner=OWNER)
    other_agent_token = _agent_token(world, AGENT2, owner=OWNER)

    # 另一个 agent 改名本 agent ⇒ 403（owner 豁免只给 human）
    response = _patch(world, AGENT, other_agent_token, body={"nickname": "Cross"})
    assert response.status == 403, response.payload
    assert response.payload["details"]["reason"] == "identity_nickname_forbidden"

    # 人类不能改与己无关的另一个人类身份
    other_human = _ensure_identity(HUMAN, "human", display_name="Other Human")
    del other_human
    caller = _human_token(world, OTHER_HUMAN)
    response = _patch(world, HUMAN, caller, body={"nickname": "Not Mine"})
    assert response.status == 403, response.payload
    assert response.payload["details"]["reason"] == "identity_nickname_forbidden"


def test_unknown_identity_is_404_and_not_created(world: World):
    caller = _human_token(world)

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {caller}",
    }
    for uid in (UNKNOWN, "not-a-valid-uid"):
        response = world.app.handle(
            "PATCH",
            f"/v1/identities/{uid}",
            headers,
            json.dumps({"nickname": "Ghost"}).encode("utf-8"),
        )
        assert response.status == 404, response.payload
        assert response.payload["code"] == "identity_not_found"
        assert response.payload["details"]["reason"] == "identity_not_found"

    conn = sqlite3.connect(get_identity_db_path())
    try:
        rows = conn.execute("SELECT uid FROM identities WHERE uid = ?", (UNKNOWN,)).fetchall()
    finally:
        conn.close()
    assert rows == []


def test_unauthenticated_patch_is_401(world: World):
    _ensure_identity(HUMAN, "human", display_name="Human")

    response = _patch(world, HUMAN, None, body={"nickname": "Anon"})

    assert response.status == 401, response.payload
    assert _row(HUMAN)["nickname"] == ""


# ── 2. 校验 ────────────────────────────────────────────────────────────


def test_trim_and_empty_clear(world: World):
    token = _human_token(world, HUMAN)
    _ensure_identity(HUMAN, "human", display_name="IdP Name")

    response = _patch(world, HUMAN, token, body={"nickname": "  小明  "})
    assert response.status == 200, response.payload
    assert response.payload["nickname"] == "小明"

    cleared = _patch(world, HUMAN, token, body={"nickname": "   "})
    assert cleared.status == 200, cleared.payload
    assert cleared.payload["nickname"] == ""
    assert cleared.payload["display_name"] == "IdP Name"
    assert _row(HUMAN)["nickname"] == ""


def test_length_boundary_80_ok_81_rejected(world: World):
    token = _human_token(world, HUMAN)
    _ensure_identity(HUMAN, "human", display_name="Human")

    ok = _patch(world, HUMAN, token, body={"nickname": "a" * 80})
    assert ok.status == 200, ok.payload
    assert ok.payload["nickname"] == "a" * 80

    too_long = _patch(world, HUMAN, token, body={"nickname": "b" * 81})
    assert too_long.status == 400, too_long.payload
    assert too_long.payload["code"] == "invalid_argument"
    assert too_long.payload["details"]["reason"] == "nickname_too_long"
    assert _row(HUMAN)["nickname"] == "a" * 80


@pytest.mark.parametrize("bad", ["a\x00b", "a\nb", "a\rb", "a\tb", "a\x7fb"])
def test_control_characters_rejected(world: World, bad: str):
    token = _human_token(world, HUMAN)
    _ensure_identity(HUMAN, "human", display_name="Human")

    response = _patch(world, HUMAN, token, body={"nickname": bad})

    assert response.status == 400, response.payload
    assert response.payload["details"]["reason"] == "nickname_control_char"
    assert _row(HUMAN)["nickname"] == ""


def test_nickname_equal_to_uid_rejected(world: World):
    token = _human_token(world, HUMAN)
    _ensure_identity(HUMAN, "human", display_name="Human")

    for value in (HUMAN, f"  {HUMAN}  ", HUMAN.lower()):
        response = _patch(world, HUMAN, token, body={"nickname": value})
        assert response.status == 400, response.payload
        assert response.payload["details"]["reason"] == "nickname_equals_uid"
    assert _row(HUMAN)["nickname"] == ""


def test_body_shape_errors_and_unknown_fields(world: World):
    token = _human_token(world, HUMAN)
    _ensure_identity(HUMAN, "human", display_name="Human")

    unknown = _patch(
        world, HUMAN, token, body={"nickname": "ok", "display_name": "Spy"}
    )
    assert unknown.status == 400, unknown.payload
    assert unknown.payload["details"]["reason"] == "unknown_body_field"

    missing = _patch(world, HUMAN, token, body={})
    assert missing.status == 400, missing.payload
    assert missing.payload["details"]["reason"] == "nickname_required"

    not_string = _patch(world, HUMAN, token, body={"nickname": 123})
    assert not_string.status == 400, not_string.payload
    assert not_string.payload["details"]["reason"] == "nickname_not_string"
    assert _row(HUMAN)["nickname"] == ""


def test_missing_body_is_400_not_500(world: World):
    token = _human_token(world, HUMAN)
    _ensure_identity(HUMAN, "human", display_name="Human")

    headers = {"Authorization": f"Bearer {token}"}
    response = world.app.handle("PATCH", f"/v1/identities/{HUMAN}", headers, b"")

    assert response.status == 400, response.payload
    assert response.payload["details"]["reason"] == "missing_body"


# ── 3. 书桌事实：detail / resolve / 同形状 ───────────────────────────────


def test_patch_response_has_same_shape_as_get(world: World):
    token = _human_token(world, HUMAN)
    _ensure_identity(HUMAN, "human", display_name="IdP Name", handle="h@example.com")

    patched = _patch(world, HUMAN, token, body={"nickname": "Same Shape"})
    assert patched.status == 200, patched.payload
    detail = _detail(world, HUMAN, token)
    assert detail.status == 200, detail.payload
    assert patched.payload == detail.payload
    assert set(patched.payload) == set(detail.payload)


def test_detail_and_resolve_both_return_nickname(world: World):
    _agent_token(world, AGENT, owner=OWNER)
    _set_display_name(AGENT, "Agent Display")
    _set_display_name(OWNER, "Owner Display")
    conn = sqlite3.connect(get_identity_db_path())
    try:
        conn.execute(
            "UPDATE identities SET handle = ? WHERE uid = ?", ("agent@example.com", AGENT)
        )
        conn.commit()
    finally:
        conn.close()
    owner_token = _human_token(world, OWNER)

    response = _patch(world, AGENT, owner_token, body={"nickname": "Alias"})
    assert response.status == 200, response.payload

    detail = _detail(world, AGENT, owner_token)
    assert detail.status == 200, detail.payload
    assert detail.payload["nickname"] == "Alias"
    assert detail.payload["display_name"] == "Agent Display"
    assert detail.payload["handle"] == "agent@example.com"
    assert detail.payload["owner_uid"] == OWNER
    assert detail.payload["owner_display_name"] == "Owner Display"

    resolved = _resolve(world, owner_token, [UNKNOWN, AGENT])
    assert resolved.status == 200, resolved.payload
    items = resolved.payload["identities"]
    assert items[0]["exists"] is False
    assert items[0]["nickname"] == ""
    assert items[1]["uid"] == AGENT
    assert items[1]["nickname"] == "Alias"
    assert items[1]["display_name"] == "Agent Display"
    assert items[1]["owner_uid"] == OWNER
    assert items[1]["owner_display_name"] == "Owner Display"


# ── 4. 存储层：只写 nickname / upsert 不覆盖 ─────────────────────────────


def test_upsert_identity_never_clears_existing_nickname(world: World):
    with IdentityStore() as store:
        store.create_identity(
            "human", uid=HUMAN, display_name="IdP", handle="h@example.com", nickname="User Pick"
        )
        # 重复导入（enrollment / profile 导入）不带 nickname / 带旧名字都不覆盖
        again = store.upsert_identity(HUMAN, kind="human", display_name="IdP", handle="h@example.com")
        assert again.nickname == "User Pick"
        empty_again = store.upsert_identity(HUMAN, kind="human", nickname="")
        assert empty_again.nickname == "User Pick"
        # 非空新值才写
        renamed = store.upsert_identity(HUMAN, kind="human", nickname="New Pick")
        assert renamed.nickname == "New Pick"
        # display_name / handle 仍是真源
        assert renamed.display_name == "IdP"
        assert renamed.handle == "h@example.com"


def test_set_nickname_touches_only_nickname_and_updated_at(world: World):
    with IdentityStore() as store:
        created = store.create_identity(
            "agent", uid=AGENT, display_name="Agent", handle="a@example.com"
        )
        before = store.get_identity(AGENT)
        assert before is not None
        assert store.set_nickname(AGENT, "Touched") is True
        after = store.get_identity(AGENT)
        assert after is not None
        assert after.nickname == "Touched"
        assert after.display_name == created.display_name == "Agent"
        assert after.handle == created.handle == "a@example.com"
        assert after.kind == created.kind == "agent"
        assert after.status == created.status
        assert after.uid == AGENT
        # 改不存在的 uid ⇒ False（不建身份）
        assert store.set_nickname(UNKNOWN, "Nope") is False
        assert normalize_nickname("  Pass  ") == "Pass"


# ── 5. 老库缺列：读不 ALTER；写侧自愈 ─────────────────────────────────────


def _create_old_ledger(path: str, uid: str, display_name: str = "Old Display") -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE identities ("
            " uid TEXT PRIMARY KEY, kind TEXT NOT NULL DEFAULT 'human',"
            " handle TEXT, display_name TEXT NOT NULL DEFAULT '',"
            " status TEXT NOT NULL DEFAULT 'active', framework TEXT NOT NULL DEFAULT '',"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO identities (uid, kind, handle, display_name, status, framework,"
            " created_at, updated_at) VALUES (?, 'human', 'old@example.com', ?, 'active', '',"
            " '2026-01-01 00:00:00', '2026-01-01 00:00:00')",
            (uid, display_name),
        )
        conn.commit()
    finally:
        conn.close()


def test_old_ledger_without_nickname_column_reads_empty_and_does_not_alter(
    tmp_path, monkeypatch
):
    old_path = str(tmp_path / "old-identity.db")
    _create_old_ledger(old_path, HUMAN)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", old_path)
    w = World(tmp_path / "world-old")
    try:
        token = _human_token(w, HUMAN)
        detail = _detail(w, HUMAN, token)
        assert detail.status == 200, detail.payload
        assert detail.payload["nickname"] == ""
        assert detail.payload["display_name"] == "Old Display"
        resolved = _resolve(w, token, [HUMAN])
        assert resolved.status == 200, resolved.payload
        assert resolved.payload["identities"][0]["nickname"] == ""
        # 只读路由不得建库 / 建表 / ALTER
        conn = sqlite3.connect(old_path)
        try:
            cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(identities)")}
        finally:
            conn.close()
        assert "nickname" not in cols

        # 写侧自愈：加列后写入与回读都正确
        patched = _patch(w, HUMAN, token, body={"nickname": "Healed"})
        assert patched.status == 200, patched.payload
        assert patched.payload["nickname"] == "Healed"
        conn = sqlite3.connect(old_path)
        try:
            cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(identities)")}
            row = conn.execute(
                "SELECT nickname, display_name, handle FROM identities WHERE uid = ?",
                (HUMAN,),
            ).fetchone()
        finally:
            conn.close()
        assert "nickname" in cols
        assert row == ("Healed", "Old Display", "old@example.com")
        # 再读一次（get / resolve）也看到 nickname
        again = _detail(w, HUMAN, token)
        assert again.payload["nickname"] == "Healed"
        assert again.payload["display_name"] == "Old Display"
    finally:
        w.close()


# ── 6. 老库自愈的并发兜底（#386）───────────────────────────────────────
#
# 场景：两个写连接同时首次打开同一个老库。两边都先 `PRAGMA table_info` 看到「缺列」，
# 先到者 ALTER 成功，后到者的 ALTER 撞 `duplicate column name: nickname`。
# 确定性模拟：让 `PRAGMA table_info` 伪装成「缺列」，并在 ALTER 时先把列真的加到
# 表上（等价于「对方已加好」）再抛 SQLite 那条重复列错误 —— 与真实竞争同形。


class _RacingConnection:
    """把 ``sqlite3.Connection`` 包一层，制造「查列时说缺、加列时被抢先」的竞争。"""

    def __init__(self, real: sqlite3.Connection, *, error: str) -> None:
        self._real = real
        self._error = error

    def execute(self, sql: str, *args: Any, **kwargs: Any):
        if "PRAGMA table_info" in sql:
            rows = self._real.execute(sql, *args).fetchall()
            return [row for row in rows if str(row[1]) != "nickname"]
        if sql.lstrip().upper().startswith("ALTER TABLE"):
            if self._error.startswith("duplicate column name"):
                # 对方连接已经把列加好了
                self._real.execute(sql)
            raise sqlite3.OperationalError(self._error)
        return self._real.execute(sql, *args, **kwargs)


def test_concurrent_old_ledger_alter_duplicate_column_is_swallowed(tmp_path):
    old_path = str(tmp_path / "race-identity.db")
    _create_old_ledger(old_path, HUMAN)
    conn = sqlite3.connect(old_path)
    try:
        racing = _RacingConnection(conn, error="duplicate column name: nickname")
        IdentityStore._ensure_schema(cast(sqlite3.Connection, racing))  # 不得抛错
        cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(identities)")}
        assert "nickname" in cols
    finally:
        conn.close()


def test_ensure_schema_still_raises_other_db_errors(tmp_path):
    old_path = str(tmp_path / "locked-identity.db")
    _create_old_ledger(old_path, HUMAN)
    conn = sqlite3.connect(old_path)
    try:
        broken = _RacingConnection(conn, error="database is locked")
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            IdentityStore._ensure_schema(cast(sqlite3.Connection, broken))
        cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(identities)")}
        assert "nickname" not in cols  # 没被偷偷加列
    finally:
        conn.close()
