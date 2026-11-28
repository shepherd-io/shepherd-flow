# 自定义字段

> 面向读者：内核贡献者、API 实现者、项目配置界面开发者
> 前置阅读：[术语表](glossary.md)、[工作项角色、状态与个人队列](work-item-roles-and-queues.md)、[对外接口与状态完整性](api-and-state-integrity.md)

自定义字段解决「不同项目需要不同的结构化信息」：故事点、验收口径、影响版本、客户等级、环境、合规标记。它不替代 `issues.metadata` 的临时扩展，而是把可校验、可授权、可审计的字段收进一层统一模型。

---

## 一、现状与边界

现有 `project_field_defs` 只有字段定义，没有字段值、没有 API、没有权限和变更记录。它只能回答「这个项目定义了一个叫 X 的字段」，不能回答：

- 某个 Issue 或 Task 的 X 是什么。
- 谁改的，改前是什么。
- 什么角色能改。
- 值是否符合类型和枚举约束。

目标模型分三层：

- **定义层**：字段叫什么、什么类型、适用于 Issue 还是 Task、谁能改、是否必填。
- **值层**：某个对象上的字段值，按类型校验后存储。
- **事件层**：每次定义变更和值变更的不可变记录。

非目标：

- 不做任意 JSON 文档存储；需要自由结构时继续用 `metadata`，但明确它不参与校验和权限。
- 不做跨项目的字段继承；第一版字段属于单项目。
- 不做按任意自定义字段的复杂查询和排序；第一版只支持展示和按定义过滤。

---

## 二、定义层

表 `field_defs`：

- `field_id`：主键。
- `project_id`：所属项目。
- `key`：项目内唯一，创建后不可变；只允许小写字母、数字、下划线。
- `label`：展示名。
- `description`：说明。
- `value_type`：`string`、`text`、`integer`、`number`、`bool`、`date`、`datetime`、`enum`、`multi_enum`、`user`、`url`。
- `applies_to`：`issue`、`task`、`both`。
- `required_at`：`none`、`create`、`start`、`done`；默认 `none`。
- `default_json`：可空默认值。
- `validation_json`：类型相关约束，例如 `min`、`max`、`max_length`、`pattern`。
- `enum_json`：枚举值数组；仅 enum/multi_enum 使用。
- `visibility`：`project`、`managers`。
- `editable_roles_json`：可写值的项目角色数组，默认 `["owner", "maintainer", "developer"]`。
- `archived_at_ms`、`created_by`、`created_at_ms`、`updated_at_ms`、`revision`。

约束：

- 同一项目内 `key` 唯一，仅未归档字段参与唯一性。
- `value_type` 在字段有值后不可修改；需要改类型时新建字段并迁移。
- `required_at` 只影响状态迁移，不影响历史读取。
- 字段归档后不再接受新值，但历史值仍可读。

---

## 三、值层

表 `field_values`：

- `field_id`、`entity_type`（`issue` 或 `task`）、`entity_id`。
- `value_json`：按字段类型编码的值。
- `revision`：每次写入递增。
- `updated_by`、`updated_at_ms`。

唯一键：`(field_id, entity_type, entity_id)`。

编码规则：

- `string`、`text`、`date`、`datetime`、`user`、`url`：JSON 字符串。
- `integer`、`number`：JSON 数值。
- `bool`：JSON 布尔值。
- `enum`：JSON 字符串。
- `multi_enum`：JSON 字符串数组，去重后存储。
- 空值表示清除，不存 `null` 行；清除也写事件。

`value_json` 使用稳定编码：对象键排序、数组保持输入顺序、数字不转字符串。这样同一语义值不会因为编码差异产生两条不同记录。

---

## 四、事件层

表 `field_events`：

- `event_id`：主键。
- `field_id`、`entity_type`、`entity_id`。
- `action`：`def_create`、`def_update`、`def_archive`、`set`、`clear`。
- `old_value_json`、`new_value_json`。
- `actor_uid`、`actor_kind`。
- `request_id`：幂等键或请求追踪 id。
- `created_at_ms`。

规则：

- 只追加，不更新、不删除。
- 定义变更也写事件，不只写值变更。
- 归档字段不删除历史事件。
- 事件表不存敏感字段的明文以外的额外副本；值本身已经是业务数据。

---

## 五、类型校验

校验在一个共享函数里完成，API 写入、批量写入、迁移都走同一入口。

- `string`：长度不超过 `max_length`，默认 500。
- `text`：长度不超过 `max_length`，默认 20000。
- `integer`：必须是整数；不接受字符串静默转换。
- `number`：有限数值；拒绝 NaN 和 Infinity。
- `bool`：只接受布尔值。
- `date`：ISO 日期，例如 `2026-11-28`。
- `datetime`：ISO 8601，带时区或统一按 UTC。
- `enum`：值必须在 `enum_json` 中。
- `multi_enum`：数组、去重、每一项都在枚举中。
- `user`：非空字符串；第一版只校验格式，不跨服务确认账号存在。
- `url`：只允许 `http` 和 `https`。

