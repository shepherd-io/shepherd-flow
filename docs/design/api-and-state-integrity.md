# 对外接口与状态完整性：权威边界

> 状态：设计中（本文描述目标形态，尚未实现）
> 面向读者：内核贡献者、对外接口实现者、接入方
> 前置阅读：[flow-engine.md](flow-engine.md)、[story-authority.md](story-authority.md)、[unified-uid.md](unified-uid.md)

---

## 一、问题

Story / Phase / Task 这套模型原本只在「本实例内的智能体」之间使用。一旦通过接口对外开放，多出三个前提：

1. **执行体不在本机**。智能体可能分布在不同机器上，内核既看不到它的工作区，也停不掉它的进程。
2. **操作者不是本实例的进程**。写操作来自外部身份，必须能证明「你是谁」，还要能证明「这件事该你做」。
3. **交付物不只是代码**。业务侧的交付可能是构建包、图集、配置表，git commit 只是其中一种。

这三个前提各自都会打破一条现有假设。本文只解决一件事：**在什么位置、由谁、凭什么判定状态可以推进。** 其余（流程编排、界面、上层领域模型）不在本文范围。

### 非目标

- 不做多租户计费与配额
- 不做任务「接受 / 拒绝 / 撤回」的完整状态机（首版只做派发、领取、过期、改派）
- 不做 WebSocket 推送（内网轮询足够）
- 不做 Git 服务端钩子的实现（契约先冻结，见 [release-gate.md](../contracts/release-gate.md)）

---

## 二、现状

先把代码事实列清楚，避免按文档想象。

- **没有 HTTP 面**：仓库内没有路由定义。Story 的读写只有 CLI、工具调用、即时通讯卡片回调三条路径。
- **任务不能唯一领取**：`flow_tasks` 只有 `status`、`assignee`、`completed_at`；`update_task_status()` 是无条件 UPDATE。没有租约、没有版本号、没有领取记录。
- **完成判定只看两层**：`check_story_complete()` 检查所有 phase 与 task 是否为 `done`，不查缺陷、不查证据、不查验收。
- **缺陷表已退役**：`flow_bugs` 新库不再建表；Bug 统一为 `issues.type='bug'`；旧库保留只读门禁兼容。
- **归档有多条旁路**：`archive_story()` 有四个直接调用点，其中「待收口超时结算」只判断有没有进度日志，会把未完成的 Story 归档；人类命令路径不经过完成判定。
- **`delivery` 已被占用**：`flow/delivery.py` 指消息投递（发往哪个渠道），与交付物无关。新概念必须另起名字。
- **项目成员不存在**：有 `projects` 与 `story_project_bindings`，没有成员表与项目级角色。现有 `security/roles.py` 是 profile 级角色，与项目无关。
- **模板不记版本**：`story_flow_bindings` 只记 flow 名字，版本与摘要都没有。

结论：这不是「暴露已有能力」，而是第一次给一个没有服务边界的系统画边界。工作量集中在内核，不在接口层。

---

## 三、权威边界

### 3.1 两个面

- **控制面**：内核、通信层、调用方。可以同机，也可以分机。
- **执行面**：智能体本体所在的机器。跨机的全部复杂度都在这里。

### 3.2 唯一写入口

同一个事实只能有一个写入口和一个真相源。现状有三条写路径，加接口就是四条。**原子性只能落在进程内的单一事务边界里**，不可能在 HTTP 层做。

因此顺序是固定的：先有命令服务（command service），再有接口。接口只做三件事：认证、参数校验、调用命令服务。**接口层禁止出现 `INSERT` / `UPDATE` / `DELETE` 字面量**，建议用 CI 规则强制。

### 3.3 三条线

- 身份线：通信层铸号与发凭据
- 权威线：内核命令服务判状态
- 证据线：交付账本存不可变证据

任何一方都不许成为第二个真相。调用方可以缓存（读模型），缓存丢失不得影响任何一条任务的真实状态——这是判断「缓存还是影子主库」的唯一标准。

---

## 四、身份模型

### 4.1 三条链

- **uid**：身份。一个智能体一个账号；人类也有账号（`accounts.kind = human | agent`）。
- **API 凭据**：向控制面证明「我是这个 uid 的某台机器」。一机一把，单独吊销。
- **Git 凭据**：向代码托管证明「我是这个 GitLab 用户」，走 SSH。

三者不可混用。API 凭据不用于 git，git 凭据不用于 API。

### 4.2 归属关系

一个人类可以协同多个智能体，`accounts.owner_uid` 表达这层归属。**它只表达归属，不参与鉴权**——这是现有代码里已经写明的纪律，本文沿用。

Git 账号默认只发给人类。智能体在 commit 里用作者名表达「是哪个智能体做的」，但**提交身份仍然是人类那个 Git 账号**。因此运行时只能定位到人，定位不到智能体。这条限制决定了后面两处判定。

### 4.3 四级判定，逐级返回

1. `authenticated` —— 凭据有效
2. `account_active` —— 账号未停用
3. `project_authorized` —— 是项目成员，且角色够
4. `task_responsible` —— 是这条任务的派发对象或合法接管者

「在线」不参与任何一级。每次拒绝都要说明是哪一级失败，错误码不可复用。

### 4.4 撤权的三个粒度

- **账号级**：`accounts.status = disabled`，全部项目失效
- **项目成员级**：`project_members.revoked_at_ms`，该项目失效
- **凭据级**：某把 key 吊销，某台机器失效

项目成员被撤销时：**已有租约立刻失效（写全拒），但已产出的成果可被新接单者继承。** 继承的是 commit，不是 claim，不是交付记录，更不是验收结论。

---

## 五、项目与角色

四档角色，语义对齐常见的代码托管模型：

- **reporter**：读项目、建 Story 与缺陷、评论
- **developer**：reporter + 领取任务、提交交付、读自己被派的任务
- **maintainer**：developer + 派发、指派、接验收任务、退回交付、改任务状态、归档、越闸、改项目设置（#110）
- **owner**：maintainer + 删 Issue、删项目、管成员

四条硬约束，缺一条就会被绕过：

1. **授予角色不超过自己的角色**
2. **不可自我提权**，不可授给自己的分身或子 agent（`agent_relations` 已有父子边）
   —— #354 的例外：成员给自己**拥有**的智能体授项目角色时，经委托位放行，但受
   「不超过自身角色」与「不超过该智能体人类 owner 在本项目的角色」（403
   `role_exceeds_owner`，判据 `authz.role_exceeds_owner`）双约束
3. **验收独立性不能靠角色满足**：maintainer 有验收权，但若是交付者本人或同一 owner，仍拒绝
4. **命名必须分开**：项目 `owner` 与 `issues.owner`（派发权归属）是两个概念，接口里分别叫 `project_role` 与 `story_owner`

`owner` 的授予必须人类二次确认：AI 只能提议，人类批准后生效。提议者不得自批。

任务级 `assignee` 独立判定，不折进角色。

成员管理的 HTTP 入口（#128）：`GET/PUT/DELETE /v1/projects/{projectId}/members[/{subjectUid}]`
与 `GET /v1/projects/{projectId}/members/events`。写路径统一 `project:member_manage`
（owner 直通；maintainer+ 非 owner 返回 202 项目级审批，见
[access-and-membership](access-and-membership.md) §八）。成员投影的 `revision` 直接取
活跃成员行 `granted_at_ms`（单调递增，不新增列/表）；撤销 = 标 `revoked_at_ms`，下一次
受保护调用因不再是成员被项目级拒绝。归属绑定本身不带来项目访问；智能体的授权作用域
与项目角色是两套坐标（成员管理不自动补授权作用域）。

