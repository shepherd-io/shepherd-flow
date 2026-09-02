---
name: backend-debug-checklist
description: >-
  后端接口/服务 bug 排查检查清单。使用场景：接口报错、500、超时、
  日志异常、中间件/缓存/DB 相关问题。与 bug-fix-flow 配合使用。
  Use when debugging backend/API/service issues — errors, 5xx, timeouts,
  slow queries, cache or DB problems. Companion to bug-fix-flow.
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

# Backend Debug Checklist · 后端排查检查清单

> **配合 bug-fix-flow 使用**：骨架步骤（复现→根因→修复→回归）见 `bug-fix-flow`，
> 本清单只提供**后端专属要点**，每段与 bug-fix-flow 对应 Step 对齐。
> 清单项格式与 bug-fix-flow 检查点一致，未来可由 ProcessEngine 合并为强制校验。

## 后端核心原则 · Core principles

- **日志是后端的第一现场**——先看日志，再猜代码。没有日志佐证的假设都是猜测
- **请求 ID 串全程**——用 trace_id / request_id 把一条请求的所有日志串起来
- **复现不了 = 没开始**——偶发问题更要先固定输入，否则修完无法验证

## Step 1 · 复现要点（对应 bug-fix-flow Step 1）

- [ ] 固定复现输入：请求方法 + 路径 + 参数 + Header + 请求体，完整记录
- [ ] 记录响应码 + 响应体 + 响应耗时（区分 5xx / 4xx / 超时 / 数据错）
- [ ] 确认环境：prod / staging / dev，以及代码版本（git commit / 部署版本）
- [ ] 拉取对应时间窗的服务端日志：错误栈、trace_id、慢查询日志
- [ ] 判断稳定性：稳定复现 → 逻辑问题；偶发 → 优先怀疑并发/时序/资源/连接池
- [ ] 向用户汇报：复现输入 + 环境 + 已收集的日志证据，等确认

## Step 2 · 根因要点（对应 bug-fix-flow Step 2）

- [ ] 沿调用链逐层查：入口路由 → 中间件/拦截器 → 业务逻辑 → 数据访问层 → 外部依赖
- [ ] 用 trace_id 串联该请求的所有日志段，定位第一个异常点
- [ ] 检查异常是否被吞：空 except、catch-all 返回 null、静默降级掩盖真错误
- [ ] 检查数据问题：空指针、类型转换、边界值、非法状态
- [ ] DB 层面逐项过：SQL 参数、索引是否命中、N+1 查询、死锁、事务边界、连接池耗尽
- [ ] 缓存层面：TTL、失效策略、缓存穿透 / 击穿 / 雪崩、缓存与 DB 不一致
- [ ] 外部依赖：第三方 API 超时、无重试或重试风暴、熔断是否误触发
- [ ] 配置层面：环境变量、开关、灰度配置与预期是否一致
- [ ] 验证假设：一次只验证一个变量，用最小实验确认（如直接跑那条 SQL）

## Step 3 · 修复要点（对应 bug-fix-flow Step 3）

- [ ] 修根因不修症状：不吞异常、不加 catch-all、不用「重启大法」掩盖
- [ ] 最小改动，不夹带重构，一次只改一处
- [ ] 补防御（按需）：空值校验、超时设置、重试 + 退避、降级开关、幂等处理
- [ ] 修复必须配套测试：单测覆盖根因路径 + 接口测试证明修复
- [ ] 数据库/配置类改动：确认迁移脚本 / 配置变更也一并提交，不留手改

## Step 4 · 回归要点（对应 bug-fix-flow Step 4）

- [ ] 全量接口测试 PASS，重点验证被改动的接口 + 依赖它的调用方
- [ ] 相邻功能回归：改了中间件 / 公共工具类 / DB 层的，重点查所有调用方
- [ ] 性能不劣化：改动涉及热点路径时，简单压测或对比耗时基线
- [ ] 日志/监控确认：错误率下降、无新增错误、trace 无残留异常
- [ ] 交接文档：根因、改动清单、验证结果、遗留风险、回滚方案

## 常见后端问题速查 · Quick index

- **接口 500** → 未捕获异常 / 空指针 / DB 异常 / 序列化失败
- **接口超时** → 慢查询 / 外部依赖阻塞 / 线程池或连接池耗尽
- **数据不一致** → 事务边界错误 / 缓存与 DB 不同步 / 并发写覆盖
- **偶发失败** → 连接池耗尽 / 竞态条件 / 超时配置过短 / 重试风暴
- **内存持续增长** → 连接未释放 / 缓存无上限 / 大对象滞留

## 红旗信号 · Red flags — STOP

- 「加个 try-catch 就好了」——这是掩盖症状，不是修复
- 「重启一下就好了」——没有根因解释的修复不可接受
- 改配置不验证、不跑测试直接上线
- 日志里查不到对应 trace_id——先确认日志没查对，再谈根因

**出现以上信号 → 回到 bug-fix-flow Step 1，重新收集证据。**
