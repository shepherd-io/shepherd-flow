"""群话题会话键 · Group-topic session key = ``profile × project × topic``.

一张卡八件事，逐件给证据（Design: docs/design/session-and-memory.md §2.1.2）::

  ① 同话题**不同人**同会话（项目绑定域）；同一个人再说话仍是同一段
  ② 不同话题 / 不同群 ⇒ 不同会话
  ③ **未绑定项目** ⇒ 回落现有键（per-user），行为与接线前逐字一致
  ④ 私聊行为不变：按人复用、绑定表仍是 ``session_bindings``、无 project / 无话题
  ⑤ 旧键话题会话（per-user）封存为 ``scope_change``：**可读不可续**（消息一条不删）
  ⑥ `/new` ⇒ 共享会话封存 + 新世代（``generation`` 递增），两代都可读
  ⑦ ``topic_chat_binding``：同一话题只能属于一个群（不一致 ⇒ 拒绝 + 告警）
  ⑧ 迁移 030：可重放，且运行时自愈的形状与迁移逐列一致（PRAGMA 比对）
"""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

import pytest

from shepherd.gateway import project_binding
from shepherd.gateway.core import (
    END_REASON_MANUAL_NEW,
    END_REASON_SCOPE_CHANGE,
    SessionManager,
)
from shepherd.migration_runner import MigrationRunner

RUNTIME_MIGRATIONS = (
    Path(__file__).resolve().parent.parent
    / "src"
    / "shepherd"
    / "migrations-runtime"
)
MIGRATION_030 = RUNTIME_MIGRATIONS / "030_session_project_scope.sql"


# ── fixtures / helpers ───────────────────────────────────────────────


@pytest.fixture()
def sm(tmp_path):
    """真实 runtime.db 形状的 SessionManager（schema 自愈已跑）。"""
    manager = SessionManager(db_path=str(tmp_path / "runtime.db"), ttl=3600)
    manager.ensure_schema()
    return manager


def _bind_project(sm: SessionManager, chat_id: str, project_id: str) -> None:
    """绑定群 → 项目（走**真实** 029 DDL，不手抄建表语句）。"""
    project_binding.ensure_schema(sm.db_path)
    conn = sqlite3.connect(sm.db_path)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO project_groups "
            "(chat_id, project_id, bound_by, note) VALUES (?,?,?,?)",
            (chat_id, project_id, "human:ou_probe", ""),
        )
        conn.commit()
    finally:
        conn.close()


