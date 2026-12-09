"""``seen_message_ids`` 建表 · the dedup ledger must exist before it is read.

问题 · Symptom
--------------
``gateway/run_feishu.py`` 在**模块导入时**执行 ``_dedup_load_from_db()``
（``_seen_message_ids = _dedup_load_from_db(RUNTIME_DB_PATH)``），但全仓没有这张表的
DDL：运行时建表入口 ``SessionManager.ensure_schema()`` 只建会话血缘那几张表。空
``runtime.db`` 首启 ⇒ ``OperationalError: no such table: seen_message_ids``，去重
持久化整层静默失效（``_dedup_flush_batch`` / TTL 清理同样失败，只剩内存集合）。

时序 · Why the launch-time entry is the right place
---------------------------------------------------
模块顶层顺序是 ``gateway = create_gateway(...)`` → ``create_gateway`` 内部调
``session_manager.ensure_schema()`` → 之后才是 ``_dedup_load_from_db()``。所以把
DDL 放进 ``ensure_schema()`` 就同时满足两件事：**首次启动就有表**，且**早于第一次
加载**（不需要在去重代码里再开第二个建表写手）。

约定 · Contract under test
--------------------------
1. 空 runtime.db / 已有 runtime.db（无该表）/ 有记录再启动 ⇒ 表都在，且**既有记录
   不丢**（``ensure_schema`` 只补表补索引，不动数据）；
2. 建表后 ``_dedup_load_from_db`` / ``_dedup_flush_batch`` / TTL 清理可用，
   写后「重启」（新建 SessionManager 再 ensure_schema）仍能加载；
3. 同一份 DDL 两个载体：``gateway/core.py::_SEEN_MESSAGE_IDS_DDL``（运行时自愈）
   与 ``migrations-runtime/*_seen_message_ids.sql``（carrier-db: runtime）逐句一致，
   且运行时代码里**只有这一个**建表写手。

跑法 · How to run
-----------------
``pytest tests/test_runtime_seen_message_ids_schema.py -q``
"""

from __future__ import annotations

import ast
import re
import sqlite3
import time
from pathlib import Path

from shepherd.gateway.core import SessionManager, _SEEN_MESSAGE_IDS_DDL
from shepherd.migration_runner import Migration, MigrationRunner

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src" / "shepherd"
RUN_FEISHU = SRC / "gateway" / "run_feishu.py"
RUNTIME_MIGRATIONS_DIR = SRC / "migrations-runtime"

SOURCE = RUN_FEISHU.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)

#: 去重台账在 run_feishu 里的落点（模块级全局）。
DEDUP_GLOBALS = (
    "_dedup_load_from_db",
    "_dedup_flush_batch",
    "_dedup_clean_ttl",
)

_DEDUP_TTL_SECONDS = 86400  # 与 run_feishu 的 _DEDUP_TTL_SECONDS 一致


# ── helpers ─────────────────────────────────────


def _tables(db: Path) -> set[str]:
    conn = sqlite3.connect(db)
    try:
        return {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    finally:
        conn.close()


def _columns(db: Path, table: str) -> dict[str, tuple[int, int]]:
    """列名 → (notnull, pk 位次)。"""
    conn = sqlite3.connect(db)
    try:
        return {row[1]: (row[3], row[5]) for row in conn.execute(f'PRAGMA table_info("{table}")')}
    finally:
        conn.close()


def _index_columns(db: Path, name: str) -> tuple[str, ...] | None:
    conn = sqlite3.connect(db)
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?", (name,)
        ).fetchone()
        if exists is None:
            return None
        return tuple(row[2] for row in conn.execute(f'PRAGMA index_info("{name}")'))
    finally:
        conn.close()


def _seen_rows(db: Path) -> list[tuple[str, str]]:
    conn = sqlite3.connect(db)
    try:
        return [
            (row[0], row[1])
            for row in conn.execute("SELECT message_id, platform FROM seen_message_ids")
        ]
    finally:
        conn.close()


