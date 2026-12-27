# 自定义字段（Custom Fields）· v3

> 面向读者：内核贡献者、API 实现者、项目配置界面开发者
> 前置阅读：[术语表](glossary.md)、[工作项状态与角色](work-item-status-and-roles.md)、[事件自动化](event-automation.md)、[对外接口与状态完整性](api-and-state-integrity.md)

> 状态：**v3 设计基线（0.7.1 · #260 + #442，2026-12-27 用户裁定）**。本文取代 2026-12-27 的 v2 草案：**字段定义全部提升为全局目录（一份词表），Issue / Task 字段通过「项目选择」启用（与 0.6 全局自定义 Issue 角色 + 项目选择同一思路），identity attributes 按全局属性 + 全局定义落地**；v2 的 `field_defs.project_id`、项目内定义 CRUD（`POST/PATCH /v1/projects/{projectId}/fields`）与「全局 vs 项目」待拍板口径作废。当前主仓（0.7.0，迁移 067）只有 legacy `project_field_defs`（定义行、无取值、无 API、无事件），`issue.custom_fields.<key>` 投影恒缺失；v3 在 M1 起把五表模型落进 `flow.db`（迁移 068，含 `field_values.source`），并让自动化**读写一起上**（条件投影与引用校验均为 selection-aware）。各节标注「0.7.0 现状」的句子是实现事实；未标注的按 0.7.1 设计基线执行。**落地进度**：M1（schema / 类型核心）、M2（全局定义 + 项目选择 API）、M3（值 API / 读模型 / `required_at`）已合并 `main`（`8f4bc465`）；**M4a 已落地**（事件目录、selection-aware 条件投影、refs / 规则保存 / doctor F6 切新表、全局字段归档跨项目冲突 —— 见 §8.1–§8.3 / §8.5 的「M4a 已落地」标注）；**M4b 已落地**（`set_custom_field` 动作保存 / 执行 + 自动化命令层 `set_issue_custom_field` / `set_task_custom_field` + `automation_principal` 窄白名单 —— 见 §8.4 的「M4b 已落地」标注）；**M5 已落地**（列表过滤 / 排序 / cursor scope —— 见 §4.2–§4.4 的「M5 已落地」标注，`main = 9ccd9831`）；**M6 已落地**（identity attributes 读 / 写 / 可见性 / source / override / 事件 / 投影 —— 见 §9.8 的「M6 已落地」标注，基于 `main = e4d9522d`）。**#442 Stage 2 设计定稿（D2）**：§九 落到实现可执行粒度（可见性判定矩阵含 SQL、写权与 `source` 推导矩阵、`idp-sync` 承接 `app_profiles.scopes`、`platform-admin` override 只在进程内入口、`source` 覆盖 / 冲突矩阵、契约草案已登记 `docs/contracts/api-v1.yaml`、**结论：不需要迁移 069**、M6 验收清单）；实现见 M6。

自定义字段解决「不同项目需要不同的结构化信息」：故事点、验收口径、影响版本、客户等级、环境、合规标记。它不替代 `issues.metadata` 的临时扩展，而是把**可校验、可授权、可审计**的字段收进一层统一模型：**全局目录**统一「字段叫什么、什么类型、谁能改、何时必填、谁能看」，**项目只决定「本项目启用哪些字段」**；identity 字段是全局属性，不参与项目选择。

---

## 一、目标与非目标

### 目标（0.7.1）

- 按「全局定义 / 项目选择 / 值 / 事件」四层落地自定义字段（§二），取代 legacy `project_field_defs`；口径与 0.6 的全局角色目录 + `project_role_selections` 一致 —— 全局一份词表，项目选择是**过滤器**不是授权。
- 字段有类型；类型决定校验、编码、可用的过滤 / 排序操作符（§三）。
- 与 0.6 可编辑工作流、0.7 事件自动化贯通：`required_at` 守迁移 effect（§五）；值变更写 `domain_events` 并可触发规则；`set_custom_field` 动作可写字段（§八）。
- Issue / Task 详情携带字段值；列表可 `include=fields`；列表可按字段过滤、按数值 / 时间字段排序（§四、§七）；以上只针对**本项目已选择**的字段。
- #442 复用同一类型 / 定义 / 事件引擎，为 identity 账本提供全局可扩展属性（§九，Stage 2）。

### 非目标（0.7.1）

- **不做 per-project 覆盖**：`required_at` / `visibility` / `editable_roles_json` 都是全局定义属性；项目只选字段，不定字段。若将来需要 Jira context 式的项目差异，另立设计引入 context / override，不在本版偷偷塞进 selection items。
- 不做任意 JSON / 数组字段、公式字段、级联选择。
- 不新增 `money` / `percent` 基础类型；单位与格式用 `number` + 校验 / 展示元数据表达（`email` / `phone` 用 `string` + `pattern`）。
- 不做按多个字段的复合排序（仅单排序键）；不做全文检索 / FTS。
- 不修改 `issues.type` 的两值模型（`story` / `bug`），不把标签塞进 `issues` 新列。
- 不把 `metadata` 自由 JSON 自动转成强约束字段；不把项目作用域泄漏进全局身份。
- identity 属性在本版只做读 / 写 / 可见性 / `source`，**不进** automation trigger 目录（§9.6）。

---

## 二、数据模型（全局定义 + 项目选择 + 值 + 事件）

- **定义层 `field_defs`（全局，一份词表）**：字段叫什么、什么类型、适用于 Issue / Task / Identity、谁来改、何时必填、谁能看。
- **选择层 `project_field_selections` + `project_field_selection_items`**：某个项目启用哪些 Issue / Task 字段（**过滤器，不是授权**）。
- **值层 `field_values`**：某个对象上的字段值，按类型校验后存储；空值 = 无行；带 `source`。
- **事件层 `field_events`**：定义变更与值变更的不可变记录（append-only）；项目选择变更另写 `field.project_selection_changed`（§8.2）。

五张表随迁移 068 一起建（§2.5）；`field_defs` **没有 `project_id` 列**。

### 2.1 全局定义层 `field_defs`（新真源）

- `field_id TEXT PRIMARY KEY`：服务端生成，建议 `fld_<16 hex>`。
- `key TEXT NOT NULL`：小写字母 / 数字 / 下划线，`^[a-z][a-z0-9_]{1,39}$`；**全局唯一（仅未归档行）**、**创建后不可变**。
- `label TEXT NOT NULL`（DB CHECK：trim 后非空）、`description TEXT NOT NULL DEFAULT ''`。
- `value_type TEXT NOT NULL`：`string|text|integer|number|bool|date|datetime|enum|multi_enum|user|url`（§3.1）。
- `applies_to TEXT NOT NULL DEFAULT 'issue'`：`issue|task|both|identity`（`both` = Issue + Task；`identity` 仅 #442 使用）。四值闭集。
- `required_at TEXT NOT NULL DEFAULT 'none'`：`none|create|start|resolve|confirm`，**绑定迁移 effect，不绑定内置状态名**（§五）；`applies_to='identity'` 的字段**强制 `none`**（无创建 / 迁移 effect）。
- `default_json TEXT NOT NULL DEFAULT ''`：可为空的默认值。
- `validation_json TEXT NOT NULL DEFAULT '{}'`：`min` / `max` / `max_length` / `pattern` 等；不解释未知键。
- `enum_json TEXT NOT NULL DEFAULT '[]'`：枚举**选项对象**数组；仅 `enum` / `multi_enum` 使用，其他类型必须 `[]`。形状 `[{"id": "<稳定 id>", "label": "<显示名>", "disabled": false, "order": 0}, ...]`：
  - `id` 非空字符串、同一字段内唯一（服务端生成的稳定选项标识；本版值编码不做 option id 化，见 §3.1）；
  - `label` trim 后非空、同一字段内唯一（`value_json` / `value_text` 仍存 `label`）；
  - `disabled` 必须是 bool（缺省按 `false` 读）—— `true` 的选项**不再接受新写入**，存量值仍可读 / decode / 过滤（§3.3）；
  - `order` 非负整数、同一字段内唯一（缺省按数组下标读）；本片只落库 / 校验，API 排序由 M2 消费；
  - 未知键不落库；非法定义报 `invalid_field_definition`。解析 / 校验的唯一入口是 `flow/custom_fields.py::resolve_enum_options`。
- `visibility TEXT NOT NULL DEFAULT 'project'`：`issue/task/both` → `project|managers`；`identity` → `public|project|managers`（默认 `project`，见 §9.2）。
- `editable_roles_json TEXT NOT NULL DEFAULT '["owner","maintainer","developer"]'`：可写值的**项目成员角色**数组（`project_members` 的项目角色，不是 0.6 Issue 角色）；**只对 issue / task 生效**；identity 忽略（空数组 / 不参与写权限）。
- `archived_at_ms INTEGER`（NULL = 活跃）。
- `created_by TEXT NOT NULL DEFAULT ''`、`created_at_ms INTEGER NOT NULL DEFAULT 0`。
- `updated_by TEXT NOT NULL DEFAULT ''`、`updated_at_ms INTEGER NOT NULL DEFAULT 0`。
- `revision INTEGER NOT NULL DEFAULT 1`。

唯一性：`CREATE UNIQUE INDEX ... ON field_defs(key) WHERE archived_at_ms IS NULL` —— **全局唯一**（key 不再按项目分区；归档后同 `key` 可重建，旧归档定义仍可读历史）。`label` 同样**活跃定义间全局唯一**：`CREATE UNIQUE INDEX idx_field_defs_label_active ON field_defs(lower(trim(label))) WHERE archived_at_ms IS NULL` —— 大小写 / 首尾空白变体（SQLite `trim()` 口径）视为同一个 label，归档后同名可重建；冲突由 M2 映射为稳定错误 `field_label_conflict`（§3.3 / §6.1）。**文档级约束**（写侧强制，不是数据库 CHECK）：

- `key` 不可变（`field_key_immutable`）。
- `value_type` 在存在任何 `field_values` 行后不可变（`field_type_locked`）；要改类型就新建字段并迁移取值（§六）。
- `enum_json` / `validation_json` 的修改必须保持**全部存量值**合法，否则 409（需在契约登记 reason / 错误码）；`disabled=true` 的存量值**不算非法**（禁用只拦新写入，§3.3）。
- `applies_to` 的修改不得让已有选择或值失效 —— 不能移除仍被某项目选择或有值的实体类型（`field_entities_in_use`，契约登记）。
- `required_at` 改 `none` 不追溯历史（只影响之后的创建 / 迁移入口）。

### 2.2 项目选择层 `project_field_selections` / `project_field_selection_items`

- 头行 `project_field_selections`（**一项目一行**）：`project_id TEXT PRIMARY KEY`、`selection_mode TEXT NOT NULL DEFAULT 'selected' CHECK (selection_mode IN ('all','selected'))`、`updated_by`、`updated_at_ms`、`revision`；FK `projects(id) ON DELETE CASCADE`。
- 明细 `project_field_selection_items`：`(project_id, field_id)` 主键；`selected_by`、`selected_at_ms`；FK `project_id` → `project_field_selections`；FK `field_id` → `field_defs`；索引 `(field_id)`（按字段找项目：归档清理与引用扫描用）。
- **默认与角色选择的差异（重要）**：角色没有选择头行 = **全部**自定义角色可用（存量兼容）；**字段没有头行 = `selected` + 空明细 = 一个 Issue / Task 自定义字段都不启用（显式 opt-in）**。否则新建一个全局必填字段会瞬间影响所有项目。项目首次写入选择头行是显式动作，不是兼容捷径。
- `selection_mode='all'` 是**显式选择**：所有当前 `applies_to` 含 `issue` / `task` 的未归档全局字段自动生效；**新建的全局字段也会自动加入 all 模式项目**（管理员选 all 即接受这点，文档明示）；需要精确控制的项目用 `selected`。
- 只有 `applies_to` 含 `issue` 或 `task` 的字段可被选择；`applies_to='identity'` 字段**不可被项目选择**（400 `field_not_project_selectable`）。
- 选择是**过滤器不是授权**：字段可写权限（项目角色 + `editable_roles_json`）、可见性（`visibility`）仍按全局定义与项目成员关系判定；选择只决定「本项目是否启用该字段」。

### 2.3 值层 `field_values`

- `field_id TEXT NOT NULL`（FK → 全局 `field_defs(field_id)`）、`entity_type TEXT NOT NULL CHECK IN ('issue','task','identity')`、`entity_id TEXT NOT NULL`。
- `value_json TEXT NOT NULL`：**稳定编码真源**。
- `value_num NUMERIC`：`integer` / `number` / `date` / `datetime` 的类型化索引值（**钉死**：`datetime` = UTC epoch 毫秒、亚毫秒截断，`2026-11-28T10:00:00+08:00` 与 `2026-11-28T02:00:00Z` 得同一毫秒值；`date` = 该日 UTC 00:00 的 epoch 毫秒，**不取**整数日序，也不落 ISO 串）；`bool` 落 0/1。
- `value_text TEXT`：`string` / `text` / `enum` / `url` / `user` 的类型化索引值；`multi_enum` 存规范 JSON。
- **`source TEXT NOT NULL DEFAULT 'manual' CHECK IN ('manual','automation','api','idp-sync')`**（v3 新增）：issue / task 值可用 `manual` / `automation` / `api`；identity 值可用 `manual` / `idp-sync` / `api`；同源 / 跨源覆盖规则见 §3.4 与 §9.4。
- `revision INTEGER NOT NULL DEFAULT 1`、`updated_by TEXT NOT NULL DEFAULT ''`、`updated_at_ms INTEGER NOT NULL DEFAULT 0`。
- 主键 / 唯一：`PRIMARY KEY (field_id, entity_type, entity_id)`。
- 索引（供过滤 / 排序，具体列按实现验证）：`(field_id, value_num)`、`(field_id, value_text)`、`(entity_type, entity_id)`。
- **写入前校验**：issue / task 值要求 全局未归档 + `applies_to` 含落点实体 + **本项目已选择该字段**（§6.3）；identity 值只要求 全局未归档 + `applies_to='identity'`（不参与项目选择）。
- 空值 = 删除行；**不存 `NULL` 值的行**；清除同样写事件（§2.4）。
- `multi_enum` 的包含过滤可走 JSON1 `json_each(value_json)`；性能不足再加项目内 item 表，v3 不预建第二套真源。

### 2.4 事件层 `field_events`（append-only）

- `event_id`、`field_id`、`entity_type`、`entity_id`、`action`、`old_value_json`、`new_value_json`、`source`、`actor_uid`、`actor_kind`、`request_id`、`created_at_ms`。
- `action`：`def_create | def_update | def_archive | set | clear`。
- **定义事件的统一口径**：`entity_type='field'`、`entity_id=field_id`（实现统一）；值事件的 `entity_type` 是 `issue` / `task` / `identity`、`entity_id` 是对应实体 id。
- 索引：`(entity_type, entity_id, created_at_ms)`、`(field_id, created_at_ms)`。
- `BEFORE UPDATE` / `BEFORE DELETE` 触发器 `RAISE(ABORT)`：只追加，不更新、不删除。
- 归档字段不删除历史事件；历史值仍可读。
- 项目选择变更**不写** `field_events`（选择是项目配置审计，走 `domain_events` 的 `field.project_selection_changed`，§8.2）。

### 2.5 迁移 068、`schema_flags.custom_fields_v1` 与 legacy `project_field_defs` 全局化

**068 建表**：

- `flow` 最新迁移是 067 → **068**（`068_custom_fields.sql`，`src/shepherd/migrations/`）；`flow/db.py::ensure_schema()` 与迁移两处 DDL **逐字同构**（老库自愈口径，见 [迁移支持基线](migration-baseline.md)）。
- 068 一次建**五张表**：`field_defs` / `field_values` / `field_events` / `project_field_selections` / `project_field_selection_items`（`field_values` 含 `source` 列）。
- `schema_flags.custom_fields_v1` 守住一次性迁移（已置位 ⇒ 不重放复制）。
- 五张新表同步登记进：`flow/db.py` 的表清单（`RUNTIME_REQUIRED_TABLES`）、删项目清理清单、`cron/scheduler.py` 的备份核对表清单 —— 漏登记会出现静默缺表或删项目留孤儿行。
- **删项目清理**：issue / task 的 `field_values` 属于项目数据 —— 项目删除时清理本项目工作项的值与两张选择表（级联）；**identity 值不受项目删除影响**（全局身份，无项目作用域）。M1 / M2 要写删项目测试（M1：`tests/test_api_project_delete.py`；M2：`tests/test_custom_fields_api.py::TestProjectDeleteCleanup` —— issue / task 值 + `project_field_selections` / `project_field_selection_items` 清空，`field_defs` / `field_events` / identity 值保留，另一项目的 `mode=all` 选择不动）。

**legacy `project_field_defs` 迁移（按 key 全局合并）**：

