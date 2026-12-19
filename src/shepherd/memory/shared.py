"""SharedMemoryManager — v1.2 scope-based shared memory with duplicate detection.

Usage::

    mgr = SharedMemoryManager(db_path="~/.shepherd/data/memory.db")
    mem_id = mgr.write(
        scope="agent:<agent-profile>",
        predicate="decision",
        object="流程型技能采用 HTML 嵌入方案",
        source_agent="<agent-profile>",
        confidence=0.9,
    )
    # Returns memory id string or raises DuplicateError
"""

from __future__ import annotations

import os
import sqlite3
import uuid
from dataclasses import dataclass
from typing import Optional


VALID_SCOPES = frozenset({"team", "user"})

#: 认领中的 knock 行的 predicate（见 ``memory/knock.py::KNOCK_PREDICATE_CLAIMED``）——
#: **不进下一轮共享记忆注入**：这条 knock 正由召回消费者（``gateway/knock_poller.py``）
#: 通过唤醒轮交付，再当共享记忆行投一次就是重复消费。唤醒失败 / 租约过期会被放回
#: ``knock``（那时它才重新可注入）。
_CLAIMED_KNOCK_PREDICATE = "knock_claimed"


class DuplicateError(ValueError):
    """Raised when a memory with identical predicate+object already exists."""


class InvalidScopeError(ValueError):
    """Raised when scope does not match any valid pattern."""


@dataclass
class SharedMemory:
    """A record in the shared_memories table."""

    id: str
    scope: str
    predicate: str
    object: str
    confidence: float
    source_agent: str
    created_at: str = ""
    #: 表内行序号（``rowid``）—— **keyset 游标的排序键**。
    #: 不能拿 ``id``（uuid4 随机文本）当同秒内的排序键：游标前进到某条之后，
    #: 同一秒内**后插入**的行只要有更小的 uuid 就会被永久跳过。``rowid`` 对新行
    #: 单调递增（无 ``INTEGER PRIMARY KEY`` 的表按 max+1 分配），所以不会漏。
    seq: int = 0


