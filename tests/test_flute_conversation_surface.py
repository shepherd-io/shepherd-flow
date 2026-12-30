"""牧笛会话义务状态的持久读面与只读 CLI（GitHub #307）.

设计：``docs/design/flute-adapter.md`` §3.11（0.8.3 · #307）。

验收点 · Coverage:

  A. 迁移 039 + 写穿 DDL 逐句一致（``-- carrier-db: runtime``、主键 / 索引 / CHECK 状态域），
     迁移可重放、对老库幂等；运行时迁移版本序列连续且含 039。
  B. 写穿（write-through）：``note_open`` / ``note_awaiting`` / ``finalize_round`` /
     ``mark_written`` / ``clear_awaiting`` / ``_note_unclosed`` / ``_clear_unclosed``
     各自把会话义务状态落到 ``flute_conversation_surface``；``note_open`` **不覆盖**
     ``awaiting_feedback``；``since`` 只在状态迁移时重置。
  C. 启动回灌：``awaiting_feedback`` / ``unclosed`` 回灌内存（``surface_notice()`` 重启后
     仍可见）；残留 ``open`` 转 ``unclosed`` ＋ ``reason='process-restart'``。
  D. 多 profile 隔离：共享 ``runtime.db`` 时读写都按 ``profile_id`` 过滤；不回灌别人的行。
  E. 只读 CLI：``shepherd flute status [--profile] [--json]`` —— JSON 字段 / 排序 /
     ``next_speaker`` 派生 / 空结果退 0 / 表缺失或库不在退非零 / 只读连接（不建表、不写）/
     不输出消息正文 / 不解析 ``flute.db``。
  F. 写穿失败只 warning：不改内存语义、不抛、不阻塞回合。
  G. 网关启动接线：``configure_runtime`` 在适配器启动后置位、回灌在补投之后。
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import sqlite3
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import shepherd.cli as cli
from shepherd import flute_closure as fc
from shepherd import flute_surface as fs
from shepherd.migration_runner import Migration, MigrationRunner

SRC = Path(__file__).resolve().parents[1] / "src" / "shepherd"
RUN_FEISHU = SRC / "gateway" / "run_feishu.py"
MIGRATION_039 = SRC / "migrations-runtime" / "039_flute_conversation_surface.sql"

TABLE = "flute_conversation_surface"
PEER = "shepherd:peer-a"
PEER_B = "shepherd:peer-b"
CONV = "conv-abc123"
CONV_B = "conv-def456"


# ══════════════════════════════════════════════════════════════════════
# helpers
# ══════════════════════════════════════════════════════════════════════

@pytest.fixture(autouse=True)
def _clean_closure_state():
    fc.reset_state()
    yield
    fc.reset_state()


def _connect(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(db: Path, table: str = TABLE) -> bool:
    conn = _connect(db)
    try:
        return (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
            ).fetchone()
            is not None
        )
    finally:
        conn.close()


def _rows(db: Path, profile_id: str | None = None) -> list[dict]:
    conn = _connect(db)
    try:
        sql = f"SELECT * FROM {TABLE}"
        params: tuple = ()
        if profile_id is not None:
            sql += " WHERE profile_id = ?"
            params = (profile_id,)
        return [dict(r) for r in conn.execute(sql + " ORDER BY rowid", params)]
    finally:
        conn.close()


def _set_updated_at(db: Path, *, peer_key: str, conversation_id: str, when: str) -> None:
    conn = _connect(db)
    try:
        conn.execute(
            f"UPDATE {TABLE} SET updated_at = ? WHERE peer_key = ? AND conversation_id = ?",
            (when, peer_key, conversation_id),
        )
        conn.commit()
    finally:
        conn.close()


def _bind(db: Path, *, profile_id: str = "probe", turn_id: str = "turn-1"):
    return fc.bind_turn(turn_id, db_path=str(db), profile_id=profile_id)


def _assert_no_row(db: Path, *, peer_key: str, conversation_id: str, profile_id: str = "probe") -> None:
    assert [
        r for r in _rows(db, profile_id)
        if r["peer_key"] == peer_key and r["conversation_id"] == conversation_id
    ] == []


def _normalized_statements(sql: str) -> list[str]:
    """与 ``test_flute_closure_durability`` 同一个归一化（逐句 casefold + 空白折叠）."""
    statements: list[str] = []
    buf: list[str] = []
    for line in sql.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        buf.append(line)
        joined = "\n".join(buf)
        if sqlite3.complete_statement(joined):
            statements.append(" ".join(joined.split()).casefold().rstrip(";").strip())
            buf = []
    return statements


def _cli_run(monkeypatch, *argv: str) -> int:
    """走**真的** argparse + dispatch（不直接调 handler）."""
    monkeypatch.setattr(sys, "argv", ["shepherd", *argv])
    args = cli._parse_args()
    rc = cli._handle_subcommand(args)
    assert rc is not None, f"flute 子命令没接上 dispatch：{argv!r}"
    return rc


# ══════════════════════════════════════════════════════════════════════
# A. 迁移 039 + DDL 一致性
# ══════════════════════════════════════════════════════════════════════

def test_runtime_ddl_matches_migration_039():
    file_statements = _normalized_statements(MIGRATION_039.read_text(encoding="utf-8"))
    runtime_statements = [
        " ".join(statement.split()).casefold().rstrip(";").strip()
        for statement in fs.SURFACE_DDL
    ]
    assert runtime_statements == file_statements, (
        "039_flute_conversation_surface.sql 与 flute_surface.py::SURFACE_DDL 已漂移；"
        "改 DDL 时两边同时改"
    )
    assert any(s.startswith("create table") for s in file_statements)
    assert any(s.startswith("create index") for s in file_statements)


def test_runtime_migration_sequence_is_contiguous_and_includes_039():
    """迁移基线断言：运行时迁移版本号唯一升序、无空洞、且含 039（目录是唯一真源）."""
    files = sorted((SRC / "migrations-runtime").glob("*.sql"))
    versions = [int(p.name[:3]) for p in files]
    assert versions == sorted(set(versions)), f"运行时迁移版本号重复/乱序: {versions}"
    assert versions == list(range(versions[0], versions[-1] + 1)), (
        f"运行时迁移版本号有空洞: {versions}"
    )
    assert 39 in versions
    assert versions[-1] >= 39
    assert MIGRATION_039.name in {p.name for p in files}


def test_migration_039_declares_runtime_carrier_and_is_idempotent(tmp_path):
    db = tmp_path / "runtime.db"
    fc.ClosureOutbox(str(db))  # 老库形态（有 037 的 outbox，没有 039 的表）
    runner = MigrationRunner(str(db), migrations_dir=str(MIGRATION_039.parent))
    runner.ensure_schema_version_table()
    migration = Migration(
        version=39,
        name=MIGRATION_039.stem,
        path=str(MIGRATION_039),
        description="039_flute_conversation_surface",
    )
    assert MigrationRunner._declared_carrier(migration) == "runtime"
    assert not _table_exists(db)

    runner.apply(migration)
    assert _table_exists(db)
    conn = _connect(db)
    try:
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({TABLE})")]
        pk = [
            r[1] for r in sorted(
                (r for r in conn.execute(f"PRAGMA table_info({TABLE})") if r[5]),
                key=lambda r: r[5],
            )
        ]
        indexed = [r[2] for r in conn.execute(f"PRAGMA index_info(idx_{TABLE}_state)")]
        table_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (TABLE,)
        ).fetchone()[0]
    finally:
        conn.close()
    assert cols == [
        "profile_id", "peer_key", "conversation_id", "target", "state",
        "story_id", "reason", "turn_id", "since", "updated_at",
    ]
    assert pk == ["profile_id", "peer_key", "conversation_id"]
    assert indexed == ["profile_id", "state", "updated_at"]
    assert "open" in table_sql and "unclosed" in table_sql and "awaiting_feedback" in table_sql

    # 重放同一迁移不报错、账本不重复
    runner.apply(migration)
    assert runner.get_applied_versions() == {39}


def test_migration_039_rejects_unknown_state(tmp_path):
    db = tmp_path / "runtime.db"
    fs.SurfaceStore(str(db), profile_id="probe")
    conn = _connect(db)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"INSERT INTO {TABLE} (profile_id, peer_key, conversation_id, state) "
                "VALUES ('probe', ?, '', 'bogus')",
                (PEER,),
            )
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════
# B. 写穿：状态迁移 → 表行
# ══════════════════════════════════════════════════════════════════════

def test_note_open_writes_an_open_row(tmp_path):
    db = tmp_path / "runtime.db"
    _bind(db, turn_id="turn-open")
    fc.begin_round(peer=PEER, conversation_id=CONV)
    fc.note_open(PEER, conversation_id=CONV)

    rows = _rows(db)
    assert len(rows) == 1
    row = rows[0]
    assert row["profile_id"] == "probe"
    assert row["peer_key"] == PEER
    assert row["conversation_id"] == CONV
    assert row["target"] == PEER
    assert row["state"] == "open"
    assert row["turn_id"] == "turn-open"
    assert row["reason"] == ""
    assert row["since"] and row["updated_at"]


def test_note_open_does_not_overwrite_awaiting_feedback(tmp_path):
    db = tmp_path / "runtime.db"
    _bind(db)
    fc.note_awaiting(PEER, conversation_id=CONV, story_id="story-1")
    before = _rows(db)[0]

    fc.note_open(PEER, conversation_id=CONV)

    rows = _rows(db)
    assert len(rows) == 1
    assert rows[0]["state"] == "awaiting_feedback"
    assert rows[0]["story_id"] == "story-1"
    assert rows[0]["since"] == before["since"]


def test_note_awaiting_overwrites_open_and_records_story_and_turn(tmp_path):
    db = tmp_path / "runtime.db"
    _bind(db, turn_id="turn-open")
    fc.begin_round(peer=PEER, conversation_id=CONV)
    fc.note_open(PEER, conversation_id=CONV)

    fc.bind_turn("turn-await", db_path=str(db), profile_id="probe")
    fc.note_awaiting(PEER, conversation_id=CONV, story_id="story-42")

    rows = _rows(db)
    assert len(rows) == 1
    row = rows[0]
    assert row["state"] == "awaiting_feedback"
    assert row["story_id"] == "story-42"
    assert row["reason"] == ""
    assert row["turn_id"] == "turn-await"


def test_since_is_reset_only_on_a_state_transition(tmp_path):
    db = tmp_path / "runtime.db"
    _bind(db)
    fc.note_open(PEER, conversation_id=CONV)
    conn = _connect(db)
    try:
        conn.execute(
            f"UPDATE {TABLE} SET since = '2026-01-01 00:00:00' "
            "WHERE peer_key = ? AND conversation_id = ?",
            (PEER, CONV),
        )
        conn.commit()
    finally:
        conn.close()

    # 同状态重复写 ⇒ since 不重置（「进入当前状态的时间」），updated_at 仍刷新
    fs.SurfaceStore(str(db), profile_id="probe").upsert(
        peer_key=PEER, conversation_id=CONV, state="open", turn_id="turn-2"
    )
    same = _rows(db)[0]
    assert same["state"] == "open"
    assert same["since"] == "2026-01-01 00:00:00"
    assert same["turn_id"] == "turn-2"

    # 跨状态迁移 ⇒ since 置当前时刻（不再是那枚旧时间）
    fs.SurfaceStore(str(db), profile_id="probe").upsert(
        peer_key=PEER, conversation_id=CONV, state="awaiting_feedback"
    )
    moved = _rows(db)[0]
    assert moved["state"] == "awaiting_feedback"
    assert moved["since"] != "2026-01-01 00:00:00"
    # 状态原因属于当前状态：从 awaiting 转回 open 时不沿用 awaiting 的字段
    store = fs.SurfaceStore(str(db), profile_id="probe")
    store.upsert(peer_key=PEER, conversation_id=CONV, state="awaiting_feedback",
                 story_id="story-1")
    store.upsert(peer_key=PEER, conversation_id=CONV, state="unclosed",
                 reason="no-declaration")
    after = _rows(db)[0]
    assert (after["state"], after["story_id"], after["reason"]) == (
        "unclosed", "", "no-declaration"
    )


def test_finalize_round_marks_unclosed_with_no_declaration(tmp_path):
    db = tmp_path / "runtime.db"
    _bind(db, turn_id="turn-u")
    fc.begin_round(peer=PEER, conversation_id=CONV)
    fc.note_open(PEER, conversation_id=CONV)
    report = fc.finalize_round()

    assert report["unclosed"] == [f"{PEER}@{CONV}"]
    row = _rows(db)[0]
    assert row["state"] == "unclosed"
    assert row["reason"] == "no-declaration"
    assert row["turn_id"] == "turn-u"
    assert row["updated_at"] >= row["since"]


def test_finalize_round_after_note_awaiting_keeps_the_awaiting_row(tmp_path):
    db = tmp_path / "runtime.db"
    _bind(db)
    fc.begin_round(peer=PEER, conversation_id=CONV)
    fc.note_open(PEER, conversation_id=CONV)
    fc.note_awaiting(PEER, conversation_id=CONV, story_id="story-1")
    fc.finalize_round()

    rows = _rows(db)
    assert len(rows) == 1
    assert rows[0]["state"] == "awaiting_feedback"
    assert rows[0]["story_id"] == "story-1"


def test_write_out_closes_the_surface_row(tmp_path):
    db = tmp_path / "runtime.db"
    _bind(db)
    fc.begin_round(peer=PEER, conversation_id=CONV)
    fc.note_open(PEER, conversation_id=CONV)
    fc.declare_closure(
        target=PEER, closure_type="deliver", body="交付正文",
        conversation_id=CONV, story_id="story-1",
    )

    async def deliver(record):
        return True

    outcomes = asyncio.run(fc.write_declared_closures(deliver))
    assert [o["ok"] for o in outcomes] == [True]
    _assert_no_row(db, peer_key=PEER, conversation_id=CONV)

    fc.finalize_round()
    _assert_no_row(db, peer_key=PEER, conversation_id=CONV)


def test_mark_written_deletes_the_row(tmp_path):
    db = tmp_path / "runtime.db"
    _bind(db)
    fc.begin_round(peer=PEER, conversation_id=CONV)
    fc.note_open(PEER, conversation_id=CONV)
    fc.finalize_round()  # unclosed 行落库
    assert _rows(db)[0]["state"] == "unclosed"

    fc.mark_written(PEER, conversation_id=CONV)
    assert _rows(db) == []


def test_clear_awaiting_deletes_only_the_awaiting_row(tmp_path):
    db = tmp_path / "runtime.db"
    _bind(db)
    fc.note_awaiting(PEER, conversation_id=CONV, story_id="story-1")
    fc.note_awaiting(PEER_B, conversation_id=CONV_B, story_id="story-2")

    assert fc.clear_awaiting(PEER, conversation_id=CONV) is True
    rows = _rows(db)
    assert [(r["peer_key"], r["conversation_id"]) for r in rows] == [(PEER_B, CONV_B)]
    assert rows[0]["state"] == "awaiting_feedback"
    assert fc.clear_awaiting(PEER, conversation_id=CONV) is False
    assert len(_rows(db)) == 1


def test_clear_awaiting_leaves_unclosed_rows_alone(tmp_path):
    db = tmp_path / "runtime.db"
    _bind(db)
    fc.begin_round(peer=PEER, conversation_id=CONV)
    fc.note_open(PEER, conversation_id=CONV)
    fc.finalize_round()  # PEER@CONV ⇒ unclosed
    fc.note_awaiting(PEER_B, conversation_id=CONV_B)

    fc.clear_awaiting(PEER, conversation_id=CONV)
    rows = _rows(db)
    assert [(r["peer_key"], r["state"]) for r in rows] == [
        (PEER, "unclosed"),
        (PEER_B, "awaiting_feedback"),
    ]


def test_private_unclosed_hooks_write_through_with_an_explicit_binding(tmp_path):
    db = tmp_path / "runtime.db"
    binding = {"db_path": str(db), "profile_id": "probe", "turn_id": ""}
    key = (PEER, CONV)

    fc._note_unclosed(key, "replay-failed", binding=binding)
    row = _rows(db)[0]
    assert (row["state"], row["reason"]) == ("unclosed", "replay-failed")

    fc._clear_unclosed(key, binding=binding)
    assert _rows(db) == []


def test_memory_only_when_no_runtime_target(tmp_path):
    """没有绑定 / 没有进程级运行时目标 ⇒ 纯内存（不写任何表，行为与 #307 之前一致）."""
    db = tmp_path / "runtime.db"
    fc.begin_round(peer=PEER, conversation_id=CONV)
    fc.note_open(PEER, conversation_id=CONV)
    fc.note_awaiting(PEER, conversation_id=CONV, story_id="story-1")
    fc.finalize_round()

    assert not db.exists()
    assert len(fc.awaiting_sessions()) == 1
    assert len(fc.unclosed_sessions()) == 0


