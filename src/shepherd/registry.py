"""Profile 注册表 — SQLite 持久化 Profile 元数据。

数据库文件: ~/.shepherd/registry.db
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass


@dataclass
class ProfileRecord:
    """Profile 注册表记录。"""
    id: str
    name: str
    icon: str = "🐑"
    description: str = ""
    status: str = "draft"
    inherits: str = "default"
    model: str = ""
    gateway_mode: str = "shared"
    created_at: str = ""
    updated_at: str = ""
    config_hash: str | None = None
    soul_hash: str | None = None


class DuplicateError(Exception):
    """Profile ID 重复。"""
    pass


class StatusTransitionError(Exception):
    """非法的状态转换。"""
    pass


class Registry:
    """Profile 注册表，操作 SQLite 数据库。"""

    # 合法状态转换：from → {allowed to}
    _VALID_TRANSITIONS: dict[str, set[str]] = {
        "draft":     {"active", "archived"},
        "active":    {"suspended", "archived"},
        "suspended": {"active", "archived"},
        "archived":  set(),  # Phase 0 不支持 archived→任意状态
    }

    def __init__(self, db_path: str = "~/.shepherd/registry.db"):
        self.db_path: str = os.path.expanduser(db_path)
        self._ensure_schema()

    # ── 连接管理 ──

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    # ── Schema ──

    def _ensure_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS profile_registry (
                    id          TEXT PRIMARY KEY,
                    name        TEXT NOT NULL,
                    icon        TEXT DEFAULT '🐑',
                    description TEXT DEFAULT '',
                    status      TEXT NOT NULL DEFAULT 'draft',
                    inherits    TEXT DEFAULT 'default',
                    model       TEXT NOT NULL,
                    gateway_mode TEXT DEFAULT 'shared',
                    created_at  TEXT DEFAULT (datetime('now', 'localtime')),
                    updated_at  TEXT DEFAULT (datetime('now', 'localtime')),
                    config_hash TEXT,
                    soul_hash   TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_status ON profile_registry(status);
                CREATE INDEX IF NOT EXISTS idx_created ON profile_registry(created_at);
            """)

    # ── CRUD ──

    def insert(self, profile: ProfileRecord) -> None:
        """插入新 Profile。ID 重复时抛 DuplicateError。"""
        with self._connect() as conn:
            try:
                conn.execute(
                    """INSERT INTO profile_registry
                       (id, name, icon, description, status, inherits,
                        model, gateway_mode, config_hash, soul_hash)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (profile.id, profile.name, profile.icon,
                     profile.description, profile.status, profile.inherits,
                     profile.model, profile.gateway_mode,
                     profile.config_hash, profile.soul_hash),
                )
            except sqlite3.IntegrityError:
                raise DuplicateError(f"Profile '{profile.id}' already exists")

    def update(self, profile_id: str, **fields) -> None:
        """部分更新字段。自动更新 updated_at。"""
        if not fields:
            return  # 无更新

        set_clauses = ", ".join(f"{k} = ?" for k in fields)
        set_clauses += ", updated_at = datetime('now', 'localtime')"
        values = list(fields.values()) + [profile_id]

        with self._connect() as conn:
            conn.execute(
                f"UPDATE profile_registry SET {set_clauses} WHERE id = ?",
                values,
            )

    def get(self, profile_id: str) -> ProfileRecord | None:
        """按 ID 查询单个 Profile。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM profile_registry WHERE id = ?",
                (profile_id,),
            ).fetchone()
            if row is None:
                return None
            return self._row_to_record(row)

    def list(self, status: str | None = None) -> list[ProfileRecord]:
        """列出 Profile。按 status 过滤（可选）。"""
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM profile_registry WHERE status = ? ORDER BY created_at",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM profile_registry ORDER BY created_at",
                ).fetchall()
            return [self._row_to_record(r) for r in rows]

    def set_status(self, profile_id: str, new_status: str) -> None:
        """状态转换，含合法性检查。"""
        record = self.get(profile_id)
        if record is None:
            raise KeyError(f"Profile '{profile_id}' not found")

        old_status = record.status
        allowed = self._VALID_TRANSITIONS.get(old_status, set())
        if new_status not in allowed:
            raise StatusTransitionError(
                f"Cannot transition '{profile_id}' from '{old_status}' "
                f"to '{new_status}'. Allowed: {', '.join(sorted(allowed))}"
            )

        self.update(profile_id, status=new_status)

    def delete(self, profile_id: str) -> None:
        """删除记录。仅限 status='archived'。"""
        record = self.get(profile_id)
        if record is None:
            raise KeyError(f"Profile '{profile_id}' not found")
        if record.status != "archived":
            raise StatusTransitionError(
                f"Cannot delete '{profile_id}' (status={record.status}). "
                "Only archived profiles can be deleted."
            )
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM profile_registry WHERE id = ?",
                (profile_id,),
            )

    def compute_hashes(self, profile_id: str, config_path: str, soul_path: str) -> None:
        """计算并更新 config_hash 和 soul_hash。"""
        import hashlib

        def _sha256(path: str) -> str | None:
            if not os.path.isfile(path):
                return None
            h = hashlib.sha256()
            with open(path, "rb") as f:
                while chunk := f.read(8192):
                    h.update(chunk)
            return h.hexdigest()

        self.update(
            profile_id,
            config_hash=_sha256(config_path),
            soul_hash=_sha256(soul_path),
        )

    # ── 辅助 ──

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> ProfileRecord:
        return ProfileRecord(
            id=row["id"],
            name=row["name"],
            icon=row["icon"],
            description=row["description"],
            status=row["status"],
            inherits=row["inherits"],
            model=row["model"],
            gateway_mode=row["gateway_mode"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            config_hash=row["config_hash"],
            soul_hash=row["soul_hash"],
        )
