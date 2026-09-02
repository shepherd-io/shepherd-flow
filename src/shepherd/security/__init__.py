"""Shepherd Security — approval engine, audit logging, and SelfGuard.

M6: Security Approval + Audit Logging (v2.2)
SelfGuard: 自我操作拦截 (design-self-guard-v1.0)
"""

from .approval import ApprovalEngine, RiskLevel, ApprovalMode
from .audit import AuditLogger
from .self_guard import (
    FlowMode,
    GuardResult,
    SelfIdentity,
    audit_block,
    check_command,
    check_path,
    determine_flow_mode,
    format_block_message,
    get_flow_mode,
    list_events,
    request_code_modify_approval,
    reset_flow_mode,
    set_approval_deps,
    set_flow_mode,
    set_session,
)

__all__ = [
    "ApprovalEngine", "RiskLevel", "ApprovalMode", "AuditLogger",
    "FlowMode", "GuardResult", "SelfIdentity",
    "audit_block", "check_command", "check_path", "determine_flow_mode",
    "format_block_message", "get_flow_mode", "list_events",
    "request_code_modify_approval", "reset_flow_mode", "set_approval_deps",
    "set_flow_mode", "set_session",
]
