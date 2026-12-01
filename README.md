# Shepherd ☤ — The Agent Framework Where Processes Grow

**English | [中文](README.zh-CN.md)**

Shepherd is a self-evolving agent framework purpose-built for **growing workflows**. Processes are first-class citizens — they learn, fork, and improve with every run.

## Why Shepherd?

Most agent frameworks treat workflows as code you write once. Shepherd treats them as **living skills** that evolve:

- **Processes that grow** — every workflow is a skill that improves from execution feedback
- **Framework-as-Agent** — the framework itself is an agent (牧羊人/Muyangren) that manages, mentors, and coordinates the whole flock
- **Built-in 默契 (tacit coordination)** — agents share one SQLite substrate, shared memory, and signals, collaborating more naturally than bolt-on multi-agent systems
- **Flow-first** — built-in flows (coding, ops, bug-fix, test, review...) triggered by intent, not by glue code; the authoritative list is the `shepherd_category: process` skills under `src/shepherd/skills/`

## Features

- **Skill system** — three-tier contracts (knowledge / capability / process) with ProcessEngine-driven execution
- **Memory engine** — three-tier memory (short / decay / long) with engraving (刻印) extraction
- **Flow Enforcer** — intent-based workflow triggering with domain checklists (frontend/backend/performance/concurrency/data)
- **Approval engine** — P0/P1/P2 risk-gated sensitive operations with Feishu approval cards
- **SelfGuard** — tool-level protection against self-restart / self-modification
- **Story lifecycle** — task entities with an `open → assigned → in_progress → resolved → done` lifecycle: `resolved` waits for completion confirmation, archiving is a time marker rather than a state, and focus switches only after confirmation ([design](docs/design/work-item-status-and-roles.md))
- **i18n** — bilingual (zh/en) locales with CI-verified sync
- **Multi-platform gateway** — Feishu / CLI built in, plus a **Flute (牧笛) A2A client adapter**.
  Flute itself is a **standalone service in its own repository** (`shepherd-io/shepherd-flute`) — **this installer does not install it**; A2A requires a separate deployment (see the Flute section below).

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
```

Development commands (locale sync, duplication check, redline scan) and coding rules live in [AGENTS.md](AGENTS.md#key-commands) — one owner each, not repeated here.

## 一键安装（服务器 / 常驻实例）

面向「一台新机器装成常驻实例」：仓库自带九阶段安装器 `scripts/install.sh`，**自给自足** —— 唯一硬前提是 `git` 与出网；`uv` 与 Python 都由它自取到**用户级**目录（**免 sudo**），不需要预装任何 Python 工具链。

### 前置依赖 · Prerequisites

```bash
sudo apt update && sudo apt install -y git   # 唯一必需项（外加「能出网」）
```

- **`uv` 与 Python 由安装器自取**，一概不要求预装：
  - `uv` —— 按本机 `<os>-<arch>` 取 pinned 官方 release 产物（`UV_PIN_VERSION`），落到 `$SHEPHERD_HOME/tools/`，**全程 SHA256 校验**；主源网络不可达时自动改走镜像（`SHEPHERD_UV_MIRROR`，内容寻址 `…/<sha256>/uv-<版本>-<target>.tar.gz`）。
  - Python —— 交给 `uv` 托管并**显式钉版本**（`PY_PIN`），与 `pyproject.toml` 的 `requires-python = ">=3.11,<3.15"` 同一窗口。
- 机器上**已有 `uv`** ⇒ 直接复用，不重复下载；`python3` 有则复用、没有也能装 —— `python3 ≥ 3.11` / `python3-venv` **不再是前置要求**。
- `python3 -m venv`（依赖 `ensurepip` = `python3-venv` 包）只作 **`uv` 完全不可得时的兜底**：只有当「平台没有对应的 uv 产物 / 没有 `curl` 或 `wget`」**且** `ensurepip` 也缺失时，安装器才会在**第 1 步**停下，并给出两条可复制的命令（安装器**不替你跑** `sudo` / `apt` / 下载）：

  ```bash
  curl -LsSf https://astral.sh/uv/install.sh | sh   # 手工装 uv（首选兜底）
  sudo apt install -y python3-venv                  # 或补齐 ensurepip 走回退路径
  ```

- 不确定缺什么：`doctor` 的 `A5 uv` / `A6 venv 能力` 两行会直接报出来（含可复制命令）。

出问题先跑 `doctor`（只读自检：一行一检查、给出修复命令但**不自动修**，智能体没起来时也能跑）：

```bash
bash ~/.shepherd/shepherd-flow/scripts/install.sh doctor                 # 本机已有检出（离线可用）
curl -fsSL https://shepherd-flow.io/install.sh | bash -s -- doctor   # 机器上还什么都没有
```

```bash
# 零参数：什么都不用带 —— 有终端就进交互向导（安装目录在取代码前问；身份 / 模型装好框架后问，模型一问是两级菜单，回车即用默认值）
git clone -b main --single-branch git@github.com:shepherd-io/shepherd-flow.git ~/.shepherd/shepherd-flow
bash ~/.shepherd/shepherd-flow/scripts/install.sh

