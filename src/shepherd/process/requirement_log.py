"""Requirement Log — write and query requirement_logs table.

Phase 6 M5: ProcessEngine writes requirement logs during execution.
Provides CRUD for the requirement_logs and process_executions tables
(schema defined in migrations/013_phase6_schema.sql).

Design: docs/design/flow-engine.md
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


# ── Domain objects ──────────────────────────────────────

@dataclass
class RequirementLog:
    """A requirement tracking entry in requirement_logs table."""

    id: str
    title: str
    requester: str = ""
    assignee_engine: str = ""
    status: str = "open"  # open | in_progress | done | closed
    kanban_card_id: str = ""
    created_at: str = ""
    updated_at: str = ""

    # Joined data (populated on demand)
    executions: list[ProcessExecution] = field(default_factory=list)


@dataclass
class ProcessExecution:
    """Execution record for a requirement step."""

    id: str
    profile_id: str
    template_name: str = ""
    status: str = "running"
    current_step: str = ""
    instance_data: str = ""
    error: str = ""
    started_at: str = ""
    completed_at: str = ""
    requirement_id: str = ""


# ── Connection ──────────────────────────────────────────

# Database path for requirement tables (now in flow.db)
FLOW_DB_PATH = os.path.expanduser("~/.shepherd/data/flow.db")

def _get_db_path() -> str:
    return os.path.expanduser(
        os.environ.get("SHEPHERD_FLOW_DB_PATH", FLOW_DB_PATH)
    )


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_get_db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


# ── Requirement CRUD ────────────────────────────────────

def create_requirement_log(
    title: str,
    requester: str = "",
    assignee_engine: str = "",
    kanban_card_id: str = "",
) -> RequirementLog:
    """Create a new requirement log entry."""
    import uuid

    req_id = f"req_{uuid.uuid4().hex[:8]}"
    with _connect() as conn:
        conn.execute(
            """INSERT INTO requirement_logs
               (id, title, requester, assignee_engine, status, kanban_card_id)
               VALUES (?, ?, ?, ?, 'open', ?)""",
            (req_id, title, requester, assignee_engine, kanban_card_id),
        )
        conn.commit()
    return get_requirement_log(req_id)


def get_requirement_log(req_id: str) -> RequirementLog:
    """Get a requirement log by ID, including executions."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM requirement_logs WHERE id = ?", (req_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"Requirement not found: {req_id}")

        req = RequirementLog(
            id=row["id"],
            title=row["title"],
            requester=row["requester"] or "",
            assignee_engine=row["assignee_engine"] or "",
            status=row["status"] or "open",
            kanban_card_id=row["kanban_card_id"] or "",
            created_at=row["created_at"] or "",
            updated_at=row["updated_at"] or "",
        )

        # Load executions
        exec_rows = conn.execute(
            "SELECT * FROM process_executions WHERE requirement_id = ? ORDER BY started_at",
            (req_id,),
        ).fetchall()
        req.executions = [
            ProcessExecution(
                id=r["id"],
                profile_id=r["profile_id"],
                template_name=r["template_name"] or "",
                status=r["status"] or "running",
                current_step=r["current_step"] or "",
                instance_data=r["instance_data"] or "",
                error=r["error"] or "",
                started_at=r["started_at"] or "",
                completed_at=r["completed_at"] or "",
                requirement_id=r["requirement_id"] or "",
            )
            for r in exec_rows
        ]

    return req


def list_requirement_logs(
    requester: str | None = None,
    assignee_engine: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> list[RequirementLog]:
    """List requirement logs, optionally filtered."""
    with _connect() as conn:
        query = "SELECT * FROM requirement_logs WHERE 1=1"
        params: list[Any] = []

        if requester:
            query += " AND requester = ?"
            params.append(requester)
        if assignee_engine:
            query += " AND assignee_engine = ?"
            params.append(assignee_engine)
        if status:
            query += " AND status = ?"
            params.append(status)

        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)

        rows = conn.execute(query, params).fetchall()

    return [
        RequirementLog(
            id=r["id"],
            title=r["title"],
            requester=r["requester"] or "",
            assignee_engine=r["assignee_engine"] or "",
            status=r["status"] or "open",
            kanban_card_id=r["kanban_card_id"] or "",
            created_at=r["created_at"] or "",
            updated_at=r["updated_at"] or "",
        )
        for r in rows
    ]


def update_requirement_status(req_id: str, status: str) -> None:
    """Update the status of a requirement log."""
    with _connect() as conn:
        conn.execute(
            "UPDATE requirement_logs SET status = ?, updated_at = datetime('now', 'localtime') WHERE id = ?",
            (status, req_id),
        )
        conn.commit()


# ── Process execution CRUD ──────────────────────────────

def write_process_execution(
    execution_id: str,
    profile_id: str,
    requirement_id: str,
    template_name: str = "",
    status: str = "running",
    current_step: str = "",
    instance_data: dict[str, Any] | None = None,
    error: str = "",
) -> ProcessExecution:
    """Write or update a process execution record.

    Uses INSERT OR REPLACE so it's safe to call on every step.
    """
    with _connect() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO process_executions
               (id, profile_id, template_name, status, current_step, instance_data,
                error, started_at, requirement_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now', 'localtime'), ?)""",
            (
                execution_id,
                profile_id,
                template_name,
                status,
                current_step,
                json.dumps(instance_data) if instance_data else "",
                error,
                requirement_id,
            ),
        )
        conn.commit()

    return ProcessExecution(
        id=execution_id,
        profile_id=profile_id,
        template_name=template_name,
        status=status,
        current_step=current_step,
        instance_data=json.dumps(instance_data) if instance_data else "",
        error=error,
        requirement_id=requirement_id,
    )


def mark_execution_completed(execution_id: str, error: str = "") -> None:
    """Mark a process execution as completed."""
    with _connect() as conn:
        conn.execute(
            """UPDATE process_executions
               SET status = ?, completed_at = datetime('now', 'localtime'), error = ?
               WHERE id = ?""",
            ("completed" if not error else "failed", error, execution_id),
        )
        conn.commit()
