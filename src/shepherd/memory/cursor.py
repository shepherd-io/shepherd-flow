"""UnreadCursor — per-agent read cursor for shared memories.

Each agent keeps a **keyset cursor** per source table. A cursor is the pair
``(last_read_at, last_read_id)`` — the ``(created_at, id)`` of the last row that
was handed to that agent. On context injection only rows *after* that pair are
fetched as "new signals":

    created_at > :ts  OR  (created_at = :ts AND id > :id)

Why a pair and not a single timestamp: ``created_at`` has **second** resolution
(``CURRENT_TIMESTAMP`` / ``datetime('now')``). Comparing ``created_at > cursor``
permanently drops every row written in the same second as the last one that was
read — and ``LIMIT`` means the dropped row is never retried. The id is the
tiebreaker that makes the cursor advance *within* a second.

Two independent cursors, not one
--------------------------------
``shared_memories`` (v1.2 scope model) and ``memories`` (``layer='shared'``) are
different tables with different id domains and different visibility rules. One
cursor cannot serve both — see the design note in
``context/builder.py::_inject_shared_signals`` and
``docs/design/session-and-memory.md`` §4.7.1. The legacy source therefore uses
its own cursor row, keyed ``<profile>|legacy`` (:func:`legacy_cursor_key`).

The id half is the table's **row sequence**, not the public id: for
``shared_memories`` it is ``rowid`` (``SharedMemory.seq``), for ``memories`` it
is ``id`` (``INTEGER PRIMARY KEY AUTOINCREMENT``). Public ids are random uuid
text; a row inserted later within the same second could sort *before* the cursor
and be skipped forever.

Schema note: ``memory_cursors`` is created by ``migrations/014_shared_memory_v12.sql``
only (runtime code must not create these tables — guarded by
``tests/test_memory_db_first_start.py``). ``last_read_id`` was added later, and
production ``memory.db`` has a migration ledger past 014 ⇒ runtime never replays
014. So the additive column is **repaired** here, idempotently, exactly like
``ImprintBackend._init_db`` repairs ``memory_archive.archived_at`` (same
precedent, same reason: the migration file is the contract for fresh installs,
the runtime gate only repairs existing ones).

Usage::

    cursor_mgr = UnreadCursor(db_path="~/.shepherd/data/memory.db")
    ts, mid = cursor_mgr.get_state("<agent-profile>")   # → ('1970-01-01 00:00:00', '')
    cursor_mgr.advance("<agent-profile>", created_at=row.created_at, last_id=row.id)
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from datetime import datetime

DEFAULT_CURSOR = "1970-01-01 00:00:00"

#: 第二读源（``memories`` 表的 ``layer='shared'`` 行）的游标键后缀。
#: 前缀 = 同一个 ``agent_profile``，后缀把它与 ``shared_memories`` 的游标分开 ——
#: 两张表的 id 域不同（uuid / autoincrement），共用一个游标必然互相污染。
LEGACY_CURSOR_SUFFIX = "|legacy"


def legacy_cursor_key(agent_profile: str) -> str:
    """``memories(layer='shared')`` 读源专用游标键（与 v1.2 游标互不干扰）。"""
    return f"{agent_profile}{LEGACY_CURSOR_SUFFIX}"


class UnreadCursor:
    """Per-agent keyset cursor for the shared-memory read sources.

    Default state is ``(1970-01-01 00:00:00, '')`` — the first pull returns all
    history.
    """

    def __init__(self, db_path: str):
        self.db_path: str = os.path.expanduser(db_path)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        self._ensure_keyset_column(conn)
        return conn

    @staticmethod
    def _ensure_keyset_column(conn: sqlite3.Connection) -> None:
        """补 ``memory_cursors.last_read_id``（additive，幂等）。

        表不存在 ⇒ 什么都不做（建表归 ``migrations/014``；本函数只补列，
        绝不在这里 ``CREATE TABLE``）。
        """
        columns = {row[1] for row in conn.execute("PRAGMA table_info(memory_cursors)")}
        if not columns or "last_read_id" in columns:
            return
        conn.execute(
            "ALTER TABLE memory_cursors ADD COLUMN last_read_id TEXT NOT NULL DEFAULT ''"
        )
        conn.commit()

    # ── read ────────────────────────────────────

    def get_state(self, agent_profile: str) -> tuple[str, str]:
        """Return ``(last_read_at, last_read_id)``; default state if no cursor yet.

        ``last_read_id`` is stored as TEXT because the two read sources have
        different id domains (uuid text / integer autoincrement). Each cursor row
        only ever holds ids from one source, so the text form never mixes.
        """
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT last_read_at, last_read_id FROM memory_cursors "
                "WHERE agent_profile = ?",
                (agent_profile,),
            ).fetchone()

        if row is None:
            return DEFAULT_CURSOR, ""
        return (row["last_read_at"] or DEFAULT_CURSOR), (row["last_read_id"] or "")

    def get(self, agent_profile: str) -> str:
        """Return only the ``last_read_at`` half (legacy callers / diagnostics)."""
        return self.get_state(agent_profile)[0]

    # ── write ───────────────────────────────────

    def advance(self, agent_profile: str, *, created_at: str, last_id: str) -> tuple[str, str]:
        """Move the cursor to ``(created_at, last_id)`` — the keyset of the last row read.

        Returns the new state. Never moves backwards: a caller that read nothing
        must not call this at all, and a caller that read an *older* row than the
        stored cursor (possible when two readers race) is clamped to the stored
        value so a slow reader cannot re-open already-delivered rows.
        """
        created_at = created_at or DEFAULT_CURSOR
        last_id = str(last_id or "")
        cur_ts, cur_id = self.get_state(agent_profile)
        if (created_at, _id_sort_key(last_id)) < (cur_ts, _id_sort_key(cur_id)):
            return cur_ts, cur_id

        with closing(self._connect()) as conn:
            conn.execute(
                """INSERT INTO memory_cursors (agent_profile, last_read_at, last_read_id)
                   VALUES (?, ?, ?)
                   ON CONFLICT(agent_profile) DO UPDATE SET
                       last_read_at = excluded.last_read_at,
                       last_read_id = excluded.last_read_id""",
                (agent_profile, created_at, last_id),
            )
            conn.commit()
        return created_at, last_id

    def update(self, agent_profile: str, ts: str | None = None) -> str:
        """Advance the timestamp half only. Returns the new timestamp.

        Kept for callers that only know a timestamp (knock pollers, tests). The
        id half is **cleared**: an id from a previous timestamp would filter rows
        of the new one (``id > old_id`` on a different second) — clearing means
        "everything from this second on is unread", which is the honest reading
        when the caller cannot tell us which row it consumed.
        """
        now = ts or datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        with closing(self._connect()) as conn:
            conn.execute(
                """INSERT INTO memory_cursors (agent_profile, last_read_at, last_read_id)
                   VALUES (?, ?, '')
                   ON CONFLICT(agent_profile) DO UPDATE SET
                       last_read_at = excluded.last_read_at,
                       last_read_id = ''""",
                (agent_profile, now),
            )
            conn.commit()
        return now

    def reset(self, agent_profile: str) -> None:
        """Reset cursor to default (for testing)."""
        with closing(self._connect()) as conn:
            conn.execute(
                "DELETE FROM memory_cursors WHERE agent_profile = ?",
                (agent_profile,),
            )
            conn.commit()


def _id_sort_key(raw: str) -> tuple[int, int, str]:
    """比较两个 id 时的排序键（空串最小，其次数字按数值，最后按文本）。

    只用于 ``advance`` 的「不许倒退」判断。空串 = 「该秒从头发」，必须排在
    任何真实 id 之前 —— 否则「老库补列后的空 id」会被当成比新 id 更大，
    推进直接被判成倒退而丢掉（本函数第一次实现就踩了这个坑）。
    """
    text = str(raw or "")
    if not text:
        return (0, 0, "")
    if text.isdigit():
        return (1, int(text), "")
    return (2, 0, text)
