"""SQLite-backed session persistence for Shepherd.

Design: docs/design/session-and-memory.md
"""

from __future__ import annotations

import sqlite3
import uuid
from pathlib import Path
from typing import Any

DB_DIR = Path.home() / ".shepherd"
DB_PATH = DB_DIR / "sessions.db"


class SessionStore:
    """Stores agent sessions in a SQLite database.

    Auto-creates the DB directory and tables on first use.
    """

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path else DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _get_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_db(self) -> None:
        with self._get_conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    FOREIGN KEY (session_id) REFERENCES sessions(id)
                )
            """)
            conn.commit()

    def create_session(self, name: str) -> str:
        """Create a new session and return its id."""
        session_id = str(uuid.uuid4())
        with self._get_conn() as conn:
            conn.execute(
                "INSERT INTO sessions (id, name) VALUES (?, ?)",
                (session_id, name),
            )
            conn.commit()
        return session_id

    def get_session(self, name: str) -> dict[str, Any] | None:
        """Look up a session by name. Returns None if not found."""
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT id, name, created_at, updated_at FROM sessions WHERE name = ?",
                (name,),
            ).fetchone()
        return dict(row) if row else None

    def save_message(self, session_id: str, role: str, content: str) -> None:
        """Append a message to a session and bump updated_at."""
        with self._get_conn() as conn:
            conn.execute(
                "INSERT INTO messages (session_id, role, content) VALUES (?, ?, ?)",
                (session_id, role, content),
            )
            conn.execute(
                "UPDATE sessions SET updated_at = datetime('now') WHERE id = ?",
                (session_id,),
            )
            conn.commit()

    def load_messages(self, session_id: str) -> list[dict[str, str]]:
        """Return all messages for a session ordered by insertion."""
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT role, content FROM messages WHERE session_id = ? ORDER BY id",
                (session_id,),
            ).fetchall()
        return [{"role": row["role"], "content": row["content"]} for row in rows]

    def list_sessions(self) -> list[dict[str, Any]]:
        """Return all sessions with message counts, newest first."""
        with self._get_conn() as conn:
            rows = conn.execute("""
                SELECT s.id, s.name, s.created_at,
                       COUNT(m.id) AS message_count
                FROM sessions s
                LEFT JOIN messages m ON s.id = m.session_id
                GROUP BY s.id
                ORDER BY s.updated_at DESC
            """).fetchall()
        return [dict(row) for row in rows]
