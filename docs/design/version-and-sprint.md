# 版本与 Sprint

> 面向读者：内核贡献者、API 实现者、项目管理界面开发者
> 前置阅读：[术语表](glossary.md)、[工作项状态与角色](work-item-status-and-roles.md)、[流程引擎](flow-engine.md)

版本回答「这个东西计划随哪个版本交付」。本文的 **Version 第一版已经落地**；**Sprint 第一版已于 0.7.2 落地**（§八：迁移 070、八条路由、`sprint_mode` 项目开关与五条自动化事件）。

---

## 一、定位

### 1.1 为什么不是 Issue 字段

只给 `issues` 加一个 `version` 单值列会遇到三个问题：

- 一个 Issue 可能同时 target / fixes / affects 多个版本，单列表达不了。
- 换目标版本需要保留历史；单列会被覆盖，无法回答「它曾经计划在哪个版本」。
- 版本有状态、计划时间和发布事实，是一个有生命周期的实体，不是 Issue 上的一个字符串。

因此使用独立实体 `project_versions` 和关联表 `issue_versions`。Issue 上的当前目标版本只是关联表的投影。

### 1.2 项目级，不是全局

版本归属项目：`project_versions.project_id` 必填。

- 同一项目内版本名唯一；不同项目可以同名。
- Issue 只能关联**同项目**的版本。
- 版本列表、进度、未分配桶都按项目统计。

### 1.3 与任务的关系

Task 通过所属 Issue 继承目标版本，不重复存字段。第一版不在 Task 上增加 `version_id` 覆盖。

---

## 二、实体

### 2.1 `project_versions`

项目版本：

- `version_id`：主键，形如 `ver-xxxxxxxx`。
- `project_id`：所属项目。
- `name`：展示名，项目内唯一。
- `semantic_version`：可空，仅用于展示和排序，不强制校验格式。
- `state`：`planned` / `current` / `archived`。
- `starts_at_ms`、`ends_at_ms`：**计划**开始 / 结束时间，可空。
- `released_at_ms`：正式发布事实，可空；**不是状态**。只能由 `POST .../release` 写入（PATCH 不接受该字段）。
- `released_by`：通过 release 动作发布的主体 uid；空串 = 尚未通过 release 发布。
- `release_forced_by`、`release_reason`：强制发布（`force=true` 且给了 `reason`）时的操作者与原因；空串 = 未强制。
- `release_snapshot_json`：发布时目标 Issue 的快照（issues / counts / progress / blockers，JSON）。
- `archived_at_ms`、`archive_reason`：归档事实与原因。
- `description`、`owner_uid`、`sequence`。
- `created_by`、`created_at_ms`、`updated_at_ms`、`revision`。

状态含义：

- `planned`：未开始。新建版本一律从这里开始。
- `current`：当前版本。同一项目最多一个。
- `archived`：已归档。只读，不再接受修改或新的目标关联。

关键约束：

- 同项目 `name` 唯一。
- 同项目最多一个 `current`（部分唯一索引兜底）。
- `ends_at_ms` 不得早于 `starts_at_ms`。
- 状态只由显式 `start` / `archive` 迁移，**不按时间自动跳**。
- `released_at_ms` 与 `state` 独立：`current` 可以尚未发布，`archived` 也能已经发布（发布不改 `state`）。
- 发布只走 `POST .../release`：守卫要求目标 Issue 全部 `done` 且无未解决完成门禁；`force=true` 必须带 `reason`。
- 已发布版本重复 release ⇒ `changed=false`（保留首次 `released_at_ms` / `released_by`）。

### 2.2 `issue_versions`

Issue 与版本的关系：

- `id`：主键。
- `issue_id`、`version_id`。
- `relation`：第一版只有 `target`。
- `added_at_ms`、`added_by`。
- `removed_at_ms`、`removed_by`。

约束：

- 同一 Issue 最多一条未移除的 `target` 关系。
- 换目标版本 = 先把旧关系写 `removed_at_ms`，再新增一行；不物理删除历史。
- 跨项目关联拒绝。
- 已归档版本不能成为新的目标版本。

---

## 三、不变量

- 版本必须属于项目；Issue 只能关联同项目版本。
- 同一项目最多一个 `current`。
- `archived` 版本只读；已有历史关联仍可读。
- 归档默认要求「没有未完成的 target Issue」；强制归档必须带原因，并记录当时计数。
- 发布要求「目标 Issue 全部 `done` 且无未解决完成门禁」；强制发布必须带 `reason`；发布不改 `state`，写 `released_by` / 快照 / 审计事件。
- `resolved` / `reviewed` / `accepted` 都是「等待门禁或完成确认」，**不算完成**。
- 删除一律用归档，不物理删除版本或关系历史。

这些不变量由命令服务和数据库约束共同保证：命令层给可读错误，唯一索引和部分索引做并发兜底。

---

## 四、接口

### 4.1 版本

