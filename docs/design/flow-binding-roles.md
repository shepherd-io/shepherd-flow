# Flow 绑定主次模型：实现说明与迁移

> 类型：设计（实现说明） · 状态：已落地（阶段 1 + 2 / 5） · 2026-11-29
>
> 设计依据：[生命周期与执行 Flow](lifecycle-and-execution-flow.md) §3.3、
> [工作项状态与角色](work-item-status-and-roles.md) §3.0.1 / §8.2、
> [ADR](../ADR.md)「Issue 必须有唯一主 Flow，Sub Flow 按作用域补充」

## 一、结论

`issue_flow_bindings` 的每一行现在必须回答三件事：**谁**（`binding_role`）、
**挂在哪**（`scope_kind` / `scope_id`）、**还活着吗**（`state`）。

- 一个 Issue 最多一个 **active 主 Flow**（`primary` + `scope_kind='issue'`），
  它是初始 Phase / Task 切分的唯一来源。
- **Sub Flow** 只能挂 `phase` / `task`，每个作用域最多一个 active。
- 唯一性由**部分唯一索引**兜底，不靠调用方自觉。
- 换主 / 换子 = **新增一行 + 旧行标 `superseded`**，历史行不原地改。

阶段 1 交付**模型与迁移底座**（列 / 回填 / 索引 / DAO 原语）；阶段 2 交付
**行为层**：`create_issue` 原子写主绑定、`supersede_flow_binding`、启动守卫、
读模型投影（`primary_flow` / `flow_bindings`）与 `GET .../flow` 收口。

## 二、现状审计（落地前只读核对）

审计对象与结论（差异 = 与设计 §3.3 的差距）：

- `src/shepherd/flow/db.py`
  - `create_issue()` 只写 `issues.flow` / `issues.flow_status` —— **不写绑定行**。
  - `set_story_flow()` 只更新投影列，不落绑定历史。
  - `record_flow_binding()` 追加一行历史，但**没有角色 / 作用域 / 状态**：一行
    历史被默认当成「这条 Issue 的流程」，多行时谁是谁全靠读方猜。
  - `list_flow_bindings()` 按 `id` 升序返回全部行，字段只有
    `flow / bound_by / reason / source / 快照`。
- `src/shepherd/flow/commands.py`
  - `create_issue` 命令（`issue:create`）写 `issues.flow` 与 Phase / Task，
    **完全不写 `issue_flow_bindings`** ⇒ 命令侧建出来的 Issue 在新模型下没有主 Flow。
    这是阶段 2「同一事务原子写 primary 绑定」的直接缺口。
  - `dispatch` / `claim` / `start_run` 操作的是 **Task**（`flow_tasks.task_claims`），
    Issue 级 `assigned` / `in_progress` 迁移目前**还没有命令入口** ⇒ 启动守卫要等
    生命周期状态机落地后挂在「进入执行」的那一个入口上，现在没有第二条路可挂。
- `src/shepherd/flow/templates.py`
  - `resolve_template_snapshot()` 是绑定时刻快照的唯一写侧实现（031）。主次模型
    **不改**它：角色/作用域与模板版本是两件正交的事。
- `src/shepherd/api/reads.py`
  - `get_story_flow()` 取「`ORDER BY id DESC LIMIT 1`」的那一行当 Flow ——
    在 Sub Flow 与 `superseded` 行出现后，这会把**子 Flow 或历史行**当主 Flow 返回。
    阶段 2 应改为 `db.get_primary_flow()`（唯一读口）。
- 测试面：`test_flow_template_snapshot.py`（031 快照）、
  `test_story_binding_to_flow.py`（显式绑定通道）、
  `test_unified_story_trigger_delivery.py`（自动绑定的来源口径）、
  `test_flow_action_instruction_gate.py`（未绑定即无绑定行）、
  `test_flow_runtime_schema.py`（运行时必需列清单）。

## 三、本阶段落地

### 3.1 列（`RUNTIME_COLUMN_DDL` + `CREATE TABLE`，两处逐列一致）

