# 自定义字段（Custom Fields）· v2

> 面向读者：内核贡献者、API 实现者、项目配置界面开发者
> 前置阅读：[术语表](glossary.md)、[工作项状态与角色](work-item-status-and-roles.md)、[事件自动化](event-automation.md)、[对外接口与状态完整性](api-and-state-integrity.md)

> 状态：**v2 设计基线（0.7.1 · #260，并为 #442 预留同一引擎）**。本文取代 2026-11-28 的 v1 草案（早于 0.6 可编辑工作流、0.6 状态纠错与 0.7 事件自动化），是 #260 各里程碑（M1–M6，见 §十）的实现依据。当前主仓（0.7.0，迁移 067）只有 legacy `project_field_defs`（定义行、无取值、无 API、无事件），`issue.custom_fields.<key>` 投影恒缺失；v2 在 M1 起把这三层模型落进 `flow.db`（迁移 068），并让自动化**读写一起上**（条件读取 + `set_custom_field` 写入）。各节标注「0.7.0 现状」的句子是实现事实；未标注的按 0.7.1 设计基线执行。

自定义字段解决「不同项目需要不同的结构化信息」：故事点、验收口径、影响版本、客户等级、环境、合规标记。它不替代 `issues.metadata` 的临时扩展，而是把**可校验、可授权、可审计**的字段收进一层统一模型。

---

## 一、目标与非目标

### 目标（0.7.1）

- 按「定义 / 值 / 事件」三层落地自定义字段（§二），替代 legacy `project_field_defs`。
- 字段有类型；类型决定校验、编码、可用的过滤 / 排序操作符（§三）。
- 与 0.6 可编辑工作流、0.7 事件自动化贯通：`required_at` 守迁移 effect（§五）；值变更写 `domain_events` 并可触发规则；`set_custom_field` 动作可写字段（§八）。
- Issue / Task 详情携带字段值；列表可 `include=fields`；列表可按字段过滤、按数值 / 时间字段排序（§四、§七）。
- #442 复用同一类型 / 定义 / 事件引擎，为 identity 账本提供可扩展属性（§九，Stage 2）。

### 非目标（0.7.1）

- 不做任意 JSON / 数组字段、公式字段、级联选择、跨项目字段继承。
- 不新增 `money` / `percent` 基础类型；单位与格式用 `number` + 校验 / 展示元数据表达（`email` / `phone` 用 `string` + `pattern`）。
- 不做按多个字段的复合排序（仅单排序键）；不做全文检索 / FTS。
- 不修改 `issues.type` 的两值模型（`story` / `bug`），不把标签塞进 `issues` 新列。
- 第一版字段属于单项目；不把 `metadata` 自由 JSON 自动转成强约束字段。

---

## 二、三层数据模型

- **定义层 `field_defs`**：字段叫什么、什么类型、适用于 Issue 还是 Task、谁能改、何时必填、可见性。
- **值层 `field_values`**：某个对象上的字段值，按类型校验后存储；空值 = 无行。
- **事件层 `field_events`**：定义变更与值变更的不可变记录（append-only）。

### 2.1 定义层 `field_defs`（新真源）

- `field_id TEXT PRIMARY KEY`：服务端生成，建议 `fld_<16 hex>`。
- `project_id TEXT NOT NULL`：外键 `projects(id) ON DELETE CASCADE`。
- `key TEXT NOT NULL`：小写字母 / 数字 / 下划线，`^[a-z][a-z0-9_]{1,39}$`；**创建后不可变**。
- `label TEXT NOT NULL`、`description TEXT NOT NULL DEFAULT ''`。
- `value_type TEXT NOT NULL`：`string|text|integer|number|bool|date|datetime|enum|multi_enum|user|url`（§3.1）。
- `applies_to TEXT NOT NULL DEFAULT 'issue'`：`issue|task|both|identity`（`both` = Issue + Task；`identity` 仅 #442 Stage 2 使用）。v1 草案的「`applies_to` 只有三种取值」在这套模型里统一为四值闭集。
- `required_at TEXT NOT NULL DEFAULT 'none'`：`none|create|start|resolve|confirm`，**绑定迁移 effect，不绑定内置状态名**（§五）。
- `default_json TEXT NOT NULL DEFAULT ''`：可为空的默认值。
- `validation_json TEXT NOT NULL DEFAULT '{}'`：`min` / `max` / `max_length` / `pattern` 等；不解释未知键。
- `enum_json TEXT NOT NULL DEFAULT '[]'`：枚举值数组；仅 `enum` / `multi_enum` 使用。
- `visibility TEXT NOT NULL DEFAULT 'project'`：`project|managers`。
- `editable_roles_json TEXT NOT NULL DEFAULT '["owner","maintainer","developer"]'`：可写值的**项目成员角色**数组（`project_members` 的项目角色，不是 0.6 Issue 角色）。
- `archived_at_ms INTEGER`（NULL = 活跃）。
- `created_by TEXT NOT NULL DEFAULT ''`、`created_at_ms INTEGER NOT NULL DEFAULT 0`。
- `updated_by TEXT NOT NULL DEFAULT ''`、`updated_at_ms INTEGER NOT NULL DEFAULT 0`。
- `revision INTEGER NOT NULL DEFAULT 1`。