# ══════════════════════════════════════════════════════════════════════
# C. 启动回灌 · Hydrate on restart
# ══════════════════════════════════════════════════════════════════════

def test_restart_hydrates_awaiting_and_unclosed_into_memory(tmp_path):
    db = tmp_path / "runtime.db"
    _bind(db)
    fc.note_awaiting(PEER, conversation_id=CONV, story_id="story-7")
    fc._note_unclosed((PEER_B, CONV_B), "replay-failed")

    # 模拟重启：内存全清（只剩 runtime.db 的行）
    fc.reset_state()
    assert fc.visible_surface() == {"awaiting": [], "unclosed": []}

    summary = fc.hydrate_surface("probe", str(db))
    assert summary == {"awaiting": 1, "unclosed": 1, "restarted": 0}

    awaiting = fc.awaiting_sessions()
    assert [(r["target"], r["conversation_id"], r["story_id"]) for r in awaiting] == [
        (PEER, CONV, "story-7")
    ]
    unclosed = fc.unclosed_sessions()
    assert [(r["target"], r["conversation_id"], r["reason"]) for r in unclosed] == [
        (PEER_B, CONV_B, "replay-failed")
    ]
    notice = fc.surface_notice()
    assert f"待答={PEER}@{CONV}" in notice
    assert f"未闭合={PEER_B}@{CONV_B}" in notice


