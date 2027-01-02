# Shepherd Flow 文档

> 面向框架使用者与贡献者的**文档索引与写作规范**。本文件不是项目总 README —— 项目门面、快速开始与安装见 [../README.md](../README.md)；协作流与工程硬约束见 [../AGENTS.md](../AGENTS.md) 与 [../CONTRIBUTING.md](../CONTRIBUTING.md)。第一次读文档请从 [架构总览](architecture.md) 开始。

## 文档类型

- **总览**：架构地图与开发指南（本目录）
- **设计** `design/`：框架机制的设计说明（机制是什么、为什么这样设计、在哪里验证）
- **契约** `contracts/`：接口与协议契约（扩展框架时的对接规范）
- **安全** `security/`：安全模型与防护机制
- **复盘** `postmortem/`：事故根因、修复与防复发
- **维护** `maintenance/`：仓库级策略（提交历史规则等）
- **Runbook** `runbooks/`：需要按步骤执行的运维动作（切换 / 回滚 / 观察期判据）
- **发布说明** `releases/`：每个版本的能力说明、配置增补与升级步骤（当前 [releases/v0.10.0.md](releases/v0.10.0.md)；上一版 [releases/v0.9.3.md](releases/v0.9.3.md)）
- **决策** [ADR.md](ADR.md)：架构决策记录（Architecture Decision Records）——**一文件一决策 + 索引**（条目在 `docs/adr/ADR-<ID>-<slug>.md`，`ADR.md` 是索引与写作规范）

## 推荐阅读顺序

