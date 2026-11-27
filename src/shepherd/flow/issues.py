"""Issue（工作项）的类型与项目级编号。

术语（见 docs/design/glossary.md）：

- **Issue** = 容器（工作项），`flow_stories` 表承载
- **type** = `story`（需求）| `bug`（缺陷）
- **Task** = 执行单元（不在此模块）

编号：`<项目 KEY>-<序号>`，例如 `PAY-12`。KEY 由项目名机械派生（可后来显式指定），
序号**按项目**递增且永不复用 —— 复用会让「PAY-12 是哪一版」在审计里失去意义。
"""

from __future__ import annotations

import re
import sqlite3

ISSUE_TYPE_STORY = "story"
ISSUE_TYPE_BUG = "bug"
ISSUE_TYPES = (ISSUE_TYPE_STORY, ISSUE_TYPE_BUG)

_KEY_MAX = 6


def normalize_type(value: object) -> str:
    """类型归一：空 ⇒ story；非法 ⇒ ValueError（**不静默降级**）。"""
    raw = str(value or "").strip().lower()
    if not raw:
        return ISSUE_TYPE_STORY
    if raw not in ISSUE_TYPES:
        raise ValueError(f"issue.type 只能是 {' / '.join(ISSUE_TYPES)}，收到 {raw!r}")
    return raw


def _key_base(name: str) -> str:
    base = re.sub(r"[^A-Z0-9]", "", (name or "").upper())
    if not base:
        base = "PRJ"
    # 纯数字 KEY 在 `PAY-12` 里难读，也容易和序号混；至少带一个字母
    if base.isdigit():
        base = "P" + base
    return base[:_KEY_MAX]


def ensure_project_key(conn: sqlite3.Connection, project_id: str) -> str:
    """确保项目有 KEY（空则从项目名派生，冲突加数字后缀），返回 KEY。"""
    row = conn.execute(
        "SELECT project_key, name FROM projects WHERE id = ?", (project_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"project not found: {project_id}")
    existing = str(row["project_key"] or "").strip()
    if existing:
        return existing

    base = _key_base(str(row["name"] or ""))
    candidate = base
    suffix = 1
    while conn.execute(
        "SELECT 1 FROM projects WHERE project_key = ? AND id != ?",
        (candidate, project_id),
    ).fetchone():
        suffix += 1
        candidate = f"{base}{suffix}"
    conn.execute("UPDATE projects SET project_key = ? WHERE id = ?", (candidate, project_id))
    return candidate


def next_issue_number(conn: sqlite3.Connection, project_id: str) -> int:
    """项目内下一个序号（事务内原子递增；失败不占号）。"""
    row = conn.execute(
        "INSERT INTO project_issue_seq (project_id, next_value) VALUES (?, 1) "
        "ON CONFLICT(project_id) DO UPDATE SET next_value = next_value + 1 "
        "RETURNING next_value",
        (project_id,),
    ).fetchone()
    return int(row[0])


def assign_issue_key(
    conn: sqlite3.Connection, issue_id: str, project_id: str
) -> str:
    """给还没有编号的 Issue 分配 `<KEY>-<n>`；已有则原样返回。"""
    row = conn.execute(
        "SELECT issue_key FROM flow_stories WHERE id = ?", (issue_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"issue not found: {issue_id}")
    existing = str(row["issue_key"] or "").strip()
    if existing:
        return existing

    key = ensure_project_key(conn, project_id)
    number = next_issue_number(conn, project_id)
    issue_key = f"{key}-{number}"
    conn.execute(
        "UPDATE flow_stories SET issue_key = ?, issue_number = ? WHERE id = ?",
        (issue_key, number, issue_id),
    )
    return issue_key
