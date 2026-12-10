# Shepherd

**English | [中文](README.zh-CN.md)**

Shepherd is an agent framework built around **processes that grow**. A process is not a one-off script: it is a skill that can be inspected, forked, and improved after every run.

## What it is

- **Process-first** — flows are process skills, triggered by intent instead of hand-written glue code.
- **A small core with explicit contracts** — the agent loop, memory, skills, approvals, and gateway are separate layers with testable boundaries.
- **Memory that compounds** — short-term, decayed, and long-term memory feed back into later runs.
- **Built for real deployments** — a long-lived gateway, a CLI, a Feishu adapter, and a standalone Web shell.
- **Bilingual by design** — Chinese and English locales are kept in sync by CI.

## What it is not

- Not a hosted agent service: you run it on your own machine or server.
- Not a monolithic “do everything” platform: Flute and the Web shell are separate repositories.
- Not a promise that every workflow improves automatically: processes improve when feedback is captured and reviewed.

## Quick start

### Run a long-lived instance

The installer is self-contained: `git` and network access are the only hard prerequisites. It provisions `uv` and Python into a user-level directory, so it does not require `sudo` or a preinstalled Python toolchain.

```bash
git clone https://github.com/shepherd-io/shepherd-flow.git
cd shepherd-flow
bash scripts/install.sh
```

The zero-argument installer opens a short guided setup (install directory, identity, model). For non-interactive use:

```bash
bash scripts/install.sh --admin --model <model-name>
bash scripts/install.sh --profile <profile-id> --model <model-name>
```

Check an existing installation without changing it:

```bash
bash scripts/install.sh doctor          # full read-only self-check
bash scripts/install.sh doctor --deps   # runtime dependency closure only
```

The published bundle promises the **runtime** dependency closure only — seven packages
(`httpx`, `lark-oapi`, `pyyaml`, `requests`, `websockets`, `croniter`, `aiohttp`) installed offline
from the locked requirements plus the bundled `uv-cache`. `pytest` / `pytest-asyncio` / `ruff` stay
optional and never enter the release artifact; maintainers use `uv sync --extra dev`.
`doctor --deps` is how you verify the closure after an install, an upgrade or a manual uninstall.
Full contract: [docs/design/bundled-runtime.md](docs/design/bundled-runtime.md) (§13 "dependency contract").

### Work on the code

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env          # add your model API key
pytest
```

## Core ideas

**Process skills** are `SKILL.md` files with a `shepherd_category: process` contract. They describe when to run, which phases to execute, and what evidence counts as done.

**Memory** has three tiers: short-term context, decaying working memory, and long-term knowledge. Engraving extracts durable facts from a run instead of storing every transcript forever.

**The Flow Enforcer** maps intent to a process skill and supplies domain checklists, so a bug fix and a feature request do not share the same blind spots.

**Approvals and SelfGuard** put risk gates around sensitive operations and tool-level protections around self-modification and restarts.

## Architecture

```
Agent loop  ←  Gateway (CLI / Feishu / A2A)
    ↓
Memory engine  ←  Skill system (knowledge / capability / process)
    ↓
Flow Enforcer → ProcessEngine → process skills
    ↓
Approval engine + SelfGuard
    ↓
SQLite substrate (shared memory / runtime / audit)
```

## Components

- **Flow** (this repository) — the agent core, runtime, CLI, gateway, and process engine.
- **Flute** — a standalone agent-to-agent messaging bus. It has its own repository and installer; this repository only ships the client adapter.
- **Web** — a static shell served by the core Web runner. It talks to the core over HTTP/SSE and contains no vertical business logic.

## Documentation

- [Documentation index](docs/README.md)
- [Architecture](docs/architecture.md)
- [Configuration and deployment](docs/design/configuration.md)
- [A2A contract](docs/contracts/a2a-contract.md)
- [Web shell contract](docs/shell.md)
- [Vertical panels](docs/vertical.md)
- [Contributing](CONTRIBUTING.md)
- [Security policy](SECURITY.md)
- AI coding assistants: read [AGENTS.md](AGENTS.md) first.

## Contributing

Issues and pull requests are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) before opening a PR. Public `feat` commits must reference a public GitHub issue; never include credentials, private paths, or internal identifiers.

## License

[MIT](LICENSE)
