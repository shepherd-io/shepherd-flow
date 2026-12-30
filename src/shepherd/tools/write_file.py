"""Write content to a file in the workspace — with automatic syntax checking.

After writing, checks file syntax (.py→ast, .json→json, .yaml→yaml).
Only NEW errors (not pre-existing) are surfaced. Syntax failures do NOT
block the write — the file is saved and the agent can iterate.

P-Tools · 路径解析**统一走** ``flow.project_context.resolve_paths``（**唯一入口**，设计 §4.2 P2）：
  - 有 Project ⇒ ``path`` 可省略（默认 primary）/ 支持 ``@别名`` / 越界照常写 + 标注 + 审计
  - 无 Project ⇒ 作用域基准 = ``SHEPHERD_WORKSPACE``（历史默认值）：基准内与改动前**逐字一致**
    （标注空串 ⇒ 结果逐字符不变）；基准**外**同样照常写 + 标注 + 审计（§十三：**不再硬拒**）
"""

from __future__ import annotations

from .tool_policy import CLASS_EXECUTE, RISK_SAFE_WRITE, declare

from pathlib import Path
from typing import Any

from ..flow import project_context
from ..paths import get_workspace_path
from ..security.self_guard import (
    audit_block,
    check_path,
    format_block_message,
    prepend_approval_note,
    request_code_modify_approval,
)
from .syntax_check import check_syntax, error_fingerprints


def _workspace_dir() -> Path:
    """Return the workspace root, creating it if necessary."""
    ws = Path(get_workspace_path())
    ws.mkdir(parents=True, exist_ok=True)
    return ws


async def _handler(path: str = "", content: str = "") -> str:
    """Write *content* to the file at *path*.

    Syntax checking runs automatically after write. Only newly-introduced
    errors are reported to the agent; pre-existing errors are filtered out.

    Args:
        path: 目标文件路径。省略 ⇒ 落项目主路径（无 Project 时 = workspace 根）。
        content: 要写入的文本。
    """
    ws = _workspace_dir()
    res = project_context.resolve_paths(path, tool="write_file", anchor=str(ws))
    # §十三 作用域统一：**调用层硬拒已删除**（原来这里返回
    # ``Error: path escapes workspace``）—— 越界（有 Project = 集合外；
    # 无 Project = workspace 之外）一律「允许 + 标注 + 审计」。
    # 写侧唯一的兜底是下一段的 SelfGuard 保护目录判定（``.shepherd/data`` 等仍 deny）。
    resolved = Path(res.target)

    # ── SelfGuard 路径保护 · SelfGuard protected-dir check ──
    guard = check_path(str(resolved), "write_file")
    # 批准提示（#572）：批准后 prepend 到**本次调用的最终结果**（写入成功 / 权限失败 /
    # 目录 / 语法告警 都拼）。以前批准分支什么都不说 ⇒ 模型以为「没弹审批卡」。
    approval_note = ""
    if guard.blocked:
        audit_block("write_file", str(resolved), guard)
        if guard.decision == "approval":
            approved = await request_code_modify_approval("write_file", str(resolved), guard)
            if not approved:
                return format_block_message(guard, approved=False)
            # 审批通过 → 继续写入；批准提示随结果带回给模型
            approval_note = format_block_message(guard, approved=True)
        else:
            return format_block_message(guard)

    # ── Step 1: Record pre-existing syntax errors ──
    old_errors: set[str] = set()
    if resolved.exists():
        old_errors = error_fingerprints(check_syntax(str(resolved))["errors"])

    # ── Step 2: Write the file ──
    try:
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_text(content, encoding="utf-8")
    except PermissionError:
        return prepend_approval_note(
            approval_note, project_context.annotate(f"Error: permission denied: {path}", res)
        )
    except IsADirectoryError:
        return prepend_approval_note(
            approval_note, project_context.annotate(f"Error: path is a directory: {path}", res)
        )
    except Exception as exc:
        return prepend_approval_note(
            approval_note, project_context.annotate(f"Error writing {path}: {exc}", res)
        )

    size = resolved.stat().st_size

    # ── Step 3: Syntax check — only report NEW errors ──
    result = check_syntax(str(resolved))
    new_errors = error_fingerprints(result["errors"]) - old_errors

    if not new_errors:
        return prepend_approval_note(
            approval_note,
            project_context.annotate(f"✅ 已写入 · Written: {path} ({size} bytes)", res),
        )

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
    return prepend_approval_note(
        approval_note, project_context.annotate("\n".join(lines), res)
    )


write_file: dict[str, Any] = {
    "name": "write_file",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 单动作 · 写盘：汇总回合**不给**（执行是分身的活）；风险按路径动态细化
    # （工作区内 safe_write / 区外 risky_write，见 security.approval._classify_tool）。
    "policy": declare(
        tool="write_file",
        sole={
            "risk": RISK_SAFE_WRITE,
            "summary_turn": False,
            "class": CLASS_EXECUTE,
            "hint": "write-to-disk",
        },
    ),
    "description": (
        "Use this instead of echo/cat heredoc in terminal. "
        "Write content to a file in the workspace. "
        "Creates parent directories if needed. "
        "Automatically checks syntax for .py/.json/.yaml/.yml/.toml files "
        "and reports only newly-introduced errors. "
        "项目上下文 · Project context: with a Project bound, `path` may be omitted "
        "(defaults to the project's primary path) and `@<name>/...` aliases resolve to "
        "that project path; paths outside the project path set are still written and "
        "marked「⚠️ 超出项目路径范围」. Without a Project the workspace "
        "(SHEPHERD_WORKSPACE) is the scope baseline and paths outside it are still "
        "written too (scope never refuses, it only marks). "
        "Returns a bilingual (中文 · English) status message."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": (
                    "Path to the file, relative to the workspace directory "
                    "(or to the project primary path when a Project is bound). "
                    "可省略 ⇒ 项目主路径。支持别名 @<name>/路径。"
                ),
            },
            "content": {
                "type": "string",
                "description": "The text content to write to the file.",
            },
        },
        "required": ["content"],
    },
    "handler": _handler,
}
