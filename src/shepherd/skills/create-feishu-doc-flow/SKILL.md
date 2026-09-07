---
name: create-feishu-doc-flow
description: >
  创建飞书云文档的标准流程 · Create Feishu cloud document workflow.
  5-step process: confirm doc info → preprocess content → create doc →
  handle permissions → report results. Engine-driven with checkpoint
  verification at each step.
shepherd_category: process
process_contract:
  generates_flow:
    template: create-feishu-doc-flow
    version: "1.0.0"
  auto_story: false
  triggers:
    - id: main
      patterns:
        - '创建.*文档'
        - '飞书.*文档'
        - '写.*飞书.*文档'
        - '发布.*文档'
        - '做.*飞书.*文档'
        - 'lark-cli.*docs.*create'
      priority: 12
  steps_embed_mode: html_comment
  estimated_duration: "2-5 min"
  tools_required:
    - terminal
    - send_message
  min_steps: 4
  edit_permission: reviewed
category: feishu
compatibility: "Requires lark-cli + send_message tools"
---

# 创建飞书云文档 · Create Feishu Doc

Standard workflow for creating Feishu cloud documents from local Markdown files.
Uses lark-cli for document creation and handles permissions automatically.

## 前置条件 · Prerequisites
- lark-cli 已安装并认证 · lark-cli installed and authenticated
- 目标 Markdown 文件存在于工作区 · Target markdown file exists in workspace
- 文件内容符合飞书 Markdown 规范 · Content follows Feishu markdown spec

<!-- PROCESS_STEPS_BEGIN -->
### Step 1: 确认文档信息 · Confirm document info
- **动作**：询问用户确认文档标题和内容来源
- **输入**：用户消息
- **输出**：`{title, content_source, file_path}`
- **检查点**：文件存在且格式正确 ✅
- **异常**：
  - 文件不存在 → 提示用户提供正确路径
  - 文件为空 → 提示用户提供内容

### Step 2: 内容预处理 · Preprocess content
- **动作**：检查并修正 Markdown 转义问题（飞书管道符 `|` 表格会被降级）
- **输入**：Step 1 输出的文件路径
- **输出**：预处理后的内容或修正后的文件路径
- **检查点**：无未转义的特殊字符，无管道符表格 ✅
- **异常**：
  - 格式问题 → 自动修复（转义特殊字符）
  - 图片引用失效 → 移除或标记

### Step 3: 创建文档 · Create document
- **动作**：执行 `lark-cli docs +create` 创建飞书云文档
- **输入**：Step 2 输出的文件路径
- **输出**：`{document_id, url, permission_grant}`
- **检查点**：返回有效的 document URL ✅
- **异常**：
  - 网络超时 → 重试(1次，间隔 3s) → 仍失败 → 告知用户稍后重试
  - 认证失败 → 引导用户运行 `lark-cli auth login`
  - 内容格式错误 → 回到 Step 2 修正

### Step 4: 处理权限 · Handle permissions
- **动作**：检查并处理文档访问权限
- **输入**：Step 3 输出的 `permission_grant`
- **输出**：`{url, permission_note}`
- **检查点**：用户可正常通过链接访问 ✅
- **异常**：
  - permission_grant.status = 'skipped' → 告知用户手动授权步骤
  - permission_grant.status = 'failed' → 告知原因 + 手动授权步骤

### Step 5: 汇报结果 · Report results
- **动作**：发送文档链接 + 权限说明给用户
- **输入**：Step 4 的输出
- **输出**：发送给用户的消息
- **检查点**：消息已成功发送 ✅
- **完成** ✅
<!-- PROCESS_STEPS_END -->

## 决策树 · Decision tree

```
Step 3 失败？
├── 网络超时 → 重试(1次) → 仍失败 → 告知用户稍后→流程结束
├── 认证失败 → 引导用户 → 等待用户完成 → 重新 Step 3
└── 格式错误 → 回到 Step 2 → Step 2 → Step 3
```

## 常见陷阱 · Common pitfalls
- open_id 不是 user_id，不要混淆
- 权限 skipped 时需要告知用户手动授权
- 飞书管道符表格会被网关降级为纯文本，避免使用
