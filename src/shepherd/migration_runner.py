"""
迁移系统 — 按版本号顺序执行 SQL 迁移文件，记录在 schema_version 表中。

用法:
    runner = MigrationRunner("~/.shepherd/data/memory.db")
    applied = runner.run_all()
    print(f"Applied {len(applied)} migrations")

**两个 schema 写手，一本账**：版本化迁移文件（本模块）是「新鲜安装与测试」的权威，
而生产库里的某些表另有**幂等自愈**写手（例如 ``cron/storage.py::ensure_schema()``
按 ``_ADDED_JOB_COLUMNS`` 补列）。两者会写同一张表 ⇒ 自愈先补列、迁移后跑时，
裸 ``ALTER TABLE … ADD COLUMN`` 会撞「duplicate column name」把建库/迁移期直接抛。
本模块执行前对这类语句做**存在性预检**（见 :meth:`MigrationRunner.apply`），
使任意顺序、任意次数的运行都幂等。

**补列不假设建表者已跑过**：``ALTER TABLE <t> ADD COLUMN …`` 而 ``<t>`` 在**本库**还不
存在（建表迁移没在这个库上执行过，例如只加载了部分迁移的库）= 该做的事还没轮到 ⇒
同样**跳过该语句 + 记一条 WARN**，不让「表都还没建出来」的 DDL 打断整轮迁移
（补列迁移的语义是「保证该列存在」，表由建表者连同列一起创建；见 docs/ADR.md 2026-10-12 条）。

**索引 / 触发器语句不在此列**（``CREATE INDEX … ON <t>`` / ``CREATE TRIGGER … ON <t>``
缺表 = 真错误，照旧抛）：逐句跳过它们等于把「拼错表名」一起吞掉，ADR 2026-11-25 已否决；
挂在别人表上的文件要在**文件头声明依赖**（下面两条），整文件决定去留。

**两条文件头声明（任一不满足 ⇒ 整文件跳过 + WARN，``schema_version`` 照记账本）**：

- ``-- requires-table: a, b`` —— 库上缺其中任一张 ⇒ 跳过（表级依赖，见 ADR 2026-11-25）。
- ``-- carrier-db: runtime`` —— 文件属于**哪个载体库**；目标库是**另一个已知载体**
  （``memory.db`` / ``flow.db`` / ``runtime.db``）⇒ 跳过（载体级错配，见 ADR 2026-11-26）。
  载体由库文件名判定（未知名字 ⇒ 不拦，宁可放行也不误杀测试临时库）。

Design: docs/design/session-and-memory.md
"""

from __future__ import annotations

import fcntl
import logging
import os
import sqlite3
import re
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# ── 语句级预检（幂等补列 / 重命名）────────────────────────────
# 形态仅覆盖迁移里实际出现的两种「会因重复执行而失败」的语句；其余语句原样执行，
# 不猜语义（猜错的后果是把真实错误吞掉）。
_ADD_COLUMN_RE = re.compile(
    r"^ALTER\s+TABLE\s+(?P<table>[\w\"`\[\]]+)\s+ADD\s+(?:COLUMN\s+)?"
    r"(?P<column>[\w\"`\[\]]+)(?:\s|$)",
    re.IGNORECASE | re.DOTALL,
)
_RENAME_COLUMN_RE = re.compile(
    r"^ALTER\s+TABLE\s+(?P<table>[\w\"`\[\]]+)\s+RENAME\s+COLUMN\s+"
    r"(?P<old>[\w\"`\[\]]+)\s+TO\s+(?P<new>[\w\"`\[\]]+)\s*$",
    re.IGNORECASE,
)
# 文件头声明式依赖：`-- requires-table: issues, flow_tasks`
# 库上缺其中任一张 ⇒ **整个文件跳过**（见 MigrationRunner.apply 的说明）。
_REQUIRES_TABLE_RE = re.compile(
    r"^--\s*requires-table\s*:\s*(?P<tables>[A-Za-z_][\w$]*(?:\s*,\s*[A-Za-z_][\w$]*)*)\s*$",
    re.IGNORECASE,
)
# 文件头载体声明：`-- carrier-db: runtime`
# 目标库是**另一个已知载体** ⇒ 整个文件跳过（载体错配，见 MigrationRunner.apply）。
_CARRIER_DB_RE = re.compile(
    r"^--\s*carrier-db\s*:\s*(?P<carrier>[A-Za-z][\w-]*)\s*$",
    re.IGNORECASE,
)