1. [architecture.md](architecture.md) — 分层、模块地图、消息数据流
2. [design/gateway.md](design/gateway.md) — 消息如何进出框架
3. [design/message-reliability.md](design/message-reliability.md) — 消息不丢、不重、不乱序；忙碌时可注入（steering）、可显式中断（interrupt）
4. [design/flow-engine.md](design/flow-engine.md) — 任务如何被定义、分配、追踪
5. [design/skills.md](design/skills.md) — 能力如何被组织与注入
6. [design/business-line.md](design/business-line.md) — 业务线：类型与实例的分层、装配解析、命中消歧与统计成长闭环
7. [design/tool-system.md](design/tool-system.md) — 工具如何定义、授权、执行与追溯（并发分组见 [design/tool-call-scheduling.md](design/tool-call-scheduling.md)）
8. [design/core-loop.md](design/core-loop.md) — 核心循环与上下文完整性（配对不变量）
9. [design/coding-flow.md](design/coding-flow.md) — 编码流程与写码哲学
10. [design/ack-and-status.md](design/ack-and-status.md) — 消息回执与状态表达
11. [design/session-and-memory.md](design/session-and-memory.md) — 会话、上下文与记忆
12. [design/memory-write-channel.md](design/memory-write-channel.md) — Agent 的自我长期记忆（写入通道 / 注入保障 / 容量闸）
13. [design/kanban-collaboration.md](design/kanban-collaboration.md) — 多智能体协作（⚠️ **已废弃**：看板未接线；任务派发走 Story → Task → 牧笛，见 [design/flow-engine.md](design/flow-engine.md)）
14. [design/perception.md](design/perception.md) — 跨智能体的相关信息分发
15. [design/scheduling.md](design/scheduling.md) — 定时与自主调度（周期任务 / 委派）；任务级时间上限 `until` 与可配置的 `max_runs` 上限见 [design/cron-time-bounds.md](design/cron-time-bounds.md)
16. [design/learning-loop.md](design/learning-loop.md) — 从执行中沉淀能力（冲突 / 自举 / 复盘）
17. [design/review-agent.md](design/review-agent.md) — 独立审查智能体（补记忆 / 改技能）
18. [design/approval.md](design/approval.md) — 审批与风险分级
19. [design/i18n.md](design/i18n.md) — 双语与本地化
20. [design/configuration.md](design/configuration.md) — 配置与实例管理（五层配置 / 校验 / 预设）（0.7.3 起内置能力技能 `model-config-guide` 给 agent 侧 model / provider 速查，判据仍以本文为准）
21. [security/self-guard.md](security/self-guard.md) — 自我防护与审批
22. [security/git-destructive-gate.md](security/git-destructive-gate.md) — 丢弃 / 销毁类 git 闸门（别把工作弄没）
23. [contracts/adapter-contract.md](contracts/adapter-contract.md) — 适配器契约（平台 + 模型 Provider）
24. [contracts/a2a-contract.md](contracts/a2a-contract.md) — 智能体间通信契约
25. [design/flute-adapter.md](design/flute-adapter.md) — 牧笛平台适配器：投递归属（收尾归框架、模型只声明）
26. [ADR.md](ADR.md) — 关键决策及其权衡（索引 + 写作规范；条目在 [`docs/adr/`](adr/)，一文件一决策、稳定 ID）
27. [design/bundled-runtime.md](design/bundled-runtime.md) — 内置运行时（已实现）：解释器与依赖随包分发，安装不再依赖联网；§13 是**依赖契约**（只承诺运行期闭包 + `doctor --deps` 验证入口）
28. [design/provider-endpoint.md](design/provider-endpoint.md) — 模型端点可配置：自建 / 第三方 base URL 与接口方言
29. [design/account-identity.md](design/account-identity.md) — 智能体独立 ID（16 位）与主子关系：身份、寻址、注册与迁移（0.7.3 已落地全局身份目录 `GET /v1/identities` 与 `last_seen_at`，见 §6.3 / §6.4）
30. [design/unified-uid.md](design/unified-uid.md) — 统一身份：内核铸币与渠道绑定（人 / 智能体同一账本，渠道 ID 只做绑定）
31. [design/web-chat-multi-agent.md](design/web-chat-multi-agent.md) — 网页聊天多智能体入口：以牧笛客户端身份收发，联系人=活 agent，会话按 seq 增量
32. [design/embed-chat.md](design/embed-chat.md) — 可嵌入对话窗：iframe + 租户签名令牌，工作台只提供入口
33. [runbooks/identity-rollout.md](runbooks/identity-rollout.md) — 身份迁移切换：先服务端后客户端、观察期阈值、单 profile 回滚
34. [runbooks/identity-uid-cutover.md](runbooks/identity-uid-cutover.md) — 渠道入口改 uid 上线/回滚：备份 → 建账本 → 升牧笛表 → 切流 → 双读观察 → 收敛
35. [runbooks/upgrade.md](runbooks/upgrade.md) — 装过之后怎么更新：内核 / 牧笛 / 扩展壳 / 适配器四块分开升，含验收与回滚
36. [runbooks/git-hooks.md](runbooks/git-hooks.md) — 把红线检查挂成 pre-push：装一次，之后漏跑不再可能
37. [postmortem/](postmortem/) — 事故复盘与防复发
38. [design/llm-upstream-retry.md](design/llm-upstream-retry.md) — 模型上游错误分类、有界重试与 `model.fallback` 模型链
39. [design/approval-identity.md](design/approval-identity.md) — 审批人规范身份与旧数据修复（0.8.0 · #405 设计）：显式身份链接 `identity_links`、`decided_by_uid` 双键、审批驱动写入归 canonical uid、旧归属清点与修复命令（0.8.0 已落地 M1–M4，迁移 071）
40. [design/approval-scope.md](design/approval-scope.md) — 审批作用域 once / session / always（0.8.0 · #213 设计）：闭集可记忆类别、模式键归一化、`approval_grants` 账本与 30 天 TTL、卡片按钮与回调、撤销 CLI、失败语义与安全测试（0.8.0 已落地 M1–M4，迁移 072）
41. [design/profile-registry.md](design/profile-registry.md) — Profile 元数据唯一真源与派生索引（0.8.0 · #102 设计）：真源 `profiles/<id>/profile.yaml`、唯一派生索引 `memory.db::profile_registry`、`registry rebuild` 唯一写手、`registry.db` / `data/registry.db` 退役、`display_name` / `db_query` / 能力矩阵声明源收敛（0.8.0 已落地 M1–M5）
42. [design/terminal-alternatives.md](design/terminal-alternatives.md) — terminal 的分类与替代工具（0.8.0 · #232 设计）：可复算的调用分类法与形状信号、只读替代工具契约（`list_dir` / `search_files` 参数补齐 / 只读 `git`）、优先级与「不做」清单、与 #170 的分工与成功度量（0.8.0 已落地 M1–M4；M5 采纳报告待发布后）
43. [design/learning-review-evidence.md](design/learning-review-evidence.md) — 学习审查：基于证据的改进决策（0.8.0 · #134 设计）：信号识别与观测去重、偏好/意图 vs 行为断言验证、证据引用/反例/版本/复查条件、价值评估只排序、scoped memory / skill / KB / task record / check 归属边界、比较后六动作（create/update/merge/reference/supersede/decline）、隐私可见范围、结果追踪与抑制、灰度回滚与 M1–M6 拆解（0.8.0 已落地 M1–M5，缺省关；M6 应用桥不在 0.8.0）
44. [design/agents-md.md](design/agents-md.md) — 团队规范 `AGENTS.md`：五个发现域（instance / profile / repo / nested / project）、管理员层高于仓库层、64/128 KiB 预算按优先级分配（0.8.0 · #296 设计：项目层接上线 + 仓库 / 嵌套发现；0.8.0 已落地 M1–M4）
45. [design/adr-stable-id.md](design/adr-stable-id.md) — ADR 稳定 ID（`ADR-A001`…`Z999`，4 字符宽）与一文件一决策（0.8.0 · #339 设计）：`docs/adr/ADR-<ID>-<slug>.md`、ID 冻结与进位规则、取代链（`Supersedes` / `Superseded by` / `Related`）、最老优先确定性迁移与 mapping、`scripts/adr.py`（`next` / `check` / `index` / `migrate`）、`check-docs.sh` [D] 改写、`docs/ADR.md` 退役为索引（0.8.0 已落地 M1–M5，111 条迁移）
46. [design/workflow-policy-clone-rebind.md](design/workflow-policy-clone-rebind.md) — workflow 策略克隆与存量 Issue 重绑（0.8.2 · #511 设计）：`POST /v1/workflow/policies/{policyKey}/clone`（源在路径、`If-Match: rev=0`、忠实拷贝 14 条迁移边 + 16 条角色行、坏源 fail closed）与 `POST /v1/workflow/policies/{policyKey}/rebind-issues`（两种选择器：`issue_ids` ≤500 或 `project_id + from_policy_key` + 过滤；可迁判据 = 当前状态 ∈ 目标策略可达节点集，与 `validate_reachability` 同一支；跳过并报告 vs 整批拒绝的判定表；单事务 + 行级 revision CAS；权限逐项目 `workflow:manage`）、绑定漂移块 `existing_issues`（派生不落库，`PUT` / `GET` 同形）、审计（`workflow.policy_changed` 带 `operation="clone"` / 每 Issue 一条 `issue.workflow_policy_changed`）、CLI `shepherd workflow policy clone|rebind-issues`、零迁移与 M1 / M2 拆分
47. [design/memory-retrieval-governance.md](design/memory-retrieval-governance.md) — memory 检索与治理（0.8.2 · #534–#538 评估设计）：常驻注入 + 按需召回两级读模型、`memory_search` v1（`own`/`shared` 两档 scope、caller 绑定、内容只读——0.8.3 起命中后使用计量写 `last_accessed`、有界输出）、注入块截断指针行、注入 token 预算与最坏上界守卫、`update_evidence` 重置衰减钟；冲突/去重/forget、FTS5、`last_accessed` 排序语义与 `user_profiles` 画像接线只定稿或留后续（0.8.2 纳入 M1a–M1c，零迁移 / 零新配置键；0.9.0 M4 落地 `fact_store`：search/probe/related/history/entities + feedback/keywords/add/update/forget；M5 逐轮 prefetch（Zone 3 事实块，默认 5 条 / 500 token）、M6 周整理 compaction 折成 pattern 行（默认关）、M7 到期扫描归档、M8 lineage 级联与边守卫，落地记录见 §7.9–§7.14）
48. [design/cron-time-bounds.md](design/cron-time-bounds.md) — cron 时间上限 `until` 与可配置 `max_runs` 上限（0.8.2 · #521 设计）：次数 + 日期两个维度「先到先停」、到期 `stop_reason='expired'` 与通知、`update` 只收紧 / `renew kind=until` 人类批准推后、`revoke` 按 `base_until` 重算、`tools.cron.max_runs_limit` 配置键与迁移 038（0.8.2 已落地 M1–M3）

## 对外接口与状态完整性

面向「把 Story/Flow 通过接口开放出去」的一组文档。**只读读面已实现（部署件见 `deploy/` 与 [api-deploy.md](api-deploy.md)）；写面仍在设计阶段**。