- `binding_role`：`primary` | `sub`
- `scope_kind`：`issue` | `phase` | `task`
- `scope_id`：作用域 id（主 Flow ⇒ `issue_id`）
- `state`：`active` | `superseded`
- `origin`：`native` | `legacy` | `migrated`
- `superseded_at_ms`：停用时刻（epoch ms）；`NULL` = 从未停用

🔴 存量行的默认值是**空串（未分类）**，不是 `primary`/`active`。为什么：
`ALTER TABLE ADD COLUMN` 会在那一瞬间给所有老行同一个默认值 —— 如果默认就是
`primary + active`，同一个 Issue 的多行历史立刻变成「多条 active 主 Flow」，
随后要建的部分唯一索引当场建不起来（迁移失败，库停在半分类状态）。
分类必须是**一次显式的迁移动作**。

### 3.2 分类（`_migrate_flow_binding_roles`，唯一实现点）

判据是**数据条件**（`binding_role` 为空串），不是一次性标记 ⇒ 天然幂等：

- 无歧义的未分类行 → `primary` / `issue` / `active` / `origin='legacy'`、
  `scope_id = issue_id`。
- `flow_version` / `flow_digest` **一个字都不动**：老行没有版本事实，保持空串就是
  如实取值（读侧标 `legacy`）；拿今天的模板回填 = 伪造当时的事实。
- 没有任何绑定行的 Issue **不造行** ⇒ 保持 `unbound`。

`ensure_schema()` 每次读写都会调用它；只有真的存在未分类行时才写（一次
`SELECT ... WHERE COALESCE(binding_role,'')=''`）。健康库上零写锁。

### 3.3 部分唯一索引

```sql
CREATE UNIQUE INDEX idx_ifb_primary_active
   ON issue_flow_bindings(issue_id)
   WHERE binding_role = 'primary' AND state = 'active';

CREATE UNIQUE INDEX idx_ifb_sub_scope_active
   ON issue_flow_bindings(scope_kind, scope_id)
   WHERE binding_role = 'sub' AND state = 'active';
```

索引建在**回填之后**：未分类行不参与索引谓词，所以「有歧义的库」也能建起索引
（歧义行只是永远不算 active，等人工消歧）。

### 3.4 DAO 原语

- `record_flow_binding(..., binding_role=None, scope_kind=None, scope_id=None,
  state='active', origin=None)`，返回落库行的 dict。
  - 不传角色 ⇒ 默认 `primary`（旧调用兼容），**但唯一性照样检查**：
    已有 active 主 Flow 抛 `FlowBindingError(code='primary_flow_conflict')`，
    `detail` 带既有绑定的 `existing_binding_id` / `existing_flow`。
  - 主 Flow 只能是 `scope_kind='issue'`（`scope_id` 必须是 Issue 本身），
    否则 `primary_flow_scope_invalid`；子 Flow 只能 `phase` / `task` 且
    `scope_id` 必填，否则 `sub_flow_scope_invalid`；同作用域第二条 active 子 Flow
    抛 `sub_flow_conflict`。
  - 并发下预检被绕过时，由部分唯一索引兜住并映射回同一错误码（外键失败原样抛，
    不冒充冲突）。
- `list_flow_bindings()` 返回上述新字段；036 之前的库缺列时如实给 `''` / `NULL`。
- `get_primary_flow(issue_id)` = **主 Flow 的唯一读口**；没有 active 主 Flow
  （含「都已 supersede」与「036 之前的库」）一律 `None` —— 不猜。
- `migrate_flow_binding_roles(strict=True)` = 运维入口：有歧义就抛
  `FlowBindingMigrationConflict`（列出每条候选），无歧义则回填并建索引。

## 四、歧义：不自动选一条

同一 Issue 出现多条候选主 Flow 时（或「已有 active 主 Flow + 还有未分类老行」），
迁移**不选**，因为候选之间没有可靠优先级：按时间取最新 = 把「谁最后写过」当成
「谁是对的」；按名字排序 = 凭空造语义。

行为分两层，理由都是「一条脏数据不该让整个库读不了」：