#: 已知的载体库名（取库文件名第一个点之前的部分）。只认这三个 —— 其余名字
#: （测试临时库、手工副本）不参与载体判定：误杀一条本该应用的迁移，比误放代价更大。
_KNOWN_CARRIERS = ("memory", "runtime", "flow")


def _db_carrier(db_path: str) -> str | None:
    """目标库的载体名（``…/runtime.db`` → ``runtime``）；认不出 ⇒ ``None``（不拦）。

    取**文件名**去掉扩展名后的首段：``runtime.db`` → ``runtime``、
    ``flow.db.bak-pre-cleanup-…`` → ``flow``（备份副本仍认得出自己是谁）、
    ``tmpab12cd.db`` → ``None``（测试临时库 ⇒ 不参与判定，全部迁移照跑）。
    """
    stem = Path(db_path).name.split(".")[0].lower()
    return stem if stem in _KNOWN_CARRIERS else None


def _split_statements(sql: str) -> list[str]:
    """把迁移脚本切成独立语句，顺序不变。

    用 :func:`sqlite3.complete_statement` 判定边界 —— 它按 SQLite 的**词法**判断
    （注释、字符串字面量、``CREATE TRIGGER … BEGIN … END`` 体内的分号都不会被误切），
    比按 ``;`` 裸切安全。副作用：一个语句块可能带着它前面的注释行一起返回。
    """
    statements: list[str] = []
    buffer: list[str] = []
    for line in sql.splitlines():
        buffer.append(line)
        chunk = "\n".join(buffer)
        if sqlite3.complete_statement(chunk):
            statements.append(chunk.strip())
            buffer = []
    tail = "\n".join(buffer).strip()
    if tail:
        # 末尾缺分号的残句：仍然送进 sqlite 判定（宁可让它显式报错，也不静默丢语句）
        statements.append(tail)
    return statements


def _strip_sql_comments(statement: str) -> str:
    """去掉整行注释与空行、尾部分号与空白 —— 只用于**识别**语句形态，不用于执行。"""
    kept = [
        line
        for line in statement.splitlines()
        if line.strip() and not line.lstrip().startswith("--")
    ]
    return "\n".join(kept).strip().rstrip(";").strip()


def _unquote(identifier: str) -> str:
    """去掉 SQLite 的标识符引号（``"x"`` / ``\\`x\\``` / ``[x]``）。"""
    ident = identifier.strip()
    if len(ident) >= 2 and ident[0] == ident[-1] and ident[0] in "\"`":
        return ident[1:-1]
    if ident.startswith("[") and ident.endswith("]"):
        return ident[1:-1]
    return ident


@dataclass
class Migration:
    """单个迁移文件。"""
    version: int
    name: str
    path: str
    description: str

    @property
    def sql(self) -> str:
        return Path(self.path).read_text(encoding="utf-8")