**项目角色不是工作项角色。** 工作项上还有报告人、创建人、分配人、经办人、完成确认人五类角色，以及由状态派生的「当前负责人」。项目 `maintainer` 有完成确认能力，但仍然是经办人本人或同一 owner 时不能最终完成确认。需求、Bug 是两个生命周期家族；状态、迁移和完成守则从生命周期版本读取，执行步骤从 Flow 版本读取。完整模型见 [工作项状态与角色](work-item-status-and-roles.md) 与 [生命周期与执行 Flow](lifecycle-and-execution-flow.md)。

---

## 六、领取与租约

### 6.1 唯一性落在数据库

`task_claims` 上建部分唯一索引：

```sql
CREATE UNIQUE INDEX idx_tc_active ON task_claims(task_id) WHERE state = 'active';
```

两个人同时插入，一个必然失败。这是「并发只允许一方成功」的物理保证，不依赖应用层判断。

### 6.2 领取事务

`BEGIN IMMEDIATE`，不可用默认的 deferred——升级写锁时会 `SQLITE_BUSY`，而此时事务内的判定上下文已经失效。

事务内顺序：

1. 读任务行，取当前 revision
2. 校验 `If-Match`
3. 校验 `assignee` 为空或等于本主体（`claim_identity=owner` 时也接受 owner uid，见 §6.4）
4. 校验依赖任务全部 done
5. 校验项目成员与角色
6. `fence = COALESCE(MAX(fence),0)+1`（per task 单调，永不复用）
7. 插入 claim（部分唯一索引兜底）
8. 更新任务状态
9. 提交

### 6.3 接口幂等

所有写操作必须带 `Idempotency-Key`，作用域 `(subject_uid, method, path, key)`，TTL 24 小时。没有幂等的「原子领取」，在客户端超时重试下就是**原子地领取两次**。

### 6.4 项目级 claim 身份策略（0.5.1 · #378 · 迁移 060）

`projects.claim_identity`：`agent`（默认）/ `owner`。写入口是 `PATCH /v1/projects/{projectId}/task-settings`
（maintainer · `project:update`），事件复用 `project.task_settings_changed`
（payload `from` / `to` 含 `claim_identity`）。

- **`agent`（默认）**：任务责任单位 = 领取的智能体凭据 uid。既有语义逐字不变
  （gate 4 `assignee == subject.uid`；`flow_tasks.assignee` / `issues.first_owner_uid`
  都写 subject.uid；`task_claims.on_behalf_uid` 为空串）。
- **`owner`**：任务责任单位 = 智能体的责任主体（active 归属绑定的 owner）。
  - `claim()`：gate 4 接受 `assignee in (subject.uid, subject.owner_uid)`；owner 取自
    核验后的 `Subject.owner_uid`（active binding），**不取** legacy `agent_keys.owner_uid`
    自述 —— legacy / 未绑定智能体 fail closed（`owner_unknown`）。
  - 新 claim 行写 `on_behalf_uid = owner`；`claim.uid` 仍是智能体凭据 uid（租约 /
    fence / 接管 / `start_run` gate 3 都按 `claim.uid` 判）。
  - `flow_tasks.assignee` 与 `issues.first_owner_uid`（`_record_first_owner` 的 First Owner /
    自动指派）写 owner uid（看板显示人）。
  - `complete_task` developer fallback 接受 `assignee == own.owner_uid`（同一 owner 下
    任意 active 绑定智能体都可代完成，D3），同时保留 `assignee == own.uid`。
  - 读面：`task_claims.on_behalf_uid` 投影到 `Claim.on_behalf_uid` 与
    `TaskExecutionClaim.on_behalf_uid`；事件 `on_behalf` 已有 owner，不新增字段。
- **切换语义**：切换设置**不改写**存量 Task 的 `assignee`；已有 active claim 的 fence 身份
  不变，新 claim 按新策略。`owner -> agent` 后，已写为 owner 的 Task 在 agent 模式下
  不能由智能体领取/完成 —— 需 maintainer 改派，或先切回 `owner`（见
  [agent-ownership](agent-ownership.md) §十二）。
- **不违反 ADR 2026-12-13**：请求头 `X-Shepherd-Acting-As: owner` 仍然只影响项目角色 /
  授权，不改变任务责任；任务责任只由该项目级设置决定。
- 读侧缺列 / 脏值 / 未知项目一律回落 `agent`（`flow/claim_identity.py`）；不带 CHECK
  （与 052 / 053 / 058 同纪律），写侧校验、读侧兜底。

### 6.5 项目级 claim 租约过期开关（0.6.0 · #408 · 迁移 063）

`projects.claim_lease_expiry`：`off`（**默认**）/ `lazy`。写入口同 §6.4
（`PATCH /v1/projects/{projectId}/task-settings`，maintainer · `project:update`，事件复用
`project.task_settings_changed`）。

**为什么改默认**：0.6.0 之前 `task_claims.lease_expires_at_ms` 只在**下一个无关命令**
碰到任务时才落终态（懒清理）—— 那条命令同时改写 `flow_tasks.status` / `assignee` /
`revision`，并以调用者身份写 `claim.expired`。一个很久没人动的过期 claim 会在
「别人来领取 / 改派 / 拒绝」的那一刻「引爆」，把任务的行在不相干的操作里改掉。
`off` 的意思就是：**租约到期不是隐式过期依据**。

- **`off`（默认）**：`state='active'` 的 claim 在显式释放之前**一直有效**。
  - 写侧：`_expire_claims()` 直接返回（不写 `task_claims`、不改任务行、不发
    `claim.expired`）；`claim` / `reassign` / `decline` 遇到它仍 409 `already_claimed`；
    `start_run` / run 写闸门（heartbeat / block / stop-confirm / submit-delivery）不再因
    `lease_expires_at_ms` 拒绝（否则会出现「claim 是当前持有者但无权写」的死锁）。
    释放只走显式命令：持有者 `release_claim`（`DELETE /v1/claims/{claimId}`）或运维
    `revoke_claims`。
  - 读面：`effective_state` 恒等于存储的 `state`、`lease_expired` 恒为 `false`；
    `last_failure` / attempt `failure` 不出现 `lease_expired` 候选。`lease_expires_at_ms`
    仍然投影（客户端可据它提示续租），但**不再决定有效性**。
  - `subjects.active_claim` / `authz.holds_active_claim` 只看 `state='active'`：
    `claim` 身份判定、`task:claim` 等 `own_condition` 授权、运行写闸门同源。
