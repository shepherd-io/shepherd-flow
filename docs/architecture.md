# 架构总览

> Shepherd Flow 的架构地图：分层结构、模块职责、消息数据流与扩展点。
> **面向读者**：框架使用者与贡献者。**改代码前先读本文。**
> **相关文档**：[网关](design/gateway.md)、[流程引擎](design/flow-engine.md)、[技能系统](design/skills.md)、[会话与记忆](design/session-and-memory.md)

---

## 一、框架定位

Shepherd Flow 是一个**多平台、多 Profile、流程优先**的 Agent 框架：把「消息接入」「任务定义与追踪」「能力组织」「状态沉淀」「多智能体协作」「安全治理」统一在一个内核里。

五条设计取向：

1. **平台差异收敛在适配器**：飞书、CLI、智能体间通信（A2A）等平台的消息经统一网关进出，核心逻辑不感知平台细节
2. **Profile 是一等公民**：每个 agent profile 拥有独立配置、独立技能集、独立会话与记忆，共享同一套内核
3. **流程优先（Flow-first）**：需求被定义为可分配、可追踪的实体（Story / Phase / Task），而不是停留在对话里
4. **自进化**：记忆刻印、学习闭环与技能自举，让框架在使用中积累能力
5. **安全内建**：命令与路径守卫、风险审批、审计日志是内核能力，不是插件

---

## 二、分层架构

```
┌──────────────────────────────────────────────────────────────┐
│  接入层  gateway/                                             │
│  飞书适配器 · CLI 适配器 · A2A 适配器                          │
│  （统一 InboundMessage / SendResult，平台能力按方法存在协商）    │
└───────────────────────────┬──────────────────────────────────┘
                            │
┌───────────────────────────▼──────────────────────────────────┐
│  编排层  gateway/core · process · flow · cron                │
│  消息管线 · 上下文组装 · Agent 循环 · 流程引擎 · 定时调度        │
└───────────────────────────┬──────────────────────────────────┘
                            │
┌───────────────────────────▼──────────────────────────────────┐
│  能力层  skills · tools · providers · context                 │
│  技能加载与注入 · 内置工具 · 模型接入 · 上下文预算与压缩           │
└───────────────────────────┬──────────────────────────────────┘
                            │
┌───────────────────────────▼──────────────────────────────────┐
│  状态层  memory · learning · perception · migrations          │
│  刻印与记忆curator · 学习闭环 · 共享感知 · schema 演进            │
└───────────────────────────┬──────────────────────────────────┘
                            │
┌───────────────────────────▼──────────────────────────────────┐
│  治理层  security · approval                                  │
│  自身防护（命令/路径守卫） · 审批引擎 · 审计日志                   │
└──────────────────────────────────────────────────────────────┘
```

---

### 数据与持久化分层

运行时数据按**可恢复性**分三层，备份策略与之对应：

| 文件 | 内容 | 定位 |
|---|---|---|
| `memory.db` | 记忆、刻印、用户画像 | **核心资产**——不可丢失，需定期备份 |
| `flow.db` | 流程、Story、任务、审批 | 重要，但可依据会话与代码重建 |
| `runtime.db` | 运行时状态、统计、日志 | 可随时重建 |

**为什么按可恢复性分层**：备份成本应当与恢复价值匹配。若把「丢了无所谓」的运行时数据和「丢了就没了」的记忆数据放进同一套备份策略，结果要么备份过度、要么保护不足。

数据目录位置由环境变量解析（见[配置与实例管理](design/configuration.md)）。

---

## 三、模块地图

`framework-inventory.md` 是模块/工具/技能的代码快照（由 `shepherd inventory --refresh` 生成，代码是唯一事实源）。按职责分组：

### 接入与编排

- **`gateway/`** — 多平台消息进出。核心文件：`adapter_base.py`（`PlatformAdapter` 抽象契约）、`core.py`（`GatewayCore`、`SessionManager`、`ContextAssembler`）、`delivery.py`（`DeliveryEngine`）、各平台适配器
- **`gateway/flow_enforcer.py`** — 关键词触发的流程注入与领域检查清单
- **`gateway/post_loop_guard.py`** — Agent 循环后的产出守卫（含审计拦截）
- **`process/`** — 流程引擎：模板解析（`template.py`）、实例化（`instantiator.py`）、执行（`engine.py`）、审批（`approval.py`）、需求日志（`requirement_log.py`）
- **`flow/`** — Story / Phase / Task 数据层与进度报告（`db.py`、`templates.py`）
- **`flow/automation_*`** — 事件自动化（[设计](design/event-automation.md)）：规则模型 / 校验 / 事件目录 / 条件 DSL（`automation_rules.py`、`automation_condition.py`、`automation_events.py`、`automation_refs.py`）、runner 游标 / 租约 / 限流（`automation_runner.py`）、动作执行与自动化主体（`automation_exec.py`、`automation_principal.py`）、只读运维盘点 `automation_inventory`（`automation_doctor.py`，doctor F6 与 `shepherd automation status` 共用）
- **`kanban/`** — ⚠️ **已废弃**：任务看板实现（数据 / 调度 / 执行进程 / 工具面）保留在仓库中，但**从未接线到工具注册表**，数据表恒空。任务分派走 `flow/`（Story → Task）+ 牧笛通道。见 [看板协作](design/kanban-collaboration.md) 头部说明
- **`cron/`** — 定时调度与同步委派（`scheduler.py`、`delegate.py`）
- **`core/`** — Agent 循环与 LLM 调用（`loop.py`、`llm.py`）

