"""
共享记忆层 API — ContextSignal 模型 + MemoryBackend 扩展方法。

本模块是 Phase 6 M2 的交付物。定义了跨 Agent 共享感知信号的数据模型，
以及 MemoryBackend 上的三个新增方法：write_signal / query_signals / mark_perceived。

与现有接口的关系：
- 不改变 MemoryBackend 的 store/retrieve/search 接口
- 新增方法是扩展，写入 memories 表时使用 layer='shared' 与普通记忆区分
- 所有信号读写走 memories 表（phase 6 新增列），context_signals 表留作备用
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional


@dataclass
class ContextSignal:
    """跨 Agent 共享感知信号。

    对应 memories 表中 layer='shared' 的记录，
    通过 target_agent 控制广播/单播，perceived_by 追踪已感知者。
    """

    type: str                      # 信号类型（e.g. 'task_complete', 'memory_created', 'alert'）
    source_profile: str            # 发送方 Agent Profile ID
    summary: str                   # 信号摘要（写入 memories.object）
    target_profile: Optional[str] = None  # 目标 Agent（NULL = 广播）
    payload: Optional[str] = None         # JSON 附加数据
    perceived_by: str = "[]"              # JSON 数组，已感知的 Agent 列表
    id: Optional[int] = None
    created_at: str = ""

    def to_memory_payload(self) -> str:
        """将 summary + payload 编码为 memories.object 字段值。

        payload 非空时打包成 {"s": summary, "p": payload}，否则直接返回 summary。
        """
        if self.payload:
            return json.dumps({"s": self.summary, "p": self.payload}, ensure_ascii=False)
        return self.summary

    @staticmethod
    def from_memory_row(row: dict) -> "ContextSignal":
        """从 memories 表行还原 ContextSignal。

        object 字段中的 JSON 包裹会被自动解包：
        - 纯文本 → summary = object, payload = None
        - {"s": ..., "p": ...} → summary, payload 分别赋值
        """
        raw_obj = row.get("object", "")
        payload: Optional[str] = None
        summary: str = raw_obj
        try:
            parsed = json.loads(raw_obj)
            if isinstance(parsed, dict) and "s" in parsed:
                summary = parsed.get("s", raw_obj)
                payload = parsed.get("p")
        except (json.JSONDecodeError, TypeError):
            summary = raw_obj

        return ContextSignal(
            id=row.get("id"),
            type=row.get("signal_type", "") or "",
            source_profile=row.get("agent_profile", "") or "",
            target_profile=row.get("target_agent"),
            summary=summary,
            payload=payload,
            perceived_by=row.get("perceived_by", "[]") or "[]",
            created_at=row.get("created_at", "") or "",
        )


# ═══════════════════════════════════════════════
# MemoryBackend 扩展接口说明
# ═══════════════════════════════════════════════
#
# 以下三个抽象方法已添加到 MemoryBackend（见 memory_backend.py）：
#
#   async def write_signal(self, signal: ContextSignal) -> str
#       → 写入共享信号，返回 memory_id (str)
#
#   async def query_signals(self, since: str, profile: str,
#                            limit: int = 50) -> list[ContextSignal]
#       → 查询未感知信号
#
#   async def mark_perceived(self, memory_id: str, profile: str) -> None
#       → 标记已感知
#
# ImprintBackend 中提供完整 SQLite 实现。
