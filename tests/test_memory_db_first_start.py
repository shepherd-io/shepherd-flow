"""首启契约 · memory.db 只构造 backend 就应当是**可用**的库。

为什么这条契约比修复本身重要 · Why this contract matters more than the fix
-------------------------------------------------------------------------
``ImprintBackend._init_db()`` 只兜底 ``memories`` / ``memory_archive`` 两张表，
014 的 ``shared_memories`` / ``memory_cursors`` **全仓没有自愈 DDL** —— 只靠
``MigrationRunner`` 建。而 ``run_all()`` 在 ``src/`` 下**零调用点**，于是新装实例
（源码直跑 / 容器启动 / 灾备重建）上 ``memory/shared.py``、``memory/cursor.py``、
``gateway/knock_poller.py``、``context/builder.py`` 全部运行期 ``no such table``。

历史测试测不到这条路径 · Why the old fixtures missed it
-----------------------------------------------------
所有既有 fixture 都**先手动跑 runner** 再构造 backend（``test_migration.py`` 直接
``make_runner(...).run_all()``），所以「真实首启 = 只构造 backend」这条路在 CI 里
从来没有被执行过。本文件**只**构造 backend（绝不手跑 runner），断言的正是那条路。

跑法 · How to run
-----------------
``pytest tests/test_memory_db_first_start.py -q``
"""

from __future__ import annotations

import fcntl
import logging
import os
import re
import sqlite3
import threading
from pathlib import Path

import pytest

from shepherd.memory.cursor import UnreadCursor
from shepherd.memory.shared import SharedMemoryManager
from shepherd.memory_backend import ImprintBackend
from shepherd.migration_runner import MigrationRunner, bootstrap_memory_db

#: 首启后必须存在的表（memory.db 载体上的核心集合）。
#: 不写死总表数 —— 加迁移不该让本契约变成改数字；但少一张就是契约破了。
REQUIRED_TABLES = (
    "schema_version",   # 账本
    "memories",         # 自愈写手也建得出来的两张
    "memory_archive",
    "shared_memories",  # 014：只有迁移建得出来 —— 本契约的主角
    "memory_cursors",   # 014：同上
    "sessions",
    "messages",
    "user_profiles",
    "context_blocks",
    "session_injections",
    "compression_archives",
    "token_budget",
    "profile_registry",
    "requirement_tickets",
    "requirement_logs",
    "kanban_tasks",
    "cron_jobs",
    "learning_events",
    "context_signals",
    "capability_matrix",
)


#: 运行时代码根（静态守卫扫这里）
_SRC = Path(__file__).resolve().parent.parent / "src" / "shepherd"


