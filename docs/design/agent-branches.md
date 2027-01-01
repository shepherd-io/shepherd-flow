# 子智能体分支与可恢复运行

> 面向读者：维护 API / Flow 运行时的贡献者 · 前置阅读：[api-and-state-integrity.md](api-and-state-integrity.md)、[lifecycle-and-execution-flow.md](lifecycle-and-execution-flow.md)、[takeover.md](takeover.md)

智能体的子运行（subagent）与可恢复的长跑需要一套独立于「Task → run」短生命周期的持久层：以**分支**（branch）为隔离单位记录基线 / 头部提交与验收状态，以**运行**（run）为执行单位记录尝试（attempt）、检查点（checkpoint）、副作用（effect）与事件流（event），并把交付物写进已有的交付 / 验收表（泛化而非另起一套）。

本文描述 **0.3.0** 已落地的控制面 S0–S2f：S0（增量 schema、repository 层与只读 HTTP 视图）、S1a（agent run 生命周期：创建 / 认领 / 租约心跳 / 收尾 / 取消）、S1b（恢复语义：checkpoint / effect / reconcile / pause / resume）、S2a（route 选型）、S2b1–S2b3（context manifest、worktree + file_scope、env recipe / 指纹）、S2c1–S2c2（观测与唤醒收件箱、指令消息与分支干预）、S2d1–S2d2（handoff manifest、验收 / 复核 / 返工）、S2e1–S2e2（rebase 合回、放弃与审计还原）、S2f（Story 解绑 / 归档切换守卫）以及 F1（env 基线推进 / rework 自动 re-baseline）。**S3 Cron 不在 0.3.0**（留待 0.3.1）。

---

## 1. 为什么需要分支与可恢复运行

现有 ``runs`` 表绑定 Task 的一次领取（``claim_id`` + ``fence``），生命随 Task 交付结束；语义是「一个 Task 的一次尝试」。子智能体运行需要三件它没有的东西：

- **可恢复**：运行在租约过期 / 进程退出后可被重新领取，从**已验证**的检查点继续；attempt 是追加的历史，不是覆盖写；
- **可审计**：事件流、副作用对账状态（已发生 / 未发生 / 不确定）、检查点摘要都能事后还原；
- **分支隔离**：一次运行的工作基于确定的基线（commit / 快照 / 检查点 / 上下文摘要 / 配置预设代次），头部提交与验收结果独立记录，合回走 rebase + 复验，不直接推主干。

三者都不改变既有 Task 交付语义：``delivery_manifests`` / ``acceptance_tasks`` 泛化后照旧承接 Task 交付（``source_kind = 'task_delivery'``），子运行交付并排落在同一张表（``source_kind = 'agent_run'``），共享同一套验收与幂等规则。

---

## 2. 数据模型

七张新表 + 两张泛化表。表名、列名与约束的权威定义见 `src/shepherd/migrations/044_agent_branches.sql`，运行时 DDL 同列同约束地写在 `src/shepherd/flow/db.py::_ensure_agent_branch_schema()`。

### 2.1 标识与枚举约定

- **ID 一律前缀 + ULID**，前缀即种类：分支 `ab_`、运行 `ar_`、尝试 `ara_`、检查点 `acp_`、副作用 `aef_`、事件 `aev_`、合并 `abm_`；交付沿用 `dlv_`、验收沿用 `acc_`（或调用方传入的既有格式）。ULID 字典序等于时间序，可直接做二级排序键。
- **时间一律毫秒**（`*_at_ms`）；持久层不读时钟默认值以外的环境信息，测试可注入 `now_ms`。
- **分支状态**：`open` / `submitted` / `changes_requested` / `accepted` / `conflicted` / `merged` / `discarded`。
- **运行状态**：`queued` / `running` / `waiting` / `interrupted` / `succeeded` / `failed` / `cancelled`；`waiting` 必须带合法 `waiting_reason`。
- **尝试状态**：`active` / `succeeded` / `failed` / `interrupted` / `stale` / `cancelled`；触发来源 `start` / `resume` / `reclaim`。
- **检查点状态**：`prepared` → `verified`；只有 `verified` 才可作为恢复依据（`invalid` 仅供审计）。
- **副作用状态**：`intent` → `confirmed` / `not_applied` / `unknown`；`unknown` 由 `has_unknown_effect()` 暴露，恢复前必须先对账。

### 2.2 表职责

- **`agent_branches`** —— 分支：基线四元组（`base_commit` / `base_snapshot_commit` / `base_checkpoint_id` / `base_context_digest`）、配置预设（`base_preset_id` + `preset_generation`）、`file_scope_json`、`workspace_ref`、`coordination_mode`（`solo` / `team`）、`state`、`current_run_id`、`head_commit`、验收与合并快照（`acceptance_state` / `accepted_head_commit` / `accepted_patch_digest` / `merged_head_commit` / `merge_target_ref`）、`version`（CAS）。
- **`agent_runs`** —— 运行：`kind`（`cron` / `subagent` / `manual`）、`trigger_kind`（`scheduled` / `manual` / `subagent` / `retry` / `resume`）、`mode`（`live` / `dry_run`）、树形关系（`parent_run_id` / `root_run_id` / `depth` / `spawn_key`）、归属（`owner_uid` / `owner_profile`）、路由快照（`route_id` / `route_kind` / `route_snapshot_json` / `overrides_json`）、上下文来源（`context_mode` / `context_manifest_json`）、`status`、`version`、`budget_json` / `used_json`、`acceptance_state`、`escalation_state`、`branch_id`、`role`（`executor` / `reviewer`）、`review_of_branch_id`。
  - 同父同 `spawn_key` 只允许一条：部分唯一索引 `idx_ar_spawn_key`（父/键为空或空串不参与）。
- **`agent_attempts`** —— 尝试历史：`(run_id, attempt_no)` 唯一且只增不改；**每个 run 同时至多一条 `active`**（部分唯一索引 `idx_aa_active`）；记录 `worker_id`、`lease_expires_at_ms`、`heartbeat_at_ms`、`resume_from_checkpoint_id`、`resume_request_id`、错误码与摘要。
- **`agent_checkpoints`** —— 检查点：`(run_id, seq)` 唯一；`(run_id, idempotency_key)` 在非空键上唯一（重放幂等）；`state_json` 为正文，`state_ref` / `state_digest` 供审计与外部存储引用；`verified_by_uid` / `verified_at_ms` 记录验证。
- **`agent_effects`** —— 副作用登记：`(run_id, effect_key)` 唯一（intent 幂等）；`kind` / `target_ref` / `idempotency_key` / `evidence_ref` / `reconciled_by_uid` / `reconciled_at_ms`。
- **`agent_events`** —— 事件流：`(run_id, seq)` 唯一；**append-only**，由 `trg_agent_events_no_update` / `trg_agent_events_no_delete` 触发器拒绝 UPDATE / DELETE（触发器的 `WHEN` 容许级联删除通路：`agent_runs` 删除时子行一起走）。
- **`agent_branch_merges`** —— 合回记录：策略只允许 `rebase`；状态 `applied` / `conflict` / `failed` / `revalidation_required`；记录目标移动前后提交（`target_old_commit` / `target_new_commit`）、`pre_rebase_head` / `rebased_head`、`conflict_files_json`、`post_rebase_verify_ref`、所依据的 `acceptance_id`、`actor_uid`、`request_id`。

### 2.3 两张泛化表

- **`delivery_manifests`**：
  - 新增 `source_kind`（`task_delivery` / `agent_run`，**默认 `task_delivery`**）与 8 个来源 / 代码列：`agent_run_id`、`branch_id`、`base_commit`、`snapshot_commit`、`head_commit`、`patch_digest`、`env_fingerprint_json`、`context_delta_ref`；
  - `task_id` 改为**可空**（子运行交付不挂 Task）；原 `FOREIGN KEY (task_id) → flow_tasks(id)` 保留，空值不触发外键；
  - 新增 `agent_run_id → agent_runs(run_id)` 外键；
  - 唯一性分两条部分唯一索引：Task 交付仍是 `(task_id, manifest_digest)`（`state != 'superseded'`，语义逐字不变）；子运行交付是 `(agent_run_id, manifest_digest)`（`agent_run_id` 非空且 `state != 'superseded'`）—— 同一份 manifest 重复提交幂等读回原行，不撞索引；
  - `run_id` / `claim_id` 的 `NOT NULL` 改为 `DEFAULT ''` / `DEFAULT 0`，子运行交付不伪造领取信息。
- **`acceptance_tasks`**：
  - 新增 `assignee_kind`（`''` / `human` / `agent`，默认 `''`）、`assignee_ref`、`grant_json`；`assignee_uid` 默认 `''`（智能体受理时可为空）；
  - `state` 的 CHECK 补齐 `'superseded'`（与 029 迁移口径对齐），并新增索引 `idx_at_assignee_ref(assignee_kind, assignee_ref, state)`。

### 2.4 为什么整表重建而不是 ALTER

两处改动不是加列能完成的：`delivery_manifests` 要**去掉** `task_id` / `run_id` / `claim_id` / `fence` 的 `NOT NULL` 并新增外键；`acceptance_tasks` 要改 `state` 的表级 CHECK（SQLite 不支持 `ALTER TABLE ... DROP CHECK`）。因此 044 采用「卸触发器 → 建新表 → 按列交集搬数据 → DROP 旧表 → RENAME → 重装触发器与索引」的整表重建：

- 旧行按列名交集搬迁，新列取 DDL 默认值（`source_kind` 回填 `task_delivery`、`assignee_kind` 回填 `''`），**不猜测语义**；
- 重装 `trg_task_no_delete_with_delivery`（有未 supersede 交付的 Task 禁物理删除）——SQLite 不允许 DROP 被触发器体引用的表，必须先卸后装；
- 依赖新列的索引（`idx_dm_agent_run_digest` / `idx_dm_agent_run` / `idx_at_assignee_ref`）放在重建**之后**创建：旧库上先建会因列不存在把整个 `ensure_schema` 打挂。

---

## 3. DDL 双写与老库自愈

生产 `flow.db` 不跑 `MigrationRunner`：表结构由 `ensure_schema()` 幂等落地。因此同一套 DDL **写两处且必须逐列一致**：

- `src/shepherd/migrations/044_agent_branches.sql` —— 版本化迁移（文件头声明 `-- requires-table: flow_tasks, delivery_manifests, acceptance_tasks`，库上缺表则整文件跳过）；
- `src/shepherd/flow/db.py` —— 必需表清单、`_GENERALIZED_SCHEMA_COLUMNS`（泛化列的运行时 parity 清单）与 `_ensure_agent_branch_schema()`。

`_ensure_agent_branch_schema()` 的自愈路径：

1. 快路径：两张泛化表列齐全、七张新表存在、关键索引齐全 ⇒ 直接返回（健康库零成本）；
2. 慢路径：`PRAGMA foreign_keys=OFF` → `BEGIN IMMEDIATE` 拿写锁 → **拿锁后重查**是否需要重建（双检，防并发两个进程同时重建）→ 重建两表并搬数据 → 补建新表与缺失索引 → 提交并恢复 `foreign_keys`。

守卫测试：`tests/test_flow_runtime_schema.py`（运行时 schema 清单）、`tests/test_migration_column_parity_guard.py`（cron_jobs 迁移与自愈声明列 parity；不覆盖 048/049 等其他表）、`tests/test_legacy_db_shape_migration.py`（旧库形态迁移）。

---

## 4. Repository 层

`src/shepherd/flow/agent_branch_store.py` 只做**持久化**：不判业务状态机，不读时钟以外环境，不加隐式事务（写函数默认 `commit=True` 自提交，可显式关掉并入调用方事务）。

- **CAS 写**：`update_branch()` / `update_run()` 必须给 `expected_version`，成功后 `version + 1`；版本不符抛 `VersionConflict`，不静默覆盖。可写列白名单 + 枚举校验在写前做完（`StoreError`）。
- **尝试**：`create_attempt()` 自动分配 `attempt_no`，`update_attempt()` 以 `expected_status` 做 CAS；同 run 第二个 `active` 由部分唯一索引拒绝（`IntegrityError`）。
- **检查点**：`create_checkpoint()` 自动分配 `seq`；`mark_checkpoint_verified()` 幂等设置 `verified_at_ms` / `verified_by_uid`。
- **副作用**：`record_effect_intent()` 按 `(run_id, effect_key)` 幂等（第二个返回值表示命中去重）；`resolve_effect()` 只接受 `confirmed` / `not_applied` / `unknown`；`has_unknown_effect()` 是恢复前置闸门。
- **事件**：`append_event()` 自动分配 `seq`（同 run 递增）；表上触发器挡 UPDATE / DELETE。
- **交付 / 验收读取**：`submit_handoff()` 写 `delivery_manifests`（`source_kind='agent_run'`，`task_id` 为空），唯一性按 `(agent_run_id, manifest_digest)`，命中即幂等返回；`list_handoffs()` / `get_handoff()` 只读 `agent_run` 行，不干扰旧 Task 交付。`list_acceptances()` 透传 `assignee_kind` / `assignee_ref` / `grant_json`。
- **合并记录**：`record_merge()` 只落 `rebase` 策略行（`applied` / `conflict` / `failed` / `revalidation_required`），记录冲突文件与目标移动前后提交。
- **可见性 SQL 片段**：`branch_visibility_clause()` 返回「`created_by_uid = ?` 或该分支存在 `owner_uid = ?` / `created_by_uid = ?` 的 run」的片段与参数占位，repository 与 HTTP 读路径共用同一判据。
- **旧库礼貌**：读函数在缺表 / 缺列时返回空列表或 `None`；写函数先 `_require_table()`，缺表抛 `StoreError`（显式失败，不静默丢数据）。

---

## 5. 只读 HTTP 视图

契约见 `docs/contracts/api-v1.yaml`（`/v1/agent-branches` 三条路径 + `AgentBranch` / `AgentRun` / `AgentBranchPage` 等 schema），路由注册在 `src/shepherd/api/app.py`（`RouteSpec`），读实现在 `src/shepherd/api/reads.py`（`list_agent_branches` / `get_agent_branch` / `get_agent_branch_audit`）。

- **列表** `GET /v1/agent-branches` —— 当前主体可见的分支，**新 → 旧**（排序键 `(created_at_ms, branch_id)` 降序）；过滤 `state` / `project_id`；keyset 游标 `cursor` + `limit`（上限收敛）；响应 `{items, next_cursor}`。
  - 降序游标**不能缺省用 0 当哨兵**（会滤掉全部正时间戳）：无游标时不加比较条件，有游标时按 `(created_at_ms < ? OR (created_at_ms = ? AND branch_id < ?))` 续页。
- **详情** `GET /v1/agent-branches/{branchId}` —— `{branch, runs, current_run}`；`runs` 升序（首条是建支那条 run）；`current_run_id` 悬空时 `current_run` 为 `null`。
- **审计** `GET /v1/agent-branches/{branchId}/audit` —— `{branch, runs, merges, acceptances, budget_usage}`；每条 run 带 `attempts` / `checkpoints` / `effects` / `events` / `handoffs`；**checkpoint 去掉 `state` 正文**（只留 digest 与 `state_ref`）。
  - `/audit` 路由排在 `{branchId}` 之前（多段路径先匹配）。
- **owner 隔离**：可见 ⇔ 分支创建者是当前主体，或分支上挂着当前主体 `owner_uid` / `created_by_uid` 的 run。**不可见与不存在走同一条路径**：同码 404 `agent_branch_not_found`（响应体除 `request_id` 外逐字一致，不泄露存在性）。
- **参数校验**：三条路径不认识的查询参数一律 400；`state` 不在枚举 ⇒ 400（`param=state`）；篡改游标 ⇒ 400 `invalid_cursor`。
- **老库降级**：缺 `agent_*` 表时列表 200 `{"items": [], "next_cursor": null}`，详情 / 审计 404，绝不 500。

本切片**不提供**提交 / 验收 / 合并 / 丢弃写路径（生命周期写面见 §6）。

---

## 6. 生命周期写面（0.3.0 · S1a + S1b）

状态机判定与编排在 `src/shepherd/flow/agent_run_lifecycle.py`（repository 之上的一层，只做判定与编排，全部行读写委托 `agent_branch_store`）；事务边界留在 `src/shepherd/flow/commands.py`（每条命令一个 `BEGIN IMMEDIATE`），HTTP 处理器在 `src/shepherd/api/app.py`。

### 6.1 状态机与不变量

