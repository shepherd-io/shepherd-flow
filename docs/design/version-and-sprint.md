# 版本与 Sprint

> 面向读者：内核贡献者、API 实现者、项目管理界面开发者
> 前置阅读：[术语表](glossary.md)、[工作项角色、状态与个人队列](work-item-roles-and-queues.md)、[流程引擎](flow-engine.md)

版本回答「这个东西最终随哪个发布出去」，Sprint 回答「这一段时间团队承诺做什么」。两者都是工作项的组织维度，不是 Issue 类型，也不改变工作项状态机。

---

## 一、定位

### 1.1 为什么不是 Issue 字段

只给 `issues` 加一个 `sprint_id` 会遇到三个问题：

- 一个 Issue 可能影响多个版本，也可能先进入 Sprint、后被移到另一个 Sprint；单列无法保留历史。
- Sprint 关闭后需要保留「当时承诺了什么」，单列会被后续修改覆盖。
- 版本发布后需要冻结范围，单列无法表达「发布时包含哪些 Issue」。

因此使用独立实体和关联表，Issue 上的当前 Sprint 只是关联表的投影。

### 1.2 与任务的关系

- **Version** 和 **Sprint** 关联到 Issue。
- Task 通过所属 Issue 继承 Sprint 和 Version，不重复存字段。
- Task 的响应可以展开 `sprint` 和 `versions`，但标注 `inherited_from: issue`。
- 只有将来确实需要把任务拆到不同 Sprint 时，才增加 `flow_tasks.sprint_id` 覆盖字段；第一版不做。

---

## 二、实体

### 2.1 `project_versions`

发布版本：

- `version_id`：主键。
- `project_id`：所属项目。
- `name`：展示名，项目内唯一。
- `semantic_version`：可空的语义化版本，仅用于展示和排序，不强制校验格式。
- `state`：`planned`、`active`、`released`、`archived`。
- `release_at_ms`：计划或实际发布时间。
- `description`：发布说明。
- `created_by`、`created_at_ms`、`updated_at_ms`、`revision`。

约束：

- 同一项目内 `name` 唯一。
- `released` 是终态，不能回退到 `active`；需要修正发布内容时新建补丁版本。
- 删除用 `archived`，不物理删除，避免历史 Issue 丢关联。

### 2.2 `project_sprints`

时间盒迭代：

- `sprint_id`：主键。
- `project_id`：所属项目。
- `name`：展示名，项目内唯一。
- `goal`：本 Sprint 的目标。
- `state`：`planned`、`active`、`closed`。
- `starts_at_ms`、`ends_at_ms`：起止时间。
- `version_id`：可空，表示本 Sprint 主要目标版本。
- `sequence`：项目内排序。
- `created_by`、`created_at_ms`、`updated_at_ms`、`revision`。

约束：

- `ends_at_ms > starts_at_ms`。
- 同一项目同一时间只允许一个 `active` Sprint；用部分唯一索引兜底。
- `closed` 后只读；不能新增 Issue，也不能修改起止时间。
- Sprint 是可选能力，项目级开关关闭时不启用。

### 2.3 `issue_sprints`

Issue 与 Sprint 的关联：

- `id`：主键。
- `issue_id`、`sprint_id`。
- `added_at_ms`、`added_by`。
- `removed_at_ms`、`removed_by`。

约束：

- 同一 Issue 同时只能有一条未移除的 Sprint 关联。
- 换 Sprint 时先写移除记录，再写新增记录，保留历史。
- Sprint 必须与 Issue 同项目；跨项目关联拒绝。

### 2.4 `issue_versions`

Issue 与版本的关联：

- `id`：主键。
- `issue_id`、`version_id`。
- `relation`：`affects`、`fixes`、`targets`。
- `added_at_ms`、`added_by`。
- `removed_at_ms`、`removed_by`。

约束：

- 同一 Issue 与同一 Version 的同一种关系只能有一条未移除记录。
- 一个 Issue 可以关联多个 Version，例如 affects 1.2、fixes 1.3。
- Version 必须与 Issue 同项目。

---

## 三、不变量