def _session_row(sm: SessionManager, session_id: str) -> dict:
    conn = sqlite3.connect(sm.db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
    finally:
        conn.close()
    assert row is not None, f"session {session_id} not found"
    return dict(row)


def _group(sm, user_id, chat_id="oc_group", topic_id="omt_a", profile_id="p1",
           project_id=None):
    """一条群聊话题入站（``project_id=None`` ⇒ 由本库解析，模拟网关管线）。"""
    if project_id is None:
        project_id = sm.resolve_project(chat_id)
    return sm.get_or_create(
        user_id=user_id,
        chat_id=chat_id,
        chat_type="group",
        profile_id=profile_id,
        topic_id=topic_id,
        project_id=project_id,
    )


# ── ① 同话题不同人 = 同一段会话 ──────────────────────────────────────


class TestSharedTopicSession:
    def test_two_speakers_in_one_topic_share_the_session(self, sm):
        _bind_project(sm, "oc_group", "prj-a")

        alice = _group(sm, "u_alice")
        bob = _group(sm, "u_bob")

        assert alice == bob, "同一话题里两个人必须是**同一段**会话（共享上下文）"
        row = _session_row(sm, alice)
        assert row["project_id"] == "prj-a"
        assert row["topic_id"] == "omt_a"
        assert row["generation"] == 1

    def test_same_speaker_keeps_reusing(self, sm):
        _bind_project(sm, "oc_group", "prj-a")
        first = _group(sm, "u_alice")
        assert _group(sm, "u_alice") == first

    def test_new_manager_instance_recovers_shared_session(self, sm):
        """冷路径：新进程（缓存清空）按 (profile, project, topic) 仍命中同一段。"""
        _bind_project(sm, "oc_group", "prj-a")
        first = _group(sm, "u_alice")

        other = SessionManager(db_path=sm.db_path, ttl=3600)
        other.ensure_schema()
        assert _group(other, "u_bob") == first

    def test_project_resolution_reads_this_db(self, sm, tmp_path):
        """项目解析必须读**会话所在**的库（不是进程级默认 runtime.db）。"""
        assert sm.resolve_project("oc_group") == ""
        _bind_project(sm, "oc_group", "prj-a")
        assert sm.resolve_project("oc_group") == "prj-a"
        assert sm.resolve_project("oc_unknown") == ""

    def test_unbound_project_is_not_an_error(self, sm):
        """表都不存在（没跑过 029）⇒ 未绑定，不抛异常。"""
        assert sm.resolve_project("oc_group") == ""


# ── ② 不同话题 / 不同群 = 不同会话 ───────────────────────────────────


class TestTopicAndChatIsolation:
    def test_two_topics_get_different_sessions(self, sm):
        _bind_project(sm, "oc_group", "prj-a")
        a = _group(sm, "u_alice", topic_id="omt_a")
        b = _group(sm, "u_alice", topic_id="omt_b")
        assert a != b, "不同话题不得共用同一会话"

    def test_two_groups_get_different_sessions(self, sm):
        _bind_project(sm, "oc_group_a", "prj-a")
        _bind_project(sm, "oc_group_b", "prj-a")
        a = _group(sm, "u_alice", chat_id="oc_group_a", topic_id="omt_a")
        b = _group(sm, "u_alice", chat_id="oc_group_b", topic_id="omt_b")
        assert a != b, "不同群不得共用同一会话"

    def test_two_agents_get_different_sessions(self, sm):
        """键里带 profile：同话题两个智能体各一段（路由给 N 个 = N 段会话）。"""
        _bind_project(sm, "oc_group", "prj-a")
        a = _group(sm, "u_alice", profile_id="p1")
        b = _group(sm, "u_alice", profile_id="p2")
        assert a != b

    def test_two_projects_get_different_sessions(self, sm):
        """同话题、不同项目域 ⇒ 不同会话（项目是隔离命名空间）。"""
        _bind_project(sm, "oc_group", "prj-a")
        a = _group(sm, "u_alice", project_id="prj-a")
        b = _group(sm, "u_alice", project_id="prj-b")
        assert a != b


# ── ③ 未绑定项目 ⇒ 回落现有键（per-user） ───────────────────────────


class TestUnboundFallback:
    def test_unbound_group_topic_keeps_per_user_key(self, sm):
        """未绑定项目 = 没有项目域命名空间 ⇒ 不共享（与接线前逐字一致）。"""
        alice = _group(sm, "u_alice")
        bob = _group(sm, "u_bob")

        assert alice != bob, "未绑定项目时不得跨人共享会话（回落现有键）"
        assert _session_row(sm, alice)["project_id"] == ""
        assert _session_row(sm, alice)["generation"] == 1

    def test_group_without_topic_keeps_per_user_key(self, sm):
        """session_scope=chat（无话题）⇒ 键里没有 topic/project，行为不变。"""
        _bind_project(sm, "oc_group", "prj-a")
        a = _group(sm, "u_alice", topic_id="")
        b = _group(sm, "u_bob", topic_id="")
        assert a != b
        assert _session_row(sm, a)["project_id"] == ""


# ── ④ 私聊行为不变 ──────────────────────────────────────────────────


class TestDirectMessageUnchanged:
    def test_dm_is_per_user_and_project_free(self, sm):
        d1 = sm.get_or_create("u_alice", "ou_dm", "dm", "p1")
        d2 = sm.get_or_create("u_alice", "ou_dm", "dm", "p1")
        d3 = sm.get_or_create("u_bob", "ou_dm", "dm", "p1")

        assert d1 == d2, "私聊同一个人必须复用"
        assert d1 != d3, "私聊不同人不得共用"
        row = _session_row(sm, d1)
        assert (row["project_id"], row["topic_id"], row["generation"]) == ("", "", 1)

    def test_dm_binding_still_uses_the_legacy_table(self, sm):
        d1 = sm.get_or_create("u_alice", "ou_dm", "dm", "p1")
        conn = sqlite3.connect(sm.db_path)
        try:
            rows = conn.execute(
                "SELECT session_id FROM session_bindings WHERE profile_id = 'p1'"
            ).fetchall()
            shared = conn.execute(
                "SELECT COUNT(*) FROM session_shared_bindings"
            ).fetchone()[0]
        finally:
            conn.close()
        assert [r[0] for r in rows] == [d1]
        assert shared == 0, "私聊不写共享绑定表"

    def test_project_binding_does_not_leak_into_dm(self, sm):
        """群绑了项目，同一个人私聊也不受影响（DM 的键里没有 project 维度）。"""
        _bind_project(sm, "ou_dm", "prj-a")  # 荒唐但必须无害
        d1 = sm.get_or_create("u_alice", "ou_dm", "dm", "p1")
        d2 = sm.get_or_create("u_alice", "ou_dm", "dm", "p1")
        assert d1 == d2
        assert _session_row(sm, d1)["project_id"] == ""


# ── ⑤ 旧会话可读不可续 ──────────────────────────────────────────────


class TestScopeChangeSealing:
    def test_legacy_topic_session_is_sealed_not_deleted(self, sm):
        # 1) 升级前：未绑定项目 ⇒ per-user 话题会话（旧键）
        legacy = _group(sm, "u_alice")
        sm.save_message(legacy, "user", "旧会话里说的话", sender_id="ou_alice")
        assert _session_row(sm, legacy)["ended_at"] is None

        # 2) 绑定项目后，同话题下别人说话 ⇒ 新共享会话
        _bind_project(sm, "oc_group", "prj-a")
        shared = _group(sm, "u_bob")

        assert shared != legacy
        row = _session_row(sm, legacy)
        assert row["ended_at"], "旧话题会话必须被封存（不可续）"
        assert row["end_reason"] == END_REASON_SCOPE_CHANGE
        # 可读：消息一条不删
        assert [m["content"] for m in sm.load_messages(legacy)] == ["旧会话里说的话"]

    def test_legacy_session_is_not_revived(self, sm):
        legacy = _group(sm, "u_alice")
        _bind_project(sm, "oc_group", "prj-a")
        shared = _group(sm, "u_bob")
        # 旧键路径（未传 project）也不能复活已封存的会话
        again = _group(sm, "u_alice", project_id="")
        assert again != legacy
        assert again != shared, "旧键回落在共享会话开着时也不得串用"


# ── ⑥ /new ⇒ 新世代 ─────────────────────────────────────────────────


class TestGeneration:
    def test_new_seals_shared_session_and_bumps_generation(self, sm):
        _bind_project(sm, "oc_group", "prj-a")
        gen1 = _group(sm, "u_alice")
        sm.save_message(gen1, "user", "第一代", sender_id="ou_alice")

        assert sm.end_session("u_alice", "oc_group", topic_id="omt_a") is True
        gen2 = _group(sm, "u_bob")

        assert gen2 != gen1
        assert _session_row(sm, gen2)["generation"] == 2
        sealed = _session_row(sm, gen1)
        assert sealed["ended_at"] and sealed["end_reason"] == END_REASON_MANUAL_NEW
        # 两代都可读（旧会话可读不可续）
        assert [m["content"] for m in sm.load_messages(gen1)] == ["第一代"]

    def test_new_only_ends_its_own_topic(self, sm):
        _bind_project(sm, "oc_group", "prj-a")
        topic_a = _group(sm, "u_alice", topic_id="omt_a")
        topic_b = _group(sm, "u_alice", topic_id="omt_b")

        sm.end_session("u_alice", "oc_group", topic_id="omt_a")
        next_b = _group(sm, "u_bob", topic_id="omt_b")

        assert _session_row(sm, topic_a)["ended_at"]
        assert _session_row(sm, topic_b)["ended_at"] is None
        assert next_b == topic_b, "别的话题的共享会话不得被 /new 掐掉"

    def test_generation_defaults_to_one_for_legacy_rows(self, sm):
        d1 = sm.get_or_create("u_alice", "ou_dm", "dm", "p1")
        assert _session_row(sm, d1)["generation"] == 1


# ── ⑦ 话题 → 群 一致性 ──────────────────────────────────────────────


class TestTopicChatBinding:
    def test_first_claim_wins_and_same_chat_is_ok(self, sm):
        assert sm.ensure_topic_chat("omt_a", "oc_group") is True
        assert sm.ensure_topic_chat("omt_a", "oc_group") is True

    def test_conflict_is_rejected_and_logged(self, sm, caplog):
        assert sm.ensure_topic_chat("omt_a", "oc_group_a") is True
        with caplog.at_level(logging.WARNING, logger="shepherd.gateway.core"):
            assert sm.ensure_topic_chat("omt_a", "oc_group_b") is False
        assert any("话题归属冲突" in r.getMessage() for r in caplog.records)

        conn = sqlite3.connect(sm.db_path)
        try:
            owner = conn.execute(
                "SELECT chat_id FROM topic_chat_binding WHERE topic_id = 'omt_a'"
            ).fetchone()[0]
        finally:
            conn.close()
        assert owner == "oc_group_a", "冲突时不得覆盖原归属"

    def test_empty_topic_is_always_ok(self, sm):
        assert sm.ensure_topic_chat("", "oc_group") is True


# ── ⑧ 消息发言人 + 排序 ─────────────────────────────────────────────


class TestMessageSenders:
    def test_load_messages_returns_senders(self, sm):
        sid = sm.get_or_create("u_alice", "ou_dm", "dm", "p1")
        sm.save_message(sid, "user", "hi", sender_id="ou_alice",
                        sender_name="Alice", sender_type="user")
        sm.save_message(sid, "assistant", "hello", sender_id="p1",
                        sender_name="p1", sender_type="bot")

        rows = sm.load_messages(sid)
        assert [(r["role"], r["sender_id"], r["sender_name"], r["sender_type"])
                for r in rows] == [
            ("user", "ou_alice", "Alice", "user"),
            ("assistant", "p1", "p1", "bot"),
        ]

    def test_same_second_messages_order_by_id(self, sm):
        """``created_at`` 秒级 ⇒ 同秒多条按自增 id（插入序）定先后。"""
        sid = sm.get_or_create("u_alice", "ou_dm", "dm", "p1")
        for i in range(3):
            sm.save_message(sid, "user", f"m{i}", sender_id=f"ou_{i}")
        conn = sqlite3.connect(sm.db_path)
        try:
            conn.execute(
                "UPDATE messages SET created_at = '2026-01-01 00:00:00' "
                "WHERE session_id = ?",
                (sid,),
            )
            conn.commit()
        finally:
            conn.close()

        assert [r["content"] for r in sm.load_messages(sid)] == ["m0", "m1", "m2"]
        assert [r["sender_id"] for r in sm.load_messages(sid)] == ["ou_0", "ou_1", "ou_2"]

    def test_sender_columns_exist_on_old_db(self, tmp_path):
        """老库（没有发言人列）打开后自愈补列；老消息读出来是空串。"""
        db = tmp_path / "runtime.db"
        conn = sqlite3.connect(db)
        try:
            conn.executescript(
                """
                CREATE TABLE sessions (
                    id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL,
                    user_id TEXT,
                    platform TEXT DEFAULT 'feishu',
                    mode TEXT DEFAULT 'daily',
                    message_count INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now','localtime')),
                    updated_at TEXT DEFAULT (datetime('now','localtime')),
                    ended_at TEXT
                );
                CREATE TABLE messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    turn_number INTEGER,
                    created_at TEXT DEFAULT (datetime('now','localtime'))
                );
                INSERT INTO sessions (id, profile_id, user_id) VALUES ('s1','p1','u1');
                INSERT INTO messages (session_id, role, content) VALUES ('s1','user','旧消息');
                """
            )
            conn.commit()
        finally:
            conn.close()

        manager = SessionManager(db_path=str(db), ttl=3600)
        manager.ensure_schema()

        rows = manager.load_messages("s1")
        assert rows == [
            {"role": "user", "content": "旧消息", "sender_id": "",
             "sender_name": "", "sender_type": "", "sender_uid": ""}
        ]
        manager.save_message("s1", "user", "新消息", sender_id="ou_x", sender_uid="u_16")
        last = manager.load_messages("s1")[-1]
        assert last["sender_id"] == "ou_x"
        assert last["sender_uid"] == "u_16"


# ── ⑨ 迁移 030 ↔ 运行时自愈 ─────────────────────────────────────────


def _old_runtime_db(path: Path) -> None:
    """升级前的 runtime.db 形状：sessions 无 chat_id/topic/project/generation，
    messages 无 speaker 列，没有任何绑定表。"""
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                profile_id TEXT NOT NULL,
                user_id TEXT,
                platform TEXT DEFAULT 'feishu',
                mode TEXT DEFAULT 'daily',
                title TEXT,
                message_count INTEGER DEFAULT 0,
                token_count INTEGER DEFAULT 0,
                compression_count INTEGER DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now','localtime')),
                updated_at TEXT DEFAULT (datetime('now','localtime')),
                ended_at TEXT
            );
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                tool_call_id TEXT,
                tool_name TEXT,
                token_count INTEGER,
                turn_number INTEGER,
                is_compressed INTEGER DEFAULT 0,
                compression_id TEXT,
                created_at TEXT DEFAULT (datetime('now','localtime'))
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