class MigrationRunner:
    """按序执行 SQL 迁移，幂等安全。"""

    def __init__(self, db_path: str, migrations_dir: str | None = None):
        self.db_path: str = os.path.expanduser(db_path)
        if migrations_dir is None:
            # 默认 migrations 目录在同级 src/shepherd/migrations/
            # 这里只放**迁移账本库**（memory.db / 新鲜安装与测试基线）的迁移集。
            # 运行时库（runtime.db）专属的迁移在同级 `migrations-runtime/`，
            # 必须显式传 migrations_dir 才会跑到（载体声明见 Migration.apply）。
            migrations_dir = str(
                Path(__file__).parent / "migrations"
            )
        self.migrations_dir: str = migrations_dir
        self._ensure_db_dir()

    # ── 连接 ─────────────────────────────────────

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _ensure_db_dir(self) -> None:
        db_dir = os.path.dirname(self.db_path)
        if db_dir and not os.path.isdir(db_dir):
            os.makedirs(db_dir, exist_ok=True)

    # ── 版本发现 ─────────────────────────────────

    def ensure_schema_version_table(self) -> None:
        """创建 schema_version 表（幂等），第一步迁移前的准备。"""
        with self._connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS schema_version (
                    version     INTEGER PRIMARY KEY,
                    applied_at  TEXT DEFAULT (datetime('now', 'localtime')),
                    description TEXT
                )
            """)

    def get_applied_versions(self) -> set[int]:
        """返回已应用的版本号集合。"""
        self.ensure_schema_version_table()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT version FROM schema_version"
            ).fetchall()
        return {row[0] for row in rows}

    def _parse_migration_filename(self, filename: str) -> tuple[int, str, str] | None:
        """解析 '003_context_blocks.sql' → (3, 'context_blocks', '003_context_blocks')"""
        m = re.match(r"^(\d{3})_(.+)\.sql$", filename)
        if not m:
            return None
        version = int(m.group(1))
        name = m.group(2)
        # description from the comment on line 1 if present
        filepath = os.path.join(self.migrations_dir, filename)
        description = f"Migration {version:03d}: {name}"
        try:
            first_line = Path(filepath).read_text(encoding="utf-8").split("\n")[0]
            if first_line.startswith("--"):
                description = first_line.lstrip("- ").strip()
        except Exception:
            pass
        return version, name, description

    def get_pending_migrations(self) -> list[Migration]:
        """返回所有未应用的迁移，按版本号排序。"""
        applied = self.get_applied_versions()
        pending: list[Migration] = []

        if not os.path.isdir(self.migrations_dir):
            return pending

        for filename in sorted(os.listdir(self.migrations_dir)):
            if not filename.endswith(".sql"):
                continue
            parsed = self._parse_migration_filename(filename)
            if parsed is None:
                continue
            version, name, description = parsed
            if version not in applied:
                pending.append(Migration(
                    version=version,
                    name=name,
                    path=os.path.join(self.migrations_dir, filename),
                    description=description,
                ))

        pending.sort(key=lambda m: m.version)
        return pending

    # ── 执行 ─────────────────────────────────────

    @staticmethod
    def _table_columns(conn: sqlite3.Connection, table: str) -> set[str] | None:
        """表存在 → 返回列名集合；表不存在 → ``None``（区别于「表存在但无该列」）。"""
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        if exists is None:
            return None
        return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}

    def _satisfied_statement(self, conn: sqlite3.Connection, statement: str) -> str | None:
        """语句是否**无事可做**（该做的事已经做过、或还没轮到）→ 返回描述；否则 ``None``（照常执行）。

        只认两种形态，且判据全部来自**实际库状态**（``sqlite_master`` + ``PRAGMA
        table_info``），不靠 try/except 吞异常：

        - ``ALTER TABLE <t> ADD COLUMN <c> …``：
          * ``<c>`` 已在 ``<t>`` 里 ⇒ 跳过（自愈路径或前序迁移已补齐）；
          * ``<t>`` 在**本库**根本不存在 ⇒ 也跳过（补列迁移的语义是「保证该列存在」，
            表由建表者连同列一起创建 —— 建表迁移没在这个库上跑过时，这条补列**还没轮到**）。
        - ``ALTER TABLE <t> RENAME COLUMN <old> TO <new>``：``<old>`` 不在、``<new>``
          已在 ⇒ 跳过（重命名已经发生过）。

        其余情况一律**不跳过** —— 那是真错误，必须响亮：重命名的表不存在、或「旧列在 /
        新列不在」，以及任何非上述两种形态的语句。

        ⚠️ 跳过只在 ``sqlite_master`` 说得出话时发生（``_table_columns`` 的 ``None``
        专表「表不存在」，与「表存在但没有该列」严格区分）；代价是 ``ADD COLUMN`` 的
        表名拼错也会被当作「还没轮到」，因此**表名拼错不再报错**是已知取舍
        （见 docs/ADR.md 2026-10-12 条）。
        """
        sql = _strip_sql_comments(statement)

        match = _ADD_COLUMN_RE.match(sql)
        if match is not None:
            table = _unquote(match.group("table"))
            column = _unquote(match.group("column"))
            columns = self._table_columns(conn, table)
            if columns is None:
                return f"table {table} does not exist yet (ADD COLUMN {table}.{column})"
            if column in columns:
                return f"column {table}.{column} already exists (ADD COLUMN)"
            return None

        match = _RENAME_COLUMN_RE.match(sql)
        if match is not None:
            table = _unquote(match.group("table"))
            old = _unquote(match.group("old"))
            new = _unquote(match.group("new"))
            columns = self._table_columns(conn, table)
            if columns is not None and old not in columns and new in columns:
                return f"rename {table}.{old} → {new} already applied (RENAME COLUMN)"
            return None

        return None

    # ── 文件头声明式依赖 / 载体 ──────────────────

    @staticmethod
    def _header_lines(migration: Migration) -> list[str]:
        """文件头注释行（**第一条语句之前**的注释区，空行跳过）。

        **只认文件头** —— 正文里的同名注释不参与，避免「说明文字被当成依赖 /
        载体声明」。
        """
        lines: list[str] = []
        for line in migration.sql.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("--"):
                lines.append(stripped)
                continue
            break
        return lines

    @staticmethod
    def _declared_required_tables(migration: Migration) -> list[str]:
        """读文件头 ``-- requires-table: a, b`` 声明的依赖表（无声明 ⇒ ``[]``）。"""
        tables: list[str] = []
        for line in MigrationRunner._header_lines(migration):
            match = _REQUIRES_TABLE_RE.match(line)
            if match is not None:
                tables.extend(
                    part.strip() for part in match.group("tables").split(",")
                )
        # 去重且保序
        return list(dict.fromkeys(tables))

    @staticmethod
    def _declared_carrier(migration: Migration) -> str | None:
        """读文件头 ``-- carrier-db: <name>`` 声明的载体库（无声明 ⇒ ``None``）。"""
        for line in MigrationRunner._header_lines(migration):
            match = _CARRIER_DB_RE.match(line)
            if match is not None:
                return match.group("carrier").strip().lower()
        return None

    @staticmethod
    def _record_applied(conn: sqlite3.Connection, migration: Migration) -> None:
        """跳过与成功共用的账本写入（``INSERT OR REPLACE``，重复应用不报错）。"""
        conn.execute(
            "INSERT OR REPLACE INTO schema_version (version, description) VALUES (?, ?)",
            (migration.version, migration.description),
        )

    def apply(self, migration: Migration) -> None:
        """执行单个迁移，成功后写入 schema_version。

        逐语句执行（而非 ``executescript`` 整块灌），执行前对每条「补列 / 重命名」语句
        做存在性预检：**无事可做**（列已在 / 补列的表还没建出来 / 重命名已完成）即
        **跳过该语句 + 记一条 WARN**。账本语义不削弱 —— 已应用的仍记进
        ``schema_version``、未应用的仍照常补上；只是不再让**重复的** DDL 或**表还没
        建出来**的补列把建库/迁移期打断。

        **文件头声明式依赖**（``-- requires-table: a, b``）：库上缺其中任一张表 ⇒
        **整个文件跳过**（记 WARN + 照记账本），一条语句都不执行。为什么整文件跳过
        而不是逐语句：一个迁移里的 DDL 常常互相依赖（加列 → 建索引 → 建触发器），
        半执行会留下错位结构。为什么需要这个：``flow.db`` 的表由
        ``flow/db.py::ensure_schema()`` 幂等自愈（不走迁移），而 ``memory.db`` 走迁移
        ⇒ 同一套迁移文件会落到「表根本不在」的库上。没有声明的文件行为**完全不变**。

        **文件头载体声明**（``-- carrier-db: runtime``）：文件属于哪个载体库。
        目标库是**另一个已知载体**（``memory.db`` / ``flow.db``）⇒ 同样整文件跳过 +
        WARN —— 这类文件跑错库不是「无事可做」而是**事故**（例如 ``CREATE TABLE
        session_bindings`` 会把运行时表建进 flow.db）。载体按库文件名判定，认不出的
        名字（测试临时库、手工副本）不参与判定 ⇒ 行为与没有这条声明时一致。
        判据是「声明 ≠ 目标」，**不猜**文件里到底挂在哪张表上。
        """
        with self._connect() as conn:
            carrier = self._declared_carrier(migration)
            target_carrier = _db_carrier(self.db_path)
            if carrier is not None and target_carrier is not None and carrier != target_carrier:
                logger.warning(
                    "迁移 %03d 跳过整个文件 · 载体库不匹配 (carrier mismatch): "
                    "本文件属于 %s 载体，目标库是 %s 载体（%s）—— 该文件的 DDL 不属于"
                    "本库；若确认对象归属有变，改文件头的 `-- carrier-db:` 再重跑",
                    migration.version,
                    carrier,
                    target_carrier,
                    os.path.basename(self.db_path),
                )
                self._record_applied(conn, migration)
                return
            required = self._declared_required_tables(migration)
            missing = [t for t in required if self._table_columns(conn, t) is None]
            if missing:
                logger.warning(
                    "迁移 %03d 跳过整个文件 · skipping migration: required table(s) "
                    "not in this db: %s（本库不承载这些表；若这是 flow.db，先建 flow "
                    "表再重跑本迁移）",
                    migration.version,
                    ", ".join(missing),
                )
                self._record_applied(conn, migration)
                return
            for statement in _split_statements(migration.sql):
                satisfied = self._satisfied_statement(conn, statement)
                if satisfied is not None:
                    logger.warning(
                        "迁移 %03d 跳过无事可做的语句 · skipping nothing-to-do "
                        "statement: %s",
                        migration.version,
                        satisfied,
                    )
                    continue
                conn.execute(statement)
            self._record_applied(conn, migration)

    def run_all(self, max_version: int | None = None) -> list[Migration]:
        """按序执行未应用迁移，返回已执行的迁移列表。

        ``max_version``：只执行 ``version <= max_version`` 的迁移（``None`` = 不设上限）。
        存在的理由是「载体基线」—— ``memory.db`` 的首启只要建到它的载体基线（见
        :data:`MEMORY_SCHEMA_MAX`），再往后的迁移文件讲的是别的载体对象。
        **账本语义不变**：超出上限的文件既不执行、也不记账，下次带更高上限调用时仍是待办。
        """
        self.ensure_schema_version_table()
        pending = self.get_pending_migrations()
        if max_version is not None:
            pending = [m for m in pending if m.version <= max_version]
        applied: list[Migration] = []
        for migration in pending:
            self.apply(migration)
            applied.append(migration)
        # 强制 WAL checkpoint，确保后续连接能看到数据
        if applied:
            with self._connect() as conn:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return applied

    # ── 向后兼容：合并旧 registry.db ─────────────

    def merge_registry_if_exists(self, registry_db_path: str = "~/.shepherd/registry.db") -> int:
        """
        如果旧的 registry.db 存在且 memory.db 中 profile_registry 为空，
        则将 registry.db 中的数据合并进来。

        返回合并的记录数（0 表示无需合并）。
        """
        expanded = os.path.expanduser(registry_db_path)
        if not os.path.isfile(expanded):
            return 0

        # 从 registry.db 读取（转为 dict 后立即关闭源连接）
        src_conn = sqlite3.connect(expanded)
        src_conn.row_factory = sqlite3.Row
        try:
            rows = src_conn.execute("SELECT * FROM profile_registry").fetchall()
        except sqlite3.OperationalError:
            src_conn.close()
            return 0

        if not rows:
            src_conn.close()
            return 0

        row_dicts = [dict(r) for r in rows]
        src_conn.close()

        # 写入 memory.db — 单连接，不使用 with
        dst_conn = None
        try:
            dst_conn = self._connect()
            for r in row_dicts:
                dst_conn.execute(
                    """INSERT OR IGNORE INTO profile_registry
                       (id, name, icon, description, status, inherits,
                        model, gateway_mode, created_at, updated_at,
                        config_hash, soul_hash)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        r["id"], r["name"] or "unknown",
                        r["icon"] or "🐑",
                        r["description"] or "",
                        r["status"] or "draft",
                        r["inherits"] or "default",
                        r["model"] or "unknown",
                        r["gateway_mode"] or "shared",
                        r["created_at"] or "",
                        r["updated_at"] or "",
                        r["config_hash"],
                        r["soul_hash"],
                    ),
                )
            dst_conn.commit()
            # 验证写入
            actual = dst_conn.execute(
                "SELECT COUNT(*) FROM profile_registry"
            ).fetchone()[0]
            return actual  # 返回实际写入行数
        finally:
            if dst_conn is not None:
                dst_conn.close()


