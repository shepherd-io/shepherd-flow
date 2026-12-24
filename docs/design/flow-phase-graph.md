# 阶段图：依赖 / 并行 / 汇合 / 返工

> 项目：Shepherd · 类型：设计 · 状态：accepted（2026-11-29，036 阶段 3 落地）
> 前置阅读：[生命周期与执行 Flow](lifecycle-and-execution-flow.md)、[主次绑定与 Flow 角色](flow-binding-roles.md)

## 一、问题

Phase 结构此前只有两条隐性规则：

- `flow_phases.sequence` 一个整数；
- `refresh_phase_statuses` 只把「前一个阶段完成」当成「下一个阶段开始」（`i+1`）。

于是三件事表达不了：**并行分支**（两个阶段同时开工）、**汇合**（等齐两个入边）、
**返工**（回到某一步重做，而不是整条 Issue 打回）。`task_dependencies` 表虽然早已存在，
但**没有任何写入方**，任务级依赖同样是死数据。

## 二、结论

阶段之间的关系是**图的边**，不是状态、也不是排序字段：

> **`depends_on` 表达初始执行的偏序（必须无环）；`rework` 表达返工回路（允许有环，
> 但不参与初始解锁）。阶段状态由「Task 集合 + 入边完成 + 检查点结果」推导出来。**

三条落地纪律：

1. **图落在显式边表**，不塞 JSON：成环判定要能沿边遍历；返工边是历史事实，
   要能只增不改地审计。
2. **状态不由边直接写**：边只回答「能不能开始」，阶段停在哪个状态由 Task 集合 +
   入边推导（`phase_graph.derived_statuses`）。
3. **老库不改行为**：没有 `depends_on` 边的 Issue 继续按 `sequence` 推导 ——
   新表为空既不能读成「全部解锁」，也不能读成「全部卡死」。

## 三、存储

### 3.1 `flow_phase_edges`（`migrations/037_flow_phase_edges.sql`）

| 列 | 说明 |
| --- | --- |
| `edge_id` | 主键，`edge-<uuid12>` |
| `issue_id` | 所属 Issue（边不跨 Issue） |
| `from_phase_id` | 前置阶段（先做） |
| `to_phase_id` | 后继阶段（等它完成） |
| `edge_kind` | `depends_on` / `rework` / `handoff` |
| `created_at_ms` | 写入时刻（epoch ms，写入方显式赋值） |

- 唯一约束 `(issue_id, from_phase_id, to_phase_id, edge_kind)` ⇒ 同一条边重复写是幂等，不是新事实。
- 两端外键指向 `flow_phases(id)` `ON DELETE CASCADE`：阶段被删，边跟着走。
- 索引：`(issue_id, edge_kind)` 给读面/推导；`(to_phase_id)` 给「谁能被解锁」。

`flow_phases` 只在同一迁移里补两条**非图**元数据：

- `parallel_group`：声明这几步属于同一并行批次。**人读/展示用，不参与解锁** ——
  解锁只看边，避免「分组名」变成第二套偏序。
- `join_policy`：汇合口径，当前只有 `all`（全部入边完成才解锁）。

`flow_phases.revision`（061 · 0.5.3 · #401）：阶段标题编辑的乐观锁版本号，
`INTEGER NOT NULL DEFAULT 1`。只在 `_RUNTIME_COLUMN_DDL` 声明（照 023
`flow_tasks.revision` 先例，不写进 `CREATE TABLE`），写入由
`PATCH /v1/phases/{phaseId}`（`flow/commands.py::update_phase_title`）显式
`revision = revision + 1` + `WHERE id = ? AND revision = ?` 的 CAS；读面
`IssueDetail.phases[].revision` 缺列兜底 1。不参与解锁，也不进阶段图推导。

## 四、推导规则（`src/shepherd/flow/phase_graph.py`）

按 `depends_on` 出拓扑序（同层保持 `sequence` 顺序），逐个阶段算「应然状态」：

```
awaiting_approval   → 原样保留（审批态，不解锁下游）
无任务               → 原样保留（没有任务就不推导，与改造前一致）
所有任务完成         → done
入边未全部完成       → 有任务动过 ⇒ in_progress（工作已发生，不能重锁）
                       否则 ⇒ open（锁定态）
入边满足且（有在跑的任务 或 有入边） → in_progress
根阶段（无入边）且未开工             → 保持原状态
```

要点：

- **汇合 = `all`**：`to` 的每条 `depends_on` 入边都 `done` 才解锁。
- **并行 = 没有边**：两个阶段只要前置相同（或都是根），就同时解锁。
- **返工导致重锁**：目标阶段被重开后不再是 `done`，它的下游按「入边未满足」退回 `open`。
- **`awaiting_approval` 永不被推导覆盖**：B 类审批的持久态不能被任务完成冲掉。