- `GET /v1/projects/{projectId}/versions`：列表，支持 `state=planned|current|archived`。
- `POST /v1/projects/{projectId}/versions`：创建，默认 `planned`。
- `GET /v1/projects/{projectId}/versions/{versionId}`：详情。
- `PATCH /v1/projects/{projectId}/versions/{versionId}`：改计划字段（不接受 `released_at_ms` ⇒ 400 `released_at_field_forbidden`）。
- `POST /v1/projects/{projectId}/versions/{versionId}/start`：`planned → current`。
- `POST /v1/projects/{projectId}/versions/{versionId}/archive`：归档；有未完成 target Issue 时需要 `force=true` 且给 `reason`。
- `POST /v1/projects/{projectId}/versions/{versionId}/release`：受守卫的发布（`version:manage`）——目标 Issue 全部 `done` 且无未解决完成门禁；否则 409 `version_release_blocked`，`details.blocker_codes` / `details.blockers` 给出阻塞详情。`force=true` 仅在同时给出非空 `reason` 时允许（记录 `release_forced_by` / `release_reason`）。写 `released_at_ms` / `released_by` / `release_snapshot_json` 与审计事件 `version.released`；不改 `state`。重复 release ⇒ 200 `changed=false`。

### 4.2 Issue 关联

- `PUT /v1/issues/{issueId}/target-version`，body 为 `version_id`。
- `DELETE /v1/issues/{issueId}/target-version`。
- Issue 列表支持 `target_version_id` 过滤：
  `GET /v1/projects/{projectId}/issues?target_version_id=ver-xxxxxxxx`。
- Issue 详情增加：
  - `target_version_id`：目标版本 id；空 = 未分配。
  - `target_version`：`version_id`、`name`、`semantic_version`、`state`、`starts_at_ms`、`ends_at_ms`、`released_at_ms`；没有则为 `null`。

### 4.3 版本列表读模型

`GET .../versions` 返回：

- `items`：版本数组，每个版本带 `counts` 与 `progress`。
- `unassigned_count`：项目内还没有目标版本的未归档 Issue 数（看板「未分配」桶）。

排序固定为「当前 → 计划 → 已归档」，同状态内按计划开始时间、创建顺序。

### 4.4 计数与进度

每个版本的 `counts`：

- `open`
- `in_progress`
- `resolved`（等待验收，不算完成）
- `done`
- `archived`（单列，不计入完成率分母）
- `other`（历史未知状态的防御位；0.4.0 的 `reviewed` / `accepted` 在分桶扩展前也落这里，同样不计入 `done`）

`progress`：

- `done`：完成数。
- `total`：非归档 Issue 总数。
- `percent`：`done / total` 四舍五入；`total=0` 时为 `0`。

进度由读侧计算，不存一个会过期的 `progress` 字段。

---

## 五、权限

- 读版本：项目 `reporter` 及以上（`version:read`）。
- 建 / 改 / 启动 / 归档版本：项目 `maintainer` 及以上（`version:manage`）。
- 设置 / 清空 Issue 目标版本：项目 `developer` 及以上（`issue:set_target_version`）。
- 非成员 / 项目不存在：404（不泄露存在性）。
- 是成员但角色不足：403 `forbidden_role`。

---

## 六、迁移与上线

- 只加表、加索引，不改 `issues` 现有列；不需要回填历史。
- `ensure_schema()` 幂等建表：`project_versions`、`issue_versions`。
- 新表已加入 `RUNTIME_REQUIRED_TABLES`，doctor 会检查缺表。
- 没有版本 / 没有目标版本的历史 Issue 保持为空，读面返回 `null` 与空串，不伪造。
- 上线顺序：
  1. 建表与读接口。
  2. 手工创建版本。
  3. 设置 Issue 目标版本。
  4. 列表过滤与进度统计。

---

## 七、验收标准

- 同项目版本名重复被拒绝。
- 同项目第二个 `current` 被拒绝，并返回当前版本 id。
- `ends_at_ms < starts_at_ms` 被拒绝。
- 归档有未完成 target Issue 的版本时，未带 `force` 被拒绝；`force` 无 `reason` 被拒绝。
- 发布时目标 Issue 未全部 `done` 或无未解决完成门禁时被拒绝（409 `version_release_blocked`，带 `blocker_codes` / `blockers`）；`force` 无 `reason` 被拒绝；`force` + `reason` 记录 `release_forced_by` / `release_reason`。
- 直接 `PATCH released_at_ms` 被拒绝（400 `released_at_field_forbidden`），不能绕过 release 守卫。
- 已发布版本重复 release ⇒ 200 `changed=false`，保留首次 `released_at_ms` / `released_by`；`PATCH` 不再能改发布事实。
- 已归档版本不能再被设置为目标版本。
- 换目标版本后，旧关系仍有 `removed_at_ms`，新关系是唯一 active target。
- Issue 详情返回目标版本摘要；未分配返回 `null`。
- `target_version_id` 过滤只返回该版本的 Issue。
- `resolved` 不计入 `progress.done`（0.4.0 的 `reviewed` / `accepted` 同理）；`archived` 不计入分母。

---

