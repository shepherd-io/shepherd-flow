"""UnreadCursor — per-agent read cursor for shared memories.

Each agent maintains a ``last_read_at`` timestamp. On context injection,
only memories created after this cursor are fetched as "new signals".
After injection the cursor is advanced — the same memory won't appear again.

Usage::

    cursor_mgr = UnreadCursor(db_path="~/.shepherd/data/memory.db")
    ts = cursor_mgr.get("<agent-profile>")       # → '1970-01-01 00:00:00' (first time)
    cursor_mgr.update("<agent-profile>")         # → now
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime

DEFAULT_CURSOR = "1970-01-01 00:00:00"


class UnreadCursor:
    """Per-agent read cursor for shared_memories.

    Default cursor is 1970-01-01 — first pull returns all history.
    """

    def __init__(self, db_path: str):
        self.db_path: str = os.path.expanduser(db_path)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def get(self, agent_profile: str) -> str:
        """Return the last_read_at timestamp for *agent_profile*.

        Returns DEFAULT_CURSOR if no cursor exists yet.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT last_read_at FROM memory_cursors WHERE agent_profile = ?",
                (agent_profile,),
            ).fetchone()

        if row is None:
            return DEFAULT_CURSOR
        return row["last_read_at"]

    def update(self, agent_profile: str, ts: str | None = None) -> str:
        """Advance the cursor. Returns the new timestamp.

        If *ts* is provided, sets cursor to that exact timestamp
        (use the max created_at of memories that were just read).
        Otherwise defaults to utcnow().

        Uses UPSERT: insert if new agent, update if existing.
        """
        now = ts or datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO memory_cursors (agent_profile, last_read_at)
                   VALUES (?, ?)
                   ON CONFLICT(agent_profile) DO UPDATE SET last_read_at = ?""",
                (agent_profile, now, now),
            )
            conn.commit()
        return now

    def reset(self, agent_profile: str) -> None:
        """Reset cursor to default (for testing)."""
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM memory_cursors WHERE agent_profile = ?",
                (agent_profile,),
            )
            conn.commit()
