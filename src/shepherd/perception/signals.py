"""Phase 6 M3 — 共享感知信号数据类。

定义四种跨 Agent 信号类型，均继承自 PerceptionSignal 基类，
运行时由 PerceptionLens 设置 explicit_target / domain_matched 标志。

Design: docs/design/perception.md
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional


# ── 信号类型常量 ──────────────────────────────────────

SIGNAL_SHARED_MEMORY = "shared_memory"
SIGNAL_PROCESS_STEP  = "process_step"
SIGNAL_NEW_SKILL     = "new_skill"
SIGNAL_DELIVERABLE   = "deliverable"
SIGNAL_KNOCK         = "knock"          # Flow multi-agent knock signal

ALL_SIGNAL_TYPES = {SIGNAL_SHARED_MEMORY, SIGNAL_PROCESS_STEP, SIGNAL_NEW_SKILL, SIGNAL_DELIVERABLE, SIGNAL_KNOCK}


# ── 信号基类 ─────────────────────────────────────────

@dataclass
class PerceptionSignal:
    """所有感知信号的基类。

    Attributes:
        type: 信号类型常量
        source_agent: 发送方 Agent 的 profile_id
        created_at: 信号创建时间
        explicit_target: L1 过滤结果 — 信号的 target_agent == 本 Agent?
        domain_matched: L2 过滤结果 — 信号的领域 ∈ 本 Agent 能力领域?
    """

    type: str
    source_agent: str
    created_at: datetime

    # Runtime filter flags — set by PerceptionLens during filtering
    explicit_target: bool = False
    domain_matched: bool  = False

    def text_for_matching(self) -> str:
        """返回用于 L2 领域关键词匹配的文本。

        子类应重写此方法，返回最能代表该信号领域的文本。
        """
        return ""


# ── 共享记忆信号 ─────────────────────────────────────

@dataclass
class SharedMemorySignal(PerceptionSignal):
    """Agent A 写入共享记忆层后，Agent B 可感知的信号。

    Design: §3.1
    """

    memory_id: str      = ""
    predicate: str       = ""
    object: str          = ""
    target_agent: Optional[str] = None   # None = 广播
    confidence: float    = 1.0

    def __post_init__(self):
        if not self.type:
            self.type = SIGNAL_SHARED_MEMORY

    def text_for_matching(self) -> str:
        return f"{self.predicate} {self.object}"


# ── 流程步骤信号 ─────────────────────────────────────

@dataclass
class ProcessStepSignal(PerceptionSignal):
    """ProcessEngine 拆解需求后，匹配到某 Agent 的步骤信号。

    Design: §3.2
    """

    requirement_id: str       = ""
    step_number: int          = 0
    description: str          = ""
    assignee: str             = ""           # Agent profile_id
    previous_output: Optional[str] = None    # 上一步的输出
    checkpoint_required: bool = False

    def __post_init__(self):
        if not self.type:
            self.type = SIGNAL_PROCESS_STEP

    def text_for_matching(self) -> str:
        return self.description


# ── 新技能信号 ───────────────────────────────────────

@dataclass
class NewSkillSignal(PerceptionSignal):
    """Agent A 创建或导入新技能后发出的信号。

    Design: §3.3
    """

    skill_name: str          = ""
    description: str         = ""
    shepherd_category: str   = ""    # knowledge | capability | process | meta
    source_type: str         = ""    # generated | imported | adapted
    relevant_domains: list[str] = field(default_factory=list)

    def __post_init__(self):
        if not self.type:
            self.type = SIGNAL_NEW_SKILL

    def text_for_matching(self) -> str:
        return f"{self.skill_name} {self.description} {' '.join(self.relevant_domains)}"


# ── 交付物信号 ───────────────────────────────────────

@dataclass
class DeliverableSignal(PerceptionSignal):
    """Agent A 完成交付物，需要 Agent B 审查的信号。

    Design: §3.4
    """

    requirement_id: str    = ""
    step_number: int       = 0
    deliverable_type: str  = ""    # design_doc | code_diff | test_report
    url: str               = ""    # 飞书文档 / git commit
    delivered_by: str      = ""    # 交付方 profile_id
    review_by: str         = ""    # 审查方 profile_id
    delivered_at: datetime = field(default_factory=datetime.now)

    def __post_init__(self):
        if not self.type:
            self.type = SIGNAL_DELIVERABLE

    def text_for_matching(self) -> str:
        return f"{self.deliverable_type} {self.url}"


# ── 类型别名 ─────────────────────────────────────────

AnySignal = SharedMemorySignal | ProcessStepSignal | NewSkillSignal | DeliverableSignal
