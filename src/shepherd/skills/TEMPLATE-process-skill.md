---
name: <flow-name>
description: >-
  <一句话描述：这个 Flow 解决什么问题、什么场景触发>
  <English description>
shepherd_category: process
process_contract:
  generates_flow:
    template: <flow-name>
    version: "1.0.0"
  auto_story: true            # 工具型 flow（shared-memory-* 等）必须显式 false：唯一命中会自动建 Story
  triggers:                   # 触发声明（引擎启动自动扫描 SKILL.md，无需改框架代码）
    - id: main
      patterns:
        - '<触发词1>'
        - '<触发词2>'
      priority: 16            # 核心 90-100 / 一般 10-20 / 第三方 <10
  steps_embed_mode: html_comment
  estimated_duration: "<预估耗时>"
  tools_required:
    - <工具1>
    - <工具2>
  min_steps: <步骤数，>=4 用流程型>
  edit_permission: reviewed
compatibility: "<兼容性说明>"
---

# <Flow 名称>

> <一句话定位>

<触发说明：用户说什么词/场景触发本 Flow>

## 核心理念 · Core principle

> <核心原则，一句铁律式的话>

## 前置条件 · Prerequisites
- <前置条件 1>
- <前置条件 2>

<!-- PROCESS_STEPS_BEGIN -->
### Step 1: <阶段名 · 动作>
- **动作**：<做什么>
- **输入**：<输入>
- **输出**：<输出>
- **检查点**：<通过条件>。 ✅
- **异常**：
  - <异常 1> → <处理>

### Step 2: <阶段名 · 动作>
- **动作**：<做什么>
- **输入**：<输入>
- **输出**：<输出>
- **检查点**：<通过条件>。 ✅
- **异常**：
  - <异常 1> → <处理>

### Step 3: <阶段名 · 动作>
- **动作**：<做什么>
- **输入**：<输入>
- **输出**：<输出>
- **检查点**：<通过条件>。 ✅
- **完成** ✅
<!-- PROCESS_STEPS_END -->

## 常见陷阱 · Common pitfalls
- <陷阱 1>
- <陷阱 2>

## 改进历史 · Changelog
- v1.0.0: 初始版本（<创建人/来源>）
