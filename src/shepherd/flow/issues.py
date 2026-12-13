"""Issue（工作项）的类型与项目级编号。

术语（见 docs/design/glossary.md）：

- **Issue** = 容器（工作项），`issues` 表承载
- **type** = `story`（需求）| `bug`（缺陷）
- **Task** = 执行单元（不在此模块）

编号：`<项目 KEY>-<序号>`，例如 `PAY-12`。KEY 在**项目创建时显式提供**
（2–6 位大写字母/数字），之后不可改；序号**按项目**递增且永不复用 ——
复用会让「PAY-12 是哪一版」在审计里失去意义。
"""

from __future__ import annotations

import sqlite3

ISSUE_TYPE_STORY = "story"
ISSUE_TYPE_BUG = "bug"
ISSUE_TYPES = (ISSUE_TYPE_STORY, ISSUE_TYPE_BUG)

#: Issue 标题长度上限（**字符**，``strip()`` 之后计数）。
#: ``create_issue`` / ``update_issue`` / ``story(action='create')`` 三个**创建与编辑入口**
#: 必须**同一口径** —— 各写一个数字，迟早出现「创建能过、编辑不能过」（或工具建的
#: 单比 API 建的短），而这种差异只会表现为用户投诉。所以常量住在这里（Issue 领域词汇），
#: 而不是住在某一个入口里。
TITLE_MAX = 200

#: 消息源（人类 / 定时 / 牧笛）落 Story 时的**摘要**长度上限 —— 这类入口的 ``title``
#: 是一句话摘要（全文在 ``content``），机械截断到 50 是既有行为，保持不变。
#: 工具 / API 入口是「用户给定的标题」，走 :data:`TITLE_MAX`，**不**截断。
TITLE_SUMMARY_MAX = 50


class ProjectKeyMissing(ValueError):
    """项目没有 KEY，且 KEY 不允许在编号时静默生成。"""


def normalize_type(value: object) -> str:
    """类型归一：空 ⇒ story；非法 ⇒ ValueError（**不静默降级**）。"""
    raw = str(value or "").strip().lower()
    if not raw:
        return ISSUE_TYPE_STORY
    if raw not in ISSUE_TYPES:
        raise ValueError(f"issue.type 只能是 {' / '.join(ISSUE_TYPES)}，收到 {raw!r}")
    return raw


def ensure_project_key(conn: sqlite3.Connection, project_id: str) -> str:
    """读取项目 KEY；空 ⇒ 报 :class:`ProjectKeyMissing`。

    KEY **只在项目创建时显式提供**，这里不再从项目名派生 —— 中文项目名曾被
    静默派生为 ``PRJ``，导致编号前缀失去业务含义。存量空 KEY 项目必须先补
    KEY 再建 Issue，不允许在编号时偷偷生成。
    """
    row = conn.execute(
        "SELECT project_key, name FROM projects WHERE id = ?", (project_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"project not found: {project_id}")
    existing = str(row["project_key"] or "").strip()
    if existing:
        return existing

    raise ProjectKeyMissing(
        f"项目 {row['name']!r} 没有 project_key；KEY 必须在创建项目时显式提供，"
        "不能在分配 Issue 编号时自动生成"
    )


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
        "SELECT issue_key FROM issues WHERE id = ?", (issue_id,)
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
        "UPDATE issues SET issue_key = ?, issue_number = ? WHERE id = ?",
        (issue_key, number, issue_id),
    )
    return issue_key
