"""Kanban data access layer — CRUD for tasks, parents, comments.

Database: memory.db (shared with other modules via MigrationRunner)
Connection: per-call, WAL mode, foreign keys enabled.
"""

from __future__ import annotations

import os
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


# ── domain objects ────────────────────────────────────────────

@dataclass
class KanbanTask:
    id: str
    title: str
    assignee: str
    body: str | None = None
    status: str = "ready"
    priority: int = 0
    tenant: str | None = None
    workspace_kind: str = "scratch"
    workspace_path: str | None = None
    model_override: str | None = None
    max_runtime_seconds: int | None = None
    created_by: str | None = None
    created_at: str | None = None
    started_at: str | None = None
    completed_at: str | None = None
    run_count: int = 0
    max_attempts: int = 3
    last_heartbeat: str | None = None
    heartbeat_count: int = 0
    summary: str | None = None
    metadata: str | None = None

    # populated on load
    parents: list[str] = field(default_factory=list)
    children: list[str] = field(default_factory=list)
    comments: list[dict] = field(default_factory=list)


@dataclass
class KanbanComment:
    id: int | None
    task_id: str
    author: str
    body: str
    created_at: str | None = None


# ── connection ────────────────────────────────────────────────

def _get_db_path() -> str:
    """Resolve memory.db path from environment or default."""
    return os.path.expanduser(
        os.environ.get("SHEPHERD_DB_PATH", "~/.shepherd/data/memory.db")
    )


def _connect() -> sqlite3.Connection:
    """Create a WAL-mode connection with foreign keys enabled."""
    conn = sqlite3.connect(_get_db_path())
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.row_factory = sqlite3.Row
    return conn


# ── task CRUD ─────────────────────────────────────────────────

def _row_to_task(row: sqlite3.Row) -> KanbanTask:
    """Convert a sqlite3.Row to a KanbanTask dataclass."""
    d = dict(row)
    return KanbanTask(**{k: d.get(k) for k in KanbanTask.__dataclass_fields__ if k in d})