- run：`queued → running → waiting | interrupted | succeeded | failed | cancelled`；`waiting → cancelled`；`interrupted → running`（新 attempt，`trigger_kind=reclaim`）。
- 终态 `succeeded` / `failed` / `cancelled` 不可再改：旧 attempt 的任何写返回 409 `stale_attempt`；对终态 run 的 cancel 不改状态与 `version`，只追加 `run.cancel_ignored` 事件（可审计）。
- attempt：每 run 同时至多一个 `active`（DDL 部分唯一索引兜底）；每次 claim 建 `attempt_no + 1` 的新 attempt，`queued` 触发 `start`、`interrupted` 触发 `reclaim`。
- 租约 `90s`（心跳周期 `30s`）：续租 = `lease_expires_at_ms = now + 90_000`；`now >= lease_expires_at_ms` 即过期。**过期是惰性的**：直到下一次 claim / heartbeat / finish 读到时才落库——旧 attempt → `stale`（事件 `attempt.stale`），运行中的 run → `interrupted`（事件 `run.interrupted`）。
- `waiting` 必须带合法 `waiting_reason`（`needs_input` / `approval` / `budget_exhausted`），其 attempt 收尾记 `interrupted`；`finish` 可写状态为 `succeeded` / `failed` / `interrupted` / `waiting`。
- provider capability 闸门在任何状态变更之前（fail closed）：0.3.0 只允许 `native`，其它取值 400 `provider_unsupported`。
- 创建幂等：同 owner 同 body `request_id` 重复创建返回同一个 run（首次 201，重放 200），不新建行、不重复写事件。

### 6.2 事务策略（关键）

生命周期模块**不开事务、不 commit**（所有写 `commit=False`），由 `commands.py` 的 `BEGIN IMMEDIATE` 统一提交 / 回滚。业务失败抛 `LifecycleError`，调用方**在事务内**捕获并返回失败结果——这样「惰性过期」已经发生的写（attempt → `stale`、run → `interrupted`、对应事件）不会随异常回滚而被丢掉。

### 6.3 HTTP 写操作

契约见 `docs/contracts/api-v1.yaml`（`/v1/agent-runs*` 五条写路径 + `/v1/agent-runs*` 两条只读路径；schema `AgentRunPage` / `AgentRunDetail` / `AgentRunClaim` / `AgentRunFinishResult` / `AgentRunHeartbeat` / `AgentRunCancelResult`）：

- `POST /v1/agent-runs` —— 创建 manual run（`kind=manual` / `trigger_kind=manual`，初始 `queued`）；给定 `parent_run_id` 时继承 `root_run_id` / `depth`（父 run 必须可见）。
- `POST /v1/agent-runs/{runId}/claim` —— CAS 领取 + 建 active attempt；被他人持有 ⇒ 409 `already_claimed`，终态 ⇒ 409 `already_terminal`，`waiting` ⇒ 409 `invalid_transition`。
- `POST /v1/agent-runs/{runId}/heartbeat` —— 报活 + 续租；旧 attempt / 过期租约 ⇒ 409 `stale_attempt`。心跳不是状态迁移，不写 `agent_events`。
- `POST /v1/agent-runs/{runId}/attempts/{attemptId}/finish` —— worker 写结果；终态后旧 attempt 写 ⇒ 409 `stale_attempt`。
- `POST /v1/agent-runs/{runId}/cancel` —— 取消，默认 `cascade=true` 沿 `parent_run_id` 树级联；取消 active attempt（→ `cancelled`）并置 run `cancelled` / `cancel_requested_at_ms` / `ended_at_ms`。
- 只读：`GET /v1/agent-runs`（owner 隔离、`status` / `project_id` / `parent_run_id` / `root_run_id` 过滤、keyset 游标新 → 旧）、`GET /v1/agent-runs/{runId}`（`{run, attempts, events}`）。不可见与不存在同码 404 `agent_run_not_found`；老库（缺表）列表 200 空、详情 404。

`agent_runs.request_id` 是**创建幂等键**（body 的 `request_id`），与响应信封的 `request_id`（HTTP 请求 id）同名但不同物。

### 6.4 恢复语义（0.3.0 · S1b）

checkpoint / effect / pause / resume 的判定与编排同在 `flow/agent_run_lifecycle.py`（事务仍由 `commands.py` 的 `BEGIN IMMEDIATE` 统一提交）。S1b 只做恢复语义，不做 branch / worktree / route / context（S2）。

- **checkpoint**
  - `POST /v1/agent-runs/{runId}/checkpoints` —— 落恢复边界（`prepared`）：`kind` ∈ `step` / `effect` / `manual` / `dry_run`；存 `state_json`（只存显式 `state`，**不存 CoT**）、`state_ref`、`state_digest`（缺省按规范 JSON 的 SHA-256）、`step_key`（对外也叫 `current_step`，body 接受 `current_step` 别名）。`(run_id, idempotency_key)` 幂等（首次 201，重放 200 返回同一 checkpoint、不重复写事件）；仅 `running` run 可落，旧 / 过期 attempt ⇒ 409 `stale_attempt`。
  - `POST .../checkpoints/{checkpointId}/verify` —— `prepared → verified`（幂等）；verify 成功后写 `run.current_checkpoint_id`。只有 `verified` 可 resume，`prepared` / `invalid` 一律拒绝（409 `checkpoint_not_verified`）。
  - `POST .../checkpoints/{checkpointId}/invalidate` —— `prepared → invalid`（仅审计）；已 `verified` 不可 invalidate（409 `invalid_transition`）。
- **effect**
  - `POST /v1/agent-runs/{runId}/effects` —— 先登记 `intent`，再执行；`(run_id, effect_key)` 幂等。重复提交返回原行（`created=false`）：`retryable` 仅 `not_applied` 为 true，`requires_reconcile` 仅 `unknown` 为 true；`confirmed` 不重放。
  - `POST .../effects/{effectKey}/resolve` —— 落 `confirmed` / `not_applied` / `unknown`；`confirmed` 终态不可再改（409 `effect_already_confirmed`），`unknown` 只能走 reconcile（409 `effect_unknown_requires_reconcile`），`not_applied` 允许重试后再 resolve。
  - `POST .../effects/{effectKey}/reconcile` —— 显式对账 `unknown → confirmed` / `not_applied`（写 `reconciled_by_uid` / `reconciled_at_ms` / `evidence_ref`）；非 `unknown` ⇒ 409 `invalid_transition`。
  - **unknown 阻塞**：`has_unknown_effect()` 是恢复入口与完成（`finish` 的 `succeeded` / `failed`）的前置闸门，存在 `unknown` ⇒ 409 `unknown_effect`，reconcile 之后放行。
- **pause / resume**
  - `POST /v1/agent-runs/{runId}/pause` —— 只记 `paused_at_ms` 与 `run.pause_requested` 事件；**在下一个 checkpoint 边界生效**：`create_checkpoint` 检测到 `paused_at_ms` 非空时把当前 active attempt → `interrupted`、run → `interrupted`（事件 `run.paused`，回执 `paused=true`）。pause 不级联；重复 pause 幂等（`newly_paused=false`）；终态 ⇒ 409 `already_terminal`。
  - `POST /v1/agent-runs/{runId}/resume` —— 只能从 `verified` checkpoint 起新 attempt（`trigger_kind=resume`、`attempt_no` 递增，记录 `resume_from_checkpoint_id` / `resume_request_id`），run → `running` 并清 `paused_at_ms`；不级联子 run。缺省用 `run.current_checkpoint_id`。
  - **恢复入口拒绝**：run 已终态（409 `already_terminal`）、无 verified checkpoint（409 `no_verified_checkpoint` / `checkpoint_not_verified`）、存在 unknown effect（409 `unknown_effect`）、仍在 `.running`（409 `already_claimed`）；暂停边界后的 `interrupted` run 不可用 `claim` 绕过（409 `invalid_transition`，`reason=paused_use_resume`）。
  - **`budget_exhausted`**：`finish(status=waiting, waiting_reason=budget_exhausted)` 转 `waiting`（不判 `failed`）；resume 需显式 `authorization_ref`（缺失 ⇒ 400 `invalid_argument`）。
- **读侧**：`GET /v1/agent-runs/{runId}` 详情增加 `checkpoints`（含 `state` 正文）与 `effects`（对账状态）。

---

## 7. 验证方式

每条判据都有对应测试（真 schema + 真凭据 + 真 app，不手抄 DDL）：

- `tests/test_migration_044_agent_branches.py` —— 旧库上应用 044、旧 Task 交付 / 验收行与唯一性语义不变、重复执行幂等、缺依赖表整文件跳过、`ensure_schema()` 自愈旧形态库。
- `tests/test_agent_branch_store.py` —— ID 前缀与时间序、分支 / 运行 CAS、attempt 单 active 与追加历史、checkpoint `prepared → verified`、effect 幂等与 `unknown` 可见性、events append-only 与 `seq`、handoff 进泛化表并去重、验收列透传、merge 只 `rebase`、owner 隔离、旧库读空写失败。
- `tests/test_api_agent_branches.py` —— owner 隔离、不可见 ≡ 同信封 404、老库 200 空 / 404、过滤与参数校验、降序 keyset 无重无漏、详情 `current_run` 悬空兜底、审计全链路还原（且 checkpoint 不吐正文）。
- `tests/test_api_agent_runs.py` —— S1a 生命周期：create 幂等与 `provider_unsupported`、claim CAS 与唯一 active、心跳续租、惰性过期 + reclaim（`attempt_no + 1`）、finish 终态保护与 `waiting_reason`、cancel 级联与终态 `run.cancel_ignored`、owner 隔离 / 过滤 / 游标、老库降级、幂等键重放。
- `tests/test_api_agent_recovery.py` —— S1b 恢复语义：checkpoint 幂等 / verify / invalidate 与 prepared / invalid 拒绝 resume、effect 三终态（confirmed 不重放 / not_applied 可重试 / unknown 阻塞并 reconcile 放行）、effect_key 幂等、pause 在 checkpoint 边界生效与旧 worker `stale_attempt`、resume 新 attempt（`attempt_no` 递增 / `resume_from_checkpoint_id` / `resume_request_id`）、无 verified checkpoint / 终态 / unknown 拒绝、不级联、`budget_exhausted` 转 waiting 与授权门。
- `tests/test_agent_run_lifecycle_s1b.py` —— 引擎层单测：checkpoint state_digest 与幂等、effect 状态机、`has_unknown_effect` 闸门、invalid checkpoint、resume 新 attempt（直接驱动 `agent_run_lifecycle`）。
- `tests/test_agent_run_routes.py` —— S2a 选型层纯函数单测：builtin / profile / adhoc 目录、公开投影不泄漏内部字段、解析顺序（继承父 → 选 route → 覆盖 → 天花板校验 → 冻结快照）、`snapshot_digest` 自检、全部拒绝码。
- `tests/test_api_agent_run_routes.py` —— S2a HTTP：`GET /v1/agent-run-routes` 只出名字 + 描述且 owner 隔离、`POST /v1/agent-runs/preview` 零写入且与 create 判定一致、create 落 `route_snapshot` / 子 run 继承父快照 / 越权与越模型拒绝且不落半条 run、改配置不影响已冻结快照。
- `tests/test_flow_runtime_schema.py`、`tests/test_migration_column_parity_guard.py` —— 运行时 schema 清单与迁移 / 运行时列 parity。
- `tests/test_api_contract_conformance.py` —— 路由表与 `docs/contracts/api-v1.yaml` 集合差为零。
- `bash scripts/check-docs.sh` —— 本文反向指针可解析、映射已登记。

运行示例：`python -m pytest tests/test_migration_044_agent_branches.py tests/test_agent_branch_store.py tests/test_api_agent_branches.py tests/test_api_agent_runs.py tests/test_api_agent_recovery.py tests/test_agent_run_lifecycle_s1b.py tests/test_agent_run_routes.py tests/test_api_agent_run_routes.py -q`。

---

## 8. Route 选型层（0.3.0 · S2a）

S2a 只做**选型**：目录 → 继承父 run → 选 route → 合并 ad-hoc 覆盖 → 校验权限子集 / 模型
allowlist → 冻结 `route_snapshot_json`。不做 branch / worktree / env recipe / context
manifest / 实际模型调用。

### 8.1 分层与职责

- **纯函数选型层**：`src/shepherd/flow/agent_run_routes.py` —— 无 SQL、无写库；输入 =
  目录 + 父 run 行（`agent_branch_store.run_to_dict` 形状）+ 请求的 `route_id` /
  `overrides`，输出 `RouteResolution`（冻结快照 `snapshot` + run 字段投影
  `route_id` / `route_kind` / `llm_provider` / `llm_model` / `overrides`）。
- **落库 / 事务边界**：`flow/commands.py` 在 `BEGIN IMMEDIATE` 事务内调用
  `agent_run_lifecycle.create_run`（先 `resolve_route`，失败在建 run 之前抛出，
  **不写半条 run**）；S2b 的 spawn 复用同一个 `resolve_route`。
- **错误码真源**在 `agent_run_routes.CODE_*`，`agent_run_lifecycle.py` 只做同字面量转发；
  API 层经 `errors.CODE_*` 与 `docs/contracts/api-v1.yaml` 的 `Error.code` enum 暴露。

### 8.2 目录（不新建表）

- `builtin` 预设：代码常量 `BUILTIN_ROUTES`（`builtin:executor`、`builtin:reviewer`、
  `builtin:researcher`），随仓库分发。
- `profile` route：`profiles/<profile_id>/route.yaml` —— **文件存在 = owner opt-in 导出**；
  允许的键白名单为 `ALLOWED_ROUTE_FILE_KEYS`，出现 `api_key` / `base_url` / `endpoint`
  等白名单外的键 ⇒ **整份作废**（不静默放宽，也不让密钥进配置）。
- `adhoc`：不登记目录，调用方只传 `overrides`（白名单 `llm_model` / `permissions`；
  其它键 ⇒ 400 `invalid_argument`），基线是 `builtin:executor`，`route_id` 记为 `adhoc`。

### 8.3 对外投影（只给名字 + 一行描述）

`RouteDef.to_public()` 只输出 `route_id` / `name` / `description`；provider、模型 id、
权限、allowlist、endpoint、凭据一律不进公开目录。冻结快照 `route_snapshot` 是内部
持久化事实（`agent_runs.route_snapshot_json`），带 `snapshot_digest`（规范 JSON 的
SHA-256）可自检。

### 8.4 解析顺序

1. **继承父**：父 run 带 `route_snapshot` 时，它就是冻结基线（不再回查目录配置），
   同时是子 run 的权限 / 模型天花板的来源。
2. **选 route**：给了 `route_id` 就查目录（builtin + 已导出的 profile route）；
   未给但有父快照 ⇒ 逐字继承父快照（`inherited_from = parent_run_id`）；
   未给 route 只有 `overrides` ⇒ 以 `builtin:executor` 为基线的 adhoc；
   三者都无 ⇒ 空解析（与 S1a 无 route run 行为一致）。
3. **合并 ad-hoc 覆盖**：`overrides` 只能收窄 —— 请求的 `permissions` 必须是 route 声明
   集合的子集，`llm_model` 必须在 `allowed_models` 内。
4. **校验权限子集 / 模型 allowlist（父级天花板）**：子 run 的权限必须 ⊆ 父快照权限；
   子 run 的允许模型枚举 = route allowlist ∩ 父 allowlist，且生效模型必须在其内。
5. **冻结 `route_snapshot_json`**：`route_id` / `route_kind` / `name` / `description` /
   `generation` / `backend` / `permissions` / `llm_provider` / `llm_model` /
   `allowed_models` / `inherited_from` / `resolved_at_ms` / `snapshot_digest`。

### 8.5 授权与 fail closed

- `builtin` 对所有已认证主体可见；`profile` route 声明 `owner_uid` 时仅该 owner 本人或
  其名下主体（`viewer_owner_uid`）可见；未声明 `owner_uid` 时只对该 profile 自己
  （`owner_profile == 导出 profile`）可见。
- 不可用（`enabled=false` / backend 非 `native` / 模型未设 / 模型不在 allowlist）的
  route 不进公开目录，选它 ⇒ 409 `route_unavailable`（`details.reason` 说明原因）。
- 拒绝码：未知路由 404 `route_not_found`、未授权 403 `route_not_authorized`、不可用
  409 `route_unavailable`、模型不在 allowlist 403 `model_not_allowed`、权限越权 403
  `permission_escalation`、请求形状非法 400 `invalid_argument`。一律 fail closed，
  不回退到任意模型。