> 🔗 **阶段 4 接入点**：第三个输入「检查点结果」在 `flow_gate_results` 落地后接到
> `_derive_one` 的同一条分支上（最新有效 `rework` 结论 ⇒ 该阶段不算完成）。
> 阶段 3 不建那张表、也不猜它的语义 —— 免得两套 Gate 结论先于契约出现。

派生量（读面用，不落库）：

- `phase.blocked` / `phase.blocked_by`：`depends_on` 入边中未完成的前置阶段。
- `task.blocked` / `task.blocked_by`：`task_dependencies` 中未完成的前置任务。

**`blocked` 不是第五个任务状态**：它每次由依赖算出来，任务存储状态仍是
`open / in_progress / done`（阶段 4 换成四态时只改 `TASK_COMPLETE_STATES` 一处）。

## 五、写入路径

### 5.1 `create_issue` 的 `phases` 入参

阶段：

- `key` —— 引用名（不填 = 位置序号）；`depends_on` 支持 key / 序号 / 标题。
- `depends_on` —— 前置阶段，只表达初始偏序，**成环直接 400 `invalid_argument`**
  （`create_issue` 用三色 DFS 在事务外先拦；绕过它直接调 `phase_graph.record_edge`
  才拿到底层的 `flow_phase_cycle`）。
- `parallel_group`、`join_policy`（只接受 `all`）。

任务（`tasks`，`task_templates` 是同一字段的别名）：

- `depends_on` —— 裸引用 = 同阶段内的 key / 序号 / 标题；`<阶段>.<任务>` = 跨阶段。
- 写入 `task_dependencies`，`claim` 时未满足 ⇒ 409 `dependency_unmet`。

校验（引用存在 / 自环 / 成环）在**事务之前**做完：拒绝时一行都不写，
不会留下「有 Issue 没有阶段树」的半成品。

### 5.2 阶段生成（模板路径）

`flow/templates.py::create_phases_for_flow` 读模板步骤声明的 `depends_on`（步骤 id）
写边。当前内置 Flow 的 PROCESS_STEPS 都没有声明依赖 ⇒ 无边 ⇒ 顺序模式，
行为与改造前一致。模板写错（引用不存在 / 成环）只告警跳过单条边，不回滚已建好的
Issue/Phase —— 结构是可执行的，图只是偏序提示。

### 5.3 返工（`rework_to` 的写入口，阶段 4 的 Gate 复用）

`flow/db.py::apply_phase_rework(issue_id, targets, source_phase_id=...)`：

- 目标是 task ⇒ 只把该任务打回 `open`；目标是 phase ⇒ 把该阶段里已完成的任务打回。
- 写一条 `rework` 边：`from = 返工目标（先改）`、`to = 返工发起处（改完再验收）`，
  方向与 `depends_on` 的「前置 → 后继」一致；允许成环。
- 跑一次推导 ⇒ 下游按未满足的入边重新锁定。
- **不改 Issue 状态**：返工是执行层的事，Issue 仍停在 `in_progress`。

## 六、旧库兼容

判定口径只有一条：`dependency_map(issue_id)` 为空 ⇒ 走 `sequence` 顺序模式
（`_derived_statuses_sequence`，逐字等价于改造前的实现）。

- 老 Issue 没有边 ⇒ 行为不变（前一阶段完成解锁下一阶段）。
- 新表存在但该 Issue 没有边 ⇒ 同上（**不会**全部解锁，也**不会**全部卡死）。
- 没有边表（pre-037 的库）⇒ `has_edge_table()` 为假，读面 `phase_edges: []`、
  推导走顺序模式，不会抛。

## 七、验证

- 单元/集成：`tests/test_flow_phase_graph.py`（并行、汇合、环、返工、任务依赖、
  旧库兼容、读模型 `blocked`）。
- 全量回归：`pytest -v`；契约一致性 `tests/test_api_contract_conformance.py`
  （`Phase` / `PhaseEdge` / `Task` / `IssueInput` 已同步 `docs/contracts/api-v1.yaml`）。
- 手工核对：对一条真实的菱形 Issue 依次完成 root → A → B，观察 `flow_phases.status`
  在 `A/B` 同时 `in_progress`、`J` 直到两者都 `done` 才 `in_progress`。

## 八、明确不做的

- 不做联调 Gate 的 `pass` / `rework` 结论（阶段 4）。
- 不改生命周期状态枚举（`issues.status` / Task 四态）。
- 不动 version / sprint / custom fields / hooks。
- `join_policy` 只支持 `all`；`any` / `quorum` 等口径需要先说清语义再实现。
