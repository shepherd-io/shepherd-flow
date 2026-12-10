"""游标 keyset 回归 · #15 (keyset cursor, two independent read sources).

钉死的四件事（全部来自 #15 评审）：

1. **同一秒写两条，两条都读到、只读一次** —— 时间戳是秒级，单值
   ``created_at > cursor`` 会让同秒的后一条被永久跳过；
2. **第 21 条不会被 ``LIMIT 20`` 饿死** —— 游标停在最后一条真正读过的行上，
   下一轮从它之后接着读；
3. **两个读源各用各的游标** —— ``shared_memories`` 用 ``<profile>``，
   ``memories(layer='shared')`` 用 ``<profile>|legacy``；推进一个不动另一个；
4. **老的 ``memory_cursors`` 表（没有 ``last_read_id`` 列）能原地修好** ——
   生产库账本已过 014，运行期不会再跑迁移，只能靠幂等补列。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from shepherd.memory_backend import ImprintBackend
from shepherd.memory.cursor import DEFAULT_CURSOR, UnreadCursor, legacy_cursor_key
from shepherd.memory.shared import SharedMemoryManager
from shepherd.memory.signal_store import ContextSignal
from shepherd.migration_runner import MigrationRunner

FRAMEWORK_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = str(FRAMEWORK_ROOT / "src" / "shepherd" / "migrations")

FIXED_TS = "2026-12-10 10:00:00"


@pytest.fixture
def memory_db(tmp_path, monkeypatch):
    path = str(tmp_path / "memory.db")
    monkeypatch.setenv("SHEPHERD_DB_PATH", path)
    MigrationRunner(db_path=path, migrations_dir=MIGRATIONS_DIR).run_all()
    return path


@pytest.fixture
def backend(memory_db):
    return ImprintBackend(db_path=memory_db)


class _InjectShim:
    """只提供 ``db_path`` 的最小壳 —— 跑的是**真实的**注入实现。"""

    from shepherd.context.builder import ContextBuilder as _CB

    _query_legacy_signals = _CB._query_legacy_signals
    _inject_shared_signals = _CB._inject_shared_signals

    def __init__(self, db_path: str):
        self.db_path = db_path


def _inject(db_path: str, agent_profile: str) -> str:
    return _InjectShim(db_path)._inject_shared_signals(agent_profile)


def _exec(db_path: str, sql: str, args: tuple = ()) -> None:
    con = sqlite3.connect(db_path)
    try:
        con.execute(sql, args)
        con.commit()
    finally:
        con.close()


def _query(db_path: str, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def _pin_created_at(db_path: str, table: str, ts: str = FIXED_TS) -> None:
    """把某张表的 created_at 全部钉到同一秒（复现「同秒」而不靠运气）。"""
    _exec(db_path, f"UPDATE {table} SET created_at = ?", (ts,))


# ══════════════════════════════════════════════════════════════════════
# 一、shared_memories 读源（v1.2）
# ══════════════════════════════════════════════════════════════════════


def test_same_second_rows_both_read_and_read_only_once(memory_db):
    """同一秒写两条 ⇒ 第一条读完推进游标后，第二条**仍然**读得到；再读为空。"""
    mgr = SharedMemoryManager(memory_db)
    cursor = UnreadCursor(memory_db)

    id_1 = mgr.write(scope="team", predicate="p", object="同秒-第一条", source_agent="a")
    id_2 = mgr.write(scope="team", predicate="p", object="同秒-第二条", source_agent="a")
    _pin_created_at(memory_db, "shared_memories")

    first = mgr.get_unread("agent-b", DEFAULT_CURSOR, limit=1)
    assert [m.object for m in first] == ["同秒-第一条"]
    cursor.advance("agent-b", created_at=first[-1].created_at, last_id=str(first[-1].seq))

    ts, last_id = cursor.get_state("agent-b")
    second = mgr.get_unread("agent-b", ts, limit=20, after_id=last_id)
    assert [m.object for m in second] == ["同秒-第二条"], (
        "同秒的后一条被单值时间比较永久跳过（#15 第 6 条）"
    )

    cursor.advance("agent-b", created_at=second[-1].created_at, last_id=str(second[-1].seq))
    ts, last_id = cursor.get_state("agent-b")
    assert mgr.get_unread("agent-b", ts, limit=20, after_id=last_id) == []

    # id 真的不同 —— 否则上面的断言是「同一条读了两遍」
    assert id_1 != id_2


def test_row_21_is_not_starved_by_limit_20(memory_db):
    """25 条同一秒的信号，分页读完：25 条各出现一次，一条不漏不重。"""
    mgr = SharedMemoryManager(memory_db)
    cursor = UnreadCursor(memory_db)
    for i in range(25):
        mgr.write(scope="team", predicate="p", object=f"批量-{i:02d}", source_agent="a")
    _pin_created_at(memory_db, "shared_memories")

    seen: list[str] = []
    for _ in range(5):  # 最多翻 5 页，防止死循环
        ts, last_id = cursor.get_state("agent-b")
        page = mgr.get_unread("agent-b", ts, limit=20, after_id=last_id)
        if not page:
            break
        seen.extend(m.object for m in page)
        cursor.advance("agent-b", created_at=page[-1].created_at, last_id=str(page[-1].seq))

    assert len(seen) == 25, f"LIMIT 20 之后剩下的行被饿死了：{len(seen)}/25"
    assert len(set(seen)) == 25, f"有行被重复注入：{seen}"


def test_get_unread_defaults_to_ts_only_scan(memory_db):
    """``after_id`` 缺省为空串 ⇒ 等价于「该秒全部未读」（向后兼容老调用方）。"""
    mgr = SharedMemoryManager(memory_db)
    mgr.write(scope="team", predicate="p", object="老调用方", source_agent="a")
    _pin_created_at(memory_db, "shared_memories")

    assert [m.object for m in mgr.get_unread("agent-b", DEFAULT_CURSOR)] == ["老调用方"]


# ══════════════════════════════════════════════════════════════════════
# 二、memories(layer='shared') 读源（legacy）—— 游标真的会前进
# ══════════════════════════════════════════════════════════════════════


async def test_legacy_rows_injected_once_then_cursor_advances(memory_db, backend):
    """legacy 行读一次后游标前进 ⇒ 第二轮注入为空（修前每轮重复注入）。"""
    for text in ("legacy-第一条", "legacy-第二条"):
        await backend.write_signal(
            ContextSignal(type="shared_memory", source_profile="agent-a", summary=text)
        )
    _pin_created_at(memory_db, "memories")

    first = _inject(memory_db, "agent-b")
    assert "legacy-第一条" in first and "legacy-第二条" in first

    second = _inject(memory_db, "agent-b")
    assert second == "", f"游标没前进 ⇒ 同一批信号被重复注入：{second!r}"


async def test_legacy_same_second_second_row_not_lost(memory_db, backend):
    """legacy 同秒两条：第一条就能带出两条（不是「只读到第一条」）。"""
    for text in ("同秒-a", "同秒-b"):
        await backend.write_signal(
            ContextSignal(type="shared_memory", source_profile="agent-a", summary=text)
        )
    _pin_created_at(memory_db, "memories")

    block = _inject(memory_db, "agent-b")
    assert "同秒-a" in block and "同秒-b" in block


async def test_legacy_cursor_reaches_row_21(memory_db, backend):
    """legacy 25 条同一秒：分页注入能把第 21 条以后的读出来（修前永远读不到）。"""
    for i in range(25):
        await backend.write_signal(
            ContextSignal(
                type="shared_memory", source_profile="agent-a", summary=f"legacy-{i:02d}"
            )
        )
    _pin_created_at(memory_db, "memories")

    seen: list[str] = []
    for _ in range(5):
        block = _inject(memory_db, "agent-b")
        if not block:
            break
        seen.extend(
            line.split("**shared_memory**: ", 1)[1]
            for line in block.splitlines()
            if "**shared_memory**: " in line
        )

    assert len(seen) == 25, f"legacy 第 21 条以后被饿死：{len(seen)}/25"
    assert len(set(seen)) == 25, f"legacy 有重复注入：{seen}"


# ══════════════════════════════════════════════════════════════════════
# 三、两个读源两个游标（互不干扰）
# ══════════════════════════════════════════════════════════════════════


async def test_two_sources_use_independent_cursors(memory_db, backend):
    """注入一次 legacy 行后：legacy 游标前进，v1.2 游标原地不动。"""
    cursor = UnreadCursor(memory_db)
    await backend.write_signal(
        ContextSignal(type="shared_memory", source_profile="agent-a", summary="legacy-only")
    )

    _inject(memory_db, "agent-b")

    legacy_key = legacy_cursor_key("agent-b")
    assert legacy_key != "agent-b"
    assert cursor.get_state(legacy_key) != (DEFAULT_CURSOR, ""), "legacy 游标必须前进"
    assert cursor.get_state("agent-b") == (DEFAULT_CURSOR, ""), (
        "v1.2 游标不该被 legacy 读源推动（单游标时代正是这样丢信号的）"
    )


async def test_v12_cursor_does_not_skip_older_legacy_rows(memory_db, backend):
    """v1.2 行推进了游标，也不能把「时间更早」的 legacy 行整体跳过。"""
    # legacy 行的时间戳比 v1.2 行更早（legacy 用 localtime，v1.2 用 UTC，
    # 这里直接钉死相对关系，避免依赖时区）
    await backend.write_signal(
        ContextSignal(type="shared_memory", source_profile="agent-a", summary="更早的 legacy")
    )
    _pin_created_at(memory_db, "memories", "2026-12-10 09:00:00")

    SharedMemoryManager(memory_db).write(
        scope="team", predicate="p", object="更新的 v12", source_agent="agent-a"
    )
    _pin_created_at(memory_db, "shared_memories", "2026-12-10 11:00:00")

    block = _inject(memory_db, "agent-b")
    assert "更新的 v12" in block
    assert "更早的 legacy" in block, "v1.2 游标把更早的 legacy 行整体跳过了（#15 §2.2）"


# ══════════════════════════════════════════════════════════════════════
# 四、老库补列（生产库账本已过 014，运行期不会再跑迁移）
# ══════════════════════════════════════════════════════════════════════


def test_old_cursor_table_without_last_read_id_is_repaired(tmp_path):
    """只有 (agent_profile, last_read_at) 的老表 ⇒ 读写都不炸，且补上了 id 列。"""
    db = str(tmp_path / "memory.db")
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE memory_cursors ("
        "agent_profile TEXT PRIMARY KEY, "
        "last_read_at TIMESTAMP NOT NULL DEFAULT '1970-01-01')"
    )
    con.execute(
        "INSERT INTO memory_cursors (agent_profile, last_read_at) VALUES (?, ?)",
        ("agent-b", FIXED_TS),
    )
    con.commit()
    con.close()

    cursor = UnreadCursor(db)
    assert cursor.get_state("agent-b") == (FIXED_TS, ""), "老行没有 id ⇒ 视为该秒全部未读"
    cursor.advance("agent-b", created_at=FIXED_TS, last_id="42")
    assert cursor.get_state("agent-b") == (FIXED_TS, "42")

    columns = {
        row[1] for row in _query(db, "PRAGMA table_info(memory_cursors)")
    }
    assert "last_read_id" in columns, "老库必须被幂等补列（否则 no such column）"


def test_cursor_never_moves_backwards(memory_db):
    """并发读的慢读者不能把游标往回拨（回拨 = 已投递的行再投一次）。"""
    cursor = UnreadCursor(memory_db)
    cursor.advance("agent-b", created_at="2026-12-10 12:00:00", last_id="50")
    cursor.advance("agent-b", created_at="2026-12-10 11:00:00", last_id="10")
    assert cursor.get_state("agent-b") == ("2026-12-10 12:00:00", "50")


def test_cursor_update_clears_the_id_half(memory_db):
    """``update(ts)`` 只知道时间 ⇒ id 清空（旧 id 会过滤掉同一秒的行）。"""
    cursor = UnreadCursor(memory_db)
    cursor.advance("agent-b", created_at="2026-12-10 12:00:00", last_id="50")
    cursor.update("agent-b", ts="2026-12-10 13:00:00")
    assert cursor.get_state("agent-b") == ("2026-12-10 13:00:00", "")
