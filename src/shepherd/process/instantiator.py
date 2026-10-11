"""Template Instantiator — Template → ProcessInstance with parameter filling.

Design: docs/design/flow-engine.md
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from .template import Parameter, ProcessStep, ProcessTemplate


# ── ProcessInstance ────────────────────────────────────

@dataclass
class ProcessInstance:
    """A concrete instance of a process template, ready for execution."""

    id: str                                           # Unique instance ID (pi_XXXXXXXX)
    template_name: str
    template_version: str
    params: dict[str, Any]                            # User-supplied parameter values
    user_id: str                                      # Owner user
    requirement_ticket_id: str = ""                    # DEPRECATED: was Linked requirement ticket (Flow replacement)

    status: str = "pending"                           # pending | running | waiting_dependency
                                                      # waiting_human | failed | completed
    current_step: str = ""                            # Current step ID
    progress: float = 0.0                             # 0.0 - 100.0
    outputs: dict[str, Any] = field(default_factory=dict)  # step_id → output dict
    step_results: dict[str, Any] = field(default_factory=dict)  # step_id → full result

    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict)

    # Not serialized — resolved at runtime
    template: Optional[ProcessTemplate] = field(default=None, repr=False)

    def current_progress_steps(self, total_steps: int) -> None:
        """Update progress based on completed steps."""
        completed = len(self.outputs)
        self.progress = round((completed / total_steps) * 100, 1) if total_steps > 0 else 0.0


# ── TemplateInstantiator ───────────────────────────────

class InstantiationError(Exception):
    """Raised when template instantiation fails."""
    pass


class TemplateInstantiator:
    """Create ProcessInstance from a ProcessTemplate with parameter validation."""

    def instantiate(
        self,
        template: ProcessTemplate,
        params: dict[str, Any],
        user_id: str,
        requirement_ticket_id: str = "",
    ) -> ProcessInstance:
        """Create a ProcessInstance from a template.

        Args:
            template: Parsed process template.
            params: User-supplied parameter values.
            user_id: Owner user ID.
            requirement_ticket_id: (DEPRECATED) Was linked requirement ticket. Now ignored — Flow manages stories.

        Returns:
            ProcessInstance ready for execution.

        Raises:
            InstantiationError: If required parameters are missing or invalid.
        """
        # Validate and fill parameters
        filled_params = self._fill_parameters(template.parameters, params)

        # Determine first step (no dependencies or first in list)
        first_step = template.steps[0].id if template.steps else ""

        instance = ProcessInstance(
            id=f"pi_{uuid.uuid4().hex[:8]}",
            template_name=template.name,
            template_version=template.version,
            params=filled_params,
            user_id=user_id,
            requirement_ticket_id=requirement_ticket_id,
            status="pending",
            current_step=first_step,
            progress=0.0,
            outputs={},
            step_results={},
            started_at=_now_iso(),
            metadata={"confirmation_level": template.confirmation_level},
            template=template,
        )

        return instance

    def _fill_parameters(
        self,
        param_defs: list[Parameter],
        user_params: dict[str, Any],
    ) -> dict[str, Any]:
        """Validate and fill parameters with defaults.

        Returns complete parameter dict with defaults applied.
        Raises InstantiationError on missing required params or type mismatches.
        """
        filled: dict[str, Any] = {}

        for param_def in param_defs:
            value = user_params.get(param_def.name)

            if value is None:
                if param_def.required and param_def.default is None:
                    raise InstantiationError(
                        f"Required parameter '{param_def.name}' is missing"
                    )
                value = param_def.default

            # Type coercion
            if value is not None:
                try:
                    value = _coerce_type(value, param_def.type)
                except (ValueError, TypeError) as e:
                    raise InstantiationError(
                        f"Parameter '{param_def.name}' type error: expected {param_def.type}, got {value!r}"
                    ) from e

            filled[param_def.name] = value

        return filled


# ── Helpers ────────────────────────────────────────────

def _now_iso() -> str:
    """ISO 8601 timestamp."""
    return datetime.now(timezone.utc).isoformat()


def _coerce_type(value: Any, type_name: str) -> Any:
    """Coerce a value to the expected type."""
    if type_name == "string":
        return str(value)
    elif type_name == "int":
        return int(value)
    elif type_name == "float":
        return float(value)
    elif type_name == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.lower() in ("true", "1", "yes")
        return bool(value)
    return value