def _make_legacy_runtime_db(db: Path) -> None:
    """老 runtime.db：会话 / 消息都在，**没有** ``seen_message_ids``。"""
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE sessions (
            id         TEXT PRIMARY KEY,
            profile_id TEXT NOT NULL,
            user_id    TEXT,
            chat_id    TEXT DEFAULT '',
            platform   TEXT DEFAULT 'feishu',
            mode       TEXT DEFAULT 'daily',
            title      TEXT,
            message_count INTEGER DEFAULT 0,
            token_count INTEGER DEFAULT 0,
            compression_count INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now','localtime')),
            updated_at TEXT DEFAULT (datetime('now','localtime')),
            ended_at   TEXT
        );
        CREATE TABLE messages (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            role       TEXT NOT NULL,
            content    TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now','localtime'))
        );
        INSERT INTO sessions (id, profile_id, user_id) VALUES ('s1', 'agent-a', 'u1');
        INSERT INTO messages (session_id, role, content) VALUES ('s1', 'user', '旧消息');
        """
    )
    conn.commit()
    conn.close()


def _dedup_globals() -> dict:
    """从 run_feishu 源码抽出三个去重函数（共享一份 globals，pending 才是同一个列表）。

    不导入 ``run_feishu``：模块导入会建网关、连飞书，测试里不该发生。
    """
    ns: dict = {
        "print": print,
        "time": time,
        "_sqlite3": sqlite3,
        "_dedup_pending": [],
        "_DEDUP_TTL_SECONDS": _DEDUP_TTL_SECONDS,
        "_DEDUP_TTL_CLEAN_INTERVAL": 3600,
        "_DEDUP_BATCH_SIZE": 50,
        "_DEDUP_FLUSH_INTERVAL": 30,
    }
    for name in DEDUP_GLOBALS:
        node = next(
            (n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == name),
            None,
        )
        assert node is not None, f"run_feishu.py 里找不到 {name}()"
        exec(
            compile(ast.Module(body=[node], type_ignores=[]), f"<rf:{name}>", "exec"),
            ns,
        )
    return ns


def _first_toplevel_call(name: str) -> int | None:
    """模块顶层语句（不含函数/类体内）里首次出现 ``name(...)`` 的行号。"""
    lines: list[int] = []
    for node in TREE.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call):
                callee = sub.func
                callee_name = getattr(callee, "id", None) or getattr(callee, "attr", None)
                if callee_name == name:
                    lines.append(sub.lineno)
    return min(lines) if lines else None


def _normalized_statements(sql: str) -> list[str]:
    """去整行注释、按 ``;`` 切句、折叠空白并 casefold —— 用于两处 DDL 逐句比对。"""
    kept = "\n".join(
        line for line in sql.splitlines() if not line.lstrip().startswith("--")
    )
    return [" ".join(chunk.split()).casefold() for chunk in kept.split(";") if chunk.strip()]


def _dedup_migration_path() -> Path:
    matches = sorted(RUNTIME_MIGRATIONS_DIR.glob("*_seen_message_ids.sql"))
    assert len(matches) == 1, f"运行时载体里应当恰好有一条 seen_message_ids 迁移: {matches}"
    return matches[0]


# ── 1. 建表 ─────────────────────────────────────


class TestEnsureSchemaCreatesDedupTable:

    def test_empty_db_gains_the_table(self, tmp_path):
        db = tmp_path / "runtime.db"
        assert not db.exists()

        SessionManager(db_path=str(db)).ensure_schema()

        assert "seen_message_ids" in _tables(db)
        columns = _columns(db, "seen_message_ids")
        assert set(columns) == {"message_id", "platform", "seen_at"}
        # 主键 (message_id, platform)：不同通道的同名 id 不互相顶掉
        assert columns["message_id"] == (1, 1)
        assert columns["platform"] == (1, 2)
        assert columns["seen_at"][0] == 1
        # TTL 清理按 seen_at 删行 ⇒ 必须有索引
        assert _index_columns(db, "idx_seen_at") == ("seen_at",)

    def test_query_works_right_after_first_start(self, tmp_path):
        """空库首启后立刻查询（正是 run_feishu 导入期那一步）不得 ``no such table``。"""
        db = tmp_path / "runtime.db"
        SessionManager(db_path=str(db)).ensure_schema()

        conn = sqlite3.connect(db)
        try:
            assert conn.execute(
                "SELECT message_id, platform FROM seen_message_ids"
            ).fetchall() == []
        finally:
            conn.close()

    def test_existing_rows_survive_repeated_ensure(self, tmp_path):
        db = tmp_path / "runtime.db"
        SessionManager(db_path=str(db)).ensure_schema()
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO seen_message_ids (message_id, platform, seen_at) "
            "VALUES ('om_keep', 'feishu', ?)",
            (time.time(),),
        )
        conn.commit()
        conn.close()

        SessionManager(db_path=str(db)).ensure_schema()  # 重启
        SessionManager(db_path=str(db)).ensure_schema()  # 再重启

        assert _seen_rows(db) == [("om_keep", "feishu")]

    def test_legacy_runtime_db_gains_table_without_losing_rows(self, tmp_path):
        """已有 runtime.db（会话/消息在里面）⇒ 补表，且既有记录一条不丢。"""
        db = tmp_path / "runtime.db"
        _make_legacy_runtime_db(db)
        assert "seen_message_ids" not in _tables(db)

        SessionManager(db_path=str(db)).ensure_schema()

        assert "seen_message_ids" in _tables(db)
        conn = sqlite3.connect(db)
        try:
            assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
        finally:
            conn.close()

    def test_in_memory_mode_still_noop(self):
        SessionManager(db_path=None).ensure_schema()  # db_path=None ⇒ 纯内存，不炸


# ── 2. 建表之后，去重的三条路径才成立 ────────────────


class TestDedupPathsWorkAfterFirstStart:

    def test_flush_then_restart_load_roundtrip(self, tmp_path):
        """写后重启可加载：落库 → 「重启」（重新 ensure_schema）→ 全表读回。"""
        db = tmp_path / "runtime.db"
        SessionManager(db_path=str(db)).ensure_schema()
        ns = _dedup_globals()
        now = time.time()

        ns["_dedup_pending"].extend(
            [("om_1", "feishu", now), ("om_2", "feishu", now)]
        )
        assert ns["_dedup_flush_batch"](str(db)) == 2

        SessionManager(db_path=str(db)).ensure_schema()  # 网关重启

        assert ns["_dedup_load_from_db"](str(db)) == {
            ("om_1", "feishu"),
            ("om_2", "feishu"),
        }

    def test_load_on_empty_table_returns_empty_set(self, tmp_path):
        db = tmp_path / "runtime.db"
        SessionManager(db_path=str(db)).ensure_schema()
        assert _dedup_globals()["_dedup_load_from_db"](str(db)) == set()

    def test_duplicate_insert_is_ignored(self, tmp_path):
        """同一 (message_id, platform) 重复落库不报错也不产生第二行（主键语义）。"""
        db = tmp_path / "runtime.db"
        SessionManager(db_path=str(db)).ensure_schema()
        ns = _dedup_globals()
        now = time.time()

        for _ in range(2):
            ns["_dedup_pending"].extend([("om_dup", "feishu", now)])
            ns["_dedup_flush_batch"](str(db))

        assert _seen_rows(db) == [("om_dup", "feishu")]

    def test_ttl_cleanup_removes_only_expired(self, tmp_path):
        """TTL 清理按 seen_at 删过期行：过期的走、新鲜的留。"""
        db = tmp_path / "runtime.db"
        SessionManager(db_path=str(db)).ensure_schema()
        now = time.time()
        conn = sqlite3.connect(db)
        conn.executemany(
            "INSERT INTO seen_message_ids (message_id, platform, seen_at) VALUES (?, ?, ?)",
            [
                ("om_old", "feishu", now - _DEDUP_TTL_SECONDS - 60),
                ("om_new", "feishu", now),
            ],
        )
        conn.commit()
        conn.close()

        assert _dedup_globals()["_dedup_clean_ttl"](str(db)) == 1
        assert _seen_rows(db) == [("om_new", "feishu")]


# ── 3. 时序与守卫 ───────────────────────────────


def test_dedup_load_runs_after_gateway_creation():
    """模块顶层时序：``create_gateway(...)``（内部 ensure_schema）**早于**去重加载。

    这条是「首次启动不再 no such table」的机制保证 —— 顺序反了，建表就来不及。
    """
    gateway_line = _first_toplevel_call("create_gateway")
    load_line = _first_toplevel_call("_dedup_load_from_db")
    assert gateway_line is not None, "run_feishu.py 顶层应当有 create_gateway(...) 调用"
    assert load_line is not None, "run_feishu.py 顶层应当有 _dedup_load_from_db(...) 调用"
    assert gateway_line < load_line, (
        f"去重加载（第 {load_line} 行）跑在建网关（第 {gateway_line} 行）之前 ⇒ "
        "首次启动仍会 no such table"
    )


def test_seen_message_ids_assigns_the_loaded_set():
    """加载结果确实落在 ``_seen_message_ids`` 上（去重判断读的全局）。"""
    assigns = [
        node
        for node in TREE.body
        if isinstance(node, ast.Assign)
        and any(getattr(t, "id", None) == "_seen_message_ids" for t in node.targets)
    ]
    assert len(assigns) == 1, [a.lineno for a in assigns]
    value = assigns[0].value
    assert isinstance(value, ast.Call)
    assert getattr(value.func, "id", None) == "_dedup_load_from_db"


def test_runtime_ddl_matches_the_migration_file():
    """两本真源（运行时自愈 DDL / 迁移文件）逐句一致 —— 单独改一边必红。"""
    migration = _dedup_migration_path()
    file_statements = _normalized_statements(migration.read_text(encoding="utf-8"))
    runtime_statements = [
        " ".join(statement.split()).casefold().rstrip(";").strip()
        for statement in _SEEN_MESSAGE_IDS_DDL
    ]

    assert runtime_statements == file_statements, (
        f"{migration.name} 与 gateway/core.py::_SEEN_MESSAGE_IDS_DDL 已漂移；"
        "改 DDL 时两边同时改"
    )
    assert any(s.startswith("create table") for s in file_statements)
    assert any(s.startswith("create index") for s in file_statements)


def test_migration_declares_runtime_carrier():
    """载体声明：runtime 专属迁移跑在 flow.db / memory.db 上必须整文件跳过。"""
    path = _dedup_migration_path()
    migration = Migration(
        version=int(path.name[:3]),
        name=path.stem,
        path=str(path),
        description=path.stem,
    )
    assert MigrationRunner._declared_carrier(migration) == "runtime"


def test_only_one_runtime_writer_creates_the_table():
    """防回归：建表写手只能有一个（core.py），别在去重代码里再写一份 DDL。"""
    pattern = re.compile(
        r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?seen_message_ids\b", re.IGNORECASE
    )
    offenders = sorted(
        str(path.relative_to(SRC))
        for path in SRC.rglob("*")
        if path.suffix in {".py", ".sql"} and pattern.search(path.read_text(encoding="utf-8"))
    )
    assert offenders == ["gateway/core.py", str(_dedup_migration_path().relative_to(SRC))]