def test_restart_turns_leftover_open_into_unclosed_process_restart(tmp_path):
    db = tmp_path / "runtime.db"
    _bind(db)
    fc.begin_round(peer=PEER, conversation_id=CONV)
    fc.note_open(PEER, conversation_id=CONV)  # 回合进行中 → 进程中断
    assert _rows(db)[0]["state"] == "open"

    fc.reset_state()
    summary = fc.hydrate_surface("probe", str(db))
    assert summary == {"awaiting": 0, "unclosed": 1, "restarted": 1}

    row = _rows(db)[0]
    assert row["state"] == "unclosed"
    assert row["reason"] == "process-restart"
    unclosed = fc.unclosed_sessions()
    assert [(r["target"], r["conversation_id"], r["reason"]) for r in unclosed] == [
        (PEER, CONV, "process-restart")
    ]
    assert "未闭合=" in fc.surface_notice()

    # 回灌幂等：再跑一次不会又转一次 / 不重复计数
    summary2 = fc.hydrate_surface("probe", str(db))
    assert summary2 == {"awaiting": 0, "unclosed": 1, "restarted": 0}


# ══════════════════════════════════════════════════════════════════════
# D. 多 profile 隔离
# ══════════════════════════════════════════════════════════════════════

def test_hydrate_and_rows_are_scoped_to_one_profile(tmp_path):
    db = tmp_path / "runtime.db"
    _bind(db, profile_id="profile-a")
    fc.note_awaiting(PEER, conversation_id=CONV, story_id="story-a")
    _bind(db, profile_id="profile-b")
    fc.note_awaiting(PEER_B, conversation_id=CONV_B, story_id="story-b")

    assert [r["profile_id"] for r in _rows(db)] == ["profile-a", "profile-b"]
    assert [r["peer"] for r in fs.SurfaceStore(str(db), profile_id="profile-a").rows()] == [PEER]
    assert [r["peer"] for r in fs.SurfaceStore(str(db), profile_id="profile-b").rows()] == [PEER_B]
    assert fs.SurfaceStore(str(db), profile_id="profile-c").rows() == []

    fc.reset_state()
    summary = fc.hydrate_surface("profile-a", str(db))
    assert summary == {"awaiting": 1, "unclosed": 0, "restarted": 0}
    assert [r["target"] for r in fc.awaiting_sessions()] == [PEER]

    # 另一个 profile 的行没被动过
    other = [r for r in _rows(db) if r["profile_id"] == "profile-b"]
    assert [(r["peer_key"], r["state"]) for r in other] == [(PEER_B, "awaiting_feedback")]


