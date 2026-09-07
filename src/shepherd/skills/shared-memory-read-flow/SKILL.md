---
name: shared-memory-read-flow
description: >
  共享记忆读取 · Read shared memory.
  查询共享感知层并汇报——禁止编造，只汇报实际读取内容。用户说「共享层有什么」「其他羊知道吗」「查共享」时触发。
  Query the shared perception layer and report only what was actually read — never fabricate.
shepherd_category: process
process_contract:
  generates_flow:
    template: shared-memory-read-flow
    version: "1.0.0"
  auto_story: false
  triggers:
    - id: main
      patterns:
        - '共享层'
        - '从共享'
        - '感知.*共享'
        - '其他.*羊.*知道.*吗'
        - '查.*共享'
      priority: 14
  steps_embed_mode: html_comment
  estimated_duration: "1-2 min"
  tools_required: []
  min_steps: 3
  edit_permission: reviewed
compatibility: "无强制工具依赖 — 从上下文 📨 共享记忆段落读取"
---

# Shared Memory Read · 共享记忆读取

> 查询共享感知层 → 汇报。核心铁律：**禁止编造** — 只汇报实际读取到的内容。

用户说「共享层有什么」「其他羊知道吗」「查一下共享」时触发。

## 前置条件 · Prerequisites

- 上下文已注入 `📨 共享记忆` 段落（Gateway 每次对话自动注入）

<!-- PROCESS_STEPS_BEGIN -->
### Step 1: 查询共享感知层 · Query shared perception layer
- **动作**：从上下文中的 `📨 共享记忆` 段落获取已有信号，识别与用户问题相关的条目
- **输入**：用户消息 + 上下文共享记忆段落
- **输出**：`{related_signals: [...]}`（相关信号列表，可为空）
- **检查点**：已扫描全部共享记忆段落，不遗漏相关条目 ✅
- **异常**：
  - 上下文无共享记忆段落 → 视为无信号，进入空结果处理
  - 信号过多 → 按相关性筛选，只汇报与问题相关的

### Step 2: 处理空结果 · Handle empty result
- **动作**：如果没有任何相关信号，明确告诉用户「共享层暂无相关信号」
- **输入**：Step 1 的查询结果
- **输出**：`{empty_notice: true}` 或跳过
- **检查点**：空结果时用户已收到明确告知 ✅
- **异常**：无

### Step 3: 汇报发现 · Report findings
- **动作**：用清晰的列表格式汇报实际读取到的内容（信号内容、来源羊、时间等）
- **输入**：Step 1 的相关信号列表
- **输出**：汇报消息（列表格式）
- **检查点**：汇报内容全部来自实际读取，**无任何编造** ✅
- **异常**：
  - 记忆内容模糊 → 注明不确定，不猜测补全
- **完成** ✅
<!-- PROCESS_STEPS_END -->

## 铁律 · Iron Law

```
NEVER FABRICATE — 只汇报实际读取到的内容
禁止编造不存在的数据 — 没有就是没有，明确说「暂无」
```

## 常见陷阱 · Common pitfalls

- **禁止脑补** — 不能因为「好像有」就汇报没读到的内容
- **禁止猜测来源** — 不确定哪只羊写的，就只报内容不报来源
