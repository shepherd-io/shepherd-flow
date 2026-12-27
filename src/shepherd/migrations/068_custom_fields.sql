-- 068: 0.7.1 / #260 M1 · 自定义字段（custom fields）· 全局定义 + 项目选择 + 值 + 事件
-- Custom fields v3: global definition catalog + project selection + typed values + events
--
-- 对应设计：docs/design/custom-fields.md（自定义字段 · v3）
--           §2.1 field_defs（全局，无 project_id）/ §2.2 project_field_selections +
--           project_field_selection_items / §2.3 field_values（含 source）/
--           §2.4 field_events（append-only）/ §2.5 迁移 068 与 schema_flags
--           .custom_fields_v1 + legacy project_field_defs 按 key 全局合并
-- 对应代码：src/shepherd/flow/db.py（RUNTIME_REQUIRED_TABLES / _ensure_state_integrity_schema
--           与迁移逐字同构；_ensure_custom_fields 做一次性 legacy 合并 + schema_flags 标记）
--           src/shepherd/flow/custom_fields.py（validate_and_encode / decode /
--           canonical_filter_value：11 种值类型的唯一校验编码入口）
--           src/shepherd/flow/commands.py（delete_project 的项目级清理清单）
--           src/shepherd/cron/scheduler.py（NEW_STATE_TABLES 备份核对表清单）
--
-- requires-table: projects, project_field_defs
--
-- 为什么需要：
--   * 0.7.0 只有 legacy ``project_field_defs``（项目内定义行、无取值、无事件、无类型化
--     索引），``issue.custom_fields.<key>`` 投影恒缺失。v3 把自定义字段定义**提升为全局
--     目录**（一份词表，无 ``project_id``），Issue / Task 字段改由「项目选择」启用
--     （``project_field_selections`` + ``project_field_selection_items``），并落值层
--     ``field_values``（带 ``source``）与 append-only 事件层 ``field_events``。
--   * 本迁移只做 M1（schema + legacy 全局合并 / 选择回填）：不含 API / 读模型 / 事件投影 /
--     自动化（M2–M6 另行落地）；不 ALTER 任何既有表、不动 legacy 旧表的形状。
--
-- 口径：
--   * ``field_defs``：**全局**（没有 ``project_id`` 列）；``field_id`` 主键
--     （``fld_<16 hex>``，服务端生成）；``key`` 形态 ``^[a-z][a-z0-9_]{1,39}$``；
--     唯一性落在**部分唯一索引** ``key WHERE archived_at_ms IS NULL``（全局唯一；归档后
--     同 key 可重建，旧归档定义仍可读历史）；``label`` trim 后非空（DDL CHECK）且
--     **活跃定义间全局唯一**（部分唯一索引 ``lower(trim(label)) WHERE archived_at_ms
--     IS NULL``，大小写 / 首尾空白变体视为同一个；归档后同名可重建；M2 把冲突映射为
--     稳定错误 ``field_label_conflict``）。``value_type`` 十一值闭集；``applies_to``
--     四值闭集（``issue|task|both|identity``，``identity`` 仅 #442）；
--     ``required_at`` 五值闭集（绑定迁移 effect，不绑定内置状态名）；
--     ``visibility`` 三值（``project|managers|public``，``public`` 仅 identity 字段，
--     写侧强制、不是库级 CHECK）；``default_json`` 空串 = 无默认值。
--   * ``enum_json``：**选项对象数组** ``[{"id","label","disabled","order"}, ...]``
--     （仅 ``enum`` / ``multi_enum`` 使用，其他类型 ``[]``）；``id`` / ``label`` /
--     ``order`` 同一字段内唯一，``disabled`` 为 bool。解析 / 校验在
--     ``flow/custom_fields.py::resolve_enum_options``。值仍按 ``label`` 存 / 比
--     （本版不做 option id 化）。
--   * ``field_values``：主键 ``(field_id, entity_type, entity_id)``；``entity_type``
--     三值 CHECK（``issue|task|identity``）；``value_json`` 是**稳定编码真源**，
--     ``value_num`` / ``value_text`` 只是类型化索引。``source`` 四值闭集
--     （``manual|automation|api|idp-sync``，默认 ``manual``）。空值 = 删行，不存 NULL
--     值的行。``field_id`` 外键 → ``field_defs(field_id) ON DELETE CASCADE``。
--   * ``field_events``：append-only（``BEFORE UPDATE`` / ``BEFORE DELETE`` 触发器
--     ``RAISE(ABORT)``）；``action`` 五值闭集（``def_create|def_update|def_archive|
--     set|clear``）；定义事件统一 ``entity_type='field'`` / ``entity_id=field_id``，
--     值事件 ``entity_type`` 为 ``issue|task|identity``。**不挂外键**：事件历史必须比
--     字段 / 项目活得更久（审计保留，同 067 的 ``automation_runs`` 与 ``domain_events``）
--     —— 删项目时 ``field_events`` 行**故意保留**，不是孤儿。
--   * ``project_field_selections``：一项目一行（``project_id`` 主键），
--     ``selection_mode`` 默认 **``selected``**（缺头行 = ``selected`` 空 = 一个字段都不
--     启用，显式 opt-in，与 066 角色选择默认 ``all`` 刻意不同）；外键
--     ``project_id → projects(id) ON DELETE CASCADE``。
--   * ``project_field_selection_items``：``(project_id, field_id)`` 主键；外键
--     ``project_id → project_field_selections(project_id)``、``field_id → field_defs
--     (field_id)``；索引 ``(field_id)``（按字段找项目）。
--   * 时间一律毫秒整数（``*_at_ms``），由写入方显式赋值（不依赖列默认值）。
--
-- legacy ``project_field_defs`` 按 key 全局合并（设计 §2.5；只在 flag 未置位时执行）：
--   * 同 key 的所有旧行 ``type`` / ``enum_json`` / ``required`` 一致 ⇒ 合并为**一个**
--     全局 ``field_defs`` 行：``type`` 五值同名映射（``string|number|bool|enum|date``）、
--     ``required=1 → required_at='create'``、``required=0 → 'none'``、``label=key``、
--     ``applies_to='issue'``、``visibility='project'``、默认 ``editable_roles_json``、
--     ``created_by='migration'``、``default_json=''``、``created_at_ms = MIN(旧行)``、
--     ``updated_by=''`` / ``updated_at_ms=0`` / ``revision=1``。
--   * 旧 ``enum_json`` 是**字符串数组**：仅 ``enum`` 旧行按数组顺序转为选项对象
--     ``{"id": "opt_<8 hex>", "label": <原字符串>, "disabled": false, "order": index}``
--     （``id`` 由下标确定 ⇒ 稳定、字段内唯一）；非 ``enum`` 旧行 ``enum_json`` 落 ``[]``
--     （即使旧行带过值）。冲突守卫仍按旧 ``enum_json`` **原值**比较（不看转换后形态）。
--   * 每个**有旧行的项目**写 selection 头行（``selected`` / ``updated_by='migration'`` /
--     ``updated_at_ms=0`` / ``revision=1``）+ 明细；没有旧行的项目保持**无头行**
--     （默认 ``selected`` 空 = 不启用任何字段）。
--   * 同 key 语义冲突 ⇒ **fail-closed**：临时断言表 ``_custom_fields_v1_assert`` 的
--     CHECK 约束 ``custom_fields_v1_legacy_conflict`` 失败，事务回滚、迁移抛错、升级
--     停止（不自动改名、不静默选一个、不丢行）。``flow/db.py::_ensure_custom_fields``
--     在同一检查上抛 ``CustomFieldLegacyConflict``（带冲突 key 与项目列表）。
--   * 旧表**保留但不再写入**：不改名、不建同名只读视图。
--   * ``schema_flags.custom_fields_v1`` 守住一次性：已置位 ⇒ 不重放合并。
--
-- 幂等 / 升级窗口安全：
--   * 建表 / 索引 / 触发器一律 IF NOT EXISTS；legacy 合并语句自带 schema_flags 守卫与
--     ``NOT EXISTS`` 检查，重复执行不重复插入。
--   * 🔴 生产 flow.db 不跑 MigrationRunner：运行时由 ``flow/db.py::ensure_schema()``
--     自愈（表走 RUNTIME_REQUIRED_TABLES + 同构 DDL，合并走 ``_ensure_custom_fields``
--     + schema_flags 标记）。本文件是同一件事的可审阅契约与 repair 基线 ——
--     **改一处要改两处**（DDL 与 db.py 逐字一致）。