旧表定义按 `key` 分组：

- 同 key 的所有旧行 `type` / `enum_json` / `required` 一致 ⇒ 合并为**一个**全局 `field_defs` 行（映射规则沿用 v2：`type` 五值 `string|number|bool|enum|date` 同名映射；`required=1 → required_at='create'`、`required=0 → required_at='none'`；`label=key`；`applies_to='issue'`；`visibility='project'`；默认 `editable_roles_json`；`created_by='migration'`；`default_json=''`）；**每个有该旧行的项目**写 selection 头行 `selected` + 明细（没有旧行的项目保持无头行 = 空）。旧布尔语义只映射 `create`，不追溯历史。
- 旧 `enum_json` 是**字符串数组** ⇒ 转换：`enum` 旧行按数组顺序把每个字符串转成选项对象 `{"id": "opt_<8 hex>", "label": <原字符串>, "disabled": false, "order": index}`（`id` 由下标确定 ⇒ 稳定、字段内唯一；`label` / `order` 与旧值一一对应）；非 `enum` 旧行 `enum_json` 落 `[]`（即使旧行带过值）。
- 同 key 出现**语义冲突**（`type` / `enum_json` / `required` 不一致）⇒ **fail-closed**：不自动改名、不静默选一个、不丢行；迁移明确报出冲突 key 与项目列表，升级停止，由管理员先清理旧表（旧表本来无值，清理成本低）。冲突守卫仍按旧 `enum_json` **原值**比较（不看转换后形态，转换不改变不同 key 的冲突判定）。测试必须覆盖冲突路径；若后续实际生产数据为空则无影响。
- 旧表**保留但不再写入**：不改名、不建同名只读视图（避免 SQLite 同名 view 与迁移歧义）；旧表在下一个大版本删除。
- **代码、`automation_refs`、doctor F6 一律切新 `field_defs` + 项目选择**；**M4a 已落地**：`automation_refs.ProjectReferenceChecker.custom_field_enabled(project_id, key, entity_type="")` / `custom_field_definition` / `automation_doctor` F6 均已读全局 `field_defs` + 项目选择 + 实体类型（`field_selection.reference_reason` 单一判据），不再读 legacy `project_field_defs`（§8.3）。
- 迁移不得假设旧表为空：即使当前没有任何字段定义，也按「有数据」写复制逻辑。
- `issues.metadata` 的自由 JSON 不自动转成字段。

---

## 三、类型系统

### 3.1 11 种值类型

| 类型 | 语义 | 编码（`value_json`）/ 类型化索引 | 可排序 |
|---|---|---|---|
| `string` | 单行文本，≤500（`max_length` 可调） | JSON 字符串 / `value_text` | 否（后续增强） |
| `text` | 多行文本，≤20000 | JSON 字符串 / `value_text` | 否 |
| `integer` | 整数（不接受字符串隐式转换） | JSON 整数 / `value_num` | 是 |
| `number` | 有限小数；拒绝 NaN / Infinity | JSON 数值 / `value_num` | 是 |
| `bool` | `true` / `false` | JSON 布尔 / `value_num` 0/1 | 否 |
| `date` | `YYYY-MM-DD` | JSON `YYYY-MM-DD` / `value_num` = 该日 UTC 00:00 epoch 毫秒 | 是 |
| `datetime` | ISO 8601，统一 UTC | UTC epoch ms / `value_num` | 是 |
| `enum` | 单选，值必须命中 `enum_json` 选项的 `label` 且该选项 `disabled=false`（存量值不因后置禁用失效） | JSON 字符串（存 `label`，本版不做 option id 化）/ `value_text` | 否（后续可按选项 `order`） |
| `multi_enum` | 多选，去重，每一项都命中启用选项的 `label`（任一项 `disabled=true` ⇒ 拒） | JSON 数组 / `value_text` 存规范 JSON | 否 |
| `user` | uid 字符串（只校验格式，不跨服务确认账号存在） | JSON 字符串 / `value_text` | 否 |
| `url` | 只允许 `http` / `https` | JSON 字符串 / `value_text` | 否 |

### 3.2 编码与索引列口径

- **`value_json` 是唯一真源**：读取、比较、历史回放都以它为准；`value_num` / `value_text` 只是**类型化索引**（过滤与排序走它们，避免字符串比较）。
- `value_json` 使用稳定编码：对象键排序、数组保持输入顺序、数字不转字符串。同一语义值不会因编码差异产生两条记录。
- 编码 / 校验 / 过滤值规范化共用**同一编码函数**：写侧 `validate_and_encode`、读侧 `decode`、过滤侧 `canonical_filter_value`。
- 空值表示清除，不存 `null` 行；清除也写事件。

### 3.3 校验与错误码

单一入口：`flow/custom_fields.py::validate_and_encode(field_def, value)` → `(value_json, value_num, value_text)`；API 写入、批量写入、自动化 `set_custom_field`、迁移都走同一入口。

- `string`：长度不超过 `max_length`（默认 500）。
- `text`：长度不超过 `max_length`（默认 20000）。
- `integer`：必须是整数；不接受字符串静默转换。
- `number`：有限数值；拒绝 NaN / Infinity。
- `bool`：只接受布尔值（`true` ≠ `1`）。
- `date`：ISO 日期，例如 `2026-11-28`；非法日期拒绝；`value_json` 为该 `YYYY-MM-DD` 字符串，`value_num` 固定为该日 UTC 00:00 的 epoch 毫秒（不取整数日序）。
- `datetime`：ISO 8601，必须带时区（`Z` 或 `+HH:MM` / `-HH:MM`；裸本地时间拒绝）；`value_json` 规范化为 UTC 毫秒精度 `YYYY-MM-DDTHH:MM:SS.mmmZ`，`value_num` 为同一 UTC epoch 毫秒。
- `enum` / `multi_enum` 定义侧：`enum_json` 必须是选项对象数组（`id` / `label` / `order` 字段内唯一、`label` trim 后非空、`disabled` 为 bool、`order` 为非负整数；非 `enum` / `multi_enum` 类型必须 `[]`），违规报 `invalid_field_definition`（`details.column = "enum_json"`）。
- `enum`：值必须命中 `enum_json` 中某个选项的 `label`（值仍按 `label` 存 / 比，不做 option id 化）；该选项 `disabled=true` ⇒ 拒新写入 `field_value_not_allowed`（`details.option_id` / `details.disabled`）。存量值（禁用前写入的）仍可读、可 `decode`、可过滤（`canonical_filter_value` 对 disabled 值照常工作）。
- `multi_enum`：数组、去重、每一项都命中启用选项的 `label`；**任一项 `disabled=true` ⇒ 整笔拒** `field_value_not_allowed`；存量值同样可读 / 可过滤。
- `user`：非空 uid 字符串；只校验格式，不跨服务确认存在。
- `url`：只允许 `http` / `https`。

错误码（稳定机读码，契约登记）：

- `unknown_field`：字段不存在、已归档，或对调用者不可见（`visibility=managers` 的 issue / task 字段、`visibility=managers` 的 identity 字段）。issue / task 字段**全局未归档但本项目未选择**时用 `field_not_selected_in_project`（写 / 过滤 / 排序），不混用 `unknown_field`。
- `field_not_selected_in_project`：字段全局存在但本项目未选择（issue / task 值写入、过滤、排序），或字段已归档仍被值路径引用；`details.field_key` 指明字段。
- `field_not_project_selectable`：`applies_to='identity'` 字段被项目选择请求引用（§2.2、§6.2）。
- `field_type_mismatch`：类型不匹配。
- `field_value_not_allowed`：枚举外值或约束不满足。
- `field_required`：`required_at` 检查点缺失必填字段；`details.missing_fields` 列出缺失字段 key。
- `field_readonly`：当前主体没有写权限。
- `field_key_immutable`：试图修改字段 `key`。
- `field_label_conflict`：新建 / 改名与某**活跃**字段 `label` 冲突（大小写 / 首尾空白变体视为同一个 label；归档定义不占位）—— M1 落库级部分唯一索引 `idx_field_defs_label_active` 并定义常量（`flow/custom_fields.py::FIELD_LABEL_CONFLICT`），M2 API 映射 409。
- `field_type_locked`：字段已有值（存在 `field_values` 行），试图改 `value_type`。
- `field_entities_in_use`：试图改 `applies_to` 移除仍被某项目选择或有值的实体类型（§2.1）。
- `field_option_in_use`（409）：PATCH 删除 / 改名被存量值引用的 enum 选项（`details.option_id` / `option_label` / `change` / `count` / `entity_ids` / `truncated`；`disabled=true` 的存量值不算非法）。
- `field_value_in_use`（409）：PATCH 收紧 `validation_json` / 默认值会让存量值非法（`details.invalid_count` / `entity_ids` / `truncated`）。
- `all_projects_impact_requires_ack`（409）：新建全局必填字段或 PATCH 变更 `required_at` / 扩大必填范围，而存在 `mode=all` 项目且未带 `acknowledge_all_projects: true`（§5.1；`acknowledge_all_projects` 出现时必须 JSON 布尔，否则 400 `invalid_argument` + `details.reason=acknowledge_all_projects_not_boolean`）。
- `field_in_use`（409）：项目选择收窄时，待移除字段在本项目 Issue / Task 上仍有 `field_values`（§6.2）。
- `attribute_source_conflict`（409）：identity 属性的低优先级 `source` 试图覆盖高优先级值或清除（**值相同也 409** —— 不做取值预言机；§9.4.1 / §9.4.2）。`details`：`field_key` / `current_source` / `attempted_source` / `action` ∈ `set` / `clear`。
- `platform_admin_required`（403）：HTTP API 面出现 `override: true`（API 证明不了 platform-admin；override 只在进程内 CLI 入口，§9.3.4）。
- `automation_reference_conflict`（409）：全局字段归档时被未软删 automation 规则引用（§8.5；错误码定义在 [事件自动化](event-automation.md) §11.3）。

### 3.4 值来源 `source`

- `field_values.source` 四值闭集 `manual|automation|api|idp-sync`，默认 `manual`。
- **按实体类型的可用来源**：issue / task 值 ∈ `manual|automation|api`（`idp-sync` 不接受）；identity 值 ∈ `manual|idp-sync|api`（`automation` 不接受 —— 本版 identity 属性不进自动化）。
- 来源由**入口 / 主体推导**，不由请求体自报：人类交互写值 = `manual`；自动化 `set_custom_field` = `automation`；其他 API 集成路径 = `api`；身份同步 principal = `idp-sync`。identity 属性的完整推导矩阵见 §9.3.2（本人 / active owner ⇒ `manual`；`kind=app` 持 `identity:attributes:sync` ⇒ `idp-sync`、持 `identity:attributes:write` ⇒ `api`；`platform-admin` 的 override 只跳过优先级判定、不改 `source`）。
- issue / task 值：`source` 作审计与事件 payload 标注，**不设覆盖优先级**（仍按 `expected_revisions` / 权限判定；同值写入不涨 revision）。
- identity 值：`source` 参与覆盖优先级判定（`idp-sync > manual > api`，§9.4）。

---

## 四、操作符、列表过滤与排序

### 4.1 操作符（复用 0.7 condition DSL 同词表，不造第二套）

复用 [事件自动化](event-automation.md) §六 的条件 DSL 操作符闭集，不新增第二套比较语义：

| 值类型 | 允许的操作符 |
|---|---|
| `string` / `text` / `url` | `eq` `ne` `in` `contains` `exists`（`contains` 为子串） |
| `integer` / `number` / `date` / `datetime` | `eq` `ne` `in` `exists` `gt` `gte` `lt` `lte` |
| `bool` / `enum` / `user` | `eq` `ne` `in` `exists` |
| `multi_enum` | `contains`（标量 = 任一命中；列表 = 全部包含）、`exists` |

语义（与条件 DSL 逐条一致）：

- 缺失路径不满足任何正向断言：`ne` 对缺失为 `false`；「不存在」只能用 `exists: false` 表达。
- 同类型严格比较：数字与字符串不隐式转换；`bool` 与数字不混。
- `number` 拒绝 NaN / Infinity；`date` / `datetime` 按规范值比较（§3.2）。
- 任何运行期异常 / 类型不符 ⇒ 该条件为 `false`（fail-closed）。

### 4.2 列表过滤

- **只对本项目已选择的字段生效**：未选择的 issue / task 字段 ⇒ 400 `field_not_selected_in_project`（稳定错误，不返回空集、不静默忽略）；已归档字段同口径（同一实现内统一并登记契约）。
- 保留等值：`field.<key>=value`。
- 后缀操作符：`field.<key>.ne=`、`.in=`（逗号分隔或重复参数）、`.contains=`、`.exists=`、`.gt=`、`.gte=`、`.lt=`、`.lte=`；多条件之间 AND。
- `visibility=managers` 的字段对非管理者按 `unknown_field` 处理（**防侧信道**：不可见字段与不存在的字段响应一致；先判可见性，再判是否已选）。
- 类型不支持的操作符 ⇒ 稳定 400（契约登记）。
- 分页参数白名单（`_paging_params`）加前缀规则：`field.` 前缀的参数不再按「未知参数」拒绝，而交给字段过滤器校验。

**M5 已落地**（2026-12-27）：`flow/field_query.py` 是列表字段面的单一入口（`parse_filters` / `parse_sort` / `build_plan` / `sort_keyset_sql`，不 import `shepherd.api`，错误用 `FieldQueryError` 带稳定 `code` + `details.reason`，接口层映射 `ApiError`）。操作符闭集**复用** `automation_condition.CUSTOM_FIELD_OPERATORS`、值规范化**复用** `custom_fields.canonical_filter_value`（与写入侧同一编码函数）、可用性**复用** `field_values.usable_field`（先可见性后选择：不可见 / 不存在同为 `unknown_field`；可见但归档 / `applies_to` 错配 / 未选统一 400 `field_not_selected_in_project`，`details.reason` 为 `field_archived` / `applies_to_mismatch` / `not_selected`）。SQL：每条条件一个 `LEFT JOIN field_values` + 类型化索引列（`value_num` / `value_text`）；`multi_enum` 的 `contains` 走 `json_each(value_json)`；缺失值不满足任何正向断言（`ne` 对缺失为 false，「不存在」只能 `exists=false`）。`_reject_unknown` / `_paging_params` 加 `prefixes=("field.",)`；`sort` 只在该列表的 `extra` 白名单里。**读面覆盖**：`GET /v1/projects/{projectId}/issues`（Issue 列表）—— 契约里**没有** Task 列表读端点（`GET /v1/issues/{issueId}/tasks` 不存在，只有 `POST` 追加；Task 只经 Issue 详情 `tasks[]` 读），故无 Task 列表可覆盖，模块按 `entity_type` 参数化以备将来的 Task 列表；不新增端点（本卡约束）。`details.reason` 闭集：`unknown_field_operator` / `invalid_field_key` / `repeated_parameter` / `custom_field_operator_not_allowed` / `too_many_field_filters` / `too_many_field_filter_values` / `field_filter_value_empty`（`invalid_argument`）。

### 4.3 排序

- `sort=field.<key>`（升序）/ `sort=-field.<key>`（降序）；**仅** `integer` / `number` / `date` / `datetime`；**单排序键**（不支持复合排序）。
- 只对本项目已选择的字段；未选择 ⇒ 400 `field_not_selected_in_project`；已归档 / 不可见 ⇒ 按 §4.2 同口径。
- 次键固定 `id`；缺失值统一排最后（`NULLS LAST`）；keyset 游标存 `(has_value, sort_value, id)`。
- 与过滤组合时 SQL 用 `LEFT JOIN field_values` + 类型化列，不用字符串比较。
- 排序类型不匹配 / 字段不可排序 / 字段不可见 ⇒ 400 `invalid_argument` 或契约登记的稳定错误码。

### 4.4 游标 scope

- 游标 scope 包含**规范化过滤指纹** + 排序指纹 + 查看者；任何过滤 / 排序变更都使旧 cursor 失效（不串页）。
- scope 不匹配的 cursor ⇒ 稳定 400（与既有分页游标错误同口径）。
- 游标还须绑定**项目字段选择版本**：项目选择变化（`project_field_selections.revision` 变化）使旧 cursor 失效 —— 否则翻页期间字段启用面变了会串结果（M5 落地，错误同口径）。

**M5 已落地**（2026-12-27）：排序走 `field_query.build_plan` 的 `LEFT JOIN field_values cf_s` + 类型化索引列，`ORDER BY (col IS NULL) ASC, col <ASC|DESC>, s.id ASC`（缺值 `NULLS LAST`、次键 `id` 升序）；keyset 谓词见 `sort_keyset_sql`，游标键 `(has_value, sort_value, id)`，`decode_keyset(..., key_len=3)` 强校验形状（形状不对 `invalid_cursor` / `keyset_shape`）。游标 scope 在既有 `stories:<project>:<status>:<target>:<branch>:<viewer>` 之后追加 `fq=<规范化过滤指纹>:so=<排序指纹>:sr=<selection revision>`；指纹用规范化后的条件（参数顺序无关），所以同一组条件换个写法仍能续页。无 `field.*` / `sort` 时 scope 与 SQL 一字不改（旧 cursor 兼容）。