唯一性：`CREATE UNIQUE INDEX ... ON field_defs(project_id, key) WHERE archived_at_ms IS NULL` —— 归档后同 `key` 可重建，旧归档定义仍可读历史。**文档级约束**（写侧强制，不是数据库 CHECK）：

- `value_type` 在存在任何 `field_values` 行后不可变（`field_type_locked`）；要改类型就新建字段并迁移取值（§六）。
- `key` 不可变（`field_key_immutable`）。
- `enum_json` / `validation_json` 的修改必须保证现有值仍合法，否则 409（需在契约登记 reason / 错误码）。
- `applies_to` 的修改不得让已有值失效。
- `required_at` 只影响创建 / 迁移入口，不影响历史读取。

### 2.2 值层 `field_values`

- `field_id TEXT NOT NULL`、`entity_type TEXT NOT NULL CHECK IN ('issue','task','identity')`、`entity_id TEXT NOT NULL`。
- `value_json TEXT NOT NULL`：**稳定编码真源**。
- `value_num NUMERIC`：`integer` / `number` / `date` / `datetime` 的类型化索引值（`date` / `datetime` 一律用 UTC epoch 毫秒，钉死口径见 §3.2）；`bool` 落 0/1。
- `value_text TEXT`：`string` / `text` / `enum` / `url` / `user` 的类型化索引值；`multi_enum` 存规范 JSON。
- `revision INTEGER NOT NULL DEFAULT 1`、`updated_by TEXT NOT NULL DEFAULT ''`、`updated_at_ms INTEGER NOT NULL DEFAULT 0`。
- 主键 / 唯一：`PRIMARY KEY (field_id, entity_type, entity_id)`。
- 索引（供过滤 / 排序，具体列按实现验证）：`(field_id, value_num)`、`(field_id, value_text)`、`(entity_type, entity_id)`。
- 空值 = 删除行；**不存 `NULL` 值的行**；清除同样写事件（§2.3）。
- `multi_enum` 的包含过滤可走 JSON1 `json_each(value_json)`；性能不足再加项目内 item 表，v2 不预建第二套真源。

### 2.3 事件层 `field_events`（append-only）

- `event_id`、`field_id`、`entity_type`、`entity_id`。
- `action`：`def_create | def_update | def_archive | set | clear`。
- `old_value_json`、`new_value_json`。
- `actor_uid`、`actor_kind`、`request_id`、`created_at_ms`。
- 索引：`(entity_type, entity_id, created_at_ms)`、`(field_id, created_at_ms)`。
- `BEFORE UPDATE` / `BEFORE DELETE` 触发器 `RAISE(ABORT)`：只追加，不更新、不删除。
- 定义变更（`def_create` / `def_update` / `def_archive`）与值变更（`set` / `clear`）都写事件。
- 归档字段不删除历史事件；历史值仍可读。

### 2.4 迁移 068 与 `schema_flags.custom_fields_v1`

- `flow` 最新迁移是 067 → **068**（`068_custom_fields.sql`，`src/shepherd/migrations/`）；`flow/db.py::ensure_schema()` 与迁移两处 DDL **逐字同构**（老库自愈口径，见 [迁移支持基线](migration-baseline.md)）。
- `schema_flags.custom_fields_v1` 守住一次性迁移（已置位 ⇒ 不重放复制）。
- 三张新表同步登记进：`flow/db.py` 的表清单（`RUNTIME_REQUIRED_TABLES`）、删项目清理清单、`cron/scheduler.py` 的备份核对表清单 —— 漏登记会出现静默缺表或删项目留孤儿行。
- 迁移不得假设旧表为空：即使当前没有任何字段定义，也按「有数据」写复制逻辑。

### 2.5 legacy `project_field_defs` 的迁移映射与切换口径

迁移 068 把现有 `project_field_defs` 行复制进 `field_defs`：