# 也可以显式给参数（两条等价入口，产出完全一致）
bash ~/.shepherd/shepherd-flow/scripts/install.sh --admin --model <模型名>          # 管理员实例
bash ~/.shepherd/shepherd-flow/scripts/install.sh --profile <实例 id> --model <模型名>   # 普通实例
```

- **零参数向导**：不带任何参数、且有终端 ⇒ 三问，每题都有默认值、回车即用。三问**分两处问**：「安装目录」在九阶段**之前**（它是取代码那一步的输入），「身份」「模型」在 `config` 之后、`profile` 之前（那一刻框架才装好，候选模型要向落点 venv 问才读得到）—— 前五段因此不受影响，且两处的用法错误最迟在建身份之前停下（不产生半个实例）。交互**读 fd 3（默认 `/dev/tty`）、绝不读 stdin**（`curl … | bash` 时 stdin 就是脚本本身）；无终端（CI / 容器）时不进向导、**在任何落盘之前**明确报错而不挂起。向导**不收集凭据值**（只写键名，值由你注入）。**模型一问是两级选项菜单**：先提供商、再该提供商下的模型 —— 候选只从框架侧预设名单读（`src/shepherd/providers/model_catalog.py`），bash 里不写死任何模型名；每一级都能「编号选 / 直接打字 / `0) 手动输入`」，回车即用该级默认值，默认项会标出来源（框架目录推荐 / 你自己的偏好，标记不进取值）。框架**调不到**名单 ⇒ 把**原因**说出来再退回手输；框架明确说**没有**候选 ⇒ 是另一句 ——「调不到」≠「没有」，两种都不静默降级、不造假默认。名单怎么补见 [docs/design/configuration.md](docs/design/configuration.md) §7.1。
- `--admin`：把该实例建成管理员 —— 在 `profile.yaml` **顶层**写 `role: platform-admin`（已有声明则一字不动）；单元名随之派生为 `shepherd-listener.service`（普通实例为 `shepherd-<profile>.service`，单一真源，不设独立参数）。与 `--skip-profile` 互斥（exit 2）。
- 身份的默认值：框架自带的**默认管理员智能体身份**是 `muyangren`（可读名 `牧羊人`）。`--admin` 未给 `--profile`/`--name` 时就用它；反之**不带 `--admin` 又没给 `--profile` 会直接 exit 2** —— 框架默认身份属管理员，普通实例的身份是部署专有的，必须显式声明（安装器不替你猜，也不留下一个与框架默认不一致的 `default` 态）。显式给出的 `--profile`/`--name` 一律尊重，不被覆盖。
- `--dir`：检出落点，默认 `$HOME/.shepherd/shepherd-flow`（显式给的照样尊重）。不传 `--model` 且是非交互调用 ⇒ exit 2（框架没有模型默认值，不替你猜）。
- **凭据门**：装完检测 `shared.env` 里该实例声明的键名（`profile.yaml` 的 `model.api_key_env`）是否有值 —— 空就**不 enable**（免得网关缺 key 反复退避重启），并打印启用命令；填好值后重跑即自动 enable。`--no-enable` 仍可显式覆盖。
- 九阶段：`prerequisites → repository → venv → python-deps → config → profile → service → verify → complete`；日志 `$SHEPHERD_HOME/logs/install.log`（落盘前整体脱敏）。退出码 `2` = 用法/环境错，`1` = 安装失败。
- **可选组件 · 牧笛（A2A 消息总线）**：九阶段跑完（收尾）之后，安装器会问一句 **「是否安装牧笛（A2A 消息总线）？y/N」**（走同一条 fd 3 通道，**默认 N** —— 明确同意才装）；`--with-flute` / `--skip-flute` 是对同一问的直答。牧笛**不在本安装器内**（独立仓的独立服务，见下节「牧笛（A2A 消息总线）」）；它装不成**不影响框架安装** —— 退避退出码与输出独立，并给出一句可重试的命令。非交互（CI / 容器）不提问、不阻塞，只打印一行含安装命令的指引。

装完三步：

1. **填值**（永不写进文档或仓库）：`~/.shepherd/shared.env` 的 `SHEPHERD_API_KEY`；`~/.shepherd/profiles/<id>/profile.env` 的飞书 App 凭证
2. `sudo loginctl enable-linger "$USER"`，然后 `systemctl --user enable --now shepherd-listener.service`（装的时候值已填好则可省这步）
3. `journalctl --user -u shepherd-listener.service -n 50 --no-pager` 看到 `WS connected` = 起来了

飞书侧需要**新的自建应用**（一个 App 只能被一个网关实例占用；WebSocket 出站长连 ⇒ 不需要公网 IP / 域名 / 证书 / 端口映射）。配置项与实例供给见 `docs/design/configuration.md`。

## 牧笛（A2A 消息总线）· Flute

牧笛（Flute）是跨框架的 **A2A 消息总线**，**独立仓、独立服务**：服务端在 `shepherd-io/shepherd-flute`，本仓只带**客户端侧**（适配器 `src/shepherd/plugins/platforms/flute/` + 技能 `src/shepherd/skills/shepherd-flute/`）。**本安装器不含牧笛** —— 主通道（飞书 / CLI）不依赖它；要 A2A 必须**另行部署**（见下方安装入口）。

### 安装入口（牧笛仓）

牧笛仓自带安装器，两个**等价**入口（单一真源是仓内 `scripts/install.sh`；对外分发地址指向它的**零逻辑引导件** `dist/bootstrap-install.sh`，参数与退出码透传）：

```bash
# 入口 A · 引导件（对外分发地址；随 main 走，不需先克隆）
curl -fsSL https://shepherd-flow.io/flute/install.sh | bash