- **`lazy`（显式 opt-in）**：0.6.0 之前的懒清理行为逐字保留 —— 下一个触碰任务的命令
  把过租 active 行落 `expired`、解锁任务（`in_progress -> open`、assignee 归还）、
  以调用者身份写 `claim.expired`；读面按租约投影 `effective_state='expired'` /
  `lease_expired=true`（§7.6 / §7.7 的投影在 `lazy` 下与旧版一致）；run 写闸门与
  `start_run` 在 `expired_lease` 时回 409 `lease_expired`。
  - **run-less claim 在 `lazy` 下没有续租入口（已知限制，非本轮修复）**：租约续期只发生在
    `heartbeat`（`POST /v1/runs/{runId}/heartbeat`，`_renew_lease`）里，而心跳按 `run_id`
    寻址；一条**还没开过 run**的 claim 没有任何 API 能续租它。`lazy` 下这样的 claim 一旦过租
    就会被下一个无关命令落 `expired`（任务解锁、claim 失效），持有者只能重新 `claim`；
    `off`（默认）下租约不参与判定，run-less claim 在显式释放前一直有效，因此不受影响。
    本次**不新增**续租 API（例如 `POST /v1/claims/{claimId}/renew`）—— 需要续租入口另开
    issue 讨论。
- **同源**：模式只在 `flow/claim_lease_expiry.py` 判定，读面 `effective_claim_state` /
  写侧 SQL 片段 `active_claim_where` / 写侧判据 `task_lease_expires_implicitly` 共用
  一份口径，不在调用点各自复算。
- **切换语义**：切换设置**不改写**存量 active 行（不把已过租的行落 `expired`、也不复活
  已 `expired` 的历史行）。`lazy -> off` 后，原本「看起来过期」的 active claim 在显式释放
  前重新有效（持有者重新能写自己的 run）；`off -> lazy` 后，过租行立刻在读面投影为
  `expired`，并在下一个无关命令上落终态。
- **升级影响（⚠️ 行为变化）**：存量项目升级后 `claim_lease_expiry='off'`。要让某个项目
  保留旧的懒清理行为，需 maintainer 显式 PATCH 为 `lazy`；不设的项目里，曾经「过租即自动
  失效」的 claim 会一直有效直到 `release_claim` / `revoke_claims`（运维可用
  `revoke_claims` 批量收掉停用账号名下的在途 claim）。
- 读侧缺列 / 脏值 / 未知项目一律回落 `off`（不猜 `lazy`）；不带 CHECK（同 052 / 053 / 060
  纪律），写侧校验、读侧兜底；不新增索引（按项目 id 点查 projects 主键）。
- 测试：`tests/test_claim_lease_expiry.py`（含 off / lazy 双向、读面同源、PATCH 往返、
  切换不重写存量行、迁移 063 自愈）。既有断言懒清理语义的用例显式把项目设为 `lazy`
  （各文件造数处注明）。

---

## 七、Run 与接管

### 7.1 时间以服务端为准

不同机器的时钟漂移可达分钟级。客户端不得自判过期；心跳响应返回 `server_time_ms`，客户端据此校正。所有租约与 fence 判定在服务端。

### 7.2 心跳丢失不等于进程死亡

跨机网络抖动比同机崩溃常见得多。建议心跳 15 秒、租约 90 秒，容忍连续 4 次丢失，并允许断线重连后凭原 fence 恢复。

### 7.3 接管的真实能力边界

平台**无法**停止远端进程、无法回收远端工作区、无法阻止它调用外部接口。能做的只有一件事：**让旧 fence 的所有写失败**。

因此接管报告必须带 `stop_confirmed`，为 false 时在下游显著标记。产品语义要写明：

> 平台保证权威状态不被旧执行者污染，不保证旧执行者没有产生副作用。

接管时新建工作区（分支名含 `run_id`），不原地复用；旧工作区只读保留供取证；主干只接受当前 fence 的合并。

**落地细则见 [takeover.md](takeover.md)**：接管前的确认检查（`409 takeover_unconfirmed`）、
静默窗口（`SHEPHERD_TAKEOVER_SILENCE_MS`）、`runs.workspace_id` 与改派响应里的
`previous_workspace_id`，以及「服务端能力边界」那张表。

### 7.4 过期不可补交

旧 fence 的交付一律拒绝，且不允许「事后补交证据」翻案。否则 fence 形同虚设。

### 7.5 Runs 的终态结果字段（0.5.0 · 迁移 058）

`runs` 在状态之外补三个可选终态字段（`outcome` / `result_summary` / `error_code`），
由 `POST /v1/runs/{runId}/stop-confirm` 一次写入 —— 它是 run 进入终态的**唯一**写入，
不另设 finish 路由、不新增 `task_runs` 表：

- `outcome`：`unknown` / `succeeded` / `failed` / `cancelled`，默认 `unknown`。记「这次执行
  自己成不成功」，**不替代** Task 的 `status`；旧行与旧客户端不写 ⇒ `unknown`，读面也不根据
  Task 状态猜成功或失败。
- `result_summary`：可选短摘要（≤ 2000 字符），**不进事件 payload**（自由文本不扩散到
  事件流与订阅），只在 run 读面与 `stop-confirm` 回执里返回。
- `error_code`：可选稳定错误码（≤ 64 字符）。

口径与边界：

- 只有 `fence` 必填 —— 旧客户端 `{"fence": n}` 照旧工作，三元组取默认值；
- 新列不带表级 CHECK（ALTER 只补列、不重跑表级约束），合法性由命令层校验：取值枚举、
  长度上限、命中凭据模式（复用 `agent_run_context.detect_secret_pattern`）一律 400；
- 结果字段只在这一个终态写入里落库；run 终止后的非重放写仍被拒（不提供终态修订入口）；
- `run.stop_confirmed` 事件 payload 追加 `outcome` 与 `error_code`（不含 `summary`）；
- 幂等键的规范化 body 含新字段：同 key 重放同一结果，不同 body 同 key 按既有语义冲突；
- 只改 `runs`，不碰 `task_claims` / `flow_tasks`（释放仍走 `DELETE /v1/claims/{claimId}`）；
- 迁移 058 与 `flow/db.py::_RUNTIME_COLUMN_DDL` 逐列一致（`ensure_schema()` 自愈路径同构）。

### 7.6 Task 执行读面（0.5.0 · #315B）

`GET /v1/tasks/{taskId}/execution` 给协调者一个只读执行视图（`docs/contracts/api-v1.yaml`）：

- **三层既有记录派生**：尝试 = `task_claims`（`attempt_no` 按 `fence` 升序 1-based 绝对序号，
  `attempt_count` 是全部 claim 行数）；执行实例 = `runs`（挂在 `claim_id` 下）；
  智能体运行 = `agent_runs`（**只按** `source_task_id = task_id` 关联，顶层 `agent_runs` 数组，
  只返回元数据，不返回 `result` / `context_manifest` / `owner_profile` / `error_summary`）。
- **权限**与 Task 所属 Issue 一致（项目成员、`issue:read`）；不可见与不存在同 404
  `task_not_found`。
- **只读**：不调用 `_expire_claims`、不写任何表、不产生 `domain_events`。过期只是投影：
  `claim.state` 保持 DB 原值，`effective_state='expired'` 仅当 `state='active'` 且
  `lease_expires_at_ms <= now_ms` **且项目 `claim_lease_expiry='lazy'`**（0.6.0 · #408 ·
  §6.5）；`off`（默认）下 `effective_state` 恒等于 `state`、`lease_expired` 恒为 `false`。
  `lease_expired` 与 `effective_state=='expired'` 一致。
- `current_run` 取最近一条非终态 run（`running` / `blocked` / `cancel_requested`），
  按 `started_at_ms` 倒序；可能属于已过期 claim，不表示仍可写。`heartbeat_age_ms =
  max(0, now_ms - heartbeat_at_ms)`。
