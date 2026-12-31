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
from shepherd.migration_runner import (
    MEMORY_SCHEMA_MAX,
    Migration,
    MigrationRunner,
    bootstrap_memory_db,
)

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
    # 0.9.0 M1（迁移 077 + `_init_db` 运行期同构自愈）：Fact Store 旁表。
    "memories_fts",
    "memory_entities",
    "memory_entity_aliases",
    "memory_entity_links",
    "memory_links",
    "memory_feedback",
    "memory_keyword_candidates",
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
        # 载体基线（001..015）实测建出 24 张真实表；20 是下限，不是总数
        # （不写死数字：加一条基线内迁移不该让本契约变成改数字）。
        real = {t for t in tables if not t.startswith("memory_archive_fts")} - {"sqlite_sequence"}
        assert len(real) >= 20, f"首启只建出 {len(real)} 张表: {sorted(real)}"

    def test_first_start_is_idempotent(self, tmp_path):
        """首启后再来一遍 ⇒ 运行期 0 变更，且基线内一条待办都不剩。"""
        db = tmp_path / "memory.db"
        ImprintBackend(db_path=str(db))
        versions_before = _versions(db)
        fingerprint_before = _schema_fingerprint(db)
        assert versions_before, "首次启动应当落下迁移账本"
        # 载体基线：只建到 MEMORY_SCHEMA_MAX，016+ 不记账（它们归别的载体）
        assert versions_before == list(range(1, MEMORY_SCHEMA_MAX + 1))

        assert bootstrap_memory_db(str(db)) == []
        assert _versions(db) == versions_before
        assert _schema_fingerprint(db) == fingerprint_before

        # 账本闸门之外的第二道保证：基线内真的跑完了（不是「跳过」碰巧绿）。
        # 016+ 仍是待办 —— 那是刻意留给其它载体的，不是本库漏跑。
        pending = MigrationRunner(str(db)).get_pending_migrations()
        assert all(m.version > MEMORY_SCHEMA_MAX for m in pending), [
            m.version for m in pending if m.version <= MEMORY_SCHEMA_MAX
        ]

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
        """账本停在载体基线（= 生产 memory.db 的形态）⇒ 不补迁移、不炸、**不刷 WARN**。

        生产实测形态：``schema_version`` 有 1–15，但载体后来把 ``sessions`` /
        ``cron_jobs`` 搬去了 sessions.db / runtime.db。此时补跑 016 会
        ``no such table: main.sessions``（016 的 ``story_session_bindings`` 挂在
        sessions 上）—— 那会把网关启动直接打挂。账本在 ⇒ 结构归属已定，运行期不改。

        016+ 是**别的载体**的迁移：账本落后于仓库迁移集是常态，不是异常 —— 所以这里
        连 WARN 都不该有（以前每次启动都刷「17 条未应用」，是纯噪声）。
        """
        db = tmp_path / "memory.db"
        conn = sqlite3.connect(str(db))
        conn.execute(
            "CREATE TABLE schema_version (version INTEGER PRIMARY KEY, "
            "applied_at TEXT, description TEXT)"
        )
        conn.executemany(
            "INSERT INTO schema_version (version, description) VALUES (?, ?)",
            [(v, f"legacy {v}") for v in range(1, MEMORY_SCHEMA_MAX + 1)],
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
        assert _versions(db) == list(range(1, MEMORY_SCHEMA_MAX + 1))
        warns = [r.getMessage() for r in caplog.records if "账本" in r.getMessage()]
        assert warns == [], f"016+ 不归 memory 载体，不该刷 WARN: {warns}"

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


def _tables_created_above_baseline() -> set[str]:
    """016+ 的**别的载体**迁移文件建出来的表 —— 它们归 runtime.db / flow.db，首启不该建。

    文件头声明 ``-- carrier-db: memory`` 的**不算**：那是 memory 载体自己的迁移
    （0.9.0 M1 的 ``077``），载体判据见 ``migration_runner._db_carrier`` / ADR 2026-11-26。
    它们的表由 ``ImprintBackend._init_db()`` 的运行期自愈建进 memory.db（账本停在基线
    015 的老库与新装库同构），不是「别的载体的对象漏进了 memory.db」。
    """
    pattern = re.compile(
        r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<name>[A-Za-z_][\w$]*)",
        re.IGNORECASE,
    )
    names: set[str] = set()
    for path in sorted((_SRC / "migrations").glob("*.sql")):
        version = int(path.name[:3])
        if version <= MEMORY_SCHEMA_MAX:
            continue
        migration = Migration(
            version=version,
            name=path.stem.split("_", 1)[1],
            path=str(path),
            description=path.stem,
        )
        if MigrationRunner._declared_carrier(migration) == "memory":
            continue
        names.update(pattern.findall(path.read_text(encoding="utf-8")))
    return names