## 八、Sprint（0.7.2 已落地 · 迁移 070）

Sprint 回答「这一段时间团队承诺做什么」，与 Version 是两个维度，不合并。

本章是 Sprint 第一版的设计（**0.7.2 已实现**：数据模型（迁移 070）与接口按本章落地，真源是 `src/shepherd/migrations/070_project_sprints.sql`、`src/shepherd/flow/sprints.py`、`src/shepherd/flow/commands.py`、`src/shepherd/api/reads.py`、`src/shepherd/api/app.py` 与 `docs/contracts/api-v1.yaml`）。沿用 §1.1 的结论——不要把 Sprint 塞进 `project_versions`，也不要在 `issues` 上预埋一个永远为空的 `sprint_id`。

### 8.1 与 Version 的边界

- **两个轴**：Version 是交付轴（target 关系 + 发布事实 + 快照），Sprint 是时间承诺轴（时间窗 + 目标）。同一条 Issue 可以同时有一个目标版本和一个 Sprint，互不约束、互不派生（不要求「Sprint 必须属于某个 Version」，也不要求「Version 的 Issue 必须同 Sprint」）。
- **动作不共享**：Sprint 没有发布语义——没有 `release` 路由、没有 `released_at_ms` / 发布快照 / 发布守卫；`close` 是时间窗收口，**不是**发布也不是归档。关闭不写发布事实。
- **状态不按时间自动跳**：`planned` / `active` / `closed` 只由显式 `start` / `close` 迁移（与 Version 同纪律）。
- **Task 不重复存**：Task 通过所属 Issue 继承 Sprint，不新增 `flow_tasks.sprint_id`（同 §1.3）。
- **第一版明确不做**（后续项）：Sprint 条件投影路径（`issue.sprint` / `sprint.*` 不进条件路径白名单；见 §8.6）、Sprint 专属动作类型 / 自动化主体窄白名单扩展、成员关系分型（committed / retained 之类，不预埋 `relation` 列）、velocity / 跨 Sprint 报表、按时间自动开始或关闭。

### 8.2 数据模型（迁移 070）

迁移文件 `src/shepherd/migrations/070_project_sprints.sql`：**加两张表 + 一个项目设置列 + 索引**，不回填、不 seed、不 ALTER `issues`。

`project_sprints`（一个 Sprint）：

- `sprint_id`：主键，形如 `spr-xxxxxxxx`（`spr-` + 8 位十六进制，与 `ver-xxxxxxxx` 同形）。
- `project_id`：所属项目，`NOT NULL`，外键 `projects(id) ON DELETE CASCADE`。
- `name`：展示名，`NOT NULL`，项目内唯一。
- `goal`：本 Sprint 的承诺目标，一段文字，`TEXT NOT NULL DEFAULT ''`（可空；没有 goal 的 Sprint 照样合法）。
- `state`：`planned` / `active` / `closed`，`CHECK (state IN ('planned', 'active', 'closed'))`，默认 `planned`。
- `starts_at_ms`、`ends_at_ms`：**计划**时间窗，可空（与 Version 同语义：它们是计划，不是事实）。
- `sequence`：项目内稳定排序，`INTEGER NOT NULL DEFAULT 0`（建 Sprint 时取项目内 `MAX(sequence) + 1`）。
- `created_by`、`created_at_ms`、`updated_at_ms`、`revision`（乐观锁版本，从 0 起）。
- `closed_at_ms`（可空）、`closed_by`（`TEXT NOT NULL DEFAULT ''`）、`close_reason`（`TEXT NOT NULL DEFAULT ''`）：关闭事实、操作者与原因（强关必填，见 §8.4）。
- 表级 `CHECK (starts_at_ms IS NULL OR ends_at_ms IS NULL OR ends_at_ms >= starts_at_ms)`。

`project_sprints` 索引：

- `idx_ps_project_name`：`UNIQUE(project_id, name)` —— 同项目名字唯一，不同项目可以同名。
- `idx_ps_one_active`：`UNIQUE(project_id) WHERE state = 'active'` —— **同项目最多一个 `active`**；命令层先给可读错误，部分唯一索引做并发兜底（与 `idx_pv_one_current` 同形）。
- `idx_ps_project_order`：`(project_id, state, starts_at_ms, sequence, sprint_id)` —— 列表固定顺序（§8.5）。

`issue_sprints`（Issue ↔ Sprint 成员关系）：

- `id`：主键，`INTEGER PRIMARY KEY AUTOINCREMENT`。
- `issue_id`：`NOT NULL`，外键 `issues(id) ON DELETE CASCADE`。
- `sprint_id`：`NOT NULL`，外键 `project_sprints(sprint_id) ON DELETE CASCADE`。
- `added_at_ms`：`NOT NULL`；`added_by`：`TEXT NOT NULL DEFAULT ''`。
- `removed_at_ms`：可空，`NULL` = 当前有效成员；`removed_by`：`TEXT NOT NULL DEFAULT ''`。
- **没有 `relation` 列**：第一版成员关系只有「属于这个 Sprint」一种语义（不同于 `issue_versions.relation`）；将来若需要分型另立迁移，不预埋列。

