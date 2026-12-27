"""0.7.3 · #425 · ``last_seen_at``（最近一次露面）：写入链 / 限频 / 可见性 / 历史行。

真源：``docs/design/account-identity.md`` §6.4 / §6.6.2。

断言逐条：

1. **唯一写入口** ``identity_store.touch_last_seen``：只写 ``last_seen_at`` 一列 ——
   **不动** ``updated_at``；未知 uid ⇒ False 且不建行；账本不存在 ⇒ False 且不建文件；
   老库缺列 ⇒ False 不抛。
2. **双限频**：进程内 300 秒合并（命中不打库）；清掉合并表后仍靠条件 ``UPDATE`` 的
   ``rowcount`` 挡住窗内二次写；越窗才更新。
3. **可见性矩阵**（§6.4.4）：本人 / active owner / 共享 active 项目 / 持
   ``identity:directory:read`` 的 app / platform-admin ⇒ 有值；陌生人、已撤销 owner、
   停用目标 ⇒ ``null``。
4. **API 入口**：一次 bearer 请求盖**凭据持有人**（不是 effective 派生身份），
   且 ``updated_at`` 不变。
"""

from __future__ import annotations

import sqlite3

import pytest
from _api_world import World

from shepherd import identity_store
from shepherd.flow import identity_attributes
from shepherd.identity_store import IdentityStore, get_identity_db_path, touch_last_seen

HUMAN = "PERSNA0000000001"
AGENT = "AGENTA0000000001"
STRANGER = "RANGER0000000001"
APP = "APPDRA0000000001"
PRJ = "prj-ls"

SCOPE = identity_attributes.SCOPE_DIRECTORY


@pytest.fixture(autouse=True)
def identity_db(tmp_path, monkeypatch):
    """每个用例一个独立身份账本 + 干净的进程内合并表。"""
    path = tmp_path / "identity" / "identity.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(path))
    with IdentityStore(str(path)):
        pass
    identity_store._LAST_SEEN_MEMO.clear()
    yield str(path)
    identity_store._LAST_SEEN_MEMO.clear()


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path / "world")
    try:
        w.add_project(PRJ, name="露面项目", project_key="LS")
        yield w
    finally:
        w.close()


def _seed_store() -> None:
    with IdentityStore() as store:
        store.create_identity("human", uid=HUMAN, display_name="Hum An")
        store.create_identity("agent", uid=AGENT, display_name="Ag Ent")
        store.create_identity("human", uid=STRANGER, display_name="Str Anger")


def _row(uid: str) -> sqlite3.Row:
    conn = sqlite3.connect(get_identity_db_path())
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM identities WHERE uid = ?", (uid,)).fetchone()
    finally:
        conn.close()


# ── 1. 写入口 / 不写别的 ───────────────────────────────────────────────


def test_touch_writes_only_last_seen_at_and_keeps_updated_at():
    _seed_store()
    before = _row(HUMAN)
    assert before["last_seen_at"] == ""
    assert before["updated_at"]

    assert touch_last_seen(HUMAN, now="2026-03-01 10:00:00") is True

    after = _row(HUMAN)
    assert after["last_seen_at"] == "2026-03-01 10:00:00"
    assert after["updated_at"] == before["updated_at"], "盖章不动 updated_at"
    # 不写事件 / 绑定历史（账本里没有新增行）
    conn = sqlite3.connect(get_identity_db_path())
    try:
        assert conn.execute("SELECT COUNT(*) FROM identities").fetchone()[0] == 3
    finally:
        conn.close()


def test_unknown_uid_and_missing_ledger_are_silent_false(tmp_path, monkeypatch):
    _seed_store()
    assert touch_last_seen("GHSTYA0000000001", now="2026-03-01 10:00:00") is False
    assert _row("GHSTYA0000000001") is None, "未知 uid 不建行"
    # 形状不合格 ⇒ False（不抛）
    assert touch_last_seen("not-a-uid") is False
    assert touch_last_seen("") is False

    missing = tmp_path / "nope" / "identity.db"
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(missing))
    identity_store._LAST_SEEN_MEMO.clear()
    assert touch_last_seen(HUMAN, now="2026-03-01 10:00:00") is False
    assert not missing.exists(), "账本不存在时不建库"


