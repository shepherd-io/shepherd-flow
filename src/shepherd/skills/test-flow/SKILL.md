---
name: test-flow
description: >
  独立测试与验证 · Independent Testing & Verification.
  验证已有功能是否按预期工作，只报告不修改生产代码。用户说「测试」「验证」「验收」「回归」时触发。
  Verify existing functionality against expectations. Report only — never change production code.
shepherd_category: process
process_contract:
  generates_flow:
    template: test-flow
    version: "1.0.0"
  auto_story: true
  triggers:
    - id: main
      patterns:
        - '测试'
        - '验证'
        - '验收'
        - '回归测试'
        - '冒烟测试'
        - 'QA'
        - '跑.*测试'
      priority: 100
  steps_embed_mode: html_comment
  estimated_duration: "5-30 min"
  tools_required:
    - search_files
    - read_file
    - terminal
    - process
    - todo
    - write_file
  min_steps: 4
  edit_permission: reviewed
compatibility: "Requires search_files + read_file + terminal + write_file + todo tools"
---

# Test Flow · 测试验证流程

> 独立测试与验证。只验证，不改代码。

用户说「测试一下」「帮我验证」「验收」「回归」「冒烟」「跑一遍测试」时触发。

## 核心理念 · Core principle

> **只验证，不改代码。** 产出是测试报告 + 通过/失败判定，不是代码改动。

与 coding-flow 的 TDD 区别：

| 方面 | coding-flow (TDD) | test-flow |
|------|------------------|-----------|
| 目的 | 为了写代码 | 为了验证已有代码 |
| 测试时机 | 写代码之前 | 代码已存在之后 |
| 产物 | 通过测试的代码 | 测试报告 + 判定 |
| 发现 bug 后 | 直接修复 | 只报告，转 coding-flow |

## 前置条件 · Prerequisites
- 被测对象已存在（功能、模块、系统）
- 用户提供测试范围或目标
- Agent 有 terminal 权限（跑测试命令）
- 若当前 Story 还没有 Phase（裸 Story / 旧数据）：先调 `story(action='create', entity='story', flow='test-flow')` 按模板建 Phase，再按 Phase 推进（`story_flow(action='advance')` 需要 Phase 才能推进）

## 报告位置 · Report location

测试报告写入 `reviews/test-{feature}-{date}.md`（workspace 路径由 Gateway 注入）。

## 汇报规则 · Reporting Rule

在向用户汇报任何步骤结果前，先自检：前面几步的产出用户看到了吗？没看到就先 1-2 句话回顾。

<!-- PROCESS_STEPS_BEGIN -->
### Step 1: 明确测试目标与范围 · Align
- **动作**：向用户提问澄清测试目标 → 用 search_files / read_file 研究被测对象 → 整理测试范围 → 等用户确认
- **输入**：用户消息 + 被测项目目录
- **输出**：测试范围已明确 + 用户确认就绪
- **详细步骤**：
  - 1.1 提问：测什么（功能/模块/系统）？测试类型（冒烟/回归/功能/集成/验收）？预期行为？成功标准？测试环境？
  - 1.2 用 search_files（≥1 次）+ read_file（≥2 次）研究被测对象
  - 1.3 整理测试范围（被测模块 + 测试类型 + 成功标准 + 环境约束）
  - 1.4 向用户汇报理解并等待确认
- **检查点**：用户确认了测试范围。用 `todo` 记录测试范围。 ✅
- **异常**：
  - 用户回答不完整 → 继续追问直到信息足够
  - 被测对象路径不清 → 扩大 search_files 范围

### Step 2: 设计/复用测试用例 · Design cases
- **动作**：列测试用例清单（正常路径 + 边界 + 异常）→ 区分「已有测试可复用」vs「需新写」→ 用 todo 记录用例
- **输入**：Step 1 的测试范围
- **输出**：用例清单（每个用例含：场景描述 + 预期结果 + 执行方式）
- **详细步骤**：
  - 2.1 列正常路径用例（主流程按预期工作）
  - 2.2 列边界用例（空值、极值、边界条件）
  - 2.3 列异常用例（错误输入、失败场景）
  - 2.4 用 search_files 查现有测试文件，标记可复用的
- **检查点**：用例清单非空，覆盖正常/边界/异常三类，已用 todo 记录。 ✅
- **异常**：
  - 找不到现有测试 → 标记「需新写」并设计新用例
  - 用例过多（>20）→ 按优先级裁剪，高优先级的先测

### Step 3: 执行测试 · Execute
- **动作**：跑已有测试（pytest 等）→ 新写用例并运行 → 手动验证无法自动化的 → 逐条记录 PASS/FAIL/阻塞
- **输入**：Step 2 的用例清单 + 被测项目代码
- **输出**：每条用例的明确结果（PASS / FAIL / 阻塞 + 原因）
- **详细步骤**：
  - 3.1 先跑已有测试（如 `pytest tests/ -q`），记录结果
  - 3.2 对需新写的用例，写测试脚本并运行
  - 3.3 对无法自动化的，手动验证并记录现象
  - 3.4 用 todo 逐条更新用例状态（completed/cancelled）
- **检查点**：每个用例都有明确结果（PASS/FAIL/阻塞），无「未执行」的用例。 ✅
- **异常**：
  - 测试报错（ERROR 而非 FAIL）→ 修正测试脚本后重跑
  - 环境依赖缺失 → 记录阻塞原因，标记该用例为「阻塞」
  - 测试超时 → 缩小范围或分批执行

### Step 4: 判定 + 写报告 · Report
- **动作**：汇总通过率 → 失败项给「复现步骤 + 现象 + 可能原因」→ 写测试报告 → 向用户汇报摘要
- **输入**：Step 3 的全部执行结果
- **输出**：`reviews/test-{feature}-{date}.md`（测试报告）+ 用户收到摘要
- **报告结构**：
  - 测试结论（三选一：✅ 通过 / ⚠️ 部分通过 / 🔴 失败）
  - 通过率统计（PASS n / 总 m）
  - 失败项清单（复现步骤 + 现象 + 可能原因）
  - 阻塞项清单（阻塞原因 + 解除建议）
  - 后续建议（发现 bug → 转 coding-flow 修复）
- **检查点**：报告已写入 reviews/ 目录，用户收到了摘要汇报。 ✅
- **完成** ✅
<!-- PROCESS_STEPS_END -->

## 常见陷阱 · Common pitfalls

- 不要修改生产代码 — 这个流程是 read-only 的（测试脚本除外，测试脚本属于测试资产）
- 不要对失败用例直接下「代码有 bug」的结论 — 先区分「测试写错」vs「真实 bug」
- 不要跳过 Step 1 — 先明确范围和成功标准，否则不知道测什么
- 发现 bug 不要当场修 — 记录清楚，转 coding-flow（Phase 1 开始）
- 报告写完提醒用户「需要修复某条失败项吗？那会走 coding-flow」