### 8.6 HTTP 面

- `GET /v1/agent-run-routes`（query `profile` 可选）：当前主体可见的 route 目录
  （只有 `route_id` / `name` / `description`）。
- `POST /v1/agent-runs/preview`：只解析不落库（不建 run、不写事件、不写幂等账本），
  与 create 共用 `resolve_route`，故「预览通过 ⇔ 同入参创建也会通过」。
- `POST /v1/agent-runs`：新增可选 `route_id` / `overrides`，解析成功则把投影字段与
  `route_snapshot` 一并落进 `agent_runs`；claim / resume 的 `agent_events` 记录当时
  生效的 `route_id` / `llm_provider` / `llm_model`（不重新解析快照）。

---

## 9. Context manifest（0.3.0 · S2b1）

S2b1 只做**上下文协议**：`context_mode`（`spawn` / `fork`）+ 冻结 manifest + digest +
preview / attach。不做 branch / worktree / env recipe / file_scope / route 变更。

### 9.1 两种模式

- **`spawn`（默认，fresh）**：只给调用方声明的 `included_refs`（任务说明 / 项目规则 /
  相关文件 / 验收要求），`base_checkpoint_id = ""`、`cut_index = 0`、`parent_run_id = ""`；
  即使带了 `parent_run_id` 也**不复制父会话 / 父 checkpoint**（不默认复制父会话）。
- **`fork`**：只从父 run 的 **verified checkpoint 前缀**截取 —— `base_checkpoint_id` +
  `cut_index = 截点 checkpoint 的 seq`；前缀 = 父 run 里 `seq <= cut_index` 的全部
  checkpoint，**每一个都必须 `status = verified`**。checkpoint 以 `kind = checkpoint`
  的 ref 进入 `included_refs`（`ref` = checkpoint_id，`digest` 取 `state_digest`，
  不含正文）。缺省截点 = 父 run 最新一个 verified checkpoint。

### 9.2 manifest 形状与 digest

`{version: 1, mode, base_checkpoint_id, cut_index, parent_run_id, included_refs,
digest}`；每条 ref `{kind, path, ref, digest}`，`kind` 允许 task / rule / file /
acceptance（checkpoint 只由服务端在 fork 生成；不允许 conversation / transcript）。
`included_refs` 按 `(kind, path, ref, digest)` 排序去重 ⇒ 同集合**同 digest**；
`digest = sha256(canonical_json(manifest 去掉 digest 字段))`。manifest 不含时间戳，
写入即冻结，**不可变**。

### 9.3 校验与拒绝码（fail closed）

- 全量白名单：`context` 未知键 / ref 未知键 / 非法 kind / 非法 digest ⇒ 400
  `invalid_argument`；`spawn` 带 `base_checkpoint_id` 或非零 `cut_index` ⇒ 400。
- `fork` 无父 run ⇒ 400 `context_fork_requires_parent`；父 run 不存在或不可见（owner
  隔离）⇒ 404 `agent_run_not_found`。
- checkpoint 不存在 / 不属于父 run ⇒ 404 `checkpoint_not_found`；checkpoint 或前缀里
  任一 checkpoint 非 `verified` ⇒ 409 `checkpoint_not_verified`；父 run 无 checkpoint /
  无 verified checkpoint ⇒ 409 `no_verified_checkpoint` —— **不静默降级为 spawn**。
- `cut_index` 越界 ⇒ 400 `context_cut_index_out_of_range`；与 `base_checkpoint_id` 的
  `seq` 不一致 ⇒ 400 `context_cut_index_mismatch`。
- ref 的 `path` / `ref` 含路径穿越 / 绝对路径 ⇒ 400 `context_path_traversal`；命中明显
  密钥 / 凭据模式（私钥头、AKIA、gh*_、sk-、xox*-、Bearer、JWT、`secret=...`）⇒ 400
  `context_secret_detected`。拒绝均发生在写库之前（不留下半条 run）。
- 读回 / resume 时校验冻结 manifest：digest 不匹配或与 `context_mode` 不自洽 ⇒ 409
  `context_manifest_tampered`；已有 manifest 的 run 再次 attach ⇒ 409
  `context_manifest_immutable`。

### 9.4 分层与 HTTP 面

- **纯函数解析层**：`src/shepherd/flow/agent_run_context.py` —— 无 SQL、无写库、无时钟；
  `resolve_context(request, parent_run=..., parent_checkpoints=...) → ContextResolution`。
- **事务边界**：`flow/commands.py` 在 `BEGIN IMMEDIATE` 事务内调用
  `agent_run_lifecycle.create_run(context=...)` / `attach_context`，写库前先解析
  （失败即回滚）；`preview_agent_run_context` 只读、零写入（不开写事务、不写 run /
  事件 / 幂等账本）。
- `POST /v1/agent-runs/context-manifest:preview`：只解析不落库；与 create / attach 共用
  `resolve_context`，故「预览通过 ⇔ 同入参创建 / attach 也会通过」。
- `POST /v1/agent-runs/{runId}/context-manifest`：给尚无 manifest 的 run 一次性 attach
  （write-once）。
- `POST /v1/agent-runs`：新增可选 `context`；成功则把 `context_mode` /
  `context_manifest_json` 落进 `agent_runs`，并写 `agent_events`
  `context.manifest_created`（事件体只含 `via` / `mode` / `base_checkpoint_id` /
  `cut_index` / `parent_run_id` / `digest` / `ref_count`，不含 ref 正文）。
- `GET /v1/agent-runs/{runId}`：返回 `context_mode` / `context_manifest`（读回前复验
  digest）；`resume` 复用原 manifest 并复验，不重新解析。

### 9.5 验证

- `tests/test_api_agent_context_manifest.py` —— spawn / fork / digest 稳定 / preview
  零写入与 create 同 digest / checkpoint 状态拒绝 / owner 隔离 / path traversal 与
  密钥模式 / attach 不可变 / 篡改拒绝 / resume 复用。
- `bash scripts/check-docs.sh` —— 本文反向指针可解析、映射已登记。

## 10. Workspace 与 file_scope（0.3.0 · S2b2）

工程类分支创建把「当前工作区」冻结成一个独立 `git worktree`，并用 `file_scope`
约束同一项目内并发分支的写面。非工程任务不建分支、不建 worktree。

### 10.1 分层

- **纯 workspace 层**：`src/shepherd/flow/agent_branch_workspace.py`
  —— `file_scope` 归一化 / 重叠判定 / 冲突查询（只读 SQL）、Git 能力探测、
  快照提交、worktree 创建与清理。所有 Git 调用走参数数组子进程（`shell=False`），
  不接受任意命令字符串，并剥掉继承环境里的 `GIT_*`。
- **分支生命周期**：`src/shepherd/flow/agent_branch_lifecycle.py`
  —— 解析项目工程路径 → 探测 `git worktree` → 归一化 scope → 解析 base →
  临时 index 快照 → 建 worktree → 落 `agent_branches` 行 + `branch.created` 事件。
  不开事务：调用方 `flow/commands.py` 持 `BEGIN IMMEDIATE`；内部 SAVEPOINT 保证
  落库失败时回滚分支行并清理 worktree。
- **run 侧接入**：`src/shepherd/flow/agent_run_lifecycle.py`
  —— create 接收可选 `branch_id`（owner 隔离；项目可继承 / 必须一致；写
  `branch.linked` 事件并更新 `current_run_id`）；claim 时对写角色执行
  `file_scope` 冲突判定（任何状态写之前拒绝）。
- **HTTP 面**：`POST /v1/agent-branches`（创建，201；同 `Idempotency-Key` 重放
  200）、`GET /v1/agent-branches/{branchId}`（既有只读视图，owner 隔离）。

### 10.2 快照提交（不改源仓库）

- `base_commit` 缺省解析 `HEAD`；显式给出时必须是可解析的 commit。
- 快照用**临时 index**（`GIT_INDEX_FILE` 指向临时目录）执行
  `read-tree <base>` → `add -A -- .` → `write-tree` → `commit-tree -p <base>`，
  **不修改源仓库的真实 index 与工作区，也不移动任何 ref**。
- 快照包含已跟踪改动 + 未被 `.gitignore` 忽略的未跟踪文件；合并范围固定为
  `snapshot_commit..head_commit`，后续 patch 不会夹带源工作区未提交改动。
- 创建分支行时冻结：`base_commit` / `base_snapshot_commit` /
  `base_checkpoint_id` / `base_context_digest` / `base_preset_id` /
  `preset_generation` / `file_scope_json`；`head_commit` 初始化为
  `snapshot_commit`，`state=open`，`acceptance_state=pending`。

### 10.3 worktree 策略（fail closed）

- 唯一合法路径是 `git-worktree`：先探测 `git worktree list --porcelain`，
  不可用 ⇒ 409 `git_worktree_unsupported`，**不做共享目录 / 复制目录降级**。
- worktree 路径 = `<workspace>/agent-branches/<branch_id>`（唯一，不覆盖已有路径）；
  检出分支名 `agent-branch/<branch_id>`，起点为 `snapshot_commit`；创建后校验
  worktree `HEAD == snapshot_commit`，失败清理半成品。
- 项目非工程 / 无可用工程路径 ⇒ 400 `workspace_mode_not_engineering`；
  工程路径不是 Git 仓库 ⇒ 400 `agent_branch_not_git_repository`；
  快照 / worktree 失败 ⇒ 409 `agent_branch_snapshot_failed` /
  `agent_branch_workspace_failed`。所有拒绝发生在写库之前。

### 10.4 file_scope 与冲突判定

- 归一化：POSIX 相对路径；去重排序（存 `file_scope_json`）。拒绝非数组 / 非字符串 /
  空项（`file_scope_invalid`）、绝对路径 / 盘符 / 反斜杠
  （`file_scope_absolute_path`）、`..`（`file_scope_path_traversal`）、经符号链接
  逃出仓库根（`file_scope_symlink_escape`）；一律 fail closed。
- 空 scope = 独占整个项目：与任何活动分支（含另一个空 scope）都重叠。
- 「活动分支」= 同项目 `state` 非终态（`merged` / `discarded` 之后释放写 scope；
  终态流转本身由后续卡实现）。
- 冲突在 **claim** 时判定：写角色的 run 所属分支与另一活动分支 scope 重叠 ⇒
  409 `file_scope_conflict`（details 带 `conflicting_branch_ids`），在任何状态写之前
  拒绝（不建 attempt、不改 run）；不重叠允许并发。
- 只读角色（`reviewer` / `merger` / `researcher`）不占写 scope；未知角色按写角色
  处理（fail closed）。

### 10.5 非工程任务

- 不传 `branch_id` 的 run：`branch_id = null`、无 worktree、
  `acceptance_state = not_required`；非工程 / 非 Git 项目调用分支创建接口一律拒绝。

### 10.6 验证

- `tests/test_api_agent_branch_workspace.py` —— 纯函数（归一化 / 重叠 / 占用规则）、
  源仓库 index 字节与工作区零改动、快照内容、worktree 起点与独立性、
  worktree 不可用 fail closed、非 Git / 非工程 / 非法 base 拒绝、路径逃逸拒绝、
  冲突 / 空 scope 独占 / 不重叠并行 / 只读角色豁免 / 终态释放、owner 隔离、
  非工程 run 无分支且 acceptance `not_required`。
- `bash scripts/check-docs.sh` —— 本文反向指针可解析、映射已登记。

## 11. Env recipe 与指纹（0.3.0 · S2b3）

分支的 worktree 只管文件；环境（依赖、运行时、变量）由**服务端声明的 env recipe**
与**创建时冻结的 env 指纹**共同约束。API 只接受不透明的 `env_recipe_ref`，
**永不接受客户端传入的命令字符串**。

### 11.1 分层与落点

- **目录**（`shepherd.flow.agent_branch_env`）：服务端 JSON，按项目分区
  `{"projects": {"<project_id>": {"recipes": {"<ref>": {...}}}}}`；路径取值
  `SHEPHERD_ENV_RECIPES_PATH` > `$SHEPHERD_HOME/env-recipes.json`；
  `Config.env_recipes_path` 可显式覆盖。文件不存在 = 空目录；存在但无法解析 /
  任一条 recipe 非法 = fail closed（`env_recipe_invalid`，不静默跳过坏配置）。
- **校验**：`parse_recipe` 只认 `version`（=1）、`prepare` / `verify` / `cleanup`
  （**argv 字符串数组**，禁止字符串命令行）、`timeout_seconds`（>0，≤600）、
  `env_allowlist`（合法变量名、禁止敏感名与框架前缀）；未知键一律
  `env_recipe_invalid`。未知 ref / 非本项目声明 ⇒ `env_recipe_not_found`。
- **存储**：迁移 `045_agent_branch_env.sql` 给 `agent_branches` 增 3 列
  （`env_state` / `env_fingerprint_json` / `env_verified_at_ms`）；
  `flow/db.py::_RUNTIME_COLUMN_DDL` 是同一 DDL 的运行时自愈副本（改一处要改两处）。
  存量行默认 `baseline` + 空指纹。
- **执行**：`run_step` / `run_recipe_steps` —— `shell=False`，`cwd` 固定为分支
  worktree；子进程环境只含 `PATH` / `HOME` + allowlist 中父进程存在项
  （密钥既不进子进程也不进日志 / 指纹）；输出只保留 8 KiB 截断摘要；
  首个非 ok（failed / timeout / error）即停。

### 11.2 状态机

`env_state` 五态：`baseline`（无 recipe，可 claim）/ `pending`（有 recipe 未
verify，不可 claim）/ `verified`（可 claim）/ `failed` / `drift`。

- 创建分支：有 recipe ⇒ 校验 recipe → 建 worktree → 冻结指纹 → `pending`；
  无 recipe ⇒ 同样算 baseline 指纹（不静默跳过）→ `baseline`。
- `POST /v1/agent-branches/{branchId}/env:verify`：重算指纹（不一致 ⇒ `drift`）；
  无 recipe ⇒ 确认 `baseline`；有 recipe ⇒ `prepare` + `verify`；成功 ⇒
  `verified` + `env_verified_at_ms`，非零 / 超时 ⇒ `failed`。
- `POST /v1/agent-branches/{branchId}/env:cleanup`：只跑 recipe `cleanup`，
  **不删 worktree**（由后续 discard 流程处理）；成功 ⇒ `pending`，失败 ⇒ `failed`，
  无 recipe / 无 cleanup ⇒ `cleanup_status=skipped`。
- 响应只给状态、指纹摘要与脱敏步骤摘要（不含 argv / 子进程环境 / 原始输出）。

### 11.3 指纹

`compute_fingerprint`：规范 JSON（键排序 + 紧凑分隔 + sha256）含
`base_commit` / `snapshot_commit` / worktree `head_commit`、`recipe_ref` /
`recipe_version`、平台、运行时版本（python / node）、worktree 根下存在的
lockfile 摘要、`env_present`（**只记变量是否存在**的 bool，不记值）。
分支创建时写入并只读；claim / resume 前重算。

### 11.4 闸门（claim / resume）

`ensure_claimable` 在 claim / resume 的同一事务内执行：无 `branch_id` 不检查；
`env_state` 非 `baseline` / `verified` ⇒ 拒绝（`env_not_verified` / `env_failed` /
`env_drift`）；重算指纹不一致 ⇒ 标 `drift` 并拒绝 `env_drift`；045 之前创建的老
分支（无指纹）且无 recipe ⇒ 首次回填 baseline 指纹。

### 11.5 HTTP 面与拒绝码

- `POST /v1/agent-branches` 请求体新增 `env_recipe_ref`；`AgentBranch` 新增
  `env_state` / `env_fingerprint` / `env_verified_at_ms`。
- `POST /v1/agent-branches/{branchId}/env:rebaseline`（0.3.0 · F1）：按当前 head
  重算指纹并落库（§11.7）。
- 拒绝码：`env_recipe_not_found`（400）、`env_recipe_invalid`（400）、
  `env_not_verified`（409）、`env_failed`（409）、`env_drift`（409）、
  `env_fingerprint_failed`（409）、`env_rebaseline_not_allowed`（403）、
  `env_rebaseline_not_applicable`（409）。
- 授权：`agent_branch:env`（与 `agent_branch:create` 同档 developer / `task:work`），
  owner / project 隔离（他人分支 404 `agent_branch_not_found`）。

### 11.6 验证

