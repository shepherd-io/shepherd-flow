"""Shepherd Security — approval engine, audit logging, and SelfGuard.

M6: Security Approval + Audit Logging (v2.2)
SelfGuard: 自我操作拦截 (docs/security/self-guard.md)

Design: docs/security/self-guard.md
"""

from .approval import ApprovalEngine, RiskLevel, ApprovalMode
from .audit import AuditLogger
from .roles import (
    ROLE_PLATFORM_ADMIN,
    ROLE_SKILL_ADMIN,
    ROLE_STANDARD,
    can_publish_skills,
    current_profile_id,
    get_profile_role,
    is_admin_role,
    list_admin_profile_ids,
)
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
    "ROLE_PLATFORM_ADMIN", "ROLE_SKILL_ADMIN", "ROLE_STANDARD",
    "can_publish_skills", "current_profile_id", "get_profile_role",
    "is_admin_role", "list_admin_profile_ids",
    "FlowMode", "GuardResult", "SelfIdentity",
    "audit_block", "check_command", "check_path", "determine_flow_mode",
    "format_block_message", "get_flow_mode", "list_events",
    "request_code_modify_approval", "reset_flow_mode", "set_approval_deps",
    "set_flow_mode", "set_session",
]
