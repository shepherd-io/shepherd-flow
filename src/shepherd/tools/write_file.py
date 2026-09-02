"""Write content to a file in the workspace — with automatic syntax checking.

After writing, checks file syntax (.py→ast, .json→json, .yaml→yaml).
Only NEW errors (not pre-existing) are surfaced. Syntax failures do NOT
block the write — the file is saved and the agent can iterate.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..security.self_guard import (
    audit_block,
    check_path,
    format_block_message,
    request_code_modify_approval,
)
from .syntax_check import check_syntax, error_fingerprints


def _workspace_dir() -> Path:
    """Return the workspace root, creating it if necessary."""
    ws = Path(os.environ.get("SHEPHERD_WORKSPACE", "/tmp/shepherd_ws"))
    ws.mkdir(parents=True, exist_ok=True)
    return ws


async def _handler(path: str, content: str) -> str:
    """Write *content* to the file at *path*.

    Syntax checking runs automatically after write. Only newly-introduced
    errors are reported to the agent; pre-existing errors are filtered out.
    """
    resolved = (_workspace_dir() / path).resolve()

    # Guard: don't write outside the workspace.
    if not str(resolved).startswith(str(_workspace_dir().resolve())):
        return f"Error: path escapes workspace: {path}"

    # ── SelfGuard 路径保护 · SelfGuard protected-dir check ──
    guard = check_path(str(resolved), "write_file")
    if guard.blocked:
        audit_block("write_file", str(resolved), guard)
        if guard.decision == "approval":
            approved = await request_code_modify_approval("write_file", str(resolved), guard)
            if not approved:
                return format_block_message(guard, approved=False)
            # 审批通过 → 继续写入
        else:
            return format_block_message(guard)

    # ── Phase 1: Record pre-existing syntax errors ──
    old_errors: set[str] = set()
    if resolved.exists():
        old_errors = error_fingerprints(check_syntax(str(resolved))["errors"])

    # ── Phase 2: Write the file ──
    try:
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_text(content, encoding="utf-8")
    except PermissionError:
        return f"Error: permission denied: {path}"
    except IsADirectoryError:
        return f"Error: path is a directory: {path}"
    except Exception as exc:
        return f"Error writing {path}: {exc}"

    size = resolved.stat().st_size

    # ── Phase 3: Syntax check — only report NEW errors ──
    result = check_syntax(str(resolved))
    new_errors = error_fingerprints(result["errors"]) - old_errors

    if not new_errors:
        return f"✅ 已写入 · Written: {path} ({size} bytes)"

    # Surface new errors without blocking
    err_list = []
    for e in result["errors"]:
        if e.get("error", "") in new_errors:
            err_list.append(e)

    lines = [
        f"✅ 已写入 · Written: {path} ({size} bytes)",
        f"⚠️ 语法检查未通过 · Syntax check failed ({len(new_errors)} new error(s)):",
    ]
    for e in err_list:
        lines.append(f"   Line {e.get('line', '?')}: {e.get('error', 'unknown')}")
    lines.append("   文件已保存，请修正上述错误 · File saved but fix errors above")
    return "\n".join(lines)


write_file: dict[str, Any] = {
    "name": "write_file",
    "description": (
        "Use this instead of echo/cat heredoc in terminal. "
        "Write content to a file in the workspace. "
        "Creates parent directories if needed. "
        "Automatically checks syntax for .py/.json/.yaml/.yml/.toml files "
        "and reports only newly-introduced errors. "
        "Returns a bilingual (中文 · English) status message."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Path to the file, relative to the workspace directory.",
            },
            "content": {
                "type": "string",
                "description": "The text content to write to the file.",
            },
        },
        "required": ["path", "content"],
    },
    "handler": _handler,
}