### 能力

- **`skills/`** — 技能的加载、契约校验、冲突检测、上下文注入（`loader.py`、`contract_validator.py`、`injector.py`、`discoverer.py`、`flow_validator.py`）
- **`tools/`** — 内置工具与注册表（`registry.py`），含数据库查询、文件读写、搜索、记忆、技能管理、Story 系列工具、待办等
- **`providers/`** — 模型接入层：注册表（`_registry.py`）、各厂商适配器（`adapters.py`）、缓存监控（`cache_monitor.py`）
- **`context/`** — 上下文装配：构建器、Token 预算、压缩器、注入器、技能索引、不变式校验（`builder.py`、`budget.py`、`compressor.py`、`injector.py`、`skill_index.py`、`checker.py`）

### 状态与自进化

- **`memory/`** — 记忆刻印引擎：入库闸门（`gate.py`）、容量管理（`capacity.py`）、画像构建（`profile_builder.py`）、记忆整理（`curator.py`）、共享记忆（`shared.py`）、未读游标（`cursor.py`）
- **`learning/`** — 学习闭环：会话复盘（`curator_reflector.py`）、技能自动创建（`skill_autocreator.py`）、冲突与矛盾检测
- **`perception/`** — 共享上下文感知与能力路由：感知器、能力矩阵、调度器
- **`migrations/`** — 数据库 schema 演进脚本（SQL，追加快照式迁移）；执行前对补列/重命名做**语句级「无事可做」预检**（`migration_runner.py`：列已在、补列的表还没建出来、重命名已完成 ⇒ 跳过该语句 + WARN），使「版本化迁移」（新鲜安装的权威）与各模块的**幂等自愈**（如 `cron/storage.py::ensure_schema()`，生产库路径）可以任意顺序共存而不撞车，也让只加载了部分迁移的库（建表者还没跑）不被补列 DDL 打断；两本真源的一致性由静态守卫把关

### 治理与支撑

- **`security/`** — 自身防护（`self_guard.py`：命令/路径检查、流程模式、审批衔接）、角色（`roles.py`）、审批引擎与审计（`approval.py`、`audit.py`）
- **`approval/`** — 审批模块：引擎、适配器（含平台审批卡）、守卫
- **`profile_cli/`** — profile 与 curator 命令行子命令
- **`config_loader.py`** — 配置分层加载与默认值（`runtime.ack` 等）
- **`paths.py`** — 路径解析（框架不硬编码绝对路径，全部经此模块）

---

## 四、消息数据流

一条外部消息进入框架后的完整路径：

1. **接入**：平台适配器收到事件 → 构造 `InboundMessage` → 交给网关
2. **去重与投递**：按消息 ID 去重；入站消息在内存中标记 in-flight（处理完成后才落库，保证崩溃重启后平台重投不丢消息）
3. **即时命令分流**：`/` 开头的指令类消息由框架层直接处理并回复，不进入 Agent 循环
4. **收到回执**：按 `runtime.ack` 策略给出「已收到」反馈（表情 reaction 优先，失败降级文本，详见 [回执与状态](design/ack-and-status.md)）
5. **路由**：`AgentRouter` 按会话绑定与 Profile 规则选定目标 agent profile
6. **上下文组装**：`ContextAssembler` 装配系统提示、记忆注入、技能注入、历史与当前消息（受 Token 预算约束）
7. **Agent 循环**：`core/loop.py` 驱动模型调用与工具执行；产出经 `post_loop_guard` 校验
8. **投递**：`DeliveryEngine` 将结果按内容类型（纯文本 / Markdown）发送到原平台
9. **落库与状态**：标记处理完成；写入会话与记忆层

处理期间：钩子按「方法存在即启用」协商平台能力（见 [适配器契约](contracts/adapter-contract.md)）；长任务按固定间隔发送心跳提示。

---

## 五、扩展点

| 想扩展 | 做法 | 契约/入口 |
|---|---|---|
| 接入新平台 | 实现 `PlatformAdapter` 子类 | [contracts/adapter-contract.md](contracts/adapter-contract.md)（🚧） |
| 新增工具 | 注册到 `tools/registry.py` | 工具描述即模型可见的 schema |
| 新增技能 | 放入技能目录（Markdown 格式） | `skills/loader.py`、`skills/contract_validator.py` |
| 新增流程模板 | 定义 Story/Phase/Task 结构 | `flow/templates.py`、`process/template.py` |
| 新增模型厂商 | 实现 provider adapter | `providers/adapters.py` |
| 新增定时任务 | 声明式调度 | `cron/scheduler.py` |
| 新增事件自动化动作 | `register_action` 注册处理器（走命令层，不直接写表）+ 在自动化主体窄表加命令动作白名单 | `flow/automation_exec.py`、`flow/automation_principal.py`（[事件自动化](design/event-automation.md) §7.1） |

---

## 六、验证与自检

```bash
# 全量测试
python3 -m pytest tests/ -q

# 刷新模块/工具/技能库存清单（代码是唯一事实源）
shepherd inventory --refresh
```

`framework-inventory.md` 是生成物：代码变更后重跑生成器即可刷新，**不要手改**。

---

## 七、延伸阅读

- [回执与状态表达](design/ack-and-status.md) — 消息层的用户反馈机制
- [架构决策记录](ADR.md) — 关键设计决策及其理由
