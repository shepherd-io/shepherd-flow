---
name: ops-flow
description: >-
  运维/维护类简单任务流程。使用场景：删除废弃 Story、清理遗留数据、处理掉线告警、
  批量维护操作等日常运维工作。比 coding-flow 轻量，不涉及代码开发。
  Ops/maintenance workflow for simple recurring tasks — cleanup, deletion,
  offline alerts, batch maintenance. Lighter than coding-flow.
shepherd_category: process
process_contract:
  generates_flow:
    template: ops-flow
    version: "1.0.0"
  auto_story: true
  triggers:
    - id: main
      patterns:
        - '删除废弃'
        - '清理'
        - '批量删除'
        - '批量清理'
        - '清理.*残留'
        - '清理.*遗留'
        - '删除.*残留'
        - '掉线'
        - '处理.*掉线'
        - '服务.*(状态|正常|异常)'
        - '网关.*(状态|掉线)'
        - '检查.*服务'
        - '进程.*状态'
        - 'OOM'
        - '内存.*(不足|排查|检查)'
        - '告警'
        - '监控.*异常'
        - '检查.*日志'
        - '查看.*日志'
        - '排查.*报错'
        - '错误日志'
        - '磁盘'
        - '空间不足'
        - '清理.*磁盘'
        - '缓存.*清理'
        - '例行维护'
        - '定期检查'
        - '巡检'
        - '维护'
        - '运维'
        - 'ops\b'
        - '备份'
        - '归档'
      priority: 96
  steps_embed_mode: html_comment
  estimated_duration: "5-30 min"
  tools_required:
    - story_list
    - story_view
    - story_delete
    - db_query
  min_steps: 3
  edit_permission: reviewed
compatibility: "Requires story tools + approval engine (story_delete 走 P0 审批)"
---

# Ops Flow · 运维维护流程

> 准备 → 执行 → 汇报。维护类任务的三段式轻量流程。
> 由牧羊人手动试验验证（story-xxxxxxxx ops-flow 验证）后经 create-flow 固化。

用户说「删除废弃」「清理」「维护」「处理掉线」「运维」「ops」等维护类指令时触发。

## 核心理念 · Core principle

> **范围先对齐，逐个处理，最后复盘。** 维护任务先列清单确认范围，再逐个执行验证，最后汇总复盘——避免误操作和遗漏。

与 coding-flow 的区别：coding-flow 是正式代码开发（需求→规划→实现→测试→交接），ops-flow 是轻量维护（准备→执行→汇报），不涉及代码开发。

## 前置条件 · Prerequisites
- 有明确的维护对象（废弃 Story / 遗留数据 / 掉线服务）
- 涉及删除的操作走审批引擎（story_delete P0 授权卡）

<!-- PROCESS_STEPS_BEGIN -->
### Step 1: 准备 Prepare — 对齐范围
- **动作**：列出候选清单（查询目标数据）→ 确认维护范围 → 向用户汇报清单并等待确认
- **输入**：维护指令 + 目标数据源
- **输出**：已确认的候选清单（含数量、范围、排序依据）
- **检查点**：清单已列出、范围已与用户确认。 ✅
- **异常**：
  - 清单为空 → 告知用户无候选目标，流程结束
  - 范围不明确 → 向用户确认筛选条件

### Step 2: 执行 Execute — 逐个处理并验证
- **动作**：逐个处理清单项（删除/清理/修复）→ 每项验证结果 → 记录处理状态
- **输入**：Step 1 的候选清单
- **输出**：每项的处理结果（成功/失败/跳过）+ 验证确认
- **检查点**：清单项已全部处理，每项有验证结果。 ✅
- **异常**：
  - 单项处理失败 → 记录失败原因，继续下一项（或按用户指示停止）
  - 涉及删除 → 走 story_delete 审批卡，用户批准才删

### Step 3: 汇报 Report — 汇总结果与复盘
- **动作**：汇总处理结果（成功/失败/跳过统计）→ 写复盘（流程问题/改进点）→ 向用户交付
- **输入**：Step 2 的处理记录
- **输出**：汇总报告 + 复盘建议
- **检查点**：汇总已交付、复盘已记录。 ✅
- **完成** ✅
<!-- PROCESS_STEPS_END -->

## 常见陷阱 · Common pitfalls
- **范围未确认就动手** — 批量操作前必须列清单给用户确认
- **删除不走审批** — 删除类操作必须走 story_delete 审批卡（P0）
- **只做不汇报** — 维护结果要汇总复盘，沉淀经验

## 改进历史 · Changelog
- v1.0.0: 初始版本（牧羊人 story-xxxxxxxx 试验验证 + create-flow 固化，2026-08-23）