def test_delete_never_crosses_profile_boundaries(tmp_path):
    db = tmp_path / "runtime.db"
    _bind(db, profile_id="profile-a")
    fc.note_awaiting(PEER, conversation_id=CONV)

    store_b = fs.SurfaceStore(str(db), profile_id="profile-b")
    assert store_b.delete(peer_key=PEER, conversation_id=CONV) == 0
    assert store_b.delete(peer_key=PEER, all_conversations=True) == 0
    assert len(_rows(db, "profile-a")) == 1


def test_same_peer_and_conversation_in_two_profiles_are_two_rows(tmp_path):
    db = tmp_path / "runtime.db"
    _bind(db, profile_id="profile-a")
    fc.note_awaiting(PEER, conversation_id=CONV, story_id="a")
    _bind(db, profile_id="profile-b")
    fc.note_open(PEER, conversation_id=CONV)

    rows = _rows(db)
    assert sorted((r["profile_id"], r["state"]) for r in rows) == [
        ("profile-a", "awaiting_feedback"),
        ("profile-b", "open"),
    ]


# ══════════════════════════════════════════════════════════════════════
# E. 只读 CLI · `shepherd flute status`
# ══════════════════════════════════════════════════════════════════════

@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    """隔离 SHEPHERD_HOME（runtime.db 走 paths.get_runtime_db_path）."""
    shome = tmp_path / "shome"
    (shome / "data").mkdir(parents=True)
    monkeypatch.setenv("SHEPHERD_HOME", str(shome))
    monkeypatch.delenv("SHEPHERD_PROFILE", raising=False)
    monkeypatch.delenv("SHEPHERD_RUNTIME_DB_PATH", raising=False)
    # 只读面不解析 flute.db（消息库不是状态读面）⇒ 指向一个不会存在的路径
    monkeypatch.setenv("SHEPHERD_FLUTE_DB", str(tmp_path / "no-such-flute.db"))
    return {"home": shome, "data": shome / "data", "db": shome / "data" / "runtime.db"}


