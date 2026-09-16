"""Execute shell commands on a Linux environment.

Soft discipline prompts: read/write/sqlite3 commands get a non-blocking
suggestion at the end of the output (read_file / search_files / write_file
/ patch / db_query tools). SelfGuard blocks dangerous self-operations.

P-Tools · ``workdir`` 走 ``flow.project_context.resolve_paths``（**唯一入口**，设计 §4.2 P2 / §十）：
  - 当前 Story 绑定了 Project ⇒ ``workdir`` 省略时**默认用项目主路径 primary**（cwd 只能有一个）
  - ``workdir`` 在**作用域基准**之外（有 Project = 集合外；无 Project = workspace 外，§十三）
    ⇒ 照常执行（cwd 照设）+ 结果标注 + 审计（**不硬拦**）
  - 未绑定 Project ⇒ ``workdir`` 省略 = workspace（基准内，改动前**逐字一致**）
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

from ..flow import project_context
from ..security.self_guard import (
    audit_block,
    check_command,
    format_block_message,
    request_code_modify_approval,
)


def _workspace_dir() -> Path:
    """Return the workspace root, creating it if necessary."""
    ws = Path(os.environ.get("SHEPHERD_WORKSPACE", "/tmp/shepherd_ws"))
    ws.mkdir(parents=True, exist_ok=True)
    return ws


# ── 软提示模式 · Soft-prompt patterns (non-blocking) ──────────────
# 读文件模式 · Read-file mode
_RE_READ_CMD = re.compile(
    r"\b(?:cat|head|tail|less|more)\s+"
    r"|\b(?:grep|rg|find)\s+"
    r"|\bls\b"
    r"|\bsed\s+-n\b"
)
# 写文件模式 · Write-file mode
_RE_WRITE_CMD = re.compile(
    r"\bsed\s+-i\b"
    r"|\b(?:echo|printf|cat|tee)\b[^|;&<>]*[>»]"
    r"|\b(?:mv|cp|rm|mkdir|touch)\b"
)
# 数据库查询 · SQLite query
_RE_SQLITE_CMD = re.compile(r"\bsqlite3\b")

_SOFT_PROMPTS = {
    "read": "[提示] 检测到文件读取命令，建议使用 read_file / search_files 工具（更安全、可审计）",
    "write": "[提示] 检测到文件写操作，建议使用 write_file / patch 工具（本操作已审计）",
    "sqlite": "[提示] 检测到数据库查询，建议使用 db_query 工具（只读安全）",
}


def _soft_prompt(command: str) -> list[str]:
    """非阻断软提示 · Non-blocking discipline hints for a terminal command.

    Returns: 命中的提示列表（按优先级 sqlite > write > read，最多一条）。
    """
    if not command or not command.strip():
        return []
    if _RE_SQLITE_CMD.search(command):
        return [_SOFT_PROMPTS["sqlite"]]
    if _RE_WRITE_CMD.search(command):
        return [_SOFT_PROMPTS["write"]]
    if _RE_READ_CMD.search(command):
        return [_SOFT_PROMPTS["read"]]
    return []


async def _handler(command: str, workdir: str = "") -> str:
    """Run *command* in the workspace directory and return combined output.

    SelfGuard: 执行前检查 — 命中拦截规则（自服务管理/自进程/机器级/保护目录写
    操作/编码绕过）直接拒绝或触发 code.modify P0 审批，不裸执行。

    Args:
        command: 要执行的 shell 命令。
        workdir: 工作目录（cwd）。省略 ⇒ 项目主路径 primary（无 Project ⇒ workspace，
            与改动前逐字一致）。支持别名 ``@<name>/...``。
    """
    # ── SelfGuard 检查 · SelfGuard check before execution ──
    guard = check_command(command)
    if guard.blocked:
        audit_block("terminal", command, guard)
        if guard.decision == "approval":
            approved = await request_code_modify_approval("terminal", command, guard)
            if approved:
                audit_block("terminal", command, guard)  # 审批通过也留痕（decision=approval）
                # 审批通过 → 继续执行
            else:
                return format_block_message(guard, approved=False)
        else:
            return format_block_message(guard)

    ws_dir = _workspace_dir()
    # ── P-Tools · workdir 走唯一入口（省略 ⇒ primary / 越界标注 + 审计）──
    res = project_context.resolve_paths(workdir, tool="terminal", anchor=str(ws_dir))
    ws = res.target
    if not Path(ws).is_dir():
        return f"Error: workdir is not a directory: {workdir or ws}"
    # ── 软提示前置检查 · Soft-prompt pre-check (non-blocking) ──
    soft_prompts = _soft_prompt(command)

    try:
        result = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=30,
            cwd=ws,
        )
    except subprocess.TimeoutExpired:
        return f"Error: command timed out after 30s: {command}"
    except Exception as exc:
        return f"Error running command '{command}': {exc}"

    output_parts: list[str] = []
    if result.stdout:
        output_parts.append(result.stdout.rstrip())
    if result.stderr:
        output_parts.append(f"[stderr]\n{result.stderr.rstrip()}")
    if result.returncode != 0:
        output_parts.append(f"[exit code: {result.returncode}]")

    # ── 软提示追加 · Append non-blocking discipline hints ──
    if soft_prompts:
        output_parts.append("\n".join(soft_prompts))

    text = "\n".join(output_parts) if output_parts else "(no output)"
    # 越界 / 别名标注（无话可说 ⇒ 原样返回）
    return project_context.annotate(text, res)


terminal: dict[str, Any] = {
    "name": "terminal",
    "description": (
        "Execute shell commands on a Linux environment.\n\n"
        "Do NOT use cat/head/tail to read files — use read_file instead.\n"
        "Do NOT use grep/rg/find to search — use search_files instead.\n"
        "Do NOT use ls to list directories — use search_files(target='files') instead.\n"
        "Do NOT use sed/awk to edit files — use patch instead.\n"
        "Do NOT use echo/cat heredoc to create files — use write_file instead.\n"
        "Reserve terminal for: builds, installs, git, processes, scripts, network,\n"
        "package managers, and anything that needs a shell.\n\n"
        "项目上下文 · Project context: with a Project bound, `workdir` defaults to the "
        "project's primary path (omit it to run there) and `@<name>/...` aliases resolve "
        "to that project path; an out-of-project workdir still runs and is marked"
        "「⚠️ 超出项目路径范围」."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "The shell command to execute.",
            },
            "workdir": {
                "type": "string",
                "description": (
                    "Working directory (cwd) for the command. "
                    "省略 ⇒ 项目主路径 primary（无 Project 时 = workspace 根）。"
                    "支持别名 @<name>/路径。"
                ),
            },
        },
        "required": ["command"],
    },
    "handler": _handler,
}
