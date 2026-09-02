---
name: data-debug-checklist
description: >-
  数据/数据库 bug 排查检查清单。使用场景：数据不一致、查询结果错误、
  数据迁移问题、脏数据、校验失败。与 bug-fix-flow 配合使用。
  Use when debugging data/DB issues — inconsistent data, wrong query results,
  migration problems, dirty data, validation failures. Companion to bug-fix-flow.
shepherd_category: capability
capability_contract:
  domain: debugging
  injection_mode: on_demand
  requires_tools:
    - terminal
    - read_file
    - search_files
companion_flow: bug-fix-flow
compatibility: "Companion of bug-fix-flow; requires terminal + read_file + search_files"
---

# Data Debug Checklist · 数据排查检查清单

> **配合 bug-fix-flow 使用**：骨架步骤（复现→根因→修复→回归）见 `bug-fix-flow`，
> 本清单只提供**数据专属要点**。
> ⚠️ 内容为初版精简版，后续迭代精化。

## 数据核心原则 · Core principles

- **固定数据样本**——数据类 bug 高度依赖具体数据，先拿住能复现的那条数据
- **数据流是主线**——从源头到消费方逐层查：写入 → 存储 → 读取 → 展示
- **边界值最易出问题**——空值、极值、特殊字符、并发写入、迁移前后格式

## Step 1 · 复现要点（对应 bug-fix-flow Step 1）

- [ ] 固定复现数据：记录触发问题的数据样本（ID、字段值、边界值）
- [ ] 记录操作路径：哪个接口/函数写入？哪个读取？经过哪些转换？
- [ ] 确认数据来源：手工录入 / 导入 / 迁移 / 程序写入 / 外部系统

## Step 2 · 根因要点（对应 bug-fix-flow Step 2）

- [ ] 沿数据流逐层查：写入校验 → 存储格式 → 读取转换 → 展示逻辑
- [ ] 校验逻辑：缺失校验、类型转换错误、格式假设（如日期/时区/编码）
- [ ] 数据一致性：事务边界、缓存与 DB 不同步、并发写覆盖
- [ ] 迁移问题：字段缺省、类型变更、历史数据格式不兼容
- [ ] 脏数据：重复数据、孤儿记录、半成品数据（迁移中断）

## Step 3 · 修复要点（对应 bug-fix-flow Step 3）

- [ ] 最小改动：修正校验/转换/事务，一次一处
- [ ] 脏数据修复：写一次性修复脚本，先备份再改，可回滚
- [ ] 修复必须配套测试：覆盖边界值 + 历史数据兼容

## Step 4 · 回归要点（对应 bug-fix-flow Step 4）

- [ ] 复现数据重新走全流程 PASS
- [ ] 数据一致性验证：抽样对账、总量对比
- [ ] 交接文档：根因、修复、数据修复记录、遗留风险

## 红旗信号 · Red flags — STOP

- 直接改线上数据不备份
- 「数据不对就删了重导」——没有根因分析的修复不可接受

**出现以上信号 → 回到 bug-fix-flow Step 1，重新收集证据。**
