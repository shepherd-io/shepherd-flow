"""write_signal tool — 向共享层写入信号供其他 Agent 感知。

API: MemoryBackend.write_signal(ContextSignal) → memory_id
source_profile 由后端根据信号结构自动设置。
"""

from __future__ import annotations

from .tool_policy import CLASS_REPORT, RISK_SAFE_WRITE, declare

import json
from typing import Any, Optional

_backend: Any = None
_source_profile: str = ""


def set_backend(backend: Any, source_profile: str = "") -> None:
    """注入 MemoryBackend 和当前 Agent profile。

    在 Gateway 初始化时调用。
    """
    global _backend, _source_profile
    _backend = backend
    _source_profile = source_profile


async def _handler(
    signal_type: str,
    summary: str,
    target_agent: str = "",
    payload: Optional[dict] = None,
) -> str:
    """写共享信号到 memories 表，返回 memory_id。"""
    if _backend is None:
        return "Error: write_signal backend not initialized — 工具未正确接入共享层"

    from shepherd.memory.signal_store import ContextSignal

    signal = ContextSignal(
        type=signal_type,
        source_profile=_source_profile,
        summary=summary,
        target_profile=target_agent if target_agent else None,
        payload=json.dumps(payload, ensure_ascii=False) if payload else None,
    )

    try:
        memory_id = await _backend.write_signal(signal)

        # 如果是 shared_memory 类型，同步写入 shared_memories 表（v1.2 游标感知）
        if signal_type == "shared_memory":
            _sync_to_shared_memories(
                scope=f"agent:{target_agent}" if target_agent else "team",
                predicate=signal_type,
                object=summary,
                source_agent=_source_profile,
            )

        return f"✅ 信号已写入共享层 (id={memory_id}, type={signal_type})"
    except Exception as exc:
        return f"Error writing signal: {exc}"


def _sync_to_shared_memories(
    scope: str,
    predicate: str,
    object: str,
    source_agent: str,
) -> None:
    """将 shared_memory 信号同步写入 shared_memories 表，供 inject_shared_signals 游标查询。"""
    try:
        from shepherd.memory.shared import SharedMemoryManager
        db_path = os.path.expanduser("~/.shepherd/data/memory.db")
        mgr = SharedMemoryManager(db_path)
        mgr.write(
            scope=scope,
            predicate=predicate,
            object=object,
            source_agent=source_agent,
        )
    except Exception:
        # 同步失败不阻塞主流程——旧路径仍然有效
        pass


write_signal: dict[str, Any] = {
    "name": "write_signal",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 单动作 · 向共享层写**信号**（信息流，不是动作流）⇒ 汇总回合的「汇报」正是它。
    "policy": declare(
        tool="write_signal",
        sole={"risk": RISK_SAFE_WRITE, "summary_turn": True, "class": CLASS_REPORT},
    ),
    "description": (
        "向共享层写入一条信号，供其他 Agent 通过共享感知发现。用于 Agent 间协作。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "signal_type": {
                "type": "string",
                "enum": ["shared_memory", "process_step", "new_skill", "deliverable", "knock"],
                "description": "信号类型：shared_memory=共享记忆, process_step=流程步骤, new_skill=新技能, deliverable=交付物, knock=敲门信号",
            },
            "summary": {
                "type": "string",
                "description": "信号摘要，一句话描述信号内容",
            },
            "target_agent": {
                "type": "string",
                "description": "目标 Agent 的 profile_id，留空则广播给所有 Agent",
            },
            "payload": {
                "type": "object",
                "description": "附加数据（可选），如文件路径、关键参数等",
            },
        },
        "required": ["signal_type", "summary"],
    },
    "handler": _handler,
}