def _tables(db_path: str | os.PathLike[str]) -> set[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        return {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    finally:
        conn.close()


def _schema_fingerprint(db_path: str | os.PathLike[str]) -> list[tuple[str, str, str]]:
    """库结构指纹（类型/名字/DDL，含索引与触发器）—— 用来断言「0 变更」。"""
    conn = sqlite3.connect(str(db_path))
    try:
        return [
            (row[0], row[1], row[2] or "")
            for row in conn.execute(
                "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
            )
        ]
    finally:
        conn.close()


def _versions(db_path: str | os.PathLike[str]) -> list[int]:
    conn = sqlite3.connect(str(db_path))
    try:
        return [row[0] for row in conn.execute("SELECT version FROM schema_version ORDER BY version")]
    finally:
        conn.close()


class TestFirstStartContract:

    def test_backend_construction_alone_creates_the_schema(self, tmp_path):
        """P0 契约：删库 → **只构造 backend**（不手跑 runner）→ 表齐、14 的两张在。

        这正是新装实例的第一条语句：``ImprintBackend(db_path=get_memory_db_path())``。
        修之前这里只有 4 张表（memories / memory_archive / skill_candidates /
        sqlite_sequence），014 的两张缺席。
        """
        db = tmp_path / "memory.db"
        assert not db.exists()

        ImprintBackend(db_path=str(db))

        tables = _tables(db)
        missing = [name for name in REQUIRED_TABLES if name not in tables]
        assert not missing, f"首启后缺表 · missing tables after first start: {missing}"
        # 载体上的真实表（不含 FTS 影子表 / sqlite_sequence）不该少于 20 张
        real = {t for t in tables if not t.startswith("memory_archive_fts")} - {"sqlite_sequence"}
        assert len(real) >= 20, f"首启只建出 {len(real)} 张表: {sorted(real)}"

    def test_first_start_is_idempotent(self, tmp_path):
        """首启后再来一遍 ⇒ 运行期 0 变更，且直接跑 runner 也已是全绿（无 pending）。"""
        db = tmp_path / "memory.db"
        ImprintBackend(db_path=str(db))
        versions_before = _versions(db)
        fingerprint_before = _schema_fingerprint(db)
        assert versions_before, "首次启动应当落下迁移账本"

        assert bootstrap_memory_db(str(db)) == []
        assert _versions(db) == versions_before
        assert _schema_fingerprint(db) == fingerprint_before

        # 账本闸门之外的第二道保证：库结构真的跑完了整个迁移集（不是「跳过」碰巧绿）
        assert MigrationRunner(str(db)).get_pending_migrations() == []

    def test_existing_green_db_is_untouched(self, tmp_path):
        """已全绿的库（生产副本形态）再跑一次 ⇒ 结构指纹逐条不变、一条迁移都不执行。"""
        db = tmp_path / "memory.db"
        ImprintBackend(db_path=str(db))  # 第一轮：全绿
        fingerprint_before = _schema_fingerprint(db)

        assert bootstrap_memory_db(str(db)) == []
        assert _schema_fingerprint(db) == fingerprint_before
        # 账本里每个版本只出现一次（INSERT OR REPLACE 之外不该有重复行）
        versions = _versions(db)
        assert len(versions) == len(set(versions))

    def test_legacy_ledgered_db_is_not_migrated_at_runtime(self, tmp_path, caplog):
        """账本停在旧版本的老库（= 生产 memory.db 的形态）⇒ 运行期**不补迁移、不炸**。

        生产实测形态：``schema_version`` 有 1–15，但载体后来把 ``sessions`` /
        ``cron_jobs`` 搬去了 sessions.db / runtime.db。此时补跑 016 会
        ``no such table: main.sessions``（016 的 ``story_session_bindings`` 挂在
        sessions 上）—— 那会把网关启动直接打挂。账本在 ⇒ 结构归属已定，运行期不改。
        """
        db = tmp_path / "memory.db"
        conn = sqlite3.connect(str(db))
        conn.execute(
            "CREATE TABLE schema_version (version INTEGER PRIMARY KEY, "
            "applied_at TEXT, description TEXT)"
        )
        conn.executemany(
            "INSERT INTO schema_version (version, description) VALUES (?, ?)",
            [(v, f"legacy {v}") for v in range(1, 16)],
        )
        conn.execute(
            "CREATE TABLE memories (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "scope TEXT NOT NULL, user_id TEXT, agent_profile TEXT NOT NULL, "
            "category TEXT NOT NULL, predicate TEXT NOT NULL, object TEXT NOT NULL, "
            "confidence REAL DEFAULT 0.5, source TEXT NOT NULL, "
            "evidence_count INTEGER DEFAULT 1, status TEXT DEFAULT 'active')"
        )
        conn.commit()
        conn.close()
        fingerprint_before = _schema_fingerprint(db)

        with caplog.at_level(logging.WARNING, logger="shepherd.migration_runner"):
            applied = bootstrap_memory_db(str(db))

        assert applied == []
        assert _schema_fingerprint(db) == fingerprint_before
        assert _versions(db) == list(range(1, 16))
        warns = [r.getMessage() for r in caplog.records if "账本" in r.getMessage()]
        assert warns and "016" in warns[0], warns  # 落后多少条要看得见

    def test_self_healed_db_gains_the_migration_tables(self, tmp_path):
        """老形态自愈库（只有 memories / memory_archive）⇒ 首启补齐 014 的两张。

        这是**灾备重建 / 老部署升级**的真实形态：库已经存在、账本为空。
        """
        db = tmp_path / "memory.db"
        conn = sqlite3.connect(str(db))
        conn.execute(
            "CREATE TABLE memories (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "scope TEXT NOT NULL, user_id TEXT, agent_profile TEXT NOT NULL, "
            "category TEXT NOT NULL, predicate TEXT NOT NULL, object TEXT NOT NULL, "
            "confidence REAL DEFAULT 0.5, source TEXT NOT NULL, "
            "evidence_count INTEGER DEFAULT 1, status TEXT DEFAULT 'active')"
        )
        conn.commit()
        conn.close()
        assert "shared_memories" not in _tables(db)

        ImprintBackend(db_path=str(db))  # 首启：跑迁移 + 兜底自愈

        tables = _tables(db)
        assert {"shared_memories", "memory_cursors", "schema_version"} <= tables
        # 账本记账：014 已在其中
        assert 14 in _versions(db)


class TestRuntimeCallSitesUnblocked:
    """报错现场的三个调用点：写入共享记忆 / 推进游标 / 轮询 knock。"""

    def test_shared_memory_and_cursor_work_after_first_start(self, tmp_path):
        db = tmp_path / "memory.db"
        ImprintBackend(db_path=str(db))

        mgr = SharedMemoryManager(str(db))
        mem_id = mgr.write(
            scope="agent:agent-a",
            predicate="knock",
            object='{"type": "knock"}',
            source_agent="agent-b",
        )
        assert mem_id

        cursor = UnreadCursor(str(db))
        assert cursor.get("agent-a")  # 缺表时会 no such table
        assert cursor.update("agent-a")

    async def test_knock_poller_query_works_after_first_start(self, tmp_path):
        from shepherd.gateway.knock_poller import _has_knocks

        db = tmp_path / "memory.db"
        ImprintBackend(db_path=str(db))
        SharedMemoryManager(str(db)).write(
            scope="agent:agent-a",
            predicate="knock",
            object='{"type": "knock", "from_agent": "agent-b"}',
            source_agent="agent-b",
        )

        knocks = await _has_knocks(str(db), "agent-a")
        assert [k["from_agent"] for k in knocks] == ["agent-b"]


class TestBootstrapLock:

    def test_bootstrap_waits_for_the_lock(self, tmp_path):
        """``flock`` 落点契约：别人持锁时**必须等**，不能同时跑迁移。

        两个进程同时首启时 ``run_all()`` 会互相读到「未应用」，一起执行 DDL。
        这里用「测试线程自己持锁」复现那一瞬：bootstrap 必须阻塞，放锁后才执行完。
        """
        db = tmp_path / "memory.db"
        lock_path = f"{db}.migrate.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)

            done = threading.Event()
            outcome: dict[str, list] = {}

            def _bootstrap() -> None:
                outcome["applied"] = bootstrap_memory_db(str(db))
                done.set()

            worker = threading.Thread(target=_bootstrap, daemon=True)
            worker.start()
            assert not done.wait(0.3), (
                "bootstrap 没等 flock —— 多进程同时首启会一起执行迁移"
            )

            fcntl.flock(fd, fcntl.LOCK_UN)
            assert done.wait(30), "放锁后 bootstrap 仍未完成"
            worker.join(5)
            assert not worker.is_alive()
            assert outcome["applied"], "放锁后的首启应当真的执行迁移"
        finally:
            os.close(fd)

        # 锁之后库是完整的，且账本只记一遍
        tables = _tables(db)
        assert {"shared_memories", "memory_cursors", "schema_version"} <= tables
        versions = _versions(db)
        assert len(versions) == len(set(versions))


@pytest.mark.parametrize("table", ["shared_memories", "memory_cursors"])
def test_014_tables_have_no_self_heal_writer(table):
    """防回归：014 的两张表**只能**由迁移建出来（别再补第三个 schema 写手）。"""
    pattern = re.compile(
        rf"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?{table}\b", re.IGNORECASE
    )
    offenders = sorted(
        str(path.relative_to(_SRC))
        for path in _SRC.rglob("*.py")
        if pattern.search(path.read_text(encoding="utf-8"))
    )
    assert not offenders, (
        f"{table} 在运行时代码里出现了建表 DDL —— 那会成为第三个 schema 写手，"
        f"与 migrations/014 天然漂移: {offenders}"
    )
    assert pattern.search((_SRC / "migrations" / "014_shared_memory_v12.sql").read_text())

