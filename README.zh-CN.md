# Shepherd

**[English](README.md) | 中文**

Shepherd 是一个以**会生长的流程**为核心的智能体框架。流程不是一次性的脚本，而是可以被检查、分叉、在每次运行后继续改进的技能。

## 它是什么

- **流程优先** —— Flow 是流程技能，由意图触发，不靠手写胶水代码串联。
- **小内核、明确契约** —— 智能体循环、记忆、技能、审批和网关分层，边界可测试。
- **记忆会积累** —— 短期记忆、衰减记忆和长期记忆反哺后续运行。
- **面向真实部署** —— 常驻网关、CLI、飞书适配器和独立 Web 壳。
- **双语同步** —— 中文与英文 locale 由 CI 校验，不靠人工保持一致。

## 它不是什么

- 不是托管的智能体服务：它运行在你自己的机器或服务器上。
- 不是“什么都包”的单体平台：Flute 和 Web 壳是独立仓库。
- 不承诺每个流程都会自动变好：只有捕获并复盘反馈，流程才会改进。

## 快速开始

### 常驻实例

安装器自带运行时：唯一硬前提是 `git` 和出网。它会把 `uv` 与 Python 装到用户级目录，不需要 `sudo`，也不要求预装 Python 工具链。

```bash
git clone https://github.com/shepherd-io/shepherd-flow.git
cd shepherd-flow
bash scripts/install.sh
```

零参数安装器会进入简短向导（安装目录、身份、模型）。非交互用法：

```bash
bash scripts/install.sh --admin --model <模型名>
bash scripts/install.sh --profile <实例 id> --model <模型名>
```

只读检查已有安装：

```bash
bash scripts/install.sh doctor          # 全量自检（只读）
bash scripts/install.sh doctor --deps   # 只看运行期依赖闭包
```

发布包只承诺**运行期**依赖闭包 —— 8 个包（`httpx`、`lark-oapi`、`pyyaml`、`requests`、
`websockets`、`croniter`、`aiohttp`、`mcp`）由锁定清单 + bundle 自带的 `uv-cache` **离线**装好。
`pytest` / `pytest-asyncio` / `ruff` 保持 optional，绝不进发布产物；维护者用 `uv sync --extra dev`。
`doctor --deps` 是装完 / 升级后 / 手工卸包之后验证这条闭包的入口。
完整契约见 [docs/design/bundled-runtime.md](docs/design/bundled-runtime.md) 第十三节「依赖契约」。

### 参与开发

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env          # 填入模型 API key
pytest
```

## 核心概念

**流程技能**是带有 `shepherd_category: process` 契约的 `SKILL.md`。它描述何时运行、执行哪些阶段，以及什么证据算完成。

**记忆**分三层：短期上下文、衰减中的工作记忆、长期知识。刻印从一次运行中提取持久事实，而不是永久保存全部对话。

**Flow Enforcer** 把意图映射到流程技能，并附带领域检查清单，避免修 bug 和做功能踩同一套盲区。

**审批与 SelfGuard** 在敏感操作前做风险门禁，在工具层保护自我修改与重启。

## 架构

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

## 组件

- **Flow**（本仓库）—— 智能体内核、运行时、CLI、网关和流程引擎。
- **Flute** —— 独立的智能体间消息总线，有自己的仓库和安装器；本仓库只带客户端适配器。
- **Web** —— 由内核 Web runner 提供的静态壳，通过 HTTP/SSE 与内核通信，不含垂类业务逻辑。

## 文档

- [文档索引](docs/README.md)
- [架构](docs/architecture.md)
- [配置与部署](docs/design/configuration.md)
- [A2A 契约](docs/contracts/a2a-contract.md)
- [Web 壳契约](docs/shell.md)
- [垂类面板](docs/vertical.md)
- [贡献指南](CONTRIBUTING.md)
- [安全策略](SECURITY.md)
- AI 编码助手请先读 [AGENTS.md](AGENTS.md)。

## 贡献

欢迎提交 issue 和 pull request。开 PR 前请读 [CONTRIBUTING.md](CONTRIBUTING.md)。公开仓库的 `feat` 提交必须引用公开 GitHub issue；不要提交凭据、私有路径或内部标识。

## 许可证

[MIT](LICENSE)
