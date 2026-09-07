---
name: kanban-create-task-flow
description: >
  流程化看板任务创建 · Process-driven kanban task creation.
  4-step process: clarify requirements → assign executor → create task →
  verify creation. Ensures tasks are created with proper assignee, body,
  and notification subscription.
shepherd_category: process
process_contract:
  generates_flow:
    template: kanban-create-task-flow
    version: "1.0.0"
  auto_story: false
  triggers:
    - id: main
      patterns:
        - '(?:创建|建|新建).*看板.*任务'
        - 'kanban.*create.*task'
        - '分配.*任务.*看板'
        - '派发.*任务'
        - '看板任务'
      priority: 11
  steps_embed_mode: html_comment
  estimated_duration: "1-2 min"
  tools_required:
    - terminal
    - send_message
  min_steps: 4
  edit_permission: reviewed
category: devops
compatibility: "Requires hermes kanban CLI + send_message"
---

# 流程化看板任务创建 · Kanban Task Creation

Standard workflow for creating kanban tasks with proper assignee,
structured body, and notification subscription. Ensures all tasks
follow the team's kanban conventions.

## 前置条件 · Prerequisites
- hermes CLI 已安装 · hermes CLI installed
- 已知目标执行者 profile 名称 · Known target profile name
- 已知任务内容和验收标准 · Known task content and acceptance criteria

<!-- PROCESS_STEPS_BEGIN -->
### Step 1: 确认任务信息 · Confirm task details
- **动作**：从用户消息中提取任务标题、描述、执行者
- **输入**：用户消息 + 上下文
- **输出**：`{title, description, assignee, body}`
- **检查点**：title 非空, assignee 为有效 profile 名称 ✅
- **异常**：
  - 信息不完整 → 询问用户补充缺失字段
  - assignee 不存在 → 提示用户确认目标执行者

### Step 2: 构建任务 Body · Build task body
- **动作**：按团队规范构建结构化 body
- **输入**：Step 1 的 title + description
- **输出**：格式化的 body 文本（含验收标准、设计文档引用等）
- **检查点**：body 非空, 包含必要的结构信息 ✅
- **异常**：
  - body 为空 → 回退到仅 title 的模式
  - 设计文档路径缺失 → 提示用户补充

### Step 3: 创建看板任务 · Create kanban task
- **动作**：执行 `hermes kanban create --assignee <name> --body "<body>" "<title>"`
- **输入**：Step 1 的 assignee + title + Step 2 的 body
- **输出**：`{task_id, status}`
- **检查点**：返回有效的 task_id ✅
- **异常**：
  - hermes CLI 不可用 → 告知用户安装
  - 创建失败 → 检查 board 是否在 default, 重试(1次)

### Step 4: 验证创建并通知 · Verify and notify
- **动作**：回读确认任务已创建, 告知用户 task_id
- **输入**：Step 3 的 task_id
- **输出**：通知用户的消息
- **检查点**：`hermes kanban show <task_id>` 返回有效任务 ✅
- **异常**：
  - 回读失败 → 标记「待验证」
  - 任务状态异常 → 告知用户手动检查
- **完成** ✅
<!-- PROCESS_STEPS_END -->

## 团队规范 · Team conventions
- 始终在 `default` 看板上操作
- `--body` 中英文混合时注意 cron 环境的中文审批拦截
- 创建后负责人应执行 `notify-subscribe`
- 任务 title 用 `【项目】` 前缀区分

## 常见陷阱 · Common pitfalls
- `kanban create` 不接受 `--board` 参数，board 由当前 active board 决定
- cron 环境中 `--body` 含中文会触发 confusable unicode 检测
- 确保先用 `hermes kanban boards switch default` 确认当前 board