class TestCarrierBaseline:
    """首启只建 memory 载体（001..015）—— 别的载体的对象不进 memory.db。

    为什么这条比「首启能建库」更值钱：``migrations/`` 是**所有载体**文件的合并视图，
    首启若跑满全部文件，新装 ``memory.db`` 会比生产多出 10 张运行期 / 流程载体的表
    （``sessions`` / ``cron_jobs`` / ``requirement_*`` …）。那种「新装能跑、生产
    ``no such table``」的反向错位最难查：同一个仓库，两个库的形状不一致。
    """

    def test_fresh_install_ledger_stops_at_baseline(self, tmp_path):
        """新装库的账本 = ``1..MEMORY_SCHEMA_MAX``，一条 016+ 都不记。"""
        db = tmp_path / "memory.db"
        applied = bootstrap_memory_db(str(db))

        assert [m.version for m in applied] == list(range(1, MEMORY_SCHEMA_MAX + 1))
        assert _versions(db) == list(range(1, MEMORY_SCHEMA_MAX + 1))
        assert max(_versions(db)) == MEMORY_SCHEMA_MAX

    def test_fresh_install_does_not_build_other_carrier_tables(self, tmp_path):
        """016+ 建的表（``story_session_bindings`` / ``business_lines`` …）一张都不许出现。"""
        db = tmp_path / "memory.db"
        ImprintBackend(db_path=str(db))

        forbidden = _tables_created_above_baseline()
        assert forbidden, "守卫自身要有效：016+ 确实建表"
        leaked = sorted(forbidden & _tables(db))
        assert leaked == [], f"别的载体的表被建进了 memory.db: {leaked}"

    def test_in_baseline_pending_is_still_reported(self, tmp_path, caplog):
        """上限只挡 016+，**不能**把基线内的真待办一起吞掉（否则就是静默放过）。"""
        db = tmp_path / "memory.db"
        conn = sqlite3.connect(str(db))
        conn.execute(
            "CREATE TABLE schema_version (version INTEGER PRIMARY KEY, "
            "applied_at TEXT, description TEXT)"
        )
        conn.executemany(
            "INSERT INTO schema_version (version, description) VALUES (?, ?)",
            [(v, f"legacy {v}") for v in range(1, 11)],
        )
        conn.commit()
        conn.close()

        with caplog.at_level(logging.WARNING, logger="shepherd.migration_runner"):
            applied = bootstrap_memory_db(str(db))

        assert applied == []  # 有账本 ⇒ 运行期不改
        warns = [r.getMessage() for r in caplog.records if "账本" in r.getMessage()]
        assert warns, "基线内还有 011..015 没应用，必须看得见"
        for version in range(11, MEMORY_SCHEMA_MAX + 1):
            assert f"{version:03d}" in warns[0]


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


# ── 新装 vs 生产副本：表集合关系 ────────────────────────────────

#: 比较「承载对象」时排除的派生表前缀：FTS5 虚拟表与它的影子表（索引实现细节，由触发器
#: 维护，不是独立承载对象）以及 SQLite 自己的序列表。
_DERIVED_TABLE_PREFIXES = ("memory_archive_fts", "memories_fts", "sqlite_")


def _readonly_tables(path: Path) -> set[str]:
    """只读打开（``mode=ro``）取真实表集合 —— 绝不写生产库。"""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    return {t for t in names if not t.startswith(_DERIVED_TABLE_PREFIXES)}


_CREATE_TABLE_RE = re.compile(
    r"CREATE\s+(?:VIRTUAL\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<name>[A-Za-z_][\w$]*)",
    re.IGNORECASE,
)


def _memory_carrier_tables() -> set[str]:
    """**memory 载体自己有权建**的表：``_init_db`` 自愈 DDL + ``carrier-db: memory`` 迁移。

    与「别的载体的表漏进 memory.db」互为镜像 —— 只有这两个来源的表才允许出现在
    memory.db 里。生产 ``memory.db`` 的账本停在载体基线 015，新载体迁移（0.9.0 M1 的
    077）的表由运行期自愈补上，所以「新装已有、本机生产库还没有」是预期过渡态。
    """
    names: set[str] = set(
        _CREATE_TABLE_RE.findall((_SRC / "memory_backend.py").read_text(encoding="utf-8"))
    )
    for path in sorted((_SRC / "migrations").glob("*.sql")):
        version = int(path.name[:3])
        migration = Migration(
            version=version,
            name=path.stem.split("_", 1)[1],
            path=str(path),
            description=path.stem,
        )
        if MigrationRunner._declared_carrier(migration) == "memory":
            names.update(_CREATE_TABLE_RE.findall(path.read_text(encoding="utf-8")))
    return names



