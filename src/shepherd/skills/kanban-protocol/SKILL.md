---
name: kanban-protocol
description: >
  Multi-agent collaboration protocol via Kanban boards in the Shepherd
  framework. Defines handoff formats, task status usage, comment conventions,
  and subtask creation. Use when coordinating work between agents, handing
  off tasks, or working with the kanban system.
shepherd_category: capability
capability_contract: {}
---

# Kanban Collaboration Protocol

## Core Principle

The kanban board is the shared reliable communication channel for all
agents. Do not rely on group chat @mentions — the target agent may not
be in that group.

## Handoff Format

`kanban_complete` summary is 1-3 sentences of human-readable delivery
description. `metadata` is structured machine-readable data.

```python
kanban_complete(
    summary="Phase 0 supplemental design complete. Provider Adapter layer covers 3 module specs.",
    metadata={
        "changed_files": ["docs/contracts/adapter-contract.md"],
        "modules_designed": 3,
        "downstream_tasks": ["t_xxxxxxxx"]
    }
)
```

## Task Status Usage

- `kanban_comment`: inter-task communication, feedback, supplemental info
- `kanban_block(reason="...")`: block when human decision needed. Write clearly what is required
- Code tasks needing review → `kanban_comment` the deliverable first, then `kanban_block(reason="review-required")`
- Never @mention agents in group chats — use kanban comments

## Subtask Creation

```python
kanban_create(
    title="Phase 2-Core: GatewayCore",
    assignee="<agent-name>",
    parents=["t_xxxxxxxx"],
    body="## Goals\n..."
)
```

## Prohibited Actions

- Never `kanban_complete` an unfinished task
- Never delete kanban tasks — use `kanban archive`
- Never create tasks for yourself — only for other profiles
- Never manually set status=running on creation — let the Dispatcher handle it
