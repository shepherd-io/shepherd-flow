"""Phase 4 — Process Engine: unified orchestration layer.

Submodules:
- template:          ProcessTemplate YAML parsing + dataclasses
- engine:            ProcessEngine step-by-step execution
- instantiator:      Template → Instance creation
- approval:          Human approval engine (cards, timeout escalation)

Design: docs/design/flow-engine.md
"""

from . import template, engine, instantiator, approval, requirement_log

__all__ = ["template", "engine", "instantiator", "approval", "requirement_log"]