def _production_carriers() -> dict[str, set[str]] | None:
    """本机生产三个载体的真实表集合；不是实例机（无生产库）⇒ ``None``。"""
    from shepherd.paths import get_data_dir

    data_dir = Path(get_data_dir())
    memory = data_dir / "memory.db"
    if not memory.is_file():
        return None
    memory_tables = _readonly_tables(memory)
    # 「有 memory.db」不等于「这是生产库」：profile home 下可能躺着早期试用留下的
    # 空壳库（只有 skill_candidates + sqlite_sequence）。拿它当基线会让本用例
    # 凭空红一片，而真正该说的是「这台机器没有可比对的生产库」。
    if "memories" not in memory_tables:
        return None
    carriers = {"memory": memory_tables}
    for name in ("runtime", "flow"):
        path = data_dir / f"{name}.db"
        if path.is_file():
            carriers[name] = _readonly_tables(path)
    return carriers


class TestFreshVsProductionShape:
    """新装 memory.db 与生产库的形状关系（实例机上跑；CI 上没有生产库 ⇒ 跳过）。

    这是「新装与生产同构」的可执行版本。注意它**不是**「表集合逐张相等」：生产
    ``memory.db`` 里的 ``sessions`` / ``cron_jobs`` / ``requirement_*`` 等对象已经
    搬到 runtime.db / flow.db（而 001–015 仍会把它们建在 memory.db 里，见 ADR
    2026-11-26 的历史归属债）。所以真正能守的两条是：

    - 新装**不发明**生产任何载体都没有的表（否则就是凭空的第三份结构）；
    - 生产 ``memory.db`` 有的表，新装**要么首启就建**、**要么有代码级自愈写手**
      （``CREATE TABLE`` 在 ``src/`` 里找得到）—— 没有第三种结果。
    """

    def _fresh(self, tmp_path) -> set[str]:
        db = tmp_path / "memory.db"
        ImprintBackend(db_path=str(db))
        return _readonly_tables(db)

    def test_new_install_invents_no_table(self, tmp_path):
        carriers = _production_carriers()
        if carriers is None:
            pytest.skip("非实例机：没有生产库可供对照")
        assert carriers is not None  # types: pytest.skip 不参与收窄
        fresh = self._fresh(tmp_path)

        known: set[str] = set().union(*carriers.values())
        writers = _memory_carrier_tables()
        orphans = sorted(fresh - known)
        # 「凭空」= 任何载体都没有、memory 载体自己也没有 DDL 写手的表。有写手的新表
        # （0.9.0 M1 的 077 + `_init_db` 自愈）是**预期过渡态**：生产 memory.db 的账本
        # 停在载体基线 015，要等 0.9.0 代码在它上面跑一次自愈才会出现这批表。
        unexplained = [t for t in orphans if t not in writers]
        assert unexplained == [], (
            "新装建出了任何载体都没有、memory 载体也没有 DDL 写手的表: "
            f"{unexplained}"
        )

        # 差异逐张标注载体归属（有 memory 载体写手的新表单独归类，不参与载体归属判定）
        pending_new = {t for t in orphans if t in writers}
        owner = {
            t: [name for name, tables in carriers.items() if t in tables]
            for t in sorted(fresh - carriers["memory"] - pending_new)
        }
        assert all(owner.values()), f"有表在任何载体里都找不到归属: {owner}"

    def test_production_memory_tables_are_reachable_from_fresh(self, tmp_path):
        carriers = _production_carriers()
        if carriers is None:
            pytest.skip("非实例机：没有生产库可供对照")
        assert carriers is not None  # types: pytest.skip 不参与收窄
        fresh = self._fresh(tmp_path)

        def healed_in_code(table: str) -> bool:
            pattern = re.compile(
                rf"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?{table}\b", re.IGNORECASE
            )
            return any(
                pattern.search(path.read_text(encoding="utf-8"))
                for path in _SRC.rglob("*.py")
            )

        unreachable = sorted(
            t for t in carriers["memory"] - fresh if not healed_in_code(t)
        )
        assert unreachable == [], (
            "生产 memory.db 有、新装首启没有、代码里也没有自愈写手的表 —— "
            f"新装会比生产残: {unreachable}"
        )