- `type` 五值（`string|number|bool|enum|date`）直接映射为同名 `value_type`。
- `required=1 → required_at='create'`；`required=0 → required_at='none'`。旧布尔语义**只**映射 `create`，不追溯历史；若用户另有历史语义，需另行迁移。
- `label = key`；`applies_to='issue'`；`visibility='project'`；`editable_roles_json` 取默认；`created_by='migration'`；`default_json=''`。
- 旧表**保留但不再写入**：不改名、不建同名只读视图（避免 SQLite 同名 view 与迁移歧义）。下一个大版本再删除旧表。
- **代码、`automation_refs`、doctor F6 一律切到 `field_defs`（只认 `archived_at_ms IS NULL`）**；0.7.0 现网仍读 `project_field_defs`（`automation_refs.ProjectReferenceChecker.custom_field_enabled` / `automation_doctor`）—— M4 随本模型切表（§8.3）。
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
| `date` | `YYYY-MM-DD`（非法日历日拒绝） | JSON 字符串 / `value_num` = UTC 00:00 的 epoch 毫秒 | 是 |
| `datetime` | ISO 8601 且必须带时区（`Z` 或 `±HH:MM`） | 规范 ISO `YYYY-MM-DDTHH:MM:SS.mmmZ` / `value_num` = UTC epoch 毫秒（毫秒精度，亚毫秒截断） | 是 |
| `enum` | 单选，必须在 `enum_json` 内 | JSON 字符串 / `value_text` | 否（后续可按选项序） |
| `multi_enum` | 多选，去重，元素在 `enum_json` 内 | JSON 数组 / `value_text` 存规范 JSON | 否 |
| `user` | uid 字符串（v1 校验格式，不跨服务确认账号存在） | JSON 字符串 / `value_text` | 否 |
| `url` | 只允许 `http` / `https` | JSON 字符串 / `value_text` | 否 |

### 3.2 编码与索引列口径

- **`value_json` 是唯一真源**：读取、比较、历史回放都以它为准；`value_num` / `value_text` 只是**类型化索引**（过滤与排序走它们，避免字符串比较）。
- `value_json` 使用稳定编码：对象键排序、数组保持输入顺序、数字不转字符串。同一语义值不会因编码差异产生两条记录。
- 编码 / 校验 / 过滤值规范化共用**同一编码函数**：写侧 `validate_and_encode`、读侧 `decode`、过滤侧 `canonical_filter_value`。
- 空值表示清除，不存 `null` 行；清除也写事件。
- **日期时间比较值钉死（不留二义）**：`date` 的 `value_num` = 该日 **UTC 00:00 的 epoch 毫秒**（不取整数日序、不存 ISO 串）；`datetime` 的 `value_num` = **UTC epoch 毫秒**（毫秒精度，亚毫秒截断），`value_json` = 规范 ISO `YYYY-MM-DDTHH:MM:SS.mmmZ`（`+08:00` 与 `Z` 表达同一时刻 ⇒ 同一编码，不产生两条记录）。两者因此与 `integer` / `number` 共用 `value_num` 的比较语义（同一个 `idx_field_values_num`）。
- **数值归一化**：`number` 的 `3` 与 `3.0` 是同一语义值 ⇒ 一律编码 `3.0`（`value_json` 稳定）；`integer` 保留整数形态；`integer` 不接受 `float` / 字符串隐式转换，`bool` 不接受 `0` / `1`（`true` ≠ `1`）。
- **类型化索引列**：`value_num` ← `integer` / `number` / `bool`(0/1) / `date` / `datetime`；`value_text` ← `string` / `text` / `enum` / `url` / `user` / `multi_enum`（后者的 `value_text` 与 `value_json` 是同一串规范 JSON：去重 + 保持输入顺序）；其余列为 `NULL`。
- **读侧 `decode` 只校验形状、不重跑约束**：历史值不因定义后续收紧（枚举删项、`max_length` 调小、`min`/`max` 收窄）而读不回来（同「历史数据不追溯」口径）。

### 3.3 校验与错误码

单一入口：`flow/custom_fields.py::validate_and_encode(field_def, value)` → `(value_json, value_num, value_text)`；API 写入、批量写入、自动化 `set_custom_field`、迁移都走同一入口。

- `string`：长度不超过 `max_length`（默认 500）。
- `text`：长度不超过 `max_length`（默认 20000）。
- `integer`：必须是整数；不接受字符串静默转换。
- `number`：有限数值；拒绝 NaN / Infinity。
- `bool`：只接受布尔值（`true` ≠ `1`）。
- `date`：ISO 日期 `YYYY-MM-DD`；非法日历日（如 `2026-02-30`）与非该形态的输入（`20261128`、`2026-1-1`、带时间的串）一律拒绝。
- `datetime`：ISO 8601 **必须带时区**（`Z` 或 `±HH:MM`）；不带时区的裸时间拒绝（歧义不猜），统一折算 UTC 后按毫秒编码。
- `enum`：值必须在 `enum_json` 中。
- `multi_enum`：数组、去重、每一项都在枚举中。
- `user`：非空 uid 字符串；只校验格式，不跨服务确认存在。
- `url`：只允许 `http` / `https`。
- `validation_json`（M1 基础校验，未知键不解释）：`max_length`（`string` 默认 500 / `text` 默认 20000 / `url` 默认 2000）、`min` / `max`（`integer` / `number` / `date` / `datetime`）、`pattern`（`string` / `text` / `url`，整串 `fullmatch`）。

