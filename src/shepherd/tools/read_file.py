"""Read a file from the workspace."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any


def _workspace_dir() -> Path:
    """Return the workspace root, creating it if necessary."""
    ws = Path(os.environ.get("SHEPHERD_WORKSPACE", "/tmp/shepherd_ws"))
    ws.mkdir(parents=True, exist_ok=True)
    return ws


async def _handler(path: str) -> str:
    """Read the file at *path* and return its content."""
    resolved = (_workspace_dir() / path).resolve()
    # Guard: don't read outside the workspace (symlink-aware).
    if not str(resolved).startswith(str(_workspace_dir().resolve())):
        return f"Error: path escapes workspace: {path}"
    try:
        return resolved.read_text(encoding="utf-8")
    except FileNotFoundError:
        return f"Error: file not found: {path}"
    except IsADirectoryError:
        return f"Error: path is a directory: {path}"
    except PermissionError:
        return f"Error: permission denied: {path}"
    except Exception as exc:
        return f"Error reading {path}: {exc}"


read_file: dict[str, Any] = {
    "name": "read_file",
    "description": (
        "Use this instead of cat/head/tail in terminal. "
        "Read the contents of a file in the workspace. "
        "Returns the file content as a string, or an error message."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Path to the file, relative to the workspace directory.",
            },
        },
        "required": ["path"],
    },
    "handler": _handler,
}