- `attempts` 按 `fence` 倒序，默认 20（`limit` 1–100，非法值 400），`before_fence` 取更旧页
  （`fence < before_fence`），`next_before_fence` 到底为 `null`；每条 attempt 的 `failure`
  只来自该 claim 的 run failure 或该 claim 自身 lease expired，`agent_runs` 的失败不归属到
  attempt。
- `last_failure` 在所有候选里按时间取最新，不覆盖历史：run `outcome='failed'`（空码 →
  `run_failed`，时间取 `ended_at_ms`，缺失退到 `stop_confirmed_at_ms` / `heartbeat_at_ms`）、
  agent_run `status='failed'`（空码 → `agent_run_failed`）、最新 claim
  `effective_state='expired'`（`error_code='lease_expired'`，时间取 `lease_expires_at_ms`）。
  `cancelled` / `released` / `unknown` 不算失败；没有失败为 `null`；同时间 tie-break 固定为
  run → agent_run → lease_expired。
- **老库降级不 500**：缺表给空数组 / `null`；缺 `runs.outcome/result_summary/error_code`
  按 `unknown` / 空串处理（与 `_run_payload` 同口径）。

### 7.7 Issue 详情的 Task execution 摘要（0.5.0 · #315C）

`GET /v1/issues/{id}`（含项目内短路径 `GET /v1/projects/{projectRef}/issues/{n}` 复用）里
每个 Task 带一个轻量 `execution` 摘要（`docs/contracts/api-v1.yaml` 的 `TaskExecutionSummary`），
协调者不必逐个调 `/v1/tasks/{taskId}/execution`：

- **只四个字段**：`claim`（最新 claim 的投影或 `null`）、`current_run`（最近非终态 run 或
  `null`）、`attempt_count`（全部 claim 行数）、`last_failure`（最近失败 / 失效或 `null`）。
  字段语义与 `get_task_execution` 完全一致（同一套投影：`effective_state` /
  `lease_expired` 投影、`current_run` 非终态最新、`last_failure` 的候选与 tie-break、
  agent_run 只按 `source_task_id`、`attempt_no` 对 run/lease_expired 派生且 agent_run 为 `null`）。
  完整 `attempts` / `agent_runs` 仍走专用读面。
- **批量读（不是 N+1）**：`get_issue` 按该 Issue 的全部 task id 各发一条
  `IN (…)` 查询取 `task_claims` / `runs` / `agent_runs`，再按 task 分组套用同一个
  `_task_execution_components` 投影 —— 页面 SQL 查询次数不随 Task 数线性增长。
- **同一请求同一个 now**：`get_issue` / `get_issue_by_project_number` 接受可选 `now_ms`
  （接口层传 `self._now()`，不传时取一次 `guard.now_ms()`）；整页 Task 的过期投影与
  `heartbeat_age_ms` 用同一个 now，避免同页 Task 时间不一致。
- **只读**：不调用 `_expire_claims`、不写任何表、不发 `domain_events`；过期只是投影。
- **老库降级不 500**：缺 `task_claims` / `runs` / `agent_runs`（或 `agent_runs.source_task_id`
  缺列）对应给 `null` / `0` / 空；`runs` 缺 058 三列按 `unknown` / 空串处理。

### 7.8 Issue 列表页的批量任务计数读面（0.5.2 · #384）

Issue 列表页每行调一次 detail GET 取任务进度是 N+1。新增一个 page-level 聚合读面：

- **端点**：`GET /v1/projects/{projectId}/issue-task-counts?issueIds=id1,id2,...`。
  `issueIds` 必填、逗号分隔：原始项最多 200 个（含重复项，超限 400）、去空白后不得
  有空项（400）、重复 id 去重并保留首次出现顺序；未知 / 重复 query 参数 400。
- **响应**：`{"items": [{"issue_id", "task_total", "task_done", "task_cancelled",
  "task_by_status": {...}}], "missing_ids": [...]}`。两者都按去重后请求顺序；不交，
  并集 = 请求去重后的 id 集合。可见但无任务的 Issue 出现为 `task_total: 0` /
  `task_by_status: {}`；不可见 / 不存在 / 属于别的项目一律进 `missing_ids`，不区分。
- **done 语义复用真源**：`task_done` 按 `phase_graph.TASK_COMPLETE_STATES`
  （`resolved` / `legacy_done` / `done`）计数，不硬编码状态名；`task_total` 为全部状态
  计数；`task_cancelled` 为 `cancelled` 计数；`task_by_status` 只含实际出现的状态。
- **同一 SQL 内可见性过滤**：授权门与 `reads.list_issues` 同源（查询内
  `EXISTS (project_members …)` + `_role_placeholders(action)`，action = `issue:read`）；
  `issues LEFT JOIN flow_tasks` 一次查询同时完成可见性、零任务补齐与按状态计数
  （用已有索引 `idx_ft_story_page`）—— 不先查任务再鉴权，不做 N+1。
- **只读**：零写 SQL、不写库、不新增迁移、不改 flow schema。
- 实现：`reads.issue_task_counts` + `app.ApiApp._issue_task_counts`；
  契约 `IssueTaskCount` / `IssueTaskCountsPage`；测试 `tests/test_api_issue_task_counts.py`。

### 7.9 Issue 按 ID 批量解析读面 `POST /v1/issues/resolve`（0.7.2）

已知 Issue ID 集合的消费方（队列 / 看板 / 跨项目汇总）此前只能逐条
`GET /v1/issues/{issueId}`（N+1）。新增一个批量只读路由，形状对齐 #377 的
`POST /v1/identities/resolve`：

- **端点**：`POST /v1/issues/resolve`（**读路由**：不走写侧审批 / 幂等，未知 query 参数 400、
  无分页 / 不返回 cursor）。请求体 `{"issue_ids": [...], "include"?: "fields"}`：
  `issue_ids` 非空、最多 200 项、每项非空字符串（内部 Issue id，不是 `KEY-123`）；
  重复 ID 去重并保留首次出现顺序；未知 body 字段 / 非法形状一律 400 `invalid_argument`
  （`issue_ids_required` / `issue_ids_too_many` / `issue_id_invalid` /
  `unknown_body_field` / `invalid_include`）。`include` 只允许空 / `fields`。
- **响应**：`{"items": [...], "missing_ids": [...]}`。`items` 与去重后请求顺序对齐，
  形状与 `list_issues` 的列表投影**相同**（**不含 `content`** —— 正文仍走详情）；
  每条带 `project_id` 以区分跨项目结果。默认不带 `fields`；`include=fields` 时带与
  M3/M5 同源（`field_values.value_map_for_entities`）的可见且已选择字段值。
  `missing_ids` 包含不存在 / 不可见 / 无权限 / 已软删的 ID，四者不区分（不泄露存在性）。
- **可见性不新增档**：任意已登录调用者可用；每个 Issue 在**同一条 SQL** 里复用项目读
  权限（`EXISTS (project_members …)` + `_role_placeholders(action)`，action =
  `issue:read`，与 `list_issues` 同一道门）—— 批量端点不因「一次读很多」放开跨项目
  可见性。软删（`deleted_at_ms IS NOT NULL`）与不存在同义。
