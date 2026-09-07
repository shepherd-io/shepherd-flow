---
name: architecture-review-flow
description: >
  架构巡检 · Architecture Review (Side B).
  只分析不修改，输出改进建议清单。用户说「架构」「代码质量」「巡检」时触发。
  Read-only analysis. Outputs a review report with prioritized recommendations.
shepherd_category: process
process_contract:
  generates_flow:
    template: architecture-review-flow
    version: "1.0.0"
  auto_story: false
  triggers:
    - id: main
      patterns:
        - '架构'
        - '代码质量'
        - '重构.*建议'
        - 'improve'
      priority: 89
  steps_embed_mode: html_comment
  estimated_duration: "5-20 min"
  tools_required:
    - search_files
    - read_file
    - write_file
  min_steps: 3
  edit_permission: reviewed
category: devops
compatibility: "Requires search_files + read_file + write_file tools"
---

# Architecture Review Flow · 架构巡检 (Side B)

> 参考: Coding Flow 5 阶段管线 §七 Side B

用户说「架构有没有问题」「代码质量」「重构建议」「巡检」「improve」时触发。

**核心理念**：只分析不修改，输出是建议清单，不是代码改动。用户决定哪些建议要执行，执行时再走 coding-flow。

## 前置条件 · Prerequisites
- 项目代码库可访问
- Agent 有 search_files + read_file 权限

## 巡检维度 · Review dimensions

按优先级扫描以下代码异味：

- **重复代码**：同一模式出现 ≥3 次
- **过深嵌套**：函数 >50 行 或 缩进 >4 层
- **循环依赖**：import A → import B → import A
- **缺失测试**：无对应测试文件的核心模块
- **命名不一致**：同一概念用不同名称

<!-- PROCESS_STEPS_BEGIN -->
### Step 1: 全局扫描代码异味 · Scan for smells
- **动作**：用 search_files 全局搜索代码异味模式 — 重复代码块、过深嵌套、循环依赖、缺失测试覆盖
- **输入**：项目根目录
- **输出**：发现列表（每个发现: 位置 + 模式 + 严重程度）
- **搜索模式参考**：
  - 重复: 搜索相同 import 块或函数签名出现 ≥3 次
  - 嵌套: 用 `read_file` 抽查 >50 行的函数
  - 依赖: 搜索相互 import 的模式
  - 测试缺失: 对比 `src/` 和 `tests/` 目录
- **检查点**：至少完成了 3 个维度的扫描，有初步发现 ✅
- **异常**：
  - 项目太小（<5 文件）→ 跳过深度扫描，直接汇报「项目规模小，暂不需要巡检」

### Step 2: 深入分析可疑代码 · Deep-dive
- **动作**：用 read_file 读取 Step 1 发现的可疑代码段 → 分析具体问题 → 评估影响范围
- **输入**：Step 1 的发现列表
- **输出**：每个发现的分析结果（位置、问题描述、影响范围、建议方案、预估工作量）
- **检查点**：每个高严重度发现都有详细分析 ✅
- **异常**：
  - 代码量太大 → 优先分析高严重度的，其余的标记「待后续深入」

### Step 3: 写巡检报告 + 汇报 · Write report
- **动作**：用 write_file 写入 `.shepherd/workspace/reviews/{date}.md` → 向用户汇报摘要
- **输入**：Step 1-2 的所有分析结果
- **输出**：`.shepherd/workspace/reviews/{date}.md`（发现列表 + 总体评分 + 建议优先级）
- **报告结构**：
  - 总体评分（1-5 ⭐）
  - 发现列表（按严重程度：🔴高 🟡中 🟢低）
  - 每个发现：位置、问题、建议、预估工作量
  - 后续建议（哪些优先处理）
- **检查点**：报告已写入，用户收到了摘要汇报 ✅
- **完成** ✅
<!-- PROCESS_STEPS_END -->

## 常见陷阱 · Common pitfalls

- 不要修改代码 — 这个流程是 read-only 的
- 不要对每个发现都建议立即修 — 按严重程度和影响范围排优先级
- 如果用户看了报告想修某个问题 → 走 coding-flow（Phase 1 开始）
- 报告写完后，提醒用户「需要我修复其中某条吗？那会走正式开发流程」