# ═══════════════════════════════════════════════
# 运行时首启入口（唯一）
# ═══════════════════════════════════════════════

#: ``memory.db`` 载体基线的**最高迁移版本** —— 首启只建到这里。
#:
#: 含义是「memory 载体的对象集合止于哪一版」，不是「仓库迁移集的最新版」。两者故意
#: 分开：``src/shepherd/migrations/`` 是**所有载体**迁移文件的合并视图（新装/测试的
#: 权威），而 015 之后的文件讲的对象早已搬到别的载体（016+ 的 ``sessions`` /
#: ``cron_jobs`` → runtime.db，``requirement_*`` / ``process_executions`` → flow.db）。
#: 实测生产 ``memory.db`` 的账本正是 ``1..15``；首启若跑完全部文件，新装库会比生产
#: **多出 10 张别的载体的表**（32 vs 15 的由来），「新装能跑、生产 no such table」这类
#: 反向事故就从这里发芽。
#:
#: 为什么用「版本上限」而不是给每个文件补 ``-- carrier-db`` 头：补头要逐文件裁定归属，
#: 还会牵出 001–015 里 ``sessions`` / ``messages`` 的历史归属债（对象早已搬到
#: runtime.db）—— 那是独立的归属梳理任务。这里只钉住「memory 载体建到 015」这一条
#: 事实，改动面最小；哪天归属梳理清楚了，把本常量上调和文件头一起改即可。
MEMORY_SCHEMA_MAX = 15


