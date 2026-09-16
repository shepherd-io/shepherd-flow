"""Read a file from the workspace.

P-Tools · 路径解析**统一走** ``flow.project_context.resolve_paths``（**唯一入口**，设计 §4.2 P2）：
  - 当前 Story 绑定了 Project ⇒ ``path`` 可**省略**（默认落项目主路径 primary）
  - 项目路径**别名**可用：``@flow/src/x.py`` ⇒ 解析到该别名对应的路径
  - ``path`` 在项目路径集合**外** ⇒ **照常执行**，结果里标注「⚠️ 超出项目路径范围」+ 落一条审计
    （**不硬拦** —— §P2 核心取舍）
  - 未绑定 Project ⇒ 行为与改动前**逐字一致**（workspace 沙箱照旧）
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..flow import project_context


def _workspace_dir() -> Path:
    """Return the workspace root, creating it if necessary."""
    ws = Path(os.environ.get("SHEPHERD_WORKSPACE", "/tmp/shepherd_ws"))
    ws.mkdir(parents=True, exist_ok=True)
    return ws


async def _handler(path: str = "") -> str:
    """Read the file at *path* and return its content.

    Args:
        path: 文件路径。省略 ⇒ 落项目主路径（无 Project 时 = workspace 根，与改动前一致）。
    """
    ws = _workspace_dir()
    res = project_context.resolve_paths(path, tool="read_file", anchor=str(ws))
    # 无 Project ⇒ 与改动前**逐字同判**（workspace 沙箱留在原处）；
    # 有 Project ⇒ §P5「不做路径硬沙箱」：越界由标注 + 审计承担，不新增拦截。
    if not res.allowed_in(str(ws)):
        return f"Error: path escapes workspace: {path}"
    resolved = Path(res.target)
    # 错误路径同样带上标注：未绑定时标注是空串（结果逐字符不变），
    # 绑定时「未知别名 / 越界」的**引导**必须能到达模型 —— 失败路径尤其需要。
    try:
        content = resolved.read_text(encoding="utf-8")
    except FileNotFoundError:
        content = f"Error: file not found: {path}"
    except IsADirectoryError:
        content = f"Error: path is a directory: {path}"
    except PermissionError:
        content = f"Error: permission denied: {path}"
    except Exception as exc:
        content = f"Error reading {path}: {exc}"
    return project_context.annotate(content, res)


read_file: dict[str, Any] = {
    "name": "read_file",
    "description": (
        "Use this instead of cat/head/tail in terminal. "
        "Read the contents of a file in the workspace. "
        "Returns the file content as a string, or an error message. "
        "项目上下文 · Project context: when the current Story is bound to a Project, "
        "`path` may be omitted (defaults to the project's primary path) and aliases "
        "`@<name>/...` resolve to that project path. Paths outside the project path set "
        "are still read, and marked「⚠️ 超出项目路径范围」as a note."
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
        },
    },
    "handler": _handler,
}