- `tests/test_agent_branch_env.py` —— recipe 结构 fail closed、目录解析、子进程环境
  白名单、argv 不经 shell、超时 / 输出截断、指纹确定性与 lockfile / 变量存在性。
- `tests/test_api_agent_branch_env.py` —— 创建冻结（baseline / pending / 未知 ref）、
  verify 成功 / 失败 / 超时、claim 闸门、drift、cleanup 不删 worktree、owner 隔离。
- `tests/test_migration_045_agent_branch_env.py` —— 045 补列、默认值、可重放、
  运行时自愈。
- `bash scripts/check-docs.sh` —— 本文反向指针可解析、映射已登记。

### 11.7 环境基线推进 / re-baseline（0.3.0 · F1 · #208）

- **问题**：指纹把 worktree `head_commit` 计入；分支提交推进 head 后，创建时冻结的
  指纹必然 drift（claim / handoff 被 409 `env_drift` 拒）。`env:verify` 是只校验
  不推进，因此需要显式的「按当前 head 重算并落库」入口。
- **领域层**：`flow/agent_branch_env.py` 的 `rebaseline_branch_env`（唯一写入口）：
  - 有 recipe ⇒ 执行 `prepare` → `verify`（argv 数组、`shell=False`）；两步都 ok ⇒
    重算当前 head 指纹并落库（`env_state=verified` + `env_verified_at_ms`）；
  - 无 recipe ⇒ baseline 校验（worktree / HEAD / lockfile 可读）后重算并落库
    （`env_state=baseline` + `env_verified_at_ms`）。
  - 成功追加 `agent_events` `branch.env_rebaselined`（挂分支当前 / 最新 run）+
    `domain_events` `agent_branch.env_rebaselined` 审计。
  - **失败一律 fail closed**：不写回指纹、不改 `env_state`、不降级 baseline。
- **显式端点**：`POST /v1/agent-branches/{branchId}/env:rebaseline`
  `{actor_run_id?, reason?}`；仅 `changes_requested` / `conflicted` 可调用（否则
  409 `env_rebaseline_not_applicable`）；权限 = 分支 owner（缺省）/ 父 run /
  授权控制器（`grant_json` 含 `rebaseline`/`merge`/`discard`/`*` 且 `role=merger|controller`
  或 agent acceptance assignee）；producer run 与任意 child run ⇒ 403
  `env_rebaseline_not_allowed`；不可见 ⇒ 404 `agent_branch_not_found` /
  `agent_run_not_found`。
- **自动集成**：`POST /v1/agent-branches/{branchId}/rework` 在创建新 run **前**执行
  同一 rebaseline（同一 SAVEPOINT 内）；成功 ⇒ 新 run 的 claim 必然通过；失败 ⇒
  409 `env_drift`，不创建 run、不改分支指纹 / 状态（整笔回滚）。`request_id` 重放
  （先于状态判定与 rebaseline 命中已有 run）不重复执行 rebaseline、不新建 run。
- **验证**：`tests/test_api_agent_branch_env_rebaseline.py`（自动 rebaseline /
  recipe prepare→verify / 失败回滚 / 恢复 / 显式端点权限、状态与幂等）、
  `tests/test_api_agent_branch_merge.py`（conflict → rework → claim）。

---

## 12. 观测与干预面（0.3.0 · S2c1）

- **进度**：`POST /v1/agent-runs/{runId}/progress` 由当前 active attempt 写一条
  `agent_events`（`progress`）+ run 摘要；截断超长摘要，命中密钥模式 ⇒ 400
  `progress_secret_detected`。
- **run 树 / 等待**：`GET /v1/agent-runs/{runId}/tree`（按 `parent_run_id` 展开，带
  每节点最新 progress 投影）与 `GET /v1/agent-runs/{runId}/wait`（长轮询子 run /
  唤醒事件）。
- **唤醒收件箱**（迁移 `046_agent_wake_inbox.sql`，表 `agent_wake_inbox`）：
  - 子 run 收尾（`succeeded` / `failed` / `cancelled`）时向父 run 回填一条 wake；
  - `GET /v1/agent-runs/{runId}/wake-inbox` 默认只看未消费项；
  - `POST /v1/agent-runs/{runId}/wake-inbox:ack` 只允许当前 active attempt 消费
    （幂等，返回 `acked_wake_ids` / `already_acked_wake_ids` / `missing_wake_ids` /
    `pending_count`）。
- 验证：`tests/test_api_agent_wake_inbox.py`（含 046 表列 / 唯一索引与迁移文件守卫）。
  此前文档误引用的两份不存在的测试文件已从本文移除（046 的 schema 守卫实际就在
  上述文件「6. 迁移 / 老库降级」一节）。

---

## 13. Run 指令消息与分支干预（0.3.0 · S2c2）

### 13.1 指令消息（checkpoint 边界投递）

设计铁律：**指令只在 checkpoint 边界投递，绝不并发推送** —— worker 只在拿到
checkpoint / resume 回执时收到新指令，避免两个写者同时切上下文。

- **落点**：迁移 `047_agent_run_messages.sql` + `flow/db.py` 双真源，表
  `agent_run_messages`（`message_id` 前缀 `arm_`）：`run_id`、`sender_uid`、`kind`
  ∈ `instruction` | `note`、`body`（原文，上限 4000 字符，**不存 CoT / 完整对话**）、
  `status` ∈ `queued` → `delivered` → `acked`、`request_id`（同 run 非空唯一，幂等）、
  `created_at_ms` / `delivered_at_ms` / `delivered_checkpoint_id` / `acked_at_ms`。
- **分层**：`flow/agent_branch_store.py`（`insert_message` / `list_messages` /
  `mark_messages_delivered` / `ack_messages` / `count_messages_by_status`）→
  `flow/agent_run_messages.py`（领域判定 + 事件 `message.queued` /
  `message.delivered` / `message.acked`）→ `flow/commands.py`
  （`create_agent_message` / `ack_agent_messages` / `send_agent_branch_message`）→
  `api/app.py` 路由与投影。
- **入队** `POST /v1/agent-runs/{runId}/messages`（201 新建 / 200 `request_id`
  幂等重放，`created=false`）：
  - 发送方：run owner / creator、父 run owner / creator、分支 owner；其余（含不可见）
    404 `agent_run_not_found`（不泄露存在性）；
  - 校验（不落库）：空白 / 非字符串 / 超长 ⇒ 400 `invalid_argument`（超长 details
    `reason=message_body_too_long`）；命中密钥 / 凭据模式 ⇒ 400
    `message_secret_detected`；非法 `kind` ⇒ 400；
  - 终态 run（`succeeded` / `failed` / `cancelled`）⇒ 409 `run_not_active`。
- **读取** `GET /v1/agent-runs/{runId}/messages`：owner 隔离（他人 404
  `agent_run_not_found`）；默认返回 `queued` + `delivered`，`status` 可显式过滤；
  按 `(created_at_ms, message_id)` 升序，`limit` 1–500 默认 200；回执
  `{run_id, items, counts{queued,delivered,acked}, pending_count}`。
- **边界投递**（`deliver_pending`）：
  - `create_checkpoint` 成功后（`kind != dry_run`）把该 run 所有 `queued` 标
    `delivered`，写 `delivered_checkpoint_id` / `delivered_at_ms`，并在回执的
    `messages` 返回；`dry_run` 不投递（`messages=[]`）；
  - `resume` 成功后同样投递并在 `resume` 回执的 `messages` 返回；
  - checkpoint `idempotency_key` 重放（`created=false`）不重复投递（`messages=[]`）；
  - 同一事务内执行（`commit=False`，由 `commands.py` 的 `BEGIN IMMEDIATE` 统一提交）。
- **ack** `POST /v1/agent-runs/{runId}/messages:ack`（`message_ids` 或 `all=true`）：
  - 仅当前 active 且未过期的 attempt（否则 409 `stale_attempt`；owner 隔离 404）；
  - 只能 ack 已 `delivered` 的消息，目标里混有 `queued` ⇒ 409
    `message_not_delivered`（不部分生效）；
  - 幂等：已 acked 进 `already_acked_message_ids` 并保留首次 `acked_at_ms`；
    跨 run / 不存在的 id 进 `missing_message_ids`；`all=true` 只消费 `delivered`；
  - 回执 `{run_id, acked_message_ids, already_acked_message_ids,
    missing_message_ids, counts, pending_count}`。

### 13.2 分支级干预

- **落点**：`flow/agent_branch_intervention.py`（`resolve_operable_run` /
  `pause_branch` / `resume_branch` / `cancel_branch`）+ `flow/commands.py`
  （`pause_agent_branch` / `resume_agent_branch` / `cancel_agent_branch`）。
- **目标 run 解析**：分支不存在 / 不可见 ⇒ 404 `agent_branch_not_found`；分支终态
  （`merged` / `discarded`）⇒ 409 `branch_not_active`；优先 `branch.current_run_id`，
  否则取分支下最新一条非终态 run（`queued` / `running` / `waiting` / `interrupted`）；
  都没有 ⇒ 409 `branch_no_active_run`。
- **`POST /v1/agent-branches/{branchId}/pause`**：对当前 run 记 pause（不级联；
  checkpoint 边界生效）；回执 `{branch_id, run, newly_paused, affected_run_ids}`，
  重复 pause 幂等（`newly_paused=false`）。
- **`POST /v1/agent-branches/{branchId}/resume`**：沿用 run resume 的 checkpoint /
  effect / env / 授权闸门（从当前 run 的 verified checkpoint 起新 attempt，不级联），
  并返回本次投递的待投递消息 `messages`；回执
  `{branch_id, run, attempt, checkpoint, messages}`。
- **`POST /v1/agent-branches/{branchId}/cancel`**：默认级联 `parent_run_id` 子树
  （`cascade=false` 可关）；回执
  `{branch_id, run, run_id, status, cancelled_run_ids, unchanged_run_ids}`。
- **`POST /v1/agent-branches/{branchId}/messages`**：分支 owner 发消息，转投到
  当前可操作 run 的消息队列（同为 `queued`，同样只在 checkpoint / resume 边界投递）；
  回执 `{branch_id, run_id, message, message_id, status, created}`。
- **拒绝码**：`branch_not_active`（409）、`branch_no_active_run`（409）、
  `agent_branch_not_found`（404）、`run_not_active`（409）、
  `message_secret_detected`（400）、`message_not_delivered`（409）。

### 13.3 验证

- `tests/test_api_agent_run_messages.py` —— 入队 / 幂等 / 校验（空白、超长、密钥、
  非法 kind）/ 终态拒绝 / owner 隔离 / 父子 run 发送权限；checkpoint 边界投递 +
  幂等重放 + `dry_run` 不投递 + pause 边界投递 + resume 投递；ack（未投递 409、
  stale attempt、重复幂等、missing）；分支 pause / resume / cancel 级联 / 终态 /
  无活动 run / owner 隔离；迁移 047 双真源。
- `tests/test_api_contract_conformance.py` —— 新增写端点已登记并满足契约样本。

---

## 14. 结构化 handoff manifest（0.3.0 · S2d1）

> 范围边界：本篇只负责 **handoff 的校验 / 提交 / 读取 + 分支 `open` → `submitted`**。
> acceptance task、review verdict、rework、merge、discard 留给后续阶段（S2d2+），
> 本阶段不建验收、不改 `acceptance_state`（工程分支保持 `pending`，非工程为
> `not_required`）。

### 14.1 manifest 形态（版本化 JSON，不是 Markdown）

handoff 必须是结构化 JSON 对象，完整对话 / Markdown-only 交付一律拒绝。规范化后的
manifest（用于计算 digest 与入库）字段：

- 必填公共字段：`version`（固定 `1`）、`run_id`、`summary`（非空，≤ 4000 字符）、
  `changed_files`（仓库内 POSIX 相对路径数组，去重排序；拒绝绝对路径 / `..` /
  空项 / 超过上限）、`commands`（字符串或 `{command, exit_code, summary}` 对象数组）、
  `tests`（`{command, result|summary, exit_code?, passed?}` 对象数组）、`blockers`
  （字符串数组，可为空）。
- 可选公共字段：`branch_id`、`context_delta_ref`（≤ 500 字符）、
  `candidate_delta`（0.3.1 · L3，见 §14.6）。
- 工程 run 额外必填：`branch_id`、`base_commit`、`snapshot_commit`、`head_commit`、
  `patch_digest`、`env_fingerprint`（对象）。
- 非工程 run：`branch_id` 必须为空 / `null`，且**不得**携带任何 git 字段。
- fail closed：未知顶层 / 子项字段拒绝；出现完整对话形态键（`messages` /
  `conversation` / `transcript` / `history` / `turns` 等）⇒ 400
  `handoff_manifest_invalid`；任何字符串值命中密钥 / 凭据模式 ⇒ 400
  `handoff_secret_detected`（先于字段级校验判定）。
- 规范化后的 manifest 以 SHA-256 计算 `manifest_digest`（`canonical_json`：排序键、
  紧凑分隔符、UTF-8 原字符）。同 `(agent_run_id, manifest_digest)` 重复提交幂等。

### 14.2 提交判定（`flow/agent_run_handoff.py`）

分层：`flow/agent_branch_store.py`（`delivery_manifests` 读写 +
`manifest_json`）→ `flow/agent_run_handoff.py`（`validate_manifest` /
`submit_handoff` / `handoff_view`）→ `flow/commands.py::submit_agent_handoff`
（`BEGIN IMMEDIATE` 事务、幂等键、`agent_run.handoff_submitted` 领域事件）→
`api/app.py`（`POST/GET /v1/agent-runs/{runId}/handoff`）。请求体可直接是 manifest
本体，也接受单键包装 `{"manifest": {...}}`。

校验顺序与拒绝码：

1. **run 可见性**（owner / creator 隔离；不可见 ≡ 404 `agent_run_not_found`）。
2. **manifest schema / 对话键 / 密钥模式** ⇒ 400 `handoff_manifest_invalid` /
   `handoff_secret_detected`。
3. **已存在同 digest** ⇒ 幂等返回原 `delivery_manifests` 行（200 `created=false`，
   不重复写事件、不重复推进分支）。
4. **run 必须 `succeeded`** ⇒ 否则 409 `handoff_run_not_succeeded`。
5. **工程分支**（run 挂 `branch_id` 时）：
   - 分支可见性 / 当前 run 校验（非当前 run ⇒ 409 `handoff_not_current_run`）；
   - 分支状态必须 `open` / `submitted`（否则 409 `branch_not_active`）；
   - `base_commit` / `snapshot_commit` 必须等于分支冻结值（否则 409
     `handoff_commit_mismatch`）；
   - `head_commit` 必须等于 worktree 当前真实提交（否则 409
     `handoff_head_commit_mismatch`）；
   - `patch_digest` 必须等于 `snapshot_commit..head_commit` 的 git diff 摘要
     （`--binary --full-index --no-renames`，仅看已提交区间，**不夹带**源工作区
     未提交改动；否则 409 `handoff_patch_digest_mismatch`）；
   - 分支 `env_state=drift` 或 `env_fingerprint` 与分支冻结指纹不一致 ⇒ 409
     `env_drift`。
6. **unknown effect 闸门**：run 存在 `status=unknown` 的 `agent_effects` ⇒ 409
   `unknown_effect`（先 reconcile 再提交）。

### 14.3 落库与状态联动

- 存储复用 `delivery_manifests`（`source_kind='agent_run'`、`agent_run_id`、
  `branch_id`、`manifest_digest`、`base_commit` / `snapshot_commit` /
  `head_commit` / `patch_digest`、`env_fingerprint_json`、`context_delta_ref`、
  `commands`），结构化正文落新增列 `manifest_json`（默认 `'{}'`）。
- 迁移 `048_agent_run_handoff_manifest.sql` 与 `flow/db.py` 运行时自愈
  （`_RUNTIME_COLUMN_DDL` / 建表 / rebuild 列）**双真源**，存量行默认空对象。
- 只有 `created=true` 的工程 handoff 才把分支从 `open` 置为 `submitted`（更新
  `head_commit`，version +1，保留 `acceptance_state=pending`），并向 `agent_events`
  追加 `handoff.submitted` 事件（payload 含 `delivery_id`、`manifest_digest`、
  `branch_id`、`head_commit`、`patch_digest`、`changed_files_count`、
  `env_fingerprint_digest`、`acceptance_state`）。重复提交不重复写事件。
- 非工程 handoff 同样落 `delivery_manifests` 并写 `handoff.submitted` 事件，
  `branch_state=null`、`acceptance_state=not_required`。

