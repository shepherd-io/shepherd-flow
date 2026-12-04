"""
memory — 保存持久记忆 · Persistent memory tool

Used by Review Agent (not exposed to the main agent). Supports
add / update / remove actions with MemoryBackend persistence.

Target: 'user' (preferences, corrections) or 'memory' (environment facts).

Design: docs/design/review-agent.md
"""

from __future__ import annotations

from .tool_policy import CLASS_EXECUTE, RISK_SAFE_WRITE, declare

from typing import Any, Callable, Optional

from ..memory_backend import MemoryBackend, MemoryRecord


def _build_handler(
    backend_getter: Callable[[], Optional[MemoryBackend]],
):
    """Return an async handler that uses the provided backend."""

    async def _handler(
        action: str,
        target: str,
        entry: str,
        old_text: str = "",
    ) -> str:
        """Save a durable memory.

        Args:
            action: add | update | remove
            target: user (preferences) | memory (environment facts)
            entry: Memory content
            old_text: For update/remove — substring identifying the old entry
        """
        backend = backend_getter()
        if backend is None:
            return "[memory] 后端不可用 · Backend unavailable"

        action = (action or "").strip().lower()
        target = (target or "").strip().lower()
        entry = (entry or "").strip()

        if not entry:
            return "[memory] entry 不能为空 · entry is required"

        if target not in ("user", "memory"):
            return f"[memory] target 无效: '{target}' · Must be 'user' or 'memory'"

        if action == "add":
            record = MemoryRecord(
                scope="user",
                user_id="review_agent",
                agent_profile="review",
                category="preference" if target == "user" else "fact",
                predicate=target,
                object=entry[:500],
                confidence=0.85,
                source="review_agent",
            )
            rid = await backend.store(record)
            return f"[memory] ✅ 已保存 · Stored (id={rid}): {entry[:100]}"

        elif action == "update":
            if not old_text:
                return "[memory] update 需要 old_text · old_text required for update"
            # Search for existing entry
            results = await backend.search(old_text, limit=10)
            if not results:
                return f"[memory] ⚠️ 未找到匹配项 · No match for: {old_text[:80]}"
            # Update the first match
            target_record = results[0]
            target_record.object = entry[:500]
            await backend.store(target_record)
            return f"[memory] ✅ 已更新 · Updated: {entry[:100]}"

        elif action == "remove":
            if not old_text:
                return "[memory] remove 需要 old_text · old_text required for remove"
            results = await backend.search(old_text, limit=10)
            if not results:
                return f"[memory] ⚠️ 未找到匹配项 · No match for: {old_text[:80]}"
            for r in results:
                await backend.archive(r.id)
            return f"[memory] ✅ 已归档 {len(results)} 条 · Archived {len(results)} entries"

        else:
            return f"[memory] ❌ 无效 action: '{action}' · Must be add/update/remove"

    return _handler


MEMORY_TOOL_DEF_TEMPLATE: dict[str, Any] = {
    "name": "memory",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 单动作 · 落记忆（复盘式实例的注册表里有它）：汇总回合**不给**。
    "policy": declare(
        tool="memory",
        actions={
            "add": {
                "risk": RISK_SAFE_WRITE,
                "summary_turn": False,
                "class": CLASS_EXECUTE,
                "hint": "write-memory",
            },
            "update": {
                "risk": RISK_SAFE_WRITE,
                "summary_turn": False,
                "class": CLASS_EXECUTE,
                "hint": "write-memory",
            },
            "remove": {
                "risk": RISK_SAFE_WRITE,
                "summary_turn": False,
                "class": CLASS_EXECUTE,
                "hint": "write-memory",
            },
        },
        # 🔴 条件工具：本工具只挂**审查**注册表（``gateway/review_agent.py`` 直挂），
        #    主 Agent 的基座注册表里**没有**它 —— 那是设计，不是漂移
        #    （docs/design/memory-write-channel.md §二）。而 ``gateway/run_feishu.py``
        #    会 import ``review_agent`` ⇒ 本模块的 ``declare()`` 在**每个网关进程**都
        #    执行，故必须标 conditional：否则守卫在装配基座注册表时把它报成
        #    「声明存在，但注册表里没有这个工具」（无去重，3 天实测 20 次噪声）。
        conditional=True,
    ),
    "description": (
        "保存持久记忆。主动判断，不要等被要求。\n\n"
        "WHEN TO SAVE:\n"
        "- 用户纠正了你\n"
        "- 用户分享了偏好/习惯/个人信息\n"
        "- 你发现了环境事实（OS、工具、路径）\n"
        "- 你学到了新的工作流或API用法\n"
        "- 用户说'记住'\n\n"
        "PRIORITY: 用户纠正 > 偏好 > 环境事实 > 流程知识\n\n"
        "ACTION: add(新增), update(更新已有), remove(删除)"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["add", "update", "remove"],
                "description": "操作类型 · Action type",
            },
            "target": {
                "type": "string",
                "enum": ["user", "memory"],
                "description": "记忆目标 · user=用户偏好, memory=环境事实",
            },
            "entry": {
                "type": "string",
                "description": "记忆内容 · Memory content",
            },
            "old_text": {
                "type": "string",
                "description": (
                    "update/remove 时定位旧条目的子串 · "
                    "Substring to identify old entry for update/remove"
                ),
            },
        },
        "required": ["action", "target", "entry"],
    },
}


def create_memory_tool(
    backend_getter: Callable[[], Optional[MemoryBackend]],
) -> dict[str, Any]:
    """Create a memory tool definition bound to *backend_getter*.

    Args:
        backend_getter: A callable that returns the current MemoryBackend
            (or None if unavailable).
    """
    tool = dict(MEMORY_TOOL_DEF_TEMPLATE)
    tool["handler"] = _build_handler(backend_getter)
    return tool