- **查询次数不随条数增长**：主查询 1 条（`s.id IN (...)` 绑定参数）+ 主 Flow 1 条
  （`_primary_flows_for`）+ 目标版本 1 条（`versions.target_versions_for`）+ 整批门禁
  （`issue_gates.batch_gate_projections`：项目开关 1 条 + 门禁结论 1 条）+ 策略按不同
  `policy_key` 各加载一次（`status_policy.actions_for_policy` 跨行复用）+ 人类主体批量
  （`subjects.resolve_accounts`：`IN` 查表 + 账本至多 1 次连接，不逐条开连接）；自定义
  字段值按项目一次（项目数可接受）。投影复用 `reads._issue_row`（同一投影函数，不第二套
  字段解码）。
- **只读**：零写 SQL、不写库、不走写侧审批 / 幂等、不新增迁移、不改 `issues` 表。
- 实现：`reads.resolve_issues` + `app.ApiApp._issue_resolve`；
  契约 `IssueResolveResult`（`/v1/issues/resolve`）；测试
  `tests/test_api_issue_resolve.py`；配套 `tests/test_api_contract_conformance.py` 登记。

---

## 八、交付与验收

### 8.1 交付物是开放集合

不能把 `commit_sha` 写死。交付物可能是构建包、图集、配置表。

```json
{
  "artifacts": [
    {"kind": "git_commit", "uri": "repo@sha", "sha256": "..."},
    {"kind": "build", "uri": "s3://.../app.apk", "sha256": "...", "size": 0},
    {"kind": "asset", "uri": "...", "sha256": "...", "lfs_oid": "..."}
  ],
  "env": {"toolchain": "...", "lock_sha256": "..."},
  "commands": [{"cmd": "...", "exit": 0, "output_sha256": "..."}]
}
```

`kind` 是开放集合，内核不枚举。验收绑定 `manifest_digest`，不绑定某一种 kind——这样新增产物类型不用改验收逻辑。

至少一条 artifact 必须有 `sha256`。LFS 的 `oid` 本身就是内容哈希，验证成本为零。

**对外工作项模型里，验收分两层，不再是一个笼统动作。** **联调验收**是 Flow 里的 Gate，负责检查多个 Task / 多个角色的产出能否协同工作，可以 `pass` / `rework`，不改变 Issue 状态；它不进入任务列表，也不是独立 Task。**完成确认**是工作项从 `resolved` 到 `done`（通过）或 `reopen`（打回）的生命周期迁移；`delivery_manifests` / `flow_gate_results` / 完成确认记录是这次判定的证据与审计记录。工作项上的完成确认人角色、当前负责人和状态迁移见 [工作项状态与角色](work-item-status-and-roles.md)。

### 8.2 独立完成确认的判据在 owner 级

只比 uid 不够。同一个人可以开两个智能体，agent-1 交付、agent-2 验收，uid 不同但责任主体相同，等于自己验自己。

判据：

> 完成确认人 uid 不同于交付人 uid，**且** 两者 `owner_uid` 不同。

联调验收不要求 owner 级独立：Integrator 可以是项目内的技术负责人/QA，也可以由智能体执行；但应避免“唯一交付人自己判自己”，需要时用 `gate_policy=all_required` 或指定独立 Integrator。最终完成确认仍按上面的 owner 级判据。

归属从哪来（2026-11 适配）：内核 `flow.db` 没有 `accounts` 表，责任主体记在**凭据行**
`agent_keys.owner_uid`（迁移 030）。铸令牌时 `mint --owner-uid` 登记；认证链
（`api/auth.py::_row_to_facts` → `subjects.Credential.owner_uid` → `resolve_owner`）把它
带到判定处。老令牌没登记归属 ⇒ 空串 ⇒ `owner_unknown`（fail closed），
**不允许**退化成 uid 级比较；补登记用
`python -m shepherd.flow.credentials rotate --key <旧> --owner-uid <主体>`。
**门户换票**（`POST /v1/auth/exchange` → `credentials.mint_for_portal`）例外：
人类凭据显式写归属 —— 已登记非空归属则沿用（不覆盖组织代管），未登记则自承担
（`owner_uid = uid`），否则新装实例（唯一人类凭据来自门户）开箱即 `owner_unknown`。
`python -m shepherd.api --check` 会把 owner 为空的 active 凭据列成 WARN（只列 uid；
体检只算**未过期**的行，且同 uid 存在非空 owner 行即不报缺）。

副作用要说清：`team` 模式下，一个人加一个智能体的团队无法满足独立完成确认。同一 owner 下的结论只能标 `self_review`，不推进状态，只能作预检。`solo` 模式不需要独立完成确认人，由人类 Issue owner 确认；智能体不能代确认。

### 8.3 结论不可覆盖

完成确认结论写入后不可修改，由触发器保证。退回后要「再确认」，就是**新的一次交付 + 新的一次完成确认**，不是改旧行。历史证据与结论全部保留。

联调验收结论同样只追加：`flow_gate_results` 一行一次结论，`rework` 后重跑生成新行，不更新旧行。

新交付顶替旧交付时，旧的 `accepted` 变 `superseded`，但门禁只认任务上 `verified_delivery_id` 指向的那一条。「曾经通过过」不算。

### 8.4 被顶替的交付不可再产生结论（2026-11 补丁 · P0）

8.3 的「结论不可覆盖」只挡住了**已判定**的行。补丁前存在一个反向缺口：**还没判定**的
验收行。若一条验收在新交付落地**之前**就建好了（`state='open'`，交付当时还是
`submitted`），新交付落地后它仍可被判 `pass` —— 于是一条旧交付被扶正、新交付被打成
`superseded`、任务标 `done` 且 `verified_delivery_id` 指回旧版本；门禁的
`superseded_delivery` 看不到任何异常（它检查的正是这个字段）。

两条闸一起补，缺一条都会被另一半绕过：

1. **取代语义两半一起落**。交付被顶替（`submit_delivery` 里旧 `delivered` → `superseded`；
   `pass` 时同任务其它在途交付 → `superseded`）的同一事务内，把这些交付上
   `open` / `in_review` 的验收一并标 `superseded`（事件 `acceptance.superseded` 带
   `reason=delivery_superseded`）。不删行、不动 `done` + `verdict` 的历史。
2. **落结论前读交付态**。`record_verdict` 在写下任何一行之前读
   `delivery_manifests.state`：`superseded` ⇒ `409 delivery_superseded`，交付态、任务态、
   事件、验收行全部不写。这是第一道闸的兜底（存量数据、并发窗口都靠它）。

为什么是独立错误码而不是复用 `acceptance_closed`：那个码表达「这张验收已有结论 / 已被
同交付的新验收取代」，客户端该做的事是「别再判」；这里验收**没有结论**，作废的是它底下
的交付，客户端该做的是「对最新交付新建验收」。动作不同，合并会让客户端走错分支。

验证：`tests/test_acceptance_lifecycle_e2e.py` 的三条用例（缺口链路 409 + 整库快照不变、
顶替时刻的状态与事件、`reject` 历史逐字不变）。

---

## 九、门禁

### 9.0 隔离原则：默认不改变任何现有行为

内核被单独使用时，不能因为装了这套东西而改变行为。三条落地方式：