- [design/notify-bridge.md](design/notify-bridge.md) — 通知桥：事件白名单、收件人判定、游标与重试、应用身份
- [design/db-issue-refactor.md](design/db-issue-refactor.md) — Issue 数据模型三步整改（project 列 / 组件改名 / 表改名）（0.7.3 · #268 已落地：`parent_issue_id` 重挂 / 清空与 Issue 列表原生过滤）
- [design/glossary.md](design/glossary.md) — 术语唯一真源：Issue / type=story|bug / Task / Phase，旧名映射与禁用词
- [design/access-and-membership.md](design/access-and-membership.md) — 接入补口：成员与首 owner 初始化、门户短票交换、身份只读查询、外部身份只读解析、交付提交即冻结（0.7.2 已落地项目范围枚举；0.7.3 补全全局身份目录 §3.3）
- [design/agent-enrollment.md](design/agent-enrollment.md) — 智能体自助注册：可信 issuer 断言（HS256 compact JWT、TTL ≤120s、进程内 jti 防重放）→ 同一事务建身份+映射（幂等、不合并、不复活）→ 绑定前 bootstrap 凭据 → bootstrap 最小权限路径 / 绑定后短票换取 / 撤销回收 → MCP 侧新旧映射双向解析与端到端示例
- [design/email-invitations.md](design/email-invitations.md) — 邮箱预置与首次登录认领：邀请表（pending → claimed）、CLI 导入/撤销/补偿、嵌入令牌的 email / email_verified claim、跨库 saga 与 reconcile
- [design/agent-ownership.md](design/agent-ownership.md) — 智能体归属绑定（P0 + P1a/P1b/P1c + P2a/P2b/P3 + P5a 已实现；P4 门户与 P5b 授权管理入口不在内核交付范围，集成方基于 API 自建）：`agent_ownership` / 请求 / 审计 / 授权四张表、request → confirm → revoke 状态机与 revision 版本线、17 项授权清单与「写隐含读」、领域层幂等与失败码、六级核验链的归属级与授权级（`X-Shepherd-Acting-As` + owner 天花板）、运维 CLI（含默认授权回填）、申请 / 查询 / 确认 / 拒绝 / 撤销 / owner 反查七个 HTTP 端点与「只给申请开 bootstrap 例外」的裁定、写路径的条件更新（`revision_conflict`）与快照导入边界
- [design/mcp-access.md](design/mcp-access.md) — MCP 接入层：牧笛身份 → 内核 uid 双向映射（旧 `flute/default` 与自助注册 `issuer:tenant/agent` 兼容）、21 个 canonical 工具 + 2 个 deprecated aliases、幂等与错误语义
- [design/mcp-client.md](design/mcp-client.md) — MCP 客户端：per-profile `mcp.servers` 配置（stdio / streamable-http / sse、`${VAR}` 插值、凭据只写引用）、`MCPManager` 按需生命周期（懒连接 → ready → idle → closed、run 租约、idle TTL）、配置指纹缓存、工具注册与策略接线（`mcp__<server>__<tool>` 命名、`readOnlyHint` → 审批链、仅 AGENT 身份、loop/kernel 同一装配 helper）、SSE/OAuth/utility 工具、错误与超时翻译、安全边界、端到端验收对照
- [design/api-and-state-integrity.md](design/api-and-state-integrity.md) — 权威边界、身份四级判定、领取与租约、交付与独立验收、发布门禁、风险取舍
- [design/takeover.md](design/takeover.md) — 接管安全：租约过期 ≠ 进程停止（前置检查 `takeover_unconfirmed` / 静默窗口 / 工作区标识 / 服务端能力边界）
- [design/release-gate.md](design/release-gate.md) — 门禁 fail-closed 细则：判不了 = 不放行（`check_error`）、三种「判不了」的处置、可观测性与 doctor F4
- [contracts/release-gate.md](contracts/release-gate.md) — 门禁契约：release_gate / gate_token / 触发器兜底 / 代码托管钩子契约
- [contracts/api-v1.yaml](contracts/api-v1.yaml) — 对外 API v1（OpenAPI 3.1，203 个操作；0.8.2 新增拒绝审计读面与 #511 策略克隆 / 存量 Issue 重绑操作；0.8.3 新增 #434 M1 late-verdicts 端点；0.9.0 无新增操作，仅 `info.version` → 0.9.0；0.9.1 新增 `POST /v1/identities` 身份开通端点与两个 owner key 端点 `POST /v1/agents/{agentUid}/keys`、`POST /v1/agents/{agentUid}/keys/rotate`，`info.version` → 0.9.1；0.9.2 无新增操作，仅 `info.version` → 0.9.2；0.9.3 无新增操作，仅 `info.version` → 0.9.3；0.10.0 无新增操作，仅 `info.version` → 0.10.0，新增的 cron validate / dry_run / run_once 是 agent tool 动作不是 HTTP 操作）
- [contracts/state-integrity-schema.sql](contracts/state-integrity-schema.sql) — **历史基线（023）**：Issue 化重构前落地的核心层增量，表/列名已由运行时迁移改为 `issues` / `issue_id`；当前 schema 以 `flow/db.py::ensure_schema()` 为准
- [contracts/release-gate-schema.sql](contracts/release-gate-schema.sql) — **历史基线（024）**：门禁层（`gate_policy` 空表时完全不生效），表/列名同上已 Issue 化
- [api-deploy.md](api-deploy.md) — 部署只读接口：独立用户 + 只读 `flow.db` + 内网反代（权限台账 / `/ready` 排障 / 回滚）

## 工作项模型与运行时扩展

