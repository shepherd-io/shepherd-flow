# Shepherd ☤ — The Agent Framework Where Processes Grow

**English | [中文](README.zh-CN.md)**

Shepherd is a self-evolving agent framework purpose-built for **growing workflows**. Processes are first-class citizens — they learn, fork, and improve with every run.

## Why Shepherd?

Most agent frameworks treat workflows as code you write once. Shepherd treats them as **living skills** that evolve:

- **Processes that grow** — every workflow is a skill that improves from execution feedback
- **Framework-as-Agent** — the framework itself is an agent (牧羊人/Muyangren) that manages, mentors, and coordinates the whole flock
- **Built-in 默契 (tacit coordination)** — agents share one SQLite substrate, shared memory, and signals, collaborating more naturally than bolt-on multi-agent systems
- **Flow-first** — 13 built-in flows (coding, ops, bug-fix, test, review...) triggered by intent, not by glue code

## Features

- **Skill system** — three-tier contracts (knowledge / capability / process) with ProcessEngine-driven execution
- **Memory engine** — three-tier memory (short / decay / long) with engraving (刻印) extraction
- **Flow Enforcer** — intent-based workflow triggering with domain checklists (frontend/backend/performance/concurrency/data)
- **Approval engine** — P0/P1/P2 risk-gated sensitive operations with Feishu approval cards
- **SelfGuard** — tool-level protection against self-restart / self-modification
- **Story lifecycle** — task entities with `done ≠ archived` semantics, explicit archiving, and confirm-before-switch focus
- **i18n** — bilingual (zh/en) locales with CI-verified sync
- **Multi-platform gateway** — Feishu / CLI / Flute (A2A messaging)

## Quickstart

```bash
git clone https://github.com/shepherd-io/shepherd-flow.git
cd shepherd-flow
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# Configure
cp .env.example .env          # add your LLM API key (e.g. DEEPSEEK_API_KEY)
# Optional: SHEPHERD_HOME points at the runtime data dir (default ~/.shepherd)

# CLI chat
python -m shepherd.cli

# Or run the Feishu gateway
python -m shepherd.gateway.run_feishu

# Verify
pytest                        # full test suite
python -m shepherd.locales check   # zh/en locale sync verification
npx jscpd src --baseline-from-ref origin/main --fail-on-new-clones 3   # dup pre-check (when src/ changed)
```

## Architecture

```
Agent loop (core/loop.py) ← Gateway (Feishu/CLI/Flute)
      ↓
Memory engine (刻印)  ←  Skill system (3-tier contracts)
      ↓                    ↓
Flow Enforcer → ProcessEngine → Flow skills (SKILL.md)
      ↓
Approval engine (P0/P1/P2) + SelfGuard (tool-level safety)
      ↓
SQLite substrate (shared memory / runtime / audit)
```

**Core triangle**: Memory ↔ Flow ↔ Skill — three systems interlocked, each powering the others.

## Flows

Flows are **process skills** (SKILL.md with `shepherd_category: process`) triggered by intent. Built-in flows:

**Main workflows**
- `coding-flow` — 5-stage feature development (align → plan → break down → TDD → handoff)
- `ops-flow` — lightweight maintenance (prepare → execute → report)
- `bug-fix-flow` — root-cause debugging with domain checklists
- `test-flow` — test/verify only, output a report
- `create-flow` — create a new Flow via the 6-step standard process
- `prototype-flow` — rapid prototyping
- `architecture-review-flow` — architecture review only, no modification

**Memory & tool flows**
- `shared-memory-write-flow` / `shared-memory-read-flow` — cross-agent shared memory
- `memory-confirm-flow` — promote a memory to long-term after user confirmation
- `create-feishu-doc-flow` — create Feishu cloud docs
- `kanban-create-task-flow` — create cross-agent kanban tasks
- `code-review-flow` — code review checklist

Create your own flow with `create-flow`.

## Documentation

- Design docs: [docs/](docs/)
- Flow contracts: `src/shepherd/skills/*/SKILL.md`
- Contributor guide: [CONTRIBUTING.md](CONTRIBUTING.md)
- AI coding assistants: read [AGENTS.md](AGENTS.md) first

## Community

- GitHub Discussions
- Discord (coming soon)

## License

[MIT](LICENSE)

Built with ❤️ by Mumu Studio (牧牧工作室).