`issue_sprints` 索引：

- `idx_is_one_active`：`UNIQUE(issue_id) WHERE removed_at_ms IS NULL` —— 同一 Issue 最多一条**有效**成员关系；换 Sprint 用「旧行写 `removed_at_ms` / `removed_by` + 新增一行」，不物理删除历史（与 `idx_iv_one_active_target` 同形）。
- `idx_is_sprint_active`：`(sprint_id, removed_at_ms)` —— 按 Sprint 取成员与计数。
- `idx_is_issue_history`：`(issue_id, id)` —— 按 Issue 读历史。

跨项目关联不建库级跨表约束（同 `issue_versions` 先例）：写侧按 **Issue 所属项目**查 Sprint，查不到 ⇒ 404 `sprint_not_found`（见 §8.4）。

`projects.sprint_mode`（项目开关，见 §8.3）：`TEXT NOT NULL DEFAULT 'off'`。**无 CHECK**（与 `claim_identity` / `claim_lease_expiry` 同纪律：写侧校验、读侧缺列 / 脏值回落 `off`）；只在 `flow/db.py::_RUNTIME_COLUMN_DDL` 声明（新鲜库与老库列序一致），迁移 070 里 `ALTER TABLE projects ADD COLUMN` 同步。缺列（未迁移的老库）读回来就是 `off`。

**不**给 `issues` 加 `sprint_id` 列；**不**加 `flow_tasks.sprint_id`。

### 8.3 项目开关（默认 OFF，按项目 opt-in）

沿用 #246 task-settings 的既有模式：

- 存储：`projects.sprint_mode`，取值 `off`（**默认**）/ `on`（显式枚举而非布尔，与 `task_key_mode` 同形，读侧兜底明确）。
- 写入口：`PATCH /v1/projects/{projectId}/task-settings` 的 body 增加 `sprint_mode`（与 `claim_identity` / `claim_lease_expiry` 同一个入口）。权限 `project:update`（maintainer 及以上）；白名单之外的字段照旧 400 `unknown_body_field`；值未变 ⇒ 200 `changed=false`（不写库、不写事件）；真变了 ⇒ 写事件 `project.task_settings_changed`（payload 带 `from` / `to`，含 `sprint_mode`）。
- `off` 的语义：
  - 所有 Sprint **写命令**被拒：`create` / `update` / `start` / `close` 与 `PUT|DELETE /v1/issues/{issueId}/sprint` 一律 403 `sprint_disabled`。
  - **读面不分叉**：Sprint 列表 / 详情 / 计数 / Issue 详情摘要照常返回既有数据（开关关掉不等于把数据藏起来）。
  - **不删除、不改写**任何既有数据：切换 `off` 不改写 `project_sprints.state` 与 `issue_sprints` 行（已有的 `active` Sprint 仍是 `active`，只是不可写）；重新 `on` 后原样继续使用。
- `off` 项目的既有 Issue 行为不变：列表 / 详情新增的 `sprint_id` / `sprint` 字段恒为 `""` / `null`（字段恒存在，不因开关缺字段）；`sprint_id` 过滤是读面、不按开关分叉（从未启用过的项目没有 Sprint ⇒ 恒空页，不以 400 / 404 暴露开关状态）。开关只影响写面。

### 8.4 生命周期与守卫

**创建（create）**：`POST /v1/projects/{projectId}/sprints`（`sprint:manage`）。

- 一律从 `planned` 开始（`active` 只能由显式 `start` 产生，同 Version）。
- `name` 必填且非空；同项目重名 ⇒ 400 `invalid_argument`，`details.reason=duplicate_sprint_name`（唯一索引兜底并发）。
- 时间窗校验：`ends_at_ms >= starts_at_ms`，违反 ⇒ 400 `invalid_argument`，`details.reason=invalid_sprint_window`；两列都可空（空 = 未排期）。
- `goal` 可空；`sequence` 由服务端在项目内取下一个值；`created_by` = 调用者；`revision=0`。

**更新（update）**：`PATCH .../sprints/{sprintId}`（`sprint:manage`，`If-Match` 必填）。

- 只改计划字段：`name` / `goal` / 时间窗（清空时间窗沿用 Version 的 `clear_starts_at_ms` / `clear_ends_at_ms` 开关；同一请求里同时给值又给 clear ⇒ 400 `invalid_argument`）。
- `state` / `closed_at_ms` / `closed_by` / `close_reason` **不接受**（状态只走 `start` / `close`；写这些字段 ⇒ 400 `unknown_body_field`）。
- `If-Match` 与当前 `revision` 不符 ⇒ 409 `sprint_conflict`（`details.current_revision`）。
- `closed` 的 Sprint 只读 ⇒ 409 `sprint_closed`。

**启动（start）**：`POST .../sprints/{sprintId}/start`（`sprint:manage`，`If-Match`）。

