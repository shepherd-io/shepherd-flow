---
name: code-review-flow
description: >
  代码审查标准流程 · Standard code review workflow.
  4-step checklist: design conformance → interface contracts → test
  coverage → compliance. Engine-driven with checkpoint verification
  at each step. Results reported back via send_message.
shepherd_category: process
process_contract:
  generates_flow:
    template: code-review-flow
    version: "1.0.0"
  auto_story: false
  triggers:
    - id: main
      patterns:
        - '代码审查'
        - 'code review'
        - 'review.*代码'
        - '审查.*代码'
        - '检查.*代码.*质量'
      priority: 10
  steps_embed_mode: html_comment
  estimated_duration: "3-8 min"
  tools_required:
    - read_file
    - search_files
    - terminal
    - process
    - send_message
  min_steps: 4
  edit_permission: reviewed
category: devops
compatibility: "Requires read_file + search_files + terminal + send_message"
---

# 代码审查 · Code Review

Review code implementations against design specifications in the Shepherd ecosystem.
Process-driven with 4 checkpoint-verified steps.

## 前置条件 · Prerequisites
- 设计文档路径已知 · Design document path known
- 源代码文件路径已知 · Source file paths known
- 汇报对象已知（发起审查的 agent / 会话）· Requester to report back to

<!-- PROCESS_STEPS_BEGIN -->
### Step 1: 设计一致性检查 · Design conformance
- **动作**：对比模块结构与设计文档，检查接口签名是否匹配
- **输入**：设计文档路径 + 源代码文件路径
- **输出**：`{conformance_ok: bool, mismatches: [...]}`
- **检查点**：模块结构匹配设计文档，接口签名一致 ✅
- **异常**：
  - 设计文档不可访问 → 提示用户提供正确路径
  - 数据模型字段不匹配 → 记录差异列表

### Step 2: 接口契约检查 · Interface contracts
- **动作**：检查类名、方法名、输入输出类型、错误处理
- **输入**：Step 1 的源代码 + 设计文档
- **输出**：`{contracts_ok: bool, violations: [...]}`
- **检查点**：所有接口契约符合设计规范 ✅
- **异常**：
  - 方法签名不匹配 → 记录具体差异
  - 缺失错误处理 → 标记风险点

### Step 3: 测试覆盖检查 · Test coverage
- **动作**：检查验收清单每一项是否有对应测试，边界情况覆盖
- **输入**：Step 1-2 的结果 + 测试文件
- **输出**：`{coverage_ok: bool, gaps: [...]}`
- **检查点**：验收清单全覆盖，边界情况有测试 ✅
- **异常**：
  - 测试文件缺失 → 标记为高优先级
  - 边界情况未覆盖 → 列出遗漏项

### Step 4: 合规检查与汇报 · Compliance & report
- **动作**：检查命名规范、迁移文件编号、并对照现有模块查重——**「该复用的有没有复用？」**：用 search_files 对比库存清单（Inventory）与搜索结果，发现与已有模块功能重复的实现要明确指出（重复点、应复用的现成模块）、然后通过 send_message 汇报
- **输入**：Step 1-3 的所有结果
- **输出**：send_message 汇报（回发起方）
- **检查点**：审查结果已汇报；全部通过给出放行结论 ✅
- **异常**：
  - 全部通过 → send_message 交付「放行」结论
  - 有问题 → send_message 提交问题清单，等对方修正后重审
- **完成** ✅
<!-- PROCESS_STEPS_END -->

## 审查聚焦 · Focus areas

- 集成点 (Context Builder, Provider Adapter) — 高频出错区域
- 性能敏感路径 (Agent Loop, DB queries)
- 安全敏感模块 (terminal 命令执行, 文件写入)
- 命名规范（中英双语、术语标准）
- **重复实现（语义级查重）** — 该复用的有没有复用？审查者视野完整，是唯一能做语义级判断的环节：发现与已有模块功能重叠的实现要指出（设计：写码哲学 + 查重护栏 v2.2 §3.4）

## 常见陷阱 · Common pitfalls
- 不要只检查表面 — 对比设计文档逐项验证
- 通过后必须回执放行结论，有问题必须提交问题清单（不要沉默）
- 汇报用 send_message 回原会话（走牧笛通道，不另开群聊 @人）