def test_cli_status_json_fields_order_and_next_speaker(cli_env, monkeypatch, capsys):
    db = cli_env["db"]
    store = fs.SurfaceStore(str(db), profile_id="default")
    store.upsert(peer_key=PEER_B, conversation_id=CONV_B, state="awaiting_feedback",
                 story_id="story-2")
    store.upsert(peer_key=PEER, conversation_id=CONV, state="unclosed",
                 reason="no-declaration")
    store.upsert(peer_key="shepherd:peer-c", conversation_id="", state="open")
    _set_updated_at(db, peer_key=PEER_B, conversation_id=CONV_B, when="2026-01-01 00:00:01")
    _set_updated_at(db, peer_key=PEER, conversation_id=CONV, when="2026-01-01 00:00:02")
    _set_updated_at(db, peer_key="shepherd:peer-c", conversation_id="", when="2026-01-01 00:00:03")

    assert _cli_run(monkeypatch, "flute", "status", "--json") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["profile"] == "default"
    convs = out["conversations"]
    assert [c["peer"] for c in convs] == [PEER_B, PEER, "shepherd:peer-c"]  # updated_at 升序
    assert [c["next_speaker"] for c in convs] == ["peer", "self", "self"]
    assert list(convs[0].keys()) == [
        "peer", "conversation_id", "state", "next_speaker",
        "since", "updated_at", "story_id", "reason",
    ]
    assert convs[0]["conversation_id"] == CONV_B
    assert convs[0]["state"] == "awaiting_feedback"
    assert convs[0]["story_id"] == "story-2"
    assert convs[1]["reason"] == "no-declaration"
    assert convs[0]["since"] and convs[0]["updated_at"] == "2026-01-01 00:00:01"
    # 不输出消息正文（本表不存正文，输出字段里也没有任何 body / content 键）
    assert not ({"body", "content", "text", "message"} & set(convs[0].keys()))