---

## 五、`required_at` 与生命周期

`required_at` 绑定**迁移 effect**，不绑定内置状态名：`none | create | start | resolve | confirm`（默认 `none`）。它与 0.6 迁移策略的 effect（`flow/status_policy.py` 的 `start` / `resolve` / `confirm`）一一对接，因此自定义工作流下状态名不是内置那七个时依然成立。

**只对 issue / task 字段生效，且只对已选择字段生效**：`applies_to='identity'` 的字段强制 `required_at='none'`（不会在创建 / 迁移入口上报）；issue / task 字段只有在本项目已选择时才是必填项（未选择 = 未启用 = 不检查）。`required_at` 是**全局定义属性**，v3 不做 per-project 覆盖。

检查点：

- `create`：`create_issue` / `append_task` 事务内检查。
- `start`：`normal_transition` 中 effect=`start` 的迁移前检查。
- `resolve`：effect=`resolve` 的迁移前检查。
- `confirm`：effect=`confirm` 的迁移前检查（进入 `done` 前）。
- `none`：不检查。

**创建入口的实际口径（M3 已落地）**：`create_issue` / `append_task` 支持可选 `custom_fields` 映射（key → value），在**同一创建事务**内校验并写值（复用值服务；权限按创建者，创建者对该实体按「责任关系成立」走 `editable_roles_json`；任何失败整笔回滚、不留半成品 Issue / Task）。对**已选**字段的 `default_json`：创建时未给值且有默认值 ⇒ 自动写入默认值（`source='manual'`，写一条 `set` 事件；默认值是定义期决定，不受 `editable_roles_json` 收窄）。随后才检查 `required_at='create'`：仍缺失 ⇒ `400 field_required` + `details.missing_fields`（按 key 排序）。Task 状态机不走 effect 模型（没有 `start` / `resolve` / `confirm` 迁移），因此 Task 上只应用 `create` 一个检查点。

规则：

- **历史数据不追溯**：新增必填字段不使存量 Issue / Task 立即非法（改变选择启用面也不追溯既有值）；只在对应创建 / 迁移入口检查，读路径不做懒校验。
- 失败返回 `400 field_required`，`details.missing_fields`，**同事务回滚**。
- **管理员状态纠错不被阻断**：`POST /v1/issues/{issueId}/status-corrections`（0.7.0 M5）不因 `required_at` 拒绝；审计日志保留纠错原因，可以带非阻断的 `missing_fields` 记录（只记不拦）。
- 归档与 `reopen` 不做 `required_at` 检查；`reopen` 之后的**新**迁移仍按正常 effect 守卫。
- 如果自定义策略里的 effect 不是这四种（`normal` / `review_pass` / `qa_pass` / `reopen`），**不上报** `required_at` —— 字段要求只能绑到 `start` / `resolve` / `confirm`。这是 0.7.1 的明确边界，不要试图给门禁类 effect 挂必填。
- 自动化 `transition` 也走同一 `normal_transition`，因此同样受 `required_at` 守卫（动作无法满足 ⇒ failed run，按现有失败回滚）。
- 状态机侧的接点说明见 [工作项状态与角色](work-item-status-and-roles.md) §3.6。

### 5.1 `mode=all` 影响预警（M2 已落地）

- 触发：**新建** `required_at != none` 的 issue / task 字段，或 PATCH 使 `required_at` 变更 / 必填范围（`applies_to` 覆盖的实体类型）扩大，而存在 `selection_mode='all'` 的项目 ⇒ 必须带 `acknowledge_all_projects: true`；否则 409 `all_projects_impact_requires_ack`（`details.projects` 列出受影响项目，附 `field_key` / `required_at`）。
- `acknowledge_all_projects` 缺省 `false`；出现时必须是 JSON 布尔 —— 字符串 `"false"` / `"true"`、数字 `1` / `0`、`null` 一律 400 `invalid_argument`（`details.field='acknowledge_all_projects'`、`details.reason='acknowledge_all_projects_not_boolean'`）。
- `PUT /v1/projects/{projectId}/fields/selection` 显式切 `mode='all'` **不需要** ack，但响应带 `impact.field_count`（立刻生效的全局未归档 issue / task 字段数）。
- `required_at` 改 `none` 不追溯历史，也不需要 ack。契约：`docs/contracts/api-v1.yaml` 的 `POST /v1/custom-fields` / `PATCH /v1/custom-fields/{fieldId}`。

---

## 六、权限与写纪律

### 6.1 全局字段定义

- 全局定义管理复用 **`workflow:manage`**（全局配置口径，与全局状态 / 角色一致；**不新增权限档**；`acting_as` 与 owner 天花板原样生效）。不足 `workflow:manage` ⇒ 403 `forbidden_role`。定义是全局目录，**没有「项目内定义」写路径**（v2 的 `POST/PATCH /v1/projects/{projectId}/fields` 取消）。
- 定义写要求 `Idempotency-Key` + `If-Match`（与 0.6 配置面一致）：新建用 `If-Match: "rev=0"`；同值 `200 changed=false` 不涨 revision、不写事件；归档需要 `If-Match`。
- `key` 全局唯一且改不得（`field_key_immutable`）；`label` trim 后非空且**活跃定义间全局唯一**（大小写 / 首尾空白变体冲突，库级部分唯一索引 `idx_field_defs_label_active`，归档后同名可重建；冲突 ⇒ 409 `field_label_conflict`，M1 已落 schema 与常量、M2 映射）；`value_type` 有值即锁（`field_type_locked`）；enum / validation 修改不得让现有值非法（409 `field_option_in_use` / `field_value_in_use`，`disabled=true` 的存量值不算非法）；`applies_to` 修改不得让已有选择或值失效（`field_entities_in_use`）；`required_at` 变更 / 必填范围扩大且存在 `mode=all` 项目 ⇒ `all_projects_impact_requires_ack`（§5.1）。全部在契约登记（`docs/contracts/api-v1.yaml` 的 409 说明）。
- **错误码分面**：`unknown_field` 在**定义面**（`PATCH /v1/custom-fields/{fieldId}`、`archive`）是 404 `unknown_field`（`details.reason='custom_field_not_found'` / `'field_archived'`）；在**选择面**（`PUT .../fields/selection` 的 `field_keys`）是 400 `invalid_custom_field_config` + `details.reason='unknown_field'`（同一实现内统一，不混状态）。
- **枚举选项 API 口径（M2 已落地）**：`POST /v1/custom-fields` 的 `enum_options` 缺 `id` 时由服务端生成稳定 `opt_<8 hex>`（`id` 字段内唯一）；`PATCH` **必须**用既有 `id` 引用要被改的选项（未知 id ⇒ 400 `invalid_field_definition`）；删除 / 改名被存量 `field_values` 引用的选项 ⇒ 409 `field_option_in_use`（`details.option_id` / `option_label` / `change` / `count` / `entity_ids` / `truncated`）；`disabled=true` 的选项存量值仍合法（只拦新写入）。
- **归档（没有硬删除）**：先扫描**所有项目**未软删 automation 规则（条件 `issue.custom_fields.*` / `task.custom_fields.*` 与动作 `set_custom_field` 的 `field_key`）；命中 ⇒ `409 automation_reference_conflict` + `details.rule_ids`（可附 `project_ids`）。**读不出引用清单同样 fail-closed**：数据库错误或未软删规则的 `condition_json` / `actions_json` 非空 JSON 解析失败（或 `condition_json` 不是对象、`actions_json` 不是数组）⇒ 409 `automation_reference_conflict` + `details.reason='automation_reference_scan_failed'`，字段不归档（usage 读面降级为空清单、不 500，但归档路径绝不复用这个降级）。通过后置 `archived_at_ms`，清理**所有项目**的选择明细；**受影响项目 = 有该字段选择明细的 selected 项目 ∪ 所有 `mode=all` 项目**（all 项目无明细，但字段离开活跃可选集同样改变启用面）—— 逐个递增 `project_field_selections.revision` 并写 `field.project_selection_changed`（all 项目 `mode='all'` / `removed=[key]`，`after` 仍是 `all`），`affected_projects` 含它们；保留 `field_values` / `field_events` 供历史与审计；活跃读面不再返回，不能再写值 / 新选择。全局字段被规则引用时，删除 / 归档口径与 0.6 删除状态 / 角色一致：宁可多拦，不静默改变规则语义；软删规则不挡，读不出引用 fail-closed。

### 6.2 项目字段选择

- `PUT /v1/projects/{projectId}/fields/selection` 权限：`workflow:manage` + `project_id`（最低 `maintainer` / `owner`，含智能体；`acting_as` 的生效身份与 owner 天花板原样生效）；非成员 404 `project_not_found`，developer / reporter 403 `forbidden_role`。与 0.6 项目角色选择（[工作项状态与角色](work-item-status-and-roles.md) §8.13）同一口径。
- `reason` 必填、`Idempotency-Key` 必填、`If-Match` 必填（首次写入 `rev=0`；不符 ⇒ 409 `version_conflict`）；同值 ⇒ 200 `changed=false`（不涨 revision、不写事件）；变更写 `field.project_selection_changed`（§8.2）。
- 校验：`mode` 非法（`invalid_selection_mode`）、`all` 同时给 `field_keys`（`field_keys_not_allowed_with_mode_all`）、未知或已归档字段（`unknown_field`）⇒ 400 `invalid_custom_field_config` + `details.reason`；非项目可选字段（`identity`）⇒ 400 `field_not_project_selectable`（独立错误码）。全部在契约登记（与 0.6 角色选择的 `invalid_workflow_config` + `details.reason` 同形）。
- **移除保护**：从 `selected` 中移除字段、或 `all → selected` 时未保留某字段，而本项目 Issue/Task 上仍存在该字段 `field_values` ⇒ `409 field_in_use`（`details` 给出 `field_key` / `count` / 样例 entity ids / `truncated`），要求先清除值或归档字段；不静默隐藏用户数据。
- **被 automation 规则引用不阻止选择收窄**（与角色选择一致）：规则不自动改，项目读面 `unavailable_references` 与 doctor 点名，运行期该引用 fail-closed；需要时管理员改规则或重选。

### 6.3 字段值

- **Issue / Task**：要求 全局字段未归档 + `applies_to` 含落点实体 + **本项目已选择该字段**（未选择 ⇒ 400 `field_not_selected_in_project`）。
  - Issue：项目 `maintainer` / `owner`，或 Issue `owner` / `assignee`（且其项目角色在 `editable_roles_json` 内）。
  - Task：项目 `maintainer` / `owner`，或 Task `assignee`（且其项目角色在 `editable_roles_json` 内）。
  - 自动化写值走规则动作授权（§8.4），不继承项目角色，`editable_roles_json` 不套用于自动化；`source='automation'`。
- **Identity**：写权限按 §9.3（principal × 关系矩阵，§9.3.2：本人 / active owner（human 或本人凭据）⇒ `manual`；`kind=app` 持 `identity:attributes:sync` ⇒ `idp-sync`、持 `identity:attributes:write` ⇒ `api`；`platform-admin` 的 override 只在进程内 CLI 入口，HTTP `override: true` ⇒ 403 `platform_admin_required`）；**项目关系（含项目 owner / maintainer）不授予全局属性写权限**；`source` 覆盖 / 清除 / 冲突见 §9.4。
- `editable_roles_json` 只按 `project_members` 的**项目角色**收窄，不混用 0.6 Issue 角色（`workflow_roles`）；`reporter` 默认不可写。
- 写值要求 `Idempotency-Key`；`PATCH` 支持可选 `expected_revisions`（key → revision，缺失视为 0 / 无）；冲突 ⇒ `409 version_conflict`（带 `field_key` / `current_revision`），**批量请求整笔原子回滚**；未出现在 `values` 里的 key 不校验。
- 单次 `PATCH` 的 `values` 1..50 个 key（超 ⇒ `400 invalid_argument`，`details.reason=too_many_values`）；`values` 必须是对象。
- **`PATCH` 不接受 `value=null`**：`null` 不是「清空」，`PATCH` 里出现 ⇒ `400 field_value_not_allowed`（`details.reason=null_value`，清除请用 `DELETE .../fields/{key}`）。
- **`source`（M3 口径）**：API 写默认 `manual`；调用主体可确定为集成 principal（应用型主体，`kind=app`）时写 `api`；`automation` / `idp-sync` 留给 M4 / M6。`field_events.source` 与 `field_values.source` 一致。
- **清除（`DELETE .../fields/{key}`）语义**：清除 = 空值 = **删除 `field_values` 行**（该字段此后的当前值 `revision` 视为 0，下次 set 从 1 计；项目选择移除保护随之解除）。本无值 ⇒ `200 changed=false`（不写事件、不涨 revision）；有值 ⇒ 删行 + `field_events`（`action=clear`：old = 旧值、new 空）+ 领域事件（`cleared: true`、`new_value: null`），领域事件里的 `value_revision` 记「旧 revision + 1」（**只记在事件 / 响应里，不落 row**）。这条口径消除「clear 加 1」的歧义：**当前值的 revision 只看 `field_values` 行，clear 后没有行所以是 0**。
- `field_values.revision` 每次实际 set 加 1；**同值写入按无变化处理**（不涨 revision、不写事件）。
- 无权写该字段值 ⇒ `403 field_readonly`（不是 400，也不写成 `field_not_selected_in_project`）；字段不可用一律 400，但**分两层判**（§4.2 / §12 的防侧信道口径）：**先判可见性** —— 不存在 / 对调用者不可见（`visibility=managers` 的非管理者）⇒ `400 unknown_field`（两者同码，不可区分）；**可见但不可用**（已归档 / 未选 / `applies_to` 错配）⇒ `400 field_not_selected_in_project`，`details.reason` ∈ `field_archived` / `not_selected` / `applies_to_mismatch`。两层都不泄漏「存在性 / 取值」，因为触发第二层的前提是调用者已经能读到该字段。

### 6.4 读可见性

- **Issue / Task 字段**：`visibility=project` → 项目成员可读；`visibility=managers` → 仅 `maintainer` / `owner` 可读（非管理者按不存在处理）。
- **Identity 字段**：`public|project|managers` 三档，判定矩阵（表 / 列 / SQL 语义 + 五个读面共用同一裁剪）见 §9.2。
- 读投影、列表 `include=fields`、列表过滤、排序、自动化条件都执行**同一可见性**；不可见字段按**不存在**处理（`unknown_field` / 投影缺失），不得通过差异（404 vs 403、过滤命中数）推断其存在或取值。项目选择只作叠加：先判可见性，再判是否已选。

### 6.5 上限

- 活跃字段定义上限从「每项目 ≤ 50」改为**全局 ≤ 200**（全局一份词表，不再按项目计数）；已由 M2 落为常量 `CUSTOM_FIELD_LIMIT = 200`（`flow/commands.py`），超 ⇒ 400 `invalid_custom_field_config` + `details.reason='field_limit_exceeded'`（契约见 `POST /v1/custom-fields`）。
- 单次批量写字段 ≤ 50；单次 `PUT .../fields/selection` 的 `field_keys` ≤ 200（M2 常量 `SELECTION_FIELD_KEYS_LIMIT = 200`，超 ⇒ 400 `invalid_custom_field_config` + `details.reason='too_many_field_keys'`）；`key` 形态 `^[a-z][a-z0-9_]{1,39}$`。
- 单项目可选字段数不单独设限（受全局活跃定义数约束）。

---

## 七、API 面

### 7.1 全局定义（`/v1/custom-fields`）