### 14.4 API 与拒绝码

- `POST /v1/agent-runs/{runId}/handoff`：201 新建 / 200 幂等重放；回执
  `{run_id, handoff, manifest_digest, created, branch_state, acceptance_state}`。
- `GET /v1/agent-runs/{runId}/handoff`：owner 隔离；未提交返回
  `{run_id, handoff: null, manifest_digest: ""}`；未知 query ⇒ 400（与既有读路由
  一致的 `_reject_unknown`）。
- `AgentHandoff` 新增 `manifest` 字段；`AgentRunHandoffManifest` /
  `AgentRunHandoffSubmitResult` / `AgentRunHandoffView` 进契约。
- 拒绝码：`handoff_manifest_invalid`（400）、`handoff_secret_detected`（400）、
  `handoff_run_not_succeeded`（409）、`handoff_not_current_run`（409）、
  `handoff_commit_mismatch`（409）、`handoff_head_commit_mismatch`（409）、
  `handoff_patch_digest_mismatch`（409）；沿用 `agent_run_not_found`（404）、
  `agent_branch_not_found`（404）、`branch_not_active`（409）、`env_drift`（409）、
  `unknown_effect`（409）、`version_conflict`（409）。

### 14.5 验证

- `tests/test_api_agent_run_handoff.py` —— manifest 纯校验（版本 / 必填 / 上限 /
  未知字段 / 完整对话 / 密钥模式）；非工程提交 / 幂等 / 读回 / owner 隔离；
  工程分支真实 worktree 提交 + patch digest（源仓库未提交改动不混入）→ 分支
  `open` → `submitted` + `handoff.submitted` 事件；commit / head / patch_digest /
  env / run 状态 / 当前 run / unknown effect 各拒绝路径不落库、不改分支。
- `tests/test_migration_048_agent_run_handoff_manifest.py` —— 048 旧库补列 /
  默认 `'{}'` / 可重放 / 运行时自愈（`flow/db.py::ensure_schema()`）专属测试；
  列 parity 静态守卫目前只覆盖 `cron_jobs`（`test_migration_column_parity_guard.py`），
  048 的迁移与运行时双真源由这两份测试分别覆盖。
- `tests/test_api_contract_conformance.py` —— 新写端点已登记并满足契约样本。
- `bash scripts/check-docs.sh` —— 本文反向指针可解析。

### 14.6 candidate delta：结构化学习候选（0.3.1 · L3）

子智能体可在 handoff manifest 里附**结构化的学习候选**（`candidate_delta`，可选）。
它在**提交阶段只随 handoff 持久化**，不写任何 profile 的记忆 / 技能 / 候选队列；
只有验收 `verdict=pass`（branch accepted）之后，才由验收路径写进 `run.owner_profile`
的沉淀队列（见 §15.3 与 `docs/design/learning-loop.md` §6.7）。

**形态**（可选顶层键；三类数组，元素字段白名单；全空 / 空对象拒绝）：

```json
{
  "candidate_delta": {
    "skills": [
      {
        "pattern": "verify-before-commit",
        "title": "提交前先核对",
        "trigger": "改完代码准备提交时",
        "confidence": 0.82,
        "evidence": "tests/test_x.py 5 passed"
      }
    ],
    "memories": [
      {
        "key": "repo-layout",
        "content": "主仓在 src/shepherd 下，测试在 tests/ 下",
        "evidence": "handoff summary 里记录"
      }
    ],
    "experiences": [
      {
        "title": "分支排查顺序",
        "summary": "先看 git worktree list 再判断是谁的分支",
        "evidence": "run 里花 12 分钟定位"
      }
    ]
  }
}
```

- 字段：
  - `skills[]`：`pattern`（`^[a-z0-9]+(?:-[a-z0-9]+)*$`，与 L1 `skill_candidates`
    同一规范化）、`title`、`trigger`、`confidence`（0–1 数字，`bool` 拒绝）、`evidence`；
  - `memories[]`：`key`、`content`、`evidence`；
  - `experiences[]`：`title`、`summary`、`evidence`。
- 上限（超限**整条拒绝，不截断**）：每类条目 ≤ 10（`MAX_CANDIDATE_DELTA_ITEMS`）、
  整个 delta 序列化 ≤ 16384 字节（`MAX_CANDIDATE_DELTA_BYTES`）、`pattern` ≤ 128、
  `title` ≤ 200、`trigger` ≤ 500、`key` ≤ 200、`content` ≤ 2000、`summary` ≤ 2000、
  `evidence` ≤ 1000 字符。
- 拒绝码（400 `handoff_manifest_invalid`，`details.reason` 区分）：
  `unknown_field`、`invalid_type`、`missing_field`、`empty_candidate_delta`、
  `invalid_value`（pattern 形态）、`out_of_range`（confidence）、`duplicate_item`
  （同类别重复 pattern / key / title）、`too_many`、`too_long`、
  `candidate_delta_too_large`；`full_conversation_forbidden`（`messages` /
  `conversation` / `transcript` / `history` / `turns` 等键在**任意嵌套层级**都拒绝）；
  字段值命中密钥 / 凭据模式 ⇒ 400 `handoff_secret_detected`（`details.field` 指到
  具体字段，先于字段级校验判定）。
- **旧兼容**：没有 `candidate_delta` 的 manifest 规范化结果与 `manifest_digest`
  逐字不变（证据：`tests/test_handoff_candidate_delta.py` 的 digest 回归用例）。
- **落库**：不新增表、不改 `flow.db` / `memory.db` schema —— 随
  `delivery_manifests.manifest_json` 持久化，绑定 `agent_run_id` / `branch_id` /
  `delivery_id`；读取沿用 `GET /v1/agent-runs/{runId}/handoff` 的 owner 隔离。

## 15. 验收任务 / 复核结论 / 返工（0.3.0 · S2d2）

### 15.1 分层

- `flow/agent_branch_acceptance.py` —— 领域判定（本层唯一写入口）：
  `create_acceptance_task` / `record_review` / `request_rework` / `list_acceptance_tasks`；
  失败抛 `AcceptanceError(code, message, details)`（稳定错误码）。
- `flow/agent_branch_store.py` —— 持久化原语：`create_acceptance` /
  `get_acceptance` / `list_acceptances` / `decide_acceptance` /
  `update_handoff_state`，ID 前缀 `acc-`（`acceptance_tasks` 表沿用 044 DDL，
  不新建迁移）。
- `flow/commands.py` —— 命令壳：`create_agent_branch_acceptance` /
  `review_agent_branch` / `rework_agent_branch`（事务边界 + 幂等 + 审计事件）。
- `api/app.py` —— 路由与回执投影；`api/reads.py` —— owner 隔离只读视图。

### 15.2 验收任务（acceptance-tasks）

- 仅 branch `state=submitted` 且存在有效 handoff（`delivery_id` / `head_commit` /
  `patch_digest` 非空）可创建；无 handoff ⇒ 409 `handoff_missing`。
- 禁止自验收：producer run 集合（分支上的非 reviewer/merger 执行 run + 提交过
  handoff 的 run + `current_run_id`）不能作为 `assignee_ref`（agent 验收）⇒ 403
  `self_acceptance_forbidden`。
- 同一 `delivery_id` 只允许一个当前 `open` / `in_review` 任务 ⇒ 409
  `acceptance_already_open`；branch 的 `acceptance_state` 同步置 `pending`。
- 落库复用 044 的 `acceptance_tasks`（`assignee_kind` / `assignee_ref` /
  `assignee_uid` / `grant_json` / `criteria_version` / `state` / `verdict` /
  `evidence_json`）；并写 `agent_events`（`acceptance.created`，挂 producer run）。

### 15.3 复核结论（review）

- 主体判定：**producer run 永远拒绝**（`self_acceptance_forbidden`，即使分支 owner
  也不行）；`human` assignee 匹配 `viewer_uid`，`agent` assignee 匹配
  `reviewer_run_id == assignee_ref` 或 run 的 owner / profile；`coordination_mode=solo`
  时分支 owner 亦可（team 模式不放宽）。其余 ⇒ 403 `not_acceptance_assignee`。
- 复核时校验 handoff 仍是当前交付：`snapshot_commit` 完整、handoff 属于
  `current_run_id`、branch `head_commit` 与 worktree `current_head` 仍等于
  `handoff.head_commit`、重算 `patch_digest` 仍一致；任一不符 ⇒ 409
  `acceptance_stale`（不落结论）。
- 结论不可覆盖：`state=done` 且同 verdict ⇒ 200 `deduplicated=true`（不写事件）；
  不同 verdict ⇒ 409 `acceptance_closed`；`cancelled` / `superseded` ⇒ 409
  `acceptance_closed`。CAS（`decide_acceptance` 仅 `verdict IS NULL`）防并发双落。
- 状态联动：
  - `pass` ⇒ acceptance `done` + `verdict=pass`；branch `state=accepted`、
    `acceptance_state=accepted`，固化 `accepted_head_commit` /
    `accepted_patch_digest`；handoff `state=accepted`。
  - `reject` ⇒ acceptance `done` + `verdict=reject`；branch
    `state=changes_requested`、`acceptance_state=rejected`；handoff `state=rejected`。
  - `undecidable` ⇒ acceptance `done` + `verdict=undecidable`；branch 保持
    `submitted`、`acceptance_state=pending`（可新建验收任务重新复核，不得合入）；
    handoff `state=undecidable`。
- `reasons` 为必填的字符串或字符串数组（1..50 条，单条 ≤2000 字符）；`evidence_json`
  为可选对象（≤32KB）；拒绝时整条拒绝不截断。
- **candidate delta 入队（0.3.1 · L3）**：仅 `verdict=pass` 时，把 handoff manifest 的
  `candidate_delta` 写进 `run.owner_profile` 的沉淀队列
  （`learning/handoff_candidate_delta.py`）：技能 ⇒ 既有 `skill_candidates`
  （`source='handoff'`、`source_ref=delivery_id`）；记忆 / 经验 ⇒ `memory.db` 的
  `candidate_delta_items`（待复盘消费，不直接写记忆）。幂等键
  `(profile_id, delivery_id)`（台账 `candidate_delta_enqueues`）：重复验收 / 重复读取
  不重复入队。结果进回执 `candidate_delta`（`enqueued` / `skipped` / `failed` +
  `reason`）并追加 `handoff.candidate_delta` 事件（含 `retryable`）。
  **入队失败不回滚验收**；空 `owner_profile` ⇒ `failed` + `owner_profile_missing`
  （不回退进程 profile）；被拒 / 要求返工 / 尚未验收的 handoff **永不**入队。
  本路径**不生成** L3 `SKILL.md`、不写共享记忆。

### 15.4 返工（rework）

- 仅 `state=changes_requested` / `conflicted` 可返工，否则 409 `rework_not_allowed`
  （`conflicted` 来自 rebase 合回冲突，§16）。
- 复用 `agent_run_lifecycle.create_run` 语义：同一 branch 起新 `role=executor` run
  （`branch_id` 不变，`parent_run_id` 指向 branch 当前 / 上一次 run），不新建
  branch；branch 回到 `open`；旧 run / handoff / acceptance 全部保留。
- 幂等：`request_id` 重复（先于状态判定命中已有 run）⇒ 200 `created=false` 返回
  同一 run；不重复写 `branch.rework_requested` 事件。
- 环境基线（0.3.0 · F1 · #208）：创建新 run **前**自动执行 `env:rebaseline`（有
  recipe ⇒ `prepare` → `verify`，无 recipe ⇒ baseline 校验），成功 ⇒ 新 run claim
  通过；失败 ⇒ 409 `env_drift`，不创建 run、不改分支指纹 / 状态（SAVEPOINT 回滚）；
  `request_id` 重放不重复 rebaseline。详见 §11.7。

### 15.5 API 与拒绝码

- `POST /v1/agent-branches/{branchId}/acceptance-tasks`：201 新建；回执
  `{branch_id, acceptance, branch_state, acceptance_state}`。
- `GET /v1/agent-branches/{branchId}/acceptance-tasks`：owner 隔离；
  `{branch_id, items[]}`（含历史 decided）；不可见 ⇒ 404。
- `POST /v1/agent-branches/{branchId}/review`：200 落结论 / 幂等重放；回执
  `{branch_id, acceptance_id, acceptance, verdict, deduplicated, branch_state,
  acceptance_state, accepted_head_commit, accepted_patch_digest, candidate_delta}`
  （`candidate_delta` 自 0.3.1 · L3 起；形状 `{status, reason, profile_id, skills,
  memories, experiences, deduplicated}`，`status ∈ enqueued|skipped|failed`）。
- `POST /v1/agent-branches/{branchId}/rework`：201 新建 run / 200 幂等重放；回执
  `{branch_id, run_id, run, created, parent_run_id, branch_state, env_state,
  env_rebaselined}`（后两项自 0.3.0 · F1 起）。
- 拒绝码：`acceptance_not_found`（404）、`agent_branch_not_found`（404）、
  `agent_run_not_found`（404）、`acceptance_closed`（409）、
  `acceptance_already_open`（409）、`acceptance_stale`（409）、`handoff_missing`
  （409）、`rework_not_allowed`（409）、`branch_not_active`（409）、
  `self_acceptance_forbidden`（403）、`not_acceptance_assignee`（403）、
  `version_conflict`（409）、`invalid_argument`（400）。

### 15.6 验证

- `tests/test_api_agent_branch_acceptance.py` —— 创建 / 列表 / owner 隔离 /
  重复 open 拒绝 / producer 自验收拒绝；pass 接受并固化 head / patch_digest、
  同 verdict 幂等与不同 verdict 409；reject → changes_requested → 返工新 run
  （同 branch、旧记录保留、request_id 幂等、非 changes_requested 409）；
  undecidable 保持 submitted 可重新验收；team 模式非 assignee 403；
  worktree 头移动后复核 409 `acceptance_stale`。
- `tests/test_api_contract_conformance.py` —— 三个新写端点已销账并满足契约样本，
  读端点进 served 账本。
- `tests/test_handoff_candidate_delta.py` —— 0.3.1 · L3 candidate delta：合法 delta
  随 handoff 持久化且提交不入队；旧 manifest digest 不变；未知字段 / 非法类型 /
  越界 / 对话键 / 密钥 4xx 拒绝；`verdict=pass` 入队一次（技能 → `skill_candidates`，
  记忆 / 经验 → `candidate_delta_items` + `handoff.candidate_delta` 事件）；重复验收
  与重复读取幂等；reject / rework / undecidable 不入队；profile 隔离与空
  `owner_profile` fail closed；`memory.db` 不可用 / 写队列异常时验收不回滚且留可重试
  台账；重复 accepted 累积 `session_count` 达 L1 门槛可被 `aggregate` 消费；
  旧 `skill_candidates` 表来源列自愈加列。

---

## 16. rebase 合回（0.3.0 · S2e1）

### 16.1 分层

- `flow/agent_branch_merge.py` —— 领域判定（本层唯一写入口）：`merge_branch`；
  失败抛 `MergeError(code, message, details)`（稳定错误码）。
- `flow/agent_branch_store.py` —— 持久化原语：`record_merge` / `list_merges` /
  `find_merge_by_request_id`（`agent_branch_merges` 表来自 044，不新建迁移）。
- `flow/projects.py` + 迁移 `049_project_rebase_revalidation.sql` —— 项目级
  post-rebase 复核策略 `projects.rebase_revalidation`（`required` 默认 / `off`）；
  写侧 `normalize_rebase_revalidation` 校验、读侧 `rebase_revalidation_of` 兜底
  （缺失 / 非法 ⇒ `required`，fail closed）。同一 DDL 在 `flow/db.py` 的
  `_RUNTIME_COLUMN_DDL` 有运行时自愈副本（改一处要改两处）。
- `flow/commands.py` —— 命令壳：`merge_agent_branch`（事务边界 + 幂等 + 审计事件）。
- `api/app.py` —— 路由与回执投影；`api/reads.py` —— owner 隔离只读视图
  `list_agent_branch_merges`。

### 16.2 合并前置（accepted 绑定）

- 分支不存在 / 不可见 ⇒ 404 `agent_branch_not_found`；验收任务不存在或不属于该分支
  ⇒ 404 `acceptance_not_found`。
- 分支必须 `state=accepted`、`acceptance_state=accepted`，验收任务
  `state=done` 且 `verdict=pass`，否则 409 `acceptance_required`。
