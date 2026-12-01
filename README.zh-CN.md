# Shepherd ☤ — 让流程生长的智能体框架

**中文 | [English](README.md)**

Shepherd（牧羊人）是一个会生长的智能体框架——流程是一等公民，它们会学习、分支、随每次运行而进化。

## 为什么选择 Shepherd

大多数智能体框架把工作流当作「写一次就完事」的代码。Shepherd 把它们当作**会进化的活技能**：

- **流程会生长**：每个工作流都是会从执行反馈中进化的技能
- **框架即智能体**：框架本身具身化为「牧羊人」（Muyangren），管理、引导、协调整个羊群
- **内置默契**：智能体共享 SQLite、共享记忆、信号层——协作天然流畅
- **Flow 优先**：内置流程（开发/运维/修 bug/测试/审查...）按意图触发，不靠胶水代码；权威清单是 `src/shepherd/skills/` 下带 `shepherd_category: process` 的技能，正文不维护数量

## 特性

- **技能系统**：知识型/能力型/流程型三层契约 + ProcessEngine 驱动执行
- **记忆引擎**：短期/衰减/长期三层记忆 + 刻印提取
- **Flow Enforcer**：基于意图的工作流触发 + 领域检查清单（前端/后端/性能/并发/数据）
- **审批引擎**：P0/P1/P2 风险分级敏感操作 + 飞书授权卡
- **SelfGuard**：工具层自重启/自修改防护
- **Story 生命周期**：`open → assigned → in_progress → resolved → done`——`resolved` 等完成确认，归档是时间标记而非状态，切换焦点需确认（[设计](docs/design/work-item-status-and-roles.md)）
- **中英双语本地化**：en.yaml / zh.yaml 双基准 + CI 同步校验
- **多平台网关**：内置飞书 / CLI，另带**牧笛（Flute）A2A 客户端适配器**。牧笛本身是**独立仓里的独立服务**（`shepherd-io/shepherd-flute`），**本安装器不含**——要 A2A 需另行部署（见下节「牧笛（A2A 消息总线）」）。

## 快速开始

```bash
git clone https://github.com/shepherd-io/shepherd-flow.git
cd shepherd-flow
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# 配置
cp .env.example .env          # 填入你的 LLM API Key（如 DEEPSEEK_API_KEY）
# 可选：SHEPHERD_HOME 指向运行时数据目录（默认 ~/.shepherd）

# CLI 对话
python -m shepherd.cli

# 或运行飞书网关
python -m shepherd.gateway.run_feishu

# 验证
pytest                        # 全量测试
```

其余开发命令（双语同步校验、查重预检、红线扫描）与编码规范归 [AGENTS.md](AGENTS.md#key-commands) 单一所有，此处不复述。

**常驻实例**（一台新机器）用仓库自带的九阶段安装器 `scripts/install.sh`：入口、参数与「装完三步」见 [README.md](README.md) 的「一键安装（服务器 / 常驻实例）」一节。**牧笛（A2A）/ Web 壳 / Game 垂类都是可选组件，不在主安装流程内** —— 收尾时会问**一次多选菜单**（可多选，默认「都不装」；`--optional flute,web,game` 可直答），详见下节「可选组件」；牧笛的 A2A 细节见「牧笛（A2A 消息总线）」。

## 可选组件（`--optional`）：牧笛 / Web 壳 / Game 垂类

主安装流程只保证框架本身能起来。三个组件在**收尾之后**问一次多选菜单（默认都不装，明确选了才装）：

```bash
# 一条命令装全部（不问人）
bash scripts/install.sh --optional flute,web,game        # 也可 all / none

# 装完再补 / 装失败重试（与收尾那一问同一份实现，恒不改框架安装结果）
bash <检出>/scripts/install.sh optional --optional web,game
```

- **怎么答**：`1,3` / `1 3`（集合）、`a`（全部）、回车（都不装）、`?`（重看）；旧答案 `y` 仍按「只装牧笛」兼容
- **非交互**（CI / 容器 / 无终端）：不提问、不阻塞、不失败，只打印三条可复制命令
- **顺序与时序**：恒为 `flute → web → game`；选 `game` 会**自动补 `web`**（垂类要壳才看得见），并明说补了什么
- **来源可覆盖**：`SHEPHERD_EXT_SRC_WEB` / `SHEPHERD_EXT_SRC_GAME`（内网镜像 / 本地目录 / 指定 commit）
- **失败隔离**：单个组件装不成**不改**安装器退出码 —— 只标该行 + 给一条可复制的重试命令
- **网页端还要一步**：壳 / 垂类的消费者是**独立的** `shepherd-web.service`（网关进程不起 HTTP 服务，unit 里的 `WEB_UI_DIR` / `SHEPHERD_VERTICAL` 对它没有意义）。安装器只对**已存在**的该单元做 `try-restart`，不存在就明说「未部署」—— 部署见 [deploy/README.md](deploy/README.md) §3
- **自检**：`doctor` 的 `D7 网页端` / `D7 网页壳` / `D7 网页垂类` 报「网页服务在不在 / 启用没启用 / 指向对不对」；可选组件一律**只 WARN 不 FAIL**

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

## 架构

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

**核心三角**：记忆 ↔ 流程 ↔ 技能——三个系统互锁，互相驱动。

## Flow

流程 = **流程型技能**（SKILL.md 带 `shepherd_category: process`），由 Flow Enforcer 按意图触发。**机器真源是技能 frontmatter**（名称、所属族、触发模式都在 `src/shepherd/skills/*/SKILL.md`），正文不维护数量。当前内置流程：

**主流程**
- `coding-flow` — 5 阶段功能开发（对齐→规划→分解→TDD→交接）
- `ops-flow` — 轻量运维维护（准备→执行→汇报）
- `bug-fix-flow` — 根因调试 + 领域检查清单
- `test-flow` — 只测试不修改，输出测试报告
- `create-flow` — 6 步标准化创建新 Flow
- `prototype-flow` — 快速原型
- `architecture-review-flow` — 架构巡检，只分析不修改

**记忆与工具流程**
- `shared-memory-write-flow` / `shared-memory-read-flow` — 跨智能体共享记忆
- `memory-confirm-flow` — 用户确认后晋升长期记忆
- `create-feishu-doc-flow` — 创建飞书云文档
- `code-review-flow` — 代码审查清单

**Agent 生命周期**
- `create-agent-flow` — 端到端创建新智能体实例
- `migrate-agent-flow` — 迁移智能体的运行时与身份

`flow-selector` 是给裸 Story 选流程的元技能——是选择器，不是流程。用 `create-flow` 创建你自己的流程；触发与阶段展开机制见 [AGENTS.md](AGENTS.md#flow-system)。

## 文档

- 设计文档：`docs/`
- Flow 契约：`src/shepherd/skills/*/SKILL.md`
- 贡献指南：[CONTRIBUTING.md](CONTRIBUTING.md)
- AI 编码助手请先读：[AGENTS.md](AGENTS.md)

## 社区

- GitHub Discussions
- Discord（筹备中）

## License

[MIT](LICENSE)

由 牧牧工作室 (Mumu Studio) 用 ❤️ 构建。