def test_cli_status_human_output_lists_each_conversation(cli_env, monkeypatch, capsys):
    db = cli_env["db"]
    store = fs.SurfaceStore(str(db), profile_id="default")
    store.upsert(peer_key=PEER, conversation_id=CONV, state="awaiting_feedback",
                 story_id="story-7")
    assert _cli_run(monkeypatch, "flute", "status") == 0
    out = capsys.readouterr().out
    assert PEER in out and CONV in out
    assert "state=awaiting_feedback" in out
    assert "next=peer" in out
    assert "story=story-7" in out


def test_cli_status_empty_result_exits_zero(cli_env, monkeypatch, capsys):
    fs.SurfaceStore(str(cli_env["db"]), profile_id="default")  # 表在、无行
    assert _cli_run(monkeypatch, "flute", "status") == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == "no open conversations"
    assert captured.err == ""

    assert _cli_run(monkeypatch, "flute", "status", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"profile": "default", "conversations": []}


def test_cli_status_missing_table_is_a_clear_nonzero_error(cli_env, monkeypatch, capsys):
    db = cli_env["db"]
    sqlite3.connect(str(db)).close()  # 库在，但没有 039 的表

    assert _cli_run(monkeypatch, "flute", "status") == 1
    err = capsys.readouterr().err
    assert "flute_surface_unavailable" in err
    assert "039" in err and TABLE in err
    assert not _table_exists(db), "只读 CLI 不得建表（表缺失不能悄悄自愈）"

    assert _cli_run(monkeypatch, "flute", "status", "--json") == 1
    assert "flute_surface_unavailable" in capsys.readouterr().err