- 验收绑定必须仍然成立：`accepted_head_commit` / `accepted_patch_digest` 与当前
  handoff 的 `head_commit` / `patch_digest` 一致；branch `head_commit` 与 worktree
  `current_head` 等于 `handoff.head_commit`；`snapshot_commit` 是 `head_commit` 的
  祖先且重算 `patch_digest` 一致。任一不符 ⇒ 409 `acceptance_stale`（不合并）。

### 16.3 合并权限

- **producer run 永远拒绝**（`self_acceptance_forbidden` 的对称规则）：`actor_run_id`
  落在 producer 集合（branch 当前 run / handoff 来源 run / branch 上非
  reviewer/merger 的执行 run）⇒ 403 `merge_not_allowed`，即使分支 owner 也不行。
- 放行：分支 owner（人类，`actor_run_id` 缺省）、producer 的父 run（`parent_run_id`
  链）、`role=merger` 且 acceptance `grant_json` 授予 merge 权限
  （`{"merge": true}` 或 `permissions`/`scopes`/`grants` 含 `merge` / `*`）的 run、
  以及被 grant 授权的 agent acceptance assignee。其余 run ⇒ 403 `merge_not_allowed`。
- 不修改 producer 的代码或 worktree。

### 16.4 合回算法（固定范围，无 merge commit）

- 范围固定为 `snapshot_commit..head_commit`（只用对象库里的提交；源 worktree 的
  未提交改动天然不进目标分支），**不读** producer worktree 的工作区状态。
- 目标分支：`branch.merge_target_ref`（解析为 `refs/heads/<name>`，拒绝 `-` 前缀 /
  空白 / 非分支 ref）或默认项目主干（`main` / `master`，再退仓库当前分支）；解析
  失败 ⇒ 409 `merge_failed`。
- 在独立 integration worktree（`<workspace_root>/.integration/merge-<branchId>-<rand>`，
  `git worktree add --detach <target_head>`）里执行
  `git rebase --onto <target_head> <snapshot_commit> <head_commit>`（固定
  author/committer 身份）；成功后只做 fast-forward：`git update-ref refs/heads/<target>
  <rebased_head> <target_old>`（CAS，失败 ⇒ 409 `merge_failed`）。
- 成功落库：`agent_branch_merges` 一行（`merge_id` / `strategy=rebase` /
  `status=applied` / `target_ref` / `target_old_commit` / `target_new_commit` /
  `base_commit` / `pre_rebase_head` / `rebased_head` / `post_rebase_verify_ref` /
  `acceptance_id` / `actor_uid` / `request_id`）；branch `state=merged`（终态）+
  `merged_head_commit=rebased_head` + `merge_target_ref=target_ref`；写
  `agent_events` `branch.merged`（挂 branch 当前 run）。
- 失败一律清理 integration worktree（`worktree remove --force` + `rmtree` +
  `worktree prune`），目标旧 SHA 不变，旧分支 / 验收记录保留。

### 16.5 冲突 / 失败 / post-rebase 复核

- rebase 冲突 ⇒ `git rebase --abort`；写 merge record `status=conflict` +
  `conflict_files`（`git diff --name-only --diff-filter=U`）；branch 转
  `conflicted`（可 `/rework` 后继续重试，§15.4）；409 `merge_conflict`。
- 其它 rebase 失败（git 错误 / 目标 CAS 失败）⇒ merge record `status=failed`；
  branch 保持 `accepted`；409 `merge_failed`。
- **目标移动 ⇒ post-rebase 验证**：`target_old != branch.base_commit` 时按
  `projects.rebase_revalidation` 处理：
  - `required`（默认）：优先请求的 `verify_commands`（argv 数组、`shell=False`、
    在 rebased integration worktree 里执行，任一非零/超时即失败）→ 分支
    `env_recipe` 的 `verify` 步骤 → `verify_evidence`（必须显式 `passed=true` 或
    `status=passed`）。未提供或无法证明通过 ⇒ merge record
    `status=revalidation_required`（记 `rebased_head` 供复核），branch 转
    `changes_requested`（重新验收），409 `revalidation_required`，目标不动。
  - `off`：跳过复核，`post_rebase_verify_ref=waived:rebase_revalidation=off`（仍记
    merge record / 事件）。
  - 通过时 `post_rebase_verify_ref` 记命令摘要（`commands:sha256:…` /
    `recipe:<ref>:sha256:…`）或 evidence 的 `ref`。
- 目标已包含分支 head（`head_commit` 已可达）⇒ 幂等：不再产生第二个提交，写
  `applied` record（`post_rebase_verify_ref=already_contained`，`deduplicated=true`）。

### 16.6 幂等

- 同一 `request_id`：已 `applied` ⇒ 200 返回同一 merge record
  （`deduplicated=true`）；失败的 record ⇒ 原样返回同一失败码与 record（不重跑）。
- 分支 `state=merged` 的重复 merge（无论有无 `request_id`）⇒ 200 返回最近一条
  `applied` record，不再产生提交。

### 16.7 API 与拒绝码

- `POST /v1/agent-branches/{branchId}/merge`：200 合回 / 幂等重放；回执
  `{branch_id, merge_id, status, merge, deduplicated, branch_state, target_ref,
  target_old_commit, target_new_commit, rebased_head, post_rebase_verify_ref}`。
  请求体：`acceptance_id`（必填）、`request_id`、`actor_run_id`、`verify_commands`、
  `verify_evidence`、`verify_timeout_seconds`；未知字段 / 类型不符 ⇒ 400
  `invalid_argument`。
- `GET /v1/agent-branches/{branchId}/merges`：owner 隔离读；`{branch_id, items[]}`
  （含 conflict / failed / revalidation_required）；不可见 ⇒ 404。
- 拒绝码：`acceptance_required`（409）、`acceptance_stale`（409）、
  `merge_not_allowed`（403）、`merge_conflict`（409）、`merge_failed`（409）、
  `revalidation_required`（409）、`acceptance_not_found`（404）、
  `agent_branch_not_found`（404）、`agent_run_not_found`（404）、
  `version_conflict`（409）、`invalid_argument`（400）。

### 16.8 验证

- `tests/test_api_agent_branch_merge.py` —— 成功合回（线性历史无 merge commit、只含
  `snapshot..head`、源 worktree 未提交改动不进目标、branch 终态与 merge record /
  事件落库、重复 merge 与同 `request_id` 幂等）；非 accepted / accept 后头移动
  `acceptance_required` / `acceptance_stale`；owner 隔离与未知字段；producer run
  403 与父 run / 授权 merger run 放行 / 无 grant merger 拒绝；冲突中止（目标不变、
  `conflicted`、无 worktree 残留、`/rework` 后重试成功）；目标移动时复核缺失 / 失败
  / 弱 evidence 409 与 `verify_commands` / `verify_evidence` / `off` 豁免通过；
  `merge_target_ref` 解析到非主干分支。
- `tests/test_migration_049_project_rebase_revalidation.py` —— 049 旧库补列 /
  默认 `required`（fail closed）/ 可重放 / 运行时自愈专属测试。

## 17. 分支放弃与审计还原（0.3.0 · S2e2）

放弃分支是一条**收拾现场**的路径：不删除任何证据（branch / run / handoff /
acceptance / merge 记录与 git 分支 ref 全部保留），只移除工作现场（worktree、
残留 integration worktree）并给分支盖终态，同时让审计视图能完整还原全过程——
包括放弃这一步本身。

### 17.1 分层

- `flow/agent_branch_discard.py` —— 放弃领域逻辑：权限判定、env cleanup、
  integration 残留清理、`git worktree remove --force`、活动 run 级联取消、写
  `branch.discarded` 事件，返回 discard record + 结果投影。
- `flow/commands.py::discard_agent_branch` —— 命令层：`BEGIN IMMEDIATE` 事务 +
  幂等键 + `domain_events` 审计（`agent_branch.discarded`，含完整 discard record）。
- `api/app.py::_agent_branch_discard` —— `POST /v1/agent-branches/{branchId}/discard`
  写路由；`GET /v1/agent-branches/{branchId}/audit` 接受 `limit` / `cursor`。
- `api/branch_audit.py` —— 审计投影与脱敏（密钥 / endpoint / 对话正文）、事件流
  keyset 分页、discard record 读取（`domain_events` 优先）。
- `api/reads.py::get_agent_branch_audit` —— 读模型拼装（行为沿用 S0 兼容形状）。

### 17.2 权限与前置

- 分支不存在 / 不可见 ⇒ 404 `agent_branch_not_found`（owner 隔离，不泄露存在性）。
- 已 `merged` 分支不可 discard ⇒ 409 `branch_already_merged`（合并是成功终态；回归
  应新建分支）。
- `actor_run_id`（可选）：
  - run 不存在 / 不可见 ⇒ 404 `agent_run_not_found`；
  - **producer run 不能自行放弃已验收的分支**（`state=accepted` /
    `acceptance_state=accepted` / 已固化 `accepted_head_commit`）⇒ 403
    `discard_not_allowed`（`details.reason=producer_accepted_branch`）；
  - 允许：分支 owner（人类，缺省）、父 run（`created_by_run_id` 或 producer 的
    `parent_run_id`）、被验收任务 `grant_json` 授予 `discard` / `merge` 权限的控制器
    run（`role=merger|controller`，或 agent 验收任务的 assignee）；
  - 其余 ⇒ 403 `discard_not_allowed`。
- 已 `discarded` 分支重复调用 ⇒ 200 幂等返回同一 discard record
  （`deduplicated=true`），不再清理、不再写审计。

### 17.3 清理顺序与失败语义

1. **env cleanup**：分支冻结的 `env_recipe` 若声明 `cleanup` 步骤，在 worktree 内
   执行（`shell=False`，argv 数组）。失败 / 超时 / recipe 不可用 / worktree 已不在
   只记录在 `env_cleanup`（`status = ok | failed | skipped | unavailable`，附
   `steps` 摘要），**不阻断**放弃；不保存输出正文。
2. **残留 integration worktree**：清理
   `<workspace>/agent-branches/.integration/merge-<branchId>-*`（无论是否还登记在
   git worktree 列表里），摘要记入 `integration_cleanup.removed`。
3. **分支 worktree**：`git worktree remove --force <workspace_ref>`。**严格 fail
   closed**——删不掉（非零退出、路径仍存在、仍被登记、`workspace_ref` 指向主仓库、
   `shutil.rmtree` 失败）⇒ 409 `worktree_cleanup_failed`；此时分支状态不变、活动
   run 不取消、不写审计（不留半成品）。目录在但已脱离登记 ⇒ 直接删目录。
4. **状态与事件**（同一 SAVEPOINT，CAS 失败整体回滚）：
   - 分支 `state=discarded`（`version+1`；`merged_head_commit`、验收绑定字段不变；
     并发修改 ⇒ 409 `version_conflict`）；
   - 分支上非终态 run（queued / running / waiting / interrupted）级联取消，含
     `parent_run_id` 后代；写入 `cancelled_run_ids` / `unchanged_run_ids`
     （已终态 run 原样进 unchanged）；
   - `agent_events` 追加 `branch.discarded`（挂 `current_run_id` →
     `created_by_run_id` → 最新 run；无 run 的老分支跳过）；
   - 命令层写 `domain_events`（`action=agent_branch.discarded`,
     `resource_type=agent_branch`，payload 含完整 discard record）。

**不改**目标分支 ref：discard 不产生提交、不动合并目标。非工程 run（`branch_id`
为 null）没有分支，不走本接口。

### 17.4 审计还原与脱敏

`GET /v1/agent-branches/{branchId}/audit` 返回：

- `branch`（含 `env_fingerprint` / `file_scope` / `merged_head_commit`）、`runs[]`
  （每条含 attempts / checkpoints（去 state 正文）/ effects / events / handoffs）、
  `attempts`（平铺，附 `role` / `route_id` / `llm_provider` / `llm_model`）、
  `events`（分支上所有 run 的事件流）、`events_next_cursor`、`handoffs`（元数据 +
  `manifest_digest`，**不展开** manifest 正文 / env / commands）、`merges`、
  `acceptances`、`discard`（最近一次 discard record，未放弃 ⇒ null）、
  `env_fingerprint`、`file_scope`、`context_manifests`（逐 run mode + manifest +
  digest）、`budget_usage`、`limit`。
- **脱敏**（`api/branch_audit.py::sanitize`）：密钥 / 凭据类键（api_key / token /
  secret / password / authorization / cookie / credential / signature…）、
  endpoint / URL 类键（url / uri / host / endpoint / dsn / proxy…）、完整对话 /
  正文类键（messages / conversation / transcript / prompt / completion / output /
  body / content / message）一律 `[redacted]`；字符串内嵌 `http(s)://…` 与
  凭据样式串替换为 `[redacted]`；字符串 >512 字符截断（`…[truncated]`）；嵌套
  深度 >8 或列表 >100 项截断。
- **事件流分页**：按 `(created_at_ms, event_id)` 升序 keyset，`limit` 1..200
  （默认 100，超限收敛），游标 HMAC 签名且作用域绑定分支（`agent-branch-audit:
  <branchId>`）；跨分支复用 / 篡改 ⇒ 400 `invalid_cursor`；未知查询参数 ⇒ 400
  `invalid_argument`。
- 旧库缺表 / 缺列 ⇒ 对应数组为空 / 字段默认值，不 500。

### 17.5 API 与拒绝码

- `POST /v1/agent-branches/{branchId}/discard`：请求体 `{reason?, request_id?,
  actor_run_id?}`（未知字段 ⇒ 400 `invalid_argument`）；回执
  `{branch_id, branch, branch_state, discarded, deduplicated, discard, event_id,
  reason, worktree, worktree_status, worktree_removed, env_cleanup,
  integration_cleanup, cancelled_run_ids, unchanged_run_ids}`。
  `discard`（`AgentBranchDiscardRecord`）字段：`branch_id, reason, actor_uid,
  actor_run_id, request_id, event_id, discarded_at_ms, merged_head_commit,
  worktree, env_cleanup, integration_cleanup, cancelled_run_ids,
  unchanged_run_ids`。
- 拒绝码：`agent_branch_not_found`（404）、`agent_run_not_found`（404）、
  `discard_not_allowed`（403）、`branch_already_merged`（409）、
  `worktree_cleanup_failed`（409）、`version_conflict`（409）、
  `invalid_argument`（400）。

### 17.6 验证

- `tests/test_api_agent_branch_discard.py` —— 成功放弃（worktree 移除、integration
  残留清理、分支终态、活动 run 取消、终态 run 不变、git ref 与记录保留、事件与
  审计记录落库、审计视图还原 discard 链）与幂等（重复调用同一 record、不重复清理
  / 审计）；已 merged 拒绝；producer 放弃已验收分支 403 与 merger+grant 放行 / 跨
  owner 404 / 未知字段 400；worktree 清理失败 fail closed（状态、run、审计均不变）；
  env cleanup 失败只记录不阻断；审计脱敏与事件流分页（无重无漏、跨分支游标 400）。

---

## 18. Story 解绑 / 归档切换守卫（0.3.0 · S2f）

### 18.1 边界

- **只判定「已解决」，不自动归档**：切换守卫只解绑（写
  `story_session_bindings.unbound_at`，保留历史行）+ 记 `story.unbound` 事件；
  归档永远显式，沿用 `lifecycle_actions.archive_issue` 语义（归档 ≠ done）。
- **判定 fail safe**：必做 Task 完成且验收通过、无未决 blocker / 审批 / 待处理
  acceptance、无同 Story 的活跃子 run / 非终态分支、项目发布门禁通过；任何一步
  判不出来都记为 blocker（按未解决处理）。
- **所有权**：`story_session_bindings` 归会话所有；`agent_branches.issue_id` 只是
  来源引用。携带 `branch_id` 或子 run（`parent_run_id` / `depth>0` /
  `kind=subagent` / 绑定分支）上下文调用切换守卫、解绑或归档 ⇒ 403
  `story_binding_owned_by_session`。

### 18.2 协作模式

- **team**：`switch-request` 直接解绑并广播 `story.unbound`（actor / reason /
  mode）；不弹窗、不归档、有活跃分支也不阻塞；`switch-decision` 返回 400
  `invalid_argument`（`reason=team_mode_no_decision`）。
- **solo**：`switch-request` 不写业务库，只返回 `{resolved, blockers, options,
  default_option}`。未解决 ⇒ `[continue, unbind_only]`（默认 `continue`）；
  已解决 ⇒ `[archive_and_unbind, reject, unbind_only]`（默认 `reject`）。
  `switch-decision` 由人类显式裁决：`unbind_only` 只解绑且不改 Story 状态、
  不取消子分支；`reject` / `continue` 不变更，重复决策幂等（`deduplicated=true`）。

