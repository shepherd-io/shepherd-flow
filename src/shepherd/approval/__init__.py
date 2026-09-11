"""审批模块 · Approval package — 引擎 + 适配器 + 守卫.

阶段一 · Phase 1: ApprovalEngine（状态机/持久化/等待）+ FeishuApprovalAdapter（前端/回调翻译）
阶段二 · Phase 2: @approval_guard（装饰器/异步上下文管理器，P0/P1 审批等待 / P2 仅审计）

Design: docs/design/approval.md
Design: docs/security/self-guard.md
"""

from .engine import ApprovalEngine, ApprovalRequest
from .adapters import ApprovalAdapter, ApprovalCallback, FeishuApprovalAdapter
from .guard import ApprovalDenied, approval_guard, configure

__all__ = [
    "ApprovalEngine",
    "ApprovalRequest",
    "ApprovalAdapter",
    "ApprovalCallback",
    "FeishuApprovalAdapter",
    "approval_guard",
    "ApprovalDenied",
    "configure",
]