- Sprint 和 Version 必须与 Issue 属于同一项目；跨项目关联直接拒绝。
- 已关闭 Sprint、已发布 Version 不允许新增关联；只能读或归档。
- 一个 Issue 同时只能属于一个活跃 Sprint。
- Version 的 `released` 是终态；不回退。
- 删除一律用归档，不物理删除。
- Task 的 Sprint/Version 必须等于所属 Issue 的当前关联；如果未来增加任务覆盖字段，覆盖值必须另有明确规则。

这些不变量由命令服务和数据库约束共同保证：命令服务做可读错误，数据库唯一索引和触发器做兜底。

---

## 四、接口

### 4.1 版本

- `GET /v1/projects/{projectId}/versions`
- `POST /v1/projects/{projectId}/versions`
- `GET /v1/projects/{projectId}/versions/{versionId}`
- `PATCH /v1/projects/{projectId}/versions/{versionId}`
- `POST /v1/projects/{projectId}/versions/{versionId}/archive`

### 4.2 Sprint

- `GET /v1/projects/{projectId}/sprints`
- `POST /v1/projects/{projectId}/sprints`
- `GET /v1/projects/{projectId}/sprints/{sprintId}`
- `PATCH /v1/projects/{projectId}/sprints/{sprintId}`
- `POST /v1/projects/{projectId}/sprints/{sprintId}/close`

### 4.3 Issue 关联

- `PUT /v1/issues/{issueId}/sprint`，body 为 `sprint_id`。
- `DELETE /v1/issues/{issueId}/sprint`。
- `POST /v1/issues/{issueId}/versions`，body 为 `version_id`、`relation`。
- `DELETE /v1/issues/{issueId}/versions/{versionId}`。

### 4.4 读接口扩展

- Issue 列表支持 `sprint_id`、`version_id` 过滤。
- Issue 详情增加 `sprint` 摘要和 `versions` 数组。
- Task 响应增加继承的 `sprint` 和 `versions`，并标注 `inherited_from: issue`。
- Sprint 详情可以返回 Issue 计数和完成计数，但不返回完整 Issue 列表；列表走 Issue 过滤接口。

### 4.5 权限

- Version/Sprint 的创建、修改、关闭：项目 `owner`、`maintainer`。
- Issue 关联 Sprint/Version：项目 `developer` 及以上，且必须能编辑该 Issue。
- 关闭 Sprint、发布 Version：`maintainer` 及以上；发布是不可逆动作，建议走审批。
- 普通成员只能读。

---

## 五、迁移与上线

- 只加表、加索引、加可空关联，不改 `issues` 现有列。
- 不需要回填历史；没有版本/Sprint 的 Issue 保持为空。
- 迁移幂等；`ensure_schema()` 与迁移器建同样的结构；schema 清单增加新表检查。
- 用 `schema_flags.version_sprint_v1` 标记迁移完成，避免重复执行。
- 上线顺序：
  1. 建表和读接口。
  2. 支持手工创建 Version/Sprint。
  3. 支持 Issue 关联。
  4. 支持列表过滤和燃尽统计。
- Sprint 默认关闭，由项目开关启用；不要让所有项目一上来就背 Sprint 流程。

---

## 六、验收标准

- 跨项目关联 Sprint/Version 被拒绝，错误码稳定。
- 同一 Issue 连续加入两个活跃 Sprint 时，第二次被拒绝。
- 关闭 Sprint 后不能再加 Issue；已加入的记录仍可读。
- 发布 Version 后不能回退到 `active`；新建补丁版本可以。
- Task 详情返回的 Sprint/Version 与 Issue 一致，且标注继承来源。
- Issue 列表按 `sprint_id` 过滤只返回该 Sprint 的 Issue。
- 归档 Sprint/Version 不删除历史关联。
- 未启用 Sprint 的项目，现有 Issue 读写行为不变。

---

## 七、风险

- **Sprint 是流程能力，不是数据能力**。连续流团队强制 Sprint 会增加空转；默认关闭，按项目启用。
- **版本关系容易过度建模**。第一版只保留 affects、fixes、targets，不引入 release train、environment 等维度。
- **版本号格式不统一**。`semantic_version` 只做展示和排序辅助，不做强校验；真正的发布标识用 `version_id`。
- **Task 继承的边界**。如果未来出现「任务跨 Sprint」的真实需求，再引入覆盖字段；不要现在预埋一个永远为空的列。
