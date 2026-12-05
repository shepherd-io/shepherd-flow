"""people_lookup：名字 / open_id / uid 三个入口都能找到同一个人."""

from __future__ import annotations

import sqlite3

import pytest

from shepherd.gateway import people_lookup as PL


@pytest.fixture()
def runtime(tmp_path):
    path = tmp_path / "runtime.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            chat_id TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            sender_id TEXT NOT NULL DEFAULT '',
            sender_name TEXT NOT NULL DEFAULT '',
            sender_type TEXT NOT NULL DEFAULT '',
            sender_uid TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE chat_members_cache (
            chat_id TEXT NOT NULL,
            open_id TEXT NOT NULL,
            name TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (chat_id, open_id)
        );
        INSERT INTO sessions (id, chat_id) VALUES ('s1', 'oc_a'), ('s2', 'oc_b');
        INSERT INTO messages (session_id, sender_id, sender_name, sender_type, sender_uid)
        VALUES
            ('s1', 'ou_zhang', '张三', 'user', 'uid_zhang'),
            ('s1', 'ou_li',    '李四',   'user', 'uid_li'),
            ('s2', 'ou_wang1', '王伟',   'user', 'uid_wang1'),
            ('s2', 'ou_wang2', '王伟',   'user', 'uid_wang2');
        INSERT INTO chat_members_cache (chat_id, open_id, name, updated_at)
        VALUES ('oc_a', 'ou_zhang', '张三', '2026-12-05 16:00:00');
        """
    )
    conn.commit()
    conn.close()
    return str(path)


def test_open_id_exact(runtime):
    refs = PL.resolve_person("ou_zhang", db_path=runtime)
    assert refs and refs[0].matched_by == "open_id"
    assert refs[0].name == "张三"
    assert refs[0].uid == "uid_zhang"


def test_uid_exact(runtime):
    refs = PL.resolve_person("uid_zhang", db_path=runtime)
    assert refs and refs[0].matched_by == "uid"
    assert refs[0].open_id == "ou_zhang"


def test_name_exact(runtime):
    refs = PL.resolve_person("张三", db_path=runtime)
    assert len(refs) == 1
    assert refs[0].matched_by == "name_exact"
    assert refs[0].open_id == "ou_zhang"


def test_name_partial(runtime):
    refs = PL.resolve_person("张", db_path=runtime)
    assert refs and refs[0].matched_by == "name_partial"


def test_same_name_returns_all_candidates(runtime):
    refs = PL.resolve_person("王伟", db_path=runtime)
    assert {r.uid for r in refs} == {"uid_wang1", "uid_wang2"}


def test_chat_filter(runtime):
    assert PL.resolve_person("王伟", chat_id="oc_a", db_path=runtime) == []
    assert len(PL.resolve_person("王伟", chat_id="oc_b", db_path=runtime)) == 2


def test_unknown_returns_empty(runtime):
    assert PL.resolve_person("查无此人", db_path=runtime) == []
    assert PL.resolve_person("", db_path=runtime) == []