- `GET /v1/custom-fields`（全局读，**任意已认证**；默认只返回未归档；`include=archived` 可看归档；可带 `applies_to` 过滤；返回 `definitions` + `revisions`）。**始终返回完整全局定义，不按项目过滤**（与 `GET /v1/workflow` 同思路）。
- `GET /v1/custom-fields/{fieldId}`（**任意已认证**；含已归档定义，带 `archived: true`；不存在 ⇒ 404 `unknown_field`，`details.reason='custom_field_not_found'`）。
- `GET /v1/custom-fields/{fieldId}/usage`（**`workflow:manage`**，跨项目使用情况与定义写同一权限档；响应 `field_id` / `field_key` / `label` / `applies_to` / `archived` / `selected_projects` / `all_projects` / `values_count`（`issue` / `task` / `identity` / `total`）/ `automation_references`（`rule_ids` + `projects[].rule_ids`）；归档后仍可查且 `archived: true`；规则 JSON 损坏时读面降级为空引用、不 500）。
- `POST /v1/custom-fields`（`workflow:manage`，`Idempotency-Key` + `If-Match: "rev=0"`）
- `PATCH /v1/custom-fields/{fieldId}`（`workflow:manage`，`Idempotency-Key` + `If-Match`；同值 `changed=false`）
- `POST /v1/custom-fields/{fieldId}/archive`（`workflow:manage`，`Idempotency-Key` + `If-Match`；跨全部项目扫描未软删 automation 规则 ⇒ `409 automation_reference_conflict` + `details.rule_ids`（附 `project_ids`）；规则读不出来 / JSON 损坏同样 409 + `details.reason='automation_reference_scan_failed'`；响应 `field` / `affected_projects` / `revision` / `changed`）
- 契约总览：`/v1/custom-fields` 族（目录 / 单条 / usage / archive）与 `/v1/projects/{projectId}/fields` 族共 **6 条 path / 8 个操作**，见 `docs/contracts/api-v1.yaml`。
- **取消** v2 的 `POST /v1/projects/{projectId}/fields` 与 `PATCH /v1/projects/{projectId}/fields/{fieldId}`：定义只走 `/v1/custom-fields`。

### 7.2 项目字段选择

- `GET /v1/projects/{projectId}/fields`（**项目读** `project:read`：成员可读，非成员 / 不存在 ⇒ 404 `project_not_found`）：
  - `selection`：头行（无头行 ⇒ `mode: selected` / `explicit: false` / `revision: 0`）；
  - `fields`：全局 `issue` / `task` / `both` 未归档字段逐项标 `selected` / `available` / `reason`（`not_selected` 等）；`identity` 字段**不出现**；
  - `unavailable_references`：本项目 automation 规则引用了未选择 / 已归档 / `applies_to` 错配字段的项（只暴露，不自动改规则；覆盖条件路径与 `set_custom_field` 动作）。
- `PUT /v1/projects/{projectId}/fields/selection`（body：`{mode: "all"|"selected", field_keys: [...], reason}`；§6.2 的权限 / 校验 / 移除保护；`Idempotency-Key` + `If-Match`；同值 `200 changed=false`；变更写 `field.project_selection_changed`）。

### 7.3 值（路径不变 · M3 已落地）

- `GET /v1/issues/{issueId}/fields`（项目成员；`visibility=managers` 仅 maintainer / owner；**只含本项目已选择且可见**的字段，按 key 升序）。响应 `fields` 映射：
  - 无值（没有 `field_values` 行）**也给**：`{value: null, revision: 0, value_type, source: ""}` —— 空值是 `null`，**不是** 0 / 空串；
  - 有值：解码后的值、`revision`、`value_type`、`source`、`updated_at_ms`；
  - 未选择 / 已归档 / `applies_to` 不覆盖本实体 / 不可见的字段**不出现**。
  Task 同路径族 `/v1/tasks/{taskId}/fields`（`taskId` 接受内部 id 或 `task_key`）。
- `PATCH /v1/issues/{issueId}/fields`（body `{values: {key: value}, expected_revisions?: {key: N}}`；原子批量；`Idempotency-Key`；Task 同 handler；字段不可用 400（不存在 / 不可见 ⇒ `unknown_field`；可见但已归档 / 未选 / `applies_to` 错配 ⇒ `field_not_selected_in_project`）；`null` ⇒ 400 `field_value_not_allowed`；类型 / 约束 ⇒ `field_type_mismatch` / `field_value_not_allowed`）。响应 `{fields: {key: {value, revision, changed}}, changed}`。
- `DELETE /v1/issues/{issueId}/fields/{key}`（清除；`Idempotency-Key` 必填；无值 `200 changed=false`；有值删行并写 `clear` 事件；响应 `{fields: {key: {value: null, revision, changed}}, changed}`；Task 同）。
- `GET /v1/issues/{issueId}/fields/{key}/history`（该 `field_id` + 该实体的 `set` / `clear` 事件，按 `event_id` 升序；字段须已选择且可见，否则 400（不存在 / 不可见 ⇒ `unknown_field`，可见但不可用 ⇒ `field_not_selected_in_project`）；每条含 `action` / `old_value` / `new_value`（解码后；无值 null）/ `source` / `actor_uid` / `actor_kind` / `request_id` / `created_at_ms`；不混入 `def_*` 或其它实体事件；Task 同）。
- identity 属性 API 另见 §9.5（`/v1/identities/{uid}/attributes`；契约草案已登记 **1 条 path / 2 个操作**（GET + PUT），实现见 M6）。

`docs/contracts/api-v1.yaml` 登记该族 **6 条 path / 8 个操作**（issue / task 的 `fields` GET + PATCH、`fields/{key}` DELETE、`fields/{key}/history` GET）。

### 7.4 读模型（M3 已落地）

- Issue 详情 `GET /v1/issues/{issueId}` **默认**携带 `fields`：仅**本项目已选择且可见**的字段、**有值**的解码值映射 `key -> value`；**空值不出现**；`visibility=managers` 对非管理者**整字段缺失**；不破坏现有响应字段 / 契约。Task 没有独立详情端点，等价读面是 Issue 详情内 `tasks[]`（同样**默认**携带 `fields`，整页一次批量取值，无逐 Task N+1）。
- Issue 列表**默认不带**字段（避免队列变重）；`include=fields` 显式请求时每项携带同一映射（按项目批量读值，无逐条 N+1）；`include` 其它取值 ⇒ `400 invalid_argument`（`details.reason=invalid_include`）。
- `summary_fields` **不在 M3 实现**：项目配置表尚未定义，留给后续版本；列表不返回全部自定义字段之外的额外投影。

### 7.5 幂等与并发

- 所有写接口要求 `Idempotency-Key`；重复请求返回首次结果，**不重复写 `field_events` 与 `domain_events`**。
- M2 四个写命令（`create_custom_field` / `update_custom_field` / `archive_custom_field` / `set_project_field_selection`）的**幂等登记顺序**：认证 / 权限与必要 body 形状校验通过后**先登记 `Idempotency-Key`**，再做「已归档 / revision / 当前 key 状态 / 影响预警」等**可变状态**检查 —— 否则首次归档成功后再用同一 key 重放会撞上 `field_archived` 404 / `version_conflict` 409，而不是返回首次的 200 结果（含原 `affected_projects` / `revision`）。重放命中返回缓存结果、不新增 `field_events` / `domain_events`、不二次递增 selection revision；校验失败 / 冲突的请求会释放占位键（同一 key 修正后可重试）。
- 批量写入以整个请求为一个幂等单元，不做逐字段幂等。
- **值写入（M3）的幂等登记顺序**：认证与 body 形状校验（`_normalize_value_batch`）通过后**先登记 `Idempotency-Key`**，再做「实体存在 / 字段可用性 / `editable_roles_json` 权限 / `expected_revisions` 当前值」等**可变状态**检查 —— 否则首次写入成功后用同一 key 重放会撞上 `409 version_conflict` 而不是返回首次的 200 结果（含 `changed`）。重放返回缓存结果、不新增 `field_events` / `domain_events`；失败 / 冲突的请求释放占位键（与 M2 `_idem_guard` 同口径）。PATCH 与 DELETE 一样。
- 值写入的并发冲突走 `expected_revisions`（§6.3）；定义写入与项目选择写入的并发冲突走 `If-Match`（§6.1 / §6.2）。

---

## 八、事件与自动化

### 8.1 值事件（同一事务）

每次 set / clear 在**同一事务**写 `field_values`、`field_events`（`set` / `clear`）与 `domain_events`：

- Issue：`issue.custom_field_changed`（`resource_type='issue'`，`resource_id=issueId`）。
- Task：`task.custom_field_changed`（`resource_type='task'`，`resource_id=taskId`）。
- payload（初稿）：`field_id`、`field_key`、`value_type`、`old_value`、`new_value`、`value_revision`、`cleared`、`source`、`request_id`。
- 批量 `PATCH` 对每个变化的字段写一条事件（同一 `request_id`，按 key 排序）。
- `automation_events.EVENT_TYPES` 登记这两个事件及 payload 字段（目录清单见 [事件自动化](event-automation.md) §4.1）—— **M4a 已落地**：`issue.custom_field_changed`（`resource_type=issue`，直接资源 = issue）与 `task.custom_field_changed`（`resource_type=task`）已登记，payload 字段 `field_id` / `field_key` / `value_type` / `old_value` / `new_value` / `value_revision` / `cleared` / `source` / `request_id`（必填 `field_id` / `field_key` / `value_revision` / `cleared`；`old_value` / `new_value` 为 `any`）；值事件可触发规则，actor 以 `automation:` 开头不级联（沿用现有防环）。M3 阶段只写 `domain_events` 与 `field_events`。
- payload（M3 实际形状）：`field_id`、`field_key`、`value_type`、`old_value`、`new_value`、`value_revision`、`cleared`、`source`、`request_id`；`clear` 事件 `cleared: true`、`new_value: null`、`value_revision` 记旧 revision + 1；`field_events` 的 `source` 与 `field_values.source` 一致。
- identity 属性值事件 `identity.attribute_changed` 见 §9.6：字段名与本节两条值事件**同一套**（`old_value` / `new_value` / `cleared` / `value_revision` / `source` / `request_id`），另带 `override` / `reason`；`project_id=''`（全局，不挂项目）；**不进** trigger 目录。

### 8.2 定义事件与选择事件

- 定义变更写 `field_events`（`def_create` / `def_update` / `def_archive`，`entity_type='field'`、`entity_id=field_id`）并写 `domain_events`：`field.def_created` / `field.def_updated` / `field.def_archived`（资源挂全局 `field`）。
- 选择变更写 `domain_events`：`field.project_selection_changed`（`resource_type='project'`，`resource_id=projectId`；payload：before / after / revision / `added` / `removed` / mode / reason / actor / authz_action；`project` 审计事件）。
- 初版**都不进** automation trigger 目录（避免 untyped 事件污染条件求值）；是否开放由后续版本评审。identity 值事件 `identity.attribute_changed` 同样不进（§9.6）。**M4a 已落地**：四条事件仍未登记 trigger 目录（目录只含两条值事件），它们照常写 `field_events` / `domain_events`，规则无法以它们作 trigger（保存期 `unknown_event` 相类拒绝，运行期 runner 不匹配）。

### 8.3 条件投影与引用校验（切新表，selection-aware）

- 条件投影**同一份数据、两个实体口径，并叠加项目选择**：`automation_context.issue_projection()["custom_fields"]` 与 `automation_context.task_projection()["custom_fields"]` 都由 `field_defs` + `field_values` + 项目选择读并 decode 成当前值映射（字段 key → 解码后的值），只投影当前值。两者唯一差异是 `applies_to` 与落点项目选择：
  - issue 投影只含 `applies_to` 为 `issue` / `both` 的字段，且只含**本项目已选择**的字段；
  - task 投影只含 `applies_to` 为 `task` / `both` 的字段，且只含**本项目已选择**的字段；
  - `applies_to='identity'` 的字段不投影给 Issue / Task（留给 #442），也不参与项目选择。
- 缺失（无 `field_values` 行）/ 字段已归档 / **项目未选择** / 读失败一律 **fail-closed**（按缺失处理：路径不出现 ⇒ 条件求值为 `false`）。0.7.0 现状是 issue 侧恒 `{}`、`task_projection()` 还没有 `custom_fields` 键（无取值存储，见 `src/shepherd/flow/automation_context.py`）——M4 起两边都由本模型供数。
- `visibility=managers` 字段：规则保存要求作者可见（`maintainer` / `owner` 天然可见）；运行时读取仍按缺失处理（fail-closed）；不让普通成员通过条件 / 列表推断其存在。issue 与 task 投影同一规则。
- 条件路径两种前缀：`issue.custom_fields.<key>` 与 `task.custom_fields.<key>`。值类型、操作符闭集（`eq` / `ne` / `in` / `contains` / `exists` / `gt` / `gte` / `lt` / `lte`）、缺失语义（路径缺失 ⇒ `false`）两者**完全一致**，并与 0.7 condition DSL 同词表。实体错配按「字段未启用 / 路径缺失」处理：
  - `issue.custom_fields.<key>` 只接受 `applies_to` 含 `issue` 的字段；
  - `task.custom_fields.<key>` 只接受 `applies_to` 含 `task` 的字段；
  - 错配（issue 字段写进 `task.custom_fields.*`，或 task 字段写进 `issue.custom_fields.*`）= 未启用：规则保存时被拒，运行期 fail-closed（不留「错配却照样求值」的缝）。
- `automation_refs.ProjectReferenceChecker.custom_field_enabled()` 切到**全局 `field_defs` + 项目选择 + 实体类型**：签名扩展为 `custom_field_enabled(project_id, key, entity_type=...)`（或等价接口）—— 同时校验 ① `field_defs.key=key AND archived_at_ms IS NULL`、② `applies_to` 覆盖 `entity_type`、③ 项目选择（`selection_mode='all'` 或 `project_field_selection_items` 有行；issue / task 专属）。调用方从条件路径前缀推导 `entity_type`（`issue` / `task`）；`automation_doctor` F6 同步切换；不再读 legacy `project_field_defs`。
- 规则保存时：项目内必须**已选择**该字段；条件路径（两种前缀）与 `set_custom_field` 的 `field_key` 都必须命中「全局未归档 + `applies_to` 覆盖其实体类型 + 本项目已选择」；操作符 / literal 按字段类型校验（`enum_json` 选项对象按 `label` 匹配，`disabled=true` 的选项不得作为**新** literal；`validation_json`；存量规则已引用后置禁用选项的 literal 在运行期仍按原值求值，不自动失效）；失败保持稳定 `automation_rule_invalid`（`details.reason` 按现有命名扩展）。
- **M4a 已落地**：投影由 `field_values.value_map_for_entity(entity_type, entity_id, project_id, project_role="developer")` 供数（一次选择读 + 一次定义读 + 一次取值读，按字段数不放大查询），`visibility=managers` 因此在运行时恒缺失（普通成员口径 fail-closed）；读失败 → 空映射。`automation_refs.ProjectReferenceChecker` 实现 `custom_field_enabled(project_id, key, entity_type="")` / `custom_field_definition(project_id, key, entity_type="")` / `custom_field_reference_reason(...)`，判据统一走 `field_selection.reference_reason(conn, project_id, key, entity_type)`（未知 / 归档 / `applies_to` 错配 / 未选；空 `entity_type` 只要求项目可选实体且已选）。`custom_field_enabled` 的旧单参签名（`key`）已移除，调用方一律传 `project_id` + 前缀推导的 `entity_type`。保存期字面量校验入口 `automation_condition.validate_custom_field_literal(field_def, path, op, value, field)`（操作符闭集 `CUSTOM_FIELD_OPERATORS`；`enum` / `multi_enum` 按 **label** 匹配、禁用选项拒新 literal；`datetime` 要求规范 UTC）；`set_custom_field` 动作的落点实体由 `automation_refs.action_entity_type(trigger)` 从触发事件资源类型推导（混合 / 未登记 ⇒ 空，按「任一可选实体」查）。**偏差**：设计文档「规则保存要求作者可见」未另加显式 visibility 检查 —— 规则写面本身要求 `workflow:manage`（最低 maintainer / owner），而这两档对 `managers` 字段天然可见，故按「隐式满足」落地；M4a 当时「`set_custom_field` 的保存 / 执行与 literal 校验复用留给 M4b（`validate_custom_field_literal` 可单点调用）」的缺口已在 M4b 补齐（见 §8.4「M4b 已落地」）。

### 8.4 `set_custom_field` 动作（读写一起上）

