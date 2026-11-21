"""Gateway — multi-platform message ingress and egress.

Modules:
    platform        — PlatformAdapter ABC + shared dataclasses
    feishu_adapter  — Feishu (Lark) platform adapter
    cli_adapter     — CLI (terminal) platform adapter
    core            — GatewayCore 6-step pipeline + SessionManager + ContextAssembler
    router          — AgentRouter (shared/standalone dual mode)
    delivery        — DeliveryEngine (retry + segmentation)
    markdown_compat — MarkdownCompat (table detection + post-format conversion)
    flow_enforcer   — FlowEnforcer keyword scanner + rule engine
    flow_manifest   — FlowManifest tool call requirements for hallucination guard
    post_loop_guard — PostLoopGuard response interceptor + audit trail validation

Design: docs/design/gateway.md
"""

from shepherd.gateway.adapter_base import (
    PlatformAdapter,
    InboundMessage,
    PlatformUser,
    SendResult,
)
from shepherd.gateway.feishu_adapter import FeishuAdapter
from shepherd.gateway.cli_adapter import CLIAdapter
from shepherd.gateway.markdown_compat import MarkdownCompat
from shepherd.gateway.delivery import (
    DeliveryEngine,
    KIND_FRAMEWORK_EVENT,
    KIND_TOOL_PROGRESS,
    KIND_RESPONSE,
    MSG_KINDS,
    detect_markdown,
    resolve_msg_type,
)
from shepherd.gateway.router import AgentRouter
from shepherd.gateway.status import (
    StatusReporter,
    CLIStatusReporter,
    FeishuStatusReporter,
    FluteStatusReporter,
    JournaldStatusReporter,
    NullStatusReporter,
    LocaleManager,
    get_reporter,
    current_turn_origin,
    note_turn_origin,
    route_tool_lines_to,
)
from shepherd.gateway.core import (
    GatewayCore,
    SessionManager,
    ContextAssembler,
    create_gateway,
)
from shepherd.gateway.flow_enforcer import (
    FlowEnforcer,
    FlowRule,
    FlowMatch,
    Action,
    build_flow_instruction,
)
from shepherd.gateway.flow_manifest import (
    FlowManifest,
    ToolCallRequirement,
    build_manifest_from_flow,
)
from shepherd.gateway.post_loop_guard import (
    PostLoopGuard,
    GuardDecision,
    GuardResult,
    GuardViolation,
    ViolationSeverity,
    Reference,
    ReferenceResolver,
    RefState,
    RefVerdict,
    extract_references,
    verify_references,
)

__all__ = [
    "PlatformAdapter",
    "InboundMessage",
    "PlatformUser",
    "SendResult",
    "FeishuAdapter",
    "CLIAdapter",
    "MarkdownCompat",
    "DeliveryEngine",
    "KIND_FRAMEWORK_EVENT",
    "KIND_TOOL_PROGRESS",
    "KIND_RESPONSE",
    "MSG_KINDS",
    "detect_markdown",
    "resolve_msg_type",
    "AgentRouter",
    "GatewayCore",
    "SessionManager",
    "ContextAssembler",
    "create_gateway",
    "StatusReporter",
    "CLIStatusReporter",
    "FeishuStatusReporter",
    "FluteStatusReporter",
    "JournaldStatusReporter",
    "NullStatusReporter",
    "LocaleManager",
    "get_reporter",
    "current_turn_origin",
    "note_turn_origin",
    "route_tool_lines_to",
    "FlowEnforcer",
    "FlowRule",
    "FlowMatch",
    "Action",
    "build_flow_instruction",
    "FlowManifest",
    "ToolCallRequirement",
    "build_manifest_from_flow",
    "PostLoopGuard",
    "GuardDecision",
    "GuardResult",
    "GuardViolation",
    "ViolationSeverity",
    "Reference",
    "ReferenceResolver",
    "RefState",
    "RefVerdict",
    "extract_references",
    "verify_references",
]
