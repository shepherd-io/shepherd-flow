"""
迁移系统 — 按版本号顺序执行 SQL 迁移文件，记录在 schema_version 表中。

用法:
    runner = MigrationRunner("~/.shepherd/data/memory.db")
    applied = runner.run_all()
    print(f"Applied {len(applied)} migrations")

Design: docs/design/session-and-memory.md
"""

from __future__ import annotations

import os
import sqlite3
import re
from dataclasses import dataclass
from pathlib import Path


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

    def apply(self, migration: Migration) -> None:
        """执行单个迁移，成功后写入 schema_version。"""
        with self._connect() as conn:
            conn.executescript(migration.sql)
            conn.execute(
                "INSERT OR REPLACE INTO schema_version (version, description) VALUES (?, ?)",
                (migration.version, migration.description),
            )

    def run_all(self) -> list[Migration]:
        """按序执行所有未应用迁移。返回已执行的迁移列表。"""
        self.ensure_schema_version_table()
        pending = self.get_pending_migrations()
        applied: list[Migration] = []
        for migration in pending:
            self.apply(migration)
            applied.append(migration)
        # 强制 WAL checkpoint，确保后续连接能看到数据
        if applied:
            with self._connect() as conn:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return applied

    # ── Phase 0 兼容：合并 registry.db ─────────────

    def merge_registry_if_exists(self, registry_db_path: str = "~/.shepherd/registry.db") -> int:
        """
        如果 Phase 0 的 registry.db 存在且 memory.db 中 profile_registry 为空，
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
