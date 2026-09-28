---
name: prototype-flow
description: >
  快速原型 · Quick Prototype (Side A).
  在临时目录验证想法，不进入主代码库。用户说「先试试」「能不能做」时触发。
  Temp-dir validation. No context/PRD/tests — just build, run, decide.
shepherd_category: process
process_contract:
  generates_flow:
    template: prototype-flow
    version: "1.0.0"
  auto_story: true
  triggers:
    - id: main
      patterns:
        - '原型'
        - 'prototype'
        - 'demo'
        - '试试看'
        - '能不能.*做'
        - '先看看'
      priority: 90
  steps_embed_mode: html_comment
  estimated_duration: "3-15 min"
  tools_required:
    - write_file
    - terminal
    - process
  min_steps: 3
  edit_permission: reviewed
compatibility: "Requires write_file + terminal tools"
---

# Prototype Flow · 快速原型 (Side A)

> 参考: Coding Flow 5 阶段管线 §七 Side A

用户说「先试试」「能不能这样做」「给我看个例子」「prototype」「demo」时触发。

**核心理念**：不写正式代码，在临时目录快速验证想法，验证完后丢弃或转入主线。

## 前置条件 · Prerequisites
- 用户提出探索性需求（"试试"、"能不能"、"demo"）
- 不需要是完整项目 — 半成品想法也可以

## 关键差异 · Key differences from coding-flow

| 方面 | coding-flow | prototype-flow |
|------|------------|----------------|
| CONTEXT.md | ✅ 必须写 | ❌ 不写 |
| PRD | ✅ 必须写 | ❌ 原型本身就是 PRD 替代 |
| 测试 | ✅ TDD | ❌ 不跑测试 |
| 代码位置 | 项目代码库 | `/tmp/shepherd-proto-{name}/` |
| 产物去向 | 进入主代码 | 验证完丢弃（或用户决定转主线） |

## 汇报规则 · Reporting Rule

在向用户汇报任何步骤的结果前，先自检：**前面几步的产出物，用户看到了吗？**

- 如果 Step 1 的代码写入和 Step 2 的运行结果都已在之前的回复中展示过 → 只汇报当前步骤
- 如果前面的步骤是内部执行的（用户没看到）→ 在汇报当前步骤时，**先用 1-2 句话简要回顾**前面做了什么、产出是什么

```
示例（前面步骤未展示时）:
"已完成 Step 1（在 /tmp/.../ 建了原型）和 Step 2（运行通过，输出: ...）。
现在 Step 3：你看这个方向对不对？"
```

```<!-- PROCESS_STEPS_BEGIN -->
### Step 1: 建目录 + 写最小可运行代码 · Scaffold + code
- **动作**：在 `/tmp/shepherd-proto-{name}/` 建目录 → 用 write_file 写最少的可运行代码 → 不需要完整实现，能跑就行
- **输入**：用户描述的想法
- **输出**：可运行的脚本/程序在 `/tmp/shepherd-proto-{name}/` 中
- **检查点**：目录已创建，代码文件已写入，语法检查通过 ✅
- **异常**：
  - 想法不清晰 → 追问一句话澄清，不打开 Phase 1 式的长篇提问

### Step 2: 运行并展示结果 · Run + show
- **动作**：用 terminal 运行原型 → 展示输出/效果给用户
- **输入**：Step 1 的原型代码
- **输出**：运行结果（终端输出、截图描述等）
- **检查点**：程序成功运行（即使结果不符合预期），结果已展示 ✅
- **异常**：
  - 运行报错 → 快速修（≤2 次尝试），修不好就汇报原因
  - 结果不符合预期 → 直接说「结果是这样，你看对不？」

### Step 3: 用户决策 · User decides
- **动作**：根据运行结果，询问用户下一步
- **输入**：Step 2 的运行结果
- **输出**：用户决策
- **决策路径**：
  - 「就按这个来」→ 记录发现，进入 coding-flow Phase 1（正式实现）
  - 「不对，换方案」→ 丢弃原型 `/tmp/shepherd-proto-{name}/`
  - 「再改改」→ 回到 Step 1 修改代码
- **检查点**：用户做出了明确决策 ✅
- **完成** ✅
<!-- PROCESS_STEPS_END -->

## 常见陷阱 · Common pitfalls

- 不要把原型当正式代码 — 它注定会被丢弃或重写
- 不要在这个流程里写文档 — 原型阶段不需要 CONTEXT/PRD
- 不要花太多时间 — 3-15 分钟就够了，超时说明该转正式流程
- 如果用户说「先试试」但其实需求已经很明确 → 提醒用户可以直接走 coding-flow