def _table_info(db: Path, table: str) -> list[tuple]:
    conn = sqlite3.connect(str(db))
    try:
        return [
            (r[1], r[2], r[3], r[4], r[5])
            for r in conn.execute(f'PRAGMA table_info("{table}")')
        ]
    finally:
        conn.close()


class TestMigration030:
    def test_migration_is_replayable(self, tmp_path):
        assert MIGRATION_030.is_file()
        db = tmp_path / "runtime.db"
        _old_runtime_db(db)
        runner = MigrationRunner(str(db), str(RUNTIME_MIGRATIONS))
        # 真实升级路径：027 → 028 → 029 → 030 → 031（030 的索引依赖 027 的 topic_id）
        runner.run_all()
        runner.run_all()  # 幂等：第二次无事可做

        conn = sqlite3.connect(str(db))
        try:
            applied = [r[0] for r in conn.execute("SELECT version FROM schema_version")]
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        finally:
            conn.close()

        # 目录就是唯一真源：新加一条运行时迁移不该让本断言变成变更探测器
        expected = sorted(int(p.name[:3]) for p in RUNTIME_MIGRATIONS.glob("*.sql"))
        assert applied == expected
        assert {"session_shared_bindings", "topic_chat_binding"} <= tables
        assert {"sender_id", "sender_name", "sender_type"} <= {
            c[0] for c in _table_info(db, "messages")
        }
        assert {"project_id", "generation"} <= {
            c[0] for c in _table_info(db, "sessions")
        }

    def test_runtime_selfheal_matches_migration_shape(self, tmp_path):
        """迁移出来的形状 == 网关自愈出来的形状（逐列 PRAGMA 比对）。"""
        migrated = tmp_path / "runtime.db"
        _old_runtime_db(migrated)
        MigrationRunner(str(migrated), str(RUNTIME_MIGRATIONS)).run_all()

        healed = tmp_path / "healed.db"
        manager = SessionManager(db_path=str(healed), ttl=3600)
        manager.ensure_schema()

        for table in (
            "topic_chat_binding",
            "session_shared_bindings",
        ):
            assert _table_info(migrated, table) == _table_info(healed, table), table

        for table, columns in (
            ("sessions", {"project_id", "generation"}),
            ("messages", {"sender_id", "sender_name", "sender_type"}),
        ):
            left = {c[0]: c for c in _table_info(migrated, table)}
            right = {c[0]: c for c in _table_info(healed, table)}
            for col in columns:
                assert left[col] == right[col], f"{table}.{col} 形状不一致"

    def test_migration_declares_runtime_carrier(self):
        head = MIGRATION_030.read_text(encoding="utf-8")[:2000]
        assert "carrier-db: runtime" in head