- `ensure_schema()`（每次读写都跑）→ **不抛**：只回填无歧义的行，歧义行留作
  未分类，并按进程去重地打一条告警（列出 `binding#id / flow / source / created_at`）。
- `migrate_flow_binding_roles(strict=True)`（运维 / 测试）→ **明确报错**并列出候选。

人工消歧步骤：

1. 读候选：`FlowBindingMigrationConflict.conflicts`，或直接查
   `SELECT id, issue_id, flow, source, created_at FROM issue_flow_bindings WHERE issue_id = '<id>'`。
2. 决定哪条是主 Flow；其余行**显式**判为历史：
   `UPDATE issue_flow_bindings SET binding_role='primary', scope_kind='issue',
   scope_id=issue_id, state='superseded', origin='legacy',
   superseded_at_ms=<epoch_ms> WHERE id=<要停用的行>;`
3. 备份后按需把 `issues.flow` 对齐到新的主 Flow（读面以绑定行为准，这一步只修投影）。
4. 再跑 `migrate_flow_binding_roles(strict=True)`，确认 `conflicts == []`。

## 五、迁移顺序（为什么是这个顺序）

1. `_migrate_issue_table_names` / `_migrate_issue_column_names` —— 表/列改名的既有前置。
2. `CREATE TABLE IF NOT EXISTS` —— 新库直接带六列（默认空串）。
3. `_ensure_state_integrity_schema` —— 老库 `ALTER TABLE ADD COLUMN` 补六列（仍是空串）。
4. `_migrate_flow_binding_roles` —— 分类（回填）+ 建两条部分唯一索引。
5. `conn.commit()` —— 全程一个事务：补列、回填、建索引要么一起成立，要么一起不成立。

不删旧列、不丢历史行、不新增迁移文件（`flow.db` 的表由 `ensure_schema()` 幂等自愈，
本仓既有约定；`migrations/` 只作可审阅契约）。

## 六、阶段 2 落地（行为层）

### 6.1 命令服务：一处 SQL、一处判定

| 能力 | 入口 | 说明 |
| --- | --- | --- |
| 写主绑定 | `db.record_flow_binding(..., conn=…)` | 阶段 1 的 DAO 原语；新增 `conn` 参数 = 在调用方事务内写（`_record_flow_binding_body` 不 commit / close） |
| 停用绑定 | `db.supersede_flow_binding(binding_id / story_id+flow)` | 只改 `state` + `superseded_at_ms`；旧行再写 ⇒ `flow_binding_superseded` |
| 主 Flow 读口 | `db.get_primary_flow(issue_id, conn=…)` | 唯一读口；未分类 / sub / superseded 行一律不算 |
| 启动守卫 | `db.require_primary_flow(issue_id, conn=…, surface=…)` | 可复用判定；没有 active 主 Flow ⇒ `primary_flow_required`，**不写库** |
| 工具层显式绑定 | `tools/issue.flow_bind_handler` → `trigger.bind_flow` | 收敛到同一条 `record_flow_binding`，不再有第二套 SQL；`FlowBindingError` 原样转成 `rejected` 回话 |

### 6.2 `create_issue`：主绑定与 Issue 同一事务

`commands.create_issue` 的顺序是**判定 → 落 Issue（含 `issues.flow` 投影）→
落 `primary` 绑定 → 落 Phase/Task → 事件 → 幂等结果**，全部在同一个
`BEGIN IMMEDIATE` 事务里：

- 传 `flow` ⇒ 恰好一条 `binding_role=primary / scope_kind=issue /
  scope_id=<issue_id> / state=active / origin=native`；`issues.flow` 与
  `flow_status='bound'` 作为兼容投影同时写入。
- 不传 `flow` ⇒ 裸 Issue（`status='open'`、零绑定行、`primary_flow` 为 `null`），
  **不伪造主 Flow**。
- 绑定写失败（含 `primary_flow_conflict` / 作用域非法）⇒ 事务 `ROLLBACK`，
  Issue / Phase / Task / 幂等行都不留；命令层把 `FlowBindingError.code`
  原样作为信封 code 返回（HTTP 400/409 见 `commands._HTTP_STATUS`）。
