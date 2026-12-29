"""生命周期动作词表 · The lifecycle action vocabulary.

「哪种状态允许哪个动作」是**一份数据**：写接口按它校验 actionKey，读接口按它
给出 ``available_actions``。两处共用同一张表，读面才不会承诺一个写不进去的动作。

动作只描述迁移本身；「这个人能不能做」由生命周期服务在写入时判，不在这里。
**0.4.0（054）**：加入 Issue 级门禁的两个动作 ``review`` / ``qa`` 与两个状态
``reviewed`` / ``accepted``（设计 §2.2 / §3.2.1）。词表是**状态级**的：

- ``resolved`` 同时挂 ``review`` 与 ``qa``：``qa`` 能不能判要读门禁策略
  （Review 生效时必须先 pass Review 才有资格判 QA）——那是写路径的判定，
  读面不预判（设计 §六：``available_actions`` 不含授权结论）。
- ``reviewed`` / ``accepted`` 只有门禁生效时才可达；状态级清单照给，
  与 ``resolved`` 并列不冲突。
"""

from __future__ import annotations

from typing import Any

ACTION_START = "start"
ACTION_RESOLVE = "resolve"
ACTION_CONFIRM = "confirm"
ACTION_REOPEN = "reopen"
#: 0.4.0 · Issue 级 Review / QA 门禁判定动作（``POST .../transitions/review|qa``）。
ACTION_REVIEW = "review"
ACTION_QA = "qa"

STATUS_OPEN = "open"
#: 0.8.2 · #540：有主未开工（Issue 下有已指派任务、无 in_progress 任务）。
STATUS_ASSIGNED = "assigned"
STATUS_IN_PROGRESS = "in_progress"
#: 0.5.4 · #406：打回待返工（Review / QA rework、完成确认打回、append_task 自动重开）。
STATUS_REOPEN = "reopen"
STATUS_RESOLVED = "resolved"
#: 0.4.0 · Review 门禁通过（等待 QA 门禁 / 完成确认）。
STATUS_REVIEWED = "reviewed"
#: 0.4.0 · QA 门禁通过（等待完成确认）。
STATUS_ACCEPTED = "accepted"
STATUS_DONE = "done"

ALL_ACTIONS: tuple[str, ...] = (
    ACTION_START,
    ACTION_RESOLVE,
    ACTION_CONFIRM,
    ACTION_REOPEN,
    ACTION_REVIEW,
    ACTION_QA,
)

#: 状态 → 允许的动作（顺序即展示顺序）。
_TRANSITIONS: dict[str, tuple[dict[str, Any], ...]] = {
    STATUS_OPEN: (
        {
            "action": ACTION_START,
            "to_status": STATUS_IN_PROGRESS,
            "requires_reason": False,
            "requires_evidence": False,
        },
        # 0.5.4 · #406：``open`` 直接收口（direct resolve）—— 完成守卫照旧
        # （Task 全完成 + 必需联调 Gate pass），不因为是 open 就少问一句。
        {
            "action": ACTION_RESOLVE,
            "to_status": STATUS_RESOLVED,
            "requires_reason": False,
            "requires_evidence": False,
        },
    ),
    STATUS_REOPEN: (
        {
            "action": ACTION_START,
            "to_status": STATUS_IN_PROGRESS,
            "requires_reason": False,
            "requires_evidence": False,
        },
        {
            "action": ACTION_RESOLVE,
            "to_status": STATUS_RESOLVED,
            "requires_reason": False,
            "requires_evidence": False,
        },
    ),
    # 0.8.2 · #540：``assigned`` 与 ``open`` 对称（start / resolve 两条边，
    # 默认策略里是 start_assigned / resolve_assigned）—— 有主只是「谁来做」已定。
    STATUS_ASSIGNED: (
        {
            "action": ACTION_START,
            "to_status": STATUS_IN_PROGRESS,
            "requires_reason": False,
            "requires_evidence": False,
        },
        {
            "action": ACTION_RESOLVE,
            "to_status": STATUS_RESOLVED,
            "requires_reason": False,
            "requires_evidence": False,
        },
    ),
    STATUS_IN_PROGRESS: (
        {
            "action": ACTION_RESOLVE,
            "to_status": STATUS_RESOLVED,
            "requires_reason": False,
            "requires_evidence": False,
        },
    ),
    STATUS_RESOLVED: (
        {
            "action": ACTION_REVIEW,
            "to_status": STATUS_REVIEWED,
            "requires_reason": False,
            "requires_evidence": False,
        },
        {
            "action": ACTION_QA,
            "to_status": STATUS_ACCEPTED,
            "requires_reason": False,
            "requires_evidence": False,
        },
        {
            "action": ACTION_CONFIRM,
            "to_status": STATUS_DONE,
            "requires_reason": False,
            "requires_evidence": False,
        },
        {
            "action": ACTION_REOPEN,
            "to_status": STATUS_REOPEN,
            "requires_reason": True,
            "requires_evidence": False,
        },
    ),
    STATUS_REVIEWED: (
        {
            "action": ACTION_QA,
            "to_status": STATUS_ACCEPTED,
            "requires_reason": False,
            "requires_evidence": False,
        },
        {
            "action": ACTION_CONFIRM,
            "to_status": STATUS_DONE,
            "requires_reason": False,
            "requires_evidence": False,
        },
        {
            "action": ACTION_REOPEN,
            "to_status": STATUS_REOPEN,
            "requires_reason": True,
            "requires_evidence": False,
        },
    ),
    STATUS_ACCEPTED: (
        {
            "action": ACTION_CONFIRM,
            "to_status": STATUS_DONE,
            "requires_reason": False,
            "requires_evidence": False,
        },
        {
            "action": ACTION_REOPEN,
            "to_status": STATUS_REOPEN,
            "requires_reason": True,
            "requires_evidence": False,
        },
    ),
}


def actions_for_status(status: str) -> list[dict[str, Any]]:
    """该状态允许的动作（副本：调用方改不坏词表）。"""
    return [dict(item) for item in _TRANSITIONS.get(str(status or "").strip().lower(), ())]


def is_known_action(action: str) -> bool:
    """是否是词表里登记过的可执行动作名。"""
    return str(action or "").strip().lower() in ALL_ACTIONS