### 18.3 归档门槛

- `archive_and_unbind` 仅已解决可用，否则 409 `story_not_resolved`（附 blockers）。
- Story 状态不是 `done` / `closed` 时，提前归档必须有人类授权 + `reason` +
  `confirm_archive=true`；缺二次确认 ⇒ 400 `confirm_archive_required`。
- 归档后同时写 `story.archived` 与 `story.unbound`；`issues.status='archived'`
  并 bump revision（不写 `done`）。

### 18.4 API 与拒绝码

- `POST /v1/stories/{storyId}/switch-request`：请求体
  `{session_id, reason?, actor_run_id?, branch_id?}`；响应
  `{story_id, session_id, coordination_mode, resolved, blockers, options,
  default_option, changed, unbound, deduplicated, binding_active, unbound_at,
  reason, actor_uid, actor_kind}`。
- `POST /v1/stories/{storyId}/switch-decision`：请求体
  `{session_id, choice, reason?, confirm_archive?, actor_run_id?, branch_id?}`；
  `choice ∈ {continue, unbind_only, archive_and_unbind, reject}`；响应在 request
  字段之外增加 `choice, archived, human_authorized, story_status, status,
  archived_from_status, archive_reason, archived_by, legacy_archived, auto,
  completion_ready, revision`。
- 拒绝码：`story_binding_owned_by_session`（403）、`story_not_resolved`（409）、
  `story_binding_not_found`（404）、`confirm_archive_required`（400）、
  `invalid_argument`（400）、`story_not_found`（404）、
  `human_authorization_required`（403）、`reason_required`（400）。

### 18.5 模块与验证

- `src/shepherd/flow/story_switch.py` —— resolved 判定、上下文守卫、绑定适配器
  （优先 `runtime.db` 的 `story_session_bindings`，缺表回退 `flow.db` 同名表）。
- `src/shepherd/flow/commands.py` —— `request_story_switch` /
  `decide_story_switch` 命令与 `archive()` 的 session 级守卫 / `story:archive`
  动作校验。
- `tests/test_api_story_switch.py` —— solo 未解决不写入、team 直接解绑并记事件、
  分支上下文 403、`unbind_only`、未解决归档 409、二次确认 → 归档（不写 done）、
  未知字段 400、缺失绑定 404；`tests/test_api_contract_conformance.py` 对账
  两个新操作与 Error enum。

## 19. 子智能体工具面（0.3.2 · #231-a）

模型侧至今只能通过 HTTP 写面建 run，没有 LLM-facing 的工具。本节定义 #231 的
**第 1/3 片**：一个 `subagent` 工具 + subagent run 的生命周期入口（**不含 worker
执行**；worker 见 §20，executor / worktree 见 §21）。

### 19.1 单一工具、五个动作

`src/shepherd/tools/subagent.py` 定义 `SUBAGENT_TOOL_DEF`，在
`core/loop.py::build_registry()` 注册为 **一个** 工具（不是五个）：动作挂在 `action`
上，`policy` 用 `tool_policy.declare` 逐个动作声明风险级别（`spawn` / `cancel` 为
`safe_write`，`wait` / `result` / `list` 为 `read_only`）。

- `spawn` → `{run_id, status, route, context_mode}`；参数 `route`、`prompt`、
  `context_mode`、`project_id?`、`file_scope?`、`worktree_isolation?`。
- `wait` → 轮询 **DB 状态**（不阻塞子任务），`wait_s` 夹到 `0..30`；返回
  `{run_id, status, summary?, error?, error_code?, next_action_hint?}`。
- `result` → 只读快照（不轮询）；未完成只返回当前状态。
- `cancel` → 幂等（终态再取消只追加 `run.cancel_ignored`，`cancelled=false`）。
- `list` → 只列**当前父 run** 派生的子 run（新 → 旧，`limit` 夹到 `1..20`）。

「当前父 run」由执行侧写入 `contextvars`（`tools/subagent.py::set_run_context`），
**模型不能指定**父 run；没有上下文 ⇒ `subagent_run_context_missing`（fail closed）。

### 19.2 route 与覆盖参数

- 首版只允许公共 route 名 `reviewer` / `researcher`（`builtin:reviewer` /
  `builtin:researcher` 的 route 快照）；#231-c 起 `executor` 已开放（§21）。
- `SUBAGENT_ROUTES_PENDING` 机制保留（已知但未开放的公共 route 名 ⇒
  `route_unavailable`，`details.reason = "route_not_available"`，工具层把 `reason`
  原样透出）；#231-c 起该集合为空；其它名字 ⇒ `route_not_found`。
- 不接受 provider / model / permissions / endpoint / key 等覆盖参数：handler 签名里
  没有这些参数，registry 直接拒（`不支持这些参数`）；`overrides` 恒为空。
- 返回值与错误只含公开字段（route 名字），不暴露 route snapshot 的
  `llm_provider` / `llm_model` / `permissions` / `allowed_models` 等内部字段。

### 19.3 生命周期入口与四道闸门

`flow/agent_run_lifecycle.py::create_subagent_run` 复用 `create_run` 的事务、route
解析（继承父快照为天花板）与 context manifest，只额外做 subagent 专属校验，且**全部
在建 run 之前判完**（任何一道不过 ⇒ 抛错，调用方事务回滚，**不留 queued run**）：

1. **父 run** 必须存在且可见，且未终态（终态父 run ⇒ `invalid_transition`，
   `reason=parent_run_not_active`）。
2. **depth**：父 run `depth >= 1` ⇒ `subagent_depth_exceeded`（默认最大 depth 1）。
3. **并发**：同一父 run 下 `queued + running + waiting` 子 run 达到 3 个 ⇒
   `subagent_concurrency_limit`，不入队。
4. **prompt / context_mode**：prompt 非空且不超过 8000 字符（超限
   `subagent_prompt_too_long`，**拒绝不截断**）；`context_mode` 首版只接受 `spawn`
   （`fork` ⇒ `subagent_context_mode_unsupported`）。

`create_run` 的 `kind` / `trigger_kind` 已参数化（默认仍是 `manual` / `manual`）；
subagent 用 `kind=subagent` / `trigger_kind=subagent`（`agent_runs` 的 CHECK 早已
允许）。`parent_run_id` / `root_run_id` / `depth` 由 `store.create_run` 从父 run 推出。
**没有 `parent_scene_id` / `root_scene_id` 列**（scene 是唤醒树
`agent_wake_inbox` 的字段，与 run 树不同源）⇒ 无可填之处，也不为此新增列。

### 19.4 事件与请求事实

不新增表 / 列，只多两种 append-only 事件：

- `run.prompt`（`EVENT_RUN_PROMPT`）：payload `{prompt, chars, context_mode}`；任务
  输入的唯一来源（`spawn` 为 fresh，不带父对话）。helper：
  `record_run_prompt` / `read_run_prompt`。
- `run.result`（`EVENT_RUN_RESULT`）：payload `{summary, chars}`，摘要截断到 8000
  （`MAX_RUN_RESULT_CHARS`）；只存最终回答摘要，不存完整对话 / CoT / 工具原始输出。
  helper：`record_run_result` / `read_run_result`。成功但无 `run.result` ⇒
  `subagent_no_result`。

`worktree_isolation` / `file_scope` / `project_id` 进 `run.created` 事件的 `request`
块（`create_run(..., created_extra=...)`）：切片 1 只**记录请求事实**，不建分支；
#231-c 起 `executor` + `worktree_isolation=true` 会真的建分支并把 `branch_id` 绑到
run 上（§21）。`run.created` 事件同时补上 `root_run_id` / `depth` 两个审计字段（纯增量）。

### 19.5 模块与验证

- `src/shepherd/tools/subagent.py` —— 工具声明 + 五动作 handler + run 上下文
  （contextvars）+ 归属隔离（`agent_run_not_found`）。
- `src/shepherd/flow/agent_run_lifecycle.py` —— `create_subagent_run`、
  `active_child_count`、`run.prompt` / `run.result` 读写 helper、`kind` /
  `trigger_kind` 参数化、`created_extra`。
- `src/shepherd/core/loop.py` / `src/shepherd/tools/__init__.py` —— 注册与导出。
- `tests/test_subagent_tool.py` —— 工具注册与声明↔schema 同源、spawn 建 run +
  prompt 事件 + 请求事实、四道闸门与「不留 queued run」、覆盖参数被 registry 拒、
  wait/result/cancel/list 语义与归属隔离、`manual` / `cron` 创建路径未回归。

---

## 20. 子智能体 worker（0.3.2 · #231-b）

§19 的工具面把 `kind=subagent` 的 run 写进队列，但**当时没有消费方**。本节是切片 2/3：
gateway 进程内的后台 worker 消费本 profile 的只读 subagent run，把它们跑到终态。
切片 3/3（#231-c：`executor` route + worktree 执行）见 §21。

### 20.1 运行形态与归属

- **进程内后台 worker**（`gateway/subagent_worker.py::SubagentWorker`）：daemon 线程 +
  自己的 asyncio 循环，与 `cron/scheduler.py::start_cron_scheduler` 同款生命周期语义
  （随网关进程生灭，**不新增 systemd unit**）。
- gateway 启动期调 `start_subagent_worker(profile, config)`（`gateway/run_feishu.py`）。
- 归属：只 claim `kind=subagent` **且** `owner_profile == 当前 profile` 的 run；
  `manual` / `cron` / 别的 profile 的 run **一律不碰**（候选查询已过滤，claim 前再校验一遍）。
- route：`reviewer` / `researcher`（只读）与 `executor`（#231-c 开放；见 §21）。
- 并发上限 `deployment.subagent_worker.max_concurrent`（缺省 3，与「同一父 run 最多
  3 个活跃子 run」同一数字）；空队列轮询间隔 0.5s。

配置（`config_loader.DEFAULT_CONFIG` / `config_schema.CONFIG_SCHEMA`，默认开）：

- `deployment.subagent_worker.enabled`（bool，缺省 `true`）—— `false` 则 gateway
  启动时不拉起 worker 线程；
- `deployment.subagent_worker.max_concurrent`（int ≥ 1，缺省 `3`）—— 坏的取值回退缺省。

### 20.2 执行闭环

1. **候选（只读查询）**：本 profile 的 subagent run —— `queued` / `interrupted`，或
   `running` 且 active attempt 租约已过期（`lease_expires_at_ms <= now`）；`role` ∈
   已开放 route；`parent_run_id` 非空。
2. **claim**：`lifecycle.claim_run`（CAS + 唯一 active attempt，租约 90s）。抢不到
   （`already_claimed`）不是错误，下一轮再看。
3. **输入**：`run.prompt` 事件是任务输入的唯一来源（`context_mode` 只接受 `spawn`；
   缺失 ⇒ `subagent_prompt_missing` 失败）。
4. **工具面**：按 route + 冻结权限（`route_snapshot.permissions`）构造**显式白名单**
   注册表（默认拒绝，见 §20.3）。
5. **执行**：`core/loop.py::agent_loop_outcome` 以**独立空白上下文**跑（不带父对话、
   不加载 profile SOUL、不注入技能目录）；system 只描述子智能体角色与 route。
6. **步骤边界**：工具调用落 `run.progress`（`tool:<name>` / `tool:<name>:done`，
   只写步骤摘要，不写参数 / 工具输出 / CoT）；心跳每 30s 续租；
   `interrupt_provider` 在检查点回答「是否取消 / 租约是否丢失」。
7. **收尾**（`finish_attempt` 为唯一闸门）：
   - 成功 ⇒ `run.result`（截断 8000）与 `finish_attempt(succeeded)` **同一事务**；
   - 失败（异常 / 非 `completed` 退出 / 空结果 / 结果命中凭据模式 / 缺 prompt /
     非 spawn 模式）⇒ **不写结果**，`finish_attempt(failed, error_code=...)`；
   - 取消 ⇒ `cancel_run` 已把 run / attempt 写成 `cancelled`，worker 只停手、不写终态；
   - 租约丢失 ⇒ 旧 attempt 无写权 ⇒ 停手（见 §20.4 的写闸门）。

### 20.3 显式白名单工具面（默认拒绝）

- `reviewer` = `read_file` + `search_files`（只读审阅，无联网语义）；
- `researcher` = `read_file` + `search_files` + `web_search`（含联网检索）；
- `executor`（#231-c）= read 分子 + `write_file` / `patch_tool` / `terminal` /
  `process`（`write` / `exec` 分子）；只读 route 的白名单里没有它们。绑了
  `branch_id` 的 run 再套工作区围栏（§21.4）。

规则：

- 生效工具 = route 白名单 ∩ 权限分子（`PERMISSION_TOOLS`：`read` = read_file /
  search_files / web_search；`write` = write_file / patch_tool；`exec` = terminal /
  process）。权限为空 / 缺字段 ⇒ 零工具。
- 白名单外的工具**根本不注册**：`get_schemas()` 里没有 ⇒ 模型看不见；硬调只拿到
  「not registered」并留 `ToolCallRecord`（`success=False`）+ 审计。
- `subagent` 工具**不在**任何 route 白名单（depth 另有服务端校验兜底：
  `create_subagent_run` 拒绝 depth ≥ 1 的父 run）。
- 未知 / 未开放 route ⇒ 零工具。

### 20.4 写闸门与租约（不双写）

- `record_run_result` 是**无闸门**的 append-only helper ⇒ worker 在成功收尾的同一事务里
  **先** `heartbeat_run`（过 `_require_live_attempt`：active / run 未终态 / 租约未过期，
  顺带续租），再 `record_run_result` + `finish_attempt`。被 reclaim 的旧 attempt 走这条
  路会被 `stale_attempt` 拒掉，**一个字节都不写**（否则 `read_run_result` 取最新一条
  会被旧 attempt 的结果覆盖）。
- 心跳发现 `stale_attempt` ⇒ 标记 `lease_lost`，`interrupt_provider` 返回 `lease_lost`，
  执行体在检查点停手。
- 旧 attempt 的成功收尾被拒时，`execute()` 的结局如实报 `stale_attempt`（不谎报成功）。
- gateway 重启：旧 attempt 的 90s 租约过期后由新 worker 的 claim 走 reclaim 接管。

### 20.5 稳定错误码（只增不改）

- `subagent_prompt_missing` —— `run.prompt` 缺失或为空；
- `subagent_empty_result` —— 结果为空（`completed` 但正文空 / `exit_reason=empty_content`）；
- `subagent_execution_failed` —— 执行体异常或非 `completed` 退出（如 `max_turns_exhausted`）；
- `subagent_result_secret_detected` —— 结果文本命中凭据模式（文本不落库）；
- `subagent_context_mode_unsupported` —— 非 `spawn` 的 `context_mode`；
- `route_not_available` —— 未开放 route 的防御性出口（正常路径不会 claim）。

### 20.6 模块与验证

- `src/shepherd/gateway/subagent_worker.py` —— `SubagentWorker`、`SubagentJob`、
  `RunHooks`、`StepReporter`、`allowed_tools` / `build_route_registry` /
  `build_fresh_context` / `build_run_config`、`worker_settings` /
  `start_subagent_worker`。
- `src/shepherd/config_loader.py` / `config_schema.py` —— 两个配置键；
  `docs/design/configuration-facts.md` 由 `scripts/gen-config-table.py` 重新生成
  （表是构建产物）。
- `src/shepherd/gateway/run_feishu.py` —— 启动期
  `_start_subagent_worker(PROFILE, _profile_config)`。
- `tests/test_subagent_worker.py` —— 定向测试：候选隔离（manual / cron / 别的
  profile 不动）、`executor` 可 claim 可执行（#231-c）、白名单默认拒绝与硬调留痕、成功收尾（结果 + 终态 +
  进度 + 工具面 wait/result 闭环）、截断、异常 / 空结果 / 非 completed 退出 / 凭据命中 /
  缺 prompt / 非 spawn 模式全部「失败且无 `run.result`」、取消不写终态、租约过期 reclaim
  与旧 attempt 不能覆盖、心跳 `lease_lost`、双 worker 抢同一 run 只有一人赢、默认
  runner 的 fresh 上下文 + 收窄工具表 + 进度、配置缺省与接线、后台循环启动 / 停止。

## 21. executor 与 `worktree_isolation` 开关（0.3.2 · #231-c）

