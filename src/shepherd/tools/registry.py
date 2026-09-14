"""Tool registry — register tools, get Anthropic-format schemas, execute by name.

Supports optional ApprovalEngine hook (Observer pattern) — injected via
``set_approval_engine()``. When set, tool execution is gated by approval checks.
Without it, behavior is unchanged from the original registry.

Design: docs/design/tool-system.md
"""

from __future__ import annotations

import difflib
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Optional

# How close a requested name must be to a registered one before we suggest it.
# 0.5 is deliberately loose: a typo like ``cron_tool`` → ``cron`` should be
# caught, while unrelated names stay silent (no misleading suggestions).
_CLOSE_MATCH_CUTOFF = 0.5
_CLOSE_MATCH_LIMIT = 3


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

    def unknown_tool_message(self, name: str) -> str:
        """Build the model-facing reply for a **not registered** tool name.

        模型幻觉出工具名时框架**不抛异常、不死**：把「这个工具不存在」+
        「可用工具清单」+「行为指引」还给模型，让它在同一轮自我纠正。
        Never raises — the framework must survive model hallucination.

        Args:
            name: The (unregistered) tool name the model asked for.

        Returns:
            A multi-line error string naming *name*, listing every registered
            tool, optionally suggesting close matches, and telling the model
            not to guess names.
        """
        available = sorted(self._tools)

        lines = [f"Error: tool '{name}' is not registered."]
        if available:
            lines.append(
                f"Available tools ({len(available)}): " + ", ".join(available)
            )
        else:
            lines.append("No tools are registered in this session.")

        close = difflib.get_close_matches(
            name, available, n=_CLOSE_MATCH_LIMIT, cutoff=_CLOSE_MATCH_CUTOFF
        )
        if close:
            lines.append("Did you mean: " + ", ".join(f"'{c}'" for c in close) + "?")

        lines.append(
            f"Do not guess tool names and do not retry '{name}'. Call one of the "
            "available tools listed above — or, if none of them can do this, tell "
            "the user you cannot complete it with the tools you have."
        )
        return "\n".join(lines)

    async def execute(self, name: str, params: dict[str, Any]) -> str:
        """Run a tool's handler and return its result string.

        If an ApprovalEngine is set, the tool call is gated by security approval.
        Audit events are recorded if an AuditLogger is available.

        An **unregistered** *name* is not an error the framework should die on
        (the name comes from the model, not from code): the call records an
        audit trail entry and returns a message naming the tool plus the list
        of registered tools, so the model can self-correct in the same turn.

        Args:
            name: The requested tool name (may be unregistered).
            params: Keyword arguments forwarded to the handler.

        Returns:
            The string result from the tool's handler, an approval rejection
            message, or a "not registered" message listing the available tools.

        Raises:
            Nothing. Handler failures and unknown tool names are both reported
            as strings; this method never raises.
        """
        if name not in self._tools:
            message = self.unknown_tool_message(name)
            print(
                f"[tool] ⚠️ unknown tool '{name}' — returning guidance, "
                "not failing the framework",
                file=sys.stderr,
                flush=True,
            )
            # 留痕：模型幻觉出的工具名也进审计（risk_level="unknown"，
            # approved=False —— 它从未被批准执行，因为根本没有可执行体）。
            if self._audit_logger:
                self._audit_logger.log_tool_call(
                    session_id=self._session_id,
                    tool_name=name,
                    params=params,
                    risk_level="unknown",
                    approved=False,
                    approved_by="not_registered",
                    duration_ms=0.0,
                    result_preview=message[:500],
                    error_msg=f"tool '{name}' not registered",
                )
            self._tool_call_records.append(ToolCallRecord(
                tool_name=name,
                success=False,
                error=f"tool '{name}' not registered",
                result=message,
                input=params,
            ))
            return message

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
            import traceback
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