- 新增动作类型 `set_custom_field`，参数 `{field_key, value}`；`value: null` 表示**清除**（不另设 `clear_custom_field`）。
- 参数闭集、长度限制；保存时校验 全局字段存在 / 未归档 / 类型可接受 / **本项目已选择**；运行期**再次**校验（字段可能已变更 / 归档 / 被移出选择）。
- **按落点实体类型校验 `applies_to` 且校验已选**：动作写到 Task 时字段 `applies_to` 必须含 `task`、写到 Issue 时必须含 `issue`（`both` 两边都行）；落点所在项目的选择必须包含该字段。落点由触发事件的资源类型决定（`resource_type='task'` ⇒ Task，Issue 侧 ⇒ Issue）；错配 / 未选择即字段不可用 —— 保存时 `automation_rule_invalid`，运行期同口径失败、不写表（见 §8.3）。
- 走命令层 `set_issue_custom_field` / `set_task_custom_field`，不直接写表。
- `automation_principal.ALLOWED_COMMAND_ACTIONS` 加窄白名单（`issue:set_custom_field` / `task:set_custom_field`）；不新增权限档；自动化主体按规则启用授权，不继承项目角色，字段的 `editable_roles_json`（人类角色收窄）**不套用**于自动化 —— 判据是规则动作授权 + 类型校验 + 字段活跃性 + 项目已选择（见 §6.3 与本节）。
- 写值 `source='automation'`；产生 `issue.custom_field_changed` / `task.custom_field_changed` 事件，actor 以 `automation:` 开头 ⇒ runner 不级联触发（现有防环）。
- 字段被规则引用（**条件**两种前缀 `issue.custom_fields.*` / `task.custom_fields.*`，或 `set_custom_field` 动作参数 `field_key`）时，归档冲突扫描 `automation_refs.find_rule_ids_referencing` 必须覆盖这两类引用面，**按 key 命中**（不因实体错配 / 未选择放过）；命中 ⇒ `409 automation_reference_conflict` + `details.rule_ids`（同 0.6 删除状态 / 角色的口径）。
- **M4b 已落地**（2026-12-27）：`automation_actions` 第 7 个动作 `set_custom_field`（`ACTION_SPECS` 闭集 `{field_key, value}`；`value` 是唯一 `nullable` 参数，`type="any"`，仅做体积上限 `actions_too_large`；`field_key` 走 `custom_fields.is_valid_field_key` 同源形态）。保存期：`validate_references(..., trigger=...)` 由 `automation_refs.action_entity_type(trigger)` 把触发事件资源类型展开成落点（全 `issue` ⇒ `issue`、全 `task` ⇒ `task`、混合 / 未登记 / 缺 `trigger` ⇒ 空 ⇒ 按「任一可选实体 + 已选」），`field_key` 经 `_require_custom_field` 判「全局未归档 + `applies_to` 覆盖落点 + 本项目已选择」（失败 `automation_rule_invalid` / `details.reason=custom_field_not_enabled`）；非空 `value` 走 `_validate_set_custom_field_value` → `automation_condition.validate_custom_field_literal`（`multi_enum` 先判整体数组再按 `OP_CONTAINS` 逐项校验；类型 / 选项 / `validation_json` / `datetime` 规范 UTC 复用同一入口，reason 仍是 `custom_field_value_type_mismatch` / `custom_field_value_not_allowed` / `custom_field_literal_not_canonical`）；`value: null` 合法且不校验字面量。执行期：runner 的 `_run_set_custom_field` 按事件资源类型二选一调 `commands.set_issue_custom_field` / `commands.set_task_custom_field`（凭据是 `automation:<rule_id>` + `automation_principal` grant），命令层在**同一写事务**内再判一次字段可用性（`field_selection.reference_reason`，与保存期同源）与值校验（复用 `_store_field_values` / `_clear_field_value_rows` 同源实现，不直写 `field_values` / `field_events` / `domain_events`）；任何一项不满足 ⇒ 命令失败（`field_not_selected_in_project` / `unknown_field` / `field_value_*`）、rules runner 记动作与 run 失败、零写入。`value=None` 走清除（删行 + `clear` 值事件 + 领域事件 `cleared=true`、`new_value=null`）；写值 `source='automation'`、`actor_uid=automation:<rule_id>`、`actor_kind=automation`（不级联触发规则）。可用性判据**不含** `editable_roles_json` / `visibility`（自动化不继承项目角色；人类值 API 的 `editable_roles` 收窄原样有效）；人类 / 智能体凭据调这两个命令名 ⇒ `_verify` 普通分支按 `unknown_action` 拒（命令名不在 `authz.ACTION_MIN_ROLE`，fail closed）。`automation_principal.ALLOWED_COMMAND_ACTIONS[ACTION_SET_CUSTOM_FIELD] = frozenset({"issue:set_custom_field", "task:set_custom_field"})`，`EXECUTABLE_ACTIONS` 随之同步；`plan_action` 给只读预判（`entity_type` / `target_id` / `field_key` / `cleared`，字段不可用时 `executable=false` + `reason=unknown_field` / `field_not_selected_in_project`）。

### 8.5 与状态 / 事件配置的闭环

- `required_at` 在 `normal_transition` 的 effect 入口触发（§五），只对已选字段；状态纠错绕过；自动化 `transition` 走同一入口。
- **全局字段归档 = 跨全部项目扫描**：`POST /v1/custom-fields/{fieldId}/archive` 前用同一套 `automation_refs.find_rule_ids_referencing` 扫描**所有项目**的未软删规则（两种条件前缀 + `set_custom_field` 的 `field_key`）；任一命中 ⇒ `409 automation_reference_conflict` + `details.rule_ids`（附 `project_ids`），拒归档且不改写规则；软删规则不挡；读不出引用清单同样 fail-closed。扫描按 key 命中（宁可多拦，不错放）。
- **项目选择收窄不自动禁规则、不改规则**：收窄后 `GET /v1/projects/{projectId}/fields` 的 `unavailable_references` 与 doctor 点名；运行期该引用 fail-closed（与 0.6 角色选择同口径）；需要时管理员改规则或重选。
- **doctor F6**：按项目逐条检查引用，未选择 / 已归档 / `applies_to` 错配逐条点名（与归档 / 缺失同口径）；读侧兜底。
- **M4a 已落地**：归档冲突扫描（`find_field_rule_references`，跨全部项目、按 key 命中、软删不挡、坏 JSON / 形状非法 ⇒ `automation_reference_scan_failed`）、`unavailable_references`（`field_selection.unavailable_references`）与 doctor F6（`automation_doctor._check_rule_references`，条件双前缀 + 动作 `field_key` 逐条点名，未选 / 归档 / `applies_to` 错配分措辞）均已是现网行为；选择收窄仍**不**自动禁 / 改规则，运行期该引用 fail-closed（路径不出现 ⇒ false）。
- 0.7.0 预留的 `issue.custom_fields.<key>` 条件路径不再恒 `false`；`task.custom_fields.<key>` 与它同批生效（仅覆盖 `applies_to` 含 `task` 且本项目已选的字段）。

---

## 九、#442 Identity attributes（全局属性 + 全局定义）

> 状态：**Stage 2 设计定稿（D2 · 2026-12-27）**。本节把 v3 的用户裁定（全局属性 + 全局定义、`public|project|managers`、`source` 优先级 `idp-sync > manual > api`、`platform-admin` override 需 reason / audit、`identity.attribute_changed` 不进 trigger、不参与项目选择）落到**实现可执行粒度**：读面裁剪（表 / 列 / SQL）、写面授权与 `source` 推导（principal × 关系 → source）、`source` 覆盖 / 清除 / 冲突矩阵、API 契约草案（已登记 `docs/contracts/api-v1.yaml` 的 path + 待实现账本登记）、事件与审计、**无新迁移**的逐条核对，以及 M6 实现卡的验收清单。**M6 已落地（2026-12-27）**：本节所定口径已全部实现并测试（`flow/identity_attributes.py`、`commands.set_identity_attributes` / `set_identity_app_scopes`、API 两条路由已销账、CLI 两个进程内入口、投影恒定键、`tests/test_identity_attributes.py`）。**实现卡按本节执行**；本节与 §3.4 / §6.3 / §8.1 的通用口径冲突时以本节为准（那三层只写 issue / task 的通用规则）。

### 9.1 定义

- `field_defs.applies_to='identity'`，**全局定义**（全局一份词表）、**不参与项目选择**：所有未归档 identity 字段对身份账本里**所有**身份可用（再按 §9.2 的可见性裁剪）。没有「项目作用域的身份属性」；项目选择层（`project_field_selections` / `project_field_selection_items`）**不进** identity 的任何判据。
- 定义管理沿用全局 `workflow:manage`（§6.1）；`key` / `value_type` / `enum_json` / `validation_json` 的约束与 issue / task 字段同源（`flow/custom_fields.py::validate_and_encode` 是唯一校验 / 编码入口）。
- `required_at` **强制 `none`**（M1 已落：`validate_definition_invariants` 对 `applies_to='identity'` 且 `required_at != 'none'` 报 `invalid_field_definition`）；identity 字段**不参与** `required_at` 守卫（§五 的 `create` / `start` / `resolve` / `confirm` 四个检查点只看 issue / task 字段）。
- `editable_roles_json` **对 identity 忽略**（不读、不参与写权，§9.3）：identity 写权由「principal 关系 / 集成 scope」决定，不由项目角色决定。
- `visibility` 对 identity 取 `public|project|managers`（缺省 `project`）；`public` **仅** identity 字段可用（M1 已落：issue / task 字段 `visibility='public'` ⇒ `invalid_field_definition`）。
- 非 identity 字段**不得**被属性路径读 / 写：`applies_to != 'identity'` 的 key 在属性面一律按「不存在」处理（§9.3.6）。

### 9.2 可见性判定矩阵（读面唯一判据）

判据输入（全部来自凭据 + 账本，**不从请求体 / 自述 header 读**）：

- 调用者：`caller_uid`（effective uid；`X-Shepherd-Acting-As` 不改变它）。
- 目标：`target_uid`（`identity.normalize_uid` 规范化后）+ 目标在身份账本里的 `kind` / `status`。
- 共享项目：`project_members`（flow.db，与 `field_values` **同库**）。
- owner 关系：`agent_ownership`（identity.db）。

读面**不看 `who.kind`**（`human` / `agent` / `app` 一视同仁，只认 uid 与上述关系）。

#### 9.2.1 三档（钉死）

| `visibility` | 判为真的条件 | 备注 |
|---|---|---|
| `public` | 通过 `_authenticate` 的**任意**已认证主体 | 不要求项目关系、不要求 kind |
| `project` | 调用者与目标 uid **至少共有一个项目**，且双方在该项目都是 **active** 成员（`project_members.revoked_at_ms IS NULL`） | 行的 `role` **不参与**（`reporter` 与 `owner` 同权）；**缺省档** |
| `managers` | 目标身份的 owner：`caller_uid == target_uid`（本人）**或**（目标 `kind='agent'` 且 `agent_ownership` 行 `status='active'` 且 `owner_uid == caller_uid`）；**或**已证明的 platform-admin（仅进程内入口，§9.3.4） | **项目 `maintainer` / `owner` 不因项目关系获得 managers 读权**；**不新增全局角色** |

「目标身份的 owner」的精确口径：**human 本人即 owner**；**agent 的 owner 取 `agent_ownership.owner_uid`（仅 `status='active'`）**；`app` 身份没有 owner 通道（`app_profiles.owner_uid` 本版不参与任何读 / 写权）；智能体自身（`caller_uid == target_uid`）算「本人」。

该「owner 关系」判据与 #386 昵称写权（`api/app.py::_update_identity_nickname`：本人，或 `who.kind == human` ∧ 目标 `kind == agent` ∧ active `agent_ownership.owner_uid == who.uid`）**同一口径**：M6 抽成一个 helper，两处共用，不造第二套定义。

#### 9.2.2 SQL 语义（`project` 档）

单查（`GET /v1/identities/{uid}/attributes`）：

```sql
SELECT 1
  FROM project_members me
  JOIN project_members other ON other.project_id = me.project_id
 WHERE me.uid    = :caller_uid  AND me.revoked_at_ms    IS NULL
   AND other.uid = :target_uid  AND other.revoked_at_ms IS NULL
 LIMIT 1;
```

批量（`resolve` / 投影一次取全，**不 N+1**）：

```sql
SELECT DISTINCT other.uid
  FROM project_members other
 WHERE other.revoked_at_ms IS NULL
   AND other.uid IN (:target_uids)
   AND other.project_id IN (
         SELECT project_id FROM project_members
          WHERE uid = :caller_uid AND revoked_at_ms IS NULL);
```

- 索引依据：`idx_pm_active (project_id, uid) WHERE revoked_at_ms IS NULL`（唯一部分索引）、`idx_pm_uid (uid, revoked_at_ms)`。
- 两张表都在 flow.db ⇒ 与 `field_values` 同库，identity 读面可在同一条 SQL 里写成 `EXISTS` 子查询，**不跨库**（身份账本在 identity.db，只用来取 `kind` / `status` / owner 关系，不与 `project_members` 联表）。
- **目标不存在 / 无共享项目 / 目标已停用（`identities.status != 'active'`）：一律按缺失** —— 该字段不出现在任何读面里，不返回「无权」错误，不区分「字段不存在」与「字段不可见」。
- **不得**把项目 `mode=all` 字段选择混进 identity 可见性：`project_field_selections.selection_mode='all'` 与 `project_field_selection_items` **不读**（既不授予也不收回 identity 可见性）。identity 字段本来就进不了项目选择（`flow/field_selection.py::field_enabled` 对 identity 恒 `False`；`PUT /v1/projects/{projectId}/fields/selection` 引用 identity 字段 ⇒ 400 `field_not_project_selectable`，M2 已落地）。

#### 9.2.3 五个读面共用同一裁剪

裁剪判据集中在一个函数（M6 落 `flow/identity_attributes.py`：`visible_identity_fields(conn, *, caller_uid, target_uid, is_manager)`，`is_manager` = 9.2.1 的 owner 关系）：

| 读面 | 形状 | 无值 / 不可见 / 未知 uid |
|---|---|---|
| `GET /v1/identities/{uid}/attributes` | `{uid, attributes: {key: {value, revision, value_type, source, updated_at_ms}}}`，**有值才出现**，按 `key` 升序 | 无可见值 ⇒ `attributes: {}`；未知 / 畸形 uid ⇒ 200 + `attributes: {}`（**不 404**，按缺失） |
| `GET /v1/identities/{uid}` 投影 | 新增**恒定键** `attributes: {key: value}`（只有值，不带元数据） | 恒 `{}`（含 `exists:false` 最小投影） |
| `POST /v1/identities/resolve` 批量 | 每项同形（`attributes: {key: value}`） | 同上；一次批量取值，**不 N+1**（§9.5.5） |
| `PUT /v1/identities/{uid}/attributes` 响应 | **只回显请求里出现过的 key**（`{value, revision, changed}`） | 不回显其它属性、不回显目录（§9.5.2） |
| （后续）`GET /v1/identities?attribute.<key>=…` | 本版**不做**（#442 控制台需要时另立卡；语义必须先可见性后过滤，避免侧信道） | — |

「有值才出现」与 issue / task 的 `GET .../fields`（无值也给 `{value:null, revision:0, source:""}`）**刻意不同**：那边枚举的是「本项目已选字段」（小集合）；这边若枚举可见定义，等于把全局词表（≤200）乘上 `resolve` 的 200 个 uid = 4 万条。字段目录请走 `GET /v1/custom-fields?applies_to=identity`（§7.1，任意已认证可读）。

**投影的取数次数**（`resolve` ≤200 uid 同价）：`field_defs`（identity 活跃定义）1 次 + `field_values`（`entity_type='identity' AND entity_id IN (…)`）1 次 + 共享项目 1 次（仅当有任一可见字段是 `project` 档）+ owner 关系复用 `_identity_projections` 现有的 `bindings_of` 批量读数。**不随 uid 数增长**。

### 9.3 写权限与 `source` 推导（唯一真源，不由请求体自报）

#### 9.3.1 principal 事实

写面用到的全部事实（都从凭据 + 账本推导）：

- `who.uid`（effective uid）、`who.kind` ∈ `human|agent|app`（身份账本 `identities.kind`）、`who.actor_uid`（真实操作者，**只进审计**，不参与判定）。
- 目标：`identities.kind` / `status`（identity.db）。
- 目标为 agent 时的 `agent_ownership (owner_uid, status)`（identity.db）。
- `who.kind == 'app'` 时的 `app_profiles.scopes`（identity.db，§9.3.3）。
- 已证明的 platform-admin：**只有进程内入口**（§9.3.4）。

`X-Shepherd-Acting-As` 的 `owner` 维度**不改变** identity 属性判据 —— 判据一律按 **effective uid**：以 `acting_as: owner` 行动的智能体（effective uid 仍是该智能体）**不能**写它 owner 的人类身份属性（403）。人类以 `agent:<uid>` 反代自己的智能体时 effective uid = 该智能体 = 目标 ⇒ 走「本人」通道（`manual`）。

#### 9.3.2 写权限 × `source` 矩阵（唯一真源）

| 调用者 principal | 与目标的关系 | 允许的 `source` | 允许写 | 拒绝码（`details.reason`） |
|---|---|---|---|---|
| human | `caller == target`（本人） | `manual` | ✅ | — |
| human | 目标是 agent 且 active `agent_ownership.owner_uid == caller` | `manual` | ✅ | — |
| human | 其他（含**项目 owner / maintainer**、陌生人） | — | ❌ | 403 `field_readonly`（`identity_attribute_forbidden`） |
| agent | `caller == target`（本人凭据，或人类的 `agent:<uid>` 反代） | `manual` | ✅ | — |
| agent | 其他（含它 owner 的人类身份） | — | ❌ | 403 `field_readonly`（`identity_attribute_forbidden`） |
| app | `scopes` 含 `identity:attributes:sync` | `idp-sync` | ✅ | — |
| app | 无 sync、含 `identity:attributes:write` | `api` | ✅ | — |
| app | 两者都无 / 无 `app_profiles` 行 / scopes 坏数据 | — | ❌ | 403 `field_readonly`（`identity_attributes_scope_required`） |
| platform-admin（进程内证明，§9.3.4） | operator 证明通过 | `manual`（+ `override`） | ✅ | — |
| 任何自称管理员（HTTP 任意形态） | — | — | ❌ | 403 `platform_admin_required` |

