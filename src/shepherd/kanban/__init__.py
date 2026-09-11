"""Kanban module — task board, dispatcher, worker.

Submodules:
- data:       SQLite data access layer
- tools:      9 Agent-facing tool definitions
- dispatcher: Scans ready tasks, spawns workers
- worker:     Executes tasks with heartbeat support

Design: docs/design/kanban-collaboration.md
"""

from . import data, dispatcher, tools, worker

__all__ = ["data", "dispatcher", "tools", "worker"]