错误码（稳定机读码）：

- `unknown_field`：字段不存在、已归档，或对调用者不可见（`visibility=managers`）。归档字段写值按 `unknown_field` 处理；若实现选择独立的 `field_archived`，必须先登记进契约与本节后再用。
- `field_type_mismatch`：类型不匹配。
- `field_value_not_allowed`：枚举外值或约束不满足。
- `field_required`：`required_at` 检查点缺失必填字段；`details.missing_fields` 列出缺失字段 key。
- `field_readonly`：当前主体没有写权限。
- `field_key_immutable`：试图修改字段 `key`。
- `field_type_locked`：字段已有值（存在 `field_values` 行），试图改 `value_type`。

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

- 保留等值：`field.<key>=value`。
- 后缀操作符：`field.<key>.ne=`、`.in=`（逗号分隔或重复参数）、`.contains=`、`.exists=`、`.gt=`、`.gte=`、`.lt=`、`.lte=`；多条件之间 AND。
- `visibility=managers` 的字段对非管理者按 `unknown_field` 处理（**防侧信道**：不可见字段与不存在的字段响应一致）。
- 归档字段不参与过滤；类型不支持的操作符 ⇒ 稳定 400（契约登记）。
- 分页参数白名单（`_paging_params`）加前缀规则：`field.` 前缀的参数不再按「未知参数」拒绝，而交给字段过滤器校验。

### 4.3 排序

- `sort=field.<key>`（升序）/ `sort=-field.<key>`（降序）；**仅** `integer` / `number` / `date` / `datetime`；**单排序键**（不支持复合排序）。
- 次键固定 `id`；缺失值统一排最后（`NULLS LAST`）；keyset 游标存 `(has_value, sort_value, id)`。
- 与过滤组合时 SQL 用 `LEFT JOIN field_values` + 类型化列，不用字符串比较。
- 排序类型不匹配 / 字段不可排序 / 字段不可见 ⇒ 400 `invalid_argument` 或契约登记的稳定错误码。

### 4.4 游标 scope

- 游标 scope 包含**规范化过滤指纹** + 排序指纹 + 查看者；任何过滤 / 排序变更都使旧 cursor 失效（不串页）。
- scope 不匹配的 cursor ⇒ 稳定 400（与既有分页游标错误同口径）。

---

## 五、`required_at` 与生命周期

`required_at` 绑定**迁移 effect**，不绑定内置状态名：`none | create | start | resolve | confirm`（默认 `none`）。它与 0.6 迁移策略的 effect（`flow/status_policy.py` 的 `start` / `resolve` / `confirm`）一一对接，因此自定义工作流下状态名不是内置那七个时依然成立。

检查点：

- `create`：`create_issue` / `append_task` 事务内检查。
- `start`：`normal_transition` 中 effect=`start` 的迁移前检查。
- `resolve`：effect=`resolve` 的迁移前检查。
- `confirm`：effect=`confirm` 的迁移前检查（进入 `done` 前）。
- `none`：不检查。

规则：

- **历史数据不追溯**：新增必填字段不使存量 Issue / Task 立即非法；只在对应创建 / 迁移入口检查，读路径不做懒校验。
- 失败返回 `400 field_required`，`details.missing_fields`，**同事务回滚**。
- **管理员状态纠错不被阻断**：`POST /v1/issues/{issueId}/status-corrections`（0.7.0 M5）不因 `required_at` 拒绝；审计日志保留纠错原因，可以带非阻断的 `missing_fields` 记录（只记不拦）。
- 归档与 `reopen` 不做 `required_at` 检查；`reopen` 之后的**新**迁移仍按正常 effect 守卫。
- 如果自定义策略里的 effect 不是这四种（`normal` / `review_pass` / `qa_pass` / `reopen`），**不上报** `required_at` —— 字段要求只能绑到 `start` / `resolve` / `confirm`。这是 0.7.1 的明确边界，不要试图给门禁类 effect 挂必填。
- 自动化 `transition` 也走同一 `normal_transition`，因此同样受 `required_at` 守卫（动作无法满足 ⇒ failed run，按现有失败回滚）。
- 状态机侧的接点说明见 [工作项状态与角色](work-item-status-and-roles.md) §3.6。

