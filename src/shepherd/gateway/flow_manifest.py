"""FlowManifest — 流程工具调用需求清单 · Tool Call Requirements Manifest.

Design: 防幻觉守卫 (Hallucination Guard) §二、2.2
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class ToolCallRequirement:
    """单个工具调用需求。

    Attributes:
        tool_name: 工具名（如 write_signal, kanban_create）
        step_id: 对应流程步骤号
        checkpoint: 检查点条件（如 "status: ok"），用于 R3 验证
    """
    tool_name: str
    step_id: int
    checkpoint: str = ""


@dataclass
class FlowManifest:
    """流程工具调用需求清单。

    Attributes:
        flow_name: 流程模板名（如 shared-memory-write-flow）
        required_tool_calls: 该流程要求调用的工具清单
    """
    flow_name: str
    required_tool_calls: list[ToolCallRequirement] = field(default_factory=list)


# ── Flow → 工具需求映射 · Flow → Tool Requirements Map ────────

_FLOW_TOOL_MAP: dict[str, list[ToolCallRequirement]] = {
    "shared-memory-write-flow": [
        ToolCallRequirement(
            tool_name="write_signal",
            step_id=3,
            checkpoint="status: ok",
        ),
    ],
    "shared-memory-read-flow": [
        # 从上下文中读取，无工具调用要求
    ],
    "memory-confirm-flow": [
        ToolCallRequirement(
            tool_name="write_signal",
            step_id=3,
            checkpoint="status: ok",
        ),
    ],
    "create-feishu-doc-flow": [
        ToolCallRequirement(
            tool_name="terminal",
            step_id=3,
            checkpoint="返回的文档 URL",
        ),
    ],
    "kanban-create-task-flow": [
        ToolCallRequirement(
            tool_name="terminal",
            step_id=3,
            checkpoint="kanban create 成功",
        ),
    ],
    "code-review-flow": [
        # 审查流程，无强制工具调用
    ],
    # ── Coding Flow · 编程管线 ──
    "coding-flow": [
        ToolCallRequirement(
            tool_name="write_file",
            step_id=1,
            checkpoint="CONTEXT.md 已写入",
        ),
        ToolCallRequirement(
            tool_name="todo",
            step_id=3,
            checkpoint="todo 列表非空",
        ),
    ],
    "prototype-flow": [
        ToolCallRequirement(
            tool_name="write_file",
            step_id=1,
            checkpoint="原型代码已写入 /tmp/shepherd-proto-*",
        ),
    ],
    "architecture-review-flow": [
        ToolCallRequirement(
            tool_name="write_file",
            step_id=3,
            checkpoint="巡检报告已写入 reviews/",
        ),
    ],
    "test-flow": [
        ToolCallRequirement(
            tool_name="write_file",
            step_id=4,
            checkpoint="测试报告已写入 reviews/",
        ),
    ],
    "bug-fix-flow": [
        ToolCallRequirement(
            tool_name="write_file",
            step_id=4,
            checkpoint="交接文档已写入 handoff/",
        ),
    ],
}


def build_manifest_from_flow(flow_name: str) -> Optional[FlowManifest]:
    """根据流程名构建 FlowManifest。

    Returns:
        FlowManifest 如果该流程有强制工具调用要求，None 如果无要求。
    """
    requirements = _FLOW_TOOL_MAP.get(flow_name)
    if requirements is None:
        # 未知流程 → 无清单（Guard 不拦截，避免误判）
        return None

    if not requirements:
        # 已知流程但无工具调用要求 → 无清单
        return None

    return FlowManifest(
        flow_name=flow_name,
        required_tool_calls=list(requirements),
    )
