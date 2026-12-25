# 版本与 Sprint

> 面向读者：内核贡献者、API 实现者、项目管理界面开发者
> 前置阅读：[术语表](glossary.md)、[工作项状态与角色](work-item-status-and-roles.md)、[流程引擎](flow-engine.md)

版本回答「这个东西计划随哪个版本交付」。本文的 **Version 第一版已经落地**；Sprint 仍只保留设计方向，未进入实现。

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

## 八、Sprint（未实现）

Sprint 回答「这一段时间团队承诺做什么」，与 Version 是两个维度，不合并。

第一版不做 Sprint。后续如启动，沿用独立实体 `project_sprints` + `issue_sprints` 的方向，并保持：

- 同项目同一时间最多一个 `active` Sprint。
- `closed` 后只读。
- Sprint 必须与 Issue 同项目。
- Sprint 默认关闭，由项目开关启用。

不要把 Sprint 塞进 `project_versions`，也不要在 `issues` 上预埋一个永远为空的 `sprint_id`。
