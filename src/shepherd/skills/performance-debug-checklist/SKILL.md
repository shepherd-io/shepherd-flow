---
name: performance-debug-checklist
description: >-
  性能问题 bug 排查检查清单。使用场景：响应慢、卡顿、耗时高、延迟大、
  瓶颈定位。与 bug-fix-flow 配合使用。
  Use when debugging performance issues — slow responses, lag, high latency,
  bottleneck hunting. Companion to bug-fix-flow.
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

# Performance Debug Checklist · 性能排查检查清单

> **配合 bug-fix-flow 使用**：骨架步骤（复现→根因→修复→回归）见 `bug-fix-flow`，
> 本清单只提供**性能专属要点**。
> ⚠️ 内容为初版精简版，后续迭代精化。

## 性能核心原则 · Core principles

- **没有基线就没有性能问题**——先量化「慢」：正常值多少？现在多少？目标多少？
- **先定位再优化**——用 profiling 找瓶颈，不凭直觉猜热点
- **一次只优化一个瓶颈**——多处优化一起上，无法归因收益

## Step 1 · 复现要点（对应 bug-fix-flow Step 1）

- [ ] 建立指标基线：耗时、QPS、内存、CPU，明确「慢」的量化定义
- [ ] 复现场景：压测/真实流量/特定操作，记录负载条件（并发数、数据量）
- [ ] 确认范围：全站慢还是单接口/单页面慢？偶发还是持续？

## Step 2 · 根因要点（对应 bug-fix-flow Step 2）

- [ ] Profiling：CPU profiler / 慢日志 / APM trace，定位最耗时的函数或调用段
- [ ] 数据库：慢查询日志、缺索引、N+1、锁等待、连接池
- [ ] 外部依赖：第三方 API 延迟、网络往返、序列化开销
- [ ] 资源竞争：线程池/连接池耗尽、GC 压力、内存泄漏
- [ ] 算法/复杂度：不必要的大数据量遍历、重复计算、未用缓存

## Step 3 · 修复要点（对应 bug-fix-flow Step 3）

- [ ] 最小改动：加索引/加缓存/剪枝循环/异步化，一次一个
- [ ] 修复后立即对比基线，量化收益
- [ ] 不引入新问题：缓存一致性、异步时序、资源释放

## Step 4 · 回归要点（对应 bug-fix-flow Step 4）

- [ ] 同一压测场景复测，对比耗时/QPS 基线
- [ ] 高负载下的稳定性：内存不增长、无 OOM、无连接泄漏
- [ ] 交接文档：基线数据、优化项、收益、残余风险

## 红旗信号 · Red flags — STOP

- 「我觉得是这里慢」——没有 profiling 数据的猜测不可接受
- 没有基线就宣称「优化了 50%」

**出现以上信号 → 回到 bug-fix-flow Step 1，重新收集证据。**
