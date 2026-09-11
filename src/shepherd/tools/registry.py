"""Tool registry — register tools, get Anthropic-format schemas, execute by name.

Supports optional ApprovalEngine hook (Observer pattern) — injected via
``set_approval_engine()``. When set, tool execution is gated by approval checks.
Without it, behavior is unchanged from the original registry.

Design: docs/design/tool-system.md
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class ToolCallRecord:
    """一次工具调用的审计记录 · Audit record for one tool call.

    Used by PostLoopGuard to cross-validate the LLM response against the
    flow manifest's required tool calls.
    """
    tool_name: str
    success: bool
    error: str = ""
    result: Any = None
    input: dict[str, Any] = field(default_factory=dict)


class ToolRegistry:
    """Holds a set of named tools and provides Anthropic-format tool schemas.

    Each tool is a dict with keys: ``name``, ``description``, ``input_schema``,
    and ``handler`` (an async callable).

    Optional approval integration: call ``set_approval_engine()`` to gate tool
    execution behind security approval checks.
    """

    def __init__(self) -> None:
        self._tools: dict[str, dict[str, Any]] = {}
        self._approval_engine: Any = None   # ApprovalEngine instance
        self._audit_logger: Any = None      # AuditLogger instance
        self._session_id: str = ""
        self._tool_call_records: list[ToolCallRecord] = []

    def get_tool_call_records(self) -> list[ToolCallRecord]:
        """Return the accumulated tool call audit trail for this loop."""
        return self._tool_call_records

    def register(self, tool: dict[str, Any]) -> None:
        """Register a tool definition.

        Args:
            tool: A dict with ``name``, ``description``, ``input_schema``, and
                ``handler``.
        """
        name: str = tool["name"]
        self._tools[name] = tool

    def set_approval_engine(self, engine: Any, *, audit_logger: Any = None) -> None:
        """Inject an ApprovalEngine for security gating.

        Args:
            engine: An ApprovalEngine instance (from shepherd.security).
            audit_logger: Optional AuditLogger for recording decisions.
        """
        self._approval_engine = engine
        self._audit_logger = audit_logger

    def set_audit_logger(self, logger: Any) -> None:
        """Inject an AuditLogger for tool-call auditing.

        Independent of the approval engine: audit logging is enabled while
        approval gating stays untouched (approval engine remains None).
        """
        self._audit_logger = logger

    def set_session_id(self, session_id: str) -> None:
        """Set the current session ID for audit correlation."""
        self._session_id = session_id

    def get_schemas(self) -> list[dict[str, Any]]:
        """Return tool schemas in the format expected by the Anthropic Messages API.

        Each schema dict has keys ``name``, ``description``, and ``input_schema``.
        """
        return [
            {
                "name": t["name"],
                "description": t["description"],
                "input_schema": t["input_schema"],
            }
            for t in self._tools.values()
        ]

    async def execute(self, name: str, params: dict[str, Any]) -> str:
        """Run a tool's handler and return its result string.

        If an ApprovalEngine is set, the tool call is gated by security approval.
        Audit events are recorded if an AuditLogger is available.

        Args:
            name: The tool name (must be registered).
            params: Keyword arguments forwarded to the handler.

        Returns:
            The string result from the tool's handler, or an approval rejection
            message.

        Raises:
            KeyError: If *name* is not registered.
        """
        tool = self._tools[name]
        handler = tool["handler"]

        # Security approval check
        if self._approval_engine is not None:
            approved = await self._approval_engine.check(
                name, params, session_id=self._session_id
            )
            if not approved:
                msg = f"[Security] Tool '{name}' rejected by approval engine."
                if self._audit_logger:
                    self._audit_logger.log_tool_call(
                        session_id=self._session_id,
                        tool_name=name,
                        params=params,
                        risk_level="unknown",
                        approved=False,
                        approved_by="approval_engine",
                        result_preview=msg,
                    )
                return msg

        # Execute the tool
        start = time.time()
        error_msg = ""
        try:
            result = await handler(**params)
        except Exception as exc:
            result = f"Error executing tool '{name}': {exc}"
            error_msg = str(exc)[:500]
            import traceback, sys
            print(
                f"[tool] ❌ Error in '{name}': {exc}",
                file=sys.stderr, flush=True,
            )
            traceback.print_exc(file=sys.stderr)

        duration_ms = (time.time() - start) * 1000

        # Audit logging
        if self._audit_logger:
            risk = "unknown"
            approved_by = "no_engine"
            if self._approval_engine:
                risk = self._approval_engine._classify_tool(name, params).value
                approved_by = "auto" if risk == "read_only" else "approved"

            self._audit_logger.log_tool_call(
                session_id=self._session_id,
                tool_name=name,
                params=params,
                risk_level=risk,
                approved=True,
                approved_by=approved_by,
                duration_ms=duration_ms,
                result_preview=result[:500] if result else "",
                error_msg=error_msg,
            )

        # Accumulate tool call audit trail for PostLoopGuard
        self._tool_call_records.append(ToolCallRecord(
            tool_name=name,
            success=not error_msg,
            error=error_msg,
            result=result,
            input=params,
        ))

        return result
