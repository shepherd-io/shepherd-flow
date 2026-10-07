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

## 一键安装（服务器 / 常驻实例）

面向「一台新机器装成常驻实例」：仓库自带九阶段安装器 `scripts/install.sh`（硬前置只有 `git` + `python3 ≥ 3.11`，优先用 `uv` 建 venv）。

```bash
git clone -b main --single-branch git@github.com:shepherd-io/shepherd-flow.git ~/.shepherd/shepherd-flow

# 管理员实例：--admin 自带框架默认身份（muyangren / 牧羊人）—— 不用再写 --profile/--name
bash ~/.shepherd/shepherd-flow/scripts/install.sh \
  --admin --model <模型名> --dir ~/.shepherd/shepherd-flow --no-enable

# 其他实例：身份是这台部署特有的 ⇒ 显式给 --profile
bash ~/.shepherd/shepherd-flow/scripts/install.sh \
  --profile <实例 id> --model <模型名> --dir <检出落点>
```

- `--admin`：把该实例建成管理员 —— 在 `profile.yaml` **顶层**写 `role: platform-admin`（已有声明则一字不动）；单元名随之派生为 `shepherd-listener.service`（普通实例为 `shepherd-<profile>.service`，单一真源，不设独立参数）。与 `--skip-profile` 互斥（exit 2）。
- 身份的默认值：框架自带的**默认管理员智能体身份**是 `muyangren`（可读名 `牧羊人`）。`--admin` 未给 `--profile`/`--name` 时就用它；反之**不带 `--admin` 又没给 `--profile` 会直接 exit 2** —— 框架默认身份属管理员，普通实例的身份是部署专有的，必须显式声明（安装器不替你猜，也不留下一个与框架默认不一致的 `default` 态）。显式给出的 `--profile`/`--name` 一律尊重，不被覆盖。
- `--dir`：检出落点，**必须显式给**（默认是 `$HOME/shepherd-flow`）。
- `--no-enable`：装完先不 enable（填凭据前启用会反复退避重启）；想一步到位就省掉它。
- 九阶段：`prerequisites → repository → venv → python-deps → config → profile → service → verify → complete`；日志 `$SHEPHERD_HOME/logs/install.log`（落盘前整体脱敏）。退出码 `2` = 用法/环境错，`1` = 安装失败。

装完三步：

1. **填值**（永不写进文档或仓库）：`~/.shepherd/shared.env` 的 `SHEPHERD_API_KEY`；`~/.shepherd/profiles/<id>/profile.env` 的飞书 App 凭证
2. `sudo loginctl enable-linger "$USER"`，然后 `systemctl --user enable --now shepherd-listener.service`
3. `journalctl --user -u shepherd-listener.service -n 50 --no-pager` 看到 `WS connected` = 起来了

飞书侧需要**新的自建应用**（一个 App 只能被一个网关实例占用；WebSocket 出站长连 ⇒ 不需要公网 IP / 域名 / 证书 / 端口映射）。配置项与实例供给见 `docs/design/configuration.md`。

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