class SharedMemoryManager:
    """Scope-aware shared memory writer with duplicate detection.

    Supports three scope types:
    - ``team`` — visible to all agents (like a group announcement)
    - ``agent:<name>`` — visible only to the named agent (like a DM)
    - ``user`` — user-private (existing path, not used by shared signals)
    """

    def __init__(self, db_path: str):
        self.db_path: str = os.path.expanduser(db_path)

    # ── connection ──────────────────────────────

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    # ── validation ──────────────────────────────

    @staticmethod
    def validate_scope(scope: str) -> str:
        """Validate and normalize scope. Returns normalized scope or raises InvalidScopeError."""
        if scope in VALID_SCOPES:
            return scope
        if scope.startswith("agent:"):
            name = scope[len("agent:"):]
            if name and "/" not in name:
                return scope
        raise InvalidScopeError(
            f"无效作用域 · invalid scope '{scope}': must be team, user, or agent:<name>"
        )

    # ── write ───────────────────────────────────

    def write(
        self,
        *,
        scope: str,
        predicate: str,
        object: str,
        source_agent: str,
        confidence: float = 0.8,
    ) -> str:
        """Write a shared memory with duplicate detection.

        Args:
            scope: 'team', 'user', or 'agent:<name>'
            predicate: Short fact label (e.g. 'decision', 'preference')
            object: The fact content
            source_agent: Profile ID of the writing agent
            confidence: 0.0–1.0 (default 0.8)

        Returns:
            The memory id string (UUID).

        Raises:
            InvalidScopeError: scope is malformed.
            DuplicateError: identical scope+predicate+object already exists.
        """
        scope = self.validate_scope(scope)

        if not predicate or not object:
            raise ValueError("predicate and object must be non-empty")

        mem_id = uuid.uuid4().hex[:12]

        with self._connect() as conn:
            # Duplicate detection —— **必须带 scope**：
            # 同一句话发给两个目标（agent:a / agent:b）是两条不同的记忆。
            # 判据少了 scope 时，第二条被判重复 ⇒ 目标 B 的 shared_memories
            # 永远没有对应行，而工具却回报「成功」（#15 第 5 条）。
            duplicate = conn.execute(
                """SELECT id FROM shared_memories
                   WHERE scope = ? AND predicate = ? AND object = ? AND source_agent = ?
                   LIMIT 1""",
                (scope, predicate, object, source_agent),
            ).fetchone()
            if duplicate:
                raise DuplicateError(
                    f"重复记忆 · duplicate: '{predicate}: {object}' "
                    f"(scope={scope}, id={duplicate['id']})"
                )

            conn.execute(
                """INSERT INTO shared_memories
                   (id, scope, predicate, object, confidence, source_agent)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (mem_id, scope, predicate, object, confidence, source_agent),
            )
            conn.commit()

        return mem_id

    # ── read ────────────────────────────────────

    def get_unread(
        self,
        agent_profile: str,
        cursor: str,  # ISO datetime — the (created_at) half of the keyset cursor
        limit: int = 20,
        after_id: str = "",  # the (rowid) half; '' = start of that second
    ) -> list[SharedMemory]:
        """Fetch shared memories after the keyset cursor, visible to this agent.

        Visible = scope='team' OR scope='agent:<agent_profile>', **minus** rows whose
        predicate is ``knock_claimed`` (a knock the wake consumer is delivering —
        injecting it as a shared-memory line too would deliver the same knock twice,
        see ``memory/knock.py``).

        Keyset pagination: ``created_at > cursor OR (created_at = cursor AND rowid > after_id)``.
        A single-value ``created_at > cursor`` comparison silently drops rows
        written in the same second as the cursor (timestamps are second
        resolution) — and ``LIMIT`` makes a dropped row unreachable forever.
        ``ORDER BY created_at, rowid`` matches the comparison, so the last row of
        a page is always the correct next cursor.

        The tiebreaker is ``rowid``, **not** ``id``: ids are random uuid text, so
        a row inserted later within the same second could sort *before* the
        cursor and be skipped forever. ``rowid`` grows with every insert.
        """
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT rowid AS seq, id, scope, predicate, object, confidence,
                          source_agent, created_at
                   FROM shared_memories
                   WHERE (scope = 'team' OR scope = ?)
                     AND predicate != ?
                     AND (created_at > ? OR (created_at = ? AND rowid > ?))
                   ORDER BY created_at ASC, rowid ASC
                   LIMIT ?""",
                (
                    f"agent:{agent_profile}",
                    _CLAIMED_KNOCK_PREDICATE,
                    cursor,
                    cursor,
                    int(after_id) if str(after_id or "").lstrip("-").isdigit() else 0,
                    limit,
                ),
            ).fetchall()

        return [
            SharedMemory(
                id=row["id"],
                scope=row["scope"],
                predicate=row["predicate"],
                object=row["object"],
                confidence=row["confidence"],
                source_agent=row["source_agent"],
                created_at=row["created_at"],
                seq=row["seq"],
            )
            for row in rows
        ]

    def verify(self, memory_id: str) -> SharedMemory | None:
        """Read back a single memory for verification."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT rowid AS seq, id, scope, predicate, object, confidence,
                          source_agent, created_at
                   FROM shared_memories WHERE id = ?""",
                (memory_id,),
            ).fetchone()

        if row is None:
            return None

        return SharedMemory(
            id=row["id"],
            scope=row["scope"],
            predicate=row["predicate"],
            object=row["object"],
            confidence=row["confidence"],
            source_agent=row["source_agent"],
            created_at=row["created_at"],
            seq=row["seq"],
        )

    def delete(self, memory_id: str) -> bool:
        """Delete a shared memory. Returns True if deleted."""
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM shared_memories WHERE id = ?", (memory_id,)
            )
            conn.commit()
            return cur.rowcount > 0
