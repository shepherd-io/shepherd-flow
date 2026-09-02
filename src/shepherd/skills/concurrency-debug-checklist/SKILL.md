---
name: concurrency-debug-checklist
description: >-
  并发问题 bug 排查检查清单。使用场景：死锁、竞态条件、线程/进程问题、
  数据竞争、偶发且难以复现的 bug。与 bug-fix-flow 配合使用。
  Use when debugging concurrency issues — deadlocks, race conditions,
  thread/process problems, data races, flaky bugs. Companion to bug-fix-flow.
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

# Concurrency Debug Checklist · 并发排查检查清单

> **配合 bug-fix-flow 使用**：骨架步骤（复现→根因→修复→回归）见 `bug-fix-flow`，
> 本清单只提供**并发专属要点**。
> ⚠️ 内容为初版精简版，后续迭代精化。

## 并发核心原则 · Core principles

- **并发 bug 大多偶发**——能稳定复现说明大概率不是并发问题，先排除逻辑错误
- **竞态窗口是关键**——找「两个操作之间」的间隙：读-改-写、检查-执行、加锁前后
- **锁不是万能的**——锁顺序不一致 → 死锁；锁太粗 → 性能下降；忘记释放 → 资源耗尽

## Step 1 · 复现要点（对应 bug-fix-flow Step 1）

- [ ] 记录触发条件：并发量、触发时机（启动/高峰/特定操作）、频率
- [ ] 增加复现概率：提高并发数、加日志埋点、打开竞争检测器
- [ ] 收集现场：线程转储（thread dump）、goroutine 栈、锁等待信息

## Step 2 · 根因要点（对应 bug-fix-flow Step 2）

- [ ] 找共享状态：哪些变量/资源被多线程访问？读-改-写是否原子？
- [ ] 检查锁：锁顺序是否一致、是否覆盖所有路径、是否有死锁循环
- [ ] 检查原子性：+=、先检查后执行、懒加载是否线程安全
- [ ] 检查可见性：变量是否加 volatile/同步、缓存一致性
- [ ] 检查资源池：连接池/线程池耗尽、泄漏、队列堆积

## Step 3 · 修复要点（对应 bug-fix-flow Step 3）

- [ ] 最小改动：加锁/原子操作/不可变数据/单线程化，选最简方案
- [ ] 锁顺序统一，避免嵌套锁
- [ ] 修复必须配套并发测试：多线程压测、竞争检测器跑通

## Step 4 · 回归要点（对应 bug-fix-flow Step 4）

- [ ] 高并发重复压测（次数远大于复现频率）
- [ ] 竞争检测器无告警（如 Go race detector / TSAN）
- [ ] 交接文档：竞态窗口、修复方案、验证数据

## 红旗信号 · Red flags — STOP

- 「加个 sleep 就好了」——睡眠掩盖竞态，不是修复
- 无法复现就改代码——先想办法提高复现率

**出现以上信号 → 回到 bug-fix-flow Step 1，重新收集证据。**