def test_cli_status_missing_runtime_db_is_nonzero_and_creates_nothing(cli_env, monkeypatch, capsys):
    assert not cli_env["db"].exists()
    assert _cli_run(monkeypatch, "flute", "status") == 1
    assert "flute_surface_unavailable" in capsys.readouterr().err
    assert not cli_env["db"].exists(), "只读 CLI 不得建库"


def test_cli_status_reads_with_a_read_only_connection(cli_env, monkeypatch, capsys):
    db = cli_env["db"]
    store = fs.SurfaceStore(str(db), profile_id="default")
    store.upsert(peer_key=PEER, conversation_id=CONV, state="unclosed",
                 reason="no-declaration")
    before = db.read_bytes()
    os.chmod(db, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)  # 0o444：写不了
    try:
        assert _cli_run(monkeypatch, "flute", "status", "--json") == 0
        payload = json.loads(capsys.readouterr().out)
        assert [c["peer"] for c in payload["conversations"]] == [PEER]
    finally:
        os.chmod(db, stat.S_IRUSR | stat.S_IWUSR)
    assert db.read_bytes() == before, "只读 CLI 改动了 runtime.db"
    assert not (db.parent / f"{db.name}-wal").exists()
    assert not Path(os.environ["SHEPHERD_FLUTE_DB"]).exists(), "只读面不该碰 flute.db"


