---
name: shared-memory-write-flow
description: >
  Standard workflow for writing to shared memory in the Shepherd
  team. Determines scope, extracts content, writes with fallback,
  and verifies. Notification is handled automatically by each
  agent's unread cursor on next context injection.
shepherd_category: process
process_contract:
  generates_flow:
    template: shared-memory-write-flow
    version: "1.0.0"
  auto_story: false
  triggers:
    - id: main
      patterns:
        - '写入共享'
        - '通知.*羊'
        - '告诉.*羊'
        - '共享给'
        - '写.*共享'
        - '记录到共享'
      priority: 15
  steps_embed_mode: html_comment
  estimated_duration: "1-3 min"
  tools_required:
    - fact_store
    - kanban_comment
  min_steps: 4
  edit_permission: reviewed
compatibility: "Requires fact_store + kanban tools"
---

# Shared Memory Write · 共享记忆写入

Standard workflow for writing to the Shepherd team's shared memory layer.
Uses the v1.2 scope model + unread cursor mechanism — notification is
automatic, no manual push needed.

<!-- PROCESS_STEPS_BEGIN -->
### Step 1: 确认共享目标与作用域 · Confirm scope
- **动作**：确定共享记忆的接收方，映射为 scope
- **输入**：当前对话上下文
- **输出**：`{scope: "agent:<agent-name>"|"team"|"user", target_name: "<target>"}`
- **映射规则**：
  - 指定具体羊 → `scope=agent:<name>`
  - 所有羊都需要知道 → `scope=team`
  - 仅用户相关 → `scope=user`（不走共享信号，走原有用户记忆）
- **检查点**：scope 合法（team / agent:* / user），目标存在 ✅
- **异常**：
  - 无法确定接收方 → 默认 scope=team，加备注「未指定接收方」
  - 目标 Agent 不存在 → 询问用户确认

### Step 2: 提取共享内容 · Extract content
- **动作**：从当前对话中提取需要共享的核心事实
- **输入**：Step 1 的 scope + 当前对话
- **输出**：`{predicate: "decision", object: "...", confidence: 0.9}`
- **检查点**：predicate 和 object 非空，confidence ≥ 0.7 ✅
- **异常**：
  - 内容模糊 → 请用户确认或补充
  - 多事实混杂 → 拆分为多条分别写入

### Step 3: 写入共享记忆 · Write to shared memory
- **动作**：调用 write_signal 工具，signal_type='shared_memory'
- **输入**：Step 1 的 scope + Step 2 的内容
- **输出**：`{memory_id: "...", status: "stored"}`
- **检查点**：write_signal 返回以 '✅' 开头 ✅
- **异常**：
  - 写入失败 → 重试(1次) → 仍失败 → 告知用户
  - 重复内容 → write_signal 自带去重，提示用户

### Step 4: 验证写入 · Verify write
- **动作**：回读确认内容、scope 正确
- **输入**：Step 3 的 memory_id
- **输出**：`{verified: true, scope: "...", content: "..."}`
- **检查点**：回读内容与写入一致，scope 正确 ✅
- **异常**：
  - 回读失败 → 标记「待验证」
  - 内容不一致 → 删除后重新写入

### Step 5: 记录完成 · Log completion
- **动作**：记录操作日志，确认流程闭环
- **输入**：Step 3 的 memory_id + Step 4 的验证结果
- **输出**：操作日志
- **检查点**：日志写入成功 ✅
- **说明**：目标羊的通知由游标自动完成——下次 context 注入时自动拉取 `created_at > cursor` 的记忆作为新信号
- **完成** ✅
<!-- PROCESS_STEPS_END -->

## 通知机制 · Notification mechanism

不再需要 Step 5 主动推送。共享记忆写入后：
1. 目标羊下次被调度 → context 注入层自动查询 `created_at > cursor`
2. 新记忆作为「📨 共享记忆（新信号）」注入当前对话上下文
3. 注入后游标自动更新——同一条记忆不再重复出现

就像群的「未读消息」——写入方只管写，接收方上线自动收。