钉死：

- `source` **完全由 principal 推导**；请求体里**没有** `source` 字段（出现即 400 `invalid_argument` / `unknown_body_field`）。
- app 同时持有两个 scope ⇒ **`idp-sync` 优先**（确定性规则；不做「per-request 选 source」—— 那等于把 source 变回自报）。
- 项目角色（`project_members.role`）与 `editable_roles_json` **完全不参与** identity 写权（§6.3 的「项目 maintainer / owner 无条件可写」只对 issue / task 值生效）。
- `app_profiles.owner_uid` **不**授予写权（app 自己的身份属性走集成 scope 写）。
- 目标不存在 ⇒ **404 `identity_not_found`**（写面绝不创建身份）。404 先于 403，口径同 #386 昵称写面（身份存在性本来就对任意已认证调用者公开：`GET /v1/identities/{uid}`）。

#### 9.3.3 `idp-sync` 同步 principal 的承载：`app_profiles.scopes`

- **载体**：`app_profiles.scopes`（identity.db，`TEXT`，逗号分隔；写入口现成：`IdentityStore.upsert_app(uid, scopes=(...))`）。**本版是它的第一个读取点** —— 目前全仓只写不读（无任何 enforcement）；M6 新增的解析器是唯一读点，不引入第二套角色模型。
- **scope 名（闭集；M6 落常量 `flow/identity_attributes.py::SCOPE_WRITE` / `SCOPE_SYNC`）**：
  - `identity:attributes:write` ⇒ 允许 `source='api'`；
  - `identity:attributes:sync` ⇒ 允许 `source='idp-sync'`。
