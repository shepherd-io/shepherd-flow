---
name: flow-selector
description: 为裸 Story 选择合适的 Flow 模板 — Select the right Flow for a bare Story
shepherd_category: process
process_contract:
  generates_flow:
    template: flow-selector
    version: "1.0.0"
  steps_embed_mode: html_comment
  estimated_duration: "1-3 min"
  tools_required:
    - story_list
    - story_create
  min_steps: 1
  edit_permission: reviewed
---

# Flow 选择器 · Flow Selector

当 Story 还没有绑定 Flow 时触发。唯一目标：帮 Story 选一个最合适的 Flow。

<!-- PROCESS_STEPS_BEGIN -->
### Step 1: 分析任务 → 绑定 Flow
- **动作**：在 Phase 1 对齐阶段，理解用户需求后 → 匹配最合适的 Flow → 调用 story_create 绑定
- **时机**：Phase 1 结束时——已提问、已研究、已确认理解，但尚未进入 Phase 2 规划
- **输入**：用户消息 + Story 上下文 + Phase 1 对齐结果
- **输出**：Story 已绑定 Flow
- **检查点**：
  - 已调用 story_create(entity="story", title="...", flow="<选定的flow>") 绑定 Flow
  - 如果现有 Flow 都不合适 → 告知用户，建议手动指定或用通用流程
- **Flow 匹配规则**：
  - 编程/开发/写代码 → coding-flow
  - 快速验证想法/原型 → prototype-flow  
  - 架构审查/重构建议 → architecture-review-flow
  - 测试/验证/验收/回归 → test-flow
  - 修 bug/修复/排查/fix/debug → bug-fix-flow
  - 不确定 → 用 coding-flow 作为通用流程
<!-- PROCESS_STEPS_END -->
