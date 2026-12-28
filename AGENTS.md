# Shepherd — Agent Framework

Instructions for AI coding assistants and developers working on the shepherd-flow codebase.

**Never give up on the right solution.**

---

## What Shepherd Is

Shepherd is a self-evolving agent framework where **processes are first-class citizens** — workflows live as skills that learn, fork, and improve with every run. It runs multiple AI agents behind independent WebSocket gateways, each with its own identity, tools, and messaging bot.

Built with ❤️ by [Mumu Studio](https://mumu.studio) (牧牧工作室).

### Design Philosophy (from the Framework Charter)

These eight principles are the foundation. Every Agent developed under
Shepherd MUST internalize them before writing code:

1. **模型无关** — LLM-agnostic core, adapters for each provider
2. **状态外置** — Agent process is stateless; all state in external stores (SQLite)
3. **安全优先** — Sandbox isolation, least privilege
4. **可观测性优先** — Every step, every tool call, traceable and auditable
5. **零框架依赖核心** — Core loop < 200 lines, self-written; borrow mature
   libraries only at the edges
6. **渐进式复杂度** — Ship the core loop first, layer memory/skills later
7. **学习闭环是一等公民** — Agent is not code; it is a continuously
   learning system
8. **框架即智能体** — The framework itself IS an agent (牧羊人/Muyangren):
   system administrator (tech layer), framework persona (expression layer),
   and living embodiment of "processes that grow" (philosophical layer).
   This is not a metaphor.

### Shared vs Isolated — the Real Model

Profiles are **not** completely isolated islands. Each Profile has its
own identity, SOUL, toolsets, and (in standalone mode) its own bot App —
that part IS isolated. But they share a common substrate:

```
Profile 专属（隔离）
  ├── SOUL.md + personality
  ├── toolsets 白名单
  ├── .env (API keys, App credentials)
  └── deployment.gateway_mode

框架级共享（默契的来源）
  ├── 单数据库共享 — all agents share the same SQLite
  ├── 共享技能 — $SHEPHERD_HOME/skills/shared/
  ├── 全局内置技能 — $SHEPHERD_HOME/skills/builtin/
  ├── 共享记忆层 — shared user profile + ContextSignal
  ├── Flow Enforcer — message-level keyword interception, injects skills/flows
  └── 牧羊人 (Muyangren) — the framework personified, agent registry
```

Agents within the Shepherd ecosystem have **built-in 默契 (tacit
coordination)** through shared infrastructure, while maintaining their
own identity and deployment independence.

---

## Architecture Map

```
入口: cli.py → core/loop.py (agent_loop)
Gateway入口: gateway/run.py → loop.py

模块关系:
  providers.py        — Provider 注册表（Anthropic/OpenAI 兼容）
  core/llm.py         — LLM 调用封装
  core/loop.py        — 多轮 agent 交互 + 工具调用
  profiles.py         — Profile 加载
  config_loader.py    — YAML 配置加载 + 验证
  paths.py            — 统一路径解析（SHEPHERD_HOME 等 env 可覆盖）
  sessions.py         — 会话管理
  registry.py         — 全局注册表（Agent 发现）

  tools/              — 内置工具（read_file, write_file, terminal,
                        story_*, db_query, write_signal, ...）
  skills/             — 技能（含流程型 Flow SKILL.md，清单见 §Flow System）

  memory/             — 刻印引擎（MemoryGate → MemoryBackend → CapacityManager）
  perception/         — 共享感知层（ContextSignal 跨 Agent 信号）
  learning/           — 技能自动创建 + 策展
  approval/           — 审批引擎（P0/P1/P2 风险分级 + 授权卡）
  security/           — SelfGuard（自操作防护）+ 审计

  gateway/            — WebSocket 网关（飞书/CLI/牧笛 A2A）
  context/            — 上下文构建 + 注入（含完整性校验 P1/P2）
  flow/               — Flow 模板解析 + Phase 创建
  cron/               — 定时任务
```

### 找代码

```
Provider 配置      → providers.py
Agent 循环         → core/loop.py
工具扩展           → tools/registry.py
消息网关           → gateway/
审批引擎           → approval/engine.py + guard.py
自操作防护         → security/self_guard.py
路径解析           → paths.py
记忆提取           → memory/gate.py
共享记忆信号       → perception/ + tools/write_signal.py
Flow 触发          → gateway/flow_enforcer.py
Story/Phase 逻辑   → flow/db.py + tools/story_*.py
```

---

## Project Structure

```
shepherd-flow/
├── src/shepherd/
│   ├── cli.py               # CLI 入口
│   ├── paths.py             # 统一路径解析（SHEPHERD_HOME 等）
│   ├── core/
│   │   ├── llm.py           # LLM 调用
│   │   └── loop.py          # Agent 循环
│   ├── gateway/             # 网关（飞书/CLI/牧笛 A2A + Flow Enforcer）
│   ├── approval/            # 审批引擎（engine/adapters/guard）
│   ├── security/            # SelfGuard + 审计
│   ├── memory/              # 刻印引擎
│   ├── perception/          # 共享感知层
│   ├── learning/            # 技能自学习
│   ├── context/             # 上下文构建 + 完整性校验
│   ├── flow/                # Flow 模板解析
│   ├── process/             # 流程引擎 + 模板
│   ├── tools/               # 工具实现
│   ├── skills/              # 内置技能（含 Flow SKILL.md）
│   └── migrations/          # 数据库迁移
├── locales/                 # i18n（en/zh 双基准）
├── tests/
└── pyproject.toml
```

**配置文件:**
- 引擎配置: `shepherd-flow/.env`（API Key、App ID/Secret，不入库）
- 运行时数据: `$SHEPHERD_HOME/`（默认 `~/.shepherd/`，env 可覆盖）

---

## Contribution Rubric — What We Want / What We Don't

### What we want

- **Fix real bugs with E2E proof.**
  A good fix reproduces the symptom, points to the exact line, and
  fixes the whole bug class (sibling call paths included).

- **Keep the core narrow.**
  New capability should land as a focused module (like `memory/`,
  `approval/`) that plugs into the core loop via a clean interface.
  Don't grow `loop.py` or `gateway/run_feishu.py` past ~500 lines.

- **Isolation over convenience.**
  Each Agent profile is a hard boundary. Don't share state, don't
  inherit config, don't assume another profile's tools are available.

- **Behavior contracts over snapshots.**
  Tests should assert invariants（"every memory has a non-empty
  predicate"），not freeze current values（"there are exactly 7
  tools"）.

- **LLM decisions, tool-enforced rules.**
  LLM decides what to remember; the Gate enforces structured output.
  LLM decides confidence; CapacityManager enforces storage limits.
  This pattern belongs everywhere in Shepherd.

### What we don't want (rejected even when well-built)

- **Speculative infrastructure.**
  Hooks, callbacks, or extension points with no concrete consumer.

- **New env vars for non-secret config.**
  `.env` is for credentials. Behavioral settings go in config.

- **Breaking the shared/isolated boundary.**
  Don't let one Profile read another's private state (`.env`, session
  history, SOUL.md). But DO use the shared infrastructure when Agents
  need to coordinate.

- **Cross-Agent tool calls.**
  Agents communicate through shared infrastructure (shared memory,
  ContextSignal), not by calling each other's tools directly.

---

## The Footprint Ladder

When adding new capability, choose the highest (least-footprint) rung:

1. **Extend existing code** — zero new surface.
2. **New focused module** — like `memory/`, `approval/` — plugs
   into the core loop via a narrow interface.
3. **CLI command + skill** — agent runs shell commands guided by a
   skill. Zero model-tool footprint.
4. **New core tool** — only when the capability is fundamental and
   unreachable via terminal + file.

---

## Flow System

Flows are **process skills** (SKILL.md with `shepherd_category: process`)
triggered by the Flow Enforcer based on user intent. The skill frontmatter is the single
source of truth — name, family and trigger patterns all live in `src/shepherd/skills/*/SKILL.md`,
so this list carries no count and adding a flow means adding its SKILL.md:

- **主流程**：`coding-flow`（开发）、`ops-flow`（运维）、`bug-fix-flow`（修 bug + 领域清单）、`test-flow`（测试）、`create-flow`（新建 Flow）、`prototype-flow`（原型）、`architecture-review-flow`（架构巡检）
- **记忆/工具**：`shared-memory-write-flow`、`shared-memory-read-flow`、`memory-confirm-flow`、`create-feishu-doc-flow`、`code-review-flow`
- **Agent 生命周期**：`create-agent-flow`、`migrate-agent-flow`

`flow-selector` 是给裸 Story 选流程的元技能——**是选择器，不是 Flow**。

创建新 Flow 用 `create-flow`（6 步标准化：需求确认→模板生成→内容填充→自动校验→触发注册→测试交付）。

```
Flow Enforcer（意图触发）→ ProcessEngine（解析 SKILL.md PROCESS_STEPS）→ Phase 推进
```

---

## Skill System

Skills follow a **three-layer classification**:

- 📖 **知识型** (Knowledge) — 告知规则/事实/标准 → system prompt 参考区
- 🛠️ **能力型** (Capability) — 提升某类任务表现 → system prompt 增强区
- 🔄 **流程型** (Process) — 按步骤完成交付 → ProcessEngine 逐步展开（SKILL.md PROCESS_STEPS）

Flow 型技能（process）**不进 SkillLoader 目录**，由 Flow Enforcer 按意图触发。

---

## Memory System ("刻印引擎")

```
MemoryGate (LLM extracts structured triples)
    ↓
MemoryBackend (SQLite storage)
    ↓
CapacityManager (hard limits + auto-archive)
    ↓
ProfileBuilder (induces structured traits)
```

Key decisions:
- **LLM extracts, but tool enforces.**
- **Categories are locked:** `fact | preference | lesson | pattern`.
- **Three tiers:** short / decay / long. 100 active user memories,
  50 agent memories. 90% triggers archive.
- **Signal layer (ContextSignal):** cross-Agent shared memory broadcast —
  the built-in inter-Agent communication channel.

---

## Story Lifecycle

Stories (需求单) 与 Issue 共用同一套生命周期（同一张 `issues` 表，`type=story|bug`）：

```
open → assigned → in_progress → resolved → done
```

- **完成确认是状态迁移，不是独立 Task**：`resolved` 之后由 Verifier / 人类 owner 确认才进 `done`；
  联调验收属于 Flow Gate，不改变 Issue 状态
- **reopen 回 `in_progress`**：`resolved` 完成确认不通过时打回经办人；
  `done` / `closed` 是终态，常规路径不 reopen（回归应新建工作项）
- **归档不是状态**：`archived` 是历史兼容取值，新模型用 `archived_at` / `archive_reason` 记时间标记；
  历史行标 `legacy_archived`，不静默算 `done`
- 八个状态、角色与允许迁移的权威定义：[docs/design/work-item-status-and-roles.md](docs/design/work-item-status-and-roles.md)
- 会话焦点：当前绑定的活跃 Story；切换需确认（确认式切换，不自动）
- Story 任务体系：Story → Phase → Task（`story(action='create', entity='story'/'phase'/'task')`）

---

## Approval Engine & SelfGuard

- **Approval engine**（`approval/`）：P0 强制审批 / P1 默认审批 / P2 仅审计。
  敏感操作（删除/配置修改/权限变更）走飞书授权卡，用户显式批准。
- **SelfGuard**（`security/self_guard.py`）：工具层防护——
  禁止智能体自重启/杀自己进程/机器级操作；修改框架代码按流程模式管控
  （BUSINESS 拒绝 / DEVELOPMENT 走 code.modify 审批）。
- **可观测性**：工具执行全审计（audit.db）+ 上下文完整性校验（P1/P2）。

---

## Provider Configuration

```yaml
providers:
  deepseek:
    type: anthropic
    base_url: https://api.deepseek.com/anthropic
    api_key_env: DEEPSEEK_API_KEY

profiles:
  default:
    model: deepseek-v4-pro
    provider: deepseek
```

- 新增 Provider 只需加 `providers` 条目 + 对应 `api_key_env`
- Profile 只引用 provider name

---

## Key Commands

```bash
pip install -e .                              # 安装
echo "msg" | python -m shepherd.cli           # CLI 模式
python -m shepherd.gateway.run_feishu         # 飞书网关
pytest -v                                     # 测试
python -m compileall -q src                  # 语法检查（CI 同款）
python -c "import shepherd"                  # 导入 smoke（CI 同款）
python -m shepherd.locales check              # i18n 双基准校验（CI）
npx jscpd src --min-tokens 100 --baseline-from-ref origin/main --fail-on-new-clones 3   # 查重预检（改动了 src 时跑）
```

命令只在这里维护一次；门禁阈值与误报处理见 [CONTRIBUTING.md](CONTRIBUTING.md)，文档规则见
[docs/README.md](docs/README.md)。

---

## Coding Conventions

- 公共函数必须有 type hints
- 禁止 `import *`
- 4 空格缩进
- 不提交 API key / 不硬编码路径（用 `paths.py` 解析，`SHEPHERD_HOME` 可覆盖）
- SQLite 用 PRAGMA journal_mode=WAL + 显式 commit

### i18n — 用户可见消息走 locales（中英并轨）

- **用户可见消息必须走 `locales.t()`**（`from shepherd.locales import LocaleManager`），
  禁止代码里中英双写硬编码
- **新增 key 必须同时更新 `locales/en.yaml` + `locales/zh.yaml`**，
  `python -m shepherd.locales check` 校验 key 集合一致（CI 可跑）
- key 命名空间：`gateway.*` / `memory.*` / `tool.*` / `approval.*` /
  `story.*` / `error.*` / `warning.*`
- 插值统一 `{var}`；新语言包：复制 `en.yaml` 翻译，无需改代码

---

## Documentation

框架文档在 [`docs/`](docs/) 内，**属代码库的一部分**：同 PR、同评审。

- **索引与编辑规范** — [docs/README.md](docs/README.md)（写文档前先读）
- **设计机制** `docs/design/` — 机制是什么、为什么这样设计、如何验证
- **契约** `docs/contracts/` — 扩展框架时实现的接口
- **决策记录** — 影响架构边界 / 契约 / 跨模块行为的改动，在 `docs/adr/` 新增一条决策（`python3 scripts/adr.py new <slug>`；索引与写作规范见 [docs/ADR.md](docs/ADR.md)）
- **复盘** `docs/postmortem/` — 事故的影响、根因、修复与防复发

硬性纪律一句话：**改机制 = 同一个 PR 内更新对应设计文档**。引用能否解析、验证方式、命名、
代码路径写法与「不写密钥 / 部署环境路径 / 内部实例名」这些写作规则，**只维护在
[docs/README.md](docs/README.md)「编辑规范」一节**——写文档前先读，不在本文件复述。

push 前跑红线扫描（扫描未推送范围；检测密钥 / 真实平台 ID / 内部引用 / 绝对路径）：

```bash
bash scripts/prepush-redline-check.sh
```

门禁的绿必须附**扫描行数 > 0**：输出里的 `扫描行数: N` 为 0 时脚本以退出码 2 报「无待扫内容」（**视为未检查，不是通过**）—— 空扫描的绿是空转的绿。

配置（私有词表、行内豁免）见 [scripts/README.md](scripts/README.md)。

---

## Commit Records & Preflight

Public history is a record for everyone — not a scratchpad for an agent's internal ids:

- Reference a public GitHub issue (`Refs #N` / `Closes #N`); `feat` commits must carry one.
- Never put internal task / card / story ids or internal agent names in a message, code,
  or doc — keep that mapping outside the repository.
- Before committing: `bash scripts/dev-preflight.sh commit` (staged diff).
- Before pushing: `bash scripts/dev-preflight.sh push` (unpushed messages + redline).
- Agent runtimes: point the pre-tool hook at the same script and fail closed; CI runs
  `dev-preflight.sh ci` on every pull request as the backstop.

The full contract and exit codes live in
[CONTRIBUTING.md → Preflight](CONTRIBUTING.md#preflight).

---

## Testing

### Write invariant tests, not change-detector tests

```python
# ❌ CHANGE-DETECTOR — breaks every time you add a tool
assert len(tool_registry) == 7

# ✅ INVARIANT — survives additions
assert all(t.name for t in tool_registry)
assert "terminal" in tool_registry
```

### Test isolation

- Tests must not write to `$SHEPHERD_HOME` — use temp dirs
- Profile tests must mock `SHEPHERD_HOME`
- Suite runs with `asyncio_mode = "auto"` (pytest-asyncio); tests must not touch the network
  or real credentials — mock the LLM and adapters

---

## Known Pitfalls

- **飞书 SDK 回调禁止 json.dumps()**：用 `LarkJSON.marshal(data)`
- **Python 3.11 sqlite3 PRAGMA 事务陷阱**：`PRAGMA journal_mode=WAL` 后
  进入隐式事务，INSERT/UPDATE 必须显式 `conn.commit()`
- **sqlite3.Row 无 .get()**：用 `"key" in row.keys()` 替代
- **永不硬编码 `~/.shepherd` 路径**：用 `paths.py` 解析

---

## 禁止
- 不提交 API key
- 不硬编码路径（用 paths.py）
- 不用 `os.system()`
- 不跨 Profile 共享状态
- 不添加投机性基础设施
- 用户可见消息不中英混排（走 locales）