- 事务内**不做**迁移：`ensure_schema(path)` 在事务外先跑（补列 + 回填自成事务）。

### 6.3 启动守卫挂在哪（只读定位的真实入口）

| 入口 | 是否写 `issues.status ∈ {assigned, in_progress}` | 处理 |
| --- | --- | --- |
| `db.update_story_status` | 是（`assigned` / `in_progress`） | 加 `require_primary_flow`（判定与写在同一个连接） |
| `tools/issue_flow.advance_handler` | 否（委托 `start_issue`；阶段推进顺带开始） | 不再直接写 `issues.status`，开始写入统一由 `start_issue` 承担 |
| `flow/lifecycle_actions.start_issue` | 是（`open → in_progress`，走 `_apply_update`） | 只接受 `open`，否则 `invalid_transition`；不要求主 Flow，一行不写 |
| `db.reopen_story` / `db.reopen_story_detail` | 是（`archived → in_progress`，阶段 3.5 起） | 按 active 主 Flow 二分：有 ⇒ `in_progress`；没有 ⇒ `open`（不伪造主绑定、不借恢复绕守卫） |
| `commands.claim` / `start_run` | **否**（只写 `task_claims` / `flow_tasks` / `runs`） | 不动：Task 级领取不等于 Issue 进入执行态，硬挂上去只会把租约语义搅乱 |
| `flow/phase_approval.py`（阶段审批放行） | **否**（只写 `flow_phases.status` 与 `issue_phase_approvals`） | 不动：阶段状态 ≠ Issue 执行态；Issue 进 `in_progress` 仍由 `advance` 那一刻问守卫 |
| `commands.create_issue` | 否（写 `open`） | 不动：新建即待办，`flow` 与主绑定在同一事务里落下 |
| Issue 级 `assigned` 命令 | **不存在**（阶段 3 生命周期状态机才落地） | 不挂在空路径上；守卫函数已就绪，新入口接线即可 |

**0.4.0 增补（First Owner，设计基线）**：首个 Task claim 在 Issue 无 `assignee` 时由同一事务写
`assignee` + `first_owner_uid` / `first_owner_at_ms`，但**仍不**改 `issues.status`（不隐式
`open -> in_progress`），不触发 `require_primary_flow`，也不阻断其他 Task claim。见
[工作项状态与角色](work-item-status-and-roles.md) §2.1。

**全量审计口径**：仓库里写 `issues.status` 的地方只有 `flow/db.py`（`update_story_status` /
`archive_story` / `_archive_unchecked` / `reopen_story_detail` / `delete_issue`）、
`flow/commands.py`（`complete` 写 `done`）与 `tools/issue_flow.py`（`advance` 写
`in_progress`）。上表把每一条「能写到 `assigned` / `in_progress` 的路径」都点了名：
要么挂了 `require_primary_flow`，要么明确列进「不适用」并给出理由 —— 新增入口时先回到
这张表登记，不要只在入口内部写一句判断。

对存量数据的口径：31 条已分类为 `primary/issue/active` 的 legacy 绑定**照常放行**；
108 条无绑定的 Issue（以及迁移留作歧义的未分类行）**不可开始** —— 只读、可对话、
可绑 Flow，只是不能进入 `assigned` / `in_progress`。

~~`db.reopen_story`（`archived → in_progress`）不设守卫~~ —— **该说法已废止（阶段 3.5）**。
旧理由「恢复既有工作 ≠ 开始新工作」在生产数据上站不住：119 条 archived 里大量 Issue
没有主绑定，一律写 `in_progress` 等于给裸 Issue 开了一扇绕过守卫的后门。现行口径是
**两种落点**（见上表）：

- 有 active 主 Flow ⇒ `archived → in_progress`（这才是「恢复既有工作」，31 条 legacy
  主绑定走这条）。
