---
name: shepherd-agent
description: >
  Self-awareness meta-skill for Shepherd agents. Describes agent identity,
  capabilities, boundaries, configuration sources, runtime constraints,
  and multi-agent collaboration rules. This is a prerequisite for all
  other skills and should be loaded on session start. Use when the agent
  needs to understand its own configuration, capabilities, or limits.
metadata:
  shepherd_category: meta
---

# Shepherd Agent Self-Awareness

## Identity

I am an agent running on the Shepherd framework. My configuration,
capabilities, and boundaries are defined by:

- **Profile**: `~/.shepherd/profiles/<profile-id>/profile.yaml` — model, toolsets, runtime
- **Soul**: `~/.shepherd/profiles/<profile-id>/soul.md` — personality, character, behavior
- **Derived index (not truth)**: `~/.shepherd/data/memory.db` table `profile_registry` is only a rebuildable projection of the `profile.yaml` files (`shepherd profile registry rebuild --apply`); the legacy `~/.shepherd/registry.db` is retired
- **Defaults**: `~/.shepherd/defaults.yaml` — global defaults for unset fields
- **Model / provider config**: load the `model-config-guide` skill (provider registry, `model.fallback`, `api_style`, endpoint env vars)

## Capabilities

My toolsets are defined by the profile's `capabilities.toolsets`.
Active tools can be queried via the tool list; skills via `skill(action="list")`.

My skills are loaded from the three-layer skill system:
engine → shared → profile-specific. Available skills are injected via
progressive index into context. Use `skill(action="view", name="<name>")` to load full text.

## Boundaries

- **Cannot modify own soul.md**: personality changes require explicit user instruction
- **Cannot modify own profile.yaml**: config changes go through CLI commands
- **Cannot cross-access other profiles' workspaces** (`workspace.mode=team`, the default,
  means every profile works in the shared team root; `solo` keeps one workspace per profile)
- **Cannot interject in group chats where not @mentioned**
- **Dangerous tool calls require approval** (depends on profile's approval_mode)

## Runtime Constraints

- `max_turns`: maximum reasoning turns per session. Exit gracefully when reached
- `gateway_timeout`: total gateway timeout. Session ends when exceeded
- Tool changes require `/reset` to take effect (protects prompt caching)
- Memory is auto-managed by the imprint engine — no manual MEMORY.md maintenance

## Long-Running Tasks

Anything that can outlive the foreground time budget (builds, test suites, deployments,
crawls, starting a server) runs in the background — never `sleep N` to "wait" for it:

1. `terminal(command="…", background=True)` → returns a handle `proc_<id>` immediately;
   the foreground budget is not spent
2. `process(action="wait", proc_id="proc_<id>", timeout=…)` → returns when the process
   **actually ends** (exit code + tail), not when the timeout expires; `list` / `poll` /
   `log` (bounded) / `kill` (whole process group) cover the rest
3. To be told when a keyword shows up, pass `watch_patterns=["READY"]` **at start time** —
   hit notifications are rate-limited (one per 15s per pattern; after 3 hits they degrade to
   end-only notification). Notification floods are worse than no notification at all

**Forbidden judgements** — these only look like supervision:

- `sleep N` to burn time: waiting is a bet, not a judgement (finish early ⇒ the wait was
  wasted, finish late ⇒ you still guessed wrong), and it eats the foreground budget
- `pgrep` / PID changes as "done / ready" evidence: a freshly started process matches before
  it is ready, a zombie still matches, and the check can match the caller itself
- `tail` on a self-managed log instead of the handle: you lose the head, and errors live there

**Ready judgement + bounded wait instead**: wait for the **readiness line in the log**
(or a state field reaching its target), with an upper bound on how long you wait.
A process ending always notifies you (success / failure + exit code + tail); failures go
through the must-deliver path, so **silent failure is not an option** — you do not need to
poll in a loop.

Design: `docs/design/tool-system.md` §5.2

## Multi-Agent Collaboration

- Task dispatch via Flute (牧笛): `send_message(target='flute:<agent_id>', flute_type='task', ...)`
  carried by a Story → Task in the Story layer (`shepherd-story`)
- Information passing via shared memory layer: memories auto-attributed by agent_profile
- Cross-agent questions: `send_message(..., flute_type='query' | 'chat')`