def test_legacy_ledger_without_the_column_returns_false_without_raising():
    _seed_store()
    conn = sqlite3.connect(get_identity_db_path())
    try:
        conn.execute("ALTER TABLE identities DROP COLUMN last_seen_at")
        conn.commit()
    finally:
        conn.close()
    identity_store._LAST_SEEN_MEMO.clear()
    assert touch_last_seen(HUMAN, now="2026-03-01 10:00:00") is False
    # 只读路径不 ALTER、不炸：投影读到 null
    conn = sqlite3.connect(get_identity_db_path())
    try:
        columns = {r[1] for r in conn.execute("PRAGMA table_info(identities)")}
    finally:
        conn.close()
    assert "last_seen_at" not in columns


# ── 2. 双限频 ──────────────────────────────────────────────────────────


def test_in_process_merge_blocks_a_second_write_within_300s():
    _seed_store()
    assert touch_last_seen(HUMAN, now="2026-03-01 10:00:00") is True
    # 进程内合并命中 ⇒ 连库都不打
    assert touch_last_seen(HUMAN, now="2026-03-01 10:02:00") is False
    assert _row(HUMAN)["last_seen_at"] == "2026-03-01 10:00:00"

    # 清掉合并表后仍在 SQL 节流窗内 ⇒ 条件 UPDATE 命中 0 行
    identity_store._LAST_SEEN_MEMO.clear()
    assert touch_last_seen(HUMAN, now="2026-03-01 10:01:00") is False
    assert _row(HUMAN)["last_seen_at"] == "2026-03-01 10:00:00"

    # 越窗（> 300s 且行内值早于 now - 300s）⇒ 更新
    identity_store._LAST_SEEN_MEMO.clear()
    assert touch_last_seen(HUMAN, now="2026-03-01 10:06:00") is True
    assert _row(HUMAN)["last_seen_at"] == "2026-03-01 10:06:00"


# ── 3. 可见性矩阵（§6.4.4）────────────────────────────────────────────


def _visible(caller: str, target: str, **kwargs) -> bool:
    base = {
        "caller_uid": caller,
        "target_uid": target,
        "caller_kind": "human",
        "target_kind": "agent",
        "target_status": "active",
    }
    base.update(kwargs)
    return identity_attributes.last_seen_visible(**base)


def test_visibility_matrix_of_last_seen():
    # 本人
    assert _visible(HUMAN, HUMAN, target_kind="human") is True
    # 陌生人
    assert _visible(STRANGER, AGENT) is False
    # active owner（同 #386 昵称写权口径）
    binding = {"status": "active", "owner_uid": HUMAN}
    assert _visible(HUMAN, AGENT, binding=binding) is True
    # 已撤销 owner
    assert _visible(HUMAN, AGENT, binding={"status": "revoked", "owner_uid": HUMAN}) is False
    # 持 directory scope 的 app
    assert _visible(APP, AGENT, caller_kind="app", has_directory_scope=True) is True
    # 共享 active 项目（批量算好的）
    assert _visible(STRANGER, AGENT, shared_project=True) is True
    # platform-admin（进程内）
    assert _visible(STRANGER, AGENT, is_platform_admin=True) is True
    # 停用目标 ⇒ 一律不可见
    assert _visible(HUMAN, AGENT, target_status="disabled", binding=binding) is False
    assert _visible(APP, AGENT, target_status="disabled", has_directory_scope=True) is False


# ── 4. API 入口（凭据持有人盖章）───────────────────────────────────────


def test_bearer_request_stamps_the_credential_holder_not_the_effective_identity(world):
    _seed_store()
    with IdentityStore() as store:
        store.upsert_app(APP, scopes=(SCOPE,))
    token = world.mint(HUMAN, kind="human", label="ls-human")
    # 人类凭据直接读点读面（目标 AGENT 存在）
    response = world.get(f"/v1/identities/{AGENT}", token=token)
    assert response.status == 200, response.payload
    row = _row(HUMAN)
    assert row["last_seen_at"], "API bearer 请求必须盖凭据持有人"
    assert _row(AGENT)["last_seen_at"] == "", "被读的目标不因被读而盖章"
    assert _row(STRANGER)["last_seen_at"] == ""