def create_task(
    title: str,
    assignee: str,
    body: str | None = None,
    status: str = "ready",
    priority: int = 0,
    parents: list[str] | None = None,
    tenant: str | None = None,
    workspace_kind: str = "scratch",
    workspace_path: str | None = None,
    created_by: str | None = None,
    max_attempts: int = 3,
) -> KanbanTask:
    """Create a new kanban task with optional parent dependencies."""
    task_id = f"t_{uuid.uuid4().hex[:8]}"
    with _connect() as conn:
        conn.execute(
            """INSERT INTO kanban_tasks (id, title, body, assignee, status, priority,
               tenant, workspace_kind, workspace_path, created_by, max_attempts)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (task_id, title, body, assignee, status, priority,
             tenant, workspace_kind, workspace_path, created_by, max_attempts),
        )
        if parents:
            for parent_id in parents:
                conn.execute(
                    "INSERT OR IGNORE INTO kanban_task_parents (parent_id, child_id) VALUES (?, ?)",
                    (parent_id, task_id),
                )
        conn.commit()
    return get_task(task_id)


def get_task(task_id: str) -> KanbanTask:
    """Get a task by ID, including parents, children, and comments."""
    with _connect() as conn:
        row = conn.execute("SELECT * FROM kanban_tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(f"Task not found: {task_id}")
        task = _row_to_task(row)

        # load parents
        parent_rows = conn.execute(
            "SELECT parent_id FROM kanban_task_parents WHERE child_id = ?",
            (task_id,),
        ).fetchall()
        task.parents = [r["parent_id"] for r in parent_rows]

        # load children
        child_rows = conn.execute(
            "SELECT child_id FROM kanban_task_parents WHERE parent_id = ?",
            (task_id,),
        ).fetchall()
        task.children = [r["child_id"] for r in child_rows]

        # load comments
        comment_rows = conn.execute(
            "SELECT * FROM kanban_comments WHERE task_id = ? ORDER BY created_at",
            (task_id,),
        ).fetchall()
        task.comments = [dict(r) for r in comment_rows]

    return task


def list_tasks(
    assignee: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> list[KanbanTask]:
    """List tasks, optionally filtered by assignee and/or status."""
    with _connect() as conn:
        query = "SELECT * FROM kanban_tasks WHERE 1=1"
        params: list[Any] = []
        if assignee:
            query += " AND assignee = ?"
            params.append(assignee)
        if status:
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY priority DESC, created_at ASC LIMIT ?"
        params.append(limit)

        rows = conn.execute(query, params).fetchall()

    tasks = [_row_to_task(r) for r in rows]

    # Load parents for each task
    task_ids = [t.id for t in tasks]
    if task_ids:
        with _connect() as conn:
            placeholders = ",".join("?" for _ in task_ids)
            parent_rows = conn.execute(
                f"SELECT child_id, parent_id FROM kanban_task_parents WHERE child_id IN ({placeholders})",
                task_ids,
            ).fetchall()
        parent_map: dict[str, list[str]] = {}
        for row in parent_rows:
            parent_map.setdefault(row["child_id"], []).append(row["parent_id"])
        for task in tasks:
            task.parents = parent_map.get(task.id, [])

    return tasks


def update_task_status(task_id: str, status: str, **extra) -> None:
    """Update task status and optional extra fields."""
    with _connect() as conn:
        parts = ["status = ?"]
        values: list[Any] = [status]

        for key, val in extra.items():
            parts.append(f"{key} = ?")
            values.append(val)

        values.append(task_id)
        conn.execute(
            f"UPDATE kanban_tasks SET {', '.join(parts)} WHERE id = ?",
            values,
        )
        conn.commit()


def add_comment(task_id: str, author: str, body: str) -> dict:
    """Add a comment to a task. Returns the comment dict."""
    with _connect() as conn:
        cursor = conn.execute(
            "INSERT INTO kanban_comments (task_id, author, body) VALUES (?, ?, ?)",
            (task_id, author, body),
        )
        row = conn.execute(
            "SELECT * FROM kanban_comments WHERE id = ?", (cursor.lastrowid,)
        ).fetchone()
        conn.commit()
    return dict(row)


def add_parent_link(parent_id: str, child_id: str) -> None:
    """Add a parent→child dependency edge."""
    with _connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO kanban_task_parents (parent_id, child_id) VALUES (?, ?)",
            (parent_id, child_id),
        )
        conn.commit()


# ── parent-done promotion ─────────────────────────────────────

def check_and_promote_children(parent_id: str) -> list[str]:
    """Check if all parents of each child are done. Promote ready children to ready.

    Returns list of promoted task IDs.
    """
    promoted: list[str] = []
    with _connect() as conn:
        # Find all todo children of this parent
        children = conn.execute(
            """SELECT child_id FROM kanban_task_parents
               WHERE parent_id = ?""",
            (parent_id,),
        ).fetchall()

        for (child_id,) in children:
            # Check: is child in 'todo' status?
            child = conn.execute(
                "SELECT status FROM kanban_tasks WHERE id = ?", (child_id,)
            ).fetchone()
            if child is None or child["status"] != "todo":
                continue

            # Check: are ALL parents done?
            parent_statuses = conn.execute(
                """SELECT kt.status FROM kanban_tasks kt
                   JOIN kanban_task_parents ktp ON kt.id = ktp.parent_id
                   WHERE ktp.child_id = ?""",
                (child_id,),
            ).fetchall()

            all_done = all(ps["status"] == "done" for ps in parent_statuses)
            if all_done:
                conn.execute(
                    "UPDATE kanban_tasks SET status = 'ready' WHERE id = ?",
                    (child_id,),
                )
                promoted.append(child_id)

        if promoted:
            conn.commit()
    return promoted