- **0.7.3 扩集（#425）**：同一闭集 `IDENTITY_APP_SCOPES` 再加一个 `SCOPE_DIRECTORY =
  "identity:directory:read"`（全局身份目录读，见 [account-identity](account-identity.md)
  §6.3）—— 同一个常量、同一个 `shepherd identity app-scope set` CLI、同一个审计事件
  `identity.app_scope_changed`。它**不是写权**：`scope_source()` 只认上面两个写 scope，
  只有 `identity:directory:read` 时仍返回空 source（写属性照旧 403）。
- **解析**：`scopes.split(",")` → `strip()` → 去空 → **精确匹配**（大小写敏感、不认前缀 / 通配）；NULL / 缺行 / 坏数据 ⇒ **按空集**（fail-closed ⇒ 403）。
- **默认关闭**：`upsert_app` 缺省 `scopes=()`，**没有任何内置 app 带这两个 scope** ⇒ 不显式写 identity.db 就永远 403。
- **运营入口**（M6 CLI，进程内，证明同 §9.3.4）：`shepherd identity app-scope set <app-uid> --scopes identity:attributes:sync[,identity:attributes:write]`（`--scopes ""` = 收回）；写 `app_profiles.scopes` 并写审计事件 `identity.app_scope_changed`（`resource_type='identity'`、`resource_id=<app uid>`、payload：`before` / `after` / actor / operator 证明）。该事件同样**不进** trigger 目录。
- **不新增全局角色**：scope 是「单个 app 的能力标签」（账本数据），不进 `ROLE_ORDER`、不进 `project_members`、与 `workflow:manage` 无关。
- **配置事实表影响：无**。不引入任何 `config.yaml` 键（`scripts/gen-config-table.py --check` 结果不变；`docs/design/configuration-facts.md` 是生成物，不改）。

#### 9.3.4 `platform-admin` 在 API 面的已证明识别（override 只在一个入口）

实现现状（已核实）：`platform-admin` 只有**进程内**证明 —— `profile_cli.operator.resolve_operator` 要求 `profile.yaml` 显式 `role: platform-admin` **且** `/proc/self/cgroup` 单元证明；`flow/owner_claim.py` 因此明文写「**不新增 HTTP 端点** —— HTTP 凭据证明不了调用进程的 unit」；`src/shepherd/api/` 内没有任何 platform-admin 判定。

**定稿**：

- **override 入口唯一**：进程内 CLI（M6）
  `shepherd identity attribute set <uid> --key <key> (--value <json> | --clear) [--expected-revision N] --reason <text>`
  - 操作者判定**复用 `resolve_operator`**，与 `owner_claim._require_proven_admin` 同一判据：`kind == "admin"` ∧ `proven` ∧ `role == "platform-admin"`；不通过 ⇒ 拒（`platform_admin_required`，退出码 2）。
  - **没有 `--by`**：操作者 uid 由 `subjects.resolve_identity(operator.profile)` 解析；解析不确定 ⇒ fail closed（`operator_identity_unresolved`，退出码 3）。
  - `--reason` **必填**（缺 ⇒ `reason_required`）；trim 后非空、≤500 字符。
  - 该入口**恒为 override**（写 `override: true`）：管理员入口即 override 入口，不设第二个「管理员非 override」写法。
  - 仍要走字段活跃性（`unknown_field`）、类型 / 约束校验（`validate_and_encode`）、`--expected-revision`（如给）；进程内入口不写 HTTP 幂等账（无 `Idempotency-Key` 概念，与 owner claim 同口径），`request_id` 由 CLI 生成 `cli:<uuid4>` 以便与事件对齐。
- **HTTP 面不承认自称的管理员**：
  - `PUT /v1/identities/{uid}/attributes` 的 body 接受 `override`（JSON 布尔）与 `reason`，但 **`override: true` 一律 403 `platform_admin_required`** —— 不看调用者是谁、不看 profile、不读任何自述字段（`acting_as` 只有 `self` / `owner` / `agent:<uid>` 三个取值，**没有管理员维度**）。
  - `override` 缺省 `false`；`override: false` 时 `reason` 必须缺省或空串，非空 ⇒ 400 `invalid_argument`（`reason_without_override`）。
  - 因此普通 API 调用者**无法**获得「跳过优先级」的能力：它既不在 HTTP 分支里，也不在 scope 里，也没有 header 维度。
- **`managers` 档的管理员读**同理：HTTP 面证明不了 platform-admin ⇒ 读面 `managers` 在 HTTP 实际是「本人 / active owner」两通道；管理员读走进程内入口（CLI 输出 JSON）或运维直读。这是**刻意**口径，不假装 API 能证明管理员。

#### 9.3.5 写面不判可见性（与读面口径分离）

写权只由「principal 关系 / 集成 scope + 字段活跃 + `applies_to='identity'`」决定；`visibility` **只在读面裁剪**（与 §8.4 自动化写值不套用 `editable_roles_json` / `visibility` 同一纪律）。理由：`idp-sync` 的业务就是填 `managers` 可见的权威属性；若写面套可见性，同步 principal 会被自己的读权限卡死。
⇒ 结果：一个主体可能**写得进读不出**（`field_readonly` 只在真的无写权时出现）。`field_events` / `domain_events` 留痕可审计（§9.6）；M6 必须显式测这条（§9.8 场景「app 能写 `managers` 字段」）。

#### 9.3.6 字段判定（写面「可用性」）

| 情形 | 结果 |
|---|---|
| `key` 形态非法（空 / 不匹配 `^[a-z][a-z0-9_]{1,39}$`） | 400 `invalid_argument`（`invalid_field_key`） |
| 没有该 `key` 的活跃定义 | 400 `unknown_field`（`custom_field_not_found`） |
| 只有归档行 | 400 `unknown_field`（`field_archived`） |
| 活跃定义但 `applies_to != 'identity'` | 400 `unknown_field`（`applies_to_mismatch`） |

三者**同码** `unknown_field`（`details.reason` 只作日志 / 调试细分，不构成可区分的对外语义差）：属性路径只认 identity 词表，不泄漏 issue / task 字段名空间。归档字段不可写；归档前的历史值与事件仍可读（§2.4）。

### 9.4 `source` 覆盖 / 清除 / 冲突矩阵与 revision

优先级（M6 落常量 `flow/custom_fields.py::ATTRIBUTE_SOURCE_PRIORITY`）：`idp-sync(3) > manual(2) > api(1)`。

#### 9.4.1 判定表

| 当前状态 | 写者 source `Sc` | 动作 | 结果 |
|---|---|---|---|
| 无行（当前 revision 0） | 任意允许的 `Sc` | set | 行 `revision=1`、`source=Sc`、`field_events set`（old 空）、`identity.attribute_changed`（`cleared:false`） |
| 有行（值 `V`、源 `S`） | `Sc == S`，值相同 | set | **no-op**：`changed=false`、revision 不涨、不写任何事件 |
| 有行 | `Sc == S`，值不同 | set | `revision+1`、覆盖值、`source` 不变、事件 `set`（old `V` → new） |
| 有行 | `Sc > S`（高源覆盖低源） | set | `revision+1`、覆盖值、`source` 改写为 `Sc`、事件 `set` —— **值相同也照样 `revision+1` + 改写 source + 写事件** |
| 有行 | `Sc < S` | set | **409 `attribute_source_conflict`**（`details`: `field_key` / `current_source` / `attempted_source` / `action="set"`），**值相同也拒**（9.4.2） |
| 无行 | 任意允许的 `Sc` | clear（`value: null`） | **no-op**：`changed=false`（M3 口径，不写事件） |
| 有行 | `Sc >= S` | clear | 删 `field_values` 行；`field_events clear`（old 旧值、new 空、`value_revision`=旧+1）；`identity.attribute_changed`（`cleared:true`、`new_value:null`）；此后「当前 revision」= 0（下次 set 从 1 起，§6.3 同口径） |
| 有行 | `Sc < S` | clear | **409 `attribute_source_conflict`**（`action="clear"`） |
| 任意 | **override**（仅进程内，§9.3.4） | set / clear | **跳过**本表 `Sc` 与 `S` 的优先级两列；字段活跃 / key 形态 / 类型约束 / `expected_revisions` 照旧全文生效 |

#### 9.4.2 两条钉死口径

1. **「无变化」的判据是 `(value_json, source)` 二元组**，不是只看值（清除看行是否存在）。所以「同源同值」才 no-op；**高源覆盖低源即使值相同也是变更**（`revision+1`、source 改写、写事件）—— 否则 `idp-sync` 的权威永远落不进 `field_values.source`，下一步 `manual` 仍能覆盖它，优先级形同虚设。这是 §6.3「同值写入按无变化处理」在 identity 上的**精确化**（issue / task 的 `source` 不参与优先级，原口径不变）。
2. **低源写入一律 409，即使值相同**：若做成「值相同回 200 no-op、值不同回 409」，低源主体就得到一个「猜当前值」的预言机（200 / 409 二值即可逐字探测高源当前值）。fail-closed 拒绝，不提供取值侧信道。

#### 9.4.3 `expected_revisions`

- 请求可带 `expected_revisions: {key: N}`：出现某 key 时与当前 `field_values.revision`（无行 = 0）比对；不符 ⇒ **409 `version_conflict`**（`details`: `field_key` / `expected_revision` / `current_revision`），**整批原子回滚**。
- `expected_revisions` 的 key 必须出现在 `attributes` 内（否则 400 `invalid_argument` / `expected_revisions_key_not_in_values`，与 M3 同一 reason）；值必须是非负整数（`invalid_expected_revision`）。
- 冲突码用**既有** `version_conflict`（M3 同码）；契约里不新造 `revision_conflict` 这套第二词汇。

#### 9.4.4 校验顺序（定死；每步失败都整批零写入）

传输层（Content-Type / JSON 对象 / `Idempotency-Key` 必填）→ body 形状（`_normalize_attribute_batch`：`attributes` 非空对象、1..50 key、`override` 布尔、`reason` 规则、`expected_revisions` 形状）→ **幂等登记**（先于一切可变状态检查）→ 目标身份存在（404 `identity_not_found`）→ 写权与 `source` 推导（403）→ 字段可用性（400 `unknown_field`）→ `expected_revisions` 比对（409 `version_conflict`）→ source 优先级（409 `attribute_source_conflict`）→ 类型 / 约束校验（`validate_and_encode` **整批先跑完**，400）→ 写入（`(value_json, source)` 与当前行相同则跳过该 key）→ 幂等 finish。任一失败走 `fail(...)` 释放幂等占位（§7.5 同口径）。

#### 9.4.5 幂等

- `Idempotency-Key` **必填**（HTTP 面）：缺 ⇒ 400 `idempotency_key_required`。
- 幂等单元 = **整个 PUT 请求**；body hash 覆盖 `uid` + `attributes` + `expected_revisions` + `override` + `reason`（**不含**派生 source —— 它由 principal 推导，不来自 body）。
- 同 key 同体 ⇒ 返回首次结果（`changed` / `revision` 原样），**不重复写** `field_values` / `field_events` / `domain_events`。
- 同 key 不同体 ⇒ 409 `idempotency_mismatch`。
- 失败（任何 4xx）**不占键**：占位删除，同 key 修正后可重试。
- TTL 沿用 `idempotency` 表现有 `TTL_SECONDS`；批量请求以整批为一个幂等单元，不做逐字段幂等（§7.5）。
- CLI（进程内 override 入口）不写幂等账（无 `Idempotency-Key` 概念）。

### 9.5 API 契约（草案 · 已登记 `docs/contracts/api-v1.yaml`；本卡不写实现代码）

**1 条 path / 2 个操作**（`GET` + `PUT`），与 §7.3 的值族同形不同面；不设 `DELETE`（清除 = `value: null`，一个语义一个写法，与 §8.4 `set_custom_field` 的 `value: null` 一致）。

#### 9.5.1 `GET /v1/identities/{uid}/attributes`

- 鉴权：**任意已认证主体**（与 `GET /v1/identities/{uid}` 同级：不按项目 / kind 裁剪，裁剪在可见性层 §9.2）。
- 200：

```json
{
  "uid": "<规范化 uid；不可规范化时为原样输入>",
  "attributes": {
    "<key>": {"value": "<decoded>", "revision": 1, "value_type": "string",
              "source": "manual", "updated_at_ms": 1798363782000}
  }
}
```

- 只含**有值且对调用者可见**的字段，按 `key` 升序；无值 / 不可见 / 已归档 / 非 identity 字段**不出现**。
- 未知 uid / 畸形 uid ⇒ **200** + `attributes: {}`（按缺失，不 404）。
- 401 `unauthorized`（未认证）。无 404。

#### 9.5.2 `PUT /v1/identities/{uid}/attributes`

请求体（闭集 `attributes` / `expected_revisions` / `override` / `reason`；未知键 ⇒ 400 `invalid_argument` / `unknown_body_field`）：

```json
{
  "attributes": {"<key>": "<value|null>"},
  "expected_revisions": {"<key>": 3},
  "override": false,
  "reason": ""
}
```

- `attributes`：必填、非空对象、1..50 个 key（`field_values.VALUE_BATCH_LIMIT`）；**`value: null` = 清除**。
- `override` / `reason`：见 §9.3.4（HTTP 面 `override: true` ⇒ 403）。
- 200：

```json
{"attributes": {"<key>": {"value": "<decoded|null>", "revision": 4, "changed": true}}, "changed": true}
```

  - `attributes` 的 key 集 **== 请求的 key 集**（按 key 升序）；**不回显**其它属性、不回显目录（调用者已经给了值，回显其它字段只会重造一次读面裁剪）。
  - 清除时 `revision` = 旧 revision + 1（M3 §6.3 同口径：只记在响应与事件里；行已删 ⇒ 之后的当前 revision 是 0）。
  - `changed`：任一 key 有变更即 `true`；同源同值 / 清空无值字段 ⇒ `false`。
- **整批原子**：任一 key 失败（字段 / 权限 / 冲突 / 类型）⇒ 整笔 0 行写入（`field_values` / `field_events` / `domain_events` / revision 全不变）。必须整批校验通过后才进写库循环（同 M3 `commands._store_field_values` 的纪律）。
- **与 `PATCH /v1/identities/{uid}` 的边界（昵称不动）**：`PATCH /v1/identities/{uid}` 仍是昵称专用（body 白名单 `nickname`、写 `identities.nickname`、#386 权限），**不接受** `attributes`；`PUT .../attributes` **不碰** `identities` 表（不写 `nickname` / `display_name` / `handle` / `status`）。两个端点互不代管、不合并。

#### 9.5.3 错误码闭集（契约登记）

| HTTP | code | `details.reason`（闭集） |
|---|---|---|
| 400 | `unknown_field` | `custom_field_not_found` / `field_archived` / `applies_to_mismatch`（**对外同码**，§9.3.6） |
| 400 | `field_type_mismatch` | 复用 `custom_fields.validate_and_encode`（details 带 `field_key` / `value_type`） |
| 400 | `field_value_not_allowed` | 枚举外 / `disabled` 选项 / 约束不满足（同 `validate_and_encode`） |
| 400 | `invalid_argument` | `unknown_body_field` / `attributes_required` / `attributes_not_object` / `too_many_attributes` / `invalid_field_key` / `override_not_boolean` / `reason_without_override` / `reason_not_string` / `reason_too_long` / `expected_revisions_not_object` / `expected_revisions_key_not_in_values` / `invalid_expected_revision` |
| 400 | `idempotency_key_required` | —（缺 `Idempotency-Key`） |
| 403 | `field_readonly` | `identity_attribute_forbidden` / `identity_attributes_scope_required` |
| 403 | `platform_admin_required` | —（HTTP 面 `override: true`） |
| 404 | `identity_not_found` | —（写面：目标不在账本 / uid 形状不合格） |
| 409 | `version_conflict` | `version_conflict`（`field_key` / `expected_revision` / `current_revision`） |
| 409 | `attribute_source_conflict` | `attribute_source_conflict`（`field_key` / `current_source` / `attempted_source` / `action` ∈ `set` / `clear`） |
| 409 | `idempotency_mismatch` | —（同 key 不同体） |

新进契约 `Error.code` enum 的只有两个：`attribute_source_conflict`（`flow/custom_fields.py::ATTRIBUTE_SOURCE_CONFLICT` 已是常量）与 `platform_admin_required`（与 `flow/owner_claim.py::CODE_PLATFORM_ADMIN_REQUIRED` 同名）。M6 把它们补进 `api/errors.py::ENVELOPE_CODES`。

#### 9.5.4 契约状态与门禁

- 本卡把这条 path 的**契约草案**写进 `docs/contracts/api-v1.yaml`，并按仓内既有「契约先行 → 待实现账本」机制登记：`api/app.py` 的 `_PENDING_WRITE_ROUTES` / `_PENDING_READ_ROUTES` + `tests/test_api_contract_conformance.py` 的 `PENDING_WRITE_OPS` / `HANDLERS` / `SAMPLES`（契约里有、实现里还没有的操作 ⇒ 稳定 501 `not_implemented`，`details.operation` 点名 handler，鉴权仍先于一切）。**本卡不写实现代码**；M6 落 handler 时同批销账（移出 pending、进 `_IMPLEMENTED_WRITE_ROUTES` / `_WRITE_HANDLERS`）。
- 门禁：`scripts/check-docs.sh .`、`tests/test_api_contract_conformance.py`、`scripts/gen-config-table.py --check`、`scripts/prepush-redline-check.sh`。

### 9.6 事件 / 审计

- **`field_events`（append-only，同一事务）**：`entity_type='identity'`、`entity_id=uid`、`action ∈ {set, clear}`、`old_value_json` / `new_value_json`（稳定编码；clear 的 `new_value_json=''`）、`source`（`manual|api|idp-sync`）、`actor_uid=subject.uid`、`actor_kind=subject.kind`、`request_id`。写入复用 `commands._field_event_append`。`field_events` **没有** `override` / `reason` 列（068 不为审计字段加列，不建 069）。
- **`domain_events`（同一事务）**：action `identity.attribute_changed`，`resource_type='identity'`、`resource_id=uid`、**`project_id=''`**（全局资源，不挂项目 ⇒ 不出现在 `GET /v1/projects/{projectId}/events` 的项目流里，也不随项目删除消失）。payload（钉死）：

```json
{
  "field_id": "fld_…", "field_key": "<key>", "value_type": "string",
  "old_value": null, "new_value": "…",
  "value_revision": 1, "cleared": false,
  "source": "manual", "request_id": "req_…",
  "override": false, "reason": ""
}
```

  - 与 §8.1 的两条值事件**同一套字段名**：`old_value` / `new_value`（本节初稿的 `old` / `new` 作废 —— 三族值事件一个词表）、`cleared`、`value_revision`、`source`、`request_id`、`field_id`、`field_key`、`value_type`。
  - `override: true` 的写事件**另外**带 `operator_profile` / `operator_unit` / `operator_proven` / `operator_proof`（与 `owner.breakglass_claimed` 同名字段），`reason` 为管理员给的理由（trim 后 ≤500）。
  - 批量：每个**发生变化**的 key 一条（按 key 升序），同一 `request_id`；no-op 的 key 不写。
  - actor 列：`actor_uid = subject.audit_uid`（代理调用记真实操作者）、`actor_agent`、`on_behalf = subject.owner_uid`（走 `_emit` 现成口径）。
- **不进 0.7.1 automation trigger 目录（钉死）**：`automation_events.EVENT_TYPES` **不登记** `identity.attribute_changed` ⇒ 规则保存期不能以它作 trigger（按现有 `unknown_event` 类拒绝）、runner 运行期不匹配、identity 值写入**不触发**任何规则；自动化条件路径也只有 `issue.custom_fields.*` / `task.custom_fields.*`（`field_enabled()` 对 identity 恒 `False`、`applies_to` 错配同口径）。`identity.app_scope_changed`（§9.3.3）同口径不进目录。
- **谁可读**：`override` / `reason` 与全部审计事实只在 `domain_events.payload_json`；**本版不新增** identity 属性历史 HTTP 端点（#442 控制台提出需求时再补，语义同 §7.3 的 `history` 但可见性按 §9.2）；普通调用者经任何读面都**看不到** `override` / `reason` / 事件；运维与平台管理员直读 flow.db 事件流水。

### 9.7 迁移（结论：**不新增**，069 不占号）

逐条核对 068 已足（M6 只写代码与测试，不动 schema）：

- `field_values`：`entity_type CHECK IN ('issue','task','identity')` ✓、`source CHECK IN ('manual','automation','api','idp-sync')` ✓、`PRIMARY KEY (field_id, entity_type, entity_id)` ✓、索引 `idx_field_values_entity (entity_type, entity_id)` ✓（identity 读面 `entity_type='identity' AND entity_id IN (…)` 走它）。
- `field_events`：`entity_type CHECK IN (…, 'identity', 'field')` ✓、`source` 同 ✓、索引 `(entity_type, entity_id, created_at_ms)` ✓、append-only 触发器 ✓。
- `field_defs`：`applies_to CHECK IN (…, 'identity')` ✓、`visibility CHECK IN ('project','managers','public')` ✓（`public` 仅 identity 由写侧 M1 强制）。
- 无 `project_id` 列 ⇒ identity 值与项目删除天然解耦（`delete_project` 只按 `entity_type IN ('issue','task')` 清值，identity 值与事件保留，M1 / M2 已测）。
- 无 `reason` / `override` 列需求（审计字段落 `domain_events.payload_json`）⇒ 不出 069。若 M6 实现时发现确实需要新索引（例如按 `entity_id` 反查 identity 值的新形状），先在本节登记再申请号，不预先占号。

### 9.8 M6 实施验收清单（已落地）

**M6 已落地（2026-12-27，基于 `main = e4d9522d`）**：实现见 `src/shepherd/flow/identity_attributes.py`（可见性 / owner 判据 / source 推导 / 读 / 写）、`flow/commands.py::set_identity_attributes` / `set_identity_app_scopes`、API 两条路由（契约已销账，无 501 占位）、CLI `shepherd identity attribute set` / `shepherd identity app-scope set`、投影 / `resolve` 恒定键 `attributes`、`tests/test_identity_attributes.py`；无迁移 069。

**实现面**：

1. `flow/identity_attributes.py`（新）：判据唯一入口 —— `is_identity_owner(...)`（与 #386 昵称判据合并成一处，`api/app.py::_update_identity_nickname` 改为调用它）、`visible_identity_fields(...)`、`read_attributes(...)`、`write_attributes(...)`、常量 `SCOPE_WRITE` / `SCOPE_SYNC` / `ATTRIBUTE_SOURCE_PRIORITY` / `IDENTITY_APP_SCOPES`。
2. `commands.set_identity_attributes(credential, *, uid, attributes, expected_revisions, override, reason, request_id, idempotency_key, conn/path, now_ms)`：单一写命令（HTTP handler 与 CLI 共用）；顺序与原子性按 §9.4.4；复用 `validate_and_encode`（不改校验）、`_field_event_append`、`_emit`、`_idem_guard` / `_idem_finish`。
3. GET 面读函数：一次定义读 + 一次取值读 + 至多一次共享项目读（§9.2.3）。
4. API：`GET /v1/identities/{uid}/attributes`（读侧鉴权同 `identity_detail`）与 `PUT ...`（写侧 `RouteSpec(..., body_required=True)` + `_WRITE_HANDLERS`）；`override: true` ⇒ 403 `platform_admin_required`（HTTP handler **恒传** `override=False` 给命令层）；`api/errors.py` 补 `attribute_source_conflict` / `platform_admin_required` 进 `ENVELOPE_CODES`。
5. `_identity_projections`：加恒定键 `attributes: {key: value}`（`exists:false` 最小投影也 `{}`）；`resolve` 批量一次取值（§9.2.2 批量 SQL；用 `conn.set_trace_callback` 计数断言不随 uid 数增长，口径同 `tests/test_api_identity_owner_nickname.py`）。
6. CLI：`shepherd identity attribute set …`（override 入口，证明复用 `resolve_operator` + 与 `_require_proven_admin` 同判据）与 `shepherd identity app-scope set …`（写 `app_profiles.scopes` + 审计 `identity.app_scope_changed`）。
7. 既有实现回归（**无需改代码**，但要断言）：`applies_to='identity'` 定义创建（M1 不变量：`required_at` 非 `none` 拒、issue 字段 `public` 拒）、`PUT .../fields/selection` 引用 identity key ⇒ 400 `field_not_project_selectable`、`GET /v1/projects/{id}/fields` 不列 identity 字段、删项目保留 identity 值。
8. 需**同步更新**的既有断言（形状断言，可预期）：`tests/test_api_contract_conformance.py::test_identity_resolve_is_a_read_route_with_owner_projection`、`tests/test_api_identity_owner_surface.py`（逐字投影的两处）补 `"attributes": {}`。
9. 契约销账：移出 `_PENDING_*` / `PENDING_WRITE_OPS` / `HANDLERS` / `SAMPLES`，进 `_IMPLEMENTED_WRITE_ROUTES` 与 `IMPLEMENTED_SAMPLES`；实现若与本契约草案有偏差，同批改契约（**以本节语义为准**，不许反向：改实现去迁就草稿字面）。

**`tests/test_identity_attributes.py` 场景清单**（至少这些，名字即判据）：

- 定义与边界：identity 字段创建（`visibility` 缺省 `project`、`public` 合法、`required_at != none` ⇒ 400 `invalid_field_definition`）；issue 字段 `public` ⇒ 400；`field_not_project_selectable` 回归；identity 字段不进 `required_at` 守卫；`editable_roles_json` 对 identity 无效。
- 可见性：`public` 任意已认证可读 / 未认证 401；`project` 共享项目（双方 active）可读、单方 revoked 不可读、无共享项目不可读、`role` 不参与、`selection_mode='all'` 项目**不**授予可见性；`managers` 本人可读、active owner 可读、项目 owner / maintainer **不可**读、owner 撤销后不可读；不可见字段在 GET / 投影 / resolve 三面**同样缺失**且形状不因可见性变化；未知 / 畸形 uid ⇒ GET 200 + `{}`，投影 `exists:false` + `{}`。
- 写权与 source：本人 human ⇒ `manual`；agent 本人 ⇒ `manual`；active owner 写自己 agent ⇒ `manual`；无关系 human（含项目 owner / maintainer）⇒ 403 `field_readonly`；`acting_as: owner` 的智能体写 owner 身份 ⇒ 403；app 无 scope ⇒ 403、只有 write ⇒ `api`、有 sync ⇒ `idp-sync`、两者都有 ⇒ `idp-sync`；app 能写 `managers` 字段（写面不判可见性）且随后读不到。
- 字段判定与类型：不存在 / 归档 / 非 identity 字段 ⇒ 400 `unknown_field`（三者同码）；`field_type_mismatch`；`field_value_not_allowed`（枚举外 / disabled / 超长）；`value: null` 清除；清空无值字段 ⇒ `changed=false` 无事件。
- source 冲突：`idp-sync` 值被 `manual` / `api` 覆盖或清除 ⇒ 409 `attribute_source_conflict`（**值相同也 409**）；`manual` 值被 `api` 覆盖 ⇒ 409；`manual` 覆盖 `api` ⇒ 200、`source` 改 `manual`、`revision+1`；高源覆盖低源值相同也 `revision+1` + 写事件；同源同值 no-op；清除后当前 revision 归 0、再 set 从 1 起。
- override / 管理员：HTTP `override: true` ⇒ 403 `platform_admin_required`（任何凭据 / 带 reason 都一样）；`override: false` + 非空 `reason` ⇒ 400 `reason_without_override`；CLI 非管理员 profile / 无 unit 证明 ⇒ 拒；CLI 通过 ⇒ 可覆盖 `idp-sync` 值、`override: true` + `reason` + operator 证明字段进 `domain_events.payload_json`、`source` 仍 `manual`；CLI 缺 `--reason` ⇒ `reason_required`；CLI 仍校验字段活跃与类型。
- revision / 幂等 / 原子 / 并发：`expected_revisions` 不符 409 `version_conflict`（整批不写）；`expected_revisions` 的 key 不在 `attributes` ⇒ 400；缺 `Idempotency-Key` ⇒ 400；同 key 同体重放 ⇒ 首次结果且事件不重复；同 key 不同体 ⇒ 409 `idempotency_mismatch`；失败不占键（同 key 修正后重试成功）；批量第 2 个 key 失败 ⇒ 第 1 个 key 的值 / revision / 事件全不变；两写者按 `expected_revisions` 串行化（A 读 3、B 写 4、A 带 3 ⇒ 409）。
- 事件 / 审计：`identity.attribute_changed` 的 `resource_type` / `resource_id` / `project_id=''` / payload 键集精确（`field_id` / `field_key` / `value_type` / `old_value` / `new_value` / `value_revision` / `cleared` / `source` / `request_id` / `override` / `reason`）；批量一 key 一条、按 key 升序、同 `request_id`；`field_events` 行 `entity_type='identity'` / `action` / `source` / `actor_uid` / `actor_kind` / `request_id`；append-only 触发器仍拦 UPDATE / DELETE；`identity.attribute_changed` **不在** `automation_events.EVENT_TYPES`，以它作 trigger 的规则保存被拒、运行期不触发；identity 事件不出现在 `GET /v1/projects/{projectId}/events`；删项目不动 identity 值与事件。
- 投影 / 批量：`GET /v1/identities/{uid}` 与 `resolve` 恒带 `attributes`（只 `{key: value}`、无元数据）；`resolve` 批量 SQL 计数不随 uid 数增长；`managers` 字段在投影里对 owner 有、对他人无。

---

## 十、交付拆解（0.7.1）

| 里程碑 | 内容 | 依赖 |
|---|---|---|
| D1 设计修订（文档） | 本文 v3 + [事件自动化](event-automation.md) selection-aware 修订 + [工作项状态与角色](work-item-status-and-roles.md) 全局字段配置权限一句 + ADR / README | D1 评审通过 |
| M1 Schema / 类型核心 | 迁移 068（五表 + `field_values.source`）；legacy `project_field_defs` 按 key 全局合并 / 冲突 fail-closed + 项目选择回填；`flow/custom_fields.py` 11 类型校验 / 编码；选择表登记 / 清理；类型 / 迁移测试 | D1 |
| M2 全局定义 + 项目选择 API | `/v1/custom-fields` 全局 CRUD / 归档；`GET /v1/projects/{id}/fields` 选择视图；`PUT .../fields/selection`（mode / field_keys / reason / If-Match / 幂等、`field_in_use`、key 校验、label 唯一冲突 `field_label_conflict`）；字段 usage API（引用 / 值计数）与 `mode=all` 影响预警（切 `all` 或排除字段前提示受影响项目与存量值）；`flow/field_selection.py` 单一读真源；契约与测试。**已落地口径**：6 条 path / 8 个操作（目录 / 单条 / usage / 原 archive / 项目字段视图 / 选择写面）；上限 `CUSTOM_FIELD_LIMIT = 200` 与 `SELECTION_FIELD_KEYS_LIMIT = 200`（§6.5 指向契约）；定义写错误码 `field_key_immutable` / `field_type_locked` / `field_entities_in_use` / `field_option_in_use` / `field_value_in_use` / `field_label_conflict` / `all_projects_impact_requires_ack`，`unknown_field` 定义面 404、选择面 400；`acknowledge_all_projects` 缺省 `false` 且必须 JSON 布尔（§5.1）；归档跨全部项目扫描（坏 JSON fail-closed → `automation_reference_scan_failed`）、受影响项目 = 有明细的 selected 项目 ∪ 所有 `mode=all` 项目（§6.1）；四写命令幂等登记先于可变状态检查（§7.5）；删项目清理测试（§2.5） | M1 |
| M3 值 API / 读模型 / `required_at` | 全局 + 项目选择校验；值读写 / 清除 / history；详情 / 列表 `include=fields`；`required_at` 只对已选字段；权限 / 批量 / 幂等 / `expected_revisions`。**已落地口径**：`flow/field_values.py` 值服务门面（`read_values` / `write_values` / `clear_value` / `history` / `missing_required`）；6 path / 8 操作（issue / task 的 fields GET + PATCH、fields/{key} DELETE、fields/{key}/history GET）；错误码 `field_not_selected_in_project`（可见但已归档 / 未选 / `applies_to` 错配统一 400）与 `unknown_field`（不存在 / 不可见同码，先判可见性，防侧信道）、`field_required`（`details.missing_fields`）、`field_readonly`（403）、`field_type_mismatch`、`field_value_not_allowed`（含 `null` 拒绝）；`DELETE` = 删行、当前 revision 归 0、事件 `value_revision` 记旧 + 1；详情默认 `fields`（Issue 与 `tasks[]`），列表默认无、`include=fields` 才带；`summary_fields` 不做；Task 只应用 `required_at=create`；M3 只写 `field_events` / `domain_events`，不做自动化触发 / 投影 / 事件目录 | M2 |
| M4 事件 / 自动化 / doctor | 值事件 / 定义事件 / 选择事件；catalog；`custom_fields` 投影按 selection；refs / doctor F3 / F6（按项目 + 实体）；`set_custom_field`；全局归档冲突跨项目；selection 收窄 `unavailable_references`。**M4a 已落地**：两条值事件进目录并可触发、selection-aware 投影（`applies_to` / 项目选择 / `visibility=managers` / fail-closed）、refs / 规则保存 / doctor F6 切全局 `field_defs`（含字面量校验）、全局归档跨项目 409（`rule_ids` + `project_ids`）、选择收窄读面提示 + 运行期 fail-closed。**M4b 已落地**：`set_custom_field` 动作保存 / 执行（`automation_actions` 第 7 项、`automation_refs` 落点实体推导 + literal 校验、`automation_exec` / `plan_action`）、自动化命令层 `set_issue_custom_field` / `set_task_custom_field`（同事务 + 运行期再校验 + `source='automation'` + `automation:<rule_id>` actor）、`automation_principal` 窄白名单（`issue:set_custom_field` / `task:set_custom_field`，不套用 `editable_roles_json`）；refs / 归档扫描 / doctor F6 对动作 `field_key` 全链路生效 | M3 |
| M5 过滤 / 排序 | `field.<key>` 过滤 + 数值 / 时间排序 + cursor scope，只对已选字段；未选字段稳定错误。**已落地口径**：`flow/field_query.py`（`parse_filters` / `parse_sort` / `build_plan` / `sort_keyset_sql`；操作符闭集复用 `CUSTOM_FIELD_OPERATORS`、规范化复用 `canonical_filter_value`、可用性复用 `field_values.usable_field`）；`_paging_params(..., extra=("include","sort"), prefixes=("field.",))`；过滤 AND、`in` 逗号或重复参数、`contains` 文本子串 / `multi_enum` `json_each`、`exists` 不泄露可见性；排序仅可排序类型 + `NULLS LAST` + `id` 次键 + keyset `(has_value, sort_value, id)`；cursor scope 追加 `fq`（规范化过滤指纹）+ `so`（排序指纹）+ `sr`（`project_field_selections.revision`），无字段参数时 scope 与 SQL 一字不改。读面只有 Issue 列表（契约无 Task 列表读端点） | M3 |
| M6 #442 | identity attributes 读 / 写 / 可见性 / source / 事件。**M6 已落地**：**Stage 2 设计定稿（D2）口径见 §九**（本行为索引，冲突以 §9 为准）：`flow/identity_attributes.py` 唯一判据（可见性三档 + owner 关系 + app scopes）；`GET` / `PUT /v1/identities/{uid}/attributes`（契约已销账，**1 path / 2 操作**进实现账本，无 501 占位）；`source` 由 principal 推导（`app_profiles.scopes` 的 `identity:attributes:sync` ⇒ `idp-sync`、`identity:attributes:write` ⇒ `api`、本人 / active owner ⇒ `manual`）；`idp-sync(3) > manual(2) > api(1)` 覆盖优先级 + 低源 409 `attribute_source_conflict`（同值也 409）；override 只在进程内 CLI（HTTP `override: true` ⇒ 403 `platform_admin_required`）；恒定键 `attributes` 进 `GET /v1/identities/{uid}` 与 `resolve` 投影（批量不 N+1）；`identity.attribute_changed`（`project_id=''`、`override` / `reason` / operator 证明字段、不进 trigger 目录）；**无新迁移（§9.7 逐条核对，069 不占号）**；验收清单见 §9.8 | M4 |

每个里程碑一个**单 commit 线性 PR**（rebase-only）、契约 / 文档 / 测试随 PR；CI 16/16；不建 tag、不改版本号 / CHANGELOG（版本号与 CHANGELOG 由发布准备单独处理）。

---

## 十一、验收标准

- 五表模型落库（迁移 068 与 `ensure_schema()` 同构）；`field_defs` 无 `project_id`、`key` 全局唯一（仅未归档行）。
- **默认 opt-in**：项目无选择头行 ⇒ 一个 Issue / Task 字段都不启用；新建全局字段不突袭任何 `selected` 项目、自动加入 `mode=all` 项目；`mode=all` 是显式全量。
- 项目选择：`GET /v1/projects/{id}/fields` 给 `selection` + 逐项 `selected` / `available` / `reason` + `unavailable_references`，`identity` 字段不出现；`PUT .../selection` 校验（mode / keys / unknown / identity 不可选）、`field_in_use` 移除保护、同值 `changed=false`、`If-Match` 409；变更写 `field.project_selection_changed`。
- 11 类型校验正反例齐全（含 NaN / Infinity、枚举外值、超长文本、类型锁、`key` 不可变、归档字段拒写）；未选字段写 / 过滤 / 排序稳定错误 `field_not_selected_in_project`。
- `required_at` 在 `create` / `start` / `resolve` / `confirm` 四个 effect 点生效；只对已选字段；历史数据不追溯；管理员状态纠错不被阻断；失败整笔回滚且带 `details.missing_fields`。
- 字段值详情默认带、列表默认不带 / `include=fields` 才带（都只含已选且可见字段）；`visibility=managers` 字段对非管理者不可见（含过滤 / 排序侧信道）。
- 批量写原子；`Idempotency-Key` 重放不写第二条事件；`expected_revisions` 冲突 409（带 `field_key`）。
- `source` 落库四值闭集 + 按实体类型可用的来源；identity 优先级 `idp-sync > manual > api`、低优先级覆盖 409 `attribute_source_conflict`（**值相同也 409** —— 不做取值预言机）、`platform-admin` override 需 reason / audit 且**只在进程内 CLI**（HTTP `override: true` ⇒ 403 `platform_admin_required`）；`identity.attribute_changed` 不进 trigger 目录。§9.8 的 `tests/test_identity_attributes.py` 场景清单即本条的验收粒度。
- 数值 / 日期字段升序 / 降序排序正确、缺失值最后、cursor 稳定（含选择版本指纹）；文本 / 多选 `contains` 正确；过滤 + 排序 + 分页 scope 不串。
- `issue.custom_fields.<key>` 与 `task.custom_fields.<key>` 条件在真实取值上求值正确（各只认 `applies_to` 覆盖本实体且**本项目已选择**的字段，错配 / 未选按未启用 / 缺失）；值变更写 `issue.custom_field_changed` / `task.custom_field_changed`（带 `source`）且可触发规则；`set_custom_field` 走命令层、可写、`value: null` 清除、`source='automation'`；全局字段归档跨全部项目扫描引用 ⇒ 409 `automation_reference_conflict`（`rule_ids` + `project_ids`）；选择收窄不自动禁规则、doctor / `unavailable_references` 点名、运行期 fail-closed。
- 删项目无孤儿行（清选择 + 本项目工作项值，identity 值不动）；legacy 映射按 key 全局合并、冲突 fail-closed 报 key / 项目且升级停止；红线检查 / 文档检查 / `gen-config-table --check` 通过。

---

## 十二、风险与边界

- **默认差异必须明示**：角色选择缺省 `all`；字段选择缺省 `selected` 空。不要沿用角色默认导致全局必填字段突袭所有项目。
- **全局定义 vs 项目差异**：0.7.1 不做 per-project 覆盖（`required_at` / `visibility` / `editable_roles_json` 都是全局定义属性）；项目只选字段。若将来需要 Jira context 式差异，另立设计引入 context / override，不在本版偷偷塞进 selection items。
- **legacy 冲突 fail-closed**：旧 `project_field_defs` 同 key 语义冲突不自动合并；旧表无值，升级前清理即可；升级停止会把「静默丢定义」换成「显式要人先清表」。
- **选择与规则引用**：收窄选择不自动禁规则；`unavailable_references` / doctor 提示 + 运行期 fail-closed；全局归档才强制 409 冲突（跨项目扫描，附 `project_ids`）。
- **identity source 权限**：低优先级不能覆盖高优先级；`platform-admin` override 必须留 reason / audit；不要把项目角色带进全局身份写权限。
- **删项目清理**：issue / task 的 `field_values` 属于项目数据 —— 项目删除要清对应工作项的字段值与选择；identity 值全局不随项目删除。M1 / M2 要写删项目测试。
- **SQLite 的 JSON 查询能力有限**：过滤 / 排序走类型化索引列（`value_num` / `value_text`），不靠字符串比较；`multi_enum` 先走 JSON1 `json_each(value_json)`，性能不足时再引入 item 表，v3 不预建第二套真源。
- **字段数量失控**：全局活跃字段定义 ≤ 200；单次批量写 ≤ 50。
- **类型变更**：有值即锁类型；迁移用新字段，不原地改类型。
- **权限粒度**：字段级权限只在项目角色之上收窄，不引入新的全局角色，否则出现第二套授权模型；定义管理复用 `workflow:manage`，选择管理复用 `workflow:manage` + 项目角色。
- **旧表兼容**：旧表不建同名只读视图；写入路径全部走新表；旧表在一个大版本后删除。
- **侧信道**：`visibility=managers` 在投影、过滤、排序、错误码四个面都按「不存在」处理；响应耗时差异不在本版范围。`field_not_selected_in_project` 只在该字段对调用者可见时才可能出现（不可见字段先按 `unknown_field` / 缺失）。

---

## 十三、验证

规划随 M1–M6 落地的测试（本文不承诺未落地的测试文件）：

- `tests/test_custom_fields_schema.py` —— 迁移 068 五表与 `ensure_schema()` DDL 逐字同构、幂等、`schema_flags.custom_fields_v1`、触发器 append-only、legacy 按 key 全局合并 + 项目选择回填、冲突 fail-closed、删项目级联（选择 + 工作项值，identity 值保留）。
- `tests/test_custom_fields_types.py` —— 11 类型编码 / 校验正反例与错误码、`validate_and_encode` 单一入口、`field_type_locked` / `field_key_immutable` / `field_entities_in_use`、`source` 闭集与按实体类型的可用来源。
- `tests/test_custom_fields_api.py` —— 全局定义 CRUD / 归档（跨项目引用 409）、项目选择读面（`selection` / `fields` 逐项 / `unavailable_references`）与写面（mode / keys / `field_in_use` / `If-Match` / 同值 `changed=false` / 事件）、默认 opt-in 与 `mode=all`、值读写 / 清除 / history、`Idempotency-Key` 重放、`expected_revisions`、可见性与读模型、未选字段稳定错误。
- `tests/test_custom_fields_query.py` —— 过滤 / 排序 / 缺失值最后 / cursor scope（含选择版本指纹）/ 未选字段 400 / 非管理者 `unknown_field` 侧信道。
- `tests/test_custom_fields_automation.py` —— `custom_fields` 投影（issue / task 两份，只含 `applies_to` 覆盖该实体**且本项目已选择**的字段；缺失 / 归档 / 未选 / 读失败 fail-closed）、两个值事件（含 `source`）、`set_custom_field`（含 `applies_to` 与已选校验、`value: null` 清除、`source='automation'`）、refs / doctor F6 切新表并按项目 + 实体类型校验、全局归档跨项目冲突 409、选择收窄 → `unavailable_references` / doctor 点名 / 运行期 fail-closed；**Task 条件投影与 `applies_to` 错配**：Task 字段经 `task.custom_fields.<key>` 求值正确、issue 字段被 `task.custom_fields.<key>` 引用应不启用（保存期 `automation_rule_invalid`，运行期 fail-closed），引用扫描覆盖两种前缀（`issue.custom_fields.*` / `task.custom_fields.*`）+ 动作 `field_key`。
- `tests/test_identity_attributes.py`（M6）—— identity 字段全局定义 / 不参与项目选择 / 可见性 `public|project|managers`（判定矩阵 §9.2：共享项目 SQL、`role` 不参与、`selection_mode='all'` 不授予、不可见按缺失）/ 写权限 × `source` 推导（§9.3.2：本人、active owner、`app_profiles.scopes` 两个 scope、app 写得进读不出）/ `source` 覆盖 / 清除 / 冲突矩阵与 revision（§9.4：同源同值 no-op、高源覆盖低源同值也 `revision+1`、低源同值也 409 `attribute_source_conflict`）/ `expected_revisions` / 幂等 / 整批原子 / `platform-admin` override 审计（HTTP `override: true` ⇒ 403 `platform_admin_required`；CLI 进程内 override + `reason` + operator 证明进 payload）/ `required_at` 强制 `none` / `identity.attribute_changed`（`project_id=''`、payload 键集、不进 trigger 目录）/ 投影与 `resolve` 批量不 N+1 —— 完整场景清单见 §9.8。

文档与配置门禁（当前可跑）：

```bash
bash scripts/check-docs.sh .
python scripts/gen-config-table.py --check
```

---

## 十四、与旧草案的差异（v2 → v3）

- **定义提升为全局目录**：`field_defs` 去掉 `project_id`，唯一索引改为 `UNIQUE(key) WHERE archived_at_ms IS NULL`；取代 v2 的「每项目一份字段词表」。
- **新增项目选择层**：`project_field_selections`（`project_id` PK、`selection_mode` 默认 `selected`、`updated_by` / `updated_at_ms` / `revision`）+ `project_field_selection_items`（`(project_id, field_id)` PK、`selected_by` / `selected_at_ms`、索引 `field_id`）；五表模型（v2 三表）。**默认与角色选择相反**：字段无头行 = 空（opt-in），角色无头行 = all。
- **取消项目内定义 CRUD**：`POST/PATCH /v1/projects/{projectId}/fields` 取消；定义走全局 `/v1/custom-fields`（含 archive）；`GET /v1/projects/{projectId}/fields` 变为选择视图；新增 `PUT /v1/projects/{projectId}/fields/selection`（`mode` / `field_keys` / `reason`、`If-Match`、`field_in_use` 移除保护、automation 引用只暴露不阻止）。
- **legacy 迁移改为按 key 全局合并**：同 key 语义冲突 fail-closed（报冲突 key / 项目、升级停止）；有旧行的项目回填 selection 头行 `selected` + 明细；旧表保留只读、不建 view。
- **`field_values` 新增 `source`**（`manual|automation|api|idp-sync`）；`field_events` 明确定义事件 `entity_type='field'` / `entity_id=field_id`；新增 `field.def_*`（定义）与 `field.project_selection_changed`（选择）审计事件（均不进 trigger 目录）。
- **自动化 selection-aware**：投影按「项目选择 + `applies_to`」；`custom_field_enabled(project_id, key, entity_type)`；规则保存 / 运行期都校验已选；全局字段归档跨**全部项目**扫描规则；选择收窄不自动禁规则（`unavailable_references` / doctor / 运行期 fail-closed）；`set_custom_field` 校验已选并写 `source='automation'`。
- **#442 决策落地**（v2 的三项待拍板收口）：identity 字段全局定义、不参与项目选择；visibility `public|project|managers`（默认 `project`，`public` 仅 identity）；值写 owner / `platform-admin` / 同步 principal；`source` 优先级 `idp-sync > manual > api`（低覆盖 409、admin override 留 reason / audit）；`required_at` 强制 `none`；`identity.attribute_changed` 不进 trigger；预计不需要迁移 069。
- **里程碑**：v2 的 D0 → M1–M6 改为 **D1（文档修订）→ M1–M6**（M1 加 legacy 全局合并 / 冲突与选择回填；M2 改为全局定义 + 项目选择 API；M5 过滤 / 排序只对已选字段）。
- **上限口径**：活跃字段定义上限从「每项目 ≤ 50」改为「全局 ≤ 200」（M2 契约登记）。