- 只允许 `planned → active`；已经是 `active` ⇒ 200 `changed=false`（幂等，不写事件）。
- `closed` ⇒ 409 `sprint_closed`。
- 同项目已有别的 `active` Sprint ⇒ 409 `sprint_state_conflict`，`details.reason=active_exists`、`details.current_sprint_id=<占用者>`（同 Version 的 `current_version_id` 口径）。并发两个 `start` 由 `idx_ps_one_active` 兜底，失败方拿同一个 409。

**关闭（close）**：`POST .../sprints/{sprintId}/close`（`sprint:manage`，`If-Match`），body 可选 `{force?: bool, reason?: string}`。

- 允许 `planned → closed`（取消一个还没开始的 Sprint）与 `active → closed`；已经是 `closed` ⇒ 200 `changed=false`（幂等，保留首次 `closed_at_ms` / `closed_by`）。
- **守卫**：统计「有效成员且未完成」的 Issue 数 `open_issue_count`（条件与 Version 归档同口径：`status NOT IN ('done', 'archived')` 且未软删 —— `resolved` / `reviewed` / `accepted` 都**不算完成**，同 §三）。
  - `open_issue_count > 0` 且未带 `force=true` ⇒ 409 `sprint_has_open_issues`，`details.open_issue_count`。
  - `force=true` 必须同时给非空 `reason`，否则 400 `invalid_argument`、`details.reason=close_reason_required`。
  - 关闭写 `closed_at_ms` / `closed_by` / `close_reason`（`close_reason = reason`：强关必填，正常关闭没给就是空串），事件 `sprint.closed` 带 `open_issue_count` / `forced` / `reason`。
- **与 Version archive 对齐，不照搬 release**：Sprint 的关闭只要「成员是否完成」这道守卫；没有发布守卫、没有发布快照、没有 `release_*` 列。Version 的 `POST .../release` 是交付事实动作，Sprint 没有对应物。
- **关闭不批量移除成员关系**：`issue_sprints.removed_at_ms` 保持 `NULL`，历史成员关系原样保留（列表过滤 / 计数 / Issue 详情摘要仍能看到它曾属于该 Sprint），与 Version 归档保留历史关联一致。

**关闭后只读**：

- 不能再 `update` / `start`；不能再加新成员（`PUT` 指向 `closed` Sprint ⇒ 409 `sprint_closed`）；不能成为新的关联目标（`PUT` 指向 `closed` Sprint 一律拒绝，无论 Issue 原先属于哪个 Sprint）。
- 仍是读对象：列表 / 详情 / 计数 / Issue 详情摘要照常可读；`DELETE /v1/issues/{issueId}/sprint` 仍可清空（清的是 Issue 的当前归属）。

**Issue 关联（`PUT` / `DELETE /v1/issues/{issueId}/sprint`，`issue:set_sprint`，`Idempotency-Key`）**：

- `PUT` body `{"sprint_id": "spr-xxxxxxxx"}`：按 **Issue 所属项目**查 Sprint（同项目不匹配 / 不存在 ⇒ 404 `sprint_not_found`，不泄露别的项目是否有这个 Sprint）；Sprint 已 `closed` ⇒ 409 `sprint_closed`；Issue 已归档 ⇒ 409 `issue_archived`（同 `set_target_version`）。项目开关 `off` ⇒ 403 `sprint_disabled`。
- 已经是当前 Sprint ⇒ 200 `changed=false`（不写新行、不写事件）。
- 换 Sprint：旧行写 `removed_at_ms` / `removed_by`，新增一行；写事件 `issue.sprint_changed`（`from` = 旧 sprint_id，`to` = 新 sprint_id）。部分唯一索引兜底并发。
- `DELETE`：没有有效成员 ⇒ 200 `changed=false`；否则写 `removed_at_ms` / `removed_by` 并写事件（`to` 为空串）。
- 响应形状对齐 `target-version`：`{"issue_id", "sprint": <摘要>|null, "changed"}`。

### 8.5 API 面

路由沿用 Version 的路径风格（`/v1/projects/{projectId}/sprints...`），动作名用 `start` / `close`（**不用** `archive` / `release`：Sprint 没有归档 / 发布语义）：

- `GET /v1/projects/{projectId}/sprints`：列表（`sprint:read`）。query 只认 `state=planned|active|closed`（不传 = 全部）；排序固定 `active → planned → closed`，同状态内按 `starts_at_ms`、`sequence`、`sprint_id`；未声明的 query 参数 ⇒ 400 `invalid_argument`、`details.reason=unknown_parameter`。
- `POST /v1/projects/{projectId}/sprints`：创建（`sprint:manage`）⇒ 201，`planned`。body：`name`（必填）、`goal`、`starts_at_ms`、`ends_at_ms`；未知字段 ⇒ 400 `unknown_body_field`。
- `GET /v1/projects/{projectId}/sprints/{sprintId}`：详情（`sprint:read`），带 `counts` 与 `progress`。
- `PATCH /v1/projects/{projectId}/sprints/{sprintId}`：改计划字段（`sprint:manage`，`Idempotency-Key` + `If-Match`）。
- `POST /v1/projects/{projectId}/sprints/{sprintId}/start`：`planned → active`（`sprint:manage`）。
- `POST /v1/projects/{projectId}/sprints/{sprintId}/close`：关闭（`sprint:manage`，body 可选）。
- `PUT /v1/issues/{issueId}/sprint`：设置 Issue 的 Sprint（`issue:set_sprint`）。
- `DELETE /v1/issues/{issueId}/sprint`：清空 Issue 的 Sprint（`issue:set_sprint`）。