---

## 六、权限与写纪律

### 6.1 字段定义

- 定义管理复用 `workflow:manage`（最低 `maintainer` / `owner`，含持该角色的智能体；`acting_as` 与 owner 天花板原样生效）；**不新增权限档**。
- 定义写要求 `Idempotency-Key` + `If-Match`（与 0.6 配置面一致）：新建用 `If-Match: "rev=0"`；同值 `200 changed=false` 不涨 revision、不写事件；归档需要 `If-Match`。
- `key` 改不得（`field_key_immutable`）；`value_type` 有值即锁（`field_type_locked`）；enum / validation 修改不得让现有值非法（409，契约登记）；`applies_to` 修改不得让已有值失效。

### 6.2 字段值

- Issue：项目 `maintainer` / `owner`，或 Issue `owner` / `assignee`（且其项目角色在 `editable_roles_json` 内）。
- Task：项目 `maintainer` / `owner`，或 Task `assignee`（且其项目角色在 `editable_roles_json` 内）。
- `editable_roles_json` 只按 `project_members` 的**项目角色**收窄，不混用 0.6 Issue 角色（`workflow_roles`）；`reporter` 默认不可写。
- 写值要求 `Idempotency-Key`；`PATCH` 支持可选 `expected_revisions`（key → revision，缺失视为 0 / 无）；冲突 ⇒ `409 version_conflict`（带 `field_key`），**批量请求整笔原子回滚**。
- `field_values.revision` 每次实际 set / clear 加 1（同值写入按无变化处理，不涨 revision）。

### 6.3 读可见性

- `visibility=project`：项目成员可读。
- `visibility=managers`：仅 `maintainer` / `owner` 可读。
- 读投影、列表 `include=fields`、列表过滤、排序、自动化条件都执行**同一可见性**；不可见字段按**不存在**处理（`unknown_field` / 投影缺失），不得通过差异（404 vs 403、过滤命中数）推断其存在或取值。

### 6.4 上限

- 每项目活跃字段 ≤ 50；单次批量写字段 ≤ 50；`key` 形态 `^[a-z][a-z0-9_]{1,39}$`。

---

## 七、API 面

### 7.1 定义（项目配置面）

- `GET /v1/projects/{projectId}/fields`（项目读；默认只返回未归档；`include=archived=true` 可看归档；返回 definitions + revisions）
- `POST /v1/projects/{projectId}/fields`（`workflow:manage`，`Idempotency-Key` + `If-Match: "rev=0"`）
- `PATCH /v1/projects/{projectId}/fields/{fieldId}`（`workflow:manage`，`Idempotency-Key` + `If-Match`；同值 `changed=false`）
- `POST /v1/projects/{projectId}/fields/{fieldId}/archive`（`workflow:manage`，`Idempotency-Key` + `If-Match`；被未软删 automation 规则引用 ⇒ `409 automation_reference_conflict` + `details.rule_ids`）

### 7.2 值

- `GET /v1/issues/{issueId}/fields`（项目成员；按 visibility 过滤；返回 `fields` 映射 + 每字段 value revision）。Task 同路径族 `/v1/tasks/{taskId}/fields`。
- `PATCH /v1/issues/{issueId}/fields`（body `{values: {key: value}, expected_revisions?: {key: N}}`；原子批量；`Idempotency-Key`；Task 同 handler）
- `DELETE /v1/issues/{issueId}/fields/{key}`（清除；写 `clear` 事件；Task 同）
- `GET /v1/issues/{issueId}/fields/{key}/history`（按 `entity_type` / `entity_id` / `field_id` 合并 `field_events`；Task 同）

### 7.3 读模型

- Issue / Task 详情**默认**携带 `fields`（仅可见字段，key 为字段 key，value 为解码后的值）。
- 列表**默认不带**字段（避免队列变重）；需要时用 `include=fields` 显式请求。
- 队列接口可以返回项目配置的 `summary_fields`，只含少量展示字段，不返回全部自定义字段。

### 7.4 幂等与并发

- 所有写接口要求 `Idempotency-Key`；重复请求返回首次结果，**不重复写 `field_events` 与 `domain_events`**。
- 批量写入以整个请求为一个幂等单元，不做逐字段幂等。
- 值写入的并发冲突走 `expected_revisions`（§6.2）；定义写入的并发冲突走 `If-Match`（§6.1）。

---

## 八、事件与自动化

### 8.1 值事件（同一事务）

每次 set / clear 在**同一事务**写 `field_values`、`field_events`（`set` / `clear`）与 `domain_events`：