# 入口 B · 直接用仓内安装器（适合已有检出 / 内网源）
git clone https://github.com/shepherd-io/shepherd-flute.git && bash shepherd-flute/scripts/install.sh
```

已经装好框架、只想补装牧笛（或装失败重试）：`bash ~/.shepherd/shepherd-flow/scripts/install.sh flute` —— 与收尾那一问同一份实现，恒不改变框架安装结果。

### 兼容矩阵 · Compatibility

三方版本号互相独立，**不要求同号**。判定「框架能不能配这台牧笛」只看两样：**协议版本**与**框架侧适配器版本**（不看框架产品版本，也不看牧笛服务端源码注释里的改动序号）。

- **协议版本**（跨仓唯一字段；真源 = 牧笛仓 `spec/protocol.yaml` → `protocol.version`）：**`4.6.0`**
  - 取法（三处同源，任选其一）：牧笛仓一行命令 `python3 protocol_spec.py --version`／`GET /api/v1/protocol` 的 `protocol_version`／握手首帧 `connected.data.protocol_version`（及 `hello.protocol_version`）
  - 牧笛侧**不另立产品版本号** —— 对外只讲协议版本；服务端源码注释里的 `v4.x` 是**内部改动序号**，不是协议版本，不要拿它判兼容
- **框架侧适配器版本**（本仓自带；下限来自牧笛仓 `spec/protocol.yaml` → `adapters[]`）：
  - `hermes` 适配器 ≥ `1.2.0`
  - `shepherd` 适配器 ≥ `1.3.0`（本仓 `src/shepherd/plugins/platforms/flute/adapter.py` 当前 `1.3.0`，满足）
  - 逐项核对：牧笛的 `GET /api/v1/diagnose?adapter=<name>&version=<v>` → 缺失类型 + conformance 用例 + 修复项
- **框架产品版本**：见本仓 `pyproject.toml`；与协议版本无强绑定，**不参与**兼容判定
- **谁该升级一眼看**：牧笛的 `GET /api/v1/agents` 每条记录带 `protocol.status`（`ok` / `adapter_stale` / `server_stale` / `breaking` / `unnegotiated`）
- **本机自检**：`doctor` 的 `C5 牧笛` 一行报「未部署 / 端点不可达 / OK」—— 牧笛是**可选组件**，缺它只 WARN、**不 FAIL**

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

Flows are **process skills** (SKILL.md with `shepherd_category: process`) triggered by intent. The machine source of truth — names, families and trigger patterns — is the frontmatter of each skill under `src/shepherd/skills/`; no count is maintained in prose. Current built-in flows:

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

**Agent lifecycle**
- `create-agent-flow` — create a new agent profile end to end
- `migrate-agent-flow` — migrate an agent's runtime and identity

`flow-selector` is a meta skill that picks a flow for a bare Story — it is a selector, not a flow. Create your own flow with `create-flow`; how triggering and phase expansion work is in [AGENTS.md](AGENTS.md#flow-system).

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
