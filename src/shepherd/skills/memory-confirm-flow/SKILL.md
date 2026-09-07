---
name: memory-confirm-flow
description: >
  记忆确认 · Confirm memory.
  查找候选记忆 → 用户确认 → 晋升 long_term → 告知。用户说「确认记忆」「记住这个」「锁定这条记忆」时触发。
  Find candidate memory → user confirms → promote to long_term → notify.
shepherd_category: process
process_contract:
  generates_flow:
    template: memory-confirm-flow
    version: "1.0.0"
  auto_story: false
  triggers:
    - id: main
      patterns:
        - '确认.*记忆'
        - '记忆确认'
        - '锁定.*记忆'
        - '记住这个'
        - '这条.{0,3}记忆'
      priority: 13
  steps_embed_mode: html_comment
  estimated_duration: "1-2 min"
  tools_required: []
  min_steps: 3
  edit_permission: reviewed
compatibility: "无强制工具依赖 — 候选来自上下文记忆注入块；晋升由记忆系统 MemoryBackend.promote_tier 完成"
---

# Memory Confirm · 记忆确认

> 找候选记忆 → 用户确认 → 晋升 long_term → 告知。确认是用户主动的，绝不擅自晋升。

用户说「确认记忆」「记住这个」「锁定这条记忆」时触发。

## 前置条件 · Prerequisites

- 上下文已注入记忆块（MemoryGate 记忆注入，含候选/短期记忆）
- 目标记忆存在（若找不到候选 → 回到用户澄清）

<!-- PROCESS_STEPS_BEGIN -->
### Step 1: 查找候选记忆 · Find candidate memory
- **动作**：从上下文中的记忆注入块找到目标记忆（用户提到的内容/事件/偏好）
- **输入**：用户消息 + 上下文记忆注入块
- **输出**：`{candidate: {id, content, tier}}`
- **检查点**：候选记忆唯一且内容匹配用户所指 ✅
- **异常**：
  - 找不到候选 → 告知用户「记忆注入块中无匹配项」，请用户补充
  - 多个候选 → 列出供用户选择

### Step 2: 用户确认 · User confirmation
- **动作**：向用户复述记忆内容并等待明确确认（「确认锁定这条吗？」）
- **输入**：Step 1 的候选记忆
- **输出**：用户确认信号（是/否）
- **检查点**：用户明确确认后才继续 ✅
- **异常**：
  - 用户否定 → 终止流程，不晋升
  - 用户修改内容 → 按修改后的内容重新确认

### Step 3: 晋升 long_term · Promote to long_term
- **动作**：将记忆晋升为 long_term（MemoryBackend.promote_tier；若当前会话无直接工具，向用户说明并交由记忆系统 Curator 定期处理）
- **输入**：Step 1 候选记忆 id + 用户确认
- **输出**：`{promoted: true, tier: "long_term"}`
- **检查点**：晋升成功（tier=long_term）✅
- **异常**：
  - 晋升失败 → 告知用户稍后重试或手动记录
  - 无直接工具 → 明确告知处理路径，不假装成功

### Step 4: 告知完成 · Notify completion
- **动作**：告知用户「记忆已确认并锁定」
- **输入**：Step 3 的晋升结果
- **输出**：告知消息
- **检查点**：用户已收到完成通知 ✅
- **完成** ✅
<!-- PROCESS_STEPS_END -->

## 铁律 · Iron Law

```
NO PROMOTION WITHOUT USER CONFIRMATION
没有用户确认，禁止晋升记忆。
```

## 常见陷阱 · Common pitfalls

- **禁止擅自晋升** — 用户没说确认，不能把短期记忆当长期记忆
- **禁止假装成功** — 工具不可用时如实说明，不虚构「已锁定」
- **禁止确认时改内容** — 复述必须忠实原文，不添油加醋