- Issue：`issue.custom_field_changed`（`resource_type='issue'`，`resource_id=issueId`）。
- Task：`task.custom_field_changed`（`resource_type='task'`，`resource_id=taskId`）。
- payload（初稿）：`field_id`、`field_key`、`value_type`、`old_value`、`new_value`、`value_revision`、`cleared`、`request_id`。
- 批量 `PATCH` 对每个变化的字段写一条事件（同一 `request_id`，按 key 排序）。
- `automation_events.EVENT_TYPES` 登记这两个事件及 payload 字段（目录清单见 [事件自动化](event-automation.md) §4.1）。

### 8.2 定义事件

- 定义变更写 `field_events`（`def_create` / `def_update` / `def_archive`）并写 `domain_events`：`field.def_created` / `field.def_updated` / `field.def_archived`（资源挂 project / 字段）。
- 初版**不进** automation trigger 目录（避免 untyped 事件污染条件求值）；是否开放由后续版本评审。

### 8.3 条件投影与引用校验（切新表）

- 条件投影**同一份数据、两个实体口径**：`automation_context.issue_projection()["custom_fields"]` 与 `automation_context.task_projection()["custom_fields"]` 都由 `field_defs` + `field_values` 读并 decode 成当前值映射（字段 key → 解码后的值），只投影当前值。两者唯一差异是 `applies_to`：
  - issue 投影只含 `applies_to` 为 `issue` / `both` 的字段；
  - task 投影只含 `applies_to` 为 `task` / `both` 的字段；
  - `applies_to='identity'` 的字段不投影给 Issue / Task（留给 #442 Stage 2）。
- 缺失（无 `field_values` 行）/ 字段已归档 / 读失败一律 **fail-closed**（按缺失处理：路径不出现 ⇒ 条件求值为 `false`）。0.7.0 现状是 issue 侧恒 `{}`、`task_projection()` 还没有 `custom_fields` 键（无取值存储，见 `src/shepherd/flow/automation_context.py`）——M4 起两边都由本模型供数。
- `visibility=managers` 字段：规则保存要求作者可见（`maintainer` / `owner` 天然可见）；运行时读取仍按缺失处理（fail-closed）；不让普通成员通过条件 / 列表推断其存在。issue 与 task 投影同一规则。
- 条件路径两种前缀：`issue.custom_fields.<key>` 与 `task.custom_fields.<key>`。值类型、操作符闭集（`eq` / `ne` / `in` / `contains` / `exists` / `gt` / `gte` / `lt` / `lte`）、缺失语义（路径缺失 ⇒ `false`）两者**完全一致**，并与 0.7 condition DSL 同词表。实体错配按「字段未启用 / 路径缺失」处理：
  - `issue.custom_fields.<key>` 只接受 `applies_to` 含 `issue` 的字段；
  - `task.custom_fields.<key>` 只接受 `applies_to` 含 `task` 的字段；
  - 错配（issue 字段写进 `task.custom_fields.*`，或 task 字段写进 `issue.custom_fields.*`）= 未启用：规则保存时被拒，运行期 fail-closed（不留「错配却照样求值」的缝）。
- `automation_refs.ProjectReferenceChecker.custom_field_enabled()` 切到 `field_defs WHERE project_id=? AND key=? AND archived_at_ms IS NULL`，并**按实体类型**判断 `applies_to` —— 签名扩展为 `custom_field_enabled(key, entity_type=...)`（或等价接口），调用方从条件路径前缀推导 `entity_type`（`issue` / `task`），**不能只查 key**。`automation_doctor` F6 同步切换；不再读 legacy `project_field_defs`。
- 规则保存时：条件路径（两种前缀）与 `set_custom_field` 的 `field_key` 都必须命中「未归档且 `applies_to` 覆盖其实体类型」的字段；操作符 / literal 按字段类型校验（`enum_json`、`validation_json`）；失败保持稳定 `automation_rule_invalid`（`details.reason` 按现有命名扩展）。

### 8.4 `set_custom_field` 动作（读写一起上）