Sprint 读模型字段（列表 `items[]` 与详情同一投影）：

- `sprint_id` / `project_id` / `name` / `goal` / `state` / `sequence`
- `starts_at_ms` / `ends_at_ms`（可空）
- `closed_at_ms`（可空）/ `closed_by` / `close_reason`
- `created_by` / `created_at_ms` / `updated_at_ms` / `revision`
- `counts` / `progress`（见下）

Sprint 列表响应：`items`（每个 Sprint 带 `counts` 与 `progress`）+ `unassigned_count`（项目内**还没有 Sprint** 的未归档、未软删 Issue 数 —— 看板 backlog 桶，定义与 Version 的 `unassigned_count` 同口径）。

Issue 列表：

- 新增原生 query 参数 `sprint_id`：`GET /v1/projects/{projectId}/issues?sprint_id=spr-xxxxxxxx`。**是原生参数，不走 `field.*`**；由端点自己声明进 `_paging_params(extra=...)` 的端点级白名单（**不**放进公共层，避免 0.7.2 修过的「别的列表静默吞键 / 端点漏声明就 400」回归）。空值 = 不过滤；只匹配有效成员关系（`removed_at_ms IS NULL`）；未知 `sprint_id` ⇒ 空页（不 404）。
- **游标 scope**：`sprint_id` 非空时追加到 Issue 列表的 cursor scope（如 `:sp=<sprint_id>`），换过滤条件 ⇒ 旧游标 400 `invalid_cursor`；**为空时 scope 字符串一字不改**（SQL、排序、旧游标全部兼容 —— 与 0.7.1 `field.*` 的「无字段过滤时 SQL 与 scope 一字不改」同纪律）。

Issue 列表与详情投影（同一份投影，字段**恒存在**；列表按页批量取，一条 SQL 不做 N+1）：

- `sprint_id`：当前 Sprint id；空串 = 未分配。
- `sprint`：`sprint_id`、`name`、`state`、`starts_at_ms`、`ends_at_ms`、`goal`；没有则为 `null`。

计数与进度：分桶与算法复用 §4.4 的口径（`open` / `in_progress` / `resolved` / `done` / `archived` / `other`；`progress = {done, total, percent}`，`archived` / `other` 不进分母，`resolved` 不算 `done`）。**由读侧实时计算，不存会过期的 `progress` 列**；一页一条 SQL 按 `(sprint_id, status)` 分组，不做 N+1；缺表（未迁移）⇒ 空映射 / 0，不报错。

错误码（与 Version 同一档，码名换成 `sprint_*`）：

- 404 `sprint_not_found`：Sprint 不在该项目 / 不存在（不区分）。
- 404 `project_not_found` / `story_not_found`：项目 / Issue 不存在（非成员同样 404，不泄露存在性）。
- 403 `forbidden_role`：是成员但角色不足。
- 403 `sprint_disabled`：项目未启用 Sprint（写面）；**先判成员与角色（404 / 403 `forbidden_role`），再判开关**，不让非成员借错误码探测开关状态。
- 409 `sprint_closed`：`closed` Sprint 只读。
- 409 `sprint_state_conflict`：`start` 时项目已有 active（`details.current_sprint_id`）/ 并发撞唯一索引。
- 409 `sprint_has_open_issues`：关闭守卫未通过（`details.open_issue_count`）。
- 409 `sprint_conflict`：`If-Match` / `revision` 不符（`details.current_revision`）。
- 409 `issue_archived`：已归档 Issue 不能改 Sprint。
- 400 `invalid_argument`：字段 / 语义校验失败（`details.reason`：`duplicate_sprint_name` / `invalid_sprint_window` / `close_reason_required` / `unknown_parameter` 等）。
- 400 `unknown_body_field`：body 出现未声明字段（含 PATCH 里的 `state` / `closed_at_ms` 等）。

契约对象（已写进 `docs/contracts/api-v1.yaml`）：`Sprint`、`SprintPage`（`items` + `unassigned_count`）、`SprintCreateInput`、`SprintUpdateInput`、`SprintCloseInput`、`IssueSprintInput`、`IssueSprintResult`；Issue 详情的 `sprint` 摘要复用同一 `SprintSummary` 形状。写路由沿用 Version 的 `Idempotency-Key`（写操作幂等，作用域 `(subject_uid, method, path, key)`，TTL 24 小时）与 `If-Match`（PATCH / start / close 的乐观锁）。

### 8.6 事件与自动化

