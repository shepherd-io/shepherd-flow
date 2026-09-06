# Shepherd ☤ — 让流程生长的智能体框架

**中文 | [English](README.md)**

Shepherd（牧羊人）是一个会生长的智能体框架——流程是一等公民，它们会学习、分支、随每次运行而进化。

## 为什么选择 Shepherd

大多数智能体框架把工作流当作「写一次就完事」的代码。Shepherd 把它们当作**会进化的活技能**：

- **流程会生长**：每个工作流都是会从执行反馈中进化的技能
- **框架即智能体**：框架本身具身化为「牧羊人」（Muyangren），管理、引导、协调整个羊群
- **内置默契**：智能体共享 SQLite、共享记忆、信号层——协作天然流畅
- **Flow 优先**：13 个内置流程（开发/运维/修 bug/测试/审查...）按意图触发，不靠胶水代码

## 特性

- **技能系统**：知识型/能力型/流程型三层契约 + ProcessEngine 驱动执行
- **记忆引擎**：短期/衰减/长期三层记忆 + 刻印提取
- **Flow Enforcer**：基于意图的工作流触发 + 领域检查清单（前端/后端/性能/并发/数据）
- **审批引擎**：P0/P1/P2 风险分级敏感操作 + 飞书授权卡
- **SelfGuard**：工具层自重启/自修改防护
- **Story 生命周期**：`done ≠ archived` 语义，显式归档 + 切换前确认
- **中英双语本地化**：en.yaml / zh.yaml 双基准 + CI 同步校验
- **多平台网关**：飞书 / CLI / 牧笛（A2A 消息）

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
python -m shepherd.locales check   # 中英双语同步校验
npx jscpd src --baseline-from-ref origin/main --fail-on-new-clones 3   # 查重预检（改动 src/ 时跑）
```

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

流程 = **流程型技能**（SKILL.md 带 `shepherd_category: process`），由 Flow Enforcer 按意图触发。内置流程：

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
- `kanban-create-task-flow` — 创建跨智能体看板任务
- `code-review-flow` — 代码审查清单

用 `create-flow` 创建你自己的流程。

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