-- 一次性标记表（与 flow/db.py 的 schema_flags DDL 一致；先前迁移不建它）
CREATE TABLE IF NOT EXISTS schema_flags (
  name TEXT PRIMARY KEY,
  applied_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- ── 全局定义层 · field_defs（一份词表；没有 project_id）───────────────
CREATE TABLE IF NOT EXISTS field_defs (
  field_id            TEXT PRIMARY KEY,
  key                 TEXT NOT NULL,
  label               TEXT NOT NULL CHECK (trim(label) <> ''),
  description         TEXT NOT NULL DEFAULT '',
  value_type          TEXT NOT NULL CHECK (value_type IN ('string','text','integer','number','bool','date','datetime','enum','multi_enum','user','url')),
  applies_to          TEXT NOT NULL DEFAULT 'issue' CHECK (applies_to IN ('issue','task','both','identity')),
  required_at         TEXT NOT NULL DEFAULT 'none' CHECK (required_at IN ('none','create','start','resolve','confirm')),
  default_json        TEXT NOT NULL DEFAULT '',
  validation_json     TEXT NOT NULL DEFAULT '{}',
  enum_json           TEXT NOT NULL DEFAULT '[]',
  visibility          TEXT NOT NULL DEFAULT 'project' CHECK (visibility IN ('project','managers','public')),
  editable_roles_json TEXT NOT NULL DEFAULT '["owner","maintainer","developer"]',
  archived_at_ms      INTEGER,
  created_by          TEXT NOT NULL DEFAULT '',
  created_at_ms       INTEGER NOT NULL DEFAULT 0,
  updated_by          TEXT NOT NULL DEFAULT '',
  updated_at_ms       INTEGER NOT NULL DEFAULT 0,
  revision            INTEGER NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_field_defs_key_active
  ON field_defs(key) WHERE archived_at_ms IS NULL;
-- 活跃字段 label 全局唯一（大小写 / 首尾空白变体视为同一个 label；归档后同名可重建）
CREATE UNIQUE INDEX IF NOT EXISTS idx_field_defs_label_active
  ON field_defs(lower(trim(label))) WHERE archived_at_ms IS NULL;

-- ── 值层 · field_values（类型化索引 + source）─────────────────────────
CREATE TABLE IF NOT EXISTS field_values (
  field_id      TEXT NOT NULL,
  entity_type   TEXT NOT NULL CHECK (entity_type IN ('issue','task','identity')),
  entity_id     TEXT NOT NULL,
  value_json    TEXT NOT NULL,
  value_num     NUMERIC,
  value_text    TEXT,
  source        TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual','automation','api','idp-sync')),
  revision      INTEGER NOT NULL DEFAULT 1,
  updated_by    TEXT NOT NULL DEFAULT '',
  updated_at_ms INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (field_id, entity_type, entity_id),
  FOREIGN KEY (field_id) REFERENCES field_defs(field_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_field_values_num
  ON field_values(field_id, value_num);
CREATE INDEX IF NOT EXISTS idx_field_values_text
  ON field_values(field_id, value_text);
CREATE INDEX IF NOT EXISTS idx_field_values_entity
  ON field_values(entity_type, entity_id);

-- ── 事件层 · field_events（append-only）───────────────────────────────
CREATE TABLE IF NOT EXISTS field_events (
  event_id       INTEGER PRIMARY KEY AUTOINCREMENT,
  field_id       TEXT NOT NULL,
  entity_type    TEXT NOT NULL CHECK (entity_type IN ('issue','task','identity','field')),
  entity_id      TEXT NOT NULL,
  action         TEXT NOT NULL CHECK (action IN ('def_create','def_update','def_archive','set','clear')),
  old_value_json TEXT NOT NULL DEFAULT '',
  new_value_json TEXT NOT NULL DEFAULT '',
  source         TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual','automation','api','idp-sync')),
  actor_uid      TEXT NOT NULL DEFAULT '',
  actor_kind     TEXT NOT NULL DEFAULT '',
  request_id     TEXT NOT NULL DEFAULT '',
  created_at_ms  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_field_events_entity
  ON field_events(entity_type, entity_id, created_at_ms);
CREATE INDEX IF NOT EXISTS idx_field_events_field
  ON field_events(field_id, created_at_ms);
CREATE TRIGGER IF NOT EXISTS trg_field_events_append_only_update
  BEFORE UPDATE ON field_events
BEGIN
  SELECT RAISE(ABORT, 'field_events is append-only');
END;
CREATE TRIGGER IF NOT EXISTS trg_field_events_append_only_delete
  BEFORE DELETE ON field_events
BEGIN
  SELECT RAISE(ABORT, 'field_events is append-only');
END;

-- ── 项目选择层 · 头行（一项目一行；默认 selected 空 = opt-in）──────────
CREATE TABLE IF NOT EXISTS project_field_selections (
  project_id      TEXT PRIMARY KEY,
  selection_mode  TEXT NOT NULL DEFAULT 'selected' CHECK (selection_mode IN ('all','selected')),
  updated_by      TEXT NOT NULL DEFAULT '',
  updated_at_ms   INTEGER NOT NULL DEFAULT 0,
  revision        INTEGER NOT NULL DEFAULT 1,
  FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
);

-- ── 项目选择层 · 明细（(project_id, field_id) 主键）───────────────────
CREATE TABLE IF NOT EXISTS project_field_selection_items (
  project_id     TEXT NOT NULL,
  field_id       TEXT NOT NULL,
  selected_by    TEXT NOT NULL DEFAULT '',
  selected_at_ms INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (project_id, field_id),
  FOREIGN KEY (project_id) REFERENCES project_field_selections(project_id) ON DELETE CASCADE,
  FOREIGN KEY (field_id) REFERENCES field_defs(field_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_pfsi_field
  ON project_field_selection_items(field_id);

-- ── legacy project_field_defs → 全局 field_defs + 项目选择（按 key 合并；fail-closed）──
--
-- 冲突守卫：同 key 的旧行 type / enum_json / required 不一致 ⇒ 断言表 CHECK 失败
-- （约束名 ``custom_fields_v1_legacy_conflict``），语句抛错、事务回滚、升级停止。
CREATE TEMP TABLE IF NOT EXISTS _custom_fields_v1_assert (
  ok INTEGER NOT NULL CONSTRAINT custom_fields_v1_legacy_conflict CHECK (ok = 1)
);
DELETE FROM _custom_fields_v1_assert;
INSERT INTO _custom_fields_v1_assert (ok)
SELECT 0
WHERE NOT EXISTS (SELECT 1 FROM schema_flags WHERE name = 'custom_fields_v1')
  AND EXISTS (
    SELECT 1
    FROM project_field_defs
    GROUP BY key
    HAVING COUNT(DISTINCT type) > 1
        OR COUNT(DISTINCT enum_json) > 1
        OR COUNT(DISTINCT required) > 1
  );
DROP TABLE _custom_fields_v1_assert;

-- 合并：一个 key 一个全局定义（仅 flag 未置位、且该 key 无活跃全局定义时）
INSERT INTO field_defs (
  field_id, key, label, description, value_type, applies_to, required_at,
  default_json, validation_json, enum_json, visibility, editable_roles_json,
  archived_at_ms, created_by, created_at_ms, updated_by, updated_at_ms, revision
)
SELECT
  'fld_' || lower(substr(hex(randomblob(8)), 1, 16)),
  p.key,
  p.key,
  '',
  p.type,
  'issue',
  CASE WHEN p.required = 1 THEN 'create' ELSE 'none' END,
  '',
  '{}',
  CASE
    WHEN p.type <> 'enum' THEN '[]'
    WHEN p.enum_json IS NULL OR trim(p.enum_json) IN ('', '[]') THEN '[]'
    WHEN NOT json_valid(p.enum_json) THEN '[]'
    WHEN json_type(p.enum_json) <> 'array' THEN '[]'
    ELSE (
      SELECT json_group_array(json_object(
               'id', printf('opt_%08x', e.key),
               'label', CAST(e.value AS TEXT),
               'disabled', json('false'),
               'order', e.key) ORDER BY e.key)
      FROM json_each(p.enum_json) AS e
    )
  END,
  'project',
  '["owner","maintainer","developer"]',
  NULL,
  'migration',
  p.created_at_ms,
  '',
  0,
  1
FROM (
  SELECT key,
         MIN(type) AS type,
         MIN(enum_json) AS enum_json,
         MIN(required) AS required,
         MIN(created_at_ms) AS created_at_ms
  FROM project_field_defs
  GROUP BY key
) p
WHERE NOT EXISTS (SELECT 1 FROM schema_flags WHERE name = 'custom_fields_v1')
  AND NOT EXISTS (
    SELECT 1 FROM field_defs f
    WHERE f.key = p.key AND f.archived_at_ms IS NULL
  );

-- 项目选择头行：只给「有旧行的项目」写（selected + 明细）；其余项目保持无头行
INSERT OR IGNORE INTO project_field_selections (
  project_id, selection_mode, updated_by, updated_at_ms, revision
)
SELECT DISTINCT p.project_id, 'selected', 'migration', 0, 1
FROM project_field_defs p
WHERE NOT EXISTS (SELECT 1 FROM schema_flags WHERE name = 'custom_fields_v1');

-- 项目选择明细：旧行 (project_id, key) → (project_id, field_id)
INSERT OR IGNORE INTO project_field_selection_items (
  project_id, field_id, selected_by, selected_at_ms
)
SELECT DISTINCT p.project_id, f.field_id, 'migration', 0
FROM project_field_defs p
JOIN field_defs f ON f.key = p.key AND f.archived_at_ms IS NULL
WHERE NOT EXISTS (SELECT 1 FROM schema_flags WHERE name = 'custom_fields_v1');

-- 一次性标记（守住重复执行不重放）
INSERT OR IGNORE INTO schema_flags (name) VALUES ('custom_fields_v1');
