"""生命周期动作词表 · The lifecycle action vocabulary.

「哪种状态允许哪个动作」是**一份数据**：写接口按它校验 actionKey，读接口按它
给出 ``available_actions``。两处共用同一张表，读面才不会承诺一个写不进去的动作。

动作只描述迁移本身；「这个人能不能做」由生命周期服务在写入时判，不在这里。
"""

from __future__ import annotations

from typing import Any

ACTION_START = "start"
ACTION_RESOLVE = "resolve"
ACTION_CONFIRM = "confirm"
ACTION_REOPEN = "reopen"

STATUS_OPEN = "open"
STATUS_IN_PROGRESS = "in_progress"
STATUS_RESOLVED = "resolved"
STATUS_DONE = "done"

ALL_ACTIONS: tuple[str, ...] = (ACTION_START, ACTION_RESOLVE, ACTION_CONFIRM, ACTION_REOPEN)

#: 状态 → 允许的动作（顺序即展示顺序）。
_TRANSITIONS: dict[str, tuple[dict[str, Any], ...]] = {
    STATUS_OPEN: (
        {
            "action": ACTION_START,
            "to_status": STATUS_IN_PROGRESS,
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
            "action": ACTION_CONFIRM,
            "to_status": STATUS_DONE,
            "requires_reason": False,
            "requires_evidence": False,
        },
        {
            "action": ACTION_REOPEN,
            "to_status": STATUS_IN_PROGRESS,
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