错误码：

- `unknown_field`：字段不存在或已归档。
- `field_type_mismatch`：类型不匹配。
- `field_value_not_allowed`：枚举外值或约束不满足。
- `field_required`：状态迁移时必填字段缺失。
- `field_readonly`：当前主体没有写权限。
- `field_key_immutable`：试图修改字段 key。
- `field_type_locked`：字段已有值，试图改类型。

`required_at` 的检查点：

- `create`：创建 Issue/Task 时必须提供。
- `start`：进入 `in_progress` 前必须提供。
- `done`：进入 `resolved` 或 `done` 前必须提供。
- `none`：从不强制。

历史数据不因为新增必填字段而立即非法；只在对应状态迁移时检查。

---

## 六、权限

- 字段定义：项目 `owner`、`maintainer` 可创建、修改、归档。
- 字段值：
  - Issue：Issue 的 `owner`、`assignee`，以及项目 `maintainer`、`owner`。
  - Task：Task 的 `assignee`，以及项目 `maintainer`、`owner`。
- 读取：
  - `visibility=project`：项目成员可读。
  - `visibility=managers`：仅项目 `owner`、`maintainer` 可读。
- 字段级 `editable_roles_json` 可以进一步收窄写权限，但不能扩大项目角色本身的能力。
- 所有写入都记录 actor 和 `request_id`；批量写入使用单事务，任一字段失败则全部回滚。

---

## 七、接口

### 7.1 定义

- `GET /v1/projects/{projectId}/fields`
- `POST /v1/projects/{projectId}/fields`
- `PATCH /v1/projects/{projectId}/fields/{fieldId}`
- `POST /v1/projects/{projectId}/fields/{fieldId}/archive`

### 7.2 值

- `GET /v1/issues/{issueId}/fields`
- `PATCH /v1/issues/{issueId}/fields`，body 为 key 到值的映射，原子写入。
- `DELETE /v1/issues/{issueId}/fields/{key}`
- `GET /v1/issues/{issueId}/fields/{key}/history`
- Task 使用同一组 handler，路径为 `/v1/tasks/{taskId}/fields`。

### 7.3 读模型

- Issue/Task 详情默认返回 `fields` 映射，key 为字段 key，value 为解码后的值。
- 列表默认不返回字段，避免队列变重；需要时用 `include=fields` 显式请求。
- 队列接口可以返回项目配置的 `summary_fields`，只包含少量展示字段，不返回全部自定义字段。

### 7.4 幂等

- 所有写接口要求 `Idempotency-Key`。
- 重复请求返回首次结果，不重复写 `field_events`。
- 批量写入以整个请求为一个幂等单元，不做逐字段幂等。

---

## 八、迁移与兼容

- 以 `field_defs` 为新真源；迁移时把 `project_field_defs` 的行复制进来。
- 旧表保留一版只读视图，代码只读写新表；下一个大版本再删除旧表。
- 生产当前没有字段定义时，迁移仍然要按「有数据」写，不能假设空表。
- 用 `schema_flags.custom_fields_v1` 标记迁移完成。
- 已有 `metadata` 不自动转成字段；需要项目显式定义并迁移，避免把自由 JSON 一次性变成强约束。

---

## 九、验收标准

- 未知字段、错误类型、枚举外值、超长文本都被拒绝，错误码稳定。
- `required_at=done` 的字段在进入 `done` 前必须存在；不满足时拒绝迁移。
- `developer` 不能改字段定义；非 assignee 不能改任务字段值。
- 每次改值都能在 history 里看到旧值、新值、操作者、时间。
- 批量写入一半失败时，数据库没有半成品。
- 重复 `Idempotency-Key` 不产生第二条事件。
- 归档字段后，旧值仍可读，新写入被拒绝。
- 已有值的字段不能改类型；只能新建字段并迁移。
- `visibility=managers` 的字段对普通成员不可见。

---

## 十、风险

- **SQLite 的 JSON 查询能力有限**。第一版只支持展示和按定义过滤，不支持任意字段排序；需要时再加投影列或索引表。
- **字段数量失控**。项目级限制活跃字段数量，例如 50 个；API 层也要限制单次批量写入的字段数。
- **类型变更**。有值即锁类型，避免历史值无法解释；迁移用新字段而不是原地改类型。
- **权限粒度**。字段级权限只在项目角色之上收窄，不引入新的全局角色；否则会出现第二套授权模型。
- **旧表兼容**。旧表保留视图期间，必须保证视图与新表同步；只读视图不能接受写入，写入路径全部走新表。