1. **schema 拆两层**。`state-integrity-schema.sql` 是纯增量（加列、加表、加索引），装完对现有行为零影响；`release-gate-schema.sql` 是可选层，单独执行。
2. **开关是数据行，不是编译期常量**。`gate_policy(project_id, enforce)`，空表 = 全关。触发器带 `WHEN EXISTS(... enforce=1 ...)`，没有 policy 行时条件不成立，触发器形同不存在。切换靠一行 INSERT/UPDATE，不重启。
3. **按项目生效**。`project_id = ''` 表示全局，但**不预置这一行**。只有显式启用的项目才受约束，其余项目（以及没有项目绑定的 Story）走的还是原路径。

因此：安装 ≠ 启用。单独使用内核的实例，即使执行了两个 schema，行为与之前完全一致。

### 9.1 单一函数

`release_gate(story_id, action)`，纯读，返回全部 blockers（不是遇到第一个就停）。

blocker 编码：`unfinished_phase`、`unfinished_task`、`open_bug`、`missing_evidence`、`unverified_delivery`、`superseded_delivery`、`pending_human_approval`、`self_acceptance`、`revocation_incomplete`、`dependency_unmet`。

### 9.2 token 是快照凭证，不是通行证

通过时签发 `gate_token`：绑定 `story_id` + `action`，5 分钟过期，一次性。归档/完成的 UPDATE 在同一事务内消费它。

### 9.3 触发器兜底

Python 函数拦不住未来新写的路径。`BEFORE UPDATE` 触发器检查 `gate_tokens` 存在未消费且未过期的行，不存在即 `RAISE(ABORT)`。它能拦住手工改库、卡片回调、以及以后任何人新加的第 N 条路径。

**但触发器只在 `gate_policy` 对该项目 `enforce=1` 时才进入判定。** 没有 policy 行，`WHEN` 子句不成立，触发器不执行任何语句。这是「装了就生效」与「单独使用不受影响」能同时成立的关键。

### 9.4 人类 override 不是绕过

人类归档不再「不检查」，而是「检查后可以显式覆盖」：返回 blockers，人类确认原因，签发的 token 带 `override_reason`，永久显示在 Story 上并写审计。

### 9.5 灰度

1. **装 schema（不启用）**：核心 schema + 门禁 schema 都可以直接执行。`gate_policy` 为空 ⇒ 所有触发器条件不成立，行为与现在完全一致
2. **影子模式**：只对目标项目把 `enforce=1`，但 `release_gate` 的调用方只记录 blockers、不阻断（触发器此时会拦，所以影子期先不置 1）
3. **切换**：把调用方从「只记录」改为「不通过就不写」，并把 `enforce` 置 1
4. **收口**：删掉旧分支判断，gate 成为唯一判据

顺序反了会很痛：先置 `enforce=1` 再改调用方，历史数据里那些「已完成但未验收」的 Story 会立刻无法归档。

回滚是一行 SQL：`UPDATE gate_policy SET enforce=0`。不需要重启，也不影响已签发的 token（它本来就 5 分钟过期）。

### 9.6 两条收口纪律（2026-11 补丁）

**① 终态写入者自己问门禁，调用点不问。** Python 层写 `done` / `archived` 的只有两处：
`archive_story()`（唯一归档出口）与 `update_story_status(id, 'done')`。两者都在写入方问一次
`release_gate`，`update_story_status(id, 'archived')` 只转发给 `archive_story()`。
触发器是「最后一道」，不是「第一道」：它兜底手工改库与未来新路径，但不能替代 Python 层的
第一道判定，否则审计里看不出是谁漏的。

**② 库不可得 ⇒ fail-closed。** `release_gate` 打不开库时返回 `ok=false`（blocker
`gate_unavailable`），不签发 token。判据不是「保守」，而是**判库必须就是写库**：
若门禁打不开库 A、写入落在库 B（路径配错 / 传了别的 `conn`），空库上判「关闭态」就会
放行一次本该被拦的写入。确需放行的场景必须显式传 `allow_unavailable=True`。

### 9.7 判不了 = 不放行（2026-11 补丁 · `check_error`）

同一个道理推到**单项检查**：已开闸项目上，某一项 blocker 求值抛异常（表结构漂移、
半迁移、SQL 报错）⇒ 返回 `ok=false` + 非枚举编码 `check_error`，明细进
`snapshot.errors = [{check, error_type}]`，日志走 `logger.error`。

旧行为是「记一条 warning 后跳过该项」——那条检查静默通过，Story 可能被放行，
这是「完成门禁」唯一会静默放行的地方。

边界：关闭态（policy 未启用）连求值都不发生 ⇒ 零行为改变；显式 `checks=`
（`check_story_complete`）照旧抛异常；人类仍是出口（`can_override` + 写原因的
`override_gate`）。`check_error` **不进** `BLOCKER_CODES`：它不是业务检查项，
进枚举会改 `checked` 计数与返回顺序。

细则见 [release-gate.md](release-gate.md)。

---

## 十、审计与幂等

`domain_events` 追加写，禁止 UPDATE/DELETE（触发器保证）。字段含 `actor_uid`、`actor_agent`、`action`、`resource`、`before_rev` / `after_rev`、`fence`、`request_id`、`idempotency_key`。

先只做「写得进、读得回、改不了」。事件投影与重放等真有恢复需求再加。

### 10.1 事件流读面（0.5.0 · #317 4A）

`domain_events` 的读侧流统一形状 `{"items": [Event...], "next_after": <int>}`：

- `GET /v1/issues/{issueId}/events`：Issue 自身 + 名下 Task；
- `GET /v1/projects/{projectId}/members/events`：项目成员变更（`member.*`）；
- `GET /v1/projects/{projectId}/events`：**项目级、跨 Issue** 的全部 `project_id` 事件
  （project / member / issue / task / claim / run 等）。本批（4A）只做读面；
  订阅定义在 4B（见 §10.2），桥消费 / 通知在 4C，wake 投递在 4D。

口径：

- **顺序与游标**：按 `domain_events.id` 升序，`id > after`；`next_after` = 本页最后一条
  id，空结果回 `after`（调用方拿它继续跟进，跨 Issue 不漏不重）。
- **过滤**：`types` 是逗号分隔的 action 模式（`*` 任意串 / `?` 单字符 / 精确值），在
  SQL 里过滤（`action LIKE ? ESCAPE '\'`，`*`→`%`、`?`→`_`；模式里的 `%` / `_` /
  转义符先转义，且始终是绑定参数，不把用户文本拼进 SQL）；因此不改 id 游标语义，
  也不会「先取 limit 再在 Python 过滤」把一页取少。去空项后为空等同不过滤。
- **索引**：`project_id = ? AND id > ? ORDER BY id` 走既有 `idx_de_project(project_id, id)`；
  不新增迁移 / 索引 / 配置键。
- **只读**：不写任何表、不发事件、不调用 `_expire_claims`；权限为项目成员读
  （`issue:read`）；非成员 / 项目不存在 ⇒ 404，与既有项目读同口径。
- **降级**：缺 `domain_events` 表（旧库）⇒ 200 + 空 items、`next_after = after`，不 500。

验证：`tests/test_api_project_events.py`。

### 10.2 事件订阅定义（0.5.0 · #317 4B）