- [design/lifecycle-and-execution-flow.md](design/lifecycle-and-execution-flow.md) — 生命周期与执行 Flow：状态机独立版本化、Flow 管步骤/检查点/拆解、进入执行后恰好一个主 Flow + 按作用域挂 Sub Flow、联调验收 Gate、绑定 issue/phase/task、个人/协作完成模式、归档生命周期、任务四态
- [design/work-item-status-and-roles.md](design/work-item-status-and-roles.md) — 默认生命周期版本的八种状态、角色、当前负责人与迁移；联调验收是 Flow Gate，完成确认是状态迁移，二者不是独立 Task
- [design/issue-assigned-and-request-audit.md](design/issue-assigned-and-request-audit.md) — 0.8.2 · #540 / #541 评估设计：issue 层 `assigned` 状态（持久化投影 + 唯一写手、第 8 个内置状态与两条策略边、迁移 073 与回填、触发点表）与业务冲突 4xx 拒绝审计（`api_audit.db` 新表 `api_rejections`、`X-Request-Id` 可反查、保留与读面权限、性能口径）
- [design/flow-binding-roles.md](design/flow-binding-roles.md) — 绑定主次模型（阶段 1 已落地）：`binding_role` / `scope_kind` / `state` / `origin` 六列、legacy 回填、两条部分唯一索引、`get_primary_flow` 唯一读口，含现状审计与人工消歧步骤
- [design/flow-phase-graph.md](design/flow-phase-graph.md) — 阶段图（阶段 3 已落地）：`flow_phase_edges` 显式边、`depends_on` 无环参与解锁 / `rework` 允许有环、拓扑序推导阶段状态、任务依赖的 `blocked` 派生态与旧库 `sequence` 兼容
- [design/project-roles-and-kb.md](design/project-roles-and-kb.md) — 项目角色 × 智能体（`conversation` / `answer` / `curator`，priority 取用、`answer` 回落、`curator` 空 ⇒ None）与项目知识库元数据（`project_kb` 单值主键、repo_path 绝对路径或空），含 DDL 双写纪律与老库自愈口径
- [design/project-kb-scaffold.md](design/project-kb-scaffold.md) — 项目知识库脚手架：一键建 `projects/<id>/knowledge/`（独立 git 仓库 + 独立 vault）、脚手架文件、父仓库忽略、`project_kb` 绑定，含确认门、幂等与失败回滚三条不变量
- [design/project-kb-search.md](design/project-kb-search.md) — 项目知识库检索：检索协议（PROJECT.md → facts.yaml → 全文检索 → 顺链接读原文）、ripgrep `--json` 解析与 2 秒超时、rg 缺失降级扫描、`PROJECT.md` 2k token 硬上限、`facts.yaml` 结构化，含「引用必须带路径」与不引入向量索引的理由（0.7.3 · #255：`knowledge` 的 `project` 接受内部 id / `project_key` / 项目名，唯一解析点 `flow/projects.py::resolve_project_ref`）
- [design/project-kb-inbox-curator.md](design/project-kb-inbox-curator.md) — 项目知识库收件箱与整理者：`inbox/` 提交模板与状态机（`proposed → accepted → merged / rejected`）、指纹去重、六件事（去重 / 分类 / 提炼 / 挂链 / 裁决 / 巡检）、触发判据与 `.curator.lock` 互斥、无整理者只进不出（不兜底），以及 `PROJECT.md` 追加失败逐字回滚
- [design/kb-rollout-canary.md](design/kb-rollout-canary.md) — 项目知识库灰度：四个开关（`projects.enabled` / `knowledge.enabled` / `curator.enabled` / `gateway.topic_sync.enabled`，默认全关）、受门禁入口（关 = 不建目录 / 不检索 / 不整理）、指标口径（同步耗时 / 飞书 API 失败率 / truncated / inbox 积压 / 检索 p95 / `topic_sync.disabled_by_permission`）、单群灰度顺序与 < 5 分钟回滚程序
- [design/project-binding.md](design/project-binding.md) — 群 → 项目绑定（runtime.db `project_groups`，一群一项目、`bound_by` 必填、解析失败 ⇒ None）：`bind_project` 工具的 owner/白名单判据、每消息上下文注入、审计复用 `decision_audit`，含迁移与运行时自愈 DDL 双写纪律
- [design/version-and-sprint.md](design/version-and-sprint.md) — 版本与 Sprint 实体、Issue 关联、Task 继承与上线顺序（Sprint 第一版 0.7.2 已落地：迁移 070、八条路由、`sprint_mode` 项目开关、`sprint_id` 列表过滤与五条自动化事件）
- [design/custom-fields.md](design/custom-fields.md) — 自定义字段 v3（0.7.1 · #260 + #442 设计基线，2026-12-27 用户裁定）：**全局定义目录** `field_defs`（一份词表，无 `project_id`）+ **项目选择** `project_field_selections` / `project_field_selection_items`（Issue / Task 专属，默认 `selected` 空显式 opt-in，`mode=all` 显式全量）+ `field_values`（含 `source`）/ `field_events` 五表与迁移 068、legacy `project_field_defs` 按 key 全局合并（同 key 语义冲突 fail-closed）、11 种值类型与类型化索引、操作符 / 列表过滤 / 单排序键与 cursor scope（只对已选字段）、`required_at` 绑定迁移 effect（identity 强制 `none`）、权限（全局定义 `workflow:manage` / 项目选择 `workflow:manage` + 项目角色 / `field_in_use` 移除保护）与幂等 / 并发、与事件自动化的读写闭环（值事件带 `source` / `custom_fields` 投影叠加项目选择 / `issue.custom_fields.<key>` 与 `task.custom_fields.<key>` 条件路径 / `set_custom_field` / `custom_field_enabled(project_id, key, entity_type)` / 全局归档跨项目冲突 409）、#442 identity 全局属性（`public|project|managers`、`source` 优先级 `idp-sync > manual > api`、`identity.attribute_changed` 不进 trigger；**§九 = Stage 2 设计定稿**：可见性判定矩阵含 SQL、写权 × `source` 推导（本人 / active owner ⇒ `manual`；`app_profiles.scopes` 的 `identity:attributes:sync` ⇒ `idp-sync`、`identity:attributes:write` ⇒ `api`）、低源一律 409 `attribute_source_conflict`（同值也 409）、`platform-admin` override 只在进程内 CLI（HTTP `override: true` ⇒ 403 `platform_admin_required`）、契约已销账：1 path / 2 操作已落地（M6）、**不需要迁移 069**、M6 验收清单）、D1 → M1–M6 交付拆解与验收标准
- [design/agent-hooks.md](design/agent-hooks.md) — 内核工具钩子（v1）：管理员注册表 + Profile 只选 id/matcher、`pre_tool_call` 守卫与 `post_tool_call` 审计、fail_closed/fail_open、进程组超时清理与只记摘要的审计表
- [design/agent-branches.md](design/agent-branches.md) — 子智能体分支与可恢复运行（0.3.0 · S0–S2f 已落地）：七张新表（分支 / 运行 / 尝试 / 检查点 / 副作用 / 事件 / 合并）、`delivery_manifests` 与 `acceptance_tasks` 两表泛化（整表重建）、DDL 双写与 `ensure_schema()` 老库自愈、repository 层的 CAS 与 append-only 约束、分支/运行/恢复/路线/上下文/环境/观测/消息/handoff/验收/返工/合回/放弃/审计面与 Story 解绑归档守卫
- [design/event-automation.md](design/event-automation.md) — 事件自动化（0.7.0）：项目级「事件 → 条件 → 动作」规则的数据模型（迁移 067）、v1 事件目录与规范化信封、条件 DSL 与 fail-closed 求值、动作闭集与参数 schema（0.7.1 起含 `set_custom_field` 共七个）、配置校验与错误码；规则是 0.6 workflow 配置的上层消费者，不改状态 / 角色 / 迁移语义；0.7.1 增补（#260 自定义字段 v3 · M4 已落地）：`issue.custom_fields.<key>` 与 `task.custom_fields.<key>` 条件投影按「`applies_to` + 本项目字段选择」（错配 / 未选按未启用 / 缺失）、`issue.custom_field_changed` / `task.custom_field_changed` 事件（payload 带 `source`）、`set_custom_field` 动作（按落点实体校验 `applies_to` 且校验已选、`source=automation`）、refs / doctor F6 按「全局 `field_defs` + 项目选择 + 实体类型」判启用（`custom_field_enabled(project_id, key, entity_type)`）、全局字段归档跨全部项目扫描冲突 409、选择收窄不自动禁规则（`unavailable_references` / doctor + 运行期 fail-closed）、identity 属性不进 trigger 目录
- [design/migration-baseline.md](design/migration-baseline.md) — 迁移支持基线：产品 schema 号 = 迁移目录最大号（不是 memory 账本）、四态只读检测（fresh / supported / unsupported / unknown）、0.2.0 标记与 0.3.x 结构、043/049 冻结快照与生成命令
- [design/workflow-policy-clone-rebind.md](design/workflow-policy-clone-rebind.md) — workflow 策略克隆与存量 Issue 重绑（0.8.2 · #511 设计）：策略矩阵是数据之后的两条显式通道 —— 克隆一个策略与把存量 Issue 改绑到目标策略（选择器二选一、可迁判据与 `validate_reachability` 同源、跳过并报告 vs 整批拒绝、单事务 + 行级 CAS、逐项目权限、`existing_issues` 绑定漂移块、审计事件、零迁移与 M1 / M2 拆分）

