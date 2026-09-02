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
            DuplicateError: identical predicate+object already exists.
        """
        scope = self.validate_scope(scope)

        if not predicate or not object:
            raise ValueError("predicate and object must be non-empty")

        mem_id = uuid.uuid4().hex[:12]

        with self._connect() as conn:
            # Duplicate detection
            duplicate = conn.execute(
                """SELECT id FROM shared_memories
                   WHERE predicate = ? AND object = ? AND source_agent = ?
                   LIMIT 1""",
                (predicate, object, source_agent),
            ).fetchone()
            if duplicate:
                raise DuplicateError(
                    f"重复记忆 · duplicate: '{predicate}: {object}' "
                    f"(id={duplicate['id']})"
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
        cursor: str,  # ISO datetime
        limit: int = 20,
    ) -> list[SharedMemory]:
        """Fetch shared memories newer than cursor, visible to this agent.

        Visible = scope='team' OR scope='agent:<agent_profile>'.
        """
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT id, scope, predicate, object, confidence,
                          source_agent, created_at
                   FROM shared_memories
                   WHERE (scope = 'team' OR scope = ?)
                     AND created_at > ?
                   ORDER BY created_at ASC
                   LIMIT ?""",
                (f"agent:{agent_profile}", cursor, limit),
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
            )
            for row in rows
        ]

    def verify(self, memory_id: str) -> SharedMemory | None:
        """Read back a single memory for verification."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT id, scope, predicate, object, confidence,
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
        )

    def delete(self, memory_id: str) -> bool:
        """Delete a shared memory. Returns True if deleted."""
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM shared_memories WHERE id = ?", (memory_id,)
            )
            conn.commit()
            return cur.rowcount > 0
