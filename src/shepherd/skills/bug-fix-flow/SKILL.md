---
name: bug-fix-flow
description: >
  通用代码 Bug 修复 · General Code Bug Fix.
  复现 → 根因 → 修复 → 回归。先理解再动手，绝不盲改。用户说「修 bug」「修复」「排查」「fix」「debug」时触发。
  Reproduce → root cause → fix → regression. Understand before changing — never blind-fix.
shepherd_category: process
process_contract:
  generates_flow:
    template: bug-fix-flow
    version: "1.0.0"
  auto_story: true
  triggers:
    - id: main
      patterns:
        - '修复'
        - '修.*bug'
        - 'bug.*修复'
        - '修一下'
        - '排查.*问题'
        - '排查.*bug'
        - '定位.*bug'
        - '解决.*bug'
        - '查.*bug'
        - '找.*bug'
        - '看.*bug'
        - 'fix\b'
        - 'debug\b'
        - '(?:错误|报错|出错|异常|故障|状态码|接口|API|返回|HTTP|Code|code)\s*[:：]?\s*(?<!\d)500(?!\d)'
        - '(?<!\d)500(?!\d)\s*(?:错误|报错|出错|异常|故障|了)'
        - '白屏'
        - '报错'
        - '崩溃'
        - '闪退'
        - '死锁'
        - '竞态'
        - '卡顿'
        - '超时'
        - '异常'
        - '故障'
        - '挂了'
        - '打不开'
        - '接口报错'
        - '接口异常'
        - '接口超时'
        - '脏数据'
        - '数据不一致'
      priority: 97
  steps_embed_mode: html_comment
  estimated_duration: "10-60 min"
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

# Bug Fix Flow · 通用代码 Bug 修复流程

> 复现 → 根因 → 修复 → 回归。先理解再动手，绝不盲改。
> 基于 systematic-debugging 的 4-phase 固化而来

用户说「修 bug」「修复」「排查」「fix」「debug」「解决这个 bug」时触发。

## 核心理念 · Core principle

> **没有根因，就没有修复。** 盲改只会制造新 bug，浪费时间。

与 coding-flow 的区别：

| 方面 | coding-flow | bug-fix-flow |
|------|-------------|--------------|
| 目的 | 从需求到新功能交付 | 修复已存在的 bug |
| 起点 | 需求（PRD） | 已知的异常现象 |
| 测试时机 | TDD 红绿重构 | 先复现，修完回归 |
| 产物 | 新功能代码 + 交接 | 修复 + 回归测试 + 交接 |
| 流程 | 5 步 | 4 步（复现→根因→修复→回归） |

## 铁律 · Iron Law

```
NO FIXES WITHOUT ROOT CAUSE INVESTIGATION FIRST
没有根因调查，禁止动手修复。
```

## 前置条件 · Prerequisites
- 有一个已确认的异常现象（bug 报告、测试失败、错误日志）
- Agent 有 terminal 权限（跑测试 / git 命令）

## 交接文档位置 · Handoff location

修复交接写入 `handoff/fix-{feature}-{date}.md`（workspace 路径由 Gateway 注入）。

## 汇报规则 · Reporting Rule

在向用户汇报任何步骤结果前，先自检：前面几步的产出用户看到了吗？没看到就先 1-2 句话回顾。

<!-- PROCESS_STEPS_BEGIN -->
### Step 1: 复现与理解 · Reproduce & Understand
- **动作**：读错误信息 → 复现问题 → 查近期改动 → 形成根因假设 → 向用户汇报
- **输入**：bug 报告 / 错误现象 + 项目目录
- **输出**：问题已复现 + 根因假设已形成
- **详细步骤**：
  - 1.1 用 read_file 读报错相关的源文件，用 search_files 搜错误字符串（≥2 次搜索）
  - 1.2 用 terminal 复现问题（跑失败测试 / 触发 bug 的命令）
  - 1.3 用 terminal 查近期改动：`git log --oneline -10`、`git diff`
  - 1.4 形成根因假设，向用户汇报「我理解的问题 + 初步假设」并等待确认
  - 1.5 识别 bug 类型（前端/后端/性能/并发/数据）：
      - 已有领域清单（上下文已注入 `*-debug-checklist`）→ 加载并逐项检查
      - 无法判断 → 向用户确认（「这是哪一类问题？」），加载对应领域清单