**审计事件**（写 `domain_events`，`resource_type='sprint'`）：

- `sprint.created`：payload `name`（必填）、`state`、`starts_at_ms`、`ends_at_ms`、`goal`。
- `sprint.updated`：payload `fields`（数组，本次改动的字段名）。
- `sprint.started`：payload `from`、`to`。
- `sprint.closed`：payload `from`、`to`、`open_issue_count`、`forced`、`reason`。

**Issue 关联事件**（`resource_type='issue'`）：

- `issue.sprint_changed`：payload `from`、`to`（`to` 必填；清空时为空串），设置与清空都会写入。命名与 `issue.target_version_changed` 的差异是有意的：Issue 详情的字段名是 `sprint_id`，且第一版只有「成员」一种关系（没有 target / fixes / affects 之分），事件名跟字段走。

**automation trigger 目录**：0.7.2 第一版**纳入**目录（与 `version.*` 已进目录的既有事实一致），`src/shepherd/flow/automation_events.py` 的 `EVENT_TYPES` 增加上述 5 条，新增 `resource_type='sprint'`，`schema_version=1`，`payload_fields` 与上文逐项一致（`sprint.*` 的 `resource_type` 是 `sprint`，`issue.sprint_changed` 是 `issue`）。

- 条件可读范围：只 `event.*`（含 `event.payload.*`）与 §4.3 既有投影路径；**不新增** `issue.sprint` / `sprint.*` 条件投影路径（白名单不变，后续项）。
- 规则按 Issue 动作（`assign` / `transition` / `notify` 等）时应挂在 `issue.sprint_changed` 上（它有 issue 投影）；`sprint.*` 事件没有 Issue / Task 落点，需要落点的动作按既有语义显式失败（`automation_resource_unresolved`），不猜一个 Issue。
- 动作闭集不变：不新增 Sprint 动作类型，**不借用 `set_custom_field`**（Sprint 不是自定义字段）；`automation_principal` 窄白名单不变。
- 后续项：Sprint 条件投影路径、引用完整性（refs / 删除冲突扫描）、Sprint 专属动作。

### 8.7 权限

- 读 Sprint（列表 / 详情 / Issue 详情摘要 / 列表过滤）：项目 `reporter` 及以上（`sprint:read`；grant 作用域映射 `project:read`，与 `version:read` 同档）。
- 建 / 改 / 启动 / 关闭 Sprint：项目 `maintainer` 及以上（`sprint:manage`；独立 grant 作用域 —— 与 `version:manage` 同纪律：列入 `identity_ownership.SELF_SCOPES` 但**不在**默认授予里，智能体需显式授予；`authz.ACTION_MIN_ROLE` / `grant_policy.ACTION_SCOPE` / `ACTION_OWNER_GRANT_SCOPE` / `SCOPE_MIN_ROLE` 多表同改）。
- 设置 / 清空 Issue 的 Sprint：项目 `developer` 及以上（`issue:set_sprint` → `issue:write`；owner 变体 `issue:write:owner`，与 `issue:set_target_version` 同档）。
- 项目开关 `sprint_mode`：`project:update`（maintainer 及以上，复用 task-settings 入口）。
- 非成员 / 项目不存在：404（不泄露存在性）；是成员但角色不足：403 `forbidden_role`；开关 `off` 的写命令：403 `sprint_disabled`（见 §8.5 的判定顺序）。

### 8.8 迁移与上线

- **迁移号 070（已落地）**：设计定稿时本章不写迁移文件、不改 `docs/contracts/api-v1.yaml`；实现落地前确认 flow latest 是 **069**（0.7.2 · `069_avatar_gateway_session_id.sql` 先落地），不撞号。0.7.2 不产生 069 / 070 之外的新迁移号。
- 迁移 070 内容：`project_sprints` + `issue_sprints` + 三组索引 + `ALTER TABLE projects ADD COLUMN sprint_mode TEXT NOT NULL DEFAULT 'off'`；纯加表加列，不回填、不 seed、不改 `issues` 现有列。
- `flow/db.py` 同构：两表 `CREATE TABLE` + 索引；`_RUNTIME_COLUMN_DDL` 登记 `projects.sprint_mode`（老库自愈补列）；`RUNTIME_REQUIRED_TABLES` 加 `project_sprints` / `issue_sprints`（doctor 检查缺表）；同步 [迁移支持基线](migration-baseline.md) 的 0.7.2 schema 增量条目与升级窗口断言（已随实现交付）。
- 升级窗口：043 / 049 快照 → 当前 `ensure_schema()` → latest 070；升级后所有既有项目 `sprint_mode='off'`（无既有行为变化）、两张 Sprint 表为空、Issue 列表与详情新字段为空值。不需要回填历史。
- 契约与文档（已随实现同 PR 交付）：`docs/contracts/api-v1.yaml`（8 条路由、§8.5 的 schema、新错误码、Issue 列表 `sprint_id` 参数、Issue 详情字段）、`docs/README.md` 操作计数、[迁移支持基线](migration-baseline.md) 的 0.7.2 schema 增量条目，以及[事件自动化](event-automation.md) §4.1 事件目录（新增 `sprint.*` 五条）。
- 上线顺序：迁移 + 表 → 项目开关与写命令 → 读模型与 Issue 列表 / 详情投影 → `sprint_id` 过滤与游标 scope → 事件与 automation 目录。