def _applied_versions_if_ledgered(db_path: str) -> set[int] | None:
    """库上已有迁移账本 ⇒ 返回已应用版本集合；**没有账本表** ⇒ ``None``。

    与 :meth:`MigrationRunner.get_applied_versions` 的区别：本函数**不建**
    ``schema_version``（判「有没有账本」不能顺手造一个）。
    """
    conn = sqlite3.connect(db_path)
    try:
        has_ledger = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'"
        ).fetchone()
        if has_ledger is None:
            return None
        return {row[0] for row in conn.execute("SELECT version FROM schema_version")}
    finally:
        conn.close()


def bootstrap_memory_db(db_path: str, migrations_dir: str | None = None) -> list[Migration]:
    """对 ``memory.db`` 跑首启迁移 —— **运行时首启的唯一入口**。

    落点：``memory_backend.ImprintBackend.__init__`` 在自愈建表（``_init_db``）之前调用
    本函数。源码直跑 / 容器启动 / 灾备重建 / 测试临时库都构造 backend ⇒ 都走这一条路，
    因此 **不需要也不允许** 在 ``scripts/install.sh`` 里再开第二个入口。

    为什么需要它：``ImprintBackend._init_db()`` 只兜底 ``memories`` 与 ``memory_archive``
    两张表，014 的 ``shared_memories`` / ``memory_cursors`` **全仓没有自愈 DDL** ⇒ 新装
    实例上 ``memory/shared.py`` / ``memory/cursor.py`` / ``gateway/knock_poller.py``
    / ``context/builder.py`` 全部运行期 ``no such table``。

    **载体基线（只建到 :data:`MEMORY_SCHEMA_MAX`）**：``migrations/`` 目录是**所有载体**
    迁移文件的合并视图，015 之后的文件讲的对象早已搬去别的载体（016+ 的 ``sessions`` /
    ``cron_jobs`` → runtime.db、``requirement_*`` / ``process_executions`` → flow.db）。
    所以首启只跑 ``version <= MEMORY_SCHEMA_MAX``：跑满全部文件会让新装库比生产多出
    10 张别的载体的表 —— 「新装能跑、生产 ``no such table``」这类反向事故正是从这里发芽。
    文件头 ``-- carrier-db`` 是更细的机制，但 32 个文件里**一个都没声明**（历史债），
    逐文件裁定归属是独立任务；在运行期只钉住「memory 载体建到 015」这一条实测事实。

    **账本闸门（本函数只做首启，不做升级）**：库上**已有** ``schema_version`` 且非空 ⇒
    这是「已经首启过」的库，运行期**一条迁移都不跑**（返回 ``[]``），只把「基线内仍未
    应用」的条目记一条 WARN —— 016+ 不在统计里，否则生产每次启动都会刷「17 条未应用」，
    而这 17 条根本不归 memory 载体，纯噪声还会让人误以为生产库落后。判据来自实测：
    生产 ``memory.db`` 的账本停在 015，而它的载体后来把 ``sessions`` / ``cron_jobs``
    搬去了 sessions.db / runtime.db ⇒ 补跑 016+ 会直接 ``no such table: main.sessions``
    （016 里 ``story_session_bindings`` 挂在 sessions 上）。账本在 ⇒ 结构归属已定，
    运行期不猜、不改。
    没有账本（新库 / 只有自愈表的库）⇒ 从 001 跑到 015：001–013 基本
    ``IF NOT EXISTS``、008/011 的 ``ADD COLUMN`` 有存在性预检、014 自带
    ``IF NOT EXISTS`` ⇒ 对「只有 memories 的自愈老库」也是补齐而不是重建。

    为什么必须 ``flock``：两个进程同时首启会**都**读到「没有账本」，然后一起从 001
    跑 —— 账本写入用 ``INSERT OR REPLACE`` 掩盖重复，但 DDL 竞争仍能让其中一方整轮
    失败。锁文件是 ``<db>.migrate.lock``（独立文件，不锁 db 本体，避免与 SQLite 自己
    的文件锁搅在一起）；``flock`` 随 fd 关闭/进程退出由内核释放，不存在死锁，因此这里
    **阻塞等待**而不是超时放弃 —— 放弃等于回到竞态。

    Returns:
        本次实际执行的迁移（已有账本 / 已全绿的库 ⇒ ``[]``）。
    """
    path = os.path.expanduser(db_path)
    db_dir = os.path.dirname(path) or "."
    os.makedirs(db_dir, exist_ok=True)

    lock_path = f"{path}.migrate.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            # 另一个进程正在首启/迁移：让它跑完，再读它落下的账本。
            logger.info(
                "memory.db 首启迁移等待另一个进程 · waiting for another bootstrap: %s",
                lock_path,
            )
            fcntl.flock(fd, fcntl.LOCK_EX)

        runner = MigrationRunner(path, migrations_dir)
        applied = _applied_versions_if_ledgered(path)
        pending = runner.get_pending_migrations()
        in_scope = [m for m in pending if m.version <= MEMORY_SCHEMA_MAX]
        out_of_scope = [m for m in pending if m.version > MEMORY_SCHEMA_MAX]
        if applied:
            if in_scope:
                logger.warning(
                    "memory.db 已有迁移账本（%d 条，最高 %03d），运行期不改 schema · "
                    "ledger present, leaving schema alone — 载体基线内还有 %d 条未应用: %s"
                    "（需要时用 doctor/install 显式补；本条只提示，不动库）",
                    len(applied),
                    max(applied),
                    len(in_scope),
                    ", ".join(f"{m.version:03d}" for m in in_scope),
                )
            return []
        if out_of_scope:
            logger.info(
                "memory.db 首启只建到载体基线 %03d · skipping %d migration(s) owned by "
                "other carriers: %s（016+ 的对象归 runtime.db / flow.db，见 MEMORY_SCHEMA_MAX）",
                MEMORY_SCHEMA_MAX,
                len(out_of_scope),
                ", ".join(f"{m.version:03d}" for m in out_of_scope),
            )
        return runner.run_all(max_version=MEMORY_SCHEMA_MAX)
    finally:
        os.close(fd)  # 关闭 fd 即释放 flock（锁与 fd 同生命周期）