def test_cli_status_filters_by_profile(cli_env, monkeypatch, capsys):
    db = cli_env["db"]
    fs.SurfaceStore(str(db), profile_id="alpha").upsert(
        peer_key=PEER, conversation_id=CONV, state="awaiting_feedback", story_id="s-a"
    )
    fs.SurfaceStore(str(db), profile_id="beta").upsert(
        peer_key=PEER_B, conversation_id=CONV_B, state="awaiting_feedback", story_id="s-b"
    )

    monkeypatch.setenv("SHEPHERD_PROFILE", "alpha")
    assert _cli_run(monkeypatch, "flute", "status", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["profile"] == "alpha"
    assert [c["peer"] for c in payload["conversations"]] == [PEER]

    assert _cli_run(monkeypatch, "flute", "status", "--profile", "beta", "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["profile"] == "beta"
    assert [c["peer"] for c in payload["conversations"]] == [PEER_B]

    assert _cli_run(monkeypatch, "flute", "status", "--profile", "gamma") == 0
    assert capsys.readouterr().out.strip() == "no open conversations"


def test_cli_flute_without_status_is_a_usage_error(cli_env, monkeypatch, capsys):
    assert _cli_run(monkeypatch, "flute") == 2
    assert "shepherd flute status" in capsys.readouterr().err


# ══════════════════════════════════════════════════════════════════════
# F. 写穿失败：只 warning，不改内存语义
# ══════════════════════════════════════════════════════════════════════

def test_write_through_failure_keeps_memory_semantics(tmp_path, capsys):
    unreachable = tmp_path / "no-such-dir" / "runtime.db"  # 父目录不存在 ⇒ 打不开
    _bind(unreachable)

    fc.begin_round(peer=PEER, conversation_id=CONV)
    fc.note_open(PEER, conversation_id=CONV)
    fc.note_awaiting(PEER, conversation_id=CONV, story_id="story-1")
    fc.finalize_round()
    fc.mark_written(PEER, conversation_id=CONV)

    printed = capsys.readouterr().out
    assert "会话状态写穿失败" in printed
    assert "no open conversations" not in printed  # 留痕是 warning，不是改语义

    # 内存语义与没有持久层时逐字一致：待答 / 未闭合照旧成立
    fc.note_awaiting(PEER, conversation_id=CONV, story_id="story-1")
    fc.begin_round(peer=PEER_B, conversation_id=CONV_B)
    fc.note_open(PEER_B, conversation_id=CONV_B)
    report = fc.finalize_round()
    assert report["unclosed"] == [f"{PEER_B}@{CONV_B}"]
    assert [r["target"] for r in fc.unclosed_sessions()] == [PEER_B]


def test_write_out_still_delivers_when_the_surface_db_is_unwritable(tmp_path):
    """写穿失败不能阻塞 A2A 会话：收尾照常投递、照常标已写."""
    unreachable = tmp_path / "no-such-dir" / "runtime.db"
    _bind(unreachable)
    fc.begin_round(peer=PEER, conversation_id=CONV)
    fc.note_open(PEER, conversation_id=CONV)
    fc.declare_closure(
        target=PEER, closure_type="answer", body="答复正文", conversation_id=CONV
    )
    delivered: list[dict] = []

    async def deliver(record):
        delivered.append(record)
        return True

    outcomes = asyncio.run(fc.write_declared_closures(deliver))
    assert [o["ok"] for o in outcomes] == [True]
    assert len(delivered) == 1
    assert delivered[0]["closure_type"] == "answer"
    assert fc.visible_surface() == {"awaiting": [], "unclosed": []}


def test_upsert_rejects_unknown_state_and_empty_peer(tmp_path):
    store = fs.SurfaceStore(str(tmp_path / "runtime.db"), profile_id="probe")
    with pytest.raises(ValueError):
        store.upsert(peer_key="", conversation_id=CONV, state="open")
    with pytest.raises(ValueError):
        store.upsert(peer_key=PEER, conversation_id=CONV, state="bogus")


# ══════════════════════════════════════════════════════════════════════
# G. 网关启动接线 · run_feishu
# ══════════════════════════════════════════════════════════════════════

def test_run_feishu_hydrates_after_replay_and_configures_runtime():
    src = RUN_FEISHU.read_text(encoding="utf-8")
    adapter_at = src.index("_flute_thread = run_adapter_in_thread(flute_adapter")
    config_at = src.index("flute_closure.configure_runtime(")
    replay_at = src.index("target=_replay_pending_closures_on_startup")
    assert config_at < adapter_at, "写穿运行时目标要在牧笛适配器线程启动之前置位"
    assert replay_at > adapter_at, "启动补投线程要在适配器启动之后起"


def test_run_feishu_replay_then_hydrate_in_the_same_startup_thread():
    tree = ast.parse(RUN_FEISHU.read_text(encoding="utf-8"))
    names = {"_replay_pending_closures_on_startup", "_hydrate_flute_surface_on_startup"}
    nodes = [
        n for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names
    ]
    assert {n.name for n in nodes} == names, "启动补投 / 回灌函数不见了"

    calls: list[tuple] = []

    class _ClosureStub:
        async def replay_pending_closures(self, deliver, **kwargs):
            calls.append(("replay", kwargs.get("profile_id")))
            return [{"ok": True}]

        def hydrate_surface(self, profile, db_path):
            calls.append(("hydrate", profile, db_path))
            return {"awaiting": 1, "unclosed": 0, "restarted": 0}

    ns = {
        "asyncio": asyncio,
        "flute_closure": _ClosureStub(),
        "PROFILE": "probe",
        "RUNTIME_DB_PATH": "/tmp/runtime.db",
        "_replay_pending_closure_deliveries": None,
    }
    exec(  # noqa: S102 - AST-extracted real functions under test
        compile(ast.Module(body=nodes, type_ignores=[]), "<rf:hydrate>", "exec"), ns
    )

    async def _replay(adapter):
        calls.append(("replay-deliver",))
        return []

    ns["_replay_pending_closure_deliveries"] = _replay
    ns["_replay_pending_closures_on_startup"](object())

    assert calls[0] == ("replay-deliver",)
    assert calls[-1] == ("hydrate", "probe", "/tmp/runtime.db"), (
        "回灌必须在收尾补投**之后**（补投的写穿结果才看得见）"
    )


def test_run_feishu_hydrate_survives_a_failing_surface():
    tree = ast.parse(RUN_FEISHU.read_text(encoding="utf-8"))
    nodes = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_hydrate_flute_surface_on_startup"
    ]
    assert len(nodes) == 1

    class _Boom:
        def hydrate_surface(self, profile, db_path):
            raise sqlite3.OperationalError("database is locked")

    ns = {
        "flute_closure": _Boom(),
        "PROFILE": "probe",
        "RUNTIME_DB_PATH": "/tmp/runtime.db",
    }
    exec(  # noqa: S102 - AST-extracted real function under test
        compile(ast.Module(body=nodes, type_ignores=[]), "<rf:hydrate-fail>", "exec"), ns
    )
    ns["_hydrate_flute_surface_on_startup"]()  # 不抛：回灌是旁路，绝不拦启动