#231 的切片 3/3：开放 `executor` route，并实现 `worktree_isolation` 开关（**默认关闭**，
由智能体在创建时按项目要求设置）。本节补齐 §20 里留给切片 3 的部分：
`SUPPORTED_ROUTES` 现为 `reviewer` / `researcher` / `executor`（真源
`lifecycle.SUBAGENT_ROUTES`），`SUBAGENT_ROUTES_PENDING` 为空。

### 21.1 `spawn` 参数语义

- `worktree_isolation`（bool，默认 `false`）只对 `executor` 生效；只读 route 忽略该参数，
  **不创建分支**（spawn 返回值里没有 `branch_id`）。
- `project_id` 缺省继承父 run；`file_scope`（可选）原样传给 `create_branch`。
- `false`：不建分支 / worktree，子 run 在**共享工作区**执行（`branch_id` 为空）。
  该 run 的 worker 工作区锚点 = 项目的工程路径（父 agent 在该项目的真实工作目录）；
  项目不是工程型 / 路径不可解析 ⇒ 退回默认工作区锚点。修改直接落共享工作区，不涉及合并。
- `true`：`create_subagent_run` 先复用 `agent_branch_lifecycle.create_branch()`
  建分支 + worktree（快照 / file_scope 归一化 / env 指纹 / `branch.created` 事件全套复用），
  再把新 run 绑定到该 `branch_id`。spawn 返回值与 `wait` / `result` 信封都带公开的
  `branch_id` —— **不自动合并**，由父 agent 或其它任务 review / merge。
- 缺项目（父 run 无项目且 spawn 没传）⇒ `subagent_worktree_project_required`（不入队）。

### 21.2 fail closed 与孤儿清理

- **创建失败 fail closed**：`create_branch` 抛 `BranchError`（不是 git 仓库 /
  git 不支持 worktree / 管理型项目 / file_scope 非法 / 快照失败 …）一律折成
  `worktree_create_failed`，`details.reason` 带原始归因码；**绝不**静默降级到共享工作区
  （这一点比 Hermes 的静默降级更严格：避免「以为隔离、实则写主工作区」）。
- **分支建好但 run 没建成**：`create_subagent_run` 捕获后 best-effort 清理 worktree
  （`worktree remove` + 删 git 分支 + `worktree prune`，复用
  `agent_branch_workspace.remove_worktree`），分支行随调用方事务回滚，不留孤儿。
- **跑之前 worktree 不见了**：worker 的 `execute` 预检 `branch_id` 绑定的
  `workspace_ref` 必须存在，否则 `subagent_branch_workspace_missing` 失败（不写结果）。
  （更早的一道闸门在 `claim_run`：分支 env 指纹重算不一致 ⇒ `env_drift` 拒绝 claim，
  run 留在队列里，绝不会落到共享工作区。）

### 21.3 执行作用域（`contextvars`，不改进程 env）

gateway 里多个 worker 并发跑在同一进程 ⇒ 作用域一律走 `contextvars`（随 asyncio 任务 /
线程传播），**不改** `SHEPHERD_WORKSPACE` 这类进程级变量：

- **工作区锚点**：`paths.set_run_workspace_override(workspace_ref)` ——
  `get_workspace_path()` 的第 0 优先级（空 ⇒ 行为逐字不变）。worktree run 锚到
  `branch.workspace_ref`；无 worktree 的 executor run 锚到项目工程路径。
- **项目上下文暂停**：`project_context.suspend_project_scope()` —— 子智能体是 fresh
  作用域，不借用父会话「当前 Story」的项目绑定（显式传 `story_id=` 的调用不受影响）。
- **交互式审批暂停**：`self_guard.suppress_approval_requests()` —— 需要人类点头的调用
  直接拒绝（fail closed，可恢复失败），不发卡、不轮询、**不阻塞子 run**（对齐 Hermes 的
  `subagent_auto_approve=false`）。作用域退出时三者成对还原。

### 21.4 工作区围栏（worktree run 不得越界）

绑了 `branch_id` 的 run，白名单里的写 / 执行工具再套一层闸门（`build_route_registry(
..., workspace_root=...)`，未绑分支不加）：

- `write_file` / `patch` 的 `path`、`terminal` 的 `workdir` 必须落在 worktree 内
  （相对路径按 worktree 解析；符号链接按 realpath 判定），越界 ⇒ `[blocked]` 文字结果；
- `approval.classify_tool_risk` 判为 `dangerous` 的调用（递归删根 / `sudo` / 管道执行
  下载脚本等模式）⇒ `[blocked]`（审批默认拒绝的执行面）；
- 判不出风险 ⇒ fail closed 拒绝。拒绝都是**工具结果文本**（模型看得到、能改计划），
  run 继续跑到终态，不会卡在等待审批。

### 21.5 成功后的 worktree 处置（不自动合并）

`finish_attempt(succeeded)` 之后读 worktree 的 `git status --porcelain` 与 HEAD：

- **无新 commit 且工作树干净** ⇒ **回收**：`worktree remove` + 删 git 分支 + 分支行置
  `discarded`，事件 `run.branch_outcome` 记 `outcome="reclaimed"`；
- **有改动**（未提交改动或 HEAD 已推进）⇒ **保留**分支与 worktree，记
  `outcome="kept"`；`dirty` / `head_commit` 一并进 payload；
- 读不出 git 状态 / 回收失败 ⇒ 保守**保留**（绝不删可能有改动的分支）；处置失败是旁路，
  不改写 run 的终态；
- 失败 / 取消 / 租约丢失的 run 不处置（worktree 原样留着，供人排查）。

`run.branch_outcome` 事件 payload：`{branch_id, outcome: "kept"|"reclaimed", head_commit,
dirty}`（`lifecycle.record_run_branch_outcome` / `read_run_branch_outcome`）。

### 21.6 模块与验证

- `src/shepherd/tools/subagent.py` —— `ROUTES` 加 `executor`；描述 / schema 写明
  `worktree_isolation` 默认关闭、由 agent 按项目要求决定；spawn / wait / result 信封带
  `branch_id`。
- `src/shepherd/flow/agent_run_lifecycle.py` —— `SUBAGENT_ROUTE_EXECUTOR`、
  `SUBAGENT_ROUTES_PENDING = ()`、`_create_subagent_worktree`（`create_branch` 包装 +
  错误码折返）、`_cleanup_orphan_worktree`、`EVENT_RUN_BRANCH_OUTCOME` 与读写 helper。
- `src/shepherd/gateway/subagent_worker.py` —— `SUPPORTED_ROUTES` / `ROUTE_TOOLS`
  （executor 白名单 7 个工具）/ `_builtin_tool_defs`（含写与执行工具）/
  `build_route_registry(workspace_root=)` + `_fence_tool` / `_inside_workspace` /
  `SubagentJob.{branch_id, workspace_root, project_id}` / `_resolve_execution_workspace` /
  `_enter_execution_scope` / `_exit_execution_scope` / `_settle_branch_after_success` /
  `_worktree_state` / `EXECUTOR_TOOL_POLICY`。
- `src/shepherd/paths.py` —— `set_run_workspace_override` / `reset_run_workspace_override` /
  `get_run_workspace_override`（`get_workspace_path()` 第 0 优先级）。
- `src/shepherd/flow/project_context.py` —— `suspend_project_scope` /
  `restore_project_scope` / `project_scope_suspended`。
- `src/shepherd/security/self_guard.py` —— `suppress_approval_requests` /
  `restore_approval_requests` / `approval_requests_suppressed`（
  `request_code_modify_approval` 在暂停作用域直接拒）。
- `src/shepherd/security/approval.py` —— `classify_tool_risk` / `is_workspace_bounded`
  提为模块级纯函数（`ApprovalEngine` 委托它们，判据只此一处）。
- `tests/test_subagent_worktree.py` —— 12 条定向测试：默认 false 共享工作区不建分支、
  true 建分支 + worktree + 只在 worktree 写 + 返回 `branch_id` + 不自动合并、干净回收、
  缺项目 / 建 worktree 失败 / 建好分支但 run 失败清理孤儿 / worktree 消失 fail closed、
  只读 route 忽略开关、审批默认拒绝不阻塞、围栏拒绝越界与危险命令（放行 worktree 内写）、
  失败 run 保留 worktree。
- `tests/test_subagent_tool.py` / `tests/test_subagent_worker.py` —— 原有「executor 未开放」
  的断言改为「已开放」并加 `ROUTES` 与 `lifecycle.SUBAGENT_ROUTES` 同源守卫。

## 22. 网关聊天回合的根 run（0.10.0 · #610）

`subagent` 工具在生产路径上不可达（GitHub #610）：`tools/subagent.py` 的
`_RUN_CONTEXT` 在 `src/` 里**零调用**，Feishu / Flute 聊天回合与 cron 执行都不建
parent run ⇒ 真实聊天里的 `subagent(spawn/list/wait/result/cancel)` 一律返回
`subagent_run_context_missing`。本节把「回合根 run」的生命周期与上下文绑定钉死。

### 22.1 粒度与身份

- **粒度**：每个**真实入站聊天回合**一条根 run（= 一次 `_process_for_profile` 执行）。
  不是 session 级，也不是每个 tool call 一条。
- **属性**：`kind=manual`、`trigger_kind=manual`、`depth=0`、`root_run_id=self`
  （沿用既有 `create_run` 的生成逻辑，不新增迁移 / 列 / 表）。
- **owner_uid** 只取网关**校验后**的发送者身份（`msg.user_id` → `user.user_id`
  回落，适配器已规范化）；空 / 占位值（`unknown` 等）**不算身份** ⇒ fail closed：
  不建根 run、记 warning，聊天照常继续，`subagent` 仍返回
  `subagent_run_context_missing`。绝不拿 profile / 默认 uid 伪造 owner，也不读模型参数
  或工具入参。
- **owner_profile** = 当前运行 profile；**project_id** = 本回合
  `_turn_project_scope` 解析出的项目（无 ⇒ `None`）。
- **request_id**（可重放键）：`chat-turn:<turn_id>`（`_turn_id` 来自 journal）；无
  journal ⇒ `chat-turn:<session_id>:<message_id>`；两者都无 ⇒ 空串（不幂等，但回合照常）。
- **重复投递 / 重放命中已终态根 run** ⇒ 记 warning + 降级为「无 run context」，
  **不再** claim 已终态 run（终态不可改是既有不变量）。

### 22.2 生命周期（短事务，不持锁跨 agent loop）

`src/shepherd/gateway/turn_root_run.py::turn_scope` 包住 `_process_for_profile` 的
agent loop 段：

1. `create_run(viewer_uid=owner_uid, owner_profile=profile_id, project_id=…,
   kind=manual, trigger_kind=manual, request_id=…)` —— 同 owner + request_id 幂等
   （返回既有 run 且 `created=False`）；
2. `claim_run(…, worker_id=f"gateway:{profile_id}:{pid}")` —— CAS + 唯一 active attempt
   （lease 90s / 心跳 30s，`HEARTBEAT_INTERVAL_SECONDS` 取生命周期真源）；
3. `run_context_scope(run_id, owner_uid, owner_profile, project_id)` 进入上下文，驱动
   agent loop（含 PostLoopGuard 重试 —— 一个回合只建一次根 run）；
4. 离开作用域：先停心跳、**reset contextvar**，再 `finish_attempt` —— 正常结局
   `succeeded`；agent loop 抛异常 / guard 重试也失败 / 非 `completed` 的
   `exit_reason`（`context_overflow` / `max_turns_exhausted` / `interrupted` …）⇒
   `failed`，`error_code` 用稳定短码（`gateway_turn_agent_error` /
   `gateway_turn_abnormal_exit`），`error_summary` 只放脱敏摘要（异常类型 / exit_reason）。

- **每个函数各自短事务**（`flow.commands._transaction`）：agent loop 执行期间**不**持有
  flow.db 写锁；本模块**不**写 SQL。
- **降级**：create / claim / finish / 心跳失败只记 warning，**绝不**挡聊天（ledger 坏了
  不能把普通对话拖死）；此时没有 run context，`subagent` 仍 fail closed，不会静默成功。
- **未 `wait` 的子 run**：回合结束不取消 / 不删除（run 行独立，由 worker 继续跑）；
  「回合结束后把结果回推同一聊天」另立项，不在本卡。
- **异常不吞**：`__aexit__` 返回 `False`，body 的异常继续传播（收尾失败也不掩盖它）。

### 22.3 上下文绑定（`contextvars`，token-safe）

- `tools/subagent.py::run_context_scope(...)` 是**生产入口**：`token =
  _RUN_CONTEXT.set({...})`，`finally: _RUN_CONTEXT.reset(token)` —— 离开作用域**精确
  恢复外层上下文**（不是抹成 `None`），嵌套 / 并发任务互不干扰。`run_id` /
  `owner_uid` 为空 ⇒ `ValueError`（fail closed：不伪造父 run）。
- `set_run_context` / `reset_run_context` 原样保留（测试与兼容入口，语义不变）。
- 工具 handler 与并行工具任务从调用栈继承 `_RUN_CONTEXT`；跨线程路径沿用
  `_send_message` 的 `copy_context()` 机制。

### 22.4 其它生产入口

- **cron**（`cron/scheduler.py::_run_declared_with_run_context`）：cron 已建好并 claim
  了 `kind=cron` 的 run ⇒ 驱动 `_run_declared` 时把**同一条** run 绑进
  `run_context_scope`（owner 是服务主体 `cron:<job_id>`，`agent_run_link.cron_owner_uid`
  转发），**不**另造 manual 根 run。`job["id"]` 缺失 ⇒ 不绑上下文，只降级。
- **subagent worker**（`gateway/subagent_worker.py::_default_runner_factory`）：默认
  runner 在真正驱动 `agent_loop_outcome` 时把本 run（`SubagentJob.run_id` /
  `owner_uid` / `owner_profile` / `project_id`）绑成父上下文。当前 depth 规则禁止子 run
  再派子 run（服务端 `subagent_depth_exceeded` 兜底，工具白名单也不注册 `subagent`）
  ⇒ 绑定是 future-proof，**不**放开 depth。测试替身 runner 不绑（父方上下文在测试里
  可照常模拟）。
- **CLI / 其它 agent loop 入口**：没有可信 owner 身份 ⇒ 保持 fail closed（不建根 run）。

### 22.5 模块与验证

- `src/shepherd/gateway/turn_root_run.py` —— `turn_scope` / `TurnScope` /
  `start_turn_root_run` / `heartbeat_turn_root_run` / `finish_turn_root_run` /
  `turn_owner_uid` / `turn_request_id` / `CODE_TURN_AGENT_ERROR` /
  `CODE_TURN_ABNORMAL_EXIT` / `EXIT_REASON_COMPLETED`（与 `core/loop.py::EXIT_COMPLETED`
  同源，测试钉住；本模块不 import `core.loop`，免得网关被拖进 LLM 依赖链）。
- `src/shepherd/gateway/core.py::_process_for_profile` —— agent loop 段包进
  `turn_scope`：owner 由 `turn_owner_uid(msg, user)` 取；三处 except 分支
  `mark_failed`，guard 重试成功 `clear_failed`，作用域尾部 `note_outcome`。
- `src/shepherd/tools/subagent.py` —— `run_context_scope`（token-safe）。
- `src/shepherd/cron/scheduler.py`、`src/shepherd/cron/agent_run_link.py` —— cron 侧绑定
  已有 cron run。
- `src/shepherd/gateway/subagent_worker.py` —— 默认 runner 绑本 run 上下文。
- `tests/test_gateway_turn_root_run.py` —— 20 条定向测试：身份只取校验后发送者（占位值
  fail closed）、`EXIT_REASON_COMPLETED` 与 `core.loop` 同源、根 run 生命周期
  （manual / depth 0 / succeeded / failed / 非 completed 结局 / mark_failed +
  clear_failed）、无身份不建 run 且 `subagent` 仍 `subagent_run_context_missing`、
  create / claim / finish 失败只降级、重放终态 run 不再 claim、contextvar 精确复位、
  作用域内真 spawn / list 且 `parent_run_id` 指向根 run、owner / 回合归属隔离、
  `GatewayCore.process` 生产路径回归（不手工 `set_run_context`）、worker claim 后
  `wait` succeeded + summary / `result` 快照、worker 默认 runner 绑定。
- `tests/test_cron_agent_run_lifecycle.py` —— 2 条：cron 执行看到的是**已 claim 的 cron
  run**（不另造 manual 根 run），job 无 id 时只降级不挡执行。
