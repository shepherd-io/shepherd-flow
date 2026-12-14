---
name: coding-flow
description: >
  5 阶段编程管线 · 5-Phase Coding Pipeline.
  对齐→规划→分解→TDD→交接。每个阶段有明确检查点，跳过=违规。
  Align→Plan→Decompose→TDD→Handoff. Checkpoint-gated phases.
shepherd_category: process
process_contract:
  generates_flow:
    template: coding-flow
    version: "1.0.0"
  auto_story: true
  triggers:
    - id: main
      patterns:
        - '设计'
        - '编写'
        - '写代码'
        - '开发'
        - '实现'
        - '做一个'
        - '写一个'
        - '写(?!\s*入\s*共享)'
        - '创建(?!\s*story|.*看板任务|.*(?:智能体|agent|羊|子代理))'
        - 'build'
        - 'make'
        - 'create(?!\s*story|.*(?:agent|bot))'
        - '加.*功能'
        - '改.*模块'
        - '新增'
        - '重构'
      priority: 95
  steps_embed_mode: html_comment
  estimated_duration: "10-60 min"
  tools_required:
    - search_files
    - read_file
    - write_file
    - patch
    - terminal
    - process
    - todo
  min_steps: 5
  edit_permission: reviewed
compatibility: "Requires search/read/write/patch/terminal/todo tools"
---

# Coding Flow · 5 阶段编程管线

> 参考: Matt Pocock "Skills for Real Engineers"

用户说「帮我写/实现/开发/新增/重构」时触发。5 个阶段，每个阶段有检查点，跳过 = 违规。

## 前置条件 · Prerequisites
- 用户提出编程需求（新功能、修改、重构、bug 修复）
- 当前在项目目录内（或用户指定了项目名）
- Agent 有 write/patch/terminal 工具权限

## 工作目录 · Workspace

所有产出物写入 workspace 目录（路径由 Gateway 启动时注入，可用 `SHEPHERD_WORKSPACE` 覆盖；未覆盖时按实例配置 `workspace.mode` 解析：`team`（默认）= 单团队共用 `$SHEPHERD_HOME/workspaces/team`，`solo` = `$SHEPHERD_HOME/workspaces/<profile>`）：

```
{workspace}/
├── knowledge/inbox/  ← 持久的 Markdown / 设计 / 决策文档（默认落点，整理者合并）
├── scratch/<owner>/  ← 日志 / 下载 / 生成图片 / 一次性脚本（24h TTL，过期进隔离区）
├── handoff/<owner>/  ← 交给下一个智能体 / 阶段的中间产物（7d TTL）
└── projects/{name}/  ← 项目级产出物（项目知识库：projects/<id>/knowledge）
```

落点用 `workspace` 工具显式声明，**不要靠猜**：

- 文档（context / prd / 决策 / 复盘）：`workspace(action='write', kind='knowledge', path='<文件名>.md')`
  —— Markdown 可省略 `kind`（默认就是 knowledge，落 `knowledge/inbox/`）
- 日志、下载、生成图片、一次性脚本：`workspace(action='write', kind='scratch', path='run.log')`
- 交接给下一个智能体：`workspace(action='write', kind='handoff', path='fix-<feature>.md')`

⚠️ **`scratch/` 里的东西必须在任务完成前逐项处置**：`promote`（进知识库）/
`discard`（进隔离区）/ `defer`（带到期时间与理由）。否则 `story_flow(action='complete')`
会被临时区闸门拦下（`scratch_not_settled`）—— 这是机制，不是建议。

项目检测规则：用户提到项目名 → 用项目子目录；否则检测 git repo 名；都没有 → 放扁平目录。

> **注意**：workspace 路径由 `SHEPHERD_WORKSPACE` 环境变量或 `defaults.yaml` 的 `workspace.path` 配置。
> Gateway 会在注入 flow 指令时告知确切路径，Agent 收到指令后直接使用即可。

## 汇报规则 · Reporting Rule

在向用户汇报任何阶段的进展前，先自检：**前面几个阶段的产出物，用户看到了吗？**

- 如果前面阶段的产出都在之前的回复中展示过 → 只汇报当前阶段
- 如果前面阶段是内部执行的（用户没看到）→ 在汇报时**先用 1-2 句话简要回顾**前面阶段做了什么、产出是什么

```
示例（Phase 1-2 内部执行后，Phase 3 汇报时）:
"已完成 Phase 1（已写入 CONTEXT.md，明确了超时配置的需求和约束）
和 Phase 2（PRD 已写入，含 4 条验收标准）。
现在 Phase 3：我已将任务拆为 3 个垂直切片，开始逐个实现。"
```

<!-- PROCESS_STEPS_BEGIN -->
### Step 1: Phase 1 — 对齐 · Align（grill-with-docs）
- **动作**：⚡ 写码哲学触发规则：若本需求涉及「新增函数/模块/工具」或你怀疑「可能已有等价实现」，必须先 `skill(action="view", name="coding-philosophy")` 加载 coding-philosophy 技能，按其决策树判断「复用还是新增」，再继续后续步骤。若需求仅修改/修复/改文案，无需加载，直接继续。→ 在回复中向用户提问需求（至少 3 个问题）→ 用 search_files 研究代码 → 整理需求上下文 → 等用户确认
- **输入**：用户消息、项目目录
- **输出**：需求上下文已对齐 + 用户确认就绪
- **详细步骤**：
  - 1.1 在回复中直接提问（目标是什么？涉及哪些模块？成功标准？约束？）
  - 1.2 用 search_files（≥2 次）+ read_file（≥3 次）研究现有代码
  - 1.3 整理需求上下文（领域词汇 + 模块关系 + 约束条件 + 关键决策）
  - 1.4 向用户汇报理解并等待确认