## 文档 ↔ 代码映射

| 文档 | 对应源码 |
|---|---|
| [architecture.md](architecture.md) | `src/shepherd/`（全模块） |
| [design/gateway.md](design/gateway.md) | `src/shepherd/gateway/`、`src/shepherd/readiness.py` |
| [design/message-reliability.md](design/message-reliability.md) | `src/shepherd/gateway/run_feishu.py`、`core.py`、`router.py`、`turn_journal.py`、`src/shepherd/migrations-runtime/034_turn_journal.sql` |
| [design/approval.md](design/approval.md) | `src/shepherd/security/approval.py`、`src/shepherd/approval/` |
| [design/approval-identity.md](design/approval-identity.md) | `src/shepherd/approval/`、`src/shepherd/identity_store.py`、`src/shepherd/gateway/run_feishu.py`、`src/shepherd/gateway/people_lookup.py`、`src/shepherd/tools/project_tool.py`、`src/shepherd/flow/authz.py` |
| [design/approval-scope.md](design/approval-scope.md) | `src/shepherd/approval/engine.py`、`src/shepherd/security/self_guard.py`、`src/shepherd/approval/adapters.py`、`src/shepherd/gateway/run_feishu.py`、`src/shepherd/approval/guard.py` |
| [design/profile-registry.md](design/profile-registry.md) | `src/shepherd/profile_files.py`、`src/shepherd/profile_index.py`、`src/shepherd/profile_cli/`、`src/shepherd/flow/avatar.py`、`src/shepherd/perception/capability_matrix.py`、`src/shepherd/tools/db_query.py`、`src/shepherd/identity.py`、`src/shepherd/config_loader.py`、`src/shepherd/config_schema.py` |
| [design/terminal-alternatives.md](design/terminal-alternatives.md) | `src/shepherd/tools/search_tool.py`、`src/shepherd/tools/list_dir.py`、`src/shepherd/tools/git_tool.py`、`src/shepherd/tools/tool_limits.py`、`src/shepherd/tools/concurrency.py`、`src/shepherd/tools/tool_policy.py`、`src/shepherd/core/loop.py`、`src/shepherd/security/self_guard.py`、`scripts/tool_visibility_snapshot.py`、`scripts/tool_call_audit.py` |
| [design/learning-review-evidence.md](design/learning-review-evidence.md) | `src/shepherd/learning/`、`src/shepherd/gateway/learning_task.py`、`src/shepherd/gateway/review_agent.py`、`src/shepherd/gateway/review_insight_inbox.py`、`src/shepherd/memory_backend.py`、`src/shepherd/tools/remember.py`、`src/shepherd/knowledge/inbox.py` |
| [design/adr-stable-id.md](design/adr-stable-id.md) | `scripts/check-docs.sh`、`scripts/adr.py`、`tests/test_adr_tool.py`、`.github/workflows/docs-check.yml`、`.githooks/pre-push`、`.githooks/pre-commit` |
| [design/flow-engine.md](design/flow-engine.md) | `src/shepherd/process/`、`src/shepherd/flow/` |
| [design/migration-baseline.md](design/migration-baseline.md) | `src/shepherd/schema_baseline.py`、`scripts/dump-flow-schema-snapshot.py`、`scripts/flow-db-migration-audit-001.py`、`scripts/flow-db-upgrade-reverify.py`、`tests/fixtures/flow_schema/`、`tests/test_migration_upgrade_window.py` |
| [design/notify-bridge.md](design/notify-bridge.md) | `src/shepherd/notify/` |
| [design/db-issue-refactor.md](design/db-issue-refactor.md) | `src/shepherd/flow/db.py`、`src/shepherd/flow/projects.py` |
| [design/glossary.md](design/glossary.md) | `src/shepherd/flow/issues.py`、`docs/contracts/api-v1.yaml` |
| [design/work-item-status-and-roles.md](design/work-item-status-and-roles.md) | `src/shepherd/flow/commands.py`、`src/shepherd/flow/db.py`、`src/shepherd/flow/task_lifecycle.py`、`src/shepherd/api/reads.py`、`src/shepherd/migrations/051_issue_first_owner.sql`、`src/shepherd/migrations/052_task_key.sql`、`src/shepherd/migrations/053_task_lifecycle.sql` |
| [design/workflow-policy-clone-rebind.md](design/workflow-policy-clone-rebind.md) | `src/shepherd/flow/commands.py`、`src/shepherd/flow/workflow_config.py`、`src/shepherd/flow/status_policy.py`、`src/shepherd/api/app.py`、`src/shepherd/cli.py`、`src/shepherd/migrations/062_workflow_foundation.sql` |
| [design/issue-assigned-and-request-audit.md](design/issue-assigned-and-request-audit.md) | `src/shepherd/flow/commands.py`、`src/shepherd/flow/status_policy.py`、`src/shepherd/flow/lifecycle_actions.py`、`src/shepherd/flow/completion.py`、`src/shepherd/flow/workflow_config.py`、`src/shepherd/flow/db.py`、`src/shepherd/api/app.py`、`src/shepherd/api/audit.py`、`src/shepherd/api/reads.py`、`src/shepherd/api/status_semantics.py`、`src/shepherd/migrations/062_workflow_foundation.sql` |
| [design/lifecycle-and-execution-flow.md](design/lifecycle-and-execution-flow.md) | `src/shepherd/flow/db.py`、`src/shepherd/flow/commands.py`、`src/shepherd/flow/gate_results.py`、`src/shepherd/api/reads.py` |
| [design/flow-binding-roles.md](design/flow-binding-roles.md) | `src/shepherd/flow/db.py`、`src/shepherd/flow/commands.py`、`src/shepherd/flow/authz.py`、`src/shepherd/api/reads.py` |
| [design/event-automation.md](design/event-automation.md) | `src/shepherd/flow/automation_events.py`、`src/shepherd/flow/automation_condition.py`、`src/shepherd/flow/automation_actions.py`、`src/shepherd/flow/automation_rules.py`、`src/shepherd/flow/automation_refs.py`、`src/shepherd/flow/automation_errors.py`、`src/shepherd/flow/db.py`、`src/shepherd/migrations/067_automation_foundation.sql` |
| [design/flow-phase-graph.md](design/flow-phase-graph.md) | `src/shepherd/flow/phase_graph.py`、`src/shepherd/flow/templates.py`、`src/shepherd/migrations/037_flow_phase_edges.sql`、`src/shepherd/migrations/038_flow_gate_results.sql` |
| [design/project-roles-and-kb.md](design/project-roles-and-kb.md) | `src/shepherd/flow/project_store.py`、`src/shepherd/flow/db.py`、`src/shepherd/migrations/039_project_roles.sql` |
| [design/project-kb-scaffold.md](design/project-kb-scaffold.md) | `src/shepherd/knowledge/scaffold.py`、`src/shepherd/paths.py` |
| [design/project-kb-search.md](design/project-kb-search.md) | `src/shepherd/knowledge/search.py` |
| [design/project-kb-inbox-curator.md](design/project-kb-inbox-curator.md) | `src/shepherd/knowledge/inbox.py`、`src/shepherd/knowledge/curator.py`、`src/shepherd/config_loader.py`（`curator.agent` 默认值） |
| [design/project-binding.md](design/project-binding.md) | `src/shepherd/gateway/project_binding.py`、`src/shepherd/gateway/tools/project_admin.py`、`src/shepherd/migrations-runtime/029_project_groups.sql`、`src/shepherd/gateway/run_feishu.py` |
| [design/version-and-sprint.md](design/version-and-sprint.md) | `src/shepherd/flow/db.py`、`src/shepherd/flow/commands.py`、`src/shepherd/flow/sprints.py`、`src/shepherd/api/reads.py`、`src/shepherd/api/app.py`、`src/shepherd/migrations/070_project_sprints.sql` |
| [design/custom-fields.md](design/custom-fields.md) | `src/shepherd/flow/db.py`、`src/shepherd/flow/custom_fields.py`、`src/shepherd/flow/identity_attributes.py`、`src/shepherd/migrations/068_custom_fields.sql`、`src/shepherd/flow/commands.py`、`src/shepherd/flow/field_query.py`、`src/shepherd/flow/automation_context.py`、`src/shepherd/flow/automation_refs.py`、`src/shepherd/flow/automation_doctor.py`、`src/shepherd/flow/automation_actions.py`、`src/shepherd/flow/automation_events.py`、`src/shepherd/flow/automation_principal.py` |
| [design/agent-hooks.md](design/agent-hooks.md) | `src/shepherd/core/hooks.py`、`src/shepherd/core/loop.py`、`src/shepherd/security/audit.py`、`src/shepherd/paths.py` |
| [design/agent-branches.md](design/agent-branches.md) | `src/shepherd/flow/agent_branch_store.py`、`src/shepherd/flow/agent_branch_lifecycle.py`、`src/shepherd/flow/agent_branch_workspace.py`、`src/shepherd/flow/agent_branch_env.py`、`src/shepherd/flow/agent_branch_acceptance.py`、`src/shepherd/flow/agent_branch_merge.py`、`src/shepherd/flow/agent_branch_discard.py`、`src/shepherd/flow/agent_branch_intervention.py`、`src/shepherd/flow/agent_run_lifecycle.py`、`src/shepherd/flow/agent_run_routes.py`、`src/shepherd/flow/agent_run_context.py`、`src/shepherd/flow/agent_run_handoff.py`、`src/shepherd/flow/agent_run_messages.py`、`src/shepherd/flow/agent_wake_inbox.py`、`src/shepherd/flow/story_switch.py`、`src/shepherd/flow/db.py`、`src/shepherd/api/branch_audit.py`、`src/shepherd/api/reads.py`、`src/shepherd/api/app.py`、`src/shepherd/api/errors.py`、`src/shepherd/migrations/044_agent_branches.sql`、`src/shepherd/migrations/045_agent_branch_env.sql`、`src/shepherd/migrations/046_agent_wake_inbox.sql`、`src/shepherd/migrations/047_agent_run_messages.sql`、`src/shepherd/migrations/048_agent_run_handoff_manifest.sql`、`src/shepherd/migrations/049_project_rebase_revalidation.sql`、`docs/contracts/api-v1.yaml` |
| [design/access-and-membership.md](design/access-and-membership.md) | `src/shepherd/flow/authz.py`、`src/shepherd/flow/credentials.py`、`src/shepherd/api/app.py`、`src/shepherd/api/db.py`、`src/shepherd/flow/commands.py`、`src/shepherd/identity_lookup.py` |
| [design/agent-enrollment.md](design/agent-enrollment.md) | `src/shepherd/agent_enrollment.py`、`src/shepherd/identity_store.py`、`src/shepherd/flow/credentials.py`、`src/shepherd/api/app.py`、`src/shepherd/api/errors.py` |
| [design/email-invitations.md](design/email-invitations.md) | `src/shepherd/identity_invitations.py`、`src/shepherd/identity_store.py`、`src/shepherd/uid_res.py`、`src/shepherd/cli.py`、`src/shepherd/plugins/platforms/web/embed.py` |
| [design/agent-ownership.md](design/agent-ownership.md) | `src/shepherd/identity_ownership.py`、`src/shepherd/identity_provisioning.py`、`src/shepherd/identity_store.py`、`src/shepherd/identity_migration.py` |
| [design/mcp-access.md](design/mcp-access.md) | `src/shepherd/mcp/` |
| [design/mcp-client.md](design/mcp-client.md) | `src/shepherd/mcp/client.py`、`src/shepherd/mcp/config.py`、`src/shepherd/mcp/errors.py`、`src/shepherd/mcp/oauth.py`、`src/shepherd/mcp/tool_registration.py` |
| [design/identity-federation.md](design/identity-federation.md) | `src/shepherd/flow/flute_identity.py`、`src/shepherd/flow/credentials.py`、`src/shepherd/api/auth.py` |
| [design/takeover.md](design/takeover.md) | `src/shepherd/flow/commands.py`、`src/shepherd/api/app.py`、`src/shepherd/flow/db.py`、`src/shepherd/migrations/032_run_workspace_id.sql` |
| [design/skills.md](design/skills.md) | `src/shepherd/skills/`、`src/shepherd/tools/` |
| [design/business-line.md](design/business-line.md) | `src/shepherd/flow/business_line.py`、`business_line_store.py`、`business_line_events.py`、`src/shepherd/gateway/business_line_injector.py`、`src/shepherd/gateway/business_line_task.py`、`src/shepherd/learning/business_line_analyzer.py`、`src/shepherd/gateway/flow_enforcer.py`、`src/shepherd/flow/db.py`、`src/shepherd/skills/usage_tracker.py`、`src/shepherd/process/confirmation.py` |
| [design/tool-system.md](design/tool-system.md) | `src/shepherd/tools/`、`src/shepherd/core/loop.py` |
| [design/tool-call-scheduling.md](design/tool-call-scheduling.md) | `src/shepherd/core/tool_scheduler.py`、`src/shepherd/tools/concurrency.py`、`src/shepherd/core/loop.py`、`src/shepherd/tools/registry.py` |
| [design/core-loop.md](design/core-loop.md) | `src/shepherd/core/`、`src/shepherd/context/comparator.py`、`checker.py` |
| [design/llm-output-budget.md](design/llm-output-budget.md) | `src/shepherd/core/llm.py`、`src/shepherd/core/loop.py`、`src/shepherd/providers/adapters.py`、`src/shepherd/providers/provider_dialect.py`、`src/shepherd/config_loader.py` |
| [design/llm-upstream-retry.md](design/llm-upstream-retry.md) | `src/shepherd/core/llm.py`、`src/shepherd/config_loader.py`、`src/shepherd/config_schema.py` |
| [design/coding-flow.md](design/coding-flow.md) | `src/shepherd/skills/coding-flow/`、`coding-philosophy/`、`code-review-flow/`、`src/shepherd/gateway/flow_enforcer.py` |
| [design/i18n.md](design/i18n.md) | `src/shepherd/locales.py`、`locales/` |
| [design/session-and-memory.md](design/session-and-memory.md) | `src/shepherd/memory/`、`src/shepherd/context/`、`src/shepherd/tools/session_search.py` |
| [design/agents-md.md](design/agents-md.md) | `src/shepherd/context/agents_md.py`、`src/shepherd/paths.py`、`src/shepherd/flow/projects.py`、`src/shepherd/context/builder.py`、`src/shepherd/gateway/core.py`、`src/shepherd/gateway/tool_use_enforcer.py` |
| [design/memory-write-channel.md](design/memory-write-channel.md) | `src/shepherd/tools/memory.py`、`src/shepherd/context/injector.py`、`src/shepherd/memory_backend.py`、`src/shepherd/learning/conflict_detector.py` |
| [design/memory-retrieval-governance.md](design/memory-retrieval-governance.md) | `src/shepherd/tools/remember.py`、`src/shepherd/tools/memory_search.py`、`src/shepherd/tools/fact_store.py`、`src/shepherd/context/injector.py`、`src/shepherd/context/injection_config.py`、`src/shepherd/context/builder.py`、`src/shepherd/memory_backend.py`、`src/shepherd/memory/profile_builder.py`、`src/shepherd/memory/curator.py`、`src/shepherd/memory/compaction.py`、`src/shepherd/learning/conflict_detector.py`、`src/shepherd/core/loop.py` |
| [design/kanban-collaboration.md](design/kanban-collaboration.md) | `src/shepherd/kanban/` |
| [design/perception.md](design/perception.md) | `src/shepherd/perception/`、`src/shepherd/memory/` |
| [design/learning-loop.md](design/learning-loop.md) | `src/shepherd/learning/`、`src/shepherd/memory_backend.py` |
| [design/review-agent.md](design/review-agent.md) | `src/shepherd/gateway/review_agent.py`、`src/shepherd/tools/memory.py`、`skill_manage.py` |
| [design/scheduling.md](design/scheduling.md) | `src/shepherd/cron/`、`src/shepherd/kanban/` |
| [design/cron-time-bounds.md](design/cron-time-bounds.md) | `src/shepherd/cron/`、`src/shepherd/tools/cron_tool.py`、`src/shepherd/config_loader.py`、`src/shepherd/config_schema.py`、`src/shepherd/cli.py` |
| [design/configuration.md](design/configuration.md) | `src/shepherd/config_loader.py`、`src/shepherd/config_schema.py`、`config_consumers.py`、`config_validator.py`、`profiles.py`、`profile_cli/`、`paths.py`、`src/shepherd/providers/model_catalog.py` |
| [design/configuration-facts.md](design/configuration-facts.md) | `src/shepherd/config_consumers.py`、`scripts/gen-config-table.py`（生成物：键 / 类型 / 默认值 / 消费者 / 生效时机） |
| [design/workspace-scratch-lifecycle.md](design/workspace-scratch-lifecycle.md) | `src/shepherd/workspace/`、`src/shepherd/tools/issue_flow.py`、`src/shepherd/kanban/tools.py`、`src/shepherd/kanban/worker.py`、`src/shepherd/core/loop.py`、`src/shepherd/cli.py` |
| [contracts/adapter-contract.md](contracts/adapter-contract.md) | `src/shepherd/providers/`、`src/shepherd/_lazy.py`（包级惰性再导出：`adapters` 的 httpx 依赖不得拖着轻消费者一起进内存） |
| [design/ack-and-status.md](design/ack-and-status.md) | `src/shepherd/gateway/adapter_base.py`、`feishu_adapter.py`、`core.py`、`run_feishu.py`、`status.py` |
| [security/self-guard.md](security/self-guard.md) | `src/shepherd/security/`、`src/shepherd/approval/` |
| [security/git-destructive-gate.md](security/git-destructive-gate.md) | `src/shepherd/security/self_guard.py`、`src/shepherd/tools/terminal.py` |
| [contracts/adapter-contract.md](contracts/adapter-contract.md) | `src/shepherd/gateway/adapter_base.py`、`src/shepherd/providers/`、`src/shepherd/plugins/` |
| [contracts/a2a-contract.md](contracts/a2a-contract.md) | `src/shepherd/plugins/platforms/flute/adapter.py` |
| [design/flute-adapter.md](design/flute-adapter.md) | `src/shepherd/plugins/platforms/flute/`、`src/shepherd/flute_closure.py`、`src/shepherd/flute_surface.py`、`src/shepherd/flute_target.py`、`src/shepherd/gateway/run_feishu.py` |
| [design/account-identity.md](design/account-identity.md) | `src/shepherd/plugins/platforms/flute/`、`src/shepherd/tools/send_message.py` |
| [design/unified-uid.md](design/unified-uid.md) | `src/shepherd/identity.py`、`src/shepherd/gateway/run_feishu.py`、`src/shepherd/plugins/platforms/web/`、`src/shepherd/gateway/core.py` |
| [runbooks/identity-rollout.md](runbooks/identity-rollout.md) | `scripts/identity_rollout.py`、`src/shepherd/identity.py` |
| [runbooks/identity-uid-cutover.md](runbooks/identity-uid-cutover.md) | `scripts/verify_unified_identity.py`、`src/shepherd/identity_store.py`、`src/shepherd/uid_res.py`、牧笛仓（跨仓迁移与解析模块） |
| [design/bundled-runtime.md](design/bundled-runtime.md) | `scripts/install.sh`（解释器与依赖阶段 + A8/A9/A10/A11/A11b 自检）、`scripts/bundle/build.sh`（产物 + 锁定清单 + uv-cache）、`tests/test_install_bundle.py`、`tests/test_install_doctor_deps.py` |
| [design/provider-endpoint.md](design/provider-endpoint.md) | `src/shepherd/providers/provider_dialect.py`、`src/shepherd/providers/endpoint_checks.py`、`src/shepherd/core/llm.py`、`src/shepherd/config_validator.py`、`scripts/install.sh`（身份/doctor 阶段） |
| [ADR.md](ADR.md)、[docs/adr/](adr/) | 跨模块决策（全仓库；一文件一决策，索引在 `docs/ADR.md`） |
| [postmortem/](postmortem/) | 事故相关模块 |