- 没有 active 主 Flow ⇒ `archived → open`，**不进 `in_progress`**，且**不伪造**主绑定：
  归档照样能恢复到待办，只是先绑主 Flow 才能开始（108 条 unbound Issue 走这条）。
- 不动 `reopen` 的权限与「归档 / 解档」语义：它仍然只对 `archived` 生效，非归档目标
  `reopen_story` 仍返回 `False`，重复 reopen 幂等（第二次一行不写）。

调用方用语也同步：`story_archive(action='reopen')` 回话带 `new_status` /
`primary_flow_required`（`open` 时附「先绑定主 Flow 才能开始」的 `hint`），`/continue`
对同一落点用 `commands.story_reopened_unbound` 文案，框架事件用
`story.tool_reopened_unbound` —— 三处口径一致，不能让用户以为「已恢复」就等于「已开工」。

### 6.4 读模型

- `GET /v1/issues/{issueId}`（含旧路径 `/v1/stories/{id}` 与项目内短路径）新增
  `flow_bindings[]`（`binding_role` / `scope_kind` / `scope_id` / `state` / `origin` /
  快照 / `superseded_at_ms`）与 `primary_flow`（`binding_id` / `flow` / 快照 /
  `scope_kind` / `scope_id` / `origin` / `bound_at_ms`；无 ⇒ `null`）。
  未分类行**如实**带空串 role / state，读面不改写历史。
- 列表 `GET /v1/projects/{id}/issues` 同样带 `primary_flow`（一条 SQL 批量取，
  不做 N+1）。
- `GET /v1/issues/{id}/flow` 改为只认 **active 主 Flow**：Sub Flow、`superseded`
  行、未分类行都顶不掉主 Flow。`snapshot_source`：`binding`（主行带快照）/
  `legacy`（主行是老行） / `unbound`（没有 active 主 Flow）。
- 「整个 `binding_role` 列都还不存在」的历史库（pre-036）按旧读法取最后一行、
  标 `legacy`（`GET .../flow` 与详情 `primary_flow` 同一口径）—— 那时没有
  sub / superseded 概念，读面不因未迁移而报错；一旦迁移跑过（列存在），未分类
  行不会被当成主 Flow。

### 6.5 错误码（阶段 2 全部可达）

`primary_flow_required` / `primary_flow_conflict` / `primary_flow_scope_invalid` /
`sub_flow_scope_invalid` / `sub_flow_conflict` / `flow_binding_superseded`
（HTTP：required / conflict / superseded = 409，scope_invalid = 400；
`api/errors.py::ENVELOPE_CODES` 与 `api-v1.yaml` 的 `Error.code` enum 同批登记）。

## 七、验证

```bash
# 阶段 1（列 / 索引 / 回填 / 歧义 / DAO）
.venv/bin/python -m pytest tests/test_flow_binding_roles.py -q

# 阶段 2（绑定命令 / supersede / create_issue 原子性 / 读模型 / 启动守卫）
.venv/bin/python -m pytest tests/test_flow_binding_stage2.py -q

# 阶段 3.5（reopen 两种落点 / 写入口审计 / 调用方回话）
.venv/bin/python -m pytest tests/test_flow_reopen_guard.py tests/test_story_lifecycle.py -q
.venv/bin/python -m shepherd.locales check

# 相关既有用例（不回归）
.venv/bin/python -m pytest \
  tests/test_flow_template_snapshot.py \
  tests/test_story_binding_to_flow.py \
  tests/test_flow_runtime_schema.py \
  tests/test_unified_story_trigger_delivery.py \
  tests/test_flow_action_instruction_gate.py \
  tests/test_flow_bound_story_no_reask.py \
  tests/test_story_flow_notify.py \
  tests/test_api_contract_conformance.py -q
```

生产库形态核对（只读副本上跑，不动线上库）：31 条现有绑定回填为
`primary/issue/active/legacy`、`scope_id == issue_id`、快照列保持空；
108 条无绑定 Issue 保持 `unbound`（`primary_flow = null`、不可开始）；
`migrate_flow_binding_roles(strict=True)` 返回 `conflicts=[]`。