- **检查点**：问题已复现（有可重复的失败现象）+ 根因假设已形成 + 用户确认了理解。 ✅
- **异常**：
  - 无法复现 → 记录复现失败的原因，向用户要更多上下文（环境、输入、日志）
  - 错误信息不清晰 → 扩大 search_files 范围，读更多文件
  - 用户对理解有异议 → 修正后重新汇报

### Step 2: 根因定位 · Root Cause Isolation
- **动作**：对比正常样例 → 追踪数据流 → 逐个验证假设 → 锁定唯一根因
- **输入**：Step 1 的根因假设 + 项目代码
- **输出**：锁定唯一根因（能解释所有现象）
- **详细步骤**：
  - 2.1 用 search_files 找正常工作的对照样例，对比差异
  - 2.2 用 search_files / read_file 追踪数据流（函数调用链、变量赋值上游）
  - 2.3 一次只验证一个变量，形成单一假设「我认为 X 是根因，因为 Y」
  - 2.4 假设错误 → 形成新假设重试（3 次失败 → 质疑架构，与用户讨论）
- **检查点**：根因能解释所有观察到的现象，且已用最小验证确认。 ✅
- **异常**：
  - 3 次假设都失败 → 停止，向用户汇报并质疑架构，不继续盲改
  - 根因涉及多组件 → 在每个边界加诊断日志，逐段定位

### Step 3: 修复 + 回归测试 · Fix with Regression Test
- **动作**：先写失败测试 → 最小改动修复 → 跑回归测试 → 确认 PASS
- **输入**：Step 2 锁定的根因 + 项目代码
- **输出**：回归测试 PASS + 修复代码已写入
- **详细步骤**：
  - 3.1 先写一个能复现 bug 的失败测试（证明 bug 存在）
  - 3.2 最小改动修复根因（一次只改一处，不夹带重构）
  - 3.3 跑回归测试 + 相关测试套件，确认 PASS
  - 3.4 用 todo 记录修复过程
- **检查点**：回归测试从 FAIL → PASS，修复代码已写入，无新增语法错误。 ✅
- **异常**：
  - 修复后测试仍 FAIL → 根因不对，回到 Step 2 重新定位
  - 修复引入新错误 → 回退改动，检查是否夹带了不必要的改动
  - 测试报 ERROR（非 FAIL）→ 修正测试代码本身

### Step 4: 回归验证 + 交接 · Regression & Handoff
- **动作**：跑全量测试 → 语法检查 → 写交接文档 → 向用户汇报
- **输入**：Step 3 的修复代码 + 测试结果
- **输出**：`handoff/fix-{feature}-{date}.md`（改动清单 + 验证结果 + 遗留风险）
- **详细步骤**：
  - 4.1 跑全量测试（如 `pytest tests/ -q`），确认无回归
  - 4.2 语法检查 + 一致性检查（TODO/FIXME/HACK）
  - 4.3 写交接文档：改动清单 + 验证结果 + 遗留风险 + 后续建议
  - 4.4 向用户汇报修复结果
- **检查点**：全量测试 PASS + 交接文档已写入 + 用户收到修复摘要。 ✅
- **完成** ✅
<!-- PROCESS_STEPS_END -->

## 常见陷阱 · Common pitfalls

- **禁止盲改** — 没锁定根因就改代码，是最大的陷阱
- **禁止夹带重构** — 修复 bug 时顺手重构，会引入新 bug 且难以定位
- **禁止跳过复现** — 不复现就修，等于瞎猜
- **测试先行** — 先写失败测试证明 bug 存在，再修，修完测试转 PASS
- **一次只改一处** — 多个改动一起上，出错不知道是哪处
- **3 次失败质疑架构** — 反复失败说明假设方向错了，停下来和用户讨论

## 红旗信号 · Red Flags — STOP

- 「先快速修一下，之后再查」
- 「试试改 X 看看行不行」
- 「我还没完全搞懂，但这样可能有用」
- 「再试一次修复」（已经试了 2 次以上）

**出现以上任何信号 → 回到 Step 1，重新做根因调查。**