- 新增动作类型 `set_custom_field`，参数 `{field_key, value}`；`value: null` 表示**清除**（不另设 `clear_custom_field`）。
- 参数闭集、长度限制；保存时校验字段存在 / 未归档 / 类型可接受；运行期**再次**校验（字段可能已变更 / 归档）。
- **按落点实体类型校验 `applies_to`**：动作写到 Task 时字段 `applies_to` 必须含 `task`，写到 Issue 时必须含 `issue`（`both` 两边都行）。落点由触发事件的资源类型决定（`resource_type='task'` ⇒ Task，Issue 侧 ⇒ Issue）；错配即字段不可用 —— 保存时 `automation_rule_invalid`，运行期同口径失败、不写表（见 §8.3）。
- 走命令层 `set_issue_custom_field` / `set_task_custom_field`，不直接写表。
- `automation_principal.ALLOWED_COMMAND_ACTIONS` 加窄白名单（`issue:set_custom_field` / `task:set_custom_field`）；不新增权限档；自动化主体按规则启用授权，不继承项目角色，字段的 `editable_roles_json`（人类角色收窄）**不套用**于自动化 —— 判据是规则动作授权 + 类型校验 + 字段活跃性（见 §6.2 与本节）。
- 产生 `issue.custom_field_changed` / `task.custom_field_changed` 事件，actor 以 `automation:` 开头 ⇒ runner 不级联触发（现有防环）。
- 字段被规则引用（**条件**两种前缀 `issue.custom_fields.*` / `task.custom_fields.*`，或 `set_custom_field` 动作参数 `field_key`）时，归档 / 删除冲突扫描 `automation_refs.find_rule_ids_referencing` 必须覆盖这两类引用面，**按 key 命中**（不因实体错配放过）；命中 ⇒ `409 automation_reference_conflict` + `details.rule_ids`（同 0.6 删除状态 / 角色的口径）。

### 8.5 与状态 / 事件配置的闭环

- `required_at` 在 `normal_transition` 的 effect 入口触发（§五）；状态纠错绕过；自动化 `transition` 走同一入口。
- 0.7.0 预留的 `issue.custom_fields.<key>` 条件路径不再恒 `false`；`task.custom_fields.<key>` 与它同批生效（仅覆盖 `applies_to` 含 `task` 的字段）。doctor F6 检查未归档字段，并按实体类型核对 `applies_to`（字段实体错配 ⇒ 与归档 / 缺失同口径点名）；归档字段引用先被写入校验 / 归档冲突拦住。

---

## 九、#442 Stage 2（Identity attributes）

- 复用 §三 类型系统、`validate_and_encode`、事件模型；Stage 2 用单独迁移（069）与单独设计文档 `docs/design/identity-attributes.md`（另发，不阻塞 #260）。
- 待拍板三项（Stage 2 落地前必须定）：

  1. 归属域：推荐「全局属性 + 全局定义」（身份是全局账本，department / team 属于组织元数据），或用 `project_id` 做项目域；若全局定义，字段定义由谁管理（platform-admin 或身份 owner）？
  2. 可见性：`public` / `project` / `managers`，默认最小可见。
  3. `source`（`manual` / `idp-sync` / `api`）冲突覆盖规则。

- API：`GET /v1/identities/{uid}/attributes`、`PUT ...`；投影恒带 `attributes{}` 或按可见性裁剪；依赖身份目录读（如未完成，属性仍可按 uid 读写）。
- 与 #260 共享 `field_defs` 的 `applies_to='identity'`（或独立全局定义表，取决于上述决策）；不与 Issue / Task 的 `project_id` 定义混淆。

---

## 十、交付拆解（0.7.1）

| 里程碑 | 内容 | 依赖 |
|---|---|---|
| D0 设计 | 本文 v2 + [事件自动化](event-automation.md) 更新 + [工作项状态与角色](work-item-status-and-roles.md) `required_at` 接点 + ADR 状态更新；#442 设计文档另发 | D0 评审通过 |
| M1 Schema / 类型 | 迁移 068 + `flow/custom_fields.py` 校验编码 + 自愈 / 迁移 / 类型测试 | D0 |
| M2 定义 API | 定义 CRUD / 归档 + 权限 + 幂等 / `If-Match` + 契约 | M1 |
| M3 值 API / 读模型 | 值读写 / 清除 / history + Issue / Task 读投影 + `required_at` effect 守卫 + 权限 / 批量 / 幂等 | M2 |
| M4 事件 / 自动化 | `domain_events` 值事件 + catalog + 条件投影 + refs / doctor 切新表 + `set_custom_field` + 归档冲突 | M3 |
| M5 过滤 / 排序 | 列表 `field.` 过滤 + 数值 / 时间排序 + cursor scope / keyset + 测试 | M3 |
| M6 #442 | identity attributes 迁移 / 路由 / 投影 / 可见性 / source（Stage 2） | M4 + 三项决策 |

每个里程碑一个**单 commit 线性 PR**（rebase-only）、契约 / 文档 / 测试随 PR；CI 16/16；不建 tag、不改版本号 / CHANGELOG（版本号与 CHANGELOG 由发布准备单独处理）。

---

## 十一、验收标准