### 8.9 验收清单

- 迁移：flow latest = 070；新库与 043 / 049 升级库结构一致；第二次 `ensure_schema()` 幂等；`issues` 没有 `sprint_id` 列；`RUNTIME_REQUIRED_TABLES` 含两表；迁移窗口测试（`tests/test_migration_upgrade_window.py`）与契约一致性测试（`tests/test_api_contract_conformance.py`）通过。
- 唯一 active：同项目第二个 `start` ⇒ 409 `sprint_state_conflict` 且 `details.current_sprint_id` 指向占用者；两个并发 `start`（同项目两个 planned）⇒ 只有一个成功，另一个同样 409；跨项目各有一个 active ⇒ 允许。
- 名称唯一：同项目重名 create ⇒ 400 `invalid_argument`（`details.reason=duplicate_sprint_name`）；不同项目同名 ⇒ 允许。
- 时间窗：`ends_at_ms < starts_at_ms`（create 与 patch）⇒ 400 `invalid_argument`（`details.reason=invalid_sprint_window`）；`clear_starts_at_ms` / `clear_ends_at_ms` 清空后不违反约束。
- 跨项目：属于项目 A 的 Issue `PUT` 项目 B 的 Sprint ⇒ 404 `sprint_not_found`；`GET` 别的项目的 sprint 路径同理 404。
- closed 只读：`PATCH` / `start` ⇒ 409 `sprint_closed`；`PUT` 指向 closed Sprint ⇒ 409 `sprint_closed`；重复 `close` ⇒ 200 `changed=false` 且保留首次 `closed_at_ms` / `closed_by`；关闭后有效成员关系仍 `removed_at_ms IS NULL`、列表过滤仍返回。
- 历史关系：从 Sprint A 换到 Sprint B 后，旧行有 `removed_at_ms` / `removed_by`，新行是唯一有效关系；`PUT` 同一 Sprint 幂等 `changed=false` 不写新行；`DELETE` 清空后再 `PUT` 新增一行。
- 关闭守卫：有未完成成员（`open` / `in_progress` / `resolved` 等）且未 `force` ⇒ 409 `sprint_has_open_issues` 带 `open_issue_count`；`force` 少 `reason` ⇒ 400 `close_reason_required`；`force` + `reason` ⇒ 写 `close_reason`、事件 `forced=true`；只有 `done` / `archived` 成员时无 `force` 也能关。
- 过滤 / 游标：`sprint_id` 过滤只返回匹配 Issue；空值不过滤；进 cursor scope ⇒ 同过滤翻下一页正常、换过滤条件旧游标 400 `invalid_cursor`；不带 `sprint_id` 时 scope 与旧游标继续有效。
- 未知参数：Sprint 列表带未知 query ⇒ 400 `unknown_parameter`；create / patch / close 带未声明 body 字段（含 `state` / `closed_at_ms`）⇒ 400 `unknown_body_field`；Issue 列表 `?sprint_id=…` 之外未声明键照旧 400 `unknown_parameter`。
- 权限：`reporter` 可读不可写（403 `forbidden_role`）；`developer` 可 `PUT|DELETE` Issue 的 Sprint，不可 create / start / close；`maintainer` 可管理；非成员 / 不存在项目 ⇒ 404；`sprint:manage` 不在智能体默认授予里。
- 项目开关：`off` 项目写命令 ⇒ 403 `sprint_disabled`，读面照常；`PATCH task-settings` 写 `sprint_mode` 走 `project:update`，同值 `changed=false` 不写事件，变更写 `project.task_settings_changed`（payload 含 `sprint_mode`）；`off` → `on` → `off` 数据原样保留；未启用项目 Issue 列表 / 详情行为不变。
- 详情投影：Issue 详情 `sprint_id` / `sprint` 摘要正确；未分配 ⇒ `""` / `null`；列表投影与详情摘要同源（一页一条 SQL，不做 N+1）。
- 计数 / 进度：分桶与 `progress` 与 Version 同口径；`archived` 不进分母、`resolved` 不计 `done`；读侧计算（无存储列）；`unassigned_count` 统计未归入任何 Sprint 的未归档 Issue。
- 事件：`sprint.created` / `sprint.updated` / `sprint.started` / `sprint.closed` / `issue.sprint_changed` 写入 `domain_events`，payload 与 §8.6 一致；五条均在 automation 目录且可触发规则；`automation:` 主体事件不级联。

验证方式：`tests/test_project_sprints.py`（逐条覆盖 §8.9）、`tests/test_api_contract_conformance.py`、`tests/test_migration_upgrade_window.py`、`tests/test_api_list_param_whitelist.py`（Issue 列表参数白名单回归）。