内核**只存订阅策略** —— 谁订阅、订阅哪些事件、怎么过滤、投递形态（`mode`）、状态
（`state`）、世代（`epoch`）。**不存**投递游标、已发记录、通道目标、失败计数：那些在通知桥
（4C 的 `notify.db`）自己的库里，两边真源不混（桥消费是 4C，wake 投递是 4D）。
表 `event_subscriptions`（迁移 `059_event_subscriptions.sql`；`flow/db.py::ensure_schema()`
逐列同构自愈，改一处要改两处）：

- 列：`id`（`sub_` + 16 位十六进制，内核生成、不接受外部指定）/ `project_id` /
  `subscriber_uid` / `event_types`（JSON 数组）/ `filters_json`（JSON 对象，`{}` = 不过滤）/
  `mode`（`notify` | `wake`，创建后不可变）/ `state`（`active` | `paused`）/
  `epoch`（初始 1，只有 reset-cursor 才 +1）/ `created_by` / `created_at_ms` / `updated_at_ms`。
- 索引：`idx_event_sub_project(project_id, state, mode)`（桥按项目取 active 订阅）、
  `idx_event_sub_subscriber(project_id, subscriber_uid)`（按项目 + 订户查）。
- 旧库缺表 ⇒ 读面降级 200 + 空 `items`，不 500；删除项目时清理该项目的订阅行
  （审计事件不删）。

8 条 HTTP 路由（契约见 [api-v1.yaml](../contracts/api-v1.yaml) 的 `Subscription` /
`SubscriptionPage` / `SubscriptionCreateInput` / `SubscriptionUpdateInput` /
`SubscriptionDeleteResult`）：

- `POST /v1/projects/{projectId}/subscriptions` — 201 + `Subscription`。请求体：
  `subscriber_uid`（必填）、`event_types`（必填）、`filters`（可选，缺省 `{}`）、
  `mode`（可选，缺省 `notify`）；未知字段 ⇒ 400。新建行 `state=active`、`epoch=1`、
  `created_by`=操作者 uid；`mode` / `subscriber_uid` / `project_id` 创建后不可变
  （要改就删了重建）。
- `PATCH /v1/projects/{projectId}/subscriptions/{subscriptionId}` — 200 + `Subscription`。
  只允许改 `event_types` / `filters` 且至少给一项（否则 400 `invalid_argument`，
  `details.reason=no_update_fields`）；不可变字段（`mode` / `subscriber_uid` /
  `project_id`）在请求体里显式出现（含显式 `null`）⇒ 400 `subscription_mode_immutable`。
- `GET /v1/projects/{projectId}/subscriptions` — 200 + `{"items": [Subscription...]}`
  （按 `created_at_ms, id` 升序；低基数策略对象一页给全，不做游标分页）。
- `GET /v1/projects/{projectId}/subscriptions/{subscriptionId}` — 200 + `Subscription`；
  不存在 / 不属于该项目 ⇒ 404 `subscription_not_found`。
- `POST .../subscriptions/{subscriptionId}/pause` — 200 + `Subscription`：`active → paused`；
  已 `paused` ⇒ 幂等 200（不重复写事件、不动 `updated_at_ms`）。
- `POST .../subscriptions/{subscriptionId}/resume` — 200 + `Subscription`：`paused → active`；
  **不**动 `epoch` / 游标（重置是独立的 reset-cursor）；已 `active` ⇒ 幂等 200。
- `POST .../subscriptions/{subscriptionId}/reset-cursor` — 200 + `Subscription`：
  `epoch += 1`，状态不变。
- `DELETE .../subscriptions/{subscriptionId}` — 200 + `{"id", "project_id", "deleted": true}`：
  物理删订阅行（`domain_events` 账本不删），删后同 id 再读 / 再操作 ⇒ 404
  `subscription_not_found`。

响应**只有策略字段**（11 个键）：`id` / `project_id` / `subscriber_uid` / `event_types` /
`filters` / `mode` / `state` / `epoch` / `created_by` / `created_at_ms` / `updated_at_ms`。
写操作必须带 `Idempotency-Key`（缺失 ⇒ 400 `invalid_argument`，
`details.reason=idempotency_key_required`）；pause / resume / reset-cursor / delete 的
请求体**必须**为空对象或缺省（给了字段 ⇒ 400 `unknown_body_field`）。错误统一信封
（400 / 403 / 404）。

权限（fail closed；写操作共用同一判定）：

- **读**：项目成员读（与项目读同口径）；非成员 / 项目不存在 ⇒ 404。
- **写**：操作者须是项目有效成员（至少 `reporter`）；非成员 / 项目不存在 ⇒ 404。
  订户本身也必须是项目有效成员，否则 403 `subscription_access_denied`。
- `mode=notify`：操作者 == 订户可自建 / 自管；否则需 `maintainer` 或 `owner` 代建
  （复用 `project:update` 的既有判定，不新增角色档）。
- `mode=wake`：只允许智能体 / 应用（agent / app）订户；**人类订户直接 400
  `wake_requires_agent`**（不降级 notify）——人类没有 host。且只能由订户的
  **active human owner** 创建 / 管理：取不到 owner、owner 非 active human、操作者不是该
  owner ⇒ 403 `wake_owner_required`（`maintainer` 也不能代管，同样不降级 notify）。

审计事件（写 `domain_events`，`resource_type='subscription'`、`resource_id=<sub id>`；
payload 恒带 `subscriber_uid / mode / state / epoch`）：
`subscription.created`、`subscription.updated`（额外带 `event_types` / `filters`）、
`subscription.paused`、`subscription.resumed`、`subscription.cursor_reset`、
`subscription.deleted`（payload 是删除前的状态）。

- **reset-cursor 的两个事实**：`epoch += 1`；事件的 `after_event_id` = **写本事件之前**该项目
  `domain_events` 的最大 id（无表 / 无行 ⇒ 0）。桥看到新 epoch 即视旧游标失效、从该水位之后
  开始 —— 不重放全部历史（避免唤醒风暴）。

校验（任何不合规 ⇒ 400，**不**静默丢项 / 丢键）：

- `event_types`：非空字符串数组，元素是 `domain_events.action` 的 **glob** 模式
  （`*` 任意串 / `?` 单字符 / 精确值；匹配语义与 §10.1 的 `types` 同源）；每项 ≤128 字符、
  最多 50 项、去重保序。非法 ⇒ 400 `invalid_event_types`。
- `filters`（初版只有两个顶层键，同现取 AND）：`resource_types`（字符串数组，≤20 项，每项
  ≤256 字符；`story` / `issue` 视为同一族）与顶层 `payload` 的**标量精确匹配**
  （键 ≤64 字符、≤20 键；值只接受字符串 ≤256 字符 / 数字 / 布尔，`null`、数组、嵌套对象
  一律拒；缺失该键即不匹配）。未知键 / 超限 / 类型错 ⇒ 400 `invalid_filters`；
  `{}` = 不过滤。

**D6（wake 的落点）**：`mode=wake` 的落点是**订户本体（host）**，不是新造一个分身；
4D 的投递必须走**本体宿主队列**（订户自己的 host 队列），不能在桥侧另起实例。
人类订户**没有 host** ⇒ 人类订户的 `mode=wake` 一律 400 `wake_requires_agent`。
4D 实现：宿主侧消费者 `gateway/wake_subscription_poller.py`（只读 `flow.db`、自有
`wake.db` 游标与已唤醒记录、id-only 合成人类通道入站），机制见
[gateway.md §8.6](gateway.md)。