- **检查点**：用户确认了理解。调用 `issue_flow(action='progress')` 记录进度 {progress: 20, phase: "Phase 1: 对齐完成", summary: "需求上下文全文（领域词汇+模块关系+约束+关键决策）"}。同时 write_file 到 `{workspace}/.story-{story_id}-context.md` 作为人类可读副本。 ✅
- **异常**：
  - 用户回答不完整 → 继续追问直到信息足够
  - 代码路径不清楚 → 扩大 search_files 范围，多读几个文件

### Step 2: Phase 2 — 规划 · Plan（to-prd）
- **动作**：基于需求单中已注入的需求上下文 → 写 PRD → 用户审阅
- **输入**：上下文中的【📋 需求单】块（已含需求上下文）+ 对话上下文
- **输出**：`prd/{feature}.md`（目标+模块列表+≥3 验收标准+测试计划+最多 3 项风险，人类可读副本）
- **检查点**：PRD 包含 ≥3 条可测试的验收标准 + 用户审阅通过 + 调用 `issue_flow(action='progress')` {progress: 40, phase: "Phase 2: PRD 完成"} ✅
- **异常**：
  - 验收标准不可测试 → 改写为可测试的
  - 用户对 PRD 有异议 → 修改后重新提交审阅

### Step 3: Phase 3 — 分解 · Decompose（to-issues）
- **动作**：读 PRD → 拆成垂直切片（每个 ≤3 文件，可独立测试）→ 用 todo 创建任务列表
- **输入**：Step 2 的 PRD
- **输出**：todo 任务列表（按依赖排序，每个标记 pending）
- **原则**：垂直切片 = 完整功能增量，不是技术层拆分。每个切片可独立实现+独立测试
- **检查点**：所有切片 ≤3 文件修改范围，可独立测试，按依赖排序，todo 列表非空 ✅
- **异常**：
  - PRD 不清晰 → 回退到 Phase 2 补充细节
  - 切片过大 → 进一步拆分直到 ≤3 文件

### Step 4: Phase 4 — 实现 · Implement（TDD 循环）
- **动作**：对 Phase 3 的每个 todo 任务（按顺序）：RED（写测试→跑→确认FAIL）→ GREEN（写最小代码→跑→确认PASS）→ REFACTOR（重构→跑→确认仍PASS）→ 标记 completed
- **输入**：Step 3 的 todo 列表 + 项目代码
- **输出**：每个切片测试 PASS、实现代码已写入、无新增语法错误
- **分支：Bug 修复**：如果任务目的是修 bug → 复现 → 定位 → 修复 → 回归测试（跳过 RED/GREEN）
- **检查点**：当前切片测试 PASS，之前切片测试仍 PASS，无新增语法错误，当前切片标记 completed ✅
- **异常**：
  - 测试 FAIL 但不是预期的（ERROR 而非 FAIL）→ 修正测试代码
  - GREEN 后测试仍 FAIL → 实现不对，检查代码
  - REFACTOR 后测试 FAIL → 回退重构，保持 GREEN 的代码

### Step 5: Phase 5 — 交接 · Handoff（handoff）
- **动作**：全量测试 → 一致性检查（TODO/FIXME/HACK）→ 语法检查 → 查重预检（若改动了 src，跑 `npx jscpd src --baseline-from-ref origin/main --fail-on-new-clones 3`）→ 写交接文档 → 标记完成
- **输入**：所有切片的代码改动 + 测试结果
- **输出**：`handoff/{feature}.md`（改动清单 + 验证结果 + 遗留风险 + 后续建议）
- **检查点**：全量测试 PASS + 所有 todo completed + 交接文档已写入 + 调用 `issue_flow(action='progress')` {progress: 100, phase: "Phase 5: 交付完成"} ✅
- **异常**：
  - 全量测试不通过 → 回到 Phase 4 修复
  - 发现遗留 TODO/FIXME → 判断是否需要处理；需要的话回 Phase 4
- **完成** ✅
<!-- PROCESS_STEPS_END -->

## 内置技能引用 · Embedded skills

以下技能保留在索引中（可手动 `skill(action="view", name="<技能名>")` 调用），但不再由 Flow Enforcer 独立触发——它们是 coding-flow 的子步骤：

- `plan` → Phase 2 使用（PRD 模板和规划方法论）
- `test-driven-development` → Phase 4 使用（RED-GREEN-REFACTOR 细节）
- `systematic-debugging` → Phase 4 的 bug 修复分支用

## 常见陷阱 · Common pitfalls

- 不要跳过阶段 — 即使改动很小，也要走完 Phase 1-5
- Phase 1 是**强制**的 — 先理解再动手，不直接写代码
- Phase 4 TDD 循环是**每个切片独立**的 — 不要在切片间混用测试
- 工作目录统一使用 Gateway 注入的 workspace 路径 — 不要散落在项目根目录
- 模板参考 `coding-flow/CONTEXT.template.md`、`PRD.template.md`、`HANDOFF.template.md`