# ── ⑩ 会话键落库形状 ────────────────────────────────────────────────


class TestSessionsSchema:
    def test_scope_columns_exist(self, sm):
        cols = {c[0] for c in _table_info(Path(sm.db_path), "sessions")}
        assert {"chat_id", "topic_id", "project_id", "generation"} <= cols

    def test_legacy_rows_default_to_no_project_and_generation_one(self, sm):
        sid = sm.get_or_create("u_alice", "ou_dm", "dm", "p1")
        row = _session_row(sm, sid)
        assert row["project_id"] == ""
        assert row["generation"] == 1
        assert row["chat_id"] == "ou_dm"


# ── ⑪ 端点：共享会话的「谁说的」进上下文 ────────────────────────────


class TestSpeakerDecoration:
    def test_history_gets_speaker_prefix_only_for_shared(self, sm):
        from shepherd.gateway.core import _with_speaker

        shared_row = {"role": "user", "content": "hi", "sender_id": "ou_bob",
                      "sender_name": "Bob", "sender_type": "user"}
        assert _with_speaker(shared_row)["content"] == "【Bob · ou_bob】hi"
        # uid 优先于 open_id（跨应用稳定的人）
        with_uid = {"role": "user", "content": "hi", "sender_id": "ou_bob",
                    "sender_name": "Bob", "sender_type": "user", "sender_uid": "u_16"}
        assert _with_speaker(with_uid)["content"] == "【Bob · u_16】hi"
        # 名字缺失 ⇒ 用 id（宁可留 id，也不留空）
        only_id = {"role": "user", "content": "hi", "sender_id": "ou_bob",
                   "sender_name": "", "sender_type": "user"}
        assert _with_speaker(only_id)["content"] == "【ou_bob】hi"
        # assistant 行不加（本体的话不是成员的话）
        assistant = {"role": "assistant", "content": "hello", "sender_id": "p1",
                     "sender_name": "p1", "sender_type": "bot"}
        assert _with_speaker(assistant)["content"] == "hello"
        # 没发言人（老消息）⇒ 原样
        old = {"role": "user", "content": "hi", "sender_id": "",
               "sender_name": "", "sender_type": ""}
        assert _with_speaker(old)["content"] == "hi"