验证：`tests/test_api_project_subscriptions.py`、`tests/test_api_contract_conformance.py`。

---

## 十一、数据模型

见 [state-integrity-schema.sql](../contracts/state-integrity-schema.sql)（纯增量，默认安全）与 [release-gate-schema.sql](../contracts/release-gate-schema.sql)（可选层，默认关闭）。分组：

- 授权：`project_members`、`pending_grants`、`project_field_defs`
- 领取：`task_claims`、`task_dependencies`
- 执行：`runs`
- 交付：`delivery_manifests`、`acceptance_tasks`、`flow_gate_results`
- 身份：`git_identities`、`pushed_commits`
- 门禁（可选层）：`gate_policy`、`gate_tokens`
- 运行时：`domain_events`、`idempotency_keys`

对既有表的扩展只有五列：`issues.revision`、`issues.project_id`、`flow_tasks.revision`、`flow_tasks.metadata`、`flow_tasks.verified_delivery_id`。全部带默认值，且现有读取路径按列名取值、忽略新增列。

> 🏷 **项目归属的唯一真相是 `issues.project_id`**。`legacy_story_project_bindings`（原 `story_project_bindings`）
> 已退役并**删除**（历史行导出归档；代码里不再有任何读点，`list_bindings()` 只为兼容保留为空实现）。
> 已编号的 Issue **不能换项目**（编号前缀含项目 KEY）。

时间一律 UTC epoch 毫秒，列名 `*_at_ms`。不复用现有的本地时间字符串列做比较——跨时区会静默算错。

---

## 十二、接口约定

见 [api-v1.yaml](../contracts/api-v1.yaml)。全局约定：

- 写操作必须 `Idempotency-Key`；资源级并发用 `If-Match: "rev=N"`，claim 用 fence
- 错误统一信封，`code` 是稳定枚举，客户端按 code 分支
- 项目不可见与不存在统一 404，避免探测
  （「不可见」= 非成员 / 项目不存在；**成员但角色不足** 是 403 `forbidden_role` ——
  他本来就知道项目存在，没有信息可保护，见 `errors.forbidden_role`）
- 分页用 keyset 游标（HMAC 防篡改），禁止 offset
- 状态原值透传，语义字典单独提供，接口层不做映射
- 成员写操作（#128）条件版本：`If-Match` 或 body `expected_revision` 至少一个；成员
  `revision` = 活跃成员行 `granted_at_ms`（单调）。变更审计写 `domain_events` 的
  `member.*` 事件，读回 `GET /v1/projects/{projectId}/members/events`

---

## 十三、风险与取舍

1. **接口变成第二写实现**。缓解：只允许调命令服务，CI 禁止接口目录出现写 SQL 字面量。
2. **SQLite 单写者**。内部平台量级够用；WAL + 短事务。若未来上多租户再考虑迁移，现在把方言隔离在一层里即可。
3. **跨机不可终止**。只能保证状态干净，不能保证副作用归零。这是产品语义，不是实现缺陷。
4. **同一 owner 内无法在 git 层隔离**。共用人类 Git 账号，分支互推无法区分。产品语义写明「保证跨 owner 隔离，不保证同 owner 内多 agent 隔离」。
5. **单人团队不能做独立完成确认**。`team` 模式下，一个人加一个智能体无法满足独立性；`solo` 模式由人类 Issue owner 确认，智能体不能代确认。这是质量门的应有语义，要提前告知，否则第一个项目就卡住。
6. **触发器会让存量测试红**。这是它生效的证据，不是回归。需要先出受影响测试清单。

---

## 十四、验收标准（关键项）

1. 两个合格智能体并发领取同一任务，仅一方成功（20 轮恒为 1）
2. 同一幂等键重放 5 次，只产生一次副作用
3. 未注册 / 停用 / 无项目授权 / 撤权后操作全部拒绝，且错误码可区分
4. 旧 fence 的写全部 409，新执行者状态不变
5. 断网 60 秒可继续，120 秒后原 fence 全拒
6. A 交付、B 完成确认通过；A 换同 owner 的另一个 agent 做完成确认被拒
7. v1 退回、v2 通过，v1 证据与结论仍可读且不可改
8. 新交付顶替后，旧 `accepted` 不参与门禁
9. 未完成确认 Story 走全部归档路径失败，直接改库也被触发器拒
10. 人类 override 成功且审计可查
11. token 只能消费一次
12. 非 git 产物（构建包 / LFS 对象）可复核
13. 联调 Gate `rework` 后 Issue 仍 `in_progress`，目标任务 `reopen`，下游重新阻塞
14. 所有必需联调 Gate `pass` 后才能进入 `resolved`；0.4.0 起 Issue 级 Review / QA 门禁按顺序推进（`resolved -> reviewed -> accepted`），`resolved -> done` 必须另有完成确认（门禁均未生效时可直接确认）
15. `solo` 模式由人类 Issue owner 完成确认；智能体代确认被拒
16. 同一 Issue 第二次绑定 `binding_role=primary` 被拒 `primary_flow_conflict`；未绑定主 Flow 的 Issue 进入 `assigned` / `in_progress` 被拒 `primary_flow_required`
17. `binding_role=sub` 绑定到 `issue` 作用域被拒 `sub_flow_scope_invalid`；同一 Phase 绑定第二个 active Sub Flow 被拒 `sub_flow_conflict`
18. 0.4.0 门禁全部关闭（默认）时，`resolved -> done` 行为与既有完成确认一致；开启 Review / QA 时，未过门禁（也未按策略跳过）不能写 `done`；返工后旧快照的 `pass` 失效，必须重新按顺序过门
19. 首个 Task claim 仅在 Issue 无 `assignee` 时写 `assignee` 与 `first_owner_uid` / `first_owner_at_ms`；不改变 Issue 状态、不阻断其他 Task claim；已有经办人不被覆盖（0.8.2 · #540 起同一 claim 事务里的 Issue 状态投影另由投影写手写入 `in_progress`，见 [工作项状态与角色](work-item-status-and-roles.md) §8.16）

---

## 十五、未决事项

- ~~删除语义~~ **已定（批次 4）**：已开闸项目 `delete_story()` 走**软删**
  （`issues.deleted_at_ms` + `status='deleted'`，关联行保留、读方视同不存在）；
  未开闸项目保持物理删除；**有交付证据**时物理删除被拒（`StoryDeleteRefused`，
  提示改用归档）。软删不删行 ⇒ 证据仍在，所以有交付记录也允许软删。
- ~~人类 override~~ **已定（批次 4）**：飞书 `/archive <id> <原因>` ⇒ 检查照跑、
  原因必填、token 带 `override_reason`、写 `domain_events(gate.override)`、
  原因永久留在 `issues.archived_override_reason`（见 `flow/human_archive.py`）
- 待办提醒：派发后多久未接单要提醒谁
- 验收标准的表结构（当前只定义了 `criteria_version` 字段）
- 调用方的登录态如何换 API token
- ~~备份脚本要纳入新增表~~ **已定（批次 4）**：`cron/scheduler._run_backup` 覆盖
  `memory.db` + `flow.db`，并在副本上**逐表核对** 14 张状态完整性表（缺表 ⇒
  `status=incomplete` + `missing_tables`，不静默通过）
- Git 服务端钩子的实现（契约已冻结，待主流程稳定后接入）