- 11 类型校验正反例齐全（含 NaN / Infinity、枚举外值、超长文本、类型锁、`key` 不可变、归档字段拒写）。
- `required_at` 在 `create` / `start` / `resolve` / `confirm` 四个 effect 点生效；历史数据不追溯；管理员状态纠错不被阻断；失败整笔回滚且带 `details.missing_fields`。
- 字段值详情默认带、列表默认不带 / `include=fields` 才带；`visibility=managers` 字段对非管理者不可见（含过滤 / 排序侧信道）。
- 批量写原子；`Idempotency-Key` 重放不写第二条事件；`expected_revisions` 冲突 409（带 `field_key`）。
- 数值 / 日期字段升序 / 降序排序正确、缺失值最后、cursor 稳定；文本 / 多选 `contains` 正确；过滤 + 排序 + 分页 scope 不串。
- `issue.custom_fields.<key>` 与 `task.custom_fields.<key>` 条件在真实取值上求值正确（各只认 `applies_to` 覆盖本实体的字段，错配按未启用 / 缺失处理）；值变更写 `issue.custom_field_changed` / `task.custom_field_changed` 且可触发规则；`set_custom_field` 走命令层、可写、`value: null` 清除；归档被引用字段 409 `automation_reference_conflict`。
- 删项目无孤儿行；legacy `project_field_defs` 映射正确；红线检查 / 文档检查 / `gen-config-table --check` 通过。

---

## 十二、风险与边界

- **SQLite 的 JSON 查询能力有限**。过滤 / 排序走类型化索引列（`value_num` / `value_text`），不靠字符串比较；`multi_enum` 先走 JSON1 `json_each(value_json)`，性能不足时再引入 item 表，v2 不预建第二套真源。
- **字段数量失控**。每项目活跃字段 ≤ 50；单次批量写 ≤ 50。
- **类型变更**。有值即锁类型；迁移用新字段，不原地改类型。
- **权限粒度**。字段级权限只在项目角色之上收窄，不引入新的全局角色，否则出现第二套授权模型。
- **旧表兼容**。旧表不建同名只读视图；写入路径全部走新表；旧表在一个大版本后删除。
- **侧信道**。`visibility=managers` 在过滤、排序、错误码三个面都按「不存在」处理；响应耗时差异不在本版范围。

---

## 十三、验证

规划随 M1–M6 落地的测试（本文不承诺未落地的测试文件）：

- `tests/test_custom_fields_schema.py` —— 迁移 068 与 `ensure_schema()` DDL 逐字同构、幂等、`schema_flags.custom_fields_v1`、触发器 append-only、legacy 复制映射、删项目级联。
- `tests/test_custom_fields_types.py` —— 11 类型编码 / 校验正反例与错误码、`validate_and_encode` 单一入口、`field_type_locked` / `field_key_immutable`。
- `tests/test_custom_fields_api.py` —— 定义 CRUD / 归档、值读写 / 清除 / history、`Idempotency-Key` 重放、`If-Match`、`expected_revisions`、可见性与读模型。
- `tests/test_custom_fields_query.py` —— 过滤 / 排序 / 缺失值最后 / cursor scope。
- `tests/test_custom_fields_automation.py` —— `custom_fields` 投影（issue / task 两份，只含 `applies_to` 覆盖该实体的字段；缺失 / 归档 / 读失败 fail-closed）、两个值事件、`set_custom_field`（含 `applies_to` 落点校验与 `value: null` 清除）、refs / doctor F6 切新表并按实体类型校验 `field_key`、归档冲突 409；**Task 条件投影与 `applies_to` 错配**：Task 字段经 `task.custom_fields.<key>` 求值正确、issue 字段被 `task.custom_fields.<key>` 引用应不启用（保存期 `automation_rule_invalid`，运行期 fail-closed），引用扫描覆盖两种前缀（`issue.custom_fields.*` / `task.custom_fields.*`）+ 动作 `field_key`。

文档与配置门禁（当前可跑）：

```bash
bash scripts/check-docs.sh .
python scripts/gen-config-table.py --check
```

---

## 十四、与旧草案的差异（v1 → v2）

- `applies_to` 四值闭集 `issue|task|both|identity`（v1 只有三种；`identity` 供 #442）。
- `required_at` 改为 `none|create|start|resolve|confirm`，绑定迁移 effect，不再用 `done` 之类的状态名（v1 的 `create` / `start` / `done` 不再有效）。
- 值层新增类型化索引列 `value_num` / `value_text`（v1 只有 `value_json`）；空值仍不存行。
- 新增列表过滤（`field.<key>` + 后缀操作符）、单排序键 `sort=field.<key>`、cursor scope 指纹。
- 新增与 0.7 事件自动化的闭环：两个值事件、`custom_fields` 投影、`set_custom_field` 动作、refs / doctor F6 切新表、归档冲突 409。
- 旧表不再有「只读视图」计划（v1 曾写只读视图）；口径是旧表保留不写、不建视图、代码 / 自动化 / doctor 一律切新表。
