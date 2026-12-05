"""话题增量同步引擎验收（``gateway/topic_sync.py`` + 迁移 031）.

设计依据：``docs/design/topic-sync.md``。

本文件断言的验收（卡片「🔁 话题增量同步引擎」）：

  1. ⭐ 首次进话题：倒序分页**最多 4 页 / 200 条**，10 条话题一次补齐；
  2. ⭐ 增量：命中 ``last_message_id`` 即停，最多 3 页 / 150 条 —— 只多出来的那 2 条；
  3. ⭐ 长话题（页数用尽）⇒ ``truncated`` 标记正确（首次 4 页 / 增量 3 页）；
  4. ⭐ 失败**不抛**：返回 ``ok=False`` + 分类，库内已有历史继续用；
  5. ⭐ 顺序按平台 ``create_time`` 正确（不是入库时刻）；``message_id`` 去重；
  6. ⭐ ``deleted=true`` 存为 ``[撤回]``；发言人姓名「接口值 > 成员缓存 > 空」；
  7. 结构：迁移 031 可重放且与运行时自愈 DDL 逐字一致。

边界：fake client 注入 **零网络**；临时 ``runtime.db``（``SHEPHERD_RUNTIME_DB_PATH``），
不接生产网关、不碰生产库。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from shepherd.gateway import topic_sync as TS
from shepherd.gateway.core import SessionManager
from shepherd.gateway.feishu_thread import (
    ThreadMessagePage,
    ThreadNetworkError,
    ThreadPermissionError,
)

MIGRATION_PATH = (
    Path(__file__).resolve().parent.parent
    / "src"
    / "shepherd"
    / "migrations-runtime"
    / "031_topic_sync_state.sql"
)

SESSION_ID = "sess-topic-1"
CHAT_ID = "oc_group_1"
TOPIC_ID = "omt_topic_1"


# ── fixtures / helpers ───────────────────────────────────────────────


@pytest.fixture()
def runtime(tmp_path, monkeypatch):
    """临时 runtime.db（真实 sessions/messages 形状）+ 一条会话行。"""
    path = tmp_path / "runtime.db"
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(path))
    manager = SessionManager(db_path=str(path), ttl=3600)
    manager.ensure_schema()
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "INSERT INTO sessions (id, profile_id, user_id, chat_id) VALUES (?, ?, ?, ?)",
            (SESSION_ID, "profile-under-test", "u_hum", CHAT_ID),
        )
        conn.commit()
    finally:
        conn.close()
    return path


def _msg(
    mid: str,
    ts: int,
    text: str = "内容",
    *,
    sender: str = "ou_alice",
    sender_type: str = "user",
    name: str = "",
    deleted: bool = False,
) -> dict:
    """归一化后的消息视图（与 ``feishu_thread.normalize_thread_message`` 同形）。"""
    return {
        "message_id": mid,
        "thread_id": TOPIC_ID,
        "root_id": mid,
        "create_time": ts,
        "text": "" if deleted else text,
        "deleted": deleted,
        "msg_type": "text",
        "sender": {"id": sender, "sender_type": sender_type, "name": name},
        "body": {"content": "{}"},
    }


def _topic(n: int, *, start_ts: int = 1_700_000_000) -> list[dict]:
    """n 条消息，**新 → 旧**（与 ``sort=ByCreateTimeDesc`` 一致）。"""
    return [
        _msg(f"om_{n - i}", start_ts + (n - i), f"第 {n - i} 条")
        for i in range(n)
    ]


class FakeThreadClient:
    """``list_thread_messages`` 的 fake：按 page_size 切页，可指定第几页失败。"""

    def __init__(self, messages: list[dict], *, fail_at_page: int | None = None, exc=None):
        self.messages = list(messages)
        self.calls: list[dict] = []
        self.fail_at_page = fail_at_page
        self.exc = exc or ThreadPermissionError("mock permission")

    async def list_thread_messages(
        self, thread_id, page_size=50, sort="ByCreateTimeDesc", page_token=None
    ) -> ThreadMessagePage:
        self.calls.append(
            {
                "thread_id": thread_id,
                "page_size": page_size,
                "sort": sort,
                "page_token": page_token,
            }
        )
        if self.fail_at_page is not None and len(self.calls) == self.fail_at_page:
            raise self.exc
        start = int(str(page_token).split(":")[1]) if page_token else 0
        size = max(1, min(int(page_size), 50))
        chunk = self.messages[start : start + size]
        has_more = start + size < len(self.messages)
        return ThreadMessagePage(
            messages=chunk,
            has_more=has_more,
            next_page_token=f"p:{start + size}" if has_more else "",
            requested_page_token=str(page_token or ""),
        )


def _db_rows(path: Path) -> list[dict]:
    """按 ``(created_at, id)`` 正序回读落库消息（= 上下文组装看到的顺序）。

    ``origin`` 列由 ``SessionManager.save_message`` 惰性补；本卡的回填路径只在
    **真的写了行**时才补它 —— helper 因此按列存在性取值（空库不该查不存在的列）。
    """
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)")}
        origin = "origin" if "origin" in cols else "'' AS origin"
        rows = conn.execute(
            "SELECT session_id, role, content, sender_id, sender_name, sender_type, "
            f"{origin}, created_at, turn_number FROM messages "
            "WHERE session_id = ? ORDER BY created_at ASC, id ASC",
            (SESSION_ID,),
        ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]


def _norm_sql(sql: str) -> str:
    """去注释 + 压空白（用于比对两处 DDL 是否逐字一致）。"""
    import re

    kept = [line for line in sql.splitlines() if not line.strip().startswith("--")]
    return re.sub(r"\s+", " ", " ".join(kept)).strip().rstrip(";").strip()


# ── 1. 首次回填 ──────────────────────────────────────────────────────


async def test_first_sync_backfills_whole_topic_in_order(runtime):
    """首次进话题：10 条一次补齐，按平台 create_time 正序、带发言人、来源 feishu。"""
    client = FakeThreadClient(_topic(10))

    result = await TS.sync_topic(
        TOPIC_ID, session_id=SESSION_ID, chat_id=CHAT_ID, client=client
    )

    assert result.ok is True
    assert result.first_sync is True
    assert result.truncated is False
    assert (result.fetched, result.stored, result.pages) == (10, 10, 1)
    assert [m["message_id"] for m in result.messages] == [
        f"om_{i}" for i in range(1, 11)
    ]

    rows = _db_rows(runtime)
    assert len(rows) == 10
    # 顺序 = 平台时间正序（第 1 条最旧）
    assert [r["content"] for r in rows] == [f"第 {i} 条" for i in range(1, 11)]
    assert {r["origin"] for r in rows} == {"feishu"}
    assert {r["role"] for r in rows} == {"user"}
    assert {r["sender_id"] for r in rows} == {"ou_alice"}
    # 时间戳来自平台 create_time（不是入库时刻）
    assert rows[0]["created_at"].startswith("2023-11-1")
    assert rows[-1]["created_at"] > rows[0]["created_at"]


async def test_thread_id_is_used_for_api_while_state_keys_on_topic(runtime):
    """会话键可以是根消息 ``om_…``，接口必须用载荷里的 ``omt_…``。

    飞书根消息的 ``root_id`` 为空 ⇒ ``topic_id_from_message`` 回落 ``message_id``；
    直接拿它调 thread 容器必失败。状态表仍按会话键存，保证会话稳定。
    """
    client = FakeThreadClient(_topic(3))
    root_message_id = "om_root_of_thread"
    thread_id = "omt_real_thread"

    result = await TS.sync_topic(
        root_message_id,
        session_id=SESSION_ID,
        chat_id=CHAT_ID,
        thread_id=thread_id,
        client=client,
    )

    assert result.ok is True
    assert result.stored == 3
    assert client.calls[0]["thread_id"] == thread_id
    conn = sqlite3.connect(str(runtime))
    try:
        key = conn.execute("SELECT topic_id FROM topic_sync_state").fetchone()[0]
    finally:
        conn.close()
    assert key == root_message_id


async def test_own_bot_messages_are_not_backfilled(runtime):
    """自身出站已由管线写入会话，回填再写一遍就是上下文里的重复。"""
    client = FakeThreadClient(
        [
            _msg("om_3", 1_700_000_003, "机器人回复", sender="cli_self", sender_type="app"),
            _msg("om_2", 1_700_000_002, "中间消息 B"),
            _msg("om_1", 1_700_000_001, "中间消息 A"),
        ]
    )

    result = await TS.sync_topic(
        TOPIC_ID,
        session_id=SESSION_ID,
        chat_id=CHAT_ID,
        client=client,
        self_app_id="cli_self",
    )

    assert result.ok is True
    assert result.stored == 2
    assert result.excluded == 1
    assert [r["content"] for r in _db_rows(runtime)] == ["中间消息 A", "中间消息 B"]


async def test_member_names_are_filled_from_chat_members(runtime):
    """消息体不带姓名时，用群成员接口补齐（并把姓名写进缓存）。"""
    client = FakeThreadClient(_topic(2))

    async def _members(chat_id: str):
        return [
            {"open_id": "ou_alice", "name": "张三"},
            {"open_id": "ou_bob", "name": "李四"},
        ]

    client.list_chat_members = _members  # type: ignore[attr-defined]

    result = await TS.sync_topic(
        TOPIC_ID, session_id=SESSION_ID, chat_id=CHAT_ID, client=client
    )

    assert result.ok is True
    assert {r["sender_name"] for r in _db_rows(runtime)} == {"张三"}


async def test_first_sync_uses_four_pages_and_marks_truncated(runtime):
    """长话题：首次最多 4 页（200 条），更早的没拉到 ⇒ truncated=True 且落库。"""
    client = FakeThreadClient(_topic(260))

    result = await TS.sync_topic(
        TOPIC_ID, session_id=SESSION_ID, chat_id=CHAT_ID, client=client, page_size=50
    )

    assert result.ok is True
    assert result.pages == TS.FIRST_SYNC_MAX_PAGES == 4
    assert result.stored == 200
    assert result.truncated is True
    assert len(client.calls) == 4

    state = TS.get_state(TOPIC_ID)
    assert state is not None
    assert state.truncated is True
    assert state.last_message_id == "om_260"


# ── 2. 增量 ──────────────────────────────────────────────────────────


async def test_incremental_only_stores_new_two(runtime):
    """已有游标：只补新来的 2 条，命中游标即停（不重复、不回溯）。"""
    client = FakeThreadClient(_topic(10))
    await TS.sync_topic(TOPIC_ID, session_id=SESSION_ID, chat_id=CHAT_ID, client=client)

    more = FakeThreadClient(_topic(12))
    result = await TS.sync_topic(
        TOPIC_ID, session_id=SESSION_ID, chat_id=CHAT_ID, client=more
    )

    assert result.ok is True
    assert result.first_sync is False
    assert result.truncated is False
    # fetched = 接口这一页返回的原始条数（含命中游标那条与更旧的已知消息）
    assert (result.fetched, result.stored, result.pages) == (12, 2, 1)
    assert [m["message_id"] for m in result.messages] == ["om_11", "om_12"]
    assert len(more.calls) == 1
    assert len(_db_rows(runtime)) == 12
    assert TS.get_state(TOPIC_ID).last_message_id == "om_12"


async def test_incremental_stops_at_cursor_without_reading_older_pages(runtime):
    """游标落在第 1 页中间 ⇒ 只落库游标之前的新消息，第 2 页一次都不请求。"""
    client = FakeThreadClient(_topic(10))
    await TS.sync_topic(
        TOPIC_ID, session_id=SESSION_ID, chat_id=CHAT_ID, client=client, page_size=3
    )
    # 首次 4 页 × 3 条 = 12 条预算 > 10 ⇒ 全量；游标 = om_10
    assert TS.get_state(TOPIC_ID).last_message_id == "om_10"

    more = FakeThreadClient(_topic(15))
    result = await TS.sync_topic(
        TOPIC_ID, session_id=SESSION_ID, chat_id=CHAT_ID, client=more, page_size=3
    )

    # 第 1 页 = om_15..om_13（全是新的），第 2 页 = om_12..om_10（命中游标）
    assert result.stored == 5
    assert len(more.calls) == 2
    assert result.truncated is False
    assert [m["message_id"] for m in result.messages] == [
        f"om_{i}" for i in range(11, 16)
    ]


async def test_incremental_marks_truncated_after_three_pages(runtime):
    """增量超过 3 页（150 条）⇒ 中间段没拉到 ⇒ truncated=True（如实标注，不假装完整）。"""
    client = FakeThreadClient(_topic(10))
    await TS.sync_topic(TOPIC_ID, session_id=SESSION_ID, chat_id=CHAT_ID, client=client)

    more = FakeThreadClient(_topic(170))
    result = await TS.sync_topic(
        TOPIC_ID, session_id=SESSION_ID, chat_id=CHAT_ID, client=more, page_size=50
    )

    assert result.ok is True
    assert result.pages == TS.INCREMENTAL_MAX_PAGES == 3
    assert result.stored == 150
    assert result.truncated is True
    assert TS.get_state(TOPIC_ID).truncated is True
    assert TS.get_state(TOPIC_ID).last_message_id == "om_170"


# ── 3. 失败语义 ──────────────────────────────────────────────────────


async def test_permission_failure_returns_not_raises(runtime):
    """拉取失败（230027 权限类）：只 warning + 返回分类，不抛、不写任何行。"""
    client = FakeThreadClient(_topic(5), fail_at_page=1)

    result = await TS.sync_topic(
        TOPIC_ID, session_id=SESSION_ID, chat_id=CHAT_ID, client=client
    )

    assert result.ok is False
    assert result.error_kind == "permission"
    assert result.stored == 0
    assert _db_rows(runtime) == []
    assert TS.get_state(TOPIC_ID) is None


async def test_failure_on_second_page_writes_nothing(runtime):
    """第 2 页失败 ⇒ 整批不落库、游标不动（半截写入 + 游标前移会永久丢中间段）。"""
    client = FakeThreadClient(
        _topic(120), fail_at_page=2, exc=ThreadNetworkError("mock timeout")
    )

    result = await TS.sync_topic(
        TOPIC_ID, session_id=SESSION_ID, chat_id=CHAT_ID, client=client, page_size=50
    )

    assert result.ok is False
    assert result.error_kind == "network"
    # 第 1 页成功（50 条已进内存）、第 2 页失败 ⇒ 一条都没落库
    assert (result.pages, result.fetched, result.stored) == (1, 50, 0)
    assert _db_rows(runtime) == []
    assert TS.get_state(TOPIC_ID) is None


async def test_storage_failure_is_classified(runtime, tmp_path):
    """落库失败（库没有 messages 表）⇒ ok=False / storage，仍不抛。"""
    empty = tmp_path / "empty.db"
    sqlite3.connect(str(empty)).close()
    client = FakeThreadClient(_topic(3))

    result = await TS.sync_topic(
        TOPIC_ID,
        session_id=SESSION_ID,
        chat_id=CHAT_ID,
        client=client,
        db_path=str(empty),
    )

    assert result.ok is False
    assert result.error_kind == TS.ERROR_STORAGE
    # 自愈只建自己的两张表，不越界造 messages
    conn = sqlite3.connect(str(empty))
    try:
        names = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    finally:
        conn.close()
    assert {"topic_sync_state", "chat_members_cache"} <= names
    assert "messages" not in names


async def test_empty_arguments_rejected(runtime):
    """参数为空是编程错误 ⇒ ValueError（与接口失败区分）。"""
    with pytest.raises(ValueError):
        await TS.sync_topic("", session_id=SESSION_ID, client=FakeThreadClient([]))
    with pytest.raises(ValueError):
        await TS.sync_topic(TOPIC_ID, session_id="", client=FakeThreadClient([]))


# ── 4. 去重 / 撤回 / 发言人 ──────────────────────────────────────────


async def test_duplicate_message_ids_are_stored_once(runtime):
    """同一 message_id 在不同页重复出现 ⇒ 只落一条（飞书分页的已知重复）。"""
    msgs = _topic(4)
    deduped = [msgs[0], msgs[0], msgs[1], msgs[2], msgs[3]]
    client = FakeThreadClient(deduped)

    result = await TS.sync_topic(
        TOPIC_ID, session_id=SESSION_ID, chat_id=CHAT_ID, client=client, page_size=2
    )

    assert result.ok is True
    assert result.duplicates == 1
    assert result.stored == 4
    assert len(_db_rows(runtime)) == 4


async def test_deleted_message_is_stored_as_retracted(runtime):
    """撤回消息：内容存 ``[撤回]``（时间线不出现空洞），发言人照旧保留。"""
    msgs = [
        _msg("om_2", 1_700_000_002, deleted=True),
        _msg("om_1", 1_700_000_001, text="正常"),
    ]
    client = FakeThreadClient(msgs)

    result = await TS.sync_topic(
        TOPIC_ID, session_id=SESSION_ID, chat_id=CHAT_ID, client=client
    )

    rows = _db_rows(runtime)
    assert [r["content"] for r in rows] == ["正常", TS.RETRACTED_TEXT]
    assert rows[1]["sender_id"] == "ou_alice"
    assert result.messages[-1]["deleted"] is True


async def test_sender_name_prefers_api_then_cache_then_empty(runtime):
    """姓名：接口返回值 > chat_members_cache > 空串；接口值顺手沉淀进缓存。"""
    TS.upsert_members(CHAT_ID, {"ou_bob": "鲍勃（缓存）"})
    msgs = [
        _msg("om_3", 1_700_000_003, "A", sender="ou_alice", name="张三"),
        _msg("om_2", 1_700_000_002, "B", sender="ou_bob"),
        _msg("om_1", 1_700_000_001, "C", sender="ou_carol"),
    ]
    client = FakeThreadClient(msgs)

    result = await TS.sync_topic(
        TOPIC_ID, session_id=SESSION_ID, chat_id=CHAT_ID, client=client
    )

    names = {r["content"]: r["sender_name"] for r in _db_rows(runtime)}
    assert names == {"A": "张三", "B": "鲍勃（缓存）", "C": ""}
    # 接口给的姓名沉淀进缓存（下一轮没有接口姓名也能显示）
    assert TS.get_member_name(CHAT_ID, "ou_alice") == "张三"
    assert TS.get_member_name(CHAT_ID, "ou_carol") == ""
    assert [m["sender_name"] for m in result.messages] == ["", "鲍勃（缓存）", "张三"]


async def test_bot_messages_stored_as_assistant(runtime):
    """机器人 / 应用发言 ⇒ role=assistant（人类消息 role=user）。"""
    msgs = [
        _msg("om_2", 1_700_000_002, "bot 回复", sender="cli_x", sender_type="app"),
        _msg("om_1", 1_700_000_001, "人话"),
    ]

    await TS.sync_topic(
        TOPIC_ID, session_id=SESSION_ID, chat_id=CHAT_ID, client=FakeThreadClient(msgs)
    )

    roles = {r["content"]: r["role"] for r in _db_rows(runtime)}
    assert roles == {"bot 回复": "assistant", "人话": "user"}


async def test_exclude_message_ids_skips_write_but_advances_cursor(runtime):
    """本轮 @ 消息：不重复落库，但游标照常越过它（排除 ≠ 没看见）。"""
    msgs = _topic(5)
    client = FakeThreadClient(msgs)

    result = await TS.sync_topic(
        TOPIC_ID,
        session_id=SESSION_ID,
        chat_id=CHAT_ID,
        client=client,
        exclude_message_ids=["om_5"],
    )

    assert result.stored == 4
    assert result.excluded == 1
    assert "om_5" not in [m["message_id"] for m in result.messages]
    assert TS.get_state(TOPIC_ID).last_message_id == "om_5"
    assert len(_db_rows(runtime)) == 4

    # 下一轮：游标已在最新 ⇒ 什么都不补（不会把排除的那条又插一遍）
    again = FakeThreadClient(msgs)
    second = await TS.sync_topic(
        TOPIC_ID, session_id=SESSION_ID, chat_id=CHAT_ID, client=again
    )
    assert second.stored == 0
    assert second.truncated is False
    assert len(_db_rows(runtime)) == 4


# ── 5. 空话题 / 游标 / 缓存助手 ──────────────────────────────────────


async def test_empty_topic_writes_state_without_cursor(runtime):
    """空话题也写一条状态行；游标仍为空 ⇒ 下次进入仍按「首次回填」预算。"""
    result = await TS.sync_topic(
        TOPIC_ID, session_id=SESSION_ID, chat_id=CHAT_ID, client=FakeThreadClient([])
    )

    assert result.ok is True
    assert result.stored == 0
    state = TS.get_state(TOPIC_ID)
    assert state is not None
    assert state.last_message_id == ""
    assert state.truncated is False

    later = await TS.sync_topic(
        TOPIC_ID,
        session_id=SESSION_ID,
        chat_id=CHAT_ID,
        client=FakeThreadClient(_topic(3)),
    )
    assert later.first_sync is True
    assert later.stored == 3


async def test_member_cache_helpers_are_idempotent(runtime):
    """成员缓存：重复写同名不刷新行数，改名算一次变更。"""
    assert TS.upsert_members(CHAT_ID, {"ou_a": "甲", "ou_b": "乙"}) == 2
    assert TS.upsert_members(CHAT_ID, {"ou_a": "甲"}) == 0
    assert TS.upsert_members(CHAT_ID, [("ou_a", "甲（新）")]) == 1
    assert TS.load_member_names(CHAT_ID, ["ou_a", "ou_b", "ou_missing"]) == {
        "ou_a": "甲（新）",
        "ou_b": "乙",
    }
    assert TS.get_member_name("oc_other", "ou_a") == ""
    assert TS.upsert_members("", {"ou_a": "甲"}) == 0
    assert TS.upsert_members(CHAT_ID, {"": "无名"}) == 0


async def test_enabled_reads_flag_and_fails_closed(monkeypatch):
    """开关：读 ``gateway.topic_sync.enabled``；读不到（键未登记 / 配置坏）⇒ 关。"""
    from shepherd import config_loader

    monkeypatch.setattr(
        config_loader, "load_feature_flag", lambda path, agent="": True
    )
    assert TS.enabled() is True

    def _boom(path, agent=""):
        raise ValueError(f"{path} not declared")

    monkeypatch.setattr(config_loader, "load_feature_flag", _boom)
    assert TS.enabled() is False


# ── 6. 结构：迁移 031 ↔ 运行时自愈 DDL ────────────────────────────────


def test_migration_is_replayable_and_matches_runtime_ddl(tmp_path):
    """031 在空 runtime.db 上可重放（两次幂等），且 DDL 与自愈 DDL 逐字一致。"""
    from shepherd.migration_runner import Migration, MigrationRunner

    assert MIGRATION_PATH.is_file()
    migration = Migration(
        version=31,
        name="topic_sync_state",
        path=str(MIGRATION_PATH),
        description="031_topic_sync_state",
    )
    runner = MigrationRunner(str(tmp_path / "runtime.db"), str(MIGRATION_PATH.parent))
    runner.ensure_schema_version_table()
    runner.apply(migration)
    runner.apply(migration)

    conn = sqlite3.connect(str(tmp_path / "runtime.db"))
    try:
        state_cols = [r[1] for r in conn.execute("PRAGMA table_info(topic_sync_state)")]
        cache_cols = [
            (r[1], r[5]) for r in conn.execute("PRAGMA table_info(chat_members_cache)")
        ]
        applied = [r[0] for r in conn.execute("SELECT version FROM schema_version")]
    finally:
        conn.close()

    assert state_cols == [
        "topic_id",
        "chat_id",
        "last_message_id",
        "last_sync_at",
        "truncated",
    ]
    assert cache_cols == [
        ("chat_id", 1),
        ("open_id", 2),
        ("name", 0),
        ("updated_at", 0),
    ]
    assert applied == [31]
    assert _norm_sql(MIGRATION_PATH.read_text(encoding="utf-8")) == _norm_sql(
        TS.SCHEMA_SQL
    )
