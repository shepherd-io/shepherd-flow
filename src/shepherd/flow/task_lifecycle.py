"""Task 生命周期（取消 / 拒绝 / 追加）与「最后一个 Task 收口」项目开关。

设计依据 · Design: docs/design/work-item-status-and-roles.md §8.9
                 docs/contracts/api-v1.yaml（TaskStatus / task-settings）

口径（0.4.0 · #284）：

- Task 六态：``open`` / ``assigned`` / ``in_progress`` / ``resolved`` /
  ``cancelled`` / ``refused``（``TASK_STATES`` 在 ``flow/db.py``）。
- ``cancelled``（需求不要了 / 范围移除）**不算未完成**：不进 ``pending_tasks``，
  但不改变「Task 覆盖」的事实 —— 全部 Task 都取消时仍**不能**自动 resolve 成成功。
- ``refused``（与架构设计冲突 / 拒绝做）**不算完成**：进 ``pending_tasks``，
  阻塞 Issue resolve（需改范围、替换任务或拒绝 Issue）。
- 两者都是**终态**：不可再 claim、不可被交付验收改回 ``resolved``。
- 项目开关 ``auto_resolve_on_last_task``（默认 **ON**）：开启且在 ``in_progress``
  且 ``require_resolution_ready()`` 通过时，由系统 actor 触发 ``in_progress ->
  resolved``；被 gate 阻塞则保持 ``in_progress``。
"""

from __future__ import annotations

import sqlite3

#: Task 终态（取消 / 拒绝）：拒绝再有 claim / 交付 / 状态推进。
TASK_STATUS_CANCELLED = "cancelled"
TASK_STATUS_REFUSED = "refused"
TASK_STOPPED_STATUSES: tuple[str, ...] = (TASK_STATUS_CANCELLED, TASK_STATUS_REFUSED)

#: 不算「未完成」的 Task 状态（``pending_tasks`` 排除它们）。
#: 🔴 只排除 ``cancelled``：``refused`` 仍算未完成（阻塞 resolve）。
TASK_PENDING_EXCLUDED: tuple[str, ...] = (TASK_STATUS_CANCELLED,)

#: 不允许追加 Task 的 Issue 状态（终态 + 归档）。
ISSUE_APPEND_TERMINAL_STATUSES: tuple[str, ...] = ("done", "closed", "archived")

#: 无 phase 时新建的默认阶段标题（§8.9「默认 Execution 阶段」）。
DEFAULT_EXECUTION_PHASE_TITLE = "Execution"

#: 项目开关名（PATCH /v1/projects/{id}/task-settings 的第五字段）。
SETTING_AUTO_RESOLVE_ON_LAST_TASK = "auto_resolve_on_last_task"

#: 默认 **ON**：最后一个 Task resolved 且过得了 guard ⇒ 系统收口 Issue。
DEFAULT_AUTO_RESOLVE_ON_LAST_TASK = True


class TaskLifecycleError(ValueError):
    """Task 生命周期设置不合法（写侧不静默回落默认值）。"""


def normalize_auto_resolve_on_last_task(value: object) -> bool:
    """校验并归一开关 ``auto_resolve_on_last_task``；非法 ⇒ :class:`TaskLifecycleError`。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raw = str(value if value is not None else "").strip().lower()
    if raw in ("1", "true", "on", "yes"):
        return True
    if raw in ("0", "false", "off", "no"):
        return False
    raise TaskLifecycleError(f"auto_resolve_on_last_task 只能是 true / false: {value!r}")


def auto_resolve_on_last_task_of(row: sqlite3.Row) -> bool:
    """读侧兜底：缺列 / 非法存量值 ⇒ ``True``（默认 ON）。"""
    keys = row.keys() if hasattr(row, "keys") else ()
    if SETTING_AUTO_RESOLVE_ON_LAST_TASK not in keys:
        return DEFAULT_AUTO_RESOLVE_ON_LAST_TASK
    try:
        return bool(int(row[SETTING_AUTO_RESOLVE_ON_LAST_TASK]))
    except (TypeError, ValueError):
        return DEFAULT_AUTO_RESOLVE_ON_LAST_TASK


def project_auto_resolves(conn: sqlite3.Connection, project_id: str) -> bool:
    """读项目开关（行不存在 / 缺列 ⇒ 默认 ON，不抛）。"""
    try:
        row = conn.execute(
            "SELECT * FROM projects WHERE id = ?", (str(project_id),)
        ).fetchone()
    except sqlite3.Error:
        return DEFAULT_AUTO_RESOLVE_ON_LAST_TASK
    if row is None:
        return DEFAULT_AUTO_RESOLVE_ON_LAST_TASK
    return auto_resolve_on_last_task_of(row)


def issue_accepts_appended_task(status: object) -> bool:
    """非终态（= 允许追加 Task）的 Issue 状态判据。

    只拒 ``done`` / ``closed`` / ``archived``；``resolved`` 与 ``pending review``
    一类的状态允许追加（``resolved`` 追加时同事务自动 reopen 到 ``in_progress``）。
    """
    return str(status or "").strip().lower() not in ISSUE_APPEND_TERMINAL_STATUSES