### 补充登记（模块逐一对标）

主表按「一篇文档 ↔ 一组源码」组织，容易漏掉同源但未单列的模块。以下按**模块逐一对标**补登记：
`src/shepherd/` 下的每个顶层包/模块，要么对应一份文档，要么显式声明「无（原因）」。

| 文档 | 对应源码 |
|---|---|
| [architecture.md](architecture.md) | `src/shepherd/migrations/`、`src/shepherd/migrations-runtime/`（载体专属：runtime.db 的 027/028）、`src/shepherd/learning/`、`src/shepherd/perception/` |
| [design/api-and-state-integrity.md](design/api-and-state-integrity.md)、[api-deploy.md](api-deploy.md) | `src/shepherd/api/` |
| [design/release-gate.md](design/release-gate.md)、[contracts/release-gate.md](contracts/release-gate.md) | `src/shepherd/flow/gate.py`、`src/shepherd/migrations/023_state_integrity.sql`、`024_release_gate.sql`、`scripts/install.sh`（doctor F4） |
| [design/configuration.md](design/configuration.md) | `src/shepherd/config_loader.py`、`config_validator.py`、`profiles.py`、`profile_cli/`、`paths.py`、`src/shepherd/providers/model_catalog.py` |
| [design/configuration.md](design/configuration.md) | `src/shepherd/deploy/` |
| [design/scheduling.md](design/scheduling.md) | `src/shepherd/cron/` |
| [design/session-and-memory.md](design/session-and-memory.md) | `src/shepherd/sessions.py`、`src/shepherd/memory_backend.py`、`src/shepherd/migration_runner.py`、`src/shepherd/soul_registry.py` |
| [design/learning-loop.md](design/learning-loop.md) | `src/shepherd/process/execution_body.py` |
| [design/gateway.md](design/gateway.md) | `src/shepherd/feishu.py`、`src/shepherd/message_form.py` |
| [design/gateway.md](design/gateway.md) | `src/shepherd/feishu_credentials.py` |
| [design/feishu-thread-history.md](design/feishu-thread-history.md) | `src/shepherd/gateway/feishu_thread.py` |
| [design/topic-sync.md](design/topic-sync.md) | `src/shepherd/gateway/topic_sync.py`、`src/shepherd/migrations-runtime/031_topic_sync_state.sql` |
| [design/kb-rollout-canary.md](design/kb-rollout-canary.md) | `src/shepherd/rollout.py`、`src/shepherd/config_loader.py`（四个开关默认值）、`src/shepherd/gateway/core.py`（项目域开关）、`src/shepherd/gateway/group_context.py`（同步指标落点） |
| [vertical.md](vertical.md) | `src/shepherd/vertical.py` |
| [contracts/a2a-contract.md](contracts/a2a-contract.md) | `src/shepherd/_feishu_bridge.py` |
| [design/workspace-scratch-lifecycle.md](design/workspace-scratch-lifecycle.md) | `src/shepherd/workspace/`（layout / lifecycle / gate / tool） |
| 无（原因：CLI 入口与工具注册表属支撑实现，无独立机制） | `src/shepherd/cli.py` |
| 无（原因：来源追踪（return-to-origin）是网关附属能力，暂无独立文档） | `src/shepherd/origin.py` |

