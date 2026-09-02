"""ProcessEngine — step-by-step execution with dependency resolution.

Phase 6 M5: Auto-matches step assignees via CapabilityMatrix (M4),
writes shared context signals after each step, and delegates via
shared memory signals instead of kanban_create for engine-internal agents.

Design: docs/design/flow-engine.md + docs/design/flow-engine.md
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from .template import (
    ExceptionHandler,
    ProcessStep,
    ProcessTemplate,
)
from .instantiator import ProcessInstance
from . import requirement_log as rlog

logger = logging.getLogger(__name__)


# ── Result types ───────────────────────────────────────

@dataclass
class StepResult:
    """Result of executing a single step."""
    ok: bool
    output: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    paused: bool = False          # True when waiting for human/dependency


@dataclass
class ProcessResult:
    """Result of executing a full process."""
    completed: bool = False
    paused: bool = False
    failed: bool = False
    error: str = ""
    instance: Optional[ProcessInstance] = None


# ── ProcessEngine ──────────────────────────────────────

class ProcessEngine:
    """Step-by-step process execution engine.

    Phase 6 M5 changes:
    - Auto-matches agent:auto steps via CapabilityMatrix (M4)
    - Writes shared context signals after each step
    - Delegates agent:<id> steps via shared memory signals (not kanban_create)
    - Logs execution to requirement_logs + process_executions tables

    Args:
        kanban: Kanban client interface (for human approval, not agent delegation).
        gateway: Gateway client interface (send message, approval card).
        approval_manager: ApprovalManager for human approval workflow.
        memory: Memory backend for state persistence + shared signals.
        maturity_confirm: Callback for maturity-based confirmation.
            Signature: async def confirm(step_name: str) -> bool
        capability_matrix: CapabilityMatrix instance for auto-matching.
        agent_profile: Current agent's profile_id (for signal source tracking).
    """

    def __init__(
        self,
        kanban: Any = None,
        gateway: Any = None,
        approval_manager: Any = None,
        memory: Any = None,
        maturity_confirm: Callable[[str], bool] | None = None,
        capability_matrix: Any = None,
        agent_profile: str = "",
    ):
        self.kanban = kanban
        self.gateway = gateway
        self.approval_manager = approval_manager
        self.memory = memory
        self._maturity_confirm = maturity_confirm
        self.capability_matrix = capability_matrix
        self.agent_profile = agent_profile
        # Track requirement log for this execution
        self._req_log_id: str = ""
        self._execution_id: str = ""

    # ── Public API ──────────────────────────────────

    async def execute(self, instance: ProcessInstance) -> ProcessResult:
        """Execute a process instance step by step.

        Writes requirement_log and process_execution records,
        emits shared signals after each step completion.

        Args:
            instance: ProcessInstance with template attached.

        Returns:
            ProcessResult indicating completion, pause, or failure.
        """
        template = instance.template
        if not template:
            return ProcessResult(failed=True, error="Instance has no template attached")

        instance.status = "running"

        # Create requirement log entry
        try:
            self._req_log_id = rlog.create_requirement_log(
                title=f"{instance.template_name} ({instance.id})",
                requester=instance.user_id,
                assignee_engine=self.agent_profile,
                kanban_card_id=instance.id,
            ).id
        except Exception:
            logger.warning("Failed to create requirement log for %s", instance.id)

        # Create process execution record
        self._execution_id = instance.id
        try:
            rlog.write_process_execution(
                execution_id=self._execution_id,
                profile_id=self.agent_profile,
                requirement_id=self._req_log_id,
                template_name=instance.template_name,
                status="running",
            )
        except Exception:
            logger.warning("Failed to write process execution for %s", instance.id)

        # Resolve execution order (topological sort respecting depends_on)
        try:
            ordered_steps = self._resolve_execution_order(template.steps)
        except ValueError as e:
            instance.status = "failed"
            await self._mark_requirement("failed", error=str(e))
            return ProcessResult(failed=True, error=str(e))

        for step in ordered_steps:
            # 1. Auto-match assignee if 'agent:auto'
            step = self._auto_match_step(step)

            # 2. Dependency check
            if not self._dependencies_met(step, instance):
                instance.status = "waiting_dependency"
                instance.current_step = step.id
                return ProcessResult(paused=True, instance=instance)

            # 3. Maturity check (draft mode = confirm each step)
            if not await self._maturity_check(template, step, instance):
                instance.status = "failed"
                await self._mark_requirement("failed", error=f"Step '{step.id}' rejected by maturity check")
                return ProcessResult(
                    failed=True,
                    error=f"Step '{step.id}' rejected by maturity check",
                    instance=instance,
                )

            # 4. Execute step
            result = await self._execute_step(step, instance)

            # 5. Handle pauses (human input, kanban wait)
            if result.paused:
                instance.status = "waiting_human"
                instance.current_step = step.id
                return ProcessResult(paused=True, instance=instance)

            # 6. Checkpoint verification
            if not result.ok:
                handler = self._find_handler(template.exception_handlers, step.id)
                if handler and handler.action == "retry" and step.retry_count < handler.max_retries:
                    step.retry_count += 1
                    logger.info(
                        "Retrying step '%s' (attempt %d/%d)",
                        step.id, step.retry_count, handler.max_retries,
                    )
                    result = await self._execute_step(step, instance)
                    if not result.ok:
                        if handler.fallback:
                            logger.warning("Step '%s' failed after retries. Fallback: %s",
                                           step.id, handler.fallback)
                        instance.status = "failed"
                        await self._mark_requirement("failed", error=result.error)
                        return ProcessResult(
                            failed=True,
                            error=result.error,
                            instance=instance,
                        )

                elif handler and handler.action == "skip":
                    logger.info("Skipping step '%s' per exception handler", step.id)
                    continue

                elif handler and handler.action == "rollback":
                    logger.info("Rollback requested for step '%s'", step.id)
                    instance.status = "failed"
                    await self._mark_requirement("failed", error=f"Rollback at step '{step.id}'")
                    return ProcessResult(failed=True, error=f"Rollback at step '{step.id}'")

                else:
                    instance.status = "failed"
                    await self._mark_requirement("failed", error=result.error or f"Step '{step.id}' failed")
                    return ProcessResult(
                        failed=True,
                        error=result.error or f"Step '{step.id}' failed",
                        instance=instance,
                    )

            # 7. Record output
            instance.outputs[step.id] = result.output
            instance.step_results[step.id] = result

            # 8. Write shared context signal after step completion
            await self._emit_step_signal(step, instance, result)

            # 9. Update progress
            instance.current_step = step.id
            instance.current_progress_steps(len(template.steps))

            # 10. Persist state + execution record
            if self.memory:
                await self._save_instance(instance)
            try:
                rlog.write_process_execution(
                    execution_id=self._execution_id,
                    profile_id=self.agent_profile,
                    requirement_id=self._req_log_id,
                    template_name=instance.template_name,
                    status="running",
                    current_step=step.id,
                    instance_data={
                        "status": instance.status,
                        "current_step": instance.current_step,
                        "progress": instance.progress,
                    },
                )
            except Exception:
                logger.warning("Failed to update process execution for %s", instance.id)

        instance.status = "completed"
        instance.completed_at = self._now_iso()
        instance.progress = 100.0

        await self._mark_requirement("done")
        return ProcessResult(completed=True, instance=instance)

    # ── Auto-match assignee ──────────────────────────

    def _auto_match_step(self, step: ProcessStep) -> ProcessStep:
        """Auto-match agent:auto steps via CapabilityMatrix.

        If step.assignee is 'agent:auto' and capability_matrix is available,
        resolve to the best matching agent. Falls back to 'agent:current'
        if no match found.
        """
        if step.assignee != "agent:auto":
            return step

        if not self.capability_matrix:
            logger.info("Step '%s' is agent:auto but no CapabilityMatrix — falling back to agent:current", step.id)
            step.assignee = "agent:current"
            return step

        try:
            match_result = self.capability_matrix.match_step(step.action)
            if match_result and match_result.confidence > 0.3:
                logger.info(
                    "Auto-matched step '%s' → %s (domain=%s, confidence=%.2f)",
                    step.id, match_result.profile_id, match_result.domain, match_result.confidence,
                )
                step.assignee = f"agent:{match_result.profile_id}"
            else:
                logger.info(
                    "Step '%s' auto-match: no confident match (best: %s, confidence=%.2f) — falling back to agent:current",
                    step.id,
                    match_result.profile_id if match_result else "none",
                    match_result.confidence if match_result else 0.0,
                )
                step.assignee = "agent:current"
        except Exception:
            logger.warning("Auto-match failed for step '%s' — falling back to agent:current", step.id)
            step.assignee = "agent:current"

        return step

    # ── Shared signal emission ───────────────────────

    async def _emit_step_signal(
        self, step: ProcessStep, instance: ProcessInstance, result: StepResult
    ) -> None:
        """Write a shared context signal after a step completes.

        Uses MemoryBackend.write_signal() to emit a ContextSignal
        to the shared memory layer for other agents to perceive.
        """
        if not self.memory:
            return

        try:
            from shepherd.memory.signal_store import ContextSignal

            signal = ContextSignal(
                type="process_step_complete",
                source_profile=self.agent_profile,
                summary=f"Step '{step.id}' ({step.name}) completed for requirement '{instance.id}'",
                target_profile=None,  # broadcast
                payload=str({
                    "requirement_id": instance.id,
                    "step_id": step.id,
                    "step_name": step.name,
                    "assignee": step.assignee,
                    "output_keys": list(result.output.keys()) if result.output else [],
                    "ok": result.ok,
                }),
            )
            await self.memory.write_signal(signal)
            logger.debug("Emitted step signal for %s/%s", instance.id, step.id)
        except Exception:
            logger.exception("Failed to emit step signal for %s", step.id)

    async def _mark_requirement(self, status: str, error: str = "") -> None:
        """Update requirement_log and process_execution status."""
        if self._req_log_id:
            try:
                rlog.update_requirement_status(self._req_log_id, status)
            except Exception:
                pass
        if self._execution_id:
            try:
                if status in ("done", "failed"):
                    rlog.mark_execution_completed(self._execution_id, error=error)
                else:
                    rlog.write_process_execution(
                        execution_id=self._execution_id,
                        profile_id=self.agent_profile,
                        requirement_id=self._req_log_id,
                        status=status,
                        error=error,
                    )
            except Exception:
                pass

    # ── Execution order ─────────────────────────────

    def _resolve_execution_order(self, steps: list[ProcessStep]) -> list[ProcessStep]:
        """Topological sort of steps respecting depends_on."""
        step_map = {s.id: s for s in steps}
        in_degree = {s.id: len(s.depends_on) for s in steps}
        dependents: dict[str, list[str]] = {s.id: [] for s in steps}

        for s in steps:
            for dep in s.depends_on:
                if dep in dependents:
                    dependents[dep].append(s.id)

        queue = [sid for sid, deg in in_degree.items() if deg == 0]
        ordered: list[ProcessStep] = []

        while queue:
            sid = queue.pop(0)
            ordered.append(step_map[sid])
            for dependent in dependents.get(sid, []):
                in_degree[dependent] -= 1
                if in_degree[dependent] == 0:
                    queue.append(dependent)

        if len(ordered) != len(steps):
            raise ValueError("Circular dependency detected in step graph")

        return ordered

    # ── Dependency check ────────────────────────────

    def _dependencies_met(self, step: ProcessStep, instance: ProcessInstance) -> bool:
        """Check if all dependencies for a step have been completed."""
        for dep_id in step.depends_on:
            if dep_id not in instance.outputs:
                return False
        return True

    # ── Maturity check ──────────────────────────────

    async def _maturity_check(
        self, template: ProcessTemplate, step: ProcessStep, instance: ProcessInstance
    ) -> bool:
        """Check if the step should proceed based on template maturity."""
        maturity = template.maturity

        if maturity in ("stable", "mature"):
            return True

        if maturity == "draft":
            if step.id == template.steps[0].id:
                return True
            if self._maturity_confirm:
                return await self._maturity_confirm(step.name)
            return True

        if maturity == "beta":
            step_index = next(
                (i for i, s in enumerate(template.steps) if s.id == step.id), 0
            )
            if step_index < 2:
                return True
            if self._maturity_confirm:
                return await self._maturity_confirm(step.name)
            return True

        return True

    # ── Step execution ──────────────────────────────

    async def _execute_step(
        self, step: ProcessStep, instance: ProcessInstance
    ) -> StepResult:
        """Execute a single step based on its assignee type."""
        assignee = step.assignee

        if assignee == "agent:current":
            return await self._run_local(step, instance)
        elif assignee == "human":
            return await self._wait_human(step, instance)
        elif assignee.startswith("agent:"):
            return await self._delegate_signal(step, instance)
        elif assignee == "condition":
            return await self._evaluate_condition(step, instance)
        else:
            return StepResult(ok=False, error=f"Unknown assignee type: {assignee}")

    async def _run_local(self, step: ProcessStep, instance: ProcessInstance) -> StepResult:
        """Execute a step locally (agent:current)."""
        logger.info("Local step '%s': %s", step.id, step.action)
        action = self._interpolate_params(step.action, instance.params, instance.outputs)
        return StepResult(
            ok=True,
            output={"action": action, "step_id": step.id, "executed": True},
        )

    async def _delegate_signal(
        self, step: ProcessStep, instance: ProcessInstance
    ) -> StepResult:
        """Delegate a step to another agent via shared memory signal.

        Phase 6 M5: Instead of kanban_create, writes a ContextSignal to
        the shared memory layer. Other agents perceive it via query_signals.
        """
        profile_id = step.assignee.replace("agent:", "")

        if not self.memory:
            return StepResult(
                ok=False,
                paused=True,
                error=f"Memory backend not available for delegating step '{step.id}' to '{profile_id}'",
            )

        try:
            from shepherd.memory.signal_store import ContextSignal

            signal = ContextSignal(
                type="process_step_delegated",
                source_profile=self.agent_profile,
                summary=f"Step '{step.id}' ({step.name}) delegated to {profile_id}",
                target_profile=profile_id,  # directed to specific agent
                payload=str({
                    "requirement_id": instance.id,
                    "step_id": step.id,
                    "step_name": step.name,
                    "action": self._interpolate_params(step.action, instance.params, instance.outputs),
                    "template_name": instance.template_name,
                    "user_id": instance.user_id,
                }),
            )
            signal_id = await self.memory.write_signal(signal)
            logger.info(
                "Delegated step '%s' → shared signal %s → agent '%s'",
                step.id, signal_id, profile_id,
            )

            return StepResult(
                ok=True,
                output={
                    "signal_id": signal_id,
                    "delegated_to": profile_id,
                    "status": "delegated_via_signal",
                },
            )

        except Exception as e:
            return StepResult(ok=False, error=f"Signal delegation failed: {e}")

    async def _wait_human(self, step: ProcessStep, instance: ProcessInstance) -> StepResult:
        """Pause execution and wait for human input via ApprovalManager."""
        approval_id = None

        if self.approval_manager:
            try:
                approval = await self.approval_manager.request(
                    instance_id=instance.id,
                    step_id=step.id,
                    template_name=instance.template_name,
                    step_name=step.name,
                    action_text=step.action,
                    user_id=instance.user_id,
                    chat_id=instance.metadata.get("chat_id", ""),
                )
                approval_id = approval.id
                logger.info(
                    "Approval requested for instance '%s' step '%s': %s",
                    instance.id, step.id, approval_id,
                )
            except Exception as e:
                logger.warning("Failed to request approval: %s", e)
        elif self.gateway:
            try:
                await self.gateway.send_approval_card(
                    user_id=instance.user_id,
                    title=f"📋 {instance.template_name} — {step.name}",
                    body=step.action,
                    actions=["approve", "reject", "modify"],
                )
            except Exception as e:
                logger.warning("Failed to send approval card: %s", e)

        if approval_id:
            instance.metadata["pending_approval"] = approval_id

        return StepResult(
            ok=False,
            paused=True,
            output={
                "step_id": step.id,
                "waiting_for": "human",
                "approval_id": approval_id,
            },
        )

    async def _evaluate_condition(
        self, step: ProcessStep, instance: ProcessInstance
    ) -> StepResult:
        """Evaluate a condition step."""
        condition_met = self._eval_condition_expr(step.action, instance.outputs)
        return StepResult(
            ok=True,
            output={"condition_met": condition_met, "step_id": step.id},
        )

    # ── Kanban wait (kept for backward compat) ──────

    async def _wait_kanban(self, task_id: str) -> StepResult:
        """Wait for a kanban task to complete."""
        return StepResult(
            ok=True,
            output={"kanban_task_id": task_id, "status": "delegated"},
        )

    # ── Exception handlers ──────────────────────────

    def _find_handler(
        self, handlers: list[ExceptionHandler], step_id: str
    ) -> Optional[ExceptionHandler]:
        """Find the matching exception handler for a step."""
        for handler in handlers:
            if handler.matches(step_id):
                return handler
        return None

    # ── Parameter interpolation ─────────────────────

    def _interpolate_params(
        self,
        text: str,
        params: dict[str, Any],
        outputs: dict[str, Any],
    ) -> str:
        """Replace ${param} and ${step.field} references in action text."""
        import re

        def _replace(match):
            ref = match.group(1)
            if "." in ref:
                step_id, field = ref.split(".", 1)
                step_outputs = outputs.get(step_id, {})
                if isinstance(step_outputs, dict):
                    return str(step_outputs.get(field, match.group(0)))
                return match.group(0)
            if ref in params:
                return str(params[ref])
            return match.group(0)

        return re.sub(r"\$\{([^}]+)\}", _replace, text)

    # ── Condition evaluation ────────────────────────

    def _eval_condition_expr(self, expr: str, outputs: dict[str, Any]) -> bool:
        """Evaluate a simple condition expression against outputs."""
        for step_id, step_output in outputs.items():
            if isinstance(step_output, dict):
                for key, val in step_output.items():
                    if str(val).lower() in expr.lower():
                        return True
        return False

    # ── Persistence ─────────────────────────────────

    async def _save_instance(self, instance: ProcessInstance) -> None:
        """Persist instance state to memory backend."""
        if self.memory:
            try:
                await self.memory.save(
                    key=f"process_instance:{instance.id}",
                    data={
                        "id": instance.id,
                        "template_name": instance.template_name,
                        "status": instance.status,
                        "current_step": instance.current_step,
                        "progress": instance.progress,
                        "outputs": instance.outputs,
                        "user_id": instance.user_id,
                        "requirement_ticket_id": instance.id,
                    },
                )
            except Exception as e:
                logger.warning("Failed to save instance state: %s", e)

    @staticmethod
    def _now_iso() -> str:
        return datetime.now(timezone.utc).isoformat()