**机器校验**：`bash scripts/check-docs.sh` —— A 相对链接零死链 / B 映射完整性（顶层模块未登记即失败） / C 反向指针可解析 / D ADR 记录结构（ID · 唯一 · 序号 · 取代链 · 索引同步，委托 `scripts/adr.py check`）；
CI 见 `.github/workflows/docs-check.yml`。

## 参与贡献

见 [CONTRIBUTING.md](../CONTRIBUTING.md)。

**文档纪律**：改动框架机制时，**同一个 PR 内同步更新对应文档**；影响架构边界、契约或跨模块交互的决策，在 `docs/adr/` 新增一条决策（`python3 scripts/adr.py new <slug>`，索引见 [ADR.md](ADR.md)）。写作规范见 [编辑规范](#编辑规范) 与 [ADR.md](ADR.md) 的「怎么写一条决策」。

## 编辑规范

1. 文件命名 kebab-case，**不带版本号/日期**（版本交给 git）
   - **例外：`postmortem/` 用 `YYYY-MM-DD-` 日期前缀**——事故日期是复盘文档的**身份**而非版本：
     复盘不会被「新版本」取代，读者也按日期检索，与「版本交给 git」的立法理由不冲突
   - **例外：`docs/adr/ADR-<ID>-<slug>.md` 的 ID 前缀是身份不是版本号**——`ADR-A001`…`Z999` 是冻结的稳定 ID（永不复用），与 postmortem 日期前缀同一理由；slug 才是人读提示词
2. 每篇开头：`# 标题` + 一句话定位 + `> 面向读者 / 前置阅读`
3. **引用仓库内文档必须可解析**（区分「引用」与「提及」）：
   - **引用**（指向某份具体文档）→ 用 Markdown **相对链接**，如 [流程引擎](design/flow-engine.md)；从子目录引用上级文档时加 `../` 前缀
   - **代码位置** → 用反引号包裹的**仓库相对路径**（可带函数/类名）：`src/shepherd/gateway/adapter_base.py`
   - **提及**（泛指的概念表述，如「改动机制时同步更新对应文档」）→ 无需链接，避免链接噪声
   - **禁止**：绝对路径（如 `/home/...`）、指向仓库外私有系统的链接、以及无法在仓库内解析的裸编号引用（如「见设计文档 v1.2」）<!-- redline-ignore -->
   - 判据一句话：**引用是否合法，取决于能否在仓库内解析**——能解析（相对链接、仓库路径）即合法；不能解析（私有编号、内部系统）即违规
4. 每篇提供**验证方式**（测试路径或命令），读者能自行确认机制有效
5. 不写入真实凭证、内部环境路径、特定部署的实例名
6. 代码位置用仓库相对路径 + 函数/类名
7. **提交引用不写哈希**——哈希会因历史整理而失效，且读者无法据它独立验证。改用**可搜索的描述性定位**：
   - 可以：提交描述（`技能扫描排除归档目录`）、可搜索命令（`git log --oneline --grep=归档`）、路径定位（`git log -- scripts/prepush-redline-check.sh`）
   - 禁止：`修复提交：a4d648c`（历史整理后即失效，形成死引用）
8. **改动后跑引用完整性检查**——相对链接零死链、代码路径引用存在、提交引用用描述性定位（第 7 条）
9. **新建文档前先查索引**——先读本文件与「文档 ↔ 代码映射」，确认没有能承载该内容的既有文档；**能补进既有文档就不要另起一篇**（避免同一机制多处分叉）
10. **按读者所处的情境写**——仓库文档的读者**永远处于「已公开」情境**：
    - **不写**仅对内部维护者成立的阶段判断（如「私有阶段 / 公开前」）与内部实践史（如「本仓库已重写多次」）
    - **规则**写公开侧（面向所有贡献者）；**操作手册**写内部侧（不进仓库）
    - 判据：这句话对「只看到这个仓库的人」是否成立？不成立 → 不该写在这里
11. **新增决策走 `adr.py`**——`python3 scripts/adr.py next` 看下一个号 → `python3 scripts/adr.py new <slug>` 建骨架 → 填 `Context / Decision / Consequences` → `python3 scripts/adr.py index` → `python3 scripts/adr.py check` → `bash scripts/check-docs.sh`。**不要**往 `docs/ADR.md` 追加条目（那是索引与写作规范）；取代旧决策用整条取代（新 ID + 旧条 `Status: superseded` + `Superseded by`，同一个 PR 内两边都改）
